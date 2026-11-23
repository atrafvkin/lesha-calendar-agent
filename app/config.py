from typing import Literal

from cryptography.fernet import Fernet
from pydantic import SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", hide_input_in_errors=True)
    database_url: SecretStr
    instance_profile: Literal["legacy", "personal"] = "legacy"
    display_name: str | None = None
    bot_description: str = ""
    telegram_username: str = "lesha_calendar_agent_bot"

    @property
    def profile(self):
        from app.profile import LEGACY, PERSONAL

        return {"legacy": LEGACY, "personal": PERSONAL}[self.instance_profile]

    @property
    def bot_name(self):
        return self.display_name or self.profile.name

    owner_telegram_id: int
    token_encryption_key: SecretStr
    webhook_secret: SecretStr
    public_base_url: str
    bot_token: SecretStr | None = None
    google_client_id: str = ""
    google_client_secret: SecretStr | None = None
    google_consent_mode: str = "not_configured"
    port: int = 8080
    openai_api_key: SecretStr | None = None
    openai_model: str = "gpt-6-luna"
    event_write_mode: Literal["off", "test", "owner"] = "off"
    test_calendar_id: int | None = None
    pending_enabled: bool = True
    recurring_enabled: bool = False
    voice_enabled: bool = False
    image_enabled: bool = False
    pdf_enabled: bool = False
    url_enabled: bool = False
    url_probe_enabled: bool = False
    schedule_enabled: bool = False
    calendar_sync_enabled: bool = False
    change_notifications_enabled: bool = False
    openai_transcription_model: str = "gpt-transcribe"

    @field_validator("owner_telegram_id")
    @classmethod
    def owner_positive(cls, value):
        if value <= 0:
            raise ValueError("owner id must be positive")
        return value

    @field_validator("token_encryption_key")
    @classmethod
    def encryption_key_valid(cls, value):
        Fernet(value.get_secret_value().encode())
        return value

    @field_validator("webhook_secret")
    @classmethod
    def webhook_key_valid(cls, value):
        import re

        if not re.fullmatch(r"[A-Za-z0-9_-]{32,256}", value.get_secret_value()):
            raise ValueError("webhook secret must contain 32-256 safe characters")
        return value

    @field_validator("public_base_url")
    @classmethod
    def https_origin(cls, value):
        from urllib.parse import urlsplit

        p = urlsplit(value)
        if p.scheme != "https" or not p.netloc or p.path not in ("", "/") or p.query:
            raise ValueError("public base url must be an https origin")
        return value.rstrip("/")

    @model_validator(mode="after")
    def database_is_postgres(self):
        import re

        if not re.fullmatch(r"[A-Za-z0-9_]{5,32}", self.telegram_username):
            raise ValueError("invalid telegram username")
        if (
            self.instance_profile == "personal"
            and self.telegram_username.lower() == "lesha_calendar_agent_bot"
        ):
            raise ValueError("personal instance requires a separate bot")
        if self.display_name is not None and not 1 <= len(self.display_name.strip()) <= 64:
            raise ValueError("invalid bot name")
        if not self.database_url.get_secret_value().startswith(
            ("postgres://", "postgresql://", "postgresql+psycopg://")
        ):
            raise ValueError("postgresql is required")
        return self

    @property
    def sql_url(self):
        return (
            self.database_url.get_secret_value()
            .replace("postgres://", "postgresql+psycopg://", 1)
            .replace("postgresql://", "postgresql+psycopg://", 1)
        )

    @property
    def google_configured(self):
        return bool(self.google_client_id and self.google_client_secret)

    @property
    def redirect_uri(self):
        return self.public_base_url + "/oauth/google/callback"
