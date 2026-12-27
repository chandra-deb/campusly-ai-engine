"""Application settings loaded from CAMPUSLY_AI_* environment variables."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime configuration for the Campusly AI Engine."""

    model_config = SettingsConfigDict(
        env_prefix="CAMPUSLY_AI_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    database_url: str = "postgresql+asyncpg://campusly_ai:campusly_ai@127.0.0.1:55432/campusly_ai"
    core_base_url: str = "http://127.0.0.1:8096"
    messaging_base_url: str = "http://127.0.0.1:28094"

    # Core -> AI Ed25519 JWT verification
    core_jwt_issuer: str = "campusly-core"
    core_jwt_public_keys_dir: Path = Path("./.local/keys/core-pub")

    # AI -> Core Ed25519 JWT signing
    ai_jwt_private_key_path: Path = Path("./.local/keys/ai-private.pem")
    ai_jwt_kid: str = "ai-local-k1"
    ai_jwt_issuer: str = "campusly-ai"

    # OpenAI-compatible LLM provider (defaulting to OpenCode Go / DeepSeek V4.1 Flash)
    llm_base_url: str = "https://opencode.ai/inference/go/openai/v1"
    llm_api_key: SecretStr = SecretStr("test-key")
    llm_model: str = "deepseek-v4.1-flash"
    llm_detect_model: str | None = None

    # Intake transport (F8 durable consumption primary; cursor polling fallback)
    intake_transport: Literal["f8", "poll"] = "f8"
    f8_start_mode: Literal["head", "join_floor"] = "head"
    f8_lease_limit: int = Field(default=10, ge=1, le=50)
    f8_visibility_ms: int = Field(default=30_000, ge=1_000, le=300_000)
    f8_max_concurrency: int = Field(default=16, ge=1, le=64)
    poll_interval_seconds: float = Field(default=1.5, gt=0)

    # Queue & run budgets
    coalesce_complete_seconds: float = Field(default=0.8, ge=0)
    coalesce_seconds: float = Field(default=4.0, ge=0)
    dm_coalesce_complete_seconds: float = Field(default=0.8, ge=0)
    dm_coalesce_seconds: float = Field(default=2.5, ge=0)
    recheck_coalesce_seconds: float = Field(default=2.0, ge=0)
    lease_seconds: int = Field(default=60, ge=5)
    max_attempts: int = Field(default=5, ge=1)
    recent_messages: int = Field(default=30, ge=1, le=100)
    personal_dm_recent_messages: int = Field(default=20, ge=1, le=100)
    run_wall_clock_seconds: int = Field(default=45, ge=5)
    question_runs_per_hour: int = Field(default=120, ge=1)
    personal_dm_runs_per_hour: int = Field(default=120, ge=1)
    resync_question_max_age_seconds: int = Field(default=900, ge=60)

    # Personal Assistant V2 timezone & proposal settings
    default_timezone: str = "Asia/Shanghai"
    proposal_ttl_hours: int = Field(default=24, ge=1, le=168)
    proposal_executing_timeout_seconds: int = Field(default=300, ge=30, le=3600)

    # V3 Slice 1 Composable Scheduler feature flag (stays OFF until H5/APK ships)
    scheduler_slice1_enabled: bool = False

    # Synchronous DM Draft Reply limits & timeouts (strictly < Core's 25s read timeout)
    draft_reply_timeout_seconds: int = Field(default=20, ge=5, le=22)
    draft_reply_max_concurrency: int = Field(default=4, ge=1, le=32)
    draft_reply_per_minute: int = Field(default=10, ge=1, le=120)

    # Retention / housekeeping sweeps (strictly > Messaging's 7-day F8 event retention)
    processed_events_retention_days: int = Field(default=14, ge=8)
    terminal_runs_retention_days: int = Field(default=14, ge=8)
    proposals_retention_days: int = Field(default=30, ge=8)
    retention_sweep_interval_seconds: int = Field(default=3600, ge=60)
    retention_batch_size: int = Field(default=500, ge=10, le=5000)

    # FastAPI server
    port: int = Field(default=8095, ge=1, le=65535)

    # Optional local dev Ed25519 agent credential minter (for local testing before Core C3)
    dev_messaging_signing_key_path: Path | None = None
    dev_messaging_signing_kid: str = "local-cams-k1"
    dev_messaging_app_id: str = "campusly"
    dev_messaging_issuer: str = "campusly-core-local"
    dev_messaging_token_ttl_seconds: int = Field(default=300, ge=60, le=600)

    @field_validator("default_timezone")
    @classmethod
    def _validate_timezone(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("default_timezone must not be blank")
        ZoneInfo(cleaned)
        return cleaned


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached runtime settings."""
    return Settings()
