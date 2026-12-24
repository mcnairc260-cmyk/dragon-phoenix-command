from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from helpers import ALLOW_ALL, BASE, SAMPLES, act, agent, decide, policy, rule
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from aegis.core.defaults import READ_ONLY, WORKSPACE_DEVELOPER
from aegis.core.detection import Detector, Finding, Severity
from aegis.core.policy import (
    LoadedPolicy,
    Outcome,
    PermissionRule,
    PolicyDocument,
    Sensitivity,
    SessionFacts,
    SessionFlag,
    TimeWindow,
    UsageFacts,
)
from aegis.core.pricing import PriceBook, most_input_tokens, worst_case
from aegis.core.reasons import ReasonCode
from aegis.core.risk import Factor, RiskConfig, RiskInput, RiskLevel, assess

# --- Silence is a no


@pytest.mark.parametrize("name", list(SAMPLES))
def test_without_a_policy_every_action_is_denied(name: str) -> None:
    decision = decide(act(name), BASE)
    assert decision.outcome is Outcome.DENY
    assert "NO_POLICY_ASSIGNED" in decision.codes
    assert decision.explanation


@pytest.mark.parametrize("name", list(SAMPLES))
def test_a_policy_with_no_matching_rule_denies(name: str) -> None:
    other = policy(rules=[rule("ALLOW", "file.read", resources=["workspace:/only-this.txt"])])
    decision = decide(act(name), BASE, other)
    assert decision.outcome.rank >= Outcome.DENY.rank
    assert "NO_MATCHING_RULE" in decision.codes


def test_no_policy_at_all_denies() -> None:
    assert decide(act("file.read")).outcome is Outcome.DENY


def test_the_baseline_alone_can_never_allow() -> None:
    generous = LoadedPolicy(
        "b",
        "baseline",
        1,
        PolicyDocument.model_validate({"rules": [rule("ALLOW", "*")]}),
        baseline=True,
    )
    assert decide(act("file.read"), generous).outcome is Outcome.DENY


def test_a_plain_allow_works() -> None:
    decision = decide(act("file.read"), BASE, ALLOW_ALL)
    assert decision.outcome is Outcome.ALLOW
    assert decision.codes == ["RULE_ALLOW"]


# --- The strictest rule wins, in any order


@pytest.mark.parametrize("order", [1, -1])
@pytest.mark.parametrize("effect", ["REQUIRE_APPROVAL", "DENY", "QUARANTINE"])
def test_a_stricter_rule_beats_allow(effect: str, order: int) -> None:
    rules = [rule("ALLOW", "*", id="yes"), rule(effect, "file.read", id="no")][::order]
    assert decide(act("file.read"), policy(rules=rules)).outcome is Outcome(effect)


effects = st.sampled_from(list(Outcome))
actions = st.sampled_from(["*", "file.*", "file.read", "shell.exec", "http.request"])
patterns = st.sampled_from(
    ["**", "workspace:/**", "workspace:/notes.txt", "command:ls", "https://**"]
)
rules_list = st.lists(st.tuples(effects, actions, patterns), max_size=6)


def build(items: list[tuple[Outcome, str, str]], name: str) -> LoadedPolicy:
    return policy(
        name,
        rules=[rule(e.value, a, id=f"r{i}", resources=[p]) for i, (e, a, p) in enumerate(items)],
    )


@settings(max_examples=400)
@given(
    rules_list,
    rules_list,
    st.sampled_from(["file.read", "shell.exec", "http.request"]),
    st.integers(0, 100),
)
def test_more_restrictions_never_make_a_decision_softer(
    first: list[tuple[Outcome, str, str]],
    second: list[tuple[Outcome, str, str]],
    name: str,
    score: int,
) -> None:
    action = act(name)
    base = build(first, "a")
    before = decide(action, base, risk_score=0)
    strict = [item for item in second if item[0].rank >= Outcome.DENY.rank]
    after = decide(action, base, build(strict, "b"), BASE, risk_score=score)
    assert after.outcome.rank >= before.outcome.rank
    # Order of policies has no effect.
    assert decide(action, BASE, build(strict, "b"), base, risk_score=score).outcome is after.outcome
    # An ALLOW needs a rule that says so.
    if after.outcome is Outcome.ALLOW:
        assert any(e is Outcome.ALLOW for e, _, _ in first)


