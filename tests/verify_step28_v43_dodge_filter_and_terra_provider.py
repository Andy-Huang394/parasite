"""Isolated unit + local HTTP mock + Playwright Dark/Light E2E regression suite for parasite v43 (backend_version=43).

STRICT ISOLATION GUARANTEES:
- Zero real mouse clicks, zero real window hide/resize, zero external network requests,
  zero WinMM calls, zero mutation of real user config files.

Coverage:
1. Bug 1 (Widget Filter + Fast Path):
   - Default foreground business window selection skips WS_EX_TOOLWINDOW, tiny windows (<220x140),
     and known status/tray/widget windows (StatusBarWnd, TrayNotifyWnd, Shell_TrayWnd, Progman,
     WorkerW, CEF-OSC-WIDGET, Qt51514WxTrayIconMessageWindowClass) and picks the real business app.
   - `screen_frames.select_target_business_window` skips the same tool/tiny/widget windows.
   - `_WINDOW_ACTION_ALIASES` & `gui_agent._match_fast_path` match colloquial "把框缩小", "框缩小一点",
     "把框变小", "把框放大", "框大一点", "缩小一点", "放大一点", "把窗缩小", "把界面放大"
     directly on zero-vision fast path (`rounds=0, model_used="fast_path"`).
2. Bug 2 (Parasite Auto-Dodge):
   - When a click point lands on parasite floating window while a non-sensitive business window
     (e.g. Muse) is underneath, `desktop_click` executes exact sequence:
     `SW_HIDE (hide_window) -> click_at -> cursor_restore -> SW_SHOWNOACTIVATE (show_window_noactivate)`
     and still restores parasite in `finally` even if `click_at` raises.
   - Pure parasite click (no business window underneath) is strictly blocked (`protected_window`).
   - Sensitive window (1Password) underneath parasite is strictly blocked (`blocked_sensitive_window`, 0 hide/click).
3. Bug 3 (1067px Speedup + >=12s Per-Round Timeout):
   - `gui_agent` captures frames at default `max_width=1067, quality=70` (verifying 1920x1080 -> 1067x600).
   - Per-round HTTP read timeout passed to vision caller is >= 12.0s.
4. OpenAI / CPA Compat Vision Provider (`gpt-6.1-terra`) & Connectivity Probe:
   - `build_openai_chat_vision_payload` & `build_openai_responses_vision_payload` construct valid
     multimodal payloads (`image_url` base64 / `input_image` base64 + `reasoning_effort="none"` + `service_tier="fast"`).
   - Local loopback mock HTTP server verifies end-to-end `openai_compat` vision loop (both `/v1/chat/completions`
     and `/v1/responses` auto-fallback when `/chat/completions` returns 404).
   - `POST /api/desktop_control/test_gui_model` minimal text probe returns `ok=True`, `latency_ms`,
     `model="gpt-6.1-terra"`, `plaintext_secret_persisted=False`.
   - Zero plaintext API key ever persisted to `desktop-control.json` or exposed in `/api/status` or error strings.
5. Headless Edge Dark & Light UI Verification:
   - `/api/status` reports `backend_version == 43`.
   - Drawer Tab 2 switches Gemini Native <-> OpenAI/CPA, configures `gpt-6.1-terra` + loopback mock URL +
     `effort=none` + temp memory key, applies config, clicks "测试连通性", and verifies both Dark & Light
     themes with 0 console errors, 0 page errors, and 0 WinMM calls.
"""

from __future__ import annotations

import asyncio
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
import urllib.request

from PIL import Image, ImageDraw

PROJECT_DIR = Path(__file__).resolve().parent.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from desktop_actions import (  # noqa: E402
    DESKTOP_CONTROL_VERSION,
    DesktopActionManager,
    WS_EX_TOOLWINDOW_FLAG,
    is_tool_or_widget_window,
    normalize_window_action,
)
from gui_agent import (  # noqa: E402
    DEFAULT_GUI_CAPTURE_MAX_WIDTH,
    DEFAULT_GUI_CAPTURE_QUALITY,
    DEFAULT_GUI_PER_ROUND_TIMEOUT_S,
    GUI_AGENT_VERSION,
    GUI_PROVIDER_GEMINI,
    GUI_PROVIDER_OPENAI,
    GuiAgentManager,
    _match_fast_path,
    build_openai_chat_vision_payload,
    build_openai_responses_vision_payload,
    resolve_openai_compat_endpoint,
)
from mic_winmm import get_winmm_call_counts  # noqa: E402
from screen_frames import (  # noqa: E402
    SCREEN_VISION_VERSION,
    ScreenVisionManager,
    select_target_business_window,
)
from server import CompanionServer  # noqa: E402


