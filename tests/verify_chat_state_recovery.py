"""Regression suite for missing `agent read` state deadlock and safe dedicated-chat rotation.

Strictly isolated: 0 WinMM calls, 0 console errors, 0 real Chat sends, 0 Breeze synthesis POSTs.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import re
import sys
import tempfile
import threading
from unittest.mock import patch

sys.dont_write_bytecode = True

from playwright.sync_api import sync_playwright

_TESTS_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _TESTS_DIR.parent
for _p in (str(_REPO_ROOT), str(_TESTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from relay_bridge import CompanionOrca, FakeStubMicrophone, proto_relay
from server import CompanionServer
from verify_conversation_breeze import fixture, request

ROOT = Path(__file__).resolve().parent.parent
PROMPT_TEXT = "哈喽哈喽能回答我一下吗"
NEW_CHAT_ID = "11112222-3333-4444-5555-666677778888"
BAD_CHAT_ID = "99998888-7777-6666-5555-444433332222"


class MissingStateStubOrca(CompanionOrca):
    """Simulates Orca 1.4.320 `agent read` omitting `state` after an unanswered trailing user turn."""

    def __init__(self, *, chat_state_path: Path | None = None, auto_rotate: bool = False):
        self.worktree_id = proto_relay.WORKTREE
        self.chat_state_path = chat_state_path
        self.auto_rotate = auto_rotate
        self.chat_id = self._load_bound_chat_id()
        self.rid = "a1b2c3d4-1111-2222-3333-444455556666"
        self.sent: list[tuple[str, str]] = []
        self.launched_argvs: list[list[str]] = []
        self.show_state = "done"
        self.read_before_state = None  # Omitted key, exactly like live Orca after unanswered turn
        self.read_after_state = "done"
        self.limited = False
        self.closed_old_chat = False
        self.launch_bad_worktree = False
        self.chats: dict[str, list[dict[str, str]]] = {
            proto_relay.CHAT: [
                {"kind": "message", "role": "user", "text": "旧问句"},
                {"kind": "message", "role": "assistant", "text": "旧回答"},
                {"kind": "message", "role": "user", "text": "哈喽哈喽你好能回答我一下吗"},  # Trailing unanswered user turn
            ]
        }

    def call(self, args, _spawn, _event, _name, *_opts, **_kw):
        assert args[0] == "agent", args
        cmd = args[1]

        if cmd == "launch":
            assert args == [
                "agent",
                "launch",
                "--agent",
                "codex",
                "--worktree",
                "id:" + proto_relay.WORKTREE,
                "--surface",
                "chat",
            ], f"Unexpected launch argv: {args}"
            self.launched_argvs.append(list(args))
            cid = BAD_CHAT_ID if self.launch_bad_worktree else NEW_CHAT_ID
            self.chats.setdefault(cid, [])
            return {
                "launch": {
                    "outcome": {
                        "kind": "structured",
                        "handle": "orca_session_id:" + cid,
                    }
                }
            }

        if cmd == "show":
            sess = args[2]
            assert sess.startswith("orca_session_id:"), args
            cid = sess[len("orca_session_id:") :]
            if cid == proto_relay.CHAT and self.closed_old_chat:
                return {"kind": "chat", "orcaSessionId": cid, "places": []}
            wt = "other-repo::C:\\unrelated\\Home" if (cid == BAD_CHAT_ID and self.launch_bad_worktree) else proto_relay.WORKTREE
            return {
                "kind": "chat",
                "orcaSessionId": cid,
                "places": [
                    {
                        "kind": "chat",
                        "orcaSessionId": cid,
                        "worktreeId": wt,
                        "hostId": "local",
                        "state": self.show_state,
                    }
                ],
            }

        if cmd == "read":
            sess = args[2]
            assert args[3:] == ["--limit", "100"], args
            cid = sess[len("orca_session_id:") :]
            entries = list(self.chats.get(cid, []))
            is_after = any(s_cid == cid for s_cid, _ in self.sent)
            resp = {
                "orcaSessionId": cid,
                "kind": "chat",
                "agent": "codex",
                "source": "chat",
                "entries": entries,
                "limited": self.limited if cid == proto_relay.CHAT else False,
            }
            st = self.read_after_state if is_after else self.read_before_state
            if st is not None:
                resp["state"] = st
            return resp

        if cmd == "send":
            sess = args[2]
            assert args[3] == "--text" and len(args) == 5, args
            cid = sess[len("orca_session_id:") :]
            wire = args[4]
            self.sent.append((cid, json.loads(wire.split("对话 JSON：", 1)[1])))
            marker = re.search(r"VOICE-[0-9a-f]{32}", wire)[0]
            self.chats.setdefault(cid, []).extend(
                [
                    {"kind": "message", "role": "user", "text": wire},
                    {"kind": "message", "role": "assistant", "text": marker + "\n你好，我听到了，现在一切正常。"},
                ]
            )
            return {
                "status": "accepted",
                "receipt": {
                    "kind": "chat",
                    "orcaSessionId": cid,
                    "requestId": self.rid,
                    "delivery": "admitted_submitted",
                },
            }

        if cmd == "wait":
            assert args[2:] == [self.rid, "--timeout", "35"], args
            cid = self.sent[-1][0]
            return {
                "requestId": self.rid,
                "orcaSessionId": cid,
                "status": "done",
                "turn": "own",
                "outcome": "success",
            }

        raise AssertionError(f"Unhandled args: {args}")


def test_unit_state_and_rotation():
    noop = lambda *_, **__: None

    # 1. Omitted `state` in `before` (exact repro of live Entry #41 bug) -> MUST succeed.
    orca = MissingStateStubOrca()
    reply = orca.question(PROMPT_TEXT, None, noop)
    assert reply == "你好，我听到了，现在一切正常。", reply
    assert orca.sent == [(proto_relay.CHAT, PROMPT_TEXT)]

    # 2. Omitted `state` in BOTH `before` and `after` while `show` says `done` -> MUST succeed.
    orca2 = MissingStateStubOrca()
    orca2.read_before_state = None
    orca2.read_after_state = None
    reply2 = orca2.question(PROMPT_TEXT, None, noop)
    assert reply2 == "你好，我听到了，现在一切正常。", reply2

    # 3. Explicit non-idle `read.state` ("working" or "") -> MUST still reject with 0 sends.
    for bad_state in ("working", "waiting", ""):
        orca_busy = MissingStateStubOrca()
        orca_busy.read_before_state = bad_state
        try:
            orca_busy.question(PROMPT_TEXT, None, noop)
            raise AssertionError(f"Expected Quiet for read.state={bad_state!r}")
        except proto_relay.Quiet:
            pass
        assert orca_busy.sent == [], f"Should not send when read.state={bad_state!r}"

    # 4. Omitted `after.state` while `show` says `working` -> MUST reject playback.
    orca_after_busy = MissingStateStubOrca()
    orca_after_busy.read_after_state = None
    orig_call = orca_after_busy.call

    def call_after_working(args, *rest):
        if args[:2] == ["agent", "show"] and orca_after_busy.sent:
            orca_after_busy.show_state = "working"
        return orig_call(args, *rest)

    orca_after_busy.call = call_after_working
    try:
        orca_after_busy.question(PROMPT_TEXT, None, noop)
        raise AssertionError("Expected Quiet when after.state is None and show.state is working")
    except proto_relay.Quiet:
        pass

    # 5. Safe auto-rotation on cap reached (99 entries or limited=True), persistence, and reload.
    with tempfile.TemporaryDirectory() as td:
        state_path = Path(td) / "dedicated-voice-chat.json"
        orca_rot = MissingStateStubOrca(chat_state_path=state_path, auto_rotate=True)
        orca_rot.chats[proto_relay.CHAT] = [{"kind": "message", "role": "user", "text": f"m{i}"} for i in range(99)]
        new_id = orca_rot.rotate_chat(None, noop, reason="entries_99")
        assert new_id == NEW_CHAT_ID and orca_rot.chat_id == NEW_CHAT_ID
        assert len(orca_rot.launched_argvs) == 1
        saved = json.loads(state_path.read_text(encoding="utf-8"))
        assert saved["chat_id"] == NEW_CHAT_ID and saved["worktree_id"] == proto_relay.WORKTREE

        # Reloading honors saved chat_id ONLY when worktree_id matches Orca-Voice-Relay-TEST
        reloaded = MissingStateStubOrca(chat_state_path=state_path, auto_rotate=True)
        assert reloaded.chat_id == NEW_CHAT_ID

        # Tampered worktree_id in state file MUST be ignored and fall back to proto_relay.CHAT
        state_path.write_text(
            json.dumps({"chat_id": BAD_CHAT_ID, "worktree_id": "hijacked::C:\\Users\\Home"}),
            encoding="utf-8",
        )
        tampered = MissingStateStubOrca(chat_state_path=state_path, auto_rotate=True)
        assert tampered.chat_id == proto_relay.CHAT

        # Launch returning a chat outside Orca-Voice-Relay-TEST MUST fail closed and keep old binding
        orca_bad = MissingStateStubOrca(chat_state_path=state_path, auto_rotate=True)
        orca_bad.launch_bad_worktree = True
        try:
            orca_bad.rotate_chat(None, noop, reason="limited")
            raise AssertionError("Expected RuntimeError for mismatched worktreeId")
        except RuntimeError as exc:
            assert "隔离工作区" in str(exc), exc
        assert orca_bad.chat_id == proto_relay.CHAT

    print("Unit tests passed: omitted read.state recovery, explicit busy rejection, safe worktree-locked rotation.")


def test_browser_f8_and_preflight_rotation():
    with tempfile.TemporaryDirectory() as td, fixture() as (breeze, modes, hits), sync_playwright() as pw:
        state_path = Path(td) / "dedicated-voice-chat.json"
        prefs = Path(td) / "mode.json"
        prefs.write_text('{"ordinary_chat":true,"auto_send_on_release":true}', encoding="utf-8")
        presets = Path(td) / "presets.json"
        presets.write_text(
            '{"active_id":"fixed","presets":[{"id":"fixed","name":"Test","voice_id":"f05_taiwan_sweet"}]}',
            encoding="utf-8",
        )
        modes["/v1/voices"] = "missing"  # Prevents any TTS POST while verifying full chat attribution

        class StubASR:
            def transcribe(self, _samples):
                return PROMPT_TEXT

        orca = MissingStateStubOrca(chat_state_path=state_path, auto_rotate=True)
        holder = {}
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
                breeze_base_url=breeze,
            )
            srv.bridge.asr = StubASR()
            srv.bridge.orca = orca
            holder["server"] = srv
            runner = await srv.start()
            ready.set()
            await asyncio.to_thread(exit_.wait)
            srv.bridge.shutdown()
            await runner.cleanup()

        thread = threading.Thread(target=lambda: asyncio.run(run()), daemon=True)
        browser = pw.chromium.launch(channel="msedge", headless=True)
        errors: list[str] = []
        with patch.object(FakeStubMicrophone, "close", return_value=b"\x00\x00" * 8000):
            thread.start()
            assert ready.wait(8)
            url = f"http://127.0.0.1:{holder['server'].actual_port}"
            try:
                status = request(url, "/api/status")
                assert status["backend_version"] >= 7, status
                assert status["auto_send_on_release"] is True
                assert status["dedicated_chat_id"] == proto_relay.CHAT

                page = browser.new_page()
                page.on("pageerror", lambda e: errors.append(str(e)))
                page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
                page.goto(url)
                page.wait_for_function("document.querySelector('#chat-mode-badge').textContent === '普通对话 · 松手发送'")

                # Case A: F8 hold/release when `agent read` omits `state` (live bug repro) -> succeeds!
                page.keyboard.down("F8")
                page.wait_for_function("document.querySelector('#state-pill').dataset.state === 'recording'")
                page.keyboard.up("F8")
                page.wait_for_function("document.querySelector('#state-pill').dataset.state === 'error'")
                assert page.locator("#turn-result").inner_text() == "你好，我听到了，现在一切正常。"
                assert orca.sent == [(proto_relay.CHAT, PROMPT_TEXT)]

                # Case B: Simulate old chat hitting 100-entry cap (`limited=True`) -> preflight auto-rotates & sends to NEW_CHAT_ID!
                orca.limited = True
                page.keyboard.down("F8")
                page.wait_for_function("document.querySelector('#state-pill').dataset.state === 'recording'")
                page.keyboard.up("F8")
                page.wait_for_function("document.querySelector('#state-pill').dataset.state === 'error'")
                assert page.locator("#turn-result").inner_text() == "你好，我听到了，现在一切正常。"
                assert orca.chat_id == NEW_CHAT_ID
                assert orca.sent[-1] == (NEW_CHAT_ID, PROMPT_TEXT)
                assert request(url, "/api/status")["dedicated_chat_id"] == NEW_CHAT_ID

                # Case C: Explicit `read.state == "working"` -> rejected as `chat_busy`, 0 extra sends!
                before_count = len(orca.sent)
                orca.read_before_state = "working"
                orca.read_after_state = "working"
                page.keyboard.down("F8")
                page.wait_for_function("document.querySelector('#state-pill').dataset.state === 'recording'")
                page.keyboard.up("F8")
                page.wait_for_function("window.__ORCA_VOICE_DEBUG__.getSnapshot().reasonCode === 'chat_busy'")
                assert len(orca.sent) == before_count

                t = request(url, "/api/test/telemetry")
                assert not t["tts_requests"]
                assert t["winmm_open_calls"] == 0 and t["winmm_enumerate_calls"] == 0 and t["real_mic_opens"] == 0
            finally:
                browser.close()
                exit_.set()
                thread.join(8)

        assert not thread.is_alive() and not errors, errors
        assert all(method == "GET" for method, *_ in hits), hits

    print("Browser F8 regression passed: omitted read.state fixed, cap auto-rotation verified, busy blocked; 0 WinMM, 0 console errors.")


def main():
    test_unit_state_and_rotation()
    test_browser_f8_and_preflight_rotation()


if __name__ == "__main__":
    main()
