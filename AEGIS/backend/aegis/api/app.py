"""The web application of the control plane."""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import anyio
import httpx
from fastapi import APIRouter, FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import DataError, DBAPIError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from starlette.exceptions import HTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware

from aegis import __version__
from aegis.api.mcp_door import add_mcp
from aegis.api.routes import accounts, activity, agent_api, agents, oversight, policies, system
from aegis.api.services import build
from aegis.api.ui import add_ui
from aegis.errors import AegisError
from aegis.settings import ApiSettings, api_settings
from aegis.web import BodyLimit

log = logging.getLogger("aegis.api")

API_CSP = "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"


def _error(status: int, code: str, message: str, details: Any = None) -> JSONResponse:
    body: dict[str, Any] = {"code": code, "message": message}
    if details:
        body["details"] = details
    return JSONResponse({"error": body}, status)


def _name_of(exc: Exception) -> str:
    """Describe an error for the log. The text of a database error can hold row data, so only
    the names of the table and the rule go to the log."""
    found = getattr(getattr(exc, "orig", None), "diag", None)
    if found is None:
        return type(exc).__name__
    parts = (found.sqlstate, found.table_name, found.column_name, found.constraint_name)
    return f"{type(exc).__name__} ({', '.join(str(p) for p in parts if p)})"


def _add_error_answers(app: FastAPI) -> None:
    @app.exception_handler(AegisError)
    async def known(request: Request, exc: AegisError) -> Response:
        return _error(exc.status, exc.code, exc.message, exc.details)

    @app.exception_handler(RequestValidationError)
    async def not_valid(request: Request, exc: RequestValidationError) -> Response:
        # The input itself is left out. It can hold a password.
        details = [
            {"field": ".".join(str(p) for p in e["loc"][1:]), "message": e["msg"]}
            for e in exc.errors()
        ]
        return _error(422, "INVALID_REQUEST", "Some fields are not correct.", details[:20])

    @app.exception_handler(HTTPException)
    async def web(request: Request, exc: HTTPException) -> Response:
        return _error(exc.status_code, "HTTP_ERROR", str(exc.detail))

    @app.exception_handler(DataError)
    async def wrong_value(request: Request, exc: DataError) -> Response:
        # For example an id that is not an id, a zero byte in a text, or a number out of range.
        return _error(422, "INVALID_VALUE", "A value in the request does not have a correct form.")

    async def no_database(request: Request, exc: Exception) -> Response:
        log.error("the database failed: %s", _name_of(exc))
        return _error(503, "DATABASE_UNAVAILABLE", "The database does not answer. Nothing ran.")

    app.add_exception_handler(OperationalError, no_database)
    app.add_exception_handler(PoolTimeoutError, no_database)

    @app.exception_handler(Exception)
    async def unknown(request: Request, exc: Exception) -> Response:
        number = uuid.uuid4().hex[:12]
        shown = None if isinstance(exc, DBAPIError) else exc
        log.error("error %s: %s", number, _name_of(exc), exc_info=shown)
        return _error(500, "INTERNAL", f"Something went wrong. Error number: {number}.")


def _add_security_headers(app: FastAPI, settings: ApiSettings) -> None:
    @app.middleware("http")
    async def headers(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        response = await call_next(request)
        response.headers.setdefault("Content-Security-Policy", API_CSP)
        response.headers.setdefault("Cache-Control", "no-store")
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        response.headers["Cross-Origin-Opener-Policy"] = "same-origin"
        response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
        if settings.cookie_secure:
            response.headers["Strict-Transport-Security"] = "max-age=31536000"
        return response


def _probes() -> APIRouter:
    router = APIRouter(include_in_schema=False)

    @router.get("/healthz")
    def alive() -> dict[str, str]:
        return {"status": "ok"}

    return router


def create_app(
    settings: ApiSettings | None = None,
    *,
    executor: httpx.BaseTransport | None = None,
    background: bool = True,
) -> FastAPI:
    settings = settings or api_settings()
    svc = build(settings, executor)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.agent_threads = anyio.CapacityLimiter(settings.agent_threads)
        if background:
            svc.maintenance.start()
        try:
            async with door.manager.run():
                yield
        finally:
            await anyio.to_thread.run_sync(svc.close)

    app = FastAPI(
        title="AEGIS",
        version=__version__,
        summary="A security control plane between AI agents and the tools they use.",
        lifespan=lifespan,
        openapi_url="/api/v1/openapi.json",
        docs_url=None,
        redoc_url=None,
        swagger_ui_oauth2_redirect_url=None,
    )
    app.state.services = svc
    _add_error_answers(app)
    _add_security_headers(app, settings)
    app.add_middleware(BodyLimit, max_bytes=settings.max_body_bytes)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=settings.hosts, www_redirect=False)

    for part in (accounts, agents, policies, activity, oversight, system):
        app.include_router(part.router, prefix="/api/v1")
    app.include_router(agent_api.router, prefix="/agent/v1")
    app.include_router(_probes())
    door = add_mcp(app, svc)
    if settings.ui_dir is not None:
        add_ui(app, settings.ui_dir)
    return app
