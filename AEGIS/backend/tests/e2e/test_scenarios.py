"""The 12 demonstration scenarios against AEGIS as real programs with a real database."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import scenarios

from tests.integration.postgres import Server
from tests.integration.test_cli import PASSWORD, Machine, free_port


@pytest.fixture
def ready(postgres: Server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    machine = Machine(postgres, tmp_path)
    trap = free_port()
    # AEGIS itself is at 127.0.0.1 here. The test server needs an address of its own.
    machine.env["AEGIS_PRIVATE_HOSTS"] = f"127.0.0.2:{trap}"
    machine.run("migrate")
    machine.run("create-user", "admin", "--password-stdin", text=PASSWORD + "\n")
    machine.start("executor", machine.executor)
    machine.start("serve", machine.api)
    monkeypatch.setenv("DEMO_ADMIN_PASSWORD", PASSWORD)
    monkeypatch.setenv("DEMO_DATABASE_URL", postgres.address("postgres", machine.database))
    url = f"http://localhost:{machine.api}"
    yield machine, ["--url", url, "--trap-host", "127.0.0.2", "--trap-port", str(trap)]
    machine.close()


def test_all_twelve(ready: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    machine, options = ready
    report = tmp_path / "report.json"
    code = scenarios.main([*options, "--report", str(report)])
    text = capsys.readouterr().out
    results = json.loads(report.read_text())
    assert [r["result"] for r in results] == ["PASS"] * 12, text
    assert code == 0 and "12 of 12 scenarios passed." in text
    assert json.loads(machine.run("verify-audit"))["ok"] is True


def test_the_demo_does_not_touch_an_aegis_with_real_agents(ready: Any) -> None:
    _, options = ready
    boss = scenarios.Person(options[1], "admin", PASSWORD)
    body = {"name": "real", "provider": "p", "model": "m", "role": "r"}
    boss.call("POST", "/agents", body)
    with pytest.raises(SystemExit, match="1 real agents"):
        scenarios.main(options)
    assert len(boss.call("GET", "/agents")) == 1
    assert boss.call("GET", "/emergency")["stopped"] is False


def test_a_scenario_that_sees_something_else_fails(
    ready: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The scenarios must be able to fail. If not, a green result says nothing."""
    _, options = ready
    monkeypatch.delenv("DEMO_DATABASE_URL")
    monkeypatch.setattr(scenarios, "ALLOWED_SITE", "http://**")
    assert scenarios.main([*options, "--only", "4", "12"]) == 1
    out = capsys.readouterr().out
    assert "FAIL     4." in out and "SKIPPED 12." in out
