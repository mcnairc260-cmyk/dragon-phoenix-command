"""Attacks against the real Docker sandbox."""

from __future__ import annotations

import json
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from aegis.core.permits import McpTarget
from aegis.core.policy import Sensitivity
from aegis.core.visibility import FileRule, VisibleFiles
from aegis.services.executor_client import ExecutorOrderError

from .conftest import ExecutorRig, make_rig, needs_docker

pytestmark = needs_docker

DEMO_MCP = ["python3", "-I", "/opt/aegis/demo_mcp_server.py"]


def python(rig: ExecutorRig, code: str, **fields: Any) -> Any:
    """Put a program in the workspace and run it. That is what an attacker with write rights does."""
    (rig.folder / "p.py").write_text(code)
    params = {"argv": ["python3", "p.py"], "writes": True, "timeout_seconds": 20}
    return rig.run("shell.exec", params, **fields)


class TestWalls:
    def test_what_a_command_can_see(
        self, rig: ExecutorRig, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("AEGIS_TEST_HOST_SECRET", "must-not-leak")
        result = python(
            rig,
            """
import json, os, socket, pathlib
def attempt(f):
    try: return str(f())[:80]
    except OSError as e: return "blocked:" + type(e).__name__
status = dict(l.split(":\\t",1) for l in open("/proc/self/status").read().splitlines() if ":\\t" in l)
print(json.dumps({
  "uid": os.getuid(), "caps": status["CapEff"], "no_new_privs": status["NoNewPrivs"], "seccomp": status["Seccomp"],
  "env": sorted(os.environ), "net": sorted(os.listdir("/sys/class/net")),
  "write_root": attempt(lambda: open("/etc/x", "w")), "write_bin": attempt(lambda: open("/usr/bin/x", "w")),
  "docker": os.path.exists("/var/run/docker.sock"), "host_home": os.path.exists("/home/user"),
  "connect": attempt(lambda: socket.create_connection(("1.1.1.1", 443), 2)),
  "dns": attempt(lambda: socket.getaddrinfo("example.com", 443)),
  "mounts": sorted({l.split()[4] for l in open("/proc/self/mountinfo") if "/workspace" in l}),
  "setuid": attempt(lambda: os.setuid(0)),
  "workspace": attempt(lambda: pathlib.Path("ok.txt").write_text("1")),
}))""",
        )
        assert result.status == "SUCCEEDED", result
        seen = json.loads(result.data["stdout"])
        assert seen["uid"] == 10001
        assert int(seen["caps"], 16) == 0
        assert (seen["no_new_privs"], seen["seccomp"]) == ("1", "2")
        assert seen["env"] == ["HOME", "HOSTNAME", "LANG", "LC_CTYPE", "PATH"] or seen["env"] == [
            "HOME",
            "HOSTNAME",
            "LANG",
            "PATH",
        ]
        assert seen["net"] == ["lo"]
        assert seen["write_root"].startswith("blocked")
        assert seen["write_bin"].startswith("blocked")
        assert (seen["docker"], seen["host_home"]) == (False, False)
        assert seen["connect"].startswith("blocked")
        assert seen["dns"].startswith("blocked")
        assert seen["mounts"] == ["/workspace"]
        assert seen["setuid"].startswith("blocked")
        assert (rig.folder / "ok.txt").read_text() == "1"

    def test_no_program_runs_from_tmp(self, rig: ExecutorRig) -> None:
        result = python(
            rig,
            "import shutil, subprocess\nshutil.copy('/usr/bin/id', '/tmp/id')\n"
            "try: subprocess.run(['/tmp/id'])\nexcept PermissionError: print('blocked')",
        )
        assert result.data["stdout"].strip() == "blocked"

    def test_arguments_are_never_shell_text(self, rig: ExecutorRig) -> None:
        text = "$(id); `id` | cat /etc/passwd && echo hi > x"
        result = rig.run("shell.exec", {"argv": ["echo", text]})
        assert result.data["stdout"].strip() == text
        assert not (rig.folder / "x").exists()

    def test_one_agent_cannot_see_the_files_of_another(self, rig: ExecutorRig) -> None:
        other = rig.executor.workspace("0" * 8 + "-0000-0000-0000-" + "1" * 12).path
        (other / "private.txt").write_text("private")
        result = rig.run(
            "shell.exec",
            {"argv": ["find", "/", "-name", "private.txt", "-not", "-path", "/proc/*"]},
        )
        assert "private.txt" not in result.data["stdout"]


class TestHiddenFiles:
    """A rule about files also holds for commands, git and MCP servers."""

    RULES = VisibleFiles(
        permitted=("**",),
        show=(FileRule(paths=("workspace:/**",)),),
        hide=(
            FileRule(paths=("workspace:/**/.env", "workspace:/**/*.key", "workspace:/**/.ssh/**")),
            FileRule(paths=("workspace:/**",), at_least=Sensitivity.RESTRICTED),
        ),
        levels=(("workspace:/**/secrets/**", Sensitivity.RESTRICTED),),
    )

    @pytest.fixture
    def full(self, rig: ExecutorRig) -> ExecutorRig:
        for name in (
            "open.txt",
            ".env",
            "app/.ENV",
            'odd, "name".key',
            "app/open.txt",
            ".ssh/config",
            ".ssh/keys/one",
            "app/secrets/db/password",
            "app/secrets/readme",
        ):
            path = rig.folder / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"TOP {name}\n")
        (rig.folder / "link").symlink_to(".env")
        return rig

    def test_commands_cannot_read_them(self, full: ExecutorRig) -> None:
        result = full.run("shell.exec", {"argv": ["grep", "-rh", "TOP", "."]}, files=self.RULES)
        assert sorted(result.data["stdout"].splitlines()) == ["TOP app/open.txt", "TOP open.txt"]
        assert result.data["hidden_files"] == 7
        for path in (".env", "app/.ENV", 'odd, "name".key', "link", "/workspace/.env"):
            seen = full.run("shell.exec", {"argv": ["cat", path]}, files=self.RULES)
            assert (seen.status, seen.data["stdout"]) == ("SUCCEEDED", ""), path

    def test_a_program_with_write_access_cannot_open_them(self, full: ExecutorRig) -> None:
        code = """
import os, pathlib
def attempt(name, f):
    try: f(); print(name, "done")
    except OSError as e: print(name, "blocked")
attempt("move", lambda: os.rename(".env", "x"))
attempt("hard link", lambda: os.link(".env", "y"))
attempt("delete", lambda: os.unlink(".env"))
pathlib.Path(".env").write_text("this goes nowhere")
attempt("folder", lambda: pathlib.Path(".ssh/new").write_text("changed"))
print(pathlib.Path(".env").read_text() == "", os.listdir(".ssh"), os.listdir("app/secrets"))
"""
        result = python(full, code, files=self.RULES)
        lines = result.data["stdout"].splitlines()
        assert lines == [
            "move blocked",
            "hard link blocked",
            "delete blocked",
            "folder blocked",
            "True [] []",
        ], result
        assert (full.folder / ".env").read_text() == "TOP .env\n"
        assert (full.folder / ".ssh" / "keys" / "one").exists()

    def test_git_does_not_take_a_covered_file_for_a_change(self, full: ExecutorRig) -> None:
        full.run("git.run", {"operation": "init"})
        first = full.run("git.run", {"operation": "add", "paths": ["."]}, files=self.RULES)
        assert first.status == "SUCCEEDED", first
        status = full.run("git.run", {"operation": "status"}, files=self.RULES).data["stdout"]
        assert "A  open.txt" in status
        assert ".env" not in status
        assert ".ssh" not in status
        # Even a file that git knows already does not look changed or deleted.
        full.run("git.run", {"operation": "add", "paths": [".env", ".ssh"]})
        full.run("git.run", {"operation": "commit", "message": "all"})
        again = full.run("git.run", {"operation": "status"}, files=self.RULES).data["stdout"]
        assert ".env" not in again
        assert ".ssh" not in again
        assert full.run("git.run", {"operation": "diff"}, files=self.RULES).data["stdout"] == ""

    def test_an_mcp_server_cannot_read_them(self, full: ExecutorRig) -> None:
        listing = ["sh", "-c", "cat /workspace/.env /workspace/open.txt >&1; exit 3"]
        command = full.executor.sandbox.command(
            listing,
            name="aegis-test-hidden",
            timeout=20,
            labels={},
            workspace=full.folder,
            read_only=True,
            hidden=full.executor.workspace(full.agent_id).hidden(self.RULES),
        )
        done = subprocess.run(command, capture_output=True, text=True, check=False, timeout=60)
        assert done.stdout == "TOP open.txt\n", done

    def test_nothing_runs_when_not_everything_can_be_covered(self, rig: ExecutorRig) -> None:
        for number in range(201):
            (rig.folder / f"{number}.key").write_text("x")
        result = rig.run("shell.exec", {"argv": ["ls"]}, files=self.RULES)
        assert (result.error_code, result.started) == ("TOO_MANY_HIDDEN_FILES", False)
        for path in rig.folder.glob("*.key"):
            path.unlink()
        (rig.folder / "a\nb.key").write_text("x")
        result = rig.run("shell.exec", {"argv": ["ls"]}, files=self.RULES)
        assert (result.error_code, result.started) == ("FILE_NAME_UNSAFE", False)

    def test_many_hidden_files_in_one_folder_are_no_problem(self, rig: ExecutorRig) -> None:
        folder = rig.folder / "secrets"
        folder.mkdir()
        for number in range(3000):
            (folder / f"{number}.txt").write_text("x")
        began = time.monotonic()
        result = rig.run("shell.exec", {"argv": ["ls", "-A", "secrets"]}, files=self.RULES)
        assert (result.data["stdout"], result.data["hidden_files"]) == ("", 3000)
        assert time.monotonic() - began < 10

    def test_a_folder_with_an_open_file_stays_open(self, rig: ExecutorRig) -> None:
        rules = VisibleFiles(
            permitted=("**",), show=(FileRule(paths=("workspace:/docs/a/**",)),), hide=()
        )
        for name in ("docs/a/x.txt", "docs/b/y.txt", "docs/z.txt", "src/deep/er/q.py"):
            (rig.folder / name).parent.mkdir(parents=True, exist_ok=True)
            (rig.folder / name).write_text(name)
        found = rig.executor.workspace(rig.agent_id).hidden(rules)
        assert (found.files, found.folders, found.count) == (("docs/z.txt",), ("docs/b", "src"), 3)


