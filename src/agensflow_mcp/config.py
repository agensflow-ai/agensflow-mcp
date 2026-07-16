"""Settings — env-driven configuration."""

from __future__ import annotations

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """All configuration in one place. Loaded from environment + .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_prefix="AGF_",
        extra="ignore",
    )

    # ----- Database ----- #
    database_url: str = "sqlite+aiosqlite:///./data/agensflow.db"

    # ----- Server ----- #
    host: str = "0.0.0.0"
    port: int = 8000
    log_level: str = "info"
    env: str = "development"

    # ----- Auth ----- #
    api_key_prefix: str = "agf_"
    jwt_secret: str = "change_this_in_production"
    jwt_expiry_minutes: int = 15

    # ----- CORS (comma-separated origins; "*" allows all) ----- #
    cors_origins: str = "*"

    # ----- BYOK judge default (free-tier opt-in) ----- #
    byok_judge_model: str = "anthropic/claude-haiku-4.5"

    # ----- Hybrid reward weights ----- #
    reward_quality_weight: float = 1.0
    reward_cost_weight: float = 0.3
    reward_token_weight: float = 0.0   # output-token (effort) penalty; experiment profiles opt in
    reward_latency_weight: float = 0.2
    reward_flail_weight: float = 0.15  # recursion-beyond-tolerance + retries (replaces retry weight)


def get_settings() -> Settings:
    """Cached settings accessor."""
    return _settings


_settings = Settings()
