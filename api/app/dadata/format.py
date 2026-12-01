"""Сборка ответов в формате DaData.

DaData отдаёт два текстовых представления адреса:

* ``value`` — «как принято писать в документах»: ``г Москва, ул Тверская, д 1``;
* ``unrestricted_value`` — то же самое с индексом впереди: ``125009, г Москва, …``.

Структура ``data`` — плоский словарь ГАР-полей: ``region_fias_id``,
``street_type_full``, ``house_fias_id`` и т.д. Плагин DaData подставляет
их в форму, поэтому имена и типы должны совпадать с оригиналом. Ниже —
полный набор полей, который DaData возвращает для адреса.

Типы объектов DaData пишет сокращённо и с точкой только для «г»:
``г Москва``, ``ул Тверская``, ``пр-кт Невский``, ``д 1``, ``к 1``.
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from addrkit.gar.types import FEDERAL_CITIES, Level, canonical_short
from addrkit.text.normalize import normalize

from ..search.query import Candidate

# Порядок «хвостов» дома: корпус, строение, литера.
_HOUSE_PARTS = (
    ("block", "к", "block_type", "block_type_full"),
    ("build", "стр", "build_type", "build_type_full"),
    ("litera", "лит", "litera_type", "litera_type_full"),
)

_HOUSE_PART_FULL = {"к": "корпус", "стр": "строение", "лит": "литера"}

# Тип субъекта в DaData: «г» для городов федерального значения, иначе «обл»/«край».
_REGION_TYPE_OVERRIDES = {code: "г" for code in FEDERAL_CITIES} | {"40": "обл"}


def build_value(row: Mapping[str, Any]) -> str:
    """Собрать ``value`` — адрес без индекса, в формате DaData."""
    parts: list[str] = []
    region_name = row.get("region_name")
    if region_name:
        region_type = _region_type(row)
        parts.append(f"{region_type} {region_name}")
    if row.get("area_name"):
        parts.append(f"{_type(row.get('area_type'), 'р-н')} {row['area_name']}")
    city_name = row.get("city_name")
    if city_name and city_name != region_name:
        parts.append(f"{_type(row.get('city_type'), 'г')} {city_name}")
    if row.get("settlement_name"):
        parts.append(f"{_type(row.get('settlement_type'), 'п')} {row['settlement_name']}")
    if row.get("street_name"):
        parts.append(f"{_type(row.get('street_type'), 'ул')} {row['street_name']}")
    if row.get("level") == "house":
        house_type = _type(row.get("house_type") or "дом", "д", Level.HOUSE)
        parts.append(f"{house_type} {row.get('house_number') or ''}".strip())
        parts.extend(_house_part_parts(row))
    return ", ".join(part for part in parts if part)


def _house_part_parts(row: Mapping[str, Any]) -> list[str]:
    parts = _house_parts(row)
    out: list[str] = []
    for key, short, _type_key, _type_full in _HOUSE_PARTS:
        value = parts.get(key)
        if value:
            out.append(f"{short} {value}")
    return out


def _house_parts(row: Mapping[str, Any]) -> dict[str, str]:
    raw = row.get("house_parts") or {}
    if isinstance(raw, str):
        import json

        raw = json.loads(raw)
    return dict(raw)


def _type(value: Any, default: str, level: Level | str | None = None) -> str:
    if not value:
        return default
    text = str(value)
    return canonical_short(text, level=level) or default


def _region_type(row: Mapping[str, Any]) -> str:
    code = str(row.get("region_code") or "")
    if code in _REGION_TYPE_OVERRIDES:
        return _REGION_TYPE_OVERRIDES[code]
    existing = str(row.get("region_type") or "").strip()
    return canonical_short(existing) if existing else "обл"


def build_unrestricted(row: Mapping[str, Any], value: str) -> str:
    """``unrestricted_value``: индекс впереди, если он есть в ГАР."""
    postal = row.get("postal_code")
    if postal:
        return f"{postal}, {value}"
    return value


def build_data(row: Mapping[str, Any], qc: int = 0, *, full: bool = True) -> dict[str, Any]:
    """Собрать ``data`` — структуру ГАР в терминах DaData."""
    parts = _house_parts(row)
    region_name = row.get("region_name")
    city_name = row.get("city_name")
    data: dict[str, Any] = {
        "postal_code": row.get("postal_code"),
        "postal_code_fias_id": None,
        "country": "Россия",
        "country_iso_code": "RU",
        "federal_district": None,
        "region_fias_id": _uuid(row.get("region_guid")),
        "region_kladr_id": row.get("region_kladr"),
        "region_iso_code": None,
        "region_with_type": _with_type(_region_type(row), region_name),
        "region_type": _region_type(row) if region_name else None,
        "region_type_full": _region_type_full(row) if region_name else None,
        "region": region_name,
        "area_fias_id": _uuid(row.get("area_guid")),
        "area_kladr_id": None,
        "area_with_type": _with_type(_type(row.get("area_type"), "р-н"), row.get("area_name")),
        "area_type": row.get("area_type") if row.get("area_name") else None,
        "area_type_full": canonical_short(row.get("area_type") or "") or None,
        "area": row.get("area_name"),
        "city_fias_id": _uuid(row.get("city_guid")),
        "city_kladr_id": row.get("city_kladr"),
        "city_with_type": _with_type(_type(row.get("city_type"), "г"), city_name),
        "city_type": row.get("city_type") if city_name else None,
        "city_type_full": canonical_short(row.get("city_type") or "") or None,
        "city": city_name,
        "settlement_fias_id": _uuid(row.get("settlement_guid")),
        "settlement_kladr_id": None,
        "settlement_with_type": _with_type(_type(row.get("settlement_type"), "п"), row.get("settlement_name")),
        "settlement_type": row.get("settlement_type") if row.get("settlement_name") else None,
        "settlement_type_full": canonical_short(row.get("settlement_type") or "") or None,
        "settlement": row.get("settlement_name"),
        "street_fias_id": _uuid(row.get("street_guid")),
        "street_kladr_id": row.get("street_kladr"),
        "street_with_type": _with_type(_type(row.get("street_type"), "ул"), row.get("street_name")),
        "street_type": row.get("street_type") if row.get("street_name") else None,
        "street_type_full": canonical_short(row.get("street_type") or "") or None,
        "street": row.get("street_name"),
        "stead_fias_id": None,
        "stead_cadnum": None,
        "stead_type": None,
        "stead_type_full": None,
        "stead": None,
        "house_fias_id": _uuid(row.get("object_guid")) if row.get("level") == "house" else None,
        "house_kladr_id": row.get("kladr_code") if row.get("level") == "house" else None,
        "house_cadnum": None,
        "house_type": row.get("house_type") if row.get("level") == "house" else None,
        "house_type_full": "дом" if row.get("level") == "house" else None,
        "house": row.get("house_number") if row.get("level") == "house" else None,
        "block_type": "к" if parts.get("block") else None,
        "block_type_full": "корпус" if parts.get("block") else None,
        "block": parts.get("block"),
        "build_type": "стр" if parts.get("build") else None,
        "build_type_full": "строение" if parts.get("build") else None,
        "build": parts.get("build"),
        "litera_type": "лит" if parts.get("litera") else None,
        "litera_type_full": "литера" if parts.get("litera") else None,
        "litera": parts.get("litera"),
        "flat_fias_id": None,
        "flat_cadnum": None,
        "flat_type": None,
        "flat_type_full": None,
        "flat": None,
        "flat_area": None,
        "square_meter_price": None,
        "flat_price": None,
        "room_fias_id": None,
        "room_cadnum": None,
        "room_type": None,
        "room_type_full": None,
        "room": None,
        "postal_box": None,
        "fias_id": _uuid(row.get("object_guid")),
        "fias_level": _fias_level(row),
        "fias_actuality_state": 0 if row.get("is_actual") else 1,
        "kladr_id": row.get("kladr_code"),
        "cadnum": None,
        "geoname_id": None,
        "capital_marker": None,
        "okato": row.get("okato"),
        "oktmo": row.get("oktmo"),
        "tax_office": _tax_office(row.get("region_code")),
        "tax_office_legal": _tax_office(row.get("region_code")),
        "timezone": _timezone(row.get("region_code")),
        "geo_lat": None,       # в ГАР нет координат — заглушка, как в ТЗ
        "geo_lon": None,
        "beltway_hit": None,
        "beltway_distance": None,
        "metro": None,
        "divisions": None,
        "qc_geo": 1,
        "qc_complete": qc,
        "qc_house": qc,
        "history_values": None,
        "unparsed_parts": None,
        "qc": qc,
    }
    if not full:
        return {key: value for key, value in data.items() if value not in (None, "")}
    return data


def _with_type(type_short: str, name: Any) -> str | None:
    if not name:
        return None
    return f"{type_short} {name}"


def _uuid(value: Any) -> str | None:
    return str(value) if value else None


def _region_type_full(row: Mapping[str, Any]) -> str:
    code = str(row.get("region_code") or "")
    return "город" if code in FEDERAL_CITIES else "область"


def _fias_level(row: Mapping[str, Any]) -> int:
    """Уровень ФИАС как в DaData: регион=1, город=4, улица=7, дом=8."""
    return int(row.get("level_order") or 0)


def _tax_office(region_code: Any) -> str | None:
    if not region_code:
        return None
    return f"{str(region_code).zfill(2)}00"


def _timezone(region_code: Any) -> str | None:
    """Часовой пояс по коду субъекта (константы МСК+смещение)."""
    if not region_code:
        return None
    code = str(region_code)
    moscow = {
        "77", "50", "78", "47", "40", "37", "68", "71", "62", "36", "46", "31",
        "48", "57", "32", "33", "69", "76", "35", "29", "51", "83", "53", "60",
        "10", "11", "12", "13", "20", "21", "05", "06", "07", "08", "09", "15",
        "26", "23", "61", "34", "30", "16", "02", "18", "43", "56", "52", "58",
        "73", "64", "63", "45", "66", "74", "72", "89",
    }
    if code in moscow:
        return "UTC+3"
    if code in {"54", "55", "70", "04", "17", "19", "22", "42", "24", "38", "39", "85", "27", "03", "14", "49"}:
        return "UTC+7"
    if code in {"65", "25", "28", "41", "80", "75", "86", "87", "79"}:
        return "UTC+10" if code in {"65", "25", "28", "41", "80", "75", "86", "87", "79"} else "UTC+11"
    return None


def _normalized_place_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """Для городов федерального значения город — это и субъект, и город.

    В ГАР «Санкт-Петербург» приходит дважды: как объект уровня региона и как
    объект уровня города. DaData отдаёт одну подсказку «г Санкт-Петербург»,
    поэтому копию с тем же именем, что и регион, помечаем как регион.
    """
    if row.get("level") != "city" or not row.get("city_name"):
        return dict(row)
    region_code = str(row.get("region_code") or "")
    if region_code in FEDERAL_CITIES and row.get("city_name") == row.get("region_name"):
        clone = dict(row)
        clone["level"] = "region"
        clone["level_order"] = 1
        return clone
    return dict(row)


def suggestion(candidate: Candidate, *, full_data: bool = True) -> dict[str, Any]:
    """Одна подсказка DaData."""
    from ..search.query import quality_code

    row = candidate.row
    value = build_value(row)
    qc = quality_code(candidate)
    return {
        "value": value,
        "unrestricted_value": build_unrestricted(row, value),
        "data": build_data(row, qc=qc, full=full_data),
    }


def suggestions(
    candidates: list[Candidate],
    *,
    full_data: bool = True,
    bounds: Sequence[str] = (),
) -> dict[str, Any]:
    """Тело ответа ``/suggest/address`` без повторяющихся адресов.

    ``bounds`` — уровни, разрешённые ``from_bound``/``to_bound``. Поиск уже
    учёл их в SQL, здесь отбрасываем остатки (например, дома, когда клиент
    просил только улицы) и склеиваем город федерального значения в одну
    подсказку.
    """
    allowed = set(bounds or ())
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for candidate in candidates:
        normalized = Candidate(
            row=_normalized_place_row(candidate.row),
            score=candidate.score,
            match=candidate.match,
        )
        if allowed and str(normalized.row.get("level")) not in allowed:
            continue
        item = suggestion(normalized, full_data=full_data)
        if item["value"] in seen:
            continue
        seen.add(item["value"])
        out.append(item)
    return {"suggestions": out}


def clean_value(row: Mapping[str, Any], source: str) -> dict[str, Any]:
    """Элемент ответа ``/clean/address``."""
    from ..search.query import quality_code

    value = build_value(row)
    qc = int(row.get("_qc") or 0)
    return {
        "source": source,
        "result": value,
        "postal_code": row.get("postal_code"),
        "country": "Россия",
        "region_fias_id": _uuid(row.get("region_guid")),
        "region_kladr_id": row.get("region_kladr"),
        "region_with_type": _with_type(_region_type(row), row.get("region_name")),
        "region_type": _region_type(row) if row.get("region_name") else None,
        "region_type_full": _region_type_full(row) if row.get("region_name") else None,
        "region": row.get("region_name"),
        "area_fias_id": None,
        "area_with_type": None,
        "area": None,
        "city_fias_id": _uuid(row.get("city_guid")),
        "city_kladr_id": row.get("city_kladr"),
        "city_with_type": _with_type(_type(row.get("city_type"), "г"), row.get("city_name")),
        "city_type": row.get("city_type"),
        "city_type_full": canonical_short(row.get("city_type") or "") or None,
        "city": row.get("city_name"),
        "settlement_fias_id": None,
        "settlement_with_type": None,
        "settlement": None,
        "street_fias_id": _uuid(row.get("street_guid")),
        "street_kladr_id": row.get("street_kladr"),
        "street_with_type": _with_type(_type(row.get("street_type"), "ул"), row.get("street_name")),
        "street_type": row.get("street_type"),
        "street_type_full": canonical_short(row.get("street_type") or "") or None,
        "street": row.get("street_name"),
        "house_fias_id": _uuid(row.get("object_guid")) if row.get("level") == "house" else None,
        "house_kladr_id": row.get("kladr_code") if row.get("level") == "house" else None,
        "house_type": row.get("house_type") if row.get("level") == "house" else None,
        "house_type_full": "дом" if row.get("level") == "house" else None,
        "house": row.get("house_number") if row.get("level") == "house" else None,
        "block_type": "к" if _house_parts(row).get("block") else None,
        "block_type_full": "корпус" if _house_parts(row).get("block") else None,
        "block": _house_parts(row).get("block"),
        "build_type": "стр" if _house_parts(row).get("build") else None,
        "build_type_full": "строение" if _house_parts(row).get("build") else None,
        "build": _house_parts(row).get("build"),
        "fias_id": _uuid(row.get("object_guid")),
        "fias_level": _fias_level(row),
        "kladr_id": row.get("kladr_code"),
        "capital_marker": 0,
        "okato": row.get("okato"),
        "oktmo": row.get("oktmo"),
        "tax_office": _tax_office(row.get("region_code")),
        "tax_office_legal": _tax_office(row.get("region_code")),
        "timezone": _timezone(row.get("region_code")),
        "geo_lat": None,
        "geo_lon": None,
        "qc_geo": 1,
        "qc_complete": qc,
        "qc_house": qc,
        "qc": qc,
        "unparsed_parts": None,
    }


def normalize_clean_input(value: str) -> str:
    """Нормализовать входные данные чистки (для логов и кеша)."""
    return normalize(value).search
