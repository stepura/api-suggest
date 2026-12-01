"""Авторизация и ограничения запросов.

DaData использует два способа передать ключ:

* заголовок ``Authorization: Token <API_KEY>`` — серверный;
* ``X-Api-Key: <API_KEY>`` — для JS-плагина (у него нет заголовка Authorization);
* ``X-Secret`` — устаревший, но всё ещё встречается в старых интеграциях.

Ключи сравниваются в постоянном времени, чтобы не давать утечку по таймингу.
"""

from __future__ import annotations

import hmac
import logging
import time
from collections import deque

from fastapi import HTTPException, Request, status

logger = logging.getLogger(__name__)


def _extract_key(request: Request) -> str | None:
    authorization = request.headers.get("authorization")
    if authorization:
        parts = authorization.split(None, 1)
        if len(parts) == 2 and parts[0].lower() in {"token", "bearer"}:
            return parts[1].strip()
        if len(parts) == 1:
            return parts[0].strip()
    x_api_key = request.headers.get("x-api-key")
    if x_api_key:
        return x_api_key.strip()
    x_secret = request.headers.get("x-secret")
    if x_secret:
        return x_secret.strip()
    return None


async def require_api_key(request: Request) -> str:
    """FastAPI-зависимость: проверить ключ текущего запроса.

    Берёт экземпляр ``ApiKeyAuth`` из состояния приложения — так тесты и
    несколько воркеров используют один набор ключей и лимитер.
    """
    auth: ApiKeyAuth | None = getattr(request.app.state, "auth", None)
    if auth is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Сервис авторизации не инициализирован",
        )
    return await auth(request)


class ApiKeyAuth:
    """Проверка ключа + простой лимитер в памяти (token bucket на процесс)."""

    def __init__(self, keys: set[str], rate_limit_rps: int = 0) -> None:
        self._keys = keys
        self._rate_limit = rate_limit_rps
        self._hits: dict[str, deque[float]] = {}

    async def __call__(self, request: Request) -> str:
        key = _extract_key(request)
        if not key or not self._is_valid(key):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Неверный или отсутствующий API-ключ",
                headers={"WWW-Authenticate": "Token"},
            )
        if self._rate_limit and not self._allow(key):
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Превышен лимит запросов",
            )
        request.state.api_key = key[:4] + "…"
        return key

    def _is_valid(self, candidate: str) -> bool:
        return any(hmac.compare_digest(candidate, key) for key in self._keys)

    def _allow(self, key: str) -> bool:
        """Скользящее окно на секунду: ``rate_limit_rps`` запросов в секунду."""
        now = time.monotonic()
        window = self._hits.setdefault(key, deque())
        while window and now - window[0] > 1.0:
            window.popleft()
        if len(window) >= self._rate_limit:
            return False
        window.append(now)
        return True
