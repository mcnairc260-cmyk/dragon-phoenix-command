"""Integrations, MCP servers, the executor, and settings."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter
from sqlalchemy import func, select

from aegis.api import schemas as s
from aegis.api.deps import Admin, Auditor, Svc
from aegis.core.risk import RiskConfig
from aegis.db.models import McpServer
from aegis.errors import AegisError
from aegis.services import integrations, mcp_servers, stored_settings
from aegis.services.executor_client import ExecutorNotReachedError, ExecutorUncertainError

router = APIRouter()


@router.get("/integrations", tags=["Integrations"])
def list_integrations(person: Auditor, svc: Svc) -> list[s.IntegrationOut]:
    """What AEGIS connects to, and how much it really controls in each case."""
    with svc.db.begin() as session:
        active = session.scalar(select(func.count()).where(McpServer.status == "ACTIVE")) or 0
    rows = integrations.overview(svc.maintenance.executor_status, active)
    return [s.IntegrationOut.model_validate(r) for r in rows]


@router.get("/mcp-servers", tags=["Integrations"])
def list_mcp_servers(person: Auditor, svc: Svc) -> list[s.McpServerOut]:
    with svc.db.begin() as session:
        rows = session.scalars(select(McpServer).order_by(McpServer.id))
        return [s.McpServerOut.model_validate(r) for r in rows]


@router.post("/mcp-servers/look", tags=["Integrations"])
def look_at_mcp_server(body: s.McpServerIn, person: Admin, svc: Svc) -> s.McpLookOut:
    """Start the server once in a sandbox and show its tools. Nothing is saved."""
    return s.McpLookOut.model_validate(mcp_servers.look(svc.executor, body.model_dump()))


@router.put("/mcp-servers/{server_id}", tags=["Integrations"])
def save_mcp_server(
    server_id: s.Slug, body: s.McpServerSaveIn, person: Admin, svc: Svc
) -> s.McpServerOut:
    """Register a server with exactly the tools that you just saw."""
    data = {**body.model_dump(exclude={"approved_hash"}), "id": server_id}
    found = mcp_servers.look(svc.executor, data)
    with svc.db.begin() as session:
        row = mcp_servers.save(
            session, svc.audit, person.actor, data, found, approved_hash=body.approved_hash
        )
        return s.McpServerOut.model_validate(row)


@router.post("/mcp-servers/{server_id}/{change}", tags=["Integrations"])
def switch_mcp_server(
    server_id: s.Slug, change: Literal["enable", "disable"], person: Admin, svc: Svc
) -> s.McpServerOut:
    with svc.db.begin() as session:
        row = mcp_servers.set_active(
            session, svc.audit, person.actor, server_id, change == "enable"
        )
        return s.McpServerOut.model_validate(row)


@router.get("/executor", tags=["Executor"])
def executor_state(person: Auditor, svc: Svc) -> s.ExecutorOut:
    """What the executor does at this moment."""
    try:
        status = svc.executor.control("status", timeout=10)
    except (ExecutorNotReachedError, ExecutorUncertainError, AegisError):
        return s.ExecutorOut(reachable=False)
    return s.ExecutorOut.model_validate({"reachable": True, **status})


_DEFAULTS: dict[str, Any] = {
    "risk": lambda: RiskConfig().model_dump(mode="json"),
    "prices": lambda: {"prices": stored_settings.default_prices()},
}


@router.get("/settings/{key}", tags=["Settings"])
def read_setting(key: Literal["risk", "prices"], person: Auditor, svc: Svc) -> s.SettingOut:
    with svc.db.begin() as session:
        value, version = stored_settings.read(session, key)
    return s.SettingOut(
        value=value.model_dump(mode="json", exclude_none=True),
        version=version,
        defaults=_DEFAULTS[key](),
    )


@router.put("/settings/{key}", tags=["Settings"])
def write_setting(
    key: Literal["risk", "prices"], body: s.SettingIn, person: Admin, svc: Svc
) -> s.SettingOut:
    with svc.db.begin() as session:
        stored_settings.write(session, svc.audit, person.actor, key, body.value)
    return read_setting(key, person, svc)
