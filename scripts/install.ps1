<#
.SYNOPSIS
    Install CROS on this PC from a fresh clone, with the data packed by
    move_out.ps1, and check that every part answers.

.DESCRIPTION
    Operator decision, 2026-11-30: all of CROS runs on another PC, and the
    install has to work the first time. So this script checks before it
    builds, restores before anything can write, and ends with the checks
    that failed silently before - the local model answering from inside a
    container, the migrations at head, every campaign and file arrived.

    Before it, on this PC: Docker Desktop (running), Git, Ollama (running).
    See docs\INSTALL.md.

    It can be run again: what is already there is checked, not redone.

.PARAMETER From
    The folder move_out.ps1 made (cros.dump, media\, .env, CROS-Agent.zip,
    move.json). Without it, an existing .env is required and CROS starts
    with an empty database.

.PARAMETER ResetData
    Empty this PC's CROS database and restore the dump over it. Only for a
    restore that stopped halfway; never needed the first time.

.PARAMETER SkipBuild
    Use the images already built on this PC.

.EXAMPLE
    .\scripts\install.ps1 -From E:\CROS-move
#>
param(
    [string]$From,
    [switch]$ResetData,
    [switch]$SkipBuild
)

# 'Continue', not 'Stop': under 5.1, a native command's stderr becomes an
# error record as soon as the output is redirected, and docker compose
# writes its progress there - 'Stop' killed the first run on the line
# "Container cros-worker-1 Stopping". Every native call is checked on
# $LASTEXITCODE instead, and the cmdlets that matter carry -ErrorAction Stop.
$ErrorActionPreference = 'Continue'
$repo = Split-Path $PSScriptRoot -Parent
Set-Location $repo

function Write-Step([string]$Message) { Write-Host "==> $Message" -ForegroundColor Cyan }
function Write-Ok([string]$Message) { Write-Host "    OK  $Message" -ForegroundColor Green }
function Stop-WithError([string]$Message) {
    Write-Host ""
    Write-Host "ECHEC : $Message" -ForegroundColor Red
    exit 1
}
function Assert-Native([string]$What) {
    if ($LASTEXITCODE -ne 0) { Stop-WithError "$What (code $LASTEXITCODE)" }
}
function Invoke-Sql([string]$Sql) {
    # Through stdin: Windows PowerShell 5.1 strips the double quotes out of a
    # native argument, so a query never travels inside one.
    $out = $Sql | docker compose exec -T postgres sh -c 'psql -U $POSTGRES_USER -d $POSTGRES_DB -tA -v ON_ERROR_STOP=1'
    Assert-Native "la requete '$Sql'"
    return ($out | Out-String).Trim()
}
function Get-Setting([string]$Name) {
    foreach ($line in [IO.File]::ReadAllLines((Join-Path $repo '.env'))) {
        if ($line -match "^\s*$([regex]::Escape($Name))\s*=(.*)$") { return $Matches[1].Trim().Trim('"') }
    }
    return $null
}
function Set-Setting([string]$Name, [string]$Value) {
    # UTF-8 without a BOM: a BOM glued to the first key makes compose read a
    # variable nobody declared.
    $path = Join-Path $repo '.env'
    $lines = [Collections.Generic.List[string]]([IO.File]::ReadAllLines($path))
    $found = $false
    for ($i = 0; $i -lt $lines.Count; $i++) {
        if ($lines[$i] -match "^\s*$([regex]::Escape($Name))\s*=") { $lines[$i] = "$Name=$Value"; $found = $true }
    }
    if (-not $found) { $lines.Add("$Name=$Value") }
    [IO.File]::WriteAllLines($path, $lines, (New-Object Text.UTF8Encoding($false)))
}

