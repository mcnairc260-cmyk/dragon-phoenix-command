"""Find and remove secrets and personal data.

Pattern matching finds common secret formats. It does not find every secret. Treat it as one
layer, not as a guarantee.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

MAX_SCAN_CHARS = 1_200_000


@dataclass(frozen=True)
class SecretMatch:
    kind: str
    start: int
    end: int


# (kind, pattern, group that holds the secret). Each repeat has a limit or a simple character
# class, so matching time grows in line with the text length.
_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str], int], ...] = (
    ("aegis_agent_token", re.compile(r"\baegis_agt_[A-Za-z0-9]{8,32}_[A-Za-z0-9_-]{20,100}"), 0),
    ("anthropic_api_key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{16,200}"), 0),
    (
        "openai_api_key",
        re.compile(r"\bsk-(?!ant-)(?:proj-|svcacct-|synthetic-)?[A-Za-z0-9_-]{20,200}"),
        0,
    ),
    ("aws_access_key_id", re.compile(r"\b(?:AKIA|ASIA|AGPA|AIDA|AROA|ANPA)[A-Z0-9]{16}\b"), 0),
    (
        "github_token",
        re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,255}|github_pat_[A-Za-z0-9_]{30,255})"),
        0,
    ),
    ("gitlab_token", re.compile(r"\bglpat-[A-Za-z0-9_-]{18,64}"), 0),
    ("slack_token", re.compile(r"\bxox[abeoprs]-[A-Za-z0-9-]{10,250}"), 0),
    ("stripe_key", re.compile(r"\b(?:sk|rk|whsec)_(?:live_|test_)?[A-Za-z0-9]{20,200}"), 0),
    ("google_api_key", re.compile(r"\bAIza[A-Za-z0-9_-]{35}"), 0),
    ("npm_token", re.compile(r"\bnpm_[A-Za-z0-9]{30,64}"), 0),
    (
        "jwt",
        re.compile(
            r"\beyJ[A-Za-z0-9_-]{10,2000}\.eyJ[A-Za-z0-9_-]{10,4000}\.[A-Za-z0-9_-]{10,1000}"
        ),
        0,
    ),
    ("bearer_token", re.compile(r"(?i)\b(?:bearer|basic)\s{1,4}([A-Za-z0-9._~+/=-]{16,4000})"), 1),
    (
        "url_password",
        re.compile(r"(?i)\b[a-z][a-z0-9+.-]{1,30}://[^\s:/@]{1,200}:([^\s/@]{1,200})@"),
        1,
    ),
    (
        "assigned_secret",
        re.compile(
            r"(?i)(?:api[_-]?key|access[_-]?key|secret[_-]?key|client[_-]?secret|private[_-]?key|secret"
            r"|auth[_-]?token|access[_-]?token|refresh[_-]?token|token|password|passwd|pwd|passphrase)"
            r"[\"']?\s{0,4}[:=]\s{0,4}[\"']?([^\s\"',;&<>{}\[\]]{8,400})"
        ),
        1,
    ),
)

_PLACEHOLDER = re.compile(
    r"(?i)^(?:x{4,}|\*{3,}|\.{3,}|<.*|\$\{?.*|%.*%|your[_-].*|change[_-]?me.*|placeholder.*|"
    r"example|none|null|true|false|undefined|required|optional|string|\[?redacted.*)$"
)

_EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,190}\.[A-Za-z]{2,24}\b")
_PHONE = re.compile(
    r"(?<![\w.])(?:\+\d{1,3}[ .-]?)?(?:\(\d{3}\)|\d{3})[ .-]\d{3}[ .-]\d{4}(?![\w])"
)
_US_SSN = re.compile(r"(?<![\w-])\d{3}-\d{2}-\d{4}(?![\w-])")
_CARD = re.compile(r"(?<![\w-])\d(?:[ -]?\d){12,18}(?![\w-])")

_SECRET_KEY = re.compile(
    r"(?i)^(?:.*[_-])?(?:authorization|proxy-authorization|cookie|set-cookie|password|passwd|pwd|secret|"
    r"api[_-]?key|x-api-key|access[_-]?key|private[_-]?key|client[_-]?secret|token|auth|"
    r"credential|credentials|session[_-]?token|passphrase)$"
)


_KEY_BEGIN = re.compile(r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----")
_KEY_END = re.compile(r"-----END [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----")
_KEY_LENGTH = 16_000


def _private_keys(text: str) -> list[SecretMatch]:
    """Find key blocks. Each step moves forward, so a text full of false headers stays cheap."""
    found: list[SecretMatch] = []
    position = 0
    while begin := _KEY_BEGIN.search(text, position):
        limit = min(len(text), begin.end() + _KEY_LENGTH)
        end = _KEY_END.search(text, begin.end(), limit)
        position = end.end() if end else limit
        found.append(SecretMatch("private_key", begin.start(), position))
    return found


def find_secrets(text: str) -> list[SecretMatch]:
    """Return non-overlapping secret matches, in order."""
    text = text[:MAX_SCAN_CHARS]
    found = _private_keys(text)
    for kind, pattern, group in _SECRET_PATTERNS:
        for match in pattern.finditer(text):
            start, end = match.span(group)
            value = match.group(group)
            if kind == "assigned_secret" and _PLACEHOLDER.match(value):
                continue
            if any(start < m.end and end > m.start for m in found):
                continue
            found.append(SecretMatch(kind, start, end))
    return sorted(found, key=lambda m: m.start)


def redact_secrets(text: str) -> tuple[str, list[str]]:
    """Replace each secret with a label. Return the new text and the kinds that were found."""
    matches = find_secrets(text)
    if not matches:
        return text, []
    out: list[str] = []
    position = 0
    for match in matches:
        out.append(text[position : match.start])
        out.append(f"[REDACTED:{match.kind}]")
        position = match.end
    out.append(text[position:])
    return "".join(out), sorted({m.kind for m in matches})


def _luhn_ok(digits: str) -> bool:
    total = 0
    for index, char in enumerate(reversed(digits)):
        value = int(char)
        if index % 2:
            value = value * 2 - 9 if value > 4 else value * 2
        total += value
    return total % 10 == 0


def redact_personal_data(text: str) -> str:
    def card(match: re.Match[str]) -> str:
        digits = re.sub(r"\D", "", match.group(0))
        return "[REDACTED:card_number]" if _luhn_ok(digits) else match.group(0)

    text = _EMAIL.sub("[REDACTED:email]", text)
    text = _US_SSN.sub("[REDACTED:national_id]", text)
    text = _CARD.sub(card, text)
    return _PHONE.sub("[REDACTED:phone]", text)


def redact_text(text: str) -> str:
    return redact_personal_data(redact_secrets(text)[0])


def shorten(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return f"{text[:limit]}... [{len(text) - limit} more characters]"


def sanitize(
    value: Any, *, max_text: int = 500, personal_data: bool = True, _depth: int = 0
) -> Any:
    """Return a copy that is safe to store in logs: no secrets, short text, limited size."""
    if _depth > 8:
        return "[too deep]"
    if isinstance(value, str):
        clean = redact_secrets(value)[0]
        if personal_data:
            clean = redact_personal_data(clean)
        return shorten(clean, max_text)
    if value is None or isinstance(value, bool | int | float):
        return value
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= 60:
                out["..."] = f"{len(value) - 60} more fields"
                break
            name = shorten(str(key), 100)
            if _SECRET_KEY.match(name) and isinstance(item, str) and item:
                out[name] = "[REDACTED:field]"
            else:
                out[name] = sanitize(
                    item, max_text=max_text, personal_data=personal_data, _depth=_depth + 1
                )
        return out
    if isinstance(value, Sequence) and not isinstance(value, bytes | bytearray):
        items = [
            sanitize(item, max_text=max_text, personal_data=personal_data, _depth=_depth + 1)
            for item in value[:40]
        ]
        if len(value) > 40:
            items.append(f"[{len(value) - 40} more items]")
        return items
    return f"[{type(value).__name__}]"


def mask_for_review(value: Any) -> tuple[Any, list[str]]:
    """Return the full value for an approver, with secret text masked.

    The approver sees every character except the secrets. The second item lists what was masked.
    """
    kinds: set[str] = set()

    def walk(item: Any) -> Any:
        if isinstance(item, str):
            text, found = redact_secrets(item)
            kinds.update(found)
            return text
        if isinstance(item, Mapping):
            out: dict[str, Any] = {}
            for key, child in item.items():
                if _SECRET_KEY.match(str(key)) and isinstance(child, str) and child:
                    kinds.add("secret_field")
                    out[key] = "[REDACTED:field]"
                else:
                    out[key] = walk(child)
            return out
        if isinstance(item, list | tuple):
            return [walk(child) for child in item]
        return item

    return walk(value), sorted(kinds)
