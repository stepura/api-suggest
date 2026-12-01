# syntax=docker/dockerfile:1.7
# API-сервис подсказок: FastAPI + asyncpg.
# Multi-stage: зависимости собираются в builder, в runtime попадает только
# необходимое (важно для 20 ГБ диска и отсутствия компилятора на коробке).
FROM python:3.11-slim-bookworm AS builder

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /build
COPY requirements.txt .
RUN python -m venv /opt/venv \
 && /opt/venv/bin/pip install --no-cache-dir -r requirements.txt

FROM python:3.11-slim-bookworm AS runtime

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app:/app/shared \
    PATH="/opt/venv/bin:$PATH" \
    TZ=UTC

RUN apt-get update \
 && apt-get install -y --no-install-recommends curl tini \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --create-home --uid 10001 suggest

WORKDIR /app
COPY --from=builder /opt/venv /opt/venv
COPY --chown=suggest:suggest api /app/api
COPY --chown=suggest:suggest shared /app/shared
COPY --chown=suggest:suggest synonyms.txt /app/synonyms.txt
COPY --chown=suggest:suggest deploy/initdb /app/deploy/initdb
# DSN и версия схемы — для самопроверки /ready

USER suggest
EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=3s --start-period=20s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8000/health || exit 1

ENTRYPOINT ["/usr/bin/tini", "--"]
# Один uvicorn-процесс на контейнер: воркеры масштабируются репликами
# (uvicorn --workers дублирует кеш в памяти и усложняет лимиты).
CMD ["uvicorn", "api.app.main:app", "--host", "0.0.0.0", "--port", "8000", \
     "--proxy-headers", "--forwarded-allow-ips", "*", "--no-access-log"]
