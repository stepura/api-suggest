"""Инкрементальное применение дельт ГАР.

ФИАС публикует дельты ежедневно: ``AS_DEL_ADDR_OBJ_*.XML``,
``AS_DEL_HOUSES_*.XML`` и ``AS_DEL_HIERARCHY_*.XML``. В дельте объект приходит
целиком (новое состояние), а признак удаления — ``ISACTUAL=0``/``ISACTIVE=0``.
Никаких «DELETE» в ГАР нет: история сохраняется, а поиск фильтрует по
``is_actual``.

Алгоритм (идемпотентен, можно запускать повторно):

1. прочитать все ``AS_DEL_ADDR_OBJ_*`` и ``AS_DEL_HOUSES_*`` в каталоге;
2. определить версию дельты (максимальная в имени файла);
3. сверить с ``etl_runs`` — уже применённые версии пропускаются;
4. обновить строки по ``object_guid`` (upsert);
5. записать итог в ``etl_runs``.

Сервис ``updater`` вызывает этот модуль раз в сутки через cron.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path

from addrkit.db import apply_schema, create_pool, dsn_from_env

from .gar_loader import (
    _int,
    build_address_row,
    find_file,
    iter_xml,
    load_house_types,
    load_types,
    ObjectContext,
    parse_addr_object,
    parse_house,
    read_hierarchy,
)

logger = logging.getLogger("etl.delta")

DELTA_CACHE_DIR = Path(os.environ.get("GAR_CACHE_DIR", "/data/gar")) / "delta"
_DELTA_RE = re.compile(r"_(\d{8})\.xml$", re.IGNORECASE)


@dataclass(slots=True)
class DeltaFile:
    """Один файл дельты с версией."""

    path: Path
    version: str
    kind: str            # addr_obj | houses | hierarchy


def discover_deltas(directory: Path) -> list[DeltaFile]:
    """Найти файлы дельт и отсортировать по версии."""
    found: list[DeltaFile] = []
    if not directory.exists():
        return found
    for path in sorted(directory.rglob("*")):
        if not path.is_file() or path.suffix.lower() != ".xml":
            continue
        name = path.name.upper()
        if "AS_DEL_" not in name:
            continue
        match = _DELTA_RE.search(path.name)
        version = match.group(1) if match else "0"
        if "ADDR_OBJ" in name:
            kind = "addr_obj"
        elif "HOUSES" in name:
            kind = "houses"
        elif "HIERARCHY" in name:
            kind = "hierarchy"
        else:
            continue
        found.append(DeltaFile(path=path, version=version, kind=kind))
    found.sort(key=lambda item: (item.version, item.kind))
    return found


async def apply_delta(
    region_code: str | None = None,
    gar_dir: Path | None = None,
    *,
    delta_dir: Path | None = None,
    force: bool = False,
) -> int:
    """Применить все новые дельты. Возвращает код выхода."""
    started = time.perf_counter()
    directory = delta_dir or (Path(gar_dir) / "delta" if gar_dir else DELTA_CACHE_DIR)
    deltas = discover_deltas(directory)
    if not deltas:
        logger.info("Дельт не найдено в %s — нечего применять", directory)
        return 0

    pool = await create_pool(dsn_from_env(), min_size=1, max_size=4, command_timeout=600)
    try:
        await apply_schema(pool)
        applied = await _applied_versions(pool)
        latest = deltas[-1].version
        if latest in applied and not force:
            logger.info("Версия дельты %s уже применена — пропуск", latest)
            return 0

        hierarchy = read_hierarchy(_parent_dir(delta_dir or directory))
        house_types = load_house_types(_parent_dir(delta_dir or directory))
        types = load_types(_parent_dir(delta_dir or directory))
        type_names = {key: value[0] for key, value in types.items()}

        run_id = await _start_run(pool, latest, str(directory), region_code)
        total = 0
        for delta in deltas:
            if delta.version <= (max(applied) if applied and not force else "") and not force:
                continue
            count = await _apply_file(
                pool, delta, type_names, house_types, hierarchy, region_code
            )
            total += count
            logger.info("Дельта %s (%s): %d записей", delta.version, delta.kind, count)

        async with pool.acquire() as conn:
            await conn.execute("ANALYZE addresses")
            await conn.execute(
                "UPDATE etl_runs SET status = 'done', finished_at = now(), "
                "rows_loaded = $2, details = $3 WHERE id = $1",
                run_id,
                total,
                __import__("json").dumps({"deltas": len(deltas), "version": latest}),
            )
        logger.info(
            "Дельты применены: %d записей за %.1f c", total, time.perf_counter() - started
        )
        return 0
    except Exception as exc:  # noqa: BLE001 - логируем и возвращаем код ошибки
        logger.exception("Ошибка применения дельт: %s", exc)
        return 1
    finally:
        await pool.close()


def _parent_dir(directory: Path) -> Path:
    """Каталог с полными файлами (дельты обычно лежат в подпапке)."""
    if (directory / "delta").exists():
        return directory
    return directory.parent if directory.name == "delta" else directory


async def _applied_versions(pool) -> list[str]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT DISTINCT version_id FROM etl_runs "
            "WHERE status = 'done' AND version_id IS NOT NULL"
        )
    return sorted(str(row["version_id"]) for row in rows)


async def _start_run(pool, version: str, source: str, region: str | None) -> int:
    async with pool.acquire() as conn:
        return int(
            await conn.fetchval(
                "INSERT INTO etl_runs (version_id, source_file, region_code) "
                "VALUES ($1, $2, $3) RETURNING id",
                version,
                source,
                region,
            )
        )


async def _apply_file(
    pool,
    delta: DeltaFile,
    type_names: dict[str, str],
    house_types: dict[str, str],
    hierarchy,
    region_code: str | None,
) -> int:
    """Применить один файл дельты батчами."""
    from addrkit.db import upsert_addresses

    batch: list[dict] = []
    count = 0
    if delta.kind == "hierarchy":
        # Иерархия в дельте меняется редко; пересобираем родительские поля
        # для затронутых объектов отдельным проходом.
        for element in iter_xml(delta.path, "ITEM"):
            child = _int(_text_attr(element, "OBJECTID"))
            parent = _int(_text_attr(element, "PARENTOBJID"))
            if child and parent:
                hierarchy.add(child, parent)
        return 0

    tag = "OBJECT" if delta.kind == "addr_obj" else "HOUSE"
    for element in iter_xml(delta.path, tag):
        if delta.kind == "addr_obj":
            obj = parse_addr_object(element, type_names)
            if obj is None:
                continue
            hierarchy.declare_region(obj.object_id, obj.region_code)
            if region_code and obj.region_code and obj.region_code != region_code.zfill(2):
                continue
            context = _context_from_row(await _fetch_context(pool, obj.object_guid))
            batch.append(build_address_row(obj, context, level=obj.level.name.lower()))
        else:
            house = parse_house(element, house_types)
            if house is None:
                continue
            context = _context_from_row(await _fetch_context(pool, house.parent_guid, by_street=True))
            if region_code and context.region_code and context.region_code != region_code.zfill(2):
                continue
            batch.append(build_address_row(house, context, level="house"))
        count += 1
        if len(batch) >= 5000:
            await upsert_addresses(pool, batch)
            batch = []
    if batch:
        await upsert_addresses(pool, batch)
    return count


def _text_attr(element, name: str) -> str | None:
    value = element.get(name)
    return value.strip() if value is not None else None


async def _fetch_context(pool, guid: str | None, *, by_street: bool = False) -> dict | None:
    """Взять контекст (родителей) существующей строки из БД."""
    if not guid:
        return None
    column = "street_guid" if by_street else "object_guid"
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            f"SELECT region_code, region_guid, region_name, region_type, region_kladr, "
            f"area_guid, area_name, area_type, city_guid, city_name, city_type, "
            f"settlement_guid, settlement_name, settlement_type, street_guid, "
            f"street_name, street_type, level FROM addresses WHERE {column} = $1 LIMIT 1",
            guid.lower(),
        )
    return dict(row) if row else None


def _context_from_row(row: dict | None) -> ObjectContext:
    """Преобразовать строку БД в ``ObjectContext``."""
    if not row:
        return ObjectContext()
    context = ObjectContext()
    for field in (
        "region_code", "region_guid", "region_name", "region_type", "region_kladr",
        "area_guid", "area_name", "area_type", "city_guid", "city_name", "city_type",
        "settlement_guid", "settlement_name", "settlement_type", "street_guid",
        "street_name", "street_type",
    ):
        value = row.get(field)
        if value is not None:
            setattr(context, field, str(value) if not isinstance(value, str) else value)
    if row.get("level") == "region":
        context.region_guid = str(row.get("object_guid")) if row.get("object_guid") else context.region_guid
    return context


def main(argv: list[str] | None = None) -> int:
    """CLI: ``python -m etl.delta [--region 77] [--dir /data/gar/delta]``."""
    import argparse

    parser = argparse.ArgumentParser(prog="etl.delta", description="Применить дельты ГАР")
    parser.add_argument("--region", default=os.environ.get("GAR_REGION") or None)
    parser.add_argument("--dir", type=Path, default=None, dest="delta_dir")
    parser.add_argument("--force", action="store_true", help="применить повторно")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    return asyncio.run(apply_delta(args.region, None, delta_dir=args.delta_dir, force=args.force))


if __name__ == "__main__":
    import sys

    sys.exit(main())
