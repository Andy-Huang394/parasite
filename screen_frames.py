"""In-memory Screen Vision frame capture, Z-order self-skip, sensitive window blocklist,
and 64x36 frame deduplication for parasite v33 (backend_version=33).

STRICT PRIVACY & ISOLATION GUARANTEES:
- Pure Python stdlib (`ctypes` Win32 API, `hashlib`, `io`, `json`, `threading`) + Pillow (`ImageGrab`, `Image`).
- Captured frames stay STRICTLY in RAM (`io.BytesIO` -> `bytes`); NEVER written to disk and NEVER logged.
- Telemetry / events record ONLY metadata (byte size, dimensions, elapsed_ms, window title, event type).
- Pure `ctypes` Win32 Z-order traversal automatically skips parasite's own windows (by PID / HWND / title)
  and desktop shell overlays, selecting the nearest visible business window beneath parasite.
- Uses `DwmGetWindowAttribute(DWMWA_EXTENDED_FRAME_BOUNDS)` with `GetWindowRect` fallback for crisp,
  shadow-free high-DPI multi-monitor coordinates (`all_screens=True`).
- Injectable `grabber` & `window_provider` hooks plus fail-closed `NullBlockedScreenGrabber` ensure
  isolated `--fake-mic` regression tests NEVER touch or capture the real desktop.
- Independent config persisted at `%LOCALAPPDATA%\\Orca Voice Companion\\screen-vision.json`.
"""

from __future__ import annotations

from collections import deque
import ctypes
from ctypes import wintypes
from functools import lru_cache
import hashlib
import io
import json
import os
from pathlib import Path
import threading
import time
from typing import Any, Callable, Deque, Dict, List, Optional, Sequence, Tuple

from visual_memory import IsolatedWindowSource, VisualMemory

try:
    from PIL import Image, ImageDraw, ImageFont, ImageGrab
except ImportError:  # pragma: no cover - Pillow checked at runtime
    Image = None  # type: ignore
    ImageDraw = None  # type: ignore
    ImageFont = None  # type: ignore
    ImageGrab = None  # type: ignore


SCREEN_VISION_VERSION = 40
SCREEN_VISION_TOOL_NAME = "look_at_screen"
SCREEN_VISION_TOOL_NAMES: Tuple[str, ...] = (SCREEN_VISION_TOOL_NAME,)
DEFAULT_PATCH_RADIUS = 32
DEFAULT_PATCH_MAD_THRESHOLD = 25.0
DEFAULT_SETTLE_QUIET_MS = 150
DEFAULT_SETTLE_MAX_MS = 700

SUPPORTED_CAPTURE_SCOPES: Tuple[str, ...] = ("window", "screen")
DEFAULT_CAPTURE_SCOPE = "window"
DEFAULT_MAX_WIDTH = 1920
DEFAULT_JPEG_QUALITY = 85
DEFAULT_LOOK_AT_SCREEN_MAX_WIDTH = 1920
DEFAULT_LOOK_AT_SCREEN_JPEG_QUALITY = 85
DEFAULT_WATCH_INTERVAL_S = 0.8
MIN_WATCH_INTERVAL_S = 0.4
MAX_WATCH_INTERVAL_S = 5.0
DEDUPE_THUMB_SIZE: Tuple[int, int] = (64, 36)
DEFAULT_DEDUPE_MAD_THRESHOLD = 1.25
MAX_SCREEN_AUDIT_LOG = 30

DEFAULT_LIVE_VISION_MAX_WIDTH = 768
DEFAULT_LIVE_VISION_JPEG_QUALITY = 58
DEFAULT_LIVE_VISION_MAX_FPS = 1.0
DEFAULT_LIVE_VISION_SPEECH_DEBOUNCE_MS = 500
DEFAULT_LIVE_VISION_POLL_INTERVAL_S = 0.25

LIVE_VISION_EXTRA_SENSITIVE_KEYWORDS: Tuple[str, ...] = (
    "password",
    "密码",
    "支付",
    "收银台",
    "付款",
    "支付宝",
    "微信支付",
    "网银",
    "私密",
    "checkout",
    "payment",
    "alipay",
    "paypal",
)

DEFAULT_SENSITIVE_KEYWORDS: Tuple[str, ...] = (
    "1password",
    "bitwarden",
    "keepass",
    "lastpass",
    "dashlane",
    "enpass",
    "inprivate",
    "无痕",
    "incognito",
    "隐私窗口",
    "密码管理",
    "credential",
    "keychain",
    "authenticator",
)

_SKIP_SHELL_CLASSES = frozenset(
    {
        "progman",
        "workerw",
        "shell_traywnd",
        "shell_secondarytraywnd",
        "traynotifywnd",
        "statusbarwnd",
        "cef-osc-widget",
        "qt51514wxtrayiconmessagewindowclass",
        "windows.ui.core.corewindow",
        "dv2controlhost",
        "ms_candidateswindow",
        "tooltips_class32",
        "ime",
        "msctfime ui",
    }
)

_SKIP_SHELL_TITLES = frozenset(
    {
        "program manager",
        "windows input experience",
        "microsoft text input application",
        "statusbarwnd",
        "traynotifywnd",
        "cef-osc-widget",
        "start",
        "开始",
        "任务栏",
    }
)

_MIN_BUSINESS_WIN_WIDTH = 220
_MIN_BUSINESS_WIN_HEIGHT = 140
_TOOL_WINDOW_EXSTYLE = 0x00000080


def local_screen_vision_config_path() -> Optional[Path]:
    root = (os.environ.get("LOCALAPPDATA") or "").strip()
    return Path(root) / "Orca Voice Companion" / "screen-vision.json" if root else None


def build_screen_vision_tool_declarations() -> List[Dict[str, Any]]:
    """Return the native Gemini Live Function Calling declaration for `look_at_screen`."""
    return [
        {
            "name": SCREEN_VISION_TOOL_NAME,
            "description": (
                "【按需高清看屏】实时高清截取用户当前屏幕画面并推送到本次会话，用于细读报错、数学公式、试卷小字、界面、窗口、网页或代码。"
                "返回画面边缘自动叠加极轻半透明的 0–1000 归一化坐标网格标尺（100 间隔参考线 + 50 间隔边缘刻度 + 100..900 高对比数字胶囊），"
                "方便在调用 desktop_click / desktop_act 前精确读出目标中心十位数坐标。"
                "【严格触发边界】闲聊、普通问答或用户未提及屏幕画面时严禁调用；"
                "仅当用户明确提到屏幕、报错、界面、这个窗口、当前页面或说「你看」「看一下屏幕」「帮我看看这啥意思」等指代当前画面时才调用。"
                "默认 scope='window' 仅截取当前活动业务窗口（自动跳过 parasite 自身窗口，字更清、省 Token）；"
                "只有用户明确要看整个桌面或多窗口全局时再传 scope='screen'。"
            ),
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "scope": {
                        "type": "STRING",
                        "enum": ["window", "screen"],
                        "description": "截取范围：window 为当前活动业务窗口（默认推荐），screen 为全屏（支持多显示器）。",
                    },
                    "focus": {
                        "type": "STRING",
                        "description": "可选：希望重点关注的内容描述（例如 报错信息、终端输出、按钮位置）。",
                    },
                },
            },
        }
    ]


# ── Pure Validation, Sensitive Blocklist & Dedupe Helpers ────────────────────────


def normalize_scope(scope: Optional[str], default: str = DEFAULT_CAPTURE_SCOPE) -> str:
    clean = (scope or "").strip().lower()
    if clean in SUPPORTED_CAPTURE_SCOPES:
        return clean
    return default if default in SUPPORTED_CAPTURE_SCOPES else DEFAULT_CAPTURE_SCOPE


def normalize_sensitive_keywords(keywords: Optional[Sequence[str]]) -> List[str]:
    if keywords is None:
        return list(DEFAULT_SENSITIVE_KEYWORDS)
    out: List[str] = []
    seen: set[str] = set()
    for raw in keywords:
        if not isinstance(raw, str):
            continue
        val = raw.strip()
        if not val or len(val) > 80:
            continue
        key = val.lower()
        if key not in seen:
            seen.add(key)
            out.append(val)
    return out


def is_parasite_self_window(
    win: Dict[str, Any],
    *,
    self_pid: Optional[int] = None,
    self_hwnds: Optional[Sequence[int]] = None,
) -> bool:
    """Return True if `win` belongs to parasite itself and should be skipped in Z-order."""
    cur_pid = os.getpid() if self_pid is None else int(self_pid)
    try:
        win_pid = int(win.get("pid") or 0)
    except (TypeError, ValueError):
        win_pid = 0
    try:
        hwnd = int(win.get("hwnd") or 0)
    except (TypeError, ValueError):
        hwnd = 0
    if self_hwnds and hwnd and hwnd in self_hwnds:
        return True
    if win_pid and win_pid == cur_pid:
        return True
    title_l = str(win.get("title") or "").strip().lower()
    cls_l = str(win.get("class_name") or "").strip().lower()
    if "parasiteframelesshost" in cls_l:
        return True
    if title_l == "parasite" or title_l.startswith("parasite ") or "orca voice companion" in title_l:
        return True
    return False


def is_skip_shell_window(win: Dict[str, Any]) -> bool:
    cls_l = str(win.get("class_name") or "").strip().lower()
    title_l = str(win.get("title") or "").strip().lower()
    proc_l = str(win.get("process_name") or "").strip().lower()
    if cls_l in _SKIP_SHELL_CLASSES:
        return True
    if cls_l and (
        "trayiconmessagewindowclass" in cls_l
        or "cef-osc-widget" in cls_l
        or "statusbarwnd" in cls_l
    ):
        return True
    if title_l in _SKIP_SHELL_TITLES:
        return True
    if proc_l == "explorer.exe" and (not title_l or cls_l in _SKIP_SHELL_CLASSES):
        return True
    return False


def is_tool_or_tiny_widget_window(win: Dict[str, Any]) -> bool:
    """Return True for WS_EX_TOOLWINDOW tool palettes or tiny status/tray widgets (< 220x140)."""
    if win.get("is_tool_window") is True:
        return True
    try:
        ex_style = int(win.get("ex_style") or 0)
    except (TypeError, ValueError):
        ex_style = 0
    if ex_style & _TOOL_WINDOW_EXSTYLE:
        return True
    if win.get("minimized") is not True:
        rect = win.get("rect")
        if isinstance(rect, (tuple, list)) and len(rect) == 4:
            try:
                w = int(rect[2]) - int(rect[0])
                h = int(rect[3]) - int(rect[1])
                if w < _MIN_BUSINESS_WIN_WIDTH or h < _MIN_BUSINESS_WIN_HEIGHT:
                    return True
            except (TypeError, ValueError):
                pass
    return False


def match_sensitive_window(
    win: Optional[Dict[str, Any]],
    keywords: Sequence[str] = DEFAULT_SENSITIVE_KEYWORDS,
) -> Optional[str]:
    """Return matched sensitive keyword if window title/process matches blocklist, else None."""
    if not isinstance(win, dict):
        return None
    title_l = str(win.get("title") or "").strip().lower()
    proc_l = str(win.get("process_name") or "").strip().lower()
    haystack = f"{title_l} {proc_l}".strip()
    if not haystack:
        return None
    for kw in keywords:
        clean = (kw or "").strip()
        if not clean:
            continue
        if clean.lower() in haystack:
            return clean
    return None


def _is_valid_bbox(bbox: Any) -> bool:
    if not isinstance(bbox, (tuple, list)) or len(bbox) != 4:
        return False
    try:
        l, t, r, b = (int(bbox[0]), int(bbox[1]), int(bbox[2]), int(bbox[3]))
    except (TypeError, ValueError):
        return False
    return (r - l) >= 16 and (b - t) >= 16


def select_target_business_window(
    windows_z_order: Sequence[Dict[str, Any]],
    *,
    self_pid: Optional[int] = None,
    self_hwnds: Optional[Sequence[int]] = None,
) -> Optional[Dict[str, Any]]:
    """Select the top-most visible non-minimized business window in Z-order, skipping parasite itself."""
    for win in windows_z_order:
        if not isinstance(win, dict):
            continue
        if win.get("visible") is False or win.get("minimized") is True or win.get("cloaked") is True:
            continue
        if is_parasite_self_window(win, self_pid=self_pid, self_hwnds=self_hwnds):
            continue
        if is_skip_shell_window(win):
            continue
        if is_tool_or_tiny_widget_window(win):
            continue
        rect = win.get("rect")
        if rect is not None and not _is_valid_bbox(rect):
            continue
        title = str(win.get("title") or "").strip()
        proc = str(win.get("process_name") or "").strip()
        if not title and not proc:
            continue
        return dict(win)
    return None


def compute_frame_signature(img: "Image.Image") -> Tuple[str, bytes]:
    """Compute 64x36 grayscale MD5 hex digest and raw 64x36 byte vector for static-frame dedupe."""
    resample = getattr(Image, "Resampling", Image).BILINEAR
    thumb = img.resize(DEDUPE_THUMB_SIZE, resample=resample).convert("L")
    raw = thumb.tobytes()
    return hashlib.md5(raw).hexdigest(), raw


def mean_abs_thumb_diff(a: Optional[bytes], b: Optional[bytes]) -> float:
    if not a or not b or len(a) != len(b):
        return 255.0
    total = 0
    for x, y in zip(a, b):
        total += abs(x - y)
    return total / float(len(a))


# ── Pure ctypes Win32 High-DPI & Z-Order Active Window Bounds ───────────────────


_dpi_awareness_initialized = False


def ensure_dpi_awareness() -> None:
    """Best-effort Per-Monitor V2 DPI awareness so Win32 window rects match ImageGrab physical pixels."""
    global _dpi_awareness_initialized
    if _dpi_awareness_initialized or os.name != "nt":
        return
    _dpi_awareness_initialized = True
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = (HANDLE)(-4)
        user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
        if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            return
    except Exception:
        pass
    try:
        shcore = ctypes.WinDLL("shcore", use_last_error=True)
        shcore.SetProcessDpiAwareness.argtypes = [ctypes.c_int]
        shcore.SetProcessDpiAwareness.restype = ctypes.c_long
        shcore.SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
        return
    except Exception:
        pass
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.SetProcessDPIAware()
    except Exception:
        pass