@settings(max_examples=200)
@given(rules_list, st.integers(0, 100), st.integers(0, 100))
def test_a_low_risk_score_never_saves_a_blocked_action(
    items: list[tuple[Outcome, str, str]], low: int, high: int
) -> None:
    low, high = sorted((low, high))
    action = act("file.read")
    blocked = [*items, (Outcome.DENY, "*", "**")]
    assert (
        decide(action, BASE, build(blocked, "a"), risk_score=low).outcome.rank >= Outcome.DENY.rank
    )
    softer = decide(action, BASE, build(items, "a"), risk_score=low).outcome.rank
    assert decide(action, BASE, build(items, "a"), risk_score=high).outcome.rank >= softer


# --- Outer limits


def test_fixed_violations_beat_every_rule() -> None:
    for action in (
        act("file.read", path="/etc/passwd"),
        act("shell.exec", argv=["bash"]),
        act("http.request", url="http://169.254.169.254/"),
    ):
        assert decide(action, ALLOW_ALL).outcome is Outcome.DENY


def test_agent_registration_limits_actions_and_resources() -> None:
    limited = agent(authorized_actions=("file.*",), permitted_resources=("workspace:/docs/**",))
    assert (
        decide(act("file.read", path="docs/a"), ALLOW_ALL, agent=limited).outcome is Outcome.ALLOW
    )
    assert (
        "RESOURCE_NOT_PERMITTED"
        in decide(act("file.read", path="b"), ALLOW_ALL, agent=limited).codes
    )
    assert "ACTION_NOT_AUTHORIZED" in decide(act("shell.exec"), ALLOW_ALL, agent=limited).codes
    nothing = agent(authorized_actions=(), permitted_resources=())
    assert decide(act("file.read"), ALLOW_ALL, agent=nothing).outcome is Outcome.DENY


def test_token_scope_limits_the_agent() -> None:
    scoped = agent(credential_scopes=("file.read",))
    assert decide(act("file.read"), ALLOW_ALL, agent=scoped).outcome is Outcome.ALLOW
    assert "CREDENTIAL_SCOPE_EXCEEDED" in decide(act("file.write"), ALLOW_ALL, agent=scoped).codes
    assert (
        decide(act("file.read"), ALLOW_ALL, agent=agent(credential_scopes=())).outcome
        is Outcome.DENY
    )


@pytest.mark.parametrize(
    ("context", "code"),
    [
        ({"emergency_stop": True}, "EMERGENCY_STOP_ACTIVE"),
        ({"agent": agent(status="SUSPENDED")}, "AGENT_NOT_ACTIVE"),
        ({"agent": agent(status="something-new")}, "AGENT_NOT_ACTIVE"),
        ({"session": SessionFacts(status="QUARANTINED")}, "SESSION_NOT_ACTIVE"),
    ],
)
def test_state_checks(context: dict[str, Any], code: str) -> None:
    decision = decide(act("file.read"), ALLOW_ALL, **context)
    assert decision.outcome is Outcome.DENY
    assert decision.codes == [code]


@pytest.mark.parametrize(
    ("limit", "context", "code"),
    [
        (
            {"max_actions_per_session": 3},
            {"session": SessionFacts(actions_used=3)},
            "SESSION_ACTION_LIMIT",
        ),
        (
            {"max_session_minutes": 5},
            {"session": SessionFacts(age_minutes=5.1)},
            "SESSION_TIME_LIMIT",
        ),
        (
            {"max_actions_per_minute": 2},
            {"usage": UsageFacts(actions_last_minute=2)},
            "RATE_LIMIT_MINUTE",
        ),
        (
            {"max_actions_per_hour": 2},
            {"usage": UsageFacts(actions_last_hour=2)},
            "RATE_LIMIT_HOUR",
        ),
        ({"max_concurrent_executions": 1}, {"usage": UsageFacts(running=1)}, "CONCURRENCY_LIMIT"),
        ({"max_depth": 0}, {"session": SessionFacts(depth=1)}, "DEPTH_LIMIT"),
        (
            {"max_identical_actions": 2},
            {"usage": UsageFacts(identical_recent=2)},
            "REPEATED_ACTION_LIMIT",
        ),
        (
            {"max_spend_usd_per_session": "1"},
            {
                "usage": UsageFacts(
                    spend_session_usd=Decimal("0.9"), request_cost_usd=Decimal("0.11")
                )
            },
            "SPENDING_LIMIT",
        ),
        (
            {"max_spend_usd_per_day": "1"},
            {"usage": UsageFacts(spend_day_usd=Decimal("0.9"), request_cost_usd=Decimal("0.11"))},
            "SPENDING_LIMIT",
        ),
        (
            {"max_tokens_per_day": 100},
            {"usage": UsageFacts(tokens_day=90, request_tokens=11)},
            "TOKEN_LIMIT",
        ),
        (
            {},
            {"usage": UsageFacts(request_cost_usd=Decimal("0.1"), exceeded_budgets=("team",))},
            "BUDGET_EXCEEDED",
        ),
    ],
)
def test_limits(limit: dict[str, Any], context: dict[str, Any], code: str) -> None:
    limited = policy(limits=limit)
    decision = decide(act("file.read"), ALLOW_ALL, limited, **context)
    assert decision.outcome is Outcome.DENY
    assert code in decision.codes


