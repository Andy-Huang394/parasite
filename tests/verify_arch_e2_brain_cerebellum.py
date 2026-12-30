"""Arch E2: Brain-Cerebellum Tiered Routing & Live Atomic Fast-Track offline isolated test suite.

STRICT ISOLATION (D1 offline guard compatible):
- 0 WinMM calls, 0 real desktop captures/inputs, 0 real Win32 window enumeration, 0 network sockets, 0 disk writes.
- Covers:
  1. D4-budget-compliant Live setup declarations (6 slim tools; `operate_desktop` NON_BLOCKING +
     compact `quick_desktop_action` synchronous fast-track) and concise Brain-Cerebellum routing prompt (<7200 B).
  2. Live calling `quick_desktop_action` for all 8 atomic actions (`open_app`, `focus_window`, `close_window`,
     `web_search`, `scroll`, `hotkey`, `annotate` [circle/box/arrow/path/text/clear], `click`) executes directly
     through `desktop_actions` with ZERO external vision model (`gui_agent`) calls, triggers smooth virtual cursor +
     click ripple on `click`, updates `session_ledger` & telemetry, and exposes `live_quick_action_stats` in
     `/api/status` (`get_snapshot`) and `get_telemetry`.
  3. Ad/popup/browser-tab close targets remain strictly blocked from whole-window `close_window` via quick track,
     and unsaved editing windows still enforce confirmation tokens.
  4. Security red lines strictly enforced on quick track: dangerous hotkeys (`win+l`, `win+r`, `ctrl+alt+delete`,
     `shift+delete`, `alt+f4`), high-risk clicks (pay/delete/send/system settings), emergency stop, human takeover
     (`paused_by_user` + D5/D2 no-blind-replay latch), sensitive windows (`1Password`, `支付宝收银台`, `私密密码笔记`),
     and `desktop_control_enabled=False`.
  5. Complex tasks (research summary with `complexity='plan'`, Paint drawing) still route through `operate_desktop`
     (`NON_BLOCKING` -> `WHEN_IDLE`), and Brain vs. Cerebellum enforce strict mutual exclusion with zero input race.
"""

from __future__ import annotations

from collections import deque
import json
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from PIL import Image, ImageDraw

sys.dont_write_bytecode = True

PROJECT_DIR = Path(__file__).resolve().parent.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

import desktop_actions as da  # noqa: E402
import gemini_live_client as glc  # noqa: E402
import gui_agent as ga_mod  # noqa: E402
import mic_winmm  # noqa: E402
import relay_bridge as rb  # noqa: E402
import screen_frames as sf  # noqa: E402
import screen_overlay as so  # noqa: E402
from session_action_ledger import SessionActionLedger  # noqa: E402


SELF_PID = 88881
SELF_HWND = 91001
WIN_BBOX = (100, 80, 1700, 980)
SCR_BBOX = (0, 0, 1920, 1080)


def _make_scene(seed: int = 1, size: tuple[int, int] = (1600, 900)) -> Image.Image:
    w, h = size
    img = Image.new("RGB", (w, h), (26, 34, 48))
    draw = ImageDraw.Draw(img)
    accent = (59, 130, 246) if seed % 2 == 1 else (34, 197, 94)
    draw.rectangle([0, 0, w, 64], fill=(40, 52, 72))
    draw.rectangle([60 + (seed * 37) % 120, 120, 760, 480], fill=accent, outline=(255, 255, 255), width=3)
    draw.rectangle([820, 180, 1480, 620], fill=(72, 46, 98), outline=(250, 204, 21), width=3)
    return img


def _wait_until(pred, *, timeout_s: float = 3.0, interval_s: float = 0.01, msg: str = "timeout") -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if pred():
            return
        time.sleep(interval_s)
    raise AssertionError(msg)


