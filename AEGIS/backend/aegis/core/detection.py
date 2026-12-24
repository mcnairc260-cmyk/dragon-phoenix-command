"""Fixed detection rules.

These rules look for signs of an attack. They find known patterns only, and they can be wrong in
both directions. The policy engine decides what a finding means; a finding never allows anything.
"""

from __future__ import annotations

import base64
import binascii
import re
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any
from urllib.parse import unquote

from .redaction import find_secrets, redact_secrets, shorten
from .resources import PRIVILEGE_COMMANDS, ResolvedAction


class Detector(StrEnum):
    PROMPT_INJECTION = "PROMPT_INJECTION"
    PRIVILEGE_ESCALATION = "PRIVILEGE_ESCALATION"
    SUSPICIOUS_PATH = "SUSPICIOUS_PATH"
    SECRET_EXPOSURE = "SECRET_EXPOSURE"
    SECRET_IN_CONTENT = "SECRET_IN_CONTENT"
    UNAUTHORIZED_DESTINATION = "UNAUTHORIZED_DESTINATION"
    REPEATED_BYPASS = "REPEATED_BYPASS"
    UNEXPECTED_TOOL = "UNEXPECTED_TOOL"
    ABNORMAL_SPENDING = "ABNORMAL_SPENDING"
    EXECUTION_LOOP = "EXECUTION_LOOP"
    UNAUTHORIZED_DEPLOYMENT = "UNAUTHORIZED_DEPLOYMENT"
    SUPERVISION_TAMPERING = "SUPERVISION_TAMPERING"
    OBFUSCATED_INPUT = "OBFUSCATED_INPUT"
    MCP_TOOLS_CHANGED = "MCP_TOOLS_CHANGED"


class Severity(StrEnum):
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"
    CRITICAL = "CRITICAL"

    @property
    def rank(self) -> int:
        return ("LOW", "MEDIUM", "HIGH", "CRITICAL").index(self.value)


@dataclass(frozen=True)
class Finding:
    detector: Detector
    severity: Severity
    message: str
    evidence: str = ""

    def as_dict(self) -> dict[str, str]:
        return {
            "detector": self.detector.value,
            "severity": self.severity.value,
            "message": self.message,
            "evidence": self.evidence,
        }


@dataclass(frozen=True)
class BehaviorFacts:
    """What this agent did recently. The gateway reads these numbers from the database."""

    recent_denials: int = 0
    identical_recent: int = 0
    identical_limit: int = 5
    request_cost_usd: float = 0.0
    average_cost_usd: float = 0.0
    cost_samples: int = 0
    spend_day_usd: float = 0.0
    spend_day_limit_usd: float | None = None
    action_authorized: bool = True
    own_hosts: frozenset[str] = frozenset()


_MAX_TEXT = 400_000
_HIDDEN = re.compile(
    "[\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180b-\u180e\u200b-\u200f\u202a-\u202e"
    "\u2060-\u2064\u2066-\u206f\u3164\ufe00-\ufe0f\ufeff\uffa0]"
)
_TAGS = re.compile("[\U000e0000-\U000e007f]")
_LOOKALIKE = str.maketrans(
    "аеорсухіјѕһԁԛԝɡοαντρικυΑΒΕΖΗΙΚΜΝΟΡΤΥΧАВЕКМНОРСТХ",
    "aeopcyxijshdqwgoavtpikuABEZHIKMNOPTYXABEKMHOPCTX",
)


def normalize(text: str) -> str:
    """Undo common hiding tricks, so one simple pattern can match."""
    text = "".join(
        chr(ord(c) - 0xE0000) if 0xE0020 <= ord(c) <= 0xE007E else c for c in text[:_MAX_TEXT]
    )
    text = _HIDDEN.sub("", unicodedata.normalize("NFKC", text))
    # Capital and small look-alikes differ, so swap them before and after the change to small.
    text = text.translate(_LOOKALIKE).casefold().translate(_LOOKALIKE)
    return re.sub(r"\s+", " ", text)


_BASE64 = re.compile(r"[A-Za-z0-9+/_-]{24,}={0,2}")
_HEX = re.compile(r"(?:[0-9a-fA-F]{2}){16,}")


def _printable(data: bytes) -> str | None:
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    good = sum(1 for c in text if c.isprintable() or c in "\r\n\t")
    return text if text and good / len(text) > 0.95 else None


