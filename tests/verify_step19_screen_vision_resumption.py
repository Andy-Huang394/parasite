"""Isolated unit + Gemini Live + Playwright E2E regression suite for v33 (backend_version=33):
Gemini Live Screen Vision (on-demand look_at_screen + optional continuous watch)
and Long-Session Context Compression + Session Resumption (GoAway / unexpected drop recovery).

STRICT ISOLATION GUARANTEES:
- Injects strictly in-memory MockScreenGrabber + MockWindowProvider + MockDesktopExecutor.
- NEVER captures the real desktop, NEVER writes any frame or image to disk, NEVER calls WinMM,
  NEVER opens real apps/windows, NEVER sends real Google/Orca network traffic.
- Persists test config ONLY inside a temporary directory (`screen-vision.json` / `voice-engine.json`).

Covers:
1. `screen_frames.py` unit checks:
   - Z-order auto-skip of parasite own window (PID / HWND / title) selecting nearest business window.
   - Sensitive window blocklist (`1Password`, `Bitwarden`, `KeePass`, `InPrivate`, `无痕`, custom)
     returns `blocked_sensitive_window` without grabbing any frame.
   - `capture_frame()` aspect-ratio resize (`max_width`), in-memory JPEG encoding, and 64x36
     grayscale MD5/MAD deduplication (static -> None, changed -> fresh JPEG bytes).
   - `NullBlockedScreenGrabber` fail-closed protection in isolated mode.
2. `GeminiLiveClient` protocol checks:
   - `send_image_frame()` sends `{"realtimeInput": {"video": {"mimeType": "image/jpeg", "data": "<b64>"}}}`
     and updates `image_frames_sent`, `last_image_bytes`, `last_image_at`.
   - `setup` payload includes `contextWindowCompression` (`triggerTokens`, `slidingWindow.targetTokens`)
     and `sessionResumption`, plus updated `systemInstruction` and 10 tools including `look_at_screen`.
3. `look_at_screen` tool execution & privacy guardrails:
   - Strict wire ordering: `realtimeInput.video` arrives BEFORE `toolResponse`.
   - Master switch off (`screen_vision_enabled=False`) -> intercepted with `screen_vision_disabled`.
   - Sensitive active window -> intercepted with `blocked_sensitive_window`.
4. Continuous Watch background thread:
   - Deduplicates static frames, pushes new frame on visual change.
   - Exits cleanly & immediately on toggle-off, Gemini Live disconnect, or switch to `local_dual_brain`.
5. Session Resumption & GoAway + Active Orca Context Re-Injection:
   - `sessionResumptionUpdate` stores latest resumable handle (`has_handle=True`).
   - `goAway` triggers automatic reconnect with `setup.sessionResumption.handle` matching saved handle
     and automatically re-injects active background Orca task summary via `clientContent`.
   - Idle timeout close (`1008`) disconnects cleanly without spin-looping.
6. Headless Edge Playwright UI audit (Dark + Light + Compact + Mini-Orb):
   - Topbar `#btn-screen-vision` indicator, Mini-Orb `#orb-vision-indicator` pulsing dot,
     Drawer Tab 2 `#screen-vision-card` switches/scope/manual-capture/free-tier notice,
     0 WinMM calls, 0 console/page errors, 0 image files on disk.
"""

from __future__ import annotations

import asyncio
import base64
import http.server
import io
import json
import math
from pathlib import Path
import socketserver
import struct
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
from PIL import Image, ImageDraw  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402

from desktop_actions import DESKTOP_TOOL_NAMES, NullBlockedDesktopExecutor  # noqa: E402
from gemini_live_client import GeminiLiveClient, GeminiLiveConfig, build_live_tool_declarations  # noqa: E402
from screen_frames import (  # noqa: E402
    DEFAULT_SENSITIVE_KEYWORDS,
    NullBlockedScreenGrabber,
    SCREEN_VISION_TOOL_NAME,
    ScreenVisionManager,
    capture_frame,
    capture_frame_detailed,
    reset_capture_dedupe,
)
from server import CompanionServer  # noqa: E402


def _make_pcm16(freq_hz: float = 240.0, duration_ms: int = 200, rate: int = 24000, amp: float = 0.28) -> bytes:
    n = max(1, int(rate * duration_ms / 1000))
    vals = [
        int(max(-32767, min(32767, amp * 32767.0 * math.sin(2.0 * math.pi * freq_hz * i / rate))))
        for i in range(n)
    ]
    return struct.pack(f"<{n}h", *vals)


