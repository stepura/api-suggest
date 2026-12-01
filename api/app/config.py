"""Конфигурация сервиса: только переменные окружения, без магии.

Все значения можно переопределить через ``.env`` (см. ``deploy/.env.example``)
или переменные окружения контейнера.
"""

from __future__ import annotations

from functools import lru_cache

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Настройки API-сервиса."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # --- Обязательное ---------------------------------------------------
    api_key: str = Field(
        default="dev-api-key",
        description="Ключ авторизации DaData-стиля: заголовок `Authorization: Token <key>`",
    )
    postgres_dsn: str = Field(
        default="postgresql://suggest:suggest@postgres:5432/suggest",
        description="DSN PostgreSQL",
    )

    # --- Необязательное -------------------------------------------------
    redis_url: str | None = Field(
        default=None,
        description="Redis для кеша подсказок; пусто — кеш в памяти процесса",
    )
    cache_ttl_seconds: int = Field(default=86_400, ge=0, description="TTL кеша, сек (24 ч)")
    cache_max_items: int = Field(default=20_000, ge=0, description="Размер кеша в памяти")
    workers: int = Field(default=2, ge=1, description="Число процессов uvicorn")
    pool_min_size: int = Field(default=2, ge=1)
    pool_max_size: int = Field(default=8, ge=1)
    request_timeout_ms: int = Field(default=2000, ge=100)
    log_level: str = Field(default="INFO")
    log_json: bool = Field(default=True, description="JSON-логи для сборщика логов")
    cors_origins: str = Field(
        default="*",
        description="Разрешённые Origin через запятую; `*` — любые (нужно плагину DaData)",
    )
    enable_docs: bool = Field(default=True, description="Открывать /docs и /openapi.json")
    suggest_max_count: int = Field(default=20, ge=1, le=100)
    rate_limit_rps: int = Field(default=0, ge=0, description="0 — без ограничения")

    @field_validator("redis_url", mode="before")
    @classmethod
    def _empty_redis(cls, value: str | None) -> str | None:
        if value is None or str(value).strip() == "":
            return None
        return str(value)

    @property
    def cors_origin_list(self) -> list[str]:
        """Разобрать ``CORS_ORIGINS`` в список."""
        if self.cors_origins.strip() == "*":
            return ["*"]
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]

    @property
    def api_keys(self) -> set[str]:
        """Поддержать несколько ключей через запятую (ротация без простоя)."""
        return {key.strip() for key in self.api_key.split(",") if key.strip()}


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Кешированный экземпляр настроек."""
    return Settings()