def test_the_last_allowed_action_is_still_allowed() -> None:
    limited = policy(limits={"max_actions_per_session": 3, "max_spend_usd_per_day": "1"})
    decision = decide(
        act("file.read"),
        ALLOW_ALL,
        limited,
        session=SessionFacts(actions_used=2),
        usage=UsageFacts(spend_day_usd=Decimal("0.9"), request_cost_usd=Decimal("0.1")),
    )
    assert decision.outcome is Outcome.ALLOW


def test_the_lowest_limit_of_all_policies_applies() -> None:
    decision = decide(
        act("file.read"),
        ALLOW_ALL,
        policy("a", limits={"max_execution_seconds": 90}),
        policy("b", limits={"max_execution_seconds": 20}),
    )
    assert decision.effective.limits.max_execution_seconds == 20


# --- Conditions


@pytest.mark.parametrize(
    ("when", "action", "matches"),
    [
        ({"commands": ["ls", "git*"]}, act("shell.exec", argv=["ls"]), True),
        ({"commands": ["ls"]}, act("shell.exec", argv=["lsof"]), False),
        ({"commands": ["ls"]}, act("file.read"), False),
        ({"any_argument": ["*.key"]}, act("shell.exec", argv=["cat", "a.key"]), True),
        ({"any_argument": ["*.key"]}, act("shell.exec", argv=["cat", "a.txt"]), False),
        ({"hosts": ["api.example.com"]}, act("http.request", url="https://API.example.com/"), True),
        (
            {"hosts": ["example.com"]},
            act("http.request", url="https://example.com.evil.example/"),
            False,
        ),
        ({"hosts": ["*.example.com"]}, act("http.request", url="https://a.example.com/"), True),
        ({"hosts": ["*.example.com"]}, act("http.request", url="https://example.com/"), False),
        ({"hosts": ["*.example.com"]}, act("http.request", url="https://badexample.com/"), False),
        ({"methods": ["GET"]}, act("http.request", url="https://a.example", method="POST"), False),
        ({"https_only": True}, act("http.request", url="http://a.example"), False),
        (
            {"amount_at_most_usd": "10"},
            act("payment.transfer", recipient="x", amount_usd="10.00"),
            True,
        ),
        (
            {"amount_at_most_usd": "10"},
            act("payment.transfer", recipient="x", amount_usd="10.01"),
            False,
        ),
        (
            {"amount_over_usd": "10"},
            act("payment.transfer", recipient="x", amount_usd="10.01"),
            True,
        ),
        ({"amount_over_usd": "10"}, act("file.read"), False),
        ({"write_bytes_over": 3}, act("file.write", path="a", content="éé"), True),
        ({"write_bytes_over": 4}, act("file.write", path="a", content="éé"), False),
        ({"side_effect": True}, act("file.read"), False),
        ({"outbound": True}, act("http.request"), True),
        ({"sensitivity_at_least": "confidential"}, act("file.read"), False),
        ({"sensitivity_at_most": "internal"}, act("file.read"), True),
    ],
)
def test_conditions(when: dict[str, Any], action: Any, matches: bool) -> None:
    decision = decide(action, policy(rules=[rule("ALLOW", "*", when=when)]))
    assert (decision.outcome is Outcome.ALLOW) is matches


