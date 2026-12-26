"""Isolated unit & Playwright regression tests for v12 (backend_version=12):
  1. Target Bot / Session discovery, default auto-binding to 「agent 开发」 Home Chat,
     switching targets (other bot / workspace session / isolated pure-chat), refresh, and persistence.
  2. Full Agent Command Mode (1A): raw transcript sent verbatim without tool/network ban wrapper
     or VOICE-<token>; relaxed wait timeout; incremental reply attribution over rolling limited=True
     histories with tool events and NO_REPLY sentinels.
  3. Policy 2A safety boundary: ordinary queries, web search, code read/write, test runs, and
     subagent dispatch direct-send on F8 release; explicit high-risk destructive / external-broadcast
     commands (rm -rf / Remove-Item / 删目录 / git push --force / git reset --hard / 格式化磁盘 /
     清空数据库 / 发邮件 / 发 Slack 群消息) intercept into lightweight secondary confirmation.
  4. Spoken Sanitizer: Breeze TTS receives spoken-cleaned text (code blocks folded, Markdown/URLs/
     deep absolute paths stripped) while screen keeps the complete raw Markdown reply intact.

STRICT ISOLATION:
  - NEVER calls real `orca` CLI or sends any message to real 「agent 开发」!
  - Uses local stub Breeze server + stub Orca CLI + FakeStubMicrophone.
  - Asserts 0 WinMM calls, 0 real mic opens, 0 console/page errors.
"""

from __future__ import annotations

import asyncio
import http.server
import json
import math
from pathlib import Path
import struct
import sys
import tempfile
import threading
import time
from typing import Any, Dict, List, Tuple
from unittest.mock import patch
import urllib.request

sys.dont_write_bytecode = True

from playwright.sync_api import sync_playwright  # noqa: E402

_TESTS_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _TESTS_DIR.parent
for _p in (str(_REPO_ROOT), str(_TESTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from agent_command_policy import (  # noqa: E402
    CODE_BLOCK_SPOKEN_HINT,
    detect_high_risk_command,
    sanitize_for_speech,
    sanitize_for_speech_with_meta,
)
from orca_targets import (  # noqa: E402
    DEFAULT_BOT_NAME,
    ISOLATED_TARGET_ID,
    OrcaTargetManager,
)
from relay_bridge import (  # noqa: E402
    COMMAND_WAIT_TIMEOUT_S,
    CompanionOrca,
    FakeStubMicrophone,
    classify_utterance,
    extract_command_reply,
    proto_relay,
)
from server import CompanionServer  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))

AGENT_DEV_SID = "11110000-2222-4333-8444-555566667777"
AGENT_DEV_WT = "folder:00001111-2222-4333-8444-555566667777"
OTHER_BOT_SID = "22220000-1111-2222-3333-444455556666"
OTHER_BOT_WT = "folder:22222222-3333-4444-5555-666677778888"
WS_CHAT_SID = "33330000-aaaa-bbbb-cccc-dddddddddddd"
WS_CHAT_WT = "repo-id::C:\\workspace\\demo"
VOICE_ID = "f05_taiwan_sweet"


def _http_json(base_url: str, path: str, payload: Any = None, method: str | None = None) -> Dict[str, Any]:
    body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        base_url + path,
        data=body,
        headers={"Content-Type": "application/json"},
        method=method or ("POST" if payload is not None else "GET"),
    )
    with DIRECT.open(req, timeout=12) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _make_pcm_24k(duration_ms: int = 240, freq_hz: float = 240.0) -> bytes:
    n = int(24000 * duration_ms / 1000)
    samples = [int(0.28 * 32767 * math.sin(2 * math.pi * freq_hz * i / 24000.0)) for i in range(n)]
    return struct.pack(f"<{n}h", *samples)


