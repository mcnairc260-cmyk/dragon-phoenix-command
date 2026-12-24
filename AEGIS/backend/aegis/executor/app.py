"""The executor: the only AEGIS process that touches files, commands and the network for an agent.

It trusts nobody who does not hold the executor key. For each action it wants a permit, and it
checks the permit again: signature, time, one-time number, parameters, and the emergency stop.
"""

from __future__ import annotations

import logging
import secrets
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from threading import Lock
from typing import Any

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from aegis.core.actions import ActionError, parse_action
from aegis.core.permits import (
    PURPOSE_CONTROL,
    PURPOSE_PERMIT,
    PURPOSE_RESULT,
    Control,
    Permit,
    Reply,
    Result,
    open_sealed,
    params_hash,
    seal,
)
from aegis.core.resources import InvalidResourceError, ResolvedAction, resolve
from aegis.settings import ExecutorSettings, executor_settings, key_bytes
from aegis.web import BodyLimit

from . import mcp_client
from .adapters import ADAPTERS, Job, mcp_command
from .errors import AdapterError
from .operation import Operation, Operations
from .providers import Provider, build_providers
from .sandbox import Sandbox
from .state import StopSwitch
from .workspace import Workspace

log = logging.getLogger("aegis.executor")

MAX_BODY = 8_000_000
SANDBOXED = {"shell.exec", "git.run", "db.query", "db.modify", "mcp.call"}


class ExecuteBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    permit: dict[str, Any]
    params: dict[str, Any]


class ControlBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    control: dict[str, Any]


