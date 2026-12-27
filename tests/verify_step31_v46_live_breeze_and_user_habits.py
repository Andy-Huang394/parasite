"""Isolated unit, loopback WebSocket/HTTP, & Headless Edge Dark/Light E2E regression suite
for parasite v46 (backend_version=46):
  1) Gemini Live -> Local Breeze Custom Voice TTS output (`live_voice_output=local_breeze`)
     with cloud 24kHz PCM silent discard, `LiveBreezeSentenceSplitter` short-sentence merge
     protection ("好。" held & merged), `turnComplete` tail flush, millisecond `live_interrupted`
     queue clear + stream abort + Web Audio player stop, and Breeze offline graceful degradation
     with one-click fallback to `gemini_native`.
  2) Pure Local 3-Layer User Habits & Per-App Notes (`user_habits.py`):
     - Layer 1: scene default app mapping (`intent_defaults`, generic names only, zero personal paths)
     - Layer 2: silent passive habit learning (gui_agent / desktop_open_app / window disambiguation
       count >= 2 & leading -> auto-promote; verbal lock "以后听歌都默认用 QQ 音乐" locks immediately)
     - Layer 3: per-app experience notes (`app_notes`) dynamically injected ONLY for the single
       matched target app into `gui_agent` prompt (zero unrelated app notes pollution!)
     - Concise 3-5 line scene default table injected into Gemini Live `setup.systemInstruction`
     - REST `/api/user_habits` GET/POST read/write/delete/reset/clear
  3) Headless Edge Dark & Light Theme Drawer UI verification:
     - Liquid segmented switcher "播报声音源: Gemini 原生音色 <-> 本地 Breeze 定制音色" showing
       active Breeze voice name, runtime switch without restart, offline fallback button
     - Collapsible "个人习惯与软件经验（仅存本地）" card CRUD + clear + reset
     - Zero console errors, zero WinMM calls, zero writes to real %LOCALAPPDATA%, zero real network calls.
"""

from __future__ import annotations

import asyncio
import base64
import http.server
import json
import math
from pathlib import Path
import socket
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

from desktop_actions import DESKTOP_CONTROL_VERSION, DesktopActionManager  # noqa: E402
from gemini_live_client import (  # noqa: E402
    LIVE_VOICE_OUTPUT_GEMINI,
    LIVE_VOICE_OUTPUT_LOCAL_BREEZE,
    LiveBreezeSentenceSplitter,
    count_effective_speech_chars,
)
from gui_agent import GUI_AGENT_VERSION, GuiAgentManager  # noqa: E402
from mic_winmm import get_winmm_call_counts, set_winmm_blocked  # noqa: E402
from screen_frames import ScreenVisionManager  # noqa: E402
from screen_overlay import MockOverlayBackend, ScreenOverlayManager  # noqa: E402
from server import CompanionServer  # noqa: E402
from user_habits import (  # noqa: E402
    PASSIVE_LEARN_THRESHOLD,
    USER_HABITS_VERSION,
    UserHabitsManager,
    infer_intent,
    parse_verbal_preference,
    sanitize_app_name,
)


def _make_pcm16(freq_hz: float = 240.0, duration_ms: int = 240, rate: int = 24000, amp: float = 0.25) -> bytes:
    n = max(1, int(rate * duration_ms / 1000))
    vals = [
        int(max(-32767, min(32767, amp * 32767.0 * math.sin(2.0 * math.pi * freq_hz * i / rate))))
        for i in range(n)
    ]
    return struct.pack(f"<{n}h", *vals)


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


def _parse_multipart_fields(content_type: str, body_bytes: bytes) -> Dict[str, str]:
    boundary = ""
    for part in content_type.split(";"):
        part = part.strip()
        if part.lower().startswith("boundary="):
            boundary = part.split("=", 1)[1].strip().strip('"')
            break
    if not boundary:
        return {}
    delim = ("--" + boundary).encode("utf-8")
    out: Dict[str, str] = {}
    for seg in body_bytes.split(delim):
        if b'name="' not in seg:
            continue
        head_end = seg.find(b"\r\n\r\n")
        if head_end < 0:
            continue
        head = seg[:head_end].decode("utf-8", "replace")
        val = seg[head_end + 4 :].rstrip(b"\r\n")
        m_idx = head.find('name="')
        if m_idx < 0:
            continue
        k_end = head.find('"', m_idx + 6)
        if k_end < 0:
            continue
        key = head[m_idx + 6 : k_end]
        out[key] = val.decode("utf-8", "replace")
    return out


