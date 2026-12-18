$ErrorActionPreference = "Stop"

$ProjectRoot = Resolve-Path (Join-Path $PSScriptRoot "..")
$Python = Join-Path $ProjectRoot "venv\Scripts\python.exe"
if (!(Test-Path $Python)) {
  $Python = "python"
}

Push-Location $ProjectRoot
try {
  $BrowserPlan = & $Python -m playwright install chromium --only-shell --dry-run
  if ($LASTEXITCODE -ne 0) { throw "Could not resolve the Playwright browser directories ($LASTEXITCODE)" }
  $BrowserDirectories = @($BrowserPlan | ForEach-Object {
    if ($_ -match '^\s*Install location:\s*(.+?)\s*$') { $Matches[1] }
  })
  if (!($BrowserDirectories | Where-Object { (Split-Path -Leaf $_) -like 'chromium_headless_shell-*' })) {
    throw "Playwright did not report a headless Chromium installation directory"
  }

  # Reuse the build user's cache and install only the runtime used by Look login.
  $IncompleteBrowsers = $BrowserDirectories | Where-Object {
    !(Test-Path -LiteralPath (Join-Path $_ 'INSTALLATION_COMPLETE') -PathType Leaf)
  }
  if ($IncompleteBrowsers) {
    & $Python -m playwright install chromium --only-shell
    if ($LASTEXITCODE -ne 0) { throw "Playwright browser installation failed ($LASTEXITCODE)" }
  }
  $BrowserData = @($BrowserDirectories | ForEach-Object {
    if (!(Test-Path -LiteralPath (Join-Path $_ 'INSTALLATION_COMPLETE') -PathType Leaf)) {
      throw "Incomplete Playwright runtime directory: $_"
    }
    # Frozen Playwright looks here when PLAYWRIGHT_BROWSERS_PATH is unset.
    '--add-data'
    "$_;playwright/driver/package/.local-browsers/$(Split-Path -Leaf $_)"
  })

  & $Python -m PyInstaller `
    --name backend `
    --onedir `
    --clean `
    --noconfirm `
    --distpath build `
    --workpath build/pyinstaller-work `
    --specpath build `
    --add-data "$(Join-Path $ProjectRoot 'templates');templates" `
    --add-data "$(Join-Path $ProjectRoot 'static');static" `
    @BrowserData `
    (Join-Path $ProjectRoot 'run_backend.py')
  if ($LASTEXITCODE -ne 0) { throw "Backend build failed ($LASTEXITCODE)" }
  Write-Host "Backend and bundled Chromium built in build\backend"
} finally {
  Pop-Location
}
