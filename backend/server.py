"""FastAPI-сервер: REST + WebSocket для веб-интерфейса SIP-клиента."""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import mimetypes
import os
import sys
import threading
import time
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import __version__
from .settings_store import SettingsStore
from .sip_engine import SipEngine, SipError
from .win_helpers import cleanup_legacy_startup, set_run_at_startup

BASE_DIR = Path(__file__).resolve().parent.parent
FRONTEND_DIR = BASE_DIR / "frontend"


def _default_data_dir() -> Path:
    data_env = os.environ.get("ZVONOK_DATA") or os.environ.get("SIPDESK_DATA")
    if data_env:
        return Path(data_env).expanduser()
    if getattr(sys, "frozen", False):
        # В exe данные лежат рядом с исполняемым файлом. Если каталог
        # только для чтения (Program Files), используем профиль пользователя.
        beside_exe = Path(sys.executable).resolve().parent / "data"
        try:
            beside_exe.mkdir(parents=True, exist_ok=True)
            probe = beside_exe / ".write-test"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
            return beside_exe
        except OSError:
            appdata = os.environ.get("APPDATA")
            base = Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
            return base / "ZvonOK"
    return BASE_DIR / "data"


DATA_DIR = _default_data_dir()

log = logging.getLogger("zvonok.server")

def _is_ringing_incoming(call: dict[str, Any]) -> bool:
    """Входящий звонок, на который ещё можно ответить.

    PJSUA2 переводит входящий в early сразу после того, как мы отправили
    180 Ringing, поэтому одного state=incoming недостаточно.
    """
    return (
        call.get("direction") == "in"
        and not call.get("answeredAt")
        and call.get("state") in {"incoming", "early", "connecting"}
    )


# Настольная оболочка может подписаться на входящие звонки, чтобы поднимать
# окно и включать звук даже когда страница ещё не загружена (запуск в трее).
_desktop_incoming_hook: Callable[[bool, dict[str, Any]], None] | None = None
_desktop_incoming_state = False
_desktop_incoming_lock = threading.Lock()


def set_desktop_incoming_hook(
    hook: Callable[[bool, dict[str, Any]], None] | None,
) -> None:
    global _desktop_incoming_hook, _desktop_incoming_state
    with _desktop_incoming_lock:
        _desktop_incoming_hook = hook
        _desktop_incoming_state = False


def _notify_desktop_snapshot(data: dict[str, Any]) -> None:
    global _desktop_incoming_state
    with _desktop_incoming_lock:
        hook = _desktop_incoming_hook
        if hook is None:
            return
        incoming = next(
            (call for call in data.get("calls", []) if _is_ringing_incoming(call)),
            None,
        )
        active = incoming is not None
        if active == _desktop_incoming_state:
            return
        _desktop_incoming_state = active
        ui = data.get("settings", {}).get("ui", {})
        audio = data.get("settings", {}).get("audio", {})
        info = {
            "name": (incoming or {}).get("name") or (incoming or {}).get("number") or "Входящий звонок",
            "number": (incoming or {}).get("number") or "",
            "showOnIncoming": ui.get("showOnIncoming", True),
            "ringEnabled": audio.get("ringEnabled", True),
            "ringVolume": audio.get("ringVolume", 0.6),
        }
    # Не блокируем event loop: работа с окном и звуком идёт в отдельном потоке.
    threading.Thread(
        target=_safe_hook, args=(hook, active, info), name="zvonok-incoming", daemon=True
    ).start()


def _safe_hook(
    hook: Callable[[bool, dict[str, Any]], None], active: bool, info: dict[str, Any]
) -> None:
    try:
        hook(active, info)
    except Exception:  # noqa: BLE001
        log.debug("Ошибка уведомления настольной оболочки", exc_info=True)


