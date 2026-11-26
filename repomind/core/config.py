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

    # Sprites Gateway Base URLs (zero raw tokens stored inside Sprite)
    gateway_github_url: str = Field(
        default="https://api.sprites.dev/v1/gateway/github/PG2t1PXTaoAdIEnbSBHaAQ",
        description="Sprites Gateway URL for GitHub Connector",
    )
    gateway_gemini_url: str = Field(
        default="https://api.sprites.dev/v1/gateway/gemini/Q3NHNoKPcn0vTWT1bTy1zA",
        description="Sprites Gateway URL for Google Gemini Connector",
    )

    # Verified Gemini models
    primary_gemini_model: str = Field(
        default="gemini-3.5-flash-lite",
        description="Primary verified model confirmed with HTTP 200",
    )
    fallback_gemini_models: list[str] = Field(
        default_factory=lambda: ["gemini-3.8-flash", "gemini-3.6-flash"],
        description="Fallback models for rate limits or capacity spikes",
    )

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
    sandbox_available: bool = False  # Stage C will implement & verify isolated sandbox

    # Local storage for SQLite memory
    database_path: str = Field(
        default="data/agent_memory.db",
        description="Path to local SQLite database for agent memory and discovery snapshots",
    )

    http_timeout_seconds: float = 45.0


settings = RepoMindSettings()
