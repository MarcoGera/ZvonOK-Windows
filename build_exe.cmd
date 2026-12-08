@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo Сначала подготовьте окружение: run.cmd
  pause
  exit /b 1
)
".\.venv\Scripts\python.exe" "%~dp0build\build_exe.py"
pause
