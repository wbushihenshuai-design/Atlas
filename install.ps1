# Atlas — Windows 11 PowerShell One-Command Installer
#
# Usage:
#   powershell -ExecutionPolicy Bypass -File .\install.ps1
#   powershell -ExecutionPolicy Bypass -File .\install.ps1 -Https -Start
#
# Parameters:
#   -Https        Enable one-command self-signed HTTPS (LAN / bare-IP mic recording)
#   -SkipVoice    Skip SenseVoiceSmall model & voice engine installation
#   -SkipBrowser  Skip browser discovery / download
#   -Start        Launch `python start.py` immediately after install
param(
    [switch]$Https,
    [switch]$SkipVoice,
    [switch]$SkipBrowser,
    [switch]$Start
)
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $Root

# 1. Verify Python >= 3.11 is on PATH.
$pythonCmd = Get-Command python -ErrorAction SilentlyContinue
if (-not $pythonCmd) {
    Write-Host "[install] ERROR: python not found. Install Python >= 3.11 from https://www.python.org/downloads/" -ForegroundColor Red
    Write-Host "[install]        (enable 'Add python.exe to PATH'), then re-run this script." -ForegroundColor Red
    exit 1
}
$verText = (& python --version 2>&1) -join " "
if ($verText -match "Python (\d+)\.(\d+)") {
    $major = [int]$Matches[1]
    $minor = [int]$Matches[2]
    if (($major -lt 3) -or (($major -eq 3) -and ($minor -lt 11))) {
        Write-Host "[install] ERROR: Python >= 3.11 required (found $verText)." -ForegroundColor Red
        exit 1
    }
} else {
    Write-Host "[install] ERROR: cannot parse python version output: $verText" -ForegroundColor Red
    exit 1
}
Write-Host "[install] $verText OK"

# 2. Run the cross-platform bootstrapper (.venv + deps + uiautomation + config + optional HTTPS).
$bootArgs = @("scripts\jarvis_bootstrap.py", "init")
if ($Https) { $bootArgs += "--https" }
if ($SkipVoice) { $bootArgs += "--skip-voice" }
if ($SkipBrowser) { $bootArgs += "--skip-browser" }
& python @bootArgs
if ($LASTEXITCODE -ne 0) {
    Write-Host "[install] bootstrap failed (exit $LASTEXITCODE)." -ForegroundColor Red
    exit $LASTEXITCODE
}

# 3. Clear next-step instructions.
Write-Host ""
Write-Host "[install] Atlas is ready. Next steps:" -ForegroundColor Green
Write-Host "  python start.py              # launch (auto .venv re-exec, auto config, opens the HUD)"
if ($Https) {
    Write-Host "  Then open https://localhost:8109/hud/  (accept the self-signed cert warning once)"
} else {
    Write-Host "  Then open http://localhost:8109/hud/   (re-run with -Https for LAN mic recording)"
}
Write-Host "  WeChat takeover (UIA) is installed; see docs\WECHAT-TAKEOVER.md for permissions."

if ($Start) {
    & python start.py
    exit $LASTEXITCODE
}