"""Errors that people and programs can act on."""

from __future__ import annotations

from typing import Any


class AegisError(Exception):
    status = 400
    code = "BAD_REQUEST"

    def __init__(self, message: str, *, code: str | None = None, details: Any = None) -> None:
        super().__init__(message)
        self.message = message
        self.code = code or type(self).code
        self.details = details


class NotFoundError(AegisError):
    status = 404
    code = "NOT_FOUND"


class ConflictError(AegisError):
    status = 409
    code = "CONFLICT"


class NotSignedInError(AegisError):
    status = 401
    code = "NOT_SIGNED_IN"


class ForbiddenError(AegisError):
    status = 403
    code = "FORBIDDEN"


class TooManyRequestsError(AegisError):
    status = 429
    code = "TOO_MANY_REQUESTS"


class UnavailableError(AegisError):
    status = 503
    code = "UNAVAILABLE"