class _StubBreezeServer:
    """In-process stub Breeze HTTP server capturing exact spoken `text` sent to TTS."""

    def __init__(self):
        self.speech_texts: List[str] = []
        self.lock = threading.Lock()
        self._pcm = _make_pcm_24k(220)
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                if self.path == "/health":
                    raw = json.dumps({"status": "ok", "sample_rate": 24000}).encode("utf-8")
                elif self.path == "/v1/voices":
                    raw = json.dumps([{"id": VOICE_ID, "saved": True, "seconds": 9.8}]).encode("utf-8")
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
                # Extract `name="text"` field from multipart form-data
                marker = 'name="text"\r\n\r\n'
                text_val = ""
                if marker in body:
                    text_val = body.split(marker, 1)[1].split("\r\n--", 1)[0]
                with parent.lock:
                    parent.speech_texts.append(text_val)
                self.send_response(200)
                self.send_header("Content-Type", "audio/pcm")
                self.send_header("X-Sample-Format", "s16le")
                self.send_header("X-Sample-Rate", "24000")
                self.send_header("Content-Length", str(len(parent._pcm)))
                self.end_headers()
                self.wfile.write(parent._pcm)

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self._server.server_port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *_):
        self._server.shutdown()
        self._server.server_close()


class _StubDiscoveryCli:
    """Deterministic read-only stub for `orca bot list`, `orca agent list`, and `orca bot chats`."""

    def __init__(self):
        self.calls: List[List[str]] = []
        self.extra_bot_added = False

    def __call__(self, args: List[str], _timeout: float = 10.0) -> Dict[str, Any]:
        self.calls.append(list(args))
        if args == ["bot", "list"]:
            bots = [
                {"id": "bot-id-2", "name": "需求总管", "agent": "codex", "paused": False, "chats": {"count": 2, "home": True}},
                {"id": "bot-id-1", "name": DEFAULT_BOT_NAME, "agent": "antigravity", "paused": False, "chats": {"count": 1, "home": True}},
            ]
            if self.extra_bot_added:
                bots.append({"id": "bot-id-3", "name": "视频制作", "agent": "antigravity", "paused": False, "chats": {"count": 1, "home": True}})
            return {"bots": bots}

        if args == ["agent", "list"]:
            agents = [
                {
                    "orcaSessionId": AGENT_DEV_SID,
                    "kind": "chat",
                    "agent": "antigravity",
                    "state": "done",
                    "worktreeId": AGENT_DEV_WT,
                    "workspace": DEFAULT_BOT_NAME,
                    "hostId": "local",
                    "title": DEFAULT_BOT_NAME,
                    "updatedAt": 1798121800000,
                },
                {
                    "orcaSessionId": OTHER_BOT_SID,
                    "kind": "chat",
                    "agent": "codex",
                    "state": "done",
                    "worktreeId": OTHER_BOT_WT,
                    "workspace": "需求总管",
                    "hostId": "local",
                    "title": "需求总管",
                    "updatedAt": 1798121700000,
                },
                {
                    "orcaSessionId": WS_CHAT_SID,
                    "kind": "chat",
                    "agent": "codex",
                    "state": "done",
                    "worktreeId": WS_CHAT_WT,
                    "workspace": "stock-analyzer",
                    "hostId": "local",
                    "title": "策略回测排查",
                    "updatedAt": 1798121600000,
                },
                {
                    # Terminal agent MUST be ignored by chat target discovery
                    "orcaSessionId": "99999999-aaaa-bbbb-cccc-eeeeeeeeeeee",
                    "kind": "terminal",
                    "agent": "codex",
                    "state": "working",
                    "worktreeId": WS_CHAT_WT,
                    "workspace": "stock-analyzer",
                    "hostId": "local",
                    "title": "terminal",
                    "updatedAt": 1798121900000,
                },
            ]
            if self.extra_bot_added:
                agents.append(
                    {
                        "orcaSessionId": "44445555-6666-7777-8888-999900001111",
                        "kind": "chat",
                        "agent": "antigravity",
                        "state": "done",
                        "worktreeId": "folder:video-bot",
                        "workspace": "视频制作",
                        "hostId": "local",
                        "title": "视频制作",
                        "updatedAt": 1798121850000,
                    }
                )
            return {"agents": agents}

        if len(args) == 4 and args[:3] == ["bot", "chats", "--bot"]:
            bname = args[3]
            if bname == DEFAULT_BOT_NAME:
                return {
                    "bot": bname,
                    "chats": [
                        {"id": AGENT_DEV_SID, "title": "Home", "home": True, "closed": False, "lastActivityAt": 1798121800000}
                    ],
                }
            if bname == "需求总管":
                return {
                    "bot": bname,
                    "chats": [
                        {"id": "aaaaaaaa-bbbb-cccc-dddd-000000000001", "title": "旧任务", "home": False, "closed": False, "lastActivityAt": 1798121750000},
                        {"id": OTHER_BOT_SID, "title": "Home", "home": True, "closed": False, "lastActivityAt": 1798121700000},
                    ],
                }
            if bname == "视频制作":
                return {
                    "bot": bname,
                    "chats": [
                        {"id": "44445555-6666-7777-8888-999900001111", "title": "Home", "home": True, "closed": False, "lastActivityAt": 1798121850000}
                    ],
                }
        raise RuntimeError(f"Unhandled stub CLI args: {args}")


