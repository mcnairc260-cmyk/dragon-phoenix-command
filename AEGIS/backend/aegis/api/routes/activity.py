"""Actions, approvals, permission rules and incidents."""

from __future__ import annotations

from fastapi import APIRouter, Query
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from aegis.api import schemas as s
from aegis.api import views
from aegis.api.deps import Auditor, Operator, Person, Svc
from aegis.db.models import Action, Agent, Approval, Incident, PermissionRuleRow, utcnow
from aegis.errors import NotFoundError
from aegis.services import approvals, incidents
from aegis.services.approvals import RuleRequest
from aegis.services.reports import SEVERITY_ORDER

router = APIRouter()


@router.get("/actions", tags=["Actions"])
def list_actions(
    person: Auditor,
    svc: Svc,
    demo: bool = False,
    agent_id: str | None = None,
    session_id: str | None = None,
    correlation_id: str | None = None,
    status: str | None = Query(default=None, max_length=20),
    decision: s.DecisionName | None = None,
    action_type: str | None = Query(default=None, max_length=64),
    after: str | None = Query(default=None, max_length=100),
    limit: int = Query(default=50, ge=1, le=200),
) -> s.ActionPage:
    """Actions, newest first. Use ``next`` as ``after`` to get the following page."""
    query = select(Action).where(Action.is_demo == demo)
    for column, value in (
        (Action.agent_id, agent_id),
        (Action.session_id, session_id),
        (Action.correlation_id, correlation_id),
        (Action.status, status),
        (Action.decision, decision),
        (Action.action_type, action_type),
    ):
        if value:
            query = query.where(column == value)
    if place := views.read_cursor(after):
        query = query.where(
            or_(
                Action.created_at < place[0],
                and_(Action.created_at == place[0], Action.id < place[1]),
            )
        )
    query = query.order_by(Action.created_at.desc(), Action.id.desc()).limit(limit + 1)
    with svc.db.begin() as session:
        rows = list(session.scalars(query))
        more = len(rows) > limit
        rows = rows[:limit]
        items = [s.ActionOut.model_validate(r) for r in views.actions(session, rows)]
    return s.ActionPage(
        items=items, next=views.cursor(rows[-1], rows[-1].created_at) if more else None
    )


@router.get("/actions/{action_id}", tags=["Actions"])
def get_action(action_id: str, person: Auditor, svc: Svc) -> s.ActionDetailOut:
    with svc.db.begin() as session:
        row = session.get(Action, action_id)
        if row is None:
            raise NotFoundError("This action does not exist.")
        return s.ActionDetailOut.model_validate(views.action_detail(session, row))


# --- Approvals


@router.get("/approvals", tags=["Approvals"])
def list_approvals(
    person: Auditor,
    svc: Svc,
    demo: bool = False,
    open_only: bool = True,
    limit: int = Query(default=100, ge=1, le=200),
) -> list[s.ApprovalOut]:
    query = (
        select(Approval, Action)
        .join(Action, Action.id == Approval.action_id)
        .where(Approval.is_demo == demo)
        .limit(limit)
    )
    if open_only:
        query = query.where(Approval.status == "PENDING", Approval.expires_at > utcnow())
        query = query.order_by(Approval.expires_at)
    else:
        query = query.order_by(Approval.created_at.desc())
    with svc.db.begin() as session:
        pairs = [(row[0], row[1]) for row in session.execute(query)]
        return [s.ApprovalOut.model_validate(r) for r in views.approvals(session, pairs)]


def _approval(session: Session, person: Person, approval_id: str) -> s.ApprovalDetailOut:
    approval = session.get(Approval, approval_id)
    if approval is None:
        raise NotFoundError("This approval request does not exist.")
    row = session.get_one(Action, approval.action_id)
    agent = session.get_one(Agent, approval.agent_id)
    params, masked = approvals.Approvals.exact_params(row)
    return s.ApprovalDetailOut.model_validate(
        {
            **views.approvals(session, [(approval, row)])[0],
            "action": views.action_detail(session, row),
            "params": params,
            "params_masked": masked,
            "params_complete": row.params is not None,
            "effects": approvals.consequences(row),
            "can_make_rule": len(row.resources) == 1 and person.user.role == "admin",
            "you_own_agent": agent.owner_id == person.user.id,
        }
    )


