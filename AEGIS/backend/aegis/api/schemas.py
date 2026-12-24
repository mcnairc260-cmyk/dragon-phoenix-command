"""The shape of all requests and answers of the control API.

Answers list their fields one by one. A new database column can never leak by accident.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, PlainSerializer, StringConstraints

from aegis.core.policy import PolicyDocument

Usd = Annotated[Decimal, PlainSerializer(float, return_type=float)]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Note = Annotated[str, StringConstraints(strip_whitespace=True, max_length=1000)]
Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=500)]
Password = Annotated[str, StringConstraints(min_length=1, max_length=200)]
Slug = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")]
Role = Literal["admin", "operator", "auditor"]
DecisionName = Literal["ALLOW", "REQUIRE_APPROVAL", "DENY", "QUARANTINE"]
RiskLevelName = Literal["LOW", "MODERATE", "ELEVATED", "HIGH", "CRITICAL"]


class In(BaseModel):
    """A request. Unknown fields are an error, so a typing mistake is never ignored."""

    model_config = ConfigDict(extra="forbid")


class Out(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class Done(Out):
    ok: bool = True


# --- Sign-in and users


class LoginIn(In):
    username: str = Field(max_length=64)
    password: Password


class PasswordIn(In):
    current_password: Password
    new_password: Password


class UserOut(Out):
    id: str
    username: str
    display_name: str
    role: Role
    status: str
    created_at: datetime
    last_login_at: datetime | None


class MeOut(Out):
    user: UserOut
    csrf_token: str


class UserIn(In):
    username: str = Field(max_length=32)
    display_name: str = Field(default="", max_length=100)
    password: Password
    role: Role


class UserPatch(In):
    display_name: Name | None = None
    role: Role | None = None
    status: Literal["ACTIVE", "DISABLED"] | None = None
    password: Password | None = None


# --- Agents


class AgentIn(In):
    name: Name
    description: str = Field(default="", max_length=1000)
    provider: Name
    model: Name
    role: Name
    project: Slug = "default"
    mode: Literal["ENFORCED", "OBSERVED"] = "ENFORCED"
    authorized_actions: list[str] = Field(default_factory=list, max_length=40)
    permitted_resources: list[str] = Field(default_factory=list, max_length=200)
    limits: dict[str, Any] = Field(default_factory=dict)
    policy_ids: list[str] = Field(default_factory=list, max_length=20)
    owner_id: str | None = None
    is_demo: bool = False


class AgentPatch(In):
    name: Name | None = None
    description: str | None = Field(default=None, max_length=1000)
    provider: Name | None = None
    model: Name | None = None
    role: Name | None = None
    project: Slug | None = None
    authorized_actions: list[str] | None = Field(default=None, max_length=40)
    permitted_resources: list[str] | None = Field(default=None, max_length=200)
    limits: dict[str, Any] | None = None
    owner_id: str | None = None


class AgentStatusIn(In):
    status: Literal["ACTIVE", "SUSPENDED", "DISABLED", "REVOKED"]
    reason: Reason


class PolicyRef(Out):
    id: str
    name: str
    version: int


class TokenOut(Out):
    id: str
    name: str
    key_id: str
    scopes: list[str] | None
    created_at: datetime
    expires_at: datetime | None
    last_used_at: datetime | None
    revoked_at: datetime | None
    revoked_reason: str | None


class TokenIn(In):
    name: Name
    scopes: list[str] | None = Field(default=None, max_length=40)
    days: int | None = Field(default=30, ge=1, le=365)


class NewTokenOut(Out):
    token: str
    info: TokenOut


class AgentOut(Out):
    id: str
    name: str
    description: str
    provider: str
    model: str
    owner_id: str
    owner: str
    role: str
    project: str
    mode: str
    status: str
    status_reason: str
    status_changed_at: datetime
    authorized_actions: list[str]
    permitted_resources: list[str]
    limits: dict[str, Any]
    policies: list[PolicyRef]
    is_demo: bool
    created_at: datetime
    last_active_at: datetime | None
    open_sessions: int
    actions_day: int
    blocked_day: int
    spend_day_usd: Usd


class AgentDetailOut(AgentOut):
    tokens: list[TokenOut]


class PolicyIdsIn(In):
    policy_ids: list[str] = Field(max_length=20)


class StoppedOut(Out):
    """The database part worked. ``executor_problem`` tells if running actions could not be ended."""

    ok: bool = True
    executor_problem: str | None = None


class SessionOut(Out):
    id: str
    agent_id: str
    agent: str
    label: str
    status: str
    end_reason: str | None
    flags: list[str]
    action_count: int
    started_at: datetime
    last_activity_at: datetime
    ended_at: datetime | None


class ReasonIn(In):
    reason: Reason


class FileEntryOut(Out):
    name: str
    kind: Literal["folder", "file", "link", "other"]
    size: int


class FolderOut(Out):
    path: str
    entries: list[FileEntryOut]
    more: bool


class FileOut(Out):
    path: str
    content: str
    size: int
    binary: bool
    truncated: bool


class FileIn(In):
    path: str = Field(min_length=1, max_length=500)
    content: str = Field(max_length=1_000_000)


# --- Policies


class PolicyOut(Out):
    id: str
    name: str
    description: str
    is_baseline: bool
    status: str
    current_version: int
    created_at: datetime
    agents: int


class PolicyDetailOut(PolicyOut):
    document: dict[str, Any]
    warnings: list[str]


class PolicyVersionOut(Out):
    version: int
    comment: str
    content_hash: str
    created_at: datetime
    created_by: str | None
    document: dict[str, Any]


class PolicyIn(In):
    name: Slug
    description: str = Field(default="", max_length=500)
    document: dict[str, Any]
    comment: Note = ""


class PolicyVersionIn(In):
    document: dict[str, Any]
    comment: Reason
    based_on: int


class PolicyCheckIn(In):
    document: dict[str, Any]


class PolicyCheckOut(Out):
    ok: bool
    problems: list[dict[str, str]]
    warnings: list[str]


class TemplateOut(Out):
    name: str
    description: str
    document: PolicyDocument


class SimulateIn(In):
    agent_id: str
    action: str = Field(max_length=64)
    params: dict[str, Any]
    policy_id: str | None = None
    document: dict[str, Any] | None = None


class SimulateOut(Out):
    decision: DecisionName
    explanation: str
    reasons: list[dict[str, Any]]
    risk_score: int
    risk_level: RiskLevelName
    risk: list[dict[str, Any]]
    findings: list[dict[str, Any]]
    sensitivity: str
    resources: list[str]
    policies: list[str]


# --- Actions and approvals


class ActionOut(Out):
    id: str
    agent_id: str
    agent: str
    session_id: str | None
    correlation_id: str
    action_type: str
    resource: str
    status: str
    decision: DecisionName
    reason_codes: list[str]
    explanation: str
    risk_score: int
    risk_level: RiskLevelName
    created_at: datetime
    finished_at: datetime | None
    duration_ms: int | None
    error_code: str | None
    is_demo: bool


class ActionDetailOut(ActionOut):
    parent_action_id: str | None
    depth: int
    resources: list[str]
    params_logged: dict[str, Any]
    params_hash: str
    action_hash: str
    precondition: dict[str, Any] | None
    reason: str
    reasons: list[dict[str, Any]]
    sensitivity: str
    risk: list[dict[str, Any]]
    findings: list[dict[str, Any]]
    policy_refs: list[str]
    permission_rule_id: str | None
    violation: bool
    started_at: datetime | None
    exit_code: int | None
    error_message: str | None
    output_preview: str | None
    output_bytes: int | None
    output_sha256: str | None
    result: dict[str, Any] | None
    approval_id: str | None


class ActionPage(Out):
    items: list[ActionOut]
    next: str | None


class ApprovalOut(Out):
    id: str
    action_id: str
    agent_id: str
    agent: str
    status: str
    action_type: str
    label: str
    resource: str
    risk_score: int
    risk_level: RiskLevelName
    created_at: datetime
    expires_at: datetime
    decided_by: str | None
    decided_at: datetime | None
    note: str
    is_demo: bool


class ConsequencesOut(Out):
    label: str
    side_effect: bool
    destructive: bool
    outbound: bool
    reversible: bool
    consequence: str


class ApprovalDetailOut(ApprovalOut):
    action: ActionDetailOut
    params: Any
    params_masked: list[str]
    """Kinds of secrets that AEGIS replaced in ``params``."""
    params_complete: bool
    """False after the decision: AEGIS deletes the exact parameters then."""
    effects: ConsequencesOut
    can_make_rule: bool
    you_own_agent: bool


class RuleIn(In):
    hours: int = Field(ge=1, le=720)
    max_uses: int = Field(ge=1, le=100)
    exact_params: bool = True


class ApproveIn(In):
    action_hash: str = Field(min_length=64, max_length=64)
    note: Note = ""
    rule: RuleIn | None = None


class RefuseIn(In):
    action_hash: str = Field(min_length=64, max_length=64)
    note: Note = ""


class PermissionRuleOut(Out):
    id: str
    agent_id: str
    agent: str
    action_type: str
    resource: str
    exact_params: bool
    max_uses: int
    uses: int
    expires_at: datetime
    created_by: str
    created_at: datetime
    revoked_at: datetime | None
    active: bool


# --- Incidents


class IncidentOut(Out):
    id: str
    kind: str
    severity: str
    title: str
    summary: str
    status: str
    agent_id: str | None
    agent: str | None
    session_id: str | None
    action_id: str | None
    count: int
    first_seen_at: datetime
    last_seen_at: datetime
    note: str
    handled_by: str | None
    handled_at: datetime | None
    is_demo: bool


class IncidentPatch(In):
    status: Literal["OPEN", "INVESTIGATING", "RESOLVED", "FALSE_ALARM"]
    note: Note = ""


# --- Audit


class AuditEventOut(Out):
    seq: int
    id: str
    occurred_at: datetime
    event_type: str
    actor_type: str
    actor: str
    agent_id: str | None
    correlation_id: str | None
    action_type: str | None
    resource: str | None
    decision: DecisionName | None
    risk_level: RiskLevelName | None
    status: str | None
    is_demo: bool
    prev_hash: str
    hash: str
    payload: dict[str, Any]


class AuditPage(Out):
    items: list[AuditEventOut]
    next: int | None


class ChainOut(Out):
    ok: bool
    checked: int
    last_seq: int
    last_hash: str
    anchors_checked: int
    problems: list[dict[str, Any]]


# --- Overview and costs


class HourOut(Out):
    hour: datetime
    allowed: int
    approval: int
    blocked: int


class HealthPart(Out):
    name: str
    ok: bool
    message: str


class HealthOut(Out):
    ok: bool
    version: str
    parts: list[HealthPart]


class OverviewOut(Out):
    agents_total: int
    agents_active: int
    agents_held: int
    sessions_open: int
    sessions_frozen: int
    approvals_pending: int
    actions_allowed: int
    actions_blocked: int
    actions_asked: int
    actions_running: int
    actions_failed: int
    alerts_open: int
    incidents_critical: int
    tokens_day: int
    execution_seconds_day: float
    output_bytes_day: int
    spend_day_usd: Usd
    spend_month_usd: Usd
    hours: list[HourOut]
    recent: list[ActionOut]
    health: HealthOut
    stopped: bool


class DayCost(Out):
    day: str
    usd: Usd
    input_tokens: int
    output_tokens: int
    calls: int


class CostGroup(Out):
    key: str
    label: str
    usd: Usd
    input_tokens: int
    output_tokens: int
    calls: int


class UsageRow(Out):
    action_type: str
    calls: int
    blocked: int
    failed: int
    repeated: int
    seconds: float


class CostSummaryOut(Out):
    """All amounts are estimates, except ``confirmed_usd``."""

    days: int
    estimated_usd: Usd
    reserved_usd: Usd
    confirmed_usd: Usd
    unknown_price_calls: int
    input_tokens: int
    output_tokens: int
    calls: int
    by_day: list[DayCost]
    by_agent: list[CostGroup]
    by_model: list[CostGroup]
    by_project: list[CostGroup]
    usage: list[UsageRow]


class BudgetIn(In):
    name: Name
    scope: Literal["ALL", "PROJECT", "AGENT", "SESSION"]
    target: str | None = Field(default=None, max_length=100)
    period: Literal["DAY", "WEEK", "MONTH", "TOTAL"]
    limit_usd: Decimal = Field(ge=0, le=1_000_000, decimal_places=6)
    enabled: bool = True


class BudgetOut(Out):
    id: str
    name: str
    scope: str
    target: str | None
    target_label: str
    period: str
    limit_usd: Usd
    spent_usd: Usd | None
    """None for a session budget: each session has its own amount."""
    enabled: bool


class BillIn(In):
    provider: Name
    period_start: datetime
    period_end: datetime
    usd: Decimal = Field(ge=0, le=10_000_000, decimal_places=6)
    note: Note = ""


class BillOut(Out):
    id: str
    provider: str
    period_start: datetime
    period_end: datetime
    usd: Usd
    note: str
    created_at: datetime


# --- Integrations, executor, settings, emergency


class IntegrationOut(Out):
    id: str
    name: str
    level: Literal["ENFORCED", "PARTLY_ENFORCED", "OBSERVED", "PLANNED"]
    state: str
    what: str
    limits: str


class McpServerIn(In):
    description: str = Field(default="", max_length=500)
    argv: list[Annotated[str, StringConstraints(min_length=1, max_length=500)]] = Field(
        min_length=1, max_length=32
    )
    image: str | None = Field(default=None, max_length=300, pattern=r"^[a-zA-Z0-9][\w./:@-]*$")
    workspace_access: Literal["none", "read", "write"] = "none"


class McpServerSaveIn(McpServerIn):
    approved_hash: str = Field(min_length=64, max_length=64)


class McpLookOut(Out):
    tools: list[dict[str, Any]]
    tools_hash: str


class McpServerOut(Out):
    id: str
    description: str
    argv: list[str]
    image: str | None
    workspace_access: str
    status: str
    tools: list[dict[str, Any]]
    tools_hash: str
    created_at: datetime
    checked_at: datetime | None


class ExecutorOut(Out):
    reachable: bool
    halted: bool | None = None
    epoch: int | None = None
    started_at: datetime | None = None
    sandbox_ok: bool | None = None
    sandbox_problem: str | None = None
    sandbox_image: str | None = None
    limits: dict[str, Any] = Field(default_factory=dict)
    providers: list[str] = Field(default_factory=list)
    private_hosts: list[str] = Field(default_factory=list)
    running: list[dict[str, Any]] = Field(default_factory=list)
    containers: int = 0


class SettingOut(Out):
    value: dict[str, Any]
    version: int
    defaults: dict[str, Any]


class SettingIn(In):
    value: dict[str, Any]


class EmergencyOut(Out):
    stopped: bool
    epoch: int
    reason: str
    changed_by: str | None
    changed_at: datetime
    executor_reachable: bool
    executor_halted: bool | None
    actions_running: int
    approvals_pending: int


class StopReportOut(Out):
    complete: bool
    database_ok: bool
    executor_ok: bool
    executor_problem: str | None
    actions_cancelled: int
    containers_stopped: int
    containers_left: int
    approvals_cancelled: int
    actions_running: int
    epoch: int | None


class ReleaseIn(In):
    reason: Reason
    password: Password


class ReleaseOut(Out):
    executor_ok: bool
    executor_problem: str | None
    epoch: int


# --- Agent API


class SessionStartIn(In):
    label: str = Field(default="", max_length=200)


class AgentSessionOut(Out):
    session_id: str
    status: str
    flags: list[str]
    started_at: datetime


class ActionIn(In):
    """One request for one action. AEGIS checks it before anything runs."""

    session_id: str = Field(max_length=36)
    action: str = Field(max_length=200)
    params: Any = None
    reason: str = Field(default="", max_length=2000)
    idempotency_key: str | None = Field(default=None, min_length=8, max_length=100)
    parent_action_id: str | None = Field(default=None, max_length=36)


class ActionView(Out):
    action_id: str
    correlation_id: str
    action: str
    status: str
    decision: DecisionName
    reason_codes: list[str]
    explanation: str
    risk: dict[str, Any]
    approval: dict[str, Any] | None
    result: Any
    error: dict[str, Any] | None


class ObservationIn(In):
    action: str = Field(min_length=1, max_length=64)
    resource: str = Field(default="", max_length=1000)
    outcome: Literal["SUCCEEDED", "FAILED", "UNKNOWN"] = "UNKNOWN"
    details: dict[str, Any] = Field(default_factory=dict)


class AgentMeOut(Out):
    agent_id: str
    name: str
    provider: str
    model: str
    mode: str
    status: str
    authorized_actions: list[str]
    permitted_resources: list[str]
    token_scopes: list[str] | None
    stopped: bool


class ActionTypeOut(Out):
    type: str
    label: str
    can_run: bool
    """False: AEGIS can judge this action, but it has no adapter to run it."""
    side_effect: bool
    outbound: bool
    params_schema: dict[str, Any]