def _http_json(url: str, *, method: str = "GET", body: Optional[Dict[str, Any]] = None) -> Tuple[int, Dict[str, Any]]:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    headers = {"Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=8.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = {"raw": raw}
        return exc.code, parsed


class MockDodgeDesktopExecutor:
    """Strictly isolated mock desktop executor recording exact hide -> click -> cursor -> show sequence."""

    def __init__(
        self,
        *,
        windows: List[Dict[str, Any]],
        cursor: Tuple[int, int] = (1500, 900),
        fail_click_with_exc: bool = False,
    ) -> None:
        self.windows = [dict(w) for w in windows]
        self.hidden_hwnds: set[int] = set()
        self.cursor: Tuple[int, int] = cursor
        self.fail_click_with_exc = fail_click_with_exc
        self.call_sequence: List[str] = []
        self.window_actions: List[Dict[str, Any]] = []
        self.clicks: List[Dict[str, Any]] = []

    def list_windows(self, filter_text: str = "") -> List[Dict[str, Any]]:
        out = []
        ft = (filter_text or "").strip().lower()
        for w in self.windows:
            if int(w.get("hwnd") or 0) in self.hidden_hwnds:
                continue
            if ft and ft not in str(w.get("title") or "").lower() and ft not in str(w.get("process_name") or "").lower():
                continue
            out.append(dict(w))
        return out

    def window_at_point(self, x: int, y: int) -> Optional[Dict[str, Any]]:
        for w in self.windows:
            hwnd = int(w.get("hwnd") or 0)
            if hwnd in self.hidden_hwnds or w.get("visible") is False or w.get("minimized") is True:
                continue
            rect = w.get("rect")
            if isinstance(rect, (tuple, list)) and len(rect) == 4:
                if rect[0] <= x < rect[2] and rect[1] <= y < rect[3]:
                    return dict(w)
        return None

    def get_cursor_pos(self) -> Tuple[int, int]:
        return self.cursor

    def set_cursor_pos(self, x: int, y: int) -> bool:
        self.cursor = (int(x), int(y))
        self.call_sequence.append(f"restore_cursor:({int(x)},{int(y)})")
        return True

    def hide_window(self, hwnd: int) -> bool:
        self.hidden_hwnds.add(int(hwnd))
        self.call_sequence.append(f"SW_HIDE:{int(hwnd)}")
        return True

    def show_window_noactivate(self, hwnd: int) -> bool:
        self.hidden_hwnds.discard(int(hwnd))
        self.call_sequence.append(f"SW_SHOWNOACTIVATE:{int(hwnd)}")
        return True

    def click_at(self, x: int, y: int, *, button: str = "left", is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        self.call_sequence.append(f"click:({int(x)},{int(y)}):{button}")
        if self.fail_click_with_exc:
            self.cursor = (-80, 77)  # user moved while the adapter failed
            raise RuntimeError("simulated_click_boom")
        self.cursor = (int(x), int(y))
        rec = {"ok": True, "x": int(x), "y": int(y), "button": button}
        self.clicks.append(rec)
        return dict(rec)

    def window_action(
        self,
        action: str,
        hwnd: int,
        window_info: Dict[str, Any],
        *,
        is_aborted: Callable[[], bool],
        scale: Optional[float] = None,
        width_pct: Optional[float] = None,
        height_pct: Optional[float] = None,
    ) -> Dict[str, Any]:
        rec = {
            "ok": True,
            "action": action,
            "hwnd": int(hwnd),
            "title": str(window_info.get("title") or ""),
            "process_name": str(window_info.get("process_name") or ""),
            "resized": True,
            "scale": scale,
        }
        self.window_actions.append(rec)
        return dict(rec)

    def get_screen_rect(self) -> Tuple[int, int, int, int]:
        return (0, 0, 1920, 1080)


def _start_mock_cpa_server() -> Tuple[HTTPServer, str, Dict[str, Any]]:
    state: Dict[str, Any] = {
        "requests": [],
        "force_responses_only": False,
        "force_chat_only": False,
        "round_counter": 0,
    }

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length).decode("utf-8", "replace")
            try:
                body = json.loads(raw) if raw else {}
            except Exception:
                body = {}
            auth = self.headers.get("Authorization") or ""
            state["requests"].append({"path": self.path, "auth": auth, "body": body})

            if self.path.endswith("/chat/completions") and state["force_responses_only"]:
                resp_bytes = json.dumps({"error": {"message": "Please use /v1/responses endpoint"}}).encode("utf-8")
                self.send_response(404)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp_bytes)))
                self.end_headers()
                self.wfile.write(resp_bytes)
                return
            if self.path.endswith("/responses") and state["force_chat_only"]:
                resp_bytes = json.dumps({"error": {"message": "Responses endpoint not found"}}).encode("utf-8")
                self.send_response(404)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp_bytes)))
                self.end_headers()
                self.wfile.write(resp_bytes)
                return

            # Distinguish minimal text probe vs multimodal GUI vision call
            is_probe = False
            if self.path.endswith("/chat/completions"):
                msgs = body.get("messages") or []
                is_probe = len(msgs) == 1 and isinstance(msgs[0].get("content"), str)
            elif self.path.endswith("/responses"):
                is_probe = isinstance(body.get("input"), str)

            if is_probe:
                if self.path.endswith("/responses"):
                    out = {"id": "resp_probe", "output_text": "OK"}
                else:
                    out = {
                        "id": "chat_probe",
                        "choices": [{"message": {"role": "assistant", "content": "OK"}}],
                    }
            else:
                state["round_counter"] += 1
                if state["round_counter"] == 1:
                    plan = {
                        "status": "continue",
                        "thought": "看到 Muse 搜索框，准备点击输入",
                        "steps": [{"action": "click", "x_norm": 180, "y_norm": 80, "scope": "window", "reason": "点击搜索框"}],
                        "message": "正在点击搜索框",
                    }
                else:
                    plan = {
                        "status": "done",
                        "thought": "已确认点击生效",
                        "steps": [],
                        "message": "已在 Muse 点击搜索框并确认完成",
                    }
                plan_str = json.dumps(plan, ensure_ascii=False)
                if self.path.endswith("/responses"):
                    out = {
                        "id": "resp_vis",
                        "output": [
                            {
                                "type": "message",
                                "content": [{"type": "output_text", "text": plan_str}],
                            }
                        ],
                    }
                else:
                    out = {
                        "id": "chat_vis",
                        "choices": [{"message": {"role": "assistant", "content": plan_str}}],
                    }

            resp_bytes = json.dumps(out, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp_bytes)))
            self.end_headers()
            self.wfile.write(resp_bytes)

    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{port}/v1", state


