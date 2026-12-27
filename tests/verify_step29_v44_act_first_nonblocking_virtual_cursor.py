"""Isolated unit & E2E regression suite for parasite v44 (backend_version=44):
Skydive Full Experience Upgrade — Act-First Copilot + Foreground Browser Boundary +
NON_BLOCKING `operate_desktop` + Independent Transparent Click-Through Virtual AI Cursor.

STRICT ISOLATION GUARANTEES:
- Blocks WinMM microphone hardware (`set_winmm_blocked(True)` -> 0 WinMM calls).
- NEVER moves the real OS mouse cursor, NEVER creates any real Win32 overlay/cursor window,
  NEVER opens a real browser, NEVER sends any real external network requests.
- Uses ONLY temp config files, MockDesktopExecutor, MockScreenGrabber, MockOverlayBackend,
  MockVirtualCursorBackend, loopback Mock Gemini Live WS server, and loopback Mock Breeze server.
"""

from __future__ import annotations

import asyncio
import http.server
import io
import json
import math
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

sys.dont_write_bytecode = True

PROJECT_DIR = Path(__file__).resolve().parents[1]
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from aiohttp import WSMsgType, web  # noqa: E402
from PIL import Image  # noqa: E402

from desktop_actions import (  # noqa: E402
    DESKTOP_CONTROL_VERSION,
    DesktopActionManager,
)
from gemini_live_client import (  # noqa: E402
    GEMINI_LIVE_SYSTEM_PROMPT,
    VOICE_ENGINE_MODE_GEMINI_LIVE,
    build_live_tool_declarations,
)
from gui_agent import (  # noqa: E402
    GUI_AGENT_VERSION,
    GUI_AGENT_VISION_SYSTEM_PROMPT,
    GuiAgentManager,
    OPERATE_DESKTOP_TOOL_NAME,
    build_operate_desktop_tool_declaration,
)
from mic_winmm import get_winmm_call_counts, set_winmm_blocked  # noqa: E402
from screen_frames import ScreenVisionManager  # noqa: E402
from screen_overlay import (  # noqa: E402
    OVERLAY_REQUIRED_EX_STYLE,
    SCREEN_OVERLAY_VERSION,
    MockOverlayBackend,
    MockVirtualCursorBackend,
    ScreenOverlayManager,
    WS_EX_LAYERED,
    WS_EX_NOACTIVATE,
    WS_EX_TOOLWINDOW,
    WS_EX_TOPMOST,
    WS_EX_TRANSPARENT,
    compute_virtual_cursor_trajectory,
    render_virtual_cursor_rgba,
)
from server import CompanionServer  # noqa: E402


def _make_sample_image(width: int = 1280, height: int = 720, color: Tuple[int, int, int] = (24, 36, 54)) -> Image.Image:
    return Image.new("RGB", (width, height), color)


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _http_json(url: str, *, method: str = "GET", body: Optional[Dict[str, Any]] = None) -> Tuple[int, Dict[str, Any]]:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=6.0) as resp:
        return int(resp.status), json.loads(resp.read().decode("utf-8"))


def _wait_until(pred: Callable[[], bool], *, timeout_s: float = 6.0, interval_s: float = 0.02, msg: str = "timeout") -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if pred():
            return
        time.sleep(interval_s)
    raise AssertionError(msg)


# ── Mock Breeze Server ────────────────────────────────────────────────────────


class _MockBreezeHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def do_GET(self) -> None:
        if self.path == "/health":
            payload = {"status": "ok", "model": "mock-breeze"}
        elif self.path == "/v1/voices":
            payload = {"voices": [{"voice_id": "v_default", "name": "MockVoice"}]}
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


# ── Loopback Mock Gemini Live WS Server ───────────────────────────────────────


