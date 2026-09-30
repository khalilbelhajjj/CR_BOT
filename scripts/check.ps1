# =============================================================================
# Everything CI would run, on the machine CROS is actually developed on.
#
#   .\scripts\check.ps1              # lint, types, and the full suite
#   .\scripts\check.ps1 -Fast        # skip the integration tests
#   .\scripts\check.ps1 -Setup       # create and migrate the test database
#
# The Makefile has the same three targets and cannot be used here: it calls
# .venv/bin/python, which is the POSIX layout, and this project is developed on
# Windows. Rather than teach make about two layouts, this script is the
# Windows entry point and the Makefile stays the POSIX one.
#
# Three traps are encoded here because each one has cost this project a session:
#
#   * **Do not pipe pytest through anything.** The pipeline's exit status is
#     the last command's, so a failing run reads as a passing one. Every step
#     below checks $LASTEXITCODE against the command that produced it.
#   * **The suite needs its own database.** It commits rows and reads the
#     accounts and campaigns already on file, so pointed at the working
#     database it corrupts both that data and its own verdicts. conftest
#     refuses anything not named like a test database; -Setup creates one.
#   * **Use 127.0.0.1, not localhost.** The compose override publishes
#     PostgreSQL on 127.0.0.1 only, and `localhost` resolves to ::1 first, so
#     psycopg waits on IPv6 and the command looks like it hangs.
# =============================================================================
[CmdletBinding()]
param(
    [switch]$Fast,
    [switch]$Setup
)

$ErrorActionPreference = "Stop"
$repo = Split-Path -Parent $PSScriptRoot
Set-Location $repo

$python = Join-Path $repo ".venv\Scripts\python.exe"
if (-not (Test-Path $python)) {
    Write-Error "No virtualenv at .venv. Create one: python -m venv .venv; .venv\Scripts\python.exe -m pip install -e "".[dev]"""
}

# --- The database URLs, built from the password the containers were started
# --- with. Reading .env rather than asking is deliberate: a password typed a
# --- second time is a password that can differ from the one in use, which is
# --- exactly the drift that made /ready answer 503 while compose said healthy.
function Get-EnvValue([string]$name) {
    $line = Select-String -Path (Join-Path $repo ".env") -Pattern "^$name=" -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if ($null -eq $line) { return $null }
    return ($line.Line -replace "^$name=", "").Trim()
}

$password = Get-EnvValue "POSTGRES_PASSWORD"
if (-not $password) { Write-Error "POSTGRES_PASSWORD is not in .env; the suite cannot reach PostgreSQL." }
$testUrl = "postgresql+psycopg://cros:$password@127.0.0.1:5432/cros_test"

if ($Setup) {
    Write-Host "`n=== Creating and migrating cros_test ===" -ForegroundColor Cyan
    # Already-exists is not a failure: this is the "run it again" path.
    docker compose exec -T postgres psql -U cros -d postgres -c "CREATE DATABASE cros_test OWNER cros;" 2>&1 |
        ForEach-Object { Write-Host "  $_" }
    $env:CROS_DATABASE_URL = $testUrl
    & $python -m alembic upgrade head
    if ($LASTEXITCODE -ne 0) { Write-Error "alembic failed against cros_test" }
    Remove-Item Env:\CROS_DATABASE_URL
    Write-Host "cros_test is at head." -ForegroundColor Green
}

$failed = @()

function Invoke-Step([string]$label, [scriptblock]$body) {
    Write-Host "`n=== $label ===" -ForegroundColor Cyan
    & $body
    if ($LASTEXITCODE -ne 0) {
        $script:failed += $label
        Write-Host "$label FAILED" -ForegroundColor Red
    } else {
        Write-Host "$label ok" -ForegroundColor Green
    }
}

Invoke-Step "ruff" { & $python -m ruff check src tests migrations scripts }
# Formatting was only ever a `make fmt` target, so nothing failed when the tree
# drifted - four files were unformatted on 2026-09-30, three of them added that
# day. --check writes nothing and returns non-zero, which is what makes it a gate.
Invoke-Step "ruff format" { & $python -m ruff format --check src tests migrations scripts }
# `scripts` as well as `src`: mypy's config names packages = ["cros"], so a file
# under scripts/ is type-checked only if it is passed explicitly.
Invoke-Step "mypy" { & $python -m mypy src scripts }

# No -q on either pytest step: pyproject's addopts already carries one, so a
# second makes it -qq and suppresses the "N passed" summary line - which is the
# only place the count a run gets reported from is printed.

if ($Fast) {
    Invoke-Step "pytest (no infrastructure)" { & $python -m pytest }
} else {
    # Set for this step only. Leaving it in the session would point a later
    # ad-hoc pytest at the test database without anyone deciding that.
    $env:CROS_TEST_DATABASE_URL = $testUrl
    try {
        Invoke-Step "pytest (with PostgreSQL)" { & $python -m pytest }
    } finally {
        Remove-Item Env:\CROS_TEST_DATABASE_URL -ErrorAction SilentlyContinue
    }
}

Write-Host ""
if ($failed.Count -gt 0) {
    Write-Host ("FAILED: " + ($failed -join ", ")) -ForegroundColor Red
    exit 1
}
Write-Host "All checks passed." -ForegroundColor Green
exit 0
