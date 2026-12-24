"""Hold back an agent: suspend, disable or revoke it, or end one of its sessions.

These functions change the database only. The caller sends the stop order to the executor after
the transaction is saved. The executor then refuses all permits that are older than that order.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from aegis.db.models import Agent, AgentCredential, AgentSession, utcnow
from aegis.db.session import lock_agent
from aegis.errors import AegisError, ConflictError, NotFoundError
from aegis.services import approval_records, registry
from aegis.services.audit import Actor, AuditLog

STATUSES = ("ACTIVE", "SUSPENDED", "DISABLED", "REVOKED")
_EVENTS = {
    "ACTIVE": "agent.activated",
    "SUSPENDED": "agent.suspended",
    "DISABLED": "agent.disabled",
    "REVOKED": "agent.revoked",
}


def set_status(
    session: Session, audit: AuditLog, actor: Actor, agent_id: str, status: str, reason: str
) -> Agent:
    """Change the status of an agent.

    SUSPENDED: a short break. The sessions stay, but every request is blocked.
    DISABLED: switched off. The sessions end. An administrator can switch it on again.
    REVOKED: off for good. All tokens are void, and there is no way back.
    """
    if status not in STATUSES:
        raise AegisError("This status does not exist.")
    lock_agent(session, agent_id)
    agent = registry.get(session, agent_id)
    if agent.status == "REVOKED":
        raise ConflictError("This agent is revoked for good. Register a new agent.")
    if agent.status == status:
        raise ConflictError(f"The agent is {status.lower()} already.")
    before = agent.status
    agent.status, agent.status_reason, agent.status_changed_at = status, reason, utcnow()
    session.flush()
    audit.append(
        session,
        _EVENTS[status],
        actor,
        agent_id=agent.id,
        status=status,
        details={"before": before, "reason": reason},
        is_demo=agent.is_demo,
    )
    if status == "ACTIVE":
        return agent
    approval_records.cancel(
        session, audit, actor, agent_id=agent.id, note=f"The agent is {status.lower()}."
    )
    if status == "REVOKED":
        tokens = session.scalars(
            select(AgentCredential).where(
                AgentCredential.agent_id == agent.id, AgentCredential.revoked_at.is_(None)
            )
        ).all()
        for row in tokens:
            registry.revoke_token(session, audit, actor, agent, row, "The agent was revoked.")
    if status in ("DISABLED", "REVOKED"):
        open_sessions = session.scalars(
            select(AgentSession).where(
                AgentSession.agent_id == agent.id, AgentSession.status == "ACTIVE"
            )
        ).all()
        for item in open_sessions:
            _end(session, audit, actor, agent, item, f"The agent was {status.lower()}.")
    return agent


def end_session(
    session: Session, audit: AuditLog, actor: Actor, session_id: str, reason: str
) -> AgentSession:
    """End a session. This also clears a frozen session, so that the agent can start a new one."""
    found = session.get(AgentSession, session_id)
    if found is None:
        raise NotFoundError("This session does not exist.")
    lock_agent(session, found.agent_id)
    item = session.get_one(AgentSession, session_id, populate_existing=True, with_for_update=True)
    if item.status not in ("ACTIVE", "QUARANTINED"):
        raise ConflictError("This session is over already.")
    agent = registry.get(session, item.agent_id)
    approval_records.cancel(
        session, audit, actor, session_id=item.id, note="The session was ended."
    )
    _end(session, audit, actor, agent, item, reason)
    return item


def _end(
    session: Session,
    audit: AuditLog,
    actor: Actor,
    agent: Agent,
    item: AgentSession,
    reason: str,
) -> None:
    before = item.status
    item.status, item.end_reason, item.ended_at = "TERMINATED", reason, utcnow()
    session.flush()
    audit.append(
        session,
        "session.terminated",
        actor,
        agent_id=agent.id,
        session_id=item.id,
        status=item.status,
        details={"before": before, "reason": reason},
        is_demo=agent.is_demo,
    )
