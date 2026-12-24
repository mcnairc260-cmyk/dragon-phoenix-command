"""Database connection and locks."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from hashlib import sha256

from sqlalchemy import Engine, create_engine, text
from sqlalchemy.orm import Session, sessionmaker

# Locks are always taken in this order, so two requests can never wait for each other forever:
# stop lock -> agent lock -> table rows -> audit lock.
_STOP_LOCK = 0x4145474900000001
_AUDIT_LOCK = 0x4145474900000002


class Database:
    def __init__(self, url: str, *, pool_size: int = 10, max_overflow: int = 60) -> None:
        self.engine: Engine = create_engine(
            url,
            pool_size=pool_size,
            max_overflow=max_overflow,
            pool_timeout=10,
            pool_pre_ping=True,
            connect_args={"connect_timeout": 5, "options": "-c timezone=UTC -c lock_timeout=20000"},
        )
        self._make = sessionmaker(self.engine, expire_on_commit=False)

    @contextmanager
    def begin(self) -> Iterator[Session]:
        """A transaction: everything is saved, or nothing is."""
        with self._make.begin() as session:
            yield session

    def close(self) -> None:
        self.engine.dispose()


def lock_running(session: Session) -> None:
    """Hold off an emergency stop until this short transaction ends.

    The lock is shared, so normal requests do not wait for each other. PostgreSQL queues these locks
    fairly: once a stop waits, new requests wait behind it.
    """
    session.execute(text("SELECT pg_advisory_xact_lock_shared(:k)"), {"k": _STOP_LOCK})


def lock_stop(session: Session) -> None:
    session.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _STOP_LOCK})


def lock_agent(session: Session, agent_id: str) -> None:
    """One request of an agent at a time, so that limits are counted exactly."""
    key = int.from_bytes(sha256(f"agent:{agent_id}".encode()).digest()[:8], "big", signed=True)
    session.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": key})


def lock_audit(session: Session) -> None:
    session.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _AUDIT_LOCK})
