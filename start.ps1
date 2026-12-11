# PatchPilot in one command on Windows (PowerShell): set up (the first time), start, check.
#   .\start.ps1
# If Windows says running scripts is disabled, start it this way instead (for this run only):
#   powershell -ExecutionPolicy Bypass -File .\start.ps1
# Run it again any time: it skips the setup questions once .env exists.
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

# Docker Compose 2.24 or newer reads the optional .env the way docker-compose.yml asks.
$compose = $null
try { $compose = (docker compose version --short 2>$null) } catch {}
$found = if ($compose) { "$compose".Trim() -replace '^v', '' -replace '[-+].*$', '' } else { "" }
$version = $null
if (-not [version]::TryParse($found, [ref]$version) -or $version -lt [version]"2.24") {
    Write-Host "PatchPilot needs Docker Desktop with Docker Compose 2.24 or newer (found: $(if ($found) { $found } else { 'none' }))."
    Write-Host "Install or update it: https://docs.docker.com/desktop/setup/install/windows-install/ and make sure it is running."
    exit 1
}

if (-not (Test-Path .env)) {
    Write-Host "No settings yet: a few questions first."
    # "python" can be the Microsoft Store placeholder, so each candidate must prove it is Python 3.9+.
    $check = "import sys; sys.exit(sys.version_info < (3, 9))"
    $python = $null
    foreach ($candidate in @(@{ Exe = "python"; Args = @() }, @{ Exe = "py"; Args = @("-3") })) {
        if (Get-Command $candidate.Exe -ErrorAction SilentlyContinue) {
            try {
                $pyArgs = $candidate.Args
                & $candidate.Exe @pyArgs -c $check 2>$null
                if ($LASTEXITCODE -eq 0) { $python = $candidate; break }
            } catch {}
        }
    }
    if (-not $python) {
        Write-Host "Python 3.9 or newer was not found. Copy .env.example to .env and fill it in (see the README), then run .\start.ps1 again."
        exit 1
    }
    $pyArgs = $python.Args
    & $python.Exe @pyArgs configure.py
    if ($LASTEXITCODE -ne 0) { exit 1 }
}

docker compose up -d --build
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
docker compose run --rm orchestrator --check
exit $LASTEXITCODE
