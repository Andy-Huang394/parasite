"""Offline isolated P1 SayHand-inspired precision, visual miss-correction, steer & context-reuse suite.

Zero WinMM, zero real desktop/OS calls, zero network I/O.
Covers:
  1. Uncompressed RAM-only `raw_image` 2x `_review_crop` (~480x270 logical region, boundary-safe),
     strict per-round/task/emergency-stop/revoke release (never persisted or leaked into evidence/audit).
  2. Multi-round on-demand `second_look` (per-step/round max 1, bounded per-task budget) + automatic
     raw-image `second_look` for small controls, top menu/toolbar zone, and 0-candidate UIA fallback.
  3. Post-click no-change detection -> hollow red cross on full frame + zoomed local red-circle crop
     in outgoing vision payload + concise miss-correction prompt hint; pre-click `insist` flag bypassing
     ONLY `patch_pixels_changed` while keeping security guards intact; UIPI elevated-window hint.
  4. True stop words (`停` / `算了` / `停止`) -> emergency_stop vs mid-task supplement/correction
     (`顺便查下赤峰` / `点右边那个` / `不用翻了直接总结`) -> thread-safe `steer_message` preserving
     `working_notes`, session window ledger, and execution progress (via both Live voice & active tool call).
  5. OpenAI Responses API single-task `previous_response_id` reuse, review isolation, graceful token/round
     compaction (drop old images, retain text & `working_notes`), and HTTP 400 unsupported fallback.
"""

from __future__ import annotations

import base64
from io import BytesIO
import json
from pathlib import Path
import sys
import threading
import unittest
from unittest.mock import patch

from PIL import Image, ImageChops

PROJECT_DIR = Path(__file__).resolve().parents[1]
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))
TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

import desktop_actions as da
import gui_agent as gui
import screen_frames as sf
from session_action_ledger import SessionActionLedger
from verify_gui_action_guard import DONE, Fixture, batch, isolated
from verify_gui_first_round import Reply, URL
from verify_gui_look_closer import Board, locate_green
from verify_gui_user_control import live


def _make_hi_res_scene(target_rect=(1200, 90, 1220, 110), size=(1920, 1080), target_color="lime"):
    img = Image.new("RGB", size, (24, 28, 36))
    img.paste(target_color, target_rect)
    return img


class RawImageBoard(Board):
    """Board variant backed by real ScreenVisionManager so `include_raw_image=True` provides uncompressed `raw_image`."""

    def __init__(
        self,
        replies,
        *,
        scene_fn=None,
        bbox=(0, 0, 1920, 1080),
        uia_result=None,
        review_fn=None,
    ):
        self._scene_fn = scene_fn or (lambda _hits: _make_hi_res_scene())
        self._uia_override = uia_result
        self.raw_seen = []
        self.extra_images_seen = []
        self.prompts_seen = []
        self.jpegs_seen = []
        super().__init__(True, "normal")
        self.bbox = bbox
        self.replies.clear()
        self.replies.extend(replies)
        self.review = review_fn
        self.screen = sf.ScreenVisionManager(
            window_provider=lambda: [self.window()],
            grabber=lambda *a, **kw: self._scene_fn(self.hits),
        )
        self.dc._compare_patch_at = lambda *a, **kw: {"ok": True, "changed": False, "mad": 0.0}

    def capture(self, **kw):
        self.frames += 1
        cap = self.screen.capture(**kw)
        self.meta = cap["capture_meta"]
        if "raw_image" in cap and cap["raw_image"] is not None:
            self.raw_seen.append(cap["raw_image"])
        return cap

    def locate(self, target, **kw):
        self.lookups.append(target)
        if self._uia_override is not None:
            return dict(self._uia_override)
        return {"ok": False, "error_code": "uia_not_found", "match_count": 0}

    def vision(self, **kw):
        if kw["meta"].get("look_closer"):
            self.requests += 1
            self.tiles.append(kw["jpeg_bytes"])
            if self.review is not None:
                return self.review(kw["jpeg_bytes"])
            return locate_green(kw["jpeg_bytes"])
        self.prompts_seen.append(kw["prompt_text"])
        self.jpegs_seen.append(kw["jpeg_bytes"])
        self.extra_images_seen.append(list(kw.get("extra_images") or []))
        return super().vision(**kw)


