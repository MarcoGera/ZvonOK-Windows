param(
    [switch]$NoBrowser,
    [int]$Port = 8777,
    [string]$BindHost = "127.0.0.1"
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $root

function Find-Python312 {
    try {
        & py -3.12 -c "import sys" *> $null
        if ($LASTEXITCODE -eq 0) { return @("py", "-3.12") }
    } catch { }

    $candidates = @(
        (Join-Path $env:LOCALAPPDATA "Programs\Python\Python312\python.exe"),
        "C:\Python312\python.exe"
    )
    foreach ($candidate in $candidates) {
        if (Test-Path $candidate) { return @($candidate) }
    }
    return $null
}

$pythonCmd = Find-Python312
if (-not $pythonCmd) {
    Write-Host ""
    Write-Host "Не найден Python 3.12." -ForegroundColor Yellow
    Write-Host "PJSUA2 для Windows собран только для Python 3.9-3.12, поэтому нужен именно 3.12."
    Write-Host "Установите его командой:"
    Write-Host "    winget install --id Python.Python.3.12 --exact --scope user" -ForegroundColor Cyan
    Write-Host "и запустите этот скрипт снова."
    exit 1
}

$venv = Join-Path $root ".venv"
if (-not (Test-Path (Join-Path $venv "Scripts\python.exe"))) {
    Write-Host "Создаю виртуальное окружение..." -ForegroundColor Cyan
    & $pythonCmd[0] $pythonCmd[1..($pythonCmd.Length - 1)] -m venv $venv
    if ($LASTEXITCODE -ne 0) { throw "Не удалось создать venv" }
}

$python = Join-Path $venv "Scripts\python.exe"

& $python -c "import pjsua2, fastapi, uvicorn" *> $null
if ($LASTEXITCODE -ne 0) {
    Write-Host "Устанавливаю зависимости..." -ForegroundColor Cyan
    & $python -m pip install --disable-pip-version-check --upgrade pip *> $null
    & $python -m pip install --disable-pip-version-check -r (Join-Path $root "requirements.txt")
    if ($LASTEXITCODE -ne 0) { throw "Не удалось установить зависимости" }
}

$env:PYTHONUTF8 = "1"
$url = "http://127.0.0.1:$Port"

Write-Host ""
Write-Host "ZvonOK запускается: $url" -ForegroundColor Green
Write-Host "Остановка — Ctrl+C. Логи SIP: data\pjsip.log" -ForegroundColor DarkGray
Write-Host ""

if (-not $NoBrowser) {
    Start-Job -ScriptBlock {
        param($target)
        Start-Sleep -Seconds 2
        Start-Process $target
    } -ArgumentList $url | Out-Null
}

& $python -m uvicorn backend.server:app --host $BindHost --port $Port --log-level info
