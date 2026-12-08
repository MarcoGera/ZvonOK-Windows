"""Защита от запуска второго экземпляра ZvonOK.

Использует именованный мьютекс Windows: он автоматически освобождается,
если процесс завершился, поэтому «зависших» блокировок не бывает. Второй
запуск не просто выходит, а через именованное событие просит первый
показать окно (в том числе если он свёрнут в трей).
"""

from __future__ import annotations

import ctypes
import os
import threading
from ctypes import wintypes
from typing import Any, Callable

MUTEX_NAME = "Local\\ZvonOK_SingleInstance"
SHOW_EVENT_NAME = "Local\\ZvonOK_ShowWindow"

ERROR_ALREADY_EXISTS = 183
EVENT_MODIFY_STATE = 0x0002
WAIT_OBJECT_0 = 0
INFINITE = 0xFFFFFFFF

_configured = False


def _kernel32() -> Any | None:
    global _configured
    if os.name != "nt":
        return None
    kernel32 = ctypes.windll.kernel32
    if not _configured:
        kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        kernel32.CreateEventW.argtypes = [
            wintypes.LPVOID,
            wintypes.BOOL,
            wintypes.BOOL,
            wintypes.LPCWSTR,
        ]
        kernel32.CreateEventW.restype = wintypes.HANDLE
        kernel32.OpenEventW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
        kernel32.OpenEventW.restype = wintypes.HANDLE
        kernel32.SetEvent.argtypes = [wintypes.HANDLE]
        kernel32.SetEvent.restype = wintypes.BOOL
        kernel32.ResetEvent.argtypes = [wintypes.HANDLE]
        kernel32.ResetEvent.restype = wintypes.BOOL
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.GetLastError.restype = wintypes.DWORD
        _configured = True
    return kernel32


def another_instance_running() -> bool:
    """True, если мьютекс уже занят другим процессом ZvonOK."""
    kernel32 = _kernel32()
    if kernel32 is None:
        return False
    handle = kernel32.CreateMutexW(None, False, MUTEX_NAME)
    if not handle:
        return False
    try:
        return kernel32.GetLastError() == ERROR_ALREADY_EXISTS
    finally:
        kernel32.CloseHandle(handle)


def signal_existing() -> bool:
    """Попросить уже запущенный экземпляр показать своё окно."""
    kernel32 = _kernel32()
    if kernel32 is None:
        return False
    event = kernel32.OpenEventW(EVENT_MODIFY_STATE, False, SHOW_EVENT_NAME)
    if not event:
        return False
    try:
        return bool(kernel32.SetEvent(event))
    finally:
        kernel32.CloseHandle(event)


class SingleInstance:
    """Владелец мьютекса; слушает запросы «показать окно» от новых запусков."""

    def __init__(self) -> None:
        self._kernel32: Any | None = None
        self._mutex: Any | None = None
        self._event: Any | None = None
        self._thread: threading.Thread | None = None
        self._callback: Callable[[], Any] | None = None
        self._pending_show = False
        self.acquired = False

    def acquire(self) -> bool:
        kernel32 = _kernel32()
        if kernel32 is None:
            self.acquired = True
            return True
        self._kernel32 = kernel32
        mutex = kernel32.CreateMutexW(None, False, MUTEX_NAME)
        if not mutex:
            # Если Win32 отказал в мьютексе, лучше работать, чем блокировать запуск.
            self.acquired = True
            return True
        if kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
            kernel32.CloseHandle(mutex)
            signal_existing()
            return False

        self._mutex = mutex
        self._event = kernel32.CreateEventW(None, False, False, SHOW_EVENT_NAME)
        if self._event:
            self._thread = threading.Thread(
                target=self._watch_show_events,
                name="zvonok-single-instance",
                daemon=True,
            )
            self._thread.start()
        self.acquired = True
        return True

    def set_show_callback(self, callback: Callable[[], Any]) -> None:
        self._callback = callback
        if self._pending_show:
            self._pending_show = False
            self._invoke(callback)

    @staticmethod
    def _invoke(callback: Callable[[], Any] | None) -> None:
        if callback is None:
            return
        try:
            callback()
        except Exception:  # noqa: BLE001 - показ окна не должен ронять приложение
            pass

    def _watch_show_events(self) -> None:
        kernel32 = self._kernel32
        event = self._event
        if kernel32 is None or not event:
            return
        while True:
            result = kernel32.WaitForSingleObject(event, INFINITE)
            if result != WAIT_OBJECT_0:
                return
            kernel32.ResetEvent(event)
            callback = self._callback
            if callback is None:
                self._pending_show = True
            else:
                self._pending_show = False
                self._invoke(callback)

    def close(self) -> None:
        kernel32 = self._kernel32
        if kernel32 is not None:
            if self._event:
                kernel32.CloseHandle(self._event)
            if self._mutex:
                kernel32.CloseHandle(self._mutex)
        self._event = None
        self._mutex = None
        self.acquired = False
