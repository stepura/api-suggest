"""Поисковое ядро: структурированный поиск по ГАР с ранжированием.

Почему PostgreSQL, а не отдельный поисковый движок
--------------------------------------------------
Требования — 100 RPS на 2 ядрах, p95 < 120 мс и < 500 МБ RAM на поиск.
Вынос адресов в Typesense/Manticore стоил бы второго контейнера на 300–500 МБ
(из 4 ГБ коробки ~1 ГБ занят ОС), второй копии данных и синхронизации при
каждом обновлении ГАР. PostgreSQL с ``pg_trgm`` + ``tsvector`` решает ту же
задачу в одном процессе с данными:

* btree ``text_pattern_ops`` — мгновенный префиксный поиск (пользователь печатает);
* GIN ``gin_trgm_ops`` — опечатки и подстроки, аналог ``fuzziness: AUTO``;
* обычный SQL — прозрачное ранжирование по уровням ГАР и актуальности.

Москва (≈250 тыс. объектов) занимает ~250 МБ, вся РФ — ~4 ГБ, поэтому на
коробке разворачивают нужные регионы (``GAR_REGION``); схема не меняется.

Конвейер поиска
---------------
1. **Место.** Из запроса выделяется город/регион/населённый пункт и ищется
   по уровням 1/3/4/5 (exact → prefix → fuzzy).
2. **Улица.** Ищется внутри найденного места; если место не найдено —
   глобально (так работают опечатки в названии города: «масква твирская»).
3. **Дом.** По ``street_guid`` и номеру, с корпусами и строениями.
4. **Ранжирование.** Точное > префикс > опечатка; уровень ГАР; актуальность.

Каждый этап — отдельный метод: их переиспользует ``/clean/address`` и
проверяют тесты.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any, Sequence

import asyncpg

from addrkit.parse import ParsedQuery
from addrkit.text.normalize import normalize

logger = logging.getLogger(__name__)

# Уровни подсказки улиц (всё, что выше дома).
STREET_LEVELS = ("region", "area", "city", "settlement", "planning", "street")
PLACE_LEVELS = ("region", "area", "city", "settlement")

LEVEL_ORDER = {
    "region": 1,
    "area": 3,
    "city": 4,
    "settlement": 5,
    "planning": 6,
    "street": 7,
    "house": 8,
}

# Явный список колонок быстрее ``SELECT *`` и фиксирует контракт с API.
RESULT_COLUMNS = """
    a.id, a.object_guid, a.level, a.level_order, a.name, a.name_norm, a.type_name,
    a.type_short, a.is_actual, a.postal_code, a.region_code, a.region_guid,
    a.region_name, a.region_type, a.region_kladr, a.area_guid, a.area_name,
    a.area_type, a.city_guid, a.city_name, a.city_type, a.city_kladr,
    a.settlement_guid, a.settlement_name, a.settlement_type, a.street_guid,
    a.street_name, a.street_type, a.street_kladr, a.house_type, a.house_number,
    a.house_parts, a.kladr_code, a.oktmo, a.okato, a.okved, a.object_id, a.path
