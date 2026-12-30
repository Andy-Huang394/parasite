"""Offline isolated P2 SayHand-inspired upgrades regression suite.

Zero WinMM, zero real desktop/OS calls, zero network I/O.
Covers:
  1. Dynamic app/window discovery + generic '浏览器'/'browser' resolution (running browser ->
     system default browser -> AppIndex discovered browser, never hardcoded Edge) + D4-bounded
     Gemini Live context injection + SayHand ultra-short meta-control phrase classifier.
  2. SayHand-style read-only `ahead` speculative visual preflight on partial `inputTranscription`:
     - Pre-captures authorized frame + optional read-only vision pre-warm in RAM with ZERO actions;
     - `go_ahead()` reuses pre-captured frame & buffered plan on matching `operate_desktop` call
       while preserving full safety/dispatch pipeline and closing ephemeral `raw_image`;
     - Silent zero-side-effect discard & immediate RAM release on chitchat/turnComplete, negation,
       emergency_stop, foreground window switch, TTL expiry, and screen_vision revocation.
  3. 429 short stepped backoff (30s -> 60s -> 120s default, capped, reset on primary recovery)
     and `hedge_ms` first-packet tail-latency hedging (0 extra requests on fast primary; concurrent
     hedge wins & cancels stalled primary on tail stall with zero duplicate actions).
"""

from __future__ import annotations

import json
from pathlib import Path
import sys
import threading
import time
import unittest
from unittest.mock import patch

from PIL import Image

PROJECT_DIR = Path(__file__).resolve().parents[1]
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))
TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from chat_backends import HTTPStatusError
import desktop_actions as da
import gemini_live_client as glc
import gui_agent as gui
import screen_frames as sf
from speculative_early_act import (
    SpeculativeEarlyActManager,
    classify_meta_control_phrase,
    detect_ahead_visual_intent,
)
from verify_gui_action_guard import Fixture, isolated
from verify_gui_first_round import Reply, URL
from verify_gui_user_control import live


def _make_scene(color=(28, 36, 48), size=(1280, 720)):
    return Image.new("RGB", size, color)


class _DiscoveryMockExecutor:
    """In-memory executor with mockable AppIndex (Start Menu) & running windows — zero real OS calls."""

    def __init__(self, windows=None, app_entries=None):
        self.windows = [dict(w) for w in (windows or [])]
        self.app_index = da.AppIndex(ttl_s=600.0, provider=lambda: list(app_entries or []))
        self.open_app_calls = []
        self.focus_calls = []

    def list_windows(self, _filter=""):
        return [dict(w) for w in self.windows]

    def get_foreground_window(self, **_kw):
        return dict(self.windows[0]) if self.windows else None

    def get_top_business_window(self, **_kw):
        return self.get_foreground_window()

    def get_last_input_tick(self):
        return 1

    def open_app(self, app_name, *, is_aborted=lambda: False):
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped"}
        self.open_app_calls.append(app_name)
        return {"ok": True, "app_name": app_name, "source": "mock_p2"}

    def focus_window(self, hwnd, win, *, is_aborted=lambda: False):
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped"}
        self.focus_calls.append((int(hwnd), str(win.get("title") or "")))
        return {"ok": True, "hwnd": int(hwnd), "title": str(win.get("title") or "")}


class P2DynamicDiscoveryAndBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(isolated())
        cls.enterClassContext(patch.object(da, "_user32", None, create=True))
        cls.enterClassContext(patch.object(gui, "open_abortable_http", side_effect=AssertionError("transport")))

    def test_generic_browser_resolves_dynamically_not_hardcoded_edge(self):
        # Verify "浏览器" is no longer hardcoded to Edge in SAFE_APP_SPECS
        self.assertNotIn("浏览器", da.SAFE_APP_SPECS["edge"]["aliases"])

        # Case 1: Chrome is running -> "浏览器" resolves to running Chrome window (NOT Edge!)
        chrome_win = {
            "hwnd": 4001,
            "pid": 4001,
            "title": "GitHub - Google Chrome",
            "process_name": "chrome.exe",
            "rect": (0, 0, 1280, 720),
            "visible": True,
        }
        exec1 = _DiscoveryMockExecutor(windows=[chrome_win])
        dc1 = da.DesktopActionManager(
            config_path=None,
            executor=exec1,
            default_browser_provider=lambda: da.detect_default_browser(registry_reader=lambda: "MSEdgeHTM"),
        )
        res1 = dc1.desktop_open_app("浏览器")
        self.assertTrue(res1["ok"], res1)
        self.assertEqual(res1["resolved_from_generic"], "browser")
        self.assertEqual(res1["resolved_browser"], "chrome")
        self.assertEqual(exec1.focus_calls, [(4001, "GitHub - Google Chrome")])

        # Focus generic "浏览器" also matches running Chrome cleanly
        res_foc = dc1.desktop_focus_window("浏览器")
        self.assertTrue(res_foc["ok"], res_foc)
        self.assertEqual(res_foc["hwnd"], 4001)

        # Case 2: No browser running -> uses system default browser (ChromeHTML -> Google Chrome)
        exec2 = _DiscoveryMockExecutor(
            windows=[
                {"hwnd": 4002, "pid": 4002, "title": "微信", "process_name": "Weixin.exe", "rect": (0, 0, 800, 600)}
            ],
            app_entries=[
                {"name": "Google Chrome", "kind": "exe", "target": r"C:\Apps\chrome.exe", "source": "start_apps"},
                {"name": "Microsoft Edge", "kind": "exe", "target": r"C:\Apps\msedge.exe", "source": "start_apps"},
            ],
        )
        dc2 = da.DesktopActionManager(
            config_path=None,
            executor=exec2,
            default_browser_provider=lambda: da.detect_default_browser(registry_reader=lambda: "ChromeHTML"),
        )
        res2 = dc2.desktop_open_app("默认浏览器")
        self.assertTrue(res2["ok"], res2)
        self.assertEqual(res2["resolved_browser"], "chrome")
        self.assertEqual(res2["browser_resolution_source"], "system_default_browser")
        self.assertEqual(exec2.open_app_calls, ["Google Chrome"])

        # Case 3: System default is Firefox -> resolves to Mozilla Firefox (zero hardcoding!)
        dc3 = da.DesktopActionManager(
            config_path=None,
            executor=_DiscoveryMockExecutor(windows=[]),
            default_browser_provider=lambda: da.detect_default_browser(registry_reader=lambda: "FirefoxURL-308046B0AF4A39CB"),
        )
        res3 = dc3.desktop_open_app("browser")
        self.assertTrue(res3["ok"], res3)
        self.assertEqual(res3["resolved_browser"], "firefox")

        # Case 4: No running browser and no default browser registry -> discovers installed browser from AppIndex
        exec4 = _DiscoveryMockExecutor(
            windows=[],
            app_entries=[
                {"name": "Notion", "kind": "exe", "target": r"C:\Apps\Notion.exe", "source": "start_apps"},
                {"name": "Brave Browser", "kind": "exe", "target": r"C:\Apps\brave.exe", "source": "start_apps"},
            ],
        )
        dc4 = da.DesktopActionManager(
            config_path=None,
            executor=exec4,
            default_browser_provider=lambda: None,
        )
        res4 = dc4.desktop_open_app("浏览器")
        self.assertTrue(res4["ok"], res4)
        self.assertEqual(res4["resolved_browser"], "brave")
        self.assertEqual(res4["browser_resolution_source"], "discovered_installed_browser")

    def test_live_discovery_context_injection_respects_d4_byte_budget(self):
        # Seed many Start Menu apps + windows (including shell window that must be filtered out)
        many_apps = [
            {"name": f"StartMenuApp_{i:02d}_工具软件", "kind": "exe", "target": rf"C:\Apps\app{i}.exe", "source": "start_apps"}
            for i in range(40)
        ]
        many_apps.insert(0, {"name": "剪映专业版", "kind": "exe", "target": r"C:\Apps\JianyingPro.exe", "source": "start_apps"})
        wins = [
            {"hwnd": 10, "title": "Program Manager", "process_name": "explorer.exe", "class_name": "Progman"},
            {"hwnd": 5001, "title": "Google Chrome - 开源排行榜", "process_name": "chrome.exe", "rect": (0, 0, 1280, 720)},
            {"hwnd": 5002, "title": "Obsidian - 每日笔记", "process_name": "Obsidian.exe", "rect": (0, 0, 1280, 720)},
        ]
        dc = da.DesktopActionManager(
            config_path=None,
            executor=_DiscoveryMockExecutor(windows=wins, app_entries=many_apps),
        )
        ctx = dc.build_live_discovery_context(max_apps=20, max_windows=8, max_bytes=640)
        self.assertTrue(ctx)
        self.assertLessEqual(len(ctx.encode("utf-8")), 640)
        self.assertIn("Google Chrome", ctx)
        self.assertIn("Obsidian", ctx)
        self.assertIn("剪映专业版", ctx)
        self.assertNotIn("Program Manager", ctx)

        # Verify GeminiLiveClient injects the dynamic context in setup systemInstruction without changing 5 tools
        client = glc.GeminiLiveClient(
            glc.GeminiLiveConfig(),
            allow_external=False,
            system_prompt_suffix_provider=lambda: dc.build_live_discovery_context(max_bytes=960),
        )
        setup = client.build_setup_payload()["setup"]
        sys_txt = setup["systemInstruction"]["parts"][0]["text"]
        self.assertIn("动态桌面环境摘要", sys_txt)
        self.assertIn("剪映专业版", sys_txt)
        tool_names = [t["name"] for t in setup["tools"][0]["functionDeclarations"]]
        self.assertCountEqual(
            tool_names,
            ["operate_desktop", "quick_desktop_action", "look_at_screen", "dispatch_to_orca", "check_orca_progress", "steer_or_cancel_orca"],
        )

    def test_sayhand_meta_control_phrases_and_question_exclusion(self):
        self.assertEqual(classify_meta_control_phrase("停下"), "stop")
        self.assertEqual(classify_meta_control_phrase("算了"), "stop")
        self.assertEqual(classify_meta_control_phrase("确认"), "confirm")
        self.assertEqual(classify_meta_control_phrase("取消"), "cancel")
        self.assertEqual(classify_meta_control_phrase("换一下"), "turn_around")
        # Questions must NEVER be misclassified as meta-control commands
        self.assertIsNone(classify_meta_control_phrase("是不是"))
        self.assertIsNone(classify_meta_control_phrase("对不对"))
        self.assertIsNone(classify_meta_control_phrase("不是这个吗"))
        self.assertIsNone(classify_meta_control_phrase("确认吗？"))


class P2AheadSpeculativePreflightTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(isolated())
        cls.enterClassContext(patch.object(da, "_user32", None, create=True))
        cls.enterClassContext(patch.object(gui, "open_abortable_http", side_effect=AssertionError("transport")))

    def test_ahead_preflight_hits_go_ahead_reuses_frame_and_warm_plan_with_zero_preflight_side_effects(self):
        f = Fixture()
        raw_images_created = []
        capture_calls = {"n": 0}
        warm_calls = {"n": 0}
        vision_calls = {"n": 0}

        real_sv = sf.ScreenVisionManager(
            window_provider=lambda: [f.window()],
            grabber=lambda *a, **kw: _make_scene(),
        )

        class _CountingSV:
            def __init__(self, inner):
                self._inner = inner

            @property
            def screen_vision_enabled(self):
                return self._inner.screen_vision_enabled

            def peek_top_business_window(self):
                return f.window()

            def capture(self, **kw):
                capture_calls["n"] += 1
                cap = self._inner.capture(**kw)
                if cap.get("raw_image") is not None:
                    raw_images_created.append(cap["raw_image"])
                return cap

        csv = _CountingSV(real_sv)
        f.ga.screen_vision = csv
        f.dc._get_last_capture_meta = real_sv.get_last_capture_meta
        f.dc._compare_patch_at = lambda *a, **kw: {"ok": True, "changed": False, "mad": 0.0}

        def _read_only_warmer(*, goal, cap, abort_token):
            warm_calls["n"] += 1
            # Returns buffered line-grammar reply ONLY in RAM (NEVER executes click!)
            return {"vision_raw": "click 500 500 确认图标\ndone 预飞复用点击完成\n", "model": "ahead-warm-model"}

        spec = SpeculativeEarlyActManager(
            desktop_actions=f.dc,
            config_path=None,
            is_gemini_live_active=lambda: True,
            sync_exec=True,
            screen_vision=csv,
            ahead_vision_warmer=_read_only_warmer,
            get_gui_epoch=lambda: f.ga._abort_epoch,
            get_current_hwnd=lambda: int(f.window()["hwnd"]),
        )
        f.ga.speculative_early_act = spec

        def _fallback_vision(**kw):
            vision_calls["n"] += 1
            return "done fallback\n"

        f.ga._vision_caller = _fallback_vision

        # Step 1: Partial mid-sentence inputTranscription (finished=False) starts read-only `ahead` preflight
        r_pre = spec.feed_partial("帮我点击屏幕中间的确认图标", finished=False, new_turn=True)
        self.assertEqual(r_pre["action"], "ignored")
        self.assertTrue(r_pre.get("ahead_started"))
        self.assertEqual(capture_calls["n"], 1)
        self.assertEqual(warm_calls["n"], 1)
        # CRITICAL: ZERO desktop inputs executed during `ahead` preflight!
        self.assertEqual(f.inputs, [])
        self.assertTrue(spec.has_active_ahead())

        # Step 2: Live formally dispatches operate_desktop -> `go_ahead()` reuses BOTH frame & warm plan!
        res = f.ga.run_goal("帮我点击屏幕中间的确认图标", scope="window")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["status"], "done")
        self.assertEqual(capture_calls["n"], 1, "Round 1 MUST reuse `ahead` frame instead of re-capturing!")
        self.assertEqual(vision_calls["n"], 0, "Round 1 MUST reuse `ahead` buffered vision reply!")
        self.assertEqual(f.inputs, ["click_at"], "Buffered step executes normally through full safety pipeline!")
        self.assertEqual(spec.snapshot()["ahead_hits"], 1)
        self.assertEqual(spec.snapshot()["ahead_frame_reused"], 1)
        self.assertEqual(spec.snapshot()["ahead_plan_reused"], 1)
        self.assertEqual(f.ga.snapshot()["stats"]["ahead_frame_reused"], 1)
        self.assertEqual(f.ga.snapshot()["stats"]["ahead_plan_reused"], 1)
        self.assertFalse(spec.has_active_ahead())
        # Transferred raw_image was closed cleanly after Round 1!
        self.assertEqual(len(raw_images_created), 1)
        with self.assertRaises(ValueError):
            _ = raw_images_created[0].im

    def test_ahead_discarded_and_ram_freed_on_chitchat_stop_window_switch_ttl_and_revoke(self):
        f = Fixture()
        active_hwnd = [int(f.window()["hwnd"])]
        raw_created = []

        real_sv = sf.ScreenVisionManager(
            window_provider=lambda: [{**f.window(), "hwnd": active_hwnd[0]}],
            grabber=lambda *a, **kw: _make_scene(),
        )

        class _TrackedSV:
            @property
            def screen_vision_enabled(self):
                return real_sv.screen_vision_enabled

            def capture(self, **kw):
                cap = real_sv.capture(**kw)
                if cap.get("raw_image") is not None:
                    raw_created.append(cap["raw_image"])
                return cap

        tsv = _TrackedSV()
        spec = SpeculativeEarlyActManager(
            desktop_actions=f.dc,
            config_path=None,
            is_gemini_live_active=lambda: True,
            sync_exec=True,
            screen_vision=tsv,
            get_gui_epoch=lambda: f.ga._abort_epoch,
            get_current_hwnd=lambda: active_hwnd[0],
            ahead_ttl_s=0.25,
        )

        # 1) Pure chitchat NEVER starts ahead
        self.assertFalse(detect_ahead_visual_intent("你好呀")[0])
        r_chat = spec.feed_partial("你好呀", finished=True, new_turn=True)
        self.assertFalse(r_chat.get("ahead_started", False))
        self.assertEqual(len(raw_created), 0)

        # 2) Partial visual intent -> turnComplete without operate_desktop (chitchat false alarm) -> silent discard & close!
        spec.feed_partial("帮我查一下今天的页面数据", finished=False, new_turn=True)
        self.assertTrue(spec.has_active_ahead())
        self.assertEqual(len(raw_created), 1)
        spec.reset_turn(preserve_unverified=True)
        self.assertFalse(spec.has_active_ahead())
        with self.assertRaises(ValueError):
            _ = raw_created[-1].im

        # 3) Negation mid-sentence -> discards ahead & frees raw_image
        spec.feed_partial("帮我点开这个页面", finished=False, new_turn=True)
        self.assertTrue(spec.has_active_ahead())
        spec.feed_partial("帮我点开这个页面算了别点了", finished=False)
        self.assertFalse(spec.has_active_ahead())
        with self.assertRaises(ValueError):
            _ = raw_created[-1].im

        # 4) Emergency stop -> discards ahead & frees raw_image
        spec.feed_partial("帮我往下翻页看看", finished=False, new_turn=True)
        self.assertTrue(spec.has_active_ahead())
        spec.emergency_stop(reason="user_stop")
        self.assertFalse(spec.has_active_ahead())
        with self.assertRaises(ValueError):
            _ = raw_created[-1].im
        spec.clear_emergency_stop()

        # 5) Window switched before go_ahead -> rejected, discarded & freed!
        spec.feed_partial("帮我点击搜索框", finished=False, new_turn=True)
        self.assertTrue(spec.has_active_ahead())
        active_hwnd[0] = 99999  # User switched to another window!
        hit_sw = spec.go_ahead(goal="帮我点击搜索框", scope="window", current_hwnd=99999)
        self.assertIsNone(hit_sw)
        self.assertFalse(spec.has_active_ahead())
        with self.assertRaises(ValueError):
            _ = raw_created[-1].im

        # 6) TTL expiry -> rejected, discarded & freed!
        spec.feed_partial("帮我滚动页面", finished=False, new_turn=True)
        self.assertTrue(spec.has_active_ahead())
        time.sleep(0.30)
        hit_ttl = spec.go_ahead(goal="帮我滚动页面", scope="window", current_hwnd=active_hwnd[0])
        self.assertIsNone(hit_ttl)
        with self.assertRaises(ValueError):
            _ = raw_created[-1].im

        # 7) Revoking screen_vision blocks new ahead preflights
        real_sv.update_settings(screen_vision_enabled=False)
        before_cnt = len(raw_created)
        spec.feed_partial("帮我看看屏幕内容", finished=False, new_turn=True)
        self.assertEqual(len(raw_created), before_cnt)
        # ZERO real desktop inputs across all discard scenarios!
        self.assertEqual(f.inputs, [])
        self.assertGreaterEqual(spec.snapshot()["ahead_discarded"], 5)
        spec.close()


class P2CooldownBackoffAndHedgeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(isolated())
        cls.enterClassContext(patch.object(da, "_user32", None, create=True))
        cls.enterClassContext(patch.object(gui, "open_abortable_http", side_effect=AssertionError("transport")))

    def test_429_short_stepped_backoff_30_60_120_and_reset_on_recovery(self):
        # Verify production defaults converged from 600s down to 30s -> 60s -> 120s
        self.assertEqual(gui.DEFAULT_PRIMARY_429_COOLDOWN_STEPS_S, (30.0, 60.0, 120.0))
        self.assertEqual(gui.DEFAULT_PRIMARY_429_COOLDOWN_S, 30.0)

        f = Fixture()
        should_429 = [True]
        seen_models = []

        def _vision(**kw):
            m = kw["model"]
            seen_models.append(m)
            if m == "gemini-3-flash-preview" and should_429[0]:
                raise HTTPStatusError(429, "RESOURCE_EXHAUSTED")
            return "done ok\n"

        ga = gui.GuiAgentManager(
            desktop_actions=f.dc,
            screen_vision=f,
            allow_external=False,
            enable_fast_path=False,
            vision_caller=_vision,
            primary_429_cooldown_steps_s=(0.06, 0.14, 0.24),
            hedge_ms=0,
        )

        # 1st 429 -> step 1 (0.06s)
        r1 = ga.run_goal("第1次429", scope="window")
        self.assertTrue(r1["ok"])
        s1 = ga.snapshot()
        self.assertEqual(s1["primary_429_consecutive"], 1)
        self.assertAlmostEqual(s1["primary_cooldown_window_s"], 0.06, places=2)

        # Inside step 1 cooldown -> primary skipped directly to fallback
        seen_models.clear()
        r_skip = ga.run_goal("冷却中跳过主模型", scope="window")
        self.assertTrue(r_skip["ok"])
        self.assertEqual(seen_models, ["gemini-3.5-flash-lite"])

        # After step 1 expires -> 2nd consecutive 429 escalates to step 2 (0.14s)
        time.sleep(0.09)
        r2 = ga.run_goal("第2次429", scope="window")
        self.assertTrue(r2["ok"])
        s2 = ga.snapshot()
        self.assertEqual(s2["primary_429_consecutive"], 2)
        self.assertAlmostEqual(s2["primary_cooldown_window_s"], 0.14, places=2)

        # After step 2 expires -> 3rd consecutive 429 escalates to step 3 cap (0.24s)
        time.sleep(0.17)
        r3 = ga.run_goal("第3次429", scope="window")
        self.assertTrue(r3["ok"])
        s3 = ga.snapshot()
        self.assertEqual(s3["primary_429_consecutive"], 3)
        self.assertAlmostEqual(s3["primary_cooldown_window_s"], 0.24, places=2)

        # Wait for step 3 expiry -> primary recovers -> consecutive counter resets to 0!
        time.sleep(0.27)
        should_429[0] = False
        seen_models.clear()
        r4 = ga.run_goal("主模型恢复", scope="window")
        self.assertTrue(r4["ok"])
        self.assertEqual(seen_models, ["gemini-3-flash-preview"])
        s4 = ga.snapshot()
        self.assertEqual(s4["primary_429_consecutive"], 0)
        self.assertFalse(s4["primary_cooldown_active"])

        # Subsequent isolated 429 starts back at step 1 (0.06s), NOT stuck at cap!
        should_429[0] = True
        r5 = ga.run_goal("恢复后偶发429", scope="window")
        self.assertTrue(r5["ok"])
        s5 = ga.snapshot()
        self.assertEqual(s5["primary_429_consecutive"], 1)
        self.assertAlmostEqual(s5["primary_cooldown_window_s"], 0.06, places=2)

    def test_vision_hedge_ms_zero_extra_when_fast_and_wins_on_stalled_primary(self):
        self.assertGreaterEqual(gui.DEFAULT_VISION_HEDGE_MS, 2500)
        self.assertLessEqual(gui.DEFAULT_VISION_HEDGE_MS, 3000)

        # 1) Fast primary (< hedge_ms): ZERO hedge fired, 1 request only
        f_fast = Fixture()
        calls_fast = []
        ga_fast = gui.GuiAgentManager(
            desktop_actions=f_fast.dc,
            screen_vision=f_fast,
            allow_external=False,
            enable_fast_path=False,
            vision_caller=lambda **kw: (calls_fast.append(kw["model"]), "done 快速返回\n")[1],
            hedge_ms=200,
        )
        r_fast = ga_fast.run_goal("快速首包测试", scope="window")
        self.assertTrue(r_fast["ok"])
        self.assertEqual(calls_fast, ["gemini-3-flash-preview"])
        self.assertEqual(ga_fast.snapshot()["stats"]["vision_hedge_fired"], 0)
        self.assertEqual(ga_fast.snapshot()["stats"]["vision_hedge_wins"], 0)

        # 2) Stalled primary (> hedge_ms): hedge fires to fallback, wins & executes action EXACTLY ONCE!
        f_slow = Fixture()
        calls_slow = []
        release_primary = threading.Event()

        def _slow_primary_vision(**kw):
            m = kw["model"]
            calls_slow.append(m)
            if m == "gemini-3-flash-preview":
                release_primary.wait(timeout=1.0)
                return "click 200 200 迟到点击\ndone slow\n"
            return "click 500 500 对冲快点击\ndone 对冲胜出\n"

        ga_slow = gui.GuiAgentManager(
            desktop_actions=f_slow.dc,
            screen_vision=f_slow,
            allow_external=False,
            enable_fast_path=False,
            vision_caller=_slow_primary_vision,
            hedge_ms=40,
        )
        t0 = time.monotonic()
        r_slow = ga_slow.run_goal("首包长尾对冲测试", scope="window")
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        release_primary.set()
        self.assertTrue(r_slow["ok"], r_slow)
        self.assertEqual(r_slow["model_used"], "gemini-3.5-flash-lite")
        self.assertEqual(calls_slow, ["gemini-3-flash-preview", "gemini-3.5-flash-lite"])
        # Action executed strictly ONCE (never duplicated by the losing primary!)
        self.assertEqual(f_slow.inputs, ["click_at"])
        self.assertLess(elapsed_ms, 500.0, f"Hedge should win rapidly without waiting for stalled primary: {elapsed_ms:.1f}ms")
        st = ga_slow.snapshot()["stats"]
        self.assertEqual(st["vision_hedge_fired"], 1)
        self.assertEqual(st["vision_hedge_wins"], 1)

    def test_vision_hedge_ms_cancels_stalled_http_primary_abort_token(self):
        f = Fixture()
        ga = gui.GuiAgentManager(
            desktop_actions=f.dc,
            screen_vision=f,
            allow_external=False,
            enable_fast_path=False,
            hedge_ms=40,
        )
        ga.config.base_url = URL
        ga._resolve_api_key = lambda **kw: ("", "none")

        primary_aborted = threading.Event()
        endpoints_seen = []

        def _fake_http(endpoint, *, body, headers, abort_token=None, **kw):
            endpoints_seen.append(endpoint)
            if "gemini-3-flash-preview" in endpoint:
                # Stall until child AbortToken is cancelled by hedge winner!
                if abort_token is not None:
                    abort_token.register(primary_aborted.set)
                primary_aborted.wait(timeout=1.5)
                raise gui.RequestAbortedError("hedge_lost")
            data = {"candidates": [{"content": {"parts": [{"text": "done HTTP对冲成功\n"}]}}]}
            resp = Reply(("data: " + json.dumps(data, ensure_ascii=False) + "\n").encode("utf-8"))
            return None, resp, resp.close

        with patch.object(gui, "open_abortable_http", _fake_http):
            res = ga.run_goal("HTTP首包对冲取消测试", scope="window")

        self.assertTrue(res["ok"], res)
        self.assertEqual(res["model_used"], "gemini-3.5-flash-lite")
        self.assertTrue(primary_aborted.wait(timeout=1.0), "Losing primary HTTP AbortToken MUST be cancelled!")
        self.assertEqual(len(endpoints_seen), 2)
        self.assertEqual(ga.snapshot()["stats"]["vision_hedge_wins"], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
