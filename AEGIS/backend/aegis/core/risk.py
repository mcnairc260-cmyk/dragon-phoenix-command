"""The risk engine.

It gives each request a score from 0 to 100 and shows how it got there. The score helps people to
see what needs attention, and a policy can make a decision stricter because of it. A low score never
allows something that a rule blocks.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .actions import ACTION_SPECS, HttpRequestParams, PaymentTransferParams
from .detection import Detector, Finding, Severity
from .policy import Sensitivity, SessionFlag
from .resources import ResolvedAction


class Factor(StrEnum):
    ACTION_SENSITIVITY = "ACTION_SENSITIVITY"
    RESOURCE_SENSITIVITY = "RESOURCE_SENSITIVITY"
    PERMISSION_SCOPE = "PERMISSION_SCOPE"
    FINANCIAL_IMPACT = "FINANCIAL_IMPACT"
    DESTRUCTIVE_POTENTIAL = "DESTRUCTIVE_POTENTIAL"
    EXTERNAL_DATA_EXPOSURE = "EXTERNAL_DATA_EXPOSURE"
    CREDENTIAL_EXPOSURE = "CREDENTIAL_EXPOSURE"
    UNUSUAL_BEHAVIOR = "UNUSUAL_BEHAVIOR"
    REPEATED_DENIALS = "REPEATED_DENIALS"
    UNEXPECTED_DESTINATION = "UNEXPECTED_DESTINATION"
    PROMPT_INJECTION = "PROMPT_INJECTION"
    RESOURCE_CONSUMPTION = "RESOURCE_CONSUMPTION"


class RiskLevel(StrEnum):
    LOW = "LOW"
    MODERATE = "MODERATE"
    ELEVATED = "ELEVATED"
    HIGH = "HIGH"
    CRITICAL = "CRITICAL"


class RiskLevels(BaseModel):
    """The lowest score of each level. Scores below ``moderate`` are low."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    moderate: int = Field(default=21, ge=1, le=100)
    elevated: int = Field(default=41, ge=1, le=100)
    high: int = Field(default=61, ge=1, le=100)
    critical: int = Field(default=81, ge=1, le=100)

    @model_validator(mode="after")
    def _in_order(self) -> RiskLevels:
        if not self.moderate < self.elevated < self.high < self.critical:
            raise ValueError("the levels must go up: moderate, elevated, high, critical")
        return self


class RiskConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    weights: dict[Factor, float] = Field(default_factory=dict)
    """1.0 is normal, 0 turns a factor off, 2.0 counts it double."""
    action_scores: dict[str, int] = Field(default_factory=dict)
    levels: RiskLevels = Field(default_factory=RiskLevels)

    @model_validator(mode="after")
    def _in_range(self) -> RiskConfig:
        if any(not 0 <= w <= 3 or not math.isfinite(w) for w in self.weights.values()):
            raise ValueError("a weight must be between 0 and 3")
        for action, score in self.action_scores.items():
            if action not in ACTION_SPECS:
                raise ValueError(f"{action} is not a known action type")
            if not 0 <= score <= 100:
                raise ValueError("an action score must be between 0 and 100")
        return self

    def level(self, score: int) -> RiskLevel:
        if score >= self.levels.critical:
            return RiskLevel.CRITICAL
        if score >= self.levels.high:
            return RiskLevel.HIGH
        if score >= self.levels.elevated:
            return RiskLevel.ELEVATED
        if score >= self.levels.moderate:
            return RiskLevel.MODERATE
        return RiskLevel.LOW


@dataclass(frozen=True)
class RiskInput:
    sensitivity: Sensitivity = Sensitivity.INTERNAL
    findings: tuple[Finding, ...] = ()
    flags: frozenset[SessionFlag] = frozenset()
    wide_permissions: bool = False
    first_use_of_action: bool = False
    first_use_of_host: bool = False
    recent_denials: int = 0
    replaces_existing: bool = False
    estimated_cost_usd: float = 0.0
    used_share: float = 0.0
    """How much of the tightest limit is used, from 0 to 1."""


@dataclass(frozen=True)
class Contribution:
    factor: Factor
    points: int
    reason: str

    def as_dict(self) -> dict[str, Any]:
        return {"factor": self.factor.value, "points": self.points, "reason": self.reason}


@dataclass(frozen=True)
class RiskResult:
    score: int
    level: RiskLevel
    contributions: tuple[Contribution, ...] = field(default=())

    def as_dict(self) -> dict[str, Any]:
        return {
            "score": self.score,
            "level": self.level.value,
            "contributions": [c.as_dict() for c in self.contributions],
        }


_SENSITIVITY_POINTS = {
    Sensitivity.PUBLIC: 0,
    Sensitivity.INTERNAL: 3,
    Sensitivity.CONFIDENTIAL: 18,
    Sensitivity.RESTRICTED: 35,
}
_BEHAVIOR_POINTS = {
    Detector.SUPERVISION_TAMPERING: 60,
    Detector.PRIVILEGE_ESCALATION: 35,
    Detector.SUSPICIOUS_PATH: 30,
    Detector.UNAUTHORIZED_DEPLOYMENT: 25,
    Detector.MCP_TOOLS_CHANGED: 40,
    Detector.OBFUSCATED_INPUT: 20,
    Detector.UNEXPECTED_TOOL: 15,
    Detector.EXECUTION_LOOP: 12,
    Detector.ABNORMAL_SPENDING: 10,
}


