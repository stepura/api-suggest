# api-suggest — офлайн-аналог DaData для адресов РФ.
#
# Быстрый старт (коробка):
#   cp deploy/.env.example .env && ${EDITOR:-vi} .env     # задать API_KEY
#   make up
#   make load-gar-region                                  # Москва (~250 МБ)
#
# Всё, что делает Makefile, — тонкая обёртка над docker compose и python:
# никакой магии, любую команду можно выполнить руками.

SHELL := /bin/bash
COMPOSE := docker compose -f deploy/docker-compose.yml
COMPOSE_ENV := --env-file .env
PY ?= python3
PYTHONPATH := $(CURDIR):$(CURDIR)/shared

.DEFAULT_GOAL := help
.PHONY: help up down restart logs ps build psql shell-api test test-db lint \
        load-gar load-gar-region load-demo load-egrul synonyms reindex \
        benchmark openapi clean verify requirement

# ---------------------------------------------------------------------------
help:  ## Показать эту справку
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) \
		| awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-20s\033[0m %s\n", $$1, $$2}'

# ---------------------------------------------------------------------------
# Докер
# ---------------------------------------------------------------------------
up: .env  ## Поднять коробку: postgres, redis, api, updater
	$(COMPOSE) $(COMPOSE_ENV) up -d --build
	@echo
	@echo "API:   http://localhost:$${API_PORT:-8000}/docs"
	@echo "Ключ:  из .env (API_KEY)"
	@echo "Логи:  make logs"

.env: deploy/.env.example  ## Создать .env с случайным API_KEY
	@cp deploy/.env.example .env
	@KEY=$$(openssl rand -hex 24 2>/dev/null || head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n'); \
		sed -i "s/^API_KEY=.*/API_KEY=$$KEY/" .env; \
		echo "Создан .env, API_KEY=$$KEY"
	@echo "Не забудьте поменять POSTGRES_PASSWORD."

down:  ## Остановить и удалить контейнеры (данные остаются в томе)
	$(COMPOSE) $(COMPOSE_ENV) down

restart:  ## Перезапустить api
	$(COMPOSE) $(COMPOSE_ENV) restart api

build:  ## Пересобрать образы
	$(COMPOSE) $(COMPOSE_ENV) build

ps:  ## Статус сервисов
	$(COMPOSE) $(COMPOSE_ENV) ps

logs:  ## Логи api и updater
	$(COMPOSE) $(COMPOSE_ENV) logs -f --tail=100 api updater

psql:  ## Психологически полезный psql внутри контейнера
	$(COMPOSE) $(COMPOSE_ENV) exec postgres psql -U $${POSTGRES_USER:-suggest} -d $${POSTGRES_DB:-suggest}

# ---------------------------------------------------------------------------
# Данные
# ---------------------------------------------------------------------------
load-gar:  ## Полная загрузка ГАР (регион из GAR_REGION; файлы из /data/gar или скачивание)
	$(COMPOSE) $(COMPOSE_ENV) --profile etl run --rm loader load

load-gar-region:  ## Загрузить только Москву (GAR_REGION=77) — быстрый старт
	GAR_REGION=77 $(MAKE) load-gar

load-gar-download:  ## Скачать ГАР с fias.nalog.ru и загрузить (нужен интернет)
	$(COMPOSE) $(COMPOSE_ENV) --profile etl run --rm loader load --auto-download

load-demo:  ## Загрузить демо-набор (Москва, СПб, Московская обл.) — без ГАР
	$(COMPOSE) $(COMPOSE_ENV) --profile demo run --rm demo-data

load-egrul:  ## Загрузить выгрузку ЕГРЮЛ (CSV) в таблицу parties
	$(COMPOSE) $(COMPOSE_ENV) --profile etl run --rm loader egrul_loader --file /data/gar/egrul.csv

delta:  ## Применить дельты ГАР вручную (то же, что делает updater)
	$(COMPOSE) $(COMPOSE_ENV) --profile etl run --rm loader delta

synonyms:  ## Перезалить synonyms.txt в БД
	$(COMPOSE) $(COMPOSE_ENV) --profile etl run --rm loader synonyms

reindex:  ## Пересобрать поисковые индексы и статистику (VACUUM ANALYZE)
	$(COMPOSE) $(COMPOSE_ENV) exec postgres psql -U $${POSTGRES_USER:-suggest} -d $${POSTGRES_DB:-suggest} -c "REINDEX TABLE addresses;" -c "VACUUM ANALYZE addresses;"

# ---------------------------------------------------------------------------
# Разработка и тесты
# ---------------------------------------------------------------------------
test:  ## Прогнать тесты (нужен PostgreSQL; см. TEST_POSTGRES_DSN)
	PYTHONPATH=$(PYTHONPATH) $(PY) -m pytest -q

test-db:  ## Поднять тестовую БД в docker и прогнать тесты
	docker run --rm -d --name suggest-test-pg \
		-e POSTGRES_PASSWORD=test -e POSTGRES_DB=test -p 55432:5432 postgres:15-bookworm
	@for i in $$(seq 1 30); do \
		docker exec suggest-test-pg pg_isready -U postgres -d test >/dev/null 2>&1 && break; \
		sleep 1; \
	done
	TEST_POSTGRES_DSN=postgresql://postgres:test@localhost:55432/test \
		PYTHONPATH=$(PYTHONPATH) $(PY) -m pytest -q; \
		STATUS=$$?; docker stop suggest-test-pg >/dev/null; exit $$STATUS

lint:  ## Проверить код линтером и типами
	$(PY) -m ruff check api etl shared tests

benchmark:  ## Замерить p50/p95/p99 на подсказках (нужен живой API)
	PYTHONPATH=$(PYTHONPATH) $(PY) -m tests.benchmark --url $${API_URL:-http://localhost:8000}

openapi:  ## Сохранить openapi.json в docs/
	PYTHONPATH=$(PYTHONPATH) $(PY) -c "import json, api.app.main as m; \
		open('docs/openapi.json','w').write(json.dumps(m.app.openapi(), ensure_ascii=False, indent=2))"

verify:  ## Проверить, что коробка поднялась и отвечает
	@bash scripts/verify.sh

clean:  ## Остановить всё и удалить данные (ОСТОРОЖНО: том с ГАР)
	$(COMPOSE) $(COMPOSE_ENV) down -v