class _CommandModeStubOrca(CompanionOrca):
    """Stub Orca CLI simulating a real Bot Home Chat with rolling 100-entry limited=True history."""

    def __init__(self, reply_text: str):
        super().__init__(chat_state_path=None, auto_rotate=False)
        self.reply_text = reply_text
        self.sent_calls: List[Tuple[str, str]] = []
        self.wait_argvs: List[List[str]] = []
        self.rid_seq = 0
        # Pre-seed 100 historical entries (exactly like real `agent 开发` Home Chat with limited=True!)
        self.history: Dict[str, List[Dict[str, Any]]] = {
            AGENT_DEV_SID: [
                {"kind": "message", "role": "user" if i % 2 == 0 else "assistant", "text": f"历史消息 #{i}"}
                for i in range(100)
            ],
            OTHER_BOT_SID: [
                {"kind": "message", "role": "assistant", "text": "需求总管历史消息"},
            ],
        }
        self.worktrees = {
            AGENT_DEV_SID: AGENT_DEV_WT,
            OTHER_BOT_SID: OTHER_BOT_WT,
            WS_CHAT_SID: WS_CHAT_WT,
            proto_relay.CHAT: proto_relay.WORKTREE,
        }

    def call(self, args, _spawn, _event, _name, *_opts, **_kw):
        assert args[0] == "agent", args
        cmd = args[1]

        if cmd == "show":
            sess = args[2]
            assert sess.startswith("orca_session_id:"), args
            cid = sess[len("orca_session_id:") :]
            return {
                "kind": "chat",
                "orcaSessionId": cid,
                "places": [
                    {
                        "kind": "chat",
                        "orcaSessionId": cid,
                        "worktreeId": self.worktrees.get(cid, "folder:unknown"),
                        "hostId": "local",
                        "state": "done",
                    }
                ],
            }

        if cmd == "read":
            sess = args[2]
            assert args[3:] == ["--limit", "100"], args
            cid = sess[len("orca_session_id:") :]
            all_entries = self.history.get(cid, [])
            limited = len(all_entries) >= 100
            window = list(all_entries[-100:])
            return {
                "orcaSessionId": cid,
                "kind": "chat",
                "agent": "antigravity",
                "source": "chat",
                "state": "done",
                "limited": limited,
                "entries": window,
            }

        if cmd == "send":
            sess = args[2]
            assert args[3] == "--text" and len(args) == 5, args
            cid = sess[len("orca_session_id:") :]
            wire = args[4]
            self.sent_calls.append((cid, wire))
            self.rid_seq += 1
            rid = f"12345678-1234-1234-1234-{self.rid_seq:012d}"
            self._last_rid = rid
            self._last_cid = cid
            # Append realistic Agent turn: raw user message -> tool calls -> NO_REPLY -> real Markdown reply (NO VOICE-<token>!)
            self.history.setdefault(cid, []).extend(
                [
                    {"kind": "message", "role": "user", "text": wire},
                    {"kind": "tool", "name": "search_web", "state": "completed"},
                    {"kind": "tool", "name": "read_file", "state": "completed"},
                    {"kind": "message", "role": "assistant", "text": "NO_REPLY"},
                    {"kind": "message", "role": "assistant", "text": self.reply_text},
                ]
            )
            return {
                "status": "accepted",
                "receipt": {
                    "kind": "chat",
                    "orcaSessionId": cid,
                    "requestId": rid,
                    "delivery": "admitted_submitted",
                },
            }

        if cmd == "wait":
            self.wait_argvs.append(list(args))
            rid = args[2]
            assert rid == self._last_rid, (rid, self._last_rid)
            return {
                "requestId": rid,
                "orcaSessionId": self._last_cid,
                "status": "done",
                "turn": "own",
                "outcome": "success",
            }

        raise AssertionError(f"Unexpected stub Orca call: {args}")


