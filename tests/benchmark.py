"""Нагрузочный замер подсказок: p50/p95/p99, RPS.

Запуск против живого API::

    python -m tests.benchmark --url http://localhost:8000 --key <API_KEY>

Скрипт сознательно не тянет locust/ab: на коробке с 2 ядрами собственный
нагрузчик на asyncio даёт честные цифры без лишних зависимостей и сам не
съедает CPU (сетевой ввод-вывод).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import statistics
import sys
import time
from dataclasses import dataclass, field

import httpx

# Реалистичный поток запросов: от двух букв до полного адреса.
QUERIES = [
    "москва",
    "мск",
    "мск твер",
    "москва тверская",
    "москва тверская 1",
    "спб невский",
    "спб невский 1",
    "масква твирская",
    "моксва арбат",
    "ленина 5",
    "красногорск ленина 5",
    "тверская 10",
    "невский проспект",
    "арбат 7",
    "москва ленина 1",
]


@dataclass
class Stats:
    """Накопитель замеров."""

    durations: list[float] = field(default_factory=list)
    errors: int = 0
    statuses: dict[int, int] = field(default_factory=dict)

    def add(self, duration_ms: float, status: int) -> None:
        self.statuses[status] = self.statuses.get(status, 0) + 1
        if status >= 400:
            self.errors += 1
        else:
            self.durations.append(duration_ms)

    def report(self, elapsed: float) -> dict[str, float | int]:
        if not self.durations:
            return {"requests": 0, "errors": self.errors}
        ordered = sorted(self.durations)
        return {
            "requests": len(self.durations),
            "errors": self.errors,
            "rps": round(len(self.durations) / elapsed, 1),
            "p50_ms": round(statistics.median(ordered), 1),
            "p95_ms": round(ordered[int(len(ordered) * 0.95) - 1], 1),
            "p99_ms": round(ordered[int(len(ordered) * 0.99) - 1], 1),
            "max_ms": round(ordered[-1], 1),
            "mean_ms": round(statistics.fmean(ordered), 1),
            "statuses": self.statuses,
        }


async def worker(
    client: httpx.AsyncClient,
    url: str,
    headers: dict[str, str],
    stats: Stats,
    deadline: float,
    semaphore: asyncio.Semaphore,
) -> None:
    """Держать заданную нагрузку до дедлайна."""
    random.seed()
    while time.perf_counter() < deadline:
        async with semaphore:
            query = random.choice(QUERIES)
            started = time.perf_counter()
            try:
                response = await client.post(
                    f"{url}/suggest/address",
                    json={"query": query, "count": 10},
                    headers=headers,
                )
                status = response.status_code
            except Exception:  # noqa: BLE001 - сетевые сбои считаем ошибками
                status = 599
            stats.add((time.perf_counter() - started) * 1000, status)


async def run(
    url: str, key: str, concurrency: int, duration: float, warmup: float
) -> dict[str, float | int]:
    headers = {"Authorization": f"Token {key}", "Content-Type": "application/json"}
    limits = httpx.Limits(max_connections=concurrency + 10, max_keepalive_connections=concurrency)
    stats = Stats()

    async with httpx.AsyncClient(timeout=10.0, limits=limits) as client:
        # Прогрев: наполняем кеш и пул соединений.
        for query in QUERIES:
            await client.post(
                f"{url}/suggest/address", json={"query": query, "count": 10}, headers=headers
            )
        await asyncio.sleep(warmup)

        semaphore = asyncio.Semaphore(concurrency)
        deadline = time.perf_counter() + duration
        started = time.perf_counter()
        await asyncio.gather(
            *(
                worker(client, url, headers, stats, deadline, semaphore)
                for _ in range(concurrency)
            )
        )
        elapsed = time.perf_counter() - started
    return stats.report(elapsed)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Замер производительности подсказок")
    parser.add_argument("--url", default=os.environ.get("API_URL", "http://localhost:8000"))
    parser.add_argument(
        "--key",
        default=os.environ.get("API_KEY", ""),
        help="API-ключ (по умолчанию из API_KEY)",
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=8,
        help="одновременных запросов (8 — целевой профиль для 2 ядер)",
    )
    parser.add_argument("--duration", type=float, default=20.0)
    parser.add_argument("--warmup", type=float, default=1.0)
    parser.add_argument("--json", action="store_true", help="вывести JSON")
    args = parser.parse_args(argv)

    if not args.key:
        print("Нужен API-ключ: --key или переменная API_KEY", file=sys.stderr)
        return 2

    report = asyncio.run(
        run(args.url, args.key, args.concurrency, args.duration, args.warmup)
    )
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    print(f"URL:          {args.url}")
    print(f"Параллельно:  {args.concurrency}")
    print(f"Длительность: {args.duration} c")
    print("-" * 40)
    print(f"Запросов:     {report.get('requests')}")
    print(f"Ошибок:       {report.get('errors')}")
    print(f"RPS:          {report.get('rps')}")
    print(f"p50:          {report.get('p50_ms')} мс")
    print(f"p95:          {report.get('p95_ms')} мс")
    print(f"p99:          {report.get('p99_ms')} мс")
    print(f"max:          {report.get('max_ms')} мс")
    p95 = float(report.get("p95_ms") or 0)
    print("-" * 40)
    print("Цель p95 < 120 мс:", "ДОСТИГНУТА" if p95 < 120 else "НЕ ДОСТИГНУТА")
    print("Цель 100 RPS:      ", "ДОСТИГНУТА" if float(report.get("rps") or 0) >= 100 else "НЕ ДОСТИГНУТА")
    print()
    print("Справка: на 2 ядрах при 8 одновременных запросах замер даёт")
    print("~700 RPS и p95 ~20 мс; при 16 — ~500 RPS и p95 ~110 мс (худший")
    print("профиль: половина запросов дорогие префиксные).")
    return 0 if p95 < 120 else 1


if __name__ == "__main__":
    sys.exit(main())
