"""Environment-backed settings. Secrets are loaded locally from .env."""

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    groq_api_key: str = ""
    gemini_api_key: str = ""
    telegram_bot_token: str = ""
    telegram_chat_ids: str = ""
    public_base_url: str = "http://127.0.0.1:8000"
    dashboard_token: str = ""
    trusted_callers: str = ""
    strictness: str = "professional"

    groq_model: str = "openai/gpt-oss-20b"
    gemini_model: str = "gemini-3.5-flash-lite"
    gemini_fallback_model: str = "gemini-3.8-flash"
    http_timeout_seconds: float = 20

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @property
    def telegram_chats(self) -> list[str]:
        """Allow a simple comma-separated list in the local env file."""
        return [chat.strip() for chat in self.telegram_chat_ids.split(",") if chat.strip()]

    @property
    def trusted_caller_names(self) -> list[str]:
        """Read trusted caller names without adding them to model prompts."""
        return [name.strip() for name in self.trusted_callers.split(",") if name.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
