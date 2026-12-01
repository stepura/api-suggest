#!/bin/sh
# Точка входа контейнера etl/updater.
#
# Роли:
#   load      — полная загрузка ГАР (каталог монтируется в /data/gar)
#   updater   — демон: раз в сутки проверяет дельты и применяет их
#   synonyms  — перезалить словарь синонимов
#   shell     — отладка
#
# Всё остальное передаётся как есть в python -m …
set -eu

ROLE="${1:-updater}"
shift || true

wait_for_db() {
    python - <<'PY'
import asyncio, os, sys
import asyncpg

async def main() -> int:
    dsn = os.environ.get("POSTGRES_DSN", "")
    for attempt in range(60):
        try:
            conn = await asyncpg.connect(dsn)
            await conn.close()
            return 0
        except Exception:
            await asyncio.sleep(2)
    print("PostgreSQL недоступен", file=sys.stderr)
    return 1

sys.exit(asyncio.run(main()))
PY
}

wait_for_db

case "$ROLE" in
  load)
    exec python -m etl.load gar --gar-dir "${GAR_DIR:-/data/gar}" "$@"
    ;;
  demo)
    exec python -m etl.load demo --regions "${GAR_REGION:-77,78}" "$@"
    ;;
  updater)
    # GAR_AUTO_DOWNLOAD=false (офлайн-контур) — не обращаемся к fias.nalog.ru.
    if [ "${GAR_AUTO_DOWNLOAD:-false}" = "false" ]; then
        set -- --no-download "$@"
    fi
    exec python -m etl.scheduler --interval "${UPDATE_INTERVAL_SECONDS:-86400}" "$@"
    ;;
  delta)
    exec python -m etl.delta "$@"
    ;;
  synonyms)
    exec python -m etl.load synonyms "$@"
    ;;
  shell)
    exec /bin/sh "$@"
    ;;
  egrul|egrul_loader)
    exec python -m etl.egrul_loader "$@"
    ;;
  *)
    exec python -m etl."$ROLE" "$@"
    ;;
esac
