"""Isolated unit, loopback Gemini Live WS, & Headless Edge Dark/Light E2E regression suite
for parasite v48 (backend_version=48): Zero-Model-Cost Speculative Early-Act.

Covers:
  1) Real-time half-sentence streaming (`打开谷歌浏览器` -> `帮我搜西湖牛排` -> `然后打开它选择第三个`):
     - Pre-executes reversible `open_app("chrome")` mid-sentence on boundary trigger;
     - Deduplicates subsequent chunks in the same turn / 10s window (`speculative_skipped_dedupe`).
  2) Truncation & 220ms stability debounce protection:
     - `打开QQ` followed within 60ms by `音乐，放稻香` NEVER misfires `qq`, fires `qqmusic`;
     - `打开谷歌浏览器` without trailing boundary fires after ~220ms stability;
     - Truncated fragments (`打开谷`, `打开谷歌浏览`, `打开 github.co`) NEVER fire.
  3) All three strictly reversible starter categories:
     - Known apps (Chrome, QQ音乐, 微信, VS Code, Obsidian, 资源管理器, 高德地图, 百度地图, etc.);
     - Focus explicit single window (`切到微信`) vs multi-window disambiguation silent skip (`切到Chrome` with 2 Chrome windows);
     - Explicit safe common-TLD URL (`打开 github.com`, `打开 bilibili.com`) + dangerous scheme block (`javascript:`, `file:`).
  4) Negation suppression (`不要打开谷歌浏览器`, `先别开微信`, `别切到QQ音乐`, `取消打开记事本`, `不是打开Chrome`, mid-debounce negation)
     & irreversible action non-matching (`关闭微信`, `删除文件`, `发给张三`, `付款`, `点击发送`, `输入密码`).
  5) Hard guardrails (`speculative_early_act_enabled`, `desktop_control_enabled`, `emergency_stop()`, human takeover, non-Live mode)
     & independent config persistence (`speculative-early-act.json` NEVER modifies `desktop-control.json`).
  6) Seamless handoff to full `operate_desktop(goal=...)`:
     - Multi-step visual loop Round 1 automatically injects completed speculative context;
     - Single-step duplicate fast-path (`打开谷歌浏览器`) directly reuses and skips duplicate `open_app`.
  7) Full loopback Gemini Live WS + CompanionServer + Headless Edge Dark/Light Drawer Tab 2 UI verification:
     - `backend_version == 48`, live WS `speculative_early_act_event` status bar feedback,
       Tab 2 `边说边抢跑` toggle + hit count display, 0 console errors, 0 page errors, 0 WinMM calls.
"""

from __future__ import annotations

import asyncio
import hashlib
import http.server
import io
import json
import math
from pathlib import Path
import struct
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
import urllib.error
import urllib.request

sys.dont_write_bytecode = True

PROJECT_DIR = Path(__file__).resolve().parents[1]
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from aiohttp import WSMsgType, web  # noqa: E402
from PIL import Image  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402

from desktop_actions import DesktopActionManager  # noqa: E402
from gui_agent import GuiAgentManager  # noqa: E402
from mic_winmm import get_winmm_call_counts, set_winmm_blocked  # noqa: E402
from screen_frames import ScreenVisionManager  # noqa: E402
from screen_overlay import MockOverlayBackend, ScreenOverlayManager  # noqa: E402
from server import CompanionServer  # noqa: E402
from speculative_early_act import SpeculativeEarlyActManager  # noqa: E402


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_test_jpeg(w: int = 1067, h: int = 600, color: Tuple[int, int, int] = (28, 36, 48)) -> bytes:
    img = Image.new("RGB", (w, h), color=color)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=70)
    return buf.getvalue()


def _http_json(url: str, *, method: str = "GET", body: Optional[Dict[str, Any]] = None) -> Tuple[int, Dict[str, Any]]:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=8.0) as resp:
            return int(resp.status), json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = {"raw": raw}
        return int(exc.code), parsed


def _wait_until(pred: Callable[[], bool], *, timeout_s: float = 6.0, interval_s: float = 0.02, msg: str = "timeout") -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if pred():
            return
        time.sleep(interval_s)
    raise AssertionError(msg)


