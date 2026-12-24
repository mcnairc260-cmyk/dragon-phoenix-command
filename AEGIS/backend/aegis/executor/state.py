"""The stop switch of the executor.

The switch lives in a file, so it stays on after a restart. It works without the database and
without the control plane.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from threading import Lock


class StopSwitch:
    def __init__(self, folder: Path) -> None:
        self._file = folder / "stop-switch.json"
        self._lock = Lock()
        folder.mkdir(parents=True, exist_ok=True)
        self.halted, self.epoch, self.reason = self._load()

    def _load(self) -> tuple[bool, int, str]:
        try:
            data = json.loads(self._file.read_text(encoding="utf-8"))
            return bool(data["halted"]), int(data["epoch"]), str(data.get("reason", ""))
        except FileNotFoundError:
            return False, 0, ""
        except (OSError, ValueError, KeyError, TypeError):
            # A damaged file must never turn the switch off.
            return True, 0, "The stop file is damaged."

    def _save(self) -> None:
        temporary = self._file.with_suffix(".tmp")
        with temporary.open("w", encoding="utf-8") as file:
            json.dump(
                {
                    "halted": self.halted,
                    "epoch": self.epoch,
                    "reason": self.reason,
                    "at": time.time(),
                },
                file,
            )
            file.flush()
            os.fsync(file.fileno())
        temporary.replace(self._file)

    def halt(self, epoch: int | None, reason: str) -> None:
        with self._lock:
            self.halted, self.reason = True, reason
            self.epoch = max(self.epoch, epoch or 0)
            self._save()

    def resume(self, epoch: int) -> bool:
        """Only a newer epoch can turn the switch off, so an old message cannot be used again."""
        with self._lock:
            if epoch <= self.epoch:
                return False
            self.halted, self.epoch, self.reason = False, epoch, ""
            self._save()
            return True

    def accepts(self, epoch: int) -> str | None:
        """Return None when a permit of this epoch may run, or the reason why not."""
        with self._lock:
            if self.halted:
                return "The emergency stop is on."
            if epoch < self.epoch:
                return "The permit is from before the last emergency stop."
            if epoch > self.epoch:
                self.epoch = epoch
                self._save()
            return None
