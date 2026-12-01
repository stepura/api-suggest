"""Демон обновлений: раз в сутки проверяет и применяет дельты ГАР.

Работает внутри контейнера ``updater`` (сервис без портов, только исходящие
запросы к fias.nalog.ru — а в офлайн-контуре их нет, тогда используется
локальный каталог дельт).

Логика итерации:

1. если задан ``FIAS_BASE_URL`` и он доступен — узнать последнюю версию ГАР
   и скачать новые файлы дельт в ``/data/gar/delta``;
2. если сети нет — просто взять всё, что лежит в ``/data/gar/delta``
   (оператор приносит файлы на носителе);
3. применить дельты (``etl.delta.apply_delta``) — идемпотентно, уже
   применённые версии пропускаются;
4. поспать до следующего запуска.

Никаких внешних планировщиков не требуется: один контейнер, один процесс.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

logger = logging.getLogger("etl.scheduler")

GAR_DIR = Path(os.environ.get("GAR_DIR", "/data/gar"))
DELTA_DIR = GAR_DIR / "delta"
DEFAULT_INTERVAL = int(os.environ.get("UPDATE_INTERVAL_SECONDS", "86400"))


class Scheduler:
    """Цикл обновлений с корректной остановкой по SIGTERM."""

    def __init__(self, interval: int, region: str | None, download: bool) -> None:
        self.interval = interval
        self.region = region
        self.download = download
        self._stop = asyncio.Event()

    def stop(self) -> None:
        logger.info("Получен сигнал остановки — завершаем текущую итерацию")
        self._stop.set()

    async def run(self) -> int:
        logger.info(
            "Планировщик запущен: интервал %d c, регион %s, скачивание %s",
            self.interval,
            self.region or "вся РФ",
            "включено" if self.download else "выключено",
        )
        exit_code = 0
        while not self._stop.is_set():
            try:
                await self.tick()
            except Exception as exc:  # noqa: BLE001 - одна ошибка не должна убивать демон
                logger.exception("Итерация обновления не удалась: %s", exc)
                exit_code = 1
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.interval)
            except asyncio.TimeoutError:
                continue
        logger.info("Планировщик остановлен")
        return exit_code

    async def tick(self) -> None:
        """Одна итерация: скачать (если можно) и применить дельты."""
        started = datetime.now(tz=timezone.utc)
        logger.info("Итерация обновления: %s", started.isoformat(timespec="seconds"))

        if self.download:
            await self._download_deltas()

        from etl.delta import apply_delta

        code = await apply_delta(self.region, GAR_DIR, delta_dir=DELTA_DIR)
        next_run = datetime.now(tz=timezone.utc) + timedelta(seconds=self.interval)
        logger.info(
            "Итерация завершена (код %d). Следующая: %s",
            code,
            next_run.isoformat(timespec="seconds"),
        )

    async def _download_deltas(self) -> None:
        """Скачать свежие файлы дельт с ФИАС, если сеть доступна."""
        from etl.gar_loader import FIAS_INFO_URL, FIAS_BASE_URL, _download

        import httpx

        DELTA_DIR.mkdir(parents=True, exist_ok=True)
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, read=300.0)) as client:
                response = await client.get(FIAS_INFO_URL)
                response.raise_for_status()
                info = response.json()
        except Exception as exc:  # noqa: BLE001 - офлайн-контур это норма
            logger.info("ФИАС недоступен (%s) — используем локальные дельты", exc)
            return

        url = info.get("GarXMLDeltaURL") or info.get("garXMLDeltaURL")
        version = info.get("VersionId") or info.get("versionId") or "unknown"
        if not url:
            logger.warning("ФИАС не вернул ссылку на дельту версии %s", version)
            return

        target = DELTA_DIR / f"gar_delta_{version}.zip"
        if target.exists():
            logger.info("Дельта версии %s уже скачана", version)
            return
        logger.info("Скачивание дельты %s: %s", version, url)
        async with httpx.AsyncClient(timeout=httpx.Timeout(60.0, read=900.0)) as client:
            await _download(client, url, target)
        _extract_archive(target, DELTA_DIR)


def _extract_archive(archive: Path, target_dir: Path) -> None:
    """Распаковать zip/rar с дельтой (в ФИАС это zip)."""
    import shutil
    import subprocess
    import zipfile

    if archive.suffix.lower() == ".zip":
        with zipfile.ZipFile(archive) as handle:
            handle.extractall(target_dir)
        logger.info("Дельта распакована в %s", target_dir)
        return
    for tool, args in (
        ("unrar", ["x", "-o+", "-y", str(archive), str(target_dir)]),
        ("7z", ["x", "-y", f"-o{target_dir}", str(archive)]),
    ):
        binary = shutil.which(tool)
        if binary:
            subprocess.run([binary, *args], check=False, capture_output=True)
            return
    logger.warning("Не удалось распаковать %s: нет zip/unrar/7z", archive)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="etl.scheduler", description="Демон ежедневного обновления ГАР"
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=DEFAULT_INTERVAL,
        help="интервал между итерациями, секунды (по умолчанию сутки)",
    )
    parser.add_argument(
        "--region", default=os.environ.get("GAR_REGION") or None, help="код субъекта РФ"
    )
    parser.add_argument(
        "--no-download",
        action="store_false",
        dest="download",
        help="не обращаться к fias.nalog.ru (офлайн-контур)",
    )
    parser.add_argument("--once", action="store_true", help="одна итерация и выход")
    parser.add_argument("-v", "--verbose", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    scheduler = Scheduler(args.interval, args.region, args.download)

    if args.once:
        return asyncio.run(_run_once(scheduler))

    loop = asyncio.new_event_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, scheduler.stop)
    try:
        return loop.run_until_complete(scheduler.run())
    finally:
        loop.close()


async def _run_once(scheduler: Scheduler) -> int:
    try:
        await scheduler.tick()
        return 0
    except Exception:  # noqa: BLE001
        logger.exception("Итерация обновления не удалась")
        return 1


if __name__ == "__main__":
    sys.exit(main())
