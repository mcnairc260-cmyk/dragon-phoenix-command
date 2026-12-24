from __future__ import annotations

import itertools
import re
import time

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from aegis.core.globs import MAX_PATTERN, matches


def oracle(pattern: str, text: str) -> bool:
    """An independent version of the same rules, made with a regular expression."""

    def build(source: str) -> str:
        out = ""
        index = 0
        while index < len(source):
            if source[index] == "*":
                end = index
                while end < len(source) and source[end] == "*":
                    end += 1
                part_start = index == 0 or source[index - 1] == "/"
                if end - index == 1:
                    out += "[^/]*"
                elif part_start and end < len(source) and source[end] == "/":
                    out += "(?:.*/)?"
                    end += 1
                else:
                    out += ".*"
                index = end
                continue
            out += "[^/]" if source[index] == "?" else re.escape(source[index])
            index += 1
        return out

    options = [build(pattern)]
    if pattern.endswith("/**") and len(pattern) > 3:
        options.append(build(pattern[:-3]))
    return any(re.fullmatch(o, text, re.DOTALL) for o in options)


def test_every_short_pattern_and_text() -> None:
    def words(letters: str, longest: int) -> list[str]:
        return [
            "".join(w)
            for size in range(longest + 1)
            for w in itertools.product(letters, repeat=size)
        ]

    wrong = [
        (pattern, text)
        for pattern in words("a/*", 5)
        for text in words("a/", 5)
        if matches(pattern, text) != oracle(pattern, text)
    ]
    assert wrong == []


@settings(max_examples=1500)
@given(st.text("ab/*?", max_size=9), st.text("ab/", max_size=9))
def test_same_answer_as_the_oracle(pattern: str, text: str) -> None:
    assert matches(pattern, text) == oracle(pattern, text)


@pytest.mark.parametrize(
    ("pattern", "text", "expected"),
    [
        ("workspace:/**/.env", "workspace:/.env", True),
        ("workspace:/**/.env", "workspace:/a/b/.env", True),
        ("workspace:/**/.env", "workspace:/a/x.env", False),
        ("workspace:/docs/**", "workspace:/docs", True),
        ("workspace:/docs/**", "workspace:/docs/a/b.txt", True),
        ("workspace:/docs/**", "workspace:/docs-private/a", False),
        ("workspace:/**", "workspace:/", True),
        ("workspace:/*.txt", "workspace:/a/b.txt", False),
        ("https://*.example.com/**", "https://evil.com/x.example.com/", False),
        ("https://api.example.com/**", "https://api.example.com.evil.com/", False),
    ],
)
def test_examples(pattern: str, text: str, expected: bool) -> None:
    assert matches(pattern, text) is expected


def test_fuzzy_matching_ignores_letter_case_and_unicode_variants() -> None:
    assert matches("workspace:/secrets/**", "workspace:/SECRETS/a", fuzzy=True)
    assert matches("workspace:/secrets/**", "workspace:/\uff53ecrets/a", fuzzy=True)
    assert not matches("workspace:/secrets/**", "workspace:/SECRETS/a")


def test_a_hostile_pattern_stays_fast() -> None:
    pattern = "*a" * (MAX_PATTERN // 2)
    started = time.perf_counter()
    assert not matches(pattern, "a" * 20_000 + "b")
    assert time.perf_counter() - started < 1.0


def test_a_very_long_pattern_is_refused() -> None:
    with pytest.raises(ValueError, match="too long"):
        matches("a" * (MAX_PATTERN + 1), "a")
