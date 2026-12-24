"""Running actions, and how to stop them."""

from __future__ import annotations

import contextlib
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from threading import Event, Lock


@dataclass
class Operation:
    action_id: str
    agent_id: str
    session_id: str
    action: str
    started_at: float = field(default_factory=time.time)
    cancelled: Event = field(default_factory=Event)
    _hooks: list[Callable[[], object]] = field(default_factory=list)
    _lock: Lock = field(default_factory=Lock)

    def on_cancel(self, hook: Callable[[], object]) -> None:
        with self._lock:
            self._hooks.append(hook)
        if self.cancelled.is_set():
            hook()

    def cancel(self) -> None:
        self.cancelled.set()
        with self._lock:
            hooks = list(self._hooks)
        for hook in hooks:
            with contextlib.suppress(Exception):
                hook()


MEMORY_SECONDS = 600
"""How long a stop order is remembered. Permits live much shorter than this."""


class Operations:
    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._running: dict[str, Operation] = {}
        self._stopped: dict[str, float] = {}
        self._lock = Lock()

    def add(self, operation: Operation) -> bool:
        with self._lock:
            if len(self._running) >= self._limit or operation.action_id in self._running:
                return False
            self._running[operation.action_id] = operation
            return True

    def remove(self, operation: Operation) -> None:
        with self._lock:
            self._running.pop(operation.action_id, None)

    def all(self) -> list[Operation]:
        with self._lock:
            return list(self._running.values())

    def remember_stop(self, targets: list[str | None], issued_at: float) -> None:
        """Refuse all older permits for these actions, sessions or agents.

        A permit can still be on its way when the stop order arrives. Without this memory it would
        start after the stop.
        """
        with self._lock:
            self._stopped = {
                t: at for t, at in self._stopped.items() if at > issued_at - MEMORY_SECONDS
            }
            for target in targets:
                if target:
                    self._stopped[target] = max(issued_at, self._stopped.get(target, 0.0))

    def stopped_since(self, operation: Operation, issued_at: float) -> bool:
        with self._lock:
            return any(
                self._stopped.get(target, 0.0) >= issued_at
                for target in (operation.action_id, operation.session_id, operation.agent_id)
            )

    def cancel(
        self,
        *,
        action_id: str | None = None,
        session_id: str | None = None,
        agent_id: str | None = None,
    ) -> int:
        """Stop the operations that match. Without a filter: stop all."""
        chosen = [
            o
            for o in self.all()
            if (action_id is None or o.action_id == action_id)
            and (session_id is None or o.session_id == session_id)
            and (agent_id is None or o.agent_id == agent_id)
        ]
        for operation in chosen:
            operation.cancel()
        return len(chosen)
