"""Safe file access inside one agent workspace.

Every step of a path is opened by itself, relative to the folder before it, and links are never
followed. So a link inside the workspace cannot lead to a file outside, even when another process
changes the folder at the same moment.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import secrets
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from aegis.core.permits import Precondition
from aegis.core.resources import canonical_path
from aegis.core.visibility import View, VisibleFiles

from .errors import AdapterError

SANDBOX_UID = 10001
MAX_HASH_BYTES = 50_000_000
MAX_ENTRIES = 1000
MAX_FILES = 50_000
MAX_COVERS = 200
_AGENT = re.compile(r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
_FOLDER = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_FILE = os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK


def sandbox_user() -> tuple[int, int]:
    """The account that owns workspace files and runs the sandbox. It is never root."""
    if os.geteuid() == 0:
        return SANDBOX_UID, SANDBOX_UID
    return os.geteuid(), os.getegid()


@dataclass(frozen=True)
class Hidden:
    """What the sandbox must cover before a command starts."""

    files: tuple[str, ...] = ()
    folders: tuple[str, ...] = ()
    count: int = 0
    """All hidden files, also the ones inside a covered folder."""


class Workspace:
    def __init__(self, root: Path, agent_id: str, max_bytes: int) -> None:
        if not _AGENT.match(agent_id):
            raise AdapterError("AGENT_ID_INVALID", "The agent id is not valid.", started=False)
        self.path = root.resolve() / agent_id
        self.max_bytes = max_bytes
        root.mkdir(parents=True, exist_ok=True)
        if not self.path.is_symlink() and not self.path.exists():
            self.path.mkdir(mode=0o700)
            if os.geteuid() == 0:
                os.chown(self.path, *sandbox_user())

    # --- Opening

    @staticmethod
    def _parts(relative: str) -> list[str]:
        # The control plane did this already. The executor does not trust it and checks again.
        result = canonical_path(relative)
        if not result.inside:
            raise AdapterError("PATH_OUTSIDE_WORKSPACE", "The path is outside.", started=False)
        return [p for p in result.value.split("/") if p]

    @contextmanager
    def _folder(self, parts: list[str], *, create: bool = False) -> Iterator[int]:
        fd = os.open(self.path, _FOLDER)
        try:
            for part in parts:
                if create:
                    with contextlib.suppress(FileExistsError):
                        os.mkdir(part, 0o755, dir_fd=fd)
                        self._give_to_sandbox(part, fd)
                try:
                    child = os.open(part, _FOLDER, dir_fd=fd)
                except FileNotFoundError as exc:
                    raise AdapterError(
                        "NOT_FOUND", "The folder does not exist.", started=False
                    ) from exc
                except OSError as exc:
                    raise AdapterError(
                        "NOT_A_FOLDER",
                        "A part of the path is a link or not a folder.",
                        started=False,
                    ) from exc
                os.close(fd)
                fd = child
            yield fd
        finally:
            os.close(fd)

    @staticmethod
    def _give_to_sandbox(name: str, fd: int) -> None:
        if os.geteuid() == 0:
            os.chown(name, *sandbox_user(), dir_fd=fd, follow_symlinks=False)

    def _split(self, relative: str) -> tuple[list[str], str]:
        parts = self._parts(relative)
        if not parts:
            raise AdapterError("NOT_A_FILE", "The path is a folder.", started=False)
        return parts[:-1], parts[-1]

    @staticmethod
    def _open_file(name: str, flags: int, fd: int) -> int:
        try:
            file = os.open(name, flags | _FILE, dir_fd=fd)
        except FileNotFoundError as exc:
            raise AdapterError("NOT_FOUND", "The file does not exist.", started=False) from exc
        except OSError as exc:
            raise AdapterError(
                "NOT_A_FILE",
                "The path is a link or a folder, or it cannot be opened.",
                started=False,
            ) from exc
        if not stat.S_ISREG(os.fstat(file).st_mode):
            os.close(file)
            raise AdapterError("NOT_A_FILE", "The path is not a normal file.", started=False)
        return file

    # --- Looking

    def inspect(self, relative: str) -> Precondition:
        folder, name = self._split(relative)
        try:
            with self._folder(folder) as fd:
                try:
                    info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    return Precondition(exists=False)
                if stat.S_ISDIR(info.st_mode):
                    return Precondition(exists=True, kind="folder")
                if not stat.S_ISREG(info.st_mode):
                    return Precondition(exists=True, kind="other")
                file = self._open_file(name, os.O_RDONLY, fd)
                with os.fdopen(file, "rb") as handle:
                    size = os.fstat(handle.fileno()).st_size
                    digest = None
                    if size <= MAX_HASH_BYTES:
                        digest = hashlib.file_digest(handle, "sha256").hexdigest()
                    return Precondition(exists=True, kind="file", size=size, sha256=digest)
        except AdapterError as exc:
            if exc.code == "NOT_FOUND":
                return Precondition(exists=False)
            raise

    def _require(self, relative: str, expected: Precondition | None) -> Precondition:
        now = self.inspect(relative)
        if expected is not None and now != expected:
            raise AdapterError(
                "PRECONDITION_CHANGED",
                "The file changed after AEGIS made its decision. Send the request again.",
                started=False,
            )
        return now

    def read(self, relative: str, limit: int) -> tuple[bytes, int]:
        """Return (first bytes, full size)."""
        folder, name = self._split(relative)
        with (
            self._folder(folder) as fd,
            os.fdopen(self._open_file(name, os.O_RDONLY, fd), "rb") as handle,
        ):
            return handle.read(limit), os.fstat(handle.fileno()).st_size

    def entries(self, relative: str) -> tuple[list[dict[str, object]], bool]:
        out: list[dict[str, object]] = []
        with self._folder(self._parts(relative)) as fd, os.scandir(fd) as scan:
            for entry in scan:
                if len(out) >= MAX_ENTRIES:
                    return sorted(out, key=lambda e: str(e["name"])), True
                info = entry.stat(follow_symlinks=False)
                kind = (
                    "folder"
                    if stat.S_ISDIR(info.st_mode)
                    else "file"
                    if stat.S_ISREG(info.st_mode)
                    else "link"
                    if stat.S_ISLNK(info.st_mode)
                    else "other"
                )
                name = entry.name.encode("utf-8", "surrogateescape").decode("utf-8", "replace")
                out.append(
                    {"name": name, "kind": kind, "size": info.st_size if kind == "file" else 0}
                )
        return sorted(out, key=lambda e: str(e["name"])), False

    def size(self) -> int:
        """Bytes in use. It stops counting when the limit is passed."""
        total = seen = 0
        for folder, _, files in os.walk(self.path, followlinks=False):
            for name in files:
                seen += 1
                with contextlib.suppress(OSError):
                    total += os.lstat(os.path.join(folder, name)).st_size
                if total > self.max_bytes or seen > MAX_FILES:
                    return max(total, self.max_bytes + 1)
        return total

    def check_space(self, extra: int = 0) -> None:
        if self.size() + extra > self.max_bytes:
            raise AdapterError("WORKSPACE_FULL", "The workspace is full.", started=False)

    def hidden(self, files: VisibleFiles) -> Hidden:
        """Find every file that the agent may not read freely.

        A folder is covered as a whole when no file in it is visible.
        """
        view = View(files)
        states = {str(self.path): view.start}
        hidden: list[str] = []
        closed: set[str] = set()
        """Folders that the rules hide by name."""
        open_folders = {""}
        seen = 0
        for folder, folders, names in os.walk(self.path, onerror=_unreadable, followlinks=False):
            state = states.pop(folder)
            prefix = os.path.relpath(folder, self.path) + "/"
            prefix = "" if prefix == "./" else prefix
            for name in folders:
                child = view.feed(state, name)
                if not view.shows(child):
                    closed.add(prefix + name)
                states[os.path.join(folder, name)] = view.feed(child, "/")
            for name in names:
                seen += 1
                if seen > MAX_FILES:
                    raise AdapterError(
                        "WORKSPACE_FULL", "The workspace has too many files.", started=False
                    )
                if view.shows(view.feed(state, name)):
                    open_folders.update(_parents(prefix))
                    continue
                with contextlib.suppress(FileNotFoundError):
                    # A link is no way around: its target is covered too, or it is visible.
                    if stat.S_ISREG(os.lstat(os.path.join(folder, name)).st_mode):
                        hidden.append(prefix + name)
        single: list[str] = []
        whole: set[str] = set()
        for path in hidden:
            top = next((p for p in _parents(path) if p in closed and p not in open_folders), None)
            if top is None:
                single.append(path)
            else:
                whole.add(top)
        for path in (*single, *whole):
            if not path.isprintable():
                raise AdapterError(
                    "FILE_NAME_UNSAFE",
                    "A hidden file has a name with special characters. Rename it first.",
                    started=False,
                )
        if len(single) + len(whole) > MAX_COVERS:
            raise AdapterError(
                "TOO_MANY_HIDDEN_FILES",
                f"The policy hides {len(hidden)} files in too many places, so AEGIS cannot cover "
                "them all. Put them in one folder, or allow the agent to read them.",
                started=False,
            )
        return Hidden(tuple(sorted(single)), tuple(sorted(whole)), len(hidden))

    # --- Changing

    def write(
        self, relative: str, content: bytes, mode: str, expected: Precondition | None = None
    ) -> dict[str, object]:
        folder, name = self._split(relative)
        self.check_space(len(content))
        before = self._require(relative, expected)
        if before.exists and before.kind != "file":
            raise AdapterError("NOT_A_FILE", "The path is not a normal file.", started=False)
        if mode == "create" and before.exists:
            raise AdapterError("ALREADY_EXISTS", "The file exists already.", started=False)
        with self._folder(folder, create=True) as fd:
            if mode == "append" and before.exists:
                file = self._open_file(name, os.O_WRONLY | os.O_APPEND, fd)
                with os.fdopen(file, "ab") as handle:
                    handle.write(content)
            else:
                # Write a new file first and then swap it in. Readers see the old or the new
                # content, never a half file, and a link at the old place is not followed.
                temporary = f".aegis-{secrets.token_hex(8)}"
                file = os.open(
                    temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _FILE, 0o644, dir_fd=fd
                )
                try:
                    with os.fdopen(file, "wb") as handle:
                        handle.write(content)
                        handle.flush()
                        os.fsync(handle.fileno())
                    self._give_to_sandbox(temporary, fd)
                    if mode == "create":
                        os.link(
                            temporary, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False
                        )
                        os.unlink(temporary, dir_fd=fd)
                    else:
                        os.replace(temporary, name, src_dir_fd=fd, dst_dir_fd=fd)
                except FileExistsError as exc:
                    os.unlink(temporary, dir_fd=fd)
                    raise AdapterError(
                        "ALREADY_EXISTS", "The file exists already.", started=False
                    ) from exc
                except OSError:
                    with contextlib.suppress(OSError):
                        os.unlink(temporary, dir_fd=fd)
                    raise
        return {
            "bytes_written": len(content),
            "replaced": before.exists and mode == "overwrite",
            "sha256": self.inspect(relative).sha256,
        }

    def delete(self, relative: str, expected: Precondition | None = None) -> dict[str, object]:
        folder, name = self._split(relative)
        before = self._require(relative, expected)
        if not before.exists:
            raise AdapterError("NOT_FOUND", "The file does not exist.", started=False)
        if before.kind != "file":
            raise AdapterError("NOT_A_FILE", "The path is not a normal file.", started=False)
        with self._folder(folder) as fd:
            os.unlink(name, dir_fd=fd)
        return {"deleted": True, "bytes": before.size, "sha256": before.sha256}


def _unreadable(exc: OSError) -> None:
    if not isinstance(exc, FileNotFoundError):  # a folder that is gone hides nothing
        raise AdapterError(
            "WORKSPACE_UNREADABLE",
            "AEGIS cannot look into every folder, so it cannot cover hidden files.",
            started=False,
        ) from exc


def _parents(path: str) -> list[str]:
    """All folders above a path, from the top: ``a/b/c.txt`` gives ``a`` and ``a/b``."""
    parts = path.split("/")[:-1]
    return ["/".join(parts[: i + 1]) for i in range(len(parts))]
