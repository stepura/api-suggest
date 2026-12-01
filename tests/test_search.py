"""Приёмочные тесты поиска: опечатки, синонимы, ранжирование, скорость.

Каждый тест проверяет поведение, которое клиент видит через HTTP-API,
но на уровне поискового движка — так падения локализуются быстрее.
"""

from __future__ import annotations

import time

import pytest

from addrkit.parse import parse_query
from api.app.dadata.format import build_value, suggestions
from api.app.search.filters import filters_from_request
from api.app.search.query import Filters

pytestmark = pytest.mark.db


@pytest.fixture(autouse=True)
def _require_db(pool) -> None:
    """Пропустить, если БД недоступна (фикстура pool уже сделает skip)."""


def _values(candidates) -> list[str]:
    return [candidate.row["path"] for candidate in candidates]


async def test_typo_in_city_and_street(search) -> None:
    """«масква твирская 1» находит Москву и Тверскую (две опечатки)."""
    parsed = parse_query("масква твирская 1")
    candidates, stats = await search.suggest(parsed, Filters(), count=5)
    assert candidates, f"ничего не найдено, шаги: {stats.steps}"
    top = candidates[0].row
    assert top["region_name"] == "Москва"
    assert top["street_name"] == "Тверская"
    assert top["house_number"] == "1"


async def test_typo_permutation(search) -> None:
    """Перестановка букв «моксва» — тоже опечатка (Левенштейн = 2)."""
    parsed = parse_query("моксва тверская 1")
    candidates, _ = await search.suggest(parsed, Filters(), count=3)
    assert candidates
    assert candidates[0].row["region_name"] == "Москва"


async def test_synonym_spb(search) -> None:
    """«спб невский 1» -> «г Санкт-Петербург, пр-кт Невский, д 1» (синонимы)."""
    parsed = parse_query("спб невский 1")
    candidates, _ = await search.suggest(parsed, Filters(), count=5)
    assert candidates
    top = candidates[0].row
    assert top["region_name"] == "Санкт-Петербург"
    assert top["street_name"] == "Невский"
    assert top["street_type"] == "пр-кт"
    assert top["house_number"] == "1"


async def test_synonym_msk_and_abbreviations(search) -> None:
    """«мск твер ул» — «мск» -> Москва, «твер» — префикс, «ул» — тип."""
    parsed = parse_query("мск твер ул")
    candidates, _ = await search.suggest(parsed, Filters(), count=5)
    assert candidates
    assert any("Тверская" in candidate.row["path"] for candidate in candidates)


async def test_house_ranking_one_over_ten(search) -> None:
    """«москва тверская 1» ранжирует дом 1 выше дома 10 и выше корпусов."""
    parsed = parse_query("москва тверская 1")
    candidates, _ = await search.suggest(parsed, Filters(), count=10)
    values = _values(candidates)
    assert values, "подсказки пусты"
    first = candidates[0].row
    assert first["house_number"] == "1"
    assert not (first["house_parts"] or {}), "дом без корпуса должен быть выше"
    # Дома «10» в выдаче быть не должно вовсе: он не совпадает по номеру.
    assert all(candidate.row["house_number"] != "10" for candidate in candidates)


async def test_prefix_suggestions_while_typing(search) -> None:
    """Пока пользователь печатает, подсказки идут по префиксу."""
    parsed = parse_query("москва твер")
    candidates, stats = await search.suggest(parsed, Filters(), count=10)
    assert candidates
    names = {candidate.row["street_name"] for candidate in candidates}
    assert "Тверская" in names
    assert all("street-prefix" in step or "street-exact" in step for step in stats.steps if "street" in step)


async def test_single_word_city(search) -> None:
    """Одно слово «москва» — это город, а не улица."""
    parsed = parse_query("москва")
    candidates, _ = await search.suggest(parsed, Filters(), count=5)
    assert candidates
    assert candidates[0].row["level"] in {"region", "city"}
    assert candidates[0].row["name"] == "Москва"


