import os
from datetime import timedelta
from typing import Literal

from pydantic import PostgresDsn, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    ENV: Literal["development", "production"] = "development"
    BASE_URL: str = "https://06e8-103-26-224-84.ngrok-free.app"

    CLEANUP_INTERVAL_SECONDS: int = 3600

    SESSION_SECRET: str = (
        os.getenv("SECRET") or "default-session-secret-key-at-least-32-chars!"
    )

    DATABASE_URL: PostgresDsn | str = (
        "postgresql+asyncpg://postgres:postgres@localhost:5432/formdata"
    )
    DB_POOL_SIZE: int = 10
    DB_MAX_OVERFLOW: int = 5

    # JWT
    JWT_ALGO: str = "HS256"
    JWT_SECRET: SecretStr = SecretStr("default-jwt-secret-key-at-least-32-chars-long!")
    ACCESS_TTL_MIN: int = 15
    REFRESH_TTL_MIN: int = 45

    # OAuth
    GOOGLE_CLIENT_ID: str = "google_client_id_default"
    GOOGLE_CLIENT_SECRET: str = "google_client_secret_default"

    # Paddle
    PADDLE_API_KEY: str = "paddle_api_key_default"
    PADDLE_WEBHOOK_SECRET: str = "paddle_webhook_secret_default"
    PADDLE_BASE_URL: str = "https://sandbox-api.paddle.com"
    PADDLE_PRICE_ID_SOLO: str = (
        os.getenv("PADDLE_MONTHLY_PRICE_ID") or "pri_solo_default"
    )
    PADDLE_PRICE_ID_STUDIO: str = (
        os.getenv("PADDLE_YEARLY_PRICE_ID") or "pri_studio_default"
    )
    PADDLE_CLIENT_TOKEN: str = "paddle_client_token_default"
    PADDLE_ENVIRONMENT: str = "sandbox"

    RESEND_API_KEY: str = "resend_api_key_default"
    FROM_EMAIL: str = "notifications@formdata.space"
    FROM_NAME: str = "Ytnotes"

    # Rate Limiting
    RATE_LIMIT_ENABLED: bool = True
    RATE_LIMIT_PER_MINUTE: int = 100

    MIN_SUBMIT_SECONDS: float = 1.5  # reject submissions faster than a human could type
    SESSION_TOKEN_MAX_AGE: int = (
        60 * 30
    )  # sessions older than this are stale, not just "fast"

    RATE_LIMIT_IP: tuple = (20, 60)  # 20 requests / 60s per IP across all forms

    # File limits
    MAX_UPLOAD_BYTES: int = 10 * 1024 * 1024
    MAX_FILES_PER_SUBMISSION: int = 5

    # Study generation stays server-side and is started explicitly by the user.
    OPENAI_API_KEY: SecretStr = SecretStr("")
    OPENAI_MODEL: str = "gpt-4o-mini"
    TIKTOKEN_CACHE_DIR: str = ".cache/tiktoken"
    NOTES_MAX_SOURCE_TOKENS: int = 100_000
    NOTES_DIRECT_TOKENS: int = 12_000
    NOTES_CHUNK_TOKENS: int = 4_500
    NOTES_OVERLAP_TOKENS: int = 200
    NOTES_OUTPUT_TOKENS: int = 6_000
    NOTES_AI_CONCURRENCY: int = 2
    NOTES_MODEL_CONTEXT_TOKENS: int = 32_000
    NOTES_REQUEST_INPUT_TOKENS: int = 20_000
    NOTES_MAX_AI_CALLS: int = 160
    NOTES_MAX_AI_INPUT_TOKENS: int = 400_000
    NOTES_MAX_AI_OUTPUT_TOKENS: int = 400_000
    NOTES_GENERATE_PER_MINUTE: int = 4
    NOTES_CHAT_PER_MINUTE: int = 20
    NOTES_UPLOAD_PER_MINUTE: int = 15
    NOTES_MAX_PDF_PAGES: int = 300
    NOTES_WORKER_ENABLED: bool = True

    # Cloudflare Storage
    R2_ACCOUNT_ID: str = "r2_account_id_default"
    R2_ACCESS_KEY_ID: str = "r2_access_key_default"
    R2_SECRET_ACCESS_KEY: str = "r2_secret_key_default"
    R2_BUCKET: str = "r2_bucket_default"

    @property
    def SECURE_COOKIES(self) -> bool:
        return str(self.BASE_URL).startswith("https://")

    @property
    def ACCESS_TTL(self) -> timedelta:
        return timedelta(minutes=self.ACCESS_TTL_MIN)

    @property
    def REFRESH_TTL(self) -> timedelta:
        return timedelta(minutes=self.REFRESH_TTL_MIN)

    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", case_sensitive=False, extra="ignore"
    )

    @model_validator(mode="after")
    def require_production_secrets(self) -> "Settings":
        if self.ENV != "production":
            return self
        insecure = {
            "SESSION_SECRET": self.SESSION_SECRET.startswith("default-"),
            "JWT_SECRET": self.JWT_SECRET.get_secret_value().startswith("default-"),
            "PADDLE_WEBHOOK_SECRET": self.PADDLE_WEBHOOK_SECRET.endswith("_default"),
        }
        missing = [name for name, invalid in insecure.items() if invalid]
        if missing:
            raise ValueError(
                "Production requires non-default values for: " + ", ".join(missing)
            )
        return self


settings = Settings()  # type: ignore
