r"""Установщик ZvonOK для Windows.

Режим установки (по умолчанию): распаковывает встроенную сборку в
%LOCALAPPDATA%\Programs\ZvonOK, создаёт ярлыки и запись «Удалить программу».

Режим удаления: `Uninstall.exe --uninstall`.
"""

from __future__ import annotations

import ctypes
import os
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

if getattr(sys, "frozen", False):
    PAYLOAD = Path(getattr(sys, "_MEIPASS", "")) / "payload"
else:
    PAYLOAD = Path(__file__).resolve().parent / "installer_payload"

APP_NAME = "ZvonOK"
PUBLISHER = "ZvonOK"
VERSION = "1.0.0"
UNINSTALL_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\ZvonOK"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"

MB_OK = 0x40
MB_YESNO = 0x4
IDYES = 6
SILENT = "--silent" in sys.argv[1:]


def _install_dir() -> Path:
    local = os.environ.get("LOCALAPPDATA")
    base = Path(local) if local else Path.home() / "AppData" / "Local"
    return base / "Programs" / APP_NAME


def _message(text: str, flags: int = MB_OK) -> int:
    if SILENT:
        # Для тихой установки/удаления все подтверждения считаем данными.
        return IDYES
    try:
        return int(ctypes.windll.user32.MessageBoxW(0, text, f"Установщик {APP_NAME}", flags))
    except Exception:  # noqa: BLE001 - консоль всё равно есть при запуске из исходников
        print(text)
        return IDYES if flags == MB_YESNO else 1


def _quote(value: str) -> str:
    """Экранирование одиночных кавычек для PowerShell."""
    return "'" + value.replace("'", "''") + "'"


def _run_powershell(script: str) -> None:
    try:
        subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="ignore",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            check=False,
        )
    except OSError:
        pass


def _shortcuts(install_dir: Path, remove: bool = False) -> None:
    desktop_lnk = "ZvonOK.lnk"
    programs_lnk = "ZvonOK.lnk"
    uninstall_lnk = "Удалить ZvonOK.lnk"
    app_exe = _quote(str(install_dir / "ZvonOK.exe"))
    uninstall_exe = _quote(str(install_dir / "Uninstall.exe"))
    work_dir = _quote(str(install_dir))
    icon = _quote(str(install_dir / "ZvonOK.exe") + ",0")

    if remove:
        _run_powershell(
            f"""
$ws = New-Object -ComObject WScript.Shell
$desktop = [Environment]::GetFolderPath('Desktop')
$programs = [Environment]::GetFolderPath('Programs')
$folder = Join-Path $programs {_quote(APP_NAME)}
Remove-Item -LiteralPath (Join-Path $desktop {_quote(desktop_lnk)}) -Force -ErrorAction SilentlyContinue
Remove-Item -LiteralPath (Join-Path $folder {_quote(programs_lnk)}) -Force -ErrorAction SilentlyContinue
Remove-Item -LiteralPath (Join-Path $folder {_quote(uninstall_lnk)}) -Force -ErrorAction SilentlyContinue
if (Test-Path -LiteralPath $folder) {{
    if ((Get-ChildItem -LiteralPath $folder -Force | Measure-Object).Count -eq 0) {{
        Remove-Item -LiteralPath $folder -Force -ErrorAction SilentlyContinue
    }}
}}
"""
        )
        return

    _run_powershell(
        f"""
$ws = New-Object -ComObject WScript.Shell
$desktop = [Environment]::GetFolderPath('Desktop')
$programs = [Environment]::GetFolderPath('Programs')
$folder = Join-Path $programs {_quote(APP_NAME)}
New-Item -ItemType Directory -Path $folder -Force | Out-Null
$sc = $ws.CreateShortcut((Join-Path $desktop {_quote(desktop_lnk)}))
$sc.TargetPath = {app_exe}
$sc.WorkingDirectory = {work_dir}
$sc.IconLocation = {icon}
$sc.Description = 'ZvonOK — SIP-телефония'
$sc.Save()
$sc = $ws.CreateShortcut((Join-Path $folder {_quote(programs_lnk)}))
$sc.TargetPath = {app_exe}
$sc.WorkingDirectory = {work_dir}
$sc.IconLocation = {icon}
$sc.Description = 'ZvonOK — SIP-телефония'
$sc.Save()
$sc = $ws.CreateShortcut((Join-Path $folder {_quote(uninstall_lnk)}))
$sc.TargetPath = {uninstall_exe}
$sc.Arguments = '--uninstall'
$sc.WorkingDirectory = {work_dir}
$sc.IconLocation = {icon}
$sc.Description = 'Удалить ZvonOK'
$sc.Save()
"""
    )


