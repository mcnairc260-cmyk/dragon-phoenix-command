"""A complete control plane for tests: the real web application, a real database and a real executor."""

from __future__ import annotations

import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import psycopg
from fastapi import FastAPI
from fastapi.testclient import TestClient

from aegis.api.app import create_app
from aegis.api.services import Services
from aegis.settings import ApiSettings

from .postgres import AUDIT_KEY, PASSWORD, Server

BASE_URL = "http://localhost:8080"


class Link(httpx.BaseTransport):
    """The way to the executor. A test can cut it, or listen to it."""

    def __init__(self, target: Callable[[httpx.Request], httpx.Response]) -> None:
        self._target = target
        self.down = False
        self.lose_answers = False
        self.seen: list[httpx.Request] = []
        self.before: Callable[[httpx.Request], None] | None = None

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("cut by the test")
        self.seen.append(request)
        if self.before is not None:
            self.before(request)
        answer = self._target(request)
        if self.lose_answers:
            raise httpx.ReadError("cut by the test")
        return answer


class Person:
    """A user in a browser: a cookie, a CSRF token, and JSON."""

    def __init__(self, app: FastAPI, name: str, password: str = PASSWORD) -> None:
        self.http = TestClient(app, base_url=BASE_URL, raise_server_exceptions=False)
        self.name = name
        answer = self.http.post("/api/v1/auth/login", json={"username": name, "password": password})
        assert answer.status_code == 200, answer.text
        self.csrf = answer.json()["csrf_token"]

    def call(self, method: str, path: str, *, expect: int | None = 200, **more: Any) -> Any:
        headers = {"x-csrf-token": self.csrf, **more.pop("headers", {})}
        answer = self.http.request(method, f"/api/v1{path}", headers=headers, **more)
        if expect is not None:
            assert answer.status_code == expect, (
                f"{method} {path}: {answer.status_code} {answer.text}"
            )
        return answer.json() if "json" in answer.headers.get("content-type", "") else answer.text

    def get(self, path: str, **query: Any) -> Any:
        return self.call("GET", path, params=query)

    def post(self, path: str, body: Any = None, expect: int | None = 200) -> Any:
        return self.call("POST", path, json=body if body is not None else {}, expect=expect)

    def put(self, path: str, body: Any, expect: int | None = 200) -> Any:
        return self.call("PUT", path, json=body, expect=expect)

    def patch(self, path: str, body: Any, expect: int | None = 200) -> Any:
        return self.call("PATCH", path, json=body, expect=expect)


class AgentClient:
    """An agent with its token."""

    def __init__(self, app: FastAPI, agent_id: str, token: str) -> None:
        self.http = TestClient(app, base_url=BASE_URL, raise_server_exceptions=False)
        self.http.headers["authorization"] = f"Bearer {token}"
        self.id, self.token = agent_id, token
        self.session_id = ""
        self.last_status = 0

    def call(self, method: str, path: str, *, expect: int | None = None, **more: Any) -> Any:
        answer = self.http.request(method, f"/agent/v1{path}", **more)
        self.last_status = answer.status_code
        if expect is not None:
            assert answer.status_code == expect, answer.text
        return answer.json()

    def start(self) -> AgentClient:
        self.session_id = self.call("POST", "/sessions", json={}, expect=201)["session_id"]
        return self

    def act(self, action: str, params: Any, expect: int | None = None, **more: Any) -> Any:
        body = {"session_id": self.session_id, "action": action, "params": params, **more}
        return self.call("POST", "/actions", json=body, expect=expect)

    def result(self, action_id: str, seconds: float = 20) -> Any:
        """Wait until an approved action is finished."""
        end = time.monotonic() + seconds
        while True:
            view = self.call("GET", f"/actions/{action_id}", expect=200)
            if view["status"] not in ("EXECUTING", "PENDING_APPROVAL") or time.monotonic() > end:
                return view
            time.sleep(0.05)


