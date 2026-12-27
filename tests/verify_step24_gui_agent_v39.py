"""Isolated unit + Gemini Live E2E + Playwright regression suite for parasite v39 (backend_version=39):
Skydive / sayhand "Mouth-Brain Separation" architecture upgrade:

1. Gemini Live tool slimming (15 -> 5 clear high-level tools):
   `operate_desktop`, `look_at_screen`, `dispatch_to_orca`, `check_orca_progress`, `steer_or_cancel_orca`.
2. Refined high-risk click keyword detection in `desktop_actions.py`:
   - Low-risk pass-through: "点击搜索框全选并清空" / "清空搜索框" / "清空输入框" (no false-positive block!)
   - High-risk interception: "清空回收站" / "清空数据" / "清空记录" / "付款" / "支付" / "转账" /
     "下单" / "购买" / "提交订单" / "删除" / "彻底删除" / "卸载" / "格式化" / "对外发送" / "群发".
3. Standalone visual GUI engine (`gui_agent.py`) closed-loop verification:
   - Multi-round: capture frame (with 0-1000 grid ruler) -> combo [click(clear search), type_text(clear_first, enter)]
     -> observe results -> double_click song row (0.45s click marker) -> observe now-playing -> status='done'.
   - Deep-thinking '?' orb state pushed on start and restored on exit.
   - Primary model `gemini-3-flash-preview` HTTP 429 & 503 auto-failover to `gemini-3.5-flash-lite`.
   - Real stdlib HTTP transport against loopback mock server + automatic `thinkingConfig` HTTP 400 fallback
     + fail-closed external network block when `allow_external=False`.
   - Human takeover (`paused_by_user=True`) and Esc `emergency_stop()` immediately abort loop & clear tokens.
   - High-risk `need_confirm` secondary confirmation round-trip (both vision-model `need_confirm` & `desktop_actions` intercept).
   - Zero-vision fast path for unambiguous media keys / simple window actions / explicit close window.
   - Config persistence in `desktop-control.json` -> `gui_agent` with ZERO plaintext API keys on disk.
4. Full isolated CompanionServer + MockBidiLive + Headless Edge Playwright UI (Dark + Light themes):
   - `/api/status` reports `backend_version == 39` and exact 5 Live tools.
   - Drawer Tab 2 "GUI 视觉操控模型" dropdown (`#drw-sel-gui-model`) switches & persists via `/api/desktop_control`.
   - Live status bar displays GUI engine round & model name during/after `operate_desktop` execution.
   - ZERO real network, ZERO real desktop manipulation, ZERO WinMM, ZERO console/page errors!
"""

from __future__ import annotations

import asyncio
import http.server
import io
import json
from pathlib import Path
import socketserver
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
import urllib.request

import aiohttp
from aiohttp import web
import numpy as np
from PIL import Image, ImageDraw
from playwright.sync_api import sync_playwright

sys.dont_write_bytecode = True

PROJECT_DIR = Path(__file__).resolve().parent.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from chat_backends import HTTPStatusError  # noqa: E402
from desktop_actions import (  # noqa: E402
    DESKTOP_CONTROL_VERSION,
    DesktopActionManager,
    detect_high_risk_click,
)
from gemini_live_client import (  # noqa: E402
    GEMINI_LIVE_SYSTEM_PROMPT,
    build_live_tool_declarations,
)
from gui_agent import (  # noqa: E402
    DEFAULT_GUI_FALLBACK_MODEL,
    DEFAULT_GUI_MAX_ROUNDS,
    DEFAULT_GUI_PRIMARY_MODEL,
    DEFAULT_GUI_THINKING_LEVEL,
    DEFAULT_GUI_TIMEOUT_S,
    GUI_AGENT_VERSION,
    GUI_AGENT_VISION_SYSTEM_PROMPT,
    GuiAgentManager,
    OPERATE_DESKTOP_TOOL_NAME,
    RECOMMENDED_GUI_MODEL_IDS,
    build_operate_desktop_tool_declaration,
)
from mic_winmm import get_winmm_call_counts, set_winmm_blocked  # noqa: E402
from screen_frames import ScreenVisionManager  # noqa: E402
from screen_overlay import MockOverlayBackend, ScreenOverlayManager  # noqa: E402
from server import CompanionServer  # noqa: E402


# ── Helpers & Isolated Mock Infrastructure ──────────────────────────────────────


def _api_get(base_url: str, path: str) -> Dict[str, Any]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(base_url + path, timeout=8) as r:
        return json.loads(r.read().decode("utf-8"))