def _register_uninstall(install_dir: Path) -> None:
    try:
        import winreg

        key = winreg.CreateKey(winreg.HKEY_CURRENT_USER, UNINSTALL_KEY)
        try:
            winreg.SetValueEx(key, "DisplayName", 0, winreg.REG_SZ, APP_NAME)
            winreg.SetValueEx(key, "DisplayVersion", 0, winreg.REG_SZ, VERSION)
            winreg.SetValueEx(key, "Publisher", 0, winreg.REG_SZ, PUBLISHER)
            winreg.SetValueEx(key, "DisplayIcon", 0, winreg.REG_SZ, str(install_dir / "ZvonOK.exe"))
            winreg.SetValueEx(key, "InstallLocation", 0, winreg.REG_SZ, str(install_dir))
            winreg.SetValueEx(
                key,
                "UninstallString",
                0,
                winreg.REG_SZ,
                f'"{install_dir / "Uninstall.exe"}" --uninstall',
            )
            winreg.SetValueEx(key, "NoModify", 0, winreg.REG_DWORD, 1)
            winreg.SetValueEx(key, "NoRepair", 0, winreg.REG_DWORD, 1)
        finally:
            winreg.CloseKey(key)
    except Exception:  # noqa: BLE001 - отсутствие записи не мешает работе
        pass


def _unregister_uninstall() -> None:
    try:
        import winreg

        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, UNINSTALL_KEY)
    except OSError:
        pass


def _cleanup_user_data() -> None:
    """Убираем автозапуск и кэш рантайма, созданный быстрым launcher."""
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE
        ) as key:
            for name in (APP_NAME, "SIPDesk"):
                try:
                    winreg.DeleteValue(key, name)
                except FileNotFoundError:
                    pass
    except OSError:
        pass

    local = os.environ.get("LOCALAPPDATA")
    if not local:
        return
    cache_root = Path(local) / APP_NAME
    shutil.rmtree(cache_root / "runtime", ignore_errors=True)
    try:
        if not any(cache_root.iterdir()):
            cache_root.rmdir()
    except OSError:
        pass


def _app_running() -> bool:
    for name in ("ZvonOK.exe", "ZvonOK-app.exe"):
        try:
            result = subprocess.run(
                ["tasklist", "/FI", f"IMAGENAME eq {name}", "/NH"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="ignore",
                check=False,
            )
            if name.lower() in (result.stdout or "").lower():
                return True
        except OSError:
            pass
    return False


def _copy_payload(install_dir: Path) -> None:
    if not PAYLOAD.exists():
        raise RuntimeError(f"Не найдена встроенная сборка: {PAYLOAD}")

    keep_existing = {"data/settings.json", "data/calls.jsonl"}
    for source in PAYLOAD.rglob("*"):
        relative = source.relative_to(PAYLOAD)
        target = install_dir / relative
        if source.is_dir():
            target.mkdir(parents=True, exist_ok=True)
            continue
        if relative.as_posix() in keep_existing and target.exists():
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)


def _schedule_remove(folder: Path) -> None:
    """Удаляем папку уже после выхода uninstaller, чтобы не blockers самих файлов."""
    script = Path(tempfile.gettempdir()) / f"zvonok-uninstall-{uuid.uuid4().hex}.bat"
    safe_folder = str(folder).replace('"', "")
    script.write_text(
        "@echo off\n"
        "ping -n 2 127.0.0.1 >nul\n"
        f'rmdir /s /q "{safe_folder}" >nul 2>&1\n'
        'del "%~f0" >nul 2>&1\n',
        encoding="utf-8",
    )
    try:
        subprocess.Popen(
            ["cmd", "/c", str(script)],
            cwd=str(script.parent),  # CMD не запускается с UNC-каталогом в качестве текущего
            creationflags=getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError:
        pass


def install() -> int:
    if _app_running():
        _message("Закройте ZvonOK перед установкой, затем запустите установщик снова.")
        return 1

    install_dir = _install_dir()
    try:
        install_dir.mkdir(parents=True, exist_ok=True)
        _copy_payload(install_dir)
    except (OSError, RuntimeError) as exc:
        _message(f"Не удалось установить ZvonOK:\n{exc}")
        return 1

    _shortcuts(install_dir)
    _register_uninstall(install_dir)

    answer = _message(
        f"ZvonOK установлен:\n{install_dir}\n\nЗапустить сейчас?",
        MB_YESNO,
    )
    if not SILENT and answer == IDYES:
        try:
            subprocess.Popen(
                [str(install_dir / "ZvonOK.exe")],
                cwd=str(install_dir),
                creationflags=getattr(subprocess, "DETACHED_PROCESS", 0),
            )
        except OSError:
            pass
    return 0


def uninstall() -> int:
    if _message("Удалить ZvonOK с этого компьютера?", MB_YESNO) != IDYES:
        return 0
    if _app_running():
        _message("Закройте ZvonOK перед удалением, затем повторите попытку.")
        return 1

    install_dir = _install_dir()
    _unregister_uninstall()
    _cleanup_user_data()
    _shortcuts(install_dir, remove=True)
    if install_dir.exists():
        _schedule_remove(install_dir)
    _message("ZvonOK удалён.")
    return 0


def main() -> int:
    if "--uninstall" in sys.argv[1:]:
        return uninstall()
    return install()


if __name__ == "__main__":
    raise SystemExit(main())
