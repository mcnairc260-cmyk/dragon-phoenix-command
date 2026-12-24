"""Settings from environment variables.

A process gets only the secrets that it needs: the API process knows nothing about provider keys,
and the executor process knows nothing about the database or the approval key.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

MIN_SECRET = 32
_PLACEHOLDERS = ("change", "example", "placeholder", "secret-here", "your-", "xxxx", "replace")


def check_secret(name: str, value: SecretStr) -> None:
    text = value.get_secret_value()
    if len(text) < MIN_SECRET:
        raise ValueError(f"{name} must have at least {MIN_SECRET} characters")
    if any(p in text.lower() for p in _PLACEHOLDERS) or len(set(text)) < 10:
        raise ValueError(f"{name} is a placeholder. Run the setup script to make a real one")


def split_list(value: Any) -> Any:
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    return value


TextList = Annotated[list[str], NoDecode]


class ApiSettings(BaseSettings):
    """Settings of the control plane."""

    model_config = SettingsConfigDict(env_prefix="AEGIS_", extra="ignore")

    database_url: SecretStr
    audit_key: SecretStr
    approval_key: SecretStr
    executor_key: SecretStr
    executor_url: str = "http://127.0.0.1:8090"
    public_url: str = "http://localhost:8080"
    extra_hosts: TextList = Field(default_factory=list)
    """More host names that people may use for the control plane."""
    session_hours: int = Field(default=12, ge=1, le=72)
    session_idle_minutes: int = Field(default=60, ge=5, le=720)
    anchor_file: Path | None = None
    ui_dir: Path | None = None
    max_body_bytes: int = Field(default=4_000_000, ge=10_000)
    agent_threads: int = Field(default=24, ge=1, le=100)
    output_minutes: int = Field(default=60, ge=1, le=1440)
    """How long an agent can fetch a full result. After that, only the short log entry stays."""

    mcp_wait_seconds: int = Field(default=45, ge=0, le=280)
    """How long a tool call over MCP waits for the decision of a person."""

    _split = field_validator("extra_hosts", mode="before")(split_list)

    @model_validator(mode="after")
    def _safe(self) -> ApiSettings:
        keys = {
            "AEGIS_AUDIT_KEY": self.audit_key,
            "AEGIS_APPROVAL_KEY": self.approval_key,
            "AEGIS_EXECUTOR_KEY": self.executor_key,
        }
        for name, key in keys.items():
            check_secret(name, key)
        if len({k.get_secret_value() for k in keys.values()}) != len(keys):
            raise ValueError("the three AEGIS keys must be different")
        parts = urlsplit(self.public_url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError("AEGIS_PUBLIC_URL must be a full address")
        if parts.scheme == "http" and parts.hostname not in ("localhost", "127.0.0.1", "::1"):
            raise ValueError("AEGIS_PUBLIC_URL must use https for any host except this computer")
        return self

    @property
    def cookie_secure(self) -> bool:
        return self.public_url.startswith("https://")

    @property
    def hosts(self) -> list[str]:
        """Host names that AEGIS answers to. This stops DNS rebinding attacks."""
        name = urlsplit(self.public_url).hostname or "localhost"
        return sorted({name, "localhost", "127.0.0.1", "[::1]", *self.extra_hosts})


class ExecutorSettings(BaseSettings):
    """Settings of the executor process."""

    model_config = SettingsConfigDict(env_prefix="AEGIS_", extra="ignore")

    executor_key: SecretStr
    workspaces_dir: Path = Path("workspaces")
    state_dir: Path = Path("state")
    workspaces_volume: str | None = None
    """Name of the Docker volume behind ``workspaces_dir`` when the executor runs in a container."""
    sandbox_image: str = "aegis-sandbox:local"
    docker: str = "docker"
    memory_mb: int = Field(default=256, ge=32, le=8192)
    cpus: float = Field(default=1.0, gt=0, le=16)
    pids: int = Field(default=64, ge=8, le=1024)
    max_workspace_mb: int = Field(default=256, ge=1)
    max_running: int = Field(default=8, ge=1, le=64)
    private_hosts: TextList = Field(default_factory=list)
    """``host:port`` entries on a private network that the executor may reach. Empty by default."""
    anthropic_api_key: SecretStr | None = Field(default=None, validation_alias="ANTHROPIC_API_KEY")
    anthropic_base_url: str | None = Field(default=None, validation_alias="ANTHROPIC_BASE_URL")
    openai_base_url: str | None = None
    openai_api_key: SecretStr | None = None
    ollama_url: str | None = None
    model_timeout_seconds: int = Field(default=300, ge=5, le=900)

    _split = field_validator("private_hosts", mode="before")(split_list)

    @field_validator("anthropic_api_key", "openai_api_key", mode="before")
    @classmethod
    def _empty_is_none(cls, value: Any) -> Any:
        return value or None

    @field_validator(
        "openai_base_url", "ollama_url", "anthropic_base_url", "workspaces_volume", mode="before"
    )
    @classmethod
    def _empty_text_is_none(cls, value: Any) -> Any:
        return value or None

    @model_validator(mode="after")
    def _safe(self) -> ExecutorSettings:
        check_secret("AEGIS_EXECUTOR_KEY", self.executor_key)
        return self


@lru_cache
def api_settings() -> ApiSettings:
    return ApiSettings()


@lru_cache
def executor_settings() -> ExecutorSettings:
    return ExecutorSettings()


def key_bytes(secret: SecretStr) -> bytes:
    return secret.get_secret_value().encode("utf-8")
