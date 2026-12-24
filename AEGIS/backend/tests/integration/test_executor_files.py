"""File actions and permit checks. These tests need no Docker."""

from __future__ import annotations

import os
import time

import pytest

from aegis.core.permits import PURPOSE_PERMIT, Precondition, seal
from aegis.executor.state import StopSwitch
from aegis.services.executor_client import ExecutorNotReachedError, ExecutorOrderError

from .conftest import ExecutorRig, make_rig


class TestFiles:
    def test_write_read_list_delete(self, rig: ExecutorRig) -> None:
        wrote = rig.run("file.write", {"path": "notes/a.txt", "content": "héllo"})
        assert (wrote.status, wrote.data["bytes_written"]) == ("SUCCEEDED", 6)
        read = rig.run("file.read", {"path": "/workspace/notes/a.txt"})
        assert read.data == {"content": "héllo", "size": 6}
        listed = rig.run("file.list", {"path": "notes"})
        assert listed.data["entries"] == [{"name": "a.txt", "kind": "file", "size": 6}]
        assert rig.run("file.list", {}).data["entries"][0]["name"] == "notes"
        assert rig.run("file.delete", {"path": "notes/a.txt"}).status == "SUCCEEDED"
        gone = rig.run("file.read", {"path": "notes/a.txt"})
        assert (gone.status, gone.error_code, gone.started) == ("FAILED", "NOT_FOUND", False)

    def test_modes(self, rig: ExecutorRig) -> None:
        def write(mode: str, content: str) -> str | None:
            return rig.run("file.write", {"path": "a", "content": content, "mode": mode}).error_code

        assert write("create", "1") is None
        assert write("create", "2") == "ALREADY_EXISTS"
        assert write("append", "3") is None
        assert (rig.folder / "a").read_text() == "13"
        assert write("overwrite", "4") is None
        assert (rig.folder / "a").read_text() == "4"
        assert [p.name for p in rig.folder.iterdir()] == ["a"], "no temporary file stays"

    def test_the_file_must_be_as_it_was_at_the_decision(self, rig: ExecutorRig) -> None:
        file = rig.folder / "a"
        file.write_text("old")
        seen = rig.inspect("a")
        assert seen.sha256 is not None
        file.write_text("new")
        params = {"path": "a", "content": "x", "mode": "overwrite"}
        result = rig.run("file.write", params, precondition=seen)
        assert (result.error_code, result.started) == ("PRECONDITION_CHANGED", False)
        assert file.read_text() == "new"
        assert (
            rig.run("file.delete", {"path": "a"}, precondition=seen).error_code
            == "PRECONDITION_CHANGED"
        )
        nothing = Precondition(exists=False)
        assert (
            rig.run("file.write", params, precondition=nothing).error_code == "PRECONDITION_CHANGED"
        )

    @pytest.mark.parametrize("target", ["/etc/passwd", "../other/secret.txt"])
    def test_links_never_lead_outside(self, rig: ExecutorRig, target: str) -> None:
        other = rig.settings.workspaces_dir / "other"
        other.mkdir(parents=True)
        (other / "secret.txt").write_text("secret")
        (rig.folder / "link").symlink_to(target)
        assert rig.run("file.read", {"path": "link"}).error_code == "NOT_A_FILE"
        write = {"path": "link", "content": "x", "mode": "append"}
        assert rig.run("file.write", write).error_code == "NOT_A_FILE"
        assert rig.run("file.delete", {"path": "link"}).error_code == "NOT_A_FILE"
        assert (other / "secret.txt").read_text() == "secret"

    def test_linked_folders_never_lead_outside(self, rig: ExecutorRig) -> None:
        other = rig.settings.workspaces_dir / "other"
        other.mkdir(parents=True)
        (other / "secret.txt").write_text("secret")
        (rig.folder / "dir").symlink_to("../other")
        for action, params in [
            ("file.read", {"path": "dir/secret.txt"}),
            ("file.list", {"path": "dir"}),
            ("file.write", {"path": "dir/new.txt", "content": "x"}),
            ("file.write", {"path": "dir/sub/new.txt", "content": "x"}),
            ("file.delete", {"path": "dir/secret.txt"}),
        ]:
            result = rig.run(action, params)
            assert (result.status, result.error_code) == ("FAILED", "NOT_A_FOLDER"), action
        assert [p.name for p in other.iterdir()] == ["secret.txt"]

    def test_a_link_swapped_in_during_the_work_does_not_help(self, rig: ExecutorRig) -> None:
        """Another process swaps a folder and a link all the time. No read may leave the workspace."""
        other = rig.settings.workspaces_dir / "other"
        other.mkdir(parents=True)
        (other / "f").write_text("SECRET")
        real, link = rig.folder / "real", rig.folder / "swap"
        real.mkdir()
        (real / "f").write_text("fine")
        child = os.fork()
        if child == 0:  # pragma: no cover - runs in the child process
            end = time.time() + 3
            while time.time() < end:
                for target in ("real", "../other"):
                    temporary = rig.folder / "tmp"
                    temporary.symlink_to(target)
                    os.replace(temporary, link)
                link.unlink()
                real.rename(link)
                link.rename(real)
            os._exit(0)
        workspace = rig.executor.workspace(rig.agent_id)
        seen = set()
        end = time.time() + 2
        while time.time() < end:
            try:
                seen.add(workspace.read("swap/f", 100)[0])
            except Exception as exc:
                seen.add(type(exc).__name__)
        os.waitpid(child, 0)
        assert b"SECRET" not in seen
        assert seen >= {b"fine", "AdapterError"}, "the test must really hit both states"

    def test_special_files_do_not_block(self, rig: ExecutorRig) -> None:
        os.mkfifo(rig.folder / "pipe")
        began = time.monotonic()
        assert rig.run("file.read", {"path": "pipe"}).error_code == "NOT_A_FILE"
        assert time.monotonic() - began < 2

    def test_binary_files_are_not_handed_out(self, rig: ExecutorRig) -> None:
        (rig.folder / "b.bin").write_bytes(b"\x00\x01secret")
        assert rig.run("file.read", {"path": "b.bin"}).data == {"binary": True, "size": 8}

    def test_long_files_are_cut(self, rig: ExecutorRig) -> None:
        (rig.folder / "long").write_text("a" * 5000)
        result = rig.run("file.read", {"path": "long", "max_bytes": 100})
        assert (len(result.data["content"]), result.data["size"], result.truncated) == (
            100,
            5000,
            True,
        )

    def test_a_full_workspace_refuses_new_data(self, tmp_path) -> None:
        rig = make_rig(tmp_path, max_workspace_mb=1)
        (rig.folder / "big").write_bytes(b"x" * 1_000_000)
        result = rig.run("file.write", {"path": "more", "content": "x" * 60_000})
        assert (result.error_code, result.started) == ("WORKSPACE_FULL", False)

    def test_an_email_draft_is_only_a_file(self, rig: ExecutorRig) -> None:
        params = {"to": ["A@example.com"], "subject": "Hi", "body": "text"}
        result = rig.run("email.draft", params)
        text = (rig.folder / result.data["draft"]).read_text()
        assert "draft, not sent" in text
        assert "To: a@example.com" in text


