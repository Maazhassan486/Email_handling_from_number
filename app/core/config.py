"""
app/core/config.py
Central configuration loaded from environment variables / AWS Secrets Manager.
"""
from pydantic_settings import BaseSettings, SettingsConfigDict
from functools import lru_cache
import os


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # Application
    ENV: str = "development"
    APP_HOST: str = "0.0.0.0"
    APP_PORT: int = 8000
    BASE_URL: str = "http://localhost:8000"

    # Twilio
    TWILIO_ACCOUNT_SID: str = ""
    TWILIO_AUTH_TOKEN: str = ""
    TWILIO_PHONE_NUMBER: str = ""

    # Groq
    GROQ_API_KEY: str = ""

    # Zoho Mail
    ZOHO_IMAP_HOST: str = "imap.zoho.com"
    ZOHO_IMAP_PORT: int = 993
    ZOHO_SMTP_HOST: str = "smtp.zoho.com"
    ZOHO_SMTP_PORT: int = 587
    ZOHO_ADMIN_CLIENT_ID: str = ""
    ZOHO_ADMIN_CLIENT_SECRET: str = ""
    ZOHO_ADMIN_REFRESH_TOKEN: str = ""
    ZOHO_DOMAIN: str = "voicemail.yourdomain.com"

    # Database
    DATABASE_URL: str = "postgresql+asyncpg://voicemail:password@localhost:5432/voicemail_db"

    # Redis
    REDIS_URL: str = "redis://localhost:6379"

    # AWS
    AWS_REGION: str = "us-east-1"
    AWS_ACCESS_KEY_ID: str = ""
    AWS_SECRET_ACCESS_KEY: str = ""
    S3_RECORDINGS_BUCKET: str = "voice-email-recordings"

    # Encryption
    FERNET_KEY: str = ""

    # Sentry
    SENTRY_DSN: str = ""

    # Phase 3
    GOOGLE_CLIENT_ID: str = ""
    GOOGLE_CLIENT_SECRET: str = ""
    MICROSOFT_CLIENT_ID: str = ""
    MICROSOFT_CLIENT_SECRET: str = ""
    TELNYX_API_KEY: str = ""
    TELNYX_FAX_NUMBER: str = ""

    @property
    def is_production(self) -> bool:
        return self.ENV == "production"


@lru_cache()
def get_settings() -> Settings:
    return Settings()
