"""Offline isolated P0 SayHand-inspired upgrade regression suite.

Zero WinMM, zero real desktop/OS calls, zero network I/O.
Covers:
  1. Graded close confirmation (normal browser/agent-opened zero confirm vs unsaved `*`/`未保存`/`unsaved`
     and unmentioned editing app still confirm) + split DANGEROUS_HOTKEYS (`ctrl+w`/`alt+tab`/`alt+f4` allowed
     on regular foreground window, blocked on protected windows, system keys still blocked) + no forced
     high_risk when UIA candidate is absent + pending confirmation auto-retire on new instruction.
  2. Session action & window ownership ledger: opening two windows while unrelated Douyin is open, then
     saying "关掉刚才那两个" closes ONLY the 2 agent-opened windows with zero confirm & zero disambiguation,
     never asking about Douyin; "切回刚才那个" focuses recent window; prompt & Live context injection.
  3. Working notes (`@note` / JSON `note`), dynamic complexity escalation (`medium` effort + `max_rounds=12`
     / `timeout_s=60.0`), `working_notes` surviving beyond `history[-5:]`, `pressed_here` repeat-click hint,
     forced convergence on penultimate round or 2 consecutive scrolls without new `@note`, and compound
     `desktop_web_search` fast-path ("打开浏览器搜索 X" / "在谷歌浏览器中搜索 X").
  4. `cpa/gpt-6.1-sol` in `recommended_openai_models`, `_gui_effort`, and `web/index.html`.
"""

from __future__ import annotations

import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

PROJECT_DIR = Path(__file__).resolve().parents[1]
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))
TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

import desktop_actions as da
import gui_agent as gui
from relay_bridge import VoiceCompanionBridge
from session_action_ledger import SessionActionLedger
from verify_gui_action_guard import DONE, Fixture
from verify_gui_first_round import Scenario
from verify_gui_look_closer import Board


