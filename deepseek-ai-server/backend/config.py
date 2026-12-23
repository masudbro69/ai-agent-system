"""Configuration.

Two layers, deliberately separate:

* ``Settings``       - deployment facts and secrets. Read from the environment once, never
                       editable over HTTP, never returned by the API.
* ``RuntimeConfig``  - model behaviour. Editable by an admin through ``POST /api/config`` and
                       persisted in SQLite. The environment only supplies the first-run defaults.
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import ClassVar

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parent.parent
MIN_SECRET_LENGTH = 24


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=ROOT / ".env", extra="ignore")

    # Secrets. ADMIN_API_KEY has no default on purpose: the server refuses to start without one.
    admin_api_key: SecretStr
    gateway_secret: SecretStr | None = None

    # Local only by default. Put a tunnel or reverse proxy in front to publish it.
    host: str = "127.0.0.1"
    port: int = 8000

    models_dir: Path = ROOT / "models"
    data_dir: Path = ROOT / "data"
    frontend_dir: Path = ROOT / "frontend"

    # Browser origins allowed to call the API cross-origin. Empty means same-origin only.
    cors_origins: str = ""
    # CSP frame-ancestors. Hosts that embed the app in an iframe (e.g. HF Spaces) need a change.
    frame_ancestors: str = "'self'"

    auto_download: bool = False
    memory_check: bool = True
    max_body_bytes: int = Field(default=2_000_000, ge=1_000)
    log_level: str = "INFO"

    # First-run defaults for RuntimeConfig.
    default_model: str = "deepseek-r1-qwen-1.5b-abliterated"
    default_n_ctx: int = 4096
    default_n_threads: int = 0
    default_max_tokens: int = 1024
    default_system_prompt: str = ""

    @field_validator("admin_api_key")
    @classmethod
    def _strong_admin_key(cls, value: SecretStr) -> SecretStr:
        if len(value.get_secret_value()) < MIN_SECRET_LENGTH:
            raise ValueError(
                f"ADMIN_API_KEY must be at least {MIN_SECRET_LENGTH} characters. Generate one with: "
                "python -c \"import secrets; print('sk-admin-' + secrets.token_urlsafe(32))\""
            )
        return value

    @field_validator("gateway_secret")
    @classmethod
    def _strong_gateway_secret(cls, value: SecretStr | None) -> SecretStr | None:
        if value is None or not value.get_secret_value():
            return None
        if len(value.get_secret_value()) < MIN_SECRET_LENGTH:
            raise ValueError(f"GATEWAY_SECRET must be at least {MIN_SECRET_LENGTH} characters")
        return value

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip().rstrip("/") for o in self.cors_origins.split(",") if o.strip()]


class RuntimeConfig(BaseModel):
    """Everything an admin can change while the server is running."""

    model_config = ConfigDict(extra="forbid")

    active_model: str = Field(min_length=1, max_length=200)

    # Changing any of these reloads the model.
    n_ctx: int = Field(default=4096, ge=512, le=1_048_576)
    n_threads: int = Field(default=0, ge=0, le=256, description="0 = detect")
    n_batch: int = Field(default=512, ge=32, le=4096)

    # Sampling defaults, used when a request does not set its own value.
    temperature: float = Field(default=0.6, ge=0, le=2)
    top_p: float = Field(default=0.95, gt=0, le=1)
    top_k: int = Field(default=40, ge=0, le=1000)
    min_p: float = Field(default=0.05, ge=0, le=1)
    repeat_penalty: float = Field(default=1.05, ge=0.5, le=2)
    max_tokens: int = Field(default=1024, ge=1, le=131_072)

    system_prompt: str = Field(default="", max_length=20_000)
    thinking: bool = True

    request_timeout_s: int = Field(default=600, ge=5, le=7200)
    max_queue: int = Field(default=4, ge=0, le=100)
    rate_limit_rpm: int = Field(default=20, ge=1, le=10_000)

    RELOAD_FIELDS: ClassVar = ("active_model", "n_ctx", "n_threads", "n_batch")

    @classmethod
    def from_settings(cls, s: Settings) -> RuntimeConfig:
        return cls(
            active_model=s.default_model,
            n_ctx=s.default_n_ctx,
            n_threads=s.default_n_threads,
            max_tokens=s.default_max_tokens,
            system_prompt=s.default_system_prompt,
        )

    def needs_reload(self, other: RuntimeConfig) -> bool:
        return any(getattr(self, f) != getattr(other, f) for f in self.RELOAD_FIELDS)


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]


def cpu_quota() -> int:
    """CPUs this process may really use, honouring affinity and cgroup v2 limits."""
    cpus = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count() or 1
    try:
        quota, period = Path("/sys/fs/cgroup/cpu.max").read_text().split()
        if quota != "max":
            cpus = min(cpus, max(1, int(quota) // int(period)))
    except (OSError, ValueError):
        pass
    return cpus
