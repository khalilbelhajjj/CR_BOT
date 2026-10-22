# =============================================================================
# Install a CROS station on a friend's Windows PC.
#
#   git clone https://github.com/khalilbelhajjj/CR_BOT C:\CROS
#   cd C:\CROS
#   powershell -ExecutionPolicy Bypass -File .\scripts\install_station.ps1 -Name sami
#
# A station is a whole CROS of its own: its own database, its own models on its
# own GPU, its own platform accounts, its own dashboard at 127.0.0.1:8000.
# Nothing here talks to the operator's machine yet - that is step 2 of the
# plan (the campaign feed), and a station that works alone is the thing that
# step builds on. docs/INSTALL_AMI.md is the guide a person reads; this is the
# part a person should not have to type.
#
# Safe to run twice. An existing .env is never overwritten, because it holds
# the passwords the station's database was created with - regenerating them
# would lock the station out of its own data.
#
#   -EnvOnly  write .env and docker-compose.override.yml, then stop. Used to
#             check the generated configuration without starting anything.
# =============================================================================
param(
    [Parameter(Mandatory = $true)][string]$Name,
    [string]$Root = (Split-Path -Parent $PSScriptRoot),
    [switch]$EnvOnly
)

$ErrorActionPreference = "Stop"
$Utf8NoBom = New-Object System.Text.UTF8Encoding $false

function Say($text) { Write-Host "==> $text" -ForegroundColor Cyan }
function Warn($text) { Write-Host "  ! $text" -ForegroundColor Yellow }
function Fail($text) { Write-Host "  X $text" -ForegroundColor Red; exit 1 }

