"""The work of an administrator: agents, policies, budgets, settings and MCP servers."""

from __future__ import annotations

import json
from typing import Any

import pytest

from .conftest import needs_docker
from .control import ControlRig

DEMO_MCP = ["python3", "-I", "/opt/aegis/demo_mcp_server.py"]


class TestRegistry:
    def test_a_new_agent_can_do_nothing(self, control: ControlRig) -> None:
        body = {"name": "New", "provider": "test", "model": "none", "role": "reader"}
        made = control.admin.post("/agents", body, expect=201)
        assert made["authorized_actions"] == made["permitted_resources"] == made["policies"] == []
        assert (made["status"], made["owner"], made["mode"]) == ("ACTIVE", "ada", "ENFORCED")
        from .control import AgentClient

        agent = AgentClient(control.app, made["id"], control.token(made["id"])).start()
        view = agent.act("file.list", {}, expect=403)
        assert "ACTION_NOT_AUTHORIZED" in view["reason_codes"]
        control.admin.post("/agents", body, expect=409)

    @pytest.mark.parametrize(
        ("change", "code"),
        [
            ({"authorized_actions": ["file.raed"]}, "UNKNOWN_ACTION_TYPE"),
            ({"authorized_actions": ["nothing.*"]}, "UNKNOWN_ACTION_TYPE"),
            ({"permitted_resources": ["/etc"]}, "RESOURCE_INVALID"),
            ({"limits": {"max_actions_per_minute": -1}}, "LIMIT_INVALID"),
            ({"limits": {"max_actoins": 1}}, "LIMIT_INVALID"),
        ],
    )
    def test_a_typing_mistake_is_an_error(
        self, control: ControlRig, change: dict[str, Any], code: str
    ) -> None:
        agent = control.agent(start=False)
        refused = control.admin.patch(f"/agents/{agent.id}", change, expect=400)
        assert refused["error"]["code"] == code

    def test_changes_apply_at_once_and_are_recorded(self, control: ControlRig) -> None:
        agent = control.agent()
        agent.act("file.list", {}, expect=200)
        control.admin.patch(f"/agents/{agent.id}", {"authorized_actions": ["file.read"]})
        agent.act("file.list", {}, expect=403)
        event = control.events("agent.updated")[0]["payload"]["details"]
        assert event["before"] == {"authorized_actions": ["*"]}
        assert event["after"] == {"authorized_actions": ["file.read"]}

    def test_a_revoked_agent_never_comes_back(self, control: ControlRig) -> None:
        agent = control.agent()
        path = f"/agents/{agent.id}"
        control.admin.post(f"{path}/status", {"status": "REVOKED", "reason": "Gone."})
        agent.call("GET", "/me", expect=401)
        again = {"status": "ACTIVE", "reason": "Back."}
        control.admin.post(f"{path}/status", again, expect=409)
        control.admin.patch(path, {"role": "x"}, expect=409)
        control.admin.post(f"{path}/tokens", {"name": "x"}, expect=409)
        tokens = control.auditor.get(path)["tokens"]
        assert all(t["revoked_at"] for t in tokens)

    def test_tokens(self, control: ControlRig) -> None:
        agent = control.agent()
        path = f"/agents/{agent.id}/tokens"
        made = control.admin.post(path, {"name": "narrow", "scopes": ["file.read"]}, expect=201)
        from .control import AgentClient

        narrow = AgentClient(control.app, agent.id, made["token"]).start()
        view = narrow.act("file.list", {}, expect=403)
        assert "CREDENTIAL_SCOPE_EXCEEDED" in view["reason_codes"]
        control.operator.post(f"{path}/{made['info']['id']}/revoke", {"reason": "Lost."})
        narrow.call("GET", "/me", expect=401)
        agent.act("file.list", {}, expect=200)

    def test_the_effective_policy_is_the_strictest_of_all(self, control: ControlRig) -> None:
        tight = control.policy("tight", limits={"max_actions_per_minute": 7})
        agent = control.agent(
            control.policy_id("workspace-developer"), tight, limits={"max_actions_per_hour": 9}
        )
        found = control.auditor.get(f"/agents/{agent.id}/effective-policy")
        assert found["limits"]["max_actions_per_minute"] == 7
        assert found["limits"]["max_actions_per_hour"] == 9
        assert found["limits"]["max_depth"] == 5
        assert [p.split("@")[0] for p in found["policies"]] == [
            "baseline",
            "tight",
            "workspace-developer",
            "agent-limits",
        ]

    def test_workspace_files(self, control: ControlRig) -> None:
        agent = control.agent()
        path = f"/agents/{agent.id}/workspace"
        control.admin.put(f"{path}/file", {"path": "in/task.txt", "content": "Do this."})
        assert control.auditor.call("GET", path, params={"path": "in"})["entries"] == [
            {"name": "task.txt", "kind": "file", "size": 8}
        ]
        control.auditor.call("GET", f"{path}/file", params={"path": "in/task.txt"}, expect=403)
        seen = control.operator.call("GET", f"{path}/file", params={"path": "in/task.txt"})
        assert (seen["content"], seen["binary"]) == ("Do this.", False)
        assert control.events("workspace.read")[0]["resource"] == "workspace:/in/task.txt"
        for bad in ("../x", "/etc/passwd", "in/../../x"):
            for method, more in (
                ("GET", {"params": {"path": bad}}),
                ("PUT", {"json": {"path": bad, "content": "x"}}),
            ):
                answer = control.admin.http.request(
                    method,
                    f"/api/v1{path}/file",
                    headers={"x-csrf-token": control.admin.csrf},
                    **more,
                )
                assert answer.status_code == 409, answer.text