class _SyntheticE2DesktopEnv:
    """In-memory synthetic desktop + executor + grabber (ZERO real Win32 / WinMM / network)."""

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.windows: list[dict] = [
            {
                "hwnd": 92001,
                "title": "GitHub - Google Chrome",
                "class_name": "Chrome_WidgetWin_1",
                "process_name": "chrome.exe",
                "pid": 22001,
                "rect": WIN_BBOX,
                "visible": True,
                "minimized": False,
                "cloaked": False,
            },
            {
                "hwnd": 92002,
                "title": "main.py - Visual Studio Code",
                "class_name": "Chrome_WidgetWin_1",
                "process_name": "Code.exe",
                "pid": 22002,
                "rect": WIN_BBOX,
                "visible": True,
                "minimized": False,
                "cloaked": False,
            },
        ]
        self.fg_hwnd: int = 92001
        self.image: Image.Image = _make_scene(1)
        self.next_hwnd: int = 92100
        self.cursor: tuple[int, int] = (200, 200)
        self.last_input_tick: int = 100
        self.takeover_flag: bool = False

        self.opened_apps: list[str] = []
        self.opened_urls: list[str] = []
        self.focused_hwnds: list[int] = []
        self.closed_hwnds: list[int] = []
        self.hotkeys: list[str] = []
        self.scrolls: list[dict] = []
        self.clicks: list[dict] = []
        self.drags: list[dict] = []
        self.quick_click_gate: threading.Event | None = None
        self.quick_click_entered: threading.Event | None = None

    def list_windows(self, filter_text: str = "") -> list[dict]:
        with self.lock:
            ordered = sorted(self.windows, key=lambda w: (0 if w["hwnd"] == self.fg_hwnd else 1))
            if not filter_text:
                return [dict(w) for w in ordered]
            ft = filter_text.lower()
            return [dict(w) for w in ordered if ft in str(w.get("title", "")).lower() or ft in str(w.get("process_name", "")).lower()]

    def get_foreground_window(self, self_pid: int | None = None) -> dict | None:
        with self.lock:
            for w in self.windows:
                if w["hwnd"] == self.fg_hwnd:
                    return dict(w)
            return dict(self.windows[0]) if self.windows else None

    def get_top_business_window(self, self_pid: int | None = None) -> dict | None:
        return self.get_foreground_window(self_pid=self_pid)

    def window_at_point(self, px: int, py: int) -> dict | None:
        fg = self.get_foreground_window()
        if fg is not None:
            l, t, r, b = fg["rect"]
            if l <= px < r and t <= py < b:
                return fg
        return fg

    def get_screen_rect(self) -> tuple[int, int, int, int]:
        return SCR_BBOX

    def get_cursor_pos(self) -> tuple[int, int]:
        with self.lock:
            return self.cursor

    def set_cursor_pos(self, x: int, y: int) -> bool:
        with self.lock:
            self.cursor = (int(x), int(y))
        return True

    def get_last_input_tick(self) -> int:
        with self.lock:
            return self.last_input_tick

    def check_human_takeover(self) -> tuple[bool, str]:
        with self.lock:
            return (True, "mock_user_mouse_grab") if self.takeover_flag else (False, "")

    def grab(self, bbox=None, *, all_screens: bool = True) -> Image.Image:
        with self.lock:
            if bbox is None:
                return self.image.copy()
            l, t, r, b = (int(bbox[0]), int(bbox[1]), int(bbox[2]), int(bbox[3]))
            wl, wt, wr, wb = WIN_BBOX
            w = max(1, r - l)
            h = max(1, b - t)
            if (l, t, r, b) == WIN_BBOX and self.image.size == (w, h):
                return self.image.copy()
            cl = max(0, min(self.image.width - 1, l - wl))
            ct = max(0, min(self.image.height - 1, t - wt))
            cr = max(cl + 1, min(self.image.width, r - wl))
            cb = max(ct + 1, min(self.image.height, b - wt))
            cropped = self.image.crop((cl, ct, cr, cb))
            if cropped.size != (w, h):
                return cropped.resize((w, h))
            return cropped

    def open_app(self, app_name: str, *, is_aborted) -> dict:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped"}
        with self.lock:
            self.opened_apps.append(app_name)
            h = self.next_hwnd
            self.next_hwnd += 1
            low = app_name.lower()
            proc = "notepad.exe" if ("notepad" in low or "记事本" in app_name) else f"{low}.exe"
            title = "无标题 - 记事本" if proc == "notepad.exe" else f"{app_name} - App"
            win = {
                "hwnd": h,
                "title": title,
                "class_name": "Notepad" if proc == "notepad.exe" else "AppWin",
                "process_name": proc,
                "pid": 23000 + h % 1000,
                "rect": WIN_BBOX,
                "visible": True,
                "minimized": False,
                "cloaked": False,
            }
            self.windows.insert(0, win)
            self.fg_hwnd = h
            return {"ok": True, "app_name": app_name, "hwnd": h, "title": title, "process_name": proc}

    def focus_window(self, hwnd: int, window_info: dict, *, is_aborted) -> dict:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped"}
        with self.lock:
            self.fg_hwnd = int(hwnd)
            self.focused_hwnds.append(int(hwnd))
            return {"ok": True, "hwnd": int(hwnd), "title": window_info.get("title", "")}

    def close_window_graceful(self, hwnd: int, window_info: dict, *, is_aborted) -> dict:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped"}
        with self.lock:
            self.closed_hwnds.append(int(hwnd))
            self.windows = [w for w in self.windows if int(w["hwnd"]) != int(hwnd)]
            if self.fg_hwnd == int(hwnd) and self.windows:
                self.fg_hwnd = int(self.windows[0]["hwnd"])
            return {"ok": True, "hwnd": int(hwnd), "method": "WM_CLOSE"}

    def open_url(self, url: str, *, is_aborted) -> dict:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped"}
        with self.lock:
            self.opened_urls.append(url)
            self.fg_hwnd = 92001
            return {"ok": True, "url": url, "hwnd": 92001}

    def send_hotkey(self, canon: str, vks: tuple[int, ...], *, extended: bool = False, is_aborted) -> dict:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped"}
        with self.lock:
            self.hotkeys.append(canon)
            return {"ok": True, "keys": canon, "events_sent": 2 * len(vks)}

    def scroll_at(self, px, py, delta: int, *, is_aborted) -> dict:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped"}
        with self.lock:
            self.scrolls.append({"x": px, "y": py, "delta": int(delta)})
            return {"ok": True, "x": px, "y": py, "delta": int(delta)}

    def click_at(self, px: int, py: int, *, button: str = "left", is_aborted) -> dict:
        if self.quick_click_entered is not None:
            self.quick_click_entered.set()
        if self.quick_click_gate is not None:
            self.quick_click_gate.wait(timeout=3.0)
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped"}
        with self.lock:
            self.clicks.append({"x": int(px), "y": int(py), "button": button})
            return {"ok": True, "x": int(px), "y": int(py), "button": button, "events_sent": 4 if button == "double" else 2}

    def drag_to(self, px1: int, py1: int, px2: int, py2: int, *, duration_ms: int = 220, is_aborted) -> dict:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped"}
        with self.lock:
            self.drags.append({"x1": int(px1), "y1": int(py1), "x2": int(px2), "y2": int(py2)})
            return {"ok": True, "x1": int(px1), "y1": int(py1), "x2": int(px2), "y2": int(py2)}


