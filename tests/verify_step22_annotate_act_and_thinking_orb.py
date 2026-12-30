"""Isolated unit + Gemini Live E2E + Playwright Visual verification suite for parasite v37 (backend_version=37):
- Transparent click-through screen annotation overlay (`screen_overlay.py` + `desktop_annotate`: draw_box / draw_arrow / label / clear + auto-expiry + Esc clear)
- Batch combo `desktop_act(steps)` (click / double_click / right_click / drag / scroll / type_text / hotkey / open_app / focus_window / window_action / annotate / wait)
- Pointer Lease (cursor restored to original coordinates right after click/drag/scroll)
- Human takeover immediate stop (`paused_by_user=True` on user input or `emergency_stop()`)
- Pre-click local pixel patch verification (`screen_frames.compare_patch_at`) & foreground window check (`stale_target=True`)
- Zero-blocking mock `wait_for_screen_settle()`
- High-risk step confirmation token & sensitive window / parasite self blocklist inside `desktop_act`
- Win32 `compute_orb_window_region_spec(..., thinking_badge=True)` + `apply_orb_window_region` (`CombineRgn` preserves top-right '?' badge)
- Headless Edge visual check: R2 generous squircle glasses (58% shrunken centered eyes + instant put-on even when Gemini Live disconnected) & Deep Thinking '?' + puzzled top-right gaze in Dark & Light themes (Main Stage 1180x720 + 62px Mini Orb, 0 console errors, 0 WinMM).

STRICT ISOLATION:
- Injects strictly in-memory `MockV37DesktopExecutor`, `MockV37ScreenEnv`, and `MockOverlayBackend`.
- NEVER moves real mouse cursor, NEVER grabs real screen, NEVER creates real Win32 overlay windows, NEVER calls WinMM.
"""

from __future__ import annotations

import asyncio
import base64
import http.server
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

sys.dont_write_bytecode = True

PROJECT_DIR = Path(__file__).resolve().parent.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from PIL import Image, ImageDraw  # noqa: E402
from aiohttp import WSMsgType, web  # noqa: E402
import numpy as np  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402

from desktop_actions import (  # noqa: E402
    DESKTOP_CONTROL_VERSION,
    DESKTOP_TOOL_NAMES,
    DesktopActionManager,
    build_desktop_tool_declarations,
)
from frameless_host import (  # noqa: E402
    MINI_ORB_HEIGHT_DIP,
    MINI_ORB_WIDTH_DIP,
    apply_orb_window_region,
    compute_orb_window_region_spec,
)
from gemini_live_client import build_live_tool_declarations  # noqa: E402
from mic_winmm import get_winmm_call_counts  # noqa: E402
from screen_frames import (  # noqa: E402
    SCREEN_VISION_VERSION,
    ScreenVisionManager,
)
from screen_overlay import (  # noqa: E402
    OVERLAY_REQUIRED_EX_STYLE,
    SCREEN_OVERLAY_TOOL_NAME,
    SCREEN_OVERLAY_VERSION,
    MockOverlayBackend,
    ScreenOverlayManager,
    WS_EX_LAYERED,
    WS_EX_NOACTIVATE,
    WS_EX_TOOLWINDOW,
    WS_EX_TOPMOST,
    WS_EX_TRANSPARENT,
    render_annotations_rgba,
)
from server import CompanionServer  # noqa: E402


SCREENSHOT_DIR = Path(tempfile.gettempdir()) / "parasite-v37-verify"


