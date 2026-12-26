"""Isolated unit & Playwright regression tests for v16 (backend_version=16):
1. Silent Startup Warmup (zero first-utterance cold start):
   - Qwen3OfflineASR runs ~0.45s dummy-audio inference in background without blocking window startup,
     exposing `asr_warmed_up=True` and `asr_warmup_ms` on `/api/status` (and never emitting dummy text).
   - OrcaTargetManager runs non-blocking background prefetch on startup, caching `session_id`,
     `worktree_selector`, and `focus_strategy` for `bot:parasite`; first utterance sends straight
     from cache with ZERO extra discovery CLI calls.
   - ThinkingFillerManager persists 4 clips per `voice_id` on disk: restart loads directly from disk
     with ZERO Breeze HTTP requests; switching to a new uncached voice warms only while idle and
     IMMEDIATELY yields/aborts if the user starts recording or sends a formal turn.
2. Precise Replying Target Bot/Session Focus & Refined Auto-Switch:
   - `build_orca_focus_plan` & `focus_orca_target` route Bot targets to official
     `orca bot chats open <session_id> --bot <name> --focus`, Git worktree sessions to
     `orca worktree activate --worktree <selector>`, and non-bot `folder:` sessions to
     `orca window focus main` with explicit CLI limitation metadata.
   - Auto-switch triggers for code blocks, `::orca-visual`, tables, file/path artifacts, AND long
     plain-text replies distilled/truncated by the spoken distiller; pure short spoken Q&A NEVER
     switches; F8 or continuous voice onset immediately restores parasite to foreground.
3. Strict Isolation:
   - NEVER contacts real Breeze, real Orca CLI, real `bot:parasite`, or real `agent 开发`.
   - Asserts 0 WinMM calls, 0 real mic opens, 0 console/page errors, `presets.json` SHA-256 unchanged.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional, Tuple
import urllib.request

import numpy as np

sys.dont_write_bytecode = True

from playwright.sync_api import sync_playwright

_TESTS_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _TESTS_DIR.parent
for _p in (str(_REPO_ROOT), str(_TESTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from agent_command_policy import (
    LONG_REPLY_SPOKEN_HINT,
    TAIL_BRIDGE_SPOKEN_HINT,
    detect_deliverable_artifact,
    sanitize_for_speech_with_meta,
    should_switch_to_orca_window,
)
from frameless_host import focus_orca_target
from orca_targets import (
    DEFAULT_BOT_NAME,
    ISOLATED_TARGET_ID,
    OrcaTargetManager,
    PRIMARY_BOT_NAME,
    build_orca_focus_plan,
)
from qwen3_asr import Qwen3OfflineASR, TARGET_SAMPLE_RATE
from relay_bridge import proto_relay
from server import CompanionServer, _make_sine_pcm
from thinking_filler import ThinkingFillerManager

PROJECT_DIR = Path(__file__).resolve().parent.parent
REAL_PRESETS_PATH = PROJECT_DIR / "presets.json"
VOICE_CACHED = "v16_cached_voice"
VOICE_NEW = "v16_new_voice"
PARASITE_BOT_SID = "16161616-1111-2222-3333-444444444444"
PARASITE_BOT_WT = "folder:parasite-v16-wt"
AGENT_DEV_SID = "11110000-2222-4333-8444-555566667777"
AGENT_DEV_WT = "folder:00001111-2222-4333-8444-555566667777"
GIT_WS_SID = "26262626-1111-2222-3333-555555555555"
GIT_WS_WT = "repo-abc::C:\\workspace\\demo"


def _http_json(base_url: str, path: str, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        f"{base_url}{path}",
        data=data,
        headers={"Content-Type": "application/json"} if data is not None else {},
        method="POST" if data is not None else "GET",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=12) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _make_silence_pcm16(duration_ms: int, rate: int = 16000) -> bytes:
    n = max(1, int(rate * duration_ms / 1000.0))
    return b"\x00\x00" * n


class _ControlledBreezeServer:
    """In-process loopback Breeze mock tracking exact request counts, voice_ids, and yielding."""

    def __init__(
        self,
        voices: Tuple[str, ...] = (VOICE_CACHED, VOICE_NEW),
        *,
        slow_voice: Optional[str] = None,
        slow_chunk_delay_s: float = 0.08,
        slow_chunks: int = 18,
    ):
        self.voices = list(voices)
        self.slow_voice = slow_voice
        self.slow_chunk_delay_s = float(slow_chunk_delay_s)
        self.slow_chunks = int(slow_chunks)
        self.lock = threading.Lock()
        self.voice_list_calls = 0
        self.speech_calls: List[Dict[str, Any]] = []
        self.speech_texts: List[str] = []
        self.slow_started = threading.Event()
        self.slow_aborted = threading.Event()
        self._pcm_chunk = _make_sine_pcm(235.0, 90, 24000, 0.25)
        self._pcm_full = _make_sine_pcm(240.0, 260, 24000, 0.25)
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                if self.path == "/health":
                    raw = json.dumps({"status": "ok", "sample_rate": 24000, "ws_port": 0}).encode("utf-8")
                elif self.path == "/v1/voices":
                    with parent.lock:
                        parent.voice_list_calls += 1
                    raw = json.dumps(
                        [{"id": v, "saved": True, "seconds": 8.0} for v in parent.voices]
                    ).encode("utf-8")
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(length).decode("utf-8", "replace") if length > 0 else ""

                def _field(name: str) -> str:
                    marker = f'name="{name}"\r\n\r\n'
                    if marker in raw:
                        return raw.split(marker, 1)[1].split("\r\n--", 1)[0].strip()
                    return ""

                vid = _field("voice_id")
                txt = _field("text")
                max_new_tokens = _field("max_new_tokens")
                is_filler_like = max_new_tokens == "180"
                with parent.lock:
                    parent.speech_calls.append({"voice_id": vid, "input": txt, "is_filler_like": is_filler_like})
                    parent.speech_texts.append(txt)

                if parent.slow_voice and vid == parent.slow_voice and is_filler_like:
                    self.send_response(200)
                    self.send_header("Content-Type", "audio/pcm")
                    self.send_header("X-Sample-Format", "s16le")
                    self.send_header("X-Sample-Rate", "24000")
                    self.end_headers()
                    parent.slow_started.set()
                    try:
                        for _ in range(parent.slow_chunks):
                            self.wfile.write(parent._pcm_chunk)
                            self.wfile.flush()
                            time.sleep(parent.slow_chunk_delay_s)
                    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                        parent.slow_aborted.set()
                    return

                self.send_response(200)
                self.send_header("Content-Type", "audio/pcm")
                self.send_header("X-Sample-Format", "s16le")
                self.send_header("X-Sample-Rate", "24000")
                self.send_header("Content-Length", str(len(parent._pcm_full)))
                self.end_headers()
                try:
                    self.wfile.write(parent._pcm_full)
                except OSError:
                    pass

        self._srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self._srv.server_address[1]}"
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        try:
            self._srv.shutdown()
            self._srv.server_close()
        except Exception:
            pass


class _StubDiscoveryCli:
    """In-memory mock Orca CLI for background target discovery with optional artificial delay."""

    def __init__(self, *, delay_s: float = 0.0):
        self.delay_s = float(delay_s)
        self.calls: List[List[str]] = []
        self._lock = threading.Lock()

    def __call__(self, args: List[str], timeout: float = 10.0) -> Dict[str, Any]:
        with self._lock:
            self.calls.append(list(args))
        if self.delay_s > 0:
            time.sleep(self.delay_s)
        if args[:2] == ["bot", "list"]:
            return {
                "bots": [
                    {"id": "b-dev", "name": DEFAULT_BOT_NAME, "agent": "antigravity", "paused": False},
                    {"id": "b-para", "name": PRIMARY_BOT_NAME, "agent": "antigravity", "paused": False},
                ]
            }
        if args[:2] == ["agent", "list"]:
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
                        "title": "Home",
                        "updatedAt": 2000,
                    },
                    {
                        "orcaSessionId": AGENT_DEV_SID,
                        "kind": "chat",
                        "agent": "antigravity",
                        "state": "done",
                        "worktreeId": AGENT_DEV_WT,
                        "workspace": DEFAULT_BOT_NAME,
                        "hostId": "local",
                        "title": "Home",
                        "updatedAt": 1500,
                    },
                    {
                        "orcaSessionId": GIT_WS_SID,
                        "kind": "chat",
                        "agent": "codex",
                        "state": "done",
                        "worktreeId": GIT_WS_WT,
                        "workspace": "demo",
                        "hostId": "local",
                        "title": "Git Workspace",
                        "updatedAt": 1200,
                    },
                ]
            }
        if args[:2] == ["bot", "chats"]:
            bot = args[args.index("--bot") + 1] if "--bot" in args else ""
            if bot == PRIMARY_BOT_NAME:
                return {
                    "bot": PRIMARY_BOT_NAME,
                    "chats": [{"id": PARASITE_BOT_SID, "title": "Home", "home": True, "closed": False, "lastActivityAt": 2000}],
                }
            if bot == DEFAULT_BOT_NAME:
                return {
                    "bot": DEFAULT_BOT_NAME,
                    "chats": [{"id": AGENT_DEV_SID, "title": "Home", "home": True, "closed": False, "lastActivityAt": 1500}],
                }
        return {}


class _StubCommandOrca:
    """In-memory Orca bridge stub verifying cached session_id/worktree_id without real CLI."""

    def __init__(self, reply_map: Dict[str, str]):
        self.chat_id = proto_relay.CHAT
        self.worktree_id = proto_relay.WORKTREE
        self.auto_rotate = False
        self.reply_map = dict(reply_map)
        self.sent: List[Tuple[str, str, str]] = []

    def call(self, args: List[str], spawn, event, name: str, timeout: int = 30, ok_codes=(0,)):
        if args[:2] == ["agent", "show"]:
            sid = args[2].replace("orca_session_id:", "")
            wt = PARASITE_BOT_WT if sid == PARASITE_BOT_SID else (GIT_WS_WT if sid == GIT_WS_SID else AGENT_DEV_WT)
            return {
                "orcaSessionId": sid,
                "kind": "chat",
                "places": [{"orcaSessionId": sid, "kind": "chat", "hostId": "local", "worktreeId": wt, "state": "done"}],
            }
        if args[:2] == ["agent", "read"]:
            sid = args[2].replace("orca_session_id:", "")
            return {"orcaSessionId": sid, "kind": "chat", "source": "chat", "state": "done", "entries": []}
        return {}

    def command_turn(
        self,
        text: str,
        spawn,
        event,
        *,
        session_id: str,
        worktree_id: str = "",
        target_label: str = "",
        before_send=lambda: None,
        alive=lambda: True,
        steer_if_busy: bool = True,
        **kwargs,
    ) -> str:
        before_send()
        self.sent.append((session_id, worktree_id, text))
        return self.reply_map.get(text, "好的，已收到。")

    def question(self, text, spawn, event, before_send=lambda: None):
        before_send()
        return self.reply_map.get(text, "好的。")


def test_unit_asr_dummy_warmup() -> None:
    """Verify Qwen3OfflineASR.warmup_inference runs ~0.45s silent audio once and sets warmed_up/warmup_ms."""
    asr = Qwen3OfflineASR()
    decoded_lengths: List[int] = []

    class _FakeStream:
        def __init__(self):
            self.samples_len = 0
            self.result = type("R", (), {"text": "dummy-noise-must-be-discarded"})()

        def accept_waveform(self, sr: int, samples: np.ndarray) -> None:
            assert sr == TARGET_SAMPLE_RATE
            self.samples_len = int(len(samples))

    class _FakeRecognizer:
        def create_stream(self):
            return _FakeStream()

        def decode_stream(self, stream):
            decoded_lengths.append(stream.samples_len)
            time.sleep(0.015)

    asr._recognizer = _FakeRecognizer()
    asr._vad_attempted = True
    asr._vad = None

    assert asr.warmed_up is False and asr.warmup_ms is None
    ms = asr.warmup_inference(duration_s=0.45)
    assert asr.warmed_up is True
    assert asr.warmup_ms == ms and ms >= 10.0, (ms, asr.warmup_ms)
    assert decoded_lengths == [int(TARGET_SAMPLE_RATE * 0.45)], decoded_lengths

    # Second call is idempotent (no duplicate dummy decode)
    ms2 = asr.warmup_inference(duration_s=0.45)
    assert ms2 == ms and len(decoded_lengths) == 1

    print(f"Unit test passed: Qwen3OfflineASR dummy warmup ({decoded_lengths[0]} samples, {ms}ms, idempotent).")


def test_unit_target_prefetch_and_focus_plan() -> None:
    """Verify non-blocking background prefetch + official focus plans for bot, git worktree, and folder."""
    cli = _StubDiscoveryCli(delay_s=0.04)
    done_snaps: List[Dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="parasite-v16-prefetch-") as td:
        cfg = Path(td) / "orca-target.json"
        t0 = time.perf_counter()
        mgr = OrcaTargetManager(
            get_isolated_info=lambda: {"chat_id": proto_relay.CHAT, "worktree_id": proto_relay.WORKTREE},
            config_path=cfg,
            cli_runner=cli,
            auto_discover=True,
            async_prefetch=True,
            on_prefetched=lambda s: done_snaps.append(s),
        )
        init_ms = (time.perf_counter() - t0) * 1000.0
        # Non-blocking: __init__ returns immediately while background prefetch runs
        assert init_ms < 80.0, f"Background prefetch blocked __init__: {init_ms:.1f}ms"
        assert mgr.wait_prefetch(timeout=5.0) is True
        snap = mgr.snapshot()
        assert snap["orca_targets_prefetched"] is True
        assert snap["orca_targets_prefetch_in_progress"] is False
        assert snap["orca_targets_prefetch_ms"] is not None and snap["orca_targets_prefetch_ms"] > 0
        assert snap["orca_target_cache_ready"] is True
        assert snap["orca_target"]["id"] == f"bot:{PRIMARY_BOT_NAME}"
        assert snap["orca_target"]["session_id"] == PARASITE_BOT_SID
        assert snap["orca_target"]["worktree_id"] == PARASITE_BOT_WT
        assert snap["orca_target"]["worktree_selector"] == PARASITE_BOT_WT
        assert snap["orca_target"]["focus_strategy"] == "bot_chat_open"
        assert len(done_snaps) == 1

        # Verify focus plans & focus_orca_target CLI args (mocked, zero real Orca calls)
        focus_calls: List[List[str]] = []

        def _mock_focus_runner(args: List[str], timeout: float = 4.0) -> Dict[str, Any]:
            focus_calls.append(list(args))
            return {"focused": True, "args": list(args)}

        # 1. Bot target -> `orca bot chats open <sid> --bot parasite --focus`
        bot_plan = build_orca_focus_plan(snap["orca_target"])
        assert bot_plan["strategy"] == "bot_chat_open", bot_plan
        assert bot_plan["cli_args"] == ["bot", "chats", "open", PARASITE_BOT_SID, "--bot", PRIMARY_BOT_NAME, "--focus"]
        res_bot = focus_orca_target({"target": snap["orca_target"], "focus_plan": bot_plan}, cli_runner=_mock_focus_runner)
        assert res_bot["focused"] is True and res_bot["strategy"] == "bot_chat_open"
        assert focus_calls[-1] == ["bot", "chats", "open", PARASITE_BOT_SID, "--bot", PRIMARY_BOT_NAME, "--focus"]

        # 2. Git worktree session -> `orca worktree activate --worktree id:<repo>::<path>`
        git_target = next(t for t in snap["orca_targets"] if t["id"] == f"session:{GIT_WS_SID}")
        assert git_target["worktree_selector"] == f"id:{GIT_WS_WT}"
        assert git_target["focus_strategy"] == "worktree_activate"
        git_plan = build_orca_focus_plan(git_target)
        assert git_plan["cli_args"] == ["worktree", "activate", "--worktree", f"id:{GIT_WS_WT}"]
        res_git = focus_orca_target({"target": git_target, "focus_plan": git_plan}, cli_runner=_mock_focus_runner)
        assert res_git["focused"] is True and res_git["strategy"] == "worktree_activate"
        assert focus_calls[-1] == ["worktree", "activate", "--worktree", f"id:{GIT_WS_WT}"]

        # 3. Non-bot folder workspace -> `window_focus_only` with honest limitation
        folder_session = {
            "id": "session:33333333-1111-2222-3333-444444444444",
            "kind": "session",
            "bot_name": "",
            "session_id": "33333333-1111-2222-3333-444444444444",
            "worktree_id": "folder:non-bot-folder",
            "workspace": "scratch",
        }
        folder_plan = build_orca_focus_plan(folder_session)
        assert folder_plan["strategy"] == "window_focus_only"
        assert folder_plan["limitation"] == "folder_worktree_activate_unsupported_by_cli"
        assert folder_plan["cli_args"] == ["window", "focus", "main"]

    print("Unit test passed: non-blocking target prefetch + official CLI focus plans (bot / git worktree / folder).")


def test_unit_filler_disk_reuse_and_user_priority_yield() -> None:
    """Verify:
    1) Persisted 4 filler clips reload straight from disk on restart with ZERO Breeze HTTP calls.
    2) Switching to a new uncached voice warms in background, but immediately yields/aborts when
       a user recording / formal request begins (never competes for single-slot Breeze).
    """
    breeze = _ControlledBreezeServer(
        voices=(VOICE_CACHED, VOICE_NEW),
        slow_voice=VOICE_NEW,
        slow_chunk_delay_s=0.06,
        slow_chunks=25,
    )
    try:
        with tempfile.TemporaryDirectory(prefix="parasite-v16-filler-") as td:
            cache_dir = Path(td) / "filler-cache"
            cfg_path = Path(td) / "thinking-filler.json"

            # Seed 4 clips to disk for VOICE_CACHED (simulating previous session)
            seeder = ThinkingFillerManager(
                breeze_base_url=breeze.base_url,
                cache_dir=cache_dir,
                config_path=cfg_path,
                allow_breeze_warm=False,
            )
            pcms = [_make_sine_pcm(210.0 + i * 20, 420, 24000, 0.25) for i in range(4)]
            seeder.seed_cached_pcm(VOICE_CACHED, pcms)
            seeder.shutdown()

            # Restart with allow_breeze_warm=True pointing at mock Breeze -> MUST read disk, 0 Breeze calls!
            idle_flag = {"idle": True}
            active_preset = {"voice_id": VOICE_CACHED, "id": "p-cached", "name": "Cached"}
            mgr = ThinkingFillerManager(
                breeze_base_url=breeze.base_url,
                cache_dir=cache_dir,
                config_path=cfg_path,
                allow_breeze_warm=True,
                is_idle_fn=lambda: idle_flag["idle"],
                get_active_preset_fn=lambda: dict(active_preset),
            )
            try:
                mgr.schedule_warm(active_preset)
                time.sleep(0.85)
                snap_cached = mgr.snapshot()
                assert snap_cached["fully_cached"] is True and snap_cached["cached_count"] == 4, snap_cached
                assert snap_cached["state"] == "ready", snap_cached
                assert snap_cached["disk_loaded_count"] == 4, snap_cached
                assert snap_cached["breeze_warm_requests"] == 0, snap_cached
                with breeze.lock:
                    assert breeze.voice_list_calls == 0, breeze.voice_list_calls
                    assert len(breeze.speech_calls) == 0, breeze.speech_calls

                # Now switch to a brand-new uncached voice_id -> background warm starts
                active_preset["voice_id"] = VOICE_NEW
                mgr.schedule_warm(active_preset)
                assert breeze.slow_started.wait(timeout=4.0), "Background warmer did not start for new voice"

                # User starts recording / formal request -> immediately preempt & yield Breeze!
                idle_flag["idle"] = False
                t_cancel = time.perf_counter()
                was_active = mgr.cancel_warm(reason="preempted_by_user", wait_timeout=2.0)
                yield_ms = (time.perf_counter() - t_cancel) * 1000.0
                assert was_active is True, "Expected active background warm to be preempted"
                assert yield_ms < 1200.0, f"Yield took too long: {yield_ms:.1f}ms"
                snap_yielded = mgr.snapshot()
                assert snap_yielded["warming"] is False, snap_yielded
                assert snap_yielded["breeze_warm_yields"] >= 1, snap_yielded
                # Wait briefly to verify warmer stays yielded while user is busy (no new Breeze requests)
                with breeze.lock:
                    calls_at_yield = len(breeze.speech_calls)
                time.sleep(0.35)
                with breeze.lock:
                    assert len(breeze.speech_calls) == calls_at_yield, "Warmer must stay yielded while user is active"
            finally:
                mgr.shutdown()
    finally:
        breeze.close()

    print("Unit test passed: ThinkingFiller disk persistence (0 Breeze calls on restart) & instant user-priority yield.")


def test_unit_refined_switch_conditions() -> None:
    """Verify refined v16 auto-switch conditions:
    - Pure short spoken Q&A -> NO switch
    - Long plain-text reply distilled/truncated (> 180 chars, no code/visual/table/files) -> SWITCH
    - Code / ::orca-visual / table / file artifacts -> SWITCH
    """
    short_qa = "今天北京晴转多云，最高气温 12 度，微风很舒服。"
    d_short = detect_deliverable_artifact(short_qa)
    s_short = sanitize_for_speech_with_meta(short_qa, deliverable=d_short)
    dec_short = should_switch_to_orca_window(d_short, s_short)
    assert dec_short["should_switch"] is False, (d_short, s_short, dec_short)

    # Plain-text >260-char reply with ZERO code/visual/table/file/headings/bullets -> distilled & truncated!
    long_plain = (
        "哈哈，这目标涨得比通胀还快呀！不过说真的，一百万和一千万完全是两套玩法："
        "一百万靠个人狠抓高客单价、单打独斗还能硬拼出来，但一千万几乎必须靠系统或者股权了，"
        "要么做出一个能规模化复购的产品让代码、流量或团队替你赚钱，要么押中一个高成长赛道靠股权和资本放大身家。"
        "很多人在这个跨度上最容易踩的坑，就是拿着做一百万的体力活思路硬往一千万冲，结果时间全耗在琐碎交付里，既没沉淀出标准化资产，也没腾出手去搭建能自动复利的增长杠杆。"
        "反正千里之行始于第一个十万，要不咱先从你现在最拿手的一张牌聊起，看看怎么把第一步稳稳跑通，再把节奏一步步拉起来，顺便把关键里程碑和现金流拆清楚？"
    )
    assert 261 <= len(long_plain) < 360
    d_long = detect_deliverable_artifact(long_plain)
    s_long = sanitize_for_speech_with_meta(long_plain, deliverable=d_long)
    assert s_long["distilled"] is True and s_long["truncated"] is True, s_long
    assert (LONG_REPLY_SPOKEN_HINT in s_long["spoken"] or TAIL_BRIDGE_SPOKEN_HINT in s_long["spoken"]), s_long
    assert "现金流拆清楚？" in s_long["spoken"], s_long
    dec_long = should_switch_to_orca_window(d_long, s_long)
    assert dec_long["should_switch"] is True, dec_long
    assert dec_long["reason"] == "distilled_long_reply", dec_long
    assert "distilled_long_reply" in dec_long["reasons"]

    # Code block -> SWITCH
    code_reply = "已写好示例函数：\n```python\ndef hello():\n    return 42\n```"
    d_code = detect_deliverable_artifact(code_reply)
    s_code = sanitize_for_speech_with_meta(code_reply, deliverable=d_code)
    dec_code = should_switch_to_orca_window(d_code, s_code)
    assert dec_code["should_switch"] is True and dec_code["reason"] == "code_block", dec_code

    print("Unit test passed: refined v16 auto-switch conditions (short Q&A stays; long distilled/code/visual switches).")


def test_browser_e2e_v16_warmup_and_target_focus() -> None:
    """Full isolated Playwright E2E verifying backend_version=16, ASR warmup fields, background
    target prefetch cache (0 extra discovery calls on first send), precise target Bot selector/session
    handoff on long-distilled & code replies, no switch on short Q&A, F8/continuous restore, and 0 errors."""
    presets_sha_before = hashlib.sha256(REAL_PRESETS_PATH.read_bytes()).hexdigest()
    breeze = _ControlledBreezeServer(voices=(VOICE_CACHED,))

    short_q = "今天天气怎么样"
    short_reply = "今天上海晴天，气温 16 度，适合出门散步。"

    long_q = "聊聊怎么从一百万做到一千万"
    long_reply = (
        "哈哈，这目标涨得比通胀还快呀！不过说真的，一百万和一千万完全是两套玩法："
        "一百万靠个人狠抓高客单价、单打独斗还能硬拼出来，但一千万几乎必须靠系统或者股权了，"
        "要么做出一个能规模化复购的产品让代码、流量或团队替你赚钱，要么押中一个高成长赛道靠股权和资本放大身家。"
        "很多人在这个跨度上最容易踩的坑，就是拿着做一百万的体力活思路硬往一千万冲，结果时间全耗在琐碎交付里，既没沉淀出标准化资产，也没腾出手去搭建能自动复利的增长杠杆。"
        "反正千里之行始于第一个十万，要不咱先从你现在最拿手的一张牌聊起，看看怎么把第一步稳稳跑通，再把节奏一步步拉起来，顺便把关键里程碑和现金流拆清楚？"
    )

    code_q = "写一个快速排序函数"
    code_reply = "我帮你写好了 Python 快速排序：\n```python\ndef qsort(a):\n    return a if len(a) < 2 else qsort([x for x in a[1:] if x < a[0]]) + [a[0]] + qsort([x for x in a[1:] if x >= a[0]])\n```"

    orca = _StubCommandOrca({short_q: short_reply, long_q: long_reply, code_q: code_reply})
    cli = _StubDiscoveryCli(delay_s=0.03)
    switch_calls: List[Dict[str, Any]] = []
    restore_calls: List[Dict[str, Any]] = []

    class _WarmupStubASR:
        model_id = "sherpa-onnx/qwen3-asr-stub-v16"
        provider = "cpu"
        num_threads = 4

        def __init__(self):
            self.warmed_up = False
            self.warmup_ms: Optional[float] = None
            self.dummy_runs = 0

        def load_model(self) -> None:
            time.sleep(0.02)

        def warmup_inference(self, duration_s: float = 0.45) -> float:
            assert 0.4 <= duration_s <= 0.5, duration_s
            time.sleep(0.03)
            self.dummy_runs += 1
            self.warmed_up = True
            self.warmup_ms = 31.4
            return self.warmup_ms

        def transcribe(self, _audio) -> str:
            return short_q

    with tempfile.TemporaryDirectory(prefix="parasite-v16-e2e-") as tmp:
        td = Path(tmp)
        presets_path = td / "presets.json"
        presets_path.write_text(
            json.dumps(
                {
                    "active_id": "v16-preset",
                    "presets": [
                        {
                            "id": "v16-preset",
                            "name": "v16 测试音色",
                            "voice_id": VOICE_CACHED,
                            "instruction": "Speak naturally in Mandarin.",
                            "cfg_scale": 2.0,
                            "seed": 7,
                            "split_chars": 600,
                            "sample_text": "测试播报。",
                        }
                    ],
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        policy_path = td / "conversation-mode.json"
        policy_path.write_text(json.dumps({"ordinary_chat": True, "auto_send_on_release": True}), encoding="utf-8")
        target_cfg = td / "orca-target.json"
        filler_cache = td / "filler-cache"
        filler_cfg = td / "thinking-filler.json"

        # Pre-seed 4 filler clips on disk to prove restart loads from disk with 0 Breeze filler requests
        seeder = ThinkingFillerManager(
            breeze_base_url=breeze.base_url,
            cache_dir=filler_cache,
            config_path=filler_cfg,
            allow_breeze_warm=False,
        )
        seeder.seed_cached_pcm(VOICE_CACHED, [_make_sine_pcm(215.0 + i * 15, 360, 24000, 0.25) for i in range(4)])
        seeder.shutdown()

        holder: Dict[str, Any] = {}
        ready = threading.Event()
        stop_evt_holder: Dict[str, Any] = {}
        stub_asr = _WarmupStubASR()

        async def run_server():
            stop_evt = asyncio.Event()
            stop_evt_holder["loop"] = asyncio.get_running_loop()
            stop_evt_holder["evt"] = stop_evt
            srv = CompanionServer(
                project_dir=PROJECT_DIR,
                host="127.0.0.1",
                port=0,
                enable_test_hooks=True,
                skip_asr_warm=True,  # Replaced below with stub_asr background thread to test real _warm_asr path!
                fake_mic=True,
                breeze_base_url=breeze.base_url,
                presets_path=presets_path,
                policy_path=policy_path,
                orca_target_config_path=target_cfg,
                orca_target_cli_runner=cli,
                auto_discover_orca_targets=True,
                async_prefetch_orca_targets=True,
                allow_filler_warm=True,  # Safe: points strictly to in-process loopback mock Breeze!
                filler_cache_dir=filler_cache,
                filler_config_path=filler_cfg,
                on_switch_to_orca=lambda payload: (switch_calls.append(payload) or {"switched": True, "reason": "mock_ok"}),
                on_restore_parasite=lambda payload: (restore_calls.append(payload) or {"restored": True, "reason": "mock_ok"}),
            )
            srv.bridge.orca = orca
            srv.bridge.asr = stub_asr
            srv.bridge._cont_vad.warm = lambda: None
            srv.bridge._cont_vad.reset = lambda: None
            srv.bridge._cont_vad.score_frame = lambda frame_f32: (
                (0.95 if float(np.sqrt(np.mean(frame_f32 * frame_f32))) > 0.05 else 0.02),
                float(np.sqrt(np.mean(frame_f32 * frame_f32))),
            )
            srv.bridge.asr_ready = False
            srv.bridge.asr_warmed_up = False
            srv.bridge.asr_warmup_ms = None
            threading.Thread(target=srv.bridge._warm_asr, name="test-asr-warmup", daemon=True).start()
            runner = await srv.start()
            holder["server"] = srv
            ready.set()
            await stop_evt.wait()
            srv.bridge.shutdown()
            await srv.close_clients()
            await runner.cleanup()

        srv_thread = threading.Thread(target=lambda: asyncio.run(run_server()), daemon=True)
        srv_thread.start()
        assert ready.wait(10.0)
        srv: CompanionServer = holder["server"]
        url = f"http://127.0.0.1:{srv.actual_port}"

        console_errors: List[str] = []
        try:
            # Wait for background ASR warmup and background Orca target prefetch to settle
            deadline = time.monotonic() + 8.0
            status: Dict[str, Any] = {}
            while time.monotonic() < deadline:
                status = _http_json(url, "/api/status")
                if status.get("asr_warmed_up") and status.get("orca_targets_prefetched"):
                    break
                time.sleep(0.05)

            # 1. Verify v16+ /api/status fields
            assert status["backend_version"] >= 16, status
            assert status["asr_ready"] is True
            assert status["asr_warmed_up"] is True, status
            assert status["asr_warmup_ms"] == 31.4, status
            assert status["speech_engines"]["asr"]["warmed_up"] is True
            assert status["speech_engines"]["asr"]["warmup_ms"] == 31.4
            assert stub_asr.dummy_runs == 1

            assert status["orca_targets_prefetched"] is True
            assert status["orca_targets_prefetch_ms"] is not None
            assert status["orca_target_cache_ready"] is True
            assert status["orca_target"]["id"] == f"bot:{PRIMARY_BOT_NAME}"
            assert status["orca_target"]["session_id"] == PARASITE_BOT_SID
            assert status["orca_target"]["worktree_selector"] == PARASITE_BOT_WT
            assert status["orca_target"]["focus_strategy"] == "bot_chat_open"

            # Filler loaded 4/4 from disk with ZERO Breeze warm requests
            assert status["thinking_filler"]["fully_cached"] is True
            assert status["thinking_filler"]["cached_count"] == 4
            assert status["thinking_filler"]["disk_loaded_count"] == 4
            assert status["thinking_filler"]["breeze_warm_requests"] == 0

            # Record discovery CLI call count BEFORE first utterance -> first send MUST NOT re-query discovery!
            discovery_calls_before_first_send = len(cli.calls)

            with sync_playwright() as pw:
                browser = pw.chromium.launch(channel="msedge", headless=True)
                try:
                    page = browser.new_page(viewport={"width": 460, "height": 740})
                    page.on("pageerror", lambda e: console_errors.append(f"pageerror: {e}"))
                    page.on(
                        "console",
                        lambda m: console_errors.append(f"console.error: {m.text}") if m.type == "error" else None,
                    )
                    page.goto(url, wait_until="networkidle")
                    page.wait_for_function("() => window.__ORCA_VOICE_DEBUG__?.getSnapshot().backendVersion >= 16")
                    page.wait_for_function("() => window.__ORCA_VOICE_DEBUG__?.getSnapshot().asrWarmedUp === true")

                    # 2. First utterance (short Q&A): uses cached session_id (0 extra discovery calls) & NO switch!
                    r1 = _http_json(
                        url,
                        "/api/test/run_text_turn",
                        {"text": short_q, "allow_chat": True, "auto_confirm": True, "wait_settled": True},
                    )
                    assert len(cli.calls) == discovery_calls_before_first_send, (
                        f"First send triggered extra discovery CLI calls! {cli.calls[discovery_calls_before_first_send:]}"
                    )
                    assert len(orca.sent) == 1 and orca.sent[0][:2] == (PARASITE_BOT_SID, PARASITE_BOT_WT), (r1, orca.sent)
                    assert len(switch_calls) == 0, f"Pure short Q&A must not switch: {switch_calls}"

                    # 3. Long plain-text reply truncated by spoken distiller -> MUST switch with exact bot:parasite focus_plan!
                    _http_json(
                        url,
                        "/api/test/run_text_turn",
                        {"text": long_q, "allow_chat": True, "auto_confirm": True, "wait_settled": True},
                    )
                    assert len(switch_calls) == 1, f"Long distilled reply must trigger switch: {switch_calls}"
                    sw1 = switch_calls[0]
                    assert sw1["reason"] == "distilled_long_reply", sw1
                    assert sw1["target"]["id"] == f"bot:{PRIMARY_BOT_NAME}", sw1["target"]
                    assert sw1["target"]["session_id"] == PARASITE_BOT_SID, sw1["target"]
                    assert sw1["target"]["worktree_selector"] == PARASITE_BOT_WT, sw1["target"]
                    assert sw1["focus_plan"]["strategy"] == "bot_chat_open", sw1["focus_plan"]
                    assert sw1["focus_plan"]["cli_args"] == [
                        "bot",
                        "chats",
                        "open",
                        PARASITE_BOT_SID,
                        "--bot",
                        PRIMARY_BOT_NAME,
                        "--focus",
                    ], sw1["focus_plan"]

                    # 4. Pressing F8 restores parasite immediately
                    prev_restores = len(restore_calls)
                    page.keyboard.down("F8")
                    page.wait_for_function("() => document.querySelector('#state-pill').dataset.state === 'recording'")
                    assert len(restore_calls) > prev_restores
                    page.keyboard.press("Escape")
                    page.wait_for_function("() => document.querySelector('#state-pill').dataset.state === 'stopped'")

                    # 5. Code block reply -> MUST switch with exact bot:parasite focus_plan!
                    _http_json(
                        url,
                        "/api/test/run_text_turn",
                        {"text": code_q, "allow_chat": True, "auto_confirm": True, "wait_settled": True},
                    )
                    assert len(switch_calls) == 2, switch_calls
                    sw2 = switch_calls[1]
                    assert sw2["reason"] == "code_block", sw2
                    assert sw2["focus_plan"]["strategy"] == "bot_chat_open"
                    assert sw2["focus_plan"]["session_id"] == PARASITE_BOT_SID

                    # 6. Continuous voice onset restores parasite immediately
                    page.keyboard.press("Escape")
                    page.wait_for_function("() => document.querySelector('#state-pill').dataset.state === 'stopped'")
                    _http_json(url, "/api/continuous_mode", {"enabled": True, "silence_ms": 1500})
                    prev_restores2 = len(restore_calls)
                    speech_pcm = _make_sine_pcm(220.0, 420, 16000, 0.30) + _make_silence_pcm16(200)
                    _http_json(
                        url,
                        "/api/test/feed_continuous_pcm",
                        {"pcm_b64": base64.b64encode(speech_pcm).decode("ascii")},
                    )
                    assert len(restore_calls) > prev_restores2, restore_calls
                    assert restore_calls[-1]["reason"] == "continuous_speech_start"

                    tele = _http_json(url, "/api/test/telemetry")
                    assert tele["winmm_enumerate_calls"] == 0 and tele["winmm_open_calls"] == 0, tele
                    assert tele["real_mic_opens"] == 0, tele
                    assert tele["asr_warmed_up"] is True and tele["asr_warmup_ms"] == 31.4
                    assert tele["orca_targets_prefetched"] is True
                    assert tele["thinking_filler"]["breeze_warm_requests"] == 0
                finally:
                    browser.close()

            assert not console_errors, f"Console/page errors detected: {console_errors}"
        finally:
            stop_evt_holder["loop"].call_soon_threadsafe(stop_evt_holder["evt"].set)
            srv_thread.join(timeout=8.0)
            breeze.close()

    presets_sha_after = hashlib.sha256(REAL_PRESETS_PATH.read_bytes()).hexdigest()
    assert presets_sha_after == presets_sha_before, "presets.json was unexpectedly modified!"
    print(
        "Browser E2E passed: v16 ASR warmup, non-blocking target prefetch cache, disk filler reuse (0 Breeze warm calls), "
        "long-distilled & code target focus_plan, F8/continuous restore, 0 WinMM, 0 console errors."
    )


def main() -> int:
    test_unit_asr_dummy_warmup()
    test_unit_target_prefetch_and_focus_plan()
    test_unit_filler_disk_reuse_and_user_priority_yield()
    test_unit_refined_switch_conditions()
    test_browser_e2e_v16_warmup_and_target_focus()
    print("\nALL STEP 8 (v16) WARMUP & TARGET FOCUS REGRESSION TESTS PASSED!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
