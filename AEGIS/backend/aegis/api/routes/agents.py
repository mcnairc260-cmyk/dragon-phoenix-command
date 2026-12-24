"""The agent registry, sessions and workspaces."""

from __future__ import annotations

from datetime import timedelta
from typing import Any, Literal

from fastapi import APIRouter, Query
from sqlalchemy import select

from aegis.api import schemas as s
from aegis.api import views
from aegis.api.deps import Admin, Auditor, Operator, Svc
from aegis.api.services import Services
from aegis.core import policy as engine
from aegis.db.models import Agent, AgentCredential, AgentSession, utcnow
from aegis.db.session import lock_agent
from aegis.errors import ForbiddenError, NotFoundError, UnavailableError
from aegis.services import containment, policies, registry
from aegis.services.executor_client import ExecutorNotReachedError, ExecutorUncertainError

router = APIRouter()


@router.get("/agents", tags=["Agents"])
def list_agents(person: Auditor, svc: Svc, demo: bool = False) -> list[s.AgentOut]:
    with svc.db.begin() as session:
        rows = session.scalars(
            select(Agent).where(Agent.is_demo == demo).order_by(Agent.name).limit(500)
        ).all()
        return [s.AgentOut.model_validate(a) for a in views.agents(session, list(rows))]


def _detail(svc: Services, agent_id: str) -> s.AgentDetailOut:
    with svc.db.begin() as session:
        agent = registry.get(session, agent_id)
        tokens = session.scalars(
            select(AgentCredential)
            .where(AgentCredential.agent_id == agent.id)
            .order_by(AgentCredential.created_at.desc())
        ).all()
        return s.AgentDetailOut.model_validate(
            {
                **views.agents(session, [agent])[0],
                "tokens": [s.TokenOut.model_validate(t) for t in tokens],
            }
        )


@router.post("/agents", tags=["Agents"], status_code=201)
def register_agent(body: s.AgentIn, person: Admin, svc: Svc) -> s.AgentDetailOut:
    """Register an agent. It can do nothing until it has actions, resources and a policy."""
    data = body.model_dump(exclude_none=True)
    with svc.db.begin() as session:
        agent = registry.create(session, svc.audit, person.actor, data)
        agent_id = agent.id
    return _detail(svc, agent_id)


@router.get("/agents/{agent_id}", tags=["Agents"])
def get_agent(agent_id: str, person: Auditor, svc: Svc) -> s.AgentDetailOut:
    return _detail(svc, agent_id)


@router.patch("/agents/{agent_id}", tags=["Agents"])
def change_agent(agent_id: str, body: s.AgentPatch, person: Admin, svc: Svc) -> s.AgentDetailOut:
    changes = {k: v for k, v in body.model_dump(exclude_unset=True).items() if v is not None}
    with svc.db.begin() as session:
        registry.update(session, svc.audit, person.actor, agent_id, changes)
    return _detail(svc, agent_id)


@router.post("/agents/{agent_id}/status", tags=["Agents"])
def change_status(agent_id: str, body: s.AgentStatusIn, person: Operator, svc: Svc) -> s.StoppedOut:
    """Suspend, disable, revoke or activate an agent.

    An operator can suspend an agent and end a suspension. The rest needs an administrator.
    """
    with svc.db.begin() as session:
        now_disabled = registry.get(session, agent_id).status == "DISABLED"
    if person.user.role != "admin" and (body.status in ("DISABLED", "REVOKED") or now_disabled):
        raise ForbiddenError("Only an administrator can do this.")
    with svc.db.begin() as session:
        containment.set_status(session, svc.audit, person.actor, agent_id, body.status, body.reason)
    problem = None if body.status == "ACTIVE" else svc.gateway.kill(agent_id=agent_id)
    return s.StoppedOut(executor_problem=problem)


@router.put("/agents/{agent_id}/policies", tags=["Agents"])
def assign_policies(
    agent_id: str, body: s.PolicyIdsIn, person: Admin, svc: Svc
) -> s.AgentDetailOut:
    with svc.db.begin() as session:
        lock_agent(session, agent_id)
        agent = registry.get(session, agent_id)
        policies.assign(session, svc.audit, person.actor, agent, body.policy_ids)
    return _detail(svc, agent_id)


@router.get("/agents/{agent_id}/effective-policy", tags=["Agents"])
def effective_policy(agent_id: str, person: Auditor, svc: Svc) -> dict[str, Any]:
    """The limits and answers that result from all policies of this agent together."""
    with svc.db.begin() as session:
        loaded = policies.policies_for(session, registry.get(session, agent_id))
    merged = engine.merge(loaded)
    return {
        "policies": [p.ref for p in loaded],
        "limits": merged.limits.model_dump(mode="json"),
        "risk": merged.risk.model_dump(mode="json"),
        "detection": {k.value: v.value for k, v in merged.detection.items()},
        "approval_ttl_seconds": merged.approval_ttl_seconds,
        "owner_cannot_approve": merged.owner_cannot_approve,
        "redact_secrets": merged.redact_secrets,
        "on_injection": merged.on_injection,
    }