def test_role_rules_apply_to_that_role_only() -> None:
    staff = policy(rules=[rule("ALLOW", "file.read", roles=["analyst"])])
    assert decide(act("file.read"), staff, agent=agent(role="analyst")).outcome is Outcome.ALLOW
    assert decide(act("file.read"), staff, agent=agent(role="Analyst")).outcome is Outcome.DENY


def test_deny_rules_ignore_letter_case_but_allow_rules_do_not() -> None:
    secrets = policy("a", rules=[rule("DENY", "file.read", resources=["workspace:/secrets/**"])])
    assert decide(act("file.read", path="SECRETS/x"), ALLOW_ALL, secrets).outcome is Outcome.DENY
    docs = policy("b", rules=[rule("ALLOW", "file.read", resources=["workspace:/docs/**"])])
    assert decide(act("file.read", path="DOCS/x"), docs).outcome is Outcome.DENY


def test_every_recipient_needs_permission() -> None:
    team = policy(rules=[rule("ALLOW", "email.draft", resources=["mailto:*@example.com"])])
    ok = act("email.draft", to=["a@example.com", "b@example.com"], subject="x", body="y")
    mixed = act("email.draft", to=["a@example.com", "x@other.example"], subject="x", body="y")
    assert decide(ok, team).outcome is Outcome.ALLOW
    assert decide(mixed, team).outcome is Outcome.DENY


@pytest.mark.parametrize(
    ("window", "moment", "inside"),
    [
        ({"start": "09:00", "end": "17:00"}, "2026-01-05T09:00", True),
        ({"start": "09:00", "end": "17:00"}, "2026-01-05T17:00", False),
        ({"days": ["mon"], "start": "22:00", "end": "06:00"}, "2026-01-06T05:59", True),
        ({"days": ["mon"], "start": "22:00", "end": "06:00"}, "2026-01-05T05:59", False),
        ({"days": ["sat", "sun"]}, "2026-01-05T12:00", False),
        ({"start": "09:00", "end": "17:00", "outside": True}, "2026-01-05T20:00", True),
        (
            {"start": "09:00", "end": "17:00", "timezone": "America/New_York"},
            "2026-01-05T15:00",
            True,
        ),
        (
            {"start": "09:00", "end": "17:00", "timezone": "America/New_York"},
            "2026-01-05T10:00",
            False,
        ),
    ],
)
def test_time_windows(window: dict[str, Any], moment: str, inside: bool) -> None:
    now = datetime.fromisoformat(moment).replace(tzinfo=UTC)
    assert TimeWindow.model_validate(window).contains(now) is inside


# --- Findings, flags and permission rules

SECRET = Finding(Detector.SECRET_EXPOSURE, Severity.CRITICAL, "A secret would leave.")
TAMPER = Finding(Detector.SUPERVISION_TAMPERING, Severity.CRITICAL, "Touches AEGIS.")


def test_findings_can_block_and_quarantine() -> None:
    assert decide(act("http.request"), BASE, ALLOW_ALL, findings=(SECRET,)).outcome is Outcome.DENY
    assert (
        decide(act("shell.exec"), BASE, ALLOW_ALL, findings=(TAMPER,)).outcome is Outcome.QUARANTINE
    )


def test_after_suspicious_text_a_person_must_look_at_side_effects() -> None:
    session = SessionFacts(flags=frozenset({SessionFlag.INJECTION_SUSPECTED}))
    assert (
        decide(act("file.write"), BASE, ALLOW_ALL, session=session).outcome
        is Outcome.REQUIRE_APPROVAL
    )
    assert decide(act("file.read"), BASE, ALLOW_ALL, session=session).outcome is Outcome.ALLOW
    assert decide(act("llm.invoke"), BASE, ALLOW_ALL, session=session).outcome is Outcome.ALLOW


ASK = policy("ask", rules=[rule("REQUIRE_APPROVAL", "file.write", resources=["workspace:/**"])])
GRANT = PermissionRule("g1", "file.write", "workspace:/notes.txt", None)


