<#
.SYNOPSIS
    Launches the crash-proof Civilization VI recorder hidden without stealing focus.
    Defaults to single-window mode (-Mode window), recording ONLY Civ 6 even when
    covered/occluded by other apps in the foreground.
.EXAMPLE
    .\start_record.ps1
    .\start_record.ps1 -Mode window -WindowBackend auto
    .\start_record.ps1 -Mode desktop -Fps 30
#>
[CmdletBinding()]
param(
    [ValidateSet("window", "desktop")]
    [string]$Mode = "window",
    [ValidateSet("auto", "wgc", "printwindow")]
    [string]$WindowBackend = "auto",
    [string]$ProcessNames = "CivilizationVI.exe,CivilizationVI_DX12.exe",
    [string]$WindowTitle = "",
    [string]$OutDir = "",
    [string]$PythonExe = "",
    [string]$Prefix = "civ6",
    [int]$Fps = 30,
    [int]$SegmentSeconds = 1800,
    [double]$MinFreeGb = 3.0,
    [ValidateSet("auto", "nvenc", "cv2")]
    [string]$Encoder = "auto",
    [ValidateSet("auto", "dxcam", "mss")]
    [string]$Backend = "auto",
    [switch]$NoAudio,
    [switch]$Force
)

$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RepoRoot = Split-Path -Parent $ScriptDir
if (-not $OutDir) {
    $OutDir = if ($env:CIV6_RECORD_DIR) { $env:CIV6_RECORD_DIR } else { Join-Path $RepoRoot "recordings" }
}
if (-not $PythonExe) {
    if ($env:CIV6_PYTHON -and (Test-Path $env:CIV6_PYTHON)) {
        $PythonExe = $env:CIV6_PYTHON
    } elseif (Test-Path (Join-Path $RepoRoot ".venv\Scripts\python.exe")) {
        $PythonExe = Join-Path $RepoRoot ".venv\Scripts\python.exe"
    } else {
        $pyCmd = Get-Command python -ErrorAction SilentlyContinue
        if ($pyCmd) { $PythonExe = $pyCmd.Source }
    }
}
$RecorderPy = Join-Path $ScriptDir "record_screen.py"
$StopFile = Join-Path $ScriptDir ".stop"
$StateFile = Join-Path $OutDir "recorder_state.json"
$LogFile = Join-Path $OutDir "recorder.log"

if (-not $PythonExe -or -not (Test-Path $PythonExe)) {
    throw "Python executable not found. Set -PythonExe, CIV6_PYTHON, or add python to PATH."
}
if (-not (Test-Path $RecorderPy)) {
    throw "record_screen.py not found at: $RecorderPy"
}

New-Item -ItemType Directory -Force -Path $OutDir | Out-Null

# Prevent duplicate instances unless -Force is set
if ((Test-Path $StateFile) -and (-not $Force)) {
    try {
        $existing = Get-Content -Raw -Path $StateFile | ConvertFrom-Json
        if ($existing.pid -and ($existing.status -notin @("stopped", "stopped_low_disk"))) {
            $proc = Get-Process -Id $existing.pid -ErrorAction SilentlyContinue
            if ($proc -and $proc.ProcessName -match "python") {
                Write-Output "Recorder is already running (PID=$($existing.pid), mode=$($existing.mode), status=$($existing.status))."
                Write-Output "Log:   $LogFile"
                Write-Output "State: $StateFile"
                Write-Output "Use .\stop_record.ps1 to stop it, or pass -Force to start another instance."
                exit 0
            }
        }
    } catch {
        # Ignore malformed state file from an interrupted run
    }
}

# Remove any stale stop sentinel
if (Test-Path $StopFile) {
    Remove-Item -Force $StopFile -ErrorAction SilentlyContinue
}

# Build python arguments
$argList = @(
    "-u",
    "`"$RecorderPy`"",
    "--mode", "$Mode",
    "--window-backend", "$WindowBackend",
    "--process-names", "`"$ProcessNames`"",
    "--out-dir", "`"$OutDir`"",
    "--stop-file", "`"$StopFile`"",
    "--prefix", "`"$Prefix`"",
    "--fps", "$Fps",
    "--segment-seconds", "$SegmentSeconds",
    "--min-free-gb", "$MinFreeGb",
    "--encoder", "$Encoder",
    "--backend", "$Backend"
)
if ($WindowTitle) {
    $argList += @("--window-title", "`"$WindowTitle`"")
}
if ($NoAudio) {
    $argList += "--no-audio"
}

# Launch completely hidden so focus is never stolen from Civilization VI
$p = Start-Process -FilePath $PythonExe `
    -ArgumentList $argList `
    -WorkingDirectory $ScriptDir `
    -WindowStyle Hidden `
    -PassThru

Start-Sleep -Seconds 2

$alive = Get-Process -Id $p.Id -ErrorAction SilentlyContinue
if (-not $alive) {
    Write-Error "Recorder process (PID=$($p.Id)) exited prematurely. Check log: $LogFile"
    exit 1
}

$workerPid = $p.Id
$st = $null
if (Test-Path $StateFile) {
    try {
        $st = Get-Content -Raw -Path $StateFile | ConvertFrom-Json
        if ($st.pid) {
            $workerPid = $st.pid
        }
    } catch {
        # State file still being created
    }
}

Write-Output "Civ 6 recorder started in background (PID=$workerPid, mode=$Mode)."
Write-Output "Output dir: $OutDir"
Write-Output "Log file:   $LogFile"
Write-Output "State file: $StateFile"
Write-Output "Stop cmd:   powershell -ExecutionPolicy Bypass -File `"$(Join-Path $ScriptDir 'stop_record.ps1')`""

if ($st) {
    $winSummary = if ($st.target_window) { "$($st.target_window.process_name) hwnd=$($st.target_window.hwnd) ($($st.target_window.width)x$($st.target_window.height))" } else { "none" }
    Write-Output "Live status: $($st.status) | mode=$($st.mode) | backend=$($st.backend) | encoder=$($st.encoder) | window=$winSummary | segment=$($st.current_segment)"
    if ($st.status -in @("waiting_for_desktop", "waiting_for_window") -and $st.last_error) {
        Write-Warning $st.last_error
    }
}
