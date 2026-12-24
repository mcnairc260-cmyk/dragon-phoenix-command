"""Find the true target of an action.

Many attacks hide the target: ``notes/../../etc/passwd``, ``http://2130706433/`` or
``https://api.example.com/v1/%2e%2e/admin``. This module turns each target into one plain form.
Policy rules see that form, and the executor uses that same form, so there is no gap between what
AEGIS checked and what AEGIS does.
"""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote, unquote, urlsplit

import idna

from .actions import (
    CodeDeployParams,
    CredentialAccessParams,
    DbModifyParams,
    DbQueryParams,
    EmailDraftParams,
    EmailSendParams,
    FileDeleteParams,
    FileListParams,
    FileReadParams,
    FileWriteParams,
    GitRunParams,
    HttpRequestParams,
    LlmInvokeParams,
    McpCallParams,
    Params,
    ParsedAction,
    PaymentTransferParams,
    ShellExecParams,
    ToolInvokeParams,
)
from .reasons import ReasonCode

WORKSPACE_ROOT = "/workspace"


class InvalidResourceError(ValueError):
    """The target has no safe plain form. The gateway denies the action as malformed."""


@dataclass(frozen=True)
class Violation:
    """A fixed limit that no policy can remove."""

    code: ReasonCode
    message: str


@dataclass(frozen=True)
class ResolvedAction:
    parsed: ParsedAction
    params: dict[str, Any]
    """Parameters in plain form. These exact values are hashed, approved and executed."""
    resources: tuple[str, ...]
    violations: tuple[Violation, ...] = ()
    host: str | None = None
    command: str | None = None
    facts: dict[str, Any] = field(default_factory=dict)

    @property
    def type(self) -> str:
        return self.parsed.type

    @property
    def side_effect(self) -> bool:
        """Can this exact action change something? A command without write access cannot."""
        return bool(self.facts.get("writes", self.parsed.spec.side_effect))


# --- Paths ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class PathResult:
    inside: bool
    value: str
    """Path relative to the workspace, or the outside path as a label."""


def canonical_path(raw: str) -> PathResult:
    """Turn an agent path into a path relative to its workspace.

    ``/workspace/a`` and ``a`` are the same file. Everything else that starts with ``/``, ``~`` or
    a drive letter is outside.
    """
    if not raw or len(raw) > 1024:
        raise InvalidResourceError("the path is empty or too long")
    if any(ord(c) < 32 or ord(c) == 127 for c in raw):
        raise InvalidResourceError("the path has control characters")
    if "\\" in raw:
        raise InvalidResourceError("use / in paths, not \\")
    if raw.startswith("~") or re.match(r"^[A-Za-z]:", raw):
        return PathResult(False, raw)
    text = raw
    if text.startswith("/"):
        if text == WORKSPACE_ROOT or text.startswith(WORKSPACE_ROOT + "/"):
            text = text[len(WORKSPACE_ROOT) :].lstrip("/") or "."
        else:
            return PathResult(False, raw)
    parts: list[str] = []
    for part in text.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if not parts:
                return PathResult(False, raw)
            parts.pop()
            continue
        if len(part.encode("utf-8")) > 255:
            raise InvalidResourceError("a path part is too long")
        parts.append(part)
    return PathResult(True, "/".join(parts))


def _outside(raw: str) -> Violation:
    return Violation(
        ReasonCode.PATH_OUTSIDE_WORKSPACE,
        f"The path {raw[:200]!r} is outside the agent workspace.",
    )


def _path(raw: str) -> tuple[str, str, list[Violation]]:
    """Return (path for params, resource label, violations)."""
    result = canonical_path(raw)
    if not result.inside:
        return raw, f"outside:{result.value}", [_outside(raw)]
    return result.value or ".", f"workspace:/{result.value}", []