# Letters and digits only: these land in a URL (the database URL) and in a
# shell-free compose file, and neither should need escaping.
function New-Secret([int]$Length = 32) {
    $alphabet = [char[]]"abcdefghijkmnopqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    $bytes = New-Object byte[] $Length
    [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    -join ($bytes | ForEach-Object { $alphabet[$_ % $alphabet.Length] })
}

# What cryptography's Fernet.generate_key() returns: 32 random bytes, URL-safe
# base64, padding kept.
function New-FernetKey {
    $bytes = New-Object byte[] 32
    [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    [Convert]::ToBase64String($bytes).Replace('+', '-').Replace('/', '_')
}

if ($Name -notmatch '^[a-z0-9][a-z0-9-]{1,30}$') {
    Fail "-Name must be lowercase letters, digits or '-', e.g. -Name sami"
}
if (-not (Test-Path (Join-Path $Root ".env.example"))) {
    Fail "No .env.example under $Root - run this from inside the cloned repository."
}

# -----------------------------------------------------------------------------
Say "Checking this PC"

if (-not $EnvOnly) {
    foreach ($tool in @("git", "docker", "ollama")) {
        if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) {
            Fail "$tool is not installed. See docs/INSTALL_AMI.md, step 1."
        }
    }
    docker info *> $null
    if ($LASTEXITCODE -ne 0) { Fail "Docker is installed but not running. Start Docker Desktop and run this again." }
}

$ramGb = [math]::Round((Get-CimInstance Win32_ComputerSystem).TotalPhysicalMemory / 1GB)
if ($ramGb -lt 16) { Warn "$ramGb GB of RAM. The local model needs ~6 GB on top of Docker; 16 GB is the comfortable minimum." }

$drive = (Split-Path -Qualifier $Root).TrimEnd(':')
$freeGb = [math]::Round((Get-PSDrive $drive).Free / 1GB)
if ($freeGb -lt 30) { Warn "$freeGb GB free on ${drive}:. Images, the model and footage want ~30 GB." }

# ollama needs a CUDA 12-era driver to use an NVIDIA card at all. Measured on
# the operator's PC: driver 442.23 meant every model call ran on the CPU, with
# no error anywhere except ollama's own server.log.
if (Get-Command nvidia-smi -ErrorAction SilentlyContinue) {
    $driver = (nvidia-smi --query-gpu=driver_version --format=csv,noheader | Select-Object -First 1).Trim()
    $major = [int]($driver.Split('.')[0])
    if ($major -lt 531) {
        Warn "NVIDIA driver $driver is too old for ollama to use the GPU; the model will run on the CPU (slow). Update the driver."
    } else {
        Write-Host "  NVIDIA driver $driver - fine"
    }
} else {
    Warn "No NVIDIA card found. Everything works, but the model runs on the CPU (slow)."
}

# -----------------------------------------------------------------------------
$envPath = Join-Path $Root ".env"
if (Test-Path $envPath) {
    Say ".env already exists - keeping it (its passwords are the database's)"
} else {
    Say "Writing .env with fresh secrets for '$Name'"

    $postgres = New-Secret
    $minio = New-Secret
    $backups = (Join-Path $env:USERPROFILE "CROS-backups").Replace('\', '/')

    # Everything not named here keeps .env.example's default. These are the
    # values the operator's own station runs with, minus anything personal:
    # no mailbox, no Drive folder, no platform account - those are the
    # friend's to add, in their own name.
    $settings = [ordered]@{
        "CROS_STATION_NAME"                       = $Name
        "POSTGRES_PASSWORD"                       = $postgres
        # The host's view of the stack, on purpose. Inside the containers
        # docker-compose.yml overrides these three with the service names;
        # .env is what the host-side commands (transcription) read, and
        # "postgres" does not resolve outside Docker. 127.0.0.1 and not
        # localhost: the override binds IPv4 only and localhost tries ::1 first.
        "CROS_DATABASE_URL"                       = "postgresql+psycopg://cros:$postgres@127.0.0.1:5432/cros"
        "CROS_REDIS_URL"                          = "redis://127.0.0.1:6379/0"
        "CROS_S3_ENDPOINT"                        = "http://127.0.0.1:9000"
        "MINIO_ROOT_USER"                         = "cros-minio"
        "MINIO_ROOT_PASSWORD"                     = $minio
        # MinIO's root login is also how CROS signs in to it.
        "CROS_S3_ACCESS_KEY"                      = "cros-minio"
        "CROS_S3_SECRET_KEY"                      = $minio
        "CROS_CREDENTIAL_ENCRYPTION_KEY"          = New-FernetKey
        "CROS_BOARD_TOKEN"                        = New-Secret
        "CROS_LLM_PROVIDER"                       = "ollama"
        "CROS_LLM_PARSE_STRATEGY"                 = "rules"
        "CROS_OLLAMA_BASE_URL"                    = "http://host.docker.internal:11434"
        "CROS_OLLAMA_MODEL"                       = "llama3.1"
        "CROS_OLLAMA_TIMEOUT_SECONDS"             = "900"
        "CROS_WHISPER_MODEL"                      = "medium"
        "CROS_WHISPER_DEVICE"                     = "auto"
        "CROS_WHISPER_COMPUTE_TYPE"               = "int8"
        "CROS_WHISPER_LANGUAGE"                   = "en"
        "CROS_FFMPEG_FONT_PATH"                   = "C:/Windows/Fonts/arial.ttf"
        "CROS_CAPTION_FONT"                       = "Arial"
        # Private until the friend has watched what their station publishes.
        "CROS_YOUTUBE_PRIVACY_STATUS"             = "private"
        "CROS_SWEEPER_ENABLED"                    = "true"
        "CROS_SWEEPER_KINDS"                      = "campaign,asset,clip"
        "CROS_SWEEPER_STALE_AFTER_MINUTES"        = "15"
        "CROS_SWEEPER_BATCH_SIZE"                 = "1"
        "CROS_SWEEPER_INTERVAL_MINUTES"           = "10"
        # Once a day, as on the operator's station. Step 2 of the plan turns
        # these off and feeds the station from the operator's discovery, so
        # several PCs do not read the same sites.
        "CROS_SITE_SCRAPE_ENABLED"                = "true"
        "CROS_SITE_SCRAPE_INTERVAL_MINUTES"       = "1440"
        "CROS_LISTING_DISCOVERY_ENABLED"          = "true"
        "CROS_LISTING_DISCOVERY_INTERVAL_MINUTES" = "1440"
        "CROS_BACKUP_PATH"                        = $backups
    }

    $lines = [IO.File]::ReadAllLines((Join-Path $Root ".env.example"))
    $seen = @{}
    $out = foreach ($line in $lines) {
        if ($line -match '^([A-Z0-9_]+)=') {
            $key = $Matches[1]
            if ($settings.Contains($key)) { $seen[$key] = $true; "$key=$($settings[$key])"; continue }
        }
        $line
    }
    $extra = foreach ($key in $settings.Keys) { if (-not $seen.ContainsKey($key)) { "$key=$($settings[$key])" } }
    if ($extra) { $out = @($out) + "" + "# --- Set by install_station.ps1 ---" + @($extra) }
    [IO.File]::WriteAllText($envPath, (($out -join "`n") + "`n"), $Utf8NoBom)
    New-Item -ItemType Directory -Force $backups.Replace('/', '\') | Out-Null
}

# The host-side transcription command reaches Postgres and MinIO through these
# ports. Loopback only: nothing on the network can reach either.
$overridePath = Join-Path $Root "docker-compose.override.yml"
if (-not (Test-Path $overridePath)) {
    Say "Writing docker-compose.override.yml (database and storage on 127.0.0.1 only)"
    $override = @"
services:
  postgres:
    ports:
      - "127.0.0.1:5432:5432"
  minio:
    ports:
      - "127.0.0.1:9000:9000"
  redis:
    ports:
      - "127.0.0.1:6379:6379"
"@
    [IO.File]::WriteAllText($overridePath, ($override.Replace("`r`n", "`n") + "`n"), $Utf8NoBom)
}

if ($EnvOnly) { Say "Done (-EnvOnly): nothing was started."; exit 0 }

# -----------------------------------------------------------------------------
Say "Downloading the local model (llama3.1, ~5 GB, once)"
ollama pull llama3.1
if ($LASTEXITCODE -ne 0) { Fail "ollama pull failed. Is the ollama app running?" }

Say "Building and starting the stack (the first build takes 10-20 minutes)"
Push-Location $Root
try {
    docker compose up -d --build
    if ($LASTEXITCODE -ne 0) { Fail "docker compose up failed - the output above says why." }
} finally { Pop-Location }

Say "Waiting for the dashboard"
$healthy = $false
for ($i = 0; $i -lt 90; $i++) {
    try {
        $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 5 "http://127.0.0.1:8000/health"
        if ($r.StatusCode -eq 200) { $healthy = $true; break }
    } catch { }
    Start-Sleep -Seconds 5
}
if (-not $healthy) { Fail "The dashboard did not answer within 7 minutes. Run: docker compose logs api --tail 50" }

# Transcription runs on the host, not in the image (docker/Dockerfile says
# why: the model and its runtime, and the GPU being on the host). It needs
# Python 3.11 and uv; without them the station still discovers, scores and
# shows everything, and stops a montage at "transcribe on the host".
if (Get-Command uv -ErrorAction SilentlyContinue) {
    Say "Installing the transcription tools on this PC (Python, faster-whisper)"
    Push-Location $Root
    try {
        if (-not (Test-Path ".venv")) { uv venv .venv --python 3.11 }
        uv pip install --python .venv\Scripts\python.exe -c constraints.txt -e ".[transcription,vision]"
        if ($LASTEXITCODE -ne 0) { Warn "Transcription tools did not install; montage will stop before transcription." }
    } finally { Pop-Location }
} else {
    Warn "uv is not installed, so transcription is skipped for now. See docs/INSTALL_AMI.md, step 4."
}

Say "Station '$Name' is running: http://127.0.0.1:8000/board"
Start-Process "http://127.0.0.1:8000/board"
