<#
.SYNOPSIS
    Pack everything CROS needs on another PC into one folder.

.DESCRIPTION
    Operator decision, 2026-11-30: all of CROS moves to another PC, and this
    one is emptied only after the other one is seen working. This makes the
    folder to carry over (USB drive, external disk, OneDrive...):

        cros.dump         the whole database (campaigns, accounts, logins, clips)
        media\            every object in the bucket (footage, clips, branding)
        .env              the settings and keys - the dump is useless without
                          it, because CROS_CREDENTIAL_ENCRYPTION_KEY decrypts
                          the channel credentials stored in the database
        CROS-Agent.zip    the program a friend downloads from the PCs page
        move.json         what was packed, so the install can check it all arrived

    The app services are stopped first so nothing changes while it is copied,
    and everything is stopped at the end: nothing of CROS keeps running here.
    Nothing is deleted.

    Then, on the other PC:  .\scripts\install.ps1 -From <this folder>
    (docs\INSTALL.md).

.PARAMETER Destination
    The folder to create. It must not exist yet, or be empty.

.EXAMPLE
    .\scripts\move_out.ps1
    .\scripts\move_out.ps1 -Destination E:\CROS-move
#>
param(
    [string]$Destination = (Join-Path $env:USERPROFILE 'CROS-move')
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
function Stop-WithError([string]$Message) {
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

if (-not (Test-Path '.env')) { Stop-WithError "pas de .env dans $repo : rien a emporter." }
if ((Test-Path $Destination) -and (Get-ChildItem -Force $Destination | Select-Object -First 1)) {
    Stop-WithError "$Destination existe deja et n'est pas vide. Choisis un autre -Destination."
}
New-Item -ItemType Directory -Force $Destination -ErrorAction Stop | Out-Null
$dest = (Resolve-Path $Destination -ErrorAction Stop).Path
$destForDocker = $dest -replace '\\', '/'

Write-Step "Arret de ce qui travaille (le site et les workers), pour une copie qui ne bouge pas"
docker compose --profile public stop api worker worker-remote beat tunnel
Assert-Native 'docker compose stop'

Write-Step "Demarrage de la base et du stockage seulement"
docker compose up -d --wait postgres minio
Assert-Native 'docker compose up postgres minio'

$campaigns = [int](Invoke-Sql 'select count(*) from campaigns;')
$tables = [int](Invoke-Sql 'select count(*) from pg_stat_user_tables;')
$people = [int](Invoke-Sql 'select count(*) from users;')
$revision = Invoke-Sql 'select version_num from alembic_version;'
Write-Host "    base : $campaigns campagnes, $people comptes, $tables tables, migration $revision"

Write-Step "Copie de la base -> cros.dump"
docker compose run --rm --no-deps -v "${destForDocker}:/move" --entrypoint sh backup -c 'pg_dump --format=custom --file=/move/cros.dump && pg_restore --list /move/cros.dump > /dev/null'
Assert-Native 'pg_dump'

Write-Step "Copie des videos et des clips -> media\ (plusieurs Go, quelques minutes)"
# The count comes back on stdout, the last line: only /move/media is the
# shared folder, so a file written anywhere else in the container is lost.
$counted = docker compose run --rm --no-deps -v "${destForDocker}/media:/move/media" --entrypoint sh backup-media -c 'mc alias set cros $CROS_S3_ENDPOINT $MINIO_ROOT_USER $MINIO_ROOT_PASSWORD > /dev/null && mc mirror --quiet --overwrite cros/$CROS_S3_BUCKET /move/media > /dev/null && mc ls --recursive cros/$CROS_S3_BUCKET | wc -l'
Assert-Native 'mc mirror'
$objects = [int]($counted | Select-Object -Last 1)
$copied = @(Get-ChildItem -Recurse -File (Join-Path $dest 'media')).Count
if ($copied -ne $objects) { Stop-WithError "le stockage a $objects objets, la copie en a $copied." }

Write-Step "Copie du modele de transcription (1,5 Go que l'autre PC n'aura pas a telecharger)"
# Measured on the rehearsal, 2026-11-30: a fresh install fetched the Whisper
# weights from Hugging Face at the first transcription, the download stalled
# at 670 MB ("connection struggling"), and the first video waited with no
# sign why. A tar, not a folder: the cache is made of symlinks, which a
# Windows folder does not keep. Only a complete cache is packed.
$whisper = docker compose run --rm --no-deps -v "${destForDocker}:/move" --entrypoint sh worker -c 'if [ -d /var/lib/cros-models/hub ] && ! find /var/lib/cros-models/hub -name \*.incomplete | grep -q . ; then tar -cf /move/whisper-models.tar -C /var/lib/cros-models hub && echo packed; else echo absent; fi'
Assert-Native 'copie du modele de transcription'
$hasWhisper = (@($whisper) -contains 'packed')
if (-not $hasWhisper) { Write-Host "    (pas de modele complet ici : l'autre PC le telechargera a la premiere video)" -ForegroundColor Yellow }

Write-Step "Copie des reglages et du programme CROS-Agent"
Copy-Item '.env' (Join-Path $dest '.env') -ErrorAction Stop
$agent = Join-Path $repo 'dist\CROS-Agent.zip'
$hasAgent = Test-Path $agent
if ($hasAgent) { Copy-Item $agent (Join-Path $dest 'CROS-Agent.zip') -ErrorAction Stop }
else { Write-Host "    (pas de dist\CROS-Agent.zip ici : l'installation le construira)" -ForegroundColor Yellow }

$manifest = [ordered]@{
    made_at    = (Get-Date).ToString('s')
    commit     = (git rev-parse HEAD)
    branch     = (git rev-parse --abbrev-ref HEAD)
    campaigns  = $campaigns
    users      = $people
    tables     = $tables
    migration  = $revision
    objects    = $objects
    dump_bytes = (Get-Item (Join-Path $dest 'cros.dump')).Length
    agent      = $hasAgent
    whisper    = $hasWhisper
}
$json = $manifest | ConvertTo-Json
[IO.File]::WriteAllText((Join-Path $dest 'move.json'), $json, (New-Object Text.UTF8Encoding($false)))

Write-Step "Arret de tout CROS sur ce PC (rien n'est supprime)"
docker compose --profile public stop
Assert-Native 'docker compose stop'

$size = '{0:N1}' -f ((Get-ChildItem -Recurse -File $dest | Measure-Object Length -Sum).Sum / 1GB)
Write-Host ""
Write-Host "Pret : $dest ($size Go)" -ForegroundColor Green
Write-Host "  $campaigns campagnes, $people comptes, $objects fichiers video/clip."
Write-Host "  Il contient tes cles (.env) : garde-le pour toi."
Write-Host "  Sur l'autre PC : .\scripts\install.ps1 -From <ce dossier>  (voir docs\INSTALL.md)"
