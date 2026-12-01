"""``POST /suggest/address`` — подсказки адресов по мере ввода."""

from __future__ import annotations

import logging
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, Request, Response

from addrkit.parse import parse_query

from ..cache import MIN_QUERY_LENGTH, dumps, make_key
from ..dadata.format import build_value
from ..dadata.format import suggestions as build_suggestions
from ..schemas import ErrorResponse, SuggestRequest, SuggestResponse
from ..search.filters import filters_from_request
from ..search.query import Filters
from ..security import ApiKeyAuth, require_api_key

logger = logging.getLogger(__name__)

router = APIRouter(tags=["suggest"])
# Единая точка авторизации для всех роутеров: зависимость вызывает
# `request.app.state.auth`, поэтому тесты могут подменить экземпляр.
get_auth = require_api_key


@router.post(
    "/address",
    response_model=SuggestResponse,
    response_class=Response,
    summary="Подсказки адресов",
    description=(
        "Возвращает до 20 подсказок адресов РФ по строке запроса.\n\n"
        "Поддерживает опечатки (`масква`), синонимы (`спб`, `мск`, `ул`), "
        "раскладку клавиатуры (`njhyfz`), фильтры `locations`, границы "
        "`from_bound`/`to_bound` и `restrict_value`."
    ),
    responses={401: {"model": ErrorResponse}, 503: {"model": ErrorResponse}},
)
async def suggest_address(
    request: Request,
    body: Annotated[SuggestRequest, Body()],
    _key: Annotated[str, Depends(get_auth)],
) -> Response:
    """Основная ручка подсказок адреса.

    Ответ отдаётся строкой JSON, а не объектом Pydantic: на попадании в кеш
    сериализация не нужна вообще, а схема ответа всё равно описана в
    ``response_model`` (FastAPI валидирует её в тестах и в OpenAPI).
    """
    payload = body.as_body()
    filters = filters_from_request(payload)
    query = body.query

    cache = request.app.state.cache
    cache_key = make_key(
        "addr",
        query.lower(),
        body.count,
        _filters_key(filters),
    )
    if len(query) >= MIN_QUERY_LENGTH:
        cached = await cache.get_raw(cache_key)
        if cached is not None:
            request.state.cache_hit = True
            return Response(content=cached, media_type="application/json")

    parsed = parse_query(query)
    candidates, stats = await request.app.state.search.suggest(parsed, filters, count=body.count)
    # Досыпаем вышестоящие уровни (город, регион) — как DaData, чтобы плагин
    # мог предложить и «г Москва», и «г Москва, ул Тверская».
    candidates = await _with_ancestors(request, candidates, count=body.count)
    payload_out = dumps(build_suggestions(candidates, bounds=filters.bounds))

    if len(query) >= MIN_QUERY_LENGTH:
        await cache.set_raw(cache_key, payload_out)

    request.state.stats = stats
    logger.info(
        "suggest",
        extra={
            "query": query,
            "path": "/suggest/address",
            "duration_ms": round(stats.elapsed_ms, 1),
        },
    )
    return Response(content=payload_out, media_type="application/json")


async def _with_ancestors(
    request: Request, candidates: list, count: int
) -> list:
    """Добавить в конец выдачи уникальные города/регионы найденных объектов.

    DaData всегда отдаёт сверху самые конкретные подсказки, но дополняет их
    родительскими уровнями: по запросу «москва тверская» пользователь видит
    и улицу, и город. Если места в ответе не осталось — ничего не меняем.
    """
    if len(candidates) >= count:
        return candidates
    # Дубликаты определяем по отображаемому адресу (value), а не по `path`:
    # у объекта уровня города в ГАР `path` — «г Москва», у найденной по тому
    # же городу улицы — «г Москва, ул Тверская». Город федерального значения
    # в ГАР есть и как регион (path «обл Санкт-Петербург»), и как город.
    seen = {build_value(candidate.row) for candidate in candidates}
    present_levels = {candidate.level for candidate in candidates}
    parents: list = []
    for candidate in list(candidates):
        row = candidate.row
        region_name = row.get("region_name")
        region_path = _place_value(row, "region")
        if (
            region_name
            and row.get("level") != "region"
            and "region" not in present_levels
            and region_path not in seen
        ):
            seen.add(region_path)
            parents.append(_synthetic_place(row, "region"))
        city_name = row.get("city_name")
        city_path = _place_value(row, "city")
        if (
            city_name
            and city_name != region_name
            and row.get("level") not in {"city", "region"}
            and "city" not in present_levels
            and city_path not in seen
        ):
            seen.add(city_path)
            parents.append(_synthetic_place(row, "city"))
    merged = candidates + parents
    merged.sort(
        key=lambda c: (
            0 if c.match == "exact" else 1 if c.match == "prefix" else 2,
            c.level_order,
            -c.score,
        )
    )
    return merged[:count]


def _place_value(row: dict, level: str) -> str:
    """Отображаемый адрес вышестоящего уровня (так же, как его видит клиент)."""
    if level == "region":
        clone = dict(row)
        clone.update(
            {
                "level": "region",
                "level_order": 1,
                "name": row.get("region_name"),
                "type_short": row.get("region_type") or "обл",
            }
        )
    else:
        clone = dict(row)
        clone.update(
            {
                "level": "city",
                "level_order": 4,
                "name": row.get("city_name"),
                "type_short": row.get("city_type") or "г",
            }
        )
    return build_value(clone)


def _synthetic_place(row: dict, level: str):
    """Построить усечённую строку вышестоящего уровня из строки объекта."""
    from ..search.query import Candidate

    clone = dict(row)
    if level == "region":
        clone.update(
            {
                "level": "region",
                "level_order": 1,
                "name": row.get("region_name"),
                "type_short": row.get("region_type") or "обл",
            }
        )
    else:
        clone.update(
            {
                "level": "city",
                "level_order": 4,
                "name": row.get("city_name"),
                "type_short": row.get("city_type") or "г",
            }
        )
    return Candidate(row=clone, score=0.0, match="exact")


def _filters_key(filters: Filters) -> str:
    """Компактный ключ фильтров для кеша (только значимые поля)."""
    parts = [
        ",".join(filters.region_codes),
        ",".join(filters.region_names),
        ",".join(filters.city_names),
        ",".join(filters.city_fias),
        ",".join(filters.street_names),
        ",".join(filters.bounds),
        filters.restrict_value or "",
    ]
    return "|".join(parts)
