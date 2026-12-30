$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path

Write-Host "=== Freefall Windows Build Helper ===" -ForegroundColor Cyan

$vswhere = "${env:ProgramFiles(x86)}\Microsoft Visual Studio\Installer\vswhere.exe"
$hasMsvc = $false
if (Test-Path $vswhere) {
    $found = & $vswhere -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath
    if ($found) {
        $hasMsvc = $true
        Write-Host "Found MSVC Build Tools at: $found" -ForegroundColor Green
    }
}

if (-not $hasMsvc) {
    Write-Host "MSVC Build Tools not found. Launching Visual Studio 2022 Build Tools installer..." -ForegroundColor Yellow
    Write-Host "Please accept the UAC prompt if it appears." -ForegroundColor Yellow
    $cached = Get-ChildItem "$env:LOCALAPPDATA\Temp\WinGet" -Recurse -Filter "vs_BuildTools.exe" -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty FullName
    $useCached = $false
    if ($cached) {
        $sig = Get-AuthenticodeSignature -FilePath $cached
        if ($sig.Status -eq "Valid" -and $sig.SignerCertificate.Subject -match "O=Microsoft Corporation") {
            $useCached = $true
        } else {
            Write-Host "Skipping cached installer (invalid or non-Microsoft signature): $cached" -ForegroundColor Red
        }
    }
    if ($useCached) {
        $proc = Start-Process -FilePath $cached -ArgumentList "--passive --wait --norestart --add Microsoft.VisualStudio.Workload.VCTools --includeRecommended" -Verb RunAs -PassThru -Wait
        if ($proc.ExitCode -ne 0 -and $proc.ExitCode -ne 3010) {
            throw "VS Build Tools installer exited with code $($proc.ExitCode)"
        }
    } else {
        winget install --id Microsoft.VisualStudio.2022.BuildTools -e --source winget --accept-source-agreements --accept-package-agreements --override "--passive --wait --norestart --add Microsoft.VisualStudio.Workload.VCTools --includeRecommended"
    }
}

$env:CARGO_TARGET_DIR = "C:\ft"
$cargo = "$env:USERPROFILE\.cargo\bin\cargo.exe"
if (-not (Test-Path $cargo)) {
    $cargo = "cargo"
}

Write-Host "`nRunning Rust unit tests for freefall-client-core and freefall-windows..." -ForegroundColor Cyan
& $cargo test --manifest-path "$RepoRoot\clients\Cargo.toml" -p freefall-client-core -p freefall-windows --lib
if ($LASTEXITCODE -ne 0) { throw "Tests failed with exit code $LASTEXITCODE" }

Write-Host "`nBuilding freefall-windows (release)..." -ForegroundColor Cyan
& $cargo build --manifest-path "$RepoRoot\clients\Cargo.toml" --release -p freefall-windows
if ($LASTEXITCODE -ne 0) { throw "Build failed with exit code $LASTEXITCODE" }

$builtExe = "C:\ft\release\freefall-windows.exe"
$destDir = Join-Path $RepoRoot "bin"
New-Item -ItemType Directory -Force -Path $destDir | Out-Null
$destExe = Join-Path $destDir "freefall-windows.exe"
Copy-Item -Force -Path $builtExe -Destination $destExe
$hash = (Get-FileHash -Algorithm SHA256 -Path $destExe).Hash.ToLowerInvariant()

Write-Host "`nSUCCESS! Built and copied hardened binary to: $destExe" -ForegroundColor Green
Write-Host "SHA-256: $hash" -ForegroundColor Gray
Write-Host "You can now double-click 'Launch Anwin Fall GUI.cmd' to start Anwin Fall!" -ForegroundColor Green
