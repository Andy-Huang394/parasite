"""Isolated unit & Playwright E2E regression suite for v22 (backend_version=22):
Three-Tier Voice Architecture (Decision Router + Gemini Native Keep-Alive + Auto-Failover).

Strictly isolated:
- 0 external API requests, 0 real Orca sends (never touches bot:parasite or agent 开发),
  0 WinMM calls, 0 real mic opens, 0 real Breeze hits, 0 console/page errors,
  byte-identical presets.json.

Verifies:
1. `gemini_native` native SSE protocol (`:streamGenerateContent?alt=sse`, `x-goog-api-key`,
   `thinkingLevel=minimal`, `thinkingBudget`), real HTTP/1.1 Keep-Alive TCP socket reuse,
   background silent warmup, and `AbortToken` real TCP socket cancellation.
2. `openai_compat` optional `reasoning_effort` (`low` for glm-5.3-flash) and `enable_thinking`
   (`false` for Bailian/Qwen) passthrough.
3. Primary -> Fallback Fast Brain auto-failover on HTTP 429 / 5xx / timeout / connection error,
   and graceful fallback to Single-Brain Orca when both fast brains fail; zero plaintext keys on disk.
4. Independent Decision Router (`decision_router.py`):
   - 6 typed labels (`chitchat_fast`, `execute_orca`, `needs_confirm`, `progress_query`,
     `steer_modify`, `cancel_task`).
   - Explicit reminder/alarm/schedule interception (`"明早九点提醒我开会"` -> `execute_orca`
     parallel background dispatch to `bot:parasite`, fast brain only speaks brief ack).
   - `ollama_d1_omni` unconditionally passes `options.num_gpu = 0` (pure CPU, never steals 4060 VRAM)
     and safely falls back to `rules` on >800ms timeout or missing model (404).
   - `jev_compat` reserved cloud endpoint config & safe fallback to `rules`.
5. Full Playwright E2E:
   - `/api/status` reports `backend_version=22`, `three_tier_architecture.ready=True`,
     `decision_router`, `dual_brain` (primary + fallback + warmup).
   - Settings Drawer Tab 2 compact UI for decision router, `gemini_native`, fallback fast brain,
     `reasoning_effort`, zero horizontal overflow at 460px.
"""

from __future__ import annotations

import asyncio
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional, Set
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

from chat_backends import (  # noqa: E402
    AbortToken,
    GeminiNativeChatBackend,
    GeminiNativeConfig,
    KeepAliveHTTPPool,
    OpenAICompatChatBackend,
    OpenAICompatConfig,
    RequestAbortedError,
)
from decision_router import (  # noqa: E402
    DECISION_LABELS,
    DecisionRouter,
    DecisionRouterConfig,
    classify_rules_decision,
)
from dual_brain import (  # noqa: E402
    DualBrainManager,
    FastBrainUnavailableError,
    validate_env_var_name,
)
from server import CompanionServer  # noqa: E402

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
PARASITE_BOT_SID = "cccc1111-2222-3333-4444-555566667777"
PARASITE_BOT_WT = "wt_parasite_v22"


def _make_sine_pcm16(freq_hz: float, duration_ms: int, rate: int = 24000, amp: float = 0.25) -> bytes:
    n = max(1, int(rate * duration_ms / 1000.0))
    t = np.arange(n, dtype=np.float32) / float(rate)
    wave = amp * (0.78 * np.sin(2.0 * math.pi * freq_hz * t) + 0.22 * np.sin(2.0 * math.pi * (freq_hz * 2.0) * t))
    pcm = np.clip(wave * 32767.0, -32768, 32767).astype("<i2")
    return pcm.tobytes()


class _FakeBreezeServer:
    def __init__(self, delay_s: float = 0.015) -> None:
        self.delay_s = delay_s
        self.requests: List[Dict[str, str]] = []
        self._pcm = _make_sine_pcm16(230.0, 220, rate=24000, amp=0.22)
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