$manifest = $null
if ($From) {
    if (-not (Test-Path $From)) { Stop-WithError "le dossier $From n'existe pas." }
    $From = (Resolve-Path $From -ErrorAction Stop).Path
    $manifestPath = Join-Path $From 'move.json'
    if (-not (Test-Path $manifestPath)) { Stop-WithError "$From n'a pas de move.json : ce n'est pas un dossier fait par move_out.ps1." }
    $manifest = Get-Content -Raw $manifestPath -ErrorAction Stop | ConvertFrom-Json -ErrorAction Stop
    Write-Host "Dossier de demenagement du $($manifest.made_at) : $($manifest.campaigns) campagnes, $($manifest.objects) fichiers."
}
$fromForDocker = if ($From) { $From -replace '\\', '/' } else { $null }

# =============================================================================
Write-Step "1. Ce qu'il faut avant : Docker, Ollama, les reglages"
# =============================================================================

if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    Stop-WithError "Docker n'est pas installe. Installe Docker Desktop : https://www.docker.com/products/docker-desktop/"
}
docker info --format '{{.ServerVersion}}' > $null
if ($LASTEXITCODE -ne 0) { Stop-WithError "Docker est installe mais ne tourne pas. Lance Docker Desktop, attends qu'il dise 'running', puis relance ce script." }
docker compose version > $null
Assert-Native "docker compose (il faut Docker Desktop recent)"
Write-Ok "Docker tourne"

if (-not (Test-Path '.env')) {
    if (-not $From) { Stop-WithError "pas de .env ici. Donne -From <dossier de demenagement>, qui en contient un." }
    Copy-Item (Join-Path $From '.env') '.env' -ErrorAction Stop
    Write-Ok ".env copie depuis $From"
} else {
    Write-Ok ".env deja la (garde)"
}

# The backups go to a folder that exists on THIS PC; the old PC's path rarely does.
$backups = Get-Setting 'CROS_BACKUP_PATH'
if (-not $backups -or -not (Test-Path $backups)) {
    $base = if ($env:OneDrive -and (Test-Path $env:OneDrive)) { $env:OneDrive } else { $env:USERPROFILE }
    $backups = (Join-Path $base 'cros-backups') -replace '\\', '/'
    New-Item -ItemType Directory -Force $backups -ErrorAction Stop | Out-Null
    Set-Setting 'CROS_BACKUP_PATH' $backups
    Write-Ok "sauvegardes quotidiennes dans $backups"
} else {
    Write-Ok "sauvegardes quotidiennes dans $backups"
}

# A container reaches the PC's Ollama by host.docker.internal, never localhost.
$ollamaUrl = Get-Setting 'CROS_OLLAMA_BASE_URL'
if (-not $ollamaUrl -or $ollamaUrl -match '//(localhost|127\.0\.0\.1)[:/]') {
    Set-Setting 'CROS_OLLAMA_BASE_URL' 'http://host.docker.internal:11434'
}
$model = Get-Setting 'CROS_OLLAMA_MODEL'
if (-not $model) { Stop-WithError "CROS_OLLAMA_MODEL est vide dans .env." }
try {
    $tags = Invoke-RestMethod -Uri 'http://127.0.0.1:11434/api/tags' -TimeoutSec 10 -ErrorAction Stop
} catch {
    Stop-WithError "Ollama ne repond pas sur ce PC. Installe-le (https://ollama.com/download), lance-le, puis relance ce script."
}
$names = @($tags.models | ForEach-Object { $_.name })
if ($names -notcontains $model -and $names -notcontains "${model}:latest") {
    if (-not (Get-Command ollama -ErrorAction SilentlyContinue)) {
        Stop-WithError "le modele $model manque. Dans un terminal : ollama pull $model"
    }
    Write-Host "    telechargement du modele $model (plusieurs Go, une seule fois)..."
    ollama pull $model
    Assert-Native "ollama pull $model"
}
Write-Ok "Ollama repond, modele $model present"

if ($From -and (Test-Path (Join-Path $From 'CROS-Agent.zip'))) {
    New-Item -ItemType Directory -Force 'dist' -ErrorAction Stop | Out-Null
    Copy-Item (Join-Path $From 'CROS-Agent.zip') 'dist\CROS-Agent.zip' -Force -ErrorAction Stop
    Write-Ok "CROS-Agent.zip en place (page PCs)"
}