def test_unit_policy_2a_and_sanitizer():
    # 1. Policy 2A: normal agent commands MUST pass directly with risk=None
    direct_commands = [
        "帮我联网查一下今天的科技新闻和 GitHub 热榜",
        "读一下 server.py，把按钮样式改简洁一点",
        "跑一下 pytest 和全部回归测试看看结果",
        "派一个子 Agent 帮我重构语音清洗模块并写单元测试",
        "帮我看看 git status 和最近三次提交记录",
        "帮我去掉这段代码里多余的注释",
        "今天天气怎么样",
    ]
    for cmd in direct_commands:
        dec = classify_utterance(cmd, command_mode=True)
        assert dec["target"] == "chat" and dec["reason_code"] == "ok_chat" and dec["risk"] is None, (cmd, dec)
        assert detect_high_risk_command(cmd) is None, cmd

    # 2. Policy 2A: explicit high-risk destructive / external-broadcast commands MUST intercept
    high_risk_cases = [
        ("帮我执行 rm -rf 删除这个旧目录", "destructive_delete"),
        ("用 Remove-Item 把整个构建文件夹清空", "destructive_delete"),
        ("帮我删除整个项目目录里的所有文件", "destructive_delete"),
        ("执行 git push --force 强制推送到远程 main", "destructive_git"),
        ("帮我运行 git reset --hard 回退仓库", "destructive_git"),
        ("帮我格式化磁盘并清空数据库", "destructive_format_wipe"),
        ("执行 DROP TABLE users 清空数据表", "destructive_format_wipe"),
        ("帮我给老板发一封邮件说明天请假", "external_send"),
        ("发一条 Slack 群消息通知大家发版", "external_send"),
    ]
    for cmd, expected_cat in high_risk_cases:
        dec = classify_utterance(cmd, command_mode=True)
        assert dec["target"] == "chat" and dec["reason_code"] == "high_risk_confirmation", (cmd, dec)
        assert dec["risk"] is not None and dec["risk"]["category"] == expected_cat, (cmd, dec)

    # 3. Legacy isolated mode (command_mode=False) still keeps strict external blocklist
    legacy = classify_utterance("帮我联网搜索并修改代码")
    assert legacy["target"] is None and legacy["reason_code"] == "blocked_external", legacy

    # 4. Spoken Sanitizer: plain text stays byte-for-byte identical
    plain = "两个黄鹂鸣翠柳。窗含西岭千秋雪。"
    assert sanitize_for_speech(plain) == plain

    # 5. Spoken Sanitizer: Markdown, code blocks, links, bare URLs, deep Windows/POSIX paths
    rich_md = (
        "### 检查完成\n"
        "我已经修改了 [server.py](file:///C:/workspace/orca-voice-companion-ui/server.py#L10-L20) "
        "和 `C:\\workspace\\orca-voice-companion-ui\\relay_bridge.py`，**全部测试已通过**。\n\n"
        "```python\n"
        "def run_check():\n"
        "    return {'ok': True, 'version': 12}\n"
        "```\n\n"
        "详细文档请看 https://example.com/docs/v12/release-notes 或 /usr/local/lib/python3.12/site-packages/demo.py。\n"
        "> [!TIP] 可以直接按住 F8 试试。\n"
    )
    meta = sanitize_for_speech_with_meta(rich_md)
    spoken = meta["spoken"]
    assert meta["folded_code_blocks"] == 1, meta
    assert CODE_BLOCK_SPOKEN_HINT in spoken, spoken
    assert "```" not in spoken and "def run_check" not in spoken, spoken
    assert "https://" not in spoken and "file:///" not in spoken, spoken
    assert "**" not in spoken and "###" not in spoken and "[!TIP]" not in spoken, spoken
    assert "C:\\workspace" not in spoken and "/usr/local/lib" not in spoken, spoken
    assert "server.py" not in spoken and "relay_bridge.py" not in spoken and "全部测试已通过" in spoken, spoken

    # 6. Code-only reply never returns empty string
    only_code = "```bash\necho hello\n```"
    assert sanitize_for_speech(only_code) == CODE_BLOCK_SPOKEN_HINT

    # 7. Incremental reply attribution (rolling 100-entry limited=True window, NO VOICE-<token>)
    before_100 = {
        "limited": True,
        "entries": [{"kind": "message", "role": "assistant", "text": f"old-{i}"} for i in range(100)],
    }
    after_100 = {
        "limited": True,
        "entries": before_100["entries"][4:]
        + [
            {"kind": "message", "role": "user", "text": "帮我查一下今天的天气"},
            {"kind": "tool", "name": "search_web", "state": "completed"},
            {"kind": "message", "role": "assistant", "text": "NO_REPLY"},
            {"kind": "message", "role": "assistant", "text": "今天晴转多云，气温 12 度。"},
        ],
    }
    extracted = extract_command_reply(before_100, after_100, "帮我查一下今天的天气")
    assert extracted == "今天晴转多云，气温 12 度。", extracted

    # 8. Unchanged history MUST raise Quiet (never repeat old assistant message!)
    try:
        extract_command_reply(before_100, before_100, "帮我查一下今天的天气")
        raise AssertionError("Expected Quiet when no new entries exist")
    except proto_relay.Quiet:
        pass

    print("Unit tests passed: Policy 2A, Spoken Sanitizer, and rolling-window incremental attribution.")


