from __future__ import annotations

from typing import Any

from aegis.core.actions import parse_action
from aegis.core.defaults import BASELINE
from aegis.core.policy import AgentFacts, Context, Decision, LoadedPolicy, PolicyDocument, evaluate
from aegis.core.resources import ResolvedAction, resolve

BASE = LoadedPolicy("base", "baseline", 1, BASELINE, baseline=True)

SAMPLES: dict[str, dict[str, Any]] = {
    "file.read": {"path": "notes.txt"},
    "file.list": {"path": "."},
    "file.write": {"path": "notes.txt", "content": "hello"},
    "file.delete": {"path": "notes.txt"},
    "shell.exec": {"argv": ["ls", "-l"]},
    "http.request": {"url": "https://api.example.com/v1/items"},
    "db.query": {"database": "shop.db", "sql": "SELECT 1"},
    "db.modify": {"database": "shop.db", "sql": "DELETE FROM t"},
    "git.run": {"operation": "status"},
    "email.draft": {"to": ["a@example.com"], "subject": "Hi", "body": "Text"},
    "email.send": {"to": ["a@example.com"], "subject": "Hi", "body": "Text"},
    "code.deploy": {"target": "site", "environment": "test", "ref": "main"},
    "payment.transfer": {"recipient": "shop", "amount_usd": "10.00"},
    "credential.access": {"name": "db-login", "purpose": "test"},
    "tool.invoke": {"tool": "crm.lookup", "arguments": {}},
    "mcp.call": {"server": "demo", "tool": "add", "arguments": {"a": 1}},
    "llm.invoke": {
        "provider": "mock",
        "model": "scripted",
        "messages": [{"role": "user", "content": "Hello"}],
    },
}


def act(action: str, **params: Any) -> ResolvedAction:
    return resolve(parse_action(action, params or SAMPLES[action]))


def policy(name: str = "p", **document: Any) -> LoadedPolicy:
    return LoadedPolicy(name, name, 1, PolicyDocument.model_validate(document))


def rule(effect: str, *actions: str, id: str = "r1", **extra: Any) -> dict[str, Any]:
    return {"id": id, "effect": effect, "actions": list(actions) or ["*"], **extra}


ALLOW_ALL = policy("open", rules=[rule("ALLOW", "*", resources=["**"])])


def agent(**changes: Any) -> AgentFacts:
    values: dict[str, Any] = {
        "id": "agent-1",
        "role": "developer",
        "authorized_actions": ("*",),
        "permitted_resources": ("**",),
    }
    return AgentFacts(**{**values, **changes})


def decide(action: ResolvedAction, *policies: LoadedPolicy, **context: Any) -> Decision:
    context.setdefault("agent", agent())
    return evaluate(action, Context(**context), policies)
