<#
.SYNOPSIS
    One-click startup for the operator-launcher Streamlit app.

.DESCRIPTION
    Boots a local Streamlit server on port 8503 that renders a grid of
    operator commands from catalog.yaml. Each card spawns a fresh
    PowerShell window via Start-Process. The existing operator UI on
    8502 is unaffected; both can be open at once.

    Intended for use behind a desktop shortcut. Run from a Windows
    PowerShell session (not from inside WSL). Closing this window kills
    the Streamlit server.

.PARAMETER Port
    Local port to bind. Default: 8503.

.PARAMETER UiUrl
    URL to open in the default browser. Default: derived from -Port.

.PARAMETER SkipBrowser
    Skip the browser launch (handy if you already have the tab open).

.EXAMPLE
    .\run-launcher.ps1

.EXAMPLE
    .\run-launcher.ps1 -Port 8510 -SkipBrowser
#>
#Requires -Version 5.1
[CmdletBinding()]
param(
    [int]$Port = 8503,
    [string]$UiUrl = "",
    [switch]$SkipBrowser
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

if (-not $UiUrl) {
    $UiUrl = "http://localhost:$Port"
}

function Write-Step {
    param([int]$N, [int]$Of, [string]$Msg)
    Write-Host ("[{0}/{1}] {2}" -f $N, $Of, $Msg) -ForegroundColor Cyan
}

function Write-OK {
    param([string]$Msg)
    Write-Host ("      OK -- {0}" -f $Msg) -ForegroundColor Green
}

function Write-WarnLine {
    param([string]$Msg)
    Write-Host ("      WARN -- {0}" -f $Msg) -ForegroundColor Yellow
}

function Write-FailLine {
    param([string]$Msg)
    Write-Host ("      FAIL -- {0}" -f $Msg) -ForegroundColor Red
}

function Wait-ThenExit {
    param([int]$Code)
    Write-Host ""
    Write-Host "Press any key to close this window..."
    [Console]::ReadKey($true) | Out-Null
    exit $Code
}

Write-Host ""
Write-Host "=== operator-launcher startup ===" -ForegroundColor White
Write-Host ("Started: {0}" -f (Get-Date).ToString("yyyy-MM-dd HH:mm:ss zzz"))
Write-Host ""

# --- 1. Resolve paths -------------------------------------------------
Write-Step 1 4 "Resolving paths"
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RepoRoot = Split-Path -Parent $ScriptDir
$CatalogPath = Join-Path $ScriptDir "catalog.yaml"
$AppPath = Join-Path $RepoRoot "src\void_furnace_launcher\app.py"

if (-not (Test-Path $AppPath)) {
    Write-FailLine "app.py not found at $AppPath"
    Wait-ThenExit 1
}
if (Test-Path $CatalogPath) {
    Write-OK ("repo root: {0}" -f $RepoRoot)
} else {
    Write-WarnLine "catalog.yaml not found at $CatalogPath -- launcher will show an empty grid"
}

# --- 2. Verify uv is on PATH ------------------------------------------
Write-Step 2 4 "Checking for uv"
$uv = Get-Command uv -ErrorAction SilentlyContinue
if (-not $uv) {
    Write-FailLine "uv not found on PATH. Install: https://docs.astral.sh/uv/"
    Wait-ThenExit 1
}
Write-OK ("uv at {0}" -f $uv.Source)

# --- 3. Queue the browser open ----------------------------------------
Write-Step 3 4 "Opening browser at $UiUrl"
if ($SkipBrowser) {
    Write-OK "skipped (-SkipBrowser)"
} else {
    # Defer ~3s so Streamlit has time to bind the port before the browser
    # hits it (otherwise the first request returns "connection refused").
    Start-Job -ScriptBlock {
        param($Url)
        Start-Sleep -Seconds 3
        Start-Process $Url
    } -ArgumentList $UiUrl | Out-Null
    Write-OK "queued (3s delay so server has time to bind)"
}

# --- 4. Hand control to Streamlit -------------------------------------
Write-Step 4 4 "Starting Streamlit"
Write-Host ""
Write-Host "=== operator-launcher on $UiUrl -- CLOSE THIS WINDOW TO SHUT IT DOWN ===" -ForegroundColor Yellow
Write-Host "(Ctrl-C also exits.)"
Write-Host ""

Set-Location $RepoRoot

# `--server.headless true` suppresses Streamlit's own auto-browser-open
# and the welcome splash; we open the browser ourselves above.
& uv run --extra ui streamlit run $AppPath `
    --server.port $Port `
    --server.headless true `
    --browser.gatherUsageStats false

# If Streamlit exits cleanly (Ctrl-C), give the operator a chance to read
# the screen before the window closes.
Write-Host ""
Write-Host "Streamlit exited." -ForegroundColor Yellow
Wait-ThenExit 0
