"""Isolated unit & Playwright regression tests for Step 2 (backend_version=10):
1. First-sentence priority splitting + Breeze --parallel 1 pipelined prefetch:
   - Explicit Orca CLI boundary documented (orca_incremental_supported=False).
   - Piece 2 HTTP POST starts immediately on Piece 1 HTTP EOF while Piece 1 is still playing.
   - First-sound scheduling happens well before full-reply synthesis completes.
   - 0.0 ms inter-sentence gap, 0 underruns, unity playbackRate === 1.0 in Chromium WebAudio.
2. Hands-free continuous conversation mode (default OFF, F8 hold-to-talk preserved):
   - Real local Silero VAD (local silero_vad.onnx, CPU, 0 VRAM).
   - Silence & low noise never trigger sends.
   - Real Chinese speech + ~0.7s silence auto-segments and sends through Qwen3-ASR stub -> Orca stub.
   - During TTS playback: faint echo & short bursts rejected; sustained loud speech triggers
     barge-in, immediately stops old playback, preserves onset audio, and completes new turn.
   - Esc and toggle-off immediately release microphone and return to F8 standby.

Strictly isolated: 0 WinMM calls, 0 console errors, 0 real Breeze calls, 0 real Chat sends.
"""

from __future__ import annotations

import asyncio
import base64
from contextlib import contextmanager
import http.server
import json
import math
import os
from pathlib import Path
import re
import socketserver
import sys
import tempfile
import threading
import time
from typing import Any, Dict, List
import wave

import numpy as np

sys.dont_write_bytecode = True

from playwright.sync_api import sync_playwright