class _MockDesktopExecutorV48:
    """Strictly isolated in-memory executor — zero real OS / process / browser calls."""

    def __init__(self, windows: Optional[List[Dict[str, Any]]] = None) -> None:
        self.lock = threading.Lock()
        self.windows: List[Dict[str, Any]] = list(
            windows
            or [
                {
                    "hwnd": 1001,
                    "title": "微信",
                    "process_name": "Weixin.exe",
                    "class_name": "WeChatMainWndForPC",
                    "minimized": False,
                    "rect": (100, 100, 1100, 800),
                },
                {
                    "hwnd": 1002,
                    "title": "Google Chrome - 新标签页",
                    "process_name": "chrome.exe",
                    "class_name": "Chrome_WidgetWin_1",
                    "minimized": False,
                    "rect": (80, 60, 1360, 860),
                },
            ]
        )
        self.open_app_calls: List[str] = []
        self.focus_window_calls: List[Tuple[int, str]] = []
        self.open_url_calls: List[str] = []
        self.close_calls: List[str] = []
        self.type_calls: List[str] = []
        self.click_calls: List[Tuple[int, int, str]] = []
        self.hotkey_calls: List[str] = []

    def open_app(self, app_name: str, *, is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped"}
        with self.lock:
            self.open_app_calls.append(app_name)
        return {"ok": True, "app_name": app_name, "source": "mock_v48"}

    def list_windows(self, filter_text: str = "") -> List[Dict[str, Any]]:
        with self.lock:
            return [dict(w) for w in self.windows]

    def focus_window(self, hwnd: int, window_info: Dict[str, Any], *, is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped"}
        title = str(window_info.get("title") or "")
        with self.lock:
            self.focus_window_calls.append((int(hwnd), title))
        return {"ok": True, "hwnd": int(hwnd), "title": title}

    def window_action(self, action: str, hwnd: int, window_info: Dict[str, Any], *, is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        return {"ok": True, "action": action, "hwnd": int(hwnd)}

    def open_url(self, url: str, *, is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped"}
        with self.lock:
            self.open_url_calls.append(url)
        return {"ok": True, "url": url}

    def type_text(self, text: str, *, press_enter: bool = False, clear_first: bool = False, target_window=None, is_aborted: Callable[[], bool] = lambda: False) -> Dict[str, Any]:
        with self.lock:
            self.type_calls.append(text)
        return {"ok": True, "typed_chars": len(text)}

    def close_window_graceful(self, hwnd: int, window_info: Dict[str, Any], *, is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        with self.lock:
            self.close_calls.append(str(window_info.get("title") or hwnd))
        return {"ok": True}

    def click_at(self, x: int, y: int, *, button: str = "left", is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        with self.lock:
            self.click_calls.append((int(x), int(y), button))
        return {"ok": True, "x": int(x), "y": int(y), "button": button}

    def send_hotkey(self, canonical_keys: str, vks, *, extended: bool = False, is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        with self.lock:
            self.hotkey_calls.append(canonical_keys)
        return {"ok": True, "keys": canonical_keys}

    def drag_to(self, x1: int, y1: int, x2: int, y2: int, *, is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        return {"ok": True}

    def scroll_at(self, x: int, y: int, delta: int, *, is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        return {"ok": True, "delta": int(delta)}

    def get_cursor_pos(self) -> Optional[Tuple[int, int]]:
        return (500, 400)

    def set_cursor_pos(self, x: int, y: int) -> bool:
        return True

    def get_last_input_tick(self) -> int:
        return 1000

    def get_window_at_point(self, x: int, y: int) -> Optional[Dict[str, Any]]:
        return self.windows[0] if self.windows else None

    def get_foreground_window_info(self) -> Optional[Dict[str, Any]]:
        return self.windows[0] if self.windows else None


class _MockScreenGrabberV48:
    def __init__(self) -> None:
        self._img = Image.new("RGB", (1067, 600), color=(26, 34, 48))

    def __call__(self, bbox: Optional[Tuple[int, int, int, int]] = None, all_screens: bool = True) -> Image.Image:
        return self._img.copy()


def _start_mock_breeze() -> Tuple[http.server.ThreadingHTTPServer, str]:
    class _Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            if self.path == "/health":
                body = json.dumps({"status": "ok", "sample_rate": 24000, "ws_port": 0}).encode("utf-8")
            elif self.path == "/v1/voices":
                body = json.dumps([{"id": "orca_clear_female", "saved": True, "seconds": 4.8}]).encode("utf-8")
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = int(srv.server_address[1])
    threading.Thread(target=srv.serve_forever, daemon=True, name="mock-breeze-v48").start()
    return srv, f"http://127.0.0.1:{port}"


class _MockGeminiLiveV48Server:
    """Loopback mock BidiGenerateContent server for streaming inputTranscription & toolCall."""

    def __init__(self) -> None:
        self.port = 0
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.thread: Optional[threading.Thread] = None
        self._ready = threading.Event()
        self._stop_evt: Optional[asyncio.Event] = None
        self._lock = threading.Lock()
        self.ws: Optional[web.WebSocketResponse] = None
        self.tool_responses: List[Dict[str, Any]] = []

    @property
    def ws_url(self) -> str:
        return f"ws://127.0.0.1:{self.port}/ws/BidiGenerateContent"

    def start(self) -> None:
        def _runner() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self.loop = loop
            self._stop_evt = asyncio.Event()
            loop.run_until_complete(self._serve())
            loop.close()

        self.thread = threading.Thread(target=_runner, daemon=True, name="mock-live-v48")
        self.thread.start()
        assert self._ready.wait(timeout=8.0), "Mock Gemini Live v48 server failed to start"

    async def _serve(self) -> None:
        app = web.Application()
        app.router.add_get("/ws/BidiGenerateContent", self._handle_ws)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        self.port = int(site._server.sockets[0].getsockname()[1])
        self._ready.set()
        assert self._stop_evt is not None
        await self._stop_evt.wait()
        await runner.cleanup()

    async def _handle_ws(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(max_msg_size=8 * 1024 * 1024)
        await ws.prepare(request)
        with self._lock:
            self.ws = ws
        try:
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                data = json.loads(msg.data)
                if "setup" in data:
                    await ws.send_json({"setupComplete": {}})
                elif "toolResponse" in data:
                    with self._lock:
                        self.tool_responses.append(data["toolResponse"])
        finally:
            with self._lock:
                if self.ws is ws:
                    self.ws = None
        return ws

    def push_json(self, payload: Dict[str, Any]) -> None:
        assert self.loop is not None
        with self._lock:
            ws = self.ws
        assert ws is not None and not ws.closed, "Mock Live WS not connected"
        fut = asyncio.run_coroutine_threadsafe(ws.send_json(payload), self.loop)
        fut.result(timeout=5.0)

    def stop(self) -> None:
        if self.loop and self._stop_evt:
            self.loop.call_soon_threadsafe(self._stop_evt.set)
        if self.thread:
            self.thread.join(timeout=4.0)


def test_unit_speculative_early_act_core() -> None:
    print("[1/4] Testing SpeculativeEarlyActManager core (streaming, debounce, negation, irreversible, disambig, guardrails)...")
    with tempfile.TemporaryDirectory(prefix="parasite_v48_unit_") as tmp:
        tmp_dir = Path(tmp)
        dc_path = tmp_dir / "desktop-control.json"
        spec_path = tmp_dir / "speculative-early-act.json"
        # Seed realistic owner desktop-control.json and verify it is NEVER modified!
        dc_seed = {
            "version": 46,
            "desktop_control_enabled": True,
            "confirm_high_risk": True,
            "gui_agent": {
                "provider": "openai_compat",
                "openai_base_url": "http://127.0.0.1:3425/v1",
                "openai_model": "cpa/gpt-6.1-terra",
            },
        }
        dc_path.write_text(json.dumps(dc_seed, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        dc_hash_before = _sha256_file(dc_path)

        mock_exec = _MockDesktopExecutorV48()
        dc_mgr = DesktopActionManager(config_path=dc_path, executor=mock_exec)

        events: List[Dict[str, Any]] = []
        live_active = [True]
        human_takeover = [False]
        spec = SpeculativeEarlyActManager(
            desktop_actions=dc_mgr,
            config_path=spec_path,
            debounce_ms=140,
            dedupe_window_s=10.0,
            is_gemini_live_active=lambda: live_active[0],
            is_human_takeover=lambda: human_takeover[0],
            on_event=lambda e: events.append(e),
            sync_exec=True,
        )

        # 1a) Half-sentence streaming: "打开谷歌浏览器" -> "帮我搜西湖牛排" -> "然后打开它选择第三个"
        r1 = spec.feed_chunk("打开谷歌浏览器", finished=False, new_turn=True)
        assert r1["action"] == "debouncing", r1
        assert len(mock_exec.open_app_calls) == 0, "Should debounce before boundary word arrives"

        # Boundary chunk arrives before debounce expires -> fires IMMEDIATELY!
        r2 = spec.feed_chunk("帮我搜西湖牛排", finished=False)
        assert r2["action"] == "triggered" and r2["trigger_mode"] == "boundary", r2
        assert r2["action_type"] == "open_app" and r2["canonical_target"] == "chrome", r2
        assert len(mock_exec.open_app_calls) == 1, mock_exec.open_app_calls

        # Third chunk arrives in same turn -> deduplicated!
        r3 = spec.feed_chunk("然后打开它选择第三个", finished=True)
        assert r3["action"] == "skipped_dedupe", r3
        assert len(mock_exec.open_app_calls) == 1, "Must NOT duplicate open_app in same turn!"
        snap = spec.snapshot()
        assert snap["speculative_hits"] == 1 and snap["speculative_skipped_dedupe"] == 1, snap
        assert snap["last_speculative_action"]["canonical_target"] == "chrome"
        assert "已提前拉起" in snap["last_speculative_action"]["summary"]

        # 1b) Truncation protection: "打开QQ" followed within 40ms by "音乐，放稻香" -> MUST NOT open QQ, opens QQ音乐!
        spec.reset_turn()
        r_qq1 = spec.feed_chunk("打开QQ", finished=False)
        assert r_qq1["action"] == "debouncing", r_qq1
        time.sleep(0.04)
        assert len(mock_exec.open_app_calls) == 1, "Should NOT misfire QQ while debouncing"
        r_qq2 = spec.feed_chunk("音乐，放稻香", finished=False)
        assert r_qq2["action"] == "triggered" and r_qq2["canonical_target"] == "qqmusic", r_qq2
        assert len(mock_exec.open_app_calls) == 2 and "音乐" in mock_exec.open_app_calls[-1]

        # Truncated non-complete prefixes never fire
        spec.reset_turn()
        for partial in ("打开谷", "打开谷歌浏览", "打开 github.co", "打开QQ音"):
            r_trunc = spec.feed_partial(partial, finished=False, new_turn=True)
            assert r_trunc["action"] == "ignored", (partial, r_trunc)
        time.sleep(0.22)
        assert len(mock_exec.open_app_calls) == 2 and len(mock_exec.open_url_calls) == 0

        # 1c) Debounce stability trigger (220ms/140ms stable without trailing boundary word)
        spec.reset_turn()
        r_deb = spec.feed_partial("打开记事本", finished=False, new_turn=True)
        assert r_deb["action"] == "debouncing", r_deb
        _wait_until(lambda: len(mock_exec.open_app_calls) == 3, timeout_s=2.0, msg="Debounce should fire open_app(记事本)")
        assert mock_exec.open_app_calls[-1] == "记事本"

        # 1d) Map apps & VS Code & Obsidian
        for phrase, expected_canon in (
            ("打开高德地图查路线", "amap"),
            ("打开百度地图找附近牛排", "baidumap"),
            ("打开VS Code去改代码", "vscode"),
            ("打开Obsidian里我的笔记", "obsidian"),
        ):
            r_app = spec.feed_partial(phrase, finished=False, new_turn=True)
            assert r_app["action"] == "triggered" and r_app["canonical_target"] == expected_canon, (phrase, r_app)

        # 1e) Safe direct domain open & dangerous URL scheme rejection
        r_url = spec.feed_partial("打开 github.com，看下项目", finished=False, new_turn=True)
        assert r_url["action"] == "triggered" and r_url["action_type"] == "open_url", r_url
        assert mock_exec.open_url_calls[-1] == "https://github.com", mock_exec.open_url_calls
        r_url2 = spec.feed_partial("打开 bilibili.com 搜一下", finished=False, new_turn=True)
        assert r_url2["action"] == "triggered" and r_url2["action_type"] == "open_url", r_url2
        assert mock_exec.open_url_calls[-1] == "https://bilibili.com"

        for bad_url in ("打开 javascript:alert(1)，运行", "打开 file:///C:/Windows/System32", "打开 data:text/html,hi"):
            r_bad = spec.feed_partial(bad_url, finished=False, new_turn=True)
            assert r_bad["action"] == "ignored" and r_bad["reason"] == "unsafe_url", (bad_url, r_bad)
        assert len(mock_exec.open_url_calls) == 2

        # 1f) Focus explicit single window vs multi-window disambiguation silent skip
        r_foc = spec.feed_partial("切到微信，看看消息", finished=False, new_turn=True)
        assert r_foc["action"] == "triggered" and r_foc["action_type"] == "focus_window", r_foc
        assert len(mock_exec.focus_window_calls) == 1 and mock_exec.focus_window_calls[0][0] == 1001

        # Add a second Chrome window -> "切到Chrome" must silently skip (NO disambiguation popup!)
        mock_exec.windows.append(
            {
                "hwnd": 1003,
                "title": "Google Chrome - GitHub",
                "process_name": "chrome.exe",
                "class_name": "Chrome_WidgetWin_1",
                "minimized": False,
                "rect": (120, 80, 1400, 880),
            }
        )
        # Use a fresh SpeculativeEarlyActManager (so chrome isn't in 10s dedupe from 1a)
        spec2 = SpeculativeEarlyActManager(
            desktop_actions=dc_mgr,
            config_path=spec_path,
            debounce_ms=100,
            dedupe_window_s=10.0,
            is_gemini_live_active=lambda: True,
            sync_exec=True,
        )
        foc_before = len(mock_exec.focus_window_calls)
        spec2.feed_partial("切到Chrome，查资料", finished=False, new_turn=True)
        assert len(mock_exec.focus_window_calls) == foc_before, "Ambiguous multi-window focus must silently skip!"
        assert spec2.snapshot()["speculative_skipped_ambiguous"] == 1
        assert dc_mgr.snapshot()["pending_window_selection_count"] == 0, "Must NOT trigger disambiguation card!"
        spec2.close()

        # 1g) Negation suppression (single chunk + incremental + mid-debounce cancellation)
        open_before = len(mock_exec.open_app_calls)
        foc_before = len(mock_exec.focus_window_calls)
        neg_before = spec.snapshot()["speculative_blocked_negation"]
        for neg_phrase in (
            "不要打开谷歌浏览器",
            "先别开微信",
            "别切到QQ音乐",
            "取消打开计算器",
            "不是打开Chrome",
        ):
            rn = spec.feed_partial(neg_phrase, finished=False, new_turn=True)
            assert rn["action"] == "blocked_negation", (neg_phrase, rn)
        assert spec.snapshot()["speculative_blocked_negation"] == neg_before + 5
        assert len(mock_exec.open_app_calls) == open_before
        assert len(mock_exec.focus_window_calls) == foc_before

        # Mid-debounce negation cancels pending timer
        spec.reset_turn()
        r_d1 = spec.feed_chunk("打开计算器", finished=False)
        assert r_d1["action"] == "debouncing"
        r_d2 = spec.feed_chunk("算了先别开", finished=False)
        assert r_d2["action"] == "blocked_negation"
        time.sleep(0.22)
        assert len(mock_exec.open_app_calls) == open_before

        # 1h) Irreversible actions NEVER speculated
        for irrev in (
            "关闭微信",
            "关掉谷歌浏览器",
            "删除文件",
            "清空回收站",
            "发给张三说明天见",
            "给老板发微信",
            "付款确认下单",
            "点击发送按钮",
            "输入密码123456",
            "打开powershell",
            "打开cmd",
        ):
            ri = spec.feed_partial(irrev, finished=True, new_turn=True)
            assert ri["action"] in ("ignored", "blocked_negation"), (irrev, ri)
        assert len(mock_exec.open_app_calls) == open_before
        assert len(mock_exec.close_calls) == 0
        assert len(mock_exec.type_calls) == 0
        assert len(mock_exec.click_calls) == 0

        # 1i) Master switch, desktop_control_enabled, emergency_stop, human takeover, non-Live mode
        spec.set_enabled(False)
        assert spec_path.is_file(), "Must persist independently to speculative-early-act.json"
        assert json.loads(spec_path.read_text(encoding="utf-8"))["speculative_early_act_enabled"] is False
        assert _sha256_file(dc_path) == dc_hash_before, "desktop-control.json MUST NOT be touched!"
        r_off = spec.feed_partial("打开计算器，算一下", finished=False, new_turn=True)
        assert r_off["action"] == "blocked" and r_off["reason"] == "speculative_disabled"
        spec.set_enabled(True)
        assert _sha256_file(dc_path) == dc_hash_before, "desktop-control.json MUST STILL be untouched!"

        live_active[0] = False
        r_nl = spec.feed_partial("打开计算器，算一下", finished=False, new_turn=True)
        assert r_nl["action"] == "blocked" and r_nl["reason"] == "not_gemini_live"
        live_active[0] = True

        human_takeover[0] = True
        r_ht = spec.feed_partial("打开计算器，算一下", finished=False, new_turn=True)
        assert r_ht["action"] == "blocked" and r_ht["reason"] == "human_takeover"
        human_takeover[0] = False

        # Emergency stop cancels pending debounce and blocks
        r_es1 = spec.feed_partial("打开计算器", finished=False, new_turn=True)
        assert r_es1["action"] == "debouncing"
        spec.emergency_stop(reason="test_esc")
        time.sleep(0.22)
        assert len(mock_exec.open_app_calls) == open_before
        r_es2 = spec.feed_partial("打开计算器，算一下", finished=False, new_turn=True)
        assert r_es2["action"] == "blocked" and r_es2["reason"] == "emergency_stopped"
        spec.clear_emergency_stop()

        spec.close()
    print("    PASSED: core speculative early-act unit suite.")


def test_gui_agent_seamless_handoff() -> None:
    print("[2/4] Testing GuiAgentManager seamless handoff (Round-1 visual context + fast_path dedupe reuse)...")
    mock_exec = _MockDesktopExecutorV48()
    dc_mgr = DesktopActionManager(config_path=None, executor=mock_exec)
    sv_mgr = ScreenVisionManager(
        config_path=None,
        grabber=_MockScreenGrabberV48(),
        window_provider=lambda: mock_exec.list_windows(""),
    )
    ov_mgr = ScreenOverlayManager(backend=MockOverlayBackend())
    spec = SpeculativeEarlyActManager(
        desktop_actions=dc_mgr,
        config_path=None,
        debounce_ms=100,
        dedupe_window_s=10.0,
        is_gemini_live_active=lambda: True,
        sync_exec=True,
    )

    captured_prompts: List[Tuple[str, Dict[str, Any]]] = []

    def _mock_vision_caller(*args: Any, **kwargs: Any) -> Dict[str, Any]:
        prompt_text = str(kwargs.get("prompt_text") or (args[2] if len(args) > 2 else ""))
        meta = dict(kwargs.get("meta") or (args[4] if len(args) > 4 else {}))
        captured_prompts.append((prompt_text, meta))
        return {
            "status": "done",
            "thought": "Chrome 已提前拉起，直接完成后续搜索西湖牛排并点击第三个结果。",
            "steps": [],
            "message": "已直接利用提前打开的 Chrome 完成搜索西湖牛排并点开第三个结果。",
        }

    ga = GuiAgentManager(
        desktop_actions=dc_mgr,
        screen_vision=sv_mgr,
        screen_overlay=ov_mgr,
        config_path=None,
        vision_caller=_mock_vision_caller,
        allow_external=False,
        speculative_early_act=spec,
    )

    # Half-sentence opens Chrome early
    r_spec = spec.feed_partial("打开谷歌浏览器帮我搜西湖牛排", finished=False, new_turn=True)
    assert r_spec["action"] == "triggered" and r_spec["canonical_target"] == "chrome"
    assert len(mock_exec.open_app_calls) == 1

    # 2a) Single-step fast_path duplicate "打开谷歌浏览器" -> reused & skipped!
    res_fp = ga.run_goal("打开谷歌浏览器")
    assert res_fp["ok"] is True and res_fp["fast_path"] is True and res_fp.get("reused_speculative") is True, res_fp
    assert len(mock_exec.open_app_calls) == 1, "Fast path MUST reuse speculative open_app without re-opening!"
    assert spec.snapshot()["speculative_skipped_dedupe"] >= 1
    assert spec.snapshot()["speculative_reused_by_gui_agent"] == 1

    # 2b) Full multi-step visual goal arrives -> Round 1 prompt includes speculative context!
    res_vis = ga.run_goal("打开谷歌浏览器帮我搜西湖牛排然后打开它选择第三个", app_hint="Chrome")
    assert res_vis["ok"] is True and res_vis["rounds"] == 1, res_vis
    assert len(captured_prompts) == 1
    p_text, p_meta = captured_prompts[0]
    assert "前置起手抢跑已完成" in p_text and "无需重复打开" in p_text, p_text
    assert "chrome" in p_text.lower(), p_text
    assert p_meta.get("speculative_context_injected") is True, p_meta
    assert len(p_meta.get("recent_speculative_actions") or []) >= 1, p_meta
    assert len(mock_exec.open_app_calls) == 1, "Still only 1 open_app total across speculative + full goal!"

    spec.close()
    print("    PASSED: GuiAgentManager seamless handoff verified.")


def test_loopback_live_and_headless_edge_ui() -> None:
    print("[3/4] Testing loopback Gemini Live streaming -> speculative early-act -> operate_desktop + Headless Edge Dark/Light UI...")
    with tempfile.TemporaryDirectory(prefix="parasite_v48_e2e_") as tmp:
        tmp_dir = Path(tmp)
        presets_path = tmp_dir / "presets.json"
        presets_path.write_text(
            json.dumps(
                {
                    "active_id": "p1",
                    "presets": [
                        {
                            "id": "p1",
                            "name": "测试音色",
                            "voice_id": "orca_clear_female",
                            "instruction": "Speak clearly.",
                            "cfg_scale": 1.0,
                            "seed": 42,
                            "temperature": 0,
                            "top_k": 0,
                            "top_p": 0,
                            "repetition_penalty": 0,
                            "split_chars": 600,
                            "max_new_tokens": 0,
                            "sample_text": "你好。",
                        }
                    ],
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        dc_path = tmp_dir / "desktop-control.json"
        dc_path.write_text(
            json.dumps(
                {
                    "version": 46,
                    "desktop_control_enabled": True,
                    "confirm_high_risk": True,
                    "gui_agent": {
                        "provider": "openai_compat",
                        "openai_base_url": "http://127.0.0.1:3425/v1",
                        "openai_model": "cpa/gpt-6.1-terra",
                    },
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        dc_hash_before = _sha256_file(dc_path)
        spec_path = tmp_dir / "speculative-early-act.json"

        breeze_srv, breeze_url = _start_mock_breeze()
        live_srv = _MockGeminiLiveV48Server()
        live_srv.start()

        mock_exec = _MockDesktopExecutorV48()
        vision_prompts: List[Tuple[str, Dict[str, Any]]] = []

        def _mock_vision_caller(*args: Any, **kwargs: Any) -> Dict[str, Any]:
            prompt_text = str(kwargs.get("prompt_text") or (args[2] if len(args) > 2 else ""))
            meta = dict(kwargs.get("meta") or (args[4] if len(args) > 4 else {}))
            vision_prompts.append((prompt_text, meta))
            return {
                "status": "done",
                "thought": "Chrome 已提前拉起，直接搜索西湖牛排并打开第三个结果。",
                "steps": [],
                "message": "已搜索西湖牛排并打开第三个结果。",
            }

        server = CompanionServer(
            project_dir=PROJECT_DIR,
            host="127.0.0.1",
            port=0,
            enable_test_hooks=True,
            skip_asr_warm=True,
            skip_smart_turn_warm=True,
            fake_mic=True,
            breeze_base_url=breeze_url,
            presets_path=presets_path,
            voice_engine_config_path=tmp_dir / "voice-engine.json",
            desktop_control_config_path=dc_path,
            speculative_early_act_config_path=spec_path,
            speculative_debounce_ms=120,
            desktop_executor=mock_exec,
            screen_grabber=_MockScreenGrabberV48(),
            screen_window_provider=lambda: mock_exec.list_windows(""),
            screen_overlay_backend=MockOverlayBackend(),
            gui_vision_caller=_mock_vision_caller,
            user_habits_config_path=tmp_dir / "user-habits.json",
        )

        srv_loop = asyncio.new_event_loop()
        srv_ready = threading.Event()
        srv_stop = threading.Event()

        def _run_srv() -> None:
            asyncio.set_event_loop(srv_loop)

            async def _main() -> None:
                runner = await server.start()
                srv_ready.set()
                while not srv_stop.is_set():
                    await asyncio.sleep(0.05)
                await server.close_clients()
                server.bridge.shutdown()
                await runner.cleanup()

            srv_loop.run_until_complete(_main())
            srv_loop.close()

        srv_thread = threading.Thread(target=_run_srv, daemon=True, name="test-v48-srv")
        srv_thread.start()
        assert srv_ready.wait(timeout=10.0), "CompanionServer failed to start"
        base_url = f"http://127.0.0.1:{server.actual_port}"

        try:
            # 3a) Verify /api/status backend_version == 48 & speculative_early_act exposed
            code, st0 = _http_json(f"{base_url}/api/status")
            assert code == 200 and st0["backend_version"] == 48, st0
            assert st0["speculative_early_act"]["enabled"] is True, st0["speculative_early_act"]
            assert st0["desktop_control"]["speculative_early_act"]["enabled"] is True
            assert st0["desktop_control"]["speculative_early_act_enabled"] is True
            assert st0["desktop_control"]["gui_agent"]["openai_base_url"] == "http://127.0.0.1:3425/v1"
            assert st0["desktop_control"]["gui_agent"]["openai_model"] == "cpa/gpt-6.1-terra"

            # 3b) Switch to Gemini Live & connect to mock loopback server
            code, ve = _http_json(
                f"{base_url}/api/voice_engine",
                method="POST",
                body={
                    "voice_engine_mode": "gemini_live",
                    "ws_url": live_srv.ws_url,
                    "api_key": "fake-loopback-key-v48",
                    "auto_connect": True,
                },
            )
            assert code == 200 and ve.get("ok"), ve
            _wait_until(lambda: live_srv.ws is not None, timeout_s=5.0, msg="Live client did not connect")

            # 3c) Launch Headless Edge to verify live WebSocket event + Dark/Light Tab 2 UI!
            console_errors: List[str] = []
            page_errors: List[str] = []

            with sync_playwright() as p:
                browser = p.chromium.launch(channel="msedge", headless=True)
                context = browser.new_context(viewport={"width": 1180, "height": 720})
                page = context.new_page()
                page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
                page.on("pageerror", lambda err: page_errors.append(str(err)))

                page.goto(base_url, wait_until="domcontentloaded")
                page.wait_for_selector("#btn-presets", timeout=8000)

                # Open settings drawer -> Tab 2 ("对话与后端")
                page.click("#btn-presets")
                page.wait_for_selector("#presets-drawer:not([hidden])", timeout=5000)
                page.click('.d-tab[data-tab="chat"]')
                page.wait_for_selector("#drw-chk-speculative-early-act", timeout=5000)

                # Verify default checked & 0 hits
                assert page.is_checked("#drw-chk-speculative-early-act") is True
                assert "0" in (page.text_content("#drw-speculative-hits-badge") or "")

                # Stream half-sentence chunks via Gemini Live inputTranscription!
                live_srv.push_json({"serverContent": {"inputTranscription": {"text": "打开谷歌浏览器"}}})
                time.sleep(0.03)
                live_srv.push_json({"serverContent": {"inputTranscription": {"text": "帮我搜西湖牛排"}}})

                # Speculative open_app("chrome") fires mid-sentence BEFORE sentence finishes!
                _wait_until(lambda: len(mock_exec.open_app_calls) == 1, timeout_s=4.0, msg="Speculative open_app did not fire mid-sentence!")
                live_srv.push_json({"serverContent": {"inputTranscription": {"text": "然后打开它选择第三个", "finished": True}}})
                time.sleep(0.12)
                assert len(mock_exec.open_app_calls) == 1, "Same-turn duplicate must not re-open Chrome!"

                # Verify frontend live badge & status bar updated via WS speculative_early_act_event!
                _wait_until(
                    lambda: "1" in (page.text_content("#drw-speculative-hits-badge") or ""),
                    timeout_s=4.0,
                    msg="UI hit count badge did not update to 1",
                )
                status_bar_txt = page.text_content("#desktop-action-status-text") or ""
                status_detail_txt = page.text_content("#status-detail") or ""
                assert ("已提前拉起" in status_bar_txt) or ("已提前拉起" in status_detail_txt), (
                    status_bar_txt,
                    status_detail_txt,
                )

                # Now mock Gemini Live sends the full operate_desktop toolCall -> verify seamless handoff!
                live_srv.push_json(
                    {
                        "toolCall": {
                            "functionCalls": [
                                {
                                    "id": "call-v48-1",
                                    "name": "operate_desktop",
                                    "args": {
                                        "goal": "打开谷歌浏览器帮我搜西湖牛排然后打开它选择第三个",
                                        "app_hint": "Chrome",
                                    },
                                }
                            ]
                        }
                    }
                )
                _wait_until(lambda: len(live_srv.tool_responses) >= 1, timeout_s=6.0, msg="operate_desktop WHEN_IDLE response not received")
                assert len(vision_prompts) == 1
                assert "前置起手抢跑已完成" in vision_prompts[0][0], vision_prompts[0][0]
                assert vision_prompts[0][1].get("speculative_context_injected") is True
                assert len(mock_exec.open_app_calls) == 1, "Total open_app calls must remain 1!"

                # Toggle speculative switch OFF via UI checkbox -> verify independent persistence & desktop-control.json untouched!
                page.click('label[title="边说边抢跑预执行开关"]')
                _wait_until(
                    lambda: page.is_checked("#drw-chk-speculative-early-act") is False,
                    timeout_s=4.0,
                    msg="Checkbox did not toggle off",
                )
                _wait_until(
                    lambda: spec_path.is_file()
                    and json.loads(spec_path.read_text(encoding="utf-8")).get("speculative_early_act_enabled") is False,
                    timeout_s=4.0,
                    msg="speculative-early-act.json did not persist false",
                )
                assert _sha256_file(dc_path) == dc_hash_before, "desktop-control.json MUST NOT be modified by speculative toggle!"

                # Verify /api/desktop_control GET reflects false & hits=1
                code, dc_snap = _http_json(f"{base_url}/api/desktop_control")
                assert code == 200 and dc_snap["speculative_early_act_enabled"] is False
                assert dc_snap["speculative_early_act"]["speculative_hits"] == 1
                assert "已关闭" in (page.text_content("#drw-speculative-hits-badge") or "")

                # Toggle back ON
                page.click('label[title="边说边抢跑预执行开关"]')
                _wait_until(
                    lambda: page.is_checked("#drw-chk-speculative-early-act") is True,
                    timeout_s=4.0,
                    msg="Checkbox did not toggle back on",
                )
                _wait_until(
                    lambda: json.loads(spec_path.read_text(encoding="utf-8")).get("speculative_early_act_enabled") is True,
                    timeout_s=4.0,
                    msg="speculative-early-act.json did not persist true",
                )
                assert _sha256_file(dc_path) == dc_hash_before, "desktop-control.json MUST STILL be untouched!"

                # Verify Dark & Light theme rendering of Tab 2 speculative row
                for theme in ("dark", "light"):
                    page.evaluate(f"document.documentElement.dataset.theme = '{theme}';")
                    page.wait_for_timeout(80)
                    row_vis = page.is_visible("#drw-speculative-row")
                    badge_vis = page.is_visible("#drw-speculative-hits-badge")
                    assert row_vis and badge_vis, f"Speculative row/badge not visible in {theme} theme"
                    box = page.locator("#drw-speculative-row").bounding_box()
                    assert box is not None and box["width"] > 180 and box["height"] >= 36, (theme, box)

                browser.close()

            assert not console_errors, f"Console errors: {console_errors}"
            assert not page_errors, f"Page errors: {page_errors}"
        finally:
            srv_stop.set()
            srv_thread.join(timeout=6.0)
            live_srv.stop()
            breeze_srv.shutdown()
            breeze_srv.server_close()
    print("    PASSED: Loopback Gemini Live + Headless Edge Dark/Light UI verified (0 console errors).")


def main() -> None:
    set_winmm_blocked(True)
    test_unit_speculative_early_act_core()
    test_gui_agent_seamless_handoff()
    test_loopback_live_and_headless_edge_ui()
    print("[4/4] Verifying zero WinMM calls...")
    winmm_counts = get_winmm_call_counts()
    assert sum(winmm_counts.values()) == 0, f"Unexpected WinMM calls: {winmm_counts}"
    print(
        "\nALL v48 TESTS PASSED: backend_version=48, zero-model-cost Speculative Early-Act "
        "(half-sentence streaming, 220ms debounce, negation block, irreversible guard, disambig skip, "
        "10s dedupe, gui_agent seamless handoff, independent persistence, Dark/Light UI, 0 WinMM, 0 console errors)!"
    )


if __name__ == "__main__":
    main()
