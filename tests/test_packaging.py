"""Проверки, что в образ попадёт ровно то, что нужно.

Эти тесты появились после реального инцидента: шаблон ``gar/`` в
``.gitignore`` (добавленный для выгрузок ГАР) совпал на любой глубине и
выкинул из коммита пакет ``shared/addrkit/gar``. Тесты на диске проходили,
а контейнеры падали на старте с ``ModuleNotFoundError: No module named
'addrkit.gar'``, потому что ``COPY shared`` копировал каталог без подпакета.

Чтобы такое не повторилось, здесь проверяется три вещи:

1. каждый ``*.py`` из ``api/``, ``etl/``, ``shared/``, ``tests/`` — в git;
2. ни один шаблон ``.gitignore`` не отбрасывает исходники;
3. все модули ``addrkit``, импортируемые кодом, разрешаются по ``PYTHONPATH``,
   который задан в Dockerfile (``/app:/app/shared``).
"""

from __future__ import annotations

import ast
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SOURCE_DIRS = ("api", "etl", "shared", "tests")
SERVICE_DIRS = ("api", "etl", "shared")


def _git(*args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=ROOT, capture_output=True, text=True, check=False
    )
    if result.returncode != 0:
        pytest.skip(f"git недоступен: {result.stderr.strip()}")
    return result.stdout


def _source_files() -> list[Path]:
    files: list[Path] = []
    for directory in SOURCE_DIRS:
        files.extend(
            path
            for path in (ROOT / directory).rglob("*")
            if path.is_file()
            and path.suffix in {".py", ".sql", ".txt"}
            and "__pycache__" not in path.parts
        )
    return sorted(files)


def test_all_source_files_are_tracked_by_git() -> None:
    """Каждый исходник должен быть в git — иначе он не попадёт в образ."""
    tracked = set(_git("ls-files").splitlines())
    missing = [
        str(path.relative_to(ROOT))
        for path in _source_files()
        if str(path.relative_to(ROOT)) not in tracked
    ]
    assert not missing, (
        "Эти файлы есть на диске, но не в git — в собранный образ они не попадут "
        f"(проверьте .gitignore): {missing}"
    )


def test_gitignore_does_not_hide_python_sources() -> None:
    """Ни один шаблон .gitignore не должен отбрасывать *.py проекта.

    ``git check-ignore`` возвращает 0, если путь игнорируется шаблоном —
    именно так ``gar/`` когда-то «съел» пакет ``addrkit/gar``.
    """
    py_files = [
        str(path.relative_to(ROOT))
        for directory in SOURCE_DIRS
        for path in (ROOT / directory).rglob("*.py")
        if "__pycache__" not in path.parts
    ]
    assert py_files, "не найдено ни одного Python-файла — тест бессмысленен"
    result = subprocess.run(
        ["git", "check-ignore", "--stdin"],
        cwd=ROOT,
        input="\n".join(py_files),
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode not in (0, 1):
        pytest.skip(f"git check-ignore недоступен: {result.stderr.strip()}")
    ignored = [line for line in result.stdout.splitlines() if line.strip()]
    assert not ignored, (
        f"Эти исходники игнорируются git и не попадут в образ: {ignored}. "
        "Привяжите шаблон к корню («/gar/», а не «gar/»)."
    )


def test_dockerfiles_put_shared_on_pythonpath() -> None:
    """Оба образа кладут /app и /app/shared в PYTHONPATH и копируют shared."""
    for dockerfile in ("api/Dockerfile", "etl/Dockerfile"):
        text = (ROOT / dockerfile).read_text(encoding="utf-8")
        assert "PYTHONPATH=/app:/app/shared" in text, f"{dockerfile}: нет PYTHONPATH"
        assert re.search(r"^COPY .*\bshared\b", text, re.MULTILINE), (
            f"{dockerfile}: не копирует каталог shared"
        )


def test_dockerignore_keeps_sources() -> None:
    """.dockerignore не отбрасывает пакеты, которые копируются в образ."""
    patterns = [
        line.strip()
        for line in (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    dangerous = [
        pattern
        for pattern in patterns
        if not pattern.startswith("!")
        and not pattern.startswith("/")
        and pattern.rstrip("/") in {"gar", "data", "api", "etl", "shared"}
    ]
    assert not dangerous, (
        f"Шаблоны .dockerignore без «/» отбросят пакеты на любой глубине: {dangerous}"
    )


def _imported_top_modules(path: Path) -> set[str]:
    """Собрать имена ``addrkit.*`` / ``api.*`` / ``etl.*``, которые импортирует файл."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except SyntaxError:  # pragma: no cover - битый файл поймают другие тесты
        return set()
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            modules.add(node.module)
    return {m for m in modules if m.split(".")[0] in {"addrkit", "api", "etl"}}


def test_all_local_packages_resolve() -> None:
    """Каждый локальный импорт указывает на существующий файл пакета.

    Ловит ситуацию «модуль есть на диске, но пакет потерян» (как с
    ``addrkit.gar``): импорт разрешается только если каталог реально
    существует и содержит ``__init__.py``.
    """
    broken: list[str] = []
    for directory in SERVICE_DIRS:
        for path in (ROOT / directory).rglob("*.py"):
            if "__pycache__" in path.parts:
                continue
            for module in _imported_top_modules(path):
                parts = module.split(".")
                target = ROOT / "shared" / parts[0]
                if parts[0] in {"api", "etl"}:
                    target = ROOT / parts[0]
                candidate = target.joinpath(*parts[1:]) if len(parts) > 1 else target
                if not (
                    (candidate / "__init__.py").exists()
                    or candidate.with_suffix(".py").exists()
                ):
                    broken.append(f"{path.relative_to(ROOT)}: {module}")
    assert not broken, f"Импорты не разрешаются: {broken}"


def test_gar_package_is_complete() -> None:
    """Пакет addrkit.gar на месте — именно его не хватало в образе."""
    gar = ROOT / "shared" / "addrkit" / "gar"
    assert (gar / "__init__.py").is_file()
    assert (gar / "types.py").is_file()
    tracked = _git("ls-files", "shared/addrkit/gar").splitlines()
    assert "shared/addrkit/gar/types.py" in tracked, (
        "shared/addrkit/gar/types.py не в git — образ снова соберётся без него"
    )