@dataclass
class ControlRig:
    app: FastAPI
    link: Link
    server: Server
    database: str
    folder: Path
    executor: Any
    people: dict[str, Person] = field(default_factory=dict)

    @property
    def svc(self) -> Services:
        found = self.app.state.services
        assert isinstance(found, Services)
        return found

    def person(self, name: str) -> Person:
        if name not in self.people:
            self.people[name] = Person(self.app, name)
        return self.people[name]

    @property
    def admin(self) -> Person:
        return self.person("ada")

    @property
    def operator(self) -> Person:
        return self.person("olga")

    @property
    def auditor(self) -> Person:
        return self.person("otto")

    def policy(self, name: str, *rules: dict[str, Any], **document: Any) -> str:
        body = {
            "name": name,
            "document": {
                "rules": [{"id": f"r{i}", **r} for i, r in enumerate(rules)],
                **document,
            },
        }
        return str(self.admin.post("/policies", body, expect=201)["id"])

    def policy_id(self, name: str) -> str:
        return next(str(p["id"]) for p in self.admin.get("/policies") if p["name"] == name)

    def agent(
        self,
        *policy_ids: str,
        name: str | None = None,
        actions: tuple[str, ...] = ("*",),
        resources: tuple[str, ...] = ("**",),
        start: bool = True,
        **more: Any,
    ) -> AgentClient:
        body = {
            "name": name or f"agent-{secrets.token_hex(3)}",
            "provider": "test",
            "model": "none",
            "role": "developer",
            "authorized_actions": list(actions),
            "permitted_resources": list(resources),
            "policy_ids": list(policy_ids) or [self.policy_id("workspace-developer")],
            **more,
        }
        agent_id = self.admin.post("/agents", body, expect=201)["id"]
        client = AgentClient(self.app, agent_id, self.token(agent_id))
        return client.start() if start else client

    def token(self, agent_id: str, **more: Any) -> str:
        body = {"name": "test", **more}
        return str(self.admin.post(f"/agents/{agent_id}/tokens", body, expect=201)["token"])

    def workspace(self, agent: AgentClient) -> Path:
        path = self.executor.workspace(agent.id).path
        assert isinstance(path, Path)
        path.chmod(0o777)
        return path

    def pending(self, agent: AgentClient) -> dict[str, Any]:
        """The one open approval of an agent, with all details."""
        rows = [a for a in self.operator.get("/approvals") if a["agent_id"] == agent.id]
        assert len(rows) == 1, rows
        found = self.operator.get(f"/approvals/{rows[0]['id']}")
        assert isinstance(found, dict)
        return found

    def decide(
        self, approval: dict[str, Any], verb: str = "approve", expect: int = 200, **more: Any
    ) -> Any:
        body = {"action_hash": approval["action"]["action_hash"], **more}
        return self.operator.post(f"/approvals/{approval['id']}/{verb}", body, expect=expect)

    def sql(self, text: str, *values: Any, user: str = "postgres") -> list[tuple[Any, ...]]:
        """Talk to the database directly, for example as an attacker with database rights."""
        address = self.server.address(user, self.database)
        with psycopg.connect(address, autocommit=True) as connection:
            cursor = connection.execute(text, values or None)  # type: ignore[call-overload]
            return cursor.fetchall() if cursor.description else []

    def events(self, event_type: str) -> list[dict[str, Any]]:
        found = self.auditor.get("/audit", event_type=event_type, limit=200)["items"]
        assert isinstance(found, list)
        return found


def make_settings(
    server: Server, database: str, folder: Path, key: str, **more: Any
) -> ApiSettings:
    return ApiSettings.model_validate(
        {
            "database_url": server.address("aegis_app", database, driver=True),
            "audit_key": AUDIT_KEY,
            "approval_key": "test-approval-key-0123456789-abcdefghijkl",
            "executor_key": key,
            "public_url": BASE_URL,
            "anchor_file": folder / "anchors" / "audit.jsonl",
            "ui_dir": None,
            **more,
        }
    )


def make_app(settings: ApiSettings, link: Link) -> FastAPI:
    return create_app(settings, executor=link, background=False)
