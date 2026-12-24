"""Runs commands in locked-down Docker containers.

Each command gets its own container: no network, no rights, a read-only system, limits for memory,
CPU, processes and time, and only one folder from the host. There is no weaker plan B: when Docker
does not work, nothing runs.

A container shares the kernel of the host. A kernel bug can break the wall. For hostile code from
strangers, use a virtual machine. See docs/SECURITY_LIMITATIONS.md.
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from aegis.settings import ExecutorSettings

from .errors import AdapterError
from .workspace import Hidden, sandbox_user

LABEL = "aegis.sandbox"
START_SECONDS = 20
"""Extra time for Docker to create and remove the container."""


@dataclass(frozen=True)
class Output:
    exit_code: int
    stdout: bytes
    stderr: bytes
    truncated: bool
    timed_out: bool
    killed: bool
    duration_ms: int


class _Collector(threading.Thread):
    """Reads one output stream up to a limit."""

    def __init__(self, stream: Any, limit: int, on_limit: Callable[[], None]) -> None:
        super().__init__(daemon=True)
        self._stream, self._limit, self._on_limit = stream, limit, on_limit
        self.data = bytearray()
        self.full = False
        self.start()

    def run(self) -> None:
        while chunk := self._stream.read1(65_536):
            room = self._limit - len(self.data)
            self.data += chunk[:room]
            if len(chunk) > room and not self.full:
                self.full = True
                self._on_limit()


class Sandbox:
    def __init__(self, settings: ExecutorSettings, instance: str) -> None:
        self._settings = settings
        self.instance = instance
        """Two AEGIS installations on one computer must not stop each other's containers."""
        # The Docker program must not see the secrets of this process.
        keep = ("PATH", "HOME", "DOCKER_HOST", "DOCKER_CONFIG", "DOCKER_CONTEXT", "XDG_RUNTIME_DIR")
        self._env = {k: v for k in keep if (v := os.environ.get(k))}

    # --- Docker program

    def _docker(self, *arguments: str, timeout: float = 15) -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # noqa: S603 - fixed program, no shell
            [self._settings.docker, *arguments],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=self._env,
            check=False,
            stdin=subprocess.DEVNULL,
        )

    def problem(self) -> str | None:
        """Return None when the sandbox can run, or the reason why not."""
        try:
            result = self._docker("info", "--format", "{{json .SecurityOptions}}")
            if result.returncode != 0:
                return "Docker does not answer."
            if "seccomp" not in result.stdout:
                return "Docker runs without seccomp."
            image = self._docker(
                "image", "inspect", "--format", "{{.Id}}", self._settings.sandbox_image
            )
            if image.returncode != 0:
                return f"The sandbox image {self._settings.sandbox_image} is missing."
        except (OSError, subprocess.TimeoutExpired):
            return "Docker does not answer."
        return None

    @property
    def environment(self) -> dict[str, str]:
        return dict(self._env)

    def command(
        self,
        argv: list[str],
        *,
        name: str,
        timeout: int,
        labels: dict[str, str],
        workspace: Path | None,
        read_only: bool = False,
        hidden: Hidden | None = None,
        stdin: bool = False,
        image: str | None = None,
    ) -> list[str]:
        """The full Docker command. All locks are here, in one place."""
        s = self._settings
        uid, gid = sandbox_user()
        if uid == 0:  # sandbox_user never returns root; this line makes that a hard rule
            raise AdapterError("SANDBOX_UNSAFE", "The sandbox must not run as root.", started=False)
        command = [
            s.docker,
            "run",
            "--rm",
            "--name",
            name,
            "--pull",
            "never",
            "--network",
            "none",
            "--read-only",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--user",
            f"{uid}:{gid}",
            "--memory",
            f"{s.memory_mb}m",
            "--memory-swap",
            f"{s.memory_mb}m",
            "--cpus",
            str(s.cpus),
            "--pids-limit",
            str(s.pids),
            "--ulimit",
            "nofile=256:256",
            "--ulimit",
            "core=0",
            "--ulimit",
            f"fsize={s.max_workspace_mb * 1_048_576}",
            "--tmpfs",
            "/tmp:rw,noexec,nosuid,nodev,size=64m,mode=1777",  # noqa: S108
            "--ipc",
            "none",
            "--log-driver",
            "none",
            "--init",
            "--hostname",
            "sandbox",
            "--workdir",
            "/workspace" if workspace else "/tmp",  # noqa: S108
            "--entrypoint",
            "",
            "--env",
            "HOME=/tmp",
            "--env",
            "LANG=C.UTF-8",
            "--label",
            f"{LABEL}={self.instance}",
        ]
        for key, value in labels.items():
            command += ["--label", f"{LABEL}.{key}={value}"]
        if workspace is not None:
            command += ["--mount", self._mount(workspace, read_only)]
            for path in hidden.files if hidden else ():
                command += ["--mount", _cover("type=bind,src=/dev/null", path)]
            for path in hidden.folders if hidden else ():
                command += ["--mount", _cover("type=tmpfs,tmpfs-size=4096,tmpfs-mode=0555", path)]
        if stdin:
            command.append("--interactive")
        # The inner clock works even when the executor itself stops.
        return [*command, image or s.sandbox_image, "timeout", "-s", "KILL", str(timeout), *argv]

    def _mount(self, workspace: Path, read_only: bool) -> str:
        end = ",readonly" if read_only else ""
        if self._settings.workspaces_volume:
            # The executor itself runs in a container, so Docker needs the name of the volume.
            return (
                f"type=volume,src={self._settings.workspaces_volume},dst=/workspace,"
                f"volume-subpath={workspace.name},volume-nocopy{end}"
            )
        if "," in str(workspace):
            raise AdapterError("SANDBOX_PATH", "The workspace path has a comma.", started=False)
        return f"type=bind,src={workspace},dst=/workspace,bind-propagation=rprivate{end}"

    # --- Running

    def container_name(self, action_id: str) -> str:
        return f"aegis-{action_id}"

    def run(
        self,
        argv: list[str],
        *,
        action_id: str,
        workspace: Path | None,
        timeout: int,
        output_limit: int,
        labels: dict[str, str],
        stdin: bytes | None = None,
        read_only: bool = False,
        hidden: Hidden | None = None,
    ) -> Output:
        command = self.command(
            argv,
            name=self.container_name(action_id),
            timeout=timeout,
            labels=labels,
            workspace=workspace,
            read_only=read_only,
            hidden=hidden,
            stdin=stdin is not None,
        )
        started = time.monotonic()
        try:
            process = subprocess.Popen(  # noqa: S603 - fixed program, arguments as a list, no shell
                command,
                stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=self._env,
            )
        except OSError as exc:
            raise AdapterError(
                "SANDBOX_UNAVAILABLE", "Docker did not start.", started=False
            ) from exc

        def stop() -> None:
            # In a thread of its own. Docker waits until its output is read, so the reader must
            # go on reading while Docker stops the container.
            threading.Thread(target=self.kill, args=(action_id,), daemon=True).start()

        out = _Collector(process.stdout, output_limit, stop)
        err = _Collector(process.stderr, min(output_limit, 65_536), stop)
        if stdin is not None and process.stdin is not None:
            try:
                process.stdin.write(stdin)
                process.stdin.close()
            except BrokenPipeError:
                pass
        timed_out = False
        try:
            process.wait(timeout + START_SECONDS)
        except subprocess.TimeoutExpired:
            timed_out = True
            stop()
            try:
                process.wait(10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        out.join(5)
        err.join(5)
        elapsed = time.monotonic() - started
        code = process.returncode
        if code == 125 and err.data:
            # 125 is an error of Docker itself: the command did not start.
            detail = err.data.decode("utf-8", "replace").strip().splitlines()[0][:200]
            raise AdapterError("SANDBOX_UNAVAILABLE", f"Docker refused: {detail}", started=False)
        killed = code == 137
        return Output(
            exit_code=code,
            stdout=bytes(out.data),
            stderr=bytes(err.data),
            truncated=out.full or err.full,
            timed_out=timed_out or (killed and elapsed >= timeout and not (out.full or err.full)),
            killed=killed,
            duration_ms=round(elapsed * 1000),
        )

    # --- Stopping

    def kill(self, action_id: str) -> bool:
        try:
            result = self._docker("kill", "--signal", "KILL", self.container_name(action_id))
        except (OSError, subprocess.TimeoutExpired):
            return False
        return result.returncode == 0

    def running(self) -> list[dict[str, str]]:
        """All AEGIS sandboxes that run now, from Docker itself and not from memory."""
        fields = '{"id":{{json .ID}},"name":{{json .Names}},"since":{{json .RunningFor}},"labels":{{json .Labels}}}'
        result = self._docker(
            "ps", "--filter", f"label={LABEL}={self.instance}", "--format", fields
        )
        return [json.loads(line) for line in result.stdout.splitlines() if line.strip()]

    def kill_all(self) -> tuple[int, int]:
        """Stop every AEGIS sandbox. Return (stopped, still running)."""
        try:
            ids = self._docker(
                "ps", "-aq", "--filter", f"label={LABEL}={self.instance}"
            ).stdout.split()
            if ids:
                self._docker("rm", "--force", *ids, timeout=60)
            left = self._docker(
                "ps", "-q", "--filter", f"label={LABEL}={self.instance}"
            ).stdout.split()
        except (OSError, subprocess.TimeoutExpired):
            return 0, -1
        return len(ids) - len(left), len(left)


def _cover(kind: str, path: str) -> str:
    """Lay something empty over a file or folder. The source is fixed; only the place is not."""
    place = f"dst=/workspace/{path}".replace('"', '""')
    return f'{kind},"{place}",readonly'
