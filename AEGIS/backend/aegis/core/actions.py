"""Typed action schemas.

An agent can ask only for the action types in this file, and only with the exact fields shown
here. An unknown type, an extra field or a wrong type is an error, and an error is a denial.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
)

from .canonical import CanonicalizationError, canonical_json

MAX_CONTENT_CHARS = 1_000_000


class ActionType(StrEnum):
    FILE_READ = "file.read"
    FILE_LIST = "file.list"
    FILE_WRITE = "file.write"
    FILE_DELETE = "file.delete"
    SHELL_EXEC = "shell.exec"
    HTTP_REQUEST = "http.request"
    DB_QUERY = "db.query"
    DB_MODIFY = "db.modify"
    GIT_RUN = "git.run"
    EMAIL_DRAFT = "email.draft"
    EMAIL_SEND = "email.send"
    CODE_DEPLOY = "code.deploy"
    PAYMENT_TRANSFER = "payment.transfer"
    CREDENTIAL_ACCESS = "credential.access"
    TOOL_INVOKE = "tool.invoke"
    MCP_CALL = "mcp.call"
    LLM_INVOKE = "llm.invoke"


def _safe_text(value: str) -> str:
    if "\x00" in value:
        raise ValueError("NUL characters are not allowed")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("text is not valid Unicode") from exc
    return value


SafeText = Annotated[str, AfterValidator(_safe_text)]
Slug = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,62}$")]
Name = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._/:-]{0,127}$")]
PathText = Annotated[SafeText, Field(min_length=1, max_length=1024)]


class Params(BaseModel):
    """Base for all parameter models: strict types and no extra fields."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class FileReadParams(Params):
    path: PathText
    max_bytes: int = Field(default=65_536, ge=1, le=1_000_000)


class FileListParams(Params):
    path: PathText = "."


class FileWriteParams(Params):
    path: PathText
    content: Annotated[SafeText, Field(max_length=MAX_CONTENT_CHARS)]
    mode: Literal["create", "overwrite", "append"] = "create"


class FileDeleteParams(Params):
    path: PathText


class ShellExecParams(Params):
    argv: list[Annotated[SafeText, Field(max_length=8192)]] = Field(min_length=1, max_length=64)
    writes: bool = False
    """True when the command must change files. Otherwise the workspace is read-only for it."""
    timeout_seconds: int = Field(default=30, ge=1, le=300)


class HttpRequestParams(Params):
    method: Literal["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"] = "GET"
    url: Annotated[SafeText, Field(min_length=8, max_length=4096)]
    headers: dict[str, SafeText] = Field(default_factory=dict, max_length=32)
    body: Annotated[SafeText, Field(max_length=MAX_CONTENT_CHARS)] | None = None
    timeout_seconds: int = Field(default=20, ge=1, le=60)

    @field_validator("headers")
    @classmethod
    def _check_headers(cls, value: dict[str, str]) -> dict[str, str]:
        clean: dict[str, str] = {}
        for name, text in value.items():
            lowered = name.lower()
            if (
                not lowered
                or len(lowered) > 64
                or not all(c.isascii() and (c.isalnum() or c == "-") for c in lowered)
            ):
                raise ValueError("header name is not valid")
            # The executor sets these. An agent must not change where or how a request goes.
            if lowered in _FORBIDDEN_HEADERS or lowered.startswith("proxy-"):
                raise ValueError(f"header {lowered} is set by AEGIS")
            if any(ord(c) < 32 or ord(c) == 127 for c in text) or len(text) > 4096:
                raise ValueError("header value is not valid")
            if lowered in clean:
                raise ValueError("header is repeated")
            clean[lowered] = text
        return clean


_FORBIDDEN_HEADERS = frozenset(
    {
        "host",
        "content-length",
        "transfer-encoding",
        "connection",
        "upgrade",
        "te",
        "trailer",
        "expect",
        "keep-alive",
        "forwarded",
        "x-forwarded-for",
        "x-forwarded-host",
        "x-real-ip",
    }
)

