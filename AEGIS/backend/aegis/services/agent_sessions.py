"""Work sessions of agents, and reports from agents that AEGIS only observes."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from aegis.db.models import Agent, AgentCredential, AgentSession, SystemState, utcnow
from aegis.db.session import lock_agent
from aegis.errors import ConflictError, ForbiddenError, NotFoundError, TooManyRequestsError
from aegis.services.audit import Actor, AuditLog

MAX_OPEN = 20
FLAG_MEMORY = timedelta(hours=1)
REUSE_LIMIT = timedelta(hours=1)
IDLE_LIMIT = timedelta(hours=24)


def start(
    session: Session, audit: AuditLog, agent: Agent, credential: AgentCredential, label: str
) -> AgentSession:
    """Open a session.

    A frozen session blocks new ones until a person looks at it. New sessions also take over the
    warning marks of the last hour. An agent cannot shake off a freeze or a mark by starting again.
    """
    lock_agent(session, agent.id)
    session.refresh(agent)
    if agent.mode != "ENFORCED":
        raise ConflictError(
            "This agent is registered as OBSERVED. It can only send observations.",
            code="AGENT_OBSERVED",
        )
    if session.get_one(SystemState, 1).stopped:
        raise ForbiddenError("The emergency stop is on.", code="EMERGENCY_STOP_ACTIVE")
    if agent.status != "ACTIVE":
        raise ForbiddenError(f"The agent is {agent.status.lower()}.", code="AGENT_NOT_ACTIVE")
    mine = select(AgentSession).where(AgentSession.agent_id == agent.id)
    if session.scalar(mine.where(AgentSession.status == "QUARANTINED").limit(1)):
        raise ForbiddenError(
            "A session of this agent is frozen. A person must look at it first.",
            code="SESSION_QUARANTINED",
        )
    now = utcnow()
    is_open = (AgentSession.agent_id == agent.id, AgentSession.status == "ACTIVE")
    if (session.scalar(select(func.count()).where(*is_open)) or 0) >= MAX_OPEN:
        raise TooManyRequestsError(
            f"The agent has {MAX_OPEN} open sessions. End one first.", code="TOO_MANY_SESSIONS"
        )
    recent = session.scalars(mine.where(AgentSession.last_activity_at > now - FLAG_MEMORY))
    row = AgentSession(
        agent_id=agent.id,
        credential_id=credential.id,
        label=label,
        flags=sorted({flag for item in recent for flag in item.flags}),
    )
    session.add(row)
    agent.last_active_at = now
    session.flush()
    audit.append(
        session,
        "session.started",
        Actor("AGENT", agent.name, agent.id),
        agent_id=agent.id,
        session_id=row.id,
        status=row.status,
        details={"label": label, "key_id": credential.key_id, "flags": row.flags},
        is_demo=agent.is_demo,
    )
    return row


def current(
    session: Session, audit: AuditLog, agent: Agent, credential: AgentCredential, label: str
) -> AgentSession:
    """The open session with this label, or a new one.

    MCP clients do not know sessions. All their calls belong to one session until they are quiet
    for an hour, so the limits of a session count for them too.
    """
    lock_agent(session, agent.id)
    rows = session.scalars(
        select(AgentSession)
        .where(
            AgentSession.credential_id == credential.id,
            AgentSession.label == label,
            AgentSession.status == "ACTIVE",
        )
        .order_by(AgentSession.last_activity_at.desc())
    ).all()
    now = utcnow()
    if rows and rows[0].last_activity_at > now - REUSE_LIMIT:
        return rows[0]
    for row in rows:
        row.status, row.ended_at, row.end_reason = "ENDED", now, "No activity for an hour."
    return start(session, audit, agent, credential, label)


def mine(session: Session, credential: AgentCredential, session_id: str) -> AgentSession:
    row = session.get(AgentSession, session_id, populate_existing=True)
    if row is None or row.credential_id != credential.id:
        raise NotFoundError("This session does not exist.", code="SESSION_NOT_FOUND")
    return row


def finish(
    session: Session,
    audit: AuditLog,
    agent: Agent,
    credential: AgentCredential,
    session_id: str,
) -> AgentSession:
    """The agent says that it is done. It cannot end a frozen session in this way."""
    lock_agent(session, agent.id)
    row = mine(session, credential, session_id)
    if row.status != "ACTIVE":
        raise ConflictError(f"The session is {row.status.lower()}.", code="SESSION_NOT_ACTIVE")
    row.status, row.ended_at, row.end_reason = "ENDED", utcnow(), "The agent ended it."
    session.flush()
    audit.append(
        session,
        "session.ended",
        Actor("AGENT", agent.name, agent.id),
        agent_id=agent.id,
        session_id=row.id,
        status=row.status,
        details={"actions": row.action_count},
        is_demo=agent.is_demo,
    )
    return row


def observe(
    session: Session,
    audit: AuditLog,
    agent: Agent,
    *,
    action: str,
    resource: str,
    outcome: str,
    details: dict[str, Any],
) -> None:
    """Write down what an agent says that it did somewhere else.

    AEGIS did not check this action and could not stop it. The record says so.
    """
    agent.last_active_at = utcnow()
    audit.append(
        session,
        "observation.received",
        Actor("AGENT", agent.name, agent.id),
        agent_id=agent.id,
        action_type=action,
        resource=resource,
        status=outcome,
        # The words of the agent stay in their own field, so they cannot replace our marks.
        details={"enforced": False, "reported_by_agent": True, "report": details},
        is_demo=agent.is_demo,
    )


def end_idle(session: Session, audit: AuditLog) -> int:
    rows = session.scalars(
        select(AgentSession)
        .where(
            AgentSession.status == "ACTIVE", AgentSession.last_activity_at < utcnow() - IDLE_LIMIT
        )
        .with_for_update(skip_locked=True)
    ).all()
    for row in rows:
        row.status, row.ended_at, row.end_reason = "ENDED", utcnow(), "No activity for a day."
    return len(rows)
