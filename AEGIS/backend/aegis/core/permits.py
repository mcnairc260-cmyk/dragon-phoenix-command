"""Signed messages between the control plane and the executor.

The executor runs an action only when it gets a permit: a signed note that names the exact action,
the exact parameters, the agent, and an end time. A permit works one time.
"""

from __future__ import annotations

import time
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .canonical import content_hash
from .signing import PURPOSE_CONTROL, PURPOSE_PERMIT, PURPOSE_RESULT, sign, verify
from .visibility import VisibleFiles

PERMIT_SECONDS = 30
CLOCK_SKEW = 5


class Message(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    nonce: str = Field(min_length=16, max_length=64)
    issued_at: float
    expires_at: float

    def is_current(self, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        return (
            self.issued_at <= now + CLOCK_SKEW
            and now < self.expires_at <= self.issued_at + PERMIT_SECONDS + 1
        )


class Precondition(BaseModel):
    """The state of the target file when AEGIS made its decision."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    exists: bool
    kind: Literal["file", "folder", "none", "other"] = "none"
    size: int = 0
    sha256: str | None = None


class McpTarget(BaseModel):
    """The program behind an MCP server, as an administrator registered it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    argv: list[str] = Field(min_length=1, max_length=32)
    image: str | None = None
    workspace_access: Literal["none", "read", "write"] = "none"
    tools_hash: str | None = None


class Permit(Message):
    kind: Literal["execute"] = "execute"
    action_id: str
    agent_id: str
    session_id: str
    action: str
    params_hash: str
    epoch: int
    timeout_seconds: int = Field(ge=1, le=900)
    max_output_bytes: int = Field(ge=1, le=1_000_000)
    precondition: Precondition | None = None
    mcp: McpTarget | None = None
    files: VisibleFiles | None = None
    """What a command, git or an MCP server can see in the workspace. None: everything."""


class Control(Message):
    """An order that is not an agent action: stop, look, or prepare."""

    kind: Literal[
        "halt",
        "resume",
        "kill",
        "status",
        "inspect",
        "mcp_tools",
        "workspace_list",
        "workspace_read",
        "workspace_put",
    ]
    epoch: int | None = None
    reason: str = ""
    action_id: str | None = None
    session_id: str | None = None
    agent_id: str | None = None
    path: str | None = None
    content: str | None = None
    mcp: McpTarget | None = None


class Reply(BaseModel):
    """The answer to a control order."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    nonce: str
    ok: bool
    error_code: str | None = None
    error: str | None = None
    data: dict[str, Any] = Field(default_factory=dict)


Status = Literal["SUCCEEDED", "FAILED", "REFUSED", "TIMED_OUT", "KILLED"]


class Result(BaseModel):
    """What the executor reports about one action."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    nonce: str
    action_id: str
    status: Status
    started: bool
    """False: nothing ran, so there is no side effect."""
    data: dict[str, Any] = Field(default_factory=dict)
    truncated: bool = False
    exit_code: int | None = None
    error_code: str | None = None
    error: str | None = None
    usage: dict[str, int] | None = None
    duration_ms: int = 0


def params_hash(action: str, params: dict[str, Any]) -> str:
    return content_hash({"action": action, "params": params})


def seal(key: bytes, purpose: str, message: BaseModel) -> dict[str, Any]:
    body = message.model_dump(mode="json")
    return {"message": body, "signature": sign(key, purpose, body)}


def open_sealed[M: BaseModel](key: bytes, purpose: str, sealed: Any, model: type[M]) -> M:
    """Check the signature first, then read the message. Raise ValueError when anything is wrong."""
    if not isinstance(sealed, dict):
        raise ValueError("the message is not an object")
    body, signature = sealed.get("message"), sealed.get("signature")
    if not isinstance(body, dict) or not isinstance(signature, str):
        raise ValueError("the message is not complete")
    if not verify(key, purpose, body, signature):
        raise ValueError("the signature is wrong")
    return model.model_validate(body)


__all__ = [
    "PERMIT_SECONDS",
    "PURPOSE_CONTROL",
    "PURPOSE_PERMIT",
    "PURPOSE_RESULT",
    "Control",
    "McpTarget",
    "Permit",
    "Precondition",
    "Reply",
    "Result",
    "open_sealed",
    "params_hash",
    "seal",
]