@router.post("/agents/{agent_id}/tokens", tags=["Agents"], status_code=201)
def make_token(agent_id: str, body: s.TokenIn, person: Admin, svc: Svc) -> s.NewTokenOut:
    """Make a token for this agent. The full token is shown only in this answer."""
    expires_at = utcnow() + timedelta(days=body.days) if body.days else None
    with svc.db.begin() as session:
        row, token = registry.issue_token(
            session,
            svc.audit,
            person.actor,
            agent_id,
            name=body.name,
            scopes=body.scopes,
            expires_at=expires_at,
        )
        return s.NewTokenOut(token=token, info=s.TokenOut.model_validate(row))


@router.post("/agents/{agent_id}/tokens/{token_id}/revoke", tags=["Agents"])
def revoke_token(
    agent_id: str, token_id: str, body: s.ReasonIn, person: Operator, svc: Svc
) -> s.StoppedOut:
    """Make a token void at once. All sessions that use it end."""
    with svc.db.begin() as session:
        lock_agent(session, agent_id)
        agent = registry.get(session, agent_id)
        row = session.get(AgentCredential, token_id)
        if row is None or row.agent_id != agent.id:
            raise NotFoundError("This token does not exist.")
        ended = list(
            session.scalars(
                select(AgentSession.id).where(
                    AgentSession.credential_id == row.id, AgentSession.status == "ACTIVE"
                )
            )
        )
        registry.revoke_token(session, svc.audit, person.actor, agent, row, body.reason)
    problems = [p for p in (svc.gateway.kill(session_id=i) for i in ended) if p]
    return s.StoppedOut(executor_problem=problems[0] if problems else None)


# --- Sessions


@router.get("/sessions", tags=["Sessions"])
def list_sessions(
    person: Auditor,
    svc: Svc,
    demo: bool = False,
    agent_id: str | None = None,
    status: Literal["ACTIVE", "ENDED", "TERMINATED", "QUARANTINED"] | None = None,
    limit: int = Query(default=100, ge=1, le=200),
) -> list[s.SessionOut]:
    query = (
        select(AgentSession)
        .join(Agent, Agent.id == AgentSession.agent_id)
        .where(Agent.is_demo == demo)
        .order_by(AgentSession.last_activity_at.desc())
        .limit(limit)
    )
    if agent_id:
        query = query.where(AgentSession.agent_id == agent_id)
    if status:
        query = query.where(AgentSession.status == status)
    with svc.db.begin() as session:
        rows = list(session.scalars(query))
        return [s.SessionOut.model_validate(r) for r in views.sessions(session, rows)]


@router.post("/sessions/{session_id}/end", tags=["Sessions"])
def end_session(session_id: str, body: s.ReasonIn, person: Operator, svc: Svc) -> s.StoppedOut:
    """End a session and stop what it runs. This also clears a frozen session."""
    with svc.db.begin() as session:
        containment.end_session(session, svc.audit, person.actor, session_id, body.reason)
    return s.StoppedOut(executor_problem=svc.gateway.kill(session_id=session_id))


# --- Workspaces: the files that an agent works with


def _order(svc: Services, kind: str, **fields: Any) -> dict[str, Any]:
    try:
        return svc.executor.control(kind, **fields)
    except (ExecutorNotReachedError, ExecutorUncertainError) as exc:
        raise UnavailableError(
            "The executor does not answer.", code="EXECUTOR_UNAVAILABLE"
        ) from exc


@router.get("/agents/{agent_id}/workspace", tags=["Workspaces"])
def list_workspace(agent_id: str, person: Auditor, svc: Svc, path: str = ".") -> s.FolderOut:
    with svc.db.begin() as session:
        registry.get(session, agent_id)
    found = _order(svc, "workspace_list", agent_id=agent_id, path=path)
    return s.FolderOut(path=path, entries=found["entries"], more=found["more"])


@router.get("/agents/{agent_id}/workspace/file", tags=["Workspaces"])
def read_workspace_file(
    agent_id: str, person: Operator, svc: Svc, path: str = Query(min_length=1, max_length=500)
) -> s.FileOut:
    with svc.db.begin() as session:
        agent = registry.get(session, agent_id)
        svc.audit.append(
            session,
            "workspace.read",
            person.actor,
            agent_id=agent.id,
            resource=f"workspace:/{path}",
            is_demo=agent.is_demo,
        )
    found = _order(svc, "workspace_read", agent_id=agent_id, path=path)
    return s.FileOut(path=path, **found)


@router.put("/agents/{agent_id}/workspace/file", tags=["Workspaces"])
def put_workspace_file(agent_id: str, body: s.FileIn, person: Admin, svc: Svc) -> s.Done:
    """Give the agent a file to work with."""
    with svc.db.begin() as session:
        agent = registry.get(session, agent_id)
        svc.audit.append(
            session,
            "workspace.written",
            person.actor,
            agent_id=agent.id,
            resource=f"workspace:/{body.path}",
            details={"bytes": len(body.content.encode("utf-8"))},
            is_demo=agent.is_demo,
        )
    _order(svc, "workspace_put", agent_id=agent_id, path=body.path, content=body.content)
    return s.Done()
