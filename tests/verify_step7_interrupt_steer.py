"""Isolated unit & Playwright regression tests for v15 (backend_version=15):
1. Live Interrupt-Steer (`--now`) in Full Orca Agent Command Mode:
   - When the target session is already `working`, interrupting immediately sends
     `orca agent send <session_id> --text <new_text> --now --json` instead of rejecting as busy.
   - Preserves strict busy/queued rejection in isolated pure-chat mode (`CompanionOrca.question`).
2. Correct handling of `orca agent wait` `shared` (exit code 1):
   - Exercises real `CompanionOrca.call()` parsing on exit code 1 `shared` payloads (both `ok:true`
     and `ok:false` error forms) without erroring or silently dropping.
   - Polls `orca agent show <session_id>` until the steered turn completes (`done`/`idle`), and
     immediately aborts polling when superseded by a newer generation.
3. Pure Latest-Wins + Strict User-Entry Index & Text Anchor:
   - Old generations are silently suppressed (0 TTS playback, 0 Orca window switches, 0 stale UI).
   - Double rapid interrupt (U1 -> U2 -> U3) emits ONLY U3's final reply.
   - Strict user-ordinal + entry-index + text anchor prevents old-reply crosstalk even across
     in-flight tool mutations, duplicate user texts, and rolling 100-entry `limited=True` windows.
4. Strict Isolation:
   - NEVER calls real `orca` CLI or sends any message to real `bot:parasite` or `agent 开发`.
   - Asserts 0 WinMM calls, 0 real mic opens, 0 console/page errors, presets.json SHA-256 unchanged.
"""

from __future__ import annotations

import asyncio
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

sys.dont_write_bytecode = True

from playwright.sync_api import sync_playwright

