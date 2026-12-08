"""Single-window capture backends for occluded DX11/DX12 game recording.

Supports:
1. Primary: Pure-ctypes/comtypes Windows Graphics Capture (WGC) using
   IGraphicsCaptureItemInterop::CreateForWindow +
   Direct3D11CaptureFramePool::CreateFreeThreaded + D3D11 staging copy.
   Captures GPU-accelerated DX11/DX12 windows at 30+ FPS even when covered
   by other windows, with zero third-party winrt/winsdk packages.
2. Fallback: Win32 PrintWindow(hwnd, hdc, PW_RENDERFULLCONTENT=2 /
   PW_CLIENTONLY|PW_RENDERFULLCONTENT=3). Captures occluded DWM-composed
   windows without any foreground window bleed.

By design, WindowCapture NEVER falls back to full-desktop capture so other
windows (browser, IDE, chat, etc.) can never leak into a single-window recording.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import gc
import os
import sys
import time
from dataclasses import dataclass
from typing import Any, Optional, Sequence

import cv2
import numpy as np

# Ensure comtypes initializes MTA when imported from this module.
if not hasattr(sys, "coinit_flags"):
    sys.coinit_flags = 0  # COINIT_MULTITHREADED

import comtypes  # noqa: E402

from dxcam._libs.d3d11 import (  # noqa: E402
    D3D11_BOX,
    D3D11_CPU_ACCESS_READ,
    D3D11_TEXTURE2D_DESC,
    D3D11_USAGE_STAGING,
    DXGI_FORMAT_B8G8R8A8_UNORM,
    ID3D11Device,
    ID3D11DeviceContext,
    ID3D11Multithread,
    ID3D11Texture2D,
)
from dxcam._libs.dxgi import (  # noqa: E402
    DXGI_MAPPED_RECT,
    IDXGIDevice,
    IDXGISurface,
)

# --- Win32 constants & declarations ---
PW_CLIENTONLY = 0x00000001
PW_RENDERFULLCONTENT = 0x00000002
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
GW_OWNER = 4
DXGI_MAP_READ = 1
D3D_DRIVER_TYPE_HARDWARE = 1
D3D11_CREATE_DEVICE_BGRA_SUPPORT = 0x20
D3D11_SDK_VERSION = 7
RO_INIT_MULTITHREADED = 1
DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = ctypes.c_void_p(-4)

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_combase = ctypes.WinDLL("combase", use_last_error=True)
_d3d11_dll = ctypes.WinDLL("d3d11", use_last_error=True)

_WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

_user32.EnumWindows.argtypes = [_WNDENUMPROC, wt.LPARAM]
_user32.EnumWindows.restype = wt.BOOL
_user32.IsWindow.argtypes = [wt.HWND]
_user32.IsWindow.restype = wt.BOOL
_user32.IsWindowVisible.argtypes = [wt.HWND]
_user32.IsWindowVisible.restype = wt.BOOL
_user32.IsIconic.argtypes = [wt.HWND]
_user32.IsIconic.restype = wt.BOOL
_user32.GetWindow.argtypes = [wt.HWND, wt.UINT]
_user32.GetWindow.restype = wt.HWND
_user32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
_user32.GetWindowRect.restype = wt.BOOL
_user32.GetClientRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
_user32.GetClientRect.restype = wt.BOOL
_user32.GetWindowTextLengthW.argtypes = [wt.HWND]
_user32.GetWindowTextLengthW.restype = ctypes.c_int
_user32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
_user32.GetWindowTextW.restype = ctypes.c_int
_user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
_user32.GetWindowThreadProcessId.restype = wt.DWORD
_user32.GetWindowDC.argtypes = [wt.HWND]
_user32.GetWindowDC.restype = wt.HDC
_user32.GetDC.argtypes = [wt.HWND]
_user32.GetDC.restype = wt.HDC
_user32.ReleaseDC.argtypes = [wt.HWND, wt.HDC]
_user32.ReleaseDC.restype = ctypes.c_int
_user32.PrintWindow.argtypes = [wt.HWND, wt.HDC, wt.UINT]
_user32.PrintWindow.restype = wt.BOOL

_gdi32.CreateCompatibleDC.argtypes = [wt.HDC]
_gdi32.CreateCompatibleDC.restype = wt.HDC
_gdi32.DeleteDC.argtypes = [wt.HDC]
_gdi32.DeleteDC.restype = wt.BOOL
_gdi32.SelectObject.argtypes = [wt.HDC, wt.HGDIOBJ]
_gdi32.SelectObject.restype = wt.HGDIOBJ
_gdi32.DeleteObject.argtypes = [wt.HGDIOBJ]
_gdi32.DeleteObject.restype = wt.BOOL

_kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
_kernel32.OpenProcess.restype = wt.HANDLE
_kernel32.CloseHandle.argtypes = [wt.HANDLE]
_kernel32.CloseHandle.restype = wt.BOOL
_kernel32.QueryFullProcessImageNameW.argtypes = [
    wt.HANDLE,
    wt.DWORD,
    wt.LPWSTR,
    ctypes.POINTER(wt.DWORD),
]
_kernel32.QueryFullProcessImageNameW.restype = wt.BOOL

_combase.RoInitialize.argtypes = [wt.DWORD]
_combase.RoInitialize.restype = ctypes.c_long
_combase.WindowsCreateString.argtypes = [
    wt.LPCWSTR,
    wt.UINT,
    ctypes.POINTER(ctypes.c_void_p),
]
_combase.WindowsCreateString.restype = ctypes.c_long
_combase.WindowsDeleteString.argtypes = [ctypes.c_void_p]
_combase.WindowsDeleteString.restype = ctypes.c_long
_combase.RoGetActivationFactory.argtypes = [
    ctypes.c_void_p,
    ctypes.POINTER(comtypes.GUID),
    ctypes.POINTER(ctypes.c_void_p),
]
_combase.RoGetActivationFactory.restype = ctypes.c_long

_d3d11_dll.CreateDirect3D11DeviceFromDXGIDevice.argtypes = [
    ctypes.c_void_p,
    ctypes.POINTER(ctypes.c_void_p),
]
_d3d11_dll.CreateDirect3D11DeviceFromDXGIDevice.restype = ctypes.c_long


def enable_dpi_awareness() -> None:
    """Enable Per-Monitor V2 DPI awareness so window sizes are physical pixels."""
    try:
        fn = _user32.SetProcessDpiAwarenessContext
        fn.argtypes = [ctypes.c_void_p]
        fn.restype = wt.BOOL
        if fn(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2):
            return
    except Exception:  # noqa: BLE001
        pass
    try:
        _user32.SetProcessDPIAware()
    except Exception:  # noqa: BLE001
        pass


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wt.DWORD),
        ("biWidth", wt.LONG),
        ("biHeight", wt.LONG),
        ("biPlanes", wt.WORD),
        ("biBitCount", wt.WORD),
        ("biCompression", wt.DWORD),
        ("biSizeImage", wt.DWORD),
        ("biXPelsPerMeter", wt.LONG),
        ("biYPelsPerMeter", wt.LONG),
        ("biClrUsed", wt.DWORD),
        ("biClrImportant", wt.DWORD),
    ]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [
        ("bmiHeader", _BITMAPINFOHEADER),
        ("bmiColors", wt.DWORD * 3),
    ]


_gdi32.CreateDIBSection.argtypes = [
    wt.HDC,
    ctypes.POINTER(_BITMAPINFO),
    wt.UINT,
    ctypes.POINTER(ctypes.c_void_p),
    wt.HANDLE,
    wt.DWORD,
]
_gdi32.CreateDIBSection.restype = wt.HBITMAP


# --- WinRT / WGC COM interfaces ---
class _SizeInt32(ctypes.Structure):
    _fields_ = [
        ("Width", ctypes.c_int32),
        ("Height", ctypes.c_int32),
    ]


class _IInspectable(comtypes.IUnknown):
    _iid_ = comtypes.GUID("{AF86E2E0-B12D-4C6A-9C5A-D7AA65101E90}")
    _methods_ = [
        comtypes.STDMETHOD(
            comtypes.HRESULT,
            "GetIids",
            [ctypes.POINTER(wt.ULONG), ctypes.POINTER(ctypes.c_void_p)],
        ),
        comtypes.STDMETHOD(
            comtypes.HRESULT,
            "GetRuntimeClassName",
            [ctypes.POINTER(ctypes.c_void_p)],
        ),
        comtypes.STDMETHOD(
            comtypes.HRESULT,
            "GetTrustLevel",
            [ctypes.POINTER(ctypes.c_int)],
        ),
    ]


class _IClosable(_IInspectable):
    _iid_ = comtypes.GUID("{30D5A829-7FA4-4026-83BB-D75BAE4EA99E}")
    _methods_ = [
        comtypes.STDMETHOD(comtypes.HRESULT, "Close", []),
    ]


class _IGraphicsCaptureItem(_IInspectable):
    _iid_ = comtypes.GUID("{79C3F95B-31F7-4EC2-A464-632EF5D30760}")
    _methods_ = [
        comtypes.STDMETHOD(
            comtypes.HRESULT, "get_DisplayName", [ctypes.POINTER(ctypes.c_void_p)]
        ),
        comtypes.STDMETHOD(
            comtypes.HRESULT, "get_Size", [ctypes.POINTER(_SizeInt32)]
        ),
    ]


class _IGraphicsCaptureItemInterop(comtypes.IUnknown):
    _iid_ = comtypes.GUID("{3628E81B-3CAC-4C60-B7F4-23CE0E0C3356}")
    _methods_ = [
        comtypes.STDMETHOD(
            comtypes.HRESULT,
            "CreateForWindow",
            [
                wt.HWND,
                ctypes.POINTER(comtypes.GUID),
                ctypes.POINTER(ctypes.c_void_p),
            ],
        ),
        comtypes.STDMETHOD(
            comtypes.HRESULT,
            "CreateForMonitor",
            [
                wt.HMONITOR,
                ctypes.POINTER(comtypes.GUID),
                ctypes.POINTER(ctypes.c_void_p),
            ],
        ),
    ]


class _IDirect3DDevice(_IInspectable):
    _iid_ = comtypes.GUID("{A37624AB-8D5F-4650-9D3E-9EAE3D9BC670}")
    _methods_ = [
        comtypes.STDMETHOD(comtypes.HRESULT, "Trim", []),
    ]


class _IDirect3DSurface(_IInspectable):
    _iid_ = comtypes.GUID("{0BF4A146-13C1-4694-BEE3-7ABF15EA5863}")
    _methods_ = []


class _IDirect3DDxgiInterfaceAccess(comtypes.IUnknown):
    _iid_ = comtypes.GUID("{A9B3D012-3DF2-4EE3-B8D1-8695F457D3C1}")
    _methods_ = [
        comtypes.STDMETHOD(
            comtypes.HRESULT,
            "GetInterface",
            [ctypes.POINTER(comtypes.GUID), ctypes.POINTER(ctypes.c_void_p)],
        ),
    ]


class _IDirect3D11CaptureFrame(_IInspectable):
    _iid_ = comtypes.GUID("{FA50C623-38DA-4B32-ACF3-FA9734AD800E}")
    _methods_ = [
        comtypes.STDMETHOD(
            comtypes.HRESULT,
            "get_Surface",
            [ctypes.POINTER(ctypes.POINTER(_IDirect3DSurface))],
        ),
        comtypes.STDMETHOD(
            comtypes.HRESULT,
            "get_SystemRelativeTime",
            [ctypes.POINTER(ctypes.c_int64)],
        ),
        comtypes.STDMETHOD(
            comtypes.HRESULT,
            "get_ContentSize",
            [ctypes.POINTER(_SizeInt32)],
        ),
    ]


class _IGraphicsCaptureSession(_IInspectable):
    _iid_ = comtypes.GUID("{814E42A9-F70F-4AD7-939B-FDDCC6EB880D}")
    _methods_ = [
        comtypes.STDMETHOD(comtypes.HRESULT, "StartCapture", []),
    ]


class _IGraphicsCaptureSession2(_IInspectable):
    _iid_ = comtypes.GUID("{2C39AE40-7D2E-5044-804E-8B6799D4CF9E}")
    _methods_ = [
        comtypes.STDMETHOD(
            comtypes.HRESULT,
            "get_IsCursorCaptureEnabled",
            [ctypes.POINTER(ctypes.c_ubyte)],
        ),
        comtypes.STDMETHOD(
            comtypes.HRESULT,
            "put_IsCursorCaptureEnabled",
            [ctypes.c_ubyte],
        ),
    ]


class _IGraphicsCaptureSession3(_IInspectable):
    _iid_ = comtypes.GUID("{F2CDD966-22AE-5EA1-9596-3A289344C3BE}")
    _methods_ = [
        comtypes.STDMETHOD(
            comtypes.HRESULT,
            "get_IsBorderRequired",
            [ctypes.POINTER(ctypes.c_ubyte)],
        ),
        comtypes.STDMETHOD(
            comtypes.HRESULT,
            "put_IsBorderRequired",
            [ctypes.c_ubyte],
        ),
    ]


class _IGraphicsCaptureSessionStatics(_IInspectable):
    _iid_ = comtypes.GUID("{2224A540-5974-49AA-B232-0882536F4CB5}")
    _methods_ = [
        comtypes.STDMETHOD(
            comtypes.HRESULT, "IsSupported", [ctypes.POINTER(ctypes.c_ubyte)]
        ),
    ]


class _IDirect3D11CaptureFramePool(_IInspectable):
    _iid_ = comtypes.GUID("{24EB6D22-1975-422E-82E7-780DBD8DDF24}")
    _methods_ = [
        comtypes.STDMETHOD(
            comtypes.HRESULT,
            "Recreate",
            [
                ctypes.POINTER(_IDirect3DDevice),
                ctypes.c_int32,
                ctypes.c_int32,
                _SizeInt32,
            ],
        ),
        comtypes.STDMETHOD(
            comtypes.HRESULT,
            "TryGetNextFrame",
            [ctypes.POINTER(ctypes.POINTER(_IDirect3D11CaptureFrame))],
        ),
        comtypes.STDMETHOD(
            comtypes.HRESULT,
            "add_FrameArrived",
            [ctypes.c_void_p, ctypes.POINTER(ctypes.c_int64)],
        ),
        comtypes.STDMETHOD(
            comtypes.HRESULT,
            "remove_FrameArrived",
            [ctypes.c_int64],
        ),
        comtypes.STDMETHOD(
            comtypes.HRESULT,
            "CreateCaptureSession",
            [
                ctypes.POINTER(_IGraphicsCaptureItem),
                ctypes.POINTER(ctypes.POINTER(_IGraphicsCaptureSession)),
            ],
        ),
    ]


class _IDirect3D11CaptureFramePoolStatics2(_IInspectable):
    _iid_ = comtypes.GUID("{589B103F-6BBC-5DF5-A991-02E28B3B66D5}")
    _methods_ = [
        comtypes.STDMETHOD(
            comtypes.HRESULT,
            "CreateFreeThreaded",
            [
                ctypes.POINTER(_IDirect3DDevice),
                ctypes.c_int32,
                ctypes.c_int32,
                _SizeInt32,
                ctypes.POINTER(ctypes.POINTER(_IDirect3D11CaptureFramePool)),
            ],
        ),
    ]


# --- Window discovery & metadata ---
@dataclass
class TargetWindowInfo:
    hwnd: int
    pid: int
    process_name: str
    title: str
    width: int
    height: int
    minimized: bool
    rect: tuple[int, int, int, int]

    def to_dict(self) -> dict[str, Any]:
        return {
            "hwnd": self.hwnd,
            "pid": self.pid,
            "process_name": self.process_name,
            "title": self.title,
            "width": self.width,
            "height": self.height,
            "minimized": self.minimized,
            "rect": list(self.rect),
        }


def get_process_name_for_pid(pid: int) -> str:
    """Return executable basename (e.g. 'CivilizationVI.exe') for PID."""
    if pid <= 0:
        return ""
    handle = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if handle:
        try:
            buf = ctypes.create_unicode_buffer(1024)
            size = wt.DWORD(len(buf))
            if _kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return os.path.basename(buf.value)
        finally:
            _kernel32.CloseHandle(handle)
    try:
        import psutil

        return psutil.Process(pid).name()
    except Exception:  # noqa: BLE001
        return ""


def get_window_title(hwnd: int) -> str:
    length = _user32.GetWindowTextLengthW(hwnd)
    if length <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 1)
    _user32.GetWindowTextW(hwnd, buf, length + 1)
    return buf.value


def inspect_window(hwnd: int) -> Optional[TargetWindowInfo]:
    """Inspect a specific HWND. Returns None if it no longer exists."""
    if not hwnd or not _user32.IsWindow(hwnd):
        return None
    pid = wt.DWORD(0)
    _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    proc_name = get_process_name_for_pid(int(pid.value))
    title = get_window_title(hwnd)
    minimized = bool(_user32.IsIconic(hwnd))
    rect = wt.RECT()
    _user32.GetWindowRect(hwnd, ctypes.byref(rect))
    w = max(0, int(rect.right - rect.left))
    h = max(0, int(rect.bottom - rect.top))
    return TargetWindowInfo(
        hwnd=int(hwnd),
        pid=int(pid.value),
        process_name=proc_name,
        title=title,
        width=w,
        height=h,
        minimized=minimized,
        rect=(int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)),
    )


def find_target_window(
    *,
    process_names: Sequence[str] = ("CivilizationVI.exe", "CivilizationVI_DX12.exe"),
    window_title: Optional[str] = None,
    explicit_hwnd: Optional[int] = None,
    min_width: int = 640,
    min_height: int = 360,
) -> Optional[TargetWindowInfo]:
    """Find the best visible top-level window matching the target game.

    If a matching window is currently minimized (IsIconic), returns it with
    minimized=True so the caller pauses cleanly instead of capturing anything else.
    """
    if explicit_hwnd:
        info = inspect_window(int(explicit_hwnd))
        if info is None or not _user32.IsWindowVisible(info.hwnd):
            return None
        return info

    wanted_procs = {p.strip().lower() for p in process_names if p.strip()}
    title_sub = window_title.strip().lower() if window_title else None

    normal_candidates: list[TargetWindowInfo] = []
    minimized_candidates: list[TargetWindowInfo] = []

    def _callback(hwnd: int, _lparam: int) -> bool:
        if not _user32.IsWindowVisible(hwnd):
            return True
        # Skip owned tool/popup windows
        if _user32.GetWindow(hwnd, GW_OWNER):
            return True

        pid = wt.DWORD(0)
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        proc_name = get_process_name_for_pid(int(pid.value))
        proc_lower = proc_name.lower()

        if wanted_procs and proc_lower not in wanted_procs:
            return True

        title = get_window_title(hwnd)
        if title_sub and title_sub not in title.lower():
            return True

        minimized = bool(_user32.IsIconic(hwnd))
        rect = wt.RECT()
        _user32.GetWindowRect(hwnd, ctypes.byref(rect))
        w = max(0, int(rect.right - rect.left))
        h = max(0, int(rect.bottom - rect.top))

        info = TargetWindowInfo(
            hwnd=int(hwnd),
            pid=int(pid.value),
            process_name=proc_name,
            title=title,
            width=w,
            height=h,
            minimized=minimized,
            rect=(int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)),
        )
        if minimized:
            minimized_candidates.append(info)
        elif w >= min_width and h >= min_height:
            normal_candidates.append(info)
        return True

    cb = _WNDENUMPROC(_callback)
    _user32.EnumWindows(cb, 0)

    if normal_candidates:
        normal_candidates.sort(key=lambda x: x.width * x.height, reverse=True)
        return normal_candidates[0]
    if minimized_candidates:
        return minimized_candidates[0]
    return None


def _ensure_even_bgr(frame: np.ndarray) -> np.ndarray:
    """Crop at most 1px right/bottom so width & height are even for H.264 yuv420p."""
    h, w = frame.shape[:2]
    eh = h & ~1
    ew = w & ~1
    if eh < 2 or ew < 2:
        raise RuntimeError(f"Captured frame too small: {w}x{h}")
    if eh != h or ew != w:
        return np.ascontiguousarray(frame[:eh, :ew, :])
    return np.ascontiguousarray(frame)


def _get_activation_factory(class_name: str, iface: type) -> Any:
    hs = ctypes.c_void_p()
    hr = _combase.WindowsCreateString(class_name, len(class_name), ctypes.byref(hs))
    if hr != 0:
        raise OSError(f"WindowsCreateString({class_name}) failed: 0x{hr & 0xFFFFFFFF:08X}")
    try:
        ptr = ctypes.POINTER(iface)()
        hr = _combase.RoGetActivationFactory(
            hs,
            ctypes.byref(iface._iid_),
            ctypes.cast(ctypes.byref(ptr), ctypes.POINTER(ctypes.c_void_p)),
        )
        if hr != 0 or not bool(ptr):
            raise OSError(
                f"RoGetActivationFactory({class_name}) failed: 0x{hr & 0xFFFFFFFF:08X}"
            )
        return ptr
    finally:
        _combase.WindowsDeleteString(hs)


def _close_winrt(obj: Any) -> None:
    if obj is None:
        return
    try:
        if bool(obj):
            closable = obj.QueryInterface(_IClosable)
            closable.Close()
    except Exception:  # noqa: BLE001
        pass


class WgcWindowCapture:
    """Pure-ctypes/comtypes Windows Graphics Capture (WGC) for a single HWND."""

    def __init__(self, logger: Any) -> None:
        self.logger = logger
        self.hwnd: int = 0
        self._dev: Any = None
        self._ctx: Any = None
        self._multithread: Any = None
        self._winrt_dev: Any = None
        self._item: Any = None
        self._pool: Any = None
        self._session: Any = None
        self._staging: Any = None
        self._staging_key: Optional[tuple[int, int, int]] = None
        self._pool_w: int = 0
        self._pool_h: int = 0

    def open(self, hwnd: int, initial_wait_s: float = 2.0) -> np.ndarray:
        self.close()
        self.hwnd = int(hwnd)

        # Ensure WinRT MTA initialized (S_OK=0, S_FALSE=1, RPC_E_CHANGED_MODE ok)
        _combase.RoInitialize(RO_INIT_MULTITHREADED)

        # Verify OS supports WGC
        sess_stat = _get_activation_factory(
            "Windows.Graphics.Capture.GraphicsCaptureSession",
            _IGraphicsCaptureSessionStatics,
        )
        supported = ctypes.c_ubyte(0)
        sess_stat.IsSupported(ctypes.byref(supported))
        if not supported.value:
            raise RuntimeError("Windows Graphics Capture is not supported on this OS")

        # Create hardware D3D11 device + multithread protection
        dev = ctypes.POINTER(ID3D11Device)()
        ctx = ctypes.POINTER(ID3D11DeviceContext)()
        feature_level = ctypes.c_uint(0)
        hr = _d3d11_dll.D3D11CreateDevice(
            None,
            D3D_DRIVER_TYPE_HARDWARE,
            None,
            D3D11_CREATE_DEVICE_BGRA_SUPPORT,
            None,
            0,
            D3D11_SDK_VERSION,
            ctypes.byref(dev),
            ctypes.byref(feature_level),
            ctypes.byref(ctx),
        )
        if hr != 0 or not bool(dev) or not bool(ctx):
            raise RuntimeError(f"D3D11CreateDevice failed: 0x{hr & 0xFFFFFFFF:08X}")
        self._dev = dev
        self._ctx = ctx

        try:
            mt = ctx.QueryInterface(ID3D11Multithread)
            mt.SetMultithreadProtected(True)
            self._multithread = mt
        except Exception:  # noqa: BLE001
            self._multithread = None

        dxgi_dev = dev.QueryInterface(IDXGIDevice)
        insp = ctypes.POINTER(_IInspectable)()
        hr = _d3d11_dll.CreateDirect3D11DeviceFromDXGIDevice(
            dxgi_dev,
            ctypes.cast(ctypes.byref(insp), ctypes.POINTER(ctypes.c_void_p)),
        )
        if hr != 0 or not bool(insp):
            raise RuntimeError(
                f"CreateDirect3D11DeviceFromDXGIDevice failed: 0x{hr & 0xFFFFFFFF:08X}"
            )
        self._winrt_dev = insp.QueryInterface(_IDirect3DDevice)

        # Bind target HWND via IGraphicsCaptureItemInterop::CreateForWindow
        interop = _get_activation_factory(
            "Windows.Graphics.Capture.GraphicsCaptureItem",
            _IGraphicsCaptureItemInterop,
        )
        item = ctypes.POINTER(_IGraphicsCaptureItem)()
        interop.CreateForWindow(
            self.hwnd,
            ctypes.byref(_IGraphicsCaptureItem._iid_),
            ctypes.cast(ctypes.byref(item), ctypes.POINTER(ctypes.c_void_p)),
        )
        if not bool(item):
            raise RuntimeError(f"CreateForWindow(hwnd={self.hwnd}) returned null item")
        self._item = item

        sz = _SizeInt32()
        item.get_Size(ctypes.byref(sz))
        if sz.Width < 160 or sz.Height < 90:
            raise RuntimeError(
                f"WGC item has too-small/minimized size {sz.Width}x{sz.Height} for hwnd={self.hwnd}"
            )
        self._pool_w = int(sz.Width)
        self._pool_h = int(sz.Height)

        pool_statics = _get_activation_factory(
            "Windows.Graphics.Capture.Direct3D11CaptureFramePool",
            _IDirect3D11CaptureFramePoolStatics2,
        )
        pool = ctypes.POINTER(_IDirect3D11CaptureFramePool)()
        pool_statics.CreateFreeThreaded(
            self._winrt_dev,
            DXGI_FORMAT_B8G8R8A8_UNORM,
            2,
            sz,
            ctypes.byref(pool),
        )
        if not bool(pool):
            raise RuntimeError("CreateFreeThreaded returned null frame pool")
        self._pool = pool

        session = ctypes.POINTER(_IGraphicsCaptureSession)()
        pool.CreateCaptureSession(item, ctypes.byref(session))
        if not bool(session):
            raise RuntimeError("CreateCaptureSession returned null session")
        self._session = session

        # Best-effort optional Win10 2004+ / Win11 session properties
        try:
            s2 = session.QueryInterface(_IGraphicsCaptureSession2)
            s2.put_IsCursorCaptureEnabled(1)
        except Exception:  # noqa: BLE001
            pass
        try:
            s3 = session.QueryInterface(_IGraphicsCaptureSession3)
            s3.put_IsBorderRequired(0)
        except Exception:  # noqa: BLE001
            pass

        session.StartCapture()

        # Wait briefly for the initial frame
        deadline = time.monotonic() + initial_wait_s
        while time.monotonic() < deadline:
            status, frame = self.grab()
            if status != "ok":
                self.close()
                raise RuntimeError(f"Target window became {status} during WGC startup")
            if frame is not None:
                return frame
            time.sleep(0.02)

        self.close()
        raise RuntimeError(
            f"WGC produced no initial frame within {initial_wait_s:.1f}s for hwnd={hwnd}"
        )

    def _ensure_staging(self, width: int, height: int, fmt: int) -> Any:
        key = (width, height, fmt)
        if self._staging is not None and self._staging_key == key:
            return self._staging
        self._staging = None
        desc = D3D11_TEXTURE2D_DESC()
        desc.Width = width
        desc.Height = height
        desc.MipLevels = 1
        desc.ArraySize = 1
        desc.Format = fmt
        desc.SampleDesc.Count = 1
        desc.SampleDesc.Quality = 0
        desc.Usage = D3D11_USAGE_STAGING
        desc.BindFlags = 0
        desc.CPUAccessFlags = D3D11_CPU_ACCESS_READ
        desc.MiscFlags = 0
        staging = ctypes.POINTER(ID3D11Texture2D)()
        self._dev.CreateTexture2D(ctypes.byref(desc), None, ctypes.byref(staging))
        self._staging = staging
        self._staging_key = key
        return staging

    def grab(self) -> tuple[str, Optional[np.ndarray]]:
        """Return (status, frame_or_none).

        status in {'ok', 'minimized', 'closed', 'error'}.
        ('ok', None) means no new frame since last grab (window static).
        """
        if not self.hwnd or not _user32.IsWindow(self.hwnd):
            return "closed", None
        if _user32.IsIconic(self.hwnd):
            return "minimized", None
        if not _user32.IsWindowVisible(self.hwnd):
            return "closed", None
        if self._pool is None:
            return "error", None

        latest_frame = None
        try:
            # Drain queued frames so we always read the freshest one
            for _ in range(4):
                nxt = ctypes.POINTER(_IDirect3D11CaptureFrame)()
                self._pool.TryGetNextFrame(ctypes.byref(nxt))
                if not bool(nxt):
                    break
                if latest_frame is not None:
                    _close_winrt(latest_frame)
                latest_frame = nxt

            if latest_frame is None:
                return "ok", None

            csz = _SizeInt32()
            latest_frame.get_ContentSize(ctypes.byref(csz))
            cw, ch = int(csz.Width), int(csz.Height)
            if cw < 2 or ch < 2:
                return "ok", None

            # Recreate pool if window was resized
            if cw != self._pool_w or ch != self._pool_h:
                self._pool.Recreate(
                    self._winrt_dev,
                    DXGI_FORMAT_B8G8R8A8_UNORM,
                    2,
                    csz,
                )
                self._pool_w, self._pool_h = cw, ch

            surf = ctypes.POINTER(_IDirect3DSurface)()
            latest_frame.get_Surface(ctypes.byref(surf))
            access = surf.QueryInterface(_IDirect3DDxgiInterfaceAccess)
            tex = ctypes.POINTER(ID3D11Texture2D)()
            access.GetInterface(
                ctypes.byref(ID3D11Texture2D._iid_),
                ctypes.cast(ctypes.byref(tex), ctypes.POINTER(ctypes.c_void_p)),
            )
            tdesc = D3D11_TEXTURE2D_DESC()
            tex.GetDesc(ctypes.byref(tdesc))

            copy_w = min(cw, int(tdesc.Width)) & ~1
            copy_h = min(ch, int(tdesc.Height)) & ~1
            if copy_w < 2 or copy_h < 2:
                return "ok", None

            staging = self._ensure_staging(copy_w, copy_h, int(tdesc.Format))
            box = D3D11_BOX(0, 0, 0, copy_w, copy_h, 1)

            if self._multithread is not None:
                self._multithread.Enter()
            try:
                self._ctx.CopySubresourceRegion(
                    staging, 0, 0, 0, 0, tex, 0, ctypes.byref(box)
                )
            finally:
                if self._multithread is not None:
                    self._multithread.Leave()

            dxgi_surf = staging.QueryInterface(IDXGISurface)
            mapped = DXGI_MAPPED_RECT()
            dxgi_surf.Map(ctypes.byref(mapped), DXGI_MAP_READ)
            try:
                pitch = int(mapped.Pitch)
                buf = np.ctypeslib.as_array(
                    ctypes.cast(mapped.pBits, ctypes.POINTER(ctypes.c_ubyte)),
                    shape=(copy_h, pitch),
                )
                bgra = buf[:, : copy_w * 4].reshape(copy_h, copy_w, 4)
                bgr = cv2.cvtColor(bgra, cv2.COLOR_BGRA2BGR)
            finally:
                dxgi_surf.Unmap()

            return "ok", np.ascontiguousarray(bgr)
        except Exception as exc:  # noqa: BLE001
            self.logger.warn(f"WGC grab error: {type(exc).__name__}: {exc}")
            return "error", None
        finally:
            if latest_frame is not None:
                _close_winrt(latest_frame)

    def close(self) -> None:
        _close_winrt(self._session)
        _close_winrt(self._pool)
        self._session = None
        self._pool = None
        self._item = None
        self._staging = None
        self._staging_key = None
        self._winrt_dev = None
        self._multithread = None
        self._ctx = None
        self._dev = None
        self._pool_w = 0
        self._pool_h = 0
        self.hwnd = 0
        gc.collect()


class PrintWindowCapture:
    """Zero-dependency Win32 PrintWindow(PW_RENDERFULLCONTENT) window grabber.

    Captures DWM-composed windows even when fully occluded by other windows on top.
    """

    def __init__(self, logger: Any) -> None:
        self.logger = logger
        self.hwnd: int = 0
        self._client_only: bool = True
        self._flags: int = PW_CLIENTONLY | PW_RENDERFULLCONTENT
        self._hdc_src: int = 0
        self._hdc_mem: int = 0
        self._hbmp: int = 0
        self._old_obj: int = 0
        self._bits_ptr: ctypes.c_void_p = ctypes.c_void_p()
        self._buf_w: int = 0
        self._buf_h: int = 0

    def _release_gdi(self) -> None:
        if self._hdc_mem and self._old_obj:
            try:
                _gdi32.SelectObject(self._hdc_mem, self._old_obj)
            except Exception:  # noqa: BLE001
                pass
            self._old_obj = 0
        if self._hbmp:
            try:
                _gdi32.DeleteObject(self._hbmp)
            except Exception:  # noqa: BLE001
                pass
            self._hbmp = 0
        if self._hdc_mem:
            try:
                _gdi32.DeleteDC(self._hdc_mem)
            except Exception:  # noqa: BLE001
                pass
            self._hdc_mem = 0
        if self._hdc_src and self.hwnd:
            try:
                _user32.ReleaseDC(self.hwnd, self._hdc_src)
            except Exception:  # noqa: BLE001
                pass
            self._hdc_src = 0
        self._bits_ptr = ctypes.c_void_p()
        self._buf_w = 0
        self._buf_h = 0

    def _get_dims(self, client_only: bool) -> tuple[int, int]:
        rect = wt.RECT()
        if client_only:
            ok = _user32.GetClientRect(self.hwnd, ctypes.byref(rect))
        else:
            ok = _user32.GetWindowRect(self.hwnd, ctypes.byref(rect))
        if not ok:
            return 0, 0
        return max(0, int(rect.right - rect.left)), max(0, int(rect.bottom - rect.top))

    def _ensure_dib(self, w: int, h: int) -> None:
        if self._hdc_mem and self._hbmp and self._buf_w == w and self._buf_h == h:
            return
        self._release_gdi()
        hdc_src = (
            _user32.GetDC(self.hwnd)
            if self._client_only
            else _user32.GetWindowDC(self.hwnd)
        )
        if not hdc_src:
            raise RuntimeError(f"GetDC/GetWindowDC failed for hwnd={self.hwnd}")
        hdc_mem = _gdi32.CreateCompatibleDC(hdc_src)
        if not hdc_mem:
            _user32.ReleaseDC(self.hwnd, hdc_src)
            raise RuntimeError("CreateCompatibleDC failed")
        bmi = _BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = w
        bmi.bmiHeader.biHeight = -h  # top-down DIB
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = 0  # BI_RGB
        bits = ctypes.c_void_p()
        hbmp = _gdi32.CreateDIBSection(
            hdc_mem, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0
        )
        if not hbmp or not bits.value:
            _gdi32.DeleteDC(hdc_mem)
            _user32.ReleaseDC(self.hwnd, hdc_src)
            raise RuntimeError(f"CreateDIBSection({w}x{h}) failed")
        old_obj = _gdi32.SelectObject(hdc_mem, hbmp)
        self._hdc_src = hdc_src
        self._hdc_mem = hdc_mem
        self._hbmp = hbmp
        self._old_obj = old_obj
        self._bits_ptr = bits
        self._buf_w = w
        self._buf_h = h

    def _capture_once(self) -> Optional[np.ndarray]:
        w, h = self._get_dims(self._client_only)
        if w < 2 or h < 2:
            return None
        self._ensure_dib(w, h)
        ok = _user32.PrintWindow(self.hwnd, self._hdc_mem, self._flags)
        if not ok:
            return None
        bgra = np.ctypeslib.as_array(
            ctypes.cast(self._bits_ptr, ctypes.POINTER(ctypes.c_ubyte)),
            shape=(h, w, 4),
        )
        bgr = cv2.cvtColor(bgra, cv2.COLOR_BGRA2BGR)
        return _ensure_even_bgr(bgr)

    def open(self, hwnd: int) -> np.ndarray:
        self.close()
        self.hwnd = int(hwnd)

        # Verify window isn't minimized before/during open
        if _user32.IsIconic(self.hwnd):
            raise RuntimeError(f"Window hwnd={self.hwnd} is minimized")
        attempts = [
            (True, PW_CLIENTONLY | PW_RENDERFULLCONTENT),
            (False, PW_RENDERFULLCONTENT),
        ]
        last_frame: Optional[np.ndarray] = None
        for client_only, flags in attempts:
            self._release_gdi()
            self._client_only = client_only
            self._flags = flags
            try:
                if _user32.IsIconic(self.hwnd):
                    raise RuntimeError(f"Window hwnd={self.hwnd} became minimized")
                frame = self._capture_once()
                if frame is not None:
                    if frame.shape[1] < 160 or frame.shape[0] < 90:
                        continue
                    last_frame = frame
                    if int(frame.max()) > 0:
                        return frame
            except Exception as exc:  # noqa: BLE001
                self.logger.warn(
                    f"PrintWindow(flags={flags}) attempt failed: {exc}"
                )

        if last_frame is not None and not _user32.IsIconic(self.hwnd):
            return last_frame
        self.close()
        raise RuntimeError(f"PrintWindow failed for hwnd={hwnd}")

    def grab(self) -> tuple[str, Optional[np.ndarray]]:
        if not self.hwnd or not _user32.IsWindow(self.hwnd):
            return "closed", None
        if _user32.IsIconic(self.hwnd):
            return "minimized", None
        if not _user32.IsWindowVisible(self.hwnd):
            return "closed", None
        try:
            frame = self._capture_once()
            if frame is None:
                return "error", None
            return "ok", frame
        except Exception as exc:  # noqa: BLE001
            self.logger.warn(f"PrintWindow grab error: {type(exc).__name__}: {exc}")
            return "error", None

    def close(self) -> None:
        self._release_gdi()
        self.hwnd = 0


class WindowCapture:
    """Single-window capture orchestrator (WGC primary, PrintWindow fallback).

    Strictly NEVER falls back to full-desktop capture.
    """

    def __init__(self, backend_pref: str, logger: Any) -> None:
        self.backend_pref = backend_pref  # 'auto' | 'wgc' | 'printwindow'
        self.logger = logger
        self.backend: Optional[str] = None
        self._impl: Any = None
        self.hwnd: int = 0

    def open(self, hwnd: int) -> tuple[str, np.ndarray]:
        self.close()
        self.hwnd = int(hwnd)
        order = (
            ["wgc", "printwindow"]
            if self.backend_pref == "auto"
            else [self.backend_pref]
        )
        last_err: Optional[Exception] = None
        for candidate in order:
            if candidate == "wgc":
                impl = WgcWindowCapture(self.logger)
                try:
                    frame = impl.open(hwnd)
                    self._impl = impl
                    self.backend = "wgc"
                    return self.backend, frame
                except Exception as exc:  # noqa: BLE001
                    last_err = exc
                    impl.close()
                    self.logger.warn(
                        f"WGC window capture unavailable for hwnd={hwnd}: "
                        f"{type(exc).__name__}: {exc}"
                    )
            elif candidate == "printwindow":
                impl = PrintWindowCapture(self.logger)
                try:
                    frame = impl.open(hwnd)
                    self._impl = impl
                    self.backend = "printwindow"
                    return self.backend, frame
                except Exception as exc:  # noqa: BLE001
                    last_err = exc
                    impl.close()
                    self.logger.warn(
                        f"PrintWindow capture failed for hwnd={hwnd}: "
                        f"{type(exc).__name__}: {exc}"
                    )

        raise RuntimeError(
            f"All single-window capture backends failed for hwnd={hwnd}: {last_err}"
        )

    def grab(self) -> tuple[str, Optional[np.ndarray]]:
        if self._impl is None:
            return "error", None
        return self._impl.grab()

    def close(self) -> None:
        if self._impl is not None:
            try:
                self._impl.close()
            except Exception:  # noqa: BLE001
                pass
            self._impl = None
        self.backend = None
        self.hwnd = 0
