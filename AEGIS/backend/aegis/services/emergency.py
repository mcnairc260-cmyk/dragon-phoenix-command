"""The emergency stop.

The stop does not ask any AI model. It works in three steps:

1. Tell the executor to stop everything. This works also when the database is down.
2. Write the stop in the database: block new actions, cancel open approvals, and give the stop a
   new number (the epoch).
3. Tell the executor the new number. From then on it refuses every older permit.

AEGIS can stop what still runs. It cannot take back what is already done, for example a request
that another server has already answered.
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from aegis.db.models import Action, SystemState, utcnow
from aegis.db.session import Database, lock_stop
from aegis.errors import AegisError, ConflictError
from aegis.services import approval_records
from aegis.services.audit import SYSTEM, Actor, AuditLog
from aegis.services.executor_client import (
    ExecutorClient,
    ExecutorNotReachedError,
    ExecutorUncertainError,
)

log = logging.getLogger("aegis.emergency")

_ORDER_FAILED = (ExecutorNotReachedError, ExecutorUncertainError, AegisError)


@dataclass
class StopReport:
    """What the stop did, and what it could not do."""

    database_ok: bool = False
    executor_ok: bool = False
    executor_problem: str | None = None
    actions_cancelled: int = 0
    containers_stopped: int = 0
    containers_left: int = 0
    approvals_cancelled: int = 0
    actions_running: int = 0
    epoch: int | None = None

    @property
    def complete(self) -> bool:
        return self.database_ok and self.executor_ok and self.containers_left == 0

    def as_dict(self) -> dict[str, Any]:
        return {**asdict(self), "complete": self.complete}


class Emergency:
    def __init__(self, db: Database, audit: AuditLog, executor: ExecutorClient) -> None:
        self._db = db
        self._audit = audit
        self._executor = executor

    def _halt(self, report: StopReport, epoch: int | None, reason: str) -> None:
        try:
            done = self._executor.control("halt", epoch=epoch, reason=reason[:500])
        except _ORDER_FAILED as exc:
            log.error("the stop order did not work: %s", exc)
            report.executor_ok, report.executor_problem = False, str(exc)
            return
        report.executor_ok, report.executor_problem = True, None
        report.actions_cancelled += int(done["cancelled"])
        report.containers_stopped += int(done["containers_stopped"])
        report.containers_left = int(done["containers_left"])

    def stop(self, actor: Actor, reason: str) -> StopReport:
        report = StopReport()
        self._halt(report, None, reason)
        try:
            with self._db.begin() as session:
                report.epoch, report.approvals_cancelled = self._save_stop(
                    session, actor, reason, "emergency.stop", report
                )
                report.actions_running = (
                    session.scalar(select(func.count()).where(Action.status == "EXECUTING")) or 0
                )
            report.database_ok = True
        except SQLAlchemyError as exc:
            log.error("the stop is not in the database: %s", type(exc).__name__)
            # Say it again. An order to continue can have been on its way during the first one.
            self._halt(report, None, reason)
            return report
        self._halt(report, report.epoch, reason)
        return report

    def _save_stop(
        self,
        session: Session,
        actor: Actor,
        reason: str,
        event: str,
        report: StopReport | None = None,
        at_least: int = 0,
    ) -> tuple[int, int]:
        lock_stop(session)
        state = session.get_one(SystemState, 1, populate_existing=True, with_for_update=True)
        state.stopped, state.reason = True, reason
        state.epoch = max(state.epoch, at_least) + 1
        state.changed_by, state.changed_at = actor.id if actor.kind == "USER" else None, utcnow()
        cancelled = approval_records.cancel(session, self._audit, actor, note="Emergency stop")
        self._audit.append(
            session,
            event,
            actor,
            status="STOPPED",
            details={
                "reason": reason,
                "epoch": state.epoch,
                "approvals_cancelled": cancelled,
                "executor_ok": report.executor_ok if report else True,
                "executor_problem": report.executor_problem if report else None,
                "actions_cancelled": report.actions_cancelled if report else 0,
            },
        )
        return state.epoch, cancelled

    def release(self, actor: Actor, reason: str) -> dict[str, Any]:
        """Turn the stop off. The route checks before this that the person is an administrator."""
        with self._db.begin() as session:
            lock_stop(session)
            state = session.get_one(SystemState, 1, populate_existing=True, with_for_update=True)
            if not state.stopped:
                raise ConflictError("The emergency stop is not on.")
            state.stopped, state.reason, state.epoch = False, reason, state.epoch + 1
            state.changed_by, state.changed_at = actor.id, utcnow()
            self._audit.append(
                session,
                "emergency.release",
                actor,
                status="RUNNING",
                details={"reason": reason, "epoch": state.epoch},
            )
            epoch = state.epoch
        try:
            self._executor.control("resume", epoch=epoch)
        except _ORDER_FAILED as exc:
            # The executor stays stopped. The maintenance loop sends the order again.
            return {"executor_ok": False, "executor_problem": str(exc), "epoch": epoch}
        return {"executor_ok": True, "executor_problem": None, "epoch": epoch}

    def reconcile(self) -> dict[str, Any] | None:
        """Make the database and the executor agree. In doubt, both are stopped.

        Return the status of the executor, or None when it does not answer.
        """
        try:
            status = self._executor.control("status", timeout=10)
        except _ORDER_FAILED:
            return None
        with self._db.begin() as session:
            state = session.get_one(SystemState, 1)
            stopped, epoch, reason = state.stopped, state.epoch, state.reason
        halted, their_epoch = bool(status["halted"]), int(status["epoch"])
        if stopped and (not halted or status["direct"]):
            self._executor.control("halt", epoch=epoch, reason=reason[:500])
        elif halted and not stopped:
            if not status["direct"] and their_epoch < epoch:
                # The order to continue got lost.
                self._executor.control("resume", epoch=epoch)
            else:
                # Somebody stopped the executor directly. Take the stop over.
                why = f"Stopped at the executor: {status['reason'] or 'no reason given'}"
                with self._db.begin() as session:
                    lock_stop(session)
                    state = session.get_one(SystemState, 1, populate_existing=True)
                    if state.stopped:
                        # A person pressed the stop at this moment. Their own steps do the rest.
                        return status
                    new, _ = self._save_stop(
                        session, SYSTEM, why, "emergency.stop_taken_over", at_least=their_epoch
                    )
                self._executor.control("halt", epoch=new, reason=why[:500])
        elif not halted and their_epoch > epoch:
            # The database is older than the executor, for example after a restore from a backup.
            with self._db.begin() as session:
                lock_stop(session)
                state = session.get_one(SystemState, 1, populate_existing=True)
                if not state.stopped and state.epoch < their_epoch:
                    state.epoch = their_epoch
                    self._audit.append(
                        session,
                        "emergency.epoch_raised",
                        SYSTEM,
                        details={"before": epoch, "after": their_epoch},
                    )
        return status
