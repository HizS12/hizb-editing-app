# Starts the phone app server and keeps it running: if it ever stops, it's restarted after 5 s.
# Everything it prints also goes to work\server.log, so a crash can be diagnosed afterwards.
Set-Location $PSScriptRoot
try { $Host.UI.RawUI.WindowTitle = 'UGC Editor - phone app (keep this window open)' } catch {}
New-Item -ItemType Directory -Force work | Out-Null
# Long-lived Claude login for unattended use (create with: claude setup-token, save the token in this file).
if (Test-Path app\claude_token.txt) { $env:CLAUDE_CODE_OAUTH_TOKEN = (Get-Content app\claude_token.txt -Raw).Trim() }
while ($true) {
    if (Get-NetTCPConnection -LocalPort 8765 -State Listen -ErrorAction SilentlyContinue) {
        "already running - nothing to do" | Out-File -Append -Encoding utf8 work\server.log
        break
    }
    "`n===== started $(Get-Date -Format s) =====" | Out-File -Append -Encoding utf8 work\server.log
    Get-Process cloudflared -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
    .\.venv\Scripts\python.exe -u app\server.py *>> work\server.log
    "===== exited $(Get-Date -Format s) code $LASTEXITCODE - restarting in 5 s =====" | Out-File -Append -Encoding utf8 work\server.log
    Start-Sleep 5
}
