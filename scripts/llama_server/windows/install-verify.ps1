<#
.SYNOPSIS
    Install + verify the native-Windows llama.cpp inference runtime for
    void_furnace's open loop (Phase CV Step 12, the A1 migration).

.DESCRIPTION
    Moves inference OFF WSL2 onto native Windows so it never pays a VM-recycle
    model reload, a from-source CUDA build, or 12 GB-vmmem contention. A1's
    value is RELIABILITY, not RAM. The factory itself stays in WSL2; only
    inference moves.

    What this does (each step is a no-op in dry-run):
      1. Download the PINNED llama.cpp Windows CUDA 12.4 release (llama +
         cudart zips) and extract them next to each other.
      2. Install llama-swap (winget; GitHub-release zip fallback).
      3. Verify the coder-30b GGUF lives on local NTFS (rejects \\wsl$ paths).
      4. Render llama-swap-windows.yaml (substitute the exe + GGUF paths).
      5. Register the boot scheduled task from llama-swap-task.xml.
      6. VERIFY: probe http://127.0.0.1:8080/props AND run ONE --jinja
         structured tool_calls round-trip. A build that lost --jinja (or the
         wrong chat template) leaks the tool call as text instead of emitting
         structured `tool_calls` -- this gate makes that visible so a bad
         Windows build cannot masquerade as a convergence regression (plan D5).

    DEFAULT-SAFE: with no flags the script runs in DRY-RUN / plan mode -- it
    prints every action, download URL, and probe target WITHOUT downloading,
    installing, registering, or touching the network. Pass -Execute to perform
    the real work. -DryRun always forces plan mode (wins over -Execute).

.PARAMETER Execute
    Perform real side effects (download, install, register, probe the network).
    Omitted => dry-run plan only (CI/review-safe, no GPU required).

.PARAMETER DryRun
    Force plan mode even if -Execute is also passed. Safe no-op preview.

.PARAMETER VerifyOnly
    Skip install/register; run ONLY the /props + tool_calls verification against
    an already-running server. Use for the Step 12 done-when re-check. Still
    honours -Execute (real probe) vs dry-run (print the probe plan).

.PARAMETER GgufPath
    Absolute NTFS path to the coder-30b GGUF. MUST NOT be a \\wsl$ path.

.PARAMETER InstallRoot
    Directory the binaries + rendered config land in (default C:\void_furnace\llama).

.PARAMETER Endpoint
    Base URL the verify probe targets (default http://127.0.0.1:8080 -- loopback
    on the Windows host; works whichever address llama-swap binds).

.PARAMETER ListenAddr
    llama-swap --listen bind address baked into the scheduled task (default
    0.0.0.0:8080 so the WSL factory reaches it via the Windows host IP under
    WSL2 NAT). Use 127.0.0.1:8080 ONLY under WSL2 mirrored networking.

.PARAMETER ModelId
    llama-swap model alias used in the tool_calls probe body (default coder-30b).

.PARAMETER LlamaCppVersion
    PINNED llama.cpp release tag (default b9878, 2026-07-05). Changing this
    changes the served binary's behaviour -- re-run the verify gate afterwards.

.PARAMETER LlamaSwapVersion
    llama-swap release tag used for the GitHub-release fallback (default 223).

.PARAMETER VerifyTimeoutSec
    Seconds to wait for the server to come up before the verify probe (default 300).

.EXAMPLE
    .\install-verify.ps1
    Dry-run: print the full plan (URLs, paths, probe body) with no side effects.

.EXAMPLE
    .\install-verify.ps1 -Execute -GgufPath 'C:\void_furnace\models\Qwen3-Coder-30B-A3B-Instruct-UD-Q3_K_XL.gguf'
    Full install + register + verify.

.EXAMPLE
    .\install-verify.ps1 -Execute -VerifyOnly
    Re-run only the /props + tool_calls gate against the running server.

