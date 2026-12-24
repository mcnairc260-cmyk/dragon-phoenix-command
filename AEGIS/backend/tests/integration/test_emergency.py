"""The emergency stop: it works without any AI model, and also when half of the system is down."""

from __future__ import annotations

import threading
import time
from typing import Any

import httpx
import pytest
from sqlalchemy.exc import OperationalError

from .conftest import needs_docker
from .control import PASSWORD, AgentClient, ControlRig

STOP = {"reason": "Something is wrong."}
GO = {"reason": "All is good again.", "password": PASSWORD}


def halted(control: ControlRig) -> bool:
    return bool(control.svc.executor.control("status")["halted"])


class TestStop:
    def test_nothing_runs_after_the_stop(self, control: ControlRig) -> None:
        agent = control.agent()
        agent.act("file.list", {}, expect=200)
        report = control.operator.post("/emergency/stop", STOP)
        assert report["complete"] is True
        view = agent.act("file.list", {}, expect=403)
        assert "EMERGENCY_STOP_ACTIVE" in view["reason_codes"]
        agent.call("POST", "/sessions", json={}, expect=403)
        assert agent.call("GET", "/me")["stopped"] is True
        assert halted(control)
        overview = control.auditor.get("/overview")
        assert overview["stopped"] is True
        event = control.events("emergency.stop")[0]
        assert event["actor"] == "olga"

    def test_an_old_permit_is_worthless_after_the_stop(self, control: ControlRig) -> None:
        """Somebody copies an order on its way, and sends it again after the stop is over."""
        agent = control.agent()
        old: list[httpx.Request] = []

        def copy(request: httpx.Request) -> None:
            if request.url.path.endswith("/execute"):
                old.append(request)
                raise httpx.ConnectError("held back")

        control.link.before = copy
        agent.act("file.write", {"path": "a.txt", "content": "x"})
        assert len(old) == 1
        control.link.before = None
        control.operator.post("/emergency/stop", STOP)
        control.admin.post("/emergency/release", GO)
        answer = control.link.handle_request(old[0]).json()
        assert "REFUSED" in str(answer), answer
        assert not (control.workspace(agent) / "a.txt").exists()

    def test_release_needs_an_admin_and_a_password(self, control: ControlRig) -> None:
        agent = control.agent()
        control.operator.post("/emergency/stop", STOP)
        control.operator.post("/emergency/release", GO, expect=403)
        control.admin.post("/emergency/release", {**GO, "password": "wrong"}, expect=403)
        assert halted(control)
        done = control.admin.post("/emergency/release", GO)
        assert done["executor_ok"] is True
        assert not halted(control)
        agent.act("file.list", {}, expect=200)
        control.admin.post("/emergency/release", GO, expect=409)

    def test_the_auditor_can_look_but_not_stop(self, control: ControlRig) -> None:
        control.auditor.post("/emergency/stop", STOP, expect=403)
        assert control.auditor.get("/emergency")["stopped"] is False

    def test_a_second_stop_is_fine(self, control: ControlRig) -> None:
        first = control.operator.post("/emergency/stop", STOP)
        second = control.operator.post("/emergency/stop", STOP)
        assert second["complete"] is True
        assert second["epoch"] > first["epoch"]

    @needs_docker
    def test_a_running_command_ends(self, control: ControlRig) -> None:
        agent = control.agent(
            control.policy("sleep", {"effect": "ALLOW", "actions": ["shell.exec"]})
        )
        views: list[dict[str, Any]] = []
        thread = threading.Thread(
            target=lambda: views.append(agent.act("shell.exec", {"argv": ["sleep", "50"]}))
        )
        thread.start()
        end = time.monotonic() + 20
        while not control.executor.sandbox.running():
            assert time.monotonic() < end
            time.sleep(0.05)
        began = time.monotonic()
        report = control.operator.post("/emergency/stop", STOP)
        assert report["containers_left"] == 0
        assert report["actions_cancelled"] + report["containers_stopped"] >= 1
        thread.join(15)
        assert time.monotonic() - began < 12
        assert views[0]["status"] == "FAILED"
        assert views[0]["error"]["code"] == "STOPPED"
        assert control.executor.sandbox.running() == []