$busy = Get-NetTCPConnection -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue
if ($busy) {
    $owner = @(docker compose ps --status running --services) -contains 'api'
    if (-not $owner) { Stop-WithError "le port 8000 est deja pris par un autre programme sur ce PC." }
}

# =============================================================================
Write-Step "2. Construction (la premiere fois : 15 a 40 minutes selon internet)"
# =============================================================================

if ($SkipBuild) {
    Write-Ok "construction sautee (-SkipBuild)"
} else {
    docker compose build
    Assert-Native 'docker compose build'
    Write-Ok "images construites"
}

# =============================================================================
Write-Step "3. Base, file d'attente et stockage"
# =============================================================================

docker compose up -d --wait postgres redis minio
Assert-Native 'docker compose up postgres redis minio'
docker compose run --rm --no-deps minio-init
Assert-Native 'creation du bucket'
Write-Ok "base, Redis et MinIO prets"

# =============================================================================
Write-Step "4. Donnees de l'ancien PC"
# =============================================================================

if ($From -and (Test-Path (Join-Path $From 'cros.dump'))) {
    # The site and the workers must not be running: a restore under a running
    # migration, or a worker writing into half a database, is how a restore
    # ends up looking fine and being wrong.
    docker compose stop api worker worker-remote beat backup backup-media
    Assert-Native 'arret avant restauration'

    if ($ResetData) {
        docker compose exec -T postgres sh -c 'dropdb -U $POSTGRES_USER --if-exists $POSTGRES_DB && createdb -U $POSTGRES_USER $POSTGRES_DB'
        Assert-Native 'remise a zero de la base'
        Write-Ok "base videe (-ResetData)"
    }
    $tables = [int](Invoke-Sql 'select count(*) from pg_stat_user_tables;')
    if ($tables -eq 0) {
        docker compose run --rm --no-deps -v "${fromForDocker}:/move:ro" --entrypoint sh backup -c 'pg_restore --dbname=$PGDATABASE --no-owner --no-privileges --exit-on-error /move/cros.dump'
        Assert-Native 'restauration de la base'
    }
    # Fewer is a restore that stopped; more is discovery having run since.
    $campaigns = [int](Invoke-Sql 'select count(*) from campaigns;')
    if ($campaigns -lt [int]$manifest.campaigns) {
        Stop-WithError "la base a $campaigns campagnes, le dossier en annonce $($manifest.campaigns). Si une restauration s'est arretee au milieu : relance avec -ResetData."
    }
    Write-Ok "base restauree : $campaigns campagnes"

    $media = Join-Path $From 'media'
    if (Test-Path $media) {
        $counted = docker compose run --rm --no-deps -v "${fromForDocker}/media:/move/media:ro" --entrypoint sh backup-media -c 'mc alias set cros $CROS_S3_ENDPOINT $MINIO_ROOT_USER $MINIO_ROOT_PASSWORD > /dev/null && mc mirror --quiet /move/media cros/$CROS_S3_BUCKET > /dev/null && mc ls --recursive cros/$CROS_S3_BUCKET | wc -l'
        Assert-Native 'copie des videos dans le stockage'
        $objects = [int]($counted | Select-Object -Last 1)
        if ($objects -lt [int]$manifest.objects) {
            Stop-WithError "le stockage a $objects fichiers, le dossier en annonce $($manifest.objects)."
        }
        Write-Ok "videos et clips : $objects fichiers"
    }
} elseif ($From) {
    Write-Host "    (pas de cros.dump dans $From : base vide)" -ForegroundColor Yellow
}

# The transcription weights, so the first video does not wait on a download
# from Hugging Face (it stalled at 670 MB on the rehearsal). Replaced only
# when what is there is missing or half-downloaded.
if ($From -and (Test-Path (Join-Path $From 'whisper-models.tar'))) {
    docker compose stop worker worker-remote
    Assert-Native 'arret du worker avant le modele'
    $placed = docker compose run --rm --no-deps -v "${fromForDocker}:/move:ro" --entrypoint sh worker -c 'if [ -d /var/lib/cros-models/hub ] && ! find /var/lib/cros-models/hub -name \*.incomplete | grep -q . ; then echo kept; else rm -rf /var/lib/cros-models/hub && tar -xf /move/whisper-models.tar -C /var/lib/cros-models && echo placed; fi'
    Assert-Native 'mise en place du modele de transcription'
    Write-Ok ("modele de transcription en place" + $(if (@($placed) -contains 'kept') { ' (deja la)' } else { ' (copie, rien a telecharger)' }))
}