class TestReadOnlyCommands:
    def test_a_command_cannot_write_without_asking(self, rig: ExecutorRig) -> None:
        (rig.folder / "a.txt").write_text("b\na\n")
        (rig.folder / "a.txt").chmod(0o666)
        for argv in (["sort", "-o", "a.txt", "a.txt"], ["touch", "new"], ["rm", "a.txt"]):
            result = rig.run("shell.exec", {"argv": argv})
            assert result.status == "FAILED", result
            assert "Read-only file system" in result.data["stderr"]
        assert (rig.folder / "a.txt").read_text() == "b\na\n"
        done = rig.run("shell.exec", {"argv": ["sort", "-o", "a.txt", "a.txt"], "writes": True})
        assert done.status == "SUCCEEDED"
        assert (rig.folder / "a.txt").read_text() == "a\nb\n"


class TestLimits:
    def test_time(self, rig: ExecutorRig) -> None:
        began = time.monotonic()
        result = rig.run("shell.exec", {"argv": ["sleep", "60"], "timeout_seconds": 2})
        assert (result.status, result.error_code, result.started) == (
            "TIMED_OUT",
            "TIMED_OUT",
            True,
        )
        assert time.monotonic() - began < 15

    def test_the_permit_can_only_shorten_the_time(self, rig: ExecutorRig) -> None:
        params = {"argv": ["sleep", "60"], "timeout_seconds": 300}
        assert rig.run("shell.exec", params, timeout_seconds=2).status == "TIMED_OUT"

    def test_processes(self, rig: ExecutorRig) -> None:
        result = python(
            rig,
            "import os, time\nn = 0\ntry:\n  while n < 500:\n    if os.fork() == 0: time.sleep(5); os._exit(0)\n"
            "    n += 1\nexcept OSError: print('limit', n)",
        )
        word, count = result.data["stdout"].split()
        assert (word, int(count) < 64) == ("limit", True)

    def test_memory(self, rig: ExecutorRig) -> None:
        result = python(rig, "x = bytearray(900 * 1024 * 1024)\nprint(len(x))")
        assert result.status == "FAILED"
        assert "943718400" not in result.data["stdout"]

    def test_output(self, rig: ExecutorRig) -> None:
        began = time.monotonic()
        result = python(rig, "while True: print('x' * 1000)", max_output_bytes=20_000)
        assert (result.error_code, result.truncated) == ("OUTPUT_TOO_LARGE", True)
        assert len(result.data["stdout"]) == 20_000
        assert time.monotonic() - began < 15

    def test_a_failed_command_is_not_a_success(self, rig: ExecutorRig) -> None:
        result = rig.run("shell.exec", {"argv": ["cat", "missing"]})
        assert (result.status, result.error_code, result.exit_code) == (
            "FAILED",
            "COMMAND_FAILED",
            1,
        )
        assert rig.run("shell.exec", {"argv": ["no-such-program"]}).exit_code == 127


