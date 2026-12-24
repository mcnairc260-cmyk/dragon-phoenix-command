"""Decisions of people about waiting actions.

Only a signed-in person can decide. An agent token does not work on this API, so an agent can
never approve its own request. Before an approved action runs, AEGIS checks the signature, the end
time and the policies again.
"""

from __future__ import annotations

import json
import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy.orm import Session

from aegis.core.actions import ACTION_SPECS, parse_action
from aegis.core.detection import Severity
from aegis.core.permits import Precondition
from aegis.core.policy import Outcome
from aegis.core.reasons import ReasonCode
from aegis.core.redaction import mask_for_review
from aegis.core.resources import resolve
from aegis.core.signing import PURPOSE_PERMISSION_RULE, sign
from aegis.db.models import (
    Action,
    Agent,
    AgentCredential,
    AgentSession,
    Approval,
    PermissionRuleRow,
    SystemState,
    User,
    new_id,
    utcnow,
)
from aegis.db.session import lock_agent, lock_running
from aegis.errors import AegisError, ConflictError, ForbiddenError, NotFoundError, UnavailableError
from aegis.services import approval_records, incidents
from aegis.services.audit import SYSTEM, Actor
from aegis.services.evaluation import Request, params_hash, permission_statement
from aegis.services.executor_client import ExecutorNotReachedError, ExecutorUncertainError
from aegis.services.gateway import Gateway, Launch

log = logging.getLogger("aegis.approvals")

TRY_AGAIN = frozenset({ReasonCode.CONCURRENCY_LIMIT})
"""These reasons go away by themselves, so the request stays open."""


@dataclass(frozen=True)
class RuleRequest:
    """A narrow permission for the same target: how long, how often, and for which parameters."""

    hours: int
    max_uses: int
    exact_params: bool


def user_actor(user: User) -> Actor:
    return Actor("USER", user.username, user.id)