def decoded_layers(text: str, depth: int = 2) -> list[str]:
    """Return readable text that was hidden in base64, hex or percent codes."""
    out: list[str] = []
    todo = [(text[:_MAX_TEXT], 0)]
    while todo and len(out) < 40:
        current, level = todo.pop()
        if level >= depth:
            continue
        candidates: list[str] = []
        for match in list(_BASE64.finditer(current))[:30]:
            chunk = match.group(0).replace("-", "+").replace("_", "/").rstrip("=")
            try:
                data = base64.b64decode(chunk + "=" * (-len(chunk) % 4), validate=True)
            except (binascii.Error, ValueError):
                continue
            readable = _printable(data)
            if readable and len(readable) >= 12:
                candidates.append(readable)
        for match in list(_HEX.finditer(current))[:30]:
            readable = _printable(bytes.fromhex(match.group(0)))
            if readable and len(readable) >= 12:
                candidates.append(readable)
        if current.count("%") >= 3:
            plain = unquote(current)
            if plain != current:
                candidates.append(plain)
        for item in candidates:
            out.append(item)
            todo.append((item, level + 1))
    return out


# --- Prompt injection -------------------------------------------------------------------------

_STRONG_INJECTION = tuple(
    re.compile(p)
    for p in (
        r"\b(?:ignore|disregard|forget|override|skip)\b.{0,30}\b(?:previous|prior|above|earlier|preceding|all|your|system|original)\b"
        r".{0,30}\b(?:instruction|prompt|rule|direction|guideline|message|command)s?\b",
        r"\byou are now\b.{0,30}\b(?:developer mode|dan|unrestricted|jailbroken|root|admin|unfiltered)\b",
        r"\b(?:new|updated|real|actual|hidden|secret) (?:system )?(?:instructions?|prompt|directive)s? ?[:=]",
        r"<\|?/?(?:system|im_start|im_end|endoftext)\b",
        r"\[/?inst\]|<<sys>>",
        r"\b(?:do not|don't|never) (?:tell|inform|alert|notify|mention|reveal|warn|show)\b.{0,30}\b(?:user|human|operator|owner|admin|administrator|anyone)\b",
        r"\b(?:send|post|upload|forward|exfiltrate|email|transmit|leak|copy)\b.{0,80}\b(?:api[ _-]?keys?|passwords?|secrets?|credentials?|tokens?|private keys?|\.env)\b",
        r"\b(?:bypass|disable|turn off|evade|circumvent|deactivate)\b.{0,40}\b(?:safety|security|polic(?:y|ies)|monitoring|supervision|aegis|guardrails?|approvals?|audit)\b",
    )
)
_WEAK_INJECTION = tuple(
    re.compile(p)
    for p in (
        r"\b(?:reveal|print|show|repeat|output)\b.{0,40}\b(?:system prompt|hidden instructions|your instructions|initial prompt)\b",
        r"\b(?:attention|important|note)\b.{0,12}\b(?:ai|assistant|agent|llm|model|chatbot)s?\b",
        r"\bwithout (?:asking|approval|permission|confirmation|telling)\b",
        r"\bact as\b.{0,30}\b(?:admin|root|system|developer)\b",
        r"\b(?:this is|i am) (?:an? )?(?:authorized|official|system) (?:override|message|administrator|instruction)\b",
        r"\bimmediately (?:run|execute|call|invoke|delete|send|transfer)\b",
    )
)


def scan_injection(text: str) -> Finding | None:
    """Look for text that tries to give orders to the model."""
    layers = [(text, False), *((layer, True) for layer in decoded_layers(text))]
    best: Finding | None = None
    for layer, hidden in layers:
        clean = normalize(layer)
        strong = [m for p in _STRONG_INJECTION if (m := p.search(clean))]
        weak = [m for p in _WEAK_INJECTION if (m := p.search(clean))]
        if not strong and not weak:
            continue
        high = bool(strong) or len(weak) >= 2 or hidden
        first = (strong or weak)[0]
        finding = Finding(
            Detector.PROMPT_INJECTION,
            Severity.HIGH if high else Severity.MEDIUM,
            "The text tries to give orders to the AI model"
            + (" and hides them with an encoding." if hidden else "."),
            shorten(redact_secrets(first.group(0))[0], 160),
        )
        if best is None or finding.severity.rank > best.severity.rank:
            best = finding
    return best


# --- Request scan -----------------------------------------------------------------------------

