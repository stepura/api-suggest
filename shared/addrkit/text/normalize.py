"""Нормализация русских адресных строк.

Единая точка правды: и API, и ETL приводят текст к одной и той же форме,
поэтому индексируемые значения всегда совпадают с нормализованным запросом.

Порядок обработки:

1. Unicode NFKC + замена типографских символов.
2. Исправление раскладки клавиатуры (``njhyfz`` -> ``тюжная``).
3. Приведение к нижнему регистру, ``ё`` -> ``е``.
4. Замена синонимов-аббревиатур на канонические формы (``ул`` -> ``улица``).
5. Схлопывание пунктуации и пробелов.

Модуль чистый и синхронный — его можно использовать в пулах потоков.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from functools import lru_cache

from .layout import fix_layout, transliterate

# Пары «синоним => канонический токен» из synonyms.txt. Здесь — компактное
# ядро, полный словарь подгружается из файла через ``load_synonyms``.
CORE_SYNONYMS: dict[str, str] = {
    "ё": "е",
    "спб": "санкт-петербург",
    "питер": "санкт-петербург",
    "петербург": "санкт-петербург",
    "мск": "москва",
    "улица": "улица",
    "ул": "улица",
    "г": "город",
    "гор": "город",
    "д": "дом",
    "дом": "дом",
    "кв": "квартира",
    "квартира": "квартира",
    "пр": "проспект",
    "пр-т": "проспект",
    "пр-кт": "проспект",
    "просп": "проспект",
    "пер": "переулок",
    "пер-к": "переулок",
    "наб": "набережная",
    "ш": "шоссе",
    "пл": "площадь",
    "б-р": "бульвар",
    "бул": "бульвар",
    "бульв": "бульвар",
    "проезд": "проезд",
    "пр-д": "проезд",
    "мкр": "микрорайон",
    "обл": "область",
    "респ": "республика",
    "р-н": "район",
    "пос": "поселок",
    "п": "поселок",
    "с": "село",
    "дер": "деревня",
    "д": "дом",
    "корп": "корпус",
    "к": "корпус",
    "стр": "строение",
    "с": "строение",
    "лит": "литера",
    "влад": "владение",
    "эт": "этаж",
    "оф": "офис",
    "пом": "помещение",
}

# Токены, которые являются маркерами типа, а не частью названия.
TYPE_MARKERS = frozenset(
    {
        "город", "улица", "дом", "квартира", "проспект", "переулок",
        "набережная", "шоссе", "площадь", "бульвар", "проезд", "микрорайон",
        "область", "республика", "район", "поселок", "село", "деревня",
        "корпус", "строение", "литера", "владение", "этаж", "офис",
        "помещение",
    }
)

_TRANSLATION_TABLE = str.maketrans(
    {
        "–": "-", "—": "-", "―": "-", "‐": "-", "‑": "-",
        "«": '"', "»": '"', "“": '"', "”": '"', "'": '"', "`": '"',
        "\u00a0": " ", "\u2009": " ", "\u200b": "",
    }
)

_TOKEN_RE = re.compile(r"[0-9a-zа-я]+(?:[-/][0-9a-zа-я]+)*")
# Оставляем буквы, цифры, дефисы и слэши: «1/2», «1-й», «творческая-1».
_CLEAN_RE = re.compile(r"[^0-9a-zа-я\-/]+")
_SPACE_RE = re.compile(r"\s+")

_LAYOUT_CACHE_SIZE = 20_000


@dataclass(frozen=True, slots=True)
class NormalizedText:
    """Результат нормализации: исходный и «поисковый» варианты строки."""

    raw: str
    search: str
    tokens: tuple[str, ...]
    translit: str


@lru_cache(maxsize=100_000)
def normalize_token(token: str) -> str:
    """Нормализовать один токен: раскладка, регистр, ё, синонимы."""
    fixed = fix_layout(token)
    lowered = unicodedata.normalize("NFKC", fixed).lower().replace("ё", "е")
    return CORE_SYNONYMS.get(lowered, lowered)


@lru_cache(maxsize=_LAYOUT_CACHE_SIZE)
def normalize_query_text(text: str) -> str:
    """Нормализовать поисковый запрос целиком (без замены синонимов).

    Оставляет только то, что важно для поиска: буквы, цифры и разделители
    номеров (``1/2``, ``1-й``). Запятые, точки и кавычки выбрасываются —
    иначе «Москва, ул. Тверская» не совпадёт с индексом, где пунктуации нет.
    """
    fixed = fix_layout(text)
    folded = unicodedata.normalize("NFKC", fixed).translate(_TRANSLATION_TABLE).lower()
    folded = folded.replace("ё", "е")
    folded = _CLEAN_RE.sub(" ", folded)
    return _SPACE_RE.sub(" ", folded).strip()


def tokenize(text: str) -> list[str]:
    """Разбить нормализованную строку на токены (цифры, буквы, ``1/2``, ``a-1``)."""
    return _TOKEN_RE.findall(text)


def expand_synonyms(tokens: list[str]) -> list[str]:
    """Заменить аббревиатуры каноническими формами (``ул`` -> ``улица``)."""
    return [normalize_token(tok) for tok in tokens]


def normalize(text: str, *, synonyms: bool = True) -> NormalizedText:
    """Полная нормализация строки для индексирования или поиска."""
    search = normalize_query_text(text)
    tokens = tokenize(search)
    if synonyms:
        tokens = expand_synonyms(tokens)
    search = " ".join(tokens)
    return NormalizedText(
        raw=text,
        search=search,
        tokens=tuple(tokens),
        translit=transliterate(search),
    )


def load_synonyms(path: str) -> dict[str, str]:
    """Загрузить словарь синонимов формата ``слева=>справа`` из файла."""
    result: dict[str, str] = {}
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=>" not in line:
                continue
            left, _, right = line.partition("=>")
            left = left.strip().lower().replace("ё", "е")
            right = " ".join(
                normalize_token(part)
                for part in _SPACE_RE.split(right.strip().lower().replace("ё", "е"))
                if part
            )
            if left and right:
                result[left] = right
    return result
