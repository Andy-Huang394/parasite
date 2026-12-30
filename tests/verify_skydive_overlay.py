"""Offline-isolated verification for Stage 1 Skydive Visual Atmosphere Layer (item 251).

Strictly ZERO Win32 windows, ZERO WinMM, ZERO network, ZERO real desktop capture or input.
"""

from __future__ import annotations

import math
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import desktop_actions as da
import screen_overlay as so
from desktop_actions import DesktopActionManager, NullBlockedDesktopExecutor
from screen_overlay import (
    CAPSULE_REQUIRED_EX_STYLE,
    MockOverlayBackend,
    MockSkydiveAtmosphereBackend,
    MockVirtualCursorBackend,
    NullBlockedSkydiveAtmosphereBackend,
    OVERLAY_REQUIRED_EX_STYLE,
    SCREEN_OVERLAY_VERSION,
    ScreenOverlayManager,
    SkydiveOverlay,
    WDA_EXCLUDEFROMCAPTURE,
    WS_EX_LAYERED,
    WS_EX_NOACTIVATE,
    WS_EX_TOOLWINDOW,
    WS_EX_TOPMOST,
    WS_EX_TRANSPARENT,
    compute_capsule_layout,
    compute_ease_out_cubic_trajectory,
    ease_out_cubic,
    get_skydive_mode_style,
    render_skydive_border_bgra,
    render_skydive_border_rgba,
    render_status_capsule_rgba,
)


class _DummyDesktopExec(NullBlockedDesktopExecutor):
    def __init__(self) -> None:
        super().__init__()
        self.clicks = []
        self.drags = []
        self.scrolls = []
        self.win = {
            "hwnd": 4201,
            "pid": 22222,
            "title": "Demo App",
            "process_name": "demo.exe",
            "rect": (100, 100, 1100, 700),
            "visible": True,
        }

    def list_windows(self, query: str = ""):
        return [self.win]

    def get_foreground_window(self, **kw):
        return self.win

    def get_top_business_window(self, **kw):
        return self.win

    def window_at_point(self, x: int, y: int):
        return self.win

    def get_cursor_pos(self):
        return (500, 400)

    def get_last_input_tick(self):
        return 1000

    def click_at(self, x: int, y: int, *, button: str = "left", is_aborted=None):
        self.clicks.append((x, y, button))
        return {"ok": True, "x": x, "y": y, "button": button, "events_sent": 4 if button == "double" else 2}

    def drag_to(self, x1: int, y1: int, x2: int, y2: int, *, duration_ms: int = 220, is_aborted=None):
        self.drags.append((x1, y1, x2, y2, duration_ms))
        return {"ok": True, "x1": x1, "y1": y1, "x2": x2, "y2": y2}

    def scroll_at(self, x, y, delta: int, *, is_aborted=None):
        self.scrolls.append((x, y, delta))
        return {"ok": True, "x": x, "y": y, "delta": delta}


