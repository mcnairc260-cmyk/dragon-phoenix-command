"""MCP servers that agents may use through AEGIS.

An administrator registers a server and looks at its tools once. AEGIS stores a fingerprint of
these tools. The executor compares it at every call. If a server shows other tools later, the call
fails and AEGIS switches the server off until an administrator looks at it again.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from aegis.core.permits import McpTarget
from aegis.db.models import McpServer, utcnow
from aegis.errors import AegisError, ConflictError, NotFoundError, UnavailableError
from aegis.services.audit import Actor, AuditLog
from aegis.services.executor_client import (
    ExecutorClient,
    ExecutorNotReachedError,
    ExecutorUncertainError,
)


def look(executor: ExecutorClient, data: dict[str, Any]) -> dict[str, Any]:
    """Start the server once in a sandbox and read its tool list. Nothing is stored."""
    target = McpTarget.model_validate(
        {
            "argv": data["argv"],
            "image": data.get("image"),
            "workspace_access": data.get("workspace_access", "none"),
            "tools_hash": None,
        }
    )
    try:
        return executor.control("mcp_tools", mcp=target.model_dump(), timeout=60)
    except (ExecutorNotReachedError, ExecutorUncertainError) as exc:
        raise UnavailableError(
            "The executor does not answer.", code="EXECUTOR_UNAVAILABLE"
        ) from exc


def save(
    session: Session,
    audit: AuditLog,
    actor: Actor,
    data: dict[str, Any],
    found: dict[str, Any],
    *,
    approved_hash: str,
) -> McpServer:
    """Store the server with the tools that the administrator just saw and approved."""
    if found["tools_hash"] != approved_hash:
        raise ConflictError(
            "The server shows other tools now than the ones you looked at.",
            code="MCP_TOOLS_CHANGED",
        )
    row = session.get(McpServer, data["id"], with_for_update=True)
    event = "mcp_server.updated"
    if row is None:
        event = "mcp_server.registered"
        row = McpServer(id=data["id"], created_by=actor.id or "")
        session.add(row)
    row.description = data.get("description", "")
    row.argv, row.image = data["argv"], data.get("image")
    row.workspace_access = data.get("workspace_access", "none")
    row.tools, row.tools_hash = found["tools"], found["tools_hash"]
    row.status, row.checked_at = "ACTIVE", utcnow()
    session.flush()
    audit.append(
        session,
        event,
        actor,
        resource=f"mcp:{row.id}",
        status=row.status,
        details={
            "argv": row.argv,
            "image": row.image,
            "workspace_access": row.workspace_access,
            "tools": [t["name"] for t in row.tools],
            "tools_hash": row.tools_hash,
        },
    )
    return row


def set_active(
    session: Session, audit: AuditLog, actor: Actor, server_id: str, active: bool
) -> McpServer:
    row = session.get(McpServer, server_id, with_for_update=True)
    if row is None:
        raise NotFoundError("This MCP server does not exist.")
    if active and row.status == "CHANGED":
        raise ConflictError(
            "The tools of this server changed. Look at them and approve them again.",
            code="MCP_TOOLS_CHANGED",
        )
    if active and not row.tools_hash:
        raise AegisError("Look at the tools of this server first.")
    row.status = "ACTIVE" if active else "DISABLED"
    session.flush()
    audit.append(
        session,
        "mcp_server.enabled" if active else "mcp_server.disabled",
        actor,
        resource=f"mcp:{row.id}",
        status=row.status,
    )
    return row
