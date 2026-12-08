r"""Сборка установщика ZvonOK для других Windows-ПК.

Результат:
  installer\ZvonOK-Setup.exe — самодостаточный установщик со встроенной сборкой;
  installer\Uninstall.exe    — маленький uninstaller, копируется в папку программы.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.settings_store import DEFAULTS  # noqa: E402

DIST = ROOT / "dist"
ASSETS = ROOT / "assets"
OUTPUT = ROOT / "installer"
ICON = ASSETS / "icon.ico"
STAGE = Path(tempfile.gettempdir()) / "opencode" / "zvonok-installer-stage"


def _stage_payload() -> Path:
    shutil.rmtree(STAGE, ignore_errors=True)
    payload = STAGE / "payload"
    payload.mkdir(parents=True, exist_ok=True)

    for name in ("ZvonOK.exe", "ZvonOK-app.exe", "runtime.version"):
        source = DIST / name
        if not source.exists():
            raise RuntimeError(f"Сначала соберите dist: не найден {source}")
        shutil.copy2(source, payload / name)

    runtime = DIST / "_internal"
    if not runtime.exists():
        raise RuntimeError(f"Сначала соберите dist: не найден {runtime}")
    shutil.copytree(runtime, payload / "_internal")

    data = payload / "data"
    data.mkdir(parents=True, exist_ok=True)
    # Чистые настройки: SIP-поля пустые, пароль не раздаётся.
    (data / "settings.json").write_text(
        json.dumps(DEFAULTS, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    (payload / "README.txt").write_text(
        "ZvonOK 1.0.0\n\n"
        "Запуск: ZvonOK.exe (ярлык на Рабочем столе или в меню Пуск).\n"
        "Настройки SIP: кнопка «Статус» в окне программы → вкладка «Настройки».\n"
        "Файл настроек: data\\settings.json рядом с ZvonOK.exe.\n"
        "Пароль в поставку не входит — укажите его на каждом ПК самостоятельно.\n"
        "Удаление: Пуск → ZvonOK → Удалить ZvonOK.\n",
        encoding="utf-8",
    )
    return payload


def _pyinstaller(name: str, payload: Path | None) -> Path:
    command = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onefile",
        "--noconsole",
        "--name",
        name,
        "--distpath",
        str(OUTPUT),
        "--workpath",
        str(STAGE / f"work-{name}"),
        "--specpath",
        str(STAGE / f"spec-{name}"),
        "--icon",
        str(ICON),
    ]
    if payload is not None:
        command += ["--add-data", f"{payload}{os.pathsep}payload"]
    command.append(str(ROOT / "build" / "zvonok_installer.py"))
    subprocess.run(command, check=True, cwd=ROOT)
    built = OUTPUT / f"{name}.exe"
    if not built.exists():
        raise RuntimeError(f"Не найден результат сборки: {built}")
    return built


def main() -> None:
    payload = _stage_payload()
    OUTPUT.mkdir(parents=True, exist_ok=True)

    print("Сборка Uninstall.exe…")
    uninstaller = _pyinstaller("Uninstall", None)
    shutil.copy2(uninstaller, payload / "Uninstall.exe")

    print("Сборка ZvonOK-Setup.exe…")
    setup = _pyinstaller("ZvonOK-Setup", payload)

    print(f"Готово: {setup}")
    print(f"Удаление: {OUTPUT / 'Uninstall.exe'}")


if __name__ == "__main__":
    main()
