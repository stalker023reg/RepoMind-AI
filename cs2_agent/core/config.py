"""Settings and configuration for CS2 Intelligence Agent."""

from __future__ import annotations

import os
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class AgentSettings(BaseSettings):
    """Application settings with Sprites Gateway defaults."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "cs2-intelligence-agent"
    app_env: str = "production"

    # Sprites Gateway Base URLs (verified live in Stage 0)
    gateway_github_url: str = Field(
        default="https://api.sprites.dev/v1/gateway/github/PG2t1PXTaoAdIEnbSBHaAQ",
        description="Sprites Gateway URL for GitHub Connector",
    )
    gateway_gemini_url: str = Field(
        default="https://api.sprites.dev/v1/gateway/gemini/Q3NHNoKPcn0vTWT1bTy1zA",
        description="Sprites Gateway URL for Google Gemini Connector",
    )

    # Primary verified Gemini model
    primary_gemini_model: str = Field(
        default="gemini-3.5-flash-lite",
        description="Pinned working model confirmed with HTTP 200",
    )
    fallback_gemini_models: list[str] = Field(
        default_factory=lambda: ["gemini-3.8-flash", "gemini-3.6-flash"],
        description="Models to try if primary encounters rate limits",
    )

    # Safety limits for Gemini Connector (Max payload 8 MB)
    max_payload_bytes: int = 7 * 1024 * 1024  # 7 MB cap
    max_diff_chars: int = 650000

    # Local storage for agent memory / SQLite
    database_path: str = Field(
        default="data/agent_memory.db",
        description="Path to local SQLite database for agent memory and evidence",
    )

    # Timeout settings
    http_timeout_seconds: float = 30.0


settings = AgentSettings()
