"""Isolated unit + dual-pipeline + Playwright Headless Edge E2E regression suite for parasite v41 (backend_version=41):
Pure-CPU Zero-VRAM Three-Layer Local Audio Purification Pipeline (AEC + NS + Owner Voiceprint Gate).

STRICT ISOLATION GUARANTEES:
- Strictly injects `MockLoopbackCapture` + `MockSpeakerExtractor` + `fake_mic=True`.
- ZERO real microphone opens, ZERO WinMM calls, ZERO real WASAPI loopback hardware opens,
  ZERO real network traffic (only 127.0.0.1 mock servers).
- Persists test config & voiceprint ONLY inside a temporary directory (`audio-purifier.json` / `owner-voiceprint.json`).

Covers:
1. Layer 1 AEC (`BlockNLMSAEC` + `MockLoopbackCapture`):
   - Synthetic delayed multipath speaker echo suppressed by >10 dB while preserving near-end owner speech during double-talk.
   - Graceful degradation with `NullBlockedLoopbackCapture`.
2. Layer 2 NS (`RealtimeNoiseSuppressor`):
   - Stationary fan/broadband noise + 50 Hz hum reduced by >10 dB while preserving speech harmonics and t=0 onset, <2 ms/frame CPU.
3. Layer 3 Owner Voiceprint Gate (`AudioPurifierManager` + `MockSpeakerExtractor`):
   - Enrollment from PCM persists L2-normalized vector locally only (never leaked in API snapshots) & auto-enables gate.
   - 3 threshold levels (`strict=0.72`, `balanced=0.60`, `relaxed=0.48`) correctly gate borderline speakers.
   - Local Dual-Brain pipeline: non-owner VAD utterance is dropped BEFORE ASR & LLM (`asr_calls == 0`), owner utterance passes (`asr_calls == 1`).
   - Gemini Live pipeline: sliding-window gate mutes/drops non-owner PCM before WebSocket (`0 bytes sent`), forwards owner PCM cleanly.
   - Clear voiceprint deletes local file and restores unenrolled pass-through.
4. Headless Edge Playwright UI audit (Dark + Light themes):
   - `/api/status` reports `backend_version == 41` and `audio_purifier` readiness.
   - Drawer Tab 2 `#audio-purifier-card` renders cleanly in Dark & Light modes with 3 switches, threshold buttons, enroll/clear buttons,
     live status bar & privacy notice, WebSocket `audio_purifier_event` sync, 0 WinMM calls, 0 console/page errors.
"""

from __future__ import annotations

import asyncio
import base64
import http.server
import json
import math
from pathlib import Path
import socketserver
import sys
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional
import urllib.request

import numpy as np

sys.dont_write_bytecode = True

PROJECT_DIR = Path(__file__).resolve().parent.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from aiohttp import WSMsgType, web  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402

from audio_purifier import (  # noqa: E402
    AUDIO_PURIFIER_VERSION,
    AudioPurifierManager,
    BlockNLMSAEC,
    MockLoopbackCapture,
    NullBlockedLoopbackCapture,
    PURIFIER_SAMPLE_RATE,
    RealtimeNoiseSuppressor,
    VOICEPRINT_THRESHOLDS,
    float32_to_pcm_s16le,
    l2_normalize,
)
from mic_winmm import get_winmm_call_counts, set_winmm_blocked  # noqa: E402
from server import CompanionServer  # noqa: E402


def _make_tone_f32(freqs: List[float], duration_s: float, *, amp: float = 0.30, sr: int = PURIFIER_SAMPLE_RATE) -> np.ndarray:
    n = max(1, int(round(sr * duration_s)))
    t = np.arange(n, dtype=np.float32) / float(sr)
    sig = np.zeros(n, dtype=np.float32)
    weight = amp / max(1, len(freqs))
    for f in freqs:
        sig += weight * np.sin(2.0 * math.pi * f * t).astype(np.float32)
    return np.clip(sig, -0.95, 0.95)


