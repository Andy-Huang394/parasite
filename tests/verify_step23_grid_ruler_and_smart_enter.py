"""Isolated unit + Gemini Live E2E + Playwright regression suite for parasite v38 (backend_version=38):
- 0-1000 visual coordinate grid ruler (`screen_frames.py`: grid_overlay=True default for look_at_screen,
  OFF for continuous_watch; strictly drawn on outgoing RAM JPEG copy AFTER 64x36 dedupe & _last_frame_image
  clean cache so pre-click patch comparison is never contaminated)
- Smart `press_enter=True` risk grading (`desktop_actions.py`: low-risk pass-through on QQMusic.exe /
  CloudMusic / Chrome·Edge search / Explorer / VS Code / Notepad vs strict 30s confirmation_token on
  Weixin.exe / WeChat / QQ.exe / TIM / Feishu / DingTalk / Mail / payment titles; exact separation of
  qq.exe vs qqmusic.exe)
- `clear_first=True` in `desktop_type_text` and `desktop_act` (`Ctrl+A` then `Ctrl+V`, plus optional Enter)
- Transient 0.45s click-through red click marker feedback (`screen_overlay.flash_click_marker`) after
  successful `desktop_click` and `desktop_act` click steps
- Updated Gemini Live tool declarations (`clear_first`), system prompt guidance, and `backend_version=38`

STRICT ISOLATION:
- Zero WinMM calls, zero real mouse/keyboard/clipboard actions, zero real screen grabs,
  zero real Win32 overlay windows, zero external network traffic, zero console errors.
"""

from __future__ import annotations

import asyncio
import base64
from http.server import BaseHTTPRequestHandler
import io
import json
from pathlib import Path
import socketserver
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
import urllib.request

import aiohttp
from aiohttp import web
import numpy as np
from PIL import Image
from playwright.sync_api import sync_playwright

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.dont_write_bytecode = True
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from desktop_actions import (  # noqa: E402
    DESKTOP_CONTROL_VERSION,
    DesktopActionManager,
    Win32DesktopExecutor,
    build_desktop_tool_declarations,
    classify_enter_risk,
)
from gemini_live_client import (  # noqa: E402
    GEMINI_LIVE_SYSTEM_PROMPT,
    build_live_tool_declarations,
)
from mic_winmm import get_winmm_call_counts  # noqa: E402
from screen_frames import (  # noqa: E402
    SCREEN_VISION_VERSION,
    ScreenVisionManager,
    draw_coordinate_grid_overlay,
)
from screen_overlay import (  # noqa: E402
    DEFAULT_CLICK_MARKER_DURATION_S,
    SCREEN_OVERLAY_VERSION,
    MockOverlayBackend,
    ScreenOverlayManager,
    render_annotations_rgba,
)
from server import CompanionServer  # noqa: E402


# ── Helpers & Isolated Mocks ───────────────────────────────────────────────────


def _api_get(base_url: str, path: str) -> Dict[str, Any]:
    with urllib.request.urlopen(base_url + path, timeout=8) as r:
        return json.loads(r.read().decode("utf-8"))


def _api_post(base_url: str, path: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        base_url + path,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=8) as r:
        return json.loads(r.read().decode("utf-8"))


def _wait_until(pred: Callable[[], bool], timeout_s: float = 8.0, msg: str = "timeout") -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if pred():
            return
        time.sleep(0.02)
    raise AssertionError(msg)


class _MockBreezeHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def do_GET(self) -> None:
        if self.path.startswith("/health"):
            body = json.dumps({"status": "ok"}).encode("utf-8")
        elif self.path.startswith("/v1/voices"):
            body = json.dumps({"voices": [{"id": "mock_v38", "name": "Mock V38"}]}).encode("utf-8")
        else:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class MockV38ScreenEnv:
    """In-memory mock screen environment (ZERO real screenshots)."""

    def __init__(self, width: int = 1200, height: int = 800, origin: Tuple[int, int] = (200, 100)) -> None:
        self.width = width
        self.height = height
        self.origin = origin
        self.base_color = (24, 34, 52)
        self.grab_count = 0
        self.qqmusic_win = {
            "hwnd": 48001,
            "title": "QQ音乐 - 发现音乐",
            "process_name": "QQMusic.exe",
            "class_name": "TXGuiFoundation",
            "pid": 52001,
            "rect": (origin[0], origin[1], origin[0] + width, origin[1] + height),
            "visible": True,
            "minimized": False,
            "cloaked": False,
        }

    def window_provider(self) -> List[Dict[str, Any]]:
        return [dict(self.qqmusic_win)]

    def make_clean_image(self) -> Image.Image:
        return Image.new("RGB", (self.width, self.height), self.base_color)

    def grab(self, bbox: Optional[Tuple[int, int, int, int]] = None, *, all_screens: bool = True) -> Image.Image:
        self.grab_count += 1
        if bbox is not None:
            l, t, r, b = (int(bbox[0]), int(bbox[1]), int(bbox[2]), int(bbox[3]))
            w = max(16, r - l)
            h = max(16, b - t)
            return Image.new("RGB", (w, h), self.base_color)
        return self.make_clean_image()


