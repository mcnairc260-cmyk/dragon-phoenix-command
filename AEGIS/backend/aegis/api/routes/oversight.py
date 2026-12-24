"""Overview, audit log, costs, and the emergency stop."""

from __future__ import annotations

import csv
import io
import json
from collections.abc import AsyncIterator, Iterator
from datetime import datetime
from typing import Any, Literal

import anyio
from fastapi import APIRouter, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import Select, select
from sqlalchemy.orm import Session

from aegis.api import schemas as s
from aegis.api import views
from aegis.api.deps import Admin, Auditor, Operator, Svc, cookie_name
from aegis.api.routes.accounts import confirm_password
from aegis.api.services import Services
from aegis.db.models import (
    Action,
    AuditEvent,
    Budget,
    ProviderBill,
    SystemState,
    utcnow,
)
from aegis.errors import TooManyRequestsError
from aegis.services import auth, budgets, costs, health, reports

router = APIRouter()


# --- Overview


@router.get("/overview", tags=["Overview"])
def overview(person: Auditor, svc: Svc, demo: bool = False) -> s.OverviewOut:
    """The main numbers of the last 24 hours."""
    with svc.db.begin() as session:
        numbers = reports.overview(session, demo=demo)
        rows = list(
            session.scalars(
                select(Action)
                .where(Action.is_demo == demo)
                .order_by(Action.created_at.desc(), Action.id.desc())
                .limit(12)
            )
        )
        recent = views.actions(session, rows)
        stopped = session.get_one(SystemState, 1).stopped
    return s.OverviewOut.model_validate(
        {
            **numbers,
            "recent": [s.ActionOut.model_validate(r) for r in recent],
            "health": health.check(svc.db, svc.maintenance),
            "stopped": stopped,
        }
    )


@router.get("/health", tags=["Overview"])
def system_health(person: Auditor, svc: Svc) -> s.HealthOut:
    return s.HealthOut.model_validate(health.check(svc.db, svc.maintenance))


# --- Audit log


def _search(
    *,
    demo: bool | None,
    event_type: str | None,
    agent_id: str | None,
    correlation_id: str | None,
    decision: str | None,
    risk_level: str | None,
    text: str | None,
    since: datetime | None,
    until: datetime | None,
) -> Select[AuditEvent]:
    query = select(AuditEvent)
    if demo is not None:
        query = query.where(AuditEvent.is_demo == demo)
    if event_type:
        # A trailing dot asks for a whole group, for example "approval."
        query = query.where(
            AuditEvent.event_type.startswith(event_type, autoescape=True)
            if event_type.endswith(".")
            else AuditEvent.event_type == event_type
        )
    for column, value in (
        (AuditEvent.agent_id, agent_id),
        (AuditEvent.correlation_id, correlation_id),
        (AuditEvent.decision, decision),
        (AuditEvent.risk_level, risk_level),
    ):
        if value:
            query = query.where(column == value)
    if text:
        query = query.where(AuditEvent.payload.icontains(text, autoescape=True))
    if since:
        query = query.where(AuditEvent.occurred_at >= since)
    if until:
        query = query.where(AuditEvent.occurred_at < until)
    return query


@router.get("/audit", tags=["Audit"])
def search_audit(
    person: Auditor,
    svc: Svc,
    demo: bool | None = None,
    event_type: str | None = Query(default=None, max_length=64),
    agent_id: str | None = None,
    correlation_id: str | None = None,
    decision: s.DecisionName | None = None,
    risk_level: s.RiskLevelName | None = None,
    text: str | None = Query(default=None, max_length=200),
    since: datetime | None = None,
    until: datetime | None = None,
    before: int | None = None,
    limit: int = Query(default=50, ge=1, le=200),
) -> s.AuditPage:
    """Search the audit log, newest first. Use ``next`` as ``before`` for the following page."""
    query = _search(
        demo=demo,
        event_type=event_type,
        agent_id=agent_id,
        correlation_id=correlation_id,
        decision=decision,
        risk_level=risk_level,
        text=text,
        since=since,
        until=until,
    )
    if before is not None:
        query = query.where(AuditEvent.seq < before)
    with svc.db.begin() as session:
        rows = list(session.scalars(query.order_by(AuditEvent.seq.desc()).limit(limit + 1)))
    more = len(rows) > limit
    rows = rows[:limit]
    return s.AuditPage(
        items=[s.AuditEventOut.model_validate(views.audit_event(r)) for r in rows],
        next=rows[-1].seq if more else None,
    )


@router.get("/audit/verify", tags=["Audit"])
def verify_audit(person: Auditor, svc: Svc) -> s.ChainOut:
    """Check the whole chain. A changed, missing or added record shows up here."""
    with svc.db.begin() as session:
        return s.ChainOut.model_validate(svc.audit.check(session))


