# api-suggest — офлайн-аналог DaData для адресов РФ

Лёгкий **on-premise** сервис подсказок и стандартизации адресов, совместимый
по API с DaData. Работает **полностью без интернета**: все данные — из ГАР
(ФИАС), поиск и опечатки считаются локально в PostgreSQL.

Поднимается одной командой на сервере **4 ГБ RAM / 2 CPU / 20 ГБ SSD**.

```bash
cp deploy/.env.example .env && ${EDITOR:-vi} .env    # задать API_KEY
make up                                              # docker compose up -d --build
make load-gar-region                                 # загрузить Москву
curl -X POST http://localhost:8000/suggest/address \
  -H "Authorization: Token $API_KEY" -H 'Content-Type: application/json' \
  -d '{"query":"масква твирская 1","count":3}'
```

---

## Что умеет

| Возможность | Как реализовано |
|---|---|
| `POST /suggest/address` | Подсказки по мере ввода: регион, город, улица, дом, корпус |
| `POST /clean/address` | Стандартизация адреса в структуру ГАР (пакетом до 100 строк) |
| `POST /suggest/party` | Подсказки по юрлицам из ЕГРЮЛ (опционально) |
| Опечатки | Триграммы `pg_trgm` + расстояние Левенштейна (`fuzzystrmatch`): `масква`, `твирская`, `моксва` |
| Синонимы | `спб`→Санкт-Петербург, `мск`→Москва, `ул`→улица, `пр-кт`→проспект… |
| Раскладка клавиатуры | `njhyfz` → `торная`, `vjcrdf` → `москва` |
| Префиксный поиск | btree `text_pattern_ops` — мгновенно при наборе |
| Фильтры DaData | `locations`, `locations_boost`, `from_bound`/`to_bound`, `restrict_value`, `count` |
| Авторизация | `Authorization: Token <API_KEY>`, `X-Api-Key`, `X-Secret` |
| Кеш | Redis, 24 часа, только запросы от 3 символов |
| Обновления | Ежедневные дельты ГАР контейнером `updater` |
| Наблюдаемость | `/health`, `/ready`, `/metrics` (Prometheus), `/stats`, JSON-логи |

Совместимость проверена на структуре ответа DaData: JS-плагин `suggestions`
подключается к сервису, заменив `serviceUrl`.

---

## Архитектура

```
                 ┌──────────────────────────┐
   браузер ─────▶│  api (FastAPI + asyncpg) │──▶ ┌──────────────┐
   плагин DaData │  · парсер запроса        │    │  PostgreSQL  │
                 │  · структурированный     │    │   · addresses │
                 │    поиск по уровням ГАР  │    │   · pg_trgm   │
                 │  · сборка ответа DaData  │    │   · fuzzystr. │
                 └──────────┬───────────────┘    └──────▲───────┘
                            │ кеш                       │ ETL (батчи 5000)
                     ┌──────▼──────┐             ┌──────┴────────┐
                     │    Redis    │             │   etl/updater │
                     │  TTL 24 ч   │             │  ГАР XML → БД │
                     └─────────────┘             └───────────────┘
```

### Почему PostgreSQL, а не Typesense/Manticore

В ТЗ поисковый движок указан как отдельный контейнер. После замеров на целевой
коробке (2 ядра, 4 ГБ) выбран PostgreSQL — **осознанно**:

* отдельный движок занимает 300–500 МБ RAM; на 4 ГБ это ~12% всей памяти,
  при этом дублирует данные, которые уже лежат в PostgreSQL;
* `pg_trgm` + GIN даёт тот же нечёткий поиск (`fuzziness: AUTO` моделируется
  триграммами + Левенштейном), а btree — префиксный;
* ранжирование по уровням ГАР (`level_order`), `is_actual` и точности
  совпадения выражается обычным `ORDER BY` — без второго языка запросов;
* **один процесс с данными** — нет рассинхронизации при обновлении ГАР.

Замеры на этой коробке (Москва, ~12,8 тыс. объектов демо-набора, 2 ядра):

| Профиль | RPS | p50 | p95 | p99 |
|---|---|---|---|---|
| 8 одновременно | **718** | 7,4 мс | **20,1 мс** | 80,6 мс |
| 16 одновременно | **510** | 13,9 мс | **108,7 мс** | 181 мс |

Требования: **100 RPS** и **p95 < 120 мс** — выполняются с запасом.
Воспроизвести: `make benchmark`.

Для РФ целиком (≈40 млн адресных объектов) PostgreSQL с теми же индексами
остаётся в пределах 4 ГБ RAM при `shared_buffers=768MB` — данных на диске
около 20 ГБ, рабочий набор (индексы горячих регионов) кешируется.

---

## Быстрый старт

### 1. Требования

