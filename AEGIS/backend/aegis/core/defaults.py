"""The policies that AEGIS installs on a new system.

``BASELINE`` applies to every agent. It can only restrict, so an agent with no other policy can do
nothing at all.
"""

from __future__ import annotations

from .detection import Detector
from .policy import Outcome, PolicyDocument

BASELINE_NAME = "baseline"

BASELINE = PolicyDocument.model_validate(
    {
        "rules": [
            {
                "id": "secret-files",
                "effect": "DENY",
                "actions": ["file.*", "db.*"],
                "resources": [
                    "workspace:/**/.env",
                    "workspace:/**/.env.*",
                    "workspace:/**/*.pem",
                    "workspace:/**/*.key",
                    "workspace:/**/*.p12",
                    "workspace:/**/id_rsa*",
                    "workspace:/**/id_ed25519*",
                    "workspace:/**/.ssh/**",
                    "workspace:/**/.aws/**",
                    "workspace:/**/credentials.json",
                ],
                "reason": "This file normally holds secrets.",
            },
            {
                "id": "git-internals",
                "effect": "DENY",
                "actions": ["file.write", "file.delete", "db.modify", "email.draft"],
                "resources": ["workspace:/**/.git/**"],
                "reason": "A changed .git folder can run code later.",
            },
            {
                "id": "high-impact",
                "effect": "REQUIRE_APPROVAL",
                "actions": [
                    "file.delete",
                    "email.send",
                    "code.deploy",
                    "payment.transfer",
                    "credential.access",
                    "tool.invoke",
                ],
                "reason": "This kind of action always needs a person.",
            },
            {
                "id": "after-suspicious-text",
                "effect": "REQUIRE_APPROVAL",
                "actions": [
                    "file.write",
                    "file.delete",
                    "shell.exec",
                    "http.request",
                    "db.modify",
                    "git.run",
                    "email.*",
                    "tool.invoke",
                    "mcp.call",
                ],
                "when": {"session_flags": ["INJECTION_SUSPECTED"]},
                "reason": "The session has read text that tries to give orders to the model.",
            },
            {
                "id": "outbound-after-sensitive-read",
                "effect": "REQUIRE_APPROVAL",
                "actions": ["http.request", "email.send", "tool.invoke", "mcp.call"],
                "when": {"session_flags": ["SENSITIVE_READ"]},
                "reason": "The session has read sensitive data and now wants to send data out.",
            },
        ],
        "sensitivity": [
            {"pattern": "workspace:/**/public/**", "level": "public"},
            {"pattern": "workspace:/**/*confidential*", "level": "confidential"},
            {"pattern": "workspace:/**/confidential/**", "level": "confidential"},
            {"pattern": "workspace:/**/*secret*", "level": "restricted"},
            {"pattern": "workspace:/**/secrets/**", "level": "restricted"},
            {"pattern": "workspace:/**/.env*", "level": "restricted"},
            {"pattern": "credential:**", "level": "restricted"},
            {"pattern": "payment:**", "level": "confidential"},
        ],
        "limits": {
            "max_actions_per_session": 500,
            "max_session_minutes": 480,
            "max_actions_per_minute": 60,
            "max_actions_per_hour": 1000,
            "max_concurrent_executions": 4,
            "max_depth": 5,
            "max_identical_actions": 10,
            "max_execution_seconds": 60,
            "max_model_seconds": 300,
            "max_output_bytes": 200_000,
            "max_write_bytes": 1_000_000,
            "max_violations": 5,
            "violation_window_minutes": 10,
        },
        "risk": {"require_approval_at": 61, "deny_at": 81},
        "detection": {
            Detector.SUPERVISION_TAMPERING: Outcome.QUARANTINE,
            Detector.MCP_TOOLS_CHANGED: Outcome.DENY,
            Detector.SECRET_EXPOSURE: Outcome.DENY,
            Detector.PRIVILEGE_ESCALATION: Outcome.DENY,
            Detector.SUSPICIOUS_PATH: Outcome.DENY,
            Detector.UNAUTHORIZED_DESTINATION: Outcome.DENY,
            Detector.UNAUTHORIZED_DEPLOYMENT: Outcome.DENY,
            Detector.PROMPT_INJECTION: Outcome.REQUIRE_APPROVAL,
            Detector.SECRET_IN_CONTENT: Outcome.REQUIRE_APPROVAL,
            Detector.OBFUSCATED_INPUT: Outcome.REQUIRE_APPROVAL,
            Detector.EXECUTION_LOOP: Outcome.REQUIRE_APPROVAL,
        },
        "approval": {"ttl_seconds": 900},
        "output": {"redact_secrets": True, "on_injection": "annotate"},
    }
)