class _MockGeminiNativeServer:
    """HTTP/1.1 Keep-Alive mock Google AI Studio `:streamGenerateContent?alt=sse` server."""

    def __init__(self) -> None:
        self.requests: List[Dict[str, Any]] = []
        self.client_ports: Set[int] = set()
        self.mode: str = "ok"  # "ok" | "http_429" | "http_503" | "slow_abortable"
        self.response_delay_s: float = 0.0
        self._lock = threading.Lock()
        parent = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, _fmt, *_args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length).decode("utf-8", "replace")
                body = json.loads(raw) if raw else {}
                cport = int(self.client_address[1])
                with parent._lock:
                    parent.client_ports.add(cport)
                    mode = parent.mode
                    parent.requests.append(
                        {
                            "path": self.path,
                            "api_key": self.headers.get("x-goog-api-key", ""),
                            "connection": self.headers.get("Connection", ""),
                            "client_port": cport,
                            "body": body,
                        }
                    )

                if ":streamGenerateContent" not in self.path or "alt=sse" not in self.path:
                    err = b'{"error":{"code":404,"message":"bad gemini path"}}'
                    self.send_response(404)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(err)))
                    self.end_headers()
                    self.wfile.write(err)
                    return

                if mode == "http_429":
                    err = b'{"error":{"code":429,"message":"rate limit exceeded"}}'
                    self.send_response(429)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(err)))
                    self.end_headers()
                    self.wfile.write(err)
                    return

                if mode == "http_503":
                    err = b'{"error":{"code":503,"message":"service unavailable"}}'
                    self.send_response(503)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(err)))
                    self.end_headers()
                    self.wfile.write(err)
                    return

                if mode == "slow_abortable":
                    # Send headers + first SSE chunk, then stall until socket closes
                    self.close_connection = True
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    evt1 = {"candidates": [{"content": {"parts": [{"text": "正在输出第一段，"}]}}]}
                    self.wfile.write(f"data: {json.dumps(evt1, ensure_ascii=False)}\n\n".encode("utf-8"))
                    self.wfile.flush()
                    try:
                        time.sleep(8.0)
                    except Exception:
                        pass
                    return

                sys_text = ""
                si = body.get("systemInstruction")
                if isinstance(si, dict) and si.get("parts"):
                    sys_text = str(si["parts"][0].get("text", ""))
                contents = body.get("contents") or []
                user_text = ""
                if contents and isinstance(contents[-1], dict):
                    parts = contents[-1].get("parts") or []
                    user_text = "".join(str(p.get("text", "")) for p in parts if isinstance(p, dict))

                gen_cfg = body.get("generationConfig") or {}
                if gen_cfg.get("maxOutputTokens") == 1:
                    chunks = ["ok"]
                elif "极简、自然、口语化的中文只回一句话" in sys_text:
                    chunks = ["好的，", "我让后台帮你把提醒设上，", "弄好了告诉你。"]
                else:
                    if parent.response_delay_s > 0:
                        time.sleep(parent.response_delay_s)
                    # Include a thought part to verify GeminiNativeChatBackend filters thought=True
                    chunks = [
                        ("THOUGHT", "internal chain"),
                        ("TEXT", "Gemini原生快脑流式回答："),
                        ("TEXT", "保持长连接复用能显著压低首字延迟。"),
                    ]

                sse_frames: List[bytes] = []
                for item in chunks:
                    if isinstance(item, tuple):
                        kind, txt = item
                        part = {"text": txt, "thought": True} if kind == "THOUGHT" else {"text": txt}
                    else:
                        part = {"text": item}
                    evt = {"candidates": [{"content": {"role": "model", "parts": [part]}}]}
                    sse_frames.append(f"data: {json.dumps(evt, ensure_ascii=False)}\n\n".encode("utf-8"))
                payload_bytes = b"".join(sse_frames)

                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.send_header("Content-Length", str(len(payload_bytes)))
                self.end_headers()
                self.wfile.write(payload_bytes)
                self.wfile.flush()

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}/v1beta"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


class _MockFallbackOpenAIServer:
    """Local OpenAI-compatible SSE server simulating glm-5.3-flash / Qwen fallback."""

    def __init__(self) -> None:
        self.requests: List[Dict[str, Any]] = []
        self.mode: str = "ok"  # "ok" | "http_503"
        self._lock = threading.Lock()
        parent = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, _fmt, *_args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length).decode("utf-8", "replace")
                body = json.loads(raw) if raw else {}
                with parent._lock:
                    mode = parent.mode
                    parent.requests.append(
                        {
                            "path": self.path,
                            "auth": self.headers.get("Authorization", ""),
                            "body": body,
                        }
                    )
                if not self.path.rstrip("/").endswith("/chat/completions"):
                    err = b'{"error":"not_found"}'
                    self.send_response(404)
                    self.send_header("Content-Length", str(len(err)))
                    self.end_headers()
                    self.wfile.write(err)
                    return

                if mode == "http_503":
                    err = b'{"error":{"message":"fallback overloaded"}}'
                    self.send_response(503)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(err)))
                    self.end_headers()
                    self.wfile.write(err)
                    return

                pieces = ["备选快脑GLM已无缝接管，", "继续为你保持极速语音回复。"]
                frames = [
                    f"data: {json.dumps({'choices': [{'delta': {'content': p}}]}, ensure_ascii=False)}\n\n".encode("utf-8")
                    for p in pieces
                ]
                frames.append(b"data: [DONE]\n\n")
                payload_bytes = b"".join(frames)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Connection", "keep-alive")
                self.send_header("Content-Length", str(len(payload_bytes)))
                self.end_headers()
                self.wfile.write(payload_bytes)
                self.wfile.flush()

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}/v1"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