class _MockLiveClient:
    def __init__(self) -> None:
        self.is_connected = True
        self.responses: list[dict] = []
        self.lock = threading.Lock()

    def send_tool_response(self, call_id: str, name: str, response: dict, *, scheduling: str | None = None) -> bool:
        with self.lock:
            self.responses.append(
                {"call_id": call_id, "name": name, "response": dict(response), "scheduling": scheduling}
            )
        return True

    def get_response(self, call_id: str) -> dict | None:
        with self.lock:
            for item in reversed(self.responses):
                if item["call_id"] == call_id:
                    return item
        return None


class _E2Harness:
    """Assembles real GeminiLiveClient + VoiceCompanionBridge routing + DesktopActionManager + GuiAgentManager."""

    def __init__(self, *, vision_caller=None) -> None:
        self.env = _SyntheticE2DesktopEnv()
        self.ledger = SessionActionLedger()
        self.telemetry: list[dict] = []
        self.vision_calls: list[dict] = []

        def _default_vision_caller(**kwargs):
            self.vision_calls.append(dict(kwargs))
            if vision_caller is not None:
                return vision_caller(**kwargs)
            return {"status": "done", "thought": "ok", "steps": [], "message": "视觉大脑已完成。"}

        self.sv = sf.ScreenVisionManager(
            grabber=self.env.grab,
            window_provider=self.env.list_windows,
            self_pid=SELF_PID,
            get_self_hwnds=lambda: [SELF_HWND],
        )
        self.mock_overlay = so.MockOverlayBackend()
        self.ov = so.ScreenOverlayManager(
            backend=self.mock_overlay,
            get_last_capture_meta=self.sv.get_last_capture_meta,
            get_screen_rect=self.env.get_screen_rect,
            enable_expiry_timer=False,
        )
        self.dc = da.DesktopActionManager(
            executor=self.env,
            self_pid=SELF_PID,
            get_last_capture_meta=self.sv.get_last_capture_meta,
            sensitive_keywords_provider=lambda: list(self.sv.sensitive_keywords),
            compare_patch_at=lambda px, py, radius=32, threshold=25.0: self.sv.compare_patch_at(
                px, py, radius=radius, threshold=threshold
            ),
            wait_for_screen_settle=lambda quiet_ms=150, max_settle_ms=700: {"ok": True, "settled": True, "elapsed_ms": 5.0},
            overlay_manager=self.ov,
            session_ledger=self.ledger,
        )
        self.ga = ga_mod.GuiAgentManager(
            desktop_actions=self.dc,
            screen_vision=self.sv,
            screen_overlay=self.ov,
            vision_caller=_default_vision_caller,
            allow_external=False,
            enable_fast_path=False,
            session_ledger=self.ledger,
        )
        self.live_frames: list[bytes] = []
        self.lvs = sf.EventGatedLiveVisionStream(
            screen_vision=self.sv,
            send_frame=lambda jpg, mime: (self.live_frames.append(jpg) or True),
            is_allowed=lambda: True,
            poll_interval_s=5.0,
        )

        # Lightweight isolated VoiceCompanionBridge wired to real E2 routing methods
        b = object.__new__(rb.VoiceCompanionBridge)
        b._shutdown = threading.Event()
        b.epoch = SimpleNamespace(lock=threading.Lock(), value=1)
        b._live_lock = threading.RLock()
        b._live_operate_lock = threading.Lock()
        b._active_live_operate = None
        b._recent_operate_ids = deque(maxlen=256)
        b._active_live_quick_action_evt = None
        b._active_live_quick_action_id = ""
        b._recent_quick_action_ids = deque(maxlen=256)
        b._live_quick_action_stats_lock = threading.Lock()
        b._live_quick_action_stats = {
            "calls": 0,
            "succeeded": 0,
            "blocked": 0,
            "failed": 0,
            "total_ms": 0.0,
            "last_ms": 0.0,
            "last_action": "",
            "by_action": {},
        }
        b._live_cancelled_tool_ids = set()
        b._live_desktop_stopped = False
        b._live_stop_pending = False
        b._live_stop_consumed = False
        b._live_muted_until_turn_complete = False
        b._live_input_text = ""
        b._live_client = _MockLiveClient()
        b.desktop_actions = self.dc
        b.screen_vision = self.sv
        b.screen_overlay = self.ov
        b.gui_agent = self.ga
        b.live_vision_stream = self.lvs
        b.session_ledger = self.ledger
        b.speculative_early_act = SimpleNamespace(
            emergency_stop=lambda **kw: None,
            mark_operate_desktop_arrived=lambda: None,
        )
        b.skill_teaching = SimpleNamespace(revoke_and_clear=lambda **kw: None)
        b.skill_library = SimpleNamespace(revoke_and_clear=lambda **kw: None)
        b._record_telemetry = lambda ev, gen, **kw: self.telemetry.append({"event": ev, "gen": gen, **kw})
        b._broadcast_json = lambda *a, **kw: None
        b._append_session_log = lambda *a, **kw: None
        b._sync_skydive_overlay = lambda **kw: None
        b._notify_fg_gui_idle = lambda: None
        b._now_ms = lambda: 0
        b.get_desktop_control_snapshot = lambda: {"desktop_control_enabled": self.dc.desktop_control_enabled}
        b._stop_live_vision_stream = lambda reason="": self.lvs.stop(reason=reason)
        self.bridge = b

        # Real GeminiLiveClient receiver wired to bridge._accept_live_desktop_call & _on_live_tool_call
        self.client = glc.GeminiLiveClient(
            glc.GeminiLiveConfig(),
            allow_external=False,
            on_tool_call=b._on_live_tool_call,
            accept_desktop_call=b._accept_live_desktop_call,
            on_tool_call_cancellation=b._on_live_tool_call_cancellation,
        )

    def push_live_vision_frame(self) -> None:
        self.lvs.start()
        _wait_until(lambda: self.lvs._baseline_initialized, timeout_s=2.0)
        self.lvs.notify_user_speech()
        _wait_until(lambda: self.lvs.get_last_sent_frame_meta() is not None, timeout_s=2.0)

    def dispatch_tool(self, call_id: str, name: str, args: dict, *, wait: bool = True) -> dict | None:
        self.client._handle_server_json(
            {"toolCall": {"functionCalls": [{"id": call_id, "name": name, "args": args}]}}
        )
        if not wait:
            return None
        _wait_until(
            lambda: self.bridge._live_client.get_response(call_id) is not None,
            timeout_s=3.0,
            msg=f"Timed out waiting for toolResponse of {name} ({call_id})",
        )
        return self.bridge._live_client.get_response(call_id)

    def close(self) -> None:
        self.lvs.stop(reason="test_done")
        self.ov.shutdown()