def test_unit_target_discovery_and_persistence():
    cli = _StubDiscoveryCli()
    with tempfile.TemporaryDirectory() as td:
        cfg_path = Path(td) / "orca-target.json"
        mgr = OrcaTargetManager(
            get_isolated_info=lambda: {"chat_id": proto_relay.CHAT, "worktree_id": proto_relay.WORKTREE},
            config_path=cfg_path,
            cli_runner=cli,
            auto_discover=True,
        )
        snap = mgr.snapshot()
        assert snap["orca_targets_discovery_ok"] is True, snap
        assert snap["orca_target"]["id"] == f"bot:{DEFAULT_BOT_NAME}", snap["orca_target"]
        assert snap["orca_target"]["session_id"] == AGENT_DEV_SID, snap["orca_target"]
        assert snap["orca_command_mode"] is True
        # First entry is default bot `agent 开发`, terminal agents excluded, isolated target present at end
        ids = [t["id"] for t in snap["orca_targets"]]
        assert ids[0] == f"bot:{DEFAULT_BOT_NAME}", ids
        assert f"bot:需求总管" in ids and f"session:{WS_CHAT_SID}" in ids and ids[-1] == ISOLATED_TARGET_ID, ids
        assert all("99999999" not in tid for tid in ids), ids

        # Switch to another bot (`需求总管`) -> verifies exact Home Chat ID via `bot chats` and persists
        snap2 = mgr.select_target("bot:需求总管")
        assert snap2["orca_target"]["session_id"] == OTHER_BOT_SID, snap2["orca_target"]
        assert cfg_path.is_file()

        # Reload from persisted config -> honors `bot:需求总管` instead of overriding back to default!
        mgr_reloaded = OrcaTargetManager(
            get_isolated_info=lambda: {"chat_id": proto_relay.CHAT, "worktree_id": proto_relay.WORKTREE},
            config_path=cfg_path,
            cli_runner=cli,
            auto_discover=True,
        )
        assert mgr_reloaded.get_active_target()["id"] == "bot:需求总管"
        assert mgr_reloaded.get_active_target()["session_id"] == OTHER_BOT_SID

        # Switch to isolated pure-chat target -> command_mode becomes False
        snap_iso = mgr_reloaded.select_target(ISOLATED_TARGET_ID)
        assert snap_iso["orca_command_mode"] is False
        assert snap_iso["orca_target"]["id"] == ISOLATED_TARGET_ID

    print("Unit tests passed: Target discovery, default 「agent 开发」 Home Chat binding, switching & persistence.")


