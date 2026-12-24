"""Approval requests: the signed statement of what a person is asked to approve.

The statement holds the agent, the exact parameters (as a hash), the state of the target file and
the end time. AEGIS checks it again when the person decides. A changed row in the database cannot
turn an approval for one action into an approval for another one.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from aegis.core.canonical import canonical_text, sha256_hex
from aegis.core.signing import (
    PURPOSE_APPROVAL_GRANT,
    PURPOSE_APPROVAL_REQUEST,
    sign,
    verify,
)
from aegis.db.models import Action, Approval, new_id, utcnow
from aegis.services.audit import SYSTEM, Actor, AuditLog


def statement(row: Action, approval_id: str, expires_at: datetime, epoch: int) -> dict[str, Any]:
    return {
        "approval_id": approval_id,
        "action_id": row.id,
        "agent_id": row.agent_id,
        "session_id": row.session_id,
        "action": row.action_type,
        "params_hash": row.params_hash,
        "precondition": row.precondition,
        "action_hash": row.action_hash,
        "expires_at": expires_at.isoformat(),
        "epoch": epoch,
    }


def _body(text: str) -> dict[str, str]:
    return {"statement": text}


def create(
    session: Session, key: bytes, row: Action, *, ttl_seconds: int, epoch: int, now: datetime
) -> Approval:
    approval_id, expires_at = new_id(), now + timedelta(seconds=ttl_seconds)
    request = canonical_text(statement(row, approval_id, expires_at, epoch))
    approval = Approval(
        id=approval_id,
        action_id=row.id,
        agent_id=row.agent_id,
        status="PENDING",
        created_at=now,
        expires_at=expires_at,
        request=request,
        request_signature=sign(key, PURPOSE_APPROVAL_REQUEST, _body(request)),
        is_demo=row.is_demo,
    )
    session.add(approval)
    session.flush()
    return approval


def problem(key: bytes, approval: Approval, row: Action, epoch: int) -> str | None:
    """Return what is wrong with the record, or None when it is exactly what AEGIS signed."""
    if not verify(
        key, PURPOSE_APPROVAL_REQUEST, _body(approval.request), approval.request_signature
    ):
        return "The signature of the request is wrong."
    signed = json.loads(approval.request)
    if signed != statement(row, approval.id, approval.expires_at, signed["epoch"]):
        return "The action is not the one that was signed."
    if signed["epoch"] != epoch:
        return "The request is from before the last emergency stop."
    return None


def grant(key: bytes, approval: Approval, row: Action, user_id: str, now: datetime) -> None:
    """Sign the decision of the person. The grant is good for one use, and this is the use."""
    text = canonical_text(
        {
            "approval_id": approval.id,
            "request_sha256": sha256_hex(approval.request.encode("utf-8")),
            "action_hash": row.action_hash,
            "decided_by": user_id,
            "decided_at": now.isoformat(),
            "uses": 1,
        }
    )
    approval.grant, approval.grant_signature = text, sign(key, PURPOSE_APPROVAL_GRANT, _body(text))
    approval.status, approval.decided_by, approval.decided_at = "CONSUMED", user_id, now


def close(
    session: Session,
    audit: AuditLog,
    actor: Actor,
    approval: Approval,
    row: Action,
    *,
    status: str,
    action_status: str,
    note: str = "",
) -> None:
    """End a pending request without running the action. The exact parameters are deleted."""
    now = utcnow()
    approval.status, approval.decided_at, approval.note = status, now, note
    if actor.kind == "USER":
        approval.decided_by = actor.id
    row.status, row.finished_at, row.params = action_status, now, None
    session.flush()
    audit.append(
        session,
        f"approval.{status.lower()}",
        actor,
        agent_id=row.agent_id,
        session_id=row.session_id,
        correlation_id=row.correlation_id,
        action_id=row.id,
        action_type=row.action_type,
        resource=row.resource,
        decision=row.decision,
        risk_score=row.risk_score,
        risk_level=row.risk_level,
        status=action_status,
        details={"approval_id": approval.id, "action_hash": row.action_hash, "note": note},
        is_demo=row.is_demo,
    )


def _pending(
    session: Session, *where: Any, skip_locked: bool = False
) -> list[tuple[Approval, Action]]:
    query = (
        select(Approval, Action)
        .join(Action, Action.id == Approval.action_id)
        .where(Approval.status == "PENDING", *where)
        .order_by(Approval.id)
        .with_for_update(skip_locked=skip_locked)
    )
    return [(row[0], row[1]) for row in session.execute(query)]


def cancel(
    session: Session,
    audit: AuditLog,
    actor: Actor,
    *,
    agent_id: str | None = None,
    session_id: str | None = None,
    note: str = "",
) -> int:
    """Cancel open requests. Without an agent or a session: cancel all of them."""
    where: list[Any] = []
    if agent_id is not None:
        where.append(Approval.agent_id == agent_id)
    if session_id is not None:
        where.append(Action.session_id == session_id)
    found = _pending(session, *where)
    for approval, row in found:
        close(
            session,
            audit,
            actor,
            approval,
            row,
            status="CANCELLED",
            action_status="CANCELLED",
            note=note,
        )
    return len(found)


def expire_due(session: Session, audit: AuditLog, *, action_id: str | None = None) -> int:
    where: list[Any] = [Approval.expires_at <= utcnow()]
    if action_id is not None:
        where.append(Approval.action_id == action_id)
    found = _pending(session, *where, skip_locked=True)
    for approval, row in found:
        close(
            session,
            audit,
            SYSTEM,
            approval,
            row,
            status="EXPIRED",
            action_status="EXPIRED",
            note="Nobody decided in time.",
        )
    return len(found)
