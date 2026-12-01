"""Тесты ETL: потоковый разбор ГАР, загрузка, дельты.

Используется мини-выгрузка ГАР в настоящем формате ФИАС
(``tests/fixtures/make_gar_xml.py``). Проверяется то, что нельзя проверить
иначе: имена и вложенность XML, иерархия, признак удаления в дельтах.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from addrkit.db import apply_schema, default_init_connection
from etl import gar_loader
from tests.fixtures import make_gar_xml

pytestmark = pytest.mark.db


@pytest.fixture(scope="module")
def gar_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Каталог с мини-ГАР, сгенерированный один раз на модуль."""
    target = tmp_path_factory.mktemp("gar")
    return make_gar_xml.make(target)


@pytest.fixture()
async def gar_db(postgres_dsn: str):
    """Пустая схема для ETL-тестов.

    Тесты ETL идут на той же базе, что и тесты поиска, поэтому данные
    снимаются «снимком» и восстанавливаются после теста: иначе загруженный
    ГАР-фикстур (14 строк) перетёр бы демо-набор для других тестов.
    """
    import asyncpg

    pool = await asyncpg.create_pool(
        postgres_dsn, min_size=1, max_size=4, init=default_init_connection
    )
    await apply_schema(pool)
    async with pool.acquire() as conn:
        await conn.execute(
            "CREATE TEMP TABLE IF NOT EXISTS _addresses_backup AS SELECT * FROM addresses"
        )
        await conn.execute("TRUNCATE addresses")
        await conn.execute("TRUNCATE etl_runs")
        await conn.execute("TRUNCATE addr_obj_types")
    yield pool
    async with pool.acquire() as conn:
        await conn.execute("TRUNCATE addresses")
        await conn.execute("INSERT INTO addresses SELECT * FROM _addresses_backup")
        await conn.execute("DROP TABLE _addresses_backup")
    await pool.close()


def test_streaming_parser_reads_namespaced_xml(gar_dir: Path) -> None:
    """iterparse находит OBJECT в файле с xmlns (как в настоящем ГАР)."""
    path = gar_loader.find_file(gar_dir, "addr_obj")
    assert path is not None
    types = gar_loader.load_types(gar_dir)
    type_names = {code: value[0] for code, value in types.items()}
    objects = [
        gar_loader.parse_addr_object(element, type_names)
        for element in gar_loader.iter_xml(path, "OBJECT")
    ]
    parsed = [obj for obj in objects if obj is not None]
    assert len(parsed) == 14
    first = parsed[0]
    assert first.name == "Москва"
    assert first.region_code == "77"
    assert first.level.name == "REGION"


def test_find_file_prefers_exact_prefix(gar_dir: Path) -> None:
    """`AS_ADDR_OBJ_` не должен поймать `AS_ADDR_OBJ_TYPES_`."""
    assert gar_loader.find_file(gar_dir, "addr_obj").name.startswith("AS_ADDR_OBJ_2")
    assert "TYPES" not in gar_loader.find_file(gar_dir, "addr_obj").name


def test_hierarchy_chain(gar_dir: Path) -> None:
    """Иерархия связывает улицу через город с регионом."""
    index = gar_loader.read_hierarchy(gar_dir)
    types = gar_loader.load_types(gar_dir)
    path = gar_loader.find_file(gar_dir, "addr_obj")
    type_names = {code: value[0] for code, value in types.items()}
    streets = [
        gar_loader.parse_addr_object(obj, type_names)
        for obj in gar_loader.iter_xml(path, "OBJECT")
    ]
    tverskaya = next(obj for obj in streets if obj and obj.name == "Тверская")
    assert index.chain(tverskaya.object_id)[-1] == 1     # OBJECTID региона


async def test_loader_filters_region(gar_db, gar_dir: Path) -> None:
    """--region 77 загружает только Москву (без Петербурга)."""
    options = gar_loader.GarLoadOptions(region_code="77", gar_dir=gar_dir)
    monkey_target = gar_loader.dsn_from_env
    gar_loader.dsn_from_env = lambda default=None: _dsn(gar_db)
    try:
        code = await gar_loader.load_gar(options)
    finally:
        gar_loader.dsn_from_env = monkey_target
    assert code == 0
    async with gar_db.acquire() as conn:
        codes = await conn.fetch("SELECT DISTINCT region_code FROM addresses")
        levels = await conn.fetch("SELECT level::text AS l, count(*) AS n FROM addresses GROUP BY 1")
    assert {row["region_code"] for row in codes} == {"77"}
    by_level = {row["l"]: int(row["n"]) for row in levels}
    assert by_level["region"] == 1
    assert by_level["city"] >= 1
    assert by_level["street"] >= 3
    assert by_level["house"] >= 5


async def test_loaded_rows_are_searchable(gar_db, gar_dir: Path) -> None:
    """Данные после загрузки ГАР сразу ищутся (без ручной переиндексации)."""
    from addrkit.parse import parse_query
    from api.app.search.query import AddressSearch, Filters

    gar_loader.dsn_from_env = lambda default=None: _dsn(gar_db)
    await gar_loader.load_gar(gar_loader.GarLoadOptions(region_code="77", gar_dir=gar_dir))

    search = AddressSearch(gar_db)
    candidates, _ = await search.suggest(parse_query("москва тверская 1"), Filters(), count=5)
    assert candidates
    assert candidates[0].row["path"] == "г Москва, улица Тверская, д 1"


async def test_delta_renames_and_deactivates(gar_db, gar_dir: Path) -> None:
    """Дельта переименовывает улицу и снимает дом с актуальности."""
    gar_loader.dsn_from_env = lambda default=None: _dsn(gar_db)
    await gar_loader.load_gar(gar_loader.GarLoadOptions(region_code="77", gar_dir=gar_dir))

    from etl.delta import apply_delta

    code = await apply_delta("77", gar_dir, delta_dir=gar_dir, force=True)
    assert code == 0
    async with gar_db.acquire() as conn:
        renamed = await conn.fetchval(
            "SELECT path FROM addresses WHERE object_guid = $1", _guid("street", "arbat")
        )
        removed = await conn.fetchrow(
            "SELECT is_actual FROM addresses WHERE object_guid = $1",
            _guid("house", "tverskaya", "12"),
        )
        run = await conn.fetchrow(
            "SELECT status, rows_loaded FROM etl_runs ORDER BY id DESC LIMIT 1"
        )
    assert renamed == "г Москва, улица Новый Арбат"
    assert removed is not None and removed["is_actual"] is False
    assert run["status"] == "done"


def test_delta_discovery(gar_dir: Path) -> None:
    """Файлы дельт распознаются и сортируются по версии."""
    from etl.delta import discover_deltas

    deltas = discover_deltas(gar_dir)
    kinds = {delta.kind for delta in deltas}
    assert {"addr_obj", "houses"} <= kinds
    assert all(delta.version == "20240101" for delta in deltas)


def _dsn(_pool=None) -> str:
    """DSN тестовой базы — чтобы загрузчик писал именно в неё."""
    import os

    return os.environ["TEST_POSTGRES_DSN"]


def _guid(*parts: str) -> str:
    import uuid

    namespace = uuid.UUID("2f1c9a4e-3b1e-4c6f-9c1b-8a1e2b3c4d5e")
    return str(uuid.uuid5(namespace, "|".join(parts))).lower()
