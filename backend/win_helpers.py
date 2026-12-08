"""Помощники Windows: автозапуск приложения через реестр пользователя."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

APP_NAME = "ZvonOK"
LEGACY_APP_NAME = "SIPDesk"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def _delete_value(key: Any, name: str) -> None:
    try:
        import winreg

        winreg.DeleteValue(key, name)
    except FileNotFoundError:
        pass


def cleanup_legacy_startup() -> None:
    """Удаляет запись автозапуска старого имени, если она осталась."""
    if os.name != "nt":
        return
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE
        ) as key:
            _delete_value(key, LEGACY_APP_NAME)
    except OSError:
        pass


def startup_command() -> str:
    """Команда для HKCU\\Run. В exe — сам файл, при запуске из исходников — pythonw."""
    # При запуске через быстрый launcher автозапуск должен указывать на него,
    # а не на копию приложения в локальном кэше.
    launcher = os.environ.get("ZVONOK_LAUNCHER")
    if launcher and Path(launcher).exists():
        return f'"{Path(launcher).resolve()}" --tray'
    if getattr(sys, "frozen", False):
        return f'"{Path(sys.executable).resolve()}" --tray'
    python = Path(sys.executable)
    pythonw = python.with_name("pythonw.exe")
    if pythonw.exists():
        python = pythonw
    entry = Path(sys.argv[0]).resolve()
    return f'"{python}" "{entry}" --tray'


def set_run_at_startup(enabled: bool) -> bool:
    """Включает/выключает автозапуск. Возвращает True при успехе."""
    if os.name != "nt":
        return False
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE
        ) as key:
            if enabled:
                winreg.SetValueEx(
                    key, APP_NAME, 0, winreg.REG_SZ, startup_command()
                )
            else:
                _delete_value(key, APP_NAME)
            _delete_value(key, LEGACY_APP_NAME)
        return True
    except OSError:
        return False


def is_run_at_startup() -> bool:
    if os.name != "nt":
        return False
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_QUERY_VALUE
        ) as key:
            winreg.QueryValueEx(key, APP_NAME)
        return True
    except OSError:
        return False