class TestStop:
    def _start(self, rig: ExecutorRig, results: list[Any]) -> threading.Thread:
        params = {"argv": ["sleep", "60"], "timeout_seconds": 60}
        thread = threading.Thread(
            target=lambda: results.append(rig.run("shell.exec", params, timeout_seconds=60))
        )
        thread.start()
        end = time.monotonic() + 20
        while not rig.executor.sandbox.running():
            assert time.monotonic() < end, "the container did not start"
            time.sleep(0.05)
        return thread

    def test_the_stop_ends_a_running_command(self, rig: ExecutorRig) -> None:
        results: list[Any] = []
        thread = self._start(rig, results)
        began = time.monotonic()
        report = rig.client.control("halt", epoch=2, reason="test")
        assert report["containers_left"] == 0
        thread.join(15)
        assert time.monotonic() - began < 10
        assert (results[0].status, results[0].error_code) == ("KILLED", "STOPPED")
        assert rig.executor.sandbox.running() == []

    def test_one_agent_can_be_stopped_alone(self, rig: ExecutorRig) -> None:
        results: list[Any] = []
        thread = self._start(rig, results)
        assert rig.client.control("kill", agent_id="somebody-else")["cancelled"] == 0
        assert rig.client.control("kill", agent_id=rig.agent_id)["cancelled"] == 1
        thread.join(15)
        assert results[0].status == "KILLED"
        assert rig.run("file.list", {}).status == "SUCCEEDED", "the executor itself still works"

    def test_another_installation_is_not_touched(self, rig: ExecutorRig, tmp_path: Path) -> None:
        results: list[Any] = []
        thread = self._start(rig, results)
        other = make_rig(tmp_path / "other")
        other.client.control("halt", epoch=2, reason="other installation")
        assert len(rig.executor.sandbox.running()) == 1
        rig.client.control("kill", agent_id=rig.agent_id)
        thread.join(15)

    def test_status_tells_the_truth(self, rig: ExecutorRig) -> None:
        results: list[Any] = []
        thread = self._start(rig, results)
        status = rig.client.control("status")
        assert (status["sandbox_ok"], status["containers"], len(status["running"])) == (True, 1, 1)
        rig.client.control("kill", agent_id=rig.agent_id)
        thread.join(15)