class Executor:
    def __init__(
        self, settings: ExecutorSettings, providers: dict[str, Provider] | None = None
    ) -> None:
        self.settings = settings
        self.key = key_bytes(settings.executor_key)
        self.started_at = time.time()
        self.switch = StopSwitch(settings.state_dir)
        self.operations = Operations(settings.max_running)
        self.providers = build_providers(settings) if providers is None else providers
        self.sandbox = Sandbox(settings, self._instance())
        self._seen: dict[str, float] = {}
        self._seen_lock = Lock()
        self._sandbox_state: tuple[float, str | None] = (0.0, None)

    def _instance(self) -> str:
        file = self.settings.state_dir / "instance"
        if not file.exists():
            file.write_text(secrets.token_hex(8), encoding="ascii")
        return file.read_text(encoding="ascii").strip()

    def workspace(self, agent_id: str) -> Workspace:
        return Workspace(
            self.settings.workspaces_dir, agent_id, self.settings.max_workspace_mb * 1_048_576
        )

    def sandbox_problem(self) -> str | None:
        checked, problem = self._sandbox_state
        if time.monotonic() - checked > 10 or checked == 0.0:
            problem = self.sandbox.problem()
            self._sandbox_state = (time.monotonic(), problem)
        return problem

    def first_use(self, nonce: str, expires_at: float) -> bool:
        now = time.time()
        with self._seen_lock:
            if len(self._seen) > 10_000:
                self._seen = {n: t for n, t in self._seen.items() if t > now - 10}
            if nonce in self._seen:
                return False
            self._seen[nonce] = expires_at
            return True

    # --- Actions

    def execute(self, body: ExecuteBody) -> Result | None:
        """Return None when the permit itself is not genuine."""
        try:
            permit = open_sealed(self.key, PURPOSE_PERMIT, body.permit, Permit)
        except ValueError:
            return None
        began = time.monotonic()
        operation = Operation(permit.action_id, permit.agent_id, permit.session_id, permit.action)

        def refuse(code: str, message: str) -> Result:
            return Result(
                nonce=permit.nonce,
                action_id=permit.action_id,
                status="REFUSED",
                started=False,
                error_code=code,
                error=message,
            )

        if not permit.is_current():
            return refuse("PERMIT_EXPIRED", "The permit is too old.")
        if permit.issued_at < self.started_at:
            return refuse(
                "EXECUTOR_RESTARTED", "The executor just started. Send the request again."
            )
        if not self.first_use(permit.nonce, permit.expires_at):
            return refuse("PERMIT_USED", "The permit was used before.")
        if params_hash(permit.action, body.params) != permit.params_hash:
            return refuse("PARAMS_CHANGED", "The parameters are not the ones in the permit.")
        try:
            action = resolve(parse_action(permit.action, body.params))
        except (ActionError, InvalidResourceError):
            return refuse("ACTION_INVALID", "The action is not valid.")
        if action.violations or action.params != body.params:
            return refuse("ACTION_INVALID", "The action breaks a fixed limit.")
        adapter = ADAPTERS.get(permit.action)
        if adapter is None:
            return refuse("ADAPTER_NOT_AVAILABLE", "AEGIS has no adapter that runs this action.")
        if permit.action in SANDBOXED and (problem := self.sandbox_problem()):
            return refuse("SANDBOX_UNAVAILABLE", problem)
        if not self.operations.add(operation):
            return refuse(
                "EXECUTOR_BUSY", "Too many actions run now. Send the request again later."
            )
        try:
            # Look at the stop switch after the action is on the list. A stop that comes now
            # either sees the action and ends it, or the action sees the stop.
            if reason := self.switch.accepts(permit.epoch):
                return refuse("STOPPED", reason)
            if self.operations.stopped_since(operation, permit.issued_at):
                return refuse("STOPPED", "An operator stopped this agent, session or action.")
            return self._run(operation, permit, action, adapter, began)
        finally:
            self.operations.remove(operation)

    def _run(
        self,
        operation: Operation,
        permit: Permit,
        action: ResolvedAction,
        adapter: Any,
        began: float,
    ) -> Result:
        asked = int(action.params.get("timeout_seconds") or permit.timeout_seconds)
        common = {"nonce": permit.nonce, "action_id": permit.action_id}

        def took() -> int:
            return round((time.monotonic() - began) * 1000)

        try:
            job = Job(
                operation,
                permit,
                action,
                self.workspace(permit.agent_id),
                self.settings,
                self.sandbox,
                self.providers,
                min(asked, permit.timeout_seconds),
                action.params,
            )
            outcome = adapter(job)
        except AdapterError as exc:
            stopped = operation.cancelled.is_set() and exc.started
            status = "KILLED" if stopped else "TIMED_OUT" if exc.code == "TIMED_OUT" else "FAILED"
            return Result(
                **common,
                status=status,
                started=exc.started,
                duration_ms=took(),
                error_code="STOPPED" if stopped else exc.code,
                error="An operator stopped the action." if stopped else exc.message,
            )
        except Exception as exc:
            # The message can hold private data, so only the type goes out.
            log.error("adapter %s failed: %s", permit.action, type(exc).__name__)
            return Result(
                **common,
                status="FAILED",
                started=True,
                duration_ms=took(),
                error_code="ADAPTER_FAILED",
                error=f"The adapter failed ({type(exc).__name__}).",
            )
        killed = operation.cancelled.is_set() and outcome.error_code is not None
        return Result(
            **common,
            status="KILLED" if killed else "FAILED" if outcome.error_code else "SUCCEEDED",
            started=True,
            data=outcome.data,
            truncated=outcome.truncated,
            exit_code=outcome.exit_code,
            error_code="STOPPED" if killed else outcome.error_code,
            error="An operator stopped the action." if killed else outcome.error,
            usage=outcome.usage,
            duration_ms=took(),
        )

    # --- Orders

    def control(self, body: ControlBody) -> Reply | None:
        try:
            order = open_sealed(self.key, PURPOSE_CONTROL, body.control, Control)
        except ValueError:
            return None
        if not order.is_current() or not self.first_use(order.nonce, order.expires_at):
            return Reply(
                nonce=order.nonce, ok=False, error_code="ORDER_OLD", error="The order is too old."
            )
        try:
            return Reply(nonce=order.nonce, ok=True, data=self._order(order))
        except AdapterError as exc:
            return Reply(nonce=order.nonce, ok=False, error_code=exc.code, error=exc.message)

    def _order(self, order: Control) -> dict[str, Any]:
        match order.kind:
            case "halt":
                self.switch.halt(order.epoch, order.reason)
                cancelled = self.operations.cancel()
                stopped, left = self.sandbox.kill_all()
                return {
                    "halted": True,
                    "cancelled": cancelled,
                    "containers_stopped": stopped,
                    "containers_left": left,
                }
            case "resume":
                if order.epoch is None or not self.switch.resume(order.epoch):
                    raise AdapterError("EPOCH_OLD", "A newer stop is on.")
                return {"halted": False}
            case "kill":
                if not (order.action_id or order.session_id or order.agent_id):
                    raise AdapterError("ORDER_INVALID", "The order names no target.")
                self.operations.remember_stop(
                    [order.action_id, order.session_id, order.agent_id], order.issued_at
                )
                return {
                    "cancelled": self.operations.cancel(
                        action_id=order.action_id,
                        session_id=order.session_id,
                        agent_id=order.agent_id,
                    )
                }
            case "status":
                return self._status()
            case "mcp_tools":
                return self._mcp_tools(order)
        workspace = self.workspace(order.agent_id or "")
        path = order.path or "."
        match order.kind:
            case "inspect":
                return workspace.inspect(path).model_dump(mode="json")
            case "workspace_list":
                entries, more = workspace.entries(path)
                return {"entries": entries, "more": more}
            case "workspace_read":
                data, size = workspace.read(path, 200_000)
                binary = b"\x00" in data
                return {
                    "content": "" if binary else data.decode("utf-8", "replace"),
                    "size": size,
                    "binary": binary,
                    "truncated": size > len(data),
                }
            case _:
                return workspace.write(path, (order.content or "").encode("utf-8"), "overwrite")

    def _status(self) -> dict[str, Any]:
        problem = self.sandbox_problem()
        return {
            "halted": self.switch.halted,
            "epoch": self.switch.epoch,
            "direct": self.switch.direct,
            "reason": self.switch.reason,
            "started_at": self.started_at,
            "sandbox_ok": problem is None,
            "sandbox_problem": problem,
            "sandbox_image": self.settings.sandbox_image,
            "limits": {
                "memory_mb": self.settings.memory_mb,
                "cpus": self.settings.cpus,
                "processes": self.settings.pids,
                "workspace_mb": self.settings.max_workspace_mb,
                "max_running": self.settings.max_running,
            },
            "providers": sorted(self.providers),
            "private_hosts": self.settings.private_hosts,
            "running": [
                {
                    "action_id": o.action_id,
                    "agent_id": o.agent_id,
                    "session_id": o.session_id,
                    "action": o.action,
                    "started_at": o.started_at,
                }
                for o in self.operations.all()
            ],
            "containers": len(self.sandbox.running()) if problem is None else 0,
        }

    def _mcp_tools(self, order: Control) -> dict[str, Any]:
        if order.mcp is None:
            raise AdapterError("ORDER_INVALID", "The order names no MCP server.")
        if problem := self.sandbox_problem():
            raise AdapterError("SANDBOX_UNAVAILABLE", problem)
        if self.switch.halted:
            raise AdapterError("STOPPED", "The emergency stop is on.")
        name = f"aegis-mcp-{secrets.token_hex(8)}"
        command = mcp_command(self.sandbox, order.mcp, name, None, 20, {"purpose": "mcp-tools"})
        return mcp_client.list_tools(command, self.sandbox.environment, limit=2_000_000, timeout=25)


def create_app(
    settings: ExecutorSettings | None = None, providers: dict[str, Provider] | None = None
) -> FastAPI:
    executor = Executor(settings or executor_settings(), providers)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        # Containers from before a crash have no owner any more.
        executor.sandbox.kill_all()
        yield
        executor.operations.cancel()
        executor.sandbox.kill_all()

    app = FastAPI(
        title="AEGIS executor", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan
    )
    app.add_middleware(BodyLimit, max_bytes=MAX_BODY)
    app.state.executor = executor

    def answer(message: BaseModel | None) -> JSONResponse:
        if message is None:
            return JSONResponse({"error": "not allowed"}, status_code=403)
        return JSONResponse(seal(executor.key, PURPOSE_RESULT, message))

    @app.post("/v1/execute")
    def execute(body: ExecuteBody) -> JSONResponse:
        return answer(executor.execute(body))

    @app.post("/v1/control")
    def control(body: ControlBody) -> JSONResponse:
        return answer(executor.control(body))

    @app.get("/healthz")
    def health() -> dict[str, bool]:
        return {"ok": True}

    return app


__all__ = ["Executor", "create_app"]