if os.name == "nt":
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    try:
        _dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
    except Exception:
        _dwmapi = None

    _GW_HWNDNEXT = 2
    _GWL_EXSTYLE = -20
    _WS_EX_TOOLWINDOW = 0x00000080
    _DWMWA_EXTENDED_FRAME_BOUNDS = 9
    _DWMWA_CLOAKED = 14
    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

    _user32.GetForegroundWindow.argtypes = []
    _user32.GetForegroundWindow.restype = wintypes.HWND
    _user32.GetTopWindow.argtypes = [wintypes.HWND]
    _user32.GetTopWindow.restype = wintypes.HWND
    _user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
    _user32.GetWindow.restype = wintypes.HWND
    _user32.IsWindowVisible.argtypes = [wintypes.HWND]
    _user32.IsWindowVisible.restype = wintypes.BOOL
    _user32.IsIconic.argtypes = [wintypes.HWND]
    _user32.IsIconic.restype = wintypes.BOOL
    _user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    _user32.GetWindowRect.restype = wintypes.BOOL
    _gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
    _gdi32.CreateRectRgn.argtypes = [ctypes.c_int] * 4
    _gdi32.CreateRectRgn.restype = wintypes.HRGN
    _gdi32.GetRegionData.argtypes = [wintypes.HRGN, wintypes.DWORD, ctypes.c_void_p]
    _gdi32.GetRegionData.restype = wintypes.DWORD
    _gdi32.DeleteObject.argtypes = [wintypes.HANDLE]
    _gdi32.DeleteObject.restype = wintypes.BOOL
    _user32.GetWindowRgn.argtypes = [wintypes.HWND, wintypes.HRGN]
    _user32.GetWindowRgn.restype = ctypes.c_int
    _user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    _user32.GetWindowTextLengthW.restype = ctypes.c_int
    _user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    _user32.GetWindowTextW.restype = ctypes.c_int
    _user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    _user32.GetClassNameW.restype = ctypes.c_int
    _user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    _user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    _user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    _user32.GetWindowLongW.restype = ctypes.c_long
    _user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    _user32.GetSystemMetrics.restype = ctypes.c_int

    _SM_CXSCREEN = 0
    _SM_CYSCREEN = 1
    _SM_XVIRTUALSCREEN = 76
    _SM_YVIRTUALSCREEN = 77
    _SM_CXVIRTUALSCREEN = 78
    _SM_CYVIRTUALSCREEN = 79

    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    _kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL

    if _dwmapi is not None:
        _dwmapi.DwmGetWindowAttribute.argtypes = [
            wintypes.HWND,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        _dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long


def get_virtual_screen_rect_win32() -> Optional[Tuple[int, int, int, int]]:
    """Return physical-pixel virtual screen bounding box (left, top, right, bottom) on Windows."""
    if os.name != "nt":
        return None
    ensure_dpi_awareness()
    try:
        vx = int(_user32.GetSystemMetrics(_SM_XVIRTUALSCREEN))
        vy = int(_user32.GetSystemMetrics(_SM_YVIRTUALSCREEN))
        vw = int(_user32.GetSystemMetrics(_SM_CXVIRTUALSCREEN))
        vh = int(_user32.GetSystemMetrics(_SM_CYVIRTUALSCREEN))
        if vw >= 16 and vh >= 16:
            return (vx, vy, vx + vw, vy + vh)
    except Exception:
        pass
    try:
        pw = int(_user32.GetSystemMetrics(_SM_CXSCREEN))
        ph = int(_user32.GetSystemMetrics(_SM_CYSCREEN))
        if pw >= 16 and ph >= 16:
            return (0, 0, pw, ph)
    except Exception:
        pass
    return None


def _win32_get_window_rect(hwnd: int) -> Optional[Tuple[int, int, int, int]]:
    """Get accurate physical-pixel bounds via DWMWA_EXTENDED_FRAME_BOUNDS, falling back to GetWindowRect."""
    if os.name != "nt" or not hwnd:
        return None
    ensure_dpi_awareness()
    rect = wintypes.RECT()
    if _dwmapi is not None:
        try:
            hr = _dwmapi.DwmGetWindowAttribute(
                wintypes.HWND(hwnd),
                _DWMWA_EXTENDED_FRAME_BOUNDS,
                ctypes.byref(rect),
                ctypes.sizeof(rect),
            )
            if hr == 0 and (rect.right - rect.left) >= 16 and (rect.bottom - rect.top) >= 16:
                return (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))
        except Exception:
            pass
    try:
        if _user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rect)):
            if (rect.right - rect.left) >= 16 and (rect.bottom - rect.top) >= 16:
                return (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))
    except Exception:
        pass
    return None


def _win32_is_cloaked(hwnd: int) -> bool:
    if os.name != "nt" or _dwmapi is None or not hwnd:
        return False
    cloaked = wintypes.DWORD(0)
    try:
        hr = _dwmapi.DwmGetWindowAttribute(
            wintypes.HWND(hwnd),
            _DWMWA_CLOAKED,
            ctypes.byref(cloaked),
            ctypes.sizeof(cloaked),
        )
        return hr == 0 and bool(cloaked.value)
    except Exception:
        return False


def _win32_get_process_name(pid: int) -> str:
    if os.name != "nt" or pid <= 0:
        return ""
    handle = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, wintypes.DWORD(pid))
    if not handle:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(len(buf))
        if _kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return os.path.basename(buf.value)
    except Exception:
        return ""
    finally:
        _kernel32.CloseHandle(handle)
    return ""


def _win32_inspect_hwnd(hwnd: int) -> Optional[Dict[str, Any]]:
    if os.name != "nt" or not hwnd:
        return None
    if not _user32.IsWindowVisible(wintypes.HWND(hwnd)):
        return None
    if _user32.IsIconic(wintypes.HWND(hwnd)):
        return None
    if _win32_is_cloaked(hwnd):
        return None
    ex_style = int(_user32.GetWindowLongW(wintypes.HWND(hwnd), _GWL_EXSTYLE))
    title_len = int(_user32.GetWindowTextLengthW(wintypes.HWND(hwnd)))
    title = ""
    if title_len > 0:
        tbuf = ctypes.create_unicode_buffer(title_len + 1)
        _user32.GetWindowTextW(wintypes.HWND(hwnd), tbuf, title_len + 1)
        title = tbuf.value.strip()
    if (ex_style & _WS_EX_TOOLWINDOW) and not title:
        return None
    cbuf = ctypes.create_unicode_buffer(256)
    _user32.GetClassNameW(wintypes.HWND(hwnd), cbuf, len(cbuf))
    cls_name = cbuf.value.strip()
    pid_val = wintypes.DWORD(0)
    _user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid_val))
    pid = int(pid_val.value)
    rect = _win32_get_window_rect(hwnd)
    if rect is None:
        return None
    proc_name = _win32_get_process_name(pid)
    return {
        "hwnd": int(hwnd),
        "title": title,
        "class_name": cls_name,
        "process_name": proc_name,
        "pid": pid,
        "rect": rect,
        "ex_style": ex_style,
        "is_tool_window": bool(ex_style & _WS_EX_TOOLWINDOW),
        "visible": True,
        "minimized": False,
        "cloaked": False,
    }


def enumerate_windows_z_order_win32(max_windows: int = 80) -> List[Dict[str, Any]]:
    """Enumerate visible top-level windows in front-to-back Z-order using pure ctypes Win32."""
    if os.name != "nt":
        return []
    ensure_dpi_awareness()
    seen: set[int] = set()
    out: List[Dict[str, Any]] = []

    # Check foreground window first, then walk top-to-bottom Z-order
    fg = int(_user32.GetForegroundWindow() or 0)
    if fg:
        seen.add(fg)
        info = _win32_inspect_hwnd(fg)
        if info is not None:
            out.append(info)

    hwnd = int(_user32.GetTopWindow(None) or 0)
    steps = 0
    while hwnd and len(out) < max_windows and steps < 400:
        steps += 1
        if hwnd not in seen:
            seen.add(hwnd)
            info = _win32_inspect_hwnd(hwnd)
            if info is not None:
                out.append(info)
        hwnd = int(_user32.GetWindow(wintypes.HWND(hwnd), _GW_HWNDNEXT) or 0)
    return out


# ── Fail-Closed Test Stub Grabber & Standalone capture_frame() ───────────────────


class NullBlockedScreenGrabber:
    """Fail-closed grabber for isolated `--fake-mic` mode when no mock grabber is injected.

    Guarantees ZERO real desktop screenshots ever occur in automated tests.
    """

    def __call__(self, bbox: Optional[Tuple[int, int, int, int]] = None, *, all_screens: bool = True) -> Any:
        raise PermissionError("isolated_screen_grab_blocked")


_Rect = Tuple[int, int, int, int]


def _top_orb_region() -> Tuple[_Rect, ...]:
    """Only the frontmost visible, non-layered native host. One rect means veto only.

    The orb HWND canvas is mostly transparent. Read its actual complex HRGN, not the
    DWM bounds, window title, or a guessed DPI-scaled circle. Never mask other apps.
    """
    if os.name != "nt":
        return ()
    hwnd = _user32.GetTopWindow(None)
    for _ in range(16):
        if not hwnd:
            return ()
        if _user32.IsWindowVisible(hwnd) and not _user32.IsIconic(hwnd):
            pid = wintypes.DWORD()
            _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value != os.getpid():
                return ()
            style = _user32.GetWindowLongW(hwnd, _GWL_EXSTYLE)
            if not style & 0x00080000:  # WS_EX_LAYERED: never mask cursor/annotation canvases
                break
        hwnd = _user32.GetWindow(hwnd, _GW_HWNDNEXT)
    else:
        return ()
    name = ctypes.create_unicode_buffer(128)
    _user32.GetClassNameW(hwnd, name, len(name))
    if not name.value.startswith(f"OrcaVoiceFramelessHost_{pid.value}_"):
        return ()
    box = wintypes.RECT()
    if not _user32.GetWindowRect(hwnd, ctypes.byref(box)):
        raise OSError("self_bounds_unavailable")
    bounds = ((box.left, box.top, box.right, box.bottom),)
    if style & 0x08000008 != 0x08000008:  # NOACTIVATE | TOPMOST only in mini-orb mode
        return bounds
    region = _gdi32.CreateRectRgn(0, 0, 0, 0)
    if not region:
        return bounds
    try:
        if _user32.GetWindowRgn(hwnd, region) != 3:  # COMPLEXREGION
            return bounds
        # RGNDATAHEADER (32 bytes), followed by non-overlapping half-open RECTs.
        data = ctypes.create_string_buffer(32 + 512 * 16)
        size = _gdi32.GetRegionData(region, len(data), data)
        if not 64 <= size <= len(data):
            return bounds
        header = (wintypes.DWORD * 4).from_buffer(data)
        if header[0] != 32 or header[1] != 1 or 32 + 16 * header[2] != size:
            return bounds
        runs = (wintypes.RECT * header[2]).from_buffer(data, 32)
        physical = tuple((box.left + r.left, box.top + r.top, box.left + r.right, box.top + r.bottom) for r in runs)
        return _clip_runs(physical, bounds[0]) or bounds
    finally:
        _gdi32.DeleteObject(region)


def _clip_runs(runs: Sequence[_Rect], bbox: _Rect) -> Tuple[_Rect, ...]:
    x, y, x2, y2 = bbox
    return tuple((max(l, x), max(t, y), min(r, x2), min(b, y2)) for l, t, r, b in runs
                 if l < x2 and t < y2 and r > x and b > y)


def _default_pillow_grabber(
    bbox: Optional[Tuple[int, int, int, int]] = None,
    *,
    all_screens: bool = True,
) -> "Image.Image":
    if ImageGrab is None:
        raise RuntimeError("Pillow 未安装，无法截取屏幕帧。")
    ensure_dpi_awareness()
    before = _top_orb_region()
    img = ImageGrab.grab(bbox=bbox, all_screens=all_screens, include_layered_windows=False)
    after = _top_orb_region()
    # Private in-memory evidence only. A moving/unknown region cannot justify ignoring pixels.
    if before or after:
        if before == after and len(before) > 1:
            img.info["_orb_runs"] = before
        else:
            img.info["_self_veto"] = before + after
    return img


_GRID_FONT_CACHE: Dict[int, Any] = {}


def _load_grid_font(size_px: int = 11) -> Any:
    if ImageFont is None:
        return None
    cached = _GRID_FONT_CACHE.get(size_px)
    if cached is not None:
        return cached
    win_dir = os.environ.get("WINDIR", r"C:\Windows")
    candidates = (
        os.path.join(win_dir, "Fonts", "segoeuib.ttf"),
        os.path.join(win_dir, "Fonts", "segoeui.ttf"),
        os.path.join(win_dir, "Fonts", "arialbd.ttf"),
        os.path.join(win_dir, "Fonts", "arial.ttf"),
        os.path.join(win_dir, "Fonts", "consolab.ttf"),
    )
    font_obj: Any = None
    for path in candidates:
        if os.path.isfile(path):
            try:
                font_obj = ImageFont.truetype(path, size_px)
                break
            except Exception:
                continue
    if font_obj is None:
        try:
            font_obj = ImageFont.load_default()
        except Exception:
            font_obj = None
    _GRID_FONT_CACHE[size_px] = font_obj
    return font_obj


def compute_grid_ruler_pixel(norm_val: float, size_px: int) -> int:
    """Map a 0-1000 normalized ruler coordinate onto exact image pixel index [0, size_px - 1].

    Matches `desktop_actions.map_normalized_to_physical`:
      x_px = left + round((x_norm / 1000.0) * (right - left))
      y_px = top  + round((y_norm / 1000.0) * (bottom - top))
    """
    sz = max(1, int(size_px))
    return max(0, min(sz - 1, int(round((float(norm_val) / 1000.0) * sz))))