"""

# Максимум кандидатов, которые имеет смысл доставать из БД: больше 25 всё
# равно не попадёт в ответ (count по умолчанию 10, максимум DaData — 20).
CANDIDATE_LIMIT = 60


@dataclass(slots=True)
class Filters:
    """Фильтры DaData, приведённые к тому, что умеет SQL."""

    region_codes: tuple[str, ...] = ()
    region_names: tuple[str, ...] = ()
    city_names: tuple[str, ...] = ()
    city_fias: tuple[str, ...] = ()
    street_names: tuple[str, ...] = ()
    street_fias: tuple[str, ...] = ()
    bounds: tuple[str, ...] = ()
    restrict_value: str | None = None
    only_actual: bool = True

    def merged_with(self, other: "Filters") -> "Filters":
        """Объединить фильтры запроса и найденную область поиска."""
        return Filters(
            region_codes=_union(self.region_codes, other.region_codes),
            region_names=_union(self.region_names, other.region_names),
            city_names=_union(self.city_names, other.city_names),
            city_fias=_union(self.city_fias, other.city_fias),
            street_names=self.street_names,
            street_fias=self.street_fias,
            bounds=self.bounds,
            restrict_value=self.restrict_value,
            only_actual=self.only_actual,
        )


def _union(left: tuple[str, ...], right: tuple[str, ...]) -> tuple[str, ...]:
    if not left:
        return right
    if not right:
        return left
    return left


@dataclass(slots=True)
class Candidate:
    """Кандидат ответа: строка ``addresses`` + рассчитанный рейтинг."""

    row: dict[str, Any]
    score: float = 0.0
    match: str = "fuzzy"          # exact | prefix | fuzzy

    @property
    def level(self) -> str:
        return str(self.row["level"])

    @property
    def level_order(self) -> int:
        return int(self.row["level_order"])

    @property
    def guid(self) -> str:
        return str(self.row["object_guid"])

    @property
    def path(self) -> str:
        return str(self.row.get("path") or "")


@dataclass(slots=True)
class StreetMatch:
    """Найденная улица и точность её совпадения с запросом."""

    row: dict[str, Any]
    kind: str            # exact | prefix | fuzzy


@dataclass(slots=True)
class SearchStats:
    """Диагностика: попадает в лог и в заголовок ``X-Suggest-Stats``."""

    steps: list[str] = field(default_factory=list)
    rows_examined: int = 0
    elapsed_ms: float = 0.0


@dataclass(slots=True)
class PlaceScope:
    """Найденное место: строки ГАР + сужение поиска улиц."""

    rows: list[dict[str, Any]] = field(default_factory=list)
    region_codes: tuple[str, ...] = ()
    city_guids: tuple[str, ...] = ()

    @property
    def empty(self) -> bool:
        return not self.rows


class AddressSearch:
    """Поиск адресных объектов: от токена до подсказки DaData."""

    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    # ------------------------------------------------------------------
    # Публичный API
    # ------------------------------------------------------------------
    async def suggest(
        self,
        parsed: ParsedQuery,
        filters: Filters | None = None,
        count: int = 10,
    ) -> tuple[list[Candidate], SearchStats]:
        """Подобрать подсказки по разобранному запросу."""
        filters = filters or Filters()
        stats = SearchStats()
        started = time.perf_counter()

        scope = PlaceScope()
        if parsed.best_locality or parsed.best_region:
            scope = await self._resolve_place(parsed, filters, stats)
        elif parsed.best_street is not None and len(parsed.tokens) == 1:
            # Одинокое слово может быть названием города с опечаткой («моксва»).
            scope = await self._resolve_place_name(parsed.best_street.name, filters, stats)

        if parsed.house and parsed.has_street and _allows(filters, "house"):
            houses = await self._search_house(parsed, filters, scope, stats)
            if houses:
                stats.elapsed_ms = (time.perf_counter() - started) * 1000
                _log(parsed, stats)
                return _finalize(houses, count), stats

        candidates: list[Candidate] = []
        if parsed.has_street and _allows(filters, "street"):
            candidates = await self._streets_as_candidates(parsed, filters, scope, stats)

        if not candidates and not parsed.has_street:
            candidates = await self._place_candidates(parsed, filters, scope, stats)
        elif not candidates and scope.rows and len(parsed.tokens) <= 1:
            # Запрос состоял из одного слова, которое оказалось городом.
            candidates = [
                Candidate(row=row, match=_stage_by_name(row, [parsed.normalized]))
                for row in scope.rows
            ]

        if not candidates:
            # Последний шанс: нечёткий поиск по всему документу.
            candidates = await self._fuzzy_fallback(parsed, filters, stats)

        if candidates and scope.rows and parsed.best_street is not None:
            # Слово оказалось самим городом: «твер» → б-р Тверской (улица),
            # поэтому к улицам добавляем найденное место. Иначе на «твер»
            # в выдаче не было бы ни Твери, ни Тверской улицы.
            candidates = _prepend_place(candidates, scope.rows)

        candidates = _rank(candidates, parsed, filters)
        stats.elapsed_ms = (time.perf_counter() - started) * 1000
        _log(parsed, stats)
        return candidates[:count], stats

    async def find_one(
        self, query: str, filters: Filters | None = None
    ) -> dict[str, Any] | None:
        """Найти лучший объект по строке (используется ``/clean/address``)."""
        from addrkit.parse import parse_query

        parsed = parse_query(query)
        candidates, _ = await self.suggest(parsed, filters or Filters(), count=1)
        if not candidates:
            return None
        row = dict(candidates[0].row)
        row["_qc"] = quality_code(candidates[0])
        return row

    # ------------------------------------------------------------------
    # Этап 1: место (регион/город/населённый пункт)
    # ------------------------------------------------------------------
    async def _resolve_place(
        self, parsed: ParsedQuery, filters: Filters, stats: SearchStats
    ) -> PlaceScope:
        """Найти город/регион запроса и вычислить область поиска улиц."""
        scope = PlaceScope()
        for candidate in (parsed.best_city, parsed.best_region):
            if candidate is None or len(candidate.name) < 2:
                continue
            rows = await self._lookup_place(candidate.name, filters, stats)
            if rows:
                scope.rows = rows
                break
        else:
            return scope

        scope.region_codes = tuple(
            dict.fromkeys(str(row["region_code"]) for row in scope.rows if row["region_code"])
        )
        scope.city_guids = tuple(
            str(row["city_guid"] or row["object_guid"])
            for row in scope.rows
            if str(row["level"]) in {"city", "settlement"}
        )
        return scope

    async def _resolve_place_name(
        self, name: str, filters: Filters, stats: SearchStats
    ) -> PlaceScope:
        """Найти место по имени, когда в запросе нет явного города."""
        if len(name) < 3:
            return PlaceScope()
        rows = await self._lookup_place(name, filters, stats)
        if not rows:
            return PlaceScope()
        return PlaceScope(
            rows=rows,
            region_codes=tuple(
                dict.fromkeys(str(row["region_code"]) for row in rows if row["region_code"])
            ),
            city_guids=tuple(
                str(row["city_guid"] or row["object_guid"])
                for row in rows
                if str(row["level"]) in {"city", "settlement"}
            ),
        )

    async def _lookup_place(
        self, name: str, filters: Filters, stats: SearchStats
    ) -> list[dict[str, Any]]:
        """Искать место по имени: exact -> prefix -> fuzzy."""
        args: list[Any] = [name]
        clauses = ["a.is_active", "a.level_order = ANY($2::smallint[])"]
        args.append([LEVEL_ORDER[level] for level in PLACE_LEVELS])
        scope_clauses = _filter_clauses(filters, args)
        base_where = " AND ".join([*clauses, *scope_clauses])

        for stage in ("exact", "prefix", "fuzzy"):
            sql = f"""
                SELECT {RESULT_COLUMNS}
                FROM addresses a
                WHERE {base_where} AND {_name_condition(stage, "a.name_norm", "a.name_prefix")}
                ORDER BY
                    (a.name_norm = $1) DESC,
                    a.is_actual DESC,
                    a.level_order,
                    length(a.name)
                LIMIT 20
            """
            async with self._pool.acquire() as conn:
                rows = await conn.fetch(sql, *args)
            stats.rows_examined += len(rows)
            stats.steps.append(f"place-{stage}:{len(rows)}")
            if rows:
                return [dict(row) for row in rows]
        return []

    # ------------------------------------------------------------------
    # Этап 2: улица
    # ------------------------------------------------------------------
    async def _search_streets(
        self, parsed: ParsedQuery, filters: Filters, scope: PlaceScope, stats: SearchStats
    ) -> list[StreetMatch]:
        """Искать улицу внутри найденного места (или глобально)."""
        street = parsed.best_street
        if street is None:
            return []
        tokens = [tok for tok in street.name.split() if len(tok) >= 2] or [street.name]

        # Сначала в пределах города: это самый частый и самый быстрый путь.
        stages = ("exact", "prefix", "fuzzy")
        rows: list[dict[str, Any]] = []
        if not scope.empty:
            for stage in stages:
                rows = await self._streets_query(tokens, filters, scope, stage, stats)
                if rows:
                    break
        if not rows:
            # Не нашли в городе — ищем по всем регионам (город в запросе мог
            # быть с опечаткой: «масква твирская»).
            for stage in stages:
                rows = await self._streets_query(tokens, filters, PlaceScope(), stage, stats)
                if rows:
                    break
        if not rows:
            return []

        matches: list[StreetMatch] = []
        for row in rows:
            name = str(row.get("name_norm") or "")
            if all(token in name.split() or name == token for token in tokens):
                kind = "exact"
            elif name.startswith(tokens[0]) and any(
                token in name for token in tokens
            ):
                kind = "prefix"
            else:
                kind = "fuzzy"
            matches.append(StreetMatch(row=row, kind=kind))
        matches.sort(key=lambda item: (_KIND_ORDER[item.kind], item.row["name"]))
        return matches

    async def _streets_as_candidates(
        self, parsed: ParsedQuery, filters: Filters, scope: PlaceScope, stats: SearchStats
    ) -> list[Candidate]:
        """Улицы в виде кандидатов ответа (когда дома не нужны или не нашлись)."""
        matches = await self._search_streets(parsed, filters, scope, stats)
        return [
            Candidate(
                row=match.row,
                score=float(match.row.get("_score") or 0.0),
                match=match.kind,
            )
            for match in matches
        ]

    async def _streets_query(
        self,
        tokens: Sequence[str],
        filters: Filters,
        scope: PlaceScope,
        stage: str,
        stats: SearchStats,
    ) -> list[dict[str, Any]]:
        """Один SQL-запрос поиска улиц: ``stage`` задаёт способ сравнения."""
        args: list[Any] = []
        clauses = [
            "a.level = 'street'",
            "a.is_active",
            _bound_clause(filters, "street", args),
        ]

        for token in tokens:
            clauses.append(_token_condition(stage, token, args))

        if scope.region_codes:
            args.append(list(scope.region_codes))
            clauses.append(f"a.region_code = ANY(${len(args)}::text[])")
        elif scope.city_guids:
            args.append(list(scope.city_guids))
            clauses.append(f"(a.city_guid = ANY(${len(args)}::uuid[]))")

        clauses.extend(_filter_clauses(filters, args))
        where = " AND ".join(clause for clause in clauses if clause)

        score_expr = _score_expression(tokens, args)
        sql = f"""
            SELECT {RESULT_COLUMNS}, {score_expr} AS _score
            FROM addresses a
            WHERE {where}
            ORDER BY _score DESC, a.is_actual DESC, length(a.name), a.name
            LIMIT 25
        """
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(sql, *args)
        stats.rows_examined += len(rows)
        stats.steps.append(f"street-{stage}:{len(rows)}")
        return [dict(row) for row in rows]

    # ------------------------------------------------------------------
    # Этап 3: дом
    # ------------------------------------------------------------------
    async def _search_house(
        self,
        parsed: ParsedQuery,
        filters: Filters,
        scope: PlaceScope,
        stats: SearchStats,
    ) -> list[Candidate]:
        """Найти дома по найденной улице и номеру."""
        streets = await self._search_streets(parsed, filters, scope, stats)
        street_guids = [
            str(match.row["street_guid"]) for match in streets if match.row.get("street_guid")
        ]
        if not street_guids:
            return []

        rows = await self._fetch_houses(
            street_guids,
            parsed.house or "",
            parsed.house_parts,
            filters,
            stats,
        )
        if not rows:
            return []

        street_scores = {
            str(match.row["street_guid"]): _KIND_SCORE[match.kind] for match in streets
        }
        out: list[Candidate] = []
        for row in rows:
            record = dict(row)
            exact = _house_exact(record, parsed.house or "", parsed.house_parts)
            record["_exact_house"] = exact
            out.append(
                Candidate(
                    row=record,
                    score=_house_score(
                        record, street_scores.get(str(record["street_guid"]), 0.0)
                    ),
                    match="exact" if exact else "fuzzy",
                )
            )
        return out

    async def _fetch_houses(
        self,
        street_guids: Sequence[str],
        house: str,
        parts: dict[str, str],
        filters: Filters,
        stats: SearchStats,
    ) -> list[dict[str, Any]]:
        args: list[Any] = [[str(guid) for guid in street_guids], house]
        clauses = [
            "a.level = 'house'",
            "a.street_guid = ANY($1::uuid[])",
            "a.is_actual",
            "a.house_number = $2",
        ]
        block = parts.get("block")
        build = parts.get("build")
        args.extend([block, build])
        clauses.append(f"($3::text IS NULL OR a.house_parts->>'block' = $3)")
        clauses.append(f"($4::text IS NULL OR a.house_parts->>'build' = $4)")
        clauses.extend(_filter_clauses(filters, args))

        sql = f"""
            SELECT {RESULT_COLUMNS}
            FROM addresses a
            WHERE {' AND '.join(clauses)}
            LIMIT 100
        """
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(sql, *args)

        if not rows and not block and not build:
            # Точного номера нет — пробуем префикс: «1» находит «1А», «1Б».
            args2 = [[str(guid) for guid in street_guids], house + "%"]
            clauses2 = [
                "a.level = 'house'",
                "a.street_guid = ANY($1::uuid[])",
                "a.is_actual",
                "a.house_number LIKE $2",
            ]
            clauses2.extend(_filter_clauses(filters, args2))
            sql2 = f"""
                SELECT {RESULT_COLUMNS}
                FROM addresses a
                WHERE {' AND '.join(clauses2)}
                ORDER BY a.house_number
                LIMIT 50
            """
            async with self._pool.acquire() as conn:
                rows = await conn.fetch(sql2, *args2)

        stats.rows_examined += len(rows)
        stats.steps.append(f"houses:{len(rows)}")
        return [dict(row) for row in rows]

    # ------------------------------------------------------------------
    # Место как результат (когда улицы в запросе нет)
    # ------------------------------------------------------------------
    async def _place_candidates(
        self, parsed: ParsedQuery, filters: Filters, scope: PlaceScope, stats: SearchStats
    ) -> list[Candidate]:
        if scope.rows:
            return [
                Candidate(row=row, match=_stage_by_name(row, [parsed.normalized]))
                for row in scope.rows
            ]
        # Улицы запроса нет, места тоже — вернём всё, что нечётко совпало.
        return await self._fuzzy_fallback(parsed, filters, stats)

    async def _fuzzy_fallback(
        self, parsed: ParsedQuery, filters: Filters, stats: SearchStats
    ) -> list[Candidate]:
        """Нечёткий поиск по всему документу — последний рубеж."""
        tokens = _tokens(parsed)
        if not tokens:
            return []
        args: list[Any] = []
        clauses = ["a.is_active", _bound_clause(filters, None, args)]
        for token in tokens[:3]:
            args.append(token)
            clauses.append(f"a.search_doc_norm LIKE '%' || ${len(args)} || '%'")
        clauses.extend(_filter_clauses(filters, args))
        args.append(CANDIDATE_LIMIT)
        sql = f"""
            SELECT {RESULT_COLUMNS}
            FROM addresses a
            WHERE {' AND '.join(clause for clause in clauses if clause)}
            ORDER BY a.level_order, a.is_actual DESC, length(a.name)
            LIMIT ${len(args)}
        """
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(sql, *args)
        stats.rows_examined += len(rows)
        stats.steps.append(f"fallback:{len(rows)}")
        return [Candidate(row=dict(row), match="fuzzy") for row in rows]


# ----------------------------------------------------------------------
# Построение SQL
# ----------------------------------------------------------------------
def _name_condition(stage: str, exact_column: str, prefix_column: str) -> str:
    """Условие сравнения имени для места: переиспользует ``$1`` (имя)."""
    if stage == "exact":
        return f"{exact_column} = $1"
    if stage == "prefix":
        return f"{prefix_column} LIKE $1 || '%'"
    return f"{prefix_column} % $1 AND similarity({prefix_column}, $1) >= 0.3"


def _token_condition(stage: str, token: str, args: list[Any]) -> str:
    """Условие «один токен запроса совпал с названием улицы»."""
    args.append(token)
    index = len(args)
    if stage == "exact":
        return (
            f"(a.name_norm = ${index} OR a.name_norm LIKE ${index} || ' %' "
            f"OR a.name_norm LIKE '% ' || ${index} "
            f"OR a.name_norm LIKE '% ' || ${index} || ' %')"
        )
    if stage == "prefix":
        return (
            f"(a.name_norm LIKE ${index} || '%' "
            f"OR a.name_norm LIKE '% ' || ${index} || '%')"
        )
    threshold = _trigram_threshold(len(token))
    args.append(threshold)
    return (
        f"(a.name_prefix % ${index} OR a.name_norm LIKE '% ' || ${index} || '%') "
        f"AND similarity(a.name_prefix, ${index}) >= ${len(args)}"
    )


def _score_expression(tokens: Sequence[str], args: list[Any]) -> str:
    """SQL-выражение рейтинга улицы: сумма ``addr_token_score`` по токенам."""
    parts: list[str] = []
    for token in tokens:
        args.append(token)
        parts.append(f"addr_token_score(${len(args)}, a.name_norm)")
    return " + ".join(parts) if parts else "0"


def _bound_clause(filters: Filters, level: str | None, args: list[Any]) -> str:
    """Ограничение по ``from_bound``/``to_bound``."""
    if not filters.bounds:
        return ""
    if level is not None and level not in filters.bounds:
        return "FALSE"
    orders = [LEVEL_ORDER[bound] for bound in filters.bounds]
    args.append(orders)
    return f"a.level_order = ANY(${len(args)}::smallint[])"


def _allows(filters: Filters, level: str) -> bool:
    return not filters.bounds or level in filters.bounds


def _filter_clauses(filters: Filters, args: list[Any]) -> list[str]:
    """Условия из ``locations`` и ``restrict_value``."""
    clauses: list[str] = []
    if filters.region_codes:
        args.append(list(filters.region_codes))
        clauses.append(f"a.region_code = ANY(${len(args)}::text[])")
    elif filters.region_names:
        args.append(list(filters.region_names))
        clauses.append(
            f"(lower(a.region_name) = ANY(${len(args)}::text[]) "
            f"OR a.region_name LIKE ANY(${len(args)}::text[]))"
        )
    if filters.city_fias:
        args.append(list(filters.city_fias))
        clauses.append(f"a.city_guid = ANY(${len(args)}::uuid[])")
    elif filters.city_names:
        args.append(list(filters.city_names))
        clauses.append(
            f"(lower(a.city_name) = ANY(${len(args)}::text[]) "
            f"OR lower(a.settlement_name) = ANY(${len(args)}::text[]))"
        )
    if filters.street_fias:
        args.append(list(filters.street_fias))
        clauses.append(f"a.street_guid = ANY(${len(args)}::uuid[])")
    elif filters.street_names:
        args.append(list(filters.street_names))
        clauses.append(f"lower(a.street_name) = ANY(${len(args)}::text[])")
    if filters.restrict_value:
        args.append(normalize(filters.restrict_value).search)
        clauses.append(
            f"(a.search_doc_norm LIKE '%' || ${len(args)} || '%' "
            f"OR lower(a.path) LIKE '%' || ${len(args)} || '%')"
        )
    if not filters.only_actual:
        clauses.append("TRUE")      # явно разрешено и неактуальное
    return clauses


# ----------------------------------------------------------------------
# Ранжирование и утилиты
# ----------------------------------------------------------------------
def _tokens(parsed: ParsedQuery) -> list[str]:
    """Содержательные токены запроса в порядке приоритета."""
    out: list[str] = []
    # Самый конкретный уровень — последним: ранжирование смотрит на него.
    for candidate in (
        *parsed.region,
        *parsed.city,
        *parsed.settlement,
        *parsed.street,
    ):
        for token in candidate.name.split():
            if len(token) >= 2 and token not in out:
                out.append(token)
    if not out:
        out = [tok for tok in parsed.tokens if len(tok) >= 2]
    return out


def _trigram_threshold(length: int) -> float:
    """Порог триграммного сходства: короткие слова требуют большей точности."""
    if length <= 4:
        return 0.3
    if length <= 8:
        return 0.35
    return 0.4


_KIND_ORDER = {"exact": 0, "prefix": 1, "fuzzy": 2}
_KIND_SCORE = {"exact": 100.0, "prefix": 60.0, "fuzzy": 20.0}


def _stage_by_name(row: dict[str, Any], tokens: Sequence[str]) -> str:
    """Определить вид совпадения по последнему токену запроса."""
    if not tokens:
        return "fuzzy"
    name = str(row.get("name_norm") or row.get("name") or "").lower()
    token = tokens[-1].lower()
    if name == token:
        return "exact"
    if name.startswith(token):
        return "prefix"
    return "fuzzy"


def _house_exact(row: dict[str, Any], house: str, parts: dict[str, str]) -> bool:
    own = row.get("house_parts") or {}
    if isinstance(own, str):
        import json

        own = json.loads(own)
    return (
        str(row.get("house_number")) == house
        and (not parts.get("block") or own.get("block") == parts["block"])
        and (not parts.get("build") or own.get("build") == parts["build"])
    )


def _house_score(row: dict[str, Any], street_score: float) -> float:
    """Рейтинг дома: точный номер выше корпусов, неактуальные — внизу."""
    score = 60.0 + min(street_score, 300.0) / 10
    parts = row.get("house_parts") or {}
    if isinstance(parts, str):
        import json

        parts = json.loads(parts)
    if row.get("_exact_house"):
        score += 20.0
    if not parts.get("block") and not parts.get("build"):
        score += 6.0            # дом без корпуса — самый «чистый» вариант
    elif parts.get("build"):
        score -= 4.0
    else:
        score -= 2.0
    if len(str(row.get("house_number") or "")) > 2:
        score -= 1.0
    if not row["is_actual"]:
        score -= 50.0
    return score


def _rank(
    candidates: list[Candidate], parsed: ParsedQuery, filters: Filters
) -> list[Candidate]:
    """Итоговое ранжирование: точность, уровень, актуальность, длина."""
    tokens = _tokens(parsed)
    for candidate in candidates:
        candidate.score += _object_score(candidate.row, tokens, parsed)
        if candidate.match == "fuzzy" and candidate.score > 0:
            candidate.score -= 8.0       # уступаем точным совпадениям

    candidates.sort(
        key=lambda c: (
            -round(c.score, 3),
            not c.row["is_actual"],
            c.level_order,
            len(str(c.row["name"])),
            str(c.row.get("path") or ""),
        )
    )
    # Одинаковые значения (регион и город с тем же названием) не дублируем.
    seen: set[tuple[str, str]] = set()
    unique: list[Candidate] = []
    for candidate in candidates:
        key = (candidate.path, candidate.level)
        if key in seen:
            continue
        seen.add(key)
        unique.append(candidate)
    return unique


def _object_score(row: dict[str, Any], tokens: list[str], parsed: ParsedQuery) -> float:
    """Рейтинг объекта по уровням ГАР.

    Приоритеты, по убыванию влияния:

    1. полное совпадение названия с токеном запроса;
    2. префиксное совпадение (пользователь ещё печатает);
    3. уровень, который искали: если в запросе есть улица — улица важнее города;
    4. актуальность записи ГАР;
    5. наличие домов на улице.
    """
    name = str(row.get("name_norm") or row.get("name") or "").lower()
    score = 0.0

    if tokens:
        best = tokens[-1]
        if name == best:
            score += 60.0
        elif name.startswith(best):
            score += 42.0
        elif best in name:
            score += 22.0
        else:
            score += 12.0 * sum(1 for tok in tokens if tok in name) / len(tokens)

    level = str(row["level"])
    if parsed.has_street:
        score += 14.0 if level == "street" else 0.0
        if level in {"region", "city"} and not parsed.best_city:
            score += 2.0
    else:
        # Запрос без улицы: показываем сверху крупные уровни, как DaData.
        score += {"region": 16.0, "city": 20.0, "settlement": 18.0, "area": 10.0}.get(level, 0.0)

    if parsed.best_city and name == parsed.best_city.name:
        score += 6.0
    if not row["is_actual"]:
        score -= 40.0
    return score


def _prepend_place(candidates: list[Candidate], place_rows: list[dict[str, Any]]) -> list[Candidate]:
    """Добавить найденный город/регион в выдачу, если его там ещё нет.

    Дубликаты отсекаются по отображаемому адресу: у Москвы в ГАР две строки
    (регион и город), и обе выглядят как «г Москва».
    """
    from ..dadata.format import build_value

    present = {build_value(candidate.row) for candidate in candidates}
    extra: list[Candidate] = []
    for row in place_rows:
        value = build_value(row)
        if value in present:
            continue
        present.add(value)
        extra.append(
            Candidate(
                row=row,
                score=max((c.score for c in candidates), default=0.0),
                match="prefix" if len(str(row.get("name") or "")) <= 4 else "exact",
            )
        )
    return extra + candidates


def _finalize(candidates: list[Candidate], count: int) -> list[Candidate]:
    """Отсортировать промежуточную выдачу (дома) и обрезать."""
    candidates.sort(
        key=lambda c: (
            -round(c.score, 3),
            not c.row["is_actual"],
            c.level_order,
            str(c.row.get("house_number") or ""),
        )
    )
    seen: set[str] = set()
    unique: list[Candidate] = []
    for candidate in candidates:
        if candidate.path in seen:
            continue
        seen.add(candidate.path)
        unique.append(candidate)
    return unique[:count]


def quality_code(candidate: Candidate) -> int:
    """Код качества DaData: 0 — точное, 1 — частичное, 2 — приблизительное."""
    return {"exact": 0, "prefix": 1}.get(candidate.match, 2)


def _log(parsed: ParsedQuery, stats: SearchStats) -> None:
    logger.debug(
        "suggest q=%r steps=%s rows=%d ms=%.1f",
        parsed.query,
        stats.steps,
        stats.rows_examined,
        stats.elapsed_ms,
    )