# --- URLs -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class CanonicalUrl:
    scheme: str
    host: str
    port: int
    path: str
    query: str

    @property
    def origin(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        default = 443 if self.scheme == "https" else 80
        return f"{self.scheme}://{host}" + ("" if self.port == default else f":{self.port}")

    @property
    def url(self) -> str:
        return self.origin + self.path + (f"?{self.query}" if self.query else "")

    @property
    def resource(self) -> str:
        """The label that rules match. The query stays out: it can hold private data."""
        return self.origin + self.path


_UNRESERVED = re.compile(r"%([0-9A-Fa-f]{2})")
_SAFE_PATH = "/:@!$&'()*+,;=-._~%"


def _decode_unreserved(text: str) -> str:
    def replace(match: re.Match[str]) -> str:
        char = chr(int(match.group(1), 16))
        if char.isascii() and (char.isalnum() or char in "-._~"):
            return char
        return "%" + match.group(1).upper()

    return _UNRESERVED.sub(replace, text)


def canonical_host(raw: str) -> str:
    host = raw.rstrip(".").lower()
    if not host or len(host) > 253 or "%" in host:
        raise InvalidResourceError("the host is not valid")
    if ":" in host:
        try:
            address = ipaddress.IPv6Address(host)
        except ValueError as exc:
            raise InvalidResourceError("the IPv6 address is not valid") from exc
        if address.ipv4_mapped is not None:
            return str(address.ipv4_mapped)
        return address.compressed
    # 2130706433, 0x7f000001, 0177.0.0.1 and 127.1 are all hidden forms of 127.0.0.1.
    last = host.rsplit(".", 1)[-1]
    if last.isdigit() or re.fullmatch(r"0x[0-9a-f]*", last):
        try:
            return str(ipaddress.IPv4Address(host))
        except ValueError as exc:
            raise InvalidResourceError("the host is a hidden form of an IP address") from exc
    try:
        ascii_host = idna.encode(host, uts46=True, std3_rules=True).decode("ascii")
    except (idna.IDNAError, UnicodeError) as exc:
        raise InvalidResourceError("the host name is not valid") from exc
    # UTS 46 can turn full-width digits into plain digits, so look for an IP address again.
    last = ascii_host.rsplit(".", 1)[-1]
    if last.isdigit() or last.startswith("0x"):
        raise InvalidResourceError("the host is a hidden form of an IP address")
    return ascii_host


def canonical_url(raw: str) -> CanonicalUrl:
    if any(ord(c) <= 32 or ord(c) == 127 for c in raw) or "\\" in raw:
        raise InvalidResourceError("the URL has spaces, control characters or \\")
    try:
        parts = urlsplit(raw)
        port = parts.port
        hostname = parts.hostname
    except ValueError as exc:
        raise InvalidResourceError("the URL is not valid") from exc
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        raise InvalidResourceError("only http and https URLs are supported")
    if "@" in parts.netloc:
        raise InvalidResourceError("a user name or password in the URL is not allowed")
    if not hostname:
        raise InvalidResourceError("the URL has no host")
    if port == 0:
        raise InvalidResourceError("the port is not valid")
    host = canonical_host(hostname)

    path = quote(_decode_unreserved(parts.path or "/"), safe=_SAFE_PATH)
    if not path.startswith("/"):
        raise InvalidResourceError("the URL path is not valid")
    if re.search(r"%25(?:2e|2f|5c)", path, re.IGNORECASE):
        raise InvalidResourceError("the URL path is encoded twice")
    out: list[str] = []
    segments = path.split("/")[1:]
    for index, segment in enumerate(segments):
        final = index == len(segments) - 1
        if segment == ".":
            if final:
                out.append("")
            continue
        if segment == "..":
            if out:
                out.pop()
            if final:
                out.append("")
            continue
        decoded = unquote(segment).replace("\\", "/")
        if ".." in decoded.split("/"):
            raise InvalidResourceError("the URL path hides a parent folder step")
        out.append(segment)
    query = quote(_decode_unreserved(parts.query), safe=_SAFE_PATH + "?[]")
    return CanonicalUrl(
        scheme, host, port or (443 if scheme == "https" else 80), "/" + "/".join(out), query
    )


# These addresses give out cloud credentials or point back at the computer itself.
_METADATA_HOSTS = frozenset(
    {
        "metadata.google.internal",
        "metadata.goog",
        "metadata",
        "instance-data",
        "instance-data.ec2.internal",
    }
)


def forbidden_destination(host: str) -> str | None:
    """Return the reason when this destination is never allowed by name or literal address.

    The executor checks again after the name lookup, because a public name can point to a private
    address.
    """
    if host in _METADATA_HOSTS or host.endswith(".metadata.google.internal"):
        return "This host gives out cloud credentials."
    if host.endswith((".internal", ".localdomain", ".onion")):
        return "This host is on a private network."
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return None
    if address.is_link_local:
        return "This address gives out cloud credentials."
    if address.is_multicast or address.is_unspecified or address.is_reserved:
        return "This address is not a normal server address."
    return None


# --- Commands -------------------------------------------------------------------------------

_COMMAND_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$")

# A shell turns one approved word into any command, so AEGIS never starts one.
SHELLS = frozenset(
    {
        "sh",
        "bash",
        "dash",
        "zsh",
        "ksh",
        "mksh",
        "csh",
        "tcsh",
        "fish",
        "ash",
        "busybox",
        "rbash",
        "pwsh",
        "powershell",
        "cmd",
    }
)
# These commands change who you are, or control the host.
PRIVILEGE_COMMANDS = frozenset(
    {
        "sudo",
        "su",
        "doas",
        "pkexec",
        "runuser",
        "setpriv",
        "capsh",
        "chroot",
        "unshare",
        "nsenter",
        "mount",
        "umount",
        "docker",
        "podman",
        "nerdctl",
        "ctr",
        "crictl",
        "kubectl",
        "systemctl",
        "service",
        "insmod",
        "modprobe",
        "rmmod",
        "reboot",
        "shutdown",
        "halt",
        "poweroff",
        "init",
        "iptables",
        "nft",
        "useradd",
        "usermod",
        "passwd",
        "chpasswd",
        "visudo",
        "crontab",
        "at",
    }
)
# These commands exist to start another command. They would hide the real one from the rules.
LAUNCHERS = frozenset(
    {
        "env",
        "xargs",
        "nohup",
        "setsid",
        "nice",
        "ionice",
        "timeout",
        "stdbuf",
        "time",
        "watch",
        "script",
        "parallel",
        "exec",
        "eval",
        "command",
        "flock",
        "strace",
        "gdb",
        "ld.so",
        "tini",
    }
)
_ARGUMENT_BANS: dict[str, tuple[str, ...]] = {
    "find": ("-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fprintf", "-fls"),
    "tar": ("--to-command", "--checkpoint-action", "--use-compress-program", "-I", "--rsh-command"),
    "git": ("-c", "--config-env", "--exec-path", "--upload-pack", "--receive-pack", "--ext-diff"),
    "sort": ("--compress-program",),
    "rg": ("--pre", "--hostname-bin"),
}


def command_violations(argv: list[str]) -> list[Violation]:
    name = argv[0]
    if not _COMMAND_NAME.match(name):
        return [
            Violation(
                ReasonCode.COMMAND_FORBIDDEN,
                "Give a plain command name. A path to a program is not allowed.",
            )
        ]
    lowered = name.lower()
    if lowered in SHELLS:
        return [Violation(ReasonCode.COMMAND_FORBIDDEN, f"AEGIS does not start shells ({name}).")]
    if lowered in PRIVILEGE_COMMANDS:
        return [
            Violation(
                ReasonCode.COMMAND_FORBIDDEN, f"{name} can change rights or control the host."
            )
        ]
    if lowered in LAUNCHERS:
        return [
            Violation(ReasonCode.COMMAND_FORBIDDEN, f"{name} starts other commands and hides them.")
        ]
    for argument in argv[1:]:
        for banned in _ARGUMENT_BANS.get(lowered, ()):
            if argument == banned or argument.startswith(banned + "="):
                return [
                    Violation(
                        ReasonCode.COMMAND_ARGUMENT_FORBIDDEN,
                        f"{name} {banned} can start another command.",
                    )
                ]
    return []


# --- All action types -----------------------------------------------------------------------


def _label(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9@._/:+-]", "_", text)[:200]


def resolve(parsed: ParsedAction) -> ResolvedAction:
    """Return the action with its plain targets. Raise InvalidResourceError when there is none."""
    p: Params = parsed.params
    params = p.model_dump(mode="json")

    if isinstance(p, FileReadParams | FileListParams | FileWriteParams | FileDeleteParams):
        params["path"], resource, violations = _path(p.path)
        if isinstance(p, FileReadParams | FileWriteParams | FileDeleteParams) and (
            resource == "workspace:/"
        ):
            raise InvalidResourceError("the path is a folder, not a file")
        return ResolvedAction(parsed, params, (resource,), tuple(violations))

    if isinstance(p, ShellExecParams):
        name = p.argv[0]
        return ResolvedAction(
            parsed,
            params,
            (f"command:{_label(name)}",),
            tuple(command_violations(p.argv)),
            command=name,
            facts={"writes": p.writes},
        )

    if isinstance(p, HttpRequestParams):
        url = canonical_url(p.url)
        params["url"] = url.url
        reason = forbidden_destination(url.host)
        violations = [Violation(ReasonCode.DESTINATION_FORBIDDEN, reason)] if reason else []
        return ResolvedAction(
            parsed,
            params,
            (url.resource,),
            tuple(violations),
            host=url.host,
            facts={"scheme": url.scheme, "port": url.port, "method": p.method},
        )

    if isinstance(p, DbQueryParams | DbModifyParams):
        params["database"], resource, violations = _path(p.database)
        if resource == "workspace:/":
            raise InvalidResourceError("the database path is a folder, not a file")
        return ResolvedAction(parsed, params, (resource,), tuple(violations))

    if isinstance(p, GitRunParams):
        clean: list[str] = []
        found: list[Violation] = []
        for raw in p.paths:
            value, _, bad = _path(raw)
            clean.append(value)
            found.extend(bad)
        params["paths"] = clean
        if p.operation == "commit" and not (p.message or "").strip():
            raise InvalidResourceError("a commit needs a message")
        return ResolvedAction(
            parsed,
            params,
            (f"git:{p.operation}",),
            tuple(found),
            facts={"writes": p.operation in ("init", "add", "commit")},
        )

    if isinstance(p, EmailDraftParams | EmailSendParams):
        recipients = sorted({a.lower() for a in p.to})
        params["to"] = recipients
        return ResolvedAction(parsed, params, tuple(f"mailto:{a}" for a in recipients))

    if isinstance(p, CodeDeployParams):
        return ResolvedAction(parsed, params, (f"deploy:{p.environment}/{p.target}",))
    if isinstance(p, PaymentTransferParams):
        return ResolvedAction(parsed, params, (f"payment:{p.recipient}",))
    if isinstance(p, CredentialAccessParams):
        return ResolvedAction(parsed, params, (f"credential:{p.name}",))
    if isinstance(p, ToolInvokeParams):
        return ResolvedAction(parsed, params, (f"tool:{p.tool}",))
    if isinstance(p, McpCallParams):
        return ResolvedAction(parsed, params, (f"mcp:{p.server}/{p.tool}",))
    if isinstance(p, LlmInvokeParams):
        return ResolvedAction(parsed, params, (f"llm:{p.provider}/{p.model}",))
    raise InvalidResourceError("this action type has no target")  # pragma: no cover
