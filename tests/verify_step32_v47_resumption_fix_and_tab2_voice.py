"""Isolated unit, loopback WebSocket/HTTP, & Headless Edge Dark/Light E2E regression suite
for parasite v47 (backend_version=47):
  1) Root-cause fix for stale `sessionResumption.handle` handshake rejection:
     a) Config changes (`voice_name`, `model`, `thinking_level`, `system_prompt` / `systemInstruction`)
        proactively call `clear_resumption_handle(reason="config_changed")` — including when
        `VoiceEngineManager.update()` mutates `GeminiLiveConfig` in-place — ensuring fresh clean
        sessions without stale handles.
     b) Handshake rejection before `setupComplete` while carrying a stale handle (e.g. server closes
        with 1008 / 1011 or sends error before `setupComplete`) automatically clears the stale handle
        (`stale_handle_cleared_count += 1`, `last_stale_handle_reason`), avoids miscounting as
        `idle_disconnect`, and immediately performs a single clean retry without a handle (never loops).
     c) `session_resumption` snapshot and `/api/status` expose `stale_handle_cleared_count` &
        `last_stale_handle_reason`.
  2) Drawer Tab 2 real-time synced "当前本地 Breeze 音色" dropdown + optional 1-click audition button:
     - Hidden when `live_voice_output === 'gemini_native'`, visible when `'local_breeze'`.
     - Populated with the exact same local Breeze saved voice list as Tab 1 (`#f-voice-id`).
     - Selecting a voice in Tab 2 updates backend active preset & syncs Tab 1 in real time WITHOUT
       disconnecting/reconnecting Gemini Live; saving/changing in Tab 1 syncs back to Tab 2.
     - Dark & Light theme CSS verified clean (`background-repeat: no-repeat`, zero wavy lines),
       0 console errors, 0 page errors, 0 WinMM calls, 0 real network requests.
"""

from __future__ import annotations

import asyncio
import http.server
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

from desktop_actions import NullBlockedDesktopExecutor  # noqa: E402
from gemini_live_client import (  # noqa: E402
    GeminiLiveClient,
    GeminiLiveConfig,
    LIVE_VOICE_OUTPUT_GEMINI,
    LIVE_VOICE_OUTPUT_LOCAL_BREEZE,
)
from mic_winmm import get_winmm_call_counts, set_winmm_blocked  # noqa: E402
from screen_overlay import MockOverlayBackend  # noqa: E402
from server import CompanionServer  # noqa: E402


def _make_pcm16(freq_hz: float = 240.0, duration_ms: int = 160, rate: int = 24000, amp: float = 0.25) -> bytes:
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


def _wait_until(pred: Callable[[], bool], *, timeout_s: float = 6.0, interval_s: float = 0.025, msg: str = "timeout") -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if pred():
            return
        time.sleep(interval_s)
    raise AssertionError(msg)


class _MockBreezeV47:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.requests: List[Dict[str, str]] = []
        self.pcm = _make_pcm16(260.0, 140, 24000, 0.25)
        self.voices = [
            {"id": "f08_lazy_alluring", "saved": True, "seconds": 6.4},
            {"id": "orca_clear_female", "saved": True, "seconds": 4.8},
            {"id": "f03_elegant_sister", "saved": True, "seconds": 5.2},
        ]


def _start_mock_breeze(ctrl: _MockBreezeV47) -> Tuple[http.server.ThreadingHTTPServer, str]:
    class _Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            if self.path == "/health":
                body = json.dumps({"status": "ok", "sample_rate": 24000, "ws_port": 0}).encode("utf-8")
            elif self.path == "/v1/voices":
                with ctrl.lock:
                    body = json.dumps(ctrl.voices).encode("utf-8")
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
            if self.path != "/v1/audio/speech":
                self.send_response(404)
                self.end_headers()
                return
            fields = _parse_multipart_fields(self.headers.get("Content-Type", ""), raw)
            with ctrl.lock:
                ctrl.requests.append(fields)
                pcm = ctrl.pcm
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
    threading.Thread(target=srv.serve_forever, daemon=True, name="mock-breeze-v47").start()
    return srv, f"http://127.0.0.1:{port}"