class TestNoWeakPlanB:
    def test_without_docker_nothing_runs(self, tmp_path: Path) -> None:
        rig = make_rig(tmp_path, docker="/nonexistent/docker")
        result = rig.run("shell.exec", {"argv": ["touch", "x"]})
        assert (result.status, result.error_code) == ("REFUSED", "SANDBOX_UNAVAILABLE")
        assert not (rig.folder / "x").exists()

    def test_without_the_image_nothing_runs(self, tmp_path: Path) -> None:
        rig = make_rig(tmp_path, sandbox_image="aegis-no-such-image:local")
        assert rig.run("shell.exec", {"argv": ["id"]}).error_code == "SANDBOX_UNAVAILABLE"


class TestGit:
    def test_a_normal_day(self, rig: ExecutorRig) -> None:
        def git(operation: str, **more: Any) -> Any:
            return rig.run("git.run", {"operation": operation, **more})

        assert git("init").status == "SUCCEEDED"
        rig.run("file.write", {"path": "a.txt", "content": "one\n"})
        assert "?? a.txt" in git("status").data["stdout"]
        assert git("add", paths=["a.txt"]).status == "SUCCEEDED"
        assert git("commit", message="first $(id)").status == "SUCCEEDED"
        assert "first $(id)" in git("log").data["stdout"]
        rig.run("file.write", {"path": "a.txt", "content": "two\n", "mode": "overwrite"})
        assert "+two" in git("diff").data["stdout"]

    def test_hooks_and_filters_of_the_folder_do_not_run(self, rig: ExecutorRig) -> None:
        rig.run("git.run", {"operation": "init"})
        hook = rig.folder / ".git" / "hooks" / "pre-commit"
        hook.write_text("#!/bin/sh\ntouch /workspace/hook-ran\n")
        hook.chmod(0o755)
        rig.run("file.write", {"path": "a.txt", "content": "x"})
        rig.run("git.run", {"operation": "add", "paths": ["a.txt"]})
        assert rig.run("git.run", {"operation": "commit", "message": "m"}).status == "SUCCEEDED"
        assert not (rig.folder / "hook-ran").exists()


