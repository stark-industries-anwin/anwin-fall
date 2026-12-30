param(
    [Parameter(Mandatory = $true)]
    [string]$ClientExe,
    [Parameter(Mandatory = $true)]
    [string]$CommitSha,
    [string]$OutputDir = "dist\installer_payload"
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$Payload = Join-Path $RepoRoot $OutputDir

Write-Host "=== Staging Anwin Fall Windows Installer Payload ===" -ForegroundColor Cyan
Write-Host "RepoRoot : $RepoRoot"
Write-Host "ClientExe: $ClientExe"
Write-Host "CommitSha: $CommitSha"
Write-Host "Payload  : $Payload"

if (-not (Test-Path $ClientExe)) {
    throw "Client binary not found: $ClientExe"
}

if (Test-Path $Payload) {
    Remove-Item -Recurse -Force $Payload
}
New-Item -ItemType Directory -Force -Path $Payload | Out-Null

# 1. Copy the active CPython runtime (includes pythonw.exe, tkinter, and tcl/tk).
$PyExe = (Get-Command python).Source
$PyDir = Split-Path -Parent $PyExe
$DstPy = Join-Path $Payload "python"
New-Item -ItemType Directory -Force -Path $DstPy | Out-Null

Write-Host "Copying CPython runtime from $PyDir ..." -ForegroundColor Cyan
Get-ChildItem -Path $PyDir -File | Where-Object {
    $_.Name -match '^(python.*\.exe|python.*\.dll|vcruntime.*\.dll|LICENSE.*|NEWS\.txt)$'
} | Copy-Item -Destination $DstPy -Force

foreach ($sub in @("DLLs", "tcl")) {
    $srcSub = Join-Path $PyDir $sub
    if (Test-Path $srcSub) {
        Copy-Item -Path $srcSub -Destination (Join-Path $DstPy $sub) -Recurse -Force
    }
}

$DstLib = Join-Path $DstPy "Lib"
New-Item -ItemType Directory -Force -Path $DstLib | Out-Null
$ExcludeLibDirs = @("site-packages", "test", "tests", "idlelib", "turtledemo", "ensurepip", "venv", "lib2to3", "__pycache__")
Get-ChildItem -Path (Join-Path $PyDir "Lib") -Force | Where-Object {
    $ExcludeLibDirs -notcontains $_.Name
} | ForEach-Object {
    Copy-Item -Path $_.FullName -Destination (Join-Path $DstLib $_.Name) -Recurse -Force
}

# 2. Install pinned runtime + voice dependencies into bundled site-packages.
$SitePkgs = Join-Path $DstLib "site-packages"
New-Item -ItemType Directory -Force -Path $SitePkgs | Out-Null

Write-Host "Installing pinned Anwin Fall dependencies into bundled site-packages..." -ForegroundColor Cyan
& $PyExe -m pip install --no-compile --no-warn-script-location --target $SitePkgs "${RepoRoot}[voice]"
if ($LASTEXITCODE -ne 0) {
    throw "pip install into bundled site-packages failed with exit code $LASTEXITCODE"
}

# Remove the installed copy of freefall so {app}\src\freefall is always the single source of truth
# (enables seamless in-place GitHub auto-updates without shadowing).
Get-ChildItem -Path $SitePkgs -Force | Where-Object {
    $_.Name -eq "freefall" -or $_.Name -like "freefall-*.dist-info" -or $_.Name -like "freefall-*.egg-info"
} | Remove-Item -Recurse -Force

# Add relative .pth file pointing from {app}\python\Lib\site-packages -> {app}\src
Set-Content -Path (Join-Path $SitePkgs "anwin_fall.pth") -Value "..\..\..\src" -Encoding ascii

# Remove stray __pycache__ directories from bundled runtime to shrink installer size.
Get-ChildItem -Path $DstPy -Directory -Recurse -Filter "__pycache__" -ErrorAction SilentlyContinue |
    Remove-Item -Recurse -Force -ErrorAction SilentlyContinue

# 3. Copy app files, assets, launchers, and verified Windows client binary.
Write-Host "Copying Anwin Fall source, assets, launchers, and binary..." -ForegroundColor Cyan
$DstSrc = Join-Path $Payload "src\freefall"
New-Item -ItemType Directory -Force -Path $DstSrc | Out-Null
Copy-Item -Path (Join-Path $RepoRoot "src\freefall\*") -Destination $DstSrc -Recurse -Force
Get-ChildItem -Path $DstSrc -Directory -Recurse -Filter "__pycache__" -ErrorAction SilentlyContinue |
    Remove-Item -Recurse -Force -ErrorAction SilentlyContinue

$DstBin = Join-Path $Payload "bin"
New-Item -ItemType Directory -Force -Path $DstBin | Out-Null
$DstExe = Join-Path $DstBin "freefall-windows.exe"
Copy-Item -Path $ClientExe -Destination $DstExe -Force
$ExeHash = (Get-FileHash -Algorithm SHA256 -Path $DstExe).Hash.ToLowerInvariant()
"$ExeHash  freefall-windows.exe" | Set-Content -Encoding ascii (Join-Path $DstBin "freefall-windows.exe.sha256")

$DstAssets = Join-Path $Payload "assets"
New-Item -ItemType Directory -Force -Path $DstAssets | Out-Null
Copy-Item -Path (Join-Path $RepoRoot "assets\*") -Destination $DstAssets -Recurse -Force

foreach ($f in @("Launch Anwin Fall GUI.cmd", "Launch Anwin Fall GUI (Admin).cmd", "LICENSE", "README.md")) {
    $srcFile = Join-Path $RepoRoot $f
    if (Test-Path $srcFile) {
        Copy-Item -Path $srcFile -Destination (Join-Path $Payload $f) -Force
    }
}

# Stamp installed commit SHA so the auto-updater recognizes this version on first launch.
Set-Content -Path (Join-Path $Payload ".installed_sha") -Value $CommitSha.Trim().ToLowerInvariant() -Encoding ascii

# 4. Smoke-test the self-contained runtime in isolation before building the EXE installer.
Write-Host "Smoke-testing bundled Python runtime..." -ForegroundColor Cyan
$env:PYTHONNOUSERSITE = "1"
$BundledPy = Join-Path $DstPy "python.exe"
Push-Location $env:TEMP
try {
    & $BundledPy -c "import pathlib, tkinter, PIL.Image, PIL.ImageTk, httpx, websockets, sounddevice, freefall.windows_gui, freefall.windows_updater; p = pathlib.Path(freefall.windows_gui.__file__).resolve(); assert r'$($Payload)\src' in str(p) or 'installer_payload' in str(p).lower(), p; print('OK:', p)"
    if ($LASTEXITCODE -ne 0) {
        throw "Bundled runtime smoke test failed with exit code $LASTEXITCODE"
    }
} finally {
    Pop-Location
}

Write-Host "SUCCESS! Payload staged at $Payload" -ForegroundColor Green