class SkydiveOverlayTests(unittest.TestCase):
    def test_01_mode_transitions_and_palettes(self):
        self.assertEqual(SCREEN_OVERLAY_VERSION, 45)
        self.assertIs(SkydiveOverlay, ScreenOverlayManager)
        self.assertEqual(WDA_EXCLUDEFROMCAPTURE, 0x00000011)
        self.assertEqual(
            OVERLAY_REQUIRED_EX_STYLE,
            WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW,
        )
        self.assertEqual(
            CAPSULE_REQUIRED_EX_STYLE,
            WS_EX_LAYERED | WS_EX_TOPMOST | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW,
        )

        atm = MockSkydiveAtmosphereBackend()
        ov = ScreenOverlayManager(
            backend=MockOverlayBackend(),
            cursor_backend=MockVirtualCursorBackend(),
            atmosphere_backend=atm,
            get_screen_rect=lambda: (0, 0, 1920, 1080),
            enable_expiry_timer=False,
        )
        try:
            # listening -> thinking -> acting -> idle
            r1 = ov.set_mode("listening")
            self.assertTrue(r1["ok"] and r1["visible"])
            self.assertEqual(r1["mode"], "listening")
            self.assertEqual(r1["text"], "正在监控 · 聆听中")
            self.assertTrue(r1["exclude_from_capture"])
            self.assertEqual(r1["display_affinity"], WDA_EXCLUDEFROMCAPTURE)

            r2 = ov.set_mode("thinking")
            self.assertEqual(r2["mode"], "thinking")
            self.assertEqual(r2["text"], "正在监控 · 思考中")
            self.assertNotEqual(
                get_skydive_mode_style("listening")["primary_rgb"],
                get_skydive_mode_style("thinking")["primary_rgb"],
            )

            r3 = ov.set_mode("acting", "正在监控 · 执行自定义任务")
            self.assertEqual(r3["mode"], "acting")
            self.assertEqual(r3["text"], "正在监控 · 执行自定义任务")
            self.assertNotEqual(
                get_skydive_mode_style("thinking")["primary_rgb"],
                get_skydive_mode_style("acting")["primary_rgb"],
            )

            snap_active = ov.snapshot()["skydive"]
            self.assertTrue(snap_active["visible"])
            self.assertEqual(snap_active["mode"], "acting")
            self.assertEqual(snap_active["mode_changes"], 3)
            self.assertFalse(snap_active["animation_running"])  # zero background thread in mock/headless

            # Advance animation deterministically
            t_res = ov.tick_atmosphere(1.0 / 30.0)
            self.assertTrue(t_res["ok"] and t_res["visible"])
            self.assertGreater(t_res["phase"], 0.0)

            r4 = ov.set_mode("idle")
            self.assertTrue(r4["ok"])
            self.assertFalse(r4["visible"])
            self.assertEqual(r4["mode"], "idle")
            self.assertFalse(atm.visible)
            self.assertGreaterEqual(atm.hide_calls, 1)

            # Verify smooth fade-out tick sequence when non-instant opacity decay runs
            ov.set_mode("listening")
            with ov._lock:
                ov._skydive_mode = "idle"
                ov._skydive_target_opacity = 0.0
                ov._skydive_opacity = 0.5
            mid_tick = ov.tick_atmosphere(0.05)
            self.assertTrue(0.0 < mid_tick["opacity"] < 0.5)
            end_tick = ov.tick_atmosphere(0.30)
            self.assertFalse(end_tick["visible"])
            self.assertEqual(end_tick["opacity"], 0.0)
        finally:
            ov.close()

    def test_02_border_glow_premultiplied_bgra_and_feathered_falloff(self):
        w, h, depth = 320, 180, 24
        for mode in ("listening", "thinking", "acting"):
            raw = render_skydive_border_bgra(w, h, mode=mode, phase=0.4, opacity=1.0, glow_depth=depth)
            self.assertEqual(len(raw), w * h * 4)

            def px(x: int, y: int):
                i = (y * w + x) * 4
                return raw[i], raw[i + 1], raw[i + 2], raw[i + 3]

            # Center must be 100% transparent
            self.assertEqual(px(w // 2, h // 2), (0, 0, 0, 0))
            self.assertEqual(px(depth + 5, depth + 5), (0, 0, 0, 0))

            # Feathered falloff from outer edge inward on all 4 edges
            b0, g0, r0, a0 = px(w // 2, 0)
            _, _, _, a_mid = px(w // 2, depth // 2)
            _, _, _, a_in = px(w // 2, depth + 1)
            self.assertGreater(a0, 80)
            self.assertGreater(a0, a_mid)
            self.assertGreater(a_mid, 0)
            self.assertEqual(a_in, 0)

            # Premultiplied BGRA invariant (B, G, R <= A)
            self.assertLessEqual(b0, a0)
            self.assertLessEqual(g0, a0)
            self.assertLessEqual(r0, a0)

            # Bottom, left, right edges also glow
            self.assertGreater(px(w // 2, h - 1)[3], 80)
            self.assertGreater(px(0, h // 2)[3], 80)
            self.assertGreater(px(w - 1, h // 2)[3], 80)

        # Flowing animation shifts pixel values across phase
        f_a = render_skydive_border_bgra(w, h, mode="listening", phase=0.0, opacity=1.0, glow_depth=depth)
        f_b = render_skydive_border_bgra(w, h, mode="listening", phase=2.0, opacity=1.0, glow_depth=depth)
        self.assertNotEqual(f_a, f_b)

        # Different modes produce distinct edge color distributions
        f_listen = render_skydive_border_bgra(w, h, mode="listening", phase=0.5, opacity=1.0, glow_depth=depth)
        f_act = render_skydive_border_bgra(w, h, mode="acting", phase=0.5, opacity=1.0, glow_depth=depth)
        self.assertNotEqual(f_listen, f_act)

        # Idle yields all zeros
        f_idle = render_skydive_border_bgra(w, h, mode="idle", phase=0.5, opacity=1.0, glow_depth=depth)
        self.assertEqual(f_idle, bytes(w * h * 4))

        # Pillow RGBA convenience wrapper works
        img = render_skydive_border_rgba(w, h, mode="thinking", phase=0.5, opacity=1.0, glow_depth=depth)
        self.assertIsNotNone(img)
        self.assertEqual(img.size, (w, h))
        self.assertEqual(img.mode, "RGBA")

    def test_03_top_capsule_render_layout_and_stop_hit_test(self):
        stop_events = []
        ov = ScreenOverlayManager(
            headless=True,
            get_screen_rect=lambda: (0, 0, 1920, 1080),
            on_emergency_stop=lambda reason: stop_events.append(reason) or {"ok": True},
            enable_expiry_timer=False,
        )
        try:
            ov.set_mode("acting")
            layout = ov.get_capsule_layout()
            # Centered horizontally at top edge
            self.assertEqual(layout["x"], (1920 - layout["width"]) // 2)
            self.assertLessEqual(layout["y"], 24)
            sx1, sy1, sx2, sy2 = layout["stop_rect_screen"]
            self.assertGreater(sx2 - sx1, 40)
            self.assertGreater(sy2 - sy1, 18)

            # Render frosted capsule RGBA image
            cap_img = render_status_capsule_rgba(mode="acting", text="正在监控 · 执行中", phase=0.7, opacity=1.0)
            self.assertIsNotNone(cap_img)
            self.assertEqual(cap_img.size, (layout["width"], layout["height"]))
            self.assertIsNotNone(cap_img.getchannel("A").getbbox())

            # Click on rest of desktop or left side of capsule -> 100% click-through!
            miss_desk = ov.handle_capsule_click(960, 540)
            self.assertFalse(miss_desk["hit"])
            self.assertTrue(miss_desk["click_through"])
            miss_text = ov.handle_capsule_click(layout["x"] + 20, layout["y"] + 20)
            self.assertFalse(miss_text["hit"])
            self.assertTrue(miss_text["click_through"])
            self.assertEqual(stop_events, [])

            # Click inside Stop button -> triggers emergency_stop & immediately hides!
            hit = ov.handle_capsule_click((sx1 + sx2) // 2, (sy1 + sy2) // 2)
            self.assertTrue(hit["hit"])
            self.assertTrue(hit["triggered"])
            self.assertFalse(hit["click_through"])
            self.assertEqual(stop_events, ["overlay_stop_button"])
            self.assertFalse(ov.snapshot()["skydive"]["visible"])
            self.assertEqual(ov.snapshot()["skydive"]["mode"], "idle")
        finally:
            ov.close()

    def test_04_virtual_cursor_ease_out_cubic_ripple_and_desktop_actions(self):
        # 1. Verify easeOutCubic curve math
        self.assertEqual(ease_out_cubic(0.0), 0.0)
        self.assertEqual(ease_out_cubic(1.0), 1.0)
        self.assertGreater(ease_out_cubic(0.5), 0.85)  # 1 - 0.125 = 0.875

        traj = compute_ease_out_cubic_trajectory(100, 200, 700, 500, duration_ms=180, fps=60)
        self.assertEqual(traj[0], (100, 200))
        self.assertEqual(traj[-1], (700, 500))
        self.assertGreaterEqual(len(traj), 8)
        step_start = math.hypot(traj[1][0] - traj[0][0], traj[1][1] - traj[0][1])
        step_end = math.hypot(traj[-1][0] - traj[-2][0], traj[-1][1] - traj[-2][1])
        self.assertGreater(step_start, step_end * 2.0)

        # 2. ScreenOverlayManager move_to + pulse_click + hide
        vc = MockVirtualCursorBackend()
        atm = MockSkydiveAtmosphereBackend()
        ov = ScreenOverlayManager(
            backend=MockOverlayBackend(),
            cursor_backend=vc,
            atmosphere_backend=atm,
            get_screen_rect=lambda: (0, 0, 1920, 1080),
            enable_expiry_timer=False,
        )
        try:
            ov.set_mode("acting")
            m_res = ov.move_to(640, 360, duration_ms=180, start_pos=(200, 200))
            self.assertTrue(m_res["ok"])
            self.assertEqual(m_res["easing"], "easeOutCubic")
            self.assertEqual(m_res["target"], [640, 360])
            self.assertEqual(vc.last_pos, (640, 360))
            self.assertTrue(vc.visible)

            p_res = ov.pulse_click(640, 360)
            self.assertTrue(p_res["ok"] and p_res["ripple_played"])
            self.assertGreaterEqual(len(vc.ripple_frames), 4)

            # 3. DesktopActionManager integration: click, double_click, right_click, drag, scroll + emergency_stop hide
            ex = _DummyDesktopExec()
            with tempfile.TemporaryDirectory(prefix="skydive-dc-") as td:
                dc = DesktopActionManager(
                    config_path=Path(td) / "dc.json",
                    executor=ex,
                    overlay_manager=ov,
                    self_pid=99999,
                    dodge_settle_s=0.0,
                )
                vc.frames.clear()
                vc.ripple_frames.clear()
                act_res = dc.desktop_act(
                    [
                        {"action": "click", "x": 300, "y": 300},
                        {"action": "drag", "x1": 200, "y1": 200, "x2": 500, "y2": 400, "duration_ms": 120},
                        {"action": "scroll", "x": 400, "y": 350, "delta": -240},
                    ],
                    explicit_bbox=(100, 100, 1100, 700),
                    explicit_scope="window",
                )
                self.assertTrue(act_res["ok"], act_res)
                self.assertEqual(len(ex.clicks), 1)
                self.assertEqual(len(ex.drags), 1)
                self.assertEqual(len(ex.scrolls), 1)
                self.assertGreaterEqual(len(vc.ripple_frames), 12)  # click + drag + scroll ripples

                # Emergency stop immediately hides both atmosphere & cursor
                ov.set_mode("acting")
                self.assertTrue(atm.visible)
                dc.emergency_stop("unit_test_stop")
                self.assertFalse(atm.visible)
                self.assertFalse(vc.visible)
        finally:
            ov.close()

    def test_05_relay_bridge_lifecycle_wiring(self):
        from types import SimpleNamespace
        from relay_bridge import VoiceCompanionBridge

        ov = ScreenOverlayManager(
            headless=True,
            get_screen_rect=lambda: (0, 0, 1920, 1080),
            enable_expiry_timer=False,
        )
        bridge = object.__new__(VoiceCompanionBridge)
        bridge._shutdown = threading.Event()
        bridge.screen_overlay = ov
        bridge.ui_state = "idle"
        bridge.ui_phase = ""
        bridge.continuous_mode = False
        bridge._active_live_operate = None
        bridge._live_client = SimpleNamespace(is_connected=False)
        bridge.is_gemini_live_mode = lambda: False
        bridge.desktop_actions = SimpleNamespace(is_emergency_stopped=False, _desktop_act_active=False)
        bridge.gui_agent = SimpleNamespace(active=False)

        stop_called = []
        bridge.emergency_stop_desktop = lambda reason="manual": (
            stop_called.append(reason),
            setattr(bridge.desktop_actions, "is_emergency_stopped", True),
            bridge._sync_skydive_overlay(force_hide_reason=f"emergency_stop:{reason}"),
            {"ok": True, "emergency_stopped": True},
        )[-1]
        ov.set_emergency_stop_callback(bridge._on_overlay_emergency_stop)

        try:
            # 1. Start listening (PTT recording) -> listening
            bridge.ui_state = "recording"
            bridge._sync_skydive_overlay()
            self.assertEqual(ov.snapshot()["skydive"]["mode"], "listening")
            self.assertEqual(ov.snapshot()["skydive"]["text"], "正在监控 · 聆听中")

            # 2. Thinking / waiting -> thinking
            bridge.ui_state = "waiting"
            bridge.ui_phase = "thinking"
            bridge._sync_skydive_overlay()
            self.assertEqual(ov.snapshot()["skydive"]["mode"], "thinking")
            self.assertEqual(ov.snapshot()["skydive"]["text"], "正在监控 · 思考中")

            # 3. operate_desktop / gui_agent active -> acting (highest priority)
            bridge.gui_agent.active = True
            bridge._sync_skydive_overlay()
            self.assertEqual(ov.snapshot()["skydive"]["mode"], "acting")
            self.assertEqual(ov.snapshot()["skydive"]["text"], "正在监控 · 执行中")

            # 4. Stop button click triggers bridge.emergency_stop_desktop & immediately hides
            layout = ov.get_capsule_layout()
            sx1, sy1, sx2, sy2 = layout["stop_rect_screen"]
            hit = ov.handle_capsule_click((sx1 + sx2) // 2, (sy1 + sy2) // 2)
            self.assertTrue(hit["triggered"])
            self.assertEqual(stop_called, ["overlay_stop_button"])
            self.assertFalse(ov.snapshot()["skydive"]["visible"])

            # 5. Clear emergency stop, Gemini Live connected -> listening
            bridge.desktop_actions.is_emergency_stopped = False
            bridge.gui_agent.active = False
            bridge.ui_state = "idle"
            bridge.ui_phase = "live_duplex"
            bridge.is_gemini_live_mode = lambda: True
            bridge._live_client.is_connected = True
            bridge._sync_skydive_overlay()
            self.assertEqual(ov.snapshot()["skydive"]["mode"], "listening")

            # 6. Human takeover force hide -> immediately hidden
            bridge._sync_skydive_overlay(force_hide_reason="paused_by_user")
            self.assertFalse(ov.snapshot()["skydive"]["visible"])

            # 7. Disconnect & idle -> hidden
            bridge._live_client.is_connected = False
            bridge.ui_phase = ""
            bridge._sync_skydive_overlay()
            self.assertFalse(ov.snapshot()["skydive"]["visible"])

            # 8. Shutdown -> hidden & closed
            bridge.ui_state = "recording"
            bridge._sync_skydive_overlay()
            self.assertTrue(ov.snapshot()["skydive"]["visible"])
            bridge._shutdown.set()
            bridge._sync_skydive_overlay()
            self.assertFalse(ov.snapshot()["skydive"]["visible"])
        finally:
            ov.close()

    def test_06_headless_disabled_and_d1_guard_zero_win32_windows(self):
        fake_user32 = Mock()
        fake_user32.CreateWindowExW.side_effect = AssertionError("CreateWindowExW MUST NOT be called in headless/offline mode")
        fake_user32.RegisterClassExW.side_effect = AssertionError("RegisterClassExW MUST NOT be called in headless/offline mode")

        # Case A: explicit headless=True
        with patch.object(so, "_ov_user32", fake_user32):
            ov = ScreenOverlayManager(headless=True, enable_expiry_timer=False)
            self.assertIsInstance(ov._atmosphere_backend, NullBlockedSkydiveAtmosphereBackend)
            ov.set_mode("listening")
            ov.set_mode("thinking")
            ov.set_mode("acting")
            ov.tick_atmosphere(1.0 / 30.0)
            frame = ov.render_current_border_frame(size=(160, 90))
            self.assertEqual(len(frame), 160 * 90 * 4)
            ov.move_to(320, 240, duration_ms=180)
            ov.pulse_click(320, 240)
            ov.hide()
            ov.close()
        fake_user32.CreateWindowExW.assert_not_called()
        fake_user32.RegisterClassExW.assert_not_called()

        # Case B: explicit enabled=False
        with patch.object(so, "_ov_user32", fake_user32):
            ov_off = ScreenOverlayManager(enabled=False, enable_expiry_timer=False)
            r = ov_off.set_mode("acting")
            self.assertFalse(r["visible"])
            ov_off.move_to(100, 100)
            ov_off.pulse_click(100, 100)
            ov_off.close()
        fake_user32.CreateWindowExW.assert_not_called()

        # Case C: D1 offline guard (`so._user32 = None`) with default ScreenOverlayManager()
        with patch.object(so, "_user32", None), patch.object(so, "_ov_user32", fake_user32):
            ov_d1 = ScreenOverlayManager(enable_expiry_timer=False)
            self.assertTrue(ov_d1.snapshot()["skydive"]["headless"])
            ov_d1.set_mode("listening")
            ov_d1.move_to(400, 300)
            ov_d1.pulse_click(400, 300)
            ov_d1.hide()
            ov_d1.close()
        fake_user32.CreateWindowExW.assert_not_called()
        fake_user32.RegisterClassExW.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
