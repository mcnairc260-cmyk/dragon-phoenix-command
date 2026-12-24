"""HTTP requests and model providers. All servers in these tests run on this computer."""

from __future__ import annotations

import json
import socket
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from aegis.executor import web_request
from aegis.executor.web_request import is_public

from .conftest import ExecutorRig, make_rig


@dataclass
class Server:
    port: int
    seen: list[dict[str, Any]] = field(default_factory=list)
    replies: dict[str, Any] = field(default_factory=dict)

    @property
    def url(self) -> str:
        return f"http://localhost:{self.port}"


@pytest.fixture
def server() -> Iterator[Server]:
    state = Server(0)

    class Handler(BaseHTTPRequestHandler):
        def _answer(self) -> None:
            size = int(self.headers.get("content-length") or 0)
            body = self.rfile.read(size).decode()
            state.seen.append(
                {
                    "method": self.command,
                    "path": self.path,
                    "headers": dict(self.headers.items()),
                    "body": body,
                }
            )
            reply = state.replies.get(self.path.split("?")[0])
            if callable(reply):
                reply(self)
                return
            status, headers, content = reply or (200, {"Content-Type": "text/plain"}, b"hello")
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(content)

        do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = do_HEAD = _answer

        def log_message(self, *args: Any) -> None:
            pass

    http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    http.daemon_threads = True
    state.port = http.server_address[1]
    threading.Thread(target=http.serve_forever, daemon=True).start()
    yield state
    http.shutdown()


@pytest.fixture
def web(tmp_path: Path, server: Server) -> ExecutorRig:
    return make_rig(tmp_path, private_hosts=[f"localhost:{server.port}"])


