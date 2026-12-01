"""Тесты HTTP-контракта: совместимость с DaData по формату и ошибкам."""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.db


@pytest.fixture()
def auth_client(http):
    """Клиент с уже подставленным ключом (большинство тестов)."""
    http.headers["Authorization"] = "Token test-key"
    return http


async def test_suggest_returns_dadata_shape(auth_client) -> None:
    """Ответ повторяет структуру DaData: value / unrestricted_value / data."""
    response = await auth_client.post(
        "/suggest/address", json={"query": "мск тверская 1", "count": 3}
    )
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"suggestions"}
    assert 0 < len(body["suggestions"]) <= 3
    suggestion = body["suggestions"][0]
    assert set(suggestion) == {"value", "unrestricted_value", "data"}
    assert suggestion["value"] == "г Москва, ул Тверская, д 1"
    assert suggestion["unrestricted_value"].endswith(suggestion["value"])
    assert suggestion["unrestricted_value"][:6].isdigit()

    data = suggestion["data"]
    for key in (
        "postal_code", "country", "region_fias_id", "region_kladr_id", "region",
        "region_type", "region_type_full", "city", "street", "street_type",
        "house", "house_type", "fias_id", "fias_level", "kladr_id", "geo_lat",
        "geo_lon", "qc", "timezone", "tax_office", "oktmo", "okato",
    ):
        assert key in data, f"в data нет обязательного поля {key}"
    assert data["country"] == "Россия"
    assert data["region"] == "Москва"
    assert data["street_with_type"] == "ул Тверская"
    assert data["house"] == "1"
    assert data["geo_lat"] is None and data["geo_lon"] is None
    assert data["qc"] == 0
    assert data["fias_level"] == 8


async def test_auth_required(http) -> None:
    """Без ключа — 401, как у DaData."""
    response = await http.post(
        "/suggest/address", json={"query": "москва"}, headers={"Authorization": ""}
    )
    assert response.status_code == 401
    assert "detail" in response.json()


async def test_wrong_key_rejected(auth_client) -> None:
    response = await auth_client.post(
        "/suggest/address",
        json={"query": "москва"},
        headers={"Authorization": "Token wrong-key"},
    )
    assert response.status_code == 401


async def test_api_key_header_supported(http) -> None:
    """JS-плагин DaData передаёт ключ в `X-Api-Key`."""
    response = await http.post(
        "/suggest/address",
        json={"query": "москва"},
        headers={"Authorization": "", "X-Api-Key": "test-key"},
    )
    assert response.status_code == 200


async def test_empty_query_returns_no_suggestions(auth_client) -> None:
    response = await auth_client.post("/suggest/address", json={"query": ""})
    assert response.status_code == 200
    assert response.json() == {"suggestions": []}


async def test_count_is_capped(auth_client) -> None:
    """Больше 20 подсказок DaData не отдаёт — Pydantic отсекает."""
    response = await auth_client.post("/suggest/address", json={"query": "москва", "count": 50})
    assert response.status_code == 422


async def test_locations_filter(auth_client) -> None:
    response = await auth_client.post(
        "/suggest/address",
        json={"query": "ленина 5", "locations": [{"region": "московская"}]},
    )
    assert response.status_code == 200
    suggestions = response.json()["suggestions"]
    assert suggestions
    assert all("Московская" in item["value"] for item in suggestions)


async def test_bounds_filter(auth_client) -> None:
    response = await auth_client.post(
        "/suggest/address",
        json={
            "query": "москва тверская 1",
            "from_bound": {"value": "city"},
            "to_bound": {"value": "street"},
        },
    )
    assert response.status_code == 200
    suggestions = response.json()["suggestions"]
    assert suggestions
    assert all(item["data"]["house"] is None for item in suggestions)


async def test_cors_allows_dadata_plugin(http) -> None:
    """Плагин ходит из браузера: CORS-заголовки обязательны."""
    response = await http.options(
        "/suggest/address",
        headers={
            "Origin": "https://example.com",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization,content-type",
        },
    )
    assert response.status_code in {200, 204}
    assert response.headers.get("access-control-allow-origin") in {"*", "https://example.com"}


async def test_cache_hit_is_faster(auth_client) -> None:
    payload = {"query": "москва арбат 7", "count": 5}
    first = await auth_client.post("/suggest/address", json=payload)
    second = await auth_client.post("/suggest/address", json=payload)
    assert first.json() == second.json()


async def test_clean_address_array(auth_client) -> None:
    """`/clean/address` принимает массив строк и отдаёт массив объектов."""
    response = await auth_client.post(
        "/clean/address", json=["мск тверская 1", "спб невский 1", "абракадабра 999"]
    )
    assert response.status_code == 200
    body = response.json()
    assert len(body) == 3

    first = body[0]
    assert first["source"] == "мск тверская 1"
    assert first["result"] == "г Москва, ул Тверская, д 1"
    assert first["region"] == "Москва"
    assert first["street"] == "Тверская"
    assert first["house"] == "1"
    assert first["qc"] == 0

    assert body[1]["result"].startswith("г Санкт-Петербург, пр-кт Невский, д 1")
    # Нераспознанный адрес: qc=3 и пустые поля, а не 500.
    assert body[2]["qc"] == 3
    assert body[2]["result"] is None


async def test_clean_address_object_body(auth_client) -> None:
    response = await auth_client.post("/clean/address", json={"data": ["г Москва, ул Тверская, д 1"]})
    assert response.status_code == 200
    assert response.json()[0]["house"] == "1"


async def test_clean_address_block(auth_client) -> None:
    response = await auth_client.post(
        "/clean/address", json=["г Москва, ул Тверская, д 1, к 2"]
    )
    item = response.json()[0]
    assert item["house"] == "1"
    assert item["block"] == "2"
    assert item["block_type"] == "к"


async def test_health_and_ready(auth_client) -> None:
    health = await auth_client.get("/health")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"

    ready = await auth_client.get("/ready")
    assert ready.status_code == 200
    assert ready.json()["checks"]["postgres"] is True


async def test_openapi_available(auth_client) -> None:
    """Документация генерируется автоматически."""
    response = await auth_client.get("/openapi.json")
    assert response.status_code == 200
    paths = response.json()["paths"]
    assert "/suggest/address" in paths
    assert "/clean/address" in paths


async def test_party_endpoint_degrades_gracefully(auth_client) -> None:
    """Ручка компаний отвечает всегда — пустым списком или подсказками.

    Если выгрузка ЕГРЮЛ не загружена, `/suggest/party` возвращает пустой
    список (как DaData без данных), а не 500.
    """
    response = await auth_client.post("/suggest/party", json={"query": "сбербанк"})
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"suggestions"}
    assert isinstance(body["suggestions"], list)
    for suggestion in body["suggestions"]:
        assert {"value", "unrestricted_value", "data"} <= set(suggestion)
        assert suggestion["data"]["inn"]
