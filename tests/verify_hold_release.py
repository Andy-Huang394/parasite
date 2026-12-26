"""Browser F8 -> real WS/capture lifecycle -> deterministic ASR and Orca CLI boundary stubs."""
import asyncio
import json
from pathlib import Path
import sys
import re
import tempfile
import threading
import time
from unittest.mock import patch

from playwright.sync_api import sync_playwright
_TESTS_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _TESTS_DIR.parent
for _p in (str(_REPO_ROOT), str(_TESTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from relay_bridge import CompanionOrca, FakeStubMicrophone, proto_relay, speech_groups
from server import CompanionServer
from verify_conversation_breeze import fixture, request

ROOT = Path(__file__).resolve().parent.parent
POEM = "请朗诵杜甫的《绝句》"


class StubASR:
    text = POEM
    gate = None

    def transcribe(self, samples):
        assert samples.size == 8000
        if self.gate:
            entered, resume = self.gate
            entered.set()
            assert resume.wait(5), "test ASR resumed too late"
        return self.text


class StubOrca(CompanionOrca):
    def __init__(self):
        self.sent, self.entries = [], []
        self.busy = self.queued = False
        self.rid = "e201998e-4412-4412-4412-123456789abc"

    def call(self, args, _spawn, _event, _name, *_opts):
        assert args[0] == "agent"
        base = {"kind": "chat", "orcaSessionId": proto_relay.CHAT}
        if args[1] == "show":
            assert args[2:] == [proto_relay.SESSION]
            return {**base, "places": [{**base, "hostId": "local", "worktreeId": proto_relay.WORKTREE,
                     "state": "working" if self.busy else "idle"}]}
        if args[1] == "read":
            assert args[2:] == [proto_relay.SESSION, "--limit", "100"]
            return {**base, "source": "chat", "state": "done", "limited": False, "entries": list(self.entries)}
        if args[1] == "wait":
            assert args[2:] == [self.rid, "--timeout", "35"]
            return {**base, "requestId": self.rid, "status": "done", "turn": "own", "outcome": "success"}
        assert args[:4] == ["agent", "send", proto_relay.SESSION, "--text"] and len(args) == 5, args
        wire = args[4]
        self.sent.append(json.loads(wire.split("对话 JSON：", 1)[1]))
        marker = re.search(r"VOICE-[0-9a-f]{32}", wire)[0]
        self.entries.extend([{"kind": "message", "role": "user", "text": wire},
                             {"kind": "message", "role": "assistant", "text": marker + "\n两个黄鹂鸣翠柳。"}])
        return {"status": "accepted", "receipt": {**base, "requestId": self.rid,
                "delivery": "admitted_queued" if self.queued else "admitted_submitted"}}


def main():
    assert speech_groups("两个黄鹂鸣翠柳。窗含西岭千秋雪。") == ["两个黄鹂鸣翠柳。窗含西岭千秋雪。"]
    phrase = "上午九点十分出发，沿河走三点五公里。"
    groups = speech_groups(phrase * 16)
    assert len(groups) > 1 and ''.join(groups) == phrase * 16 and max(map(len,groups)) <= 140
    with tempfile.TemporaryDirectory() as td, fixture() as (breeze, modes, hits), sync_playwright() as pw:
        state, asr, orca = {}, StubASR(), StubOrca()
        prefs = Path(td) / "mode.json"
        prefs.write_text('{"ordinary_chat":true,"auto_send_on_release":true}', encoding="utf-8")
        presets = Path(td) / "presets.json"
        presets.write_text('{"active_id":"fixed","presets":[{"id":"fixed","name":"Test","voice_id":"f05_taiwan_sweet"}]}', encoding="utf-8")
        modes["/v1/voices"] = "missing"  # No synthesis. Distinct real reply attribution is tested by the StubOrca args/results.
        ready = threading.Event()
        exit_ = threading.Event()

        async def run():
            srv = CompanionServer(ROOT, fake_mic=True, skip_asr_warm=True, enable_test_hooks=True,
                                  policy_path=prefs, presets_path=presets, breeze_base_url=breeze)
            srv.bridge.asr, srv.bridge.orca = asr, orca
            state["server"] = srv
            runner = await srv.start()
            ready.set()
            await asyncio.to_thread(exit_.wait)
            srv.bridge.shutdown()
            await runner.cleanup()

        thread = threading.Thread(target=lambda: asyncio.run(run()), daemon=True)
        browser = pw.chromium.launch(channel="msedge", headless=True)
        errors = []
        with patch.object(FakeStubMicrophone, "close", return_value=b"\x00\x00" * 8000):
            thread.start()
            assert ready.wait(8)
            url = f"http://127.0.0.1:{state['server'].actual_port}"
            try:
                page = browser.new_page()
                page.add_init_script("""const NativeWs = window.WebSocket;
                    window.WebSocket = class extends NativeWs { constructor(...args) { super(...args); window.testSocket=this; } };""")
                page.on("pageerror", lambda e: errors.append(str(e)))
                page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
                page.goto(url)
                def wait_mode():
                    page.wait_for_function("document.querySelector('#chat-mode-badge').textContent === '普通对话 · 松手发送'")
                def wait_state(name):
                    page.wait_for_function("name => document.querySelector('#state-pill').dataset.state === name", arg=name)
                def wait_reason(reason):
                    page.wait_for_function("reason => window.__ORCA_VOICE_DEBUG__.getSnapshot().reasonCode === reason", arg=reason)
                def hold(text):
                    asr.text = text
                    page.keyboard.down("F8")
                    wait_state("recording")
                def up():
                    page.keyboard.up("F8")
                wait_mode()
                hold(POEM); up()
                page.evaluate("""() => { dispatchEvent(new KeyboardEvent('keyup',{key:'F8'}));
                    testSocket.send(JSON.stringify({type:'mic_up'})); testSocket.send(JSON.stringify({type:'mic_up'})); }""")
                wait_state("error")  # Voice fixture is missing, but the attributed result is visible.
                assert orca.sent == [POEM] and page.locator("#turn-result").inner_text() == "两个黄鹂鸣翠柳。"
                assert page.locator("#btn-confirm-chat").is_hidden()
                question = "为什么天上会有彩虹"
                hold(question); up(); wait_state("error")
                assert orca.sent == [POEM, question]
                hold("帮我运行 powershell 命令"); up(); wait_reason("blocked_external")
                hold(""); up(); wait_reason("empty_asr")
                hold(POEM)
                page.evaluate("dispatchEvent(new Event('blur'))"); up(); wait_state("stopped")
                hold(POEM); page.keyboard.press("Escape"); up(); wait_state("stopped")
                hold(POEM); page.evaluate("testSocket.close()"); 
                page.wait_for_function("window.testSocket.readyState === WebSocket.OPEN")
                up(); wait_mode()
                # Disconnect/blur while local ASR is blocked after keyup: late release cannot send.
                for cancel in ("dispatchEvent(new Event('blur'))", "testSocket.close()", None):
                    entered, resume = threading.Event(), threading.Event()
                    asr.gate = entered, resume
                    hold(POEM); up(); assert entered.wait(4)
                    if cancel is None:
                        page.keyboard.press("Escape")
                    else:
                        page.evaluate(cancel)
                    time.sleep(.15)
                    resume.set()
                    if cancel is None:
                        wait_state("stopped")
                    else:
                        page.wait_for_function("window.testSocket.readyState === WebSocket.OPEN")
                        wait_reason("chat_canceled")
                    asr.gate = None
                assert orca.sent == [POEM, question]
                orca.busy=True
                hold(POEM); up(); wait_reason("chat_busy")
                assert len(orca.sent) == 2
                orca.busy=False; orca.queued=True
                hold(POEM); up(); wait_reason("quiet")
                assert orca.sent == [POEM, question, POEM]
                assert page.locator("#turn-result").inner_text().find("不播回答") >= 0
                page.locator("#chk-allow-chat").uncheck()
                page.wait_for_function("document.querySelector('#chat-mode-badge').textContent === '仅本地指令'")
                hold(POEM); up(); wait_reason("chat_disabled")
                assert len(orca.sent) == 3
                t = request(url, "/api/test/telemetry")
                assert not t["tts_requests"] and t["winmm_open_calls"] == t["winmm_enumerate_calls"] == t["real_mic_opens"] == 0
            finally:
                browser.close()
                exit_.set()
                thread.join(8)
        assert not thread.is_alive() and not errors, errors
        assert all(method == "GET" for method, *_ in hits)
    print("F8/WS: one send per complete turn; duplicate keyup, blur, escape, disconnect, silence, privacy-off and dangerous text cannot send")
    print("Busy: no send; queued: no playback. 0 WinMM, 0 console errors, 0 real Chat and 0 synthesis requests.")


if __name__ == "__main__":
    main()