class TestDestinations:
    @pytest.mark.parametrize(
        ("address", "public"),
        [
            ("93.184.215.14", True),
            ("2606:2800:21f:cb07:6820:80da:af6b:8b2c", True),
            ("127.0.0.1", False),
            ("10.1.2.3", False),
            ("172.16.0.1", False),
            ("192.168.1.1", False),
            ("169.254.169.254", False),
            ("100.64.0.1", False),
            ("0.0.0.0", False),
            ("224.0.0.1", False),
            ("255.255.255.255", False),
            ("198.18.0.1", False),
            ("192.0.2.1", False),
            ("240.0.0.1", False),
            ("::1", False),
            ("::", False),
            ("fe80::1", False),
            ("fd00::1", False),
            ("ff02::1", False),
            ("::ffff:127.0.0.1", False),
            ("::ffff:169.254.169.254", False),
            ("2002:7f00:1::", False),
            ("64:ff9b::7f00:1", False),
            ("64:ff9b::a9fe:a9fe", False),
            ("2001:0:4136:e378:8000:63bf:3fff:fdd2", False),
        ],
    )
    def test_public_addresses(self, address: str, public: bool) -> None:
        assert is_public(address) is public

    def test_a_private_address_is_refused(self, tmp_path: Path, server: Server) -> None:
        rig = make_rig(tmp_path)
        result = rig.run("http.request", {"url": f"https://localhost.example:{server.port}/"})
        assert result.error_code in {"HOST_NOT_FOUND", "DESTINATION_PRIVATE"}
        assert not result.started

    def test_a_public_name_with_a_private_address(
        self, tmp_path: Path, server: Server, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def lookup(host: str, port: int, **_: Any) -> list[Any]:
            return [(2, 1, 6, "", (a, port)) for a in ("93.184.215.14", "127.0.0.1")]

        monkeypatch.setattr(web_request.socket, "getaddrinfo", lookup)
        result = make_rig(tmp_path).run(
            "http.request", {"url": f"http://good.example:{server.port}/"}
        )
        assert (result.error_code, result.started) == ("DESTINATION_PRIVATE", False)
        assert server.seen == []

    def test_the_name_is_looked_up_only_once(
        self, web: ExecutorRig, server: Server, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """DNS rebinding: the second answer must never be used, so there must be no second question."""
        calls = []
        real = socket.getaddrinfo

        def lookup(host: Any, port: Any, *args: Any, **kwargs: Any) -> Any:
            calls.append(host)
            return real(host, port, *args, **kwargs)

        monkeypatch.setattr(socket, "getaddrinfo", lookup)
        assert web.run("http.request", {"url": f"{server.url}/"}).status == "SUCCEEDED"
        assert calls.count("localhost") == 1


class TestRequests:
    def test_a_normal_request(self, web: ExecutorRig, server: Server) -> None:
        params = {
            "method": "POST",
            "url": f"{server.url}/a/b?q=1",
            "body": '{"x":1}',
            "headers": {"Content-Type": "application/json"},
        }
        result = web.run("http.request", params)
        assert (result.status, result.data["status_code"], result.data["body"]) == (
            "SUCCEEDED",
            200,
            "hello",
        )
        seen = server.seen[0]
        assert (seen["method"], seen["path"], seen["body"]) == ("POST", "/a/b?q=1", '{"x":1}')
        assert seen["headers"]["Host"] == f"localhost:{server.port}"
        assert "authorization" not in {k.lower() for k in seen["headers"]}

    def test_redirects_are_not_followed(self, web: ExecutorRig, server: Server) -> None:
        server.replies["/go"] = (302, {"Location": "http://169.254.169.254/latest/meta-data"}, b"")
        result = web.run("http.request", {"url": f"{server.url}/go"})
        assert result.data["status_code"] == 302
        assert result.data["headers"]["location"].startswith("http://169.254")
        assert len(server.seen) == 1

    def test_only_harmless_headers_come_back(self, web: ExecutorRig, server: Server) -> None:
        server.replies["/"] = (
            200,
            {"Set-Cookie": "session=1", "ETag": "x", "Content-Type": "text/plain"},
            b"",
        )
        result = web.run("http.request", {"url": f"{server.url}/"})
        assert set(result.data["headers"]) == {"etag", "content-type", "content-length", "date"}

    def test_long_and_binary_answers(self, web: ExecutorRig, server: Server) -> None:
        server.replies["/long"] = (200, {"Content-Type": "text/plain"}, b"a" * 50_000)
        long = web.run("http.request", {"url": f"{server.url}/long"}, max_output_bytes=1000)
        assert (len(long.data["body"]), long.truncated) == (1000, True)
        server.replies["/zip"] = (200, {"Content-Type": "application/zip"}, b"PK\x03\x04")
        binary = web.run("http.request", {"url": f"{server.url}/zip"})
        assert (binary.data["body"], binary.data["body_omitted"]) == ("", True)

    def test_a_server_that_drips_cannot_hold_the_executor(
        self, web: ExecutorRig, server: Server
    ) -> None:
        def drip(handler: BaseHTTPRequestHandler) -> None:
            handler.send_response(200)
            handler.send_header("Content-Length", "1000")
            handler.end_headers()
            for _ in range(100):
                handler.wfile.write(b"x")
                handler.wfile.flush()
                time.sleep(0.2)

        server.replies["/drip"] = drip
        began = time.monotonic()
        result = web.run("http.request", {"url": f"{server.url}/drip", "timeout_seconds": 2})
        assert (result.status, result.started) == ("TIMED_OUT", True)
        assert time.monotonic() - began < 5

    def test_the_stop_cuts_an_open_request(self, web: ExecutorRig, server: Server) -> None:
        server.replies["/slow"] = lambda handler: time.sleep(20)
        results: list[Any] = []
        thread = threading.Thread(
            target=lambda: results.append(web.run("http.request", {"url": f"{server.url}/slow"}))
        )
        thread.start()
        end = time.monotonic() + 5
        while not server.seen and time.monotonic() < end:
            time.sleep(0.02)
        web.client.control("halt", epoch=2)
        thread.join(5)
        assert (results[0].status, results[0].error_code) == ("KILLED", "STOPPED")

    def test_a_bad_certificate_is_refused(self, tmp_path: Path) -> None:
        rig = make_rig(tmp_path, private_hosts=["localhost:1"])
        assert (
            rig.run("http.request", {"url": "https://localhost:1/"}).error_code == "REQUEST_FAILED"
        )


MODEL_CALL = {
    "provider": "x",
    "model": "m",
    "system": "Be short.",
    "messages": [
        {"role": "user", "content": "hi"},
        {
            "role": "assistant",
            "content": [
                {"type": "text", "text": "ok"},
                {"type": "tool_use", "id": "t1", "name": "read", "input": {"path": "a"}},
            ],
        },
        {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "data"}],
        },
    ],
    "tools": [{"name": "read", "description": "Read", "input_schema": {"type": "object"}}],
    "max_output_tokens": 50,
}


