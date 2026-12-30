"""Offline isolated verification suite for item 259:
1. Browser tab-first close policy: after searching or browsing in Chrome/Edge, generic or
   anaphoric close phrases ("关掉它", "把刚才那个关了", "关掉这个页面", "关闭页面", "关了")
   NEVER trigger whole-window `close_window` (neither via fast-path, nor visual loop, nor
   `desktop_close_window`, nor Live `quick_desktop_action`), and instead prioritize closing
   the browser tab (clicking tab X or Ctrl+W). Explicit whole-browser close/exit requests
   ("关掉整个谷歌浏览器", "退出 Chrome", "退出浏览器", "把浏览器整个关了") still close the
   entire browser window cleanly.
2. L1.5 tray-resident hidden main window wakeup: when WeChat/Weixin/QQ/WXWork/DingTalk/Feishu/
   Telegram/Discord is already running with its logged-in main window hidden in the system tray
   (`visible=False`), `desktop_open_app`, `quick_desktop_action(open_app)`, and
   `speculative_early_act` locate the hidden main window by PID (skipping tool windows, 0x0
   message windows, tray-icon helper windows, and `WeChatLoginWndForPC`), wake it via
   `ShowWindow(SW_SHOW)` + `ShowWindow(SW_RESTORE)` + `SetForegroundWindow`, return
   `source="l1_5_tray_hidden_window"`, and make ZERO process launches (`Popen`/`ShellExecute`).
   When WeChat is truly not running, L2/L3 launch still works normally.
3. Strict D4 stream system prompt (<3716 bytes) and Gemini Live setup payload (<=16KB / <=9KB tools) budgets.

Runs strictly under D1 offline guard (`isolated()`): 0 WinMM, 0 real desktop, 0 network.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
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

import desktop_actions as da
import gemini_live_client as glc
import gui_agent as gui
import screen_frames as sf
from session_action_ledger import SessionActionLedger
from speculative_early_act import SpeculativeEarlyActManager
from verify_gui_action_guard import isolated


class _FakeBrowserDesktop:
    """In-memory desktop executor simulating Chrome/Edge/Notepad with web_search tabs & zero OS calls."""

    def __init__(self, windows=None, foreground_hwnd=None):
        self.windows = [dict(w) for w in (windows or [])]
        self.foreground_hwnd = foreground_hwnd or (self.windows[0]["hwnd"] if self.windows else 0)
        self.closed = []
        self.focused = []
        self.opened_urls = []
        self.opened_apps = []
        self.clicks = []
        self.hotkeys = []
        self._next_hwnd = 7200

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

    def open_url(self, url, is_aborted=None):
        self.opened_urls.append(url)
        # Realistic browser behavior: opening a URL/search opens a new tab in the existing Chrome/Edge window!
        for w in self.windows:
            if da.is_known_browser_window(w):
                w["title"] = f"{url} - Google Chrome" if "chrome" in w["process_name"].lower() else f"{url} - Microsoft Edge"
                self.foreground_hwnd = int(w["hwnd"])
                return {
                    "ok": True,
                    "url": url,
                    "hwnd": int(w["hwnd"]),
                    "title": w["title"],
                    "process_name": w["process_name"],
                }
        self._next_hwnd += 1
        hwnd = self._next_hwnd
        win = {
            "hwnd": hwnd,
            "pid": 8000 + hwnd,
            "title": f"{url} - Google Chrome",
            "process_name": "chrome.exe",
            "rect": (100, 80, 1300, 880),
            "visible": True,
            "minimized": False,
        }
        self.windows.insert(0, win)
        self.foreground_hwnd = hwnd
        return {"ok": True, "url": url, "hwnd": hwnd, "title": win["title"], "process_name": "chrome.exe"}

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
        return {"ok": True, "x": x, "y": y, "button": button, "events_sent": 2}

    def scroll_at(self, *a, **kw):
        return {"ok": True}


class _FakeTrayUser32:
    """Offline fake Win32 user32 recording ShowWindow / BringWindowToTop / SetForegroundWindow calls."""

    def __init__(self, hidden_windows=None, *, fg_succeeds=True, show_succeeds=True):
        self.hidden_windows = [dict(w) for w in (hidden_windows or [])]
        self.allow_fg_calls = []
        self.show_calls = []
        self.bring_calls = []
        self.fg_calls = []
        self.visible_hwnds = set()
        self.foreground_hwnd = 0
        self.fg_succeeds = fg_succeeds
        self.show_succeeds = show_succeeds

    def AllowSetForegroundWindow(self, pid):
        self.allow_fg_calls.append(int(pid))
        return True

    def enum_hidden_windows_for_pids(self, pids):
        pid_set = {int(p) for p in pids}
        return [
            dict(w)
            for w in self.hidden_windows
            if int(w.get("pid") or 0) in pid_set and int(w.get("hwnd") or 0) not in self.visible_hwnds
        ]

    def ShowWindow(self, hwnd, cmd):
        hwnd_i = int(hwnd)
        self.show_calls.append((hwnd_i, int(cmd)))
        if self.show_succeeds and int(cmd) in (da._SW_SHOW, da._SW_RESTORE):
            self.visible_hwnds.add(hwnd_i)
            return True
        return False

    def BringWindowToTop(self, hwnd):
        self.bring_calls.append(int(hwnd))
        return True

    def SetForegroundWindow(self, hwnd):
        hwnd_i = int(hwnd)
        self.fg_calls.append(hwnd_i)
        if self.fg_succeeds:
            self.foreground_hwnd = hwnd_i
            return True
        return False

    def IsWindowVisible(self, hwnd):
        return int(hwnd) in self.visible_hwnds

    def GetForegroundWindow(self):
        return self.foreground_hwnd


def _make_browser_image() -> Image.Image:
    img = Image.new("RGB", (1200, 800), (248, 250, 252))
    draw = ImageDraw.Draw(img)
    draw.rectangle((0, 0, 1200, 44), fill=(225, 230, 238))
    draw.rectangle((420, 12, 444, 34), fill=(210, 60, 60))  # active tab close X
    return img


class BrowserTabFirstAndTrayWakeupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(isolated())
        cls.enterClassContext(patch.object(da, "_user32", None, create=True))
        cls.enterClassContext(patch.object(gui, "open_abortable_http", side_effect=AssertionError("offline")))
        cls.enterClassContext(patch.object(subprocess, "Popen", side_effect=AssertionError("no real Popen allowed")))
        cls.enterClassContext(patch.object(subprocess, "run", side_effect=AssertionError("no real subprocess.run allowed")))
        if hasattr(os, "startfile"):
            cls.enterClassContext(patch.object(os, "startfile", side_effect=AssertionError("no real startfile allowed")))

    def _chrome_win(self, title="呼和浩特天气 - Google 搜索 - Google Chrome", hwnd=301):
        return {
            "hwnd": hwnd,
            "pid": 4000 + hwnd,
            "title": title,
            "process_name": "chrome.exe",
            "rect": (100, 80, 1300, 880),
            "visible": True,
            "minimized": False,
        }

    def _edge_win(self, title="杭州美食 - 必应 - Microsoft Edge", hwnd=302):
        return {
            "hwnd": hwnd,
            "pid": 4000 + hwnd,
            "title": title,
            "process_name": "msedge.exe",
            "rect": (100, 80, 1300, 880),
            "visible": True,
            "minimized": False,
        }

    def _notepad_win(self, title="notes.txt - 记事本", hwnd=303):
        return {
            "hwnd": hwnd,
            "pid": 4000 + hwnd,
            "title": title,
            "process_name": "notepad.exe",
            "rect": (120, 100, 960, 720),
            "visible": True,
            "minimized": False,
        }

    # ── Part 1: Browser tab-first close policy ──

    def test_01_browser_generic_and_page_close_never_closes_whole_window(self):
        chrome = self._chrome_win()
        edge = self._edge_win()
        notepad = self._notepad_win()

        generic_browser_close_goals = [
            "关掉它",
            "把它关了",
            "把刚才那个关了",
            "关掉刚才那个",
            "把刚打开的关掉",
            "关掉这个页面",
            "关闭页面",
            "关掉当前页面",
            "关掉这个网页",
            "把刚才的页面关了",
            "关了",
            "帮我关了",
            "close it",
            "close this page",
        ]
        for goal in generic_browser_close_goals:
            self.assertTrue(
                da.should_prefer_browser_tab_close(goal, foreground_window=chrome),
                f"Expected tab-first on Chrome for {goal!r}",
            )
            self.assertTrue(
                da.should_prefer_browser_tab_close(goal, foreground_window=edge),
                f"Expected tab-first on Edge for {goal!r}",
            )
            fp = gui._match_fast_path(goal, foreground_window=chrome)
            self.assertIsNone(fp, f"Browser generic/page close must NOT hit close_window fast-path: {goal!r} -> {fp!r}")
            # Even when foreground_window is None, recent_window=chrome protects against whole-window close
            fp_rec = gui._match_fast_path(goal, foreground_window=None, recent_window=chrome)
            self.assertIsNone(fp_rec, f"Browser recent-window close must NOT hit fast-path: {goal!r} -> {fp_rec!r}")

        # End-to-end: after web_search opens a tab in Chrome, desktop_close_window & quick_desktop_action
        # MUST block generic/anaphoric/page close targets with `browser_tab_not_window` (0 closed windows!).
        ex = _FakeBrowserDesktop([chrome], foreground_hwnd=301)
        ledger = SessionActionLedger()
        dc = da.DesktopActionManager(executor=ex, session_ledger=ledger)
        r_search = dc.desktop_web_search("呼和浩特天气", engine="google")
        self.assertTrue(r_search["ok"], r_search)

        for target in ("它", "刚才那个", "把刚才那个关了", "关掉它", "这个页面", "关闭页面", "关了", "当前页面", "刚打开的"):
            r_dc = dc.desktop_close_window(target)
            self.assertFalse(r_dc["ok"], (target, r_dc))
            self.assertTrue(r_dc.get("blocked"), (target, r_dc))
            self.assertEqual(r_dc.get("error_code"), "browser_tab_not_window", (target, r_dc))
            self.assertTrue(r_dc.get("browser_tab_first"), (target, r_dc))

            r_q = dc.quick_desktop_action({"action": "close_window", "target": target})
            self.assertFalse(r_q["ok"], (target, r_q))
            self.assertTrue(r_q.get("blocked"), (target, r_q))
            self.assertEqual(r_q.get("error_code"), "browser_tab_not_window", (target, r_q))

        self.assertEqual(ex.closed, [], "Whole Chrome browser window MUST NEVER be closed!")
        self.assertEqual(len(ex.windows), 1)

        # Non-browser window (agent-opened Notepad or Calculator) with "关掉它" is NOT blocked as browser_tab_not_window!
        ex_np = _FakeBrowserDesktop([notepad], foreground_hwnd=303)
        ledger_np = SessionActionLedger()
        ledger_np.record_window_touch(303, process_name="notepad.exe", title=notepad["title"], opened_by_agent=True, action="open_app")
        dc_np = da.DesktopActionManager(executor=ex_np, session_ledger=ledger_np)
        fp_np = gui._match_fast_path("关掉它", foreground_window=notepad)
        self.assertIsNotNone(fp_np)
        self.assertEqual(fp_np[0], "close_window")
        r_np = dc_np.desktop_close_window("它")
        self.assertTrue(r_np["ok"], r_np)
        self.assertEqual(ex_np.closed, [303])

    def test_02_after_web_search_visual_loop_blocks_close_window_and_closes_tab(self):
        chrome = self._chrome_win(title="新标签页 - Google Chrome")
        ex = _FakeBrowserDesktop([chrome], foreground_hwnd=301)
        ledger = SessionActionLedger()
        sv = sf.ScreenVisionManager(window_provider=ex.list_windows, grabber=lambda *a, **kw: _make_browser_image())
        dc = da.DesktopActionManager(
            executor=ex,
            session_ledger=ledger,
            get_last_capture_meta=sv.get_last_capture_meta,
            compare_patch_at=lambda *a, **kw: {"ok": True, "changed": False, "mad": 0.0},
        )

        # Step 1: Parasite searches in Chrome (records Chrome in session_ledger)
        ga_search = gui.GuiAgentManager(desktop_actions=dc, screen_vision=sv, session_ledger=ledger, allow_external=False)
        r_ws = ga_search.run_goal("打开浏览器搜索 呼和浩特天气")
        self.assertTrue(r_ws["ok"], r_ws)
        self.assertEqual(len(ex.opened_urls), 1)

        # Step 2: User says "关掉它" / "把刚才那个关了" / "关掉这个页面" -> enters visual loop,
        # blocks mistaken `close_window`, and clicks the tab's X button instead!
        for goal in ("关掉它", "把刚才那个关了", "关掉这个页面"):
            seen_prompts = []
            rounds = [0]
            clicks_before = len(ex.clicks)

            def _fake_vision(**kw):
                rounds[0] += 1
                seen_prompts.append(str(kw.get("prompt_text") or ""))
                if rounds[0] == 1:
                    # Model mistakenly attempts whole-window close -> MUST be blocked pre-input!
                    return {
                        "status": "continue",
                        "thought": "先尝试关闭",
                        "steps": [{"action": "close_window", "query": "Google Chrome"}],
                    }
                if rounds[0] == 2:
                    # Model switches to clicking the tab X button
                    return {
                        "status": "continue",
                        "thought": "不能关整个浏览器，点击当前搜索标签页的 × 关闭按钮",
                        "steps": [{"action": "click", "x_norm": 360, "y_norm": 28, "reason": "点击搜索标签页关闭按钮×"}],
                    }
                return {"status": "done", "thought": "搜索标签页已关闭", "steps": [], "message": "已关闭刚才打开的搜索标签页。"}

            ga = gui.GuiAgentManager(
                desktop_actions=dc,
                screen_vision=sv,
                session_ledger=ledger,
                vision_caller=_fake_vision,
                allow_external=False,
            )
            res = ga.run_goal(goal)
            self.assertTrue(res["ok"], (goal, res))
            self.assertEqual(res["status"], "done")
            self.assertEqual(ex.closed, [], f"Whole browser MUST NEVER be closed for {goal!r}")
            self.assertEqual(len(ex.windows), 1)
            self.assertEqual(len(ex.clicks), clicks_before + 1, f"Expected tab X click for {goal!r}")
            self.assertIn("标签页关闭指引", seen_prompts[0])
            self.assertIn("×", seen_prompts[0])

    def test_03_explicit_whole_browser_close_and_exit_still_closes_browser_window(self):
        explicit_goals = [
            "关掉整个谷歌浏览器",
            "退出 Chrome",
            "退出浏览器",
            "把浏览器整个关了",
            "关闭整个浏览器",
            "关掉谷歌浏览器",
            "quit chrome",
            "exit browser",
        ]
        for goal in explicit_goals:
            chrome = self._chrome_win()
            self.assertTrue(da.is_explicit_whole_browser_close_request(goal), f"Expected explicit whole-browser: {goal!r}")
            self.assertFalse(da.should_prefer_browser_tab_close(goal, foreground_window=chrome), f"Must allow whole close: {goal!r}")

            fp = gui._match_fast_path(goal, foreground_window=chrome)
            self.assertIsNotNone(fp, f"Expected fast-path close_window for {goal!r}")
            self.assertEqual(fp[0], "close_window", (goal, fp))

            ex = _FakeBrowserDesktop([chrome], foreground_hwnd=301)
            sv = sf.ScreenVisionManager(window_provider=ex.list_windows, grabber=lambda *a, **kw: _make_browser_image())
            dc = da.DesktopActionManager(executor=ex, get_last_capture_meta=sv.get_last_capture_meta)
            ga = gui.GuiAgentManager(desktop_actions=dc, screen_vision=sv, allow_external=False)
            res = ga.run_goal(goal)
            self.assertTrue(res["ok"], (goal, res))
            self.assertEqual(res["status"], "done", (goal, res))
            self.assertEqual(ex.closed, [301], f"Expected whole browser closed for {goal!r}")

        # Quick desktop action also closes whole browser on explicit whole-browser target
        chrome_q = self._chrome_win()
        ex_q = _FakeBrowserDesktop([chrome_q], foreground_hwnd=301)
        dc_q = da.DesktopActionManager(executor=ex_q)
        r_q = dc_q.quick_desktop_action({"action": "close_window", "target": "退出浏览器"})
        self.assertTrue(r_q["ok"], r_q)
        self.assertEqual(ex_q.closed, [301])

    # ── Part 2: L1.5 tray-resident hidden main window wakeup ──

    def test_04_wechat_and_weixin_tray_hidden_main_window_wakeup_zero_launch(self):
        app_idx = da.AppIndex(
            ttl_s=600.0,
            provider=lambda: [
                {"name": "微信", "kind": "exe", "target": r"C:\Program Files\Tencent\WeChat\WeChat.exe", "source": "start_apps"},
                {"name": "企业微信", "kind": "exe", "target": r"C:\Program Files\WXWork\WXWork.exe", "source": "start_apps"},
            ],
        )

        # Case A: WeChat.exe running with tray-hidden WeChatMainWndForPC + noise windows (login/tool/0x0/tray-icon)
        hidden_wechat_wins = [
            {
                "hwnd": 81001,
                "pid": 4100,
                "title": "微信",
                "class_name": "WeChatLoginWndForPC",
                "process_name": "WeChat.exe",
                "rect": (300, 200, 620, 640),
                "visible": False,
                "minimized": False,
                "ex_style": 0,
                "is_tool_window": False,
            },
            {
                "hwnd": 81002,
                "pid": 4100,
                "title": "WeChat Tray",
                "class_name": "Qt51514WxTrayIconMessageWindowClass",
                "process_name": "WeChat.exe",
                "rect": (0, 0, 0, 0),
                "visible": False,
                "minimized": False,
                "ex_style": 0,
                "is_tool_window": False,
            },
            {
                "hwnd": 81003,
                "pid": 4100,
                "title": "微信浮窗",
                "class_name": "WeChatFloatWnd",
                "process_name": "WeChat.exe",
                "rect": (10, 10, 400, 300),
                "visible": False,
                "minimized": False,
                "ex_style": da.WS_EX_TOOLWINDOW_FLAG,
                "is_tool_window": True,
            },
            {
                "hwnd": 81004,
                "pid": 4100,
                "title": "微信",
                "class_name": "WeChatMainWndForPC",
                "process_name": "WeChat.exe",
                "rect": (160, 90, 1160, 790),
                "visible": False,
                "minimized": False,
                "ex_style": 0,
                "is_tool_window": False,
            },
        ]
        launched = []
        fake_u32 = _FakeTrayUser32(hidden_wechat_wins)
        ex = da.Win32DesktopExecutor(
            app_index=app_idx,
            window_lister=lambda _ft: [],  # L1 visible list has NO WeChat window!
            process_provider=lambda: [
                {"pid": 4100, "process_name": "WeChat.exe", "exe_path": r"C:\Program Files\Tencent\WeChat\WeChat.exe"},
            ],
            user32_api=fake_u32,
            launcher_fn=lambda kind, tgt: (launched.append((kind, tgt)) or {"ok": True, "pid": 99999}),
        )
        dc = da.DesktopActionManager(executor=ex)

        res = dc.desktop_open_app("微信")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["source"], "l1_5_tray_hidden_window")
        self.assertTrue(res["activated_from_tray"])
        self.assertTrue(res["activated_existing_window"])
        self.assertEqual(res["hwnd"], 81004, "Must wake WeChatMainWndForPC, NEVER WeChatLoginWndForPC!")
        self.assertEqual(res["class_name"], "WeChatMainWndForPC")
        self.assertEqual(res["existing_pid"], 4100)
        self.assertEqual(launched, [], "MUST NOT launch a new process (0 Popen/ShellExecute calls)!")
        self.assertIn((81004, da._SW_SHOW), fake_u32.show_calls)
        self.assertIn((81004, da._SW_RESTORE), fake_u32.show_calls)
        self.assertEqual(fake_u32.fg_calls, [81004])
        self.assertNotIn(81001, [h for h, _ in fake_u32.show_calls], "Must NEVER wake WeChatLoginWndForPC")

        # Case B: Weixin.exe 4.x (Qt51514QWindowIcon) hidden in tray
        hidden_weixin4_wins = [
            {
                "hwnd": 82001,
                "pid": 4200,
                "title": "微信登录",
                "class_name": "WeChatLoginWndForPC",
                "process_name": "Weixin.exe",
                "rect": (300, 200, 620, 640),
                "visible": False,
            },
            {
                "hwnd": 82002,
                "pid": 4200,
                "title": "",
                "class_name": "Qt51514TrayIconMessageWindow",
                "process_name": "Weixin.exe",
                "rect": (0, 0, 0, 0),
                "visible": False,
            },
            {
                "hwnd": 82003,
                "pid": 4200,
                "title": "微信",
                "class_name": "Qt51514QWindowIcon",
                "process_name": "Weixin.exe",
                "rect": (140, 80, 1140, 780),
                "visible": False,
            },
        ]
        launched_4 = []
        fake_u32_4 = _FakeTrayUser32(hidden_weixin4_wins)
        ex_4 = da.Win32DesktopExecutor(
            app_index=app_idx,
            window_lister=lambda _ft: [],
            process_provider=lambda: [
                {"pid": 4200, "process_name": "Weixin.exe", "exe_path": r"C:\Program Files\Tencent\Weixin\Weixin.exe"},
            ],
            user32_api=fake_u32_4,
            launcher_fn=lambda kind, tgt: (launched_4.append((kind, tgt)) or {"ok": True, "pid": 99998}),
        )
        dc_4 = da.DesktopActionManager(executor=ex_4)
        res_4 = dc_4.desktop_open_app("打开微信")
        self.assertTrue(res_4["ok"], res_4)
        self.assertEqual(res_4["source"], "l1_5_tray_hidden_window")
        self.assertEqual(res_4["hwnd"], 82003)
        self.assertEqual(launched_4, [])
        self.assertIn((82003, da._SW_SHOW), fake_u32_4.show_calls)
        self.assertEqual(fake_u32_4.fg_calls, [82003])

    def test_05_login_only_tray_process_never_spawns_duplicate_and_other_tray_apps_wake(self):
        app_idx = da.AppIndex(
            ttl_s=600.0,
            provider=lambda: [
                {"name": "微信", "kind": "exe", "target": r"C:\Program Files\Tencent\WeChat\WeChat.exe", "source": "start_apps"},
                {"name": "企业微信", "kind": "exe", "target": r"C:\Program Files\WXWork\WXWork.exe", "source": "start_apps"},
                {"name": "钉钉", "kind": "exe", "target": r"C:\Program Files\DingDing\DingTalk.exe", "source": "start_apps"},
            ],
        )

        # Case A: WeChat running, ONLY WeChatLoginWndForPC + 0x0 msg window -> NEVER wake login wnd & NEVER spawn duplicate!
        launched_login = []
        fake_u32_login = _FakeTrayUser32(
            [
                {
                    "hwnd": 83001,
                    "pid": 4300,
                    "title": "微信",
                    "class_name": "WeChatLoginWndForPC",
                    "process_name": "WeChat.exe",
                    "rect": (300, 200, 620, 640),
                    "visible": False,
                },
                {
                    "hwnd": 83002,
                    "pid": 4300,
                    "title": "",
                    "class_name": "MsgHelperWnd",
                    "process_name": "WeChat.exe",
                    "rect": (0, 0, 0, 0),
                    "visible": False,
                },
            ]
        )
        ex_login = da.Win32DesktopExecutor(
            app_index=app_idx,
            window_lister=lambda _ft: [],
            process_provider=lambda: [
                {"pid": 4300, "process_name": "WeChat.exe", "exe_path": r"C:\Program Files\Tencent\WeChat\WeChat.exe"},
            ],
            user32_api=fake_u32_login,
            launcher_fn=lambda kind, tgt: (launched_login.append((kind, tgt)) or {"ok": True, "pid": 99997}),
        )
        dc_login = da.DesktopActionManager(executor=ex_login)
        r_login = dc_login.desktop_open_app("微信")
        self.assertFalse(r_login["ok"], r_login)
        self.assertEqual(r_login["source"], "l1_5_tray_hidden_window")
        self.assertTrue(r_login.get("avoided_duplicate_launch"))
        self.assertTrue(r_login.get("login_only_detected"))
        self.assertEqual(launched_login, [], "Must NOT spawn duplicate login process!")
        self.assertEqual(fake_u32_login.show_calls, [], "Must NOT wake WeChatLoginWndForPC!")

        # Case B: Other tray-resident apps (WXWork / QQ / DingTalk / Feishu / Telegram / Discord)
        for query, proc, cls_name, title, pid, hwnd in (
            ("企业微信", "WXWork.exe", "WeWorkWindow", "企业微信", 4401, 84001),
            ("QQ", "QQ.exe", "TXGuiFoundation", "QQ", 4402, 84002),
            ("钉钉", "DingTalk.exe", "StandardFrame_DingTalk", "钉钉", 4403, 84003),
            ("飞书", "Feishu.exe", "Chrome_WidgetWin_1", "飞书", 4404, 84004),
            ("Telegram", "Telegram.exe", "Qt51515QWindowIcon", "Telegram", 4405, 84005),
            ("Discord", "Discord.exe", "Chrome_WidgetWin_1", "Discord", 4406, 84006),
        ):
            launched_o = []
            u32_o = _FakeTrayUser32(
                [
                    {
                        "hwnd": hwnd,
                        "pid": pid,
                        "title": title,
                        "class_name": cls_name,
                        "process_name": proc,
                        "rect": (100, 100, 1100, 800),
                        "visible": False,
                    }
                ]
            )
            ex_o = da.Win32DesktopExecutor(
                app_index=app_idx,
                window_lister=lambda _ft: [],
                process_provider=lambda p=pid, pr=proc: [{"pid": p, "process_name": pr, "exe_path": rf"C:\Apps\{pr}"}],
                user32_api=u32_o,
                launcher_fn=lambda kind, tgt, lo=launched_o: (lo.append((kind, tgt)) or {"ok": True}),
            )
            dc_o = da.DesktopActionManager(executor=ex_o)
            ro = dc_o.desktop_open_app(query)
            self.assertTrue(ro["ok"], (query, ro))
            self.assertEqual(ro["source"], "l1_5_tray_hidden_window", (query, ro))
            self.assertEqual(ro["hwnd"], hwnd, (query, ro))
            self.assertEqual(launched_o, [], f"Zero process launches allowed for tray-hidden {query}")

    def test_06_quick_desktop_action_and_speculative_early_act_reuse_tray_wakeup_and_cold_launch_works(self):
        app_idx = da.AppIndex(
            ttl_s=600.0,
            provider=lambda: [
                {"name": "微信", "kind": "exe", "target": r"C:\Program Files\Tencent\WeChat\WeChat.exe", "source": "start_apps"},
            ],
        )

        # 1) Live quick_desktop_action(open_app) + SpeculativeEarlyActEngine reuse L1.5 with 0 process launches
        launched_q = []
        fake_u32_q = _FakeTrayUser32(
            [
                {
                    "hwnd": 85001,
                    "pid": 4500,
                    "title": "微信",
                    "class_name": "WeChatMainWndForPC",
                    "process_name": "WeChat.exe",
                    "rect": (120, 80, 1080, 760),
                    "visible": False,
                }
            ]
        )
        ex_q = da.Win32DesktopExecutor(
            app_index=app_idx,
            window_lister=lambda _ft: [],
            process_provider=lambda: [
                {"pid": 4500, "process_name": "WeChat.exe", "exe_path": r"C:\Program Files\Tencent\WeChat\WeChat.exe"},
            ],
            user32_api=fake_u32_q,
            launcher_fn=lambda kind, tgt: (launched_q.append((kind, tgt)) or {"ok": True, "pid": 99991}),
        )
        ex_q.get_cursor_pos = lambda: (500, 500)
        ex_q.get_last_input_tick = lambda: 1
        ex_q.get_foreground_window = lambda: None
        ex_q.is_user_input_active = lambda **kw: (False, "")
        dc_q = da.DesktopActionManager(executor=ex_q)

        rq = dc_q.quick_desktop_action({"action": "open_app", "target": "微信"})
        self.assertTrue(rq["ok"], rq)
        self.assertTrue(rq["fast_track"])
        self.assertEqual(rq["source"], "l1_5_tray_hidden_window")
        self.assertEqual(rq["hwnd"], 85001)
        self.assertEqual(launched_q, [])

        # Reset visibility to simulate fresh tray-hidden state for SpeculativeEarlyActEngine
        fake_u32_q.visible_hwnds.clear()
        fake_u32_q.show_calls.clear()
        fake_u32_q.fg_calls.clear()
        spec = SpeculativeEarlyActManager(
            desktop_actions=dc_q,
            config_path=None,
            is_gemini_live_active=lambda: True,
            sync_exec=True,
        )
        spec.feed_chunk("打开微信帮我看看最新消息", finished=False)
        spec.wait_if_in_flight(timeout_s=2.0)
        snap = spec.snapshot()
        self.assertGreaterEqual(snap["speculative_hits"], 1, snap)
        last_act = snap["last_speculative_action"]
        self.assertIsNotNone(last_act)
        self.assertEqual(last_act["action_type"], "open_app")
        self.assertEqual(last_act["source"], "l1_5_tray_hidden_window")
        self.assertEqual(launched_q, [], "SpeculativeEarlyAct must NOT launch a second WeChat process!")
        self.assertIn((85001, da._SW_SHOW), fake_u32_q.show_calls)

        # 2) When WeChat is truly NOT running -> falls through L1 & L1.5 to L2 AppIndex launch cleanly!
        launched_cold = []
        ex_cold = da.Win32DesktopExecutor(
            app_index=app_idx,
            window_lister=lambda _ft: [],
            process_provider=lambda: [],  # NOT running
            user32_api=_FakeTrayUser32([]),
            launcher_fn=lambda kind, tgt: (launched_cold.append((kind, tgt)) or {"ok": True, "pid": 77777}),
        )
        dc_cold = da.DesktopActionManager(executor=ex_cold)
        r_cold = dc_cold.desktop_open_app("微信")
        self.assertTrue(r_cold["ok"], r_cold)
        self.assertTrue(r_cold["source"].startswith("l2_app_index:"), r_cold)
        self.assertEqual(launched_cold, [("exe", r"C:\Program Files\Tencent\WeChat\WeChat.exe")])

    # ── Part 3: Prompt & Live setup payload budgets ──

    def test_07_stream_prompt_and_live_setup_payload_budgets_strictly_preserved(self):
        stream_bytes = len(gui.GUI_AGENT_STREAM_SYSTEM_PROMPT.encode("utf-8"))
        self.assertLess(stream_bytes, 3716, f"GUI_AGENT_STREAM_SYSTEM_PROMPT exceeded 3716B budget: {stream_bytes}B")

        client = glc.GeminiLiveClient(glc.GeminiLiveConfig(), allow_external=False)
        setup_payload = client.build_setup_payload()
        setup_bytes = len(json.dumps(setup_payload, ensure_ascii=False).encode("utf-8"))
        tools = setup_payload["setup"]["tools"][0]["functionDeclarations"]
        tools_bytes = len(json.dumps(tools, ensure_ascii=False).encode("utf-8"))
        self.assertLessEqual(setup_bytes, 16384, f"Live setup payload exceeded 16KB budget: {setup_bytes}B")
        self.assertLessEqual(tools_bytes, 9000, f"Live tool declarations exceeded 9KB budget: {tools_bytes}B")

        # Verify browser tab-first guidance is present across all prompt/declaration layers
        self.assertIn("关掉它", gui.GUI_AGENT_STREAM_SYSTEM_PROMPT)
        self.assertIn("关掉它", gui.GUI_AGENT_VISION_SYSTEM_PROMPT)
        self.assertIn("关掉它", glc.GEMINI_LIVE_SYSTEM_PROMPT)
        self.assertIn("退出浏览器", glc.GEMINI_LIVE_SYSTEM_PROMPT)
        q_decl = da.build_quick_desktop_action_tool_declaration()
        self.assertIn("关掉它", q_decl["description"])
        op_decl = gui.build_operate_desktop_tool_declaration()
        self.assertIn("关掉它", op_decl["description"])

    # ── Part 4: Item 260 — WeChat 4.x (Weixin.exe) strict noise filtering & 3-tier verified wakeup ──

    def _real_weixin4_hidden_snapshot(self):
        """Exact real-machine Weixin.exe 4.x hidden window snapshot (PID 10540 + noise/message windows)."""
        return [
            {
                "hwnd": 67726,
                "pid": 10540,
                "title": "WxTrayIconMessageWindow",
                "class_name": "Qt51514WxTrayIconMessageWindowClass",
                "process_name": "Weixin.exe",
                "rect": (101, 101, 1381, 766),  # Huge fake tray message window!
                "visible": False,
                "minimized": False,
            },
            {
                "hwnd": 67727,
                "pid": 10540,
                "title": "DisplayICC_SystemMessageWindow",
                "class_name": "DisplayICC_SystemMessageWindow",
                "process_name": "Weixin.exe",
                "rect": (0, 0, 800, 600),
                "visible": False,
            },
            {
                "hwnd": 67728,
                "pid": 10540,
                "title": "Chrome_SystemMessageWindow",
                "class_name": "Chrome_SystemMessageWindow",
                "process_name": "Weixin.exe",
                "rect": (0, 0, 800, 600),
                "visible": False,
            },
            {
                "hwnd": 67729,
                "pid": 10540,
                "title": "Base_PowerMessageWindow",
                "class_name": "Base_PowerMessageWindow",
                "process_name": "Weixin.exe",
                "rect": (0, 0, 800, 600),
                "visible": False,
            },
            {
                "hwnd": 67730,
                "pid": 10540,
                "title": "libusb-1.0-windows-hotplug",
                "class_name": "libusb-1.0-windows-hotplug",
                "process_name": "Weixin.exe",
                "rect": (10, 10, 500, 400),
                "visible": False,
            },
            {
                "hwnd": 67731,
                "pid": 10540,
                "title": "Default IME",
                "class_name": "IME",
                "process_name": "Weixin.exe",
                "rect": (0, 0, 300, 200),
                "visible": False,
            },
            {
                "hwnd": 67732,
                "pid": 10540,
                "title": "MSCTFIME UI",
                "class_name": "MSCTFIME UI",
                "process_name": "Weixin.exe",
                "rect": (0, 0, 300, 200),
                "visible": False,
            },
            {
                "hwnd": 67733,
                "pid": 10540,
                "title": "微信",
                "class_name": "WeChatLoginWndForPC",
                "process_name": "Weixin.exe",
                "rect": (200, 200, 600, 640),
                "visible": False,
            },
            {
                "hwnd": 67734,
                "pid": 10540,
                "title": "微信",
                "class_name": "Qt51514QWindowIcon",
                "process_name": "Weixin.exe",
                "rect": (-7, -7, 1714, 920),  # Real maximized Weixin 4.x main window!
                "visible": False,
                "minimized": False,
            },
        ]

    def test_08_weixin4_strict_noise_filter_never_picks_huge_tray_message_window(self):
        wins = self._real_weixin4_hidden_snapshot()
        # Every single fake/message/hotplug/IME/login window MUST be hard-excluded (-1)
        for w in wins:
            sc = da.score_tray_hidden_main_window(w, query="微信", process_name="Weixin.exe")
            if w["hwnd"] == 67734:
                self.assertGreaterEqual(sc, 400, f"Real Qt51514QWindowIcon main window should score high: {sc}")
            else:
                self.assertEqual(sc, -1, f"Fake/noise window MUST be hard-excluded (-1): {w} -> {sc}")

        # Tier 1 ShowWindow makes real main window (67734) visible -> succeeds immediately, 0 Tier 2/3, 0 launches!
        app_idx = da.AppIndex(
            ttl_s=600.0,
            provider=lambda: [{"name": "微信", "kind": "exe", "target": r"C:\应用软件\Weixin\Weixin.exe", "source": "start_apps"}],
        )
        fake_u32 = _FakeTrayUser32(wins, show_succeeds=True, fg_succeeds=True)
        tray_calls = []
        hotkey_calls = []
        launched = []
        ex = da.Win32DesktopExecutor(
            app_index=app_idx,
            window_lister=lambda _ft: [],
            process_provider=lambda: [
                {"pid": 10540, "process_name": "Weixin.exe", "exe_path": r"C:\应用软件\Weixin\Weixin.exe"},
                {"pid": 10541, "process_name": "Weixin.exe", "exe_path": r"C:\应用软件\Weixin\Weixin.exe"},
            ],
            user32_api=fake_u32,
            tray_icon_waker=lambda names, _ab: (tray_calls.append(list(names)) or {"ok": True}),
            tray_hotkey_sender=lambda canon, vks, _ab: (hotkey_calls.append((canon, tuple(vks))) or {"ok": True}),
            launcher_fn=lambda kind, tgt: (launched.append((kind, tgt)) or {"ok": True}),
        )
        dc = da.DesktopActionManager(executor=ex)
        res = dc.desktop_open_app("微信")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["source"], "l1_5_tray_hidden_window")
        self.assertEqual(res["wakeup_method"], "win32_show")
        self.assertTrue(res["verified_visible"])
        self.assertEqual(res["hwnd"], 67734, "MUST select real Qt51514QWindowIcon (67734), NEVER WxTrayIconMessageWindow (67726)!")
        self.assertEqual(res["class_name"], "Qt51514QWindowIcon")
        self.assertNotIn(67726, [h for h, _ in fake_u32.show_calls], "MUST NEVER call ShowWindow on WxTrayIconMessageWindow!")
        self.assertIn((67734, da._SW_SHOW), fake_u32.show_calls)
        self.assertIn((67734, da._SW_RESTORE), fake_u32.show_calls)
        self.assertEqual(tray_calls, [], "Tier 2 must NOT run when Tier 1 verified visible")
        self.assertEqual(hotkey_calls, [], "Tier 3 ctrl+alt+w must NOT run when Tier 1 verified visible (would toggle hidden!)")
        self.assertEqual(launched, [], "Zero process launches allowed")

    def test_09_weixin4_showwindow_refused_falls_back_to_tray_uia_then_ctrl_alt_w_with_visibility_verify(self):
        app_idx = da.AppIndex(
            ttl_s=600.0,
            provider=lambda: [{"name": "微信", "kind": "exe", "target": r"C:\应用软件\Weixin\Weixin.exe", "source": "start_apps"}],
        )
        procs = [
            {"pid": 10540, "process_name": "Weixin.exe", "exe_path": r"C:\应用软件\Weixin\Weixin.exe"},
        ]

        # Sub-case A: ShowWindow & SetForegroundWindow return fg_ok=True, BUT IsWindowVisible stays False (Qt5 WeChat 4.x!).
        # Tier 2 (tray icon UIA) makes hwnd 67734 visible -> verified success, Tier 3 NOT called, 0 launches!
        fake_u32_t2 = _FakeTrayUser32(self._real_weixin4_hidden_snapshot(), show_succeeds=False, fg_succeeds=True)
        tray_calls_a = []
        hotkey_calls_a = []
        launched_a = []

        def _tray_waker_succeeds(names, _ab):
            tray_calls_a.append(list(names))
            fake_u32_t2.visible_hwnds.add(67734)
            return {"ok": True, "area": "tray_notify", "button_name": "微信"}

        ex_a = da.Win32DesktopExecutor(
            app_index=app_idx,
            window_lister=lambda _ft: [],
            process_provider=lambda: procs,
            user32_api=fake_u32_t2,
            tray_icon_waker=_tray_waker_succeeds,
            tray_hotkey_sender=lambda canon, vks, _ab: (hotkey_calls_a.append((canon, tuple(vks))) or {"ok": True}),
            launcher_fn=lambda kind, tgt: (launched_a.append((kind, tgt)) or {"ok": True}),
        )
        dc_a = da.DesktopActionManager(executor=ex_a)
        res_a = dc_a.desktop_open_app("微信")
        self.assertTrue(res_a["ok"], res_a)
        self.assertEqual(res_a["source"], "l1_5_tray_hidden_window")
        self.assertEqual(res_a["wakeup_method"], "tray_icon_uia")
        self.assertEqual(res_a["wakeup_attempts"], ["win32_show", "tray_icon_uia"])
        self.assertTrue(res_a["verified_visible"])
        self.assertEqual(res_a["hwnd"], 67734)
        self.assertEqual(len(tray_calls_a), 1)
        self.assertIn("微信", tray_calls_a[0])
        self.assertIn("WeChat", tray_calls_a[0])
        self.assertEqual(hotkey_calls_a, [], "Tier 3 ctrl+alt+w must NOT run once Tier 2 verified visible!")
        self.assertEqual(launched_a, [], "Zero process launches allowed")

        # Sub-case B: Tier 1 fails (IsWindowVisible=False) AND Tier 2 fails (stays False) ->
        # Tier 3 sends WeChat hotkey `ctrl+alt+w` -> makes hwnd 67734 visible -> verified success, 0 launches!
        fake_u32_t3 = _FakeTrayUser32(self._real_weixin4_hidden_snapshot(), show_succeeds=False, fg_succeeds=True)
        tray_calls_b = []
        hotkey_calls_b = []
        launched_b = []

        def _hotkey_waker_succeeds(canon, vks, _ab):
            hotkey_calls_b.append((canon, tuple(vks)))
            fake_u32_t3.visible_hwnds.add(67734)
            return {"ok": True, "keys": canon}

        ex_b = da.Win32DesktopExecutor(
            app_index=app_idx,
            window_lister=lambda _ft: [],
            process_provider=lambda: procs,
            user32_api=fake_u32_t3,
            tray_icon_waker=lambda names, _ab: (tray_calls_b.append(list(names)) or {"ok": False, "reason": "not_found"}),
            tray_hotkey_sender=_hotkey_waker_succeeds,
            launcher_fn=lambda kind, tgt: (launched_b.append((kind, tgt)) or {"ok": True}),
        )
        dc_b = da.DesktopActionManager(executor=ex_b)
        res_b = dc_b.desktop_open_app("打开微信")
        self.assertTrue(res_b["ok"], res_b)
        self.assertEqual(res_b["source"], "l1_5_tray_hidden_window")
        self.assertEqual(res_b["wakeup_method"], "wechat_hotkey")
        self.assertEqual(res_b["wakeup_attempts"], ["win32_show", "tray_icon_uia", "wechat_hotkey"])
        self.assertTrue(res_b["verified_visible"])
        self.assertEqual(res_b["hwnd"], 67734)
        self.assertEqual(len(tray_calls_b), 1)
        self.assertEqual(hotkey_calls_b, [("ctrl+alt+w", (0x11, 0x12, 0x57))])
        self.assertEqual(launched_b, [], "Zero process launches allowed")

    def test_10_all_three_tiers_unverified_returns_explicit_failure_never_lies_never_relaunches(self):
        app_idx = da.AppIndex(
            ttl_s=600.0,
            provider=lambda: [
                {"name": "微信", "kind": "exe", "target": r"C:\应用软件\Weixin\Weixin.exe", "source": "start_apps"},
                {"name": "QQ", "kind": "exe", "target": r"C:\Apps\QQ.exe", "source": "start_apps"},
            ],
        )

        # Case A: Weixin.exe running, all 3 tiers fail to make 67734 visible (even though fg_succeeds=True!)
        fake_u32_fail = _FakeTrayUser32(self._real_weixin4_hidden_snapshot(), show_succeeds=False, fg_succeeds=True)
        tray_calls = []
        hotkey_calls = []
        launched = []
        ex_fail = da.Win32DesktopExecutor(
            app_index=app_idx,
            window_lister=lambda _ft: [],
            process_provider=lambda: [
                {"pid": 10540, "process_name": "Weixin.exe", "exe_path": r"C:\应用软件\Weixin\Weixin.exe"},
            ],
            user32_api=fake_u32_fail,
            tray_icon_waker=lambda names, _ab: (tray_calls.append(list(names)) or {"ok": False, "reason": "not_found"}),
            tray_hotkey_sender=lambda canon, vks, _ab: (hotkey_calls.append((canon, tuple(vks))) or {"ok": True}),
            launcher_fn=lambda kind, tgt: (launched.append((kind, tgt)) or {"ok": True, "pid": 88888}),
        )
        dc_fail = da.DesktopActionManager(executor=ex_fail)
        res = dc_fail.desktop_open_app("微信")
        self.assertFalse(res["ok"], "MUST NEVER lie ok=True when IsWindowVisible remains False!")
        self.assertEqual(res["error_code"], "tray_wakeup_unverified")
        self.assertEqual(res["source"], "l1_5_tray_hidden_window")
        self.assertFalse(res.get("verified_visible"))
        self.assertFalse(res.get("activated_from_tray"))
        self.assertTrue(res.get("avoided_duplicate_launch"))
        self.assertEqual(res.get("wakeup_attempts"), ["win32_show", "tray_icon_uia", "wechat_hotkey"])
        self.assertIn("托盘", res.get("error", ""))
        self.assertEqual(len(tray_calls), 1)
        self.assertEqual(hotkey_calls, [("ctrl+alt+w", (0x11, 0x12, 0x57))])
        self.assertEqual(launched, [], "MUST NEVER relaunch Weixin.exe to pop up a new login window!")

        # Case B: Non-WeChat tray app (QQ.exe) fails Tier 1 & Tier 2 -> NEVER sends WeChat `ctrl+alt+w`, 0 launches!
        fake_u32_qq = _FakeTrayUser32(
            [
                {
                    "hwnd": 89001,
                    "pid": 5500,
                    "title": "QQ",
                    "class_name": "TXGuiFoundation",
                    "process_name": "QQ.exe",
                    "rect": (100, 100, 1000, 760),
                    "visible": False,
                }
            ],
            show_succeeds=False,
            fg_succeeds=True,
        )
        qq_hotkeys = []
        qq_launched = []
        ex_qq = da.Win32DesktopExecutor(
            app_index=app_idx,
            window_lister=lambda _ft: [],
            process_provider=lambda: [{"pid": 5500, "process_name": "QQ.exe", "exe_path": r"C:\Apps\QQ.exe"}],
            user32_api=fake_u32_qq,
            tray_icon_waker=lambda names, _ab: {"ok": False, "reason": "not_found"},
            tray_hotkey_sender=lambda canon, vks, _ab: (qq_hotkeys.append(canon) or {"ok": True}),
            launcher_fn=lambda kind, tgt: (qq_launched.append((kind, tgt)) or {"ok": True}),
        )
        dc_qq = da.DesktopActionManager(executor=ex_qq)
        r_qq = dc_qq.desktop_open_app("QQ")
        self.assertFalse(r_qq["ok"], r_qq)
        self.assertEqual(r_qq["error_code"], "tray_wakeup_unverified")
        self.assertEqual(qq_hotkeys, [], "ctrl+alt+w MUST ONLY be sent for WeChat/Weixin, NEVER QQ!")
        self.assertEqual(qq_launched, [], "Zero relaunches for running tray-resident QQ!")

        # Case C: Offline safety — when no Tier 2/3 hooks are injected in mocked mode, NEVER runs subprocess/SendInput
        fake_u32_off = _FakeTrayUser32(self._real_weixin4_hidden_snapshot(), show_succeeds=False, fg_succeeds=True)
        off_launched = []
        ex_off = da.Win32DesktopExecutor(
            app_index=app_idx,
            window_lister=lambda _ft: [],
            process_provider=lambda: [
                {"pid": 10540, "process_name": "Weixin.exe", "exe_path": r"C:\应用软件\Weixin\Weixin.exe"},
            ],
            user32_api=fake_u32_off,
            launcher_fn=lambda kind, tgt: (off_launched.append((kind, tgt)) or {"ok": True}),
        )
        dc_off = da.DesktopActionManager(executor=ex_off)
        r_off = dc_off.desktop_open_app("微信")
        self.assertFalse(r_off["ok"], r_off)
        self.assertEqual(r_off["error_code"], "tray_wakeup_unverified")
        self.assertEqual(r_off["wakeup_attempts"], ["win32_show"])
        self.assertEqual(off_launched, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
