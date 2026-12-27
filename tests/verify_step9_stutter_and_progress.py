"""Isolated unit & Playwright regression tests for v17 (backend_version=17):
1. Stutter three-part fix:
   (a) Default expressive-cn cfg_scale=1.0 (preserving f08_lazy_alluring) + Settings Drawer one-click
       toggle between 流畅极速 (1.0) and 强表现力 (2.0) with persistence.
   (b) web/audio-player.js burst anti-misjudgment: single-flush 0.48s burst (<10ms) NEVER triggers
       240x arrivalRatio early start, and markPieceEnded never early-flushes multi-piece / streaming
       audio below safe prebuffer watermark (0 underruns, 0ms gap).
   (c) Complete non-streaming Orca replies <= 500 chars are sent to Breeze in ONE single pass
       (utilizing Breeze split_chars=600); >500-char replies continue first-sentence + pipelined prefetch.
2. Human-like long-task companion feedback:
   (a) TaskProgressObserver read-only polling + 4 anti-disturbance gates (substantive stage transition
       without duplicates, >=15s cooldown, WHEN_IDLE user-not-speaking, <=3 milestones/task, <=18 chars).
   (b) Intent-bucketed transition fillers (查资料 / 画图做页面 / 写代码 / 通用思考) cached per voice_id.
   (c) Mid-task progress-query bypass: asking「做到哪了 / 画好了吗 / 还要多久 / 进度如何 / 怎么样了」
       answers locally from the live progress snapshot with ZERO `orca agent send --now` disturbance,
       and the background task continues and delivers its final reply seamlessly; requirement changes /
       new commands / stop still trigger `--now` steer normally.
3. Strict isolation: 0 WinMM calls, 0 real mic opens, 0 real Orca sends, 0 real Breeze pre-synthesis,
   0 console/page errors, presets.json SHA-256 unchanged.
"""

from __future__ import annotations

import asyncio
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import sys
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional
import urllib.request

sys.dont_write_bytecode = True

from playwright.sync_api import sync_playwright

_TESTS_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _TESTS_DIR.parent
for _p in (str(_REPO_ROOT), str(_TESTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from breeze_client import PresetStore
from orca_targets import DEFAULT_BOT_NAME, PRIMARY_BOT_NAME
from progress_observer import (
    DEFAULT_MAX_MILESTONES_PER_TASK,
    DEFAULT_MIN_MILESTONE_INTERVAL_S,
    DEFAULT_POLL_INTERVAL_S,
    MAX_MILESTONE_SPOKEN_CHARS,
    MilestoneGate,
    STAGE_DEFINITIONS,
    TaskProgressObserver,
    clamp_milestone_phrase,
    classify_entry_stage,
    classify_interrupt_intent,
    format_progress_reply,
)
from relay_bridge import (
    CompanionOrca,
    ORCA_SINGLE_PASS_MAX_CHARS,
    plan_speech_segments,
)
from server import CompanionServer, _make_sine_pcm
from thinking_filler import (
    DEFAULT_FILLER_PHRASES,
    INTENT_CODE,
    INTENT_FILLER_BUCKETS,
    INTENT_GENERAL,
    INTENT_SEARCH,
    INTENT_VISUAL,
    ThinkingFillerManager,
    classify_filler_intent,
)

PROJECT_DIR = Path(__file__).resolve().parent.parent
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
PARASITE_BOT_SID = "17171717-1111-2222-3333-444444444444"
PARASITE_BOT_WT = "folder:parasite-v17-wt"
AGENT_DEV_SID = "11110000-2222-4333-8444-555566667777"
AGENT_DEV_WT = "folder:00001111-2222-4333-8444-555566667777"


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


class _StubBreezeServer:
    """In-process loopback Breeze mock recording every TTS request's text, voice_id, and cfg_scale."""

    def __init__(self, voice_id: str = VOICE_ID):
        self.voice_id = voice_id
        self.requests: List[Dict[str, Any]] = []
        self._lock = threading.Lock()
        self._pcm = _make_sine_pcm(235.0, 260, 24000, 0.28)
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                if self.path == "/health":
                    raw = json.dumps({"status": "ok", "sample_rate": 24000, "ws_port": 0}).encode("utf-8")
                elif self.path == "/v1/voices":
                    raw = json.dumps([{"id": parent.voice_id, "saved": True, "seconds": 8.0}]).encode("utf-8")
                else:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self):
                if self.path != "/v1/audio/speech":
                    self.send_error(404)
                    return
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length).decode("utf-8", "replace")
                fields: Dict[str, str] = {}
                for m in re.finditer(r'name="([^"]+)"\r\n\r\n(.*?)\r\n--', body, re.S):
                    fields[m.group(1)] = m.group(2)
                with parent._lock:
                    parent.requests.append(
                        {
                            "text": fields.get("text", ""),
                            "voice_id": fields.get("voice_id", ""),
                            "cfg_scale": fields.get("cfg_scale", ""),
                            "ts": time.monotonic(),
                        }
                    )
                self.send_response(200)
                self.send_header("Content-Type", "audio/pcm")
                self.send_header("X-Sample-Format", "s16le")
                self.send_header("X-Sample-Rate", "24000")
                self.send_header("Content-Length", str(len(parent._pcm)))
                self.end_headers()
                self.wfile.write(parent._pcm)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self._httpd.server_port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


