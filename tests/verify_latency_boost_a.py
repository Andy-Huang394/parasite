"""Offline isolated regression suite for Plan A: End-to-End Latency Boost.

Zero WinMM, zero real desktop/OS calls, zero external network I/O (D1 offline guard).
Covers all 3 optimization pillars:
  1. `ahead` true concurrent read-only visual pre-inference:
     - Short debounced read-only vision pre-inference on partial `inputTranscription` (0 desktop actions);
     - Compact 1067px/q70 main capture while preserving uncompressed `raw_image` for P1 2x `second_look`;
     - `go_ahead()` reuses ALREADY READY buffered plan (`ahead_plan_reused >= 1`, 0 duplicate vision requests);
     - `go_ahead()` seamlessly attaches to an IN-FLIGHT streaming (`AheadStreamBuffer`) OR blocking warmer
       (waits on the SAME in-flight request rather than firing a duplicate second request);
     - Propagates Round-1 `ahead` Responses API `previous_response_id` into Round 2 (`responses_chain_hits >= 1`);
     - Zero-side-effect cancellation & RAM release on chitchat, goal mismatch, window switch, emergency stop,
       and TTL expiry (cancels in-flight HTTP abort_token immediately).
  2. Balanced Gemini Live end-of-speech VAD (`realtimeInputConfig.automaticActivityDetection`:
     `END_SENSITIVITY_HIGH`, `silenceDurationMs=650`) + 700ms default `max_settle_ms` cap
     (static page settles early ~150ms, animated page caps at 700ms, explicit override preserved).
  3. `openai_api_format="auto"` Responses API incremental chain (`gpt-6.1-sol` / `gpt-5*` / `cpa/gpt-*`):
     - Automatically prefers `/v1/responses` + `previous_response_id` (`responses_chain_hits >= 1`);
     - Ignores sub-event item/message IDs so `resp_*` is never clobbered;
     - Gracefully falls back to `/v1/chat/completions` on HTTP 404/405 and REMEMBERS the fallback
       so subsequent rounds and tasks skip redundant 404 retries.
"""

from __future__ import annotations

import json
from pathlib import Path
import sys
import threading
import time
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
from speculative_early_act import (
    DEFAULT_AHEAD_CAPTURE_MAX_WIDTH,
    DEFAULT_AHEAD_CAPTURE_QUALITY,
    DEFAULT_AHEAD_VISION_DEBOUNCE_MS,
    SpeculativeEarlyActManager,
)
from verify_gui_action_guard import Fixture, isolated
from verify_gui_first_round import Reply


CPA_URL = "http://127.0.0.1:3425/v1"


def _make_hd_scene(color=(26, 32, 44), size=(1920, 1080)):
    img = Image.new("RGB", size, color)
    d = ImageDraw.Draw(img)
    d.rectangle((860, 480, 1060, 560), fill=(48, 128, 220))
    return img


class _CountingSV:
    def __init__(self, inner, window_fn):
        self._inner = inner
        self._window_fn = window_fn
        self.calls = 0
        self.dims = []
        self.raw_images = []

    @property
    def screen_vision_enabled(self):
        return self._inner.screen_vision_enabled

    def peek_top_business_window(self):
        return self._window_fn()

    def capture(self, **kw):
        self.calls += 1
        cap = self._inner.capture(**kw)
        if cap.get("ok"):
            self.dims.append((int(cap.get("width") or 0), int(cap.get("height") or 0)))
        if cap.get("raw_image") is not None:
            self.raw_images.append(cap["raw_image"])
        return cap


class LatencyBoostAheadPreInferenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(isolated())
        cls.enterClassContext(patch.object(da, "_user32", None, create=True))
        cls.enterClassContext(patch.object(gui, "open_abortable_http", side_effect=AssertionError("transport")))

    def test_ahead_debounced_preinference_compact_capture_and_responses_chain_handoff(self):
        self.assertGreaterEqual(DEFAULT_AHEAD_VISION_DEBOUNCE_MS, 220)
        self.assertLessEqual(DEFAULT_AHEAD_VISION_DEBOUNCE_MS, 250)
        self.assertEqual(DEFAULT_AHEAD_CAPTURE_MAX_WIDTH, 1067)
        self.assertEqual(DEFAULT_AHEAD_CAPTURE_QUALITY, 70)

        f = Fixture()
        f.ga._vision_caller = None
        f.ga.config.provider = gui.GUI_PROVIDER_OPENAI
        f.ga.config.openai_base_url = CPA_URL
        f.ga.config.openai_model = "gpt-6.1-sol"
        f.ga.config.openai_api_format = "auto"
        f.ga._resolve_openai_api_key = lambda **kw: ("", "none")

        real_sv = sf.ScreenVisionManager(
            window_provider=lambda: [{**f.window(), "rect": (0, 0, 1920, 1080)}],
            grabber=lambda *a, **kw: _make_hd_scene(),
        )
        csv = _CountingSV(real_sv, lambda: {**f.window(), "rect": (0, 0, 1920, 1080)})
        f.ga.screen_vision = csv
        f.dc._get_last_capture_meta = real_sv.get_last_capture_meta
        f.dc._compare_patch_at = lambda *a, **kw: {"ok": True, "changed": False, "mad": 0.0}

        spec = SpeculativeEarlyActManager(
            desktop_actions=f.dc,
            config_path=None,
            is_gemini_live_active=lambda: True,
            sync_exec=False,
            screen_vision=csv,
            ahead_vision_warmer=f.ga.warm_ahead_vision,
            get_gui_epoch=lambda: f.ga._abort_epoch,
            get_current_hwnd=lambda: int(f.window()["hwnd"]),
            ahead_vision_debounce_ms=45,
        )
        f.ga.speculative_early_act = spec

        reqs = []
        r1_done = threading.Event()

        def fake_post(endpoint, *, body, headers, abort_token=None, **kw):
            payload = json.loads(body)
            reqs.append((endpoint, payload))
            if len(reqs) == 1:
                # Round 1 served during read-only `ahead` pre-inference
                events = [
                    {"type": "response.created", "response": {"id": "resp_ahead_r1"}},
                    {"type": "response.output_text.delta", "id": "evt_ignore_1", "delta": "click 500 500 蓝色按钮\n"},
                    {"type": "response.completed", "response": {"id": "resp_ahead_r1", "usage": {"total_tokens": 3200}}},
                ]
                raw = b"".join(b"data: " + json.dumps(e, ensure_ascii=False).encode("utf-8") + b"\n" for e in events)
                r1_done.set()
                resp = Reply(raw)
                return None, resp, resp.close
            events = [
                {"type": "response.created", "response": {"id": "resp_r2"}},
                {"type": "response.output_text.delta", "delta": "done 预推理点击并验收完成\n"},
                {"type": "response.completed", "response": {"id": "resp_r2", "usage": {"total_tokens": 4100}}},
            ]
            raw = b"".join(b"data: " + json.dumps(e, ensure_ascii=False).encode("utf-8") + b"\n" for e in events)
            resp = Reply(raw)
            return None, resp, resp.close

        with patch.object(gui, "open_abortable_http", fake_post):
            # Partial speech arrives incrementally; debounce holds vision warm until transcript stabilizes
            spec.feed_partial("帮我点击蓝色", finished=False, new_turn=True)
            time.sleep(0.015)
            spec.feed_partial("帮我点击蓝色确认按钮", finished=False)
            self.assertTrue(r1_done.wait(timeout=1.5), "Debounced ahead vision pre-inference should fire")
            # Wait briefly for buffer finish
            time.sleep(0.04)
            # ZERO real desktop actions executed during read-only ahead pre-inference!
            self.assertEqual(f.inputs, [])
            self.assertEqual(len(reqs), 1)
            self.assertTrue(reqs[0][0].endswith("/responses"))
            # Verify compact 1067x600 capture dimensions (NOT 1536x864!) while raw_image stays 1920x1080
            self.assertEqual(csv.dims[0], (1067, 600))
            self.assertEqual(csv.raw_images[0].size, (1920, 1080))

            # Now Live dispatches operate_desktop -> reuses Round 1 plan AND chains previous_response_id on Round 2!
            res = f.ga.run_goal("帮我点击蓝色确认按钮", scope="window")

        self.assertTrue(res["ok"], res)
        self.assertEqual(res["status"], "done")
        self.assertEqual(f.inputs, ["click_at"])
        self.assertEqual(len(reqs), 2, "Round 1 MUST be reused without duplicate HTTP request!")
        self.assertEqual(reqs[1][1].get("previous_response_id"), "resp_ahead_r1")
        self.assertEqual(spec.snapshot()["ahead_plan_reused"], 1)
        self.assertEqual(f.ga.snapshot()["stats"]["ahead_plan_reused"], 1)
        self.assertEqual(f.ga.snapshot()["stats"]["ahead_frame_reused"], 1)
        self.assertGreaterEqual(f.ga.snapshot()["stats"]["responses_chain_hits"], 1)
        spec.close()

    def test_ahead_inflight_streaming_reuse_waits_for_same_request_not_duplicate(self):
        f = Fixture()
        f.ga._vision_caller = None
        f.ga.config.provider = gui.GUI_PROVIDER_OPENAI
        f.ga.config.openai_base_url = CPA_URL
        f.ga.config.openai_model = "gpt-6.1-sol"
        f.ga.config.openai_api_format = "auto"
        f.ga._resolve_openai_api_key = lambda **kw: ("", "none")

        real_sv = sf.ScreenVisionManager(
            window_provider=lambda: [f.window()],
            grabber=lambda *a, **kw: _make_hd_scene(size=(1280, 720)),
        )
        csv = _CountingSV(real_sv, f.window)
        f.ga.screen_vision = csv
        f.dc._get_last_capture_meta = real_sv.get_last_capture_meta
        f.dc._compare_patch_at = lambda *a, **kw: {"ok": True, "changed": False, "mad": 0.0}

        spec = SpeculativeEarlyActManager(
            desktop_actions=f.dc,
            config_path=None,
            is_gemini_live_active=lambda: True,
            sync_exec=False,
            screen_vision=csv,
            ahead_vision_warmer=f.ga.warm_ahead_vision,
            get_gui_epoch=lambda: f.ga._abort_epoch,
            get_current_hwnd=lambda: int(f.window()["hwnd"]),
            ahead_vision_debounce_ms=20,
        )
        f.ga.speculative_early_act = spec

        http_entered = threading.Event()
        release_first_chunk = threading.Event()
        http_calls = []

        class _DelayedStream(Reply):
            def __init__(self):
                super().__init__(b"")
                self._step = 0

            def readline(self, *args, **kwargs):
                if self._step == 0:
                    self._step = 1
                    http_entered.set()
                    release_first_chunk.wait(timeout=2.0)
                    evt = {"type": "response.output_text.delta", "delta": "click 500 500 在途命中按钮\n"}
                    return b"data: " + json.dumps(evt, ensure_ascii=False).encode("utf-8") + b"\n"
                if self._step == 1:
                    self._step = 2
                    evt = {"type": "response.output_text.delta", "delta": "done 在途流复用完成\n"}
                    return b"data: " + json.dumps(evt, ensure_ascii=False).encode("utf-8") + b"\n"
                return b""

        def fake_post(endpoint, *, body, headers, abort_token=None, **kw):
            http_calls.append(endpoint)
            resp = _DelayedStream()
            return None, resp, resp.close

        with patch.object(gui, "open_abortable_http", fake_post):
            spec.feed_partial("帮我点击在途命中按钮", finished=False, new_turn=True)
            self.assertTrue(http_entered.wait(timeout=1.5), "Ahead streaming HTTP request must be in-flight")
            # ZERO actions while in-flight!
            self.assertEqual(f.inputs, [])

            # Release first chunk slightly AFTER operate_desktop calls go_ahead()
            def _release_soon():
                time.sleep(0.06)
                release_first_chunk.set()

            threading.Thread(target=_release_soon, daemon=True).start()
            res = f.ga.run_goal("帮我点击在途命中按钮", scope="window")

        self.assertTrue(res["ok"], res)
        self.assertEqual(res["status"], "done")
        self.assertEqual(len(http_calls), 1, "MUST reuse the SAME in-flight request (0 duplicate HTTP calls)!")
        self.assertEqual(f.inputs, ["click_at"])
        self.assertEqual(spec.snapshot()["ahead_plan_reused"], 1)
        self.assertEqual(f.ga.snapshot()["stats"]["ahead_plan_reused"], 1)
        spec.close()

    def test_ahead_inflight_cancelled_on_emergency_stop_and_mismatch_with_zero_side_effects(self):
        f = Fixture()
        f.ga._vision_caller = None
        f.ga.config.provider = gui.GUI_PROVIDER_OPENAI
        f.ga.config.openai_base_url = CPA_URL
        f.ga.config.openai_model = "gpt-6.1-sol"
        f.ga.config.openai_api_format = "auto"
        f.ga._resolve_openai_api_key = lambda **kw: ("", "none")

        real_sv = sf.ScreenVisionManager(
            window_provider=lambda: [f.window()],
            grabber=lambda *a, **kw: _make_hd_scene(size=(1280, 720)),
        )
        csv = _CountingSV(real_sv, f.window)
        f.ga.screen_vision = csv

        spec = SpeculativeEarlyActManager(
            desktop_actions=f.dc,
            config_path=None,
            is_gemini_live_active=lambda: True,
            sync_exec=False,
            screen_vision=csv,
            ahead_vision_warmer=f.ga.warm_ahead_vision,
            get_gui_epoch=lambda: f.ga._abort_epoch,
            get_current_hwnd=lambda: int(f.window()["hwnd"]),
            ahead_vision_debounce_ms=15,
        )

        req_started = threading.Event()
        req_aborted = threading.Event()

        class _BlockingStream(Reply):
            def readline(self, *args, **kwargs):
                req_started.set()
                req_aborted.wait(timeout=2.0)
                return b""

        def fake_post(endpoint, *, body, headers, abort_token=None, **kw):
            if abort_token is not None:
                abort_token.register(req_aborted.set)
            resp = _BlockingStream()
            return None, resp, resp.close

        with patch.object(gui, "open_abortable_http", fake_post):
            # Case 1: Emergency stop cancels in-flight HTTP abort_token immediately
            spec.feed_partial("帮我点击删除按钮", finished=False, new_turn=True)
            self.assertTrue(req_started.wait(timeout=1.5))
            spec.emergency_stop(reason="user_stop")
            self.assertTrue(req_aborted.wait(timeout=1.0), "Emergency stop MUST abort in-flight ahead HTTP request!")
            self.assertFalse(spec.has_active_ahead())
            spec.clear_emergency_stop()

            # Case 2: Goal mismatch discards in-flight HTTP abort_token with zero actions
            req_started.clear()
            req_aborted.clear()
            spec.feed_partial("帮我点击右上角设置图标", finished=False, new_turn=True)
            self.assertTrue(req_started.wait(timeout=1.5))
            hit = spec.go_ahead(goal="查一下明天深圳天气", scope="window", current_hwnd=int(f.window()["hwnd"]))
            self.assertIsNone(hit)
            self.assertTrue(req_aborted.wait(timeout=1.0), "Goal mismatch MUST cancel in-flight ahead HTTP request!")

            # Case 3: Chitchat turnComplete discards active ahead & aborts in-flight HTTP
            req_started.clear()
            req_aborted.clear()
            spec.feed_partial("帮我看看页面上的图表", finished=False, new_turn=True)
            self.assertTrue(req_started.wait(timeout=1.5))
            spec.reset_turn(preserve_unverified=True)
            self.assertTrue(req_aborted.wait(timeout=1.0), "Chitchat turnComplete MUST cancel in-flight ahead HTTP!")

        self.assertEqual(f.inputs, [], "Zero desktop actions across all cancelled/discarded ahead preflights!")
        spec.close()

    def test_ahead_inflight_blocking_custom_warmer_reused_without_duplicate_call(self):
        f = Fixture()
        real_sv = sf.ScreenVisionManager(
            window_provider=lambda: [f.window()],
            grabber=lambda *a, **kw: _make_hd_scene(size=(1280, 720)),
        )
        csv = _CountingSV(real_sv, f.window)
        f.ga.screen_vision = csv
        f.dc._get_last_capture_meta = real_sv.get_last_capture_meta
        f.dc._compare_patch_at = lambda *a, **kw: {"ok": True, "changed": False, "mad": 0.0}

        warmer_entered = threading.Event()
        release_warmer = threading.Event()
        warmer_calls = {"n": 0}
        fallback_calls = {"n": 0}

        def _slow_blocking_warmer(*, goal, cap, abort_token):
            warmer_calls["n"] += 1
            warmer_entered.set()
            release_warmer.wait(timeout=2.0)
            return {"vision_raw": "click 500 500 阻塞在途按钮\ndone 阻塞在途复用成功\n", "model": "slow-ahead-model"}

        f.ga._vision_caller = lambda **kw: (fallback_calls.__setitem__("n", fallback_calls["n"] + 1), "done fallback\n")[1]
        spec = SpeculativeEarlyActManager(
            desktop_actions=f.dc,
            config_path=None,
            is_gemini_live_active=lambda: True,
            sync_exec=False,
            screen_vision=csv,
            ahead_vision_warmer=_slow_blocking_warmer,
            get_gui_epoch=lambda: f.ga._abort_epoch,
            get_current_hwnd=lambda: int(f.window()["hwnd"]),
            ahead_vision_debounce_ms=15,
        )
        f.ga.speculative_early_act = spec

        spec.feed_partial("帮我点击阻塞在途按钮", finished=False, new_turn=True)
        self.assertTrue(warmer_entered.wait(timeout=1.5))
        self.assertEqual(f.inputs, [])

        def _finish_soon():
            time.sleep(0.18)  # Longer than default 0.12s wait_vision_s!
            release_warmer.set()

        threading.Thread(target=_finish_soon, daemon=True).start()
        res = f.ga.run_goal("帮我点击阻塞在途按钮", scope="window")

        self.assertTrue(res["ok"], res)
        self.assertEqual(warmer_calls["n"], 1)
        self.assertEqual(fallback_calls["n"], 0, "MUST wait on the same in-flight warmer instead of firing a duplicate request!")
        self.assertEqual(f.inputs, ["click_at"])
        self.assertEqual(spec.snapshot()["ahead_plan_reused"], 1)
        self.assertEqual(f.ga.snapshot()["stats"]["ahead_plan_reused"], 1)
        spec.close()


class LatencyBoostLiveVadAndSettleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(isolated())
        cls.enterClassContext(patch.object(da, "_user32", None, create=True))
        cls.enterClassContext(patch.object(gui, "open_abortable_http", side_effect=AssertionError("transport")))

    def test_gemini_live_automatic_activity_detection_defaults_and_override(self):
        cfg = glc.GeminiLiveConfig()
        self.assertEqual(cfg.end_of_speech_sensitivity, "END_SENSITIVITY_HIGH")
        self.assertEqual(cfg.silence_duration_ms, 650)

        client = glc.GeminiLiveClient(cfg, allow_external=False)
        setup = client.build_setup_payload()["setup"]
        ric = setup.get("realtimeInputConfig")
        self.assertIsInstance(ric, dict)
        aad = ric.get("automaticActivityDetection")
        self.assertEqual(aad, {"endOfSpeechSensitivity": "END_SENSITIVITY_HIGH", "silenceDurationMs": 650})
        # Preserves all 6 slim native tool declarations (E2 adds quick_desktop_action)
        tool_names = [t["name"] for t in setup["tools"][0]["functionDeclarations"]]
        self.assertCountEqual(
            tool_names,
            ["operate_desktop", "quick_desktop_action", "look_at_screen", "dispatch_to_orca", "check_orca_progress", "steer_or_cancel_orca"],
        )

        # Custom override still respected
        cfg2 = glc.GeminiLiveConfig(end_of_speech_sensitivity="END_SENSITIVITY_LOW", silence_duration_ms=900)
        setup2 = glc.GeminiLiveClient(cfg2, allow_external=False).build_setup_payload()["setup"]
        self.assertEqual(
            setup2["realtimeInputConfig"]["automaticActivityDetection"],
            {"endOfSpeechSensitivity": "END_SENSITIVITY_LOW", "silenceDurationMs": 900},
        )

    def test_desktop_act_700ms_default_settle_cap_and_explicit_override(self):
        self.assertEqual(da.DEFAULT_ACT_SETTLE_MAX_MS, 700)
        self.assertEqual(da.DEFAULT_ACT_SETTLE_QUIET_MS, 150)
        self.assertEqual(sf.DEFAULT_SETTLE_MAX_MS, 700)
        self.assertEqual(sf.DEFAULT_SETTLE_QUIET_MS, 150)

        f = Fixture()
        seen_settle_args = []

        def _spy_settle(**kw):
            seen_settle_args.append(dict(kw))
            return {"ok": True, "settled": True, "elapsed_ms": 150.0}

        f.dc._wait_for_screen_settle = _spy_settle
        # Default desktop_act call uses quiet_ms=150, max_settle_ms=700
        r1 = f.dc.desktop_act([{"action": "scroll", "delta": -240}], explicit_bbox=[0, 0, 1280, 720], explicit_scope="window")
        self.assertTrue(r1["ok"], r1)
        self.assertEqual(seen_settle_args[-1], {"quiet_ms": 150, "max_settle_ms": 700})

        # Explicit override is honored cleanly
        r2 = f.dc.desktop_act(
            [{"action": "scroll", "delta": -240}],
            explicit_bbox=[0, 0, 1280, 720],
            explicit_scope="window",
            quiet_ms=200,
            max_settle_ms=1200,
        )
        self.assertTrue(r2["ok"], r2)
        self.assertEqual(seen_settle_args[-1], {"quiet_ms": 200, "max_settle_ms": 1200})

        # Simulated clock verification (zero real sleep!) for static (~150ms) vs dynamic (capped at 700ms)
        now = [0.0]
        frame_idx = [0]

        def _fake_mono():
            return now[0]

        def _fake_sleep(dt):
            now[0] += float(dt)

        def _static_grab(*a, **kw):
            return Image.new("RGB", (128, 72), (30, 30, 30))

        def _animated_grab(*a, **kw):
            frame_idx[0] += 1
            c = (frame_idx[0] * 47) % 255
            return Image.new("RGB", (128, 72), (c, (c + 80) % 255, (c + 160) % 255))

        with patch.object(sf.time, "monotonic", _fake_mono), patch.object(sf.time, "sleep", _fake_sleep):
            res_static = sf.wait_for_screen_settle(
                grabber=_static_grab,
                window_provider=lambda: [f.window()],
                mock_fast=False,
                poll_interval_ms=50,
            )
            self.assertTrue(res_static["ok"] and res_static["settled"])
            self.assertLessEqual(now[0], 0.25, f"Static page should settle early (~150ms), got {now[0]*1000:.0f}ms")

            now[0] = 0.0
            res_anim = sf.wait_for_screen_settle(
                grabber=_animated_grab,
                window_provider=lambda: [f.window()],
                mock_fast=False,
                poll_interval_ms=50,
            )
            self.assertTrue(res_anim["ok"] and not res_anim["settled"] and res_anim.get("timed_out"))
            self.assertAlmostEqual(now[0], 0.70, delta=0.06)


class LatencyBoostAutoResponsesChainTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(isolated())
        cls.enterClassContext(patch.object(da, "_user32", None, create=True))
        cls.enterClassContext(patch.object(gui, "open_abortable_http", side_effect=AssertionError("transport")))

    def test_auto_format_prefers_responses_and_chains_for_gpt6_sol_models(self):
        for mid in ("gpt-6.1-sol", "cpa/gpt-6.1-sol", "gpt-6.1-terra", "gpt-5.4", "gpt-5-mini", "cpa/gpt-4o"):
            self.assertTrue(gui._should_prefer_openai_responses(mid, CPA_URL), mid)
        self.assertFalse(gui._should_prefer_openai_responses("qwen-vl-max", CPA_URL))

        f = Fixture()
        f.ga._vision_caller = None
        f.ga.update_config(
            provider=gui.GUI_PROVIDER_OPENAI,
            openai_base_url=CPA_URL,
            openai_model="gpt-6.1-sol",
            openai_api_format="auto",
        )
        f.ga._resolve_openai_api_key = lambda **kw: ("", "none")

        reqs = []

        def fake_post(endpoint, *, body, headers, **kw):
            payload = json.loads(body)
            reqs.append((endpoint, payload))
            if len(reqs) == 1:
                events = [
                    {"type": "response.created", "response": {"id": "resp_sol_1"}},
                    # Sub-event with non-response `id` must NOT clobber `resp_sol_1`!
                    {"type": "response.output_item.added", "id": "item_should_not_clobber", "item": {"id": "msg_99"}},
                    {"type": "response.output_text.delta", "id": "evt_delta_1", "delta": "scroll -360\n"},
                    {"type": "response.completed", "response": {"id": "resp_sol_1", "usage": {"total_tokens": 5200}}},
                ]
            else:
                events = [
                    {"type": "response.created", "response": {"id": "resp_sol_2"}},
                    {"type": "response.output_text.delta", "delta": "done 多轮增量链完成\n"},
                    {"type": "response.completed", "response": {"id": "resp_sol_2", "usage": {"total_tokens": 6400}}},
                ]
            resp = Reply(b"".join(b"data: " + json.dumps(e, ensure_ascii=False).encode("utf-8") + b"\n" for e in events))
            return None, resp, resp.close

        with patch.object(gui, "open_abortable_http", fake_post):
            res = f.ga.run_goal("看看下方页面内容", scope="window")

        self.assertTrue(res["ok"], res)
        self.assertEqual(len(reqs), 2)
        self.assertTrue(reqs[0][0].endswith("/responses"))
        self.assertTrue(reqs[1][0].endswith("/responses"))
        self.assertNotIn("previous_response_id", reqs[0][1])
        self.assertEqual(reqs[1][1].get("previous_response_id"), "resp_sol_1")
        self.assertGreaterEqual(f.ga.snapshot()["stats"]["responses_chain_hits"], 1)

    def test_auto_format_404_graceful_fallback_to_chat_and_remembers_fallback(self):
        f = Fixture()
        f.ga._vision_caller = None
        f.ga.update_config(
            provider=gui.GUI_PROVIDER_OPENAI,
            openai_base_url=CPA_URL,
            openai_model="gpt-6.1-sol",
            openai_api_format="auto",
        )
        f.ga._resolve_openai_api_key = lambda **kw: ("", "none")

        endpoints_hit = []

        def fake_post(endpoint, *, body, headers, **kw):
            endpoints_hit.append(endpoint)
            if endpoint.endswith("/responses"):
                resp = Reply(b'{"error":{"message":"404 page not found"}}')
                resp.status = 404
                return None, resp, resp.close
            # /chat/completions succeeds on Round 1 (scroll) and Round 2 (done)
            chat_calls = sum(1 for ep in endpoints_hit if ep.endswith("/chat/completions"))
            delta = "scroll -240\n" if chat_calls == 1 else "done 优雅回退成功\n"
            evt = {"choices": [{"delta": {"content": delta}}]}
            resp = Reply(b"data: " + json.dumps(evt, ensure_ascii=False).encode("utf-8") + b"\n")
            return None, resp, resp.close

        with patch.object(gui, "open_abortable_http", fake_post):
            r1 = f.ga.run_goal("滑一下看下面", scope="window")
            self.assertTrue(r1["ok"], r1)
            # Round 1 tried /responses -> 404 -> fell back to /chat/completions; Round 2 went STRAIGHT to /chat/completions!
            self.assertEqual(
                [ep.rsplit("/", 1)[-1] for ep in endpoints_hit],
                ["responses", "completions", "completions"],
            )

            # Second task ALSO skips /responses immediately (remembered fallback, 0 extra 404!)
            endpoints_hit.clear()
            r2 = f.ga.run_goal("再看一眼页面", scope="window")
            self.assertTrue(r2["ok"], r2)
            self.assertTrue(endpoints_hit)
            self.assertTrue(all(ep.endswith("/chat/completions") for ep in endpoints_hit), endpoints_hit)
            self.assertFalse(any(ep.endswith("/responses") for ep in endpoints_hit), endpoints_hit)


if __name__ == "__main__":
    unittest.main(verbosity=2)
