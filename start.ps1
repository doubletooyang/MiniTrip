# MiniTrip Single-Process Windows Launcher (1 lightweight Python process, auto-syncs after git pull!)
param(
    [switch]$Lan,
    [int]$Port = 0
)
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

# Always run fast incremental `uv sync` so dependencies stay up-to-date after `git pull` upgrades
Write-Host "[1/3] Syncing Python dependencies with uv..." -ForegroundColor Yellow
$IsFirstInstall = -not (Test-Path "$Root\backend\.venv")
Push-Location "$Root\backend"
uv sync --no-dev --inexact
if ($IsFirstInstall) {
    Write-Host "[i] 轻量核心依赖已就绪（免浏览器协议查价 + 微信/Bark/Telegram 原生直推开箱即用）。" -ForegroundColor DarkGray
    Write-Host "    如需本机无头 Chromium 渲染可选运行: cd backend; uv sync --extra browser; uv run playwright install chromium" -ForegroundColor DarkGray
}
Pop-Location

# Rebuild frontend automatically if `out/index.html` is missing OR any file in `frontend/src` / `package.json` is newer
$OutIndex = "$Root\frontend\out\index.html"
$NeedFrontendBuild = -not (Test-Path $OutIndex)
if (-not $NeedFrontendBuild) {
    $OutTime = (Get-Item $OutIndex).LastWriteTimeUtc
    $NewerFiles = Get-ChildItem -Path "$Root\frontend\src","$Root\frontend\package.json" -Recurse -File -ErrorAction SilentlyContinue |
        Where-Object { $_.LastWriteTimeUtc -gt $OutTime } |
        Select-Object -First 1
    if ($NewerFiles) {
        $NeedFrontendBuild = $true
    }
}

if ($NeedFrontendBuild) {
    if (Get-Command npm -ErrorAction SilentlyContinue) {
        Write-Host "[2/3] Building static Mini-App bundle (detected first run or frontend updates)..." -ForegroundColor Yellow
        Push-Location "$Root\frontend"
        if (-not (Test-Path "node_modules")) {
            npm ci --no-audit --no-fund
        }
        npm run build
        Pop-Location
    } elseif (-not (Test-Path $OutIndex)) {
        Write-Host "[!] 未检测到 Node.js/npm 且前端尚未构建，请安装 Node.js 后重试。" -ForegroundColor Red
        exit 1
    }
}

# Resolve bind host safely: default to 127.0.0.1 unless `-Lan` or BACKEND_HOST=0.0.0.0 is set
$BindHost = "127.0.0.1"
if ($Lan) {
    $BindHost = "0.0.0.0"
    $env:BACKEND_HOST = "0.0.0.0"
} elseif ($env:BACKEND_HOST) {
    $BindHost = $env:BACKEND_HOST
} elseif (Test-Path "$Root\.env") {
    $MatchLine = Get-Content "$Root\.env" | Where-Object { $_ -match '^\s*BACKEND_HOST\s*=\s*(.+)$' } | Select-Object -First 1
    if ($MatchLine -match '^\s*BACKEND_HOST\s*=\s*(.+)$') {
        $BindHost = $Matches[1].Trim()
    }
}

$BindPort = 8000
if ($Port -gt 0) {
    $BindPort = $Port
} elseif ($env:BACKEND_PORT) {
    $BindPort = [int]$env:BACKEND_PORT
} elseif (Test-Path "$Root\.env") {
    $PortLine = Get-Content "$Root\.env" | Where-Object { $_ -match '^\s*BACKEND_PORT\s*=\s*(\d+)\s*$' } | Select-Object -First 1
    if ($PortLine -match '^\s*BACKEND_PORT\s*=\s*(\d+)\s*$') {
        $BindPort = [int]$Matches[1]
    }
}

# Auto-pick next free port if default port (e.g. 8000) is temporarily occupied by another app (like WeChat/Docker)
function Test-PortAvailable([string]$Addr, [int]$TestPort) {
    try {
        $ipObj = if ($Addr -eq "0.0.0.0") { [System.Net.IPAddress]::Any } else { [System.Net.IPAddress]::Parse($Addr) }
        $listener = New-Object System.Net.Sockets.TcpListener($ipObj, $TestPort)
        $listener.Start()
        $listener.Stop()
        return $true
    } catch {
        return $false
    }
}

$OrigPort = $BindPort
while (-not (Test-PortAvailable $BindHost $BindPort) -and $BindPort -lt ($OrigPort + 20)) {
    $BindPort++
}
if ($BindPort -ne $OrigPort) {
    Write-Host "[!] 端口 $OrigPort 正被本机其他软件占用，已自动切换至空闲端口 $BindPort。" -ForegroundColor DarkYellow
}
$env:BACKEND_PORT = "$BindPort"

$LanIp = (Get-NetIPAddress -AddressFamily IPv4 | Where-Object { $_.InterfaceAlias -notmatch 'Loopback|vEthernet|WSL|Bluetooth' -and $_.IPAddress -notlike '169.254.*' -and $_.IPAddress -notlike '172.19.*' } | Select-Object -First 1 -ExpandProperty IPAddress)

Write-Host "[3/3] Starting MiniTrip (Single Lightweight Process on ${BindHost}:${BindPort}) ..." -ForegroundColor Green
Write-Host "  Desktop Browser : http://127.0.0.1:${BindPort} (本机免登录直连)" -ForegroundColor Cyan
if ($BindHost -eq "0.0.0.0" -and $LanIp) {
    Write-Host "  Phone (Same WiFi): 在电脑端页面右上角点「手机打开」扫码一次即可免密连入 30 天 (http://${LanIp}:${BindPort})" -ForegroundColor Cyan
} else {
    Write-Host "  Tip             : 手机同 Wi-Fi 扫码访问请运行 ./start.ps1 -Lan" -ForegroundColor DarkGray
}
Write-Host "  API Docs        : http://127.0.0.1:${BindPort}/docs" -ForegroundColor Cyan
Write-Host "  Agent Skill     : $Root\SKILL.md" -ForegroundColor Cyan
Write-Host "  Press Ctrl+C to stop." -ForegroundColor DarkGray
Write-Host ""

Set-Location "$Root\backend"
uv run --no-sync uvicorn app.main:app --host $BindHost --port $BindPort
