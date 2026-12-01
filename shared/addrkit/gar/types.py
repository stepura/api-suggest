"""Справочник типов адресных объектов ГАР (``AS_ADDR_OBJ_TYPES``).

Справочник нужен в трёх местах и потому живёт в общем пакете:

* ETL — чтобы получить каноническое короткое имя типа из ГАР;
* поиск — чтобы понять, что «ул Тверская» и «Тверская улица» эквивалентны;
* сборка ответа — чтобы отдать типы в формате DaData (``street_type`` и т.д.).

Уровни (``LEVEL_*``) повторяют соглашение DaData:
1 — регион, 3 — район, 4 — город, 5 — населённый пункт, 7 — улица, 8 — дом.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum

from ..text.normalize import normalize_token


class Level(IntEnum):
    """Иерархический уровень адресного объекта."""

    COUNTRY = 0
    REGION = 1
    AREA = 3
    CITY = 4
    SETTLEMENT = 5
    PLANNING = 6
    STREET = 7
    HOUSE = 8


# Города федерального значения: в ГАР они одновременно и субъект, и город.
# ФНС помечает их то «г», то «обл» — нормализуем здесь, чтобы ответ DaData
# был «г Санкт-Петербург» независимо от исходной выгрузки.
FEDERAL_CITIES: dict[str, str] = {
    "77": "Москва",
    "78": "Санкт-Петербург",
    "92": "Севастополь",
}


@dataclass(frozen=True, slots=True)
class TypeInfo:
    """Описание типа адресного объекта: полная форма и каноническое сокращение."""

    full: str
    short: str
    level: Level

    @property
    def aliases(self) -> tuple[str, ...]:
        """Все написания, которые приравниваются к этому типу."""
        return (normalize_token(self.full), normalize_token(self.short))


def _t(full: str, short: str, level: Level) -> TypeInfo:
    return TypeInfo(full=full, short=short, level=level)


# Ключи — первые четыре цифры ``TYPE_ID``/``NAME`` из ГАР, приведённые к
# верхнему регистру. Значения взяты из справочника ФИАС (актуальные коды).
TYPE_BY_CODE: dict[str, TypeInfo] = {
    # Регионы
    "РЕГ": _t("регион", "рег", Level.REGION),
    "АВТ": _t("автономный округ", "ао", Level.REGION),
    "КРАЙ": _t("край", "край", Level.REGION),
    "ОБЛ": _t("область", "обл", Level.REGION),
    "РЕСП": _t("республика", "респ", Level.REGION),
    # Районы
    "Р-Н": _t("район", "р-н", Level.AREA),
    "АО": _t("автономный округ", "ао", Level.AREA),
    "МР": _t("муниципальный район", "м.р-н", Level.AREA),
    "УЛ": _t("улица", "ул", Level.STREET),
    # Города
    "Г": _t("город", "г", Level.CITY),
    "ГФЗ": _t("город федерального значения", "г.ф.з.", Level.CITY),
    # Населённые пункты
    "ПГТ": _t("посёлок городского типа", "пгт", Level.SETTLEMENT),
    "П": _t("посёлок", "п", Level.SETTLEMENT),
    "ПОС": _t("посёлок", "пос", Level.SETTLEMENT),
    "С": _t("село", "с", Level.SETTLEMENT),
    "ДЕР": _t("деревня", "д", Level.SETTLEMENT),
    "ДМ": _t("дом", "д", Level.HOUSE),
    "ДП": _t("дачный посёлок", "дп", Level.SETTLEMENT),
    "СНТ": _t("садоводческое некоммерческое товарищество", "снт", Level.SETTLEMENT),
    "СТ": _t("станица", "ст-ца", Level.SETTLEMENT),
    "Х": _t("хутор", "х", Level.SETTLEMENT),
    "МКР": _t("микрорайон", "мкр", Level.PLANNING),
    "РП": _t("рабочий посёлок", "рп", Level.SETTLEMENT),
    "СЛ": _t("слобода", "сл", Level.SETTLEMENT),
    # Планировочная структура
    "КВ-Л": _t("квартал", "кв-л", Level.PLANNING),
    "ТЕР": _t("территория", "тер", Level.PLANNING),
    "ЗТО": _t("зона территориального общественного самоуправления", "зто", Level.PLANNING),
    # Улицы
    "УЛ": _t("улица", "ул", Level.STREET),
    "Д": _t("деревня", "д", Level.SETTLEMENT),
    "ПР-КТ": _t("проспект", "пр-кт", Level.STREET),
    "ПРОСП": _t("проспект", "пр-кт", Level.STREET),
    "ПЕР": _t("переулок", "пер", Level.STREET),
    "НАБ": _t("набережная", "наб", Level.STREET),
    "Ш": _t("шоссе", "ш", Level.STREET),
    "ПЛ": _t("площадь", "пл", Level.STREET),
    "Б-Р": _t("бульвар", "б-р", Level.STREET),
    "ПР-Д": _t("проезд", "пр-д", Level.STREET),
    "ТУП": _t("тупик", "туп", Level.STREET),
    "ПРОЕЗД": _t("проезд", "пр-д", Level.STREET),
    "АЛЛЕЯ": _t("аллея", "аллея", Level.STREET),
    "ЛИН": _t("линия", "линия", Level.STREET),
    "МКР-Н": _t("микрорайон", "мкр", Level.STREET),
    "ПЛ-КА": _t("площадка", "пл-ка", Level.PLANNING),
    "ПАСС": _t("проезд", "пр-д", Level.STREET),
    "ТЕР": _t("территория", "тер", Level.PLANNING),
    "ДОМ": _t("дом", "д", Level.HOUSE),
    "ВЛД": _t("владение", "влд", Level.HOUSE),
    "ДВЛД": _t("домовладение", "двлд", Level.HOUSE),
    "Г-Ж": _t("гараж", "г-ж", Level.HOUSE),
    "СООР": _t("сооружение", "соор", Level.HOUSE),
    "ЗД": _t("здание", "зд", Level.HOUSE),
    "ПОМ": _t("помещение", "пом", Level.HOUSE),
    "КВ": _t("квартира", "кв", Level.HOUSE),
}

# Голые коды (без словаря ГАР) для записи в БД: street_type = «ул» и т.п.
SHORT_BY_FULL: dict[str, str] = {}
for _info in TYPE_BY_CODE.values():
    SHORT_BY_FULL.setdefault(normalize_token(_info.full), _info.short)

_LEVEL_BY_NAME: dict[str, Level] = {}
for _info in TYPE_BY_CODE.values():
    _LEVEL_BY_NAME[normalize_token(_info.full)] = _info.level
    _LEVEL_BY_NAME[normalize_token(_info.short)] = _info.level

# Неоднозначные сокращения: «д» — и «деревня», и «дом». Разрешаем по уровню
# объекта, в котором встретилось сокращение (см. ``resolve_level``).
AMBIGUOUS = frozenset({"д", "с", "п", "к", "ао"})


def type_info(name: str | None) -> TypeInfo | None:
    """Найти описание типа по коду ГАР или по написанию (``ул``/``улица``)."""
    if not name:
        return None
    code = name.strip().upper()
    if code in TYPE_BY_CODE:
        return TYPE_BY_CODE[code]
    return TYPE_BY_CODE.get(code.replace("Ё", "Е"))


def level_of_type(name: str | None, default: Level = Level.STREET) -> Level:
    """Уровень объекта по типу; для незнакомых/пустых типов — ``default``."""
    info = type_info(name)
    if info is not None:
        return info.level
    if name:
        return _LEVEL_BY_NAME.get(normalize_token(name), default)
    return default


def canonical_short(name: str, *, level: Level | str | None = None) -> str:
    """Каноническое сокращение типа: ``улица`` -> ``ул``.

    ``level`` разрешает неоднозначности: «д» — это «дом» для дома и «деревня»
    для населённого пункта. Без уровня возвращается наиболее частый вариант
    (дом для «д», улица для остальных).
    """
    if level is not None:
        target = Level(level) if not isinstance(level, Level) else level
        for info in TYPE_BY_CODE.values():
            if info.short == normalize_token(name) and info.level is target:
                return info.short
    info = type_info(name)
    if info is not None:
        return info.short
    normalized = normalize_token(name)
    return type_short_for_level(normalized, level)


# Сокращения по уровню — для неоднозначных маркеров («д», «с», «п»).
_SHORT_BY_LEVEL: dict[Level, dict[str, str]] = {
    Level.HOUSE: {"дом": "д", "д": "д"},
    Level.SETTLEMENT: {"деревня": "д", "д": "д", "село": "с", "с": "с", "поселок": "п", "п": "п"},
    Level.CITY: {"город": "г", "г": "г"},
    Level.STREET: {"улица": "ул", "ул": "ул", "проспект": "пр-кт", "переулок": "пер"},
}


def type_short_for_level(name: str, level: Level | str | None = None) -> str:
    """Сокращение типа с учётом уровня объекта."""
    normalized = normalize_token(name)
    if level is not None:
        target = Level(level) if not isinstance(level, Level) else level
        table = _SHORT_BY_LEVEL.get(target, {})
        if normalized in table:
            return table[normalized]
    for level_value, table in _SHORT_BY_LEVEL.items():
        if normalized in table:
            return table[normalized]
    return normalized


def canonical_full(name: str) -> str:
    """Каноническое полное название типа: ``ул`` -> ``улица``."""
    info = type_info(name)
    if info is not None:
        return info.full
    return normalize_token(name)


def is_type_marker(token: str) -> bool:
    """Является ли токен маркером типа (``ул``, ``улица``, ``д``, ``дом``)."""
    normalized = normalize_token(token)
    return normalized in _LEVEL_BY_NAME or normalized in {"дом", "квартира", "корпус"}


def marker_levels(token: str) -> frozenset[Level]:
    """Все уровни, которые может означать маркер (``д`` -> {5, 8})."""
    normalized = normalize_token(token)
    levels = {info.level for info in TYPE_BY_CODE.values() if normalized in info.aliases}
    return frozenset(levels)
