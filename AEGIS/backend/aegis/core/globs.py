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
from collections.abc import Iterable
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
                if not out or out[-1] is not _FOLDERS:  # "**/**/" says the same as "**/"
                    out.append(_FOLDERS)
                end += 1
            else:
                out.append(_GLOBSTAR)
            index = end
            continue
        out.append(_ANY if char == "?" else char)
        index += 1
    return out


class PatternSet:
    """Many patterns at once.

    Each bit of a state is one position in one pattern that the text can be at. ``feed`` can take
    a path piece by piece, so the names in one folder share the work for the folder.
    """

    __slots__ = (
        "_any",
        "_ends",
        "_folders",
        "_fuzzy",
        "_literal",
        "_loose",
        "_star",
        "_stars",
        "start",
    )

    def __init__(self, patterns: Iterable[str], *, fuzzy: bool = False) -> None:
        self._literal: dict[str, int] = {}
        self._any = self._star = self._loose = self._folders = self._ends = 0
        self._fuzzy = fuzzy
        starts = position = 0
        for pattern in patterns:
            if len(pattern) > MAX_PATTERN:
                raise ValueError("pattern is too long")
            text = fold(pattern) if fuzzy else pattern
            # "/**" at the end also matches the folder itself.
            whole = [text, text[:-3]] if text.endswith("/**") and len(text) > 3 else [text]
            for part in whole:
                starts |= 1 << position
                for token in _tokens(part):
                    self._add(token, 1 << position)
                    position += 1
                self._ends |= 1 << position
                position += 1
        self._stars = (self._star | self._loose) & ~self._folders
        self.start = self._skip(starts, starts)

    def _add(self, token: object, bit: int) -> None:
        if token is _GLOBSTAR:
            self._loose |= bit
        elif token is _FOLDERS:
            self._loose |= bit
            self._folders |= bit
        elif token is _STAR:
            self._star |= bit
        elif token is _ANY:
            self._any |= bit
        else:
            self._literal[str(token)] = self._literal.get(str(token), 0) | bit

    def _skip(self, states: int, new: int) -> int:
        """Wildcards can also stand for nothing, so step over them.

        "**/" may only be skipped before it has taken any text (``new``): a text such as "/xy" must
        not match "/**/y". Never more than one "**/" and then one "*" or "**" follow each other.
        """
        states |= (new & self._folders) << 1
        return states | (states & self._stars) << 1

    def feed(self, states: int, text: str) -> int:
        for char in fold(text) if self._fuzzy else text:
            if not states:
                return 0
            step = states & self._literal.get(char, 0)
            stay = states & self._loose
            if char == "/":
                step |= states & self._folders
            else:
                step |= states & self._any
                stay |= states & self._star
            states = self._skip(step << 1 | stay, step << 1)
        return states

    def accepts(self, states: int) -> bool:
        return bool(states & self._ends)

    def matches(self, text: str) -> bool:
        return self.accepts(self.feed(self.start, text))


@lru_cache(maxsize=4096)
def _single(pattern: str, fuzzy: bool) -> PatternSet:
    return PatternSet((pattern,), fuzzy=fuzzy)


def matches(pattern: str, text: str, *, fuzzy: bool = False) -> bool:
    return _single(pattern, fuzzy).matches(text)


def matches_any(patterns: list[str] | tuple[str, ...], text: str, *, fuzzy: bool = False) -> bool:
    return any(matches(p, text, fuzzy=fuzzy) for p in patterns)
