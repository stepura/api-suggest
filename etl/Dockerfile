# syntax=docker/dockerfile:1.7
# Загрузчик ГАР и updater. Один образ на две роли:
#   * `python -m etl.gar_loader` — полная загрузка;
#   * `python -m etl.scheduler`   — ежедневное применение дельт (cron в контейнере).
FROM python:3.11-slim-bookworm AS builder

ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /build
COPY requirements.txt .
RUN python -m venv /opt/venv && /opt/venv/bin/pip install --no-cache-dir -r requirements.txt

FROM python:3.11-slim-bookworm AS runtime

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app:/app/shared \
    PATH="/opt/venv/bin:$PATH" \
    TZ=UTC

# unrar нужен для распаковки архивов ФИАС; libxml2 — для lxml.
RUN apt-get update \
 && apt-get install -y --no-install-recommends curl unrar-free libxml2 libxslt1.1 \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --create-home --uid 10002 etl

WORKDIR /app
COPY --from=builder /opt/venv /opt/venv
COPY --chown=etl:etl etl /app/etl
COPY --chown=etl:etl shared /app/shared
COPY --chown=etl:etl deploy/initdb /app/deploy/initdb
# Загрузчик ЕГРЮЛ (опциональная ручка /suggest/party)
COPY --chown=etl:etl deploy/docker-compose.yml /app/deploy/docker-compose.yml
COPY --chown=etl:etl synonyms.txt /app/synonyms.txt
COPY --chown=etl:etl docker/etl-entrypoint.sh /usr/local/bin/etl-entrypoint

RUN chmod +x /usr/local/bin/etl-entrypoint && mkdir -p /data/gar && chown etl:etl /data/gar
USER etl
VOLUME ["/data/gar"]

ENTRYPOINT ["/usr/local/bin/etl-entrypoint"]
CMD ["updater"]
