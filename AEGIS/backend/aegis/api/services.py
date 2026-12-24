"""All parts of the running control plane in one place."""

from __future__ import annotations

from dataclasses import dataclass, field
from urllib.parse import urlsplit

import httpx
from fastapi import Request

from aegis.api.limits import RateLimit
from aegis.db.session import Database
from aegis.services.approvals import Approvals
from aegis.services.audit import AuditLog
from aegis.services.emergency import Emergency
from aegis.services.evaluation import Evaluator
from aegis.services.executor_client import ExecutorClient
from aegis.services.gateway import Gateway
from aegis.services.maintenance import Maintenance
from aegis.settings import ApiSettings, key_bytes


@dataclass
class Services:
    settings: ApiSettings
    db: Database
    audit: AuditLog
    executor: ExecutorClient
    evaluator: Evaluator
    gateway: Gateway
    approvals: Approvals
    emergency: Emergency
    maintenance: Maintenance
    login_limit: RateLimit = field(default_factory=lambda: RateLimit(30, 60))
    agent_limit: RateLimit = field(default_factory=lambda: RateLimit(1200, 60))
    bad_token_limit: RateLimit = field(default_factory=lambda: RateLimit(60, 60))
    bad_token_log: RateLimit = field(default_factory=lambda: RateLimit(1, 60))

    def close(self) -> None:
        self.maintenance.close()
        self.approvals.close()
        self.executor.close()
        self.db.close()


def build(settings: ApiSettings, transport: httpx.BaseTransport | None = None) -> Services:
    db = Database(settings.database_url.get_secret_value())
    audit = AuditLog(key_bytes(settings.audit_key), settings.anchor_file)
    executor = ExecutorClient(settings.executor_url, key_bytes(settings.executor_key), transport)
    approval_key = key_bytes(settings.approval_key)
    evaluator = Evaluator(approval_key, own_hosts(settings))
    gateway = Gateway(
        db, audit, executor, evaluator, approval_key, output_minutes=settings.output_minutes
    )
    emergency = Emergency(db, audit, executor)
    return Services(
        settings=settings,
        db=db,
        audit=audit,
        executor=executor,
        evaluator=evaluator,
        gateway=gateway,
        approvals=Approvals(gateway),
        emergency=emergency,
        maintenance=Maintenance(db, audit, emergency),
    )


def own_hosts(settings: ApiSettings) -> frozenset[str]:
    """Hosts of AEGIS itself. A request of an agent to one of them is an attack on the control."""
    addresses = (
        settings.public_url,
        settings.executor_url,
        settings.database_url.get_secret_value(),
    )
    names = {urlsplit(a).hostname for a in addresses} | set(settings.extra_hosts)
    return frozenset(n.lower() for n in names if n)


def services(request: Request) -> Services:
    found = request.app.state.services
    assert isinstance(found, Services)
    return found
