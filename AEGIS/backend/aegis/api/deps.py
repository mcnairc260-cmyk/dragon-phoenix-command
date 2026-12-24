"""Who is asking? Checks that every route uses."""

from __future__ import annotations

import hmac
from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated
from urllib.parse import urlsplit

from fastapi import Depends, Request

from aegis.api.services import Services, services
from aegis.db.models import User
from aegis.errors import ForbiddenError, NotSignedInError
from aegis.services import auth
from aegis.services.approvals import user_actor
from aegis.services.audit import SYSTEM, Actor
from aegis.settings import ApiSettings

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
CSRF_HEADER = "x-csrf-token"

Svc = Annotated[Services, Depends(services)]


def cookie_name(settings: ApiSettings) -> str:
    # The __Host- prefix makes the browser refuse this cookie without https or for a subdomain.
    return "__Host-aegis_session" if settings.cookie_secure else "aegis_session"


def client_address(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def check_origin(request: Request, settings: ApiSettings) -> None:
    """Refuse a request that another website started."""
    if request.headers.get("sec-fetch-site", "same-origin") not in ("same-origin", "none"):
        raise ForbiddenError("This request came from another website.", code="WRONG_ORIGIN")
    origin = request.headers.get("origin")
    if origin is None:
        return
    # The host header is checked before, by the list of allowed hosts.
    host = request.headers.get("host", "")
    if origin == settings.public_url.rstrip("/") or urlsplit(origin).netloc == host:
        return
    raise ForbiddenError("This request came from another website.", code="WRONG_ORIGIN")


@dataclass(frozen=True)
class Person:
    """A signed-in user."""

    user: User
    session_id: str
    csrf_token: str

    @property
    def actor(self) -> Actor:
        return user_actor(self.user)


def signed_in(request: Request, svc: Svc) -> Person:
    token = request.cookies.get(cookie_name(svc.settings))
    with svc.db.begin() as session:
        found = auth.find_session(session, token, idle_minutes=svc.settings.session_idle_minutes)
    if found is None:
        raise NotSignedInError("Sign in first.")
    user, row = found
    if request.method not in SAFE_METHODS:
        check_origin(request, svc.settings)
        sent = request.headers.get(CSRF_HEADER, "")
        if not hmac.compare_digest(sent.encode(), row.csrf_token.encode()):
            raise ForbiddenError("The security token is missing or wrong.", code="CSRF")
    return Person(user, row.id, row.csrf_token)


def _at_least(role: str) -> Callable[[Person], Person]:
    needed = auth.ROLES.index(role)

    def check(person: Annotated[Person, Depends(signed_in)]) -> Person:
        if auth.ROLES.index(person.user.role) < needed:
            raise ForbiddenError(f"Your role cannot do this. It needs the role {role}.")
        return person

    check.__name__ = f"needs_{role}"
    return check


needs_auditor, needs_operator, needs_admin = (_at_least(r) for r in auth.ROLES)

Auditor = Annotated[Person, Depends(needs_auditor)]
"""Everybody who is signed in. Every role can read."""
Operator = Annotated[Person, Depends(needs_operator)]
Admin = Annotated[Person, Depends(needs_admin)]


# --- Agents


def bearer(request: Request) -> str | None:
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    return token.strip() if scheme.lower() == "bearer" else None


@dataclass(frozen=True)
class AgentCaller:
    agent_id: str
    credential_id: str


def identify_agent(request: Request, svc: Services) -> AgentCaller:
    """Check an agent token. The cookie of a person does not work here."""
    address = client_address(request)
    try:
        with svc.db.begin() as session:
            agent, credential = auth.find_agent(session, bearer(request))
            caller = AgentCaller(agent.id, credential.id)
    except NotSignedInError:
        if svc.bad_token_log.allows(address):
            with svc.db.begin() as session:
                svc.audit.append(
                    session, "agent.token_refused", SYSTEM, details={"address": address}
                )
        svc.bad_token_limit.check(address)
        raise
    svc.agent_limit.check(credential.id)
    return caller