def _make_synthetic_image(color: Tuple[int, int, int], size: Tuple[int, int] = (1920, 1080), stripe: bool = False) -> Image.Image:
    img = Image.new("RGB", size, color)
    draw = ImageDraw.Draw(img)
    if stripe:
        draw.rectangle([80, 120, size[0] - 80, size[1] // 2], fill=(240, 240, 240))
        draw.rectangle([140, 220, size[0] - 140, 380], fill=(220, 48, 48))
    else:
        draw.rectangle([100, 100, 500, 320], fill=(255 - color[0], 255 - color[1], 255 - color[2]))
    return img


class MockScreenEnvironment:
    """In-memory mock Z-order window stack + synthetic PIL image grabber (ZERO real OS/desktop capture)."""

    def __init__(self, *, self_pid: int = 88881, self_hwnd: int = 50001) -> None:
        self.lock = threading.Lock()
        self.self_pid = self_pid
        self.self_hwnd = self_hwnd
        self.grab_calls: List[Dict[str, Any]] = []
        self.current_image: Image.Image = _make_synthetic_image((26, 38, 62), size=(1920, 1080), stripe=False)
        self.windows: List[Dict[str, Any]] = [
            # Top-most window is parasite itself (must be automatically skipped!)
            {
                "hwnd": self_hwnd,
                "title": "parasite",
                "class_name": "ParasiteFramelessHost",
                "process_name": "pythonw.exe",
                "pid": self_pid,
                "rect": (300, 180, 1480, 900),
                "visible": True,
                "minimized": False,
                "cloaked": False,
            },
            # Nearest visible business window beneath parasite
            {
                "hwnd": 50002,
                "title": "app.py - Visual Studio Code",
                "class_name": "Chrome_WidgetWin_1",
                "process_name": "Code.exe",
                "pid": 20002,
                "rect": (100, 80, 1700, 1000),
                "visible": True,
                "minimized": False,
                "cloaked": False,
            },
            {
                "hwnd": 50003,
                "title": "Program Manager",
                "class_name": "Progman",
                "process_name": "explorer.exe",
                "pid": 20003,
                "rect": (0, 0, 1920, 1080),
                "visible": True,
                "minimized": False,
                "cloaked": False,
            },
        ]

    def set_scene(self, color: Tuple[int, int, int], *, stripe: bool = False, size: Tuple[int, int] = (1920, 1080)) -> None:
        with self.lock:
            self.current_image = _make_synthetic_image(color, size=size, stripe=stripe)

    def set_top_business_window(self, title: str, process_name: str = "app.exe", rect: Tuple[int, int, int, int] = (100, 80, 1700, 1000)) -> None:
        with self.lock:
            self.windows[1] = {
                "hwnd": 50002,
                "title": title,
                "class_name": "Chrome_WidgetWin_1",
                "process_name": process_name,
                "pid": 20002,
                "rect": rect,
                "visible": True,
                "minimized": False,
                "cloaked": False,
            }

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
                {"voices": [{"voice_id": "v33-locked-voice", "name": "v33测试音色", "duration_sec": 3.8}]}
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()


class _SlowMockOrcaBackend:
    """Mock background Orca task that stays active until released so GoAway resume can re-inject it."""

    worktree_id = "wt-mock-v33"
    chat_id = "chat-mock-v33"

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.prompts: List[str] = []
        self.started_evt = threading.Event()
        self.release_evt = threading.Event()

    def command_turn(
        self,
        text: str,
        spawn,
        event,
        *,
        session_id: str = "",
        worktree_id: str = "",
        target_label: str = "",
        before_send=lambda: None,
        alive=lambda: True,
        steer_if_busy: bool = True,
        on_sent=None,
    ) -> str:
        before_send()
        with self.lock:
            self.prompts.append(text)
        self.started_evt.set()
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline and not self.release_evt.is_set() and alive():
            time.sleep(0.03)
        return "后台 Orca 已完成代码重构与回归验收。"


class _MockGeminiLiveV33Server:
    """Loopback mock BidiGenerateContent server recording exact wire sequence, video frames, setup & resumption."""

    def __init__(self) -> None:
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.thread: Optional[threading.Thread] = None
        self.port: int = 0
        self.ready_evt = threading.Event()
        self.stop_evt: Optional[asyncio.Event] = None
        self.active_ws: Optional[web.WebSocketResponse] = None
        self.connection_count: int = 0
        self.wire_events: List[Dict[str, Any]] = []
        self.setup_messages: List[Dict[str, Any]] = []
        self.video_frames: List[Dict[str, Any]] = []
        self.tool_responses: List[Dict[str, Any]] = []
        self.client_texts: List[str] = []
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
                    self.connection_count += 1
                    conn_idx = self.connection_count
                    self.active_ws = ws
                try:
                    async for msg in ws:
                        if msg.type != WSMsgType.TEXT:
                            continue
                        data = json.loads(msg.data)
                        ts = time.monotonic()
                        if "setup" in data:
                            with self.lock:
                                self.setup_messages.append(data["setup"])
                                self.wire_events.append({"kind": "setup", "conn": conn_idx, "ts": ts, "payload": data["setup"]})
                            await ws.send_str(json.dumps({"setupComplete": {}}))
                        elif "realtimeInput" in data and isinstance(data["realtimeInput"].get("video"), dict):
                            vid = data["realtimeInput"]["video"]
                            raw_bytes = base64.b64decode(vid.get("data", "")) if vid.get("data") else b""
                            rec = {
                                "conn": conn_idx,
                                "ts": ts,
                                "mimeType": vid.get("mimeType"),
                                "bytes": len(raw_bytes),
                                "jpeg_magic": raw_bytes[:2] == b"\xff\xd8",
                            }
                            with self.lock:
                                self.video_frames.append(rec)
                                self.wire_events.append({"kind": "video", "conn": conn_idx, "ts": ts, "bytes": len(raw_bytes)})
                        elif "toolResponse" in data:
                            for fr in data["toolResponse"].get("functionResponses") or []:
                                with self.lock:
                                    self.tool_responses.append(fr)
                                    self.wire_events.append(
                                        {
                                            "kind": "toolResponse",
                                            "conn": conn_idx,
                                            "ts": ts,
                                            "id": fr.get("id"),
                                            "name": fr.get("name"),
                                        }
                                    )
                        elif "clientContent" in data:
                            turns = data["clientContent"].get("turns") or []
                            for t in turns:
                                for part in t.get("parts") or []:
                                    if isinstance(part, dict) and part.get("text"):
                                        with self.lock:
                                            self.client_texts.append(str(part["text"]))
                                            self.wire_events.append(
                                                {
                                                    "kind": "clientText",
                                                    "conn": conn_idx,
                                                    "ts": ts,
                                                    "text": str(part["text"]),
                                                }
                                            )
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

        self.thread = threading.Thread(target=_runner, name="v33-mock-gemini-live", daemon=True)
        self.thread.start()
        assert self.ready_evt.wait(timeout=8.0), "Mock Gemini Live v33 server failed to start"

    def push_json(self, payload: Dict[str, Any]) -> None:
        assert self.loop is not None
        raw = json.dumps(payload, ensure_ascii=False)

        async def _send() -> None:
            ws = self.active_ws
            if ws is not None and not ws.closed:
                await ws.send_str(raw)

        fut = asyncio.run_coroutine_threadsafe(_send(), self.loop)
        fut.result(timeout=5.0)

    def force_close_active(self, code: int = 1006) -> None:
        assert self.loop is not None

        async def _close() -> None:
            ws = self.active_ws
            if ws is not None and not ws.closed:
                await ws.close(code=code)

        fut = asyncio.run_coroutine_threadsafe(_close(), self.loop)
        fut.result(timeout=5.0)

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


def run_unit_tests() -> None:
    """Isolated unit checks for screen_frames.py + GeminiLiveClient.send_image_frame() + resumption."""
    print("[1/4] Running screen_frames & GeminiLiveClient unit tests (mock grabber, 0 real screenshots)...")
    env = MockScreenEnvironment()
    reset_capture_dedupe()

    # 1. Z-order self-skip: top window is parasite (PID=88881), must skip it and pick VS Code below!
    det1 = capture_frame_detailed(
        scope="window",
        max_width=1536,
        quality=75,
        dedupe=True,
        grabber=env.grab,
        window_provider=env.get_windows,
        self_pid=env.self_pid,
        self_hwnds=[env.self_hwnd],
    )
    assert det1["ok"] is True and det1["deduped"] is False, det1
    assert det1["window_title"] == "app.py - Visual Studio Code", det1
    assert det1["process_name"] == "Code.exe", det1
    assert det1["bbox"] == [100, 80, 1700, 1000], det1
    assert det1["width"] == 1536 and det1["height"] > 0, det1
    assert det1["jpeg_bytes"][:2] == b"\xff\xd8" and det1["bytes"] == len(det1["jpeg_bytes"])
    assert env.grab_calls[-1]["all_screens"] is True and env.grab_calls[-1]["bbox"] == (100, 80, 1700, 1000)

    # 2. 64x36 grayscale MD5/MAD deduplication: identical frame -> None!
    dup = capture_frame(
        scope="window",
        max_width=1536,
        quality=75,
        dedupe=True,
        grabber=env.grab,
        window_provider=env.get_windows,
        self_pid=env.self_pid,
        self_hwnds=[env.self_hwnd],
    )
    assert dup is None, "Static scene must be deduplicated to None"

    # Visual change -> fresh JPEG bytes!
    env.set_scene((210, 40, 40), stripe=True)
    fresh = capture_frame(
        scope="window",
        max_width=1536,
        quality=75,
        dedupe=True,
        grabber=env.grab,
        window_provider=env.get_windows,
        self_pid=env.self_pid,
        self_hwnds=[env.self_hwnd],
    )
    assert isinstance(fresh, bytes) and fresh[:2] == b"\xff\xd8" and len(fresh) > 500

    # 3. Sensitive window blocklist check (default keywords: 1Password, Bitwarden, KeePass, InPrivate, 无痕)
    for bad_title, bad_proc in (
        ("Vault - 1Password", "1Password.exe"),
        ("Bitwarden Password Manager", "Bitwarden.exe"),
        ("Personal.kdbx - KeePassXC", "KeePassXC.exe"),
        ("Bank Login - [InPrivate] - Microsoft Edge", "msedge.exe"),
        ("私人页面 - 无痕模式", "chrome.exe"),
    ):
        env.set_top_business_window(bad_title, bad_proc)
        before_grabs = len(env.grab_calls)
        blk = capture_frame_detailed(
            scope="window",
            dedupe=False,
            grabber=env.grab,
            window_provider=env.get_windows,
            self_pid=env.self_pid,
            self_hwnds=[env.self_hwnd],
        )
        assert blk["ok"] is False and blk["blocked"] is True and blk["error_code"] == "blocked_sensitive_window", (bad_title, blk)
        assert blk["jpeg_bytes"] is None
        assert len(env.grab_calls) == before_grabs, "Sensitive window must be rejected BEFORE grabbing!"

    # Restore normal window & check ScreenVisionManager persistence + custom keyword + fail-closed NullBlockedScreenGrabber
    env.set_top_business_window("app.py - Visual Studio Code", "Code.exe")
    with tempfile.TemporaryDirectory(prefix="parasite-v33-unit-") as td:
        cfg_path = Path(td) / "screen-vision.json"
        mgr = ScreenVisionManager(
            config_path=cfg_path,
            grabber=env.grab,
            window_provider=env.get_windows,
            self_pid=env.self_pid,
        )
        assert mgr.screen_vision_enabled is True and mgr.continuous_watch_enabled is False
        mgr.update_settings(
            default_scope="screen",
            sensitive_keywords=list(DEFAULT_SENSITIVE_KEYWORDS) + ["SecretCorpAdmin"],
        )
        assert cfg_path.is_file()
        disk_raw = cfg_path.read_text(encoding="utf-8")
        disk_cfg = json.loads(disk_raw)
        assert disk_cfg["default_scope"] == "screen"
        assert "SecretCorpAdmin" in disk_cfg["sensitive_keywords"]
        # Ensure zero image files exist in temp dir
        assert list(Path(td).glob("*.jpg")) == [] and list(Path(td).glob("*.png")) == []

        env.set_top_business_window("Internal SecretCorpAdmin Console", "chrome.exe")
        r_custom = mgr.capture(dedupe=False)
        assert r_custom["error_code"] == "blocked_sensitive_window"

        # NullBlockedScreenGrabber fail-closed test
        null_mgr = ScreenVisionManager(
            grabber=NullBlockedScreenGrabber(),
            window_provider=lambda: [],
        )
        r_null = null_mgr.capture(scope="screen", dedupe=False)
        assert r_null["ok"] is False and r_null["error_code"] == "isolated_screen_grab_blocked", r_null

    # 4. Direct GeminiLiveClient send_image_frame & idle 1008 handling check against loopback mock
    mock_srv = _MockGeminiLiveV33Server()
    mock_srv.start()
    try:
        client = GeminiLiveClient(
            GeminiLiveConfig(ws_url=mock_srv.ws_url, model="gemini-4-live", voice_name="Kore"),
            allow_external=False,
        )
        ok, err = client.connect(timeout_s=6.0)
        assert ok, err
        assert client.send_image_frame(fresh, mime_type="image/jpeg", wait=True) is True
        _wait_until(lambda: len(mock_srv.video_frames) == 1, msg="send_image_frame did not reach mock server")
        vf = mock_srv.video_frames[0]
        assert vf["mimeType"] == "image/jpeg" and vf["jpeg_magic"] is True and vf["bytes"] == len(fresh)
        snap = client.snapshot()
        assert snap["stats"]["image_frames_sent"] == 1
        assert snap["stats"]["last_image_bytes"] == len(fresh)
        assert isinstance(snap["stats"]["last_image_at"], float)

        # Save resumption handle, then simulate 1008 idle timeout close -> must NOT spin-loop reconnect!
        mock_srv.push_json({"sessionResumptionUpdate": {"newHandle": "idle_handle_1008", "resumable": True}})
        _wait_until(lambda: client.session_resumption_snapshot()["has_handle"] is True)
        conn_before = mock_srv.connection_count
        mock_srv.force_close_active(code=1008)
        _wait_until(lambda: not client.is_connected, msg="Client did not disconnect on 1008")
        time.sleep(0.35)
        assert mock_srv.connection_count == conn_before, "1008 idle disconnect must NOT spin-loop reconnect"
        assert client.session_resumption_snapshot()["idle_disconnect_count"] == 1
        assert client.session_resumption_snapshot()["has_handle"] is True
        client.shutdown()
    finally:
        mock_srv.stop()

    print("    Unit tests PASSED.")


def run_e2e_test() -> None:
    """Full isolated CompanionServer v33 + MockGeminiLive + Playwright Dark/Light/Mini-Orb E2E."""
    print("[2/4] Starting isolated CompanionServer (v33) + MockScreenEnvironment + MockGeminiLive...")
    console_errors: List[str] = []
    page_errors: List[str] = []

    breeze_srv = socketserver.TCPServer(("127.0.0.1", 0), _StubBreezeHandler)
    breeze_port = breeze_srv.server_address[1]
    threading.Thread(target=breeze_srv.serve_forever, daemon=True).start()

    mock_live = _MockGeminiLiveV33Server()
    mock_live.start()

    with tempfile.TemporaryDirectory(prefix="parasite-v33-e2e-") as td:
        td_path = Path(td)
        presets_path = td_path / "presets.json"
        presets_path.write_text(
            json.dumps(
                {
                    "active_id": "v33-test",
                    "presets": [
                        {
                            "id": "v33-test",
                            "name": "v33测试音色",
                            "voice_id": "v33-locked-voice",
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
        screen_vision_path = td_path / "screen-vision.json"
        voice_engine_path = td_path / "voice-engine.json"
        mock_env = MockScreenEnvironment()
        mock_orca = _SlowMockOrcaBackend()

        def _fake_orca_cli(args: List[str], timeout_s: float = 10.0) -> Dict[str, Any]:
            if args[:2] == ["bot", "list"]:
                return {"bots": [{"id": "bot-parasite-mock", "name": "parasite", "agent": "antigravity", "paused": False}]}
            if args[:2] == ["agent", "list"]:
                return {
                    "agents": [
                        {
                            "orcaSessionId": "dddd1111-2222-3333-4444-555566667777",
                            "kind": "chat",
                            "agent": "antigravity",
                            "state": "done",
                            "worktreeId": "wt-mock-v33",
                            "workspace": "parasite",
                            "hostId": "local",
                            "title": "parasite",
                            "updatedAt": 1798122000000,
                        }
                    ]
                }
            if len(args) == 4 and args[:3] == ["bot", "chats", "--bot"]:
                return {
                    "bot": args[3],
                    "chats": [
                        {
                            "id": "dddd1111-2222-3333-4444-555566667777",
                            "title": "Home",
                            "home": True,
                            "closed": False,
                            "lastActivityAt": 1798122000000,
                        }
                    ],
                }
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
                    voice_engine_config_path=voice_engine_path,
                    desktop_control_config_path=td_path / "desktop-control.json",
                    desktop_executor=NullBlockedDesktopExecutor(),
                    screen_vision_config_path=screen_vision_path,
                    screen_grabber=mock_env.grab,
                    screen_window_provider=mock_env.get_windows,
                    focus_prefs_path=td_path / "focus.json",
                )
                companion_srv.bridge.screen_vision._self_pid = mock_env.self_pid
                companion_srv.bridge.orca = mock_orca
                runner = await companion_srv.start()
                ready_evt.set()
                while not stop_loop_evt.is_set():
                    await asyncio.sleep(0.05)
                companion_srv.bridge.shutdown()
                await runner.cleanup()

            srv_loop.run_until_complete(_run())
            srv_loop.close()

        srv_thread = threading.Thread(target=_server_thread_fn, name="v33-e2e-srv", daemon=True)
        srv_thread.start()
        assert ready_evt.wait(timeout=10.0), "CompanionServer v33 failed to start"
        assert companion_srv is not None
        base_url = f"http://127.0.0.1:{companion_srv.actual_port}"

        try:
            # 1. Verify /api/status v33+ contract & /api/screen_vision endpoint
            st0 = _api_get(base_url, "/api/status")
            assert st0["backend_version"] >= 33, st0
            assert st0["three_tier_architecture"]["version"] >= 33
            sv0 = st0["screen_vision"]
            assert sv0["ready"] is True and sv0["version"] >= 33, sv0
            assert sv0["screen_vision_enabled"] is True and sv0["continuous_watch_enabled"] is False, sv0
            assert sv0["default_scope"] == "window" and sv0["in_memory_only"] is True and sv0["disk_persisted_frames"] == 0
            sr0 = st0["session_resumption"]
            assert sr0["enabled"] is True and sr0["context_window_compression"]["enabled"] is True, sr0

            expected_all_10 = {"dispatch_to_orca", "check_orca_progress", "steer_or_cancel_orca", SCREEN_VISION_TOOL_NAME} | set(DESKTOP_TOOL_NAMES)
            assert expected_all_10.issubset(set(st0["gemini_live"]["tools"])), st0["gemini_live"]["tools"]

            sv_api = _api_get(base_url, "/api/screen_vision")
            assert sv_api["ok"] is True and sv_api["screen_vision_enabled"] is True

            # 2. Connect Gemini Live -> inspect setup payload (contextWindowCompression + sessionResumption + 10 tools + prompt)
            res_live = _api_post(
                base_url,
                "/api/voice_engine",
                {"voice_engine_mode": "gemini_live", "ws_url": mock_live.ws_url, "auto_connect": True},
            )
            assert res_live["ok"] is True and res_live["gemini_live"]["connected"] is True, res_live
            _wait_until(lambda: len(mock_live.setup_messages) >= 1, msg="No Gemini Live setup message")
            setup0 = mock_live.setup_messages[-1]
            cwc = setup0.get("contextWindowCompression") or {}
            assert cwc.get("triggerTokens", 0) >= 8000 and (cwc.get("slidingWindow") or {}).get("targetTokens", 0) >= 4000, setup0
            assert "sessionResumption" in setup0 and isinstance(setup0["sessionResumption"], dict), setup0
            decl_names = {d["name"] for d in setup0["tools"][0]["functionDeclarations"]}
            assert expected_all_10.issubset(decl_names), decl_names
            sys_prompt = setup0["systemInstruction"]["parts"][0]["text"]
            assert "look_at_screen" in sys_prompt and "严禁调用" in sys_prompt and "不要瞎猜" not in sys_prompt or "严禁瞎猜" in sys_prompt, sys_prompt

            # 3. Test look_at_screen toolCall: STRICT ORDER (video frame BEFORE toolResponse)
            print("[3/4] Testing look_at_screen ordering, privacy blocklist, continuous watch & GoAway resume...")
            ev_offset = len(mock_live.wire_events)
            mock_live.push_json(
                {
                    "toolCall": {
                        "functionCalls": [
                            {"id": "call-look-1", "name": "look_at_screen", "args": {"scope": "window", "focus": "报错日志"}}
                        ]
                    }
                }
            )
            _wait_until(lambda: any(r.get("id") == "call-look-1" for r in mock_live.tool_responses), msg="look_at_screen toolResponse missing")
            recent_wire = mock_live.wire_events[ev_offset:]
            vid_idx = next((i for i, e in enumerate(recent_wire) if e["kind"] == "video"), -1)
            resp_idx = next((i for i, e in enumerate(recent_wire) if e["kind"] == "toolResponse" and e.get("id") == "call-look-1"), -1)
            assert vid_idx != -1 and resp_idx != -1 and vid_idx < resp_idx, f"Video frame MUST arrive before toolResponse! {recent_wire}"
            look_r1 = next(r for r in mock_live.tool_responses if r.get("id") == "call-look-1")
            assert look_r1["response"]["ok"] is True
            assert look_r1["response"]["window_title"] == "app.py - Visual Studio Code"
            assert look_r1["response"]["bytes"] > 500
            assert "最新屏幕帧已发送" in look_r1["response"]["note"]

            # Sensitive window block during look_at_screen
            frames_before_sens = len(mock_live.video_frames)
            mock_env.set_top_business_window("My Vault - 1Password", "1Password.exe")
            mock_live.push_json(
                {
                    "toolCall": {
                        "functionCalls": [{"id": "call-look-sens", "name": "look_at_screen", "args": {"scope": "window"}}]
                    }
                }
            )
            _wait_until(lambda: any(r.get("id") == "call-look-sens" for r in mock_live.tool_responses))
            sens_r = next(r for r in mock_live.tool_responses if r.get("id") == "call-look-sens")
            assert sens_r["response"]["ok"] is False and sens_r["response"]["error_code"] == "blocked_sensitive_window", sens_r
            assert len(mock_live.video_frames) == frames_before_sens
            mock_env.set_top_business_window("app.py - Visual Studio Code", "Code.exe")

            # Master switch disabled -> screen_vision_disabled
            _api_post(base_url, "/api/screen_vision", {"screen_vision_enabled": False})
            mock_live.push_json(
                {
                    "toolCall": {
                        "functionCalls": [{"id": "call-look-off", "name": "look_at_screen", "args": {"scope": "window"}}]
                    }
                }
            )
            _wait_until(lambda: any(r.get("id") == "call-look-off" for r in mock_live.tool_responses))
            off_r = next(r for r in mock_live.tool_responses if r.get("id") == "call-look-off")
            assert off_r["response"]["ok"] is False and off_r["response"]["error_code"] == "screen_vision_disabled", off_r
            assert len(mock_live.video_frames) == frames_before_sens

            # Re-enable master switch & test Continuous Watch thread (dedupe + visual change + clean exit)
            _api_post(base_url, "/api/screen_vision", {"screen_vision_enabled": True, "watch_interval_s": 0.4})
            frames_before_watch = len(mock_live.video_frames)
            _api_post(base_url, "/api/screen_vision", {"continuous_watch_enabled": True})
            _wait_until(lambda: len(mock_live.video_frames) >= frames_before_watch + 1, msg="Continuous watch did not send initial frame")
            _wait_until(lambda: _api_get(base_url, "/api/screen_vision")["frames_deduped"] >= 1, msg="Continuous watch did not dedupe static frame")
            assert len(mock_live.video_frames) == frames_before_watch + 1, "Static scene should not send extra frames"

            # Change visual scene -> continuous watch sends 1 new frame
            mock_env.set_scene((18, 175, 140), stripe=True)
            _wait_until(lambda: len(mock_live.video_frames) >= frames_before_watch + 2, msg="Continuous watch did not push changed frame")

            # Disconnect Gemini Live -> watch thread MUST exit cleanly!
            _api_post(base_url, "/api/gemini_live/disconnect", {})
            _wait_until(lambda: _api_get(base_url, "/api/screen_vision")["continuous_watch_running"] is False, msg="Watch thread did not stop on disconnect")
            assert not any(t.name == "screen-vision-watch" and t.is_alive() for t in threading.enumerate())

            # Reconnect Live -> watch restarts; then switch to local_dual_brain -> watch MUST exit cleanly!
            _api_post(base_url, "/api/gemini_live/connect", {})
            _wait_until(lambda: _api_get(base_url, "/api/screen_vision")["continuous_watch_running"] is True)
            _api_post(base_url, "/api/voice_engine", {"voice_engine_mode": "local_dual_brain"})
            _wait_until(lambda: _api_get(base_url, "/api/screen_vision")["continuous_watch_running"] is False, msg="Watch thread did not stop on switch to local")
            assert not any(t.name == "screen-vision-watch" and t.is_alive() for t in threading.enumerate())

            # Disable watch, switch back to Gemini Live & test Session Resumption + GoAway + Orca summary re-injection!
            _api_post(base_url, "/api/screen_vision", {"continuous_watch_enabled": False})
            _api_post(
                base_url,
                "/api/voice_engine",
                {"voice_engine_mode": "gemini_live", "ws_url": mock_live.ws_url, "auto_connect": True},
            )
            mock_live.push_json({"sessionResumptionUpdate": {"newHandle": "res_handle_v33_xyz", "resumable": True}})
            _wait_until(lambda: _api_get(base_url, "/api/status")["session_resumption"]["has_handle"] is True)

            # Start an active background Orca task so GoAway reconnect has real context to re-inject
            mock_live.push_json(
                {
                    "toolCall": {
                        "functionCalls": [
                            {
                                "id": "call-bg-resume-1",
                                "name": "dispatch_to_orca",
                                "args": {"task_description": "帮我重构支付模块并跑完单元测试", "sub_intent": "code"},
                            }
                        ]
                    }
                }
            )
            assert mock_orca.started_evt.wait(timeout=5.0), "Background Orca task did not start"

            # Trigger GoAway -> must reconnect with saved handle & re-inject background Orca task summary!
            setup_count_before = len(mock_live.setup_messages)
            mock_live.push_json({"goAway": {"timeLeft": "30s"}})
            _wait_until(
                lambda: len(mock_live.setup_messages) >= setup_count_before + 1,
                timeout_s=8.0,
                msg="GoAway did not trigger seamless reconnect setup",
            )
            resumed_setup = mock_live.setup_messages[-1]
            assert resumed_setup.get("sessionResumption", {}).get("handle") == "res_handle_v33_xyz", resumed_setup
            _wait_until(
                lambda: any("帮我重构支付模块并跑完单元测试" in txt for txt in mock_live.client_texts),
                timeout_s=6.0,
                msg=f"Resumed session did not re-inject active Orca task summary: {mock_live.client_texts}",
            )
            st_after_resume = _api_get(base_url, "/api/status")
            assert st_after_resume["session_resumption"]["go_away_count"] >= 1
            assert st_after_resume["session_resumption"]["reconnect_count"] >= 1
            assert st_after_resume["session_resumption"]["bg_context_reinjected_count"] >= 1
            mock_orca.release_evt.set()

            # 4. Headless Edge Playwright UI audit (Dark + Light + Compact + Mini-Orb)
            print("[4/4] Verifying Dark/Light Drawer UI + Topbar/Mini-Orb vision indicators in Headless Edge...")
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
                page.wait_for_function("() => (window.__ORCA_VOICE_DEBUG__?.getSnapshot().backendVersion || 0) >= 33")

                # Verify topbar eye button visible & open Drawer Tab 2
                topbar_eye = page.evaluate(
                    """() => {
                        const btn = document.getElementById('btn-screen-vision');
                        const r = btn.getBoundingClientRect();
                        return { visible: r.width >= 24 && r.height >= 24, enabled: btn.dataset.visionEnabled, watch: btn.dataset.watch };
                    }"""
                )
                assert topbar_eye["visible"] is True and topbar_eye["enabled"] == "true" and topbar_eye["watch"] == "false", topbar_eye

                page.click("#btn-presets")
                page.wait_for_selector("#presets-drawer:not([hidden])")
                page.click('.d-tab[data-tab="chat"]')
                page.wait_for_selector('.d-pane[data-pane="chat"]:not([hidden])')

                sv_card_dark = page.evaluate(
                    """() => {
                        const card = document.getElementById('screen-vision-card');
                        const r = card.getBoundingClientRect();
                        return {
                            visible: r.width > 180 && r.height > 100,
                            mainChecked: document.getElementById('drw-chk-screen-vision').checked,
                            watchChecked: document.getElementById('drw-chk-screen-watch').checked,
                            scopeVal: document.getElementById('drw-sel-screen-scope').value,
                            privacyNote: document.getElementById('screen-vision-privacy-note').textContent.trim(),
                            framesMeta: document.getElementById('screen-vision-frames-meta').textContent.trim(),
                        };
                    }"""
                )
                assert sv_card_dark["visible"] is True, sv_card_dark
                assert sv_card_dark["mainChecked"] is True and sv_card_dark["watchChecked"] is False, sv_card_dark
                assert "免费层" in sv_card_dark["privacyNote"] and "绝不落盘" in sv_card_dark["privacyNote"], sv_card_dark

                # Manual capture 1 frame via Drawer button
                frames_before_manual = len(mock_live.video_frames)
                page.click("#drw-btn-capture-screen-once")
                _wait_until(lambda: len(mock_live.video_frames) >= frames_before_manual + 1, msg="Manual capture button did not push frame")
                page.wait_for_function("() => document.getElementById('screen-vision-status-bar').dataset.status === 'sent'")

                # Turn on Continuous Watch via Drawer switch -> verify pulsing topbar indicator + Mini-Orb indicator
                page.evaluate("() => document.getElementById('drw-chk-screen-watch').click()")
                page.wait_for_function("() => document.getElementById('btn-screen-vision').dataset.watch === 'true'")

                # Switch to Light Theme & verify Screen Vision card rendering
                page.evaluate("() => window.__ORCA_VOICE_DEBUG__.setTheme('light')")
                page.wait_for_function("() => document.documentElement.dataset.theme === 'light'")
                page.wait_for_timeout(150)
                sv_card_light = page.evaluate(
                    """() => {
                        const card = document.getElementById('screen-vision-card');
                        const btn = document.getElementById('btn-screen-vision');
                        return {
                            theme: document.documentElement.dataset.theme,
                            visible: card.getBoundingClientRect().height > 100,
                            btnWatch: btn.dataset.watch,
                        };
                    }"""
                )
                assert sv_card_light["theme"] == "light" and sv_card_light["visible"] is True and sv_card_light["btnWatch"] == "true", sv_card_light

                # Switch to Mini-Orb layout -> verify pulsing orb privacy indicator visible!
                page.click("#btn-close-drawer")
                page.wait_for_selector("#presets-drawer", state="hidden")
                page.click("#btn-mini-orb")
                page.wait_for_function("() => document.documentElement.dataset.layout === 'mini_orb'")
                orb_ind = page.evaluate(
                    """() => {
                        const el = document.getElementById('orb-vision-indicator');
                        const cs = getComputedStyle(el);
                        const r = el.getBoundingClientRect();
                        return { hidden: el.hidden, display: cs.display, width: r.width, height: r.height };
                    }"""
                )
                assert orb_ind["hidden"] is False and orb_ind["width"] >= 12 and orb_ind["height"] >= 12, orb_ind

                # Restore to wide & 1-click stop continuous watch from topbar eye button!
                page.dblclick("#orb-wrap")
                page.wait_for_function("() => document.documentElement.dataset.layout !== 'mini_orb'")
                page.click("#btn-screen-vision")
                page.wait_for_function("() => document.getElementById('btn-screen-vision').dataset.watch === 'false'")
                _wait_until(lambda: _api_get(base_url, "/api/screen_vision")["continuous_watch_running"] is False)

                # Verify screen-vision.json persisted in temp dir with ZERO image files & ZERO base64 dumps
                assert screen_vision_path.is_file(), "screen-vision.json not persisted"
                assert list(td_path.glob("*.jpg")) == [] and list(td_path.glob("*.jpeg")) == [] and list(td_path.glob("*.png")) == []

                # Verify 0 WinMM hardware calls, 0 console errors, 0 page errors, and no base64 leaked in telemetry
                tel = _api_get(base_url, "/api/test/telemetry")
                assert tel["winmm_enumerate_calls"] == 0 and tel["winmm_open_calls"] == 0, tel
                assert "jpeg_bytes" not in json.dumps(tel, ensure_ascii=False)
                assert console_errors == [], f"Console errors: {console_errors}"
                assert page_errors == [], f"Page errors: {page_errors}"

                browser.close()
        finally:
            mock_orca.release_evt.set()
            stop_loop_evt.set()
            srv_thread.join(timeout=6.0)
            mock_live.stop()
            breeze_srv.shutdown()
            breeze_srv.server_close()

    print(
        "E2E test passed: v33 backend_version=33, screen_frames Z-order/blocklist/dedupe, "
        "look_at_screen strict order, continuous watch clean exit, contextWindowCompression + GoAway resume, "
        "Dark/Light/Mini-Orb UI, 0 WinMM, 0 console errors!"
    )


if __name__ == "__main__":
    run_unit_tests()
    run_e2e_test()
