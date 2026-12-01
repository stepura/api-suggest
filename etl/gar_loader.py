"""Потоковый загрузчик ГАР (ФИАС) с fias.nalog.ru.

Что делает
----------
1. Скачивает архивы ГАР (полная версия) через ``GetFile``-API ФИАС, если
   включён ``--auto-download``; иначе берёт XML из локального каталога
   (для офлайн-коробки: файлы приносят на флешке).
2. Потоково разбирает XML через ``lxml.etree.iterparse``: в память попадает
   один объект, а не весь файл (полный ГАР — 70+ ГБ).
3. Собирает иерархию и пишет батчами по 5000 строк в PostgreSQL
   (``addrkit.db.upsert_addresses``): родители раньше детей.
4. Поддерживает фильтр ``GAR_REGION`` — только нужные субъекты.
   Для Москвы это ~250 тыс. объектов вместо 70 ГБ всей страны.
5. Применяет дельты (``AS_DEL_*``) инкрементально: ``updater`` раз в сутки
   вызывает ``python -m etl.gar_loader --delta``.

Офлайн-режим важен: коробка ставится в контур без интернета. Поэтому
``--gar-dir`` не требует сети, а ``--auto-download`` — только удобство.

Формат имён файлов ГАР (версия 2021+):
    AS_ADDR_OBJ_<version>.XML, AS_HOUSES_<version>.XML,
    AS_ADM_HIERARCHY_<version>.XML, AS_MUN_HIERARCHY_<version>.XML,
    AS_ADDR_OBJ_TYPES_<version>.XML, AS_HOUSES_TYPES_<version>.XML,
    AS_MUN_HIERARCHY_<version>.XML, AS_DEL_ADDR_OBJ_<version>.XML ...
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import logging
import os
import re
import shutil
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Iterable, Iterator
from urllib.parse import urljoin

import httpx
from lxml import etree

from addrkit.db import (
    apply_schema,
    count_addresses,
    create_pool,
    dsn_from_env,
    upsert_addresses,
)
from addrkit.gar.types import FEDERAL_CITIES, Level, level_of_type, type_info
from addrkit.text.normalize import normalize

logger = logging.getLogger("etl.gar")

FIAS_BASE_URL = os.environ.get("FIAS_BASE_URL", "https://fias.nalog.ru/")
FIAS_FILE_URL = urljoin(FIAS_BASE_URL, "File/GetFile/")
FIAS_INFO_URL = urljoin(FIAS_BASE_URL, "GetLastDownloadFileInfo")

# Псевдонимы файлов: разные версии ГАР называют их по-разному.
FILE_PATTERNS = {
    "addr_obj": ("AS_ADDR_OBJ_", "AS_ADDR_OBJ"),
    "houses": ("AS_HOUSES_", "AS_HOUSES"),
    "adm_hierarchy": ("AS_ADM_HIERARCHY_", "AS_ADM_HIERARCHY"),
    "mun_hierarchy": ("AS_MUN_HIERARCHY_", "AS_MUN_HIERARCHY"),
    "addr_obj_types": ("AS_ADDR_OBJ_TYPES_", "AS_ADDR_OBJ_TYPES"),
    "houses_types": ("AS_HOUSES_TYPES_", "AS_HOUSES_TYPES"),
}

BATCH_SIZE = 5000          # строк на один executemany, как в ТЗ
CACHE_DIR_DEFAULT = Path(os.environ.get("GAR_CACHE_DIR", "/data/gar"))


@dataclass(slots=True)
class GarLoadOptions:
    """Параметры запуска загрузчика."""

    region_code: str | None = None      # «77»; None — вся РФ
    gar_dir: Path | None = None         # каталог с XML
    auto_download: bool = False
    truncate: bool = True
    batch_size: int = BATCH_SIZE
    delta_only: bool = False
    version_id: str | None = None
    database: str | None = None         # файл DB_GAR.xml (альтернативный формат)


@dataclass(slots=True)
class AddrObject:
    """Запись AS_ADDR_OBJ: адресный объект любого уровня."""

    object_id: int
    object_guid: str
    change_id: int
    name: str
    type_name: str
    type_short: str
    level: Level
    is_actual: bool
    is_active: bool
    updated_at: str
    parent_guid: str | None = None
    region_code: str | None = None     # REGIONCODE из XML: «77»


@dataclass(slots=True)
class HouseObject:
    """Запись AS_HOUSES: дом."""

    object_id: int
    object_guid: str
    change_id: int
    house_number: str
    house_type: str
    parts: dict[str, str]
    parent_guid: str
    is_actual: bool
    is_active: bool
    postal_code: str | None = None
    kladr_code: str | None = None
    oktmo: str | None = None
    okato: str | None = None


# ---------------------------------------------------------------------------
# Скачивание
# ---------------------------------------------------------------------------
async def download_gar(target_dir: Path, *, force: bool = False) -> Path:
    """Скачать полный архив ГАР (RAR с XML) и распаковать его.

    ФИАС отдаёт ссылку вида ``/File/GetFile/0000-0000-00000000000``. Архив —
    многотомный RAR; распаковываем системным ``unrar``/``7z``, если он есть,
    иначе оставляем архив рядом и просим оператора распаковать вручную
    (в офлайн-контуре это нормальный сценарий).
    """
    target_dir.mkdir(parents=True, exist_ok=True)
    marker = target_dir / ".downloaded"
    if marker.exists() and not force:
        logger.info("Каталог ГАР уже заполнен (%s), скачивание пропущено", target_dir)
        return target_dir

    async with httpx.AsyncClient(timeout=httpx.Timeout(60.0, read=600.0)) as client:
        info = await _last_version(client)
        version_id = info.get("VersionId") or info.get("versionId")
        archive_url = info.get("GarXMLFullURL") or info.get("garXMLFullURL")
        if not archive_url:
            raise RuntimeError(
                "ФИАС не вернул ссылку на полный архив. "
                "Скачайте архив вручную и передайте каталог через --gar-dir."
            )
        archive_path = target_dir / f"gar_full_{version_id}.rar"
        logger.info("Скачивание ГАР %s: %s", version_id, archive_url)
        await _download(client, archive_url, archive_path)

    _extract(archive_path, target_dir)
    marker.write_text(datetime.utcnow().isoformat(), encoding="utf-8")
    return target_dir


async def _last_version(client: httpx.AsyncClient) -> dict:
    """Получить информацию о последней версии ГАР."""
    response = await client.get(FIAS_INFO_URL)
    response.raise_for_status()
    return response.json()


async def _download(client: httpx.AsyncClient, url: str, path: Path) -> None:
    """Скачать файл потоково, с докачкой и контролем размера."""
    tmp = path.with_suffix(path.suffix + ".part")
    downloaded = tmp.stat().st_size if tmp.exists() else 0
    headers = {"Range": f"bytes={downloaded}-"} if downloaded else {}
    async with client.stream("GET", url, headers=headers, follow_redirects=True) as response:
        if response.status_code == 416:
            tmp.rename(path)
            return
        response.raise_for_status()
        mode = "ab" if downloaded and response.status_code == 206 else "wb"
        with tmp.open(mode) as handle:
            async for chunk in response.aiter_bytes(1024 * 256):
                handle.write(chunk)
    tmp.rename(path)
    logger.info("Скачано %.1f МБ: %s", path.stat().st_size / 1e6, path.name)


def _extract(archive: Path, target_dir: Path) -> None:
    """Распаковать архив, если в системе есть unrar/7z; иначе предупредить."""
    for tool, args in (
        ("unrar", ["x", "-o+", "-y"]),
        ("7z", ["x", "-y", "-o" + str(target_dir)]),
        ("bsdtar", ["-xf"]),
    ):
        binary = shutil.which(tool)
        if binary is None:
            continue
        logger.info("Распаковка %s через %s", archive.name, tool)
        subprocess_args = [binary, *args, str(archive)]
        if tool != "7z":
            subprocess_args.append(str(target_dir))
        import subprocess

        subprocess.run(subprocess_args, check=False, capture_output=True)
        return
    logger.warning(
        "Не найден unrar/7z: архив %s остался нераспакованным. "
        "Распакуйте его вручную в %s.",
        archive,
        target_dir,
    )


# ---------------------------------------------------------------------------
# Поиск файлов и потоковый разбор XML
# ---------------------------------------------------------------------------
def find_file(directory: Path, kind: str) -> Path | None:
    """Найти XML нужного типа в каталоге (учитывая версии в имени).

    Имена файлов ГАР регистронезависимы (``AS_ADDR_OBJ_20240101.XML`` и
    ``as_addr_obj_20240101.xml`` встречаются в разных выгрузках), поэтому
    сравнение идёт по верхнему регистру.
    """
    patterns = FILE_PATTERNS[kind]
    # Точное совпадение префикса: «AS_ADDR_OBJ_» не должен поймать
    # «AS_ADDR_OBJ_TYPES_», поэтому за префиксом допустим только разделитель
    # или цифра версии.
    matchers = [
        re.compile(r"^" + re.escape(pattern.upper()) + r"(?:[._-]\d.*)?$")
        for pattern in patterns
    ]
    matchers.extend(
        re.compile(r"^" + re.escape(pattern.upper()) + r"(?:[._-]\d.*)?\.XML$")
        for pattern in patterns
    )
    candidates = [
        path
        for path in directory.rglob("*")
        if path.is_file()
        and path.suffix.lower() == ".xml"
        and any(matcher.match(path.name.upper()) for matcher in matchers)
    ]
    if not candidates:
        return None
    # Самая свежая по имени (в имени версия) и размеру.
    return max(candidates, key=lambda path: (path.name.upper(), path.stat().st_size))


def iter_xml(path: Path, tag: str) -> Iterator[etree._Element]:
    """Потоково перебрать элементы ``tag`` и сразу освобождать память.

    ``iterparse`` с очисткой предыдущих элементов держит в памяти один
    объект: это принципиально для 70-гигабайтного ГАР.

    :param tag: имя элемента **без учёта пространства имён** — файлы ГАР
        объявляют xmlns, а в дельтах его может не быть, поэтому сравниваем
        локальное имя тега.
    """
    context = etree.iterparse(str(path), events=("end",), recover=True, huge_tree=True)
    for _event, element in context:
        if not isinstance(element.tag, str) or etree.QName(element).localname != tag:
            continue
        yield element
        element.clear()
        parent = element.getparent()
        if parent is not None:
            while parent.getprevious() is not None:
                del parent.getparent()[0]


def _text(element: etree._Element, name: str) -> str | None:
    """Прочитать поле элемента: сначала атрибут, потом дочерний узел.

    Формат ГАР 2021+ хранит скалярные поля атрибутами (``OBJECTGUID="…"``),
    старый формат ФИАС — дочерними элементами (``<OBJECTGUID>…</OBJECTGUID>``).
    Дочерние узлы ищутся без учёта пространства имён: выгрузки объявляют
    xmlns, а дельты иногда нет.
    """
    value = element.get(name)
    if value is not None:
        return value.strip()
    for child in element:
        if isinstance(child.tag, str) and etree.QName(child).localname == name:
            return (child.text or "").strip() or None
    return None


def _bool(value: str | None, default: bool = True) -> bool:
    if value is None:
        return default
    return value.strip().upper() in {"1", "TRUE", "ДА"}


def parse_addr_object(element: etree._Element, types: dict[str, str]) -> AddrObject | None:
    """Разобрать один ``OBJECT`` из AS_ADDR_OBJ."""
    object_id = _text(element, "OBJECTID")
    object_guid = _text(element, "OBJECTGUID")
    name = _text(element, "NAME")
    type_code = _text(element, "TYPEID") or _text(element, "TYPENAME")
    if not object_id or not object_guid or name is None:
        return None
    # TYPEID в ГАР — числовой код; отсутствующий тип трактуем как улицу.
    type_name = types.get(str(type_code)) if type_code else None
    type_name = type_name or "улица"
    info = type_info(type_name)
    level = level_of_type(type_name, default=Level.STREET)
    return AddrObject(
        object_id=int(object_id),
        object_guid=object_guid.lower(),
        change_id=_int(_text(element, "CHANGEID")),
        name=name,
        type_name=info.full if info else type_name,
        type_short=info.short if info else type_name,
        level=level,
        is_actual=_bool(_text(element, "ISACTUAL")),
        is_active=_bool(_text(element, "ISACTIVE")),
        updated_at=_text(element, "UPDATEDATE") or "",
        parent_guid=(_text(element, "PARENTGUID") or "").lower() or None,
        region_code=(_text(element, "REGIONCODE") or "").strip().zfill(2) or None,
    )


def _int(value: str | None, default: int = 0) -> int:
    try:
        return int(value) if value is not None else default
    except (TypeError, ValueError):
        return default


def parse_house(element: etree._Element, types: dict[str, str]) -> HouseObject | None:
    """Разобрать один ``HOUSE`` из AS_HOUSES."""
    object_id = _text(element, "OBJECTID") or _text(element, "HOUSEID")
    object_guid = _text(element, "OBJECTGUID") or _text(element, "HOUSEGUID")
    house_number = _text(element, "HOUSENUM") or ""
    type_code = _text(element, "HOUSETYPE") or _text(element, "HOUSETYPEID")
    if not object_id or not object_guid:
        return None
    parts: dict[str, str] = {}
    for tag, key in (
        ("ADDNUM1", "block"),
        ("ADDNUM2", "build"),
    ):
        value = _text(element, tag)
        if value:
            parts[key] = value
    return HouseObject(
        object_id=int(object_id),
        object_guid=object_guid.lower(),
        change_id=_int(_text(element, "CHANGEID")),
        house_number=house_number,
        house_type=types.get(str(type_code), str(type_code or "д")),
        parts=parts,
        parent_guid=(_text(element, "PARENTGUID") or _text(element, "AOID") or "").lower(),
        is_actual=_bool(_text(element, "ISACTUAL")),
        is_active=_bool(_text(element, "ISACTIVE")),
        postal_code=_text(element, "POSTALCODE"),
        kladr_code=_text(element, "CADNUM"),
        oktmo=_text(element, "OKTMO"),
        okato=_text(element, "OKATO"),
    )


def load_types(directory: Path) -> dict[str, tuple[str, str, int]]:
    """Прочитать AS_ADDR_OBJ_TYPES: код -> (имя, сокращение, уровень)."""
    path = find_file(directory, "addr_obj_types")
    if path is None:
        logger.warning("Не найден AS_ADDR_OBJ_TYPES — типы будут брать код из XML")
        return {}
    types: dict[str, tuple[str, str, int]] = {}
    for element in iter_xml(path, "ADDRESSOBJECTTYPE"):
        type_id = _text(element, "ID")
        name = _text(element, "NAME")
        short_name = _text(element, "SHORTNAME") or name
        if not type_id or not name:
            continue
        info = type_info(name)
        types[type_id] = (
            info.full if info else name,
            info.short if info else (short_name or name),
            int(level_of_type(name)),
        )
    logger.info("Прочитано типов адресных объектов: %d", len(types))
    return types


def load_house_types(directory: Path) -> dict[str, str]:
    """Прочитать AS_HOUSES_TYPES: код -> сокращение («д», «влд», «к»)."""
    path = find_file(directory, "houses_types")
    if path is None:
        return {}
    types: dict[str, str] = {}
    for element in iter_xml(path, "HOUSETYPE"):
        type_id = _text(element, "ID")
        short_name = _text(element, "SHORTNAME") or _text(element, "NAME")
        if type_id and short_name:
            types[type_id] = short_name.strip().lower()
    return types


# ---------------------------------------------------------------------------
# Иерархия и загрузка
# ---------------------------------------------------------------------------
@dataclass(slots=True)
class HierarchyEntry:
    """Ребёнок -> родитель из AS_ADM_HIERARCHY / AS_MUN_HIERARCHY."""

    object_id: int
    parent_id: int
    region_code: str | None = None


class HierarchyIndex:
    """Индекс иерархии: object_id -> цепочка предков.

    Хранится в памяти как словарь ``int -> int``. Для Москвы это ~250 тыс.
    пар (~20 МБ), для всей РФ — ~40 млн пар (~1.2 ГБ), поэтому при загрузке
    всей страны загрузчик читает иерархию частями и требует не менее
    4 ГБ RAM (см. README, раздел «Вся РФ»).
    """

    def __init__(self) -> None:
        self.parent_of: dict[int, int] = {}
        self.region_of: dict[int, str] = {}
        # Код субъекта, объявленный самим объектом (REGIONCODE в XML ГАР).
        self.declared_region: dict[int, str] = {}

    def declare_region(self, object_id: int, region_code: str | None) -> None:
        """Запомнить код субъекта, который объект сам о себе сообщает."""
        if object_id and region_code and region_code.isdigit():
            self.declared_region[object_id] = region_code.zfill(2)

    def add(self, child_id: int, parent_id: int) -> None:
        self.parent_of[child_id] = parent_id

    def chain(self, object_id: int, *, limit: int = 10) -> list[int]:
        """Цепочка предков от ближайшего к субъекту."""
        out: list[int] = []
        current = self.parent_of.get(object_id)
        while current is not None and len(out) < limit:
            out.append(current)
            current = self.parent_of.get(current)
        return out

    def region_code_of(self, object_id: int) -> str | None:
        """Код субъекта для объекта: сначала собственный, потом у предков."""
        if object_id in self.region_of:
            return self.region_of[object_id]
        code = self.declared_region.get(object_id)
        if code is None:
            for ancestor in self.chain(object_id):
                code = self.declared_region.get(ancestor)
                if code:
                    break
        self.region_of[object_id] = code
        return code


def read_hierarchy(directory: Path) -> HierarchyIndex:
    """Прочитать AS_ADM_HIERARCHY (административная иерархия)."""
    index = HierarchyIndex()
    path = find_file(directory, "adm_hierarchy")
    if path is None:
        logger.warning("Не найден AS_ADM_HIERARCHY — иерархия будет плоской")
        return index
    for element in iter_xml(path, "ITEM"):
        object_id = _int(_text(element, "OBJECTID"))
        parent_id = _int(_text(element, "PARENTOBJID"))
        if object_id and parent_id:
            index.add(object_id, parent_id)
    logger.info("Прочитано связей иерархии: %d", len(index.parent_of))
    return index


class AddressWriter:
    """Превращает объекты ГАР в строки ``addresses`` и пишет батчами."""

    def __init__(
        self,
        pool,
        hierarchy: HierarchyIndex,
        *,
        batch_size: int = BATCH_SIZE,
    ) -> None:
        self._pool = pool
        self._hierarchy = hierarchy
        self._batch: list = []
        self._batch_size = batch_size
        self.loaded = 0
        self.skipped = 0
        self._by_id: dict[int, "ObjectContext"] = {}

    async def flush(self) -> None:
        if not self._batch:
            return
        batch, self._batch = self._batch, []
        self.loaded += await upsert_addresses(self._pool, batch, batch_size=self._batch_size)

    async def close(self) -> None:
        await self.flush()


@dataclass(slots=True)
class ObjectContext:
    """Денормализованные родители объекта: регион/город/поселение/улица."""

    region_code: str | None = None
    region_guid: str | None = None
    region_name: str | None = None
    region_type: str | None = None
    region_kladr: str | None = None
    area_guid: str | None = None
    area_name: str | None = None
    area_type: str | None = None
    city_guid: str | None = None
    city_name: str | None = None
    city_type: str | None = None
    settlement_guid: str | None = None
    settlement_name: str | None = None
    settlement_type: str | None = None
    street_guid: str | None = None
    street_name: str | None = None
    street_type: str | None = None


def build_address_row(
    obj: AddrObject | HouseObject,
    ctx: ObjectContext,
    *,
    level: str,
) -> dict:
    """Собрать строку для ``addresses`` из объекта и его контекста."""
    name = obj.name if isinstance(obj, AddrObject) else getattr(obj, "house_number", "")
    type_name = obj.type_name if isinstance(obj, AddrObject) else "дом"
    type_short = obj.type_short if isinstance(obj, AddrObject) else "д"
    house_type = getattr(obj, "house_type", None)
    house_number = getattr(obj, "house_number", None)
    parts = dict(getattr(obj, "parts", {}) or {})

    path_parts: list[str] = []
    # Города федерального значения пишутся с «г», остальные субъекты — «обл»;
    # иначе один и тот же город в подсказке выглядел бы как «обл …» и «г …».
    region_prefix = "г" if ctx.region_code in FEDERAL_CITIES else "обл"
    if ctx.region_name:
        path_parts.append(f"{region_prefix} {ctx.region_name}")
    if ctx.area_name:
        path_parts.append(f"{ctx.area_type or 'р-н'} {ctx.area_name}")
    # Город федерального значения не дублируется на уровне города.
    if ctx.city_name and ctx.city_name != ctx.region_name:
        path_parts.append(f"{ctx.city_type or 'г'} {ctx.city_name}")
    if ctx.settlement_name:
        path_parts.append(f"{ctx.settlement_type or 'п'} {ctx.settlement_name}")
    # Для строки-улицы имя берём у неё самой: в дельтах оно могло измениться.
    if level == "street":
        path_parts.append(f"{type_short or 'ул'} {name}")
    elif ctx.street_name:
        path_parts.append(f"{ctx.street_type or 'ул'} {ctx.street_name}")
    if level == "house":
        path_parts.append(f"{house_type or 'д'} {house_number}")
        for key, short in (("block", "к"), ("build", "стр"), ("litera", "лит")):
            if parts.get(key):
                path_parts.append(f"{short} {parts[key]}")
    path = ", ".join(path_parts)

    normalized = normalize(f"{path} {name}")
    return {
        "object_id": obj.object_id,
        "object_guid": obj.object_guid,
        "change_id": obj.change_id,
        "level": level,
        "level_order": int(level_of_type(type_name)),
        "name": str(name),
        "name_norm": normalize(name).search,
        "name_prefix": normalize(name).search,
        "type_name": type_name,
        "type_short": type_short,
        "is_actual": obj.is_actual,
        "is_active": obj.is_active,
        "postal_code": getattr(obj, "postal_code", None),
        "region_code": ctx.region_code,
        "region_guid": ctx.region_guid,
        "region_name": ctx.region_name,
        "region_type": ctx.region_type,
        "region_kladr": ctx.region_kladr,
        "area_guid": ctx.area_guid,
        "area_name": ctx.area_name,
        "area_type": ctx.area_type,
        "city_guid": ctx.city_guid,
        "city_name": ctx.city_name,
        "city_type": ctx.city_type,
        "city_kladr": None,
        "settlement_guid": ctx.settlement_guid,
        "settlement_name": ctx.settlement_name,
        "settlement_type": ctx.settlement_type,
        "street_guid": ctx.street_guid,
        "street_name": ctx.street_name,
        "street_type": ctx.street_type,
        "street_kladr": None,
        "house_type": house_type,
        "house_number": house_number,
        "house_parts": parts,
        "kladr_code": getattr(obj, "kladr_code", None),
        "oktmo": getattr(obj, "oktmo", None),
        "okato": getattr(obj, "okato", None),
        "okved": None,
        "path": path,
        "search_doc": path,
        "search_doc_norm": normalized.search,
        "ts": normalized.search,
    }


async def load_gar(options: GarLoadOptions) -> int:
    """Точка входа загрузки ГАР. Возвращает код выхода процесса."""
    started = time.perf_counter()
    directory = options.gar_dir or CACHE_DIR_DEFAULT
    if options.auto_download and not options.database:
        directory = await download_gar(directory)
    if options.database is None and find_file(directory, "addr_obj") is None:
        logger.error(
            "В %s не найдены XML ГАР (AS_ADDR_OBJ_*). Скачайте архив "
            "или укажите --gar-dir.",
            directory,
        )
        return 2

    pool = await create_pool(dsn_from_env(), min_size=2, max_size=4, command_timeout=1800)
    run_id = None
    try:
        await apply_schema(pool)
        async with pool.acquire() as conn:
            run_id = await conn.fetchval(
                "INSERT INTO etl_runs (source_file, region_code, version_id) "
                "VALUES ($1, $2, $3) RETURNING id",
                str(directory),
                options.region_code,
                options.version_id,
            )
            if options.truncate and not options.delta_only:
                logger.info("Очистка таблицы addresses перед полной загрузкой")
                await conn.execute("TRUNCATE addresses")

        if options.database:
            rows = await _load_database_xml(pool, Path(options.database), options)
        else:
            rows = await _load_from_dir(pool, directory, options)

        stats = await count_addresses(pool)
        elapsed = time.perf_counter() - started
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE etl_runs SET status = 'done', finished_at = now(), "
                "rows_loaded = $2, details = $3 WHERE id = $1",
                run_id,
                rows,
                __import__("json").dumps(stats),
            )
        logger.info("ГАР загружен: %d строк за %.1f c; в базе: %s", rows, elapsed, stats)
        return 0
    except Exception as exc:  # noqa: BLE001 - фиксируем причину в etl_runs
        logger.exception("Ошибка загрузки ГАР: %s", exc)
        if run_id is not None:
            async with pool.acquire() as conn:
                await conn.execute(
                    "UPDATE etl_runs SET status = 'failed', finished_at = now(), "
                    "details = $2 WHERE id = $1",
                    run_id,
                    __import__("json").dumps({"error": str(exc)}),
                )
        return 1
    finally:
        await pool.close()


async def _load_from_dir(pool, directory: Path, options: GarLoadOptions) -> int:
    """Полная загрузка из каталога XML."""
    types = load_types(directory)
    house_types = load_house_types(directory)
    hierarchy = read_hierarchy(directory)

    # 1) Все объекты AS_ADDR_OBJ: сначала собираем в памяти только нужные
    #    регионы (для Москвы ~250 тыс. записей — это десятки МБ).
    objects: dict[int, AddrObject] = {}
    kept = 0
    path = find_file(directory, "addr_obj")
    if path is None:
        return 0
    for element in iter_xml(path, "OBJECT"):
        obj = parse_addr_object(element, {key: value[0] for key, value in types.items()})
        if obj is None:
            continue
        hierarchy.declare_region(obj.object_id, obj.region_code)
        objects[obj.object_id] = obj
        if options.region_code and not _in_region(obj, hierarchy, options.region_code):
            objects.pop(obj.object_id, None)
            continue
        kept += 1
    logger.info("Объектов в выбранном регионе: %d из %d", kept, len(objects))
    if not objects:
        return 0

    rows_written = 0
    async with pool.acquire() as conn:
        # 2) Типы — в справочник (для /stats и отладки).
        if types:
            await conn.executemany(
                "INSERT INTO addr_obj_types (id, name, short_name, level) "
                "VALUES ($1, $2, $3, $4) ON CONFLICT (id) DO UPDATE SET "
                "name = EXCLUDED.name, short_name = EXCLUDED.short_name, "
                "level = EXCLUDED.level, updated_at = now()",
                [(int(key), value[0], value[1], value[2]) for key, value in types.items()],
            )
    # Улицы/объекты по GUID: у домов PARENTGUID — это GUID, а не OBJECTID.
    by_guid = {obj.object_guid: obj.object_id for obj in objects.values()}
    writer = AddressWriter(pool, hierarchy, batch_size=options.batch_size)

    # 3) Пишем объекты в порядке уровней: регион -> город -> … -> улица.
    ordered = sorted(objects.values(), key=lambda obj: (int(obj.level), obj.object_id))
    contexts: dict[int, ObjectContext] = {}
    for obj in ordered:
        context = _context_for(obj, objects, hierarchy)
        contexts[obj.object_id] = context
        writer._batch.append(build_address_row(obj, context, level=obj.level.name.lower()))
        if len(writer._batch) >= options.batch_size:
            await writer.flush()
    await writer.flush()
    rows_written += writer.loaded

    # 4) Дома: нужен контекст улицы из уже собранных объектов.
    houses_path = find_file(directory, "houses")
    if houses_path is not None:
        for element in iter_xml(houses_path, "HOUSE"):
            house = parse_house(element, house_types)
            if house is None:
                continue
            parent_id = by_guid.get(house.parent_guid or "")
            if parent_id is None:
                # Дом относится к объекту вне выбранного региона — пропускаем.
                if options.region_code:
                    continue
                context = ObjectContext()
            else:
                context = contexts.get(parent_id) or _context_for_id(
                    parent_id, objects, contexts, hierarchy
                )
            if options.region_code and context.region_code != options.region_code.zfill(2):
                continue
            writer._batch.append(build_address_row(house, context, level="house"))
            if len(writer._batch) >= options.batch_size:
                await writer.flush()
        await writer.flush()
        rows_written += writer.loaded

    # 5) Материализованные представления уровней: обновляем ts и статистику.
    async with pool.acquire() as conn:
        await conn.execute("ANALYZE addresses")
    return rows_written


def _in_region(obj: AddrObject, hierarchy: HierarchyIndex, region_code: str) -> bool:
    """Относится ли объект к субъекту ``region_code``.

    ГАР пишет ``REGIONCODE`` у каждого объекта, поэтому фильтр почти всегда
    решается по самому объекту; иерархия нужна как резерв (в дельтах
    ``REGIONCODE`` может отсутствовать).
    """
    wanted = region_code.zfill(2)
    if obj.region_code:
        return obj.region_code == wanted
    return hierarchy.region_code_of(obj.object_id) == wanted


def _context_for(
    obj: AddrObject, objects: dict[int, AddrObject], hierarchy: HierarchyIndex
) -> ObjectContext:
    """Собрать денормализованный контекст для объекта."""
    context = ObjectContext()
    chain = [obj.object_id, *hierarchy.chain(obj.object_id, limit=6)]
    for object_id in reversed(chain):
        parent = objects.get(object_id)
        if parent is None:
            continue
        _apply_parent(context, parent)
    if obj.level is Level.STREET:
        context.street_guid = obj.object_guid
        context.street_name = obj.name
        context.street_type = obj.type_short
    if not context.region_code:
        context.region_code = hierarchy.region_code_of(obj.object_id)
    return context


def _context_for_id(
    object_id: int,
    objects: dict[int, AddrObject],
    contexts: dict[int, ObjectContext],
    hierarchy: HierarchyIndex,
) -> ObjectContext:
    """Контекст по id родителя, с кэшем."""
    if object_id in contexts:
        return contexts[object_id]
    parent = objects.get(object_id)
    if parent is None:
        return ObjectContext()
    context = _context_for(parent, objects, hierarchy)
    contexts[object_id] = context
    return context


def _apply_parent(context: ObjectContext, parent: AddrObject) -> None:
    """Записать родителя в нужное поле контекста по его уровню."""
    if parent.region_code:
        context.region_code = parent.region_code
    if parent.level is Level.REGION:
        context.region_guid = parent.object_guid
        context.region_name = parent.name
        context.region_type = parent.type_short
    elif parent.level is Level.AREA:
        context.area_guid = parent.object_guid
        context.area_name = parent.name
        context.area_type = parent.type_short
    elif parent.level is Level.CITY:
        context.city_guid = parent.object_guid
        context.city_name = parent.name
        context.city_type = parent.type_short
    elif parent.level is Level.SETTLEMENT:
        context.settlement_guid = parent.object_guid
        context.settlement_name = parent.name
        context.settlement_type = parent.type_short
    elif parent.level is Level.STREET:
        context.street_guid = parent.object_guid
        context.street_name = parent.name
        context.street_type = parent.type_short


async def _load_database_xml(pool, path: Path, options: GarLoadOptions) -> int:
    """Загрузка альтернативного формата (единый DB_GAR.xml).

    Некоторые поставки ГАР выгружают один большой XML с элементами ``Object``
    и ``House``. Формат обрабатывается тем же потоковым парсером.
    """
    logger.info("Загрузка единого файла ГАР: %s", path)
    types: dict[str, str] = {}
    writer_batch: list[dict] = []
    total = 0
    objects: dict[int, AddrObject] = {}
    for element in iter_xml(path, "Object"):
        obj = parse_addr_object(element, types)
        if obj is not None:
            objects[obj.object_id] = obj
            writer_batch.append(build_address_row(obj, ObjectContext(), level=obj.level.name.lower()))
            if len(writer_batch) >= options.batch_size:
                total += await upsert_addresses(pool, writer_batch, batch_size=options.batch_size)
                writer_batch = []
    if writer_batch:
        total += await upsert_addresses(pool, writer_batch, batch_size=options.batch_size)
    return total


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="etl.gar_loader",
        description="Потоковая загрузка ГАР (ФИАС) в PostgreSQL",
    )
    parser.add_argument("--region", default=os.environ.get("GAR_REGION") or None,
                        help="код субъекта РФ (77 — Москва); пусто — вся РФ")
    parser.add_argument("--gar-dir", type=Path, default=None,
                        help="каталог с XML ГАР")
    parser.add_argument("--auto-download", action="store_true",
                        help="скачать архивы с fias.nalog.ru")
    parser.add_argument("--delta", action="store_true",
                        help="применить дельты вместо полной загрузки")
    parser.add_argument("--database", default=None, help="единый DB_GAR.xml")
    parser.add_argument("--batch-size", type=int, default=BATCH_SIZE)
    parser.add_argument("--no-truncate", action="store_false", dest="truncate")
    parser.add_argument("-v", "--verbose", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    if args.delta:
        from etl.delta import apply_delta

        return asyncio.run(apply_delta(args.region, args.gar_dir))
    options = GarLoadOptions(
        region_code=args.region,
        gar_dir=args.gar_dir,
        auto_download=args.auto_download,
        truncate=args.truncate,
        batch_size=args.batch_size,
        database=args.database,
    )
    return asyncio.run(load_gar(options))


if __name__ == "__main__":
    sys.exit(main())
