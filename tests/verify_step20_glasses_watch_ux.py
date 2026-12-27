"""Isolated Playwright E2E + Visual Pixel-Diff regression suite for parasite v35 (backend_version=35):
- Minimalist Glasses Layer & Spring Physics on Round Face Avatar (Main Stage 1180x720 + 62px Mini Orb)
- Dark Theme (white face + pure-black glasses) & Light Theme (black face + pure-white glasses) auto-inversion
- Continuous Watch put-on (spring micro-overshoot + focus blink + sheen) / take-off (gentle lift + fade)
- On-demand single-shot `look_at_screen` & manual `capture_once` ~1.3s quick-peek animation
- Disconnected dizzy `error` state auto-fade (never obscures spiral eyes)
- Live disconnect & switch-to-local auto-take-off + page reload initial state sync
- Mini Orb right-click context menu dynamic watch toggle & one-shot `看一眼屏幕` action

STRICT ISOLATION:
- MockScreenEnvironment + NullBlockedDesktopExecutor + MockGeminiLive + StubBreeze + fake_mic=True
- 0 WinMM calls, 0 real screenshots, 0 real sends, 0 console/page errors, 0 disk image dumps.
"""

from __future__ import annotations

import asyncio
import base64
import http.server
import io
import json
import os
from pathlib import Path
import socketserver
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
import urllib.request

sys.dont_write_bytecode = True

PROJECT_DIR = Path(__file__).resolve().parent.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from aiohttp import WSMsgType, web  # noqa: E402
import numpy as np  # noqa: E402
from PIL import Image, ImageDraw  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402

from desktop_actions import NullBlockedDesktopExecutor  # noqa: E402
from frameless_host import (  # noqa: E402
    MINI_ORB_EXPANDED_V_HEIGHT_DIP,
    MINI_ORB_EXPANDED_V_WIDTH_DIP,
    MINI_ORB_HEIGHT_DIP,
    MINI_ORB_WIDTH_DIP,
)
from server import CompanionServer  # noqa: E402


SCREENSHOT_DIR = Path(tempfile.gettempdir()) / "parasite-v35-glasses-verify"