class MockSpeakerExtractor:
    """Deterministic CPU speaker embedding mock driven by dominant spectral band (0 real ONNX/mic).

    - Band A (~180 Hz, owner)      -> unit vector e0
    - Band B (~310 Hz, borderline) -> 0.65 * e0 + 0.76 * e1  (cosine with owner = 0.65)
    - Band C (~520 Hz, non-owner)  -> unit vector e1         (cosine with owner = 0.00)
    """

    def __init__(self, dim: int = 16) -> None:
        self._dim = dim
        self.model_available = True
        self.ready = True
        self.error = ""
        self.model_name = "mock-3dspeaker-cpu.onnx"
        self.extract_calls = 0

    @property
    def dim(self) -> int:
        return self._dim

    def warm(self) -> bool:
        self.ready = True
        return True

    def extract_embedding(self, audio_f32: np.ndarray, sample_rate: int = PURIFIER_SAMPLE_RATE) -> Optional[np.ndarray]:
        self.extract_calls += 1
        arr = np.asarray(audio_f32, dtype=np.float32).reshape(-1)
        if arr.size < int(sample_rate * 0.25):
            return None
        rms = float(np.sqrt(np.mean(arr * arr)))
        if rms < 0.005:
            return None

        spec = np.abs(np.fft.rfft(arr))
        freqs = np.fft.rfftfreq(arr.size, d=1.0 / float(sample_rate))
        peak_hz = float(freqs[int(np.argmax(spec))])

        vec = np.zeros(self._dim, dtype=np.float32)
        if peak_hz < 250.0:
            vec[0] = 1.0  # Owner
        elif peak_hz < 400.0:
            vec[0] = 0.65  # Borderline (passes 0.48 & 0.60, rejected by 0.72)
            vec[1] = math.sqrt(max(0.0, 1.0 - 0.65 * 0.65))
        else:
            vec[1] = 1.0  # Non-owner (cosine = 0.0)
        return l2_normalize(vec)


class _CountingMockASR:
    model_id = "mock-qwen3-asr"
    provider = "cpu"
    num_threads = 1
    native_hotwords_supported = False

    def __init__(self) -> None:
        self.calls: List[int] = []

    def transcribe(self, audio_f32: np.ndarray) -> str:
        self.calls.append(int(np.asarray(audio_f32).size))
        return "主人你好"


class _MockVAD:
    ready = True
    model_path = Path("mock_silero_vad.onnx")

    def warm(self) -> None:
        return

    def reset(self) -> None:
        return

    def score_frame(self, frame_f32: np.ndarray):
        rms = float(np.sqrt(np.mean(frame_f32 * frame_f32)))
        prob = 0.92 if rms >= 0.025 else 0.03
        return prob, rms


class _StubBreezeHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def do_GET(self) -> None:
        if self.path == "/health":
            payload = {"status": "ok", "sample_rate": 24000}
        elif self.path == "/v1/voices":
            payload = {"voices": [{"voice_id": "v41-locked-voice", "name": "v41测试音色", "duration_sec": 3.2}]}
        else:
            self.send_response(404)
            self.end_headers()
            return
        body = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class _ReusableTCPServer(socketserver.TCPServer):
    allow_reuse_address = True


class MockGeminiLiveWSServer:
    """Local 127.0.0.1 mock BidiGenerateContent server capturing every uplink audio chunk."""

    def __init__(self) -> None:
        self.audio_chunks: List[bytes] = []
        self.audio_stream_ends: int = 0
        self.setup_count: int = 0
        self.lock = threading.Lock()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._runner: Optional[web.AppRunner] = None
        self.port: int = 0

    def reset_stats(self) -> None:
        with self.lock:
            self.audio_chunks.clear()
            self.audio_stream_ends = 0

    def total_audio_bytes(self) -> int:
        with self.lock:
            return sum(len(c) for c in self.audio_chunks)

    async def _handle_ws(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(max_msg_size=8 * 1024 * 1024)
        await ws.prepare(request)
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                continue
            try:
                data = json.loads(msg.data)
            except Exception:
                continue
            if "setup" in data:
                with self.lock:
                    self.setup_count += 1
                await ws.send_str(json.dumps({"setupComplete": {}}))
            elif "realtimeInput" in data:
                ri = data["realtimeInput"]
                if isinstance(ri, dict):
                    aud = ri.get("audio")
                    if isinstance(aud, dict) and aud.get("data"):
                        raw = base64.b64decode(aud["data"])
                        with self.lock:
                            self.audio_chunks.append(raw)
                    if ri.get("audioStreamEnd"):
                        with self.lock:
                            self.audio_stream_ends += 1
        return ws

    def start(self) -> str:
        ready = threading.Event()

        def _run() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._loop = loop
            app = web.Application()
            app.router.add_get("/ws", self._handle_ws)
            runner = web.AppRunner(app, access_log=None)
            loop.run_until_complete(runner.setup())
            site = web.TCPSite(runner, "127.0.0.1", 0)
            loop.run_until_complete(site.start())
            self._runner = runner
            self.port = int(site._server.sockets[0].getsockname()[1])
            ready.set()
            try:
                loop.run_forever()
            finally:
                loop.run_until_complete(runner.cleanup())
                loop.close()

        self._thread = threading.Thread(target=_run, name="mock-live-ws-v41", daemon=True)
        self._thread.start()
        assert ready.wait(timeout=5.0), "Mock Gemini Live server failed to start"
        return f"ws://127.0.0.1:{self.port}/ws"

    def stop(self) -> None:
        if self._loop is not None and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._loop.stop)
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=3.0)


