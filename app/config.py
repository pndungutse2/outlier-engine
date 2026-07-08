"""Central configuration. All settings come from environment variables (.env locally,
host-provided env vars in production). Never hardcode secrets.
"""

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_env: str = "development"  # development | production

    # Railway/Render inject DATABASE_URL automatically when you attach Postgres.
    # Locally, docker-compose supplies it (see docker-compose.yml).
    database_url: str = "postgresql+asyncpg://outlier:outlier@localhost:5432/outlier"

    # Milestone 1: YouTube ingestion + protected job triggers.
    youtube_api_key: str = ""  # YouTube Data API v3 key (Google Cloud Console)
    job_token: str = ""  # shared secret guarding /jobs/* endpoints (X-Job-Token header)

    # Scheduler: periodic refresh + rescore. Off by default (local/CI); enable in prod.
    scheduler_enabled: bool = False
    refresh_interval_hours: int = 6


settings = Settings()

# Railway provides postgres:// URLs; SQLAlchemy async needs postgresql+asyncpg://
for _prefix in ("postgres://", "postgresql://"):
    if settings.database_url.startswith(_prefix):
        settings.database_url = settings.database_url.replace(_prefix, "postgresql+asyncpg://", 1)
        break
