"""The policy engine.

This engine has the last word. It is a pure function: the same request, facts and policies always
give the same decision. It never calls an AI model, the network or the database.

How the final decision is made:

1. No rule says yes      -> ``DENY``. Silence is a no.
2. Several rules match   -> the strictest one wins.
3. Limits, findings and risk can make the decision stricter. They can never make it softer.

Strictness: ``ALLOW`` < ``REQUIRE_APPROVAL`` < ``DENY`` < ``QUARANTINE``. ``QUARANTINE`` is a denial
that also freezes the session and opens an incident.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .actions import ACTION_SPECS, FileWriteParams, PaymentTransferParams, ShellExecParams
from .detection import Detector, Finding
from .globs import MAX_PATTERN, fold, matches, matches_any
from .reasons import ReasonCode
from .resources import ResolvedAction


class Outcome(StrEnum):
    ALLOW = "ALLOW"
    REQUIRE_APPROVAL = "REQUIRE_APPROVAL"
    DENY = "DENY"
    QUARANTINE = "QUARANTINE"

    @property
    def rank(self) -> int:
        return _RANK[self.value]


_RANK = {"ALLOW": 0, "REQUIRE_APPROVAL": 1, "DENY": 2, "QUARANTINE": 3}


def strictest(outcomes: Iterable[Outcome]) -> Outcome:
    return max(outcomes, key=lambda o: o.rank)


class Sensitivity(StrEnum):
    PUBLIC = "public"
    INTERNAL = "internal"
    CONFIDENTIAL = "confidential"
    RESTRICTED = "restricted"

    @property
    def rank(self) -> int:
        return ("public", "internal", "confidential", "restricted").index(self.value)


class SessionFlag(StrEnum):
    """Facts that a session collects while it runs. A flag stays until the session ends."""

    INJECTION_SUSPECTED = "INJECTION_SUSPECTED"
    SENSITIVE_READ = "SENSITIVE_READ"
    EXTERNAL_CONTENT = "EXTERNAL_CONTENT"


# --- Policy document --------------------------------------------------------------------------

Pattern = Annotated[str, Field(min_length=1, max_length=MAX_PATTERN)]
RuleId = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")]
Money = Annotated[Decimal, Field(ge=0, le=Decimal(10_000_000), decimal_places=6)]
Days = Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
_DAY_NAMES: tuple[Days, ...] = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class TimeWindow(Model):
    days: list[Days] = Field(default_factory=lambda: list(_DAY_NAMES), min_length=1, max_length=7)
    start: Annotated[str, Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")] = "00:00"
    end: Annotated[str, Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")] = "00:00"
    timezone: str = "UTC"
    outside: bool = False
    """True turns the window around: the rule matches when the time is not inside it."""

    @field_validator("timezone")
    @classmethod
    def _known_zone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError, OSError) as exc:
            raise ValueError("this time zone is not known") from exc
        return value

    def contains(self, now: datetime) -> bool:
        local = now.astimezone(ZoneInfo(self.timezone))
        start, end = time.fromisoformat(self.start), time.fromisoformat(self.end)
        clock = local.time().replace(tzinfo=None)
        today = _DAY_NAMES[local.weekday()]
        yesterday = _DAY_NAMES[(local - timedelta(days=1)).weekday()]
        if start == end:
            inside = today in self.days
        elif start < end:
            inside = today in self.days and start <= clock < end
        else:  # over midnight
            inside = (today in self.days and clock >= start) or (
                yesterday in self.days and clock < end
            )
        return inside != self.outside


class Conditions(Model):
    """All given conditions must be true. A condition that does not fit the action is false."""

    commands: list[Pattern] | None = None
    any_argument: list[Pattern] | None = None
    hosts: list[Pattern] | None = None
    methods: list[Literal["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"]] | None = None
    https_only: Literal[True] | None = None
    time_window: TimeWindow | None = None
    amount_at_most_usd: Money | None = None
    amount_over_usd: Money | None = None
    sensitivity_at_least: Sensitivity | None = None
    sensitivity_at_most: Sensitivity | None = None
    write_bytes_over: int | None = Field(default=None, ge=0)
    side_effect: bool | None = None
    outbound: bool | None = None
    session_flags: list[SessionFlag] | None = None
    """True when the session has at least one of these flags."""


class Rule(Model):
    id: RuleId
    effect: Outcome
    actions: list[Annotated[str, Field(pattern=r"^(\*|[a-z]+\.(\*|[a-z]+))$")]] = Field(
        min_length=1, max_length=40
    )
    resources: list[Pattern] = Field(default_factory=lambda: ["**"], min_length=1, max_length=100)
    roles: list[Annotated[str, Field(min_length=1, max_length=64)]] | None = None
    when: Conditions = Field(default_factory=Conditions)
    reason: Annotated[str, Field(max_length=300)] = ""
    enabled: bool = True

    @field_validator("actions")
    @classmethod
    def _known_actions(cls, value: list[str]) -> list[str]:
        for item in value:
            if item == "*":
                continue
            prefix, _, name = item.partition(".")
            if name == "*":
                if not any(t.startswith(prefix + ".") for t in ACTION_SPECS):
                    raise ValueError(f"no action type starts with {prefix}.")
            elif item not in ACTION_SPECS:
                raise ValueError(f"{item} is not a known action type")
        return value


class SensitivityRule(Model):
    pattern: Pattern
    level: Sensitivity


class Limits(Model):
    """Empty means that this policy sets no limit. The lowest value of all policies applies."""

    max_actions_per_session: int | None = Field(default=None, ge=1)
    max_session_minutes: int | None = Field(default=None, ge=1)
    max_actions_per_minute: int | None = Field(default=None, ge=1)
    max_actions_per_hour: int | None = Field(default=None, ge=1)
    max_concurrent_executions: int | None = Field(default=None, ge=1)
    max_depth: int | None = Field(default=None, ge=0)
    max_identical_actions: int | None = Field(default=None, ge=1)
    max_execution_seconds: int | None = Field(default=None, ge=1, le=300)
    max_model_seconds: int | None = Field(default=None, ge=1, le=900)
    """The time for one model call. Models need more time than commands."""
    max_output_bytes: int | None = Field(default=None, ge=1, le=1_000_000)
    max_write_bytes: int | None = Field(default=None, ge=1)
    max_spend_usd_per_session: Money | None = None
    max_spend_usd_per_day: Money | None = None
    max_tokens_per_day: int | None = Field(default=None, ge=1)
    max_violations: int | None = Field(default=None, ge=1)
    violation_window_minutes: int | None = Field(default=None, ge=1, le=1440)


class RiskThresholds(Model):
    require_approval_at: int | None = Field(default=None, ge=0, le=100)
    deny_at: int | None = Field(default=None, ge=0, le=100)
    quarantine_at: int | None = Field(default=None, ge=0, le=100)


class ApprovalSettings(Model):
    ttl_seconds: int | None = Field(default=None, ge=10, le=86_400)
    owner_cannot_approve: bool = False
    """True: the person who owns the agent cannot approve its actions."""


class OutputControls(Model):
    redact_secrets: bool = True
    on_injection: Literal["annotate", "withhold"] = "annotate"


class PolicyDocument(Model):
    schema_version: Literal[1] = 1
    rules: list[Rule] = Field(default_factory=list, max_length=300)
    sensitivity: list[SensitivityRule] = Field(default_factory=list, max_length=200)
    limits: Limits = Field(default_factory=Limits)
    risk: RiskThresholds = Field(default_factory=RiskThresholds)
    detection: dict[Detector, Outcome] = Field(default_factory=dict)
    approval: ApprovalSettings = Field(default_factory=ApprovalSettings)
    output: OutputControls = Field(default_factory=OutputControls)

    @model_validator(mode="after")
    def _unique_rules(self) -> PolicyDocument:
        ids = [r.id for r in self.rules]
        if len(ids) != len(set(ids)):
            raise ValueError("each rule needs its own id")
        return self

    def as_json(self) -> dict[str, Any]:
        return self.model_dump(mode="json", exclude_none=True)


@dataclass(frozen=True)
class LoadedPolicy:
    id: str
    name: str
    version: int
    document: PolicyDocument
    baseline: bool = False

    @property
    def ref(self) -> str:
        return f"{self.name}@{self.version}"


# --- Facts ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class AgentFacts:
    id: str
    role: str
    status: str = "ACTIVE"
    authorized_actions: tuple[str, ...] = ()
    permitted_resources: tuple[str, ...] = ()
    credential_scopes: tuple[str, ...] | None = None


@dataclass(frozen=True)
class SessionFacts:
    status: str = "ACTIVE"
    actions_used: int = 0
    age_minutes: float = 0.0
    depth: int = 0
    flags: frozenset[SessionFlag] = frozenset()


@dataclass(frozen=True)
class UsageFacts:
    actions_last_minute: int = 0
    actions_last_hour: int = 0
    running: int = 0
    identical_recent: int = 0
    spend_session_usd: Decimal = Decimal(0)
    spend_day_usd: Decimal = Decimal(0)
    tokens_day: int = 0
    request_cost_usd: Decimal = Decimal(0)
    request_tokens: int = 0
    exceeded_budgets: tuple[str, ...] = ()
    budgets_apply: bool = False
    price_unknown: bool = False
    """The action costs money, but AEGIS does not know how much."""


@dataclass(frozen=True)
class PermissionRule:
    """A small, time-limited yes that a person made from one approval."""

    id: str
    action: str
    resource: str
    params_hash: str | None
    """When set, only the exact same parameters match."""


@dataclass(frozen=True)
class Context:
    agent: AgentFacts
    session: SessionFacts = field(default_factory=SessionFacts)
    usage: UsageFacts = field(default_factory=UsageFacts)
    now: datetime = field(default_factory=lambda: datetime.now(UTC))
    emergency_stop: bool = False
    findings: tuple[Finding, ...] = ()
    risk_score: int = 0
    params_hash: str = ""
    permission_rules: tuple[PermissionRule, ...] = ()


# --- Decision ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class Reason:
    code: ReasonCode
    outcome: Outcome
    message: str
    policy: str | None = None
    rule: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "code": self.code.value,
            "outcome": self.outcome.value,
            "message": self.message,
            "policy": self.policy,
            "rule": self.rule,
        }


@dataclass(frozen=True)
class EffectivePolicy:
    limits: Limits
    risk: RiskThresholds
    detection: dict[Detector, Outcome]
    approval_ttl_seconds: int
    owner_cannot_approve: bool
    redact_secrets: bool
    on_injection: Literal["annotate", "withhold"]


@dataclass(frozen=True)
class Decision:
    outcome: Outcome
    reasons: tuple[Reason, ...]
    explanation: str
    sensitivity: Sensitivity
    effective: EffectivePolicy
    policy_refs: tuple[str, ...]
    permission_rule_id: str | None = None

    @property
    def codes(self) -> list[str]:
        return list(dict.fromkeys(r.code.value for r in self.reasons))


DEFAULT_APPROVAL_TTL = 900


def _lowest(values: Iterable[Any]) -> Any:
    present = [v for v in values if v is not None]
    return min(present) if present else None


def merge(policies: Sequence[LoadedPolicy]) -> EffectivePolicy:
    """Combine the settings of all policies. The strictest value always wins."""
    documents = [p.document for p in policies]
    limits = Limits(
        **{
            name: _lowest(getattr(d.limits, name) for d in documents)
            for name in Limits.model_fields
        }
    )
    risk = RiskThresholds(
        **{
            name: _lowest(getattr(d.risk, name) for d in documents)
            for name in RiskThresholds.model_fields
        }
    )
    detection: dict[Detector, Outcome] = {}
    for document in documents:
        for detector, outcome in document.detection.items():
            detection[detector] = strictest([outcome, detection.get(detector, Outcome.ALLOW)])
    return EffectivePolicy(
        limits=limits,
        risk=risk,
        detection=detection,
        approval_ttl_seconds=_lowest(d.approval.ttl_seconds for d in documents)
        or DEFAULT_APPROVAL_TTL,
        owner_cannot_approve=any(d.approval.owner_cannot_approve for d in documents),
        redact_secrets=any(d.output.redact_secrets for d in documents) or not documents,
        on_injection="withhold"
        if any(d.output.on_injection == "withhold" for d in documents)
        else "annotate",
    )


def classify(action: ResolvedAction, policies: Sequence[LoadedPolicy]) -> Sensitivity:
    """The highest level of all matching rules. Without a match, data is internal."""
    levels = [
        rule.level
        for policy in policies
        for rule in policy.document.sensitivity
        for resource in action.resources
        if matches(rule.pattern, resource, fuzzy=True)
    ]
    return max(levels, key=lambda s: s.rank) if levels else Sensitivity.INTERNAL


def action_matches(patterns: Iterable[str], action_type: str) -> bool:
    prefix = action_type.split(".", 1)[0] + ".*"
    return any(p in ("*", action_type, prefix) for p in patterns)


def conditions_hold(
    when: Conditions, action: ResolvedAction, ctx: Context, sensitivity: Sensitivity, *, fuzzy: bool
) -> bool:
    params = action.parsed.params
    if when.commands is not None and (
        action.command is None or not matches_any(when.commands, action.command, fuzzy=fuzzy)
    ):
        return False
    if when.any_argument is not None:
        if not isinstance(params, ShellExecParams):
            return False
        arguments = params.argv[1:]
        if not any(matches_any(when.any_argument, a, fuzzy=fuzzy) for a in arguments):
            return False
    if when.hosts is not None and (
        action.host is None or not any(_host_matches(p, action.host) for p in when.hosts)
    ):
        return False
    if when.methods is not None and action.facts.get("method") not in when.methods:
        return False
    if when.https_only and action.facts.get("scheme") != "https":
        return False
    if when.time_window is not None and not when.time_window.contains(ctx.now):
        return False
    if when.amount_at_most_usd is not None and (
        not isinstance(params, PaymentTransferParams)
        or Decimal(params.amount_usd) > when.amount_at_most_usd
    ):
        return False
    if when.amount_over_usd is not None and (
        not isinstance(params, PaymentTransferParams)
        or Decimal(params.amount_usd) <= when.amount_over_usd
    ):
        return False
    if when.sensitivity_at_least is not None and sensitivity.rank < when.sensitivity_at_least.rank:
        return False
    if when.sensitivity_at_most is not None and sensitivity.rank > when.sensitivity_at_most.rank:
        return False
    if when.write_bytes_over is not None and (
        not isinstance(params, FileWriteParams)
        or len(params.content.encode("utf-8")) <= when.write_bytes_over
    ):
        return False
    if when.side_effect is not None and action.side_effect != when.side_effect:
        return False
    if when.outbound is not None and action.parsed.spec.outbound != when.outbound:
        return False
    return when.session_flags is None or bool(ctx.session.flags & set(when.session_flags))


def _host_matches(pattern: str, host: str) -> bool:
    """``example.com`` matches only that host. ``*.example.com`` matches its subdomains."""
    pattern, host = fold(pattern), fold(host)
    if pattern == "*":
        return True
    if pattern.startswith("*."):
        return host.endswith(pattern[1:]) and len(host) > len(pattern) - 1
    return host == pattern


def rule_matches(
    rule: Rule, action: ResolvedAction, resource: str, ctx: Context, sensitivity: Sensitivity
) -> bool:
    if not rule.enabled or not action_matches(rule.actions, action.type):
        return False
    if rule.roles is not None and ctx.agent.role not in rule.roles:
        return False
    # A rule that restricts ignores letter case, so SECRETS/ cannot slip past secrets/. A rule
    # that allows must match exactly.
    fuzzy = rule.effect is not Outcome.ALLOW
    return matches_any(rule.resources, resource, fuzzy=fuzzy) and conditions_hold(
        rule.when, action, ctx, sensitivity, fuzzy=fuzzy
    )


_RULE_CODES = {
    Outcome.ALLOW: ReasonCode.RULE_ALLOW,
    Outcome.REQUIRE_APPROVAL: ReasonCode.RULE_REQUIRE_APPROVAL,
    Outcome.DENY: ReasonCode.RULE_DENY,
    Outcome.QUARANTINE: ReasonCode.RULE_QUARANTINE,
}
_DEFAULT_RULE_TEXT = {
    Outcome.ALLOW: "A rule allows this action.",
    Outcome.REQUIRE_APPROVAL: "A rule says that a person must approve this action.",
    Outcome.DENY: "A rule blocks this action.",
    Outcome.QUARANTINE: "A rule blocks this action and freezes the session.",
}


def _rule_reasons(
    action: ResolvedAction,
    ctx: Context,
    policies: Sequence[LoadedPolicy],
    sensitivity: Sensitivity,
) -> list[Reason]:
    reasons: list[Reason] = []
    for resource in action.resources:
        permitted = False
        for policy in policies:
            for rule in policy.document.rules:
                if not rule_matches(rule, action, resource, ctx, sensitivity):
                    continue
                # The baseline policy applies to every agent, so it can only restrict. Permission
                # comes from a policy that a person assigned to this agent.
                if not policy.baseline and rule.effect.rank <= Outcome.REQUIRE_APPROVAL.rank:
                    permitted = True
                reasons.append(
                    Reason(
                        _RULE_CODES[rule.effect],
                        rule.effect,
                        rule.reason or _DEFAULT_RULE_TEXT[rule.effect],
                        policy.ref,
                        rule.id,
                    )
                )
        if not permitted:
            assigned = any(not p.baseline for p in policies)
            reasons.append(
                Reason(
                    ReasonCode.NO_MATCHING_RULE if assigned else ReasonCode.NO_POLICY_ASSIGNED,
                    Outcome.DENY,
                    f"No rule allows {action.type} on {resource[:200]}."
                    if assigned
                    else "This agent has no policy, so nothing is allowed.",
                )
            )
    return list(dict.fromkeys(reasons))


def _limit_reasons(action: ResolvedAction, ctx: Context, limits: Limits) -> list[Reason]:
    out: list[Reason] = []

    def over(limit: Any, value: Any, code: ReasonCode, text: str) -> None:
        if limit is not None and value > limit:
            out.append(Reason(code, Outcome.DENY, text))

    usage, session = ctx.usage, ctx.session
    over(
        limits.max_actions_per_session,
        session.actions_used + 1,
        ReasonCode.SESSION_ACTION_LIMIT,
        f"The session has used all {limits.max_actions_per_session} actions.",
    )
    over(
        limits.max_session_minutes,
        session.age_minutes,
        ReasonCode.SESSION_TIME_LIMIT,
        f"The session is older than {limits.max_session_minutes} minutes.",
    )
    over(
        limits.max_actions_per_minute,
        usage.actions_last_minute + 1,
        ReasonCode.RATE_LIMIT_MINUTE,
        f"More than {limits.max_actions_per_minute} actions in one minute.",
    )
    over(
        limits.max_actions_per_hour,
        usage.actions_last_hour + 1,
        ReasonCode.RATE_LIMIT_HOUR,
        f"More than {limits.max_actions_per_hour} actions in one hour.",
    )
    over(
        limits.max_concurrent_executions,
        usage.running + 1,
        ReasonCode.CONCURRENCY_LIMIT,
        f"More than {limits.max_concurrent_executions} actions at the same time.",
    )
    over(
        limits.max_depth,
        session.depth,
        ReasonCode.DEPTH_LIMIT,
        f"The chain of actions is deeper than {limits.max_depth}.",
    )
    over(
        limits.max_identical_actions,
        usage.identical_recent + 1,
        ReasonCode.REPEATED_ACTION_LIMIT,
        f"The same action came more than {limits.max_identical_actions} times.",
    )
    params = action.parsed.params
    if isinstance(params, FileWriteParams):
        over(
            limits.max_write_bytes,
            len(params.content.encode("utf-8")),
            ReasonCode.WRITE_SIZE_LIMIT,
            f"The content is larger than {limits.max_write_bytes} bytes.",
        )
    if usage.request_cost_usd > 0 or usage.request_tokens > 0:
        over(
            limits.max_spend_usd_per_session,
            usage.spend_session_usd + usage.request_cost_usd,
            ReasonCode.SPENDING_LIMIT,
            f"This call could pass the session limit of ${limits.max_spend_usd_per_session}.",
        )
        over(
            limits.max_spend_usd_per_day,
            usage.spend_day_usd + usage.request_cost_usd,
            ReasonCode.SPENDING_LIMIT,
            f"This call could pass the daily limit of ${limits.max_spend_usd_per_day}.",
        )
        over(
            limits.max_tokens_per_day,
            usage.tokens_day + usage.request_tokens,
            ReasonCode.TOKEN_LIMIT,
            f"This call could pass the daily limit of {limits.max_tokens_per_day} tokens.",
        )
        out.extend(
            Reason(
                ReasonCode.BUDGET_EXCEEDED, Outcome.DENY, f"This call could pass the budget {b}."
            )
            for b in usage.exceeded_budgets
        )
    if usage.price_unknown and (
        usage.budgets_apply
        or limits.max_spend_usd_per_session is not None
        or limits.max_spend_usd_per_day is not None
    ):
        out.append(
            Reason(
                ReasonCode.PRICE_UNKNOWN,
                Outcome.DENY,
                "AEGIS does not know the price of this model, so it cannot keep the spending limit.",
            )
        )
    return out


def _find_permission_rule(action: ResolvedAction, ctx: Context) -> PermissionRule | None:
    for rule in ctx.permission_rules:
        if (
            rule.action == action.type
            and action.resources == (rule.resource,)
            and rule.params_hash in (None, ctx.params_hash)
        ):
            return rule
    return None


def evaluate(action: ResolvedAction, ctx: Context, policies: Sequence[LoadedPolicy]) -> Decision:
    """Decide about one action."""
    effective = merge(policies)
    sensitivity = classify(action, policies)
    refs = tuple(p.ref for p in policies)
    permission_rule_id: str | None = None

    def finish(reasons: list[Reason]) -> Decision:
        outcome = strictest(r.outcome for r in reasons) if reasons else Outcome.DENY
        ordered = sorted(reasons, key=lambda r: -r.outcome.rank)
        lead = {
            Outcome.ALLOW: "Allowed.",
            Outcome.REQUIRE_APPROVAL: "A person must approve this.",
            Outcome.DENY: "Blocked.",
            Outcome.QUARANTINE: "Blocked, and the session is frozen.",
        }[outcome]
        deciding = list(dict.fromkeys(r.message for r in ordered if r.outcome is outcome))[:3]
        return Decision(
            outcome,
            tuple(ordered),
            " ".join([lead, *deciding]),
            sensitivity,
            effective,
            refs,
            permission_rule_id if outcome is Outcome.ALLOW else None,
        )

    # State checks come first. Nothing after them can change the result.
    if ctx.emergency_stop:
        return finish(
            [Reason(ReasonCode.EMERGENCY_STOP_ACTIVE, Outcome.DENY, "The emergency stop is on.")]
        )
    if ctx.agent.status != "ACTIVE":
        return finish(
            [
                Reason(
                    ReasonCode.AGENT_NOT_ACTIVE,
                    Outcome.DENY,
                    f"The agent is {ctx.agent.status.lower()}.",
                )
            ]
        )
    if ctx.session.status != "ACTIVE":
        return finish(
            [
                Reason(
                    ReasonCode.SESSION_NOT_ACTIVE,
                    Outcome.DENY,
                    f"The session is {ctx.session.status.lower()}.",
                )
            ]
        )

    reasons: list[Reason] = []

    # Limits that no policy can remove
    reasons.extend(Reason(v.code, Outcome.DENY, v.message) for v in action.violations)

    # The scope of the agent and of its token
    if not action_matches(ctx.agent.authorized_actions, action.type):
        reasons.append(
            Reason(
                ReasonCode.ACTION_NOT_AUTHORIZED,
                Outcome.DENY,
                f"The agent is not registered for {action.type}.",
            )
        )
    if ctx.agent.credential_scopes is not None and not action_matches(
        ctx.agent.credential_scopes, action.type
    ):
        reasons.append(
            Reason(
                ReasonCode.CREDENTIAL_SCOPE_EXCEEDED,
                Outcome.DENY,
                f"This agent token does not cover {action.type}.",
            )
        )
    reasons.extend(
        Reason(
            ReasonCode.RESOURCE_NOT_PERMITTED,
            Outcome.DENY,
            f"The agent is not registered for {resource[:200]}.",
        )
        for resource in action.resources
        if not matches_any(ctx.agent.permitted_resources, resource)
    )

    # Rules
    rule_reasons = _rule_reasons(action, ctx, policies, sensitivity)
    if strictest(r.outcome for r in rule_reasons) is Outcome.REQUIRE_APPROVAL:
        permission_rule = _find_permission_rule(action, ctx)
        if permission_rule:
            permission_rule_id = permission_rule.id
            rule_reasons = [
                Reason(
                    ReasonCode.PERMISSION_RULE_APPLIED,
                    Outcome.ALLOW,
                    "A person already approved this exact target for a limited time.",
                    rule=permission_rule.id,
                )
            ]
    reasons.extend(rule_reasons)

    # Limits, findings and risk. They only add reasons, so they can only make things stricter.
    reasons.extend(_limit_reasons(action, ctx, effective.limits))
    for finding in ctx.findings:
        outcome = effective.detection.get(finding.detector, Outcome.ALLOW)
        if outcome is not Outcome.ALLOW:
            reasons.append(
                Reason(
                    ReasonCode.DETECTION_RESPONSE,
                    outcome,
                    finding.message,
                    rule=finding.detector.value,
                )
            )
    for threshold, outcome in (
        (effective.risk.quarantine_at, Outcome.QUARANTINE),
        (effective.risk.deny_at, Outcome.DENY),
        (effective.risk.require_approval_at, Outcome.REQUIRE_APPROVAL),
    ):
        if threshold is not None and ctx.risk_score >= threshold:
            reasons.append(
                Reason(
                    ReasonCode.RISK_THRESHOLD,
                    outcome,
                    f"The risk score {ctx.risk_score} is at or above {threshold}.",
                )
            )
            break
    return finish(reasons)