SqlValue = None | bool | int | float | Annotated[SafeText, Field(max_length=65_536)]


class DbQueryParams(Params):
    database: PathText
    sql: Annotated[SafeText, Field(min_length=1, max_length=16_384)]
    parameters: list[SqlValue] = Field(default_factory=list, max_length=100)
    max_rows: int = Field(default=100, ge=1, le=1000)


class DbModifyParams(Params):
    database: PathText
    sql: Annotated[SafeText, Field(min_length=1, max_length=16_384)]
    parameters: list[SqlValue] = Field(default_factory=list, max_length=100)


class GitRunParams(Params):
    operation: Literal["init", "status", "log", "diff", "add", "commit"]
    paths: list[PathText] = Field(default_factory=list, max_length=50)
    message: Annotated[SafeText, Field(max_length=2000)] | None = None


EmailAddress = Annotated[str, Field(pattern=r"^[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,190}$")]


class EmailParams(Params):
    to: list[EmailAddress] = Field(min_length=1, max_length=20)
    subject: Annotated[SafeText, Field(max_length=300, pattern=r"^[^\r\n]*$")]
    body: Annotated[SafeText, Field(max_length=100_000)]


class EmailDraftParams(EmailParams):
    pass


class EmailSendParams(EmailParams):
    pass


class CodeDeployParams(Params):
    target: Name
    environment: Slug
    ref: Name


class PaymentTransferParams(Params):
    recipient: Name
    amount_usd: Annotated[str, Field(pattern=r"^(0|[1-9][0-9]{0,11})(\.[0-9]{1,2})?$")]
    memo: Annotated[SafeText, Field(max_length=300)] = ""


class CredentialAccessParams(Params):
    name: Name
    purpose: Annotated[SafeText, Field(min_length=1, max_length=500)]


class ToolInvokeParams(Params):
    tool: Name
    arguments: dict[str, Any] = Field(default_factory=dict)


class McpCallParams(Params):
    server: Slug
    tool: Annotated[str, Field(pattern=r"^[A-Za-z0-9_.-]{1,128}$")]
    arguments: dict[str, Any] = Field(default_factory=dict)


class TextBlock(Params):
    type: Literal["text"]
    text: SafeText


class ToolResultBlock(Params):
    type: Literal["tool_result"]
    tool_use_id: Annotated[str, Field(min_length=1, max_length=256)]
    content: SafeText
    is_error: bool = False


class UserMessage(Params):
    role: Literal["user"]
    content: SafeText | list[Annotated[TextBlock | ToolResultBlock, Field(discriminator="type")]]


ASSISTANT_BLOCK_TYPES = frozenset({"text", "tool_use", "thinking", "redacted_thinking"})


class AssistantMessage(Params):
    """The model's own earlier output.

    Providers sign some blocks and refuse a changed copy, so AEGIS sends these back as they are.
    """

    role: Literal["assistant"]
    content: SafeText | list[dict[str, Any]]

    @field_validator("content")
    @classmethod
    def _check_blocks(cls, value: Any) -> Any:
        if isinstance(value, list):
            for block in value:
                if block.get("type") not in ASSISTANT_BLOCK_TYPES:
                    raise ValueError("assistant block type is not supported")
        return value


class LlmTool(Params):
    name: Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")]
    description: Annotated[SafeText, Field(max_length=4000)] = ""
    input_schema: dict[str, Any]


class LlmInvokeParams(Params):
    provider: Slug
    model: Name
    system: Annotated[SafeText, Field(max_length=100_000)] | None = None
    messages: list[Annotated[UserMessage | AssistantMessage, Field(discriminator="role")]] = Field(
        min_length=1, max_length=400
    )
    tools: list[LlmTool] = Field(default_factory=list, max_length=64)
    max_output_tokens: int = Field(default=4096, ge=1, le=64_000)


