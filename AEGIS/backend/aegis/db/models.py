"""Database tables."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import uuid4

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def new_id() -> str:
    return str(uuid4())


def utcnow() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    metadata = MetaData(
        naming_convention={
            "ix": "ix_%(table_name)s_%(column_0_N_name)s",
            "uq": "uq_%(table_name)s_%(column_0_N_name)s",
            "ck": "ck_%(table_name)s_%(constraint_name)s",
            "fk": "fk_%(table_name)s_%(column_0_name)s",
            "pk": "pk_%(table_name)s",
        }
    )
    type_annotation_map = {  # noqa: RUF012 - SQLAlchemy reads this class attribute
        datetime: DateTime(timezone=True),
        dict[str, Any]: JSONB,
        list[str]: JSONB,
        list[dict[str, Any]]: JSONB,
        Decimal: Numeric(18, 8),
    }


Id = Uuid(as_uuid=False)


def pk() -> Mapped[str]:
    return mapped_column(Id, primary_key=True, default=new_id)


def one_of(column: str, *values: str) -> CheckConstraint:
    joined = ", ".join(f"'{v}'" for v in values)
    return CheckConstraint(f"{column} IN ({joined})", name=column)


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        one_of("role", "admin", "operator", "auditor"),
        one_of("status", "ACTIVE", "DISABLED"),
    )

    id: Mapped[str] = pk()
    username: Mapped[str] = mapped_column(String(64), unique=True)
    display_name: Mapped[str] = mapped_column(String(100))
    password_hash: Mapped[str] = mapped_column(Text)
    role: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(16), default="ACTIVE")
    failed_logins: Mapped[int] = mapped_column(Integer, default=0)
    locked_until: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    password_changed_at: Mapped[datetime] = mapped_column(default=utcnow)
    last_login_at: Mapped[datetime | None]


class UserSession(Base):
    __tablename__ = "user_sessions"

    id: Mapped[str] = pk()
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    csrf_token: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    expires_at: Mapped[datetime]
    last_seen_at: Mapped[datetime] = mapped_column(default=utcnow)
    revoked_at: Mapped[datetime | None]


class Agent(Base):
    __tablename__ = "agents"
    __table_args__ = (
        one_of("status", "ACTIVE", "SUSPENDED", "DISABLED", "REVOKED"),
        one_of("mode", "ENFORCED", "OBSERVED"),
    )

    id: Mapped[str] = pk()
    name: Mapped[str] = mapped_column(String(100), unique=True)
    description: Mapped[str] = mapped_column(Text, default="")
    provider: Mapped[str] = mapped_column(String(64))
    model: Mapped[str] = mapped_column(String(128))
    owner_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    role: Mapped[str] = mapped_column(String(64))
    project: Mapped[str] = mapped_column(String(64), default="default", index=True)
    mode: Mapped[str] = mapped_column(String(16), default="ENFORCED")
    """OBSERVED agents only report what they did. AEGIS cannot stop them."""
    status: Mapped[str] = mapped_column(String(16), default="ACTIVE")
    status_reason: Mapped[str] = mapped_column(Text, default="")
    status_changed_at: Mapped[datetime] = mapped_column(default=utcnow)
    authorized_actions: Mapped[list[str]] = mapped_column(default=list)
    permitted_resources: Mapped[list[str]] = mapped_column(default=list)
    limits: Mapped[dict[str, Any]] = mapped_column(default=dict)
    is_demo: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)
    last_active_at: Mapped[datetime | None]


class AgentCredential(Base):
    __tablename__ = "agent_credentials"

    id: Mapped[str] = pk()
    agent_id: Mapped[str] = mapped_column(ForeignKey("agents.id"), index=True)
    name: Mapped[str] = mapped_column(String(100))
    key_id: Mapped[str] = mapped_column(String(32), unique=True)
    secret_hash: Mapped[str] = mapped_column(String(64))
    scopes: Mapped[list[str] | None] = mapped_column(JSONB(none_as_null=True))
    created_by: Mapped[str] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    expires_at: Mapped[datetime | None]
    last_used_at: Mapped[datetime | None]
    revoked_at: Mapped[datetime | None]
    revoked_reason: Mapped[str | None] = mapped_column(Text)


class Policy(Base):
    __tablename__ = "policies"
    __table_args__ = (
        one_of("status", "ACTIVE", "ARCHIVED"),
        Index(
            "uq_policies_one_baseline",
            "is_baseline",
            unique=True,
            postgresql_where=text("is_baseline"),
        ),
    )

    id: Mapped[str] = pk()
    name: Mapped[str] = mapped_column(String(63), unique=True)
    description: Mapped[str] = mapped_column(Text, default="")
    is_baseline: Mapped[bool] = mapped_column(Boolean, default=False)
    status: Mapped[str] = mapped_column(String(16), default="ACTIVE")
    current_version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class PolicyVersion(Base):
    """One saved version. The database refuses changes to these rows."""

    __tablename__ = "policy_versions"
    __table_args__ = (UniqueConstraint("policy_id", "version"),)

    id: Mapped[str] = pk()
    policy_id: Mapped[str] = mapped_column(ForeignKey("policies.id"))
    version: Mapped[int] = mapped_column(Integer)
    document: Mapped[str] = mapped_column(Text)
    content_hash: Mapped[str] = mapped_column(String(64))
    comment: Mapped[str] = mapped_column(Text, default="")
    created_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class AgentPolicy(Base):
    __tablename__ = "agent_policies"

    agent_id: Mapped[str] = mapped_column(ForeignKey("agents.id"), primary_key=True)
    policy_id: Mapped[str] = mapped_column(ForeignKey("policies.id"), primary_key=True)
    assigned_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"))
    assigned_at: Mapped[datetime] = mapped_column(default=utcnow)


class AgentSession(Base):
    __tablename__ = "agent_sessions"
    __table_args__ = (one_of("status", "ACTIVE", "ENDED", "TERMINATED", "QUARANTINED"),)

    id: Mapped[str] = pk()
    agent_id: Mapped[str] = mapped_column(ForeignKey("agents.id"), index=True)
    credential_id: Mapped[str] = mapped_column(ForeignKey("agent_credentials.id"))
    label: Mapped[str] = mapped_column(String(200), default="")
    status: Mapped[str] = mapped_column(String(16), default="ACTIVE")
    end_reason: Mapped[str | None] = mapped_column(Text)
    flags: Mapped[list[str]] = mapped_column(default=list)
    action_count: Mapped[int] = mapped_column(Integer, default=0)
    started_at: Mapped[datetime] = mapped_column(default=utcnow)
    last_activity_at: Mapped[datetime] = mapped_column(default=utcnow)
    ended_at: Mapped[datetime | None]


ACTION_STATES = (
    "DENIED",
    "PENDING_APPROVAL",
    "EXECUTING",
    "SUCCEEDED",
    "FAILED",
    "UNKNOWN",
    "REJECTED",
    "EXPIRED",
    "CANCELLED",
)


class Action(Base):
    __tablename__ = "actions"
    __table_args__ = (
        one_of("status", *ACTION_STATES),
        one_of("decision", "ALLOW", "REQUIRE_APPROVAL", "DENY", "QUARANTINE"),
        UniqueConstraint("agent_id", "idempotency_key"),
        Index("ix_actions_agent_created", "agent_id", "created_at"),
        Index("ix_actions_created", "created_at"),
        Index("ix_actions_agent_type", "agent_id", "action_type"),
        Index(
            "ix_actions_open",
            "status",
            postgresql_where=text("status IN ('EXECUTING','PENDING_APPROVAL')"),
        ),
    )

    id: Mapped[str] = pk()
    agent_id: Mapped[str] = mapped_column(ForeignKey("agents.id"))
    session_id: Mapped[str | None] = mapped_column(ForeignKey("agent_sessions.id"), index=True)
    correlation_id: Mapped[str] = mapped_column(Id, index=True)
    parent_action_id: Mapped[str | None] = mapped_column(ForeignKey("actions.id"))
    depth: Mapped[int] = mapped_column(Integer, default=0)
    idempotency_key: Mapped[str | None] = mapped_column(String(100))
    action_type: Mapped[str] = mapped_column(String(64))
    resource: Mapped[str] = mapped_column(Text, default="")
    resources: Mapped[list[str]] = mapped_column(default=list)
    host: Mapped[str | None] = mapped_column(String(255))
    params: Mapped[str | None] = mapped_column(Text)
    """Exact parameters. They are removed as soon as the action is finished."""
    params_logged: Mapped[dict[str, Any]] = mapped_column(default=dict)
    params_hash: Mapped[str] = mapped_column(String(64), default="")
    action_hash: Mapped[str] = mapped_column(String(64), default="")
    precondition: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    reason: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(20))
    decision: Mapped[str] = mapped_column(String(20))
    reason_codes: Mapped[list[str]] = mapped_column(default=list)
    reasons: Mapped[list[dict[str, Any]]] = mapped_column(default=list)
    explanation: Mapped[str] = mapped_column(Text, default="")
    sensitivity: Mapped[str] = mapped_column(String(16), default="internal")
    risk_score: Mapped[int] = mapped_column(Integer, default=0)
    risk_level: Mapped[str] = mapped_column(String(16), default="LOW")
    risk: Mapped[list[dict[str, Any]]] = mapped_column(default=list)
    violation: Mapped[bool] = mapped_column(Boolean, default=False)
    """The agent broke a rule. Several violations in a short time suspend the agent."""
    findings: Mapped[list[dict[str, Any]]] = mapped_column(default=list)
    policy_refs: Mapped[list[str]] = mapped_column(default=list)
    permission_rule_id: Mapped[str | None] = mapped_column(Id)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    started_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]
    deadline_at: Mapped[datetime | None]
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    exit_code: Mapped[int | None] = mapped_column(Integer)
    error_code: Mapped[str | None] = mapped_column(String(64))
    error_message: Mapped[str | None] = mapped_column(Text)
    output_preview: Mapped[str | None] = mapped_column(Text)
    output_bytes: Mapped[int | None] = mapped_column(Integer)
    output_sha256: Mapped[str | None] = mapped_column(String(64))
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    is_demo: Mapped[bool] = mapped_column(Boolean, default=False)


class ActionOutput(Base):
    """The full result, for the agent to fetch. It is deleted after a short time."""

    __tablename__ = "action_outputs"

    action_id: Mapped[str] = mapped_column(ForeignKey("actions.id"), primary_key=True)
    content: Mapped[str] = mapped_column(Text)
    expires_at: Mapped[datetime] = mapped_column(index=True)


class Approval(Base):
    __tablename__ = "approvals"
    __table_args__ = (
        one_of("status", "PENDING", "CONSUMED", "REJECTED", "QUARANTINED", "EXPIRED", "CANCELLED"),
        Index("ix_approvals_status_created", "status", "created_at"),
    )

    id: Mapped[str] = pk()
    action_id: Mapped[str] = mapped_column(ForeignKey("actions.id"), unique=True)
    agent_id: Mapped[str] = mapped_column(ForeignKey("agents.id"), index=True)
    status: Mapped[str] = mapped_column(String(16), default="PENDING")
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    expires_at: Mapped[datetime]
    request: Mapped[str] = mapped_column(Text)
    """The signed statement of what a person is asked to approve."""
    request_signature: Mapped[str] = mapped_column(String(64))
    decided_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"))
    decided_at: Mapped[datetime | None]
    note: Mapped[str] = mapped_column(Text, default="")
    grant: Mapped[str | None] = mapped_column("grant_statement", Text)
    grant_signature: Mapped[str | None] = mapped_column(String(64))
    is_demo: Mapped[bool] = mapped_column(Boolean, default=False)


class PermissionRuleRow(Base):
    __tablename__ = "permission_rules"

    id: Mapped[str] = pk()
    agent_id: Mapped[str] = mapped_column(ForeignKey("agents.id"), index=True)
    action_type: Mapped[str] = mapped_column(String(64))
    resource: Mapped[str] = mapped_column(Text)
    params_hash: Mapped[str | None] = mapped_column(String(64))
    max_uses: Mapped[int] = mapped_column(Integer)
    uses: Mapped[int] = mapped_column(Integer, default=0)
    expires_at: Mapped[datetime]
    approval_id: Mapped[str] = mapped_column(ForeignKey("approvals.id"))
    created_by: Mapped[str] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    revoked_at: Mapped[datetime | None]
    signature: Mapped[str] = mapped_column(String(64))


class Incident(Base):
    __tablename__ = "incidents"
    __table_args__ = (
        one_of("severity", "LOW", "MEDIUM", "HIGH", "CRITICAL"),
        one_of("status", "OPEN", "INVESTIGATING", "RESOLVED", "FALSE_ALARM"),
        Index("ix_incidents_status_seen", "status", "last_seen_at"),
    )

    id: Mapped[str] = pk()
    kind: Mapped[str] = mapped_column(String(64))
    severity: Mapped[str] = mapped_column(String(16))
    title: Mapped[str] = mapped_column(String(200))
    summary: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(16), default="OPEN")
    agent_id: Mapped[str | None] = mapped_column(ForeignKey("agents.id"), index=True)
    session_id: Mapped[str | None] = mapped_column(ForeignKey("agent_sessions.id"))
    action_id: Mapped[str | None] = mapped_column(ForeignKey("actions.id"))
    count: Mapped[int] = mapped_column(Integer, default=1)
    first_seen_at: Mapped[datetime] = mapped_column(default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(default=utcnow)
    note: Mapped[str] = mapped_column(Text, default="")
    handled_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"))
    handled_at: Mapped[datetime | None]
    is_demo: Mapped[bool] = mapped_column(Boolean, default=False)


class CostEntry(Base):
    __tablename__ = "cost_entries"
    __table_args__ = (
        one_of("status", "RESERVED", "SETTLED", "RELEASED"),
        Index("ix_cost_entries_agent_created", "agent_id", "created_at"),
        Index("ix_cost_entries_created", "created_at"),
    )

    id: Mapped[str] = pk()
    action_id: Mapped[str] = mapped_column(ForeignKey("actions.id"), unique=True)
    agent_id: Mapped[str] = mapped_column(ForeignKey("agents.id"))
    session_id: Mapped[str] = mapped_column(ForeignKey("agent_sessions.id"), index=True)
    project: Mapped[str] = mapped_column(String(64), index=True)
    provider: Mapped[str] = mapped_column(String(64))
    model: Mapped[str] = mapped_column(String(128))
    status: Mapped[str] = mapped_column(String(16), default="RESERVED")
    usd: Mapped[Decimal]
    """The worst case while RESERVED, and an estimate from real token counts when SETTLED."""
    price_known: Mapped[bool] = mapped_column(Boolean, default=True)
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    is_demo: Mapped[bool] = mapped_column(Boolean, default=False)


class ProviderBill(Base):
    """A cost that a person copied from a real bill. These are the only confirmed costs."""

    __tablename__ = "provider_bills"

    id: Mapped[str] = pk()
    provider: Mapped[str] = mapped_column(String(64))
    period_start: Mapped[datetime]
    period_end: Mapped[datetime]
    usd: Mapped[Decimal]
    note: Mapped[str] = mapped_column(Text, default="")
    created_by: Mapped[str] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class Budget(Base):
    __tablename__ = "budgets"
    __table_args__ = (
        one_of("scope", "ALL", "PROJECT", "AGENT", "SESSION"),
        one_of("period", "DAY", "WEEK", "MONTH", "TOTAL"),
        CheckConstraint("limit_usd >= 0", name="limit"),
    )

    id: Mapped[str] = pk()
    name: Mapped[str] = mapped_column(String(100), unique=True)
    scope: Mapped[str] = mapped_column(String(16))
    target: Mapped[str | None] = mapped_column(String(100))
    """Project name or agent id. For SESSION: an agent id, or empty for every session."""
    period: Mapped[str] = mapped_column(String(16))
    limit_usd: Mapped[Decimal]
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_by: Mapped[str] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class McpServer(Base):
    __tablename__ = "mcp_servers"
    __table_args__ = (
        one_of("status", "ACTIVE", "DISABLED", "CHANGED"),
        one_of("workspace_access", "none", "read", "write"),
    )

    id: Mapped[str] = mapped_column(String(63), primary_key=True)
    description: Mapped[str] = mapped_column(Text, default="")
    argv: Mapped[list[str]]
    image: Mapped[str | None] = mapped_column(String(300))
    """A local container image. Empty: the normal sandbox image."""
    workspace_access: Mapped[str] = mapped_column(String(8), default="none")
    status: Mapped[str] = mapped_column(String(16), default="ACTIVE")
    tools: Mapped[list[dict[str, Any]]] = mapped_column(default=list)
    tools_hash: Mapped[str] = mapped_column(String(64), default="")
    created_by: Mapped[str] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    checked_at: Mapped[datetime | None]


class SystemState(Base):
    """One row. ``epoch`` goes up with each stop, and that makes all older permits void."""

    __tablename__ = "system_state"
    __table_args__ = (CheckConstraint("id = 1", name="one_row"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    stopped: Mapped[bool] = mapped_column(Boolean, default=False)
    epoch: Mapped[int] = mapped_column(BigInteger, default=1)
    reason: Mapped[str] = mapped_column(Text, default="")
    changed_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"))
    changed_at: Mapped[datetime] = mapped_column(default=utcnow)


class Setting(Base):
    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String(32), primary_key=True)
    value: Mapped[str] = mapped_column(Text)
    version: Mapped[int] = mapped_column(Integer, default=1)
    updated_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"))
    updated_at: Mapped[datetime] = mapped_column(default=utcnow)


class AuditEvent(Base):
    """One link of the audit chain. The database refuses changes to these rows.

    ``payload`` is the exact text that the hash covers. The other columns are copies for fast
    search, and the check compares them with the payload.
    """

    __tablename__ = "audit_events"
    __table_args__ = (
        Index("ix_audit_events_type_seq", "event_type", "seq"),
        Index("ix_audit_events_agent_seq", "agent_id", "seq"),
    )

    seq: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    id: Mapped[str] = mapped_column(Id, unique=True)
    occurred_at: Mapped[datetime] = mapped_column(index=True)
    event_type: Mapped[str] = mapped_column(String(64))
    actor_type: Mapped[str] = mapped_column(String(16))
    actor: Mapped[str] = mapped_column(String(128))
    agent_id: Mapped[str | None] = mapped_column(Id)
    correlation_id: Mapped[str | None] = mapped_column(Id, index=True)
    action_type: Mapped[str | None] = mapped_column(String(64))
    resource: Mapped[str | None] = mapped_column(Text)
    decision: Mapped[str | None] = mapped_column(String(20))
    risk_level: Mapped[str | None] = mapped_column(String(16))
    status: Mapped[str | None] = mapped_column(String(20))
    is_demo: Mapped[bool] = mapped_column(Boolean, default=False)
    payload: Mapped[str] = mapped_column(Text)
    prev_hash: Mapped[str] = mapped_column(String(64))
    hash: Mapped[str] = mapped_column(String(64))