class _StubDiscoveryCli:
    def __call__(self, args: List[str], _timeout: float = 10.0) -> Dict[str, Any]:
        if args == ["bot", "list"]:
            return {
                "bots": [
                    {"id": "bot-parasite", "name": PRIMARY_BOT_NAME, "agent": "antigravity", "paused": False},
                    {"id": "bot-dev", "name": DEFAULT_BOT_NAME, "agent": "antigravity", "paused": False},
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
                        "workspace": PRIMARY_BOT_NAME,
                        "hostId": "local",
                        "title": PRIMARY_BOT_NAME,
                        "updatedAt": 1798122000000,
                    },
                    {
                        "orcaSessionId": AGENT_DEV_SID,
                        "kind": "chat",
                        "agent": "antigravity",
                        "state": "done",
                        "worktreeId": AGENT_DEV_WT,
                        "workspace": DEFAULT_BOT_NAME,
                        "hostId": "local",
                        "title": DEFAULT_BOT_NAME,
                        "updatedAt": 1798121900000,
                    },
                ]
            }
        if len(args) == 4 and args[:3] == ["bot", "chats", "--bot"]:
            bname = args[3]
            sid = PARASITE_BOT_SID if bname == PRIMARY_BOT_NAME else AGENT_DEV_SID
            return {
                "bot": bname,
                "chats": [{"id": sid, "title": "Home", "home": True, "closed": False, "lastActivityAt": 1798122000000}],
            }
        raise RuntimeError(f"Unhandled stub CLI args: {args}")


class _StubLongTaskOrca(CompanionOrca):
    """Offline stub simulating a long-running Orca command task with intermediate tool steps."""

    def __init__(self):
        super().__init__(
            chat_state_path=None,
            auto_rotate=False,
            show_poll_interval_s=0.05,
            read_retry_delay_s=0.04,
        )
        self._lock = threading.Lock()
        self.state = "done"
        self.history: List[Dict[str, Any]] = [
            {"kind": "message", "role": "user", "text": "热身"},
            {"kind": "message", "role": "assistant", "text": "收到。"},
        ]
        self.send_records: List[Dict[str, Any]] = []
        self.progress_reads: int = 0
        self.rid_seq = 0
        self._rid_meta: Dict[str, Dict[str, Any]] = {}
        self.turn_started = threading.Event()
        self.release_finish = threading.Event()
        self.planned_final_reply = "模块改造和测试已经全部完成，结果一切正常。"
        self._final_written = False

    def reset(self, *, final_reply: str, hold_open: bool = True) -> None:
        with self._lock:
            self.state = "done"
            self.planned_final_reply = final_reply
            self._final_written = False
            self.send_records.clear()
            self.progress_reads = 0
            self.turn_started.clear()
            if hold_open:
                self.release_finish.clear()
            else:
                self.release_finish.set()

    def push_tool_step(self, entry: Dict[str, Any]) -> None:
        with self._lock:
            self.history.append(dict(entry))

    def finish_now(self) -> None:
        self.release_finish.set()

    def run(self, args, _spawn, event, name, timeout=12):
        assert args[-3:] == ["--environment", "local", "--json"], args
        core = args[:-3]
        cmd = core[1]
        event("cli", name=name, ms=1.0)

        if cmd == "show":
            cid = core[2][len("orca_session_id:") :]
            with self._lock:
                if name == "show" and self.state == "working" and self.release_finish.is_set():
                    if not self._final_written:
                        self.history.append({"kind": "message", "role": "assistant", "text": self.planned_final_reply})
                        self._final_written = True
                    self.state = "done"
                cur_state = self.state
            payload = {
                "ok": True,
                "result": {
                    "kind": "chat",
                    "orcaSessionId": cid,
                    "places": [
                        {
                            "kind": "chat",
                            "orcaSessionId": cid,
                            "worktreeId": PARASITE_BOT_WT,
                            "hostId": "local",
                            "state": cur_state,
                        }
                    ],
                },
            }
            return 0, json.dumps(payload, ensure_ascii=False)

        if cmd == "read":
            cid = core[2][len("orca_session_id:") :]
            with self._lock:
                if name == "progress_read":
                    self.progress_reads += 1
                entries = list(self.history)
                cur_state = self.state
            payload = {
                "ok": True,
                "result": {
                    "orcaSessionId": cid,
                    "kind": "chat",
                    "source": "chat",
                    "state": cur_state,
                    "limited": False,
                    "entries": entries,
                },
            }
            return 0, json.dumps(payload, ensure_ascii=False)

        if cmd == "send":
            cid = core[2][len("orca_session_id:") :]
            wire = core[4]
            has_now = "--now" in core[5:]
            with self._lock:
                was_working = self.state == "working"
                self.rid_seq += 1
                rid = f"17171717-aaaa-bbbb-cccc-{self.rid_seq:012d}"
                self.history.append({"kind": "message", "role": "user", "text": wire})
                if not was_working:
                    self.state = "working"
                    delivery = "admitted_submitted"
                else:
                    delivery = "admitted_steered" if has_now else "admitted_queued"
                rec = {"cid": cid, "text": wire, "has_now": has_now, "was_working": was_working, "rid": rid}
                self.send_records.append(rec)
                self._rid_meta[rid] = rec
                self.turn_started.set()
            payload = {
                "ok": True,
                "result": {
                    "status": "accepted",
                    "receipt": {"kind": "chat", "orcaSessionId": cid, "requestId": rid, "delivery": delivery},
                },
            }
            return 0, json.dumps(payload, ensure_ascii=False)

        if cmd == "wait":
            rid = core[2]
            with self._lock:
                meta = dict(self._rid_meta[rid])
            if meta["has_now"] or meta["was_working"]:
                payload = {
                    "ok": True,
                    "result": {
                        "requestId": rid,
                        "orcaSessionId": meta["cid"],
                        "status": "shared",
                        "turn": "shared",
                        "outcome": None,
                    },
                }
                return 1, json.dumps(payload, ensure_ascii=False)
            self.release_finish.wait(timeout=8.0)
            with self._lock:
                if not self._final_written:
                    self.history.append({"kind": "message", "role": "assistant", "text": self.planned_final_reply})
                    self._final_written = True
                self.state = "done"
            payload = {
                "ok": True,
                "result": {
                    "requestId": rid,
                    "orcaSessionId": meta["cid"],
                    "status": "done",
                    "turn": "own",
                    "outcome": "success",
                },
            }
            return 0, json.dumps(payload, ensure_ascii=False)

        raise AssertionError(f"Unexpected CLI args: {args}")


