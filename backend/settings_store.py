"""Хранение и валидация настроек приложения.

Настройки лежат в data/settings.json. Пароль хранится локально в открытом
виде (файл доступен только пользователю Windows) и никогда не отдаётся
обратно в браузер — API возвращает только флаг hasPassword.
"""

from __future__ import annotations

import copy
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any

HEX_COLOR = re.compile(r"^#[0-9a-fA-F]{6}$")

DEFAULTS: dict[str, Any] = {
    "sip": {
        "host": "",
        "port": 5060,
        "transport": "udp",
        "username": "",
        "authId": "",
        "password": "",
        "domain": "",
        "displayName": "",
        "localPort": 0,
        "expires": 300,
    },
    "audio": {
        "inputDevice": -1,
        "outputDevice": -1,
        "ringVolume": 0.6,
        "ringEnabled": True,
    },
    "ui": {
        "autoAnswer": False,
        "autoAnswerDelay": 2,
        "notifications": True,
        "accentColor": "#38bdf8",
        "opacity": 1.0,
        "startWithWindows": False,
        "showOnIncoming": True,
        "offline": False,
        "dnd": False,
    },
}


def _as_int(value: Any, default: int, lo: int, hi: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, number))


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    if isinstance(value, (int, float)):
        return bool(value)
    return default


def _as_float(value: Any, default: float, lo: float, hi: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, number))


def _clean(value: Any, limit: int = 255) -> str:
    return str(value or "").strip()[:limit]


def normalize(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Приводит произвольный словарь к известной схеме и валидным значениям."""
    raw = raw or {}
    sip_raw = raw.get("sip") or {}
    audio_raw = raw.get("audio") or {}
    ui_raw = raw.get("ui") or {}

    transport = _clean(sip_raw.get("transport"), 8).lower()
    if transport not in ("udp", "tcp"):
        transport = "udp"

    sip = {
        "host": _clean(sip_raw.get("host")),
        "port": _as_int(sip_raw.get("port"), 5060, 1, 65535),
        "transport": transport,
        "username": _clean(sip_raw.get("username"), 128),
        "authId": _clean(sip_raw.get("authId"), 128),
        "password": str(sip_raw.get("password") or "")[:256],
        "domain": _clean(sip_raw.get("domain")),
        "displayName": _clean(sip_raw.get("displayName"), 128),
        "localPort": _as_int(sip_raw.get("localPort"), 0, 0, 65535),
        "expires": _as_int(sip_raw.get("expires"), 300, 60, 3600),
    }
    audio = {
        "inputDevice": _as_int(audio_raw.get("inputDevice"), -1, -1, 10_000),
        "outputDevice": _as_int(audio_raw.get("outputDevice"), -1, -1, 10_000),
        "ringVolume": round(_as_float(audio_raw.get("ringVolume"), 0.6, 0.0, 1.0), 3),
        "ringEnabled": _as_bool(audio_raw.get("ringEnabled"), True),
    }
    color = _clean(ui_raw.get("accentColor"), 16).lower()
    if not HEX_COLOR.match(color):
        color = DEFAULTS["ui"]["accentColor"]
    ui = {
        "autoAnswer": _as_bool(ui_raw.get("autoAnswer"), False),
        "autoAnswerDelay": _as_int(ui_raw.get("autoAnswerDelay"), 2, 0, 30),
        "notifications": _as_bool(ui_raw.get("notifications"), True),
        "accentColor": color,
        "opacity": round(_as_float(ui_raw.get("opacity"), 1.0, 0.4, 1.0), 2),
        "startWithWindows": _as_bool(ui_raw.get("startWithWindows"), False),
        "showOnIncoming": _as_bool(ui_raw.get("showOnIncoming"), True),
        "offline": _as_bool(ui_raw.get("offline"), False),
        "dnd": _as_bool(ui_raw.get("dnd"), False),
    }
    return {"sip": sip, "audio": audio, "ui": ui}


def deep_merge(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    """Рекурсивно накладывает patch на base. None-значения означают «не менять»."""
    result = copy.deepcopy(base)
    for key, value in (patch or {}).items():
        if value is None:
            continue
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = value
    return result


class SettingsStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._data = normalize({})
        self.load()

    # ------------------------------------------------------------------ io
    def load(self) -> dict[str, Any]:
        if self.path.exists():
            try:
                with self.path.open("r", encoding="utf-8") as fh:
                    self._data = normalize(json.load(fh))
            except (OSError, ValueError):
                self._data = normalize({})
        else:
            self._data = normalize({})
        return self._data

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix="settings-", suffix=".json", dir=str(self.path.parent)
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(self._data, fh, ensure_ascii=False, indent=2)
            os.replace(tmp_name, self.path)
        finally:
            if os.path.exists(tmp_name):
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass

    # --------------------------------------------------------------- access
    @property
    def data(self) -> dict[str, Any]:
        return copy.deepcopy(self._data)

    def apply_patch(self, patch: dict[str, Any]) -> dict[str, Any]:
        self._data = normalize(deep_merge(self._data, patch))
        self.save()
        return self.data

    def replace(self, data: dict[str, Any]) -> dict[str, Any]:
        self._data = normalize(data)
        self.save()
        return self.data

    def public(self) -> dict[str, Any]:
        data = self.data
        password = data["sip"].pop("password", "")
        data["sip"]["hasPassword"] = bool(password)
        return data
