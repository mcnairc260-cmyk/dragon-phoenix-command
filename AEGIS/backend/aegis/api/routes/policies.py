"""Policies: read, write, check and try out."""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from aegis.api import schemas as s
from aegis.api import views
from aegis.api.deps import Admin, Auditor, Svc
from aegis.core.actions import ActionError, parse_action
from aegis.core.defaults import TEMPLATES
from aegis.core.policy import LoadedPolicy, PolicyDocument
from aegis.core.resources import InvalidResourceError, resolve
from aegis.db.models import (
    AgentCredential,
    AgentPolicy,
    AgentSession,
    Policy,
    PolicyVersion,
    SystemState,
    new_id,
    utcnow,
)
from aegis.errors import AegisError
from aegis.services import policies, registry
from aegis.services.evaluation import Request, params_hash

router = APIRouter(tags=["Policies"])


def _agents_with(session: Session) -> dict[str, int]:
    return dict(
        session.execute(
            select(AgentPolicy.policy_id, func.count()).group_by(AgentPolicy.policy_id)
        ).all()
    )


def _detail(session: Session, policy: Policy) -> s.PolicyDetailOut:
    document = policies.load(session, policy).document
    return s.PolicyDetailOut.model_validate(
        {
            **views.columns(policy),
            "agents": _agents_with(session).get(policy.id, 0),
            "document": document.as_json(),
            "warnings": policies.warnings(document),
        }
    )


@router.get("/policies")
def list_policies(person: Auditor, svc: Svc, archived: bool = False) -> list[s.PolicyOut]:
    query = select(Policy).order_by(Policy.is_baseline.desc(), Policy.name)
    if not archived:
        query = query.where(Policy.status == "ACTIVE")
    with svc.db.begin() as session:
        used = _agents_with(session)
        return [
            s.PolicyOut.model_validate({**views.columns(p), "agents": used.get(p.id, 0)})
            for p in session.scalars(query)
        ]


@router.post("/policies", status_code=201)
def create_policy(body: s.PolicyIn, person: Admin, svc: Svc) -> s.PolicyDetailOut:
    document = policies.parse_document(body.document)
    with svc.db.begin() as session:
        policy = policies.create(
            session,
            svc.audit,
            person.actor,
            name=body.name,
            description=body.description,
            document=document,
            comment=body.comment,
        )
        return _detail(session, policy)


@router.get("/policies/schema")
def policy_schema(person: Auditor) -> dict[str, Any]:
    """The JSON schema of a policy document."""
    return PolicyDocument.model_json_schema()


@router.get("/policies/templates")
def policy_templates(person: Auditor) -> list[s.TemplateOut]:
    return [
        s.TemplateOut(name=name, description=description, document=document)
        for name, (description, document) in TEMPLATES.items()
    ]


@router.post("/policies/check")
def check_policy(body: s.PolicyCheckIn, person: Auditor) -> s.PolicyCheckOut:
    """Look for mistakes in a draft. Nothing is saved."""
    try:
        document = policies.parse_document(body.document)
    except AegisError as exc:
        return s.PolicyCheckOut(ok=False, problems=exc.details or [], warnings=[])
    return s.PolicyCheckOut(ok=True, problems=[], warnings=policies.warnings(document))


@router.post("/policies/simulate")
def simulate(body: s.SimulateIn, person: Auditor, svc: Svc) -> s.SimulateOut:
    """Ask what AEGIS would decide. Nothing runs, and nothing is saved.

    Give a ``document`` to try a draft in place of the saved policy.
    """
    try:
        action = resolve(parse_action(body.action, body.params))
    except (ActionError, InvalidResourceError) as exc:
        raise AegisError(
            str(exc), code="MALFORMED_ACTION", details=getattr(exc, "details", None)
        ) from exc
    draft = policies.parse_document(body.document) if body.document is not None else None
    now = utcnow()
    with svc.db.begin() as session:
        agent = registry.get(session, body.agent_id)
        loaded = policies.policies_for(session, agent)
        if draft is not None:
            saved = policies.get(session, body.policy_id) if body.policy_id else None
            new = LoadedPolicy(
                saved.id if saved else "draft",
                saved.name if saved else "draft",
                (saved.current_version if saved else 0) + 1,
                draft,
                baseline=bool(saved and saved.is_baseline),
            )
            loaded = [p for p in loaded if p.id != new.id] + [new]
        found = svc.evaluator.evaluate(
            session,
            state=session.get_one(SystemState, 1),
            agent=agent,
            credential=AgentCredential(scopes=None),
            agent_session=AgentSession(
                id=new_id(),
                agent_id=agent.id,
                status="ACTIVE",
                flags=[],
                action_count=0,
                started_at=now,
            ),
            request=Request(action, params_hash(action)),
            now=now,
            loaded=loaded,
        )
        session.rollback()
    return s.SimulateOut(
        decision=found.decision.outcome.value,
        explanation=found.decision.explanation,
        reasons=[r.as_dict() for r in found.decision.reasons],
        risk_score=found.risk.score,
        risk_level=found.risk.level.value,
        risk=[c.as_dict() for c in found.risk.contributions],
        findings=[f.as_dict() for f in found.findings],
        sensitivity=found.decision.sensitivity.value,
        resources=list(action.resources),
        policies=list(found.decision.policy_refs),
    )


@router.get("/policies/{policy_id}")
def get_policy(policy_id: str, person: Auditor, svc: Svc) -> s.PolicyDetailOut:
    with svc.db.begin() as session:
        return _detail(session, policies.get(session, policy_id))


@router.get("/policies/{policy_id}/versions")
def list_versions(policy_id: str, person: Auditor, svc: Svc) -> list[s.PolicyVersionOut]:
    with svc.db.begin() as session:
        policy = policies.get(session, policy_id)
        rows = session.scalars(
            select(PolicyVersion)
            .where(PolicyVersion.policy_id == policy.id)
            .order_by(PolicyVersion.version.desc())
            .limit(100)
        ).all()
        users = views.user_names(session, [r.created_by for r in rows])
        return [
            s.PolicyVersionOut.model_validate(
                {
                    **views.columns(r),
                    "created_by": users.get(r.created_by),
                    "document": json.loads(r.document),
                }
            )
            for r in rows
        ]


@router.post("/policies/{policy_id}/versions", status_code=201)
def save_version(
    policy_id: str, body: s.PolicyVersionIn, person: Admin, svc: Svc
) -> s.PolicyDetailOut:
    """Save a new version. Old versions never change, so every old decision stays explainable."""
    document = policies.parse_document(body.document)
    with svc.db.begin() as session:
        policy = policies.add_version(
            session,
            svc.audit,
            person.actor,
            policy_id,
            document=document,
            comment=body.comment,
            based_on=body.based_on,
        )
        return _detail(session, policy)


@router.post("/policies/{policy_id}/archive")
def archive_policy(policy_id: str, person: Admin, svc: Svc) -> s.Done:
    with svc.db.begin() as session:
        policies.archive(session, svc.audit, person.actor, policy_id)
    return s.Done()
