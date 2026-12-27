"""Native Windows frameless floating window host powered by Win32 + system WebView2 Runtime.

Zero third-party dependencies: uses Python stdlib ctypes + Windows Win32/DWM APIs +
the pre-installed Microsoft Edge WebView2 Runtime (EmbeddedBrowserWebView.dll).

Design guarantees:
- Truly removes OS native titlebar & frame (no WS_CAPTION, WM_NCCALCSIZE = 0, client == window rect).
- Preserves browser security defaults (never disables web security, no admin rights).
- Native Windows 11 rounded corners, hairline border, and DWM drop shadow.
- Full window interactions: smooth top-bar drag (OS HTCAPTION move loop), double-click
  maximize/restore, minimize/maximize/restore/close controls, 4-edge + 4-corner native
  Win32 resize with DPI-aware minimum dimensions, Alt+F4 close, and clean teardown
  without touching any external Edge windows.
- Focus management never swallows F8 / Esc; minimizing hides WebView2 so rAF pauses.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import glob
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Dict, Mapping, Optional, Tuple
import winreg

sys.dont_write_bytecode = True


class WebView2UnavailableError(RuntimeError):
    """Raised when the system WebView2 Runtime cannot be located or initialized."""


# ── Win32 Constants ──────────────────────────────────────────────────────────

WS_OVERLAPPED = 0x00000000
WS_POPUP = 0x80000000
WS_CLIPCHILDREN = 0x02000000
WS_CLIPSIBLINGS = 0x04000000
WS_VISIBLE = 0x10000000
WS_MINIMIZE = 0x20000000
WS_MAXIMIZE = 0x01000000
WS_CAPTION = 0x00C00000
WS_BORDER = 0x00800000
WS_DLGFRAME = 0x00400000
WS_SYSMENU = 0x00080000
WS_THICKFRAME = 0x00040000
WS_MINIMIZEBOX = 0x00020000
WS_MAXIMIZEBOX = 0x00010000

WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_APPWINDOW = 0x00040000
WS_EX_NOACTIVATE = 0x08000000

CS_HREDRAW = 0x0002
CS_VREDRAW = 0x0001
CS_DBLCLKS = 0x0008

WM_NULL = 0x0000
WM_CREATE = 0x0001
WM_DESTROY = 0x0002
WM_MOVE = 0x0003
WM_SIZE = 0x0005
WM_ACTIVATE = 0x0006
WM_SETFOCUS = 0x0007
WM_CLOSE = 0x0010
WM_PAINT = 0x000F
WM_ERASEBKGND = 0x0014
WM_MOUSEACTIVATE = 0x0021
WM_GETMINMAXINFO = 0x0024
MA_NOACTIVATE = 3
WM_SETICON = 0x0080
WM_NCCALCSIZE = 0x0083
WM_NCHITTEST = 0x0084
WM_NCLBUTTONDOWN = 0x00A1
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105
WM_SYSCOMMAND = 0x0112
WM_TIMER = 0x0113
WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONUP = 0x0205
WM_CONTEXTMENU = 0x007B
WM_MOVING = 0x0216
WM_DPICHANGED = 0x02E0
WM_HOTKEY = 0x0312
WM_APP = 0x8000
WM_APP_EXEC = WM_APP + 101
WM_APP_TRAY = WM_APP + 102

SW_HIDE = 0
SW_SHOWNORMAL = 1
SW_SHOWMINIMIZED = 2
SW_MAXIMIZE = 3
SW_SHOWNOACTIVATE = 4
SW_SHOW = 5
SW_MINIMIZE = 6
SW_RESTORE = 9

HWND_TOP = ctypes.c_void_p(0)
HWND_TOPMOST = ctypes.c_void_p(-1)
HWND_NOTOPMOST = ctypes.c_void_p(-2)

SIZE_RESTORED = 0
SIZE_MINIMIZED = 1
SIZE_MAXIMIZED = 2

HTCLIENT = 1
HTCAPTION = 2
HTLEFT = 10
HTRIGHT = 11
HTTOP = 12
HTTOPLEFT = 13
HTTOPRIGHT = 14
HTBOTTOM = 15
HTBOTTOMLEFT = 16
HTBOTTOMRIGHT = 17

SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
SWP_SHOWWINDOW = 0x0040

MONITOR_DEFAULTTONEAREST = 0x00000002

DWMWA_NCRENDERING_POLICY = 2
DWMNCRP_USEWINDOWSTYLE = 0
DWMNCRP_DISABLED = 1
DWMNCRP_ENABLED = 2
DWMWA_USE_IMMERSIVE_DARK_MODE = 20
DWMWA_WINDOW_CORNER_PREFERENCE = 33
DWMWA_BORDER_COLOR = 34
DWMWA_COLOR_NONE = 0xFFFFFFFE
DWMWCP_DONOTROUND = 1
DWMWCP_ROUND = 2
RGN_OR = 2
STOCK_BLACK_BRUSH = 4
SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

WH_KEYBOARD_LL = 13
HC_ACTION = 0

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000

VK_SHIFT = 0x10
VK_CONTROL = 0x11
VK_MENU = 0x12
VK_ESCAPE = 0x1B
VK_SPACE = 0x20
VK_LWIN = 0x5B
VK_RWIN = 0x5C
VK_F4 = 0x73
VK_F8 = 0x77

HOTKEY_ID_TOGGLE = 0x5041
TRAY_ICON_UID = 0x5042
ORB_POLL_TIMER_ID = 0x5061
ORB_ANIM_TIMER_ID = 0x5062
IDM_TRAY_TOGGLE = 1001
IDM_TRAY_EXIT = 1002

NIM_ADD = 0x00000000
NIM_MODIFY = 0x00000001
NIM_DELETE = 0x00000002
NIF_MESSAGE = 0x00000001
NIF_ICON = 0x00000002
NIF_TIP = 0x00000004

MF_STRING = 0x0000
MF_SEPARATOR = 0x0800
TPM_LEFTALIGN = 0x0000
TPM_BOTTOMALIGN = 0x0020
TPM_RIGHTBUTTON = 0x0002
TPM_NONOTIFY = 0x0080
TPM_RETURNCMD = 0x0100

ICON_SMALL = 0
ICON_BIG = 1
IDI_APPLICATION = 32512
IMAGE_ICON = 1
LR_LOADFROMFILE = 0x0010
LR_DEFAULTSIZE = 0x0040
SM_CXICON = 11
SM_CYICON = 12
SM_CXSMICON = 49
SM_CYSMICON = 50
BI_RGB = 0
DIB_RGB_COLORS = 0

DEFAULT_ICON_PATH = Path(__file__).resolve().parent / "web" / "assets" / "parasite.ico"

TRAY_MENU_LABELS = ("显示/隐藏 parasite", "退出 parasite")
DEFAULT_PTT_HOTKEY = "F8"
DEFAULT_TOGGLE_HOTKEY = "Ctrl+Alt+Space"

COMPACT_WIDTH_DIP = 460
WIDE_WIDTH_DIP = 1180
DEFAULT_HEIGHT_DIP = 720
DEFAULT_STARTUP_WIDTH_DIP = WIDE_WIDTH_DIP
DEFAULT_STARTUP_HEIGHT_DIP = DEFAULT_HEIGHT_DIP
WIDE_THRESHOLD_DIP = 780
MINI_ORB_DIAMETER_DIP = 62
MINI_ORB_CANVAS_DIP = 104
MINI_ORB_WIDTH_DIP = MINI_ORB_CANVAS_DIP
MINI_ORB_HEIGHT_DIP = MINI_ORB_CANVAS_DIP
MINI_ORB_EXPANDED_V_WIDTH_DIP = 268
MINI_ORB_EXPANDED_V_HEIGHT_DIP = 304
MINI_ORB_EXPANDED_H_WIDTH_DIP = 332
MINI_ORB_EXPANDED_H_HEIGHT_DIP = 232
MINI_ORB_EDGE_SNAP_DIP = 28
MINI_ORB_PEEK_IDLE_DELAY_S = 1.5
MINI_ORB_PEEK_VISIBLE_RATIO = 0.48

IDC_ARROW = 32512
GWL_STYLE = -16
GWL_EXSTYLE = -20
COINIT_APARTMENTTHREADED = 0x2
S_OK = 0
E_NOINTERFACE = -2147467262  # 0x80004002

DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = ctypes.c_void_p(-4)

WEBVIEW2_CLIENT_GUID = "{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
TARGET_COMPAT_VERSION = "110.0.1587.40"

# Injected before any page script executes so frameless UI renders with zero flash
FRAMELESS_BOOT_SCRIPT = r"""
(() => {
  try {
    window.__ORCA_WINDOW_SHELL__ = {
      frameless: true,
      globalHotkeyActive: false,
      trayActive: false,
      visible: true,
      post(action, extra = {}) {
        try {
          window.chrome?.webview?.postMessage(JSON.stringify({
            type: 'window_control',
            action,
            ...extra,
          }));
          return true;
        } catch {
          return false;
        }
      },
      startDrag() { return this.post('drag'); },
      startResize(edge) { return this.post('resize', { edge }); },
      minimize() { return this.post('minimize'); },
      hideToTray() { return this.post('hide_to_tray'); },
      toggleMaximize() { return this.post('toggle_maximize'); },
      close() { return this.post('close'); },
      setZoom(factor) { return this.post('set_zoom', { factor }); },
      setLayoutMode(mode, extra = {}) { return this.post('set_layout_mode', { mode, ...extra }); },
      setWindowSize(width, height) { return this.post('set_size', { width, height }); },
      moveOrbBy(dx, dy) { return this.post('move_orb_by', { dx: Math.round(dx), dy: Math.round(dy) }); },
      orbDragStart() { return this.post('orb_drag_start'); },
      orbDragMove(dx, dy) { return this.post('orb_drag_move', { dx: Math.round(dx || 0), dy: Math.round(dy || 0) }); },
      orbDragEnd() { return this.post('orb_drag_end'); },
      setOrbHover(hovered) { return this.post('orb_hover', { hovered: Boolean(hovered) }); },
      setOrbOverlay(bubbleVisible, menuOpen, overlayRects = null) {
        return this.post('orb_overlay', {
          bubble_visible: Boolean(bubbleVisible),
          menu_open: Boolean(menuOpen),
          overlay_rects: Array.isArray(overlayRects) ? overlayRects : null,
        });
      },
      setOrbActivity(voiceActive, thinkingActive = false) {
        return this.post('orb_activity', {
          voice_active: Boolean(voiceActive),
          thinking_active: Boolean(thinkingActive),
        });
      },
      saveOrbPos() { return this.post('save_orb_pos'); },
    };
    const applyRootAttrs = (maximized = false, focused = true) => {
      const root = document.documentElement;
      if (!root) return false;
      root.dataset.windowShell = 'frameless';
      if (!root.dataset.windowMaximized) root.dataset.windowMaximized = maximized ? 'true' : 'false';
      root.dataset.windowFocused = focused ? 'true' : 'false';
      return true;
    };
    if (!applyRootAttrs()) {
      document.addEventListener('DOMContentLoaded', () => applyRootAttrs(), { once: true });
    }
    window.chrome?.webview?.addEventListener('message', (ev) => {
      try {
        const msg = typeof ev.data === 'string' ? JSON.parse(ev.data) : ev.data;
        if (msg && msg.type === 'window_state') {
          if (window.__ORCA_WINDOW_SHELL__) {
            if (typeof msg.global_hotkey_active === 'boolean') {
              window.__ORCA_WINDOW_SHELL__.globalHotkeyActive = msg.global_hotkey_active;
            }
            if (typeof msg.tray_active === 'boolean') {
              window.__ORCA_WINDOW_SHELL__.trayActive = msg.tray_active;
            }
            if (typeof msg.visible === 'boolean') {
              window.__ORCA_WINDOW_SHELL__.visible = msg.visible;
            }
            if (typeof msg.layout_mode === 'string') {
              window.__ORCA_WINDOW_SHELL__.layoutMode = msg.layout_mode;
            }
            if (typeof msg.width_dip === 'number') {
              window.__ORCA_WINDOW_SHELL__.widthDip = msg.width_dip;
            }
            if (typeof msg.height_dip === 'number') {
              window.__ORCA_WINDOW_SHELL__.heightDip = msg.height_dip;
            }
          }
          if (document.documentElement) {
            document.documentElement.dataset.windowShell = 'frameless';
            document.documentElement.dataset.windowMaximized = msg.maximized ? 'true' : 'false';
            document.documentElement.dataset.windowFocused = msg.focused ? 'true' : 'false';
          }
          window.dispatchEvent(new CustomEvent('orca:window-state', { detail: msg }));
        } else if (msg && msg.type === 'global_hotkey') {
          window.dispatchEvent(new CustomEvent('orca:global-hotkey', { detail: msg }));
        }
      } catch {}
    });
  } catch {}
})();
"""

# ── Win32 Structures & Prototypes ────────────────────────────────────────────

LRESULT = ctypes.c_ssize_t
WPARAM = ctypes.c_size_t
LPARAM = ctypes.c_ssize_t
HRESULT = ctypes.c_long

WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, WPARAM, LPARAM)
HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, WPARAM, LPARAM)
ENUMWINDOWSPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, LPARAM)
GW_OWNER = 4
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
ASFW_ANY = 0xFFFFFFFF


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    @classmethod
    def from_string(cls, s: str) -> "GUID":
        s = s.strip("{}").replace("-", "")
        d1 = int(s[0:8], 16)
        d2 = int(s[8:12], 16)
        d3 = int(s[12:16], 16)
        d4 = (ctypes.c_ubyte * 8)(*[int(s[16 + i * 2 : 18 + i * 2], 16) for i in range(8)])
        return cls(d1, d2, d3, d4)

    def to_bytes(self) -> bytes:
        return ctypes.string_at(ctypes.byref(self), ctypes.sizeof(self))


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
        ("hIconSm", wintypes.HICON),
    ]


class POINT(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


class RECT(ctypes.Structure):
    _fields_ = [
        ("left", wintypes.LONG),
        ("top", wintypes.LONG),
        ("right", wintypes.LONG),
        ("bottom", wintypes.LONG),
    ]


class MINMAXINFO(ctypes.Structure):
    _fields_ = [
        ("ptReserved", POINT),
        ("ptMaxSize", POINT),
        ("ptMaxPosition", POINT),
        ("ptMinTrackSize", POINT),
        ("ptMaxTrackSize", POINT),
    ]


class NCCALCSIZE_PARAMS(ctypes.Structure):
    _fields_ = [("rgrc", RECT * 3), ("lppos", ctypes.c_void_p)]


class MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", RECT),
        ("rcWork", RECT),
        ("dwFlags", wintypes.DWORD),
    ]


class MARGINS(ctypes.Structure):
    _fields_ = [
        ("cxLeftWidth", ctypes.c_int),
        ("cxRightWidth", ctypes.c_int),
        ("cyTopHeight", ctypes.c_int),
        ("cyBottomHeight", ctypes.c_int),
    ]


class PAINTSTRUCT(ctypes.Structure):
    _fields_ = [
        ("hdc", wintypes.HDC),
        ("fErase", wintypes.BOOL),
        ("rcPaint", RECT),
        ("fRestore", wintypes.BOOL),
        ("fIncUpdate", wintypes.BOOL),
        ("rgbReserved", ctypes.c_byte * 32),
    ]


class MSG(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("message", wintypes.UINT),
        ("wParam", WPARAM),
        ("lParam", LPARAM),
        ("time", wintypes.DWORD),
        ("pt", POINT),
    ]


class COREWEBVIEW2_COLOR(ctypes.Structure):
    _fields_ = [
        ("A", ctypes.c_ubyte),
        ("R", ctypes.c_ubyte),
        ("G", ctypes.c_ubyte),
        ("B", ctypes.c_ubyte),
    ]


class EventRegistrationToken(ctypes.Structure):
    _fields_ = [("value", ctypes.c_int64)]


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wintypes.DWORD),
        ("scanCode", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HICON),
        ("szTip", wintypes.WCHAR * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", wintypes.WCHAR * 256),
        ("uVersion", wintypes.UINT),
        ("szInfoTitle", wintypes.WCHAR * 64),
        ("dwInfoFlags", wintypes.DWORD),
        ("guidItem", GUID),
        ("hBalloonIcon", wintypes.HICON),
    ]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [
        ("bmiHeader", BITMAPINFOHEADER),
        ("bmiColors", wintypes.DWORD * 3),
    ]


class ICONINFO(ctypes.Structure):
    _fields_ = [
        ("fIcon", wintypes.BOOL),
        ("xHotspot", wintypes.DWORD),
        ("yHotspot", wintypes.DWORD),
        ("hbmMask", wintypes.HBITMAP),
        ("hbmColor", wintypes.HBITMAP),
    ]


user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
gdi32 = ctypes.windll.gdi32
ole32 = ctypes.windll.ole32
dwmapi = ctypes.windll.dwmapi
shell32 = ctypes.windll.shell32

user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
user32.DefWindowProcW.restype = LRESULT
user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
user32.RegisterClassExW.restype = wintypes.ATOM
user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
user32.UnregisterClassW.restype = wintypes.BOOL
user32.CreateWindowExW.argtypes = [
    wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, ctypes.c_void_p,
]
user32.CreateWindowExW.restype = wintypes.HWND
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.ShowWindow.restype = wintypes.BOOL
user32.UpdateWindow.argtypes = [wintypes.HWND]
user32.UpdateWindow.restype = wintypes.BOOL
user32.DestroyWindow.argtypes = [wintypes.HWND]
user32.DestroyWindow.restype = wintypes.BOOL
user32.IsWindow.argtypes = [wintypes.HWND]
user32.IsWindow.restype = wintypes.BOOL
user32.IsZoomed.argtypes = [wintypes.HWND]
user32.IsZoomed.restype = wintypes.BOOL
user32.IsIconic.argtypes = [wintypes.HWND]
user32.IsIconic.restype = wintypes.BOOL
user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(RECT)]
user32.GetWindowRect.restype = wintypes.BOOL
user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(RECT)]
user32.GetClientRect.restype = wintypes.BOOL
user32.SetWindowPos.argtypes = [
    wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
    ctypes.c_int, ctypes.c_int, wintypes.UINT,
]
user32.SetWindowPos.restype = wintypes.BOOL
user32.GetMessageW.argtypes = [ctypes.POINTER(MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
user32.GetMessageW.restype = wintypes.BOOL
user32.TranslateMessage.argtypes = [ctypes.POINTER(MSG)]
user32.TranslateMessage.restype = wintypes.BOOL
user32.DispatchMessageW.argtypes = [ctypes.POINTER(MSG)]
user32.DispatchMessageW.restype = LRESULT
user32.PostQuitMessage.argtypes = [ctypes.c_int]
user32.PostQuitMessage.restype = None
user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
user32.PostMessageW.restype = wintypes.BOOL
user32.SetTimer.argtypes = [wintypes.HWND, ctypes.c_size_t, wintypes.UINT, ctypes.c_void_p]
user32.SetTimer.restype = ctypes.c_size_t
user32.KillTimer.argtypes = [wintypes.HWND, ctypes.c_size_t]
user32.KillTimer.restype = wintypes.BOOL
user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
user32.SendMessageW.restype = LRESULT
user32.ReleaseCapture.argtypes = []
user32.ReleaseCapture.restype = wintypes.BOOL
user32.GetCursorPos.argtypes = [ctypes.POINTER(POINT)]
user32.GetCursorPos.restype = wintypes.BOOL
user32.LoadCursorW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
user32.LoadCursorW.restype = wintypes.HANDLE
user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
user32.MonitorFromWindow.restype = wintypes.HMONITOR
user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(MONITORINFO)]
user32.GetMonitorInfoW.restype = wintypes.BOOL
user32.GetKeyState.argtypes = [ctypes.c_int]
user32.GetKeyState.restype = ctypes.c_short
user32.GetSystemMetrics.argtypes = [ctypes.c_int]
user32.GetSystemMetrics.restype = ctypes.c_int
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.SetForegroundWindow.restype = wintypes.BOOL
user32.BringWindowToTop.argtypes = [wintypes.HWND]
user32.BringWindowToTop.restype = wintypes.BOOL
user32.AllowSetForegroundWindow.argtypes = [wintypes.DWORD]
user32.AllowSetForegroundWindow.restype = wintypes.BOOL
user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
user32.AttachThreadInput.restype = wintypes.BOOL
user32.EnumWindows.argtypes = [ENUMWINDOWSPROC, LPARAM]
user32.EnumWindows.restype = wintypes.BOOL
user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
user32.GetWindow.restype = wintypes.HWND
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
user32.GetWindowTextLengthW.restype = ctypes.c_int
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindowTextW.restype = ctypes.c_int
user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetClassNameW.restype = ctypes.c_int
user32.FillRect.argtypes = [wintypes.HDC, ctypes.POINTER(RECT), wintypes.HBRUSH]
user32.FillRect.restype = ctypes.c_int
user32.BeginPaint.argtypes = [wintypes.HWND, ctypes.POINTER(PAINTSTRUCT)]
user32.BeginPaint.restype = wintypes.HDC
user32.EndPaint.argtypes = [wintypes.HWND, ctypes.POINTER(PAINTSTRUCT)]
user32.EndPaint.restype = wintypes.BOOL
user32.InvalidateRect.argtypes = [wintypes.HWND, ctypes.POINTER(RECT), wintypes.BOOL]
user32.InvalidateRect.restype = wintypes.BOOL
user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.IsWindowVisible.restype = wintypes.BOOL
user32.GetForegroundWindow.argtypes = []
user32.GetForegroundWindow.restype = wintypes.HWND
user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
user32.GetAsyncKeyState.restype = ctypes.c_short
user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
user32.SetWindowsHookExW.restype = ctypes.c_void_p
user32.UnhookWindowsHookEx.argtypes = [ctypes.c_void_p]
user32.UnhookWindowsHookEx.restype = wintypes.BOOL
user32.CallNextHookEx.argtypes = [ctypes.c_void_p, ctypes.c_int, WPARAM, LPARAM]
user32.CallNextHookEx.restype = LRESULT
user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
user32.RegisterHotKey.restype = wintypes.BOOL
user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
user32.UnregisterHotKey.restype = wintypes.BOOL
user32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
user32.RegisterWindowMessageW.restype = wintypes.UINT
user32.CreatePopupMenu.argtypes = []
user32.CreatePopupMenu.restype = wintypes.HMENU
user32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, WPARAM, wintypes.LPCWSTR]
user32.AppendMenuW.restype = wintypes.BOOL
user32.TrackPopupMenuEx.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_int, ctypes.c_int, wintypes.HWND, ctypes.c_void_p]
user32.TrackPopupMenuEx.restype = wintypes.BOOL
user32.DestroyMenu.argtypes = [wintypes.HMENU]
user32.DestroyMenu.restype = wintypes.BOOL
user32.LoadIconW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
user32.LoadIconW.restype = wintypes.HICON
user32.LoadImageW.argtypes = [
    wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT,
    ctypes.c_int, ctypes.c_int, wintypes.UINT,
]
user32.LoadImageW.restype = wintypes.HANDLE
user32.CreateIconIndirect.argtypes = [ctypes.POINTER(ICONINFO)]
user32.CreateIconIndirect.restype = wintypes.HICON
user32.DestroyIcon.argtypes = [wintypes.HICON]
user32.DestroyIcon.restype = wintypes.BOOL
user32.SetWindowRgn.argtypes = [wintypes.HWND, wintypes.HRGN, wintypes.BOOL]
user32.SetWindowRgn.restype = ctypes.c_int

shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
shell32.Shell_NotifyIconW.restype = wintypes.BOOL

gdi32.CreateEllipticRgn.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int]
gdi32.CreateEllipticRgn.restype = wintypes.HRGN
gdi32.CreateRoundRectRgn.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int]
gdi32.CreateRoundRectRgn.restype = wintypes.HRGN
gdi32.CombineRgn.argtypes = [wintypes.HRGN, wintypes.HRGN, wintypes.HRGN, ctypes.c_int]
gdi32.CombineRgn.restype = ctypes.c_int
gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
gdi32.DeleteObject.restype = wintypes.BOOL

gdi32.CreateDIBSection.argtypes = [
    wintypes.HDC, ctypes.POINTER(BITMAPINFO), wintypes.UINT,
    ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.DWORD,
]
gdi32.CreateDIBSection.restype = wintypes.HBITMAP
gdi32.CreateBitmap.argtypes = [ctypes.c_int, ctypes.c_int, wintypes.UINT, wintypes.UINT, ctypes.c_void_p]
gdi32.CreateBitmap.restype = wintypes.HBITMAP

try:
    user32.GetDpiForWindow.argtypes = [wintypes.HWND]
    user32.GetDpiForWindow.restype = wintypes.UINT
except AttributeError:
    pass

try:
    user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
    user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
except AttributeError:
    pass

kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HMODULE
kernel32.GetCurrentThreadId.argtypes = []
kernel32.GetCurrentThreadId.restype = wintypes.DWORD
kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL
gdi32.CreateSolidBrush.argtypes = [wintypes.DWORD]
gdi32.CreateSolidBrush.restype = wintypes.HBRUSH
gdi32.GetStockObject.argtypes = [ctypes.c_int]
gdi32.GetStockObject.restype = wintypes.HGDIOBJ
gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
gdi32.DeleteObject.restype = wintypes.BOOL

if hasattr(user32, "GetWindowLongPtrW"):
    _get_window_long_ptr = user32.GetWindowLongPtrW
    _set_window_long_ptr = user32.SetWindowLongPtrW
else:
    _get_window_long_ptr = user32.GetWindowLongW
    _set_window_long_ptr = user32.SetWindowLongW
_get_window_long_ptr.argtypes = [wintypes.HWND, ctypes.c_int]
_get_window_long_ptr.restype = ctypes.c_ssize_t
_set_window_long_ptr.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
_set_window_long_ptr.restype = ctypes.c_ssize_t

ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
ole32.CoInitializeEx.restype = HRESULT
ole32.CoUninitialize.argtypes = []
ole32.CoUninitialize.restype = None
ole32.CoTaskMemAlloc.argtypes = [ctypes.c_size_t]
ole32.CoTaskMemAlloc.restype = ctypes.c_void_p
ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
ole32.CoTaskMemFree.restype = None

dwmapi.DwmSetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
dwmapi.DwmSetWindowAttribute.restype = HRESULT
dwmapi.DwmExtendFrameIntoClientArea.argtypes = [wintypes.HWND, ctypes.POINTER(MARGINS)]
dwmapi.DwmExtendFrameIntoClientArea.restype = HRESULT


# ── Helpers for COM VTables & Discovery ──────────────────────────────────────

IID_IUNKNOWN = GUID.from_string("{00000000-0000-0000-C000-000000000046}").to_bytes()
IID_ENV_OPTIONS = GUID.from_string("{2FDE08A8-1E9A-4766-8C05-95A9CEB9D1C5}").to_bytes()
IID_ENV_COMPLETED = GUID.from_string("{4E8A3389-C9D8-4BD2-B6B5-124FEE6CC14D}").to_bytes()
IID_CTRL_COMPLETED = GUID.from_string("{6C4819F3-C9B7-4260-8127-C9F5BDE7F68C}").to_bytes()
IID_WEB_MSG_HANDLER = GUID.from_string("{57213F19-00E6-49FA-8E07-898EA01ECBD2}").to_bytes()
IID_ACCEL_HANDLER = GUID.from_string("{B29C7E28-FA79-41A8-8E44-65811C76DCB2}").to_bytes()
IID_CONTROLLER2 = GUID.from_string("{C979903E-D4CA-4228-92EB-47EE3FA96EAB}")


def _co_alloc_wstr(text: str) -> ctypes.c_void_p:
    raw = (text + "\0").encode("utf-16-le")
    ptr = ole32.CoTaskMemAlloc(len(raw))
    if not ptr:
        raise MemoryError("CoTaskMemAlloc failed")
    ctypes.memmove(ptr, raw, len(raw))
    return ptr


def _vcall(com_ptr: ctypes.c_void_p, index: int, restype: Any, argtypes: list, *args: Any) -> Any:
    """Invoke a COM interface method by vtable index."""
    if not com_ptr:
        raise ValueError("Null COM pointer")
    ptr_val = com_ptr.value if isinstance(com_ptr, ctypes.c_void_p) else int(com_ptr)
    vtable = ctypes.cast(ptr_val, ctypes.POINTER(ctypes.c_void_p)).contents.value
    fn_addr = ctypes.cast(vtable, ctypes.POINTER(ctypes.c_void_p))[index]
    proto = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    fn = proto(fn_addr)
    return fn(ctypes.c_void_p(ptr_val), *args)


def _com_addref(ptr: Optional[ctypes.c_void_p]) -> None:
    if ptr and getattr(ptr, "value", ptr):
        _vcall(ptr, 1, wintypes.ULONG, [])


def _com_release(ptr: Optional[ctypes.c_void_p]) -> None:
    if ptr and getattr(ptr, "value", ptr):
        _vcall(ptr, 2, wintypes.ULONG, [])


def _com_qi(ptr: ctypes.c_void_p, iid: GUID) -> Optional[ctypes.c_void_p]:
    out = ctypes.c_void_p()
    hr = _vcall(ptr, 0, HRESULT, [ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(iid), ctypes.byref(out))
    if hr == S_OK and out.value:
        return out
    return None


class _COMObject:
    """Minimal Python-implemented COM object backed by an explicit vtable."""

    def __init__(self, iid_bytes: bytes, methods: list[Tuple[Any, Callable]]):
        self._iid_bytes = iid_bytes
        self._refcount = 1
        self._callbacks = []

        qi_type = ctypes.WINFUNCTYPE(HRESULT, ctypes.c_void_p, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p))
        addref_type = ctypes.WINFUNCTYPE(wintypes.ULONG, ctypes.c_void_p)
        release_type = ctypes.WINFUNCTYPE(wintypes.ULONG, ctypes.c_void_p)

        def _qi(this_ptr, riid_ptr, ppv_ptr):
            if not ppv_ptr:
                return -2147467261  # E_POINTER
            req = ctypes.string_at(riid_ptr, ctypes.sizeof(GUID))
            if req in (IID_IUNKNOWN, self._iid_bytes):
                self._refcount += 1
                ppv_ptr[0] = this_ptr
                return S_OK
            ppv_ptr[0] = None
            return E_NOINTERFACE

        def _addref(_this):
            self._refcount += 1
            return self._refcount

        def _release(_this):
            self._refcount = max(0, self._refcount - 1)
            return self._refcount

        all_cbs = [qi_type(_qi), addref_type(_addref), release_type(_release)]
        for fn_type, fn_impl in methods:
            all_cbs.append(fn_type(fn_impl))
        self._callbacks = all_cbs

        self._vtable = (ctypes.c_void_p * len(all_cbs))(*[ctypes.cast(cb, ctypes.c_void_p).value for cb in all_cbs])
        self._obj = ctypes.c_void_p(ctypes.addressof(self._vtable))
        self.ptr = ctypes.c_void_p(ctypes.addressof(self._obj))


def _parse_ver_tuple(ver: str) -> Tuple[int, ...]:
    nums = [int(x) for x in re.findall(r"\d+", ver)]
    return tuple(nums) if nums else (0,)


def find_webview2_dll() -> Optional[Path]:
    """Locate EmbeddedBrowserWebView.dll from pre-installed Edge WebView2 Runtime (x64)."""
    candidates: list[Tuple[Tuple[int, ...], Path]] = []

    # 1. Registry-declared WebView2 version
    reg_roots = [
        (winreg.HKEY_LOCAL_MACHINE, rf"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{WEBVIEW2_CLIENT_GUID}"),
        (winreg.HKEY_LOCAL_MACHINE, rf"SOFTWARE\Microsoft\EdgeUpdate\Clients\{WEBVIEW2_CLIENT_GUID}"),
        (winreg.HKEY_CURRENT_USER, rf"Software\Microsoft\EdgeUpdate\Clients\{WEBVIEW2_CLIENT_GUID}"),
    ]
    base_dirs = [
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Microsoft" / "EdgeWebView" / "Application",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Microsoft" / "EdgeWebView" / "Application",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "EdgeWebView" / "Application",
    ]
    for root, subkey in reg_roots:
        try:
            with winreg.OpenKey(root, subkey) as k:
                pv, _ = winreg.QueryValueEx(k, "pv")
                if pv and pv != "0.0.0.0":
                    for b in base_dirs:
                        p = b / pv / "EBWebView" / "x64" / "EmbeddedBrowserWebView.dll"
                        if p.is_file():
                            candidates.append((_parse_ver_tuple(pv), p))
        except OSError:
            pass

    # 2. Direct filesystem scan of installed WebView2 Runtime versions
    for b in base_dirs:
        if not b.is_dir():
            continue
        for match in glob.glob(str(b / "*" / "EBWebView" / "x64" / "EmbeddedBrowserWebView.dll")):
            p = Path(match)
            ver = p.parents[2].name
            candidates.append((_parse_ver_tuple(ver), p))

    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def _make_env_options(browser_args: str) -> _COMObject:
    get_wstr = ctypes.WINFUNCTYPE(HRESULT, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))
    put_wstr = ctypes.WINFUNCTYPE(HRESULT, ctypes.c_void_p, wintypes.LPCWSTR)
    get_bool = ctypes.WINFUNCTYPE(HRESULT, ctypes.c_void_p, ctypes.POINTER(wintypes.BOOL))
    put_bool = ctypes.WINFUNCTYPE(HRESULT, ctypes.c_void_p, wintypes.BOOL)

    state = {
        "args": browser_args,
        "lang": "",
        "ver": TARGET_COMPAT_VERSION,
        "sso": 0,
    }

    def get_args(_this, out_ptr):
        out_ptr[0] = _co_alloc_wstr(state["args"]) if state["args"] else None
        return S_OK

    def put_args(_this, val):
        state["args"] = val or ""
        return S_OK

    def get_lang(_this, out_ptr):
        out_ptr[0] = _co_alloc_wstr(state["lang"]) if state["lang"] else None
        return S_OK

    def put_lang(_this, val):
        state["lang"] = val or ""
        return S_OK

    def get_ver(_this, out_ptr):
        out_ptr[0] = _co_alloc_wstr(state["ver"]) if state["ver"] else None
        return S_OK

    def put_ver(_this, val):
        state["ver"] = val or TARGET_COMPAT_VERSION
        return S_OK

    def get_sso(_this, out_ptr):
        out_ptr[0] = state["sso"]
        return S_OK

    def put_sso(_this, val):
        state["sso"] = int(bool(val))
        return S_OK

    return _COMObject(
        IID_ENV_OPTIONS,
        [
            (get_wstr, get_args),
            (put_wstr, put_args),
            (get_wstr, get_lang),
            (put_wstr, put_lang),
            (get_wstr, get_ver),
            (put_wstr, put_ver),
            (get_bool, get_sso),
            (put_bool, put_sso),
        ],
    )


def _signed_loword(val: int) -> int:
    v = val & 0xFFFF
    return v - 0x10000 if v >= 0x8000 else v


def _signed_hiword(val: int) -> int:
    v = (val >> 16) & 0xFFFF
    return v - 0x10000 if v >= 0x8000 else v


EDGE_TO_HT = {
    "n": HTTOP,
    "s": HTBOTTOM,
    "e": HTRIGHT,
    "w": HTLEFT,
    "nw": HTTOPLEFT,
    "ne": HTTOPRIGHT,
    "sw": HTBOTTOMLEFT,
    "se": HTBOTTOMRIGHT,
}

# ── Hotkey Parsing, Single-Source Deduplication & Tray Lifecycle ──────────────

_NAMED_VKS: Dict[str, Tuple[int, str]] = {
    "SPACE": (VK_SPACE, "Space"),
    "SPACEBAR": (VK_SPACE, "Space"),
    "ESC": (VK_ESCAPE, "Esc"),
    "ESCAPE": (VK_ESCAPE, "Esc"),
    "TAB": (0x09, "Tab"),
    "ENTER": (0x0D, "Enter"),
    "RETURN": (0x0D, "Enter"),
    "BACKSPACE": (0x08, "Backspace"),
    "INSERT": (0x2D, "Insert"),
    "DELETE": (0x2E, "Delete"),
    "HOME": (0x24, "Home"),
    "END": (0x23, "End"),
    "PAGEUP": (0x21, "PageUp"),
    "PAGEDOWN": (0x22, "PageDown"),
    "UP": (0x26, "Up"),
    "DOWN": (0x28, "Down"),
    "LEFT": (0x25, "Left"),
    "RIGHT": (0x27, "Right"),
    "`": (0xC0, "`"),
    "GRAVE": (0xC0, "`"),
    "TILDE": (0xC0, "`"),
}
for _fn_idx in range(1, 25):
    _NAMED_VKS[f"F{_fn_idx}"] = (0x70 + _fn_idx - 1, f"F{_fn_idx}")
for _ch_code in range(ord("A"), ord("Z") + 1):
    _ch = chr(_ch_code)
    _NAMED_VKS[_ch] = (_ch_code, _ch)
for _digit in range(0, 10):
    _NAMED_VKS[str(_digit)] = (ord(str(_digit)), str(_digit))

_MOD_ALIASES: Dict[str, Tuple[int, str]] = {
    "CTRL": (MOD_CONTROL, "Ctrl"),
    "CONTROL": (MOD_CONTROL, "Ctrl"),
    "ALT": (MOD_ALT, "Alt"),
    "MENU": (MOD_ALT, "Alt"),
    "SHIFT": (MOD_SHIFT, "Shift"),
    "WIN": (MOD_WIN, "Win"),
    "META": (MOD_WIN, "Win"),
    "SUPER": (MOD_WIN, "Win"),
}


@dataclass(frozen=True)
class HotkeySpec:
    modifiers: int
    vk: int
    label: str


def parse_hotkey_spec(
    raw: Optional[str],
    *,
    default: str = DEFAULT_TOGGLE_HOTKEY,
    require_modifier: bool = False,
) -> HotkeySpec:
    """Parse a human-readable hotkey string (e.g. 'Ctrl+Alt+Space', 'F8') into Win32 modifiers + VK."""

    def _try_parse(text: str) -> Optional[HotkeySpec]:
        parts = [p.strip() for p in re.split(r"[+\s]+", text.strip()) if p.strip()]
        if not parts:
            return None
        mods = 0
        mod_order: list[str] = []
        vk: Optional[int] = None
        key_label: Optional[str] = None
        for token in parts:
            up = token.upper()
            if up in _MOD_ALIASES:
                flag, canonical = _MOD_ALIASES[up]
                if not (mods & flag):
                    mods |= flag
                    mod_order.append(canonical)
            elif up in _NAMED_VKS:
                if vk is not None:
                    return None  # Multiple non-modifier keys
                vk, key_label = _NAMED_VKS[up]
            else:
                return None
        if vk is None or key_label is None:
            return None
        if require_modifier and mods == 0:
            return None
        canonical_mods = [name for name in ("Ctrl", "Alt", "Shift", "Win") if name in mod_order]
        label = "+".join([*canonical_mods, key_label])
        return HotkeySpec(modifiers=mods, vk=vk, label=label)

    if raw and raw.strip():
        parsed = _try_parse(raw)
        if parsed is not None:
            return parsed
    fallback = _try_parse(default)
    if fallback is None:
        raise ValueError(f"Invalid default hotkey spec: {default!r}")
    return fallback


def resolve_hotkey_config(env: Optional[Mapping[str, str]] = None) -> Tuple[HotkeySpec, HotkeySpec]:
    """Resolve PTT key (default F8) and show/hide toggle hotkey (default Ctrl+Alt+Space) from env."""
    environ = os.environ if env is None else env
    ptt_raw = environ.get("PARASITE_PTT_HOTKEY") or environ.get("ORCA_PTT_HOTKEY") or DEFAULT_PTT_HOTKEY
    toggle_raw = (
        environ.get("PARASITE_TOGGLE_HOTKEY")
        or environ.get("ORCA_TOGGLE_HOTKEY")
        or DEFAULT_TOGGLE_HOTKEY
    )
    ptt_spec = parse_hotkey_spec(ptt_raw, default=DEFAULT_PTT_HOTKEY, require_modifier=False)
    toggle_spec = parse_hotkey_spec(toggle_raw, default=DEFAULT_TOGGLE_HOTKEY, require_modifier=True)
    return ptt_spec, toggle_spec


class GlobalHotkeyCoordinator:
    """Thread-safe single-source deduplication state machine for global PTT and toggle hotkeys.

    Guarantees:
    - Repeated OS WM_KEYDOWN events while holding F8 emit exactly ONE ptt_down.
    - Duplicate events from competing sources (e.g., global hook + focused DOM keydown/keyup)
      are deduplicated so one hold-release cycle triggers strictly ONE recording/send turn.
    - Stray keyup without an active hold is ignored.
    - Esc while globally held cleanly cancels and resets state.
    - Toggle hotkey is debounced so holding Ctrl+Alt+Space never flickers.
    """

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        toggle_debounce_s: float = 0.22,
    ):
        self._clock = clock
        self._toggle_debounce_s = float(toggle_debounce_s)
        self._lock = threading.Lock()
        self._ptt_held: bool = False
        self._active_source: Optional[str] = None
        self._ptt_seq: int = 0
        self._deduped_events: int = 0
        self._toggle_count: int = 0
        self._last_toggle_ts: float = -10.0

    @property
    def ptt_held(self) -> bool:
        with self._lock:
            return self._ptt_held

    def on_key_down(self, source: str = "global_hook") -> Optional[Dict[str, Any]]:
        with self._lock:
            if self._ptt_held:
                self._deduped_events += 1
                return None
            self._ptt_held = True
            self._active_source = source
            self._ptt_seq += 1
            return {
                "type": "global_hotkey",
                "action": "ptt_down",
                "source": source,
                "seq": self._ptt_seq,
            }

    def on_key_up(self, source: str = "global_hook") -> Optional[Dict[str, Any]]:
        with self._lock:
            if not self._ptt_held:
                self._deduped_events += 1
                return None
            if self._active_source and source != self._active_source:
                self._deduped_events += 1
                return None
            seq = self._ptt_seq
            self._ptt_held = False
            self._active_source = None
            return {
                "type": "global_hotkey",
                "action": "ptt_up",
                "source": source,
                "seq": seq,
                "discard": False,
                "reason": "",
            }

    def force_cancel(self, reason: str = "已按 Esc 取消本次录音") -> Optional[Dict[str, Any]]:
        with self._lock:
            if not self._ptt_held:
                return None
            seq = self._ptt_seq
            source = self._active_source or "global_hook"
            self._ptt_held = False
            self._active_source = None
            return {
                "type": "global_hotkey",
                "action": "ptt_up",
                "source": source,
                "seq": seq,
                "discard": True,
                "reason": reason,
            }

    def on_toggle_hotkey(self) -> Optional[Dict[str, Any]]:
        now = self._clock()
        with self._lock:
            if (now - self._last_toggle_ts) < self._toggle_debounce_s:
                self._deduped_events += 1
                return None
            self._last_toggle_ts = now
            self._toggle_count += 1
            return {
                "type": "global_hotkey",
                "action": "toggle_visibility",
                "toggle_count": self._toggle_count,
            }

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "ptt_held": self._ptt_held,
                "active_source": self._active_source,
                "ptt_seq": self._ptt_seq,
                "deduped_events": self._deduped_events,
                "toggle_count": self._toggle_count,
            }


class TrayLifecycleController:
    """Pure-Python lifecycle state machine for the Win32 Shell_NotifyIconW system tray icon."""

    def __init__(
        self,
        *,
        add_icon_fn: Callable[[], bool],
        delete_icon_fn: Callable[[], bool],
        show_window_fn: Callable[[], None],
        hide_window_fn: Callable[[], None],
        exit_app_fn: Callable[[], None],
        initially_visible: bool = True,
    ):
        self._add_icon_fn = add_icon_fn
        self._delete_icon_fn = delete_icon_fn
        self._show_window_fn = show_window_fn
        self._hide_window_fn = hide_window_fn
        self._exit_app_fn = exit_app_fn
        self._lock = threading.RLock()
        self.icon_added: bool = False
        self.window_visible: bool = bool(initially_visible)
        self.disposed: bool = False
        self.error: Optional[str] = None
        self.add_calls: int = 0
        self.delete_calls: int = 0

    def install(self) -> bool:
        with self._lock:
            if self.disposed or self.icon_added:
                return self.icon_added
            self.add_calls += 1
            ok = bool(self._add_icon_fn())
            self.icon_added = ok
            self.error = None if ok else "Shell_NotifyIconW(NIM_ADD) failed"
            return ok

    def on_taskbar_recreated(self) -> bool:
        with self._lock:
            if self.disposed:
                return False
            self.icon_added = False
            return self.install()

    def set_window_visible(self, visible: bool) -> None:
        with self._lock:
            self.window_visible = bool(visible)

    def toggle_window(self) -> bool:
        with self._lock:
            if self.disposed:
                return self.window_visible
            if self.window_visible:
                self._hide_window_fn()
                self.window_visible = False
            else:
                self._show_window_fn()
                self.window_visible = True
            return self.window_visible

    def handle_left_click(self) -> bool:
        return self.toggle_window()

    def handle_menu_command(self, cmd_id: int) -> str:
        if cmd_id == IDM_TRAY_TOGGLE:
            self.toggle_window()
            return "toggled"
        if cmd_id == IDM_TRAY_EXIT:
            self._exit_app_fn()
            return "exit_requested"
        return "ignored"

    def cleanup(self) -> None:
        with self._lock:
            self.disposed = True
            if self.icon_added:
                self.delete_calls += 1
                try:
                    self._delete_icon_fn()
                finally:
                    self.icon_added = False

    def snapshot(self, *, enabled: bool = True) -> Dict[str, Any]:
        with self._lock:
            return {
                "enabled": bool(enabled),
                "ready": bool(enabled and self.icon_added and not self.disposed),
                "icon_added": bool(self.icon_added),
                "visible": bool(self.icon_added),
                "window_visible": bool(self.window_visible),
                "menu_items": list(TRAY_MENU_LABELS),
                "error": self.error,
            }


def _create_parasite_icon(size: int = 32) -> Tuple[int, bool]:
    """Create a crisp 32x32 ARGB parasite orb HICON via GDI (returns (hicon, owned))."""
    try:
        bmi = BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = size
        bmi.bmiHeader.biHeight = -size  # top-down DIB
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = BI_RGB

        bits_ptr = ctypes.c_void_p()
        hbm_color = gdi32.CreateDIBSection(
            None, ctypes.byref(bmi), DIB_RGB_COLORS, ctypes.byref(bits_ptr), None, 0
        )
        if not hbm_color or not bits_ptr.value:
            return int(user32.LoadIconW(None, ctypes.c_void_p(IDI_APPLICATION)) or 0), False

        hbm_mask = gdi32.CreateBitmap(size, size, 1, 1, None)
        if not hbm_mask:
            gdi32.DeleteObject(hbm_color)
            return int(user32.LoadIconW(None, ctypes.c_void_p(IDI_APPLICATION)) or 0), False

        try:
            buf = bytearray(size * size * 4)
            cx = (size - 1) / 2.0
            cy = (size - 1) / 2.0
            outer_r = size * 0.46
            ring_in = size * 0.34
            core_r = size * 0.19
            idx = 0
            for y in range(size):
                dy = y - cy
                for x in range(size):
                    dx = x - cx
                    dist = math.hypot(dx, dy)
                    if dist > outer_r + 1.0:
                        b, g, r, a = 0, 0, 0, 0
                    else:
                        alpha = max(0.0, min(1.0, (outer_r + 0.6 - dist) / 1.2))
                        if dist <= core_r + 0.6:
                            t = max(0.0, min(1.0, (core_r + 0.6 - dist) / 1.2))
                            # Blend #07090D -> #A78BFA (R=167, G=139, B=250)
                            r = int(7 + (167 - 7) * t)
                            g = int(9 + (139 - 9) * t)
                            b = int(13 + (250 - 13) * t)
                        elif dist >= ring_in - 0.6:
                            t = max(0.0, min(1.0, (dist - (ring_in - 0.6)) / 1.2))
                            # Blend #07090D -> #38D9C0 (R=56, G=217, B=192)
                            r = int(7 + (56 - 7) * t)
                            g = int(9 + (217 - 9) * t)
                            b = int(13 + (192 - 13) * t)
                        else:
                            r, g, b = 7, 9, 13
                        a = int(round(alpha * 255))
                    # Premultiplied BGRA
                    buf[idx] = (b * a) // 255
                    buf[idx + 1] = (g * a) // 255
                    buf[idx + 2] = (r * a) // 255
                    buf[idx + 3] = a
                    idx += 4

            ctypes.memmove(bits_ptr.value, (ctypes.c_ubyte * len(buf)).from_buffer(buf), len(buf))
            ii = ICONINFO()
            ii.fIcon = 1
            ii.xHotspot = 0
            ii.yHotspot = 0
            ii.hbmMask = hbm_mask
            ii.hbmColor = hbm_color
            hicon = user32.CreateIconIndirect(ctypes.byref(ii))
            if hicon:
                return int(hicon), True
        finally:
            gdi32.DeleteObject(hbm_color)
            gdi32.DeleteObject(hbm_mask)
    except Exception:
        pass
    return int(user32.LoadIconW(None, ctypes.c_void_p(IDI_APPLICATION)) or 0), False


def load_parasite_icon(
    ico_path: Optional[Path] = None,
    *,
    width: int = 0,
    height: int = 0,
) -> Tuple[int, bool, str]:
    """Load the unified parasite.ico via Win32 LoadImageW (falls back to GDI orb if missing).

    Returns (hicon, owned, source) where source is 'ico', 'gdi_fallback', or 'system_default'.
    """
    path = Path(ico_path) if ico_path is not None else DEFAULT_ICON_PATH
    try:
        if path.is_file():
            w = max(0, int(width))
            h = max(0, int(height))
            flags = LR_LOADFROMFILE | (LR_DEFAULTSIZE if (w == 0 and h == 0) else 0)
            hicon = user32.LoadImageW(None, str(path), IMAGE_ICON, w, h, flags)
            if hicon:
                return int(hicon), True, "ico"
    except Exception:
        pass
    hicon, owned = _create_parasite_icon(max(16, int(width or height or 32)))
    return hicon, owned, ("gdi_fallback" if owned else "system_default")


def _query_process_exe_basename(pid: int) -> str:
    if not pid:
        return ""
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(len(buf))
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return os.path.basename(buf.value)
        return ""
    finally:
        kernel32.CloseHandle(handle)


def find_orca_main_window(
    exclude_hwnd: int = 0,
    *,
    preferred_title_hint: str = "",
) -> Optional[Dict[str, Any]]:
    """Locate the desktop Orca application window (Orca.exe) via Win32 EnumWindows."""
    candidates: list[Tuple[Tuple[int, int, int, int], Dict[str, Any]]] = []
    exclude = int(exclude_hwnd or 0)
    hint_low = (preferred_title_hint or "").strip().lower()

    def _cb(hwnd: int, _lparam: int) -> bool:
        try:
            h = int(hwnd)
            if not h or h == exclude:
                return True
            if user32.GetWindow(h, GW_OWNER):
                return True
            is_vis = bool(user32.IsWindowVisible(h))
            is_min = bool(user32.IsIconic(h))
            if not (is_vis or is_min):
                return True

            pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(h, ctypes.byref(pid))
            exe_name = _query_process_exe_basename(int(pid.value))
            if exe_name.lower() != "orca.exe":
                return True

            tlen = int(user32.GetWindowTextLengthW(h) or 0)
            title = ""
            if tlen > 0:
                tbuf = ctypes.create_unicode_buffer(tlen + 2)
                user32.GetWindowTextW(h, tbuf, tlen + 1)
                title = tbuf.value.strip()

            cbuf = ctypes.create_unicode_buffer(128)
            user32.GetClassNameW(h, cbuf, 128)
            cls_name = cbuf.value.strip()

            rc = RECT()
            area = 0
            if user32.GetWindowRect(h, ctypes.byref(rc)):
                area = max(0, (rc.right - rc.left) * (rc.bottom - rc.top))

            # Skip invisible tiny helper windows with no title
            if not title and area < 10000 and not is_min:
                return True

            title_low = title.lower()
            score = (
                1 if (hint_low and hint_low in title_low) else 0,
                1 if ("orca" in title_low) else 0,
                1 if title else 0,
                area,
            )
            candidates.append(
                (
                    score,
                    {
                        "hwnd": h,
                        "pid": int(pid.value),
                        "exe": exe_name,
                        "title": title,
                        "class_name": cls_name,
                        "minimized": is_min,
                    },
                )
            )
        except Exception:
            pass
        return True

    proc = ENUMWINDOWSPROC(_cb)
    user32.EnumWindows(proc, 0)
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def focus_orca_target(
    payload: Optional[Dict[str, Any]],
    *,
    cli_runner: Optional[Callable[[list[str], float], Dict[str, Any]]] = None,
    timeout: float = 4.0,
) -> Dict[str, Any]:
    """Switch Orca's active Bot/Chat or Worktree via official Orca CLI before foregrounding Orca.

    Uses empirically verified official Orca CLI commands:
      - Bot targets (`kind == "bot"`): `orca bot chats open <session_id> --bot <bot_name> --focus`
      - Git worktree sessions: `orca worktree activate --worktree <selector>`
      - Fallback (`folder:` non-bot workspace or missing selector): `orca window focus main`
    """
    from orca_targets import build_orca_focus_plan, default_orca_cli_runner

    data = dict(payload or {})
    plan = data.get("focus_plan")
    if not isinstance(plan, dict) or not plan.get("cli_args"):
        plan = build_orca_focus_plan(data.get("target") if isinstance(data.get("target"), dict) else None)
    cli_args = [str(a) for a in (plan.get("cli_args") or []) if str(a)]
    strategy = str(plan.get("strategy") or "window_focus_only")
    runner = cli_runner or default_orca_cli_runner

    if not cli_args:
        return {
            "focused": False,
            "strategy": strategy,
            "cli_args": [],
            "target_id": str(plan.get("target_id") or ""),
            "bot_name": str(plan.get("bot_name") or ""),
            "session_id": str(plan.get("session_id") or ""),
            "worktree_selector": str(plan.get("worktree_selector") or ""),
            "limitation": str(plan.get("limitation") or "no_cli_args"),
            "error": "",
        }

    try:
        res = runner(cli_args, float(timeout))
        return {
            "focused": True,
            "strategy": strategy,
            "cli_args": cli_args,
            "target_id": str(plan.get("target_id") or ""),
            "bot_name": str(plan.get("bot_name") or ""),
            "session_id": str(plan.get("session_id") or ""),
            "worktree_selector": str(plan.get("worktree_selector") or ""),
            "limitation": str(plan.get("limitation") or ""),
            "result": res if isinstance(res, dict) else {},
            "error": "",
        }
    except Exception as exc:
        return {
            "focused": False,
            "strategy": strategy,
            "cli_args": cli_args,
            "target_id": str(plan.get("target_id") or ""),
            "bot_name": str(plan.get("bot_name") or ""),
            "session_id": str(plan.get("session_id") or ""),
            "worktree_selector": str(plan.get("worktree_selector") or ""),
            "limitation": str(plan.get("limitation") or ""),
            "result": {},
            "error": str(exc),
        }


def activate_window_foreground(hwnd: int, *, pid: int = 0) -> bool:
    """Reliably restore and bring a desktop window to foreground on Windows."""
    h = int(hwnd or 0)
    if not h or not user32.IsWindow(h):
        return False
    try:
        if pid:
            user32.AllowSetForegroundWindow(int(pid))
        else:
            user32.AllowSetForegroundWindow(ASFW_ANY)
    except Exception:
        pass

    fg = user32.GetForegroundWindow()
    cur_tid = int(kernel32.GetCurrentThreadId())
    fg_tid = int(user32.GetWindowThreadProcessId(fg, None)) if fg else 0
    tgt_tid = int(user32.GetWindowThreadProcessId(h, None))

    attached_fg = False
    attached_tgt = False
    try:
        if fg_tid and fg_tid != cur_tid:
            attached_fg = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
        if tgt_tid and tgt_tid != cur_tid and tgt_tid != fg_tid:
            attached_tgt = bool(user32.AttachThreadInput(cur_tid, tgt_tid, True))

        if user32.IsIconic(h):
            user32.ShowWindow(h, SW_RESTORE)
        else:
            user32.ShowWindow(h, SW_SHOW)
        user32.BringWindowToTop(h)
        user32.SetForegroundWindow(h)
        # Brief topmost nudge if Windows withheld foreground activation
        if int(user32.GetForegroundWindow() or 0) != h:
            user32.SetWindowPos(
                h, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW
            )
            user32.SetWindowPos(
                h, HWND_NOTOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW
            )
            user32.SetForegroundWindow(h)
        return True
    except Exception:
        return False
    finally:
        if attached_tgt:
            try:
                user32.AttachThreadInput(cur_tid, tgt_tid, False)
            except Exception:
                pass
        if attached_fg:
            try:
                user32.AttachThreadInput(cur_tid, fg_tid, False)
            except Exception:
                pass


def local_orb_position_path() -> Optional[Path]:
    root = os.environ.get("LOCALAPPDATA")
    return Path(root) / "Orca Voice Companion" / "orb-position.json" if root else None


def load_orb_position(path: Optional[Path]) -> Optional[Tuple[int, int]]:
    if path is None:
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("x"), (int, float)) and isinstance(data.get("y"), (int, float)):
            return int(round(data["x"])), int(round(data["y"]))
    except (OSError, ValueError):
        pass
    return None


def save_orb_position(path: Optional[Path], x: int, y: int, *, coord_space: str = "orb_body") -> bool:
    if path is None:
        return False
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps({"x": int(x), "y": int(y), "coord_space": str(coord_space or "orb_body")}, indent=2) + "\n",
            encoding="utf-8",
        )
        tmp.replace(path)
        return True
    except OSError:
        return False


def get_orb_window_layout(
    expanded: bool,
    bubble_dir: str = "top",
    v_align: str = "center",
) -> Dict[str, int]:
    """Return exact DIP dimensions and orb-body offset inside the transparent Mini Orb window.

    When `expanded=False` (idle/drag/docked), the HWND shrinks to 104x104 DIP (only 21 DIP ring halo
    margin around the 62 DIP orb body), completely eliminating any invisible rectangular hit-box.
    When `expanded=True` (2-line bubble or right-click menu visible), the window expands ONLY on
    the screen-interior side (`bubble_dir`) while keeping the 62 DIP orb body pixel-locked.
    """
    pad = (MINI_ORB_CANVAS_DIP - MINI_ORB_DIAMETER_DIP) // 2  # 21 DIP
    if not expanded:
        return {
            "width_dip": MINI_ORB_CANVAS_DIP,
            "height_dip": MINI_ORB_CANVAS_DIP,
            "canvas_off_x_dip": 0,
            "canvas_off_y_dip": 0,
            "orb_off_x_dip": pad,
            "orb_off_y_dip": pad,
            "orb_diameter_dip": MINI_ORB_DIAMETER_DIP,
        }
    bdir = str(bubble_dir or "top").strip().lower()
    va = str(v_align or "center").strip().lower()
    if bdir == "bottom":
        w, h = MINI_ORB_EXPANDED_V_WIDTH_DIP, MINI_ORB_EXPANDED_V_HEIGHT_DIP
        cx = (w - MINI_ORB_CANVAS_DIP) // 2  # 82
        cy = 0
    elif bdir == "right":
        w, h = MINI_ORB_EXPANDED_H_WIDTH_DIP, MINI_ORB_EXPANDED_H_HEIGHT_DIP
        cx = 0
        cy = 0 if va == "start" else ((h - MINI_ORB_CANVAS_DIP) if va == "end" else (h - MINI_ORB_CANVAS_DIP) // 2)
    elif bdir == "left":
        w, h = MINI_ORB_EXPANDED_H_WIDTH_DIP, MINI_ORB_EXPANDED_H_HEIGHT_DIP
        cx = w - MINI_ORB_CANVAS_DIP  # 208
        cy = 0 if va == "start" else ((h - MINI_ORB_CANVAS_DIP) if va == "end" else (h - MINI_ORB_CANVAS_DIP) // 2)
    else:
        # default: "top"
        w, h = MINI_ORB_EXPANDED_V_WIDTH_DIP, MINI_ORB_EXPANDED_V_HEIGHT_DIP
        cx = (w - MINI_ORB_CANVAS_DIP) // 2  # 82
        cy = h - MINI_ORB_CANVAS_DIP  # 172
    return {
        "width_dip": w,
        "height_dip": h,
        "canvas_off_x_dip": cx,
        "canvas_off_y_dip": cy,
        "orb_off_x_dip": cx + pad,
        "orb_off_y_dip": cy + pad,
        "orb_diameter_dip": MINI_ORB_DIAMETER_DIP,
    }


def clamp_orb_body_to_bounds(
    orb_x: int,
    orb_y: int,
    orb_diameter: int,
    bounds_left: int,
    bounds_top: int,
    bounds_right: int,
    bounds_bottom: int,
    *,
    orb_off_x: int = 0,
    orb_off_y: int = 0,
) -> Dict[str, int]:
    """Clamp strictly by the visible orb body's own rect so transparent padding may legally exceed screen bounds.

    This breaks the 'invisible box' trap and lets the 62px orb body glide flush to all 4 screen edges
    and all 4 screen corners.
    """
    d = max(1, int(orb_diameter))
    bl, bt, br, bb = int(bounds_left), int(bounds_top), int(bounds_right), int(bounds_bottom)
    max_x = max(bl, br - d)
    max_y = max(bt, bb - d)
    cx = max(bl, min(int(orb_x), max_x))
    cy = max(bt, min(int(orb_y), max_y))
    return {
        "orb_x": cx,
        "orb_y": cy,
        "win_x": cx - int(orb_off_x),
        "win_y": cy - int(orb_off_y),
        "orb_diameter": d,
    }


def compute_orb_edge_dock(
    orb_x: int,
    orb_y: int,
    orb_diameter: int,
    bounds_left: int,
    bounds_top: int,
    bounds_right: int,
    bounds_bottom: int,
    *,
    snap_threshold: int = MINI_ORB_EDGE_SNAP_DIP,
    peek_visible_ratio: float = MINI_ORB_PEEK_VISIBLE_RATIO,
    inward_margin_x: int = 150,
    inward_margin_y: int = 150,
) -> Dict[str, Any]:
    """Compute edge-snap target, half-hide peek coordinates, and inward adaptive bubble direction."""
    clamped = clamp_orb_body_to_bounds(orb_x, orb_y, orb_diameter, bounds_left, bounds_top, bounds_right, bounds_bottom)
    d = clamped["orb_diameter"]
    bl, bt, br, bb = int(bounds_left), int(bounds_top), int(bounds_right), int(bounds_bottom)
    sx, sy = clamped["orb_x"], clamped["orb_y"]

    dist_left = sx - bl
    dist_right = (br - d) - sx
    dist_top = sy - bt
    dist_bottom = (bb - d) - sy

    thr = max(0, int(snap_threshold))
    snapped_candidates: list[Tuple[int, int, str]] = []
    if dist_left <= thr:
        sx = bl
        snapped_candidates.append((dist_left, 0, "left"))
    elif dist_right <= thr:
        sx = max(bl, br - d)
        snapped_candidates.append((dist_right, 0, "right"))

    if dist_top <= thr:
        sy = bt
        snapped_candidates.append((dist_top, 1, "top"))
    elif dist_bottom <= thr:
        sy = max(bt, bb - d)
        snapped_candidates.append((dist_bottom, 1, "bottom"))

    dock_edge = ""
    if snapped_candidates:
        # Prefer closest edge; on equal distance in a corner, prefer left/right for clean side-peek
        snapped_candidates.sort(key=lambda item: (item[0], item[1]))
        dock_edge = snapped_candidates[0][2]

    ratio = max(0.35, min(0.65, float(peek_visible_ratio)))
    hide_px = int(round(d * (1.0 - ratio)))
    peek_x, peek_y = sx, sy
    if dock_edge == "left":
        peek_x = bl - hide_px
    elif dock_edge == "right":
        peek_x = max(bl, br - d) + hide_px
    elif dock_edge == "top":
        peek_y = bt - hide_px
    elif dock_edge == "bottom":
        peek_y = max(bt, bb - d) + hide_px

    # Recompute distances from snapped coordinates to choose screen-interior bubble direction
    f_left = sx - bl
    f_right = (br - d) - sx
    f_top = sy - bt
    f_bottom = (bb - d) - sy

    if dock_edge == "left" or (f_left < inward_margin_x and f_left <= f_right):
        bubble_dir = "right"
    elif dock_edge == "right" or (f_right < inward_margin_x and f_right < f_left):
        bubble_dir = "left"
    elif dock_edge == "top" or f_top < inward_margin_y:
        bubble_dir = "bottom"
    else:
        bubble_dir = "top"

    if f_top < 90:
        v_align = "start"
    elif f_bottom < 90:
        v_align = "end"
    else:
        v_align = "center"

    visible_px = (d - hide_px) if dock_edge else d
    return {
        "orb_x": sx,
        "orb_y": sy,
        "peek_x": peek_x,
        "peek_y": peek_y,
        "dock_edge": dock_edge,
        "hide_px": hide_px if dock_edge else 0,
        "visible_px": visible_px,
        "visible_ratio": round(visible_px / float(max(1, d)), 4),
        "bubble_dir": bubble_dir,
        "v_align": v_align,
    }


class OrbEdgeDockStateMachine:
    """Deterministic state machine for Mini Orb edge-dock auto half-hide and instant wake/slide-out."""

    def __init__(self, idle_delay_s: float = MINI_ORB_PEEK_IDLE_DELAY_S) -> None:
        self.idle_delay_s = max(0.1, float(idle_delay_s))
        self.dock_edge: str = ""
        self.is_peeked: bool = False
        self.hovered: bool = False
        self.dragging: bool = False
        self.menu_open: bool = False
        self.bubble_visible: bool = False
        self.voice_active: bool = False
        self.idle_since: Optional[float] = None

    @property
    def is_busy(self) -> bool:
        return bool(self.hovered or self.dragging or self.menu_open or self.bubble_visible or self.voice_active)

    def _sync_idle_anchor(self, now: float) -> bool:
        prev = self.is_peeked
        if not self.dock_edge:
            self.is_peeked = False
            self.idle_since = None
        elif self.is_busy:
            self.is_peeked = False
            self.idle_since = None
        else:
            if self.idle_since is None:
                self.idle_since = float(now)
            if (float(now) - self.idle_since) >= self.idle_delay_s:
                self.is_peeked = True
        return self.is_peeked != prev

    def set_dock_edge(self, dock_edge: str, now: float) -> bool:
        edge = str(dock_edge or "").strip().lower()
        if edge not in ("left", "right", "top", "bottom"):
            edge = ""
        self.dock_edge = edge
        if not edge:
            self.is_peeked = False
            self.idle_since = None
            return True
        if not self.is_busy:
            self.is_peeked = False
            self.idle_since = float(now)
        return self._sync_idle_anchor(now)

    def set_hovered(self, hovered: bool, now: float) -> bool:
        self.hovered = bool(hovered)
        return self._sync_idle_anchor(now)

    def set_dragging(self, dragging: bool, now: float) -> bool:
        self.dragging = bool(dragging)
        return self._sync_idle_anchor(now)

    def set_overlay(self, *, bubble_visible: Optional[bool] = None, menu_open: Optional[bool] = None, now: float) -> bool:
        if bubble_visible is not None:
            self.bubble_visible = bool(bubble_visible)
        if menu_open is not None:
            self.menu_open = bool(menu_open)
        return self._sync_idle_anchor(now)

    def set_voice_active(self, active: bool, now: float) -> bool:
        self.voice_active = bool(active)
        return self._sync_idle_anchor(now)

    def wake(self, now: float) -> bool:
        """Immediately slide orb out to full visibility and restart idle timer."""
        prev = self.is_peeked
        self.is_peeked = False
        self.idle_since = None if (self.is_busy or not self.dock_edge) else float(now)
        return self.is_peeked != prev

    def tick(self, now: float) -> bool:
        return self._sync_idle_anchor(now)

    def snapshot(self) -> Dict[str, Any]:
        return {
            "dock_edge": self.dock_edge,
            "is_peeked": self.is_peeked,
            "hovered": self.hovered,
            "dragging": self.dragging,
            "menu_open": self.menu_open,
            "bubble_visible": self.bubble_visible,
            "voice_active": self.voice_active,
            "is_busy": self.is_busy,
        }


def clamp_orb_window_rect(
    x: int,
    y: int,
    w: int,
    h: int,
    bounds_left: int,
    bounds_top: int,
    bounds_right: int,
    bounds_bottom: int,
) -> Tuple[int, int, int, int]:
    """Clamp floating mini orb position so it stays completely reachable inside monitor/virtual screen bounds."""
    avail_w = max(1, int(bounds_right) - int(bounds_left))
    avail_h = max(1, int(bounds_bottom) - int(bounds_top))
    eff_w = min(max(1, int(w)), avail_w)
    eff_h = min(max(1, int(h)), avail_h)
    cx = max(int(bounds_left), min(int(x), int(bounds_right) - eff_w))
    cy = max(int(bounds_top), min(int(y), int(bounds_bottom) - eff_h))
    return cx, cy, eff_w, eff_h


def build_mini_orb_window_styles(
    cur_style: int,
    cur_ex: int,
    enable: bool,
    *,
    topmost: bool = False,
) -> Tuple[int, int]:
    """Compute exact Win32 GWL_STYLE & GWL_EXSTYLE for entering/leaving pure-circular Mini Orb mode.

    Entering Mini Orb strips WS_THICKFRAME, WS_BORDER, WS_DLGFRAME, WS_CAPTION, WS_MINIMIZEBOX,
    and WS_MAXIMIZEBOX so Windows 11 cannot paint any rectangular sizing border or shadow;
    leaving Mini Orb cleanly restores full 8-way resize frame and standard app-window chrome.
    """
    visible_bit = WS_VISIBLE if (int(cur_style) & WS_VISIBLE) else 0
    if enable:
        strip_mask = (
            WS_THICKFRAME
            | WS_BORDER
            | WS_DLGFRAME
            | WS_CAPTION
            | WS_MINIMIZEBOX
            | WS_MAXIMIZEBOX
            | WS_SYSMENU
        )
        new_style = (int(cur_style) & ~strip_mask) | WS_POPUP | WS_CLIPCHILDREN | WS_CLIPSIBLINGS | visible_bit
        new_ex = int(cur_ex) | WS_EX_TOPMOST | WS_EX_NOACTIVATE
        return new_style, new_ex
    new_style = (
        WS_POPUP
        | WS_THICKFRAME
        | WS_MINIMIZEBOX
        | WS_MAXIMIZEBOX
        | WS_SYSMENU
        | WS_CLIPCHILDREN
        | WS_CLIPSIBLINGS
        | visible_bit
    )
    new_ex = (int(cur_ex) & ~WS_EX_NOACTIVATE) | WS_EX_APPWINDOW
    if not topmost:
        new_ex &= ~WS_EX_TOPMOST
    return new_style, new_ex


def compute_orb_window_region_spec(
    orb_off_x_px: int,
    orb_off_y_px: int,
    orb_diameter_px: int,
    *,
    aa_pad_px: int = 1,
    overlay_rects_px: Optional[list[Tuple[int, int, int, int, int]]] = None,
    thinking_badge: bool = False,
) -> Dict[str, Any]:
    """Compute exact circular Win32 HRGN geometry (+ optional rounded-rect bubble/menu or '?' thinking badge union).

    The ellipse tightly hugs the 62px orb silhouette (+aa_pad_px anti-alias margin) so zero
    rectangular pixels or square DWM shadows can ever appear outside the circle.
    When `thinking_badge=True`, combines a compact top-right micro-bubble ellipse so the floating
    deep-thinking '?' mark is never clipped by Win32 SetWindowRgn.
    """
    pad = max(0, int(aa_pad_px))
    ox = int(orb_off_x_px)
    oy = int(orb_off_y_px)
    d = max(4, int(orb_diameter_px))
    ellipse = (ox - pad, oy - pad, ox + d + pad, oy + d + pad)
    extra_ellipses: list[Tuple[int, int, int, int]] = []
    if thinking_badge:
        r = d / 2.0
        cx = ox + r
        cy = oy + r
        bx = cx + r * 0.84
        by = cy - r * 0.84
        br = max(10.0, r * 0.44) + pad
        extra_ellipses.append(
            (
                max(0, int(math.floor(bx - br))),
                max(0, int(math.floor(by - br))),
                int(math.ceil(bx + br)),
                int(math.ceil(by + br)),
            )
        )
    round_rects: list[Tuple[int, int, int, int, int, int]] = []
    if overlay_rects_px:
        for rec in overlay_rects_px:
            if len(rec) < 4:
                continue
            l, t, r_x, b = int(rec[0]), int(rec[1]), int(rec[2]), int(rec[3])
            rad = max(2, int(rec[4])) if len(rec) >= 5 else 13
            if r_x > l + 2 and b > t + 2:
                round_rects.append((l, t, r_x, b, rad * 2, rad * 2))
    if round_rects:
        mode = "circle_union_overlay"
    elif extra_ellipses:
        mode = "circle_union_thinking"
    else:
        mode = "circle"
    return {
        "mode": mode,
        "ellipse": ellipse,
        "extra_ellipses": extra_ellipses,
        "thinking_badge": bool(extra_ellipses),
        "round_rects": round_rects,
        "overlay_count": len(round_rects),
    }


def apply_orb_window_region(
    hwnd: int,
    region_spec: Mapping[str, Any],
    *,
    gdi32_api: Any = None,
    user32_api: Any = None,
) -> Dict[str, Any]:
    """Apply circular (or circle OR thinking badge / rounded-rect overlay) Win32 SetWindowRgn."""
    g32 = gdi32 if gdi32_api is None else gdi32_api
    u32 = user32 if user32_api is None else user32_api
    h = int(hwnd or 0)
    if not h or not u32.IsWindow(h):
        return {"applied": False, "reason": "invalid_hwnd"}
    el = region_spec.get("ellipse")
    if not el or len(el) != 4:
        return {"applied": False, "reason": "invalid_ellipse"}
    hrgn = g32.CreateEllipticRgn(int(el[0]), int(el[1]), int(el[2]), int(el[3]))
    if not hrgn:
        return {"applied": False, "reason": "create_elliptic_rgn_failed"}
    extra_count = 0
    for eel in (region_spec.get("extra_ellipses") or ()):
        if len(eel) != 4:
            continue
        sub = g32.CreateEllipticRgn(int(eel[0]), int(eel[1]), int(eel[2]), int(eel[3]))
        if sub:
            g32.CombineRgn(hrgn, hrgn, sub, RGN_OR)
            g32.DeleteObject(sub)
            extra_count += 1
    combined_count = 0
    for rr in (region_spec.get("round_rects") or ()):
        if len(rr) != 6:
            continue
        sub = g32.CreateRoundRectRgn(int(rr[0]), int(rr[1]), int(rr[2]), int(rr[3]), int(rr[4]), int(rr[5]))
        if sub:
            g32.CombineRgn(hrgn, hrgn, sub, RGN_OR)
            g32.DeleteObject(sub)
            combined_count += 1
    res = int(u32.SetWindowRgn(h, hrgn, True) or 0)
    if res == 0:
        try:
            g32.DeleteObject(hrgn)
        except Exception:
            pass
        return {"applied": False, "reason": "set_window_rgn_failed"}
    # Ownership of hrgn transferred to Windows upon successful SetWindowRgn; MUST NOT DeleteObject(hrgn).
    if combined_count > 0:
        out_mode = "circle_union_overlay"
    elif extra_count > 0:
        out_mode = "circle_union_thinking"
    else:
        out_mode = "circle"
    return {
        "applied": True,
        "mode": out_mode,
        "ellipse": tuple(int(v) for v in el),
        "thinking_badge": extra_count > 0,
        "extra_ellipse_count": extra_count,
        "overlay_count": combined_count,
    }


def clear_window_region(
    hwnd: int,
    *,
    user32_api: Any = None,
) -> bool:
    """Clear any custom circular HRGN clip so full rectangular/DWM-rounded window chrome is restored."""
    u32 = user32 if user32_api is None else user32_api
    h = int(hwnd or 0)
    if not h or not u32.IsWindow(h):
        return False
    return bool(u32.SetWindowRgn(h, None, True))


def reveal_window_noactivate(
    hwnd: int,
    *,
    user32_api: Any = None,
    is_visible: Optional[bool] = None,
    is_iconic: Optional[bool] = None,
) -> Dict[str, Any]:
    """Show/raise parasite as a topmost overlay WITHOUT stealing keyboard focus from active games/browsers.

    Strictly uses `SW_SHOWNOACTIVATE` + `SetWindowPos(HWND_TOPMOST, ..., SWP_NOACTIVATE)` and
    NEVER calls `SetForegroundWindow`, `SW_RESTORE`, or `SW_SHOW`.
    """
    api = user32 if user32_api is None else user32_api
    h = int(hwnd or 0)
    if not h or not api.IsWindow(h):
        return {"revealed": False, "activated": False, "no_activate": True, "reason": "invalid_hwnd"}
    vis = bool(api.IsWindowVisible(h)) if is_visible is None else bool(is_visible)
    iconic = bool(api.IsIconic(h)) if is_iconic is None else bool(is_iconic)
    show_called = False
    if iconic or not vis:
        api.ShowWindow(h, SW_SHOWNOACTIVATE)
        show_called = True
    api.SetWindowPos(
        h,
        HWND_TOPMOST,
        0,
        0,
        0,
        0,
        SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW,
    )
    return {
        "revealed": True,
        "activated": False,
        "no_activate": True,
        "show_noactivate_called": show_called,
        "set_foreground_called": False,
        "hwnd": h,
    }


def compute_centered_window_rect(
    work_left: int,
    work_top: int,
    work_right: int,
    work_bottom: int,
    target_w: int,
    target_h: int,
    *,
    min_w: int = 320,
    min_h: int = 500,
) -> Tuple[int, int, int, int]:
    """Compute a centered (x, y, w, h) rectangle guaranteed to fit within the monitor work area."""
    avail_w = max(1, int(work_right) - int(work_left))
    avail_h = max(1, int(work_bottom) - int(work_top))
    eff_min_w = min(max(1, int(min_w)), avail_w)
    eff_min_h = min(max(1, int(min_h)), avail_h)
    w = max(eff_min_w, min(int(target_w), avail_w))
    h = max(eff_min_h, min(int(target_h), avail_h))
    x = int(work_left) + (avail_w - w) // 2
    y = int(work_top) + (avail_h - h) // 2
    x = max(int(work_left), min(x, int(work_right) - w))
    y = max(int(work_top), min(y, int(work_bottom) - h))
    return x, y, w, h


class FramelessWebViewWindow:
    """True frameless Win32 host window embedding Microsoft Edge WebView2."""

    def __init__(
        self,
        url: str,
        title: str = "parasite",
        width_dip: int = DEFAULT_STARTUP_WIDTH_DIP,
        height_dip: int = DEFAULT_STARTUP_HEIGHT_DIP,
        min_width_dip: int = 320,
        min_height_dip: int = 500,
        user_data_dir: Optional[Path] = None,
        zoom_factor: float = 1.0,
        topmost: bool = False,
        enable_global_hotkey: bool = True,
        enable_tray: bool = True,
        icon_path: Optional[Path] = None,
        orb_position_path: Optional[Path] = None,
        on_ready: Optional[Callable[[int], None]] = None,
    ):
        self.url = url
        self.title = title
        self.width_dip = max(min_width_dip, int(width_dip))
        self.height_dip = max(min_height_dip, int(height_dip))
        self.min_width_dip = int(min_width_dip)
        self.min_height_dip = int(min_height_dip)
        self.user_data_dir = Path(user_data_dir) if user_data_dir else Path(
            tempfile.mkdtemp(prefix="orca-voice-wv2-")
        )
        self.initial_zoom_factor = float(zoom_factor)
        self.topmost = bool(topmost)
        self.enable_global_hotkey = bool(enable_global_hotkey)
        self.enable_tray = bool(enable_tray)
        self.icon_path = Path(icon_path) if icon_path is not None else DEFAULT_ICON_PATH
        self._orb_position_path = (
            Path(orb_position_path)
            if orb_position_path is not None
            else (local_orb_position_path() if enable_tray else None)
        )
        self.on_ready = on_ready

        self.hwnd: int = 0
        self._class_name = f"OrcaVoiceFramelessHost_{os.getpid()}_{id(self)}"
        self._bg_brush: Optional[int] = None
        self._black_brush: Optional[int] = None
        self._layout_mode: str = "wide" if self.width_dip > WIDE_THRESHOLD_DIP else "compact"
        self._last_large_layout_mode: str = self._layout_mode
        self._saved_orb_pos: Optional[Tuple[int, int]] = load_orb_position(self._orb_position_path)
        self._orb_body_pos: Optional[Tuple[int, int]] = self._saved_orb_pos
        self._orb_dock_info: Dict[str, Any] = {
            "dock_edge": "",
            "bubble_dir": "top",
            "v_align": "center",
            "orb_x": 0,
            "orb_y": 0,
            "peek_x": 0,
            "peek_y": 0,
            "visible_ratio": 1.0,
        }
        self._orb_sm = OrbEdgeDockStateMachine(idle_delay_s=MINI_ORB_PEEK_IDLE_DELAY_S)
        self._orb_expanded: bool = False
        self._orb_thinking_badge: bool = False
        self._orb_overlay_rects_dip: list[Tuple[int, int, int, int, int]] = []
        self._orb_rgn_mode: str = "none"
        self._orb_dom_hovered: bool = False
        self._orb_drag_anchor: Optional[Tuple[int, int, int, int]] = None
        self._orb_anim: Optional[Dict[str, Any]] = None
        self._orb_poll_timer_active: bool = False
        self._orb_anim_timer_active: bool = False
        self._hicon: int = 0
        self._owns_hicon: bool = False
        self._hicon_small: int = 0
        self._owns_hicon_small: bool = False
        self._hicon_big: int = 0
        self._owns_hicon_big: bool = False
        self._icon_source: str = "uninitialized"
        self._icon_loaded: bool = False
        self._wndproc_ref: Optional[WNDPROC] = None

        self._dll: Any = None
        self._env_ptr: Optional[ctypes.c_void_p] = None
        self._ctrl_ptr: Optional[ctypes.c_void_p] = None
        self._ctrl2_ptr: Optional[ctypes.c_void_p] = None
        self._wv_ptr: Optional[ctypes.c_void_p] = None
        self._com_refs: list[Any] = []
        self._init_error: Optional[str] = None
        self._closing = False
        self._webview_ready = False
        self._pending_tasks: list[Callable[[], None]] = []
        self._pending_lock = threading.Lock()
        self._focused = True
        self._window_visible = True
        self._temp_topmost = False
        self._yielded_to_orca = False

        # Global hotkey & system tray state
        self._ptt_spec, self._toggle_spec = resolve_hotkey_config()
        self._hotkey_coord = GlobalHotkeyCoordinator()
        self._kbd_hook: Optional[int] = None
        self._kbd_hook_proc: Optional[HOOKPROC] = None
        self._hotkey_error: Optional[str] = None
        self._toggle_registered_api: bool = False
        self._toggle_backend: str = "disabled"
        self._wm_taskbar_created: int = int(user32.RegisterWindowMessageW("TaskbarCreated") or 0)
        self._tray = TrayLifecycleController(
            add_icon_fn=self._win32_tray_add,
            delete_icon_fn=self._win32_tray_delete,
            show_window_fn=self._show_window_from_tray,
            hide_window_fn=self._hide_window_to_tray,
            exit_app_fn=self.close_async,
            initially_visible=True,
        )

    def _enable_dpi_awareness(self) -> None:
        try:
            user32.SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2)
        except Exception:
            try:
                ctypes.windll.shcore.SetProcessDpiAwareness(2)
            except Exception:
                pass

    def _window_dpi(self, hwnd: Optional[int] = None) -> int:
        h = hwnd or self.hwnd
        if h and hasattr(user32, "GetDpiForWindow"):
            try:
                dpi = int(user32.GetDpiForWindow(h))
                if dpi > 0:
                    return dpi
            except Exception:
                pass
        return 96

    def _dip(self, px_dip: int, hwnd: Optional[int] = None) -> int:
        return max(1, round(px_dip * self._window_dpi(hwnd) / 96.0))

    def _resize_border_px(self, hwnd: Optional[int] = None) -> int:
        if self._layout_mode == "mini_orb":
            return 0
        h = hwnd or self.hwnd
        if h and user32.IsZoomed(h):
            return 0
        # 5 DIP seamless #07090d resize rim around WebView2 for native OS edge/corner resizing
        return max(5, self._dip(5, h))

    def _set_webview_background_transparent(self, transparent: bool) -> None:
        if not self._ctrl2_ptr:
            return
        try:
            bg = COREWEBVIEW2_COLOR(0, 0, 0, 0) if transparent else COREWEBVIEW2_COLOR(255, 7, 9, 13)
            _vcall(self._ctrl2_ptr, 27, HRESULT, [COREWEBVIEW2_COLOR], bg)
        except Exception:
            pass

    def _apply_mini_orb_chrome(self, hwnd: int, enable: bool) -> None:
        """Toggle pure-circular borderless/shadowless Mini Orb chrome vs standard Windows 11 frameless chrome."""
        if not hwnd or not user32.IsWindow(hwnd):
            return
        cur_style = int(_get_window_long_ptr(hwnd, GWL_STYLE))
        cur_ex = int(_get_window_long_ptr(hwnd, GWL_EXSTYLE))
        new_style, new_ex = build_mini_orb_window_styles(cur_style, cur_ex, enable, topmost=self.topmost)
        if enable:
            _set_window_long_ptr(hwnd, GWL_STYLE, new_style)
            _set_window_long_ptr(hwnd, GWL_EXSTYLE, new_ex)
            try:
                # Disable DWM non-client rendering completely so Windows 11 draws ZERO square border or drop shadow
                nc_disabled = ctypes.c_int(DWMNCRP_DISABLED)
                dwmapi.DwmSetWindowAttribute(
                    hwnd, DWMWA_NCRENDERING_POLICY, ctypes.byref(nc_disabled), ctypes.sizeof(nc_disabled)
                )
            except Exception:
                pass
            try:
                pref = ctypes.c_int(DWMWCP_DONOTROUND)
                dwmapi.DwmSetWindowAttribute(hwnd, DWMWA_WINDOW_CORNER_PREFERENCE, ctypes.byref(pref), ctypes.sizeof(pref))
            except Exception:
                pass
            try:
                no_border = ctypes.c_uint32(DWMWA_COLOR_NONE)
                dwmapi.DwmSetWindowAttribute(hwnd, DWMWA_BORDER_COLOR, ctypes.byref(no_border), ctypes.sizeof(no_border))
            except Exception:
                pass
            try:
                margins = MARGINS(-1, -1, -1, -1)
                dwmapi.DwmExtendFrameIntoClientArea(hwnd, ctypes.byref(margins))
            except Exception:
                pass
            self._set_webview_background_transparent(True)
        else:
            clear_window_region(hwnd)
            self._orb_rgn_mode = "none"
            _set_window_long_ptr(hwnd, GWL_STYLE, new_style)
            _set_window_long_ptr(hwnd, GWL_EXSTYLE, new_ex)
            try:
                # Re-enable DWM non-client rendering so rounded corners & drop shadow return cleanly
                nc_default = ctypes.c_int(DWMNCRP_USEWINDOWSTYLE)
                dwmapi.DwmSetWindowAttribute(
                    hwnd, DWMWA_NCRENDERING_POLICY, ctypes.byref(nc_default), ctypes.sizeof(nc_default)
                )
            except Exception:
                pass
            self._apply_dwm_style(hwnd)
            self._set_webview_background_transparent(False)

    def _compute_fallback_overlay_rects_dip(self, bubble_visible: bool, menu_open: bool) -> list[Tuple[int, int, int, int, int]]:
        rects: list[Tuple[int, int, int, int, int]] = []
        bdir = str(self._orb_dock_info.get("bubble_dir") or "top")
        va = str(self._orb_dock_info.get("v_align") or "center")
        if bubble_visible:
            if bdir == "bottom":
                rects.append((12, 92, 256, 166, 13))
            elif bdir == "right":
                y0 = 24 if va == "start" else (110 if va == "end" else 60)
                rects.append((94, y0, 304, y0 + 64, 13))
            elif bdir == "left":
                y0 = 24 if va == "start" else (110 if va == "end" else 60)
                rects.append((8, y0, 218, y0 + 64, 13))
            else:
                rects.append((12, 118, 256, 186, 13))
        if menu_open:
            if bdir == "bottom":
                rects.append((52, 102, 216, 270, 12))
            elif bdir == "right":
                rects.append((102, 8, 268, 176, 12))
            elif bdir == "left":
                rects.append((44, 8, 210, 176, 12))
            else:
                rects.append((52, 6, 216, 174, 12))
        return rects

    def _apply_orb_window_region_ui(self) -> None:
        """Apply pure circular (or circle OR bubble/menu round-rect) Win32 SetWindowRgn for Mini Orb."""
        if not self.hwnd or not user32.IsWindow(self.hwnd) or self._layout_mode != "mini_orb":
            return
        lay = self._get_orb_layout_phys()
        aa_pad = max(1, self._dip(1, self.hwnd))
        overlay_px: list[Tuple[int, int, int, int, int]] = []
        if self._orb_expanded:
            src_dip = (
                self._orb_overlay_rects_dip
                if self._orb_overlay_rects_dip
                else self._compute_fallback_overlay_rects_dip(
                    self._orb_sm.bubble_visible, self._orb_sm.menu_open
                )
            )
            dpi = self._window_dpi(self.hwnd)
            scale = dpi / 96.0
            for l, t, r, b, rad in src_dip:
                overlay_px.append(
                    (
                        max(0, int(math.floor(l * scale)) - 1),
                        max(0, int(math.floor(t * scale)) - 1),
                        int(math.ceil(r * scale)) + 1,
                        int(math.ceil(b * scale)) + 1,
                        max(4, int(round(rad * scale))),
                    )
                )
        spec = compute_orb_window_region_spec(
            lay["orb_off_x_px"],
            lay["orb_off_y_px"],
            lay["orb_diameter_px"],
            aa_pad_px=aa_pad,
            overlay_rects_px=overlay_px,
            thinking_badge=bool(self._orb_thinking_badge),
        )
        res = apply_orb_window_region(self.hwnd, spec)
        if res.get("applied"):
            self._orb_rgn_mode = str(res.get("mode") or "circle")

    def _apply_dwm_style(self, hwnd: int) -> None:
        try:
            dark = ctypes.c_int(1)
            dwmapi.DwmSetWindowAttribute(hwnd, DWMWA_USE_IMMERSIVE_DARK_MODE, ctypes.byref(dark), ctypes.sizeof(dark))
        except Exception:
            pass
        self._update_dwm_corners(hwnd)
        try:
            # Subtle obsidian hairline border (#262E3B -> COLORREF 0x003B2E26)
            border_color = ctypes.c_uint32(0x003B2E26)
            dwmapi.DwmSetWindowAttribute(hwnd, DWMWA_BORDER_COLOR, ctypes.byref(border_color), ctypes.sizeof(border_color))
        except Exception:
            pass
        try:
            # 1px top/bottom margin engages crisp Windows 11 DWM drop shadow
            margins = MARGINS(0, 0, 0, 1)
            dwmapi.DwmExtendFrameIntoClientArea(hwnd, ctypes.byref(margins))
        except Exception:
            pass

    def _update_dwm_corners(self, hwnd: int) -> None:
        try:
            pref = ctypes.c_int(
                DWMWCP_DONOTROUND
                if (self._layout_mode == "mini_orb" or user32.IsZoomed(hwnd))
                else DWMWCP_ROUND
            )
            dwmapi.DwmSetWindowAttribute(hwnd, DWMWA_WINDOW_CORNER_PREFERENCE, ctypes.byref(pref), ctypes.sizeof(pref))
        except Exception:
            pass

    def _update_webview_bounds(self) -> None:
        if not self._ctrl_ptr or not self.hwnd or not user32.IsWindow(self.hwnd):
            return
        if user32.IsIconic(self.hwnd):
            return
        rc = RECT()
        user32.GetClientRect(self.hwnd, ctypes.byref(rc))
        rim = self._resize_border_px(self.hwnd)
        bounds = RECT(
            rim,
            rim,
            max(rim + 1, rc.right - rim),
            max(rim + 1, rc.bottom - rim),
        )
        # x64 Windows ABI passes 16-byte RECT struct by pointer
        _vcall(self._ctrl_ptr, 6, HRESULT, [ctypes.POINTER(RECT)], ctypes.byref(bounds))

    def get_runtime_status(self) -> Dict[str, Any]:
        """Thread-safe snapshot of global hotkey, window icon, and system tray status for /api/status."""
        hstats = self._hotkey_coord.stats()
        hook_ok = bool(self._kbd_hook)
        tray_snap = self._tray.snapshot(enabled=self.enable_tray)
        tray_snap["icon_loaded"] = bool(self._icon_loaded)
        tray_snap["icon_source"] = self._icon_source
        tray_snap["icon_path"] = str(self.icon_path)
        return {
            "layout_mode": self._layout_mode,
            "last_large_layout_mode": self._last_large_layout_mode,
            "default_startup_width_dip": DEFAULT_STARTUP_WIDTH_DIP,
            "default_startup_height_dip": DEFAULT_STARTUP_HEIGHT_DIP,
            "mini_orb_supported": True,
            "noactivate_reveal": True,
            "global_hotkey": {
                "enabled": self.enable_global_hotkey,
                "ready": bool(self.enable_global_hotkey and hook_ok),
                "hook_installed": hook_ok,
                "ptt_key": self._ptt_spec.label,
                "toggle_hotkey": self._toggle_spec.label,
                "toggle_registered": bool(self._toggle_registered_api or hook_ok),
                "toggle_backend": self._toggle_backend,
                "single_source_dedupe": True,
                "ptt_held": hstats["ptt_held"],
                "deduped_events": hstats["deduped_events"],
                "error": self._hotkey_error,
            },
            "tray": tray_snap,
            "window_icon": {
                "loaded": bool(self._icon_loaded),
                "source": self._icon_source,
                "path": str(self.icon_path),
                "small_handle": bool(self._hicon_small),
                "big_handle": bool(self._hicon_big),
            },
        }

    def _post_web_json(self, obj: Dict[str, Any]) -> bool:
        if not self._wv_ptr or not self.hwnd or not user32.IsWindow(self.hwnd):
            return False
        payload = json.dumps(obj, ensure_ascii=False)
        try:
            hr = _vcall(self._wv_ptr, 32, HRESULT, [wintypes.LPCWSTR], payload)
            return hr == S_OK
        except Exception:
            return False

    def _push_window_state(self) -> None:
        if not self._wv_ptr or not self.hwnd or not user32.IsWindow(self.hwnd):
            return
        dpi = self._window_dpi(self.hwnd)
        rc = RECT()
        width_dip = self.width_dip
        height_dip = self.height_dip
        if user32.GetWindowRect(self.hwnd, ctypes.byref(rc)):
            width_dip = max(1, round((rc.right - rc.left) * 96.0 / max(1, dpi)))
            height_dip = max(1, round((rc.bottom - rc.top) * 96.0 / max(1, dpi)))
        layout_mode = (
            "mini_orb"
            if self._layout_mode == "mini_orb"
            else ("wide" if width_dip > WIDE_THRESHOLD_DIP else "compact")
        )
        self._post_web_json(
            {
                "type": "window_state",
                "frameless": True,
                "maximized": bool(user32.IsZoomed(self.hwnd)),
                "minimized": bool(user32.IsIconic(self.hwnd)),
                "focused": bool(self._focused),
                "visible": bool(self._window_visible),
                "global_hotkey_active": bool(self.enable_global_hotkey and self._kbd_hook),
                "tray_active": bool(self.enable_tray and self._tray.icon_added),
                "ptt_key": self._ptt_spec.label,
                "toggle_hotkey": self._toggle_spec.label,
                "dpi": dpi,
                "width_dip": width_dip,
                "height_dip": height_dip,
                "layout_mode": layout_mode,
                "last_large_layout_mode": self._last_large_layout_mode,
                "orb_diameter_dip": MINI_ORB_DIAMETER_DIP,
                "dock_edge": self._orb_sm.dock_edge if layout_mode == "mini_orb" else "",
                "orb_peeked": bool(self._orb_sm.is_peeked) if layout_mode == "mini_orb" else False,
                "bubble_dir": str(self._orb_dock_info.get("bubble_dir") or "top"),
                "orb_v_align": str(self._orb_dock_info.get("v_align") or "center"),
                "orb_expanded": bool(self._orb_expanded) if layout_mode == "mini_orb" else False,
            }
        )

    def _get_orb_layout_phys(self, expanded: Optional[bool] = None) -> Dict[str, int]:
        exp = self._orb_expanded if expanded is None else bool(expanded)
        bdir = str(self._orb_dock_info.get("bubble_dir") or "top")
        va = str(self._orb_dock_info.get("v_align") or "center")
        lay = get_orb_window_layout(exp, bdir, va)
        return {
            "width_dip": lay["width_dip"],
            "height_dip": lay["height_dip"],
            "width_px": self._dip(lay["width_dip"], self.hwnd),
            "height_px": self._dip(lay["height_dip"], self.hwnd),
            "orb_off_x_px": self._dip(lay["orb_off_x_dip"], self.hwnd),
            "orb_off_y_px": self._dip(lay["orb_off_y_dip"], self.hwnd),
            "orb_diameter_px": self._dip(MINI_ORB_DIAMETER_DIP, self.hwnd),
        }

    def _get_monitor_full_bounds(self, hwnd: Optional[int] = None) -> Tuple[int, int, int, int]:
        h = hwnd or self.hwnd
        hmon = user32.MonitorFromWindow(h, MONITOR_DEFAULTTONEAREST) if h else None
        mi = MONITORINFO()
        mi.cbSize = ctypes.sizeof(MONITORINFO)
        if hmon and user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
            return mi.rcMonitor.left, mi.rcMonitor.top, mi.rcMonitor.right, mi.rcMonitor.bottom
        return 0, 0, user32.GetSystemMetrics(0) or 1920, user32.GetSystemMetrics(1) or 1080

    def _get_virtual_screen_bounds(self) -> Tuple[int, int, int, int]:
        vx = user32.GetSystemMetrics(SM_XVIRTUALSCREEN)
        vy = user32.GetSystemMetrics(SM_YVIRTUALSCREEN)
        vw = user32.GetSystemMetrics(SM_CXVIRTUALSCREEN) or user32.GetSystemMetrics(0) or 1920
        vh = user32.GetSystemMetrics(SM_CYVIRTUALSCREEN) or user32.GetSystemMetrics(1) or 1080
        return vx, vy, vx + vw, vy + vh

    def _stop_orb_timers(self) -> None:
        if self.hwnd and user32.IsWindow(self.hwnd):
            if self._orb_poll_timer_active:
                try:
                    user32.KillTimer(self.hwnd, ORB_POLL_TIMER_ID)
                except Exception:
                    pass
            if self._orb_anim_timer_active:
                try:
                    user32.KillTimer(self.hwnd, ORB_ANIM_TIMER_ID)
                except Exception:
                    pass
        self._orb_poll_timer_active = False
        self._orb_anim_timer_active = False
        self._orb_anim = None

    def _start_orb_poll_timer(self) -> None:
        if not self.hwnd or not user32.IsWindow(self.hwnd) or self._orb_poll_timer_active:
            return
        if user32.SetTimer(self.hwnd, ORB_POLL_TIMER_ID, 100, None):
            self._orb_poll_timer_active = True

    def _start_orb_slide_anim(self, target_orb_x: int, target_orb_y: int, *, duration_s: float = 0.21) -> None:
        if not self.hwnd or not user32.IsWindow(self.hwnd) or self._layout_mode != "mini_orb":
            return
        lay = self._get_orb_layout_phys()
        rc = RECT()
        if user32.GetWindowRect(self.hwnd, ctypes.byref(rc)):
            cur_orb_x = int(rc.left) + lay["orb_off_x_px"]
            cur_orb_y = int(rc.top) + lay["orb_off_y_px"]
        elif self._orb_body_pos is not None:
            cur_orb_x, cur_orb_y = self._orb_body_pos
        else:
            cur_orb_x, cur_orb_y = int(target_orb_x), int(target_orb_y)
        if abs(cur_orb_x - int(target_orb_x)) <= 1 and abs(cur_orb_y - int(target_orb_y)) <= 1:
            self._orb_anim = None
            if self._orb_anim_timer_active:
                user32.KillTimer(self.hwnd, ORB_ANIM_TIMER_ID)
                self._orb_anim_timer_active = False
            self._apply_orb_window_pos_ui(int(target_orb_x), int(target_orb_y), resize=False)
            return
        self._orb_anim = {
            "start_x": cur_orb_x,
            "start_y": cur_orb_y,
            "target_x": int(target_orb_x),
            "target_y": int(target_orb_y),
            "start_t": time.monotonic(),
            "duration_s": max(0.06, float(duration_s)),
        }
        if not self._orb_anim_timer_active:
            if user32.SetTimer(self.hwnd, ORB_ANIM_TIMER_ID, 16, None):
                self._orb_anim_timer_active = True

    def _apply_orb_window_pos_ui(
        self,
        orb_x: int,
        orb_y: int,
        *,
        resize: bool = False,
        frame_changed: bool = False,
    ) -> Tuple[int, int, int, int]:
        lay = self._get_orb_layout_phys()
        win_x = int(orb_x) - lay["orb_off_x_px"]
        win_y = int(orb_y) - lay["orb_off_y_px"]
        win_w = lay["width_px"]
        win_h = lay["height_px"]
        flags = SWP_NOACTIVATE | SWP_SHOWWINDOW
        if not resize:
            flags |= SWP_NOSIZE
        if frame_changed:
            flags |= SWP_FRAMECHANGED
        user32.SetWindowPos(
            self.hwnd,
            HWND_TOPMOST,
            win_x,
            win_y,
            win_w if resize else 0,
            win_h if resize else 0,
            flags,
        )
        self.width_dip = lay["width_dip"]
        self.height_dip = lay["height_dip"]
        if resize:
            self._update_webview_bounds()
            self._apply_orb_window_region_ui()
        return win_x, win_y, win_w, win_h

    def _recompute_orb_dock_info(self, orb_x: int, orb_y: int, *, update_sm: bool = True) -> Dict[str, Any]:
        ml, mt, mr, mb = self._get_monitor_full_bounds(self.hwnd)
        orb_d = self._dip(MINI_ORB_DIAMETER_DIP, self.hwnd)
        snap_px = self._dip(MINI_ORB_EDGE_SNAP_DIP, self.hwnd)
        inward_x = self._dip(150, self.hwnd)
        inward_y = self._dip(150, self.hwnd)
        info = compute_orb_edge_dock(
            orb_x,
            orb_y,
            orb_d,
            ml,
            mt,
            mr,
            mb,
            snap_threshold=snap_px,
            peek_visible_ratio=MINI_ORB_PEEK_VISIBLE_RATIO,
            inward_margin_x=inward_x,
            inward_margin_y=inward_y,
        )
        self._orb_dock_info = info
        if update_sm:
            self._orb_sm.set_dock_edge(info["dock_edge"], time.monotonic())
        return info

    def _wake_orb_if_needed_ui(self, *, immediate: bool = False) -> None:
        if self._layout_mode != "mini_orb" or not self.hwnd or not user32.IsWindow(self.hwnd):
            return
        was_peeked = self._orb_sm.is_peeked
        self._orb_sm.wake(time.monotonic())
        if was_peeked and self._orb_dock_info:
            tx = int(self._orb_dock_info.get("orb_x", 0))
            ty = int(self._orb_dock_info.get("orb_y", 0))
            if immediate:
                self._orb_anim = None
                self._apply_orb_window_pos_ui(tx, ty, resize=False)
            else:
                self._start_orb_slide_anim(tx, ty, duration_s=0.19)
            self._push_window_state()

    def _on_orb_poll_timer(self) -> None:
        if self._layout_mode != "mini_orb" or not self.hwnd or not user32.IsWindow(self.hwnd) or not self._window_visible:
            return
        now = time.monotonic()
        cursor_hovered = False
        if not self._orb_sm.dragging:
            pt = POINT()
            rc = RECT()
            if user32.GetCursorPos(ctypes.byref(pt)) and user32.GetWindowRect(self.hwnd, ctypes.byref(rc)):
                lay = self._get_orb_layout_phys()
                pad_hit = self._dip(10, self.hwnd)
                ol = int(rc.left) + lay["orb_off_x_px"] - pad_hit
                ot = int(rc.top) + lay["orb_off_y_px"] - pad_hit
                or_ = ol + lay["orb_diameter_px"] + pad_hit * 2
                ob = ot + lay["orb_diameter_px"] + pad_hit * 2
                if ol <= pt.x <= or_ and ot <= pt.y <= ob:
                    cursor_hovered = True
                elif self._orb_expanded and rc.left <= pt.x <= rc.right and rc.top <= pt.y <= rc.bottom:
                    cursor_hovered = True
        changed = self._orb_sm.set_hovered(cursor_hovered or self._orb_dom_hovered, now)
        if not changed:
            changed = self._orb_sm.tick(now)
        if changed and self._orb_dock_info.get("dock_edge"):
            if self._orb_sm.is_peeked:
                tx = int(self._orb_dock_info["peek_x"])
                ty = int(self._orb_dock_info["peek_y"])
                self._start_orb_slide_anim(tx, ty, duration_s=0.23)
            else:
                tx = int(self._orb_dock_info["orb_x"])
                ty = int(self._orb_dock_info["orb_y"])
                self._start_orb_slide_anim(tx, ty, duration_s=0.19)
            self._push_window_state()

    def _on_orb_anim_timer(self) -> None:
        if not self._orb_anim or self._layout_mode != "mini_orb" or not self.hwnd or not user32.IsWindow(self.hwnd):
            if self._orb_anim_timer_active and self.hwnd:
                try:
                    user32.KillTimer(self.hwnd, ORB_ANIM_TIMER_ID)
                except Exception:
                    pass
                self._orb_anim_timer_active = False
            self._orb_anim = None
            return
        a = self._orb_anim
        u = min(1.0, max(0.0, (time.monotonic() - a["start_t"]) / a["duration_s"]))
        # Ease-out cubic for silky glide
        e = 1.0 - (1.0 - u) ** 3
        nx = int(round(a["start_x"] + (a["target_x"] - a["start_x"]) * e))
        ny = int(round(a["start_y"] + (a["target_y"] - a["start_y"]) * e))
        self._apply_orb_window_pos_ui(nx, ny, resize=False)
        if u >= 1.0:
            self._orb_anim = None
            if self._orb_anim_timer_active:
                try:
                    user32.KillTimer(self.hwnd, ORB_ANIM_TIMER_ID)
                except Exception:
                    pass
                self._orb_anim_timer_active = False

    def _enter_mini_orb_ui(
        self,
        target_w_dip: int = MINI_ORB_WIDTH_DIP,
        target_h_dip: int = MINI_ORB_HEIGHT_DIP,
    ) -> Dict[str, Any]:
        if not self.hwnd or not user32.IsWindow(self.hwnd):
            return {"ok": False, "reason": "no_window"}
        if user32.IsZoomed(self.hwnd):
            user32.ShowWindow(self.hwnd, SW_SHOWNOACTIVATE)
        self._stop_orb_timers()
        self._orb_expanded = False
        self._orb_overlay_rects_dip = []
        self._orb_dom_hovered = False
        self._orb_drag_anchor = None
        self._orb_sm.set_dragging(False, time.monotonic())
        self._orb_sm.set_overlay(bubble_visible=False, menu_open=False, now=time.monotonic())

        ml, mt, mr, mb = self._get_monitor_full_bounds(self.hwnd)
        vl, vt, vr, vb = self._get_virtual_screen_bounds()
        orb_d = self._dip(MINI_ORB_DIAMETER_DIP, self.hwnd)
        if self._orb_body_pos is not None:
            raw_x, raw_y = self._orb_body_pos
            clamped = clamp_orb_body_to_bounds(raw_x, raw_y, orb_d, vl, vt, vr, vb)
            orb_x, orb_y = clamped["orb_x"], clamped["orb_y"]
        else:
            margin = self._dip(20, self.hwnd)
            orb_x = mr - orb_d - margin
            orb_y = mb - orb_d - self._dip(68, self.hwnd)

        dock = self._recompute_orb_dock_info(orb_x, orb_y, update_sm=True)
        orb_x, orb_y = int(dock["orb_x"]), int(dock["orb_y"])
        self._orb_body_pos = (orb_x, orb_y)
        self._saved_orb_pos = (orb_x, orb_y)

        self._layout_mode = "mini_orb"
        self._apply_mini_orb_chrome(self.hwnd, True)
        wx, wy, ww, wh = self._apply_orb_window_pos_ui(orb_x, orb_y, resize=True, frame_changed=True)
        user32.InvalidateRect(self.hwnd, None, True)
        self._start_orb_poll_timer()
        self._push_window_state()
        return {
            "ok": True,
            "x": wx,
            "y": wy,
            "orb_x": orb_x,
            "orb_y": orb_y,
            "width": ww,
            "height": wh,
            "width_dip": self.width_dip,
            "height_dip": self.height_dip,
            "orb_diameter_dip": MINI_ORB_DIAMETER_DIP,
            "dock_edge": dock["dock_edge"],
            "bubble_dir": dock["bubble_dir"],
            "layout_mode": "mini_orb",
        }

    def _orb_drag_start_ui(self) -> None:
        if not self.hwnd or not user32.IsWindow(self.hwnd) or self._layout_mode != "mini_orb":
            return
        self._orb_anim = None
        if self._orb_anim_timer_active:
            try:
                user32.KillTimer(self.hwnd, ORB_ANIM_TIMER_ID)
            except Exception:
                pass
            self._orb_anim_timer_active = False
        self._orb_sm.set_dragging(True, time.monotonic())
        lay = self._get_orb_layout_phys()
        rc = RECT()
        pt = POINT()
        if user32.GetWindowRect(self.hwnd, ctypes.byref(rc)) and user32.GetCursorPos(ctypes.byref(pt)):
            cur_orb_x = int(rc.left) + lay["orb_off_x_px"]
            cur_orb_y = int(rc.top) + lay["orb_off_y_px"]
            self._orb_body_pos = (cur_orb_x, cur_orb_y)
            self._orb_drag_anchor = (int(pt.x), int(pt.y), cur_orb_x, cur_orb_y)

    def _orb_drag_move_ui(self, dx_dip: int = 0, dy_dip: int = 0) -> None:
        if not self.hwnd or not user32.IsWindow(self.hwnd) or self._layout_mode != "mini_orb":
            return
        lay = self._get_orb_layout_phys()
        vl, vt, vr, vb = self._get_virtual_screen_bounds()
        if self._orb_drag_anchor is not None:
            pt = POINT()
            if user32.GetCursorPos(ctypes.byref(pt)):
                ax, ay, ox, oy = self._orb_drag_anchor
                raw_orb_x = ox + (int(pt.x) - ax)
                raw_orb_y = oy + (int(pt.y) - ay)
            else:
                raw_orb_x = (self._orb_body_pos[0] if self._orb_body_pos else 0) + self._dip(dx_dip, self.hwnd)
                raw_orb_y = (self._orb_body_pos[1] if self._orb_body_pos else 0) + self._dip(dy_dip, self.hwnd)
        else:
            rc = RECT()
            if not user32.GetWindowRect(self.hwnd, ctypes.byref(rc)):
                return
            dpi = self._window_dpi(self.hwnd)
            raw_orb_x = int(rc.left) + lay["orb_off_x_px"] + round(dx_dip * dpi / 96.0)
            raw_orb_y = int(rc.top) + lay["orb_off_y_px"] + round(dy_dip * dpi / 96.0)

        clamped = clamp_orb_body_to_bounds(
            raw_orb_x,
            raw_orb_y,
            lay["orb_diameter_px"],
            vl,
            vt,
            vr,
            vb,
            orb_off_x=lay["orb_off_x_px"],
            orb_off_y=lay["orb_off_y_px"],
        )
        self._orb_body_pos = (clamped["orb_x"], clamped["orb_y"])
        self._saved_orb_pos = self._orb_body_pos
        user32.SetWindowPos(
            self.hwnd,
            HWND_TOPMOST,
            clamped["win_x"],
            clamped["win_y"],
            0,
            0,
            SWP_NOSIZE | SWP_NOACTIVATE,
        )

    def _orb_drag_end_ui(self) -> None:
        if not self.hwnd or not user32.IsWindow(self.hwnd) or self._layout_mode != "mini_orb":
            return
        self._orb_drag_anchor = None
        lay = self._get_orb_layout_phys()
        rc = RECT()
        if user32.GetWindowRect(self.hwnd, ctypes.byref(rc)):
            cur_orb_x = int(rc.left) + lay["orb_off_x_px"]
            cur_orb_y = int(rc.top) + lay["orb_off_y_px"]
        elif self._orb_body_pos is not None:
            cur_orb_x, cur_orb_y = self._orb_body_pos
        else:
            return
        dock = self._recompute_orb_dock_info(cur_orb_x, cur_orb_y, update_sm=True)
        snapped_x, snapped_y = int(dock["orb_x"]), int(dock["orb_y"])
        self._orb_body_pos = (snapped_x, snapped_y)
        self._saved_orb_pos = (snapped_x, snapped_y)
        self._orb_sm.set_dragging(False, time.monotonic())
        save_orb_position(self._orb_position_path, snapped_x, snapped_y, coord_space="orb_body")
        self._start_orb_slide_anim(snapped_x, snapped_y, duration_s=0.14)
        self._push_window_state()

    def _set_orb_overlay_ui(
        self,
        bubble_visible: bool,
        menu_open: bool,
        overlay_rects: Optional[list[Any]] = None,
    ) -> None:
        if not self.hwnd or not user32.IsWindow(self.hwnd) or self._layout_mode != "mini_orb":
            return
        now = time.monotonic()
        self._orb_sm.set_overlay(bubble_visible=bubble_visible, menu_open=menu_open, now=now)
        want_expanded = bool(bubble_visible or menu_open)
        parsed_rects: list[Tuple[int, int, int, int, int]] = []
        if want_expanded and isinstance(overlay_rects, list):
            for rec in overlay_rects:
                if isinstance(rec, dict):
                    try:
                        l = int(math.floor(float(rec.get("left", 0))))
                        t = int(math.floor(float(rec.get("top", 0))))
                        r = int(math.ceil(float(rec.get("right", 0))))
                        b = int(math.ceil(float(rec.get("bottom", 0))))
                        rad = int(round(float(rec.get("radius", 13))))
                        if r > l + 4 and b > t + 4:
                            parsed_rects.append((l, t, r, b, max(2, rad)))
                    except (TypeError, ValueError):
                        pass
        self._orb_overlay_rects_dip = parsed_rects if want_expanded else []
        if want_expanded:
            self._wake_orb_if_needed_ui(immediate=True)
        if want_expanded != self._orb_expanded:
            self._orb_expanded = want_expanded
            if self._orb_body_pos is not None:
                dock = self._recompute_orb_dock_info(self._orb_body_pos[0], self._orb_body_pos[1], update_sm=False)
                tx = int(dock["peek_x"]) if (self._orb_sm.is_peeked and not want_expanded) else int(dock["orb_x"])
                ty = int(dock["peek_y"]) if (self._orb_sm.is_peeked and not want_expanded) else int(dock["orb_y"])
                self._apply_orb_window_pos_ui(tx, ty, resize=True)
            else:
                self._apply_orb_window_region_ui()
            self._push_window_state()
        else:
            # Update combined HRGN seamlessly when exact DOM bubble/menu rects arrive post-resize
            self._apply_orb_window_region_ui()

    def _set_orb_activity_ui(self, voice_active: bool, thinking_active: bool = False) -> None:
        if not self.hwnd or not user32.IsWindow(self.hwnd) or self._layout_mode != "mini_orb":
            return
        now = time.monotonic()
        was_peeked = self._orb_sm.is_peeked
        self._orb_sm.set_voice_active(voice_active, now)
        want_badge = bool(thinking_active)
        if want_badge != self._orb_thinking_badge:
            self._orb_thinking_badge = want_badge
            self._apply_orb_window_region_ui()
        if voice_active and was_peeked and self._orb_dock_info:
            self._start_orb_slide_anim(
                int(self._orb_dock_info["orb_x"]),
                int(self._orb_dock_info["orb_y"]),
                duration_s=0.19,
            )
            self._push_window_state()

    def _move_orb_by_ui(self, dx: int, dy: int) -> None:
        self._orb_drag_move_ui(dx, dy)

    def _save_orb_pos_ui(self) -> None:
        if not self.hwnd or not user32.IsWindow(self.hwnd):
            return
        if self._layout_mode == "mini_orb" and self._orb_body_pos is not None:
            self._saved_orb_pos = self._orb_body_pos
        if self._saved_orb_pos is not None:
            save_orb_position(self._orb_position_path, self._saved_orb_pos[0], self._saved_orb_pos[1], coord_space="orb_body")

    def _apply_window_size_dip_ui(self, target_w_dip: int, target_h_dip: int) -> Dict[str, Any]:
        if not self.hwnd or not user32.IsWindow(self.hwnd):
            return {"ok": False, "reason": "no_window"}
        leaving_orb = self._layout_mode == "mini_orb"
        if leaving_orb:
            self._stop_orb_timers()
            self._orb_expanded = False
            self._save_orb_pos_ui()
        if user32.IsZoomed(self.hwnd):
            user32.ShowWindow(self.hwnd, SW_SHOWNOACTIVATE)
        w_dip = max(self.min_width_dip, int(target_w_dip))
        h_dip = max(self.min_height_dip, int(target_h_dip))
        self._layout_mode = "wide" if w_dip > WIDE_THRESHOLD_DIP else "compact"
        self._last_large_layout_mode = self._layout_mode
        if leaving_orb:
            self._apply_mini_orb_chrome(self.hwnd, False)
        phys_w = self._dip(w_dip, self.hwnd)
        phys_h = self._dip(h_dip, self.hwnd)
        min_w = self._dip(self.min_width_dip, self.hwnd)
        min_h = self._dip(self.min_height_dip, self.hwnd)
        hmon = user32.MonitorFromWindow(self.hwnd, MONITOR_DEFAULTTONEAREST)
        mi = MONITORINFO()
        mi.cbSize = ctypes.sizeof(MONITORINFO)
        if hmon and user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
            wl, wt, wr, wb = mi.rcWork.left, mi.rcWork.top, mi.rcWork.right, mi.rcWork.bottom
        else:
            wl, wt, wr, wb = 0, 0, user32.GetSystemMetrics(0) or 1920, user32.GetSystemMetrics(1) or 1080
        x, y, w, h = compute_centered_window_rect(wl, wt, wr, wb, phys_w, phys_h, min_w=min_w, min_h=min_h)
        self.width_dip = w_dip
        self.height_dip = h_dip
        if leaving_orb:
            z_after = HWND_TOPMOST if self.topmost else HWND_NOTOPMOST
            flags = SWP_NOACTIVATE | SWP_FRAMECHANGED | SWP_SHOWWINDOW
        else:
            z_after = 0
            flags = SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED
        user32.SetWindowPos(
            self.hwnd,
            z_after,
            x,
            y,
            w,
            h,
            flags,
        )
        self._update_dwm_corners(self.hwnd)
        self._update_webview_bounds()
        user32.InvalidateRect(self.hwnd, None, True)
        self._push_window_state()
        return {
            "ok": True,
            "x": x,
            "y": y,
            "width": w,
            "height": h,
            "width_dip": w_dip,
            "height_dip": h_dip,
            "layout_mode": self._layout_mode,
        }

    def _make_nid(self) -> NOTIFYICONDATAW:
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = self.hwnd
        nid.uID = TRAY_ICON_UID
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage = WM_APP_TRAY
        nid.hIcon = self._hicon
        tip = f"{self.title}（{self._ptt_spec.label} 说话 · {self._toggle_spec.label} 显示/隐藏）"
        nid.szTip = tip[:127]
        return nid

    def _win32_tray_add(self) -> bool:
        if not self.hwnd or not user32.IsWindow(self.hwnd):
            return False
        nid = self._make_nid()
        return bool(shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid)))

    def _win32_tray_delete(self) -> bool:
        if not self.hwnd:
            return False
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = self.hwnd
        nid.uID = TRAY_ICON_UID
        return bool(shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid)))

    def _show_tray_menu(self) -> None:
        if not self.hwnd or not user32.IsWindow(self.hwnd):
            return
        menu = user32.CreatePopupMenu()
        if not menu:
            return
        try:
            user32.AppendMenuW(menu, MF_STRING, IDM_TRAY_TOGGLE, TRAY_MENU_LABELS[0])
            user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
            user32.AppendMenuW(menu, MF_STRING, IDM_TRAY_EXIT, TRAY_MENU_LABELS[1])
            pt = POINT()
            user32.GetCursorPos(ctypes.byref(pt))
            user32.SetForegroundWindow(self.hwnd)
            cmd = int(
                user32.TrackPopupMenuEx(
                    menu,
                    TPM_LEFTALIGN | TPM_BOTTOMALIGN | TPM_RIGHTBUTTON | TPM_NONOTIFY | TPM_RETURNCMD,
                    pt.x,
                    pt.y,
                    self.hwnd,
                    None,
                )
            )
            user32.PostMessageW(self.hwnd, WM_NULL, 0, 0)
            if cmd:
                self._tray.handle_menu_command(cmd)
        finally:
            user32.DestroyMenu(menu)

    def _hide_window_to_tray(self) -> None:
        if not self.hwnd or not user32.IsWindow(self.hwnd):
            return
        cancel_ev = self._hotkey_coord.force_cancel("窗口隐藏到托盘，本次录音已取消")
        if cancel_ev is not None:
            self._post_web_json(cancel_ev)
        if self._ctrl_ptr:
            try:
                _vcall(self._ctrl_ptr, 4, HRESULT, [wintypes.BOOL], 0)
            except Exception:
                pass
        if self._temp_topmost and not self.topmost:
            user32.SetWindowPos(
                self.hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE
            )
            self._temp_topmost = False
        if self._layout_mode == "mini_orb":
            self._stop_orb_timers()
        user32.ShowWindow(self.hwnd, SW_HIDE)
        self._window_visible = False
        self._focused = False
        self._tray.set_window_visible(False)
        self._push_window_state()

    def _show_window_from_tray(self) -> None:
        if not self.hwnd or not user32.IsWindow(self.hwnd):
            return
        if self._layout_mode == "mini_orb":
            reveal_window_noactivate(self.hwnd)
            self._window_visible = True
            self._tray.set_window_visible(True)
            self._start_orb_poll_timer()
            self._wake_orb_if_needed_ui()
            if self._ctrl_ptr:
                try:
                    _vcall(self._ctrl_ptr, 4, HRESULT, [wintypes.BOOL], 1)
                    self._update_webview_bounds()
                except Exception:
                    pass
            self._push_window_state()
            return
        if user32.IsIconic(self.hwnd):
            user32.ShowWindow(self.hwnd, SW_RESTORE)
        else:
            user32.ShowWindow(self.hwnd, SW_SHOW)
        z_after = HWND_TOPMOST if self.topmost else HWND_TOP
        user32.SetWindowPos(
            self.hwnd, z_after, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW
        )
        self._temp_topmost = False
        user32.SetForegroundWindow(self.hwnd)
        self._window_visible = True
        self._tray.set_window_visible(True)
        if self._ctrl_ptr:
            try:
                _vcall(self._ctrl_ptr, 4, HRESULT, [wintypes.BOOL], 1)
                self._update_webview_bounds()
                _vcall(self._ctrl_ptr, 12, HRESULT, [ctypes.c_int], 0)
            except Exception:
                pass
        self._push_window_state()

    def _reveal_for_global_ptt(self) -> None:
        """Float parasite overlay on global F8 WITHOUT stealing keyboard focus from active games/browsers."""
        if not self.hwnd or not user32.IsWindow(self.hwnd):
            return
        is_vis = bool(user32.IsWindowVisible(self.hwnd))
        is_min = bool(user32.IsIconic(self.hwnd))
        fg = user32.GetForegroundWindow()
        is_fg = bool(fg and int(fg) == self.hwnd)
        if not is_vis or is_min or not is_fg or self._yielded_to_orca:
            self._yielded_to_orca = False
            reveal_window_noactivate(self.hwnd, is_visible=is_vis, is_iconic=is_min)
            if self._layout_mode == "mini_orb":
                self._start_orb_poll_timer()
                self._wake_orb_if_needed_ui()
            if not self.topmost and self._layout_mode != "mini_orb":
                self._temp_topmost = True
            self._window_visible = True
            self._tray.set_window_visible(True)
            if self._ctrl_ptr:
                try:
                    _vcall(self._ctrl_ptr, 4, HRESULT, [wintypes.BOOL], 1)
                    self._update_webview_bounds()
                except Exception:
                    pass
            self._push_window_state()

    def yield_to_orca(
        self,
        payload: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Focus the exact replying Orca Bot/Worktree via official CLI, foreground Orca.exe, and minimize parasite."""
        if self._closing or not self.hwnd or not user32.IsWindow(self.hwnd):
            return {"switched": False, "reason": "host_unavailable"}

        # Step 1 (off Win32 UI thread): ask local Orca CLI to switch to the replying Bot chat / worktree
        target_focus = focus_orca_target(
            payload,
            cli_runner=getattr(self, "_orca_focus_runner", None),
            timeout=4.0,
        )
        target_info = (payload or {}).get("target") if isinstance(payload, dict) else None
        title_hint = ""
        if isinstance(target_info, dict):
            title_hint = str(target_info.get("bot_name") or target_info.get("workspace") or "").strip()

        result_box: Dict[str, Any] = {
            "switched": False,
            "reason": "pending",
            "target_focus": target_focus,
            "focus_strategy": target_focus.get("strategy", ""),
            "target_id": target_focus.get("target_id", ""),
            "bot_name": target_focus.get("bot_name", ""),
            "session_id": target_focus.get("session_id", ""),
            "worktree_selector": target_focus.get("worktree_selector", ""),
        }
        done = threading.Event()

        def _do_yield() -> None:
            try:
                target = find_orca_main_window(exclude_hwnd=self.hwnd, preferred_title_hint=title_hint)
                if not target:
                    result_box.update({"switched": False, "reason": "orca_window_not_found"})
                    return
                if self._temp_topmost and not self.topmost:
                    user32.SetWindowPos(
                        self.hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE
                    )
                    self._temp_topmost = False
                ok = activate_window_foreground(target["hwnd"], pid=target.get("pid", 0))
                if ok:
                    self._yielded_to_orca = True
                    # Minimize parasite to yield screen space; Web Audio in WebView2 continues playing Breeze summary
                    user32.ShowWindow(self.hwnd, SW_MINIMIZE)
                    self._focused = False
                    self._push_window_state()
                result_box.update(
                    {
                        "switched": bool(ok),
                        "reason": "ok" if ok else "activate_failed",
                        "orca_hwnd": target["hwnd"],
                        "orca_pid": target["pid"],
                        "orca_title": target["title"],
                    }
                )
            except Exception as exc:
                result_box.update({"switched": False, "reason": f"error:{exc}"})
            finally:
                done.set()

        self._schedule_ui(_do_yield)
        done.wait(timeout=1.5)
        return result_box

    def restore_parasite_foreground(
        self,
        payload: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Float parasite back as a non-activating topmost overlay on F8 or continuous voice onset (0 focus stealing)."""
        if self._closing or not self.hwnd or not user32.IsWindow(self.hwnd):
            return {"restored": False, "activated": False, "no_activate": True, "reason": "host_unavailable"}
        result_box: Dict[str, Any] = {"restored": False, "activated": False, "no_activate": True, "reason": "pending"}
        done = threading.Event()

        def _do_restore() -> None:
            try:
                self._yielded_to_orca = False
                rev = reveal_window_noactivate(self.hwnd)
                if self._layout_mode == "mini_orb":
                    self._start_orb_poll_timer()
                    self._wake_orb_if_needed_ui()
                if not self.topmost and self._layout_mode != "mini_orb":
                    self._temp_topmost = True
                self._window_visible = True
                fg = user32.GetForegroundWindow()
                self._focused = bool(fg and int(fg) == self.hwnd)
                self._tray.set_window_visible(True)
                if self._ctrl_ptr:
                    try:
                        _vcall(self._ctrl_ptr, 4, HRESULT, [wintypes.BOOL], 1)
                        self._update_webview_bounds()
                    except Exception:
                        pass
                self._push_window_state()
                result_box.update(
                    {
                        "restored": bool(rev.get("revealed", True)),
                        "activated": False,
                        "no_activate": True,
                        "set_foreground_called": False,
                        "reason": "ok",
                        "hwnd": self.hwnd,
                    }
                )
            except Exception as exc:
                result_box.update({"restored": False, "activated": False, "no_activate": True, "reason": f"error:{exc}"})
            finally:
                done.set()

        self._schedule_ui(_do_restore)
        done.wait(timeout=1.5)
        return result_box

    def _dispatch_global_hotkey(self, event: Dict[str, Any]) -> None:
        if self._closing or not self.hwnd or not user32.IsWindow(self.hwnd):
            return
        action = event.get("action")
        if action == "toggle_visibility":
            self._tray.toggle_window()
            return
        if action == "ptt_down":
            self._reveal_for_global_ptt()
            self._post_web_json(event)
            return
        if action in ("ptt_up", "stop"):
            self._post_web_json(event)

    def _current_modifiers_mask(self) -> int:
        mask = 0
        if user32.GetAsyncKeyState(VK_CONTROL) & 0x8000:
            mask |= MOD_CONTROL
        if user32.GetAsyncKeyState(VK_MENU) & 0x8000:
            mask |= MOD_ALT
        if user32.GetAsyncKeyState(VK_SHIFT) & 0x8000:
            mask |= MOD_SHIFT
        if (user32.GetAsyncKeyState(VK_LWIN) & 0x8000) or (user32.GetAsyncKeyState(VK_RWIN) & 0x8000):
            mask |= MOD_WIN
        return mask

    def _low_level_keyboard_proc(self, n_code: int, wparam: int, lparam: int) -> int:
        swallow = False
        try:
            if n_code == HC_ACTION and lparam and not self._closing:
                kb = ctypes.cast(lparam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                vk = int(kb.vkCode)
                is_down = wparam in (WM_KEYDOWN, WM_SYSKEYDOWN)
                is_up = wparam in (WM_KEYUP, WM_SYSKEYUP)

                if vk == self._ptt_spec.vk and self._webview_ready:
                    mods = self._current_modifiers_mask()
                    if is_down and mods == self._ptt_spec.modifiers:
                        ev = self._hotkey_coord.on_key_down("global_hook")
                        if ev is not None:
                            self._schedule_ui(lambda e=ev: self._dispatch_global_hotkey(e))
                        swallow = True
                    elif is_up and (self._hotkey_coord.ptt_held or mods == self._ptt_spec.modifiers):
                        ev = self._hotkey_coord.on_key_up("global_hook")
                        if ev is not None:
                            self._schedule_ui(lambda e=ev: self._dispatch_global_hotkey(e))
                        swallow = True
                elif vk == VK_ESCAPE and is_down and self._hotkey_coord.ptt_held:
                    ev = self._hotkey_coord.force_cancel("已按 Esc 取消本次录音")
                    if ev is not None:
                        self._schedule_ui(lambda e=ev: self._dispatch_global_hotkey(e))
                elif (
                    not self._toggle_registered_api
                    and vk == self._toggle_spec.vk
                    and is_down
                    and self._current_modifiers_mask() == self._toggle_spec.modifiers
                ):
                    ev = self._hotkey_coord.on_toggle_hotkey()
                    if ev is not None:
                        self._schedule_ui(lambda e=ev: self._dispatch_global_hotkey(e))
                    swallow = True
        except Exception:
            swallow = False

        if swallow:
            return 1
        return user32.CallNextHookEx(self._kbd_hook, n_code, wparam, lparam)

    def _install_global_hotkeys(self) -> None:
        if not self.enable_global_hotkey or not self.hwnd:
            self._toggle_backend = "disabled"
            return
        self._kbd_hook_proc = HOOKPROC(self._low_level_keyboard_proc)
        hook = user32.SetWindowsHookExW(WH_KEYBOARD_LL, self._kbd_hook_proc, None, 0)
        if not hook:
            hmod = kernel32.GetModuleHandleW(None)
            hook = user32.SetWindowsHookExW(WH_KEYBOARD_LL, self._kbd_hook_proc, hmod, 0)
        if hook:
            self._kbd_hook = int(hook)
            self._hotkey_error = None
        else:
            self._kbd_hook = None
            self._hotkey_error = f"SetWindowsHookExW(WH_KEYBOARD_LL) failed: err={ctypes.GetLastError()}"

        reg_ok = bool(
            user32.RegisterHotKey(
                self.hwnd,
                HOTKEY_ID_TOGGLE,
                self._toggle_spec.modifiers | MOD_NOREPEAT,
                self._toggle_spec.vk,
            )
        )
        self._toggle_registered_api = reg_ok
        if reg_ok:
            self._toggle_backend = "register_hotkey"
        elif self._kbd_hook:
            self._toggle_backend = "keyboard_hook_fallback"
        else:
            self._toggle_backend = "failed"

    def _uninstall_global_hotkeys(self) -> None:
        if self._kbd_hook:
            try:
                user32.UnhookWindowsHookEx(self._kbd_hook)
            except Exception:
                pass
            self._kbd_hook = None
        if self._toggle_registered_api and self.hwnd:
            try:
                user32.UnregisterHotKey(self.hwnd, HOTKEY_ID_TOGGLE)
            except Exception:
                pass
            self._toggle_registered_api = False

    def _cleanup_host_resources(self) -> None:
        """Idempotently remove global hook, registered hotkey, tray icon, orb timers, and WebView2."""
        self._closing = True
        self._stop_orb_timers()
        self._uninstall_global_hotkeys()
        self._tray.cleanup()
        self._cleanup_webview()

    def _set_zoom(self, factor: float) -> None:
        if not self._ctrl_ptr:
            return
        clamped = max(0.5, min(3.0, float(factor)))
        try:
            _vcall(self._ctrl_ptr, 8, HRESULT, [ctypes.c_double], clamped)
        except Exception:
            pass

    def _handle_web_message(self, raw_json: str) -> None:
        try:
            data = json.loads(raw_json)
            if isinstance(data, str):
                data = json.loads(data)
        except Exception:
            return
        if not isinstance(data, dict) or data.get("type") != "window_control":
            return
        action = str(data.get("action") or "")
        if not self.hwnd or not user32.IsWindow(self.hwnd):
            return

        if action == "drag":
            def _do_drag() -> None:
                if self.hwnd and user32.IsWindow(self.hwnd):
                    pt = POINT()
                    user32.GetCursorPos(ctypes.byref(pt))
                    lp = ((pt.y & 0xFFFF) << 16) | (pt.x & 0xFFFF)
                    user32.ReleaseCapture()
                    user32.SendMessageW(self.hwnd, WM_NCLBUTTONDOWN, HTCAPTION, lp)
            self._schedule_ui(_do_drag)
        elif action == "resize":
            ht = EDGE_TO_HT.get(str(data.get("edge") or "").lower())
            if ht:
                def _do_resize() -> None:
                    if self.hwnd and user32.IsWindow(self.hwnd) and not user32.IsZoomed(self.hwnd):
                        pt = POINT()
                        user32.GetCursorPos(ctypes.byref(pt))
                        lp = ((pt.y & 0xFFFF) << 16) | (pt.x & 0xFFFF)
                        user32.ReleaseCapture()
                        user32.SendMessageW(self.hwnd, WM_NCLBUTTONDOWN, ht, lp)
                self._schedule_ui(_do_resize)
        elif action == "minimize":
            self._schedule_ui(lambda: user32.ShowWindow(self.hwnd, SW_MINIMIZE) if user32.IsWindow(self.hwnd) else None)
        elif action == "hide_to_tray":
            if self.enable_tray and self._tray.icon_added:
                self._schedule_ui(self._hide_window_to_tray)
            else:
                self._schedule_ui(lambda: user32.ShowWindow(self.hwnd, SW_MINIMIZE) if user32.IsWindow(self.hwnd) else None)
        elif action == "sync_state":
            self._schedule_ui(self._push_window_state)
        elif action == "toggle_maximize":
            def _do_toggle_max() -> None:
                if not self.hwnd or not user32.IsWindow(self.hwnd):
                    return
                if user32.IsZoomed(self.hwnd):
                    user32.ShowWindow(self.hwnd, SW_RESTORE)
                else:
                    user32.ShowWindow(self.hwnd, SW_MAXIMIZE)
            self._schedule_ui(_do_toggle_max)
        elif action == "close":
            user32.PostMessageW(self.hwnd, WM_CLOSE, 0, 0)
        elif action == "set_zoom":
            if "factor" in data:
                factor = float(data["factor"])
                self._schedule_ui(lambda: self._set_zoom(factor))
        elif action == "set_layout_mode":
            mode = str(data.get("mode") or "").strip().lower()
            if mode == "mini_orb":
                tw = int(data.get("width") or MINI_ORB_WIDTH_DIP)
                th = int(data.get("height") or MINI_ORB_HEIGHT_DIP)
                self._schedule_ui(lambda w=tw, h=th: self._enter_mini_orb_ui(w, h))
            elif mode == "restore":
                restore_mode = self._last_large_layout_mode if self._last_large_layout_mode in ("wide", "compact") else "wide"
                tw = WIDE_WIDTH_DIP if restore_mode == "wide" else COMPACT_WIDTH_DIP
                th = DEFAULT_HEIGHT_DIP
                self._schedule_ui(lambda w=tw, h=th: self._apply_window_size_dip_ui(w, h))
            elif mode == "wide":
                tw = int(data.get("width") or WIDE_WIDTH_DIP)
                th = int(data.get("height") or DEFAULT_HEIGHT_DIP)
                self._schedule_ui(lambda w=tw, h=th: self._apply_window_size_dip_ui(w, h))
            else:
                tw = int(data.get("width") or COMPACT_WIDTH_DIP)
                th = int(data.get("height") or DEFAULT_HEIGHT_DIP)
                self._schedule_ui(lambda w=tw, h=th: self._apply_window_size_dip_ui(w, h))
        elif action == "move_orb_by":
            dx = int(round(float(data.get("dx") or 0)))
            dy = int(round(float(data.get("dy") or 0)))
            if dx != 0 or dy != 0:
                self._schedule_ui(lambda x=dx, y=dy: self._move_orb_by_ui(x, y))
        elif action == "orb_drag_start":
            self._schedule_ui(self._orb_drag_start_ui)
        elif action == "orb_drag_move":
            dx = int(round(float(data.get("dx") or 0)))
            dy = int(round(float(data.get("dy") or 0)))
            self._schedule_ui(lambda x=dx, y=dy: self._orb_drag_move_ui(x, y))
        elif action == "orb_drag_end":
            self._schedule_ui(self._orb_drag_end_ui)
        elif action == "orb_hover":
            hov = bool(data.get("hovered"))
            def _do_hover(h=hov) -> None:
                self._orb_dom_hovered = h
                self._on_orb_poll_timer()
            self._schedule_ui(_do_hover)
        elif action == "orb_overlay":
            bv = bool(data.get("bubble_visible"))
            mo = bool(data.get("menu_open"))
            orects = data.get("overlay_rects") if isinstance(data.get("overlay_rects"), list) else None
            self._schedule_ui(lambda b=bv, m=mo, r=orects: self._set_orb_overlay_ui(b, m, r))
        elif action == "orb_activity":
            va = bool(data.get("voice_active"))
            ta = bool(data.get("thinking_active"))
            self._schedule_ui(lambda v=va, t=ta: self._set_orb_activity_ui(v, t))
        elif action == "save_orb_pos":
            self._schedule_ui(self._save_orb_pos_ui)
        elif action == "set_size":
            if "width" in data and "height" in data:
                tw = int(data["width"])
                th = int(data["height"])
                self._schedule_ui(lambda w=tw, h=th: self._apply_window_size_dip_ui(w, h))

    def _schedule_ui(self, fn: Callable[[], None]) -> None:
        with self._pending_lock:
            self._pending_tasks.append(fn)
        if self.hwnd and user32.IsWindow(self.hwnd):
            user32.PostMessageW(self.hwnd, WM_APP_EXEC, 0, 0)

    def close_async(self) -> None:
        """Thread-safe request to close the frameless window cleanly."""
        if self.hwnd and user32.IsWindow(self.hwnd):
            user32.PostMessageW(self.hwnd, WM_CLOSE, 0, 0)

    def _on_controller_created(self, hr: int, ctrl_ptr: ctypes.c_void_p) -> int:
        if hr != S_OK or not ctrl_ptr or not ctrl_ptr.value:
            self._init_error = f"CreateCoreWebView2Controller failed: hr=0x{hr & 0xFFFFFFFF:08X}"
            user32.PostMessageW(self.hwnd, WM_CLOSE, 0, 0)
            return S_OK
        if self._closing or not user32.IsWindow(self.hwnd):
            return S_OK

        self._ctrl_ptr = ctypes.c_void_p(ctrl_ptr.value)
        _com_addref(self._ctrl_ptr)

        # Set dark obsidian background before navigation to eliminate any white startup flash
        ctrl2 = _com_qi(self._ctrl_ptr, IID_CONTROLLER2)
        if ctrl2:
            self._ctrl2_ptr = ctrl2
            bg = COREWEBVIEW2_COLOR(255, 7, 9, 13)  # #07090D
            _vcall(self._ctrl2_ptr, 27, HRESULT, [COREWEBVIEW2_COLOR], bg)

        wv_out = ctypes.c_void_p()
        hr_wv = _vcall(self._ctrl_ptr, 25, HRESULT, [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(wv_out))
        if hr_wv != S_OK or not wv_out.value:
            self._init_error = f"get_CoreWebView2 failed: hr=0x{hr_wv & 0xFFFFFFFF:08X}"
            user32.PostMessageW(self.hwnd, WM_CLOSE, 0, 0)
            return S_OK
        self._wv_ptr = wv_out

        # Configure WebView2 settings (keep full web security & zoom enabled; hide status bar/context menu)
        settings_out = ctypes.c_void_p()
        if _vcall(self._wv_ptr, 3, HRESULT, [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(settings_out)) == S_OK and settings_out.value:
            _vcall(settings_out, 6, HRESULT, [wintypes.BOOL], 1)   # put_IsWebMessageEnabled(TRUE)
            _vcall(settings_out, 10, HRESULT, [wintypes.BOOL], 0)  # put_IsStatusBarEnabled(FALSE)
            _vcall(settings_out, 14, HRESULT, [wintypes.BOOL], 0)  # put_AreDefaultContextMenusEnabled(FALSE)
            _vcall(settings_out, 18, HRESULT, [wintypes.BOOL], 1)  # put_IsZoomControlEnabled(TRUE)
            _com_release(settings_out)

        # Register WebMessage handler for titlebar controls & smooth native drag
        msg_invoke_type = ctypes.WINFUNCTYPE(HRESULT, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)

        def _on_web_msg(_this, _sender, args_ptr):
            if not args_ptr:
                return S_OK
            str_out = ctypes.c_void_p()
            # TryGetWebMessageAsString (index 5) first, fallback to get_WebMessageAsJson (index 4)
            hr_s = _vcall(args_ptr, 5, HRESULT, [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(str_out))
            if hr_s != S_OK or not str_out.value:
                hr_s = _vcall(args_ptr, 4, HRESULT, [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(str_out))
            if hr_s == S_OK and str_out.value:
                try:
                    raw = ctypes.wstring_at(str_out.value)
                finally:
                    ole32.CoTaskMemFree(str_out.value)
                self._handle_web_message(raw)
            return S_OK

        msg_handler = _COMObject(IID_WEB_MSG_HANDLER, [(msg_invoke_type, _on_web_msg)])
        self._com_refs.append(msg_handler)
        token_msg = EventRegistrationToken()
        _vcall(
            self._wv_ptr,
            34,
            HRESULT,
            [ctypes.c_void_p, ctypes.POINTER(EventRegistrationToken)],
            msg_handler.ptr,
            ctypes.byref(token_msg),
        )

        # Register AcceleratorKeyPressed handler: ensure Alt+F4 closes cleanly, F8/Esc pass through
        accel_invoke_type = ctypes.WINFUNCTYPE(HRESULT, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)

        def _on_accel(_this, _sender, args_ptr):
            if not args_ptr:
                return S_OK
            kind = ctypes.c_int(0)
            vk = wintypes.UINT(0)
            _vcall(args_ptr, 3, HRESULT, [ctypes.POINTER(ctypes.c_int)], ctypes.byref(kind))
            _vcall(args_ptr, 4, HRESULT, [ctypes.POINTER(wintypes.UINT)], ctypes.byref(vk))
            # 0 = KeyDown, 2 = SystemKeyDown
            if kind.value in (0, 2) and vk.value == VK_F4 and (user32.GetKeyState(VK_MENU) & 0x8000):
                _vcall(args_ptr, 8, HRESULT, [wintypes.BOOL], 1)  # put_Handled(TRUE)
                user32.PostMessageW(self.hwnd, WM_CLOSE, 0, 0)
            return S_OK

        accel_handler = _COMObject(IID_ACCEL_HANDLER, [(accel_invoke_type, _on_accel)])
        self._com_refs.append(accel_handler)
        token_accel = EventRegistrationToken()
        _vcall(
            self._ctrl_ptr,
            19,
            HRESULT,
            [ctypes.c_void_p, ctypes.POINTER(EventRegistrationToken)],
            accel_handler.ptr,
            ctypes.byref(token_accel),
        )

        # Inject frameless shell marker & bridge (with initial hotkey/tray flags) before page scripts load
        boot_patch = (
            f"(() => {{ if (window.__ORCA_WINDOW_SHELL__) {{ "
            f"window.__ORCA_WINDOW_SHELL__.globalHotkeyActive = {'true' if (self.enable_global_hotkey and self._kbd_hook) else 'false'}; "
            f"window.__ORCA_WINDOW_SHELL__.trayActive = {'true' if (self.enable_tray and self._tray.icon_added) else 'false'}; "
            f"window.__ORCA_WINDOW_SHELL__.pttKey = {json.dumps(self._ptt_spec.label)}; "
            f"window.__ORCA_WINDOW_SHELL__.toggleHotkey = {json.dumps(self._toggle_spec.label)}; "
            f"}} }})();"
        )
        _vcall(
            self._wv_ptr,
            27,
            HRESULT,
            [wintypes.LPCWSTR, ctypes.c_void_p],
            FRAMELESS_BOOT_SCRIPT + "\n" + boot_patch,
            None,
        )

        # Size, show, focus, zoom, and navigate
        self._webview_ready = True
        self._update_webview_bounds()
        _vcall(self._ctrl_ptr, 4, HRESULT, [wintypes.BOOL], 1)  # put_IsVisible(TRUE)
        if abs(self.initial_zoom_factor - 1.0) > 1e-3:
            self._set_zoom(self.initial_zoom_factor)
        _vcall(self._wv_ptr, 5, HRESULT, [wintypes.LPCWSTR], self.url)
        _vcall(self._ctrl_ptr, 12, HRESULT, [ctypes.c_int], 0)  # MoveFocus(PROGRAMMATIC)
        self._push_window_state()

        if self.on_ready:
            try:
                self.on_ready(self.hwnd)
            except Exception:
                pass
        return S_OK

    def _on_env_created(self, hr: int, env_ptr: ctypes.c_void_p) -> int:
        if hr != S_OK or not env_ptr or not env_ptr.value:
            self._init_error = f"CreateWebViewEnvironmentWithOptionsInternal failed: hr=0x{hr & 0xFFFFFFFF:08X}"
            user32.PostMessageW(self.hwnd, WM_CLOSE, 0, 0)
            return S_OK
        if self._closing or not user32.IsWindow(self.hwnd):
            return S_OK

        self._env_ptr = ctypes.c_void_p(env_ptr.value)
        _com_addref(self._env_ptr)

        ctrl_cb_type = ctypes.WINFUNCTYPE(HRESULT, ctypes.c_void_p, HRESULT, ctypes.c_void_p)
        ctrl_handler = _COMObject(
            IID_CTRL_COMPLETED,
            [(ctrl_cb_type, lambda _this, c_hr, c_ptr: self._on_controller_created(c_hr, ctypes.c_void_p(c_ptr)))],
        )
        self._com_refs.append(ctrl_handler)

        hr2 = _vcall(
            self._env_ptr,
            3,
            HRESULT,
            [wintypes.HWND, ctypes.c_void_p],
            self.hwnd,
            ctrl_handler.ptr,
        )
        if hr2 != S_OK:
            self._init_error = f"CreateCoreWebView2Controller invoke failed: hr=0x{hr2 & 0xFFFFFFFF:08X}"
            user32.PostMessageW(self.hwnd, WM_CLOSE, 0, 0)
        return S_OK

    def _start_webview2(self) -> None:
        dll_path = find_webview2_dll()
        if dll_path is None:
            raise WebView2UnavailableError("未找到本机 Microsoft Edge WebView2 Runtime (EmbeddedBrowserWebView.dll)")

        self._dll = ctypes.WinDLL(str(dll_path))
        create_fn = self._dll.CreateWebViewEnvironmentWithOptionsInternal
        create_fn.argtypes = [
            ctypes.c_bool,
            ctypes.c_int,
            wintypes.LPCWSTR,
            ctypes.c_void_p,
            ctypes.c_void_p,
        ]
        create_fn.restype = HRESULT

        # Preserve full browser security; only match launcher.py's autoplay flag for Breeze audio playback
        env_opts = _make_env_options("--autoplay-policy=no-user-gesture-required")
        env_cb_type = ctypes.WINFUNCTYPE(HRESULT, ctypes.c_void_p, HRESULT, ctypes.c_void_p)
        env_handler = _COMObject(
            IID_ENV_COMPLETED,
            [(env_cb_type, lambda _this, e_hr, e_ptr: self._on_env_created(e_hr, ctypes.c_void_p(e_ptr)))],
        )
        self._com_refs.extend([env_opts, env_handler])

        self.user_data_dir.mkdir(parents=True, exist_ok=True)
        hr = create_fn(True, 0, str(self.user_data_dir), env_opts.ptr, env_handler.ptr)
        if hr != S_OK:
            raise WebView2UnavailableError(f"WebView2 初始化失败: hr=0x{hr & 0xFFFFFFFF:08X}")

    def _cleanup_webview(self) -> None:
        self._closing = True
        if self._ctrl_ptr:
            try:
                _vcall(self._ctrl_ptr, 24, HRESULT, [])  # Close()
            except Exception:
                pass
        for attr in ("_wv_ptr", "_ctrl2_ptr", "_ctrl_ptr", "_env_ptr"):
            ptr = getattr(self, attr, None)
            if ptr:
                try:
                    _com_release(ptr)
                except Exception:
                    pass
                setattr(self, attr, None)
        self._com_refs.clear()

    def _wndproc(self, hwnd: int, msg: int, wparam: int, lparam: int) -> int:
        if msg == WM_NCCALCSIZE:
            if wparam:
                # Returning 0 removes the entire OS non-client titlebar and borders.
                # When maximized, clamp the client rect to the monitor work area so
                # the window never overflows onto adjacent monitors or behind the taskbar.
                if user32.IsZoomed(hwnd):
                    params = ctypes.cast(lparam, ctypes.POINTER(NCCALCSIZE_PARAMS)).contents
                    hmon = user32.MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST)
                    mi = MONITORINFO()
                    mi.cbSize = ctypes.sizeof(MONITORINFO)
                    if hmon and user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
                        params.rgrc[0].left = mi.rcWork.left
                        params.rgrc[0].top = mi.rcWork.top
                        params.rgrc[0].right = mi.rcWork.right
                        params.rgrc[0].bottom = mi.rcWork.bottom
                return 0
            return 0

        if msg == WM_NCHITTEST:
            if self._layout_mode == "mini_orb":
                return HTCLIENT
            if not user32.IsZoomed(hwnd):
                rc = RECT()
                user32.GetWindowRect(hwnd, ctypes.byref(rc))
                x = _signed_loword(lparam)
                y = _signed_hiword(lparam)
                b = max(6, self._dip(6, hwnd))
                left = x < rc.left + b
                right = x >= rc.right - b
                top = y < rc.top + b
                bottom = y >= rc.bottom - b
                if top and left:
                    return HTTOPLEFT
                if top and right:
                    return HTTOPRIGHT
                if bottom and left:
                    return HTBOTTOMLEFT
                if bottom and right:
                    return HTBOTTOMRIGHT
                if left:
                    return HTLEFT
                if right:
                    return HTRIGHT
                if top:
                    return HTTOP
                if bottom:
                    return HTBOTTOM
            return HTCLIENT

        if msg == WM_MOUSEACTIVATE:
            if self._layout_mode == "mini_orb":
                return MA_NOACTIVATE

        if msg == WM_GETMINMAXINFO:
            mmi = ctypes.cast(lparam, ctypes.POINTER(MINMAXINFO)).contents
            if self._layout_mode == "mini_orb":
                mmi.ptMinTrackSize.x = self._dip(80, hwnd)
                mmi.ptMinTrackSize.y = self._dip(80, hwnd)
            else:
                mmi.ptMinTrackSize.x = self._dip(self.min_width_dip, hwnd)
                mmi.ptMinTrackSize.y = self._dip(self.min_height_dip, hwnd)
            hmon = user32.MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST)
            mi = MONITORINFO()
            mi.cbSize = ctypes.sizeof(MONITORINFO)
            if hmon and user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
                mmi.ptMaxPosition.x = mi.rcWork.left - mi.rcMonitor.left
                mmi.ptMaxPosition.y = mi.rcWork.top - mi.rcMonitor.top
                mmi.ptMaxSize.x = mi.rcWork.right - mi.rcWork.left
                mmi.ptMaxSize.y = mi.rcWork.bottom - mi.rcWork.top
            return 0

        if msg == WM_ERASEBKGND:
            rc = RECT()
            user32.GetClientRect(hwnd, ctypes.byref(rc))
            brush = self._black_brush if self._layout_mode == "mini_orb" else self._bg_brush
            if brush:
                user32.FillRect(wparam, ctypes.byref(rc), brush)
            return 1

        if msg == WM_PAINT:
            ps = PAINTSTRUCT()
            hdc = user32.BeginPaint(hwnd, ctypes.byref(ps))
            brush = self._black_brush if self._layout_mode == "mini_orb" else self._bg_brush
            if hdc and brush:
                user32.FillRect(hdc, ctypes.byref(ps.rcPaint), brush)
            user32.EndPaint(hwnd, ctypes.byref(ps))
            return 0

        if msg == WM_SIZE:
            self._update_dwm_corners(hwnd)
            if self._ctrl_ptr:
                if wparam == SIZE_MINIMIZED:
                    _vcall(self._ctrl_ptr, 4, HRESULT, [wintypes.BOOL], 0)
                else:
                    _vcall(self._ctrl_ptr, 4, HRESULT, [wintypes.BOOL], 1)
                    self._update_webview_bounds()
            if self._layout_mode == "mini_orb":
                self._apply_orb_window_region_ui()
            self._push_window_state()
            return 0

        if msg in (WM_MOVE, WM_MOVING):
            if self._ctrl_ptr:
                _vcall(self._ctrl_ptr, 23, HRESULT, [])  # NotifyParentWindowPositionChanged
            return 0

        if msg == WM_DPICHANGED:
            suggested = ctypes.cast(lparam, ctypes.POINTER(RECT)).contents
            user32.SetWindowPos(
                hwnd,
                0,
                suggested.left,
                suggested.top,
                suggested.right - suggested.left,
                suggested.bottom - suggested.top,
                SWP_NOZORDER | SWP_NOACTIVATE,
            )
            self._update_webview_bounds()
            if self._layout_mode == "mini_orb":
                self._apply_orb_window_region_ui()
            self._push_window_state()
            return 0

        if msg == WM_ACTIVATE:
            active = (wparam & 0xFFFF) != 0
            self._focused = active
            if active and self._ctrl_ptr and not user32.IsIconic(hwnd):
                _vcall(self._ctrl_ptr, 12, HRESULT, [ctypes.c_int], 0)
            self._push_window_state()
            return 0

        if msg == WM_SETFOCUS:
            self._focused = True
            if self._ctrl_ptr and not user32.IsIconic(hwnd):
                _vcall(self._ctrl_ptr, 12, HRESULT, [ctypes.c_int], 0)
            return 0

        if self._wm_taskbar_created and msg == self._wm_taskbar_created:
            if self.enable_tray:
                self._tray.on_taskbar_recreated()
            return 0

        if msg == WM_HOTKEY and wparam == HOTKEY_ID_TOGGLE:
            ev = self._hotkey_coord.on_toggle_hotkey()
            if ev is not None:
                self._dispatch_global_hotkey(ev)
            return 0

        if msg == WM_APP_TRAY:
            tray_event = lparam & 0xFFFF
            if tray_event in (WM_LBUTTONUP, WM_LBUTTONDBLCLK):
                self._tray.handle_left_click()
            elif tray_event in (WM_RBUTTONUP, WM_CONTEXTMENU):
                self._show_tray_menu()
            return 0

        if msg == WM_APP_EXEC:
            with self._pending_lock:
                tasks = list(self._pending_tasks)
                self._pending_tasks.clear()
            for fn in tasks:
                try:
                    fn()
                except Exception:
                    pass
            return 0

        if msg == WM_TIMER:
            if wparam == ORB_POLL_TIMER_ID:
                self._on_orb_poll_timer()
                return 0
            if wparam == ORB_ANIM_TIMER_ID:
                self._on_orb_anim_timer()
                return 0

        if msg == WM_CLOSE:
            if self._layout_mode == "mini_orb":
                self._stop_orb_timers()
                self._save_orb_pos_ui()
            self._closing = True
            self._uninstall_global_hotkeys()
            self._tray.cleanup()
            user32.DestroyWindow(hwnd)
            return 0

        if msg == WM_DESTROY:
            self._cleanup_host_resources()
            user32.PostQuitMessage(0)
            return 0

        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _destroy_loaded_icons(self) -> None:
        destroyed: set[int] = set()
        for hicon, owned in (
            (self._hicon_small, self._owns_hicon_small),
            (self._hicon_big, self._owns_hicon_big),
            (self._hicon, self._owns_hicon),
        ):
            if hicon and owned and hicon not in destroyed:
                try:
                    user32.DestroyIcon(hicon)
                except Exception:
                    pass
                destroyed.add(hicon)
        self._hicon = 0
        self._owns_hicon = False
        self._hicon_small = 0
        self._owns_hicon_small = False
        self._hicon_big = 0
        self._owns_hicon_big = False

    def run(self) -> int:
        """Create the frameless window and run the Win32 message loop until closed."""
        if find_webview2_dll() is None:
            raise WebView2UnavailableError("未找到本机 Microsoft Edge WebView2 Runtime")

        self._enable_dpi_awareness()
        co_hr = ole32.CoInitializeEx(None, COINIT_APARTMENTTHREADED)
        co_inited = co_hr in (0, 1)  # S_OK or S_FALSE

        hinst = kernel32.GetModuleHandleW(None)
        # Background #07090D -> COLORREF 0x000D0907; pure black stock brush for alpha=0 DWM transparency in mini_orb
        self._bg_brush = gdi32.CreateSolidBrush(0x000D0907)
        self._black_brush = gdi32.GetStockObject(STOCK_BLACK_BRUSH)
        sm_w = user32.GetSystemMetrics(SM_CXSMICON) or 16
        sm_h = user32.GetSystemMetrics(SM_CYSMICON) or 16
        bg_w = user32.GetSystemMetrics(SM_CXICON) or 32
        bg_h = user32.GetSystemMetrics(SM_CYICON) or 32
        self._hicon_small, self._owns_hicon_small, src_sm = load_parasite_icon(
            self.icon_path, width=sm_w, height=sm_h
        )
        self._hicon_big, self._owns_hicon_big, src_bg = load_parasite_icon(
            self.icon_path, width=bg_w, height=bg_h
        )
        self._hicon = self._hicon_small or self._hicon_big
        self._owns_hicon = bool(self._owns_hicon_small if self._hicon == self._hicon_small else self._owns_hicon_big)
        self._icon_source = src_sm if src_sm == src_bg else f"{src_sm}/{src_bg}"
        self._icon_loaded = bool(self._hicon_small and self._hicon_big and src_sm == "ico" and src_bg == "ico")
        self._wndproc_ref = WNDPROC(self._wndproc)

        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.style = CS_HREDRAW | CS_VREDRAW | CS_DBLCLKS
        wc.lpfnWndProc = self._wndproc_ref
        wc.hInstance = hinst
        wc.hIcon = self._hicon_big or self._hicon_small
        wc.hIconSm = self._hicon_small or self._hicon_big
        wc.hCursor = user32.LoadCursorW(None, ctypes.c_void_p(IDC_ARROW))
        wc.hbrBackground = self._bg_brush
        wc.lpszClassName = self._class_name

        atom = user32.RegisterClassExW(ctypes.byref(wc))
        if not atom:
            self._destroy_loaded_icons()
            if self._bg_brush:
                gdi32.DeleteObject(self._bg_brush)
            if co_inited:
                ole32.CoUninitialize()
            raise RuntimeError(f"RegisterClassExW failed: err={ctypes.GetLastError()}")

        try:
            # True frameless style: NO WS_CAPTION! Keeps thickframe + min/max/sysmenu for OS resize/snap/Alt+F4.
            style = WS_POPUP | WS_THICKFRAME | WS_MINIMIZEBOX | WS_MAXIMIZEBOX | WS_SYSMENU | WS_CLIPCHILDREN | WS_CLIPSIBLINGS
            ex_style = WS_EX_APPWINDOW | (WS_EX_TOPMOST if self.topmost else 0)

            # Compute initial physical size using primary display DPI, centered on screen
            screen_w = user32.GetSystemMetrics(0)
            screen_h = user32.GetSystemMetrics(1)
            hwnd = user32.CreateWindowExW(
                ex_style,
                self._class_name,
                self.title,
                style,
                120,
                80,
                self.width_dip,
                self.height_dip,
                None,
                None,
                hinst,
                None,
            )
            if not hwnd:
                raise RuntimeError(f"CreateWindowExW failed: err={ctypes.GetLastError()}")
            self.hwnd = int(hwnd)

            # Scale initial size to this monitor's DPI and center strictly within monitor work area
            phys_w = self._dip(self.width_dip, self.hwnd)
            phys_h = self._dip(self.height_dip, self.hwnd)
            min_w = self._dip(self.min_width_dip, self.hwnd)
            min_h = self._dip(self.min_height_dip, self.hwnd)
            hmon = user32.MonitorFromWindow(self.hwnd, MONITOR_DEFAULTTONEAREST)
            mi = MONITORINFO()
            mi.cbSize = ctypes.sizeof(MONITORINFO)
            if hmon and user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
                wl, wt, wr, wb = mi.rcWork.left, mi.rcWork.top, mi.rcWork.right, mi.rcWork.bottom
            else:
                wl, wt, wr, wb = 0, 0, screen_w or 1920, screen_h or 1080
            x, y, phys_w, phys_h = compute_centered_window_rect(wl, wt, wr, wb, phys_w, phys_h, min_w=min_w, min_h=min_h)
            user32.SetWindowPos(
                self.hwnd,
                0,
                x,
                y,
                phys_w,
                phys_h,
                SWP_NOZORDER | SWP_FRAMECHANGED,
            )

            self._apply_dwm_style(self.hwnd)
            if self._hicon_small or self._hicon_big:
                user32.SendMessageW(self.hwnd, WM_SETICON, ICON_SMALL, self._hicon_small or self._hicon_big)
                user32.SendMessageW(self.hwnd, WM_SETICON, ICON_BIG, self._hicon_big or self._hicon_small)
            if self.enable_global_hotkey:
                self._install_global_hotkeys()
            if self.enable_tray:
                self._tray.install()
            user32.ShowWindow(self.hwnd, SW_SHOWNORMAL)
            self._window_visible = True
            self._tray.set_window_visible(True)
            user32.InvalidateRect(self.hwnd, None, True)
            user32.UpdateWindow(self.hwnd)
            user32.SetForegroundWindow(self.hwnd)

            self._start_webview2()

            msg = MSG()
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))

            if self._init_error:
                raise WebView2UnavailableError(self._init_error)
            return 0
        finally:
            self._cleanup_host_resources()
            try:
                user32.UnregisterClassW(self._class_name, hinst)
            except Exception:
                pass
            self._destroy_loaded_icons()
            if self._bg_brush:
                try:
                    gdi32.DeleteObject(self._bg_brush)
                except Exception:
                    pass
                self._bg_brush = None
            if co_inited:
                ole32.CoUninitialize()


def run_frameless_window(
    url: str,
    title: str = "parasite",
    width: int = DEFAULT_STARTUP_WIDTH_DIP,
    height: int = DEFAULT_STARTUP_HEIGHT_DIP,
    min_width: int = 320,
    min_height: int = 500,
    user_data_dir: Optional[Path] = None,
    zoom_factor: float = 1.0,
    on_ready: Optional[Callable[[int], None]] = None,
) -> int:
    """Convenience entry point to run the blocking frameless window loop."""
    win = FramelessWebViewWindow(
        url=url,
        title=title,
        width_dip=width,
        height_dip=height,
        min_width_dip=min_width,
        min_height_dip=min_height,
        user_data_dir=user_data_dir,
        zoom_factor=zoom_factor,
        on_ready=on_ready,
    )
    return win.run()