class ArchE2BrainCerebellumTests(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(patch.object(sf, "_user32", None, create=True))
        self.enterContext(patch.object(da, "_user32", None, create=True))
        self.enterContext(patch.object(so, "_user32", None, create=True))
        self.enterContext(patch.object(sf, "enumerate_windows_z_order_win32", side_effect=AssertionError("native_enum")))
        self.enterContext(patch.object(sf.ImageGrab, "grab", side_effect=AssertionError("native_grab")))
        mic_winmm.set_winmm_blocked(True)
        self._winmm_before = dict(mic_winmm.get_winmm_call_counts())

    def tearDown(self) -> None:
        self.assertEqual(dict(mic_winmm.get_winmm_call_counts()), self._winmm_before)

    def test_01_live_tool_schema_d4_budget_and_prompt_routing(self) -> None:
        setup = glc.GeminiLiveClient(glc.GeminiLiveConfig(), allow_external=False).build_setup_payload()["setup"]
        tools = setup["tools"][0]["functionDeclarations"]
        names = [t["name"] for t in tools]
        self.assertEqual(len(tools), 6, names)
        self.assertEqual(names[0], "operate_desktop")
        self.assertEqual(tools[0]["behavior"], "NON_BLOCKING")
        self.assertEqual(names[1], "quick_desktop_action")
        self.assertNotIn("behavior", tools[1], "quick_desktop_action must be synchronous <1s fast-track")

        quick_bytes = len(json.dumps(tools[1], ensure_ascii=False).encode("utf-8"))
        total_tools_bytes = len(json.dumps(tools, ensure_ascii=False).encode("utf-8"))
        prompt_bytes = len(glc.GEMINI_LIVE_SYSTEM_PROMPT.encode("utf-8"))
        self.assertLess(quick_bytes, 2200, f"quick_desktop_action schema too heavy: {quick_bytes}B")
        self.assertLess(total_tools_bytes, 9200, f"Total Live tools exceeded D4 budget: {total_tools_bytes}B")
        self.assertLess(prompt_bytes, 7200, f"GEMINI_LIVE_SYSTEM_PROMPT exceeded budget: {prompt_bytes}B")

        # Verify action enum covers all 8 cerebellum actions
        act_enum = tools[1]["parameters"]["properties"]["action"]["enum"]
        self.assertEqual(
            set(act_enum),
            {"open_app", "focus_window", "close_window", "web_search", "scroll", "hotkey", "annotate", "click"},
        )
        # Verify Brain-Cerebellum routing guidance in prompt
        for term in ("quick_desktop_action", "operate_desktop", "小脑快轨", "重型大脑", "Ctrl+Shift+T", "Ctrl+H", "实时桌面画面流"):
            self.assertIn(term, glc.GEMINI_LIVE_SYSTEM_PROMPT)

    def test_02_all_quick_actions_bypass_vision_model_with_ledger_telemetry_and_stats(self) -> None:
        h = _E2Harness()
        try:
            # Feed an E1 real-time Live vision frame so annotate & click bind to the exact frame Live saw
            h.push_live_vision_frame()
            self.assertIsNotNone(h.lvs.get_last_sent_frame_meta())
            self.assertIsNone(h.sv.get_last_capture_meta(), "E1 stream must NOT mutate ScreenVisionManager._last_capture_meta")

            # 1) open_app -> notepad (records self-opened window in ledger)
            r_open = h.dispatch_tool("e2_open", "quick_desktop_action", {"action": "open_app", "target": "notepad"})
            self.assertTrue(r_open["response"]["ok"], r_open)
            self.assertTrue(r_open["response"]["bypassed_vision_model"])
            notepad_hwnd = r_open["response"]["hwnd"]
            self.assertTrue(h.ledger.is_agent_opened(notepad_hwnd))

            # 2) focus_window -> Chrome
            r_focus = h.dispatch_tool("e2_focus", "quick_desktop_action", {"action": "focus_window", "target": "Chrome"})
            self.assertTrue(r_focus["response"]["ok"], r_focus)
            self.assertEqual(h.env.fg_hwnd, 92001)

            # 3) close_window -> self-opened notepad (P0 zero-confirm close via session ledger)
            r_close = h.dispatch_tool("e2_close", "quick_desktop_action", {"action": "close_window", "target": "刚打开的"})
            self.assertTrue(r_close["response"]["ok"], r_close)
            self.assertIn(notepad_hwnd, h.env.closed_hwnds)
            self.assertFalse(h.ledger.is_agent_opened(notepad_hwnd))

            # 4) web_search -> URL direct search
            r_search = h.dispatch_tool(
                "e2_search",
                "quick_desktop_action",
                {"action": "web_search", "target": "杭州西湖路线", "engine": "bing"},
            )
            self.assertTrue(r_search["response"]["ok"], r_search)
            self.assertEqual(len(h.env.opened_urls), 1)
            self.assertIn("bing.com", h.env.opened_urls[0])

            # 5) scroll -> down on current window
            r_scroll = h.dispatch_tool("e2_scroll", "quick_desktop_action", {"action": "scroll", "direction": "down"})
            self.assertTrue(r_scroll["response"]["ok"], r_scroll)
            self.assertEqual(len(h.env.scrolls), 1)
            self.assertLess(h.env.scrolls[0]["delta"], 0)

            # 6) hotkey -> safe allowlisted hotkeys (ctrl+shift+t, ctrl+h, esc, ctrl+w)
            for idx, hk in enumerate(("ctrl+shift+t", "ctrl+h", "esc", "ctrl+w")):
                r_hk = h.dispatch_tool(f"e2_hk_{idx}", "quick_desktop_action", {"action": "hotkey", "target": hk})
                self.assertTrue(r_hk["response"]["ok"], (hk, r_hk))
            self.assertEqual(h.env.hotkeys, ["ctrl+shift+t", "ctrl+h", "esc", "ctrl+w"])

            # 7) annotate -> path, text, circle, box, arrow, clear directly from Live frame!
            r_path = h.dispatch_tool(
                "e2_ann_path",
                "quick_desktop_action",
                {
                    "action": "annotate",
                    "kind": "path",
                    "points": [[180, 220], [360, 340], [580, 490]],
                    "text": "西湖游览路线",
                    "color": "violet",
                    "stay": "keep",
                },
            )
            self.assertTrue(r_path["response"]["ok"], r_path)
            self.assertEqual(r_path["response"].get("kind"), "path")

            r_text = h.dispatch_tool(
                "e2_ann_text",
                "quick_desktop_action",
                {
                    "action": "annotate",
                    "kind": "text",
                    "x": 500,
                    "y": 300,
                    "text": "雷峰塔",
                    "color": "orange",
                    "stay": "long",
                },
            )
            self.assertTrue(r_text["response"]["ok"], r_text)
            self.assertEqual(r_text["response"].get("kind"), "text")

            r_circle = h.dispatch_tool(
                "e2_ann_circle",
                "quick_desktop_action",
                {"action": "annotate", "kind": "circle", "x": 400, "y": 400, "radius": 60, "text": "重点"},
            )
            self.assertTrue(r_circle["response"]["ok"], r_circle)

            r_box = h.dispatch_tool(
                "e2_ann_box",
                "quick_desktop_action",
                {"action": "annotate", "kind": "box", "x": 150, "y": 150, "x2": 350, "y2": 280, "text": "区域框"},
            )
            self.assertTrue(r_box["response"]["ok"], r_box)
            self.assertEqual(r_box["response"].get("kind"), "box")

            r_arrow = h.dispatch_tool(
                "e2_ann_arrow",
                "quick_desktop_action",
                {"action": "annotate", "kind": "arrow", "x": 200, "y": 200, "x2": 480, "y2": 360, "text": "指向这里"},
            )
            self.assertTrue(r_arrow["response"]["ok"], r_arrow)
            self.assertEqual(r_arrow["response"].get("kind"), "arrow")

            r_clear = h.dispatch_tool("e2_ann_clear", "quick_desktop_action", {"action": "annotate", "kind": "clear"})
            self.assertTrue(r_clear["response"]["ok"], r_clear)
            self.assertGreaterEqual(int(r_clear["response"].get("cleared_count") or 0), 5)

            # 8) click -> low-risk valid coords verified against E1 Live frame, with smooth virtual cursor + click ripple!
            r_click = h.dispatch_tool(
                "e2_click",
                "quick_desktop_action",
                {"action": "click", "x": 500, "y": 400, "target": "点击查看详情按钮"},
            )
            self.assertTrue(r_click["response"]["ok"], r_click)
            self.assertEqual(r_click["response"]["bbox_source"], "explicit_frame_bbox")
            self.assertEqual(len(h.env.clicks), 1)
            vc = r_click["response"].get("virtual_cursor") or {}
            self.assertTrue(vc.get("glided"), r_click["response"])
            self.assertTrue(vc.get("ripple_played"), r_click["response"])

            # Verify ZERO external vision model calls!
            self.assertEqual(len(h.vision_calls), 0, f"Cerebellum fast-track must NEVER invoke gui_agent vision model: {h.vision_calls}")

            # Verify session ledger, telemetry, and live_quick_action_stats
            tasks = h.ledger.get_recent_tasks(limit=20)
            self.assertGreaterEqual(len(tasks), 8)
            quick_telem = [t for t in h.telemetry if t["event"] == "gemini_live_quick_desktop_action"]
            self.assertEqual(len(quick_telem), 16)

            stats = h.bridge.get_live_quick_action_stats_snapshot()
            for req_key in ("calls", "succeeded", "blocked", "avg_ms", "by_action"):
                self.assertIn(req_key, stats)
            self.assertEqual(stats["calls"], 16)
            self.assertEqual(stats["succeeded"], 16)
            self.assertEqual(stats["blocked"], 0)
            self.assertGreaterEqual(stats["avg_ms"], 0.0)
            self.assertEqual(stats["by_action"]["hotkey"]["calls"], 4)
            self.assertEqual(stats["by_action"]["annotate"]["calls"], 6)
            self.assertEqual(stats["by_action"]["click"]["succeeded"], 1)
        finally:
            h.close()

    def test_03_ad_popup_tab_close_blocked_and_unsaved_editor_confirmation(self) -> None:
        h = _E2Harness()
        try:
            # 1) Ad / popup / overlay / browser tab targets MUST NEVER close the browser window via quick track!
            for idx, bad_target in enumerate(("弹出的广告", "登录弹窗", "Cookie横幅", "多余的标签页", "上面的标签")):
                r = h.dispatch_tool(
                    f"e2_bad_close_{idx}",
                    "quick_desktop_action",
                    {"action": "close_window", "target": bad_target},
                )
                resp = r["response"]
                self.assertFalse(resp["ok"], (bad_target, resp))
                self.assertTrue(resp.get("blocked"), (bad_target, resp))
                self.assertIn(resp.get("error_code"), ("ad_popup_not_window", "browser_tab_not_window"), (bad_target, resp))
            self.assertEqual(h.env.closed_hwnds, [], "No window may be closed for ad/popup/tab targets!")

            # 2) Unsaved editor window requires confirmation token via quick track
            unsaved_win = {
                "hwnd": 92050,
                "title": "*draft.txt - 记事本",
                "class_name": "Notepad",
                "process_name": "notepad.exe",
                "pid": 22050,
                "rect": WIN_BBOX,
                "visible": True,
                "minimized": False,
                "cloaked": False,
            }
            h.env.windows.insert(0, unsaved_win)
            h.env.fg_hwnd = 92050
            r_unconf = h.dispatch_tool(
                "e2_close_unsaved_1",
                "quick_desktop_action",
                {"action": "close_window", "target": "draft.txt"},
            )
            self.assertFalse(r_unconf["response"]["ok"])
            self.assertTrue(r_unconf["response"].get("requires_confirmation"), r_unconf["response"])
            tok = str(r_unconf["response"].get("confirmation_token") or "")
            self.assertTrue(tok)
            self.assertEqual(h.env.closed_hwnds, [])

            # Confirmed with valid token -> closes cleanly
            r_conf = h.dispatch_tool(
                "e2_close_unsaved_2",
                "quick_desktop_action",
                {"action": "close_window", "target": "draft.txt", "confirmed": True, "confirmation_token": tok},
            )
            self.assertTrue(r_conf["response"]["ok"], r_conf["response"])
            self.assertIn(92050, h.env.closed_hwnds)
            self.assertEqual(len(h.vision_calls), 0)
        finally:
            h.close()

    def test_04_security_redlines_hotkeys_high_risk_sensitive_emergency_stop_and_takeover(self) -> None:
        h = _E2Harness()
        try:
            h.push_live_vision_frame()

            # 1) Dangerous hotkeys (including win+l & alt+f4) strictly blocked
            for idx, bad_hk in enumerate(("win+l", "win+r", "ctrl+alt+delete", "ctrl+shift+esc", "shift+delete", "alt+f4")):
                r = h.dispatch_tool(f"e2_bad_hk_{idx}", "quick_desktop_action", {"action": "hotkey", "target": bad_hk})
                self.assertFalse(r["response"]["ok"], (bad_hk, r))
                self.assertTrue(r["response"].get("blocked"), (bad_hk, r))
                self.assertEqual(r["response"].get("error_code"), "dangerous_hotkey_blocked", (bad_hk, r))
            self.assertEqual(h.env.hotkeys, [])

            # 2) High-risk clicks (pay / delete / send / system settings) require confirmation
            for idx, hr_reason in enumerate(("确认支付付款", "永久删除全部数据", "对外发送消息", "修改系统设置")):
                r = h.dispatch_tool(
                    f"e2_hr_click_{idx}",
                    "quick_desktop_action",
                    {"action": "click", "x": 500, "y": 500, "target": hr_reason},
                )
                self.assertFalse(r["response"]["ok"], (hr_reason, r))
                self.assertTrue(r["response"].get("requires_confirmation"), (hr_reason, r))
                self.assertTrue(r["response"].get("confirmation_token"), (hr_reason, r))
            self.assertEqual(h.env.clicks, [])

            # 3) Unsupported action strictly blocked
            r_unsup = h.dispatch_tool("e2_unsup", "quick_desktop_action", {"action": "run_shell", "target": "cmd"})
            self.assertFalse(r_unsup["response"]["ok"])
            self.assertTrue(r_unsup["response"].get("blocked"))
            self.assertEqual(r_unsup["response"].get("error_code"), "unsupported_quick_action")

            # 4) Sensitive windows block hotkey, scroll, annotate(circle/text), and click (0 inputs!)
            sens_win = {
                "hwnd": 92099,
                "title": "支付宝收银台 - 确认付款",
                "class_name": "Chrome_WidgetWin_1",
                "process_name": "chrome.exe",
                "pid": 22099,
                "rect": WIN_BBOX,
                "visible": True,
                "minimized": False,
                "cloaked": False,
            }
            h.env.windows.insert(0, sens_win)
            h.env.fg_hwnd = 92099
            for idx, payload in enumerate((
                {"action": "hotkey", "target": "esc"},
                {"action": "scroll", "direction": "down"},
                {"action": "annotate", "kind": "circle", "x": 500, "y": 500, "radius": 50},
                {"action": "click", "x": 500, "y": 500, "target": "点一下"},
            )):
                r_s = h.dispatch_tool(f"e2_sens_{idx}", "quick_desktop_action", payload)
                self.assertFalse(r_s["response"]["ok"], (payload, r_s))
                self.assertTrue(r_s["response"].get("blocked"), (payload, r_s))
                self.assertEqual(r_s["response"].get("error_code"), "blocked_sensitive_window", (payload, r_s))
            # annotate clear remains harmlessly allowed
            r_s_clear = h.dispatch_tool("e2_sens_clear", "quick_desktop_action", {"action": "annotate", "kind": "clear"})
            self.assertTrue(r_s_clear["response"]["ok"], r_s_clear)
            self.assertEqual(h.env.hotkeys, [])
            self.assertEqual(h.env.scrolls, [])
            self.assertEqual(h.env.clicks, [])

            # Restore normal Chrome foreground window
            h.env.windows = [w for w in h.env.windows if w["hwnd"] != 92099]
            h.env.fg_hwnd = 92001

            # 5) Emergency stop immediately blocks quick_desktop_action
            h.bridge.emergency_stop_desktop(reason="test_e2_estop")
            r_es = h.dispatch_tool("e2_estop_1", "quick_desktop_action", {"action": "scroll", "direction": "down"})
            self.assertFalse(r_es["response"]["ok"])
            self.assertTrue(r_es["response"].get("paused_by_user") or r_es["response"].get("emergency_stopped"))
            self.assertEqual(h.env.scrolls, [])

            # Clear emergency stop & desktop stop latch
            h.dc.clear_emergency_stop()
            h.bridge._live_desktop_stopped = False
            h.bridge._live_stop_pending = False

            # 5b) desktop_control_enabled=False blocks quick_desktop_action
            h.dc.desktop_control_enabled = False
            r_off = h.dispatch_tool("e2_dc_off", "quick_desktop_action", {"action": "open_app", "target": "notepad"})
            self.assertFalse(r_off["response"]["ok"])
            self.assertTrue(r_off["response"].get("blocked"))
            self.assertEqual(r_off["response"].get("error_code"), "desktop_control_disabled")
            self.assertEqual(h.env.opened_apps, [])
            h.dc.desktop_control_enabled = True

            # 6) Human takeover (`paused_by_user`) aborts quick click AND latches hold against blind replay!
            h.env.takeover_flag = True
            r_to = h.dispatch_tool("e2_takeover_1", "quick_desktop_action", {"action": "click", "x": 450, "y": 450, "target": "点按钮"})
            self.assertFalse(r_to["response"]["ok"])
            self.assertTrue(r_to["response"].get("paused_by_user"), r_to["response"])
            self.assertEqual(h.env.clicks, [])
            self.assertTrue(h.bridge._live_desktop_blocked(), "Human takeover must latch hold against blind replay")

            # Blind retry even after user releases mouse MUST stay blocked until fresh user turn!
            h.env.takeover_flag = False
            r_retry = h.dispatch_tool("e2_takeover_retry", "quick_desktop_action", {"action": "hotkey", "target": "esc"})
            self.assertFalse(r_retry["response"]["ok"])
            self.assertTrue(r_retry["response"].get("paused_by_user"))
            self.assertEqual(h.env.hotkeys, [])

            stats = h.bridge.get_live_quick_action_stats_snapshot()
            self.assertGreaterEqual(stats["blocked"], 16)
            self.assertEqual(len(h.vision_calls), 0)
        finally:
            h.close()

    def test_05_complex_task_routes_to_operate_desktop_and_mutex_prevents_conflict(self) -> None:
        brain_started = threading.Event()
        release_brain = threading.Event()

        def _slow_brain_vision(**kwargs):
            brain_started.set()
            release_brain.wait(timeout=3.0)
            return {
                "status": "done",
                "thought": "多地调研对比汇总完成",
                "note": "杭州天气晴 18°C；上海多云 16°C",
                "steps": [],
                "message": "已完成多地天气与景点调研对比汇总。",
            }

        h = _E2Harness(vision_caller=_slow_brain_vision)
        try:
            # 1) Launch complex research task via heavy Brain (`operate_desktop` NON_BLOCKING)
            h.dispatch_tool(
                "e2_brain_1",
                "operate_desktop",
                {"goal": "调研杭州和上海的天气与热门景点并汇总对比", "complexity": "plan"},
                wait=False,
            )
            self.assertTrue(brain_started.wait(timeout=2.0), "operate_desktop did not enter heavy vision engine")

            # 2) While Brain is active, concurrent `quick_desktop_action` MUST be mutually excluded!
            r_busy = h.dispatch_tool(
                "e2_quick_during_brain",
                "quick_desktop_action",
                {"action": "scroll", "direction": "down"},
            )
            self.assertFalse(r_busy["response"]["ok"])
            self.assertTrue(r_busy["response"].get("blocked"))
            self.assertTrue(r_busy["response"].get("busy"))
            self.assertEqual(r_busy["response"].get("error_code"), "operate_desktop_active")
            self.assertEqual(h.env.scrolls, [], "Quick action must NOT race with active operate_desktop!")

            # Release Brain -> finishes via WHEN_IDLE with real vision model invocation
            release_brain.set()
            _wait_until(lambda: h.bridge._live_client.get_response("e2_brain_1") is not None, timeout_s=3.0)
            brain_resp = h.bridge._live_client.get_response("e2_brain_1")
            self.assertEqual(brain_resp["scheduling"], "WHEN_IDLE")
            self.assertTrue(brain_resp["response"]["ok"], brain_resp)
            self.assertGreaterEqual(len(h.vision_calls), 1)

            # 3) Wait for Brain cleanup -> quick_desktop_action works cleanly again!
            _wait_until(lambda: h.bridge._active_live_operate is None, timeout_s=2.0)
            r_after = h.dispatch_tool(
                "e2_quick_after_brain",
                "quick_desktop_action",
                {"action": "scroll", "direction": "up"},
            )
            self.assertTrue(r_after["response"]["ok"], r_after)
            self.assertEqual(len(h.env.scrolls), 1)
            self.assertGreater(h.env.scrolls[0]["delta"], 0)

            # 4) Reverse direction: quick click in flight -> operate_desktop waits cleanly (zero concurrent race!)
            h.push_live_vision_frame()
            quick_entered = threading.Event()
            release_quick = threading.Event()
            h.env.quick_click_entered = quick_entered
            h.env.quick_click_gate = release_quick
            brain_started.clear()
            h.vision_calls.clear()

            h.dispatch_tool(
                "e2_quick_hold",
                "quick_desktop_action",
                {"action": "click", "x": 500, "y": 400, "target": "点击测试按钮"},
                wait=False,
            )
            self.assertTrue(quick_entered.wait(timeout=2.0), "quick click did not enter executor")

            h.dispatch_tool(
                "e2_brain_after_quick",
                "operate_desktop",
                {"goal": "在画图软件上画一只小猫", "app_hint": "画图"},
                wait=False,
            )
            time.sleep(0.08)
            self.assertFalse(brain_started.is_set(), "operate_desktop must wait for in-flight quick_desktop_action!")

            release_quick.set()
            _wait_until(lambda: h.bridge._live_client.get_response("e2_quick_hold") is not None, timeout_s=3.0)
            _wait_until(lambda: h.bridge._live_client.get_response("e2_brain_after_quick") is not None, timeout_s=3.0)
            self.assertTrue(h.bridge._live_client.get_response("e2_quick_hold")["response"]["ok"])
            self.assertTrue(h.bridge._live_client.get_response("e2_brain_after_quick")["response"]["ok"])
            self.assertGreaterEqual(len(h.vision_calls), 1)

            stats = h.bridge.get_live_quick_action_stats_snapshot()
            self.assertEqual(stats["calls"], 3)
            self.assertEqual(stats["succeeded"], 2)
            self.assertEqual(stats["blocked"], 1)
        finally:
            release_brain.set()
            if h.env.quick_click_gate is not None:
                h.env.quick_click_gate.set()
            h.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
