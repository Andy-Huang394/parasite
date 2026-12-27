"""Isolated unit & Playwright E2E regression suite for v25 + v26 + v27 + v28 (backend_version=28):
1. Three-Layer Anti-Empty-Promise Safeguards:
   (a) Expanded creation/dev/execution verb+object routing in `decision_router.py`
       (e.g. "写一个贪吃蛇网页游戏" -> `execute_orca`).
   (b) Fast-brain `[DISPATCH_ORCA]` real-dispatch fallback protocol: stripped across SSE chunk
       boundaries, NEVER spoken by Breeze TTS or shown in UI, immediately dispatches to background
       `bot:parasite`.
   (c) Empty `active_bg_task` anti-hallucination system constraint injection.
2. Zero-Focus-Stealing Reveal (`SW_SHOWNOACTIVATE` + `SetWindowPos(HWND_TOPMOST, SWP_NOACTIVATE)`,
   0 `SetForegroundWindow` calls) + Persistent Do-Not-Disturb (`do_not_disturb`) toggle blocking
   auto window switch on deliverable delivery while keeping spoken summary & lightweight notice.
3. Refined 3rd Form Factor Mini Orb (v26):
   - Compact 62px orb body (60-64px) inside a 104x104 zero-invisible-box transparent overlay,
   - Full-screen free orb-body coordinate clamping (allowing transparent outer margin beyond screen
     bounds so the 62px orb reaches all 4 edges & all 4 corners),
   - Edge Dock auto-snap (<= 28px), 1.5s idle half-hide (~45%-50% visible peek), instant slide-out
     on hover / F8 / voice / speaking, and graceful re-peek on return to idle,
   - Adaptive inward 2-line translucent speech bubble direction (`left->right`, `right->left`,
     `top->bottom`, `bottom/center->top`) with 2.5s auto-fade,
   - Bolder & taller pure-black vertical bar eyes across Mini Orb, Compact Float, and Wide Console.

Strict safety guarantees:
- 0 real Orca sends (never touches real `bot:parasite` or `agent 开发`),
- 0 WinMM calls, 0 real mic opens, 0 real Breeze hits, 0 console/page errors,
- Byte-identical `presets.json`, `%LOCALAPPDATA%\\Orca Voice Companion\\dual-brain.json`, and
  `web/assets/parasite-icon.png`.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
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
from typing import Any, Dict, List, Optional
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

from agent_command_policy import sanitize_for_speech  # noqa: E402
from decision_router import classify_rules_decision  # noqa: E402
from dual_brain import (  # noqa: E402
    DISPATCH_ORCA_MARKER,
    DispatchMarkerStreamFilter,
    FAST_BRAIN_SYSTEM_PROMPT,
    NO_ACTIVE_BG_TASK_CONSTRAINT,
    SharedContextLedger,
    local_dual_brain_config_path,
    strip_dispatch_orca_marker,
)
from frameless_host import (  # noqa: E402
    COMPACT_WIDTH_DIP,
    DEFAULT_HEIGHT_DIP,
    DEFAULT_STARTUP_HEIGHT_DIP,
    DEFAULT_STARTUP_WIDTH_DIP,
    DWMNCRP_DISABLED,
    DWMWA_NCRENDERING_POLICY,
    FramelessWebViewWindow,
    HWND_TOPMOST,
    WIDE_WIDTH_DIP,
    MINI_ORB_CANVAS_DIP,
    MINI_ORB_DIAMETER_DIP,
    MINI_ORB_EDGE_SNAP_DIP,
    MINI_ORB_EXPANDED_H_HEIGHT_DIP,
    MINI_ORB_EXPANDED_H_WIDTH_DIP,
    MINI_ORB_EXPANDED_V_HEIGHT_DIP,
    MINI_ORB_EXPANDED_V_WIDTH_DIP,
    MINI_ORB_HEIGHT_DIP,
    MINI_ORB_PEEK_IDLE_DELAY_S,
    MINI_ORB_WIDTH_DIP,
    OrbEdgeDockStateMachine,
    RGN_OR,
    SW_RESTORE,
    SW_SHOW,
    SW_SHOWNOACTIVATE,
    SWP_NOACTIVATE,
    SWP_NOMOVE,
    SWP_NOSIZE,
    SWP_SHOWWINDOW,
    WS_BORDER,
    WS_CAPTION,
    WS_DLGFRAME,
    WS_EX_APPWINDOW,
    WS_EX_NOACTIVATE,
    WS_EX_TOPMOST,
    WS_POPUP,
    WS_THICKFRAME,
    WS_VISIBLE,
    apply_orb_window_region,
    build_mini_orb_window_styles,
    clamp_orb_body_to_bounds,
    clamp_orb_window_rect,
    clear_window_region,
    compute_orb_edge_dock,
    compute_orb_window_region_spec,
    get_orb_window_layout,
    load_orb_position,
    reveal_window_noactivate,
    save_orb_position,
)
from server import CompanionServer  # noqa: E402

REAL_PRESETS_PATH = PROJECT_DIR / "presets.json"
REAL_DUAL_BRAIN_PATH = local_dual_brain_config_path()
REAL_ICON_PATH = PROJECT_DIR / "web" / "assets" / "parasite-icon.png"
SCREENSHOT_DIR = PROJECT_DIR / "screenshots"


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
PARASITE_BOT_SID = "dddd1111-2222-3333-4444-555566667777"
PARASITE_BOT_WT = "wt_parasite_v25"


def _sha256_or_none(path: Optional[Path]) -> Optional[str]:
    if path is None or not path.is_file():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_sine_pcm16(freq_hz: float, duration_ms: int, rate: int = 24000, amp: float = 0.25) -> bytes:
    n = max(1, int(rate * duration_ms / 1000.0))
    t = np.arange(n, dtype=np.float32) / float(rate)
    wave = amp * (0.78 * np.sin(2.0 * math.pi * freq_hz * t) + 0.22 * np.sin(2.0 * math.pi * (freq_hz * 2.0) * t))
    pcm = np.clip(wave * 32767.0, -32768, 32767).astype("<i2")
    return pcm.tobytes()


class _FakeBreezeServer:
    def __init__(self, delay_s: float = 0.01) -> None:
        self.delay_s = delay_s
        self.requests: List[Dict[str, str]] = []
        self._pcm = _make_sine_pcm16(230.0, 260, rate=24000, amp=0.26)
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


class _MockGeminiNativeV25Server:
    """Mock Gemini Native SSE server supporting normal replies and split `[DISPATCH_ORCA]` fallback tests."""

    def __init__(self) -> None:
        self.requests: List[Dict[str, Any]] = []
        self.next_chunks: Optional[List[str]] = None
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
                sys_text = ""
                si = body.get("systemInstruction")
                if isinstance(si, dict) and si.get("parts"):
                    sys_text = str(si["parts"][0].get("text", ""))
                with parent._lock:
                    parent.requests.append({"path": self.path, "sys_text": sys_text, "body": body})
                    custom_chunks = parent.next_chunks
                    parent.next_chunks = None

                gen_cfg = body.get("generationConfig") or {}
                if gen_cfg.get("maxOutputTokens") == 1:
                    chunks = ["ok"]
                elif "极简、自然、口语化的中文只回一句话" in sys_text:
                    chunks = ["好的，", "我让后台帮你把贪吃蛇网页游戏做起来。"]
                elif custom_chunks is not None:
                    chunks = custom_chunks
                else:
                    chunks = ["你好呀，", "我现在随时在线陪你聊天。"]

                frames = []
                for ch in chunks:
                    evt = {"candidates": [{"content": {"role": "model", "parts": [{"text": ch}]}}]}
                    frames.append(f"data: {json.dumps(evt, ensure_ascii=False)}\n\n".encode("utf-8"))
                payload = b"".join(frames)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Connection", "keep-alive")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                self.wfile.flush()

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}/v1beta"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


class _StubBgOrca:
    def __init__(self) -> None:
        self.chat_id = "isolated-v25-chat"
        self.worktree_id = "wt-isolated-v25"
        self.sent_turns: List[Dict[str, Any]] = []
        self.turn_started = threading.Event()
        self.turn_finished = threading.Event()
        self._gate: Optional[threading.Event] = None
        self._reply = "后台任务已完成。"

    def arm_gate(self, reply: str) -> threading.Event:
        self._reply = reply
        self._gate = threading.Event()
        self.turn_started.clear()
        self.turn_finished.clear()
        return self._gate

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
        on_sent=None,
        **_kwargs,
    ) -> str:
        before_send()
        self.sent_turns.append({"text": text, "session_id": session_id, "target_label": target_label})
        self.turn_started.set()
        if on_sent is not None:
            on_sent(
                {
                    "before": {"entries": []},
                    "session_id": session_id,
                    "request_id": "11111111-1111-4111-8111-111111111111",
                    "steered": False,
                    "read_fn": lambda: {
                        "entries": [{"kind": "tool", "name": "write_file", "state": "running", "text": "正在编写 snake.html"}]
                    },
                }
            )
        if self._gate is not None:
            deadline = time.monotonic() + 8.0
            while not self._gate.is_set() and time.monotonic() < deadline and alive():
                time.sleep(0.02)
        self.turn_finished.set()
        return self._reply


def _api_get(base_url: str, path: str) -> Dict[str, Any]:
    with urllib.request.urlopen(f"{base_url}{path}", timeout=6) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _api_post(base_url: str, path: str, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    data = json.dumps(payload or {}).encode("utf-8")
    req = urllib.request.Request(
        f"{base_url}{path}",
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _wait_until(pred, timeout_s: float = 6.0, interval_s: float = 0.04) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(interval_s)
    return bool(pred())


def test_unit_v25_safeguards_noactivate_and_orb_bounds() -> None:
    # 1(a). Creation/dev/execution verb+object routing -> execute_orca
    exec_cases = [
        "帮我写一个贪吃蛇网页游戏",
        "写个贪吃蛇游戏",
        "给我做一个贪吃蛇",
        "帮我搞个HTML小工具",
        "画一张系统架构图",
        "帮我画个图",
        "做个数据对比表",
        "帮我做张表",
        "生成一个产品介绍PPT",
        "帮我制作一个宣传视频",
        "写个自动化Python脚本",
        "开发一个待办小程序应用",
        "写份项目技术文档",
        "实现一个网页版五子棋程序",
        "弄个番茄钟网页工具",
    ]
    for utterance in exec_cases:
        dec = classify_rules_decision(utterance, has_active_bg_task=False)
        assert dec["label"] == "execute_orca", f"Expected execute_orca for {utterance!r}, got {dec}"

    # Verify non-execution pure chat / concept / text-transform stays chitchat_fast
    chitchat_cases = [
        "什么是贪吃蛇游戏？",
        "介绍一下HTML和CSS的区别",
        "写一段表达感谢的祝福文案",
        "帮我把这句话翻译成英文",
        "今天有点累，陪我聊两句吧",
    ]
    for utterance in chitchat_cases:
        dec = classify_rules_decision(utterance, has_active_bg_task=False)
        assert dec["label"] == "chitchat_fast", f"Expected chitchat_fast for {utterance!r}, got {dec}"

    # 1(b). Streaming `[DISPATCH_ORCA]` stripping across arbitrary chunk splits
    flt = DispatchMarkerStreamFilter()
    emitted_parts = [
        flt.feed("好的，我马上派后台"),
        flt.feed("帮你做。["),
        flt.feed("DISPATCH_"),
        flt.feed("ORCA]"),
        flt.flush(),
    ]
    joined = "".join(emitted_parts)
    assert flt.triggered is True
    assert "DISPATCH_ORCA" not in joined and "[" not in joined, repr(joined)
    assert "好的，我马上派后台帮你做。" == joined

    stripped, det = strip_dispatch_orca_marker("没问题，交给我后台处理。[DISPATCH_ORCA]")
    assert det is True and "DISPATCH_ORCA" not in stripped
    assert "DISPATCH_ORCA" not in sanitize_for_speech("好的，交给后台 [DISPATCH_ORCA]")
    assert DISPATCH_ORCA_MARKER in FAST_BRAIN_SYSTEM_PROMPT
    assert "没有任何工具与执行能力" in FAST_BRAIN_SYSTEM_PROMPT

    # 1(c). Anti-hallucination constraint when active_bg_task is empty vs active
    ledger = SharedContextLedger()
    msgs_idle = ledger.build_fast_brain_messages("刚才那事做好了吗", has_active_bg_task=False)
    sys_idle = msgs_idle[0]["content"]
    assert NO_ACTIVE_BG_TASK_CONSTRAINT in sys_idle
    assert "当前后台无任何运行中任务" in sys_idle and "严禁编造后台正在处理" in sys_idle

    ledger.set_open_commitment(
        task_id="t-1",
        user_request="写贪吃蛇网页游戏",
        target_label="parasite",
        session_id=PARASITE_BOT_SID,
    )
    msgs_busy = ledger.build_fast_brain_messages("聊点别的", has_active_bg_task=True)
    sys_busy = msgs_busy[0]["content"]
    assert "共享短期账本·活跃后台任务" in sys_busy
    assert "当前后台无任何运行中任务" not in sys_busy

    # Even if ledger has stale openCommitment, explicit has_active_bg_task=False enforces idle anti-hallucination guard!
    msgs_forced_idle = ledger.build_fast_brain_messages("现在后台有任务吗", has_active_bg_task=False)
    assert "当前后台无任何运行中任务" in msgs_forced_idle[0]["content"]

    # 2(a). Win32 NOACTIVATE zero-focus-stealing reveal verification
    class _MockUser32:
        def __init__(self, *, visible: bool, iconic: bool) -> None:
            self.visible = visible
            self.iconic = iconic
            self.show_calls: List[tuple[int, int]] = []
            self.pos_calls: List[tuple[int, Any, int]] = []
            self.fg_calls: List[int] = []

        def IsWindow(self, h: int) -> bool:
            return h > 0

        def IsWindowVisible(self, _h: int) -> bool:
            return self.visible

        def IsIconic(self, _h: int) -> bool:
            return self.iconic

        def ShowWindow(self, h: int, cmd: int) -> bool:
            self.show_calls.append((h, cmd))
            return True

        def SetWindowPos(self, h: int, insert_after: Any, _x: int, _y: int, _cx: int, _cy: int, flags: int) -> bool:
            self.pos_calls.append((h, insert_after, flags))
            return True

        def SetForegroundWindow(self, h: int) -> bool:
            self.fg_calls.append(h)
            return True

    for vis, ico in ((False, False), (True, True), (True, False)):
        u32 = _MockUser32(visible=vis, iconic=ico)
        res = reveal_window_noactivate(12345, user32_api=u32)
        assert res["revealed"] is True and res["activated"] is False and res["no_activate"] is True
        assert len(u32.fg_calls) == 0, f"SetForegroundWindow MUST NEVER be called! {u32.fg_calls}"
        for _, cmd in u32.show_calls:
            assert cmd == SW_SHOWNOACTIVATE, f"Expected SW_SHOWNOACTIVATE, got {cmd}"
            assert cmd not in (SW_RESTORE, SW_SHOW)
        assert len(u32.pos_calls) == 1
        _, insert_after, flags = u32.pos_calls[0]
        assert insert_after is HWND_TOPMOST
        expected_flags = SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW
        assert (flags & expected_flags) == expected_flags, hex(flags)

    # 3(b). v26 Compact 62px Mini Orb geometry, orb-body full-screen clamping, Edge Dock & state machine
    assert 60 <= MINI_ORB_DIAMETER_DIP <= 64, MINI_ORB_DIAMETER_DIP
    assert MINI_ORB_DIAMETER_DIP == 62
    assert MINI_ORB_WIDTH_DIP == MINI_ORB_CANVAS_DIP == 104
    assert MINI_ORB_HEIGHT_DIP == MINI_ORB_CANVAS_DIP == 104
    assert MINI_ORB_EDGE_SNAP_DIP == 28

    compact_lay = get_orb_window_layout(False)
    assert compact_lay["width_dip"] == 104 and compact_lay["height_dip"] == 104
    assert compact_lay["orb_off_x_dip"] == 21 and compact_lay["orb_off_y_dip"] == 21

    # Orb-body full-screen clamping MUST allow transparent padding outside screen bounds so the 62px orb
    # reaches all 4 physical edges and all 4 corners cleanly!
    tl = clamp_orb_body_to_bounds(-50, -40, 62, 0, 0, 1920, 1080, orb_off_x=21, orb_off_y=21)
    assert (tl["orb_x"], tl["orb_y"]) == (0, 0), tl
    assert (tl["win_x"], tl["win_y"]) == (-21, -21), tl  # transparent margin legally outside screen!

    tr = clamp_orb_body_to_bounds(5000, -100, 62, 0, 0, 1920, 1080, orb_off_x=21, orb_off_y=21)
    assert (tr["orb_x"], tr["orb_y"]) == (1920 - 62, 0), tr
    assert (tr["win_x"], tr["win_y"]) == (1920 - 62 - 21, -21), tr

    bl = clamp_orb_body_to_bounds(-99, 5000, 62, 0, 0, 1920, 1080, orb_off_x=21, orb_off_y=21)
    assert (bl["orb_x"], bl["orb_y"]) == (0, 1080 - 62), bl
    assert (bl["win_x"], bl["win_y"]) == (-21, 1080 - 62 - 21), bl

    br = clamp_orb_body_to_bounds(5000, 5000, 62, 0, 0, 1920, 1080, orb_off_x=21, orb_off_y=21)
    assert (br["orb_x"], br["orb_y"]) == (1920 - 62, 1080 - 62), br
    assert (br["win_x"], br["win_y"]) == (1920 - 62 - 21, 1080 - 62 - 21), br

    # Edge Dock snap (<= 28px), half-hide ratio (45%-50% visible), and adaptive inward bubble direction
    dock_left = compute_orb_edge_dock(18, 420, 62, 0, 0, 1920, 1080)
    assert dock_left["dock_edge"] == "left" and dock_left["orb_x"] == 0, dock_left
    assert dock_left["peek_x"] < 0 and 0.45 <= dock_left["visible_ratio"] <= 0.50, dock_left
    assert dock_left["bubble_dir"] == "right", dock_left

    dock_right = compute_orb_edge_dock(1920 - 62 - 20, 420, 62, 0, 0, 1920, 1080)
    assert dock_right["dock_edge"] == "right" and dock_right["orb_x"] == 1920 - 62, dock_right
    assert dock_right["peek_x"] > 1920 - 62 and 0.45 <= dock_right["visible_ratio"] <= 0.50, dock_right
    assert dock_right["bubble_dir"] == "left", dock_right

    dock_top = compute_orb_edge_dock(900, 16, 62, 0, 0, 1920, 1080)
    assert dock_top["dock_edge"] == "top" and dock_top["orb_y"] == 0, dock_top
    assert dock_top["peek_y"] < 0 and 0.45 <= dock_top["visible_ratio"] <= 0.50, dock_top
    assert dock_top["bubble_dir"] == "bottom", dock_top

    dock_bottom = compute_orb_edge_dock(900, 1080 - 62 - 12, 62, 0, 0, 1920, 1080)
    assert dock_bottom["dock_edge"] == "bottom" and dock_bottom["orb_y"] == 1080 - 62, dock_bottom
    assert dock_bottom["peek_y"] > 1080 - 62 and 0.45 <= dock_bottom["visible_ratio"] <= 0.50, dock_bottom
    assert dock_bottom["bubble_dir"] == "top", dock_bottom

    dock_center = compute_orb_edge_dock(900, 500, 62, 0, 0, 1920, 1080)
    assert dock_center["dock_edge"] == "" and dock_center["visible_ratio"] == 1.0, dock_center
    assert dock_center["bubble_dir"] == "top", dock_center

    dock_corner_tl = compute_orb_edge_dock(8, 8, 62, 0, 0, 1920, 1080)
    assert (dock_corner_tl["orb_x"], dock_corner_tl["orb_y"]) == (0, 0), dock_corner_tl
    assert dock_corner_tl["dock_edge"] == "left" and dock_corner_tl["bubble_dir"] == "right" and dock_corner_tl["v_align"] == "start"

    dock_corner_br = compute_orb_edge_dock(1920 - 62 - 5, 1080 - 62 - 5, 62, 0, 0, 1920, 1080)
    assert (dock_corner_br["orb_x"], dock_corner_br["orb_y"]) == (1920 - 62, 1080 - 62), dock_corner_br
    assert dock_corner_br["dock_edge"] == "right" and dock_corner_br["bubble_dir"] == "left" and dock_corner_br["v_align"] == "end"

    # Edge Dock idle 1.5s half-hide + instant wake on hover / F8 / voice / speaking + re-peek state machine
    sm = OrbEdgeDockStateMachine(idle_delay_s=MINI_ORB_PEEK_IDLE_DELAY_S)
    sm.set_dock_edge("right", now=10.0)
    assert sm.is_peeked is False
    assert sm.tick(11.0) is False and sm.is_peeked is False  # < 1.5s
    assert sm.tick(11.6) is True and sm.is_peeked is True    # >= 1.5s -> auto half-hide!
    # Hover -> instant slide-out
    assert sm.set_hovered(True, now=12.0) is True and sm.is_peeked is False
    # Leave -> idle timer restarts -> re-peeks after 1.5s
    assert sm.set_hovered(False, now=12.5) is False and sm.is_peeked is False
    assert sm.tick(13.8) is False and sm.is_peeked is False
    assert sm.tick(14.1) is True and sm.is_peeked is True
    # F8 / continuous voice / AI speaking -> instant slide-out
    assert sm.set_voice_active(True, now=15.0) is True and sm.is_peeked is False
    assert sm.set_overlay(bubble_visible=True, now=15.2) is False and sm.is_peeked is False
    # Voice ends but bubble still fading -> stays fully visible
    assert sm.set_voice_active(False, now=16.0) is False and sm.tick(18.0) is False and sm.is_peeked is False
    # Bubble finishes fading -> gracefully re-peeks after 1.5s idle
    assert sm.set_overlay(bubble_visible=False, now=18.5) is False and sm.is_peeked is False
    assert sm.tick(19.9) is False and sm.is_peeked is False
    assert sm.tick(20.1) is True and sm.is_peeked is True

    # Legacy clamp_orb_window_rect backward compatibility + orb-position persistence
    cx, cy, cw, ch = clamp_orb_window_rect(5000, -100, MINI_ORB_WIDTH_DIP, MINI_ORB_HEIGHT_DIP, 0, 0, 1920, 1040)
    assert cx == 1920 - MINI_ORB_WIDTH_DIP and cy == 0
    assert (cw, ch) == (MINI_ORB_WIDTH_DIP, MINI_ORB_HEIGHT_DIP)

    with tempfile.TemporaryDirectory(prefix="v27-orb-pos-") as td:
        pos_file = Path(td) / "orb-position.json"
        assert save_orb_position(pos_file, 1858, 420) is True
        assert load_orb_position(pos_file) == (1858, 420)

    # 3(c). v27 Pure circular WindowRgn + WS_THICKFRAME/WS_BORDER removal + dynamic CombineRgn + clean restore
    assert DWMWA_NCRENDERING_POLICY == 2 and DWMNCRP_DISABLED == 1
    std_style = WS_POPUP | WS_THICKFRAME | WS_BORDER | WS_VISIBLE
    std_ex = WS_EX_APPWINDOW
    orb_style, orb_ex = build_mini_orb_window_styles(std_style, std_ex, enable=True, topmost=False)
    assert (orb_style & WS_THICKFRAME) == 0, "Mini Orb MUST strip WS_THICKFRAME!"
    assert (orb_style & WS_BORDER) == 0, "Mini Orb MUST strip WS_BORDER!"
    assert (orb_style & WS_DLGFRAME) == 0 and (orb_style & WS_CAPTION) == 0
    assert (orb_style & WS_POPUP) != 0 and (orb_style & WS_VISIBLE) != 0
    assert (orb_ex & WS_EX_TOPMOST) != 0 and (orb_ex & WS_EX_NOACTIVATE) != 0

    restored_style, restored_ex = build_mini_orb_window_styles(orb_style, orb_ex, enable=False, topmost=False)
    assert (restored_style & WS_THICKFRAME) != 0, "Restoring 460x720/1180x720 MUST restore WS_THICKFRAME!"
    assert (restored_ex & WS_EX_NOACTIVATE) == 0 and (restored_ex & WS_EX_APPWINDOW) != 0

    class _MockGdi32:
        def __init__(self) -> None:
            self._next = 100
            self.ellipses: List[tuple[int, int, int, int]] = []
            self.round_rects: List[tuple[int, int, int, int, int, int]] = []
            self.combines: List[tuple[int, int, int, int]] = []
            self.deleted: List[int] = []

        def CreateEllipticRgn(self, l: int, t: int, r: int, b: int) -> int:
            self._next += 1
            self.ellipses.append((l, t, r, b))
            return self._next

        def CreateRoundRectRgn(self, l: int, t: int, r: int, b: int, rw: int, rh: int) -> int:
            self._next += 1
            self.round_rects.append((l, t, r, b, rw, rh))
            return self._next

        def CombineRgn(self, dst: int, s1: int, s2: int, mode: int) -> int:
            self.combines.append((dst, s1, s2, mode))
            return 2

        def DeleteObject(self, handle: int) -> bool:
            self.deleted.append(handle)
            return True

    class _MockUser32Rgn:
        def __init__(self) -> None:
            self.rgn_calls: List[tuple[int, Any, bool]] = []

        def IsWindow(self, h: int) -> bool:
            return h > 0

        def SetWindowRgn(self, h: int, hrgn: Any, redraw: bool) -> int:
            self.rgn_calls.append((h, hrgn, bool(redraw)))
            return 1

    mg, mu = _MockGdi32(), _MockUser32Rgn()
    # Idle pure circle (62px orb + 1px AA margin = 64x64 ellipse at (20,20)-(84,84))
    spec_circle = compute_orb_window_region_spec(21, 21, 62, aa_pad_px=1)
    assert spec_circle["mode"] == "circle" and spec_circle["ellipse"] == (20, 20, 84, 84)
    res_c = apply_orb_window_region(777, spec_circle, gdi32_api=mg, user32_api=mu)
    assert res_c["applied"] is True and res_c["mode"] == "circle" and res_c["overlay_count"] == 0
    assert mg.ellipses == [(20, 20, 84, 84)] and mg.combines == []
    assert mu.rgn_calls[-1] == (777, 101, True)
    assert 101 not in mg.deleted, "Must NOT delete HRGN owned by Windows after successful SetWindowRgn!"

    # Speaking bubble active -> CombineRgn(circle OR rounded-rect bubble, RGN_OR)
    spec_bubble = compute_orb_window_region_spec(
        103, 193, 62, aa_pad_px=1, overlay_rects_px=[(12, 118, 256, 180, 13)]
    )
    assert spec_bubble["mode"] == "circle_union_overlay" and spec_bubble["overlay_count"] == 1
    res_b = apply_orb_window_region(777, spec_bubble, gdi32_api=mg, user32_api=mu)
    assert res_b["applied"] is True and res_b["mode"] == "circle_union_overlay" and res_b["overlay_count"] == 1
    assert len(mg.round_rects) == 1 and mg.combines[-1][3] == RGN_OR
    assert mg.combines[-1][2] in mg.deleted, "Temporary bubble HRGN must be deleted after CombineRgn!"

    # Restore large window -> clear_window_region calls SetWindowRgn(hwnd, None, True)
    assert clear_window_region(777, user32_api=mu) is True
    assert mu.rgn_calls[-1] == (777, None, True)

    # 3(d). v28 Default desktop startup form factor MUST be 1180x720 wide 3-column Japlos console
    assert DEFAULT_STARTUP_WIDTH_DIP == WIDE_WIDTH_DIP == 1180
    assert DEFAULT_STARTUP_HEIGHT_DIP == DEFAULT_HEIGHT_DIP == 720
    assert COMPACT_WIDTH_DIP == 460
    sig = inspect.signature(FramelessWebViewWindow.__init__)
    assert sig.parameters["width_dip"].default == 1180, sig.parameters["width_dip"].default
    assert sig.parameters["height_dip"].default == 720, sig.parameters["height_dip"].default
    launcher_src = (PROJECT_DIR / "launcher.py").read_text(encoding="utf-8")
    assert 'add_argument("--width", type=int, default=1180' in launcher_src

    print("[unit] v28 routing, [DISPATCH_ORCA], NOACTIVATE, circular WindowRgn + CombineRgn, 1180x720 default startup, Edge Dock PASSED", flush=True)


def test_e2e_v25_playwright_and_orb_screenshots() -> None:
    presets_sha_before = _sha256_or_none(REAL_PRESETS_PATH)
    db_sha_before = _sha256_or_none(REAL_DUAL_BRAIN_PATH)
    icon_sha_before = _sha256_or_none(REAL_ICON_PATH)

    breeze = _FakeBreezeServer(delay_s=0.01)
    gemini = _MockGeminiNativeV25Server()
    stub_orca = _StubBgOrca()
    window_switches: List[Dict[str, Any]] = []

    def fake_orca_cli(args: List[str], timeout: float = 4.0) -> Dict[str, Any]:
        if args[:2] == ["bot", "list"]:
            return {
                "bots": [
                    {
                        "id": "bot-parasite-v25",
                        "name": "parasite",
                        "worktreeId": PARASITE_BOT_WT,
                        "homeSessionId": PARASITE_BOT_SID,
                    }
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
                "chats": [{"id": PARASITE_BOT_SID, "title": "Home", "home": True, "closed": False}],
            }
        if args[:2] == ["automations", "list"]:
            return {"automations": [], "items": []}
        return {"ok": True}

    with tempfile.TemporaryDirectory(prefix="v25-e2e-") as td:
        td_path = Path(td)
        policy_path = td_path / "conversation-mode.json"
        policy_path.write_text(json.dumps({"ordinary_chat": True, "auto_send_on_release": True}), encoding="utf-8")
        temp_presets = td_path / "presets.json"
        temp_presets.write_bytes(REAL_PRESETS_PATH.read_bytes())
        db_cfg_path = td_path / "dual-brain.json"
        focus_prefs_path = td_path / "focus-prefs.json"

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
            focus_prefs_path=focus_prefs_path,
            on_switch_to_orca=lambda payload: (window_switches.append(payload) or {"switched": True, "reason": "mock"}),
        )
        srv.bridge.orca = stub_orca
        srv.bridge.progress_poll_interval_s = 0.08
        srv.bridge.set_dual_brain(
            enabled=True,
            fast_backend="gemini_native",
            base_url=gemini.url,
            model="gemini-3.5-flash-lite",
            thinking_level="minimal",
            api_key="v25-test-mem-key",
            decision_router_backend="rules",
        )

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
            # 1. Verify /api/status v28+ fields
            st0 = _api_get(base_url, "/api/status")
            assert st0["backend_version"] >= 28, st0
            assert st0["three_tier_architecture"]["version"] >= 28, st0["three_tier_architecture"]
            assert st0["do_not_disturb"] is False, st0
            assert st0["orca_target"]["short_name"] == "parasite", st0["orca_target"]

            with sync_playwright() as p:
                browser = p.chromium.launch(
                    channel="msedge",
                    headless=True,
                    args=["--autoplay-policy=no-user-gesture-required"],
                )
                page = browser.new_page(viewport={"width": 460, "height": 720})
                page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
                page.on("pageerror", lambda e: page_errors.append(str(e)))
                page.goto(base_url, wait_until="networkidle")
                page.wait_for_function("() => window.__ORCA_VOICE_DEBUG__?.getSnapshot()?.backendVersion >= 28", timeout=8000)

                # Verify v28 final eye polish (+10% width -> ~0.141, +20% height -> ~0.420) on Compact Float (460x720)
                page.wait_for_timeout(160)
                compact_eye = page.evaluate("() => window.__ORCA_VOICE_DEBUG__.getSnapshot().sphere")
                assert 0.135 <= compact_eye["eyeWidthRatio"] <= 0.155, f"Expected v28 width (+10%), got {compact_eye}"
                assert 0.40 <= compact_eye["eyeHeightRatio"] <= 0.46, f"Expected v28 height (+20%), got {compact_eye}"
                SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
                page.screenshot(path=str(SCREENSHOT_DIR / "v28_compact_round_face.png"))

                # ── Scenario A: "帮我写一个贪吃蛇网页游戏" -> execute_orca -> real background dispatch ──
                gate_snake = stub_orca.arm_gate("贪吃蛇网页游戏已经写好了，包含分数统计和方向键控制。")
                res_snake = _api_post(
                    base_url,
                    "/api/test/run_text_turn",
                    {"text": "帮我写一个贪吃蛇网页游戏", "auto_confirm": True, "wait_settled": True},
                )
                assert res_snake["ok"] and res_snake["route"] == "dual_brain_execute_ack", res_snake
                assert stub_orca.turn_started.wait(timeout=3.0), "Snake game request MUST dispatch to background bot:parasite!"
                assert "贪吃蛇网页游戏" in stub_orca.sent_turns[-1]["text"]
                assert _api_get(base_url, "/api/decision_router")["last_decision"]["label"] == "execute_orca"
                gate_snake.set()
                assert stub_orca.turn_finished.wait(timeout=4.0)
                assert _wait_until(lambda: srv.bridge.ui_state == "idle" and srv.bridge._get_active_bg_task() is None, timeout_s=6.0)

                # ── Scenario B: Fast brain empty-bg anti-hallucination injection + [DISPATCH_ORCA] fallback ──
                breeze_before_fb = len(breeze.requests)
                orca_before_fb = len(stub_orca.sent_turns)
                gate_fb = stub_orca.arm_gate("后台兜底派活已完成。")
                gemini.next_chunks = ["好的，我马上派后台帮你处理这个需求。[", "DISPATCH_", "ORCA]"]
                res_fb = _api_post(
                    base_url,
                    "/api/test/run_text_turn",
                    {"text": "帮我想想这个周末怎么安排", "auto_confirm": True, "wait_settled": True},
                )
                assert res_fb["ok"], res_fb
                assert "DISPATCH_ORCA" not in (res_fb.get("result") or ""), f"Marker leaked into result: {res_fb}"
                assert stub_orca.turn_started.wait(timeout=3.0), "[DISPATCH_ORCA] MUST trigger real background dispatch!"
                assert len(stub_orca.sent_turns) == orca_before_fb + 1
                # Verify zero [DISPATCH_ORCA] spoken by Breeze TTS!
                for req in breeze.requests[breeze_before_fb:]:
                    assert "DISPATCH_ORCA" not in (req.get("input") or ""), f"Marker leaked into Breeze TTS! {req}"
                # Verify empty-bg anti-hallucination constraint was injected into Gemini systemInstruction!
                last_sys = gemini.requests[-1]["sys_text"]
                assert "当前后台无任何运行中任务" in last_sys and "严禁编造后台正在处理" in last_sys, last_sys
                assert "[DISPATCH_ORCA]" in last_sys
                db_fb = _api_get(base_url, "/api/dual_brain")
                assert db_fb["stats"]["fast_dispatch_orca_fallbacks"] >= 1, db_fb["stats"]
                gate_fb.set()
                assert stub_orca.turn_finished.wait(timeout=4.0)
                assert _wait_until(lambda: srv.bridge.ui_state == "idle" and srv.bridge._get_active_bg_task() is None, timeout_s=6.0)

                # ── Scenario C: Persistent Do-Not-Disturb toggle suppresses auto window switch on deliverable ──
                page.click("#btn-presets")
                page.click('.d-tab[data-tab="chat"]')
                page.wait_for_selector("#dnd-policy-card", state="visible")
                page.click('label:has(#drw-chk-do-not-disturb)')
                page.wait_for_function("() => window.__ORCA_VOICE_DEBUG__.getSnapshot().doNotDisturb === true", timeout=5000)
                assert _api_get(base_url, "/api/status")["do_not_disturb"] is True
                persisted_focus = json.loads(focus_prefs_path.read_text(encoding="utf-8"))
                assert persisted_focus["do_not_disturb"] is True
                page.click("#btn-close-drawer")

                switches_before_dnd = len(window_switches)
                deliverable_reply = (
                    "贪吃蛇网页游戏已经生成好了，代码保存在 snake.html：\n\n"
                    "```html\n<!doctype html><html><body><canvas id='game'></canvas></body></html>\n```\n"
                    "你可以直接用方向键控制贪吃蛇移动。"
                )
                gate_dnd = stub_orca.arm_gate(deliverable_reply)
                res_dnd = _api_post(
                    base_url,
                    "/api/test/run_text_turn",
                    {"text": "再给我写个带计分板的贪吃蛇网页游戏", "auto_confirm": True, "wait_settled": True},
                )
                assert res_dnd["ok"], res_dnd
                assert stub_orca.turn_started.wait(timeout=3.0)
                gate_dnd.set()
                assert stub_orca.turn_finished.wait(timeout=4.0)
                assert _wait_until(
                    lambda: _api_get(base_url, "/api/test/telemetry")["window_handoff"]["dnd_suppressed_switch_count"] >= 1,
                    timeout_s=6.0,
                )
                assert len(window_switches) == switches_before_dnd, (
                    f"do_not_disturb MUST block automatic window switch! got {window_switches}"
                )
                assert _wait_until(lambda: srv.bridge.ui_state == "idle", timeout_s=6.0)
                snap_dnd = page.evaluate("() => window.__ORCA_VOICE_DEBUG__.getSnapshot()")
                assert snap_dnd["lastDeliverableNotice"] is not None
                assert snap_dnd["lastDeliverableNotice"]["suppressed_switch"] is True

                # ── Scenario D: v26 Compact 62px Mini Orb, 0 Invisible Box, Bolder Eyes, Adaptive Inward Bubble, 5 States ──
                SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
                page.click("#btn-mini-orb")
                page.wait_for_function("() => document.documentElement.dataset.layout === 'mini_orb'", timeout=5000)
                resize_calls = page.evaluate("() => window.__ORCA_VOICE_DEBUG__.getSnapshot().hostResizeCalls")
                assert any(c.get("mode") == "mini_orb" and c.get("width") == MINI_ORB_WIDTH_DIP for c in resize_calls), resize_calls

                # Resize viewport to compact Mini Orb dimensions (104x104) and verify 62px orb body + 0 black box + bold eyes
                page.evaluate("() => window.__ORCA_VOICE_DEBUG__.hideMiniOrbBubble()")
                page.set_viewport_size({"width": MINI_ORB_WIDTH_DIP, "height": MINI_ORB_HEIGHT_DIP})
                page.wait_for_timeout(180)
                orb_geom = page.evaluate(
                    """() => {
                        const rootBg = getComputedStyle(document.documentElement).backgroundColor;
                        const bodyBg = getComputedStyle(document.body).backgroundColor;
                        const shellBg = getComputedStyle(document.getElementById('app-shell')).backgroundColor;
                        const tbDisplay = getComputedStyle(document.getElementById('win-titlebar')).display;
                        const c = document.getElementById('orb-canvas');
                        const ctx = c.getContext('2d');
                        const w = c.width, h = c.height;
                        const d = ctx.getImageData(0, 0, w, h).data;
                        const cornerAlpha = d[3] + d[(w - 1) * 4 + 3] + d[((h - 1) * w) * 4 + 3] + d[(h * w - 1) * 4 + 3];
                        let whiteCount = 0, darkEyeCount = 0;
                        const cx = Math.round(w / 2), cy = Math.round(h / 2);
                        for (let y = cy - 30; y <= cy + 30; y += 1) {
                            for (let x = cx - 30; x <= cx + 30; x += 1) {
                                const i = (y * w + x) * 4;
                                if (d[i+3] > 200 && d[i] > 210 && d[i+1] > 205 && d[i+2] > 200) whiteCount++;
                                if (d[i+3] > 200 && d[i] < 40 && d[i+1] < 40 && d[i+2] < 45) darkEyeCount++;
                            }
                        }
                        const snap = window.__ORCA_VOICE_DEBUG__.getSnapshot();
                        return {
                            rootBg, bodyBg, shellBg, tbDisplay, cornerAlpha, whiteCount, darkEyeCount,
                            rect: c.getBoundingClientRect(),
                            orbDiameterPx: snap.sphere.orbDiameterPx,
                            eyeWidthRatio: snap.sphere.eyeWidthRatio,
                            eyeHeightRatio: snap.sphere.eyeHeightRatio,
                        };
                    }"""
                )
                assert orb_geom["rootBg"] == "rgba(0, 0, 0, 0)", orb_geom
                assert orb_geom["bodyBg"] == "rgba(0, 0, 0, 0)", orb_geom
                assert orb_geom["shellBg"] == "rgba(0, 0, 0, 0)", orb_geom
                assert orb_geom["tbDisplay"] == "none", orb_geom
                assert orb_geom["cornerAlpha"] == 0, f"Mini orb canvas corners must be fully transparent! {orb_geom}"
                assert 60 <= orb_geom["orbDiameterPx"] <= 64, f"Expected 60-64px orb diameter, got {orb_geom}"
                assert 0.135 <= orb_geom["eyeWidthRatio"] <= 0.155 and 0.40 <= orb_geom["eyeHeightRatio"] <= 0.46, orb_geom
                assert orb_geom["whiteCount"] > 300 and orb_geom["darkEyeCount"] > 50, orb_geom

                # Capture transparent PNG of all 5 compact 62px Mini Orb states
                _api_post(base_url, "/api/test/set_state", {"state": "idle", "detail": "待机"})
                page.wait_for_function("() => window.__ORCA_VOICE_DEBUG__.getSnapshot().bgTaskActive === false", timeout=3000)
                page.wait_for_timeout(180)
                page.screenshot(path=str(SCREENSHOT_DIR / "v28_mini_orb_1_idle.png"), omit_background=True)

                # State 2: Listening (recording with real synthetic mic metrics)
                _api_post(base_url, "/api/test/inject_mic", {"freq_hz": 220.0, "duration_ms": 500, "amp": 0.42, "run_utterance": False})
                page.wait_for_timeout(120)
                page.screenshot(path=str(SCREENSHOT_DIR / "v27_mini_orb_2_listening.png"), omit_background=True)

                # State 3: Thinking / Background working (flowing luminous edge progress ring)
                _api_post(base_url, "/api/test/set_state", {"state": "waiting", "phase": "thinking", "detail": "后台正在编写贪吃蛇网页游戏…"})
                page.wait_for_timeout(200)
                page.screenshot(path=str(SCREENSHOT_DIR / "v27_mini_orb_3_thinking.png"), omit_background=True)

                # State 4: Speaking (real synthetic 24kHz TTS PCM stream) + 2-line adaptive bubble + 2.5s auto-fade
                page.set_viewport_size({"width": MINI_ORB_EXPANDED_V_WIDTH_DIP, "height": MINI_ORB_EXPANDED_V_HEIGHT_DIP})
                page.evaluate("() => window.__ORCA_LAYOUT_SHELL__.setOrbDockState({ dockEdge: '', bubbleDir: 'top', vAlign: 'center', expanded: true })")
                _api_post(
                    base_url,
                    "/api/test/inject_tts",
                    {
                        "initial_wait_ms": 0,
                        "label": "贪吃蛇网页游戏已经写好了，包含方向键控制和实时分数统计，你可以随时打开试玩！",
                        "segments": [{"freq_hz": 240.0, "duration_ms": 750, "amp": 0.42, "gap_before_ms": 0}],
                    },
                )
                page.wait_for_function("() => window.__ORCA_VOICE_DEBUG__.getSnapshot().state === 'speaking'", timeout=5000)
                page.wait_for_function("() => window.__ORCA_VOICE_DEBUG__.getSnapshot().miniOrbBubbleVisible === true", timeout=4000)
                page.wait_for_timeout(160)
                bubble_info = page.evaluate(
                    """() => {
                        const b = document.getElementById('mini-orb-bubble');
                        const t = document.getElementById('mini-orb-bubble-text');
                        const o = document.getElementById('orb-wrap');
                        const st = getComputedStyle(b);
                        const ts = getComputedStyle(t);
                        return {
                            show: b.classList.contains('show'),
                            opacity: Number(st.opacity),
                            lineClamp: ts.webkitLineClamp || ts.lineClamp,
                            rect: b.getBoundingClientRect(),
                            orbRect: o.getBoundingClientRect(),
                            text: t.textContent,
                        };
                    }"""
                )
                assert bubble_info["show"] is True and bubble_info["opacity"] > 0.8, bubble_info
                assert str(bubble_info["lineClamp"]) == "2", bubble_info
                assert "贪吃蛇网页游戏" in bubble_info["text"]
                assert bubble_info["rect"]["bottom"] <= bubble_info["orbRect"]["top"] + 24, f"top bubble must sit above orb! {bubble_info}"
                page.screenshot(path=str(SCREENSHOT_DIR / "v26_mini_orb_4_speaking_top.png"), omit_background=True)

                # Wait for playback to finish -> idle: bubble stays visible briefly, then auto-fades out after 2.5s!
                page.wait_for_function("() => window.__ORCA_VOICE_DEBUG__.getSnapshot().state === 'idle'", timeout=5000)
                page.wait_for_timeout(400)
                assert page.evaluate("() => window.__ORCA_VOICE_DEBUG__.getSnapshot().miniOrbBubbleVisible") is True
                page.wait_for_function(
                    "() => window.__ORCA_VOICE_DEBUG__.getSnapshot().miniOrbBubbleVisible === false",
                    timeout=4000,
                )

                # Verify Adaptive Inward Bubble Flip in all 3 remaining edge-docked directions (right, left, bottom)
                # (a) Docked Left -> bubble pops RIGHT toward screen interior
                page.set_viewport_size({"width": MINI_ORB_EXPANDED_H_WIDTH_DIP, "height": MINI_ORB_EXPANDED_H_HEIGHT_DIP})
                page.evaluate(
                    """() => {
                        window.__ORCA_LAYOUT_SHELL__.setOrbDockState({ dockEdge: 'left', bubbleDir: 'right', vAlign: 'center', expanded: true });
                        window.__ORCA_VOICE_DEBUG__.showMiniOrbBubble('贴左边停靠时，轻气泡自动朝屏幕右侧内弹出！');
                    }"""
                )
                page.wait_for_timeout(160)
                br_right = page.evaluate(
                    "() => ({ b: document.getElementById('mini-orb-bubble').getBoundingClientRect(), o: document.getElementById('orb-wrap').getBoundingClientRect() })"
                )
                assert br_right["b"]["left"] >= br_right["o"]["left"] + 80, f"left-docked bubble must pop RIGHT! {br_right}"
                page.screenshot(path=str(SCREENSHOT_DIR / "v26_mini_orb_bubble_right.png"), omit_background=True)

                # (b) Docked Right -> bubble pops LEFT toward screen interior
                page.evaluate(
                    """() => {
                        window.__ORCA_LAYOUT_SHELL__.setOrbDockState({ dockEdge: 'right', bubbleDir: 'left', vAlign: 'center', expanded: true });
                        window.__ORCA_VOICE_DEBUG__.showMiniOrbBubble('贴右边停靠时，轻气泡自动朝屏幕左侧内弹出！');
                    }"""
                )
                page.wait_for_timeout(160)
                br_left = page.evaluate(
                    "() => ({ b: document.getElementById('mini-orb-bubble').getBoundingClientRect(), o: document.getElementById('orb-wrap').getBoundingClientRect() })"
                )
                assert br_left["b"]["right"] <= br_left["o"]["right"] - 80, f"right-docked bubble must pop LEFT! {br_left}"
                page.screenshot(path=str(SCREENSHOT_DIR / "v26_mini_orb_bubble_left.png"), omit_background=True)

                # (c) Docked Top -> bubble pops BELOW toward screen interior
                page.set_viewport_size({"width": MINI_ORB_EXPANDED_V_WIDTH_DIP, "height": MINI_ORB_EXPANDED_V_HEIGHT_DIP})
                page.evaluate(
                    """() => {
                        window.__ORCA_LAYOUT_SHELL__.setOrbDockState({ dockEdge: 'top', bubbleDir: 'bottom', vAlign: 'start', expanded: true });
                        window.__ORCA_VOICE_DEBUG__.showMiniOrbBubble('贴顶边停靠时，轻气泡自动朝屏幕下方内弹出！');
                    }"""
                )
                page.wait_for_timeout(160)
                br_bottom = page.evaluate(
                    "() => ({ b: document.getElementById('mini-orb-bubble').getBoundingClientRect(), o: document.getElementById('orb-wrap').getBoundingClientRect() })"
                )
                assert br_bottom["b"]["top"] >= br_bottom["o"]["top"] + 80, f"top-docked bubble must pop BELOW! {br_bottom}"
                page.screenshot(path=str(SCREENSHOT_DIR / "v26_mini_orb_bubble_bottom.png"), omit_background=True)
                page.evaluate("() => window.__ORCA_VOICE_DEBUG__.hideMiniOrbBubble()")

                # State 5: Disconnected / Error (dark counter-rotating dizzy spirals + 3 glowing orbiting crown stars)
                page.set_viewport_size({"width": MINI_ORB_WIDTH_DIP, "height": MINI_ORB_HEIGHT_DIP})
                _api_post(base_url, "/api/test/set_state", {"state": "error", "detail": "服务连接断开"})
                page.wait_for_timeout(200)
                page.screenshot(path=str(SCREENSHOT_DIR / "v27_mini_orb_5_disconnected.png"), omit_background=True)
                _api_post(base_url, "/api/test/set_state", {"state": "idle", "detail": "已恢复"})

                # Right-click context menu verification (Restore / Wide / Continuous / Stop / Exit)
                page.set_viewport_size({"width": MINI_ORB_EXPANDED_V_WIDTH_DIP, "height": MINI_ORB_EXPANDED_V_HEIGHT_DIP})
                page.evaluate("() => window.__ORCA_LAYOUT_SHELL__.setOrbDockState({ dockEdge: '', bubbleDir: 'top', vAlign: 'center', expanded: true })")
                page.click("#orb-wrap", button="right")
                page.wait_for_selector("#mini-orb-menu", state="visible")
                menu_texts = page.evaluate(
                    "() => Array.from(document.querySelectorAll('#mini-orb-menu .mini-orb-menu-item')).map(b => b.textContent.trim())"
                )
                assert len(menu_texts) >= 5, menu_texts
                assert any("还原" in t for t in menu_texts)
                assert any("展开" in t for t in menu_texts)
                assert any("连续对话" in t for t in menu_texts)
                assert any("停止" in t for t in menu_texts)
                assert any("退出" in t for t in menu_texts)
                page.screenshot(path=str(SCREENSHOT_DIR / "v26_mini_orb_menu.png"), omit_background=True)

                # Click "展开指挥台" -> wide (1180x720)
                page.click("#orb-menu-wide")
                page.wait_for_function("() => document.documentElement.dataset.layout === 'wide'", timeout=4000)
                page.set_viewport_size({"width": 1180, "height": 720})
                page.wait_for_timeout(120)

                # From wide (1180x720) -> click "#btn-mini-orb" -> mini_orb -> double-click orb -> restores wide (1180x720)!
                page.click("#btn-mini-orb")
                page.wait_for_function("() => document.documentElement.dataset.layout === 'mini_orb'", timeout=4000)
                page.set_viewport_size({"width": MINI_ORB_WIDTH_DIP, "height": MINI_ORB_HEIGHT_DIP})
                page.wait_for_timeout(100)
                page.dblclick("#orb-wrap")
                page.wait_for_function("() => document.documentElement.dataset.layout === 'wide'", timeout=4000)
                last_call_wide = page.evaluate("() => window.__ORCA_VOICE_DEBUG__.getSnapshot().hostResizeCalls.slice(-1)[0]")
                assert last_call_wide["mode"] == "wide" and last_call_wide["width"] == 1180 and last_call_wide["height"] == 720, last_call_wide
                page.set_viewport_size({"width": 1180, "height": 720})
                page.wait_for_timeout(100)

                # Manually toggle to compact (460x720) -> enter mini_orb -> double-click restores previous compact (460x720)!
                page.click("#btn-layout-mode")
                page.wait_for_function("() => document.documentElement.dataset.layout === 'compact'", timeout=4000)
                page.set_viewport_size({"width": 460, "height": 720})
                page.wait_for_timeout(100)
                page.click("#btn-mini-orb")
                page.wait_for_function("() => document.documentElement.dataset.layout === 'mini_orb'", timeout=4000)
                page.set_viewport_size({"width": MINI_ORB_WIDTH_DIP, "height": MINI_ORB_HEIGHT_DIP})
                page.wait_for_timeout(100)
                page.dblclick("#orb-wrap")
                page.wait_for_function("() => document.documentElement.dataset.layout === 'compact'", timeout=4000)
                last_call_compact = page.evaluate("() => window.__ORCA_VOICE_DEBUG__.getSnapshot().hostResizeCalls.slice(-1)[0]")
                assert last_call_compact["mode"] == "compact" and last_call_compact["width"] == 460 and last_call_compact["height"] == 720, last_call_compact

                # Final telemetry & zero-error checks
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

    presets_sha_after = _sha256_or_none(REAL_PRESETS_PATH)
    db_sha_after = _sha256_or_none(REAL_DUAL_BRAIN_PATH)
    icon_sha_after = _sha256_or_none(REAL_ICON_PATH)
    assert presets_sha_before == presets_sha_after, "presets.json MUST remain byte-identical!"
    assert db_sha_before == db_sha_after, "User dual-brain.json MUST remain byte-identical!"
    assert icon_sha_before == icon_sha_after, "web/assets/parasite-icon.png MUST remain byte-identical!"
    print(
        "[e2e] v28 Playwright E2E PASSED: "
        "backend_version=28 + pure circular WindowRgn + WS_THICKFRAME strip/restore + "
        "62px orb body + v28 eye polish (+10% width, +20% height) + Edge Dock + adaptive inward bubble + "
        "0 WinMM + 0 console errors + presets.json & dual-brain.json & parasite-icon.png byte-identical!",
        flush=True,
    )


def main() -> int:
    test_unit_v25_safeguards_noactivate_and_orb_bounds()
    test_e2e_v25_playwright_and_orb_screenshots()
    print("ALL v28 VERIFICATION CHECKS PASSED!", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
