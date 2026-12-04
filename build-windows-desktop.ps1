# Atlas — Build Native Rust (Tauri v2) Desktop App on Windows 11
#
# Usage:
#   powershell -ExecutionPolicy Bypass -File .\build-windows-desktop.ps1          # fast local native .exe
#   powershell -ExecutionPolicy Bypass -File .\build-windows-desktop.ps1 -Bundle  # full standalone Setup.exe with embedded Python
param(
    [switch]$Bundle,
    [switch]$Launch
)
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $Root

if (-not (Get-Command cargo -ErrorAction SilentlyContinue)) {
    Write-Host "[desktop] Installing Rust toolchain via rustup..." -ForegroundColor Cyan
    winget install --id Rustlang.Rustup -e --accept-package-agreements --accept-source-agreements
    $env:PATH = "$env:USERPROFILE\.cargo\bin;$env:PATH"
}

if ($Bundle) {
    Write-Host "[desktop] Staging clean Atlas core + standalone portable Python 3.12..." -ForegroundColor Cyan
    python desktop\scripts\stage_runtime.py
    if (-not (Get-Command cargo-tauri -ErrorAction SilentlyContinue)) {
        cargo install tauri-cli --version "^2.0.0" --locked
    }
    Set-Location "$Root\desktop\src-tauri"
    cargo tauri build --config tauri.bundle.json
    Write-Host "[desktop] Standalone installer ready under desktop\src-tauri\target\release\bundle\nsis\" -ForegroundColor Green
} else {
    Set-Location "$Root\desktop\src-tauri"
    cargo build --release
    $ExePath = "$Root\desktop\src-tauri\target\release\atlas-desktop.exe"
    Copy-Item $ExePath "$Root\Atlas.exe" -Force
    Write-Host "[desktop] Native Rust client built -> $Root\Atlas.exe" -ForegroundColor Green
    if ($Launch) {
        Start-Process "$Root\Atlas.exe"
    }
}
