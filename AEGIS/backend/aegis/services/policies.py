"""Policies and their versions.

A saved version never changes. Each decision names the versions that it used, so a person can later
see exactly which rules applied.
"""

from __future__ import annotations

import json
from collections import OrderedDict
from threading import Lock
from typing import Any

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from aegis.core.canonical import canonical_text, content_hash
from aegis.core.defaults import BASELINE, BASELINE_NAME, TEMPLATES
from aegis.core.policy import Limits, LoadedPolicy, Outcome, PolicyDocument, Sensitivity
from aegis.db.models import Agent, AgentPolicy, Policy, PolicyVersion, utcnow
from aegis.errors import AegisError, ConflictError, NotFoundError
from aegis.services.audit import SYSTEM, Actor, AuditLog

_cache: OrderedDict[str, PolicyDocument] = OrderedDict()
_cache_lock = Lock()


def parse_document(data: Any) -> PolicyDocument:
    try:
        return PolicyDocument.model_validate(data)
    except ValidationError as exc:
        details = [
            {"field": ".".join(str(p) for p in e["loc"]), "message": e["msg"]}
            for e in exc.errors(include_url=False, include_input=False, include_context=False)
        ]
        raise AegisError(
            "The policy has mistakes. Nothing was saved.", code="POLICY_INVALID", details=details
        ) from exc


def warnings(document: PolicyDocument) -> list[str]:
    """Point at rules that are correct but often a mistake."""
    out: list[str] = []
    for rule in document.rules:
        if rule.effect is not Outcome.ALLOW or not rule.enabled:
            continue
        wide = any(r in ("**", "*") for r in rule.resources)
        if wide and any(
            a in ("*", "http.*", "http.request", "shell.*", "shell.exec") for a in rule.actions
        ):
            limited = rule.when.commands or rule.when.hosts or rule.when.any_argument
            if not limited:
                out.append(f"Rule {rule.id} allows every target. Name the targets if you can.")
        for resource in rule.resources:
            host = resource.split("://", 1)[1].split("/", 1)[0] if "://" in resource else ""
            if "**" in host or (host.endswith("*") and host != "*"):
                out.append(
                    f"Rule {rule.id}: {resource} also matches other host names. "
                    "Put a / after the host name."
                )
    return out


def _document(version: PolicyVersion) -> PolicyDocument:
    with _cache_lock:
        cached = _cache.get(version.id)
        if cached is not None:
            _cache.move_to_end(version.id)
            return cached
    data = json.loads(version.document)
    if content_hash(data) != version.content_hash:
        # Somebody changed the stored text. Do not guess: stop every decision that needs it.
        raise RuntimeError(f"policy version {version.id} does not match its hash")
    document = PolicyDocument.model_validate(data)
    with _cache_lock:
        _cache[version.id] = document
        while len(_cache) > 500:
            _cache.popitem(last=False)
    return document


def current_version(session: Session, policy: Policy) -> PolicyVersion:
    version = session.scalar(
        select(PolicyVersion).where(
            PolicyVersion.policy_id == policy.id, PolicyVersion.version == policy.current_version
        )
    )
    if version is None:
        raise RuntimeError(f"policy {policy.id} has no version {policy.current_version}")
    return version


def load(session: Session, policy: Policy) -> LoadedPolicy:
    version = current_version(session, policy)
    return LoadedPolicy(
        policy.id, policy.name, version.version, _document(version), policy.is_baseline
    )


def policies_for(session: Session, agent: Agent) -> list[LoadedPolicy]:
    """The baseline, the assigned policies, and the own limits of the agent."""
    rows = session.scalars(
        select(Policy)
        .outerjoin(
            AgentPolicy, (AgentPolicy.policy_id == Policy.id) & (AgentPolicy.agent_id == agent.id)
        )
        .where(Policy.status == "ACTIVE")
        .where(Policy.is_baseline | AgentPolicy.agent_id.is_not(None))
        .order_by(Policy.is_baseline.desc(), Policy.name)
    ).all()
    if not any(p.is_baseline for p in rows):
        raise RuntimeError("the baseline policy is missing")
    loaded = [load(session, p) for p in rows]
    limits = Limits.model_validate(agent.limits or {})
    if limits != Limits():
        own = PolicyDocument(limits=limits)
        # Marked as baseline, because limits can only restrict.
        loaded.append(LoadedPolicy(agent.id, "agent-limits", 1, own, baseline=True))
    return loaded


def get(session: Session, policy_id: str) -> Policy:
    policy = session.get(Policy, policy_id)
    if policy is None:
        raise NotFoundError("This policy does not exist.")
    return policy


