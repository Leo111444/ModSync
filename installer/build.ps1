# Сборка ModSync Launcher и ModSync Server: PyInstaller → Inno Setup.
# Запуск: powershell -ExecutionPolicy Bypass -File installer\build.ps1 [-Only launcher|server]
param([ValidateSet("all", "launcher", "server")][string]$Only = "all")

$ErrorActionPreference = "Stop"
$root = Split-Path $PSScriptRoot -Parent
$py = Join-Path $root ".venv313\Scripts\python.exe"
if (-not (Test-Path $py)) { $py = "python" }

$inno = @(
    "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe",
    "C:\Program Files (x86)\Inno Setup 6\ISCC.exe",
    "C:\Program Files\Inno Setup 6\ISCC.exe"
) | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $inno) { throw "Inno Setup 6 not found" }

$version = (Select-String -Path "$root\client_web\core\config.py" -Pattern 'APP_VERSION = "(.+)"').Matches[0].Groups[1].Value
$srvVersion = (Select-String -Path "$root\server_web\core\backend.py" -Pattern 'APP_VERSION = "(.+)"').Matches[0].Groups[1].Value
if ($version -ne $srvVersion) { throw "Version mismatch: launcher $version, server $srvVersion" }

$work = Join-Path $PSScriptRoot "work"
$out = Join-Path $PSScriptRoot "output"
New-Item -ItemType Directory -Force $work, $out | Out-Null

function Build-App($app, $exeName, $iss) {
    $src = Join-Path $root $app
    Write-Host "=== $exeName $version ===" -ForegroundColor Cyan
    & $py -m PyInstaller "$src\main.py" `
        --name $exeName --windowed --noconfirm --clean `
        --icon "$src\favicon.ico" `
        --paths $root --paths $src `
        --add-data "$src\ui;ui" --add-data "$src\favicon.ico;." `
        --hidden-import pystray._win32 `
        --exclude-module tkinter `
        --distpath "$work\dist" --workpath "$work\build" --specpath $work
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed for $app" }

    & $inno "/DAppVersion=$version" "/DDistDir=$work\dist\$exeName" "/O$out" (Join-Path $PSScriptRoot $iss)
    if ($LASTEXITCODE -ne 0) { throw "Inno Setup failed for $app" }
}

if ($Only -in "all", "launcher") { Build-App "client_web" "ModSyncLauncher" "ModSyncLauncher.iss" }
if ($Only -in "all", "server")   { Build-App "server_web" "ModSyncServer" "ModSyncServer.iss" }

Write-Host "Done: $out" -ForegroundColor Green
Get-ChildItem $out
