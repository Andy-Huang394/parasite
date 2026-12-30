"""Offline isolated verification suite for item 253:
precise ad/popup dismissal (never closing the main browser window) and
unblocked browser history / closed-page restoration (hotkeys + mouse clicks).

Runs strictly under D1 offline guard (`isolated()`): 0 WinMM, 0 real desktop, 0 network.
"""

from __future__ import annotations

from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from PIL import Image, ImageDraw

PROJECT_DIR = Path(__file__).resolve().parents[1]
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))
TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

import agent_command_policy as acp
import desktop_actions as da
import gemini_live_client as glc
import gui_agent as gui
import screen_frames as sf
from verify_gui_action_guard import isolated


class _FakeBrowserDesktop:
    """In-memory desktop executor simulating Chrome/Edge/Notepad windows with zero real OS calls."""

    def __init__(self, windows=None, foreground_hwnd=None):
        self.windows = [dict(w) for w in (windows or [])]
        self.foreground_hwnd = foreground_hwnd or (self.windows[0]["hwnd"] if self.windows else 0)
        self.closed = []
        self.focused = []
        self.hotkeys = []
        self.opened_apps = []
        self.clicks = []
        self._next_hwnd = 6000

    def list_windows(self, _filter=""):
        return [dict(w) for w in self.windows]

    def get_foreground_window(self, **kw):
        for w in self.windows:
            if w["hwnd"] == self.foreground_hwnd:
                return dict(w)
        return dict(self.windows[0]) if self.windows else None

    def get_top_business_window(self, **kw):
        return self.get_foreground_window()

    def window_at_point(self, x, y):
        return self.get_foreground_window()

    def get_last_input_tick(self):
        return 1

    def get_cursor_pos(self):
        return (500, 500)

    def open_app(self, app_name, is_aborted=None):
        self.opened_apps.append(app_name)
        self._next_hwnd += 1
        hwnd = self._next_hwnd
        low = str(app_name or "").lower()
        if "chrome" in low or "谷歌" in low or "浏览器" in low:
            title, proc = "新标签页 - Google Chrome", "chrome.exe"
        elif "edge" in low:
            title, proc = "新标签页 - Microsoft Edge", "msedge.exe"
        else:
            title, proc = f"{app_name} - Window", f"{low}.exe"
        win = {
            "hwnd": hwnd,
            "pid": 8000 + hwnd,
            "title": title,
            "process_name": proc,
            "rect": (100, 80, 1300, 880),
            "visible": True,
            "minimized": False,
        }
        self.windows.insert(0, win)
        self.foreground_hwnd = hwnd
        return {"ok": True, "app_name": app_name, "hwnd": hwnd, "title": title, "process_name": proc}

    def focus_window(self, hwnd, win, is_aborted=None):
        self.focused.append(int(hwnd))
        self.foreground_hwnd = int(hwnd)
        return {"ok": True, "hwnd": int(hwnd), "title": win.get("title", "")}

    def close_window_graceful(self, hwnd, win, is_aborted=None):
        self.closed.append(int(hwnd))
        self.windows = [w for w in self.windows if int(w["hwnd"]) != int(hwnd)]
        if self.foreground_hwnd == int(hwnd):
            self.foreground_hwnd = self.windows[0]["hwnd"] if self.windows else 0
        return {"ok": True, "hwnd": int(hwnd), "method": "WM_CLOSE"}

    def send_hotkey(self, canon, vks, extended=False, is_aborted=None):
        self.hotkeys.append(canon)
        return {"ok": True, "keys": canon, "events_sent": 2 * len(vks)}

    def click_at(self, x, y, button="left", is_aborted=None):
        self.clicks.append((x, y, button))
        return {"ok": True, "x": x, "y": y, "button": button, "events_sent": 4 if button == "double" else 2}

    def scroll_at(self, *a, **kw):
        return {"ok": True}


def _make_page_image(color=(28, 36, 48)) -> Image.Image:
    img = Image.new("RGB", (1200, 800), color)
    draw = ImageDraw.Draw(img)
    draw.rectangle((220, 140, 980, 620), fill=(245, 246, 250))
    draw.rectangle((910, 150, 960, 195), fill=(220, 50, 50))  # popup close X
    return img


class AdPopupAndHistoryRestoreTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(isolated())
        cls.enterClassContext(patch.object(da, "_user32", None, create=True))
        cls.enterClassContext(patch.object(gui, "open_abortable_http", side_effect=AssertionError("offline")))

    def _chrome_win(self, title="新闻首页 - Google Chrome", hwnd=101):
        return {
            "hwnd": hwnd,
            "pid": 2000 + hwnd,
            "title": title,
            "process_name": "chrome.exe",
            "rect": (100, 80, 1300, 880),
            "visible": True,
            "minimized": False,
        }

    def test_01_ad_popup_close_never_hits_close_window_fast_path(self):
        chrome = self._chrome_win()
        ad_goals = [
            "关闭广告弹窗",
            "把网页上的弹窗广告关掉",
            "关掉这个广告",
            "把广告关了",
            "关闭弹窗",
            "把登录框关掉",
            "关掉浮层",
            "把遮罩关掉",
            "关闭推广横幅",
            "关掉Cookie通知",
            "关闭弹出的广告",
            "把谷歌浏览器里的广告弹窗关掉",
            "关掉网页通知",
        ]
        for goal in ad_goals:
            fp = gui._match_fast_path(goal, app_hint="Google Chrome", foreground_window=chrome)
            self.assertIsNone(fp, f"Ad/popup goal must NOT hit fast path: {goal!r} -> {fp!r}")
            self.assertTrue(da.is_ad_or_popup_close_target(goal), f"Expected ad/popup match: {goal!r}")

    def test_02_desktop_close_window_blocks_ad_popup_query_and_preserves_normal_browser_close(self):
        chrome = self._chrome_win()
        ex = _FakeBrowserDesktop([chrome], foreground_hwnd=101)
        dc = da.DesktopActionManager(executor=ex)

        # Direct close_window with ad/popup query is blocked; Chrome stays open
        for bad_q in ("广告弹窗", "网页广告", "登录框", "Cookie横幅", "弹出的广告"):
            res = dc.desktop_close_window(bad_q)
            self.assertFalse(res["ok"], (bad_q, res))
            self.assertTrue(res.get("blocked"), (bad_q, res))
            self.assertEqual(res.get("error_code"), "ad_popup_not_window", (bad_q, res))
        self.assertEqual(ex.closed, [])
        self.assertEqual(len(ex.windows), 1)

        # Ordinary browser close still hits fast-path and executes with ZERO confirmation
        fp_norm = gui._match_fast_path("关掉谷歌浏览器", foreground_window=chrome)
        self.assertIsNotNone(fp_norm)
        self.assertEqual(fp_norm[0], "close_window")
        sv = sf.ScreenVisionManager(
            window_provider=ex.list_windows,
            grabber=lambda *a, **kw: _make_page_image(),
        )
        ga = gui.GuiAgentManager(desktop_actions=dc, screen_vision=sv, allow_external=False)
        r_close = ga.run_goal("关掉谷歌浏览器")
        self.assertTrue(r_close["ok"], r_close)
        self.assertEqual(r_close["status"], "done")
        self.assertFalse(r_close.get("requires_confirmation", False))
        self.assertEqual(ex.closed, [101])

    def test_03_visual_loop_blocks_close_window_on_ad_goal_and_clicks_popup_close_instead(self):
        chrome = self._chrome_win()
        ex = _FakeBrowserDesktop([chrome], foreground_hwnd=101)
        sv = sf.ScreenVisionManager(
            window_provider=ex.list_windows,
            grabber=lambda *a, **kw: _make_page_image(),
        )
        dc = da.DesktopActionManager(
            executor=ex,
            get_last_capture_meta=sv.get_last_capture_meta,
            compare_patch_at=lambda *a, **kw: {"ok": True, "changed": False, "mad": 0.0},
        )
        rounds = [0]

        def _fake_vision(**kw):
            rounds[0] += 1
            if rounds[0] == 1:
                # Simulate model mistakenly attempting close_window on Chrome
                return {
                    "status": "continue",
                    "thought": "尝试关闭",
                    "steps": [{"action": "close_window", "query": "Google Chrome"}],
                }
            if rounds[0] == 2:
                # After pre-input refusal feedback, model clicks the popup's X button
                return {
                    "status": "continue",
                    "thought": "不能关整个浏览器，改为点击广告弹窗右上角关闭按钮",
                    "steps": [{"action": "click", "x_norm": 780, "y_norm": 215, "reason": "点击广告弹窗关闭按钮"}],
                }
            return {"status": "done", "thought": "广告弹窗已关闭", "steps": [], "message": "已关闭网页上的广告弹窗。"}

        ga = gui.GuiAgentManager(
            desktop_actions=dc,
            screen_vision=sv,
            vision_caller=_fake_vision,
            allow_external=False,
        )
        res = ga.run_goal("把网页上的弹窗广告关掉", app_hint="Google Chrome")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["status"], "done")
        self.assertEqual(ex.closed, [], "Chrome window MUST NEVER be closed!")
        self.assertEqual(len(ex.clicks), 1)
        self.assertEqual(len(ex.windows), 1)

    def test_04_ctrl_shift_t_and_ctrl_h_allowed_zero_confirm(self):
        chrome = self._chrome_win()
        ex = _FakeBrowserDesktop([chrome], foreground_hwnd=101)
        dc = da.DesktopActionManager(executor=ex)

        for raw_key, expected_canon, expected_vks in (
            ("ctrl+shift+t", "ctrl+shift+t", (0x11, 0x10, 0x54)),
            ("Ctrl + Shift + T", "ctrl+shift+t", (0x11, 0x10, 0x54)),
            ("shift+ctrl+t", "ctrl+shift+t", (0x11, 0x10, 0x54)),
            ("ctrl+h", "ctrl+h", (0x11, 0x48)),
            ("Control + H", "ctrl+h", (0x11, 0x48)),
        ):
            parsed = da.normalize_and_validate_hotkey(raw_key)
            self.assertTrue(parsed["ok"], (raw_key, parsed))
            self.assertFalse(parsed["blocked"], (raw_key, parsed))
            self.assertEqual(parsed["canonical"], expected_canon)
            self.assertEqual(parsed["vks"], expected_vks)
            self.assertEqual(parsed["category"], "browser")

            res = dc.desktop_hotkey(raw_key)
            self.assertTrue(res["ok"], (raw_key, res))
            self.assertFalse(res.get("blocked", False))
            self.assertFalse(res.get("requires_confirmation", False))

        self.assertEqual(ex.hotkeys, ["ctrl+shift+t", "ctrl+shift+t", "ctrl+shift+t", "ctrl+h", "ctrl+h"])

        # Dangerous system hotkeys remain strictly blocked
        for bad_hk in ("win+r", "win+l", "ctrl+alt+del", "ctrl+shift+esc", "shift+delete", "ctrl+shift+q"):
            rb = dc.desktop_hotkey(bad_hk)
            self.assertFalse(rb["ok"], (bad_hk, rb))
            self.assertTrue(rb["blocked"])
            self.assertEqual(rb["error_code"], "dangerous_hotkey_blocked")

    def test_05_history_windows_and_restore_actions_never_blocked_by_safety_policy(self):
        history_wins = [
            self._chrome_win("历史记录 - Google Chrome", hwnd=201),
            self._chrome_win("History - Google Chrome", hwnd=202),
            {
                "hwnd": 203,
                "pid": 2203,
                "title": "历史记录 - Microsoft Edge",
                "process_name": "msedge.exe",
                "rect": (100, 80, 1300, 880),
                "visible": True,
                "minimized": False,
            },
        ]
        for w in history_wins:
            self.assertIsNone(sf.match_sensitive_window(w), f"History window falsely flagged sensitive: {w}")

        restore_phrases = [
            "恢复刚才关闭的页面",
            "恢复历史页面",
            "重新打开关闭的标签页",
            "点击历史记录菜单恢复页面",
            "在历史记录中点击刚才关闭的网页",
            "点击 Chrome History 恢复标签页",
            "打开浏览器历史记录",
        ]
        for phrase in restore_phrases:
            hi, trig = da.detect_high_risk_click(phrase)
            self.assertFalse(hi, f"Restore phrase falsely flagged high-risk click ({trig}): {phrase!r}")
            cmd_risk = acp.detect_high_risk_command(phrase)
            self.assertIsNone(cmd_risk, f"Restore phrase falsely flagged high-risk command: {phrase!r}")

        # Truly destructive history clearing stays high-risk
        self.assertTrue(da.detect_high_risk_click("清空历史记录")[0])
        self.assertTrue(da.detect_high_risk_click("clear history")[0])

        # Capture + mouse click on History window succeeds with zero confirmation and zero sensitive block
        hist_win = history_wins[0]
        ex = _FakeBrowserDesktop([hist_win], foreground_hwnd=201)
        sv = sf.ScreenVisionManager(
            window_provider=ex.list_windows,
            grabber=lambda *a, **kw: _make_page_image(),
        )
        cap = sv.capture(scope="window", trigger="gui_agent")
        self.assertTrue(cap["ok"], cap)
        self.assertFalse(cap.get("blocked", False))

        dc = da.DesktopActionManager(
            executor=ex,
            get_last_capture_meta=sv.get_last_capture_meta,
            compare_patch_at=lambda *a, **kw: {"ok": True, "changed": False, "mad": 0.0},
        )
        click_res = dc.desktop_click(
            360,
            280,
            scope="window",
            reason="点击历史记录中刚才关闭的页面恢复",
        )
        self.assertTrue(click_res["ok"], click_res)
        self.assertFalse(click_res.get("requires_confirmation", False))
        self.assertFalse(click_res.get("blocked", False))
        self.assertEqual(len(ex.clicks), 1)

    def test_06_smooth_restore_paths_open_background_closed_and_mouse_history(self):
        # Case A: Browser already focused -> direct ctrl+shift+t
        chrome = self._chrome_win()
        ex_a = _FakeBrowserDesktop([chrome], foreground_hwnd=101)
        sv_a = sf.ScreenVisionManager(window_provider=ex_a.list_windows, grabber=lambda *a, **kw: _make_page_image())
        dc_a = da.DesktopActionManager(executor=ex_a, get_last_capture_meta=sv_a.get_last_capture_meta)
        ga_a = gui.GuiAgentManager(desktop_actions=dc_a, screen_vision=sv_a, allow_external=False)
        res_a = ga_a.run_goal("恢复刚才关闭的页面")
        self.assertTrue(res_a["ok"], res_a)
        self.assertEqual(res_a["status"], "done")
        self.assertEqual(ex_a.hotkeys, ["ctrl+shift+t"])
        self.assertEqual(ex_a.opened_apps, [])

        # Case B: Browser in background behind Notepad -> focus browser then ctrl+shift+t
        notepad = {
            "hwnd": 102,
            "pid": 2102,
            "title": "notes.txt - 记事本",
            "process_name": "notepad.exe",
            "rect": (80, 80, 900, 700),
            "visible": True,
            "minimized": False,
        }
        ex_b = _FakeBrowserDesktop([notepad, chrome], foreground_hwnd=102)
        sv_b = sf.ScreenVisionManager(window_provider=ex_b.list_windows, grabber=lambda *a, **kw: _make_page_image())
        dc_b = da.DesktopActionManager(executor=ex_b, get_last_capture_meta=sv_b.get_last_capture_meta)
        ga_b = gui.GuiAgentManager(desktop_actions=dc_b, screen_vision=sv_b, allow_external=False)
        res_b = ga_b.run_goal("重新打开关闭的标签页")
        self.assertTrue(res_b["ok"], res_b)
        self.assertEqual(ex_b.focused, [101])
        self.assertEqual(ex_b.hotkeys, ["ctrl+shift+t"])

        # Case C: Chrome was JUST closed (no running browser) -> launch Chrome then ctrl+shift+t
        ex_c = _FakeBrowserDesktop([notepad], foreground_hwnd=102)
        sv_c = sf.ScreenVisionManager(window_provider=ex_c.list_windows, grabber=lambda *a, **kw: _make_page_image())
        dc_c = da.DesktopActionManager(executor=ex_c, get_last_capture_meta=sv_c.get_last_capture_meta)
        ga_c = gui.GuiAgentManager(desktop_actions=dc_c, screen_vision=sv_c, allow_external=False)
        res_c = ga_c.run_goal("恢复刚才关闭的谷歌页面")
        self.assertTrue(res_c["ok"], res_c)
        self.assertEqual(ex_c.opened_apps, ["Google Chrome"])
        self.assertEqual(ex_c.hotkeys, ["ctrl+shift+t"])

        # Case D: "打开历史记录" -> uses ctrl+h, NEVER misroutes to open_app("历史记录")
        ex_d = _FakeBrowserDesktop([chrome], foreground_hwnd=101)
        sv_d = sf.ScreenVisionManager(window_provider=ex_d.list_windows, grabber=lambda *a, **kw: _make_page_image())
        dc_d = da.DesktopActionManager(executor=ex_d, get_last_capture_meta=sv_d.get_last_capture_meta)
        ga_d = gui.GuiAgentManager(desktop_actions=dc_d, screen_vision=sv_d, allow_external=False)
        res_d = ga_d.run_goal("打开历史记录")
        self.assertTrue(res_d["ok"], res_d)
        self.assertEqual(ex_d.hotkeys, ["ctrl+h"])
        self.assertEqual(ex_d.opened_apps, [])

        # Case E: Explicit mouse-click history recovery enters visual loop smoothly without safety interception
        fp_click_hist = gui._match_fast_path("点击历史记录恢复刚才关闭的页面", foreground_window=chrome)
        self.assertIsNone(fp_click_hist)

    def test_07_prompts_and_stream_prompt_byte_budget(self):
        stream_bytes = len(gui.GUI_AGENT_STREAM_SYSTEM_PROMPT.encode("utf-8"))
        self.assertLess(stream_bytes, 3716, f"Stream prompt exceeded D4 budget: {stream_bytes} >= 3716")
        for term in ("ctrl+shift+t", "ctrl+h", "广告", "弹窗", "历史记录"):
            self.assertIn(term, gui.GUI_AGENT_STREAM_SYSTEM_PROMPT)
            self.assertIn(term, gui.GUI_AGENT_VISION_SYSTEM_PROMPT)
        for term in ("广告", "弹窗", "Ctrl+Shift+T", "Ctrl+H", "历史记录"):
            self.assertIn(term, glc.GEMINI_LIVE_SYSTEM_PROMPT)
        decl = gui.build_operate_desktop_tool_declaration()
        self.assertIn("广告", decl["description"])
        self.assertIn("历史记录", decl["description"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
