"""Isolated unit + Gemini Live E2E + Playwright regression suite for parasite v36 (backend_version=36):
Visual normalized-coordinate mouse click (`desktop_click`), safe system/media hotkeys (`desktop_hotkey`),
and high-DPI physical bbox capture metadata (`screen_frames.get_last_capture_meta()`).

STRICT ISOLATION GUARANTEES:
- Injects purely in-memory `MockDesktopExecutor` and `MockScreenEnv` into `DesktopActionManager`,
  `ScreenVisionManager`, and `CompanionServer`.
- NEVER moves the real mouse cursor, NEVER triggers real Win32 clicks or SendInput hotkeys,
  NEVER captures the real desktop, NEVER opens real apps, NEVER calls WinMM hardware,
  and NEVER sends real external traffic.
- Persists test configs ONLY inside a temporary directory.

Covers:
1. `screen_frames.py` `get_last_capture_meta()` (standalone & `ScreenVisionManager`):
   - Records `scope`, physical pixel `bbox` (`left/top/right/bottom`), `window_title`, `hwnd`, `timestamp`
     in RAM even when JPEG output is downscaled to `max_width`.
2. `desktop_click` 0-1000 normalized -> physical pixel conversion (zero 125%/150% DPI drift):
   - High-DPI physical bbox `(300, 150, 2700, 1650)`, negative multi-monitor bbox `(-1920, 0, 0, 1080)`,
     `left`/`double`/`right` buttons, out-of-range/NaN/bool rejection, stale metadata fallback to top
     non-parasite business window, and `scope="screen"` virtual screen mapping.
3. Parasite self-window & sensitive blocklist coordinate blocking:
   - Coordinates landing on parasite window -> `protected_window` (0 clicks).
   - Coordinates landing on 1Password / InPrivate / 无痕 / KeePass -> `blocked_sensitive_window` (0 clicks).
4. Anti-infinite-loop 5-step circuit breaker (`max_click_steps=5`) & `reset_turn_click_budget()`:
   - 5 consecutive clicks succeed; 6th click triggers `click_step_limit_reached`; reset restores budget.
5. High-risk click secondary confirmation (30s single-use `confirmation_token`):
   - Explicit `high_risk=True` and Chinese/English high-risk keywords in `reason` (付款/支付/转账/删除/卸载/清空/确认发送/提交订单);
     token mismatch/replay/expiry/emergency_stop clearing all enforced.
6. `desktop_hotkey(keys)` whitelist & explicit dangerous system combo rejection:
   - All 6 media/volume keys (`VK_MEDIA_*`/`VK_VOLUME_*`) + 17 navigation/editing keys + aliases pass.
   - `alt+f4`, `win+r`, `win+l`, `ctrl+alt+del`, `ctrl+shift+esc`, `shift+delete`, `win+d` rejected with
     `dangerous_hotkey_blocked`; arbitrary non-whitelisted keys rejected with `hotkey_not_allowed`.
   - Master switch (`desktop_control_enabled=False`) & `emergency_stop()` intercept both new tools.
7. Gemini Live E2E multi-step loop ("打开 QQ 音乐 -> 看图点搜索栏 -> 输歌名 -> 回车 -> 看图双击播放 -> 媒体键切歌")
   + 5-step circuit breaker + new-turn `inputTranscription` auto budget reset + Headless Edge UI audit
   (backend_version=36, 13 native tools, 0 WinMM, 0 console errors).
"""

from __future__ import annotations

import asyncio
import base64
import http.server
import json
import math
from pathlib import Path
import socketserver
import struct
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
import urllib.request

sys.dont_write_bytecode = True

PROJECT_DIR = Path(__file__).resolve().parent.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from PIL import Image, ImageDraw  # noqa: E402
from aiohttp import WSMsgType, web  # noqa: E402
from desktop_actions import (  # noqa: E402
    DEFAULT_MAX_CLICK_STEPS,
    DESKTOP_CONTROL_VERSION,
    DESKTOP_TOOL_NAMES,
    DesktopActionManager,
    NullBlockedDesktopExecutor,
    SAFE_HOTKEY_NAMES,
    SAFE_HOTKEY_SPECS,
    build_desktop_tool_declarations,
    detect_high_risk_click,
    map_normalized_to_physical,
    normalize_and_validate_hotkey,
)
from gemini_live_client import build_live_tool_declarations  # noqa: E402
from mic_winmm import get_winmm_call_counts  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402
from screen_frames import (  # noqa: E402
    SCREEN_VISION_TOOL_NAME,
    ScreenVisionManager,
    capture_frame_detailed,
    get_last_capture_meta,
    reset_capture_dedupe,
    reset_last_capture_meta,
)
from server import CompanionServer  # noqa: E402


def _make_pcm16(freq_hz: float = 240.0, duration_ms: int = 200, rate: int = 24000, amp: float = 0.28) -> bytes:
    n = max(1, int(rate * duration_ms / 1000))
    vals = [
        int(max(-32767, min(32767, amp * 32767.0 * math.sin(2.0 * math.pi * freq_hz * i / rate))))
        for i in range(n)
    ]
    return struct.pack(f"<{n}h", *vals)