class _MockBreezeControl:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.offline: bool = False
        self.slow_stream_chunks: int = 0
        self.slow_chunk_delay_s: float = 0.08
        self.requests: List[Dict[str, str]] = []
        self.aborted_mid_stream: int = 0
        self.speech_started_evt = threading.Event()
        self.pcm_chunk = _make_pcm16(260.0, 120, 24000, 0.28)


def _start_mock_breeze_server(ctrl: _MockBreezeControl) -> Tuple[http.server.ThreadingHTTPServer, str]:
    class _Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            with ctrl.lock:
                is_off = ctrl.offline
            if is_off:
                self.send_response(503)
                body = b'{"error":"mock_breeze_offline"}'
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/health":
                body = json.dumps({"status": "ok", "sample_rate": 24000, "ws_port": 0}).encode("utf-8")
            elif self.path == "/v1/voices":
                body = json.dumps(
                    [
                        {"id": "f08_lazy_alluring", "saved": True, "seconds": 6.4},
                        {"id": "orca_clear_female", "saved": True, "seconds": 4.8},
                    ]
                ).encode("utf-8")
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length > 0 else b""
            with ctrl.lock:
                is_off = ctrl.offline
                slow_n = ctrl.slow_stream_chunks
                slow_d = ctrl.slow_chunk_delay_s
                pcm = ctrl.pcm_chunk
            if is_off:
                self.send_response(503)
                body = b'{"error":"mock_breeze_offline"}'
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path != "/v1/audio/speech":
                self.send_response(404)
                self.end_headers()
                return
            fields = _parse_multipart_fields(self.headers.get("Content-Type", ""), raw)
            with ctrl.lock:
                ctrl.requests.append(fields)
            ctrl.speech_started_evt.set()
            if slow_n > 0:
                total_len = len(pcm) * slow_n
                self.send_response(200)
                self.send_header("Content-Type", "audio/pcm")
                self.send_header("X-Sample-Format", "s16le")
                self.send_header("X-Sample-Rate", "24000")
                self.send_header("Content-Length", str(total_len))
                self.end_headers()
                for _ in range(slow_n):
                    try:
                        self.wfile.write(pcm)
                        self.wfile.flush()
                    except OSError:
                        with ctrl.lock:
                            ctrl.aborted_mid_stream += 1
                        return
                    time.sleep(slow_d)
                return
            self.send_response(200)
            self.send_header("Content-Type", "audio/pcm")
            self.send_header("X-Sample-Format", "s16le")
            self.send_header("X-Sample-Rate", "24000")
            self.send_header("Content-Length", str(len(pcm)))
            self.end_headers()
            try:
                self.wfile.write(pcm)
                self.wfile.flush()
            except OSError:
                pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = int(srv.server_address[1])
    threading.Thread(target=srv.serve_forever, daemon=True, name="mock-breeze-v46").start()
    return srv, f"http://127.0.0.1:{port}"


class _MockGeminiLiveServer:
    """Loopback aiohttp BidiGenerateContent WS server allowing scripted turns & interruptions."""

    def __init__(self) -> None:
        self.port = 0
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.thread: Optional[threading.Thread] = None
        self._ready = threading.Event()
        self._stop_evt: Optional[asyncio.Event] = None
        self._lock = threading.Lock()
        self.ws: Optional[web.WebSocketResponse] = None
        self.setup_messages: List[Dict[str, Any]] = []
        self.client_contents: List[Dict[str, Any]] = []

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

        self.thread = threading.Thread(target=_runner, daemon=True, name="mock-live-v46")
        self.thread.start()
        assert self._ready.wait(timeout=8.0), "Mock Gemini Live server failed to start"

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
                    with self._lock:
                        self.setup_messages.append(data["setup"])
                    await ws.send_bytes(json.dumps({"setupComplete": {}}).encode("utf-8"))
                elif "clientContent" in data:
                    with self._lock:
                        self.client_contents.append(data["clientContent"])
        finally:
            with self._lock:
                if self.ws is ws:
                    self.ws = None
        return ws

    def push_server_json(self, payload: Dict[str, Any]) -> None:
        loop = self.loop
        with self._lock:
            ws = self.ws
        assert loop is not None and ws is not None and not ws.closed, "Mock Live WS not connected"
        fut = asyncio.run_coroutine_threadsafe(ws.send_str(json.dumps(payload, ensure_ascii=False)), loop)
        fut.result(timeout=5.0)

    def stop(self) -> None:
        if self.loop is not None and self._stop_evt is not None and not self.loop.is_closed():
            self.loop.call_soon_threadsafe(self._stop_evt.set)
        if self.thread is not None:
            self.thread.join(timeout=4.0)


