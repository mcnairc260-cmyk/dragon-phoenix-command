"""The agent registry: who an agent is, what it may do, and its tokens."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from aegis.core.actions import ACTION_SPECS
from aegis.core.globs import MAX_PATTERN
from aegis.core.policy import Limits
from aegis.db.models import Agent, AgentCredential, AgentSession, User, utcnow
from aegis.db.session import lock_agent
from aegis.errors import AegisError, ConflictError, NotFoundError
from aegis.services import auth, policies
from aegis.services.audit import Actor, AuditLog


def check_actions(values: list[str]) -> list[str]:
    for value in values:
        prefix = value.removesuffix(".*")
        known = (
            value == "*"
            or value in ACTION_SPECS
            or (value.endswith(".*") and any(a.startswith(prefix + ".") for a in ACTION_SPECS))
        )
        if not known:
            raise AegisError(
                f"{value[:64]!r} is not a known action type.", code="UNKNOWN_ACTION_TYPE"
            )
    return list(dict.fromkeys(values))


def check_resources(values: list[str]) -> list[str]:
    for value in values:
        if not value or len(value) > MAX_PATTERN or (value != "**" and ":" not in value):
            raise AegisError(
                "A resource needs a type, for example workspace:/** or https://api.example.com/**.",
                code="RESOURCE_INVALID",
            )
    return list(dict.fromkeys(values))


def check_limits(values: dict[str, Any]) -> dict[str, Any]:
    try:
        return Limits.model_validate(values).model_dump(mode="json", exclude_none=True)
    except ValidationError as exc:
        first = exc.errors(include_url=False, include_input=False)[0]
        field = ".".join(str(p) for p in first["loc"])
        raise AegisError(f"Limit {field}: {first['msg']}", code="LIMIT_INVALID") from exc


def get(session: Session, agent_id: str) -> Agent:
    agent = session.get(Agent, agent_id, populate_existing=True)
    if agent is None:
        raise NotFoundError("This agent does not exist.")
    return agent


def create(session: Session, audit: AuditLog, actor: Actor, data: dict[str, Any]) -> Agent:
    data = dict(data)
    policy_ids = data.pop("policy_ids", [])
    if session.scalar(select(Agent.id).where(Agent.name == data["name"])):
        raise ConflictError("An agent with this name exists already.")
    owner = session.get(User, data.setdefault("owner_id", actor.id))
    if owner is None or owner.status != "ACTIVE":
        raise AegisError("The owner must be an active user.")
    data["authorized_actions"] = check_actions(data.get("authorized_actions", []))
    data["permitted_resources"] = check_resources(data.get("permitted_resources", []))
    data["limits"] = check_limits(data.get("limits", {}))
    agent = Agent(**data)
    session.add(agent)
    session.flush()
    audit.append(
        session,
        "agent.registered",
        actor,
        agent_id=agent.id,
        status=agent.status,
        details={k: v for k, v in data.items() if k != "owner_id"} | {"owner": owner.username},
        is_demo=agent.is_demo,
    )
    if policy_ids:
        policies.assign(session, audit, actor, agent, policy_ids)
    return agent


def update(
    session: Session, audit: AuditLog, actor: Actor, agent_id: str, changes: dict[str, Any]
) -> Agent:
    lock_agent(session, agent_id)
    agent = get(session, agent_id)
    if agent.status == "REVOKED":
        raise ConflictError("This agent is revoked for good. Register a new agent.")
    if "authorized_actions" in changes:
        changes["authorized_actions"] = check_actions(changes["authorized_actions"])
    if "permitted_resources" in changes:
        changes["permitted_resources"] = check_resources(changes["permitted_resources"])
    if "limits" in changes:
        changes["limits"] = check_limits(changes["limits"])
    if (
        "name" in changes
        and changes["name"] != agent.name
        and session.scalar(select(Agent.id).where(Agent.name == changes["name"]))
    ):
        raise ConflictError("An agent with this name exists already.")
    if "owner_id" in changes:
        owner = session.get(User, changes["owner_id"])
        if owner is None or owner.status != "ACTIVE":
            raise AegisError("The owner must be an active user.")
    before = {k: getattr(agent, k) for k in changes}
    for key, value in changes.items():
        setattr(agent, key, value)
    session.flush()
    audit.append(
        session,
        "agent.updated",
        actor,
        agent_id=agent.id,
        status=agent.status,
        details={"before": before, "after": changes},
        is_demo=agent.is_demo,
    )
    return agent


def issue_token(
    session: Session,
    audit: AuditLog,
    actor: Actor,
    agent_id: str,
    *,
    name: str,
    scopes: list[str] | None,
    expires_at: datetime | None,
) -> tuple[AgentCredential, str]:
    """Make a new token. The full token is returned once and never stored."""
    lock_agent(session, agent_id)
    agent = get(session, agent_id)
    if agent.status == "REVOKED":
        raise ConflictError("This agent is revoked for good. Register a new agent.")
    if expires_at is not None and expires_at <= utcnow():
        raise AegisError("The end date is in the past.")
    if actor.id is None:
        raise AegisError("Only a person can make a token.")
    token, key_id, secret_hash = auth.new_agent_token()
    row = AgentCredential(
        agent_id=agent.id,
        name=name,
        key_id=key_id,
        secret_hash=secret_hash,
        scopes=check_actions(scopes) if scopes is not None else None,
        created_by=actor.id,
        expires_at=expires_at,
    )
    session.add(row)
    session.flush()
    audit.append(
        session,
        "agent.token_issued",
        actor,
        agent_id=agent.id,
        details={
            "name": name,
            "key_id": key_id,
            "scopes": row.scopes,
            "expires_at": expires_at.isoformat() if expires_at else None,
        },
        is_demo=agent.is_demo,
    )
    return row, token


def revoke_token(
    session: Session, audit: AuditLog, actor: Actor, agent: Agent, row: AgentCredential, reason: str
) -> None:
    if row.revoked_at is not None:
        return
    now = utcnow()
    row.revoked_at, row.revoked_reason = now, reason
    for open_session in session.scalars(
        select(AgentSession).where(
            AgentSession.credential_id == row.id, AgentSession.status == "ACTIVE"
        )
    ):
        open_session.status, open_session.ended_at = "TERMINATED", now
        open_session.end_reason = "The token was revoked."
    session.flush()
    audit.append(
        session,
        "agent.token_revoked",
        actor,
        agent_id=agent.id,
        details={"key_id": row.key_id, "reason": reason},
        is_demo=agent.is_demo,
    )
