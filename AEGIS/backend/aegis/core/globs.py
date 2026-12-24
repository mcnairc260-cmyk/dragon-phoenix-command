"""Safe wildcard matching.

- ``*``   matches inside one path part.
- ``**``  matches across parts.
- ``/**/`` matches one or more folders, or none: ``workspace:/**/.env`` also finds ``workspace:/.env``.
- ``/**`` at the end also matches the folder itself.
- ``?``   matches one character, but not ``/``.

Matching walks the text once and never goes back, so a hostile pattern or text cannot make it slow.
"""

from __future__ import annotations

import unicodedata
from functools import lru_cache

MAX_PATTERN = 512
_ANY, _STAR, _GLOBSTAR, _FOLDERS = object(), object(), object(), object()


def fold(text: str) -> str:
    """Ignore letter case and Unicode variants. Used only for rules that make things stricter."""
    return unicodedata.normalize("NFKC", text).casefold()


def _tokens(pattern: str) -> list[object]:
    out: list[object] = []
    index = 0
    while index < len(pattern):
        char = pattern[index]
        if char == "*":
            end = index
            while end < len(pattern) and pattern[end] == "*":
                end += 1
            at_part_start = index == 0 or pattern[index - 1] == "/"
            if end - index == 1:
                out.append(_STAR)
            elif at_part_start and end < len(pattern) and pattern[end] == "/":
                out.append(_FOLDERS)
                end += 1
            else:
                out.append(_GLOBSTAR)
            index = end
            continue
        out.append(_ANY if char == "?" else char)
        index += 1
    return out


class _Matcher:
    """Each bit of ``states`` is one position in the pattern that the text can be at."""

    __slots__ = ("any", "end", "folders", "literal", "loose", "optional", "star")

    def __init__(self, pattern: str) -> None:
        self.literal: dict[str, int] = {}
        self.any = self.star = self.loose = self.folders = 0
        tokens = _tokens(pattern)
        for position, token in enumerate(tokens):
            bit = 1 << position
            if token is _GLOBSTAR:
                self.loose |= bit
            elif token is _FOLDERS:
                self.loose |= bit
                self.folders |= bit
            elif token is _STAR:
                self.star |= bit
            elif token is _ANY:
                self.any |= bit
            else:
                self.literal[str(token)] = self.literal.get(str(token), 0) | bit
        self.optional = self.star | self.loose
        self.end = 1 << len(tokens)

    def match(self, text: str) -> bool:
        states = 1
        states |= (states & self.optional) << 1
        for char in text:
            step = states & self.literal.get(char, 0)
            stay = states & self.loose
            if char == "/":
                step |= states & self.folders
            else:
                step |= states & self.any
                stay |= states & self.star
            # "/**/" may only be skipped before it has taken any text, so its skip is not added
            # again here: a text such as "/xy" must not match "/**/y".
            moved = step << 1
            states = moved | stay
            states |= (states & (self.optional & ~self.folders)) << 1
            states |= (moved & self.folders) << 1
            if not states:
                return False
        return bool(states & self.end)


@lru_cache(maxsize=4096)
def _matchers(pattern: str) -> tuple[_Matcher, ...]:
    if len(pattern) > MAX_PATTERN:
        raise ValueError("pattern is too long")
    out = [_Matcher(pattern)]
    if pattern.endswith("/**") and len(pattern) > 3:
        out.append(_Matcher(pattern[:-3]))
    return tuple(out)


def matches(pattern: str, text: str, *, fuzzy: bool = False) -> bool:
    if fuzzy:
        pattern, text = fold(pattern), fold(text)
    return any(m.match(text) for m in _matchers(pattern))


def matches_any(patterns: list[str] | tuple[str, ...], text: str, *, fuzzy: bool = False) -> bool:
    return any(matches(p, text, fuzzy=fuzzy) for p in patterns)
