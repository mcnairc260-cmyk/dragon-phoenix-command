"""Sign-in for people, and tokens for agents.

People and agents use separate doors. A person has a session cookie and a role. An agent has a
bearer token that works only on the agent API. Neither one is accepted at the other door.
"""

from __future__ import annotations

import hmac
import re
import secrets
import threading
from dataclasses import dataclass
from datetime import timedelta
from hashlib import sha256

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from aegis.db.models import Agent, AgentCredential, User, UserSession, utcnow
from aegis.errors import AegisError, NotSignedInError, TooManyRequestsError

ROLES = ("auditor", "operator", "admin")
MIN_PASSWORD = 12
MAX_FAILED_LOGINS = 8
LOCK_SECONDS = 60

_hasher = PasswordHasher()  # Argon2id with the settings that the library recommends
_hash_slots = threading.BoundedSemaphore(3)  # each check needs 64 MB, so limit how many run
_DUMMY_HASH = _hasher.hash(secrets.token_hex(16))

TOKEN = re.compile(r"^aegis_agt_([a-z0-9]{12})_([A-Za-z0-9_-]{43})$")


def fingerprint(secret: str) -> str:
    """Hash of a long random token. It does not need a slow hash, because nobody can guess it."""
    return sha256(secret.encode("utf-8")).hexdigest()


def check_password_rules(username: str, password: str) -> None:
    if len(password) < MIN_PASSWORD or len(password) > 200:
        raise AegisError(
            f"The password needs {MIN_PASSWORD} to 200 characters.", code="WEAK_PASSWORD"
        )
    if username.lower() in password.lower() or len(set(password)) < 6:
        raise AegisError("This password is too easy to guess.", code="WEAK_PASSWORD")


def hash_password(password: str) -> str:
    with _hash_slots:
        return _hasher.hash(password)


def password_matches(stored: str, password: str) -> bool:
    with _hash_slots:
        try:
            return _hasher.verify(stored, password)
        except (VerificationError, InvalidHashError):
            return False


@dataclass(frozen=True)
class SignedIn:
    user: User
    token: str
    csrf_token: str
    session_id: str


class LoginFailedError(NotSignedInError):
    code = "LOGIN_FAILED"

    def __init__(self, username: str) -> None:
        super().__init__("The user name or the password is wrong.")
        self.username = username


def sign_in(session: Session, username: str, password: str, *, hours: int) -> SignedIn:
    """Check the password and open a session. The caller saves the transaction in both cases."""
    username = username.strip().lower()
    user = session.scalar(select(User).where(User.username == username).with_for_update())
    now = utcnow()
    if user is not None and user.locked_until and user.locked_until > now:
        raise TooManyRequestsError("Too many wrong passwords. Wait one minute and try again.")
    if user is None or user.status != "ACTIVE":
        password_matches(_DUMMY_HASH, password)  # same work, so the time tells nothing
        raise LoginFailedError(username)
    if not password_matches(user.password_hash, password):
        user.failed_logins += 1
        # The lock is short on purpose. A long lock would let an attacker keep the
        # administrator out, also in an emergency.
        if user.failed_logins >= MAX_FAILED_LOGINS:
            user.locked_until = now + timedelta(seconds=LOCK_SECONDS)
            user.failed_logins = 0
        raise LoginFailedError(username)
    user.failed_logins, user.locked_until, user.last_login_at = 0, None, now
    if _hasher.check_needs_rehash(user.password_hash):
        user.password_hash = hash_password(password)
    token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    row = UserSession(
        user_id=user.id,
        token_hash=fingerprint(token),
        csrf_token=csrf,
        expires_at=now + timedelta(hours=hours),
    )
    session.add(row)
    session.flush()
    return SignedIn(user, token, csrf, row.id)


def find_session(
    session: Session, token: str | None, *, idle_minutes: int
) -> tuple[User, UserSession] | None:
    if not token or len(token) > 100:
        return None
    row = session.scalar(select(UserSession).where(UserSession.token_hash == fingerprint(token)))
    now = utcnow()
    if (
        row is None
        or row.revoked_at is not None
        or row.expires_at <= now
        or row.last_seen_at <= now - timedelta(minutes=idle_minutes)
    ):
        return None
    user = session.get(User, row.user_id)
    if user is None or user.status != "ACTIVE":
        return None
    if row.last_seen_at < now - timedelta(seconds=30):
        row.last_seen_at = now
    return user, row


def end_sessions(session: Session, user_id: str, *, keep: str | None = None) -> None:
    query = update(UserSession).where(
        UserSession.user_id == user_id, UserSession.revoked_at.is_(None)
    )
    if keep:
        query = query.where(UserSession.id != keep)
    session.execute(query.values(revoked_at=utcnow()))


# --- Agent tokens


def new_agent_token() -> tuple[str, str, str]:
    """Return (token, key id, hash of the secret part). The token is shown only once."""
    alphabet = "abcdefghijklmnopqrstuvwxyz0123456789"
    key_id = "".join(secrets.choice(alphabet) for _ in range(12))
    secret = secrets.token_urlsafe(32)
    return f"aegis_agt_{key_id}_{secret}", key_id, fingerprint(secret)


def find_agent(session: Session, token: str | None) -> tuple[Agent, AgentCredential]:
    """Return the agent behind a token. The status of the agent is checked later, by the policy."""
    match = TOKEN.match(token or "")
    error = NotSignedInError("The agent token is not valid.", code="AGENT_TOKEN_INVALID")
    if match is None:
        raise error
    key_id, secret = match.groups()
    row = session.scalar(select(AgentCredential).where(AgentCredential.key_id == key_id))
    stored = row.secret_hash if row else "0" * 64
    if not hmac.compare_digest(stored, fingerprint(secret)) or row is None:
        raise error
    now = utcnow()
    if row.revoked_at is not None or (row.expires_at is not None and row.expires_at <= now):
        raise error
    agent = session.get(Agent, row.agent_id)
    if agent is None:
        raise error
    if row.last_used_at is None or row.last_used_at < now - timedelta(seconds=10):
        row.last_used_at = now
    return agent, row
