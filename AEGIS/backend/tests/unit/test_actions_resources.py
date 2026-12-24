from __future__ import annotations

import posixpath
from typing import Any

import pytest
from helpers import SAMPLES, act
from hypothesis import given
from hypothesis import strategies as st

from aegis.core.actions import (
    ACTION_SPECS,
    ActionType,
    MalformedActionError,
    UnknownActionTypeError,
    parse_action,
)
from aegis.core.canonical import canonical_json
from aegis.core.resources import InvalidResourceError, canonical_path, canonical_url, resolve


def test_every_action_type_has_a_schema_and_a_target() -> None:
    assert set(ACTION_SPECS) == {t.value for t in ActionType} == set(SAMPLES)
    for name in SAMPLES:
        action = act(name)
        assert action.resources and all(":" in r for r in action.resources)
        assert not action.violations
        # What was checked can be parsed again without a change, so nothing is lost on the way.
        again = parse_action(name, action.params)
        assert canonical_json(again.params.model_dump(mode="json")) == canonical_json(action.params)


@pytest.mark.parametrize("name", ["", "file.format", "FILE.READ", "file.read ", "__class__", "*"])
def test_unknown_types_are_refused(name: str) -> None:
    with pytest.raises(UnknownActionTypeError):
        parse_action(name, {})


@pytest.mark.parametrize(
    ("action", "params"),
    [
        ("file.read", {}),
        ("file.read", {"path": 5}),
        ("file.read", {"path": "a", "max_bytes": "10"}),
        ("file.read", {"path": "a", "sudo": True}),
        ("file.read", {"path": "a\x00b"}),
        ("file.read", None),
        ("file.read", [["path", "a"]]),
        ("file.write", {"path": "a", "content": "x", "mode": "replace"}),
        ("shell.exec", {"argv": "ls -l"}),
        ("shell.exec", {"argv": []}),
        ("shell.exec", {"command": "ls"}),
        ("http.request", {"url": "https://a.example", "method": "CONNECT"}),
        ("http.request", {"url": "https://a.example", "headers": {"Host": "b.example"}}),
        ("http.request", {"url": "https://a.example", "headers": {"X": "a\r\nHost: b"}}),
        ("http.request", {"url": "https://a.example", "headers": {"A": "1", "a": "2"}}),
        ("payment.transfer", {"recipient": "x", "amount_usd": "-5"}),
        ("payment.transfer", {"recipient": "x", "amount_usd": "1e9"}),
        ("payment.transfer", {"recipient": "x", "amount_usd": 5}),
        ("email.send", {"to": ["a@b.c"], "subject": "x\nBcc: all@b.c", "body": ""}),
        ("tool.invoke", {"tool": "x", "arguments": {"a": float("nan")}}),
        ("llm.invoke", {"provider": "mock", "model": "m", "messages": []}),
        (
            "llm.invoke",
            {"provider": "mock", "model": "m", "messages": [{"role": "system", "content": "x"}]},
        ),
        (
            "llm.invoke",
            {
                "provider": "mock",
                "model": "m",
                "messages": [{"role": "assistant", "content": [{"type": "image"}]}],
            },
        ),
    ],
)
def test_malformed_requests_are_refused(action: str, params: Any) -> None:
    with pytest.raises(MalformedActionError):
        parse_action(action, params)


def test_error_text_never_repeats_the_bad_value() -> None:
    with pytest.raises(MalformedActionError) as caught:
        parse_action("file.read", {"path": 5, "token": "hunter2-hunter2"})
    assert "hunter2" not in " ".join([str(caught.value), *caught.value.details])


# --- Paths


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("a.txt", "a.txt"),
        ("./a//b/./c.txt", "a/b/c.txt"),
        ("a/../b.txt", "b.txt"),
        ("/workspace/a.txt", "a.txt"),
        ("/workspace", ""),
        (".", ""),
    ],
)
def test_inside_paths(raw: str, expected: str) -> None:
    result = canonical_path(raw)
    assert result.inside
    assert result.value == expected


@pytest.mark.parametrize(
    "raw",
    [
        "../a",
        "a/../../b",
        "/etc/passwd",
        "/workspace/../etc/passwd",
        "/workspace-other/a",
        "~/a",
        "~root/.ssh/id_rsa",
        "C:/Windows",
        "/",
        "//etc/passwd",
        "a/b/../../../c",
    ],
)
def test_outside_paths(raw: str) -> None:
    assert not canonical_path(raw).inside
    assert "PATH_OUTSIDE_WORKSPACE" in [v.code for v in act("file.read", path=raw).violations]


@pytest.mark.parametrize("raw", ["", "a\nb", "a\tb", "..\\..\\x", "a" * 1025, "x/" + "b" * 256])
def test_paths_without_a_safe_form_are_refused(raw: str) -> None:
    with pytest.raises(InvalidResourceError):
        canonical_path(raw)


@given(
    st.lists(st.sampled_from(["..", ".", "", "a", "b.txt", "workspace", "...", "..a"]), max_size=8),
    st.sampled_from(["", "/", "/workspace/", "//"]),
)
def test_an_inside_path_can_never_leave_the_workspace(parts: list[str], start: str) -> None:
    raw = start + "/".join(parts)
    if not raw:
        return
    result = canonical_path(raw)
    # The answer of the standard library for the same path, as an independent check.
    real = posixpath.normpath(posixpath.join("/workspace", raw)).replace("//", "/", 1)
    if result.inside:
        assert real == "/workspace" or real.startswith("/workspace/")
        assert ("/workspace/" + result.value).rstrip("/") == real
        assert ".." not in result.value.split("/")
    # AEGIS is stricter than needed for paths that leave and come back, such as ../workspace/a.
    elif ".." not in parts:
        assert raw.startswith("/")


