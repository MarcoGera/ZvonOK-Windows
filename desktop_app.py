"""Настольное приложение ZvonOK для Windows.

В одном процессе запускается встроенный HTTP/WebSocket-сервер, нативное окно
pywebview и иконка в трее. Браузер пользователю не нужен.
"""

from __future__ import annotations

import argparse
import array
import ctypes
import logging
import math
import os
import socket
import sys
import tempfile
import threading
import time
import wave
from ctypes import wintypes
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw
import pystray
import uvicorn
import webview

from backend import __version__
from backend.server import DATA_DIR, app, set_desktop_incoming_hook
from backend.settings_store import SettingsStore
from single_instance import SingleInstance

if getattr(sys, "frozen", False):
    # В onefile-сборке данные лежат во временной папке PyInstaller.
    BASE_DIR = Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
else:
    BASE_DIR = Path(__file__).resolve().parent.parent
ICON_PATH = BASE_DIR / "assets" / "icon.ico"
log = logging.getLogger("zvonok.desktop")

# Прозрачность и topmost меняем через Win32 API, а не через window.native:
# Обёртка pywebview/pythonnet требует UI-потока и легко блокируется, если
# вызывать её из потока JS-bridge или из потока входящего звонка.
_user32: Any | None = None
if os.name == "nt":
    _user32 = ctypes.windll.user32
    _user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
    _user32.FindWindowW.restype = wintypes.HWND
    _enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    _user32.EnumWindows.argtypes = [_enum_proc, wintypes.LPARAM]
    _user32.EnumWindows.restype = wintypes.BOOL
    _user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    _user32.GetWindowTextW.restype = ctypes.c_int
    _user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    _user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    _user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    _user32.GetWindowLongW.restype = ctypes.c_long
    _user32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_long]
    _user32.SetWindowLongW.restype = ctypes.c_long
    _user32.SetLayeredWindowAttributes.argtypes = [
        wintypes.HWND,
        wintypes.COLORREF,
        ctypes.c_ubyte,
        wintypes.DWORD,
    ]
    _user32.SetLayeredWindowAttributes.restype = wintypes.BOOL
    _user32.SetWindowPos.argtypes = [
        wintypes.HWND,
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    _user32.SetWindowPos.restype = wintypes.BOOL
    _user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    _user32.ShowWindow.restype = wintypes.BOOL
    _user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    _user32.SetForegroundWindow.restype = wintypes.BOOL
    _user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    _user32.GetWindowRect.restype = wintypes.BOOL
    _user32.IsWindowVisible.argtypes = [wintypes.HWND]
    _user32.IsWindowVisible.restype = wintypes.BOOL
    _user32.IsIconic.argtypes = [wintypes.HWND]
    _user32.IsIconic.restype = wintypes.BOOL

_GWL_EXSTYLE = -20
_WS_EX_LAYERED = 0x80000
_LWA_ALPHA = 0x2
_HWND_TOPMOST = wintypes.HWND(-1)
_HWND_NOTOPMOST = wintypes.HWND(-2)
_SWP_NOSIZE = 0x1
_SWP_NOMOVE = 0x2
_SWP_NOZORDER = 0x4
_SWP_NOACTIVATE = 0x10
_SW_SHOW = 5

# Два коротких цикла влево-вправо — заметно, но не мешает набирать номер.
_SHAKE_OFFSETS = (0, -10, 10, -9, 8, -7, 6, -5, 4, -3, 2, -1, 0) * 5
_SHAKE_DELAY = 0.04


def _setup_logging() -> None:
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
            DATA_DIR / "desktop.log", maxBytes=1_000_000, backupCount=2, encoding="utf-8"
        )
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
        )
        logging.basicConfig(level=logging.INFO, handlers=[handler])
    except OSError:
        logging.basicConfig(level=logging.INFO)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _tray_image() -> Image.Image:
    if ICON_PATH.exists():
        try:
            return Image.open(ICON_PATH).convert("RGBA")
        except OSError:
            pass
    image = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((2, 2, 62, 62), radius=15, fill=(15, 23, 42, 255))
    draw.line(
        [(18, 20), (25, 18), (30, 30), (24, 35), (34, 45), (40, 40), (48, 45)],
        fill=(56, 189, 248, 255),
        width=6,
        joint="curve",
    )
    return image


