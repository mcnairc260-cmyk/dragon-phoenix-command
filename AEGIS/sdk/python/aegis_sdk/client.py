"""Talk to AEGIS over HTTP."""

from __future__ import annotations

import os
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import TracebackType
from typing import Any, Self

import httpx

RUNNING = "EXECUTING"
WAITING = "PENDING_APPROVAL"


class AegisError(Exception):
    """AEGIS refused the request itself, for example because the token is not valid."""

    def __init__(self, code: str, message: str, status: int) -> None:
        super().__init__(f"{message} ({code})")
        self.code, self.message, self.status = code, message, status


class AegisUnavailable(Exception):
    """AEGIS did not answer, also not after two more tries. Do not act without it.

    When this happens in the middle of an action, the action can have run. The log of AEGIS knows.
    """


@dataclass(frozen=True)
class Outcome:
    """What happened to one action."""

    action_id: str
    action: str
    status: str
    decision: str
    reason_codes: list[str]
    explanation: str
    correlation_id: str = ""
    risk: dict[str, Any] = field(default_factory=dict)
    approval: dict[str, Any] | None = None
    result: Any = None
    error: dict[str, Any] | None = None

    @property
    def ok(self) -> bool:
        """The action ran and worked."""
        return self.status == "SUCCEEDED"

    @property
    def blocked(self) -> bool:
        """AEGIS or a person said no. Nothing ran."""
        return self.status in ("DENIED", "REJECTED", "EXPIRED", "CANCELLED")

    @property
    def waiting(self) -> bool:
        """A person must decide. Nothing ran until now."""
        return self.status == WAITING

    @property
    def problem(self) -> str:
        """Why it did not work, in words."""
        if self.ok:
            return ""
        return (self.error or {}).get("message") or self.explanation

    @classmethod
    def read(cls, data: Mapping[str, Any]) -> Outcome:
        names = cls.__dataclass_fields__
        return cls(**{k: v for k, v in data.items() if k in names})


class Aegis:
    """One agent. It signs in with its own token."""

    def __init__(
        self,
        url: str | None = None,
        token: str | None = None,
        *,
        timeout: float = 330,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        url = url or os.environ.get("AEGIS_URL", "http://localhost:8080")
        token = token or os.environ.get("AEGIS_TOKEN", "")
        if not token:
            raise ValueError("Set AEGIS_TOKEN, or give a token.")
        self._http = httpx.Client(
            base_url=url.rstrip("/") + "/agent/v1",
            headers={"authorization": f"Bearer {token}", "user-agent": "aegis-sdk/0.1"},
            timeout=httpx.Timeout(timeout, connect=10),
            transport=transport,
        )

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self, kind: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        self.close()

    def close(self) -> None:
        self._http.close()

    def call(self, method: str, path: str, body: Any = None) -> Any:
        """Send a request. A lost connection gives two more tries. Every write that must not
        happen twice carries its own key, so AEGIS sees that it is the same request."""
        for attempt in range(3):
            try:
                answer = self._http.request(method, path, json=body)
                break
            except httpx.TransportError as exc:
                if attempt == 2:
                    raise AegisUnavailable("AEGIS does not answer.") from exc
                time.sleep(0.3 * (attempt + 1))
        try:
            data = answer.json()
        except ValueError as exc:
            raise AegisUnavailable(f"AEGIS sent no JSON ({answer.status_code}).") from exc
        if answer.status_code >= 400 and "action_id" not in data:
            error = data.get("error") or {}
            raise AegisError(
                str(error.get("code", "UNKNOWN")),
                str(error.get("message", "AEGIS refused the request.")),
                answer.status_code,
            )
        return data

    def me(self) -> dict[str, Any]:
        """Who AEGIS thinks this agent is, and what it is registered for."""
        found: dict[str, Any] = self.call("GET", "/me")
        return found

    def action_types(self) -> list[dict[str, Any]]:
        """Every action type with the exact shape of its parameters."""
        found: list[dict[str, Any]] = self.call("GET", "/action-types")
        return found

    def session(self, label: str = "") -> Session:
        """Start a piece of work. Limits and warning marks count for each session."""
        return Session(self, str(self.call("POST", "/sessions", {"label": label})["session_id"]))

    def observe(
        self, action: str, resource: str = "", outcome: str = "UNKNOWN", **details: Any
    ) -> None:
        """Report something that this agent already did somewhere else. AEGIS only writes it down."""
        body = {"action": action, "resource": resource, "outcome": outcome, "details": details}
        self.call("POST", "/observations", body)


class Session:
    """A piece of work of one agent."""

    def __init__(self, aegis: Aegis, session_id: str) -> None:
        self.aegis, self.id = aegis, session_id

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self, kind: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        try:
            self.end()
        except (AegisError, AegisUnavailable):
            if kind is None and self._still_open():
                raise

    def _still_open(self) -> bool:
        try:
            return bool(self.state()["status"] == "ACTIVE")
        except (AegisError, AegisUnavailable):
            return False

    def state(self) -> dict[str, Any]:
        found: dict[str, Any] = self.aegis.call("GET", f"/sessions/{self.id}")
        return found

    def end(self) -> None:
        self.aegis.call("POST", f"/sessions/{self.id}/end")

    def act(
        self,
        action: str,
        params: Mapping[str, Any],
        *,
        reason: str = "",
        wait: float = 0,
        parent: str | None = None,
    ) -> Outcome:
        """Ask AEGIS for one action, and get the outcome.

        ``wait`` is the number of seconds to wait for a person when the action needs approval.
        """
        body = {
            "session_id": self.id,
            "action": action,
            "params": dict(params),
            "reason": reason,
            "parent_action_id": parent,
            "idempotency_key": uuid.uuid4().hex,
        }
        return self.follow(Outcome.read(self.aegis.call("POST", "/actions", body)), wait=wait)

    def look(self, action_id: str) -> Outcome:
        """The state of an earlier action."""
        return Outcome.read(self.aegis.call("GET", f"/actions/{action_id}"))

    def follow(self, outcome: Outcome, *, wait: float = 0) -> Outcome:
        """Wait until the action is finished, or until the time for the person is over."""
        end = time.monotonic() + wait
        pause = 0.2
        while outcome.status == RUNNING or (outcome.waiting and time.monotonic() < end):
            time.sleep(pause)
            pause = min(pause * 1.5, 2.0)
            outcome = self.look(outcome.action_id)
        return outcome
