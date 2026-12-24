"""A command must see exactly the files that ``file.read`` would give without a question."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from helpers import BASE, act, agent, policy, rule
from hypothesis import example, given, settings
from hypothesis import strategies as st

from aegis.core.defaults import BASELINE, WORKSPACE_DEVELOPER
from aegis.core.policy import (
    Context,
    LoadedPolicy,
    Outcome,
    PolicyDocument,
    SessionFacts,
    SessionFlag,
    evaluate,
)
from aegis.core.visibility import View, visible_files

DEVELOPER = LoadedPolicy("dev", "dev", 1, WORKSPACE_DEVELOPER)


def context(**changes: Any) -> Context:
    return Context(
        **{"agent": agent(), "now": datetime(2026, 12, 24, 12, 0, tzinfo=UTC), **changes}
    )


def shows(path: str, *policies: LoadedPolicy, approved: bool = False, **changes: Any) -> bool:
    return View(visible_files(context(**changes), policies, approved=approved)).shows_path(path)


@pytest.mark.parametrize(
    ("path", "visible"),
    [
        ("notes.txt", True),
        ("src/app/main.py", True),
        (".env", False),
        ("config/.env.local", False),
        ("deep/er/.ENV", False),
        ("server.key", False),
        (".ssh/config", False),
        ("a/.ssh/known/hosts", False),
        ("credentials.json", False),
        ("secrets/db.txt", False),  # restricted: file.read would ask a person first
        ("my-secret-plan.txt", False),
    ],
)
def test_default_policies(path: str, visible: bool) -> None:
    assert shows(path, BASE, DEVELOPER) is visible


def test_an_approval_opens_only_the_files_that_need_one() -> None:
    assert shows("secrets/db.txt", BASE, DEVELOPER, approved=True)
    assert not shows(".env", BASE, DEVELOPER, approved=True)
    assert not shows("secrets/server.key", BASE, DEVELOPER, approved=True)


def test_silence_hides() -> None:
    only_docs = policy("docs", rules=[rule("ALLOW", "file.read", resources=["workspace:/docs/**"])])
    assert shows("docs/a.txt", BASE, only_docs)
    assert not shows("src/a.txt", BASE, only_docs)
    assert not shows("src/a.txt", BASE, only_docs, approved=True)
    assert not shows("docs/a.txt", BASE)
    commands_only = policy("sh", rules=[rule("ALLOW", "shell.exec", resources=["**"])])
    assert not shows("docs/a.txt", BASE, commands_only)


def test_the_registered_resources_count_too() -> None:
    limited = agent(permitted_resources=("workspace:/docs/**", "command:*"))
    assert shows("docs/a.txt", BASE, DEVELOPER, agent=limited)
    assert not shows("src/a.txt", BASE, DEVELOPER, agent=limited)
    assert not shows("DOCS/a.txt", BASE, DEVELOPER, agent=limited)


def test_flags_and_time_count_too() -> None:
    tainted = policy(
        "t",
        rules=[
            rule("ALLOW", "file.read", id="a", resources=["**"]),
            rule(
                "DENY",
                "file.read",
                id="b",
                resources=["workspace:/private/**"],
                when={"session_flags": ["INJECTION_SUSPECTED"]},
            ),
            rule(
                "DENY",
                "file.read",
                id="c",
                resources=["workspace:/night/**"],
                when={"time_window": {"start": "22:00", "end": "06:00"}},
            ),
        ],
    )
    flags = SessionFacts(flags=frozenset({SessionFlag.INJECTION_SUSPECTED}))
    assert shows("private/a", tainted)
    assert not shows("private/a", tainted, session=flags)
    assert shows("night/a", tainted)
    assert not shows("night/a", tainted, now=datetime(2026, 12, 24, 23, 0, tzinfo=UTC))


# --- The same answer as the policy engine, for every policy and every path

NAMES = st.sampled_from(["a", "b", "docs", "Docs", "secret", "x.key", ".env", "ÄB", "public"])
PATHS = st.lists(NAMES, min_size=1, max_size=4).map("/".join)
PATTERNS = st.sampled_from(
    [
        "**",
        "workspace:/**",
        "workspace:/docs/**",
        "workspace:/**/*.key",
        "workspace:/**/.env",
        "workspace:/*",
        "workspace:/a/?/**",
        "workspace:/**/docs/**",
        "workspace:/**/b",
        "command:*",
    ]
)
LEVELS = st.sampled_from(["public", "internal", "confidential", "restricted"])
RULES = st.builds(
    lambda effect, actions, resources, when, roles: {
        "effect": effect,
        "actions": actions,
        "resources": resources,
        "when": when,
        "roles": roles,
    },
    st.sampled_from(["ALLOW", "ALLOW", "REQUIRE_APPROVAL", "DENY", "QUARANTINE"]),
    st.sampled_from([["*"], ["file.*"], ["file.read"], ["file.write"], ["shell.exec"]]),
    st.lists(PATTERNS, min_size=1, max_size=3),
    st.fixed_dictionaries(
        {},
        optional={
            "sensitivity_at_least": LEVELS,
            "sensitivity_at_most": LEVELS,
            "side_effect": st.booleans(),
            "session_flags": st.just(["SENSITIVE_READ"]),
            "commands": st.just(["cat"]),
        },
    ),
    st.sampled_from([None, ["developer"], ["other"]]),
)
DOCUMENTS = st.builds(
    lambda rules, levels: PolicyDocument.model_validate(
        {
            "rules": [{"id": f"r{i}", **r} for i, r in enumerate(rules)],
            "sensitivity": [{"pattern": p, "level": level} for p, level in levels],
        }
    ),
    st.lists(RULES, max_size=5),
    st.lists(st.tuples(PATTERNS, LEVELS), max_size=4),
)


@settings(max_examples=600, deadline=None)
@example(  # an approval opens every file that the rule asks about, also with another spelling
    documents=[
        PolicyDocument.model_validate(
            {
                "rules": [
                    {
                        "id": "ask",
                        "effect": "REQUIRE_APPROVAL",
                        "actions": ["*"],
                        "resources": ["workspace:/docs/**"],
                    }
                ]
            }
        )
    ],
    path="Docs",
    permitted=["**"],
    flagged=False,
    with_baseline=False,
)
@given(
    documents=st.lists(DOCUMENTS, min_size=1, max_size=3),
    path=PATHS,
    permitted=st.lists(PATTERNS, min_size=1, max_size=2),
    flagged=st.booleans(),
    with_baseline=st.booleans(),
)
def test_commands_and_file_read_always_agree(
    documents: list[PolicyDocument],
    path: str,
    permitted: list[str],
    flagged: bool,
    with_baseline: bool,
) -> None:
    policies = [LoadedPolicy(str(i), str(i), 1, d) for i, d in enumerate(documents)]
    if with_baseline:
        policies.insert(0, LoadedPolicy("base", "base", 1, BASELINE, baseline=True))
    ctx = context(
        agent=agent(permitted_resources=tuple(permitted)),
        session=SessionFacts(flags=frozenset({SessionFlag.SENSITIVE_READ} if flagged else ())),
    )
    outcome = evaluate(act("file.read", path=path), ctx, policies).outcome
    for approved in (False, True):
        seen = View(visible_files(ctx, policies, approved=approved)).shows_path(path)
        assert seen is (
            outcome.rank <= (Outcome.REQUIRE_APPROVAL if approved else Outcome.ALLOW).rank
        )
