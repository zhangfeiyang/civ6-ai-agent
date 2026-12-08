<#
.SYNOPSIS
    Losslessly remuxes Civ 6 .mkv recordings (and merges paired .wav loopback audio)
    into standard faststart .mp4 files using local ffmpeg.exe.
.EXAMPLE
    .\remux_to_mp4.ps1
    .\remux_to_mp4.ps1 -Latest
    .\remux_to_mp4.ps1 -InputPath ".\recordings\civ6_20261205_144000_seg001.mkv"
#>
[CmdletBinding()]
param(
    [string]$InputPath = "",
    [string]$OutputDir = "",
    [string]$FfmpegPath = "",
    [switch]$Latest,
    [switch]$Overwrite
)

$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RepoRoot = Split-Path -Parent $ScriptDir
if (-not $InputPath) {
    $InputPath = if ($env:CIV6_RECORD_DIR) { $env:CIV6_RECORD_DIR } else { Join-Path $RepoRoot "recordings" }
}
if (-not $FfmpegPath -and $env:FFMPEG_PATH) {
    $FfmpegPath = $env:FFMPEG_PATH
}

if (-not $FfmpegPath -or -not (Test-Path $FfmpegPath)) {
    $cmd = Get-Command ffmpeg -ErrorAction SilentlyContinue
    if ($cmd) {
        $FfmpegPath = $cmd.Source
    } else {
        throw "ffmpeg not found. Set -FfmpegPath, FFMPEG_PATH, or add ffmpeg to PATH."
    }
}

if (-not (Test-Path $InputPath)) {
    throw "InputPath does not exist: $InputPath"
}

$files = @()
if (Test-Path -PathType Leaf $InputPath) {
    $files = @(Get-Item $InputPath)
} else {
    $files = @(Get-ChildItem -Path $InputPath -Filter "*.mkv" -File | Sort-Object LastWriteTime)
    if ($files.Count -eq 0) {
        # Also support cv2 fallback .mp4 + .wav pairs
        $files = @(Get-ChildItem -Path $InputPath -Filter "*.mp4" -File |
            Where-Object { $_.Name -notmatch "_merged\.mp4$" -and (Test-Path ([IO.Path]::ChangeExtension($_.FullName, ".wav"))) } |
            Sort-Object LastWriteTime)
    }
    if ($Latest -and $files.Count -gt 0) {
        $files = @($files[-1])
    }
}

if ($files.Count -eq 0) {
    Write-Output "No .mkv recordings (or unmerged .mp4+.wav pairs) found in: $InputPath"
    exit 0
}

$okCount = 0
$skipCount = 0
$failCount = 0

foreach ($f in $files) {
    if ($f.Length -le 0) {
        Write-Warning "[SKIP] Empty 0-byte file: $($f.FullName)"
        $skipCount++
        continue
    }
    $dir = if ($OutputDir) { $OutputDir } else { $f.DirectoryName }
    New-Item -ItemType Directory -Force -Path $dir | Out-Null

    $base = [IO.Path]::GetFileNameWithoutExtension($f.Name)
    $wavPath = Join-Path $f.DirectoryName ($base + ".wav")
    $hasAudio = (Test-Path $wavPath) -and ((Get-Item $wavPath).Length -gt 44)

    $isMkv = $f.Extension.ToLowerInvariant() -eq ".mkv"
    $outName = if ($isMkv) { "$base.mp4" } else { "${base}_merged.mp4" }
    $outFile = Join-Path $dir $outName

    if ((Test-Path $outFile) -and (-not $Overwrite)) {
        Write-Output "[SKIP] Already exists: $outFile (pass -Overwrite to rebuild)"
        $skipCount++
        continue
    }

    $ffArgs = @("-y", "-hide_banner", "-loglevel", "warning", "-i", $f.FullName)
    if ($hasAudio) {
        # -ignore_length 1 recovers PCM audio even if recording was interrupted before WAV header close
        $ffArgs += @(
            "-ignore_length", "1",
            "-i", $wavPath,
            "-map", "0:v:0",
            "-map", "1:a:0",
            "-c:v", "copy",
            "-c:a", "aac",
            "-b:a", "192k",
            "-movflags", "+faststart",
            $outFile
        )
        Write-Output "[REMUX+AUDIO] $($f.Name) + $base.wav -> $outName"
    } else {
        $ffArgs += @(
            "-map", "0:v:0",
            "-c:v", "copy",
            "-movflags", "+faststart",
            $outFile
        )
        Write-Output "[REMUX VIDEO] $($f.Name) -> $outName"
    }

    & $FfmpegPath @ffArgs
    if ($LASTEXITCODE -eq 0 -and (Test-Path $outFile) -and (Get-Item $outFile).Length -gt 0) {
        $mb = [math]::Round(((Get-Item $outFile).Length / 1MB), 2)
        Write-Output "  [OK] $outFile (${mb} MB)"
        $okCount++
    } else {
        Write-Warning "  [FAIL] ffmpeg exited with code $LASTEXITCODE for $($f.FullName)"
        $failCount++
    }
}

Write-Output "Summary: ok=$okCount skipped=$skipCount failed=$failCount"
if ($failCount -gt 0) {
    exit 1
}
