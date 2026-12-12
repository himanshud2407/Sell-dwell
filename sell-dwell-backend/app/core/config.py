"""Application configuration loaded from environment variables."""

from functools import lru_cache
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Typed application settings backed by `.env` and environment variables."""

    app_name: str = "Sell.dwell"
    app_env: str = "development"
    debug: bool = False

    database_url: str = "postgresql+asyncpg://sell_dwell_user:sell_dwell_password@localhost:5434/sell_dwell_db"
    redis_url: str = "redis://localhost:6380/0"
    default_phone_region: str = "IN"

    meta_graph_api_base: str = "https://graph.facebook.com"
    meta_graph_api_version: str = "v23.0"
    meta_webhook_verify_token: str | None = None
    meta_app_id: str | None = None
    meta_app_secret: str | None = None
    meta_oauth_redirect_uri: str | None = None
    meta_login_config_id: str | None = None

    sdk_allowed_origins: str = "*"
    admin_username: str = "admin"
    admin_password: str | None = None
    ctc_provider_webhook_url: str | None = None
    ctc_provider_api_key: str | None = None
    chatbotx_webhook_url: str | None = None

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    @property
    def is_production(self) -> bool:
        """Return True when running in production mode."""
        return self.app_env.strip().lower() in {"production", "prod"}

    @property
    def normalized_database_url(self) -> str:
        """Normalize Postgres URLs (e.g. Supabase/Render) for SQLAlchemy asyncpg."""
        url = self.database_url.strip()
        if url.startswith("postgres://"):
            url = "postgresql+asyncpg://" + url[len("postgres://") :]
        elif url.startswith("postgresql://"):
            url = "postgresql+asyncpg://" + url[len("postgresql://") :]
        if "sslmode=" in url:
            url = url.replace("sslmode=", "ssl=")
        return url


@lru_cache
def get_settings() -> Settings:
    """Return a cached Settings instance."""
    return Settings()