def test_unit_presets_cfg_scale_and_single_pass_boundary() -> None:
    # 1. Verify presets file preserves active preset + voice_id with default cfg_scale=1.0
    preset_src = REAL_PRESETS_PATH if REAL_PRESETS_PATH.is_file() else (PROJECT_DIR / "presets.example.json")
    raw = json.loads(preset_src.read_text(encoding="utf-8"))
    active_id = raw["active_id"]
    active = next(p for p in raw["presets"] if p["id"] == active_id)
    expected_vid = active["voice_id"]
    assert expected_vid, active
    assert float(active["cfg_scale"]) == 1.0, active

    # 2. Verify PresetStore.set_active_cfg_scale toggles & persists without changing voice_id
    with tempfile.TemporaryDirectory(prefix="parasite-v17-preset-") as td:
        pfile = Path(td) / "presets.json"
        pfile.write_text(preset_src.read_text(encoding="utf-8"), encoding="utf-8")
        store = PresetStore(pfile)
        assert store.get_active()["cfg_scale"] == 1.0
        assert store.get_active()["voice_id"] == expected_vid
        store.set_active_cfg_scale(2.0)
        assert store.get_active()["cfg_scale"] == 2.0
        assert store.get_active()["voice_id"] == expected_vid
        reloaded = PresetStore(pfile)
        assert reloaded.get_active()["cfg_scale"] == 2.0
        assert reloaded.get_active()["voice_id"] == expected_vid

    # 3. Verify <=500 chars stays 1 piece while >500 chars splits into >=2 pieces
    assert ORCA_SINGLE_PASS_MAX_CHARS == 500
    text_480 = "这是一段已经完整拿到的口语化回复。" * 25
    assert len(text_480) <= 500
    assert plan_speech_segments(text_480, short_whole_limit=ORCA_SINGLE_PASS_MAX_CHARS) == [text_480]
    text_560 = "第一句先讲清楚结论，后面的内容接着展开。" * 30
    assert len(text_560) > 500
    pieces_long = plan_speech_segments(text_560, short_whole_limit=ORCA_SINGLE_PASS_MAX_CHARS)
    assert len(pieces_long) >= 2 and "".join(pieces_long) == text_560, pieces_long
    print("Unit test passed: default cfg_scale=1.0, f08_lazy_alluring preserved, and <=500 single-pass / >500 split.")