class DesktopController:
    """Управляет окном, треем и звуком вызова."""

    def __init__(self, start_hidden: bool = False, server: uvicorn.Server | None = None):
        self.start_hidden = start_hidden
        self.server = server
        self.window: Any | None = None
        self.icon: Any | None = None
        self.exiting = False
        self._show_requested = False
        self._ready_event = threading.Event()
        self.incoming_active = False
        self.show_on_incoming = True
        self.view_color = "#38bdf8"
        self.view_opacity = 1.0
        self._ring_path: Path | None = None
        self._ring_volume: float | None = None
        self._lock = threading.Lock()
        self._shake_lock = threading.Lock()
        self._shake_stop: threading.Event | None = None

    # ---------------------------------------------------------------- окно
    def bind(self, window: Any) -> None:
        self.window = window
        window.events.closing += self._on_closing
        window.events.loaded += self._on_loaded
        self.apply_saved_view()

    def _on_closing(self) -> bool:
        if self.exiting:
            return True
        self.hide()
        return False  # не закрываем процесс — только сворачиваем в трей

    def _on_loaded(self) -> None:
        self.apply_saved_view()
        if self.start_hidden:
            # Повторный запуск мог попросить показать окно, пока страница ещё
            # грузилась — не прячем его после загрузки.
            if not self._show_requested:
                self.hide()
            self.start_hidden = False
        self._ready_event.set()

    def show(self) -> bool:
        if self.exiting or self.window is None:
            return False
        self._show_requested = True
        # Второй запуск может прийти раньше, чем pywebview создаст окно.
        # Покажем его после события loaded, иначе show() не подействует.
        if not self._ready_event.wait(20):
            log.debug("Окно не готово к показу")
            return False
        try:
            self.window.restore()
        except Exception:  # noqa: BLE001 - окно может быть уже восстановлено
            pass
        try:
            self.window.show()
        except Exception:
            log.debug("Не удалось показать окно", exc_info=True)
            return False
        # pywebview иногда не поднимает скрытое окно из фонового потока —
        # страхуем нативным вызовом, чтобы повторный запуск точно показал его.
        hwnd = self._find_hwnd()
        if hwnd is not None and _user32 is not None:
            try:
                _user32.ShowWindow(hwnd, _SW_SHOW)
                _user32.SetForegroundWindow(hwnd)
            except Exception:
                log.debug("Не удалось поднять окно через Win32", exc_info=True)
        self._apply_native_state()
        return True

    def hide(self) -> bool:
        if self.window is None:
            return False
        try:
            self.window.hide()
        except Exception:
            log.debug("Не удалось скрыть окно", exc_info=True)
            return False
        return True

    @staticmethod
    def _find_hwnd() -> Any | None:
        if _user32 is None:
            return None
        try:
            # Ищем окно именно этого процесса: в трее могут остаться другие
            # экземпляры, и FindWindowW вернул бы первое попавшееся окно.
            found: list[Any] = []
            current_pid = os.getpid()

            def _enum(hwnd: Any, _lparam: Any) -> bool:
                owner = wintypes.DWORD()
                _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
                if owner.value != current_pid:
                    return True
                title = ctypes.create_unicode_buffer(256)
                _user32.GetWindowTextW(hwnd, title, 256)
                if title.value == "ZvonOK":
                    found.append(hwnd)
                    return False
                return True

            callback = _enum_proc(_enum)
            _user32.EnumWindows(callback, 0)
            return found[0] if found else None
        except Exception:
            log.debug("Не удалось найти окно", exc_info=True)
            return None

    def _apply_native_state(self) -> None:
        if _user32 is None:
            return
        hwnd = self._find_hwnd()
        if hwnd is None:
            return
        try:
            style = int(_user32.GetWindowLongW(hwnd, _GWL_EXSTYLE))
            if self.view_opacity < 0.999:
                style |= _WS_EX_LAYERED
            else:
                style &= ~_WS_EX_LAYERED
            _user32.SetWindowLongW(hwnd, _GWL_EXSTYLE, style)
            _user32.SetLayeredWindowAttributes(
                hwnd, 0, int(round(self.view_opacity * 255)), _LWA_ALPHA
            )
            topmost = (
                _HWND_TOPMOST
                if self.incoming_active and self.show_on_incoming
                else _HWND_NOTOPMOST
            )
            _user32.SetWindowPos(
                hwnd,
                topmost,
                0,
                0,
                0,
                0,
                _SWP_NOSIZE | _SWP_NOMOVE | _SWP_NOACTIVATE,
            )
        except Exception:
            log.debug("Не удалось применить вид окна", exc_info=True)

    # ---------------------------------------------------------------- вид
    def apply_saved_view(self) -> None:
        try:
            ui = SettingsStore(DATA_DIR / "settings.json").data["ui"]
            self.view_color = str(ui.get("accentColor") or self.view_color)
            self.view_opacity = float(ui.get("opacity") or 1.0)
        except (OSError, ValueError, KeyError, TypeError):
            pass
        self._apply_native_state()

    def set_view(self, color: str, opacity: float) -> bool:
        if isinstance(color, str) and color.startswith("#"):
            self.view_color = color
        try:
            self.view_opacity = min(1.0, max(0.4, float(opacity)))
        except (TypeError, ValueError):
            self.view_opacity = 1.0
        self._apply_native_state()
        return True

    # ------------------------------------------------------------ звонок
    def _ring_wav(self, volume: float) -> Path | None:
        volume = min(1.0, max(0.0, volume))
        if volume <= 0:
            return None
        key = round(volume, 2)
        if self._ring_path and self._ring_volume == key and self._ring_path.exists():
            return self._ring_path
        try:
            cache_dir = DATA_DIR if os.access(DATA_DIR, os.W_OK) else Path(tempfile.gettempdir())
            cache_dir.mkdir(parents=True, exist_ok=True)
            path = cache_dir / f"zvonok-ring-{key:.2f}.wav"
            rate = 22050
            # Классический «два тона»: 2 секунды звонка, 4 секунды паузы.
            samples = array.array("h")
            for index in range(rate * 6):
                t = index / rate
                phase = t % 6
                if phase < 2:
                    envelope = 1.0 if phase < 1.94 else max(0.0, (2 - phase) / 0.06)
                    tone = 0.5 * (
                        math.sin(2 * math.pi * 440 * t) + math.sin(2 * math.pi * 480 * t)
                    )
                    value = int(24000 * key * envelope * tone)
                else:
                    value = 0
                samples.append(max(-32767, min(32767, value)))
            with wave.open(str(path), "wb") as wav:
                wav.setnchannels(1)
                wav.setsampwidth(2)
                wav.setframerate(rate)
                wav.writeframes(samples.tobytes())
            self._ring_path = path
            self._ring_volume = key
            return path
        except (OSError, wave.Error):
            log.debug("Не удалось создать звук звонка", exc_info=True)
            return None

    def _start_ring(self, volume: float) -> None:
        if os.name != "nt":
            return
        try:
            import winsound

            path = self._ring_wav(volume)
            if path is None:
                return
            winsound.PlaySound(
                str(path),
                winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_LOOP,
            )
        except Exception:
            log.debug("Не удалось включить звук звонка", exc_info=True)

    @staticmethod
    def _stop_ring() -> None:
        if os.name != "nt":
            return
        try:
            import winsound

            winsound.PlaySound(None, winsound.SND_FILENAME | winsound.SND_ASYNC)
        except Exception:
            log.debug("Не удалось остановить звук звонка", exc_info=True)

    def _start_shake(self) -> None:
        """Коротко сотрясти окно входящим звонком (только Windows)."""
        if os.name != "nt" or _user32 is None:
            return
        stop = threading.Event()
        with self._shake_lock:
            previous = self._shake_stop
            if previous is not None:
                previous.set()
            self._shake_stop = stop
        worker = threading.Thread(
            target=self._shake_window, args=(stop,), name="zvonok-shake", daemon=True
        )
        worker.start()

    def _stop_shake(self) -> None:
        with self._shake_lock:
            stop = self._shake_stop
        if stop is not None:
            stop.set()

    def _shake_window(self, stop: threading.Event) -> None:
        hwnd = self._find_hwnd()
        if hwnd is None or _user32 is None:
            return
        try:
            if not _user32.IsWindowVisible(hwnd) or _user32.IsIconic(hwnd):
                return
            rect = wintypes.RECT()
            if not _user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                return
        except Exception:
            log.debug("Не удалось подготовить сотрясение окна", exc_info=True)
            return

        base_x, base_y = int(rect.left), int(rect.top)
        flags = _SWP_NOSIZE | _SWP_NOACTIVATE | _SWP_NOZORDER
        try:
            for dx in _SHAKE_OFFSETS:
                if stop.is_set() or self.exiting:
                    break
                _user32.SetWindowPos(hwnd, None, base_x + dx, base_y, 0, 0, flags)
                time.sleep(_SHAKE_DELAY)
        except Exception:
            log.debug("Не удалось сотрясти окно", exc_info=True)
        finally:
            try:
                _user32.SetWindowPos(hwnd, None, base_x, base_y, 0, 0, flags)
            except Exception:
                log.debug("Не удалось вернуть окно на место", exc_info=True)
            with self._shake_lock:
                if self._shake_stop is stop:
                    self._shake_stop = None

    def set_incoming(self, active: bool, info: dict[str, Any] | None) -> bool:
        info = info or {}
        active = bool(active)
        self.show_on_incoming = info.get("showOnIncoming", True) is not False
        with self._lock:
            if active == self.incoming_active:
                return True
            self.incoming_active = active
            if active:
                name = str(info.get("name") or info.get("number") or "Входящий звонок")
                if self.icon is not None:
                    try:
                        self.icon.title = f"ZvonOK: {name}"
                    except Exception:
                        pass
                if self.show_on_incoming:
                    self.show()
                    self._start_shake()
                self._apply_native_state()
                if info.get("ringEnabled", True) is not False:
                    self._start_ring(float(info.get("ringVolume", 0.6) or 0))
            else:
                self._stop_shake()
                self._stop_ring()
                self._apply_native_state()
                if self.icon is not None:
                    try:
                        self.icon.title = "ZvonOK"
                    except Exception:
                        pass
        return True

    # ---------------------------------------------------------------- выход
    def quit(self) -> bool:
        if self.exiting:
            return True
        self.exiting = True
        self._stop_shake()
        self._stop_ring()
        if self.server is not None:
            self.server.should_exit = True
        if self.icon is not None:
            try:
                self.icon.stop()
            except Exception:
                pass
        if self.window is not None:
            try:
                self.window.destroy()
            except Exception:
                log.debug("Не удалось закрыть окно штатно", exc_info=True)
        # На случай, если GUI-цикл не завершился после destroy().
        watchdog = threading.Timer(2.0, lambda: os._exit(0))
        watchdog.daemon = True
        watchdog.start()
        return True