.NOTES
    Phase CV Step 12-prep. Pairs with llama-swap-windows.yaml + llama-swap-task.xml
    + the runbook "A1: native-Windows inference" section. Adapter endpoint
    resolution: src/void_furnace/models/llamacpp.py _resolve_endpoint (:144-173).
#>
#Requires -Version 5.1
[CmdletBinding()]
param(
    [switch]$Execute,
    [switch]$DryRun,
    [switch]$VerifyOnly,
    [string]$GgufPath = 'C:\void_furnace\models\Qwen3-Coder-30B-A3B-Instruct-UD-Q3_K_XL.gguf',
    [string]$InstallRoot = 'C:\void_furnace\llama',
    [string]$Endpoint = 'http://127.0.0.1:8080',
    [string]$ListenAddr = '0.0.0.0:8080',
    [string]$ModelId = 'coder-30b',
    [string]$LlamaCppVersion = 'b9878',
    [string]$LlamaSwapVersion = '223',
    [int]$VerifyTimeoutSec = 300
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$InformationPreference = 'Continue'

# -Execute performs real work; -DryRun always forces plan mode (wins).
$script:RealRun = $Execute.IsPresent -and (-not $DryRun.IsPresent)

# --- Derived paths + PINNED download URLs (pure -- computed in every mode) ---
$TaskName = 'VoidFurnaceLlamaSwap'
$BinDir = Join-Path $InstallRoot 'bin'
$DownloadDir = Join-Path $InstallRoot 'download'
$LlamaServerExe = Join-Path $BinDir 'llama-server.exe'
$LlamaSwapExe = Join-Path $BinDir 'llama-swap.exe'
$RenderedConfig = Join-Path $InstallRoot 'llama-swap-windows.yaml'
$RenderedTaskXml = Join-Path $InstallRoot 'llama-swap-task.xml'

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$ConfigTemplate = Join-Path $ScriptDir 'llama-swap-windows.yaml'
$TaskTemplate = Join-Path $ScriptDir 'llama-swap-task.xml'

# llama.cpp: PINNED tag so a future release cannot silently change behaviour.
$LlamaZip = "llama-$LlamaCppVersion-bin-win-cuda-12.4-x64.zip"
$CudartZip = 'cudart-llama-bin-win-cuda-12.4-x64.zip'
$LlamaReleaseBase = "https://github.com/ggml-org/llama.cpp/releases/download/$LlamaCppVersion"
$LlamaUrl = "$LlamaReleaseBase/$LlamaZip"
$CudartUrl = "$LlamaReleaseBase/$CudartZip"

# llama-swap: winget id is BEST-EFFORT (confirm against the live releases page);
# the GitHub-release zip is the reliable fallback. Dry-run prints both so the
# operator verifies before -Execute.
$LlamaSwapWingetId = 'mostlygeek.llama-swap'
$LlamaSwapZip = "llama-swap_${LlamaSwapVersion}_windows_amd64.zip"
$LlamaSwapUrl = "https://github.com/mostlygeek/llama-swap/releases/download/v$LlamaSwapVersion/$LlamaSwapZip"

$PropsUrl = "$Endpoint/props"
$ChatUrl = "$Endpoint/v1/chat/completions"

# --- Helpers ---------------------------------------------------------------

function Write-KitLog {
    param([Parameter(Mandatory)][AllowEmptyString()][string]$Message)
    Write-Information -MessageData $Message
}

function Write-Section {
    param([Parameter(Mandatory)][string]$Title)
    Write-KitLog ''
    Write-KitLog "=== $Title ==="
}

function Invoke-Step {
    # Run $Action only in a real run; otherwise print the plan line.
    param(
        [Parameter(Mandatory)][string]$Description,
        [Parameter(Mandatory)][scriptblock]$Action
    )
    if ($script:RealRun) {
        Write-KitLog "[EXEC] $Description"
        & $Action
    }
    else {
        Write-KitLog "[PLAN] would: $Description"
    }
}

function Test-NativeNtfsPath {
    # Reject a \\wsl$ / \\wsl.localhost / UNC path: serving the 13.8 GiB GGUF
    # over the 9P bridge is catastrophically slow and defeats A1's purpose.
    param([Parameter(Mandatory)][string]$Path)
    if ([string]::IsNullOrWhiteSpace($Path)) { return $false }
    $lower = $Path.ToLowerInvariant()
    if ($lower.StartsWith('\\')) { return $false }
    return $true
}

function Get-ToolCallProbeBody {
    param([Parameter(Mandatory)][string]$Model)
    $payload = [ordered]@{
        model       = $Model
        messages    = @(
            [ordered]@{
                role    = 'user'
                content = 'What is the weather in Paris right now? Call the get_weather tool to find out.'
            }
        )
        tools       = @(
            [ordered]@{
                type     = 'function'
                'function' = [ordered]@{
                    name        = 'get_weather'
                    description = 'Get the current weather for a city.'
                    parameters  = [ordered]@{
                        type       = 'object'
                        properties = [ordered]@{
                            city = [ordered]@{ type = 'string'; description = 'City name' }
                        }
                        required   = @('city')
                    }
                }
            }
        )
        # 'required' (NOT 'auto'): FORCE a tool call so the gate is unambiguous.
        # With --jinja present -> structured tool_calls (PASS). Without --jinja ->
        # text-leak or HTTP 400 (FAIL). Under 'auto' a SOUND build that legitimately
        # DECLINES the tool yields empty tool_calls and would misfire the "bad build"
        # FAIL, sending the operator chasing a non-bug. b9878's OpenAI endpoint
        # supports 'required'. This keeps a FAIL meaning exactly "text-leak / no --jinja".
        tool_choice = 'required'
        temperature = 0.0
        max_tokens  = 256
    }
    return ($payload | ConvertTo-Json -Depth 10)
}

function Get-MessageToolCalls {
    # Strict-mode-safe extraction of choices[0].message.tool_calls (or $null).
    param([Parameter(Mandatory)]$Response)
    if ($null -eq $Response) { return $null }
    if (-not ($Response.PSObject.Properties.Name -contains 'choices')) { return $null }
    $choices = @($Response.choices)
    if ($choices.Count -lt 1) { return $null }
    $first = $choices[0]
    if ($null -eq $first -or -not ($first.PSObject.Properties.Name -contains 'message')) { return $null }
    $message = $first.message
    if ($null -eq $message -or -not ($message.PSObject.Properties.Name -contains 'tool_calls')) {
        return $null
    }
    return $message.tool_calls
}

function Get-MessageContent {
    param([Parameter(Mandatory)]$Response)
    if ($null -eq $Response) { return '' }
    if (-not ($Response.PSObject.Properties.Name -contains 'choices')) { return '' }
    $choices = @($Response.choices)
    if ($choices.Count -lt 1) { return '' }
    $first = $choices[0]
    if ($null -eq $first -or -not ($first.PSObject.Properties.Name -contains 'message')) { return '' }
    $message = $first.message
    if ($null -eq $message -or -not ($message.PSObject.Properties.Name -contains 'content')) {
        return ''
    }
    $content = $message.content
    if ($null -eq $content) { return '' }
    return [string]$content
}

# --- Plan header -----------------------------------------------------------

$mode = if ($script:RealRun) { 'EXECUTE (real side effects)' } else { 'DRY-RUN (plan only, no side effects)' }
Write-KitLog 'void_furnace A1 -- native-Windows inference install + verify'
Write-KitLog "Mode:             $mode"
Write-KitLog "InstallRoot:      $InstallRoot"
Write-KitLog "GGUF:             $GgufPath"
Write-KitLog "Endpoint (probe): $Endpoint"
Write-KitLog "Listen (task):    $ListenAddr"
Write-KitLog "llama.cpp tag:    $LlamaCppVersion (PINNED)"

# --- Pre-flight: cheapest validation first (before any download) -----------
# The GGUF path-SHAPE check is pure string work -- gate it BEFORE the multi-GB
# download so a \\wsl$ path fails fast instead of after pulling binaries. The
# file-EXISTENCE check stays in Step 3 (only meaningful in a real run). Skipped
# for -VerifyOnly (no GGUF handling on that path).
if (-not $VerifyOnly -and -not (Test-NativeNtfsPath -Path $GgufPath)) {
    Write-KitLog ''
    Write-KitLog "[FAIL] GgufPath '$GgufPath' is a UNC/\\wsl$ path. Copy the GGUF to a local"
    Write-KitLog '       NTFS drive first -- serving it over the 9P bridge defeats A1.'
    exit 1
}

# --- Step 6 only (VerifyOnly short-circuit) --------------------------------

function Invoke-Verify {
    Write-Section 'Step 6: VERIFY -- /props probe + one --jinja tool_calls round-trip'
    $probeBody = Get-ToolCallProbeBody -Model $ModelId
    Write-KitLog "GET  $PropsUrl"
    Write-KitLog "POST $ChatUrl"
    Write-KitLog 'tool_calls probe body:'
    Write-KitLog $probeBody

    if (-not $script:RealRun) {
        Write-KitLog '[PLAN] would: GET /props (assert server up), then POST the body above'
        Write-KitLog '[PLAN]        and assert choices[0].message.tool_calls is a non-empty'
        Write-KitLog '[PLAN]        structured array (NOT a text-leaked tool call).'
        return $true
    }

    # 6a. Wait for /props to answer (server may still be loading coder-30b).
    Write-KitLog "[EXEC] polling $PropsUrl (up to ${VerifyTimeoutSec}s)"
    $deadline = (Get-Date).AddSeconds($VerifyTimeoutSec)
    $serverUp = $false
    while ((Get-Date) -lt $deadline) {
        try {
            $null = Invoke-RestMethod -Uri $PropsUrl -Method Get -TimeoutSec 30
            $serverUp = $true
            break
        }
        catch {
            Start-Sleep -Seconds 5
        }
    }
    if (-not $serverUp) {
        Write-KitLog "[FAIL] server did not answer $PropsUrl within ${VerifyTimeoutSec}s"
        return $false
    }
    Write-KitLog '[ OK ] /props answered -- server is up'

    # 6b. One --jinja structured tool_calls round-trip (the D5 gate).
    Write-KitLog "[EXEC] POST $ChatUrl (tool_calls round-trip)"
    try {
        $resp = Invoke-RestMethod -Uri $ChatUrl -Method Post -Body $probeBody -ContentType 'application/json' -TimeoutSec 180
    }
    catch {
        Write-KitLog "[FAIL] tool_calls probe request failed: $($_.Exception.Message)"
        return $false
    }
    $toolCalls = Get-MessageToolCalls -Response $resp
    if ($null -eq $toolCalls -or @($toolCalls).Count -lt 1) {
        $leak = Get-MessageContent -Response $resp
        Write-KitLog '[FAIL] response carried NO structured tool_calls.'
        Write-KitLog '       This is the D5 signature of a bad build (missing --jinja or wrong'
        Write-KitLog '       chat template): the tool call leaks into text content instead of the'
        Write-KitLog '       structured tool_calls array. Do NOT flip the endpoint on this build.'
        if (-not [string]::IsNullOrWhiteSpace($leak)) {
            $preview = if ($leak.Length -gt 400) { $leak.Substring(0, 400) } else { $leak }
            Write-KitLog "       content preview: $preview"
        }
        return $false
    }
    $first = @($toolCalls)[0]
    $callName = ''
    if ($first.PSObject.Properties.Name -contains 'function' -and
        $null -ne $first.function -and
        $first.function.PSObject.Properties.Name -contains 'name') {
        $callName = [string]$first.function.name
    }
    Write-KitLog "[ OK ] structured tool_calls present (count=$(@($toolCalls).Count), first=$callName)."
    Write-KitLog '[ OK ] --jinja tool-call path verified -- Windows build is sound.'
    return $true
}

if ($VerifyOnly) {
    $ok = Invoke-Verify
    Write-Section 'Summary'
    if ($ok) {
        Write-KitLog 'VerifyOnly: PASS'
        exit 0
    }
    Write-KitLog 'VerifyOnly: FAIL'
    exit 1
}

# --- Pre-flight: elevation (real install path only) ------------------------
# schtasks /create for the SYSTEM/BootTrigger task requires elevation. Check it
# BEFORE Step 1's multi-hundred-MB downloads so a non-elevated -Execute fails
# fast instead of downloading everything then throwing at Step 5. NOT a blanket
# #Requires -RunAsAdministrator -- that would wrongly block the elevation-free
# dry-run. Only the real install path (RealRun) needs admin.
if ($script:RealRun) {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = [Security.Principal.WindowsPrincipal]::new($identity)
    if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        Write-KitLog ''
        Write-KitLog '[FAIL] -Execute needs an ELEVATED PowerShell (schtasks /create registers a'
        Write-KitLog '       SYSTEM boot task). Re-run this script from an Administrator PowerShell.'
        Write-KitLog '       (-DryRun / no flag needs no elevation.)'
        exit 1
    }
    Write-KitLog '[ OK ] running elevated (Administrator).'
}

