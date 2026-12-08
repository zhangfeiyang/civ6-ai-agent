"""Crash-proof Windows game window & screen recorder for Civilization VI.

Modes:
- `--mode window` (DEFAULT): Records ONLY the Civilization VI window (even when
  covered/occluded by browser, IDE, or other apps in the foreground — zero
  leakage of other windows!).
  * Primary backend: Pure-ctypes/comtypes Windows Graphics Capture (WGC) via
    IGraphicsCaptureItemInterop::CreateForWindow + Direct3D11CaptureFramePool.
  * Automatic fallback: Win32 PrintWindow(PW_RENDERFULLCONTENT) (zero-dep,
    captures occluded DWM-composed windows without foreground bleed).
  * NEVER falls back to full-desktop capture in `--mode window`.
  * Pauses cleanly (`status=paused_minimized`) if Civ 6 is minimized and
    auto-resumes once restored.
- `--mode desktop`: Full primary monitor capture via DXGI Desktop Duplication
  (`dxcam`) with `mss` fallback.

Crash-proof guarantees (both modes):
- Auto-reconnect watchdog loop (2s retry on DXGI/WGC/display/remote-desktop
  resets, UAC, Lock Screen, or window restart).
- Hardware `h264_nvenc` (NVIDIA GPU) piped into crash-safe Matroska `.mkv`
  (`-flush_packets 1`) via local `ffmpeg` (with `cv2.VideoWriter` fallback).
- Constant-frame-rate (CFR) wall-clock pacing (repeats static frames for exact
  A/V sync with audio).
- Persistent-thread `soundcard` WASAPI system speaker loopback audio (48 kHz
  stereo `.wav` per segment; Note: Windows 10 Build 19045 does not expose
  Windows 11's per-process WASAPI loopback API, so audio captures the default
  system output device; pass `--no-audio` for video-only recording).
- Auto-segments every 30 minutes (`--segment-seconds 1800`).
- Disk-space guard (stops cleanly if free disk space < 3 GB).
- Graceful stop via sentinel file:
  <recorder_dir>\\.stop
- Structured logging to <out_dir>\\recorder.log and atomic status snapshots to
  <out_dir>\\recorder_state.json.
"""

from __future__ import annotations

import sys

# Must be set before importing comtypes/dxcam/window_capture so the main thread
# initializes COM in MTA mode (compatible with both WGC WinRT and DXGI).
if not hasattr(sys, "coinit_flags"):
    sys.coinit_flags = 0  # COINIT_MULTITHREADED

import argparse  # noqa: E402
import ctypes  # noqa: E402
import ctypes.wintypes as wt  # noqa: E402
import gc  # noqa: E402
import json  # noqa: E402
import os  # noqa: E402
import shutil  # noqa: E402
import signal  # noqa: E402
import subprocess  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402
import warnings  # noqa: E402
import wave  # noqa: E402
from dataclasses import dataclass  # noqa: E402
from datetime import datetime  # noqa: E402
from typing import Any, Optional  # noqa: E402

import cv2  # noqa: E402
import numpy as np  # noqa: E402

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from window_capture import (  # noqa: E402
    TargetWindowInfo,
    WindowCapture,
    enable_dpi_awareness,
    find_target_window,
)

DEFAULT_STOP_FILE = os.path.join(SCRIPT_DIR, ".stop")
DEFAULT_OUT_DIR = os.environ.get(
    "CIV6_RECORD_DIR",
    os.path.join(os.path.dirname(SCRIPT_DIR), "recordings"),
)
DEFAULT_FFMPEG = os.environ.get("FFMPEG_PATH", "")
DEFAULT_PROCESS_NAMES = "CivilizationVI.exe,CivilizationVI_DX12.exe"

DESKTOP_READOBJECTS = 0x0001
UOI_NAME = 2
CREATE_NO_WINDOW = 0x08000000

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

_user32.OpenInputDesktop.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
_user32.OpenInputDesktop.restype = wt.HANDLE
_user32.CloseDesktop.argtypes = [wt.HANDLE]
_user32.CloseDesktop.restype = wt.BOOL
_user32.GetThreadDesktop.argtypes = [wt.DWORD]
_user32.GetThreadDesktop.restype = wt.HANDLE
_user32.GetUserObjectInformationW.argtypes = [
    wt.HANDLE,
    ctypes.c_int,
    ctypes.c_void_p,
    wt.DWORD,
    ctypes.POINTER(wt.DWORD),
]
_user32.GetUserObjectInformationW.restype = wt.BOOL
_user32.GetForegroundWindow.argtypes = []
_user32.GetForegroundWindow.restype = wt.HWND
_user32.IsIconic.argtypes = [wt.HWND]
_user32.IsIconic.restype = wt.BOOL
_kernel32.GetCurrentThreadId.argtypes = []
_kernel32.GetCurrentThreadId.restype = wt.DWORD


@dataclass
class DesktopStatus:
    accessible: bool
    input_desktop: str
    thread_desktop: str
    foreground_hwnd: int
    reason: str


def _query_desktop_name(hdesk: int) -> str:
    if not hdesk:
        return ""
    buf = ctypes.create_unicode_buffer(256)
    needed = wt.DWORD(0)
    ok = _user32.GetUserObjectInformationW(
        hdesk, UOI_NAME, buf, ctypes.sizeof(buf), ctypes.byref(needed)
    )
    return buf.value if ok else ""