class FakeWindowDesktop:
    """In-memory desktop executor simulating multiple windows, open/focus/close/hotkey/url."""

    def __init__(self, initial_windows=None, foreground_hwnd=None):
        self.windows = [dict(w) for w in (initial_windows or [])]
        self.foreground_hwnd = foreground_hwnd or (self.windows[0]["hwnd"] if self.windows else 0)
        self.closed = []
        self.focused = []
        self.hotkeys = []
        self.opened_urls = []
        self.opened_apps = []
        self._next_hwnd = 5000

    def list_windows(self, _filter=""):
        return [dict(w) for w in self.windows]

    def get_foreground_window(self, **kw):
        for w in self.windows:
            if w["hwnd"] == self.foreground_hwnd:
                return dict(w)
        return dict(self.windows[0]) if self.windows else None

    def get_top_business_window(self, **kw):
        return self.get_foreground_window()

    def get_last_input_tick(self):
        return 1

    def open_app(self, app_name, is_aborted=None):
        self.opened_apps.append(app_name)
        self._next_hwnd += 1
        hwnd = self._next_hwnd
        proc = f"{app_name.lower()}.exe" if not app_name.lower().endswith(".exe") else app_name.lower()
        win = {
            "hwnd": hwnd,
            "pid": 8000 + hwnd,
            "title": f"{app_name} - Window",
            "process_name": proc,
            "rect": (100, 100, 1100, 800),
            "visible": True,
        }
        self.windows.insert(0, win)
        self.foreground_hwnd = hwnd
        return {"ok": True, "app_name": app_name, "hwnd": hwnd, "title": win["title"], "process_name": proc}

    def open_url(self, url, is_aborted=None):
        self.opened_urls.append(url)
        self._next_hwnd += 1
        hwnd = self._next_hwnd
        win = {
            "hwnd": hwnd,
            "pid": 9000 + hwnd,
            "title": f"{url} - Google Chrome",
            "process_name": "chrome.exe",
            "rect": (120, 120, 1200, 860),
            "visible": True,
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
        return {"ok": True, "hwnd": int(hwnd), "method": "WM_CLOSE"}

    def send_hotkey(self, canonical, vks, extended=False, is_aborted=None):
        self.hotkeys.append(canonical)
        return {"ok": True, "keys": canonical, "events_sent": 2 * len(vks)}

    def window_action(self, *a, **kw):
        return {"ok": True}

    def click_at(self, *a, **kw):
        return {"ok": True}

    def type_text(self, *a, **kw):
        return {"ok": True}

    def drag_to(self, *a, **kw):
        return {"ok": True}

    def scroll_at(self, *a, **kw):
        return {"ok": True}

    def window_at_point(self, *a, **kw):
        return self.get_foreground_window()


class P0GradedConfirmAndHotkeysTests(unittest.TestCase):
    def test_graded_close_window_zero_confirm_vs_unsaved_and_unmentioned_editor(self):
        wins = [
            {"hwnd": 101, "pid": 101, "title": "GitHub - Google Chrome", "process_name": "chrome.exe", "rect": (0, 0, 900, 600), "visible": True},
            {"hwnd": 102, "pid": 102, "title": "*无标题 - 记事本", "process_name": "notepad.exe", "rect": (0, 0, 900, 600), "visible": True},
            {"hwnd": 103, "pid": 103, "title": "notes.md (unsaved) - Visual Studio Code", "process_name": "code.exe", "rect": (0, 0, 900, 600), "visible": True},
            {"hwnd": 104, "pid": 104, "title": "draft.txt - 记事本", "process_name": "notepad.exe", "rect": (0, 0, 900, 600), "visible": True},
            {"hwnd": 105, "pid": 105, "title": "parasite", "process_name": "python.exe", "rect": (0, 0, 400, 400), "visible": True},
        ]
        ex = FakeWindowDesktop(wins, foreground_hwnd=101)
        dc = da.DesktopActionManager(executor=ex, self_pid=105)

        # 1) Regular browser window with explicit close request -> ZERO confirmation
        r_chrome = dc.desktop_close_window("Chrome")
        self.assertTrue(r_chrome["ok"], r_chrome)
        self.assertFalse(r_chrome.get("requires_confirmation", False))
        self.assertIn(101, ex.closed)

        # 2) Unsaved `*` title -> MUST require confirmation, then close once confirmed
        r_unsaved = dc.desktop_close_window("*无标题 - 记事本")
        self.assertFalse(r_unsaved["ok"])
        self.assertTrue(r_unsaved["requires_confirmation"])
        self.assertTrue(r_unsaved["confirmation_token"])
        self.assertNotIn(102, ex.closed)
        r_unsaved_ok = dc.desktop_close_window(
            "*无标题 - 记事本",
            confirmed=True,
            confirmation_token=r_unsaved["confirmation_token"],
        )
        self.assertTrue(r_unsaved_ok["ok"], r_unsaved_ok)
        self.assertIn(102, ex.closed)

        # 3) Unsaved `unsaved` title -> MUST require confirmation
        r_vsc = dc.desktop_close_window("notes.md")
        self.assertTrue(r_vsc["requires_confirmation"], r_vsc)
        self.assertNotIn(103, ex.closed)

        # 4) Unmentioned editing app (`explicit_user_request=False`) -> MUST require confirmation
        r_unmentioned = dc.desktop_close_window("draft.txt", explicit_user_request=False)
        self.assertTrue(r_unmentioned["requires_confirmation"], r_unmentioned)
        self.assertNotIn(104, ex.closed)

        # 5) Self / protected window -> ALWAYS blocked
        r_self = dc.desktop_close_window("parasite")
        self.assertTrue(r_self["blocked"])
        self.assertEqual(r_self["error_code"], "protected_window")

    def test_split_dangerous_hotkeys_allow_safe_window_keys_and_guard_protected(self):
        wins = [
            {"hwnd": 201, "pid": 201, "title": "Search - Google Chrome", "process_name": "chrome.exe", "rect": (0, 0, 900, 600), "visible": True},
            {"hwnd": 202, "pid": 202, "title": "parasite", "process_name": "python.exe", "rect": (0, 0, 400, 400), "visible": True},
        ]
        ex = FakeWindowDesktop(wins, foreground_hwnd=201)
        dc = da.DesktopActionManager(executor=ex, self_pid=202)

        # Allowed on regular foreground window
        for key in ("ctrl+w", "alt+tab", "alt+f4"):
            res = dc.desktop_hotkey(key)
            self.assertTrue(res["ok"], (key, res))
        self.assertEqual(ex.hotkeys, ["ctrl+w", "alt+tab", "alt+f4"])

        # System dangerous keys remain strictly blocked
        for bad_key in ("win+l", "win+r", "ctrl+alt+del", "ctrl+shift+esc", "shift+delete"):
            res = dc.desktop_hotkey(bad_key)
            self.assertFalse(res["ok"], (bad_key, res))
            self.assertTrue(res["blocked"])
            self.assertEqual(res["error_code"], "dangerous_hotkey_blocked")

        # Protected foreground window blocks alt+f4 & ctrl+w
        ex.foreground_hwnd = 202
        for key in ("alt+f4", "ctrl+w"):
            res = dc.desktop_hotkey(key)
            self.assertFalse(res["ok"], (key, res))
            self.assertTrue(res["blocked"])
            self.assertEqual(res["error_code"], "protected_window")

    def test_high_risk_keywords_and_no_forced_high_risk_without_uia(self):
        for phrase in ("发送消息", "发送邮件", "删除文件", "确认付款", "提交表单", "公开发布", "修改系统设置"):
            hi, _ = da.detect_high_risk_click(phrase)
            self.assertTrue(hi, phrase)

        # Without UIA candidate, look_closer no longer forcibly upgrades ordinary clicks to high_risk=True
        board = Board(True, "no_selector")
        res = board.run()
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["status"], "done")
        self.assertEqual(len(board.clicks), 1)

    def test_new_instruction_auto_retires_pending_confirmation_no_deadlock(self):
        wins = [
            {"hwnd": 301, "pid": 301, "title": "*草稿 - 记事本", "process_name": "notepad.exe", "rect": (0, 0, 900, 600), "visible": True},
            {"hwnd": 302, "pid": 302, "title": "News - Google Chrome", "process_name": "chrome.exe", "rect": (0, 0, 900, 600), "visible": True},
        ]
        ex = FakeWindowDesktop(wins, foreground_hwnd=302)
        dc = da.DesktopActionManager(executor=ex)
        ga = gui.GuiAgentManager(desktop_actions=dc, screen_vision=Fixture(), allow_external=False)

        # Issue pending confirmation on unsaved notepad
        r1 = ga.run_goal("关闭*草稿")
        self.assertEqual(r1["status"], "need_confirm", r1)
        self.assertEqual(dc.snapshot()["pending_confirmation_count"], 1)

        # Bridge helper: affirmative reply preserves pending confirmation; fresh instruction retires it
        bridge = object.__new__(VoiceCompanionBridge)
        bridge.gui_agent = ga
        bridge.desktop_actions = dc
        self.assertFalse(bridge._maybe_retire_stale_confirmations_on_new_utterance("好的，确认"))
        self.assertEqual(dc.snapshot()["pending_confirmation_count"], 1)
        self.assertTrue(bridge._maybe_retire_stale_confirmations_on_new_utterance("算了，帮我打开浏览器搜索天气"))
        self.assertEqual(dc.snapshot()["pending_confirmation_count"], 0)

        # Direct fresh run_goal also retires pending confirmation and executes cleanly
        r2 = ga.run_goal("关闭*草稿")
        self.assertEqual(r2["status"], "need_confirm")
        r3 = ga.run_goal("打开浏览器搜索 呼和浩特天气")
        self.assertTrue(r3["ok"], r3)
        self.assertEqual(dc.snapshot()["pending_confirmation_count"], 0)