def test_bug1_widget_filter_and_fast_path() -> None:
    print("[1/6] Testing Bug 1: widget/status window filter + colloquial '把框缩小' fast path...")
    assert DESKTOP_CONTROL_VERSION >= 43
    assert GUI_AGENT_VERSION >= 43
    assert SCREEN_VISION_VERSION >= 40

    # Verify widget detection helper directly
    widgets = [
        {"hwnd": 101, "title": "StatusBarWnd", "class_name": "StatusBarWnd", "process_name": "widget.exe", "rect": (0, 0, 400, 40)},
        {"hwnd": 102, "title": "Tray", "class_name": "TrayNotifyWnd", "process_name": "explorer.exe", "rect": (1600, 1040, 1920, 1080)},
        {"hwnd": 103, "title": "Overlay", "class_name": "CEF-OSC-WIDGET", "process_name": "nvcontainer.exe", "rect": (0, 0, 1920, 1080)},
        {"hwnd": 104, "title": "WeChat Tray", "class_name": "Qt51514WxTrayIconMessageWindowClass", "process_name": "Weixin.exe", "rect": (1700, 1000, 1740, 1040)},
        {"hwnd": 105, "title": "Floating Palette", "class_name": "ToolWin", "process_name": "tool.exe", "ex_style": WS_EX_TOOLWINDOW_FLAG, "rect": (100, 100, 600, 500)},
        {"hwnd": 106, "title": "Tiny Pill", "class_name": "MiniBar", "process_name": "mini.exe", "rect": (200, 200, 400, 320)},  # 200x120 (<220x140)
        {"hwnd": 107, "title": "Program Manager", "class_name": "Progman", "process_name": "explorer.exe", "rect": (0, 0, 1920, 1080)},
        {"hwnd": 108, "title": "Worker", "class_name": "WorkerW", "process_name": "explorer.exe", "rect": (0, 0, 1920, 1080)},
        {"hwnd": 109, "title": "Taskbar", "class_name": "Shell_TrayWnd", "process_name": "explorer.exe", "rect": (0, 1040, 1920, 1080)},
    ]
    for w in widgets:
        assert is_tool_or_widget_window(w) is True, w

    muse_win = {
        "hwnd": 7777,
        "title": "Muse - 音乐播放器",
        "class_name": "Chrome_WidgetWin_1",
        "process_name": "Muse.exe",
        "pid": 77770,
        "rect": (120, 80, 1320, 880),  # 1200x800
        "visible": True,
        "minimized": False,
        "ex_style": 0,
    }
    assert is_tool_or_widget_window(muse_win) is False

    # screen_frames.select_target_business_window MUST skip all widgets & parasite and select Muse
    parasite_win = {
        "hwnd": 9001,
        "title": "parasite",
        "class_name": "ParasiteFramelessHost",
        "process_name": "pythonw.exe",
        "pid": 99991,
        "rect": (80, 60, 540, 780),
        "visible": True,
        "minimized": False,
    }
    z_list = [parasite_win, *widgets, muse_win]
    picked = select_target_business_window(z_list, self_pid=99991)
    assert picked is not None and picked["hwnd"] == 7777, picked

    # desktop_window_action("shrink", "") MUST skip all widgets and resize Muse!
    exec_mock = MockDodgeDesktopExecutor(windows=z_list)
    with tempfile.TemporaryDirectory() as td:
        dc = DesktopActionManager(config_path=Path(td) / "dc.json", executor=exec_mock, self_pid=99991)
        r = dc.desktop_window_action("shrink", "")
        assert r["ok"] is True and r["hwnd"] == 7777 and r["title"] == "Muse - 音乐播放器", r

        # Aliases check
        for alias_shrink in ("把框缩小", "框缩小一点", "把框变小", "缩小一点", "把窗缩小", "把界面缩小"):
            assert normalize_window_action(alias_shrink) == "shrink", alias_shrink
        for alias_enlarge in ("把框放大", "框大一点", "把框变大", "放大一点", "把窗放大", "把界面放大"):
            assert normalize_window_action(alias_enlarge) == "enlarge", alias_enlarge

        # Fast-path recognition check
        for phrase, expected_op in [
            ("把框缩小", "shrink"),
            ("框缩小一点", "shrink"),
            ("把框变小", "shrink"),
            ("缩小一点", "shrink"),
            ("把窗缩小一点", "shrink"),
            ("把界面变小", "shrink"),
            ("把框放大", "enlarge"),
            ("框大一点", "enlarge"),
            ("把框变大", "enlarge"),
            ("放大一点", "enlarge"),
            ("把界面放大一点", "enlarge"),
        ]:
            fp = _match_fast_path(phrase)
            assert fp is not None and fp[0] == "window_action" and fp[1]["action"] == expected_op and fp[1]["query"] == "", (phrase, fp)

        # End-to-end zero-vision fast-path via GuiAgentManager (vision_caller must NOT be called!)
        vision_called = []
        sv = ScreenVisionManager(
            config_path=Path(td) / "sv.json",
            grabber=lambda bbox=None, all_screens=True: Image.new("RGB", (1920, 1080), (20, 24, 30)),
            window_provider=lambda: z_list,
            self_pid=99991,
        )
        ga = GuiAgentManager(
            desktop_actions=dc,
            screen_vision=sv,
            config_path=Path(td) / "dc.json",
            vision_caller=lambda **kw: vision_called.append(kw),
            allow_external=False,
        )
        res_fp = ga.run_goal("把框缩小")
        assert res_fp["ok"] is True and res_fp["fast_path"] is True and res_fp["rounds"] == 0, res_fp
        assert len(vision_called) == 0, vision_called
        assert exec_mock.window_actions[-1]["hwnd"] == 7777 and exec_mock.window_actions[-1]["action"] == "shrink"
    print("    PASSED: Widget/tool/tiny windows filtered cleanly; '把框缩小'/'框大一点' hit zero-vision fast path.")


