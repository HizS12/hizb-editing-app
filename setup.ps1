# One-time setup: Python venv with faster-whisper (+CUDA libs) and a bundled ffmpeg build.
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot

if (-not (Test-Path .venv)) { python -m venv .venv }
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

$bin = Join-Path $PSScriptRoot 'tools\bin'
if (-not (Test-Path (Join-Path $bin 'ffmpeg.exe'))) {
    New-Item -ItemType Directory -Force $bin | Out-Null
    # gyan.dev's official Windows builds, mirrored on GitHub releases
    $rel = Invoke-RestMethod 'https://api.github.com/repos/GyanD/codexffmpeg/releases/latest'
    $asset = $rel.assets | Where-Object { $_.name -like '*essentials_build.zip' } | Select-Object -First 1
    $zip = Join-Path $env:TEMP 'ffmpeg-ess.zip'
    $dir = Join-Path $env:TEMP 'ffmpeg-ess'
    Invoke-WebRequest $asset.browser_download_url -OutFile $zip
    Remove-Item -Recurse -Force $dir -ErrorAction SilentlyContinue
    Expand-Archive $zip $dir
    foreach ($exe in 'ffmpeg.exe', 'ffprobe.exe') {
        Copy-Item (Get-ChildItem $dir -Recurse -Filter $exe | Select-Object -First 1).FullName $bin
    }
}

foreach ($d in 'inbox', 'out', 'work', 'assets\music') { New-Item -ItemType Directory -Force $d | Out-Null }
Write-Host 'Setup complete. Drop clips in inbox\ and run /ugc-edit in Claude Code.'
