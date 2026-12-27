"""Isolated unit + Gemini Live + Playwright Dark/Light E2E regression suite for parasite v42 (backend_version=42):

1. Foreground/Background conflict governance:
   - Deliverable auto-switch protection gate (`_handle_deliverable_auto_switch`) blocks Orca focus stealing
     whenever `gui_agent.active`, `desktop_actions.desktop_act_active`, or `desktop_actions._running_tool`
     is active, queueing a silent deferred notice instead.
   - `live_interrupted`, `tool_call_cancelled`, and `stop()` synchronously emergency-stop BOTH
     `gui_agent` and `desktop_actions`, aborting in-flight vision HTTP/loop work immediately.
   - `gui_agent` `fast_path` executes strictly inside `_run_lock` with `abort_epoch` validation
     (no concurrent race with `_run_visual_loop`, no false clearing of `_abort_flag` after emergency stop).
   - Foreground/background desktop coordination (`_wait_for_foreground_gui_idle`) serializes background
     desktop tasks behind active foreground `gui_agent`.
   - Primary vision model HTTP 429 in-memory cooldown skip (direct fallback without waiting for repeated 429),
     exposed in `/api/desktop_control` telemetry.
2. Fine-grained window resize (`shrink`, `enlarge`, `resize`):
   - Center-anchored scaling, min/max clamping `[max(360, work_w*0.25), work_w] x [max(260, work_h*0.25), work_h]`,
     multi-monitor negative `rcWork` clamping, FakeUser32 `SW_RESTORE` + `SetWindowPos(SWP_NOZORDER|SWP_NOACTIVATE)`
     + `GetWindowRect` read-back verification (`resized=False, reason=not_resizable_or_min_size_reached`),
     and zero-vision fast-path matching.
3. Stopword cleaning, 3-tier universal app discovery (L1 running/tray -> L2 AppIndex TTL cache -> L3 fuzzy Top-3),
   and multi-window disambiguation (`disambiguation_required` + `selection_token` + `/api/desktop_control/select_window`
   + Headless Edge Dark & Light clickable numbered window card UI with 0 console errors).

STRICT ISOLATION GUARANTEES:
- 0 real mouse moves, 0 real window resizes/focuses, 0 real app launches, 0 real StartApps/filesystem scans,
  0 WinMM hardware calls, 0 external network requests, 0 console/page errors!
"""

from __future__ import annotations

import asyncio
import http.server
import json
from pathlib import Path
import socketserver
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
import urllib.request

from aiohttp import WSMsgType, web
from PIL import Image
from playwright.sync_api import sync_playwright

sys.dont_write_bytecode = True

PROJECT_DIR = Path(__file__).resolve().parent.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from chat_backends import HTTPStatusError  # noqa: E402
from desktop_actions import (  # noqa: E402
    AppIndex,
    DESKTOP_CONTROL_VERSION,
    DesktopActionManager,
    WINDOW_ACTIONS,
    Win32DesktopExecutor,
    clean_app_or_window_query,
    compute_window_resize_rect,
    find_matching_windows,
    normalize_window_action,
    should_disambiguate_windows,
)
from gemini_live_client import GEMINI_LIVE_SYSTEM_PROMPT, build_live_tool_declarations  # noqa: E402
from gui_agent import (  # noqa: E402
    DEFAULT_PRIMARY_429_COOLDOWN_S,
    GUI_AGENT_VERSION,
    GUI_AGENT_VISION_SYSTEM_PROMPT,
    GuiAgentManager,
    _match_fast_path,
)
from mic_winmm import get_winmm_call_counts, set_winmm_blocked  # noqa: E402
from screen_frames import ScreenVisionManager  # noqa: E402
from screen_overlay import MockOverlayBackend, ScreenOverlayManager  # noqa: E402
from server import CompanionServer  # noqa: E402


def _api_get(base_url: str, path: str) -> Dict[str, Any]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(base_url + path, timeout=8) as r:
        return json.loads(r.read().decode("utf-8"))