class TestModels:
    def test_the_mock_plays_its_script(self, tmp_path: Path) -> None:
        rig = make_rig(tmp_path)
        script = json.dumps(
            {
                "mock_script": [
                    [{"type": "tool_use", "id": "1", "name": "read", "input": {"path": "a"}}],
                    [{"type": "text", "text": "bye"}],
                ]
            }
        )
        call = {
            "provider": "mock",
            "model": "scripted",
            "messages": [{"role": "user", "content": script}],
        }
        first = rig.run("llm.invoke", call)
        assert (first.data["stop_reason"], first.data["content"][0]["name"]) == ("tool_use", "read")
        assert first.usage and first.usage["input_tokens"] > 0
        call["messages"] = [
            *call["messages"],
            {"role": "assistant", "content": first.data["content"]},
            {"role": "user", "content": "next"},
        ]
        assert rig.run("llm.invoke", call).data["content"] == [{"type": "text", "text": "bye"}]

    def test_a_provider_without_a_key(self, tmp_path: Path) -> None:
        result = make_rig(tmp_path).run("llm.invoke", {**MODEL_CALL, "provider": "anthropic"})
        assert (result.error_code, result.started) == ("PROVIDER_NOT_CONFIGURED", False)

    def test_the_chat_interface(self, tmp_path: Path, server: Server) -> None:
        answer = {
            "model": "m-1",
            "choices": [
                {
                    "finish_reason": "tool_calls",
                    "message": {
                        "content": "look",
                        "tool_calls": [
                            {
                                "id": "c1",
                                "type": "function",
                                "function": {"name": "read", "arguments": '{"path":"b"}'},
                            }
                        ],
                    },
                }
            ],
            "usage": {"prompt_tokens": 11, "completion_tokens": 7},
        }
        server.replies["/v1/chat/completions"] = (
            200,
            {"Content-Type": "application/json"},
            json.dumps(answer).encode(),
        )
        rig = make_rig(
            tmp_path,
            openai_base_url=f"{server.url}/v1",
            openai_api_key="test-key-not-real",
            ollama_url=f"{server.url}/v1",
        )
        result = rig.run("llm.invoke", {**MODEL_CALL, "provider": "openai"})
        assert result.data == {
            "content": [
                {"type": "text", "text": "look"},
                {"type": "tool_use", "id": "c1", "name": "read", "input": {"path": "b"}},
            ],
            "stop_reason": "tool_use",
            "model": "m-1",
        }
        assert result.usage == {"input_tokens": 11, "output_tokens": 7}
        sent = json.loads(server.seen[0]["body"])
        assert [m["role"] for m in sent["messages"]] == ["system", "user", "assistant", "tool"]
        assert sent["messages"][2]["tool_calls"][0]["function"] == {
            "name": "read",
            "arguments": '{"path": "a"}',
        }
        assert (sent["max_completion_tokens"], "max_tokens" in sent) == (50, False)
        assert server.seen[0]["headers"]["authorization"] == "Bearer test-key-not-real"
        rig.run("llm.invoke", {**MODEL_CALL, "provider": "ollama"})
        assert json.loads(server.seen[1]["body"])["max_tokens"] == 50
        assert "authorization" not in {k.lower() for k in server.seen[1]["headers"]}

    @pytest.mark.parametrize(
        ("status", "code"),
        [
            (401, "PROVIDER_KEY_REJECTED"),
            (429, "PROVIDER_RATE_LIMIT"),
            (500, "PROVIDER_ERROR"),
            (302, "PROVIDER_ERROR"),
        ],
    )
    def test_errors_of_the_chat_interface(
        self, tmp_path: Path, server: Server, status: int, code: str
    ) -> None:
        server.replies["/chat/completions"] = (
            status,
            {"Location": "http://127.0.0.1:1/"},
            b"key=abc",
        )
        rig = make_rig(tmp_path, ollama_url=server.url)
        result = rig.run("llm.invoke", {**MODEL_CALL, "provider": "ollama"})
        assert result.error_code == code
        assert "abc" not in (result.error or "")

    def test_the_claude_api_through_the_official_sdk(self, tmp_path: Path, server: Server) -> None:
        """A local stand-in plays the API. No real key and no real call."""
        events = [
            (
                "message_start",
                {
                    "message": {
                        "id": "msg_1",
                        "type": "message",
                        "role": "assistant",
                        "model": "claude-test",
                        "content": [],
                        "stop_reason": None,
                        "stop_sequence": None,
                        "usage": {"input_tokens": 20, "output_tokens": 1},
                    }
                },
            ),
            (
                "content_block_start",
                {
                    "index": 0,
                    "content_block": {"type": "thinking", "thinking": "", "signature": ""},
                },
            ),
            (
                "content_block_delta",
                {"index": 0, "delta": {"type": "signature_delta", "signature": "c2ln"}},
            ),
            ("content_block_stop", {"index": 0}),
            (
                "content_block_start",
                {
                    "index": 1,
                    "content_block": {
                        "type": "tool_use",
                        "id": "toolu_1",
                        "name": "read",
                        "input": {},
                    },
                },
            ),
            (
                "content_block_delta",
                {"index": 1, "delta": {"type": "input_json_delta", "partial_json": '{"path":"b"}'}},
            ),
            ("content_block_stop", {"index": 1}),
            (
                "message_delta",
                {
                    "delta": {"stop_reason": "tool_use", "stop_sequence": None},
                    "usage": {"output_tokens": 9},
                },
            ),
            ("message_stop", {}),
        ]
        body = "".join(
            f"event: {n}\ndata: {json.dumps({'type': n, **d})}\n\n" for n, d in events
        ).encode()
        server.replies["/v1/messages"] = (200, {"Content-Type": "text/event-stream"}, body)
        rig = make_rig(
            tmp_path, ANTHROPIC_API_KEY="test-key-not-real", ANTHROPIC_BASE_URL=server.url
        )
        result = rig.run(
            "llm.invoke", {**MODEL_CALL, "provider": "anthropic", "model": "claude-test"}
        )
        assert result.status == "SUCCEEDED", result
        assert result.data["stop_reason"] == "tool_use"
        assert result.data["content"][0]["signature"] == "c2ln", "signed blocks come back unchanged"
        assert result.data["content"][1]["input"] == {"path": "b"}
        assert result.usage == {"input_tokens": 20, "output_tokens": 9}
        sent = json.loads(server.seen[0]["body"])
        assert (sent["max_tokens"], sent["system"], sent["stream"]) == (50, "Be short.", True)
        assert "temperature" not in sent
        assert "fallbacks" not in sent
        headers = {k.lower(): v for k, v in server.seen[0]["headers"].items()}
        assert headers["authorization"] == "Bearer test-key-not-real"

    @pytest.mark.parametrize(
        ("status", "code"),
        [
            (401, "PROVIDER_KEY_REJECTED"),
            (429, "PROVIDER_RATE_LIMIT"),
            (400, "PROVIDER_ERROR"),
            (529, "PROVIDER_ERROR"),
        ],
    )
    def test_errors_of_the_claude_api(
        self, tmp_path: Path, server: Server, status: int, code: str
    ) -> None:
        error = {"type": "error", "error": {"type": "x", "message": "no"}}
        server.replies["/v1/messages"] = (
            status,
            {"Content-Type": "application/json"},
            json.dumps(error).encode(),
        )
        rig = make_rig(
            tmp_path, ANTHROPIC_API_KEY="test-key-not-real", ANTHROPIC_BASE_URL=server.url
        )
        result = rig.run("llm.invoke", {**MODEL_CALL, "provider": "anthropic"})
        assert result.error_code == code
        assert len(server.seen) == 1, "a retry would be a second paid call"

    def test_the_stop_does_not_wait_for_a_model(self, tmp_path: Path, server: Server) -> None:
        server.replies["/chat/completions"] = lambda handler: time.sleep(20)
        rig = make_rig(tmp_path, ollama_url=server.url)
        results: list[Any] = []
        thread = threading.Thread(
            target=lambda: results.append(
                rig.run("llm.invoke", {**MODEL_CALL, "provider": "ollama"})
            )
        )
        thread.start()
        end = time.monotonic() + 5
        while not server.seen and time.monotonic() < end:
            time.sleep(0.02)
        rig.client.control("halt", epoch=2)
        thread.join(5)
        assert (results[0].status, results[0].started) == ("KILLED", True)
