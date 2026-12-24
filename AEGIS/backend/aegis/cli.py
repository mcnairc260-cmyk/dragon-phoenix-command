"""Commands for the person who runs AEGIS.

aegis serve                 start the control plane
aegis executor              start the executor
aegis migrate               create or update the database, and install the default policies
aegis create-user           add a user
aegis reset-password        set a new password for a user
aegis emergency-stop        stop the executor directly, also when the database is down
aegis verify-audit          check the audit chain
aegis generate-secrets      print fresh keys for the .env file
aegis export-openapi        write the API description to a file
"""

from __future__ import annotations

import argparse
import getpass
import json
import logging
import os
import secrets
import sys
from collections.abc import Callable
from pathlib import Path

from sqlalchemy import select

ROOT = Path(__file__).resolve().parent


def _say(text: str) -> None:
    print(text)


def _password(args: argparse.Namespace) -> str:
    """Read the password from a pipe or ask for it. It never comes from the command line, because
    other programs on the computer can see command lines."""
    if args.password_stdin:
        return sys.stdin.readline().rstrip("\r\n")
    first = getpass.getpass("New password: ")
    if first != getpass.getpass("The same password again: "):
        raise SystemExit("The passwords are different. Nothing changed.")
    return first


def serve(args: argparse.Namespace) -> int:
    import uvicorn

    uvicorn.run(
        "aegis.api.app:create_app",
        factory=True,
        host=args.host,
        port=args.port,
        workers=1,
        server_header=False,
        proxy_headers=False,
        timeout_graceful_shutdown=10,
        access_log=False,
    )
    return 0


def executor(args: argparse.Namespace) -> int:
    import uvicorn

    uvicorn.run(
        "aegis.executor.app:create_app",
        factory=True,
        host=args.host,
        port=args.port,
        workers=1,
        server_header=False,
        proxy_headers=False,
        access_log=False,
    )
    return 0


def migrate(args: argparse.Namespace) -> int:
    from alembic import command
    from alembic.config import Config
    from pydantic import SecretStr

    from aegis.db.models import SystemState
    from aegis.db.session import Database
    from aegis.services import policies
    from aegis.services.audit import AuditLog
    from aegis.settings import check_secret, key_bytes

    url = os.environ.get("AEGIS_MIGRATION_DATABASE_URL", "")
    if not url:
        raise SystemExit("AEGIS_MIGRATION_DATABASE_URL is not set.")
    key = SecretStr(os.environ.get("AEGIS_AUDIT_KEY", ""))
    check_secret("AEGIS_AUDIT_KEY", key)
    config = Config()
    config.set_main_option("script_location", str(ROOT / "db" / "migrations"))
    command.upgrade(config, "head")
    db = Database(url, pool_size=1, max_overflow=1)
    try:
        with db.begin() as session:
            if session.get(SystemState, 1) is None:
                session.add(SystemState(id=1))
            policies.seed(session, AuditLog(key_bytes(key)))
    finally:
        db.close()
    _say("The database is ready.")
    return 0


def _with_database(work: Callable[..., str]) -> int:
    from aegis.db.session import Database
    from aegis.services.audit import AuditLog
    from aegis.settings import api_settings, key_bytes

    settings = api_settings()
    db = Database(settings.database_url.get_secret_value(), pool_size=1, max_overflow=1)
    try:
        with db.begin() as session:
            message = work(session, AuditLog(key_bytes(settings.audit_key), settings.anchor_file))
    finally:
        db.close()
    _say(message)
    return 0


def create_user(args: argparse.Namespace) -> int:
    from aegis.errors import AegisError
    from aegis.services import users
    from aegis.services.audit import Actor

    password = _password(args)

    def work(session, audit) -> str:  # type: ignore[no-untyped-def]
        users.create(
            session,
            audit,
            Actor("SYSTEM", "command line"),
            username=args.username,
            display_name=args.name or args.username,
            password=password,
            role=args.role,
        )
        return f"The user {args.username} exists now, with the role {args.role}."

    try:
        return _with_database(work)
    except AegisError as exc:
        if args.if_missing and exc.code == "CONFLICT":
            _say(f"The user {args.username} exists already. Nothing changed.")
            return 0
        raise SystemExit(exc.message) from exc


def reset_password(args: argparse.Namespace) -> int:
    from aegis.db.models import User
    from aegis.errors import AegisError
    from aegis.services import users
    from aegis.services.audit import Actor

    password = _password(args)

    def work(session, audit) -> str:  # type: ignore[no-untyped-def]
        user = session.scalar(select(User).where(User.username == args.username.lower()))
        if user is None:
            raise AegisError("This user does not exist.")
        actor = Actor("SYSTEM", "command line")
        users.update(session, audit, actor, user.id, {"password": password, "status": "ACTIVE"})
        return f"The password of {user.username} is new. All old sessions are over."

    try:
        return _with_database(work)
    except AegisError as exc:
        raise SystemExit(exc.message) from exc