# --- Step 1: download + extract the pinned llama.cpp CUDA release -----------

Write-Section 'Step 1: download + extract llama.cpp (PINNED Windows CUDA 12.4)'
Write-KitLog "llama-server: $LlamaUrl"
Write-KitLog "cudart:       $CudartUrl"

Invoke-Step "create $DownloadDir and $BinDir" {
    New-Item -ItemType Directory -Path $DownloadDir -Force | Out-Null
    New-Item -ItemType Directory -Path $BinDir -Force | Out-Null
}
Invoke-Step "download $LlamaZip -> $DownloadDir" {
    Invoke-WebRequest -Uri $LlamaUrl -OutFile (Join-Path $DownloadDir $LlamaZip) -UseBasicParsing
}
Invoke-Step "download $CudartZip -> $DownloadDir" {
    Invoke-WebRequest -Uri $CudartUrl -OutFile (Join-Path $DownloadDir $CudartZip) -UseBasicParsing
}
Invoke-Step "extract both zips into $BinDir (cudart DLLs must sit next to llama-server.exe)" {
    Expand-Archive -Path (Join-Path $DownloadDir $LlamaZip) -DestinationPath $BinDir -Force
    Expand-Archive -Path (Join-Path $DownloadDir $CudartZip) -DestinationPath $BinDir -Force
}

