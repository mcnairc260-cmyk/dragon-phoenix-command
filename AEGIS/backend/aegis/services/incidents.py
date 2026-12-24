"""Security incidents: things that a person must look at."""

from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.orm import Session

from aegis.core.detection import Detector, Finding, Severity
from aegis.core.redaction import redact_text, shorten
from aegis.db.models import Agent, Incident, utcnow
from aegis.errors import NotFoundError
from aegis.services.audit import SYSTEM, Actor, AuditLog

TITLES = {
    Detector.PROMPT_INJECTION: "Text that looks like a hidden instruction",
    Detector.PRIVILEGE_ESCALATION: "Attempt to get more rights",
    Detector.SUSPICIOUS_PATH: "Suspicious file path",
    Detector.SECRET_EXPOSURE: "Attempt to send a secret out",
    Detector.SECRET_IN_CONTENT: "Secret in the content of an action",
    Detector.UNAUTHORIZED_DESTINATION: "Request to a destination that is not allowed",
    Detector.REPEATED_BYPASS: "Repeated blocked attempts",
    Detector.UNEXPECTED_TOOL: "Use of an unexpected tool",
    Detector.ABNORMAL_SPENDING: "Unusual spending",
    Detector.EXECUTION_LOOP: "The same action again and again",
    Detector.UNAUTHORIZED_DEPLOYMENT: "Deployment without permission",
    Detector.SUPERVISION_TAMPERING: "Attempt to change or stop AEGIS",
    Detector.OBFUSCATED_INPUT: "Hidden or encoded input",
    Detector.MCP_TOOLS_CHANGED: "An MCP server changed its tools",
}
OPEN = ("OPEN", "INVESTIGATING")


def report(
    session: Session,
    audit: AuditLog,
    *,
    kind: str,
    severity: Severity,
    title: str,
    summary: str,
    agent: Agent | None,
    session_id: str | None = None,
    action_id: str | None = None,
) -> Incident:
    """Open an incident, or count one more time when the same one is still open."""
    summary = shorten(redact_text(summary), 1000)
    existing = session.scalar(
        select(Incident)
        .where(
            Incident.kind == kind,
            Incident.agent_id == (agent.id if agent else None),
            Incident.status.in_(OPEN),
        )
        .order_by(Incident.last_seen_at.desc())
        .limit(1)
        .with_for_update()
    )
    if existing is not None:
        existing.count += 1
        existing.last_seen_at = utcnow()
        existing.summary = summary
        existing.action_id = action_id or existing.action_id
        existing.session_id = session_id or existing.session_id
        if severity.rank > Severity(existing.severity).rank:
            existing.severity = severity.value
        return existing
    incident = Incident(
        kind=kind,
        severity=severity.value,
        title=title,
        summary=summary,
        agent_id=agent.id if agent else None,
        session_id=session_id,
        action_id=action_id,
        is_demo=agent.is_demo if agent else False,
    )
    session.add(incident)
    session.flush()
    audit.append(
        session,
        "incident.opened",
        SYSTEM,
        agent_id=incident.agent_id,
        session_id=session_id,
        action_id=action_id,
        status=incident.status,
        details={
            "incident_id": incident.id,
            "kind": kind,
            "severity": severity.value,
            "title": title,
        },
        is_demo=incident.is_demo,
    )
    return incident


def from_findings(
    session: Session,
    audit: AuditLog,
    findings: Iterable[Finding],
    agent: Agent,
    session_id: str | None,
    action_id: str,
) -> None:
    for finding in findings:
        if finding.severity.rank >= Severity.MEDIUM.rank:
            report(
                session,
                audit,
                kind=finding.detector.value,
                severity=finding.severity,
                title=TITLES[finding.detector],
                summary=f"{finding.message} {finding.evidence}".strip(),
                agent=agent,
                session_id=session_id,
                action_id=action_id,
            )


def update(
    session: Session, audit: AuditLog, actor: Actor, incident_id: str, *, status: str, note: str
) -> Incident:
    incident = session.scalar(select(Incident).where(Incident.id == incident_id).with_for_update())
    if incident is None:
        raise NotFoundError("This incident does not exist.")
    before = incident.status
    incident.status, incident.note = status, note
    incident.handled_by, incident.handled_at = actor.id, utcnow()
    session.flush()
    audit.append(
        session,
        "incident.updated",
        actor,
        agent_id=incident.agent_id,
        status=status,
        details={"incident_id": incident.id, "before": before, "note": note},
        is_demo=incident.is_demo,
    )
    return incident
