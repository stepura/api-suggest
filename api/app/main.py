"""Точка входа API-сервиса подсказок DaData-совместимого.

Запуск::

    uvicorn api.app.main:app --host 0.0.0.0 --port 8000

Документация: ``/docs`` (Swagger), ``/openapi.json``.
"""

from __future__ import annotations

import json
import logging
import sys
import time
from contextlib import asynccontextmanager
from typing import AsyncIterator

import asyncpg
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse

from addrkit.db import create_pool, default_init_connection

from .cache import Cache, build_cache
from .config import Settings, get_settings
from .routers import clean, health, party, suggest
from .search.query import AddressSearch
from .security import ApiKeyAuth

logger = logging.getLogger("api.suggest")


class JsonFormatter(logging.Formatter):
    """Минималистичный JSON-логгер: его легко собирать Loki/ELK."""

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": round(record.created, 3),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        for field in ("path", "method", "status", "duration_ms", "query", "client"):
            value = getattr(record, field, None)
            if value is not None:
                payload[field] = value
        return json.dumps(payload, ensure_ascii=False)


def configure_logging(settings: Settings) -> None:
    """Настроить логи один раз для всего процесса."""
    handler = logging.StreamHandler(sys.stdout)
    if settings.log_json:
        handler.setFormatter(JsonFormatter())
    else:
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
        )
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(settings.log_level.upper())
    for noisy in ("uvicorn.access", "asyncpg"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Поднять пул соединений и кеш, аккуратно закрыть при остановке."""
    settings = get_settings()
    configure_logging(settings)

    pool: asyncpg.Pool | None = None
    for attempt in range(1, 31):
        try:
            pool = await create_pool(
                settings.postgres_dsn,
                min_size=settings.pool_min_size,
                max_size=settings.pool_max_size,
                init=default_init_connection,
            )
            break
        except Exception as exc:  # noqa: BLE001 - ждём, пока поднимется БД
            if attempt == 1:
                logger.warning("PostgreSQL ещё не готов (%s), ждём…", exc)
            await _sleep(1.0)
    if pool is None:
        raise RuntimeError("Не удалось подключиться к PostgreSQL")

    cache: Cache = await build_cache(
        settings.redis_url,
        max_items=settings.cache_max_items,
        ttl=settings.cache_ttl_seconds,
    )
    app.state.settings = settings
    app.state.pool = pool
    app.state.cache = cache
    app.state.search = AddressSearch(pool)
    app.state.auth = ApiKeyAuth(settings.api_keys, settings.rate_limit_rps)
    app.state.started_at = time.monotonic()
    logger.info(
        "API поднят: пул %d–%d, кеш %s",
        settings.pool_min_size,
        settings.pool_max_size,
        type(cache).__name__,
    )
    try:
        async with pool.acquire() as conn:
            count = await conn.fetchval("SELECT count(*) FROM addresses")
        logger.info("Адресных объектов в базе: %s", count)
    except Exception as exc:  # noqa: BLE001 - пустая база не мешает старту
        logger.warning("Не удалось посчитать адреса: %s", exc)

    try:
        yield
    finally:
        await cache.close()
        await pool.close()


async def _sleep(seconds: float) -> None:
    import asyncio

    await asyncio.sleep(seconds)


def create_app() -> FastAPI:
    """Собрать приложение: middleware, роутеры, обработчики ошибок."""
    settings = get_settings()
    app = FastAPI(
        title="api-suggest — офлайн-аналог DaData",
        description=(
            "Подсказки и стандартизация адресов РФ по данным ГАР.\n\n"
            "API совместим с DaData (`POST /suggest/address`, `POST /clean/address`), "
            "работает полностью офлайн.\n\n"
            "Авторизация: `Authorization: Token <API_KEY>` или `X-Api-Key`."
        ),
        version="1.0.0",
        docs_url="/docs" if settings.enable_docs else None,
        redoc_url="/redoc" if settings.enable_docs else None,
        openapi_url="/openapi.json" if settings.enable_docs else None,
        lifespan=lifespan,
    )

    app.add_middleware(GZipMiddleware, minimum_size=512)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origin_list,
        allow_credentials=False,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["*"],
        expose_headers=["X-Suggest-Stats", "X-Request-Duration"],
        max_age=86_400,
    )

    @app.middleware("http")
    async def timing(request: Request, call_next):
        started = time.perf_counter()
        response = await call_next(request)
        duration_ms = (time.perf_counter() - started) * 1000
        response.headers["X-Request-Duration"] = f"{duration_ms:.1f}ms"
        if request.url.path not in {"/health", "/ready", "/metrics"}:
            logger.info(
                "request",
                extra={
                    "path": request.url.path,
                    "method": request.method,
                    "status": response.status_code,
                    "duration_ms": round(duration_ms, 1),
                    "client": request.client.host if request.client else None,
                },
            )
        return response

    @app.exception_handler(asyncpg.PostgresError)
    async def postgres_error(request: Request, exc: asyncpg.PostgresError) -> JSONResponse:
        logger.exception("Ошибка PostgreSQL на %s", request.url.path)
        return JSONResponse(
            status_code=503,
            content={"detail": "База данных временно недоступна"},
        )

    app.include_router(health.router)
    app.include_router(suggest.router, prefix="/suggest")
    app.include_router(clean.router, prefix="/clean")
    app.include_router(party.router, prefix="/suggest")
    return app


app = create_app()