class _MockGeminiLiveResumptionServer:
    """Loopback mock BidiGenerateContent server that can reject stale handles before setupComplete."""

    def __init__(self) -> None:
        self.port = 0
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.thread: Optional[threading.Thread] = None
        self._ready = threading.Event()
        self._stop_evt: Optional[asyncio.Event] = None
        self._lock = threading.Lock()
        self.ws: Optional[web.WebSocketResponse] = None
        self.connection_count: int = 0
        self.setup_messages: List[Dict[str, Any]] = []
        # Stale-handle rejection controls
        self.reject_handles: set[str] = set()
        self.reject_close_code: int = 1008
        self.reject_all_handshakes: bool = False
        self.reject_with_json_error: bool = False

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

        self.thread = threading.Thread(target=_runner, daemon=True, name="mock-live-v47")
        self.thread.start()
        assert self._ready.wait(timeout=8.0), "Mock Gemini Live v47 server failed to start"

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
            self.connection_count += 1
            self.ws = ws
        try:
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                data = json.loads(msg.data)
                if "setup" in data:
                    setup = data["setup"]
                    handle = str((setup.get("sessionResumption") or {}).get("handle") or "")
                    with self._lock:
                        self.setup_messages.append(setup)
                        should_reject = self.reject_all_handshakes or (bool(handle) and handle in self.reject_handles)
                        close_code = self.reject_close_code
                        json_err = self.reject_with_json_error
                    if should_reject:
                        if json_err:
                            await ws.send_str(json.dumps({"error": {"code": 400, "message": "Invalid or expired session handle"}}))
                        await ws.close(code=close_code, message=b"stale_resumption_handle")
                        break
                    await ws.send_str(json.dumps({"setupComplete": {}}))
        finally:
            with self._lock:
                if self.ws is ws:
                    self.ws = None
        return ws

    def push_json(self, payload: Dict[str, Any]) -> None:
        loop = self.loop
        with self._lock:
            ws = self.ws
        assert loop is not None and ws is not None and not ws.closed, "Mock Live WS not connected"
        fut = asyncio.run_coroutine_threadsafe(ws.send_str(json.dumps(payload, ensure_ascii=False)), loop)
        fut.result(timeout=5.0)

    def force_close(self, code: int = 1008) -> None:
        loop = self.loop
        with self._lock:
            ws = self.ws
        if loop is None or ws is None or ws.closed:
            return
        fut = asyncio.run_coroutine_threadsafe(ws.close(code=code), loop)
        fut.result(timeout=5.0)

    def stop(self) -> None:
        if self.loop is not None and self._stop_evt is not None and not self.loop.is_closed():
            self.loop.call_soon_threadsafe(self._stop_evt.set)
        if self.thread is not None:
            self.thread.join(timeout=4.0)


