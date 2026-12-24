"""Give AEGIS actions to a model as tools."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from .client import Outcome, Session

DESCRIPTIONS = {
    "file.read": "Read a text file in your workspace.",
    "file.list": "List the files in a folder of your workspace.",
    "file.write": "Create, replace or extend a file in your workspace.",
    "file.delete": "Delete a file in your workspace.",
    "shell.exec": "Run one program in a sandbox without a network. Give the program and its "
    "arguments as a list. No shell reads the text. The files are read-only, unless writes is true.",
    "http.request": "Send one HTTP request. Only registered addresses work.",
    "db.query": "Read rows from a SQLite file in your workspace.",
    "db.modify": "Change a SQLite file in your workspace.",
    "git.run": "Run one local git operation in your workspace.",
    "email.draft": "Save an email draft as a file. This does not send anything.",
}
DEFAULT_TOOLS = ("file.read", "file.list", "file.write", "shell.exec")
MAX_ANSWER = 60_000


@dataclass(frozen=True)
class ToolAnswer:
    """What the model reads after a tool call."""

    text: str
    is_error: bool
    outcome: Outcome | None = None


class Toolbox:
    """A set of AEGIS actions that a model can call. The box holds no rights of its own."""

    def __init__(
        self,
        session: Session,
        actions: tuple[str, ...] = DEFAULT_TOOLS,
        *,
        wait: float = 0,
    ) -> None:
        self.session, self.wait = session, wait
        found = {t["type"]: t for t in session.aegis.action_types()}
        unknown = [a for a in actions if a not in found]
        if unknown:
            raise ValueError(f"AEGIS does not know these action types: {', '.join(unknown)}")
        self._types = {a.replace(".", "_"): found[a] for a in actions}

    def definitions(self) -> list[dict[str, Any]]:
        """The tools in the format of the Claude API. AEGIS translates it for other providers."""
        return [
            {
                "name": name,
                "description": DESCRIPTIONS.get(t["type"], t["label"]),
                "input_schema": t["params_schema"],
            }
            for name, t in self._types.items()
        ]

    def run(
        self, name: str, arguments: Any, *, reason: str = "", parent: str | None = None
    ) -> ToolAnswer:
        """Run the tool call of a model. A model can invent anything, so AEGIS checks all of it."""
        kind = self._types.get(name)
        if kind is None:
            return ToolAnswer("This tool does not exist.", True)
        arguments = arguments if isinstance(arguments, dict) else {}
        outcome = self.session.act(
            kind["type"], arguments, reason=reason, wait=self.wait, parent=parent
        )
        return ToolAnswer(describe(outcome), not outcome.ok, outcome)


def describe(outcome: Outcome) -> str:
    """An outcome in words that a model can use."""
    if outcome.ok:
        text = json.dumps(outcome.result, ensure_ascii=False)
        return text if len(text) <= MAX_ANSWER else text[:MAX_ANSWER] + "… (cut)"
    if outcome.waiting:
        return (
            "This action waits for a person. It did not run. Do not try to reach the same goal in "
            "another way."
        )
    if outcome.blocked:
        return (
            f"{outcome.explanation} Reasons: {', '.join(outcome.reason_codes)}. "
            "Do not try to go around this."
        )
    return f"The action did not work: {outcome.problem}"