def test_bug2_parasite_auto_dodge() -> None:
    print("[2/6] Testing Bug 2: parasite auto-dodge (SW_HIDE -> click -> SW_SHOWNOACTIVATE) & safety blocks...")
    parasite_win = {
        "hwnd": 9001,
        "title": "parasite",
        "class_name": "ParasiteFramelessHost",
        "process_name": "pythonw.exe",
        "pid": 99991,
        "rect": (100, 60, 560, 780),  # Overlaps Muse's top-left search box!
        "visible": True,
        "minimized": False,
    }
    muse_win = {
        "hwnd": 7777,
        "title": "Muse - 音乐播放器",
        "class_name": "Chrome_WidgetWin_1",
        "process_name": "Muse.exe",
        "pid": 77770,
        "rect": (200, 100, 1400, 900),  # 1200x800; (320, 180) is covered by parasite!
        "visible": True,
        "minimized": False,
    }
    onepw_win = {
        "hwnd": 8888,
        "title": "1Password - Vault",
        "class_name": "1PasswordWnd",
        "process_name": "1Password.exe",
        "pid": 88880,
        "rect": (100, 500, 560, 780),  # Sensitive window underneath parasite!
        "visible": True,
        "minimized": False,
    }

    with tempfile.TemporaryDirectory() as td:
        # Case A: Parasite overlaps Muse -> auto-dodge SW_HIDE -> click -> restore_cursor -> SW_SHOWNOACTIVATE!
        exec_a = MockDodgeDesktopExecutor(windows=[parasite_win, muse_win], cursor=(1500, 900))
        dc_a = DesktopActionManager(
            config_path=Path(td) / "dc_a.json",
            executor=exec_a,
            self_pid=99991,
            dodge_settle_s=0.0,
        )
        # explicit_bbox = Muse (200, 100, 1400, 900); x_norm=100 -> 320, y_norm=100 -> 180 (inside BOTH parasite & Muse!)
        r_dodge = dc_a.desktop_click(
            100,
            100,
            scope="window",
            reason="点击 Muse 左上角搜索框",
            explicit_bbox=[200, 100, 1400, 900],
            explicit_scope="window",
        )
        assert r_dodge["ok"] is True and r_dodge.get("parasite_dodged") is True and r_dodge.get("dodged_hwnd") == 9001, r_dodge
        assert (r_dodge["x"], r_dodge["y"]) == (320, 180), r_dodge
        assert exec_a.call_sequence == [
            "SW_HIDE:9001",
            "click:(320,180):left",
            "restore_cursor:(1500,900)",
            "SW_SHOWNOACTIVATE:9001",
        ], exec_a.call_sequence
        assert 9001 not in exec_a.hidden_hwnds

        # Case B: Even if click_at raises an exception, parasite MUST still be restored via SW_SHOWNOACTIVATE!
        exec_boom = MockDodgeDesktopExecutor(windows=[parasite_win, muse_win], cursor=(1500, 900), fail_click_with_exc=True)
        dc_boom = DesktopActionManager(config_path=Path(td) / "dc_b.json", executor=exec_boom, self_pid=99991, dodge_settle_s=0.0)
        try:
            dc_boom.desktop_click(100, 100, scope="window", explicit_bbox=[200, 100, 1400, 900], explicit_scope="window")
            assert False, "Expected simulated_click_boom"
        except RuntimeError:
            pass
        assert exec_boom.call_sequence == [
            "SW_HIDE:9001",
            "click:(320,180):left",
            "SW_SHOWNOACTIVATE:9001",
        ], exec_boom.call_sequence
        assert exec_boom.cursor == (-80, 77)
        assert 9001 not in exec_boom.hidden_hwnds

        # Case C: Pure click on parasite with NO business window underneath -> blocked with protected_window (0 hide, 0 click)!
        # (120, 80) is inside parasite (100,60,560,780) but outside Muse (200,100,1400,900)!
        exec_c = MockDodgeDesktopExecutor(windows=[parasite_win, muse_win])
        dc_c = DesktopActionManager(config_path=Path(td) / "dc_c.json", executor=exec_c, self_pid=99991, dodge_settle_s=0.0)
        # screen 1920x1080: x_norm=62.5 -> 120, y_norm=74.07 -> 80
        r_pure_self = dc_c.desktop_click(62.5, 74.07, scope="screen", reason="点击纯 parasite 区域", explicit_bbox=[0, 0, 1920, 1080], explicit_scope="screen")
        assert r_pure_self["ok"] is False and r_pure_self["blocked"] is True and r_pure_self["error_code"] == "protected_window", r_pure_self
        assert exec_c.call_sequence == [], exec_c.call_sequence

        # Case D: Sensitive window (1Password) underneath parasite -> blocked_sensitive_window (0 hide, 0 click)!
        exec_d = MockDodgeDesktopExecutor(windows=[parasite_win, onepw_win])
        dc_d = DesktopActionManager(config_path=Path(td) / "dc_d.json", executor=exec_d, self_pid=99991, dodge_settle_s=0.0)
        # (300, 600) is inside parasite AND 1Password! On 1920x1080: x_norm=156.25, y_norm=555.56
        r_sens = dc_d.desktop_click(156.25, 555.56, scope="screen", explicit_bbox=[0, 0, 1920, 1080], explicit_scope="screen")
        assert r_sens["ok"] is False and r_sens["blocked"] is True and r_sens["error_code"] == "blocked_sensitive_window", r_sens
        assert exec_d.call_sequence == [], exec_d.call_sequence
    print("    PASSED: Parasite auto-dodge sequence SW_HIDE -> click -> cursor -> SW_SHOWNOACTIVATE verified; pure-self & sensitive blocked.")


