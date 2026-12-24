"""Approvals: one yes, for one exact action, for a short time, from a person who may give it."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

import pytest

from .control import AgentClient, ControlRig

CONFIG = {"path": "config/app.txt", "content": "new"}


@pytest.fixture
def agent(control: ControlRig) -> AgentClient:
    client = control.agent()
    folder = control.workspace(client) / "config"
    folder.mkdir()
    (folder / "app.txt").write_text("old")
    return client


def config_file(control: ControlRig, agent: AgentClient) -> Path:
    return control.workspace(agent) / "config" / "app.txt"


def ask(agent: AgentClient, **changes: Any) -> dict[str, Any]:
    view = agent.act("file.write", {**CONFIG, "mode": "overwrite", **changes}, expect=202)
    assert (view["status"], view["decision"]) == ("PENDING_APPROVAL", "REQUIRE_APPROVAL")
    assert isinstance(view, dict)
    return view


class TestNormal:
    def test_nothing_happens_before_the_yes(self, control: ControlRig, agent: AgentClient) -> None:
        view = ask(agent)
        assert view["approval"]["status"] == "PENDING"
        assert config_file(control, agent).read_text() == "old"
        seen = control.pending(agent)
        assert seen["params"]["content"] == "new"
        assert seen["params_complete"] is True
        assert seen["agent"] and seen["risk_level"] and seen["expires_at"]
        assert seen["action"]["policy_refs"]
        assert seen["effects"]["side_effect"] is True
        assert seen["effects"]["consequence"]
        control.decide(seen, note="Looks right.")
        done = agent.result(view["action_id"])
        assert done["status"] == "SUCCEEDED", done
        assert config_file(control, agent).read_text() == "new"
        approved = control.events("approval.approved")[0]
        assert approved["actor"] == "olga"
        assert approved["payload"]["details"]["action_hash"] == seen["action"]["action_hash"]

    @pytest.mark.parametrize("verb", ["reject", "quarantine"])
    def test_no(self, control: ControlRig, agent: AgentClient, verb: str) -> None:
        view = ask(agent)
        control.decide(control.pending(agent), verb, note="No.")
        assert agent.result(view["action_id"])["status"] == "REJECTED"
        assert config_file(control, agent).read_text() == "old"
        status = agent.call("GET", f"/sessions/{agent.session_id}")["status"]
        assert status == ("QUARANTINED" if verb == "quarantine" else "ACTIVE")

    def test_secrets_are_masked_for_the_reviewer(
        self, control: ControlRig, agent: AgentClient
    ) -> None:
        key = "AKIA" + "ZXCVBNMASDFGHJKL"
        ask(agent, content=f"key={key}")
        seen = control.pending(agent)
        assert key not in json.dumps(seen)
        assert seen["params_masked"]
        control.decide(seen)
        agent.result(seen["action_id"])
        assert config_file(control, agent).read_text() == f"key={key}", "the real text is written"


class TestAttacks:
    def test_an_agent_cannot_approve_itself(self, control: ControlRig, agent: AgentClient) -> None:
        view = ask(agent)
        seen = control.pending(agent)
        body = {"action_hash": seen["action"]["action_hash"]}
        for path in (
            f"/api/v1/approvals/{seen['id']}/approve",
            f"/api/v1/approvals/{seen['id']}",
            "/api/v1/approvals",
            "/api/v1/policies",
            "/api/v1/emergency/release",
        ):
            method = "POST" if path.endswith(("approve", "release")) else "GET"
            answer = agent.http.request(method, path, json=body if method == "POST" else None)
            assert answer.status_code == 401, path
        approve = f"/agent/v1/approvals/{seen['id']}/approve"
        assert agent.http.post(approve, json=body).status_code == 404
        assert agent.call("GET", f"/actions/{view['action_id']}")["status"] == "PENDING_APPROVAL"

    def test_an_approval_works_once(self, control: ControlRig, agent: AgentClient) -> None:
        ask(agent)
        seen = control.pending(agent)
        control.decide(seen)
        agent.result(seen["action_id"])
        config_file(control, agent).write_text("changed later")
        for verb in ("approve", "reject", "quarantine"):
            refused = control.decide(seen, verb, expect=409)
            assert refused["error"]["code"] == "APPROVAL_NOT_PENDING"
        assert config_file(control, agent).read_text() == "changed later"

    def test_ten_people_click_at_once(self, control: ControlRig, agent: AgentClient) -> None:
        ask(agent, path="config/log.txt", content="x", mode="append")
        seen = control.pending(agent)
        path = f"/approvals/{seen['id']}/approve"
        body = {"action_hash": seen["action"]["action_hash"]}
        person = control.operator
        codes: list[int] = []

        def click() -> None:
            answer = person.http.post(
                f"/api/v1{path}", json=body, headers={"x-csrf-token": person.csrf}
            )
            codes.append(answer.status_code)

        threads = [threading.Thread(target=click) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert sorted(codes) == [200] + [409] * 9
        agent.result(seen["action_id"])
        assert (config_file(control, agent).parent / "log.txt").read_text() == "x"

    def test_the_end_of_the_time(self, control: ControlRig, agent: AgentClient) -> None:
        view = ask(agent)
        seen = control.pending(agent)
        # Only the clock may do this, so the test moves the signed end time with the real key.
        from datetime import timedelta

        from aegis.core.canonical import canonical_text
        from aegis.core.signing import PURPOSE_APPROVAL_REQUEST, sign
        from aegis.db.models import Action, Approval, utcnow
        from aegis.services import approval_records

        with control.svc.db.begin() as session:
            approval = session.get_one(Approval, seen["id"])
            row = session.get_one(Action, view["action_id"])
            approval.expires_at = utcnow() - timedelta(seconds=1)
            approval.request = canonical_text(
                approval_records.statement(row, approval.id, approval.expires_at, 0)
            )
            approval.request_signature = sign(
                control.svc.gateway.approval_key,
                PURPOSE_APPROVAL_REQUEST,
                {"statement": approval.request},
            )
        assert control.operator.get("/approvals") == []
        refused = control.decide(seen, expect=409)
        assert refused["error"]["code"] == "APPROVAL_EXPIRED"
        assert agent.result(view["action_id"])["status"] == "EXPIRED"
        assert config_file(control, agent).read_text() == "old"
        assert control.events("approval.expired")

    def test_a_longer_time_cannot_be_written_into_the_database(
        self, control: ControlRig, agent: AgentClient
    ) -> None:
        ask(agent)
        seen = control.pending(agent)
        control.sql("UPDATE approvals SET expires_at = expires_at + interval '1 day'")
        assert control.decide(seen, expect=409)["error"]["code"] == "APPROVAL_INVALID"

    @pytest.mark.parametrize(
        "attack",
        [
            """UPDATE actions SET params = replace(params, '"new"', '"evil"')""",
            """UPDATE actions SET params = '{"path":"x","content":"evil","mode":"overwrite"}'""",
            "UPDATE actions SET params = 'no json'",
            "UPDATE actions SET params = NULL",
            "UPDATE actions SET params_hash = repeat('0', 64)",
            "UPDATE actions SET action_type = 'file.delete'",
            "UPDATE approvals SET request_signature = repeat('0', 64)",
            "UPDATE approvals SET request = replace(request, 'file.write', 'file.delete')",
        ],
    )
    def test_a_changed_request_never_runs(
        self, control: ControlRig, agent: AgentClient, attack: str
    ) -> None:
        view = ask(agent)
        seen = control.pending(agent)
        control.sql(attack)
        refused = control.decide(seen, expect=409)
        assert refused["error"]["code"] == "APPROVAL_INVALID"
        assert config_file(control, agent).read_text() == "old"
        assert agent.result(view["action_id"])["status"] == "CANCELLED"
        incident = control.auditor.get("/incidents")[0]
        assert (incident["kind"], incident["severity"]) == ("APPROVAL_TAMPERING", "CRITICAL")

    def test_a_request_cannot_be_moved_to_another_agent(self, control: ControlRig) -> None:
        first, second = control.agent(), control.agent()
        ask(first)
        seen = control.pending(first)
        control.sql(
            "UPDATE actions SET agent_id = %s, session_id = %s", second.id, second.session_id
        )
        control.sql("UPDATE approvals SET agent_id = %s", second.id)
        assert control.decide(seen, expect=409)["error"]["code"] == "APPROVAL_INVALID"
        assert not (control.workspace(second) / "config").exists()

    def test_the_person_must_have_seen_the_same_action(
        self, control: ControlRig, agent: AgentClient
    ) -> None:
        ask(agent)
        seen = control.pending(agent)
        body = {"action_hash": "0" * 64}
        path = f"/approvals/{seen['id']}/approve"
        refused = control.operator.post(path, body, expect=409)
        assert refused["error"]["code"] == "APPROVAL_CHANGED"
        assert control.pending(agent)["status"] == "PENDING"


class TestChecksAgain:
    def test_a_file_that_changed_after_the_question(
        self, control: ControlRig, agent: AgentClient
    ) -> None:
        view = ask(agent)
        config_file(control, agent).write_text("somebody else was faster")
        control.decide(control.pending(agent))
        done = agent.result(view["action_id"])
        assert (done["status"], done["error"]["code"]) == ("FAILED", "PRECONDITION_CHANGED")
        assert config_file(control, agent).read_text() == "somebody else was faster"

    def test_a_policy_that_changed_after_the_question(
        self, control: ControlRig, agent: AgentClient
    ) -> None:
        view = ask(agent)
        policy_id = control.policy_id("workspace-developer")
        found = control.admin.get(f"/policies/{policy_id}")
        document = found["document"]
        document["rules"].append(
            {"id": "freeze", "effect": "DENY", "actions": ["file.write"], "resources": ["**"]}
        )
        body = {"document": document, "comment": "Freeze.", "based_on": found["current_version"]}
        control.admin.post(f"/policies/{policy_id}/versions", body, expect=201)
        refused = control.decide(control.pending(agent), expect=409)
        assert refused["error"]["code"] == "POLICY_CHANGED"
        assert agent.result(view["action_id"])["status"] == "DENIED"
        assert config_file(control, agent).read_text() == "old"

    def test_a_suspension_cancels_the_question(
        self, control: ControlRig, agent: AgentClient
    ) -> None:
        view = ask(agent)
        seen = control.pending(agent)
        body = {"status": "SUSPENDED", "reason": "Break."}
        control.operator.post(f"/agents/{agent.id}/status", body)
        assert control.decide(seen, expect=409)["error"]["code"] == "APPROVAL_NOT_PENDING"
        assert agent.result(view["action_id"])["status"] == "CANCELLED"

    def test_an_emergency_stop_cancels_the_question(
        self, control: ControlRig, agent: AgentClient
    ) -> None:
        ask(agent)
        seen = control.pending(agent)
        report = control.operator.post("/emergency/stop", {"reason": "Test."})
        assert report["approvals_cancelled"] == 1
        assert control.decide(seen, expect=409)["error"]["code"] == "APPROVAL_NOT_PENDING"

    def test_the_question_stays_open_when_nothing_can_run(
        self, control: ControlRig, agent: AgentClient
    ) -> None:
        ask(agent)
        seen = control.pending(agent)
        control.link.down = True
        refused = control.decide(seen, expect=503)
        assert refused["error"]["code"] == "EXECUTOR_UNAVAILABLE"
        control.link.down = False
        control.decide(control.pending(agent))
        assert agent.result(seen["action_id"])["status"] == "SUCCEEDED"

    def test_the_owner_cannot_approve_when_the_policy_says_so(self, control: ControlRig) -> None:
        strict = control.policy(
            "four-eyes",
            {"effect": "REQUIRE_APPROVAL", "actions": ["file.write"], "resources": ["**"]},
            approval={"owner_cannot_approve": True},
        )
        agent = control.agent(strict)  # Ada registers it, so Ada is the owner.
        agent.act("file.write", {"path": "a", "content": "b"}, expect=202)
        seen = control.pending(agent)
        body = {"action_hash": seen["action"]["action_hash"]}
        path = f"/approvals/{seen['id']}"
        assert control.admin.get(path)["you_own_agent"] is True
        refused = control.admin.post(f"{path}/approve", body, expect=403)
        assert refused["error"]["code"] == "OWNER_CANNOT_APPROVE"
        control.decide(seen)
        assert agent.result(seen["action_id"])["status"] == "SUCCEEDED"


class TestPermissionRules:
    def rule(self, control: ControlRig, agent: AgentClient, **rule: Any) -> None:
        seen = control.pending(agent)
        body = {
            "action_hash": seen["action"]["action_hash"],
            "rule": {"hours": 1, "max_uses": 2, "exact_params": False, **rule},
        }
        control.admin.post(f"/approvals/{seen['id']}/approve", body)
        agent.result(seen["action_id"])

    def test_the_same_target_again_for_a_limited_number_of_times(
        self, control: ControlRig, agent: AgentClient
    ) -> None:
        ask(agent)
        self.rule(control, agent)
        for text in ("two", "three"):
            write = {**CONFIG, "content": text, "mode": "overwrite"}
            view = agent.act("file.write", write, expect=200)
            assert "PERMISSION_RULE_APPLIED" in view["reason_codes"]
            assert config_file(control, agent).read_text() == text
        ask(agent, content="four")
        rule = control.auditor.get("/permission-rules")[0]
        assert (rule["uses"], rule["max_uses"], rule["active"]) == (2, 2, False)

    def test_another_target_still_needs_a_person(
        self, control: ControlRig, agent: AgentClient
    ) -> None:
        ask(agent)
        self.rule(control, agent)
        ask(agent, path="config/other.txt", mode="create")

    def test_exact_parameters(self, control: ControlRig, agent: AgentClient) -> None:
        ask(agent)
        self.rule(control, agent, exact_params=True)
        ask(agent, content="different")
        control.decide(control.pending(agent), "reject")
        same = agent.act("file.write", {**CONFIG, "mode": "overwrite"}, expect=200)
        assert "PERMISSION_RULE_APPLIED" in same["reason_codes"]

    def test_a_rule_cannot_open_what_is_forbidden(
        self, control: ControlRig, agent: AgentClient
    ) -> None:
        """A forged row in the database gives no right, and no rule beats a DENY."""
        ask(agent)
        self.rule(control, agent)
        control.sql("UPDATE permission_rules SET resource = 'workspace:/**', max_uses = 100")
        ask(agent, path="config/other.txt", mode="create")

    def test_who_can_make_and_end_a_rule(self, control: ControlRig, agent: AgentClient) -> None:
        ask(agent)
        seen = control.pending(agent)
        rule = {"hours": 1, "max_uses": 5, "exact_params": False}
        control.decide(seen, expect=403, rule=rule)
        assert control.pending(agent)["status"] == "PENDING"
        self.rule(control, agent)
        rule_id = control.auditor.get("/permission-rules")[0]["id"]
        control.auditor.post(f"/permission-rules/{rule_id}/revoke", expect=403)
        control.operator.post(f"/permission-rules/{rule_id}/revoke")
        ask(agent, content="again")