class TestPolicies:
    def test_versions_never_change(self, control: ControlRig) -> None:
        policy_id = control.policy("mine", {"effect": "ALLOW", "actions": ["file.list"]})
        path = f"/policies/{policy_id}"
        first = control.auditor.get(path)
        document = first["document"]
        document["rules"][0]["actions"] = ["file.read"]
        body = {"document": document, "comment": "Read only.", "based_on": 1}
        second = control.admin.post(f"{path}/versions", body, expect=201)
        assert second["current_version"] == 2
        lost = control.admin.post(f"{path}/versions", body, expect=409)
        assert lost["error"]["code"] == "POLICY_VERSION_CONFLICT"
        same = control.admin.post(f"{path}/versions", {**body, "based_on": 2}, expect=409)
        assert same["error"]["code"] == "NO_CHANGE"
        versions = control.auditor.get(f"{path}/versions")
        assert [v["version"] for v in versions] == [2, 1]
        assert versions[1]["document"]["rules"][0]["actions"] == ["file.list"]
        assert versions[0]["created_by"] == "ada"

    def test_mistakes_are_named(self, control: ControlRig) -> None:
        document = {
            "rules": [
                {"id": "a", "effect": "ALOW", "actions": ["file.read"]},
                {"id": "b", "effect": "ALLOW", "actions": ["file.raed"]},
            ]
        }
        refused = control.admin.post("/policies", {"name": "x", "document": document}, expect=400)
        assert refused["error"]["code"] == "POLICY_INVALID"
        assert "rules.0.effect" in json.dumps(refused["error"]["details"])
        checked = control.auditor.post("/policies/check", {"document": document})
        assert checked["ok"] is False and checked["problems"]
        wide = {"rules": [{"id": "a", "effect": "ALLOW", "actions": ["*"], "resources": ["**"]}]}
        found = control.auditor.post("/policies/check", {"document": wide})
        assert found["ok"] is True and "every target" in found["warnings"][0]

    def test_archive(self, control: ControlRig) -> None:
        policy_id = control.policy("old", {"effect": "ALLOW", "actions": ["file.list"]})
        agent = control.agent(policy_id, start=False)
        control.admin.post(f"/policies/{policy_id}/archive", expect=409)
        control.admin.put(f"/agents/{agent.id}/policies", {"policy_ids": []})
        control.admin.post(f"/policies/{policy_id}/archive")
        assert "old" not in [p["name"] for p in control.auditor.get("/policies")]
        assert "old" in [p["name"] for p in control.auditor.get("/policies", archived=True)]
        body = {"policy_ids": [policy_id]}
        control.admin.put(f"/agents/{agent.id}/policies", body, expect=409)

    def test_the_baseline_always_applies(self, control: ControlRig) -> None:
        baseline = control.policy_id("baseline")
        control.admin.post(f"/policies/{baseline}/archive", expect=409)
        agent = control.agent(start=False)
        body = {"policy_ids": [baseline]}
        control.admin.put(f"/agents/{agent.id}/policies", body, expect=400)

    def test_simulation_runs_nothing_and_saves_nothing(self, control: ControlRig) -> None:
        agent = control.agent()
        before = control.sql("SELECT count(*) FROM actions")
        body = {
            "agent_id": agent.id,
            "action": "file.write",
            "params": {"path": "a.txt", "content": "x"},
        }
        assert control.auditor.post("/policies/simulate", body)["decision"] == "ALLOW"
        draft = {"rules": [{"id": "no", "effect": "DENY", "actions": ["file.write"]}]}
        found = control.auditor.post("/policies/simulate", {**body, "document": draft})
        assert found["decision"] == "DENY"
        assert any(r["code"] == "RULE_DENY" for r in found["reasons"])
        bad = {**body, "params": {"path": "../../etc/passwd", "content": "x"}}
        found = control.auditor.post("/policies/simulate", bad)
        assert "PATH_OUTSIDE_WORKSPACE" in [r["code"] for r in found["reasons"]]
        broken = {**body, "params": {"path": 5}}
        refused = control.auditor.post("/policies/simulate", broken, expect=400)
        assert refused["error"]["code"] == "MALFORMED_ACTION"
        assert control.sql("SELECT count(*) FROM actions") == before
        assert not (control.workspace(agent) / "a.txt").exists()

    def test_a_simulation_of_an_old_policy_with_a_new_text(self, control: ControlRig) -> None:
        agent = control.agent()
        policy_id = control.policy_id("workspace-developer")
        empty: dict[str, Any] = {"rules": []}
        body = {
            "agent_id": agent.id, "action": "file.list", "params": {},
            "policy_id": policy_id, "document": empty,
        }  # fmt: skip
        found = control.auditor.post("/policies/simulate", body)
        assert found["decision"] == "DENY"
        assert "NO_MATCHING_RULE" in [r["code"] for r in found["reasons"]]

    def test_schema_and_templates(self, control: ControlRig) -> None:
        assert "rules" in control.auditor.get("/policies/schema")["properties"]
        names = {t["name"] for t in control.auditor.get("/policies/templates")}
        assert {"read-only", "workspace-developer"} <= names

    def test_two_people_save_at_the_same_time(self, control: ControlRig) -> None:
        import threading

        policy_id = control.policy("race", {"effect": "ALLOW", "actions": ["file.list"]})
        admin = control.admin
        codes: list[int] = []

        def save(number: int) -> None:
            document = {"rules": [], "limits": {"max_actions_per_minute": number}}
            body = {"document": document, "comment": "Mine.", "based_on": 1}
            path = f"/api/v1/policies/{policy_id}/versions"
            answer = admin.http.post(path, json=body, headers={"x-csrf-token": admin.csrf})
            codes.append(answer.status_code)

        threads = [threading.Thread(target=save, args=(n,)) for n in range(1, 6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert sorted(codes) == [201, 409, 409, 409, 409]


BUDGET = {"name": "All", "scope": "ALL", "target": None, "period": "DAY", "limit_usd": "5"}


class TestMoney:
    def test_budgets(self, control: ControlRig) -> None:
        made = control.admin.post("/costs/budgets", BUDGET, expect=201)
        assert (made["limit_usd"], made["spent_usd"], made["target_label"]) == (5, 0, "Everything")
        control.admin.post("/costs/budgets", BUDGET, expect=409)
        path = f"/costs/budgets/{made['id']}"
        changed = control.admin.put(path, {**BUDGET, "limit_usd": "2.5", "enabled": False})
        assert (changed["limit_usd"], changed["enabled"]) == (2.5, False)
        event = control.events("budget.changed")[0]["payload"]["details"]
        assert float(event["before"]["limit_usd"]) == 5
        for wrong in (
            {**BUDGET, "name": "b", "limit_usd": "-1"},
            {**BUDGET, "name": "b", "limit_usd": "NaN"},
            {**BUDGET, "name": "b", "scope": "AGENT"},
            {**BUDGET, "name": "b", "scope": "PROJECT"},
        ):
            answer = control.admin.post("/costs/budgets", wrong, expect=None)
            assert "error" in answer, wrong

    def test_confirmed_and_estimated_money_stay_apart(self, control: ControlRig) -> None:
        bill = {
            "provider": "anthropic",
            "period_start": "2026-01-01T00:00:00Z",
            "period_end": "2099-01-01T00:00:00Z",
            "usd": "12.34",
            "note": "Invoice 1",
        }
        control.admin.post("/costs/bills", bill, expect=201)
        found = control.auditor.get("/costs")
        assert (found["confirmed_usd"], found["estimated_usd"]) == (12.34, 0)
        assert control.auditor.get("/costs", demo=True)["confirmed_usd"] == 0
        assert control.auditor.get("/costs/bills")[0]["usd"] == 12.34
        backwards = {**bill, "period_end": "2025-01-01T00:00:00Z"}
        control.admin.post("/costs/bills", backwards, expect=400)


class TestSettings:
    def test_risk(self, control: ControlRig) -> None:
        found = control.auditor.get("/settings/risk")
        assert found["version"] == 0
        assert found["value"] == found["defaults"]
        value = found["value"]
        value["levels"]["moderate"] = 5
        saved = control.admin.put("/settings/risk", {"value": value})
        assert (saved["version"], saved["value"]["levels"]["moderate"]) == (1, 5)
        value["levels"]["moderate"] = 90
        refused = control.admin.put("/settings/risk", {"value": value}, expect=400)
        assert refused["error"]["code"] == "SETTING_INVALID"
        control.admin.put("/settings/risk", {"value": {"unknown": 1}}, expect=400)
        assert control.events("settings.changed")

    def test_prices(self, control: ControlRig) -> None:
        assert control.auditor.get("/settings/prices")["defaults"]["prices"]
        price = {"input": "1", "output": "2"}
        saved = control.admin.put("/settings/prices", {"value": {"prices": {"openai/x": price}}})
        assert "openai/x" in saved["value"]["prices"]
        for wrong in (
            {"prices": {"openai/x": {**price, "input": "-1"}}},
            {"pricess": {}},
        ):
            control.admin.put("/settings/prices", {"value": wrong}, expect=400)


@needs_docker
class TestMcpServers:
    def register(self, control: ControlRig) -> dict[str, Any]:
        seen = control.admin.post("/mcp-servers/look", {"argv": DEMO_MCP})
        assert {t["name"] for t in seen["tools"]}
        body = {"argv": DEMO_MCP, "approved_hash": seen["tools_hash"], "description": "Demo"}
        made = control.admin.put("/mcp-servers/demo", body)
        assert made["status"] == "ACTIVE"
        assert isinstance(made, dict)
        return made

    def allow(self, control: ControlRig) -> str:
        return control.policy(
            "mcp", {"effect": "ALLOW", "actions": ["mcp.call"], "resources": ["mcp:demo/**"]}
        )

    def test_a_tool_call(self, control: ControlRig) -> None:
        made = self.register(control)
        agent = control.agent(self.allow(control))
        tool = made["tools"][0]
        required = tool["input_schema"].get("properties", {})
        arguments = {k: 1 if v.get("type") != "string" else "x" for k, v in required.items()}
        call = {"server": "demo", "tool": tool["name"], "arguments": arguments}
        view = agent.act("mcp.call", call)
        assert view["status"] == "SUCCEEDED", view
        unknown = agent.act("mcp.call", {**call, "tool": "nothing"}, expect=403)
        assert unknown["reason_codes"]
        other = agent.act("mcp.call", {**call, "server": "other"}, expect=403)
        assert other["reason_codes"]
        control.admin.post("/mcp-servers/demo/disable")
        off = agent.act("mcp.call", call, expect=403)
        assert "MCP_NOT_AVAILABLE" in off["reason_codes"]
        control.admin.post("/mcp-servers/demo/enable")
        assert agent.act("mcp.call", call)["status"] == "SUCCEEDED"

    def test_wrong_arguments_never_reach_the_server(self, control: ControlRig) -> None:
        made = self.register(control)
        agent = control.agent(self.allow(control))
        tool = made["tools"][0]["name"]
        call = {"server": "demo", "tool": tool, "arguments": {"unknown_field": [1, 2]}}
        view = agent.act("mcp.call", call)
        assert view["status"] in ("DENIED", "FAILED")

    def test_other_tools_switch_the_server_off(self, control: ControlRig) -> None:
        made = self.register(control)
        agent = control.agent(self.allow(control))
        control.sql("UPDATE mcp_servers SET tools_hash = repeat('0', 64)")
        call = {"server": "demo", "tool": made["tools"][0]["name"], "arguments": {}}
        view = agent.act("mcp.call", call)
        assert view["status"] in ("DENIED", "FAILED")
        if view["status"] == "FAILED":
            assert control.auditor.get("/mcp-servers")[0]["status"] == "CHANGED"
            refused = control.admin.post("/mcp-servers/demo/enable", expect=409)
            assert refused["error"]["code"] == "MCP_TOOLS_CHANGED"
            assert "mcp_tools_changed" in {
                i["kind"].lower() for i in control.auditor.get("/incidents")
            }

    def test_the_approved_tools_must_be_the_real_ones(self, control: ControlRig) -> None:
        body = {"argv": DEMO_MCP, "approved_hash": "0" * 64}
        refused = control.admin.put("/mcp-servers/demo", body, expect=409)
        assert refused["error"]["code"] == "MCP_TOOLS_CHANGED"
        assert control.auditor.get("/mcp-servers") == []


class TestOverview:
    def test_real_numbers(self, control: ControlRig) -> None:
        agent = control.agent()
        agent.act("file.list", {}, expect=200)
        agent.act("file.read", {"path": "../x"}, expect=403)
        agent.act("file.write", {"path": "config/a", "content": "x"}, expect=202)
        control.svc.maintenance.run_once()
        found = control.auditor.get("/overview")
        assert (found["agents_active"], found["agents_total"], found["sessions_open"]) == (1, 1, 1)
        assert (found["actions_allowed"], found["actions_blocked"]) == (1, 1)
        assert (found["approvals_pending"], found["actions_asked"]) == (1, 1)
        assert len(found["hours"]) == 24
        assert sum(h["allowed"] + h["approval"] + h["blocked"] for h in found["hours"]) == 3
        assert [r["action_type"] for r in found["recent"]] == [
            "file.write",
            "file.read",
            "file.list",
        ]
        parts = {p["name"]: p["ok"] for p in found["health"]["parts"]}
        assert parts["Database"] and parts["Executor"] and parts["Background work"]

    def test_demo_and_real_never_mix(self, control: ControlRig) -> None:
        demo = control.agent(is_demo=True)
        demo.act("file.read", {"path": "../x"}, expect=403)
        demo.act("file.write", {"path": "config/a", "content": "x"}, expect=202)
        real = control.auditor.get("/overview")
        assert (real["agents_total"], real["actions_blocked"], real["alerts_open"]) == (0, 0, 0)
        assert real["recent"] == []
        for path in ("/agents", "/approvals", "/incidents", "/sessions"):
            assert control.auditor.get(path) == [], path
            assert control.auditor.get(path, demo=True), path
        assert control.auditor.get("/actions")["items"] == []
        assert control.auditor.get("/audit", demo=False, event_type="action.")["items"] == []
        assert control.auditor.get("/overview", demo=True)["actions_blocked"] == 1

    def test_an_agent_cannot_change_from_demo_to_real(self, control: ControlRig) -> None:
        demo = control.agent(is_demo=True, start=False)
        control.admin.patch(f"/agents/{demo.id}", {"is_demo": False}, expect=422)

    def test_the_executor_page(self, control: ControlRig) -> None:
        found = control.auditor.get("/executor")
        assert found["reachable"] is True
        assert found["limits"]
        control.link.down = True
        assert control.auditor.get("/executor")["reachable"] is False

    def test_integrations_are_honest(self, control: ControlRig) -> None:
        control.svc.maintenance.run_once()
        rows = {r["id"]: r for r in control.auditor.get("/integrations")}
        assert rows["gemini"]["level"] == rows["frameworks"]["level"] == "PLANNED"
        assert rows["observed"]["level"] == "OBSERVED"
        assert rows["mcp-clients"]["level"] == "PARTLY_ENFORCED"
        assert "Off" in rows["anthropic"]["state"], "no key is set in the tests"


class TestIncidents:
    def test_a_person_handles_an_incident(self, control: ControlRig) -> None:
        agent = control.agent()
        agent.act("file.read", {"path": "../../etc/shadow"}, expect=403)
        found = control.operator.get("/incidents", open_only=True)[0]
        path = f"/incidents/{found['id']}"
        done = control.operator.patch(path, {"status": "FALSE_ALARM", "note": "A test."})
        assert (done["status"], done["handled_by"]) == ("FALSE_ALARM", "olga")
        assert control.operator.get("/incidents", open_only=True) == []
        agent.act("file.read", {"path": "../../etc/shadow"}, expect=403)
        assert len(control.operator.get("/incidents")) == 2, "it opens again"

    def test_an_agent_that_only_reports(self, control: ControlRig) -> None:
        agent = control.agent(mode="OBSERVED", start=False)
        refused = agent.call("POST", "/sessions", json={}, expect=409)
        assert refused["error"]["code"] == "AGENT_OBSERVED"
        key = "AKIA" + "QWERTYUIOPASDFGH"
        body = {
            "action": "file.read",
            "resource": "somewhere/else",
            "outcome": "SUCCEEDED",
            "details": {"note": f"key {key}", "enforced": True, "reported_by_agent": False},
        }
        agent.call("POST", "/observations", json=body, expect=201)
        event = control.events("observation.received")[0]
        marks = event["payload"]["details"]
        assert (marks["enforced"], marks["reported_by_agent"]) == (False, True)
        assert event["agent_id"] == agent.id
        assert key not in json.dumps(event)
        assert event["decision"] is None, "AEGIS did not decide anything here"