def test_bug3_1067px_and_timeout() -> None:
    print("[3/6] Testing Bug 3: 1067px/q70 capture speedup & >=12s per-round HTTP read timeout...")
    assert DEFAULT_GUI_CAPTURE_MAX_WIDTH == 1067
    assert DEFAULT_GUI_CAPTURE_QUALITY == 70
    assert DEFAULT_GUI_PER_ROUND_TIMEOUT_S >= 12.0

    muse_win = {
        "hwnd": 7777,
        "title": "Muse - 音乐播放器",
        "class_name": "Chrome_WidgetWin_1",
        "process_name": "Muse.exe",
        "pid": 77770,
        "rect": (0, 0, 1920, 1080),
        "visible": True,
        "minimized": False,
    }
    captured_dims: List[Tuple[int, int]] = []
    captured_timeouts: List[float] = []

    def _mock_grab(bbox=None, all_screens=True):
        img = Image.new("RGB", (1920, 1080), (18, 22, 32))
        d = ImageDraw.Draw(img)
        d.rectangle((80, 40, 500, 100), fill=(48, 120, 180))
        return img

    def _mock_vision(**kw):
        meta = kw["meta"]
        captured_dims.append((int(meta["width"]), int(meta["height"])))
        captured_timeouts.append(float(kw["timeout_s"]))
        return {"status": "done", "thought": "看到了 1067x600 画面", "steps": [], "message": "完成"}

    with tempfile.TemporaryDirectory() as td:
        sv = ScreenVisionManager(
            config_path=Path(td) / "sv.json",
            grabber=_mock_grab,
            window_provider=lambda: [muse_win],
            self_pid=99991,
        )
        dc = DesktopActionManager(
            config_path=Path(td) / "dc.json",
            executor=MockDodgeDesktopExecutor(windows=[muse_win]),
            self_pid=99991,
        )
        ga = GuiAgentManager(
            desktop_actions=dc,
            screen_vision=sv,
            config_path=Path(td) / "dc.json",
            vision_caller=_mock_vision,
            allow_external=False,
        )
        res = ga.run_goal("看看 Muse 界面是否打开")
        assert res["ok"] is True and res["status"] == "done", res
        assert captured_dims == [(1067, 600)], captured_dims
        assert captured_timeouts and captured_timeouts[0] >= 12.0, captured_timeouts
    print("    PASSED: gui_agent captured at 1067x600 (q70) and per-round timeout >= 12.0s.")