def get_desktop_status() -> DesktopStatus:
    """Inspect active input desktop vs current thread desktop (strictly read-only)."""
    thdesk = _user32.GetThreadDesktop(_kernel32.GetCurrentThreadId())
    thread_name = _query_desktop_name(thdesk)
    fg = int(_user32.GetForegroundWindow() or 0)

    ctypes.set_last_error(0)
    hdesk = _user32.OpenInputDesktop(0, False, DESKTOP_READOBJECTS)
    err = ctypes.get_last_error()
    if not hdesk:
        return DesktopStatus(
            accessible=False,
            input_desktop="",
            thread_desktop=thread_name,
            foreground_hwnd=fg,
            reason=(
                f"OpenInputDesktop failed (winerr={err}): protected desktop active "
                f"(Windows Lock Screen, UAC prompt, or Winlogon)."
            ),
        )
    try:
        input_name = _query_desktop_name(hdesk)
    finally:
        _user32.CloseDesktop(hdesk)

    if not input_name:
        return DesktopStatus(
            accessible=False,
            input_desktop="",
            thread_desktop=thread_name,
            foreground_hwnd=fg,
            reason="Unable to query active input desktop name.",
        )

    if input_name.lower() != thread_name.lower():
        return DesktopStatus(
            accessible=False,
            input_desktop=input_name,
            thread_desktop=thread_name,
            foreground_hwnd=fg,
            reason=(
                f"Desktop mismatch: thread is on '{thread_name}' while active "
                f"input desktop is '{input_name}'. Launch recorder from the "
                f"interactive '{input_name}' desktop."
            ),
        )

    return DesktopStatus(
        accessible=True,
        input_desktop=input_name,
        thread_desktop=thread_name,
        foreground_hwnd=fg,
        reason="ok",
    )


def get_free_gb(path: str) -> float:
    usage = shutil.disk_usage(path)
    return usage.free / (1024.0 ** 3)


def resolve_ffmpeg(explicit_path: Optional[str] = None) -> Optional[str]:
    candidates = []
    if explicit_path:
        candidates.append(explicit_path)
    if DEFAULT_FFMPEG:
        candidates.append(DEFAULT_FFMPEG)
    which = shutil.which("ffmpeg")
    if which:
        candidates.append(which)
    for c in candidates:
        if c and os.path.isfile(c):
            return c
    return None


def parse_min_size(spec: str) -> tuple[int, int]:
    try:
        parts = spec.lower().split("x")
        return max(2, int(parts[0])), max(2, int(parts[1]))
    except Exception:  # noqa: BLE001
        return 640, 360