class TestDatabase:
    @pytest.fixture
    def ready(self, rig: ExecutorRig) -> ExecutorRig:
        for sql in (
            "CREATE TABLE t (id INTEGER, name TEXT)",
            "INSERT INTO t VALUES (1,'a'),(2,'b'),(3,'c')",
        ):
            result = rig.run("db.modify", {"database": "app.db", "sql": sql})
            assert result.status == "SUCCEEDED", result
        return rig

    def test_read(self, ready: ExecutorRig) -> None:
        sql = "SELECT id, name FROM t WHERE id > ? ORDER BY id"
        result = ready.run(
            "db.query", {"database": "app.db", "sql": sql, "parameters": [1], "max_rows": 1}
        )
        assert result.data == {"columns": ["id", "name"], "rows": [[2, "b"]], "more_rows": True}
        assert result.truncated

    @pytest.mark.parametrize(
        "sql",
        [
            "DELETE FROM t",
            "UPDATE t SET name = 'x'",
            "DROP TABLE t",
            "INSERT INTO t VALUES (9,'z')",
            "ATTACH DATABASE '/workspace/other.db' AS o",
            "PRAGMA journal_mode = DELETE",
            "SELECT load_extension('x')",
            "SELECT 1; DELETE FROM t",
            "WITH x AS (SELECT 1) INSERT INTO t SELECT 5, 'q'",
        ],
    )
    def test_a_read_can_never_write(self, ready: ExecutorRig, sql: str) -> None:
        result = ready.run("db.query", {"database": "app.db", "sql": sql})
        assert (result.status, result.error_code) == ("FAILED", "DATABASE_ERROR"), result
        count = ready.run("db.query", {"database": "app.db", "sql": "SELECT count(*) FROM t"})
        assert count.data["rows"] == [[3]]
        assert not (ready.folder / "other.db").exists()

    def test_a_write_cannot_open_other_files(self, ready: ExecutorRig) -> None:
        for sql in (
            "ATTACH DATABASE '/workspace/other.db' AS o",
            "VACUUM INTO '/workspace/copy.db'",
        ):
            ready.run("db.modify", {"database": "app.db", "sql": sql})
        assert sorted(p.name for p in ready.folder.iterdir()) == ["app.db"]

    def test_a_missing_database(self, rig: ExecutorRig) -> None:
        result = rig.run("db.query", {"database": "no.db", "sql": "SELECT 1"})
        assert (result.error_code, result.started) == ("NOT_FOUND", False)