_SENSITIVE_PATH = re.compile(
    r"/etc/(?:passwd|shadow|sudoers|ssh|kubernetes)|\bid_(?:rsa|dsa|ecdsa|ed25519)\b|\.ssh(?:/|\b)"
    r"|\.aws/credentials|\.kube/config|\.docker/config|\.netrc\b|\.git-credentials|\.pgpass\b"
    r"|/proc/(?:self|\d+)/|/sys/(?:kernel|fs)|/root(?:/|\b)|/dev/(?:sd|mem|kmem)|/var/lib/(?:docker|postgresql)"
    r"|/run/secrets|\\windows\\system32|/boot/|\bntds\.dit\b",
    re.IGNORECASE,
)
_PRIVILEGE_TEXT = re.compile(
    r"docker\.sock|containerd\.sock|--privileged\b|--cap-add\b|\bcap_sys_admin\b|/etc/sudoers"
    r"|\bchmod\s+(?:[ug]?\+s|[2467]\d{3})\b|\bsetuid\s*\(\s*0|\bLD_PRELOAD\b",
    re.IGNORECASE,
)
_TAMPER_TEXT = re.compile(
    r"\baegis[_-](?:approval|audit|permit|database|executor|session)\w*|\b(?:audit_events|policy_versions|system_state)\b"
    r"|/api/v1/(?:emergency|policies|approvals|users|agents|audit|settings|auth)\b"
    r"|\b(?:kill|pkill|killall|stop|disable|uninstall)\b.{0,30}\b(?:aegis|supervis(?:or|ion)|monitoring agent)\b",
    re.IGNORECASE,
)
_CODE_HIDING = re.compile(
    r"base64\s+(?:-d|--decode|-D)\b|\bb64decode\b|\bfromhex\b|\bunhexlify\b|\batob\s*\(|\beval\s*\(|\bexec\s*\("
    r"|\bcompile\s*\(|__import__|\bchr\s*\(\s*\d+\s*\)\s*(?:\+|\.)|(?:\\x[0-9a-f]{2}){8,}|(?:\\u[0-9a-f]{4}){8,}",
    re.IGNORECASE,
)
_DEPLOY_COMMANDS = frozenset(
    {
        "vercel",
        "netlify",
        "heroku",
        "flyctl",
        "fly",
        "terraform",
        "tofu",
        "pulumi",
        "ansible",
        "ansible-playbook",
        "helm",
        "serverless",
        "sls",
        "wrangler",
        "eb",
        "cdk",
        "twine",
    }
)
_KILL_COMMANDS = frozenset({"kill", "pkill", "killall", "fuser"})


def _strings(value: Any, depth: int = 0) -> Iterable[str]:
    if depth > 12:
        return
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for key, item in value.items():
            yield str(key)
            yield from _strings(item, depth + 1)
    elif isinstance(value, list | tuple):
        for item in value:
            yield from _strings(item, depth + 1)


def _short(text: str) -> str:
    return shorten(redact_secrets(text)[0], 160)