class TestPermits:
    def test_no_permit_no_action(self, rig: ExecutorRig) -> None:
        permit, params = rig.permit("file.write", {"path": "a", "content": "x"})
        sealed = seal(b"another key that is long enough to use", PURPOSE_PERMIT, permit)
        for body in (
            {"permit": sealed, "params": params},
            {"permit": {}, "params": params},
            {
                "permit": {"message": permit.model_dump(mode="json"), "signature": ""},
                "params": params,
            },
        ):
            assert rig.http.post("/v1/execute", json=body).status_code == 403
        assert not (rig.folder / "a").exists()

    def test_a_permit_works_one_time(self, rig: ExecutorRig) -> None:
        permit, params = rig.permit("file.write", {"path": "a", "content": "x", "mode": "append"})
        assert rig.client.execute(permit, params).status == "SUCCEEDED"
        second = rig.client.execute(permit, params)
        assert (second.status, second.error_code, second.started) == (
            "REFUSED",
            "PERMIT_USED",
            False,
        )
        assert (rig.folder / "a").read_text() == "x"

    def test_the_parameters_cannot_change(self, rig: ExecutorRig) -> None:
        permit, params = rig.permit("file.write", {"path": "a", "content": "x"})
        result = rig.client.execute(permit, {**params, "content": "evil"})
        assert result.error_code == "PARAMS_CHANGED"
        assert not (rig.folder / "a").exists()

    def test_an_old_permit_is_refused(self, rig: ExecutorRig) -> None:
        permit, params = rig.permit("file.read", {"path": "a"})
        old = permit.model_copy(
            update={"issued_at": time.time() - 60, "expires_at": time.time() - 30}
        )
        assert rig.client.execute(old, params).error_code == "PERMIT_EXPIRED"
        long_life = permit.model_copy(update={"expires_at": time.time() + 3600})
        assert rig.client.execute(long_life, params).error_code == "PERMIT_EXPIRED"

    def test_a_permit_from_before_a_restart_is_refused(self, rig: ExecutorRig) -> None:
        permit, params = rig.permit("file.read", {"path": "a"})
        rig.executor.started_at = time.time() + 1
        assert rig.client.execute(permit, params).error_code == "EXECUTOR_RESTARTED"

    @pytest.mark.parametrize(
        ("action", "params"),
        [
            ("file.read", {"path": "../../etc/passwd", "max_bytes": 100}),
            ("shell.exec", {"argv": ["bash", "-c", "id"], "timeout_seconds": 5}),
            ("payment.transfer", {"recipient": "x", "amount_usd": "1", "memo": ""}),
        ],
    )
    def test_the_executor_checks_fixed_limits_again(
        self, rig: ExecutorRig, action: str, params: dict[str, object]
    ) -> None:
        """Even a correct signature does not open the workspace border."""
        permit = rig.client.permit(
            action_id="0" * 8 + "-0000-0000-0000-" + "0" * 12,
            agent_id=rig.agent_id,
            session_id=rig.session_id,
            action=action,
            params=params,
            epoch=1,
            timeout_seconds=5,
            max_output_bytes=1000,
        )
        result = rig.client.execute(permit, params)
        assert result.status == "REFUSED"
        assert result.error_code in {"ACTION_INVALID", "ADAPTER_NOT_AVAILABLE"}

    def test_a_strange_agent_id_cannot_name_a_folder(self, rig: ExecutorRig) -> None:
        for agent_id in ("../../etc", "", "a/b"):
            permit, params = rig.permit("file.list", {}, agent_id=agent_id)
            assert rig.client.execute(permit, params).error_code == "AGENT_ID_INVALID"

    def test_too_many_actions_at_once(self, tmp_path) -> None:
        rig = make_rig(tmp_path, max_running=1)
        from aegis.executor.operation import Operation

        rig.executor.operations.add(Operation("x", "a", "s", "file.read"))
        assert rig.run("file.list", {}).error_code == "EXECUTOR_BUSY"


