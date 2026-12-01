# Справочник API

Базовый URL: `http://<host>:8000`. Полная интерактивная документация —
`/docs` (Swagger UI), `/redoc`, машинная схема — `/openapi.json`.

## Авторизация

Любой из вариантов:

```http
Authorization: Token <API_KEY>
X-Api-Key: <API_KEY>
X-Secret: <API_KEY>          # устаревший, для старых интеграций
```

Ответ без ключа — `401`, с неверным — `401`. Тело ошибки:

```json
{"detail": "Неверный или отсутствующий API-ключ"}
```

## POST /suggest/address

### Тело запроса

| Поле | Тип | По умолчанию | Описание |
|---|---|---|---|
| `query` | string | `""` | Строка поиска (до 300 символов) |
| `count` | int | `10` | 1–20 |
| `locations` | array | `null` | Ограничение поиска |
| `locations_boost` | array | `null` | Приоритетные локации (принимаются) |
| `from_bound` | `{"value": …}` | `null` | Нижняя граница уровня |
| `to_bound` | `{"value": …}` | `null` | Верхняя граница уровня |
| `restrict_value` | bool/string | `false` | Не выходить за `locations` |

Уровни для границ: `country`, `region`, `area`, `city`, `settlement`,
`planning`, `street`, `house`.

Поля локации: `region`, `region_fias_id`, `region_kladr_id`, `region_code`,
`area`, `area_fias_id`, `city`, `city_fias_id`, `settlement`,
`settlement_fias_id`, `street`, `street_fias_id`, `postal_code`.

### Ответ

```json
{
  "suggestions": [
    {
      "value": "г Москва, ул Тверская, д 1",
      "unrestricted_value": "125009, г Москва, ул Тверская, д 1",
      "data": { "…": "полный набор полей DaData / ГАР" }
    }
  ]
}
```

Ключевые поля `data`: `postal_code`, `country`, `region_fias_id`,
`region_kladr_id`, `region`, `region_type`, `city`, `city_fias_id`,
`street`, `street_fias_id`, `street_type`, `house`, `house_fias_id`,
`block`, `build`, `fias_id`, `fias_level`, `kladr_id`, `okato`, `oktmo`,
`tax_office`, `timezone`, `geo_lat` (null), `geo_lon` (null), `qc`.

`qc` = 0 — точное совпадение, 1 — частичное (префикс), 2 — приблизительное.

### Ошибки

| Код | Когда |
|---|---|
| 401 | Нет или неверный ключ |
| 422 | `count` вне 1–20, тело не соответствует схеме |
| 429 | Превышен `RATE_LIMIT_RPS` |
| 503 | База недоступна |

## POST /clean/address

Тело — массив строк **или** объект `{"data": ["…"]}`, до 100 адресов.

```json
["мск тверская 1", "спб невский 1"]
```

Ответ — массив той же длины и порядка:

```json
[
  {
    "source": "мск тверская 1",
    "result": "г Москва, ул Тверская, д 1",
    "postal_code": "125009",
    "country": "Россия",
    "region": "Москва",
    "city": "Москва",
    "street": "Тверская",
    "street_type": "ул",
    "house": "1",
    "block": null,
    "fias_id": "…",
    "fias_level": 8,
    "kladr_id": "…",
    "qc": 0
  }
]
```

`qc`: 0 — точный адрес, 1–2 — частично распознан, **3 — не найден**
(`result: null`).

## POST /suggest/party

| Поле | Тип | Описание |
|---|---|---|
| `query` | string | Название, ИНН или ОГРН |
| `count` | int | 1–20 |
| `status` | array | `ACTIVE`, `LIQUIDATING`, `LIQUIDATED` |
| `branch_type` | string | `MAIN`, `BRANCH` |
| `locations` | array | Ограничение по региону |

```json
{
  "suggestions": [
    {
      "value": "ПАО СБЕРБАНК",
      "unrestricted_value": "ПУБЛИЧНОЕ АКЦИОНЕРНОЕ ОБЩЕСТВО \"СБЕРБАНК РОССИИ\"",
      "data": {
        "inn": "7736050003",
        "ogrn": "1027700132195",
        "kpp": "773601001",
        "name": {"full_with_opf": "…", "short_with_opf": "…"},
        "management": {"name": "…", "post": "…"},
        "okved": "64.19",
        "state": {"status": "ACTIVE"},
        "address": {"value": "…", "data": {}},
        "branch_type": "MAIN",
        "type": "LEGAL"
      }
    }
  ]
}
```

## Служебные ручки

| Метод | Путь | Ответ |
|---|---|---|
| GET | `/health` | `{"status":"ok","uptime_s":…}` |
| GET | `/ready` | `{"status":"ok","checks":{"postgres":true,"addresses":N,…}}`, 503 при проблемах |
| GET | `/metrics` | Prometheus text |
| GET | `/stats` | `{"levels":{…},"total":N,"regions":[…]}` |
| GET | `/docs` | Swagger UI |

## Заголовки ответа

| Заголовок | Значение |
|---|---|
| `X-Request-Duration` | Время обработки запроса |
| `Access-Control-Allow-Origin` | CORS для плагина |

## Примеры

```bash
# Опечатка в городе и улице
curl -s -X POST :8000/suggest/address -H "Authorization: Token $K" \
  -H 'Content-Type: application/json' \
  -d '{"query":"масква твирская 1","count":1}'

# Синоним «спб» + фильтр по региону
curl -s -X POST :8000/suggest/address -H "Authorization: Token $K" \
  -H 'Content-Type: application/json' \
  -d '{"query":"спб невский","locations":[{"region":"санкт-петербург"}]}'

# Только улицы, без домов
curl -s -X POST :8000/suggest/address -H "Authorization: Token $K" \
  -H 'Content-Type: application/json' \
  -d '{"query":"москва тверская 1","to_bound":{"value":"street"}}'

# Пакетная чистка
curl -s -X POST :8000/clean/address -H "Authorization: Token $K" \
  -H 'Content-Type: application/json' \
  -d '{"data":["мск тверская 1","спб невский 1"]}'
```
