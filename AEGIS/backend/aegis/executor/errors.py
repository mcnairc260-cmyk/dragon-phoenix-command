from __future__ import annotations


class AdapterError(Exception):
    """The action did not work. ``started`` says if something may have happened already."""

    def __init__(self, code: str, message: str, *, started: bool = True) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.started = started
