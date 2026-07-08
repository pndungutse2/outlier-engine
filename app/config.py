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

    # Milestone 1 will add: YOUTUBE_API_KEY, discovery niche config, Redis URL.


settings = Settings()

# Railway provides postgres:// URLs; SQLAlchemy async needs postgresql+asyncpg://
for _prefix in ("postgres://", "postgresql://"):
    if settings.database_url.startswith(_prefix):
        settings.database_url = settings.database_url.replace(_prefix, "postgresql+asyncpg://", 1)
        break
