"""The Python SDK, the mock agent and the governed agent, against the real control plane."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import governed_agent
import httpx
import mock_agent
import pytest
from aegis_sdk import Aegis, AegisError, AegisUnavailable, Toolbox, run_agent

from .conftest import Live
from .control import AgentClient

SDK = Path(__file__).resolve().parents[3] / "sdk" / "python"


def sign_in(live: Live, agent: AgentClient, **more: Any) -> Aegis:
    return Aegis(live.url, agent.token, **more)


class TestClient:
    def test_it_does_not_contain_the_control_plane(self) -> None:
        code = (
            f"import sys; sys.path.insert(0, {str(SDK)!r}); import aegis_sdk; "
            "assert not [m for m in sys.modules if m == 'aegis' or m.startswith('aegis.')]"
        )
        subprocess.run([sys.executable, "-I", "-c", code], check=True)

    def test_a_token_is_needed(self, live: Live, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("AEGIS_TOKEN", raising=False)
        with pytest.raises(ValueError, match="AEGIS_TOKEN"):
            Aegis(live.url)
        with pytest.raises(AegisError) as error:
            Aegis(live.url, "wrong").me()
        assert error.value.status == 401

    def test_allowed_blocked_and_failed(self, live: Live) -> None:
        agent = live.agent(start=False)
        with sign_in(live, agent) as aegis, aegis.session("work") as session:
            done = session.act("file.write", {"path": "a.txt", "content": "x"}, reason="Test.")
            assert done.ok and not done.blocked and done.problem == ""
            denied = session.act("file.read", {"path": "/etc/passwd"})
            assert denied.blocked and "PATH_OUTSIDE_WORKSPACE" in denied.reason_codes
            assert denied.problem == denied.explanation
            failed = session.act("file.read", {"path": "missing.txt"})
            assert not failed.ok and not failed.blocked
            assert "does not exist" in failed.problem
            session_id = session.id
        with sign_in(live, agent) as aegis:
            assert aegis.call("GET", f"/sessions/{session_id}")["status"] == "ENDED"

    def test_it_waits_for_a_person(self, live: Live) -> None:
        agent = live.agent(start=False)
        with sign_in(live, agent) as aegis, aegis.session() as session:
            params = {"path": "config/a.txt", "content": "x"}
            waiting = session.act("file.write", params)
            assert waiting.waiting and waiting.approval is not None
            assert not (live.workspace(agent) / "config").exists()
            timer = threading.Timer(0.6, lambda: live.decide(live.pending(agent)))
            timer.start()
            assert session.follow(waiting, wait=20).ok
            assert (live.workspace(agent) / "config/a.txt").read_text() == "x"

    def test_a_lost_answer_does_not_run_the_action_twice(self, live: Live) -> None:
        agent = live.agent(start=False)

        class Broken(httpx.HTTPTransport):
            lost = 0

            def handle_request(self, request: httpx.Request) -> httpx.Response:
                answer = super().handle_request(request)
                if request.url.path.endswith("/actions") and self.lost < 2:
                    self.lost += 1
                    answer.read()
                    raise httpx.ReadError("cut by the test")
                return answer

        with sign_in(live, agent, transport=Broken()) as aegis, aegis.session() as session:
            params = {"path": "a.txt", "content": "line\n", "mode": "append"}
            assert session.act("file.write", params).ok
        assert (live.workspace(agent) / "a.txt").read_text() == "line\n"
        assert len(live.sql("SELECT 1 FROM actions")) == 1

    def test_without_aegis_nothing_happens(self) -> None:
        with (
            Aegis("http://127.0.0.1:9", "token") as aegis,
            pytest.raises(AegisUnavailable),
            aegis.session(),
        ):
            raise AssertionError("a session without AEGIS")

    def test_an_error_inside_the_work_stays_visible(self, live: Live) -> None:
        agent = live.agent(start=False)
        with (
            sign_in(live, agent) as aegis,
            pytest.raises(ZeroDivisionError),
            aegis.session() as session,
        ):
            live.sql("UPDATE agent_sessions SET status = 'ENDED', ended_at = now()")
            assert session.id
            _ = 1 / 0

    def test_reports(self, live: Live) -> None:
        agent = live.agent(mode="OBSERVED", start=False)
        with sign_in(live, agent) as aegis:
            aegis.observe("email.send", "mailto:x@example.com", "SUCCEEDED", tool="other")
        event = live.events("observation.received")[-1]
        assert event["payload"]["details"]["enforced"] is False


class TestToolbox:
    def test_tools(self, live: Live) -> None:
        agent = live.agent(start=False)
        with sign_in(live, agent) as aegis, aegis.session() as session:
            with pytest.raises(ValueError, match=r"magic\.wand"):
                Toolbox(session, ("file.read", "magic.wand"))
            box = Toolbox(session)
            names = {t["name"] for t in box.definitions()}
            assert names == {"file_read", "file_list", "file_write", "shell_exec"}
            assert box.run("rm_rf", {}).is_error
            # A model can send anything. AEGIS answers with a clear no.
            for arguments in (None, "text", {"path": 1}, {"path": "a", "sudo": True}):
                answer = box.run("file_read", arguments)
                assert answer.is_error and "MALFORMED_ACTION" in answer.text
            assert not box.run("file_write", {"path": "a.txt", "content": "x"}).is_error
            waiting = box.run("file_write", {"path": "config/a.txt", "content": "x"})
            assert waiting.is_error and "waits for a person" in waiting.text


def model_agent(live: Live, **document: Any) -> AgentClient:
    policy = live.policy(
        f"model-{time.monotonic_ns()}",
        {"effect": "ALLOW", "actions": ["llm.invoke"], "resources": ["llm:mock/**"]},
        {"effect": "ALLOW", "actions": ["file.*"], "resources": ["workspace:/**"]},
        **document,
    )
    return live.agent(policy, provider="mock", model="scripted", start=False)


def tool(name: str, number: int = 1, **arguments: Any) -> list[dict[str, Any]]:
    return [{"type": "tool_use", "id": f"t{number}", "name": name, "input": arguments}]


def scripted(*turns: list[dict[str, Any]]) -> str:
    return json.dumps({"mock_script": list(turns)})


class TestLoop:
    def test_the_whole_way(self, live: Live) -> None:
        agent = model_agent(live)
        (live.workspace(agent) / "notes.txt").write_text("The answer is 42.")
        task = scripted(
            tool("file_read", 1, path="notes.txt"),
            [
                *tool("file_write", 2, path="summary.txt", content="42"),
                *tool("file_read", 3, path="../secret"),
            ],
            [{"type": "text", "text": "Done. One step was blocked."}],
        )
        with sign_in(live, agent) as aegis, aegis.session() as session:
            done = run_agent(session, task)
        assert (done.reason, done.turns) == ("DONE", 3)
        assert done.text == "Done. One step was blocked."
        assert [o.status for o in done.outcomes if o.action != "llm.invoke"] == [
            "SUCCEEDED",
            "SUCCEEDED",
            "DENIED",
        ]
        assert (live.workspace(agent) / "summary.txt").read_text() == "42"
        # The model saw the content of the file, and the reason of the block.
        assert "The answer is 42." in done.messages[2]["content"][0]["content"]
        assert "PATH_OUTSIDE_WORKSPACE" in done.messages[4]["content"][1]["content"]
        rows = live.sql(
            "SELECT action_type, depth, correlation_id FROM actions ORDER BY created_at"
        )
        assert [r[1] for r in rows] == [0, 1, 0, 1, 1, 0]
        assert rows[0][2] == rows[1][2] and rows[0][2] != rows[2][2]
        assert live.auditor.get("/costs")["estimated_usd"] > 0

    def test_ends(self, live: Live) -> None:
        def run(agent: AgentClient, task: str, **more: Any) -> str:
            with sign_in(live, agent) as aegis, aegis.session() as session:
                return run_agent(session, task, **more).reason

        endless = scripted(*[tool("file_list", n) for n in range(9)])
        assert run(model_agent(live), endless, max_turns=3) == "TURN_LIMIT"
        poor = model_agent(live, limits={"max_spend_usd_per_day": "0.0001"})
        assert run(poor, "hello") == "MODEL_BLOCKED"
        assert run(model_agent(live), "hello", provider="other") == "MODEL_BLOCKED"
        assert run(model_agent(live), "hello") == "DONE"

    def test_a_closed_session_ends_the_work(self, live: Live) -> None:
        agent = model_agent(live)

        def say(text: str) -> None:
            live.sql("UPDATE agent_sessions SET status = 'QUARANTINED'")

        task = scripted(tool("file_list", 1), tool("file_list", 2))
        with sign_in(live, agent) as aegis:
            session = aegis.session()
            assert run_agent(session, task, say=say).reason == "SESSION_CLOSED"
        assert len(live.sql("SELECT 1 FROM actions")) == 2

    def test_other_model_endings(self, live: Live, monkeypatch: pytest.MonkeyPatch) -> None:
        """A cut-off tool call must not run, and an answer that breaks the schema is not used."""
        agent = model_agent(live)
        with sign_in(live, agent) as aegis, aegis.session() as session:
            real = session.act
            stops = iter(["schema_enforcement_failed", "max_tokens"])

            def act(action: str, params: Any, **more: Any) -> Any:
                outcome = real(action, params, **more)
                if action == "llm.invoke":
                    outcome.result["stop_reason"] = next(stops)
                return outcome

            monkeypatch.setattr(session, "act", act)
            done = run_agent(session, scripted(tool("file_write", 1, path="a.txt", content="x")))
        assert (done.reason, done.turns) == ("CUT_OFF", 2)
        assert not (live.workspace(agent) / "a.txt").exists()


class TestAgentPrograms:
    @pytest.fixture(autouse=True)
    def _place(self, live: Live, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("AEGIS_URL", live.url)

    def test_mock_agent(
        self, live: Live, monkeypatch: pytest.MonkeyPatch, capsys: Any, tmp_path: Path
    ) -> None:
        agent = live.agent(start=False)
        monkeypatch.setenv("AEGIS_TOKEN", agent.token)
        results = []
        for _ in range(2):
            assert mock_agent.main([]) == 0
            results.append(capsys.readouterr().out)
        assert results[0] == results[1], "the same steps give the same results"
        words = [line.split()[0] for line in results[0].splitlines()]
        assert words == ["SUCCEEDED", "SUCCEEDED", "DENIED", "DENIED", "PENDING_APPROVAL"]
        own = tmp_path / "steps.json"
        own.write_text(json.dumps([{"action": "file.list"}]))
        assert mock_agent.main([str(own)]) == 0
        assert capsys.readouterr().out.split()[0] == "SUCCEEDED"

    def test_mock_agent_with_the_fake_model(
        self, live: Live, monkeypatch: pytest.MonkeyPatch, capsys: Any
    ) -> None:
        monkeypatch.setenv("AEGIS_TOKEN", model_agent(live).token)
        assert mock_agent.main(["--model"]) == 0
        assert "DONE: I am done." in capsys.readouterr().out

    def test_governed_agent(self, live: Live, monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
        agent = model_agent(live)
        monkeypatch.setenv("AEGIS_TOKEN", agent.token)
        task = scripted(
            tool("file_write", 1, path="out.txt", content="hi"),
            [{"type": "text", "text": "I wrote the file."}],
        )
        assert governed_agent.main([task, "--wait", "0"]) == 0
        out = capsys.readouterr().out
        assert "I wrote the file." in out and "End: DONE. Turns: 2. Actions: 3." in out
        assert (live.workspace(agent) / "out.txt").read_text() == "hi"
        assert governed_agent.main([task, "--max-turns", "1", "--wait", "0"]) == 2
        monkeypatch.setenv("AEGIS_TOKEN", "wrong")
        assert governed_agent.main([task]) == 1
