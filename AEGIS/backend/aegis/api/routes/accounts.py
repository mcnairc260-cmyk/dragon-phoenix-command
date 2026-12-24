"""Sign-in, sign-out and user accounts."""

from __future__ import annotations

from fastapi import APIRouter, Request, Response
from sqlalchemy import select

from aegis.api import schemas as s
from aegis.api.deps import (
    Admin,
    Auditor,
    Svc,
    check_origin,
    client_address,
    cookie_name,
)
from aegis.db.models import User, UserSession, utcnow
from aegis.errors import ForbiddenError, NotSignedInError
from aegis.services import auth, users
from aegis.services.approvals import user_actor
from aegis.services.audit import SYSTEM

router = APIRouter()


@router.post("/auth/login", tags=["Sign-in"])
def login(body: s.LoginIn, request: Request, response: Response, svc: Svc) -> s.MeOut:
    check_origin(request, svc.settings)
    address = client_address(request)
    svc.login_limit.check(address)
    failed: auth.LoginFailedError | None = None
    signed: auth.SignedIn | None = None
    with svc.db.begin() as session:
        try:
            signed = auth.sign_in(
                session, body.username, body.password, hours=svc.settings.session_hours
            )
            svc.audit.append(
                session, "user.signed_in", user_actor(signed.user), details={"address": address}
            )
        except auth.LoginFailedError as exc:
            failed = exc
            user = session.scalar(select(User).where(User.username == exc.username))
            # An unknown name is not stored: people sometimes type a password into this field.
            svc.audit.append(
                session,
                "user.sign_in_failed",
                SYSTEM,
                resource=f"user:{user.username}" if user else "user:unknown",
                details={"address": address, "locked": bool(user and user.locked_until)},
            )
    if failed is not None or signed is None:
        raise failed or NotSignedInError("Sign in first.")
    response.set_cookie(
        cookie_name(svc.settings),
        signed.token,
        max_age=svc.settings.session_hours * 3600,
        path="/",
        httponly=True,
        samesite="strict",
        secure=svc.settings.cookie_secure,
    )
    return s.MeOut(user=s.UserOut.model_validate(signed.user), csrf_token=signed.csrf_token)


@router.post("/auth/logout", tags=["Sign-in"])
def logout(person: Auditor, response: Response, svc: Svc) -> s.Done:
    with svc.db.begin() as session:
        row = session.get(UserSession, person.session_id)
        if row is not None:
            row.revoked_at = utcnow()
        svc.audit.append(session, "user.signed_out", person.actor)
    response.delete_cookie(
        cookie_name(svc.settings),
        path="/",
        httponly=True,
        samesite="strict",
        secure=svc.settings.cookie_secure,
    )
    return s.Done()


@router.get("/auth/me", tags=["Sign-in"])
def me(person: Auditor) -> s.MeOut:
    return s.MeOut(user=s.UserOut.model_validate(person.user), csrf_token=person.csrf_token)


@router.post("/auth/password", tags=["Sign-in"])
def change_password(body: s.PasswordIn, person: Auditor, svc: Svc) -> s.Done:
    """Change your own password. All your other sessions end."""
    confirm_password(svc, person.user, body.current_password)
    with svc.db.begin() as session:
        user = users.get(session, person.user.id)
        users.set_password(user, body.new_password)
        auth.end_sessions(session, user.id, keep=person.session_id)
        svc.audit.append(session, "user.password_changed", person.actor)
    return s.Done()


def confirm_password(svc: Svc, user: User, password: str) -> None:
    """Ask for the password again before a critical step."""
    svc.login_limit.check(f"confirm:{user.id}")
    if auth.password_matches(user.password_hash, password):
        return
    with svc.db.begin() as session:
        svc.audit.append(session, "user.password_refused", user_actor(user))
    raise ForbiddenError("The password is wrong.", code="PASSWORD_WRONG")


@router.get("/users", tags=["Users"])
def list_users(person: Admin, svc: Svc) -> list[s.UserOut]:
    with svc.db.begin() as session:
        rows = session.scalars(select(User).order_by(User.username)).all()
        return [s.UserOut.model_validate(u) for u in rows]


@router.post("/users", tags=["Users"], status_code=201)
def create_user(body: s.UserIn, person: Admin, svc: Svc) -> s.UserOut:
    with svc.db.begin() as session:
        user = users.create(session, svc.audit, person.actor, **body.model_dump())
        return s.UserOut.model_validate(user)


@router.patch("/users/{user_id}", tags=["Users"])
def change_user(user_id: str, body: s.UserPatch, person: Admin, svc: Svc) -> s.UserOut:
    """Change a user. A new role, status or password ends all sessions of this user."""
    with svc.db.begin() as session:
        user = users.update(
            session, svc.audit, person.actor, user_id, body.model_dump(exclude_unset=True)
        )
        return s.UserOut.model_validate(user)
