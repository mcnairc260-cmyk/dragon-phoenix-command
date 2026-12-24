"""The audit log: a chain of signed records.

Each record holds the hash of the record before it. A change to an old record breaks the chain from
that point, and the check shows where. The hashes use a secret key, so a person who can only write
to the database cannot repair the chain.

Limits: somebody with the key and full database rights can write a new chain. The anchor file on
another disk makes that harder. Real proof needs an anchor on a system that this person does not
control. See docs/SECURITY_LIMITATIONS.md.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import event, select
from sqlalchemy.orm import Session

from aegis.core.canonical import canonical_text
from aegis.core.redaction import redact_text, sanitize, shorten
from aegis.core.signing import PURPOSE_AUDIT, PURPOSE_AUDIT_ANCHOR, sign, verify
from aegis.db.models import AuditEvent, new_id, utcnow
from aegis.db.session import lock_audit

FIRST_LINK = "0" * 64
MAX_PROBLEMS = 50
_WAITING = "aegis_audit_records"


@dataclass(frozen=True)
class Actor:
    kind: str
    """USER, AGENT or SYSTEM"""
    name: str
    id: str | None = None


SYSTEM = Actor("SYSTEM", "aegis")


@dataclass
class ChainReport:
    ok: bool = True
    checked: int = 0
    last_seq: int = 0
    last_hash: str = FIRST_LINK
    anchors_checked: int = 0
    problems: list[dict[str, Any]] = field(default_factory=list)

    def add(self, seq: int, kind: str, message: str) -> None:
        self.ok = False
        if len(self.problems) < MAX_PROBLEMS:
            self.problems.append({"seq": seq, "kind": kind, "message": message})


# These columns are copies of payload fields. The check compares them.
_COPIES = (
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
)


class AuditLog:
    def __init__(self, key: bytes, anchor_file: Path | None = None) -> None:
        self._key = key
        self._anchor_file = anchor_file

    def append(
        self,
        session: Session,
        event_type: str,
        actor: Actor,
        *,
        agent_id: str | None = None,
        session_id: str | None = None,
        correlation_id: str | None = None,
        action_id: str | None = None,
        action_type: str | None = None,
        resource: str | None = None,
        decision: str | None = None,
        reason_codes: list[str] | None = None,
        risk_score: int | None = None,
        risk_level: str | None = None,
        status: str | None = None,
        policy_versions: list[str] | None = None,
        params: Mapping[str, Any] | None = None,
        error: str | None = None,
        details: Mapping[str, Any] | None = None,
        is_demo: bool = False,
    ) -> None:
        """Add one record. The record is saved together with the change that it describes.

        The record waits until the end of the transaction. All writers share one lock for the
        chain. When everybody takes it last, two transactions can never wait for each other, and
        the chain is locked only for a very short time.
        """
        payload = {
            "event_type": event_type,
            "actor_type": actor.kind,
            "actor": redact_text(shorten(actor.name, 100)),
            "actor_id": actor.id,
            "agent_id": agent_id,
            "session_id": session_id,
            "correlation_id": correlation_id,
            "action_id": action_id,
            "action_type": action_type,
            "resource": shorten(redact_text(resource), 1000) if resource is not None else None,
            "decision": decision,
            "reason_codes": reason_codes or [],
            "risk_score": risk_score,
            "risk_level": risk_level,
            "status": status,
            "policy_versions": policy_versions or [],
            "params": sanitize(params) if params is not None else None,
            "error": shorten(redact_text(error), 1000) if error else None,
            "details": sanitize(details, max_text=1000) if details else {},
            "is_demo": is_demo,
        }
        waiting = session.info.get(_WAITING)
        if waiting is None:
            waiting = session.info[_WAITING] = []
            event.listen(session, "before_commit", self._write)
        waiting.append(payload)

    def _write(self, session: Session) -> None:
        """Link the waiting records to the chain. SQLAlchemy calls this just before the commit."""
        waiting: list[dict[str, Any]] = session.info[_WAITING]
        if not waiting:
            return
        session.flush()  # All other row locks come first.
        lock_audit(session)
        last = session.execute(
            select(AuditEvent.seq, AuditEvent.hash).order_by(AuditEvent.seq.desc()).limit(1)
        ).first()
        seq, prev_hash = (last.seq, last.hash) if last else (0, FIRST_LINK)
        now = utcnow()
        for body in waiting:
            seq += 1
            payload = {"seq": seq, "id": new_id(), "time": now.isoformat(), **body}
            text = canonical_text(payload)
            row = AuditEvent(
                seq=seq,
                id=payload["id"],
                occurred_at=now,
                payload=text,
                prev_hash=prev_hash,
                hash=self._link(seq, prev_hash, text),
                **{name: payload[name] for name in _COPIES},
            )
            session.add(row)
            prev_hash = row.hash
        waiting.clear()

    def _link(self, seq: int, prev_hash: str, payload: str) -> str:
        return sign(self._key, PURPOSE_AUDIT, {"seq": seq, "prev": prev_hash, "payload": payload})

    def _link_is_valid(self, row: AuditEvent) -> bool:
        body = {"seq": row.seq, "prev": row.prev_hash, "payload": row.payload}
        return verify(self._key, PURPOSE_AUDIT, body, row.hash)

    def check(self, session: Session) -> ChainReport:
        """Check every record from the first to the last."""
        anchors = self._read_anchors()
        report = ChainReport()
        prev_hash, expected = FIRST_LINK, 1
        rows = session.scalars(
            select(AuditEvent).order_by(AuditEvent.seq).execution_options(yield_per=1000)
        )
        for row in rows:
            if row.seq != expected:
                report.add(expected, "MISSING", f"Records {expected} to {row.seq - 1} are missing.")
            elif row.prev_hash != prev_hash:
                report.add(row.seq, "LINK_BROKEN", "The link to the record before is wrong.")
            if not self._link_is_valid(row):
                report.add(row.seq, "CHANGED", "The record does not match its signature.")
            elif different := self._different_copies(row):
                names = ", ".join(different)
                report.add(row.seq, "COLUMN_CHANGED", f"Search columns were changed: {names}.")
            anchor = anchors.pop(row.seq, None)
            if anchor is not None:
                report.anchors_checked += 1
                if anchor != row.hash:
                    report.add(row.seq, "ANCHOR_MISMATCH", "The anchor file has another hash.")
            prev_hash, expected = row.hash, row.seq + 1
            report.checked += 1
            session.expunge(row)
        report.last_seq, report.last_hash = expected - 1, prev_hash
        for seq in sorted(anchors):
            report.add(seq, "TAIL_MISSING", "The anchor file knows a record that is gone.")
        return report

    @staticmethod
    def _different_copies(row: AuditEvent) -> list[str]:
        payload = json.loads(row.payload)
        different = [name for name in _COPIES if getattr(row, name) != payload.get(name)]
        if row.id != payload.get("id") or row.seq != payload.get("seq"):
            different.append("id")
        if row.occurred_at != datetime.fromisoformat(payload["time"]):
            different.append("occurred_at")
        return different

    # --- Anchors: the newest hash, written to a file on another disk

    def write_anchor(self, session: Session) -> int | None:
        """Write the newest hash to the anchor file. Return its number, or None."""
        if self._anchor_file is None:
            return None
        last = session.execute(
            select(AuditEvent.seq, AuditEvent.hash).order_by(AuditEvent.seq.desc()).limit(1)
        ).first()
        if last is None:
            return None
        known = self._last_anchor()
        if known is not None and known >= last.seq:
            return known
        body = {"seq": last.seq, "hash": last.hash, "time": utcnow().isoformat()}
        line = canonical_text({**body, "signature": sign(self._key, PURPOSE_AUDIT_ANCHOR, body)})
        self._anchor_file.parent.mkdir(parents=True, exist_ok=True)
        with self._anchor_file.open("a", encoding="utf-8") as file:
            file.write(line + "\n")
            file.flush()
            os.fsync(file.fileno())
        return int(last.seq)

    def _last_anchor(self) -> int | None:
        anchors = self._read_anchors()
        return max(anchors) if anchors else None

    def _read_anchors(self) -> dict[int, str]:
        if self._anchor_file is None or not self._anchor_file.exists():
            return {}
        out: dict[int, str] = {}
        for line in self._anchor_file.read_text(encoding="utf-8").splitlines():
            try:
                item = json.loads(line)
                signature = item.pop("signature")
                if verify(self._key, PURPOSE_AUDIT_ANCHOR, item, signature):
                    out[int(item["seq"])] = str(item["hash"])
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
        return out
