#requires -Version 7
<#
.SYNOPSIS
    Scheduled, deterministic memory maintenance: rebuild the index, check its budget, list clean-up
    candidates, and write ONE status line. No model is called and nothing is edited by judgment.

.DESCRIPTION
    Meant to run unattended from a scheduler (Windows Task Scheduler, cron, launchd). Three steps:

      1. Rebuild    rebuild_memory_index.py --dir <MemoryDir>, plus --pinned-only / --domain-tokens when
                    asked. The only step that writes, and it writes only the index file(s) it owns.
      2. Check      read MEMORY.md back and flag it if it is over the line, byte or per-line budget. This
                    is REPORT-ONLY: making an index smaller means deciding which memories to fold or
                    archive, which needs judgment, so a scheduler flags it and does not "fix" it.
      3. Candidates memory_candidates.py --dir <MemoryDir>, which is read-only on memories and writes its
                    candidates file to the logs directory. Report-only too: a failure here is logged and
                    NEVER changes this script's exit code. Skipped when the script is not beside the
                    rebuild, or with -SkipCandidates.

    Then one line, "[timestamp] rebuild: <output> | status: <status>[ | candidates: <output>]", goes to
    stdout (so a scheduler transcript has it even if the log write fails) and is appended to -LogPath.

.PARAMETER PythonExe
    The Python interpreter. Default: python, resolved on PATH.

.PARAMETER ToolkitDir
    Directory holding rebuild_memory_index.py and memory_candidates.py. Default: this script's directory.

.PARAMETER MemoryDir
    The memory store to maintain. Default: CLAUDE_MEMORY_DIR. One directory only: a scheduled run has no
    project to derive a store from, so an unset or multi-directory value is a failure, never a guess.

.PARAMETER LogPath
    The log to append the status line to. Default: memory-maintenance.log in CLAUDE_MEMORY_LOGS, else in
    <config>/logs, where <config> is CLAUDE_CONFIG_DIR, else ~/.claude. Its directory is created if missing.

.PARAMETER PinnedOnly
    Pass --pinned-only to the rebuild (see the toolkit README).

.PARAMETER DomainTokens
    Pass --domain-tokens <file> to the rebuild. Only meaningful with -PinnedOnly.

.PARAMETER SkipCandidates
    Do not run the candidates pass.

.PARAMETER LineBudget
    Lines above which the index is reported over budget. Default 200.

.PARAMETER ByteBudget
    Bytes above which the index is reported over budget. Default 24000, deliberately under the loader's
    byte cut so the flag fires before content is lost.

.PARAMETER LineChars
    Characters above which a single index line is reported. Default 200.

.EXAMPLE
    pwsh -NoProfile -File ./Invoke-MemoryMaintenance.ps1 -MemoryDir '<path to your memory dir>'

.NOTES
    EXIT CONTRACT -- the exit code is what a scheduler records, so it must not claim more than was proven.
      0       the rebuild exited 0, the index was read back, and the status line was logged
      <n>     the rebuild's own non-zero exit code, unchanged by anything that happened after it
      1       the rebuild could not be shown to have exited at all (it could not start, or reported no
              exit code -- a stale success left in $LASTEXITCODE by an earlier command is never
              inherited); OR it exited 0 but there is no readable index file; OR the log could not be
              written; OR no memory directory was given
    An over-budget index and a failed candidates pass are reported in the status line and never change
    the exit code.

    Scheduling is not done here: this script registers nothing. See the README for a registration
    example you run yourself.

    ps1-safety: $ErrorActionPreference='Stop'; Set-StrictMode -Version Latest. Writes only the log line
    (and whatever the two child scripts write, which is the index files and the candidates file).
    Reads MEMORY.md and never modifies it. No network, no secrets, no elevation. Idempotent apart from
    appending one log line per run.