# --- Step 2: install llama-swap (winget; GitHub-release zip fallback) -------

Write-Section 'Step 2: install llama-swap'
Write-KitLog "winget id (best-effort): $LlamaSwapWingetId"
Write-KitLog "GitHub fallback:         $LlamaSwapUrl"

Invoke-Step 'install llama-swap via winget, else fall back to the pinned GitHub zip' {
    $winget = Get-Command winget -ErrorAction SilentlyContinue
    $installed = $false
    if ($null -ne $winget) {
        try {
            & winget install --id $LlamaSwapWingetId --exact --accept-source-agreements --accept-package-agreements
            if ($LASTEXITCODE -eq 0) { $installed = $true }
        }
        catch {
            Write-KitLog "winget install failed ($($_.Exception.Message)); using GitHub fallback"
        }
    }
    else {
        Write-KitLog 'winget not found; using GitHub fallback'
    }
    if (-not $installed) {
        $swapDl = Join-Path $DownloadDir $LlamaSwapZip
        Invoke-WebRequest -Uri $LlamaSwapUrl -OutFile $swapDl -UseBasicParsing
        Expand-Archive -Path $swapDl -DestinationPath $BinDir -Force
    }
}

# --- Step 3: GGUF must be on local NTFS ------------------------------------

Write-Section 'Step 3: verify the GGUF is on local NTFS (never \\wsl$)'
# Path SHAPE was validated in the pre-flight above; here we confirm the file is
# actually present (only meaningful in a real run).
Write-KitLog "[ OK ] '$GgufPath' is a local path (not \\wsl$)."
Invoke-Step "confirm the GGUF file exists at $GgufPath" {
    if (-not (Test-Path -LiteralPath $GgufPath -PathType Leaf)) {
        throw "GGUF not found at '$GgufPath' -- copy it to local NTFS before installing."
    }
    Write-KitLog '[ OK ] GGUF file present.'
}

