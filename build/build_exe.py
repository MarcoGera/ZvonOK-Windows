r"""Сборка настольного ZvonOK.exe (Windows, Python 3.12).

dist\ZvonOK.exe — маленький launcher. Он копирует основную onedir-сборку
(ZvonOK-app.exe + _internal) в локальный кэш и запускает её оттуда. Так EXE
не читает десятки DLL с сетевого диска при каждом старте.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
ASSETS = ROOT / "assets"
FRONTEND = ROOT / "frontend"
EMBLEM_SOURCE = ROOT / "emblem.webp"
EMBLEM = FRONTEND / "emblem.webp"
ICON = ASSETS / "icon.ico"
DIST = ROOT / "dist"
DIST_DATA = DIST / "data"
LOCAL_BUILD = Path(tempfile.gettempdir()) / "opencode" / "zvonok-build"


def sync_emblem() -> None:
    """Кладем эмблему из корня проекта туда, откуда её отдаёт веб-интерфейс."""
    if not EMBLEM_SOURCE.exists():
        return
    FRONTEND.mkdir(parents=True, exist_ok=True)
    if not EMBLEM.exists() or EMBLEM.read_bytes() != EMBLEM_SOURCE.read_bytes():
        shutil.copy2(EMBLEM_SOURCE, EMBLEM)
        print(f"Эмблема обновлена: {EMBLEM}")


def make_icon() -> None:
    ASSETS.mkdir(parents=True, exist_ok=True)
    source = EMBLEM_SOURCE if EMBLEM_SOURCE.exists() else EMBLEM
    if source.exists():
        image = Image.open(source).convert("RGBA")
        # Эмблема немного прямоугольная: аккуратно обрезаем её по центру
        # в квадрат, чтобы иконка окна/трея/EXE не растягивалась.
        side = min(image.size)
        left = (image.width - side) // 2
        top = (image.height - side) // 2
        image = image.crop((left, top, left + side, top + side))
        sizes = [(s, s) for s in (16, 24, 32, 48, 64, 96, 128, 256)]
        image.save(ICON, format="ICO", sizes=sizes)
        print(f"Иконка собрана из {source.name}: {ICON}")
        return
    if ICON.exists():
        return
    size = 256
    image = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((8, 8, size - 8, size - 8), radius=54, fill=(11, 18, 32, 255))
    draw.rounded_rectangle((28, 28, size - 28, size - 28), radius=40, outline=(56, 189, 248, 255), width=8)
    # Упрощённая телефонная трубка (запасная иконка, если эмблемы нет).
    draw.line(
        [(75, 72), (105, 66), (126, 120), (100, 139), (142, 181), (168, 156), (192, 178)],
        fill=(56, 189, 248, 255),
        width=22,
        joint="curve",
    )
    draw.ellipse((64, 61, 86, 83), fill=(56, 189, 248, 255))
    draw.ellipse((180, 166, 202, 188), fill=(56, 189, 248, 255))
    sizes = [(s, s) for s in (16, 24, 32, 48, 64, 96, 128, 256)]
    image.save(ICON, format="ICO", sizes=sizes)


def copy_user_data() -> None:
    DIST_DATA.mkdir(parents=True, exist_ok=True)
    for name in ("settings.json", "calls.jsonl"):
        source = ROOT / "data" / name
        target = DIST_DATA / name
        if source.exists() and not target.exists():
            shutil.copy2(source, target)
            print(f"Скопированы данные: {target}")


def _cache_root() -> Path:
    local = os.environ.get("LOCALAPPDATA")
    base = Path(local) if local else Path.home() / "AppData" / "Local"
    return base / "ZvonOK" / "runtime"


def prime_local_cache(version: str) -> None:
    """Чтобы первый запуск на машине сборщика тоже был быстрым."""
    current = _cache_root() / "current"
    try:
        shutil.rmtree(current, ignore_errors=True)
        current.mkdir(parents=True, exist_ok=True)
        shutil.copy2(DIST / "ZvonOK-app.exe", current / "ZvonOK-app.exe")
        shutil.copytree(DIST / "_internal", current / "_internal")
        (current / "runtime.version").write_text(version, encoding="utf-8")
        print(f"Локальный кэш обновлён: {current}")
    except OSError as exc:
        print(f"Не удалось обновить локальный кэш (launcher сделает это при старте): {exc}")


def build_app() -> None:
    sep = os.pathsep
    build_dir = LOCAL_BUILD / "dist"
    built_app = build_dir / "ZvonOK"
    command = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onedir",
        "--contents-directory",
        "_internal",
        "--noconsole",
        "--name",
        "ZvonOK",
        "--distpath",
        str(build_dir),
        "--workpath",
        str(LOCAL_BUILD / "work"),
        "--specpath",
        str(LOCAL_BUILD),
        "--icon",
        str(ICON),
        "--add-data",
        f"{ROOT / 'frontend'}{sep}frontend",
        "--add-data",
        f"{ASSETS}{sep}assets",
        "--collect-all",
        "pjsua2",
        "--collect-all",
        "webview",
        "--collect-all",
        "pystray",
        "--collect-all",
        "pythonnet",
        "--collect-all",
        "clr_loader",
        "--collect-all",
        "bottle",
        "--collect-all",
        "uvicorn",
        "--copy-metadata",
        "pydantic",
        "--copy-metadata",
        "pydantic_core",
        "--copy-metadata",
        "typing_extensions",
        "--hidden-import",
        "single_instance",
        str(ROOT / "desktop_app.py"),
    ]
    subprocess.run(command, check=True, cwd=ROOT)

    built_exe = built_app / "ZvonOK.exe"
    built_internal = built_app / "_internal"
    if not built_exe.exists() or not built_internal.exists():
        raise RuntimeError(f"Не найден результат сборки: {built_app}")

    shutil.rmtree(DIST / "_internal", ignore_errors=True)
    shutil.copy2(built_exe, DIST / "ZvonOK-app.exe")
    shutil.copytree(built_internal, DIST / "_internal")
    # Каталог от старой раскладки onedir больше не нужен.
    shutil.rmtree(DIST / "ZvonOK", ignore_errors=True)


def build_launcher() -> None:
    launcher_root = LOCAL_BUILD / "launcher"
    launcher_dist = launcher_root / "dist"
    command = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onefile",
        "--noconsole",
        "--name",
        "ZvonOK",
        "--distpath",
        str(launcher_dist),
        "--workpath",
        str(launcher_root / "work"),
        "--specpath",
        str(launcher_root),
        "--icon",
        str(ICON),
        "--hidden-import",
        "single_instance",
        str(ROOT / "build" / "zvonok_launcher.py"),
    ]
    subprocess.run(command, check=True, cwd=ROOT)
    # onefile кладёт exe сразу в distpath (без вложенной папки).
    built = launcher_dist / "ZvonOK.exe"
    if not built.exists():
        raise RuntimeError(f"Не найден launcher: {built}")
    shutil.copy2(built, DIST / "ZvonOK.exe")


def main() -> None:
    sync_emblem()
    make_icon()
    DIST.mkdir(parents=True, exist_ok=True)
    print("Сборка ZvonOK-app (onedir)…")
    build_app()
    print("Сборка быстрого ZvonOK.exe (launcher)…")
    build_launcher()

    version = uuid.uuid4().hex
    (DIST / "runtime.version").write_text(version, encoding="utf-8")
    prime_local_cache(version)
    copy_user_data()

    print(f"Готово: {DIST / 'ZvonOK.exe'}")


if __name__ == "__main__":
    main()
