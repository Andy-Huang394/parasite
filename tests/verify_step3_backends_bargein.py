"""Isolated unit & Playwright regression tests for Step 3 (backend_version=11):
1. Full-stage hands-free barge-in (thinking / synthesizing / speaking):
   - Silero VAD continuous monitoring extended to thinking & synthesizing stages.
   - Anti-burst gating rejects faint noise and 2-frame bursts during thinking/synthesizing.
   - Confirmed speech during thinking IMMEDIATELY increments generation, truly aborts the
     in-flight LLM HTTP stream over TCP, discards old turn, preserves onset, and runs new turn.
   - Confirmed speech during synthesizing IMMEDIATELY aborts the in-flight Breeze HTTP request
     during TTFT over TCP, preserves onset, and runs new turn.
2. Pluggable chat_backends & speech_engines abstractions:
   - Default `orca` backend preserves strict isolation & zero regression.
   - `openai_compat` SSE streaming backend: token-by-token first-sentence split -> Breeze
     pipelined synthesis starts BEFORE LLM finishes generating; 0.0ms inter-sentence gap.
   - `ollama` `/api/chat` NDJSON streaming backend: incremental sentence split -> Breeze
     pipelined synthesis starts BEFORE Ollama finishes; 0.0ms inter-sentence gap.
   - Secrets (API keys) are NEVER persisted to disk or exposed in /api/status or telemetry.
   - UI backend switcher + /api/status exposure + zero horizontal overflow at 460px & 320px.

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
import select
import socket
import socketserver
import sys
import tempfile
import threading
import time
from typing import Any, Dict, List
from unittest.mock import patch
import wave

import numpy as np

sys.dont_write_bytecode = True

from playwright.sync_api import sync_playwright

_TESTS_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _TESTS_DIR.parent
for _p in (str(_REPO_ROOT), str(_TESTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from chat_backends import (
    AbortToken,
    ChatBackendManager,
    DEFAULT_CHAT_BACKEND,
    SUPPORTED_CHAT_BACKENDS,
    StreamingSentenceSplitter,
)
from continuous_vad import (
    ContinuousSpeechDetector,
    ContinuousVADConfig,
    DEFAULT_SILERO_VAD_MODEL,
    SileroFrameVAD,
)
from relay_bridge import CompanionOrca, FakeStubMicrophone, proto_relay
from server import CompanionServer
from speech_engines import BreezeTTSEngineAdapter, Qwen3ASREngineAdapter
from verify_conversation_breeze import request

ROOT = Path(__file__).resolve().parent.parent
REAL_SPEECH_WAV = Path(os.environ.get("ORCA_TEST_SPEECH_WAV") or (ROOT.parent / "asr-bench" / "test_zh_short_16k.wav"))
VOICE_ID = "f05_taiwan_sweet"


def _load_real_speech_snippet_s16le(start_s: float = 0.2, dur_s: float = 1.6, scale: float = 1.0) -> bytes:
    assert REAL_SPEECH_WAV.is_file(), f"Missing benchmark WAV: {REAL_SPEECH_WAV}"
    with wave.open(str(REAL_SPEECH_WAV), "rb") as wf:
        raw = wf.readframes(wf.getnframes())
    arr = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    i0 = int(start_s * 16000)
    i1 = min(arr.size, i0 + int(dur_s * 16000))
    seg = np.clip(arr[i0:i1] * scale, -1.0, 1.0)
    return np.clip(seg * 32767.0, -32768, 32767).astype("<i2").tobytes()


def _make_silence_s16le(dur_ms: int, sr: int = 16000) -> bytes:
    return b"\x00\x00" * int(sr * dur_ms / 1000.0)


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


def _sleep_until_client_disconnect(sock: socket.socket, duration_s: float) -> bool:
    """Sleep up to duration_s, returning True immediately if client closes/aborts TCP socket."""
    deadline = time.perf_counter() + duration_s
    while True:
        rem = deadline - time.perf_counter()
        if rem <= 0:
            return False
        wait_step = min(0.03, rem)
        try:
            readable, _, errored = select.select([sock], [], [sock], wait_step)
            if errored:
                return True
            if readable:
                peek = sock.recv(1, socket.MSG_PEEK)
                if not peek:
                    return True
        except (OSError, ValueError):
            return True


@contextmanager
def mock_abortable_breeze(default_ttft_s: float = 0.14, rtf_speed: float = 2.8, secs_per_char: float = 0.14):
    """Offline single-slot Breeze mock supporting configurable TTFT and real TCP abort detection."""
    lock = threading.Lock()
    state = {"active": False, "collisions": 0, "next_ttft_s": None}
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
                if state["active"]:
                    state["collisions"] += 1
                    self.send_response(409)
                    self.send_header("Content-Length", "4")
                    self.end_headers()
                    self.wfile.write(b"busy")
                    return
                state["active"] = True
                ttft_s = state["next_ttft_s"] if state["next_ttft_s"] is not None else default_ttft_s
                state["next_ttft_s"] = None

            try:
                length = int(self.headers.get("Content-Length", "0") or "0")
                body = self.rfile.read(length) if length > 0 else b""
                fields = _parse_multipart(body, self.headers.get("Content-Type", ""))
                text = fields.get("text", "")
                req_start = time.perf_counter() - t0
                dur_s = max(1.5, min(4.2, len(text) * secs_per_char))
                pcm = _make_voiced_24k_pcm(dur_s, freq_hz=205.0 + (len(records) % 3) * 24.0)

                aborted_during_ttft = _sleep_until_client_disconnect(self.connection, ttft_s)
                if aborted_during_ttft:
                    done_at = time.perf_counter() - t0
                    with lock:
                        records.append(
                            {
                                "index": len(records) + 1,
                                "voice_id": fields.get("voice_id", ""),
                                "text": text,
                                "chars": len(text),
                                "req_start_s": round(req_start, 4),
                                "first_chunk_s": None,
                                "http_done_s": round(done_at, 4),
                                "elapsed_s": round(done_at - req_start, 4),
                                "audio_s": 0.0,
                                "aborted": True,
                                "aborted_during_ttft": True,
                            }
                        )
                    return

                first_chunk_at = time.perf_counter() - t0
                self.send_response(200)
                self.send_header("Content-Type", "audio/pcm")
                self.send_header("X-Sample-Format", "s16le")
                self.send_header("X-Sample-Rate", "24000")
                self.send_header("Connection", "close")
                self.end_headers()

                chunk_bytes = 3840
                chunk_sleep = 0.08 / max(0.5, rtf_speed)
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
                    if _sleep_until_client_disconnect(self.connection, chunk_sleep):
                        aborted = True
                        break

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
                            "elapsed_s": round(done_at - req_start, 4),
                            "audio_s": round(sent_bytes / 48000.0, 3),
                            "aborted": aborted,
                            "aborted_during_ttft": False,
                        }
                    )
            finally:
                with lock:
                    state["active"] = False

    class ThreadedServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
        daemon_threads = True
        allow_reuse_address = True

    srv = ThreadedServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{srv.server_port}", records, state, t0
    finally:
        srv.shutdown()
        srv.server_close()


@contextmanager
def mock_openai_sse_server(clock_t0: float):
    """Offline OpenAI-compatible SSE streaming server with configurable script queue & real abort tracking."""
    lock = threading.Lock()
    script_queue: List[Dict[str, Any]] = []
    records: List[Dict[str, Any]] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_):
            pass

        def do_POST(self):
            if not self.path.endswith("/chat/completions"):
                self.send_error(404)
                return
            length = int(self.headers.get("Content-Length", "0") or "0")
            body = self.rfile.read(length) if length > 0 else b""
            req_json = json.loads(body.decode("utf-8"))
            req_start = time.perf_counter() - clock_t0
            auth = self.headers.get("Authorization", "")
            with lock:
                plan = script_queue.pop(0) if script_queue else {
                    "mode": "stream_multi",
                    "chunks": [("今天风很轻，我们慢慢聊。", 0.04), ("晚风吹过来的时候，整个人都会轻松不少。", 0.45)],
                }

            rec: Dict[str, Any] = {
                "index": len(records) + 1,
                "path": self.path,
                "model": req_json.get("model"),
                "stream": req_json.get("stream"),
                "auth": auth,
                "user_text": (req_json.get("messages") or [{}])[-1].get("content", ""),
                "mode": plan.get("mode", "stream_multi"),
                "req_start_s": round(req_start, 4),
                "first_token_s": None,
                "done_s": None,
                "aborted": False,
                "aborted_at_s": None,
            }
            with lock:
                records.append(rec)

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()

            try:
                if plan.get("mode") == "slow_thinking":
                    hold_s = float(plan.get("hold_s", 6.0))
                    deadline = time.perf_counter() + hold_s
                    while time.perf_counter() < deadline:
                        if _sleep_until_client_disconnect(self.connection, 0.04):
                            rec["aborted"] = True
                            rec["aborted_at_s"] = round(time.perf_counter() - clock_t0, 4)
                            return
                        try:
                            self.wfile.write(b": keepalive\n\n")
                            self.wfile.flush()
                        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                            rec["aborted"] = True
                            rec["aborted_at_s"] = round(time.perf_counter() - clock_t0, 4)
                            return
                    # If not aborted after hold_s, send fallback token
                    evt = {"choices": [{"delta": {"content": "超时未打断的旧回答。"}}]}
                    self.wfile.write(f"data: {json.dumps(evt, ensure_ascii=False)}\n\n".encode("utf-8"))
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                    rec["done_s"] = round(time.perf_counter() - clock_t0, 4)
                    return

                for seg_text, pre_delay_s in plan.get("chunks", []):
                    if pre_delay_s > 0:
                        if _sleep_until_client_disconnect(self.connection, pre_delay_s):
                            rec["aborted"] = True
                            rec["aborted_at_s"] = round(time.perf_counter() - clock_t0, 4)
                            return
                    # Stream in small 3-char token deltas
                    for i in range(0, len(seg_text), 3):
                        tok = seg_text[i : i + 3]
                        if rec["first_token_s"] is None:
                            rec["first_token_s"] = round(time.perf_counter() - clock_t0, 4)
                        evt = {"choices": [{"delta": {"content": tok}}]}
                        self.wfile.write(f"data: {json.dumps(evt, ensure_ascii=False)}\n\n".encode("utf-8"))
                        self.wfile.flush()
                        if _sleep_until_client_disconnect(self.connection, 0.015):
                            rec["aborted"] = True
                            rec["aborted_at_s"] = round(time.perf_counter() - clock_t0, 4)
                            return
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
                rec["done_s"] = round(time.perf_counter() - clock_t0, 4)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                rec["aborted"] = True
                rec["aborted_at_s"] = round(time.perf_counter() - clock_t0, 4)

    class ThreadedServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
        daemon_threads = True
        allow_reuse_address = True

    srv = ThreadedServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{srv.server_port}/v1", script_queue, records
    finally:
        srv.shutdown()
        srv.server_close()


@contextmanager
def mock_ollama_server(clock_t0: float):
    """Offline Ollama `/api/chat` NDJSON streaming mock server."""
    lock = threading.Lock()
    script_queue: List[Dict[str, Any]] = []
    records: List[Dict[str, Any]] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_):
            pass

        def do_POST(self):
            if self.path != "/api/chat":
                self.send_error(404)
                return
            length = int(self.headers.get("Content-Length", "0") or "0")
            body = self.rfile.read(length) if length > 0 else b""
            req_json = json.loads(body.decode("utf-8"))
            req_start = time.perf_counter() - clock_t0
            with lock:
                plan = script_queue.pop(0) if script_queue else {
                    "chunks": [
                        ("本地模型已就绪，首句先播报。", 0.03),
                        ("第二句在后台边生成边合成，两句之间保持零断层连续衔接。", 0.55),
                    ]
                }
            rec: Dict[str, Any] = {
                "index": len(records) + 1,
                "model": req_json.get("model"),
                "stream": req_json.get("stream"),
                "user_text": (req_json.get("messages") or [{}])[-1].get("content", ""),
                "req_start_s": round(req_start, 4),
                "done_s": None,
                "aborted": False,
            }
            with lock:
                records.append(rec)

            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
            self.send_header("Connection", "close")
            self.end_headers()

            try:
                for seg_text, pre_delay_s in plan.get("chunks", []):
                    if pre_delay_s > 0:
                        if _sleep_until_client_disconnect(self.connection, pre_delay_s):
                            rec["aborted"] = True
                            return
                    for i in range(0, len(seg_text), 4):
                        tok = seg_text[i : i + 4]
                        line = json.dumps({"message": {"role": "assistant", "content": tok}, "done": False}, ensure_ascii=False)
                        self.wfile.write((line + "\n").encode("utf-8"))
                        self.wfile.flush()
                        if _sleep_until_client_disconnect(self.connection, 0.015):
                            rec["aborted"] = True
                            return
                end_line = json.dumps({"message": {"role": "assistant", "content": ""}, "done": True}, ensure_ascii=False)
                self.wfile.write((end_line + "\n").encode("utf-8"))
                self.wfile.flush()
                rec["done_s"] = round(time.perf_counter() - clock_t0, 4)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                rec["aborted"] = True

    class ThreadedServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
        daemon_threads = True
        allow_reuse_address = True

    srv = ThreadedServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{srv.server_port}", script_queue, records
    finally:
        srv.shutdown()
        srv.server_close()


def test_unit_step3_abstractions_and_vad() -> None:
    # 1. StreamingSentenceSplitter incremental emission
    sp = StreamingSentenceSplitter()
    emitted: List[str] = []
    full_text = "回来啦，今天辛苦了。快把鞋换了去洗个手，饭菜刚热好。"
    for ch in full_text:
        emitted.extend(sp.feed(ch))
    emitted.extend(sp.flush())
    assert len(emitted) == 2, emitted
    assert emitted[0] == "回来啦，今天辛苦了。", emitted
    assert "".join(emitted) == full_text

    # Tiny opener merges cleanly into first sentence
    sp2 = StreamingSentenceSplitter()
    e2: List[str] = []
    for tok in ["好的。", "接下来", "我先帮你", "看一眼状态。", "稍等几秒钟就好。"]:
        e2.extend(sp2.feed(tok))
    e2.extend(sp2.flush())
    assert len(e2) >= 2 and e2[0].startswith("好的。") and len(e2[0]) >= 10, e2

    # 2. ChatBackendManager secret-free persistence & env fallback
    with tempfile.TemporaryDirectory() as td:
        cfg_path = Path(td) / "chat-backend.json"
        with patch.dict(os.environ, {"OPENAI_API_KEY": "", "PARASITE_OPENAI_API_KEY": ""}, clear=False):
            mgr = ChatBackendManager(get_orca_info=lambda: {"dedicated_chat_id": "test"}, config_path=cfg_path)
            assert mgr.active_backend_id == DEFAULT_CHAT_BACKEND == "orca"
            snap0 = mgr.snapshot()
            assert snap0["chat_backends_supported"] == list(SUPPORTED_CHAT_BACKENDS)
            secret_val = "tok-synthetic-never-persist-999999"
            snap1 = mgr.configure(
                backend="openai_compat",
                base_url="http://127.0.0.1:9999/v1",
                model="demo-model",
                api_key=secret_val,
            )
            assert snap1["chat_backend"] == "openai_compat"
            assert snap1["chat_backend_config"]["openai_compat"]["has_api_key"] is True
            assert snap1["chat_backend_config"]["openai_compat"]["api_key_source"] == "runtime"
            assert secret_val not in json.dumps(snap1)
            raw_disk = cfg_path.read_text(encoding="utf-8")
            assert secret_val not in raw_disk, "Secret MUST NEVER be written to disk!"

        # Env key fallback when runtime key is not set
        with patch.dict(os.environ, {"OPENAI_API_KEY": "tok-env-only-123"}, clear=False):
            mgr2 = ChatBackendManager(get_orca_info=lambda: {"dedicated_chat_id": "test"}, config_path=cfg_path)
            assert mgr2.active_backend_id == "openai_compat"
            s2 = mgr2.snapshot()
            assert s2["chat_backend_config"]["openai_compat"]["has_api_key"] is True
            assert s2["chat_backend_config"]["openai_compat"]["api_key_source"] == "env"
            assert "tok-env-only-123" not in json.dumps(s2)

    # 3. Speech engine adapters contract
    tts = BreezeTTSEngineAdapter("http://127.0.0.1:8080")
    assert tts.snapshot()["engine"] == "breeze" and tts.snapshot()["sample_rate"] == 24000
    asr_adapter = Qwen3ASREngineAdapter()
    assert asr_adapter.snapshot(ready=False)["engine"] == "qwen3_asr"

    # 4. AbortToken immediate invocation even on late registration
    tok = AbortToken(generation=3)
    called: List[str] = []
    tok.register(lambda: called.append("c1"))
    assert tok.cancel("test") is True
    assert tok.cancel("test2") is False
    tok.register(lambda: called.append("late"))
    assert called == ["c1", "late"], called

    # 5. Full-stage Silero VAD barge-in (thinking & synthesizing)
    assert DEFAULT_SILERO_VAD_MODEL.is_file()
    vad = SileroFrameVAD(DEFAULT_SILERO_VAD_MODEL)
    vad.warm()
    barge_ins: List[Dict[str, Any]] = []
    det = ContinuousSpeechDetector(
        vad,
        ContinuousVADConfig(silence_ms=640, barge_in_grace_ms=0, thinking_barge_in_grace_ms=0),
        on_barge_in=lambda onset, meta: barge_ins.append({"samples": onset.size, **meta}),
    )
    det.set_mode("monitoring_barge_in", stage="thinking", grace_ms=0)
    # Faint noise & 2-frame burst rejected during thinking
    faint = _load_real_speech_snippet_s16le(start_s=0.25, dur_s=1.2, scale=0.10)
    det.feed_pcm_s16le(faint)
    normal = _load_real_speech_snippet_s16le(start_s=0.20, dur_s=1.5, scale=1.0)
    det.feed_pcm_s16le(normal[: 2 * 512 * 2] + _make_silence_s16le(250))
    assert len(barge_ins) == 0, barge_ins

    # Sustained human speech triggers thinking barge-in with onset preserved
    det.feed_pcm_s16le(normal + _make_silence_s16le(800))
    assert len(barge_ins) == 1 and barge_ins[0]["stage"] == "thinking", barge_ins
    assert det.stats()["barge_in_by_stage"]["thinking"] == 1

    # Seamless transition thinking -> synthesizing preserves monitoring & attributes stage="synthesizing"
    det.set_mode("monitoring_barge_in", stage="thinking", grace_ms=0)
    det.set_mode("monitoring_barge_in", stage="synthesizing")
    det.feed_pcm_s16le(normal + _make_silence_s16le(800))
    assert len(barge_ins) == 2 and barge_ins[1]["stage"] == "synthesizing", barge_ins
    assert det.stats()["barge_in_by_stage"]["synthesizing"] == 1

    print("Unit tests passed: StreamingSentenceSplitter, secret-free ChatBackendManager, AbortToken, full-stage Silero VAD.")


class _Step3StubASR:
    def __init__(self):
        self.calls: List[Dict[str, Any]] = []
        self.queue: List[str] = []

    def transcribe(self, samples):
        arr = np.asarray(samples, dtype=np.float32)
        rms = float(np.sqrt(np.mean(arr * arr))) if arr.size else 0.0
        out = self.queue.pop(0) if self.queue else "你好我们聊两句"
        self.calls.append({"samples": int(arr.size), "rms": round(rms, 4), "text": out})
        return out


class _Step3StubOrca(CompanionOrca):
    def __init__(self):
        self.worktree_id = proto_relay.WORKTREE
        self.chat_state_path = None
        self.auto_rotate = False
        self.chat_id = proto_relay.CHAT
        self.sent: List[str] = []
        self.entries: List[Dict[str, str]] = []
        self.rid = "a3030303-4412-4412-4412-123456789abc"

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
        reply = "默认欧卡后端正常回复，零回归。"
        self.entries.extend(
            [
                {"kind": "message", "role": "user", "text": wire},
                {"kind": "message", "role": "assistant", "text": marker + "\n" + reply},
            ]
        )
        return {"status": "accepted", "receipt": {**base, "requestId": self.rid, "delivery": "admitted_submitted"}}


def test_browser_backends_streaming_and_full_stage_bargein() -> None:
    with (
        tempfile.TemporaryDirectory() as td,
        mock_abortable_breeze(default_ttft_s=0.14, rtf_speed=2.8, secs_per_char=0.14) as (breeze_url, breeze_recs, breeze_state, clock_t0),
        mock_openai_sse_server(clock_t0) as (sse_base_url, sse_scripts, sse_recs),
        mock_ollama_server(clock_t0) as (ollama_base_url, ollama_scripts, ollama_recs),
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
        chat_cfg = Path(td) / "chat-backend.json"

        asr = _Step3StubASR()
        orca = _Step3StubOrca()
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
                chat_config_path=chat_cfg,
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
        with patch.object(FakeStubMicrophone, "close", return_value=b"\x00\x00" * 8000):
            thread.start()
            assert ready.wait(8)
            url = f"http://127.0.0.1:{holder['server'].actual_port}"
            try:
                # ── 1. Verify v11 /api/status & default `orca` zero-regression ──
                st0 = request(url, "/api/status")
                assert st0["backend_version"] >= 11, st0
                assert st0["chat_backend"] == "orca", st0
                for _b in ("orca", "openai_compat", "ollama"):
                    assert _b in st0["chat_backends_supported"], st0
                assert st0["barge_in_stages"] == ["thinking", "synthesizing", "speaking"], st0
                assert st0["speech_engines"]["asr"]["engine"] == "qwen3_asr", st0
                assert st0["speech_engines"]["tts"]["engine"] == "breeze", st0
                assert st0["continuous_mode"] is False
                assert st0["active_voice_check"]["valid"] is True and st0["active_voice_check"]["voice_id"] == VOICE_ID

                page = browser.new_page(viewport={"width": 460, "height": 740})
                page.on("pageerror", lambda e: errors.append(str(e)))
                page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
                page.goto(url)
                page.wait_for_function("document.querySelector('#chat-mode-badge').textContent === '普通对话 · 松手发送'")
                assert page.locator("#sel-chat-backend").input_value() == "orca"
                # Zero horizontal overflow at 460px & 320px
                for w in (460, 320):
                    page.set_viewport_size({"width": w, "height": 740})
                    ov = page.evaluate("() => ({ sw: document.documentElement.scrollWidth, cw: document.documentElement.clientWidth })")
                    assert ov["sw"] <= ov["cw"] + 1, (w, ov)
                page.set_viewport_size({"width": 460, "height": 740})

                # Default `orca` F8 hold/release turn works identically
                asr.queue.append("今天天气真不错聊两句吧")
                page.keyboard.down("F8")
                page.wait_for_function("() => window.__ORCA_VOICE_DEBUG__.getSnapshot().state === 'recording'")
                page.keyboard.up("F8")
                page.wait_for_function(
                    "() => window.__ORCA_VOICE_DEBUG__.getSnapshot().state === 'idle' && window.__ORCA_VOICE_DEBUG__.getSnapshot().turnResult.includes('零回归')",
                    timeout=12000,
                )
                assert orca.sent == ["今天天气真不错聊两句吧"], orca.sent
                print("Scenario 1 passed: v11 /api/status, layout 0-overflow (460px & 320px), default `orca` zero-regression.")

                # ── 2. OpenAI-Compatible SSE Streaming -> First-Sentence Breeze Pipeline (0 gap) ──
                page.select_option("#sel-chat-backend", "openai_compat")
                page.wait_for_function("() => window.__ORCA_VOICE_DEBUG__.getSnapshot().chatBackend === 'openai_compat'")
                page.click("#btn-backend-config")
                page.fill("#f-backend-base-url", sse_base_url)
                page.fill("#f-backend-model", "test-sse-model")
                page.fill("#f-backend-api-key", "tok-test-memory-only-token")
                page.click("#btn-save-backend-config")
                page.wait_for_function("document.querySelector('#backend-config-msg').textContent.includes('已应用')")

                st_sse = request(url, "/api/status")
                assert st_sse["chat_backend"] == "openai_compat"
                assert st_sse["chat_backend_streaming"] is True
                assert st_sse["chat_backend_config"]["openai_compat"]["has_api_key"] is True
                assert "tok-test-memory-only-token" not in json.dumps(st_sse)
                assert "tok-test-memory-only-token" not in chat_cfg.read_text(encoding="utf-8")

                sse_scripts.append(
                    {
                        "mode": "stream_multi",
                        "chunks": [
                            ("晚上好，欢迎回来休息一下。", 0.03),
                            ("外面的风挺凉的，先喝杯热水暖暖胃，别着急忙别的事。", 0.70),
                        ],
                    }
                )
                breeze_before_sse = len(breeze_recs)
                request(
                    url,
                    "/api/test/run_text_turn",
                    {"text": "帮我放松一下心情", "allow_chat": True, "auto_confirm": True, "wait_settled": False},
                )
                page.wait_for_function(
                    "() => window.__ORCA_VOICE_DEBUG__.getSnapshot().state === 'idle' && window.__ORCA_VOICE_DEBUG__.getSnapshot().player.completedPieces >= 2 && window.__ORCA_VOICE_DEBUG__.getSnapshot().turnResult.includes('暖暖胃')",
                    timeout=18000,
                )
                dbg_sse = page.evaluate("() => window.__ORCA_VOICE_DEBUG__.getSnapshot()")
                sse_breeze = breeze_recs[breeze_before_sse:]
                assert len(sse_breeze) >= 2, sse_breeze
                assert len(sse_recs) == 1 and sse_recs[0]["auth"] == "Bearer tok-test-memory-only-token", sse_recs
                # CRITICAL: Piece 1 Breeze HTTP POST MUST start BEFORE SSE stream finished Piece 2!
                assert sse_breeze[0]["req_start_s"] < sse_recs[0]["done_s"], (sse_breeze[0], sse_recs[0])
                assert dbg_sse["player"]["totalGapMs"] == 0, dbg_sse["player"]
                assert dbg_sse["player"]["underrunCount"] == 0, dbg_sse["player"]
                assert dbg_sse["player"]["unityRate"] is True, dbg_sse["player"]
                assert breeze_state["collisions"] == 0, breeze_state
                print(
                    f"Scenario 2 passed: OpenAI SSE streamed -> Breeze piece 1 started at {sse_breeze[0]['req_start_s']:.2f}s "
                    f"BEFORE SSE done at {sse_recs[0]['done_s']:.2f}s; 0ms gap, 0 underruns, secret never persisted."
                )

                # ── 3. Ollama `/api/chat` NDJSON Streaming -> First-Sentence Breeze Pipeline (0 gap) ──
                request(
                    url,
                    "/api/chat_backend",
                    {"backend": "ollama", "base_url": ollama_base_url, "model": "qwen3.5:4b"},
                )
                page.wait_for_function("() => window.__ORCA_VOICE_DEBUG__.getSnapshot().chatBackend === 'ollama'")
                ollama_scripts.append(
                    {
                        "chunks": [
                            ("本地模型在线，第一句立刻播报。", 0.03),
                            ("第二句紧随其后完成流式合成，全程保持自然连贯零断层。", 0.65),
                        ]
                    }
                )
                breeze_before_ol = len(breeze_recs)
                request(
                    url,
                    "/api/test/run_text_turn",
                    {"text": "测试本地模型流式播报", "allow_chat": True, "auto_confirm": True, "wait_settled": False},
                )
                page.wait_for_function(
                    "() => window.__ORCA_VOICE_DEBUG__.getSnapshot().state === 'idle' && window.__ORCA_VOICE_DEBUG__.getSnapshot().player.completedPieces >= 2 && window.__ORCA_VOICE_DEBUG__.getSnapshot().turnResult.includes('零断层')",
                    timeout=18000,
                )
                dbg_ol = page.evaluate("() => window.__ORCA_VOICE_DEBUG__.getSnapshot()")
                ol_breeze = breeze_recs[breeze_before_ol:]
                assert len(ol_breeze) >= 2, ol_breeze
                assert len(ollama_recs) == 1 and ollama_recs[0]["stream"] is True, ollama_recs
                assert ol_breeze[0]["req_start_s"] < ollama_recs[0]["done_s"], (ol_breeze[0], ollama_recs[0])
                assert dbg_ol["player"]["totalGapMs"] == 0 and dbg_ol["player"]["underrunCount"] == 0, dbg_ol["player"]
                assert breeze_state["collisions"] == 0, breeze_state
                print(
                    f"Scenario 3 passed: Ollama /api/chat streamed -> Breeze piece 1 started at {ol_breeze[0]['req_start_s']:.2f}s "
                    f"BEFORE Ollama done at {ollama_recs[0]['done_s']:.2f}s; 0ms gap, 0 underruns."
                )

                # ── 4. Full-Stage Barge-In during `thinking` (True HTTP Stream Abort + Onset Preserved) ──
                request(url, "/api/chat_backend", {"backend": "openai_compat"})
                page.wait_for_function("() => window.__ORCA_VOICE_DEBUG__.getSnapshot().chatBackend === 'openai_compat'")
                page.locator("#chk-continuous-mode").check()
                page.wait_for_function("() => window.__ORCA_VOICE_DEBUG__.getSnapshot().continuousMode === true")
                request(
                    url,
                    "/api/continuous_mode",
                    {
                        "enabled": True,
                        "silence_ms": 640,
                        "barge_in_rms": 0.035,
                        "barge_in_frames": 5,
                        "barge_in_grace_ms": 0,
                        "thinking_barge_in_rms": 0.018,
                        "thinking_barge_in_frames": 4,
                        "thinking_barge_in_grace_ms": 0,
                    },
                )

                # Turn A hangs in thinking (6s keepalive SSE); Turn B replies quickly after barge-in!
                sse_scripts.append({"mode": "slow_thinking", "hold_s": 6.0})
                sse_scripts.append(
                    {
                        "mode": "stream_multi",
                        "chunks": [("已打断思考，直接回答你的新问题。", 0.02)],
                    }
                )
                asr.queue.extend(["这是一个需要慢思考的问题", "算了别想了直接回答新问题"])
                speech_turn_a = _load_real_speech_snippet_s16le(start_s=0.15, dur_s=1.6, scale=1.0)
                request(
                    url,
                    "/api/test/feed_continuous_pcm",
                    {"pcm_b64": base64.b64encode(speech_turn_a + _make_silence_s16le(850)).decode("ascii")},
                )
                # Wait until Turn A is actively in thinking with continuous VAD armed for thinking barge-in!
                page.wait_for_function(
                    "() => window.__ORCA_VOICE_DEBUG__.getSnapshot().state === 'waiting' && "
                    "window.__ORCA_VOICE_DEBUG__.getSnapshot().phase === 'thinking' && "
                    "window.__ORCA_VOICE_DEBUG__.getSnapshot().continuousState === 'monitoring_barge_in' && "
                    "window.__ORCA_VOICE_DEBUG__.getSnapshot().continuousBargeInStage === 'thinking'",
                    timeout=8000,
                )
                gen_thinking = page.evaluate("() => window.__ORCA_VOICE_DEBUG__.getSnapshot().generation")
                assert len(sse_recs) == 2 and sse_recs[1]["aborted"] is False, sse_recs

                # Faint noise & 2-frame burst during thinking MUST NOT abort!
                faint_pcm = _load_real_speech_snippet_s16le(start_s=0.25, dur_s=1.0, scale=0.10)
                request(url, "/api/test/feed_continuous_pcm", {"pcm_b64": base64.b64encode(faint_pcm).decode("ascii")})
                burst_pcm = speech_turn_a[: 2 * 512 * 2] + _make_silence_s16le(250)
                request(url, "/api/test/feed_continuous_pcm", {"pcm_b64": base64.b64encode(burst_pcm).decode("ascii")})
                dbg_guard = page.evaluate("() => window.__ORCA_VOICE_DEBUG__.getSnapshot()")
                assert dbg_guard["bargeInCount"] == 0 and dbg_guard["generation"] == gen_thinking, dbg_guard
                assert sse_recs[1]["aborted"] is False

                # Now speak during thinking -> MUST immediately abort SSE stream over TCP, preserve onset, and run Turn B!
                barge_t0 = time.perf_counter()
                speech_barge = _load_real_speech_snippet_s16le(start_s=0.20, dur_s=1.6, scale=1.0)
                request(
                    url,
                    "/api/test/feed_continuous_pcm",
                    {"pcm_b64": base64.b64encode(speech_barge + _make_silence_s16le(850)).decode("ascii")},
                )
                page.wait_for_function(
                    f"() => window.__ORCA_VOICE_DEBUG__.getSnapshot().bargeInCount >= 1 && "
                    f"window.__ORCA_VOICE_DEBUG__.getSnapshot().lastBargeInStage === 'thinking' && "
                    f"window.__ORCA_VOICE_DEBUG__.getSnapshot().generation > {gen_thinking}",
                    timeout=8000,
                )
                # Wait for Turn B to complete playback
                page.wait_for_function(
                    "() => window.__ORCA_VOICE_DEBUG__.getSnapshot().state === 'idle' && window.__ORCA_VOICE_DEBUG__.getSnapshot().turnResult.includes('已打断思考')",
                    timeout=14000,
                )
                assert sse_recs[1]["aborted"] is True, f"Old SSE stream was NOT truly aborted: {sse_recs[1]}"
                abort_elapsed_s = (sse_recs[1]["aborted_at_s"] - sse_recs[1]["req_start_s"])
                assert abort_elapsed_s < 4.0, f"SSE abort took too long (expected fast TCP cancel, not 6s timeout): {sse_recs[1]}"
                assert len(sse_recs) == 3 and sse_recs[2]["user_text"] == "算了别想了直接回答新问题", sse_recs
                assert asr.calls[-1]["samples"] >= 16000, asr.calls
                print(
                    f"Scenario 4 passed: thinking-stage barge-in truly aborted SSE HTTP stream over TCP "
                    f"(aborted_at={abort_elapsed_s:.2f}s << 6.0s), onset preserved ({asr.calls[-1]['samples']} samples), Turn B played."
                )

                # ── 5. Full-Stage Barge-In during `synthesizing` (True Breeze HTTP TTFT Abort) ──
                breeze_state["next_ttft_s"] = 4.5  # Next Breeze call holds TTFT 4.5s until aborted
                sse_scripts.append(
                    {
                        "mode": "stream_multi",
                        "chunks": [("这是一段正在合成首句的旧回答，马上会被打断。", 0.01)],
                    }
                )
                sse_scripts.append(
                    {
                        "mode": "stream_multi",
                        "chunks": [("合成中打断成功，现在播报最新结果。", 0.01)],
                    }
                )
                asr.queue.extend(["请合成一段长回复", "合成太慢换下一句"])
                breeze_idx_before_synth = len(breeze_recs)
                request(
                    url,
                    "/api/test/feed_continuous_pcm",
                    {"pcm_b64": base64.b64encode(speech_turn_a + _make_silence_s16le(850)).decode("ascii")},
                )
                # Wait until turn enters synthesizing (waiting + buffering + monitoring_barge_in/synthesizing)
                page.wait_for_function(
                    "() => window.__ORCA_VOICE_DEBUG__.getSnapshot().state === 'waiting' && "
                    "window.__ORCA_VOICE_DEBUG__.getSnapshot().phase === 'buffering' && "
                    "window.__ORCA_VOICE_DEBUG__.getSnapshot().continuousBargeInStage === 'synthesizing'",
                    timeout=8000,
                )
                time.sleep(0.15)  # Ensure Breeze POST is in-flight inside its 4.5s TTFT wait
                gen_synth = page.evaluate("() => window.__ORCA_VOICE_DEBUG__.getSnapshot().generation")

                request(
                    url,
                    "/api/test/feed_continuous_pcm",
                    {"pcm_b64": base64.b64encode(speech_barge + _make_silence_s16le(850)).decode("ascii")},
                )
                page.wait_for_function(
                    f"() => window.__ORCA_VOICE_DEBUG__.getSnapshot().lastBargeInStage === 'synthesizing' && "
                    f"window.__ORCA_VOICE_DEBUG__.getSnapshot().generation > {gen_synth}",
                    timeout=8000,
                )
                page.wait_for_function(
                    "() => window.__ORCA_VOICE_DEBUG__.getSnapshot().state === 'idle' && window.__ORCA_VOICE_DEBUG__.getSnapshot().turnResult.includes('合成中打断成功')",
                    timeout=14000,
                )
                aborted_breeze = breeze_recs[breeze_idx_before_synth]
                assert aborted_breeze["aborted"] is True and aborted_breeze["aborted_during_ttft"] is True, aborted_breeze
                assert aborted_breeze["elapsed_s"] < 2.5, f"Breeze TTFT abort too slow: {aborted_breeze}"
                print(
                    f"Scenario 5 passed: synthesizing-stage barge-in truly aborted Breeze HTTP TTFT over TCP "
                    f"(elapsed={aborted_breeze['elapsed_s']:.2f}s << 4.5s), new turn completed cleanly."
                )

                # ── 6. Switch back to `orca`, exit continuous mode, verify strict isolation ──
                page.select_option("#sel-chat-backend", "orca")
                page.wait_for_function("() => window.__ORCA_VOICE_DEBUG__.getSnapshot().chatBackend === 'orca'")
                page.keyboard.press("Escape")
                page.wait_for_function("() => window.__ORCA_VOICE_DEBUG__.getSnapshot().continuousMode === false", timeout=5000)

                tel = request(url, "/api/test/telemetry")
                assert tel["chat_backend"] == "orca"
                assert tel["continuous_mode"] is False and tel["continuous_mic_open"] is False
                assert tel["aborted_turns"] >= 2 and tel["aborted_handles"] >= 2, tel
                assert tel["continuous_vad"]["barge_in_by_stage"]["thinking"] >= 1, tel["continuous_vad"]
                assert tel["continuous_vad"]["barge_in_by_stage"]["synthesizing"] >= 1, tel["continuous_vad"]
                assert tel["winmm_open_calls"] == 0 and tel["winmm_enumerate_calls"] == 0 and tel["real_mic_opens"] == 0, tel
                print("Scenario 6 passed: switched back to `orca`, Esc released mic; 0 WinMM, 0 console errors.")
            finally:
                browser.close()
                exit_.set()
                thread.join(8)

        assert not thread.is_alive() and not errors, errors


def main() -> None:
    test_unit_step3_abstractions_and_vad()
    test_browser_backends_streaming_and_full_stage_bargein()
    print("ALL Step 3 isolated tests PASSED.")


if __name__ == "__main__":
    main()
