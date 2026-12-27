"""Isolated unit & Playwright regression tests for v19 (backend_version=19).

Verifies all v19 additions while preserving 100% of v18 capabilities:
1. End-to-end Turn Latency Profiler (`endpoint_wait_ms`, `asr_ms`, `backend_ms`,
   `tts_first_audio_ms`, `total_turn_ms`, `client_playback_delay_ms`, rolling
   10-turn average) exposed via `/api/status`, `/api/latency`, WS `latency_updated`,
   and minimal diagnostics table inside the collapsed Settings Drawer (Tab 3).
2. Pipecat Smart Turn v3 CPU-only int8 ONNX inference (`smart_turn.py`, zero VRAM),
   official Whisper (80, 800) log-mel preprocessing, latency benchmark, safe
   missing-model fallback, and `ContinuousSpeechDetector` state-machine branches
   (fast-cut ~480ms when complete vs hold-and-merge / fallback-to-silence_ms when
   incomplete vs toggle disabled).
3. Personal proper-noun hotwords & exact homophone normalization (`hotwords.py`),
   native `sherpa-onnx` Qwen3-ASR `hotwords` verification, zero false positives on
   ordinary daily Chinese/English speech, JSON persistence, and Drawer UI editing.
4. Full isolated Playwright E2E with 0 WinMM, 0 real mic, 0 real Orca sends,
   0 real Breeze hits, 0 console errors, and byte-identical `presets.json`.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import inspect
import json
import math
from pathlib import Path
import re
import struct
import sys
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional, Tuple
import urllib.request

sys.dont_write_bytecode = True

PROJECT_DIR = Path(__file__).resolve().parent.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

import numpy as np  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402

_TESTS_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _TESTS_DIR.parent
for _p in (str(_REPO_ROOT), str(_TESTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from continuous_vad import (  # noqa: E402
    ContinuousSpeechDetector,
    ContinuousVADConfig,
    SileroFrameVAD,
)
from hotwords import (  # noqa: E402
    BUILTIN_HOTWORD_TERMS,
    HotwordManager,
    parse_custom_rules_text,
)
from latency_profiler import TurnLatencyProfiler  # noqa: E402
from orca_targets import PRIMARY_BOT_NAME  # noqa: E402
from qwen3_asr import Qwen3OfflineASR  # noqa: E402
from server import CompanionServer  # noqa: E402
from smart_turn import (  # noqa: E402
    DEFAULT_SMART_TURN_MODEL,
    SmartTurnV3Predictor,
    compute_whisper_log_mel_features,
    truncate_audio_to_last_n_seconds,
)

REAL_PRESETS_PATH = PROJECT_DIR / "presets.json"


def _load_active_voice_id(presets_path: Path, fallback: str = "f08_lazy_alluring") -> str:
    try:
        data = json.loads(presets_path.read_text(encoding="utf-8"))
        active_id = data.get("active_id")
        presets = data.get("presets") or []
        active = next((p for p in presets if p.get("id") == active_id), presets[0] if presets else None)
        vid = str((active or {}).get("voice_id") or "").strip()
        return vid or fallback
    except Exception:
        return fallback


VOICE_ID = _load_active_voice_id(REAL_PRESETS_PATH)
PARASITE_BOT_SID = "aaaa1111-2222-3333-4444-555566667777"
PARASITE_BOT_WT = "wt_parasite_v19"


def _make_sine_pcm16(freq_hz: float, duration_ms: int, rate: int = 16000, amp: float = 0.30) -> bytes:
    n = max(1, int(rate * duration_ms / 1000.0))
    t = np.arange(n, dtype=np.float32) / float(rate)
    wave = amp * (0.78 * np.sin(2.0 * math.pi * freq_hz * t) + 0.22 * np.sin(2.0 * math.pi * (freq_hz * 2.0) * t))
    pcm = np.clip(wave * 32767.0, -32768, 32767).astype("<i2")
    return pcm.tobytes()


def _make_silence_pcm16(duration_ms: int, rate: int = 16000) -> bytes:
    n = max(1, int(rate * duration_ms / 1000.0))
    return b"\x00\x00" * n


def _make_wav_bytes(duration_ms: int = 420, freq_hz: float = 225.0, rate: int = 24000) -> bytes:
    pcm = _make_sine_pcm16(freq_hz, duration_ms, rate=rate, amp=0.25)
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + len(pcm),
        b"WAVE",
        b"fmt ",
        16,
        1,
        1,
        rate,
        rate * 2,
        2,
        16,
        b"data",
        len(pcm),
    )
    return header + pcm


class _FakeBreezeServer:
    def __init__(self, delay_s: float = 0.04) -> None:
        self.delay_s = delay_s
        self.requests: List[Dict[str, Any]] = []
        self._pcm = _make_sine_pcm16(230.0, 420, rate=24000, amp=0.25)
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, _fmt, *_args):
                return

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
                    body = json.dumps([{"id": VOICE_ID, "saved": True, "seconds": 8.0}]).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

            def do_POST(self):
                if self.path == "/v1/audio/speech":
                    length = int(self.headers.get("Content-Length", "0"))
                    raw = self.rfile.read(length).decode("utf-8", "replace")
                    fields: Dict[str, str] = {}
                    for m in re.finditer(r'name="([^"]+)"\r\n\r\n(.*?)\r\n--', raw, re.S):
                        fields[m.group(1)] = m.group(2)
                    parent.requests.append(fields)
                    time.sleep(parent.delay_s)
                    self.send_response(200)
                    self.send_header("Content-Type", "audio/pcm")
                    self.send_header("X-Sample-Format", "s16le")
                    self.send_header("X-Sample-Rate", "24000")
                    self.send_header("Content-Length", str(len(parent._pcm)))
                    self.end_headers()
                    self.wfile.write(parent._pcm)
                    return
                self.send_response(404)
                self.end_headers()

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


class _FakeOrcaCommandTarget:
    def __init__(self, delay_s: float = 0.05) -> None:
        self.chat_id = "iso-v19-test"
        self.worktree_id = "wt_iso_v19"
        self.delay_s = delay_s
        self.sent: List[Tuple[str, str]] = []

    def call(self, args, _spawn, _event, _name, *_opts, **_kw):
        cmd = args[1]
        if cmd == "show":
            return {
                "kind": "chat",
                "orcaSessionId": PARASITE_BOT_SID,
                "places": [
                    {
                        "kind": "chat",
                        "orcaSessionId": PARASITE_BOT_SID,
                        "hostId": "local",
                        "worktreeId": PARASITE_BOT_WT,
                        "state": "done",
                    }
                ],
            }
        if cmd == "read":
            return {
                "kind": "chat",
                "source": "chat",
                "orcaSessionId": PARASITE_BOT_SID,
                "state": "done",
                "limited": False,
                "entries": [{"kind": "message", "role": "assistant", "text": "旧消息"}],
            }
        return {"ok": True}

    def command_turn(self, text: str, _spawn, _on_event, **kwargs) -> str:
        sid = str(kwargs.get("session_id") or "")
        self.sent.append((sid, text))
        time.sleep(self.delay_s)
        return f"已收到关于「{text[:24]}」的隔离测试回复。"


class _FakeVad:
    """Deterministic frame VAD for unit tests: high RMS => speech (0.92), silence => 0.02."""

    def __init__(self) -> None:
        self.ready = True
        self.model_path = Path("fake_silero_vad.onnx")

    def warm(self) -> None:
        self.ready = True

    def reset(self) -> None:
        return

    def score_frame(self, frame_f32: np.ndarray) -> Tuple[float, float]:
        rms = float(np.sqrt(np.mean(frame_f32 * frame_f32)))
        return (0.92 if rms > 0.02 else 0.02), rms


class _ScriptedSmartTurn:
    """Deterministic Smart Turn predictor stub for state-machine branch unit tests."""

    def __init__(self, decisions: List[Tuple[bool, float, float]]) -> None:
        self.ready = True
        self._decisions = list(decisions)
        self.calls: List[int] = []

    def predict(self, audio_f32: np.ndarray, *, threshold: float = 0.5) -> Dict[str, Any]:
        self.calls.append(int(audio_f32.size))
        complete, prob, ms = self._decisions.pop(0) if self._decisions else (True, 0.91, 22.0)
        return {
            "complete": complete,
            "prediction": 1 if complete else 0,
            "probability": prob,
            "threshold": threshold,
            "inference_ms": ms,
            "feature_ms": 8.0,
            "onnx_ms": ms - 8.0,
            "used_fallback": False,
        }


class _FakeAsr:
    def __init__(self) -> None:
        self.model_id = "fake-qwen3-asr"
        self.provider = "cpu"
        self.num_threads = 2
        self.native_hotwords_supported = True
        self.hotwords = ""
        self.queue: List[str] = []
        self.calls: int = 0

    def set_hotwords(self, hotwords: str) -> None:
        self.hotwords = hotwords

    def transcribe(self, _audio) -> str:
        self.calls += 1
        time.sleep(0.02)
        if self.queue:
            return self.queue.pop(0)
        return "帮我用欧卡查一下帕拉赛特的状态"


def _fake_orca_cli_runner(argv: List[str], _timeout: float = 10.0) -> Dict[str, Any]:
    if argv == ["bot", "list"]:
        return {
            "bots": [
                {"id": "bot-parasite", "name": PRIMARY_BOT_NAME, "agent": "antigravity", "paused": False},
            ]
        }
    if argv == ["agent", "list"]:
        return {
            "agents": [
                {
                    "orcaSessionId": PARASITE_BOT_SID,
                    "kind": "chat",
                    "agent": "antigravity",
                    "state": "done",
                    "worktreeId": PARASITE_BOT_WT,
                    "workspace": PRIMARY_BOT_NAME,
                    "hostId": "local",
                    "title": PRIMARY_BOT_NAME,
                    "updatedAt": 1798122000000,
                }
            ]
        }
    if len(argv) == 4 and argv[:3] == ["bot", "chats", "--bot"]:
        return {
            "bot": argv[3],
            "chats": [{"id": PARASITE_BOT_SID, "title": "Home", "home": True, "closed": False, "lastActivityAt": 1798122000000}],
        }
    return {"ok": True}


def _http_json(base_url: str, path: str, payload: Optional[Dict[str, Any]] = None, timeout: float = 15.0) -> Dict[str, Any]:
    data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(f"{base_url}{path}", data=data, headers=headers, method="POST" if data is not None else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


# ── Unit Tests ──


def test_smart_turn_real_onnx_cpu_and_fallback() -> float:
    assert DEFAULT_SMART_TURN_MODEL.is_file(), f"Missing model: {DEFAULT_SMART_TURN_MODEL}"
    assert DEFAULT_SMART_TURN_MODEL.stat().st_size > 5_000_000

    # Verify preprocessing shapes & left-padding / truncation
    short_audio = np.ones(8000, dtype=np.float32) * 0.1
    padded = truncate_audio_to_last_n_seconds(short_audio, n_seconds=8)
    assert padded.shape == (128000,)
    assert float(np.max(np.abs(padded[:120000]))) == 0.0
    assert float(np.min(padded[120000:])) > 0.09

    long_audio = np.linspace(-0.5, 0.5, 160000, dtype=np.float32)
    trunc = truncate_audio_to_last_n_seconds(long_audio, n_seconds=8)
    assert trunc.shape == (128000,)
    assert abs(float(trunc[-1]) - 0.5) < 1e-5

    mel = compute_whisper_log_mel_features(short_audio, do_normalize=True)
    assert mel.shape == (80, 800) and mel.dtype == np.float32
    assert np.all(np.isfinite(mel))

    # Real CPU ONNX inference benchmark
    pred = SmartTurnV3Predictor()
    assert pred.warm() is True, pred.snapshot()
    snap_warm = pred.snapshot()
    assert snap_warm["ready"] is True and snap_warm["provider"] == "cpu"

    samples = [
        np.frombuffer(_make_sine_pcm16(200.0, 600, 16000, 0.25) + _make_silence_pcm16(500, 16000), dtype="<i2").astype(np.float32) / 32768.0,
        np.random.default_rng(7).normal(0.0, 0.05, 32000).astype(np.float32),
        np.zeros(24000, dtype=np.float32),
    ]
    latencies: List[float] = []
    for arr in samples:
        res = pred.predict(arr)
        assert 0.0 <= res["probability"] <= 1.0, res
        assert res["prediction"] in (0, 1)
        assert res["inference_ms"] > 0.0 and res["inference_ms"] < 600.0, res
        latencies.append(res["inference_ms"])
    avg_ms = round(sum(latencies) / len(latencies), 1)

    # Missing model safe fallback
    missing = SmartTurnV3Predictor(model_path=PROJECT_DIR / "models" / "smart-turn-v3" / "does-not-exist.onnx")
    assert missing.warm() is False
    msnap = missing.snapshot()
    assert msnap["ready"] is False and msnap["error"]

    print(f"Unit test 1 passed: Smart Turn v3 real ONNX CPU inference avg={avg_ms}ms (warmup={snap_warm['warmup_ms']}ms), missing-model fallback OK.")
    return avg_ms


def test_continuous_vad_smart_turn_state_machine() -> None:
    vad = _FakeVad()
    speech500 = _make_sine_pcm16(220.0, 500, 16000, 0.25)

    # Branch A: Smart Turn says complete=True at ~480ms -> fast cut (< 650ms, well below 1500ms)
    emitted_a: List[Tuple[np.ndarray, Dict[str, Any]]] = []
    decisions_a: List[Dict[str, Any]] = []
    st_a = _ScriptedSmartTurn([(True, 0.93, 21.5)])
    det_a = ContinuousSpeechDetector(
        vad,
        ContinuousVADConfig(silence_ms=1500, smart_turn_enabled=True, smart_turn_silence_ms=480, continuation_protection=False),
        on_utterance=lambda a, m: emitted_a.append((a, m)),
        smart_turn_predictor=st_a,
        on_smart_turn_decision=lambda d: decisions_a.append(d),
    )
    det_a.set_mode("listening")
    det_a.feed_pcm_s16le(speech500 + _make_silence_pcm16(550))
    assert len(emitted_a) == 1, f"Expected fast cut at ~480ms, got {len(emitted_a)}"
    meta_a = emitted_a[0][1]
    assert meta_a["cut_reason"] == "smart_turn_complete", meta_a
    assert meta_a["smart_turn_complete"] is True
    assert 450.0 <= meta_a["silence_ms"] <= 560.0, meta_a
    assert 450.0 <= meta_a["endpoint_wait_ms"] <= 620.0, meta_a
    assert det_a.smart_turn_fast_cuts == 1 and len(decisions_a) == 1

    # Branch B: Smart Turn says complete=False (thinking pause) -> holds, user resumes -> next pause complete=True -> single merged utterance!
    emitted_b: List[Tuple[np.ndarray, Dict[str, Any]]] = []
    st_b = _ScriptedSmartTurn([(False, 0.21, 20.0), (True, 0.89, 19.5)])
    det_b = ContinuousSpeechDetector(
        vad,
        ContinuousVADConfig(silence_ms=1500, smart_turn_enabled=True, smart_turn_silence_ms=480, continuation_protection=False),
        on_utterance=lambda a, m: emitted_b.append((a, m)),
        smart_turn_predictor=st_b,
    )
    det_b.set_mode("listening")
    det_b.feed_pcm_s16le(speech500 + _make_silence_pcm16(700))
    assert len(emitted_b) == 0, "Incomplete pause must NOT cut early!"
    assert det_b.mode == "capturing" and det_b.smart_turn_hold_waits == 1
    # User resumes speaking and finishes
    det_b.feed_pcm_s16le(speech500 + _make_silence_pcm16(550))
    assert len(emitted_b) == 1, f"Expected merged utterance on second pause, got {len(emitted_b)}"
    assert emitted_b[0][1]["cut_reason"] == "smart_turn_complete"
    assert emitted_b[0][1]["speech_ms"] >= 850.0, emitted_b[0][1]
    assert det_b.smart_turn_fast_cuts == 1 and det_b.smart_turn_hold_waits == 1

    # Branch C: Smart Turn says complete=False and user stays silent -> waits until silence_ms=1500ms fallback!
    emitted_c: List[Tuple[np.ndarray, Dict[str, Any]]] = []
    st_c = _ScriptedSmartTurn([(False, 0.18, 22.0)])
    det_c = ContinuousSpeechDetector(
        vad,
        ContinuousVADConfig(silence_ms=1500, smart_turn_enabled=True, smart_turn_silence_ms=480, continuation_protection=False),
        on_utterance=lambda a, m: emitted_c.append((a, m)),
        smart_turn_predictor=st_c,
    )
    det_c.set_mode("listening")
    det_c.feed_pcm_s16le(speech500 + _make_silence_pcm16(1000))
    assert len(emitted_c) == 0 and det_c.mode == "capturing", "Must hold until fallback cap 1500ms!"
    det_c.feed_pcm_s16le(_make_silence_pcm16(600))
    assert len(emitted_c) == 1
    assert emitted_c[0][1]["cut_reason"] == "silence_fallback_after_smart_turn", emitted_c[0][1]
    assert emitted_c[0][1]["silence_ms"] >= 1480.0, emitted_c[0][1]

    # Branch D: Smart Turn disabled OR unavailable predictor -> falls back cleanly to 1500ms Silero VAD
    emitted_d: List[Tuple[np.ndarray, Dict[str, Any]]] = []
    st_d = _ScriptedSmartTurn([(True, 0.99, 10.0)])
    det_d = ContinuousSpeechDetector(
        vad,
        ContinuousVADConfig(silence_ms=1500, smart_turn_enabled=False, continuation_protection=False),
        on_utterance=lambda a, m: emitted_d.append((a, m)),
        smart_turn_predictor=st_d,
    )
    det_d.set_mode("listening")
    det_d.feed_pcm_s16le(speech500 + _make_silence_pcm16(900))
    assert len(emitted_d) == 0 and len(st_d.calls) == 0
    det_d.feed_pcm_s16le(_make_silence_pcm16(700))
    assert len(emitted_d) == 1 and emitted_d[0][1]["cut_reason"] == "silence"

    print("Unit test 2 passed: Smart Turn v3 VAD branches (fast-cut ~480ms, hold+resume merge, 1500ms fallback, disabled fallback).")


def test_hotwords_and_native_qwen3_support() -> None:
    import sherpa_onnx

    sig = inspect.signature(sherpa_onnx.OfflineRecognizer.from_qwen3_asr)
    assert "hotwords" in sig.parameters, f"Expected native hotwords param, got: {sig}"

    asr_obj = Qwen3OfflineASR()
    assert asr_obj.native_hotwords_supported is True
    asr_obj.set_hotwords("Orca,parasite,Muse")
    assert asr_obj.hotwords == "Orca,parasite,Muse"

    with tempfile.TemporaryDirectory(prefix="v19-hw-unit-") as td:
        hw_path = Path(td) / "hotwords.json"
        hw = HotwordManager(config_path=hw_path)

        # Required personal proper nouns & homophones
        hit_cases = [
            ("帮我用欧卡打开帕拉赛特", "帮我用Orca打开parasite"),
            ("给缪斯和布里兹发一下提胡的资料", "给Muse和Breeze发一下鹈鹕的资料"),
            ("安索匹克和杰米奈对比陶瑞与拉斯特", "Anthropic和Gemini对比Tauri与Rust"),
            ("用雪帕和泛ASR把代码推到给特哈布", "用sherpa-onnx和FunASR把代码推到GitHub"),
            ("sherpa onnx 和 fun asr 还有 git hub", "sherpa-onnx 和 FunASR 还有 GitHub"),
        ]
        for src, expected in hit_cases:
            res = hw.normalize(src)
            assert res["text"] == expected and res["changed"] is True, (src, res, expected)

        # Zero false positives on ordinary daily speech, idioms, substrings, URLs
        untouched_cases = [
            "今天天气不错，我想去楼下买杯咖啡然后继续写代码。",
            "帮我查一下明天的日程安排，顺便提壶倒点热水。",
            "我们打算明年去拉斯维加斯旅游三天。",
            "这个方案我觉得挺好的，我们等会儿再一起核对细节。",
            "I trust this amusing rustic craft and check https://github.com/org/repo daily.",
        ]
        for sentence in untouched_cases:
            res = hw.normalize(sentence)
            assert res["text"] == sentence and res["changed"] is False, (sentence, res)

        # Custom rules persistence & reload
        terms, repls = parse_custom_rules_text("星环 => StarRing\n苍穹引擎, 沧穹 => SkyCore\nMyTool")
        assert "StarRing" in terms and "MyTool" in terms and repls["星环"] == "StarRing" and repls["沧穹"] == "SkyCore"

        snap = hw.update_config(custom_rules_text="星环 => StarRing\nMyTool")
        assert hw_path.is_file()
        assert hw.normalize("帮我启动星环和mytool")["text"] == "帮我启动StarRing和MyTool"

        hw_reloaded = HotwordManager(config_path=hw_path)
        assert hw_reloaded.normalize("打开星环")["text"] == "打开StarRing"
        assert "StarRing" in hw_reloaded.get_native_hotwords_str()
        for required_term in ("Orca", "parasite", "Muse", "Breeze", "鹈鹕", "Anthropic", "Gemini", "Tauri", "Rust", "sherpa-onnx", "FunASR", "GitHub"):
            assert required_term in BUILTIN_HOTWORD_TERMS
            assert required_term in snap["builtin_terms"]

    print("Unit test 3 passed: Hotwords exact normalization, zero false positives, JSON persistence, native Qwen3-ASR hotwords verified.")


def test_latency_profiler_rolling_window() -> None:
    prof = TurnLatencyProfiler(window_size=10)
    for g in range(1, 13):
        t0 = time.perf_counter()
        prof.start_turn(g, trigger="continuous_smart_turn", endpoint_wait_ms=480.0 + g, smart_turn_ms=22.0, start_perf=t0)
        prof.mark_asr(g, asr_ms=100.0 + g)
        prof.mark_backend(g, backend_ms=200.0 + g, route="chat", chat_backend="orca")
        prof.mark_tts_first_audio(g, tts_first_audio_ms=150.0 + g)
        prof.record_client_playback(g, client_playback_delay_ms=15.0 + g, prebuffer_wait_ms=5.0)

    snap = prof.snapshot()
    assert snap["ready"] is True and snap["window_size"] == 10
    assert snap["turn_count"] == 12 and snap["recent_count"] == 10
    last = snap["last_turn_latency"]
    assert last["generation"] == 12
    assert last["endpoint_wait_ms"] == 492.0
    assert last["asr_ms"] == 112.0
    assert last["backend_ms"] == 212.0
    assert last["tts_first_audio_ms"] == 162.0
    assert last["client_playback_delay_ms"] == 27.0
    assert last["total_turn_ms"] >= 492.0 + 112.0 + 212.0 + 162.0

    # Average of g = 3..12 is 7.5
    avg = snap["recent_avg_ms"]
    assert abs(avg["endpoint_wait_ms"] - 487.5) < 0.2, avg
    assert abs(avg["asr_ms"] - 107.5) < 0.2, avg
    assert abs(avg["backend_ms"] - 207.5) < 0.2, avg
    assert abs(avg["tts_first_audio_ms"] - 157.5) < 0.2, avg
    assert avg["total_turn_ms"] >= 960.0, avg
    print("Unit test 4 passed: TurnLatencyProfiler exact stage tracking & 10-turn rolling average.")


# ── Full Isolated Playwright E2E ──


def test_e2e_v19_playwright() -> None:
    presets_before_sha = hashlib.sha256(REAL_PRESETS_PATH.read_bytes()).hexdigest()
    breeze = _FakeBreezeServer(delay_s=0.05)

    with tempfile.TemporaryDirectory(prefix="v19-e2e-") as td:
        tmp = Path(td)
        presets_copy = tmp / "presets.json"
        presets_copy.write_bytes(REAL_PRESETS_PATH.read_bytes())
        policy_path = tmp / "policy.json"
        policy_path.write_text(json.dumps({"ordinary_chat": True, "auto_send_on_release": True}), encoding="utf-8")
        target_cfg = tmp / "orca-target.json"
        vad_cfg = tmp / "continuous-vad.json"
        hw_cfg = tmp / "hotwords.json"

        srv = CompanionServer(
            project_dir=PROJECT_DIR,
            host="127.0.0.1",
            port=0,
            enable_test_hooks=True,
            skip_asr_warm=True,
            fake_mic=True,
            breeze_base_url=breeze.url,
            presets_path=presets_copy,
            policy_path=policy_path,
            orca_target_config_path=target_cfg,
            orca_target_cli_runner=_fake_orca_cli_runner,
            auto_discover_orca_targets=True,
            async_prefetch_orca_targets=False,
            allow_filler_warm=False,
            vad_config_path=vad_cfg,
            hotwords_config_path=hw_cfg,
            skip_smart_turn_warm=False,
        )
        fake_orca = _FakeOrcaCommandTarget(delay_s=0.05)
        fake_asr = _FakeAsr()
        srv.bridge.orca = fake_orca
        srv.bridge.asr = fake_asr
        srv.bridge.asr.set_hotwords(srv.bridge.hotwords.get_native_hotwords_str())

        started_evt = threading.Event()
        exit_evt = threading.Event()

        def _run_srv() -> None:
            async def _main():
                runner = await srv.start()
                started_evt.set()
                try:
                    while not exit_evt.is_set():
                        await asyncio.sleep(0.05)
                finally:
                    srv.bridge.shutdown()
                    await srv.close_clients()
                    await runner.cleanup()

            asyncio.run(_main())

        srv_thread = threading.Thread(target=_run_srv, daemon=True)
        srv_thread.start()
        assert started_evt.wait(timeout=8.0), "Server failed to start"
        url = f"http://127.0.0.1:{srv.actual_port}"

        console_errors: List[str] = []
        try:
            # Wait briefly for Smart Turn v3 background CPU warm to complete
            deadline = time.monotonic() + 8.0
            status = _http_json(url, "/api/status")
            while time.monotonic() < deadline and not status.get("smart_turn", {}).get("ready"):
                time.sleep(0.05)
                status = _http_json(url, "/api/status")

            # 1. Verify v19 /api/status contract + v18 preserved fields
            assert status["backend_version"] >= 19, status
            assert status["smart_turn"]["ready"] is True, status["smart_turn"]
            assert status["smart_turn"]["enabled"] is True, status["smart_turn"]
            assert status["smart_turn"]["provider"] == "cpu", status["smart_turn"]
            assert status["hotwords"]["ready"] is True, status["hotwords"]
            assert status["hotwords"]["enabled"] is True, status["hotwords"]
            assert status["hotwords"]["native_asr_hotwords_supported"] is True, status["hotwords"]
            assert status["latency_profiler"]["ready"] is True, status["latency_profiler"]
            assert status["latency_profiler"]["window_size"] == 10, status["latency_profiler"]
            assert status["tts_generation_mode"]["cfg_scale"] == 1.0
            assert status["tts_generation_mode"]["voice_id"] == VOICE_ID
            assert status["spoken_distiller"]["mode"] == "head_tail"
            assert status["orca_target"]["id"] == f"bot:{PRIMARY_BOT_NAME}"

            with sync_playwright() as pw:
                browser = pw.chromium.launch(
                    channel="msedge",
                    headless=True,
                    args=["--autoplay-policy=no-user-gesture-required"],
                )
                try:
                    page = browser.new_page(viewport={"width": 460, "height": 740})
                    page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
                    page.on("pageerror", lambda err: console_errors.append(str(err)))
                    page.goto(url, wait_until="domcontentloaded")
                    page.wait_for_function("() => window.__ORCA_VOICE_DEBUG__ && window.__ORCA_VOICE_DEBUG__.getSnapshot().backendVersion >= 19")

                    # Verify Scheme C minimalism: settings drawer collapsed by default, latency table hidden on main stage
                    assert page.locator("#presets-drawer").is_hidden()
                    assert page.locator("#latency-profiler-card").is_hidden()

                    # 2. Hotwords exact normalization on real turn + Latency profiler E2E measurement
                    res_hw = _http_json(
                        url,
                        "/api/test/run_text_turn",
                        {
                            "text": "帮我用欧卡查一下帕拉赛特和布里兹还有提胡的雪帕状态",
                            "allow_chat": True,
                            "auto_confirm": True,
                            "wait_settled": True,
                        },
                    )
                    expected_norm = "帮我用Orca查一下parasite和Breeze还有鹈鹕的sherpa-onnx状态"
                    assert res_hw["transcript"] == expected_norm, res_hw
                    assert fake_orca.sent[-1] == (PARASITE_BOT_SID, expected_norm), fake_orca.sent

                    # Wait for browser audio-player.js to schedule audio & report latency_updated
                    page.wait_for_function(
                        "() => window.__ORCA_VOICE_DEBUG__.getSnapshot().lastTurnLatency && "
                        "window.__ORCA_VOICE_DEBUG__.getSnapshot().lastTurnLatency.tts_first_audio_ms !== null",
                        timeout=8000,
                    )
                    st_after_t1 = _http_json(url, "/api/status")
                    lt1 = st_after_t1["last_turn_latency"]
                    assert lt1 is not None
                    for field in ("endpoint_wait_ms", "asr_ms", "backend_ms", "tts_first_audio_ms", "total_turn_ms"):
                        assert lt1[field] is not None and lt1[field] >= 0.0, lt1
                    assert lt1["backend_ms"] >= 35.0, lt1
                    assert lt1["tts_first_audio_ms"] >= 30.0, lt1
                    assert lt1["total_turn_ms"] >= lt1["backend_ms"] + lt1["tts_first_audio_ms"], lt1
                    assert st_after_t1["latency_profiler"]["recent_count"] == 1

                    # 3. Normal daily sentence MUST NOT be modified by hotwords
                    page.keyboard.press("Escape")
                    page.wait_for_function("() => document.querySelector('#state-pill').dataset.state === 'stopped'")
                    daily = "今天天气不错我想去楼下买杯咖啡然后继续写代码。"
                    res_daily = _http_json(
                        url,
                        "/api/test/run_text_turn",
                        {"text": daily, "allow_chat": True, "auto_confirm": True, "wait_settled": True},
                    )
                    assert res_daily["transcript"] == daily, res_daily
                    assert fake_orca.sent[-1] == (PARASITE_BOT_SID, daily), fake_orca.sent

                    # 4. Continuous mode + Real Silero VAD + Real Smart Turn v3 ONNX CPU fast-cut E2E
                    page.keyboard.press("Escape")
                    page.wait_for_function("() => document.querySelector('#state-pill').dataset.state === 'stopped'")
                    # Use deterministic _FakeVad for synthetic sine wave onset while keeping REAL SmartTurnV3Predictor ONNX CPU!
                    srv.bridge._cont_detector.vad = _FakeVad()
                    _http_json(
                        url,
                        "/api/continuous_mode",
                        {
                            "enabled": True,
                            "silence_ms": 1500,
                            "continuation_protection": False,
                            "smart_turn_enabled": True,
                            "smart_turn_silence_ms": 480,
                        },
                    )
                    fake_asr.queue.append("帮我用陶瑞和拉斯特建个新项目")
                    sent_before_st = len(fake_orca.sent)
                    # Feed 500ms speech + 560ms silence (far below 1500ms!) -> Real Smart Turn v3 CPU cuts immediately!
                    fast_pcm = _make_sine_pcm16(220.0, 500, 16000, 0.30) + _make_silence_pcm16(560, 16000)
                    res_fast = _http_json(
                        url,
                        "/api/test/feed_continuous_pcm",
                        {"pcm_b64": base64.b64encode(fast_pcm).decode("ascii")},
                    )
                    assert res_fast["ok"] is True
                    deadline = time.monotonic() + 8.0
                    while time.monotonic() < deadline and len(fake_orca.sent) <= sent_before_st:
                        time.sleep(0.05)
                    assert len(fake_orca.sent) == sent_before_st + 1, fake_orca.sent
                    assert fake_orca.sent[-1][1] == "帮我用Tauri和Rust建个新项目", fake_orca.sent[-1]

                    page.wait_for_function(
                        "() => window.__ORCA_VOICE_DEBUG__.getSnapshot().lastTurnLatency && "
                        "window.__ORCA_VOICE_DEBUG__.getSnapshot().lastTurnLatency.cut_reason === 'smart_turn_complete'",
                        timeout=8000,
                    )
                    st_fast = _http_json(url, "/api/status")
                    assert st_fast["smart_turn"]["fast_cuts"] >= 1, st_fast["smart_turn"]
                    assert st_fast["smart_turn"]["last_inference_ms"] is not None and st_fast["smart_turn"]["last_inference_ms"] > 0
                    lt_fast = st_fast["last_turn_latency"]
                    assert lt_fast["cut_reason"] == "smart_turn_complete", lt_fast
                    assert 440.0 <= lt_fast["endpoint_wait_ms"] <= 720.0, lt_fast
                    assert st_fast["latency_profiler"]["recent_count"] >= 3

                    page.keyboard.press("Escape")
                    page.wait_for_function("() => document.querySelector('#state-pill').dataset.state === 'stopped'")

                    # 5. Settings Drawer Tab 2: Smart Turn toggle + Custom Hotwords editor persistence
                    page.locator("#btn-presets").click()
                    page.wait_for_function("() => !document.querySelector('#presets-drawer').hidden")
                    page.locator(".d-tab[data-tab='chat']").click()

                    chk_st = page.locator("#drw-chk-smart-turn")
                    st_switch = page.locator("#smart-turn-card label.switch")
                    assert chk_st.is_checked()
                    st_switch.click()
                    page.wait_for_function("() => window.__ORCA_VOICE_DEBUG__.getSnapshot().smartTurn.enabled === false")
                    assert json.loads(vad_cfg.read_text(encoding="utf-8")).get("smart_turn_enabled") is False
                    st_switch.click()
                    page.wait_for_function("() => window.__ORCA_VOICE_DEBUG__.getSnapshot().smartTurn.enabled === true")

                    hw_area = page.locator("#drw-f-hotwords-rules")
                    hw_area.fill("星环引擎 => StarRing\nCustomProto")
                    page.locator("#drw-btn-save-hotwords").click()
                    page.wait_for_function(
                        "() => document.querySelector('#drw-hotwords-msg').textContent.includes('已保存')"
                    )
                    assert hw_cfg.is_file()
                    saved_hw = json.loads(hw_cfg.read_text(encoding="utf-8"))
                    assert saved_hw["custom_replacements"].get("星环引擎") == "StarRing", saved_hw
                    assert "CustomProto" in saved_hw["custom_terms"], saved_hw

                    res_custom = _http_json(
                        url,
                        "/api/test/run_text_turn",
                        {"text": "帮我测试星环引擎和customproto", "allow_chat": True, "auto_confirm": True, "wait_settled": True},
                    )
                    assert res_custom["transcript"] == "帮我测试StarRing和CustomProto", res_custom

                    # 6. Settings Drawer Tab 3: Minimal Latency Profiler diagnostic table rendered cleanly
                    page.locator(".d-tab[data-tab='diag']").click()
                    assert page.locator("#latency-profiler-card").is_visible()
                    lat_total_txt = page.locator("#lat-last-total").inner_text().strip()
                    lat_avg_txt = page.locator("#lat-avg-total").inner_text().strip()
                    st_diag_txt = page.locator("#lat-smart-turn-status").inner_text().strip()
                    assert lat_total_txt not in ("", "—"), lat_total_txt
                    assert lat_avg_txt not in ("", "—"), lat_avg_txt
                    assert "CPU 就绪" in st_diag_txt, st_diag_txt

                    tele = _http_json(url, "/api/test/telemetry")
                    assert tele["winmm_enumerate_calls"] == 0 and tele["winmm_open_calls"] == 0, tele
                    assert tele["real_mic_opens"] == 0, tele
                    assert tele["smart_turn"]["fast_cuts"] >= 1
                    assert tele["latency_profiler"]["recent_count"] >= 4
                finally:
                    browser.close()
        finally:
            exit_evt.set()
            srv_thread.join(timeout=8.0)
            breeze.stop()

    assert not console_errors, f"Console/page errors: {console_errors}"
    assert hashlib.sha256(REAL_PRESETS_PATH.read_bytes()).hexdigest() == presets_before_sha, "presets.json modified!"
    print(
        "E2E test passed: v19 backend_version=19, Latency Profiler (per-turn + 10-turn avg + Drawer table), "
        "Smart Turn v3 real CPU ONNX fast-cut (~480ms), Hotwords normalization & UI persistence; "
        "0 WinMM, 0 real sends, 0 console errors, presets.json unchanged."
    )


def main() -> int:
    test_smart_turn_real_onnx_cpu_and_fallback()
    test_continuous_vad_smart_turn_state_machine()
    test_hotwords_and_native_qwen3_support()
    test_latency_profiler_rolling_window()
    test_e2e_v19_playwright()
    print("ALL STEP 11 (v19) VERIFICATION CHECKS PASSED.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
