"""SIP-движок на PJSUA2.

Вся работа с pjsua2 идёт в одном выделенном потоке (pjsua2 не любит вызовы
из произвольных потоков). Публичные методы складывают задачу в очередь и
ждут результат. События (состояние регистрации, звонков, медиа) приходят из
потоков pjsua и пересылаются в веб-интерфейс через callback emit.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import queue
import re
import threading
import time
import uuid
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FutureTimeout
from pathlib import Path
from typing import Any, Callable

import pjsua2 as pj

log = logging.getLogger("zvonok.sip")

CALL_STATE_MAP = {
    pj.PJSIP_INV_STATE_NULL: "idle",
    pj.PJSIP_INV_STATE_CALLING: "calling",
    pj.PJSIP_INV_STATE_INCOMING: "incoming",
    pj.PJSIP_INV_STATE_EARLY: "early",
    pj.PJSIP_INV_STATE_CONNECTING: "connecting",
    pj.PJSIP_INV_STATE_CONFIRMED: "confirmed",
    pj.PJSIP_INV_STATE_DISCONNECTED: "disconnected",
}


class SipError(RuntimeError):
    """Ошибка SIP-движка, пригодная для показа пользователю."""


def sanitize(value: Any) -> Any:
    """Убирает одиночные UTF-16 surrogates из строк pjsua2 (имена устройств и пр.).

    PJSUA2 на Windows иногда возвращает строки с непарными суррогатами, которые
    невозможно сериализовать в UTF-8/JSON. Заменяем их на «?».
    """
    if isinstance(value, str):
        try:
            value.encode("utf-8")
            return value
        except UnicodeEncodeError:
            return value.encode("utf-8", "replace").decode("utf-8")
    if isinstance(value, dict):
        return {sanitize(key): sanitize(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [sanitize(item) for item in value]
    return value


def decode_ansi(value: str) -> str:
    """PJSUA2 отдаёт имена WMME-устройств в ANSI (cp1251) через surrogateescape."""
    if not isinstance(value, str):
        return value
    try:
        value.encode("utf-8")
        return value
    except UnicodeEncodeError:
        try:
            return value.encode("utf-8", "surrogateescape").decode("cp1251")
        except (UnicodeDecodeError, UnicodeEncodeError):
            return sanitize(value)


def _pj_error(exc: BaseException) -> str:
    try:
        info = exc.info()  # type: ignore[attr-defined]
        reason = getattr(info, "reason", "") or str(exc)
        code = getattr(info, "code", 0)
        message = f"{reason} (код {code})" if code else reason
    except Exception:
        message = str(exc) or exc.__class__.__name__
    return str(sanitize(message))


def parse_remote_uri(uri: str) -> tuple[str, str]:
    """Возвращает (display_name, number) из SIP URI."""
    text = (uri or "").strip()
    name = ""
    match = re.match(r'^\s*"([^"]*)"\s*<([^>]*)>', text)
    if match:
        name = match.group(1).strip()
        text = match.group(2)
    else:
        match = re.match(r"^\s*([^<>\s]+)\s*<([^>]*)>", text)
        if match:
            name = match.group(1).strip()
            text = match.group(2)

    match = re.match(r"^(?:sips?|tel):([^@;>]+)", text, re.IGNORECASE)
    if match:
        return name, match.group(1).strip()
    return name, text.strip()


class MyCall(pj.Call):
    def __init__(
        self,
        account: "MyAccount",
        call_id: int,
        engine: "SipEngine",
        direction: str,
        number: str = "",
        name: str = "",
        purpose: str = "normal",
        parent_id: int | None = None,
    ):
        pj.Call.__init__(self, account, call_id)
        self.engine = engine
        self._held = False
        self._muted = False
        self._media_index: int | None = None
        self._media_connected = False
        now = int(time.time() * 1000)
        self.record: dict[str, Any] = {
            "id": uuid.uuid4().hex,
            "direction": direction,
            "number": number,
            "name": name or "",
            "remoteUri": "",
            "account": engine.account_uri(),
            "startedAt": now,
            "answeredAt": None,
            "endedAt": None,
            "durationSec": 0,
            "totalSec": 0,
            "status": "ringing" if direction == "in" else "dialing",
            "lastCode": None,
            "lastReason": "",
            "transferTo": None,
            "transferMode": None,
            "transferred": False,
            "sipCallId": "",
            "purpose": purpose,
            "parentId": parent_id,
        }

    # ------------------------------------------------------------- callbacks
    def onCallState(self, prm) -> None:  # noqa: N802 (API pjsua2)
        self.engine._on_call_state(self)

    def onCallMediaState(self, prm) -> None:  # noqa: N802
        self.engine._on_call_media_state(self)

    def onCallTransferStatus(self, prm) -> None:  # noqa: N802
        if not prm.finalNotify:
            return
        ok = 200 <= int(prm.statusCode) < 300
        if ok:
            self.record["transferred"] = True
        else:
            # REFER отклонён — снимаем метку перевода, чтобы она не попала
            # в журнал и интерфейс как успешная.
            self.record["transferTo"] = None
            self.record["transferMode"] = None
            self.record["transferred"] = False
        self.engine.emit(
            {
                "type": "toast",
                "data": {
                    "kind": "success" if ok else "error",
                    "text": (
                        "Перевод выполнен"
                        if ok
                        else f"Перевод не выполнен: {prm.reason or prm.statusCode}"
                    ),
                },
            }
        )
        self.engine._refresh_snapshot(emit=True)

    # -------------------------------------------------------------- snapshot
    def snapshot(self) -> dict[str, Any]:
        info = self.getInfo()
        rec = self.record
        duration = 0
        if rec["answeredAt"]:
            duration = max(0, int((time.time() * 1000 - rec["answeredAt"]) / 1000))
        remote_hold = False
        try:
            remote_hold = any(
                int(media.status) == pj.PJSUA_CALL_MEDIA_REMOTE_HOLD
                for media in info.media
            )
        except Exception:
            pass
        return {
            "id": int(self.getId()),
            "recordId": rec["id"],
            "direction": rec["direction"],
            "number": rec["number"],
            "name": rec["name"],
            "remoteUri": rec["remoteUri"] or info.remoteUri,
            "state": CALL_STATE_MAP.get(int(info.state), "unknown"),
            "stateText": info.stateText,
            "held": bool(self._held),
            "muted": bool(self._muted),
            "mediaActive": bool(self._media_connected),
            "remoteHold": remote_hold,
            "startedAt": rec["startedAt"],
            "answeredAt": rec["answeredAt"],
            "durationSec": duration,
            "purpose": rec["purpose"],
            "parentId": rec["parentId"],
            "transferTo": rec["transferTo"],
            "lastCode": int(info.lastStatusCode),
            "lastReason": info.lastReason or "",
        }


class MyAccount(pj.Account):
    def __init__(self, engine: "SipEngine"):
        pj.Account.__init__(self)
        self.engine = engine

    def onRegState(self, prm) -> None:  # noqa: N802
        self.engine._on_reg_state(prm)

    def onIncomingCall(self, prm) -> None:  # noqa: N802
        self.engine._on_incoming_call(prm)

    def onCallReplaced(self, prm) -> None:  # noqa: N802
        self.engine._on_call_replaced(prm)


class SipEngine:
    def __init__(
        self,
        emit: Callable[[dict[str, Any]], None],
        data_dir: Path,
        settings: dict[str, Any],
    ):
        self._emit_raw = emit
        self._data_dir = Path(data_dir)
        self._data_dir.mkdir(parents=True, exist_ok=True)
        self._history_path = self._data_dir / "calls.jsonl"
        self._settings = copy.deepcopy(settings)

        self._cmd: queue.Queue = queue.Queue()
        self._calls: dict[int, MyCall] = {}
        # Завершённые звонки держим некоторое время, чтобы pjsua не обратился
        # к уже собранному Python-объекту во время обработки колбэка.
        self._graveyard: list[MyCall] = []
        self._lock = threading.RLock()
        self._ep: pj.Endpoint | None = None
        self._account: MyAccount | None = None
        self._transport_ids: dict[str, int] = {}
        self._reg: dict[str, Any] = {}
        self._devices: dict[str, Any] = {
            "items": [],
            "input": -1,
            "output": -1,
            "nullAudio": False,
        }
        self._snapshot: dict[str, Any] = {
            "account": {},
            "calls": [],
            "devices": copy.deepcopy(self._devices),
            "ts": 0,
        }

        self._ready = threading.Event()
        self._alive = False
        self._init_error: str | None = None
        self._thread = threading.Thread(target=self._run, name="sip-worker", daemon=True)

    # ------------------------------------------------------------ lifecycle
    def start(self, timeout: float = 20.0) -> None:
        self._thread.start()
        if not self._ready.wait(timeout):
            raise SipError("SIP-движок не запустился за отведённое время")
        if self._init_error:
            raise SipError(self._init_error)

    def stop(self, timeout: float = 12.0) -> None:
        if self._thread.is_alive():
            self._alive = False
            self._cmd.put(None)
            self._thread.join(timeout)

    def _run(self) -> None:
        try:
            self._init_endpoint()
            self._alive = True
            self._refresh_snapshot(emit=True)
        except Exception as exc:  # noqa: BLE001
            log.exception("Не удалось инициализировать PJSUA2")
            self._init_error = str(sanitize(f"Не удалось запустить SIP-стек: {exc}"))
            self._ready.set()
            return
        finally:
            self._ready.set()

        # pjsua2 на Windows падает в SWIG-директорах, если колбэки приходят
        # из собственных worker-потоков pjsua. Поэтому работаем в режиме
        # опроса: threadCnt=0 и libHandleEvents на зарегистрированном потоке.
        while True:
            try:
                item = self._cmd.get_nowait()
            except queue.Empty:
                if self._ep is not None:
                    try:
                        self._ep.libHandleEvents(10)
                    except pj.Error as exc:
                        log.debug("libHandleEvents: %s", _pj_error(exc))
                continue
            if item is None:
                break
            fn, future = item
            try:
                future.set_result(fn())
            except BaseException as exc:  # noqa: BLE001
                future.set_exception(exc)
            if self._ep is not None:
                try:
                    self._ep.libHandleEvents(0)
                except pj.Error:
                    pass

        try:
            self._hangup_all()
            self._destroy_account()
            if self._ep is not None:
                self._ep.libDestroy()
        except Exception:  # noqa: BLE001
            log.exception("Ошибка при остановке PJSUA2")
        finally:
            self._ep = None
            self._alive = False
            log.info("SIP-движок остановлен")

    def _submit(self, fn: Callable[[], Any], timeout: float = 30.0) -> Any:
        if self._init_error:
            raise SipError(self._init_error)
        if not self._alive:
            raise SipError("SIP-движок не запущен")
        future: Future = Future()
        self._cmd.put((fn, future))
        try:
            return future.result(timeout)
        except FutureTimeout as exc:
            raise SipError("SIP-движок не ответил вовремя") from exc

    def _call(self, fn: Callable[[], Any], timeout: float = 30.0) -> Any:
        try:
            return self._submit(fn, timeout)
        except SipError:
            raise
        except pj.Error as exc:
            raise SipError(_pj_error(exc)) from exc
        except Exception as exc:  # noqa: BLE001
            raise SipError(str(exc) or exc.__class__.__name__) from exc

    # ------------------------------------------------------------- endpoint
    def _init_endpoint(self) -> None:
        sip = self._settings["sip"]
        ep = pj.Endpoint()
        ep.libCreate()
        ep.libRegisterThread("sip-worker")

        cfg = pj.EpConfig()
        cfg.logConfig.level = 4
        cfg.logConfig.consoleLevel = 0
        cfg.logConfig.msgLogging = 0
        cfg.logConfig.filename = str(self._data_dir / "pjsip.log")
        cfg.logConfig.fileFlags = pj.PJ_O_APPEND
        cfg.uaConfig.maxCalls = 8
        cfg.uaConfig.threadCnt = 0  # события обрабатываем сами в libHandleEvents
        cfg.uaConfig.userAgent = "ZvonOK/1.0 (PJSUA2)"
        cfg.medConfig.clockRate = 8000
        cfg.medConfig.sndClockRate = 8000
        cfg.medConfig.channelCount = 1
        cfg.medConfig.audioFramePtime = 20
        cfg.medConfig.ecTailLen = 200
        cfg.medConfig.noVad = True
        ep.libInit(cfg)

        self._ep = ep
        self._create_transports(int(sip.get("localPort") or 0))
        ep.libStart()
        self._apply_codecs()
        self._refresh_audio_devices()
        self._apply_audio()
        if not self._settings.get("ui", {}).get("offline"):
            self._create_account()
        log.info("PJSUA2 запущен, версия %s", ep.libVersion().full)

    def _create_transports(self, preferred_port: int) -> None:
        assert self._ep is not None
        protocols = (
            ("udp", pj.PJSIP_TRANSPORT_UDP),
            ("tcp", pj.PJSIP_TRANSPORT_TCP),
        )
        ports = [preferred_port] if preferred_port else [0]
        if preferred_port:
            ports.append(0)  # если порт занят — пробуем случайный

        for proto, transport_type in protocols:
            created = False
            for port in ports:
                tcfg = pj.TransportConfig()
                tcfg.port = int(port)
                tcfg.boundAddress = "0.0.0.0"
                try:
                    self._transport_ids[proto] = self._ep.transportCreate(
                        transport_type, tcfg
                    )
                    created = True
                    if port != preferred_port:
                        log.warning(
                            "Транспорт %s занял порт %s вместо %s",
                            proto.upper(),
                            port,
                            preferred_port,
                        )
                    break
                except pj.Error as exc:
                    log.warning("Транспорт %s на порту %s: %s", proto, port, _pj_error(exc))
            if not created:
                log.error("Не удалось создать транспорт %s", proto.upper())

        if not self._transport_ids:
            raise SipError("Не удалось открыть SIP-транспорт (порты заняты?)")

    def _apply_codecs(self) -> None:
        assert self._ep is not None
        preferred = {
            "G722": 255,
            "PCMU": 254,
            "PCMA": 253,
            "GSM": 180,
            "OPUS": 150,
        }
        try:
            for info in self._ep.codecEnum2():
                codec_id = info.codecId
                base = codec_id.split("/")[0].upper()
                if base in preferred:
                    try:
                        self._ep.codecSetPriority(codec_id, preferred[base])
                    except pj.Error:
                        pass
        except pj.Error as exc:
            log.warning("Не удалось настроить кодеки: %s", _pj_error(exc))

    # ---------------------------------------------------------------- audio
    def _refresh_audio_devices(self) -> None:
        assert self._ep is not None
        adm = self._ep.audDevManager()
        items: list[dict[str, Any]] = []
        try:
            adm.refreshDevs()
        except pj.Error:
            pass
        try:
            for dev in adm.enumDev2():
                items.append(
                    {
                        "id": int(dev.id),
                        "name": decode_ansi(dev.name) or f"Устройство {dev.id}",
                        "driver": decode_ansi(dev.driver) or "",
                        "inputs": int(dev.inputCount),
                        "outputs": int(dev.outputCount),
                    }
                )
        except pj.Error as exc:
            log.warning("Не удалось получить аудиоустройства: %s", _pj_error(exc))

        has_input = any(item["inputs"] > 0 for item in items)
        null_audio = not items or not has_input
        if null_audio:
            log.warning(
                "Не найдено устройство записи звука — звонки будут без звука"
                if items
                else "Аудиоустройства не найдены — звонки будут без звука"
            )
            try:
                adm.setNullDev()
            except pj.Error:
                pass

        current_in = current_out = -1
        try:
            current_in = int(adm.getCaptureDev())
        except pj.Error:
            pass
        try:
            current_out = int(adm.getPlaybackDev())
        except pj.Error:
            pass
        self._devices = {
            "items": items,
            "input": current_in,
            "output": current_out,
            "nullAudio": null_audio,
        }

    def _apply_audio(self) -> None:
        if self._ep is None:
            return
        adm = self._ep.audDevManager()
        audio = self._settings["audio"]
        if self._devices.get("nullAudio"):
            try:
                adm.setNullDev()
            except pj.Error:
                pass
            return

        known = {int(item["id"]) for item in self._devices["items"]}
        for key, setter in (
            ("inputDevice", "setCaptureDev"),
            ("outputDevice", "setPlaybackDev"),
        ):
            device_id = int(audio.get(key, -1))
            if device_id >= 0 and device_id not in known:
                continue
            try:
                # -1 возвращает устройство по умолчанию (важно после setNullDev).
                getattr(adm, setter)(device_id if device_id >= 0 else -1)
            except pj.Error as exc:
                log.warning("Не удалось выбрать аудиоустройство %s: %s", device_id, _pj_error(exc))

        try:
            self._devices["input"] = int(adm.getCaptureDev())
        except pj.Error:
            pass
        try:
            self._devices["output"] = int(adm.getPlaybackDev())
        except pj.Error:
            pass

    # --------------------------------------------------------------- account
    def account_uri(self) -> str:
        sip = self._settings["sip"]
        if not sip.get("username"):
            return ""
        domain = sip.get("domain") or sip.get("host") or ""
        return f'{sip["username"]}@{domain}' if domain else sip["username"]

    def _create_account(self) -> None:
        sip = self._settings["sip"]
        if not sip.get("host") or not sip.get("username"):
            self._reg = {}
            return
        assert self._ep is not None

        domain = sip.get("domain") or sip["host"]
        user = sip["username"]
        display = sip.get("displayName") or ""
        id_uri = (
            f'"{display}" <sip:{user}@{domain}>' if display else f"sip:{user}@{domain}"
        )

        port = int(sip.get("port") or 5060)
        host_port = sip["host"] if port == 5060 else f'{sip["host"]}:{port}'
        registrar = f"sip:{host_port}"
        transport = sip.get("transport", "udp")
        if transport == "tcp":
            registrar += ";transport=tcp"

        acfg = pj.AccountConfig()
        acfg.idUri = id_uri
        acfg.regConfig.registrarUri = registrar
        acfg.regConfig.registerOnAdd = True
        acfg.regConfig.timeoutSec = int(sip.get("expires") or 300)
        acfg.regConfig.retryIntervalSec = 30
        acfg.regConfig.firstRetryIntervalSec = 3
        acfg.regConfig.delayBeforeRefreshSec = 5
        acfg.regConfig.dropCallsOnFail = False
        acfg.regConfig.contactParams = ""

        auth_id = sip.get("authId") or user
        cred = pj.AuthCredInfo("digest", "*", auth_id, 0, sip.get("password") or "")
        acfg.sipConfig.authCreds.append(cred)

        transport_id = self._transport_ids.get(transport)
        if transport_id is not None:
            acfg.sipConfig.transportId = transport_id

        acfg.mediaConfig.srtpUse = pj.PJMEDIA_SRTP_DISABLED
        acfg.natConfig.iceEnabled = False
        acfg.callConfig.holdType = pj.PJSUA_CALL_HOLD_TYPE_RFC3264

        account = MyAccount(self)
        account.create(acfg, True)
        self._account = account
        log.info("Аккаунт %s создан, регистратор %s", id_uri, registrar)

    def _destroy_account(self) -> None:
        account = self._account
        self._account = None
        self._reg = {}
        if account is None:
            return
        try:
            account.shutdown()
        except pj.Error as exc:
            log.warning("Ошибка при удалении аккаунта: %s", _pj_error(exc))

    def _hangup_all(self) -> None:
        # Ссылки на звонки не удаляем: pjsua вызовет onCallState(DISCONNECTED),
        # который завершит запись и уберёт объект из _calls.
        for call in list(self._calls.values()):
            if call.record.get("endedAt"):
                continue
            try:
                call.hangup(pj.CallOpParam(True))
            except pj.Error:
                pass

    # -------------------------------------------------------------- snapshot
    def _account_snapshot(self) -> dict[str, Any]:
        sip = self._settings["sip"]
        configured = bool(sip.get("host") and sip.get("username"))
        connected = self._account is not None
        registered = bool(self._reg.get("registered"))
        if registered:
            status = "Зарегистрирован"
        elif not configured:
            status = "Не подключено"
        elif not connected:
            status = "Отключено"
        else:
            status = self._reg.get("status") or "Не зарегистрирован"
        return {
            "configured": configured,
            "connected": connected,
            "registered": registered,
            "status": status,
            "code": int(self._reg.get("code") or 0),
            "expires": int(self._reg.get("expires") or 0),
            "uri": self._reg.get("uri") or (self.account_uri() if configured else ""),
            "server": (
                f'{sip["host"]}:{sip["port"]}/{sip.get("transport", "udp")}'
                if configured
                else ""
            ),
        }

    def _public_settings(self) -> dict[str, Any]:
        data = copy.deepcopy(self._settings)
        sip = data.get("sip")
        if isinstance(sip, dict):
            sip["hasPassword"] = bool(sip.pop("password", ""))
        return data

    def _refresh_snapshot(self, emit: bool = False) -> None:
        calls: list[dict[str, Any]] = []
        for call in list(self._calls.values()):
            if call.record.get("endedAt"):
                continue
            try:
                calls.append(call.snapshot())
            except pj.Error:
                continue
        calls.sort(key=lambda item: item["startedAt"])
        snapshot = sanitize(
            {
                "account": self._account_snapshot(),
                "calls": calls,
                "devices": copy.deepcopy(self._devices),
                "settings": self._public_settings(),
                "ts": int(time.time() * 1000),
            }
        )
        with self._lock:
            self._snapshot = snapshot
        if emit:
            self.emit({"type": "snapshot", "data": copy.deepcopy(snapshot)})

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._snapshot)

    # --------------------------------------------------------------- events
    def emit(self, event: dict[str, Any]) -> None:
        try:
            self._emit_raw(sanitize(event))
        except Exception:  # noqa: BLE001
            log.exception("Не удалось отправить событие в интерфейс")

    def _on_reg_state(self, prm) -> None:
        try:
            info = self._account.getInfo() if self._account else None
            if info is not None:
                self._reg = {
                    "registered": bool(info.regIsActive),
                    "status": info.regStatusText,
                    "code": int(info.regStatus),
                    "expires": int(info.regExpiresSec),
                    "uri": info.uri,
                }
        except pj.Error as exc:
            log.warning("Ошибка чтения статуса регистрации: %s", _pj_error(exc))
        if prm is not None and int(getattr(prm, "code", 0)) >= 400:
            log.warning(
                "Регистрация не удалась: %s %s", prm.code, getattr(prm, "reason", "")
            )
        self._refresh_snapshot(emit=True)

    def _on_incoming_call(self, prm) -> None:
        if self._account is None:
            return
        try:
            call = MyCall(self._account, int(prm.callId), self, "in")
            info = call.getInfo()
            name, number = parse_remote_uri(info.remoteUri)
            call.record.update(
                {
                    "number": number or "unknown",
                    "name": name,
                    "remoteUri": info.remoteUri,
                    "sipCallId": info.callIdString,
                }
            )
            self._calls[call.getId()] = call
            ring = pj.CallOpParam(True)
            ring.statusCode = 180
            call.answer(ring)
            self._refresh_snapshot(emit=True)
        except pj.Error as exc:
            log.warning("Ошибка обработки входящего звонка: %s", _pj_error(exc))

    def _on_call_replaced(self, prm) -> None:
        """Кто-то переводит звонок на нас (INVITE с Replaces) — принимаем."""
        if self._account is None:
            return
        try:
            call = MyCall(self._account, int(prm.newCallId), self, "in")
            info = call.getInfo()
            name, number = parse_remote_uri(info.remoteUri)
            call.record.update(
                {
                    "number": number or "unknown",
                    "name": name,
                    "remoteUri": info.remoteUri,
                    "sipCallId": info.callIdString,
                }
            )
            self._calls[call.getId()] = call
            # PJSUA2 должен использовать наш объект для нового звонка, иначе
            # колбэки будут приходить на старый Call, который скоро исчезнет.
            prm.newCall = call
            answer = pj.CallOpParam(True)
            answer.statusCode = 200
            call.answer(answer)
            self.emit(
                {
                    "type": "toast",
                    "data": {"kind": "info", "text": "Принят переведённый звонок"},
                }
            )
            self._refresh_snapshot(emit=True)
        except pj.Error as exc:
            log.warning("Ошибка приёма переведённого звонка: %s", _pj_error(exc))

    def _on_call_state(self, call: MyCall) -> None:
        if call.record.get("endedAt"):
            return
        try:
            info = call.getInfo()
        except pj.Error:
            return

        call_id = call.getId()
        if call_id >= 0:
            self._calls.setdefault(call_id, call)

        now = int(time.time() * 1000)
        if int(info.state) == pj.PJSIP_INV_STATE_CONFIRMED:
            if not call.record["answeredAt"]:
                call.record["answeredAt"] = now
                call.record["status"] = "answered"
            call._held = False
        elif int(info.state) == pj.PJSIP_INV_STATE_DISCONNECTED:
            self._finalize_call(call, info, now)
            self._calls.pop(call_id, None)
            self._graveyard.append(call)
            del self._graveyard[:-16]
            self._refresh_snapshot(emit=True)
            return

        call.record["lastCode"] = int(info.lastStatusCode)
        call.record["lastReason"] = info.lastReason or ""
        self._refresh_snapshot(emit=True)

    def _finalize_call(self, call: MyCall, info, now: int) -> None:
        rec = call.record
        if rec.get("endedAt"):
            return
        rec["endedAt"] = now
        code = int(info.lastStatusCode)
        rec["lastCode"] = code
        rec["lastReason"] = info.lastReason or ""
        rec["totalSec"] = max(0, (now - int(rec["startedAt"])) // 1000)
        rec["transferred"] = bool(rec.get("transferTo"))

        if rec["answeredAt"]:
            rec["durationSec"] = max(0, (now - int(rec["answeredAt"])) // 1000)
            rec["status"] = "answered"
        elif rec["direction"] == "in":
            if rec.get("declinedByUser"):
                rec["status"] = "declined"
            elif code in (486, 600):
                rec["status"] = "busy"
            else:
                rec["status"] = "missed"
        else:
            if rec.get("cancelledByUser"):
                rec["status"] = "cancelled"
            elif code == 486:
                rec["status"] = "busy"
            elif code in (408, 480):
                rec["status"] = "noanswer"
            elif code >= 400:
                rec["status"] = "failed"
            else:
                rec["status"] = "cancelled"

        # Внутренняя консультационная нога не попадает в историю звонков.
        if rec.get("purpose") == "consult":
            # Если консультация завершилась без перевода (абонент не ответил,
            # положил трубку или пользователь отменил её), возвращаем исходный
            # звонок с удержания. При успешном attended-переводе у родительского
            # звонка уже установлен transferTo — тогда ничего не трогаем.
            parent_id = rec.get("parentId")
            if parent_id is not None:
                parent = self._calls.get(int(parent_id))
                if (
                    parent is not None
                    and parent.record.get("answeredAt")
                    and not parent.record.get("endedAt")
                    and not parent.record.get("transferTo")
                ):
                    try:
                        self._set_hold(parent, False)
                    except pj.Error as exc:
                        log.warning(
                            "Не удалось снять удержание после консультации: %s",
                            _pj_error(exc),
                        )
            return
        self._append_history(rec)
        self.emit({"type": "call_ended", "data": copy.deepcopy(rec)})

    def _append_history(self, rec: dict[str, Any]) -> None:
        try:
            if self._history_path.exists() and self._history_path.stat().st_size > 4 * 1024 * 1024:
                backup = self._history_path.with_suffix(".jsonl.1")
                try:
                    if backup.exists():
                        backup.unlink()
                    self._history_path.replace(backup)
                except OSError:
                    pass
            with self._history_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(sanitize(rec), ensure_ascii=False) + "\n")
        except OSError:
            log.exception("Не удалось записать историю звонка")

    def _on_call_media_state(self, call: MyCall) -> None:
        if self._ep is None:
            return
        try:
            info = call.getInfo()
            adm = self._ep.audDevManager()
            for media_info in info.media:
                if int(media_info.type) != pj.PJMEDIA_TYPE_AUDIO:
                    continue
                if int(media_info.status) not in (
                    pj.PJSUA_CALL_MEDIA_ACTIVE,
                    pj.PJSUA_CALL_MEDIA_REMOTE_HOLD,
                ):
                    continue
                if call._media_connected and call._media_index == media_info.index:
                    continue
                media = call.getAudioMedia(media_info.index)
                media.startTransmit(adm.getPlaybackDevMedia())
                if not call._muted:
                    adm.getCaptureDevMedia().startTransmit(media)
                call._media_index = int(media_info.index)
                call._media_connected = True
        except pj.Error as exc:
            log.warning("Не удалось подключить аудио: %s", _pj_error(exc))
        self._refresh_snapshot(emit=True)

    # ------------------------------------------------------------ public API
    def reconfigure(self, settings: dict[str, Any]) -> dict[str, Any]:
        def task() -> dict[str, Any]:
            self._settings = copy.deepcopy(settings)
            self._hangup_all()
            self._destroy_account()
            self._refresh_audio_devices()
            self._apply_audio()
            if not self._settings.get("ui", {}).get("offline"):
                self._create_account()
            self._refresh_snapshot(emit=True)
            return self.snapshot()

        return self._call(task)

    def set_settings(self, settings: dict[str, Any]) -> dict[str, Any]:
        """Обновляет копию настроек движка без пересоздания аккаунта."""

        def task() -> dict[str, Any]:
            self._settings = copy.deepcopy(settings)
            self._refresh_snapshot(emit=True)
            return self.snapshot()

        return self._call(task)

    def connect(self) -> dict[str, Any]:
        def task() -> dict[str, Any]:
            self._destroy_account()
            self._create_account()
            self._refresh_snapshot(emit=True)
            return self.snapshot()

        return self._call(task)

    def disconnect(self) -> dict[str, Any]:
        def task() -> dict[str, Any]:
            self._hangup_all()
            self._destroy_account()
            self._refresh_snapshot(emit=True)
            return self.snapshot()

        return self._call(task)

    def devices(self) -> dict[str, Any]:
        def task() -> dict[str, Any]:
            self._refresh_audio_devices()
            self._refresh_snapshot(emit=True)
            return sanitize(copy.deepcopy(self._devices))

        return self._call(task)

    def set_devices(self, input_id: int, output_id: int) -> dict[str, Any]:
        def task() -> dict[str, Any]:
            self._settings["audio"]["inputDevice"] = int(input_id)
            self._settings["audio"]["outputDevice"] = int(output_id)
            self._apply_audio()
            self._refresh_snapshot(emit=True)
            return sanitize(copy.deepcopy(self._devices))

        return self._call(task)

    def _target_uri(self, number: str) -> str:
        value = (number or "").strip()
        if not value:
            raise SipError("Пустой номер")
        if re.match(r"^(sips?|tel):", value, re.IGNORECASE):
            return value
        sip = self._settings["sip"]
        domain = sip.get("domain") or sip.get("host")
        if not domain:
            raise SipError("Не задан SIP-сервер")
        return f"sip:{value}@{domain}"

    def _get_call(self, call_id: int) -> MyCall:
        call = self._calls.get(int(call_id))
        if call is None:
            raise SipError("Звонок не найден или уже завершён")
        return call

    def make_call(self, number: str) -> dict[str, Any]:
        def task() -> dict[str, Any]:
            if self._account is None:
                raise SipError("Нет подключения к Asterisk — проверьте настройки")
            uri = self._target_uri(number)
            call = MyCall(self._account, pj.PJSUA_INVALID_ID, self, "out", number=number)
            try:
                call.makeCall(uri, pj.CallOpParam(True))
            except pj.Error as exc:
                raise SipError(_pj_error(exc)) from exc
            self._calls[call.getId()] = call
            self._refresh_snapshot(emit=True)
            return {"callId": call.getId(), "recordId": call.record["id"]}

        return self._call(task)

    def answer(self, call_id: int) -> None:
        def task() -> None:
            call = self._get_call(call_id)
            prm = pj.CallOpParam(True)
            prm.statusCode = 200
            call.answer(prm)
            self._refresh_snapshot(emit=True)

        self._call(task)

    def decline(self, call_id: int) -> None:
        def task() -> None:
            call = self._get_call(call_id)
            call.record["declinedByUser"] = True
            prm = pj.CallOpParam(True)
            prm.statusCode = pj.PJSIP_SC_DECLINE
            call.hangup(prm)
            self._refresh_snapshot(emit=True)

        self._call(task)

    def hangup(self, call_id: int) -> None:
        def task() -> None:
            call = self._get_call(call_id)
            if not call.record["answeredAt"]:
                call.record["cancelledByUser"] = True
            call.hangup(pj.CallOpParam(True))
            self._refresh_snapshot(emit=True)

        self._call(task)

    def _set_hold(self, call: MyCall, hold: bool) -> None:
        if bool(hold) == call._held:
            return
        prm = pj.CallOpParam(True)
        if hold:
            call.setHold(prm)
        else:
            prm.opt.flag = pj.PJSUA_CALL_UNHOLD
            call.reinvite(prm)
        call._held = bool(hold)

    def set_hold(self, call_id: int, hold: bool) -> None:
        def task() -> None:
            call = self._get_call(call_id)
            self._set_hold(call, bool(hold))
            self._refresh_snapshot(emit=True)

        self._call(task)

    def _set_mute(self, call: MyCall, mute: bool) -> None:
        call._muted = bool(mute)
        if call._media_index is None or self._ep is None:
            return
        try:
            adm = self._ep.audDevManager()
            media = call.getAudioMedia(call._media_index)
            capture = adm.getCaptureDevMedia()
            if mute:
                capture.stopTransmit(media)
            else:
                capture.startTransmit(media)
        except pj.Error as exc:
            log.warning("Не удалось переключить микрофон: %s", _pj_error(exc))

    def set_mute(self, call_id: int, mute: bool) -> None:
        def task() -> None:
            call = self._get_call(call_id)
            self._set_mute(call, bool(mute))
            self._refresh_snapshot(emit=True)

        self._call(task)

    def send_dtmf(self, call_id: int, digits: str) -> None:
        def task() -> None:
            call = self._get_call(call_id)
            call.dialDtmf(str(digits or ""))

        self._call(task)

    def blind_transfer(self, call_id: int, number: str) -> None:
        def task() -> None:
            call = self._get_call(call_id)
            uri = self._target_uri(number)
            call.record["transferTo"] = number
            call.record["transferMode"] = "blind"
            try:
                call.xfer(uri, pj.CallOpParam(True))
            except pj.Error as exc:
                call.record["transferTo"] = None
                call.record["transferMode"] = None
                raise SipError(_pj_error(exc)) from exc
            self._refresh_snapshot(emit=True)

        self._call(task)

    def start_consult(self, call_id: int, number: str) -> dict[str, Any]:
        def task() -> dict[str, Any]:
            parent = self._get_call(call_id)
            if not parent.record.get("answeredAt"):
                raise SipError("Сначала ответьте на звонок")
            for item in self._calls.values():
                if (
                    item.record.get("purpose") == "consult"
                    and item.record.get("parentId") == int(call_id)
                    and not item.record.get("endedAt")
                ):
                    raise SipError("Консультация уже идёт")
            uri = self._target_uri(number)
            self._set_hold(parent, True)
            call = MyCall(
                self._account,  # type: ignore[arg-type]
                pj.PJSUA_INVALID_ID,
                self,
                "out",
                number=number,
                purpose="consult",
                parent_id=int(call_id),
            )
            try:
                call.makeCall(uri, pj.CallOpParam(True))
            except pj.Error as exc:
                self._set_hold(parent, False)
                raise SipError(_pj_error(exc)) from exc
            self._calls[call.getId()] = call
            self._refresh_snapshot(emit=True)
            return {"callId": call.getId(), "recordId": call.record["id"]}

        return self._call(task)

    def complete_transfer(self, call_id: int, target_call_id: int) -> None:
        def task() -> None:
            call = self._get_call(call_id)
            target = self._get_call(target_call_id)
            parent_id = target.record.get("parentId")
            if target.record.get("purpose") != "consult" or parent_id is None or int(
                parent_id
            ) != int(call_id):
                raise SipError("Некорректная консультационная линия")
            if not call.record.get("answeredAt"):
                raise SipError("Исходный звонок уже завершён")
            if not target.record.get("answeredAt"):
                raise SipError("Абонент консультации ещё не ответил")
            call.record["transferTo"] = target.record["number"]
            call.record["transferMode"] = "attended"
            try:
                call.xferReplaces(target, pj.CallOpParam(True))
            except pj.Error as exc:
                call.record["transferTo"] = None
                call.record["transferMode"] = None
                raise SipError(_pj_error(exc)) from exc
            self._refresh_snapshot(emit=True)

        self._call(task)

    def cancel_consult(self, consult_call_id: int) -> None:
        def task() -> None:
            consult = self._get_call(consult_call_id)
            if consult.record.get("purpose") != "consult":
                raise SipError("Это не консультационная линия")
            parent_id = consult.record.get("parentId")
            consult.record["cancelledByUser"] = True
            try:
                consult.hangup(pj.CallOpParam(True))
            except pj.Error:
                pass
            if parent_id is not None:
                parent = self._calls.get(int(parent_id))
                if parent is not None and parent.record.get("answeredAt"):
                    try:
                        self._set_hold(parent, False)
                    except pj.Error as exc:
                        log.warning("Не удалось снять удержание: %s", _pj_error(exc))
            self._refresh_snapshot(emit=True)

        self._call(task)

    def swap_calls(self, call_id: int, other_call_id: int) -> None:
        def task() -> None:
            first = self._get_call(call_id)
            second = self._get_call(other_call_id)
            if first._held:
                self._set_hold(first, False)
                self._set_hold(second, True)
            else:
                self._set_hold(first, True)
                self._set_hold(second, False)
            self._refresh_snapshot(emit=True)

        self._call(task)
