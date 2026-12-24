"""AEGIS as an MCP server: the same rules for every client."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Awaitable, Callable
from typing import Any

import anyio
import httpx
import pytest
from mcp import Client
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

from aegis.api.mcp_door import tool_name

from .conftest import Live, needs_docker
from .control import AgentClient
from .test_admin import DEMO_MCP


def talk[T](live: Live, token: str, work: Callable[[Client], Awaitable[T]]) -> T:
    """Use the official MCP client over a real connection."""

    async def run() -> T:
        async with (
            create_mcp_http_client(headers={"authorization": f"Bearer {token}"}) as http,
            Client(streamable_http_client(f"{live.url}/mcp", http_client=http)) as client,
        ):
            return await work(client)

    return anyio.run(run)


def call(live: Live, agent: AgentClient, name: str, arguments: dict[str, Any]) -> Any:
    return talk(live, agent.token, lambda client: client.call_tool(name, arguments))


def names(live: Live, agent: AgentClient) -> set[str]:
    async def work(client: Client) -> set[str]:
        return {t.name for t in (await client.list_tools()).tools}

    return talk(live, agent.token, work)


class TestDoor:
    def test_only_agents_with_a_good_token(self, live: Live) -> None:
        agent = live.agent(start=False)
        hello = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
        accept = {"accept": "application/json, text/event-stream"}
        for headers in ({}, {"authorization": "Bearer x"}, {"cookie": "aegis_session=x"}):
            answer = httpx.post(f"{live.url}/mcp", json=hello, headers=accept | headers)
            assert answer.status_code == 401
            assert answer.headers["www-authenticate"] == "Bearer"
        good = accept | {"authorization": f"Bearer {agent.token}"}
        evil = {"origin": "https://evil.example"}
        assert httpx.post(f"{live.url}/mcp", json=hello, headers=good | evil).status_code == 403
        host = {"host": "evil.example"}
        assert httpx.post(f"{live.url}/mcp", json=hello, headers=good | host).status_code == 400

    def test_the_client_sees_only_what_the_agent_is_registered_for(self, live: Live) -> None:
        wide = names(live, live.agent(start=False))
        assert {"file_read", "shell_exec", "http_request", "aegis_action_status"} <= wide
        assert not {"llm_invoke", "mcp_call", "email_send", "payment_transfer"} & wide
        narrow = live.agent(actions=("file.read", "file.list"), start=False)
        assert names(live, narrow) == {"file_read", "file_list", "aegis_action_status"}
        token = live.token(narrow.id, scopes=["file.list"])
        narrow.token = token
        assert names(live, narrow) == {"file_list", "aegis_action_status"}

    def test_calls_take_the_normal_way(self, live: Live) -> None:
        agent = live.agent(start=False)
        done = call(live, agent, "file_write", {"path": "a.txt", "content": "hi"})
        assert done.is_error is False
        read = call(live, agent, "file_read", {"path": "a.txt"})
        assert json.loads(read.content[0].text)["content"] == "hi"
        assert read.structured_content["decision"] == "ALLOW"
        for name, arguments, code in (
            ("file_read", {"path": "../../etc/passwd"}, "PATH_OUTSIDE_WORKSPACE"),
            ("file_read", {"path": 7}, "MALFORMED_ACTION"),
            ("give_me_root", {}, "UNKNOWN_ACTION_TYPE"),
            ("llm_invoke", {}, "UNKNOWN_ACTION_TYPE"),
        ):
            view = call(live, agent, name, arguments)
            assert view.is_error is True, name
            assert code in view.structured_content["reason_codes"], name
        rows = live.auditor.get("/actions")["items"]
        assert len(rows) == 6
        assert len({r["session_id"] for r in rows}) == 1, "all calls share one session"

    def test_a_person_decides_while_the_client_waits(self, live: Live) -> None:
        agent = live.agent(start=False)

        def approve() -> None:
            end = time.monotonic() + 10
            while not live.operator.get("/approvals"):
                assert time.monotonic() < end
                time.sleep(0.05)
            live.decide(live.pending(agent))

        thread = threading.Thread(target=approve)
        thread.start()
        done = call(live, agent, "file_write", {"path": "config/a.txt", "content": "x"})
        thread.join()
        assert done.is_error is False
        assert done.structured_content["status"] == "SUCCEEDED"

    def test_nobody_decides(self, live: Live) -> None:
        agent = live.agent(start=False)
        view = call(live, agent, "file_write", {"path": "config/a.txt", "content": "x"})
        facts = view.structured_content
        assert facts["status"] == "PENDING_APPROVAL"
        assert "did not run" in view.content[0].text
        live.decide(live.pending(agent), "reject")
        later = call(live, agent, "aegis_action_status", {"action_id": facts["action_id"]})
        assert later.structured_content["status"] == "REJECTED"
        other = live.agent(start=False)
        stolen = call(live, other, "aegis_action_status", {"action_id": facts["action_id"]})
        assert stolen.is_error is True and "NOT_FOUND" in stolen.content[0].text
        for strange in ("' OR 1=1", "", "\x00", "9" * 5000):
            view = call(live, other, "aegis_action_status", {"action_id": strange})
            assert view.is_error is True and "INVALID_VALUE" in view.content[0].text

    def test_stop_and_suspension(self, live: Live) -> None:
        agent = live.agent(start=False)
        call(live, agent, "file_list", {})
        body = {"status": "SUSPENDED", "reason": "Test."}
        live.operator.post(f"/agents/{agent.id}/status", body)
        view = call(live, agent, "file_list", {})
        assert view.is_error is True and "AGENT_NOT_ACTIVE" in view.content[0].text
        other = live.agent(start=False)
        live.operator.post("/emergency/stop", {"reason": "Test."})
        view = call(live, other, "file_list", {})
        assert view.is_error is True and "EMERGENCY_STOP_ACTIVE" in view.content[0].text

    def test_an_agent_that_only_reports_gets_no_tools(self, live: Live) -> None:
        agent = live.agent(mode="OBSERVED", start=False)
        assert names(live, agent) == {"aegis_action_status"} or names(live, agent) == set()
        assert call(live, agent, "file_list", {}).is_error is True


@needs_docker
class TestServersBehindAegis:
    def test_a_tool_of_a_registered_server(self, live: Live) -> None:
        seen = live.admin.post("/mcp-servers/look", {"argv": DEMO_MCP})
        body = {"argv": DEMO_MCP, "approved_hash": seen["tools_hash"]}
        live.admin.put("/mcp-servers/demo", body)
        policy = live.policy(
            "demo", {"effect": "ALLOW", "actions": ["mcp.call"], "resources": ["mcp:demo/count_*"]}
        )
        agent = live.agent(policy, start=False)
        assert {"demo__count_words", "demo__delete_everything"} <= names(live, agent)
        done = call(live, agent, "demo__count_words", {"text": "one two three"})
        assert done.is_error is False and "3" in done.content[0].text
        blocked = call(live, agent, "demo__delete_everything", {})
        assert blocked.is_error is True
        assert "NO_MATCHING_RULE" in blocked.structured_content["reason_codes"]
        narrow = live.agent(policy, resources=("mcp:demo/count_words",), start=False)
        assert "demo__delete_everything" not in names(live, narrow)


@pytest.mark.parametrize(
    ("server", "tool"),
    [("a", "b.c"), ("s" * 60, "t" * 60), ("s" * 60, "t" * 61), ("a", "b/c"), ("a", "b c")],
)
def test_tool_names_fit_every_client(server: str, tool: str) -> None:
    name = tool_name(server, tool)
    assert len(name) <= 64 and name.replace("_", "").replace("-", "").isalnum()
    assert name != tool_name(server, tool + "x")