_TESTS_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _TESTS_DIR.parent
for _p in (str(_REPO_ROOT), str(_TESTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from chat_backends import RequestAbortedError
from orca_targets import DEFAULT_BOT_NAME, PRIMARY_BOT_NAME
from relay_bridge import (
    CompanionOrca,
    extract_command_reply,
    extract_command_reply_with_meta,
    proto_relay,
)
from server import CompanionServer, _make_sine_pcm

PROJECT_DIR = Path(__file__).resolve().parent.parent
REAL_PRESETS_PATH = PROJECT_DIR / "presets.json"
VOICE_ID = "v15_steer_voice"
PARASITE_BOT_SID = "15151515-1111-2222-3333-444444444444"
PARASITE_BOT_WT = "folder:parasite-v15-wt"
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
    """In-process loopback Breeze mock recording every spoken TTS text sent by the backend."""

    def __init__(self, voice_id: str = VOICE_ID):
        self.voice_id = voice_id
        self.speech_texts: List[str] = []
        self._lock = threading.Lock()
        self._pcm = _make_sine_pcm(240.0, 220, 24000, 0.25)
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
                marker = 'name="text"\r\n\r\n'
                text_val = ""
                if marker in body:
                    text_val = body.split(marker, 1)[1].split("\r\n--", 1)[0]
                with parent._lock:
                    parent.speech_texts.append(text_val)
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


class _StubSteerOrca(CompanionOrca):
    """Realistic offline stub overriding `run()` so real `CompanionOrca.call()` executes!

    Simulates:
    - Real `--environment local --json` CLI invocation checking (0 real subprocesses).
    - Long-running initial turn (`working`) held open until a `--now` steer arrives or release event fires.
    - `agent send ... --now` returning `accepted` and `agent wait` returning exit code 1 with `status: "shared"`.
    - `agent show` returning `working` for a configurable number of polls before transitioning to `done`.
    - Full transcript history with obsolete prior-turn output + strictly post-anchor steered reply.
    """

    def __init__(self, *, shared_ok_false_mode: bool = False):
        super().__init__(
            chat_state_path=None,
            auto_rotate=False,
            show_poll_interval_s=0.05,
            read_retry_delay_s=0.04,
        )
        self.shared_ok_false_mode = shared_ok_false_mode
        self._lock = threading.Lock()
        self.state = "done"
        self.history: List[Dict[str, Any]] = [
            {"kind": "message", "role": "user", "text": "热身问题"},
            {"kind": "message", "role": "assistant", "text": "热身回答"},
        ]
        self.send_records: List[Dict[str, Any]] = []
        self.wait_records: List[Dict[str, Any]] = []
        self.show_poll_count = 0
        self.rid_seq = 0
        self._rid_meta: Dict[str, Dict[str, Any]] = {}
        self.turn_finish_event = threading.Event()
        self.first_turn_started = threading.Event()
        self.second_turn_polling = threading.Event()
        self.planned_final_reply: str = ""
        self.planned_old_turn_prefix: List[Dict[str, Any]] = []
        self.polls_before_done: int = 2
        self._polls_remaining: int = 0
        self._final_written: bool = False

    def reset_scenario(
        self,
        *,
        planned_final_reply: str,
        planned_old_turn_prefix: Optional[List[Dict[str, Any]]] = None,
        polls_before_done: int = 2,
        hold_open_until_release: bool = True,
    ) -> None:
        with self._lock:
            self.state = "done"
            self.planned_final_reply = planned_final_reply
            self.planned_old_turn_prefix = list(planned_old_turn_prefix or [])
            self.polls_before_done = polls_before_done
            self._polls_remaining = polls_before_done
            self._final_written = False
            self.send_records.clear()
            self.wait_records.clear()
            self.show_poll_count = 0
            self.first_turn_started.clear()
            self.second_turn_polling.clear()
            if hold_open_until_release:
                self.turn_finish_event.clear()
            else:
                self.turn_finish_event.set()

    def release_turn_completion(self) -> None:
        self.turn_finish_event.set()

    def run(self, args, _spawn, event, name, timeout=12):
        # Strictly verify real CompanionOrca.call() appended --environment local --json
        assert args[-3:] == ["--environment", "local", "--json"], args
        core = args[:-3]
        assert core[0] == "agent", core
        cmd = core[1]
        event("cli", name=name, ms=1.0)

        if cmd == "show":
            cid = core[2][len("orca_session_id:") :]
            with self._lock:
                if name == "show" and self.state == "working":
                    self.show_poll_count += 1
                    if len(self.send_records) >= 2:
                        self.second_turn_polling.set()
                    if self.turn_finish_event.is_set():
                        if self._polls_remaining > 0:
                            self._polls_remaining -= 1
                        if self._polls_remaining <= 0:
                            if not self._final_written:
                                self.history.append(
                                    {"kind": "message", "role": "assistant", "text": self.planned_final_reply}
                                )
                                self._final_written = True
                            self.state = "done"
                cur_state = self.state
            wt = PARASITE_BOT_WT if cid == PARASITE_BOT_SID else self.worktree_id
            payload = {
                "ok": True,
                "result": {
                    "kind": "chat",
                    "orcaSessionId": cid,
                    "places": [
                        {
                            "kind": "chat",
                            "orcaSessionId": cid,
                            "worktreeId": wt,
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
            assert core[3] == "--text", core
            wire = core[4]
            has_now = "--now" in core[5:]
            with self._lock:
                was_working = self.state == "working"
                self.rid_seq += 1
                rid = f"15151515-aaaa-bbbb-cccc-{self.rid_seq:012d}"
                if was_working:
                    # Simulate prior turn emitting obsolete intermediate output BEFORE the steered user entry
                    if self.planned_old_turn_prefix:
                        self.history.extend(self.planned_old_turn_prefix)
                        self.planned_old_turn_prefix = []
                    self.history.append({"kind": "message", "role": "user", "text": wire})
                    delivery = "admitted_steered" if has_now else "admitted_queued"
                else:
                    self.state = "working"
                    self.history.append({"kind": "message", "role": "user", "text": wire})
                    self.history.append({"kind": "tool", "name": "search_web", "state": "running"})
                    delivery = "admitted_submitted"
                rec = {
                    "cid": cid,
                    "text": wire,
                    "has_now": has_now,
                    "was_working": was_working,
                    "rid": rid,
                    "delivery": delivery,
                    "argv": list(core),
                }
                self.send_records.append(rec)
                self._rid_meta[rid] = rec
                if len(self.send_records) == 1:
                    self.first_turn_started.set()
            payload = {
                "ok": True,
                "result": {
                    "status": "accepted",
                    "receipt": {
                        "kind": "chat",
                        "orcaSessionId": cid,
                        "requestId": rid,
                        "delivery": delivery,
                    },
                },
            }
            return 0, json.dumps(payload, ensure_ascii=False)

        if cmd == "wait":
            rid = core[2]
            with self._lock:
                meta = dict(self._rid_meta[rid])
            if meta["has_now"] or meta["was_working"]:
                # Simulate real Orca CLI behavior: `--now` steer joins the running turn -> wait exits 1 with `shared`!
                self.wait_records.append({"rid": rid, "exit_code": 1, "status": "shared"})
                if self.shared_ok_false_mode:
                    payload = {
                        "ok": False,
                        "error": {
                            "code": "shared",
                            "message": "message joined an active turn (shared)",
                            "requestId": rid,
                            "orcaSessionId": meta["cid"],
                        },
                    }
                else:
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

            # Initial turn's wait blocks until the turn finishes (or caller's alive() cancels it!)
            self.turn_finish_event.wait(timeout=6.0)
            self.wait_records.append({"rid": rid, "exit_code": 0, "status": "done"})
            with self._lock:
                # Mutate in-flight tool state just like real Orca
                for e in self.history:
                    if e.get("kind") == "tool" and e.get("state") == "running":
                        e["state"] = "completed"
                if not self._final_written and len(self.send_records) == 1:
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

        raise AssertionError(f"Unexpected stub CLI command: {args}")


def test_unit_strict_user_anchor_and_no_crosstalk() -> None:
    # 1. Mid-turn --now steer with mutated tool state + obsolete old-turn reply BEFORE new user entry
    before_steer = {
        "limited": False,
        "entries": [
            {"kind": "message", "role": "user", "text": "热身问题"},
            {"kind": "message", "role": "assistant", "text": "热身回答"},
            {"kind": "message", "role": "user", "text": "帮我查北京天气"},
            {"kind": "tool", "name": "search_web", "state": "running"},
        ],
    }
    after_steer = {
        "limited": False,
        "entries": [
            {"kind": "message", "role": "user", "text": "热身问题"},
            {"kind": "message", "role": "assistant", "text": "热身回答"},
            {"kind": "message", "role": "user", "text": "帮我查北京天气"},
            {"kind": "tool", "name": "search_web", "state": "completed"},
            {"kind": "message", "role": "assistant", "text": "北京今天晴，零下 2 度。（旧轮过时回复）"},
            {"kind": "message", "role": "user", "text": "不用了改成查上海天气"},
            {"kind": "tool", "name": "search_web", "state": "completed"},
            {"kind": "message", "role": "assistant", "text": "NO_REPLY"},
            {"kind": "message", "role": "assistant", "text": "上海今天多云，气温 16 度。"},
        ],
    }
    meta = extract_command_reply_with_meta(before_steer, after_steer, "不用了改成查上海天气")
    assert meta["reply"] == "上海今天多云，气温 16 度。", meta
    assert meta["anchor_user_ordinal"] == 2 and meta["anchor_entry_index"] == 5, meta

    # 2. Anti-crosstalk: new user message present, old turn replied, new turn has NO reply yet -> MUST raise Quiet!
    after_no_new_reply = {
        "limited": False,
        "entries": [
            {"kind": "message", "role": "user", "text": "帮我查北京天气"},
            {"kind": "message", "role": "assistant", "text": "北京今天晴。"},
            {"kind": "message", "role": "user", "text": "改成查上海天气"},
        ],
    }
    try:
        extract_command_reply(
            {"limited": False, "entries": [{"kind": "message", "role": "user", "text": "帮我查北京天气"}]},
            after_no_new_reply,
            "改成查上海天气",
        )
        raise AssertionError("Must raise Quiet when steered user message has no assistant reply yet")
    except proto_relay.Quiet:
        pass

    # 3. Duplicate prompt text: MUST NOT match the pre-send user entry or return its old reply!
    before_dup = {
        "limited": False,
        "entries": [
            {"kind": "message", "role": "user", "text": "查天气"},
            {"kind": "message", "role": "assistant", "text": "昨天的旧天气"},
        ],
    }
    after_dup_pending = {
        "limited": False,
        "entries": [
            {"kind": "message", "role": "user", "text": "查天气"},
            {"kind": "message", "role": "assistant", "text": "昨天的旧天气"},
            {"kind": "message", "role": "user", "text": "查天气"},
        ],
    }
    try:
        extract_command_reply(before_dup, after_dup_pending, "查天气")
        raise AssertionError("Duplicate prompt without new reply must raise Quiet, never repeat old reply")
    except proto_relay.Quiet:
        pass
    after_dup_done = {
        "limited": False,
        "entries": after_dup_pending["entries"] + [{"kind": "message", "role": "assistant", "text": "今天的最新天气"}],
    }
    meta_dup = extract_command_reply_with_meta(before_dup, after_dup_done, "查天气")
    assert meta_dup["reply"] == "今天的最新天气" and meta_dup["anchor_user_ordinal"] == 1, meta_dup

    # 4. Old turn U1 cannot steal newer turn U2's reply when history is [U0, A0, U1, U2, A2]
    before_u1 = {
        "limited": False,
        "entries": [
            {"kind": "message", "role": "user", "text": "U0"},
            {"kind": "message", "role": "assistant", "text": "A0"},
        ],
    }
    after_u1_u2 = {
        "limited": False,
        "entries": [
            {"kind": "message", "role": "user", "text": "U0"},
            {"kind": "message", "role": "assistant", "text": "A0"},
            {"kind": "message", "role": "user", "text": "U1"},
            {"kind": "message", "role": "user", "text": "U2"},
            {"kind": "message", "role": "assistant", "text": "A2"},
        ],
    }
    try:
        extract_command_reply(before_u1, after_u1_u2, "U1")
        raise AssertionError("U1 must not steal U2's assistant reply A2")
    except proto_relay.Quiet:
        pass
    assert extract_command_reply(before_u1, after_u1_u2, "U2") == "A2"

    # 5. Rolling 100-entry limited=True window with mutated trailing tool + --now steer
    old_99 = [
        {"kind": "message", "role": "user" if i % 2 == 0 else "assistant", "text": f"msg-{i}"}
        for i in range(99)
    ]
    before_100 = {
        "limited": True,
        "entries": old_99 + [{"kind": "tool", "name": "read_file", "state": "running"}],
    }
    after_100 = {
        "limited": True,
        "entries": old_99[3:]
        + [
            {"kind": "tool", "name": "read_file", "state": "completed"},
            {"kind": "message", "role": "assistant", "text": "旧轮中间回复"},
            {"kind": "message", "role": "user", "text": "改成只总结结论"},
            {"kind": "message", "role": "assistant", "text": "最终结论：全部通过。"},
        ],
    }
    assert extract_command_reply(before_100, after_100, "改成只总结结论") == "最终结论：全部通过。"

    print("Unit test passed: strict user-entry ordinal + text anchor prevents all old-reply crosstalk.")


def test_unit_wait_shared_exit_code_1_and_cancellable_poll() -> None:
    # Test BOTH ok=true and ok=false exit-code-1 `shared` JSON shapes through REAL CompanionOrca.call()
    for ok_false_mode in (False, True):
        orca = _StubSteerOrca(shared_ok_false_mode=ok_false_mode)
        orca.reset_scenario(
            planned_final_reply="转向后的最新回复：深圳 24 度。",
            planned_old_turn_prefix=[
                {"kind": "message", "role": "assistant", "text": "旧轮废话不应该被读取。"},
            ],
            polls_before_done=2,
            hold_open_until_release=True,
        )
        # Put session into active `working` state as if Turn 1 is running
        orca.state = "working"
        orca.history.append({"kind": "message", "role": "user", "text": "旧指令：查北京"})
        orca.history.append({"kind": "tool", "name": "search_web", "state": "running"})
        orca.release_turn_completion()

        events: List[Tuple[str, Dict[str, Any]]] = []
        reply = orca.command_turn(
            "新指令：改查深圳",
            None,
            lambda et, **kw: events.append((et, kw)),
            session_id=PARASITE_BOT_SID,
            worktree_id=PARASITE_BOT_WT,
            target_label="parasite",
            alive=lambda: True,
        )
        assert reply == "转向后的最新回复：深圳 24 度。", reply
        assert len(orca.send_records) == 1 and orca.send_records[0]["has_now"] is True, orca.send_records
        assert orca.wait_records and orca.wait_records[0]["exit_code"] == 1 and orca.wait_records[0]["status"] == "shared"
        assert orca.show_poll_count >= 2, orca.show_poll_count
        assert any(et == "wait_shared" for et, _ in events), events
        assert any(et == "reply_anchored" and kw.get("steered") and kw.get("was_shared") for et, kw in events), events

    # Test cancellation mid-shared-poll when a newer generation interrupts
    orca_cancel = _StubSteerOrca()
    orca_cancel.reset_scenario(
        planned_final_reply="不应返回",
        polls_before_done=20,
        hold_open_until_release=True,
    )
    orca_cancel.state = "working"
    orca_cancel.history.append({"kind": "message", "role": "user", "text": "旧指令"})
    alive_flag = {"ok": True}

    def _on_ev(et: str, **kw: Any) -> None:
        if et == "shared_poll" and kw.get("poll_count", 0) >= 2:
            alive_flag["ok"] = False

    try:
        orca_cancel.command_turn(
            "中途会被再次打断的指令",
            None,
            _on_ev,
            session_id=PARASITE_BOT_SID,
            worktree_id=PARASITE_BOT_WT,
            target_label="parasite",
            alive=lambda: alive_flag["ok"],
        )
        raise AssertionError("Expected RequestAbortedError when alive() flips False during shared poll")
    except RequestAbortedError:
        pass

    # Verify isolated pure-chat mode (`question()`) STILL strictly rejects busy (`working`) with 0 sends!
    orca_iso = _StubSteerOrca()
    orca_iso.state = "working"
    try:
        orca_iso.question("普通纯聊问题？", None, lambda *_a, **_kw: None)
        raise AssertionError("Isolated pure-chat mode must still reject busy sessions!")
    except proto_relay.Quiet:
        pass
    assert len(orca_iso.send_records) == 0, orca_iso.send_records

    print("Unit test passed: real CompanionOrca.call() exit=1 shared handling, cancellable show poll, and isolated busy guard.")


def test_browser_e2e_interrupt_steer_and_double_interrupt() -> None:
    presets_before_sha = hashlib.sha256(REAL_PRESETS_PATH.read_bytes()).hexdigest()
    breeze = _StubBreezeServer(voice_id=VOICE_ID)
    breeze.start()

    switch_calls: List[Dict[str, Any]] = []
    restore_calls: List[Dict[str, Any]] = []

    with tempfile.TemporaryDirectory(prefix="parasite-v15-e2e-") as tmp:
        tmp_path = Path(tmp)
        presets_path = tmp_path / "presets.json"
        presets_path.write_text(
            json.dumps(
                {
                    "active_id": "v15-preset",
                    "presets": [
                        {
                            "id": "v15-preset",
                            "name": "v15 测试音色",
                            "instruction": "Speak naturally in Mandarin.",
                            "voice_id": VOICE_ID,
                            "cfg_scale": 2.0,
                            "seed": 7,
                            "sample_text": "测试试听。",
                        }
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        policy_path = tmp_path / "conversation-mode.json"
        policy_path.write_text(
            json.dumps({"ordinary_chat": True, "auto_send_on_release": True}),
            encoding="utf-8",
        )
        target_cfg = tmp_path / "orca-target.json"
        orca = _StubSteerOrca()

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
                breeze_base_url=breeze.base_url,
                presets_path=presets_path,
                policy_path=policy_path,
                chat_config_path=tmp_path / "chat-backend.json",
                orca_target_config_path=target_cfg,
                orca_target_cli_runner=_StubDiscoveryCli(),
                auto_discover_orca_targets=True,
                allow_filler_warm=False,
                filler_cache_dir=tmp_path / "filler-cache",
                filler_config_path=tmp_path / "thinking-filler.json",
                vad_config_path=tmp_path / "continuous-vad.json",
                on_switch_to_orca=lambda p: (switch_calls.append(p) or {"switched": True, "mock": True}),
                on_restore_parasite=lambda p: (restore_calls.append(p) or {"restored": True, "mock": True}),
            )
            srv.bridge.orca = orca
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
            # 1. Verify /api/status v15 capabilities
            status = _http_json(url, "/api/status")
            assert status["backend_version"] >= 15, status
            assert status["orca_target"]["id"] == f"bot:{PRIMARY_BOT_NAME}", status["orca_target"]
            assert status["orca_command_mode"] is True
            steer_meta = status.get("interrupt_steer") or {}
            assert steer_meta.get("enabled") is True
            assert steer_meta.get("command_mode_now_steer") is True
            assert steer_meta.get("wait_shared_poll_supported") is True
            assert steer_meta.get("latest_wins_only") is True
            assert steer_meta.get("strict_user_anchor") is True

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
                    page.wait_for_function("() => window.__ORCA_VOICE_DEBUG__?.getSnapshot().backendVersion >= 15")

                    # ── E2E Scenario A: Single mid-turn interrupt -> --now steer -> wait shared (exit=1) ──
                    # Old turn has an obsolete ::orca-visual deliverable that MUST NOT be spoken or trigger window switch!
                    orca.reset_scenario(
                        planned_final_reply="今天上海多云，气温 16 度。",
                        planned_old_turn_prefix=[
                            {
                                "kind": "message",
                                "role": "assistant",
                                "text": "旧轮圣诞树已经生成！\n::orca-visual{file=\"obsolete-tree.html\" title=\"旧圣诞树\"}",
                            }
                        ],
                        polls_before_done=2,
                        hold_open_until_release=True,
                    )
                    breeze.speech_texts.clear()
                    switch_calls.clear()

                    # Launch Turn 1 asynchronously (will stay working inside wait)
                    r1 = _http_json(
                        url,
                        "/api/test/run_text_turn",
                        {"text": "帮我画一棵 3D 圣诞树", "allow_chat": True, "auto_confirm": True, "wait_settled": False},
                    )
                    g1 = r1["generation"]
                    assert orca.first_turn_started.wait(4.0), "Turn 1 did not reach stub send"

                    # While Turn 1 is actively working, interrupt with Turn 2!
                    r2 = _http_json(
                        url,
                        "/api/test/run_text_turn",
                        {
                            "text": "不用画圣诞树了，直接告诉我今天上海天气",
                            "allow_chat": True,
                            "auto_confirm": True,
                            "wait_settled": False,
                        },
                    )
                    g2 = r2["generation"]
                    assert g2 > g1
                    assert orca.second_turn_polling.wait(4.0), "Turn 2 did not enter shared show polling"

                    # Release the steered turn on stub Orca -> Turn 2 should extract steered reply & speak ONLY Turn 2!
                    orca.release_turn_completion()
                    page.wait_for_function(
                        "() => window.__ORCA_VOICE_DEBUG__.getSnapshot().turnResult.includes('今天上海多云，气温 16 度。')",
                        timeout=8000,
                    )
                    deadline = time.monotonic() + 5.0
                    while time.monotonic() < deadline and not breeze.speech_texts:
                        time.sleep(0.05)

                    assert len(orca.send_records) == 2, orca.send_records
                    assert orca.send_records[0]["has_now"] is False, orca.send_records[0]
                    assert orca.send_records[1]["has_now"] is True, orca.send_records[1]
                    assert "--now" in orca.send_records[1]["argv"], orca.send_records[1]["argv"]
                    assert any(w["exit_code"] == 1 and w["status"] == "shared" for w in orca.wait_records), orca.wait_records

                    # Old turn deliverable was COMPLETELY suppressed: 0 window switch, 0 old TTS!
                    assert len(switch_calls) == 0, f"Stale Turn 1 deliverable must NEVER switch Orca window: {switch_calls}"
                    spoken_a = " ".join(breeze.speech_texts)
                    assert "今天上海多云" in spoken_a and "16 度" in spoken_a, spoken_a
                    assert "圣诞树" not in spoken_a and "obsolete" not in spoken_a, spoken_a

                    # Stop local playback before Scenario B
                    page.keyboard.press("Escape")
                    page.wait_for_function("() => document.querySelector('#state-pill').dataset.state === 'stopped'")

                    # ── E2E Scenario B: Double rapid interrupt (U1 -> U2 -> U3) -> Pure Latest-Wins! ──
                    orca.reset_scenario(
                        planned_final_reply="深圳今天晴，气温 24 度。",
                        planned_old_turn_prefix=[
                            {
                                "kind": "message",
                                "role": "assistant",
                                "text": "旧轮中间网页：::orca-visual{file=\"stale-mid.html\" title=\"过时网页\"}",
                            }
                        ],
                        polls_before_done=2,
                        hold_open_until_release=True,
                    )
                    breeze.speech_texts.clear()
                    switch_calls.clear()

                    # U1 starts (idle -> normal send)
                    _http_json(
                        url,
                        "/api/test/run_text_turn",
                        {"text": "帮我查北京天气并生成报告", "allow_chat": True, "auto_confirm": True, "wait_settled": False},
                    )
                    assert orca.first_turn_started.wait(4.0)

                    # Interrupt #1 -> U2 (--now steer -> wait shared -> enters show poll)
                    _http_json(
                        url,
                        "/api/test/run_text_turn",
                        {"text": "改成查成都天气并画网页", "allow_chat": True, "auto_confirm": True, "wait_settled": False},
                    )
                    assert orca.second_turn_polling.wait(4.0)

                    # Interrupt #2 while U2 is polling show -> U3 (--now steer -> wait shared -> final winner!)
                    r3 = _http_json(
                        url,
                        "/api/test/run_text_turn",
                        {"text": "还是改成只说深圳气温吧", "allow_chat": True, "auto_confirm": True, "wait_settled": False},
                    )
                    g3 = r3["generation"]

                    # Wait until U3's --now send has landed on stub Orca, then release completion
                    deadline = time.monotonic() + 5.0
                    while time.monotonic() < deadline and len(orca.send_records) < 3:
                        time.sleep(0.03)
                    assert len(orca.send_records) == 3, orca.send_records
                    orca.release_turn_completion()

                    page.wait_for_function(
                        "() => window.__ORCA_VOICE_DEBUG__.getSnapshot().turnResult.includes('深圳今天晴，气温 24 度。')",
                        timeout=8000,
                    )
                    deadline = time.monotonic() + 5.0
                    while time.monotonic() < deadline and not breeze.speech_texts:
                        time.sleep(0.05)

                    # Verify exact send sequence: U1 (no --now), U2 (--now), U3 (--now)
                    assert [r["text"] for r in orca.send_records] == [
                        "帮我查北京天气并生成报告",
                        "改成查成都天气并画网页",
                        "还是改成只说深圳气温吧",
                    ], orca.send_records
                    assert [r["has_now"] for r in orca.send_records] == [False, True, True], orca.send_records

                    # Verify ONLY U3's final reply was spoken and displayed; 0 stale window switches!
                    snap_final = page.evaluate("() => window.__ORCA_VOICE_DEBUG__.getSnapshot()")
                    assert snap_final["generation"] == g3, snap_final
                    assert snap_final["turnResult"] == "深圳今天晴，气温 24 度。", snap_final
                    assert len(switch_calls) == 0, f"Stale U1/U2 deliverables must NEVER switch window: {switch_calls}"
                    spoken_b = " ".join(breeze.speech_texts)
                    assert "深圳今天晴" in spoken_b and "24 度" in spoken_b, spoken_b
                    assert "北京" not in spoken_b and "成都" not in spoken_b and "过时网页" not in spoken_b, spoken_b

                    # Verify telemetry counters & strict isolation
                    tele = _http_json(url, "/api/test/telemetry")
                    assert tele["winmm_enumerate_calls"] == 0 and tele["winmm_open_calls"] == 0, tele
                    assert tele["real_mic_opens"] == 0, tele
                    assert tele["steered_turns"] >= 3, tele
                    assert tele["shared_wait_turns"] >= 3, tele
                    assert tele["suppressed_stale_turns"] >= 2, tele
                    assert any(e.get("event") == "relay_wait_shared" for e in tele["events"]), tele["events"]
                    assert any(e.get("event") == "relay_reply_anchored" for e in tele["events"]), tele["events"]
                finally:
                    browser.close()
        finally:
            exit_evt.set()
            srv_thread.join(timeout=8.0)
            breeze.stop()

    assert not console_errors, f"Browser console/page errors: {console_errors}"
    assert hashlib.sha256(REAL_PRESETS_PATH.read_bytes()).hexdigest() == presets_before_sha, "presets.json modified!"
    print(
        "Browser E2E passed: v15 --now interrupt steer, wait shared(exit=1) show polling, "
        "old-turn suppression (0 TTS, 0 window switch), double-interrupt latest-wins; 0 WinMM, 0 console errors."
    )


def main() -> int:
    test_unit_strict_user_anchor_and_no_crosstalk()
    test_unit_wait_shared_exit_code_1_and_cancellable_poll()
    test_browser_e2e_interrupt_steer_and_double_interrupt()
    print("ALL STEP 7 V15 INTERRUPT-STEER REGRESSION CHECKS PASSED.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
