"""Pydantic-модели запросов и ответов DaData.

Модели намеренно «мягкие»: DaData принимает много необязательных полей, а
плагин отправляет их все, включая пустые. Поэтому лишние поля не отвергаются
(``extra="ignore"``), а неизвестные значения границ — смягчаются.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

BoundName = Literal[
    "country", "region", "area", "city", "settlement", "planning", "street", "house"
]


class Bound(BaseModel):
    """Граница подсказки: ``{"value": "street"}`` или просто строка."""

    model_config = ConfigDict(extra="ignore")

    value: str | None = None

    @field_validator("value", mode="before")
    @classmethod
    def _lower(cls, value: Any) -> Any:
        return value.lower() if isinstance(value, str) else value


class Location(BaseModel):
    """Локация для фильтрации подсказок.

    DaData позволяет задать локацию и названием (``region``, ``city``,
    ``street``), и идентификатором (``*_fias_id``, ``*_kladr_id``).
    """

    model_config = ConfigDict(extra="ignore")

    region: str | None = None
    region_type: str | None = None
    region_fias_id: str | None = None
    region_kladr_id: str | None = None
    region_code: str | None = None
    region_with_type: str | None = None
    area: str | None = None
    area_fias_id: str | None = None
    city: str | None = None
    city_fias_id: str | None = None
    city_kladr_id: str | None = None
    settlement: str | None = None
    settlement_fias_id: str | None = None
    street: str | None = None
    street_fias_id: str | None = None
    street_kladr_id: str | None = None
    postal_code: str | None = None


class SuggestRequest(BaseModel):
    """Тело ``POST /suggest/address``."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    query: str = Field(default="", max_length=300, description="Строка поиска")
    count: int = Field(default=10, ge=1, le=20, description="Сколько подсказок вернуть")
    locations: list[Location] | None = Field(default=None, description="Ограничить поиск")
    locations_boost: list[Location] | None = Field(default=None, description="Поднять в выдаче")
    from_bound: Bound | str | None = None
    to_bound: Bound | str | None = None
    restrict_value: bool | str | None = Field(
        default=False, description="Не выходить за пределы `locations`"
    )
    division: str | None = Field(default=None, description="administrative|municipal")
    language: str | None = Field(default="ru", description="Язык ответа (только ru)")
    suggest_type: str | None = None

    @field_validator("query", mode="before")
    @classmethod
    def _strip_query(cls, value: Any) -> Any:
        return value.strip() if isinstance(value, str) else ""

    def as_body(self) -> dict[str, Any]:
        """Привести к словарю для ``filters_from_request``."""
        body: dict[str, Any] = {
            "query": self.query,
            "count": self.count,
            "locations": [
                location.model_dump(exclude_none=True) for location in (self.locations or [])
            ],
            "from_bound": _bound_dict(self.from_bound),
            "to_bound": _bound_dict(self.to_bound),
            "restrict_value": self.restrict_value,
        }
        if self.locations_boost:
            body["locations_boost"] = [
                location.model_dump(exclude_none=True) for location in self.locations_boost
            ]
        return body


def _bound_dict(bound: Bound | str | None) -> dict[str, str] | None:
    if bound is None:
        return None
    if isinstance(bound, str):
        return {"value": bound.lower()}
    return {"value": bound.value} if bound.value else None


class Suggestion(BaseModel):
    """Одна подсказка в формате DaData."""

    value: str
    unrestricted_value: str
    data: dict[str, Any]


class SuggestResponse(BaseModel):
    """Ответ ``POST /suggest/address``."""

    suggestions: list[Suggestion] = Field(default_factory=list)


class PartySuggestRequest(BaseModel):
    """Тело ``POST /suggest/party``."""

    model_config = ConfigDict(extra="ignore")

    query: str = Field(default="", max_length=300)
    count: int = Field(default=10, ge=1, le=20)
    status: list[str] | None = Field(default=None, description="ACTIVE|LIQUIDATING|LIQUIDATED")
    type: str | None = Field(default=None, description="LEGAL|INDIVIDUAL")
    locations: list[Location] | None = None
    branch_type: str | None = Field(default=None, description="MAIN|BRANCH")


class PartyData(BaseModel):
    """Данные компании в терминах DaData."""

    model_config = ConfigDict(extra="allow")

    inn: str
    ogrn: str | None = None
    kpp: str | None = None
    name: dict[str, Any]
    management: dict[str, Any] | None = None
    okved: str | None = None
    okved_type: str | None = None
    state: dict[str, Any]
    address: dict[str, Any] | None = None
    branch_type: str = "MAIN"


class PartySuggestion(BaseModel):
    """Подсказка по компании."""

    value: str
    unrestricted_value: str
    data: PartyData


class PartySuggestResponse(BaseModel):
    suggestions: list[PartySuggestion] = Field(default_factory=list)


class CleanAddressRequest(BaseModel):
    """Тело ``POST /clean/address`` (объектная форма DaData)."""

    model_config = ConfigDict(extra="ignore")

    data: list[str] = Field(default_factory=list)


class ErrorResponse(BaseModel):
    """Ошибка в формате DaData."""

    detail: str