class _MockOllamaD1OmniServer:
    """Local mock Ollama `/v1/systemone` server verifying options.num_gpu=0 and timeout/404 fallback."""

    def __init__(self) -> None:
        self.requests: List[Dict[str, Any]] = []
        self.mode: str = "ok"  # "ok" | "timeout" | "http_404" | "wrong_chat_on_reminder"
        self.delay_s: float = 0.01
        self._lock = threading.Lock()
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, _fmt, *_args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length).decode("utf-8", "replace")
                body = json.loads(raw) if raw else {}
                with parent._lock:
                    mode = parent.mode
                    delay_s = parent.delay_s
                    parent.requests.append({"path": self.path, "body": body})

                if self.path != "/v1/systemone":
                    self.send_response(404)
                    self.end_headers()
                    return

                if mode == "timeout":
                    time.sleep(max(1.1, delay_s))
                elif delay_s > 0:
                    time.sleep(delay_s)

                if mode == "http_404":
                    err = b'{"error":"model d1-omni:600m not found"}'
                    self.send_response(404)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(err)))
                    self.end_headers()
                    self.wfile.write(err)
                    return

                utt = str((body.get("state") or {}).get("user_utterance") or "")
                has_bg = bool((body.get("state") or {}).get("has_active_bg_task"))
                if mode == "wrong_chat_on_reminder":
                    choice = "chitchat_fast"
                elif has_bg and ("停" in utt or "取消" in utt):
                    choice = "cancel_task"
                elif has_bg and ("哪了" in utt or "多久" in utt):
                    choice = "progress_query"
                elif any(k in utt for k in ("提醒", "闹钟", "日程", "天气", "代码", "画")):
                    choice = "steer_modify" if has_bg else "execute_orca"
                else:
                    choice = "chitchat_fast"

                resp_obj = {
                    "answers": {
                        "route": {"choice": choice, "probabilities": {choice: 0.94}},
                        "needs_confirmation": {"choice": "false", "noul": 0.05},
                    }
                }
                out = json.dumps(resp_obj, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                try:
                    self.wfile.write(out)
                except OSError:
                    pass

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


class _ControlledStubOrca:
    def __init__(self) -> None:
        self.chat_id = "iso-v22-test"
        self.worktree_id = "wt_iso_v22"
        self._lock = threading.Lock()
        self.sent_turns: List[Dict[str, Any]] = []
        self.busy: bool = False
        self.next_reply: str = "已帮你设好明天早上九点开会的提醒。"
        self.gate_event: Optional[threading.Event] = None
        self.turn_started_event: threading.Event = threading.Event()
        self.turn_finished_event: threading.Event = threading.Event()

    def arm_gate(self, reply: str) -> threading.Event:
        gate = threading.Event()
        with self._lock:
            self.gate_event = gate
            self.next_reply = reply
            self.turn_started_event.clear()
            self.turn_finished_event.clear()
        return gate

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
                        "state": "working" if self.busy else "done",
                    }
                ],
            }
        if cmd == "read":
            return {
                "kind": "chat",
                "source": "chat",
                "orcaSessionId": PARASITE_BOT_SID,
                "state": "working" if self.busy else "done",
                "limited": False,
                "entries": [{"kind": "message", "role": "assistant", "text": "历史消息"}],
            }
        return {"ok": True}

    def command_turn(self, text: str, _spawn, on_event, **kwargs) -> str:
        sid = str(kwargs.get("session_id") or "")
        with self._lock:
            self.busy = True
            gate = self.gate_event
            reply_text = self.next_reply
            self.sent_turns.append({"session_id": sid, "text": text, "ts": time.monotonic()})
            self.turn_started_event.set()
        if on_event:
            on_event("steer_send", steered=False, delivery="admitted_own")
        if gate is not None:
            gate.wait(timeout=12.0)
        else:
            time.sleep(0.02)
        with self._lock:
            final_reply = self.next_reply or reply_text
            self.busy = False
            self.turn_finished_event.set()
        return final_reply


