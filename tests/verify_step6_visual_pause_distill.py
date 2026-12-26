"""Isolated unit & Playwright regression tests for v14 (backend_version=14):
1. Dedicated voice Bot priority binding (`orca_targets.py`):
   - Prefers `bot:parasite` when present; falls back to `bot:agent 开发` when absent.
   - User manual target selection persists and always overrides automatic default binding.
2. Universal deliverable -> Orca foreground handoff + voice-resume restore (`agent_command_policy.py`,
   `relay_bridge.py`, `frameless_host.py`):
   - Substantive deliverables (`::orca-visual`, code blocks, Markdown tables, images, file paths,
     long structured reports) trigger `on_switch_to_orca` callback without interrupting Breeze TTS.
   - Pure short spoken Q&A (weather, date, greetings) NEVER switches window.
   - Pressing F8 or speaking again in continuous VAD mode triggers `on_restore_parasite`.
   - Strictly isolated: uses injected mock callbacks; NEVER switches/steals real host Orca window.
3. Pause tolerance anti-early-cut (`continuous_vad.py`, `server.py`, `web/app.js`):
   - Default continuous VAD silence threshold is 1.5s (`silence_ms=1500`), exposed in `/api/status`.
   - Settings drawer slider (0.8s–3.0s) updates `/api/continuous_config` and persists across reload.
   - Unfinished semantic sentence continuation grace (~1.0s): short non-terminal phrases and
     unfinished endings (但是/不过/而且/还有/就是/然后/因为/所以/如果/或者/里/的/呢/啊/把/给)
     hold in `grace_waiting` and seamlessly merge continued speech into ONE combined utterance.
4. Upgraded spoken sanitizer & distiller (`agent_command_policy.py`):
   - Strips `::orca-visual{...}`, standalone filenames (`.html`/`.py`/`.md`/`.json`/`.png`),
     paths, URLs, code blocks, tables, and technical bracketed metadata from Breeze TTS text.
   - Distills long replies (>180 chars) and deliverable replies to 2-3 core spoken sentences with
     natural closing (`页面已经为你打开了。`), while screen keeps full unmodified raw reply.
5. Zero WinMM calls, zero real mic opens, zero real Orca sends, zero console errors, presets.json untouched.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
from pathlib import Path
import struct
import sys
import tempfile
import threading
import time
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

sys.dont_write_bytecode = True

import numpy as np
from playwright.sync_api import sync_playwright

_TESTS_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _TESTS_DIR.parent
for _p in (str(_REPO_ROOT), str(_TESTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from agent_command_policy import (
    CODE_BLOCK_SPOKEN_HINT,
    VISUAL_OPENED_SPOKEN_HINT,
    detect_deliverable_artifact,
    sanitize_for_speech,
    sanitize_for_speech_with_meta,
)
from continuous_vad import (
    ContinuousSpeechDetector,
    ContinuousVADConfig,
    DEFAULT_SILENCE_MS,
    SileroFrameVAD,
    is_likely_incomplete_utterance,
    load_continuous_vad_prefs,
)
from orca_targets import (
    DEFAULT_BOT_NAME,
    ISOLATED_TARGET_ID,
    OrcaTargetManager,
    PRIMARY_BOT_NAME,
)
from relay_bridge import CompanionOrca, proto_relay
from server import CompanionServer, _make_sine_pcm

PROJECT_DIR = Path(__file__).resolve().parent.parent
REAL_PRESETS_PATH = PROJECT_DIR / "presets.json"
VOICE_ID = "v14_test_voice"
PARASITE_BOT_SID = "aaaaaaaa-1111-2222-3333-444444444444"
PARASITE_BOT_WT = "folder:parasite-home-wt"
AGENT_DEV_SID = "11110000-2222-4333-8444-555566667777"
AGENT_DEV_WT = "folder:00001111-2222-4333-8444-555566667777"
OTHER_BOT_SID = "bbbbbbbb-5555-6666-7777-888888888888"
OTHER_BOT_WT = "folder:other-bot-wt"


def _http_json(base_url: str, path: str, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        f"{base_url}{path}",
        data=data,
        headers={"Content-Type": "application/json"} if data is not None else {},
        method="POST" if data is not None else "GET",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _make_silence_pcm16(ms: int) -> bytes:
    n = max(1, int(16000 * ms / 1000.0))
    return b"\x00\x00" * n


class _StubBreezeServer:
    """Isolated loopback Breeze HTTP mock capturing exact spoken TTS text."""

    def __init__(self, voice_id: str = VOICE_ID):
        self.voice_id = voice_id
        self.speech_texts: List[str] = []
        self._lock = threading.Lock()
        self._pcm = _make_sine_pcm(240.0, 260, 24000, 0.28)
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
    def __init__(self, *, include_parasite: bool = True):
        self.include_parasite = include_parasite

    def __call__(self, args: List[str], _timeout: float = 10.0) -> Dict[str, Any]:
        if args == ["bot", "list"]:
            bots = [
                {"id": "bot-other", "name": "需求总管", "agent": "codex", "paused": False},
                {"id": "bot-dev", "name": DEFAULT_BOT_NAME, "agent": "antigravity", "paused": False},
            ]
            if self.include_parasite:
                bots.append({"id": "bot-parasite", "name": PRIMARY_BOT_NAME, "agent": "antigravity", "paused": False})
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
                    "updatedAt": 1798121900000,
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
                    "updatedAt": 1798121800000,
                },
            ]
            if self.include_parasite:
                agents.append(
                    {
                        "orcaSessionId": PARASITE_BOT_SID,
                        "kind": "chat",
                        "agent": "antigravity",
                        "state": "done",
                        "worktreeId": PARASITE_BOT_WT,
                        "workspace": PRIMARY_BOT_NAME,
                        "hostId": "local",
                        "title": PRIMARY_BOT_NAME,
                        "updatedAt": 1798121700000,
                    }
                )
            return {"agents": agents}

        if len(args) == 4 and args[:3] == ["bot", "chats", "--bot"]:
            bname = args[3]
            mapping = {
                PRIMARY_BOT_NAME: PARASITE_BOT_SID,
                DEFAULT_BOT_NAME: AGENT_DEV_SID,
                "需求总管": OTHER_BOT_SID,
            }
            sid = mapping.get(bname)
            if sid:
                return {
                    "bot": bname,
                    "chats": [{"id": sid, "title": "Home", "home": True, "closed": False, "lastActivityAt": 1798121800000}],
                }
        raise RuntimeError(f"Unhandled stub CLI args: {args}")


class _StubV14Orca(CompanionOrca):
    def __init__(self, replies: Dict[str, str]):
        super().__init__(chat_state_path=None, auto_rotate=False)
        self.replies = replies
        self.sent: List[Tuple[str, str]] = []
        self.rid_seq = 0
        self.history: Dict[str, List[Dict[str, Any]]] = {
            PARASITE_BOT_SID: [{"kind": "message", "role": "assistant", "text": "旧消息"}],
            AGENT_DEV_SID: [{"kind": "message", "role": "assistant", "text": "旧消息"}],
        }

    def call(self, args, _spawn, _event, _name, *_opts, **_kw):
        cmd = args[1]
        if cmd == "show":
            cid = args[2][len("orca_session_id:") :]
            wt = PARASITE_BOT_WT if cid == PARASITE_BOT_SID else AGENT_DEV_WT
            return {
                "kind": "chat",
                "orcaSessionId": cid,
                "places": [{"kind": "chat", "orcaSessionId": cid, "hostId": "local", "worktreeId": wt, "state": "done"}],
            }
        if cmd == "read":
            cid = args[2][len("orca_session_id:") :]
            return {
                "kind": "chat",
                "source": "chat",
                "orcaSessionId": cid,
                "state": "done",
                "limited": False,
                "entries": list(self.history.get(cid, [])),
            }
        if cmd == "send":
            cid = args[2][len("orca_session_id:") :]
            wire = args[4]
            self.sent.append((cid, wire))
            self.rid_seq += 1
            rid = f"14141414-2222-3333-4444-{self.rid_seq:012d}"
            reply = self.replies.get(wire, "收到。")
            self.history.setdefault(cid, []).extend(
                [
                    {"kind": "message", "role": "user", "text": wire},
                    {"kind": "message", "role": "assistant", "text": reply},
                ]
            )
            self._last_rid = (rid, cid)
            return {
                "status": "accepted",
                "receipt": {"kind": "chat", "orcaSessionId": cid, "requestId": rid, "delivery": "admitted_submitted"},
            }
        if cmd == "wait":
            rid, cid = self._last_rid
            return {"requestId": rid, "orcaSessionId": cid, "status": "done", "turn": "own", "outcome": "success"}
        raise AssertionError(f"Unexpected call: {args}")


def test_bot_parasite_priority_and_fallback() -> None:
    with tempfile.TemporaryDirectory(prefix="parasite-v14-targets-") as td:
        cfg_with = Path(td) / "with-parasite.json"
        mgr1 = OrcaTargetManager(
            get_isolated_info=lambda: {"chat_id": proto_relay.CHAT, "worktree_id": proto_relay.WORKTREE},
            config_path=cfg_with,
            cli_runner=_StubDiscoveryCli(include_parasite=True),
            auto_discover=True,
        )
        s1 = mgr1.snapshot()
        assert s1["orca_target"]["id"] == f"bot:{PRIMARY_BOT_NAME}", s1["orca_target"]
        assert s1["orca_target"]["session_id"] == PARASITE_BOT_SID
        assert s1["orca_targets"][0]["id"] == f"bot:{PRIMARY_BOT_NAME}"
        assert s1["primary_bot_name"] == PRIMARY_BOT_NAME

        # Manual switch persists and beats bot:parasite on reload
        mgr1.select_target("bot:需求总管")
        mgr1_reload = OrcaTargetManager(
            get_isolated_info=lambda: {"chat_id": proto_relay.CHAT, "worktree_id": proto_relay.WORKTREE},
            config_path=cfg_with,
            cli_runner=_StubDiscoveryCli(include_parasite=True),
            auto_discover=True,
        )
        assert mgr1_reload.snapshot()["orca_target"]["id"] == "bot:需求总管"

        # Fallback to bot:agent 开发 when bot:parasite does not exist yet
        cfg_without = Path(td) / "without-parasite.json"
        mgr2 = OrcaTargetManager(
            get_isolated_info=lambda: {"chat_id": proto_relay.CHAT, "worktree_id": proto_relay.WORKTREE},
            config_path=cfg_without,
            cli_runner=_StubDiscoveryCli(include_parasite=False),
            auto_discover=True,
        )
        s2 = mgr2.snapshot()
        assert s2["orca_target"]["id"] == f"bot:{DEFAULT_BOT_NAME}", s2["orca_target"]
        assert s2["orca_target"]["session_id"] == AGENT_DEV_SID
        assert s2["orca_targets"][0]["id"] == f"bot:{DEFAULT_BOT_NAME}"

    print("Unit test passed: bot:parasite priority, fallback to bot:agent 开发, and persisted manual switch.")


def test_deliverable_detection_and_spoken_distiller() -> None:
    # 1. Pure short spoken Q&A -> NO deliverable & byte-for-byte spoken fidelity
    for short_qa in (
        "今天北京晴转多云，最高气温 12 度，风力不大。",
        "明天是星期五，距离元旦还有一周。",
        "两个黄鹂鸣翠柳。窗含西岭千秋雪。",
        "欧卡版本是 1.2.3。",
    ):
        d = detect_deliverable_artifact(short_qa)
        assert d["has_deliverable"] is False, (short_qa, d)
        assert sanitize_for_speech(short_qa, deliverable=d) == short_qa

    # 2. ::orca-visual + filenames + local paths + technical parens -> deliverable=True & zero leakage
    visual_reply = (
        "我已经帮你做好了一棵 3D 旋转圣诞树，支持鼠标拖拽缩放和切换彩灯配色。\n"
        "::orca-visual{file=\"christmas-tree-2026.html\" title=\"3D 圣诞树\"}\n"
        "产物已写入 `C:\\Users\\demo\\AppData\\Roaming\\orca\\chat-scratch\\abc\\christmas-tree-2026.html` "
        "(backend_version=14, size=12KB)，相关参考图 preview.png 和样式 styles.css 以及脚本 server.py 也一并整理好了。"
    )
    d_vis = detect_deliverable_artifact(visual_reply)
    assert d_vis["has_deliverable"] is True and d_vis["primary_kind"] == "orca_visual", d_vis
    assert "christmas-tree-2026.html" in d_vis["visual_files"]
    san_vis = sanitize_for_speech_with_meta(visual_reply, deliverable=d_vis)
    spoken_vis = san_vis["spoken"]
    assert "::orca-visual" not in spoken_vis
    for forbidden in ("christmas-tree-2026.html", ".html", "preview.png", "styles.css", "server.py", "C:\\Users", "backend_version=14", "12KB"):
        assert forbidden not in spoken_vis, f"Forbidden token {forbidden!r} leaked into spoken: {spoken_vis!r}"
    assert "圣诞树" in spoken_vis and VISUAL_OPENED_SPOKEN_HINT in spoken_vis, spoken_vis

    # 3. Markdown table + code block + long report (> 180 chars) -> deliverable=True & concise 2-3 sentence distillation
    long_report = (
        "## 系统性能排查结论\n"
        "第一，本地语音识别的平均耗时已经稳定在 140 毫秒以内，流畅度表现很好。\n"
        "第二，连续对话模式把默认静音阈值调宽到 1.5 秒，并加入了未完结句续说保护，不再抢话断句。\n"
        "第三，完整改动涉及 relay_bridge.py、continuous_vad.py、presets.json 和 config.md。\n\n"
        "| 模块 | 耗时 | 状态 |\n"
        "| --- | --- | --- |\n"
        "| ASR | 140ms | OK |\n"
        "| VAD | 2ms | OK |\n\n"
        "第四，这里还有很长的补充架构说明和历史对比数据，详细列出了各个环节的采样率、缓冲队列长度、线程锁粒度和重试退避曲线，方便后续在窗口里慢慢查阅，不需要一口气全部念出来。\n"
        "```python\nprint('hello')\n```\n"
        "详情见 https://example.com/report/v14.json。"
    )
    d_long = detect_deliverable_artifact(long_report)
    assert d_long["has_deliverable"] is True
    assert "markdown_table" in d_long["kinds"] and "code_block" in d_long["kinds"], d_long
    san_long = sanitize_for_speech_with_meta(long_report, deliverable=d_long)
    spoken_long = san_long["spoken"]
    assert san_long["distilled"] is True
    assert len(spoken_long) <= 195, (len(spoken_long), spoken_long)
    for forbidden in ("relay_bridge.py", "continuous_vad.py", "presets.json", "config.md", "v14.json", "https://", "```", "| --- |", "print('hello')"):
        assert forbidden not in spoken_long, f"Forbidden token {forbidden!r} leaked into spoken: {spoken_long!r}"
    assert "140 毫秒" in spoken_long and CODE_BLOCK_SPOKEN_HINT in spoken_long, spoken_long

    print("Unit test passed: deliverable detection + upgraded spoken sanitizer/distiller (zero filename/tag leakage).")


def test_pause_threshold_and_continuation_merge_unit() -> None:
    cfg = ContinuousVADConfig()
    assert cfg.silence_ms == DEFAULT_SILENCE_MS == 1500
    assert abs(cfg.to_dict()["pause_tolerance_s"] - 1.5) < 1e-6
    assert cfg.continuation_grace_ms == 1000

    # Heuristic checks for incomplete vs complete sentences
    for unfinished in (
        "我想查一下但是",
        "今天天气不错不过。",
        "帮我看看而且",
        "除此之外还有",
        "我的意思是就是",
        "先打开页面然后",
        "我问这个是因为",
        "所以",
        "如果你有空如果",
        "用蓝色或者",
        "这个文件夹里",
        "这是我昨天写的",
        "那个功能呢",
        "我想说啊",
        "帮我把",
        "请把结果给",
        "帮我查",  # very short without terminal punctuation
    ):
        inc, reason = is_likely_incomplete_utterance(unfinished)
        assert inc is True and reason, (unfinished, inc, reason)

    for complete in (
        "今天天气真不错我们聊聊吧",
        "帮我画一棵带金色星星的圣诞树。",
        "你好",
        "好的",
        "明天北京气温多少度？",
    ):
        inc, reason = is_likely_incomplete_utterance(complete)
        assert inc is False, (complete, inc, reason)

    # Frame-level detector test with stub Silero VAD:
    # 1) Unfinished part 1 + 1.5s silence -> enters grace_waiting (does NOT emit!)
    # 2) Continued speech 450ms into grace -> merges seamlessly into ONE utterance!
    class _EnergyVAD(SileroFrameVAD):
        def score_frame(self, frame_f32: np.ndarray) -> Tuple[float, float]:
            rms = float(np.sqrt(np.mean(frame_f32 * frame_f32)))
            return (0.95 if rms > 0.05 else 0.02), rms

        def reset(self) -> None:
            pass

    emitted: List[Tuple[np.ndarray, Dict[str, Any]]] = []
    graces: List[Dict[str, Any]] = []
    merges: List[Dict[str, Any]] = []
    asr_responses = ["帮我画一棵圣诞树但是", "帮我画一棵圣诞树但是要带金色星星。"]

    def _checker(audio_f32: np.ndarray) -> Tuple[bool, str, str]:
        txt = asr_responses.pop(0) if asr_responses else "完整句子。"
        inc, reason = is_likely_incomplete_utterance(txt)
        return inc, reason, txt

    det = ContinuousSpeechDetector(
        _EnergyVAD(),
        ContinuousVADConfig(silence_ms=1500, continuation_grace_ms=1000),
        on_utterance=lambda a, m: emitted.append((a, m)),
        incomplete_checker=_checker,
        on_continuation_grace=lambda m: graces.append(m),
        on_continuation_merged=lambda m: merges.append(m),
    )
    det.set_mode("listening")

    part1 = _make_sine_pcm(220.0, 500, 16000, 0.30)
    part2 = _make_sine_pcm(260.0, 520, 16000, 0.30)

    # Feed part 1 + 1000ms silence (< 1.5s default) -> still capturing, NOT cut!
    det.feed_pcm_s16le(part1 + _make_silence_pcm16(1000))
    assert det.mode == "capturing" and len(emitted) == 0 and len(graces) == 0, det.stats()

    # Feed another 600ms silence (total 1600ms >= 1500ms) -> hits pause, sees "但是", enters grace_waiting!
    det.feed_pcm_s16le(_make_silence_pcm16(600))
    assert det.mode == "grace_waiting" and len(emitted) == 0 and len(graces) == 1, det.stats()

    # Feed 400ms silence + part 2 speech -> seamlessly merges back into capturing!
    det.feed_pcm_s16le(_make_silence_pcm16(400) + part2)
    assert det.mode == "capturing" and len(merges) == 1 and len(emitted) == 0, det.stats()

    # Feed 1600ms silence -> emits ONE merged utterance!
    det.feed_pcm_s16le(_make_silence_pcm16(1600))
    assert len(emitted) == 1, len(emitted)
    audio_merged, meta_merged = emitted[0]
    assert meta_merged["continuation_merged"] is True, meta_merged
    assert meta_merged["preliminary_text"] == "帮我画一棵圣诞树但是要带金色星星。", meta_merged
    # Merged audio contains both part 1 (~500ms) and part 2 (~520ms)
    assert audio_merged.size >= int(16000 * 0.95), audio_merged.size

    # Also verify grace expiration emits cleanly when user stays silent > 1.0s
    emitted.clear()
    asr_responses.append("我想问一下因为")
    det.set_mode("listening")
    det.feed_pcm_s16le(part1 + _make_silence_pcm16(1600))
    assert det.mode == "grace_waiting" and len(emitted) == 0
    det.feed_pcm_s16le(_make_silence_pcm16(1100))
    assert len(emitted) == 1 and emitted[0][1]["continuation_grace_expired"] is True, emitted[0][1]

    print("Unit test passed: 1.5s default silence, continuation grace, seamless merge, and grace timeout commit.")


def test_e2e_v14_handoff_slider_continuation_and_distill() -> None:
    presets_before_sha = hashlib.sha256(REAL_PRESETS_PATH.read_bytes()).hexdigest()
    breeze = _StubBreezeServer(voice_id=VOICE_ID)
    breeze.start()

    short_q = "今天北京天气怎么样"
    short_reply = "今天北京晴朗，最高气温 12 度，很适合出门。"
    visual_q = "帮我画一棵带金色星星的圣诞树"
    visual_reply = (
        "圣诞树已经画好了，支持旋转视角和切换彩灯效果！\n"
        "::orca-visual{file=\"christmas-tree-2026.html\" title=\"3D 圣诞树\"}\n"
        "文件保存在 `C:\\Users\\demo\\AppData\\Roaming\\orca\\chat-scratch\\demo\\christmas-tree-2026.html` (size=12KB)。"
    )
    merged_q = "帮我查一下今天的天气但是改成看上海天气。"
    merged_reply = "今天上海多云转晴，气温 10 到 17 度。"

    switch_calls: List[Dict[str, Any]] = []
    restore_calls: List[Dict[str, Any]] = []

    with tempfile.TemporaryDirectory(prefix="parasite-v14-e2e-") as tmp:
        tmp_path = Path(tmp)
        presets_path = tmp_path / "presets.json"
        presets_path.write_text(
            json.dumps(
                {
                    "active_id": "v14-preset",
                    "presets": [
                        {
                            "id": "v14-preset",
                            "name": "v14 测试音色",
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
        vad_cfg = tmp_path / "continuous-vad.json"

        class _StubASR:
            def __init__(self):
                self.queue: List[str] = []

            def transcribe(self, _audio) -> str:
                return self.queue.pop(0) if self.queue else short_q

        asr = _StubASR()
        orca = _StubV14Orca(
            {
                short_q: short_reply,
                visual_q: visual_reply,
                merged_q: merged_reply,
            }
        )

        ready = threading.Event()
        exit_evt = threading.Event()
        holder: Dict[str, Any] = {}

        def _stub_score_frame(frame_f32: np.ndarray) -> Tuple[float, float]:
            rms = float(np.sqrt(np.mean(frame_f32 * frame_f32)))
            return (0.95 if rms > 0.05 else 0.02), rms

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
                orca_target_cli_runner=_StubDiscoveryCli(include_parasite=True),
                auto_discover_orca_targets=True,
                allow_filler_warm=False,
                filler_cache_dir=tmp_path / "filler-cache",
                filler_config_path=tmp_path / "thinking-filler.json",
                vad_config_path=vad_cfg,
                on_switch_to_orca=lambda p: (switch_calls.append(p) or {"switched": True, "mock": True}),
                on_restore_parasite=lambda p: (restore_calls.append(p) or {"restored": True, "mock": True}),
            )
            srv.bridge.asr = asr
            srv.bridge.orca = orca
            srv.bridge._cont_vad.warm = lambda: None
            srv.bridge._cont_vad.reset = lambda: None
            srv.bridge._cont_vad.score_frame = _stub_score_frame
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
            # 1. Verify /api/status v14+ fields: backend_version>=14, bot:parasite bound, 1.5s default silence
            status = _http_json(url, "/api/status")
            assert status["backend_version"] >= 14, status
            assert status["orca_target"]["id"] == f"bot:{PRIMARY_BOT_NAME}", status["orca_target"]
            assert status["orca_target"]["session_id"] == PARASITE_BOT_SID
            assert status["continuous_config"]["silence_ms"] == 1500, status["continuous_config"]
            assert abs(status["continuous_config"]["pause_tolerance_s"] - 1.5) < 1e-6
            assert status["window_handoff"]["current_focus"] == "parasite"
            assert status["window_handoff"]["real_os_switch_enabled"] is False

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
                    page.wait_for_function("() => window.__ORCA_VOICE_DEBUG__?.getSnapshot().backendVersion >= 14")
                    page.wait_for_function(
                        "() => document.querySelector('#whisper-backend').textContent.includes('parasite')"
                    )

                    # 2. Pure short spoken Q&A -> MUST NOT switch to Orca window
                    _http_json(
                        url,
                        "/api/test/run_text_turn",
                        {"text": short_q, "allow_chat": True, "auto_confirm": True, "wait_settled": True},
                    )
                    assert len(switch_calls) == 0, f"Pure Q&A must not switch window: {switch_calls}"
                    assert len(orca.sent) == 1 and orca.sent[0][0] == PARASITE_BOT_SID

                    # 3. Deliverable reply (::orca-visual) -> triggers switch_to_orca while Breeze speaks distilled summary
                    breeze.speech_texts.clear()
                    _http_json(
                        url,
                        "/api/test/run_text_turn",
                        {"text": visual_q, "allow_chat": True, "auto_confirm": True, "wait_settled": True},
                    )
                    assert len(switch_calls) == 1, f"Deliverable reply must trigger switch_to_orca: {switch_calls}"
                    assert switch_calls[0]["deliverable"]["primary_kind"] == "orca_visual"
                    page.wait_for_function(
                        "() => window.__ORCA_VOICE_DEBUG__.getSnapshot().windowHandoff.current_focus === 'orca'"
                    )
                    # Screen retains full raw reply including ::orca-visual & filename
                    screen_txt = page.locator("#turn-result").inner_text()
                    assert "::orca-visual" in screen_txt and "christmas-tree-2026.html" in screen_txt, screen_txt
                    # Breeze spoken text has ZERO ::orca-visual / filenames and appends opened hint
                    spoken_txt = " ".join(breeze.speech_texts)
                    assert "::orca-visual" not in spoken_txt and "christmas-tree-2026.html" not in spoken_txt and ".html" not in spoken_txt, spoken_txt
                    assert VISUAL_OPENED_SPOKEN_HINT in spoken_txt and "圣诞树" in spoken_txt, spoken_txt

                    # 4. Pressing F8 immediately triggers restore_parasite back to voice orb
                    prev_restores = len(restore_calls)
                    page.keyboard.down("F8")
                    page.wait_for_function("() => document.querySelector('#state-pill').dataset.state === 'recording'")
                    assert len(restore_calls) > prev_restores, restore_calls
                    assert restore_calls[-1]["reason"] == "ptt_start_recording"
                    page.wait_for_function(
                        "() => window.__ORCA_VOICE_DEBUG__.getSnapshot().windowHandoff.current_focus === 'parasite'"
                    )
                    page.keyboard.press("Escape")
                    page.wait_for_function("() => document.querySelector('#state-pill').dataset.state === 'stopped'")

                    # 5. Settings drawer Pause Tolerance slider (0.8s–3.0s) updates & persists
                    page.locator("#btn-presets").click()
                    page.locator(".d-tab[data-tab='chat']").click()
                    slider = page.locator("#drw-rng-silence-s")
                    slider.wait_for(state="visible")
                    assert slider.get_attribute("min") == "0.8" and slider.get_attribute("max") == "3.0"
                    assert slider.input_value() == "1.5"
                    slider.fill("2.2")
                    slider.dispatch_event("change")
                    page.wait_for_function(
                        "() => document.querySelector('#pause-tolerance-badge').textContent.trim() === '2.2s'"
                    )
                    st_after_slider = _http_json(url, "/api/status")
                    assert st_after_slider["continuous_config"]["silence_ms"] == 2200, st_after_slider["continuous_config"]
                    persisted = load_continuous_vad_prefs(vad_cfg)
                    assert persisted.get("silence_ms") == 2200, persisted

                    # Reset slider to 1.5s for continuation merge E2E check
                    slider.fill("1.5")
                    slider.dispatch_event("change")
                    page.wait_for_function(
                        "() => document.querySelector('#pause-tolerance-badge').textContent.trim() === '1.5s'"
                    )
                    page.locator("#btn-close-drawer").click()

                    # 6. Continuous VAD: re-speaking restores parasite + unfinished sentence merges part1 + part2!
                    # First simulate focus was on Orca from a deliverable
                    _http_json(
                        url,
                        "/api/test/run_text_turn",
                        {"text": visual_q, "allow_chat": True, "auto_confirm": True, "wait_settled": True},
                    )
                    assert len(switch_calls) == 2
                    page.keyboard.press("Escape")
                    page.wait_for_function("() => document.querySelector('#state-pill').dataset.state === 'stopped'")

                    _http_json(url, "/api/continuous_mode", {"enabled": True, "silence_ms": 1500, "continuation_grace_ms": 1000})
                    sent_before_cont = len(orca.sent)
                    restores_before_cont = len(restore_calls)
                    asr.queue = ["帮我查一下今天的天气但是", merged_q]

                    # Feed part 1 + 1.6s silence -> restores parasite, holds in grace_waiting, NOT sent yet
                    part1_pcm = _make_sine_pcm(210.0, 500, 16000, 0.30) + _make_silence_pcm16(1600)
                    res_p1 = _http_json(
                        url,
                        "/api/test/feed_continuous_pcm",
                        {"pcm_b64": base64.b64encode(part1_pcm).decode("ascii")},
                    )
                    assert res_p1["ok"] is True
                    assert len(restore_calls) > restores_before_cont, restore_calls
                    assert restore_calls[-1]["reason"] == "continuous_speech_start"
                    assert res_p1["continuous_state"] == "grace_waiting", res_p1
                    assert len(orca.sent) == sent_before_cont, "Unfinished sentence must NOT be sent early!"

                    # Feed 0.4s silence + part 2 + 1.6s silence -> merges & sends ONCE with full combined text
                    part2_pcm = _make_silence_pcm16(400) + _make_sine_pcm(250.0, 520, 16000, 0.30) + _make_silence_pcm16(1600)
                    _http_json(
                        url,
                        "/api/test/feed_continuous_pcm",
                        {"pcm_b64": base64.b64encode(part2_pcm).decode("ascii")},
                    )
                    deadline = time.monotonic() + 6.0
                    while time.monotonic() < deadline and len(orca.sent) <= sent_before_cont:
                        time.sleep(0.05)
                    assert len(orca.sent) == sent_before_cont + 1, orca.sent
                    assert orca.sent[-1] == (PARASITE_BOT_SID, merged_q), orca.sent[-1]

                    tele = _http_json(url, "/api/test/telemetry")
                    assert tele["winmm_enumerate_calls"] == 0 and tele["winmm_open_calls"] == 0, tele
                    assert tele["real_mic_opens"] == 0, tele
                    assert tele["continuous_vad"]["continuation_merges"] >= 1, tele["continuous_vad"]
                    assert tele["window_handoff"]["switch_to_orca_count"] == 2, tele["window_handoff"]
                    assert tele["window_handoff"]["restore_parasite_count"] >= 2, tele["window_handoff"]
                finally:
                    browser.close()
        finally:
            exit_evt.set()
            srv_thread.join(timeout=8.0)
            breeze.stop()

    assert not console_errors, f"Browser console/page errors: {console_errors}"
    assert hashlib.sha256(REAL_PRESETS_PATH.read_bytes()).hexdigest() == presets_before_sha, "presets.json modified!"
    print(
        "E2E test passed: v14 bot:parasite default, universal Orca handoff & F8/VAD restore, "
        "1.5s pause slider persistence, continuation merge, distilled TTS; 0 WinMM, 0 console errors."
    )


def main() -> int:
    test_bot_parasite_priority_and_fallback()
    test_deliverable_detection_and_spoken_distiller()
    test_pause_threshold_and_continuation_merge_unit()
    test_e2e_v14_handoff_slider_continuation_and_distill()
    print("ALL STEP 6 V14 REGRESSION CHECKS PASSED.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