class DesktopApi:
    """Методы, доступные из интерфейса через window.pywebview.api."""

    def __init__(self, controller: DesktopController):
        # Важно: публичные атрибуты pywebview рекурсивно introspect'ит, поэтому
        # ссылку на контроллер держим в приватном поле.
        self._controller = controller

    def isDesktop(self) -> bool:
        return True

    def version(self) -> str:
        return __version__

    def getView(self) -> dict[str, Any]:
        return {
            "accentColor": self._controller.view_color,
            "opacity": self._controller.view_opacity,
        }

    def setView(self, color: str, opacity: float) -> bool:
        return self._controller.set_view(color, opacity)

    def incoming(self, active: bool, info: dict[str, Any] | None = None) -> bool:
        return self._controller.set_incoming(active, info)

    def show(self) -> bool:
        return self._controller.show()

    def hide(self) -> bool:
        return self._controller.hide()

    def quit(self) -> bool:
        return self._controller.quit()


def _run_tray(controller: DesktopController) -> None:
    menu = pystray.Menu(
        pystray.MenuItem("Показать окно", controller.show, default=True),
        pystray.MenuItem("Свернуть в трей", controller.hide),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Выход", controller.quit),
    )
    icon = pystray.Icon("ZvonOK", icon=_tray_image(), title="ZvonOK", menu=menu)
    controller.icon = icon
    try:
        icon.run()
    except Exception:
        log.exception("Ошибка иконки в трее")


