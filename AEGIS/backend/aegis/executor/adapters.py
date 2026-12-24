"""One adapter for each action type. An adapter does one thing, with checked parameters."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from aegis.core.actions import ActionType
from aegis.core.permits import McpTarget, Permit
from aegis.core.resources import ResolvedAction
from aegis.settings import ExecutorSettings

from . import mcp_client, web_request
from .errors import AdapterError
from .operation import Operation
from .providers import Provider
from .sandbox import Output, Sandbox
from .workspace import Hidden, Workspace


@dataclass
class Outcome:
    data: dict[str, Any]
    exit_code: int | None = None
    truncated: bool = False
    usage: dict[str, int] | None = None
    error_code: str | None = None
    error: str | None = None


@dataclass(frozen=True)
class Job:
    operation: Operation
    permit: Permit
    action: ResolvedAction
    workspace: Workspace
    settings: ExecutorSettings
    sandbox: Sandbox
    providers: dict[str, Provider]
    timeout: int
    params: dict[str, Any] = field(default_factory=dict)


def _path(job: Job, name: str = "path") -> str:
    """The plain path that the policy saw, for example ``notes/a.txt``."""
    return str(job.params[name])


def _text(data: bytes) -> str:
    return data.decode("utf-8", "replace")


# --- Files


def file_read(job: Job) -> Outcome:
    limit = min(job.params["max_bytes"], job.permit.max_output_bytes)
    data, size = job.workspace.read(_path(job), limit)
    if b"\x00" in data:
        # AEGIS cannot look for secrets in binary data, so it does not hand it out.
        return Outcome({"binary": True, "size": size})
    return Outcome({"content": _text(data), "size": size}, truncated=size > len(data))


def file_list(job: Job) -> Outcome:
    entries, more = job.workspace.entries(_path(job))
    return Outcome({"entries": entries}, truncated=more)


def file_write(job: Job) -> Outcome:
    content = str(job.params["content"]).encode("utf-8")
    return Outcome(
        job.workspace.write(_path(job), content, job.params["mode"], job.permit.precondition)
    )


def file_delete(job: Job) -> Outcome:
    return Outcome(job.workspace.delete(_path(job), job.permit.precondition))


def email_draft(job: Job) -> Outcome:
    """Keep the draft as a file. AEGIS has no adapter that sends mail."""
    text = (
        f"To: {', '.join(job.params['to'])}\nSubject: {job.params['subject']}\n"
        f"X-AEGIS-State: draft, not sent\n\n{job.params['body']}"
    )
    path = f"drafts/{job.permit.action_id}.txt"
    return Outcome({"draft": path, **job.workspace.write(path, text.encode("utf-8"), "create")})


# --- Commands in the sandbox


def _hidden(job: Job) -> Hidden:
    return job.workspace.hidden(job.permit.files) if job.permit.files else Hidden()


def _run(
    job: Job,
    argv: list[str],
    *,
    stdin: bytes | None = None,
    read_only: bool = False,
    hidden: Hidden | None = None,
) -> Output:
    job.workspace.check_space()
    if job.operation.cancelled.is_set():
        raise AdapterError("STOPPED", "The action was stopped before it started.", started=False)
    job.operation.on_cancel(lambda: job.sandbox.kill(job.permit.action_id))
    output = job.sandbox.run(
        argv,
        action_id=job.permit.action_id,
        workspace=job.workspace.path,
        timeout=job.timeout,
        output_limit=job.permit.max_output_bytes,
        labels={"action": job.permit.action_id, "agent": job.permit.agent_id},
        stdin=stdin,
        read_only=read_only,
        hidden=hidden,
    )
    if output.timed_out:
        raise AdapterError("TIMED_OUT", f"The command ran longer than {job.timeout} seconds.")
    return output


def _command_outcome(output: Output, hidden: Hidden) -> Outcome:
    outcome = Outcome(
        {
            "exit_code": output.exit_code,
            "stdout": _text(output.stdout),
            "stderr": _text(output.stderr),
            # The agent must know that an empty file can be a covered file.
            **({"hidden_files": hidden.count} if hidden.count else {}),
        },
        exit_code=output.exit_code,
        truncated=output.truncated,
    )
    if output.truncated:
        outcome.error_code, outcome.error = (
            "OUTPUT_TOO_LARGE",
            "The command wrote too much and was stopped.",
        )
    elif output.exit_code != 0:
        outcome.error_code = "COMMAND_FAILED"
        outcome.error = f"The command ended with code {output.exit_code}."
    return outcome


def shell_exec(job: Job) -> Outcome:
    hidden = _hidden(job)
    output = _run(job, list(job.params["argv"]), read_only=not job.params["writes"], hidden=hidden)
    return _command_outcome(output, hidden)


_GIT = [
    "git",
    "-c",
    "safe.directory=*",
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "core.fsmonitor=false",
    "-c",
    "core.pager=cat",
    "-c",
    "protocol.allow=never",
    "-c",
    "user.name=AEGIS agent",
    "-c",
    "user.email=agent@aegis.invalid",
    "-c",
    "commit.gpgsign=false",
    "-c",
    "diff.external=",
    "--no-optional-locks",
]


def git_run(job: Job) -> Outcome:
    operation, paths = job.params["operation"], list(job.params["paths"])
    options = {
        "init": ["init", "--initial-branch=main"],
        "status": ["status", "--porcelain=v1", "--branch"],
        "log": [
            "log",
            "--no-ext-diff",
            "--no-textconv",
            "--max-count=50",
            "--date=iso-strict",
            "--pretty=format:%h %ad %an %s",
        ],
        "diff": ["diff", "--no-ext-diff", "--no-textconv"],
        "add": ["add"],
        "commit": [
            "commit",
            "--no-verify",
            "-m",
            job.params.get("message") or "Change by an AEGIS agent",
        ],
    }[operation]
    hidden = _hidden(job)
    covered = [*hidden.files, *hidden.folders] if operation in {"status", "diff", "add"} else []
    if operation != "init" and (paths or covered):
        # Everything after -- is a path. ``literal`` turns off the special git path words.
        # A covered file looks empty. Git must not take that for a change.
        options = [
            *options,
            "--",
            *(f":(literal){p}" for p in paths or ["."]),
            *(f":(exclude,literal){p}" for p in covered),
        ]
    read_only = operation in {"status", "log", "diff"}
    output = _run(job, [*_GIT, *options], read_only=read_only, hidden=hidden)
    return _command_outcome(output, hidden)


def _database(job: Job, mode: str) -> Outcome:
    path = _path(job, "database")
    state = job.workspace.inspect(path)
    if state.exists and state.kind != "file":
        raise AdapterError("NOT_A_FILE", "The database is not a normal file.", started=False)
    if mode == "query" and not state.exists:
        raise AdapterError("NOT_FOUND", "The database does not exist.", started=False)
    order = {
        "mode": mode,
        "database": path,
        "sql": job.params["sql"],
        "parameters": job.params["parameters"],
        "max_rows": job.params.get("max_rows", 100),
    }
    output = _run(
        job,
        ["python3", "-I", "/opt/aegis/aegis_db.py"],
        stdin=json.dumps(order).encode("utf-8"),
        read_only=mode == "query",
    )
    if output.truncated:
        raise AdapterError("OUTPUT_TOO_LARGE", "The result is too large. Ask for fewer rows.")
    try:
        answer = json.loads(output.stdout)
        ok = answer.pop("ok")
    except (ValueError, KeyError, AttributeError) as exc:
        raise AdapterError(
            "DATABASE_FAILED", "The database program stopped with an error."
        ) from exc
    if not ok:
        raise AdapterError("DATABASE_ERROR", f"The database said: {answer.get('error', '')}"[:300])
    return Outcome(answer, truncated=bool(answer.get("more_rows")))


def db_query(job: Job) -> Outcome:
    return _database(job, "query")


def db_modify(job: Job) -> Outcome:
    return _database(job, "modify")


# --- Network, models, MCP


def http_request(job: Job) -> Outcome:
    data = web_request.send(
        job.operation,
        method=job.params["method"],
        url=job.params["url"],
        headers=job.params["headers"],
        body=job.params.get("body"),
        timeout=job.timeout,
        limit=job.permit.max_output_bytes,
        private_hosts=frozenset(job.settings.private_hosts),
    )
    return Outcome(data, truncated=bool(data.pop("truncated")))


def llm_invoke(job: Job) -> Outcome:
    provider = job.providers.get(job.params["provider"])
    if provider is None:
        raise AdapterError(
            "PROVIDER_NOT_CONFIGURED",
            "This model provider has no API key or address in the executor settings.",
            started=False,
        )
    answers: list[Any] = []
    done = threading.Event()

    def call() -> None:
        try:
            answers.append(provider.invoke(job.operation, job.params, job.timeout))
        except BaseException as exc:
            answers.append(exc)
        done.set()

    # A thread of its own: after a stop, AEGIS does not wait for the provider to answer.
    thread = threading.Thread(target=call, daemon=True)
    job.operation.on_cancel(done.set)
    thread.start()
    done.wait(job.timeout + 10)
    if not answers:
        if job.operation.cancelled.is_set():
            raise AdapterError(
                "STOPPED", "The model call was stopped. The provider can still charge for it."
            )
        raise AdapterError("TIMED_OUT", "The model provider took too long.")
    if isinstance(answers[0], BaseException):
        raise answers[0]
    answer = answers[0]
    return Outcome(answer.as_dict(), usage=answer.usage or None)


def mcp_command(
    sandbox: Sandbox,
    target: McpTarget,
    name: str,
    workspace: Workspace | None,
    timeout: int,
    labels: dict[str, str],
    hidden: Hidden | None = None,
) -> list[str]:
    return sandbox.command(
        target.argv,
        name=name,
        timeout=timeout,
        labels=labels,
        stdin=True,
        image=target.image,
        workspace=workspace.path if workspace and target.workspace_access != "none" else None,
        read_only=target.workspace_access != "write",
        hidden=hidden,
    )


def mcp_call(job: Job) -> Outcome:
    target = job.permit.mcp
    if target is None or not target.tools_hash:
        raise AdapterError(
            "MCP_NOT_REGISTERED", "This MCP server is not registered.", started=False
        )
    name = job.sandbox.container_name(job.permit.action_id)
    hidden = _hidden(job) if target.workspace_access != "none" else None
    job.operation.on_cancel(lambda: job.sandbox.kill(job.permit.action_id))
    try:
        data = mcp_client.call_tool(
            mcp_command(
                job.sandbox,
                target,
                name,
                job.workspace,
                job.timeout,
                {"action": job.permit.action_id, "agent": job.permit.agent_id},
                hidden,
            ),
            job.sandbox.environment,
            limit=job.permit.max_output_bytes * 2 + 1_000_000,
            timeout=job.timeout + 5,
            expected_hash=target.tools_hash,
            tool=job.params["tool"],
            arguments=job.params["arguments"],
        )
    finally:
        job.sandbox.kill(job.permit.action_id)
    outcome = Outcome(data)
    if data["is_error"]:
        outcome.error_code, outcome.error = "TOOL_ERROR", "The MCP tool reported an error."
    return outcome


ADAPTERS: dict[str, Callable[[Job], Outcome]] = {
    ActionType.FILE_READ: file_read,
    ActionType.FILE_LIST: file_list,
    ActionType.FILE_WRITE: file_write,
    ActionType.FILE_DELETE: file_delete,
    ActionType.SHELL_EXEC: shell_exec,
    ActionType.HTTP_REQUEST: http_request,
    ActionType.DB_QUERY: db_query,
    ActionType.DB_MODIFY: db_modify,
    ActionType.GIT_RUN: git_run,
    ActionType.EMAIL_DRAFT: email_draft,
    ActionType.MCP_CALL: mcp_call,
    ActionType.LLM_INVOKE: llm_invoke,
}

__all__ = ["ADAPTERS", "Job", "Outcome", "mcp_command"]
