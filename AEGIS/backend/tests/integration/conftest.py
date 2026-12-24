"""Fixtures for tests that use real parts: Docker, PostgreSQL and HTTP."""

from __future__ import annotations

import secrets
import subprocess
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from aegis.core.actions import parse_action
from aegis.core.permits import Precondition, Result
from aegis.core.resources import resolve
from aegis.executor.app import Executor, create_app
from aegis.services.executor_client import ExecutorClient
from aegis.settings import ExecutorSettings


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
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            (
                r := http.request(
                    request.method,
                    str(request.url),
                    content=request.content,
                    headers={"content-type": "application/json"},
                )
            ).status_code,
            content=r.content,
            headers={"content-type": "application/json"},
        )
    )
    client = ExecutorClient("http://executor", key.encode(), transport)
    return ExecutorRig(values, app.state.executor, http, client)


@pytest.fixture
def rig(tmp_path: Path) -> Iterator[ExecutorRig]:
    rig = make_rig(tmp_path)
    with rig.http:
        yield rig