def _api_post(base_url: str, path: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        base_url + path,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with opener.open(req, timeout=10) as r:
        return json.loads(r.read().decode("utf-8"))


def _wait_until(pred: Callable[[], bool], timeout_s: float = 8.0, msg: str = "timeout") -> None:
    end = time.monotonic() + timeout_s
    while time.monotonic() < end:
        if pred():
            return
        time.sleep(0.025)
    raise AssertionError(msg)


class _MockBreezeHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def do_GET(self) -> None:
        if self.path == "/health":
            payload = {"status": "ok", "model_loaded": True}
        elif self.path == "/v1/voices":
            payload = {"voices": [{"voice_id": "mock_v39", "name": "Mock V39"}]}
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


class MockV39ScreenEnv:
    """In-memory synthetic screen grabber & window provider (ZERO real screenshots)."""

    def __init__(self, width: int = 1200, height: int = 800, origin: Tuple[int, int] = (200, 100)):
        self.width = width
        self.height = height
        self.origin = origin
        self.stage = "initial"  # initial | search_results | now_playing
        self.grab_count = 0

    def window_provider(self) -> List[Dict[str, Any]]:
        ox, oy = self.origin
        titles = {
            "initial": "QQ音乐 - 音乐馆",
            "search_results": "QQ音乐 - 搜索结果：稻香",
            "now_playing": "QQ音乐 - 正在播放：稻香 - 周杰伦",
        }
        return [
            {
                "hwnd": 39001,
                "title": titles.get(self.stage, "QQ音乐"),
                "class_name": "TXGuiFoundation",
                "process_name": "QQMusic.exe",
                "pid": 39100,
                "rect": (ox, oy, ox + self.width, oy + self.height),
                "visible": True,
                "minimized": False,
                "cloaked": False,
            },
            {
                "hwnd": 39002,
                "title": "无标题 - 记事本",
                "class_name": "Notepad",
                "process_name": "notepad.exe",
                "pid": 39101,
                "rect": (50, 50, 850, 650),
                "visible": True,
                "minimized": False,
                "cloaked": False,
            },
        ]

    def _render_window_image(self) -> Image.Image:
        w, h = self.width, self.height
        bg_map = {
            "initial": (20, 26, 36),
            "search_results": (24, 34, 48),
            "now_playing": (20, 44, 38),
        }
        img = Image.new("RGB", (w, h), bg_map.get(self.stage, (20, 26, 36)))
        d = ImageDraw.Draw(img)
        d.rectangle([int(w * 0.22), int(h * 0.02), int(w * 0.50), int(h * 0.07)], fill=(45, 58, 76))
        if self.stage in ("search_results", "now_playing"):
            d.rectangle([int(w * 0.15), int(h * 0.24), int(w * 0.85), int(h * 0.32)], fill=(38, 86, 72))
        if self.stage == "now_playing":
            d.rectangle([0, int(h * 0.88), w, h], fill=(22, 130, 88))
        return img

    def grab(self, bbox: Optional[Tuple[int, int, int, int]] = None, *, all_screens: bool = True) -> Image.Image:
        self.grab_count += 1
        win_img = self._render_window_image()
        if bbox is None:
            return win_img
        ox, oy = self.origin
        l, t, r, b = (int(bbox[0]), int(bbox[1]), int(bbox[2]), int(bbox[3]))
        if (l, t, r, b) == (ox, oy, ox + self.width, oy + self.height):
            return win_img
        bw = max(1, r - l)
        bh = max(1, b - t)
        out = Image.new("RGB", (bw, bh), (14, 18, 24))
        ix1 = max(l, ox)
        iy1 = max(t, oy)
        ix2 = min(r, ox + self.width)
        iy2 = min(b, oy + self.height)
        if ix2 > ix1 and iy2 > iy1:
            crop = win_img.crop((ix1 - ox, iy1 - oy, ix2 - ox, iy2 - oy))
            out.paste(crop, (ix1 - l, iy1 - t))
        return out


class MockV39DesktopExecutor:
    """In-memory mock desktop executor (ZERO real Win32 mouse/keyboard/window ops)."""

    def __init__(self, screen_env: MockV39ScreenEnv):
        self.screen_env = screen_env
        self.clicks: List[Dict[str, Any]] = []
        self.typed: List[Dict[str, Any]] = []
        self.hotkeys: List[Dict[str, Any]] = []
        self.window_actions: List[Dict[str, Any]] = []
        self.closed_windows: List[Dict[str, Any]] = []
        self.opened_apps: List[str] = []
        self.cursor: Tuple[int, int] = (40, 50)
        self.takeover_after_clicks: Optional[int] = None
        self._fg: Dict[str, Any] = screen_env.window_provider()[0]

    def list_windows(self, filter_text: str = "") -> List[Dict[str, Any]]:
        wins = self.screen_env.window_provider()
        q = (filter_text or "").strip().lower()
        if not q:
            return wins
        return [w for w in wins if q in w["title"].lower() or q in w["process_name"].lower()]

    def get_foreground_window(self) -> Optional[Dict[str, Any]]:
        self._fg = self.screen_env.window_provider()[0]
        return dict(self._fg)

    def window_at_point(self, px: int, py: int) -> Optional[Dict[str, Any]]:
        return dict(self.screen_env.window_provider()[0])

    def get_cursor_pos(self) -> Optional[Tuple[int, int]]:
        return self.cursor

    def set_cursor_pos(self, x: int, y: int) -> bool:
        self.cursor = (int(x), int(y))
        return True

    def get_virtual_screen_rect(self) -> Tuple[int, int, int, int]:
        return (0, 0, 2560, 1440)

    def open_app(self, app_name: str, *, is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        self.opened_apps.append(app_name)
        return {"ok": True, "app_name": app_name, "display_name": app_name}

    def focus_window(self, hwnd: int, window_info: Dict[str, Any], *, is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        self._fg = dict(window_info)
        return {"ok": True, "hwnd": hwnd, "title": window_info.get("title", "")}

    def window_action(
        self,
        action: str,
        hwnd: int,
        window_info: Dict[str, Any],
        *,
        is_aborted: Callable[[], bool],
    ) -> Dict[str, Any]:
        self.window_actions.append({"action": action, "hwnd": hwnd, "win": dict(window_info)})
        return {"ok": True, "action": action, "hwnd": hwnd, "message": f"已执行窗口动作 {action}"}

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
        self.typed.append({"text": text, "press_enter": press_enter, "clear_first": clear_first})
        if press_enter and text:
            self.screen_env.stage = "search_results"
        return {"ok": True, "chars": len(text), "press_enter": press_enter, "clear_first": clear_first}

    def close_window_graceful(
        self,
        hwnd: int,
        window_info: Dict[str, Any],
        *,
        is_aborted: Callable[[], bool],
    ) -> Dict[str, Any]:
        self.closed_windows.append({"hwnd": hwnd, **dict(window_info)})
        return {"ok": True, "hwnd": hwnd, "title": window_info.get("title", ""), "message": f"已关闭 {window_info.get('title', '')}"}

    def click_at(
        self,
        x: int,
        y: int,
        *,
        button: str = "left",
        is_aborted: Callable[[], bool],
        restore_cursor: bool = True,
    ) -> Dict[str, Any]:
        orig = self.cursor
        self.cursor = (int(x), int(y))
        self.clicks.append({"x": int(x), "y": int(y), "button": button})
        if button == "double" and self.screen_env.stage == "search_results":
            self.screen_env.stage = "now_playing"
        if restore_cursor:
            self.cursor = orig
        return {
            "ok": True,
            "x": int(x),
            "y": int(y),
            "button": button,
            "cursor_restored": restore_cursor,
            "original_cursor": list(orig),
        }

    def drag_from_to(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        *,
        duration_ms: int = 160,
        is_aborted: Callable[[], bool],
        restore_cursor: bool = True,
    ) -> Dict[str, Any]:
        return {"ok": True, "x1": x1, "y1": y1, "x2": x2, "y2": y2}

    def scroll_at(
        self,
        x: int,
        y: int,
        *,
        delta: int = -360,
        is_aborted: Callable[[], bool],
        restore_cursor: bool = True,
    ) -> Dict[str, Any]:
        return {"ok": True, "x": x, "y": y, "delta": delta}

    def send_hotkey(self, canonical_keys: str, vk_codes: Sequence[int], *, extended: bool = False, is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        self.hotkeys.append({"keys": canonical_keys, "vks": list(vk_codes), "extended": extended})
        return {"ok": True, "keys": canonical_keys, "vks": list(vk_codes)}

    def check_takeover(self) -> Tuple[bool, str]:
        if self.takeover_after_clicks is not None and len(self.clicks) >= self.takeover_after_clicks:
            return True, "mock_user_mouse_click"
        return False, ""


class MockBidiLiveV39Server:
    """Loopback WebSocket mock for Gemini Live BidiGenerateContent."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.setup_messages: List[Dict[str, Any]] = []
        self.tool_responses: List[Dict[str, Any]] = []
        self.ws_url: str = ""
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._ready = threading.Event()
        self._stop = threading.Event()
        self._ws: Optional[web.WebSocketResponse] = None

    def start(self) -> None:
        def _run() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._loop = loop
            loop.run_until_complete(self._serve())
            loop.close()

        self._thread = threading.Thread(target=_run, name="mock-bidi-v39", daemon=True)
        self._thread.start()
        assert self._ready.wait(timeout=6.0), "MockBidiLiveV39Server failed to start"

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
        while not self._stop.is_set():
            await asyncio.sleep(0.03)
        await runner.cleanup()

    async def _ws_handler(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(max_msg_size=16 * 1024 * 1024)
        await ws.prepare(request)
        with self.lock:
            self._ws = ws
        async for msg in ws:
            if msg.type != aiohttp.WSMsgType.TEXT:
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
        asyncio.run_coroutine_threadsafe(self._ws.send_str(json.dumps(payload, ensure_ascii=False)), self._loop).result(timeout=4.0)

    def get_tool_response(self, call_id: str) -> Optional[Dict[str, Any]]:
        with self.lock:
            for r in self.tool_responses:
                if r.get("id") == call_id:
                    return r
        return None

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=4.0)


# ── Loopback Mock Gemini generateContent Server (Tests real stdlib HTTP & thinkingConfig fallback) ──


class _MockGeminiVisionHTTPHandler(http.server.BaseHTTPRequestHandler):
    requests_seen: List[Dict[str, Any]] = []

    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        self.__class__.requests_seen.append(
            {
                "path": self.path,
                "api_key": self.headers.get("x-goog-api-key", ""),
                "body": body,
            }
        )
        gen_cfg = body.get("generationConfig") or {}
        # Simulate a model that rejects thinkingConfig with HTTP 400 -> client must auto-retry without it!
        if "thinkingConfig" in gen_cfg and "no-thinking-model" in self.path:
            err = json.dumps({"error": {"code": 400, "message": "thinkingConfig is not supported by this model"}}).encode("utf-8")
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(err)))
            self.end_headers()
            self.wfile.write(err)
            return
        resp_obj = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "text": json.dumps(
                                    {
                                        "status": "done",
                                        "thought": "Loopback stdlib HTTP ok",
                                        "steps": [],
                                        "message": "已通过标准库 HTTP 校验完成。",
                                    },
                                    ensure_ascii=False,
                                )
                            }
                        ]
                    }
                }
            ]
        }
        raw = json.dumps(resp_obj, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


# ── Unit Tests ─────────────────────────────────────────────────────────────────


def run_unit_tests() -> None:
    print("[1/3] Running v39 unit tests (5 tools, refined risk keywords, gui_agent closed-loop, 429/503 failover, takeover/Esc, need_confirm, stdlib HTTP)...")

    # 1. Version & 5-tool slimming declaration checks
    assert DESKTOP_CONTROL_VERSION >= 39, DESKTOP_CONTROL_VERSION
    assert GUI_AGENT_VERSION >= 39, GUI_AGENT_VERSION
    assert DEFAULT_GUI_PRIMARY_MODEL == "gemini-3-flash-preview"
    assert DEFAULT_GUI_FALLBACK_MODEL == "gemini-3.5-flash-lite"
    assert DEFAULT_GUI_MAX_ROUNDS == 6
    assert DEFAULT_GUI_TIMEOUT_S == 30.0
    assert DEFAULT_GUI_THINKING_LEVEL == "low"
    assert RECOMMENDED_GUI_MODEL_IDS == (
        "gemini-3-flash-preview",
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite-preview",
        "gemini-3.5-flash",
    )

    live_decls = build_live_tool_declarations()
    live_names = [d["name"] for d in live_decls]
    assert live_names == [
        "operate_desktop",
        "look_at_screen",
        "dispatch_to_orca",
        "check_orca_progress",
        "steer_or_cancel_orca",
    ], live_names
    decl_map = {d["name"]: d for d in live_decls}
    op_props = decl_map["operate_desktop"]["parameters"]["properties"]
    assert {"goal", "app_hint", "confirmed", "confirmation_token"}.issubset(set(op_props.keys())), op_props
    assert decl_map["operate_desktop"]["parameters"]["required"] == ["goal"]
    assert decl_map["dispatch_to_orca"]["behavior"] == "NON_BLOCKING"
    assert "operate_desktop" in GEMINI_LIVE_SYSTEM_PROMPT and "嘴脑分离" in GEMINI_LIVE_SYSTEM_PROMPT
    for kw in ("0-1000", "double_click", "clear_first", "need_confirm", "done"):
        assert kw in GUI_AGENT_VISION_SYSTEM_PROMPT, f"Missing '{kw}' in GUI_AGENT_VISION_SYSTEM_PROMPT"

    # 2. Refined high-risk click keyword detection (fix bare '清空' false-positive!)
    low_risk_reasons = [
        "点击搜索框全选并清空",
        "清空搜索框",
        "清空输入框",
        "清空搜索栏并输入晴天",
        "点击播放按钮",
        "双击歌曲第一行",
    ]
    for r in low_risk_reasons:
        is_hi, trig = detect_high_risk_click(r, high_risk=False)
        assert is_hi is False, f"False positive high-risk on low-risk reason {r!r} (matched {trig!r})"

    high_risk_reasons = [
        "点击付款按钮",
        "确认支付",
        "点击转账",
        "立即下单",
        "点击购买",
        "提交订单",
        "删除文件",
        "彻底删除记录",
        "卸载程序",
        "清空回收站",
        "清空数据",
        "清空记录",
        "格式化磁盘",
        "对外发送邮件",
        "群发通知消息",
    ]
    for r in high_risk_reasons:
        is_hi, trig = detect_high_risk_click(r, high_risk=False)
        assert is_hi is True and trig, f"Missed high-risk click reason: {r!r}"

    # 3. Full multi-round gui_agent loop: observe -> combo(clear search + enter) -> observe -> double_click -> observe -> done!
    screen_env = MockV39ScreenEnv()
    mock_exec = MockV39DesktopExecutor(screen_env)
    mock_overlay = MockOverlayBackend()
    sv_mgr = ScreenVisionManager(grabber=screen_env.grab, window_provider=screen_env.window_provider, self_pid=99999)
    ov_mgr = ScreenOverlayManager(
        backend=mock_overlay,
        get_last_capture_meta=sv_mgr.get_last_capture_meta,
        get_screen_rect=lambda: (0, 0, 2560, 1440),
        enable_expiry_timer=True,
    )
    dc_mgr = DesktopActionManager(
        executor=mock_exec,
        self_pid=99999,
        get_last_capture_meta=sv_mgr.get_last_capture_meta,
        sensitive_keywords_provider=lambda: list(sv_mgr.sensitive_keywords),
        compare_patch_at=sv_mgr.compare_patch_at,
        wait_for_screen_settle=sv_mgr.wait_for_screen_settle,
        overlay_manager=ov_mgr,
        human_takeover_detector=mock_exec.check_takeover,
    )

    # Confirm actual desktop_click passes "点击搜索框全选并清空" and intercepts "清空回收站"
    sv_mgr.capture(scope="window", dedupe=False, trigger="gui_agent", grid_overlay=True)
    r_low = dc_mgr.desktop_click(315, 38, scope="window", reason="点击搜索框全选并清空")
    assert r_low["ok"] is True, r_low
    r_hi = dc_mgr.desktop_click(500, 500, scope="window", reason="点击清空回收站")
    assert r_hi["ok"] is False and r_hi["requires_confirmation"] is True and r_hi.get("confirmation_token"), r_hi
    dc_mgr.reset_turn_click_budget()
    mock_exec.clicks.clear()
    mock_overlay.click_marker_events.clear()

    state_transitions: List[bool] = []
    gui_events: List[Dict[str, Any]] = []
    vision_calls: List[Dict[str, Any]] = []

    def _music_vision_caller(**kwargs: Any) -> Dict[str, Any]:
        vision_calls.append({"model": kwargs["model"], "round_idx": kwargs["round_idx"], "meta": kwargs["meta"]})
        # Verify outgoing JPEG has 0-1000 red coordinate grid overlay drawn!
        img = Image.open(io.BytesIO(kwargs["jpeg_bytes"])).convert("RGB")
        arr = np.asarray(img, dtype=np.int16)
        x500 = int(round(0.5 * img.width))
        assert int(arr[img.height // 2, x500, 0]) > 50, "gui_agent frame missing 0-1000 grid overlay!"

        r_idx = kwargs["round_idx"]
        win_title = kwargs["meta"]["window_title"]
        if r_idx == 1:
            assert "音乐馆" in win_title, win_title
            return {
                "status": "continue",
                "thought": "当前在 QQ 音乐首页，先点击搜索框全选清空并输入稻香回车",
                "steps": [
                    {"action": "click", "x_norm": 320, "y_norm": 45, "scope": "window", "reason": "点击搜索框全选并清空"},
                    {"action": "type_text", "text": "稻香", "clear_first": True, "press_enter": True},
                ],
                "message": "正在搜索稻香",
            }
        if r_idx == 2:
            assert "搜索结果：稻香" in win_title, win_title
            return {
                "status": "continue",
                "thought": "搜索结果已出现，列表首行双击播放稻香",
                "steps": [
                    {"action": "double_click", "x_norm": 420, "y_norm": 280, "scope": "window", "reason": "双击稻香播放"},
                ],
                "message": "正在双击播放稻香",
            }
        assert "正在播放：稻香" in win_title, win_title
        return {
            "status": "done",
            "thought": "底部播放栏已显示正在播放稻香，验收通过",
            "steps": [],
            "message": "已在 QQ 音乐搜索并双击播放稻香。",
        }

    with tempfile.TemporaryDirectory(prefix="parasite-v39-unit-") as td:
        cfg_path = Path(td) / "desktop-control.json"
        dc_mgr.config_path = cfg_path
        ga_mgr = GuiAgentManager(
            desktop_actions=dc_mgr,
            screen_vision=sv_mgr,
            screen_overlay=ov_mgr,
            config_path=cfg_path,
            vision_caller=_music_vision_caller,
            on_event=gui_events.append,
            on_state_change=lambda active, _info: state_transitions.append(active),
            allow_external=False,
        )

        res_play = ga_mgr.run_goal("打开 QQ音乐搜索并播放稻香", app_hint="QQ音乐")
        assert res_play["ok"] is True and res_play["status"] == "done", res_play
        assert res_play["rounds"] == 3 and res_play["model_used"] == "gemini-3-flash-preview", res_play
        assert len(res_play["steps_executed"]) == 3, res_play["steps_executed"]
        assert [c["button"] for c in mock_exec.clicks] == ["left", "double"], mock_exec.clicks
        assert mock_exec.typed[-1] == {"text": "稻香", "press_enter": True, "clear_first": True}
        assert len(mock_overlay.click_marker_events) == 2
        assert state_transitions == [True, False], state_transitions
        assert any(e.get("model") == "gemini-3-flash-preview" and e.get("round") == 2 for e in gui_events), gui_events

        # 4. Auto-failover on HTTP 429 and HTTP 503 -> gemini-3.5-flash-lite
        for err_code in (429, 503):
            fo_calls: List[str] = []

            def _failover_caller(code: int = err_code, **kwargs: Any) -> Dict[str, Any]:
                fo_calls.append(kwargs["model"])
                if kwargs["model"] == "gemini-3-flash-preview":
                    raise HTTPStatusError(code, f"Simulated HTTP {code}")
                return {
                    "status": "done",
                    "thought": f"fallback succeeded after {code}",
                    "steps": [],
                    "message": f"备模型兜底完成（HTTP {code}）",
                }

            ga_fo = GuiAgentManager(
                desktop_actions=dc_mgr,
                screen_vision=sv_mgr,
                screen_overlay=ov_mgr,
                vision_caller=_failover_caller,
                allow_external=False,
            )
            r_fo = ga_fo.run_goal("验证自动故障转移", app_hint="QQ音乐")
            assert r_fo["ok"] is True and r_fo["status"] == "done", r_fo
            assert r_fo["model_used"] == "gemini-3.5-flash-lite" and r_fo["failover_used"] is True, r_fo
            assert fo_calls == ["gemini-3-flash-preview", "gemini-3.5-flash-lite"], fo_calls

        # 5. Human takeover (paused_by_user) immediately aborts loop (never runs Round 2!)
        dc_mgr.reset_turn_click_budget()
        mock_exec.clicks.clear()
        mock_exec.takeover_after_clicks = 1
        takeover_rounds: List[int] = []
        takeover_states: List[bool] = []

        def _takeover_vision(**kwargs: Any) -> Dict[str, Any]:
            takeover_rounds.append(kwargs["round_idx"])
            return {
                "status": "continue",
                "thought": "执行两步点击",
                "steps": [
                    {"action": "click", "x_norm": 300, "y_norm": 300, "reason": "第一步"},
                    {"action": "click", "x_norm": 400, "y_norm": 400, "reason": "第二步不应执行"},
                ],
                "message": "执行中",
            }

        ga_to = GuiAgentManager(
            desktop_actions=dc_mgr,
            screen_vision=sv_mgr,
            vision_caller=_takeover_vision,
            on_state_change=lambda active, _info: takeover_states.append(active),
            allow_external=False,
        )
        r_to = ga_to.run_goal("测试人类接管即停")
        assert r_to["ok"] is False and r_to["status"] == "paused_by_user" and r_to["paused_by_user"] is True, r_to
        assert takeover_rounds == [1], f"Should abort after round 1, got {takeover_rounds}"
        assert len(mock_exec.clicks) == 1
        assert takeover_states == [True, False]
        mock_exec.takeover_after_clicks = None

        # 6. Esc emergency_stop immediately aborts loop & clears pending tokens
        esc_rounds: List[int] = []

        def _esc_vision(**kwargs: Any) -> Dict[str, Any]:
            esc_rounds.append(kwargs["round_idx"])
            ga_esc.emergency_stop("esc_key")
            dc_mgr.emergency_stop("esc_key")
            return {
                "status": "continue",
                "thought": "准备点击但已被急停",
                "steps": [{"action": "click", "x_norm": 200, "y_norm": 200, "reason": "不应执行"}],
                "message": "急停测试",
            }

        ga_esc = GuiAgentManager(
            desktop_actions=dc_mgr,
            screen_vision=sv_mgr,
            vision_caller=_esc_vision,
            allow_external=False,
        )
        r_esc = ga_esc.run_goal("测试 Esc 急停中止循环")
        assert r_esc["ok"] is False and r_esc["status"] == "emergency_stopped" and r_esc["emergency_stopped"] is True, r_esc
        assert esc_rounds == [1], esc_rounds
        dc_mgr.clear_emergency_stop()

        # 7. High-risk need_confirm secondary confirmation round-trip (Path A: vision model & Path B: desktop_actions)
        dc_mgr.reset_turn_click_budget()
        mock_exec.clicks.clear()
        confirm_calls = 0

        def _confirm_vision_path_a(**kwargs: Any) -> Dict[str, Any]:
            nonlocal confirm_calls
            confirm_calls += 1
            if confirm_calls == 1:
                return {
                    "status": "need_confirm",
                    "thought": "目标是点击确认支付按钮，属于不可逆高风险动作",
                    "steps": [{"action": "click", "x_norm": 500, "y_norm": 600, "reason": "点击确认支付按钮", "high_risk": True}],
                    "message": "准备点击确认支付按钮",
                    "confirm_summary": "点击确认支付 99 元",
                }
            return {
                "status": "done",
                "thought": "支付按钮已点击并确认完成",
                "steps": [],
                "message": "已按你的确认完成支付点击。",
            }

        ga_cf = GuiAgentManager(
            desktop_actions=dc_mgr,
            screen_vision=sv_mgr,
            vision_caller=_confirm_vision_path_a,
            allow_external=False,
        )
        r_cf1 = ga_cf.run_goal("帮我点确认支付按钮")
        assert r_cf1["ok"] is False and r_cf1["status"] == "need_confirm" and r_cf1["requires_confirmation"] is True, r_cf1
        tok_a = r_cf1["confirmation_token"]
        assert tok_a.startswith("ga_") and len(mock_exec.clicks) == 0

        # Invalid token rejected
        r_cf_bad = ga_cf.run_goal("帮我点确认支付按钮", confirmed=True, confirmation_token="ga_invalid")
        assert r_cf_bad["ok"] is False and r_cf_bad["error_code"] == "invalid_or_expired_token", r_cf_bad

        # Valid confirmation executes pending step and completes verification round!
        r_cf2 = ga_cf.run_goal("帮我点确认支付按钮", confirmed=True, confirmation_token=tok_a)
        assert r_cf2["ok"] is True and r_cf2["status"] == "done" and len(mock_exec.clicks) == 1, r_cf2

        # Path B: vision returns continue with high-risk step -> desktop_actions intercepts -> resume with token succeeds!
        mock_exec.clicks.clear()
        pb_calls = 0

        def _confirm_vision_path_b(**kwargs: Any) -> Dict[str, Any]:
            nonlocal pb_calls
            pb_calls += 1
            if pb_calls == 1:
                return {
                    "status": "continue",
                    "thought": "点击清空回收站按钮",
                    "steps": [{"action": "click", "x_norm": 520, "y_norm": 520, "reason": "点击清空回收站"}],
                    "message": "正在清空回收站",
                }
            return {"status": "done", "thought": "回收站已清空", "steps": [], "message": "已清空回收站。"}

        ga_pb = GuiAgentManager(
            desktop_actions=dc_mgr,
            screen_vision=sv_mgr,
            vision_caller=_confirm_vision_path_b,
            allow_external=False,
        )
        r_pb1 = ga_pb.run_goal("帮我点击桌面清空回收站按钮")
        assert r_pb1["ok"] is False and r_pb1["status"] == "need_confirm" and r_pb1["requires_confirmation"] is True, r_pb1
        tok_b = r_pb1["confirmation_token"]
        assert tok_b.startswith("dc_") and len(mock_exec.clicks) == 0
        r_pb2 = ga_pb.run_goal("帮我点击桌面清空回收站按钮", confirmed=True, confirmation_token=tok_b)
        assert r_pb2["ok"] is True and r_pb2["status"] == "done" and len(mock_exec.clicks) == 1, r_pb2

        # 8. Zero-vision fast path (media key + window action + close_window confirmation)
        r_fp_next = ga_mgr.run_goal("下一首")
        assert r_fp_next["ok"] is True and r_fp_next["fast_path"] is True and r_fp_next["rounds"] == 0, r_fp_next
        r_fp_snap = ga_mgr.run_goal("把当前窗口放到左半屏")
        assert r_fp_snap["ok"] is True and r_fp_snap["fast_path"] is True and mock_exec.window_actions[-1]["action"] == "snap_left", r_fp_snap
        r_fp_close1 = ga_mgr.run_goal("关闭记事本窗口")
        assert r_fp_close1["ok"] is False and r_fp_close1["status"] == "need_confirm" and r_fp_close1["requires_confirmation"] is True, r_fp_close1
        r_fp_close2 = ga_mgr.run_goal("关闭记事本窗口", confirmed=True, confirmation_token=r_fp_close1["confirmation_token"])
        assert r_fp_close2["ok"] is True and r_fp_close2["status"] == "done", r_fp_close2

        # 9. Config persistence in desktop-control.json -> gui_agent (zero plaintext secrets, coexists with desktop_actions!)
        ga_mgr.update_config(primary_model="gemini-3.5-flash-lite", max_rounds=5)
        dc_mgr.update_settings(confirm_high_risk=True)
        persisted = json.loads(cfg_path.read_text(encoding="utf-8"))
        assert persisted["desktop_control_enabled"] is True and persisted["confirm_high_risk"] is True
        assert persisted["gui_agent"]["primary_model"] == "gemini-3.5-flash-lite"
        assert persisted["gui_agent"]["max_rounds"] == 5
        assert "api_key" not in json.dumps(persisted).lower()

        # Reload check
        ga_reloaded = GuiAgentManager(desktop_actions=dc_mgr, screen_vision=sv_mgr, config_path=cfg_path, allow_external=False)
        assert ga_reloaded.config.primary_model == "gemini-3.5-flash-lite" and ga_reloaded.config.max_rounds == 5

        # 10. Real stdlib HTTP transport against loopback mock + thinkingConfig HTTP 400 fallback + external block!
        mock_vis_srv = socketserver.TCPServer(("127.0.0.1", 0), _MockGeminiVisionHTTPHandler)
        vis_port = mock_vis_srv.server_address[1]
        threading.Thread(target=mock_vis_srv.serve_forever, daemon=True).start()
        try:
            _MockGeminiVisionHTTPHandler.requests_seen.clear()
            ga_http = GuiAgentManager(
                desktop_actions=dc_mgr,
                screen_vision=sv_mgr,
                base_url=f"http://127.0.0.1:{vis_port}/v1beta",
                api_key_resolver=lambda: ("FAKE_UNIT_KEY_NO_DISK", "runtime"),
                allow_external=False,
                enable_fast_path=False,
            )
            ga_http.update_config(primary_model="no-thinking-model", fallback_model="gemini-3.5-flash-lite", thinking_level="low")
            r_http = ga_http.run_goal("测试标准库 HTTP 与 thinkingConfig 自动回退")
            assert r_http["ok"] is True and r_http["status"] == "done", r_http
            assert len(_MockGeminiVisionHTTPHandler.requests_seen) == 2, _MockGeminiVisionHTTPHandler.requests_seen
            assert "thinkingConfig" in _MockGeminiVisionHTTPHandler.requests_seen[0]["body"]["generationConfig"]
            assert "thinkingConfig" not in _MockGeminiVisionHTTPHandler.requests_seen[1]["body"]["generationConfig"]
            assert _MockGeminiVisionHTTPHandler.requests_seen[1]["api_key"] == "FAKE_UNIT_KEY_NO_DISK"

            # Verify external URL is strictly blocked when allow_external=False
            ga_ext_blocked = GuiAgentManager(
                desktop_actions=dc_mgr,
                screen_vision=sv_mgr,
                allow_external=False,
                enable_fast_path=False,
            )
            r_ext = ga_ext_blocked.run_goal("验证隔离测试禁止外网")
            assert r_ext["ok"] is False and r_ext["error_code"] == "vision_call_failed" and "禁止" in r_ext["message"], r_ext
        finally:
            mock_vis_srv.shutdown()
            mock_vis_srv.server_close()

    ov_mgr.shutdown()
    print("    Unit tests PASSED.")


# ── Full Isolated CompanionServer + Gemini Live + Playwright E2E Test ──────────


def run_e2e_test() -> None:
    print("[2/3] Starting isolated CompanionServer (v39) + MockBidiLiveV39Server + MockGuiVision...")
    mock_breeze = socketserver.TCPServer(("127.0.0.1", 0), _MockBreezeHandler)
    breeze_port = mock_breeze.server_address[1]
    threading.Thread(target=mock_breeze.serve_forever, daemon=True).start()

    mock_live = MockBidiLiveV39Server()
    mock_live.start()
    mock_screen = MockV39ScreenEnv()
    mock_exec = MockV39DesktopExecutor(mock_screen)
    mock_overlay = MockOverlayBackend()

    def _e2e_vision_caller(**kwargs: Any) -> Dict[str, Any]:
        r_idx = kwargs["round_idx"]
        if r_idx == 1:
            return {
                "status": "continue",
                "thought": "E2E 第1轮：点搜索框并输入晴天回车",
                "steps": [
                    {"action": "click", "x_norm": 320, "y_norm": 45, "scope": "window", "reason": "点击搜索框全选并清空"},
                    {"action": "type_text", "text": "晴天", "clear_first": True, "press_enter": True},
                ],
                "message": "已搜索晴天",
            }
        if r_idx == 2:
            return {
                "status": "continue",
                "thought": "E2E 第2轮：双击晴天播放",
                "steps": [
                    {"action": "double_click", "x_norm": 420, "y_norm": 280, "scope": "window", "reason": "双击晴天播放"},
                ],
                "message": "正在播放晴天",
            }
        return {
            "status": "done",
            "thought": "E2E 第3轮：确认播放栏已开始播放",
            "steps": [],
            "message": "已在 QQ 音乐搜索并播放晴天。",
        }

    def _fake_orca_cli(args: List[str], timeout: int = 8) -> Tuple[int, str]:
        if args[:2] == ["bot", "list"]:
            return 0, json.dumps({"ok": True, "result": {"bots": [{"name": "parasite", "worktreeId": "wt-v39", "orcaSessionId": "39393939-1111-2222-3333-444444444444"}]}})
        return 0, json.dumps({"ok": True, "result": {}})

    with tempfile.TemporaryDirectory(prefix="parasite-v39-e2e-") as td:
        tmp = Path(td)
        dc_cfg_path = tmp / "desktop-control.json"
        presets_path = tmp / "presets.json"
        presets_path.write_text(
            json.dumps(
                {
                    "active_id": "p39",
                    "presets": [{"id": "p39", "name": "Mock V39", "voice_id": "mock_v39", "instruction": "Speak naturally.", "cfg_scale": 1.0, "seed": 42}],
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
                    desktop_control_config_path=dc_cfg_path,
                    desktop_executor=mock_exec,
                    screen_vision_config_path=tmp / "screen-vision.json",
                    screen_grabber=mock_screen.grab,
                    screen_window_provider=mock_screen.window_provider,
                    screen_overlay_backend=mock_overlay,
                    gui_vision_caller=_e2e_vision_caller,
                    focus_prefs_path=tmp / "focus.json",
                )
                srv.bridge.desktop_actions._self_pid = 99999
                srv.bridge.screen_vision._self_pid = 99999
                runner = await srv.start()
                srv_holder["srv"] = srv
                srv_ready.set()
                while not srv_stop.is_set():
                    await asyncio.sleep(0.03)
                srv.bridge.shutdown()
                await runner.cleanup()

            srv_loop.run_until_complete(_main())
            srv_loop.close()

        srv_thread = threading.Thread(target=_run_srv, name="v39-e2e-srv", daemon=True)
        srv_thread.start()
        assert srv_ready.wait(timeout=10.0), "CompanionServer v39 failed to start"
        base_url = f"http://127.0.0.1:{srv_holder['srv'].actual_port}"

        try:
            # 1. Verify /api/status backend_version=39, exact 5 tools, and default gui_agent config
            st0 = _api_get(base_url, "/api/status")
            assert st0["backend_version"] >= 39, st0
            assert st0["three_tier_architecture"]["version"] == 39
            assert st0["gemini_live"]["tools"] == [
                "operate_desktop",
                "look_at_screen",
                "dispatch_to_orca",
                "check_orca_progress",
                "steer_or_cancel_orca",
            ], st0["gemini_live"]["tools"]
            ga0 = st0["desktop_control"]["gui_agent"]
            assert ga0["primary_model"] == "gemini-3-flash-preview", ga0
            assert ga0["fallback_model"] == "gemini-3.5-flash-lite", ga0
            assert ga0["plaintext_secret_persisted"] is False

            # 2. Connect Gemini Live mock & verify 5 tools in setup payload
            r_live = _api_post(
                base_url,
                "/api/voice_engine",
                {"voice_engine_mode": "gemini_live", "ws_url": mock_live.ws_url, "auto_connect": True},
            )
            assert r_live["ok"] is True and r_live["gemini_live"]["connected"] is True, r_live
            _wait_until(lambda: len(mock_live.setup_messages) >= 1, msg="No Gemini Live setup sent")
            setup = mock_live.setup_messages[-1]
            decls = [d["name"] for d in setup["tools"][0]["functionDeclarations"]]
            assert decls == [
                "operate_desktop",
                "look_at_screen",
                "dispatch_to_orca",
                "check_orca_progress",
                "steer_or_cancel_orca",
            ], decls

            # 3. Headless Edge Playwright UI test (Dark + Light themes, Drawer Tab 2 GUI model dropdown, live status bar)
            print("[3/3] Running Headless Edge UI verification (Dark + Light, Drawer Tab 2 GUI model dropdown, live operate_desktop WS sync, 0 console errors)...")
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
                page.wait_for_function("() => (window.__ORCA_VOICE_DEBUG__?.getSnapshot().backendVersion || 0) >= 39")

                # Open Drawer -> Tab 2 ("对话与后端")
                page.click("#btn-presets")
                page.wait_for_selector("#presets-drawer", state="visible")
                page.click('#drawer-tabs [data-tab="chat"]')
                page.wait_for_selector("#drw-sel-gui-model", state="visible")

                # Verify default model & all 4 options
                assert page.input_value("#drw-sel-gui-model") == "gemini-3-flash-preview"
                opts = page.eval_on_selector_all("#drw-sel-gui-model option", "els => els.map(e => e.value)")
                assert opts == list(RECOMMENDED_GUI_MODEL_IDS), opts

                # Switch model via UI dropdown -> persists to desktop-control.json!
                page.select_option("#drw-sel-gui-model", "gemini-3.5-flash-lite")
                page.wait_for_function(
                    "() => window.__ORCA_VOICE_DEBUG__?.getSnapshot().desktopControl?.gui_agent?.primary_model === 'gemini-3.5-flash-lite'",
                    timeout=4000,
                )
                persisted_ui = json.loads(dc_cfg_path.read_text(encoding="utf-8"))
                assert persisted_ui["gui_agent"]["primary_model"] == "gemini-3.5-flash-lite", persisted_ui

                # Switch back to gemini-3-flash-preview and run operate_desktop via Gemini Live!
                page.select_option("#drw-sel-gui-model", "gemini-3-flash-preview")
                page.wait_for_function(
                    "() => window.__ORCA_VOICE_DEBUG__?.getSnapshot().desktopControl?.gui_agent?.primary_model === 'gemini-3-flash-preview'",
                    timeout=4000,
                )

                mock_live.send_tool_call(
                    "v39_op_1",
                    OPERATE_DESKTOP_TOOL_NAME,
                    {"goal": "打开 QQ 音乐搜索并播放晴天", "app_hint": "QQ音乐"},
                )
                _wait_until(lambda: mock_live.get_tool_response("v39_op_1") is not None, timeout_s=8.0, msg="operate_desktop toolResponse missing")
                op_resp = mock_live.get_tool_response("v39_op_1")["response"]
                assert op_resp["ok"] is True and op_resp["status"] == "done" and op_resp["rounds"] == 3, op_resp
                assert op_resp["model_used"] == "gemini-3-flash-preview", op_resp

                # Verify Drawer Tab 2 status bar shows round & model name live!
                page.wait_for_function(
                    "() => { const t = document.getElementById('desktop-action-status-text')?.textContent || ''; return t.includes('gemini-3-flash-preview') && t.includes('3'); }",
                    timeout=4000,
                )

                # Verify Light theme renders cleanly with 0 errors
                page.evaluate("() => window.__ORCA_VOICE_DEBUG__.setTheme('light')")
                page.wait_for_function("() => document.documentElement.dataset.theme === 'light'")
                page.wait_for_timeout(120)
                assert page.is_visible("#drw-sel-gui-model")

                # Verify Dark theme also renders cleanly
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

    print(
        "E2E test passed: v39 backend_version=39, Skydive 5-tool mouth-brain separation, "
        "refined high-risk click keywords (清空搜索框 pass vs 清空回收站 confirm), "
        "gui_agent multi-round closed-loop + 429/503 auto-failover + takeover/Esc abort + need_confirm round-trip, "
        "Drawer Tab 2 GUI model selector (Dark+Light), 0 WinMM, 0 console errors!"
    )


def main() -> None:
    set_winmm_blocked(True)
    run_unit_tests()
    run_e2e_test()


if __name__ == "__main__":
    main()
