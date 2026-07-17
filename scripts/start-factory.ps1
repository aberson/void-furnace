<#
.SYNOPSIS
    One-click startup for the void_furnace factory.

.DESCRIPTION
    Wakes WSL, brings up the void_furnace.timer + void_furnace_ui.service
    systemd units, opens the operator UI in the default browser, and then
    holds a journalctl tail open. The tail doubles as a WSL-idle keep-alive
    (issue #32) — closing this window lets WSL go idle and shuts the
    factory back down after ~30-60s.

    Intended for use behind a desktop shortcut. Run from a Windows
    PowerShell session (not from inside WSL).

.PARAMETER Distro
    WSL distro name. Default: Ubuntu.

.PARAMETER UiUrl
    URL to open in the default browser. Default: http://localhost:8502.

.PARAMETER SkipBrowser
    Skip the browser launch (handy if you already have it open).

.EXAMPLE
    .\start-factory.ps1
#>
#Requires -Version 5.1
[CmdletBinding()]
param(
    [string]$Distro = "Ubuntu",
    [string]$UiUrl = "http://localhost:8502",
    [switch]$SkipBrowser
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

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

Write-Host ""
Write-Host "=== void_furnace factory startup ===" -ForegroundColor White
Write-Host ("Started: {0}" -f (Get-Date).ToString("yyyy-MM-dd HH:mm:ss zzz"))
Write-Host ""

# --- 1. Wake WSL ------------------------------------------------------
Write-Step 1 5 "Waking WSL distro '$Distro'"
$wakeOutput = & wsl.exe -d $Distro -- bash -c "uname -n" 2>&1
if ($LASTEXITCODE -ne 0) {
    Write-FailLine "Could not start WSL: $wakeOutput"
    Write-Host ""
    Write-Host "Press any key to exit..."
    [Console]::ReadKey($true) | Out-Null
    exit 1
}
Write-OK ("WSL up (hostname: {0})" -f $wakeOutput.Trim())

# --- 2. Bring up the factory tick timer -------------------------------
Write-Step 2 5 "Enabling void_furnace.timer (factory tick scheduler)"
& wsl.exe -d $Distro -u root -- systemctl enable --now void_furnace.timer | Out-Null
$timerStatus = & wsl.exe -d $Distro -u root -- systemctl is-active void_furnace.timer
if ($timerStatus.Trim() -eq "active") {
    $nextTickLine = (& wsl.exe -d $Distro -u root -- systemctl list-timers void_furnace.timer --no-pager) -split "`n" | Select-String "void_furnace.timer"
    if ($nextTickLine) {
        Write-OK ("active -- {0}" -f ($nextTickLine.Line.Trim() -replace '\s+', ' '))
    } else {
        Write-OK "active (waiting for next tick)"
    }
} else {
    Write-WarnLine "timer state: $timerStatus"
}

# --- 3. Bring up the operator UI service ------------------------------
Write-Step 3 5 "Enabling void_furnace_ui.service (Streamlit operator UI)"
& wsl.exe -d $Distro -u root -- systemctl enable --now void_furnace_ui.service | Out-Null
$uiStatus = & wsl.exe -d $Distro -u root -- systemctl is-active void_furnace_ui.service
if ($uiStatus.Trim() -eq "active") {
    Write-OK ("active -- {0}" -f $UiUrl)
} else {
    Write-WarnLine "UI service state: $uiStatus (page may not load yet)"
}

# --- 4. Open the UI in the browser ------------------------------------
Write-Step 4 5 "Opening UI in default browser"
if ($SkipBrowser) {
    Write-OK "skipped (--SkipBrowser)"
} else {
    try {
        Start-Process $UiUrl
        Write-OK $UiUrl
    } catch {
        Write-WarnLine "Could not auto-open browser: $($_.Exception.Message)"
        Write-Host ("      Open this manually: {0}" -f $UiUrl)
    }
}

# --- 5. Hold WSL alive via live log tail ------------------------------
Write-Step 5 5 "Tailing void_furnace.service journal (keeps WSL alive)"
Write-Host ""
Write-Host "=== Live factory log -- CLOSE THIS WINDOW TO SHUT THE FACTORY DOWN ===" -ForegroundColor Yellow
Write-Host "(Ctrl-C also exits the tail; WSL will idle-shutdown ~30-60s after.)"
Write-Host ""

# Hand control to journalctl. This call blocks until the user closes
# the window or hits Ctrl-C. Stays in the foreground so WSL stays warm.
& wsl.exe -d $Distro -u root -- journalctl -fu void_furnace.service

# If the tail exits cleanly (Ctrl-C), give the operator a chance to read
# the screen before the window closes.
Write-Host ""
Write-Host "Log tail exited. WSL will shut down idle in ~30-60s." -ForegroundColor Yellow
Write-Host "Press any key to close this window..."
[Console]::ReadKey($true) | Out-Null