def create(
    session: Session,
    audit: AuditLog,
    actor: Actor,
    *,
    name: str,
    description: str,
    document: PolicyDocument,
    comment: str = "",
    is_baseline: bool = False,
) -> Policy:
    if session.scalar(select(Policy.id).where(Policy.name == name)):
        raise ConflictError("A policy with this name exists already.")
    policy = Policy(name=name, description=description, is_baseline=is_baseline)
    session.add(policy)
    session.flush()
    _add_version(session, audit, actor, policy, 1, document, comment or "First version")
    return policy


def add_version(
    session: Session,
    audit: AuditLog,
    actor: Actor,
    policy_id: str,
    *,
    document: PolicyDocument,
    comment: str,
    based_on: int,
) -> Policy:
    policy = session.scalar(select(Policy).where(Policy.id == policy_id).with_for_update())
    if policy is None:
        raise NotFoundError("This policy does not exist.")
    if policy.status != "ACTIVE":
        raise ConflictError("This policy is archived.")
    if based_on != policy.current_version:
        raise ConflictError(
            f"Somebody saved version {policy.current_version} in the meantime. Load it first.",
            code="POLICY_VERSION_CONFLICT",
        )
    if content_hash(document.as_json()) == current_version(session, policy).content_hash:
        raise ConflictError("This version is the same as the current one.", code="NO_CHANGE")
    _add_version(session, audit, actor, policy, policy.current_version + 1, document, comment)
    return policy


def _add_version(
    session: Session,
    audit: AuditLog,
    actor: Actor,
    policy: Policy,
    number: int,
    document: PolicyDocument,
    comment: str,
) -> None:
    data = document.as_json()
    digest = content_hash(data)
    session.add(
        PolicyVersion(
            policy_id=policy.id,
            version=number,
            document=canonical_text(data),
            content_hash=digest,
            comment=comment,
            created_by=actor.id,
        )
    )
    policy.current_version = number
    session.flush()
    audit.append(
        session,
        "policy.version_saved",
        actor,
        resource=f"policy:{policy.name}",
        policy_versions=[f"{policy.name}@{number}"],
        details={"policy_id": policy.id, "content_hash": digest, "comment": comment},
    )


def archive(session: Session, audit: AuditLog, actor: Actor, policy_id: str) -> Policy:
    policy = get(session, policy_id)
    if policy.is_baseline:
        raise ConflictError("The baseline policy always applies. You can only change it.")
    if session.scalar(
        select(AgentPolicy.agent_id).where(AgentPolicy.policy_id == policy_id).limit(1)
    ):
        raise ConflictError("Agents still use this policy. Take it away from them first.")
    policy.status = "ARCHIVED"
    audit.append(session, "policy.archived", actor, resource=f"policy:{policy.name}")
    return policy


def assign(
    session: Session, audit: AuditLog, actor: Actor, agent: Agent, policy_ids: list[str]
) -> None:
    wanted = {pid: get(session, pid) for pid in dict.fromkeys(policy_ids)}
    for policy in wanted.values():
        if policy.is_baseline:
            raise AegisError("The baseline policy applies to every agent. Do not assign it.")
        if policy.status != "ACTIVE":
            raise ConflictError(f"The policy {policy.name} is archived.")
    current = {
        row.policy_id: row
        for row in session.scalars(select(AgentPolicy).where(AgentPolicy.agent_id == agent.id))
    }
    for policy_id, row in current.items():
        if policy_id not in wanted:
            session.delete(row)
    for policy_id in wanted:
        if policy_id not in current:
            session.add(AgentPolicy(agent_id=agent.id, policy_id=policy_id, assigned_by=actor.id))
    session.flush()
    audit.append(
        session,
        "agent.policies_changed",
        actor,
        agent_id=agent.id,
        policy_versions=[f"{p.name}@{p.current_version}" for p in wanted.values()],
        is_demo=agent.is_demo,
    )


def seed(session: Session, audit: AuditLog) -> None:
    """Install the default policies. This changes nothing when they exist already."""
    if not session.scalar(select(Policy.id).where(Policy.is_baseline)):
        create(
            session,
            audit,
            SYSTEM,
            name=BASELINE_NAME,
            description="Applies to every agent. It can only restrict.",
            document=BASELINE,
            is_baseline=True,
        )
        for name, (description, document) in TEMPLATES.items():
            create(session, audit, SYSTEM, name=name, description=description, document=document)


SENSITIVITY_LEVELS = [s.value for s in Sensitivity]
__all__ = ["add_version", "archive", "assign", "create", "load", "policies_for", "seed", "utcnow"]