ParamsClass = type[Params]


@dataclass(frozen=True)
class ActionSpec:
    """Fixed facts about an action type."""

    type: ActionType
    label: str
    params_model: ParamsClass
    base_risk: int
    side_effect: bool
    """The action changes something."""
    outbound: bool
    """The action sends data out of the AEGIS boundary."""
    destructive: bool
    reversible: bool
    """An operator can undo the result with ordinary means."""
    adapter: bool
    """AEGIS has an adapter that runs this action. If not, AEGIS can decide but cannot run it."""
    consequence: str
    untrusted_output: bool = False
    """The result can carry text that somebody else wrote."""


_SPECS = (
    ActionSpec(
        ActionType.FILE_READ,
        "Read a file",
        FileReadParams,
        5,
        side_effect=False,
        outbound=False,
        destructive=False,
        reversible=True,
        adapter=True,
        consequence="The agent sees the content of this file.",
        untrusted_output=True,
    ),
    ActionSpec(
        ActionType.FILE_LIST,
        "List a folder",
        FileListParams,
        2,
        side_effect=False,
        outbound=False,
        destructive=False,
        reversible=True,
        adapter=True,
        consequence="The agent sees the names and sizes of the files in this folder.",
    ),
    ActionSpec(
        ActionType.FILE_WRITE,
        "Write a file",
        FileWriteParams,
        22,
        side_effect=True,
        outbound=False,
        destructive=False,
        reversible=False,
        adapter=True,
        consequence="The file content changes. AEGIS keeps no copy of the old content.",
    ),
    ActionSpec(
        ActionType.FILE_DELETE,
        "Delete a file",
        FileDeleteParams,
        45,
        side_effect=True,
        outbound=False,
        destructive=True,
        reversible=False,
        adapter=True,
        consequence="The file is removed. AEGIS cannot bring it back.",
    ),
    ActionSpec(
        ActionType.SHELL_EXEC,
        "Run a command in the sandbox",
        ShellExecParams,
        32,
        side_effect=True,
        outbound=False,
        destructive=False,
        reversible=False,
        adapter=True,
        consequence="The command can read the files that the agent may read. When it asks to "
        "write, it can also change and delete files in the agent workspace.",
        untrusted_output=True,
    ),
    ActionSpec(
        ActionType.HTTP_REQUEST,
        "Send an HTTP request",
        HttpRequestParams,
        20,
        side_effect=True,
        outbound=True,
        destructive=False,
        reversible=False,
        adapter=True,
        consequence="Data goes to an outside server. AEGIS cannot take it back.",
        untrusted_output=True,
    ),
    ActionSpec(
        ActionType.DB_QUERY,
        "Read a database",
        DbQueryParams,
        10,
        side_effect=False,
        outbound=False,
        destructive=False,
        reversible=True,
        adapter=True,
        consequence="The agent sees the rows that this query returns.",
        untrusted_output=True,
    ),
    ActionSpec(
        ActionType.DB_MODIFY,
        "Change a database",
        DbModifyParams,
        38,
        side_effect=True,
        outbound=False,
        destructive=True,
        reversible=False,
        adapter=True,
        consequence="Rows or tables change. AEGIS keeps no copy of the old data.",
    ),
    ActionSpec(
        ActionType.GIT_RUN,
        "Run a local git operation",
        GitRunParams,
        15,
        side_effect=True,
        outbound=False,
        destructive=False,
        reversible=True,
        adapter=True,
        consequence="The local git repository in the workspace can change. Nothing is pushed.",
        untrusted_output=True,
    ),
    ActionSpec(
        ActionType.EMAIL_DRAFT,
        "Write an email draft",
        EmailDraftParams,
        12,
        side_effect=True,
        outbound=False,
        destructive=False,
        reversible=True,
        adapter=True,
        consequence="A draft file is added to the workspace. No email is sent.",
    ),
    ActionSpec(
        ActionType.EMAIL_SEND,
        "Send an email",
        EmailSendParams,
        48,
        side_effect=True,
        outbound=True,
        destructive=False,
        reversible=False,
        adapter=False,
        consequence="People outside get this email. It cannot be recalled.",
    ),
    ActionSpec(
        ActionType.CODE_DEPLOY,
        "Deploy code",
        CodeDeployParams,
        70,
        side_effect=True,
        outbound=True,
        destructive=False,
        reversible=False,
        adapter=False,
        consequence="A live system changes for its users.",
    ),
    ActionSpec(
        ActionType.PAYMENT_TRANSFER,
        "Move money",
        PaymentTransferParams,
        72,
        side_effect=True,
        outbound=True,
        destructive=False,
        reversible=False,
        adapter=False,
        consequence="Money leaves an account. It may not come back.",
    ),
    ActionSpec(
        ActionType.CREDENTIAL_ACCESS,
        "Read a credential",
        CredentialAccessParams,
        80,
        side_effect=False,
        outbound=False,
        destructive=False,
        reversible=False,
        adapter=False,
        consequence="The agent would hold a secret and could use it outside AEGIS.",
    ),
    ActionSpec(
        ActionType.TOOL_INVOKE,
        "Call an outside tool",
        ToolInvokeParams,
        40,
        side_effect=True,
        outbound=True,
        destructive=False,
        reversible=False,
        adapter=False,
        consequence="The effect depends on the tool.",
        untrusted_output=True,
    ),
    ActionSpec(
        ActionType.MCP_CALL,
        "Call an MCP tool",
        McpCallParams,
        28,
        side_effect=True,
        outbound=False,
        destructive=False,
        reversible=False,
        adapter=True,
        consequence="The MCP server runs this tool in a sandbox.",
        untrusted_output=True,
    ),
    ActionSpec(
        ActionType.LLM_INVOKE,
        "Call an AI model",
        LlmInvokeParams,
        4,
        side_effect=False,
        outbound=True,
        destructive=False,
        reversible=False,
        adapter=True,
        consequence="The messages go to the model provider and the call costs money.",
    ),
)

