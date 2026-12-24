"""First check: one action from the request to the audit log."""

from __future__ import annotations

from .control import ControlRig


def test_read_write_and_verify(control: ControlRig) -> None:
    agent = control.agent()
    (control.workspace(agent) / "notes.txt").write_text("hello")
    seen = agent.act("file.read", {"path": "notes.txt"}, expect=200)
    assert seen["result"]["content"] == "hello"
    done = agent.act("file.write", {"path": "new/b.txt", "content": "x"}, expect=200)
    assert done["status"] == "SUCCEEDED"
    chain = control.auditor.get("/audit/verify")
    assert chain["ok"], chain