def _api_post(base_url: str, path: str, payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        base_url + path,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with opener.open(req, timeout=10) as r:
            return int(r.status), json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(body)
        except Exception:
            parsed = {"raw": body}
        return int(exc.code), parsed


def _wait_until(pred: Callable[[], bool], timeout_s: float = 8.0, msg: str = "timeout") -> None:
    end = time.monotonic() + timeout_s
    while time.monotonic() < end:
        if pred():
            return
        time.sleep(0.02)
    raise AssertionError(msg)


class _MockBreezeHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def do_GET(self) -> None:
        if self.path == "/health":
            payload = {"status": "ok", "model_loaded": True}
        elif self.path == "/v1/voices":
            payload = {"voices": [{"voice_id": "mock_v42", "name": "Mock V42"}]}
        else:
            self.send_response(404)
            self.end_headers()
            return
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class _MockLoopbackLiveServer:
    def __init__(self) -> None:
        self.setup_messages: List[Dict[str, Any]] = []
        self.tool_responses: List[Dict[str, Any]] = []
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._ws: Optional[web.WebSocketResponse] = None
        self.ws_url: str = ""
        self._thread: Optional[threading.Thread] = None
        self._ready = threading.Event()
        self._stop_evt: Optional[asyncio.Event] = None

    def start(self) -> str:
        def _run() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._loop = loop
            self._stop_evt = asyncio.Event()
            loop.run_until_complete(self._serve())
            loop.close()

        self._thread = threading.Thread(target=_run, daemon=True)
        self._thread.start()
        assert self._ready.wait(timeout=6.0), "Mock Live server failed to start"
        return self.ws_url

    async def _ws_handler(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self._ws = ws
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                continue
            data = json.loads(msg.data)
            if "setup" in data:
                self.setup_messages.append(data["setup"])
                await ws.send_str(json.dumps({"setupComplete": {}}))
            elif "toolResponse" in data:
                fresps = data["toolResponse"].get("functionResponses") or []
                self.tool_responses.extend(fresps)
        return ws

    async def _serve(self) -> None:
        app = web.Application()
        app.router.add_get("/ws", self._ws_handler)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = int(site._server.sockets[0].getsockname()[1])
        self.ws_url = f"ws://127.0.0.1:{port}/ws"
        self._ready.set()
        assert self._stop_evt is not None
        await self._stop_evt.wait()
        await runner.cleanup()

    def push_json(self, obj: Dict[str, Any]) -> None:
        assert self._loop is not None and self._ws is not None
        fut = asyncio.run_coroutine_threadsafe(self._ws.send_str(json.dumps(obj, ensure_ascii=False)), self._loop)
        fut.result(timeout=4.0)

    def stop(self) -> None:
        if self._loop and self._stop_evt and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._stop_evt.set)
        if self._thread:
            self._thread.join(timeout=3.0)


class _MockV42ScreenEnv:
    def window_provider(self) -> List[Dict[str, Any]]:
        return [
            {
                "hwnd": 42001,
                "title": "GitHub - Google Chrome",
                "class_name": "Chrome_WidgetWin_1",
                "process_name": "chrome.exe",
                "pid": 42100,
                "rect": (100, 80, 1300, 880),
                "visible": True,
                "minimized": False,
                "cloaked": False,
            },
            {
                "hwnd": 42002,
                "title": "Docs - Google Chrome",
                "class_name": "Chrome_WidgetWin_1",
                "process_name": "chrome.exe",
                "pid": 42100,
                "rect": (160, 120, 1360, 920),
                "visible": True,
                "minimized": False,
                "cloaked": False,
            },
        ]

    def grab(self, bbox: Optional[Tuple[int, int, int, int]] = None, *, all_screens: bool = True) -> Image.Image:
        return Image.new("RGB", (640, 400), (24, 30, 42))


class _MockV42DesktopExecutor:
    """Strictly in-memory mock executor for v42 disambiguation, resize, and universal app tests."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.focused: List[Dict[str, Any]] = []
        self.window_actions: List[Dict[str, Any]] = []
        self.closed: List[Dict[str, Any]] = []
        self.opened: List[str] = []
        self.hotkeys: List[str] = []
        self.windows: List[Dict[str, Any]] = [
            {
                "hwnd": 42001,
                "title": "GitHub - Google Chrome",
                "process_name": "chrome.exe",
                "class_name": "Chrome_WidgetWin_1",
                "pid": 42100,
                "minimized": False,
                "maximized": False,
                "work_area": (0, 0, 1920, 1040),
                "rect": (200, 100, 1400, 900),
            },
            {
                "hwnd": 42002,
                "title": "Docs - Google Chrome",
                "process_name": "chrome.exe",
                "class_name": "Chrome_WidgetWin_1",
                "pid": 42100,
                "minimized": True,
                "maximized": False,
                "work_area": (0, 0, 1920, 1040),
                "rect": (240, 120, 1440, 920),
            },
            {
                "hwnd": 42003,
                "title": "微信",
                "process_name": "Weixin.exe",
                "class_name": "WeChatMainWndForPC",
                "pid": 42200,
                "minimized": False,
                "maximized": False,
                "work_area": (0, 0, 1920, 1040),
                "rect": (300, 120, 1100, 760),
            },
            {
                "hwnd": 42004,
                "title": "微信 - 登录",
                "process_name": "Weixin.exe",
                "class_name": "WeChatLoginWndForPC",
                "pid": 42200,
                "minimized": False,
                "maximized": False,
                "work_area": (0, 0, 1920, 1040),
                "rect": (760, 320, 1160, 720),
            },
            {
                "hwnd": 42005,
                "title": "无标题 - 记事本",
                "process_name": "notepad.exe",
                "class_name": "Notepad",
                "pid": 42300,
                "minimized": False,
                "maximized": False,
                "work_area": (0, 0, 1920, 1040),
                "rect": (300, 140, 1300, 840),
            },
        ]

    def open_app(self, app_name: str, *, is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "aborted"}
        with self.lock:
            self.opened.append(app_name)
        return {"ok": True, "app_name": app_name, "source": "mock_open", "shell": False}

    def list_windows(self, filter_text: str = "") -> List[Dict[str, Any]]:
        with self.lock:
            return [dict(w) for w in self.windows]

    def focus_window(self, hwnd: int, window_info: Dict[str, Any], *, is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "aborted"}
        with self.lock:
            for w in self.windows:
                if int(w["hwnd"]) == int(hwnd):
                    w["minimized"] = False
            rec = {"hwnd": int(hwnd), "title": window_info.get("title", ""), "process_name": window_info.get("process_name", "")}
            self.focused.append(rec)
        return {"ok": True, **rec, "restored": bool(window_info.get("minimized", False))}

    def window_action(
        self,
        action: str,
        hwnd: int,
        window_info: Dict[str, Any],
        *,
        is_aborted: Callable[[], bool],
        scale: Optional[float] = None,
        width_pct: Optional[float] = None,
        height_pct: Optional[float] = None,
    ) -> Dict[str, Any]:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "aborted"}
        with self.lock:
            rec = {
                "action": action,
                "hwnd": int(hwnd),
                "title": window_info.get("title", ""),
                "scale": scale,
                "width_pct": width_pct,
                "height_pct": height_pct,
            }
            self.window_actions.append(rec)
        if action in ("shrink", "enlarge", "resize"):
            wa = tuple(window_info.get("work_area") or (0, 0, 1920, 1040))
            cur = tuple(window_info.get("rect") or (300, 140, 1300, 840))
            x, y, w, h = compute_window_resize_rect(action, wa, cur, scale=scale, width_pct=width_pct, height_pct=height_pct)
            return {
                "ok": True,
                "action": action,
                "hwnd": int(hwnd),
                "title": window_info.get("title", ""),
                "resized": True,
                "reason": "ok",
                "rect": {"x": x, "y": y, "width": w, "height": h},
            }
        return {"ok": True, "action": action, "hwnd": int(hwnd), "title": window_info.get("title", "")}

    def close_window_graceful(self, hwnd: int, window_info: Dict[str, Any], *, is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "aborted"}
        with self.lock:
            self.closed.append({"hwnd": int(hwnd), "title": window_info.get("title", "")})
        return {"ok": True, "method": "WM_CLOSE", "hwnd": int(hwnd), "title": window_info.get("title", "")}

    def send_hotkey(self, canonical_keys: str, vks: Any, *, extended: bool = False, is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "aborted"}
        with self.lock:
            self.hotkeys.append(canonical_keys)
        return {"ok": True, "keys": canonical_keys}

    def open_url(self, url: str, *, is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        return {"ok": True, "url": url}

    def type_text(self, text: str, *, press_enter: bool = False, clear_first: bool = False, target_window: Optional[Dict[str, Any]] = None, is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        return {"ok": True, "chars": len(text)}

    def click_at(self, x: int, y: int, *, button: str = "left", is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        return {"ok": True, "x": x, "y": y, "button": button}


# ── Part 1: Resize Math + FakeUser32 Read-Back Verification ────────────────────


def test_window_resize_math_and_win32_readback() -> None:
    print("[1/5] Testing fine-grained window resize math, clamping & FakeUser32 read-back...")

    assert {"shrink", "enlarge", "resize"}.issubset(set(WINDOW_ACTIONS))
    assert DESKTOP_CONTROL_VERSION >= 42
    assert GUI_AGENT_VERSION >= 42
    assert normalize_window_action("缩小一点") == "shrink"
    assert normalize_window_action("变小") == "shrink"
    assert normalize_window_action("放大一点") == "enlarge"
    assert normalize_window_action("变大") == "enlarge"
    assert normalize_window_action("调整大小") == "resize"

    # Center-anchored shrink (default 0.8): 1000x700 centered at (800, 490) -> 800x560 centered at (800, 490)
    x, y, w, h = compute_window_resize_rect("shrink", (0, 0, 1920, 1040), (300, 140, 1300, 840))
    assert (w, h) == (800, 560), (x, y, w, h)
    assert abs((x + w / 2.0) - 800.0) <= 1.0 and abs((y + h / 2.0) - 490.0) <= 1.0, (x, y, w, h)

    # Center-anchored enlarge (default 1.25): 800x560 -> 1000x700
    x2, y2, w2, h2 = compute_window_resize_rect("enlarge", (0, 0, 1920, 1040), (400, 210, 1200, 770))
    assert (w2, h2) == (1000, 700), (x2, y2, w2, h2)

    # Min clamping: [max(360, work_w*0.25), work_w] x [max(260, work_h*0.25), work_h]
    # On 1920x1040, 25% is 480x260; shrinking a 400x300 window by 0.5 clamps to 480x260
    xm, ym, wm, hm = compute_window_resize_rect("shrink", (0, 0, 1920, 1040), (100, 100, 500, 400), scale=0.5)
    assert wm == 480 and hm == 260, (xm, ym, wm, hm)
    assert 0 <= xm and xm + wm <= 1920 and 0 <= ym and ym + hm <= 1040

    # Small screen 1200x800 -> max(360, 300)=360, max(260, 200)=260
    xs, ys, ws, hs = compute_window_resize_rect("shrink", (0, 0, 1200, 800), (100, 100, 500, 400), scale=0.3)
    assert ws == 360 and hs == 260, (xs, ys, ws, hs)

    # Negative multi-monitor rcWork clamping & width_pct/height_pct
    xn, yn, wn, hn = compute_window_resize_rect(
        "resize",
        (-1920, 0, 0, 1040),
        (-250, 800, -10, 1030),
        width_pct=60,
        height_pct=50,
    )
    assert wn == int(round(1920 * 0.6)) and hn == int(round(1040 * 0.5)), (xn, yn, wn, hn)
    assert -1920 <= xn and xn + wn <= 0 and 0 <= yn and yn + hn <= 1040, (xn, yn, wn, hn)

    # FakeUser32 test: (a) maximized window -> SW_RESTORE -> SetWindowPos(SWP_NOZORDER|SWP_NOACTIVATE) -> readback resized=True
    class _FakeUser32:
        def __init__(self, *, resizable: bool = True, zoomed: bool = True) -> None:
            self.resizable = resizable
            self.zoomed = zoomed
            self.iconic = False
            self.rect = [200, 100, 1400, 900]
            self.calls: List[Tuple[Any, ...]] = []

        def MonitorFromWindow(self, hwnd: int, flags: int) -> int:
            return 0x5555

        def GetMonitorInfoW(self, hmon: int, lpmi: Any) -> int:
            mi = lpmi._obj
            mi.rcMonitor.left, mi.rcMonitor.top, mi.rcMonitor.right, mi.rcMonitor.bottom = 0, 0, 1920, 1080
            mi.rcWork.left, mi.rcWork.top, mi.rcWork.right, mi.rcWork.bottom = 0, 0, 1920, 1040
            return 1

        def IsIconic(self, hwnd: int) -> int:
            return 1 if self.iconic else 0

        def IsZoomed(self, hwnd: int) -> int:
            return 1 if self.zoomed else 0

        def ShowWindow(self, hwnd: int, cmd: int) -> int:
            self.calls.append(("ShowWindow", hwnd, cmd))
            if cmd == 9:  # SW_RESTORE
                self.zoomed = False
                self.iconic = False
            return 1

        def GetWindowRect(self, hwnd: int, lprc: Any) -> int:
            rc = lprc._obj
            rc.left, rc.top, rc.right, rc.bottom = self.rect
            return 1

        def SetWindowPos(self, hwnd: int, after: int, x: int, y: int, w: int, h: int, flags: int) -> int:
            self.calls.append(("SetWindowPos", hwnd, x, y, w, h, flags))
            if self.resizable:
                self.rect = [x, y, x + w, y + h]
            return 1

    win32_exec = Win32DesktopExecutor(app_index=AppIndex(provider=lambda: []))
    fu_ok = _FakeUser32(resizable=True, zoomed=True)
    r_ok = win32_exec.window_action(
        "shrink",
        7001,
        {"title": "测试窗口", "process_name": "app.exe"},
        is_aborted=lambda: False,
        user32_api=fu_ok,
        settle_delay_s=0.0,
    )
    assert r_ok["ok"] is True and r_ok["resized"] is True and r_ok["restored_from_maximized"] is True, r_ok
    assert ("ShowWindow", 7001, 9) in fu_ok.calls
    swp_call = next(c for c in fu_ok.calls if c[0] == "SetWindowPos")
    assert swp_call[6] == (0x0004 | 0x0010), f"Expected SWP_NOZORDER|SWP_NOACTIVATE, got {swp_call}"
    assert r_ok["after_rect"]["width"] == 960 and r_ok["after_rect"]["height"] == 640, r_ok

    # (b) Non-resizable / min-size dialog -> SetWindowPos returns 1 but GetWindowRect unchanged -> resized=False
    fu_fixed = _FakeUser32(resizable=False, zoomed=False)
    r_fixed = win32_exec.window_action(
        "shrink",
        7002,
        {"title": "固定大小弹窗", "process_name": "dialog.exe"},
        is_aborted=lambda: False,
        user32_api=fu_fixed,
        settle_delay_s=0.0,
    )
    assert r_fixed["ok"] is True and r_fixed["resized"] is False, r_fixed
    assert r_fixed["reason"] == "not_resizable_or_min_size_reached", r_fixed

    # Fast-path matching for shrink/enlarge/resize/open_app/focus_window
    assert _match_fast_path("把当前窗口缩小一点") == ("window_action", {"action": "shrink", "query": ""})
    assert _match_fast_path("把记事本窗口放大一点") == ("window_action", {"action": "enlarge", "query": "记事本"})
    fp_res = _match_fast_path("把记事本窗口调整大小为 60%")
    assert fp_res == ("window_action", {"action": "resize", "query": "记事本", "width_pct": 60.0, "height_pct": 60.0}), fp_res
    assert _match_fast_path("打开微信") == ("open_app", {"app_name": "微信"})
    assert _match_fast_path("切到当前微信登录页面") == ("focus_window", {"query": "微信登录"})
    # Ensure volume commands still route to hotkey, NOT resize!
    assert _match_fast_path("声音大一点")[0] == "hotkey"
    assert "shrink|enlarge|resize" in GUI_AGENT_VISION_SYSTEM_PROMPT
    print("    PASSED: window resize math, clamping, FakeUser32 read-back & fast-path verified.")


# ── Part 2: Stopword Cleaning, 3-Tier Universal App Launch & Disambiguation ───


def test_stopword_universal_app_and_disambiguation() -> None:
    print("[2/5] Testing stopword cleaning, 3-tier L1/L2/L3 app launch & multi-window disambiguation...")

    # 1. Stopword cleaning
    p1 = clean_app_or_window_query("当前微信")
    assert p1["cleaned"] == "微信" and p1["had_stopwords"] is True, p1
    p2 = clean_app_or_window_query("当前微信登录页面")
    assert p2["cleaned"] == "微信登录" and p2["app_token"] == "微信" and p2["sub_tokens"] == ["登录"], p2
    p3 = clean_app_or_window_query("这个 Chrome 窗口")
    assert p3["cleaned"] == "Chrome", p3

    # 2. 3-tier Universal App Discovery (100% mocked, 0 OS calls!)
    provider_calls = 0

    def _mock_app_provider() -> List[Dict[str, Any]]:
        nonlocal provider_calls
        provider_calls += 1
        return [
            {"name": "剪映专业版", "kind": "exe", "target": r"D:\CustomApps\JianyingPro\JianyingPro.exe", "source": "start_apps"},
            {"name": "PotPlayer 64 bit", "kind": "exe", "target": r"D:\Tools\PotPlayer\PotPlayerMini64.exe", "source": "uninstall_registry"},
            {"name": "Windows 计算器", "kind": "uwp", "app_id": "Microsoft.WindowsCalculator_8wekyb3d8bbwe!App", "source": "start_apps_uwp"},
            {"name": "微信", "kind": "exe", "target": r"C:\CustomApps\Weixin\Weixin.exe", "source": "start_apps"},
            {"name": "网易云音乐", "kind": "shortcut", "target": r"C:\StartMenu\网易云音乐.lnk", "source": "start_menu_shortcut"},
            {"name": "酷狗音乐", "kind": "exe", "target": r"D:\Music\KuGou\KuGou.exe", "source": "start_apps"},
            {"name": "酷我音乐", "kind": "exe", "target": r"D:\Music\KuWo\KuWo.exe", "source": "start_apps"},
            # Dangerous item MUST be filtered out by AppIndex._is_entry_safe!
            {"name": "PowerShell Evil", "kind": "exe", "target": r"C:\Windows\System32\powershell.exe", "source": "start_apps"},
            {"name": "BadScript", "kind": "exe", "target": r"C:\Temp\evil.bat", "source": "start_apps"},
        ]

    app_idx = AppIndex(ttl_s=600.0, provider=_mock_app_provider)
    entries = app_idx.get_entries()
    assert not any("powershell" in e["target"].lower() or e["target"].lower().endswith(".bat") for e in entries), entries
    # TTL cache verification: second call must NOT re-invoke provider
    _ = app_idx.get_entries()
    assert provider_calls == 1, f"Expected TTL cache hit (1 call), got {provider_calls}"

    launched: List[Tuple[str, str]] = []
    focused_l1: List[int] = []
    mock_l1_windows: List[Dict[str, Any]] = [
        {"hwnd": 9001, "title": "Notion - 笔记", "process_name": "Notion.exe", "class_name": "Chrome_WidgetWin_1", "pid": 9101, "minimized": True},
    ]
    mock_tray_procs: List[Dict[str, Any]] = [
        {"pid": 9202, "process_name": "Weixin.exe", "exe_path": r"C:\CustomApps\Weixin\Weixin.exe"},
    ]

    exec_u = Win32DesktopExecutor(
        app_index=app_idx,
        window_lister=lambda _ft: list(mock_l1_windows),
        process_provider=lambda: list(mock_tray_procs),
        focus_fn=lambda hwnd, w, _ab: (focused_l1.append(hwnd) or {"ok": True, "hwnd": hwnd, "title": w["title"], "restored": True}),
        launcher_fn=lambda kind, tgt: (launched.append((kind, tgt)) or {"ok": True, "pid": 55555, "shell": False}),
    )
    dc_u = DesktopActionManager(executor=exec_u)

    # L1a: Visible/minimized running window takes priority over launching new process
    r_l1a = dc_u.desktop_open_app("打开Notion窗口")
    assert r_l1a["ok"] is True and r_l1a["source"] == "l1_running_window" and r_l1a["hwnd"] == 9001, r_l1a
    assert focused_l1 == [9001] and len(launched) == 0

    # L1b: Tray-minimized running process (Weixin.exe with NO visible window) -> activates via QueryFullProcessImageNameW path!
    r_l1b = dc_u.desktop_open_app("当前微信软件")
    assert r_l1b["ok"] is True and r_l1b["source"] == "l1_tray_process" and r_l1b["activated_from_tray"] is True, r_l1b
    assert r_l1b["resolved_path"] == r"C:\CustomApps\Weixin\Weixin.exe" and r_l1b["existing_pid"] == 9202
    assert launched[-1] == ("exe", r"C:\CustomApps\Weixin\Weixin.exe")

    # L2: Non-whitelist arbitrary app ("剪映" & UWP "计算器") discovered via AppIndex!
    r_l2_jy = dc_u.desktop_open_app("剪映")
    assert r_l2_jy["ok"] is True and r_l2_jy["source"].startswith("l2_app_index:"), r_l2_jy
    assert launched[-1] == ("exe", r"D:\CustomApps\JianyingPro\JianyingPro.exe")

    r_l2_uwp = dc_u.desktop_open_app("计算器")
    assert r_l2_uwp["ok"] is True and r_l2_uwp["kind"] == "uwp", r_l2_uwp
    assert launched[-1] == ("uwp", r"shell:AppsFolder\Microsoft.WindowsCalculator_8wekyb3d8bbwe!App")

    # Dangerous commands remain strictly blocked even with universal AppIndex!
    for bad in ("powershell", "cmd.exe", "format C:", "del a.txt", "evil.bat", "打开powershell软件"):
        r_bad = dc_u.desktop_open_app(bad)
        assert r_bad["ok"] is False and r_bad["blocked"] is True and r_bad["error_code"] == "dangerous_command_blocked", (bad, r_bad)

    # L3: Fuzzy Top-3 candidate fallback for close-but-not-exact app query
    r_l3 = dc_u.desktop_open_app("乐酷音播")
    assert r_l3["ok"] is False and r_l3["error_code"] == "app_not_found", r_l3
    assert r_l3.get("fuzzy_fallback") is True and len(r_l3.get("candidates") or []) >= 2, r_l3

    # 3. Multi-window disambiguation vs unique sub-title hit
    mock_exec = _MockV42DesktopExecutor()
    dc = DesktopActionManager(executor=mock_exec, selection_ttl_s=30.0)

    # Unique sub-title hit ("当前微信登录页面" -> matches "微信 - 登录" uniquely, NO disambiguation!)
    matches_wx = find_matching_windows(mock_exec.windows, "当前微信登录页面")
    assert len(matches_wx) >= 2 and matches_wx[0]["hwnd"] == 42004, matches_wx
    assert should_disambiguate_windows(matches_wx, "当前微信登录页面") is False
    r_wx = dc.desktop_focus_window("当前微信登录页面")
    assert r_wx["ok"] is True and r_wx["hwnd"] == 42004, r_wx

    # Ambiguous multi-window match (2 Chrome windows -> disambiguation_required, does NOT blindly switch!)
    prev_focus_cnt = len(mock_exec.focused)
    r_amb = dc.desktop_focus_window("Chrome")
    assert r_amb["ok"] is False and r_amb["status"] == "disambiguation_required", r_amb
    assert r_amb["error_code"] == "multiple_windows_matched"
    assert len(r_amb["candidates"]) == 2 and r_amb["expires_in_s"] == 30
    assert r_amb["selection_token"].startswith("ws_")
    assert len(mock_exec.focused) == prev_focus_cnt, "Must NOT blindly focus when disambiguation is required!"

    # Resolve via selection_token + window_index=2 -> focuses Docs Chrome (42002) directly!
    r_sel = dc.select_window(selection_token=r_amb["selection_token"], window_index=2)
    assert r_sel["ok"] is True and r_sel["hwnd"] == 42002 and r_sel["selection_resolved"] is True, r_sel
    # Single-use token: replay must fail cleanly
    r_replay = dc.select_window(selection_token=r_amb["selection_token"], window_index=2)
    assert r_replay["ok"] is False and r_replay["error_code"] == "invalid_or_expired_selection_token", r_replay

    # Same disambiguation works for desktop_window_action & desktop_close_window!
    r_wa_amb = dc.desktop_window_action("shrink", "Chrome")
    assert r_wa_amb["ok"] is False and r_wa_amb["status"] == "disambiguation_required", r_wa_amb
    r_wa_sel = dc.select_window(selection_token=r_wa_amb["selection_token"], window_index=1)
    assert r_wa_sel["ok"] is True and r_wa_sel["hwnd"] == 42001 and r_wa_sel["action"] == "shrink", r_wa_sel

    r_cl_amb = dc.desktop_close_window("Chrome")
    assert r_cl_amb["ok"] is False and r_cl_amb["status"] == "disambiguation_required", r_cl_amb
    # Selecting candidate #1 for close_window proceeds to high-risk confirmation token!
    r_cl_sel = dc.select_window(selection_token=r_cl_amb["selection_token"], window_index=1)
    assert r_cl_sel["requires_confirmation"] is True and r_cl_sel["confirmation_token"].startswith("dc_"), r_cl_sel

    print("    PASSED: stopword cleaning, L1/L2/L3 universal app discovery & multi-window disambiguation verified.")


# ── Part 3: fast_path Lock/Epoch Protection + 429 Cooldown Skip ───────────────


def test_fast_path_lock_epoch_and_429_cooldown() -> None:
    print("[3/5] Testing gui_agent fast_path _run_lock/epoch guard & HTTP 429 cooldown skip...")

    screen_env = _MockV42ScreenEnv()
    mock_exec = _MockV42DesktopExecutor()
    sv = ScreenVisionManager(grabber=screen_env.grab, window_provider=screen_env.window_provider)
    ov = ScreenOverlayManager(backend=MockOverlayBackend())
    dc = DesktopActionManager(executor=mock_exec, overlay_manager=ov)

    # 1. fast_path lock & epoch protection:
    # Start a blocking visual loop in thread 1, queue a fast_path in thread 2, fire emergency_stop()!
    # Thread 2 MUST NOT bypass _run_lock, MUST return emergency_stopped, and MUST NOT clear dc._abort_flag!
    loop_entered = threading.Event()
    loop_release = threading.Event()

    def _blocking_vision(**kwargs: Any) -> Dict[str, Any]:
        loop_entered.set()
        loop_release.wait(timeout=4.0)
        return {"status": "done", "thought": "done", "steps": [], "message": "ok"}

    ga = GuiAgentManager(
        desktop_actions=dc,
        screen_vision=sv,
        screen_overlay=ov,
        vision_caller=_blocking_vision,
        allow_external=False,
        enable_fast_path=True,
    )

    res_t1: Dict[str, Any] = {}
    res_t2: Dict[str, Any] = {}

    def _t1() -> None:
        res_t1.update(ga.run_goal("在屏幕上观察并分析窗口布局"))

    def _t2() -> None:
        res_t2.update(ga.run_goal("下一首"))

    t1 = threading.Thread(target=_t1, daemon=True)
    t1.start()
    assert loop_entered.wait(timeout=3.0), "Visual loop never entered"
    assert ga.active is True

    t2 = threading.Thread(target=_t2, daemon=True)
    t2.start()
    time.sleep(0.08)
    # fast_path MUST be blocked on _run_lock while visual loop holds it!
    assert len(mock_exec.hotkeys) == 0, f"fast_path bypassed _run_lock! {mock_exec.hotkeys}"

    # Fire emergency_stop() on both while t2 is waiting on _run_lock
    ga.emergency_stop(reason="test_epoch_guard")
    dc.emergency_stop(reason="test_epoch_guard")
    loop_release.set()
    t1.join(timeout=4.0)
    t2.join(timeout=4.0)

    assert res_t1.get("status") == "emergency_stopped", res_t1
    assert res_t2.get("status") == "emergency_stopped" and res_t2.get("aborted") is True, res_t2
    assert len(mock_exec.hotkeys) == 0, "Aborted queued fast_path must never execute hotkey!"
    assert dc.is_emergency_stopped is True, "Aborted fast_path must NEVER clear desktop_actions._abort_flag!"

    # 2. HTTP 429 cooldown skip:
    dc.clear_emergency_stop()
    called_models: List[str] = []
    primary_should_429 = True

    def _cooldown_vision(**kwargs: Any) -> Dict[str, Any]:
        m = kwargs["model"]
        called_models.append(m)
        if m == "gemini-3-flash-preview" and primary_should_429:
            raise HTTPStatusError(429, "Quota exceeded RESOURCE_EXHAUSTED")
        return {"status": "done", "thought": f"handled by {m}", "steps": [], "message": f"完成({m})"}

    ga_cd = GuiAgentManager(
        desktop_actions=dc,
        screen_vision=sv,
        screen_overlay=ov,
        vision_caller=_cooldown_vision,
        allow_external=False,
        enable_fast_path=False,
        primary_429_cooldown_s=0.35,
    )
    assert DEFAULT_PRIMARY_429_COOLDOWN_S == 600.0

    # Run 1: hits primary -> 429 -> fails over to fallback -> arms cooldown
    r1 = ga_cd.run_goal("第一次触发 429")
    assert r1["ok"] is True and r1["model_used"] == "gemini-3.5-flash-lite", r1
    assert called_models == ["gemini-3-flash-preview", "gemini-3.5-flash-lite"], called_models
    snap1 = ga_cd.snapshot()
    assert snap1["primary_cooldown_active"] is True and snap1["primary_cooldown_remaining_s"] > 0, snap1
    assert snap1["stats"]["primary_429_hits"] == 1 and snap1["stats"]["cooldown_skips"] == 0, snap1

    # Run 2 (within cooldown): MUST skip primary completely and call fallback directly!
    called_models.clear()
    r2 = ga_cd.run_goal("冷却期内第二次调用")
    assert r2["ok"] is True and r2["model_used"] == "gemini-3.5-flash-lite", r2
    assert called_models == ["gemini-3.5-flash-lite"], f"Primary should be skipped in cooldown! got {called_models}"
    snap2 = ga_cd.snapshot()
    assert snap2["stats"]["cooldown_skips"] == 1, snap2

    # Wait for short test cooldown to expire -> Run 3 retries primary again!
    time.sleep(0.42)
    primary_should_429 = False
    called_models.clear()
    r3 = ga_cd.run_goal("冷却期结束后恢复主模型")
    assert r3["ok"] is True and r3["model_used"] == "gemini-3-flash-preview", r3
    assert called_models == ["gemini-3-flash-preview"], called_models
    assert ga_cd.snapshot()["primary_cooldown_active"] is False

    print("    PASSED: fast_path _run_lock/epoch guard & HTTP 429 cooldown skip verified.")


# ── Part 4 & 5: Bridge Conflict Governance + Live E2E + Dark/Light UI Card ────


def test_bridge_conflict_and_e2e_dark_light_ui() -> None:
    print("[4/5] Testing foreground gate, live_interrupted/cancel stop, bg coordination & E2E Dark/Light UI...")

    set_winmm_blocked(True)
    mock_breeze = socketserver.TCPServer(("127.0.0.1", 0), _MockBreezeHandler)
    breeze_port = mock_breeze.server_address[1]
    threading.Thread(target=mock_breeze.serve_forever, daemon=True).start()

    mock_live = _MockLoopbackLiveServer()
    mock_live.start()

    screen_env = _MockV42ScreenEnv()
    mock_desktop = _MockV42DesktopExecutor()
    mock_overlay = MockOverlayBackend()
    orca_switches: List[Dict[str, Any]] = []

    vision_block_evt = threading.Event()
    vision_entered_evt = threading.Event()
    vision_mode = {"kind": "ok"}

    def _bridge_vision_caller(**kwargs: Any) -> Dict[str, Any]:
        if vision_mode["kind"] == "block_for_cancel":
            vision_entered_evt.set()
            vision_block_evt.wait(timeout=4.0)
            return {"status": "done", "thought": "late", "steps": [], "message": "late"}
        if vision_mode["kind"] == "http_429" and kwargs["model"] == "gemini-3-flash-preview":
            raise HTTPStatusError(429, "Quota 429")
        return {"status": "done", "thought": "ok", "steps": [], "message": "视觉任务完成"}

    with tempfile.TemporaryDirectory(prefix="parasite-v42-") as td:
        tmp = Path(td)
        presets_path = tmp / "presets.json"
        presets_path.write_text(
            json.dumps(
                {
                    "active_id": "p42",
                    "presets": [{"id": "p42", "name": "Mock V42", "voice_id": "mock_v42", "instruction": "Clear.", "cfg_scale": 1.0, "seed": 42}],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        srv = CompanionServer(
            project_dir=PROJECT_DIR,
            port=0,
            enable_test_hooks=True,
            skip_asr_warm=True,
            skip_smart_turn_warm=True,
            fake_mic=True,
            breeze_base_url=f"http://127.0.0.1:{breeze_port}",
            presets_path=presets_path,
            policy_path=tmp / "policy.json",
            chat_config_path=tmp / "chat.json",
            orca_target_config_path=tmp / "orca-target.json",
            auto_discover_orca_targets=False,
            async_prefetch_orca_targets=False,
            allow_filler_warm=False,
            filler_cache_dir=tmp / "filler",
            filler_config_path=tmp / "filler.json",
            vad_config_path=tmp / "vad.json",
            hotwords_config_path=tmp / "hotwords.json",
            dual_brain_config_path=tmp / "dual-brain.json",
            voice_engine_config_path=tmp / "voice-engine.json",
            desktop_control_config_path=tmp / "desktop-control.json",
            desktop_executor=mock_desktop,
            screen_vision_config_path=tmp / "screen-vision.json",
            screen_grabber=screen_env.grab,
            screen_window_provider=screen_env.window_provider,
            screen_overlay_backend=mock_overlay,
            gui_vision_caller=_bridge_vision_caller,
            focus_prefs_path=tmp / "focus.json",
            audio_purifier_config_path=tmp / "audio-purifier.json",
            owner_voiceprint_path=tmp / "owner-vp.json",
            on_switch_to_orca=lambda plan: (orca_switches.append(dict(plan)) or {"ok": True, "switched": True}),
        )

        srv_loop = asyncio.new_event_loop()
        started = threading.Event()
        srv_stop = threading.Event()

        def _run_srv_thread() -> None:
            asyncio.set_event_loop(srv_loop)

            async def _main() -> None:
                runner = await srv.start()
                started.set()
                while not srv_stop.is_set():
                    await asyncio.sleep(0.03)
                await runner.cleanup()

            srv_loop.run_until_complete(_main())
            srv_loop.close()

        srv_thread = threading.Thread(target=_run_srv_thread, daemon=True)
        srv_thread.start()
        assert started.wait(timeout=8.0), "CompanionServer failed to start"
        base_url = f"http://127.0.0.1:{srv.actual_port}"

        try:
            # 1. Verify /api/status backend_version == 42 & prompt has disambiguation guidance
            st = _api_get(base_url, "/api/status")
            assert st["backend_version"] == 42, st.get("backend_version")
            assert "disambiguation_required" in GEMINI_LIVE_SYSTEM_PROMPT
            decls = {d["name"]: d for d in build_live_tool_declarations()}
            assert "selection_token" in decls["operate_desktop"]["parameters"]["properties"]

            # 2. Foreground protection gate blocks _handle_deliverable_auto_switch while gui_agent / desktop_act / running_tool active!
            br = srv.bridge
            br._allow_real_window_switch = True
            sample_deliv = {"has_deliverable": True, "primary_kind": "code", "summary_label": "代码片段", "kinds": ["code"]}
            gen_now = br.epoch.value

            # (a) gui_agent.active == True
            br.gui_agent._set_active_state(True, goal="正在前台点按钮", round_idx=1, model="gemini-3-flash-preview")
            try:
                h_res1 = br._handle_deliverable_auto_switch(gen_now, sample_deliv, switch_reason="bg_code")
                assert h_res1["switched"] is False and h_res1["suppressed_by_fg_op"] is True and h_res1["deferred"] is True, h_res1
                assert h_res1["reason"] == "gui_agent_active", h_res1
                assert len(orca_switches) == 0
            finally:
                br.gui_agent._set_active_state(False)

            # (b) desktop_actions.desktop_act_active == True
            with br.desktop_actions._state_lock:
                br.desktop_actions._desktop_act_active = True
            try:
                h_res2 = br._handle_deliverable_auto_switch(gen_now, sample_deliv, switch_reason="bg_code")
                assert h_res2["switched"] is False and h_res2["suppressed_by_fg_op"] is True, h_res2
                assert h_res2["reason"] == "desktop_act_active", h_res2
                assert len(orca_switches) == 0
            finally:
                with br.desktop_actions._state_lock:
                    br.desktop_actions._desktop_act_active = False

            # (c) desktop_actions._running_tool non-empty
            with br.desktop_actions._state_lock:
                br.desktop_actions._running_tool = "desktop_click"
            try:
                h_res3 = br._handle_deliverable_auto_switch(gen_now, sample_deliv, switch_reason="bg_code")
                assert h_res3["switched"] is False and h_res3["suppressed_by_fg_op"] is True, h_res3
                assert h_res3["reason"] == "desktop_tool_running:desktop_click", h_res3
                assert len(orca_switches) == 0
            finally:
                with br.desktop_actions._state_lock:
                    br.desktop_actions._running_tool = ""

            handoff_snap = br._window_handoff_snapshot()
            assert handoff_snap["fg_op_suppressed_switch_count"] == 3, handoff_snap
            assert handoff_snap["deferred_deliverable_count"] == 3, handoff_snap

            # (d) Once foreground is idle -> auto-switch proceeds normally!
            h_res4 = br._handle_deliverable_auto_switch(gen_now, sample_deliv, switch_reason="bg_code_idle")
            assert h_res4["switched"] is True and len(orca_switches) == 1, (h_res4, orca_switches)

            # 3. Foreground/background desktop coordination waits until gui_agent.active becomes False!
            br.gui_agent._set_active_state(True, goal="前台操控中", round_idx=1, model="gemini-3-flash-preview")
            coord_result: Dict[str, Any] = {}

            def _bg_waiter() -> None:
                coord_result.update(br._wait_for_foreground_gui_idle(max_wait_s=2.0, reason="unit_coord"))

            wt = threading.Thread(target=_bg_waiter, daemon=True)
            wt.start()
            time.sleep(0.12)
            assert wt.is_alive(), "Background desktop coordinator should wait while gui_agent.active is True"
            br.gui_agent._set_active_state(False)
            wt.join(timeout=2.0)
            assert coord_result.get("waited") is True and coord_result.get("timed_out") is False, coord_result
            assert coord_result.get("waited_ms", 0) >= 80.0, coord_result

            # 4. Connect Mock Gemini Live -> test live_interrupted & tool_call_cancelled stop gui_agent synchronously!
            code_ve, res_ve = _api_post(
                base_url,
                "/api/voice_engine",
                {"voice_engine_mode": "gemini_live", "ws_url": mock_live.ws_url, "auto_connect": True},
            )
            assert code_ve == 200 and res_ve["ok"] is True and res_ve["gemini_live"]["connected"] is True, res_ve

            for trigger_name in ("live_interrupted", "tool_call_cancelled"):
                vision_mode["kind"] = "block_for_cancel"
                vision_entered_evt.clear()
                vision_block_evt.clear()
                ga_epoch_before = br.gui_agent._abort_epoch
                dc_epoch_before = br.desktop_actions.snapshot()["abort_epoch"]
                run_out: Dict[str, Any] = {}

                th_run = threading.Thread(
                    target=lambda: run_out.update(br.gui_agent.run_goal("执行复杂屏幕分析任务")),
                    daemon=True,
                )
                th_run.start()
                assert vision_entered_evt.wait(timeout=3.0), f"Vision caller did not start for {trigger_name}"

                if trigger_name == "live_interrupted":
                    br._on_live_interrupted()
                else:
                    br._on_live_tool_call_cancellation(["call-cancel-1"])

                assert br.gui_agent._abort_epoch > ga_epoch_before, f"{trigger_name} did not stop gui_agent!"
                assert br.desktop_actions.snapshot()["abort_epoch"] > dc_epoch_before, f"{trigger_name} did not stop desktop_actions!"
                vision_block_evt.set()
                th_run.join(timeout=3.0)
                assert run_out.get("status") == "emergency_stopped", (trigger_name, run_out)
                br.desktop_actions.clear_emergency_stop()

            # 5. Trigger primary HTTP 429 cooldown and verify exposure on GET /api/desktop_control!
            vision_mode["kind"] = "http_429"
            r_429 = br.gui_agent.run_goal("检测 429 冷却暴露")
            assert r_429["ok"] is True and r_429["model_used"] == "gemini-3.5-flash-lite", r_429
            dc_api = _api_get(base_url, "/api/desktop_control")
            assert dc_api["primary_cooldown"]["active"] is True, dc_api["primary_cooldown"]
            assert dc_api["primary_cooldown"]["primary_429_hits"] >= 1, dc_api["primary_cooldown"]
            assert dc_api["gui_agent"]["primary_cooldown_active"] is True, dc_api["gui_agent"]

            # 6. Headless Edge Playwright UI Verification (Dark & Light themes + Clickable Multi-Window Disambiguation Card)
            print("[5/5] Verifying Headless Edge Dark & Light multi-window disambiguation card UI...")
            console_errors: List[str] = []
            page_errors: List[str] = []

            with sync_playwright() as p:
                browser = p.chromium.launch(
                    channel="msedge",
                    headless=True,
                    args=["--autoplay-policy=no-user-gesture-required"],
                )
                context = browser.new_context(viewport={"width": 1180, "height": 720})
                page = context.new_page()
                page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
                page.on("pageerror", lambda e: page_errors.append(str(e)))

                page.goto(base_url, wait_until="networkidle")
                try:
                    page.wait_for_function("() => (window.__ORCA_VOICE_DEBUG__?.getSnapshot().backendVersion || 0) === 42", timeout=10000)
                except Exception:
                    dbg = page.evaluate("() => ({hasDbg: Boolean(window.__ORCA_VOICE_DEBUG__), snap: window.__ORCA_VOICE_DEBUG__?.getSnapshot?.() || null})")
                    raise AssertionError(f"backendVersion did not reach 42: dbg={dbg}, console_errors={console_errors}, page_errors={page_errors}")

                # Trigger multi-window disambiguation via Gemini Live toolCall: operate_desktop("切到 Chrome")
                mock_live.push_json(
                    {
                        "toolCall": {
                            "functionCalls": [
                                {"id": "call-disambig-1", "name": "operate_desktop", "args": {"goal": "切到 Chrome"}}
                            ]
                        }
                    }
                )
                _wait_until(
                    lambda: any(r.get("id") == "call-disambig-1" for r in mock_live.tool_responses),
                    msg="disambiguation toolResponse missing",
                )
                resp_dis = next(r for r in mock_live.tool_responses if r.get("id") == "call-disambig-1")
                assert resp_dis["response"]["status"] == "disambiguation_required", resp_dis
                assert resp_dis["response"]["error_code"] == "multiple_windows_matched", resp_dis
                assert len(resp_dis["response"]["candidates"]) == 2, resp_dis

                # Card MUST appear automatically in Dark theme with 2 numbered clickable candidates
                page.wait_for_selector("#window-disambig-card:not([hidden])")
                dark_card = page.evaluate(
                    """() => {
                        const card = document.getElementById('window-disambig-card');
                        const items = Array.from(document.querySelectorAll('#window-disambig-list .disambig-item'));
                        const r = card.getBoundingClientRect();
                        const cs = getComputedStyle(card);
                        return {
                            theme: document.documentElement.dataset.theme,
                            visible: r.width > 180 && r.height > 60,
                            count: items.length,
                            firstIdx: items[0]?.querySelector('.disambig-idx')?.textContent?.trim(),
                            firstTitle: items[0]?.querySelector('.disambig-title')?.textContent?.trim(),
                            secondTitle: items[1]?.querySelector('.disambig-title')?.textContent?.trim(),
                            bg: cs.backgroundColor,
                        };
                    }"""
                )
                assert dark_card["theme"] == "dark" and dark_card["visible"] is True, dark_card
                assert dark_card["count"] == 2 and dark_card["firstIdx"] == "1", dark_card
                assert "GitHub" in dark_card["firstTitle"] and "Docs" in dark_card["secondTitle"], dark_card

                # Switch to Light theme and verify card contrast & layout cleanly update
                page.click("#btn-theme-toggle")
                page.wait_for_function("() => document.documentElement.dataset.theme === 'light'")
                light_card = page.evaluate(
                    """() => {
                        const card = document.getElementById('window-disambig-card');
                        const r = card.getBoundingClientRect();
                        const cs = getComputedStyle(card);
                        const idxCs = getComputedStyle(document.querySelector('#window-disambig-list .disambig-idx'));
                        return {
                            theme: document.documentElement.dataset.theme,
                            visible: r.width > 180 && r.height > 60,
                            bg: cs.backgroundColor,
                            idxBg: idxCs.backgroundColor,
                        };
                    }"""
                )
                assert light_card["theme"] == "light" and light_card["visible"] is True, light_card
                assert light_card["bg"] != dark_card["bg"], f"Light theme card bg did not adapt: {light_card} vs {dark_card}"

                # Click candidate #2 ("Docs - Google Chrome") -> calls /api/desktop_control/select_window -> focuses & closes card!
                page.click('#window-disambig-list .disambig-item[data-window-index="2"]')
                page.wait_for_selector("#window-disambig-card", state="hidden")
                _wait_until(
                    lambda: any(f["hwnd"] == 42002 for f in mock_desktop.focused),
                    msg="Clicking candidate #2 did not focus hwnd 42002",
                )
                dbg_after = page.evaluate("() => window.__ORCA_VOICE_DEBUG__.getSnapshot()")
                assert dbg_after["windowDisambiguationVisible"] is False, dbg_after

                browser.close()

            assert console_errors == [], f"Console errors detected: {console_errors}"
            assert page_errors == [], f"Page errors detected: {page_errors}"
        finally:
            srv.bridge.shutdown()
            srv_stop.set()
            srv_thread.join(timeout=5.0)
            mock_live.stop()
            mock_breeze.shutdown()
            mock_breeze.server_close()

    winmm_counts = get_winmm_call_counts()
    assert sum(winmm_counts.values()) == 0, f"WinMM hardware calls detected: {winmm_counts}"
    print("    PASSED: conflict governance, live_interrupted/cancel stop, 429 cooldown & Dark/Light disambiguation UI verified (0 console errors, 0 WinMM).")


def main() -> None:
    test_window_resize_math_and_win32_readback()
    test_stopword_universal_app_and_disambiguation()
    test_fast_path_lock_epoch_and_429_cooldown()
    test_bridge_conflict_and_e2e_dark_light_ui()
    print(
        "\nE2E test passed: v42 backend_version=42, foreground/background conflict governance, "
        "429 cooldown skip, shrink/enlarge/resize math & read-back, stopword cleaning, "
        "L1/L2/L3 universal app launch, multi-window disambiguation + Dark/Light UI card (0 WinMM, 0 console errors)!"
    )


if __name__ == "__main__":
    main()