def emergency_stop(args: argparse.Namespace) -> int:
    """Stop the executor. This needs only the executor key, not the database and not a sign-in."""
    from pydantic import SecretStr

    from aegis.errors import AegisError
    from aegis.services.executor_client import (
        ExecutorClient,
        ExecutorNotReachedError,
        ExecutorUncertainError,
    )
    from aegis.settings import key_bytes

    url = os.environ.get("AEGIS_EXECUTOR_URL", "http://127.0.0.1:8090")
    client = ExecutorClient(url, key_bytes(SecretStr(os.environ.get("AEGIS_EXECUTOR_KEY", ""))))
    try:
        done = client.control("halt", epoch=None, reason=f"Command line: {args.reason}"[:500])
    except (ExecutorNotReachedError, ExecutorUncertainError, AegisError) as exc:
        _say(f"THE STOP DID NOT WORK: {exc}")
        _say("Stop the executor by hand: docker compose kill executor")
        return 1
    finally:
        client.close()
    _say(
        f"Stopped. Actions ended: {done['cancelled']}. Containers ended: "
        f"{done['containers_stopped']}. Containers left: {done['containers_left']}."
    )
    _say("The control plane takes this stop over within 15 seconds. An administrator can end it.")
    return 0 if not done["containers_left"] else 1


def verify_audit(args: argparse.Namespace) -> int:
    result = {"ok": False}

    def work(session, audit) -> str:  # type: ignore[no-untyped-def]
        report = audit.check(session)
        result["ok"] = report.ok
        return json.dumps(
            {
                "ok": report.ok,
                "checked": report.checked,
                "last_seq": report.last_seq,
                "last_hash": report.last_hash,
                "anchors_checked": report.anchors_checked,
                "problems": report.problems,
            },
            indent=2,
        )

    _with_database(work)
    return 0 if result["ok"] else 1


def generate_secrets(args: argparse.Namespace) -> int:
    for name in ("AEGIS_AUDIT_KEY", "AEGIS_APPROVAL_KEY", "AEGIS_EXECUTOR_KEY"):
        _say(f"{name}={secrets.token_urlsafe(48)}")
    for name in ("POSTGRES_PASSWORD", "AEGIS_OWNER_PASSWORD", "AEGIS_APP_PASSWORD"):
        _say(f"{name}={secrets.token_hex(24)}")
    return 0


def export_openapi(args: argparse.Namespace) -> int:
    from aegis.api.app import create_app
    from aegis.settings import ApiSettings

    settings = ApiSettings.model_validate(
        {
            "database_url": "postgresql+psycopg://nobody@localhost/none",
            "audit_key": secrets.token_urlsafe(48),
            "approval_key": secrets.token_urlsafe(48),
            "executor_key": secrets.token_urlsafe(48),
            "ui_dir": None,
        }
    )
    app = create_app(settings, background=False)
    text = json.dumps(app.openapi(), indent=2, ensure_ascii=False) + "\n"
    Path(args.file).write_text(text, encoding="utf-8")
    app.state.services.close()
    _say(f"Wrote {args.file}.")
    return 0


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    for noisy in ("httpx", "httpcore", "httpx2", "alembic.runtime.migration"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    parser = argparse.ArgumentParser(prog="aegis", description="AEGIS commands")
    commands = parser.add_subparsers(dest="command", required=True)

    def add(
        name: str, work: Callable[[argparse.Namespace], int], text: str
    ) -> argparse.ArgumentParser:
        sub = commands.add_parser(name, help=text)
        sub.set_defaults(work=work)
        return sub

    for name, work, port, text in (
        ("serve", serve, 8080, "start the control plane"),
        ("executor", executor, 8090, "start the executor"),
    ):
        sub = add(name, work, text)
        sub.add_argument("--host", default="127.0.0.1")
        sub.add_argument("--port", type=int, default=port)
    add("migrate", migrate, "create or update the database")
    sub = add("create-user", create_user, "add a user")
    sub.add_argument("username")
    sub.add_argument("--name", default="")
    sub.add_argument("--role", choices=("admin", "operator", "auditor"), default="admin")
    sub.add_argument("--password-stdin", action="store_true", help="read the password from a pipe")
    sub.add_argument("--if-missing", action="store_true", help="do nothing when the user exists")
    sub = add("reset-password", reset_password, "set a new password")
    sub.add_argument("username")
    sub.add_argument("--password-stdin", action="store_true", help="read the password from a pipe")
    sub = add("emergency-stop", emergency_stop, "stop the executor directly")
    sub.add_argument("--reason", default="no reason given")
    add("verify-audit", verify_audit, "check the audit chain")
    add("generate-secrets", generate_secrets, "print fresh keys")
    sub = add("export-openapi", export_openapi, "write the API description")
    sub.add_argument("file")
    args = parser.parse_args(argv)
    return int(args.work(args))


if __name__ == "__main__":
    raise SystemExit(main())