_CSV = (
    "seq",
    "id",
    "occurred_at",
    "event_type",
    "actor_type",
    "actor",
    "agent_id",
    "correlation_id",
    "action_type",
    "resource",
    "decision",
    "risk_level",
    "status",
    "is_demo",
    "hash",
    "payload",
)


def _cell(value: Any) -> str:
    """Spreadsheet programs run cells that start like a formula. A quote stops that."""
    text = "" if value is None else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


@router.get("/audit/export", tags=["Audit"])
def export_audit(
    person: Auditor,
    svc: Svc,
    format: Literal["json", "csv"] = "json",
    demo: bool | None = None,
    event_type: str | None = Query(default=None, max_length=64),
    agent_id: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
) -> StreamingResponse:
    """Download the records. The JSON file has all fields that are needed to check the chain."""
    query = _search(
        demo=demo,
        event_type=event_type,
        agent_id=agent_id,
        correlation_id=None,
        decision=None,
        risk_level=None,
        text=None,
        since=since,
        until=until,
    ).order_by(AuditEvent.seq)
    with svc.db.begin() as session:
        session.scalars(query.limit(1)).first()  # A wrong filter must fail before the file starts.
        svc.audit.append(
            session,
            "audit.exported",
            person.actor,
            details={"format": format, "event_type": event_type, "agent_id": agent_id},
        )

    def rows(session: Session) -> Iterator[AuditEvent]:
        for row in session.scalars(query.execution_options(yield_per=500)):
            yield row
            session.expunge(row)

    def as_json() -> Iterator[str]:
        with svc.db.begin() as session:
            yield "[\n"
            for index, row in enumerate(rows(session)):
                item = s.AuditEventOut.model_validate(views.audit_event(row)).model_dump(
                    mode="json", exclude={"payload"}
                )
                item["payload"] = row.payload  # the exact text that the hash covers
                yield (",\n" if index else "") + json.dumps(item, ensure_ascii=False)
            yield "\n]\n"

    def as_csv() -> Iterator[str]:
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(_CSV)
        with svc.db.begin() as session:
            for row in rows(session):
                writer.writerow([_cell(getattr(row, name)) for name in _CSV])
                yield buffer.getvalue()
                buffer.seek(0)
                buffer.truncate()
        yield buffer.getvalue()

    stamp = utcnow().strftime("%Y%m%d-%H%M%S")
    return StreamingResponse(
        as_json() if format == "json" else as_csv(),
        media_type="application/json" if format == "json" else "text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="aegis-audit-{stamp}.{format}"',
        },
    )


_MAX_STREAMS = 30
_streams = 0


