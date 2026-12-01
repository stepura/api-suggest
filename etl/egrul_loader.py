"""Загрузчик ЕГРЮЛ для ``/suggest/party`` (опциональный модуль).

Источник — выгрузка ФНС ``EGRUL`` (``egrul.csv`` / ``egrul.json``): открытые
данные о юрлицах (ИНН, ОГРН, КПП, наименования, адрес, ОКВЭД, руководитель).
Файлы берутся с data.nalog.ru и передаются в контейнер как есть — в офлайн-
контуре их приносят на носителе.

Поддерживаются два формата:

* **CSV** — по одному юрлицу в строке, заголовок с русскими или латинскими
  именами полей (ФНС меняет их от выгрузки к выгрузке, поэтому заголовки
  нормализуются);
* **JSON Lines** — объект на строку (структура выгрузки ЕГРЮЛ 2023+).

Загрузка потоковая и идемпотентная: upsert по ``(inn, kpp)``.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import io
import json
import logging
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from addrkit.db import apply_schema, create_pool, dsn_from_env
from addrkit.text.normalize import normalize

logger = logging.getLogger("etl.egrul")

BATCH_SIZE = 5000

# Нормализация заголовков CSV: у ФНС поля называются по-разному.
FIELD_ALIASES: dict[str, tuple[str, ...]] = {
    "inn": ("инн", "inn", "инн юл", "inn_ul"),
    "ogrn": ("огрн", "ogrn"),
    "kpp": ("кпп", "kpp"),
    "name_full": (
        "наименованиеполное", "наименование полное", "наименование_полное",
        "name_full", "full_name", "наименование",
    ),
    "name_short": ("наименованиесокращенное", "наименование сокращенное", "name_short"),
    "status": ("статус", "status", "состояние"),
    "management_name": ("руководитель", "фиомсп", "management_name", "фио"),
    "management_post": ("должность", "должностьмсп", "management_post"),
    "okved": ("оквэд", "okved", "оквэд основной"),
    "okved_type": ("оквэдтип", "okved_type"),
    "address": ("адрес", "address", "адрес место нахождения", "адресмсп"),
    "region_code": ("кодрегиона", "region_code", "регион"),
    "branch_type": ("филиал", "branch_type", "тип"),
}


@dataclass(slots=True)
class Party:
    """Юрлицо в терминах таблицы ``parties``."""

    inn: str
    kpp: str | None
    ogrn: str | None
    name_full: str
    name_short: str | None
    management_name: str | None
    management_post: str | None
    okved: str | None
    okved_type: str | None
    address_value: str | None
    region_code: str | None
    status: str
    branch_type: str

    @property
    def name_norm(self) -> str:
        return normalize(_strip_opf(self.name_short or self.name_full)).search

    @property
    def name_prefix(self) -> str:
        return self.name_norm


# ОПФ, которые пользователи не пишут в поиске: «сбербанк» вместо «ПАО Сбербанк».
_OPF = (
    "ооо", "оао", "зао", "пао", "ао", "нао", "ип", "нко", "анк", "фгуп", "гуп",
    "муп", "ано", "нп", "пко", "тсж", "тсн", "снт", "днп", "гбу", "гку", "фгу",
    "общество с ограниченной ответственностью",
    "публичное акционерное общество",
    "закрытое акционерное общество",
    "открытое акционерное общество",
    "акционерное общество",
    "некоммерческая организация",
    "унитарное предприятие",
)


def _strip_opf(name: str) -> str:
    lowered = name.strip().lower()
    for opf in _OPF:
        if lowered.startswith(opf + " "):
            return name.strip()[len(opf) :].strip()
    return name


def _normalize_header(value: str) -> str:
    return " ".join(value.strip().lower().replace("ё", "е").split())


def _map_row(raw: dict[str, Any]) -> Party | None:
    """Преобразовать строку выгрузки в ``Party`` (или None, если мусор)."""
    normalized: dict[str, Any] = {}
    for key, value in raw.items():
        normalized[_normalize_header(str(key)).replace("_", " ")] = value

    def pick(field: str) -> str | None:
        for alias in FIELD_ALIASES[field]:
            value = normalized.get(_normalize_header(alias).replace("_", " "))
            if value not in (None, ""):
                return str(value).strip()
        return None

    inn = pick("inn")
    name = pick("name_full") or pick("name_short")
    if not inn or not name:
        return None

    status_raw = (pick("status") or "ACTIVE").upper()
    if "ЛИКВИД" in status_raw and "ПРОЦЕСС" not in status_raw:
        status = "LIQUIDATED"
    elif "ЛИКВИД" in status_raw:
        status = "LIQUIDATING"
    elif "НЕДЕЙСТВ" in status_raw:
        status = "LIQUIDATED"
    else:
        status = "ACTIVE"

    address = pick("address")
    region_code = pick("region_code")
    if not region_code and address:
        region_code = _region_from_address(address)

    okved = pick("okved")
    return Party(
        inn=inn,
        kpp=pick("kpp"),
        ogrn=pick("ogrn"),
        name_full=name,
        name_short=pick("name_short"),
        management_name=pick("management_name"),
        management_post=pick("management_post"),
        okved=okved.split()[0] if okved else None,
        okved_type=pick("okved_type"),
        address_value=address,
        region_code=region_code,
        status=status,
        branch_type="BRANCH" if (pick("branch_type") or "").upper() in {"BRANCH", "ФИЛИАЛ"} else "MAIN",
    )


_REGION_HINTS = {
    "москва": "77",
    "санкт-петербург": "78",
    "московская": "50",
    "ленинградская": "47",
    "новосибирская": "54",
    "свердловская": "66",
    "татарстан": "16",
    "краснодарский": "23",
}


def _region_from_address(address: str) -> str | None:
    """Вытащить код региона из текстового адреса."""
    lowered = address.lower()
    for name, code in _REGION_HINTS.items():
        if name in lowered:
            return code
    digits = "".join(ch for ch in address[:40] if ch.isdigit())
    if len(digits) >= 2 and digits[:2] in {f"{n:02d}" for n in range(1, 100)}:
        return digits[:2]
    return None


def iter_parties(path: Path) -> Iterator[Party]:
    """Потоково читать выгрузку ЕГРЮЛ (CSV или JSON Lines)."""
    if path.suffix.lower() in {".json", ".jsonl", ".ndjson"}:
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                line = line.strip().rstrip(",")
                if not line or line in {"[", "]"}:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                party = _map_row(_flatten(record))
                if party:
                    yield party
        return

    with path.open(encoding="utf-8-sig", newline="") as handle:
        # Определяем разделитель по первой строке: ФНС отдаёт и «;», и «,».
        sample = handle.readline()
        handle.seek(0)
        delimiter = ";" if sample.count(";") > sample.count(",") else ","
        reader = csv.DictReader(handle, delimiter=delimiter)
        for raw in reader:
            party = _map_row(raw)
            if party:
                yield party


def _flatten(record: dict[str, Any], prefix: str = "") -> dict[str, Any]:
    """Развернуть вложенный JSON выгрузки ЕГРЮЛ в плоский словарь."""
    flat: dict[str, Any] = {}
    for key, value in record.items():
        name = f"{prefix}{key}" if not prefix else f"{prefix}.{key}"
        if isinstance(value, dict):
            flat.update(_flatten(value, name))
        elif isinstance(value, list):
            continue
        else:
            flat[name] = value
            flat[key] = value
    return flat


async def load_egrul(path: Path, *, truncate: bool = False, batch_size: int = BATCH_SIZE) -> int:
    """Загрузить выгрузку ЕГРЮЛ в таблицу ``parties``."""
    started = time.perf_counter()
    pool = await create_pool(dsn_from_env(), min_size=1, max_size=4, command_timeout=1800)
    sql = """
        INSERT INTO parties (
            inn, ogrn, kpp, name_full, name_short, name_norm, name_prefix,
            branch_type, status, management_name, management_post, okved,
            okved_type, address_value, region_code, updated_at
        ) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15, now())
        ON CONFLICT (inn, kpp) DO UPDATE SET
            ogrn = EXCLUDED.ogrn,
            name_full = EXCLUDED.name_full,
            name_short = EXCLUDED.name_short,
            name_norm = EXCLUDED.name_norm,
            name_prefix = EXCLUDED.name_prefix,
            branch_type = EXCLUDED.branch_type,
            status = EXCLUDED.status,
            management_name = EXCLUDED.management_name,
            management_post = EXCLUDED.management_post,
            okved = EXCLUDED.okved,
            okved_type = EXCLUDED.okved_type,
            address_value = EXCLUDED.address_value,
            region_code = EXCLUDED.region_code,
            updated_at = now()
    """
    total = 0
    try:
        await apply_schema(pool)
        async with pool.acquire() as conn:
            if truncate:
                logger.info("Очистка таблицы parties")
                await conn.execute("TRUNCATE parties")

        batch: list[tuple[Any, ...]] = []

        def flush() -> None:
            nonlocal batch
            if batch:
                payload, batch = batch, []
                return payload
            return []

        async with pool.acquire() as conn:
            for party in iter_parties(path):
                batch.append(
                    (
                        party.inn, party.ogrn, party.kpp, party.name_full,
                        party.name_short, party.name_norm, party.name_prefix,
                        party.branch_type, party.status, party.management_name,
                        party.management_post, party.okved, party.okved_type,
                        party.address_value, party.region_code,
                    )
                )
                if len(batch) >= batch_size:
                    await conn.executemany(sql, flush())
                    total += batch_size
                    logger.info("Загружено компаний: %d", total)
            payload = flush()
            if payload:
                await conn.executemany(sql, payload)
                total += len(payload)
            await conn.execute("ANALYZE parties")
        logger.info(
            "ЕГРЮЛ загружен: %d компаний за %.1f c", total, time.perf_counter() - started
        )
        return total
    finally:
        await pool.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="etl.egrul", description="Загрузка ЕГРЮЛ")
    parser.add_argument("--file", type=Path, required=True, help="CSV или JSONL выгрузки")
    parser.add_argument("--truncate", action="store_true", help="очистить parties перед загрузкой")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    if not args.file.exists():
        logger.error("Файл не найден: %s", args.file)
        return 2
    asyncio.run(load_egrul(args.file, truncate=args.truncate))
    return 0


if __name__ == "__main__":
    sys.exit(main())
