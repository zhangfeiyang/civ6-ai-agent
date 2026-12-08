<#
.SYNOPSIS
    Gracefully stops the Civ 6 screen recorder and waits for clean MKV/WAV flush.
.EXAMPLE
    .\stop_record.ps1
#>
[CmdletBinding()]
param(
    [string]$OutDir = "",
    [int]$TimeoutSeconds = 20
)

$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RepoRoot = Split-Path -Parent $ScriptDir
if (-not $OutDir) {
    $OutDir = if ($env:CIV6_RECORD_DIR) { $env:CIV6_RECORD_DIR } else { Join-Path $RepoRoot "recordings" }
}
$StopFile = Join-Path $ScriptDir ".stop"
$StateFile = Join-Path $OutDir "recorder_state.json"

$targetPid = $null
if (Test-Path $StateFile) {
    try {
        $st = Get-Content -Raw -Path $StateFile | ConvertFrom-Json
        if ($st.pid) {
            $proc = Get-Process -Id $st.pid -ErrorAction SilentlyContinue
            if ($proc -and $proc.ProcessName -match "python") {
                $targetPid = [int]$st.pid
            }
        }
    } catch {
        # Ignore malformed JSON
    }
}

if (-not $targetPid) {
    # Fallback: check for any python process running our record_screen.py
    $escaped = [regex]::Escape((Join-Path $ScriptDir "record_screen.py"))
    $cimProcs = Get-CimInstance Win32_Process -Filter "Name LIKE 'python%'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -match $escaped }
    if ($cimProcs) {
        $targetPid = [int]($cimProcs | Select-Object -First 1).ProcessId
    }
}

if (-not $targetPid) {
    if (Test-Path $StopFile) {
        Remove-Item -Force $StopFile -ErrorAction SilentlyContinue
    }
    Write-Output "No running Civ 6 recorder process found."
    exit 0
}

Write-Output "Signaling recorder (PID=$targetPid) to flush and stop via $StopFile ..."
New-Item -ItemType File -Force -Path $StopFile | Out-Null

$deadline = (Get-Date).AddSeconds($TimeoutSeconds)
$stopped = $false
while ((Get-Date) -lt $deadline) {
    $alive = Get-Process -Id $targetPid -ErrorAction SilentlyContinue
    if (-not $alive) {
        $stopped = $true
        break
    }
    Start-Sleep -Milliseconds 250
}

if (Test-Path $StopFile) {
    Remove-Item -Force $StopFile -ErrorAction SilentlyContinue
}

if (-not $stopped) {
    Write-Warning "Recorder (PID=$targetPid) did not exit within ${TimeoutSeconds}s. It may still be flushing ffmpeg."
    exit 1
}

Write-Output "Recorder (PID=$targetPid) stopped cleanly."
if (Test-Path $StateFile) {
    try {
        $final = Get-Content -Raw -Path $StateFile | ConvertFrom-Json
        Write-Output "Final status: $($final.status) | total_frames=$($final.total_frames) | segments=$($final.completed_segments.Count)"
        if ($final.completed_segments -and $final.completed_segments.Count -gt 0) {
            $last = $final.completed_segments[-1]
            $vMb = [math]::Round(($last.video_bytes / 1MB), 2)
            $aMb = [math]::Round(($last.audio_bytes / 1MB), 2)
            Write-Output "Last segment: $($last.video) (${vMb} MB, audio ${aMb} MB, $($last.duration_s)s)"
            Write-Output "To remux/merge into .mp4: powershell -ExecutionPolicy Bypass -File `"$(Join-Path $ScriptDir 'remux_to_mp4.ps1')`" -Latest"
        }
    } catch {
        # Ignore read errors
    }
}