def test_unit_intent_filler_and_progress_gates() -> None:
    # 1. Intent-bucketed transition fillers
    assert classify_filler_intent("帮我查一下今天的最新新闻资料") == INTENT_SEARCH
    assert classify_filler_intent("帮我画一个互动圣诞树页面") == INTENT_VISUAL
    assert classify_filler_intent("帮我修复这个函数代码并跑测试") == INTENT_CODE
    assert classify_filler_intent("你怎么看人生的意义") == INTENT_GENERAL

    with tempfile.TemporaryDirectory(prefix="parasite-v17-filler-") as td:
        mgr = ThinkingFillerManager(
            cache_dir=Path(td) / "cache",
            config_path=Path(td) / "cfg.json",
            allow_breeze_warm=False,
        )
        pcms = [_make_sine_pcm(200.0 + i * 25.0, 320, 24000, 0.25) for i in range(len(DEFAULT_FILLER_PHRASES))]
        mgr.seed_cached_pcm(VOICE_ID, pcms)
        p_search = mgr.pick_for_intent(VOICE_ID, user_text="帮我查资料")
        p_visual = mgr.pick_for_intent(VOICE_ID, user_text="帮我画个架构图页面")
        p_code = mgr.pick_for_intent(VOICE_ID, user_text="帮我改一下 Python 代码")
        p_gen = mgr.pick_for_intent(VOICE_ID, user_text="聊聊周末计划")
        assert p_search and p_search["intent"] == INTENT_SEARCH and p_search["phrase"] in INTENT_FILLER_BUCKETS[INTENT_SEARCH]
        assert p_visual and p_visual["intent"] == INTENT_VISUAL and p_visual["phrase"] in INTENT_FILLER_BUCKETS[INTENT_VISUAL]
        assert p_code and p_code["intent"] == INTENT_CODE and p_code["phrase"] in INTENT_FILLER_BUCKETS[INTENT_CODE]
        assert p_gen and p_gen["intent"] == INTENT_GENERAL and p_gen["phrase"] in INTENT_FILLER_BUCKETS[INTENT_GENERAL]
        mgr.shutdown()

    # 2. Entry stage classifier + <=18 char enforcement
    assert classify_entry_stage({"kind": "tool", "name": "search_web", "state": "running"}) == ("research", "查资料")
    assert classify_entry_stage({"kind": "tool", "name": "read_file", "path": "server.py"}) == ("reading", "读代码")
    assert classify_entry_stage({"kind": "tool", "name": "edit_file", "path": "relay_bridge.py"}) == ("coding", "写代码")
    assert classify_entry_stage({"kind": "tool", "name": "write_file", "path": "index.html"}) == ("visual", "生成页面")
    assert classify_entry_stage({"kind": "tool", "name": "run_command", "command": "pytest"}) == ("testing", "跑测试")
    for st_key, meta in STAGE_DEFINITIONS.items():
        assert len(meta["phrase"]) <= MAX_MILESTONE_SPOKEN_CHARS, (st_key, meta["phrase"])
    assert len(clamp_milestone_phrase("这是一句故意超过十八个字的超级长进度播报测试文本")) <= MAX_MILESTONE_SPOKEN_CHARS

    # 3. Four anti-disturbance gates (exact defaults: 3.5s poll, 15s cooldown, <=3 cap)
    assert 3.0 <= DEFAULT_POLL_INTERVAL_S <= 4.0
    assert DEFAULT_MIN_MILESTONE_INTERVAL_S == 15.0
    assert DEFAULT_MAX_MILESTONES_PER_TASK == 3
    gate = MilestoneGate(started_at=100.0, min_interval_s=15.0, max_milestones=3)

    # Gate 2: cooldown < 15s blocked
    d_cool = gate.evaluate("reading", now=110.0, user_idle=True)
    assert d_cool["allow"] is False and d_cool["blocked_by"] == "cooldown", d_cool

    # Gate 3: user_idle=False (WHEN_IDLE) blocked
    d_busy = gate.evaluate("reading", now=116.0, user_idle=False)
    assert d_busy["allow"] is False and d_busy["blocked_by"] == "user_busy", d_busy

    # Pass #1 (reading at t=116s)
    d1 = gate.evaluate("reading", now=116.0, user_idle=True)
    assert d1["allow"] is True and len(d1["phrase"]) <= 18, d1
    gate.record_announced("reading", d1["phrase"], now=116.0)

    # Gate 1: duplicate stage blocked even after >=15s
    d_dup = gate.evaluate("reading", now=140.0, user_idle=True)
    assert d_dup["allow"] is False and d_dup["blocked_by"] == "duplicate_stage", d_dup

    # Pass #2 (coding at t=132s)
    d2 = gate.evaluate("coding", now=132.0, user_idle=True)
    assert d2["allow"] is True and len(d2["phrase"]) <= 18, d2
    gate.record_announced("coding", d2["phrase"], now=132.0)

    # Pass #3 (testing at t=148s)
    d3 = gate.evaluate("testing", now=148.0, user_idle=True)
    assert d3["allow"] is True and len(d3["phrase"]) <= 18, d3
    gate.record_announced("testing", d3["phrase"], now=148.0)

    # Gate 4: 4th distinct stage after >=15s MUST be blocked (cap <= 3!)
    d4 = gate.evaluate("visual", now=170.0, user_idle=True)
    assert d4["allow"] is False and d4["blocked_by"] == "budget_exhausted", d4
    assert gate.snapshot()["announced_count"] == 3

    # 4. Progress-query vs steer/cancel interrupt intent router
    for q in ("做到哪了", "画好了吗？", "还要多久", "进度如何", "怎么样了", "现在进展怎么样"):
        res = classify_interrupt_intent(q, has_active_task=True)
        assert res["is_progress_query"] is True and res["should_steer_now"] is False, (q, res)
    for steer_q in ("改成深色主题", "帮我顺便加上测试", "别做了停一下", "不用画圣诞树了直接告诉我上海天气"):
        res = classify_interrupt_intent(steer_q, has_active_task=True)
        assert res["is_progress_query"] is False and res["should_steer_now"] is True, (steer_q, res)
    assert classify_interrupt_intent("做到哪了", has_active_task=False)["is_progress_query"] is False

    prog_msg = format_progress_reply(
        {"elapsed_s": 24.3, "current_stage": "coding", "current_stage_label": "写代码", "visited_stage_labels": ["读代码", "写代码"], "step_count": 4}
    )
    assert "24" in prog_msg and "读代码" in prog_msg and "写代码" in prog_msg, prog_msg
    print("Unit test passed: intent-bucketed fillers, 4-gate milestone throttling, <=18ch cap, and progress-query intent router.")