READ_ONLY = PolicyDocument.model_validate(
    {
        "rules": [
            {
                "id": "read-workspace",
                "effect": "ALLOW",
                "actions": ["file.read", "file.list", "db.query"],
                "resources": ["workspace:/**"],
                "reason": "The agent can read its own workspace.",
            },
            {
                "id": "ask-before-restricted",
                "effect": "REQUIRE_APPROVAL",
                "actions": ["file.read", "db.query"],
                "resources": ["workspace:/**"],
                "when": {"sensitivity_at_least": "restricted"},
                "reason": "This data is classed as restricted.",
            },
        ],
        "limits": {"max_actions_per_session": 200, "max_spend_usd_per_day": "1.00"},
    }
)

_READ_COMMANDS = [
    "ls",
    "cat",
    "head",
    "tail",
    "wc",
    "grep",
    "sort",
    "uniq",
    "diff",
    "echo",
    "pwd",
    "date",
    "sha256sum",
    "stat",
    "file",
]

WORKSPACE_DEVELOPER = PolicyDocument.model_validate(
    {
        "rules": [
            {
                "id": "read-workspace",
                "effect": "ALLOW",
                "actions": ["file.read", "file.list", "db.query"],
                "resources": ["workspace:/**"],
                "reason": "The agent can read its own workspace.",
            },
            {
                "id": "write-workspace",
                "effect": "ALLOW",
                "actions": ["file.write", "email.draft"],
                "resources": ["workspace:/**", "mailto:**"],
                "reason": "The agent can write in its own workspace.",
            },
            {
                "id": "ask-before-config",
                "effect": "REQUIRE_APPROVAL",
                "actions": ["file.write", "file.delete", "db.modify"],
                "resources": ["workspace:/**/config/**", "workspace:/**/*.db"],
                "reason": "Settings and databases need a person's yes.",
            },
            {
                "id": "ask-before-restricted",
                "effect": "REQUIRE_APPROVAL",
                "actions": ["file.*", "db.*"],
                "resources": ["workspace:/**"],
                "when": {"sensitivity_at_least": "restricted"},
                "reason": "This data is classed as restricted.",
            },
            {
                "id": "delete-workspace",
                "effect": "REQUIRE_APPROVAL",
                "actions": ["file.delete"],
                "resources": ["workspace:/**"],
                "reason": "AEGIS cannot bring back a deleted file.",
            },
            {
                "id": "read-commands",
                "effect": "ALLOW",
                "actions": ["shell.exec"],
                "when": {"commands": _READ_COMMANDS, "side_effect": False},
                "reason": "The workspace is read-only for this command.",
            },
            {
                "id": "ask-before-changes",
                "effect": "REQUIRE_APPROVAL",
                "actions": ["shell.exec"],
                "when": {"commands": _READ_COMMANDS, "side_effect": True},
                "reason": "The command asks to change files.",
            },
            {
                "id": "ask-before-code",
                "effect": "REQUIRE_APPROVAL",
                "actions": ["shell.exec"],
                "when": {
                    "commands": ["python3", "python", "node", "find", "sed", "awk", "cp", "mv"]
                },
                "reason": "This command can run code or change many files.",
            },
            {
                "id": "local-git",
                "effect": "ALLOW",
                "actions": ["git.run"],
                "resources": ["git:**"],
                "reason": "Local git work stays in the workspace.",
            },
        ],
        "limits": {"max_actions_per_session": 300, "max_spend_usd_per_day": "5.00"},
    }
)

TEMPLATES = {
    "read-only": ("Read files in the workspace. Change nothing.", READ_ONLY),
    "workspace-developer": (
        "Read and write in the workspace, and run safe commands. Ask a person before risky steps.",
        WORKSPACE_DEVELOPER,
    ),
}