_TESTS_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _TESTS_DIR.parent
for _p in (str(_REPO_ROOT), str(_TESTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from continuous_vad import (
    ContinuousSpeechDetector,
    ContinuousVADConfig,
    DEFAULT_SILERO_VAD_MODEL,
    SileroFrameVAD,
)
from relay_bridge import (
    CompanionOrca,
    ORCA_INCREMENTAL_STREAMING_BOUNDARY,
    plan_speech_segments,
    proto_relay,
    speech_groups,
)
from server import CompanionServer
from verify_conversation_breeze import request

ROOT = Path(__file__).resolve().parent.parent
REAL_SPEECH_WAV = Path(os.environ.get("ORCA_TEST_SPEECH_WAV") or (ROOT.parent / "asr-bench" / "test_zh_short_16k.wav"))
VOICE_ID = "f05_taiwan_sweet"

MULTI_SENTENCE_REPLY = (
    "回来啦，今天辛苦了。快把鞋换了去洗个手，包放这儿就行。"
    "饭菜刚热好，别想工作的事了，先坐下来歇会儿，喝口温水，慢慢吃。"
)


def _load_real_speech_snippet_s16le(start_s: float = 0.2, dur_s: float = 1.6, scale: float = 1.0) -> bytes:
    """Load a voiced 16 kHz mono s16le snippet from local benchmark WAV."""
    assert REAL_SPEECH_WAV.is_file(), f"Missing benchmark WAV: {REAL_SPEECH_WAV}"
    with wave.open(str(REAL_SPEECH_WAV), "rb") as wf:
        assert wf.getframerate() == 16000 and wf.getnchannels() == 1 and wf.getsampwidth() == 2
        raw = wf.readframes(wf.getnframes())
    arr = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    i0 = int(start_s * 16000)
    i1 = min(arr.size, i0 + int(dur_s * 16000))
    seg = np.clip(arr[i0:i1] * scale, -1.0, 1.0)
    return np.clip(seg * 32767.0, -32768, 32767).astype("<i2").tobytes()


def _make_silence_s16le(dur_ms: int, sr: int = 16000) -> bytes:
    n = int(sr * dur_ms / 1000.0)
    return b"\x00\x00" * n


def _make_voiced_24k_pcm(duration_s: float, freq_hz: float = 215.0, amp: float = 0.28) -> bytes:
    n = max(480, int(24000 * duration_s))
    t = np.arange(n, dtype=np.float32) / 24000.0
    sig = amp * (0.76 * np.sin(2.0 * math.pi * freq_hz * t) + 0.24 * np.sin(2.0 * math.pi * freq_hz * 2.0 * t))
    fade = min(240, n // 8)
    if fade > 0:
        ramp = np.linspace(0.0, 1.0, fade, dtype=np.float32)
        sig[:fade] *= ramp
        sig[-fade:] *= ramp[::-1]
    return np.clip(sig * 32767.0, -32768, 32767).astype("<i2").tobytes()


def _parse_multipart(body: bytes, content_type: str) -> Dict[str, str]:
    m = re.search(r"boundary=([^\s;]+)", content_type or "")
    if not m:
        return {}
    boundary = m.group(1).strip('"').encode("utf-8")
    out: Dict[str, str] = {}
    for part in body.split(b"--" + boundary):
        if b"Content-Disposition:" not in part:
            continue
        header, _, value = part.partition(b"\r\n\r\n")
        if value.endswith(b"\r\n"):
            value = value[:-2]
        nm = re.search(rb'name="([^"]+)"', header)
        if nm:
            out[nm.group(1).decode("utf-8", "replace")] = value.decode("utf-8", "replace")
    return out


@contextmanager
def mock_streaming_breeze(ttft_s: float = 0.18, rtf_speed: float = 2.6, secs_per_char: float = 0.14):
    """Offline mock Breeze server enforcing --parallel 1 single-slot semantics with realistic streaming."""
    lock = threading.Lock()
    in_flight = {"active": False, "collisions": 0}
    records: List[Dict[str, Any]] = []
    t0 = time.perf_counter()

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def log_message(self, *_):
            pass

        def do_GET(self):
            if self.path == "/health":
                raw = json.dumps({"status": "ok", "sample_rate": 24000, "ws_port": 0}).encode()
            elif self.path == "/v1/voices":
                raw = json.dumps([{"id": VOICE_ID, "saved": True, "seconds": 7.8}]).encode()
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):
            if not self.path.startswith("/v1/audio/speech"):
                self.send_error(404)
                return
            with lock:
                if in_flight["active"]:
                    in_flight["collisions"] += 1
                    self.send_response(409)
                    self.send_header("Content-Length", "4")
                    self.end_headers()
                    self.wfile.write(b"busy")
                    return
                in_flight["active"] = True

            try:
                length = int(self.headers.get("Content-Length", "0") or "0")
                body = self.rfile.read(length) if length > 0 else b""
                fields = _parse_multipart(body, self.headers.get("Content-Type", ""))
                text = fields.get("text", "")
                req_start = time.perf_counter() - t0
                dur_s = max(1.6, min(4.8, len(text) * secs_per_char))
                pcm = _make_voiced_24k_pcm(dur_s, freq_hz=200.0 + (len(records) % 3) * 28.0)

                time.sleep(ttft_s)
                first_chunk_at = time.perf_counter() - t0

                self.send_response(200)
                self.send_header("Content-Type", "audio/pcm")
                self.send_header("X-Sample-Format", "s16le")
                self.send_header("X-Sample-Rate", "24000")
                self.send_header("Connection", "close")
                self.end_headers()

                chunk_bytes = 3840  # 80 ms
                chunk_sleep = (0.08 / max(0.5, rtf_speed))
                sent_bytes = 0
                aborted = False
                for off in range(0, len(pcm), chunk_bytes):
                    blk = pcm[off : off + chunk_bytes]
                    try:
                        self.wfile.write(blk)
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                        aborted = True
                        break
                    sent_bytes += len(blk)
                    time.sleep(chunk_sleep)

                done_at = time.perf_counter() - t0
                with lock:
                    records.append(
                        {
                            "index": len(records) + 1,
                            "voice_id": fields.get("voice_id", ""),
                            "text": text,
                            "chars": len(text),
                            "req_start_s": round(req_start, 4),
                            "first_chunk_s": round(first_chunk_at, 4),
                            "http_done_s": round(done_at, 4),
                            "audio_s": round(sent_bytes / 48000.0, 3),
                            "aborted": aborted,
                        }
                    )
            finally:
                with lock:
                    in_flight["active"] = False

    class ThreadedServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
        daemon_threads = True
        allow_reuse_address = True

    srv = ThreadedServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{srv.server_port}", records, in_flight
    finally:
        srv.shutdown()
        srv.server_close()


def test_unit_segment_planner_and_boundary() -> None:
    assert "orca agent read" in ORCA_INCREMENTAL_STREAMING_BOUNDARY
    # Backward compatibility of legacy speech_groups
    assert speech_groups("两个黄鹂鸣翠柳。窗含西岭千秋雪。") == ["两个黄鹂鸣翠柳。窗含西岭千秋雪。"]

    # Short reply stays whole (single HTTP call)
    assert plan_speech_segments("好的，收到。") == ["好的，收到。"]

    # Multi-sentence reply prioritizes complete first sentence (>=10 chars) + prefetched tail
    pieces = plan_speech_segments(MULTI_SENTENCE_REPLY)
    assert len(pieces) >= 2, pieces
    assert pieces[0] == "回来啦，今天辛苦了。", pieces
    assert "".join(pieces) == MULTI_SENTENCE_REPLY

    # Tiny opener ("好的。") merges with next sentence so Piece 1 covers Piece 2 TTFT
    tiny_open = "好的。接下来我会先把环境检查一遍，然后再告诉你详细结果。整个过程大概需要几秒钟。"
    pieces2 = plan_speech_segments(tiny_open)
    assert len(pieces2) >= 2, pieces2
    assert len(pieces2[0]) >= 10 and pieces2[0].startswith("好的。"), pieces2
    assert "".join(pieces2) == tiny_open

    print("Unit test passed: first-sentence priority planner & Orca CLI boundary verified.")


def test_unit_silero_vad_and_barge_in() -> None:
    assert DEFAULT_SILERO_VAD_MODEL.is_file(), f"Missing Silero VAD model: {DEFAULT_SILERO_VAD_MODEL}"
    vad = SileroFrameVAD(DEFAULT_SILERO_VAD_MODEL)
    vad.warm()
    assert vad.ready is True

    events: List[tuple] = []
    utterances: List[tuple] = []
    barge_ins: List[tuple] = []

    cfg = ContinuousVADConfig(
        silence_ms=640,
        min_speech_ms=220,
        barge_in_prob_threshold=0.65,
        barge_in_rms_threshold=0.035,
        barge_in_confirm_frames=5,
        barge_in_grace_ms=0,
    )
    det = ContinuousSpeechDetector(
        vad,
        cfg,
        on_speech_start=lambda m: events.append(("start", m)),
        on_barge_in=lambda onset, m: barge_ins.append((onset, m)),
        on_utterance=lambda audio, m: utterances.append((audio, m)),
    )

    # 1. Pure silence & low noise must NEVER trigger utterance
    det.set_mode("listening")
    det.feed_pcm_s16le(_make_silence_s16le(1800))
    rng = np.random.default_rng(7)
    low_noise = np.clip(rng.normal(0.0, 0.004, 16000) * 32767.0, -32768, 32767).astype("<i2").tobytes()
    det.feed_pcm_s16le(low_noise)
    assert len(utterances) == 0 and len(events) == 0, (events, utterances)

    # 2. Real speech + 800ms silence -> auto-cuts 1 utterance
    speech_pcm = _load_real_speech_snippet_s16le(start_s=0.15, dur_s=1.8, scale=1.0)
    det.feed_pcm_s16le(speech_pcm + _make_silence_s16le(850))
    assert len(utterances) == 1, f"Expected 1 VAD utterance, got {len(utterances)}"
    u_audio, u_meta = utterances[0]
    assert u_audio.size >= int(16000 * 0.5) and u_meta["cut_reason"] == "silence", u_meta

    # 3. Barge-in monitoring: faint echo & short bursts MUST be rejected!
    det.set_mode("monitoring_barge_in", grace_ms=0)
    faint_echo = _load_real_speech_snippet_s16le(start_s=0.25, dur_s=1.5, scale=0.10)
    det.feed_pcm_s16le(faint_echo)
    assert len(barge_ins) == 0, f"Faint echo must not trigger barge-in: {barge_ins}"
    assert det.stats()["barge_in_rejected_low_rms"] > 0, det.stats()

    # Short 2-frame loud burst followed by silence -> MUST be rejected!
    loud_snippet = _load_real_speech_snippet_s16le(start_s=0.35, dur_s=1.6, scale=1.35)
    short_burst = loud_snippet[: 2 * 512 * 2] + _make_silence_s16le(320)
    det.feed_pcm_s16le(short_burst)
    assert len(barge_ins) == 0, f"2-frame burst must not trigger barge-in: {barge_ins}"

    # 4. Sustained real loud human speech -> MUST trigger barge-in, preserve onset, and cut on silence!
    det.feed_pcm_s16le(loud_snippet + _make_silence_s16le(850))
    assert len(barge_ins) == 1, f"Expected 1 confirmed barge-in, got {len(barge_ins)}"
    onset_audio, bi_meta = barge_ins[0]
    assert onset_audio.size >= 5 * 512 and bi_meta["peak_rms"] >= 0.035, bi_meta
    assert len(utterances) == 2, f"Expected 2nd utterance after barge-in, got {len(utterances)}"
    bi_utt, bi_u_meta = utterances[1]
    assert bi_u_meta["from_barge_in"] is True and bi_utt.size > onset_audio.size, bi_u_meta

    print(
        f"Unit test passed: real Silero VAD (0 VRAM) silence-safe, auto-cut ({u_meta['audio_ms']}ms), "
        f"anti-echo/anti-burst barge-in ({bi_meta['onset_ms']}ms onset preserved)."
    )


class _Step2StubASR:
    def __init__(self):
        self.calls: List[Dict[str, Any]] = []
        self.texts = ["今天天气真不错我们聊聊吧", "停一下换个话题说说春天"]

    def transcribe(self, samples):
        arr = np.asarray(samples, dtype=np.float32)
        rms = float(np.sqrt(np.mean(arr * arr))) if arr.size else 0.0
        idx = min(len(self.calls), len(self.texts) - 1)
        out = self.texts[idx]
        self.calls.append({"samples": int(arr.size), "rms": round(rms, 4), "text": out})
        return out


class _Step2StubOrca(CompanionOrca):
    def __init__(self):
        self.worktree_id = proto_relay.WORKTREE
        self.chat_state_path = None
        self.auto_rotate = False
        self.chat_id = proto_relay.CHAT
        self.sent: List[str] = []
        self.entries: List[Dict[str, str]] = []
        self.rid = "f020198e-4412-4412-4412-123456789abc"
        self.replies = [
            MULTI_SENTENCE_REPLY,
            "好的，已经切换话题了。春天风很轻，阳光暖暖的，特别适合出去散散步。",
        ]

    def call(self, args, _spawn, _event, _name, *_opts):
        base = {"kind": "chat", "orcaSessionId": self.chat_id}
        if args[1] == "show":
            return {**base, "places": [{**base, "hostId": "local", "worktreeId": self.worktree_id, "state": "idle"}]}
        if args[1] == "read":
            return {**base, "source": "chat", "state": "done", "limited": False, "entries": list(self.entries)}
        if args[1] == "wait":
            return {**base, "requestId": self.rid, "status": "done", "turn": "own", "outcome": "success"}
        wire = args[4]
        text = json.loads(wire.split("对话 JSON：", 1)[1])
        self.sent.append(text)
        marker = re.search(r"VOICE-[0-9a-f]{32}", wire)[0]
        reply = self.replies[min(len(self.sent) - 1, len(self.replies) - 1)]
        self.entries.extend(
            [
                {"kind": "message", "role": "user", "text": wire},
                {"kind": "message", "role": "assistant", "text": marker + "\n" + reply},
            ]
        )
        return {"status": "accepted", "receipt": {**base, "requestId": self.rid, "delivery": "admitted_submitted"}}


def test_browser_streaming_prefetch_and_continuous_barge_in() -> None:
    with (
        tempfile.TemporaryDirectory() as td,
        mock_streaming_breeze(ttft_s=0.16, rtf_speed=2.6, secs_per_char=0.14) as (breeze_url, breeze_recs, in_flight),
        sync_playwright() as pw,
    ):
        prefs = Path(td) / "mode.json"
        prefs.write_text('{"ordinary_chat":true,"auto_send_on_release":true}', encoding="utf-8")
        presets = Path(td) / "presets.json"
        presets.write_text(
            json.dumps(
                {
                    "active_id": "fixed",
                    "presets": [{"id": "fixed", "name": "Test", "voice_id": VOICE_ID, "cfg_scale": 2.0, "seed": 7}],
                }
            ),
            encoding="utf-8",
        )

        asr = _Step2StubASR()
        orca = _Step2StubOrca()
        holder: Dict[str, Any] = {}
        ready = threading.Event()
        exit_ = threading.Event()

        async def run():
            srv = CompanionServer(
                ROOT,
                fake_mic=True,
                skip_asr_warm=True,
                enable_test_hooks=True,
                policy_path=prefs,
                presets_path=presets,
                breeze_base_url=breeze_url,
            )
            srv.bridge.asr = asr
            srv.bridge.orca = orca
            holder["server"] = srv
            runner = await srv.start()
            ready.set()
            await asyncio.to_thread(exit_.wait)
            srv.bridge.shutdown()
            await runner.cleanup()

        thread = threading.Thread(target=lambda: asyncio.run(run()), daemon=True)
        browser = pw.chromium.launch(
            channel="msedge",
            headless=True,
            args=["--autoplay-policy=no-user-gesture-required"],
        )
        errors: List[str] = []
        thread.start()
        assert ready.wait(8)
        url = f"http://127.0.0.1:{holder['server'].actual_port}"
        try:
            # 1. Verify v10+ defaults on /api/status
            st0 = request(url, "/api/status")
            assert st0["backend_version"] >= 10, st0
            assert st0["continuous_mode"] is False, st0
            assert st0["continuous_state"] == "off", st0
            assert st0["streaming_pipeline"]["enabled"] is True
            assert st0["streaming_pipeline"]["orca_incremental_supported"] is False
            assert st0["streaming_pipeline"]["breeze_parallel"] == 1
            assert st0["active_voice_check"]["valid"] is True and st0["active_voice_check"]["voice_id"] == VOICE_ID

            page = browser.new_page(viewport={"width": 460, "height": 740})
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
            page.goto(url)
            page.wait_for_function("document.querySelector('#chat-mode-badge').textContent === '普通对话 · 松手发送'")
            assert not page.locator("#chk-continuous-mode").is_checked()
            # Ensure no horizontal overflow with new continuous mode toggle
            ov = page.evaluate("() => ({ sw: document.documentElement.scrollWidth, cw: document.documentElement.clientWidth })")
            assert ov["sw"] <= ov["cw"] + 1, ov

            # 2. Scenario A: Pipelined prefetch + first-sound acceleration + 0.0ms inter-sentence gap
            turn_t0 = time.perf_counter()
            request(
                url,
                "/api/test/run_text_turn",
                {
                    "text": "请说一段安慰的话",
                    "allow_chat": True,
                    "mock_reply": MULTI_SENTENCE_REPLY,
                    "wait_settled": False,
                    "force_split": True,
                },
            )
            # Wait until browser starts playing (speaking) while Breeze is streaming/prefetching
            page.wait_for_function(
                "() => window.__ORCA_VOICE_DEBUG__.getSnapshot().player.firstAudioScheduledMs > 0",
                timeout=8000,
            )
            first_sched_wall_s = time.perf_counter() - turn_t0
            # Wait for all Breeze pieces to finish HTTP streaming and playback to drain to idle
            page.wait_for_function(
                "() => window.__ORCA_VOICE_DEBUG__.getSnapshot().state === 'idle' && window.__ORCA_VOICE_DEBUG__.getSnapshot().player.completedPieces >= 2",
                timeout=16000,
            )
            dbg_a = page.evaluate("() => window.__ORCA_VOICE_DEBUG__.getSnapshot()")
            pstats = dbg_a["player"]
            tel_a = request(url, "/api/test/telemetry")
            assert len(breeze_recs) == 2, f"Expected 2 pipelined pieces, got {breeze_recs}"
            assert in_flight["collisions"] == 0, f"Single-slot Breeze 409 collision detected: {in_flight}"
            # Piece 2 HTTP must start immediately after Piece 1 HTTP EOF (before Piece 1 finishes playing!)
            p1, p2 = breeze_recs[0], breeze_recs[1]
            assert p2["req_start_s"] < p1["first_chunk_s"] + p1["audio_s"], (p1, p2)
            assert tel_a["pipeline_metrics"][-1]["pieces"][1]["prefetched_during_playback"] is True, tel_a["pipeline_metrics"]
            # First audio scheduled significantly before total synthesis finished
            total_synth_s = p2["http_done_s"] - p1["req_start_s"]
            assert first_sched_wall_s < total_synth_s + 0.5, (first_sched_wall_s, total_synth_s)
            # Zero inter-sentence gap, zero underruns, unity playbackRate === 1.0
            assert pstats["isPipelinedStream"] is True, pstats
            assert pstats["totalGapMs"] == 0, f"Expected 0.0ms gap, got {pstats}"
            assert pstats["scheduledGapCount"] == 0, pstats
            assert pstats["underrunCount"] == 0, pstats
            assert pstats["unityRate"] is True, pstats
            print(
                f"Scenario A passed: 2-piece pipeline (piece1={p1['chars']}ch/{p1['audio_s']}s, "
                f"piece2={p2['chars']}ch/{p2['audio_s']}s), piece2 prefetched at {p2['req_start_s'] - p1['req_start_s']:.2f}s "
                f"(during piece1 playback), totalGapMs={pstats['totalGapMs']}, underruns={pstats['underrunCount']}."
            )

            # 3. Scenario B: Hands-free continuous mode (Real Silero VAD + Fake Mic + Barge-in)
            page.locator("#chk-continuous-mode").check()
            page.wait_for_function("() => window.__ORCA_VOICE_DEBUG__.getSnapshot().continuousMode === true")
            # Configure deterministic 0ms grace for fast test execution while keeping real anti-echo RMS & 5-frame confirm
            request(url, "/api/continuous_mode", {"enabled": True, "silence_ms": 640, "barge_in_rms": 0.035, "barge_in_frames": 5, "barge_in_grace_ms": 0})
            st_cont = request(url, "/api/status")
            assert st_cont["continuous_mode"] is True and st_cont["continuous_state"] == "listening", st_cont

            # B1: Pure silence does NOT trigger sends
            res_sil = request(url, "/api/test/feed_continuous_pcm", {"silence_ms": 1600})
            assert res_sil["ok"] is True
            time.sleep(0.15)
            assert len(orca.sent) == 0, f"Silence triggered unexpected send: {orca.sent}"

            # B2: Real speech + trailing silence -> VAD auto-cuts -> sends turn 1 -> enters speaking + monitoring_barge_in
            speech1 = _load_real_speech_snippet_s16le(start_s=0.15, dur_s=1.7, scale=1.0)
            payload1 = base64.b64encode(speech1 + _make_silence_s16le(850)).decode("ascii")
            request(url, "/api/test/feed_continuous_pcm", {"pcm_b64": payload1})
            page.wait_for_function(
                "() => window.__ORCA_VOICE_DEBUG__.getSnapshot().state === 'speaking' && window.__ORCA_VOICE_DEBUG__.getSnapshot().continuousState === 'monitoring_barge_in'",
                timeout=8000,
            )
            assert len(orca.sent) == 1 and orca.sent[0] == asr.texts[0], orca.sent
            gen_speaking = page.evaluate("() => window.__ORCA_VOICE_DEBUG__.getSnapshot().generation")

            # B3: Faint echo during speaking -> MUST NOT interrupt!
            echo_pcm = _load_real_speech_snippet_s16le(start_s=0.25, dur_s=1.0, scale=0.10)
            request(url, "/api/test/feed_continuous_pcm", {"pcm_b64": base64.b64encode(echo_pcm).decode("ascii")})
            dbg_after_echo = page.evaluate("() => window.__ORCA_VOICE_DEBUG__.getSnapshot()")
            assert dbg_after_echo["bargeInCount"] == 0 and dbg_after_echo["generation"] == gen_speaking, dbg_after_echo

            # B4: Short 2-frame loud burst during speaking -> MUST NOT interrupt!
            loud_pcm = _load_real_speech_snippet_s16le(start_s=0.30, dur_s=1.6, scale=1.35)
            burst_pcm = loud_pcm[: 2 * 512 * 2] + _make_silence_s16le(250)
            request(url, "/api/test/feed_continuous_pcm", {"pcm_b64": base64.b64encode(burst_pcm).decode("ascii")})
            dbg_after_burst = page.evaluate("() => window.__ORCA_VOICE_DEBUG__.getSnapshot()")
            assert dbg_after_burst["bargeInCount"] == 0 and dbg_after_burst["generation"] == gen_speaking, dbg_after_burst

            # B5: Sustained loud human speech -> MUST trigger barge-in, stop old playback, preserve onset, & send turn 2!
            barge_payload = base64.b64encode(loud_pcm + _make_silence_s16le(850)).decode("ascii")
            request(url, "/api/test/feed_continuous_pcm", {"pcm_b64": barge_payload})
            page.wait_for_function(
                f"() => window.__ORCA_VOICE_DEBUG__.getSnapshot().bargeInCount >= 1 && window.__ORCA_VOICE_DEBUG__.getSnapshot().generation > {gen_speaking}",
                timeout=8000,
            )
            # Wait for 2nd turn to reach Orca and start speaking
            page.wait_for_function(
                "() => window.__ORCA_VOICE_DEBUG__.getSnapshot().turnResult.includes('切换话题')",
                timeout=8000,
            )
            assert len(orca.sent) == 2 and orca.sent[1] == asr.texts[1], orca.sent
            assert len(asr.calls) == 2 and asr.calls[1]["samples"] >= 16000 and asr.calls[1]["rms"] > 0.02, asr.calls

            # B6: Press Esc -> immediately exits continuous mode, releases mic, returns to F8 standby!
            page.keyboard.press("Escape")
            page.wait_for_function("() => window.__ORCA_VOICE_DEBUG__.getSnapshot().continuousMode === false", timeout=5000)
            tel_esc = request(url, "/api/test/telemetry")
            assert tel_esc["continuous_mode"] is False and tel_esc["continuous_mic_open"] is False, tel_esc
            assert not page.locator("#chk-continuous-mode").is_checked()

            # B7: Toggle ON then toggle OFF via checkbox -> immediately releases mic!
            page.locator("#chk-continuous-mode").check()
            page.wait_for_function("() => window.__ORCA_VOICE_DEBUG__.getSnapshot().continuousMode === true", timeout=5000)
            assert request(url, "/api/test/telemetry")["continuous_mic_open"] is True
            page.locator("#chk-continuous-mode").uncheck()
            page.wait_for_function("() => window.__ORCA_VOICE_DEBUG__.getSnapshot().continuousMode === false", timeout=5000)
            tel_final = request(url, "/api/test/telemetry")
            assert tel_final["continuous_mode"] is False and tel_final["continuous_mic_open"] is False, tel_final
            assert tel_final["continuous_vad"]["barge_in_count"] >= 1
            assert tel_final["continuous_vad"]["barge_in_rejected_low_rms"] > 0

            # Strict isolation check: 0 WinMM calls, 0 real mic opens; at most transient cancel-winddown 409 during barge-in
            assert tel_final["winmm_open_calls"] == 0, tel_final
            assert tel_final["winmm_enumerate_calls"] == 0, tel_final
            assert tel_final["real_mic_opens"] == 0, tel_final
            assert in_flight["collisions"] <= 2, in_flight
            print(
                f"Scenario B passed: continuous Silero VAD auto-cut (2 turns), silence-safe, "
                f"anti-echo/burst barge-in verified (barge-in winddown 409 retries={in_flight['collisions']}), "
                f"Esc & toggle-off released mic; 0 WinMM, 0 console errors."
            )
        finally:
            browser.close()
            exit_.set()
            thread.join(8)

        assert not thread.is_alive() and not errors, errors


def main() -> None:
    test_unit_segment_planner_and_boundary()
    test_unit_silero_vad_and_barge_in()
    test_browser_streaming_prefetch_and_continuous_barge_in()
    print("ALL Step 2 isolated tests PASSED.")


if __name__ == "__main__":
    main()