class RecorderLogger:
    def __init__(self, log_path: str) -> None:
        self.log_path = log_path
        self._lock = threading.Lock()
        os.makedirs(os.path.dirname(log_path), exist_ok=True)

    def log(self, level: str, msg: str) -> None:
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        line = f"[{ts}] [{level}] {msg}"
        with self._lock:
            try:
                with open(self.log_path, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
                    f.flush()
            except OSError:
                pass
            try:
                print(line, flush=True)
            except OSError:
                pass

    def info(self, msg: str) -> None:
        self.log("INFO", msg)

    def warn(self, msg: str) -> None:
        self.log("WARN", msg)

    def error(self, msg: str) -> None:
        self.log("ERROR", msg)


class StateTracker:
    """Atomically writes recorder_state.json for external monitoring & stop scripts."""

    def __init__(
        self,
        state_path: str,
        out_dir: str,
        stop_file: str,
        mode: str,
        audio_mode: str,
    ) -> None:
        self.state_path = state_path
        self._lock = threading.Lock()
        self.data: dict[str, Any] = {
            "pid": os.getpid(),
            "mode": mode,
            "status": "starting",
            "started_at": datetime.now().isoformat(timespec="seconds"),
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "out_dir": out_dir,
            "stop_file": stop_file,
            "backend": None,
            "encoder": None,
            "audio_mode": audio_mode,
            "resolution": None,
            "fps_target": None,
            "desktop": {},
            "target_window": None,
            "current_segment": None,
            "current_audio": None,
            "current_segment_bytes": 0,
            "current_audio_bytes": 0,
            "segment_index": 0,
            "segment_frames": 0,
            "segment_duplicate_frames": 0,
            "segment_effective_fps": 0.0,
            "total_frames": 0,
            "reconnect_count": 0,
            "free_gb": round(get_free_gb(out_dir), 2),
            "last_error": None,
            "completed_segments": [],
        }

    def update(self, **kwargs: Any) -> None:
        with self._lock:
            self.data.update(kwargs)
            self.data["updated_at"] = datetime.now().isoformat(timespec="seconds")
            tmp_path = self.state_path + ".tmp"
            try:
                with open(tmp_path, "w", encoding="utf-8") as f:
                    json.dump(self.data, f, indent=2, ensure_ascii=False)
                os.replace(tmp_path, self.state_path)
            except OSError:
                pass

    def add_completed_segment(self, info: dict[str, Any]) -> None:
        with self._lock:
            self.data["completed_segments"].append(info)
            if len(self.data["completed_segments"]) > 200:
                self.data["completed_segments"] = self.data["completed_segments"][-200:]


class DesktopScreenCapture:
    """Full-monitor screen grabber supporting dxcam (DXGI), mss (GDI), and self-test."""

    def __init__(
        self,
        backend_pref: str,
        output_idx: int,
        logger: RecorderLogger,
        self_test: bool = False,
    ) -> None:
        self.backend_pref = backend_pref
        self.output_idx = output_idx
        self.logger = logger
        self.self_test = self_test
        self.backend: Optional[str] = None
        self._cam: Any = None
        self._mss_monitor: Any = None
        self._test_frame_idx = 0

    def open(self) -> tuple[str, np.ndarray]:
        self.close()
        if self.self_test:
            self.backend = "synthetic"
            frame = self._make_synthetic_frame()
            return self.backend, frame

        order = (
            ["dxcam", "mss"]
            if self.backend_pref == "auto"
            else [self.backend_pref]
        )
        last_err: Optional[Exception] = None

        for candidate in order:
            if candidate == "dxcam":
                try:
                    import dxcam

                    cam = dxcam.create(
                        output_idx=self.output_idx,
                        output_color="BGR",
                        backend="dxgi",
                    )
                    frame = None
                    for _ in range(25):
                        frame = cam.grab()
                        if frame is not None:
                            break
                        time.sleep(0.05)
                    if frame is None:
                        cam.release()
                        del cam
                        gc.collect()
                        raise RuntimeError(
                            "dxcam returned None for 25 consecutive initial grabs"
                        )
                    self._cam = cam
                    self.backend = "dxcam"
                    return self.backend, frame
                except Exception as exc:  # noqa: BLE001
                    last_err = exc
                    self.logger.warn(f"dxcam open failed: {type(exc).__name__}: {exc}")
            elif candidate == "mss":
                try:
                    import mss

                    cls = getattr(mss, "MSS", mss.mss)
                    sct = cls()
                    mon_idx = min(self.output_idx + 1, len(sct.monitors) - 1)
                    mon = sct.monitors[mon_idx]
                    raw = np.asarray(sct.grab(mon))
                    frame = np.ascontiguousarray(raw[:, :, :3])
                    mean_val = float(frame.mean())
                    std_val = float(frame.std())
                    fg = int(_user32.GetForegroundWindow() or 0)
                    if mean_val < 0.5 and std_val < 0.5 and fg == 0:
                        sct.close()
                        raise RuntimeError(
                            "mss grabbed an all-black frame with foreground_hwnd=0 "
                            "(desktop likely locked or isolated)"
                        )
                    self._cam = sct
                    self._mss_monitor = mon
                    self.backend = "mss"
                    return self.backend, frame
                except Exception as exc:  # noqa: BLE001
                    last_err = exc
                    self.logger.warn(f"mss open failed: {type(exc).__name__}: {exc}")

        raise RuntimeError(f"All desktop capture backends failed: {last_err}")

    def grab(self) -> tuple[str, Optional[np.ndarray]]:
        """Return (status, frame_or_none).

        ('ok', ndarray) -> new frame captured.
        ('ok', None)    -> DXGI screen static (reuse previous frame).
        ('error', None) -> capture lost; caller must reconnect.
        """
        if self.backend == "synthetic":
            return "ok", self._make_synthetic_frame()

        if self.backend == "dxcam":
            try:
                frame = self._cam.grab()
                return "ok", frame
            except Exception as exc:  # noqa: BLE001
                self.logger.warn(f"dxcam grab error: {type(exc).__name__}: {exc}")
                return "error", None

        if self.backend == "mss":
            try:
                raw = np.asarray(self._cam.grab(self._mss_monitor))
                return "ok", np.ascontiguousarray(raw[:, :, :3])
            except Exception as exc:  # noqa: BLE001
                self.logger.warn(f"mss grab error: {type(exc).__name__}: {exc}")
                return "error", None

        return "error", None

    def _make_synthetic_frame(self) -> np.ndarray:
        self._test_frame_idx += 1
        img = np.zeros((1080, 1920, 3), dtype=np.uint8)
        img[:, :640] = (50, 90, 140)
        img[:, 640:1280] = (60, 130, 80)
        img[:, 1280:] = (140, 80, 60)
        x = (self._test_frame_idx * 24) % 1620
        cv2.rectangle(img, (x, 380), (x + 280, 680), (235, 210, 60), -1)
        label = (
            f"CIV6 RECORDER SELF-TEST  frame={self._test_frame_idx}  "
            f"{datetime.now().strftime('%H:%M:%S.%f')[:-3]}"
        )
        cv2.putText(
            img,
            label,
            (80, 160),
            cv2.FONT_HERSHEY_SIMPLEX,
            1.6,
            (255, 255, 255),
            3,
            cv2.LINE_AA,
        )
        return img

    def close(self) -> None:
        if self._cam is not None:
            try:
                if self.backend == "dxcam":
                    self._cam.release()
                elif self.backend == "mss":
                    self._cam.close()
            except Exception:  # noqa: BLE001
                pass
            self._cam = None
            self._mss_monitor = None
            gc.collect()
        self.backend = None


class VideoSegmentWriter:
    """Crash-safe video writer: ffmpeg NVENC -> .mkv, or cv2 fallback -> .mp4."""

    def __init__(
        self,
        base_path_no_ext: str,
        width: int,
        height: int,
        fps: int,
        encoder_pref: str,
        ffmpeg_path: Optional[str],
        nvenc_preset: str,
        nvenc_cq: int,
        logger: RecorderLogger,
    ) -> None:
        # Enforce even dimensions required by H.264 yuv420p
        self.width = max(2, int(width) & ~1)
        self.height = max(2, int(height) & ~1)
        self.fps = fps
        self.logger = logger
        self.encoder_name: str = ""
        self.video_path: str = ""
        self._proc: Optional[subprocess.Popen[bytes]] = None
        self._stderr_thread: Optional[threading.Thread] = None
        self._stderr_lines: list[str] = []
        self._cv2_writer: Any = None
        self._closed = False

        use_ffmpeg = (
            encoder_pref in ("auto", "nvenc")
            and ffmpeg_path is not None
            and os.path.isfile(ffmpeg_path)
        )

        if use_ffmpeg:
            mkv_path = base_path_no_ext + ".mkv"
            if self._start_ffmpeg_nvenc(
                ffmpeg_path, mkv_path, nvenc_preset, nvenc_cq
            ):
                self.video_path = mkv_path
                self.encoder_name = f"ffmpeg:h264_nvenc({nvenc_preset},cq={nvenc_cq})->mkv"
                return
            if encoder_pref == "nvenc":
                raise RuntimeError("Requested nvenc encoder failed to start")
            self.logger.warn("NVENC pipeline unavailable; falling back to cv2.VideoWriter")

        mp4_path = base_path_no_ext + ".mp4"
        for fourcc in ("avc1", "mp4v"):
            writer = cv2.VideoWriter(
                mp4_path,
                cv2.VideoWriter_fourcc(*fourcc),
                fps,
                (self.width, self.height),
            )
            if writer.isOpened():
                self._cv2_writer = writer
                self.video_path = mp4_path
                self.encoder_name = f"cv2:{fourcc}->mp4"
                return
        raise RuntimeError("No working video encoder available (NVENC and cv2 both failed)")

    def _start_ffmpeg_nvenc(
        self,
        ffmpeg_path: str,
        mkv_path: str,
        preset: str,
        cq: int,
    ) -> bool:
        gop = max(self.fps * 2, 30)
        cmd = [
            ffmpeg_path,
            "-y",
            "-hide_banner",
            "-loglevel",
            "warning",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "bgr24",
            "-s",
            f"{self.width}x{self.height}",
            "-r",
            str(self.fps),
            "-i",
            "pipe:0",
            "-c:v",
            "h264_nvenc",
            "-preset",
            preset,
            "-rc",
            "vbr",
            "-cq",
            str(cq),
            "-b:v",
            "0",
            "-pix_fmt",
            "yuv420p",
            "-g",
            str(gop),
            "-flush_packets",
            "1",
            "-f",
            "matroska",
            mkv_path,
        ]
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                bufsize=self.width * self.height * 3 * 2,
                creationflags=CREATE_NO_WINDOW,
            )
        except OSError as exc:
            self.logger.warn(f"Failed to launch ffmpeg: {exc}")
            return False

        self._proc = proc
        self._stderr_lines = []
        self._stderr_thread = threading.Thread(
            target=self._drain_stderr, daemon=True, name="ffmpeg-stderr"
        )
        self._stderr_thread.start()
        time.sleep(0.05)
        if proc.poll() is not None:
            self.close()
            self.logger.warn(
                f"ffmpeg exited early (rc={proc.returncode}): "
                f"{' | '.join(self._stderr_lines[-5:])}"
            )
            return False
        return True

    def _drain_stderr(self) -> None:
        assert self._proc is not None and self._proc.stderr is not None
        try:
            for raw_line in self._proc.stderr:
                text = raw_line.decode("utf-8", errors="replace").strip()
                if text:
                    self._stderr_lines.append(text)
                    if len(self._stderr_lines) > 50:
                        self._stderr_lines = self._stderr_lines[-50:]
                    self.logger.warn(f"[ffmpeg] {text}")
        except Exception:  # noqa: BLE001
            pass

    def write(self, frame: np.ndarray) -> None:
        fh, fw = frame.shape[:2]
        if fh != self.height or fw != self.width:
            if fh >= self.height and fw >= self.width and (fh - self.height) <= 1 and (fw - self.width) <= 1:
                frame = frame[: self.height, : self.width, :]
            else:
                frame = cv2.resize(frame, (self.width, self.height))
        if self._proc is not None:
            if self._proc.poll() is not None:
                raise BrokenPipeError(
                    f"ffmpeg exited unexpectedly (rc={self._proc.returncode})"
                )
            assert self._proc.stdin is not None
            contig = np.ascontiguousarray(frame)
            self._proc.stdin.write(memoryview(contig))
        elif self._cv2_writer is not None:
            self._cv2_writer.write(frame)
        else:
            raise RuntimeError("VideoSegmentWriter is closed")

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._proc is not None:
            try:
                if self._proc.stdin and not self._proc.stdin.closed:
                    self._proc.stdin.flush()
                    self._proc.stdin.close()
            except OSError:
                pass
            try:
                self._proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.logger.warn("ffmpeg did not exit within 15s; terminating")
                self._proc.terminate()
                try:
                    self._proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self._proc.kill()
            if self._stderr_thread is not None:
                self._stderr_thread.join(timeout=2)
            self._proc = None
        if self._cv2_writer is not None:
            try:
                self._cv2_writer.release()
            except Exception:  # noqa: BLE001
                pass
            self._cv2_writer = None


