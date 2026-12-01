"""``POST /suggest/party`` — подсказки по юридическим лицам (ЕГРЮЛ).

Ручка опциональная: она работает, если в БД загружена таблица ``parties``
(``etl/egrul_loader.py``). Если таблица пуста — честный пустой ответ, а не
ошибка: плагин DaData так же переживает отсутствие данных.

Формат ответа повторяет DaData: ``value`` — короткое название, ``data`` —
реквизиты (``inn``, ``ogrn``, ``name``, ``management``, ``state``, ``address``).
"""

from __future__ import annotations

import json
import logging
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, Request

from addrkit.text.normalize import normalize_query_text, tokenize

from ..cache import make_key
from ..schemas import ErrorResponse, PartySuggestRequest, PartySuggestResponse
from ..security import ApiKeyAuth

logger = logging.getLogger(__name__)

router = APIRouter(tags=["party"])


from .suggest import get_auth  # noqa: E402 - общая зависимость авторизации

_SEARCH_SQL = """
    SELECT p.*
    FROM parties p
    WHERE (
            p.inn = $1
         OR p.ogrn = $1
         OR p.name_prefix LIKE $2 || '%'
         OR p.name_prefix LIKE '%' || $2 || '%'
         OR p.name_prefix % $2
      )
      AND ($3::text[] IS NULL OR p.status = ANY($3::text[]))
      AND ($4::text IS NULL OR p.branch_type = $4)
      AND ($5::text IS NULL OR p.region_code = $5)
    ORDER BY
        (p.inn = $1) DESC,
        (p.ogrn = $1) DESC,
        (p.name_prefix = $2) DESC,
        (p.name_prefix LIKE $2 || '%') DESC,
        (p.status = 'ACTIVE') DESC,
        similarity(p.name_prefix, $2) DESC,
        length(p.name_prefix)
    LIMIT $6
"""


@router.post(
    "/party",
    response_model=PartySuggestResponse,
    summary="Подсказки по организациям",
    description=(
        "Поиск юрлиц по ИНН, ОГРН или названию. Требует загруженного ЕГРЮЛ "
        "(`make load-egrul`)."
    ),
    responses={401: {"model": ErrorResponse}},
)
async def suggest_party(
    request: Request,
    body: Annotated[PartySuggestRequest, Body()],
    _key: Annotated[str, Depends(get_auth)],
) -> PartySuggestResponse:
    """Подсказки по компаниям в формате DaData."""
    query = body.query.strip()
    if not query:
        return PartySuggestResponse(suggestions=[])

    cache = request.app.state.cache
    region = _region_code(body)
    statuses = body.status or None
    cache_key = make_key(
        "party", query.lower(), body.count, ",".join(statuses or []),
        body.branch_type or "", region or "",
    )
    if len(query) >= 3:
        cached = await cache.get(cache_key)
        if cached is not None:
            return PartySuggestResponse(**cached)

    digits = "".join(ch for ch in query if ch.isdigit())
    normalized = " ".join(tokenize(normalize_query_text(query)))
    pool = request.app.state.pool
    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                _SEARCH_SQL,
                digits if len(digits) in {9, 10, 12, 13, 15} else "",
                normalized,
                statuses,
                body.branch_type,
                region,
                body.count,
            )
    except Exception as exc:  # noqa: BLE001 - таблицы может не быть
        logger.warning("Поиск по компаниям недоступен: %s", exc)
        return PartySuggestResponse(suggestions=[])

    response = {"suggestions": [_build_suggestion(row) for row in rows]}
    if len(query) >= 3:
        await cache.set(cache_key, response)
    return PartySuggestResponse(**response)


def _build_suggestion(row: Any) -> dict[str, Any]:
    """Собрать подсказку компании в формате DaData."""
    record = dict(row)
    short = record.get("name_short") or record.get("name_full") or ""
    address_gar = record.get("address_gar") or {}
    if isinstance(address_gar, str):
        address_gar = json.loads(address_gar)
    status = str(record.get("status") or "ACTIVE")
    data: dict[str, Any] = {
        "inn": record["inn"],
        "kpp": record.get("kpp"),
        "ogrn": record.get("ogrn"),
        "name": {
            "full_with_opf": record.get("name_full"),
            "short_with_opf": short,
            "full": record.get("name_full"),
            "short": short,
        },
        "management": (
            {
                "name": record.get("management_name"),
                "post": record.get("management_post") or "Генеральный директор",
            }
            if record.get("management_name")
            else None
        ),
        "okved": record.get("okved"),
        "okved_type": record.get("okved_type"),
        "state": {
            "status": status,
            "actuality_date": None,
            "registration_date": None,
            "liquidation_date": None,
        },
        "address": {
            "value": record.get("address_value"),
            "unrestricted_value": record.get("address_value"),
            "data": address_gar,
        }
        if record.get("address_value")
        else None,
        "branch_type": record.get("branch_type") or "MAIN",
        "branch_count": 0,
        "type": "LEGAL",
    }
    value = short or record["inn"]
    return {
        "value": value,
        "unrestricted_value": record.get("name_full") or value,
        "data": data,
    }


def _region_code(body: PartySuggestRequest) -> str | None:
    """Код региона из первой локации (если задана)."""
    from ..search.filters import REGION_CODE_BY_NAME

    for location in body.locations or []:
        if location.region_code:
            return location.region_code
        if location.region_kladr_id:
            return location.region_kladr_id[:2]
        if location.region:
            normalized = normalize_query_text(location.region)
            code = REGION_CODE_BY_NAME.get(normalized.split(" ")[0])
            if code:
                return code
    return None
