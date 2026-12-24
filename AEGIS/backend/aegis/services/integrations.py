"""What AEGIS connects to, and how much control it really has in each case.

The levels are honest on purpose:

ENFORCED: the action runs only through AEGIS, so AEGIS can block it.
PARTLY_ENFORCED: AEGIS controls its own tools. The program also has tools that AEGIS cannot see.
OBSERVED: AEGIS only gets reports. It cannot block anything.
PLANNED: this does not exist yet.
"""

from __future__ import annotations

from typing import Any


def overview(executor: dict[str, Any] | None, mcp_active: int) -> list[dict[str, str]]:
    providers = set(executor["providers"]) if executor else set()

    def provider(name: str, variable: str) -> str:
        if executor is None:
            return "Unknown: the executor does not answer."
        if name in providers:
            return "Ready"
        return f"Off. Set {variable} for the executor to use it."

    return [
        {
            "id": "python-sdk",
            "name": "Your own Python agents",
            "level": "ENFORCED",
            "state": "Ready",
            "what": "The agent uses the AEGIS SDK for its actions. AEGIS runs them in its executor.",
            "limits": "AEGIS sees only the actions that go through the SDK. Run the agent without "
            "other rights: no own keys, no own shell, no own network.",
        },
        {
            "id": "mock-agent",
            "name": "Mock agent",
            "level": "ENFORCED",
            "state": "Ready",
            "what": "A test agent with fixed steps and a fake model. It costs nothing.",
            "limits": "It is only for tests and demonstrations.",
        },
        {
            "id": "anthropic",
            "name": "Anthropic Claude API",
            "level": "ENFORCED",
            "state": provider("anthropic", "ANTHROPIC_API_KEY"),
            "what": "The agent asks AEGIS for each model call. The key stays in the executor. "
            "Budgets and token limits apply before each call.",
            "limits": "AEGIS estimates the cost from public prices. The bill of the provider counts.",
        },
        {
            "id": "openai",
            "name": "OpenAI API and compatible servers",
            "level": "ENFORCED",
            "state": provider("openai", "AEGIS_OPENAI_API_KEY and AEGIS_OPENAI_BASE_URL"),
            "what": "The same way as the Claude API, with the chat completions format.",
            "limits": "Tested against a local test server only, not against the real service.",
        },
        {
            "id": "ollama",
            "name": "Local models with Ollama",
            "level": "ENFORCED",
            "state": provider("ollama", "AEGIS_OLLAMA_URL"),
            "what": "Local models through the same path. They have no price, so only token limits "
            "apply.",
            "limits": "Tested against a local test server only, not against a real Ollama.",
        },
        {
            "id": "mcp-servers",
            "name": "MCP servers behind AEGIS",
            "level": "ENFORCED",
            "state": f"{mcp_active} active" if mcp_active else "Ready. No server is registered.",
            "what": "AEGIS starts a registered MCP server in a sandbox without a network and checks "
            "each tool call.",
            "limits": "Only local servers that talk over standard input and output. Servers on the "
            "web are planned.",
        },
        {
            "id": "mcp-clients",
            "name": "Claude Code, Codex and other MCP clients",
            "level": "PARTLY_ENFORCED",
            "state": "Ready at /mcp",
            "what": "The client gets the governed tools of AEGIS as an MCP server.",
            "limits": "AEGIS does not see the built-in tools of the client, for example its own "
            "shell. Switch them off in the client, or it can go around AEGIS.",
        },
        {
            "id": "observed",
            "name": "Agents that only report",
            "level": "OBSERVED",
            "state": "Ready",
            "what": "The agent tells AEGIS what it did somewhere else. This gives one shared history.",
            "limits": "AEGIS cannot block these actions and cannot prove that a report is true.",
        },
        {
            "id": "gemini",
            "name": "Google Gemini API",
            "level": "PLANNED",
            "state": "Not built",
            "what": "An adapter for the Gemini format.",
            "limits": "AEGIS cannot supervise Gemini agents today, except through the SDK.",
        },
        {
            "id": "frameworks",
            "name": "Agent frameworks from other makers",
            "level": "PLANNED",
            "state": "Not built",
            "what": "Ready-made wrappers for popular frameworks.",
            "limits": "Today you must wrap each tool yourself with the SDK. The integration guide "
            "shows how.",
        },
        {
            "id": "mcp-remote",
            "name": "MCP servers on the web",
            "level": "PLANNED",
            "state": "Not built",
            "what": "MCP servers over HTTP with sign-in.",
            "limits": "Only local MCP servers work today.",
        },
        {
            "id": "email-payments-deploy",
            "name": "Sending email, payments, deployment, credentials",
            "level": "PLANNED",
            "state": "Judged, never run",
            "what": "AEGIS knows these actions and applies the policy to them.",
            "limits": "There is no adapter, so AEGIS always blocks them. Nothing is sent or paid.",
        },
    ]