@router.get("/audit/stream", tags=["Audit"])
async def stream_audit(
    request: Request, person: Auditor, svc: Svc, after: int | None = None
) -> StreamingResponse:
    """New records as they come (server-sent events). The connection ends when you sign out."""
    if _streams >= _MAX_STREAMS:
        raise TooManyRequestsError("Too many live views are open.")
    last_seen = request.headers.get("last-event-id", "")
    start = int(last_seen) if last_seen.isdigit() else after
    token = request.cookies.get(cookie_name(svc.settings))
    return StreamingResponse(
        _follow(svc, token, start),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


async def _follow(svc: Services, token: str | None, start: int | None) -> AsyncIterator[str]:
    global _streams
    _streams += 1
    try:
        last = start if start is not None else await anyio.to_thread.run_sync(_newest, svc)
        yield f"retry: 3000\nid: {last}\nevent: ready\ndata: {{}}\n\n"
        quiet = 0
        while True:
            items, signed_in = await anyio.to_thread.run_sync(_read_new, svc, token, last)
            if not signed_in:
                yield "event: signed_out\ndata: {}\n\n"
                return
            for seq, data in items:
                last = seq
                yield f"id: {seq}\nevent: audit\ndata: {data}\n\n"
            quiet = 0 if items else quiet + 1
            if quiet >= 15:
                quiet = 0
                yield ": still here\n\n"
            await anyio.sleep(1)
    finally:
        _streams -= 1


def _newest(svc: Services) -> int:
    with svc.db.begin() as session:
        return session.scalar(select(AuditEvent.seq).order_by(AuditEvent.seq.desc()).limit(1)) or 0


def _read_new(svc: Services, token: str | None, last: int) -> tuple[list[tuple[int, str]], bool]:
    with svc.db.begin() as session:
        found = auth.find_session(session, token, idle_minutes=svc.settings.session_idle_minutes)
        if found is None:
            return [], False
        rows = session.scalars(
            select(AuditEvent).where(AuditEvent.seq > last).order_by(AuditEvent.seq).limit(100)
        ).all()
        return [
            (r.seq, s.AuditEventOut.model_validate(views.audit_event(r)).model_dump_json())
            for r in rows
        ], True


# --- Costs


@router.get("/costs", tags=["Costs"])
def cost_summary(
    person: Auditor, svc: Svc, demo: bool = False, days: int = Query(default=30, ge=1, le=90)
) -> s.CostSummaryOut:
    """Estimated costs from token counts, and confirmed costs from the bills that you recorded."""
    with svc.db.begin() as session:
        return s.CostSummaryOut.model_validate(reports.costs(session, demo=demo, days=days))


def _budgets(session: Session, rows: list[Budget], *, demo: bool) -> list[s.BudgetOut]:
    names = views.agent_names(session, [b.target for b in rows if b.scope in ("AGENT", "SESSION")])
    now = utcnow()
    out = []
    for row in rows:
        label = {"ALL": "Everything", "SESSION": "Every session"}.get(row.scope, row.target or "")
        out.append(
            s.BudgetOut.model_validate(
                {
                    **views.columns(row),
                    "target_label": names.get(row.target, label),
                    "spent_usd": costs.spent(session, row, is_demo=demo, now=now),
                }
            )
        )
    return out


@router.get("/costs/budgets", tags=["Costs"])
def list_budgets(person: Auditor, svc: Svc, demo: bool = False) -> list[s.BudgetOut]:
    with svc.db.begin() as session:
        rows = list(session.scalars(select(Budget).order_by(Budget.name)))
        return _budgets(session, rows, demo=demo)


@router.post("/costs/budgets", tags=["Costs"], status_code=201)
def create_budget(body: s.BudgetIn, person: Admin, svc: Svc) -> s.BudgetOut:
    """Set a spending limit. AEGIS checks it before each model call, with the worst-case price."""
    with svc.db.begin() as session:
        row = budgets.save(session, svc.audit, person.actor, body.model_dump(), None)
        return _budgets(session, [row], demo=False)[0]


@router.put("/costs/budgets/{budget_id}", tags=["Costs"])
def change_budget(budget_id: str, body: s.BudgetIn, person: Admin, svc: Svc) -> s.BudgetOut:
    with svc.db.begin() as session:
        row = budgets.save(session, svc.audit, person.actor, body.model_dump(), budget_id)
        return _budgets(session, [row], demo=False)[0]


@router.get("/costs/bills", tags=["Costs"])
def list_bills(person: Auditor, svc: Svc) -> list[s.BillOut]:
    with svc.db.begin() as session:
        rows = session.scalars(
            select(ProviderBill).order_by(ProviderBill.period_end.desc()).limit(200)
        )
        return [s.BillOut.model_validate(r) for r in rows]


@router.post("/costs/bills", tags=["Costs"], status_code=201)
def record_bill(body: s.BillIn, person: Admin, svc: Svc) -> s.BillOut:
    """Copy an amount from a real provider bill. These are the only confirmed costs in AEGIS."""
    with svc.db.begin() as session:
        row = budgets.add_bill(session, svc.audit, person.actor, **body.model_dump())
        return s.BillOut.model_validate(row)


# --- Emergency


@router.get("/emergency", tags=["Emergency"])
def emergency_state(person: Auditor, svc: Svc) -> s.EmergencyOut:
    with svc.db.begin() as session:
        state = session.get_one(SystemState, 1)
        users = views.user_names(session, [state.changed_by])
        numbers = reports.waiting(session)
    status = svc.maintenance.executor_status
    return s.EmergencyOut.model_validate(
        {
            **views.columns(state),
            "changed_by": users.get(state.changed_by),
            "executor_reachable": status is not None,
            "executor_halted": status["halted"] if status else None,
            **numbers,
        }
    )


@router.post("/emergency/stop", tags=["Emergency"])
def emergency_stop(body: s.ReasonIn, person: Operator, svc: Svc) -> s.StopReportOut:
    """Stop all supervised work now. No AI model takes part in this."""
    report = svc.emergency.stop(person.actor, body.reason)
    svc.maintenance.refresh()
    return s.StopReportOut.model_validate(report.as_dict())


@router.post("/emergency/release", tags=["Emergency"])
def emergency_release(body: s.ReleaseIn, person: Admin, svc: Svc) -> s.ReleaseOut:
    """Let the agents work again. This needs the password of an administrator."""
    confirm_password(svc, person.user, body.password)
    done = svc.emergency.release(person.actor, body.reason)
    svc.maintenance.refresh()
    return s.ReleaseOut.model_validate(done)
