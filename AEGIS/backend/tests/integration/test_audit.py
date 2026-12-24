"""The audit log: complete, readable, and any change shows."""

from __future__ import annotations

import csv
import io
import json
from typing import Any

import psycopg
import pytest

from aegis.core.signing import PURPOSE_AUDIT, verify

from .control import ControlRig
from .postgres import AUDIT_KEY

OPEN = "ALTER TABLE audit_events DISABLE TRIGGER ALL; "


@pytest.fixture
def filled(control: ControlRig) -> ControlRig:
    agent = control.agent()
    agent.act("file.write", {"path": "a.txt", "content": "x"}, expect=200)
    agent.act("file.read", {"path": "../x"}, expect=403)
    agent.act("file.write", {"path": "config/a", "content": "x"}, expect=202)
    assert control.auditor.get("/audit/verify")["ok"] is True
    return control


def kinds(control: ControlRig) -> set[str]:
    report = control.auditor.get("/audit/verify")
    assert report["ok"] is False
    return {p["kind"] for p in report["problems"]}


class TestTampering:
    @pytest.mark.parametrize(
        ("attack", "kind"),
        [
            ("UPDATE audit_events SET payload = replace(payload, 'DENY', 'ALLOW')", "CHANGED"),
            (
                "UPDATE audit_events SET decision = 'ALLOW' WHERE decision = 'DENY'",
                "COLUMN_CHANGED",
            ),
            ("UPDATE audit_events SET occurred_at = now() WHERE seq = 5", "COLUMN_CHANGED"),
            ("UPDATE audit_events SET hash = repeat('a', 64) WHERE seq = 5", "CHANGED"),
            ("DELETE FROM audit_events WHERE seq = 6", "MISSING"),
            ("DELETE FROM audit_events WHERE seq < 4", "MISSING"),
            (
                "UPDATE audit_events SET seq = -1 WHERE seq = 5;"
                "UPDATE audit_events SET seq = 5 WHERE seq = 6;"
                "UPDATE audit_events SET seq = 6 WHERE seq = -1",
                "LINK_BROKEN",
            ),
        ],
    )
    def test_a_change_shows(self, filled: ControlRig, attack: str, kind: str) -> None:
        filled.sql(OPEN + attack)
        assert kind in kinds(filled)

    def test_a_cut_off_end_shows_with_the_anchor(self, filled: ControlRig) -> None:
        filled.svc.maintenance.run_once()
        filled.sql(OPEN + "DELETE FROM audit_events WHERE seq > 10")
        assert "TAIL_MISSING" in kinds(filled)

    def test_a_new_chain_from_somebody_without_the_key(self, filled: ControlRig) -> None:
        """The attacker recalculates all hashes, but with the wrong key."""
        from aegis.core.signing import sign

        filled.sql(OPEN)
        prev = "0" * 64
        rows = filled.sql("SELECT seq, payload FROM audit_events ORDER BY seq")
        for seq, payload in rows:
            text = payload.replace("DENY", "ALLOW")
            made = sign(
                b"wrong-key" * 4, PURPOSE_AUDIT, {"seq": seq, "prev": prev, "payload": text}
            )
            filled.sql(
                "UPDATE audit_events SET payload = %s, prev_hash = %s, hash = %s WHERE seq = %s",
                text, prev, made, seq,
            )  # fmt: skip
            prev = made
        assert "CHANGED" in kinds(filled)


class TestRights:
    """The database account of the control plane has no right to change history."""

    @pytest.mark.parametrize(
        "sql",
        [
            "UPDATE audit_events SET payload = '{}'",
            "DELETE FROM audit_events",
            "TRUNCATE audit_events",
            "DROP TABLE audit_events",
            "ALTER TABLE audit_events DISABLE TRIGGER ALL",
            "UPDATE policy_versions SET document = '{}'",
            "DELETE FROM policy_versions",
            "DELETE FROM actions",
            "DELETE FROM agents",
            "DELETE FROM approvals",
            "DELETE FROM incidents",
            "CREATE TABLE x (a int)",
        ],
    )
    def test_the_app_role_cannot(self, control: ControlRig, sql: str) -> None:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            control.sql(sql, user="aegis_app")

    @pytest.mark.parametrize("sql", ["UPDATE audit_events SET seq = seq", "TRUNCATE audit_events"])
    def test_even_the_owner_meets_the_trigger(self, control: ControlRig, sql: str) -> None:
        with pytest.raises(psycopg.errors.InsufficientPrivilege, match="only accepts new rows"):
            control.sql(sql, user="aegis_owner")

    def test_no_route_changes_the_log(self, control: ControlRig) -> None:
        paths = control.app.openapi()["paths"]
        found = {m for path, item in paths.items() if "/audit" in path for m in item}
        assert found == {"get"}


class TestReading:
    def test_every_required_field_is_there(self, filled: ControlRig) -> None:
        event = filled.auditor.get("/audit", decision="DENY")["items"][0]
        for name in (
            "id", "occurred_at", "agent_id", "correlation_id", "action_type", "resource",
            "decision", "risk_level", "status",
        ):  # fmt: skip
            assert event[name], name
        assert event["payload"]["policy_versions"]
        assert event["payload"]["params"]
        assert event["occurred_at"].endswith(("Z", "+00:00"))

    def test_search_and_pages(self, filled: ControlRig) -> None:
        everything = filled.auditor.get("/audit", limit=200)["items"]
        seen: list[int] = []
        before: int | None = None
        while True:
            query: dict[str, Any] = {"limit": 7}
            if before is not None:
                query["before"] = before
            page = filled.auditor.get("/audit", **query)
            seen += [e["seq"] for e in page["items"]]
            before = page["next"]
            if before is None:
                break
        assert seen == [e["seq"] for e in everything]
        assert filled.auditor.get("/audit", text="config/a")["items"]
        assert filled.auditor.get("/audit", text="%")["items"] == [], "no wildcards from outside"
        group = filled.auditor.get("/audit", event_type="approval.")["items"]
        assert {e["event_type"] for e in group} == {"approval.requested"}

    def test_the_json_export_can_be_checked_by_somebody_else(self, filled: ControlRig) -> None:
        rows = filled.auditor.get("/audit/export", format="json")
        assert len(rows) > 10
        prev = "0" * 64
        for row in rows:
            body = {"seq": row["seq"], "prev": prev, "payload": row["payload"]}
            assert row["prev_hash"] == prev
            assert verify(AUDIT_KEY.encode(), PURPOSE_AUDIT, body, row["hash"])
            prev = row["hash"]
            assert json.loads(row["payload"])["event_type"] == row["event_type"]

    def test_the_csv_export_is_safe_for_spreadsheets(self, control: ControlRig) -> None:
        agent = control.agent(name="=HYPERLINK(1)")
        agent.act("file.list", {})
        text = control.auditor.get("/audit/export", format="csv")
        rows = list(csv.DictReader(io.StringIO(text)))
        actors = {r["actor"] for r in rows}
        assert "'=HYPERLINK(1)" in actors
        assert not any(cell.startswith(("=", "+", "@")) for r in rows for cell in r.values())

    def test_an_export_is_recorded(self, control: ControlRig) -> None:
        control.auditor.get("/audit/export", format="csv")
        assert control.events("audit.exported")[0]["actor"] == "otto"
