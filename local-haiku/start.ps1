# Starts the local Haiku test version: API on :8787, frontend on :3001.
# The deployed Nova Pro app is not touched. Stop by closing the two windows.
$here = $PSScriptRoot
$api  = "http://localhost:8787"

Start-Process powershell -WorkingDirectory $here -ArgumentList '-NoExit', '-Command', "python server.py"

# VITE_API_ENDPOINT from the environment overrides frontend/.env for this
# dev server only; no file in frontend/ is changed.
Start-Process powershell -WorkingDirectory (Join-Path $here '..\frontend') -ArgumentList '-NoExit', '-Command', "`$env:VITE_API_ENDPOINT='$api'; npx vite --port 3001 --strictPort"

Write-Host "Haiku API : $api"
Write-Host "Haiku UI  : http://localhost:3001"