# --- Step 4: render llama-swap-windows.yaml --------------------------------

Write-Section 'Step 4: render llama-swap-windows.yaml (substitute exe + GGUF paths)'
Write-KitLog "template: $ConfigTemplate"
Write-KitLog "output:   $RenderedConfig"
Write-KitLog "  __LLAMA_SERVER_EXE__ -> $LlamaServerExe"
Write-KitLog "  __GGUF_PATH__        -> $GgufPath"
Invoke-Step "render $RenderedConfig from the template" {
    $text = [System.IO.File]::ReadAllText($ConfigTemplate)
    $text = $text.Replace('__LLAMA_SERVER_EXE__', $LlamaServerExe)
    $text = $text.Replace('__GGUF_PATH__', $GgufPath)
    [System.IO.File]::WriteAllText($RenderedConfig, $text)
    Write-KitLog "[ OK ] wrote $RenderedConfig"
}

# --- Step 5: register the boot scheduled task ------------------------------

Write-Section 'Step 5: register the boot scheduled task'
Write-KitLog "template: $TaskTemplate"
Write-KitLog "task:     $TaskName (BootTrigger, run-whether-logged-on as SYSTEM)"
Write-KitLog "  __LLAMA_SWAP_EXE__ -> $LlamaSwapExe"
Write-KitLog "  __SWAP_CONFIG__    -> $RenderedConfig"
Write-KitLog "  __LISTEN_ADDR__    -> $ListenAddr"
Invoke-Step "render $RenderedTaskXml and register it as $TaskName" {
    $xml = [System.IO.File]::ReadAllText($TaskTemplate)
    $xml = $xml.Replace('__LLAMA_SWAP_EXE__', $LlamaSwapExe)
    $xml = $xml.Replace('__SWAP_CONFIG__', $RenderedConfig)
    $xml = $xml.Replace('__LISTEN_ADDR__', $ListenAddr)
    [System.IO.File]::WriteAllText($RenderedTaskXml, $xml)
    & schtasks /create /xml $RenderedTaskXml /tn $TaskName /f
    if ($LASTEXITCODE -ne 0) { throw "schtasks /create failed (exit $LASTEXITCODE)" }
    Write-KitLog "[ OK ] registered $TaskName"
}
Invoke-Step "start $TaskName now (so verify can probe without a reboot)" {
    & schtasks /run /tn $TaskName
    if ($LASTEXITCODE -ne 0) { throw "schtasks /run failed (exit $LASTEXITCODE)" }
    Write-KitLog "[ OK ] started $TaskName"
}

# --- Step 6: verify --------------------------------------------------------

$verifyOk = Invoke-Verify

# --- Summary ---------------------------------------------------------------

Write-Section 'Summary'
if (-not $script:RealRun) {
    Write-KitLog 'DRY-RUN complete -- no side effects. Re-run with -Execute to install.'
    Write-KitLog 'Next (Step 12): flip the harness/v5/models.toml endpoint= params to the'
    Write-KitLog 'Windows host IP as seen from WSL, then stop the WSL llama-swap service.'
    exit 0
}
if ($verifyOk) {
    Write-KitLog 'INSTALL + VERIFY: PASS. Native-Windows inference is serving structured tool_calls.'
    Write-KitLog 'Next (Step 12): flip the harness/v5/models.toml endpoint= params to the'
    Write-KitLog 'Windows host IP as seen from WSL, then stop the WSL llama-swap service.'
    exit 0
}
Write-KitLog 'INSTALL done but VERIFY FAILED -- do NOT flip the endpoint. See [FAIL] lines above.'
exit 1
