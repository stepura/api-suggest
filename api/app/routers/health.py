"""Служебные ручки: health-check, готовность, метрики, статистика базы.

Docker health-check ходит в ``/health``: он дешёвый и не трогает БД.
Kubernetes/балансировщик — в ``/ready``: он проверяет БД и кеш.
"""

from __future__ import annotations

import time
from typing import Any

import asyncpg
from fastapi import APIRouter, Request, Response, status
from fastapi.responses import JSONResponse, PlainTextResponse

router = APIRouter(tags=["service"])


@router.get("/health", summary="Живость процесса")
async def health(request: Request) -> dict[str, Any]:
    """Процесс жив и принимает запросы."""
    return {
        "status": "ok",
        "uptime_s": round(time.monotonic() - getattr(request.app.state, "started_at", time.monotonic()), 1),
    }


@router.get("/ready", summary="Готовность обслуживать трафик")
async def ready(request: Request) -> Response:
    """Проверить БД и кеш; 503, если что-то недоступно."""
    checks: dict[str, Any] = {}
    pool: asyncpg.Pool | None = getattr(request.app.state, "pool", None)
    ok = True

    if pool is None:
        checks["postgres"] = False
        ok = False
    else:
        try:
            async with pool.acquire() as conn:
                count = await conn.fetchval("SELECT count(*) FROM addresses")
            checks["postgres"] = True
            checks["addresses"] = int(count)
        except Exception as exc:  # noqa: BLE001 - отдаём причину в ответе
            checks["postgres"] = str(exc)
            ok = False

    cache = getattr(request.app.state, "cache", None)
    checks["cache"] = bool(await cache.ping()) if cache is not None else False
    checks["cache_backend"] = type(cache).__name__ if cache is not None else None

    body = {"status": "ok" if ok else "degraded", "checks": checks}
    return JSONResponse(
        content=body,
        status_code=status.HTTP_200_OK if ok else status.HTTP_503_SERVICE_UNAVAILABLE,
    )


@router.get("/metrics", summary="Метрики в формате Prometheus")
async def metrics(request: Request) -> PlainTextResponse:
    """Минимальный набор метрик без внешних зависимостей."""
    lines: list[str] = []
    cache = getattr(request.app.state, "cache", None)
    stats = getattr(cache, "stats", None)
    if isinstance(stats, dict):
        lines.append("# HELP suggest_cache_items_count Записей в кеше")
        lines.append("# TYPE suggest_cache_items_count gauge")
        lines.append(f"suggest_cache_items_count {stats.get('items', 0)}")
        lines.append("# HELP suggest_cache_hits_total Попадания в кеш")
        lines.append("# TYPE suggest_cache_hits_total counter")
        lines.append(f"suggest_cache_hits_total {stats.get('hits', 0)}")
        lines.append("# HELP suggest_cache_misses_total Промахи кеша")
        lines.append("# TYPE suggest_cache_misses_total counter")
        lines.append(f"suggest_cache_misses_total {stats.get('misses', 0)}")

    pool: asyncpg.Pool | None = getattr(request.app.state, "pool", None)
    if pool is not None:
        lines.append("# HELP suggest_db_pool_size Соединений в пуле")
        lines.append("# TYPE suggest_db_pool_size gauge")
        lines.append(f"suggest_db_pool_size {pool.get_size()}")
        lines.append("# HELP suggest_db_pool_idle Свободных соединений")
        lines.append("# TYPE suggest_db_pool_idle gauge")
        lines.append(f"suggest_db_pool_idle {pool.get_idle_size()}")

    lines.append("# HELP suggest_uptime_seconds Время работы процесса")
    lines.append("# TYPE suggest_uptime_seconds gauge")
    uptime = time.monotonic() - getattr(request.app.state, "started_at", time.monotonic())
    lines.append(f"suggest_uptime_seconds {uptime:.1f}")
    return PlainTextResponse("\n".join(lines) + "\n", media_type="text/plain; version=0.0.4")


@router.get("/stats", summary="Статистика адресной базы")
async def stats(request: Request) -> dict[str, Any]:
    """Сколько объектов по уровням и какие регионы загружены."""
    pool: asyncpg.Pool = request.app.state.pool
    async with pool.acquire() as conn:
        levels = await conn.fetch(
            "SELECT level::text AS level, count(*)::bigint AS n "
            "FROM addresses GROUP BY 1 ORDER BY 1"
        )
        regions = await conn.fetch(
            "SELECT region_code, region_name, count(*)::bigint AS n "
            "FROM addresses WHERE region_code IS NOT NULL "
            "GROUP BY 1, 2 ORDER BY n DESC LIMIT 100"
        )
        updated = await conn.fetchval("SELECT max(updated_at) FROM addresses")
    return {
        "levels": {row["level"]: int(row["n"]) for row in levels},
        "total": sum(int(row["n"]) for row in levels),
        "regions": [
            {"code": row["region_code"], "name": row["region_name"], "objects": int(row["n"])}
            for row in regions
        ],
        "updated_at": updated.isoformat() if updated else None,
    }