def main() -> None:
    parser = argparse.ArgumentParser(description="ZvonOK — настольный SIP-клиент")
    parser.add_argument("--tray", action="store_true", help="запустить сразу в трее")
    parser.add_argument("--port", type=int, default=0, help="порт встроенного сервера")
    args = parser.parse_args()

    _setup_logging()
    singleton = SingleInstance()
    if not singleton.acquire():
        log.info("ZvonOK уже запущен — показываем окно существующего экземпляра")
        return

    try:
        port = args.port or _free_port()
        uvicorn_server = uvicorn.Server(
            uvicorn.Config(
                app,
                host="127.0.0.1",
                port=port,
                log_level="warning",
                access_log=False,
            )
        )
        server_thread = threading.Thread(
            target=uvicorn_server.run, name="zvonok-server", daemon=True
        )
        server_thread.start()

        deadline = time.monotonic() + 45
        while not uvicorn_server.started and time.monotonic() < deadline:
            if not server_thread.is_alive():
                log.error("Встроенный сервер завершился до запуска окна")
                break
            time.sleep(0.1)

        controller = DesktopController(start_hidden=args.tray, server=uvicorn_server)

        def _show_existing() -> bool:
            log.info("Повторный запуск: поднимаем окно ZvonOK")
            try:
                return controller.show()
            except Exception:
                log.exception("Не удалось показать окно после повторного запуска")
                return False

        # Звонок должен поднимать окно и звонить даже если UI ещё не загрузился.
        set_desktop_incoming_hook(controller.set_incoming)
        api = DesktopApi(controller)
        window = webview.create_window(
            "ZvonOK",
            f"http://127.0.0.1:{port}/",
            js_api=api,
            width=400,
            height=620,
            min_size=(360, 520),
            background_color="#080e1a",
            hidden=args.tray,
            on_top=False,
            text_select=True,
            confirm_close=False,
        )
        controller.bind(window)
        # Регистрируем обработчик после создания окна, иначе запрос от второго
        # запуска может прийти слишком рано и окно некуда будет показать.
        singleton.set_show_callback(_show_existing)

        tray_thread = threading.Thread(
            target=_run_tray, args=(controller,), name="zvonok-tray", daemon=True
        )
        tray_thread.start()

        log.info("ZvonOK %s: окно и сервер на порту %s", __version__, port)
        webview.start(
            icon=str(ICON_PATH) if ICON_PATH.exists() else None,
            debug=False,
        )
        controller.exiting = True
        controller._stop_ring()
        set_desktop_incoming_hook(None)
        if uvicorn_server.started:
            uvicorn_server.should_exit = True
        if controller.icon is not None:
            try:
                controller.icon.stop()
            except Exception:
                pass
        log.info("ZvonOK завершён")
    finally:
        singleton.close()


if __name__ == "__main__":
    main()