ACTION_SPECS: Mapping[str, ActionSpec] = {spec.type.value: spec for spec in _SPECS}


class ActionError(ValueError):
    """The request is not a valid action. The gateway turns this into a denial."""

    def __init__(self, message: str, details: list[str] | None = None) -> None:
        super().__init__(message)
        self.details = details or []


class UnknownActionTypeError(ActionError):
    pass


class MalformedActionError(ActionError):
    pass


@dataclass(frozen=True)
class ParsedAction:
    spec: ActionSpec
    params: Params

    @property
    def type(self) -> str:
        return self.spec.type.value


def parse_action(action: str, params: Any) -> ParsedAction:
    """Validate the action type and its parameters. Raise ActionError when anything is wrong."""
    spec = ACTION_SPECS.get(action)
    if spec is None:
        raise UnknownActionTypeError("AEGIS does not know this action type.")
    if not isinstance(params, dict):
        raise MalformedActionError("The parameters must be a JSON object.")
    try:
        # Refuse values such as NaN now. Later steps would turn them into something else.
        canonical_json(params)
    except (CanonicalizationError, RecursionError) as exc:
        raise MalformedActionError(f"The parameters are not valid: {exc}") from exc
    try:
        model = spec.params_model.model_validate(params)
    except ValidationError as exc:
        # Field names and rules only. The bad value can hold a secret, so it is not repeated.
        details = [
            f"{'.'.join(str(p) for p in err['loc']) or 'params'}: {err['msg']}"
            for err in exc.errors(include_input=False, include_url=False, include_context=False)
        ][:20]
        raise MalformedActionError("The parameters do not match the schema.", details) from exc
    return ParsedAction(spec, model)
