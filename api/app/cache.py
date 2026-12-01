"""Кеш подсказок.

Два взаимозаменяемых бэкенда:

* **Redis** — когда сервисов API несколько или нужен общий кеш;
* **в памяти процесса** (LRU + TTL) — когда Redis не поднят.

Контракт одинаковый: ``get_raw``/``set_raw`` работают со строкой JSON. Хранить
именно строку важно для p95: на попадании в кеш ответ отдаётся как есть, без
разбора и повторной сериализации (это ~30% времени запроса на больших
payload DaData). Кешируются только запросы от 3 символов.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import OrderedDict
from typing import Any, Protocol

logger = logging.getLogger(__name__)

# Минимальная длина запроса для кеширования.
MIN_QUERY_LENGTH = 3
KEY_PREFIX = "suggest:v1:"


class Cache(Protocol):
    """Интерфейс кеша: только строки JSON (без разбора на горячем пути)."""

    async def get_raw(self, key: str) -> str | None: ...
    async def set_raw(self, key: str, payload: str, ttl: int | None = None) -> None: ...
    async def close(self) -> None: ...
    async def ping(self) -> bool: ...


class MemoryCache:
    """LRU-кеш с TTL в памяти процесса.

    Без ``asyncio.Lock``: методы не содержат ``await``, а операции над
    ``OrderedDict`` атомарны в CPython. Блокировка здесь была бы узким местом
    при 100+ RPS — все корутины выстраивались бы в очередь на одном объекте.
    """

    def __init__(self, max_items: int = 20_000, default_ttl: int = 86_400) -> None:
        self._data: OrderedDict[str, tuple[float, str]] = OrderedDict()
        self._max_items = max(1, max_items)
        self._default_ttl = default_ttl
        self._hits = 0
        self._misses = 0

    async def get_raw(self, key: str) -> str | None:
        item = self._data.get(key)
        if item is None:
            self._misses += 1
            return None
        expires_at, payload = item
        if expires_at < time.monotonic():
            self._data.pop(key, None)
            self._misses += 1
            return None
        self._data.move_to_end(key)
        self._hits += 1
        return payload

    async def set_raw(self, key: str, payload: str, ttl: int | None = None) -> None:
        ttl = self._default_ttl if ttl is None else ttl
        if ttl <= 0:
            return
        self._data[key] = (time.monotonic() + ttl, payload)
        self._data.move_to_end(key)
        while len(self._data) > self._max_items:
            self._data.popitem(last=False)

    async def get(self, key: str) -> Any | None:
        """Совместимость: разобрать сохранённый JSON."""
        raw = await self.get_raw(key)
        return json.loads(raw) if raw is not None else None

    async def set(self, key: str, value: Any, ttl: int | None = None) -> None:
        await self.set_raw(key, dumps(value), ttl)

    async def close(self) -> None:
        self._data.clear()

    async def ping(self) -> bool:
        return True

    @property
    def stats(self) -> dict[str, int]:
        total = self._hits + self._misses
        return {
            "items": len(self._data),
            "hits": self._hits,
            "misses": self._misses,
            "hit_rate": round(self._hits / total, 3) if total else 0,
        }


class RedisCache:
    """Кеш в Redis: общий для всех процессов API."""

    def __init__(self, client: Any, default_ttl: int = 86_400) -> None:
        self._client = client
        self._default_ttl = default_ttl

    async def get_raw(self, key: str) -> str | None:
        try:
            return await self._client.get(key)
        except Exception as exc:  # Redis может перезапускаться — не роняем API
            logger.warning("Redis GET failed: %s", exc)
            return None

    async def set_raw(self, key: str, payload: str, ttl: int | None = None) -> None:
        ttl = self._default_ttl if ttl is None else ttl
        if ttl <= 0:
            return
        try:
            await self._client.set(key, payload, ex=ttl)
        except Exception as exc:
            logger.warning("Redis SET failed: %s", exc)

    async def get(self, key: str) -> Any | None:
        raw = await self.get_raw(key)
        return json.loads(raw) if raw is not None else None

    async def set(self, key: str, value: Any, ttl: int | None = None) -> None:
        await self.set_raw(key, dumps(value), ttl)

    async def close(self) -> None:
        try:
            await self._client.aclose()
        except Exception:  # noqa: BLE001 - закрытие не должно падать
            pass

    async def ping(self) -> bool:
        try:
            return bool(await self._client.ping())
        except Exception:
            return False


async def build_cache(redis_url: str | None, *, max_items: int, ttl: int) -> Cache:
    """Создать Redis-кеш или откатиться на память, если Redis не отвечает."""
    if redis_url:
        try:
            import redis.asyncio as redis_async

            client = redis_async.from_url(
                redis_url,
                encoding="utf-8",
                decode_responses=True,
                socket_connect_timeout=1.0,
                socket_timeout=1.0,
                health_check_interval=30,
            )
            if await client.ping():
                logger.info("Кеш: Redis (%s)", _safe_url(redis_url))
                return RedisCache(client, default_ttl=ttl)
            await client.aclose()
        except Exception as exc:  # noqa: BLE001 - деградируем до памяти
            logger.warning("Redis недоступен (%s) — кеш в памяти процесса", exc)
    logger.info("Кеш: память процесса (max %d записей)", max_items)
    return MemoryCache(max_items=max_items, default_ttl=ttl)


def _safe_url(url: str) -> str:
    """Скрыть пароль из DSN в логах."""
    if "@" not in url:
        return url
    scheme, _, rest = url.partition("://")
    creds, _, host = rest.partition("@")
    if ":" in creds:
        creds = creds.split(":", 1)[0] + ":***"
    return f"{scheme}://{creds}@{host}"


try:  # orjson сериализует в 2–3 раза быстрее, но не обязателен
    import orjson

    def dumps(value: Any) -> str:
        """Сериализовать в компактный JSON."""
        return orjson.dumps(value).decode()

except ImportError:  # pragma: no cover - стандартный путь
    def dumps(value: Any) -> str:
        """Сериализовать в компактный JSON."""
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def make_key(namespace: str, *parts: Any) -> str:
    """Собрать ключ кеша из части запроса."""
    return KEY_PREFIX + namespace + ":" + "|".join(str(part) for part in parts)
