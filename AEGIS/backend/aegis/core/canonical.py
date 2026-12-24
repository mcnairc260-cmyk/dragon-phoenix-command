"""Canonical JSON: one exact byte form for each value.

Approvals, permits and audit records all depend on hashes. A hash is only useful when the same
value always gives the same bytes, so every hash in AEGIS goes through this module.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from typing import Any


class CanonicalizationError(ValueError):
    """The value has no safe canonical form."""


def _check(value: Any, depth: int = 0) -> None:
    if depth > 32:
        raise CanonicalizationError("value is nested too deeply")
    if value is None or isinstance(value, bool | int):
        return
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise CanonicalizationError("NaN and infinity are not allowed")
        return
    if isinstance(value, str):
        _check_text(value)
        return
    if isinstance(value, Mapping):
        for key, item in value.items():
            if not isinstance(key, str):
                raise CanonicalizationError("object keys must be strings")
            _check_text(key)
            _check(item, depth + 1)
        return
    if isinstance(value, Sequence) and not isinstance(value, bytes | bytearray):
        for item in value:
            _check(item, depth + 1)
        return
    raise CanonicalizationError(f"type {type(value).__name__} has no canonical form")


def _check_text(value: str) -> None:
    if "\x00" in value:
        raise CanonicalizationError("NUL characters are not allowed")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise CanonicalizationError("text is not valid Unicode") from exc


def canonical_json(value: Any) -> bytes:
    """Return the canonical UTF-8 bytes of a JSON value."""
    _check(value)
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")


def canonical_text(value: Any) -> str:
    return canonical_json(value).decode("utf-8")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def content_hash(value: Any) -> str:
    """SHA-256 of the canonical form."""
    return sha256_hex(canonical_json(value))