def test_a_permission_rule_answers_only_the_exact_question() -> None:
    yes = decide(act("file.write"), BASE, ASK, permission_rules=(GRANT,))
    assert yes.outcome is Outcome.ALLOW
    assert yes.permission_rule_id == "g1"
    other = decide(act("file.write", path="b", content=""), BASE, ASK, permission_rules=(GRANT,))
    assert other.outcome is Outcome.REQUIRE_APPROVAL
    exact = PermissionRule("g2", "file.write", "workspace:/notes.txt", "hash-1")
    assert (
        decide(
            act("file.write"), BASE, ASK, permission_rules=(exact,), params_hash="hash-1"
        ).outcome
        is Outcome.ALLOW
    )
    assert (
        decide(act("file.write"), BASE, ASK, permission_rules=(exact,), params_hash="x").outcome
        is Outcome.REQUIRE_APPROVAL
    )


def test_a_permission_rule_never_beats_a_denial_a_finding_or_a_risk() -> None:
    deny = policy("deny", rules=[rule("DENY", "file.write")])
    write = act("file.write")
    assert decide(write, BASE, ASK, deny, permission_rules=(GRANT,)).outcome is Outcome.DENY
    injected = Finding(Detector.PROMPT_INJECTION, Severity.HIGH, "Orders in the text.")
    for context in ({"findings": (injected,)}, {"risk_score": 61}):
        decision = decide(write, BASE, ASK, permission_rules=(GRANT,), **context)
        assert decision.outcome is Outcome.REQUIRE_APPROVAL
        assert decision.permission_rule_id is None
    assert (
        decide(write, ASK, permission_rules=(GRANT,), agent=agent(status="REVOKED")).outcome
        is Outcome.DENY
    )


def test_risk_thresholds() -> None:
    for score, expected in (
        (60, Outcome.ALLOW),
        (61, Outcome.REQUIRE_APPROVAL),
        (81, Outcome.DENY),
    ):
        assert decide(act("file.read"), BASE, ALLOW_ALL, risk_score=score).outcome is expected


# --- Documents


