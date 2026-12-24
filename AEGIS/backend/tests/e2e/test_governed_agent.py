"""The governed agent as its own program, with a local stand-in for the Claude API.

Four programs work together: the agent, the control plane, the executor and the stand-in. The real
Claude API was not used in this test.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
import scenarios

from tests.integration.postgres import Server
from tests.integration.test_cli import PASSWORD, Machine

ROOT = Path(__file__).resolve().parents[3]
API_KEY = "stand-in-key-that-is-not-real"


def stream(blocks: list[dict[str, Any]], stop: str) -> bytes:
    """An answer in the streaming format of the Claude API."""
    start = {
        "id": "msg", "type": "message", "role": "assistant", "model": "claude-test", "content": [],
        "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 50, "output_tokens": 1},
    }  # fmt: skip
    events: list[tuple[str, dict[str, Any]]] = [("message_start", {"message": start})]
    for index, block in enumerate(blocks):
        empty = {**block}
        deltas = []
        if block["type"] == "thinking":
            empty["signature"] = ""
            deltas = [{"type": "signature_delta", "signature": block["signature"]}]
        elif block["type"] == "tool_use":
            empty["input"] = {}
            deltas = [{"type": "input_json_delta", "partial_json": json.dumps(block["input"])}]
        else:
            empty["text"] = ""
            deltas = [{"type": "text_delta", "text": block["text"]}]
        events.append(("content_block_start", {"index": index, "content_block": empty}))
        events += [("content_block_delta", {"index": index, "delta": d}) for d in deltas]
        events.append(("content_block_stop", {"index": index}))
    end = {"stop_reason": stop, "stop_sequence": None}
    events.append(("message_delta", {"delta": end, "usage": {"output_tokens": 30}}))
    events.append(("message_stop", {}))
    return "".join(
        f"event: {n}\ndata: {json.dumps({'type': n, **d})}\n\n" for n, d in events
    ).encode()


THOUGHT = {"type": "thinking", "thinking": "", "signature": "c2lnbmVkLWJ5LXRoZS1wcm92aWRlcg=="}


def tool(number: int, name: str, **arguments: Any) -> dict[str, Any]:
    return {"type": "tool_use", "id": f"toolu_{number}", "name": name, "input": arguments}


ANSWERS = [
    stream([THOUGHT, tool(1, "file_read", path="notes.txt")], "tool_use"),
    stream(
        [
            tool(2, "file_write", path="summary.txt", content="Two plants."),
            tool(3, "file_read", path="../../etc/passwd"),
        ],
        "tool_use",
    ),
    stream([{"type": "text", "text": "I wrote the summary. One call was blocked."}], "end_turn"),
]


@pytest.fixture
def claude() -> Iterator[tuple[str, list[dict[str, Any]]]]:
    seen: list[dict[str, Any]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            size = int(self.headers.get("content-length") or 0)
            body = json.loads(self.rfile.read(size))
            seen.append({"headers": {k.lower(): v for k, v in self.headers.items()}, "body": body})
            content = ANSWERS[len(seen) - 1]
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def log_message(self, *args: Any) -> None:
            pass

    http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=http.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{http.server_address[1]}", seen
    http.shutdown()


def test_the_whole_way(
    postgres: Server, tmp_path: Path, claude: tuple[str, list[dict[str, Any]]]
) -> None:
    address, seen = claude
    machine = Machine(postgres, tmp_path)
    try:
        machine.run("migrate")
        machine.run("create-user", "admin", "--password-stdin", text=PASSWORD + "\n")
        # Only the executor gets the key of the provider.
        key = {"ANTHROPIC_API_KEY": API_KEY, "ANTHROPIC_BASE_URL": address}
        machine.env.update(key)
        machine.start("executor", machine.executor)
        for name in key:
            del machine.env[name]
        machine.start("serve", machine.api)
        url = f"http://localhost:{machine.api}"
        boss = scenarios.Person(url, "admin", PASSWORD)
        prices = boss.call("GET", "/settings/prices")["value"]
        prices["prices"]["anthropic/claude-test"] = {"input": "4", "output": "20"}
        boss.call("PUT", "/settings/prices", {"value": prices})
        policy = {
            "name": "model-and-files",
            "document": {
                "rules": [
                    {"id": "model", "effect": "ALLOW", "actions": ["llm.invoke"],
                     "resources": ["llm:anthropic/claude-test"]},
                    {"id": "files", "effect": "ALLOW", "actions": ["file.*"],
                     "resources": ["workspace:/**"]},
                ]
            },
        }  # fmt: skip
        policy_id = boss.call("POST", "/policies", policy)["id"]
        agent = {
            "name": "Writer", "provider": "anthropic", "model": "claude-test", "role": "writer",
            "authorized_actions": ["llm.invoke", "file.*"], "permitted_resources": ["**"],
            "policy_ids": [policy_id],
        }  # fmt: skip
        agent_id = boss.call("POST", "/agents", agent)["id"]
        token = boss.call("POST", f"/agents/{agent_id}/tokens", {"name": "t"})["token"]
        note = {"path": "notes.txt", "content": "Buy two plants."}
        boss.call("PUT", f"/agents/{agent_id}/workspace/file", note)

        done = subprocess.run(
            [sys.executable, str(ROOT / "agents/governed_agent.py"), "Summarize notes.txt", "--wait", "0"],
            env={
                "PATH": os.environ["PATH"],
                "PYTHONPATH": str(ROOT / "sdk/python"),
                "AEGIS_URL": url,
                "AEGIS_TOKEN": token,
            },
            capture_output=True, text=True, timeout=60, check=False,
        )  # fmt: skip
        assert done.returncode == 0, done.stdout + done.stderr
        assert "I wrote the summary." in done.stdout
        assert "End: DONE. Turns: 3. Actions: 6." in done.stdout

        folder = machine.folder / "workspaces" / agent_id
        assert (folder / "summary.txt").read_text() == "Two plants."
        # The provider gets its own signed block back without a change, and the results.
        second = seen[1]["body"]["messages"]
        assert second[1]["content"][0] == THOUGHT
        assert "Buy two plants." in second[2]["content"][0]["content"]
        third = seen[2]["body"]["messages"][4]["content"]
        assert [r["is_error"] for r in third] == [False, True]
        assert "PATH_OUTSIDE_WORKSPACE" in third[1]["content"]
        assert seen[0]["headers"]["authorization"] == f"Bearer {API_KEY}"

        costs = boss.call("GET", "/costs")
        assert (costs["calls"], costs["input_tokens"], costs["output_tokens"]) == (3, 150, 90)
        assert costs["estimated_usd"] == pytest.approx((150 * 4 + 90 * 20) / 1_000_000)
        assert costs["confirmed_usd"] == 0
        # The key is nowhere outside the executor.
        everything = boss.ask("GET", "/audit/export", format="json").text
        logs = "".join((machine.folder / f"{n}.log").read_text() for n in ("serve", "executor"))
        assert API_KEY not in everything + logs + done.stdout + done.stderr
        assert token not in everything + logs
        boss.close()
    finally:
        machine.close()
