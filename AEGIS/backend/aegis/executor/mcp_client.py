"""Talks to an MCP server that runs inside the sandbox.

The protocol work is done by the official MCP SDK. This module only gives the SDK a transport with
a limit for the amount of data, because the server is not trusted.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from typing import Any

import anyio
import mcp_types as types
from mcp import Client
from mcp.shared.message import SessionMessage

from aegis.core.canonical import content_hash

from .errors import AdapterError

MAX_TOOLS = 200


@asynccontextmanager
async def _transport(
    command: Sequence[str], env: dict[str, str], limit: int
) -> AsyncGenerator[tuple[Any, Any], None]:
    process = await anyio.open_process(
        command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env
    )
    incoming_in, incoming_out = anyio.create_memory_object_stream[SessionMessage | Exception](0)
    outgoing_in, outgoing_out = anyio.create_memory_object_stream[SessionMessage](0)

    async def read() -> None:
        assert process.stdout is not None
        total, buffer = 0, b""
        async with incoming_in:
            try:
                async for chunk in process.stdout:
                    total += len(chunk)
                    if total > limit:
                        return
                    *lines, buffer = (buffer + chunk).split(b"\n")
                    for line in lines:
                        if not line.strip():
                            continue
                        try:
                            message = types.jsonrpc_message_adapter.validate_json(
                                line, by_name=False
                            )
                        except ValueError as exc:
                            await incoming_in.send(exc)
                        else:
                            await incoming_in.send(SessionMessage(message))
            except (anyio.ClosedResourceError, anyio.BrokenResourceError):
                return

    async def write() -> None:
        assert process.stdin is not None
        async with outgoing_out:
            async for item in outgoing_out:
                line = item.message.model_dump_json(by_alias=True, exclude_unset=True)
                try:
                    await process.stdin.send(line.encode("utf-8") + b"\n")
                except (anyio.ClosedResourceError, anyio.BrokenResourceError):
                    return

    async with anyio.create_task_group() as group:
        group.start_soon(read)
        group.start_soon(write)
        try:
            yield incoming_out, outgoing_in
        finally:
            with anyio.CancelScope(shield=True):
                await outgoing_in.aclose()
                await incoming_out.aclose()
                if process.stdin is not None:
                    await process.stdin.aclose()
                with anyio.move_on_after(2):
                    await process.wait()
                if process.returncode is None:
                    process.kill()
                await process.aclose()
            group.cancel_scope.cancel()


def tools_hash(tools: list[dict[str, Any]]) -> str:
    return content_hash(sorted(tools, key=lambda t: str(t["name"])))


async def _list(client: Client) -> list[dict[str, Any]]:
    tools: list[dict[str, Any]] = []
    cursor: str | None = None
    while True:
        page = await client.list_tools(cursor=cursor)
        for tool in page.tools:
            tools.append(
                {
                    "name": tool.name,
                    "description": (tool.description or "")[:4000],
                    "input_schema": json.loads(json.dumps(tool.input_schema)),
                }
            )
        cursor = page.next_cursor
        if not cursor:
            return tools
        if len(tools) >= MAX_TOOLS:
            raise AdapterError(
                "MCP_TOO_MANY_TOOLS", "The MCP server has too many tools.", started=False
            )


async def _talk(
    command: Sequence[str],
    env: dict[str, str],
    limit: int,
    timeout: float,
    expected_hash: str | None,
    call: tuple[str, dict[str, Any]] | None,
) -> dict[str, Any]:
    called = False
    try:
        with anyio.fail_after(timeout):
            async with Client(_transport(command, env, limit), cache=None) as client:
                tools = await _list(client)
                if call is None:
                    return {"tools": tools, "tools_hash": tools_hash(tools)}
                if tools_hash(tools) != expected_hash:
                    raise AdapterError(
                        "MCP_TOOLS_CHANGED",
                        "The tools of this MCP server are not the ones that a person approved.",
                        started=False,
                    )
                called = True
                result = await client.call_tool(call[0], call[1])
    except AdapterError:
        raise
    except TimeoutError as exc:
        raise AdapterError("TIMED_OUT", "The MCP server took too long.", started=called) from exc
    except Exception as exc:
        found = _inner_adapter_error(exc)
        if found is not None:
            raise found from exc
        raise AdapterError(
            "MCP_FAILED",
            f"The MCP server did not answer correctly ({type(exc).__name__}).",
            started=called,
        ) from exc
    texts = []
    for block in getattr(result, "content", None) or []:
        if isinstance(block, types.TextContent):
            texts.append(block.text)
        else:
            texts.append(f"[{block.type} content left out]")
    data: dict[str, Any] = {
        "text": "\n".join(texts),
        "is_error": bool(getattr(result, "is_error", False)),
    }
    structured = getattr(result, "structured_content", None)
    if structured is not None:
        data["structured"] = structured
    return data


def _inner_adapter_error(exc: BaseException) -> AdapterError | None:
    if isinstance(exc, AdapterError):
        return exc
    if isinstance(exc, BaseExceptionGroup):
        for item in exc.exceptions:
            if (found := _inner_adapter_error(item)) is not None:
                return found
    return None


def list_tools(
    command: Sequence[str], env: dict[str, str], *, limit: int, timeout: float
) -> dict[str, Any]:
    return anyio.run(_talk, command, env, limit, timeout, None, None)


def call_tool(
    command: Sequence[str],
    env: dict[str, str],
    *,
    limit: int,
    timeout: float,
    expected_hash: str,
    tool: str,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    return anyio.run(_talk, command, env, limit, timeout, expected_hash, (tool, arguments))