class TestHalfOfTheSystemIsDown:
    def test_the_stop_works_without_the_database(
        self, control: ControlRig, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        person = control.operator
        from aegis.services import emergency as module

        def broken(session: Any) -> None:
            raise OperationalError("no database", None, Exception("down"))

        monkeypatch.setattr(module, "lock_stop", broken)
        report = person.post("/emergency/stop", STOP)
        assert (report["executor_ok"], report["database_ok"]) == (True, False)
        assert report["complete"] is False
        assert halted(control)
        monkeypatch.undo()
        # Later the control plane sees the stop and takes it over.
        agent = control.agent()
        control.svc.maintenance.run_once()
        assert control.auditor.get("/emergency")["stopped"] is True
        view = agent.act("file.list", {}, expect=403)
        assert "EMERGENCY_STOP_ACTIVE" in view["reason_codes"]

    def test_the_stop_works_without_the_executor(self, control: ControlRig) -> None:
        agent = control.agent()
        control.link.down = True
        report = control.operator.post("/emergency/stop", STOP)
        assert (report["executor_ok"], report["database_ok"]) == (False, True)
        assert report["complete"] is False
        assert report["executor_problem"]
        control.link.down = False
        view = agent.act("file.list", {}, expect=403)
        assert "EMERGENCY_STOP_ACTIVE" in view["reason_codes"]
        assert not halted(control)
        control.svc.maintenance.run_once()
        assert halted(control), "the control plane sends the order again"

    def test_a_stop_at_the_executor_alone_is_taken_over(self, control: ControlRig) -> None:
        control.svc.executor.control("halt", epoch=None, reason="From the command line")
        control.svc.maintenance.run_once()
        state = control.auditor.get("/emergency")
        assert state["stopped"] is True
        assert "From the command line" in state["reason"]
        control.admin.post("/emergency/release", GO)
        control.svc.maintenance.run_once()
        assert control.auditor.get("/emergency")["stopped"] is False
        assert not halted(control)

    def test_a_lost_order_to_continue_is_sent_again(self, control: ControlRig) -> None:
        control.operator.post("/emergency/stop", STOP)
        control.link.down = True
        assert control.admin.post("/emergency/release", GO)["executor_ok"] is False
        control.link.down = False
        assert halted(control)
        control.svc.maintenance.run_once()
        assert not halted(control)

    def test_a_restored_old_database_cannot_make_old_permits_good(
        self, control: ControlRig
    ) -> None:
        for _ in range(2):
            control.operator.post("/emergency/stop", STOP)
            control.admin.post("/emergency/release", GO)
        agent = control.agent()
        control.sql("UPDATE system_state SET epoch = 0")
        view = agent.act("file.list", {})
        assert view["status"] == "FAILED"
        control.svc.maintenance.run_once()
        agent.act("file.list", {}, expect=200)
        assert control.events("emergency.epoch_raised")


class TestRace:
    def test_a_stop_in_the_middle_of_many_requests(self, control: ControlRig) -> None:
        """No action may start after the answer of the stop, whatever is on its way."""
        policy = control.policy(
            "files", {"effect": "ALLOW", "actions": ["file.*"], "resources": ["workspace:/**"]}
        )
        agents = [control.agent(policy) for _ in range(4)]
        for agent in agents:
            control.workspace(agent)
        done = threading.Event()
        stopped_at: list[float] = []
        late: list[Any] = []

        def work(agent: AgentClient) -> None:
            number = 0
            while not done.is_set():
                number += 1
                began = time.monotonic()
                view = agent.act("file.write", {"path": f"f{number}", "content": "x"})
                if stopped_at and began > stopped_at[0] and view.get("status") != "DENIED":
                    late.append(view)

        threads = [threading.Thread(target=work, args=(a,)) for a in agents]
        for t in threads:
            t.start()
        time.sleep(0.8)
        report = control.operator.post("/emergency/stop", STOP)
        stopped_at.append(time.monotonic())
        files = sum(len(list(control.workspace(a).iterdir())) for a in agents)
        time.sleep(0.5)
        done.set()
        for t in threads:
            t.join(20)
        after = sum(len(list(control.workspace(a).iterdir())) for a in agents)
        assert report["complete"] is True
        assert files > 0
        assert after == files, "a file appeared after the stop"
        assert late == []

    def test_a_suspension_in_the_middle_of_many_requests(self, control: ControlRig) -> None:
        agent = control.agent()
        folder = control.workspace(agent)
        done = threading.Event()

        def work(name: str) -> None:
            number = 0
            while not done.is_set():
                number += 1
                agent.act("file.write", {"path": f"{name}{number}", "content": "x"})

        threads = [threading.Thread(target=work, args=(n,)) for n in "abc"]
        for t in threads:
            t.start()
        time.sleep(0.5)
        body = {"status": "SUSPENDED", "reason": "Test."}
        control.operator.post(f"/agents/{agent.id}/status", body)
        files = len(list(folder.iterdir()))
        time.sleep(0.4)
        done.set()
        for t in threads:
            t.join(20)
        assert files > 0
        assert len(list(folder.iterdir())) == files