class Hub:
    """Раздаёт события из потоков pjsua всем подключённым WebSocket-клиентам."""

    def __init__(self) -> None:
        self.clients: set[asyncio.Queue] = set()
        self.loop: asyncio.AbstractEventLoop | None = None

    def bind(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop

    def publish(self, event: dict[str, Any]) -> None:
        loop = self.loop
        if loop is None:
            return
        try:
            loop.call_soon_threadsafe(self._fanout, event)
        except RuntimeError:
            pass

    def _fanout(self, event: dict[str, Any]) -> None:
        if event.get("type") == "snapshot" and isinstance(event.get("data"), dict):
            _notify_desktop_snapshot(event["data"])
        for client in list(self.clients):
            if client.full():
                try:
                    client.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                client.put_nowait(event)
            except asyncio.QueueFull:
                pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    cleanup_legacy_startup()
    store = SettingsStore(DATA_DIR / "settings.json")
    if store.data["ui"]["startWithWindows"]:
        set_run_at_startup(True)
    hub = Hub()
    hub.bind(asyncio.get_running_loop())
    engine = SipEngine(hub.publish, DATA_DIR, store.data)

    app.state.store = store
    app.state.hub = hub
    app.state.engine = engine
    app.state.engine_error = None

    # Не держим запуск окна из-за инициализации PJSUA2: интерфейс появится
    # сразу, а SIP-стек подключится в фоне и пришлёт snapshot через WebSocket.
    async def _start_engine() -> None:
        try:
            await asyncio.to_thread(engine.start)
        except SipError as exc:
            log.error("SIP-движок недоступен: %s", exc)
            app.state.engine_error = str(exc)

    app.state.engine_task = asyncio.create_task(_start_engine())

    try:
        yield
    finally:
        task = getattr(app.state, "engine_task", None)
        if task is not None and not task.done():
            try:
                await task
            except Exception:  # noqa: BLE001 - ошибка уже записана в engine_error
                pass
        await asyncio.to_thread(engine.stop)


app = FastAPI(title="ZvonOK", version=__version__, lifespan=lifespan)


# --------------------------------------------------------------- pydantic
class SipPatch(BaseModel):
    host: str | None = None
    port: int | None = None
    transport: Literal["udp", "tcp"] | None = None
    username: str | None = None
    authId: str | None = None
    password: str | None = None
    domain: str | None = None
    displayName: str | None = None
    localPort: int | None = None
    expires: int | None = None


class AudioPatch(BaseModel):
    inputDevice: int | None = None
    outputDevice: int | None = None
    ringVolume: float | None = None
    ringEnabled: bool | None = None


class UiPatch(BaseModel):
    autoAnswer: bool | None = None
    autoAnswerDelay: int | None = None
    notifications: bool | None = None
    accentColor: str | None = None
    opacity: float | None = None
    startWithWindows: bool | None = None
    showOnIncoming: bool | None = None


class SettingsPatch(BaseModel):
    sip: SipPatch | None = None
    audio: AudioPatch | None = None
    ui: UiPatch | None = None


class CallRequest(BaseModel):
    number: str


class HoldRequest(BaseModel):
    hold: bool


class MuteRequest(BaseModel):
    mute: bool


class DtmfRequest(BaseModel):
    digits: str


class TransferRequest(BaseModel):
    number: str
    mode: Literal["blind", "attended"] = "blind"


class CompleteTransferRequest(BaseModel):
    targetCallId: int


class SwapRequest(BaseModel):
    otherCallId: int


class AudioRequest(BaseModel):
    inputDevice: int | None = None
    outputDevice: int | None = None


# ---------------------------------------------------------------- helpers
def _engine() -> SipEngine:
    return app.state.engine


def _settings() -> SettingsStore:
    return app.state.store


def _run(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except SipError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


async def _run_async(fn, *args, **kwargs):
    return await asyncio.to_thread(_run, fn, *args, **kwargs)


def _state_payload() -> dict[str, Any]:
    return {
        "settings": _settings().public(),
        "snapshot": _engine().snapshot(),
        "engineError": app.state.engine_error,
        "version": __version__,
    }


def _read_history(since: int, limit: int) -> dict[str, Any]:
    path = DATA_DIR / "calls.jsonl"
    items: list[dict[str, Any]] = []
    if path.exists():
        try:
            with path.open("r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(rec, dict) or rec.get("purpose") == "consult":
                        continue
                    stamp = int(rec.get("endedAt") or rec.get("startedAt") or 0)
                    if stamp > since:
                        items.append(rec)
        except OSError as exc:
            log.warning("Не удалось прочитать историю: %s", exc)
    items.sort(key=lambda rec: int(rec.get("startedAt") or 0))
    if limit > 0:
        items = items[-limit:]
    return {"items": items, "now": int(time.time() * 1000)}


# ----------------------------------------------------------------- routes
@app.get("/api/state")
async def get_state() -> dict[str, Any]:
    return _state_payload()


@app.get("/api/health")
async def health() -> dict[str, Any]:
    task = getattr(app.state, "engine_task", None)
    return {
        "ok": app.state.engine_error is None,
        "error": app.state.engine_error,
        "starting": bool(task is not None and not task.done()),
    }


@app.get("/api/devices")
async def get_devices() -> dict[str, Any]:
    devices = await _run_async(_engine().devices)
    return {"devices": devices}


@app.post("/api/settings")
async def save_settings(patch: SettingsPatch) -> dict[str, Any]:
    store = _settings()
    old = store.data
    new = store.apply_patch(patch.model_dump(exclude_none=True))

    if old["sip"] != new["sip"]:
        await _run_async(_engine().reconfigure, new)
    elif old["audio"] != new["audio"]:
        await _run_async(
            _engine().set_devices,
            int(new["audio"]["inputDevice"]),
            int(new["audio"]["outputDevice"]),
        )
    # Держим копию настроек в движке актуальной (в т.ч. ui без перезапуска).
    await _run_async(_engine().set_settings, new)
    if old["ui"]["startWithWindows"] != new["ui"]["startWithWindows"] or new["ui"][
        "startWithWindows"
    ]:
        set_run_at_startup(new["ui"]["startWithWindows"])
    return _state_payload()


@app.post("/api/connect")
async def connect() -> dict[str, Any]:
    settings = _settings().apply_patch({"ui": {"offline": False}})
    await _run_async(_engine().set_settings, settings)
    await _run_async(_engine().connect)
    return _state_payload()


@app.post("/api/disconnect")
async def disconnect() -> dict[str, Any]:
    settings = _settings().apply_patch({"ui": {"offline": True}})
    await _run_async(_engine().set_settings, settings)
    await _run_async(_engine().disconnect)
    return _state_payload()


@app.post("/api/audio")
async def set_audio(request: AudioRequest) -> dict[str, Any]:
    store = _settings()
    patch: dict[str, Any] = {}
    if request.inputDevice is not None:
        patch["inputDevice"] = request.inputDevice
    if request.outputDevice is not None:
        patch["outputDevice"] = request.outputDevice
    if patch:
        store.apply_patch({"audio": patch})
    current = store.data["audio"]
    devices = await _run_async(
        _engine().set_devices,
        int(current["inputDevice"]),
        int(current["outputDevice"]),
    )
    return {"devices": devices}


@app.get("/api/history")
async def get_history(since: int = 0, limit: int = 1000) -> dict[str, Any]:
    limit = max(1, min(limit, 5000))
    return _read_history(max(0, since), limit)


@app.post("/api/call")
async def make_call(request: CallRequest) -> dict[str, Any]:
    account = _engine().snapshot().get("account", {})
    if not account.get("connected"):
        raise HTTPException(
            status_code=409,
            detail="Офлайн — звонки не проходят. Включите «Онлайн» в меню «Статус».",
        )
    result = await _run_async(_engine().make_call, request.number)
    return {"ok": True, **result, "snapshot": _engine().snapshot()}


@app.post("/api/call/{call_id}/answer")
async def answer_call(call_id: int) -> dict[str, Any]:
    await _run_async(_engine().answer, call_id)
    return {"ok": True, "snapshot": _engine().snapshot()}


@app.post("/api/call/{call_id}/decline")
async def decline_call(call_id: int) -> dict[str, Any]:
    await _run_async(_engine().decline, call_id)
    return {"ok": True, "snapshot": _engine().snapshot()}


@app.post("/api/call/{call_id}/hangup")
async def hangup_call(call_id: int) -> dict[str, Any]:
    await _run_async(_engine().hangup, call_id)
    return {"ok": True, "snapshot": _engine().snapshot()}


@app.post("/api/call/{call_id}/hold")
async def hold_call(call_id: int, request: HoldRequest) -> dict[str, Any]:
    await _run_async(_engine().set_hold, call_id, request.hold)
    return {"ok": True, "snapshot": _engine().snapshot()}


@app.post("/api/call/{call_id}/mute")
async def mute_call(call_id: int, request: MuteRequest) -> dict[str, Any]:
    await _run_async(_engine().set_mute, call_id, request.mute)
    return {"ok": True, "snapshot": _engine().snapshot()}


@app.post("/api/call/{call_id}/dtmf")
async def dtmf_call(call_id: int, request: DtmfRequest) -> dict[str, Any]:
    await _run_async(_engine().send_dtmf, call_id, request.digits)
    return {"ok": True}


@app.post("/api/call/{call_id}/transfer")
async def transfer_call(call_id: int, request: TransferRequest) -> dict[str, Any]:
    if request.mode == "blind":
        await _run_async(_engine().blind_transfer, call_id, request.number)
        result: dict[str, Any] = {}
    else:
        result = await _run_async(_engine().start_consult, call_id, request.number)
    return {"ok": True, **result, "snapshot": _engine().snapshot()}


@app.post("/api/call/{call_id}/complete-transfer")
async def complete_transfer(call_id: int, request: CompleteTransferRequest) -> dict[str, Any]:
    await _run_async(_engine().complete_transfer, call_id, request.targetCallId)
    return {"ok": True, "snapshot": _engine().snapshot()}


@app.post("/api/call/{call_id}/cancel-consult")
async def cancel_consult(call_id: int) -> dict[str, Any]:
    await _run_async(_engine().cancel_consult, call_id)
    return {"ok": True, "snapshot": _engine().snapshot()}


@app.post("/api/call/{call_id}/swap")
async def swap_calls(call_id: int, request: SwapRequest) -> dict[str, Any]:
    await _run_async(_engine().swap_calls, call_id, request.otherCallId)
    return {"ok": True, "snapshot": _engine().snapshot()}


# -------------------------------------------------------------------- ws
@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket) -> None:
    await websocket.accept()
    hub: Hub = app.state.hub
    client: asyncio.Queue = asyncio.Queue(maxsize=300)
    hub.clients.add(client)
    try:
        await websocket.send_json({"type": "snapshot", "data": _engine().snapshot()})
        while True:
            try:
                event = await asyncio.wait_for(client.get(), timeout=20)
                await websocket.send_json(event)
            except asyncio.TimeoutError:
                await websocket.send_json({"type": "ping", "data": int(time.time() * 1000)})
    except (WebSocketDisconnect, RuntimeError):
        pass
    except Exception:  # noqa: BLE001
        log.debug("WebSocket закрыт", exc_info=True)
    finally:
        hub.clients.discard(client)


# ------------------------------------------------------------------ static
# На Windows `.webp` не всегда есть в системной базе MIME — без этого браузер
# получает эмблему как application/octet-stream.
mimetypes.add_type("image/webp", ".webp", True)
if FRONTEND_DIR.exists():
    app.mount("/", StaticFiles(directory=str(FRONTEND_DIR), html=True), name="frontend")
else:  # pragma: no cover
    log.error("Каталог frontend не найден: %s", FRONTEND_DIR)