async def test_locations_filter_limits_region(search) -> None:
    """`locations: [{region: "московская"}]` не пускает другие регионы."""
    filters = filters_from_request(
        {"locations": [{"region": "московская"}]}
    )
    parsed = parse_query("ленина 5")
    candidates, _ = await search.suggest(parsed, filters, count=10)
    assert candidates
    assert {candidate.row["region_code"] for candidate in candidates} == {"50"}


async def test_bounds_city_to_street(search) -> None:
    """`from_bound`/`to_bound` = city..street: домов в выдаче нет."""
    filters = filters_from_request(
        {"from_bound": {"value": "city"}, "to_bound": {"value": "street"}}
    )
    parsed = parse_query("москва тверская 1")
    candidates, _ = await search.suggest(parsed, filters, count=10)
    assert candidates
    assert all(candidate.row["level"] != "house" for candidate in candidates)


async def test_restrict_value(search) -> None:
    """`restrict_value` ограничивает поиск уже выбранным адресом."""
    filters = filters_from_request({"restrict_value": "г Москва"})
    parsed = parse_query("тверская 1")
    candidates, _ = await search.suggest(parsed, filters, count=5)
    assert candidates
    assert all(candidate.row["region_name"] == "Москва" for candidate in candidates)


async def test_house_with_block(search) -> None:
    """Корпус учитывается: «тверская 1 к 2» находит именно корпус 2."""
    parsed = parse_query("москва тверская 1 к 2")
    candidates, _ = await search.suggest(parsed, Filters(), count=5)
    assert candidates
    top = candidates[0].row
    assert top["house_number"] == "1"
    assert (top["house_parts"] or {}).get("block") == "2"


async def test_unknown_street_returns_nothing(search) -> None:
    """Несуществующая улица не даёт ложных подсказок."""
    parsed = parse_query("москва щукаревская 999")
    candidates, _ = await search.suggest(parsed, Filters(), count=5)
    assert all(candidate.row.get("street_name") != "Щукаревская" for candidate in candidates)


async def test_response_time_under_150ms(search) -> None:
    """p95 подсказки < 150 мс на прогретых запросах (требование приёмки)."""
    queries = [
        "москва тверская 1",
        "спб невский 10",
        "ленина 5",
        "масква твирская",
        "мск твер",
        "невский",
        "москва арбат 7",
        "красногорск ленина",
    ]
    # Прогрев: первый запрос наполняет кеши планировщика.
    for query in queries:
        await search.suggest(parse_query(query), Filters(), count=10)

    durations: list[float] = []
    for query in queries * 3:
        started = time.perf_counter()
        await search.suggest(parse_query(query), Filters(), count=10)
        durations.append((time.perf_counter() - started) * 1000)

    durations.sort()
    p95 = durations[int(len(durations) * 0.95) - 1]
    assert p95 < 150, f"p95 = {p95:.1f} мс, все замеры: {[round(d, 1) for d in durations]}"


async def test_city_is_not_duplicated_in_suggestions(search) -> None:
    """По «москва тверская» город приходит один раз, а не дважды."""
    candidates, _ = await search.suggest(parse_query("москва тверская"), Filters(), count=10)
    values = [build_value(candidate.row) for candidate in candidates]
    assert len(values) == len(set(values)), values
    assert sum(1 for value in values if value == "г Москва") == 1


async def test_federal_city_is_single_region_suggestion(search) -> None:
    """Город федерального значения — один объект уровня региона, а не пара."""
    candidates, _ = await search.suggest(
        parse_query("обл санкт-петербург"), Filters(), count=10
    )
    payload = suggestions(candidates)
    values = [item["value"] for item in payload["suggestions"]]
    assert values.count("г Санкт-Петербург") == 1
    assert payload["suggestions"][0]["data"]["region_type"] == "г"
    assert payload["suggestions"][0]["data"]["region_type_full"] == "город"


async def test_two_word_city_finds_house(search) -> None:
    """Город, написанный без дефиса, всё равно находит дом."""
    candidates, _ = await search.suggest(
        parse_query("санкт петербург невский 1"), Filters(), count=5
    )
    values = [candidate.path for candidate in candidates]
    assert values and values[0] == "г Санкт-Петербург, пр-кт Невский, д 1"