def test_01_config_change_proactively_clears_handle() -> None:
    print("[1/4] Testing proactive clear_resumption_handle(reason='config_changed') on voice/model/thinking/system_prompt changes...")
    live_srv = _MockGeminiLiveResumptionServer()
    live_srv.start()
    try:
        cfg = GeminiLiveConfig(
            ws_url=live_srv.ws_url,
            model="gemini-4-live",
            voice_name="Puck",
            thinking_level="minimal",
            system_prompt="Initial prompt A",
        )
        client = GeminiLiveClient(cfg, allow_external=False)
        ok, err = client.connect(timeout_s=5.0)
        assert ok, err

        # Verify all 4 config fields clear handle even when mutated IN-PLACE on the SAME GeminiLiveConfig object!
        cases = [
            ("voice_name", "Aoede", "handle_before_voice"),
            ("model", "gemini-3.8-live", "handle_before_model"),
            ("thinking_level", "low", "handle_before_thinking"),
            ("system_prompt", "Updated prompt B", "handle_before_sysprompt"),
        ]
        for attr, new_val, handle_val in cases:
            live_srv.push_json({"sessionResumptionUpdate": {"newHandle": handle_val, "resumable": True}})
            _wait_until(lambda: client.session_resumption_snapshot()["has_handle"] is True)
            # In-place mutation (exact pattern used by VoiceEngineManager.update()!)
            setattr(cfg, attr, new_val)
            client.update_config(cfg)
            sr = client.session_resumption_snapshot()
            assert sr["has_handle"] is False, f"{attr} mutation did NOT clear handle: {sr}"
            assert sr["last_handle_clear_reason"] == "config_changed", sr
            assert sr["stale_handle_cleared_count"] == 0, "Proactive config_changed must not inflate stale_handle_cleared_count"

            # Reconnect -> setup MUST NOT carry the old handle!
            client.disconnect()
            ok2, err2 = client.connect(timeout_s=5.0)
            assert ok2, err2
            last_setup = live_srv.setup_messages[-1]
            assert "handle" not in (last_setup.get("sessionResumption") or {}), (attr, last_setup)
            if attr == "voice_name":
                assert last_setup["generationConfig"]["speechConfig"]["voiceConfig"]["prebuiltVoiceConfig"]["voiceName"] == "Aoede"
            elif attr == "model":
                assert last_setup["model"] == "models/gemini-3.8-live"
            elif attr == "thinking_level":
                assert last_setup["generationConfig"]["thinkingConfig"]["thinkingLevel"] == "LOW"
            elif attr == "system_prompt":
                assert "Updated prompt B" in last_setup["systemInstruction"]["parts"][0]["text"]

        client.shutdown()
    finally:
        live_srv.stop()
    print("    PASSED: voice_name, model, thinking_level & system_prompt changes (even in-place) cleanly clear handle.")


def test_02_stale_handle_handshake_rejection_auto_clears_and_retries_once() -> None:
    print("[2/4] Testing stale handle rejection before setupComplete (1008/1011/error) -> auto-clear + single clean retry + no infinite loop...")
    live_srv = _MockGeminiLiveResumptionServer()
    live_srv.start()
    try:
        cleared_events: List[Tuple[str, int]] = []
        cfg = GeminiLiveConfig(ws_url=live_srv.ws_url, model="gemini-4-live", voice_name="Aoede")
        client = GeminiLiveClient(
            cfg,
            allow_external=False,
            on_stale_handle_cleared=lambda r, c: cleared_events.append((r, c)),
        )
        ok, err = client.connect(timeout_s=5.0)
        assert ok, err

        # 1) Receive handle, simulate real post-setup 1008 idle disconnect -> idle_disconnect_count=1, has_handle=True
        live_srv.push_json({"sessionResumptionUpdate": {"newHandle": "expired_handle_1008", "resumable": True}})
        _wait_until(lambda: client.session_resumption_snapshot()["has_handle"] is True)
        live_srv.force_close(code=1008)
        _wait_until(
            lambda: (not client.is_connected) and client.session_resumption_snapshot()["idle_disconnect_count"] == 1,
            msg="Client did not disconnect with idle_disconnect_count=1 after 1008",
        )
        assert client.session_resumption_snapshot()["has_handle"] is True

        # Now server rejects `expired_handle_1008` with 1008 BEFORE setupComplete!
        live_srv.reject_handles.add("expired_handle_1008")
        live_srv.reject_close_code = 1008
        setups_before = len(live_srv.setup_messages)
        ok_retry, err_retry = client.connect(timeout_s=5.0)
        assert ok_retry and not err_retry, f"Auto-retry after stale handle 1008 failed: {err_retry}"
        assert client.is_connected is True
        # Exactly 2 setups sent: #1 carried stale handle (rejected), #2 clean without handle (accepted!)
        new_setups = live_srv.setup_messages[setups_before:]
        assert len(new_setups) == 2, new_setups
        assert new_setups[0]["sessionResumption"].get("handle") == "expired_handle_1008"
        assert "handle" not in new_setups[1]["sessionResumption"]

        sr1 = client.session_resumption_snapshot()
        assert sr1["stale_handle_cleared_count"] == 1, sr1
        assert "1008" in sr1["last_stale_handle_reason"], sr1
        assert sr1["idle_disconnect_count"] == 1, "Pre-setupComplete 1008 rejection must NOT inflate idle_disconnect_count"
        assert sr1["has_handle"] is False
        assert len(cleared_events) == 1 and cleared_events[0][1] == 1

        # 2) Repeat with server returning 1011 + JSON error before setupComplete
        live_srv.push_json({"sessionResumptionUpdate": {"newHandle": "expired_handle_1011", "resumable": True}})
        _wait_until(lambda: client.session_resumption_snapshot()["has_handle"] is True)
        client.disconnect(clear_handle=False)
        live_srv.reject_handles.add("expired_handle_1011")
        live_srv.reject_close_code = 1011
        live_srv.reject_with_json_error = True
        setups_before2 = len(live_srv.setup_messages)
        ok_retry2, err_retry2 = client.connect(timeout_s=5.0)
        assert ok_retry2 and not err_retry2, err_retry2
        new_setups2 = live_srv.setup_messages[setups_before2:]
        assert len(new_setups2) == 2, new_setups2
        assert new_setups2[0]["sessionResumption"].get("handle") == "expired_handle_1011"
        assert "handle" not in new_setups2[1]["sessionResumption"]
        sr2 = client.session_resumption_snapshot()
        assert sr2["stale_handle_cleared_count"] == 2, sr2
        assert sr2["last_stale_handle_reason"], sr2

        # 3) Anti-infinite-loop guard: server rejects ALL handshakes (even clean retry) -> stops after max 1 retry!
        live_srv.push_json({"sessionResumptionUpdate": {"newHandle": "doomed_handle", "resumable": True}})
        _wait_until(lambda: client.session_resumption_snapshot()["has_handle"] is True)
        client.disconnect(clear_handle=False)
        live_srv.reject_all_handshakes = True
        live_srv.reject_with_json_error = False
        live_srv.reject_close_code = 1008
        setups_before3 = len(live_srv.setup_messages)
        ok_fail, err_fail = client.connect(timeout_s=5.0)
        assert ok_fail is False and err_fail, "Expected failure when server rejects all handshakes"
        new_setups3 = live_srv.setup_messages[setups_before3:]
        assert len(new_setups3) == 2, f"Must attempt at most 1 initial + 1 retry (no infinite loop), got {len(new_setups3)}"
        assert client.session_resumption_snapshot()["stale_handle_cleared_count"] == 3

        client.shutdown()
    finally:
        live_srv.stop()
    print("    PASSED: 1008/1011 stale handle auto-clear + single clean retry + anti-loop guard verified.")


