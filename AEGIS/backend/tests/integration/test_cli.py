"""The commands of the person who runs AEGIS, as real programs in their own processes."""

from __future__ import annotations

import json
import os
import re
import secrets
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import psycopg
import pytest

from .postgres import Server

PASSWORD = "A-Long-Test-Phrase-77"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class Machine:
    """One computer with AEGIS: an empty database, an environment, and its programs."""

    def __init__(self, server: Server, folder: Path) -> None:
        self.server, self.folder = server, folder
        self.database = server.new(empty=True)
        self.api, self.executor = free_port(), free_port()
        self.programs: list[subprocess.Popen[bytes]] = []
        keys = {
            name: secrets.token_urlsafe(48)
            for name in ("AEGIS_AUDIT_KEY", "AEGIS_APPROVAL_KEY", "AEGIS_EXECUTOR_KEY")
        }
        self.env = {
            "PATH": os.environ["PATH"],
            "HOME": str(folder),
            "AEGIS_DATABASE_URL": server.address("aegis_app", self.database, driver=True),
            "AEGIS_MIGRATION_DATABASE_URL": server.address(
                "aegis_owner", self.database, driver=True
            ),
            "AEGIS_EXECUTOR_URL": f"http://127.0.0.1:{self.executor}",
            "AEGIS_PUBLIC_URL": f"http://localhost:{self.api}",
            "AEGIS_ANCHOR_FILE": str(folder / "anchors" / "audit.jsonl"),
            "AEGIS_WORKSPACES_DIR": str(folder / "workspaces"),
            "AEGIS_STATE_DIR": str(folder / "state"),
            **keys,
        }

    def run(self, *args: str, text: str = "", expect: int = 0) -> str:
        done = subprocess.run(
            [sys.executable, "-m", "aegis.cli", *args],
            input=text, capture_output=True, text=True, env=self.env, timeout=60, check=False,
        )  # fmt: skip
        assert done.returncode == expect, done.stdout + done.stderr
        return done.stdout + done.stderr

    def start(self, name: str, port: int) -> subprocess.Popen[bytes]:
        log = (self.folder / f"{name}.log").open("ab")
        program = subprocess.Popen(
            [sys.executable, "-m", "aegis.cli", name, "--port", str(port)],
            env=self.env, stdout=log, stderr=log, cwd=self.folder,
        )  # fmt: skip
        self.programs.append(program)
        end = time.monotonic() + 30
        while True:
            try:
                if httpx.get(f"http://127.0.0.1:{port}/healthz", timeout=1).status_code == 200:
                    return program
            except httpx.TransportError:
                pass
            assert program.poll() is None, (self.folder / f"{name}.log").read_text()
            assert time.monotonic() < end, f"{name} did not start"
            time.sleep(0.1)

    def close(self) -> None:
        for program in self.programs:
            program.kill()
            program.wait(10)
        self.server.drop(self.database)


@pytest.fixture
def machine(postgres: Server, tmp_path: Path) -> Iterator[Machine]:
    machine = Machine(postgres, tmp_path)
    yield machine
    machine.close()


class TestCommands:
    def test_install(self, machine: Machine) -> None:
        for _ in range(2):  # The second time changes nothing.
            assert "ready" in machine.run("migrate")
        text = machine.run("create-user", "ada", "--password-stdin", text=PASSWORD + "\n")
        assert "ada exists now" in text
        assert PASSWORD not in text
        again = ("create-user", "ada", "--password-stdin")
        machine.run(*again, text=PASSWORD + "\n", expect=1)
        assert "Nothing changed" in machine.run(*again, "--if-missing", text=PASSWORD + "\n")
        machine.run("create-user", "bob", "--password-stdin", text="short\n", expect=1)
        assert "new" in machine.run(
            "reset-password", "ada", "--password-stdin", text="Other-" + PASSWORD
        )
        report = json.loads(machine.run("verify-audit"))
        assert report["ok"] is True and report["checked"] >= 5

    def test_verify_audit_fails_after_a_change(self, machine: Machine) -> None:
        machine.run("migrate")
        machine.run("verify-audit")
        address = machine.server.address("postgres", machine.database)
        with psycopg.connect(address, autocommit=True) as connection:
            connection.execute("ALTER TABLE audit_events DISABLE TRIGGER ALL")
            connection.execute("UPDATE audit_events SET actor = 'nobody' WHERE seq = 2")
        report = json.loads(machine.run("verify-audit", expect=1))
        assert report["problems"][0]["kind"] == "COLUMN_CHANGED"

    def test_secrets_are_long_and_different(self, machine: Machine) -> None:
        first, second = machine.run("generate-secrets"), machine.run("generate-secrets")
        found = re.findall(r"^([A-Z_]+)=(\S{40,})$", first, re.MULTILINE)
        assert len({value for _, value in found}) == len(found) == 6
        assert not set(found) & set(re.findall(r"^([A-Z_]+)=(\S+)$", second, re.MULTILINE))

    def test_openapi(self, machine: Machine) -> None:
        file = machine.folder / "openapi.json"
        machine.run("export-openapi", str(file))
        paths = json.loads(file.read_text())["paths"]
        assert "/agent/v1/actions" in paths and "/api/v1/emergency/stop" in paths

    @pytest.mark.parametrize(
        "change",
        [
            {"AEGIS_AUDIT_KEY": "short"},
            {"AEGIS_AUDIT_KEY": "change-me-change-me-change-me-change-me"},
            {"AEGIS_AUDIT_KEY": ""},
            {"AEGIS_PUBLIC_URL": "http://aegis.example.com"},
            {"AEGIS_APPROVAL_KEY": "same", "AEGIS_AUDIT_KEY": "same"},
        ],
    )
    def test_aegis_does_not_start_with_weak_settings(
        self, machine: Machine, change: dict[str, str]
    ) -> None:
        if "same" in change.values():
            change = dict.fromkeys(change, secrets.token_urlsafe(48))
        machine.env |= change
        text = machine.run("serve", "--port", str(machine.api), expect=1)
        assert "Uvicorn running" not in text
        for value in change.values():
            assert len(value) < 20 or value not in text, "the message must not show the key"