def _http_json(url: str, method: str = "GET", body: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with opener.open(req, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


def test_1_aec_and_ns_dsp() -> None:
    print("[1/4] Verifying Layer 1 AEC (>10 dB echo suppression + double-talk) & Layer 2 NS (<2 ms/frame)...")
    rng = np.random.default_rng(2026)
    sr = PURIFIER_SAMPLE_RATE
    n_total = sr * 3
    t = np.arange(n_total, dtype=np.float32) / float(sr)

    # Far-end speaker playback: broadband music-like signal
    far = np.clip(
        rng.normal(0.0, 0.22, n_total).astype(np.float32)
        + 0.16 * np.sin(2.0 * math.pi * 340.0 * t).astype(np.float32)
        + 0.10 * np.sin(2.0 * math.pi * 510.0 * t).astype(np.float32),
        -0.90,
        0.90,
    )
    # Delayed multipath acoustic echo path (8 ms + 17 ms reflections)
    echo = np.zeros(n_total, dtype=np.float32)
    echo[128:] += 0.62 * far[:-128]
    echo[272:] += 0.24 * far[:-272]
    # Near-end owner speech during [2.0s, 3.0s]
    near = np.zeros(n_total, dtype=np.float32)
    near[sr * 2 :] = (
        0.34 * np.sin(2.0 * math.pi * 210.0 * t[sr * 2 :])
        + 0.16 * np.sin(2.0 * math.pi * 420.0 * t[sr * 2 :])
    ).astype(np.float32)
    mic = np.clip(echo + near, -0.98, 0.98)

    mock_lb = MockLoopbackCapture(capacity_samples=sr * 6)
    mock_lb.start()
    mock_lb.push_float32(far)
    mgr = AudioPurifierManager(
        loopback_capture=mock_lb,
        speaker_extractor=MockSpeakerExtractor(),
        allow_real_loopback=False,
    )
    mgr.update_config(aec_enabled=True, ns_enabled=False)

    out_chunks: List[np.ndarray] = []
    for off in range(0, n_total, 512):
        out_chunks.append(mgr.process_float32(mic[off : off + 512]))
    out = np.concatenate(out_chunks)

    # Check echo suppression during converged single-talk [1.0s, 2.0s]
    in_pow = float(np.mean(mic[sr : sr * 2] ** 2))
    out_pow = float(np.mean(out[sr : sr * 2] ** 2))
    erle_db = 10.0 * math.log10(in_pow / max(out_pow, 1e-12))
    assert erle_db > 10.0, f"Expected AEC echo suppression >10 dB, got {erle_db:.2f} dB"

    # Check near-end owner speech preserved during double-talk [2.0s, 3.0s]
    near_seg = near[sr * 2 :]
    out_dt = out[sr * 2 :]
    dt_corr = float(np.dot(near_seg, out_dt) / (np.linalg.norm(near_seg) * np.linalg.norm(out_dt) + 1e-9))
    dt_rms_ratio = float(np.sqrt(np.mean(out_dt ** 2)) / np.sqrt(np.mean(near_seg ** 2)))
    assert dt_corr > 0.85, f"Double-talk near-end correlation too low: {dt_corr:.3f}"
    assert 0.70 <= dt_rms_ratio <= 1.25, f"Double-talk RMS ratio distorted: {dt_rms_ratio:.3f}"

    # Verify graceful degradation with NullBlockedLoopbackCapture
    null_mgr = AudioPurifierManager(
        loopback_capture=NullBlockedLoopbackCapture(),
        speaker_extractor=MockSpeakerExtractor(),
        allow_real_loopback=False,
    )
    assert null_mgr.start_loopback() is False
    assert null_mgr.snapshot()["loopback_available"] is False
    safe_out = null_mgr.process_float32(near[sr * 2 : sr * 2 + 512])
    assert safe_out.size == 512

    # Layer 2 NS: stationary broadband fan noise + 50 Hz hum vs speech
    ns = RealtimeNoiseSuppressor()
    t2 = np.arange(sr * 2, dtype=np.float32) / float(sr)
    noise = (rng.normal(0.0, 0.04, sr * 2) + 0.08 * np.sin(2.0 * math.pi * 50.0 * t2)).astype(np.float32)
    speech = (0.28 * np.sin(2.0 * math.pi * 240.0 * t2[:sr]) + 0.14 * np.sin(2.0 * math.pi * 480.0 * t2[:sr])).astype(np.float32)
    noisy = noise.copy()
    noisy[sr:] += speech
    ns_out = np.concatenate([ns.process(noisy[i : i + 512]) for i in range(0, noisy.size, 512)])
    noise_in = float(np.mean(noise[sr // 2 : sr] ** 2))
    noise_out = float(np.mean(ns_out[sr // 2 : sr] ** 2))
    ns_db = 10.0 * math.log10(noise_in / max(noise_out, 1e-12))
    sp_keep = float(np.sqrt(np.mean(ns_out[sr + 1024 :] ** 2)) / np.sqrt(np.mean(speech ** 2)))
    avg_ms = ns.stats()["ns_avg_frame_ms"]
    assert ns_db > 10.0, f"Expected NS noise reduction >10 dB, got {ns_db:.2f} dB"
    assert sp_keep > 0.78, f"NS over-attenuated speech: keep={sp_keep:.3f}"
    assert avg_ms < 2.0, f"NS frame latency exceeded 2ms budget: {avg_ms:.3f} ms"

    print(
        f"    PASSED: AEC={erle_db:.1f} dB (DT corr={dt_corr:.3f}, ratio={dt_rms_ratio:.3f}); "
        f"NS={ns_db:.1f} dB (speech_keep={sp_keep:.3f}, avg={avg_ms:.3f} ms/frame)."
    )


def test_2_voiceprint_enroll_and_thresholds() -> None:
    print("[2/4] Verifying Layer 3 voiceprint enrollment, local-only storage & 3 threshold levels...")
    with tempfile.TemporaryDirectory(prefix="parasite-v41-vp-") as td:
        tmp = Path(td)
        cfg_path = tmp / "audio-purifier.json"
        vp_path = tmp / "owner-voiceprint.json"
        mgr = AudioPurifierManager(
            config_path=cfg_path,
            voiceprint_path=vp_path,
            loopback_capture=NullBlockedLoopbackCapture(),
            speaker_extractor=MockSpeakerExtractor(),
            allow_real_loopback=False,
        )

        owner_audio = _make_tone_f32([180.0], 2.6, amp=0.35)
        borderline_audio = _make_tone_f32([310.0], 1.2, amp=0.35)
        stranger_audio = _make_tone_f32([520.0], 1.2, amp=0.35)

        # Unenrolled -> default pass-through
        assert mgr.voiceprint_enrolled is False
        assert mgr.voiceprint_enabled is False
        pre_res = mgr.verify_utterance(stranger_audio)
        assert pre_res.allowed is True and pre_res.reason == "bypassed_unenrolled"

        # Enroll owner -> saves locally & auto-enables
        enroll_res = mgr.enroll_from_audio(owner_audio)
        assert enroll_res["ok"] is True, enroll_res
        assert mgr.voiceprint_enrolled is True
        assert mgr.voiceprint_enabled is True
        assert vp_path.is_file(), "owner-voiceprint.json must be persisted locally"
        raw_vp = json.loads(vp_path.read_text(encoding="utf-8"))
        assert raw_vp["local_only"] is True and len(raw_vp["embedding"]) == 16
        snap = mgr.snapshot()
        assert "embedding" not in snap, "Raw voiceprint vector must NEVER be exposed in snapshot"
        assert snap["voiceprint_uploaded_to_cloud"] is False

        # Reload from disk into a fresh manager instance
        mgr2 = AudioPurifierManager(
            config_path=cfg_path,
            voiceprint_path=vp_path,
            loopback_capture=NullBlockedLoopbackCapture(),
            speaker_extractor=MockSpeakerExtractor(),
            allow_real_loopback=False,
        )
        assert mgr2.voiceprint_enrolled is True and mgr2.voiceprint_enabled is True

        # Threshold checks: borderline has cosine=0.65
        # balanced (0.60): owner PASS, borderline PASS, stranger BLOCK
        mgr2.update_config(voiceprint_threshold_level="balanced")
        assert mgr2.voiceprint_threshold == VOICEPRINT_THRESHOLDS["balanced"] == 0.60
        assert mgr2.verify_utterance(owner_audio).allowed is True
        assert mgr2.verify_utterance(borderline_audio).allowed is True
        assert mgr2.verify_utterance(stranger_audio).allowed is False

        # strict (0.72): owner PASS, borderline BLOCK, stranger BLOCK
        mgr2.update_config(voiceprint_threshold_level="strict")
        assert mgr2.voiceprint_threshold == VOICEPRINT_THRESHOLDS["strict"] == 0.72
        assert mgr2.verify_utterance(owner_audio).allowed is True
        assert mgr2.verify_utterance(borderline_audio).allowed is False
        assert mgr2.verify_utterance(stranger_audio).allowed is False

        # relaxed (0.48): owner PASS, borderline PASS, stranger BLOCK
        mgr2.update_config(voiceprint_threshold_level="relaxed")
        assert mgr2.voiceprint_threshold == VOICEPRINT_THRESHOLDS["relaxed"] == 0.48
        assert mgr2.verify_utterance(owner_audio).allowed is True
        assert mgr2.verify_utterance(borderline_audio).allowed is True
        assert mgr2.verify_utterance(stranger_audio).allowed is False

        # Clear voiceprint -> removes local file, disables gate, passes through
        clr = mgr2.clear_voiceprint()
        assert clr["ok"] is True
        assert not vp_path.exists()
        assert mgr2.voiceprint_enrolled is False
        assert mgr2.voiceprint_enabled is False
        assert mgr2.verify_utterance(stranger_audio).allowed is True

    print("    PASSED: local-only enrollment, persistence reload, strict/balanced/relaxed gating & clear.")


def test_3_and_4_dual_pipelines_and_playwright_ui() -> None:
    print("[3/4] Verifying Local Dual-Brain & Gemini Live voiceprint gating + HTTP/WS APIs...")
    set_winmm_blocked(True)

    breeze_srv = _ReusableTCPServer(("127.0.0.1", 0), _StubBreezeHandler)
    breeze_port = breeze_srv.server_address[1]
    threading.Thread(target=breeze_srv.serve_forever, daemon=True).start()
    mock_live = MockGeminiLiveWSServer()
    live_ws_url = mock_live.start()

    with tempfile.TemporaryDirectory(prefix="parasite-v41-e2e-") as td:
        tmp = Path(td)
        presets_path = tmp / "presets.json"
        presets_path.write_text(
            json.dumps(
                {
                    "active_id": "v41",
                    "presets": [
                        {
                            "id": "v41",
                            "name": "v41测试",
                            "voice_id": "v41-locked-voice",
                            "instruction": "Speak clearly.",
                            "cfg_scale": 1.0,
                            "seed": 42,
                        }
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        ap_cfg_path = tmp / "audio-purifier.json"
        vp_path = tmp / "owner-voiceprint.json"
        ve_cfg_path = tmp / "voice-engine.json"

        mock_ext = MockSpeakerExtractor()
        mock_lb = MockLoopbackCapture()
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
            chat_config_path=tmp / "chat-backend.json",
            orca_target_config_path=tmp / "orca-target.json",
            auto_discover_orca_targets=False,
            async_prefetch_orca_targets=False,
            allow_filler_warm=False,
            dual_brain_config_path=tmp / "dual-brain.json",
            voice_engine_config_path=ve_cfg_path,
            desktop_control_config_path=tmp / "desktop-control.json",
            screen_vision_config_path=tmp / "screen-vision.json",
            audio_purifier_config_path=ap_cfg_path,
            owner_voiceprint_path=vp_path,
            loopback_capture=mock_lb,
            speaker_extractor=mock_ext,
        )
        # Swap ASR & VAD with deterministic in-memory mocks for local dual-brain gating check
        counting_asr = _CountingMockASR()
        srv.bridge.asr = counting_asr
        srv.bridge._cont_vad = _MockVAD()
        srv.bridge._cont_detector.vad = srv.bridge._cont_vad
        srv.bridge._cont_detector.update_config(silence_ms=350, continuation_protection=False, smart_turn_enabled=False)

        loop = asyncio.new_event_loop()
        runner_holder: List[Any] = []
        started = threading.Event()

        def _run_srv() -> None:
            asyncio.set_event_loop(loop)
            runner = loop.run_until_complete(srv.start())
            runner_holder.append(runner)
            started.set()
            try:
                loop.run_forever()
            finally:
                srv.bridge.shutdown()
                loop.run_until_complete(runner.cleanup())
                loop.close()

        th = threading.Thread(target=_run_srv, name="companion-v41-test", daemon=True)
        th.start()
        assert started.wait(timeout=8.0), "CompanionServer failed to start"
        base_url = f"http://127.0.0.1:{srv.actual_port}"

        try:
            # 1. Verify /api/status reports backend_version=41 & audio_purifier
            st = _http_json(f"{base_url}/api/status")
            assert st["backend_version"] == AUDIO_PURIFIER_VERSION == 41, st.get("backend_version")
            ap0 = st["audio_purifier"]
            assert ap0["aec_enabled"] is True and ap0["ns_enabled"] is True
            assert ap0["voiceprint_enrolled"] is False and ap0["voiceprint_enabled"] is False
            assert ap0["uses_vram"] is False and ap0["cpu_only"] is True

            # 2. Enroll owner via POST /api/audio_purifier/enroll (direct PCM b64, 0 WinMM)
            owner_pcm = float32_to_pcm_s16le(_make_tone_f32([180.0], 2.5, amp=0.35))
            enroll_resp = _http_json(
                f"{base_url}/api/audio_purifier/enroll",
                method="POST",
                body={"pcm_b64": base64.b64encode(owner_pcm).decode("ascii")},
            )
            assert enroll_resp["ok"] is True, enroll_resp
            assert enroll_resp["audio_purifier"]["voiceprint_enrolled"] is True
            assert enroll_resp["audio_purifier"]["voiceprint_enabled"] is True
            assert vp_path.is_file()

            # 3. Pipeline A: Local Dual-Brain continuous VAD -> non-owner blocked BEFORE ASR, owner passes!
            cont_on = _http_json(f"{base_url}/api/continuous_mode", method="POST", body={"enabled": True})
            assert cont_on["continuous_mode"] is True, cont_on

            stranger_pcm = float32_to_pcm_s16le(_make_tone_f32([520.0], 0.9, amp=0.35))
            silence_pcm = b"\x00\x00" * int(PURIFIER_SAMPLE_RATE * 0.55)
            # Feed non-owner speech + silence tail
            res_feed1 = srv.bridge.test_feed_continuous_pcm(stranger_pcm + silence_pcm)
            assert res_feed1["ok"] is True
            time.sleep(0.18)
            ap_after_stranger = _http_json(f"{base_url}/api/audio_purifier")
            assert len(counting_asr.calls) == 0, f"Non-owner utterance MUST NOT trigger ASR! calls={counting_asr.calls}"
            assert ap_after_stranger["blocked_non_owner_count"] >= 1, ap_after_stranger

            # Feed owner speech + silence tail -> MUST reach ASR!
            owner_utt_pcm = float32_to_pcm_s16le(_make_tone_f32([180.0], 0.9, amp=0.35))
            res_feed2 = srv.bridge.test_feed_continuous_pcm(owner_utt_pcm + silence_pcm)
            assert res_feed2["ok"] is True
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and len(counting_asr.calls) == 0:
                time.sleep(0.05)
            assert len(counting_asr.calls) >= 1, "Owner utterance must pass voiceprint gate and invoke ASR"

            # Turn off continuous mode before switching to Gemini Live
            _http_json(f"{base_url}/api/continuous_mode", method="POST", body={"enabled": False})

            # 4. Pipeline B: Gemini Live sliding-window voiceprint gate BEFORE WebSocket uplink!
            ve_res = _http_json(
                f"{base_url}/api/voice_engine",
                method="POST",
                body={
                    "voice_engine_mode": "gemini_live",
                    "ws_url": live_ws_url,
                    "auto_connect": True,
                },
            )
            assert ve_res["ok"] is True, ve_res
            assert srv.bridge._live_client.is_connected is True

            cont_live = _http_json(f"{base_url}/api/continuous_mode", method="POST", body={"enabled": True})
            assert cont_live["continuous_mode"] is True and cont_live["continuous_state"] == "live_duplex"
            mock_live.reset_stats()
            before_blocks = _http_json(f"{base_url}/api/audio_purifier")["blocked_non_owner_count"]

            # Feed 1.0s non-owner speech into Gemini Live continuous mic -> MUST push 0 bytes to WS!
            srv.bridge.test_feed_continuous_pcm(float32_to_pcm_s16le(_make_tone_f32([520.0], 1.0, amp=0.35)))
            time.sleep(0.20)
            assert mock_live.total_audio_bytes() == 0, (
                f"Non-owner speech leaked to Gemini Live WS! bytes={mock_live.total_audio_bytes()}"
            )
            after_live_block = _http_json(f"{base_url}/api/audio_purifier")["blocked_non_owner_count"]
            assert after_live_block > before_blocks, "blocked_non_owner_count must increment on Gemini Live mute"

            # Feed 0.8s silence to reset gate, then 1.0s owner speech -> MUST forward to Gemini Live WS!
            srv.bridge.test_feed_continuous_pcm(b"\x00\x00" * int(PURIFIER_SAMPLE_RATE * 0.85))
            srv.bridge.test_feed_continuous_pcm(float32_to_pcm_s16le(_make_tone_f32([180.0], 1.0, amp=0.35)))
            deadline = time.monotonic() + 2.5
            while time.monotonic() < deadline and mock_live.total_audio_bytes() == 0:
                time.sleep(0.05)
            assert mock_live.total_audio_bytes() > 0, "Owner speech must be forwarded to Gemini Live WebSocket"

            _http_json(f"{base_url}/api/continuous_mode", method="POST", body={"enabled": False})
            _http_json(f"{base_url}/api/voice_engine", method="POST", body={"voice_engine_mode": "local_dual_brain"})

            print("    PASSED: Local Dual-Brain & Gemini Live voiceprint gating verified with 0 leaks.")

            # 5. Headless Edge Playwright UI Audit (Dark + Light themes, 0 console errors)
            print("[4/4] Verifying Drawer Audio Purifier card in Headless Edge (Dark + Light themes)...")
            console_errors: List[str] = []
            page_errors: List[str] = []

            with sync_playwright() as p:
                try:
                    browser = p.chromium.launch(channel="msedge", headless=True)
                except Exception:
                    browser = p.chromium.launch(headless=True)
                page = browser.new_page(viewport={"width": 1180, "height": 720})
                page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
                page.on("pageerror", lambda err: page_errors.append(str(err)))
                page.goto(base_url, wait_until="networkidle")
                page.wait_for_function("() => window.__ORCA_VOICE_DEBUG__ && window.__ORCA_VOICE_DEBUG__.getSnapshot().backendVersion === 41")

                # Open settings drawer -> Tab 2 (对话与后端)
                page.click("#btn-presets")
                page.wait_for_selector("#presets-drawer:not([hidden])")
                page.click('.d-tab[data-tab="chat"]')
                page.wait_for_selector("#audio-purifier-card", state="visible")

                # Verify Dark theme card state (currently enrolled & enabled)
                card_dark = page.evaluate(
                    """() => {
                        const c = document.getElementById('audio-purifier-card');
                        const r = c.getBoundingClientRect();
                        return {
                            theme: document.documentElement.dataset.theme,
                            visible: r.width > 200 && r.height > 150,
                            badge: document.getElementById('audio-purifier-badge').textContent,
                            aec: document.getElementById('drw-chk-ap-aec').checked,
                            ns: document.getElementById('drw-chk-ap-ns').checked,
                            vp: document.getElementById('drw-chk-ap-voiceprint').checked,
                            enrollText: document.getElementById('drw-btn-ap-enroll').textContent,
                            clearHidden: document.getElementById('drw-btn-ap-clear').hidden,
                            statusText: document.getElementById('audio-purifier-status-text').textContent,
                            privacyText: document.getElementById('audio-purifier-privacy-note').textContent,
                        };
                    }"""
                )
                assert card_dark["theme"] == "dark" and card_dark["visible"], card_dark
                assert card_dark["aec"] is True and card_dark["ns"] is True and card_dark["vp"] is True, card_dark
                assert card_dark["clearHidden"] is False, card_dark
                assert "重新录入" in card_dark["enrollText"], card_dark
                assert "绝不上传云端" in card_dark["privacyText"], card_dark
                assert "已拦截非主人" in card_dark["statusText"], card_dark

                # Switch threshold to strict via UI click & verify backend updated
                page.click("#btn-ap-thresh-strict")
                page.wait_for_function("() => document.getElementById('btn-ap-thresh-strict').classList.contains('active')")
                assert _http_json(f"{base_url}/api/audio_purifier")["voiceprint_threshold_level"] == "strict"

                # Toggle NS off via UI switch & verify backend updated
                page.locator("#drw-chk-ap-ns").evaluate("el => el.click()")
                page.wait_for_function("() => window.__ORCA_VOICE_DEBUG__.getSnapshot().audioPurifier?.ns_enabled === false")
                assert _http_json(f"{base_url}/api/audio_purifier")["ns_enabled"] is False
                # Toggle NS back on
                page.locator("#drw-chk-ap-ns").evaluate("el => el.click()")
                page.wait_for_function("() => window.__ORCA_VOICE_DEBUG__.getSnapshot().audioPurifier?.ns_enabled === true")

                # Switch to Light theme & verify rendering + zero overflow
                page.evaluate("() => window.__ORCA_VOICE_DEBUG__.setTheme('light')")
                page.wait_for_function("() => document.documentElement.dataset.theme === 'light'")
                card_light = page.evaluate(
                    """() => {
                        const c = document.getElementById('audio-purifier-card');
                        const r = c.getBoundingClientRect();
                        const body = document.querySelector('.drawer-body');
                        return {
                            theme: document.documentElement.dataset.theme,
                            visible: r.width > 200 && r.height > 150,
                            overflowX: body.scrollWidth - body.clientWidth,
                            btnBg: getComputedStyle(document.getElementById('btn-ap-thresh-strict')).backgroundColor,
                        };
                    }"""
                )
                assert card_light["theme"] == "light" and card_light["visible"], card_light
                assert card_light["overflowX"] <= 2, card_light

                # Click Clear Voiceprint button -> verify UI transitions back to unenrolled state
                page.click("#drw-btn-ap-clear")
                page.wait_for_function("() => window.__ORCA_VOICE_DEBUG__.getSnapshot().audioPurifier?.voiceprint_enrolled === false")
                cleared_ui = page.evaluate(
                    """() => ({
                        vpChecked: document.getElementById('drw-chk-ap-voiceprint').checked,
                        clearHidden: document.getElementById('drw-btn-ap-clear').hidden,
                        enrollText: document.getElementById('drw-btn-ap-enroll').textContent,
                        statusText: document.getElementById('audio-purifier-status-text').textContent,
                    })"""
                )
                assert cleared_ui["vpChecked"] is False and cleared_ui["clearHidden"] is True, cleared_ui
                assert "录入主人声纹" in cleared_ui["enrollText"], cleared_ui
                assert "声纹未录入" in cleared_ui["statusText"], cleared_ui

                browser.close()

            assert not console_errors, f"Console errors in Headless Edge: {console_errors}"
            assert not page_errors, f"Page errors in Headless Edge: {page_errors}"

            # Verify 0 WinMM calls across the entire test suite!
            winmm = get_winmm_call_counts()
            assert winmm["enumerate"] == 0 and winmm["open"] == 0, f"WinMM was touched! {winmm}"
            print("    PASSED: Headless Edge Dark & Light themes verified, 0 console errors, 0 WinMM calls.")
        finally:
            loop.call_soon_threadsafe(loop.stop)
            th.join(timeout=4.0)
            mock_live.stop()
            breeze_srv.shutdown()
            breeze_srv.server_close()


def main() -> int:
    test_1_aec_and_ns_dsp()
    test_2_voiceprint_enroll_and_thresholds()
    test_3_and_4_dual_pipelines_and_playwright_ui()
    print(
        "E2E test passed: v41 backend_version=41, pure-CPU 3-layer AudioPurifier "
        "(AEC >10dB + NS <2ms + 3D-Speaker voiceprint gating for Local & Gemini Live) "
        "+ Headless Edge Dark/Light drawer verified with 0 WinMM & 0 console errors."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
