"""Budgets, and the bills that people copy from their provider."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from aegis.db.models import Agent, Budget, ProviderBill
from aegis.errors import AegisError, ConflictError, NotFoundError
from aegis.services.audit import Actor, AuditLog


def _check_target(session: Session, scope: str, target: str | None) -> str | None:
    if scope == "ALL":
        return None
    if scope == "PROJECT":
        if not target:
            raise AegisError("Name the project for this budget.")
        return target
    if not target:
        if scope == "SESSION":
            return None
        raise AegisError("Choose the agent for this budget.")
    if session.get(Agent, target) is None:
        raise AegisError("The agent of this budget does not exist.")
    return target


def save(
    session: Session, audit: AuditLog, actor: Actor, data: dict[str, Any], budget_id: str | None
) -> Budget:
    """Create a budget, or change one."""
    data = {**data, "target": _check_target(session, data["scope"], data.get("target"))}
    same = session.scalar(select(Budget.id).where(Budget.name == data["name"]))
    if same is not None and same != budget_id:
        raise ConflictError("A budget with this name exists already.")
    if budget_id is None:
        row, event, before = Budget(**data, created_by=actor.id or ""), "budget.created", None
        session.add(row)
    else:
        found = session.scalar(select(Budget).where(Budget.id == budget_id).with_for_update())
        if found is None:
            raise NotFoundError("This budget does not exist.")
        row, event, before = found, "budget.changed", _facts(found)
        for key, value in data.items():
            setattr(row, key, value)
    session.flush()
    audit.append(
        session,
        event,
        actor,
        resource=f"budget:{row.name}",
        status="ENABLED" if row.enabled else "DISABLED",
        details={"before": before, "after": _facts(row)},
    )
    return row


def _facts(row: Budget) -> dict[str, Any]:
    return {
        "name": row.name,
        "scope": row.scope,
        "target": row.target,
        "period": row.period,
        "limit_usd": str(row.limit_usd),
        "enabled": row.enabled,
    }


def add_bill(
    session: Session,
    audit: AuditLog,
    actor: Actor,
    *,
    provider: str,
    period_start: datetime,
    period_end: datetime,
    usd: Decimal,
    note: str,
) -> ProviderBill:
    if period_end <= period_start:
        raise AegisError("The end of the period must be after its start.")
    row = ProviderBill(
        provider=provider,
        period_start=period_start,
        period_end=period_end,
        usd=usd,
        note=note,
        created_by=actor.id or "",
    )
    session.add(row)
    session.flush()
    audit.append(
        session,
        "bill.recorded",
        actor,
        resource=f"provider:{provider}",
        details={
            "usd": str(usd),
            "from": period_start.isoformat(),
            "to": period_end.isoformat(),
            "note": note,
        },
    )
    return row
