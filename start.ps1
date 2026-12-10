# PatchPilot in one command on Windows (PowerShell): set up (the first time), start, check.
#   .\start.ps1
# Run it again any time: it skips the setup questions once .env exists.
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

if (-not (Test-Path .env)) {
    Write-Host "No settings yet: a few questions first."
    if (Get-Command python -ErrorAction SilentlyContinue) {
        python configure.py
        if ($LASTEXITCODE -ne 0) { exit 1 }
    } else {
        Write-Host "Python was not found. Copy .env.example to .env and fill it in (see the README), then run .\start.ps1 again."
        exit 1
    }
}

docker compose up -d --build
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
docker compose run --rm orchestrator --check
