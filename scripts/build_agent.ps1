<#
.SYNOPSIS
    Build CROS-Agent: the program a maker downloads from his PCs page.

.DESCRIPTION
    Makes dist\CROS-Agent.zip: CROS-Agent.exe and its libraries, FFmpeg and
    ffprobe, the face model and a font, in one folder a friend unzips and
    starts. Nothing in it can reach the database or decide anything
    (tests\unit\test_agent_boundary.py, and the excludes in agent\cros-agent.spec).

    Steps:
      1. a build venv in .agent-build, with the agent's extras and PyInstaller;
      2. FFmpeg: the static build already on this PC (winget's Gyan.FFmpeg), or
         -FfmpegBin <folder holding ffmpeg.exe and ffprobe.exe>, or a pinned
         release zip downloaded once into .agent-build\ffmpeg;
      3. PyInstaller, then the tools copied beside the .exe;
      4. the folder zipped to dist\CROS-Agent.zip, which the dashboard serves.

    The transcription model is not in the zip: faster-whisper downloads it on
    the first transcription, into the friend's own cache, for free.

.EXAMPLE
    .\scripts\build_agent.ps1
#>
param(
    [string]$FfmpegBin = ""
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

$Build = Join-Path $Root ".agent-build"
$Venv = Join-Path $Build "venv"
$Python = Join-Path $Venv "Scripts\python.exe"
$Dist = Join-Path $Root "dist"
$Folder = Join-Path $Dist "CROS-Agent"
$Zip = Join-Path $Dist "CROS-Agent.zip"
#: Used only when this PC has no FFmpeg build to copy.
$FfmpegZipUrl = "https://github.com/GyanD/codexffmpeg/releases/download/7.1.1/ffmpeg-7.1.1-essentials_build.zip"

function Step($text) { Write-Host "==> $text" -ForegroundColor Cyan }
function Run($exe, [string[]]$arguments) {
    & $exe @arguments
    if ($LASTEXITCODE -ne 0) { throw "$exe $($arguments -join ' ') exited $LASTEXITCODE" }
}

# -- 1. the build venv --------------------------------------------------------
Step "build venv in $Venv"
New-Item -ItemType Directory -Force $Build | Out-Null
if (-not (Test-Path $Python)) {
    Run "uv" @("venv", $Venv, "--python", "3.11")
}
Run "uv" @("pip", "install", "--python", $Python, "-c", "constraints.txt", "-e", ".[transcription,vision]", "pyinstaller>=6.10,<7")

# -- 2. FFmpeg ----------------------------------------------------------------
Step "FFmpeg"
if (-not $FfmpegBin) {
    $found = Get-Command ffmpeg.exe -ErrorAction SilentlyContinue
    if ($found) {
        $target = (Get-Item $found.Source).Target
        $exe = if ($target) { $target } else { $found.Source }
        $FfmpegBin = Split-Path -Parent $exe
    }
}
if (-not $FfmpegBin -or -not (Test-Path (Join-Path $FfmpegBin "ffprobe.exe"))) {
    $cache = Join-Path $Build "ffmpeg"
    $zipFile = Join-Path $cache "ffmpeg.zip"
    New-Item -ItemType Directory -Force $cache | Out-Null
    if (-not (Test-Path $zipFile)) {
        Write-Host "downloading $FfmpegZipUrl"
        Invoke-WebRequest -Uri $FfmpegZipUrl -OutFile $zipFile
    }
    Expand-Archive -Path $zipFile -DestinationPath $cache -Force
    $FfmpegBin = Split-Path -Parent (Get-ChildItem -Path $cache -Recurse -Filter ffprobe.exe | Select-Object -First 1).FullName
}
Write-Host "using FFmpeg from $FfmpegBin"
& (Join-Path $FfmpegBin "ffmpeg.exe") -hide_banner -version | Select-Object -First 1

# -- 3. PyInstaller -----------------------------------------------------------
Step "PyInstaller"
if (Test-Path $Folder) { Remove-Item -Recurse -Force $Folder }
Run $Python @("-m", "PyInstaller", "--noconfirm", "--clean", "--distpath", $Dist, "--workpath", (Join-Path $Build "work"), "agent\cros-agent.spec")

Step "tools beside the exe"
Copy-Item (Join-Path $FfmpegBin "ffmpeg.exe") $Folder
Copy-Item (Join-Path $FfmpegBin "ffprobe.exe") $Folder
New-Item -ItemType Directory -Force (Join-Path $Folder "models") | Out-Null
Copy-Item "models\face_detection_yunet_2023mar.onnx" (Join-Path $Folder "models")
$font = Join-Path $env:WINDIR "Fonts\arialbd.ttf"
if (Test-Path $font) {
    New-Item -ItemType Directory -Force (Join-Path $Folder "fonts") | Out-Null
    Copy-Item $font (Join-Path $Folder "fonts")
}
Copy-Item "docs\FRIEND.md" (Join-Path $Folder "LISEZ-MOI.md") -ErrorAction SilentlyContinue

Step "smoke test"
Run (Join-Path $Folder "CROS-Agent.exe") @("--help")

# -- 4. the zip ---------------------------------------------------------------
Step "zip"
if (Test-Path $Zip) { Remove-Item -Force $Zip }
Compress-Archive -Path $Folder -DestinationPath $Zip -CompressionLevel Optimal
$size = [math]::Round((Get-Item $Zip).Length / 1MB, 1)
Write-Host "built $Zip ($size MB)" -ForegroundColor Green