def test_03_and_04_companion_server_and_tab2_voice_ui() -> None:
    print("[3/4] Starting isolated CompanionServer (v47) + Mock Breeze + Mock Gemini Live WS...")
    breeze_ctrl = _MockBreezeV47()
    breeze_srv, breeze_url = _start_mock_breeze(breeze_ctrl)
    live_srv = _MockGeminiLiveResumptionServer()
    live_srv.start()

    with tempfile.TemporaryDirectory(prefix="parasite_v47_e2e_") as td:
        tmp = Path(td)
        presets_path = tmp / "presets.json"
        presets_path.write_text(
            json.dumps(
                {
                    "active_id": "v47-default",
                    "presets": [
                        {
                            "id": "v47-default",
                            "name": "v47 默认音色",
                            "instruction": "Speak clearly and naturally.",
                            "voice_id": "f08_lazy_alluring",
                            "cfg_scale": 1.0,
                            "seed": 42,
                            "temperature": 0.0,
                            "top_k": 0,
                            "top_p": 0.0,
                            "repetition_penalty": 0.0,
                            "split_chars": 600,
                            "max_new_tokens": 0,
                            "sample_text": "你好，这是 v47 音色试听。",
                        }
                    ],
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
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
            policy_path=tmp / "conversation-mode.json",
            chat_config_path=tmp / "chat-backend.json",
            orca_target_config_path=tmp / "orca-target.json",
            auto_discover_orca_targets=False,
            allow_filler_warm=False,
            vad_config_path=tmp / "continuous-vad.json",
            hotwords_config_path=tmp / "hotwords.json",
            dual_brain_config_path=tmp / "dual-brain.json",
            voice_engine_config_path=tmp / "voice-engine.json",
            desktop_control_config_path=tmp / "desktop-control.json",
            desktop_executor=NullBlockedDesktopExecutor(),
            screen_vision_config_path=tmp / "screen-vision.json",
            screen_grabber=lambda bbox=None, all_screens=True: Image.new("RGB", (640, 360), (20, 24, 32)),
            screen_window_provider=lambda: [],
            screen_overlay_backend=MockOverlayBackend(),
            user_habits_config_path=tmp / "user-habits.json",
            focus_prefs_path=tmp / "focus-prefs.json",
            audio_purifier_config_path=tmp / "audio-purifier.json",
            owner_voiceprint_path=tmp / "owner-voiceprint.json",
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

        t_srv = threading.Thread(target=_run_srv, daemon=True, name="companion-v47-srv")
        t_srv.start()
        assert srv_ready.wait(timeout=8.0), "CompanionServer v47 failed to start"
        base_url = f"http://127.0.0.1:{server.actual_port}"

        try:
            # 1) Verify backend_version >= 47 and session_resumption exposes stale_handle_cleared_count
            code, st0 = _http_json(f"{base_url}/api/status")
            assert code == 200 and st0["backend_version"] >= 47, st0
            assert "stale_handle_cleared_count" in st0["session_resumption"], st0["session_resumption"]
            assert st0["session_resumption"]["stale_handle_cleared_count"] == 0

            # 2) Connect Gemini Live -> save handle -> change voice_name to Aoede via API -> verify clean reconnect with NO stale handle!
            code, ve1 = _http_json(
                f"{base_url}/api/voice_engine",
                method="POST",
                body={
                    "voice_engine_mode": "gemini_live",
                    "ws_url": live_srv.ws_url,
                    "voice_name": "Puck",
                    "live_voice_output": LIVE_VOICE_OUTPUT_GEMINI,
                    "auto_connect": True,
                },
            )
            assert code == 200 and ve1["ok"] is True and ve1["gemini_live"]["connected"] is True, ve1
            live_srv.push_json({"sessionResumptionUpdate": {"newHandle": "puck_handle_must_be_cleared", "resumable": True}})
            _wait_until(lambda: _http_json(f"{base_url}/api/status")[1]["session_resumption"]["has_handle"] is True)
            live_srv.reject_handles.add("puck_handle_must_be_cleared")

            # Change voice_name to Aoede -> handle MUST be cleared before reconnect so server accepts on attempt 1!
            code, ve2 = _http_json(
                f"{base_url}/api/voice_engine",
                method="POST",
                body={"voice_name": "Aoede"},
            )
            assert code == 200 and ve2["ok"] is True and ve2["gemini_live"]["connected"] is True, ve2
            assert ve2["reconnected"] is True, ve2
            assert "handle" not in (live_srv.setup_messages[-1].get("sessionResumption") or {}), live_srv.setup_messages[-1]
            assert ve2["gemini_live"]["session_resumption"]["last_handle_clear_reason"] == "config_changed"

            # 3) Simulate stale handle rejection through CompanionServer API -> auto-clears & reconnects!
            live_srv.push_json({"sessionResumptionUpdate": {"newHandle": "server_stale_1008", "resumable": True}})
            _wait_until(lambda: _http_json(f"{base_url}/api/status")[1]["session_resumption"]["has_handle"] is True)
            live_srv.force_close(code=1008)
            _wait_until(lambda: _http_json(f"{base_url}/api/status")[1]["gemini_live"]["connected"] is False)
            live_srv.reject_handles.add("server_stale_1008")
            code, c_res = _http_json(f"{base_url}/api/gemini_live/connect", method="POST", body={})
            assert code == 200 and c_res["ok"] is True and c_res["gemini_live"]["connected"] is True, c_res
            _, st_after_rec = _http_json(f"{base_url}/api/status")
            assert st_after_rec["session_resumption"]["stale_handle_cleared_count"] == 1, st_after_rec["session_resumption"]

            # 4) Headless Edge Dark & Light Theme E2E: Tab 2 Local Breeze Voice Dropdown <-> Tab 1 Bidirectional Sync (NO Live reconnect!)
            print("[4/4] Running Headless Edge Dark & Light E2E for Tab 2 Local Breeze voice dropdown (0 Live reconnects, 0 console errors)...")
            console_errors: List[str] = []
            page_errors: List[str] = []
            with sync_playwright() as p:
                browser = p.chromium.launch(channel="msedge", headless=True, args=["--autoplay-policy=no-user-gesture-required"])
                context = browser.new_context(viewport={"width": 1180, "height": 720})
                page = context.new_page()
                page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
                page.on("pageerror", lambda e: page_errors.append(str(e)))

                page.goto(base_url, wait_until="networkidle")
                page.wait_for_function("() => window.__ORCA_VOICE_DEBUG__ && window.__ORCA_VOICE_DEBUG__.getSnapshot().backendVersion >= 47", timeout=10000)

                # Open Drawer -> Tab 2 (对话与后端)
                page.click("#btn-presets")
                page.wait_for_selector("#presets-drawer:not([hidden])", timeout=5000)
                page.wait_for_function("() => window.__ORCA_VOICE_DEBUG__.getSnapshot().voicesLoadedOnce === true", timeout=8000)
                page.click('.d-tab[data-tab="chat"]')
                page.wait_for_selector("#drw-gemini-live-panel:not([hidden])", timeout=5000)

                # While gemini_native is active, #drw-live-breeze-voice-row MUST be hidden!
                assert page.locator("#drw-live-breeze-voice-row").is_hidden(), "Tab 2 Breeze voice dropdown should be hidden in gemini_native mode"

                # Switch to "本地 Breeze 定制音色" -> dropdown appears & Live WS stays connected (0 reconnects!)
                live_conns_before = live_srv.connection_count
                live_setups_before = len(live_srv.setup_messages)
                page.click("#btn-live-output-breeze")
                page.wait_for_selector("#drw-live-breeze-voice-row:not([hidden])", timeout=5000)

                # Verify Tab 2 dropdown options match Tab 1 saved Breeze voices identically!
                opts_check = page.evaluate(
                    """() => {
                        const t1 = Array.from(document.getElementById('f-voice-id').options).map(o => o.value).filter(Boolean);
                        const t2 = Array.from(document.getElementById('drw-sel-live-breeze-voice').options).map(o => o.value).filter(Boolean);
                        const sel2 = document.getElementById('drw-sel-live-breeze-voice');
                        const cs = getComputedStyle(sel2);
                        const rect = sel2.getBoundingClientRect();
                        return {
                            t1, t2,
                            val1: document.getElementById('f-voice-id').value,
                            val2: sel2.value,
                            bgRepeat: cs.backgroundRepeat,
                            width: rect.width,
                            height: rect.height,
                        };
                    }"""
                )
                assert opts_check["t1"] == opts_check["t2"] == ["f08_lazy_alluring", "orca_clear_female", "f03_elegant_sister"], opts_check
                assert opts_check["val1"] == opts_check["val2"] == "f08_lazy_alluring", opts_check
                assert opts_check["bgRepeat"] == "no-repeat", f"Select chevron must not repeat/wave: {opts_check}"
                assert opts_check["width"] > 120 and opts_check["height"] >= 28, opts_check

                # Select "orca_clear_female" in Tab 2 dropdown -> real-time sync to Tab 1 + backend, NO Live disconnect!
                page.select_option("#drw-sel-live-breeze-voice", "orca_clear_female")
                page.wait_for_function(
                    "() => document.getElementById('f-voice-id').value === 'orca_clear_female' && document.getElementById('drw-live-breeze-voice-name').textContent.includes('orca_clear_female')",
                    timeout=6000,
                )
                _, st_tab2_sw = _http_json(f"{base_url}/api/status")
                assert st_tab2_sw["gemini_live"]["active_breeze_voice_id"] == "orca_clear_female", st_tab2_sw["gemini_live"]
                assert st_tab2_sw["gemini_live"]["connected"] is True
                assert live_srv.connection_count == live_conns_before, "Switching Tab 2 Breeze voice must NOT reconnect Live WS!"
                assert len(live_srv.setup_messages) == live_setups_before

                # Optional 1-click Audition button in Tab 2 -> triggers mock Breeze with orca_clear_female, NO Live disconnect!
                with breeze_ctrl.lock:
                    breeze_ctrl.requests.clear()
                page.click("#drw-btn-live-breeze-audition")
                _wait_until(lambda: len(breeze_ctrl.requests) >= 1, timeout_s=5.0, msg="Tab 2 audition button did not call Breeze")
                assert breeze_ctrl.requests[-1].get("voice_id") == "orca_clear_female", breeze_ctrl.requests
                assert live_srv.connection_count == live_conns_before

                # Reverse direction: Switch to Tab 1, pick "f03_elegant_sister" & save -> Tab 2 dropdown syncs automatically!
                page.click('.d-tab[data-tab="voice"]')
                page.wait_for_selector('.d-pane[data-pane="voice"]:not([hidden])', timeout=5000)
                assert page.locator("#f-voice-id").input_value() == "orca_clear_female"
                page.select_option("#f-voice-id", "f03_elegant_sister")
                page.click("#btn-save-preset")
                page.wait_for_function(
                    "() => document.getElementById('drw-sel-live-breeze-voice').value === 'f03_elegant_sister'",
                    timeout=6000,
                )
                page.click('.d-tab[data-tab="chat"]')
                page.wait_for_selector("#drw-live-breeze-voice-row:not([hidden])", timeout=5000)
                assert page.locator("#drw-sel-live-breeze-voice").input_value() == "f03_elegant_sister"
                assert "f03_elegant_sister" in page.locator("#drw-live-breeze-voice-name").inner_text()
                assert live_srv.connection_count == live_conns_before, "Tab 1 preset save must NOT reconnect Live WS!"

                # Light Theme verification: clean select styling, no-repeat, visible audition button
                page.evaluate("() => window.__ORCA_VOICE_DEBUG__.setTheme('light')")
                page.wait_for_function("() => document.documentElement.dataset.theme === 'light'", timeout=5000)
                light_check = page.evaluate(
                    """() => {
                        const sel = document.getElementById('drw-sel-live-breeze-voice');
                        const btn = document.getElementById('drw-btn-live-breeze-audition');
                        const cs = getComputedStyle(sel);
                        const rSel = sel.getBoundingClientRect();
                        const rBtn = btn.getBoundingClientRect();
                        return {
                            theme: document.documentElement.dataset.theme,
                            bgRepeat: cs.backgroundRepeat,
                            bgColor: cs.backgroundColor,
                            selW: rSel.width,
                            selH: rSel.height,
                            btnW: rBtn.width,
                            btnH: rBtn.height,
                        };
                    }"""
                )
                assert light_check["theme"] == "light" and light_check["bgRepeat"] == "no-repeat", light_check
                assert light_check["selW"] > 120 and light_check["btnW"] >= 36 and light_check["btnH"] >= 28, light_check

                # Switch back to gemini_native -> dropdown hides cleanly
                page.click("#btn-live-output-native")
                page.wait_for_selector("#drw-live-breeze-voice-row", state="hidden", timeout=5000)
                assert live_srv.connection_count == live_conns_before

                browser.close()

            assert console_errors == [], f"Console errors: {console_errors}"
            assert page_errors == [], f"Page errors: {page_errors}"
            print("    PASSED: Tab 2 <-> Tab 1 real-time Breeze voice dropdown sync, 1-click audition, Dark/Light clean UI, 0 Live reconnects, 0 console errors.")
        finally:
            server.bridge.shutdown()
            srv_stop.set()
            t_srv.join(timeout=6.0)
            live_srv.stop()
            breeze_srv.shutdown()
            breeze_srv.server_close()


def main() -> None:
    set_winmm_blocked(True)
    test_01_config_change_proactively_clears_handle()
    test_02_stale_handle_handshake_rejection_auto_clears_and_retries_once()
    test_03_and_04_companion_server_and_tab2_voice_ui()
    counts = get_winmm_call_counts()
    assert counts["enumerate"] == 0 and counts["open"] == 0, f"WinMM hardware calls detected: {counts}"
    print(
        "ALL PASSED: parasite v47 (backend_version=47) stale sessionResumption.handle auto-clear/retry, "
        "config_changed proactive clear, Tab 2 <-> Tab 1 real-time Breeze voice selector & Dark/Light UI, "
        "0 WinMM, 0 console errors!"
    )


if __name__ == "__main__":
    main()
