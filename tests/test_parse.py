"""Тесты разбора адресных запросов (без БД)."""

from __future__ import annotations

import pytest

from addrkit.parse import parse_query, split_city_street


@pytest.mark.parametrize(
    ("query", "city", "street", "house"),
    [
        ("москва тверская 1", "москва", "тверская", "1"),
        ("мск твер", "москва", "твер", None),
        ("спб невский 1", "санкт-петербург", "невский", "1"),
        ("г Москва, ул Тверская, д 1", "москва", "тверская", "1"),
        ("Тверская 1 корп 2", None, "тверская", "1"),
        ("ул Ленина д.5", None, "ленина", "5"),
        ("Ленина 5а", None, "ленина", "5а"),
        ("Тверская улица 10", None, "тверская", "10"),
        ("8 Марта ул 5", None, "8 марта", "5"),
        ("1-я Тверская-Ямская ул 1", None, "1-я тверская-ямская", "1"),
        ("Московская обл г Красногорск ул Ленина 1", "красногорск", "ленина", "1"),
    ],
)
def test_parse_basic(query: str, city: str | None, street: str | None, house: str | None) -> None:
    parsed = parse_query(query)
    assert (parsed.best_city.name if parsed.best_city else None) == city
    assert (parsed.best_street.name if parsed.best_street else None) == street
    assert parsed.house == house


def test_house_parts() -> None:
    parsed = parse_query("г Москва ул Тверская д 1 стр 2")
    assert parsed.house == "1"
    assert parsed.house_parts == {"build": "2"}


def test_premises_are_captured_for_cleaner() -> None:
    parsed = parse_query("ул Ленина 5 кв 3")
    assert parsed.house == "5"
    assert parsed.premises == {"flat": "3"}


def test_village_marker_is_not_a_house() -> None:
    parsed = parse_query("д Солнечное")
    assert parsed.house is None
    assert parsed.settlement[0].name == "солнечное"


def test_region_code_only_at_start() -> None:
    assert parse_query("77 москва тверская 1").region_code == "77"
    # «10» в конце — это дом, а не код региона.
    assert parse_query("Тверская 10").region_code is None
    assert parse_query("Тверская 10").house == "10"


def test_layout_is_fixed_and_synonyms_expanded() -> None:
    parsed = parse_query("vjcrdf ndthcrfz 1")
    assert parsed.layout_fixed is True
    assert parsed.best_city.name == "москва"
    assert parsed.best_street.name == "тверская"


def test_split_city_street_helper() -> None:
    assert split_city_street("москва тверская") == ("москва", "тверская")


def test_two_word_city_without_hyphen() -> None:
    """«санкт петербург невский 1»: два слова — один город, а не «санкт»."""
    parsed = parse_query("санкт петербург невский 1")
    assert parsed.best_city is not None
    # Раздельное написание приводится к форме ГАР: «санкт-петербург».
    assert parsed.best_city.name == "санкт-петербург"
    assert parsed.best_street.name == "невский"
    assert parsed.house == "1"


def test_multiword_city_before_street_marker() -> None:
    """«нижний новгород ул ленина 5»: маркер «ул» не должен съесть город."""
    parsed = parse_query("нижний новгород ул ленина 5")
    assert parsed.best_city.name == "нижний новгород"
    assert parsed.best_street.name == "ленина"
    assert parsed.house == "5"


def test_hyphenated_and_spaced_city_parse_equally() -> None:
    """«санкт-петербург» и «санкт петербург» дают один разбор."""
    hyphen = parse_query("санкт-петербург невский 1")
    spaced = parse_query("санкт петербург невский 1")
    assert hyphen.best_city.name == spaced.best_city.name == "санкт-петербург"
    assert hyphen.best_street.name == spaced.best_street.name == "невский"
