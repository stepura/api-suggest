#!/usr/bin/env bash
# Проверка «коробка поднялась и работает».
#
# Использование:
#   API_URL=http://localhost:8000 API_KEY=... ./scripts/verify.sh
#
# Скрипт безопасен для продакшена: только чтение, ничего не меняет.
set -euo pipefail

API_URL="${API_URL:-http://localhost:8000}"
API_KEY="${API_KEY:-}"

if [[ -z "$API_KEY" ]]; then
    if [[ -f .env ]]; then
        API_KEY="$(grep -E '^API_KEY=' .env | cut -d= -f2-)"
    fi
fi
if [[ -z "$API_KEY" ]]; then
    echo "Не задан API_KEY (ни в окружении, ни в .env)" >&2
    exit 2
fi

pass() { printf '  \033[32m✓\033[0m %s\n' "$1"; }
fail() { printf '  \033[31m✗\033[0m %s\n' "$1"; FAILED=1; }
FAILED=0

echo "Проверка ${API_URL}"

# 1. Живость
if curl -fsS "${API_URL}/health" >/dev/null; then
    pass "/health отвечает"
else
    fail "/health не отвечает"
fi

# 2. Готовность (БД + кеш)
READY="$(curl -fsS "${API_URL}/ready" || true)"
if grep -q '"status":"ok"' <<<"$READY"; then
    pass "/ready: база и кеш доступны"
else
    fail "/ready: $READY"
fi

# 3. Авторизация обязательна
CODE="$(curl -s -o /dev/null -w '%{http_code}' -X POST "${API_URL}/suggest/address" \
    -H 'Content-Type: application/json' -d '{"query":"москва"}')"
if [[ "$CODE" == "401" ]]; then
    pass "без ключа — 401"
else
    fail "без ключа вернулось $CODE вместо 401"
fi

# 4. Подсказка с опечаткой
SUGGEST="$(curl -fsS -X POST "${API_URL}/suggest/address" \
    -H "Authorization: Token ${API_KEY}" -H 'Content-Type: application/json' \
    -d '{"query":"масква твирская 1","count":3}' || true)"
if grep -q 'Тверская' <<<"$SUGGEST"; then
    pass "опечатка «масква твирская» находится"
else
    fail "подсказка не найдена: $SUGGEST"
fi

# 5. Синонимы
SPB="$(curl -fsS -X POST "${API_URL}/suggest/address" \
    -H "Authorization: Token ${API_KEY}" -H 'Content-Type: application/json' \
    -d '{"query":"спб невский 1","count":3}' || true)"
if grep -q 'Невский' <<<"$SPB"; then
    pass "синоним «спб» работает"
else
    fail "«спб невский» не находится: $SPB"
fi

# 6. Чистка адреса
CLEAN="$(curl -fsS -X POST "${API_URL}/clean/address" \
    -H "Authorization: Token ${API_KEY}" -H 'Content-Type: application/json' \
    -d '["мск тверская 1"]' || true)"
if grep -q '"house":"1"' <<<"$CLEAN"; then
    pass "/clean/address стандартизирует адрес"
else
    fail "/clean/address: $CLEAN"
fi

# 7. Статистика базы
STATS="$(curl -fsS "${API_URL}/stats" || true)"
echo "  База: $(grep -o '"total":[0-9]*' <<<"$STATS" | head -1)"

if [[ "$FAILED" -eq 0 ]]; then
    echo "Коробка в порядке."
else
    echo "Есть проблемы — см. вывод выше и \`make logs\`." >&2
fi
exit "$FAILED"
