"""Integrity codes for approvals, permits and audit records.

This module only calls HMAC-SHA256 from the Python standard library. It adds a purpose label to
each message, so a code that is valid for one purpose is never valid for another.
"""

from __future__ import annotations

import hashlib
import hmac
from collections.abc import Mapping
from typing import Any

from .canonical import canonical_json

PURPOSE_APPROVAL_REQUEST = "aegis.approval.request.v1"
PURPOSE_APPROVAL_GRANT = "aegis.approval.grant.v1"
PURPOSE_PERMISSION_RULE = "aegis.permission-rule.v1"
PURPOSE_PERMIT = "aegis.permit.v1"
PURPOSE_CONTROL = "aegis.control.v1"
PURPOSE_RESULT = "aegis.result.v1"
PURPOSE_AUDIT = "aegis.audit.v1"
PURPOSE_AUDIT_ANCHOR = "aegis.audit-anchor.v1"


def sign(key: bytes, purpose: str, payload: Mapping[str, Any]) -> str:
    message = canonical_json({"payload": payload, "purpose": purpose})
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def verify(key: bytes, purpose: str, payload: Mapping[str, Any], signature: str) -> bool:
    expected = sign(key, purpose, payload)
    return hmac.compare_digest(expected.encode("ascii"), signature.encode("utf-8", "replace"))
