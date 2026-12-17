$ErrorActionPreference = "Stop"

$ProjectRoot = Resolve-Path (Join-Path $PSScriptRoot "..")
$Python = Join-Path $ProjectRoot "venv\Scripts\python.exe"
if (!(Test-Path $Python)) {
  $Python = "python"
}

Push-Location $ProjectRoot
try {
  & $Python -m PyInstaller `
    --name backend `
    --onedir `
    --clean `
    --noconfirm `
    --add-data "templates;templates" `
    --add-data "static;static" `
    run_backend.py

  if (Test-Path "build\backend") {
    Remove-Item -Recurse -Force "build\backend"
  }
  New-Item -ItemType Directory -Force "build" | Out-Null
  Copy-Item -Recurse -Force "dist\backend" "build\backend"
  Write-Host "Backend build copied to build\backend"
} finally {
  Pop-Location
}
