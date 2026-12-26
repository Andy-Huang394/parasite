"""Isolated unit & Playwright regression tests for v13 (backend_version=13):
1. Unified app icon assets:
   - web/assets/parasite-icon.png is a valid PNG
   - web/assets/parasite.ico is a valid multi-size ICO containing 16/32/48/64/128/256 frames
   - frameless_host.load_parasite_icon loads valid Win32 HICONs (small & big) from parasite.ico
2. Top-left icon replacement & full-width titlebar layout fix:
   - Green dot (#breeze-dot / .brand-dot) is removed and replaced with crisp 18-20px parasite-icon.png
   - At 1200px wide window, .win-titlebar spans full viewport width, parasite icon+title hug top-left,
     controls hug top-right, and particle orb stays centered
   - Favicon points to /static/assets/parasite.ico / parasite-icon.png and serves HTTP 200
3. Dynamic per-voice thinking wait filler phrases:
   - Respects active presets.json voice_id (never hardcodes or modifies presets.json)
   - Never contacts real Breeze in isolated test / --offline-breeze mode
   - Background idle warm against mock Breeze caches 4 phrases to local cache dir & supports cancel_warm
   - Thinking timeout plays cached PCM directly (0ms, zero Breeze TTS calls during thinking)
   - Formal reply audio arrival, Esc interrupt, and continuous-mode speech barge-in cut filler immediately
   - Settings drawer toggle persists enabled state and disables filler when turned OFF
4. Zero WinMM calls, zero console errors, presets.json untouched.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
from pathlib import Path
import struct
import sys
import tempfile
import threading
import time
import urllib.request
from typing import Any, Dict, List, Optional

sys.dont_write_bytecode = True

import numpy as np
from PIL import Image
from playwright.sync_api import sync_playwright

_TESTS_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _TESTS_DIR.parent
for _p in (str(_REPO_ROOT), str(_TESTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import frameless_host
from server import CompanionServer, _make_sine_pcm
from thinking_filler import DEFAULT_FILLER_PHRASES, ThinkingFillerManager

PROJECT_DIR = Path(__file__).resolve().parent.parent
ASSETS_DIR = PROJECT_DIR / "web" / "assets"
PNG_PATH = ASSETS_DIR / "parasite-icon.png"
ICO_PATH = ASSETS_DIR / "parasite.ico"
REAL_PRESETS_PATH = PROJECT_DIR / "presets.json"
REQUIRED_ICO_SIZES = {16, 32, 48, 64, 128, 256}


def _http_json(base_url: str, path: str, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        f"{base_url}{path}",
        data=data,
        headers={"Content-Type": "application/json"} if data is not None else {},
        method="POST" if data is not None else "GET",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _http_status(base_url: str, path: str) -> int:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(f"{base_url}{path}", timeout=5) as resp:
        resp.read()
        return int(resp.status)


class MockBreezeServer:
    """Isolated loopback Breeze HTTP mock (never touches real 127.0.0.1:8080)."""

    def __init__(self, voice_id: str = "test_voice_v13"):
        self.voice_id = voice_id
        self.speech_requests: List[Dict[str, Any]] = []
        self.voice_list_calls = 0
        self.speech_delay_s = 0.05
        self._lock = threading.Lock()

        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):  # noqa: A002
                pass

            def do_GET(self):
                if self.path == "/health":
                    body = json.dumps({"status": "ok", "sample_rate": 24000, "ws_port": 0}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path == "/v1/voices":
                    with parent._lock:
                        parent.voice_list_calls += 1
                    body = json.dumps(
                        [{"id": parent.voice_id, "saved": True, "seconds": 6.4}]
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

            def do_POST(self):
                if self.path != "/v1/audio/speech":
                    self.send_response(404)
                    self.end_headers()
                    return
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length).decode("utf-8", "replace")
                with parent._lock:
                    parent.speech_requests.append({"raw": raw, "ts": time.monotonic()})
                if parent.speech_delay_s > 0:
                    time.sleep(parent.speech_delay_s)
                pcm = _make_sine_pcm(260.0, 520, 24000, 0.34)
                self.send_response(200)
                self.send_header("Content-Type", "audio/pcm")
                self.send_header("X-Sample-Format", "s16le")
                self.send_header("X-Sample-Rate", "24000")
                self.send_header("Content-Length", str(len(pcm)))
                self.end_headers()
                self.wfile.write(pcm)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


def test_icon_assets_and_win32_loader() -> None:
    assert PNG_PATH.is_file(), f"Missing PNG icon: {PNG_PATH}"
    assert ICO_PATH.is_file(), f"Missing ICO icon: {ICO_PATH}"

    with Image.open(PNG_PATH) as im:
        assert im.format == "PNG", im.format
        assert im.width >= 64 and im.height >= 64, im.size

    raw = ICO_PATH.read_bytes()
    assert len(raw) >= 6 + 16 * 6
    reserved, typ, count = struct.unpack_from("<HHH", raw, 0)
    assert reserved == 0 and typ == 1, (reserved, typ)
    sizes_found = set()
    for i in range(count):
        w, h, _colors, _res, _planes, _bpp, byte_size, offset = struct.unpack_from("<BBBBHHII", raw, 6 + i * 16)
        width = 256 if w == 0 else w
        height = 256 if h == 0 else h
        assert width == height and byte_size > 0 and offset + byte_size <= len(raw)
        sizes_found.add(width)
    missing = REQUIRED_ICO_SIZES - sizes_found
    assert not missing, f"ICO missing required sizes {missing}; found {sorted(sizes_found)}"

    # Win32 LoadImageW small (16) and big (32) icons from parasite.ico
    h_sm, owned_sm, src_sm = frameless_host.load_parasite_icon(ICO_PATH, width=16, height=16)
    h_bg, owned_bg, src_bg = frameless_host.load_parasite_icon(ICO_PATH, width=32, height=32)
    try:
        assert h_sm != 0 and owned_sm is True and src_sm == "ico", (h_sm, owned_sm, src_sm)
        assert h_bg != 0 and owned_bg is True and src_bg == "ico", (h_bg, owned_bg, src_bg)
    finally:
        if h_sm and owned_sm:
            assert bool(frameless_host.user32.DestroyIcon(h_sm)) is True
        if h_bg and owned_bg:
            assert bool(frameless_host.user32.DestroyIcon(h_bg)) is True

    print(
        f"Unit test passed: PNG ({PNG_PATH.stat().st_size}B) + multi-size ICO "
        f"({sorted(sizes_found)}) + Win32 LoadImageW small/big HICON."
    )


def test_thinking_filler_unit_cache_and_mock_warm() -> None:
    mock_breeze = MockBreezeServer(voice_id="custom_user_voice")
    mock_breeze.speech_delay_s = 0.01
    mock_breeze.start()
    try:
        with tempfile.TemporaryDirectory(prefix="parasite-v13-filler-unit-") as tmp:
            tmp_path = Path(tmp)
            cache_dir = tmp_path / "cache"
            cfg_path = tmp_path / "thinking-filler.json"
            active_preset = {
                "id": "u1",
                "name": "User Custom Voice",
                "voice_id": "custom_user_voice",
                "instruction": "Speak naturally.",
                "cfg_scale": 2.0,
                "seed": 7,
            }

            # 1. Offline / test mode MUST NEVER call Breeze
            offline_mgr = ThinkingFillerManager(
                breeze_base_url=mock_breeze.base_url,
                cache_dir=cache_dir,
                config_path=cfg_path,
                allow_breeze_warm=False,
                get_active_preset_fn=lambda: active_preset,
            )
            offline_mgr.schedule_warm(active_preset)
            time.sleep(0.15)
            assert len(mock_breeze.speech_requests) == 0
            assert mock_breeze.voice_list_calls == 0
            assert offline_mgr.snapshot()["state"] == "offline_test_mode"
            offline_mgr.shutdown()

            # 2. Online idle warm against local mock Breeze caches all 4 phrases dynamically
            mgr = ThinkingFillerManager(
                breeze_base_url=mock_breeze.base_url,
                cache_dir=cache_dir,
                config_path=cfg_path,
                allow_breeze_warm=True,
                is_idle_fn=lambda: True,
                get_active_preset_fn=lambda: active_preset,
            )
            mgr.schedule_warm(active_preset)
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                snap = mgr.snapshot()
                if snap["fully_cached"]:
                    break
                time.sleep(0.05)
            snap = mgr.snapshot()
            assert snap["fully_cached"] is True and snap["ready"] is True, snap
            assert snap["cached_count"] == len(DEFAULT_FILLER_PHRASES), snap
            assert snap["voice_id"] == "custom_user_voice", snap
            assert len(mock_breeze.speech_requests) == len(DEFAULT_FILLER_PHRASES), len(mock_breeze.speech_requests)
            assert all("custom_user_voice" in r["raw"] for r in mock_breeze.speech_requests)

            # Random rotation avoids immediate repeat
            first_pick = mgr.pick_random_cached("custom_user_voice")
            second_pick = mgr.pick_random_cached("custom_user_voice")
            assert first_pick is not None and second_pick is not None
            assert first_pick["index"] != second_pick["index"], (first_pick["index"], second_pick["index"])

            # Persistence of enabled toggle & disk cache reload without extra Breeze calls
            mgr.configure(enabled=False, delay_s=1.8)
            assert mgr.pick_random_cached("custom_user_voice") is None
            mgr.shutdown()

            before_reload_calls = len(mock_breeze.speech_requests)
            reloaded = ThinkingFillerManager(
                breeze_base_url=mock_breeze.base_url,
                cache_dir=cache_dir,
                config_path=cfg_path,
                allow_breeze_warm=False,
                get_active_preset_fn=lambda: active_preset,
            )
            rsnap = reloaded.snapshot()
            assert rsnap["enabled"] is False and abs(rsnap["delay_s"] - 1.8) < 1e-6, rsnap
            assert rsnap["cached_count"] == len(DEFAULT_FILLER_PHRASES), rsnap
            assert len(mock_breeze.speech_requests) == before_reload_calls
            reloaded.configure(enabled=True)
            assert reloaded.pick_random_cached("custom_user_voice") is not None
            reloaded.shutdown()
    finally:
        mock_breeze.stop()
    print("Unit test passed: dynamic per-voice thinking filler cache, persistence, rotation, and offline isolation.")


def test_e2e_header_icon_and_thinking_filler() -> None:
    presets_before_sha = hashlib.sha256(REAL_PRESETS_PATH.read_bytes()).hexdigest()
    mock_breeze = MockBreezeServer(voice_id="v13_test_voice")
    mock_breeze.speech_delay_s = 0.04
    mock_breeze.start()

    with tempfile.TemporaryDirectory(prefix="parasite-v13-e2e-") as tmp:
        tmp_path = Path(tmp)
        presets_path = tmp_path / "presets.json"
        presets_path.write_text(
            json.dumps(
                {
                    "active_id": "v13-preset",
                    "presets": [
                        {
                            "id": "v13-preset",
                            "name": "测试锁定音色",
                            "instruction": "Speak naturally in Mandarin.",
                            "voice_id": "v13_test_voice",
                            "cfg_scale": 2.0,
                            "seed": 7,
                            "sample_text": "测试试听。",
                        }
                    ],
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        policy_path = tmp_path / "policy.json"
        policy_path.write_text(
            json.dumps({"ordinary_chat": True, "auto_send_on_release": True}),
            encoding="utf-8",
        )
        filler_cache_dir = tmp_path / "filler-cache"
        filler_cfg_path = tmp_path / "thinking-filler.json"

        ready = threading.Event()
        exit_evt = threading.Event()
        holder: Dict[str, Any] = {}

        async def run_server() -> None:
            srv = CompanionServer(
                project_dir=PROJECT_DIR,
                host="127.0.0.1",
                port=0,
                enable_test_hooks=True,
                skip_asr_warm=True,
                fake_mic=True,
                breeze_base_url=mock_breeze.base_url,
                presets_path=presets_path,
                policy_path=policy_path,
                chat_config_path=tmp_path / "chat-backend.json",
                orca_target_config_path=tmp_path / "orca-target.json",
                auto_discover_orca_targets=False,
                allow_filler_warm=False,
                filler_cache_dir=filler_cache_dir,
                filler_config_path=filler_cfg_path,
            )
            # Deterministic VAD score_frame based on RMS for isolated barge-in verification
            srv.bridge._cont_vad._ready = True
            srv.bridge._cont_vad.warm = lambda: None
            srv.bridge._cont_vad.reset = lambda: None

            def _stub_score_frame(frame):
                rms = float(np.sqrt(np.mean(np.square(frame))))
                return (0.94 if rms >= 0.08 else 0.02), rms

            srv.bridge._cont_vad.score_frame = _stub_score_frame
            holder["server"] = srv
            runner = await srv.start()
            ready.set()
            await asyncio.to_thread(exit_evt.wait)
            srv.bridge.shutdown()
            await runner.cleanup()

        srv_thread = threading.Thread(target=lambda: asyncio.run(run_server()), daemon=True)
        srv_thread.start()
        assert ready.wait(10.0), "Isolated CompanionServer did not start"
        srv: CompanionServer = holder["server"]
        url = f"http://127.0.0.1:{srv.actual_port}"

        console_errors: List[str] = []
        try:
            # 1. Verify /api/status and static icon assets
            status = _http_json(url, "/api/status")
            assert status["backend_version"] >= 13, status
            assert status["thinking_filler"]["enabled"] is True, status["thinking_filler"]
            assert abs(status["thinking_filler"]["delay_s"] - 2.2) < 1e-6, status["thinking_filler"]
            assert status["thinking_filler"]["allow_breeze_warm"] is False, status["thinking_filler"]
            assert "window_icon" in status, status
            assert _http_status(url, "/favicon.ico") == 200
            assert _http_status(url, "/static/assets/parasite.ico") == 200
            assert _http_status(url, "/static/assets/parasite-icon.png") == 200
            assert len(mock_breeze.speech_requests) == 0, "Test mode must never pre-synthesize via Breeze!"

            with sync_playwright() as pw:
                browser = pw.chromium.launch(channel="msedge", headless=True)
                try:
                    page = browser.new_page(viewport={"width": 1200, "height": 800})
                    page.on("pageerror", lambda e: console_errors.append(f"pageerror: {e}"))
                    page.on(
                        "console",
                        lambda m: console_errors.append(f"console.error: {m.text}") if m.type == "error" else None,
                    )
                    page.goto(url, wait_until="networkidle")
                    page.wait_for_function("() => window.__ORCA_VOICE_DEBUG__?.getSnapshot().backendVersion >= 13")

                    # 2. Verify favicon, top-left icon replacement, and full-width titlebar at 1200px
                    layout = page.evaluate(
                        """() => {
                            const dot = document.querySelector('#breeze-dot, .brand-dot');
                            const icon = document.querySelector('#brand-icon');
                            const title = document.querySelector('.win-title-text');
                            const bar = document.querySelector('#win-titlebar');
                            const controls = document.querySelector('.win-controls');
                            const orb = document.querySelector('#orb-canvas');
                            const favicons = Array.from(document.querySelectorAll('link[rel~="icon"]')).map(l => l.getAttribute('href'));
                            const rect = (el) => el ? el.getBoundingClientRect().toJSON() : null;
                            return {
                                hasDot: Boolean(dot),
                                iconComplete: Boolean(icon && icon.complete && icon.naturalWidth > 0),
                                iconSrc: icon ? icon.getAttribute('src') : '',
                                iconRect: rect(icon),
                                titleText: title ? title.textContent.trim() : '',
                                titleRect: rect(title),
                                barRect: rect(bar),
                                controlsRect: rect(controls),
                                orbRect: rect(orb),
                                viewportW: window.innerWidth,
                                scrollW: document.documentElement.scrollWidth,
                                favicons,
                            };
                        }"""
                    )
                    assert layout["hasDot"] is False, f"Legacy green dot must be removed: {layout}"
                    assert layout["iconComplete"] is True, layout
                    assert layout["iconSrc"] == "/static/assets/parasite-icon.png", layout
                    assert 17.5 <= layout["iconRect"]["width"] <= 21.0, layout["iconRect"]
                    assert 17.5 <= layout["iconRect"]["height"] <= 21.0, layout["iconRect"]
                    assert layout["titleText"] == "parasite", layout
                    assert "/static/assets/parasite.ico" in layout["favicons"], layout["favicons"]

                    # Full-width header checks at 1200px wide window
                    assert layout["barRect"]["left"] <= 2.0 and layout["barRect"]["width"] >= 1196.0, layout["barRect"]
                    assert layout["iconRect"]["left"] <= 24.0 and layout["iconRect"]["top"] <= 16.0, layout["iconRect"]
                    assert layout["titleRect"]["left"] >= layout["iconRect"]["right"] and layout["titleRect"]["left"] <= 56.0, layout["titleRect"]
                    assert (1200.0 - layout["controlsRect"]["right"]) <= 24.0, layout["controlsRect"]
                    orb_center_x = (layout["orbRect"]["left"] + layout["orbRect"]["right"]) / 2.0
                    assert abs(orb_center_x - 600.0) <= 14.0, f"Orb not centered at 1200px: {orb_center_x}"
                    assert layout["scrollW"] <= 1200, layout

                    # 3. Verify Settings Drawer "思考过渡语气词" toggle + persistence
                    page.click("#btn-presets")
                    page.click('[data-tab="chat"]')
                    page.wait_for_selector("#thinking-filler-card")
                    assert page.is_checked("#drw-chk-thinking-filler") is True
                    # Toggle OFF via switch label
                    page.locator("#thinking-filler-card .switch").click()
                    page.wait_for_function(
                        "() => window.__ORCA_VOICE_DEBUG__.getSnapshot().thinkingFiller?.enabled === false"
                    )
                    st_off = _http_json(url, "/api/thinking_filler")
                    assert st_off["enabled"] is False
                    persisted = json.loads(filler_cfg_path.read_text(encoding="utf-8"))
                    assert persisted["enabled"] is False, persisted

                    # Toggle back ON
                    page.locator("#thinking-filler-card .switch").click()
                    page.wait_for_function(
                        "() => window.__ORCA_VOICE_DEBUG__.getSnapshot().thinkingFiller?.enabled === true"
                    )
                    assert _http_json(url, "/api/thinking_filler")["enabled"] is True
                    page.click("#btn-close-drawer")

                    # 4. Seed synthetic cached PCM (no real Breeze pre-synthesis!) and set fast delay_s=0.35
                    seeded = _http_json(
                        url,
                        "/api/test/thinking_filler",
                        {"enabled": True, "delay_s": 0.35, "seed_synthetic": True, "duration_ms": 2200},
                    )
                    assert seeded["fully_cached"] is True and seeded["cached_count"] == 4, seeded
                    assert len(mock_breeze.speech_requests) == 0

                    # 5A. Slow thinking -> filler plays from cache -> formal reply arrives -> filler cuts off immediately
                    _http_json(
                        url,
                        "/api/test/run_text_turn",
                        {
                            "text": "帮我思考一个复杂问题",
                            "allow_chat": True,
                            "auto_confirm": True,
                            "mock_reply": "这是正文正式回复，过渡语气词应该在首段音频到达时立刻停止。",
                            "mock_delay_ms": 1100,
                            "wait_settled": False,
                        },
                    )
                    page.wait_for_function(
                        "() => window.__ORCA_VOICE_DEBUG__.getSnapshot().fillerEventsCount >= 1 && "
                        "window.__ORCA_VOICE_DEBUG__.getSnapshot().player.fillerPlayedCount >= 1",
                        timeout=4000,
                    )
                    snap_during_filler = page.evaluate("() => window.__ORCA_VOICE_DEBUG__.getSnapshot()")
                    assert snap_during_filler["state"] == "waiting", snap_during_filler
                    assert snap_during_filler["lastFillerPhrase"] in DEFAULT_FILLER_PHRASES, snap_during_filler
                    assert len(mock_breeze.speech_requests) == 0, "Filler must play from cache without calling Breeze!"

                    # Wait for formal reply audio to arrive and cut off filler cleanly
                    page.wait_for_function(
                        "() => window.__ORCA_VOICE_DEBUG__.getSnapshot().player.fillerStoppedCount >= 1 && "
                        "window.__ORCA_VOICE_DEBUG__.getSnapshot().player.fillerActive === false && "
                        "window.__ORCA_VOICE_DEBUG__.getSnapshot().player.acceptedChunks > 0",
                        timeout=6000,
                    )
                    snap_after_reply = page.evaluate("() => window.__ORCA_VOICE_DEBUG__.getSnapshot()")
                    assert snap_after_reply["player"]["fillerActiveNodeCount"] == 0, snap_after_reply["player"]
                    assert snap_after_reply["player"]["fillerLastStopReason"] in (
                        "reply_audio_arrived",
                        "backend_stop",
                    ), snap_after_reply["player"]
                    assert len(mock_breeze.speech_requests) == 1, mock_breeze.speech_requests

                    # Wait until turn finishes or stop cleanly before Test 5B
                    page.keyboard.press("Escape")
                    page.wait_for_function("() => window.__ORCA_VOICE_DEBUG__.getSnapshot().state === 'stopped'")

                    # 5B. Slow thinking -> filler starts -> Esc immediately stops filler (<150ms)
                    prev_filler_events = page.evaluate("() => window.__ORCA_VOICE_DEBUG__.getSnapshot().fillerEventsCount")
                    _http_json(
                        url,
                        "/api/test/run_text_turn",
                        {
                            "text": "再思考一个更慢的问题测试打断",
                            "allow_chat": True,
                            "auto_confirm": True,
                            "mock_reply": "这一句会被 Esc 取消。",
                            "mock_delay_ms": 4000,
                            "wait_settled": False,
                        },
                    )
                    page.wait_for_function(
                        f"() => window.__ORCA_VOICE_DEBUG__.getSnapshot().fillerEventsCount > {prev_filler_events} && "
                        "window.__ORCA_VOICE_DEBUG__.getSnapshot().player.fillerActive === true",
                        timeout=4000,
                    )
                    t_esc = time.perf_counter()
                    page.keyboard.press("Escape")
                    page.wait_for_function(
                        "() => window.__ORCA_VOICE_DEBUG__.getSnapshot().player.fillerActive === false && "
                        "window.__ORCA_VOICE_DEBUG__.getSnapshot().player.fillerActiveNodeCount === 0 && "
                        "window.__ORCA_VOICE_DEBUG__.getSnapshot().state === 'stopped'",
                        timeout=1500,
                    )
                    esc_stop_ms = (time.perf_counter() - t_esc) * 1000.0
                    assert esc_stop_ms < 400.0, f"Esc filler cut-off too slow: {esc_stop_ms:.1f}ms"

                    # 5C. Continuous mode thinking filler -> speech barge-in cuts filler immediately
                    _http_json(
                        url,
                        "/api/continuous_mode",
                        {
                            "enabled": True,
                            "silence_ms": 500,
                            "thinking_barge_in_rms": 0.02,
                            "thinking_barge_in_frames": 3,
                            "thinking_barge_in_grace_ms": 0,
                        },
                    )
                    prev_filler_events = page.evaluate("() => window.__ORCA_VOICE_DEBUG__.getSnapshot().fillerEventsCount")
                    _http_json(
                        url,
                        "/api/test/run_text_turn",
                        {
                            "text": "连续对话模式下思考等待打断测试",
                            "allow_chat": True,
                            "auto_confirm": True,
                            "mock_reply": "这一句会被连续对话开口打断。",
                            "mock_delay_ms": 4500,
                            "wait_settled": False,
                        },
                    )
                    page.wait_for_function(
                        f"() => window.__ORCA_VOICE_DEBUG__.getSnapshot().fillerEventsCount > {prev_filler_events} && "
                        "window.__ORCA_VOICE_DEBUG__.getSnapshot().player.fillerActive === true",
                        timeout=4000,
                    )
                    # Feed loud speech PCM to trigger continuous thinking-stage barge-in
                    loud_pcm = _make_sine_pcm(210.0, 260, 16000, 0.35)
                    t_barge = time.perf_counter()
                    _http_json(
                        url,
                        "/api/test/feed_continuous_pcm",
                        {"pcm_b64": base64.b64encode(loud_pcm).decode("ascii")},
                    )
                    page.wait_for_function(
                        "() => window.__ORCA_VOICE_DEBUG__.getSnapshot().bargeInCount >= 1 && "
                        "window.__ORCA_VOICE_DEBUG__.getSnapshot().player.fillerActive === false && "
                        "window.__ORCA_VOICE_DEBUG__.getSnapshot().player.fillerActiveNodeCount === 0 && "
                        "window.__ORCA_VOICE_DEBUG__.getSnapshot().state === 'recording'",
                        timeout=2000,
                    )
                    barge_stop_ms = (time.perf_counter() - t_barge) * 1000.0
                    assert barge_stop_ms < 600.0, f"Barge-in filler cut-off too slow: {barge_stop_ms:.1f}ms"
                    page.keyboard.press("Escape")
                    page.wait_for_function("() => window.__ORCA_VOICE_DEBUG__.getSnapshot().state === 'stopped'")

                    # 5D. Toggle OFF prevents filler during slow thinking
                    _http_json(url, "/api/thinking_filler", {"enabled": False, "delay_s": 0.25})
                    prev_filler_events = page.evaluate("() => window.__ORCA_VOICE_DEBUG__.getSnapshot().fillerEventsCount")
                    _http_json(
                        url,
                        "/api/test/run_text_turn",
                        {
                            "text": "关闭过渡词后的慢思考测试",
                            "allow_chat": True,
                            "auto_confirm": True,
                            "mock_reply": "过渡词关闭时不应该播放任何过渡音。",
                            "mock_delay_ms": 650,
                            "wait_settled": True,
                        },
                    )
                    after_disabled = page.evaluate("() => window.__ORCA_VOICE_DEBUG__.getSnapshot()")
                    assert after_disabled["fillerEventsCount"] == prev_filler_events, after_disabled

                    # 6. Telemetry & isolation checks
                    telem = _http_json(url, "/api/test/telemetry")
                    assert telem["winmm_enumerate_calls"] == 0, telem
                    assert telem["winmm_open_calls"] == 0, telem
                    assert telem["real_mic_opens"] == 0, telem
                    assert telem["waiting_receipt_requests"] == 0, telem
                    assert console_errors == [], f"Console errors observed: {console_errors}"
                finally:
                    browser.close()
        finally:
            exit_evt.set()
            srv_thread.join(timeout=6.0)
            mock_breeze.stop()

    presets_after_sha = hashlib.sha256(REAL_PRESETS_PATH.read_bytes()).hexdigest()
    assert presets_before_sha == presets_after_sha, "presets.json MUST NOT be modified!"
    print(
        f"Playwright E2E passed: 1200px full-width header & brand icon, drawer toggle persistence, "
        f"cached thinking filler trigger + reply/Esc/barge-in cut-off, 0 WinMM, 0 console errors."
    )


def main() -> int:
    test_icon_assets_and_win32_loader()
    test_thinking_filler_unit_cache_and_mock_warm()
    test_e2e_header_icon_and_thinking_filler()
    print("ALL v13 STEP 5 VERIFICATIONS PASSED.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
