# MiniTrip Single-Process Windows Launcher (1 lightweight Python process, LAN & Mobile ready!)
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path

Write-Host "=================================================" -ForegroundColor DarkYellow
Write-Host "  MiniTrip" -ForegroundColor White
Write-Host "=================================================" -ForegroundColor DarkYellow

if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Write-Host "[!] 未检测到 uv (Python 包管理器)。请先运行以下命令安装后重试：" -ForegroundColor Red
    Write-Host '    powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"' -ForegroundColor Cyan
    exit 1
}

if (-not (Test-Path "$Root\backend\.venv")) {
    Write-Host "[1/3] Installing Python dependencies & Playwright Chromium with uv..." -ForegroundColor Yellow
    Push-Location "$Root\backend"
    uv sync
    try {
        uv run playwright install chromium
    } catch {
        Write-Host "[!] Playwright Chromium 下载失败或超时，将先启动核心功能（行程/地图/账本立刻可用，后续可再运行 uv run playwright install chromium）。" -ForegroundColor DarkYellow
    }
    Pop-Location
}

if (-not (Test-Path "$Root\frontend\out\index.html")) {
    Write-Host "[2/3] Building static Mini-App bundle (one-time build)..." -ForegroundColor Yellow
    Push-Location "$Root\frontend"
    if (-not (Test-Path "node_modules")) {
        npm install --no-audit --no-fund
    }
    npm run build
    Pop-Location
}

$LanIp = (Get-NetIPAddress -AddressFamily IPv4 | Where-Object { $_.InterfaceAlias -notmatch 'Loopback|vEthernet|WSL|Bluetooth' -and $_.IPAddress -notlike '169.254.*' -and $_.IPAddress -notlike '172.19.*' } | Select-Object -First 1 -ExpandProperty IPAddress)

Write-Host "[3/3] Starting MiniTrip (Single Lightweight Process) ..." -ForegroundColor Green
Write-Host "  Desktop Browser : http://127.0.0.1:8000" -ForegroundColor Cyan
if ($LanIp) {
    Write-Host "  Phone (Same WiFi): http://${LanIp}:8000" -ForegroundColor Cyan
}
Write-Host "  API Docs        : http://127.0.0.1:8000/docs" -ForegroundColor Cyan
Write-Host "  Agent Skill     : $Root\SKILL.md" -ForegroundColor Cyan
Write-Host "  Press Ctrl+C to stop." -ForegroundColor DarkGray
Write-Host ""

Set-Location "$Root\backend"
uv run uvicorn app.main:app --host 0.0.0.0 --port 8000