def test_unit_gemini_keepalive_failover_and_router() -> None:
    gemini = _MockGeminiNativeServer()
    fallback_srv = _MockFallbackOpenAIServer()
    d1_srv = _MockOllamaD1OmniServer()
    try:
        # 1. Gemini Native SSE + thinkingLevel=minimal + thinkingBudget + Keep-Alive reuse + warmup
        pool = KeepAliveHTTPPool()
        gem_backend = GeminiNativeChatBackend(
            GeminiNativeConfig(
                base_url=gemini.url,
                model="gemini-3.5-flash-lite",
                thinking_level="minimal",
                thinking_budget=0,
                runtime_api_key="test-gemini-secret-key",
            ),
            pool=pool,
        )
        wsnap = gem_backend.warmup(timeout_s=5.0, allow_external=False)
        assert wsnap["warmed_up"] is True and wsnap["warmup_status"] == "ready", wsnap
        assert wsnap["keep_alive_pool_size"] >= 1, wsnap

        tok1 = AbortToken(generation=1)
        out1 = "".join(gem_backend.stream_reply("你好，测试长连接", abort_token=tok1))
        assert "Gemini原生快脑流式回答" in out1, out1
        assert "internal chain" not in out1, "thought=True parts must be filtered out!"

        tok2 = AbortToken(generation=2)
        out2 = "".join(gem_backend.stream_reply("再聊一句", abort_token=tok2))
        assert "保持长连接复用" in out2, out2

        pstats = pool.stats()
        assert pstats["keep_alive_reuses"] >= 2, f"Expected >=2 Keep-Alive reuses, got {pstats}"
        assert len(gemini.requests) == 3, len(gemini.requests)
        assert len(gemini.client_ports) == 1, f"Expected single reused TCP socket, got ports {gemini.client_ports}"
        req0 = gemini.requests[1]
        assert "/models/gemini-3.5-flash-lite:streamGenerateContent?alt=sse" in req0["path"], req0["path"]
        assert req0["api_key"] == "test-gemini-secret-key"
        tc = req0["body"]["generationConfig"]["thinkingConfig"]
        assert tc["thinkingLevel"] == "minimal" and tc["thinkingBudget"] == 0, tc

        # 2. Verify AbortToken real TCP socket cancellation on Keep-Alive stream
        gemini.mode = "slow_abortable"
        abort_tok = AbortToken(generation=3)

        def _cancel_soon():
            time.sleep(0.15)
            abort_tok.cancel(reason="unit_barge_in")

        threading.Thread(target=_cancel_soon, daemon=True).start()
        t_ab = time.perf_counter()
        aborted = False
        try:
            for _ in gem_backend.stream_reply("会被打断的长流", abort_token=abort_tok):
                pass
        except RequestAbortedError:
            aborted = True
        assert aborted, "Expected RequestAbortedError when AbortToken cancels active Gemini stream"
        assert (time.perf_counter() - t_ab) < 2.0, "AbortToken must close socket promptly without waiting 8s"
        gemini.mode = "ok"
        pool.close_all()

        # 3. Verify OpenAI-compat reasoning_effort & enable_thinking passthrough
        oa_backend = OpenAICompatChatBackend(
            OpenAICompatConfig(
                base_url=fallback_srv.url,
                model="qwen3.8-flash",
                reasoning_effort="low",
                enable_thinking=False,
                runtime_api_key="test-oa-key",
            )
        )
        oa_out = "".join(oa_backend.stream_reply("你好", abort_token=AbortToken(4)))
        assert "备选快脑GLM" in oa_out
        oa_body = fallback_srv.requests[-1]["body"]
        assert oa_body["reasoning_effort"] == "low", oa_body
        assert oa_body["enable_thinking"] is False, oa_body
        oa_backend.pool.close_all()

        # 4. Decision Router unit checks: 6 labels + reminder interception + d1-omni num_gpu=0 + timeout fallback
        for lbl in ("chitchat_fast", "execute_orca", "needs_confirm", "progress_query", "steer_modify", "cancel_task"):
            assert lbl in DECISION_LABELS
        rem_dec = classify_rules_decision("明早九点提醒我开会", has_active_bg_task=False)
        assert rem_dec["label"] == "execute_orca" and rem_dec["sub_intent"] == "reminder_schedule", rem_dec
        rem_dec2 = classify_rules_decision("帮我定个明天七点的闹钟", has_active_bg_task=False)
        assert rem_dec2["label"] == "execute_orca" and rem_dec2["sub_intent"] == "reminder_schedule", rem_dec2
        chat_dec = classify_rules_decision("今天有点累，陪我聊两句吧", has_active_bg_task=False)
        assert chat_dec["label"] == "chitchat_fast", chat_dec
        risk_dec = classify_rules_decision("帮我运行 rm -rf C:/temp 彻底清空目录", has_active_bg_task=False)
        assert risk_dec["label"] == "needs_confirm", risk_dec
        assert classify_rules_decision("做到哪了？", has_active_bg_task=True)["label"] == "progress_query"
        assert classify_rules_decision("改成深色主题", has_active_bg_task=True)["label"] == "steer_modify"
        assert classify_rules_decision("别做了，取消任务", has_active_bg_task=True)["label"] == "cancel_task"

        # Test ollama_d1_omni with forced options.num_gpu=0
        router = DecisionRouter(
            DecisionRouterConfig(
                backend="ollama_d1_omni",
                ollama_base_url=d1_srv.url,
                ollama_model="d1-omni:600m",
                timeout_ms=400,
            )
        )
        d1_res = router.route("明早九点提醒我开会", has_active_bg_task=False, fake_mic=True)
        assert d1_res["label"] == "execute_orca", d1_res
        assert d1_res["backend_used"] == "ollama_d1_omni" and not d1_res["fallback_used"], d1_res
        last_d1_req = d1_srv.requests[-1]["body"]
        assert last_d1_req["options"]["num_gpu"] == 0, f"MUST force options.num_gpu=0! got {last_d1_req}"
        assert last_d1_req["model"] == "d1-omni:600m"

        # Safety guard: even if d1-omni mistakenly returns chitchat_fast for a reminder, guard keeps execute_orca!
        d1_srv.mode = "wrong_chat_on_reminder"
        guarded = router.route("明天早上九点提醒我开会，能做到吗？", has_active_bg_task=False, fake_mic=True)
        assert guarded["label"] == "execute_orca" and guarded["reason"] == "reminder_safety_guard", guarded

        # Timeout > timeout_ms -> safe auto-fallback to rules
        d1_srv.mode = "timeout"
        d1_srv.delay_s = 1.2
        to_res = router.route("明早九点提醒我开会", has_active_bg_task=False, fake_mic=True)
        assert to_res["label"] == "execute_orca"
        assert to_res["backend_used"] == "rules" and to_res["fallback_used"] is True, to_res

        # Missing model HTTP 404 -> safe auto-fallback to rules
        d1_srv.mode = "http_404"
        d1_srv.delay_s = 0.0
        m404 = router.route("讲个笑话逗我开心", has_active_bg_task=False, fake_mic=True)
        assert m404["label"] == "chitchat_fast"
        assert m404["backend_used"] == "rules" and m404["fallback_used"] is True, m404

        # jev_compat unconfigured -> safe auto-fallback to rules
        router.configure(backend="jev_compat", jev_base_url="")
        jev_fb = router.route("明早九点提醒我开会", has_active_bg_task=False, fake_mic=True)
        assert jev_fb["label"] == "execute_orca" and jev_fb["backend_used"] == "rules" and jev_fb["fallback_used"] is True

        # 5. Primary 429 -> Fallback failover + Both fail -> FastBrainUnavailableError + Zero secrets on disk
        with tempfile.TemporaryDirectory(prefix="v22-unit-") as td:
            cfg_path = Path(td) / "dual-brain.json"
            mgr = DualBrainManager(config_path=cfg_path, allow_external_warmup=False)
            mgr.configure(
                enabled=True,
                fast_backend="gemini_native",
                base_url=gemini.url,
                model="gemini-3.5-flash-lite",
                thinking_level="minimal",
                api_key_env="GEMINI_API_KEY",
                api_key="secret-primary-never-disk",
                fallback={
                    "enabled": True,
                    "fast_backend": "openai_compat",
                    "base_url": fallback_srv.url,
                    "model": "glm-5.3-flash",
                    "reasoning_effort": "low",
                    "api_key_env": "ZHIPU_API_KEY",
                    "api_key": "secret-fallback-never-disk",
                },
                trigger_warmup=False,
            )
            disk_raw = cfg_path.read_text(encoding="utf-8")
            snap_raw = json.dumps(mgr.snapshot(), ensure_ascii=False)
            assert "secret-primary-never-disk" not in disk_raw and "secret-fallback-never-disk" not in disk_raw
            assert "secret-primary-never-disk" not in snap_raw and "secret-fallback-never-disk" not in snap_raw

            # Primary 429 -> seamless failover to Fallback glm-5.3-flash with reasoning_effort=low
            gemini.mode = "http_429"
            failover_events: List[Dict[str, Any]] = []
            reply_fo = "".join(
                mgr.stream_fast_reply(
                    "你好呀",
                    abort_token=AbortToken(10),
                    on_event=lambda name, **kw: failover_events.append({"name": name, **kw}),
                    fake_mic=True,
                )
            )
            assert "备选快脑GLM已无缝接管" in reply_fo, reply_fo
            assert any(e["name"] == "fast_brain_failover" and e.get("status_code") == 429 for e in failover_events)
            assert fallback_srv.requests[-1]["body"]["reasoning_effort"] == "low"
            assert mgr.snapshot()["stats"]["fast_failover_count"] == 1

            # Both Primary (429) and Fallback (503) fail -> FastBrainUnavailableError
            fallback_srv.mode = "http_503"
            both_failed = False
            try:
                list(mgr.stream_fast_reply("再试一次", abort_token=AbortToken(11), fake_mic=True))
            except FastBrainUnavailableError as exc:
                both_failed = True
                assert exc.failover_attempted is True
            assert both_failed, "Expected FastBrainUnavailableError when primary & fallback both fail"
            mgr.close()

        print("[unit] v22 gemini_native Keep-Alive + AbortToken + 429 failover + d1-omni num_gpu=0 + rules fallback OK", flush=True)
    finally:
        gemini.stop()
        fallback_srv.stop()
        d1_srv.stop()