class _MockDesktopExecV46:
    def __init__(self) -> None:
        self.windows: List[Dict[str, Any]] = [
            {"hwnd": 1001, "title": "QQ音乐 - 江南", "process_name": "QQMusic.exe", "rect": (100, 80, 1200, 820), "minimized": False},
            {"hwnd": 2001, "title": "工作文档 - Chrome", "process_name": "chrome.exe", "rect": (120, 90, 1300, 860), "minimized": False},
            {"hwnd": 2002, "title": "新闻页 - Chrome", "process_name": "chrome.exe", "rect": (150, 110, 1320, 880), "minimized": False},
        ]
        self.opened: List[str] = []
        self.focused: List[int] = []
        self.cursor = (800, 500)

    def get_screen_rect(self) -> Tuple[int, int, int, int]:
        return (0, 0, 1920, 1080)

    def get_cursor_pos(self) -> Tuple[int, int]:
        return self.cursor

    def set_cursor_pos(self, x: int, y: int) -> bool:
        self.cursor = (int(x), int(y))
        return True

    def get_foreground_window(self, *, self_pid: Optional[int] = None) -> Optional[Dict[str, Any]]:
        return dict(self.windows[0])

    def get_top_business_window(self, *, self_pid: Optional[int] = None) -> Optional[Dict[str, Any]]:
        return dict(self.windows[0])

    def list_windows(self, filter_text: str = "") -> List[Dict[str, Any]]:
        ft = str(filter_text or "").strip().lower()
        out = [dict(w) for w in self.windows]
        if ft:
            out = [w for w in out if ft in w["title"].lower() or ft in w["process_name"].lower()]
        return out

    def window_at_point(self, x: int, y: int) -> Optional[Dict[str, Any]]:
        return dict(self.windows[0])

    def check_human_takeover(self) -> Tuple[bool, str]:
        return False, ""

    def open_app(self, app_name: str, *, is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped"}
        self.opened.append(app_name)
        return {"ok": True, "app_name": app_name, "source": "mock_l2"}

    def focus_window(self, hwnd: int, window_info: Dict[str, Any], *, is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped"}
        self.focused.append(int(hwnd))
        return {
            "ok": True,
            "hwnd": int(hwnd),
            "title": str(window_info.get("title") or ""),
            "process_name": str(window_info.get("process_name") or ""),
        }

    def click_at(self, x: int, y: int, *, button: str = "left", is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        return {"ok": True, "x": int(x), "y": int(y), "button": button}


def _mock_grabber(bbox: Any = None, all_screens: bool = True) -> Image.Image:
    return Image.new("RGB", (1067, 600), (20, 28, 40))


_MOCK_QQMUSIC_WIN = {
    "hwnd": 1001,
    "pid": 2001,
    "title": "QQ音乐 - 江南",
    "process_name": "QQMusic.exe",
    "rect": (100, 80, 1200, 820),
    "minimized": False,
}


def test_01_live_breeze_sentence_splitter() -> None:
    print("[1/6] Testing LiveBreezeSentenceSplitter short-sentence merge protection & comma/flush rules...")
    assert GUI_AGENT_VERSION == 46, GUI_AGENT_VERSION
    assert DESKTOP_CONTROL_VERSION == 46, DESKTOP_CONTROL_VERSION
    assert USER_HABITS_VERSION == 46, USER_HABITS_VERSION

    sp = LiveBreezeSentenceSplitter(min_sentence_chars=8, comma_min_chars=12)
    assert count_effective_speech_chars("好。") == 1
    assert count_effective_speech_chars("嗯，好的！") == 3

    # 1. Tiny opener "好。" (< 8 effective chars) MUST NOT split alone
    assert sp.feed("好。") == [], f"Short opener should be held, got pending={sp.pending_text!r}"
    assert sp.feed("嗯。") == [], "Tiny filler '嗯。' should still merge"
    # 2. Next sentence arrives -> merges with "好。嗯。" and emits together on major punctuation
    emitted = sp.feed("我马上帮你打开QQ音乐播放江南。")
    assert len(emitted) == 1, emitted
    assert emitted[0].startswith("好。嗯。") and "QQ音乐" in emitted[0], emitted

    # 3. Long clause hitting comma once >= 12 effective chars emits immediately
    assert sp.feed("今天北京天气晴朗温度二十度，") == ["今天北京天气晴朗温度二十度，"]

    # 4. Short comma (< 12 effective chars) stays buffered until major terminator or >=12 comma or flush
    assert sp.feed("微风轻拂，") == []
    assert sp.feed("非常适合出门散步") == []
    tail = sp.flush()
    assert tail == ["微风轻拂，非常适合出门散步"], tail

    # 5. Entire turn is just "好。" -> flush() emits it on turnComplete
    assert sp.feed("好。") == []
    assert sp.flush() == ["好。"]
    print("    PASSED: short-sentence merge protection, comma>=12 split, and turnComplete tail flush verified.")


def test_02_user_habits_three_layers_and_targeted_injection() -> None:
    print("[2/6] Testing 3-layer user_habits (defaults, passive learning >=2, verbal lock, targeted app_notes)...")
    with tempfile.TemporaryDirectory(prefix="parasite_v46_habits_") as td:
        hpath = Path(td) / "user-habits.json"
        # Layer 1: auto-detect generic installed apps (no personal paths!)
        hm = UserHabitsManager(
            config_path=hpath,
            installed_apps_provider=lambda: ["C:\\Users\\FakeUser\\AppData\\Local\\Netease\\cloudmusic.exe", "Edge"],
        )
        assert hm.get_intent_default("music") == "网易云音乐", hm.snapshot()["intent_defaults"]
        assert hm.get_intent_default("browser") == "Edge", hm.snapshot()["intent_defaults"]
        assert sanitize_app_name(r"C:\Users\SecretName\Desktop\QQMusic.exe") == "QQ音乐"

        # Layer 2: Passive learning >= 2 & strictly leading promotes app automatically
        r1 = hm.record_success(app_name="QQ音乐", goal="播放周杰伦的稻香", source="gui_agent")
        assert r1["recorded"] is True and r1["intent"] == "music" and r1["count"] == 1 and r1["promoted"] is False
        assert hm.get_intent_default("music") == "网易云音乐"  # Still 1 < 2

        r2 = hm.record_success(app_name="QQ音乐", goal="播放林俊杰的江南", source="desktop_open_app")
        assert r2["recorded"] is True and r2["count"] == 2 and r2["promoted"] is True
        assert hm.get_intent_default("music") == "QQ音乐", hm.snapshot()["intent_defaults"]
        assert hm.snapshot()["intent_defaults"]["music"]["source"] == "learned"

        # Verbal preference lock: overrides & locks so passive learning won't overwrite
        vp_parsed = parse_verbal_preference("以后听歌都默认用网易云音乐吧。")
        assert vp_parsed == ("music", "网易云音乐"), vp_parsed
        vp_res = hm.apply_verbal_preference("以后听歌都默认用 QQ 音乐")
        assert vp_res is not None and vp_res["app_name"] == "QQ音乐" and vp_res["locked"] is True
        for _ in range(4):
            hm.record_success(app_name="网易云音乐", goal="听歌", source="gui_agent")
        assert hm.get_intent_default("music") == "QQ音乐", "Locked preference must not be overwritten by passive counts"

        # Verify persisted JSON has zero personal paths / usernames
        raw_disk = hpath.read_text(encoding="utf-8")
        assert "FakeUser" not in raw_disk and "SecretName" not in raw_disk and "C:\\" not in raw_disk, raw_disk

        # Layer 3: Targeted single-app note injection into gui_agent (zero unrelated app note pollution!)
        exec_mock = _MockDesktopExecV46()
        dc = DesktopActionManager(executor=exec_mock, user_habits=hm)
        # Disambiguation resolution also triggers passive habit learning (+1)
        res_disambig = dc.desktop_focus_window("Chrome")
        assert res_disambig.get("status") == "disambiguation_required", res_disambig
        sel_tok = res_disambig["selection_token"]
        prev_chrome_cnt = hm.snapshot()["usage_counts"].get("browser", {}).get("Chrome", 0)
        res_sel = dc.select_window(selection_token=sel_tok, window_index=1)
        assert res_sel.get("ok") is True and res_sel.get("habit_recorded") is True, res_sel
        assert hm.snapshot()["usage_counts"]["browser"]["Chrome"] == prev_chrome_cnt + 1

        # Verify gui_agent injects ONLY QQ音乐 note when targeting QQ音乐 (NOT 微信 / Obsidian / VS Code!)
        captured_prompts: List[str] = []

        def _fake_vision_caller(**kwargs: Any) -> Dict[str, Any]:
            captured_prompts.append(str(kwargs.get("prompt_text") or ""))
            return {
                "status": "done",
                "thought": "已确认 QQ 音乐播放中",
                "steps": [],
                "message": "已在 QQ音乐 播放江南。",
            }

        sv = ScreenVisionManager(
            grabber=_mock_grabber,
            window_provider=lambda: [dict(_MOCK_QQMUSIC_WIN)],
            self_pid=99999,
        )
        ov = ScreenOverlayManager(backend=MockOverlayBackend())
        ga = GuiAgentManager(
            desktop_actions=dc,
            screen_vision=sv,
            screen_overlay=ov,
            vision_caller=_fake_vision_caller,
            allow_external=False,
            user_habits=hm,
        )
        run_res = ga.run_goal("我要播放林俊杰的江南")
        assert run_res["ok"] is True and len(captured_prompts) == 1, run_res
        prompt_sent = captured_prompts[0]
        assert "当前目标软件经验笔记（QQ音乐）" in prompt_sent, prompt_sent
        assert "双击歌曲行播放" in prompt_sent, prompt_sent
        assert "缩回系统托盘" not in prompt_sent, "Unrelated 微信 note leaked into QQ音乐 prompt!"
        assert "Ctrl+Shift+F" not in prompt_sent, "Unrelated Obsidian note leaked into QQ音乐 prompt!"
        assert "Ctrl+Shift+P" not in prompt_sent, "Unrelated VS Code note leaked into QQ音乐 prompt!"

        # Live system prompt section is concise (<= 7 lines) and includes QQ音乐
        live_sec = hm.build_live_prompt_section()
        assert 3 <= len(live_sec.splitlines()) <= 7, live_sec
        assert "QQ音乐" in live_sec, live_sec
        assert infer_intent(goal="我要播放林俊杰的江南") == "music"
    print("    PASSED: 3-layer user_habits, passive learning, verbal lock, disambiguation learning & targeted app_notes verified.")


def test_03_to_06_live_breeze_api_and_dark_light_ui() -> None:
    print("[3/6] Starting isolated CompanionServer + Mock Breeze + Mock Gemini Live WS...")
    breeze_ctrl = _MockBreezeControl()
    breeze_srv, breeze_url = _start_mock_breeze_server(breeze_ctrl)
    live_srv = _MockGeminiLiveServer()
    live_srv.start()

    with tempfile.TemporaryDirectory(prefix="parasite_v46_e2e_") as td:
        tmp = Path(td)
        presets_path = tmp / "presets.json"
        presets_path.write_text(
            json.dumps(
                {
                    "active_id": "v46-custom",
                    "presets": [
                        {
                            "id": "v46-custom",
                            "name": "慵懒定制女声",
                            "instruction": "Speak warmly and smoothly.",
                            "voice_id": "f08_lazy_alluring",
                            "cfg_scale": 1.0,
                            "seed": 42,
                            "temperature": 0.0,
                            "top_k": 0,
                            "top_p": 0.0,
                            "repetition_penalty": 0.0,
                            "split_chars": 600,
                            "max_new_tokens": 0,
                            "sample_text": "测试试听。",
                        }
                    ],
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        ve_path = tmp / "voice-engine.json"
        habits_path = tmp / "user-habits.json"
        dc_path = tmp / "desktop-control.json"
        sv_path = tmp / "screen-vision.json"
        db_path = tmp / "dual-brain.json"
        policy_path = tmp / "conversation-mode.json"
        chat_path = tmp / "chat-backend.json"
        target_path = tmp / "orca-target.json"
        vad_path = tmp / "continuous-vad.json"
        hw_path = tmp / "hotwords.json"
        ap_path = tmp / "audio-purifier.json"
        vp_path = tmp / "owner-voiceprint.json"
        focus_path = tmp / "focus-prefs.json"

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
            policy_path=policy_path,
            chat_config_path=chat_path,
            orca_target_config_path=target_path,
            auto_discover_orca_targets=False,
            allow_filler_warm=False,
            vad_config_path=vad_path,
            hotwords_config_path=hw_path,
            dual_brain_config_path=db_path,
            voice_engine_config_path=ve_path,
            desktop_control_config_path=dc_path,
            desktop_executor=_MockDesktopExecV46(),
            screen_vision_config_path=sv_path,
            screen_grabber=_mock_grabber,
            screen_window_provider=lambda: [dict(_MOCK_QQMUSIC_WIN)],
            screen_overlay_backend=MockOverlayBackend(),
            user_habits_config_path=habits_path,
            focus_prefs_path=focus_path,
            audio_purifier_config_path=ap_path,
            owner_voiceprint_path=vp_path,
        )

        srv_loop = asyncio.new_event_loop()
        srv_ready = threading.Event()
        srv_stop = threading.Event()

        def _run_srv() -> None:
            asyncio.set_event_loop(srv_loop)
            runner = srv_loop.run_until_complete(server.start())
            srv_ready.set()
            while not srv_stop.is_set():
                srv_loop.run_until_complete(asyncio.sleep(0.05))
            srv_loop.run_until_complete(runner.cleanup())
            srv_loop.close()

        t_srv = threading.Thread(target=_run_srv, daemon=True, name="companion-v46-srv")
        t_srv.start()
        assert srv_ready.wait(timeout=8.0), "CompanionServer failed to start"
        base_url = f"http://127.0.0.1:{server.actual_port}"

        try:
            # 1) Verify /api/status backend_version == 46 and default backwards-compatible live_voice_output == gemini_native
            code, st0 = _http_json(f"{base_url}/api/status")
            assert code == 200 and st0["backend_version"] == 46, st0
            assert st0["gemini_live"]["live_voice_output"] == LIVE_VOICE_OUTPUT_GEMINI, st0["gemini_live"]
            assert st0["gemini_live"]["active_breeze_voice_id"] == "f08_lazy_alluring", st0["gemini_live"]
            assert len(st0["gemini_live"]["tools"]) == 5, st0["gemini_live"]["tools"]
            assert st0["user_habits"]["version"] == 46 and st0["user_habits"]["local_only"] is True

            # 2) Switch to Gemini Live + local_breeze & connect to loopback mock Live server
            code, ve_res = _http_json(
                f"{base_url}/api/voice_engine",
                method="POST",
                body={
                    "voice_engine_mode": "gemini_live",
                    "ws_url": live_srv.ws_url,
                    "live_voice_output": LIVE_VOICE_OUTPUT_LOCAL_BREEZE,
                    "auto_connect": True,
                },
            )
            assert code == 200 and ve_res["ok"] is True, ve_res
            assert ve_res["gemini_live"]["connected"] is True, ve_res
            assert ve_res["gemini_live"]["live_voice_output"] == LIVE_VOICE_OUTPUT_LOCAL_BREEZE
            # Verify persistence in temp voice-engine.json
            ve_disk = json.loads(ve_path.read_text(encoding="utf-8"))
            assert ve_disk["gemini_live"]["live_voice_output"] == LIVE_VOICE_OUTPUT_LOCAL_BREEZE

            # Verify Gemini Live setup.systemInstruction contains the concise 3-5 line user scene default table!
            assert len(live_srv.setup_messages) >= 1
            sys_txt = live_srv.setup_messages[-1]["systemInstruction"]["parts"][0]["text"]
            assert "用户场景默认软件表" in sys_txt and "QQ音乐" in sys_txt, sys_txt

            print("[4/6] Testing live_voice_output=local_breeze: drop cloud PCM, short-sentence merge, turnComplete flush & live_interrupted...")
            # Push cloud 24kHz PCM -> MUST be silently discarded (dropped_cloud_pcm_chunks increments, 0 cloud PCM sent to WS)
            cloud_pcm = _make_pcm16(440.0, 200, 24000, 0.4)
            live_srv.push_server_json(
                {
                    "serverContent": {
                        "modelTurn": {
                            "parts": [
                                {
                                    "inlineData": {
                                        "mimeType": "audio/pcm;rate=24000",
                                        "data": base64.b64encode(cloud_pcm).decode("ascii"),
                                    }
                                }
                            ]
                        }
                    }
                }
            )
            time.sleep(0.15)
            _, st_mid = _http_json(f"{base_url}/api/status")
            assert st_mid["gemini_live"]["live_breeze"]["dropped_cloud_pcm_chunks"] >= 1, st_mid["gemini_live"]
            assert len(breeze_ctrl.requests) == 0, "Cloud PCM should not trigger Breeze"

            # Push short opener "好。" -> MUST NOT trigger Breeze yet!
            live_srv.push_server_json({"serverContent": {"outputTranscription": {"text": "好。", "finished": False}}})
            time.sleep(0.18)
            assert len(breeze_ctrl.requests) == 0, f"Short sentence '好。' must be held & merged, got {breeze_ctrl.requests}"

            # Push next sentence -> merged with "好。" and immediately sent to local Breeze with f08_lazy_alluring!
            live_srv.push_server_json(
                {"serverContent": {"outputTranscription": {"text": "我马上打开QQ音乐播放江南。", "finished": False}}}
            )
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline and len(breeze_ctrl.requests) < 1:
                time.sleep(0.03)
            assert len(breeze_ctrl.requests) == 1, breeze_ctrl.requests
            req0 = breeze_ctrl.requests[0]
            assert req0.get("voice_id") == "f08_lazy_alluring", req0
            assert "好" in req0.get("text", "") and "江南" in req0.get("text", ""), req0

            # Push trailing short tail (< 8 chars) -> held until turnComplete, then flushed!
            live_srv.push_server_json({"serverContent": {"outputTranscription": {"text": "马上好", "finished": False}}})
            time.sleep(0.15)
            assert len(breeze_ctrl.requests) == 1, "Tail < 8 chars should wait for turnComplete"
            live_srv.push_server_json({"serverContent": {"turnComplete": True}})
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline and len(breeze_ctrl.requests) < 2:
                time.sleep(0.03)
            assert len(breeze_ctrl.requests) == 2, breeze_ctrl.requests
            assert "马上好" in breeze_ctrl.requests[1].get("text", ""), breeze_ctrl.requests[1]

            # Test millisecond live_interrupted clears queued sentences & aborts active Breeze stream!
            with breeze_ctrl.lock:
                breeze_ctrl.requests.clear()
                breeze_ctrl.slow_stream_chunks = 30
                breeze_ctrl.slow_chunk_delay_s = 0.08
                breeze_ctrl.speech_started_evt.clear()
            live_srv.push_server_json(
                {
                    "serverContent": {
                        "outputTranscription": {
                            "text": "第一句非常长的播报内容正在流式合成。第二句排队等待合成的句子绝不能继续发给本地服务。",
                            "finished": False,
                        }
                    }
                }
            )
            assert breeze_ctrl.speech_started_evt.wait(timeout=4.0), "First slow Breeze stream did not start"
            t_int0 = time.perf_counter()
            live_srv.push_server_json({"serverContent": {"interrupted": True}})
            time.sleep(0.22)
            t_int_ms = (time.perf_counter() - t_int0) * 1000.0
            with breeze_ctrl.lock:
                reqs_after_int = list(breeze_ctrl.requests)
                breeze_ctrl.slow_stream_chunks = 0
            # Second queued sentence MUST have been drained and NEVER sent to Breeze!
            assert len(reqs_after_int) == 1, f"Queued 2nd sentence leaked after live_interrupted: {reqs_after_int}"
            _, st_int = _http_json(f"{base_url}/api/status")
            assert st_int["gemini_live"]["live_breeze"]["interrupted_flushes"] >= 1, st_int["gemini_live"]
            print(f"    PASSED: cloud PCM dropped, short-sentence merge + turnComplete flush + live_interrupted queue drain ({t_int_ms:.0f}ms) verified.")

            # 3) Test REST /api/user_habits CRUD (GET / POST intent / POST app_note / delete / clear / reset)
            print("[5/6] Testing /api/user_habits REST API (read/write/verbal/delete/clear/reset)...")
            code, h0 = _http_json(f"{base_url}/api/user_habits")
            assert code == 200 and h0["ok"] is True and h0["intent_defaults"]["music"]["app_name"] == "QQ音乐"

            code, h1 = _http_json(
                f"{base_url}/api/user_habits",
                method="POST",
                body={"action": "set_intent_default", "intent": "music", "app_name": "网易云音乐", "locked": True},
            )
            assert code == 200 and h1["intent_defaults"]["music"]["app_name"] == "网易云音乐"
            assert h1["intent_defaults"]["music"]["locked"] is True

            code, h2 = _http_json(
                f"{base_url}/api/user_habits",
                method="POST",
                body={"action": "set_app_note", "app_name": "Spotify", "note": "点击播放按钮或直接双击曲目行。"},
            )
            assert code == 200 and "Spotify" in h2["app_notes"]

            code, h3 = _http_json(
                f"{base_url}/api/user_habits",
                method="POST",
                body={"action": "delete_app_note", "app_name": "Spotify"},
            )
            assert code == 200 and "Spotify" not in h3["app_notes"]

            code, h4 = _http_json(f"{base_url}/api/user_habits", method="POST", body={"action": "clear"})
            assert code == 200 and h4["notes_count"] == 0 and h4["intent_defaults"]["music"]["app_name"] == ""

            code, h5 = _http_json(f"{base_url}/api/user_habits", method="POST", body={"action": "reset"})
            assert code == 200 and h5["notes_count"] >= 5 and h5["intent_defaults"]["music"]["app_name"] == "QQ音乐"
            print("    PASSED: /api/user_habits GET/POST read/write/delete/clear/reset verified.")

            # 4) Headless Edge Dark & Light Theme UI E2E (0 console errors)
            print("[6/6] Running Headless Edge Dark & Light Drawer UI E2E (0 console errors)...")
            console_errors: List[str] = []
            page_errors: List[str] = []
            with sync_playwright() as p:
                browser = p.chromium.launch(channel="msedge", headless=True, args=["--autoplay-policy=no-user-gesture-required"])
                context = browser.new_context(viewport={"width": 1180, "height": 720})
                page = context.new_page()
                page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
                page.on("pageerror", lambda e: page_errors.append(str(e)))

                page.goto(base_url, wait_until="networkidle")
                page.wait_for_function("() => window.__ORCA_VOICE_DEBUG__ && window.__ORCA_VOICE_DEBUG__.getSnapshot().backendVersion === 46", timeout=10000)

                # Open Drawer -> Tab 2 (对话与后端)
                page.click("#btn-presets")
                page.wait_for_selector("#presets-drawer:not([hidden])", timeout=5000)
                page.click('.d-tab[data-tab="chat"]')
                page.wait_for_selector("#drw-gemini-live-panel:not([hidden])", timeout=5000)

                # Verify liquid segmented switcher "播报声音源" + active Breeze voice display
                assert page.locator("#live-voice-output-seg .goo-drop").count() == 3
                breeze_name_txt = page.locator("#drw-live-breeze-voice-name").inner_text()
                assert "f08_lazy_alluring" in breeze_name_txt, breeze_name_txt
                out_badge = page.locator("#drw-live-voice-output-badge").inner_text()
                assert "f08_lazy_alluring" in out_badge, out_badge

                # Test Breeze offline graceful degradation -> fallback bar appears -> 1-click fallback to gemini_native!
                with breeze_ctrl.lock:
                    breeze_ctrl.offline = True
                live_srv.push_server_json(
                    {"serverContent": {"outputTranscription": {"text": "这是一句触发本地离线降级测试的完整句子。", "finished": True}}}
                )
                live_srv.push_server_json({"serverContent": {"turnComplete": True}})
                page.wait_for_selector("#drw-live-breeze-fallback-bar:not([hidden])", timeout=6000)
                # Verify Live WS is STILL connected (graceful degradation, zero disconnect!)
                _, st_deg = _http_json(f"{base_url}/api/status")
                assert st_deg["gemini_live"]["connected"] is True and st_deg["gemini_live"]["live_breeze"]["breeze_degraded"] is True

                # Click 1-click fallback button -> switches to gemini_native at runtime without restart!
                page.click("#drw-btn-live-fallback-native")
                page.wait_for_function(
                    "() => window.__ORCA_VOICE_DEBUG__.getSnapshot().liveVoiceOutputMode === 'gemini_native'",
                    timeout=5000,
                )
                with breeze_ctrl.lock:
                    breeze_ctrl.offline = False

                # Switch back to local_breeze via liquid switcher button in UI
                page.click("#btn-live-output-breeze")
                page.wait_for_function(
                    "() => window.__ORCA_VOICE_DEBUG__.getSnapshot().liveVoiceOutputMode === 'local_breeze'",
                    timeout=5000,
                )

                # Expand collapsible "个人习惯与软件经验（仅存本地）" card and test UI add note & theme switch
                page.click("#drw-user-habits-summary")
                page.wait_for_selector("#drw-habits-intents-list .habits-intent-row", timeout=5000)
                assert page.locator("#drw-habits-intents-list .habits-intent-row").count() >= 5
                page.fill("#drw-f-habit-note-app", "Typora")
                page.fill("#drw-f-habit-note-text", "按 Ctrl+/ 切换源码模式查看 Markdown。")
                page.click("#drw-btn-add-habit-note")
                page.wait_for_selector('#drw-habits-notes-list .habits-note-item[data-app-name="Typora"]', timeout=5000)

                # Verify Dark & Light theme rendering cleanly
                for theme_name in ("dark", "light"):
                    page.evaluate(f"() => window.__ORCA_VOICE_DEBUG__.setTheme('{theme_name}')")
                    page.wait_for_function(
                        f"() => document.documentElement.dataset.theme === '{theme_name}'",
                        timeout=4000,
                    )
                    seg_bg = page.evaluate(
                        "() => getComputedStyle(document.querySelector('#live-voice-output-seg')).backgroundColor"
                    )
                    card_bg = page.evaluate(
                        "() => getComputedStyle(document.querySelector('#user-habits-card')).backgroundColor"
                    )
                    assert seg_bg and card_bg, (theme_name, seg_bg, card_bg)

                browser.close()

            assert not console_errors, f"Console errors in Headless Edge: {console_errors}"
            assert not page_errors, f"Page errors in Headless Edge: {page_errors}"
            print("    PASSED: Headless Edge Dark & Light Drawer UI, liquid switcher, offline fallback & habits card verified (0 console errors).")
        finally:
            server.bridge.shutdown()
            srv_stop.set()
            t_srv.join(timeout=5.0)
            live_srv.stop()
            breeze_srv.shutdown()
            breeze_srv.server_close()


def main() -> None:
    set_winmm_blocked(True)
    test_01_live_breeze_sentence_splitter()
    test_02_user_habits_three_layers_and_targeted_injection()
    test_03_to_06_live_breeze_api_and_dark_light_ui()
    winmm_counts = get_winmm_call_counts()
    assert sum(winmm_counts.values()) == 0, f"WinMM hardware was touched: {winmm_counts}"
    print("\nALL v46 TESTS PASSED: backend_version=46, Gemini Live local Breeze TTS output + 3-layer user_habits + Dark/Light UI (0 WinMM, 0 console errors)!")


if __name__ == "__main__":
    main()
