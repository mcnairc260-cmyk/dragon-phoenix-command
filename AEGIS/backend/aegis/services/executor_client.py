"""The connection from the control plane to the executor."""

from __future__ import annotations

import secrets
import time
from typing import Any

import httpx

from aegis.core.permits import (
    PERMIT_SECONDS,
    PURPOSE_CONTROL,
    PURPOSE_PERMIT,
    PURPOSE_RESULT,
    Control,
    McpTarget,
    Permit,
    Precondition,
    Reply,
    Result,
    open_sealed,
    params_hash,
    seal,
)
from aegis.core.visibility import VisibleFiles
from aegis.errors import AegisError


class ExecutorNotReachedError(Exception):
    """The order did not arrive, so nothing ran."""


class ExecutorUncertainError(Exception):
    """The order went out, but no correct answer came back. Something may have run."""


class ExecutorOrderError(AegisError):
    """The executor said no to an order from a person."""

    status = 409


class ExecutorClient:
    def __init__(self, url: str, key: bytes, transport: httpx.BaseTransport | None = None) -> None:
        self._key = key
        limits = httpx.Limits(max_connections=200, max_keepalive_connections=20)
        # trust_env=False: a proxy setting must never send permits through another computer.
        self._http = httpx.Client(
            base_url=url,
            transport=transport,
            limits=limits,
            trust_env=False,
            follow_redirects=False,
        )

    def close(self) -> None:
        self._http.close()

    def _post(self, path: str, body: dict[str, Any], timeout: float) -> Any:
        try:
            response = self._http.post(
                path, json=body, timeout=httpx.Timeout(timeout, connect=3, pool=5)
            )
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
            raise ExecutorNotReachedError("The executor does not answer.") from exc
        except httpx.HTTPError as exc:
            raise ExecutorUncertainError("The connection to the executor broke.") from exc
        if response.status_code == 403:
            raise ExecutorNotReachedError("The executor did not accept the key.")
        if response.status_code != 200:
            raise ExecutorUncertainError(f"The executor answered with {response.status_code}.")
        try:
            return response.json()
        except ValueError as exc:
            raise ExecutorUncertainError("The executor sent an answer that is not valid.") from exc

    def permit(
        self,
        *,
        action_id: str,
        agent_id: str,
        session_id: str,
        action: str,
        params: dict[str, Any],
        epoch: int,
        timeout_seconds: int,
        max_output_bytes: int,
        precondition: Precondition | None = None,
        mcp: McpTarget | None = None,
        files: VisibleFiles | None = None,
    ) -> Permit:
        now = time.time()
        return Permit(
            nonce=secrets.token_hex(16),
            issued_at=now,
            expires_at=now + PERMIT_SECONDS,
            action_id=action_id,
            agent_id=agent_id,
            session_id=session_id,
            action=action,
            params_hash=params_hash(action, params),
            epoch=epoch,
            timeout_seconds=timeout_seconds,
            max_output_bytes=max_output_bytes,
            precondition=precondition,
            mcp=mcp,
            files=files,
        )

    def execute(self, permit: Permit, params: dict[str, Any]) -> Result:
        body = {"permit": seal(self._key, PURPOSE_PERMIT, permit), "params": params}
        # The executor has its own clock for the action. This one is only a last resort.
        answer = self._post("/v1/execute", body, permit.timeout_seconds + 60)
        try:
            result = open_sealed(self._key, PURPOSE_RESULT, answer, Result)
        except ValueError as exc:
            raise ExecutorUncertainError("The answer of the executor is not genuine.") from exc
        if result.nonce != permit.nonce or result.action_id != permit.action_id:
            raise ExecutorUncertainError("The answer belongs to another action.")
        return result

    def control(self, kind: str, *, timeout: float = 30, **fields: Any) -> dict[str, Any]:
        now = time.time()
        order = Control.model_validate(
            {
                "nonce": secrets.token_hex(16),
                "issued_at": now,
                "expires_at": now + PERMIT_SECONDS,
                "kind": kind,
                **fields,
            }
        )
        answer = self._post(
            "/v1/control", {"control": seal(self._key, PURPOSE_CONTROL, order)}, timeout
        )
        try:
            reply = open_sealed(self._key, PURPOSE_RESULT, answer, Reply)
        except ValueError as exc:
            raise ExecutorUncertainError("The answer of the executor is not genuine.") from exc
        if reply.nonce != order.nonce:
            raise ExecutorUncertainError("The answer belongs to another order.")
        if not reply.ok:
            raise ExecutorOrderError(reply.error or "The executor said no.", code=reply.error_code)
        return reply.data