class Approvals:
    def __init__(self, gateway: Gateway, *, workers: int = 8) -> None:
        self._gateway = gateway
        self._db = gateway.db
        self._audit = gateway.audit
        self._key = gateway.approval_key
        self._pool = ThreadPoolExecutor(workers, thread_name_prefix="aegis-approved")

    def close(self) -> None:
        self._pool.shutdown(wait=True)

    def _load(
        self, session: Session, approval_id: str, action_hash: str
    ) -> tuple[Approval, Action]:
        """Lock the agent and the request, and check that the person saw this exact action."""
        found = session.get(Approval, approval_id)
        if found is None:
            raise NotFoundError("This approval request does not exist.")
        lock_agent(session, found.agent_id)
        approval = session.get_one(
            Approval, approval_id, populate_existing=True, with_for_update=True
        )
        row = session.get_one(
            Action, approval.action_id, populate_existing=True, with_for_update=True
        )
        if approval.status != "PENDING":
            raise ConflictError(
                f"This request is already {approval.status.lower()}. An approval works only once.",
                code="APPROVAL_NOT_PENDING",
            )
        if action_hash != row.action_hash:
            raise ConflictError(
                "This is not the action that you looked at. Load the page again.",
                code="APPROVAL_CHANGED",
            )
        return approval, row

    def approve(
        self,
        user: User,
        approval_id: str,
        *,
        action_hash: str,
        note: str = "",
        rule: RuleRequest | None = None,
    ) -> None:
        """Approve one action, once. It starts in the background."""
        if rule is not None and user.role != "admin":
            raise ForbiddenError("Only an administrator can make a permission rule.")
        self._check_executor()
        actor = user_actor(user)
        launch: Launch | None = None
        error: AegisError | None = None
        with self._db.begin() as session:
            lock_running(session)
            approval, row = self._load(session, approval_id, action_hash)
            state = session.get_one(SystemState, 1, populate_existing=True)
            now = utcnow()
            if approval.expires_at <= now:
                approval_records.expire_due(session, self._audit, action_id=row.id)
                error = ConflictError("The time for this request is over.", code="APPROVAL_EXPIRED")
            elif problem := approval_records.problem(self._key, approval, row, state.epoch):
                error = self._broken(session, approval, row, problem)
            else:
                launch, error = self._approve(session, state, user, approval, row, note, rule)
        if error is not None:
            raise error
        assert launch is not None
        log.info("action %s was approved by %s", launch.permit.action_id, actor.name)
        self._pool.submit(self._run, launch)

    def _approve(
        self,
        session: Session,
        state: SystemState,
        user: User,
        approval: Approval,
        row: Action,
        note: str,
        rule: RuleRequest | None,
    ) -> tuple[Launch | None, AegisError | None]:
        actor, now = user_actor(user), utcnow()
        agent = session.get_one(Agent, row.agent_id, populate_existing=True)
        agent_session = session.get_one(
            AgentSession, str(row.session_id), populate_existing=True, with_for_update=True
        )
        credential = session.get_one(
            AgentCredential, agent_session.credential_id, populate_existing=True
        )
        try:
            action = resolve(parse_action(row.action_type, json.loads(row.params or "{}")))
            same = params_hash(action) == row.params_hash
        except ValueError:  # every error of parsing and resolving is one
            same = False
        if not same:
            return None, self._broken(
                session, approval, row, "The stored parameters are not the ones that were signed."
            )
        request = Request(
            action,
            row.params_hash,
            row.reason,
            row.depth,
            Precondition.model_validate(row.precondition) if row.precondition else None,
        )
        evaluation = self._gateway.evaluator.evaluate(
            session,
            state=state,
            agent=agent,
            credential=credential,
            agent_session=agent_session,
            request=request,
            now=now,
            exclude=row.id,
        )
        decision = evaluation.decision
        if decision.effective.owner_cannot_approve and agent.owner_id == user.id:
            self._audit.append(
                session,
                "approval.refused",
                actor,
                agent_id=agent.id,
                action_id=row.id,
                correlation_id=row.correlation_id,
                details={"approval_id": approval.id, "why": "The owner tried to approve."},
                is_demo=row.is_demo,
            )
            return None, ForbiddenError(
                "You own this agent. The policy asks for the approval of another person.",
                code="OWNER_CANNOT_APPROVE",
            )
        if decision.outcome in (Outcome.DENY, Outcome.QUARANTINE):
            blocking = {r.code for r in decision.reasons if r.outcome is decision.outcome}
            if blocking <= TRY_AGAIN:
                return None, ConflictError(
                    "The agent runs too many actions at this moment. Approve again in a few seconds.",
                    code="TRY_AGAIN",
                )
            self._gateway.describe(row, request, evaluation)
            approval_records.close(
                session,
                self._audit,
                SYSTEM,
                approval,
                row,
                status="CANCELLED",
                action_status="DENIED",
                note=f"AEGIS checked the action again before it ran. {row.explanation}",
            )
            return None, ConflictError(
                f"The rules block this action now. {row.explanation}", code="POLICY_CHANGED"
            )
        approval_records.grant(self._key, approval, row, user.id, now)
        approval.note = note
        created = self._make_rule(session, user, approval, row, rule) if rule else None
        launch = self._gateway.prepare(
            session, state, agent, row, action, evaluation, now, approved=True
        )
        session.flush()
        self._audit.append(
            session,
            "approval.approved",
            actor,
            agent_id=agent.id,
            session_id=row.session_id,
            correlation_id=row.correlation_id,
            action_id=row.id,
            action_type=row.action_type,
            resource=row.resource,
            decision=row.decision,
            risk_score=evaluation.risk.score,
            risk_level=evaluation.risk.level.value,
            status=row.status,
            policy_versions=list(decision.policy_refs),
            details={
                "approval_id": approval.id,
                "action_hash": row.action_hash,
                "grant_signature": approval.grant_signature,
                "note": note,
                "permission_rule_id": created.id if created else None,
            },
            is_demo=row.is_demo,
        )
        return launch, None

    def _broken(
        self, session: Session, approval: Approval, row: Action, problem: str
    ) -> AegisError:
        """The stored request is not what AEGIS signed. Somebody changed the database."""
        approval_records.close(
            session,
            self._audit,
            SYSTEM,
            approval,
            row,
            status="CANCELLED",
            action_status="CANCELLED",
            note=problem,
        )
        incidents.report(
            session,
            self._audit,
            kind="APPROVAL_TAMPERING",
            severity=Severity.CRITICAL,
            title="An approval request was changed after AEGIS signed it",
            summary=problem,
            agent=session.get(Agent, row.agent_id),
            session_id=row.session_id,
            action_id=row.id,
        )
        return ConflictError(f"The request is not valid. {problem}", code="APPROVAL_INVALID")

    def _make_rule(
        self, session: Session, user: User, approval: Approval, row: Action, rule: RuleRequest
    ) -> PermissionRuleRow:
        """Allow the same target again for a limited time. Every other check stays on."""
        if len(row.resources) != 1:
            raise AegisError(
                "A permission rule works only for an action with exactly one target.",
                code="RULE_NOT_POSSIBLE",
            )
        signed = json.loads(row.params or "{}")
        target = resolve(parse_action(row.action_type, signed)).resources[0]
        created = PermissionRuleRow(
            id=new_id(),
            agent_id=row.agent_id,
            action_type=row.action_type,
            resource=target,
            params_hash=row.params_hash if rule.exact_params else None,
            max_uses=rule.max_uses,
            expires_at=(utcnow() + timedelta(hours=rule.hours)).replace(microsecond=0),
            approval_id=approval.id,
            created_by=user.id,
            created_at=utcnow(),
        )
        created.signature = sign(self._key, PURPOSE_PERMISSION_RULE, permission_statement(created))
        session.add(created)
        session.flush()
        self._audit.append(
            session,
            "permission_rule.created",
            user_actor(user),
            agent_id=row.agent_id,
            action_id=row.id,
            action_type=row.action_type,
            resource=target,
            status="ACTIVE",
            details={
                "rule_id": created.id,
                "max_uses": created.max_uses,
                "expires_at": created.expires_at.isoformat(),
                "exact_params": rule.exact_params,
            },
            is_demo=row.is_demo,
        )
        return created

    def reject(self, user: User, approval_id: str, *, action_hash: str, note: str = "") -> None:
        with self._db.begin() as session:
            approval, row = self._load(session, approval_id, action_hash)
            approval_records.close(
                session,
                self._audit,
                user_actor(user),
                approval,
                row,
                status="REJECTED",
                action_status="REJECTED",
                note=note,
            )

    def quarantine(self, user: User, approval_id: str, *, action_hash: str, note: str = "") -> None:
        """Reject the action and freeze its session."""
        actor = user_actor(user)
        with self._db.begin() as session:
            approval, row = self._load(session, approval_id, action_hash)
            approval_records.close(
                session,
                self._audit,
                actor,
                approval,
                row,
                status="QUARANTINED",
                action_status="REJECTED",
                note=note,
            )
            agent = session.get_one(Agent, row.agent_id)
            session_id = str(row.session_id)
            agent_session = session.get_one(AgentSession, session_id, with_for_update=True)
            if agent_session.status == "ACTIVE":
                agent_session.status, agent_session.ended_at = "QUARANTINED", utcnow()
                agent_session.end_reason = f"{user.username} froze the session."
            approval_records.cancel(
                session, self._audit, actor, session_id=session_id, note="The session is frozen."
            )
            incidents.report(
                session,
                self._audit,
                kind="SESSION_QUARANTINED",
                severity=Severity.HIGH,
                title="A session was frozen",
                summary=f"{user.username} froze the session. {note}".strip(),
                agent=agent,
                session_id=session_id,
                action_id=row.id,
            )
        self._gateway.kill(session_id=session_id)

    def _check_executor(self) -> None:
        """Do not use up an approval when nothing can run."""
        try:
            self._gateway.executor.control("status", timeout=10)
        except (ExecutorNotReachedError, ExecutorUncertainError, AegisError) as exc:
            raise UnavailableError(
                "The executor does not answer. The request stays open.", code="EXECUTOR_UNAVAILABLE"
            ) from exc

    def _run(self, launch: Launch) -> None:
        try:
            self._gateway.run(launch)
        except Exception:
            # The maintenance loop marks the action as UNKNOWN when its time is over.
            log.exception("the approved action %s could not be finished", launch.permit.action_id)

    # --- What the person sees

    @staticmethod
    def exact_params(row: Action) -> tuple[Any, list[str]]:
        """The full parameters with every secret masked, and the kinds of secrets."""
        if row.params is None:
            return row.params_logged, []
        return mask_for_review(json.loads(row.params))


def consequences(row: Action) -> dict[str, Any]:
    """What can happen when this action runs. It comes from AEGIS, never from the agent."""
    spec = ACTION_SPECS[row.action_type]
    writes = (row.params_logged or {}).get("writes", spec.side_effect)
    return {
        "label": spec.label,
        "side_effect": bool(writes),
        "destructive": spec.destructive,
        "outbound": spec.outbound,
        "reversible": spec.reversible,
        "consequence": spec.consequence,
    }