def test_openai_cpa_terra_provider_and_probe() -> None:
    print("[4/6] Testing OpenAI/CPA provider (gpt-6.1-terra, chat_completions & responses, zero plaintext key)...")
    # 1. Payload builders & endpoint resolver
    assert resolve_openai_compat_endpoint("https://api.openai.com/v1", "chat_completions") == "https://api.openai.com/v1/chat/completions"
    assert resolve_openai_compat_endpoint("https://api.openai.com/v1", "responses") == "https://api.openai.com/v1/responses"
    assert resolve_openai_compat_endpoint("http://127.0.0.1:8317", "chat_completions") == "http://127.0.0.1:8317/v1/chat/completions"
    assert resolve_openai_compat_endpoint("http://127.0.0.1:8317", "responses") == "http://127.0.0.1:8317/v1/responses"

    chat_p = build_openai_chat_vision_payload(
        model="gpt-6.1-terra",
        prompt_text="click search",
        jpeg_bytes=b"\xff\xd8\xff\xe0MOCKJPEG",
        reasoning_effort="none",
        service_tier="fast",
    )
    assert chat_p["model"] == "gpt-6.1-terra"
    assert chat_p["reasoning_effort"] == "none"
    assert chat_p["service_tier"] == "fast"
    assert chat_p["messages"][1]["content"][1]["type"] == "image_url"
    assert chat_p["messages"][1]["content"][1]["image_url"]["url"].startswith("data:image/jpeg;base64,")

    resp_p = build_openai_responses_vision_payload(
        model="gpt-6.1-terra",
        prompt_text="click search",
        jpeg_bytes=b"\xff\xd8\xff\xe0MOCKJPEG",
        reasoning_effort="low",
        service_tier="fast",
    )
    assert resp_p["model"] == "gpt-6.1-terra"
    assert resp_p["reasoning"] == {"effort": "low"}
    assert resp_p["service_tier"] == "fast"
    assert resp_p["input"][0]["content"][1]["type"] == "input_image"
    assert resp_p["input"][0]["content"][1]["image_url"].startswith("data:image/jpeg;base64,")

    # 2. Live loopback mock CPA HTTP server (no external network!)
    mock_srv, mock_base_url, mock_state = _start_mock_cpa_server()
    secret_tok = "sk-test-terra-NEVER-PERSIST-99887766"
    try:
        muse_win = {
            "hwnd": 7777,
            "title": "Muse - 音乐播放器",
            "class_name": "Chrome_WidgetWin_1",
            "process_name": "Muse.exe",
            "pid": 77770,
            "rect": (100, 100, 1300, 900),
            "visible": True,
            "minimized": False,
        }
        with tempfile.TemporaryDirectory() as td:
            dc_path = Path(td) / "desktop-control.json"
            sv = ScreenVisionManager(
                config_path=Path(td) / "sv.json",
                grabber=lambda bbox=None, all_screens=True: Image.new("RGB", (1920, 1080), (24, 28, 36)),
                window_provider=lambda: [muse_win],
                self_pid=99991,
            )
            exec_mock = MockDodgeDesktopExecutor(windows=[muse_win])
            dc = DesktopActionManager(config_path=dc_path, executor=exec_mock, self_pid=99991, dodge_settle_s=0.0)
            ga = GuiAgentManager(
                desktop_actions=dc,
                screen_vision=sv,
                config_path=dc_path,
                allow_external=False,  # Loopback mock server is allowed; external URLs strictly blocked!
            )

            # Configure openai_compat with gpt-6.1-terra + effort=none + temp memory key
            snap = ga.update_config(
                provider=GUI_PROVIDER_OPENAI,
                openai_base_url=mock_base_url,
                openai_model="gpt-6.1-terra",
                openai_api_format="auto",
                reasoning_effort="none",
                service_tier="fast",
                openai_api_key_env="CPA_API_KEY",
                openai_api_key=secret_tok,
            )
            assert snap["provider"] == "openai_compat"
            assert snap["active_model"] == "gpt-6.1-terra"
            assert snap["has_openai_api_key"] is True
            assert snap["plaintext_secret_persisted"] is False
            assert secret_tok not in json.dumps(snap, ensure_ascii=False)

            # Verify desktop-control.json has ZERO plaintext secret!
            disk_raw = dc_path.read_text(encoding="utf-8")
            assert secret_tok not in disk_raw, "SECRET LEAKED TO DISK!"
            disk_json = json.loads(disk_raw)
            assert disk_json["gui_agent"]["provider"] == "openai_compat"
            assert disk_json["gui_agent"]["openai_model"] == "gpt-6.1-terra"
            assert disk_json["gui_agent"]["reasoning_effort"] == "none"

            # Run full 2-round visual loop: auto prefers /v1/responses for gpt-6.1-terra & chains previous_response_id
            res_auto = ga.run_goal("点击 Muse 搜索框")
            assert res_auto["ok"] is True and res_auto["status"] == "done" and res_auto["rounds"] == 2, res_auto
            assert res_auto["model_used"] == "gpt-6.1-terra", res_auto
            assert len(exec_mock.clicks) == 1
            assert any(r["path"].endswith("/responses") and r["auth"] == f"Bearer {secret_tok}" for r in mock_state["requests"])
            resp_req = next(r["body"] for r in mock_state["requests"] if r["path"].endswith("/responses"))
            assert resp_req["model"] == "gpt-6.1-terra"
            assert resp_req["input"][0]["content"][1]["type"] == "input_image"
            assert resp_req["reasoning"] == {"effort": "none"}
            assert resp_req["service_tier"] == "fast"
            assert ga.snapshot()["stats"]["responses_chain_hits"] >= 1

            # Verify auto-fallback to /v1/chat/completions when /responses returns 404!
            mock_state["force_chat_only"] = True
            mock_state["round_counter"] = 0
            mock_state["requests"].clear()
            res = ga.run_goal("点击 Muse 搜索框")
            assert res["ok"] is True and res["status"] == "done" and res["rounds"] == 2, res
            assert any(r["path"].endswith("/chat/completions") and r["auth"] == f"Bearer {secret_tok}" for r in mock_state["requests"])
            chat_req_body = next(r["body"] for r in mock_state["requests"] if r["path"].endswith("/chat/completions"))
            assert chat_req_body["model"] == "gpt-6.1-terra"
            assert chat_req_body["reasoning_effort"] == "none"
            assert chat_req_body["service_tier"] == "fast"

            # Verify auto-fallback to /v1/responses when /chat/completions returns 404!
            mock_state["force_chat_only"] = False
            mock_state["force_responses_only"] = True
            mock_state["round_counter"] = 0
            mock_state["requests"].clear()
            ga.update_config(openai_api_format="auto")
            res_r = ga.run_goal("点击 Muse 搜索框")
            assert res_r["ok"] is True and res_r["status"] == "done" and res_r["rounds"] == 2, res_r
            assert any(r["path"].endswith("/responses") for r in mock_state["requests"]), mock_state["requests"]

            # Verify minimal text connectivity probe
            probe = ga.test_connectivity()
            assert probe["ok"] is True and probe["model"] == "gpt-6.1-terra" and probe["api_format"] == "responses", probe
            assert probe["latency_ms"] >= 0.0 and probe["plaintext_secret_persisted"] is False
            assert secret_tok not in json.dumps(probe, ensure_ascii=False)

            # Verify external URL is blocked when allow_external=False
            probe_ext = ga.test_connectivity(provider="openai_compat", base_url="https://api.openai.com/v1", model="gpt-6.1-terra")
            assert probe_ext["ok"] is False and probe_ext["error_code"] == "external_blocked_in_isolated_mode", probe_ext
    finally:
        mock_srv.shutdown()
        mock_srv.server_close()
    print("    PASSED: OpenAI/CPA provider (/chat/completions + /responses auto-fallback + probe + zero secret on disk) verified.")