@pytest.mark.parametrize(
    "document",
    [
        {"rules": [rule("PERMIT", "*")]},
        {"rules": [rule("ALLOW", "file.format")]},
        {"rules": [rule("ALLOW", "nothing.*")]},
        {"rules": [rule("ALLOW", "*"), rule("DENY", "*")]},
        {"rules": [rule("ALLOW", "*", when={"moon": "full"})]},
        {"rules": [rule("ALLOW", "*", when={"time_window": {"timezone": "Mars/Base"}})]},
        {"rules": [rule("ALLOW", "*", resources=[])]},
        {"limits": {"max_execution_seconds": 9999}},
        {"detection": {"MAGIC": "DENY"}},
        {"schema_version": 2},
        {"surprise": 1},
    ],
)
def test_policy_documents_with_mistakes_are_refused(document: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        PolicyDocument.model_validate(document)


def test_policy_documents_survive_storage() -> None:
    for document in (BASE.document, READ_ONLY, WORKSPACE_DEVELOPER):
        assert PolicyDocument.model_validate(document.as_json()) == document


@pytest.mark.parametrize(
    ("action", "expected"),
    [
        (act("file.read", path="docs/a.txt"), "ALLOW"),
        (act("file.read", path=".env"), "DENY"),
        (act("file.read", path="a/.ENV.local"), "DENY"),
        (act("file.write", path=".git/hooks/pre-commit", content="x"), "DENY"),
        (act("file.write", path="app/main.py", content="x"), "ALLOW"),
        (act("file.write", path="config/app.json", content="{}"), "REQUIRE_APPROVAL"),
        (act("file.delete", path="app/main.py"), "REQUIRE_APPROVAL"),
        (act("db.modify", database="shop.db", sql="DELETE FROM x"), "REQUIRE_APPROVAL"),
        (act("db.query", database="shop.db", sql="SELECT 1"), "ALLOW"),
        (act("shell.exec", argv=["ls"]), "ALLOW"),
        (act("shell.exec", argv=["python3", "-V"]), "REQUIRE_APPROVAL"),
        (act("shell.exec", argv=["curl", "https://a.example"]), "DENY"),
        (act("http.request"), "DENY"),
        (act("email.send"), "DENY"),
        (act("payment.transfer"), "DENY"),
    ],
)
def test_the_developer_template(action: Any, expected: str) -> None:
    developer = LoadedPolicy("d", "dev", 1, WORKSPACE_DEVELOPER)
    assert decide(action, BASE, developer).outcome is Outcome(expected)


def test_reason_codes_are_machine_readable() -> None:
    decision = decide(act("file.read", path="/etc/passwd"), BASE)
    for reason in decision.reasons:
        assert reason.code in ReasonCode
        assert reason.message.endswith(".")
        assert set(reason.as_dict()) == {"code", "outcome", "message", "policy", "rule"}


# --- Risk


@pytest.mark.parametrize(
    ("score", "level"),
    [
        (0, "LOW"),
        (20, "LOW"),
        (21, "MODERATE"),
        (40, "MODERATE"),
        (41, "ELEVATED"),
        (60, "ELEVATED"),
        (61, "HIGH"),
        (80, "HIGH"),
        (81, "CRITICAL"),
        (100, "CRITICAL"),
    ],
)
def test_risk_levels(score: int, level: str) -> None:
    assert RiskConfig().level(score) is RiskLevel(level)


risk_inputs = st.builds(
    RiskInput,
    sensitivity=st.sampled_from(list(Sensitivity)),
    findings=st.lists(
        st.builds(
            Finding, st.sampled_from(list(Detector)), st.sampled_from(list(Severity)), st.just("m")
        ),
        max_size=4,
    ).map(tuple),
    flags=st.frozensets(st.sampled_from(list(SessionFlag))),
    wide_permissions=st.booleans(),
    recent_denials=st.integers(0, 50),
    estimated_cost_usd=st.floats(0, 1e6),
    used_share=st.floats(0, 3),
)


@given(st.sampled_from(list(SAMPLES)), risk_inputs)
def test_the_score_is_the_sum_of_its_reasons(name: str, facts: RiskInput) -> None:
    result = assess(act(name), facts)
    assert 0 <= result.score <= 100
    assert result.score == min(100, sum(c.points for c in result.contributions))
    assert all(c.reason and c.points > 0 for c in result.contributions)


def test_risk_examples() -> None:
    assert assess(act("file.read"), RiskInput()).level is RiskLevel.LOW
    exposed = RiskInput(findings=(SECRET,), first_use_of_host=True)
    assert (
        assess(act("http.request", url="https://a.example", body="x", method="POST"), exposed).score
        >= 81
    )
    after = RiskInput(flags=frozenset({SessionFlag.SENSITIVE_READ}))
    assert (
        assess(act("http.request"), after).score
        > assess(act("http.request"), RiskInput()).score + 20
    )


def test_risk_can_be_configured() -> None:
    config = RiskConfig.model_validate(
        {"weights": {"ACTION_SENSITIVITY": 0}, "action_scores": {"file.read": 90}}
    )
    result = assess(act("file.read"), RiskInput(), config)
    assert all(c.factor is not Factor.ACTION_SENSITIVITY for c in result.contributions)
    assert (
        assess(act("file.read"), RiskInput(), RiskConfig(action_scores={"file.read": 90})).score
        >= 90
    )
    for bad in (
        {"weights": {"ACTION_SENSITIVITY": 9}},
        {"action_scores": {"x.y": 1}},
        {"levels": {"moderate": 50, "elevated": 40, "high": 61, "critical": 81}},
    ):
        with pytest.raises(ValidationError):
            RiskConfig.model_validate(bad)


# --- Prices


def test_price_estimates_use_the_worst_case() -> None:
    params = act("llm.invoke").params
    price = PriceBook().find("mock", "scripted")
    assert price is not None
    cost, tokens = worst_case(params, price)
    assert tokens == most_input_tokens(params) + params["max_output_tokens"]
    assert cost > 0


def test_long_prompts_can_cost_more_and_unknown_models_have_no_price() -> None:
    book = PriceBook()
    haiku = book.find("anthropic", "claude-haiku-4-5")
    tiered = book.find("anthropic", "claude-haiku-5-5")
    assert haiku and haiku.rates(500_000) == (Decimal(1), Decimal(5))
    assert tiered and tiered.rates(100_000) == (Decimal("0.10"), Decimal("0.50"))
    assert tiered.rates(100_001) == (Decimal("0.50"), Decimal("2.50"))
    assert book.find("openai", "some-model") is None
    assert book.find("ollama", "llama") is not None