@router.get("/approvals/{approval_id}", tags=["Approvals"])
def get_approval(approval_id: str, person: Auditor, svc: Svc) -> s.ApprovalDetailOut:
    """Everything that a person needs to decide: the exact parameters, the risk and the effects."""
    with svc.db.begin() as session:
        return _approval(session, person, approval_id)


@router.post("/approvals/{approval_id}/approve", tags=["Approvals"])
def approve(approval_id: str, body: s.ApproveIn, person: Operator, svc: Svc) -> s.Done:
    """Approve this exact action, once. It starts at once, in the background."""
    svc.approvals.approve(
        person.user,
        approval_id,
        action_hash=body.action_hash,
        note=body.note,
        rule=RuleRequest(**body.rule.model_dump()) if body.rule else None,
    )
    return s.Done()


@router.post("/approvals/{approval_id}/reject", tags=["Approvals"])
def reject(approval_id: str, body: s.RefuseIn, person: Operator, svc: Svc) -> s.Done:
    svc.approvals.reject(person.user, approval_id, action_hash=body.action_hash, note=body.note)
    return s.Done()


@router.post("/approvals/{approval_id}/quarantine", tags=["Approvals"])
def quarantine(approval_id: str, body: s.RefuseIn, person: Operator, svc: Svc) -> s.Done:
    """Reject the action and freeze the session of the agent."""
    svc.approvals.quarantine(person.user, approval_id, action_hash=body.action_hash, note=body.note)
    return s.Done()


# --- Permission rules


@router.get("/permission-rules", tags=["Approvals"])
def list_permission_rules(
    person: Auditor, svc: Svc, demo: bool = False
) -> list[s.PermissionRuleOut]:
    query = (
        select(PermissionRuleRow)
        .join(Agent, Agent.id == PermissionRuleRow.agent_id)
        .where(Agent.is_demo == demo)
        .order_by(PermissionRuleRow.created_at.desc())
        .limit(200)
    )
    with svc.db.begin() as session:
        rows = views.permission_rules(session, list(session.scalars(query)))
        return [s.PermissionRuleOut.model_validate(r) for r in rows]


@router.post("/permission-rules/{rule_id}/revoke", tags=["Approvals"])
def revoke_permission_rule(rule_id: str, person: Operator, svc: Svc) -> s.Done:
    with svc.db.begin() as session:
        row = session.get(PermissionRuleRow, rule_id, with_for_update=True)
        if row is None:
            raise NotFoundError("This permission rule does not exist.")
        if row.revoked_at is None:
            row.revoked_at = utcnow()
            svc.audit.append(
                session,
                "permission_rule.revoked",
                person.actor,
                agent_id=row.agent_id,
                action_type=row.action_type,
                resource=row.resource,
                status="REVOKED",
                details={"rule_id": row.id, "uses": row.uses},
            )
    return s.Done()


# --- Incidents


@router.get("/incidents", tags=["Incidents"])
def list_incidents(
    person: Auditor,
    svc: Svc,
    demo: bool = False,
    open_only: bool = False,
    limit: int = Query(default=100, ge=1, le=200),
) -> list[s.IncidentOut]:
    query = select(Incident).where(Incident.is_demo == demo).limit(limit)
    if open_only:
        query = query.where(Incident.status.in_(("OPEN", "INVESTIGATING")))
        query = query.order_by(SEVERITY_ORDER, Incident.last_seen_at.desc())
    else:
        query = query.order_by(Incident.last_seen_at.desc())
    with svc.db.begin() as session:
        rows = views.incidents(session, list(session.scalars(query)))
        return [s.IncidentOut.model_validate(r) for r in rows]


@router.get("/incidents/{incident_id}", tags=["Incidents"])
def get_incident(incident_id: str, person: Auditor, svc: Svc) -> s.IncidentOut:
    with svc.db.begin() as session:
        row = session.get(Incident, incident_id)
        if row is None:
            raise NotFoundError("This incident does not exist.")
        return s.IncidentOut.model_validate(views.incidents(session, [row])[0])


@router.patch("/incidents/{incident_id}", tags=["Incidents"])
def change_incident(
    incident_id: str, body: s.IncidentPatch, person: Operator, svc: Svc
) -> s.IncidentOut:
    with svc.db.begin() as session:
        row = incidents.update(
            session, svc.audit, person.actor, incident_id, status=body.status, note=body.note
        )
        return s.IncidentOut.model_validate(views.incidents(session, [row])[0])