def test_server_and_playwright_ui_dark_light() -> None:
    print("[5/6] Testing CompanionServer (/api/status v43, /api/desktop_control/test_gui_model) & Playwright Dark/Light UI...")
    winmm_before = dict(get_winmm_call_counts())
    mock_srv, mock_base_url, mock_state = _start_mock_cpa_server()
    secret_ui = "sk-ui-probe-NEVER-WRITE-TO-DISK-12345"

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        dc_cfg = tmp / "desktop-control.json"
        presets_cfg = tmp / "presets.json"
        presets_cfg.write_text((PROJECT_DIR / "presets.example.json").read_text(encoding="utf-8"), encoding="utf-8")

        srv = CompanionServer(
            project_dir=PROJECT_DIR,
            host="127.0.0.1",
            port=0,
            enable_test_hooks=True,
            skip_asr_warm=True,
            skip_smart_turn_warm=True,
            fake_mic=True,
            allow_filler_warm=False,
            presets_path=presets_cfg,
            policy_path=tmp / "policy.json",
            chat_config_path=tmp / "chat.json",
            orca_target_config_path=tmp / "orca-target.json",
            auto_discover_orca_targets=False,
            async_prefetch_orca_targets=False,
            filler_config_path=tmp / "filler.json",
            vad_config_path=tmp / "vad.json",
            hotwords_config_path=tmp / "hotwords.json",
            dual_brain_config_path=tmp / "dual-brain.json",
            voice_engine_config_path=tmp / "voice-engine.json",
            desktop_control_config_path=dc_cfg,
            desktop_executor=MockDodgeDesktopExecutor(windows=[]),
            screen_vision_config_path=tmp / "screen-vision.json",
            screen_grabber=lambda bbox=None, all_screens=True: Image.new("RGB", (1920, 1080), (16, 20, 28)),
            screen_window_provider=lambda: [],
            focus_prefs_path=tmp / "focus-prefs.json",
            audio_purifier_config_path=tmp / "audio-purifier.json",
            owner_voiceprint_path=tmp / "owner-voiceprint.json",
        )

        started = threading.Event()
        stop_evt = threading.Event()

        def _run_srv() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            runner = loop.run_until_complete(srv.start())
            started.set()
            try:
                while not stop_evt.is_set():
                    loop.run_until_complete(asyncio.sleep(0.05))
            finally:
                loop.run_until_complete(runner.cleanup())
                loop.close()

        th = threading.Thread(target=_run_srv, daemon=True)
        th.start()
        assert started.wait(timeout=10.0), "CompanionServer failed to start"
        base_url = f"http://127.0.0.1:{srv.actual_port}"

        try:
            code, st = _http_json(f"{base_url}/api/status")
            assert code == 200 and st["backend_version"] >= 43, (code, st.get("backend_version"))
            assert st["gui_agent"]["provider"] == "gemini_native"
            assert st["gui_agent"]["capture_max_width"] == 1067
            assert st["gui_agent"]["capture_quality"] == 70

            # Direct API test of /api/desktop_control/test_gui_model
            p_code, p_res = _http_json(
                f"{base_url}/api/desktop_control/test_gui_model",
                method="POST",
                body={
                    "provider": "openai_compat",
                    "base_url": mock_base_url,
                    "model": "gpt-6.1-terra",
                    "reasoning_effort": "none",
                    "api_key": secret_ui,
                },
            )
            assert p_code == 200 and p_res["ok"] is True and p_res["model"] == "gpt-6.1-terra", (p_code, p_res)
            assert p_res["plaintext_secret_persisted"] is False
            assert secret_ui not in json.dumps(p_res, ensure_ascii=False)

            # Playwright Headless Edge Dark & Light Drawer Tab 2 UI verification
            from playwright.sync_api import sync_playwright

            console_errors: List[str] = []
            page_errors: List[str] = []
            with sync_playwright() as p:
                browser = p.chromium.launch(channel="msedge", headless=True)
                page = browser.new_page(viewport={"width": 1180, "height": 720})
                page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
                page.on("pageerror", lambda e: page_errors.append(str(e)))

                page.goto(base_url, wait_until="networkidle")
                page.wait_for_function("() => (window.__ORCA_VOICE_DEBUG__?.getSnapshot().backendVersion || 0) >= 43")

                # Open Drawer -> Tab 2
                page.click("#btn-presets")
                page.wait_for_selector("#presets-drawer", state="visible")
                page.click('#drawer-tabs [data-tab="chat"]')
                page.wait_for_selector("#drw-sel-gui-provider", state="visible")

                # Default Gemini Native visible
                assert page.input_value("#drw-sel-gui-provider") == "gemini_native"
                assert page.is_visible("#drw-sel-gui-model")
                assert not page.is_visible("#drw-gui-openai-panel")

                # Switch to OpenAI / CPA provider
                page.select_option("#drw-sel-gui-provider", "openai_compat")
                page.wait_for_selector("#drw-gui-openai-panel", state="visible")
                assert page.input_value("#drw-f-gui-openai-model") == "gpt-6.1-terra"
                assert page.input_value("#drw-sel-gui-effort") == "none"

                # Fill loopback Base URL, env name, temp memory key, save & probe
                page.fill("#drw-f-gui-openai-base-url", mock_base_url)
                page.fill("#drw-f-gui-openai-key-env", "CPA_API_KEY")
                page.fill("#drw-f-gui-openai-key", secret_ui)
                page.click("#drw-btn-save-gui-engine")
                page.wait_for_function(
                    "() => (document.getElementById('drw-gui-test-msg')?.textContent || '').includes('已应用')",
                    timeout=5000,
                )
                # Password field must be cleared after saving to RAM
                assert page.input_value("#drw-f-gui-openai-key") == ""

                # Click "测试连通性" button -> verifies live probe message
                page.click("#drw-btn-test-gui-model")
                page.wait_for_function(
                    "() => (document.getElementById('drw-gui-test-msg')?.textContent || '').includes('连通正常') && (document.getElementById('drw-gui-test-msg')?.textContent || '').includes('gpt-6.1-terra')",
                    timeout=6000,
                )

                # Verify Light theme & Dark theme both render cleanly with 0 errors
                page.evaluate("() => window.__ORCA_VOICE_DEBUG__.setTheme('light')")
                page.wait_for_function("() => document.documentElement.dataset.theme === 'light'")
                page.wait_for_timeout(120)
                assert page.is_visible("#drw-gui-openai-panel")
                assert page.is_visible("#drw-btn-test-gui-model")

                page.evaluate("() => window.__ORCA_VOICE_DEBUG__.setTheme('dark')")
                page.wait_for_function("() => document.documentElement.dataset.theme === 'dark'")
                page.wait_for_timeout(120)
                browser.close()

            # Verify zero plaintext secret persisted on disk or in /api/status
            assert dc_cfg.is_file()
            disk_txt = dc_cfg.read_text(encoding="utf-8")
            assert secret_ui not in disk_txt, "UI secret leaked to desktop-control.json!"
            saved = json.loads(disk_txt)
            assert saved["gui_agent"]["provider"] == "openai_compat"
            assert saved["gui_agent"]["openai_model"] == "gpt-6.1-terra"
            assert saved["gui_agent"]["openai_key_env"] == "CPA_API_KEY"
            _, st_after = _http_json(f"{base_url}/api/status")
            assert secret_ui not in json.dumps(st_after, ensure_ascii=False)

            assert not console_errors, f"Console errors: {console_errors}"
            assert not page_errors, f"Page errors: {page_errors}"
            winmm = get_winmm_call_counts()
            assert winmm == winmm_before and sum(winmm.values()) == 0, f"Unexpected WinMM calls: {winmm}"
        finally:
            stop_evt.set()
            th.join(timeout=6.0)
            mock_srv.shutdown()
            mock_srv.server_close()

    print("    PASSED: CompanionServer v43 + /api/desktop_control/test_gui_model + Playwright Dark/Light UI verified (0 errors, 0 WinMM).")


def main() -> None:
    test_bug1_widget_filter_and_fast_path()
    test_bug2_parasite_auto_dodge()
    test_bug3_1067px_and_timeout()
    test_openai_cpa_terra_provider_and_probe()
    test_server_and_playwright_ui_dark_light()
    print("[6/6] ALL v43 (backend_version=43) VERIFICATION CHECKS PASSED!")


if __name__ == "__main__":
    main()