def _make_synthetic_image(color: Tuple[int, int, int], size: Tuple[int, int] = (1280, 720), stripe: bool = False) -> Image.Image:
    img = Image.new("RGB", size, color)
    draw = ImageDraw.Draw(img)
    if stripe:
        draw.rectangle([60, 80, size[0] - 60, size[1] // 2], fill=(235, 240, 248))
        draw.rectangle([120, 160, size[0] - 120, 280], fill=(42, 180, 152))
    else:
        draw.rectangle([80, 80, 420, 260], fill=(255 - color[0], 255 - color[1], 255 - color[2]))
    return img


class _MockScreenEnvironment:
    def __init__(self, *, self_pid: int = 89035, self_hwnd: int = 60001) -> None:
        self.lock = threading.Lock()
        self.self_pid = self_pid
        self.self_hwnd = self_hwnd
        self.grab_calls: List[Dict[str, Any]] = []
        self.current_image: Image.Image = _make_synthetic_image((28, 42, 68), stripe=False)
        self.windows: List[Dict[str, Any]] = [
            {
                "hwnd": self_hwnd,
                "title": "parasite",
                "class_name": "ParasiteFramelessHost",
                "process_name": "pythonw.exe",
                "pid": self_pid,
                "rect": (260, 140, 1440, 860),
                "visible": True,
                "minimized": False,
                "cloaked": False,
            },
            {
                "hwnd": 60002,
                "title": "sphere.js - Visual Studio Code",
                "class_name": "Chrome_WidgetWin_1",
                "process_name": "Code.exe",
                "pid": 20035,
                "rect": (100, 80, 1680, 980),
                "visible": True,
                "minimized": False,
                "cloaked": False,
            },
        ]

    def set_scene(self, color: Tuple[int, int, int], *, stripe: bool = False) -> None:
        with self.lock:
            self.current_image = _make_synthetic_image(color, stripe=stripe)

    def get_windows(self) -> List[Dict[str, Any]]:
        with self.lock:
            return [dict(w) for w in self.windows]

    def grab(self, bbox: Optional[Tuple[int, int, int, int]] = None, *, all_screens: bool = True) -> Image.Image:
        with self.lock:
            self.grab_calls.append({"bbox": bbox, "all_screens": all_screens, "ts": time.monotonic()})
            img = self.current_image.copy()
        if bbox is not None:
            w = max(64, int(bbox[2] - bbox[0]))
            h = max(64, int(bbox[3] - bbox[1]))
            img = img.resize((w, h))
        return img


class _StubBreezeHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def do_GET(self) -> None:
        if self.path == "/health":
            body = json.dumps({"status": "ok", "sample_rate": 24000}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/v1/voices":
            body = json.dumps(
                {"voices": [{"voice_id": "v35-locked-voice", "name": "v35测试音色", "duration_sec": 3.5}]}
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()


class _MockGeminiLiveV35Server:
    def __init__(self) -> None:
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.thread: Optional[threading.Thread] = None
        self.port: int = 0
        self.ready_evt = threading.Event()
        self.stop_evt: Optional[asyncio.Event] = None
        self.active_ws: Optional[web.WebSocketResponse] = None
        self.video_frames: List[Dict[str, Any]] = []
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
                            await ws.send_str(json.dumps({"setupComplete": {}}))
                        elif "realtimeInput" in data and isinstance(data["realtimeInput"].get("video"), dict):
                            vid = data["realtimeInput"]["video"]
                            raw_bytes = base64.b64decode(vid.get("data", "")) if vid.get("data") else b""
                            with self.lock:
                                self.video_frames.append({"mimeType": vid.get("mimeType"), "bytes": len(raw_bytes)})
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

        self.thread = threading.Thread(target=_runner, name="v35-mock-gemini-live", daemon=True)
        self.thread.start()
        assert self.ready_evt.wait(timeout=8.0), "Mock Gemini Live v35 server failed to start"

    def push_json(self, payload: Dict[str, Any]) -> None:
        assert self.loop is not None
        raw = json.dumps(payload, ensure_ascii=False)

        async def _send() -> None:
            ws = self.active_ws
            if ws is not None and not ws.closed:
                await ws.send_str(raw)

        asyncio.run_coroutine_threadsafe(_send(), self.loop).result(timeout=5.0)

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


def _wait_until(predicate: Callable[[], bool], *, timeout_s: float = 8.0, interval_s: float = 0.03, msg: str = "timeout") -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(interval_s)
    raise AssertionError(msg)


def _wait_fn(page: Any, expr: str, *, timeout: int = 4000, label: str = "") -> None:
    try:
        page.wait_for_function(expr, timeout=timeout)
    except Exception as exc:
        snap = page.evaluate(
            """() => {
                const s = window.__ORCA_VOICE_DEBUG__?.getSnapshot?.() || {};
                return {
                    state: s.state,
                    glasses: s.glasses,
                    screenVision: s.screenVision,
                    voiceEngineMode: s.voiceEngineMode,
                    geminiLiveConnected: s.geminiLive?.connected,
                    datasetGlasses: document.documentElement.dataset.glassesWatching,
                    datasetWatch: document.documentElement.dataset.screenWatch,
                };
            }"""
        )
        raise AssertionError(f"wait_for_function failed [{label}]: {exc}\nsnap={json.dumps(snap, ensure_ascii=False)}") from exc


def _capture_canvas_rgba(page: Any) -> np.ndarray:
    data_url: str = page.evaluate("() => document.getElementById('orb-canvas').toDataURL('image/png')")
    assert data_url.startswith("data:image/png;base64,")
    raw = base64.b64decode(data_url.split(",", 1)[1])
    img = Image.open(io.BytesIO(raw)).convert("RGBA")
    return np.asarray(img, dtype=np.int16)


def _analyze_glasses_band(off_arr: np.ndarray, on_arr: np.ndarray) -> Dict[str, float]:
    """Compare central face band around eyes/nose-bridge/frames between glasses-off and glasses-on renders."""
    assert off_arr.shape == on_arr.shape, (off_arr.shape, on_arr.shape)
    h, w, _ = off_arr.shape
    y0, y1 = int(h * 0.25), int(h * 0.72)
    x0, x1 = int(w * 0.20), int(w * 0.80)
    a = off_arr[y0:y1, x0:x1, :3]
    b = on_arr[y0:y1, x0:x1, :3]
    diff = np.abs(b - a).mean(axis=2)
    changed_ratio = float((diff > 18).mean())
    lum_a = a.mean(axis=2)
    lum_b = b.mean(axis=2)
    darkened_ratio = float(((lum_a - lum_b) > 28).mean())
    brightened_ratio = float(((lum_b - lum_a) > 28).mean())
    return {
        "changed_ratio": changed_ratio,
        "darkened_ratio": darkened_ratio,
        "brightened_ratio": brightened_ratio,
        "max_diff": float(diff.max()),
    }


def run_e2e_test() -> None:
    print("[1/4] Starting isolated CompanionServer v35 + MockScreenEnvironment + MockGeminiLive...")
    SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
    console_errors: List[str] = []
    page_errors: List[str] = []

    breeze_srv = socketserver.TCPServer(("127.0.0.1", 0), _StubBreezeHandler)
    breeze_port = breeze_srv.server_address[1]
    threading.Thread(target=breeze_srv.serve_forever, daemon=True).start()

    mock_live = _MockGeminiLiveV35Server()
    mock_live.start()

    with tempfile.TemporaryDirectory(prefix="parasite-v35-e2e-") as td:
        td_path = Path(td)
        presets_path = td_path / "presets.json"
        presets_path.write_text(
            json.dumps(
                {
                    "active_id": "v35-test",
                    "presets": [
                        {
                            "id": "v35-test",
                            "name": "v35测试音色",
                            "voice_id": "v35-locked-voice",
                            "instruction": "Speak naturally.",
                            "cfg_scale": 1.0,
                            "seed": 42,
                        }
                    ],
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        mock_env = _MockScreenEnvironment()

        def _fake_orca_cli(args: List[str], timeout_s: float = 10.0) -> Dict[str, Any]:
            if args[:2] == ["bot", "list"]:
                return {"bots": [{"id": "bot-parasite-mock", "name": "parasite", "agent": "antigravity", "paused": False}]}
            if args[:2] == ["agent", "list"]:
                return {"agents": []}
            return {}

        ready_evt = threading.Event()
        stop_loop_evt = threading.Event()
        companion_srv: Optional[CompanionServer] = None

        def _server_thread_fn() -> None:
            nonlocal companion_srv
            srv_loop = asyncio.new_event_loop()
            asyncio.set_event_loop(srv_loop)

            async def _run() -> None:
                nonlocal companion_srv
                companion_srv = CompanionServer(
                    project_dir=PROJECT_DIR,
                    host="127.0.0.1",
                    port=0,
                    enable_test_hooks=True,
                    skip_asr_warm=True,
                    skip_smart_turn_warm=True,
                    fake_mic=True,
                    breeze_base_url=f"http://127.0.0.1:{breeze_port}",
                    presets_path=presets_path,
                    policy_path=td_path / "policy.json",
                    chat_config_path=td_path / "chat-backend.json",
                    orca_target_config_path=td_path / "orca-target.json",
                    orca_target_cli_runner=_fake_orca_cli,
                    auto_discover_orca_targets=True,
                    async_prefetch_orca_targets=False,
                    allow_filler_warm=False,
                    filler_cache_dir=td_path / "filler-cache",
                    filler_config_path=td_path / "filler-config.json",
                    vad_config_path=td_path / "vad.json",
                    hotwords_config_path=td_path / "hotwords.json",
                    dual_brain_config_path=td_path / "dual-brain.json",
                    voice_engine_config_path=td_path / "voice-engine.json",
                    desktop_control_config_path=td_path / "desktop-control.json",
                    desktop_executor=NullBlockedDesktopExecutor(),
                    screen_vision_config_path=td_path / "screen-vision.json",
                    screen_grabber=mock_env.grab,
                    screen_window_provider=mock_env.get_windows,
                    focus_prefs_path=td_path / "focus.json",
                )
                companion_srv.bridge.screen_vision._self_pid = mock_env.self_pid
                runner = await companion_srv.start()
                ready_evt.set()
                while not stop_loop_evt.is_set():
                    await asyncio.sleep(0.05)
                companion_srv.bridge.shutdown()
                await runner.cleanup()

            srv_loop.run_until_complete(_run())
            srv_loop.close()

        srv_thread = threading.Thread(target=_server_thread_fn, name="v35-e2e-srv", daemon=True)
        srv_thread.start()
        assert ready_evt.wait(timeout=10.0), "CompanionServer v35 failed to start"
        assert companion_srv is not None
        base_url = f"http://127.0.0.1:{companion_srv.actual_port}"

        try:
            # 1. Verify backend_version>=35
            st0 = _api_get(base_url, "/api/status")
            assert st0["backend_version"] >= 35, st0
            assert st0["three_tier_architecture"]["version"] >= 35, st0

            # Connect Gemini Live (mock loopback)
            res_live = _api_post(
                base_url,
                "/api/voice_engine",
                {"voice_engine_mode": "gemini_live", "ws_url": mock_live.ws_url, "auto_connect": True},
            )
            assert res_live["ok"] is True and res_live["gemini_live"]["connected"] is True, res_live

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
                page.wait_for_function("() => (window.__ORCA_VOICE_DEBUG__?.getSnapshot().backendVersion || 0) >= 35")
                page.evaluate("() => { window.__ORCA_VOICE_DEBUG__.setOrbMode('face'); window.__ORCA_VOICE_DEBUG__.setTheme('dark'); }")
                page.wait_for_timeout(200)

                print("[2/4] Verifying Main Stage (1180x720) Dark & Light glasses render, spring settle, quick peek & error fade...")
                g_off = page.evaluate("() => window.__ORCA_VOICE_DEBUG__.getGlassesState()")
                assert g_off["mode"] == "off" and g_off["active"] is False and g_off["alpha"] == 0, g_off
                main_dark_off = _capture_canvas_rgba(page)
                page.screenshot(path=str(SCREENSHOT_DIR / "main_dark_glasses_off.png"))

                # Enable continuous watch -> spring drop + focus blink + dark black glasses on white face
                _api_post(base_url, "/api/screen_vision", {"continuous_watch_enabled": True, "watch_interval_s": 0.8})
                _wait_fn(
                    page,
                    "() => { const g = window.__ORCA_VOICE_DEBUG__.getGlassesState(); return g.mode === 'watching' && g.alpha >= 0.95 && Math.abs(g.offsetY) < 0.08; }",
                    timeout=4000,
                    label="main_dark_watch_on",
                )
                page.wait_for_timeout(160)
                g_on = page.evaluate("() => window.__ORCA_VOICE_DEBUG__.getGlassesState()")
                assert g_on["continuousWatch"] is True and g_on["focusBlinkCount"] >= 1, g_on
                main_dark_on = _capture_canvas_rgba(page)
                page.screenshot(path=str(SCREENSHOT_DIR / "main_dark_glasses_on.png"))
                dark_diff = _analyze_glasses_band(main_dark_off, main_dark_on)
                assert dark_diff["changed_ratio"] > 0.03 and dark_diff["darkened_ratio"] > 0.02, f"Dark glasses frame not clearly rendered: {dark_diff}"

                # Light theme auto-inversion: black face + crisp pure-white glasses
                page.evaluate("() => window.__ORCA_VOICE_DEBUG__.setTheme('light')")
                page.wait_for_function("() => document.documentElement.dataset.theme === 'light'")
                page.wait_for_timeout(180)
                main_light_on = _capture_canvas_rgba(page)
                page.screenshot(path=str(SCREENSHOT_DIR / "main_light_glasses_on.png"))

                # Disable continuous watch -> glasses gently lift and fade out
                _api_post(base_url, "/api/screen_vision", {"continuous_watch_enabled": False})
                page.wait_for_function(
                    "() => { const g = window.__ORCA_VOICE_DEBUG__.getGlassesState(); return g.mode === 'off' && g.alpha === 0; }",
                    timeout=4000,
                )
                page.wait_for_timeout(120)
                main_light_off = _capture_canvas_rgba(page)
                light_diff = _analyze_glasses_band(main_light_off, main_light_on)
                assert light_diff["changed_ratio"] > 0.03 and light_diff["brightened_ratio"] > 0.02, f"Light white-frame glasses not clearly inverted: {light_diff}"

                # Switch back to dark & test single-shot on-demand `look_at_screen` quick-peek (~1.3s put on then take off)
                page.evaluate("() => window.__ORCA_VOICE_DEBUG__.setTheme('dark')")
                page.wait_for_timeout(120)
                mock_env.set_scene((16, 130, 190), stripe=True)
                mock_live.push_json(
                    {
                        "toolCall": {
                            "functionCalls": [
                                {"id": "call-v35-peek-1", "name": "look_at_screen", "args": {"scope": "window", "focus": "报错"}}
                            ]
                        }
                    }
                )
                page.wait_for_function(
                    "() => { const g = window.__ORCA_VOICE_DEBUG__.getGlassesState(); return g.mode === 'peek' && g.alpha >= 0.72; }",
                    timeout=4000,
                )
                main_dark_peek = _capture_canvas_rgba(page)
                page.screenshot(path=str(SCREENSHOT_DIR / "main_dark_quick_peek.png"))
                peek_diff = _analyze_glasses_band(main_dark_off, main_dark_peek)
                assert peek_diff["changed_ratio"] > 0.025 and peek_diff["darkened_ratio"] > 0.015, f"Quick peek frame missing: {peek_diff}"

                # Quick peek must automatically lift & fade back to off after ~1.3s
                page.wait_for_function(
                    "() => { const g = window.__ORCA_VOICE_DEBUG__.getGlassesState(); return g.mode === 'off' && g.alpha === 0; }",
                    timeout=4000,
                )

                # Test Disconnected Dizzy Error state (`error`): glasses fade out & never obscure spiral eyes
                _api_post(base_url, "/api/screen_vision", {"continuous_watch_enabled": True})
                page.wait_for_function("() => window.__ORCA_VOICE_DEBUG__.getGlassesState().alpha >= 0.95", timeout=4000)
                _api_post(base_url, "/api/test/set_state", {"state": "error", "detail": "断联敲晕"})
                page.wait_for_function(
                    "() => { const g = window.__ORCA_VOICE_DEBUG__.getGlassesState(); return g.wantVisible === false && g.alpha <= 0.05; }",
                    timeout=4000,
                )
                page.screenshot(path=str(SCREENSHOT_DIR / "main_dark_error_dizzy_clear.png"))
                _api_post(base_url, "/api/test/set_state", {"state": "idle", "detail": "恢复空闲"})
                page.wait_for_function("() => window.__ORCA_VOICE_DEBUG__.getGlassesState().alpha >= 0.95", timeout=4000)

                # Test page initial reload sync while continuous watch is already active
                page.reload(wait_until="networkidle")
                page.wait_for_function(
                    "() => { const g = window.__ORCA_VOICE_DEBUG__?.getGlassesState?.(); return g && g.mode === 'watching' && g.alpha >= 0.95; }",
                    timeout=5000,
                )

                # Test v37 instant-glasses rule: glasses stay ON whenever continuous_watch_enabled=True
                # regardless of Gemini Live connection state or local mode, and lift off immediately when watch is disabled.
                print("[3/4] Verifying v37 instant continuous-watch glasses persistence across Live disconnect / local mode...")
                _api_post(base_url, "/api/gemini_live/disconnect", {})
                page.wait_for_timeout(180)
                g_disc = page.evaluate("() => window.__ORCA_VOICE_DEBUG__.getGlassesState()")
                assert g_disc["mode"] == "watching" and g_disc["alpha"] >= 0.95, g_disc
                _api_post(base_url, "/api/voice_engine", {"voice_engine_mode": "local_dual_brain"})
                page.wait_for_timeout(180)
                g_loc = page.evaluate("() => window.__ORCA_VOICE_DEBUG__.getGlassesState()")
                assert g_loc["mode"] == "watching" and g_loc["alpha"] >= 0.95, g_loc
                _api_post(base_url, "/api/screen_vision", {"continuous_watch_enabled": False})
                page.wait_for_function(
                    "() => { const g = window.__ORCA_VOICE_DEBUG__.getGlassesState(); return g.mode === 'off' && g.alpha === 0; }",
                    timeout=4000,
                )

                # Reconnect Gemini Live with continuous_watch OFF for 62px Mini Orb & Right-Click Menu verification
                print("[4/4] Verifying 62px Mini Orb (Dark + Light) & Right-Click Menu Watch/Look-Once actions...")
                _api_post(base_url, "/api/screen_vision", {"continuous_watch_enabled": False})
                _api_post(
                    base_url,
                    "/api/voice_engine",
                    {"voice_engine_mode": "gemini_live", "ws_url": mock_live.ws_url, "auto_connect": True},
                )
                page.click("#btn-mini-orb")
                page.wait_for_function("() => document.documentElement.dataset.layout === 'mini_orb'", timeout=4000)
                page.set_viewport_size({"width": MINI_ORB_WIDTH_DIP, "height": MINI_ORB_HEIGHT_DIP})
                page.wait_for_timeout(160)

                orb_dark_off = _capture_canvas_rgba(page)
                page.screenshot(path=str(SCREENSHOT_DIR / "orb_dark_glasses_off.png"), omit_background=True)

                # Open Mini Orb right-click menu in expanded viewport and verify both new items + layout fit
                page.set_viewport_size({"width": MINI_ORB_EXPANDED_V_WIDTH_DIP, "height": MINI_ORB_EXPANDED_V_HEIGHT_DIP})
                page.evaluate("() => window.__ORCA_LAYOUT_SHELL__.setOrbDockState({ dockEdge: '', bubbleDir: 'top', vAlign: 'center', expanded: true })")
                page.click("#orb-wrap", button="right")
                page.wait_for_selector("#mini-orb-menu", state="visible")

                menu_info = page.evaluate(
                    """() => {
                        const menu = document.getElementById('mini-orb-menu');
                        const mr = menu.getBoundingClientRect();
                        const watchEl = document.getElementById('orb-menu-screen-watch');
                        const watchLabel = document.getElementById('orb-menu-watch-label');
                        const lookEl = document.getElementById('orb-menu-look-once');
                        return {
                            watchText: watchLabel ? watchLabel.textContent.trim() : watchEl?.textContent.trim(),
                            lookText: lookEl ? lookEl.textContent.trim() : '',
                            menuRight: mr.right,
                            menuBottom: mr.bottom,
                            vw: window.innerWidth,
                            vh: window.innerHeight,
                            itemCount: menu.querySelectorAll('.mini-orb-menu-item').length,
                        };
                    }"""
                )
                assert menu_info["watchText"] == "开启持续盯屏（戴上眼镜）", menu_info
                assert "看一眼屏幕" in menu_info["lookText"], menu_info
                assert menu_info["menuRight"] <= menu_info["vw"] and menu_info["menuBottom"] <= menu_info["vh"], menu_info
                page.screenshot(path=str(SCREENSHOT_DIR / "orb_menu_watch_off.png"), omit_background=True)

                # Click "看一眼屏幕" from right-click menu -> sends 1 frame + triggers ~1.3s quick peek on 62px orb!
                frames_before_orb_look = len(mock_live.video_frames)
                mock_env.set_scene((180, 90, 40), stripe=True)
                page.click("#orb-menu-look-once")
                _wait_until(
                    lambda: len(mock_live.video_frames) >= frames_before_orb_look + 1,
                    msg="Mini Orb menu '看一眼屏幕' did not push frame",
                )
                page.wait_for_function(
                    "() => { const g = window.__ORCA_VOICE_DEBUG__.getGlassesState(); return g.mode === 'peek' && g.alpha >= 0.72; }",
                    timeout=4000,
                )
                page.set_viewport_size({"width": MINI_ORB_WIDTH_DIP, "height": MINI_ORB_HEIGHT_DIP})
                page.wait_for_timeout(60)
                orb_dark_peek = _capture_canvas_rgba(page)
                page.screenshot(path=str(SCREENSHOT_DIR / "orb_dark_quick_peek.png"), omit_background=True)
                orb_peek_diff = _analyze_glasses_band(orb_dark_off, orb_dark_peek)
                assert orb_peek_diff["changed_ratio"] > 0.025, f"62px Mini Orb quick peek did not render glasses: {orb_peek_diff}"

                # Wait for quick peek to finish and return to off
                page.wait_for_function(
                    "() => { const g = window.__ORCA_VOICE_DEBUG__.getGlassesState(); return g.mode === 'off' && g.alpha === 0; }",
                    timeout=4000,
                )

                # Right-click Mini Orb again -> click "开启持续盯屏（戴上眼镜）"
                page.set_viewport_size({"width": MINI_ORB_EXPANDED_V_WIDTH_DIP, "height": MINI_ORB_EXPANDED_V_HEIGHT_DIP})
                page.evaluate("() => window.__ORCA_LAYOUT_SHELL__.setOrbDockState({ dockEdge: '', bubbleDir: 'top', vAlign: 'center', expanded: true })")
                page.click("#orb-wrap", button="right")
                page.wait_for_selector("#mini-orb-menu", state="visible")
                page.click("#orb-menu-screen-watch")
                page.wait_for_function(
                    "() => { const g = window.__ORCA_VOICE_DEBUG__.getGlassesState(); return g.mode === 'watching' && g.alpha >= 0.95; }",
                    timeout=4000,
                )
                page.set_viewport_size({"width": MINI_ORB_WIDTH_DIP, "height": MINI_ORB_HEIGHT_DIP})
                page.wait_for_timeout(160)
                orb_dark_on = _capture_canvas_rgba(page)
                page.screenshot(path=str(SCREENSHOT_DIR / "orb_dark_glasses_on.png"), omit_background=True)
                orb_dark_diff = _analyze_glasses_band(orb_dark_off, orb_dark_on)
                assert orb_dark_diff["changed_ratio"] > 0.03 and orb_dark_diff["darkened_ratio"] > 0.02, f"62px Mini Orb dark glasses missing: {orb_dark_diff}"

                # Switch 62px Mini Orb to Light Theme -> verify crisp white glasses on black orb
                page.evaluate("() => window.__ORCA_VOICE_DEBUG__.setTheme('light')")
                page.wait_for_function("() => document.documentElement.dataset.theme === 'light'")
                page.wait_for_timeout(180)
                orb_light_on = _capture_canvas_rgba(page)
                page.screenshot(path=str(SCREENSHOT_DIR / "orb_light_glasses_on.png"), omit_background=True)

                # Right-click Mini Orb -> verify menu label dynamically switched to "关闭持续盯屏（摘下眼镜）" -> click to turn OFF
                page.set_viewport_size({"width": MINI_ORB_EXPANDED_V_WIDTH_DIP, "height": MINI_ORB_EXPANDED_V_HEIGHT_DIP})
                page.evaluate("() => window.__ORCA_LAYOUT_SHELL__.setOrbDockState({ dockEdge: '', bubbleDir: 'top', vAlign: 'center', expanded: true })")
                page.click("#orb-wrap", button="right")
                page.wait_for_selector("#mini-orb-menu", state="visible")
                watch_label_on = page.evaluate("() => document.getElementById('orb-menu-watch-label').textContent.trim()")
                assert watch_label_on == "关闭持续盯屏（摘下眼镜）", watch_label_on
                page.screenshot(path=str(SCREENSHOT_DIR / "orb_menu_watch_on_light.png"), omit_background=True)
                page.click("#orb-menu-screen-watch")
                page.wait_for_function(
                    "() => { const g = window.__ORCA_VOICE_DEBUG__.getGlassesState(); return g.mode === 'off' && g.alpha === 0; }",
                    timeout=4000,
                )
                page.set_viewport_size({"width": MINI_ORB_WIDTH_DIP, "height": MINI_ORB_HEIGHT_DIP})
                page.wait_for_timeout(120)
                orb_light_off = _capture_canvas_rgba(page)
                orb_light_diff = _analyze_glasses_band(orb_light_off, orb_light_on)
                assert orb_light_diff["changed_ratio"] > 0.03 and orb_light_diff["brightened_ratio"] > 0.02, f"62px Mini Orb light white glasses missing: {orb_light_diff}"

                # Final isolation & cleanliness checks
                tel = _api_get(base_url, "/api/test/telemetry")
                assert tel["winmm_enumerate_calls"] == 0 and tel["winmm_open_calls"] == 0, tel
                assert list(td_path.glob("*.jpg")) == [] and list(td_path.glob("*.png")) == []
                assert console_errors == [], f"Console errors: {console_errors}"
                assert page_errors == [], f"Page errors: {page_errors}"

                browser.close()
        finally:
            stop_loop_evt.set()
            srv_thread.join(timeout=6.0)
            mock_live.stop()
            breeze_srv.shutdown()
            breeze_srv.server_close()

    print(
        "E2E test passed: v35 backend_version=35, Main Stage & 62px Mini Orb Dark/Light glasses pixel diff, "
        "spring settle + focus blink, 1.3s quick peek, error dizzy auto-fade, disconnect/local auto-take-off, "
        "Mini Orb right-click dynamic watch toggle & look-once, 0 WinMM, 0 real screenshots, 0 console errors!"
    )


if __name__ == "__main__":
    run_e2e_test()