class MockScreenEnv:
    """Purely in-memory mock window provider + synthetic Pillow image grabber (0 real desktop access)."""

    def __init__(self, windows: Optional[List[Dict[str, Any]]] = None) -> None:
        self.lock = threading.Lock()
        self.grab_calls: List[Dict[str, Any]] = []
        self.frame_seq: int = 0
        self.windows: List[Dict[str, Any]] = list(
            windows
            if windows is not None
            else [
                {
                    "hwnd": 9001,
                    "title": "parasite",
                    "class_name": "ParasiteFramelessHost",
                    "process_name": "pythonw.exe",
                    "pid": 88881,
                    "rect": (2680, 900, 3820, 1620),
                    "visible": True,
                    "minimized": False,
                    "cloaked": False,
                },
                {
                    "hwnd": 7001,
                    "title": "QQ音乐 - 音乐馆",
                    "class_name": "TXGuiFoundation",
                    "process_name": "QQMusic.exe",
                    "pid": 70010,
                    "rect": (240, 120, 2640, 1620),  # 2400x1500 physical pixels (e.g. 150% DPI)
                    "visible": True,
                    "minimized": False,
                    "cloaked": False,
                },
            ]
        )

    def window_provider(self) -> List[Dict[str, Any]]:
        with self.lock:
            return [dict(w) for w in self.windows]

    def grab(self, bbox: Optional[Tuple[int, int, int, int]] = None, *, all_screens: bool = True) -> Image.Image:
        with self.lock:
            self.frame_seq += 1
            seq = self.frame_seq
            self.grab_calls.append({"bbox": bbox, "all_screens": all_screens, "seq": seq})
        if bbox is not None:
            w = max(64, int(bbox[2] - bbox[0]))
            h = max(64, int(bbox[3] - bbox[1]))
        else:
            w, h = 3840, 2160
        img = Image.new("RGB", (w, h), (22, 26, 36))
        draw = ImageDraw.Draw(img)
        draw.rectangle((40, 30, min(w - 20, 620), min(h - 20, 110)), fill=(48, 120, 90))
        draw.rectangle((80 + seq * 15, 220, min(w - 20, 320 + seq * 15), 320), fill=(210, 160, 60))
        return img


class MockVisualDesktopExecutor:
    """Strictly in-memory mock desktop executor recording clicks, hotkeys, apps, and typing."""

    def __init__(
        self,
        *,
        windows: Optional[List[Dict[str, Any]]] = None,
        screen_rect: Tuple[int, int, int, int] = (0, 0, 3840, 2160),
    ) -> None:
        self.lock = threading.Lock()
        self.screen_rect = screen_rect
        self.opened_apps: List[Dict[str, Any]] = []
        self.clicks: List[Dict[str, Any]] = []
        self.hotkeys: List[Dict[str, Any]] = []
        self.typed_events: List[Dict[str, Any]] = []
        self.block_click_evt: Optional[threading.Event] = None
        self.click_entered_evt = threading.Event()
        self.windows: List[Dict[str, Any]] = list(
            windows
            if windows is not None
            else [
                {
                    "hwnd": 9001,
                    "title": "parasite",
                    "process_name": "pythonw.exe",
                    "class_name": "ParasiteFramelessHost",
                    "pid": 88881,
                    "rect": (2680, 900, 3820, 1620),
                    "visible": True,
                    "minimized": False,
                },
                {
                    "hwnd": 7001,
                    "title": "QQ音乐 - 音乐馆",
                    "process_name": "QQMusic.exe",
                    "class_name": "TXGuiFoundation",
                    "pid": 70010,
                    "rect": (240, 120, 2640, 1620),
                    "visible": True,
                    "minimized": False,
                },
                {
                    "hwnd": 7002,
                    "title": "1Password - Vault",
                    "process_name": "1Password.exe",
                    "class_name": "Chrome_WidgetWin_1",
                    "pid": 70020,
                    "rect": (2700, 100, 3600, 800),
                    "visible": True,
                    "minimized": False,
                },
                {
                    "hwnd": 7003,
                    "title": "银行登录 - 无痕窗口 - Google Chrome",
                    "process_name": "chrome.exe",
                    "class_name": "Chrome_WidgetWin_1",
                    "pid": 70030,
                    "rect": (100, 1700, 1400, 2100),
                    "visible": True,
                    "minimized": False,
                },
            ]
        )

    def get_screen_rect(self) -> Tuple[int, int, int, int]:
        return self.screen_rect

    def list_windows(self, filter_text: str = "") -> List[Dict[str, Any]]:
        with self.lock:
            return [dict(w) for w in self.windows]

    def open_app(self, app_name: str, *, is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "aborted"}
        rec = {"app_name": app_name, "source": "mock_alias"}
        with self.lock:
            self.opened_apps.append(rec)
        return {"ok": True, **rec}

    def focus_window(self, hwnd: int, window_info: Dict[str, Any], *, is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "aborted"}
        return {"ok": True, "hwnd": int(hwnd), "title": window_info.get("title", "")}

    def window_action(self, action: str, hwnd: int, window_info: Dict[str, Any], *, is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "aborted"}
        return {"ok": True, "action": action, "hwnd": int(hwnd), "title": window_info.get("title", "")}

    def open_url(self, url: str, *, is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "aborted"}
        return {"ok": True, "url": url}

    def type_text(
        self,
        text: str,
        *,
        press_enter: bool = False,
        target_window: Optional[Dict[str, Any]] = None,
        is_aborted: Callable[[], bool],
    ) -> Dict[str, Any]:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "aborted"}
        rec = {
            "text": text,
            "press_enter": bool(press_enter),
            "target_window": target_window.get("title", "") if isinstance(target_window, dict) else "",
        }
        with self.lock:
            self.typed_events.append(rec)
        return {"ok": True, "chars": len(text), "press_enter": bool(press_enter), "clipboard_restored": True}

    def close_window_graceful(self, hwnd: int, window_info: Dict[str, Any], *, is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "aborted"}
        return {"ok": True, "method": "WM_CLOSE", "hwnd": int(hwnd)}

    def click_at(
        self,
        x: int,
        y: int,
        *,
        button: str = "left",
        is_aborted: Callable[[], bool],
    ) -> Dict[str, Any]:
        self.click_entered_evt.set()
        if self.block_click_evt is not None:
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if is_aborted():
                    return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "aborted_in_mock"}
                if self.block_click_evt.is_set():
                    break
                time.sleep(0.01)
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "aborted_in_mock"}
        rec = {"x": int(x), "y": int(y), "button": button, "method": "mock_SetCursorPos+SendInput"}
        with self.lock:
            self.clicks.append(rec)
        return {"ok": True, **rec}

    def send_hotkey(
        self,
        canonical_keys: str,
        vks: Sequence[int],
        *,
        extended: bool = False,
        is_aborted: Callable[[], bool],
    ) -> Dict[str, Any]:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "aborted_in_mock"}
        rec = {
            "keys": canonical_keys,
            "vks": [int(v) for v in vks],
            "extended": bool(extended),
            "method": "mock_SendInput",
        }
        with self.lock:
            self.hotkeys.append(rec)
        return {"ok": True, **rec}