class AudioLoopbackManager:
    """Persistent WASAPI system speaker loopback worker across all video segments.

    Keeping one dedicated thread for the process lifetime ensures soundcard's
    COM/MediaFoundation apartment initializes cleanly once and works reliably
    across unlimited segment rotations and display/window reconnects.
    """

    def __init__(self, samplerate: int, logger: RecorderLogger) -> None:
        self.samplerate = samplerate
        self.logger = logger
        self._lock = threading.Lock()
        self._wake_evt = threading.Event()
        self._seg_stop_evt = threading.Event()
        self._seg_closed_evt = threading.Event()
        self._seg_closed_evt.set()
        self._shutdown_evt = threading.Event()
        self._pending_wav: Optional[str] = None
        self.current_wav: Optional[str] = None
        self.speaker_name: Optional[str] = None
        self._thread = threading.Thread(
            target=self._run, daemon=True, name="loopback-audio-mgr"
        )
        self._thread.start()

    def start_segment(self, wav_path: str) -> None:
        self.stop_segment()
        with self._lock:
            self._pending_wav = wav_path
            self.current_wav = wav_path
            self._seg_stop_evt.clear()
            self._seg_closed_evt.clear()
        self._wake_evt.set()

    def stop_segment(self, timeout: float = 5.0) -> None:
        self._seg_stop_evt.set()
        self._wake_evt.set()
        self._seg_closed_evt.wait(timeout=timeout)
        with self._lock:
            self.current_wav = None

    def shutdown(self, timeout: float = 5.0) -> None:
        self._seg_stop_evt.set()
        self._shutdown_evt.set()
        self._wake_evt.set()
        if self._thread.is_alive():
            self._thread.join(timeout=timeout)

    def _run(self) -> None:
        warnings.filterwarnings("ignore", message="data discontinuity")
        try:
            import soundcard as sc
        except Exception as exc:  # noqa: BLE001
            self.logger.warn(f"soundcard import failed; audio disabled: {exc}")
            self._seg_closed_evt.set()
            return

        chunk = max(self.samplerate // 10, 480)  # 100ms chunks

        while not self._shutdown_evt.is_set():
            self._wake_evt.wait(timeout=0.5)
            self._wake_evt.clear()
            if self._shutdown_evt.is_set():
                break

            with self._lock:
                wav_path = self._pending_wav
                self._pending_wav = None

            if not wav_path:
                continue

            wf: Optional[wave.Wave_write] = None
            try:
                wf = wave.open(wav_path, "wb")
                wf.setnchannels(2)
                wf.setsampwidth(2)
                wf.setframerate(self.samplerate)

                last_flush = time.monotonic()
                while not self._seg_stop_evt.is_set() and not self._shutdown_evt.is_set():
                    try:
                        spk = sc.default_speaker()
                        self.speaker_name = str(spk.name)
                        loopback = sc.get_microphone(
                            id=self.speaker_name, include_loopback=True
                        )
                        self.logger.info(
                            f"Audio loopback active: '{self.speaker_name}' "
                            f"({self.samplerate}Hz stereo) -> {os.path.basename(wav_path)}"
                        )
                        with loopback.recorder(
                            samplerate=self.samplerate, channels=2
                        ) as rec:
                            while (
                                not self._seg_stop_evt.is_set()
                                and not self._shutdown_evt.is_set()
                            ):
                                data = rec.record(numframes=chunk)
                                pcm = (
                                    np.clip(data, -1.0, 1.0) * 32767.0
                                ).astype(np.int16).tobytes()
                                wf.writeframes(pcm)
                                now = time.monotonic()
                                if now - last_flush >= 2.0:
                                    raw_f = getattr(wf, "_file", None)
                                    if raw_f is not None and hasattr(raw_f, "flush"):
                                        raw_f.flush()
                                    last_flush = now
                    except Exception as exc:  # noqa: BLE001
                        if self._seg_stop_evt.is_set() or self._shutdown_evt.is_set():
                            break
                        self.logger.warn(
                            f"Audio loopback interrupted ({type(exc).__name__}: {exc}); "
                            "retrying in 2s..."
                        )
                        self._seg_stop_evt.wait(2.0)
            except Exception as exc:  # noqa: BLE001
                self.logger.warn(f"Audio writer failed: {type(exc).__name__}: {exc}")
            finally:
                if wf is not None:
                    try:
                        wf.close()
                    except Exception:  # noqa: BLE001
                        pass
                self._seg_closed_evt.set()


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="Crash-proof Windows single-window & desktop recorder for Civ 6"
    )
    ap.add_argument(
        "--mode",
        choices=["window", "desktop"],
        default="window",
        help="Capture mode: 'window' (Civ 6 only, occluded-safe) or 'desktop' (full primary monitor)",
    )
    ap.add_argument(
        "--window-backend",
        choices=["auto", "wgc", "printwindow"],
        default="auto",
        help="Backend for --mode window (auto tries WGC first, then PrintWindow; never falls back to desktop)",
    )
    ap.add_argument(
        "--process-names",
        default=DEFAULT_PROCESS_NAMES,
        help="Comma-separated process exe names to match in --mode window",
    )
    ap.add_argument(
        "--window-title",
        default=None,
        help="Optional window title substring filter in --mode window",
    )
    ap.add_argument(
        "--hwnd",
        type=int,
        default=0,
        help="Optional explicit HWND to capture in --mode window",
    )
    ap.add_argument(
        "--min-window-size",
        default="640x360",
        help="Minimum WxH for matched target window (default 640x360)",
    )
    ap.add_argument(
        "--allow-non-input-desktop",
        action="store_true",
        help="Allow capturing windows owned by the current thread desktop during automated tests",
    )
    ap.add_argument("--out-dir", default=DEFAULT_OUT_DIR)
    ap.add_argument("--stop-file", default=DEFAULT_STOP_FILE)
    ap.add_argument("--prefix", default="civ6")
    ap.add_argument("--fps", type=int, default=30)
    ap.add_argument(
        "--segment-seconds",
        type=float,
        default=1800.0,
        help="Auto-rotate segment every N seconds (default 1800 = 30 min)",
    )
    ap.add_argument(
        "--min-free-gb",
        type=float,
        default=3.0,
        help="Stop cleanly if free disk space drops below this GB threshold",
    )
    ap.add_argument(
        "--retry-seconds",
        type=float,
        default=2.0,
        help="Watchdog retry interval when display/window is unavailable",
    )
    ap.add_argument(
        "--max-duration",
        type=float,
        default=0.0,
        help="Optional total max duration in seconds (0 = unlimited)",
    )
    ap.add_argument("--no-audio", action="store_true")
    ap.add_argument("--audio-sr", type=int, default=48000)
    ap.add_argument(
        "--encoder",
        choices=["auto", "nvenc", "cv2"],
        default="auto",
    )
    ap.add_argument("--ffmpeg", default=None)
    ap.add_argument("--nvenc-preset", default="p4")
    ap.add_argument("--nvenc-cq", type=int, default=23)
    ap.add_argument(
        "--backend",
        choices=["auto", "dxcam", "mss"],
        default="auto",
        help="Backend for --mode desktop",
    )
    ap.add_argument("--output-idx", type=int, default=0)
    ap.add_argument(
        "--self-test",
        action="store_true",
        help="Run synthetic-frame test through the live NVENC + audio + segment pipeline",
    )
    return ap.parse_args()