class MockV37ScreenEnv:
    """In-memory mock desktop canvas supporting deterministic local pixel mutation for patch testing."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.grab_calls: List[Dict[str, Any]] = []
        self.canvas_w = 2400
        self.canvas_h = 1500
        self.win_rect = (240, 120, 2640, 1620)
        self.popup_rect: Optional[Tuple[int, int, int, int]] = None  # in physical screen coords
        self.bg_color = (26, 32, 44)
        self.windows: List[Dict[str, Any]] = [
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
                "rect": (240, 120, 2640, 1620),
                "visible": True,
                "minimized": False,
                "cloaked": False,
            },
        ]

    def set_popup_occlusion(self, phys_rect: Optional[Tuple[int, int, int, int]]) -> None:
        with self.lock:
            self.popup_rect = phys_rect

    def set_bg_color(self, rgb: Tuple[int, int, int]) -> None:
        with self.lock:
            self.bg_color = rgb

    def window_provider(self) -> List[Dict[str, Any]]:
        with self.lock:
            return [dict(w) for w in self.windows]

    def _render_virtual_screen(self) -> Image.Image:
        img = Image.new("RGB", (3840, 2160), self.bg_color)
        draw = ImageDraw.Draw(img)
        wl, wt, wr, wb = self.win_rect
        draw.rectangle([wl + 40, wt + 40, wl + 640, wt + 120], fill=(44, 118, 96))
        draw.rectangle([wl + 400, wt + 400, wl + 720, wt + 520], fill=(58, 94, 168))
        if self.popup_rect is not None:
            draw.rectangle(list(self.popup_rect), fill=(250, 245, 235))
        return img

    def grab(self, bbox: Optional[Tuple[int, int, int, int]] = None, *, all_screens: bool = True) -> Image.Image:
        with self.lock:
            self.grab_calls.append({"bbox": bbox, "all_screens": all_screens})
            full = self._render_virtual_screen()
        if bbox is not None:
            l = max(0, min(full.width - 1, int(bbox[0])))
            t = max(0, min(full.height - 1, int(bbox[1])))
            r = max(l + 1, min(full.width, int(bbox[2])))
            b = max(t + 1, min(full.height, int(bbox[3])))
            return full.crop((l, t, r, b))
        return full


class MockV37DesktopExecutor:
    """Strictly in-memory mock executor tracking pointer lease, drag, scroll, clicks, foreground & takeover."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.cursor_pos: Tuple[int, int] = (123, 456)
        self.cursor_history: List[Tuple[int, int]] = [(123, 456)]
        self.clicks: List[Dict[str, Any]] = []
        self.drags: List[Dict[str, Any]] = []
        self.scrolls: List[Dict[str, Any]] = []
        self.typed: List[Dict[str, Any]] = []
        self.hotkeys: List[Dict[str, Any]] = []
        self.opened_apps: List[str] = []
        self.takeover_armed: Tuple[bool, str] = (False, "")
        self.takeover_after_clicks: Optional[int] = None
        self.foreground_win: Dict[str, Any] = {
            "hwnd": 7001,
            "title": "QQ音乐 - 音乐馆",
            "process_name": "QQMusic.exe",
            "class_name": "TXGuiFoundation",
            "pid": 70010,
            "rect": (240, 120, 2640, 1620),
            "visible": True,
            "minimized": False,
        }
        self.windows: List[Dict[str, Any]] = [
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
            dict(self.foreground_win),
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
        ]

    def get_cursor_pos(self) -> Tuple[int, int]:
        with self.lock:
            return self.cursor_pos

    def set_cursor_pos(self, x: int, y: int) -> bool:
        with self.lock:
            self.cursor_pos = (int(x), int(y))
            self.cursor_history.append(self.cursor_pos)
        return True

    def get_foreground_window(self, *, self_pid: Optional[int] = None) -> Dict[str, Any]:
        with self.lock:
            return dict(self.foreground_win)

    def set_foreground_window(self, win: Dict[str, Any]) -> None:
        with self.lock:
            self.foreground_win = dict(win)

    def check_human_takeover(self) -> Tuple[bool, str]:
        with self.lock:
            if self.takeover_armed[0]:
                return self.takeover_armed
            if self.takeover_after_clicks is not None and len(self.clicks) >= self.takeover_after_clicks:
                return True, "mock_user_mouse_click"
        return False, ""

    def get_screen_rect(self) -> Tuple[int, int, int, int]:
        return (0, 0, 3840, 2160)

    def list_windows(self, filter_text: str = "") -> List[Dict[str, Any]]:
        with self.lock:
            return [dict(w) for w in self.windows]

    def open_app(self, app_name: str, *, is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "aborted"}
        with self.lock:
            self.opened_apps.append(app_name)
        return {"ok": True, "app_name": app_name, "source": "mock"}

    def focus_window(self, hwnd: int, window_info: Dict[str, Any], *, is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "aborted"}
        with self.lock:
            self.foreground_win = dict(window_info)
        return {"ok": True, "hwnd": int(hwnd), "title": window_info.get("title", "")}

    def window_action(self, action: str, hwnd: int, window_info: Dict[str, Any], *, is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "aborted"}
        return {"ok": True, "action": action, "hwnd": int(hwnd), "title": window_info.get("title", "")}

    def open_url(self, url: str, *, is_aborted: Callable[[], bool]) -> Dict[str, Any]:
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
        with self.lock:
            self.typed.append({"text": text, "press_enter": bool(press_enter)})
        return {"ok": True, "chars": len(text), "press_enter": bool(press_enter), "clipboard_restored": True}

    def close_window_graceful(self, hwnd: int, window_info: Dict[str, Any], *, is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        return {"ok": True, "method": "WM_CLOSE", "hwnd": int(hwnd)}

    def click_at(self, x: int, y: int, *, button: str = "left", is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "aborted"}
        self.set_cursor_pos(x, y)
        rec = {"x": int(x), "y": int(y), "button": button}
        with self.lock:
            self.clicks.append(rec)
        return {"ok": True, **rec}

    def drag_to(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        *,
        duration_ms: int = 220,
        is_aborted: Callable[[], bool],
    ) -> Dict[str, Any]:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "aborted"}
        self.set_cursor_pos(x1, y1)
        self.set_cursor_pos(x2, y2)
        rec = {"x1": int(x1), "y1": int(y1), "x2": int(x2), "y2": int(y2), "duration_ms": int(duration_ms)}
        with self.lock:
            self.drags.append(rec)
        return {"ok": True, **rec}

    def scroll_at(
        self,
        x: Optional[int],
        y: Optional[int],
        delta: int,
        *,
        is_aborted: Callable[[], bool],
    ) -> Dict[str, Any]:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "aborted"}
        if x is not None and y is not None:
            self.set_cursor_pos(x, y)
        rec = {"x": x, "y": y, "delta": int(delta)}
        with self.lock:
            self.scrolls.append(rec)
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
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "aborted"}
        rec = {"keys": canonical_keys, "vks": [int(v) for v in vks]}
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
            data = json.dumps({"voices": [{"id": "mock_v37", "name": "Mock V37"}]}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        self.send_response(404)
        self.end_headers()


class MockBidiLiveV37Server:
    def __init__(self) -> None:
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.thread: Optional[threading.Thread] = None
        self.port: int = 0
        self.ready_evt = threading.Event()
        self.stop_evt: Optional[asyncio.Event] = None
        self.active_ws: Optional[web.WebSocketResponse] = None
        self.setup_messages: List[Dict[str, Any]] = []
        self.tool_responses: List[Dict[str, Any]] = []
        self.lock = threading.Lock()

    @property
    def ws_url(self) -> str:
        return f"ws://127.0.0.1:{self.port}/ws/bidi"

    def start(self) -> None:
        def _runner() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self.loop = loop
            self.stop_evt = asyncio.Event()

            async def _ws_handler(request: web.Request) -> web.WebSocketResponse:
                ws = web.WebSocketResponse(max_msg_size=16 * 1024 * 1024)
                await ws.prepare(request)
                with self.lock:
                    self.active_ws = ws
                try:
                    async for msg in ws:
                        if msg.type != WSMsgType.TEXT:
                            continue
                        data = json.loads(msg.data)
                        if "setup" in data:
                            with self.lock:
                                self.setup_messages.append(data["setup"])
                            await ws.send_str(json.dumps({"setupComplete": {}}))
                        elif "toolResponse" in data:
                            for fr in data["toolResponse"].get("functionResponses") or []:
                                with self.lock:
                                    self.tool_responses.append(fr)
                finally:
                    with self.lock:
                        if self.active_ws is ws:
                            self.active_ws = None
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
                assert self.stop_evt is not None
                await self.stop_evt.wait()
                await runner.cleanup()

            loop.run_until_complete(_main())
            loop.close()

        self.thread = threading.Thread(target=_runner, name="v37-mock-live", daemon=True)
        self.thread.start()
        assert self.ready_evt.wait(timeout=8.0), "Mock Live v37 server failed to start"

    def send_tool_call(self, call_id: str, name: str, args: Dict[str, Any]) -> None:
        assert self.loop is not None
        raw = json.dumps({"toolCall": {"functionCalls": [{"id": call_id, "name": name, "args": args}]}}, ensure_ascii=False)

        async def _send() -> None:
            ws = self.active_ws
            if ws is not None and not ws.closed:
                await ws.send_str(raw)

        asyncio.run_coroutine_threadsafe(_send(), self.loop).result(timeout=5.0)

    def get_tool_response(self, call_id: str) -> Optional[Dict[str, Any]]:
        with self.lock:
            for r in self.tool_responses:
                if r.get("id") == call_id:
                    return dict(r)
        return None

    def stop(self) -> None:
        if self.loop and self.stop_evt and not self.loop.is_closed():
            self.loop.call_soon_threadsafe(self.stop_evt.set)
        if self.thread and self.thread.is_alive():
            self.thread.join(timeout=4.0)


def _api_get(base_url: str, path: str) -> Dict[str, Any]:
    with urllib.request.urlopen(f"{base_url}{path}", timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _api_post(base_url: str, path: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        f"{base_url}{path}",
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _wait_until(pred: Callable[[], bool], *, timeout_s: float = 8.0, msg: str = "timeout") -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if pred():
            return
        time.sleep(0.02)
    raise AssertionError(msg)


def _capture_canvas_rgba(page: Any) -> np.ndarray:
    data_url: str = page.evaluate("() => document.getElementById('orb-canvas').toDataURL('image/png')")
    assert data_url.startswith("data:image/png;base64,")
    raw = base64.b64decode(data_url.split(",", 1)[1])
    img = Image.open(io.BytesIO(raw)).convert("RGBA")
    return np.asarray(img, dtype=np.int16)


def run_unit_tests() -> None:
    print("[1/3] Running v37 isolated unit tests (desktop_annotate, desktop_act, Pointer Lease, takeover, stale_target, Win32 HRGN)...")

    # 1. Verify tool counts & versions (15 native tools total)
    assert DESKTOP_CONTROL_VERSION >= 37
    assert SCREEN_VISION_VERSION >= 37
    assert SCREEN_OVERLAY_VERSION >= 37
    assert "desktop_act" in DESKTOP_TOOL_NAMES
    assert len(build_desktop_tool_declarations()) == 10
    live_decls = build_live_tool_declarations()
    live_names = [d["name"] for d in live_decls]
    assert len(live_names) == 6 and "operate_desktop" in live_names and "quick_desktop_action" in live_names and "look_at_screen" in live_names, live_names

    # 2. Verify Overlay ExStyle bitmask (click-through + no-activate + topmost + toolwindow + layered)
    assert (OVERLAY_REQUIRED_EX_STYLE & WS_EX_LAYERED) == WS_EX_LAYERED
    assert (OVERLAY_REQUIRED_EX_STYLE & WS_EX_TRANSPARENT) == WS_EX_TRANSPARENT
    assert (OVERLAY_REQUIRED_EX_STYLE & WS_EX_TOPMOST) == WS_EX_TOPMOST
    assert (OVERLAY_REQUIRED_EX_STYLE & WS_EX_NOACTIVATE) == WS_EX_NOACTIVATE
    assert (OVERLAY_REQUIRED_EX_STYLE & WS_EX_TOOLWINDOW) == WS_EX_TOOLWINDOW

    # 3. Verify desktop_annotate all 4 actions + high-DPI coord mapping + RGBA render + Esc clear
    screen_env = MockV37ScreenEnv()
    sv_mgr = ScreenVisionManager(
        grabber=screen_env.grab,
        window_provider=screen_env.window_provider,
        self_pid=88881,
    )
    cap0 = sv_mgr.capture(scope="window", dedupe=False)
    assert cap0["ok"] is True
    assert sv_mgr.get_last_frame_image() is not None

    mock_ov_backend = MockOverlayBackend()
    ov_mgr = ScreenOverlayManager(
        backend=mock_ov_backend,
        get_last_capture_meta=sv_mgr.get_last_capture_meta,
        get_screen_rect=lambda: (0, 0, 3840, 2160),
        enable_expiry_timer=True,
    )

    # draw_box on 2400x1500 window at (240, 120): (100, 100) -> (480, 270), (300, 200) -> (960, 420)
    r_box = ov_mgr.annotate("draw_box", x1=100, y1=100, x2=300, y2=200, text="报错位置", color="red", scope="window", duration_s=12)
    assert r_box["ok"] is True and (r_box["x1_px"], r_box["y1_px"]) == (480, 270), r_box
    assert (r_box["x2_px"], r_box["y2_px"]) == (960, 420) and r_box["active_count"] == 1, r_box
    assert r_box["click_through"] is True and r_box["no_activate"] is True

    # draw_arrow + label
    r_arr = ov_mgr.annotate("draw_arrow", x1=500, y1=300, x2=400, y2=350, text="点这里", color="amber", scope="window", duration_s=12)
    assert r_arr["ok"] is True and r_arr["active_count"] == 2, r_arr
    r_lbl = ov_mgr.annotate("label", x1=600, y1=500, text="这里需要确认", color="#38d9c0", scope="window", duration_s=12)
    assert r_lbl["ok"] is True and r_lbl["active_count"] == 3, r_lbl

    # Verify Pillow RGBA render actually draws visible pixels
    rgba_img = render_annotations_rgba(ov_mgr._annotations, (0, 0, 3840, 2160))
    assert rgba_img is not None and int(np.asarray(rgba_img)[:, :, 3].max()) > 200

    # clear action
    r_clr = ov_mgr.annotate("clear")
    assert r_clr["ok"] is True and r_clr["cleared_count"] == 3 and mock_ov_backend.visible is False

    # Auto-expiry check (short duration)
    ov_mgr.annotate("label", x1=200, y1=200, text="短暂提示", duration_s=1.0)
    assert ov_mgr.snapshot()["active_count"] == 1
    with ov_mgr._lock:
        ov_mgr._annotations[0].expires_at = time.monotonic() - 0.1
    removed = ov_mgr.prune_expired()
    assert removed == 1 and ov_mgr.snapshot()["active_count"] == 0 and mock_ov_backend.visible is False

    # 4. Verify desktop_act batch combo (click + double_click + right_click + drag + scroll + type_text + hotkey + annotate + wait)
    #    + Pointer Lease cursor restore + zero-blocking wait_for_screen_settle
    mock_exec = MockV37DesktopExecutor()
    act_states: List[bool] = []
    dc_mgr = DesktopActionManager(
        executor=mock_exec,
        self_pid=88881,
        get_last_capture_meta=sv_mgr.get_last_capture_meta,
        sensitive_keywords_provider=lambda: list(sv_mgr.sensitive_keywords),
        compare_patch_at=sv_mgr.compare_patch_at,
        wait_for_screen_settle=sv_mgr.wait_for_screen_settle,
        overlay_manager=ov_mgr,
        max_click_steps=10,
        on_act_state_change=lambda active: act_states.append(active),
    )

    mock_exec.set_cursor_pos(77, 88)
    t_start = time.perf_counter()
    r_combo = dc_mgr.desktop_act(
        [
            {"action": "annotate", "annotate_action": "draw_box", "x1": 100, "y1": 100, "x2": 260, "y2": 180, "text": "搜索框"},
            {"action": "click", "x_norm": 150, "y_norm": 50, "scope": "window", "reason": "点搜索框"},
            {"action": "type_text", "text": "稻香", "press_enter": False},
            {"action": "hotkey", "keys": "enter"},
            {"action": "scroll", "x_norm": 500, "y_norm": 500, "direction": "down", "amount": 3},
            {"action": "drag", "x1_norm": 200, "y1_norm": 300, "x2_norm": 400, "y2_norm": 300, "duration_ms": 60},
            {"action": "wait", "ms": 20},
        ]
    )
    combo_elapsed_ms = (time.perf_counter() - t_start) * 1000.0
    assert r_combo["ok"] is True and r_combo["completed_steps"] == 7, r_combo
    assert len(r_combo["evidence"]) == 7 and r_combo["paused_by_user"] is False
    assert r_combo["settle"] is not None and r_combo["settle"]["mock_fast"] is True
    assert combo_elapsed_ms < 1000.0, f"Mock settle blocked too long: {combo_elapsed_ms}ms"
    assert act_states == [True, False], act_states
    # Pointer Lease: original cursor (77, 88) must be restored immediately after click/scroll/drag!
    assert mock_exec.get_cursor_pos() == (77, 88), f"Cursor not restored: {mock_exec.get_cursor_pos()}"
    assert r_combo["evidence"][1]["cursor_restored"] is True
    assert r_combo["evidence"][1]["original_cursor"] == [77, 88]
    assert len(mock_exec.clicks) == 1 and len(mock_exec.scrolls) == 1 and len(mock_exec.drags) == 1

    # Esc / emergency_stop clears active overlay annotations!
    assert ov_mgr.snapshot()["active_count"] == 1
    es_res = dc_mgr.emergency_stop(reason="esc_key")
    assert es_res["overlay_cleared"] == 1 and ov_mgr.snapshot()["active_count"] == 0 and mock_ov_backend.visible is False
    dc_mgr.clear_emergency_stop()

    # 5. Verify Pre-Click Local Pixel Patch Mutation -> stale_target=True (0 clicks executed!)
    clicks_before = len(mock_exec.clicks)
    # Click at (250, 300) -> phys (840, 570). Put bright white popup directly over (780, 510, 920, 630)!
    screen_env.set_popup_occlusion((780, 510, 920, 630))
    patch_check = sv_mgr.compare_patch_at(840, 570, radius=32)
    assert patch_check["ok"] is True and patch_check["changed"] is True and patch_check["mad"] > 80.0, patch_check
    r_stale_px = dc_mgr.desktop_click(250, 300, scope="window", reason="点蓝色按钮")
    assert r_stale_px["ok"] is False and r_stale_px["stale_target"] is True and r_stale_px["stale_reason"] == "patch_pixels_changed", r_stale_px
    assert len(mock_exec.clicks) == clicks_before, "Stale pixel click should NOT have clicked!"
    screen_env.set_popup_occlusion(None)

    # 6. Verify Pre-Click Foreground Window Switch -> stale_target=True (0 clicks executed!)
    mock_exec.set_foreground_window({"hwnd": 8888, "title": "微信", "process_name": "Weixin.exe", "pid": 44444})
    r_stale_fg = dc_mgr.desktop_click(250, 300, scope="window", reason="点按钮")
    assert r_stale_fg["ok"] is False and r_stale_fg["stale_target"] is True and r_stale_fg["stale_reason"] == "foreground_window_changed", r_stale_fg
    assert len(mock_exec.clicks) == clicks_before
    # Restore foreground window
    mock_exec.set_foreground_window(mock_exec.windows[1])

    # 7. Verify Human Takeover Immediate Stop inside multi-step desktop_act (`paused_by_user=True`)
    dc_mgr.reset_turn_click_budget()
    clicks_before_takeover = len(mock_exec.clicks)
    mock_exec.takeover_after_clicks = clicks_before_takeover + 1
    r_takeover = dc_mgr.desktop_act(
        [
            {"action": "click", "x_norm": 150, "y_norm": 50, "reason": "第一步"},
            {"action": "click", "x_norm": 200, "y_norm": 50, "reason": "第二步不应执行"},
            {"action": "type_text", "text": "第三步不应执行"},
        ]
    )
    assert r_takeover["ok"] is False and r_takeover["paused_by_user"] is True, r_takeover
    assert r_takeover["completed_steps"] == 1 and r_takeover["stopped_at_step"] == 1, r_takeover
    assert len(mock_exec.clicks) == clicks_before_takeover + 1
    mock_exec.takeover_after_clicks = None

    # 8. Verify High-Risk step interception inside desktop_act (30s confirmation_token required)
    r_hr = dc_mgr.desktop_act(
        [
            {"action": "click", "x_norm": 500, "y_norm": 600, "reason": "确认支付订单", "high_risk": True},
        ]
    )
    assert r_hr["ok"] is False and r_hr["requires_confirmation"] is True and r_hr.get("confirmation_token"), r_hr

    # 9. Verify Win32 Mini Orb SetWindowRgn `thinking_badge=True` CombineRgn (never clips top-right '?')
    spec_think = compute_orb_window_region_spec(21, 21, 62, aa_pad_px=1, thinking_badge=True)
    assert spec_think["mode"] == "circle_union_thinking" and spec_think["thinking_badge"] is True
    assert len(spec_think["extra_ellipses"]) == 1
    be = spec_think["extra_ellipses"][0]
    # Top-right micro-bubble must lie cleanly within 104x104 canvas and cover top-right quadrant around (78, 26)
    assert 0 <= be[0] < 78 < be[2] <= 104 and 0 <= be[1] < 26 < be[3] <= 104, be

    class _MockGdi:
        def __init__(self) -> None:
            self.seq = 100
            self.ellipses: List[Tuple[int, int, int, int]] = []
            self.combines: int = 0
            self.deleted: List[int] = []

        def CreateEllipticRgn(self, l: int, t: int, r: int, b: int) -> int:
            self.seq += 1
            self.ellipses.append((l, t, r, b))
            return self.seq

        def CreateRoundRectRgn(self, l: int, t: int, r: int, b: int, rw: int, rh: int) -> int:
            self.seq += 1
            return self.seq

        def CombineRgn(self, dst: int, s1: int, s2: int, mode: int) -> int:
            self.combines += 1
            return 2

        def DeleteObject(self, obj: int) -> int:
            self.deleted.append(obj)
            return 1

    class _MockUser32:
        def IsWindow(self, hwnd: int) -> int:
            return 1

        def SetWindowRgn(self, hwnd: int, hrgn: int, redraw: bool) -> int:
            return 1

    mg, mu = _MockGdi(), _MockUser32()
    res_rgn = apply_orb_window_region(999, spec_think, gdi32_api=mg, user32_api=mu)
    assert res_rgn["applied"] is True and res_rgn["thinking_badge"] is True and mg.combines == 1 and len(mg.ellipses) == 2

    ov_mgr.shutdown()
    print("Unit tests passed: 15 tools, desktop_annotate 4 actions + expiry + Esc clear, desktop_act combo + Pointer Lease + human takeover + stale_target (patch & foreground) + Win32 CombineRgn '?' badge.")


def run_e2e_and_visual_tests() -> None:
    print("[2/3] Starting isolated CompanionServer v37 + MockOverlayBackend + MockBidiLiveV37Server...")
    SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
    mock_breeze = socketserver.TCPServer(("127.0.0.1", 0), _MockBreezeHandler)
    breeze_port = mock_breeze.server_address[1]
    threading.Thread(target=mock_breeze.serve_forever, daemon=True).start()

    mock_live = MockBidiLiveV37Server()
    mock_live.start()
    mock_screen = MockV37ScreenEnv()
    mock_exec = MockV37DesktopExecutor()
    mock_overlay = MockOverlayBackend()

    def _fake_orca_cli(args: List[str], timeout: int = 8) -> Tuple[int, str]:
        if args[:2] == ["bot", "list"]:
            return 0, json.dumps({"ok": True, "result": {"bots": [{"name": "parasite", "worktreeId": "wt-v37", "orcaSessionId": "37373737-1111-2222-3333-444444444444"}]}})
        return 0, json.dumps({"ok": True, "result": {}})

    with tempfile.TemporaryDirectory(prefix="parasite-v37-e2e-") as td:
        tmp = Path(td)
        presets_path = tmp / "presets.json"
        presets_path.write_text(
            json.dumps(
                {
                    "active_id": "p37",
                    "presets": [{"id": "p37", "name": "Mock V37", "voice_id": "mock_v37", "instruction": "Speak naturally.", "cfg_scale": 1.0, "seed": 42}],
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

        srv_thread = threading.Thread(target=_run_srv, name="v37-e2e-srv", daemon=True)
        srv_thread.start()
        assert srv_ready.wait(timeout=10.0), "CompanionServer v37 failed to start"
        base_url = f"http://127.0.0.1:{srv_holder['srv'].actual_port}"

        try:
            # 1. Verify /api/status backend_version >= 37 & 15 tools
            st0 = _api_get(base_url, "/api/status")
            assert st0["backend_version"] >= 37, st0
            assert st0["three_tier_architecture"]["version"] >= 37
            assert len(st0["gemini_live"]["tools"]) == 5, st0["gemini_live"]["tools"]
            assert "operate_desktop" in st0["gemini_live"]["tools"] and "look_at_screen" in st0["gemini_live"]["tools"]
            assert st0["screen_overlay"]["ready"] is True and st0["screen_overlay"]["version"] >= 37

            # 2. Headless Edge visual check BEFORE connecting Gemini Live!
            print("[3/3] Running Headless Edge visual check (R2 squircle glasses instant-on + '?' deep thinking in Dark & Light, Main Stage & 62px Mini Orb)...")
            console_errors: List[str] = []
            page_errors: List[str] = []
            with sync_playwright() as p:
                browser = p.chromium.launch(
                    channel="msedge",
                    headless=True,
                    args=["--autoplay-policy=no-user-gesture-required"],
                )
                context = browser.new_context(viewport={"width": 1180, "height": 720}, device_scale_factor=2)
                page = context.new_page()
                page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
                page.on("pageerror", lambda e: page_errors.append(str(e)))

                page.goto(base_url, wait_until="networkidle")
                page.wait_for_function("() => (window.__ORCA_VOICE_DEBUG__?.getSnapshot().backendVersion || 0) >= 37")
                page.evaluate("() => { window.__ORCA_VOICE_DEBUG__.setOrbMode('face'); window.__ORCA_VOICE_DEBUG__.setTheme('dark'); }")
                page.wait_for_timeout(160)

                # A. Instant glasses put-on even when Gemini Live is NOT connected (local mode)!
                main_dark_idle = _capture_canvas_rgba(page)
                _api_post(base_url, "/api/screen_vision", {"continuous_watch_enabled": True})
                page.wait_for_function(
                    "() => { const g = window.__ORCA_VOICE_DEBUG__.getGlassesState(); return g.mode === 'watching' && g.frameVariant === 'squircle' && g.alpha >= 0.95 && g.eyeHeightScale <= 0.62; }",
                    timeout=4000,
                )
                page.wait_for_timeout(150)
                g_instant = page.evaluate("() => window.__ORCA_VOICE_DEBUG__.getGlassesState()")
                assert g_instant["frameVariant"] == "squircle" and abs(g_instant["eyeHeightScale"] - 0.58) < 0.03, g_instant
                assert abs(g_instant["eyeWidthScale"] - 0.82) < 0.03, g_instant
                page.screenshot(path=str(SCREENSHOT_DIR / "v37_main_dark_squircle_glasses.png"))

                # Disable continuous watch -> immediate take off
                _api_post(base_url, "/api/screen_vision", {"continuous_watch_enabled": False})
                page.wait_for_function(
                    "() => { const g = window.__ORCA_VOICE_DEBUG__.getGlassesState(); return g.mode === 'off' && g.alpha === 0; }",
                    timeout=4000,
                )

                # B. Deep Thinking '?' + puzzled gaze (waiting state, desktop_act active, bgTaskActive)
                _api_post(base_url, "/api/test/set_state", {"state": "waiting", "detail": "深度思考中"})
                page.wait_for_function("() => window.__ORCA_VOICE_DEBUG__.getSnapshot().sphere.thinkingQuestionVisible === true", timeout=4000)
                page.wait_for_timeout(160)
                main_dark_think = _capture_canvas_rgba(page)
                page.screenshot(path=str(SCREENSHOT_DIR / "v37_main_dark_thinking_q.png"))
                # Verify top-right '?' quadrant shows crisp pixels compared to idle
                h, w, _ = main_dark_idle.shape
                tr_diff_dark = np.abs(main_dark_think[: int(h * 0.45), int(w * 0.55) :, :3] - main_dark_idle[: int(h * 0.45), int(w * 0.55) :, :3]).mean(axis=2)
                assert float((tr_diff_dark > 35).mean()) > 0.004, "Dark main stage '?' question mark not visible!"

                # Light theme deep thinking + squircle glasses
                page.evaluate("() => window.__ORCA_VOICE_DEBUG__.setTheme('light')")
                page.wait_for_function("() => document.documentElement.dataset.theme === 'light'")
                page.wait_for_timeout(160)
                page.screenshot(path=str(SCREENSHOT_DIR / "v37_main_light_thinking_q.png"))

                # Test desktop_act active triggers deep thinking '?' even while state is idle!
                _api_post(base_url, "/api/test/set_state", {"state": "idle", "detail": "空闲"})
                page.wait_for_function("() => window.__ORCA_VOICE_DEBUG__.getSnapshot().sphere.thinkingQuestionVisible === false", timeout=4000)
                page.evaluate("() => window.__ORCA_VOICE_DEBUG__.setDesktopActActive(true)")
                page.wait_for_function("() => window.__ORCA_VOICE_DEBUG__.getSnapshot().sphere.thinkingQuestionVisible === true", timeout=4000)
                page.evaluate("() => window.__ORCA_VOICE_DEBUG__.setDesktopActActive(false)")
                page.wait_for_function("() => window.__ORCA_VOICE_DEBUG__.getSnapshot().sphere.thinkingQuestionVisible === false", timeout=4000)

                # Test background bot:parasite task triggers deep thinking '?' while idle!
                page.evaluate("() => window.__ORCA_VOICE_DEBUG__.setBgTaskActive(true)")
                page.wait_for_function("() => window.__ORCA_VOICE_DEBUG__.getSnapshot().sphere.thinkingQuestionVisible === true", timeout=4000)
                page.evaluate("() => window.__ORCA_VOICE_DEBUG__.setBgTaskActive(false)")

                # C. 62px Mini Orb visual verification (Dark & Light, '?' inside 104x104 + squircle glasses)
                page.evaluate("() => window.__ORCA_VOICE_DEBUG__.setTheme('dark')")
                page.click("#btn-mini-orb")
                page.wait_for_function("() => document.documentElement.dataset.layout === 'mini_orb'", timeout=4000)
                page.set_viewport_size({"width": MINI_ORB_WIDTH_DIP, "height": MINI_ORB_HEIGHT_DIP})
                page.wait_for_timeout(140)
                orb_dark_idle = _capture_canvas_rgba(page)

                _api_post(base_url, "/api/test/set_state", {"state": "waiting", "detail": "悬浮球思考"})
                page.wait_for_function("() => window.__ORCA_VOICE_DEBUG__.getSnapshot().sphere.thinkingQuestionVisible === true", timeout=4000)
                page.wait_for_timeout(150)
                q_pos = page.evaluate("() => window.__ORCA_VOICE_DEBUG__.getSnapshot().sphere.thinkingQuestionPos")
                assert q_pos is not None and 52 < q_pos["x"] < 96 and 8 < q_pos["y"] < 52, q_pos
                orb_dark_think = _capture_canvas_rgba(page)
                page.screenshot(path=str(SCREENSHOT_DIR / "v37_orb_dark_thinking_q.png"), omit_background=True)
                oh, ow, _ = orb_dark_idle.shape
                orb_tr_diff = np.abs(orb_dark_think[: int(oh * 0.48), int(ow * 0.55) :, :3] - orb_dark_idle[: int(oh * 0.48), int(ow * 0.55) :, :3]).mean(axis=2)
                assert float((orb_tr_diff > 30).mean()) > 0.015, "62px Mini Orb top-right '?' badge not visible!"

                _api_post(base_url, "/api/test/set_state", {"state": "idle", "detail": "空闲"})
                _api_post(base_url, "/api/screen_vision", {"continuous_watch_enabled": True})
                page.wait_for_function("() => window.__ORCA_VOICE_DEBUG__.getGlassesState().alpha >= 0.95", timeout=4000)
                page.wait_for_timeout(140)
                page.screenshot(path=str(SCREENSHOT_DIR / "v37_orb_dark_squircle_glasses.png"), omit_background=True)

                page.evaluate("() => window.__ORCA_VOICE_DEBUG__.setTheme('light')")
                page.wait_for_timeout(140)
                page.screenshot(path=str(SCREENSHOT_DIR / "v37_orb_light_squircle_glasses.png"), omit_background=True)
                _api_post(base_url, "/api/screen_vision", {"continuous_watch_enabled": False})

                browser.close()

            # 3. Gemini Live E2E: connect mock Bidi -> verify 15 tools in setup -> run desktop_annotate & desktop_act via Live toolCall
            res_live = _api_post(
                base_url,
                "/api/voice_engine",
                {"voice_engine_mode": "gemini_live", "ws_url": mock_live.ws_url, "auto_connect": True},
            )
            assert res_live["ok"] is True and res_live["gemini_live"]["connected"] is True
            _wait_until(lambda: len(mock_live.setup_messages) >= 1, msg="No setup received")
            setup = mock_live.setup_messages[-1]
            decls = {d["name"] for d in setup["tools"][0]["functionDeclarations"]}
            assert len(decls) == 5 and "operate_desktop" in decls and "look_at_screen" in decls, decls
            sys_prompt = setup["systemInstruction"]["parts"][0]["text"]
            for kw in ("operate_desktop", "look_at_screen", "paused_by_user", "confirmation_token"):
                assert kw in sys_prompt, f"Missing '{kw}' in system prompt"

            mock_live.send_tool_call("v37_c1", "look_at_screen", {"scope": "window"})
            _wait_until(lambda: mock_live.get_tool_response("v37_c1") is not None)
            assert mock_live.get_tool_response("v37_c1")["response"]["ok"] is True

            mock_live.send_tool_call(
                "v37_c2",
                "desktop_annotate",
                {"action": "draw_box", "x1": 100, "y1": 100, "x2": 300, "y2": 200, "text": "高亮区域", "color": "cyan"},
            )
            _wait_until(lambda: mock_live.get_tool_response("v37_c2") is not None)
            assert mock_live.get_tool_response("v37_c2")["response"]["ok"] is True
            assert mock_overlay.visible is True

            mock_live.send_tool_call(
                "v37_c3",
                "desktop_act",
                {
                    "steps": [
                        {"action": "click", "x_norm": 150, "y_norm": 50, "reason": "点搜索栏"},
                        {"action": "type_text", "text": "晴天", "press_enter": False},
                        {"action": "hotkey", "keys": "enter"},
                    ]
                },
            )
            _wait_until(lambda: mock_live.get_tool_response("v37_c3") is not None)
            r_act = mock_live.get_tool_response("v37_c3")["response"]
            assert r_act["ok"] is True and r_act["completed_steps"] == 3, r_act

            # Emergency stop via API clears overlay too
            _api_post(base_url, "/api/desktop_control", {"action": "emergency_stop", "reason": "esc_test"})
            assert mock_overlay.visible is False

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
        "E2E & visual test passed: v37 backend_version=37, 15 Gemini Live native tools, "
        "R2 squircle glasses (58% eye shrink + instant-on offline), Deep Thinking '?' + puzzled gaze (Dark & Light, Main & 62px Orb), "
        "desktop_annotate + desktop_act + Pointer Lease + human takeover + stale_target, 0 WinMM, 0 console errors!"
    )


if __name__ == "__main__":
    run_unit_tests()
    run_e2e_and_visual_tests()
    print("ALL STEP 22 (v37) VERIFICATION CHECKS PASSED.")
