"""Spending: estimate first, hold the money back, and correct it after the call.

All amounts here are estimates from public prices and token counts. The only confirmed costs are
the bills that a person records from the provider.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import ColumnElement, func, select
from sqlalchemy.orm import Session

from aegis.core.pricing import Price, cost, most_input_tokens, worst_case
from aegis.db.models import Agent, AgentSession, Budget, CostEntry, utcnow
from aegis.services import stored_settings

ZERO = Decimal(0)


@dataclass(frozen=True)
class Quote:
    """The highest possible cost of one model call."""

    provider: str
    model: str
    usd: Decimal
    tokens: int
    price: Price | None


@dataclass(frozen=True)
class Spending:
    session_usd: Decimal = ZERO
    day_usd: Decimal = ZERO
    day_tokens: int = 0
    average_usd: Decimal = ZERO
    samples: int = 0
    exceeded: tuple[str, ...] = ()
    budgets_apply: bool = False


def quote(session: Session, params: Mapping[str, Any]) -> Quote:
    provider, model = str(params["provider"]), str(params["model"])
    price = stored_settings.price_book(session).find(provider, model)
    if price is None:
        tokens = most_input_tokens(params) + int(params["max_output_tokens"])
        return Quote(provider, model, ZERO, tokens, None)
    usd, tokens = worst_case(params, price)
    return Quote(provider, model, usd, tokens, price)


def day_start(now: datetime) -> datetime:
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


def period_start(period: str, now: datetime) -> datetime:
    today = day_start(now)
    return {
        "DAY": today,
        "WEEK": today - timedelta(days=today.weekday()),
        "MONTH": today.replace(day=1),
    }.get(period, datetime.min.replace(tzinfo=now.tzinfo, year=2000))


def _sum(session: Session, *where: ColumnElement[bool]) -> Decimal:
    total = session.scalar(
        select(func.coalesce(func.sum(CostEntry.usd), 0)).where(
            CostEntry.status != "RELEASED", *where
        )
    )
    return Decimal(total or 0)


def budget_filter(budget: Budget) -> list[ColumnElement[bool]] | None:
    """Return the cost entries that count for this budget. None: it needs a session."""
    if budget.scope == "ALL":
        return []
    if budget.scope == "PROJECT":
        return [CostEntry.project == (budget.target or "")]
    if budget.scope == "AGENT":
        return [CostEntry.agent_id == (budget.target or "")]
    return None


def spending(
    session: Session,
    agent: Agent,
    agent_session: AgentSession,
    request: Quote | None,
    now: datetime,
) -> Spending:
    mine = [CostEntry.agent_id == agent.id, CostEntry.status != "RELEASED"]
    today = day_start(now)
    row = session.execute(
        select(
            func.coalesce(
                func.sum(CostEntry.usd).filter(CostEntry.session_id == agent_session.id), 0
            ),
            func.coalesce(func.sum(CostEntry.usd).filter(CostEntry.created_at >= today), 0),
            func.coalesce(
                func.sum(CostEntry.input_tokens + CostEntry.output_tokens).filter(
                    CostEntry.created_at >= today
                ),
                0,
            ),
            func.coalesce(func.avg(CostEntry.usd).filter(CostEntry.status == "SETTLED"), 0),
            func.count().filter(CostEntry.status == "SETTLED"),
        ).where(
            *mine, CostEntry.created_at >= min(today - timedelta(days=7), agent_session.started_at)
        )
    ).one()
    exceeded: list[str] = []
    applies = False
    if request is not None:
        # The row lock makes other agents with the same budget wait, so two calls can never both
        # take the last money.
        budgets = session.scalars(
            select(Budget).where(Budget.enabled).order_by(Budget.id).with_for_update()
        ).all()
        for budget in budgets:
            if not _concerns(budget, agent):
                continue
            applies = True
            where = budget_filter(budget)
            if where is None:
                where = [CostEntry.session_id == agent_session.id]
            spent = _sum(
                session,
                *where,
                CostEntry.is_demo == agent.is_demo,
                CostEntry.created_at >= period_start(budget.period, now),
            )
            if spent + request.usd > budget.limit_usd:
                exceeded.append(budget.name)
    return Spending(
        session_usd=Decimal(row[0]),
        day_usd=Decimal(row[1]),
        day_tokens=int(row[2]),
        average_usd=Decimal(row[3]),
        samples=int(row[4]),
        exceeded=tuple(exceeded),
        budgets_apply=applies,
    )


def _concerns(budget: Budget, agent: Agent) -> bool:
    return (
        budget.scope == "ALL"
        or (budget.scope == "PROJECT" and budget.target == agent.project)
        or (budget.scope == "AGENT" and budget.target == agent.id)
        or (budget.scope == "SESSION" and budget.target in (None, "", agent.id))
    )


def spent(session: Session, budget: Budget, *, is_demo: bool, now: datetime) -> Decimal | None:
    """The amount for the budget list. None for session budgets: they have one amount per session."""
    where = budget_filter(budget)
    if where is None:
        return None
    return _sum(
        session,
        *where,
        CostEntry.is_demo == is_demo,
        CostEntry.created_at >= period_start(budget.period, now),
    )


def reserve(
    session: Session, action_id: str, agent: Agent, session_id: str, request: Quote
) -> None:
    """Hold back the worst case. Its tokens count as input tokens until the real numbers come."""
    session.add(
        CostEntry(
            action_id=action_id,
            agent_id=agent.id,
            session_id=session_id,
            project=agent.project,
            provider=request.provider,
            model=request.model,
            usd=request.usd,
            price_known=request.price is not None,
            input_tokens=request.tokens,
            is_demo=agent.is_demo,
        )
    )


def settle(
    session: Session,
    action_id: str,
    price: Price | None,
    usage: Mapping[str, int] | None,
    *,
    started: bool,
) -> CostEntry | None:
    entry = session.scalar(
        select(CostEntry).where(CostEntry.action_id == action_id).with_for_update()
    )
    if entry is None or entry.status != "RESERVED":
        return entry
    if usage:
        entry.input_tokens = int(usage.get("input_tokens", 0))
        entry.output_tokens = int(usage.get("output_tokens", 0))
        entry.usd = cost(price, entry.input_tokens, entry.output_tokens) if price else ZERO
        entry.status = "SETTLED"
    elif started:
        # Something was sent, but nobody knows how much it cost. Count the worst case.
        entry.status = "SETTLED"
    else:
        entry.usd, entry.input_tokens, entry.status = ZERO, 0, "RELEASED"
    return entry


__all__ = [
    "Quote",
    "Spending",
    "budget_filter",
    "day_start",
    "period_start",
    "quote",
    "reserve",
    "settle",
    "spending",
    "spent",
    "utcnow",
]
