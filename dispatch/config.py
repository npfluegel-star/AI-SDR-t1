from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+psycopg://dispatch:dispatch@localhost:5432/dispatch"

    # SES / sending
    ses_region: str = "us-west-2"
    from_address: str = "dispatch@example.com"
    from_display_name: str = "Dispatch"

    # Worker
    worker_poll_interval_seconds: float = 5.0
    stale_lock_minutes: int = 10

    # Reply ingestion (IMAP poll, checkpoint 3)
    imap_host: str = ""
    imap_port: int = 993
    imap_user: str = ""
    imap_password: str = ""
    imap_poll_interval_seconds: int = 60

    # Unsubscribe links (checkpoint 3)
    secret_key: str = "dev-secret-change-me"
    public_base_url: str = "http://localhost:8000"

    # Anthropic personalization (checkpoint 4)
    anthropic_api_key: str = ""
    anthropic_model: str = "claude-opus-4-8"

    # Variant selection (checkpoint 6)
    variant_epsilon: float = 0.1

    # Phase 2: global kill switch for autonomous enrollment (AUTOPILOT_ENABLED=false
    # stops every auto-enroll regardless of per-ICP flags)
    autopilot_enabled: bool = True


@lru_cache
def get_settings() -> Settings:
    return Settings()