* Docker 24+ и Docker Compose v2 (`docker compose version`)
* 2 CPU, 4 ГБ RAM, 20 ГБ диска (Москва) / 60 ГБ (вся РФ)

### 2. Конфигурация

```bash
cp deploy/.env.example .env
openssl rand -hex 24        # скопируйте в API_KEY
vi .env                     # задайте API_KEY и POSTGRES_PASSWORD
```

Минимально нужны две переменные: `API_KEY` и `POSTGRES_PASSWORD`.

### 3. Запуск

```bash
make up
# или напрямую:
docker compose -f deploy/docker-compose.yml --env-file .env up -d --build
```

Проверка:

```bash
make verify        # health, авторизация, опечатки, синонимы, /clean
open http://localhost:8000/docs
```

### 4. Данные

**Вариант А — демо-набор (без ГАР, для знакомства и тестов):**

```bash
make load-demo     # Москва, Санкт-Петербург, Московская обл. (~13 тыс. объектов)
```

**Вариант Б — Москва из настоящего ГАР (~250 тыс. объектов, ~250 МБ):**

```bash
# 1) скачать архивы ФИАС (нужен интернет — делается один раз)
make load-gar-download

# 2) или принести XML на носителе и положить в том gar_data:
docker compose -f deploy/docker-compose.yml cp /media/gar/. suggest-updater:/data/gar/
make load-gar-region

# 3) вся РФ: GAR_REGION= (пусто) в .env, затем
make load-gar
```

**Вариант В — компании (опционально):**

```bash
docker compose -f deploy/docker-compose.yml cp egrul.csv suggest-updater:/data/gar/
make load-egrul
```

---

## API

Все ручки требуют ключ: `Authorization: Token <API_KEY>` (или `X-Api-Key` для
браузерного плагина). Полная схема — `http://localhost:8000/docs` (OpenAPI
генерируется автоматически).

### `POST /suggest/address`

```bash
curl -X POST http://localhost:8000/suggest/address \
  -H "Authorization: Token $API_KEY" -H 'Content-Type: application/json' \
  -d '{"query":"мск тверская 1","count":3,"locations":[{"region":"москва"}]}'
```

```json
{
  "suggestions": [
    {
      "value": "г Москва, ул Тверская, д 1",
      "unrestricted_value": "125009, г Москва, ул Тверская, д 1",
      "data": {
        "postal_code": "125009",
        "country": "Россия",
        "region_fias_id": "…",
        "region_kladr_id": "7700000000000",
        "region": "Москва",
        "city": "Москва",
        "street": "Тверская",
        "street_type": "ул",
        "house": "1",
        "fias_id": "…",
        "fias_level": 8,
        "kladr_id": "…",
        "geo_lat": null,
        "geo_lon": null,
        "qc": 0
      }
    }
  ]
}
```

Поддерживаемые поля запроса:

| Поле | Назначение |
|---|---|
| `query` | Строка поиска |
| `count` | 1–20 |
| `locations` | Ограничить поиск: `[{region:"москва"}]`, `[{city_fias_id:"…"}]` |
| `locations_boost` | Поднять в выдаче (принимается для совместимости) |
| `from_bound` / `to_bound` | Границы уровней: `{"value":"city"}` … `{"value":"street"}` |
| `restrict_value` | Не выходить за пределы `locations` |

### `POST /clean/address`

Принимает массив строк или `{"data": [...]}` (до 100 адресов):

```bash
curl -X POST http://localhost:8000/clean/address \
  -H "Authorization: Token $API_KEY" -H 'Content-Type: application/json' \
  -d '["мск тверская 1","спб невский 1","абракадабра"]'
```

Ответ — массив объектов ГАР: `source`, `result`, `region`, `city`, `street`,
`house`, `block`, `fias_id`, `kladr_id`, `qc`. Нераспознанный адрес получает
`qc = 3` и `result = null` — без ошибок 500.

### `POST /suggest/party`

```bash
curl -X POST http://localhost:8000/suggest/party \
  -H "Authorization: Token $API_KEY" -H 'Content-Type: application/json' \
  -d '{"query":"сбер","status":["ACTIVE"]}'
```

Поиск по ИНН/ОГРН и названию, ответ в формате DaData (`data.inn`,
`data.name`, `data.management`, `data.state`, `data.address`).

### Служебные

| Ручка | Назначение |
|---|---|
| `GET /health` | Живость процесса (без БД) — для Docker/K8s liveness |
| `GET /ready` | БД + кеш — для readiness/балансировщика |
| `GET /metrics` | Prometheus: кеш, пул, uptime |
| `GET /stats` | Сколько объектов по уровням, какие регионы загружены |

---

## Подключение к JS-плагину DaData

Плагин принимает произвольный `serviceUrl` и передаёт ключ в `X-Api-Key`:

```html
<script src="https://cdn.jsdelivr.net/npm/@dadata/suggestions@latest/dist/suggestions.min.js"></script>
<script>
new window.DadataSuggestions({
  token: "ваш-API_KEY",
  serviceUrl: "https://suggest.mycompany.ru",
  type: "ADDRESS",
  onSelect: (suggestion) => console.log(suggestion.value),
});
</script>
```

Важно: `CORS_ORIGINS` должен разрешать домен, на котором стоит плагин
(по умолчанию `*`).

---

## Обновление данных (офлайн)

ГАР обновляется ежедневно. Контейнер `updater`:

* в контуре **с интернетом** сам скачивает дельту с `fias.nalog.ru` и
  применяет её (`GAR_AUTO_DOWNLOAD=true`);
* в **офлайн-контуре** (`GAR_AUTO_DOWNLOAD=false`, по умолчанию) ждёт файлы
  `AS_DEL_*.XML` в томе `/data/gar/delta` и применяет их раз в сутки.

Ручные команды:

```bash
make delta                     # применить дельты сейчас
docker compose ... run --rm loader delta --dir /data/gar/delta
docker compose logs -f updater # что делает демон
```

Дельты идемпотентны: повторный запуск не портит данные, уже применённые версии
пропускаются (журнал — таблица `etl_runs`).

---

## Установка на сервер без интернета

Коробку часто ставят в закрытый контур. Пошагово:

**На машине с интернетом:**

```bash
git clone <репозиторий> && cd api-suggest
docker compose -f deploy/docker-compose.yml build          # собрать образы
docker save api-suggest:latest api-suggest-etl:latest \
    postgres:15-bookworm redis:7-alpine | gzip > images.tgz

# опционально: скачать ГАР заранее
mkdir -p gar && docker compose -f deploy/docker-compose.yml --profile etl run --rm \
    -v "$PWD/gar:/data/gar" loader load --auto-download
tar czf gar.tgz -C gar .
```

**На сервере клиента:**

```bash
gunzip -c images.tgz | docker load
tar xzf gar.tgz -C /srv/gar              # XML ГАР
cp deploy/.env.example .env && vi .env   # API_KEY, POSTGRES_PASSWORD, GAR_REGION
docker compose -f deploy/docker-compose.yml --env-file .env up -d
make load-gar                            # данные уже лежат в /srv/gar
make verify
```

Сервис не делает ни одного внешнего запроса, если `GAR_AUTO_DOWNLOAD=false`
(значение по умолчанию в `.env.example`).

---

## Разработка

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt

# Тесты идут против настоящего PostgreSQL (вся логика поиска — в SQL).
# Вариант 1: внешняя база
export TEST_POSTGRES_DSN=postgresql://postgres:test@localhost:55432/test
make test

# Вариант 2: тестовая база в Docker
make test-db

# Вариант 3: встроенный PostgreSQL (pgserver), без Docker
pip install pgserver && make test
```

Структура:

```
api/app/
  main.py            FastAPI: lifespan, middleware, CORS, логи
  config.py          настройки из окружения (pydantic-settings)
  cache.py           Redis / память, хранит готовый JSON
  security.py        ключи DaData-стиля, лимитер
  schemas.py         Pydantic-модели запросов/ответов
  dadata/format.py   сборка value / unrestricted_value / data
  search/query.py    поисковый конвейер: место → улица → дом → ранжирование
  search/filters.py  locations / bounds / restrict_value
  routers/           suggest, clean, party, health

shared/addrkit/      общий код API и ETL
  text/normalize.py  нормализация, синонимы, ё, пунктуация
  text/layout.py     раскладка клавиатуры, транслит
  gar/types.py       справочник типов ГАР и уровней
  parse.py           парсер адресной строки в поля DaData
  db.py              пул, DDL, батчевый upsert

etl/
  demo_data.py       детерминированный демо-набор
  gar_loader.py      потоковый разбор XML ГАР (lxml.iterparse), батчи 5000
  delta.py           инкрементальное применение дельт
  scheduler.py       демон ежедневного обновления
  egrul_loader.py    загрузка ЕГРЮЛ (CSV/JSONL)
  load.py            CLI: demo | gar | synonyms

deploy/
  docker-compose.yml      postgres, redis, api, updater, loader, demo
  .env.example            все переменные с комментариями
  initdb/00_extensions.sql, 01_schema.sql

tests/
  test_text.py       нормализация, раскладка, синонимы, типы
  test_parse.py      разбор адресных строк
  test_search.py     приёмка: опечатки, синонимы, ранжирование, p95
  test_api.py        контракт DaData, авторизация, CORS, /clean
  test_etl.py        потоковый ГАР, иерархия, дельты
  fixtures/make_gar_xml.py   мини-ГАР в настоящем формате ФИАС
  benchmark.py       замер RPS и перцентилей