class P0SessionLedgerWindowTests(unittest.TestCase):
    def test_close_recent_two_agent_opened_windows_ignores_unrelated_douyin(self):
        douyin = {
            "hwnd": 777,
            "pid": 777,
            "title": "抖音 - 记录美好生活",
            "process_name": "Douyin.exe",
            "rect": (0, 0, 1280, 720),
            "visible": True,
        }
        ex = FakeWindowDesktop([douyin], foreground_hwnd=777)
        ledger = SessionActionLedger()
        dc = da.DesktopActionManager(executor=ex, session_ledger=ledger)
        ga = gui.GuiAgentManager(desktop_actions=dc, screen_vision=Fixture(), allow_external=False, session_ledger=ledger)

        # Agent opens 2 windows (e.g. weather search + bilibili)
        r_open1 = ga.run_goal("打开浏览器搜索 呼和浩特天气")
        self.assertTrue(r_open1["ok"], r_open1)
        r_open2 = ga.run_goal("打开 bilibili.com")
        self.assertTrue(r_open2["ok"], r_open2)
        self.assertEqual(len(ex.windows), 3)
        opened_hwnds = [w["hwnd"] for w in ex.windows if w["hwnd"] != 777]
        self.assertEqual(len(opened_hwnds), 2)

        # User says "把刚才那两个关掉" -> closes ONLY those 2 agent-opened windows, ZERO confirm, ZERO Douyin question!
        r_close = ga.run_goal("把刚才那两个关掉")
        self.assertTrue(r_close["ok"], r_close)
        self.assertEqual(r_close["status"], "done")
        self.assertFalse(r_close.get("requires_confirmation", False))
        self.assertEqual(set(ex.closed), set(opened_hwnds))
        self.assertNotIn(777, ex.closed)
        self.assertEqual([w["hwnd"] for w in ex.windows], [777])

    def test_anaphoric_focus_and_session_weighted_disambiguation_and_prompt_injection(self):
        old_chrome = {
            "hwnd": 801,
            "pid": 801,
            "title": "旧标签 - Google Chrome",
            "process_name": "chrome.exe",
            "rect": (0, 0, 1200, 800),
            "visible": True,
        }
        douyin = {
            "hwnd": 802,
            "pid": 802,
            "title": "抖音直播 - Douyin",
            "process_name": "Douyin.exe",
            "rect": (0, 0, 1200, 800),
            "visible": True,
        }
        ex = FakeWindowDesktop([old_chrome, douyin], foreground_hwnd=802)
        ledger = SessionActionLedger()
        dc = da.DesktopActionManager(executor=ex, session_ledger=ledger)

        # Agent opens a new Chrome URL -> recorded in ledger
        r_url = dc.desktop_open_url("https://example.com/weather")
        self.assertTrue(r_url["ok"], r_url)
        new_hwnd = r_url["hwnd"]

        # Closing "Chrome" picks the agent-opened Chrome window directly without disambiguating against old_chrome!
        matches = da.find_matching_windows(ex.list_windows(""), "Chrome", session_ledger=ledger)
        self.assertEqual(matches[0]["hwnd"], new_hwnd)
        self.assertFalse(da.should_disambiguate_windows(matches, "Chrome"))

        # Focus another app, then "切回刚才那个" switches back to recent session window
        ex.foreground_hwnd = 802
        r_focus = dc.desktop_focus_window("刚才那个")
        self.assertTrue(r_focus["ok"], r_focus)
        self.assertEqual(ex.focused[-1], new_hwnd)

        # Prompt & Live context sections include the recent window & task summary
        ledger.record_task_summary(goal="查呼和浩特天气", status="done", summary="呼和浩特晴 12℃", notes=["呼和浩特: 晴 12℃"])
        gui_sec = ledger.build_gui_prompt_section()
        live_sec = ledger.build_live_context_section()
        self.assertIn("本会话最近动作与自开窗口账本", gui_sec)
        self.assertIn("查呼和浩特天气", gui_sec)
        self.assertIn(f"hwnd={new_hwnd}", gui_sec)
        self.assertIn("近期操作窗口", live_sec)