class P1RawImageAndSecondLookTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(isolated())
        cls.enterClassContext(patch.object(da, "_user32", None, create=True))
        cls.enterClassContext(patch.object(gui, "open_abortable_http", side_effect=AssertionError("transport")))

    def test_raw_image_2x_crop_bounds_and_immediate_release(self):
        scene = _make_hi_res_scene(target_rect=(952, 532, 968, 548), size=(1920, 1080))
        mgr = sf.ScreenVisionManager(
            window_provider=lambda: [{"hwnd": 42, "title": "HiRes", "process_name": "app.exe", "rect": (0, 0, 1920, 1080), "visible": True}],
            grabber=lambda *a, **kw: scene,
        )
        cap = mgr.capture(scope="window", trigger="gui_agent", grid_overlay=True, max_width=1067, include_raw_image=True)
        self.assertTrue(cap["ok"])
        self.assertIsNotNone(cap.get("raw_image"))
        self.assertEqual(cap["raw_image"].size, (1920, 1080))
        # Event audit log must NEVER leak raw_image or jpeg_bytes
        self.assertNotIn("raw_image", str(mgr.snapshot()))

        # Center crop: ~480x270 logical region -> 2x LANCZOS = 960x540 (high-res, grid-free!)
        tile_jpg, box, src_size, used_raw = gui._review_crop(cap, 500.0, 500.0)
        self.assertTrue(used_raw)
        self.assertEqual(src_size, (1920, 1080))
        self.assertEqual((box[2] - box[0], box[3] - box[1]), (480, 270))
        with Image.open(BytesIO(tile_jpg)) as tile:
            self.assertEqual(tile.size, (960, 540))
            # Green target is sharp and unobstructed (no red grid line drawn on raw_image)
            r, g, b = tile.getpixel((480, 270))
            self.assertGreater(g - r, 100)

        # Corner boundary safety (0, 0) and (1000, 1000)
        for cx, cy in ((0.0, 0.0), (1000.0, 1000.0), (0.0, 1000.0), (1000.0, 0.0)):
            c_jpg, c_box, c_sz, c_raw = gui._review_crop(cap, cx, cy)
            self.assertTrue(c_raw)
            self.assertEqual(c_sz, (1920, 1080))
            self.assertGreaterEqual(c_box[0], 0)
            self.assertGreaterEqual(c_box[1], 0)
            self.assertLessEqual(c_box[2], 1920)
            self.assertLessEqual(c_box[3], 1080)
            with Image.open(BytesIO(c_jpg)) as c_tile:
                self.assertGreaterEqual(c_tile.width, 64)
                self.assertGreaterEqual(c_tile.height, 64)

        cap["raw_image"].close()

        # Revoking screen vision immediately releases cached raw frame
        self.assertIsNotNone(mgr._last_frame_image)
        mgr.update_settings(screen_vision_enabled=False)
        self.assertIsNone(mgr._last_frame_image)
        self.assertIsNone(mgr._dedupe_state.get("last_frame_image"))

    def test_raw_image_released_after_each_round_and_on_emergency_stop(self):
        b = RawImageBoard(["click 500 500 点击小图标\n", "done ok\n"])
        res = b.run("点击小图标")
        self.assertTrue(res["ok"], res)
        self.assertEqual(len(b.raw_seen), 2)
        self.assertEqual(b.ga._active_raw_images, [])
        # Every ephemeral raw_image has been closed (accessing .im raises ValueError on closed PIL Image)
        for raw_img in b.raw_seen:
            with self.assertRaises(ValueError):
                _ = raw_img.im
        # Never leaked into result/evidence/audit
        self.assertNotIn("raw_image", str(res))
        self.assertNotIn("raw_image", str(b.ga.snapshot()))

        # Emergency stop mid-round immediately releases tracked raw_image AND screen_vision raw buffer
        b2 = RawImageBoard([])
        def abort_mid_vision(**kw):
            self.assertEqual(len(b2.ga._active_raw_images), 1)
            b2.ga.emergency_stop(reason="test_stop")
            self.assertEqual(b2.ga._active_raw_images, [])
            self.assertIsNone(b2.screen._last_frame_image)
            return "done never\n"
        b2.ga._vision_caller = abort_mid_vision
        r2 = b2.run("中断测试")
        self.assertEqual(r2["status"], "emergency_stopped")
        self.assertEqual(b2.ga._active_raw_images, [])
        with self.assertRaises(ValueError):
            _ = b2.raw_seen[0].im

    def test_auto_second_look_triggers_for_toolbar_small_control_and_no_uia(self):
        # 1) Top menu/toolbar region (y_norm <= 135) auto-refines coarse click onto exact 20x20 lime target
        target = (1200, 90, 1220, 110)  # center (1210, 100) -> norm (630.2, 92.6)
        scene = _make_hi_res_scene(target_rect=target, size=(1920, 1080))
        b_top = RawImageBoard(
            ["click 615 80 顶部菜单项\n", "done ok\n"],
            scene_fn=lambda _h: scene,
        )
        res_top = b_top.run("点顶部菜单项")
        self.assertTrue(res_top["ok"], res_top)
        self.assertEqual(len(b_top.tiles), 1)
        self.assertEqual(len(b_top.clicks), 1)
        cx, cy = b_top.clicks[0]
        self.assertTrue(target[0] <= cx < target[2] and target[1] <= cy < target[3], (cx, cy, target))
        self.assertEqual(b_top.ga.snapshot()["stats"]["auto_second_looks"], 1)

        # 2) Mid-screen small control reason triggers auto second_look
        mid_target = (940, 520, 960, 540)  # center (950, 530) -> norm (494.8, 490.7)
        mid_scene = _make_hi_res_scene(target_rect=mid_target, size=(1920, 1080))
        b_small = RawImageBoard(
            ["click 515 510 点击关闭图标\n", "done ok\n"],
            scene_fn=lambda _h: mid_scene,
        )
        res_small = b_small.run("点击关闭图标")
        self.assertTrue(res_small["ok"], res_small)
        self.assertEqual(len(b_small.tiles), 1)
        cx2, cy2 = b_small.clicks[0]
        self.assertTrue(mid_target[0] <= cx2 < mid_target[2] and mid_target[1] <= cy2 < mid_target[3], (cx2, cy2))

        # 3) UIA returning 0 candidates (`uia_not_found`, match_count=0) triggers auto second_look
        b_no_uia = RawImageBoard(
            ['click 515 510 目标控件 @uia {"name":"Missing"}\n', "done ok\n"],
            scene_fn=lambda _h: mid_scene,
            uia_result={"ok": False, "error_code": "uia_not_found", "match_count": 0},
        )
        res_no_uia = b_no_uia.run("点击缺失UIA控件")
        self.assertTrue(res_no_uia["ok"], res_no_uia)
        self.assertEqual(len(b_no_uia.tiles), 1)
        cx3, cy3 = b_no_uia.clicks[0]
        self.assertTrue(mid_target[0] <= cx3 < mid_target[2] and mid_target[1] <= cy3 < mid_target[3], (cx3, cy3))

        # 4) Auto second_look degrades gracefully on invalid review reply (unlike explicit look_closer which fails closed)
        b_graceful = RawImageBoard(
            ["click 500 500 点击小图标\n", "done ok\n"],
            scene_fn=lambda _h: mid_scene,
            review_fn=lambda _tile: {},
        )
        res_graceful = b_graceful.run("容错测试")
        self.assertTrue(res_graceful["ok"], res_graceful)
        self.assertEqual(len(b_graceful.clicks), 1)


class P1ClickMissOverlayAndInsistTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(isolated())
        cls.enterClassContext(patch.object(da, "_user32", None, create=True))
        cls.enterClassContext(patch.object(gui, "open_abortable_http", side_effect=AssertionError("transport")))

    def test_click_miss_generates_hollow_red_cross_and_local_red_circle_zoom(self):
        # Round 1 clicks empty spot (300, 500); screen stays unchanged -> Round 2 gets hollow red cross + zoom red circle!
        static_scene = _make_hi_res_scene(target_rect=(1200, 600, 1240, 640), size=(1920, 1080))
        b = RawImageBoard(
            ["click 300 500 点击空白\n", "done 已修正\n"],
            scene_fn=lambda _h: static_scene,
        )
        res = b.run("测试落空视觉纠偏")
        self.assertTrue(res["ok"], res)
        self.assertEqual(len(b.jpegs_seen), 2)
        self.assertEqual(b.extra_images_seen[0], [])
        self.assertEqual(len(b.extra_images_seen[1]), 1)
        self.assertIn("上次点击落空纠偏", b.prompts_seen[1])
        self.assertIn("空心红叉", b.prompts_seen[1])
        self.assertIn("红圈放大图", b.prompts_seen[1])
        self.assertEqual(b.ga.snapshot()["stats"]["click_miss_corrections"], 1)

        # Verify Round 2 full image differs around (300, 500) due to hollow red cross, while center pixel stays dark
        with Image.open(BytesIO(b.jpegs_seen[0])) as img1, Image.open(BytesIO(b.jpegs_seen[1])) as img2:
            diff = ImageChops.difference(img1, img2)
            self.assertIsNotNone(diff.getbbox())
            cx = sf.compute_grid_ruler_pixel(300.0, img2.width)
            cy = sf.compute_grid_ruler_pixel(500.0, img2.height)
            # Center pixel of hollow cross must NOT be painted solid red
            cr, cg, cb = img2.getpixel((cx, cy))
            self.assertLess(cr - cg, 50, (cr, cg, cb))
            # Diagonal arm pixels around the hollow cross MUST be bright red
            arm_pixels = [
                img2.getpixel((cx + d, cy + d))
                for d in range(8, 26)
                if 0 <= cx + d < img2.width and 0 <= cy + d < img2.height
            ]
            self.assertTrue(any(r > 170 and r - g > 90 for r, g, _ in arm_pixels))

        # Verify attached zoom image is a valid zoomed JPEG with hollow red circle around center
        with Image.open(BytesIO(b.extra_images_seen[1][0])) as zimg:
            self.assertGreaterEqual(zimg.width, 128)
            self.assertGreaterEqual(zimg.height, 128)
            zr, zg, _ = zimg.getpixel((zimg.width // 2, zimg.height // 2))
            self.assertLess(zr - zg, 50)
            # Ring pixels at radius ~18..28 around center should contain vivid red
            zcx, zcy = zimg.width // 2, zimg.height // 2
            ring_pixels = [
                zimg.getpixel((zcx + r_off, zcy))
                for r_off in range(10, 32)
                if zcx + r_off < zimg.width
            ]
            self.assertTrue(any(r > 170 and r - g > 90 for r, g, _ in ring_pixels))

    def test_changed_screen_does_not_trigger_false_miss_overlay(self):
        before_img = _make_hi_res_scene(target_rect=(600, 500, 624, 524), size=(1920, 1080), target_color="lime")
        after_img = _make_hi_res_scene(target_rect=(600, 500, 624, 524), size=(1920, 1080), target_color="magenta")
        calls = {"n": 0}
        def scene_seq(_hits):
            calls["n"] += 1
            return before_img if calls["n"] == 1 else after_img
        b = RawImageBoard(["click 318 474 点击按钮\n", "done ok\n"], scene_fn=scene_seq)
        res = b.run("画面已变化")
        self.assertTrue(res["ok"], res)
        self.assertEqual(b.extra_images_seen[1], [])
        self.assertNotIn("上次点击落空纠偏", b.prompts_seen[1])

    def test_pre_click_insist_bypasses_patch_mutation_only_and_uipi_hint(self):
        # Parse @insist in line grammar
        parsed = gui.parse_line_command("click 500 500 播放按钮 @insist")
        self.assertTrue(parsed["step"]["insist"])
        self.assertEqual(parsed["step"]["reason"], "播放按钮")

        f = Fixture()
        f.dc._compare_patch_at = lambda *a, **kw: {"ok": True, "changed": True, "mad": 42.0, "threshold": 25.0}
        f.capture()

        # Without insist -> blocked by patch_pixels_changed
        r_block = f.dc.desktop_click(500, 500, reason="视频播放键")
        self.assertFalse(r_block["ok"])
        self.assertEqual(r_block["stale_reason"], "patch_pixels_changed")
        self.assertEqual(f.inputs, [])

        # With insist=True -> skips patch_pixels_changed and succeeds!
        r_ok = f.dc.desktop_click(500, 500, reason="视频播放键", insist=True)
        self.assertTrue(r_ok["ok"], r_ok)
        self.assertTrue(r_ok.get("insist"))
        self.assertTrue(r_ok.get("patch_skipped_by_insist"))
        self.assertEqual(f.inputs, ["click_at"])

        # Security guard still enforced even with insist=True (sensitive window MUST still block!)
        f.dc._sensitive_keywords_provider = lambda: ["Board"]
        r_sens = f.dc.desktop_click(500, 500, reason="视频播放键", insist=True)
        self.assertFalse(r_sens["ok"])
        self.assertEqual(r_sens["error_code"], "blocked_sensitive_window")

        # UIPI elevated window hint (offline mock via elevated=True)
        f.dc._sensitive_keywords_provider = lambda: []
        orig_win = f.window
        f.window = lambda hwnd=None: {**orig_win(hwnd), "elevated": True}
        r_uipi = f.dc.desktop_click(500, 500, reason="管理员窗口按钮", insist=True)
        self.assertTrue(r_uipi["ok"], r_uipi)
        self.assertTrue(r_uipi.get("uipi_elevated_target"))
        self.assertIn("UIPI", r_uipi.get("uipi_warning", ""))


class P1MidTaskSteerAndResponsesChainTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(isolated())
        cls.enterClassContext(patch.object(da, "_user32", None, create=True))
        cls.enterClassContext(patch.object(gui, "open_abortable_http", side_effect=AssertionError("transport")))

    def test_true_stop_words_including_suanle_still_emergency_stop(self):
        for stop_word in ("停", "算了", "算了吧", "停止", "停止操作"):
            f = Fixture()
            b = live(f)
            b.hear(stop_word, final=True)
            self.assertEqual(f.ga._abort_epoch, 1, stop_word)
            self.assertEqual(f.dc._abort_epoch, 1, stop_word)

    def test_mid_task_live_voice_and_tool_steer_preserves_working_notes_and_window_ledger(self):
        ledger = SessionActionLedger()
        ledger.record_window_touch(9001, process_name="chrome.exe", title="呼和浩特天气 - Chrome", opened_by_agent=True)

        f = Fixture()
        f.ga.session_ledger = ledger
        b = live(f)
        b.session_ledger = ledger

        prompts_seen = []
        round_calls = {"n": 0}
        entered_r1 = threading.Event()
        steered_done = threading.Event()

        def fake_vision(**kw):
            round_calls["n"] += 1
            prompts_seen.append(kw["prompt_text"])
            if round_calls["n"] == 1:
                entered_r1.set()
                assert steered_done.wait(2.0), "steer never arrived"
                # Model writes working_note & tries to scroll; steer injected mid-task must flow into Round 2 without abort!
                return "@note 呼和浩特: 晴 10℃\nscroll -360\n"
            if round_calls["n"] == 2:
                # Model tries to say done right as a 2nd steer arrives -> loop must catch late steer before done!
                b.steer_active_desktop_task("不用翻了直接总结", source="live_voice")
                return "@note 赤峰: 多云 8℃\ndone 先结束\n"
            return "done 汇总：呼和浩特晴10℃，赤峰多云8℃。\n"

        f.ga._vision_caller = fake_vision

        result_holder = {}
        def _run_worker():
            result_holder["res"] = f.ga.run_goal("查呼和浩特和包头天气并汇总", scope="window")

        t = threading.Thread(target=_run_worker, daemon=True)
        t.start()
        self.assertTrue(entered_r1.wait(2.0))

        # Inject mid-task supplement via Live transcription -> MUST steer losslessly, NOT emergency_stop!
        abort_before = f.ga._abort_epoch
        b.hear("顺便查下赤峰", final=True)
        self.assertEqual(f.ga._abort_epoch, abort_before)
        self.assertEqual(f.dc._abort_epoch, 0)
        steered_done.set()

        t.join(timeout=4.0)
        self.assertFalse(t.is_alive())
        res = result_holder["res"]
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["status"], "done")
        self.assertEqual(res["rounds"], 3)
        self.assertIn("呼和浩特: 晴 10℃", res["working_notes"])
        self.assertIn("赤峰: 多云 8℃", res["working_notes"])
        self.assertEqual(res["steer_messages"], ["顺便查下赤峰", "不用翻了直接总结"])
        # Round 2 prompt received BOTH preserved working_notes AND mid-task steer!
        self.assertIn("呼和浩特: 晴 10℃", prompts_seen[1])
        self.assertIn("顺便查下赤峰", prompts_seen[1])
        # Round 3 prompt received late steer ("不用翻了直接总结") + ALL working_notes!
        self.assertIn("不用翻了直接总结", prompts_seen[2])
        self.assertIn("赤峰: 多云 8℃", prompts_seen[2])
        # Session window ledger preserved intact!
        self.assertTrue(ledger.is_agent_opened(9001))

    def test_live_operate_desktop_steer_call_does_not_kill_active_task(self):
        f = Fixture()
        b = live(f)
        entered = threading.Event()
        release = threading.Event()
        prompts = []

        def fake_vision(**kw):
            prompts.append(kw["prompt_text"])
            if len(prompts) == 1:
                entered.set()
                assert release.wait(2.0)
                return "@note 已打开搜索页\nscroll -360\n"
            return "done 已按补充点右边那个\n"

        f.ga._vision_caller = fake_vision

        # Launch primary operate_desktop task
        ack1 = b._launch_gemini_live_operate_desktop(
            call_id="op-main-1",
            args={"goal": "查看搜索结果", "scope": "window"},
            gen=7,
        )
        self.assertTrue(ack1["accepted"])
        self.assertTrue(entered.wait(2.0))

        # Secondary operate_desktop call with mid-task correction ("点右边那个") -> steers instead of killing!
        abort_before = f.ga._abort_epoch
        ack2 = b._launch_gemini_live_operate_desktop(
            call_id="op-steer-2",
            args={"goal": "点右边那个", "scope": "window"},
            gen=7,
        )
        self.assertTrue(ack2["accepted"])
        self.assertTrue(ack2["steered"])
        self.assertFalse(ack2["superseded_previous"])
        self.assertEqual(f.ga._abort_epoch, abort_before)
        self.assertFalse(b._active_live_operate.superseded)
        release.set()

        # Wait for primary worker to finish with steered context preserved
        op = b._active_live_operate
        if op is not None:
            op.done_event.wait(timeout=3.0)
        self.assertEqual(len(prompts), 2)
        self.assertIn("点右边那个", prompts[1])
        self.assertIn("已打开搜索页", prompts[1])

    def test_openai_responses_previous_response_id_chaining_compaction_and_400_fallback(self):
        f = Fixture()
        f.ga._vision_caller = None
        f.ga.config.provider = gui.GUI_PROVIDER_OPENAI
        f.ga.config.openai_base_url = URL
        f.ga.config.openai_model = "cpa/gpt-6.1-sol"
        f.ga.config.openai_api_format = "responses"
        f.ga._resolve_openai_api_key = lambda **kw: ("", "none")

        reqs_sent = []
        round_replies = [
            ("resp_r1", 12000, "@note 呼和浩特: 晴 10℃\nscroll -360\n"),
            ("resp_r2", 30000, "@note 包头: 多云 8℃\nscroll -360\n"),
            ("resp_r3", 9000, "done 两城汇总完成\n"),
        ]

        def fake_post(endpoint, *, body, headers, **kw):
            req = json.loads(body)
            reqs_sent.append(req)
            idx = len(reqs_sent) - 1
            rid, toks, text = round_replies[idx]
            events = [
                {"type": "response.created", "response": {"id": rid}},
                {"type": "response.output_text.delta", "delta": text},
                {"type": "response.completed", "response": {"id": rid, "usage": {"total_tokens": toks}}},
            ]
            raw_sse = b"".join(b"data: " + json.dumps(e).encode() + b"\n" for e in events)
            resp = Reply(raw_sse)
            return None, resp, resp.close

        with patch.object(gui, "open_abortable_http", fake_post):
            res = f.ga.run_goal("查内蒙古两城天气", scope="window")

        self.assertTrue(res["ok"], res)
        self.assertEqual(len(reqs_sent), 3)
        # Round 1: fresh, no previous_response_id
        self.assertNotIn("previous_response_id", reqs_sent[0])
        # Round 2: chains previous_response_id="resp_r1"
        self.assertEqual(reqs_sent[1].get("previous_response_id"), "resp_r1")
        # Round 3: Round 2 reached 30000 >= 28000 threshold -> gracefully compacted (dropped old images, no prev id)
        # while retaining ALL working_notes in the rebuilt prompt!
        self.assertNotIn("previous_response_id", reqs_sent[2])
        r3_prompt = reqs_sent[2]["input"][0]["content"][0]["text"]
        self.assertIn("呼和浩特: 晴 10℃", r3_prompt)
        self.assertIn("包头: 多云 8℃", r3_prompt)
        self.assertEqual(f.ga.snapshot()["stats"]["responses_chain_hits"], 1)
        self.assertEqual(f.ga.snapshot()["stats"]["responses_chain_compactions"], 1)

        # HTTP 400 rejecting previous_response_id falls back gracefully without failing the task
        f2 = Fixture()
        f2.ga._vision_caller = None
        f2.ga.config.provider = gui.GUI_PROVIDER_OPENAI
        f2.ga.config.openai_base_url = URL
        f2.ga.config.openai_model = "cpa/gpt-6.1-sol"
        f2.ga.config.openai_api_format = "responses"
        f2.ga._resolve_openai_api_key = lambda **kw: ("", "none")

        seen2 = []
        def fake_post_400(endpoint, *, body, headers, **kw):
            req = json.loads(body)
            seen2.append(req)
            if req.get("previous_response_id"):
                resp = Reply(b'{"error":{"message":"Unknown parameter: previous_response_id"}}')
                resp.status = 400
                return None, resp, resp.close
            text = "scroll -360\n" if len(seen2) == 1 else "done 兼容完成\n"
            events = [
                {"type": "response.created", "response": {"id": "resp_x1"}},
                {"type": "response.output_text.delta", "delta": text},
            ]
            resp = Reply(b"".join(b"data: " + json.dumps(e).encode() + b"\n" for e in events))
            return None, resp, resp.close

        with patch.object(gui, "open_abortable_http", fake_post_400):
            res2 = f2.ga.run_goal("兼容中转站测试", scope="window")
        self.assertTrue(res2["ok"], res2)
        self.assertEqual(len(seen2), 3)
        self.assertEqual(seen2[1].get("previous_response_id"), "resp_x1")
        self.assertNotIn("previous_response_id", seen2[2])


if __name__ == "__main__":
    unittest.main(verbosity=2)
