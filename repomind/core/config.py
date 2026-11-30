"""Settings and configuration for RepoMind AI."""

from __future__ import annotations

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class RepoMindSettings(BaseSettings):
    """Application settings with Fly.io Sprites Gateway defaults."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "repomind-ai"
    app_env: str = "production"
    log_level: str = "INFO"

    # Sprites Gateway. Gemini connector ID is deployment configuration, never a source default.
    gateway_github_url: str = Field(
        default="https://api.sprites.dev/v1/gateway/github/PG2t1PXTaoAdIEnbSBHaAQ",
        description="Sprites Gateway URL for GitHub Connector",
    )
    sprites_gemini_connector_id: str = Field(
        default="",
        repr=False,
        description="Fly.io Sprites Gemini connector ID supplied by deployment environment",
    )

    # Gemini model and bounded request/retry settings.
    gemini_model: str = Field(
        default="gemini-3.5-flash-lite",
        min_length=1,
        max_length=128,
        description="Primary Gemini model (GEMINI_MODEL)",
    )
    fallback_gemini_models: list[str] = Field(
        default_factory=list,
        description="Optional JSON list of explicitly configured fallback model names",
    )
    gemini_temperature: float = Field(default=0.1, ge=0.0, le=2.0)
    gemini_max_output_tokens: int = Field(default=8192, ge=1, le=8192)
    gemini_max_retries: int = Field(default=3, ge=0, le=5)
    gemini_retry_max_duration_seconds: float = Field(default=40.0, ge=0.1, le=120.0)
    gemini_retry_max_delay_seconds: float = Field(default=8.0, ge=0.0, le=30.0)

    # Safety & budget limits
    max_payload_bytes: int = 7 * 1024 * 1024
    max_diff_chars: int = 650000
    max_discovery_manifest_files: int = 20
    max_discovery_file_chars: int = 40000
    max_discovery_turns: int = 8
    max_discovery_tool_calls: int = 24

    # Stage B Tool Catalog & Planning limits (no install / no execution)
    max_planned_tools: int = 10
    max_tool_plan_memory_mb: int = 2048
    sandbox_available: bool = False  # True only when Stage D+ sandbox is enabled by operator

    # Stage D Ephemeral Sprite Sandbox settings (SPRITES_API_TOKEN stays in Control Plane only)
    sprites_api_token: str | None = Field(
        default=None,
        description="Control-Plane Sprites API token (never passed to Worker Sprites)",
    )
    sandbox_max_concurrent_workers: int = 1
    sandbox_job_timeout_seconds: int = 180
    sandbox_per_tool_timeout_seconds: int = 60
    sandbox_max_ram_mb: int = 1024
    sandbox_max_stdout_bytes: int = 256 * 1024
    sandbox_max_stderr_bytes: int = 128 * 1024
    sandbox_max_result_json_bytes: int = 2 * 1024 * 1024
    sandbox_orphan_ttl_seconds: int = 600

    # Local storage for SQLite memory
    database_path: str = Field(
        default="data/agent_memory.db",
        description="Path to local SQLite database for agent memory and discovery snapshots",
    )

    http_timeout_seconds: float = 45.0


settings = RepoMindSettings()