class P0WorkingNotesPlanningAndWebSearchTests(unittest.TestCase):
    def test_multi_city_research_working_notes_medium_effort_and_forced_convergence(self):
        # 8-round research scenario (> default 6 rounds) verifying:
        # 1) dynamic escalation to medium effort + max_rounds=12 / timeout=60s
        # 2) @note persists beyond history[-5:] truncation
        # 3) repeated clicks trigger pressed_here hint
        # 4) 2 consecutive scrolls without new @note trigger forced convergence
        # 5) prompt removes "不输出计划"
        prompts_seen = []
        efforts_seen = []

        replies = [
            '@note 待收集: 呼和浩特、包头、鄂尔多斯天气；完成条件: 三城气温齐全并汇总\n@note 呼和浩特: 晴 -2~9℃\nscroll -360\n',
            '@note 包头: 多云 -4~7℃\nclick 300 300 查看详情\n',
            'click 300 300 再次点击\n',
            '@note 鄂尔多斯: 晴 -5~8℃\nscroll -360\n',
            'scroll -360\n',
            'scroll -360\n',
            'done 内蒙古三城天气汇总：呼和浩特晴-2~9℃，包头多云-4~7℃，鄂尔多斯晴-5~8℃。\n',
        ]
        idx = {"n": 0}

        f = Fixture()
        f.ga.config.max_rounds = 6
        f.ga.config.timeout_s = 30.0
        f.ga.config.provider = gui.GUI_PROVIDER_OPENAI
        f.ga.config.openai_model = "cpa/gpt-6.1-sol"
        f.ga.config.reasoning_effort = "auto"

        def fake_vision(**kw):
            prompts_seen.append(kw["prompt_text"])
            efforts_seen.append(kw["thinking_level"])
            out = replies[idx["n"]]
            idx["n"] += 1
            return out

        f.ga._vision_caller = fake_vision
        res = f.ga.run_goal("查内蒙古各地天气并汇总", scope="window")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["rounds"], 7)
        self.assertIn("呼和浩特", res["message"])
        self.assertEqual(len(res["working_notes"]), 4)

        # Round 1 elevated to medium, expanded budget to /12, no "不输出计划"
        self.assertEqual(efforts_seen[0], "medium")
        self.assertIn("第 1/12 轮", prompts_seen[0])
        self.assertNotIn("不输出计划", prompts_seen[0])
        self.assertIn("多子项调研规划", prompts_seen[0])

        # Round 4 saw pressed_here=2 warning after two clicks at (300, 300)
        self.assertIn("pressed_here=2", prompts_seen[3])

        # Round 7 (after 2 consecutive scroll-only rounds without new @note) received forced convergence
        # AND still kept Round 1's working_notes intact even after history[-5:] truncation!
        self.assertIn("强制收口指令", prompts_seen[6])
        self.assertIn("呼和浩特: 晴 -2~9℃", prompts_seen[6])
        self.assertIn("包头: 多云 -4~7℃", prompts_seen[6])
        self.assertIn("鄂尔多斯: 晴 -5~8℃", prompts_seen[6])
        self.assertEqual(efforts_seen[6], "medium")

    def test_explicit_live_complexity_plan_and_json_note_field(self):
        s = Scenario("responses", openai_model="cpa/gpt-6.1-sol", reasoning_effort="auto")
        s.lines = iter(["@note 待办: 查看页面核心指标\nscroll -360\n", "done 已完成核心指标核对\n"])
        s.requests = []
        s.feedback_ns = s.dispatch_ns = s.located_ns = None
        s.delay = 0
        with patch.object(gui, "open_abortable_http", s.post):
            res = s.manager.handle_tool_call(
                "operate_desktop",
                {"goal": "查看页面要点", "complexity": "plan"},
            )
        self.assertTrue(res["ok"], res)
        self.assertEqual(s.levels(), ["medium", "none"])
        self.assertEqual(res["working_notes"], ["待办: 查看页面核心指标"])
        self.assertIn("第 1/12 轮", str(s.requests[0]))

        parsed = gui.parse_vision_plan_json(
            {
                "status": "continue",
                "thought": "记录首项",
                "note": "赤峰: 多云 1~10℃",
                "steps": [
                    {"action": "note", "text": "通辽: 晴 0~11℃"},
                    {"action": "scroll", "delta": -360},
                ],
                "message": "",
            }
        )
        self.assertEqual(parsed["notes"], ["赤峰: 多云 1~10℃", "通辽: 晴 0~11℃"])
        self.assertEqual(len(parsed["steps"]), 1)
        self.assertEqual(parsed["steps"][0]["action"], "scroll")

    def test_web_search_compound_fast_path_and_exclusions(self):
        ex = FakeWindowDesktop()
        dc = da.DesktopActionManager(executor=ex)
        ga = gui.GuiAgentManager(desktop_actions=dc, screen_vision=Fixture(), allow_external=False)

        for goal, exp_q, exp_eng in (
            ("打开浏览器搜索 呼和浩特天气", "呼和浩特天气", "google"),
            ("在谷歌浏览器中搜索 Python 协程", "Python 协程", "google"),
            ("用百度搜索 内蒙古旅游攻略", "内蒙古旅游攻略", "baidu"),
            ("在B站搜一下 视觉模型评测", "视觉模型评测", "bilibili"),
            ("在GitHub搜索 SayHand", "SayHand", "github"),
        ):
            r = ga.run_goal(goal)
            self.assertTrue(r["ok"], (goal, r))
            self.assertTrue(r.get("fast_path"), goal)
            self.assertEqual(r["rounds"], 0)
            self.assertEqual(r["query"], exp_q)
            self.assertEqual(r["engine"], exp_eng)

        # Multi-step / multi-city research MUST NOT trigger single-shot web_search fast path
        for complex_goal in (
            "打开谷歌浏览器帮我搜西湖牛排然后打开它选择第三个",
            "查内蒙古各地天气并汇总",
            "在谷歌浏览器中搜索 呼和浩特和包头天气并对比汇总",
        ):
            self.assertIsNone(gui._match_fast_path(complex_goal), complex_goal)


class P0RecommendedModelsTests(unittest.TestCase):
    def test_cpa_gpt_6_1_sol_in_recommended_models_effort_and_html(self):
        cfg = gui.GuiAgentConfig().public_dict()
        rec_ids = [m["id"] for m in cfg["recommended_openai_models"]]
        self.assertIn("cpa/gpt-6.1-sol", rec_ids)
        self.assertEqual(rec_ids[0], "cpa/gpt-6.1-sol")
        self.assertEqual(gui._gui_effort(gui.GUI_PROVIDER_OPENAI, "cpa/gpt-6.1-sol", "auto"), "none")
        self.assertEqual(gui._gui_effort(gui.GUI_PROVIDER_OPENAI, "cpa/gpt-6.1-sol", "auto", planning=True), "low")
        self.assertEqual(gui._gui_effort(gui.GUI_PROVIDER_OPENAI, "cpa/gpt-6.1-sol", "auto", deep_plan=True), "medium")

        html = (PROJECT_DIR / "web" / "index.html").read_text(encoding="utf-8")
        self.assertIn('value="cpa/gpt-6.1-sol"', html)


if __name__ == "__main__":
    unittest.main(verbosity=2)