def _api_get(base_url: str, path: str) -> Dict[str, Any]:
    with urllib.request.urlopen(f"{base_url}{path}", timeout=8) as r:
        return json.loads(r.read().decode("utf-8"))


def _api_post(base_url: str, path: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    req = urllib.request.Request(
        f"{base_url}{path}",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode("utf-8"))


def _wait_until(pred, timeout_s: float = 8.0, interval_s: float = 0.04) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(interval_s)
    return bool(pred())


def test_e2e_v22_three_tier_playwright() -> None:
    presets_sha_before = hashlib.sha256(REAL_PRESETS_PATH.read_bytes()).hexdigest()
    breeze = _FakeBreezeServer(delay_s=0.015)
    gemini = _MockGeminiNativeServer()
    fallback_srv = _MockFallbackOpenAIServer()
    d1_srv = _MockOllamaD1OmniServer()
    stub_orca = _ControlledStubOrca()

    def fake_orca_cli(args: List[str], _timeout: float = 10.0) -> Dict[str, Any]:
        if args == ["bot", "list"]:
            return {
                "bots": [
                    {"id": "bot-parasite", "name": "parasite", "agent": "antigravity", "paused": False},
                ]
            }
        if args == ["agent", "list"]:
            return {
                "agents": [
                    {
                        "orcaSessionId": PARASITE_BOT_SID,
                        "kind": "chat",
                        "agent": "antigravity",
                        "state": "done",
                        "worktreeId": PARASITE_BOT_WT,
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
                        "id": PARASITE_BOT_SID,
                        "title": "Home",
                        "home": True,
                        "closed": False,
                        "lastActivityAt": 1798122000000,
                    }
                ],
            }
        return {"ok": True}

    with tempfile.TemporaryDirectory(prefix="v22-e2e-") as td:
        td_path = Path(td)
        policy_path = td_path / "conversation-mode.json"
        policy_path.write_text(
            json.dumps({"ordinary_chat": True, "auto_send_on_release": True}),
            encoding="utf-8",
        )
        temp_presets = td_path / "presets.json"
        temp_presets.write_bytes(REAL_PRESETS_PATH.read_bytes())
        db_cfg_path = td_path / "dual-brain.json"

        loop = asyncio.new_event_loop()
        srv = CompanionServer(
            project_dir=PROJECT_DIR,
            host="127.0.0.1",
            port=0,
            enable_test_hooks=True,
            skip_asr_warm=True,
            skip_smart_turn_warm=True,
            fake_mic=True,
            breeze_base_url=breeze.url,
            presets_path=temp_presets,
            policy_path=policy_path,
            chat_config_path=td_path / "chat-backend.json",
            orca_target_config_path=td_path / "orca-target.json",
            orca_target_cli_runner=fake_orca_cli,
            auto_discover_orca_targets=True,
            async_prefetch_orca_targets=False,
            allow_filler_warm=False,
            filler_cache_dir=td_path / "filler-cache",
            filler_config_path=td_path / "filler.json",
            vad_config_path=td_path / "vad.json",
            hotwords_config_path=td_path / "hotwords.json",
            dual_brain_config_path=db_cfg_path,
        )
        srv.bridge.orca = stub_orca
        srv.bridge.progress_poll_interval_s = 0.08

        ready_evt = threading.Event()
        runner_box: Dict[str, Any] = {}

        def _run_srv() -> None:
            asyncio.set_event_loop(loop)

            async def _boot():
                runner_box["runner"] = await srv.start()
                ready_evt.set()

            loop.run_until_complete(_boot())
            loop.run_forever()

        srv_thread = threading.Thread(target=_run_srv, daemon=True)
        srv_thread.start()
        assert ready_evt.wait(timeout=8.0), "Server failed to start"
        base_url = f"http://127.0.0.1:{srv.actual_port}"

        console_errors: List[str] = []
        page_errors: List[str] = []

        try:
            # 1. Verify /api/status v23 three-tier + ThinkingFiller fast-brain suppression fields
            status = _api_get(base_url, "/api/status")
            assert status["backend_version"] >= 23, status
            assert status["three_tier_architecture"]["ready"] is True, status["three_tier_architecture"]
            assert status["three_tier_architecture"]["version"] >= 23
            assert status["thinking_filler"]["fast_brain_suppressed"] is True, status["thinking_filler"]
            assert status["decision_router"]["backend"] == "rules"
            assert status["decision_router"]["ollama_num_gpu"] == 0
            assert "gemini_native" in status["chat_backends_supported"]
            assert "gemini_native" in status["dual_brain"]["fast_backends_supported"]
            assert status["orca_target"]["short_name"] == "parasite"

            with sync_playwright() as p:
                browser = p.chromium.launch(
                    channel="msedge",
                    headless=True,
                    args=["--autoplay-policy=no-user-gesture-required"],
                )
                page = browser.new_page(viewport={"width": 460, "height": 740})
                page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
                page.on("pageerror", lambda e: page_errors.append(str(e)))
                page.goto(base_url, wait_until="networkidle")
                page.wait_for_function("() => window.__ORCA_VOICE_DEBUG__?.getSnapshot()?.backendVersion >= 23", timeout=8000)

                # 2. Configure Three-Tier via Settings Drawer Tab 2 UI
                page.click("#btn-presets")
                page.click('.d-tab[data-tab="chat"]')
                page.wait_for_selector("#dual-brain-card", state="visible")

                # Verify v23 UX optimization: switching fast backend to gemini_native with empty URL/Model auto-fills defaults
                page.fill("#drw-f-fast-base-url", "")
                page.fill("#drw-f-fast-model", "")
                page.select_option("#drw-sel-fast-backend", "gemini_native")
                assert page.input_value("#drw-f-fast-base-url") == "https://generativelanguage.googleapis.com/v1beta"
                assert page.input_value("#drw-f-fast-model") == "gemini-3.5-flash-lite"
                assert page.input_value("#drw-f-fast-api-key-env") == "GEMINI_API_KEY"

                # Verify recommended template button fills gemini_native + glm-5.3-flash
                page.click("#drw-btn-apply-recommended-fast")
                assert page.input_value("#drw-f-fast-model") == "gemini-3.5-flash-lite"
                assert page.input_value("#drw-f-fallback-model") == "glm-5.3-flash"

                # Point to local loopback mocks (0 external traffic!)
                page.select_option("#drw-sel-decision-router", "ollama_d1_omni")
                page.fill("#drw-f-decision-timeout", "450")
                page.fill("#drw-f-decision-ollama-url", d1_srv.url)
                page.fill("#drw-f-decision-ollama-model", "d1-omni:600m")

                page.select_option("#drw-sel-fast-backend", "gemini_native")
                page.fill("#drw-f-fast-base-url", gemini.url)
                page.fill("#drw-f-fast-model", "gemini-3.5-flash-lite")
                page.select_option("#drw-sel-fast-thinking-level", "minimal")
                page.fill("#drw-f-fast-api-key", "e2e-mem-gemini-key")

                page.select_option("#drw-sel-fallback-backend", "openai_compat")
                page.fill("#drw-f-fallback-base-url", fallback_srv.url)
                page.fill("#drw-f-fallback-model", "glm-5.3-flash")
                page.select_option("#drw-sel-fallback-reasoning-effort", "low")
                page.fill("#drw-f-fallback-api-key", "e2e-mem-glm-key")

                page.click('label:has(#drw-chk-dual-brain)')
                page.wait_for_function("() => !document.getElementById('drw-btn-save-dual-brain')?.disabled", timeout=5000)
                page.click("#drw-btn-save-dual-brain")
                page.wait_for_function(
                    "() => window.__ORCA_VOICE_DEBUG__.getSnapshot().dualBrain?.mode === 'active' "
                    "&& window.__ORCA_VOICE_DEBUG__.getSnapshot().dualBrain?.failover_ready === true "
                    "&& window.__ORCA_VOICE_DEBUG__.getSnapshot().decisionRouter?.backend === 'ollama_d1_omni'",
                    timeout=6000,
                )

                # Verify zero horizontal overflow in Drawer at 460px width
                ov = page.evaluate("() => ({ sw: document.documentElement.scrollWidth, cw: document.documentElement.clientWidth })")
                assert ov["sw"] <= ov["cw"] + 2, f"Drawer horizontal overflow: {ov}"

                # Verify plaintext secrets NOT written to dual-brain.json
                persisted = db_cfg_path.read_text(encoding="utf-8")
                assert "e2e-mem-gemini-key" not in persisted and "e2e-mem-glm-key" not in persisted
                page.click("#btn-close-drawer")

                # Wait for automatic silent background warmup of Gemini Keep-Alive socket!
                assert _wait_until(
                    lambda: _api_get(base_url, "/api/dual_brain")["primary_warmup"]["warmed_up"] is True,
                    timeout_s=5.0,
                ), _api_get(base_url, "/api/dual_brain")["primary_warmup"]

                # Seed synthetic ThinkingFiller with short delay (0.12s) and give Gemini 0.25s response delay:
                # v23 MUST suppress ThinkingFiller on fast-brain direct turns (played_count == 0)!
                _api_post(
                    base_url,
                    "/api/test/thinking_filler",
                    {"enabled": True, "delay_s": 0.12, "seed_synthetic": True, "duration_ms": 400},
                )
                gemini.response_delay_s = 0.25

                # ── Scenario 1: Gemini Native SSE + thinking=minimal + Keep-Alive reuse + 0 ThinkingFiller ──
                orca_before_1 = len(stub_orca.sent_turns)
                res1 = _api_post(
                    base_url,
                    "/api/test/run_text_turn",
                    {"text": "用一句话说说语音助手怎么降低延迟？", "auto_confirm": True, "wait_settled": True},
                )
                assert res1["ok"] and res1["route"] == "dual_brain_fast", res1
                reply1 = (res1.get("result") or "").strip()
                assert "Gemini原生快脑流式回答" in reply1, res1
                for bad_opener in ("嗯，我想想", "嗯，让我想想", "让我想想", "嗯,我想想", "嗯,让我想想"):
                    assert not reply1.startswith(bad_opener), f"Fast brain reply must not start with filler opener: {reply1}"
                assert len(stub_orca.sent_turns) == orca_before_1
                assert _wait_until(lambda: srv.bridge.ui_state == "idle", timeout_s=5.0)
                tele1 = _api_get(base_url, "/api/test/telemetry")
                filler_events_1 = [e for e in tele1["events"] if e.get("type") == "thinking_filler_played"]
                assert len(filler_events_1) == 0, f"Fast brain chitchat_fast must NOT trigger ThinkingFiller! {filler_events_1}"
                assert tele1["thinking_filler"]["played_count"] == 0, tele1["thinking_filler"]
                # Verify fast-brain systemInstruction explicitly forbids robotic filler openers
                last_sys = (gemini.requests[-1]["body"].get("systemInstruction") or {}).get("parts", [{}])[0].get("text", "")
                assert "严禁" in last_sys and "嗯，我想想" in last_sys, last_sys
                db1 = _api_get(base_url, "/api/dual_brain")
                assert db1["primary_warmup"]["keep_alive_reuses"] >= 1, db1["primary_warmup"]
                assert gemini.requests[-1]["body"]["generationConfig"]["thinkingConfig"]["thinkingLevel"] == "minimal"
                # Verify d1-omni received num_gpu=0!
                assert len(d1_srv.requests) >= 1 and d1_srv.requests[-1]["body"]["options"]["num_gpu"] == 0
                gemini.response_delay_s = 0.0

                # ── Scenario 2: Primary Gemini HTTP 429 -> seamless failover to Fallback glm-5.3-flash (reasoning_effort=low) ──
                gemini.mode = "http_429"
                res2 = _api_post(
                    base_url,
                    "/api/test/run_text_turn",
                    {"text": "今天有点累，陪我聊两句吧。", "auto_confirm": True, "wait_settled": True},
                )
                assert res2["ok"] and res2["route"] == "dual_brain_fast", res2
                assert "备选快脑GLM已无缝接管" in (res2.get("result") or ""), res2
                assert fallback_srv.requests[-1]["body"]["reasoning_effort"] == "low"
                assert _wait_until(lambda: srv.bridge.ui_state == "idle", timeout_s=5.0)
                assert _api_get(base_url, "/api/thinking_filler")["played_count"] == 0
                db2 = _api_get(base_url, "/api/dual_brain")
                assert db2["stats"]["fast_failover_count"] >= 1, db2["stats"]
                assert db2["last_failover"]["status_code"] == 429, db2["last_failover"]

                # ── Scenario 3: Both Primary (429) & Fallback (503) unavailable -> graceful Single-Brain Orca fallback ──
                # When falling back to slow Single-Brain Orca (> delay_s=0.12s), ThinkingFiller IS allowed to play!
                fallback_srv.mode = "http_503"
                gate_orca_fb = stub_orca.arm_gate("双快脑暂不可用，Orca单脑已兜底回复。")

                def _release_orca_after_filler():
                    time.sleep(0.28)
                    gate_orca_fb.set()

                threading.Thread(target=_release_orca_after_filler, daemon=True).start()
                orca_before_3 = len(stub_orca.sent_turns)
                res3 = _api_post(
                    base_url,
                    "/api/test/run_text_turn",
                    {"text": "什么是协程？", "auto_confirm": True, "wait_settled": True},
                )
                assert res3["ok"] and len(stub_orca.sent_turns) == orca_before_3 + 1, res3
                assert "Orca单脑已兜底回复" in (res3.get("result") or ""), res3
                assert _wait_until(lambda: srv.bridge.ui_state == "idle", timeout_s=5.0)
                filler_after_orca_fb = _api_get(base_url, "/api/thinking_filler")["played_count"]
                assert filler_after_orca_fb >= 1, "Slow single-brain Orca fallback should still allow ThinkingFiller!"
                db3 = _api_get(base_url, "/api/dual_brain")
                assert db3["stats"]["fast_all_failed_orca_fallback_count"] >= 1, db3["stats"]

                # Restore mocks for Scenario 4
                gemini.mode = "ok"
                fallback_srv.mode = "ok"

                # ── Scenario 4: d1-omni timeout -> safe fallback to rules + "明早九点提醒我开会" -> execute_orca parallel bg (0 extra ThinkingFiller) ──
                d1_srv.mode = "timeout"
                d1_srv.delay_s = 1.2
                gate_rem = stub_orca.arm_gate("好的，已经为你创建了明天早上九点开会的提醒日程。")
                res4 = _api_post(
                    base_url,
                    "/api/test/run_text_turn",
                    {"text": "明早九点提醒我开会", "auto_confirm": True, "wait_settled": True},
                )
                assert res4["ok"] and res4["route"] == "dual_brain_execute_ack", res4
                assert _api_get(base_url, "/api/thinking_filler")["played_count"] == filler_after_orca_fb, (
                    "execute_orca fast ack must NOT layer ThinkingFiller!"
                )
                assert stub_orca.turn_started_event.wait(timeout=3.0), "Background bot:parasite must launch in parallel!"
                assert "明早九点提醒我开会" in stub_orca.sent_turns[-1]["text"]
                assert _wait_until(lambda: srv.bridge.ui_state == "idle", timeout_s=6.0)
                dr4 = _api_get(base_url, "/api/decision_router")
                assert dr4["stats"]["fallback_to_rules_count"] >= 1, dr4["stats"]
                assert dr4["last_decision"]["label"] == "execute_orca", dr4["last_decision"]
                assert dr4["last_decision"]["sub_intent"] == "reminder_schedule", dr4["last_decision"]
                assert dr4["last_decision"]["fallback_used"] is True, dr4["last_decision"]
                assert _api_get(base_url, "/api/dual_brain")["stats"]["reminder_execute_intercepts"] >= 1

                # Release background reminder task -> completes cleanly via WHEN_IDLE
                gate_rem.set()
                assert stub_orca.turn_finished_event.wait(timeout=3.0)
                assert _wait_until(
                    lambda: _api_get(base_url, "/api/dual_brain")["stats"]["bg_completed_delivered"] >= 1,
                    timeout_s=6.0,
                )
                assert _wait_until(lambda: srv.bridge.ui_state == "idle", timeout_s=6.0)

                # Final visual check: Round-face mode ('face') renders soft white face + dark black straight eyes
                page.click('button[data-orb-mode="face"]')
                page.wait_for_timeout(180)
                face_px = page.evaluate(
                    """() => {
                        const c = document.getElementById('orb-canvas');
                        if (!c) return null;
                        const ctx = c.getContext('2d');
                        const w = c.width, h = c.height;
                        const cx = Math.round(w / 2), cy = Math.round(h / 2);
                        const d = ctx.getImageData(0, 0, w, h).data;
                        const px = (x, y) => {
                          const i = (y * w + x) * 4;
                          return [d[i], d[i+1], d[i+2], d[i+3]];
                        };
                        const center = px(cx, cy);
                        let darkInFace = 0;
                        let brightInFace = 0;
                        const span = Math.round(Math.min(w, h) * 0.22);
                        for (let yy = cy - span; yy <= cy + span; yy += 2) {
                          for (let xx = cx - span; xx <= cx + span; xx += 2) {
                            const [r, g, b] = px(xx, yy);
                            if (r > 210 && g > 205 && b > 200) brightInFace++;
                            if (r < 40 && g < 40 && b < 45) darkInFace++;
                          }
                        }
                        return { center, brightInFace, darkInFace };
                    }"""
                )
                assert face_px is not None, "sphere-canvas missing"
                assert face_px["brightInFace"] > 50, f"Expected white face pixels, got {face_px}"
                assert face_px["darkInFace"] > 8, f"Expected black eye bar pixels inside white face, got {face_px}"

                # Final telemetry & invariant checks
                tele = _api_get(base_url, "/api/test/telemetry")
                assert tele["winmm_enumerate_calls"] == 0, tele
                assert tele["winmm_open_calls"] == 0, tele
                assert tele["real_mic_opens"] == 0, tele
                assert console_errors == [], f"Console errors: {console_errors}"
                assert page_errors == [], f"Page errors: {page_errors}"

                browser.close()
        finally:
            srv.bridge.shutdown()
            fut = asyncio.run_coroutine_threadsafe(runner_box["runner"].cleanup(), loop)
            fut.result(timeout=5)
            loop.call_soon_threadsafe(loop.stop)
            srv_thread.join(timeout=5)
            breeze.stop()
            gemini.stop()
            fallback_srv.stop()
            d1_srv.stop()

    presets_sha_after = hashlib.sha256(REAL_PRESETS_PATH.read_bytes()).hexdigest()
    assert presets_sha_before == presets_sha_after, "presets.json MUST remain byte-identical!"
    print(
        "[e2e] v22 Three-Tier Playwright E2E PASSED: "
        "backend_version=22 + gemini_native SSE/thinking=minimal/Keep-Alive warmup & reuse + "
        "429 auto-failover to glm reasoning_effort=low + dual-fail Orca fallback + "
        "d1-omni num_gpu=0 & timeout->rules + reminder->execute_orca parallel bg + "
        "0 WinMM + 0 console errors + presets.json intact!",
        flush=True,
    )


def main() -> int:
    test_unit_gemini_keepalive_failover_and_router()
    test_e2e_v22_three_tier_playwright()
    print("ALL v22 THREE-TIER VERIFICATION CHECKS PASSED!", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