# =============================================================================
Write-Step "5. Demarrage de CROS"
# =============================================================================

docker compose up -d
Assert-Native 'docker compose up'

$healthy = $false
for ($i = 0; $i -lt 60; $i++) {
    try {
        $r = Invoke-WebRequest -UseBasicParsing -Uri 'http://127.0.0.1:8000/health' -TimeoutSec 5 -ErrorAction Stop
        if ($r.StatusCode -eq 200) { $healthy = $true; break }
    } catch { }
    Start-Sleep -Seconds 3
}
if (-not $healthy) { Stop-WithError "le site ne repond pas sur http://127.0.0.1:8000 apres 3 minutes. Regarde : docker compose logs api" }
Write-Ok "le site repond : http://127.0.0.1:8000"

# =============================================================================
Write-Step "6. Verifications"
# =============================================================================

$current = (docker compose exec -T api alembic current) | Out-String
Assert-Native 'alembic current'
if ($current -notmatch '\(head\)') { Stop-WithError "la base n'est pas a la derniere migration : $current" }
Write-Ok "base a la derniere migration"

$pong = $false
for ($i = 0; $i -lt 20; $i++) {
    $ping = (docker compose exec -T worker celery -A cros.infrastructure.workers.celery_app inspect ping --timeout 10) | Out-String
    if ($ping -match 'pong') { $pong = $true; break }
    Start-Sleep -Seconds 3
}
if (-not $pong) { Stop-WithError "le worker ne repond pas. Regarde : docker compose logs worker" }
Write-Ok "le worker (decoupage, montage) repond"

# From inside the worker, the way the gates and the judge actually call it.
# The program goes in on stdin, like the SQL above.
$probe = @'
import json, urllib.request
from cros.core.config import get_settings
s = get_settings()
tags = json.load(urllib.request.urlopen(s.ollama_base_url.rstrip("/") + "/api/tags", timeout=15))
names = [m["name"] for m in tags["models"]]
print(s.ollama_model in names or s.ollama_model + ":latest" in names)
'@
# Retried like the worker's ping: the rehearsal on 2026-11-30 timed out on the
# very first call after the containers started, then answered in 0.1-2 s every
# time after. Only a failure that lasts is a failure.
$reached = $false
for ($i = 0; $i -lt 10; $i++) {
    $seen = ($probe | docker compose exec -T worker python -) | Out-String
    if ($LASTEXITCODE -eq 0 -and $seen.Trim() -eq 'True') { $reached = $true; break }
    Start-Sleep -Seconds 5
}
if (-not $reached) {
    Stop-WithError "le worker n'atteint pas Ollama ($ollamaUrl) ou n'y voit pas $model. Ollama doit tourner sur ce PC."
}
Write-Ok "le worker atteint Ollama et voit $model"

$people = [int](Invoke-Sql 'select count(*) from users;')
if ($manifest) {
    $campaigns = [int](Invoke-Sql 'select count(*) from campaigns;')
    Write-Ok "$campaigns campagnes, $people comptes"
}

Write-Host ""
Write-Host "CROS est installe et repond : http://127.0.0.1:8000" -ForegroundColor Green
if ($people -eq 0) {
    Write-Host "Aucun compte encore. Cree le tien :" -ForegroundColor Yellow
    Write-Host "  docker compose exec api python -m cros.cli.users --add <ton email> --role admin"
} else {
    Write-Host "Connecte-toi avec ton email et ton mot de passe habituels."
}
Write-Host "Pour ton ami (internet) : docker compose --profile public up -d tunnel"
Write-Host "  puis l'adresse https://...trycloudflare.com dans : docker compose logs tunnel"
