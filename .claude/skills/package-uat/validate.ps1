param()

# Validator for package-uat catalog entries. Reads JSON from stdin:
#   {"command": "<ps command string>", "arguments": ["NAME1", "NAME2"], "confirm": false}
# Outputs one line:
#   PASS
#   FAIL: <one-line specific reason citing which gate>
# Exit code: 0 = PASS, 1 = FAIL, 2 = validator-input error
#
# ASCII-only by hard rule. PS 5.1 reads .ps1 files as cp1252 when no BOM is present,
# so any non-ASCII in this file mangles the script itself. Gate 1 below dogfoods the
# same trap on catalog entries.

$ErrorActionPreference = 'Continue'

$raw = [Console]::In.ReadToEnd()
try {
    $obj = $raw | ConvertFrom-Json
} catch {
    Write-Output "FAIL: validator input is not valid JSON: $($_.Exception.Message)"
    exit 2
}
if (-not $obj.PSObject.Properties.Match('command').Count) {
    Write-Output "FAIL: validator input missing 'command' field"
    exit 2
}

$cmd = [string]$obj.command
$args_list = if ($obj.PSObject.Properties.Match('arguments').Count) { @($obj.arguments) } else { @() }
$confirm_flag = if ($obj.PSObject.Properties.Match('confirm').Count) { [bool]$obj.confirm } else { $false }
$observability = if ($obj.PSObject.Properties.Match('observability').Count) { [string]$obj.observability } else { '' }
# ML3 (#122): per-entry observability classification; must match the
# Python ALLOWED_OBSERVABILITY set in src/void_furnace_launcher/catalog.py.
$allowed_obs = @('flow', 'health', 'filesystem', 'subprocess-output', 'substrate-state-change', 'none-by-design')

# ---------------------------------------------------------------------------
# Gate 1: ASCII-only in command.
# ---------------------------------------------------------------------------
$m = [regex]::Match($cmd, '[^\x00-\x7F]')
if ($m.Success) {
    $code = [int][char]$m.Value
    Write-Output ("FAIL: gate=ascii non-ASCII char U+{0:X4} in command (em-dash/smart-quote trap; see windows-shell.md)" -f $code)
    exit 1
}

# ---------------------------------------------------------------------------
# Gate 2: confirm + arguments (bug #114).
# ---------------------------------------------------------------------------
if ($confirm_flag -and $args_list.Count -gt 0) {
    Write-Output "FAIL: gate=confirm-args entry has arguments AND confirm:true (silently no-ops, bug #114). Set confirm:false."
    exit 1
}

# ---------------------------------------------------------------------------
# Gate 3: format_map safety. The launcher's substitute_args calls Python str.format_map,
# which treats every '{' as a placeholder open. Catch unescaped braces that aren't
# part of {{ }} (literal-brace escape) or {name} (declared placeholder).
#
# Strategy: strip all valid uses of braces, then assert no braces remain.
# ---------------------------------------------------------------------------
$stripped = $cmd -replace '\{\{', '' -replace '\}\}', ''
foreach ($a in $args_list) {
    $stripped = $stripped -replace ('\{' + [regex]::Escape($a) + '\}'), ''
}
if ($stripped -match '[{}]') {
    $idx = $stripped.IndexOfAny([char[]]@('{', '}'))
    $ctx = if ($idx -ge 0) { $stripped.Substring([Math]::Max(0, $idx - 10), [Math]::Min(30, $stripped.Length - [Math]::Max(0, $idx - 10))) } else { '' }
    Write-Output ("FAIL: gate=format_map stray '{' or '}' not in {{ }} (escape) or {name} (declared placeholder). Context: ..." + $ctx + "...")
    exit 1
}

# ---------------------------------------------------------------------------
# Gate 4: PowerShell parser. Substitute escaped braces and declared args with realistic
# tokens so the parser sees what would actually execute.
# ---------------------------------------------------------------------------
$final = $cmd -replace '\{\{', '{' -replace '\}\}', '}'
foreach ($a in $args_list) {
    # Sentinel: bare alphanumeric token so PS doesn't misread it as an operator
    # (e.g. '<N>' would trip "The '<' operator is reserved for future use").
    $final = $final -replace ('\{' + [regex]::Escape($a) + '\}'), ('arg_' + $a)
}
$errs = $null; $toks = $null
[System.Management.Automation.Language.Parser]::ParseInput($final, [ref]$toks, [ref]$errs) | Out-Null
if ($errs -and $errs.Count -gt 0) {
    Write-Output ("FAIL: gate=ps-parse " + $errs[0].Message)
    exit 1
}

# ---------------------------------------------------------------------------
# Gate 5: gh -q jq trap. PowerShell native-arg layer splits embedded `"` and `\(...)`.
# ---------------------------------------------------------------------------
if ($cmd -match "gh\s[^|;]*-q\s+'[^']*(\\\(|`")") {
    Write-Output "FAIL: gate=gh-q-jq gh -q '<jq>' with backslash-paren or quote inside breaks PowerShell native-arg layer. Use @(gh ... --json X | ConvertFrom-Json).ForEach({{...}}) instead. See dev/.claude/rules/windows-shell.md gh/jq."
    exit 1
}

# ---------------------------------------------------------------------------
# Gate 6: MSYS path trap. gh.exe is Windows-native and won't resolve /c/... paths.
# ---------------------------------------------------------------------------
if ($cmd -match '\bgh(?:\.exe)?\s[^|;]*\s/[a-zA-Z]/') {
    Write-Output "FAIL: gate=msys-path gh invocation contains a POSIX-style /c/... path. gh.exe is Windows-native and will not resolve it. Use C:/... instead."
    exit 1
}

# ---------------------------------------------------------------------------
# Gate 7: observability classification. Every catalog entry must declare an
# 'observability' field from the 6-category set (plan ML3 / #122 / §6 D6) so
# the launcher's per-category banner footer renders. Empty or out-of-set values
# are caught here on the package-uat path; the Python load-time gate in
# CommandEntry.validate() is the authoritative check at runtime.
# ---------------------------------------------------------------------------
if (-not $observability) {
    Write-Output ("FAIL: gate=observability entry missing 'observability' field; must be one of: " + ($allowed_obs -join ', '))
    exit 1
}
if ($allowed_obs -notcontains $observability) {
    Write-Output ("FAIL: gate=observability '" + $observability + "' is not in allowed set: " + ($allowed_obs -join ', '))
    exit 1
}

Write-Output "PASS"
exit 0