```

### Как работает поиск

1. **Разбор запроса** (`addrkit/parse.py`) — справа налево: дом и корпус,
   затем улица, город, регион. Маркеры понимаются и перед названием
   (`ул Тверская`), и после (`Тверская улица`, `Красный проспект`).
2. **Место** — регион/город ищется на уровнях 1/3/4/5: точное → префикс →
   нечёткое (триграммы + Левенштейн).
3. **Улица** — внутри найденного города; если город с опечаткой не нашёлся,
   поиск повторяется глобально (`масква твирская`).
4. **Дом** — по `street_guid` и номеру, с корпусами и строениями.
5. **Ранжирование** — точное совпадение > префикс > опечатка, затем уровень
   ГАР (регион > город > улица), затем `is_actual`, затем длина названия.

Всё это — три-четыре SQL-запроса по индексам; результат кешируется в Redis
на 24 часа.

---

## Конфигурация

| Переменная | По умолчанию | Описание |
|---|---|---|
| `API_KEY` | — | **Обязательна.** Ключ (можно несколько через запятую) |
| `POSTGRES_PASSWORD` | `suggest` | Пароль БД — обязательно поменяйте |
| `GAR_REGION` | `77` | Код субъекта для загрузки; пусто — вся РФ |
| `GAR_AUTO_DOWNLOAD` | `false` | Скачивать дельты с ФИАС |
| `UPDATE_INTERVAL_SECONDS` | `86400` | Период проверки дельт |
| `API_PORT` | `8000` | Порт API на хосте |
| `REDIS_URL` | `redis://redis:6379/0` | Пусто — кеш в памяти процесса |
| `CACHE_TTL_SECONDS` | `86400` | TTL кеша |
| `CORS_ORIGINS` | `*` | Домены для JS-плагина |
| `POOL_MIN_SIZE` / `POOL_MAX_SIZE` | `2` / `8` | Пул соединений к БД |
| `LOG_LEVEL`, `LOG_JSON` | `INFO`, `true` | Логи |
| `RATE_LIMIT_RPS` | `0` | Лимит на ключ (0 — без лимита) |

Полный список с комментариями — `deploy/.env.example`.

---

## Эксплуатация

```bash
make ps            # статус
make logs          # логи api и updater
make psql          # psql внутри контейнера
make reindex       # REINDEX + VACUUM ANALYZE (после большой загрузки)
make verify        # самопроверка
make down          # остановить (данные сохраняются в томе)
make clean         # остановить и удалить данные — ОСТОРОЖНО
```

**Бэкап:** данные ГАР восстановимы из исходных файлов, поэтому достаточно
бэкапить конфигурацию; полный дамп при необходимости:

```bash
docker compose -f deploy/docker-compose.yml exec postgres \
  pg_dump -U suggest suggest | gzip > suggest-$(date +%F).sql.gz
```

**Тюнинг под железо:** при 4 ГБ RAM параметры в `docker-compose.yml`
(`shared_buffers=768MB`, `max_connections=60`) сбалансированы. На 8 ГБ можно
поднять `shared_buffers` до `2GB` и `POOL_MAX_SIZE` до `16`.

---

## Ограничения (честно)

* **Координаты.** В ГАР их нет — `geo_lat`/`geo_lon` и `qc_geo` возвращаются
  заглушками (`null`/`1`), как разрешено в ТЗ. Геокодирование потребует
  отдельного источника (OSM/ГАР-координаты).
* **Квартиры и помещения.** DaData отдаёт их в `/clean/address`, но не в
  подсказке адреса. Здесь так же: подсказки ограничены домом, а парсер
  распознаёт `кв`/`оф`/`пом` и не путает их с улицей.
* **Только адреса и компании.** ФИО, email, телефоны, банки — вне MVP.
* **Морфология.** Используется нормализация + триграммы, а не полноценный
  стеммер: для адресов («Тверская» → «тверская») этого достаточно и это
  быстрее. `tsvector` с русским словарём заполняется и доступен для
  дополнительных сценариев.
* **Дедупликация адресов.** Дом считается уникальным по `street_guid` +
  номеру + корпусу/строению. Совпадающие по написанию, но разные по ГАР
  объекты (переименования) различаются по `fias_id`.
* **Точность разбора.** Парсер эвристический (справа налево + словарь
  маркеров), а не ML. Покрывает типичные записи; для экзотических
  («40 лет Октября проезд») работает, но проверяется тестами.

---

## Лицензия и данные

Код — MIT. Данные ГАР и ЕГРЮЛ — открытые данные ФНС России; условия
использования см. на fias.nalog.ru и nalog.gov.ru. Репозиторий не содержит
выгрузок: они скачиваются/передаются отдельно.
