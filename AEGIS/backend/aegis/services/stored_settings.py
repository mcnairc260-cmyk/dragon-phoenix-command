"""Settings that an administrator changes in the control panel."""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from aegis.core.canonical import canonical_text
from aegis.core.pricing import DEFAULT_PRICES, Price, PriceBook
from aegis.core.risk import RiskConfig
from aegis.db.models import Setting, utcnow
from aegis.errors import AegisError
from aegis.services.audit import Actor, AuditLog


class Prices(BaseModel):
    model_config = ConfigDict(extra="forbid")

    prices: dict[str, Price] = {}


_MODELS: dict[str, type[BaseModel]] = {"risk": RiskConfig, "prices": Prices}


def read(session: Session, key: str) -> tuple[Any, int]:
    row = session.get(Setting, key)
    model = _MODELS[key]
    if row is None:
        return model(), 0
    return model.model_validate(json.loads(row.value)), row.version


def risk_config(session: Session) -> RiskConfig:
    config = read(session, "risk")[0]
    assert isinstance(config, RiskConfig)
    return config


def price_book(session: Session) -> PriceBook:
    return PriceBook(read(session, "prices")[0].prices)


def write(session: Session, audit: AuditLog, actor: Actor, key: str, value: Any) -> int:
    if key not in _MODELS:
        raise AegisError("This setting does not exist.")
    try:
        clean = _MODELS[key].model_validate(value)
    except ValidationError as exc:
        first = exc.errors(include_url=False, include_input=False)[0]
        field = ".".join(str(p) for p in first["loc"])
        raise AegisError(f"{field}: {first['msg']}", code="SETTING_INVALID") from exc
    row = session.scalar(select(Setting).where(Setting.key == key).with_for_update())
    if row is None:
        row = Setting(key=key, value="", version=0)
        session.add(row)
    before = row.value
    row.value = canonical_text(clean.model_dump(mode="json", exclude_none=True))
    row.version += 1
    row.updated_by, row.updated_at = actor.id, utcnow()
    session.flush()
    audit.append(
        session,
        "settings.changed",
        actor,
        resource=f"setting:{key}",
        details={"version": row.version, "before": before, "after": row.value},
    )
    return row.version


def default_prices() -> dict[str, Any]:
    return {k: p.model_dump(mode="json", exclude_none=True) for k, p in DEFAULT_PRICES.items()}
