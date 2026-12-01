"""CLI загрузки данных в PostgreSQL.

Два источника:

* ``python -m etl.load demo`` — детерминированный демо-набор (Москва, СПб,
  Московская и Ленинградская области) для тестов, CI и знакомства с сервисом;
* ``python -m etl.load gar`` — настоящий ГАР с fias.nalog.ru (см. ``etl.gar_loader``).

Оба пути пишут одну и ту же схему, поэтому поиск и API не знают, откуда данные.

Примеры::

    python -m etl.load demo --regions 77,78
    python -m etl.load gar --region 77 --gar-dir /data/gar
    python -m etl.load gar --auto-download --region 77
    python -m etl.load synonyms
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
import time
from pathlib import Path

from addrkit.db import (
    apply_schema,
    count_addresses,
    create_pool,
    dsn_from_env,
    load_synonyms,
    upsert_addresses,
)
from addrkit.text.normalize import load_synonyms as load_synonyms_file

logger = logging.getLogger("etl.load")

SYNONYMS_PATH = Path(os.environ.get("SYNONYMS_PATH", "synonyms.txt"))


async def load_demo(regions: list[str]) -> int:
    """Залить демо-набор в чистую таблицу ``addresses``."""
    from etl.demo_data import iter_rows

    pool = await create_pool(dsn_from_env(), min_size=1, max_size=4, command_timeout=600)
    try:
        await apply_schema(pool)
        async with pool.acquire() as conn:
            await conn.execute("TRUNCATE addresses")
        started = time.perf_counter()
        batch: list = []
        total = 0
        for row in iter_rows(regions):
            batch.append(row)
            if len(batch) >= 5000:
                total += await upsert_addresses(pool, batch)
                batch = []
        if batch:
            total += await upsert_addresses(pool, batch)
        elapsed = time.perf_counter() - started
        logger.info("Демо-данные загружены: %d строк за %.1f c", total, elapsed)
        stats = await count_addresses(pool)
        logger.info("Итог по уровням: %s", stats)
        return 0
    finally:
        await pool.close()


async def load_synonyms_cmd() -> int:
    """Перезалить таблицу синонимов из synonyms.txt."""
    mapping = load_synonyms_file(str(SYNONYMS_PATH))
    pool = await create_pool(dsn_from_env(), min_size=1, max_size=2)
    try:
        await apply_schema(pool)
        count = await load_synonyms(pool, mapping)
        logger.info("Синонимы загружены: %d записей", count)
        return 0
    finally:
        await pool.close()


async def load_gar(
    region: str | None,
    gar_dir: Path | None,
    auto_download: bool,
    database: str | None = None,
    truncate: bool = True,
) -> int:
    """Загрузить ГАР (делегирует в ``etl.gar_loader``)."""
    from etl.gar_loader import GarLoadOptions, load_gar as run_gar

    options = GarLoadOptions(
        region_code=region,
        gar_dir=gar_dir,
        auto_download=auto_download,
        database=database,
        truncate=truncate,
    )
    return await run_gar(options)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="etl.load",
        description="Загрузка адресных данных в PostgreSQL для api-suggest",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="подробный лог")
    sub = parser.add_subparsers(dest="command", required=True)

    demo = sub.add_parser("demo", help="загрузить демонстрационный набор")
    demo.add_argument(
        "--regions",
        default=os.environ.get("GAR_REGION", "77,78"),
        help="коды субъектов через запятую (по умолчанию из GAR_REGION)",
    )

    gar = sub.add_parser("gar", help="загрузить настоящий ГАР")
    gar.add_argument("--region", default=os.environ.get("GAR_REGION") or None,
                     help="код субъекта РФ, например 77 (иначе — вся РФ)")
    gar.add_argument("--gar-dir", type=Path, default=None,
                     help="каталог с XML ГАР (если не указан — кеш по умолчанию)")
    gar.add_argument("--auto-download", action="store_true",
                     help="скачать архивы с fias.nalog.ru")
    gar.add_argument("--database", default=None, help="файл БД ГАР (DB_GAR.xml)")
    gar.add_argument("--no-truncate", action="store_false", dest="truncate",
                     help="не очищать таблицу перед загрузкой")

    sub.add_parser("synonyms", help="перезалить словарь синонимов")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    if args.command == "demo":
        regions = [code.strip() for code in args.regions.split(",") if code.strip()]
        return asyncio.run(load_demo(regions))
    if args.command == "gar":
        return asyncio.run(
            load_gar(args.region, args.gar_dir, args.auto_download, args.database, args.truncate)
        )
    if args.command == "synonyms":
        return asyncio.run(load_synonyms_cmd())
    return 1


if __name__ == "__main__":
    sys.exit(main())
