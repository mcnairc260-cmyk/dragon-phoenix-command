"""Fixtures for tests that use real parts: Docker, PostgreSQL and HTTP."""

from __future__ import annotations

import secrets
import subprocess
import threading
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient

from aegis.core.actions import parse_action
from aegis.core.permits import Precondition, Result
from aegis.core.resources import resolve
from aegis.executor.app import Executor, create_app
from aegis.services.executor_client import ExecutorClient
from aegis.settings import ExecutorSettings

from .control import ControlRig, Link, make_app, make_settings
from .postgres import Server


def docker_works() -> bool:
    try:
        command = ["docker", "image", "inspect", "aegis-sandbox:local"]
        return subprocess.run(command, capture_output=True, timeout=20, check=False).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


HAS_DOCKER = docker_works()
needs_docker = pytest.mark.skipif(not HAS_DOCKER, reason="needs Docker and the aegis-sandbox image")


@dataclass
class ExecutorRig:
    """A real executor application, and a client that holds the right key."""

    settings: ExecutorSettings
    executor: Executor
    http: TestClient
    client: ExecutorClient
    agent_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    session_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    epoch: int = 1

    @property
    def folder(self) -> Path:
        path = self.executor.workspace(self.agent_id).path
        path.chmod(0o777)  # tests put files in as the test user
        return path

    def permit(
        self, action: str, params: dict[str, Any], **fields: Any
    ) -> tuple[Any, dict[str, Any]]:
        clean = resolve(parse_action(action, params)).params
        values: dict[str, Any] = {
            "action_id": str(uuid.uuid4()),
            "agent_id": self.agent_id,
            "session_id": self.session_id,
            "action": action,
            "params": clean,
            "epoch": self.epoch,
            "timeout_seconds": 30,
            "max_output_bytes": 100_000,
        }
        return self.client.permit(**{**values, **fields}), clean

    def run(self, action: str, params: dict[str, Any], **fields: Any) -> Result:
        permit, clean = self.permit(action, params, **fields)
        return self.client.execute(permit, clean)

    def inspect(self, path: str) -> Precondition:
        return Precondition.model_validate(
            self.client.control("inspect", agent_id=self.agent_id, path=path)
        )


def forward(http: TestClient, request: httpx.Request) -> httpx.Response:
    answer = http.request(
        request.method,
        str(request.url),
        content=request.content,
        headers={"content-type": "application/json"},
    )
    return httpx.Response(
        answer.status_code, content=answer.content, headers={"content-type": "application/json"}
    )


def make_rig(tmp_path: Path, **settings: Any) -> ExecutorRig:
    key = secrets.token_hex(32)
    values = ExecutorSettings(
        executor_key=key,
        workspaces_dir=tmp_path / "workspaces",
        state_dir=tmp_path / "state",
        **settings,
    )
    app = create_app(values)
    http = TestClient(app)
    transport = httpx.MockTransport(lambda request: forward(http, request))
    client = ExecutorClient("http://executor", key.encode(), transport)
    return ExecutorRig(values, app.state.executor, http, client)


@pytest.fixture
def rig(tmp_path: Path) -> Iterator[ExecutorRig]:
    rig = make_rig(tmp_path)
    with rig.http:
        yield rig


# --- The control plane


@pytest.fixture(scope="session")
def postgres() -> Iterator[Server]:
    if not Server.available():
        pytest.skip("needs PostgreSQL")
    server = Server()
    yield server
    server.close()


@pytest.fixture
def control(postgres: Server, rig: ExecutorRig, tmp_path: Path) -> Iterator[ControlRig]:
    """The whole system in one process. Only the browser and the wires are missing."""
    database = postgres.new()
    link = Link(lambda request: forward(rig.http, request))
    key = rig.settings.executor_key.get_secret_value()
    app = make_app(make_settings(postgres, database, tmp_path, key), link)
    with TestClient(app):
        yield ControlRig(app, link, postgres, database, tmp_path, rig.executor)
    postgres.drop(database)


@dataclass
class Live(ControlRig):
    """The same system, but the control plane listens on a real network port."""

    url: str = ""


@pytest.fixture
def live(postgres: Server, rig: ExecutorRig, tmp_path: Path) -> Iterator[Live]:
    database = postgres.new()
    link = Link(lambda request: forward(rig.http, request))
    key = rig.settings.executor_key.get_secret_value()
    app = make_app(make_settings(postgres, database, tmp_path, key, mcp_wait_seconds=3), link)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    end = time.monotonic() + 20
    while not server.started:
        assert time.monotonic() < end and thread.is_alive(), "the server did not start"
        time.sleep(0.02)
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield Live(
            app, link, postgres, database, tmp_path, rig.executor, url=f"http://127.0.0.1:{port}"
        )
    finally:
        server.should_exit = True
        thread.join(15)
        postgres.drop(database)
