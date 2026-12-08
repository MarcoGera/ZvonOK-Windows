r"""Маленький EXE, который быстро запускает ZvonOK из локального кэша.

Основная сборка PyInstaller (onedir) лежит рядом в dist\_internal и
ZvonOK-app.exe. Читать их напрямую с сетевого диска медленно, поэтому
launcher один раз копирует их в %LOCALAPPDATA%\ZvonOK\runtime\current
и дальше стартует оттуда. Настройки остаются в dist\data.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from single_instance import another_instance_running, signal_existing  # noqa: E402

APP_EXE = "ZvonOK-app.exe"
RUNTIME_DIR = "_internal"
VERSION_FILE = "runtime.version"


def _dist_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent / "dist"


def _cache_root() -> Path:
    local = os.environ.get("LOCALAPPDATA")
    base = Path(local) if local else Path.home() / "AppData" / "Local"
    return base / "ZvonOK" / "runtime"


def _is_local(path: Path) -> bool:
    """Установленная локально программа не нуждается в копировании в кэш."""
    text = str(path)
    return not (text.startswith("\\\\") or text.startswith("//"))


def _message(text: str) -> None:
    try:
        import ctypes

        ctypes.windll.user32.MessageBoxW(0, text, "ZvonOK", 0x10)
    except Exception:  # noqa: BLE001 - сообщение лучше, чем тихий выход
        print(text)


def _signature(folder: Path) -> str:
    version = folder / VERSION_FILE
    if version.exists():
        try:
            return version.read_text(encoding="utf-8").strip()
        except OSError:
            pass
    try:
        exe = folder / APP_EXE
        runtime = folder / RUNTIME_DIR
        return f"{exe.stat().st_size}:{exe.stat().st_mtime_ns}:{runtime.stat().st_mtime_ns}"
    except OSError:
        return ""


def _copy_runtime(dist: Path) -> bool:
    source_exe = dist / APP_EXE
    source_runtime = dist / RUNTIME_DIR
    if not source_exe.exists() or not source_runtime.exists():
        _message(
            "Не найдена основная сборка ZvonOK.\n"
            f"Проверьте, что рядом с ZvonOK.exe есть {APP_EXE} и папка {RUNTIME_DIR}."
        )
        return False

    root = _cache_root()
    try:
        root.mkdir(parents=True, exist_ok=True)
        staging = root / "next"
        shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source_exe, staging / APP_EXE)
        shutil.copytree(source_runtime, staging / RUNTIME_DIR)
        signature = _signature(dist)
        (staging / VERSION_FILE).write_text(signature, encoding="utf-8")

        current = root / "current"
        backup = root / "previous"
        shutil.rmtree(backup, ignore_errors=True)
        if current.exists():
            try:
                current.rename(backup)
            except OSError:
                shutil.rmtree(current, ignore_errors=True)
        try:
            staging.rename(current)
        except OSError:
            current.mkdir(parents=True, exist_ok=True)
            shutil.copy2(staging / APP_EXE, current / APP_EXE)
            old_runtime = current / RUNTIME_DIR
            if old_runtime.exists():
                shutil.rmtree(old_runtime, ignore_errors=True)
            shutil.copytree(staging / RUNTIME_DIR, old_runtime)
            shutil.copy2(staging / VERSION_FILE, current / VERSION_FILE)
        shutil.rmtree(staging, ignore_errors=True)
        shutil.rmtree(backup, ignore_errors=True)
        return True
    except OSError as exc:
        _message(f"Не удалось подготовить локальный кэш ZvonOK: {exc}")
        return False


def main() -> int:
    if another_instance_running():
        # Быстрый путь: не распаковываем и не запускаем вторую копию.
        signal_existing()
        return 0

    dist = _dist_dir()
    # Обычная установка уже лежит на локальном диске — запускаем напрямую,
    # без копирования десятков МБ. Кэш нужен только для сетевой шары.
    local_install = _is_local(dist)
    cache = dist if local_install else _cache_root() / "current"
    if not local_install:
        expected = _signature(dist)
        actual = _signature(cache) if cache.exists() else ""
        if not expected or expected != actual or not (cache / APP_EXE).exists():
            if not _copy_runtime(dist):
                return 1

    if not (cache / APP_EXE).exists() or not (cache / RUNTIME_DIR).exists():
        _message(
            "Не найдена основная сборка ZvonOK.\n"
            f"Проверьте, что рядом с ZvonOK.exe есть {APP_EXE} и папка {RUNTIME_DIR}."
        )
        return 1

    env = os.environ.copy()
    if not env.get("ZVONOK_DATA") and not env.get("SIPDESK_DATA"):
        env["ZVONOK_DATA"] = str(dist / "data")
    # Автозапуск должен ссылаться на launcher, а не на копию в локальном кэше.
    env["ZVONOK_LAUNCHER"] = str(Path(sys.executable).resolve())

    try:
        subprocess.Popen(
            [str(cache / APP_EXE), *sys.argv[1:]],
            cwd=str(cache),
            env=env,
            creationflags=getattr(subprocess, "DETACHED_PROCESS", 0),
        )
    except OSError as exc:
        _message(f"Не удалось запустить ZvonOK: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
