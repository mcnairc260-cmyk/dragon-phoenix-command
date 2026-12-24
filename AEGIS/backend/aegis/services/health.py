"""The state of each part of AEGIS."""

from __future__ import annotations

import time
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from aegis import __version__
from aegis.db.session import Database
from aegis.services.maintenance import Maintenance


def check(db: Database, maintenance: Maintenance) -> dict[str, Any]:
    parts: list[dict[str, Any]] = []

    def add(name: str, ok: bool, message: str) -> None:
        parts.append({"name": name, "ok": ok, "message": message})

    try:
        with db.begin() as session:
            session.execute(text("SELECT 1"))
        add("Database", True, "Answers.")
    except SQLAlchemyError:
        add("Database", False, "Does not answer.")
    status = maintenance.executor_status
    if status is None:
        add("Executor", False, "Does not answer. AEGIS blocks every action.")
        add("Sandbox", False, "Unknown: the executor does not answer.")
    else:
        add("Executor", True, "Stopped by the emergency stop." if status["halted"] else "Answers.")
        add(
            "Sandbox",
            bool(status["sandbox_ok"]),
            str(status["sandbox_problem"] or "Containers can start."),
        )
    late = maintenance.last_run is None or time.time() - maintenance.last_run > 120
    if maintenance.problems:
        names = ", ".join(sorted(maintenance.problems))
        add("Background work", False, f"These steps fail: {names}.")
    else:
        add("Background work", not late, "Late." if late else "Runs.")
    return {"ok": all(p["ok"] for p in parts), "version": __version__, "parts": parts}
