"""Isolated unit & Playwright regression tests for v18 (backend_version=18):
1. Head + Tail spoken distiller (`agent_command_policy.py`):
   (a) Automatically detects interactive tail questions / confirmations / choices in the last 1-2
       sentences (`？`/`?` or `要不要/是不是/需要我/你想先/接下来/你觉得/选哪/可以吗/行不行/按这个/直接开始`),
       excluding pure technical paths, URLs, code blocks, and ternary expressions.
   (b) When a long or structured reply triggers distillation and has an interactive tail prompt,
       outputs Head core conclusion (1-2 sentences) + crisp transition cue (`细节我放屏幕上了。` or
       `页面已经为你打开了。`) + COMPLETE preserved tail interactive prompt(s) without ever swallowing
       or truncating the closing question.
   (c) Relaxes distillation threshold for pure natural-language replies (no code/table/visual/files)
       from ~180 chars to ~260 chars so away-from-screen voice replies carry complete context.
   (d) Preserves zero leakage for `::orca-visual{...}`, filenames, paths, URLs, code blocks, and
       Markdown tables.
   (e) Pure long reports WITHOUT interactive tail prompts continue to close gracefully in Head-only mode.
2. Full isolated Playwright E2E verifying `backend_version=18`, v17 capabilities preserved
   (`cfg_scale=1.0`, `f08_lazy_alluring`, single-pass TTS, `bot:parasite`, progress bypass),
   0 WinMM calls, 0 real mic opens, 0 real Orca sends, 0 console/page errors, `presets.json` untouched.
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

from agent_command_policy import (
    CODE_BLOCK_SPOKEN_HINT,
    DELIVERABLE_OPENED_SPOKEN_HINT,
    LONG_REPLY_SPOKEN_HINT,
    PLAIN_TEXT_MAX_SPOKEN_CHARS,
    TAIL_BRIDGE_SPOKEN_HINT,
    VISUAL_OPENED_SPOKEN_HINT,
    detect_deliverable_artifact,
    is_interactive_tail_sentence,
    sanitize_for_speech,
    sanitize_for_speech_with_meta,
    should_switch_to_orca_window,
)
from orca_targets import DEFAULT_BOT_NAME, PRIMARY_BOT_NAME
from relay_bridge import CompanionOrca, ORCA_SINGLE_PASS_MAX_CHARS
from server import CompanionServer, _make_sine_pcm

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
PARASITE_BOT_SID = "18181818-1111-2222-3333-444444444444"
PARASITE_BOT_WT = "folder:parasite-v18-wt"
AGENT_DEV_SID = "11110000-2222-4333-8444-555566667777"
AGENT_DEV_WT = "folder:00001111-2222-4333-8444-555566667777"

TARGET_TAIL_Q = "下一步你是不是真的要这么做？是不是要按照我的推荐去做？"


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
    """In-process loopback Breeze mock recording every spoken text, voice_id, and cfg_scale."""

    def __init__(self, voice_id: str = VOICE_ID):
        self.voice_id = voice_id
        self.requests: List[Dict[str, Any]] = []
        self._lock = threading.Lock()
        self._pcm = _make_sine_pcm(240.0, 240, 24000, 0.28)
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


class _StubV18Orca(CompanionOrca):
    def __init__(self, replies: Dict[str, str]):
        super().__init__(chat_state_path=None, auto_rotate=False)
        self.replies = replies
        self.sent: List[Dict[str, Any]] = []
        self.rid_seq = 0
        self._last_rid: tuple[str, str] = ("", PARASITE_BOT_SID)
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
            self.sent.append({"cid": cid, "message": wire, "has_now": "--now" in args})
            self.rid_seq += 1
            rid = f"18181818-2222-3333-4444-{self.rid_seq:012d}"
            reply = self.replies.get(wire, f"收到：{wire}")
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
        raise RuntimeError(f"Unhandled stub orca args: {args}")


def _build_super_long_structured_reply(*, include_visual: bool, tail: str) -> str:
    visual_line = '::orca-visual{file="plan-compare-v18.html" title="方案对比"}\n' if include_visual else ""
    return (
        "## 语音伴侣架构评估与实施方案\n"
        "我已经完成全量排查，核心结论是推荐优先采用方案 A 的轻量定向改造，改动最小且零回归风险。\n"
        "方案 A 只调整口语提炼管线，既能保住末尾互动反问，又能把播报长度稳稳压在单次合成上限内。\n\n"
        "### 模块影响对照\n"
        "| 模块 | 改动规模 | 风险等级 |\n"
        "| --- | --- | --- |\n"
        "| agent_command_policy.py | 精准增强 | 低 |\n"
        "| relay_bridge.py | 版本与遥测 | 极低 |\n\n"
        "此外我还核对了 `C:\\workspace\\orca-voice-companion-ui\\relay_bridge.py`、"
        "`agent_command_policy.py`、`presets.json` 和 `report.md` 的依赖关系，"
        "并在 `/usr/local/lib/voice/check_pipeline.py` 里整理了性能对比脚本：\n"
        "```python\n"
        "def distill_head_tail(head, tail):\n"
        "    return f'{head}细节我放屏幕上了。{tail}'\n"
        "```\n"
        f"{visual_line}"
        "补充说明还包括过去三个版本的平均首字延迟曲线、静音阈值实测数据、线程锁争用采样以及回退方案清单，"
        "完整基准报告见 https://example.com/benchmarks/v18-report.json?mode=full。\n\n"
        f"{tail}"
    )


def test_unit_head_tail_distiller() -> None:
    # 1. Super-long structured analysis WITH ::orca-visual + code + table + filenames + exact tail question
    long_with_visual_and_q = _build_super_long_structured_reply(include_visual=True, tail=TARGET_TAIL_Q)
    d1 = detect_deliverable_artifact(long_with_visual_and_q)
    assert d1["has_deliverable"] is True and "orca_visual" in d1["kinds"], d1
    s1 = sanitize_for_speech_with_meta(long_with_visual_and_q, deliverable=d1)
    spoken1 = s1["spoken"]
    assert s1["distilled"] is True and s1["truncated"] is True, s1
    assert s1["tail_question_preserved"] is True and s1["distill_mode"] == "head_tail", s1
    assert "方案 A" in spoken1, f"Head conclusion missing: {spoken1!r}"
    assert VISUAL_OPENED_SPOKEN_HINT in spoken1, f"Visual transition cue missing: {spoken1!r}"
    assert TARGET_TAIL_Q in spoken1 and spoken1.endswith(TARGET_TAIL_Q), f"Tail question truncated or lost: {spoken1!r}"
    assert len(spoken1) <= ORCA_SINGLE_PASS_MAX_CHARS, (len(spoken1), spoken1)
    for forbidden in (
        "::orca-visual",
        "plan-compare-v18.html",
        ".html",
        "relay_bridge.py",
        "agent_command_policy.py",
        "presets.json",
        "report.md",
        "check_pipeline.py",
        "C:\\workspace",
        "/usr/local/lib",
        "https://",
        "```",
        "| --- |",
        "def distill_head_tail",
    ):
        assert forbidden not in spoken1, f"Forbidden token {forbidden!r} leaked: {spoken1!r}"

    # 2. Super-long structured analysis WITHOUT ::orca-visual + exact tail question -> Head + "细节我放屏幕上了。" + Tail
    long_no_visual_with_q = _build_super_long_structured_reply(include_visual=False, tail=TARGET_TAIL_Q)
    d2 = detect_deliverable_artifact(long_no_visual_with_q)
    s2 = sanitize_for_speech_with_meta(long_no_visual_with_q, deliverable=d2)
    spoken2 = s2["spoken"]
    assert s2["distilled"] is True and s2["truncated"] is True, s2
    assert s2["tail_question_preserved"] is True and s2["distill_mode"] == "head_tail", s2
    assert "方案 A" in spoken2, spoken2
    assert TAIL_BRIDGE_SPOKEN_HINT in spoken2, f"Expected transition cue {TAIL_BRIDGE_SPOKEN_HINT!r} in {spoken2!r}"
    assert spoken2.endswith(TARGET_TAIL_Q), f"Tail question must be preserved completely at end: {spoken2!r}"
    for forbidden in (
        "relay_bridge.py",
        "agent_command_policy.py",
        "presets.json",
        "report.md",
        "C:\\workspace",
        "https://",
        "```",
        "| --- |",
        "def distill_head_tail",
    ):
        assert forbidden not in spoken2, f"Forbidden token {forbidden!r} leaked: {spoken2!r}"

    # 3. Interactive closing cues WITHOUT question marks are all detected and preserved intact
    cue_endings = [
        "要不要我现在就开始处理。",
        "是不是先按第一版口径推进。",
        "需要我顺手把单元测试也一起补齐。",
        "你想先看效果演示还是先改核心代码。",
        "接下来你打算先动哪一块。",
        "你觉得这个拆分节奏还合适。",
        "这两个实现方案你选哪一个。",
        "按这个思路改完直接发布可以吗。",
        "先保留旧接口做兼容行不行。",
        "按这个配置直接落地就好。",
        "没问题的话我就直接开始了。",
    ]
    for ending in cue_endings:
        reply = _build_super_long_structured_reply(include_visual=False, tail=ending)
        meta = sanitize_for_speech_with_meta(reply)
        assert meta["distilled"] is True and meta["tail_question_preserved"] is True, (ending, meta)
        assert meta["distill_mode"] == "head_tail", (ending, meta)
        assert TAIL_BRIDGE_SPOKEN_HINT in meta["spoken"], (ending, meta["spoken"])
        assert meta["spoken"].endswith(ending), (ending, meta["spoken"])

    # 4. Pure natural-language reply between 180 and 260 chars is NOT truncated (relaxed threshold ~260)
    plain_225 = (
        "这次排查下来整体情况非常清晰，你的本地推理显卡显存余量还很充足，音频流从接收到播放的端到端延迟一直稳定在可接受范围内。"
        "之所以刚才偶尔觉得对话断掉，不是因为语音引擎慢，而是长回复提炼把末尾那句反问裁掉了，你离屏听的时候没接到下一拍。"
        "改成首尾保留以后，核心结论和最后要你拍板的问题都会完整念出来，既不用盯着屏幕翻长文，也不会漏掉任何关键确认步骤。"
        "你今天下午有空的话，咱们直接用真实长对话多测几轮看看体感怎么样？"
    )
    assert 195 <= len(plain_225) <= PLAIN_TEXT_MAX_SPOKEN_CHARS, len(plain_225)
    d_plain = detect_deliverable_artifact(plain_225)
    assert d_plain["has_deliverable"] is False, d_plain
    s_plain = sanitize_for_speech_with_meta(plain_225, deliverable=d_plain)
    assert s_plain["distilled"] is False and s_plain["truncated"] is False, s_plain
    assert s_plain["spoken"] == plain_225, s_plain
    sw_plain = should_switch_to_orca_window(d_plain, s_plain)
    assert sw_plain["should_switch"] is False, sw_plain

    # 5. Pure natural-language reply > 260 chars WITH tail question -> Head + Tail + switch
    plain_310 = (
        "这次排查下来整体情况非常清晰，你的本地推理显卡显存余量还很充足，音频流从接收到播放的端到端延迟一直稳定在可接受范围内。"
        "我们逐段对比了前三个版本的缓冲策略、分片大小和并发锁耗时，发现真正的体验断点并不在底层推理速度，而是对话流设计里把结尾的互动确认截断了。"
        "尤其是当助手给出较长的分析或方案对比时，最后往往会顺着上下文抛出一个关键的拍板问题，如果语音提炼机械截断尾部，你在远离屏幕时就会彻底错过这一拍。"
        "此外在长文播报时，适当放宽纯口语场景的长度上限，能让远离屏幕的连续交流自然很多，不需要每说两句话就切回桌面翻全文。"
        "等会儿改完之后，要不要先拿你平时最常用的方案讨论场景来跑一遍实测？"
    )
    assert PLAIN_TEXT_MAX_SPOKEN_CHARS < len(plain_310) < 360, len(plain_310)
    d_plain_long = detect_deliverable_artifact(plain_310)
    s_plain_long = sanitize_for_speech_with_meta(plain_310, deliverable=d_plain_long)
    assert s_plain_long["distilled"] is True and s_plain_long["truncated"] is True, s_plain_long
    assert s_plain_long["tail_question_preserved"] is True and s_plain_long["distill_mode"] == "head_tail", s_plain_long
    assert TAIL_BRIDGE_SPOKEN_HINT in s_plain_long["spoken"], s_plain_long
    assert s_plain_long["spoken"].endswith("等会儿改完之后，要不要先拿你平时最常用的方案讨论场景来跑一遍实测？"), s_plain_long
    sw_plain_long = should_switch_to_orca_window(d_plain_long, s_plain_long)
    assert sw_plain_long["should_switch"] is True, sw_plain_long

    # 6. Pure long structured report WITHOUT tail question -> graceful Head-only closing (no false positive)
    pure_report_tail = "接下来系统会自动执行定时备份并归档运行日志，全部巡检记录均已入库留档。"
    pure_report = _build_super_long_structured_reply(include_visual=False, tail=pure_report_tail)
    d_rep = detect_deliverable_artifact(pure_report)
    s_rep = sanitize_for_speech_with_meta(pure_report, deliverable=d_rep)
    assert s_rep["distilled"] is True and s_rep["truncated"] is True, s_rep
    assert s_rep["tail_question_preserved"] is False and s_rep["distill_mode"] == "head_only", s_rep
    assert CODE_BLOCK_SPOKEN_HINT in s_rep["spoken"], s_rep
    assert TAIL_BRIDGE_SPOKEN_HINT not in s_rep["spoken"], s_rep
    assert len(s_rep["spoken"]) <= 195, (len(s_rep["spoken"]), s_rep["spoken"])

    # 7. Pure technical paths / URLs / ternary / code are NEVER treated as interactive tail prompts,
    #    and filenames embedded inside a real tail question are stripped cleanly without leaking.
    for non_interactive in (
        "https://example.com/api?token=123",
        "C:\\workspace\\orca-voice-companion-ui\\server.py",
        "::orca-visual{file='demo.html'}",
        "result = ok ? 1 : 0",
        "def check_status(): return True",
        "?",
        "接下来系统会自动重启监控守护进程。",
    ):
        assert is_interactive_tail_sentence(non_interactive) is False, non_interactive

    tail_with_files = _build_super_long_structured_reply(
        include_visual=False,
        tail="要不要我现在直接帮你修改 relay_bridge.py 和 server.py？",
    )
    s_files = sanitize_for_speech_with_meta(tail_with_files)
    assert s_files["tail_question_preserved"] is True and s_files["distill_mode"] == "head_tail", s_files
    assert "relay_bridge.py" not in s_files["spoken"] and "server.py" not in s_files["spoken"], s_files["spoken"]
    assert "要不要我现在直接帮你修改相关文件？" in s_files["spoken"], s_files["spoken"]

    # Direct sanitize_for_speech convenience wrapper matches meta["spoken"]
    assert sanitize_for_speech(long_no_visual_with_q) == spoken2

    print("Unit test passed: v18 Head+Tail distiller, relaxed 260-char plain threshold, zero leakage, and non-question closing.")


def test_browser_e2e_v18_tail_question_distill() -> None:
    presets_sha_before = hashlib.sha256(REAL_PRESETS_PATH.read_bytes()).hexdigest()
    breeze = _StubBreezeServer(voice_id=VOICE_ID)
    breeze.start()

    q_structured_tail = "帮我全面分析一下这次改造方案并给我建议"
    reply_structured_tail = _build_super_long_structured_reply(include_visual=True, tail=TARGET_TAIL_Q)

    q_plain_225 = "简单解释一下为什么之前会漏掉反问"
    reply_plain_225 = (
        "这次排查下来整体情况非常清晰，你的本地推理显卡显存余量还很充足，音频流从接收到播放的端到端延迟一直稳定在可接受范围内。"
        "之所以刚才偶尔觉得对话断掉，不是因为语音引擎慢，而是长回复提炼把末尾那句反问裁掉了，你离屏听的时候没接到下一拍。"
        "改成首尾保留以后，核心结论和最后要你拍板的问题都会完整念出来，既不用盯着屏幕翻长文，也不会漏掉任何关键确认步骤。"
        "你今天下午有空的话，咱们直接用真实长对话多测几轮看看体感怎么样？"
    )

    q_pure_report = "输出一份完整的系统巡检报告"
    reply_pure_report = _build_super_long_structured_reply(
        include_visual=False,
        tail="全部巡检指标均在正常基线范围内，本次任务已完成归档。",
    )

    orca = _StubV18Orca(
        {
            q_structured_tail: reply_structured_tail,
            q_plain_225: reply_plain_225,
            q_pure_report: reply_pure_report,
        }
    )
    switch_calls: List[Dict[str, Any]] = []
    restore_calls: List[Dict[str, Any]] = []

    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        presets_path = td_path / "presets.json"
        presets_path.write_bytes(REAL_PRESETS_PATH.read_bytes())
        policy_path = td_path / "chat-policy.json"
        policy_path.write_text(json.dumps({"ordinary_chat": True, "auto_send_on_release": True}), encoding="utf-8")
        target_cfg_path = td_path / "orca-target.json"
        filler_cache_dir = td_path / "filler_cache"
        filler_cfg_path = td_path / "thinking-filler.json"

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
                chat_config_path=td_path / "chat-backend.json",
                orca_target_config_path=target_cfg_path,
                orca_target_cli_runner=_StubDiscoveryCli(),
                auto_discover_orca_targets=True,
                async_prefetch_orca_targets=False,
                filler_cache_dir=filler_cache_dir,
                filler_config_path=filler_cfg_path,
                vad_config_path=td_path / "continuous-vad.json",
                allow_filler_warm=False,
            )
            srv.bridge.orca = orca
            srv.bridge.set_window_handoff_callbacks(
                on_switch_to_orca=lambda info: (switch_calls.append(dict(info)), True)[1],
                on_restore_parasite=lambda info: (restore_calls.append(dict(info)), True)[1],
            )
            runner = await srv.start()
            holder["server"] = srv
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
            # 1. Verify /api/status v18+ contract & v17 preserved capabilities
            status = _http_json(url, "/api/status")
            assert status["backend_version"] >= 18, status
            assert status["tts_generation_mode"]["cfg_scale"] == 1.0, status["tts_generation_mode"]
            assert status["tts_generation_mode"]["voice_id"] == VOICE_ID, status["tts_generation_mode"]
            assert status["orca_target"]["id"] == f"bot:{PRIMARY_BOT_NAME}", status["orca_target"]
            assert status["progress_companion"]["progress_query_bypass_enabled"] is True
            assert status["spoken_distiller"]["mode"] == "head_tail", status["spoken_distiller"]
            assert status["spoken_distiller"]["plain_text_max_chars"] == PLAIN_TEXT_MAX_SPOKEN_CHARS
            assert len(breeze.requests) == 0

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
                    page.wait_for_function("() => window.__ORCA_VOICE_DEBUG__?.getSnapshot().backendVersion >= 18")

                    # Disable thinking filler so Breeze requests contain ONLY formal spoken replies
                    _http_json(url, "/api/thinking_filler", {"enabled": False})

                    # 2. Turn 1: Super-long structured analysis with tail question -> Head + Tail TTS, full screen text
                    breeze.requests.clear()
                    _http_json(
                        url,
                        "/api/test/run_text_turn",
                        {"text": q_structured_tail, "allow_chat": True, "auto_confirm": True, "wait_settled": True},
                    )
                    assert len(breeze.requests) == 1, f"Expected single-pass TTS, got {breeze.requests}"
                    req1 = breeze.requests[0]
                    assert req1["voice_id"] == VOICE_ID and req1["cfg_scale"] == "1.0", req1
                    spoken1 = req1["text"]
                    assert "方案 A" in spoken1 and TARGET_TAIL_Q in spoken1 and spoken1.endswith(TARGET_TAIL_Q), spoken1
                    for forbidden in ("::orca-visual", "plan-compare-v18.html", "relay_bridge.py", "presets.json", "```", "| --- |"):
                        assert forbidden not in spoken1, (forbidden, spoken1)
                    page.wait_for_function(
                        "() => window.__ORCA_VOICE_DEBUG__.getSnapshot().turnResult.includes('plan-compare-v18.html')",
                        timeout=3000,
                    )
                    snap1 = page.evaluate("() => window.__ORCA_VOICE_DEBUG__.getSnapshot()")
                    assert "plan-compare-v18.html" in snap1["turnResult"] and TARGET_TAIL_Q in snap1["turnResult"]
                    assert len(switch_calls) == 1, switch_calls

                    # 3. Turn 2: Pure 225-char natural-language reply -> spoken verbatim, NO truncation, NO window switch
                    breeze.requests.clear()
                    _http_json(
                        url,
                        "/api/test/run_text_turn",
                        {"text": q_plain_225, "allow_chat": True, "auto_confirm": True, "wait_settled": True},
                    )
                    assert len(breeze.requests) == 1, breeze.requests
                    assert breeze.requests[0]["text"] == reply_plain_225, breeze.requests[0]
                    assert len(switch_calls) == 1, f"225-char plain reply must NOT switch window: {switch_calls}"

                    # 4. Turn 3: Pure long structured report WITHOUT tail question -> graceful Head-only closing
                    breeze.requests.clear()
                    _http_json(
                        url,
                        "/api/test/run_text_turn",
                        {"text": q_pure_report, "allow_chat": True, "auto_confirm": True, "wait_settled": True},
                    )
                    assert len(breeze.requests) == 1, breeze.requests
                    spoken3 = breeze.requests[0]["text"]
                    assert "方案 A" in spoken3 and CODE_BLOCK_SPOKEN_HINT in spoken3, spoken3
                    assert TAIL_BRIDGE_SPOKEN_HINT not in spoken3, spoken3
                    for forbidden in ("relay_bridge.py", "presets.json", "```", "| --- |", "https://"):
                        assert forbidden not in spoken3, (forbidden, spoken3)
                    assert len(switch_calls) == 2, switch_calls

                    # 5. Telemetry & strict isolation audit
                    tele = _http_json(url, "/api/test/telemetry")
                    san_events = [e for e in tele["events"] if e.get("event") == "spoken_sanitized"]
                    assert len(san_events) >= 3, san_events
                    assert san_events[0]["distill_mode"] == "head_tail" and san_events[0]["tail_question_preserved"] is True
                    assert san_events[1]["distill_mode"] == "passthrough" and san_events[1]["truncated"] is False
                    assert san_events[2]["distill_mode"] == "head_only" and san_events[2]["tail_question_preserved"] is False
                    assert tele["winmm_enumerate_calls"] == 0 and tele["winmm_open_calls"] == 0, tele
                    assert tele["real_mic_opens"] == 0, tele
                    assert len(orca.sent) == 3, orca.sent
                finally:
                    browser.close()
        finally:
            exit_evt.set()
            srv_thread.join(timeout=8.0)
            breeze.stop()

    assert not console_errors, f"Console/page errors detected: {console_errors}"
    assert hashlib.sha256(REAL_PRESETS_PATH.read_bytes()).hexdigest() == presets_sha_before, "presets.json modified!"
    print(
        "Browser E2E passed: v18 Head+Tail distillation preserves tail questions with zero leakage, "
        "225-char plain reply stays verbatim without window switch, pure long report closes gracefully, "
        "v17 capabilities intact, 0 WinMM, 0 console errors, 0 real sends."
    )


def main() -> int:
    test_unit_head_tail_distiller()
    test_browser_e2e_v18_tail_question_distill()
    print("\nALL STEP 10 V18 HEAD+TAIL DISTILLER REGRESSION CHECKS PASSED.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
