# Publishes the phone app's screens to the permanent Vercel address (hizb-editing-app.vercel.app).
# The editing itself stays on this laptop; only the app shell and the "where is the laptop" API go to Vercel.
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
foreach ($f in 'index.html', 'manifest.webmanifest', 'icon.png', 'sw.js') { Copy-Item "app\static\$f" "vercel-app\$f" -Force }
Push-Location vercel-app
try { vercel deploy --prod --yes } finally { Pop-Location }