class TestRealProcesses:
    """The control plane and the executor as two programs that only share one key."""

    def test_work_stop_and_crash(self, machine: Machine) -> None:
        machine.run("migrate")
        machine.run("create-user", "ada", "--password-stdin", text=PASSWORD + "\n")
        executor = machine.start("executor", machine.executor)
        machine.start("serve", machine.api)
        base = f"http://localhost:{machine.api}"
        with httpx.Client(base_url=f"{base}/api/v1", timeout=20) as admin:
            signed = admin.post("/auth/login", json={"username": "ada", "password": PASSWORD})
            admin.headers["x-csrf-token"] = signed.json()["csrf_token"]

            def call(method: str, path: str, body: Any = None) -> Any:
                answer = admin.request(method, path, json=body)
                assert answer.status_code < 300, answer.text
                return answer.json()

            policies = {p["name"]: p["id"] for p in call("GET", "/policies")}
            body = {
                "name": "worker", "provider": "test", "model": "none", "role": "developer",
                "authorized_actions": ["file.*"], "permitted_resources": ["workspace:/**"],
                "policy_ids": [policies["workspace-developer"]],
            }  # fmt: skip
            agent_id = call("POST", "/agents", body)["id"]
            token = call("POST", f"/agents/{agent_id}/tokens", {"name": "t"})["token"]
            bearer = {"authorization": f"Bearer {token}"}
            with httpx.Client(base_url=f"{base}/agent/v1", headers=bearer, timeout=20) as agent:

                def start() -> str:
                    return str(agent.post("/sessions", json={}).json()["session_id"])

                def write(session: str, name: str) -> dict[str, Any]:
                    params = {"path": name, "content": "hello"}
                    order = {"session_id": session, "action": "file.write", "params": params}
                    found = agent.post("/actions", json=order).json()
                    assert isinstance(found, dict)
                    return found

                folder = machine.folder / "workspaces" / agent_id
                session = start()
                assert write(session, "one.txt")["status"] == "SUCCEEDED"
                assert (folder / "one.txt").read_text() == "hello"

                # The stop from the command line needs no sign-in and no database.
                assert "Stopped" in machine.run("emergency-stop", "--reason", "Drill")
                assert write(session, "two.txt")["status"] in ("FAILED", "DENIED")
                end = time.monotonic() + 30
                while not call("GET", "/emergency")["stopped"]:
                    assert time.monotonic() < end, "the control plane must see the stop"
                    time.sleep(0.3)
                assert "Drill" in call("GET", "/emergency")["reason"]
                release = {"reason": "Drill is over.", "password": PASSWORD}
                assert call("POST", "/emergency/release", release)["executor_ok"] is True
                session = start()
                assert write(session, "three.txt")["status"] == "SUCCEEDED"

                # A stop survives a restart of the executor.
                call("POST", "/emergency/stop", {"reason": "Before a restart."})
                executor.kill()
                executor.wait(10)
                blocked = write(session, "four.txt")
                assert blocked["status"] == "DENIED"
                machine.start("executor", machine.executor)
                status = call("GET", "/executor")
                assert (status["reachable"], status["halted"]) == (True, True)
                assert sorted(p.name for p in folder.iterdir()) == ["one.txt", "three.txt"]
        assert json.loads(machine.run("verify-audit"))["ok"] is True
        for name in ("serve", "executor"):
            log = (machine.folder / f"{name}.log").read_text()
            assert token not in log and PASSWORD not in log
            assert machine.env["AEGIS_EXECUTOR_KEY"] not in log

    def test_the_stop_command_tells_the_truth(self, machine: Machine) -> None:
        assert "THE STOP DID NOT WORK" in machine.run("emergency-stop", expect=1)
