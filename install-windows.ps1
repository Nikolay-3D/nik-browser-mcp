$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$VenvPython = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
$BrowserRuntime = Join-Path $ProjectRoot "browser-runtime"

Write-Host "[1/5] Checking Python..."
$PyLauncher = Get-Command py -ErrorAction SilentlyContinue
if (-not $PyLauncher) {
    throw "Python launcher 'py' was not found. Install Python 3.10+ and enable Add Python to PATH."
}

Write-Host "[2/5] Creating isolated .venv..."
if (-not (Test-Path -LiteralPath $VenvPython)) {
    & py -3.10 -m venv (Join-Path $ProjectRoot ".venv")
    if ($LASTEXITCODE -ne 0) {
        & py -3 -m venv (Join-Path $ProjectRoot ".venv")
    }
}
if (-not (Test-Path -LiteralPath $VenvPython)) {
    throw "Could not create .venv with Python 3.10+."
}

Write-Host "[3/5] Installing Python dependencies..."
& $VenvPython -m pip install --upgrade pip
if ($LASTEXITCODE -ne 0) { throw "pip upgrade failed." }
& $VenvPython -m pip install -r (Join-Path $ProjectRoot "requirements.txt")
if ($LASTEXITCODE -ne 0) { throw "Dependency installation failed." }

Write-Host "[4/5] Installing private Chromium..."
$env:PLAYWRIGHT_BROWSERS_PATH = $BrowserRuntime
Push-Location $ProjectRoot
try {
    & $VenvPython -c "import server; print(server.browser_install_runtime('INSTALL_BROWSER'))"
    if ($LASTEXITCODE -ne 0) { throw "Private Chromium installation failed." }

    Write-Host "[5/5] Running tests and MCP handshake..."
    & $VenvPython -m unittest discover -s tests -v
    if ($LASTEXITCODE -ne 0) { throw "Unit tests failed." }
    & $VenvPython smoke_test.py
    if ($LASTEXITCODE -ne 0) { throw "MCP handshake failed." }
}
finally {
    Pop-Location
}

$EscapedRoot = $ProjectRoot.Replace("\", "\\")
$UserRoot = $env:USERPROFILE.Replace("\", "\\")

Write-Host ""
Write-Host "Installation completed." -ForegroundColor Green
Write-Host "Add the following server to LM Studio mcp.json:"
Write-Host @"
"Nik-Browser": {
  "command": "$EscapedRoot\\.venv\\Scripts\\python.exe",
  "args": ["$EscapedRoot\\run_server.py"],
  "env": {
    "MCP_BROWSER_CDP_URL": "http://127.0.0.1:9333",
    "MCP_BROWSER_ALLOWED_ROOTS": "$UserRoot\\Desktop;$UserRoot\\Documents;$UserRoot\\Downloads",
    "PYTHONUTF8": "1"
  }
}
"@
