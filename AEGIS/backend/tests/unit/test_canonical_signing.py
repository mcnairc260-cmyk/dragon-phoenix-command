from __future__ import annotations

import json

import pytest
from hypothesis import given
from hypothesis import strategies as st

from aegis.core.canonical import CanonicalizationError, canonical_json, content_hash
from aegis.core.signing import PURPOSE_PERMIT, PURPOSE_RESULT, sign, verify

KEY = b"k" * 32
text = st.text(st.characters(exclude_categories=["Cs"], exclude_characters="\x00"), max_size=20)
json_values = st.recursive(
    st.none() | st.booleans() | st.integers(-(2**53), 2**53) | text,
    lambda inner: st.lists(inner, max_size=4) | st.dictionaries(text, inner, max_size=4),
    max_leaves=12,
)


@given(json_values)
def test_canonical_json_round_trip_keeps_the_hash(value: object) -> None:
    assert content_hash(json.loads(canonical_json(value))) == content_hash(value)


def test_key_order_does_not_matter() -> None:
    assert canonical_json({"b": 1, "a": 2}) == canonical_json({"a": 2, "b": 1}) == b'{"a":2,"b":1}'


@pytest.mark.parametrize(
    "bad",
    [
        float("nan"),
        float("inf"),
        "a\x00b",
        "\ud800",
        {1: "x"},
        {"a": object()},
        {"a": {1, 2}},
        b"x",
    ],
)
def test_values_without_one_clear_form_are_refused(bad: object) -> None:
    with pytest.raises(CanonicalizationError):
        canonical_json(bad)


def test_very_deep_values_are_refused() -> None:
    value: object = 1
    for _ in range(40):
        value = [value]
    with pytest.raises(CanonicalizationError):
        canonical_json(value)


@given(json_values.filter(lambda v: isinstance(v, dict)), json_values)
def test_signature_binds_the_whole_payload(payload: dict[str, object], other: object) -> None:
    signature = sign(KEY, PURPOSE_PERMIT, payload)
    assert verify(KEY, PURPOSE_PERMIT, payload, signature)
    changed = {**payload, "extra-field": other}
    assert not verify(KEY, PURPOSE_PERMIT, changed, signature)


def test_signature_binds_the_key_and_the_purpose() -> None:
    signature = sign(KEY, PURPOSE_PERMIT, {"a": 1})
    assert not verify(b"x" * 32, PURPOSE_PERMIT, {"a": 1}, signature)
    assert not verify(KEY, PURPOSE_RESULT, {"a": 1}, signature)
    assert not verify(KEY, PURPOSE_PERMIT, {"a": 1}, "")
    assert not verify(KEY, PURPOSE_PERMIT, {"a": 1}, "é" * 64)
