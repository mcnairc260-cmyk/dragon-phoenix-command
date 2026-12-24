"""Collect the facts about a request from the database, and let the policy engine decide."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

import jsonschema
from sqlalchemy import exists, func, select
from sqlalchemy.orm import Session

from aegis.core import detection, policy, risk
from aegis.core.actions import ActionType
from aegis.core.canonical import content_hash
from aegis.core.detection import BehaviorFacts, Detector, Finding, Severity
from aegis.core.permits import McpTarget, Precondition
from aegis.core.policy import Decision, Outcome, SessionFlag
from aegis.core.reasons import ReasonCode
from aegis.core.resources import ResolvedAction, Violation
from aegis.core.risk import RiskInput, RiskResult
from aegis.core.signing import PURPOSE_PERMISSION_RULE, verify
from aegis.core.visibility import VisibleFiles, visible_files
from aegis.db.models import (
    Action,
    Agent,
    AgentCredential,
    AgentSession,
    McpServer,
    PermissionRuleRow,
    SystemState,
)
from aegis.services import costs, policies, stored_settings

RECENT = timedelta(minutes=10)

VIOLATION_CODES = frozenset(
    {
        ReasonCode.ACTION_NOT_AUTHORIZED,
        ReasonCode.CREDENTIAL_SCOPE_EXCEEDED,
        ReasonCode.RESOURCE_NOT_PERMITTED,
        ReasonCode.PATH_OUTSIDE_WORKSPACE,
        ReasonCode.COMMAND_FORBIDDEN,
        ReasonCode.COMMAND_ARGUMENT_FORBIDDEN,
        ReasonCode.DESTINATION_FORBIDDEN,
        ReasonCode.RULE_DENY,
        ReasonCode.RULE_QUARANTINE,
        ReasonCode.DETECTION_RESPONSE,
    }
)
"""Reasons that show that the agent crossed a border. A rate limit or a typing error is not one."""

_NOT_ALLOWED = frozenset(
    {
        ReasonCode.NO_MATCHING_RULE,
        ReasonCode.NO_POLICY_ASSIGNED,
        ReasonCode.RESOURCE_NOT_PERMITTED,
        ReasonCode.DESTINATION_FORBIDDEN,
        ReasonCode.RULE_DENY,
        ReasonCode.RULE_QUARANTINE,
    }
)


@dataclass(frozen=True)
class Request:
    """A request that is valid and has a plain target."""

    action: ResolvedAction
    params_hash: str
    reason: str = ""
    depth: int = 0
    precondition: Precondition | None = None


@dataclass(frozen=True)
class Evaluation:
    decision: Decision
    risk: RiskResult
    findings: tuple[Finding, ...]
    quote: costs.Quote | None
    mcp: McpTarget | None
    context: policy.Context
    policies: tuple[policy.LoadedPolicy, ...]

    def visible_files(self, *, approved: bool) -> VisibleFiles:
        """What a command can see. A rule for the exact same command counts as an approval."""
        exact = any(
            r.id == self.decision.permission_rule_id and r.params_hash is not None
            for r in self.context.permission_rules
        )
        return visible_files(self.context, self.policies, approved=approved or exact)

    @property
    def violation(self) -> bool:
        if self.decision.outcome not in (Outcome.DENY, Outcome.QUARANTINE):
            return False
        return any(r.code in VIOLATION_CODES for r in self.decision.reasons) or any(
            f.severity.rank >= Severity.MEDIUM.rank for f in self.findings
        )


def params_hash(action: ResolvedAction) -> str:
    return content_hash({"action": action.type, "params": action.params})


def permission_statement(row: PermissionRuleRow) -> dict[str, object]:
    """The part of a permission rule that the signature protects."""
    return {
        "id": row.id,
        "agent_id": row.agent_id,
        "action_type": row.action_type,
        "resource": row.resource,
        "params_hash": row.params_hash,
        "max_uses": row.max_uses,
        "expires_at": row.expires_at.timestamp(),
        "approval_id": row.approval_id,
        "created_by": row.created_by,
    }


class Evaluator:
    def __init__(self, approval_key: bytes, own_hosts: frozenset[str]) -> None:
        self._key = approval_key
        self._own_hosts = own_hosts

    def evaluate(
        self,
        session: Session,
        *,
        state: SystemState,
        agent: Agent,
        credential: AgentCredential,
        agent_session: AgentSession,
        request: Request,
        now: datetime,
        exclude: str | None = None,
        loaded: Sequence[policy.LoadedPolicy] | None = None,
    ) -> Evaluation:
        """Decide about one request. The caller holds the agent lock.

        ``exclude`` is the action itself when AEGIS checks it again after an approval. Its rate was
        counted at the first check, so the rate limits do not count it a second time.
        ``loaded`` replaces the policies of the agent, for a test run of a draft.
        """
        action = request.action
        loaded = policies.policies_for(session, agent) if loaded is None else loaded
        effective = policy.merge(loaded)
        mine = [Action.agent_id == agent.id]
        if exclude is not None:
            mine.append(Action.id != exclude)

        counts = session.execute(
            select(
                func.count().filter(Action.created_at > now - timedelta(minutes=1)),
                func.count(),
                func.count().filter(
                    Action.created_at > now - RECENT, Action.decision.in_(("DENY", "QUARANTINE"))
                ),
                func.count().filter(
                    Action.created_at > now - RECENT,
                    Action.params_hash == request.params_hash,
                ),
            ).where(*mine, Action.created_at > now - timedelta(hours=1))
        ).one()
        running = (
            session.scalar(select(func.count()).where(*mine, Action.status == "EXECUTING")) or 0
        )
        used_before = session.scalar(
            select(
                exists().where(
                    *mine, Action.action_type == action.type, Action.status == "SUCCEEDED"
                )
            )
        )
        host_before = action.host is None or session.scalar(
            select(
                exists().where(
                    *mine,
                    Action.action_type == action.type,
                    Action.host == action.host,
                    Action.status == "SUCCEEDED",
                )
            )
        )
        quote = (
            costs.quote(session, action.params) if action.type == ActionType.LLM_INVOKE else None
        )
        spending = costs.spending(session, agent, agent_session, quote, now)
        action, mcp = self._mcp(session, action)

        authorized = policy.action_matches(agent.authorized_actions, action.type)
        flags = frozenset(SessionFlag(f) for f in agent_session.flags)
        limits = effective.limits
        findings = detection.scan_request(
            action,
            BehaviorFacts(
                recent_denials=counts[2],
                identical_recent=counts[3],
                identical_limit=min(5, limits.max_identical_actions or 5),
                request_cost_usd=float(quote.usd) if quote else 0.0,
                average_cost_usd=float(spending.average_usd),
                cost_samples=spending.samples,
                spend_day_usd=float(spending.day_usd),
                spend_day_limit_usd=(
                    float(limits.max_spend_usd_per_day)
                    if limits.max_spend_usd_per_day is not None
                    else None
                ),
                action_authorized=authorized,
                own_hosts=self._own_hosts,
            ),
            request.reason,
        )
        shares = [
            agent_session.action_count / limits.max_actions_per_session
            if limits.max_actions_per_session
            else 0.0,
            float(spending.day_usd / limits.max_spend_usd_per_day)
            if limits.max_spend_usd_per_day
            else 0.0,
        ]
        used = 0 if exclude else agent_session.action_count
        config = stored_settings.risk_config(session)
        rules = self._permission_rules(session, agent, action, request.params_hash, now)

        context = policy.Context(
            agent=policy.AgentFacts(
                id=agent.id,
                role=agent.role,
                status=agent.status,
                authorized_actions=tuple(agent.authorized_actions),
                permitted_resources=tuple(agent.permitted_resources),
                credential_scopes=(
                    tuple(credential.scopes) if credential.scopes is not None else None
                ),
            ),
            session=policy.SessionFacts(
                status=agent_session.status,
                actions_used=used,
                age_minutes=(now - agent_session.started_at).total_seconds() / 60,
                depth=request.depth,
                flags=flags,
            ),
            usage=policy.UsageFacts(
                actions_last_minute=0 if exclude else counts[0],
                actions_last_hour=0 if exclude else counts[1],
                running=running,
                identical_recent=0 if exclude else counts[3],
                spend_session_usd=spending.session_usd,
                spend_day_usd=spending.day_usd,
                tokens_day=spending.day_tokens,
                request_cost_usd=quote.usd if quote else costs.ZERO,
                request_tokens=quote.tokens if quote else 0,
                exceeded_budgets=spending.exceeded,
                budgets_apply=spending.budgets_apply,
                price_unknown=quote is not None and quote.price is None,
            ),
            now=now,
            emergency_stop=state.stopped,
            params_hash=request.params_hash,
            permission_rules=rules,
        )

        def decide(found: tuple[Finding, ...]) -> tuple[Decision, RiskResult]:
            result = risk.assess(
                action,
                RiskInput(
                    sensitivity=policy.classify(action, loaded),
                    findings=found,
                    flags=flags,
                    wide_permissions="*" in agent.authorized_actions
                    or "**" in agent.permitted_resources,
                    first_use_of_action=not used_before,
                    first_use_of_host=not host_before,
                    recent_denials=counts[2],
                    replaces_existing=bool(request.precondition and request.precondition.exists),
                    estimated_cost_usd=float(quote.usd) if quote else 0.0,
                    used_share=min(1.0, max(shares)),
                ),
                config,
            )
            facts = replace(context, findings=found, risk_score=result.score)
            return policy.evaluate(action, facts, loaded), result

        decision, result = decide(tuple(findings))
        if (
            action.type == ActionType.HTTP_REQUEST
            and any(r.code in _NOT_ALLOWED for r in decision.reasons)
            and not any(f.detector is Detector.UNAUTHORIZED_DESTINATION for f in findings)
        ):
            findings.append(
                Finding(
                    Detector.UNAUTHORIZED_DESTINATION,
                    Severity.MEDIUM,
                    "The agent tried to reach a host that no policy allows.",
                    action.host or "",
                )
            )
            decision, result = decide(tuple(findings))
        return Evaluation(decision, result, tuple(findings), quote, mcp, context, tuple(loaded))

    @staticmethod
    def _mcp(session: Session, action: ResolvedAction) -> tuple[ResolvedAction, McpTarget | None]:
        """Only registered servers, approved tools and correct arguments can go on."""
        if action.type != ActionType.MCP_CALL:
            return action, None
        problem: str | None = None
        server = session.get(McpServer, str(action.params["server"]))
        tool = (
            next((t for t in server.tools if t["name"] == action.params["tool"]), None)
            if server
            else None
        )
        if server is None or server.status != "ACTIVE":
            problem = "This MCP server is not registered or not active."
        elif tool is None:
            problem = "The MCP server has no approved tool with this name."
        else:
            try:
                jsonschema.validate(action.params["arguments"], tool["input_schema"])
            except jsonschema.ValidationError as exc:
                place = "/".join(str(p) for p in exc.absolute_path) or "arguments"
                problem = f"The arguments do not fit the tool: {place} ({exc.validator})."
            except Exception:
                problem = "The arguments of this tool cannot be checked."
        if problem is not None:
            broken = Violation(ReasonCode.MCP_NOT_AVAILABLE, problem)
            return (
                ResolvedAction(
                    action.parsed,
                    action.params,
                    action.resources,
                    (*action.violations, broken),
                    host=action.host,
                    command=action.command,
                    facts=action.facts,
                ),
                None,
            )
        assert server is not None
        return action, McpTarget.model_validate(
            {
                "argv": server.argv,
                "image": server.image,
                "workspace_access": server.workspace_access,
                "tools_hash": server.tools_hash,
            }
        )

    def _permission_rules(
        self, session: Session, agent: Agent, action: ResolvedAction, digest: str, now: datetime
    ) -> tuple[policy.PermissionRule, ...]:
        rows = session.scalars(
            select(PermissionRuleRow).where(
                PermissionRuleRow.agent_id == agent.id,
                PermissionRuleRow.action_type == action.type,
                PermissionRuleRow.revoked_at.is_(None),
                PermissionRuleRow.expires_at > now,
                PermissionRuleRow.uses < PermissionRuleRow.max_uses,
            )
        )
        return tuple(
            policy.PermissionRule(r.id, r.action_type, r.resource, r.params_hash)
            for r in rows
            if verify(self._key, PURPOSE_PERMISSION_RULE, permission_statement(r), r.signature)
        )