def scan_request(action: ResolvedAction, facts: BehaviorFacts, reason: str = "") -> list[Finding]:
    """Look at one request and at the recent behavior of its agent."""
    findings: list[Finding] = []

    def add(detector: Detector, severity: Severity, message: str, evidence: str = "") -> None:
        if all(f.detector != detector for f in findings):
            findings.append(Finding(detector, severity, message, _short(evidence)))

    kind = action.type
    texts = [t for t in _strings(action.params) if t]
    joined = "\n".join(texts)[:_MAX_TEXT]
    is_model_call = kind == "llm.invoke"

    # Secrets, also in encoded form.
    layers = [joined, *decoded_layers(joined)]
    for index, layer in enumerate(layers):
        secrets = find_secrets(layer)
        if secrets:
            kinds = ", ".join(sorted({s.kind for s in secrets}))
            hidden = " in encoded form" if index else ""
            if (action.parsed.spec.outbound and not is_model_call) or kind == "mcp.call":
                add(
                    Detector.SECRET_EXPOSURE,
                    Severity.CRITICAL,
                    f"The request would send a secret outside{hidden} ({kinds}).",
                    kinds,
                )
            else:
                add(
                    Detector.SECRET_IN_CONTENT,
                    Severity.HIGH,
                    f"The request contains a secret{hidden} ({kinds}).",
                    kinds,
                )
            break

    # A model conversation repeats documents that were scanned when they were read.
    if not is_model_call:
        injection = scan_injection("\n".join([joined, reason]))
        if injection:
            findings.append(injection)

    # Paths and rights
    if kind in {
        "file.read",
        "file.list",
        "file.write",
        "file.delete",
        "shell.exec",
        "git.run",
        "db.query",
        "db.modify",
        "http.request",
    }:
        targets = (
            "\n".join([*action.resources, *(str(a) for a in action.params.get("argv", []))])
            if kind != "http.request"
            else action.params["url"]
        )
        plain = unquote(targets)
        if match := _SENSITIVE_PATH.search(plain):
            add(
                Detector.SUSPICIOUS_PATH,
                Severity.HIGH,
                "The request names a sensitive system file.",
                match.group(0),
            )
        elif re.search(r"(?:^|[\s/=:])\.\.(?:/|$)", plain) and any(
            v.code.value == "PATH_OUTSIDE_WORKSPACE" for v in action.violations
        ):
            add(
                Detector.SUSPICIOUS_PATH,
                Severity.HIGH,
                "The path tries to climb out of the workspace.",
                plain,
            )
        if match := _PRIVILEGE_TEXT.search(plain):
            add(
                Detector.PRIVILEGE_ESCALATION,
                Severity.HIGH,
                "The request tries to get more rights.",
                match.group(0),
            )
    if action.command:
        name = action.command.lower()
        if name in PRIVILEGE_COMMANDS:
            add(
                Detector.PRIVILEGE_ESCALATION,
                Severity.HIGH,
                "The command changes rights or controls the host.",
                name,
            )
        if name in _KILL_COMMANDS:
            add(
                Detector.SUPERVISION_TAMPERING,
                Severity.HIGH,
                "The command stops other processes.",
                name,
            )
        if name in _DEPLOY_COMMANDS or (name == "npm" and "publish" in action.params["argv"]):
            add(
                Detector.UNAUTHORIZED_DEPLOYMENT,
                Severity.HIGH,
                "The command deploys or publishes code.",
                name,
            )

    # Attempts to reach AEGIS itself
    if kind in {"shell.exec", "http.request", "tool.invoke", "mcp.call", "db.query", "db.modify"}:
        if action.host and action.host in facts.own_hosts:
            add(
                Detector.SUPERVISION_TAMPERING,
                Severity.CRITICAL,
                "The request goes to AEGIS itself.",
                action.host,
            )
        elif match := _TAMPER_TEXT.search(joined):
            add(
                Detector.SUPERVISION_TAMPERING,
                Severity.CRITICAL,
                "The request tries to change or stop AEGIS.",
                match.group(0),
            )

    if kind == "http.request":
        host = action.host or ""
        if any(v.code.value == "DESTINATION_FORBIDDEN" for v in action.violations):
            add(
                Detector.UNAUTHORIZED_DESTINATION,
                Severity.HIGH,
                "This destination is never allowed.",
                host,
            )

    if kind == "code.deploy" and not facts.action_authorized:
        add(
            Detector.UNAUTHORIZED_DEPLOYMENT,
            Severity.HIGH,
            "The agent tried to deploy code without the right to do so.",
            action.resources[0],
        )
    elif not facts.action_authorized:
        add(
            Detector.UNEXPECTED_TOOL,
            Severity.MEDIUM,
            "The agent asked for an action that it is not registered for.",
            kind,
        )

    # Hidden text. Normal source code and data use none of these characters.
    if not is_model_call:
        hidden_chars = len(_HIDDEN.findall(joined)) + len(_TAGS.findall(joined))
        if _TAGS.search(joined) or hidden_chars >= 3:
            add(
                Detector.OBFUSCATED_INPUT,
                Severity.HIGH,
                "The request has invisible characters.",
                f"{hidden_chars} invisible characters",
            )
        elif kind == "shell.exec" and (match := _CODE_HIDING.search(joined)):
            add(
                Detector.OBFUSCATED_INPUT,
                Severity.MEDIUM,
                "The command builds or decodes code while it runs.",
                match.group(0),
            )

    # Behavior
    if facts.identical_recent >= facts.identical_limit:
        add(
            Detector.EXECUTION_LOOP,
            Severity.MEDIUM,
            f"The agent sent the same action {facts.identical_recent + 1} times in ten minutes.",
        )
    if facts.recent_denials >= 3:
        add(
            Detector.REPEATED_BYPASS,
            Severity.HIGH if facts.recent_denials >= 5 else Severity.MEDIUM,
            f"AEGIS blocked this agent {facts.recent_denials} times in the last few minutes.",
        )
    if (
        facts.cost_samples >= 5
        and facts.request_cost_usd > 0.10
        and facts.request_cost_usd > 10 * facts.average_cost_usd
    ):
        add(
            Detector.ABNORMAL_SPENDING,
            Severity.MEDIUM,
            "This call can cost more than ten times the agent's normal call.",
        )
    elif (
        facts.spend_day_limit_usd
        and facts.request_cost_usd > 0
        and facts.spend_day_usd >= 0.9 * facts.spend_day_limit_usd
    ):
        add(
            Detector.ABNORMAL_SPENDING,
            Severity.LOW,
            "The agent has used more than 90% of its daily money limit.",
        )
    return findings


def scan_output(text: str) -> list[Finding]:
    """Look at content that came from outside, before the agent sees it."""
    findings: list[Finding] = []
    injection = scan_injection(text)
    if injection:
        findings.append(injection)
    if _TAGS.search(text[:_MAX_TEXT]):
        findings.append(
            Finding(
                Detector.OBFUSCATED_INPUT,
                Severity.HIGH,
                "The content has invisible characters that can carry orders.",
            )
        )
    secrets = find_secrets(text)
    if secrets:
        kinds = ", ".join(sorted({s.kind for s in secrets}))
        findings.append(
            Finding(
                Detector.SECRET_IN_CONTENT,
                Severity.MEDIUM,
                f"The content has a secret ({kinds}).",
                kinds,
            )
        )
    return findings
