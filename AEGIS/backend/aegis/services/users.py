"""User accounts and their roles."""

from __future__ import annotations

import re
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from aegis.db.models import User, utcnow
from aegis.errors import AegisError, ConflictError, NotFoundError
from aegis.services import auth
from aegis.services.audit import Actor, AuditLog

USERNAME = re.compile(r"^[a-z][a-z0-9._-]{2,31}$")


def create(
    session: Session,
    audit: AuditLog,
    actor: Actor,
    *,
    username: str,
    display_name: str,
    password: str,
    role: str,
) -> User:
    username = username.strip().lower()
    if not USERNAME.match(username):
        raise AegisError(
            "A user name has 3 to 32 characters: small letters, digits, dot, dash or underscore. "
            "It starts with a letter."
        )
    if role not in auth.ROLES:
        raise AegisError("This role does not exist.")
    auth.check_password_rules(username, password)
    if session.scalar(select(User.id).where(User.username == username)):
        raise ConflictError("A user with this name exists already.")
    user = User(
        username=username,
        display_name=display_name.strip() or username,
        password_hash=auth.hash_password(password),
        role=role,
    )
    session.add(user)
    session.flush()
    audit.append(
        session,
        "user.created",
        actor,
        resource=f"user:{username}",
        status="ACTIVE",
        details={"role": role},
    )
    return user


def get(session: Session, user_id: str) -> User:
    user = session.get(User, user_id)
    if user is None:
        raise NotFoundError("This user does not exist.")
    return user


def update(
    session: Session, audit: AuditLog, actor: Actor, user_id: str, changes: dict[str, Any]
) -> User:
    """Change the role, the status, the display name or the password of a user."""
    # One change of accounts at a time. If not, two administrators could remove each other.
    admins = session.scalars(select(User).where(User.role == "admin").with_for_update()).all()
    user = get(session, user_id)
    role, status = changes.get("role", user.role), changes.get("status", user.status)
    if role not in auth.ROLES:
        raise AegisError("This role does not exist.")
    active = [a for a in admins if a.status == "ACTIVE" and a.id != user.id]
    if not active and (role != "admin" or status != "ACTIVE"):
        raise ConflictError("AEGIS needs at least one active administrator.", code="LAST_ADMIN")
    before = {"role": user.role, "status": user.status, "display_name": user.display_name}
    password = changes.get("password")
    if password is not None:
        set_password(user, password)
    if password is not None or role != user.role or status != user.status:
        auth.end_sessions(session, user.id)
    user.role, user.status = role, status
    user.display_name = changes.get("display_name", user.display_name)
    session.flush()
    audit.append(
        session,
        "user.updated",
        actor,
        resource=f"user:{user.username}",
        status=user.status,
        details={
            "before": before,
            "after": {"role": role, "status": status, "display_name": user.display_name},
            "new_password": password is not None,
        },
    )
    return user


def set_password(user: User, password: str) -> None:
    auth.check_password_rules(user.username, password)
    user.password_hash = auth.hash_password(password)
    user.password_changed_at = utcnow()
    user.failed_logins, user.locked_until = 0, None


def count(session: Session) -> int:
    return session.scalar(select(func.count()).select_from(User)) or 0