class MockV38DesktopExecutor:
    """Strictly in-memory mock desktop executor recording click, clear_first, and press_enter events."""

    def __init__(self, origin: Tuple[int, int] = (200, 100), width: int = 1200, height: int = 800) -> None:
        self.lock = threading.Lock()
        self.cursor_pos: Tuple[int, int] = (50, 60)
        self.clicks: List[Dict[str, Any]] = []
        self.typed: List[Dict[str, Any]] = []
        self.hotkeys: List[str] = []
        self.windows: List[Dict[str, Any]] = [
            {
                "hwnd": 48001,
                "title": "QQ音乐 - 发现音乐",
                "process_name": "QQMusic.exe",
                "class_name": "TXGuiFoundation",
                "pid": 52001,
                "rect": (origin[0], origin[1], origin[0] + width, origin[1] + height),
                "visible": True,
                "minimized": False,
            },
            {
                "hwnd": 48002,
                "title": "微信",
                "process_name": "Weixin.exe",
                "class_name": "WeChatMainWndForPC",
                "pid": 52002,
                "rect": (100, 100, 1000, 760),
                "visible": True,
                "minimized": False,
            },
            {
                "hwnd": 48003,
                "title": "QQ",
                "process_name": "QQ.exe",
                "class_name": "Chrome_WidgetWin_1",
                "pid": 52003,
                "rect": (120, 120, 1020, 780),
                "visible": True,
                "minimized": False,
            },
            {
                "hwnd": 48004,
                "title": "网易云音乐",
                "process_name": "cloudmusic.exe",
                "class_name": "OrpheusBrowserHost",
                "pid": 52004,
                "rect": (140, 140, 1140, 800),
                "visible": True,
                "minimized": False,
            },
            {
                "hwnd": 48005,
                "title": "周杰伦 晴天 - Google 搜索 - Google Chrome",
                "process_name": "chrome.exe",
                "class_name": "Chrome_WidgetWin_1",
                "pid": 52005,
                "rect": (160, 120, 1360, 900),
                "visible": True,
                "minimized": False,
            },
            {
                "hwnd": 48006,
                "title": "订单结算 - 收银台付款 - Microsoft Edge",
                "process_name": "msedge.exe",
                "class_name": "Chrome_WidgetWin_1",
                "pid": 52006,
                "rect": (160, 120, 1360, 900),
                "visible": True,
                "minimized": False,
            },
        ]
        self.foreground_window: Dict[str, Any] = dict(self.windows[0])

    def set_foreground_window(self, win: Dict[str, Any]) -> None:
        with self.lock:
            self.foreground_window = dict(win)

    def get_foreground_window(self, *, self_pid: Optional[int] = None) -> Optional[Dict[str, Any]]:
        with self.lock:
            return dict(self.foreground_window)

    def get_top_business_window(self, *, self_pid: Optional[int] = None) -> Optional[Dict[str, Any]]:
        return self.get_foreground_window(self_pid=self_pid)

    def get_screen_rect(self) -> Tuple[int, int, int, int]:
        return (0, 0, 2560, 1440)

    def get_cursor_pos(self) -> Tuple[int, int]:
        with self.lock:
            return self.cursor_pos

    def set_cursor_pos(self, x: int, y: int) -> bool:
        with self.lock:
            self.cursor_pos = (int(x), int(y))
        return True

    def list_windows(self, filter_text: str = "") -> List[Dict[str, Any]]:
        with self.lock:
            return [dict(w) for w in self.windows]

    def window_at_point(self, x: int, y: int) -> Optional[Dict[str, Any]]:
        with self.lock:
            return dict(self.foreground_window)

    def open_app(self, app_name: str, *, is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        return {"ok": True, "app_name": app_name}

    def focus_window(self, hwnd: int, window_info: Dict[str, Any], *, is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        self.set_foreground_window(window_info)
        return {"ok": True, "hwnd": hwnd, "title": window_info.get("title", "")}

    def window_action(
        self,
        action: str,
        hwnd: int,
        window_info: Dict[str, Any],
        *,
        is_aborted: Callable[[], bool],
    ) -> Dict[str, Any]:
        return {"ok": True, "action": action, "hwnd": hwnd}

    def open_url(self, url: str, *, is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        return {"ok": True, "url": url}

    def type_text(
        self,
        text: str,
        *,
        press_enter: bool = False,
        clear_first: bool = False,
        target_window: Optional[Dict[str, Any]] = None,
        is_aborted: Callable[[], bool],
    ) -> Dict[str, Any]:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "aborted"}
        rec = {
            "text": text,
            "press_enter": bool(press_enter),
            "clear_first": bool(clear_first),
            "target_window": target_window.get("title", "") if isinstance(target_window, dict) else self.foreground_window.get("title", ""),
        }
        with self.lock:
            self.typed.append(rec)
        return {
            "ok": True,
            "chars": len(text),
            "clear_first": bool(clear_first),
            "press_enter": bool(press_enter),
            "clipboard_restored": True,
        }

    def close_window_graceful(
        self,
        hwnd: int,
        window_info: Dict[str, Any],
        *,
        is_aborted: Callable[[], bool],
    ) -> Dict[str, Any]:
        return {"ok": True, "hwnd": hwnd, "method": "WM_CLOSE"}

    def click_at(self, x: int, y: int, *, button: str = "left", is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "aborted"}
        with self.lock:
            self.cursor_pos = (int(x), int(y))
            self.clicks.append({"x": int(x), "y": int(y), "button": button})
        return {"ok": True, "x": int(x), "y": int(y), "button": button}

    def send_hotkey(
        self,
        canonical_keys: str,
        vks: Sequence[int],
        *,
        extended: bool = False,
        is_aborted: Callable[[], bool],
    ) -> Dict[str, Any]:
        with self.lock:
            self.hotkeys.append(canonical_keys)
        return {"ok": True, "keys": canonical_keys}


class MockBidiLiveV38Server:
    """Loopback WebSocket server mimicking Gemini Live BidiGenerateContent."""

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        self.ready_evt = threading.Event()
        self.stop_evt = threading.Event()
        self.port = 0
        self.ws_url = ""
        self._lock = threading.Lock()
        self.setup_messages: List[Dict[str, Any]] = []
        self.image_frames: List[bytes] = []
        self.tool_responses: List[Dict[str, Any]] = []
        self._active_ws: Optional[web.WebSocketResponse] = None
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        def _run() -> None:
            asyncio.set_event_loop(self.loop)
            self.loop.run_until_complete(self._serve())
            self.loop.close()

        self._thread = threading.Thread(target=_run, name="mock-bidi-v38", daemon=True)
        self._thread.start()
        assert self.ready_evt.wait(timeout=6.0), "MockBidiLiveV38Server failed to start"

    async def _serve(self) -> None:
        app = web.Application()
        app.router.add_get("/ws", self._handle_ws)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        self.port = int(site._server.sockets[0].getsockname()[1])
        self.ws_url = f"ws://127.0.0.1:{self.port}/ws"
        self.ready_evt.set()
        while not self.stop_evt.is_set():
            await asyncio.sleep(0.02)
        await runner.cleanup()

    async def _handle_ws(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(max_msg_size=16 * 1024 * 1024)
        await ws.prepare(request)
        with self._lock:
            self._active_ws = ws
        try:
            async for msg in ws:
                if msg.type != aiohttp.WSMsgType.TEXT:
                    continue
                data = json.loads(msg.data)
                if "setup" in data:
                    with self._lock:
                        self.setup_messages.append(data["setup"])
                    await ws.send_str(json.dumps({"setupComplete": {}}))
                elif "realtimeInput" in data:
                    ri = data["realtimeInput"]
                    vid = ri.get("video")
                    if isinstance(vid, dict) and vid.get("data"):
                        raw_jpg = base64.b64decode(vid["data"])
                        with self._lock:
                            self.image_frames.append(raw_jpg)
                elif "toolResponse" in data:
                    resps = data["toolResponse"].get("functionResponses") or []
                    with self._lock:
                        self.tool_responses.extend(resps)
        finally:
            with self._lock:
                if self._active_ws is ws:
                    self._active_ws = None
        return ws

    def send_tool_call(self, call_id: str, name: str, args: Dict[str, Any]) -> None:
        with self._lock:
            ws = self._active_ws
        assert ws is not None and not ws.closed
        payload = json.dumps({"toolCall": {"functionCalls": [{"id": call_id, "name": name, "args": args}]}}, ensure_ascii=False)
        asyncio.run_coroutine_threadsafe(ws.send_str(payload), self.loop).result(timeout=4.0)

    def get_tool_response(self, call_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            for r in self.tool_responses:
                if r.get("id") == call_id:
                    return dict(r)
        return None

    def stop(self) -> None:
        self.stop_evt.set()
        if self._thread is not None:
            self._thread.join(timeout=4.0)


# ── Unit Tests ─────────────────────────────────────────────────────────────────


def run_unit_tests() -> None:
    print("[1/3] Running v38 isolated unit tests (0-1000 grid ruler, smart press_enter, clear_first, 0.45s click marker)...")

    # 1. Version constants, tool declarations, and system prompt checks
    assert SCREEN_VISION_VERSION == 38, SCREEN_VISION_VERSION
    assert DESKTOP_CONTROL_VERSION == 38, DESKTOP_CONTROL_VERSION
    assert SCREEN_OVERLAY_VERSION == 38, SCREEN_OVERLAY_VERSION

    desktop_decls = {d["name"]: d for d in build_desktop_tool_declarations()}
    assert "clear_first" in desktop_decls["desktop_type_text"]["parameters"]["properties"], desktop_decls["desktop_type_text"]
    assert desktop_decls["desktop_type_text"]["parameters"]["properties"]["clear_first"]["type"] == "BOOLEAN"
    act_step_props = desktop_decls["desktop_act"]["parameters"]["properties"]["steps"]["items"]["properties"]
    assert "clear_first" in act_step_props and act_step_props["clear_first"]["type"] == "BOOLEAN", act_step_props

    live_decls = build_live_tool_declarations()
    assert len(live_decls) == 15, [d["name"] for d in live_decls]
    for required_phrase in (
        "0–1000",
        "坐标网格标尺",
        "精确到十位",
        "clear_first=true",
        "press_enter=true",
        "desktop_act",
        "look_at_screen",
        "0.45",
    ):
        assert required_phrase in GEMINI_LIVE_SYSTEM_PROMPT, f"Missing '{required_phrase}' in GEMINI_LIVE_SYSTEM_PROMPT"

    # 2. 0-1000 Visual Coordinate Grid Ruler + strict non-contamination of _last_frame_image & dedupe hash
    env = MockV38ScreenEnv(width=1200, height=800, origin=(200, 100))
    clean_ref = np.asarray(env.make_clean_image(), dtype=np.int16)

    # Direct draw_coordinate_grid_overlay check: input untouched, output has red lines + edge ticks + pills
    orig_copy = env.make_clean_image()
    gridded = draw_coordinate_grid_overlay(orig_copy)
    assert np.array_equal(np.asarray(orig_copy, dtype=np.int16), clean_ref), "draw_coordinate_grid_overlay mutated input!"
    g_arr = np.asarray(gridded, dtype=np.int16)
    # Check major vertical lines at 100..900 have elevated red channel vs clean dark baseline (R=24)
    for val in range(100, 1000, 100):
        px = int(round((val / 1000.0) * 1200))
        py = int(round((val / 1000.0) * 800))
        assert int(g_arr[400, px, 0]) > int(clean_ref[400, px, 0]) + 35, f"Missing vertical grid line at x={val}"
        assert int(g_arr[py, 600, 0]) > int(clean_ref[py, 600, 0]) + 35, f"Missing horizontal grid line at y={val}"
    # Check 50-unit minor ticks on top and bottom edges
    for val in range(50, 1000, 100):
        px = int(round((val / 1000.0) * 1200))
        assert int(g_arr[2, px, 0]) > int(clean_ref[2, px, 0]) + 60, f"Missing top 50-unit tick at x={val}"
        assert int(g_arr[797, px, 0]) > int(clean_ref[797, px, 0]) + 60, f"Missing bottom 50-unit tick at x={val}"
    # Check top & left numeric pill labels (100..900) have bright white text pixels (RGB > 200)
    assert int(g_arr[2:24, 100:1100, :].max()) > 220, "Missing high-contrast top edge numeric pills"
    assert int(g_arr[60:740, 2:38, :].max()) > 220, "Missing high-contrast left edge numeric pills"

    # Manager capture: look_at_screen defaults grid_overlay=True, continuous_watch defaults grid_overlay=False
    sv_mgr = ScreenVisionManager(grabber=env.grab, window_provider=env.window_provider, self_pid=99901)
    cap_look = sv_mgr.capture(scope="window", dedupe=False, trigger="tool_look_at_screen")
    assert cap_look["ok"] is True and cap_look["grid_overlay"] is True and cap_look["jpeg_bytes"], cap_look

    # Decode outgoing JPEG and confirm grid lines are present in the sent frame
    sent_img = Image.open(io.BytesIO(cap_look["jpeg_bytes"])).convert("RGB")
    sent_arr = np.asarray(sent_img, dtype=np.int16)
    x500 = int(round(0.5 * sent_img.width))
    assert int(sent_arr[sent_img.height // 2, x500, 0]) > 50, "Sent JPEG for look_at_screen lacks grid overlay!"

    # CRITICAL: _last_frame_image MUST remain 100% clean original pixels (ZERO grid contamination!)
    cached = sv_mgr.get_last_frame_image()
    assert cached is not None
    assert np.array_equal(np.asarray(cached, dtype=np.int16), clean_ref), "_last_frame_image was contaminated by grid!"

    # Pre-click compare_patch_at directly over (300, 300) grid intersection MUST report MAD == 0.0!
    # Window origin (200, 100), 1200x800 -> (300, 300) norm = physical (560, 340)
    patch_res = sv_mgr.compare_patch_at(560, 340, radius=32)
    assert patch_res["ok"] is True and patch_res["changed"] is False and patch_res["mad"] == 0.0, patch_res

    # Continuous watch defaults grid_overlay=False AND dedupe hash matches clean frame (deduped=True!)
    cap_watch_deduped = sv_mgr.capture(scope="window", dedupe=True, trigger="continuous_watch")
    assert cap_watch_deduped["ok"] is True and cap_watch_deduped["deduped"] is True, cap_watch_deduped
    sv_mgr.reset_dedupe()
    cap_watch_fresh = sv_mgr.capture(scope="window", dedupe=True, trigger="continuous_watch")
    assert cap_watch_fresh["ok"] is True and cap_watch_fresh["deduped"] is False and cap_watch_fresh["grid_overlay"] is False
    watch_arr = np.asarray(Image.open(io.BytesIO(cap_watch_fresh["jpeg_bytes"])).convert("RGB"), dtype=np.int16)
    assert abs(int(watch_arr[watch_arr.shape[0] // 2, x500, 0]) - 24) <= 5, "Continuous watch frame should NOT have grid overlay!"

    # 3. Smart press_enter=True risk classification (exact qq.exe vs qqmusic.exe separation!)
    low_risk_cases = [
        ({"process_name": "QQMusic.exe", "title": "QQ音乐 - 发现音乐"}, "QQ音乐"),
        ({"process_name": "QQMusic.exe", "title": "QQMusic"}, "qqmusic"),
        ({"process_name": "cloudmusic.exe", "title": "网易云音乐"}, "网易云"),
        ({"process_name": "chrome.exe", "title": "周杰伦 晴天 - Google 搜索 - Google Chrome"}, "chrome"),
        ({"process_name": "msedge.exe", "title": "Bing - Microsoft Edge"}, "edge"),
        ({"process_name": "explorer.exe", "title": "文档 - 文件资源管理器"}, "explorer"),
        ({"process_name": "Code.exe", "title": "desktop_actions.py - Visual Studio Code"}, "vscode"),
        ({"process_name": "notepad.exe", "title": "无标题 - 记事本"}, "notepad"),
        ({"process_name": "Obsidian.exe", "title": "项目笔记 - Obsidian"}, "obsidian"),
        ({"process_name": "chrome.exe", "title": "Runtime thumbnail preview - Google Chrome"}, "chrome"),
    ]
    for win, hint in low_risk_cases:
        is_hi, reason = classify_enter_risk(win, target_hint=hint)
        assert is_hi is False, f"Expected LOW risk for {win}, got high risk ({reason})"

    high_risk_cases = [
        ({"process_name": "Weixin.exe", "title": "微信"}, "微信"),
        ({"process_name": "WeChat.exe", "title": "WeChat"}, "wechat"),
        ({"process_name": "WXWork.exe", "title": "企业微信"}, ""),
        ({"process_name": "QQ.exe", "title": "QQ"}, "QQ"),
        ({"process_name": "QQ.exe", "title": "腾讯QQ - 好友"}, ""),
        ({"process_name": "TIM.exe", "title": "TIM"}, ""),
        ({"process_name": "Feishu.exe", "title": "飞书"}, ""),
        ({"process_name": "Lark.exe", "title": "Lark"}, ""),
        ({"process_name": "DingTalk.exe", "title": "钉钉"}, ""),
        ({"process_name": "Telegram.exe", "title": "Telegram"}, ""),
        ({"process_name": "Discord.exe", "title": "Discord"}, ""),
        ({"process_name": "Slack.exe", "title": "Slack"}, ""),
        ({"process_name": "OUTLOOK.EXE", "title": "收件箱 - Outlook"}, ""),
        ({"process_name": "thunderbird.exe", "title": "Mozilla Thunderbird"}, ""),
        ({"process_name": "Foxmail.exe", "title": "Foxmail"}, ""),
        ({"process_name": "chrome.exe", "title": "写邮件 - QQ邮箱 - Google Chrome"}, ""),
        ({"process_name": "chrome.exe", "title": "收银台 - 确认支付 - Google Chrome"}, ""),
        ({"process_name": "msedge.exe", "title": "提交订单 - 结算 - Microsoft Edge"}, ""),
        ({"process_name": "chrome.exe", "title": "银行转账确认 - Google Chrome"}, ""),
        ({"process_name": "QQMusic.exe", "title": "QQ音乐 - 绿钻付款确认"}, ""),
    ]
    for win, hint in high_risk_cases:
        is_hi, reason = classify_enter_risk(win, target_hint=hint)
        assert is_hi is True, f"Expected HIGH risk for {win}, got low risk ({reason})"

    # 4. Manager smart press_enter + clear_first + click marker feedback
    mock_exec = MockV38DesktopExecutor()
    mock_ov_backend = MockOverlayBackend()
    ov_mgr = ScreenOverlayManager(
        backend=mock_ov_backend,
        get_last_capture_meta=sv_mgr.get_last_capture_meta,
        get_screen_rect=lambda: (0, 0, 2560, 1440),
        enable_expiry_timer=True,
    )
    dc_mgr = DesktopActionManager(
        executor=mock_exec,
        self_pid=99901,
        get_last_capture_meta=sv_mgr.get_last_capture_meta,
        sensitive_keywords_provider=lambda: list(sv_mgr.sensitive_keywords),
        compare_patch_at=sv_mgr.compare_patch_at,
        wait_for_screen_settle=sv_mgr.wait_for_screen_settle,
        overlay_manager=ov_mgr,
    )
    assert dc_mgr.confirm_high_risk is True

    # QQMusic.exe -> press_enter=True + clear_first=True executes directly WITHOUT confirmation!
    r_qqm = dc_mgr.desktop_type_text("晴天", target_window="QQ音乐", press_enter=True, clear_first=True)
    assert r_qqm["ok"] is True and r_qqm["press_enter"] is True and r_qqm["clear_first"] is True, r_qqm
    assert r_qqm["enter_risk_level"] == "low", r_qqm
    assert len(mock_exec.typed) == 1 and mock_exec.typed[-1]["clear_first"] is True and mock_exec.typed[-1]["press_enter"] is True

    # Weixin.exe -> press_enter=True strictly requires confirmation_token!
    r_wx = dc_mgr.desktop_type_text("晚上一起吃饭吗", target_window="微信", press_enter=True)
    assert r_wx["ok"] is False and r_wx["requires_confirmation"] is True and r_wx.get("confirmation_token"), r_wx
    assert len(mock_exec.typed) == 1
    r_wx_ok = dc_mgr.desktop_type_text(
        "晚上一起吃饭吗",
        target_window="微信",
        press_enter=True,
        confirmed=True,
        confirmation_token=r_wx["confirmation_token"],
    )
    assert r_wx_ok["ok"] is True and len(mock_exec.typed) == 2, r_wx_ok

    # QQ.exe -> press_enter=True strictly requires confirmation_token (qq.exe != qqmusic.exe!)
    r_qq = dc_mgr.desktop_type_text("在吗", target_window="QQ", press_enter=True)
    assert r_qq["ok"] is False and r_qq["requires_confirmation"] is True and r_qq.get("confirmation_token"), r_qq

    # Edge payment checkout title -> press_enter=True strictly requires confirmation_token!
    r_pay = dc_mgr.desktop_type_text("123456", target_window="收银台付款", press_enter=True)
    assert r_pay["ok"] is False and r_pay["requires_confirmation"] is True, r_pay

    # Foreground window (target_window="") smart grading: QQMusic passes, Weixin intercepts
    mock_exec.set_foreground_window(mock_exec.windows[0])  # QQMusic.exe
    r_fg_qqm = dc_mgr.desktop_type_text("稻香", press_enter=True, clear_first=True)
    assert r_fg_qqm["ok"] is True and r_fg_qqm["clear_first"] is True and r_fg_qqm["enter_risk_level"] == "low", r_fg_qqm

    mock_exec.set_foreground_window(mock_exec.windows[1])  # Weixin.exe
    r_fg_wx = dc_mgr.desktop_type_text("发出去", press_enter=True)
    assert r_fg_wx["ok"] is False and r_fg_wx["requires_confirmation"] is True, r_fg_wx
    mock_exec.set_foreground_window(mock_exec.windows[0])  # restore QQMusic.exe

    # 5. Direct Win32DesktopExecutor.type_text key-combo verification (monkeypatched in-memory, 0 real Win32 calls!)
    sent_combos: List[List[Tuple[int, int]]] = []
    win32_exec = Win32DesktopExecutor()
    orig_get_clip = win32_exec._get_clipboard_text
    orig_set_clip = win32_exec._set_clipboard_text
    orig_send_combo = win32_exec._send_key_combo
    try:
        win32_exec._get_clipboard_text = staticmethod(lambda: (True, "KEEP_ME"))  # type: ignore[assignment]
        win32_exec._set_clipboard_text = staticmethod(lambda _t: True)  # type: ignore[assignment]
        win32_exec._send_key_combo = staticmethod(lambda seq: (sent_combos.append(list(seq)) or len(seq)))  # type: ignore[assignment]

        r_w_clr = win32_exec.type_text("晴天", press_enter=True, clear_first=True, is_aborted=lambda: False)
        assert r_w_clr["ok"] is True and r_w_clr["clear_first"] is True and r_w_clr["press_enter"] is True
        # Expect exact 3 keystroke bursts: Ctrl+A (0x11, 0x41), Ctrl+V (0x11, 0x56), Enter (0x0D)
        assert len(sent_combos) == 3, sent_combos
        assert [vk for vk, _ in sent_combos[0]] == [0x11, 0x41, 0x41, 0x11], sent_combos[0]
        assert [vk for vk, _ in sent_combos[1]] == [0x11, 0x56, 0x56, 0x11], sent_combos[1]
        assert [vk for vk, _ in sent_combos[2]] == [0x0D, 0x0D], sent_combos[2]

        sent_combos.clear()
        r_w_plain = win32_exec.type_text("晴天", press_enter=False, clear_first=False, is_aborted=lambda: False)
        assert r_w_plain["ok"] is True and r_w_plain["clear_first"] is False
        assert len(sent_combos) == 1 and [vk for vk, _ in sent_combos[0]] == [0x11, 0x56, 0x56, 0x11], sent_combos
    finally:
        win32_exec._get_clipboard_text = orig_get_clip  # type: ignore[assignment]
        win32_exec._set_clipboard_text = orig_set_clip  # type: ignore[assignment]
        win32_exec._send_key_combo = orig_send_combo  # type: ignore[assignment]

    # 6. Click landing 0.45s red ring feedback on desktop_click and desktop_act
    assert len(mock_ov_backend.click_marker_events) == 0
    r_clk = dc_mgr.desktop_click(315, 38, scope="window", reason="点击 QQ音乐搜索框")
    assert r_clk["ok"] is True and isinstance(r_clk.get("click_marker"), dict) and r_clk["click_marker"]["ok"] is True, r_clk
    exp_px = 200 + int(round(0.315 * 1200))  # 578
    exp_py = 100 + int(round(0.038 * 800))   # 130
    assert (r_clk["x"], r_clk["y"]) == (exp_px, exp_py), r_clk
    assert len(mock_ov_backend.click_marker_events) == 1
    ev0 = mock_ov_backend.click_marker_events[0]
    assert (ev0["x_px"], ev0["y_px"]) == (exp_px, exp_py) and abs(ev0["duration_s"] - DEFAULT_CLICK_MARKER_DURATION_S) < 0.01, ev0
    assert ev0["color"] == "#ef4444"

    # Verify Pillow RGBA renderer actually draws visible red circle pixels for click_marker
    rgba_marker = render_annotations_rgba(ov_mgr._click_markers, (0, 0, 2560, 1440))
    assert rgba_marker is not None
    m_arr = np.asarray(rgba_marker)
    assert int(m_arr[exp_py - 28 : exp_py + 28, exp_px - 28 : exp_px + 28, 3].max()) > 220
    assert int(m_arr[exp_py, exp_px, 0]) > 220  # bright red center dot

    # Verify auto-expiry hides the overlay after ~0.45s without leaving stray persistent annotations
    assert ov_mgr.snapshot()["active_count"] == 0
    _wait_until(lambda: mock_ov_backend.visible is False, timeout_s=2.0, msg="0.45s click marker did not auto-clear")

    # Verify desktop_act one-shot search combo on QQMusic: click -> type_text(clear_first=True, press_enter=True)
    r_act = dc_mgr.desktop_act(
        [
            {"action": "click", "x_norm": 315, "y_norm": 38, "reason": "点 QQ音乐搜索框"},
            {"action": "type_text", "text": "晴天", "clear_first": True, "press_enter": True},
        ]
    )
    assert r_act["ok"] is True and r_act["completed_steps"] == 2, r_act
    assert r_act["evidence"][0]["click_marker"]["ok"] is True
    assert r_act["evidence"][1]["clear_first"] is True and r_act["evidence"][1]["press_enter"] is True
    assert len(mock_ov_backend.click_marker_events) == 2

    ov_mgr.shutdown()
    print("    Unit tests PASSED.")


# ── Full Isolated Gemini Live + Playwright E2E Test ────────────────────────────


def run_e2e_test() -> None:
    print("[2/3] Starting isolated CompanionServer (v38) + MockBidiLiveV38Server + MockOverlayBackend...")
    mock_breeze = socketserver.TCPServer(("127.0.0.1", 0), _MockBreezeHandler)
    breeze_port = mock_breeze.server_address[1]
    threading.Thread(target=mock_breeze.serve_forever, daemon=True).start()

    mock_live = MockBidiLiveV38Server()
    mock_live.start()
    mock_screen = MockV38ScreenEnv()
    mock_exec = MockV38DesktopExecutor()
    mock_overlay = MockOverlayBackend()

    def _fake_orca_cli(args: List[str], timeout: int = 8) -> Tuple[int, str]:
        if args[:2] == ["bot", "list"]:
            return 0, json.dumps({"ok": True, "result": {"bots": [{"name": "parasite", "worktreeId": "wt-v38", "orcaSessionId": "38383838-1111-2222-3333-444444444444"}]}})
        return 0, json.dumps({"ok": True, "result": {}})

    with tempfile.TemporaryDirectory(prefix="parasite-v38-e2e-") as td:
        tmp = Path(td)
        presets_path = tmp / "presets.json"
        presets_path.write_text(
            json.dumps(
                {
                    "active_id": "p38",
                    "presets": [{"id": "p38", "name": "Mock V38", "voice_id": "mock_v38", "instruction": "Speak naturally.", "cfg_scale": 1.0, "seed": 42}],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        srv_loop = asyncio.new_event_loop()
        srv_ready = threading.Event()
        srv_stop = threading.Event()
        srv_holder: Dict[str, Any] = {}

        def _run_srv() -> None:
            asyncio.set_event_loop(srv_loop)

            async def _main() -> None:
                srv = CompanionServer(
                    project_dir=PROJECT_DIR,
                    host="127.0.0.1",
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
                    orca_target_cli_runner=_fake_orca_cli,
                    auto_discover_orca_targets=True,
                    async_prefetch_orca_targets=False,
                    allow_filler_warm=False,
                    filler_cache_dir=tmp / "fillers",
                    filler_config_path=tmp / "filler-cfg.json",
                    vad_config_path=tmp / "vad.json",
                    hotwords_config_path=tmp / "hotwords.json",
                    dual_brain_config_path=tmp / "dual-brain.json",
                    voice_engine_config_path=tmp / "voice-engine.json",
                    desktop_control_config_path=tmp / "desktop-control.json",
                    desktop_executor=mock_exec,
                    screen_vision_config_path=tmp / "screen-vision.json",
                    screen_grabber=mock_screen.grab,
                    screen_window_provider=mock_screen.window_provider,
                    screen_overlay_backend=mock_overlay,
                    focus_prefs_path=tmp / "focus.json",
                )
                srv.bridge.desktop_actions._self_pid = 99901
                srv.bridge.screen_vision._self_pid = 99901
                runner = await srv.start()
                srv_holder["srv"] = srv
                srv_ready.set()
                while not srv_stop.is_set():
                    await asyncio.sleep(0.03)
                srv.bridge.shutdown()
                await runner.cleanup()

            srv_loop.run_until_complete(_main())
            srv_loop.close()

        srv_thread = threading.Thread(target=_run_srv, name="v38-e2e-srv", daemon=True)
        srv_thread.start()
        assert srv_ready.wait(timeout=10.0), "CompanionServer v38 failed to start"
        base_url = f"http://127.0.0.1:{srv_holder['srv'].actual_port}"

        try:
            # 1. Verify /api/status backend_version=38 & module versions
            st0 = _api_get(base_url, "/api/status")
            assert st0["backend_version"] == 38, st0
            assert st0["three_tier_architecture"]["version"] == 38
            assert st0["screen_vision"]["version"] == 38 and st0["screen_vision"]["grid_overlay_for_look_at_screen"] is True
            assert st0["desktop_control"]["version"] == 38
            assert st0["screen_overlay"]["version"] == 38

            # 2. Connect Gemini Live to loopback mock & verify setup payload
            r_live = _api_post(
                base_url,
                "/api/voice_engine",
                {"voice_engine_mode": "gemini_live", "ws_url": mock_live.ws_url, "auto_connect": True},
            )
            assert r_live["ok"] is True and r_live["gemini_live"]["connected"] is True, r_live
            _wait_until(lambda: len(mock_live.setup_messages) >= 1, msg="No setup message")
            setup = mock_live.setup_messages[-1]
            decls_map = {d["name"]: d for d in setup["tools"][0]["functionDeclarations"]}
            assert "clear_first" in decls_map["desktop_type_text"]["parameters"]["properties"]
            assert "clear_first" in decls_map["desktop_act"]["parameters"]["properties"]["steps"]["items"]["properties"]
            sys_prompt = setup["systemInstruction"]["parts"][0]["text"]
            assert "0–1000" in sys_prompt and "clear_first=true" in sys_prompt and "press_enter=true" in sys_prompt

            # 3. Simulate full "打开 QQ 音乐搜晴天" Live tool flow:
            #    look_at_screen -> grid overlay in sent JPEG, clean _last_frame_image
            mock_live.send_tool_call("v38_look", "look_at_screen", {"scope": "window"})
            _wait_until(lambda: mock_live.get_tool_response("v38_look") is not None)
            look_resp = mock_live.get_tool_response("v38_look")["response"]
            assert look_resp["ok"] is True and look_resp["grid_overlay"] is True, look_resp
            assert len(mock_live.image_frames) == 1
            live_sent_arr = np.asarray(Image.open(io.BytesIO(mock_live.image_frames[0])).convert("RGB"), dtype=np.int16)
            assert int(live_sent_arr[live_sent_arr.shape[0] // 2, live_sent_arr.shape[1] // 2, 0]) > 50
            clean_cached = srv_holder["srv"].bridge.screen_vision.get_last_frame_image()
            assert clean_cached is not None
            assert np.array_equal(np.asarray(clean_cached, dtype=np.int16), np.asarray(mock_screen.make_clean_image(), dtype=np.int16))

            #    desktop_act: click search box + clear_first=True + press_enter=True on QQMusic.exe -> 1-shot pass!
            mock_live.send_tool_call(
                "v38_search",
                "desktop_act",
                {
                    "steps": [
                        {"action": "click", "x_norm": 315, "y_norm": 38, "reason": "点 QQ音乐搜索框"},
                        {"action": "type_text", "text": "晴天", "clear_first": True, "press_enter": True},
                    ]
                },
            )
            _wait_until(lambda: mock_live.get_tool_response("v38_search") is not None)
            act_resp = mock_live.get_tool_response("v38_search")["response"]
            assert act_resp["ok"] is True and act_resp["completed_steps"] == 2, act_resp
            assert len(mock_overlay.click_marker_events) == 1
            assert abs(mock_overlay.click_marker_events[0]["duration_s"] - 0.45) < 0.01

            #    Verify Weixin.exe press_enter=True over Live STILL intercepts for confirmation!
            mock_live.send_tool_call(
                "v38_wx",
                "desktop_type_text",
                {"text": "发消息测试", "target_window": "微信", "press_enter": True},
            )
            _wait_until(lambda: mock_live.get_tool_response("v38_wx") is not None)
            wx_resp = mock_live.get_tool_response("v38_wx")["response"]
            assert wx_resp["ok"] is False and wx_resp["requires_confirmation"] is True and wx_resp.get("confirmation_token"), wx_resp

            # 4. Headless Edge UI verification (backendVersion === 38, 0 console/page errors, 0 WinMM)
            print("[3/3] Running Headless Edge check (backendVersion=38, 0 console errors, 0 WinMM)...")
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
                page.wait_for_function("() => window.__ORCA_VOICE_DEBUG__?.getSnapshot().backendVersion === 38")
                browser.close()

            assert not console_errors, f"Console errors: {console_errors}"
            assert not page_errors, f"Page errors: {page_errors}"
            winmm = get_winmm_call_counts()
            assert sum(winmm.values()) == 0, f"Unexpected WinMM calls: {winmm}"
        finally:
            srv_stop.set()
            srv_thread.join(timeout=6.0)
            mock_live.stop()
            mock_breeze.shutdown()
            mock_breeze.server_close()

    print(
        "E2E test passed: v38 backend_version=38, 0-1000 visual grid ruler (clean _last_frame_image), "
        "smart press_enter (QQMusic pass vs Weixin/QQ.exe confirm), clear_first (Ctrl+A + Ctrl+V), "
        "0.45s click_marker flash, 0 WinMM, 0 console errors!"
    )


if __name__ == "__main__":
    run_unit_tests()
    run_e2e_test()
    print("ALL STEP 23 (v38) VERIFICATION CHECKS PASSED.")