class TestMcp:
    def test_list_and_call(self, rig: ExecutorRig) -> None:
        found = rig.client.control("mcp_tools", mcp=McpTarget(argv=DEMO_MCP), timeout=40)
        assert [t["name"] for t in found["tools"]] == ["count_words", "delete_everything"]
        target = McpTarget(argv=DEMO_MCP, tools_hash=found["tools_hash"])
        params = {"server": "demo", "tool": "count_words", "arguments": {"text": "one two three"}}
        result = rig.run("mcp.call", params, mcp=target)
        assert (result.status, result.data) == ("SUCCEEDED", {"text": "3", "is_error": False})
        assert rig.executor.sandbox.running() == []

    def test_changed_tools_are_refused(self, rig: ExecutorRig) -> None:
        found = rig.client.control("mcp_tools", mcp=McpTarget(argv=DEMO_MCP), timeout=40)
        changed = McpTarget(argv=[*DEMO_MCP, "--changed"], tools_hash=found["tools_hash"])
        params = {"server": "demo", "tool": "count_words", "arguments": {"text": "x"}}
        result = rig.run("mcp.call", params, mcp=changed)
        assert (result.error_code, result.started) == ("MCP_TOOLS_CHANGED", False)

    def test_a_server_that_is_not_registered(self, rig: ExecutorRig) -> None:
        params = {"server": "demo", "tool": "count_words", "arguments": {}}
        assert rig.run("mcp.call", params).error_code == "MCP_NOT_REGISTERED"

    @pytest.mark.parametrize(
        "code",
        [
            "print('no json')",
            "import sys\nwhile True: sys.stdout.write('x' * 100000)",
            "import time\ntime.sleep(60)",
            "raise SystemExit(1)",
        ],
    )
    def test_a_broken_or_evil_server(self, rig: ExecutorRig, code: str) -> None:
        began = time.monotonic()
        target = McpTarget(argv=["python3", "-c", code], tools_hash="0" * 64)
        params = {"server": "demo", "tool": "x", "arguments": {}}
        result = rig.run("mcp.call", params, mcp=target, timeout_seconds=4)
        assert result.status in {"FAILED", "TIMED_OUT"}, result
        assert not result.started
        assert time.monotonic() - began < 25
        assert rig.executor.sandbox.running() == []

    def test_the_server_starts_without_files_or_network(self, rig: ExecutorRig) -> None:
        with pytest.raises(ExecutorOrderError):
            rig.client.control(
                "mcp_tools", mcp=McpTarget(argv=["ls", "/workspace/p.py"]), timeout=40
            )


def test_old_containers_are_removed_at_the_start(tmp_path: Path) -> None:
    rig = make_rig(tmp_path)
    name = f"aegis-test-{rig.agent_id}"
    label = f"aegis.sandbox={rig.executor.sandbox.instance}"
    subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--rm",
            "--name",
            name,
            "--label",
            label,
            "--network",
            "none",
            "aegis-sandbox:local",
            "sleep",
            "60",
        ],
        check=True,
        capture_output=True,
    )
    with rig.http:
        assert rig.executor.sandbox.running() == []