def test_browser_e2e_agent_command_mode():
    rich_reply = (
        "## 执行结果\n"
        "已查完 **最新文档** 并更新 `C:\\workspace\\orca-voice-companion-ui\\server.py`。\n"
        "```python\nprint('v12 ok')\n```\n"
        "详情见 https://example.com/v12-report 。"
    )
    cli = _StubDiscoveryCli()
    orca = _CommandModeStubOrca(reply_text=rich_reply)

    class _StubASR:
        text = "帮我联网查一下最新文档并修改 server.py 跑测试"

        def transcribe(self, _samples):
            return self.text

    asr = _StubASR()

    with tempfile.TemporaryDirectory() as td, _StubBreezeServer() as breeze, sync_playwright() as pw:
        prefs = Path(td) / "mode.json"
        prefs.write_text('{"ordinary_chat":true,"auto_send_on_release":true}', encoding="utf-8")
        presets = Path(td) / "presets.json"
        presets.write_text(
            json.dumps(
                {
                    "active_id": "fixed",
                    "presets": [{"id": "fixed", "name": "台湾甜妹", "voice_id": VOICE_ID}],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        target_cfg = Path(td) / "orca-target.json"

        holder: Dict[str, Any] = {}
        ready = threading.Event()
        exit_evt = threading.Event()

        async def run():
            srv = CompanionServer(
                ROOT,
                fake_mic=True,
                skip_asr_warm=True,
                enable_test_hooks=True,
                policy_path=prefs,
                presets_path=presets,
                breeze_base_url=breeze.base_url,
                orca_target_config_path=target_cfg,
                orca_target_cli_runner=cli,
                auto_discover_orca_targets=True,
            )
            srv.bridge.asr = asr
            srv.bridge.orca = orca
            holder["server"] = srv
            runner = await srv.start()
            ready.set()
            await asyncio.to_thread(exit_evt.wait)
            srv.bridge.shutdown()
            await runner.cleanup()

        thread = threading.Thread(target=lambda: asyncio.run(run()), daemon=True)
        browser = pw.chromium.launch(channel="msedge", headless=True)
        console_errors: List[str] = []

        with patch.object(FakeStubMicrophone, "close", return_value=b"\x00\x00" * 8000):
            thread.start()
            assert ready.wait(8)
            url = f"http://127.0.0.1:{holder['server'].actual_port}"
            try:
                status = _http_json(url, "/api/status")
                assert status["backend_version"] >= 12, status
                assert status["orca_command_mode"] is True, status
                assert status["orca_target"]["id"] == f"bot:{DEFAULT_BOT_NAME}", status["orca_target"]
                assert status["orca_target"]["session_id"] == AGENT_DEV_SID, status["orca_target"]
                assert status["auto_send_on_release"] is True
                assert status["active_voice_check"]["valid"] is True

                page = browser.new_page()
                page.on("pageerror", lambda e: console_errors.append(str(e)))
                page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
                page.goto(url)

                # Main UI light status displays bound target 「agent 开发」
                page.wait_for_function("document.querySelector('#whisper-backend').textContent.includes('agent 开发')")
                snap_init = page.evaluate("() => window.__ORCA_VOICE_DEBUG__.getSnapshot()")
                assert snap_init["backendVersion"] >= 12
                assert snap_init["orcaCommandMode"] is True
                assert snap_init["orcaTarget"]["short_name"] == DEFAULT_BOT_NAME

                # 1. Normal Agent Command (web search + edit code + run tests) -> F8 release sends RAW text directly!
                normal_cmd = "帮我联网查一下最新文档并修改 server.py 跑测试"
                asr.text = normal_cmd
                page.keyboard.down("F8")
                page.wait_for_function("document.querySelector('#state-pill').dataset.state === 'recording'")
                page.keyboard.up("F8")
                page.wait_for_function(
                    "() => window.__ORCA_VOICE_DEBUG__.getSnapshot().turnResult.includes('v12 ok')"
                )
                # Wait briefly for Breeze TTS POST to arrive
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and not breeze.speech_texts:
                    time.sleep(0.05)

                assert len(orca.sent_calls) == 1, orca.sent_calls
                sent_sid, sent_wire = orca.sent_calls[0]
                assert sent_sid == AGENT_DEV_SID, sent_sid
                assert sent_wire == normal_cmd, f"Expected raw command verbatim, got: {sent_wire!r}"
                assert "VOICE-" not in sent_wire and "只用文字" not in sent_wire and "不允许授权" not in sent_wire
                assert orca.wait_argvs and orca.wait_argvs[0][-2:] == ["--timeout", str(COMMAND_WAIT_TIMEOUT_S)], orca.wait_argvs

                # Screen preserves FULL raw reply (including code block & URL)
                screen_reply = page.locator("#turn-result").inner_text()
                assert "```python" in screen_reply and "https://example.com/v12-report" in screen_reply, screen_reply

                # Breeze TTS received ONLY spoken-sanitized text (folded code block, no URL/Markdown/abs path)
                spoken_sent = " ".join(breeze.speech_texts)
                assert CODE_BLOCK_SPOKEN_HINT in spoken_sent, spoken_sent
                assert "```" not in spoken_sent and "https://" not in spoken_sent and "C:\\workspace" not in spoken_sent, spoken_sent
                assert "server.py" not in spoken_sent and "最新文档" in spoken_sent, spoken_sent

                # Stop playback cleanly before next test
                page.keyboard.press("Escape")
                page.wait_for_function("document.querySelector('#state-pill').dataset.state === 'stopped'")

                # 2. High-risk destructive command -> intercepted into secondary confirmation even with auto_send_on_release=True!
                high_risk_cmd = "帮我执行 rm -rf 删除这个旧目录"
                asr.text = high_risk_cmd
                page.keyboard.down("F8")
                page.wait_for_function("document.querySelector('#state-pill').dataset.state === 'recording'")
                page.keyboard.up("F8")
                page.wait_for_function(
                    "() => window.__ORCA_VOICE_DEBUG__.getSnapshot().reasonCode === 'high_risk_confirmation'"
                )
                assert len(orca.sent_calls) == 1, "High-risk command must NOT auto-send!"
                btn_confirm = page.locator("#btn-confirm-chat")
                btn_confirm.wait_for(state="visible")
                dbg_hr = page.evaluate("() => window.__ORCA_VOICE_DEBUG__.getSnapshot()")
                assert dbg_hr["confirmHighRisk"] is True and "高危" in dbg_hr["confirmText"], dbg_hr

                # Pressing Escape cancels high-risk confirmation with 0 sends
                page.keyboard.press("Escape")
                btn_confirm.wait_for(state="hidden")
                assert len(orca.sent_calls) == 1

                # Trigger another high-risk command (`git push --force`) and explicitly confirm -> sends raw command once!
                force_push_cmd = "帮我执行 git push --force 强制推送到 main"
                asr.text = force_push_cmd
                page.keyboard.down("F8")
                page.wait_for_function("document.querySelector('#state-pill').dataset.state === 'recording'")
                page.keyboard.up("F8")
                page.wait_for_function(
                    "() => window.__ORCA_VOICE_DEBUG__.getSnapshot().reasonCode === 'high_risk_confirmation'"
                )
                btn_confirm.wait_for(state="visible")
                assert len(orca.sent_calls) == 1
                btn_confirm.click()
                btn_confirm.wait_for(state="hidden")
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and len(orca.sent_calls) < 2:
                    time.sleep(0.05)
                assert len(orca.sent_calls) == 2 and orca.sent_calls[1] == (AGENT_DEV_SID, force_push_cmd), orca.sent_calls

                page.keyboard.press("Escape")
                page.wait_for_function("document.querySelector('#state-pill').dataset.state === 'stopped'")

                # 3. Open Scheme C collapsible drawer -> Tab 2 -> Refresh targets & switch target in dropdown
                page.locator("#whisper-backend").click()
                page.locator("#presets-drawer").wait_for(state="visible")
                sel = page.locator("#drw-sel-orca-target")
                sel.wait_for(state="visible")
                assert sel.input_value() == f"bot:{DEFAULT_BOT_NAME}"

                # Refresh discovers newly added bot 「视频制作」
                cli.extra_bot_added = True
                page.locator("#drw-btn-refresh-targets").click()
                page.wait_for_function(
                    "() => Array.from(document.querySelector('#drw-sel-orca-target').options).some(o => o.value === 'bot:视频制作')"
                )

                # Switch to 「需求总管」 via dropdown -> updates main whisper hint & persists
                sel.select_option("bot:需求总管")
                page.wait_for_function("document.querySelector('#whisper-backend').textContent.includes('需求总管')")
                st_after = _http_json(url, "/api/status")
                assert st_after["orca_target"]["id"] == "bot:需求总管"
                assert st_after["orca_target"]["session_id"] == OTHER_BOT_SID

                # Switch to isolated pure-chat -> command_mode turns off & chip updates
                sel.select_option(ISOLATED_TARGET_ID)
                page.wait_for_function("document.querySelector('#whisper-backend').textContent.includes('隔离纯聊')")
                assert page.locator("#drw-orca-mode-chip").inner_text() == "隔离纯聊"
                assert _http_json(url, "/api/status")["orca_command_mode"] is False

                # Check 0 WinMM calls & 0 console errors
                tele = _http_json(url, "/api/test/telemetry")
                assert tele["winmm_open_calls"] == 0 and tele["winmm_enumerate_calls"] == 0 and tele["real_mic_opens"] == 0, tele
                assert any(e.get("event") == "spoken_sanitized" for e in tele["events"]), tele["events"]
                assert any(e.get("event") == "high_risk_intercepted" for e in tele["events"]), tele["events"]
            finally:
                browser.close()
                exit_evt.set()
                thread.join(8)

        assert not thread.is_alive() and not console_errors, console_errors

    print("Browser E2E passed: v12 target selector, raw Agent command mode, Policy 2A confirm, spoken sanitizer; 0 WinMM, 0 console errors.")


def main():
    test_unit_policy_2a_and_sanitizer()
    test_unit_target_discovery_and_persistence()
    test_browser_e2e_agent_command_mode()


if __name__ == "__main__":
    main()
