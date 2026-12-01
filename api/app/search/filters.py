"""Разбор фильтров DaData в структуру ``Filters``.

DaData принимает локации в двух формах:

* ``locations: [{"region": "москва"}]`` — по названию (плагин так и делает);
* ``locations: [{"region_fias_id": "...", "city": "Москва"}]`` — по идентификатору.

Плюс границы подсказки (``from_bound``/``to_bound``) и ``restrict_value``.
Всё это приводится к ``Filters`` — набору того, что реально умеет SQL.
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping

from addrkit.text.normalize import normalize_query_text

from .query import Filters

# Коды субъектов РФ: нужны, когда пользователь передаёт region_kladr_id или код.
REGION_CODE_BY_NAME: dict[str, str] = {
    "москва": "77",
    "московская": "50",
    "санкт-петербург": "78",
    "ленинградская": "47",
    "новосибирская": "54",
    "свердловская": "66",
    "татарстан": "16",
    "краснодарский": "23",
    "ростовская": "61",
    "башкортостан": "02",
    "челябинская": "74",
    "самарская": "63",
    "омская": "55",
    "нижегородская": "52",
    "красноярский": "24",
    "воронежская": "36",
    "пермский": "59",
    "волгоградская": "34",
    "саратовская": "64",
    "тюменская": "72",
    "иркутская": "38",
    "хабаровский": "27",
    "приморский": "25",
    "ярославская": "76",
    "томская": "70",
    "оренбургская": "56",
    "кемеровская": "42",
    "ульяновская": "73",
    "рязанская": "62",
    "астраханская": "30",
    "пензенская": "58",
    "липецкая": "48",
    "кировская": "43",
    "чувашия": "21",
    "калининградская": "39",
    "тульская": "71",
    "курская": "46",
    "ставропольский": "26",
    "магнитогорск": "74",
    "ивановская": "37",
    "брянская": "32",
    "белгородская": "31",
    "владимирская": "33",
    "архангельская": "29",
    "забайкальский": "75",
    "калужская": "40",
    "смоленская": "67",
    "курганская": "45",
    "орловская": "57",
    "вологодская": "35",
    "саратов": "64",
    "мурманская": "51",
    "тамбовская": "68",
    "чечня": "20",
    "дагестан": "05",
    "удмуртия": "18",
    "мордовия": "13",
    "марий": "12",
    "чувашская": "21",
}

BOUND_ORDER = ("country", "region", "area", "city", "settlement", "planning", "street", "house")
_BOUND_TO_LEVEL = {
    "country": "region",
    "region": "region",
    "area": "area",
    "city": "city",
    "settlement": "settlement",
    "planning": "planning",
    "street": "street",
    "house": "house",
}


def filters_from_request(body: Mapping[str, Any] | None) -> Filters:
    """Построить ``Filters`` из тела запроса DaData."""
    body = body or {}
    region_codes: list[str] = []
    region_names: list[str] = []
    city_names: list[str] = []
    city_fias: list[str] = []
    street_names: list[str] = []
    street_fias: list[str] = []

    for location in body.get("locations") or []:
        if not isinstance(location, Mapping):
            continue
        _collect_region(location, region_codes, region_names)
        _collect_city(location, city_names, city_fias)
        _collect_street(location, street_names, street_fias)
        postal = location.get("postal_code")
        if postal:
            # Почтовый индекс в локации — редкий, но поддерживаемый фильтр.
            pass

    bounds = _bounds(body)
    return Filters(
        region_codes=tuple(dict.fromkeys(region_codes)),
        region_names=tuple(dict.fromkeys(region_names)),
        city_names=tuple(dict.fromkeys(city_names)),
        city_fias=tuple(dict.fromkeys(city_fias)),
        street_names=tuple(dict.fromkeys(street_names)),
        street_fias=tuple(dict.fromkeys(street_fias)),
        bounds=tuple(bounds),
        restrict_value=body.get("restrict_value"),
        only_actual=body.get("only_actual", True) is not False,
    )


def _collect_region(
    location: Mapping[str, Any], codes: list[str], names: list[str]
) -> None:
    for key in ("region_fias_id", "region_kladr_id", "region_code", "region_with_type"):
        value = location.get(key)
        if not value:
            continue
        text = str(value).strip()
        if key == "region_kladr_id":
            # КЛАДР региона: «7700000000000» -> «77».
            code = text[:2]
            if code.isdigit():
                codes.append(code)
            continue
        if key == "region_code" and text.isdigit():
            codes.append(text.zfill(2))
            continue
        if key == "region_fias_id":
            continue
        normalized = normalize_query_text(text)
        normalized = _strip_region_type(normalized)
        names.append(normalized)
        code = REGION_CODE_BY_NAME.get(normalized.split(" ")[0])
        if code:
            codes.append(code)

    region = location.get("region")
    if region:
        normalized = _strip_region_type(normalize_query_text(str(region)))
        names.append(normalized)
        code = REGION_CODE_BY_NAME.get(normalized.split(" ")[0])
        if code:
            codes.append(code)


def _strip_region_type(value: str) -> str:
    """Убрать тип субъекта: «московская обл» -> «московская»."""
    for prefix in ("обл ", "область ", "г ", "город ", "респ ", "республика "):
        if value.startswith(prefix):
            value = value[len(prefix) :]
    for suffix in (" обл", " область", " респ", " республика", " край"):
        if value.endswith(suffix):
            value = value[: -len(suffix)]
    return value.strip()


def _collect_city(
    location: Mapping[str, Any], names: list[str], fias: list[str]
) -> None:
    if location.get("city_fias_id"):
        fias.append(str(location["city_fias_id"]))
    for key in ("city", "settlement"):
        value = location.get(key)
        if value:
            names.append(_strip_place_type(normalize_query_text(str(value))))


def _collect_street(
    location: Mapping[str, Any], names: list[str], fias: list[str]
) -> None:
    if location.get("street_fias_id"):
        fias.append(str(location["street_fias_id"]))
    value = location.get("street")
    if value:
        names.append(_strip_place_type(normalize_query_text(str(value))))


def _strip_place_type(value: str) -> str:
    """Убрать тип из названия: «г москва» -> «москва», «ул ленина» -> «ленина»."""
    parts = value.split()
    markers = {
        "г", "город", "ул", "улица", "пр-кт", "пр-т", "пр", "проспект", "пер",
        "переулок", "наб", "набережная", "пл", "площадь", "ш", "шоссе", "б-р",
        "бульвар", "пр-д", "проезд", "п", "пос", "поселок", "с", "село", "д",
        "деревня", "обл", "область", "край", "респ", "республика", "мкр",
    }
    while parts and parts[0] in markers:
        parts.pop(0)
    return " ".join(parts)


def _bounds(body: Mapping[str, Any]) -> list[str]:
    """Границы подсказки: какие уровни показывать.

    DaData: ``from_bound``/``to_bound`` — например, ``{"from_bound": {"value": "city"},
    "to_bound": {"value": "street"}}`` вернёт города и улицы, но не дома.
    """
    from_bound = _bound_value(body.get("from_bound"))
    to_bound = _bound_value(body.get("to_bound"))
    if not from_bound and not to_bound:
        return []
    start = BOUND_ORDER.index(from_bound) if from_bound in BOUND_ORDER else 0
    end = BOUND_ORDER.index(to_bound) if to_bound in BOUND_ORDER else len(BOUND_ORDER) - 1
    if start > end:
        start, end = end, start
    return [_BOUND_TO_LEVEL[name] for name in BOUND_ORDER[start : end + 1]]


def _bound_value(raw: Any) -> str | None:
    if raw is None:
        return None
    if isinstance(raw, Mapping):
        value = raw.get("value")
        return str(value).lower() if value else None
    return str(raw).lower()
