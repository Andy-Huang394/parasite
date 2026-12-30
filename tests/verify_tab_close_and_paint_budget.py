"""Offline isolated verification suite for item 254:
1. Browser tab closing via mouse click on tab X button(s), supporting multi-tab cleanup and
   strictly never triggering whole-window `close_window`.
2. Relaxed step / batch / round / timeout budgets for low-risk Paint / drawing creative tasks
   (e.g. drawing a tiger in Windows Paint), with multi-drag batching in a single round while
   preserving all default limits and safety guardrails (emergency stop, human takeover, high-risk confirmation).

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

import desktop_actions as da
import gemini_live_client as glc
import gui_agent as gui
import screen_frames as sf
from verify_gui_action_guard import isolated


class _FakeDesktop:
    """In-memory desktop executor supporting Chrome, Paint, Notepad, clicks and drags with 0 OS calls."""

    def __init__(self, windows=None, foreground_hwnd=None):
        self.windows = [dict(w) for w in (windows or [])]
        self.foreground_hwnd = foreground_hwnd or (self.windows[0]["hwnd"] if self.windows else 0)
        self.closed = []
        self.focused = []
        self.opened_apps = []
        self.clicks = []
        self.drags = []
        self.hotkeys = []
        self._next_hwnd = 7000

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
        if "画图" in low or "paint" in low or "mspaint" in low:
            title, proc = "无标题 - 画图", "mspaint.exe"
        elif "chrome" in low or "谷歌" in low:
            title, proc = "新标签页 - Google Chrome", "chrome.exe"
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

    def drag_to(self, x1, y1, x2, y2, duration_ms=220, is_aborted=None):
        if callable(is_aborted) and is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped"}
        self.drags.append((x1, y1, x2, y2))
        return {"ok": True, "x1": x1, "y1": y1, "x2": x2, "y2": y2, "duration_ms": duration_ms}

    def scroll_at(self, *a, **kw):
        return {"ok": True}


def _make_canvas_image(color=(250, 250, 250)) -> Image.Image:
    img = Image.new("RGB", (1200, 800), color)
    draw = ImageDraw.Draw(img)
    draw.rectangle((0, 0, 1200, 48), fill=(230, 234, 240))
    return img


class TabCloseAndPaintBudgetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(isolated())
        cls.enterClassContext(patch.object(da, "_user32", None, create=True))
        cls.enterClassContext(patch.object(gui, "open_abortable_http", side_effect=AssertionError("offline")))

    def _chrome_win(self, title="多个标签页 - Google Chrome", hwnd=201):
        return {
            "hwnd": hwnd,
            "pid": 3000 + hwnd,
            "title": title,
            "process_name": "chrome.exe",
            "rect": (100, 80, 1300, 880),
            "visible": True,
            "minimized": False,
        }

    def _paint_win(self, title="无标题 - 画图", hwnd=301):
        return {
            "hwnd": hwnd,
            "pid": 4000 + hwnd,
            "title": title,
            "process_name": "mspaint.exe",
            "rect": (100, 80, 1300, 880),
            "visible": True,
            "minimized": False,
        }

    def _notepad_win(self, title="notes.txt - 记事本", hwnd=401):
        return {
            "hwnd": hwnd,
            "pid": 5000 + hwnd,
            "title": title,
            "process_name": "notepad.exe",
            "rect": (100, 80, 1300, 880),
            "visible": True,
            "minimized": False,
        }

    def test_01_tab_close_never_hits_close_window_fast_path_or_desktop_close_window(self):
        chrome = self._chrome_win()
        tab_close_goals = [
            "把标签页关了",
            "关掉上面的标签页",
            "把谷歌浏览器上面的标签页关了",
            "关掉多余的标签页",
            "把这几个标签页关掉",
            "关闭网页标签",
            "把上面的标签关了",
            "关掉当前标签页",
            "把刚才新建的标签页关了",
            "close extra tabs",
            "close this tab",
        ]
        for goal in tab_close_goals:
            self.assertTrue(da.is_browser_tab_close_target(goal), f"Expected tab close match: {goal!r}")
            fp = gui._match_fast_path(goal, app_hint="Google Chrome", foreground_window=chrome)
            self.assertIsNone(fp, f"Tab close goal must NOT hit fast path: {goal!r} -> {fp!r}")

        # Non-tab-close commands must NOT be misclassified
        for non_tab in (
            "关掉谷歌浏览器",
            "关闭 Chrome",
            "把浏览器窗口关掉",
            "关闭记事本",
            "恢复刚才关闭的标签页",
            "重新打开关闭的标签页",
            "新建标签页",
            "切换到下一个标签页",
            "关闭数据表 table",
        ):
            self.assertFalse(da.is_browser_tab_close_target(non_tab), f"Unexpected tab close match: {non_tab!r}")

        # Direct desktop_close_window blocks tab-target queries; Chrome remains open
        ex = _FakeDesktop([chrome], foreground_hwnd=201)
        dc = da.DesktopActionManager(executor=ex)
        for bad_q in ("标签页", "上面的标签页", "多余的标签页", "谷歌浏览器上面的标签页", "网页标签", "extra tabs"):
            res = dc.desktop_close_window(bad_q)
            self.assertFalse(res["ok"], (bad_q, res))
            self.assertTrue(res.get("blocked"), (bad_q, res))
            self.assertEqual(res.get("error_code"), "browser_tab_not_window", (bad_q, res))
        self.assertEqual(ex.closed, [])
        self.assertEqual(len(ex.windows), 1)

        # Whole-browser close still works normally via fast-path
        fp_whole = gui._match_fast_path("关掉谷歌浏览器", foreground_window=chrome)
        self.assertIsNotNone(fp_whole)
        self.assertEqual(fp_whole[0], "close_window")
        sv = sf.ScreenVisionManager(window_provider=ex.list_windows, grabber=lambda *a, **kw: _make_canvas_image())
        ga = gui.GuiAgentManager(desktop_actions=dc, screen_vision=sv, allow_external=False)
        r_whole = ga.run_goal("关掉谷歌浏览器")
        self.assertTrue(r_whole["ok"], r_whole)
        self.assertEqual(ex.closed, [201])

    def test_02_visual_loop_blocks_close_window_on_tab_goal_and_clicks_multiple_tab_x_buttons(self):
        chrome = self._chrome_win()
        ex = _FakeDesktop([chrome], foreground_hwnd=201)
        sv = sf.ScreenVisionManager(window_provider=ex.list_windows, grabber=lambda *a, **kw: _make_canvas_image())
        dc = da.DesktopActionManager(
            executor=ex,
            get_last_capture_meta=sv.get_last_capture_meta,
            compare_patch_at=lambda *a, **kw: {"ok": True, "changed": False, "mad": 0.0},
        )
        seen_prompts = []
        rounds = [0]

        def _fake_vision(**kw):
            rounds[0] += 1
            seen_prompts.append(str(kw.get("prompt_text") or ""))
            if rounds[0] == 1:
                # Model mistakenly tries close_window on Chrome -> must be intercepted pre-input!
                return {
                    "status": "continue",
                    "thought": "先尝试关闭",
                    "steps": [{"action": "close_window", "query": "Google Chrome"}],
                }
            if rounds[0] == 2:
                # Model switches to clicking multiple tab close X buttons from right to left in one round
                return {
                    "status": "continue",
                    "thought": "不能关整个浏览器，依次用鼠标点击右侧三个多余标签页的 × 按钮",
                    "steps": [
                        {"action": "click", "x_norm": 620, "y_norm": 22, "reason": "点击第4个标签页关闭按钮×"},
                        {"action": "click", "x_norm": 460, "y_norm": 22, "reason": "点击第3个标签页关闭按钮×"},
                        {"action": "click", "x_norm": 300, "y_norm": 22, "reason": "点击第2个标签页关闭按钮×"},
                    ],
                }
            return {"status": "done", "thought": "多余标签页已全部通过鼠标点×关闭", "steps": [], "message": "已逐个点击关闭多余的标签页。"}

        ga = gui.GuiAgentManager(
            desktop_actions=dc,
            screen_vision=sv,
            vision_caller=_fake_vision,
            allow_external=False,
        )
        res = ga.run_goal("把谷歌浏览器上面的标签页关了", app_hint="Google Chrome")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["status"], "done")
        self.assertEqual(ex.closed, [], "Chrome whole window MUST NEVER be closed!")
        self.assertEqual(len(ex.windows), 1)
        self.assertEqual(len(ex.clicks), 3)
        self.assertIn("标签页关闭指引", seen_prompts[0])
        self.assertIn("×", seen_prompts[0])

    def test_03_paint_task_relaxes_step_batch_and_round_limits_and_supports_multi_drag(self):
        paint = self._paint_win()
        self.assertTrue(da.is_paint_app_window(paint))
        self.assertTrue(da.is_paint_or_drawing_task("在画图上画一只老虎"))
        self.assertTrue(da.is_paint_or_drawing_task("画一只老虎", foreground_window=paint))
        self.assertTrue(da.is_paint_or_drawing_task("画一只老虎", app_hint="画图"))
        self.assertTrue(da.is_paint_or_drawing_task("继续画胡须和条纹", foreground_window=paint))

        # Non-paint / high-risk tasks must NOT trigger paint budget
        self.assertFalse(da.is_paint_or_drawing_task("打开画图"))
        self.assertFalse(da.is_paint_or_drawing_task("关闭画图", foreground_window=paint))
        self.assertFalse(da.is_paint_or_drawing_task("点击搜索框输入天气", foreground_window=self._chrome_win()))
        self.assertFalse(da.is_paint_or_drawing_task("在画图上画一只老虎然后删除所有文件", foreground_window=paint))
        self.assertFalse(da.is_paint_or_drawing_task("在画图里画老虎并对外发送", foreground_window=paint))
        self.assertFalse(da.is_paint_or_drawing_task("在地图上用红笔画一条路线", foreground_window=self._chrome_win()))

        ex = _FakeDesktop([paint], foreground_hwnd=301)
        sv = sf.ScreenVisionManager(window_provider=ex.list_windows, grabber=lambda *a, **kw: _make_canvas_image())

        # Simulate realistic Paint canvas: pixels change as soon as the first stroke in a round is drawn!
        round_strokes_drawn = [0]

        def _canvas_compare_patch(x, y, radius=32, threshold=25.0):
            return {"ok": True, "changed": round_strokes_drawn[0] > 0, "mad": 40.0 if round_strokes_drawn[0] > 0 else 0.0}

        orig_drag = ex.drag_to

        def _tracked_drag(*a, **kw):
            r = orig_drag(*a, **kw)
            if r.get("ok"):
                round_strokes_drawn[0] += 1
            return r

        ex.drag_to = _tracked_drag

        dc = da.DesktopActionManager(
            executor=ex,
            get_last_capture_meta=sv.get_last_capture_meta,
            compare_patch_at=_canvas_compare_patch,
        )

        observed_meta = []
        observed_snaps = []
        rounds = [0]

        def _paint_tiger_vision(**kw):
            rounds[0] += 1
            round_strokes_drawn[0] = 0
            observed_meta.append(dict(kw.get("meta") or {}))
            observed_snaps.append(dc.snapshot())
            # Run 8 rounds (> default 6) with 16 drags in round 1 (> default batch 12) + 2 drags per round -> 30 total drags (> default 12)!
            if rounds[0] == 1:
                batch_16 = [
                    {
                        "action": "drag",
                        "x1_norm": 250 + i * 25,
                        "y1_norm": 300,
                        "x2_norm": 270 + i * 25,
                        "y2_norm": 420,
                        "reason": f"画老虎轮廓第{i + 1}笔",
                    }
                    for i in range(16)
                ]
                return {"status": "continue", "thought": "单轮批量绘制老虎头部轮廓16笔", "steps": batch_16}
            if rounds[0] <= 8:
                base_y = 420 + (rounds[0] - 2) * 30
                return {
                    "status": "continue",
                    "thought": f"第{rounds[0]}轮绘制老虎条纹与胡须",
                    "steps": [
                        {"action": "drag", "x1_norm": 320, "y1_norm": base_y, "x2_norm": 420, "y2_norm": base_y + 15, "reason": "老虎左条纹"},
                        {"action": "drag", "x1_norm": 580, "y1_norm": base_y, "x2_norm": 680, "y2_norm": base_y + 15, "reason": "老虎右条纹"},
                    ],
                }
            return {"status": "done", "thought": "老虎绘制完成", "steps": [], "message": "已在画图中画好一只老虎。"}

        ga = gui.GuiAgentManager(
            desktop_actions=dc,
            screen_vision=sv,
            vision_caller=_paint_tiger_vision,
            allow_external=False,
        )
        res = ga.run_goal("在画图上画一只老虎")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["status"], "done")
        self.assertEqual(rounds[0], 9, "Paint task must exceed default 6 rounds cleanly")
        self.assertEqual(len(ex.drags), 30, f"Expected 30 total drag strokes (>12), got {len(ex.drags)}")
        self.assertTrue(observed_meta[0].get("paint_mode"))
        self.assertEqual(observed_snaps[0]["max_click_steps"], 60)
        self.assertEqual(observed_snaps[0]["max_act_steps"], 32)
        self.assertEqual(dc.snapshot()["turn_click_count"], 30)

    def test_04_mid_task_open_paint_elevates_budget_and_streaming_multi_drag_works(self):
        # Start with Notepad in foreground, goal says "画一只老虎" -> round 1 opens Paint, round 2 streams 15 drags!
        notepad = self._notepad_win()
        ex = _FakeDesktop([notepad], foreground_hwnd=401)
        sv = sf.ScreenVisionManager(window_provider=ex.list_windows, grabber=lambda *a, **kw: _make_canvas_image())
        round_strokes_drawn = [0]

        def _canvas_compare_patch(x, y, radius=32, threshold=25.0):
            return {"ok": True, "changed": round_strokes_drawn[0] > 0, "mad": 35.0 if round_strokes_drawn[0] > 0 else 0.0}

        orig_drag = ex.drag_to

        def _tracked_drag(*a, **kw):
            r = orig_drag(*a, **kw)
            if r.get("ok"):
                round_strokes_drawn[0] += 1
            return r

        ex.drag_to = _tracked_drag

        dc = da.DesktopActionManager(
            executor=ex,
            get_last_capture_meta=sv.get_last_capture_meta,
            compare_patch_at=_canvas_compare_patch,
        )
        rounds = [0]

        def _stream_paint_vision(**kw):
            rounds[0] += 1
            round_strokes_drawn[0] = 0
            if rounds[0] == 1:
                return "open 画图\n"
            if rounds[0] == 2:
                return "".join(f"drag {200 + i * 25} 300 {220 + i * 25} 450 老虎笔画{i + 1}\n" for i in range(15))
            return "done 老虎画好了\n"

        ga = gui.GuiAgentManager(
            desktop_actions=dc,
            screen_vision=sv,
            vision_caller=_stream_paint_vision,
            allow_external=False,
        )
        res = ga.run_goal("画一只老虎")
        self.assertTrue(res["ok"], res)
        self.assertEqual(len(ex.drags), 15)
        self.assertEqual(dc.snapshot()["max_click_steps"], 60)

    def test_05_non_paint_default_limits_and_safety_guardrails_unchanged(self):
        chrome = self._chrome_win()
        ex = _FakeDesktop([chrome], foreground_hwnd=201)
        sv = sf.ScreenVisionManager(window_provider=ex.list_windows, grabber=lambda *a, **kw: _make_canvas_image())
        dc = da.DesktopActionManager(
            executor=ex,
            get_last_capture_meta=sv.get_last_capture_meta,
            compare_patch_at=lambda *a, **kw: {"ok": True, "changed": False, "mad": 0.0},
        )

        # 5a. Normal desktop_act batch > 12 is still rejected
        too_many = [{"action": "wait", "ms": 1} for _ in range(13)]
        r_batch = dc.desktop_act(too_many)
        self.assertFalse(r_batch["ok"])
        self.assertEqual(r_batch["error_code"], "too_many_steps")

        # 5b. Normal gui_agent goal still enforces 12-click ceiling (13th click circuit-breaks)
        def _non_paint_13_clicks(**kw):
            if "目标描述：" in str(kw.get("prompt_text") or ""):
                return {"x": 500, "y": 500, "confidence": 0.95}
            return {
                "status": "continue",
                "thought": "继续点击",
                "steps": [{"action": "click", "x_norm": 200 + i * 30, "y_norm": 300, "reason": "普通点击"} for i in range(4)],
            }

        ga = gui.GuiAgentManager(
            desktop_actions=dc,
            screen_vision=sv,
            vision_caller=_non_paint_13_clicks,
            allow_external=False,
        )
        r_norm = ga.run_goal("在网页上点这几个按钮", app_hint="Google Chrome")
        self.assertFalse(r_norm["ok"])
        self.assertEqual(r_norm.get("error_code"), "click_step_limit_reached", r_norm)
        self.assertEqual(len(ex.clicks), 12)
        self.assertEqual(dc.snapshot()["max_click_steps"], 12)

        # 5c. Normal reset_turn_click_budget() restores 5-click / 12-batch defaults
        dc.reset_turn_click_budget("new_user_turn")
        snap = dc.snapshot()
        self.assertEqual(snap["max_click_steps"], 5)
        self.assertEqual(snap["max_act_steps"], 12)

        # 5d. High-risk step inside Paint mode STILL requires explicit confirmation!
        paint = self._paint_win()
        ex_p = _FakeDesktop([paint], foreground_hwnd=301)
        sv_p = sf.ScreenVisionManager(window_provider=ex_p.list_windows, grabber=lambda *a, **kw: _make_canvas_image())
        dc_p = da.DesktopActionManager(
            executor=ex_p,
            get_last_capture_meta=sv_p.get_last_capture_meta,
            compare_patch_at=lambda *a, **kw: {"ok": True, "changed": False, "mad": 0.0},
        )
        ga_p = gui.GuiAgentManager(
            desktop_actions=dc_p,
            screen_vision=sv_p,
            vision_caller=lambda **kw: {
                "status": "continue",
                "thought": "执行高风险点击",
                "steps": [{"action": "click", "x_norm": 400, "y_norm": 400, "reason": "删除全部文件"}],
            },
            allow_external=False,
        )
        r_hi = ga_p.run_goal("在画图上画一只老虎")
        self.assertFalse(r_hi["ok"])
        self.assertEqual(r_hi["status"], "need_confirm", r_hi)
        self.assertTrue(r_hi.get("requires_confirmation"))
        self.assertEqual(ex_p.clicks, [])

        # 5e. Human takeover during Paint mode immediately stops subsequent strokes!
        takeover_flag = [False]
        ex_t = _FakeDesktop([paint], foreground_hwnd=301)
        orig_drag_t = ex_t.drag_to

        def _drag_then_takeover(*a, **kw):
            res_d = orig_drag_t(*a, **kw)
            if len(ex_t.drags) >= 2:
                takeover_flag[0] = True
            return res_d

        ex_t.drag_to = _drag_then_takeover
        sv_t = sf.ScreenVisionManager(window_provider=ex_t.list_windows, grabber=lambda *a, **kw: _make_canvas_image())
        dc_t = da.DesktopActionManager(
            executor=ex_t,
            get_last_capture_meta=sv_t.get_last_capture_meta,
            compare_patch_at=lambda *a, **kw: {"ok": True, "changed": False, "mad": 0.0},
            human_takeover_detector=lambda: (takeover_flag[0], "user_cursor_moved" if takeover_flag[0] else ""),
        )
        ga_t = gui.GuiAgentManager(
            desktop_actions=dc_t,
            screen_vision=sv_t,
            vision_caller=lambda **kw: {
                "status": "continue",
                "thought": "画10笔",
                "steps": [{"action": "drag", "x1_norm": 200 + i * 20, "y1_norm": 300, "x2_norm": 210 + i * 20, "y2_norm": 400} for i in range(10)],
            },
            allow_external=False,
        )
        r_tk = ga_t.run_goal("在画图上画一只老虎")
        self.assertFalse(r_tk["ok"])
        self.assertEqual(r_tk["status"], "paused_by_user", r_tk)
        self.assertTrue(r_tk.get("paused_by_user"))
        self.assertEqual(len(ex_t.drags), 2, "Must halt immediately upon human takeover")

        # 5f. Emergency stop during Paint mode immediately aborts subsequent strokes
        ex_e = _FakeDesktop([paint], foreground_hwnd=301)
        sv_e = sf.ScreenVisionManager(window_provider=ex_e.list_windows, grabber=lambda *a, **kw: _make_canvas_image())
        dc_e = da.DesktopActionManager(
            executor=ex_e,
            get_last_capture_meta=sv_e.get_last_capture_meta,
            compare_patch_at=lambda *a, **kw: {"ok": True, "changed": False, "mad": 0.0},
        )
        ga_e = gui.GuiAgentManager(
            desktop_actions=dc_e,
            screen_vision=sv_e,
            vision_caller=lambda **kw: {
                "status": "continue",
                "thought": "画10笔",
                "steps": [{"action": "drag", "x1_norm": 200 + i * 20, "y1_norm": 300, "x2_norm": 210 + i * 20, "y2_norm": 400} for i in range(10)],
            },
            allow_external=False,
        )
        orig_drag_e = ex_e.drag_to

        def _drag_then_estop(*a, **kw):
            r_d = orig_drag_e(*a, **kw)
            if len(ex_e.drags) >= 1:
                ga_e.emergency_stop(reason="user_estop")
            return r_d

        ex_e.drag_to = _drag_then_estop
        r_es = ga_e.run_goal("在画图上画一只老虎")
        self.assertFalse(r_es["ok"])
        self.assertEqual(r_es["status"], "emergency_stopped", r_es)
        self.assertEqual(len(ex_e.drags), 1, "Must halt immediately upon emergency_stop")

        # 5g. First drag in a batch STILL enforces D2 pre-input stale patch check (never blindly draws on stale frame)
        ex_s = _FakeDesktop([paint], foreground_hwnd=301)
        sv_s = sf.ScreenVisionManager(window_provider=ex_s.list_windows, grabber=lambda *a, **kw: _make_canvas_image())
        dc_s = da.DesktopActionManager(
            executor=ex_s,
            get_last_capture_meta=sv_s.get_last_capture_meta,
            compare_patch_at=lambda *a, **kw: {"ok": True, "changed": True, "mad": 60.0},
        )
        stale_rounds = [0]

        def _stale_first_drag(**kw):
            stale_rounds[0] += 1
            if stale_rounds[0] == 1:
                return {
                    "status": "continue",
                    "thought": "首笔拖拽",
                    "steps": [{"action": "drag", "x1_norm": 200, "y1_norm": 300, "x2_norm": 300, "y2_norm": 300}],
                }
            return {"status": "done", "thought": "观察到旧帧已停手", "steps": [], "message": "已安全重看画面。"}

        ga_s = gui.GuiAgentManager(
            desktop_actions=dc_s,
            screen_vision=sv_s,
            vision_caller=_stale_first_drag,
            allow_external=False,
        )
        r_stale = ga_s.run_goal("在画图上画一只老虎")
        self.assertTrue(r_stale["ok"], r_stale)
        self.assertEqual(len(ex_s.drags), 0, "Stale first drag must be refused before input")

    def test_06_prompts_and_stream_prompt_byte_budget(self):
        stream_bytes = len(gui.GUI_AGENT_STREAM_SYSTEM_PROMPT.encode("utf-8"))
        self.assertLess(stream_bytes, 3716, f"Stream prompt exceeded D4 budget: {stream_bytes} >= 3716")
        for term in ("标签", "×", "click", "drag", "ctrl+shift+t", "ctrl+h", "广告", "弹窗", "历史记录"):
            self.assertIn(term, gui.GUI_AGENT_STREAM_SYSTEM_PROMPT)
        for term in ("标签页", "×", "close_window", "drag"):
            self.assertIn(term, gui.GUI_AGENT_VISION_SYSTEM_PROMPT)
        for term in ("标签页", "×"):
            self.assertIn(term, glc.GEMINI_LIVE_SYSTEM_PROMPT)
        decl = gui.build_operate_desktop_tool_declaration()
        self.assertIn("标签页", decl["description"])
        self.assertIn("×", decl["description"])

        cap = {"scope": "window", "width": 1200, "height": 800, "capture_meta": {"bbox": [100, 80, 1300, 880]}}
        p_tab = gui.GuiAgentManager._build_round_prompt(
            goal="关掉多余的标签页", app_hint="Google Chrome", round_idx=1, max_rounds=6, cap=cap, history=[]
        )
        self.assertIn("标签页关闭指引", p_tab)
        self.assertIn("×", p_tab)

        p_paint = gui.GuiAgentManager._build_round_prompt(
            goal="在画图上画一只老虎", app_hint="画图", round_idx=1, max_rounds=18, cap=cap, history=[], paint_mode=True
        )
        self.assertIn("绘画模式已放宽预算", p_paint)
        self.assertIn("drag", p_paint)


if __name__ == "__main__":
    unittest.main(verbosity=2)