class TestStopSwitch:
    def test_stop_and_release(self, rig: ExecutorRig) -> None:
        assert rig.run("file.list", {}).status == "SUCCEEDED"
        rig.client.control("halt", epoch=2, reason="test")
        stopped = rig.run("file.list", {}, epoch=2)
        assert (stopped.status, stopped.error_code, stopped.started) == (
            "REFUSED",
            "STOPPED",
            False,
        )
        for old in (1, 2):
            with pytest.raises(ExecutorOrderError):
                rig.client.control("resume", epoch=old)
        rig.client.control("resume", epoch=3)
        assert rig.run("file.list", {}, epoch=2).error_code == "STOPPED", "old permits stay void"
        assert rig.run("file.list", {}, epoch=3).status == "SUCCEEDED"

    def test_the_stop_survives_a_restart(self, rig: ExecutorRig) -> None:
        rig.client.control("halt", reason="no database")
        switch = StopSwitch(rig.settings.state_dir)
        assert (switch.halted, switch.epoch) == (True, 1 if rig.executor.switch.epoch else 0)

    @pytest.mark.parametrize("content", ["", "{", "[]", '{"halted": false}'])
    def test_a_damaged_file_means_stop(self, tmp_path, content: str) -> None:
        (tmp_path / "stop-switch.json").write_text(content)
        assert StopSwitch(tmp_path).halted

    def test_orders_need_the_key_and_work_one_time(self, rig: ExecutorRig) -> None:
        body = {"control": {"message": {"kind": "halt"}, "signature": "0" * 64}}
        assert rig.http.post("/v1/control", json=body).status_code == 403
        assert not rig.executor.switch.halted
        rig.client._key = b"wrong"
        with pytest.raises(ExecutorNotReachedError):
            rig.client.control("status")

    def test_a_kill_order_needs_a_target(self, rig: ExecutorRig) -> None:
        with pytest.raises(ExecutorOrderError):
            rig.client.control("kill")

    def test_a_large_body_is_refused(self, rig: ExecutorRig) -> None:
        assert rig.http.post("/v1/execute", content=b"x" * 8_000_001).status_code == 413