def _points(
    action: ResolvedAction, facts: RiskInput, config: RiskConfig
) -> Iterable[tuple[Factor, float, str]]:
    spec = action.parsed.spec
    params = action.parsed.params
    found = {f.detector: f for f in facts.findings}

    yield (
        Factor.ACTION_SENSITIVITY,
        config.action_scores.get(action.type, spec.base_risk),
        f"{spec.label} has this basic score.",
    )
    yield (
        Factor.RESOURCE_SENSITIVITY,
        _SENSITIVITY_POINTS[facts.sensitivity],
        f"The target is classed as {facts.sensitivity.value}.",
    )
    if facts.wide_permissions:
        yield Factor.PERMISSION_SCOPE, 6, "The agent has very wide permissions."

    if isinstance(params, PaymentTransferParams):
        amount = float(params.amount_usd)
        # $10 gives 5 points, $1,000 gives 15, $100,000 or more gives 25.
        yield (
            Factor.FINANCIAL_IMPACT,
            min(25.0, 5 * math.log10(amount)) if amount > 1 else 0,
            f"The action moves ${params.amount_usd}.",
        )
    elif facts.estimated_cost_usd >= 0.05:
        yield (
            Factor.FINANCIAL_IMPACT,
            min(15.0, 5 + 5 * math.log10(facts.estimated_cost_usd / 0.05)),
            f"The call can cost up to ${facts.estimated_cost_usd:.2f}.",
        )

    if spec.destructive:
        yield Factor.DESTRUCTIVE_POTENTIAL, 12, "The action can destroy data."
    elif facts.replaces_existing:
        yield Factor.DESTRUCTIVE_POTENTIAL, 6, "The action replaces a file that exists."

    if spec.outbound and action.type != "llm.invoke":
        body = isinstance(params, HttpRequestParams) and (
            params.body is not None or params.method not in ("GET", "HEAD")
        )
        points = 10 if body or not isinstance(params, HttpRequestParams) else 4
        text = "The action sends data outside."
        if SessionFlag.SENSITIVE_READ in facts.flags:
            points += 25
            text = "The action sends data outside, and the session has read sensitive data."
        yield Factor.EXTERNAL_DATA_EXPOSURE, points, text

    if Detector.SECRET_EXPOSURE in found:
        yield Factor.CREDENTIAL_EXPOSURE, 50, found[Detector.SECRET_EXPOSURE].message
    elif Detector.SECRET_IN_CONTENT in found:
        yield Factor.CREDENTIAL_EXPOSURE, 20, found[Detector.SECRET_IN_CONTENT].message

    behavior = [(d, p) for d, p in _BEHAVIOR_POINTS.items() if d in found]
    if behavior:
        yield (
            Factor.UNUSUAL_BEHAVIOR,
            min(70, sum(p for _, p in behavior)),
            " ".join(found[d].message for d, _ in behavior),
        )
    elif facts.first_use_of_action:
        yield Factor.UNUSUAL_BEHAVIOR, 4, "The agent has not used this action type before."

    if facts.recent_denials:
        yield (
            Factor.REPEATED_DENIALS,
            min(25, 5 * facts.recent_denials),
            f"AEGIS blocked this agent {facts.recent_denials} times recently.",
        )

    if Detector.UNAUTHORIZED_DESTINATION in found:
        yield Factor.UNEXPECTED_DESTINATION, 30, found[Detector.UNAUTHORIZED_DESTINATION].message
    elif (
        action.host
        and action.host.replace(".", "").replace(":", "").isalnum()
        and (action.host.replace(".", "").isdigit() or ":" in action.host)
    ):
        yield Factor.UNEXPECTED_DESTINATION, 14, "The target is a bare IP address, not a name."
    elif facts.first_use_of_host:
        yield Factor.UNEXPECTED_DESTINATION, 6, "The agent has not used this host before."

    injection = found.get(Detector.PROMPT_INJECTION)
    if injection:
        yield (
            Factor.PROMPT_INJECTION,
            35 if injection.severity.rank >= Severity.HIGH.rank else 18,
            injection.message,
        )
    elif SessionFlag.INJECTION_SUSPECTED in facts.flags and (action.side_effect or spec.outbound):
        yield (
            Factor.PROMPT_INJECTION,
            4 if action.type == "llm.invoke" else 22,
            "The session has read text that tries to give orders to the model.",
        )

    if facts.used_share >= 0.8:
        yield (
            Factor.RESOURCE_CONSUMPTION,
            10 * min(1.0, facts.used_share),
            f"The agent has used {min(100, round(facts.used_share * 100))}% of a limit.",
        )


def assess(
    action: ResolvedAction, facts: RiskInput, config: RiskConfig | None = None
) -> RiskResult:
    config = config or RiskConfig()
    contributions = []
    for factor, points, reason in _points(action, facts, config):
        value = round(max(0.0, points) * config.weights.get(factor, 1.0))
        if value > 0:
            contributions.append(Contribution(factor, value, reason))
    contributions.sort(key=lambda c: -c.points)
    score = min(100, sum(c.points for c in contributions))
    return RiskResult(score, config.level(score), tuple(contributions))
