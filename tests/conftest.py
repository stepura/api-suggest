"""Общие фикстуры тестов.

Тесты идут против **настоящего PostgreSQL** с теми же расширениями, что и в
боевой коробке (``pg_trgm``, ``fuzzystrmatch``). Это принципиально: проверять
подсказки на моках SQL бессмысленно — вся логика ранжирования живёт в SQL.

База для тестов берётся из ``TEST_POSTGRES_DSN``; если переменная не задана,
поднимается встроенный PostgreSQL через ``pgserver`` (используется в CI), а
если и он недоступен — тесты, требующие БД, пропускаются с внятным сообщением.

Что делает фикстура ``loaded_db``:
1. создаёт пул и применяет схему (``deploy/initdb/01_schema.sql``);
2. заливает демо-набор (``etl.demo_data``) — те же данные, что видит клиент;
3. чистит таблицу после теста.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import AsyncIterator

import pytest

ROOT = Path(__file__).resolve().parents[1]
for path in (str(ROOT), str(ROOT / "shared"), str(ROOT / "api")):
    if path not in sys.path:
        sys.path.insert(0, path)

os.environ.setdefault("API_KEY", "test-key")
os.environ.setdefault("PYTHONPATH", f"{ROOT}:{ROOT / 'shared'}")


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "db: тест требует PostgreSQL")


# ---------------------------------------------------------------------------
# Встроенный PostgreSQL для локального прогона
# ---------------------------------------------------------------------------
@pytest.fixture(scope="session")
def postgres_dsn() -> str:
    """DSN тестовой базы: внешняя (``TEST_POSTGRES_DSN``) или встроенная."""
    external = os.environ.get("TEST_POSTGRES_DSN")
    if external:
        return external
    try:
        import pgserver  # type: ignore[import-not-found]
    except ImportError:  # pragma: no cover - в CI есть pgserver
        pytest.skip(
            "Нет PostgreSQL: задайте TEST_POSTGRES_DSN или установите pgserver "
            "(pip install pgserver)"
        )
    data_dir = Path(os.environ.get("PGDATA_TEST", "/tmp/api_suggest_pgdata"))
    server = pgserver.get_server(str(data_dir), cleanup_mode=None)
    server.psql("SELECT 1", timeout=10)
    return server.get_uri()


@pytest.fixture(scope="session")
async def pool(postgres_dsn: str):
    """Пул соединений к тестовой базе со схемой и демо-данными."""
    import asyncpg

    from addrkit.db import apply_schema, default_init_connection
    from etl.demo_data import iter_rows

    try:
        connection = await asyncpg.create_pool(
            postgres_dsn, min_size=1, max_size=4, init=default_init_connection
        )
    except Exception as exc:  # pragma: no cover
        pytest.skip(f"PostgreSQL недоступен: {exc}")

    async with connection.acquire() as conn:
        await conn.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
        await conn.execute("CREATE EXTENSION IF NOT EXISTS fuzzystrmatch")
    await apply_schema(connection)

    rows = list(iter_rows(["77", "78", "50"]))
    async with connection.acquire() as conn:
        await conn.execute("TRUNCATE addresses")
        await conn.executemany(
            "INSERT INTO addresses (object_id, object_guid, level, level_order, name, "
            "name_norm, name_prefix, type_name, type_short, is_actual, is_active, "
            "postal_code, region_code, region_guid, region_name, region_type, "
            "region_kladr, city_guid, city_name, city_type, city_kladr, street_guid, "
            "street_name, street_type, street_kladr, house_type, house_number, "
            "house_parts, kladr_code, path, search_doc, search_doc_norm, ts) VALUES "
            "($1,$2,$3::address_level,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,"
            "$17,$18,$19,$20,$21,$22,$23,$24,$25,$26,$27,($28::jsonb),$29,$30,$31,$32,"
            "to_tsvector('russian', $32))",
            [
                [
                    row.object_id, row.object_guid, row.level, row.level_order, row.name,
                    row.name_norm, row.name_prefix, row.type_name, row.type_short,
                    row.is_actual, row.is_active, row.postal_code, row.region_code,
                    row.region_guid, row.region_name, row.region_type, row.region_kladr,
                    row.city_guid, row.city_name, row.city_type, row.city_kladr,
                    row.street_guid, row.street_name, row.street_type, row.street_kladr,
                    row.house_type, row.house_number,
                    # jsonb: строка JSON; явный CAST в SQL-запросе гарантирует,
                    # что PG разберёт её как объект, а не как jsonb-строку.
                    __import__("json").dumps(row.house_parts, ensure_ascii=False),
                    row.kladr_code, row.path, row.search_doc, row.search_doc_norm,
                ]
                for row in rows
            ],
        )
        await conn.execute("ANALYZE addresses")
        # Дома-корпуса должны быть настоящими объектами jsonb, а не строками.
        bad = await conn.fetchval(
            "SELECT count(*) FROM addresses WHERE level = 'house' "
            "AND jsonb_typeof(house_parts) <> 'object'"
        )
        assert not bad, f"house_parts записан не как jsonb-объект: {bad} строк"
    try:
        yield connection
    finally:
        await connection.close()


@pytest.fixture()
async def search(pool):
    """Поисковый движок поверх тестовой базы."""
    from api.app.search.query import AddressSearch

    return AddressSearch(pool)


@pytest.fixture()
async def http(pool):
    """HTTP-клиент к приложению с поднятыми зависимостями (без сети)."""
    from httpx import ASGITransport, AsyncClient

    from api.app.cache import MemoryCache
    from api.app.main import app
    from api.app.search.query import AddressSearch
    from api.app.security import ApiKeyAuth

    app.state.pool = pool
    app.state.search = AddressSearch(pool)
    app.state.cache = MemoryCache(max_items=1000, default_ttl=60)
    # Зависимость get_auth читает request.app.state.auth, поэтому подменяем
    # именно состояние приложения, а не зависимость.
    app.state.auth = ApiKeyAuth({"test-key"})
    app.state.settings = type(
        "S",
        (),
        {
            "pool_max_size": 4,
            "api_keys": {"test-key"},
            "suggest_max_count": 20,
            "cache_ttl_seconds": 60,
        },
    )()
    app.state.started_at = __import__("time").monotonic()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as http_client:
        yield http_client
