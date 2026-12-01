"""Тесты текстовых примитивов: нормализация, раскладка, синонимы, типы."""

from __future__ import annotations

import pytest

from addrkit.gar.types import Level, canonical_short, level_of_type, marker_levels
from addrkit.text.layout import fix_layout, layout_score, to_cyrillic_layout, transliterate
from addrkit.text.normalize import normalize, normalize_query_text, tokenize


class TestLayout:
    """Перепутанная раскладка клавиатуры."""

    def test_translates_qwerty_to_cyrillic(self) -> None:
        assert to_cyrillic_layout("ghbdtn") == "привет"

    @pytest.mark.parametrize(
        ("typed", "expected"),
        [
            ("njhyfz", "торная"),       # «тюжная» — кириллица в латинской раскладке
            ("vjcrdf", "москва"),
            ("ytrhfcyjhcrfz", "некраснорская"),   # «я» стоит на клавише «z»
        ],
    )
    def test_fix_layout(self, typed: str, expected: str) -> None:
        assert fix_layout(typed) == expected

    def test_does_not_touch_real_latin(self) -> None:
        # «london» — настоящий латинский текст, его нельзя портить.
        assert fix_layout("london street") == "london street"
        assert layout_score("london") == 0.0

    def test_layout_score_prefers_cyrillic_plausibility(self) -> None:
        assert layout_score("vjcrdf") > 0.5
        assert layout_score("hello") == 0.0

    def test_transliteration(self) -> None:
        assert transliterate("москва") == "moskva"
        assert transliterate("щёлкино").startswith("shh")


class TestNormalize:
    def test_lowercase_yo_and_spaces(self) -> None:
        assert normalize_query_text("  Ёлкино   Улица ") == "елкино улица"

    def test_punctuation_flattened(self) -> None:
        # Запятые и точки не должны мешать сравнению с индексом.
        assert normalize_query_text("Москва, ул. Тверская — д. 1") == "москва ул тверская - д 1"

    def test_synonyms_applied(self) -> None:
        assert normalize("мск").search == "москва"
        assert normalize("спб").search == "санкт-петербург"
        assert normalize("ул Ленина").search == "улица ленина"

    def test_aliases_reduce_to_same_tokens(self) -> None:
        left = normalize("ул Тверская").tokens
        right = normalize("Тверская улица").tokens
        assert set(left) == set(right)

    def test_tokenizer_keeps_numbers_and_slashes(self) -> None:
        assert tokenize("тверская 1/2 корп 3а") == ["тверская", "1/2", "корп", "3а"]


class TestTypeDictionary:
    def test_short_forms(self) -> None:
        assert canonical_short("улица") == "ул"
        assert canonical_short("проспект") == "пр-кт"
        assert canonical_short("ул") == "ул"

    def test_ambiguous_depends_on_level(self) -> None:
        # «д» — это и «деревня» (населённый пункт), и «дом».
        assert canonical_short("дом", level=Level.HOUSE) == "д"
        assert canonical_short("деревня", level=Level.SETTLEMENT) == "д"
        levels = marker_levels("д")
        assert Level.HOUSE in levels and Level.SETTLEMENT in levels

    def test_levels(self) -> None:
        assert level_of_type("г") is Level.CITY
        assert level_of_type("ул") is Level.STREET
        assert level_of_type("обл") is Level.REGION
