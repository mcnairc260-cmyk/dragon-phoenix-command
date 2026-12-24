"""Numbers for the overview and the cost pages. Everything comes from the database."""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import and_, case, distinct, func, literal_column, select, tuple_
from sqlalchemy.orm import Session

from aegis.db.models import (
    Action,
    Agent,
    AgentSession,
    Approval,
    CostEntry,
    Incident,
    ProviderBill,
    utcnow,
)
from aegis.services.costs import day_start

RAN = ("EXECUTING", "SUCCEEDED", "FAILED", "UNKNOWN")
BLOCKED = ("DENY", "QUARANTINE")
OPEN = ("OPEN", "INVESTIGATING")


def _count(session: Session, *where: Any) -> int:
    return session.scalar(select(func.count()).where(*where)) or 0


def overview(session: Session, *, demo: bool) -> dict[str, Any]:
    now = utcnow()
    since = now - timedelta(hours=24)
    agents = dict(
        session.execute(
            select(Agent.status, func.count()).where(Agent.is_demo == demo).group_by(Agent.status)
        ).all()
    )
    sessions = dict(
        session.execute(
            select(AgentSession.status, func.count())
            .join(Agent, Agent.id == AgentSession.agent_id)
            .where(Agent.is_demo == demo, AgentSession.status.in_(("ACTIVE", "QUARANTINED")))
            .group_by(AgentSession.status)
        ).all()
    )
    ran, blocked = Action.status.in_(RAN), Action.decision.in_(BLOCKED)
    actions = session.execute(
        select(
            func.count().filter(ran),
            func.count().filter(blocked),
            func.count().filter(Action.decision == "REQUIRE_APPROVAL"),
            func.count().filter(Action.status.in_(("FAILED", "UNKNOWN"))),
            func.coalesce(func.sum(Action.duration_ms), 0),
            func.coalesce(func.sum(Action.output_bytes), 0),
        ).where(Action.is_demo == demo, Action.created_at > since)
    ).one()
    incidents = session.execute(
        select(func.count(), func.count().filter(Incident.severity == "CRITICAL")).where(
            Incident.is_demo == demo, Incident.status.in_(OPEN)
        )
    ).one()
    today, month = day_start(now), day_start(now).replace(day=1)
    money = session.execute(
        select(
            func.coalesce(func.sum(CostEntry.usd).filter(CostEntry.created_at >= today), 0),
            func.coalesce(func.sum(CostEntry.usd), 0),
            func.coalesce(
                func.sum(CostEntry.input_tokens + CostEntry.output_tokens).filter(
                    CostEntry.created_at >= today
                ),
                0,
            ),
        ).where(
            CostEntry.is_demo == demo,
            CostEntry.status != "RELEASED",
            CostEntry.created_at >= month,
        )
    ).one()
    return {
        "agents_total": sum(agents.values()),
        "agents_active": agents.get("ACTIVE", 0),
        "agents_held": sum(agents.values()) - agents.get("ACTIVE", 0),
        "sessions_open": sessions.get("ACTIVE", 0),
        "sessions_frozen": sessions.get("QUARANTINED", 0),
        "approvals_pending": _count(
            session,
            Approval.status == "PENDING",
            Approval.is_demo == demo,
            Approval.expires_at > now,
        ),
        "actions_allowed": actions[0],
        "actions_blocked": actions[1],
        "actions_asked": actions[2],
        "actions_running": _count(session, Action.status == "EXECUTING", Action.is_demo == demo),
        "actions_failed": actions[3],
        "alerts_open": incidents[0],
        "incidents_critical": incidents[1],
        "execution_seconds_day": float(actions[4]) / 1000,
        "output_bytes_day": int(actions[5]),
        "spend_day_usd": Decimal(money[0]),
        "spend_month_usd": Decimal(money[1]),
        "tokens_day": int(money[2]),
        "hours": _hours(session, demo=demo, now=now),
    }


def waiting(session: Session) -> dict[str, int]:
    """What an emergency stop would end now, over live and demo agents."""
    return {
        "actions_running": _count(session, Action.status == "EXECUTING"),
        "approvals_pending": _count(
            session, Approval.status == "PENDING", Approval.expires_at > utcnow()
        ),
    }


def _hours(session: Session, *, demo: bool, now: datetime) -> list[dict[str, Any]]:
    first = now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=23)
    bucket = func.date_trunc(literal_column("'hour'"), Action.created_at)
    rows = session.execute(
        select(
            bucket,
            func.count().filter(Action.decision == "ALLOW"),
            func.count().filter(Action.decision == "REQUIRE_APPROVAL"),
            func.count().filter(Action.decision.in_(BLOCKED)),
        )
        .where(Action.is_demo == demo, Action.created_at >= first)
        .group_by(bucket)
    )
    found = {row[0]: row for row in rows}
    out = []
    for index in range(24):
        hour = first + timedelta(hours=index)
        row = found.get(hour)
        out.append(
            {
                "hour": hour,
                "allowed": row[1] if row else 0,
                "approval": row[2] if row else 0,
                "blocked": row[3] if row else 0,
            }
        )
    return out