def draw_coordinate_grid_overlay(img: "Image.Image") -> "Image.Image":
    """Draw a lightweight translucent 0-1000 normalized coordinate grid ruler onto a copy of `img`.

    STRICT ISOLATION:
    - Operates strictly in RAM on a copied RGBA buffer; NEVER mutates `img` and NEVER writes to disk.
    - Major lines every 100 units (`100..900`) in rgba(255, 70, 70, 68).
    - Edge ticks every 50 units (`50..950`) along all 4 edges.
    - High-contrast compact pill badges (`100..900`) along top and left edges plus subtle light
      intersection markers so vision models can read target centers to the nearest tens digit.
    """
    if Image is None or ImageDraw is None:
        return img.convert("RGB")
    base = img.convert("RGBA")
    w, h = base.size
    if w < 64 or h < 64:
        return base.convert("RGB")

    # Cache only the synthetic ruler (one size, <= 8 MiB), never a frame or composite.
    grid = _cached_grid if w * h <= 2 * 1024 * 1024 else _build_grid
    return Image.alpha_composite(base, grid(w, h)).convert("RGB")


def _build_grid(w: int, h: int) -> "Image.Image":
    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay, "RGBA")

    line_rgba = (255, 70, 70, 68)
    major_tick_rgba = (255, 60, 60, 210)
    minor_tick_rgba = (255, 70, 70, 165)
    cross_rgba = (255, 70, 70, 115)
    pill_bg_rgba = (196, 28, 28, 206)
    pill_border_rgba = (255, 255, 255, 175)
    pill_text_rgba = (255, 255, 255, 250)

    # 1. Major grid reference lines at 100, 200, ..., 900
    major_xs: List[Tuple[int, int]] = []
    major_ys: List[Tuple[int, int]] = []
    for val in range(100, 1000, 100):
        px = compute_grid_ruler_pixel(val, w)
        py = compute_grid_ruler_pixel(val, h)
        major_xs.append((val, px))
        major_ys.append((val, py))
        draw.line([(px, 0), (px, h - 1)], fill=line_rgba, width=1)
        draw.line([(0, py), (w - 1, py)], fill=line_rgba, width=1)

    # 2. Short edge tick marks every 50 units along all 4 edges
    for val in range(50, 1000, 50):
        is_major = (val % 100) == 0
        t_len = 10 if is_major else 6
        t_col = major_tick_rgba if is_major else minor_tick_rgba
        px = compute_grid_ruler_pixel(val, w)
        py = compute_grid_ruler_pixel(val, h)
        # Top & bottom edges
        draw.line([(px, 0), (px, min(h - 1, t_len))], fill=t_col, width=1)
        draw.line([(px, max(0, h - 1 - t_len)), (px, h - 1)], fill=t_col, width=1)
        # Left & right edges
        draw.line([(0, py), (min(w - 1, t_len), py)], fill=t_col, width=1)
        draw.line([(max(0, w - 1 - t_len), py), (w - 1, py)], fill=t_col, width=1)

    # 3. Subtle center cross ticks at major intersections (300/500/700) to anchor mid-screen reading
    for vx, px in major_xs:
        if vx not in (300, 500, 700):
            continue
        for vy, py in major_ys:
            if vy not in (300, 500, 700):
                continue
            arm = 4
            draw.line([(max(0, px - arm), py), (min(w - 1, px + arm), py)], fill=cross_rgba, width=1)
            draw.line([(px, max(0, py - arm)), (px, min(h - 1, py + arm))], fill=cross_rgba, width=1)

    # 4. Compact high-contrast numeric pill labels (100..900) on top and left edges
    font_size = 12 if w >= 1100 else (11 if w >= 720 else 9)
    font = _load_grid_font(font_size)

    def _draw_coord_pill(cx: int, cy: int, text: str, *, anchor_top: bool) -> None:
        try:
            tb = draw.textbbox((0, 0), text, font=font)
            tw = max(8, tb[2] - tb[0])
            th = max(8, tb[3] - tb[1])
            tx_off, ty_off = tb[0], tb[1]
        except Exception:
            tw, th = len(text) * 6, 10
            tx_off, ty_off = 0, 0
        pad_x, pad_y = 3, 1
        pw = tw + pad_x * 2
        ph = th + pad_y * 2
        if anchor_top:
            bx1 = max(2, min(w - pw - 2, cx - pw // 2))
            by1 = 2
        else:
            bx1 = 2
            by1 = max(2, min(h - ph - 2, cy - ph // 2))
        bx2 = min(w - 1, bx1 + pw)
        by2 = min(h - 1, by1 + ph)
        try:
            draw.rounded_rectangle(
                [bx1, by1, bx2, by2],
                radius=3,
                fill=pill_bg_rgba,
                outline=pill_border_rgba,
                width=1,
            )
        except Exception:
            draw.rectangle([bx1, by1, bx2, by2], fill=pill_bg_rgba, outline=pill_border_rgba)
        draw.text((bx1 + pad_x - tx_off, by1 + pad_y - ty_off), text, fill=pill_text_rgba, font=font)

    for val, px in major_xs:
        _draw_coord_pill(px, 2, str(val), anchor_top=True)
    for val, py in major_ys:
        _draw_coord_pill(2, py, str(val), anchor_top=False)

    return overlay


_cached_grid = lru_cache(maxsize=1)(_build_grid)


def draw_missed_click_overlays(
    frame_img: "Image.Image",
    x_norm: float,
    y_norm: float,
    *,
    raw_image: Optional["Image.Image"] = None,
    quality: int = 85,
) -> Tuple[bytes, bytes]:
    """Render in-RAM visual miss-correction feedback for a click that produced no visual change.

    Returns `(crossed_full_jpeg, pressed_zoom_jpeg)`:
      1. `crossed_full_jpeg`: copy of `frame_img` with a high-contrast hollow red cross centered at
         `(x_norm, y_norm)` (leaving the exact center pixel unobstructed).
      2. `pressed_zoom_jpeg`: zoomed local crop (preferring uncompressed `raw_image` when available)
         centered around `(x_norm, y_norm)` with a hollow red circle marking the missed click point.

    STRICT PRIVACY: operates strictly in RAM, never mutates `frame_img` or `raw_image`, never writes to disk.
    """
    if Image is None or ImageDraw is None:
        raise RuntimeError("Pillow 未安装，无法生成落空纠偏图像。")

    full_rgb = frame_img.convert("RGB")
    fw, fh = full_rgb.size
    cx = compute_grid_ruler_pixel(x_norm, fw)
    cy = compute_grid_ruler_pixel(y_norm, fh)

    # 1) Full image with hollow-center red cross (arms stop short of center so target stays visible)
    crossed = full_rgb.convert("RGBA")
    draw = ImageDraw.Draw(crossed, "RGBA")
    arm_inner = max(6, min(12, min(fw, fh) // 60))
    arm_outer = max(18, min(32, min(fw, fh) // 24))
    halo_col = (255, 255, 255, 225)
    red_col = (238, 32, 32, 245)

    for dx, dy in ((-1, -1), (1, -1), (-1, 1), (1, 1)):
        p1 = (max(0, min(fw - 1, cx + dx * arm_inner)), max(0, min(fh - 1, cy + dy * arm_inner)))
        p2 = (max(0, min(fw - 1, cx + dx * arm_outer)), max(0, min(fh - 1, cy + dy * arm_outer)))
        draw.line([p1, p2], fill=halo_col, width=5)
        draw.line([p1, p2], fill=red_col, width=3)
    # Subtle hollow ring connecting the cross gap
    ring_r = arm_inner
    draw.ellipse(
        [cx - ring_r - 1, cy - ring_r - 1, cx + ring_r + 1, cy + ring_r + 1],
        outline=halo_col,
        width=2,
    )
    draw.ellipse(
        [cx - ring_r, cy - ring_r, cx + ring_r, cy + ring_r],
        outline=red_col,
        width=2,
    )

    full_buf = io.BytesIO()
    crossed.convert("RGB").save(full_buf, format="JPEG", quality=max(50, min(95, int(quality))), optimize=True)

    # 2) Local red-circle magnified crop (prefer raw uncompressed image when dimensions are valid)
    src_img = raw_image if (raw_image is not None and min(raw_image.size) >= 64) else full_rgb
    src_rgb = src_img if src_img.mode == "RGB" else src_img.convert("RGB")
    sw, sh = src_rgb.size
    scx = compute_grid_ruler_pixel(x_norm, sw)
    scy = compute_grid_ruler_pixel(y_norm, sh)
    half_w = min(140, max(48, sw // 6))
    half_h = min(90, max(48, sh // 6))
    box = (
        max(0, scx - half_w),
        max(0, scy - half_h),
        min(sw, scx + half_w),
        min(sh, scy + half_h),
    )
    if box[2] - box[0] < 16 or box[3] - box[1] < 16:
        box = (0, 0, sw, sh)
    tile = src_rgb.crop(box)
    scale = 2 if max(tile.width, tile.height) <= 420 else 1
    zoom_w = max(32, tile.width * scale)
    zoom_h = max(32, tile.height * scale)
    resample = getattr(Image, "Resampling", Image).LANCZOS
    zoomed = tile.resize((zoom_w, zoom_h), resample=resample).convert("RGBA")
    zdraw = ImageDraw.Draw(zoomed, "RGBA")
    zx = max(0, min(zoom_w - 1, int(round((scx - box[0]) * (zoom_w / float(max(1, tile.width)))))))
    zy = max(0, min(zoom_h - 1, int(round((scy - box[1]) * (zoom_h / float(max(1, tile.height)))))))
    circle_r = max(12, min(26, min(zoom_w, zoom_h) // 10))
    zdraw.ellipse(
        [zx - circle_r - 1, zy - circle_r - 1, zx + circle_r + 1, zy + circle_r + 1],
        outline=halo_col,
        width=5,
    )
    zdraw.ellipse(
        [zx - circle_r, zy - circle_r, zx + circle_r, zy + circle_r],
        outline=red_col,
        width=3,
    )
    # Short cardinal tick markers outside the hollow circle so exact center is unmistakable
    for dx, dy in ((-1, 0), (1, 0), (0, -1), (0, 1)):
        t1 = (max(0, min(zoom_w - 1, zx + dx * (circle_r + 2))), max(0, min(zoom_h - 1, zy + dy * (circle_r + 2))))
        t2 = (max(0, min(zoom_w - 1, zx + dx * (circle_r + 10))), max(0, min(zoom_h - 1, zy + dy * (circle_r + 10))))
        zdraw.line([t1, t2], fill=halo_col, width=4)
        zdraw.line([t1, t2], fill=red_col, width=2)

    zoom_buf = io.BytesIO()
    zoomed.convert("RGB").save(zoom_buf, format="JPEG", quality=90, optimize=True)
    return full_buf.getvalue(), zoom_buf.getvalue()


def compute_local_patch_signature(
    img: "Image.Image",
    x_norm: float,
    y_norm: float,
    *,
    radius_px: int = 40,
    thumb_size: Tuple[int, int] = (32, 32),
) -> bytes:
    """Compute a compact in-RAM RGB thumbnail around `(x_norm, y_norm)` for post-click change detection."""
    if Image is None:
        return b""
    rgb = img if img.mode == "RGB" else img.convert("RGB")
    w, h = rgb.size
    if w < 16 or h < 16:
        return b""
    cx = compute_grid_ruler_pixel(x_norm, w)
    cy = compute_grid_ruler_pixel(y_norm, h)
    r = max(12, min(int(radius_px), w // 2, h // 2))
    box = (max(0, cx - r), max(0, cy - r), min(w, cx + r), min(h, cy + r))
    if box[2] <= box[0] or box[3] <= box[1]:
        return b""
    resample = getattr(Image, "Resampling", Image).BILINEAR
    return rgb.crop(box).resize(thumb_size, resample=resample).tobytes()


def _encode_image_to_jpeg(
    img: "Image.Image",
    *,
    max_width: int = DEFAULT_MAX_WIDTH,
    quality: int = DEFAULT_JPEG_QUALITY,
    grid_overlay: bool = False,
    optimize_jpeg: bool = False,
) -> Tuple[bytes, int, int, str, bytes]:
    """Resize if wider than `max_width`, compute 64x36 signature on the clean frame,
    optionally overlay the 0-1000 coordinate grid ruler ONLY on the outgoing JPEG copy,
    and encode RGB JPEG strictly in RAM.
    """
    if Image is None:
        raise RuntimeError("Pillow 未安装，无法编码 JPEG。")
    # capture_frame_detailed already owns a clean RGB copy. All operations below are read-only.
    rgb = img if img.mode == "RGB" else img.convert("RGB")
    if max_width > 0 and rgb.width > max_width:
        new_h = max(1, int(round(rgb.height * (max_width / float(rgb.width)))))
        resample = getattr(Image, "Resampling", Image).LANCZOS
        rgb = rgb.resize((int(max_width), new_h), resample=resample)
    # STRICT ORDER: compute 64x36 dedupe signature BEFORE drawing any coordinate grid overlay!
    sig_md5, thumb_bytes = compute_frame_signature(rgb)
    encode_img = draw_coordinate_grid_overlay(rgb) if grid_overlay else rgb
    buf = io.BytesIO()
    # Optimize Huffman tables only. Bound the extra pass and coefficient buffer on large custom frames.
    optimize = optimize_jpeg and encode_img.width * encode_img.height <= 1_000_000
    encode_img.save(buf, format="JPEG", quality=max(30, min(95, int(quality))), optimize=optimize)
    jpeg_bytes = buf.getvalue()
    return jpeg_bytes, rgb.width, rgb.height, sig_md5, thumb_bytes


# Standalone module-level dedupe, last-capture metadata & RAM-only PIL frame cache
_standalone_lock = threading.Lock()
_standalone_last_md5: Optional[str] = None
_standalone_last_thumb: Optional[bytes] = None
_standalone_last_capture_meta: Optional[Dict[str, Any]] = None
_standalone_last_frame_image: Optional["Image.Image"] = None


def _build_capture_meta(
    *,
    scope: str,
    phys_bbox: Optional[Tuple[int, int, int, int]],
    window_title: str,
    process_name: str,
    hwnd: int,
    width: int,
    height: int,
    raw_width: Optional[int] = None,
    raw_height: Optional[int] = None,
    timestamp: Optional[float] = None,
    monotonic_ts: Optional[float] = None,
) -> Dict[str, Any]:
    ts = round(time.time(), 3) if timestamp is None else float(timestamp)
    mono = time.monotonic() if monotonic_ts is None else float(monotonic_ts)
    bbox_dict: Optional[Dict[str, int]] = None
    bbox_list: Optional[List[int]] = None
    if phys_bbox is not None and _is_valid_bbox(phys_bbox):
        l, t, r, b = (int(phys_bbox[0]), int(phys_bbox[1]), int(phys_bbox[2]), int(phys_bbox[3]))
        bbox_dict = {
            "left": l,
            "top": t,
            "right": r,
            "bottom": b,
        }
        bbox_list = [l, t, r, b]
    return {
        "scope": normalize_scope(scope),
        "bbox": bbox_dict,
        "bbox_list": bbox_list,
        "window_title": str(window_title or ""),
        "process_name": str(process_name or ""),
        "hwnd": int(hwnd or 0),
        "timestamp": ts,
        "monotonic_ts": mono,
        "width": int(width or 0),
        "height": int(height or 0),
        "raw_width": int(raw_width if raw_width is not None else (width or 0)),
        "raw_height": int(raw_height if raw_height is not None else (height or 0)),
    }


def _copy_capture_meta(meta: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not isinstance(meta, dict):
        return None
    out = dict(meta)
    if isinstance(meta.get("bbox"), dict):
        out["bbox"] = dict(meta["bbox"])
    if isinstance(meta.get("bbox_list"), list):
        out["bbox_list"] = list(meta["bbox_list"])
    return out


def get_last_capture_meta() -> Optional[Dict[str, Any]]:
    """Return a shallow-safe copy of the most recent successful capture metadata in RAM, or None."""
    with _standalone_lock:
        return _copy_capture_meta(_standalone_last_capture_meta)


def get_last_frame_image() -> Optional["Image.Image"]:
    """Return an in-memory copy of the latest captured RGB PIL Image, or None (NEVER written to disk)."""
    with _standalone_lock:
        return _standalone_last_frame_image.copy() if _standalone_last_frame_image is not None else None


def reset_last_capture_meta() -> None:
    """Clear the module-level last capture metadata and in-memory PIL frame cache."""
    global _standalone_last_capture_meta, _standalone_last_frame_image
    with _standalone_lock:
        _standalone_last_capture_meta = None
        _standalone_last_frame_image = None


def compare_patch_at(
    px: int,
    py: int,
    radius: int = DEFAULT_PATCH_RADIUS,
    *,
    threshold: float = DEFAULT_PATCH_MAD_THRESHOLD,
    grabber: Optional[Callable[..., Any]] = None,
    cached_image: Optional["Image.Image"] = None,
    cached_bbox: Optional[Any] = None,
) -> Dict[str, Any]:
    """Compare live local pixel patch around physical `(px, py)` against the cached RAM frame.

    Used as a pre-click safety verification to detect unexpected popups or shifted UI targets.
    Strictly stays in RAM and respects `NullBlockedScreenGrabber` / mock grabbers in tests.
    """
    if Image is None:
        return {"ok": False, "skipped": True, "reason": "pillow_missing", "mad": 0.0, "changed": False}
    r = max(4, min(160, int(radius)))
    thr = max(1.0, float(threshold))
    px_i, py_i = int(px), int(py)

    ref_img = cached_image
    ref_bbox = cached_bbox
    if ref_img is None or ref_bbox is None:
        with _standalone_lock:
            if ref_img is None and _standalone_last_frame_image is not None:
                ref_img = _standalone_last_frame_image.copy()
            if ref_bbox is None and isinstance(_standalone_last_capture_meta, dict):
                ref_bbox = _standalone_last_capture_meta.get("bbox")

    if ref_img is None:
        return {"ok": False, "skipped": True, "reason": "no_cached_frame", "mad": 0.0, "changed": False}

    bbox_tuple: Optional[Tuple[int, int, int, int]] = None
    if isinstance(ref_bbox, dict):
        try:
            bbox_tuple = (
                int(ref_bbox["left"]),
                int(ref_bbox["top"]),
                int(ref_bbox["right"]),
                int(ref_bbox["bottom"]),
            )
        except (KeyError, TypeError, ValueError):
            bbox_tuple = None
    elif isinstance(ref_bbox, (tuple, list)) and len(ref_bbox) == 4:
        try:
            bbox_tuple = (int(ref_bbox[0]), int(ref_bbox[1]), int(ref_bbox[2]), int(ref_bbox[3]))
        except (TypeError, ValueError):
            bbox_tuple = None

    if bbox_tuple is None or not _is_valid_bbox(bbox_tuple):
        return {"ok": False, "skipped": True, "reason": "invalid_cached_bbox", "mad": 0.0, "changed": False}

    eff_grabber = grabber if grabber is not None else _default_pillow_grabber
    if isinstance(eff_grabber, NullBlockedScreenGrabber):
        return {
            "ok": False,
            "skipped": True,
            "reason": "isolated_screen_grab_blocked",
            "mad": 0.0,
            "changed": False,
        }

    def unavailable(reason: str) -> Dict[str, Any]:
        return {"ok": False, "skipped": True, "reason": reason, "mad": 0.0, "changed": False}

    bl, bt, br, bb = bbox_tuple
    if not (bl <= px_i < br and bt <= py_i < bb):
        return unavailable("outside_cached_frame")
    # Compare exactly the same physical pixels, including at monitor/window edges.
    patch_bbox = (max(bl, px_i - r), max(bt, py_i - r), min(br, px_i + r), min(bb, py_i + r))
    if _clip_runs(ref_img.info.get("_self_veto", ()), patch_bbox):
        return unavailable("self_occlusion_uncertain")
    old_runs = _clip_runs(ref_img.info.get("_orb_runs", ()), patch_bbox)
    if _clip_runs(old_runs, (px_i - 4, py_i - 4, px_i + 5, py_i + 5)):
        return unavailable("self_occluded_target")
    try:
        try:
            live_patch_raw = eff_grabber(patch_bbox, all_screens=True)
        except TypeError:
            live_patch_raw = eff_grabber(patch_bbox)
    except PermissionError:
        return {
            "ok": False,
            "skipped": True,
            "reason": "isolated_screen_grab_blocked",
            "mad": 0.0,
            "changed": False,
        }
    except Exception:
        return unavailable("patch_grab_failed")

    if live_patch_raw is None:
        return unavailable("empty_patch")
    if isinstance(live_patch_raw, (bytes, bytearray)):
        live_patch_raw = Image.open(io.BytesIO(live_patch_raw))

    l, t, right, bottom = patch_bbox
    patch_sz = (right - l, bottom - t)
    if live_patch_raw.size != patch_sz:
        return unavailable("invalid_patch_size")
    live_runs = _clip_runs(live_patch_raw.info.get("_orb_runs", ()), patch_bbox)
    if live_runs != old_runs or _clip_runs(live_patch_raw.info.get("_self_veto", ()), patch_bbox):
        return unavailable("self_occlusion_changed")
    area = patch_sz[0] * patch_sz[1]
    covered = sum((x2 - x) * (y2 - y) for x, y, x2, y2 in old_runs)
    if covered * 4 > area:
        return unavailable("insufficient_visible_patch")
    sx, sy = ref_img.width / (br - bl), ref_img.height / (bb - bt)
    crop = (round((l - bl) * sx), round((t - bt) * sy), round((right - bl) * sx), round((bottom - bt) * sy))
    if crop[2] <= crop[0] or crop[3] <= crop[1]:
        return unavailable("invalid_reference_size")
    old_gray = ref_img.crop(crop).resize(patch_sz, resample=Image.Resampling.BILINEAR).convert("L")
    new_gray = live_patch_raw.convert("L")
    for x, y, x2, y2 in old_runs:
        local = (x - l, y - t, x2 - l, y2 - t)
        old_gray.paste(0, local)
        new_gray.paste(0, local)
    mad = mean_abs_thumb_diff(old_gray.tobytes(), new_gray.tobytes()) * area / (area - covered)
    return {
        "ok": True,
        "skipped": False,
        "mad": round(mad, 2),
        "changed": mad > thr,
        "threshold": thr,
        "px": px_i,
        "py": py_i,
        "radius": r,
        "patch_bbox": list(patch_bbox),
    }


def wait_for_screen_settle(
    quiet_ms: int = DEFAULT_SETTLE_QUIET_MS,
    max_settle_ms: int = DEFAULT_SETTLE_MAX_MS,
    *,
    scope: str = DEFAULT_CAPTURE_SCOPE,
    poll_interval_ms: int = 75,
    change_threshold: float = 1.5,
    grabber: Optional[Callable[..., Any]] = None,
    window_provider: Optional[Callable[[], Sequence[Dict[str, Any]]]] = None,
    sensitive_keywords: Sequence[str] = DEFAULT_SENSITIVE_KEYWORDS,
    self_pid: Optional[int] = None,
    self_hwnds: Optional[Sequence[int]] = None,
    baseline_thumb: Optional[bytes] = None,
    mock_fast: Optional[bool] = None,
    _observe: Optional[Callable] = None,
) -> Dict[str, Any]:
    """Wait until screen shows visual change and settles quiet for `quiet_ms` (bounded by `max_settle_ms`).

    In mock mode (`mock_fast=True`, auto-enabled when custom `grabber` is injected), performs zero blocking sleep.
    """
    t0 = time.perf_counter()
    eff_grabber = grabber if grabber is not None else _default_pillow_grabber
    is_mock_fast = (grabber is not None) if mock_fast is None else bool(mock_fast)
    if isinstance(eff_grabber, NullBlockedScreenGrabber):
        return {
            "ok": True,
            "settled": True,
            "skipped": True,
            "mock_fast": True,
            "changed_seen": False,
            "polls": 0,
            "elapsed_ms": 0.0,
        }

    q_s = max(0.05, float(quiet_ms) / 1000.0)
    max_s = max(q_s, float(max_settle_ms) / 1000.0)
    poll_s = max(0.02, float(poll_interval_ms) / 1000.0)
    thr = max(0.2, float(change_threshold))

    prev_thumb = baseline_thumb
    if prev_thumb is None:
        with _standalone_lock:
            prev_thumb = _standalone_last_thumb

    polls = 0
    changed_seen = False
    quiet_since: Optional[float] = None
    deadline = time.monotonic() + max_s

    while True:
        if _observe and not _observe():
            return {"ok": False, "settled": False, "error_code": "observation_revoked", "polls": polls}
        polls += 1
        tmp_dedupe: Dict[str, Any] = {"last_md5": None, "last_thumb": None}
        cap = capture_frame_detailed(
            scope=scope,
            dedupe=False,
            grabber=grabber,
            window_provider=window_provider,
            sensitive_keywords=sensitive_keywords,
            self_pid=self_pid,
            self_hwnds=self_hwnds,
            dedupe_state=tmp_dedupe,
        )
        if _observe and not _observe(cap.get("capture_meta"), tmp_dedupe.get("last_frame_image")):
            return {"ok": False, "settled": False, "error_code": "observation_revoked", "polls": polls}
        cur_thumb = tmp_dedupe.get("last_thumb")
        if not cap.get("ok") or not cur_thumb:
            return {
                "ok": False,
                "settled": False,
                "mock_fast": is_mock_fast,
                "changed_seen": changed_seen,
                "polls": polls,
                "error_code": str(cap.get("error_code") or "settle_capture_failed"),
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            }

        now = time.monotonic()
        if prev_thumb is not None:
            mad = mean_abs_thumb_diff(prev_thumb, cur_thumb)
            if mad > thr:
                changed_seen = True
                quiet_since = now
            elif quiet_since is None:
                quiet_since = now
        else:
            quiet_since = now
        prev_thumb = cur_thumb

        if is_mock_fast:
            return {
                "ok": True,
                "settled": True,
                "mock_fast": True,
                "changed_seen": changed_seen,
                "polls": polls,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            }

        if quiet_since is not None and (now - quiet_since) >= q_s:
            return {
                "ok": True,
                "settled": True,
                "mock_fast": False,
                "changed_seen": changed_seen,
                "polls": polls,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            }
        if now >= deadline:
            return {
                "ok": True,
                "settled": False,
                "timed_out": True,
                "mock_fast": False,
                "changed_seen": changed_seen,
                "polls": polls,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            }
        time.sleep(min(poll_s, max(0.005, deadline - time.monotonic())))


def reset_capture_dedupe() -> None:
    global _standalone_last_md5, _standalone_last_thumb
    with _standalone_lock:
        _standalone_last_md5 = None
        _standalone_last_thumb = None


def capture_frame_detailed(
    *,
    scope: str = DEFAULT_CAPTURE_SCOPE,
    max_width: int = DEFAULT_MAX_WIDTH,
    quality: int = DEFAULT_JPEG_QUALITY,
    dedupe: bool = True,
    grid_overlay: bool = False,
    optimize_jpeg: bool = False,
    include_raw_image: bool = False,
    grabber: Optional[Callable[..., Any]] = None,
    window_provider: Optional[Callable[[], Sequence[Dict[str, Any]]]] = None,
    sensitive_keywords: Sequence[str] = DEFAULT_SENSITIVE_KEYWORDS,
    self_pid: Optional[int] = None,
    self_hwnds: Optional[Sequence[int]] = None,
    dedupe_state: Optional[Dict[str, Any]] = None,
    mad_threshold: float = DEFAULT_DEDUPE_MAD_THRESHOLD,
) -> Dict[str, Any]:
    """Capture an in-memory JPEG frame with Z-order self-skip, sensitive blocklist, and dedupe.

    Returns a structured dict containing metadata and `jpeg_bytes` (in memory only) when captured,
    or `deduped=True` (`jpeg_bytes=None`) if static, or `blocked=True, error_code='blocked_sensitive_window'`.
    """
    t0 = time.perf_counter()
    clean_scope = normalize_scope(scope)
    eff_grabber = grabber if grabber is not None else _default_pillow_grabber

    # Inspect Z-order windows to skip parasite itself & enforce sensitive window blocklist
    if window_provider is not None:
        z_windows = list(window_provider() or [])
    elif grabber is not None and isinstance(grabber, NullBlockedScreenGrabber):
        z_windows = []
    else:
        z_windows = enumerate_windows_z_order_win32()

    target_win = select_target_business_window(
        z_windows,
        self_pid=self_pid,
        self_hwnds=self_hwnds,
    )

    # Sensitive window blocklist check (protects password managers & InPrivate/incognito in BOTH scopes)
    if target_win is not None:
        matched_kw = match_sensitive_window(target_win, sensitive_keywords)
        if matched_kw is not None:
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            return {
                "ok": False,
                "blocked": True,
                "deduped": False,
                "error_code": "blocked_sensitive_window",
                "matched_keyword": matched_kw,
                "window_title": str(target_win.get("title") or ""),
                "process_name": str(target_win.get("process_name") or ""),
                "scope": clean_scope,
                "elapsed_ms": elapsed_ms,
                "error": f"当前窗口命中敏感黑名单（{matched_kw}），已出于隐私安全拒绝截帧。",
                "jpeg_bytes": None,
            }

    bbox: Optional[Tuple[int, int, int, int]] = None
    actual_scope = clean_scope
    window_title = ""
    process_name = ""
    window_hwnd = 0

    if clean_scope == "window":
        if target_win is not None and _is_valid_bbox(target_win.get("rect")):
            r = target_win["rect"]
            bbox = (int(r[0]), int(r[1]), int(r[2]), int(r[3]))
            window_title = str(target_win.get("title") or "")
            process_name = str(target_win.get("process_name") or "")
            window_hwnd = int(target_win.get("hwnd") or 0)
        else:
            # No visible non-parasite window bounds available -> fall back to full screen
            actual_scope = "screen"
            bbox = None
            window_title = "全屏"
    else:
        bbox = None
        window_title = str(target_win.get("title") or "全屏") if target_win else "全屏"
        process_name = str(target_win.get("process_name") or "") if target_win else ""
        window_hwnd = int(target_win.get("hwnd") or 0) if target_win else 0

    try:
        try:
            raw_img = eff_grabber(bbox, all_screens=True)
        except TypeError:
            raw_img = eff_grabber(bbox)
    except PermissionError as exc:
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        return {
            "ok": False,
            "blocked": True,
            "deduped": False,
            "error_code": str(exc) or "isolated_screen_grab_blocked",
            "window_title": window_title,
            "scope": actual_scope,
            "elapsed_ms": elapsed_ms,
            "error": "隔离测试模式禁止截取真实桌面。",
            "jpeg_bytes": None,
        }
    except Exception as exc:
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        return {
            "ok": False,
            "blocked": False,
            "deduped": False,
            "error_code": "capture_failed",
            "window_title": window_title,
            "scope": actual_scope,
            "elapsed_ms": elapsed_ms,
            "error": f"截帧失败：{exc}",
            "jpeg_bytes": None,
        }

    if raw_img is None:
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        return {
            "ok": False,
            "blocked": False,
            "deduped": False,
            "error_code": "empty_capture",
            "window_title": window_title,
            "scope": actual_scope,
            "elapsed_ms": elapsed_ms,
            "error": "未能获取到有效图像帧。",
            "jpeg_bytes": None,
        }

    if isinstance(raw_img, (bytes, bytearray)):
        if Image is None:
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            return {
                "ok": False,
                "blocked": False,
                "deduped": False,
                "error_code": "pillow_missing",
                "error": "Pillow 未安装。",
                "elapsed_ms": elapsed_ms,
                "jpeg_bytes": None,
            }
        raw_img = Image.open(io.BytesIO(raw_img))

    # Preserve clean original RGB frame BEFORE any grid overlay so pre-click patch comparisons are never contaminated
    cached_rgb = raw_img.convert("RGB")
    # Resolve physical pixel bbox for 0-1000 normalized coordinate mapping (zero DPI drift)
    phys_bbox: Optional[Tuple[int, int, int, int]] = None
    if bbox is not None and _is_valid_bbox(bbox):
        phys_bbox = (int(bbox[0]), int(bbox[1]), int(bbox[2]), int(bbox[3]))
    else:
        raw_w = int(cached_rgb.width)
        raw_h = int(cached_rgb.height)
        if grabber is None:
            virt = get_virtual_screen_rect_win32()
            if virt is not None:
                phys_bbox = virt
        if phys_bbox is None and raw_w >= 16 and raw_h >= 16:
            phys_bbox = (0, 0, raw_w, raw_h)

    # Only neutralize a small, stable, exact region before grid, JPEG and signatures.
    # Unknown geometry / oversized bubbles remain visible and veto nearby clicks.
    runs = cached_rgb.info.get("_orb_runs", ())
    if not runs and grabber is None and not cached_rgb.info.get("_self_veto"):
        # A different topmost window can prevent exact sampling. Bounds can veto a click,
        # never remove pixels. Ignore title matches, foreign PIDs and layered tool windows.
        pid = os.getpid()
        for win in z_windows:
            if (isinstance(win, dict) and win.get("pid") == pid
                    and str(win.get("class_name", "")).startswith(f"OrcaVoiceFramelessHost_{pid}_")
                    and int(win.get("ex_style") or 0) & 0x00080008 == 8 and _is_valid_bbox(win.get("rect"))):
                cached_rgb.info["_self_veto"] = (tuple(win["rect"]),)
                break
    if runs and phys_bbox:
        l, t, right, bottom = phys_bbox
        visible = _clip_runs(runs, phys_bbox)
        area = sum((x2 - x) * (y2 - y) for x, y, x2, y2 in visible)
        if cached_rgb.size != (right - l, bottom - t) or area * 50 > cached_rgb.width * cached_rgb.height:
            cached_rgb.info["_self_veto"] = cached_rgb.info.pop("_orb_runs")
        else:
            for x, y, x2, y2 in visible:
                cached_rgb.paste((128, 128, 128), (x - l, y - t, x2 - l, y2 - t))

    jpeg_bytes, width, height, sig_md5, thumb_bytes = _encode_image_to_jpeg(
        cached_rgb,
        max_width=max_width,
        quality=quality,
        grid_overlay=bool(grid_overlay),
        optimize_jpeg=optimize_jpeg,
    )
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)

    capture_meta = _build_capture_meta(
        scope=actual_scope,
        phys_bbox=phys_bbox,
        window_title=window_title,
        process_name=process_name,
        hwnd=window_hwnd,
        width=width,
        height=height,
        raw_width=cached_rgb.width,
        raw_height=cached_rgb.height,
    )

    if dedupe_state is not None:
        dedupe_state["last_frame_image"] = cached_rgb
        prev_md5 = dedupe_state.get("last_md5")
        prev_thumb = dedupe_state.get("last_thumb")
        if dedupe and prev_md5 is not None:
            if sig_md5 == prev_md5 or mean_abs_thumb_diff(prev_thumb, thumb_bytes) <= mad_threshold:
                return {
                    "ok": True,
                    "blocked": False,
                    "deduped": True,
                    "scope": actual_scope,
                    "window_title": window_title,
                    "process_name": process_name,
                    "window_hwnd": window_hwnd,
                    "bbox": list(bbox) if bbox else None,
                    "capture_meta": _copy_capture_meta(capture_meta),
                    "bytes": 0,
                    "width": width,
                    "height": height,
                    "elapsed_ms": elapsed_ms,
                    "jpeg_bytes": None,
                }
        dedupe_state["last_md5"] = sig_md5
        dedupe_state["last_thumb"] = thumb_bytes
    else:
        global _standalone_last_md5, _standalone_last_thumb, _standalone_last_capture_meta, _standalone_last_frame_image
        with _standalone_lock:
            _standalone_last_capture_meta = _copy_capture_meta(capture_meta)
            _standalone_last_frame_image = cached_rgb
            if dedupe and _standalone_last_md5 is not None:
                if (
                    sig_md5 == _standalone_last_md5
                    or mean_abs_thumb_diff(_standalone_last_thumb, thumb_bytes) <= mad_threshold
                ):
                    return {
                        "ok": True,
                        "blocked": False,
                        "deduped": True,
                        "scope": actual_scope,
                        "window_title": window_title,
                        "process_name": process_name,
                        "window_hwnd": window_hwnd,
                        "bbox": list(bbox) if bbox else None,
                        "capture_meta": _copy_capture_meta(capture_meta),
                        "bytes": 0,
                        "width": width,
                        "height": height,
                        "elapsed_ms": elapsed_ms,
                        "jpeg_bytes": None,
                    }
            _standalone_last_md5 = sig_md5
            _standalone_last_thumb = thumb_bytes

    res_payload: Dict[str, Any] = {
        "ok": True,
        "blocked": False,
        "deduped": False,
        "scope": actual_scope,
        "window_title": window_title,
        "process_name": process_name,
        "window_hwnd": window_hwnd,
        "bbox": list(bbox) if bbox else None,
        "frame_bbox": list(phys_bbox) if phys_bbox else None,
        "capture_meta": _copy_capture_meta(capture_meta),
        "bytes": len(jpeg_bytes),
        "width": width,
        "height": height,
        "elapsed_ms": elapsed_ms,
        "grid_overlay": bool(grid_overlay),
        "jpeg_bytes": jpeg_bytes,
    }
    if include_raw_image:
        # Ephemeral RAM-only copy of the exact authorized full-res frame (caller MUST release after round).
        res_payload["raw_image"] = cached_rgb.copy()
    return res_payload


def capture_frame(
    scope: str = DEFAULT_CAPTURE_SCOPE,
    max_width: int = DEFAULT_MAX_WIDTH,
    quality: int = DEFAULT_JPEG_QUALITY,
    dedupe: bool = True,
    grabber: Optional[Callable[..., Any]] = None,
    *,
    grid_overlay: bool = False,
    window_provider: Optional[Callable[[], Sequence[Dict[str, Any]]]] = None,
    sensitive_keywords: Sequence[str] = DEFAULT_SENSITIVE_KEYWORDS,
    self_pid: Optional[int] = None,
    self_hwnds: Optional[Sequence[int]] = None,
) -> Optional[bytes]:
    """Capture an in-memory JPEG frame.

    - Returns `bytes` (JPEG) on fresh frame.
    - Returns `None` when `dedupe=True` and the 64x36 grayscale signature is unchanged,
      or when blocked/failed (use `capture_frame_detailed` for structured error codes).
    """
    res = capture_frame_detailed(
        scope=scope,
        max_width=max_width,
        quality=quality,
        dedupe=dedupe,
        grid_overlay=grid_overlay,
        grabber=grabber,
        window_provider=window_provider,
        sensitive_keywords=sensitive_keywords,
        self_pid=self_pid,
        self_hwnds=self_hwnds,
    )
    if res.get("ok") and not res.get("deduped"):
        return res.get("jpeg_bytes")
    return None


# ── Stateful ScreenVisionManager (Config Persistence, Stats & Safe Capture) ──────


class ScreenVisionManager:
    """Thread-safe manager for Gemini Live screen vision settings, sensitive blocklist, and in-memory capture."""

    def __init__(
        self,
        *,
        config_path: Optional[Path] = None,
        grabber: Optional[Callable[..., Any]] = None,
        window_provider: Optional[Callable[[], Sequence[Dict[str, Any]]]] = None,
        on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
        self_pid: Optional[int] = None,
        get_self_hwnds: Optional[Callable[[], Sequence[int]]] = None,
    ):
        self.config_path = Path(config_path) if config_path is not None else None
        self._grabber = grabber
        self._window_provider = window_provider
        self._on_event = on_event
        self._self_pid = os.getpid() if self_pid is None else int(self_pid)
        self._get_self_hwnds = get_self_hwnds

        self._lock = threading.RLock()
        # The default Pillow grabber is a desktop crop, never an isolated source.
        self.memory = VisualMemory(self, grabber if isinstance(grabber, IsolatedWindowSource) else None)
        self._isolated_start = None
        self.screen_vision_enabled: bool = True
        self.continuous_watch_enabled: bool = False  # Privacy-first default: OFF
        self.default_scope: str = DEFAULT_CAPTURE_SCOPE
        self.max_width: int = DEFAULT_MAX_WIDTH
        self.jpeg_quality: int = DEFAULT_JPEG_QUALITY
        self.watch_interval_s: float = DEFAULT_WATCH_INTERVAL_S
        self.sensitive_keywords: List[str] = list(DEFAULT_SENSITIVE_KEYWORDS)

        self._dedupe_state: Dict[str, Any] = {"last_md5": None, "last_thumb": None, "last_frame_image": None}
        self._last_frame_image: Optional["Image.Image"] = None
        self._watch_running: bool = False
        self._frames_captured: int = 0
        self._frames_sent: int = 0
        self._frames_deduped: int = 0
        self._blocked_sensitive_count: int = 0
        self._disabled_intercept_count: int = 0
        self._last_capture_ms: Optional[float] = None
        self._last_frame_bytes: int = 0
        self._last_frame_size: Optional[List[int]] = None
        self._last_window_title: str = ""
        self._last_scope: str = DEFAULT_CAPTURE_SCOPE
        self._last_capture_at: Optional[float] = None
        self._capture_sequence = 0
        self._last_capture_meta: Optional[Dict[str, Any]] = None
        self._last_event: Optional[Dict[str, Any]] = None
        self._audit_log: Deque[Dict[str, Any]] = deque(maxlen=MAX_SCREEN_AUDIT_LOG)

        self._load()

    def _load(self) -> None:
        if self.config_path is None or not self.config_path.is_file():
            return
        try:
            data = json.loads(self.config_path.read_text(encoding="utf-8"))
        except Exception:
            return
        if not isinstance(data, dict):
            return
        if isinstance(data.get("screen_vision_enabled"), bool):
            self.screen_vision_enabled = data["screen_vision_enabled"]
        # Note: continuous_watch_enabled is persisted only if explicitly saved,
        # but defaults to False; we still honor explicit boolean when saved by user.
        if isinstance(data.get("continuous_watch_enabled"), bool):
            self.continuous_watch_enabled = data["continuous_watch_enabled"]
        if isinstance(data.get("default_scope"), str):
            self.default_scope = normalize_scope(data["default_scope"])
        if isinstance(data.get("max_width"), int) and 320 <= data["max_width"] <= 3840:
            self.max_width = int(data["max_width"])
        if isinstance(data.get("jpeg_quality"), int) and 30 <= data["jpeg_quality"] <= 95:
            self.jpeg_quality = int(data["jpeg_quality"])
        if isinstance(data.get("watch_interval_s"), (int, float)):
            val = float(data["watch_interval_s"])
            if MIN_WATCH_INTERVAL_S <= val <= MAX_WATCH_INTERVAL_S:
                self.watch_interval_s = round(val, 2)
        if isinstance(data.get("sensitive_keywords"), list):
            self.sensitive_keywords = normalize_sensitive_keywords(data["sensitive_keywords"])

    def _save(self) -> None:
        if self.config_path is None:
            return
        payload = {
            "version": SCREEN_VISION_VERSION,
            "screen_vision_enabled": self.screen_vision_enabled,
            "continuous_watch_enabled": self.continuous_watch_enabled,
            "default_scope": self.default_scope,
            "max_width": self.max_width,
            "jpeg_quality": self.jpeg_quality,
            "watch_interval_s": self.watch_interval_s,
            "sensitive_keywords": list(self.sensitive_keywords),
        }
        try:
            self.config_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.config_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            tmp.replace(self.config_path)
        except Exception:
            pass

    def _emit_event(self, evt: Dict[str, Any]) -> None:
        # Strict privacy guarantee: never allow raw image/base64 fields into events or audit logs
        clean_evt = {k: v for k, v in evt.items() if k not in ("jpeg_bytes", "data", "image", "b64", "raw_image")}
        clean_evt.setdefault("ts", round(time.time(), 3))
        with self._lock:
            self._last_event = dict(clean_evt)
            self._audit_log.append(dict(clean_evt))
        if self._on_event is not None:
            try:
                self._on_event(dict(clean_evt))
            except Exception:
                pass

    def set_watch_running(self, running: bool) -> None:
        with self._lock:
            self._watch_running = bool(running)

    def reset_dedupe(self) -> None:
        with self._lock:
            self._dedupe_state["last_md5"] = None
            self._dedupe_state["last_thumb"] = None

    def _invalidate_observation_locked(self) -> None:
        self._last_capture_meta = None
        old_img = self._last_frame_image
        self._last_frame_image = None
        self._isolated_start = None
        dedupe_img = self._dedupe_state.get("last_frame_image")
        self._dedupe_state.update(last_md5=None, last_thumb=None, last_frame_image=None)
        for img_obj in (old_img, dedupe_img):
            if img_obj is not None and hasattr(img_obj, "close"):
                try:
                    img_obj.close()
                except Exception:
                    pass

    def release_raw_frame(self, *, clear_observation: bool = False) -> None:
        """Immediately release in-memory raw frame buffers on task stop, revoke, or emergency stop."""
        with self._lock:
            if clear_observation:
                self._invalidate_observation_locked()
            else:
                old_img = self._last_frame_image
                self._last_frame_image = None
                dedupe_img = self._dedupe_state.pop("last_frame_image", None)
                self._dedupe_state["last_frame_image"] = None
                for img_obj in (old_img, dedupe_img):
                    if img_obj is not None and hasattr(img_obj, "close"):
                        try:
                            img_obj.close()
                        except Exception:
                            pass

    def get_last_capture_meta(self) -> Optional[Dict[str, Any]]:
        """Return the latest successful capture metadata (scope, physical bbox, window_title, hwnd, timestamp)."""
        with self._lock:
            return _copy_capture_meta(self._last_capture_meta)

    def get_last_frame_image(self) -> Optional["Image.Image"]:
        """Return a RAM-only copy of the most recently captured PIL RGB Image (never persisted to disk)."""
        with self._lock:
            return self._last_frame_image.copy() if self._last_frame_image is not None else None

    def compare_patch_at(
        self,
        px: int,
        py: int,
        radius: int = DEFAULT_PATCH_RADIUS,
        *,
        threshold: float = DEFAULT_PATCH_MAD_THRESHOLD,
    ) -> Dict[str, Any]:
        """Compare live local pixel patch around `(px, py)` against the manager's RAM-cached last frame."""
        with self._lock:
            if not self.screen_vision_enabled:
                return {"ok": False, "skipped": True, "reason": "screen_vision_disabled", "changed": False}
            ref_img = self._last_frame_image  # Published RGB snapshots are never mutated in place.
            ref_bbox = self._last_capture_meta.get("bbox") if isinstance(self._last_capture_meta, dict) else None
            grabber = self._grabber
        if ref_img is None or ref_bbox is None:
            return {"ok": False, "skipped": True, "reason": "no_cached_frame", "mad": 0.0, "changed": False}
        return compare_patch_at(
            px,
            py,
            radius=radius,
            threshold=threshold,
            grabber=grabber,
            cached_image=ref_img,
            cached_bbox=ref_bbox,
        )

    def wait_for_screen_settle(
        self,
        quiet_ms: int = DEFAULT_SETTLE_QUIET_MS,
        max_settle_ms: int = DEFAULT_SETTLE_MAX_MS,
        *,
        scope: Optional[str] = None,
        poll_interval_ms: int = 75,
        change_threshold: float = 1.5,
        mock_fast: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Wait for post-action screen transition to settle quiet (zero-blocking in mock mode)."""
        with self._lock:
            if not self.screen_vision_enabled:
                return {"ok": False, "settled": False, "error_code": "screen_vision_disabled", "polls": 0}
            eff_scope = normalize_scope(scope, default=self.default_scope)
            grabber = self._grabber
            win_provider = self._window_provider
            kws = list(self.sensitive_keywords)
            base_thumb = self._dedupe_state.get("last_thumb")
            self_pid = self._self_pid
        return wait_for_screen_settle(
            quiet_ms=quiet_ms,
            max_settle_ms=max_settle_ms,
            scope=eff_scope,
            poll_interval_ms=poll_interval_ms,
            change_threshold=change_threshold,
            grabber=grabber,
            window_provider=win_provider,
            sensitive_keywords=kws,
            self_pid=self_pid,
            self_hwnds=self._current_self_hwnds(),
            baseline_thumb=base_thumb,
            mock_fast=mock_fast,
            _observe=self.memory.observer(),
        )

    def update_settings(
        self,
        *,
        screen_vision_enabled: Optional[bool] = None,
        continuous_watch_enabled: Optional[bool] = None,
        default_scope: Optional[str] = None,
        max_width: Optional[int] = None,
        jpeg_quality: Optional[int] = None,
        watch_interval_s: Optional[float] = None,
        sensitive_keywords: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        revoke = (screen_vision_enabled is False or continuous_watch_enabled is False
                  or sensitive_keywords is not None or default_scope is not None)
        if revoke:
            self.memory.end()  # invalidate even if an in-flight grab holds _lock
        with self._lock:
            if screen_vision_enabled is not None:
                if type(screen_vision_enabled) is not bool:
                    raise ValueError("screen_vision_enabled 必须是布尔值。")
                self.screen_vision_enabled = screen_vision_enabled
                if not self.screen_vision_enabled:
                    self.continuous_watch_enabled = False
                    self._invalidate_observation_locked()
            if continuous_watch_enabled is not None:
                if type(continuous_watch_enabled) is not bool:
                    raise ValueError("continuous_watch_enabled 必须是布尔值。")
                if continuous_watch_enabled and not self.screen_vision_enabled:
                    # Turning on continuous watch requires master switch enabled
                    self.screen_vision_enabled = True
                self.continuous_watch_enabled = continuous_watch_enabled
                if self.continuous_watch_enabled:
                    self.reset_dedupe()
            if default_scope is not None:
                sc = str(default_scope).strip().lower()
                if sc not in SUPPORTED_CAPTURE_SCOPES:
                    raise ValueError(f"不支持的截取范围：{default_scope}（可选 window 或 screen）")
                if sc != self.default_scope:
                    self.default_scope = sc
                    self.reset_dedupe()
            if max_width is not None:
                mw = int(max_width)
                if mw < 320 or mw > 3840:
                    raise ValueError("max_width 须在 320 至 3840 之间。")
                self.max_width = mw
            if jpeg_quality is not None:
                jq = int(jpeg_quality)
                if jq < 30 or jq > 95:
                    raise ValueError("jpeg_quality 须在 30 至 95 之间。")
                self.jpeg_quality = jq
            if watch_interval_s is not None:
                wi = float(watch_interval_s)
                if wi < MIN_WATCH_INTERVAL_S or wi > MAX_WATCH_INTERVAL_S:
                    raise ValueError(f"watch_interval_s 须在 {MIN_WATCH_INTERVAL_S} 至 {MAX_WATCH_INTERVAL_S} 秒之间。")
                self.watch_interval_s = round(wi, 2)
            if sensitive_keywords is not None:
                if isinstance(sensitive_keywords, str):
                    parts = [p.strip() for p in sensitive_keywords.replace("，", ",").replace("\n", ",").split(",")]
                    self.sensitive_keywords = normalize_sensitive_keywords(parts)
                elif isinstance(sensitive_keywords, (list, tuple)):
                    self.sensitive_keywords = normalize_sensitive_keywords(sensitive_keywords)
                else:
                    raise ValueError("sensitive_keywords 必须是字符串列表或逗号分隔文本。")
            if revoke:
                self.memory.end()  # also cancel any enable racing the settings change
            self._save()
            return self.snapshot()

    def _current_self_hwnds(self) -> List[int]:
        if self._get_self_hwnds is None:
            return []
        try:
            return [int(h) for h in (self._get_self_hwnds() or []) if h]
        except Exception:
            return []

    def peek_top_business_window(self) -> Optional[Dict[str, Any]]:
        """Inspect top visible business window without capturing pixels (isolated-safe)."""
        if self._window_provider is not None:
            try:
                z_windows = list(self._window_provider() or [])
            except Exception:
                z_windows = []
        elif self._grabber is not None and isinstance(self._grabber, NullBlockedScreenGrabber):
            z_windows = []
        else:
            z_windows = enumerate_windows_z_order_win32()
        return select_target_business_window(
            z_windows,
            self_pid=self._self_pid,
            self_hwnds=self._current_self_hwnds(),
        )

    def capture(
        self,
        *,
        scope: Optional[str] = None,
        dedupe: bool = False,
        trigger: str = "tool_look_at_screen",
        focus: str = "",
        emit_dedupe_event: bool = False,
        grid_overlay: Optional[bool] = None,
        max_width: Optional[int] = None,
        jpeg_quality: Optional[int] = None,
        include_raw_image: bool = False,
    ) -> Dict[str, Any]:
        """Execute a policy-checked, in-memory screen frame capture.

        By default (`grid_overlay=None`), the 0-1000 coordinate grid ruler is enabled ONLY for
        on-demand `look_at_screen` (`trigger == 'tool_look_at_screen'`) and kept OFF for
        continuous watch to avoid visual clutter during passive monitoring.
        """
        eff_grid_overlay = (trigger == "tool_look_at_screen") if grid_overlay is None else bool(grid_overlay)
        with self._lock:
            enabled = self.screen_vision_enabled
            eff_scope = normalize_scope(scope, default=self.default_scope)
            mw = int(max_width) if max_width is not None else self.max_width
            jq = int(jpeg_quality) if jpeg_quality is not None else self.jpeg_quality
            kws = list(self.sensitive_keywords)

        if not enabled:
            with self._lock:
                self._disabled_intercept_count += 1
            res = {
                "ok": False,
                "blocked": True,
                "deduped": False,
                "error_code": "screen_vision_disabled",
                "scope": eff_scope,
                "error": "屏幕视觉总开关已关闭，已拦截本次看屏请求。",
                "jpeg_bytes": None,
            }
            self._emit_event(
                {
                    "status": "disabled",
                    "trigger": trigger,
                    "scope": eff_scope,
                    "error_code": "screen_vision_disabled",
                    "summary": "已拦截：屏幕视觉总开关已关闭",
                }
            )
            return res

        with self._lock:
            isolated_start = self.memory.new_frame() if self.memory.available else None
            res = capture_frame_detailed(
                scope=eff_scope,
                max_width=mw,
                quality=jq,
                dedupe=dedupe,
                grid_overlay=eff_grid_overlay,
                optimize_jpeg=trigger == "gui_agent",
                include_raw_image=bool(include_raw_image),
                grabber=self._grabber,
                window_provider=self._window_provider,
                sensitive_keywords=kws,
                self_pid=self._self_pid,
                self_hwnds=self._current_self_hwnds(),
                dedupe_state=self._dedupe_state,
            )

            # Publish image and physical metadata together; a deduped frame was never shown
            # and must never renew the 5s TTL of an earlier frame.
            if not res.get("ok"):
                self._invalidate_observation_locked()
            elif not res.get("deduped"):
                # GetTickCount64 can be identical for separate captures of the same window.
                self._capture_sequence += 1
                res["capture_meta"]["capture_sequence"] = self._capture_sequence
                self._last_capture_meta = _copy_capture_meta(res.get("capture_meta"))
                self._last_frame_image = self._dedupe_state.get("last_frame_image")
                self._isolated_start = isolated_start
            else:
                self._isolated_start = None

        if res.get("blocked") and res.get("error_code") == "blocked_sensitive_window":
            with self._lock:
                self._blocked_sensitive_count += 1
                self._last_capture_ms = res.get("elapsed_ms")
            self._emit_event(
                {
                    "status": "blocked",
                    "trigger": trigger,
                    "scope": res.get("scope", eff_scope),
                    "error_code": "blocked_sensitive_window",
                    "matched_keyword": res.get("matched_keyword", ""),
                    "window_title": str(res.get("window_title") or "")[:80],
                    "elapsed_ms": res.get("elapsed_ms"),
                    "summary": f"隐私拦截：命中敏感窗口黑名单（{res.get('matched_keyword', '')}）",
                }
            )
            return res

        if not res.get("ok"):
            self._emit_event(
                {
                    "status": "error",
                    "trigger": trigger,
                    "scope": res.get("scope", eff_scope),
                    "error_code": str(res.get("error_code") or "capture_failed"),
                    "elapsed_ms": res.get("elapsed_ms"),
                    "summary": str(res.get("error") or "截帧失败")[:120],
                }
            )
            return res

        if res.get("deduped"):
            with self._lock:
                self._frames_deduped += 1
                self._last_capture_ms = res.get("elapsed_ms")
            if emit_dedupe_event:
                self._emit_event(
                    {
                        "status": "deduped",
                        "trigger": trigger,
                        "scope": res.get("scope", eff_scope),
                        "window_title": str(res.get("window_title") or "")[:80],
                        "elapsed_ms": res.get("elapsed_ms"),
                        "summary": "画面静止未变化，已跳过重复发帧",
                    }
                )
            return res

        with self._lock:
            self._frames_captured += 1
            self._last_capture_ms = res.get("elapsed_ms")
            self._last_frame_bytes = int(res.get("bytes") or 0)
            self._last_frame_size = [int(res.get("width") or 0), int(res.get("height") or 0)]
            self._last_window_title = str(res.get("window_title") or "")[:100]
            self._last_scope = str(res.get("scope") or eff_scope)
            self._last_capture_at = round(time.time(), 3)

        if focus:
            res["focus"] = str(focus)[:120]
        return res

    def mark_frame_sent(
        self,
        capture_res: Dict[str, Any],
        *,
        trigger: str = "tool_look_at_screen",
    ) -> Dict[str, Any]:
        """Record metadata after a captured frame is successfully pushed over Gemini Live WS."""
        with self._lock:
            self._frames_sent += 1
            total_sent = self._frames_sent
        scope_label = "活动窗口" if capture_res.get("scope") == "window" else "全屏"
        title = str(capture_res.get("window_title") or scope_label)[:60]
        size_kb = round((int(capture_res.get("bytes") or 0)) / 1024.0, 1)
        w = int(capture_res.get("width") or 0)
        h = int(capture_res.get("height") or 0)
        evt = {
            "status": "sent",
            "trigger": trigger,
            "scope": capture_res.get("scope", self.default_scope),
            "window_title": title,
            "bytes": int(capture_res.get("bytes") or 0),
            "width": w,
            "height": h,
            "elapsed_ms": capture_res.get("elapsed_ms"),
            "grid_overlay": bool(capture_res.get("grid_overlay", False)),
            "frames_sent": total_sent,
            "summary": f"已发帧（{scope_label} · {title} · {w}×{h} · {size_kb}KB）",
        }
        self._emit_event(evt)
        return evt

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "ready": Image is not None and ImageGrab is not None,
                "version": SCREEN_VISION_VERSION,
                "tools": list(SCREEN_VISION_TOOL_NAMES),
                "screen_vision_enabled": self.screen_vision_enabled,
                "continuous_watch_enabled": self.continuous_watch_enabled,
                "continuous_watch_running": self._watch_running,
                "grid_overlay_for_look_at_screen": True,
                "grid_overlay_for_continuous_watch": False,
                "default_scope": self.default_scope,
                "supported_scopes": list(SUPPORTED_CAPTURE_SCOPES),
                "max_width": self.max_width,
                "jpeg_quality": self.jpeg_quality,
                "watch_interval_s": self.watch_interval_s,
                "sensitive_keywords": list(self.sensitive_keywords),
                "frames_captured": self._frames_captured,
                "frames_sent": self._frames_sent,
                "frames_deduped": self._frames_deduped,
                "blocked_sensitive_count": self._blocked_sensitive_count,
                "disabled_intercept_count": self._disabled_intercept_count,
                "last_capture_ms": self._last_capture_ms,
                "last_frame_bytes": self._last_frame_bytes,
                "last_frame_size": list(self._last_frame_size) if self._last_frame_size else None,
                "last_window_title": self._last_window_title,
                "last_scope": self._last_scope,
                "last_capture_at": self._last_capture_at,
                "last_capture_meta": _copy_capture_meta(self._last_capture_meta),
                "in_memory_only": True,
                "disk_persisted_frames": 0,
                "free_tier_notice": "截帧仅在内存流转、绝不落盘；Google Gemini 免费层数据可能用于改进服务，处理敏感内容建议切付费层或关闭看屏。",
                "last_event": dict(self._last_event) if self._last_event else None,
                "recent_events": list(self._audit_log)[-8:],
            }


# ── Event-Gated Low-Frequency Real-Time Desktop Vision Stream (E1) ───────────────


class EventGatedLiveVisionStream:
    """Event-gated low-frequency real-time desktop vision stream for Gemini Live (E1).

    Design invariants:
    - Static desktop + no speech -> 0 frames sent, 0 JPEG encodes, 0 extra bandwidth.
    - Three event triggers under strict rate limiting:
        1. `visual_change`: substantial pixel change (> mad_threshold) -> <= max_fps (default 1.0 FPS / 1000ms)
        2. `window_switch`: foreground business window switch -> <= max_fps (default 1.0 FPS / 1000ms)
        3. `user_speech`: user speech onset / first inputTranscription -> fast fill-in debounced at >= 500ms
    - Compact in-RAM JPEG encoding (default max_width=768, jpeg_quality=58, ~20-45 KB/frame, never written to disk).
    - Bounded 1-slot drop-oldest async sender thread: drops stale queued frame on congestion (`frames_dropped_busy`)
      and never blocks audio duplex or caller threads.
    - Reuses D1 self-window exclusion & orb region neutralization + sensitive window blocklist (never grabs pixels
      when a sensitive password/payment/private window is active).
    - Instant clean stop, buffer clear, and zero thread leaks on emergency_stop / disconnect / permission revoke /
      mode switch / shutdown.
    """

    def __init__(
        self,
        *,
        screen_vision: ScreenVisionManager,
        send_frame: Callable[[bytes, str], bool],
        is_allowed: Callable[[], bool],
        max_width: int = DEFAULT_LIVE_VISION_MAX_WIDTH,
        jpeg_quality: int = DEFAULT_LIVE_VISION_JPEG_QUALITY,
        max_fps: float = DEFAULT_LIVE_VISION_MAX_FPS,
        speech_debounce_ms: int = DEFAULT_LIVE_VISION_SPEECH_DEBOUNCE_MS,
        poll_interval_s: float = DEFAULT_LIVE_VISION_POLL_INTERVAL_S,
        mad_threshold: float = DEFAULT_DEDUPE_MAD_THRESHOLD,
        on_visual_change: Optional[Callable[[Dict[str, Any]], None]] = None,
        enabled: bool = True,
        clock: Optional[Callable[[], float]] = None,
    ):
        self._screen_vision = screen_vision
        self._send_frame = send_frame
        self._is_allowed = is_allowed
        self._on_visual_change = on_visual_change
        self._max_width = max(320, min(1920, int(max_width)))
        self._jpeg_quality = max(30, min(95, int(jpeg_quality)))
        self._max_fps = max(0.1, min(5.0, float(max_fps)))
        self._speech_debounce_ms = max(100, min(5000, int(speech_debounce_ms)))
        self._poll_interval_s = max(0.02, min(2.0, float(poll_interval_s)))
        self._mad_threshold = max(0.1, float(mad_threshold))
        self._clock = clock if clock is not None else time.monotonic

        self._lock = threading.RLock()
        self._send_cond = threading.Condition(self._lock)
        self._wake_evt = threading.Event()
        self._stop_evt = threading.Event()

        self._enabled: bool = bool(enabled)
        self._active: bool = False
        self._session_epoch: int = 0
        self._poll_thread: Optional[threading.Thread] = None
        self._sender_thread: Optional[threading.Thread] = None

        # Bounded 1-slot pending queue: (jpeg_bytes, trigger, width, height, window_title, epoch, frame_meta, rgb_img)
        self._pending_frame: Optional[Tuple[bytes, str, int, int, str, int, Optional[Dict[str, Any]], Optional[Any]]] = None
        self._sender_busy: bool = False
        self._speech_pending: bool = False
        self._last_sent_frame_meta: Optional[Dict[str, Any]] = None
        self._last_sent_frame_image: Optional[Any] = None

        # Independent baseline state (never mutates ScreenVisionManager._dedupe_state or _last_capture_meta)
        self._baseline_initialized: bool = False
        self._last_md5: Optional[str] = None
        self._last_thumb: Optional[bytes] = None
        self._last_window_key: Optional[Tuple[int, str, str]] = None
        self._last_enqueue_mono: Optional[float] = None

        # Lightweight telemetry counters exposed in /api/status -> live_vision_stream
        self._frames_sent: int = 0
        self._frames_skipped_unchanged: int = 0
        self._frames_skipped_sensitive: int = 0
        self._frames_dropped_busy: int = 0
        self._last_frame_bytes: int = 0
        self._last_trigger: str = ""
        self._last_sent_mono: Optional[float] = None

    @property
    def enabled(self) -> bool:
        with self._lock:
            return self._enabled

    @property
    def active(self) -> bool:
        with self._lock:
            return self._active

    def set_enabled(self, enabled: bool) -> bool:
        with self._lock:
            self._enabled = bool(enabled)
        if not self._enabled:
            self.stop(reason="disabled")
            return False
        return self.sync(reason="enabled")

    def _effective_sensitive_keywords(self) -> List[str]:
        with self._screen_vision._lock:
            base = list(self._screen_vision.sensitive_keywords)
        return normalize_sensitive_keywords(base + list(LIVE_VISION_EXTRA_SENSITIVE_KEYWORDS))

    def _check_allowed(self) -> bool:
        with self._lock:
            if not self._enabled:
                return False
        try:
            return bool(self._is_allowed())
        except Exception:
            return False

    def start(self) -> bool:
        """Start background poll + non-blocking sender threads if enabled & allowed."""
        if not self._check_allowed():
            return False
        with self._lock:
            if (
                self._active
                and self._poll_thread is not None
                and self._poll_thread.is_alive()
                and self._sender_thread is not None
                and self._sender_thread.is_alive()
            ):
                return True
            self._session_epoch += 1
            epoch = self._session_epoch
            self._stop_evt.clear()
            self._wake_evt.clear()
            self._pending_frame = None
            self._sender_busy = False
            self._speech_pending = False
            self._last_sent_frame_meta = None
            self._last_sent_frame_image = None
            self._baseline_initialized = False
            self._last_md5 = None
            self._last_thumb = None
            self._last_window_key = None
            self._active = True

            send_th = threading.Thread(
                target=self._send_loop,
                args=(epoch,),
                name="live-vision-stream-send",
                daemon=True,
            )
            poll_th = threading.Thread(
                target=self._poll_loop,
                args=(epoch,),
                name="live-vision-stream-poll",
                daemon=True,
            )
            self._sender_thread = send_th
            self._poll_thread = poll_th
            send_th.start()
            poll_th.start()
            return True

    def stop(self, reason: str = "stopped") -> None:
        """Immediately stop worker threads, clear all buffered frames & baseline state (zero thread leak)."""
        with self._lock:
            self._session_epoch += 1
            self._active = False
            self._stop_evt.set()
            self._wake_evt.set()
            self._pending_frame = None
            self._speech_pending = False
            self._last_sent_frame_meta = None
            self._last_sent_frame_image = None
            self._baseline_initialized = False
            self._last_md5 = None
            self._last_thumb = None
            self._last_window_key = None
            self._send_cond.notify_all()
            poll_th = self._poll_thread
            send_th = self._sender_thread
            self._poll_thread = None
            self._sender_thread = None
        cur = threading.current_thread()
        if poll_th is not None and poll_th.is_alive() and poll_th is not cur:
            poll_th.join(timeout=2.0)
        if send_th is not None and send_th.is_alive() and send_th is not cur:
            send_th.join(timeout=2.0)

    def sync(self, reason: str = "sync") -> bool:
        """Start if enabled & allowed, otherwise immediately stop and clear buffers."""
        if not self._check_allowed():
            with self._lock:
                needs_stop = (
                    self._active
                    or self._poll_thread is not None
                    or self._sender_thread is not None
                    or self._pending_frame is not None
                )
            if needs_stop:
                self.stop(reason=reason)
            return False
        return self.start()

    def notify_user_speech(self) -> bool:
        """O(1) non-blocking signal that user speech started (triggers fast fill-in frame with 500ms debounce)."""
        with self._lock:
            if not self._active or self._stop_evt.is_set():
                return False
            self._speech_pending = True
        self._wake_evt.set()
        return True

    def _enqueue_frame_locked(
        self,
        *,
        jpeg_bytes: bytes,
        trigger: str,
        width: int,
        height: int,
        window_title: str,
        epoch: int,
        frame_meta: Optional[Dict[str, Any]] = None,
        rgb_image: Optional[Any] = None,
    ) -> bool:
        """Enqueue into the bounded 1-slot sender buffer (must hold self._lock). Drops old unsent frame if full."""
        if self._stop_evt.is_set() or self._session_epoch != epoch or not self._active:
            return False
        if self._pending_frame is not None:
            self._frames_dropped_busy += 1
        self._pending_frame = (jpeg_bytes, trigger, width, height, window_title, epoch, frame_meta, rgb_image)
        self._send_cond.notify()
        return True

    def _list_z_windows(self) -> List[Dict[str, Any]]:
        sv = self._screen_vision
        if sv._window_provider is not None:
            try:
                return list(sv._window_provider() or [])
            except Exception:
                return []
        if sv._grabber is not None and isinstance(sv._grabber, NullBlockedScreenGrabber):
            return []
        return enumerate_windows_z_order_win32()

    def poll_once(self, *, now: Optional[float] = None, _epoch: Optional[int] = None) -> Dict[str, Any]:
        """Execute one event-gated check cycle. Returns structured action summary without raw image bytes."""
        cur_now = float(self._clock()) if now is None else float(now)
        with self._lock:
            if not self._active or self._stop_evt.is_set():
                return {"action": "inactive"}
            epoch = self._session_epoch if _epoch is None else _epoch
            if epoch != self._session_epoch:
                return {"action": "inactive"}
            speech_triggered = self._speech_pending
            self._speech_pending = False
            last_enq = self._last_enqueue_mono
            baseline_ready = self._baseline_initialized
            last_win_key = self._last_window_key
            last_md5 = self._last_md5
            last_thumb = self._last_thumb

        if not self._check_allowed():
            return {"action": "not_allowed"}

        # Fast-path speech debounce: if within speech_debounce_ms of last send, skip grab entirely
        # (regular change interval 1000ms >= speech_debounce_ms 500ms, so neither trigger may fire yet).
        elapsed_ms = float("inf") if last_enq is None else max(0.0, (cur_now - last_enq) * 1000.0)
        if speech_triggered and elapsed_ms < float(self._speech_debounce_ms):
            return {"action": "throttled", "trigger": "user_speech"}

        sv = self._screen_vision
        with sv._lock:
            scope = normalize_scope(sv.default_scope)
            grabber = sv._grabber
            self_pid = sv._self_pid
        self_hwnds = sv._current_self_hwnds()
        eff_grabber = grabber if grabber is not None else _default_pillow_grabber

        # 1. Inspect Z-order windows (D1 self-window exclusion) & enforce sensitive window blocklist BEFORE grabbing!
        z_windows = self._list_z_windows()
        target_win = select_target_business_window(
            z_windows,
            self_pid=self_pid,
            self_hwnds=self_hwnds,
        )
        kws = self._effective_sensitive_keywords()
        matched_kw = match_sensitive_window(target_win, kws) if target_win is not None else None
        if matched_kw is None and scope == "screen":
            for win in z_windows:
                if not isinstance(win, dict):
                    continue
                if win.get("visible") is False or win.get("minimized") is True or win.get("cloaked") is True:
                    continue
                if is_parasite_self_window(win, self_pid=self_pid, self_hwnds=self_hwnds):
                    continue
                if is_skip_shell_window(win) or is_tool_or_tiny_widget_window(win):
                    continue
                mk = match_sensitive_window(win, kws)
                if mk is not None:
                    matched_kw = mk
                    break

        if matched_kw is not None:
            with self._lock:
                if self._session_epoch == epoch and not self._stop_evt.is_set():
                    self._frames_skipped_sensitive += 1
            return {"action": "skipped_sensitive", "matched_keyword": matched_kw}

        if isinstance(eff_grabber, NullBlockedScreenGrabber):
            return {"action": "blocked_isolated"}

        # 2. Resolve target bbox & window identity
        bbox: Optional[Tuple[int, int, int, int]] = None
        window_title = ""
        process_name = ""
        window_hwnd = 0
        if scope == "window":
            if target_win is not None and _is_valid_bbox(target_win.get("rect")):
                r = target_win["rect"]
                bbox = (int(r[0]), int(r[1]), int(r[2]), int(r[3]))
                window_title = str(target_win.get("title") or "")
                process_name = str(target_win.get("process_name") or "")
                window_hwnd = int(target_win.get("hwnd") or 0)
            else:
                bbox = None
                window_title = "全屏"
        else:
            bbox = None
            window_title = str(target_win.get("title") or "全屏") if target_win else "全屏"
            process_name = str(target_win.get("process_name") or "") if target_win else ""
            window_hwnd = int(target_win.get("hwnd") or 0) if target_win else 0

        window_key = (window_hwnd, window_title, process_name)

        # 3. Grab raw frame in RAM (strictly never persisted to disk)
        try:
            try:
                raw_img = eff_grabber(bbox, all_screens=True)
            except TypeError:
                raw_img = eff_grabber(bbox)
        except PermissionError:
            return {"action": "blocked_isolated"}
        except Exception:
            return {"action": "capture_failed"}

        if raw_img is None:
            return {"action": "empty_capture"}
        if isinstance(raw_img, (bytes, bytearray)):
            if Image is None:
                return {"action": "pillow_missing"}
            raw_img = Image.open(io.BytesIO(raw_img))

        rgb = raw_img.convert("RGB")
        # Neutralize D1 exact orb region before signature/encoding so breathing orb never causes false motion.
        runs = raw_img.info.get("_orb_runs", ()) if hasattr(raw_img, "info") else ()
        if runs:
            phys_bbox = bbox
            if phys_bbox is None and grabber is None:
                phys_bbox = get_virtual_screen_rect_win32()
            if phys_bbox is None and rgb.width >= 16 and rgb.height >= 16:
                phys_bbox = (0, 0, rgb.width, rgb.height)
            if phys_bbox is not None:
                l, t, right, bottom = phys_bbox
                visible = _clip_runs(runs, phys_bbox)
                area = sum((x2 - x) * (y2 - y) for x, y, x2, y2 in visible)
                if rgb.size == (right - l, bottom - t) and area * 50 <= rgb.width * rgb.height:
                    for x, y, x2, y2 in visible:
                        rgb.paste((128, 128, 128), (x - l, y - t, x2 - l, y2 - t))

        # 4. Low-overhead 64x36 grayscale fingerprint / pixel diff BEFORE any JPEG encoding
        sig_md5, thumb_bytes = compute_frame_signature(rgb)

        trigger: Optional[str] = None
        if speech_triggered:
            trigger = "user_speech"
        elif not baseline_ready:
            with self._lock:
                if self._session_epoch == epoch and not self._stop_evt.is_set():
                    self._baseline_initialized = True
                    self._last_window_key = window_key
                    self._last_md5 = sig_md5
                    self._last_thumb = thumb_bytes
            return {"action": "baseline"}
        else:
            win_switched = window_key != last_win_key
            vis_mad = mean_abs_thumb_diff(last_thumb, thumb_bytes) if sig_md5 != last_md5 else 0.0
            vis_changed = (sig_md5 != last_md5) and (vis_mad > self._mad_threshold)
            if win_switched:
                trigger = "window_switch"
            elif vis_changed:
                trigger = "visual_change"
                if self._on_visual_change is not None:
                    try:
                        self._on_visual_change(
                            {
                                "hwnd": int(window_hwnd or 0),
                                "title": window_title,
                                "process_name": process_name,
                                "mad": round(float(vis_mad), 2),
                                "trigger": trigger,
                            }
                        )
                    except Exception:
                        pass
            else:
                with self._lock:
                    if self._session_epoch == epoch and not self._stop_evt.is_set():
                        self._frames_skipped_unchanged += 1
                return {"action": "skipped_unchanged"}

        # 5. Enforce unified rate limit (<= 1.0 FPS for visual_change/window_switch, >= 500ms for user_speech)
        min_interval_ms = (
            float(self._speech_debounce_ms)
            if trigger == "user_speech"
            else (1000.0 / float(self._max_fps))
        )
        if elapsed_ms < min_interval_ms:
            # Do NOT update baseline when throttled so pending change will be sent once cooldown expires.
            return {"action": "throttled", "trigger": trigger}

        # 6. Compact in-RAM JPEG encode (max_width=768, quality=58, no grid overlay)
        jpeg_bytes, width, height, _enc_md5, _enc_thumb = _encode_image_to_jpeg(
            rgb,
            max_width=self._max_width,
            quality=self._jpeg_quality,
            grid_overlay=False,
            optimize_jpeg=True,
        )

        # 7. Final permission/lifecycle re-check before enqueueing
        if not self._check_allowed():
            return {"action": "not_allowed"}

        meta_bbox = bbox
        if meta_bbox is None and grabber is None:
            meta_bbox = get_virtual_screen_rect_win32()
        if meta_bbox is None and rgb.width >= 16 and rgb.height >= 16:
            meta_bbox = (0, 0, rgb.width, rgb.height)
        frame_meta: Dict[str, Any] = {
            "scope": scope,
            "bbox": tuple(meta_bbox) if meta_bbox is not None else None,
            "hwnd": int(window_hwnd or 0),
            "window_title": window_title,
            "process_name": process_name,
            "width": int(width),
            "height": int(height),
            "trigger": trigger,
            "monotonic_ts": float(cur_now),
            "source": "live_vision_stream",
        }

        with self._lock:
            if self._session_epoch != epoch or self._stop_evt.is_set() or not self._active:
                return {"action": "inactive"}
            self._baseline_initialized = True
            self._last_window_key = window_key
            self._last_md5 = sig_md5
            self._last_thumb = thumb_bytes
            self._last_enqueue_mono = cur_now
            enqueued = self._enqueue_frame_locked(
                jpeg_bytes=jpeg_bytes,
                trigger=trigger,
                width=width,
                height=height,
                window_title=window_title,
                epoch=epoch,
                frame_meta=frame_meta,
                rgb_image=rgb,
            )
        return {
            "action": "enqueued" if enqueued else "inactive",
            "trigger": trigger,
            "bytes": len(jpeg_bytes),
            "width": width,
            "height": height,
        }

    def _poll_loop(self, epoch: int) -> None:
        try:
            while not self._stop_evt.is_set():
                with self._lock:
                    if self._session_epoch != epoch or not self._active:
                        break
                if not self._check_allowed():
                    with self._lock:
                        if self._session_epoch == epoch:
                            self._active = False
                            self._pending_frame = None
                            self._stop_evt.set()
                            self._send_cond.notify_all()
                    break
                self._wake_evt.clear()
                try:
                    self.poll_once(_epoch=epoch)
                except Exception:
                    pass
                with self._lock:
                    should_wait = (
                        not self._stop_evt.is_set()
                        and self._session_epoch == epoch
                        and self._active
                        and not self._speech_pending
                    )
                if should_wait:
                    self._wake_evt.wait(timeout=self._poll_interval_s)
        finally:
            with self._lock:
                if self._poll_thread is threading.current_thread():
                    self._poll_thread = None
                if self._session_epoch == epoch:
                    self._active = False
                    self._stop_evt.set()
                    self._send_cond.notify_all()

    def _send_loop(self, epoch: int) -> None:
        try:
            while True:
                with self._lock:
                    while (
                        not self._stop_evt.is_set()
                        and self._session_epoch == epoch
                        and self._pending_frame is None
                    ):
                        self._send_cond.wait(timeout=0.25)
                    if self._stop_evt.is_set() or self._session_epoch != epoch:
                        self._pending_frame = None
                        self._sender_busy = False
                        break
                    item = self._pending_frame
                    self._pending_frame = None
                    self._sender_busy = True

                jpeg_bytes, trigger, _width, _height, _title, item_epoch, item_meta, item_rgb = item
                if item_epoch != epoch or self._stop_evt.is_set():
                    with self._lock:
                        self._sender_busy = False
                    continue

                if not self._check_allowed():
                    with self._lock:
                        self._sender_busy = False
                    continue

                ok = False
                try:
                    ok = bool(self._send_frame(jpeg_bytes, "image/jpeg"))
                except Exception:
                    ok = False

                with self._lock:
                    self._sender_busy = False
                    if self._session_epoch != epoch or self._stop_evt.is_set():
                        break
                    if ok:
                        self._frames_sent += 1
                        self._last_frame_bytes = len(jpeg_bytes)
                        self._last_trigger = trigger
                        self._last_sent_mono = float(self._clock())
                        if isinstance(item_meta, dict):
                            meta_copy = dict(item_meta)
                            meta_copy["monotonic_ts"] = self._last_sent_mono
                            self._last_sent_frame_meta = meta_copy
                            self._last_sent_frame_image = item_rgb
                    else:
                        self._frames_dropped_busy += 1
        finally:
            with self._lock:
                if self._sender_thread is threading.current_thread():
                    self._sender_thread = None
                self._sender_busy = False

    def get_last_sent_frame_meta(self) -> Optional[Dict[str, Any]]:
        """Return shallow copy of the most recently pushed Live vision frame metadata (read-only, in RAM)."""
        with self._lock:
            return dict(self._last_sent_frame_meta) if isinstance(self._last_sent_frame_meta, dict) else None

    def compare_patch_at(
        self,
        px: int,
        py: int,
        radius: int = DEFAULT_PATCH_RADIUS,
        *,
        threshold: float = DEFAULT_PATCH_MAD_THRESHOLD,
    ) -> Dict[str, Any]:
        """Compare live local pixel patch around `(px, py)` against the latest pushed Live vision frame."""
        with self._lock:
            if not self._enabled or not self._active:
                return {"ok": False, "skipped": True, "reason": "live_vision_inactive", "mad": 0.0, "changed": False}
            ref_img = self._last_sent_frame_image
            ref_bbox = (
                self._last_sent_frame_meta.get("bbox")
                if isinstance(self._last_sent_frame_meta, dict)
                else None
            )
        with self._screen_vision._lock:
            if not self._screen_vision.screen_vision_enabled:
                return {"ok": False, "skipped": True, "reason": "screen_vision_disabled", "mad": 0.0, "changed": False}
            grabber = self._screen_vision._grabber
        if ref_img is None or ref_bbox is None:
            return {"ok": False, "skipped": True, "reason": "no_cached_frame", "mad": 0.0, "changed": False}
        return compare_patch_at(
            px,
            py,
            radius=radius,
            threshold=threshold,
            grabber=grabber,
            cached_image=ref_img,
            cached_bbox=ref_bbox,
        )

    def snapshot(self) -> Dict[str, Any]:
        now = float(self._clock())
        with self._lock:
            last_age_ms = (
                round(max(0.0, (now - self._last_sent_mono) * 1000.0), 1)
                if self._last_sent_mono is not None
                else None
            )
            return {
                "enabled": bool(self._enabled),
                "active": bool(self._active),
                "max_fps": float(self._max_fps),
                "max_width": int(self._max_width),
                "jpeg_quality": int(self._jpeg_quality),
                "speech_debounce_ms": int(self._speech_debounce_ms),
                "frames_sent": int(self._frames_sent),
                "frames_skipped_unchanged": int(self._frames_skipped_unchanged),
                "frames_skipped_sensitive": int(self._frames_skipped_sensitive),
                "frames_dropped_busy": int(self._frames_dropped_busy),
                "last_frame_bytes": int(self._last_frame_bytes),
                "last_trigger": str(self._last_trigger),
                "last_sent_age_ms": last_age_ms,
                "in_memory_only": True,
            }
