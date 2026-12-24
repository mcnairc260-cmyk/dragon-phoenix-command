"""Turn database rows into answers."""

from __future__ import annotations

import json
from collections.abc import Iterable
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from aegis.core.actions import ACTION_SPECS
from aegis.db.models import (
    Action,
    Agent,
    AgentPolicy,
    AgentSession,
    Approval,
    AuditEvent,
    Incident,
    PermissionRuleRow,
    Policy,
    User,
    utcnow,
)
from aegis.services import reports


def columns(row: Any) -> dict[str, Any]:
    return {c.key: getattr(row, c.key) for c in row.__mapper__.column_attrs}


def agent_names(session: Session, ids: Iterable[str | None]) -> dict[str | None, str]:
    wanted = {i for i in ids if i}
    if not wanted:
        return {}
    rows = session.execute(select(Agent.id, Agent.name).where(Agent.id.in_(wanted)))
    return {row[0]: row[1] for row in rows}


def user_names(session: Session, ids: Iterable[str | None]) -> dict[str | None, str]:
    wanted = {i for i in ids if i}
    if not wanted:
        return {}
    rows = session.execute(select(User.id, User.username).where(User.id.in_(wanted)))
    return {row[0]: row[1] for row in rows}


def agents(session: Session, rows: list[Agent]) -> list[dict[str, Any]]:
    ids = [a.id for a in rows]
    owners = user_names(session, [a.owner_id for a in rows])
    numbers = reports.agent_numbers(session, ids)
    policies: dict[str, list[dict[str, Any]]] = {i: [] for i in ids}
    for agent_id, policy in session.execute(
        select(AgentPolicy.agent_id, Policy)
        .join(Policy, Policy.id == AgentPolicy.policy_id)
        .where(AgentPolicy.agent_id.in_(ids))
        .order_by(Policy.name)
    ):
        policies[agent_id].append(
            {"id": policy.id, "name": policy.name, "version": policy.current_version}
        )
    return [
        {
            **columns(a),
            "owner": owners.get(a.owner_id, "unknown"),
            "policies": policies[a.id],
            **numbers[a.id],
        }
        for a in rows
    ]


def sessions(session: Session, rows: list[AgentSession]) -> list[dict[str, Any]]:
    names = agent_names(session, [r.agent_id for r in rows])
    return [{**columns(r), "agent": names.get(r.agent_id, "unknown")} for r in rows]


def actions(session: Session, rows: list[Action]) -> list[dict[str, Any]]:
    names = agent_names(session, [r.agent_id for r in rows])
    return [{**columns(r), "agent": names.get(r.agent_id, "unknown")} for r in rows]


def action_detail(session: Session, row: Action) -> dict[str, Any]:
    approval_id = session.scalar(select(Approval.id).where(Approval.action_id == row.id))
    return {**actions(session, [row])[0], "approval_id": approval_id}


def approvals(session: Session, pairs: list[tuple[Approval, Action]]) -> list[dict[str, Any]]:
    names = agent_names(session, [a.agent_id for a, _ in pairs])
    users = user_names(session, [a.decided_by for a, _ in pairs])
    now = utcnow()
    out = []
    for approval, action in pairs:
        spec = ACTION_SPECS.get(action.action_type)
        late = approval.status == "PENDING" and approval.expires_at <= now
        out.append(
            {
                **columns(approval),
                "status": "EXPIRED" if late else approval.status,
                "agent": names.get(approval.agent_id, "unknown"),
                "decided_by": users.get(approval.decided_by),
                "action_type": action.action_type,
                "label": spec.label if spec else action.action_type,
                "resource": action.resource,
                "risk_score": action.risk_score,
                "risk_level": action.risk_level,
            }
        )
    return out


def permission_rules(session: Session, rows: list[PermissionRuleRow]) -> list[dict[str, Any]]:
    names = agent_names(session, [r.agent_id for r in rows])
    users = user_names(session, [r.created_by for r in rows])
    now = utcnow()
    return [
        {
            **columns(r),
            "agent": names.get(r.agent_id, "unknown"),
            "created_by": users.get(r.created_by, "unknown"),
            "exact_params": r.params_hash is not None,
            "active": r.revoked_at is None and r.expires_at > now and r.uses < r.max_uses,
        }
        for r in rows
    ]


def incidents(session: Session, rows: list[Incident]) -> list[dict[str, Any]]:
    names = agent_names(session, [r.agent_id for r in rows])
    users = user_names(session, [r.handled_by for r in rows])
    return [
        {
            **columns(r),
            "agent": names.get(r.agent_id),
            "handled_by": users.get(r.handled_by),
        }
        for r in rows
    ]


def audit_event(row: AuditEvent) -> dict[str, Any]:
    return {**columns(row), "payload": json.loads(row.payload)}


def cursor(row: Any, moment: datetime) -> str:
    """The place in a list that is sorted by time and id."""
    return f"{moment.isoformat()}|{row.id}"


def read_cursor(value: str | None) -> tuple[datetime, str] | None:
    if not value:
        return None
    moment, _, row_id = value.partition("|")
    try:
        return datetime.fromisoformat(moment), row_id
    except ValueError:
        return None
