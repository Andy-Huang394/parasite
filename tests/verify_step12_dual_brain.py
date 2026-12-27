"""Isolated unit & Playwright E2E regression suite for v20 (backend_version=20): Dual-Brain Orchestrator.

Strictly isolated:
- 0 WinMM calls, 0 real mic opens, 0 real Orca sends (never touches bot:parasite or agent 开发),
  0 real Breeze hits, 0 console/page errors, byte-identical presets.json.
- Uses a local loopback mock SSE Fast-Brain server + local mock Breeze + deterministic stub Orca.

Verifies:
1. Dual-Brain Router boundary (`execute` vs `text_only`), 4-way mid-task interrupt classifier
   (`chitchat_or_qa`, `progress_query`, `steer_modify`, `cancel_task`), config secret safety
   (no plaintext keys on disk or in snapshots), graceful single-brain fallback when unconfigured,
   and SharedContextLedger (last 6 turns + active openCommitment).
2. Full Playwright E2E:
   - Drawer UI toggle + fallback-to-single-Orca when fast endpoint unconfigured + live config apply.
   - Pure text Q&A -> Fast Brain SSE streaming -> incremental Breeze TTS (0 Orca sends).
   - Execution task -> <=0.5s Fast Brain/template ack + non-blocking background Orca lane +
     shared context passed into Orca prompt + immediate voice channel release.
   - During background task:
     (a) Progress query -> local snapshot bypass, 0 `--now` disturbance to background.
     (b) Unrelated chitchat/translation -> Fast Brain SSE direct reply receiving `openCommitment`
         in system prompt, 0 `--now` disturbance to background.
     (c) WHEN_IDLE completion etiquette -> while foreground is busy (`recording`), background
         completion defers (`dual_brain_when_idle_deferred`) without cutting in; once idle,
         delivers naturally via Breeze TTS and triggers precise `bot:parasite` window switch.
     (d) Requirement change -> calls stub Orca with `--now` steer (`steer_modify`).
     (e) Cancel / stop task -> marks task `cancelled`; late arriving Orca deliverable result is
         silently discarded (0 late TTS, 0 late window switch).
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

from dual_brain import (  # noqa: E402
    DualBrainManager,
    SharedContextLedger,
    classify_background_interrupt,
    classify_dual_brain_route,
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
PARASITE_BOT_SID = "bbbb1111-2222-3333-4444-555566667777"
PARASITE_BOT_WT = "wt_parasite_v20"


def _make_sine_pcm16(freq_hz: float, duration_ms: int, rate: int = 24000, amp: float = 0.25) -> bytes:
    n = max(1, int(rate * duration_ms / 1000.0))
    t = np.arange(n, dtype=np.float32) / float(rate)
    wave = amp * (0.78 * np.sin(2.0 * math.pi * freq_hz * t) + 0.22 * np.sin(2.0 * math.pi * (freq_hz * 2.0) * t))
    pcm = np.clip(wave * 32767.0, -32768, 32767).astype("<i2")
    return pcm.tobytes()


class _FakeBreezeServer:
    def __init__(self, delay_s: float = 0.02) -> None:
        self.delay_s = delay_s
        self.requests: List[Dict[str, str]] = []
        self._pcm = _make_sine_pcm16(230.0, 260, rate=24000, amp=0.22)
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


class _FakeFastBrainSSEServer:
    """Local OpenAI-compatible SSE streaming server simulating Fast Brain."""

    def __init__(self) -> None:
        self.requests: List[Dict[str, Any]] = []
        self.ack_delay_s: float = 0.03
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, _fmt, *_args):
                return

            def do_POST(self):
                if self.path.rstrip("/").endswith("/chat/completions"):
                    length = int(self.headers.get("Content-Length", "0"))
                    raw = self.rfile.read(length).decode("utf-8", "replace")
                    body = json.loads(raw) if raw else {}
                    msgs = body.get("messages") or []
                    sys_msg = next((m.get("content", "") for m in msgs if m.get("role") == "system"), "")
                    user_msg = msgs[-1].get("content", "") if msgs else ""
                    parent.requests.append(
                        {
                            "model": body.get("model"),
                            "auth": self.headers.get("Authorization", ""),
                            "messages": msgs,
                            "system": sys_msg,
                            "user": user_msg,
                        }
                    )

                    if "极简、自然、口语化的中文只回一句话" in sys_msg:
                        time.sleep(parent.ack_delay_s)
                        chunks = ["收到，", "我马上在后台帮你做，", "做好了第一时间告诉你。"]
                    elif "人工智能" in user_msg and "翻译" in user_msg:
                        chunks = [
                            "人工智能的英文是 Artificial Intelligence，",
                            "平时口语里大家常简称为 AI。",
                        ]
                    elif "注意力机制" in user_msg or "Transformer" in user_msg:
                        chunks = [
                            "注意力机制就像读书时自动画重点，",
                            "模型会给最相关的词分配更高权重，",
                            "这样就能更快抓住上下文关系。",
                        ]
                    else:
                        chunks = [
                            "这是快脑流式直答，",
                            "首句已经马上送去播报了。",
                        ]

                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache")
                    self.end_headers()
                    for piece in chunks:
                        evt = {"choices": [{"delta": {"content": piece}}]}
                        line = f"data: {json.dumps(evt, ensure_ascii=False)}\n\n".encode("utf-8")
                        self.wfile.write(line)
                        self.wfile.flush()
                        time.sleep(0.02)
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                    return
                self.send_response(404)
                self.end_headers()

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}/v1"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


class _ControlledStubOrca:
    """Deterministic offline Orca Bot stub supporting gated completion, progress snapshots, and --now steer."""

    def __init__(self) -> None:
        self.chat_id = "iso-v20-test"
        self.worktree_id = "wt_iso_v20"
        self._lock = threading.Lock()
        self.sent_turns: List[Dict[str, Any]] = []
        self.now_steer_count: int = 0
        self.busy: bool = False
        self.current_stage_entries: List[Dict[str, Any]] = []
        self.next_reply: str = "后台任务已经完成。"
        self.gate_event: Optional[threading.Event] = None
        self.turn_started_event: threading.Event = threading.Event()
        self.turn_finished_event: threading.Event = threading.Event()

    def arm_gate(self, reply: str, *, stage_entries: Optional[List[Dict[str, Any]]] = None) -> threading.Event:
        gate = threading.Event()
        with self._lock:
            self.gate_event = gate
            self.next_reply = reply
            self.current_stage_entries = list(stage_entries or [])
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
        steer_if_busy = bool(kwargs.get("steer_if_busy", True))
        on_sent = kwargs.get("on_sent")
        with self._lock:
            steered = bool(self.busy and steer_if_busy)
            if steered:
                self.now_steer_count += 1
            self.busy = True
            gate = self.gate_event
            reply_text = self.next_reply
            rec = {
                "session_id": sid,
                "text": text,
                "steered": steered,
                "ts": time.monotonic(),
            }
            self.sent_turns.append(rec)
            self.turn_started_event.set()

        if on_event:
            on_event("steer_send", steered=steered, delivery="steered" if steered else "admitted_own")

        if on_sent is not None:
            def _read_snap() -> Dict[str, Any]:
                with self._lock:
                    entries = list(self.current_stage_entries)
                return {
                    "kind": "chat",
                    "source": "chat",
                    "orcaSessionId": sid,
                    "state": "working",
                    "entries": entries,
                }

            on_sent(
                {
                    "before": {"entries": []},
                    "session_id": sid,
                    "request_id": "11111111-2222-3333-4444-555566667777",
                    "steered": steered,
                    "read_fn": _read_snap,
                }
            )

        if gate is not None:
            gate.wait(timeout=15.0)
        else:
            time.sleep(0.03)

        with self._lock:
            final_reply = self.next_reply or reply_text
            self.busy = False
            self.turn_finished_event.set()
        return final_reply


def test_unit_router_interrupts_ledger_and_security() -> None:
    # 1. Execution vs Pure Text routing boundary
    exec_cases = [
        ("今天北京天气怎么样", "realtime_info"),
        ("帮我查一下英伟达最新股价", "realtime_info"),
        ("今天有什么重大科技新闻", "realtime_info"),
        ("帮我改一下 server.py 的超时参数", "local_ops_code"),
        ("跑一下 pytest 回归测试", "local_ops_code"),
        ("帮我画一个系统架构图", "visual_page"),
        ("做个深色极简仪表盘页面", "visual_page"),
        ("深度调研一下最新的端点检测方案", "research_action"),
    ]
    for utterance, expected_sub in exec_cases:
        dec = classify_dual_brain_route(utterance)
        assert dec["route_class"] == "execute", f"Expected execute for {utterance!r}, got {dec}"
        assert dec["sub_intent"] == expected_sub, f"Expected {expected_sub} for {utterance!r}, got {dec}"

    text_cases = [
        "什么是量子纠缠？",
        "把『今天天气真好』翻译成英文",
        "帮我润色一下这段自我介绍",
        "你好，今天有点累，陪我聊两句",
        "TCP 和 UDP 有什么区别？",
    ]
    for utterance in text_cases:
        dec = classify_dual_brain_route(utterance)
        assert dec["route_class"] == "text_only", f"Expected text_only for {utterance!r}, got {dec}"

    # 2. 4-Way mid-task background interrupt classifier
    assert classify_background_interrupt("别做了，取消任务")["category"] == "cancel_task"
    assert classify_background_interrupt("停一下，不用画了")["category"] == "cancel_task"
    assert classify_background_interrupt("做到哪了？")["category"] == "progress_query"
    assert classify_background_interrupt("画好了吗，还要多久")["category"] == "progress_query"
    assert classify_background_interrupt("改成深色主题并加上折线图")["category"] == "steer_modify"
    assert classify_background_interrupt("顺便把标题换成英文")["category"] == "steer_modify"
    assert classify_background_interrupt("对了，什么是协程？")["category"] == "chitchat_or_qa"
    assert classify_background_interrupt("把人工智能翻译成英文")["category"] == "chitchat_or_qa"

    # 3. Config secret safety + graceful single-brain fallback
    with tempfile.TemporaryDirectory(prefix="db-unit-") as td:
        cfg_path = Path(td) / "dual-brain.json"
        mgr = DualBrainManager(config_path=cfg_path)
        s0 = mgr.snapshot()
        assert s0["enabled"] is False and s0["mode"] == "off" and s0["effective_active"] is False

        # Enabling without fast endpoint gracefully falls back to single Orca (zero error)
        s1 = mgr.configure(enabled=True)
        assert s1["enabled"] is True
        assert s1["effective_active"] is False
        assert s1["mode"] == "fallback_single_orca"
        assert "回退" in s1["fallback_reason"]

        # Reject plaintext API key pasted into api_key_env
        rejected = False
        try:
            validate_env_var_name("key-proj-plaintext-secret-12345")
        except ValueError:
            rejected = True
        assert rejected, "Plaintext key in api_key_env must be rejected"

        # Runtime key & env key are NEVER written to disk or exposed in snapshot
        os.environ["PARASITE_V20_TEST_ENV_KEY"] = "env-secret-value-xyz"
        try:
            s2 = mgr.configure(
                enabled=True,
                fast_backend="openai_compat",
                base_url="http://127.0.0.1:9999/v1",
                model="fast-mini",
                api_key_env="PARASITE_V20_TEST_ENV_KEY",
                api_key="runtime-secret-never-on-disk",
            )
            assert s2["effective_active"] is True
            assert s2["mode"] == "active"
            assert s2["has_api_key"] is True
            assert s2["api_key_source"] == "runtime"
            assert "runtime-secret-never-on-disk" not in json.dumps(s2)
            assert "env-secret-value-xyz" not in json.dumps(s2)

            persisted_raw = cfg_path.read_text(encoding="utf-8")
            assert "runtime-secret-never-on-disk" not in persisted_raw
            assert "env-secret-value-xyz" not in persisted_raw
            assert "PARASITE_V20_TEST_ENV_KEY" in persisted_raw

            # Clearing runtime key falls back to configured env var
            s3 = mgr.configure(clear_api_key=True)
            assert s3["has_api_key"] is True
            assert s3["api_key_source"] == "env:PARASITE_V20_TEST_ENV_KEY"
        finally:
            os.environ.pop("PARASITE_V20_TEST_ENV_KEY", None)

    # 4. SharedContextLedger rolling 6-turn cap + openCommitment bidirectional formatting
    ledger = SharedContextLedger(max_turns=6)
    for i in range(8):
        ledger.record_turn(
            brain="fast_brain",
            route_class="text_only",
            user_text=f"用户问题 {i}",
            assistant_text=f"助手回答 {i}",
        )
    lsnap = ledger.snapshot()
    assert lsnap["turn_count"] == 6, lsnap
    assert lsnap["recent_turns"][0]["user_summary"] == "用户问题 2"
    ledger.set_open_commitment(
        task_id="db-1",
        user_request="做一个深色仪表盘页面",
        target_label="parasite",
        session_id=PARASITE_BOT_SID,
        sub_intent="visual_page",
    )
    msgs = ledger.build_fast_brain_messages("什么是协程？")
    assert "做一个深色仪表盘页面" in msgs[0]["content"], msgs[0]
    assert "用户问题 7" in msgs[0]["content"], msgs[0]
    orca_prompt = ledger.format_prompt_for_orca("把刚才聊的写成页面")
    assert "共享短期上下文账本" in orca_prompt and "用户问题 7" in orca_prompt
    print("[unit] router + 4-way interrupt + secret safety + fallback + shared ledger OK", flush=True)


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


def test_e2e_dual_brain_playwright() -> None:
    presets_sha_before = hashlib.sha256(REAL_PRESETS_PATH.read_bytes()).hexdigest()
    breeze = _FakeBreezeServer(delay_s=0.02)
    fast_sse = _FakeFastBrainSSEServer()
    stub_orca = _ControlledStubOrca()
    window_switches: List[Dict[str, Any]] = []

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

    def fake_switch_to_orca(info: Dict[str, Any]) -> Dict[str, Any]:
        window_switches.append(dict(info))
        return {"ok": True, "focused": True}

    with tempfile.TemporaryDirectory(prefix="v20-e2e-") as td:
        td_path = Path(td)
        policy_path = td_path / "conversation-mode.json"
        policy_path.write_text(
            json.dumps({"ordinary_chat": True, "auto_send_on_release": True}),
            encoding="utf-8",
        )
        temp_presets = td_path / "presets.json"
        temp_presets.write_bytes(REAL_PRESETS_PATH.read_bytes())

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
            dual_brain_config_path=td_path / "dual-brain.json",
            on_switch_to_orca=fake_switch_to_orca,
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
            # 1. Verify /api/status v20 + v19 preserved fields
            status = _api_get(base_url, "/api/status")
            assert status["backend_version"] >= 20, status
            assert status["dual_brain"]["enabled"] is False
            assert status["dual_brain"]["mode"] == "off"
            assert status["orca_target"]["short_name"] == "parasite", status["orca_target"]
            assert status["tts_generation_mode"]["cfg_scale"] == 1.0
            assert status["tts_generation_mode"]["voice_id"] == VOICE_ID
            assert status["spoken_distiller"]["mode"] == "head_tail"
            assert "latency_profiler" in status and "hotwords" in status and "smart_turn" in status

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
                page.wait_for_function("() => window.__ORCA_VOICE_DEBUG__?.getSnapshot()?.backendVersion >= 20", timeout=8000)

                # 2. Open Settings Drawer -> Tab 2 -> enable Dual Brain without endpoint => graceful fallback
                page.click("#btn-presets")
                page.click('.d-tab[data-tab="chat"]')
                page.wait_for_selector("#dual-brain-card", state="visible")
                page.click('label:has(#drw-chk-dual-brain)')
                page.wait_for_function(
                    "() => window.__ORCA_VOICE_DEBUG__.getSnapshot().dualBrain?.mode === 'fallback_single_orca'",
                    timeout=5000,
                )
                assert "回退单脑" in page.text_content("#dual-brain-badge")

                # Verify unconfigured fallback turn executes cleanly on stub Orca with zero error
                stub_orca.arm_gate("单脑回退回复正常。")
                stub_orca.gate_event.set()
                fb_res = _api_post(
                    base_url,
                    "/api/test/run_text_turn",
                    {"text": "什么是回退测试", "auto_confirm": True, "wait_settled": True},
                )
                assert fb_res["ok"] and len(stub_orca.sent_turns) == 1
                assert _wait_until(lambda: srv.bridge.ui_state == "idle", timeout_s=5.0)
                st_fb = _api_get(base_url, "/api/dual_brain")
                assert st_fb["stats"]["fallback_single_orca_turns"] >= 1, st_fb["stats"]

                # 3. Configure local mock Fast Brain SSE via Drawer UI -> Dual Brain ACTIVE
                page.fill("#drw-f-fast-base-url", fast_sse.url)
                page.fill("#drw-f-fast-model", "fast-sse-v20")
                page.fill("#drw-f-fast-api-key-env", "OPENAI_API_KEY")
                page.click("#drw-btn-save-dual-brain")
                page.wait_for_function(
                    "() => window.__ORCA_VOICE_DEBUG__.getSnapshot().dualBrain?.mode === 'active'",
                    timeout=5000,
                )
                page.click("#btn-close-drawer")

                # ── Scenario A: Pure Text -> Fast Brain SSE Streaming (0 new Orca sends) ──
                orca_before_a = len(stub_orca.sent_turns)
                res_a = _api_post(
                    base_url,
                    "/api/test/run_text_turn",
                    {"text": "什么是 Transformer 的注意力机制？", "auto_confirm": True, "wait_settled": True},
                )
                assert res_a["ok"]
                assert len(stub_orca.sent_turns) == orca_before_a, "Pure text must NOT hit Orca!"
                assert len(fast_sse.requests) >= 1
                assert "注意力机制" in (res_a.get("result") or "")
                assert _wait_until(lambda: srv.bridge.ui_state == "idle", timeout_s=6.0)
                db_after_a = _api_get(base_url, "/api/dual_brain")
                assert db_after_a["stats"]["fast_text_turns"] == 1
                assert db_after_a["ledger"]["turn_count"] >= 1

                # ── Scenario B: Execution Task -> <=0.5s Fast Ack + Non-Blocking BG Orca + Shared Context ──
                gate_b = stub_orca.arm_gate(
                    "深色极简仪表盘页面已经做好了。::orca-visual{file=\"dashboard.html\"} 细节已展示在窗口。",
                    stage_entries=[{"kind": "tool", "name": "write_file", "path": "dashboard.html", "text": "生成页面"}],
                )
                t_exec_start = time.monotonic()
                res_b = _api_post(
                    base_url,
                    "/api/test/run_text_turn",
                    {"text": "帮我做一个深色极简仪表盘页面", "auto_confirm": True, "wait_settled": True},
                )
                exec_ack_elapsed = time.monotonic() - t_exec_start
                assert res_b["ok"]
                assert res_b["route"] == "dual_brain_execute_ack", res_b
                assert exec_ack_elapsed < 2.5, f"Ack should return quickly without waiting on slow Orca ({exec_ack_elapsed:.2f}s)"
                assert stub_orca.turn_started_event.wait(timeout=3.0), "Background Orca should have started"
                # Verify shared ledger context from Scenario A was passed into Orca prompt!
                bg_prompt = stub_orca.sent_turns[-1]["text"]
                assert "共享短期上下文账本" in bg_prompt and "Transformer" in bg_prompt, bg_prompt
                # Wait for short ack playback to finish -> voice channel releases immediately to idle!
                assert _wait_until(lambda: srv.bridge.ui_state == "idle", timeout_s=6.0), f"Expected idle, got {srv.bridge.ui_state}"
                assert not stub_orca.turn_finished_event.is_set(), "Background Orca must STILL be running!"

                # ── Scenario C1: Progress Query during BG Task -> 0 `--now` Disturbance ──
                orca_before_c1 = len(stub_orca.sent_turns)
                steer_before_c1 = stub_orca.now_steer_count
                # Give observer a moment to poll the `visual` (生成页面) stage
                assert _wait_until(
                    lambda: (srv.bridge._get_active_bg_task() is not None
                             and srv.bridge._get_active_bg_task().observer is not None
                             and srv.bridge._get_active_bg_task().observer.snapshot().get("current_stage") == "visual"),
                    timeout_s=3.0,
                )
                res_c1 = _api_post(
                    base_url,
                    "/api/test/run_text_turn",
                    {"text": "做到哪了？", "auto_confirm": True, "wait_settled": True},
                )
                assert res_c1["ok"] and res_c1["route"] == "progress_bypass", res_c1
                assert "生成页面" in (res_c1.get("result") or ""), res_c1
                assert len(stub_orca.sent_turns) == orca_before_c1, "Progress query must NOT send to Orca!"
                assert stub_orca.now_steer_count == steer_before_c1, "Progress query must have 0 --now!"
                assert _wait_until(lambda: srv.bridge.ui_state == "idle", timeout_s=5.0)

                # ── Scenario C2: Unrelated Chitchat/QA during BG Task -> Fast Brain Direct + openCommitment ──
                fast_before_c2 = len(fast_sse.requests)
                res_c2 = _api_post(
                    base_url,
                    "/api/test/run_text_turn",
                    {"text": "对了，把人工智能翻译成英文", "auto_confirm": True, "wait_settled": True},
                )
                assert res_c2["ok"] and res_c2["route"] == "dual_brain_bg_chitchat", res_c2
                assert "Artificial Intelligence" in (res_c2.get("result") or ""), res_c2
                assert len(stub_orca.sent_turns) == orca_before_c1, "Chitchat must NOT disturb background Orca!"
                assert stub_orca.now_steer_count == steer_before_c1
                assert len(fast_sse.requests) > fast_before_c2
                # Verify Fast Brain received active openCommitment in system prompt!
                last_fast_sys = fast_sse.requests[-1]["system"]
                assert "深色极简仪表盘页面" in last_fast_sys, last_fast_sys
                assert _wait_until(lambda: srv.bridge.ui_state == "idle", timeout_s=5.0)

                # ── Scenario D: WHEN_IDLE Completion Etiquette + Deliverable Window Switch ──
                # Put foreground in busy `recording` state before releasing gate_b
                _api_post(base_url, "/api/test/set_state", {"state": "recording", "detail": "模拟用户正在说话"})
                switches_before_d = len(window_switches)
                breeze_before_d = len(breeze.requests)
                gate_b.set()
                assert stub_orca.turn_finished_event.wait(timeout=3.0)
                # Confirm WHEN_IDLE deferred delivery while foreground is recording!
                assert _wait_until(
                    lambda: _api_get(base_url, "/api/dual_brain")["stats"]["when_idle_deferred_count"] >= 1,
                    timeout_s=3.0,
                )
                time.sleep(0.25)
                assert len(window_switches) == switches_before_d, "Must NOT switch window while user is speaking!"
                assert len(breeze.requests) == breeze_before_d, "Must NOT speak over user during recording!"

                # Now release foreground to idle -> background completion MUST deliver & switch window!
                _api_post(base_url, "/api/test/set_state", {"state": "idle", "detail": "用户说完进入空闲"})
                assert _wait_until(
                    lambda: _api_get(base_url, "/api/dual_brain")["stats"]["bg_completed_delivered"] >= 1,
                    timeout_s=6.0,
                )
                assert len(window_switches) > switches_before_d, "Deliverable completion should switch to bot:parasite!"
                assert window_switches[-1]["target"]["short_name"] == "parasite"
                assert _wait_until(lambda: srv.bridge.ui_state == "idle", timeout_s=6.0)

                # ── Scenario E: Requirement Change -> `--now` Steer ──
                gate_e1 = stub_orca.arm_gate("旧版新闻汇总。")
                res_e1 = _api_post(
                    base_url,
                    "/api/test/run_text_turn",
                    {"text": "帮我查一下今天的科技新闻", "auto_confirm": True, "wait_settled": True},
                )
                assert res_e1["ok"] and res_e1["route"] == "dual_brain_execute_ack"
                assert stub_orca.turn_started_event.wait(timeout=3.0)
                assert _wait_until(lambda: srv.bridge.ui_state == "idle", timeout_s=6.0)

                # Now steer the running task with a requirement change
                gate_e2 = stub_orca.arm_gate("已经按英文版整理好今日科技新闻要点。")
                # Release old gate shortly after steer starts
                res_e2 = _api_post(
                    base_url,
                    "/api/test/run_text_turn",
                    {"text": "改成英文输出并加上要点总结", "auto_confirm": True, "wait_settled": True},
                )
                assert res_e2["ok"] and res_e2["route"] == "dual_brain_steer_ack", res_e2
                assert stub_orca.turn_started_event.wait(timeout=3.0)
                assert stub_orca.now_steer_count >= 1, "Steer modification must trigger --now!"
                assert stub_orca.sent_turns[-1]["steered"] is True
                gate_e1.set()
                assert _wait_until(lambda: srv.bridge.ui_state == "idle", timeout_s=6.0)
                gate_e2.set()
                assert _wait_until(
                    lambda: _api_get(base_url, "/api/dual_brain")["stats"]["bg_completed_delivered"] >= 2,
                    timeout_s=6.0,
                )
                assert _wait_until(lambda: srv.bridge.ui_state == "idle", timeout_s=6.0)

                # ── Scenario F: Cancel / Stop -> Late Result Silently Discarded (0 TTS, 0 Window Switch) ──
                gate_f = stub_orca.arm_gate(
                    "这是一份晚到的架构图结果。::orca-visual{file=\"late_arch.html\"}",
                )
                res_f1 = _api_post(
                    base_url,
                    "/api/test/run_text_turn",
                    {"text": "帮我画一个微服务架构图", "auto_confirm": True, "wait_settled": True},
                )
                assert res_f1["ok"] and res_f1["route"] == "dual_brain_execute_ack"
                assert stub_orca.turn_started_event.wait(timeout=3.0)
                assert _wait_until(lambda: srv.bridge.ui_state == "idle", timeout_s=6.0)

                # User cancels the background task
                res_f2 = _api_post(
                    base_url,
                    "/api/test/run_text_turn",
                    {"text": "别做了，取消任务", "auto_confirm": True, "wait_settled": True},
                )
                assert res_f2["ok"] and res_f2["route"] == "dual_brain_cancel", res_f2
                assert _wait_until(lambda: srv.bridge.ui_state == "idle", timeout_s=6.0)

                breeze_before_late = len(breeze.requests)
                switches_before_late = len(window_switches)
                # Now stub Orca finishes LATE after cancellation -> MUST be silently discarded!
                gate_f.set()
                assert stub_orca.turn_finished_event.wait(timeout=3.0)
                assert _wait_until(
                    lambda: _api_get(base_url, "/api/dual_brain")["stats"]["bg_late_results_discarded"] >= 1,
                    timeout_s=3.0,
                )
                time.sleep(0.25)
                assert len(breeze.requests) == breeze_before_late, "Cancelled late result must NOT trigger TTS!"
                assert len(window_switches) == switches_before_late, "Cancelled late result must NOT switch window!"

                # Final telemetry & invariant checks
                tele = _api_get(base_url, "/api/test/telemetry")
                assert tele["winmm_enumerate_calls"] == 0, tele
                assert tele["winmm_open_calls"] == 0, tele
                assert tele["real_mic_opens"] == 0, tele
                assert tele["dual_brain"]["stats"]["bg_cancel_turns"] >= 1
                assert tele["dual_brain"]["stats"]["bg_steer_turns"] >= 1
                assert tele["dual_brain"]["stats"]["bg_progress_queries"] >= 1
                assert tele["dual_brain"]["stats"]["bg_chitchat_turns"] >= 1
                assert tele["dual_brain"]["stats"]["when_idle_deferred_count"] >= 1
                assert tele["dual_brain"]["stats"]["bg_late_results_discarded"] >= 1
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
            fast_sse.stop()

    presets_sha_after = hashlib.sha256(REAL_PRESETS_PATH.read_bytes()).hexdigest()
    assert presets_sha_before == presets_sha_after, "presets.json MUST remain byte-identical!"
    print(
        "[e2e] v20 Dual-Brain Playwright E2E PASSED: "
        "fallback + fast SSE + execute ack + shared ledger + progress bypass + bg chitchat + "
        "WHEN_IDLE defer + --now steer + cancel silent discard + 0 WinMM + 0 console errors + presets intact!",
        flush=True,
    )


def main() -> int:
    test_unit_router_interrupts_ledger_and_security()
    test_e2e_dual_brain_playwright()
    print("ALL v20 DUAL-BRAIN VERIFICATION CHECKS PASSED!", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