def agent_numbers(session: Session, agent_ids: list[str]) -> dict[str, dict[str, Any]]:
    """Today's numbers of several agents, for the registry."""
    if not agent_ids:
        return {}
    now = utcnow()
    since = now - timedelta(hours=24)
    out: dict[str, dict[str, Any]] = {
        i: {"open_sessions": 0, "actions_day": 0, "blocked_day": 0, "spend_day_usd": Decimal(0)}
        for i in agent_ids
    }
    for agent_id, total, blocked in session.execute(
        select(Action.agent_id, func.count(), func.count().filter(Action.decision.in_(BLOCKED)))
        .where(Action.agent_id.in_(agent_ids), Action.created_at > since)
        .group_by(Action.agent_id)
    ):
        out[agent_id] |= {"actions_day": total, "blocked_day": blocked}
    for agent_id, total in session.execute(
        select(AgentSession.agent_id, func.count())
        .where(AgentSession.agent_id.in_(agent_ids), AgentSession.status == "ACTIVE")
        .group_by(AgentSession.agent_id)
    ):
        out[agent_id]["open_sessions"] = total
    for agent_id, usd in session.execute(
        select(CostEntry.agent_id, func.sum(CostEntry.usd))
        .where(
            CostEntry.agent_id.in_(agent_ids),
            CostEntry.status != "RELEASED",
            CostEntry.created_at >= day_start(now),
        )
        .group_by(CostEntry.agent_id)
    ):
        out[agent_id]["spend_day_usd"] = Decimal(usd or 0)
    return out


def costs(session: Session, *, demo: bool, days: int) -> dict[str, Any]:
    now = utcnow()
    first = day_start(now) - timedelta(days=days - 1)
    counted = and_(
        CostEntry.is_demo == demo, CostEntry.status != "RELEASED", CostEntry.created_at >= first
    )
    usd = func.coalesce(func.sum(CostEntry.usd), 0)
    tokens_in = func.coalesce(func.sum(CostEntry.input_tokens), 0)
    tokens_out = func.coalesce(func.sum(CostEntry.output_tokens), 0)
    total = session.execute(
        select(
            func.coalesce(func.sum(CostEntry.usd).filter(CostEntry.status == "SETTLED"), 0),
            func.coalesce(func.sum(CostEntry.usd).filter(CostEntry.status == "RESERVED"), 0),
            func.count().filter(~CostEntry.price_known),
            tokens_in,
            tokens_out,
            func.count(),
        ).where(counted)
    ).one()

    day = func.date_trunc(literal_column("'day'"), CostEntry.created_at)
    found = {
        row[0].date().isoformat(): row
        for row in session.execute(
            select(day, usd, tokens_in, tokens_out, func.count()).where(counted).group_by(day)
        )
    }
    by_day = []
    for index in range(days):
        key = (first + timedelta(days=index)).date().isoformat()
        row = found.get(key)
        by_day.append(
            {
                "day": key,
                "usd": Decimal(row[1]) if row else Decimal(0),
                "input_tokens": row[2] if row else 0,
                "output_tokens": row[3] if row else 0,
                "calls": row[4] if row else 0,
            }
        )

    def group(key: Any, label: Any = None) -> list[dict[str, Any]]:
        label = key if label is None else label
        query = select(key, label, usd, tokens_in, tokens_out, func.count()).where(counted)
        if label is Agent.name:
            query = query.join(Agent, Agent.id == CostEntry.agent_id)
        rows = session.execute(query.group_by(key, label).order_by(usd.desc()).limit(20))
        return [
            {
                "key": r[0],
                "label": r[1],
                "usd": Decimal(r[2]),
                "input_tokens": r[3],
                "output_tokens": r[4],
                "calls": r[5],
            }
            for r in rows
        ]

    usage = session.execute(
        select(
            Action.action_type,
            func.count(),
            func.count().filter(Action.decision.in_(BLOCKED)),
            func.count().filter(Action.status.in_(("FAILED", "UNKNOWN"))),
            func.count() - func.count(distinct(tuple_(Action.agent_id, Action.params_hash))),
            func.coalesce(func.sum(Action.duration_ms), 0),
        )
        .where(Action.is_demo == demo, Action.created_at >= first)
        .group_by(Action.action_type)
        .order_by(func.count().desc())
        .limit(20)
    )
    bills = session.scalar(
        select(func.coalesce(func.sum(ProviderBill.usd), 0)).where(ProviderBill.period_end > first)
    )
    return {
        "days": days,
        "estimated_usd": Decimal(total[0]),
        "reserved_usd": Decimal(total[1]),
        "confirmed_usd": Decimal(0) if demo else Decimal(bills or 0),
        "unknown_price_calls": total[2],
        "input_tokens": total[3],
        "output_tokens": total[4],
        "calls": total[5],
        "by_day": by_day,
        "by_agent": group(CostEntry.agent_id, Agent.name),
        "by_model": group(func.concat(CostEntry.provider, literal_column("'/'"), CostEntry.model)),
        "by_project": group(CostEntry.project),
        "usage": [
            {
                "action_type": r[0],
                "calls": r[1],
                "blocked": r[2],
                "failed": r[3],
                "repeated": r[4],
                "seconds": float(r[5]) / 1000,
            }
            for r in usage
        ],
    }


SEVERITY_ORDER = case(
    {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "LOW": 3}, value=Incident.severity, else_=4
)
