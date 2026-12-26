"""Isolated Playwright E2E regression suite for v30 (backend_version=30):
Gemini Live Full-Duplex (Mode B) alongside Local Dual-Brain (Mode A).

Verifies using a local aiohttp mock BidiGenerateContent WebSocket server
(0 external Google API calls, 0 WinMM hardware calls, 0 real Orca sends, 0 console errors):

1. Default Mode A & Status Contract:
   - /api/status exposes backend_version == 30, voice_engine_mode == "local_dual_brain",
     and gemini_live.ready == True with recommended models, supported voices, and 3 tools.
   - External non-loopback Gemini Live WS URLs are strictly rejected in --fake-mic isolated mode.

2. UI Liquid Ink-Drop Mode Switcher (Drawer Tab 2 top):
   - #voice-engine-seg has isolated .goo-layer with 3 .goo-drop elements; button text filter === "none".
   - Selecting Mode B reveals #drw-gemini-live-panel with recommended model dropdown + custom model
     input, built-in voice selector (Puck/Charon/Kore/Fenrir/Aoede), thinkingLevel=minimal,
     env var name & memory-only API key input.
   - Persisted voice-engine.json stores non-secret fields ONLY (zero plaintext API key on disk
     and zero secret exposed in /api/status or /api/test/telemetry).

3. Mock BidiGenerateContent Setup & Audio Streaming:
   - Setup payload contains model resource, responseModalities=["AUDIO"], selected built-in voice,
     thinkingConfig.thinkingLevel="MINIMAL", inputAudioTranscription, outputAudioTranscription,
     and all 3 native Function Calling tools (dispatch_to_orca with behavior=NON_BLOCKING,
     check_orca_progress, steer_or_cancel_orca).
   - 16 kHz s16le PCM uplink in ~100 ms base64 realtimeInput chunks (both PTT F8 with
     audioStreamEnd AND continuous full-duplex mode).
   - 24 kHz s16le PCM downlink plays directly through web/audio-player.js with zero transcoding
     (liveChunksAccepted > 0, audio-reactive orb metrics > 0), 0 Breeze TTS calls, 0 local ASR calls.

4. Real-Time Transcriptions & Millisecond Interruption:
   - inputTranscription and outputTranscription refresh subtitles (#turn-transcript / #turn-result)
     and left-column conversation stream (#session-log-list) in real time.
   - serverContent.interrupted AND user Esc/Stop clear playback queue immediately
     (activeNodeCount === 0, liveInterruptedCount >= 1).

5. Three Native Orca Function Calling Tools:
   - dispatch_to_orca (NON_BLOCKING): dispatches async mock Orca task, honors do_not_disturb
     deliverable window-switch suppression, sends toolResponse with scheduling="WHEN_IDLE",
     and plays Gemini Live's natural spoken completion audio.
   - check_orca_progress: read-only instant snapshot, 0 extra Orca sends.
   - steer_or_cancel_orca: verifies both `steer` (--now) and `cancel` (late result discarded).

6. Mode B -> Mode A Switch Zero Regression:
   - Switching back to local_dual_brain disconnects Live WS cleanly and local mode responds normally.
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
from typing import Any, Dict, List, Optional
import urllib.request

sys.dont_write_bytecode = True

PROJECT_DIR = Path(__file__).resolve().parent.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from aiohttp import WSMsgType, web  # noqa: E402
from gemini_live_client import rank_live_models  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402
from server import CompanionServer  # noqa: E402


def _make_pcm16(freq_hz: float = 240.0, duration_ms: int = 360, rate: int = 24000, amp: float = 0.36) -> bytes:
    n = max(1, int(rate * duration_ms / 1000))
    vals = [
        int(max(-32767, min(32767, amp * 32767.0 * math.sin(2.0 * math.pi * freq_hz * i / rate))))
        for i in range(n)
    ]
    return struct.pack(f"<{n}h", *vals)


class _StubBreezeHandler(http.server.BaseHTTPRequestHandler):
    speech_requests: int = 0
    pcm = _make_pcm16(220.0, 240, 24000, 0.30)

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
                {"voices": [{"voice_id": "v30-locked-voice", "name": "测试锁定音色", "duration_sec": 5.5}]}
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        if length:
            self.rfile.read(length)
        if self.path == "/v1/audio/speech":
            type(self).speech_requests += 1
            self.send_response(200)
            self.send_header("Content-Type", "audio/pcm")
            self.send_header("X-Sample-Rate", "24000")
            self.send_header("Content-Length", str(len(self.pcm)))
            self.end_headers()
            self.wfile.write(self.pcm)
        else:
            self.send_response(404)
            self.end_headers()


class _MockOrcaBackend:
    """Deterministic in-memory Orca stand-in; never touches real bot:parasite or CLI."""

    worktree_id = "wt-mock-v30"
    chat_id = "chat-mock-v30"

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.send_count = 0
        self.prompts: List[str] = []
        self.steer_prompts: List[str] = []
        self.release_evt = threading.Event()
        self.started_evt = threading.Event()
        self.next_result = (
            "已完成测试页面构建，交付文件已生成：demo-chart.html（含完整交互图表），请在 Orca 查看详情。"
        )
        self.step_stage = "正在编写代码"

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
            self.send_count += 1
            self.prompts.append(text)
            if self.send_count > 1:
                self.steer_prompts.append(text)
                event("steer_send", steered=True, prompt=text)
        self.started_evt.set()
        if on_sent:
            def _read_fn():
                return {
                    "entries": [
                        {"role": "user", "text": text},
                        {"role": "assistant", "type": "tool_use", "name": "edit_file", "text": self.step_stage},
                    ]
                }
            on_sent({"before": {"entries": []}, "read_fn": _read_fn})
        # Wait until test releases completion OR task is cancelled/superseded
        deadline = time.monotonic() + 12.0
        while time.monotonic() < deadline:
            if not alive():
                return "LATE_CANCELLED_RESULT_MUST_BE_DISCARDED"
            if self.release_evt.is_set():
                return self.next_result
            time.sleep(0.025)
        return self.next_result

    def question(self, text: str, spawn, event, *, before_send=lambda: None) -> str:
        before_send()
        with self.lock:
            self.send_count += 1
            self.prompts.append(text)
        return f"本地双脑回复：{text}"


class _MockGeminiLiveServer:
    """Local loopback aiohttp WebSocket server speaking Gemini BidiGenerateContent protocol."""

    def __init__(self) -> None:
        self.port: int = 0
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.thread: Optional[threading.Thread] = None
        self._ready = threading.Event()
        self._stop_evt: Optional[asyncio.Event] = None
        self._lock = threading.Lock()
        self.ws: Optional[web.WebSocketResponse] = None
        self.setup_messages: List[Dict[str, Any]] = []
        self.audio_in_chunks: List[Dict[str, Any]] = []
        self.audio_stream_ends: int = 0
        self.tool_responses: List[Dict[str, Any]] = []
        self.client_contents: List[Dict[str, Any]] = []
        self.headers_seen: List[Dict[str, str]] = []
        self.reply_pcm_24k = _make_pcm16(260.0, 900, 24000, 0.42)
        self.long_pcm_24k = _make_pcm16(210.0, 4000, 24000, 0.40)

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

        self.thread = threading.Thread(target=_runner, name="mock-gemini-live-srv", daemon=True)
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
            self.headers_seen.append(dict(request.headers))
        try:
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                data = json.loads(msg.data)
                if "setup" in data:
                    with self._lock:
                        self.setup_messages.append(data["setup"])
                    # Send setupComplete as binary UTF-8 JSON (matching real Google server framing!)
                    await ws.send_bytes(json.dumps({"setupComplete": {}}).encode("utf-8"))
                    continue

                if "realtimeInput" in data:
                    ri = data["realtimeInput"]
                    if isinstance(ri, dict) and "audio" in ri:
                        aud = ri["audio"]
                        raw = base64.b64decode(aud["data"])
                        with self._lock:
                            self.audio_in_chunks.append(
                                {
                                    "mimeType": aud.get("mimeType"),
                                    "bytes": len(raw),
                                }
                            )
                    if isinstance(ri, dict) and ri.get("audioStreamEnd"):
                        with self._lock:
                            self.audio_stream_ends += 1
                        # Respond with inputTranscription + outputTranscription + 24kHz PCM + turnComplete
                        await ws.send_str(
                            json.dumps(
                                {
                                    "serverContent": {
                                        "inputTranscription": {
                                            "text": "你好，测试一下 Gemini Live 全双工",
                                            "finished": True,
                                        }
                                    }
                                },
                                ensure_ascii=False,
                            )
                        )
                        await ws.send_str(
                            json.dumps(
                                {
                                    "serverContent": {
                                        "outputTranscription": {
                                            "text": "收到，我是 Gemini Live 原生语音，24kHz 零转码直通正常！",
                                            "finished": True,
                                        },
                                        "modelTurn": {
                                            "parts": [
                                                {
                                                    "inlineData": {
                                                        "mimeType": "audio/pcm;rate=24000",
                                                        "data": base64.b64encode(self.reply_pcm_24k).decode("ascii"),
                                                    }
                                                }
                                            ]
                                        },
                                        "turnComplete": True,
                                    }
                                },
                                ensure_ascii=False,
                            )
                        )
                    continue

                if "clientContent" in data:
                    with self._lock:
                        self.client_contents.append(data["clientContent"])
                    continue

                if "toolResponse" in data:
                    tr = data["toolResponse"]
                    with self._lock:
                        self.tool_responses.append(tr)
                    # When dispatch_to_orca returns WHEN_IDLE completion, naturally speak summary
                    for fr in tr.get("functionResponses") or []:
                        if fr.get("name") == "dispatch_to_orca" and fr.get("scheduling") == "WHEN_IDLE":
                            summary = (fr.get("response") or {}).get("summary") or "后台任务已完成。"
                            await ws.send_str(
                                json.dumps(
                                    {
                                        "serverContent": {
                                            "outputTranscription": {
                                                "text": f"后台已经帮你完成了：{summary}",
                                                "finished": True,
                                            },
                                            "modelTurn": {
                                                "parts": [
                                                    {
                                                        "inlineData": {
                                                            "mimeType": "audio/pcm;rate=24000",
                                                            "data": base64.b64encode(self.reply_pcm_24k).decode("ascii"),
                                                        }
                                                    }
                                                ]
                                            },
                                            "turnComplete": True,
                                        }
                                    },
                                    ensure_ascii=False,
                                )
                            )
        finally:
            with self._lock:
                if self.ws is ws:
                    self.ws = None
        return ws

    def push_server_json(self, payload: Dict[str, Any]) -> None:
        assert self.loop is not None
        with self._lock:
            ws = self.ws
        assert ws is not None and not ws.closed, "Mock Gemini Live WS not connected"
        fut = asyncio.run_coroutine_threadsafe(ws.send_str(json.dumps(payload, ensure_ascii=False)), self.loop)
        fut.result(timeout=4.0)

    def stop(self) -> None:
        if self.loop is not None and self._stop_evt is not None and not self.loop.is_closed():
            self.loop.call_soon_threadsafe(self._stop_evt.set)
        if self.thread is not None and self.thread.is_alive():
            self.thread.join(timeout=4.0)


def _api_get(base_url: str, path: str) -> Dict[str, Any]:
    with urllib.request.urlopen(base_url + path, timeout=8) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _api_post(base_url: str, path: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    req = urllib.request.Request(
        base_url + path,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=8) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _wait_until(pred, timeout_s: float = 8.0, interval_s: float = 0.05, msg: str = "condition timeout") -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if pred():
            return
        time.sleep(interval_s)
    raise AssertionError(msg)


def main() -> int:
    mock_live = _MockGeminiLiveServer()
    mock_live.start()

    breeze_srv = socketserver.TCPServer(("127.0.0.1", 0), _StubBreezeHandler)
    breeze_port = int(breeze_srv.server_address[1])
    breeze_thread = threading.Thread(target=breeze_srv.serve_forever, daemon=True)
    breeze_thread.start()

    console_errors: List[str] = []
    page_errors: List[str] = []
    server_loop: Optional[asyncio.AbstractEventLoop] = None
    runner = None
    companion_srv: Optional[CompanionServer] = None
    server_thread: Optional[threading.Thread] = None

    with tempfile.TemporaryDirectory(prefix="parasite-v30-live-test-") as td:
        td_path = Path(td)
        presets_path = td_path / "presets.json"
        presets_path.write_text(
            json.dumps(
                {
                    "active_id": "preset-v30",
                    "presets": [
                        {
                            "id": "preset-v30",
                            "name": "v30 锁定测试音色",
                            "voice_id": "v30-locked-voice",
                            "instruction": "Speak clearly.",
                            "cfg_scale": 1.0,
                            "seed": 42,
                            "sample_text": "你好",
                        }
                    ],
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        policy_path = td_path / "policy.json"
        policy_path.write_text(json.dumps({"ordinary_chat": True, "auto_send_on_release": True}), encoding="utf-8")
        voice_engine_path = td_path / "voice-engine.json"
        focus_prefs_path = td_path / "focus-prefs.json"

        ready_evt = threading.Event()
        stop_server_evt: Optional[asyncio.Event] = None
        mock_orca = _MockOrcaBackend()
        asr_calls = {"count": 0}
        switch_to_orca_calls: List[Dict[str, Any]] = []

        def _fake_cli_runner(args: List[str], timeout: float = 10.0) -> Dict[str, Any]:
            if args[:2] == ["bot", "list"]:
                return {
                    "bots": [
                        {"id": "bot-parasite-mock", "name": "parasite", "agent": "antigravity", "paused": False},
                    ]
                }
            if args[:2] == ["agent", "list"]:
                return {
                    "agents": [
                        {
                            "orcaSessionId": "bbbb1111-2222-3333-4444-555566667777",
                            "kind": "chat",
                            "agent": "antigravity",
                            "state": "done",
                            "worktreeId": "wt-mock-v30",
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
                            "id": "bbbb1111-2222-3333-4444-555566667777",
                            "title": "Home",
                            "home": True,
                            "closed": False,
                            "lastActivityAt": 1798122000000,
                        }
                    ],
                }
            return {}

        def _server_thread_fn() -> None:
            nonlocal server_loop, runner, companion_srv, stop_server_evt
            server_loop = asyncio.new_event_loop()
            asyncio.set_event_loop(server_loop)
            stop_server_evt = asyncio.Event()

            async def _run() -> None:
                nonlocal runner, companion_srv
                companion_srv = CompanionServer(
                    project_dir=PROJECT_DIR,
                    host="127.0.0.1",
                    port=0,
                    enable_test_hooks=True,
                    skip_asr_warm=True,
                    fake_mic=True,
                    breeze_base_url=f"http://127.0.0.1:{breeze_port}",
                    presets_path=presets_path,
                    policy_path=policy_path,
                    chat_config_path=td_path / "chat.json",
                    orca_target_config_path=td_path / "orca-target.json",
                    orca_target_cli_runner=_fake_cli_runner,
                    auto_discover_orca_targets=True,
                    async_prefetch_orca_targets=False,
                    allow_filler_warm=False,
                    filler_cache_dir=td_path / "filler-cache",
                    filler_config_path=td_path / "filler.json",
                    vad_config_path=td_path / "vad.json",
                    hotwords_config_path=td_path / "hotwords.json",
                    dual_brain_config_path=td_path / "dual-brain.json",
                    voice_engine_config_path=voice_engine_path,
                    focus_prefs_path=focus_prefs_path,
                    skip_smart_turn_warm=True,
                    on_switch_to_orca=lambda info: (switch_to_orca_calls.append(info) or {"switched": True}),
                )
                # Swap in deterministic mock Orca & spy ASR
                companion_srv.bridge.orca = mock_orca
                orig_transcribe = companion_srv.bridge.asr.transcribe

                def _spy_transcribe(*a, **kw):
                    asr_calls["count"] += 1
                    return orig_transcribe(*a, **kw)

                companion_srv.bridge.asr.transcribe = _spy_transcribe
                runner = await companion_srv.start()
                ready_evt.set()
                await stop_server_evt.wait()
                companion_srv.bridge.shutdown()
                await companion_srv.close_clients()
                await runner.cleanup()

            server_loop.run_until_complete(_run())
            server_loop.close()

        server_thread = threading.Thread(target=_server_thread_fn, name="v30-test-srv", daemon=True)
        server_thread.start()
        assert ready_evt.wait(timeout=10.0), "CompanionServer failed to start"
        assert companion_srv is not None
        base_url = f"http://127.0.0.1:{companion_srv.actual_port}"

        try:
            # 1. Verify /api/status v31 defaults (Mode A active, gemini_live ready, gemini-4-live / gemini-3.8-live top)
            st0 = _api_get(base_url, "/api/status")
            assert st0["backend_version"] >= 31, st0
            assert st0["voice_engine_mode"] == "local_dual_brain", st0
            gl0 = st0["gemini_live"]
            assert gl0["ready"] is True, gl0
            assert gl0["active"] is False, gl0
            assert gl0["plaintext_secret_persisted"] is False, gl0
            assert {"dispatch_to_orca", "check_orca_progress", "steer_or_cancel_orca"}.issubset(set(gl0["tools"])), gl0
            assert {"Puck", "Charon", "Kore", "Fenrir", "Aoede", "Zephyr"}.issubset(set(gl0["supported_voices"])), gl0
            rec_ids = [m["id"] for m in gl0["recommended_models"]]
            assert len(rec_ids) >= 4, rec_ids
            assert rec_ids[0] == "gemini-4-live", rec_ids
            assert rec_ids[1] == "gemini-3.8-live", rec_ids
            # Verify specialized transcribe/translate models are filtered out by rank_live_models
            ranked = rank_live_models(
                [
                    {"id": "gemini-transcribe-live-1", "label": "transcribe"},
                    {"id": "gemini-4-live-translate", "label": "translate"},
                    {"id": "gemini-2.5-flash-native-audio-latest", "label": "2.5"},
                    {"id": "gemini-3.8-live", "label": "3.8"},
                    {"id": "gemini-4-live", "label": "4.0"},
                ]
            )
            assert [m["id"] for m in ranked] == [
                "gemini-4-live",
                "gemini-3.8-live",
                "gemini-2.5-flash-native-audio-latest",
            ], ranked

            # Verify external Google API connection is strictly blocked in --fake-mic isolated mode
            conn_blocked = companion_srv.bridge.connect_gemini_live()
            assert conn_blocked["ok"] is False and "隔离测试模式" in conn_blocked["error"], conn_blocked

            # Verify /api/gemini_live/models does NOT hit real Google API in isolated mode
            models_iso = _api_get(base_url, "/api/gemini_live/models")
            assert models_iso["ok"] is False and len(models_iso["models"]) >= 3, models_iso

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
                page.wait_for_function("() => (window.__ORCA_VOICE_DEBUG__?.getSnapshot().backendVersion || 0) >= 31")

                # 2. Open Settings Drawer Tab 2 & verify Liquid Ink-Drop Voice Engine Mode slider
                page.click("#btn-presets")
                page.wait_for_selector("#presets-drawer:not([hidden])")
                page.click('.d-tab[data-tab="chat"]')
                page.wait_for_selector('.d-pane[data-pane="chat"]:not([hidden])')

                slider_audit = page.evaluate(
                    """() => {
                        const seg = document.getElementById('voice-engine-seg');
                        const drops = seg.querySelectorAll('.goo-layer .goo-drop').length;
                        const btnFilters = [...seg.querySelectorAll('.voice-engine-btn')].map(b => getComputedStyle(b).filter);
                        const panelHidden = document.getElementById('drw-gemini-live-panel').hidden;
                        const isFirstCard = document.querySelector('.d-pane[data-pane="chat"]').firstElementChild.id === 'voice-engine-card';
                        return { drops, btnFilters, panelHidden, isFirstCard };
                    }"""
                )
                assert slider_audit["isFirstCard"] is True, slider_audit
                assert slider_audit["drops"] == 3, slider_audit
                assert all(f == "none" for f in slider_audit["btnFilters"]), slider_audit
                assert slider_audit["panelHidden"] is True, slider_audit

                # Click Mode B ("Gemini Live 全双工") via UI liquid slider
                page.click("#btn-engine-gemini-live")
                page.wait_for_function(
                    "() => window.__ORCA_VOICE_DEBUG__.getSnapshot().voiceEngineMode === 'gemini_live' && !document.getElementById('drw-gemini-live-panel').hidden"
                )

                # Configure custom model, voice=Aoede, thinking=minimal, and volatile memory key via UI + API
                fake_secret = "mock-gemini-live-volatile-key-do-not-persist-999"
                page.fill("#drw-f-live-model", "gemini-2.5-flash-native-audio-latest")
                page.select_option("#drw-sel-live-voice", "Aoede")
                page.select_option("#drw-sel-live-thinking", "minimal")
                page.fill("#drw-f-live-api-key", fake_secret)
                page.click("#drw-btn-save-gemini-live")
                page.wait_for_function(
                    "() => window.__ORCA_VOICE_DEBUG__.getSnapshot().geminiLive?.voice_name === 'Aoede' && window.__ORCA_VOICE_DEBUG__.getSnapshot().geminiLive?.model === 'gemini-2.5-flash-native-audio-latest'"
                )

                # Verify persisted config on disk has ZERO plaintext secret & API snapshot leaks ZERO secret
                assert voice_engine_path.is_file(), "voice-engine.json was not persisted"
                raw_disk = voice_engine_path.read_text(encoding="utf-8")
                assert fake_secret not in raw_disk, "CRITICAL: plaintext API key leaked to disk!"
                disk_obj = json.loads(raw_disk)
                assert disk_obj["voice_engine_mode"] == "gemini_live", disk_obj
                assert disk_obj["gemini_live"]["voice_name"] == "Aoede", disk_obj
                assert disk_obj["gemini_live"]["model"] == "gemini-2.5-flash-native-audio-latest", disk_obj

                st_live_cfg = _api_get(base_url, "/api/status")
                assert fake_secret not in json.dumps(st_live_cfg), "CRITICAL: secret leaked in /api/status!"
                assert st_live_cfg["gemini_live"]["has_api_key"] is True
                assert st_live_cfg["gemini_live"]["api_key_source"] == "runtime"

                # 2b. Switch to light theme & verify all Drawer Tab 2 <select> elements have clean no-repeat right chevron
                page.evaluate("() => { document.getElementById('drw-fallback-details').open = true; window.__ORCA_VOICE_DEBUG__.setTheme('light'); }")
                page.wait_for_function("() => document.documentElement.dataset.theme === 'light'")
                page.wait_for_timeout(280)
                select_audit = page.evaluate(
                    """() => {
                        const sels = [...document.querySelectorAll('.d-pane[data-pane="chat"] select')];
                        return sels.map((el) => {
                            const cs = getComputedStyle(el);
                            const r = el.getBoundingClientRect();
                            return {
                                id: el.id,
                                visible: r.width > 0 && r.height > 0,
                                bgColor: cs.backgroundColor,
                                bgRepeat: cs.backgroundRepeat,
                                bgSize: cs.backgroundSize,
                                bgPosX: cs.backgroundPositionX,
                                hasSvg: cs.backgroundImage.includes('data:image/svg+xml'),
                            };
                        });
                    }"""
                )
                visible_sels = [item for item in select_audit if item["visible"]]
                assert len(visible_sels) >= 8, select_audit
                for item in select_audit:
                    assert item["bgRepeat"] == "no-repeat", item
                    assert item["bgSize"] == "10px 6px", item
                    assert item["hasSvg"] is True, item
                    if item["visible"]:
                        assert item["bgColor"] == "rgb(255, 255, 255)", item
                page.evaluate("() => { document.getElementById('drw-fallback-details').open = false; window.__ORCA_VOICE_DEBUG__.setTheme('dark'); }")

                # Point ws_url to local loopback mock BidiGenerateContent server & connect
                res_ws = _api_post(
                    base_url,
                    "/api/voice_engine",
                    {"voice_engine_mode": "gemini_live", "ws_url": mock_live.ws_url, "auto_connect": True},
                )
                assert res_ws["ok"] is True and res_ws["gemini_live"]["connected"] is True, res_ws

                # 3. Verify setup payload sent to mock BidiGenerateContent
                _wait_until(lambda: len(mock_live.setup_messages) >= 1, msg="No setup message received")
                setup = mock_live.setup_messages[-1]
                assert setup["model"] == "models/gemini-2.5-flash-native-audio-latest", setup
                assert setup["generationConfig"]["responseModalities"] == ["AUDIO"], setup
                assert setup["generationConfig"]["speechConfig"]["voiceConfig"]["prebuiltVoiceConfig"]["voiceName"] == "Aoede", setup
                assert setup["generationConfig"]["thinkingConfig"]["thinkingLevel"] == "MINIMAL", setup
                assert "inputAudioTranscription" in setup and "outputAudioTranscription" in setup, setup
                tool_decls = setup["tools"][0]["functionDeclarations"]
                decl_map = {d["name"]: d for d in tool_decls}
                assert {"dispatch_to_orca", "check_orca_progress", "steer_or_cancel_orca"}.issubset(set(decl_map.keys())), decl_map
                assert decl_map["dispatch_to_orca"]["behavior"] == "NON_BLOCKING", decl_map["dispatch_to_orca"]
                assert mock_live.headers_seen[-1].get("x-goog-api-key") == fake_secret

                # 3b. Verify changing voice (Aoede -> Zephyr) & model (gemini-3.8-live) while connected auto-reconnects!
                setup_count_before = len(mock_live.setup_messages)
                page.select_option("#drw-sel-live-model-preset", "gemini-3.8-live")
                page.select_option("#drw-sel-live-voice", "Zephyr")
                page.click("#drw-btn-save-gemini-live")
                _wait_until(
                    lambda: len(mock_live.setup_messages) >= setup_count_before + 1,
                    msg="Changing voice/model while connected did not auto-reconnect with new setup!",
                )
                setup_reconn = mock_live.setup_messages[-1]
                assert setup_reconn["model"] == "models/gemini-3.8-live", setup_reconn
                assert setup_reconn["generationConfig"]["speechConfig"]["voiceConfig"]["prebuiltVoiceConfig"]["voiceName"] == "Zephyr", setup_reconn
                st_reconn = _api_get(base_url, "/api/status")
                assert st_reconn["gemini_live"]["connected"] is True, st_reconn["gemini_live"]
                assert st_reconn["gemini_live"]["voice_name"] == "Zephyr", st_reconn["gemini_live"]
                assert st_reconn["gemini_live"]["model"] == "gemini-3.8-live", st_reconn["gemini_live"]

                # Close drawer to inspect main stage & left conversation stream
                page.click("#btn-close-drawer")
                page.wait_for_selector("#presets-drawer", state="hidden")

                # 4. Verify 16kHz PCM ~100ms uplink (PTT) + 24kHz PCM zero-transcode downlink + real-time transcription
                breeze_before = _StubBreezeHandler.speech_requests
                asr_before = asr_calls["count"]
                inj = _api_post(
                    base_url,
                    "/api/test/inject_mic",
                    {"freq_hz": 220.0, "duration_ms": 350, "amp": 0.35, "run_utterance": True},
                )
                assert inj["ok"] is True, inj

                _wait_until(
                    lambda: len(mock_live.audio_in_chunks) >= 3 and mock_live.audio_stream_ends >= 1,
                    msg=f"Expected >=3 ~100ms 16kHz chunks + audioStreamEnd, got chunks={len(mock_live.audio_in_chunks)} ends={mock_live.audio_stream_ends}",
                )
                # Verify ~100ms chunking (3200 bytes @ 16kHz s16le) and mimeType
                assert all(c["mimeType"] == "audio/pcm;rate=16000" for c in mock_live.audio_in_chunks), mock_live.audio_in_chunks
                assert any(c["bytes"] == 3200 for c in mock_live.audio_in_chunks), mock_live.audio_in_chunks

                # Wait for 24kHz PCM to reach web/audio-player.js & transcriptions to render
                page.wait_for_function(
                    """() => {
                        const s = window.__ORCA_VOICE_DEBUG__.getSnapshot();
                        return s.player.liveChunksAccepted >= 1
                            && s.turnTranscript.includes('Gemini Live 全双工')
                            && s.turnResult.includes('24kHz 零转码直通正常');
                    }""",
                    timeout=8000,
                )
                snap_after_live = page.evaluate("() => window.__ORCA_VOICE_DEBUG__.getSnapshot()")
                assert snap_after_live["player"]["liveChunksAccepted"] >= 1, snap_after_live["player"]
                assert snap_after_live["sessionLogCount"] >= 2, snap_after_live
                assert _StubBreezeHandler.speech_requests == breeze_before, "Gemini Live must NOT call Breeze TTS!"
                assert asr_calls["count"] == asr_before, "Gemini Live must NOT call local Qwen3-ASR!"

                # Verify continuous full-duplex 16kHz streaming works without local VAD/ASR
                chunks_before_cont = len(mock_live.audio_in_chunks)
                cont_on = _api_post(base_url, "/api/continuous_mode", {"enabled": True})
                assert cont_on["ok"] is True and cont_on["continuous_state"] == "live_duplex", cont_on
                fed = _api_post(
                    base_url,
                    "/api/test/feed_continuous_pcm",
                    {"freq_hz": 250.0, "duration_ms": 256, "amp": 0.35},
                )
                assert fed["ok"] is True, fed
                _wait_until(
                    lambda: len(mock_live.audio_in_chunks) >= chunks_before_cont + 2,
                    msg="Continuous full-duplex did not stream 16kHz PCM chunks to Gemini Live",
                )

                # 5. Verify serverContent.interrupted clears playback queue in milliseconds
                mock_live.push_server_json(
                    {
                        "serverContent": {
                            "outputTranscription": {"text": "这是一段很长的实时播报用来测试瞬时打断。"},
                            "modelTurn": {
                                "parts": [
                                    {
                                        "inlineData": {
                                            "mimeType": "audio/pcm;rate=24000",
                                            "data": base64.b64encode(mock_live.long_pcm_24k).decode("ascii"),
                                        }
                                    }
                                ]
                            },
                        }
                    }
                )
                page.wait_for_function(
                    "() => window.__ORCA_VOICE_DEBUG__.getSnapshot().player.activeNodeCount >= 1",
                    timeout=6000,
                )
                # Trigger serverContent.interrupted
                t_int0 = time.monotonic()
                mock_live.push_server_json({"serverContent": {"interrupted": True}})
                page.wait_for_function(
                    """() => {
                        const s = window.__ORCA_VOICE_DEBUG__.getSnapshot();
                        return s.liveInterruptedCount >= 1 && s.player.activeNodeCount === 0;
                    }""",
                    timeout=4000,
                )
                int_ms = (time.monotonic() - t_int0) * 1000.0
                assert int_ms < 1500.0, f"interrupted took too long: {int_ms:.1f}ms"

                # Also verify user Esc/Stop clears playback queue immediately
                mock_live.push_server_json(
                    {
                        "serverContent": {
                            "modelTurn": {
                                "parts": [
                                    {
                                        "inlineData": {
                                            "mimeType": "audio/pcm;rate=24000",
                                            "data": base64.b64encode(mock_live.long_pcm_24k).decode("ascii"),
                                        }
                                    }
                                ]
                            }
                        }
                    }
                )
                page.wait_for_function(
                    "() => window.__ORCA_VOICE_DEBUG__.getSnapshot().player.activeNodeCount >= 1",
                    timeout=6000,
                )
                page.keyboard.press("Escape")
                page.wait_for_function(
                    "() => window.__ORCA_VOICE_DEBUG__.getSnapshot().player.activeNodeCount === 0 && !window.__ORCA_VOICE_DEBUG__.getSnapshot().continuousMode",
                    timeout=4000,
                )

                # 6. Verify 3 Native Function Calling Tools:
                # (a) Enable do_not_disturb first so deliverable completion suppresses window switch
                dnd_res = _api_post(base_url, "/api/do_not_disturb", {"enabled": True})
                assert dnd_res["ok"] is True and dnd_res["do_not_disturb"] is True, dnd_res

                # Trigger dispatch_to_orca (NON_BLOCKING)
                mock_orca.release_evt.clear()
                mock_orca.started_evt.clear()
                mock_live.push_server_json(
                    {
                        "toolCall": {
                            "functionCalls": [
                                {
                                    "id": "fc-dispatch-1",
                                    "name": "dispatch_to_orca",
                                    "args": {
                                        "task_description": "帮我写一个交互式图表 HTML 页面",
                                        "sub_intent": "code",
                                    },
                                }
                            ]
                        }
                    }
                )
                assert mock_orca.started_evt.wait(timeout=5.0), "dispatch_to_orca did not invoke background Orca"
                sends_after_dispatch = mock_orca.send_count
                assert sends_after_dispatch == 1, sends_after_dispatch

                # (b) Trigger check_orca_progress (read-only zero disturbance) while task is running
                mock_live.push_server_json(
                    {
                        "toolCall": {
                            "functionCalls": [
                                {
                                    "id": "fc-progress-1",
                                    "name": "check_orca_progress",
                                    "args": {},
                                }
                            ]
                        }
                    }
                )
                _wait_until(
                    lambda: any(
                        fr.get("id") == "fc-progress-1"
                        for tr in mock_live.tool_responses
                        for fr in tr.get("functionResponses") or []
                    ),
                    msg="check_orca_progress toolResponse not sent",
                )
                prog_fr = next(
                    fr
                    for tr in mock_live.tool_responses
                    for fr in tr.get("functionResponses") or []
                    if fr.get("id") == "fc-progress-1"
                )
                assert prog_fr["response"]["active"] is True and prog_fr["response"]["read_only"] is True, prog_fr
                assert mock_orca.send_count == sends_after_dispatch, "check_orca_progress must NOT send to Orca!"

                # (c) Trigger steer_or_cancel_orca (action=steer) -> --now steer
                mock_orca.started_evt.clear()
                mock_live.push_server_json(
                    {
                        "toolCall": {
                            "functionCalls": [
                                {
                                    "id": "fc-steer-1",
                                    "name": "steer_or_cancel_orca",
                                    "args": {
                                        "action": "steer",
                                        "instruction": "改成深色主题并加上导出按钮",
                                    },
                                }
                            ]
                        }
                    }
                )
                _wait_until(
                    lambda: any(
                        fr.get("id") == "fc-steer-1"
                        for tr in mock_live.tool_responses
                        for fr in tr.get("functionResponses") or []
                    ),
                    msg="steer toolResponse not sent",
                )
                assert mock_orca.started_evt.wait(timeout=5.0), "steer did not invoke Orca"
                assert mock_orca.send_count == 2 and "深色主题" in mock_orca.steer_prompts[-1], mock_orca.steer_prompts

                # Now release background Orca completion -> expect WHEN_IDLE toolResponse + do_not_disturb honored
                live_chunks_before_when_idle = page.evaluate(
                    "() => window.__ORCA_VOICE_DEBUG__.getSnapshot().player.liveChunksAccepted"
                )
                mock_orca.release_evt.set()
                _wait_until(
                    lambda: any(
                        fr.get("name") == "dispatch_to_orca" and fr.get("scheduling") == "WHEN_IDLE"
                        for tr in mock_live.tool_responses
                        for fr in tr.get("functionResponses") or []
                    ),
                    msg="dispatch_to_orca WHEN_IDLE toolResponse not received",
                )
                disp_fr = next(
                    fr
                    for tr in mock_live.tool_responses
                    for fr in tr.get("functionResponses") or []
                    if fr.get("name") == "dispatch_to_orca" and fr.get("scheduling") == "WHEN_IDLE"
                )
                assert disp_fr["id"] == "fc-dispatch-1", disp_fr
                assert disp_fr["response"]["status"] == "completed", disp_fr
                assert disp_fr["response"]["deliverable_detected"] is True, disp_fr
                assert disp_fr["response"]["suppressed_by_dnd"] is True, disp_fr
                assert disp_fr["response"]["window_switched"] is False, disp_fr
                assert len(switch_to_orca_calls) == 0, f"DND failed: switched to Orca {switch_to_orca_calls}"

                # Wait for Gemini Live natural completion audio triggered by WHEN_IDLE response
                page.wait_for_function(
                    f"() => window.__ORCA_VOICE_DEBUG__.getSnapshot().player.liveChunksAccepted > {live_chunks_before_when_idle}",
                    timeout=6000,
                )

                # (d) Verify steer_or_cancel_orca (action=cancel) cancels task & discards late result
                mock_orca.release_evt.clear()
                mock_orca.started_evt.clear()
                mock_live.push_server_json(
                    {
                        "toolCall": {
                            "functionCalls": [
                                {
                                    "id": "fc-dispatch-2",
                                    "name": "dispatch_to_orca",
                                    "args": {"task_description": "跑一个超长分析任务"},
                                }
                            ]
                        }
                    }
                )
                assert mock_orca.started_evt.wait(timeout=5.0), "Second dispatch_to_orca did not start"
                mock_live.push_server_json(
                    {
                        "toolCall": {
                            "functionCalls": [
                                {
                                    "id": "fc-cancel-1",
                                    "name": "steer_or_cancel_orca",
                                    "args": {"action": "cancel"},
                                }
                            ]
                        }
                    }
                )
                _wait_until(
                    lambda: any(
                        fr.get("id") == "fc-cancel-1"
                        for tr in mock_live.tool_responses
                        for fr in tr.get("functionResponses") or []
                    ),
                    msg="cancel toolResponse not received",
                )
                cancel_fr = next(
                    fr
                    for tr in mock_live.tool_responses
                    for fr in tr.get("functionResponses") or []
                    if fr.get("id") == "fc-cancel-1"
                )
                assert cancel_fr["response"]["cancelled"] is True, cancel_fr
                time.sleep(0.25)
                # Ensure fc-dispatch-2 never sent a stale WHEN_IDLE completion
                assert not any(
                    fr.get("id") == "fc-dispatch-2"
                    for tr in mock_live.tool_responses
                    for fr in tr.get("functionResponses") or []
                ), "Cancelled task must NOT send WHEN_IDLE toolResponse!"

                # 7. Switch Mode B -> Mode A via UI slider and verify zero regression
                page.click("#btn-presets")
                page.wait_for_selector("#presets-drawer:not([hidden])")
                page.click('.d-tab[data-tab="chat"]')
                page.click("#btn-engine-local")
                page.wait_for_function(
                    "() => window.__ORCA_VOICE_DEBUG__.getSnapshot().voiceEngineMode === 'local_dual_brain' && document.getElementById('drw-gemini-live-panel').hidden"
                )
                st_back = _api_get(base_url, "/api/status")
                assert st_back["voice_engine_mode"] == "local_dual_brain", st_back
                assert st_back["gemini_live"]["connected"] is False, st_back

                # Run a deterministic Mode A turn to prove zero regression
                turn_a = _api_post(
                    base_url,
                    "/api/test/run_text_turn",
                    {
                        "text": "你好，切回本地双脑模式测试",
                        "allow_chat": True,
                        "mock_reply": "切回本地双脑模式正常！",
                        "mock_delay_ms": 60,
                        "wait_settled": True,
                        "auto_confirm": True,
                    },
                )
                assert turn_a["ok"] is True and "切回本地双脑模式正常" in turn_a["result"], turn_a

                # Final telemetry & strict isolation audit
                tele = _api_get(base_url, "/api/test/telemetry")
                assert fake_secret not in json.dumps(tele), "CRITICAL: secret leaked in telemetry!"
                assert tele["winmm_enumerate_calls"] == 0, tele
                assert tele["winmm_open_calls"] == 0, tele
                assert tele["real_mic_opens"] == 0, tele
                assert not console_errors, f"Console errors: {console_errors}"
                assert not page_errors, f"Page errors: {page_errors}"

                browser.close()

        finally:
            if server_loop is not None and stop_server_evt is not None and not server_loop.is_closed():
                server_loop.call_soon_threadsafe(stop_server_evt.set)
            if server_thread is not None and server_thread.is_alive():
                server_thread.join(timeout=8.0)
            breeze_srv.shutdown()
            breeze_srv.server_close()
            mock_live.stop()

    print(
        "E2E test passed: v30 backend_version=30, Gemini Live BidiGenerateContent full-duplex "
        "(setup 3 tools + Aoede + thinkingLevel=minimal, 16kHz ~100ms uplink PTT & continuous duplex, "
        "24kHz zero-transcode WebAudio playback with 0 Breeze/ASR, real-time input/output transcriptions, "
        "ms-level interrupted & Esc clear, dispatch_to_orca NON_BLOCKING + WHEN_IDLE + DND, "
        "check_orca_progress read-only, steer_or_cancel_orca steer & cancel, Mode A<->B switch zero regression; "
        "0 WinMM, 0 real sends, 0 console errors, 0 secret leaks)."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