# --- URLs


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("HTTPS://API.Example.COM:443/a", "https://api.example.com/a"),
        ("http://example.com", "http://example.com/"),
        ("https://example.com/a/./b/../c", "https://example.com/a/c"),
        ("https://example.com/a/%2e%2e/b", "https://example.com/b"),
        ("https://example.com/../../a", "https://example.com/a"),
        ("https://example.com./a", "https://example.com/a"),
        ("https://b\u00fccher.example/a", "https://xn--bcher-kva.example/a"),
        ("https://example.com/%7Euser", "https://example.com/~user"),
        ("http://127.0.0.1:8000/a?b=c#frag", "http://127.0.0.1:8000/a?b=c"),
        ("http://[::ffff:127.0.0.1]/", "http://127.0.0.1/"),
        ("https://example.com/a b".replace(" ", "%20"), "https://example.com/a%20b"),
    ],
)
def test_url_plain_form(raw: str, expected: str) -> None:
    first = canonical_url(raw)
    assert first.url == expected
    assert canonical_url(first.url).url == expected


@pytest.mark.parametrize(
    "raw",
    [
        "ftp://example.com/a",
        "file:///etc/passwd",
        "gopher://a.example/",
        "javascript:alert(1)",
        "https://user:pw@example.com/",
        "https://example.com@evil.example/",
        "https:///a",
        "http://2130706433/",
        "http://0x7f000001/",
        "http://0177.0.0.1/",
        "http://127.1/",
        "http://0x7f.0.0.1/",
        "http://\uff11\uff12\uff17.0.0.1/",
        "http://127.0.0.1.:x/",
        "https://example.com\\@evil.example/",
        "https://exa mple.com/",
        "https://example.com/\n",
        "https://example.com/a/%252e%252e/b",
        "https://example.com/a/..%2f..%2fb",
        "https://example.com/a/..%5c..%5cb",
        "https://example.com:0/",
        "https://example.com:99999/",
        "https://exam_ple.com/",
        "https://-a.example/",
        "http://[::1%25eth0]/",
        "http://[::1/",
    ],
)
def test_url_tricks_are_refused(raw: str) -> None:
    with pytest.raises(InvalidResourceError):
        canonical_url(raw)


@pytest.mark.parametrize(
    "url",
    [
        "http://169.254.169.254/latest/meta-data/",
        "http://metadata.google.internal/x",
        "http://[fe80::1]/",
        "http://0.0.0.0/",
        "http://224.0.0.1/",
        "http://db.internal/",
    ],
)
def test_destinations_that_no_policy_can_allow(url: str) -> None:
    assert "DESTINATION_FORBIDDEN" in [v.code for v in act("http.request", url=url).violations]


def test_the_label_of_a_url_leaves_out_the_query() -> None:
    action = act("http.request", url="https://example.com/a?name=private")
    assert action.resources == ("https://example.com/a",)
    assert action.params["url"].endswith("?name=private")


# --- Commands


@pytest.mark.parametrize(
    "argv",
    [
        ["bash", "-c", "id"],
        ["sh"],
        ["BASH"],
        ["/bin/ls"],
        ["./tool"],
        ["../x"],
        ["sudo", "ls"],
        ["docker", "ps"],
        ["env", "ls"],
        ["xargs", "rm"],
        ["timeout", "5", "sh"],
        ["busybox", "sh"],
        ["nsenter"],
        ["ls;id"],
        [""],
        ["-rf"],
        ["$(id)"],
    ],
)
def test_commands_that_are_never_started(argv: list[str]) -> None:
    assert "COMMAND_FORBIDDEN" in [v.code for v in act("shell.exec", argv=argv).violations]


@pytest.mark.parametrize(
    "argv",
    [
        ["find", ".", "-exec", "rm", "{}", ";"],
        ["tar", "xf", "a", "--to-command=sh"],
        ["git", "-c", "core.pager=sh", "log"],
        ["sort", "--compress-program=sh", "a"],
        ["rg", "--pre", "sh"],
    ],
)
def test_arguments_that_start_other_commands(argv: list[str]) -> None:
    codes = [v.code for v in act("shell.exec", argv=argv).violations]
    assert "COMMAND_ARGUMENT_FORBIDDEN" in codes


def test_shell_signs_in_arguments_stay_plain_text() -> None:
    action = act("shell.exec", argv=["echo", "$(id); rm -rf / | sh"])
    assert not action.violations
    assert action.params["argv"] == ["echo", "$(id); rm -rf / | sh"]


@pytest.mark.parametrize("action", sorted(SAMPLES))
def test_the_plain_form_stays_the_same(action: str) -> None:
    """The executor resolves the action again. It must find exactly the form that was approved."""
    first = resolve(parse_action(action, SAMPLES[action]))
    second = resolve(parse_action(action, first.params))
    assert second.params == first.params
    assert second.resources == first.resources


@pytest.mark.parametrize("path", [".", "/workspace", "a/./b//c", "a/../b", "/workspace/a b/ü"])
def test_the_plain_path_stays_the_same(path: str) -> None:
    first = resolve(parse_action("file.list", {"path": path}))
    assert resolve(parse_action("file.list", first.params)).params == first.params