def test_browser_e2e_v17_stutter_and_progress() -> None:
    presets_sha_before = hashlib.sha256(REAL_PRESETS_PATH.read_bytes()).hexdigest()
    breeze = _StubBreezeServer(voice_id=VOICE_ID)
    breeze.start()
    orca = _StubLongTaskOrca()

    with tempfile.TemporaryDirectory(prefix="parasite-v17-e2e-") as td:
        tmp = Path(td)
        presets_path = tmp / "presets.json"
        presets_path.write_text(REAL_PRESETS_PATH.read_text(encoding="utf-8"), encoding="utf-8")
        policy_path = tmp / "conversation-mode.json"
        policy_path.write_text(json.dumps({"ordinary_chat": True, "auto_send_on_release": True}), encoding="utf-8")
        target_cfg = tmp / "orca-target.json"
        filler_cache = tmp / "filler-cache"
        filler_cfg = tmp / "thinking-filler.json"

        holder: Dict[str, Any] = {}
        ready = threading.Event()
        exit_evt = threading.Event()

        async def run_server() -> None:
            srv = CompanionServer(
                project_dir=PROJECT_DIR,
                host="127.0.0.1",
                port=0,
                enable_test_hooks=True,
                skip_asr_warm=True,
                fake_mic=True,
                breeze_base_url=breeze.base_url,
                presets_path=presets_path,
                policy_path=policy_path,
                chat_config_path=tmp / "chat-backend.json",
                orca_target_config_path=target_cfg,
                orca_target_cli_runner=_StubDiscoveryCli(),
                auto_discover_orca_targets=True,
                async_prefetch_orca_targets=False,
                allow_filler_warm=False,
                filler_cache_dir=filler_cache,
                filler_config_path=filler_cfg,
                vad_config_path=tmp / "continuous-vad.json",
            )
            srv.bridge.orca = orca
            # Fast deterministic intervals for isolated E2E (default 3.5s / 15.0s already unit-tested above)
            srv.bridge.progress_poll_interval_s = 0.08
            srv.bridge.progress_min_interval_s = 0.16
            srv.bridge.progress_max_milestones = 3
            holder["server"] = srv
            runner = await srv.start()
            ready.set()
            await asyncio.to_thread(exit_evt.wait)
            srv.bridge.shutdown()
            await runner.cleanup()

        srv_thread = threading.Thread(target=lambda: asyncio.run(run_server()), daemon=True)
        srv_thread.start()
        assert ready.wait(10.0)
        srv: CompanionServer = holder["server"]
        url = f"http://127.0.0.1:{srv.actual_port}"

        console_errors: List[str] = []
        try:
            # 1. Verify /api/status v17+ contract
            status = _http_json(url, "/api/status")
            assert status["backend_version"] >= 17, status
            assert status["tts_generation_mode"]["mode"] == "fast", status["tts_generation_mode"]
            assert status["tts_generation_mode"]["cfg_scale"] == 1.0, status["tts_generation_mode"]
            assert status["tts_generation_mode"]["voice_id"] == VOICE_ID, status["tts_generation_mode"]
            assert status["streaming_pipeline"]["orca_single_pass_max_chars"] == 500
            assert status["progress_companion"]["enabled"] is True
            assert status["progress_companion"]["progress_query_bypass_enabled"] is True
            assert len(breeze.requests) == 0, "Isolated test must NEVER pre-synthesize via Breeze!"

            with sync_playwright() as pw:
                browser = pw.chromium.launch(
                    channel="msedge",
                    headless=True,
                    args=["--autoplay-policy=no-user-gesture-required"],
                )
                try:
                    page = browser.new_page(viewport={"width": 460, "height": 740})
                    page.on("pageerror", lambda e: console_errors.append(f"pageerror: {e}"))
                    page.on(
                        "console",
                        lambda m: console_errors.append(f"console.error: {m.text}") if m.type == "error" else None,
                    )
                    page.goto(url, wait_until="networkidle")
                    page.wait_for_function("() => window.__ORCA_VOICE_DEBUG__?.getSnapshot().backendVersion >= 17")

                    # 2. Settings drawer one-click TTS mode switch: 流畅极速 (1.0) <-> 强表现力 (2.0) + persistence
                    page.click("#btn-presets")
                    page.wait_for_selector("#tts-mode-card")
                    assert page.locator("#btn-tts-mode-fast").get_attribute("aria-pressed") == "true"
                    page.click("#btn-tts-mode-expressive")
                    page.wait_for_function(
                        "() => window.__ORCA_VOICE_DEBUG__.getSnapshot().ttsGenerationMode?.cfg_scale === 2"
                    )
                    persisted_2 = json.loads(presets_path.read_text(encoding="utf-8"))
                    p_exp = next(p for p in persisted_2["presets"] if p["id"] == "expressive-cn")
                    assert p_exp["cfg_scale"] == 2.0 and p_exp["voice_id"] == VOICE_ID, p_exp

                    page.click("#btn-tts-mode-fast")
                    page.wait_for_function(
                        "() => window.__ORCA_VOICE_DEBUG__.getSnapshot().ttsGenerationMode?.cfg_scale === 1"
                    )
                    persisted_1 = json.loads(presets_path.read_text(encoding="utf-8"))
                    p_fast = next(p for p in persisted_1["presets"] if p["id"] == "expressive-cn")
                    assert p_fast["cfg_scale"] == 1.0 and p_fast["voice_id"] == VOICE_ID, p_fast
                    page.click("#btn-close-drawer")

                    # 3. Direct Chromium verification of audio-player.js burst anti-misjudgment & markPieceEnded guard
                    burst_res = page.evaluate(
                        """async () => {
                            const mod = await import('/static/audio-player.js');
                            const p = mod.createPcmAudioPlayer();
                            p.unlock();
                            p.setActiveGeneration(1);
                            const makeFrame = (seq, samples) => {
                                const buf = new ArrayBuffer(10 + samples * 2);
                                const dv = new DataView(buf);
                                dv.setUint32(0, 1, false);
                                dv.setUint32(4, seq, false);
                                dv.setUint8(8, 2); // kind=result
                                dv.setUint8(9, 1); // FLAG_PIPELINED
                                for (let i = 0; i < samples; i++) {
                                    dv.setInt16(10 + i * 2, Math.round(Math.sin(i * 0.08) * 9000), true);
                                }
                                return buf;
                            };
                            // Push 6 frames (6 * 80ms = 0.48s) in a single burst (<5ms wall clock)
                            for (let s = 1; s <= 6; s++) p.enqueuePcmFrame(makeFrame(s, 1920));
                            const afterBurst = p.getStats();

                            // Call markPieceEnded for multi-piece (pieceCount=2) and streaming (pieceCount=0)
                            // while only 0.48s..0.96s buffered -> MUST NOT early-flush!
                            p.markPieceEnded(1, 1, 2);
                            const afterPieceEndMulti = p.getStats();
                            p.markPieceEnded(1, 1, 0);
                            const afterPieceEndStream = p.getStats();

                            // Now add enough frames to cross safe prebuffer watermark (>=1.45s: 19 * 80ms = 1.52s)
                            for (let s = 7; s <= 19; s++) p.enqueuePcmFrame(makeFrame(s, 1920));
                            const afterSafeWatermark = p.getStats();
                            p.markStreamEnded(1);
                            p.stop(2);
                            return { afterBurst, afterPieceEndMulti, afterPieceEndStream, afterSafeWatermark };
                        }"""
                    )
                    assert burst_res["afterBurst"]["firstAudioScheduledMs"] == 0, (
                        f"Single-flush 0.48s burst MUST NOT early-start playback! {burst_res['afterBurst']}"
                    )
                    assert burst_res["afterBurst"]["rateReliable"] is False, burst_res["afterBurst"]
                    assert burst_res["afterBurst"]["lastArrivalRatio"] == 0, burst_res["afterBurst"]
                    assert burst_res["afterPieceEndMulti"]["firstAudioScheduledMs"] == 0, burst_res["afterPieceEndMulti"]
                    assert burst_res["afterPieceEndStream"]["firstAudioScheduledMs"] == 0, burst_res["afterPieceEndStream"]
                    assert burst_res["afterSafeWatermark"]["firstAudioScheduledMs"] > 0, burst_res["afterSafeWatermark"]
                    assert burst_res["afterSafeWatermark"]["bufferedSecAtStart"] >= 1.25, burst_res["afterSafeWatermark"]
                    assert burst_res["afterSafeWatermark"]["underrunCount"] == 0, burst_res["afterSafeWatermark"]
                    assert burst_res["afterSafeWatermark"]["totalGapMs"] == 0, burst_res["afterSafeWatermark"]

                    # 4. Complete non-streaming Orca reply (<=500 chars, multi-sentence) -> SINGLE Breeze POST!
                    breeze.requests.clear()
                    multi_140 = (
                        "今天上海天气晴朗，气温大概十六度，风很轻柔。"
                        "下午非常适合出门散步或者喝杯热茶，顺便放松一下心情。"
                        "如果晚上要出门记得带件薄外套，早晚温差稍微大一点。"
                    )
                    assert 60 < len(multi_140) <= 500
                    _http_json(
                        url,
                        "/api/test/run_text_turn",
                        {"text": "今天上海天气怎么样", "allow_chat": True, "mock_reply": multi_140, "wait_settled": True},
                    )
                    assert len(breeze.requests) == 1, f"Expected 1 single-pass Breeze request, got {breeze.requests}"
                    assert breeze.requests[0]["voice_id"] == VOICE_ID
                    assert float(breeze.requests[0]["cfg_scale"]) == 1.0
                    tele_sp = _http_json(url, "/api/test/telemetry")
                    assert tele_sp["single_pass_tts_turns"] >= 1, tele_sp
                    assert tele_sp["pipeline_metrics"][-1]["piece_count"] == 1, tele_sp["pipeline_metrics"]

                    # 5. Intent-bucketed thinking filler (visual_draw -> 「好，我这就开始画。」)
                    _http_json(url, "/api/test/thinking_filler", {"seed_synthetic": True, "enabled": True, "delay_s": 0.12})
                    breeze.requests.clear()
                    _http_json(
                        url,
                        "/api/test/run_text_turn",
                        {
                            "text": "帮我画一个互动页面",
                            "allow_chat": True,
                            "mock_reply": "页面已经画好了。",
                            "mock_delay_ms": 420,
                            "wait_settled": True,
                        },
                    )
                    dbg_f = page.evaluate("() => window.__ORCA_VOICE_DEBUG__.getSnapshot()")
                    assert dbg_f["lastFillerIntent"] == INTENT_VISUAL, dbg_f
                    assert dbg_f["lastFillerPhrase"] in INTENT_FILLER_BUCKETS[INTENT_VISUAL], dbg_f
                    # Disable filler before long-task milestone test so only milestones & formal replies hit Breeze
                    _http_json(url, "/api/thinking_filler", {"enabled": False})

                    # 6. Long task: Progress Observer milestones (<=3, <=18 chars) + Progress-Query Bypass (0 --now!)
                    #    + background task finishes & delivers final reply seamlessly!
                    orca.reset(final_reply="所有模块重构与回归验证都已经顺利完成了。", hold_open=True)
                    breeze.requests.clear()

                    r_long = _http_json(
                        url,
                        "/api/test/run_text_turn",
                        {"text": "帮我重构代码并跑完所有测试", "allow_chat": True, "auto_confirm": True, "wait_settled": False},
                    )
                    assert orca.turn_started.wait(4.0), "Long task did not send to stub Orca"

                    # Simulate 4 distinct intermediate stages: reading -> coding -> testing -> visual
                    # Gate 4 MUST cap spoken milestones at <= 3, and every spoken phrase MUST be <= 18 chars!
                    for step in (
                        {"kind": "tool", "name": "read_file", "path": "relay_bridge.py", "state": "completed"},
                        {"kind": "tool", "name": "edit_file", "path": "relay_bridge.py", "state": "completed"},
                        {"kind": "tool", "name": "run_command", "command": "pytest", "state": "running"},
                        {"kind": "tool", "name": "write_file", "path": "report.html", "state": "running"},
                    ):
                        orca.push_tool_step(step)
                        time.sleep(0.28)

                    tele_mid = _http_json(url, "/api/test/telemetry")
                    milestone_events = [e for e in tele_mid["events"] if e.get("event") == "progress_milestone_spoken"]
                    assert 1 <= len(milestone_events) <= 3, f"Expected 1..3 spoken milestones, got {milestone_events}"
                    assert all(int(e.get("chars", 99)) <= 18 for e in milestone_events), milestone_events
                    assert orca.progress_reads >= 2, f"ProgressObserver did not poll orca agent read: {orca.progress_reads}"

                    # Now user asks a PURE PROGRESS QUERY while the long task is STILL running!
                    sends_before_query = len(orca.send_records)
                    assert sends_before_query == 1, orca.send_records
                    breeze_before_query = len(breeze.requests)
                    _http_json(
                        url,
                        "/api/test/run_text_turn",
                        {"text": "做到哪了", "allow_chat": True, "auto_confirm": True, "wait_settled": True},
                    )
                    # CRITICAL: ZERO `orca agent send --now` calls during progress query!
                    assert len(orca.send_records) == sends_before_query == 1, (
                        f"Progress query MUST NEVER send --now! {orca.send_records}"
                    )
                    assert len(breeze.requests) == breeze_before_query + 1, breeze.requests[breeze_before_query:]
                    bypass_spoken = breeze.requests[-1]["text"]
                    assert "还在" in bypass_spoken or "秒" in bypass_spoken, bypass_spoken

                    # Now finish the background Orca task -> it MUST still deliver its final reply seamlessly!
                    orca.finish_now()
                    page.wait_for_function(
                        "() => window.__ORCA_VOICE_DEBUG__.getSnapshot().turnResult.includes('所有模块重构与回归验证都已经顺利完成了。')",
                        timeout=10000,
                    )
                    deadline = time.monotonic() + 5.0
                    while time.monotonic() < deadline and not any(
                        "所有模块重构" in r["text"] for r in breeze.requests
                    ):
                        time.sleep(0.05)
                    assert any("所有模块重构" in r["text"] for r in breeze.requests), breeze.requests

                    # 7. Requirement change mid-task -> MUST trigger `--now` steer normally!
                    page.keyboard.press("Escape")
                    page.wait_for_function("() => document.querySelector('#state-pill').dataset.state === 'stopped'")
                    orca.reset(final_reply="好的，已经按你的新要求改成深色主题了。", hold_open=True)
                    breeze.requests.clear()

                    _http_json(
                        url,
                        "/api/test/run_text_turn",
                        {"text": "帮我画一个浅色页面", "allow_chat": True, "auto_confirm": True, "wait_settled": False},
                    )
                    assert orca.turn_started.wait(4.0)
                    _http_json(
                        url,
                        "/api/test/run_text_turn",
                        {"text": "改成深色主题吧", "allow_chat": True, "auto_confirm": True, "wait_settled": False},
                    )
                    deadline = time.monotonic() + 4.0
                    while time.monotonic() < deadline and len(orca.send_records) < 2:
                        time.sleep(0.03)
                    assert len(orca.send_records) == 2, orca.send_records
                    assert orca.send_records[1]["has_now"] is True, orca.send_records
                    orca.finish_now()
                    page.wait_for_function(
                        "() => window.__ORCA_VOICE_DEBUG__.getSnapshot().turnResult.includes('改成深色主题了')",
                        timeout=8000,
                    )

                    # Final strict isolation audit
                    tele_final = _http_json(url, "/api/test/telemetry")
                    assert tele_final["winmm_enumerate_calls"] == 0 and tele_final["winmm_open_calls"] == 0, tele_final
                    assert tele_final["real_mic_opens"] == 0, tele_final
                    assert tele_final["progress_query_bypasses"] >= 1, tele_final
                    assert tele_final["progress_milestones_spoken"] >= 1, tele_final
                    assert tele_final["steered_turns"] >= 1, tele_final
                finally:
                    browser.close()
        finally:
            exit_evt.set()
            srv_thread.join(timeout=8.0)
            breeze.stop()

    assert not console_errors, f"Browser console/page errors: {console_errors}"
    assert hashlib.sha256(REAL_PRESETS_PATH.read_bytes()).hexdigest() == presets_sha_before, "presets.json modified!"
    print(
        "Browser E2E passed: v17 cfg_scale mode toggle, audio-player burst anti-misjudgment, <=500 single-pass TTS, "
        "intent-bucketed filler, progress observer 4 gates, progress-query bypass (0 --now) + background delivery, "
        "and requirement-change --now steer; 0 WinMM, 0 console errors."
    )


def main() -> int:
    test_unit_presets_cfg_scale_and_single_pass_boundary()
    test_unit_intent_filler_and_progress_gates()
    test_browser_e2e_v17_stutter_and_progress()
    print("ALL STEP 9 V17 STUTTER & PROGRESS COMPANION REGRESSION CHECKS PASSED.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
