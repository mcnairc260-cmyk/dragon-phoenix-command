"""Model providers.

Each provider turns the AEGIS message format into a call and the answer back into the same format:
text blocks and tool_use blocks. The API keys live in this process only. Agents and the control
plane never see them.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

import anthropic
import httpx

from aegis.settings import ExecutorSettings

from .errors import AdapterError
from .operation import Operation


@dataclass(frozen=True)
class Answer:
    content: list[dict[str, Any]]
    stop_reason: str
    model: str
    usage: dict[str, int]
    details: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "content": self.content,
            "stop_reason": self.stop_reason,
            "model": self.model,
        }
        if self.details:
            out["stop_details"] = self.details
        return out


class Provider(Protocol):
    def invoke(self, operation: Operation, params: dict[str, Any], timeout: int) -> Answer: ...


# --- Mock: gives the same answer each time. For tests and the demo.


class MockProvider:
    """Plays a script that the first user message carries.

    The script is JSON: ``{"mock_script": [[block, ...], ...]}``. Answer number n is entry n. No
    network is used and no model is involved.
    """

    def invoke(self, operation: Operation, params: dict[str, Any], timeout: int) -> Answer:
        turn = sum(1 for m in params["messages"] if m["role"] == "assistant")
        script = self._script(params["messages"][0]["content"])
        content = (
            script[turn]
            if turn < len(script)
            else [{"type": "text", "text": "The script is finished."}]
        )
        uses_tool = any(b.get("type") == "tool_use" for b in content)
        size_in = len(json.dumps([params.get("system"), params["messages"], params["tools"]]))
        return Answer(
            content=content,
            stop_reason="tool_use" if uses_tool else "end_turn",
            model=params["model"],
            usage={
                "input_tokens": size_in // 4 + 1,
                "output_tokens": len(json.dumps(content)) // 4 + 1,
            },
        )

    @staticmethod
    def _script(content: Any) -> list[list[dict[str, Any]]]:
        text = content if isinstance(content, str) else "".join(b.get("text", "") for b in content)
        try:
            script = json.loads(text[text.index("{") :])["mock_script"]
            assert isinstance(script, list)
            return script
        except (ValueError, KeyError, TypeError, AssertionError):
            return []


# --- Anthropic


class AnthropicProvider:
    """The Claude API, through the official SDK.

    AEGIS does not ask the API to switch to another model after a refusal. That would run a model
    that no policy allowed, and the cost limit would use the wrong price.
    """

    def __init__(self, api_key: str, base_url: str | None) -> None:
        # max_retries=0: a retry is a second paid call. The gateway counts every call.
        self._client = anthropic.Anthropic(api_key=api_key, base_url=base_url, max_retries=0)

    def invoke(self, operation: Operation, params: dict[str, Any], timeout: int) -> Answer:
        request: dict[str, Any] = {
            "model": params["model"],
            "max_tokens": params["max_output_tokens"],
            "messages": params["messages"],
        }
        if params.get("system"):
            request["system"] = params["system"]
        if params["tools"]:
            request["tools"] = params["tools"]
        try:
            # Streaming avoids idle connections, and AEGIS can stop the call between two events.
            with self._client.messages.stream(**request, timeout=float(timeout)) as stream:
                for _ in stream:
                    if operation.cancelled.is_set():
                        raise AdapterError("STOPPED", "The model call was stopped.")
                message = stream.get_final_message()
        except anthropic.APITimeoutError as exc:
            raise AdapterError("TIMED_OUT", "The model provider took too long.") from exc
        except anthropic.AuthenticationError as exc:
            raise AdapterError(
                "PROVIDER_KEY_REJECTED", "The provider did not accept the API key.", started=False
            ) from exc
        except anthropic.RateLimitError as exc:
            raise AdapterError(
                "PROVIDER_RATE_LIMIT", "The provider has too many requests now.", started=False
            ) from exc
        except anthropic.APIStatusError as exc:
            raise AdapterError(
                "PROVIDER_ERROR",
                _short(f"The provider said no ({exc.status_code}): {exc.message}"),
                started=exc.status_code >= 500,
            ) from exc
        except anthropic.APIConnectionError as exc:
            raise AdapterError("PROVIDER_UNREACHABLE", "The provider did not answer.") from exc
        usage = message.usage
        cached = (usage.cache_creation_input_tokens or 0) + (usage.cache_read_input_tokens or 0)
        details = getattr(message, "stop_details", None)
        return Answer(
            # The blocks go back to the agent unchanged: the API refuses a changed copy later.
            content=[b.model_dump(mode="json", exclude_none=True) for b in message.content],
            stop_reason=str(message.stop_reason),
            model=str(message.model),
            usage={
                "input_tokens": usage.input_tokens + cached,
                "output_tokens": usage.output_tokens,
            },
            details=details.model_dump(mode="json", exclude_none=True) if details else None,
        )


# --- OpenAI-compatible: OpenAI, Ollama, and other servers with the same chat interface


class ChatCompletionsProvider:
    def __init__(
        self,
        base_url: str,
        api_key: str | None,
        *,
        limit_field: str,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._url = base_url.rstrip("/") + "/chat/completions"
        self._headers = {"authorization": f"Bearer {api_key}"} if api_key else {}
        self._limit_field = limit_field
        self._transport = transport

    def invoke(self, operation: Operation, params: dict[str, Any], timeout: int) -> Answer:
        request: dict[str, Any] = {
            "model": params["model"],
            "messages": self._messages(params),
            self._limit_field: params["max_output_tokens"],
        }
        if params["tools"]:
            request["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": t["name"],
                        "description": t["description"],
                        "parameters": t["input_schema"],
                    },
                }
                for t in params["tools"]
            ]
        try:
            with httpx.Client(
                timeout=timeout, transport=self._transport, follow_redirects=False
            ) as client:
                response = client.post(self._url, json=request, headers=self._headers)
        except httpx.TimeoutException as exc:
            raise AdapterError("TIMED_OUT", "The model provider took too long.") from exc
        except httpx.HTTPError as exc:
            raise AdapterError("PROVIDER_UNREACHABLE", "The provider did not answer.") from exc
        if response.status_code != 200:
            code = {401: "PROVIDER_KEY_REJECTED", 429: "PROVIDER_RATE_LIMIT"}.get(
                response.status_code, "PROVIDER_ERROR"
            )
            raise AdapterError(
                code,
                f"The provider said no ({response.status_code}).",
                started=response.status_code >= 500,
            )
        try:
            return self._answer(response.json(), params["model"])
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise AdapterError(
                "PROVIDER_ERROR", "The provider sent an answer that AEGIS cannot read."
            ) from exc

    @staticmethod
    def _messages(params: dict[str, Any]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        if params.get("system"):
            out.append({"role": "system", "content": params["system"]})
        for message in params["messages"]:
            blocks = message["content"]
            if isinstance(blocks, str):
                out.append({"role": message["role"], "content": blocks})
                continue
            text = "".join(b["text"] for b in blocks if b["type"] == "text")
            if message["role"] == "assistant":
                calls = [
                    {
                        "id": b["id"],
                        "type": "function",
                        "function": {"name": b["name"], "arguments": json.dumps(b["input"])},
                    }
                    for b in blocks
                    if b["type"] == "tool_use"
                ]
                item: dict[str, Any] = {"role": "assistant", "content": text or None}
                if calls:
                    item["tool_calls"] = calls
                out.append(item)
                continue
            out += [
                {"role": "tool", "tool_call_id": b["tool_use_id"], "content": b["content"]}
                for b in blocks
                if b["type"] == "tool_result"
            ]
            if text:
                out.append({"role": "user", "content": text})
        return out

    @staticmethod
    def _answer(data: dict[str, Any], model: str) -> Answer:
        choice = data["choices"][0]
        message = choice["message"]
        content: list[dict[str, Any]] = []
        if message.get("content"):
            content.append({"type": "text", "text": str(message["content"])})
        for call in message.get("tool_calls") or []:
            arguments = json.loads(call["function"]["arguments"] or "{}")
            if not isinstance(arguments, dict):
                raise TypeError("tool arguments must be an object")
            content.append(
                {
                    "type": "tool_use",
                    "id": str(call["id"]),
                    "name": str(call["function"]["name"]),
                    "input": arguments,
                }
            )
        reasons = {
            "stop": "end_turn",
            "tool_calls": "tool_use",
            "length": "max_tokens",
            "content_filter": "refusal",
        }
        usage = data.get("usage") or {}
        out: dict[str, int] = {}
        if "prompt_tokens" in usage and "completion_tokens" in usage:
            out = {
                "input_tokens": int(usage["prompt_tokens"]),
                "output_tokens": int(usage["completion_tokens"]),
            }
        return Answer(
            content=content,
            stop_reason=reasons.get(str(choice.get("finish_reason")), "unknown"),
            model=str(data.get("model") or model),
            usage=out,
        )


def _short(text: str) -> str:
    return text if len(text) <= 300 else text[:297] + "..."


def build_providers(settings: ExecutorSettings) -> dict[str, Provider]:
    """Only providers with a complete set-up exist. The others answer PROVIDER_NOT_CONFIGURED."""
    providers: dict[str, Provider] = {"mock": MockProvider()}
    if settings.anthropic_api_key is not None:
        providers["anthropic"] = AnthropicProvider(
            settings.anthropic_api_key.get_secret_value(), settings.anthropic_base_url
        )
    if settings.openai_api_key is not None or settings.openai_base_url:
        providers["openai"] = ChatCompletionsProvider(
            settings.openai_base_url or "https://api.openai.com/v1",
            settings.openai_api_key.get_secret_value() if settings.openai_api_key else None,
            limit_field="max_completion_tokens",
        )
    if settings.ollama_url:
        providers["ollama"] = ChatCompletionsProvider(
            settings.ollama_url, None, limit_field="max_tokens"
        )
    return providers


Builder = Callable[[ExecutorSettings], dict[str, Provider]]
