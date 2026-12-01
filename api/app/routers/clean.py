"""``POST /clean/address`` — стандартизация адреса в структуру ГАР.

DaData принимает два формата тела:

* массив строк: ``["мск тверская 1"]``;
* объект: ``{"data": ["мск тверская 1"]}``.

Оба поддерживаются. Ответ — массив объектов с полями ГАР в терминах DaData
плюс ``source`` (исходная строка) и ``result`` (нормализованное значение).
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, Request

from addrkit.text.normalize import normalize_query_text

from ..cache import dumps, make_key
from ..dadata.format import clean_value
from ..schemas import CleanAddressRequest, ErrorResponse
from ..security import ApiKeyAuth

logger = logging.getLogger(__name__)

router = APIRouter(tags=["clean"])

# Сколько адресов чистить за один запрос (как у DaData).
MAX_BATCH = 100


from .suggest import get_auth  # noqa: E402 - общая зависимость авторизации


@router.post(
    "/address",
    summary="Стандартизация адресов",
    description=(
        "Принимает массив адресных строк (или `{\"data\": [...]}`) и возвращает "
        "массив стандартизированных адресов в структуре ГАР.\n\n"
        "Нераспознанные адреса возвращаются с `qc = 3` и пустыми полями."
    ),
    response_model=list[dict[str, Any]],
    responses={401: {"model": ErrorResponse}},
)
async def clean_address(
    request: Request,
    body: Annotated[Any, Body()],
    _key: Annotated[str, Depends(get_auth)],
) -> list[dict[str, Any]]:
    """Стандартизировать пакет адресных строк."""
    lines = _extract_lines(body)
    if not lines:
        return []

    cache = request.app.state.cache
    search = request.app.state.search
    results: list[dict[str, Any] | None] = [None] * len(lines)

    # Кеш: одинаковые адреса в пакете не должны ходить в БД дважды.
    pending: list[tuple[int, str, str]] = []
    for index, line in enumerate(lines):
        key = make_key("clean", normalize_query_text(line))
        cached = await cache.get_raw(key) if len(line) >= 3 else None
        if cached is not None:
            results[index] = json.loads(cached)
        else:
            pending.append((index, line, key))

    async def resolve(index: int, line: str, key: str) -> None:
        row = await search.find_one(line)
        payload = (
            clean_value(row, line)
            if row is not None
            else _unrecognized(line)
        )
        results[index] = payload
        if len(line) >= 3:
            await cache.set_raw(key, dumps(payload))

    if pending:
        # Параллелим запросы, но не больше числа соединений в пуле.
        concurrency = max(1, min(len(pending), request.app.state.settings.pool_max_size))
        semaphore = asyncio.Semaphore(concurrency)

        async def guarded(index: int, line: str, key: str) -> None:
            async with semaphore:
                await resolve(index, line, key)

        await asyncio.gather(*(guarded(*item) for item in pending))

    logger.info(
        "clean",
        extra={"path": "/clean/address", "query": f"{len(lines)} адресов"},
    )
    return [item for item in results if item is not None]


def _extract_lines(body: Any) -> list[str]:
    """Достать список адресов из любого поддерживаемого формата тела."""
    if isinstance(body, list):
        return [str(item) for item in body if str(item).strip()][:MAX_BATCH]
    if isinstance(body, dict):
        data = body.get("data")
        if isinstance(data, list):
            return [str(item) for item in data if str(item).strip()][:MAX_BATCH]
        if isinstance(data, str) and data.strip():
            return [data][:MAX_BATCH]
    if isinstance(body, str) and body.strip():
        return [body]
    return []


def _unrecognized(line: str) -> dict[str, Any]:
    """Ответ для адреса, который не удалось распознать (qc=3 — «не найден»)."""
    return {
        "source": line,
        "result": None,
        "postal_code": None,
        "country": "Россия",
        "region_fias_id": None,
        "region_kladr_id": None,
        "region_with_type": None,
        "region_type": None,
        "region_type_full": None,
        "region": None,
        "area_fias_id": None,
        "area_with_type": None,
        "area": None,
        "city_fias_id": None,
        "city_kladr_id": None,
        "city_with_type": None,
        "city_type": None,
        "city_type_full": None,
        "city": None,
        "settlement_fias_id": None,
        "settlement_with_type": None,
        "settlement": None,
        "street_fias_id": None,
        "street_kladr_id": None,
        "street_with_type": None,
        "street_type": None,
        "street_type_full": None,
        "street": None,
        "house_fias_id": None,
        "house_kladr_id": None,
        "house_type": None,
        "house_type_full": None,
        "house": None,
        "block_type": None,
        "block_type_full": None,
        "block": None,
        "build_type": None,
        "build_type_full": None,
        "build": None,
        "fias_id": None,
        "fias_level": None,
        "kladr_id": None,
        "capital_marker": None,
        "okato": None,
        "oktmo": None,
        "tax_office": None,
        "tax_office_legal": None,
        "timezone": None,
        "geo_lat": None,
        "geo_lon": None,
        "qc_geo": None,
        "qc_complete": 3,
        "qc_house": 3,
        "qc": 3,
        "unparsed_parts": line,
    }
