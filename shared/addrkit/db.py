"""Слой доступа к PostgreSQL: пул соединений, батчевая запись, схема.

Общий модуль для API (только чтение) и ETL (запись). Здесь же — DDL, чтобы
``make load-gar`` мог поднять схему на чистой базе без отдельного шага.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import asyncpg

logger = logging.getLogger(__name__)

SCHEMA_PATH = Path(__file__).resolve().parents[2] / "deploy" / "initdb" / "01_schema.sql"

# Колонки таблицы addresses в порядке вставки. Должны совпадать со схемой.
ADDRESS_COLUMNS: tuple[str, ...] = (
    "object_id", "object_guid", "change_id", "level", "level_order", "name",
    "name_norm", "name_prefix", "type_name", "type_short", "is_actual",
    "is_active", "postal_code", "region_code", "region_guid", "region_name",
    "region_type", "region_kladr", "area_guid", "area_name", "area_type",
    "city_guid", "city_name", "city_type", "city_kladr", "settlement_guid",
    "settlement_name", "settlement_type", "street_guid", "street_name",
    "street_type", "street_kladr", "house_type", "house_number", "house_parts",
    "kladr_code", "oktmo", "okato", "okved", "path", "search_doc",
    "search_doc_norm", "ts",
)


def dsn_from_env(default: str = "postgresql://suggest:suggest@localhost:5432/suggest") -> str:
    """DSN из окружения (``POSTGRES_DSN``), с разумным значением по умолчанию."""
    return os.environ.get("POSTGRES_DSN", default)


async def default_init_connection(conn: asyncpg.Connection) -> None:
    """Читать ``jsonb`` как ``dict``, записывать строкой JSON.

    Энкодер обязан пропускать **строку как есть**: штатный кодек asyncpg для
    ``json`` сериализует аргумент повторно, и в колонке оказывается
    ``jsonb``-строка (``"{\"block\":\"1\"}"``) вместо объекта — тогда
    фильтр ``house_parts->>'block'`` не находит ничего.
    """
    await conn.set_type_codec(
        "jsonb",
        schema="pg_catalog",
        format="text",
        encoder=lambda value: value if isinstance(value, str) else json.dumps(value, ensure_ascii=False),
        decoder=json.loads,
    )


async def create_pool(
    dsn: str | None = None,
    *,
    min_size: int = 2,
    max_size: int = 10,
    command_timeout: float = 5.0,
    init: Any = default_init_connection,
) -> asyncpg.Pool:
    """Создать пул соединений с настройками под 2-ядерную коробку."""
    return await asyncpg.create_pool(
        dsn or dsn_from_env(),
        min_size=min_size,
        max_size=max_size,
        command_timeout=command_timeout,
        init=init,
        server_settings={
            # Быстрый старт соединения и меньше работы на планирование.
            "application_name": "api-suggest",
            "jit": "off",
            "random_page_cost": "1.1",       # SSD
            "effective_cache_size": "1GB",
            "work_mem": "16MB",
            "statement_timeout": "5000",
        },
    )


async def apply_schema(pool: asyncpg.Pool, path: Path | None = None) -> None:
    """Создать расширения, типы, таблицы и индексы (идемпотентно)."""
    sql = (path or SCHEMA_PATH).read_text(encoding="utf-8")
    async with pool.acquire() as conn:
        await conn.execute(sql)


async def upsert_addresses(
    pool: asyncpg.Pool, rows: Sequence[Any], *, batch_size: int = 5000
) -> int:
    """Залить строки в ``addresses`` батчами с upsert по ``object_guid``.

    ``rows`` — объекты с атрибутами из ``ADDRESS_COLUMNS`` (см. ``etl.demo_data.Row``
    и ``etl.gar_loader.AddressRecord``). Возвращает число обработанных строк.
    """
    total = 0
    update_columns = [
        col for col in ADDRESS_COLUMNS if col not in {"object_guid", "ts"}
    ]
    set_clause = ", ".join(f"{col} = EXCLUDED.{col}" for col in update_columns)
    set_clause += ", updated_at = now(), ts = to_tsvector('russian', EXCLUDED.search_doc_norm)"
    placeholders = ", ".join(f"${i}" for i in range(1, len(ADDRESS_COLUMNS) + 1))
    sql = f"""
        INSERT INTO addresses ({', '.join(ADDRESS_COLUMNS)})
        VALUES ({placeholders})
        ON CONFLICT (object_guid) DO UPDATE SET {set_clause}
    """

    async with pool.acquire() as conn:
        for start in range(0, len(rows), batch_size):
            chunk = rows[start : start + batch_size]
            payload = [_row_values(row) for row in chunk]
            await conn.executemany(sql, payload)
            total += len(chunk)
            if total % (batch_size * 4) == 0:
                logger.info("Загружено строк: %d", total)
    return total


_LEVEL_ORDER = {
    "region": 1, "area": 3, "city": 4, "settlement": 5,
    "planning": 6, "street": 7, "house": 8,
}


def _field(row: Any, name: str) -> Any:
    """Прочитать поле строки: у объекта — атрибут, у словаря — ключ."""
    if isinstance(row, Mapping):
        return row.get(name)
    return getattr(row, name, None)


def _row_values(row: Any) -> tuple[Any, ...]:
    """Преобразовать строку (dataclass или dict) в кортеж по порядку колонок."""
    values: list[Any] = []
    for column in ADDRESS_COLUMNS:
        if column == "level_order":
            value = _field(row, "level_order")
            if value is None:
                value = _LEVEL_ORDER[str(_field(row, "level"))]
        elif column == "ts":
            value = _field(row, "search_doc_norm") or ""
        elif column == "change_id":
            value = _field(row, "change_id") or 0
        elif column == "house_parts":
            # jsonb передаётся строкой JSON — так asyncpg не требует кодеков.
            value = json.dumps(_field(row, "house_parts") or {}, ensure_ascii=False)
        else:
            value = _field(row, column)
        values.append(value)
    return tuple(values)


async def count_addresses(pool: asyncpg.Pool) -> dict[str, int]:
    """Счётчики по уровням — используется в health-check и логах ETL."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT level::text AS level, count(*) AS n FROM addresses GROUP BY level"
        )
    result = {row["level"]: int(row["n"]) for row in rows}
    result["total"] = sum(result.values())
    return result


async def load_synonyms(pool: asyncpg.Pool, mapping: dict[str, str]) -> int:
    """Синхронизировать таблицу ``synonyms`` со словарём из файла."""
    if not mapping:
        return 0
    payload = [(alias, canonical) for alias, canonical in mapping.items()]
    async with pool.acquire() as conn:
        await conn.execute("TRUNCATE synonyms")
        await conn.executemany(
            "INSERT INTO synonyms (alias, canonical) VALUES ($1, $2) "
            "ON CONFLICT (alias) DO UPDATE SET canonical = EXCLUDED.canonical",
            payload,
        )
    return len(payload)


async def run_in_thread(func, *args, **kwargs):
    """Выполнить блокирующую функцию в пуле потоков (ETL/тяжёлый парсинг)."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, lambda: func(*args, **kwargs))


def batched(iterable: Iterable[Any], size: int) -> Iterable[list[Any]]:
    """Разбить поток на списки по ``size`` (без загрузки всего в память)."""
    batch: list[Any] = []
    for item in iterable:
        batch.append(item)
        if len(batch) >= size:
            yield batch
            batch = []
    if batch:
        yield batch