def main() -> int:
    enable_dpi_awareness()
    args = parse_args()
    os.makedirs(args.out_dir, exist_ok=True)
    os.makedirs(os.path.dirname(os.path.abspath(args.stop_file)), exist_ok=True)

    # Clear stale stop sentinel on fresh start
    if os.path.exists(args.stop_file):
        try:
            os.remove(args.stop_file)
        except OSError:
            pass

    effective_mode = "synthetic" if args.self_test else args.mode
    audio_mode = "disabled" if args.no_audio else f"wasapi_system_loopback:{args.audio_sr}Hz"
    proc_names = [p.strip() for p in args.process_names.split(",") if p.strip()]
    min_w, min_h = parse_min_size(args.min_window_size)

    log_path = os.path.join(args.out_dir, "recorder.log")
    state_path = os.path.join(args.out_dir, "recorder_state.json")
    logger = RecorderLogger(log_path)
    state = StateTracker(
        state_path, args.out_dir, args.stop_file, effective_mode, audio_mode
    )

    stop_requested = threading.Event()

    def _on_signal(signum: int, _frame: Any) -> None:
        logger.info(f"Received signal {signum}; initiating graceful shutdown...")
        stop_requested.set()

    signal.signal(signal.SIGINT, _on_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _on_signal)

    def should_stop() -> bool:
        if stop_requested.is_set():
            return True
        if os.path.exists(args.stop_file):
            logger.info(f"Stop sentinel detected: {args.stop_file}")
            stop_requested.set()
            return True
        if args.max_duration > 0 and (time.monotonic() - run_start) >= args.max_duration:
            logger.info(f"Max duration reached ({args.max_duration:.1f}s); stopping.")
            stop_requested.set()
            return True
        return False

    def interruptible_sleep(seconds: float) -> None:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if should_stop():
                return
            time.sleep(min(0.2, max(0.01, deadline - time.monotonic())))

    ffmpeg_path = resolve_ffmpeg(args.ffmpeg)
    run_start = time.monotonic()
    desk = get_desktop_status()

    logger.info(
        f"Recorder starting pid={os.getpid()} mode={effective_mode} "
        f"out_dir={args.out_dir} fps={args.fps} seg={args.segment_seconds:.0f}s "
        f"min_free={args.min_free_gb:.1f}GB encoder={args.encoder} "
        f"ffmpeg={ffmpeg_path or 'NONE'} audio={audio_mode}"
    )
    if effective_mode == "window":
        logger.info(
            f"Window capture config: backend={args.window_backend} "
            f"processes={proc_names} title={args.window_title!r} "
            f"hwnd={args.hwnd} min_size={min_w}x{min_h}"
        )
    logger.info(
        f"Desktop check: accessible={desk.accessible} "
        f"thread='{desk.thread_desktop}' input='{desk.input_desktop}' "
        f"fg_hwnd={desk.foreground_hwnd} reason='{desk.reason}'"
    )

    state.update(
        status="initializing",
        fps_target=args.fps,
        desktop={
            "accessible": desk.accessible,
            "input_desktop": desk.input_desktop,
            "thread_desktop": desk.thread_desktop,
            "foreground_hwnd": desk.foreground_hwnd,
            "reason": desk.reason,
        },
        free_gb=round(get_free_gb(args.out_dir), 2),
    )

    desktop_capture = DesktopScreenCapture(
        backend_pref=args.backend,
        output_idx=args.output_idx,
        logger=logger,
        self_test=args.self_test,
    )
    window_capture = WindowCapture(
        backend_pref=args.window_backend,
        logger=logger,
    )
    audio_mgr: Optional[AudioLoopbackManager] = (
        None if args.no_audio else AudioLoopbackManager(args.audio_sr, logger)
    )

    segment_index = 0
    total_frames = 0
    reconnect_count = 0
    last_wait_log = 0.0
    last_wait_key = ""
    exit_status = "stopped"
    require_input_desktop = not args.self_test and not args.allow_non_input_desktop

    def log_throttled(key: str, level: str, msg: str) -> None:
        nonlocal last_wait_log, last_wait_key
        now = time.monotonic()
        if key != last_wait_key or (now - last_wait_log) >= 60.0:
            logger.log(level, msg)
            last_wait_log = now
            last_wait_key = key

    try:
        while not should_stop():
            free_gb = get_free_gb(args.out_dir)
            if free_gb < args.min_free_gb:
                msg = (
                    f"Disk space guard triggered: {free_gb:.2f} GB free < "
                    f"{args.min_free_gb:.2f} GB threshold. Stopping cleanly."
                )
                logger.error(msg)
                exit_status = "stopped_low_disk"
                state.update(
                    status=exit_status,
                    free_gb=round(free_gb, 2),
                    last_error=msg,
                )
                break

            if require_input_desktop:
                desk = get_desktop_status()
                if not desk.accessible:
                    log_throttled(
                        f"desk:{desk.reason}",
                        "WARN",
                        f"Waiting for accessible desktop (retry every "
                        f"{args.retry_seconds:.1f}s): {desk.reason}",
                    )
                    state.update(
                        status="waiting_for_desktop",
                        desktop={
                            "accessible": desk.accessible,
                            "input_desktop": desk.input_desktop,
                            "thread_desktop": desk.thread_desktop,
                            "foreground_hwnd": desk.foreground_hwnd,
                            "reason": desk.reason,
                        },
                        free_gb=round(free_gb, 2),
                        last_error=desk.reason,
                        reconnect_count=reconnect_count,
                    )
                    interruptible_sleep(args.retry_seconds)
                    continue

            active_target: Optional[TargetWindowInfo] = None
            active_grabber: Any = desktop_capture

            if effective_mode == "window":
                active_grabber = window_capture
                active_target = find_target_window(
                    process_names=proc_names,
                    window_title=args.window_title,
                    explicit_hwnd=args.hwnd if args.hwnd else None,
                    min_width=min_w,
                    min_height=min_h,
                )
                if active_target is None:
                    reason = (
                        f"Target window not found (processes={proc_names}, "
                        f"title={args.window_title!r}, hwnd={args.hwnd})."
                    )
                    log_throttled(
                        "window:missing",
                        "WARN",
                        f"{reason} Retrying every {args.retry_seconds:.1f}s...",
                    )
                    state.update(
                        status="waiting_for_window",
                        target_window=None,
                        last_error=reason,
                        free_gb=round(free_gb, 2),
                        reconnect_count=reconnect_count,
                    )
                    interruptible_sleep(args.retry_seconds)
                    continue

                if active_target.minimized:
                    reason = (
                        f"Target window '{active_target.title}' "
                        f"({active_target.process_name}, hwnd={active_target.hwnd}) "
                        "is minimized; paused until restored."
                    )
                    log_throttled(f"window:min:{active_target.hwnd}", "INFO", reason)
                    state.update(
                        status="paused_minimized",
                        target_window=active_target.to_dict(),
                        last_error=None,
                        free_gb=round(free_gb, 2),
                        reconnect_count=reconnect_count,
                    )
                    interruptible_sleep(args.retry_seconds)
                    continue

            last_wait_key = ""

            try:
                if effective_mode == "window":
                    assert active_target is not None
                    backend, first_frame = window_capture.open(active_target.hwnd)
                else:
                    backend, first_frame = desktop_capture.open()
            except Exception as exc:  # noqa: BLE001
                reconnect_count += 1
                err_msg = f"Capture init failed ({effective_mode}): {exc}"
                logger.warn(
                    f"{err_msg} (attempt #{reconnect_count}; retrying in "
                    f"{args.retry_seconds:.1f}s)"
                )
                state.update(
                    status="reconnecting",
                    target_window=active_target.to_dict() if active_target else None,
                    last_error=err_msg,
                    reconnect_count=reconnect_count,
                    free_gb=round(get_free_gb(args.out_dir), 2),
                )
                interruptible_sleep(args.retry_seconds)
                continue

            h = int(first_frame.shape[0]) & ~1
            w = int(first_frame.shape[1]) & ~1
            if w < 160 or h < 90 or (
                effective_mode == "window"
                and active_target is not None
                and _user32.IsIconic(active_target.hwnd)
            ):
                active_grabber.close()
                logger.info(
                    f"Skipping tiny/minimized initial frame ({w}x{h}); waiting..."
                )
                state.update(
                    status="paused_minimized",
                    target_window=active_target.to_dict() if active_target else None,
                    current_segment=None,
                    current_audio=None,
                )
                interruptible_sleep(args.retry_seconds)
                continue
            first_frame = np.ascontiguousarray(first_frame[:h, :w, :])

            segment_index += 1
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            base_name = f"{args.prefix}_{stamp}_seg{segment_index:03d}"
            base_path = os.path.join(args.out_dir, base_name)

            writer: Optional[VideoSegmentWriter] = None
            wav_path: Optional[str] = None
            seg_frames = 0
            seg_dup_frames = 0
            seg_t0 = time.perf_counter()
            seg_reason = "completed"

            try:
                writer = VideoSegmentWriter(
                    base_path_no_ext=base_path,
                    width=w,
                    height=h,
                    fps=args.fps,
                    encoder_pref=args.encoder,
                    ffmpeg_path=ffmpeg_path,
                    nvenc_preset=args.nvenc_preset,
                    nvenc_cq=args.nvenc_cq,
                    logger=logger,
                )
                if audio_mgr is not None:
                    wav_path = base_path + ".wav"
                    audio_mgr.start_segment(wav_path)

                win_desc = (
                    f" window={active_target.process_name}(hwnd={active_target.hwnd})"
                    if active_target
                    else ""
                )
                logger.info(
                    f"Segment #{segment_index} started: {os.path.basename(writer.video_path)} "
                    f"[{w}x{h}@{args.fps}fps mode={effective_mode} backend={backend} "
                    f"encoder={writer.encoder_name}{win_desc}]"
                )
                state.update(
                    status="recording",
                    backend=backend,
                    encoder=writer.encoder_name,
                    resolution=f"{w}x{h}",
                    target_window=active_target.to_dict() if active_target else None,
                    current_segment=writer.video_path,
                    current_audio=wav_path,
                    current_segment_bytes=0,
                    current_audio_bytes=0,
                    segment_index=segment_index,
                    segment_frames=0,
                    segment_duplicate_frames=0,
                    segment_effective_fps=0.0,
                    last_error=None,
                    reconnect_count=reconnect_count,
                    free_gb=round(get_free_gb(args.out_dir), 2),
                )

                last_frame = first_frame
                writer.write(last_frame)
                seg_frames = 1
                total_frames += 1

                frame_interval = 1.0 / float(args.fps)
                last_state_update = seg_t0
                last_desktop_check = seg_t0
                last_disk_check = seg_t0
                last_heartbeat = seg_t0

                while not should_stop():
                    now = time.perf_counter()
                    elapsed = now - seg_t0

                    if elapsed >= args.segment_seconds:
                        seg_reason = "segment_rotation"
                        logger.info(
                            f"Segment #{segment_index} reached {args.segment_seconds:.0f}s; "
                            "rotating cleanly..."
                        )
                        break

                    if require_input_desktop and (now - last_desktop_check) >= 1.0:
                        last_desktop_check = now
                        desk = get_desktop_status()
                        if not desk.accessible:
                            reconnect_count += 1
                            seg_reason = f"desktop_lost: {desk.reason}"
                            logger.warn(
                                f"Desktop became inaccessible mid-segment: {desk.reason}; "
                                "flushing segment and reconnecting..."
                            )
                            break

                    if (now - last_disk_check) >= 10.0:
                        last_disk_check = now
                        free_gb = get_free_gb(args.out_dir)
                        if free_gb < args.min_free_gb:
                            seg_reason = "low_disk_space"
                            logger.error(
                                f"Low disk space during recording ({free_gb:.2f} GB < "
                                f"{args.min_free_gb:.2f} GB); flushing and stopping."
                            )
                            exit_status = "stopped_low_disk"
                            stop_requested.set()
                            break

                    grab_status, grabbed = active_grabber.grab()
                    if grab_status == "minimized":
                        seg_reason = "paused_minimized"
                        logger.info(
                            "Target window minimized; flushing segment cleanly and "
                            "pausing until restored..."
                        )
                        break
                    if grab_status == "closed":
                        seg_reason = "window_closed"
                        logger.warn(
                            "Target window closed or hidden; flushing segment cleanly "
                            "and waiting for window..."
                        )
                        break
                    if grab_status != "ok":
                        reconnect_count += 1
                        seg_reason = "capture_lost"
                        logger.warn(
                            f"Capture backend ({backend}) lost access; flushing segment "
                            "and reconnecting..."
                        )
                        break

                    if grabbed is not None:
                        gh = int(grabbed.shape[0]) & ~1
                        gw = int(grabbed.shape[1]) & ~1
                        if gh != h or gw != w:
                            seg_reason = f"resolution_change:{w}x{h}->{gw}x{gh}"
                            logger.info(
                                f"Target dimensions changed ({seg_reason}); rotating segment."
                            )
                            break
                        last_frame = np.ascontiguousarray(grabbed[:h, :w, :])
                        is_dup = False
                    else:
                        is_dup = True

                    # Constant-frame-rate pacing aligned to wall-clock
                    target_frames = int(elapsed * args.fps) + 1
                    frames_to_write = max(1, min(target_frames - seg_frames, 3))
                    if target_frames - seg_frames > args.fps:
                        seg_t0 = now - (seg_frames * frame_interval)
                        frames_to_write = 1

                    for i in range(frames_to_write):
                        writer.write(last_frame)
                        seg_frames += 1
                        total_frames += 1
                        if is_dup or i > 0:
                            seg_dup_frames += 1

                    now_after = time.perf_counter()
                    if (now_after - last_state_update) >= 2.0:
                        last_state_update = now_after
                        v_bytes = (
                            os.path.getsize(writer.video_path)
                            if os.path.exists(writer.video_path)
                            else 0
                        )
                        a_bytes = (
                            os.path.getsize(wav_path)
                            if (wav_path and os.path.exists(wav_path))
                            else 0
                        )
                        eff_fps = seg_frames / max(now_after - seg_t0, 1e-6)
                        state.update(
                            status="recording",
                            current_segment_bytes=v_bytes,
                            current_audio_bytes=a_bytes,
                            segment_frames=seg_frames,
                            segment_duplicate_frames=seg_dup_frames,
                            segment_effective_fps=round(eff_fps, 2),
                            total_frames=total_frames,
                            free_gb=round(get_free_gb(args.out_dir), 2),
                        )

                    if (now_after - last_heartbeat) >= 60.0:
                        last_heartbeat = now_after
                        v_mb = (
                            os.path.getsize(writer.video_path) / 1e6
                            if os.path.exists(writer.video_path)
                            else 0.0
                        )
                        eff_fps = seg_frames / max(now_after - seg_t0, 1e-6)
                        logger.info(
                            f"Heartbeat seg#{segment_index}: {seg_frames} frames "
                            f"({eff_fps:.1f} fps, dup={seg_dup_frames}), "
                            f"{v_mb:.1f} MB, free={get_free_gb(args.out_dir):.1f} GB"
                        )

                    next_frame_t = seg_t0 + (seg_frames * frame_interval)
                    sleep_s = next_frame_t - time.perf_counter()
                    if sleep_s > 0:
                        time.sleep(min(sleep_s, 0.05))

                if should_stop() and seg_reason == "completed":
                    seg_reason = "stop_requested"

            except Exception as exc:  # noqa: BLE001
                reconnect_count += 1
                seg_reason = f"error:{type(exc).__name__}:{exc}"
                logger.error(f"Segment #{segment_index} error: {exc}")
                state.update(last_error=str(exc), reconnect_count=reconnect_count)
            finally:
                if audio_mgr is not None:
                    audio_mgr.stop_segment(timeout=5.0)
                if writer is not None:
                    writer.close()
                active_grabber.close()

                seg_elapsed = max(time.perf_counter() - seg_t0, 1e-6)
                v_path = writer.video_path if writer is not None else None
                a_path = wav_path
                v_bytes = (
                    os.path.getsize(v_path)
                    if (v_path and os.path.exists(v_path))
                    else 0
                )
                a_bytes = (
                    os.path.getsize(a_path)
                    if (a_path and os.path.exists(a_path))
                    else 0
                )
                eff_fps = seg_frames / seg_elapsed
                logger.info(
                    f"Segment #{segment_index} finalized ({seg_reason}): "
                    f"{os.path.basename(v_path) if v_path else 'none'} "
                    f"frames={seg_frames} dup={seg_dup_frames} "
                    f"dur={seg_elapsed:.1f}s eff_fps={eff_fps:.1f} "
                    f"video={v_bytes / 1e6:.2f}MB audio={a_bytes / 1e6:.2f}MB"
                )
                if v_path and v_bytes == 0:
                    # Remove empty 0-byte video / empty 44-byte WAV stub from aborted start
                    try:
                        if os.path.exists(v_path):
                            os.remove(v_path)
                        if a_path and os.path.exists(a_path) and a_bytes <= 44:
                            os.remove(a_path)
                    except OSError:
                        pass
                elif v_path:
                    state.add_completed_segment(
                        {
                            "index": segment_index,
                            "mode": effective_mode,
                            "backend": backend,
                            "video": v_path,
                            "audio": a_path if (a_path and a_bytes > 44) else None,
                            "video_bytes": v_bytes,
                            "audio_bytes": a_bytes,
                            "frames": seg_frames,
                            "duration_s": round(seg_elapsed, 2),
                            "effective_fps": round(eff_fps, 2),
                            "reason": seg_reason,
                            "closed_at": datetime.now().isoformat(timespec="seconds"),
                        }
                    )
                state.update(
                    current_segment_bytes=v_bytes,
                    current_audio_bytes=a_bytes,
                    segment_frames=seg_frames,
                    segment_duplicate_frames=seg_dup_frames,
                    segment_effective_fps=round(eff_fps, 2),
                    total_frames=total_frames,
                    free_gb=round(get_free_gb(args.out_dir), 2),
                )

            if should_stop():
                break

            if seg_reason == "paused_minimized":
                state.update(status="paused_minimized", current_segment=None, current_audio=None)
                interruptible_sleep(args.retry_seconds)
            elif seg_reason == "window_closed":
                state.update(
                    status="waiting_for_window",
                    target_window=None,
                    current_segment=None,
                    current_audio=None,
                )
                interruptible_sleep(args.retry_seconds)
            elif seg_reason not in ("segment_rotation", "completed") and not seg_reason.startswith(
                "resolution_change:"
            ):
                state.update(status="reconnecting", last_error=seg_reason)
                interruptible_sleep(args.retry_seconds)

    finally:
        if audio_mgr is not None:
            audio_mgr.shutdown(timeout=5.0)
        window_capture.close()
        desktop_capture.close()
        if os.path.exists(args.stop_file):
            try:
                os.remove(args.stop_file)
            except OSError:
                pass
        state.update(
            status=exit_status,
            current_segment=None,
            current_audio=None,
            total_frames=total_frames,
            free_gb=round(get_free_gb(args.out_dir), 2),
        )
        logger.info(
            f"Recorder exited cleanly (status={exit_status}, "
            f"segments={segment_index}, total_frames={total_frames})."
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
