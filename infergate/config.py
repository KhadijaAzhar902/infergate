"""TOML configuration, validated with Pydantic. Secrets come from environment variables."""

import os
import tomllib
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

Strategy = Literal["priority", "round_robin", "weighted", "least_latency", "lowest_cost"]


class Env(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="INFERGATE_", env_file=".env", extra="ignore")
    config: str = "infergate.toml"
    database_url: str = "sqlite:///./infergate.db"
    admin_key: str = ""


class GatewaySettings(BaseModel):
    require_auth: bool = True
    max_attempts: int = Field(3, ge=1, le=10)
    retry_backoff_ms: float = Field(100, ge=0, le=10_000)
    request_timeout_s: float = Field(60, gt=0, le=600)
    cache_ttl_seconds: float = Field(300, ge=0)
    cache_max_entries: int = Field(1000, ge=1)
    default_rpm: int = Field(60, ge=1)
    breaker_failures: int = Field(5, ge=1)
    breaker_recovery_s: float = Field(30, gt=0)
    max_body_kb: int = Field(512, ge=1, le=20_000)
    store_prompt_preview: bool = False


class GuardrailSettings(BaseModel):
    redact_pii: bool = True
    block_injection: bool = False
    blocked_terms: list[str] = []
    max_prompt_chars: int = Field(100_000, ge=1)


class ProviderConfig(BaseModel):
    name: str = Field(pattern=r"^[A-Za-z0-9_-]{1,40}$")
    type: Literal["openai", "anthropic", "mock"]
    base_url: str = ""
    api_key_env: str = ""
    timeout: float = Field(30, gt=0, le=600)
    latency_ms: float = Field(20, ge=0)  # mock only
    failure_rate: float = Field(0, ge=0, le=1)  # mock only

    @model_validator(mode="after")
    def _needs_url(self):
        if self.type == "openai" and not self.base_url:
            raise ValueError(f"provider '{self.name}': base_url is required for type openai")
        if self.base_url and not self.base_url.startswith(("http://", "https://")):
            raise ValueError(f"provider '{self.name}': base_url must be http(s)")
        return self

    def api_key(self) -> str:
        return os.environ.get(self.api_key_env, "") if self.api_key_env else ""


class TargetConfig(BaseModel):
    provider: str
    model: str
    weight: float = Field(1.0, gt=0)
    input_per_mtok: float = Field(0.0, ge=0)  # USD per million input tokens
    output_per_mtok: float = Field(0.0, ge=0)


class ModelConfig(BaseModel):
    alias: str = Field(pattern=r"^[A-Za-z0-9_.:/-]{1,80}$")
    strategy: Strategy = "priority"
    targets: list[TargetConfig] = Field(min_length=1)
    description: str = ""


class AppConfig(BaseModel):
    gateway: GatewaySettings = GatewaySettings()
    guardrails: GuardrailSettings = GuardrailSettings()
    providers: list[ProviderConfig] = []
    models: list[ModelConfig] = []

    @field_validator("providers")
    @classmethod
    def _unique_providers(cls, v: list[ProviderConfig]) -> list[ProviderConfig]:
        names = [p.name for p in v]
        if len(names) != len(set(names)):
            raise ValueError("provider names must be unique")
        return v

    @model_validator(mode="after")
    def _references(self):
        known = {p.name for p in self.providers}
        aliases = [m.alias for m in self.models]
        if len(aliases) != len(set(aliases)):
            raise ValueError("model aliases must be unique")
        for m in self.models:
            for t in m.targets:
                if t.provider not in known:
                    raise ValueError(
                        f"model '{m.alias}' references unknown provider '{t.provider}'"
                    )
        return self


def parse_config(text: str) -> AppConfig:
    try:
        return AppConfig.model_validate(tomllib.loads(text))
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"invalid TOML: {exc}") from exc


def load_config(path: str | Path) -> AppConfig:
    p = Path(path)
    if not p.is_file():
        raise ValueError(f"config file not found: {p}")
    return parse_config(p.read_text(encoding="utf-8"))
