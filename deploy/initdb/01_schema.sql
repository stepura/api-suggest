-- Схема БД сервиса подсказок (PostgreSQL 15/16).
--
-- Модель данных «плоская»: одна строка = один адресный объект ГАР со всеми
-- родительскими ключами и денормализованными названиями. Такой дизайн:
--   * даёт префиксный поиск по btree (text_pattern_ops) без доп. индексов;
--   * позволяет собирать ответ DaData без рекурсивных JOIN;
--   * укладывается в <4 ГБ RAM на всю РФ (Москва ≈ 250 тыс. объектов).

CREATE EXTENSION IF NOT EXISTS pg_trgm;
-- fuzzystrmatch: расстояние Левенштейна — точный аналог «fuzziness: AUTO».
-- Триграммы дают быстрый отбор кандидатов через GIN, Левенштейн —
-- окончательную проверку опечатки («моксва» -> «москва»: 1 правка).
CREATE EXTENSION IF NOT EXISTS fuzzystrmatch;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_type WHERE typname = 'address_level') THEN
        CREATE TYPE address_level AS ENUM (
            'region', 'area', 'city', 'settlement', 'planning', 'street', 'house'
        );
    END IF;
END
$$;

-- ---------------------------------------------------------------------------
-- Справочники
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS addr_obj_types (
    id          INTEGER PRIMARY KEY,          -- TYPE_ID из AS_ADDR_OBJ_TYPES
    name        TEXT NOT NULL,                -- TYPE_NAME, e.g. «ул»
    short_name  TEXT NOT NULL,                -- SHORTNAME, e.g. «ул»
    full_name   TEXT,                         -- расшифровка («улица»)
    level       SMALLINT NOT NULL,            -- 1..8, см. addrkit.gar.types.Level
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS houses_types (
    id          INTEGER PRIMARY KEY,          -- HOUSEID из AS_HOUSES_TYPES
    name        TEXT NOT NULL,
    short_name  TEXT NOT NULL,
    full_name   TEXT,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Состояние загрузки: одна строка на (дата версии, файл) — для инкрементов.
CREATE TABLE IF NOT EXISTS etl_runs (
    id           BIGSERIAL PRIMARY KEY,
    version_id   TEXT,
    source_file  TEXT,
    region_code  TEXT,
    started_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at  TIMESTAMPTZ,
    rows_loaded  BIGINT NOT NULL DEFAULT 0,
    status       TEXT NOT NULL DEFAULT 'running',   -- running|done|failed|skipped
    checksum     TEXT,
    details      JSONB NOT NULL DEFAULT '{}'::jsonb
);

-- ---------------------------------------------------------------------------
-- Единая таблица адресных объектов
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS addresses (
    id              BIGSERIAL PRIMARY KEY,
    object_id       BIGINT NOT NULL,              -- OBJECTID из ГАР
    object_guid     UUID NOT NULL,                -- OBJECTGUID (стабильный ключ)
    change_id       BIGINT NOT NULL DEFAULT 0,    -- CHANGEID (для дельт)
    level           address_level NOT NULL,
    level_order     SMALLINT NOT NULL,            -- 1..8: сортировка по уровню
    name            TEXT NOT NULL,                -- «Тверская», «Москва», «1»
    name_norm       TEXT NOT NULL,                -- нормализованное имя для поиска
    name_prefix     TEXT NOT NULL,                -- префиксное дерево, см. комментарий в ETL
    type_name       TEXT NOT NULL,                -- полное имя типа («улица»)
    type_short      TEXT NOT NULL,                -- сокращение («ул»)
    is_actual       BOOLEAN NOT NULL DEFAULT TRUE,
    is_active       BOOLEAN NOT NULL DEFAULT TRUE,    -- LIVESTATUS из ГАР
    postal_code     TEXT,
    region_code     TEXT,                        -- «77»
    region_guid     UUID,
    region_name     TEXT,
    region_type     TEXT,
    region_kladr    TEXT,                        -- «7700000000000»
    area_guid       UUID,
    area_name       TEXT,
    area_type       TEXT,
    city_guid       UUID,
    city_name       TEXT,
    city_type       TEXT,
    city_kladr      TEXT,
    settlement_guid UUID,
    settlement_name TEXT,
    settlement_type TEXT,
    street_guid     UUID,
    street_name     TEXT,
    street_type     TEXT,
    street_kladr    TEXT,
    house_type      TEXT,                        -- «д», «влд», «к»
    house_number    TEXT,                        -- собственно номер дома
    house_parts     JSONB NOT NULL DEFAULT '{}'::jsonb,  -- корпус/строение/литера
    kladr_code      TEXT,                        -- 13/17-разрядный КЛАДР-код
    oktmo           TEXT,
    okato           TEXT,
    okved           TEXT,
    path            TEXT NOT NULL,               -- «77|Москва|улица|Тверская|дом|1»
    search_doc      TEXT NOT NULL,               -- полный текст для FTS/триграмм
    search_doc_norm TEXT NOT NULL,
    ts              TSVECTOR,
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (object_guid)
);

CREATE INDEX IF NOT EXISTS addresses_level_name_prefix_idx
    ON addresses (level, name_prefix text_pattern_ops);
CREATE INDEX IF NOT EXISTS addresses_name_prefix_trgm_idx
    ON addresses USING gin (name_prefix gin_trgm_ops);
CREATE INDEX IF NOT EXISTS addresses_search_doc_trgm_idx
    ON addresses USING gin (search_doc_norm gin_trgm_ops);
CREATE INDEX IF NOT EXISTS addresses_ts_idx
    ON addresses USING gin (ts);
CREATE INDEX IF NOT EXISTS addresses_region_level_idx
    ON addresses (region_code, level_order);
CREATE INDEX IF NOT EXISTS addresses_street_guid_idx
    ON addresses (street_guid) WHERE street_guid IS NOT NULL;
CREATE INDEX IF NOT EXISTS addresses_parent_idx
    ON addresses (level_order, region_code, city_guid, street_guid);
CREATE INDEX IF NOT EXISTS addresses_object_id_idx ON addresses (object_id);
-- Поиск по дому внутри улицы: (street_guid, house_number) — самый частый путь.
CREATE INDEX IF NOT EXISTS addresses_house_number_idx
    ON addresses (street_guid, house_number) WHERE level = 'house';

-- ---------------------------------------------------------------------------
-- Синонимы (подгружаются из synonyms.txt, используются для ранжирования
-- и для расширения запроса; в поиске кешируются в памяти процесса)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS synonyms (
    alias       TEXT PRIMARY KEY,
    canonical   TEXT NOT NULL,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- ---------------------------------------------------------------------------
-- Юридические лица (ЕГРЮЛ) — опциональный модуль /suggest/party
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS parties (
    id              BIGSERIAL PRIMARY KEY,
    inn             TEXT NOT NULL,
    ogrn            TEXT,
    kpp             TEXT,
    name_full       TEXT NOT NULL,
    name_short      TEXT,
    name_norm       TEXT NOT NULL,
    name_prefix     TEXT NOT NULL,
    branch_type     TEXT NOT NULL DEFAULT 'MAIN',   -- MAIN|BRANCH
    status          TEXT NOT NULL DEFAULT 'ACTIVE', -- ACTIVE|LIQUIDATING|LIQUIDATED
    management_name TEXT,
    management_post TEXT,
    okved           TEXT,
    okved_type      TEXT,
    address_value   TEXT,
    address_gar     JSONB NOT NULL DEFAULT '{}'::jsonb,
    region_code     TEXT,
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (inn, kpp)
);

CREATE INDEX IF NOT EXISTS parties_inn_idx ON parties (inn text_pattern_ops);
CREATE INDEX IF NOT EXISTS parties_name_prefix_idx
    ON parties (name_prefix text_pattern_ops);
CREATE INDEX IF NOT EXISTS parties_name_trgm_idx
    ON parties USING gin (name_prefix gin_trgm_ops);

-- ---------------------------------------------------------------------------
-- Функции ранжирования
-- ---------------------------------------------------------------------------

-- Редакционное расстояние с «потолком»: быстрый выход для заведомо
-- далёких строк (levenshtein() умеет это сама через max_d).
CREATE OR REPLACE FUNCTION addr_edit_distance(query_token TEXT, candidate TEXT, max_d INTEGER)
RETURNS INTEGER
LANGUAGE sql
IMMUTABLE PARALLEL SAFE
AS $$
    SELECT levenshtein_less_equal(lower(query_token), lower(candidate), max_d);
$$;

-- Оценка «похожести» токена запроса и токена-кандидата с учётом опечаток.
-- Возвращает 0..100. Порог для принятия — настраивается в API.
CREATE OR REPLACE FUNCTION addr_token_score(query_token TEXT, candidate TEXT)
RETURNS REAL
LANGUAGE plpgsql
IMMUTABLE PARALLEL SAFE
AS $$
DECLARE
    q TEXT := lower(query_token);
    c TEXT := lower(candidate);
    sim REAL;
BEGIN
    IF q = '' OR c = '' THEN
        RETURN 0;
    END IF;
    IF q = c THEN
        RETURN 100;
    END IF;
    -- Префикс: «твер» -> «тверская». Чем длиннее общий префикс, тем выше.
    IF length(q) >= 2 AND starts_with(c, q) THEN
        RETURN 92 - least(20, (length(c) - length(q)));
    END IF;
    -- Начало названия в любом слове («интернационал» ~ «Народного Интернационала»)
    IF length(q) >= 4 AND c LIKE '%' || q || '%' THEN
        RETURN 70;
    END IF;
    -- Опечатки: триграммная близость, отсекаем совсем непохожие.
    sim := similarity(q, c);
    IF sim < 0.3 THEN
        RETURN 0;
    END IF;
    RETURN sim * 78;
END;
$$;
