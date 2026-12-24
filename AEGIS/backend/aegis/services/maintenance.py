"""Work that repeats: end old requests, delete old data, and keep the stop switch in agreement."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from datetime import timedelta
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from aegis.db.models import Action, ActionOutput, UserSession, utcnow
from aegis.db.session import Database
from aegis.services import agent_sessions, approval_records, costs
from aegis.services.audit import SYSTEM, AuditLog
from aegis.services.emergency import Emergency

log = logging.getLogger("aegis.maintenance")


class Maintenance:
    def __init__(
        self, db: Database, audit: AuditLog, emergency: Emergency, *, seconds: float = 15
    ) -> None:
        self._db = db
        self._audit = audit
        self._emergency = emergency
        self._seconds = seconds
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.executor_status: dict[str, Any] | None = None
        self.last_run: float | None = None
        self.problems: dict[str, str] = {}

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="aegis-maintenance", daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=20)

    def _loop(self) -> None:
        while not self._stop.is_set():
            self.run_once()
            self._stop.wait(self._seconds)

    def run_once(self) -> None:
        """Do every step. One broken step does not hold back the others."""
        self._step("executor", self._sync_executor)
        for name, work in (
            ("approvals", self._expire),
            ("stuck_actions", self._close_stuck),
            ("old_data", self._delete_old),
            ("anchor", self._anchor),
        ):
            self._step(name, lambda work=work: self._in_transaction(work))  # type: ignore[misc]
        self.last_run = time.time()

    def _step(self, name: str, work: Callable[[], None]) -> None:
        try:
            work()
            self.problems.pop(name, None)
        except Exception as exc:
            self.problems[name] = type(exc).__name__
            log.exception("the maintenance step %s failed", name)

    def _in_transaction(self, work: Callable[[Session], None]) -> None:
        with self._db.begin() as session:
            work(session)

    def refresh(self) -> None:
        """Look at the executor now, for example just after an emergency stop."""
        self._step("executor", self._sync_executor)

    def _sync_executor(self) -> None:
        self.executor_status = self._emergency.reconcile()

    def _expire(self, session: Session) -> None:
        approval_records.expire_due(session, self._audit)

    def _close_stuck(self, session: Session) -> None:
        """An action without a result after its last possible moment has an unknown result."""
        rows = session.scalars(
            select(Action)
            .where(Action.status == "EXECUTING", Action.deadline_at < utcnow())
            .with_for_update(skip_locked=True)
        ).all()
        for row in rows:
            row.status, row.finished_at, row.params = "UNKNOWN", utcnow(), None
            row.error_code = "RESULT_UNKNOWN"
            row.error_message = (
                "AEGIS got no result. The action may have run. Check before you repeat it."
            )
            costs.settle(session, row.id, None, None, started=True)
            session.flush()
            self._audit.append(
                session,
                "action.finished",
                SYSTEM,
                agent_id=row.agent_id,
                session_id=row.session_id,
                correlation_id=row.correlation_id,
                action_id=row.id,
                action_type=row.action_type,
                resource=row.resource,
                status=row.status,
                error=row.error_message,
                details={"error_code": row.error_code},
                is_demo=row.is_demo,
            )

    def _delete_old(self, session: Session) -> None:
        now = utcnow()
        session.execute(delete(ActionOutput).where(ActionOutput.expires_at < now))
        session.execute(delete(UserSession).where(UserSession.expires_at < now - timedelta(days=7)))
        agent_sessions.end_idle(session, self._audit)

    def _anchor(self, session: Session) -> None:
        self._audit.write_anchor(session)