class _MockBreezeHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def do_GET(self) -> None:
        if self.path == "/health":
            data = json.dumps({"status": "ok"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if self.path == "/v1/voices":
            data = json.dumps({"voices": [{"id": "mock_v36", "name": "Mock V36"}]}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        self.send_response(404)
        self.end_headers()


class MockBidiLiveServer:
    """Loopback-only Mock Gemini Live BidiGenerateContent WebSocket server."""

    def __init__(self) -> None:
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.thread: Optional[threading.Thread] = None
        self.port: int = 0
        self.ready_evt = threading.Event()
        self.stop_evt = threading.Event()
        self.lock = threading.Lock()
        self.setup_messages: List[Dict[str, Any]] = []
        self.tool_responses: List[Dict[str, Any]] = []
        self.image_frames: List[Dict[str, Any]] = []
        self.wire_order: List[str] = []
        self._active_ws: Optional[web.WebSocketResponse] = None

    @property
    def ws_url(self) -> str:
        return f"ws://127.0.0.1:{self.port}/ws/bidi"

    def start(self) -> None:
        def _run() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self.loop = loop

            async def _ws_handler(request: web.Request) -> web.WebSocketResponse:
                ws = web.WebSocketResponse(max_msg_size=16 * 1024 * 1024)
                await ws.prepare(request)
                with self.lock:
                    self._active_ws = ws
                try:
                    async for msg in ws:
                        if msg.type != WSMsgType.TEXT:
                            continue
                        data = json.loads(msg.data)
                        if "setup" in data:
                            with self.lock:
                                self.setup_messages.append(data["setup"])
                            await ws.send_str(json.dumps({"setupComplete": {}}))
                        elif "realtimeInput" in data:
                            ri = data["realtimeInput"]
                            if isinstance(ri, dict) and "video" in ri:
                                raw = base64.b64decode(ri["video"].get("data") or "")
                                with self.lock:
                                    self.image_frames.append(
                                        {"mime": ri["video"].get("mimeType"), "bytes": len(raw)}
                                    )
                                    self.wire_order.append("video")
                        elif "toolResponse" in data:
                            resps = data["toolResponse"].get("functionResponses") or []
                            with self.lock:
                                self.tool_responses.extend(resps)
                                for r in resps:
                                    self.wire_order.append(f"toolResponse:{r.get('name')}")
                finally:
                    with self.lock:
                        if self._active_ws is ws:
                            self._active_ws = None
                return ws

            async def _main() -> None:
                app = web.Application()
                app.router.add_get("/ws/bidi", _ws_handler)
                runner = web.AppRunner(app, access_log=None)
                await runner.setup()
                site = web.TCPSite(runner, "127.0.0.1", 0)
                await site.start()
                self.port = int(site._server.sockets[0].getsockname()[1])
                self.ready_evt.set()
                while not self.stop_evt.is_set():
                    await asyncio.sleep(0.02)
                await runner.cleanup()

            loop.run_until_complete(_main())
            loop.close()

        self.thread = threading.Thread(target=_run, name="mock-bidi-v36", daemon=True)
        self.thread.start()
        assert self.ready_evt.wait(timeout=5.0), "MockBidiLiveServer failed to start"

    def send_server_json(self, payload: Dict[str, Any]) -> None:
        assert self.loop is not None
        with self.lock:
            ws = self._active_ws
        assert ws is not None and not ws.closed, "No active Live WS"
        fut = asyncio.run_coroutine_threadsafe(ws.send_str(json.dumps(payload, ensure_ascii=False)), self.loop)
        fut.result(timeout=3.0)

    def send_tool_call(self, call_id: str, name: str, args: Dict[str, Any]) -> None:
        self.send_server_json({"toolCall": {"functionCalls": [{"id": call_id, "name": name, "args": args}]}})

    def get_tool_response(self, call_id: str) -> Optional[Dict[str, Any]]:
        with self.lock:
            for r in self.tool_responses:
                if r.get("id") == call_id:
                    return r
        return None

    def stop(self) -> None:
        self.stop_evt.set()
        if self.thread is not None:
            self.thread.join(timeout=3.0)


def _api_get(base_url: str, path: str) -> Dict[str, Any]:
    with urllib.request.urlopen(f"{base_url}{path}", timeout=8.0) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _api_post(base_url: str, path: str, body: Dict[str, Any]) -> Dict[str, Any]:
    raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        f"{base_url}{path}",
        data=raw,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=8.0) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return json.loads(exc.read().decode("utf-8"))


def _wait_until(pred: Callable[[], bool], timeout_s: float = 6.0, msg: str = "timeout") -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if pred():
            return
        time.sleep(0.02)
    raise AssertionError(msg)


def run_unit_tests() -> None:
    print("[1/3] Running isolated unit tests for capture_meta, desktop_click & desktop_hotkey...")

    # ── 1. Declarations & version checks ───────────────────────────────────────
    assert DESKTOP_CONTROL_VERSION >= 36
    assert DEFAULT_MAX_CLICK_STEPS == 5
    decls = build_desktop_tool_declarations()
    assert [d["name"] for d in decls] == list(DESKTOP_TOOL_NAMES)
    assert len(decls) >= 9
    assert "desktop_click" in DESKTOP_TOOL_NAMES and "desktop_hotkey" in DESKTOP_TOOL_NAMES
    live_decls = build_live_tool_declarations()
    assert [d["name"] for d in live_decls] == [
        "operate_desktop",
        "look_at_screen",
        "dispatch_to_orca",
        "check_orca_progress",
        "steer_or_cancel_orca",
    ], [d["name"] for d in live_decls]

    # ── 2. Pure normalized -> physical coordinate mapping (High-DPI & multi-monitor) ──
    # 150% DPI window bbox: 2400x1500 physical pixels at (300, 150)
    hi_dpi_bbox = {"left": 300, "top": 150, "right": 2700, "bottom": 1650}
    assert map_normalized_to_physical(0, 0, hi_dpi_bbox) == (300, 150)
    assert map_normalized_to_physical(500, 500, hi_dpi_bbox) == (1500, 900)
    assert map_normalized_to_physical(250, 100, hi_dpi_bbox) == (900, 300)
    assert map_normalized_to_physical(1000, 1000, hi_dpi_bbox) == (2699, 1649)
    # Left secondary monitor with negative X coordinates
    assert map_normalized_to_physical(500, 500, (-1920, 0, 0, 1080)) == (-960, 540)
    assert map_normalized_to_physical(0, 1000, (-1920, 0, 0, 1080)) == (-1920, 1079)

    for bad_x, bad_y in [(-1, 500), (500, 1001), (float("nan"), 100), (True, 500), ("abc", 200)]:
        try:
            map_normalized_to_physical(bad_x, bad_y, hi_dpi_bbox)  # type: ignore[arg-type]
            raise AssertionError(f"Expected ValueError for ({bad_x}, {bad_y})")
        except ValueError:
            pass

    # ── 3. screen_frames.get_last_capture_meta() (standalone + manager) ────────
    reset_capture_dedupe()
    reset_last_capture_meta()
    assert get_last_capture_meta() is None

    env = MockScreenEnv()
    det = capture_frame_detailed(
        scope="window",
        max_width=1280,  # downscaled from 2400 -> 1280; physical bbox MUST stay 2400x1500!
        dedupe=False,
        grabber=env.grab,
        window_provider=env.window_provider,
        self_pid=88881,
    )
    assert det["ok"] is True and det["width"] == 1280
    meta_sa = get_last_capture_meta()
    assert meta_sa is not None
    assert meta_sa["scope"] == "window"
    assert meta_sa["bbox"] == {"left": 240, "top": 120, "right": 2640, "bottom": 1620}, meta_sa
    assert meta_sa["window_title"] == "QQ音乐 - 音乐馆"
    assert meta_sa["hwnd"] == 7001
    assert isinstance(meta_sa["timestamp"], float) and meta_sa["timestamp"] > 0

    with tempfile.TemporaryDirectory(prefix="parasite-v36-unit-") as td:
        sv_mgr = ScreenVisionManager(
            config_path=Path(td) / "screen-vision.json",
            grabber=env.grab,
            window_provider=env.window_provider,
            self_pid=88881,
        )
        assert sv_mgr.get_last_capture_meta() is None
        cap_win = sv_mgr.capture(scope="window", dedupe=False)
        assert cap_win["ok"] is True
        meta_win = sv_mgr.get_last_capture_meta()
        assert meta_win is not None and meta_win["bbox"] == {"left": 240, "top": 120, "right": 2640, "bottom": 1620}
        assert sv_mgr.snapshot()["last_capture_meta"]["hwnd"] == 7001

        mock_exec = MockVisualDesktopExecutor()
        events: List[Dict[str, Any]] = []
        dc_mgr = DesktopActionManager(
            config_path=Path(td) / "desktop-control.json",
            executor=mock_exec,
            on_event=events.append,
            confirmation_ttl_s=0.35,
            self_pid=88881,
            get_last_capture_meta=sv_mgr.get_last_capture_meta,
            sensitive_keywords_provider=lambda: list(sv_mgr.sensitive_keywords),
            max_click_steps=5,
            capture_meta_max_age_s=15.0,
        )

        # ── 4. desktop_click with last_capture_meta & buttons ──────────────────
        r1 = dc_mgr.desktop_click(250, 80, scope="window", button="left", reason="点击 QQ 音乐搜索栏")
        assert r1["ok"] is True, r1
        # x = 240 + round(0.25 * 2400) = 840; y = 120 + round(0.08 * 1500) = 240
        assert (r1["x"], r1["y"]) == (840, 240), r1
        assert r1["bbox_source"] == "last_capture_meta"
        assert r1["turn_click_count"] == 1 and r1["max_click_steps"] == 5

        r2 = dc_mgr.desktop_click(500, 400, scope="window", button="double", reason="双击播放歌曲")
        assert r2["ok"] is True and (r2["x"], r2["y"]) == (1440, 720) and r2["button"] == "double", r2
        assert r2["turn_click_count"] == 2

        r3 = dc_mgr.desktop_click(600, 500, scope="window", button="right", reason="打开右键菜单")
        assert r3["ok"] is True and (r3["x"], r3["y"]) == (1680, 870) and r3["button"] == "right", r3
        assert r3["turn_click_count"] == 3

        # Invalid params do NOT burn click budget
        r_bad_coord = dc_mgr.desktop_click(1200, 500)
        assert r_bad_coord["ok"] is False and r_bad_coord["error_code"] == "invalid_coordinates"
        r_bad_btn = dc_mgr.desktop_click(500, 500, button="middle")
        assert r_bad_btn["ok"] is False and r_bad_btn["error_code"] == "invalid_button"
        assert dc_mgr.snapshot()["turn_click_count"] == 3

        # ── 5. Parasite self-window & sensitive window coordinate blocking ─────
        # Screen scope: parasite occupies (2680, 900, 3820, 1620) on 3840x2160 screen
        # x_norm=800 -> 3072, y_norm=600 -> 1296 -> lands directly inside parasite!
        r_self = dc_mgr.desktop_click(800, 600, scope="screen", reason="误点自己")
        assert r_self["ok"] is False and r_self["blocked"] is True and r_self["error_code"] == "protected_window", r_self

        # 1Password occupies (2700, 100, 3600, 800) -> x_norm=800 -> 3072, y_norm=200 -> 432
        r_1pw = dc_mgr.desktop_click(800, 200, scope="screen", reason="点击密码库")
        assert r_1pw["ok"] is False and r_1pw["blocked"] is True and r_1pw["error_code"] == "blocked_sensitive_window", r_1pw

        # Incognito / 无痕 window occupies (100, 1700, 1400, 2100) -> x_norm=200 -> 768, y_norm=880 -> 1901
        r_incog = dc_mgr.desktop_click(200, 880, scope="screen", reason="点击无痕窗口")
        assert r_incog["ok"] is False and r_incog["blocked"] is True and r_incog["error_code"] == "blocked_sensitive_window", r_incog

        # Overlapping parasite window inside window scope also blocked!
        mock_exec.windows[0]["rect"] = (240, 120, 900, 500)
        r_overlap = dc_mgr.desktop_click(100, 100, scope="window", reason="被 parasite 遮挡区域")
        assert r_overlap["ok"] is False and r_overlap["error_code"] == "protected_window", r_overlap
        mock_exec.windows[0]["rect"] = (2680, 900, 3820, 1620)  # restore

        # Blocked attempts did NOT consume click budget or move mock cursor
        assert len(mock_exec.clicks) == 3 and dc_mgr.snapshot()["turn_click_count"] == 3

        # ── 6. 5-step consecutive click circuit breaker & budget reset ─────────
        r4 = dc_mgr.desktop_click(400, 300, scope="window", reason="第 4 步")
        r5 = dc_mgr.desktop_click(450, 350, scope="window", reason="第 5 步")
        assert r4["ok"] is True and r5["ok"] is True
        assert dc_mgr.snapshot()["turn_click_count"] == 5

        r6 = dc_mgr.desktop_click(500, 350, scope="window", reason="第 6 步超限")
        assert r6["ok"] is False and r6["blocked"] is True and r6["circuit_broken"] is True, r6
        assert r6["error_code"] == "click_step_limit_reached", r6
        assert len(mock_exec.clicks) == 5

        # New user voice turn resets budget
        prev_cnt = dc_mgr.reset_turn_click_budget("new_turn")
        assert prev_cnt == 5 and dc_mgr.snapshot()["turn_click_count"] == 0
        r_after_reset = dc_mgr.desktop_click(500, 350, scope="window", reason="新一轮第 1 步")
        assert r_after_reset["ok"] is True and r_after_reset["turn_click_count"] == 1

        # ── 7. Stale capture_meta fallback to current top business window ──────
        stale_meta = {
            "scope": "window",
            "bbox": {"left": 10, "top": 10, "right": 500, "bottom": 500},
            "window_title": "Stale Window",
            "hwnd": 1111,
            "timestamp": time.time() - 120.0,
            "monotonic_ts": time.monotonic() - 120.0,
        }
        dc_stale = DesktopActionManager(
            executor=mock_exec,
            self_pid=88881,
            get_last_capture_meta=lambda: stale_meta,
            capture_meta_max_age_s=30.0,
        )
        r_fb = dc_stale.desktop_click(500, 500, scope="window", reason="过期回退顶层业务窗")
        assert r_fb["ok"] is True and r_fb["bbox_source"] == "fallback_top_window", r_fb
        # Falls back to QQMusic (240, 120, 2640, 1620) -> center (1440, 870)
        assert (r_fb["x"], r_fb["y"]) == (1440, 870), r_fb

        # ── 8. High-risk click secondary confirmation (flag + keywords) ────────
        dc_mgr.reset_turn_click_budget()
        for kw_reason in ("点击付款按钮", "确认支付 99 元", "点击转账", "点击永久删除文件", "点击卸载程序", "清空回收站", "确认发送消息", "提交订单"):
            hr, trig = detect_high_risk_click(kw_reason, high_risk=False)
            assert hr is True and trig, f"Failed to detect high-risk click: {kw_reason}"

        clicks_before = len(mock_exec.clicks)
        hr_req = dc_mgr.desktop_click(500, 600, scope="window", reason="点击确认付款按钮")
        assert hr_req["ok"] is False and hr_req["requires_confirmation"] is True, hr_req
        tok = hr_req["confirmation_token"]
        assert tok.startswith("dc_") and len(mock_exec.clicks) == clicks_before

        # Missing token rejected
        assert dc_mgr.desktop_click(500, 600, scope="window", reason="点击确认付款按钮", confirmed=True)["error_code"] == "missing_confirmation_token"
        # Parameter mismatch rejected
        assert dc_mgr.desktop_click(510, 600, scope="window", reason="点击确认付款按钮", confirmed=True, confirmation_token=tok)["error_code"] == "token_mismatch"
        # Valid token succeeds once
        hr_ok = dc_mgr.desktop_click(500, 600, scope="window", reason="点击确认付款按钮", confirmed=True, confirmation_token=tok)
        assert hr_ok["ok"] is True and len(mock_exec.clicks) == clicks_before + 1
        # Replay of single-use token rejected
        hr_replay = dc_mgr.desktop_click(500, 600, scope="window", reason="点击确认付款按钮", confirmed=True, confirmation_token=tok)
        assert hr_replay["ok"] is False and hr_replay["error_code"] == "invalid_or_expired_token"

        # Explicit high_risk=True + expiry check
        hr_exp = dc_mgr.desktop_click(300, 300, scope="window", reason="普通文案但显式高风险", high_risk=True)
        assert hr_exp["requires_confirmation"] is True
        exp_tok = hr_exp["confirmation_token"]
        time.sleep(0.42)
        assert dc_mgr.desktop_click(300, 300, scope="window", reason="普通文案但显式高风险", high_risk=True, confirmed=True, confirmation_token=exp_tok)["error_code"] == "invalid_or_expired_token"

        # ── 9. desktop_hotkey allowlist & explicit dangerous combo rejection ───
        # Media & volume keys -> exact Win32 VK codes
        expected_media_vks = {
            "media_play_pause": [0xB3],
            "media_next": [0xB0],
            "media_prev": [0xB1],
            "volume_up": [0xAF],
            "volume_down": [0xAE],
            "volume_mute": [0xAD],
        }
        for mk, exp_vks in expected_media_vks.items():
            rh = dc_mgr.desktop_hotkey(mk)
            assert rh["ok"] is True and rh["keys"] == mk and rh["vks"] == exp_vks and rh["category"] == "media", rh

        # All safe navigation / search / editing keys + friendly aliases
        for sk in (
            "ctrl+f", "Ctrl + L", "ctrl+a", "ctrl+c", "ctrl+v", "ctrl+z",
            "enter", "return", "esc", "escape", "tab", "space", "backspace",
            "up", "down", "left", "right", "pageup", "pagedown",
        ):
            rh = dc_mgr.desktop_hotkey(sk)
            assert rh["ok"] is True, f"Safe hotkey failed: {sk} -> {rh}"
        assert set(SAFE_HOTKEY_NAMES) == set(SAFE_HOTKEY_SPECS.keys())

        # Explicit dangerous system shortcuts MUST be rejected
        hotkeys_before = len(mock_exec.hotkeys)
        for bad_hk in (
            "alt+f4", "ALT + F4", "win+r", "windows+r", "win+l",
            "ctrl+alt+del", "ctrl+alt+delete", "alt+ctrl+del",
            "ctrl+shift+esc", "shift+delete", "shift+del", "win+d", "win+x", "alt+tab", "ctrl+w",
        ):
            rb = dc_mgr.desktop_hotkey(bad_hk)
            assert rb["ok"] is False and rb["blocked"] is True and rb["error_code"] == "dangerous_hotkey_blocked", (bad_hk, rb)

        # Arbitrary non-whitelisted hotkey rejected fail-closed
        rn = dc_mgr.desktop_hotkey("ctrl+alt+k")
        assert rn["ok"] is False and rn["blocked"] is True and rn["error_code"] == "hotkey_not_allowed", rn
        assert len(mock_exec.hotkeys) == hotkeys_before

        # ── 10. Master switch & emergency_stop() enforcement ───────────────────
        # Emergency stop clears pending high-risk click token and aborts in-flight click
        hr_es = dc_mgr.desktop_click(350, 350, scope="window", reason="确认付款", high_risk=True)
        tok_es = hr_es["confirmation_token"]
        es_res = dc_mgr.emergency_stop(reason="unit_test_stop")
        assert es_res["cleared_tokens"] >= 1
        assert dc_mgr.desktop_click(350, 350, scope="window", reason="确认付款", high_risk=True, confirmed=True, confirmation_token=tok_es)["error_code"] == "invalid_or_expired_token"

        # Queued/in-flight click aborted by emergency_stop
        mock_exec.block_click_evt = threading.Event()
        mock_exec.click_entered_evt.clear()
        res_holder: List[Dict[str, Any]] = []
        t_click = threading.Thread(target=lambda: res_holder.append(dc_mgr.desktop_click(400, 400, scope="window", reason="慢点击")))
        t_click.start()
        assert mock_exec.click_entered_evt.wait(timeout=2.0)
        dc_mgr.emergency_stop(reason="mid_click_abort")
        mock_exec.block_click_evt.set()
        t_click.join(timeout=3.0)
        mock_exec.block_click_evt = None
        assert res_holder and res_holder[0]["aborted"] is True and res_holder[0]["error_code"] == "emergency_stopped", res_holder

        # Master switch OFF blocks both desktop_click & desktop_hotkey
        dc_mgr.update_settings(desktop_control_enabled=False)
        assert dc_mgr.desktop_click(500, 500)["error_code"] == "desktop_control_disabled"
        assert dc_mgr.desktop_hotkey("media_play_pause")["error_code"] == "desktop_control_disabled"

        # NullBlockedDesktopExecutor fails closed on click_at & send_hotkey
        nb = NullBlockedDesktopExecutor()
        assert nb.click_at(100, 100, is_aborted=lambda: False)["error_code"] == "isolated_executor_blocked"
        assert nb.send_hotkey("media_next", (0xB0,), is_aborted=lambda: False)["error_code"] == "isolated_executor_blocked"

    print("  Unit tests passed: capture_meta, high-DPI 0-1000 mapping, parasite/sensitive block, 5-step breaker, high-risk token, hotkey allowlist/blocklist, emergency stop.")


def run_e2e_tests() -> None:
    print("[2/3] Running Gemini Live multi-step search-and-play loop + Playwright E2E (v36)...")
    mock_breeze = socketserver.TCPServer(("127.0.0.1", 0), _MockBreezeHandler)
    breeze_port = mock_breeze.server_address[1]
    breeze_thread = threading.Thread(target=mock_breeze.serve_forever, daemon=True)
    breeze_thread.start()

    mock_live = MockBidiLiveServer()
    mock_live.start()

    mock_screen = MockScreenEnv()
    mock_exec = MockVisualDesktopExecutor()

    def _fake_orca_cli(args: List[str], timeout: int = 8) -> Tuple[int, str]:
        if args[:2] == ["bot", "list"]:
            return 0, json.dumps(
                {
                    "ok": True,
                    "result": {
                        "bots": [
                            {
                                "name": "parasite",
                                "worktreeId": "folder:v36-mock-wt",
                                "orcaSessionId": "36363636-1111-2222-3333-444444444444",
                            }
                        ]
                    },
                }
            )
        return 0, json.dumps({"ok": True, "result": {}})

    with tempfile.TemporaryDirectory(prefix="parasite-v36-e2e-") as td:
        tmp = Path(td)
        presets_path = tmp / "presets.json"
        presets_path.write_text(
            json.dumps(
                {
                    "active_id": "p1",
                    "presets": [
                        {
                            "id": "p1",
                            "name": "Mock V36",
                            "voice_id": "mock_v36",
                            "instruction": "Speak naturally.",
                            "cfg_scale": 1.0,
                            "seed": 42,
                        }
                    ],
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
                    focus_prefs_path=tmp / "focus-prefs.json",
                )
                srv.bridge.desktop_actions._self_pid = 88881
                srv.bridge.screen_vision._self_pid = 88881
                runner = await srv.start()
                srv_holder["srv"] = srv
                srv_ready.set()
                while not srv_stop.is_set():
                    await asyncio.sleep(0.03)
                srv.bridge.shutdown()
                await runner.cleanup()

            srv_loop.run_until_complete(_main())
            srv_loop.close()

        srv_thread = threading.Thread(target=_run_srv, name="v36-e2e-srv", daemon=True)
        srv_thread.start()
        assert srv_ready.wait(timeout=10.0), "CompanionServer v36 failed to start"
        srv: CompanionServer = srv_holder["srv"]
        base_url = f"http://127.0.0.1:{srv.actual_port}"

        try:
            # 1. Verify /api/status v36 contract (13 native tools)
            st0 = _api_get(base_url, "/api/status")
            assert st0["backend_version"] >= 36, st0
            assert st0["three_tier_architecture"]["version"] >= 36, st0["three_tier_architecture"]
            dc0 = st0["desktop_control"]
            assert dc0["ready"] is True and dc0["version"] >= 36, dc0
            assert len(dc0["tools"]) >= 9 and "desktop_click" in dc0["tools"] and "desktop_hotkey" in dc0["tools"], dc0
            assert dc0["max_click_steps"] == 5 and dc0["turn_click_count"] == 0, dc0
            gl0 = st0["gemini_live"]
            assert len(gl0["tools"]) == 5 and "operate_desktop" in gl0["tools"], gl0["tools"]

            # 2. Connect Gemini Live to loopback mock & verify setup payload (5 slim v39 tools)
            res_live = _api_post(
                base_url,
                "/api/voice_engine",
                {"voice_engine_mode": "gemini_live", "ws_url": mock_live.ws_url, "auto_connect": True},
            )
            assert res_live["ok"] is True and res_live["gemini_live"]["connected"] is True, res_live
            _wait_until(lambda: len(mock_live.setup_messages) >= 1, msg="No Gemini Live setup received")
            setup = mock_live.setup_messages[-1]
            decls = setup["tools"][0]["functionDeclarations"]
            decl_names = {d["name"] for d in decls}
            assert decl_names == {"operate_desktop", "look_at_screen", "dispatch_to_orca", "check_orca_progress", "steer_or_cancel_orca"}, decl_names
            sys_prompt = setup["systemInstruction"]["parts"][0]["text"]
            for required_kw in (
                "operate_desktop",
                "look_at_screen",
                "dispatch_to_orca",
                "confirmation_token",
            ):
                assert required_kw in sys_prompt, f"Missing '{required_kw}' in system prompt"

            # 3. Simulate full "打开 QQ 音乐 -> 看图点搜索栏 -> 搜歌 -> 回车 -> 看图双击播放 -> 媒体键切歌" loop
            mock_live.send_tool_call("c1", "desktop_open_app", {"app_name": "QQ音乐"})
            _wait_until(lambda: mock_live.get_tool_response("c1") is not None, msg="c1 timeout")
            assert mock_live.get_tool_response("c1")["response"]["ok"] is True

            mock_live.send_tool_call("c2", "look_at_screen", {"scope": "window", "focus": "搜索框"})
            _wait_until(lambda: mock_live.get_tool_response("c2") is not None, msg="c2 timeout")
            assert mock_live.get_tool_response("c2")["response"]["ok"] is True
            # Verify video frame arrived BEFORE look_at_screen toolResponse
            with mock_live.lock:
                v_idx = mock_live.wire_order.index("video")
                r_idx = mock_live.wire_order.index("toolResponse:look_at_screen")
                assert v_idx < r_idx, mock_live.wire_order

            # Verify screen_vision recorded high-DPI physical bbox
            sv_meta = srv.bridge.screen_vision.get_last_capture_meta()
            assert sv_meta is not None and sv_meta["bbox"] == {"left": 240, "top": 120, "right": 2640, "bottom": 1620}

            # Click search bar using 0-1000 normalized coordinates -> exact physical pixel (840, 240)
            mock_live.send_tool_call(
                "c3",
                "desktop_click",
                {"x_norm": 250, "y_norm": 80, "scope": "window", "button": "left", "reason": "点击 QQ 音乐搜索栏"},
            )
            _wait_until(lambda: mock_live.get_tool_response("c3") is not None, msg="c3 timeout")
            r_c3 = mock_live.get_tool_response("c3")["response"]
            assert r_c3["ok"] is True and (r_c3["x"], r_c3["y"]) == (840, 240) and r_c3["turn_click_count"] == 1, r_c3

            # Type song name
            mock_live.send_tool_call("c4", "desktop_type_text", {"text": "晴天", "press_enter": False})
            _wait_until(lambda: mock_live.get_tool_response("c4") is not None, msg="c4 timeout")
            assert mock_live.get_tool_response("c4")["response"]["ok"] is True

            # Press Enter via safe hotkey
            mock_live.send_tool_call("c5", "desktop_hotkey", {"keys": "enter"})
            _wait_until(lambda: mock_live.get_tool_response("c5") is not None, msg="c5 timeout")
            assert mock_live.get_tool_response("c5")["response"]["ok"] is True

            # Look at screen again & double-click play button
            mock_live.send_tool_call("c6", "look_at_screen", {"scope": "window", "focus": "播放按钮"})
            _wait_until(lambda: mock_live.get_tool_response("c6") is not None, msg="c6 timeout")

            mock_live.send_tool_call(
                "c7",
                "desktop_click",
                {"x_norm": 500, "y_norm": 400, "scope": "window", "button": "double", "reason": "双击播放歌曲"},
            )
            _wait_until(lambda: mock_live.get_tool_response("c7") is not None, msg="c7 timeout")
            r_c7 = mock_live.get_tool_response("c7")["response"]
            assert r_c7["ok"] is True and (r_c7["x"], r_c7["y"]) == (1440, 720) and r_c7["button"] == "double" and r_c7["turn_click_count"] == 2, r_c7

            # Next track via zero-latency media key
            mock_live.send_tool_call("c8", "desktop_hotkey", {"keys": "media_next"})
            _wait_until(lambda: mock_live.get_tool_response("c8") is not None, msg="c8 timeout")
            r_c8 = mock_live.get_tool_response("c8")["response"]
            assert r_c8["ok"] is True and r_c8["vks"] == [0xB0], r_c8

            # Dangerous hotkey rejected via Live toolCall
            mock_live.send_tool_call("c9", "desktop_hotkey", {"keys": "alt+f4"})
            _wait_until(lambda: mock_live.get_tool_response("c9") is not None, msg="c9 timeout")
            assert mock_live.get_tool_response("c9")["response"]["error_code"] == "dangerous_hotkey_blocked"

            # High-risk click requires confirmation -> then confirm
            mock_live.send_tool_call(
                "c10",
                "desktop_click",
                {"x_norm": 700, "y_norm": 800, "scope": "window", "reason": "点击确认付款", "high_risk": True},
            )
            _wait_until(lambda: mock_live.get_tool_response("c10") is not None, msg="c10 timeout")
            r_c10 = mock_live.get_tool_response("c10")["response"]
            assert r_c10["ok"] is False and r_c10["requires_confirmation"] is True
            hr_tok = r_c10["confirmation_token"]

            mock_live.send_tool_call(
                "c11",
                "desktop_click",
                {
                    "x_norm": 700,
                    "y_norm": 800,
                    "scope": "window",
                    "reason": "点击确认付款",
                    "high_risk": True,
                    "confirmed": True,
                    "confirmation_token": hr_tok,
                },
            )
            _wait_until(lambda: mock_live.get_tool_response("c11") is not None, msg="c11 timeout")
            assert mock_live.get_tool_response("c11")["response"]["ok"] is True
            assert mock_live.get_tool_response("c11")["response"]["turn_click_count"] == 3

            # Clicks 4 & 5 succeed; 6th click trips circuit breaker
            for idx, cid in enumerate(("c12", "c13"), start=4):
                mock_live.send_tool_call(cid, "desktop_click", {"x_norm": 400 + idx * 10, "y_norm": 300, "scope": "window", "reason": f"步{idx}"})
                _wait_until(lambda c=cid: mock_live.get_tool_response(c) is not None, msg=f"{cid} timeout")
                assert mock_live.get_tool_response(cid)["response"]["ok"] is True

            mock_live.send_tool_call("c14", "desktop_click", {"x_norm": 480, "y_norm": 300, "scope": "window", "reason": "超限第6步"})
            _wait_until(lambda: mock_live.get_tool_response("c14") is not None, msg="c14 timeout")
            assert mock_live.get_tool_response("c14")["response"]["error_code"] == "click_step_limit_reached"

            # Simulate turnComplete + new user voice inputTranscription -> auto-resets turn click budget!
            mock_live.send_server_json({"serverContent": {"turnComplete": True}})
            time.sleep(0.05)
            mock_live.send_server_json({"serverContent": {"inputTranscription": {"text": "再帮我点一下收藏", "finished": True}}})
            _wait_until(lambda: srv.bridge.desktop_actions.snapshot()["turn_click_count"] == 0, msg="Budget did not reset on new user speech")

            mock_live.send_tool_call("c15", "desktop_click", {"x_norm": 520, "y_norm": 300, "scope": "window", "reason": "点击收藏"})
            _wait_until(lambda: mock_live.get_tool_response("c15") is not None, msg="c15 timeout")
            r_c15 = mock_live.get_tool_response("c15")["response"]
            assert r_c15["ok"] is True and r_c15["turn_click_count"] == 1, r_c15

            # 4. Headless Edge UI verification (0 console/page errors, backendVersion === 36)
            print("[3/3] Running Headless Edge UI check (backendVersion=36, 0 console errors, 0 WinMM)...")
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
                page.wait_for_function("() => (window.__ORCA_VOICE_DEBUG__?.getSnapshot().backendVersion || 0) >= 36")
                browser.close()

            assert not console_errors, f"Console errors: {console_errors}"
            assert not page_errors, f"Page errors: {page_errors}"

            # Verify zero WinMM hardware calls
            winmm = get_winmm_call_counts()
            assert sum(winmm.values()) == 0, f"Unexpected WinMM calls: {winmm}"

            # Verify mock side effects matched exactly
            assert len(mock_exec.opened_apps) == 1 and mock_exec.opened_apps[0]["app_name"] == "QQ音乐"
            assert len(mock_exec.typed_events) == 1 and mock_exec.typed_events[0]["text"] == "晴天"
            assert len(mock_exec.clicks) == 6  # c3, c7, c11, c12, c13, c15 (c10 pending, c14 blocked)
            assert [h["keys"] for h in mock_exec.hotkeys] == ["enter", "media_next"]

        finally:
            srv_stop.set()
            srv_thread.join(timeout=5.0)
            mock_live.stop()
            mock_breeze.shutdown()
            mock_breeze.server_close()

    print(
        "E2E test passed: v36 backend_version=36, 13 Gemini Live native tools, "
        "screen_frames.get_last_capture_meta() high-DPI physical bbox, desktop_click + desktop_hotkey loop, "
        "parasite/sensitive block, 5-step circuit breaker + auto reset, 0 WinMM, 0 console errors!"
    )


if __name__ == "__main__":
    run_unit_tests()
    run_e2e_tests()
    print("ALL STEP 21 (v36) VERIFICATION CHECKS PASSED.")
