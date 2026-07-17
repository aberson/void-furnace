<#
.SYNOPSIS
    Keep a WSL distro alive 24/7 as an issue #32 mitigation.

.DESCRIPTION
    WSL 2.6.3 ignores .wslconfig vmIdleTimeout=-1; the host's WSL service
    powers off the distro 30-60s after the last foreground wsl.exe
    session. This script holds the distro open with a backgrounded
    'wsl.exe -d <distro> -- sleep infinity' invocation. Run via Task
    Scheduler at boot.

.PARAMETER Distro
    WSL distro name (default: Ubuntu).

.EXAMPLE
    .\wsl-keepalive.ps1 -Distro Ubuntu

.NOTES
    Phase 1.8 R8a -- pairs with scripts/wsl-keepalive-task.xml + the
    R8b operator install step in documentation/runbook.md.
#>
#Requires -Version 5.1
[CmdletBinding()]
param(
    [string]$Distro = "Ubuntu"
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

# --- Log setup ---------------------------------------------------------
# Logs land in %LOCALAPPDATA%\void_furnace\wsl-keepalive.log. We create
# the directory on first run; subsequent runs just append.
$LogDir = Join-Path $env:LOCALAPPDATA "void_furnace"
$LogPath = Join-Path $LogDir "wsl-keepalive.log"
$PidPath = Join-Path $LogDir "wsl-keepalive.pid"

if (-not (Test-Path -LiteralPath $LogDir)) {
    try {
        New-Item -ItemType Directory -Path $LogDir -Force | Out-Null
    } catch {
        # If we cannot even create the log dir, fall back to writing to
        # stderr and bail. Task Scheduler will capture stderr in the task
        # history.
        [Console]::Error.WriteLine("wsl-keepalive: cannot create log dir '$LogDir': $($_.Exception.Message)")
        exit 1
    }
}

function Write-Log {
    param([string]$Level, [string]$Message)
    $stamp = (Get-Date).ToString("yyyy-MM-ddTHH:mm:sszzz")
    $line = "{0} [{1}] {2}" -f $stamp, $Level, $Message
    try {
        Add-Content -LiteralPath $LogPath -Value $line -Encoding UTF8
    } catch {
        [Console]::Error.WriteLine($line)
    }
}

# --- Double-start guard ------------------------------------------------
# If a previous keepalive PID file exists and that PID is still alive,
# we exit cleanly without spawning a second wsl.exe. This handles the
# Task Scheduler "MultipleInstancesPolicy=IgnoreNew" case as a
# belt-and-suspenders measure (the policy already prevents two task
# instances, but the wsl.exe child outlives the PowerShell host and the
# PID file lets a manual run see it).
if (Test-Path -LiteralPath $PidPath) {
    try {
        $existingPid = [int](Get-Content -LiteralPath $PidPath -ErrorAction Stop)
        $existing = Get-Process -Id $existingPid -ErrorAction Stop
        if ($null -ne $existing) {
            Write-Log "INFO" "Already running PID $existingPid (process: $($existing.ProcessName))"
            exit 0
        }
    } catch {
        # Stale PID file -- the recorded PID is gone (host rebooted, or
        # the process exited). Fall through and start fresh.
        Write-Log "INFO" "Stale PID file (PID $(try { Get-Content -LiteralPath $PidPath -ErrorAction Stop } catch { '?' }) no longer alive); restarting"
    }
}

# --- Start wsl.exe sleep infinity --------------------------------------
# We launch wsl.exe as a child process and capture its PID. The child
# blocks on `sleep infinity` inside the distro; as long as that process
# is alive, WSL keeps the distro running.
#
# We then wait on the child so this script blocks the whole time. Task
# Scheduler restarts the task on failure (RestartOnFailure=true,
# RestartCount=999) which gives us automatic recovery if wsl.exe dies.

$wslExe = Join-Path $env:WINDIR "System32\wsl.exe"
if (-not (Test-Path -LiteralPath $wslExe)) {
    Write-Log "ERROR" "wsl.exe not found at '$wslExe'"
    exit 1
}

try {
    $proc = Start-Process `
        -FilePath $wslExe `
        -ArgumentList @("-d", $Distro, "--", "sleep", "infinity") `
        -WindowStyle Hidden `
        -PassThru `
        -ErrorAction Stop
} catch {
    Write-Log "ERROR" "Failed to start wsl.exe -d $Distro -- sleep infinity: $($_.Exception.Message)"
    exit 1
}

if ($null -eq $proc -or $null -eq $proc.Id) {
    Write-Log "ERROR" "Start-Process returned no PID for wsl.exe -d $Distro"
    exit 1
}

# Record PID for the next invocation's double-start guard.
try {
    Set-Content -LiteralPath $PidPath -Value $proc.Id -Encoding ASCII
} catch {
    Write-Log "WARN" "Could not write PID file '$PidPath': $($_.Exception.Message)"
}

$startStamp = (Get-Date).ToString("yyyy-MM-ddTHH:mm:sszzz")
Write-Log "INFO" "Started at $startStamp (distro=$Distro, wsl.exe PID=$($proc.Id))"

# Block until the child exits. If wsl.exe dies (distro restart, etc.),
# this script exits non-zero and Task Scheduler restarts it.
try {
    Wait-Process -Id $proc.Id -ErrorAction Stop
    $exit = $proc.ExitCode
    Write-Log "WARN" "wsl.exe PID $($proc.Id) exited with code $exit"
    # Remove stale PID file so the next invocation does not see a ghost.
    try { Remove-Item -LiteralPath $PidPath -ErrorAction Stop } catch {}
    exit ($exit -as [int])
} catch {
    Write-Log "ERROR" "Wait-Process failed for PID $($proc.Id): $($_.Exception.Message)"
    try { Remove-Item -LiteralPath $PidPath -ErrorAction Stop } catch {}
    exit 1
}