#>
[CmdletBinding()]
param(
    [string]$PythonExe = 'python',
    [string]$ToolkitDir = $PSScriptRoot,
    [string]$MemoryDir = $env:CLAUDE_MEMORY_DIR,
    [string]$LogPath,
    [switch]$PinnedOnly,
    [string]$DomainTokens,
    [switch]$SkipCandidates,
    [int]$LineBudget = 200,
    [int]$ByteBudget = 24000,
    [int]$LineChars = 200
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
# A child's stderr is part of its report, not a reason to stop this script: its exit code is what decides.
$PSNativeCommandUseErrorActionPreference = $false

function Invoke-Child {
    # Run a native command and return its joined output and its exit code. An exit code that cannot be
    # proven -- the command could not start, or left no code -- is reported as 1, never as success.
    param([string]$Exe, [string[]]$Arguments)
    $global:LASTEXITCODE = $null   # do not inherit an earlier native command's success
    $code = $null
    try {
        $text = (& $Exe @Arguments 2>&1 | ForEach-Object { "$_" }) -join ' '
        $code = $global:LASTEXITCODE
    }
    catch {
        $text = "could not start: $($_.Exception.Message)"
    }
    if ($null -eq $code) { $code = 1 }
    return @{ Output = $text.Trim(); Exit = [int]$code }
}

$ts = Get-Date -Format 'yyyy-MM-dd HH:mm:ss'

if (-not $LogPath) {
    $configDir = if ($env:CLAUDE_CONFIG_DIR) { $env:CLAUDE_CONFIG_DIR } else { Join-Path $HOME '.claude' }
    $logsDir = if ($env:CLAUDE_MEMORY_LOGS) { $env:CLAUDE_MEMORY_LOGS } else { Join-Path $configDir 'logs' }
    $LogPath = Join-Path $logsDir 'memory-maintenance.log'
}

$rebuild = 'not run'
$rebuildExit = 1
$status = ''
$cand = ''

if ([string]::IsNullOrWhiteSpace($MemoryDir)) {
    $status = 'MEMORY DIR UNSET: pass -MemoryDir or set CLAUDE_MEMORY_DIR; nothing was run'
}
elseif ($MemoryDir.Contains([IO.Path]::PathSeparator)) {
    $status = 'MEMORY DIR AMBIGUOUS: CLAUDE_MEMORY_DIR names several stores; pass -MemoryDir, one per run'
}
else {
    # 1. Rebuild.
    $rebuildArgs = @('-I', (Join-Path $ToolkitDir 'rebuild_memory_index.py'), '--dir', $MemoryDir)
    if ($PinnedOnly) { $rebuildArgs += '--pinned-only' }
    if ($DomainTokens) { $rebuildArgs += @('--domain-tokens', $DomainTokens) }
    $r = Invoke-Child -Exe $PythonExe -Arguments $rebuildArgs
    $rebuild = $r.Output
    $rebuildExit = $r.Exit

    # 2. Report-only budget check. A rebuild that exited 0 without leaving a readable index is not healthy.
    $index = Join-Path $MemoryDir 'MEMORY.md'
    $status = if ($rebuildExit -eq 0) { 'healthy' } else { "REBUILD FAILED: exit $rebuildExit" }
    try {
        if (Test-Path -LiteralPath $index -PathType Leaf) {
            $bytes = (Get-Item -LiteralPath $index -ErrorAction Stop).Length
            $lines = @(Get-Content -LiteralPath $index -Encoding UTF8 -ErrorAction Stop)
            $long = @($lines | Where-Object { $_.Length -gt $LineChars }).Count
            $w = @()
            if ($bytes -gt $ByteBudget) { $w += ('{0}B>{1}B' -f $bytes, $ByteBudget) }
            if ($lines.Count -gt $LineBudget) { $w += ('{0}lines>{1}' -f $lines.Count, $LineBudget) }
            if ($long -gt 0) { $w += ('{0} line(s)>{1}chars' -f $long, $LineChars) }
            if ($w.Count -gt 0) {
                $status = $status + ' | OVER BUDGET: ' + ($w -join '; ') +
                    ' -- fold, archive or un-pin entries; this run only reports it'
            }
        }
        else {
            $status = 'INDEX MISSING: UNKNOWN | ' + $status.Replace('healthy', 'rebuild exit 0')
            if ($rebuildExit -eq 0) { $rebuildExit = 1 }
        }
    }
    catch {
        $status = $status.Replace('healthy', 'rebuild exit 0') + " | INDEX READ FAILED: $($_.Exception.Message)"
        if ($rebuildExit -eq 0) { $rebuildExit = 1 }
    }

    # 3. Candidates, report-only. Resolved beside the rebuild, so a copy of this script anywhere else
    # skips the pass rather than running some other store's candidates script.
    $candScript = Join-Path $ToolkitDir 'memory_candidates.py'
    if (-not $SkipCandidates -and (Test-Path -LiteralPath $candScript -PathType Leaf)) {
        $c = Invoke-Child -Exe $PythonExe -Arguments @('-I', $candScript, '--dir', $MemoryDir)
        $cand = if ($c.Exit -eq 0) { " | candidates: $($c.Output)" } else { " | candidates: FAILED exit $($c.Exit): $($c.Output)" }
    }
}

$line = "[$ts] rebuild: $rebuild | status: $status$cand"
Write-Output $line   # reaches the scheduler's transcript even if the log append below fails
try {
    $parent = Split-Path -Parent $LogPath
    if ($parent -and -not (Test-Path -LiteralPath $parent)) {
        $null = New-Item -ItemType Directory -Path $parent -Force
    }
    Add-Content -LiteralPath $LogPath -Value $line -ErrorAction Stop
}
catch {
    # Not Write-Error: under 'Stop' that would end the script here, before the exit code below.
    [Console]::Error.WriteLine("MAINTENANCE LOG FAILED: $($_.Exception.Message)")
    if ($rebuildExit -eq 0) { $rebuildExit = 1 }
}
exit $rebuildExit
