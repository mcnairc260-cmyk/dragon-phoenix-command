"""Alembic entry point. The database address comes from the caller, never from a file."""

from __future__ import annotations

import os

from alembic import context
from sqlalchemy import create_engine

from aegis.db.models import Base

config = context.config


def _url() -> str:
    url = config.attributes.get("url") or os.environ.get("AEGIS_MIGRATION_DATABASE_URL")
    if not url:
        raise SystemExit("Set AEGIS_MIGRATION_DATABASE_URL to run migrations.")
    return str(url)


def run() -> None:
    if context.is_offline_mode():
        context.configure(url=_url(), target_metadata=Base.metadata, literal_binds=True)
        with context.begin_transaction():
            context.run_migrations()
        return
    engine = create_engine(_url())
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=Base.metadata)
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()


run()