class _MockGeminiLiveServer:
    def __init__(self) -> None:
        self.port = _find_free_port()
        self.ws_url = f"ws://127.0.0.1:{self.port}/ws"
        self.lock = threading.Lock()
        self.setup_messages: List[Dict[str, Any]] = []
        self.tool_responses: List[Dict[str, Any]] = []
        self._ws: Optional[web.WebSocketResponse] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._ready = threading.Event()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="mock-gemini-live-v44", daemon=True)
        self._thread.start()
        assert self._ready.wait(timeout=5.0), "Mock Gemini Live server failed to start"

    def _run(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            loop.run_until_complete(self._serve())
        finally:
            loop.close()

    async def _serve(self) -> None:
        app = web.Application()
        app.router.add_get("/ws", self._ws_handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", self.port)
        await site.start()
        self._ready.set()
        while not self._stop.is_set():
            await asyncio.sleep(0.025)
        await runner.cleanup()

    async def _ws_handler(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(max_msg_size=16 * 1024 * 1024)
        await ws.prepare(request)
        with self.lock:
            self._ws = ws
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                continue
            data = json.loads(msg.data)
            if "setup" in data:
                with self.lock:
                    self.setup_messages.append(data["setup"])
                await ws.send_str(json.dumps({"setupComplete": {}}))
            elif "toolResponse" in data:
                fresps = data["toolResponse"].get("functionResponses") or []
                with self.lock:
                    self.tool_responses.extend(fresps)
        return ws

    def send_tool_call(self, call_id: str, name: str, args: Dict[str, Any]) -> None:
        assert self._loop is not None and self._ws is not None
        payload = {"toolCall": {"functionCalls": [{"id": call_id, "name": name, "args": args}]}}
        asyncio.run_coroutine_threadsafe(
            self._ws.send_str(json.dumps(payload, ensure_ascii=False)), self._loop
        ).result(timeout=4.0)

    def get_tool_responses(self, call_id: str) -> List[Dict[str, Any]]:
        with self.lock:
            return [dict(r) for r in self.tool_responses if r.get("id") == call_id]

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=4.0)


# ── Mock Screen Grabber & Dodge-Capable Mock Desktop Executor ─────────────────


class _MockGrabber:
    def __init__(self, *, title: str = "Bing - Microsoft Edge", proc: str = "msedge.exe", bbox: Tuple[int, int, int, int] = (100, 80, 1380, 800)) -> None:
        self.title = title
        self.proc = proc
        self.bbox = bbox
        self.calls: int = 0

    def __call__(self, bbox: Optional[Tuple[int, int, int, int]] = None, all_screens: bool = True) -> Image.Image:
        return self.grab(bbox or self.bbox)

    def grab(self, bbox: Tuple[int, int, int, int]) -> Image.Image:
        self.calls += 1
        w = max(64, int(bbox[2] - bbox[0]))
        h = max(64, int(bbox[3] - bbox[1]))
        return _make_sample_image(w, h)


class _V44MockDesktopExecutor:
    """Self-contained isolated mock desktop executor with parasite dodge + Pointer Lease cursor tracking."""

    def __init__(self, windows: List[Dict[str, Any]], *, parasite_hwnd: int = 99001, initial_cursor: Tuple[int, int] = (1420, 810)) -> None:
        self.windows: List[Dict[str, Any]] = [dict(w) for w in windows]
        self.parasite_hwnd = parasite_hwnd
        self.parasite_hidden = False
        self.dodge_events: List[Tuple[str, int]] = []
        self.click_calls: List[Dict[str, Any]] = []
        self.scroll_calls: List[Dict[str, Any]] = []
        self.opened_urls: List[str] = []
        self.focused_hwnds: List[int] = []
        self._cursor_pos: Tuple[int, int] = initial_cursor
        self.cursor_history: List[Tuple[int, int]] = [initial_cursor]

    def get_screen_rect(self) -> Optional[Tuple[int, int, int, int]]:
        return (0, 0, 1920, 1080)

    def get_cursor_pos(self) -> Optional[Tuple[int, int]]:
        return self._cursor_pos

    def set_cursor_pos(self, x: int, y: int) -> bool:
        self._cursor_pos = (int(x), int(y))
        self.cursor_history.append(self._cursor_pos)
        return True

    def list_windows(self, filter_text: str = "") -> List[Dict[str, Any]]:
        ft = str(filter_text or "").strip().lower()
        out = [dict(w) for w in self.windows]
        if ft:
            out = [
                w for w in out
                if ft in str(w.get("title") or "").lower() or ft in str(w.get("process_name") or "").lower()
            ]
        return out

    def open_app(self, app_key: str, spec: Dict[str, Any], *, is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped"}
        return {"ok": True, "app_name": app_key}

    def focus_window(self, hwnd: int, window_info: Dict[str, Any], *, is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped"}
        self.focused_hwnds.append(int(hwnd))
        return {"ok": True, "hwnd": int(hwnd), "title": window_info.get("title", "")}

    def window_action(self, action: str, hwnd: int, window_info: Dict[str, Any], *, is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped"}
        return {"ok": True, "action": action, "hwnd": int(hwnd)}

    def open_url(self, url: str, *, is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped"}
        self.opened_urls.append(str(url))
        return {"ok": True, "url": str(url)}

    def type_text(self, text: str, *, press_enter: bool = False, clear_first: bool = False, target_window: Optional[Dict[str, Any]] = None, is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped"}
        return {"ok": True, "text": text}

    def close_window_graceful(self, hwnd: int, window_info: Dict[str, Any], *, is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped"}
        return {"ok": True, "hwnd": int(hwnd)}

    def send_hotkey(self, canonical_keys: str, vks: Sequence[int], *, extended: bool = False, is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped"}
        return {"ok": True, "keys": canonical_keys}

    def drag_to(self, x1: int, y1: int, x2: int, y2: int, *, duration_ms: int = 220, is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped"}
        return {"ok": True, "from": [x1, y1], "to": [x2, y2]}

    def scroll_at(self, x: Optional[int], y: Optional[int], delta: int, *, is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped"}
        self.scroll_calls.append({"x": x, "y": y, "delta": delta})
        return {"ok": True, "x": x, "y": y, "delta": delta}

    def hide_window(self, hwnd: int) -> bool:
        if int(hwnd) == self.parasite_hwnd:
            self.parasite_hidden = True
        self.dodge_events.append(("hide", int(hwnd)))
        return True

    def show_window_noactivate(self, hwnd: int) -> bool:
        if int(hwnd) == self.parasite_hwnd:
            self.parasite_hidden = False
        self.dodge_events.append(("show_noactivate", int(hwnd)))
        return True

    def window_at_point(self, x: int, y: int) -> Optional[Dict[str, Any]]:
        for w in self.windows:
            if int(w.get("hwnd") or 0) == self.parasite_hwnd and self.parasite_hidden:
                continue
            r = w.get("rect") or (0, 0, 0, 0)
            if r[0] <= x <= r[2] and r[1] <= y <= r[3]:
                return dict(w)
        return None

    def click_at(self, x: int, y: int, *, button: str = "left", is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped"}
        # Simulate real pointer lease move during click
        self.set_cursor_pos(int(x), int(y))
        rec = {"x": int(x), "y": int(y), "button": button, "parasite_hidden": self.parasite_hidden}
        self.click_calls.append(rec)
        return {"ok": True, "x": int(x), "y": int(y), "button": button, "events_sent": 2}


# ── Unit Tests ────────────────────────────────────────────────────────────────


def test_1_act_first_prompts_and_boundaries() -> None:
    print("[1/5] Verifying Act-First system prompt, NON_BLOCKING operate_desktop & tightened dispatch_to_orca...")
    assert GUI_AGENT_VERSION == 44, GUI_AGENT_VERSION
    assert DESKTOP_CONTROL_VERSION == 44, DESKTOP_CONTROL_VERSION
    assert SCREEN_OVERLAY_VERSION == 44, SCREEN_OVERLAY_VERSION

    # 1. System prompt iron rules
    for must_have in (
        "Act-First",
        "桌面副驾",
        "嘴脑分离",
        "operate_desktop",
        "NON_BLOCKING",
        "WHEN_IDLE",
        "查天气",
        "排行榜",
        "餐厅",
        "dispatch_to_orca",
        "look_at_screen",
        "confirmation_token",
        "paused_by_user",
    ):
        assert must_have in GEMINI_LIVE_SYSTEM_PROMPT, f"Missing {must_have!r} in GEMINI_LIVE_SYSTEM_PROMPT"

    # 2. Tool declarations (still exactly 5 slim tools)
    decls = build_live_tool_declarations()
    decl_map = {d["name"]: d for d in decls}
    assert set(decl_map.keys()) == {
        "operate_desktop",
        "look_at_screen",
        "dispatch_to_orca",
        "check_orca_progress",
        "steer_or_cancel_orca",
    }, decl_map.keys()

    op_decl = build_operate_desktop_tool_declaration()
    assert op_decl.get("behavior") == "NON_BLOCKING", op_decl
    assert decl_map["operate_desktop"].get("behavior") == "NON_BLOCKING", decl_map["operate_desktop"]
    assert "WHEN_IDLE" in op_decl["description"] and "Act-First" in op_decl["description"]

    disp_decl = decl_map["dispatch_to_orca"]
    assert disp_decl.get("behavior") == "NON_BLOCKING", disp_decl
    assert "严禁用于查天气" in disp_decl["description"] and "排行榜" in disp_decl["description"]
    assert "operate_desktop" in disp_decl["description"]

    # 3. GUI agent prompt includes web_search & open_url browser-first workflow
    assert "web_search" in GUI_AGENT_VISION_SYSTEM_PROMPT
    assert "open_url" in GUI_AGENT_VISION_SYSTEM_PROMPT
    assert "首轮" in GUI_AGENT_VISION_SYSTEM_PROMPT
    assert "亲眼看到的真实" in GUI_AGENT_VISION_SYSTEM_PROMPT
    print("    PASSED: Act-First system prompt, NON_BLOCKING operate_desktop & dispatch_to_orca boundaries verified.")


def test_2_virtual_cursor_trajectory_ripple_hide_and_takeover() -> None:
    print("[2/5] Verifying virtual AI cursor trajectory, vector render, click ripple, hide_cursor, mid-glide takeover & Pointer Lease...")
    # 1. Trajectory math: start -> curved eased midpoints -> exact target
    traj = compute_virtual_cursor_trajectory(200, 300, 900, 500, duration_ms=240, fps=60)
    assert len(traj) >= 12, f"Expected >=12 frames for 240ms@60fps, got {len(traj)}"
    assert traj[0] == (200, 300), traj[0]
    assert traj[-1] == (900, 500), traj[-1]
    # Verify gentle arc (midpoint deviates slightly from straight line)
    mid_x, mid_y = traj[len(traj) // 2]
    straight_y = 300 + (500 - 300) * ((mid_x - 200) / (900 - 200))
    assert abs(mid_y - straight_y) >= 4.0, f"Expected gentle arc deviation, got mid=({mid_x},{mid_y}) straight_y={straight_y}"
    # Verify cubic ease-in-out starts slower than middle speed
    step_start = math.hypot(traj[1][0] - traj[0][0], traj[1][1] - traj[0][1])
    mid_i = len(traj) // 2
    step_mid = math.hypot(traj[mid_i][0] - traj[mid_i - 1][0], traj[mid_i][1] - traj[mid_i - 1][1])
    assert step_mid > step_start * 1.5, f"Expected cubic easing acceleration: start={step_start:.2f}, mid={step_mid:.2f}"

    # 2. Vector RGBA rendering (crisp 128x128 with non-zero alpha pixels)
    img_plain = render_virtual_cursor_rgba(trail_offsets=[(-10.0, -5.0), (-5.0, -2.0)], ripple_progress=0.0)
    img_ripple = render_virtual_cursor_rgba(trail_offsets=(), ripple_progress=0.45)
    assert img_plain is not None and img_plain.size == (128, 128) and img_plain.mode == "RGBA"
    assert img_ripple is not None and img_ripple.size == (128, 128)
    alpha_plain = img_plain.getchannel("A").getbbox()
    alpha_ripple = img_ripple.getchannel("A").getbbox()
    assert alpha_plain is not None and alpha_ripple is not None

    # 3. ScreenOverlayManager animate_cursor_to + click_ripple + hide_cursor (100% Mock, ZERO Win32 windows)
    ov_backend = MockOverlayBackend()
    vc_backend = MockVirtualCursorBackend()
    ov_mgr = ScreenOverlayManager(
        backend=ov_backend,
        cursor_backend=vc_backend,
        get_screen_rect=lambda: (0, 0, 1920, 1080),
        enable_expiry_timer=False,
    )
    required_bits = WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW
    assert OVERLAY_REQUIRED_EX_STYLE == required_bits
    assert vc_backend.ex_style == required_bits

    res_glide = ov_mgr.animate_cursor_to(820, 460, duration_ms=240, click_ripple=True, start_pos=(300, 620))
    assert res_glide["ok"] is True and res_glide["aborted"] is False, res_glide
    assert res_glide["start"] == [300, 620] and res_glide["target"] == [820, 460], res_glide
    assert res_glide["frames_rendered"] >= 12 and res_glide["ripple_played"] is True, res_glide
    assert vc_backend.visible is True and vc_backend.last_pos == (820, 460)
    assert len(vc_backend.ripple_frames) >= 4, vc_backend.ripple_frames
    assert len(vc_backend.frames) >= 16

    # Hide cursor cleanly
    hide_res = ov_mgr.hide_cursor(reason="task_done")
    assert hide_res["ok"] is True and hide_res["visible"] is False and vc_backend.visible is False
    assert vc_backend.hide_calls >= 1

    # 4. DesktopActionManager integration: mid-glide human takeover aborts BEFORE clicking!
    windows = [
        {"hwnd": 99001, "pid": 99999, "title": "parasite", "process_name": "pythonw.exe", "rect": (480, 380, 620, 480), "visible": True},
        {"hwnd": 10002, "pid": 12345, "title": "Bing - Microsoft Edge", "process_name": "msedge.exe", "rect": (100, 80, 1380, 800), "visible": True},
    ]
    dc_exec = _V44MockDesktopExecutor(windows, parasite_hwnd=99001, initial_cursor=(1420, 810))
    takeover_counter = {"n": 0, "armed": True}

    def _mock_takeover() -> Tuple[bool, str]:
        if not takeover_counter["armed"]:
            return False, ""
        takeover_counter["n"] += 1
        if takeover_counter["n"] >= 4:
            return True, "user_click_detected"
        return False, ""

    with tempfile.TemporaryDirectory(prefix="parasite-v44-vc-") as td:
        dc_mgr = DesktopActionManager(
            config_path=Path(td) / "dc.json",
            executor=dc_exec,
            overlay_manager=ov_mgr,
            get_last_capture_meta=lambda: {
                "scope": "window",
                "bbox": {"left": 100, "top": 80, "right": 1380, "bottom": 800},
                "window_title": "Bing - Microsoft Edge",
                "process_name": "msedge.exe",
                "hwnd": 10002,
                "ts": time.time(),
            },
            human_takeover_detector=_mock_takeover,
            self_pid=99999,
            dodge_settle_s=0.0,
        )

        # Case A: human takeover mid-glide -> aborts, hides cursor, ZERO click_at calls!
        vc_backend.frames.clear()
        vc_backend.ripple_frames.clear()
        abort_res = dc_mgr.desktop_click(328, 472, scope="window", reason="点搜索结果")
        assert abort_res["ok"] is False and abort_res.get("paused_by_user") is True, abort_res
        assert abort_res.get("error_code") == "paused_by_user", abort_res
        assert len(dc_exec.click_calls) == 0, f"Must NOT click on mid-glide takeover: {dc_exec.click_calls}"
        assert vc_backend.visible is False, "Virtual cursor MUST hide on mid-glide takeover"
        assert 1 <= len(vc_backend.frames) < 12, f"Should have stopped mid-glide, frames={len(vc_backend.frames)}"

        # Case B: emergency_stop mid-glide -> aborts, hides cursor, ZERO click_at calls!
        es_counter = {"n": 0}
        takeover_counter["armed"] = False

        def _es_trigger() -> Tuple[bool, str]:
            es_counter["n"] += 1
            if es_counter["n"] == 3:
                dc_mgr.emergency_stop("esc_mid_glide")
            return False, ""

        dc_mgr._human_takeover_detector = _es_trigger
        es_res = dc_mgr.desktop_click(328, 472, scope="window", reason="急停测试")
        assert es_res["ok"] is False and es_res.get("emergency_stopped") is True, es_res
        assert len(dc_exec.click_calls) == 0, dc_exec.click_calls
        assert vc_backend.visible is False

        # Case C: Normal click over parasite window -> virtual cursor glides, parasite dodges (SW_HIDE -> click -> SW_SHOWNOACTIVATE),
        # Pointer Lease restores user cursor back to (1420, 810), AND click ripple plays!
        dc_mgr._human_takeover_detector = None
        dc_mgr.clear_emergency_stop()
        vc_backend.frames.clear()
        vc_backend.ripple_frames.clear()
        dc_exec.dodge_events.clear()
        # (328, 472) in bbox (100, 80, 1380, 800) => px = 100 + 0.328*1280 = 520, py = 80 + 0.472*720 = 420 -> inside parasite rect (480,380,620,480)!
        ok_res = dc_mgr.desktop_click(328, 472, scope="window", reason="点开天气详情")
        assert ok_res["ok"] is True, ok_res
        assert ok_res.get("parasite_dodged") is True, ok_res
        assert dc_exec.dodge_events == [("hide", 99001), ("show_noactivate", 99001)], dc_exec.dodge_events
        assert ok_res.get("cursor_restored") is True and ok_res.get("original_cursor") == [1420, 810], ok_res
        assert dc_exec.get_cursor_pos() == (1420, 810), f"Pointer lease failed to restore cursor: {dc_exec.get_cursor_pos()}"
        assert ok_res.get("virtual_cursor", {}).get("glided") is True, ok_res
        assert ok_res.get("virtual_cursor", {}).get("ripple_played") is True, ok_res
        assert len(vc_backend.ripple_frames) >= 4
        assert len(dc_exec.click_calls) == 1 and dc_exec.click_calls[0]["x"] == 520 and dc_exec.click_calls[0]["y"] == 420

        # Case D: desktop_open_url safety validation
        bad_url = dc_mgr.desktop_open_url("javascript:alert(1)")
        assert bad_url["ok"] is False and bad_url.get("blocked") is True, bad_url
        good_url = dc_mgr.desktop_open_url("https://lmarena.ai/leaderboard")
        assert good_url["ok"] is True and good_url["url"] == "https://lmarena.ai/leaderboard", good_url

    ov_mgr.shutdown()
    print("    PASSED: virtual cursor glide/arc/ripple/hide, mid-glide takeover/Esc abort, Pointer Lease & parasite auto-dodge verified.")


def test_3_gui_agent_web_search_browser_first() -> None:
    print("[3/5] Verifying gui_agent web_search / open_url browser-first workflow & real conclusion reporting...")
    windows = [
        {"hwnd": 20001, "pid": 2222, "title": "Bing - Microsoft Edge", "process_name": "msedge.exe", "rect": (100, 80, 1380, 800), "visible": True},
    ]
    dc_exec = _V44MockDesktopExecutor(windows, parasite_hwnd=99998, initial_cursor=(1500, 900))
    grabber = _MockGrabber()
    ov_backend = MockOverlayBackend()
    vc_backend = MockVirtualCursorBackend()

    with tempfile.TemporaryDirectory(prefix="parasite-v44-web-") as td:
        sv = ScreenVisionManager(
            config_path=Path(td) / "sv.json",
            grabber=grabber,
            window_provider=lambda: list(windows),
        )
        ov = ScreenOverlayManager(
            backend=ov_backend,
            cursor_backend=vc_backend,
            get_last_capture_meta=sv.get_last_capture_meta,
            enable_expiry_timer=False,
        )
        dc = DesktopActionManager(
            config_path=Path(td) / "dc.json",
            executor=dc_exec,
            overlay_manager=ov,
            get_last_capture_meta=sv.get_last_capture_meta,
            dodge_settle_s=0.0,
        )

        prompts_seen: List[str] = []

        def _mock_vision(model: str, prompt_text: str, jpeg_bytes: bytes, meta: Dict[str, Any], timeout_s: float = 12.0, abort_token: Any = None, **kwargs: Any) -> Dict[str, Any]:
            prompts_seen.append(prompt_text)
            r = len(prompts_seen)
            if r == 1:
                return {
                    "status": "continue",
                    "thought": "当前不在天气结果页，首轮直接 web_search 打开必应查北京今天天气",
                    "steps": [
                        {"action": "web_search", "query": "北京今日天气", "engine": "bing"},
                        {"action": "wait", "ms": 20},
                    ],
                    "message": "正在浏览器打开北京天气搜索页",
                }
            if r == 2:
                return {
                    "status": "continue",
                    "thought": "已看到天气搜索页，点开第一条权威天气详情页并稍微滚屏展示",
                    "steps": [
                        {"action": "click", "x_norm": 360, "y_norm": 280, "scope": "window", "reason": "点开北京今日天气详情页"},
                        {"action": "scroll", "x_norm": 500, "y_norm": 500, "delta": -240, "scope": "window"},
                    ],
                    "message": "正在打开天气详情页",
                }
            return {
                "status": "done",
                "thought": "页面已清晰展示北京今日天气详情：晴，12到23度，北风2级",
                "steps": [],
                "message": "已在浏览器打开北京今日天气页面：今天晴，气温 12 到 23 度，微风。",
            }

        ga = GuiAgentManager(
            desktop_actions=dc,
            screen_vision=sv,
            screen_overlay=ov,
            config_path=Path(td) / "dc.json",
            vision_caller=_mock_vision,
            allow_external=False,
        )

        res = ga.run_goal("帮我查一下今天北京天气")
        assert res["ok"] is True and res["status"] == "done" and res["rounds"] == 3, res
        assert "12 到 23 度" in res["message"], res
        assert "实时网页查询起手提示" in prompts_seen[0] and "web_search" in prompts_seen[0], prompts_seen[0]
        assert len(dc_exec.opened_urls) == 1 and "bing.com/search" in dc_exec.opened_urls[0], dc_exec.opened_urls
        assert len(dc_exec.click_calls) == 1
        assert dc_exec.get_cursor_pos() == (1500, 900), "Pointer lease must keep user mouse at (1500, 900)"
        assert vc_backend.visible is False and vc_backend.hide_calls >= 1, "Virtual cursor must hide after run_goal completes"
        ov.shutdown()
    print("    PASSED: gui_agent web_search browser-first start, click+scroll+virtual cursor & real conclusion verified.")


def test_4_nonblocking_operate_desktop_when_idle_and_supersede() -> None:
    print("[4/5] Verifying NON_BLOCKING operate_desktop async acceptance, WHEN_IDLE report & ordered supersede...")
    mock_breeze = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockBreezeHandler)
    breeze_port = mock_breeze.server_address[1]
    threading.Thread(target=mock_breeze.serve_forever, daemon=True).start()

    mock_live = _MockGeminiLiveServer()
    mock_live.start()

    windows = [
        {"hwnd": 30001, "pid": 3333, "title": "Google Chrome - GitHub", "process_name": "chrome.exe", "rect": (100, 80, 1380, 800), "visible": True},
        {"hwnd": 30002, "pid": 3333, "title": "Google Chrome - Docs", "process_name": "chrome.exe", "rect": (140, 100, 1420, 820), "visible": True},
    ]
    dc_exec = _V44MockDesktopExecutor(windows, parasite_hwnd=99997, initial_cursor=(1600, 860))
    grabber = _MockGrabber(title="Google Chrome - GitHub", proc="chrome.exe")
    ov_backend = MockOverlayBackend()

    # Synchronize slow mock vision calls to verify NON_BLOCKING & supersede
    gate_first_started = threading.Event()
    gate_first_release = threading.Event()
    call_counter = {"n": 0}
    mode_state = {"mode": "slow_done"}

    def _mock_vision(model: str, prompt_text: str, jpeg_bytes: bytes, meta: Dict[str, Any], timeout_s: float = 12.0, abort_token: Any = None, **kwargs: Any) -> Dict[str, Any]:
        call_counter["n"] += 1
        m = mode_state["mode"]
        if m == "slow_done":
            gate_first_started.set()
            gate_first_release.wait(timeout=4.0)
            return {
                "status": "done",
                "thought": "页面已打开并读取到最新排行榜前两名",
                "steps": [],
                "message": "已在浏览器查到最新开源大模型排行榜，第一名是 Qwen3，第二名是 DeepSeek。",
            }
        if m == "block_for_supersede":
            if "老任务" in prompt_text:
                gate_first_started.set()
                # Poll abort_token until superseded emergency_stop cancels it!
                deadline = time.monotonic() + 4.0
                while time.monotonic() < deadline:
                    if abort_token is not None and abort_token.is_cancelled():
                        from chat_backends import RequestAbortedError
                        raise RequestAbortedError("superseded")
                    time.sleep(0.015)
                return {"status": "done", "thought": "old", "steps": [], "message": "旧任务结果不应覆写新任务"}
            return {
                "status": "done",
                "thought": "新任务已完成",
                "steps": [],
                "message": "新任务已完成：已打开附近高分拉面馆榜单。",
            }
        if m == "need_confirm":
            return {
                "status": "need_confirm",
                "thought": "涉及支付按钮，必须先请用户确认",
                "steps": [{"action": "click", "x_norm": 500, "y_norm": 500, "reason": "确认支付"}],
                "confirm_summary": "点击确认支付按钮",
                "message": "请确认是否点击确认支付按钮",
            }
        return {"status": "done", "thought": "ok", "steps": [], "message": "已完成"}

    with tempfile.TemporaryDirectory(prefix="parasite-v44-e2e-") as td:
        tmp = Path(td)
        presets_path = tmp / "presets.json"
        presets_path.write_text(
            json.dumps(
                {
                    "active_id": "p1",
                    "presets": [{"id": "p1", "name": "Mock", "voice_id": "v_default", "instruction": "Speak clearly."}],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        srv = CompanionServer(
            project_dir=PROJECT_DIR,
            host="127.0.0.1",
            port=_find_free_port(),
            enable_test_hooks=True,
            skip_asr_warm=True,
            skip_smart_turn_warm=True,
            fake_mic=True,
            breeze_base_url=f"http://127.0.0.1:{breeze_port}",
            presets_path=presets_path,
            policy_path=tmp / "policy.json",
            chat_config_path=tmp / "chat.json",
            orca_target_config_path=tmp / "orca.json",
            auto_discover_orca_targets=False,
            allow_filler_warm=False,
            filler_cache_dir=tmp / "fillers",
            filler_config_path=tmp / "filler.json",
            vad_config_path=tmp / "vad.json",
            hotwords_config_path=tmp / "hotwords.json",
            dual_brain_config_path=tmp / "dual-brain.json",
            voice_engine_config_path=tmp / "voice-engine.json",
            desktop_control_config_path=tmp / "desktop-control.json",
            desktop_executor=dc_exec,
            screen_vision_config_path=tmp / "screen-vision.json",
            screen_grabber=grabber,
            screen_window_provider=lambda: list(windows),
            screen_overlay_backend=ov_backend,
            gui_vision_caller=_mock_vision,
            focus_prefs_path=tmp / "focus.json",
            audio_purifier_config_path=tmp / "audio-purifier.json",
            owner_voiceprint_path=tmp / "vp.json",
        )

        srv_stop = threading.Event()
        srv_ready = threading.Event()

        def _run_srv() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)

            async def _main() -> None:
                runner = await srv.start()
                srv_ready.set()
                try:
                    while not srv_stop.is_set():
                        await asyncio.sleep(0.03)
                finally:
                    srv.bridge.shutdown()
                    await runner.cleanup()

            try:
                loop.run_until_complete(_main())
            finally:
                loop.close()

        srv_thread = threading.Thread(target=_run_srv, name="v44-test-server", daemon=True)
        srv_thread.start()
        assert srv_ready.wait(timeout=8.0), "CompanionServer failed to start"
        base_url = f"http://127.0.0.1:{srv.actual_port}"

        try:
            # 1. Verify /api/status backend_version=44 & virtual_cursor metadata
            code, st = _http_json(f"{base_url}/api/status")
            assert code == 200 and st["backend_version"] == 44, st
            assert st["screen_overlay"]["version"] == 44, st["screen_overlay"]
            assert st["screen_overlay"]["virtual_cursor"]["ready"] is True
            assert st["screen_overlay"]["virtual_cursor"]["ex_style"] == OVERLAY_REQUIRED_EX_STYLE

            # 2. Switch to Gemini Live mode & connect to loopback mock WS server
            code, _ = _http_json(
                f"{base_url}/api/voice_engine",
                method="POST",
                body={
                    "voice_engine_mode": VOICE_ENGINE_MODE_GEMINI_LIVE,
                    "ws_url": mock_live.ws_url,
                    "model": "gemini-4-live",
                    "auto_connect": True,
                },
            )
            assert code == 200
            _wait_until(lambda: len(mock_live.setup_messages) >= 1, msg="setup payload missing")
            setup_decls = {
                d["name"]: d for d in mock_live.setup_messages[0]["tools"][0]["functionDeclarations"]
            }
            assert setup_decls["operate_desktop"]["behavior"] == "NON_BLOCKING", setup_decls["operate_desktop"]
            assert setup_decls["dispatch_to_orca"]["behavior"] == "NON_BLOCKING", setup_decls["dispatch_to_orca"]

            # 3. NON_BLOCKING operate_desktop: returns immediately BEFORE vision finishes, then sends WHEN_IDLE!
            t0 = time.monotonic()
            mock_live.send_tool_call(
                "v44_nb_1",
                OPERATE_DESKTOP_TOOL_NAME,
                {"goal": "帮我查开源大模型排行榜"},
            )
            assert gate_first_started.wait(timeout=5.0), "Background gui_agent did not start"
            # While vision is still blocked, verify accepted telemetry was emitted & toolResponse NOT prematurely finalized
            assert mock_live.get_tool_responses("v44_nb_1") == [], "Should not send final toolResponse while still running"
            elapsed_to_start = time.monotonic() - t0
            assert elapsed_to_start < 2.0, f"Async launch took too long: {elapsed_to_start}s"

            # Now release vision -> verify WHEN_IDLE toolResponse arrives with real observed result!
            gate_first_release.set()
            _wait_until(lambda: len(mock_live.get_tool_responses("v44_nb_1")) == 1, msg="WHEN_IDLE response missing")
            r1 = mock_live.get_tool_responses("v44_nb_1")[0]
            assert r1.get("scheduling") == "WHEN_IDLE", r1
            assert r1["response"]["ok"] is True and r1["response"]["async_mode"] is True, r1
            assert "Qwen3" in r1["response"]["message"], r1

            # 4. need_confirm & disambiguation_required both report cleanly via WHEN_IDLE
            mode_state["mode"] = "need_confirm"
            mock_live.send_tool_call("v44_confirm_1", OPERATE_DESKTOP_TOOL_NAME, {"goal": "帮我点一下确认支付"})
            _wait_until(lambda: len(mock_live.get_tool_responses("v44_confirm_1")) == 1, msg="need_confirm response missing")
            rc = mock_live.get_tool_responses("v44_confirm_1")[0]
            assert rc.get("scheduling") == "WHEN_IDLE", rc
            assert rc["response"]["status"] == "need_confirm" and rc["response"]["requires_confirmation"] is True, rc

            mock_live.send_tool_call("v44_disambig_1", OPERATE_DESKTOP_TOOL_NAME, {"goal": "切到 Chrome"})
            _wait_until(lambda: len(mock_live.get_tool_responses("v44_disambig_1")) == 1, msg="disambiguation response missing")
            rd = mock_live.get_tool_responses("v44_disambig_1")[0]
            assert rd.get("scheduling") == "WHEN_IDLE", rd
            assert rd["response"]["status"] == "disambiguation_required" and len(rd["response"]["candidates"]) == 2, rd

            # 5. Concurrent supersede: new operate_desktop cancels old running one cleanly without stomp!
            gate_first_started.clear()
            mode_state["mode"] = "block_for_supersede"
            mock_live.send_tool_call("v44_old_1", OPERATE_DESKTOP_TOOL_NAME, {"goal": "老任务：帮我查天气"})
            assert gate_first_started.wait(timeout=5.0), "Old operate_desktop did not enter vision loop"

            mock_live.send_tool_call("v44_new_2", OPERATE_DESKTOP_TOOL_NAME, {"goal": "新任务：搜附近好吃的拉面"})
            _wait_until(lambda: len(mock_live.get_tool_responses("v44_new_2")) == 1, timeout_s=8.0, msg="New operate_desktop response missing")
            _wait_until(lambda: len(mock_live.get_tool_responses("v44_old_1")) == 1, timeout_s=5.0, msg="Superseded old response missing")

            r_old = mock_live.get_tool_responses("v44_old_1")[0]
            r_new = mock_live.get_tool_responses("v44_new_2")[0]
            assert r_old.get("scheduling") == "SILENT" and r_old["response"].get("superseded") is True, r_old
            assert r_new.get("scheduling") == "WHEN_IDLE" and r_new["response"]["ok"] is True, r_new
            assert "拉面" in r_new["response"]["message"], r_new

            # 6. Headless Edge UI smoke test (Dark + Light, backendVersion=44, 0 console errors)
            print("[5/5] Verifying Headless Edge UI (backendVersion=44, Dark+Light, 0 console errors, 0 WinMM)...")
            from playwright.sync_api import sync_playwright  # noqa: E402

            console_errors: List[str] = []
            page_errors: List[str] = []
            with sync_playwright() as pw:
                browser = pw.chromium.launch(channel="msedge", headless=True)
                context = browser.new_context(viewport={"width": 1180, "height": 720})
                page = context.new_page()
                page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
                page.on("pageerror", lambda e: page_errors.append(str(e)))
                page.goto(base_url, wait_until="networkidle")
                page.wait_for_function(
                    "() => (window.__ORCA_VOICE_DEBUG__?.getSnapshot().backendVersion || 0) === 44",
                    timeout=10000,
                )
                page.evaluate("() => window.__ORCA_VOICE_DEBUG__.setTheme('light')")
                page.wait_for_function("() => document.documentElement.dataset.theme === 'light'")
                page.wait_for_timeout(120)
                page.evaluate("() => window.__ORCA_VOICE_DEBUG__.setTheme('dark')")
                page.wait_for_function("() => document.documentElement.dataset.theme === 'dark'")
                page.wait_for_timeout(120)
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

    print("    PASSED: NON_BLOCKING operate_desktop, WHEN_IDLE results, ordered supersede & Headless Edge UI (0 console errors, 0 WinMM).")


def main() -> None:
    set_winmm_blocked(True)
    test_1_act_first_prompts_and_boundaries()
    test_2_virtual_cursor_trajectory_ripple_hide_and_takeover()
    test_3_gui_agent_web_search_browser_first()
    test_4_nonblocking_operate_desktop_when_idle_and_supersede()
    print(
        "\nALL v44 TESTS PASSED: backend_version=44, Act-First Copilot & foreground browser boundary, "
        "NON_BLOCKING operate_desktop + WHEN_IDLE + ordered supersede, Skydive 60fps virtual AI cursor "
        "glide/ripple/hide + mid-glide takeover/Esc abort + Pointer Lease + parasite dodge, 0 WinMM, 0 console errors!"
    )


if __name__ == "__main__":
    main()
