"""A private PostgreSQL server for the tests.

Each test process starts its own server in a temporary folder and removes it at the end. Set
``AEGIS_TEST_DATABASE_URL`` (a superuser address) to use an existing server instead.
"""

from __future__ import annotations

import os
import pwd
import shutil
import subprocess
import tempfile
from pathlib import Path

import psycopg
from alembic import command
from alembic.config import Config

from aegis.db.models import SystemState
from aegis.db.session import Database
from aegis.services import policies, users
from aegis.services.audit import SYSTEM, AuditLog

BACKEND = Path(__file__).resolve().parents[2]
AUDIT_KEY = "test-audit-key-0123456789-abcdefghijklmnop"
PASSWORD = "Correct-Horse-7-Battery"
USERS = {"ada": "admin", "olga": "operator", "otto": "auditor"}


def _programs() -> Path | None:
    found = shutil.which("pg_ctl")
    if found:
        return Path(found).parent
    versions = sorted(Path("/usr/lib/postgresql").glob("*/bin/pg_ctl"))
    return versions[-1].parent if versions else None


class Server:
    """Creates databases that are ready to use: tables, rights, default policies and users."""

    def __init__(self) -> None:
        self._folder: Path | None = None
        self._count = 0
        address = os.environ.get("AEGIS_TEST_DATABASE_URL")
        self._prefix = f"aegis_test_{os.getpid()}"
        self._admin = address or self._start()
        self._make_template()

    @staticmethod
    def available() -> bool:
        return bool(os.environ.get("AEGIS_TEST_DATABASE_URL")) or _programs() is not None

    # --- The server

    def _run(self, *arguments: str) -> None:
        # PostgreSQL refuses to run as root.
        user = "postgres" if os.geteuid() == 0 else None
        subprocess.run(arguments, check=True, capture_output=True, user=user, cwd="/", timeout=60)

    def _start(self) -> str:
        programs = _programs()
        assert programs is not None
        self._folder = Path(tempfile.mkdtemp(prefix="aegis-pg-", dir="/tmp"))
        if os.geteuid() == 0:
            entry = pwd.getpwnam("postgres")
            os.chown(self._folder, entry.pw_uid, entry.pw_gid)
        data = self._folder / "data"
        self._run(str(programs / "initdb"), "-D", str(data), "-U", "postgres", "-A", "trust", "-N")
        options = (
            f"-c listen_addresses='' -c unix_socket_directories='{self._folder}' -c fsync=off "
            "-c synchronous_commit=off -c full_page_writes=off -c shared_buffers=64MB "
            "-c max_connections=200"
        )
        self._run(
            str(programs / "pg_ctl"), "-D", str(data), "-w", "-o", options,
            "-l", str(self._folder / "log"), "start",
        )  # fmt: skip
        return f"postgresql://postgres@/postgres?host={self._folder}"

    def close(self) -> None:
        if self._folder is not None:
            programs = _programs()
            assert programs is not None
            data = str(self._folder / "data")
            self._run(str(programs / "pg_ctl"), "-D", data, "-m", "immediate", "stop")
            shutil.rmtree(self._folder, ignore_errors=True)

    # --- Databases

    def sql(self, text: str, database: str | None = None) -> None:
        with psycopg.connect(self.address("postgres", database), autocommit=True) as connection:
            connection.execute(text)  # type: ignore[call-overload]

    def address(self, user: str, database: str | None = None, *, driver: bool = False) -> str:
        head, _, rest = self._admin.partition("://")
        place, _, query = rest.partition("?")
        host = place.rpartition("@")[2].partition("/")[0]
        login = user if user != "postgres" else place.rpartition("@")[0]
        name = database or place.rpartition("/")[2]
        scheme = "postgresql+psycopg" if driver else head
        return f"{scheme}://{login}@{host}/{name}" + (f"?{query}" if query else "")

    def _make_template(self) -> None:
        for role in ("aegis_owner", "aegis_app"):
            self.sql(
                f"DO $$ BEGIN CREATE ROLE {role} LOGIN; EXCEPTION WHEN duplicate_object THEN NULL; END $$"
            )
        self.template = f"{self._prefix}_template"
        self.sql(f"CREATE DATABASE {self.template} OWNER aegis_owner")
        config = Config(str(BACKEND / "alembic.ini"))
        config.attributes["url"] = self.address("aegis_owner", self.template, driver=True)
        command.upgrade(config, "head")
        db = Database(self.address("aegis_owner", self.template, driver=True))
        audit = AuditLog(AUDIT_KEY.encode())
        with db.begin() as session:
            if session.get(SystemState, 1) is None:
                session.add(SystemState(id=1))
            policies.seed(session, audit)
            for name, role in USERS.items():
                users.create(
                    session,
                    audit,
                    SYSTEM,
                    username=name,
                    display_name=name.title(),
                    password=PASSWORD,
                    role=role,
                )
        db.close()

    def new(self, *, empty: bool = False) -> str:
        """Make a database: ready to use, or empty like on a new computer."""
        self._count += 1
        name = f"{self._prefix}_{self._count}"
        template = "template0" if empty else self.template
        self.sql(f"CREATE DATABASE {name} TEMPLATE {template} OWNER aegis_owner")
        return name

    def drop(self, name: str) -> None:
        self.sql(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
