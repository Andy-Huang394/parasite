"""Offline isolated verification suite for item 261:
  1. Gemini Live silenceDurationMs == 650 + prompt constraint for carrying full filter/quantity conditions.
  2. Mid-task supplement `steer_message` semantic merge, dynamic plan budget upgrade (6 -> 12 rounds / 60s),
     and premature `done` prevention while running a shallow search task.
  3. Screening/recommendation long-task complex plan recognition (`_is_complex_plan_goal`) +
     blocking shallow search-page-only `done` until concrete `@note` candidates are extracted.
  4. Top '正在监控' capsule visual feedback for `ahead` preflight ('正在监控 · 抢跑预热') and
     `speculative_early_act` / `ahead_plan_reused` hits ('正在监控 · 抢跑命中'), with strict
     `WDA_EXCLUDEFROMCAPTURE` and headless zero-popup guarantees.
  5. Strict prompt & Live setup byte budgets (stream < 3716B, Live setup <= 16384B, tools <= 9000B).

D1 Offline Guard: ZERO WinMM, ZERO real desktop/Win32 windows, ZERO external network I/O.
"""

from __future__ import annotations

import json
from pathlib import Path
import sys
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PIL import Image

PROJECT_DIR = Path(__file__).resolve().parents[1]
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))
TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

import desktop_actions as da
import gemini_live_client as glc
import gui_agent as gui
import relay_bridge as rb
import screen_frames as sf
import screen_overlay as so
from speculative_early_act import SpeculativeEarlyActManager
from verify_gui_action_guard import Fixture, isolated
from verify_gui_user_control import live


def _make_scene(color=(26, 34, 46), size=(1280, 720)):
    return Image.new("RGB", size, color)


class LongTaskSteerAndAheadVisTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(isolated())
        cls.enterClassContext(patch.object(da, "_user32", None, create=True))
        cls.enterClassContext(patch.object(so, "_user32", None, create=True))
        cls.enterClassContext(patch.object(gui, "open_abortable_http", side_effect=AssertionError("transport")))

    def test_01_silence_duration_650_and_strict_payload_budgets(self):
        self.assertEqual(glc.DEFAULT_GEMINI_LIVE_SILENCE_DURATION_MS, 650)
        cfg = glc.GeminiLiveConfig()
        self.assertEqual(cfg.silence_duration_ms, 650)
        self.assertEqual(cfg.end_of_speech_sensitivity, "END_SENSITIVITY_HIGH")

        client = glc.GeminiLiveClient(cfg, allow_external=False)
        payload = client.build_setup_payload()
        setup = payload["setup"]
        aad = setup["realtimeInputConfig"]["automaticActivityDetection"]
        self.assertEqual(aad["silenceDurationMs"], 650)
        self.assertEqual(aad["endOfSpeechSensitivity"], "END_SENSITIVITY_HIGH")

        # Prompt carries concise requirement to include quantity/filter constraints & complexity='plan'
        self.assertIn("找出5部可选电影", glc.GEMINI_LIVE_SYSTEM_PROMPT)
        self.assertIn("complexity='plan'", glc.GEMINI_LIVE_SYSTEM_PROMPT)

        # Strict D4 / Live payload byte budgets
        stream_bytes = len(gui.GUI_AGENT_STREAM_SYSTEM_PROMPT.encode("utf-8"))
        setup_bytes = len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        tools_bytes = len(json.dumps(setup.get("tools", []), ensure_ascii=False).encode("utf-8"))

        self.assertLess(stream_bytes, 3716, f"Stream prompt exceeded 3716B budget: {stream_bytes}B")
        self.assertLessEqual(setup_bytes, 16384, f"Live setup exceeded 16384B budget: {setup_bytes}B")
        self.assertLessEqual(tools_bytes, 9000, f"Live tools exceeded 9000B budget: {tools_bytes}B")

    def test_02_mid_task_steer_merges_constraints_upgrades_plan_budget_and_blocks_premature_done(self):
        f = Fixture()
        f.ga.config.max_rounds = 6
        f.ga.config.timeout_s = 25.0
        b = live(f)

        entered_r1 = threading.Event()
        steered_evt = threading.Event()
        prompts_seen = []
        round_calls = {"n": 0}
        events_seen = []
        f.ga._on_event = lambda evt: events_seen.append(dict(evt))

        def fake_vision(**kw):
            round_calls["n"] += 1
            prompts_seen.append(kw["prompt_text"])
            if round_calls["n"] == 1:
                entered_r1.set()
                assert steered_evt.wait(2.5), "mid-task steer never arrived"
                # Model tries to prematurely declare done after only opening the search page
                return "done 已打开最近上映电影的搜索页面\n"
            if round_calls["n"] == 2:
                # Even after draining steer into Round 2, model still attempts shallow done without @note!
                return "done 已打开搜索列表页\n"
            if round_calls["n"] == 3:
                return (
                    "@note 1.《星际归途》8.8分 科幻冒险\n"
                    "@note 2.《山河故人》8.5分 剧情口碑佳\n"
                    "@note 3.《午夜喜剧人》8.1分 轻松喜剧\n"
                    "@note 4.《深海谜案》8.4分 悬疑推理\n"
                    "@note 5.《春日漫游》8.2分 治愈文艺\n"
                    "done 为你筛选出5部近期可选电影：《星际归途》(8.8分)、《山河故人》(8.5分)、《午夜喜剧人》(8.1分)、《深海谜案》(8.4分)、《春日漫游》(8.2分)。\n"
                )
            return "done unexpected\n"

        f.ga._vision_caller = fake_vision
        result_holder = {}

        def _worker():
            result_holder["res"] = f.ga.run_goal("搜索最近上映的电影", scope="window")

        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        self.assertTrue(entered_r1.wait(2.0))

        # Initially shallow search task is NOT deep plan; mid-task supplement arrives via voice transcription
        abort_before = f.ga._abort_epoch
        b.hear("帮我找出可选的5部电影", final=True)
        self.assertEqual(f.ga._abort_epoch, abort_before, "Supplement steer must NOT abort active task")
        steered_evt.set()

        t.join(timeout=4.0)
        self.assertFalse(t.is_alive())
        res = result_holder["res"]
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["status"], "done")
        self.assertEqual(res["rounds"], 3, "Both Round 1 late-steer done and Round 2 shallow done must be blocked")
        self.assertEqual(res["max_rounds"], 12, "Budget must dynamically upgrade from 6 to 12 rounds")
        self.assertTrue(res["deep_plan"], "Task must dynamically upgrade to deep_plan")
        self.assertTrue(res.get("steer_upgraded_plan"))
        self.assertIn("帮我找出可选的5部电影", res["steer_messages"])
        self.assertIn("帮我找出可选的5部电影", res.get("merged_goal", ""))
        self.assertEqual(len(res["working_notes"]), 5)

        # Round 2 prompt received merged goal + upgraded 12-round budget + no-premature-done constraint
        self.assertIn("第 2/12 轮", prompts_seen[1])
        self.assertIn("帮我找出可选的5部电影", prompts_seen[1])
        self.assertIn("筛选推荐深度规划", prompts_seen[1])
        self.assertIn("未满足全部新要求前严禁提前 done", prompts_seen[1])
        # Round 3 prompt received premature-done warning after Round 2 shallow done was blocked
        self.assertIn("禁止提前 done", prompts_seen[2])

        # Also verify secondary `operate_desktop` supplement ("帮我找出可选的5部电影" / "还要看下评分")
        # routes to lossless steer instead of killing the active task!
        self.assertTrue(
            rb._is_steer_goal_for_active_task("帮我找出可选的5部电影", "搜索最近上映的电影", {}),
        )
        self.assertTrue(
            rb._is_steer_goal_for_active_task("还要看下评分", "搜索最近上映的电影", {}),
        )
        self.assertFalse(
            rb._is_steer_goal_for_active_task("打开记事本写一段备忘", "搜索最近上映的电影", {}),
        )

    def test_03_screening_recommendation_goals_hit_complex_plan_and_refuse_search_page_done(self):
        # Positive complex screening/recommendation/leisure goals
        for complex_goal in (
            "帮我找出可选的5部电影",
            "推荐几部高分喜剧电影",
            "帮我筛选3家附近评分高的餐厅",
            "对比一下这两款降噪耳机",
            "查一下云南周末旅游攻略",
            "周五下班去哪玩比较好",
            "周末看什么电影",
            "列出5个热门开源项目",
        ):
            self.assertTrue(
                gui._is_complex_plan_goal(complex_goal),
                f"Expected complex plan for: {complex_goal}",
            )
            self.assertTrue(gui._needs_deep_research_plan(complex_goal), complex_goal)

        # Simple direct goals must NOT be over-classified as complex plan
        for simple_goal in (
            "打开记事本",
            "点击右上角关闭按钮",
            "把音量调大一点",
            "搜索最近上映的电影",
        ):
            self.assertFalse(
                gui._is_complex_plan_goal(simple_goal),
                f"Expected non-complex direct goal for: {simple_goal}",
            )

        # Explicit complexity override still respected
        self.assertTrue(gui._is_complex_plan_goal("打开浏览器", complexity="plan"))
        self.assertFalse(gui._is_complex_plan_goal("帮我找出可选的5部电影", complexity="direct"))

        # End-to-end visual loop for "帮我找出可选的5部电影":
        # Starts with max_rounds=12, injects screening constraint, rejects search-page-only done, succeeds with @note!
        f = Fixture()
        f.ga.config.max_rounds = 6
        prompts = []

        def fake_vision(**kw):
            prompts.append(kw["prompt_text"])
            if len(prompts) == 1:
                return "done 已打开最近上映电影搜索列表页\n"
            return (
                "@note 《电影A》8.9分 热门科幻\n"
                "@note 《电影B》8.6分 动作大片\n"
                "@note 《电影C》8.3分 悬疑口碑\n"
                "@note 《电影D》8.1分 动画合家欢\n"
                "@note 《电影E》8.0分 喜剧解压\n"
                "done 已整理5部可选电影：《电影A》(8.9)、《电影B》(8.6)、《电影C》(8.3)、《电影D》(8.1)、《电影E》(8.0)。\n"
            )

        f.ga._vision_caller = fake_vision
        res = f.ga.run_goal("帮我找出可选的5部电影", scope="window")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["status"], "done")
        self.assertTrue(res["deep_plan"])
        self.assertEqual(res["max_rounds"], 12)
        self.assertEqual(res["rounds"], 2, "Round 1 shallow search-page done must be blocked")
        self.assertIn("第 1/12 轮", prompts[0])
        self.assertIn("筛选推荐深度规划", prompts[0])
        self.assertIn("仅打开搜索列表页绝不算完成", prompts[0])
        self.assertIn("禁止提前 done", prompts[1])
        self.assertEqual(len(res["working_notes"]), 5)

    def test_04_ahead_preflight_and_hit_update_top_capsule_with_wda_and_zero_popups(self):
        # 1) Verify ScreenOverlayManager 'ahead' mode, palette, WDA_EXCLUDEFROMCAPTURE & zero Win32 popups
        fake_user32 = Mock()
        fake_user32.CreateWindowExW.side_effect = AssertionError("No real Win32 window allowed in headless/offline tests")
        fake_user32.RegisterClassExW.side_effect = AssertionError("No Win32 class registration in headless/offline tests")

        self.assertIn("ahead", so.SKYDIVE_MODES)
        self.assertEqual(so.normalize_skydive_mode("ahead"), "ahead")
        self.assertEqual(so.normalize_skydive_mode("preflight"), "ahead")

        with patch.object(so, "_ov_user32", fake_user32):
            atm = so.MockSkydiveAtmosphereBackend()
            ov = so.ScreenOverlayManager(
                backend=so.MockOverlayBackend(),
                cursor_backend=so.MockVirtualCursorBackend(),
                atmosphere_backend=atm,
                get_screen_rect=lambda: (0, 0, 1920, 1080),
                enable_expiry_timer=False,
            )
            try:
                r_pre = ov.set_mode("ahead")
                self.assertTrue(r_pre["ok"] and r_pre["visible"])
                self.assertEqual(r_pre["mode"], "ahead")
                self.assertEqual(r_pre["text"], "正在监控 · 抢跑预热")
                self.assertTrue(r_pre["exclude_from_capture"])
                self.assertEqual(r_pre["display_affinity"], so.WDA_EXCLUDEFROMCAPTURE)

                # Distinct border frame & capsule render without Win32 windows
                raw_ahead = so.render_skydive_border_bgra(160, 90, mode="ahead", phase=0.5, opacity=1.0, glow_depth=16)
                raw_listen = so.render_skydive_border_bgra(160, 90, mode="listening", phase=0.5, opacity=1.0, glow_depth=16)
                self.assertNotEqual(raw_ahead, raw_listen)
                cap_img = so.render_status_capsule_rgba(mode="ahead", text="正在监控 · 抢跑预热", phase=0.4, opacity=1.0)
                self.assertIsNotNone(cap_img)

                r_hit = ov.set_mode("acting", "正在监控 · 抢跑命中")
                self.assertTrue(r_hit["ok"] and r_hit["visible"])
                self.assertEqual(r_hit["mode"], "acting")
                self.assertEqual(r_hit["text"], "正在监控 · 抢跑命中")
                self.assertEqual(r_hit["display_affinity"], so.WDA_EXCLUDEFROMCAPTURE)
            finally:
                ov.close()

        fake_user32.CreateWindowExW.assert_not_called()
        fake_user32.RegisterClassExW.assert_not_called()

        # 2) Verify relay_bridge wiring: ahead preflight -> "正在监控 · 抢跑预热";
        #    ahead_plan_reused / speculative_early_act hit -> "正在监控 · 抢跑命中";
        #    emergency_stop -> immediately hidden!
        f = Fixture()
        real_sv = sf.ScreenVisionManager(
            window_provider=lambda: [f.window()],
            grabber=lambda *a, **kw: _make_scene(),
        )
        f.ga.screen_vision = real_sv
        f.dc._get_last_capture_meta = real_sv.get_last_capture_meta
        f.dc._compare_patch_at = lambda *a, **kw: {"ok": True, "changed": False, "mad": 0.0}

        ov2 = so.ScreenOverlayManager(
            headless=True,
            get_screen_rect=lambda: (0, 0, 1920, 1080),
            enable_expiry_timer=False,
        )
        bridge = object.__new__(rb.VoiceCompanionBridge)
        bridge._shutdown = threading.Event()
        bridge.epoch = SimpleNamespace(lock=threading.Lock(), value=1)
        bridge.screen_overlay = ov2
        bridge.desktop_actions = f.dc
        bridge.gui_agent = f.ga
        bridge.ui_state = "idle"
        bridge.ui_phase = "live_duplex"
        bridge.continuous_mode = False
        bridge._active_live_operate = None
        bridge._live_client = SimpleNamespace(is_connected=True)
        bridge.is_gemini_live_mode = lambda: True
        bridge._record_telemetry = lambda *a, **kw: None
        bridge._append_session_log = lambda *a, **kw: None
        bridge._broadcast_json = lambda *a, **kw: None
        bridge._now_ms = lambda: 1000

        def _warm(*, goal, cap, abort_token):
            return {"vision_raw": "click 500 500 确认按钮\ndone 预飞复用完成\n", "model": "ahead-warm-model"}

        spec = SpeculativeEarlyActManager(
            desktop_actions=f.dc,
            config_path=None,
            is_gemini_live_active=lambda: True,
            sync_exec=True,
            screen_vision=real_sv,
            ahead_vision_warmer=_warm,
            get_gui_epoch=lambda: f.ga._abort_epoch,
            get_current_hwnd=lambda: int(f.window()["hwnd"]),
            on_event=bridge._on_speculative_early_act_event,
        )
        bridge.speculative_early_act = spec
        f.ga.speculative_early_act = spec
        f.ga._on_event = bridge._on_gui_agent_event

        try:
            # Step A: Listening baseline
            bridge._sync_skydive_overlay()
            self.assertEqual(ov2.snapshot()["skydive"]["mode"], "listening")
            self.assertEqual(ov2.snapshot()["skydive"]["text"], "正在监控 · 聆听中")

            # Step B: Partial speech triggers `ahead` preflight -> capsule switches to "正在监控 · 抢跑预热"!
            r_pre = spec.feed_partial("帮我点击屏幕中间的确认按钮", finished=False, new_turn=True)
            self.assertTrue(r_pre.get("ahead_started"), r_pre)
            self.assertEqual(ov2.snapshot()["skydive"]["mode"], "ahead")
            self.assertEqual(ov2.snapshot()["skydive"]["text"], "正在监控 · 抢跑预热")

            # Step C: Formal operate_desktop reuses ahead plan (`ahead_plan_reused=1`) -> "正在监控 · 抢跑命中"!
            res = f.ga.run_goal("帮我点击屏幕中间的确认按钮", scope="window")
            self.assertTrue(res["ok"], res)
            self.assertEqual(spec.snapshot()["ahead_plan_reused"], 1)
            self.assertEqual(ov2.snapshot()["skydive"]["mode"], "acting")
            self.assertEqual(ov2.snapshot()["skydive"]["text"], "正在监控 · 抢跑命中")

            # Step D: Direct speculative_early_act hit event (`status="executed"`) -> "正在监控 · 抢跑命中"!
            bridge._ahead_overlay_hit_until = 0.0
            bridge._sync_skydive_overlay()
            self.assertEqual(ov2.snapshot()["skydive"]["mode"], "listening")
            bridge._on_speculative_early_act_event(
                {"status": "executed", "action_type": "open_app", "canonical_target": "chrome", "summary": "抢跑打开 Chrome"}
            )
            self.assertEqual(ov2.snapshot()["skydive"]["mode"], "acting")
            self.assertEqual(ov2.snapshot()["skydive"]["text"], "正在监控 · 抢跑命中")

            # Step E: Emergency stop immediately clears ahead state & hides capsule
            bridge._sync_skydive_overlay(force_hide_reason="emergency_stop:test")
            self.assertFalse(ov2.snapshot()["skydive"]["visible"])
            self.assertEqual(ov2.snapshot()["skydive"]["mode"], "idle")
        finally:
            spec.close()
            ov2.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
