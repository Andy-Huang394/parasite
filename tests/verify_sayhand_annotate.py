"""Offline-isolated verification for Stage 2 SayHand Screen Brush & Text Annotation Engine (item 252).

Strictly ZERO Win32 windows, ZERO WinMM, ZERO network, ZERO real desktop capture or input.
"""

from __future__ import annotations

import math
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import desktop_actions as da
import gemini_live_client as glc
import gui_agent as gui
import mic_winmm
import screen_annotate as sa
import screen_frames as sf
import screen_overlay as so
from desktop_actions import DesktopActionManager, NullBlockedDesktopExecutor
from gui_agent import GuiAgentManager, parse_line_command
from screen_annotate import (
    ANNOTATE_PRIMITIVE_ACTIONS,
    ANNOTATE_REQUIRED_EX_STYLE,
    DARK_TEXT_RGB,
    DEFAULT_ANNOTATE_COLOR,
    LIGHT_TEXT_RGB,
    MockAnnotateCanvasBackend,
    NullBlockedAnnotateCanvasBackend,
    STAY_PRESETS_S,
    SayHandAnnotation,
    ScreenAnnotateEngine,
    WDA_EXCLUDEFROMCAPTURE,
    WS_EX_LAYERED,
    WS_EX_NOACTIVATE,
    WS_EX_TOOLWINDOW,
    WS_EX_TOPMOST,
    WS_EX_TRANSPARENT,
    contrast_ratio,
    is_browser_window_context,
    parse_annotate_color,
    pick_contrast_text_rgb,
    render_sayhand_annotations_bgra,
    render_sayhand_annotations_rgba,
    resolve_text_plate_colors,
    sanitize_graphic_annotation_text,
)
from screen_overlay import (
    MockOverlayBackend,
    MockSkydiveAtmosphereBackend,
    MockVirtualCursorBackend,
    OverlayAnnotation,
    ScreenOverlayManager,
    render_annotations_rgba,
)


class _SyntheticMapEnv:
    """In-memory map canvas & fake desktop executor (0 real OS input/capture)."""

    def __init__(self) -> None:
        self.win_rect = (100, 80, 1300, 880)  # 1200x800 synthetic map window
        self.win = {
            "hwnd": 7711,
            "pid": 33333,
            "title": "高德地图 - 杭州",
            "process_name": "msedge.exe",
            "class_name": "Chrome_WidgetWin_1",
            "rect": self.win_rect,
            "visible": True,
            "minimized": False,
            "cloaked": False,
        }
        self.img = Image.new("RGB", (1920, 1080), (242, 246, 249))
        d = ImageDraw.Draw(self.img)
        # Synthetic West Lake water & campus blocks
        d.rectangle([self.win_rect[0], self.win_rect[1], self.win_rect[2], self.win_rect[3]], fill=(232, 240, 232))
        d.ellipse([780, 480, 1040, 720], fill=(156, 206, 242))

    def window_provider(self):
        return [dict(self.win)]

    def grab(self, bbox=None, *, all_screens=True, include_layered_windows=False):
        if bbox is None:
            return self.img.copy()
        l, t, r, b = bbox
        return self.img.crop((max(0, int(l)), max(0, int(t)), min(1920, int(r)), min(1080, int(b))))


class _MapDesktopExec(NullBlockedDesktopExecutor):
    def __init__(self, win: dict) -> None:
        super().__init__()
        self.win = dict(win)
        self.mutating_calls = []

    def list_windows(self, query: str = ""):
        return [dict(self.win)]

    def get_foreground_window(self, **kw):
        return dict(self.win)

    def get_top_business_window(self, **kw):
        return dict(self.win)

    def window_at_point(self, x: int, y: int):
        return dict(self.win)

    def get_cursor_pos(self):
        return (600, 450)

    def get_last_input_tick(self):
        return 4200

    def click_at(self, x: int, y: int, *, button: str = "left", is_aborted=None):
        self.mutating_calls.append(("click", x, y, button))
        return {"ok": True, "x": x, "y": y, "button": button, "effect_status": "SUCCESS"}


class SayHandAnnotateTests(unittest.TestCase):
    def test_01_primitives_coord_mapping_and_ex_style_contract(self):
        self.assertEqual(
            ANNOTATE_REQUIRED_EX_STYLE,
            WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW,
        )
        self.assertEqual(WDA_EXCLUDEFROMCAPTURE, 0x00000011)
        self.assertEqual(
            set(ANNOTATE_PRIMITIVE_ACTIONS),
            {
                "annotate_circle",
                "annotate_box",
                "annotate_arrow",
                "annotate_path",
                "annotate_text",
                "annotate_clear",
            },
        )

        # Negative multi-monitor window bbox to verify offset mapping
        win_bbox = (-1000, 100, 0, 700)  # 1000x600
        backend = MockAnnotateCanvasBackend()
        eng = ScreenAnnotateEngine(
            backend=backend,
            get_screen_rect=lambda: (-1920, 0, 1920, 1080),
            get_last_capture_meta=lambda: {"scope": "window", "bbox": win_bbox},
            enable_expiry_timer=False,
        )
        try:
            # 1) annotate_circle (center + radius)
            r_cir = eng.annotate_circle(cx=500, cy=500, radius=100, text="紫金港校区", color="violet")
            self.assertTrue(r_cir["ok"])
            self.assertEqual(r_cir["effect_status"], "SUCCESS")
            self.assertEqual((r_cir["cx_px"], r_cir["cy_px"]), (-500, 400))
            self.assertEqual((r_cir["rx_px"], r_cir["ry_px"]), (100, 60))
            self.assertTrue(r_cir["exclude_from_capture"])
            self.assertEqual(r_cir["display_affinity"], WDA_EXCLUDEFROMCAPTURE)

            # 1b) annotate_circle (bbox + direct pixel coord_space)
            r_cir_px = eng.annotate_circle(x1=200, y1=200, x2=400, y2=320, coord_space="pixel", color="红")
            self.assertTrue(r_cir_px["ok"])
            self.assertEqual((r_cir_px["cx_px"], r_cir_px["cy_px"], r_cir_px["rx_px"], r_cir_px["ry_px"]), (300, 260, 100, 60))

            # 2) annotate_box
            r_box = eng.annotate_box(x1=100, y1=200, x2=300, y2=500, text="区域框", color="orange")
            self.assertTrue(r_box["ok"])
            self.assertEqual((r_box["x1_px"], r_box["y1_px"], r_box["x2_px"], r_box["y2_px"]), (-900, 220, -700, 400))

            # 3) annotate_arrow
            r_arr = eng.annotate_arrow(x1=200, y1=300, x2=600, y2=700, text="方向", color="green")
            self.assertTrue(r_arr["ok"])
            self.assertEqual((r_arr["x1_px"], r_arr["y1_px"], r_arr["x2_px"], r_arr["y2_px"]), (-800, 280, -400, 520))

            # 4) annotate_path
            r_pth = eng.annotate_path(
                points=[[100, 100], [300, 250], [600, 500], [850, 750]],
                text="紫金港 -> 西湖",
                color="蓝紫",
                stay="keep",
            )
            self.assertTrue(r_pth["ok"])
            self.assertEqual(len(r_pth["points_px"]), 4)
            self.assertEqual(r_pth["points_px"][0], [-900, 160])
            self.assertEqual(r_pth["points_px"][-1], [-150, 550])
            self.assertTrue(r_pth["keep"])

            # 5) annotate_text
            r_txt = eng.annotate_text(x=750, y=500, text="西湖断桥", size="huge", color="pink", stay="short")
            self.assertTrue(r_txt["ok"])
            self.assertEqual((r_txt["x1_px"], r_txt["y1_px"]), (-250, 400))
            self.assertEqual(r_txt["size"], "huge")
            self.assertEqual(r_txt["stay"], "short")
            self.assertEqual(r_txt["duration_s"], STAY_PRESETS_S["short"])

            self.assertEqual(eng.snapshot()["active_count"], 6)

            # 6) annotate_clear by ID, then clear all
            r_clr_one = eng.annotate_clear(ann_id=r_box["id"])
            self.assertTrue(r_clr_one["ok"])
            self.assertEqual(r_clr_one["cleared_count"], 1)
            self.assertEqual(r_clr_one["active_count"], 5)

            r_clr_all = eng.annotate_clear()
            self.assertTrue(r_clr_all["ok"])
            self.assertEqual(r_clr_all["cleared_count"], 5)
            self.assertEqual(r_clr_all["active_count"], 0)
            self.assertFalse(backend.visible)
        finally:
            eng.shutdown()

    def test_02_palette_and_plate_luminance_contrast(self):
        # Default color is violet
        rgb_def, hex_def, name_def = parse_annotate_color(None)
        self.assertEqual(name_def, DEFAULT_ANNOTATE_COLOR)
        self.assertEqual(rgb_def, (139, 92, 246))
        self.assertEqual(hex_def, "#8b5cf6")

        # All 10 required English colors & Chinese equivalents
        pairs = [
            ("violet", "紫"),
            ("red", "红"),
            ("orange", "橙"),
            ("yellow", "黄"),
            ("green", "绿"),
            ("blue", "蓝"),
            ("pink", "粉"),
            ("white", "白"),
            ("black", "黑"),
            ("gray", "灰"),
        ]
        for en, zh in pairs:
            rgb_en, _, _ = parse_annotate_color(en)
            rgb_zh, _, _ = parse_annotate_color(zh)
            self.assertEqual(rgb_en, rgb_zh, f"Mismatch between {en} and {zh}")

        # Custom hex
        rgb_hex, hex_str, _ = parse_annotate_color("#12AB34")
        self.assertEqual(rgb_hex, (0x12, 0xAB, 0x34))
        self.assertEqual(hex_str, "#12ab34")

        # Auto contrast selection: dark plate -> white text; bright plate -> dark text; WCAG >= 4.5
        for dark_plate in ((15, 20, 32), (17, 24, 39), (30, 41, 59)):
            ink = pick_contrast_text_rgb(dark_plate)
            self.assertEqual(ink, LIGHT_TEXT_RGB)
            self.assertGreaterEqual(contrast_ratio(dark_plate, ink), 10.0)

        for bright_plate in ((250, 204, 21), (248, 250, 252), (148, 163, 184)):
            ink = pick_contrast_text_rgb(bright_plate)
            self.assertEqual(ink, DARK_TEXT_RGB)
            self.assertGreaterEqual(contrast_ratio(bright_plate, ink), 5.0)

        # Colored plate mode in resolve_text_plate_colors
        p_rgb, t_rgb, _ = resolve_text_plate_colors((250, 204, 21), plate="accent")
        self.assertEqual(p_rgb, (250, 204, 21))
        self.assertEqual(t_rgb, DARK_TEXT_RGB)
        p_dark, t_light, _ = resolve_text_plate_colors((139, 92, 246), plate="dark")
        self.assertEqual(t_light, LIGHT_TEXT_RGB)
        self.assertGreaterEqual(contrast_ratio(p_dark, t_light), 12.0)

    def test_03_progressive_stroke_render_nonempty_pixels_and_bgra_invariant(self):
        screen_rect = (0, 0, 640, 360)
        now = 100.0
        eng = ScreenAnnotateEngine(
            backend=MockAnnotateCanvasBackend(),
            get_screen_rect=lambda: screen_rect,
            get_last_capture_meta=lambda: {"scope": "screen", "bbox": screen_rect},
            enable_expiry_timer=False,
            clock=lambda: now,
        )
        try:
            cases = [
                lambda: eng.annotate_circle(cx=500, cy=500, radius=180, color="violet"),
                lambda: eng.annotate_box(x1=150, y1=150, x2=850, y2=800, color="red"),
                lambda: eng.annotate_arrow(x1=150, y1=200, x2=820, y2=780, color="orange"),
                lambda: eng.annotate_path(
                    points=[[100, 150], [320, 420], [600, 380], [880, 780]],
                    color="green",
                ),
                lambda: eng.annotate_text(x=500, y=500, text="浙大紫金港 -> 西湖断桥", size="large", color="blue"),
            ]
            for draw_fn in cases:
                eng.annotate_clear()
                res = draw_fn()
                self.assertTrue(res["ok"])
                items = list(eng._items)
                self.assertEqual(len(items), 1)

                counts = []
                for prog in (0.2, 0.6, 1.0):
                    img = render_sayhand_annotations_rgba(items, screen_rect, now=now, progress_override=prog)
                    self.assertIsNotNone(img)
                    self.assertEqual(img.size, (640, 360))
                    alpha = img.getchannel("A")
                    self.assertIsNotNone(alpha.getbbox(), f"Empty buffer for {items[0].kind} at progress={prog}")
                    non_zero = sum(1 for a in alpha.tobytes() if a > 10)
                    self.assertGreater(non_zero, 20)
                    counts.append(non_zero)
                # Stroke / text pixels grow monotonically as animation progresses
                self.assertLessEqual(counts[0], counts[1], f"{items[0].kind}: {counts}")
                self.assertLessEqual(counts[1], counts[2], f"{items[0].kind}: {counts}")
                if items[0].kind != "text":
                    self.assertLess(counts[0], counts[2], f"Expected clear stroke growth for {items[0].kind}: {counts}")

                # Verify premultiplied BGRA invariant (B, G, R <= A)
                bgra = render_sayhand_annotations_bgra(items, screen_rect, now=now, progress_override=1.0)
                self.assertEqual(len(bgra), 640 * 360 * 4)
                sampled_non_zero = 0
                for idx in range(0, len(bgra), 16):
                    b_v, g_v, r_v, a_v = bgra[idx], bgra[idx + 1], bgra[idx + 2], bgra[idx + 3]
                    self.assertLessEqual(b_v, a_v)
                    self.assertLessEqual(g_v, a_v)
                    self.assertLessEqual(r_v, a_v)
                    if a_v > 0:
                        sampled_non_zero += 1
                self.assertGreater(sampled_non_zero, 10)
        finally:
            eng.shutdown()

    def test_04_stay_expiry_keep_retention_and_overlay_annotating_mode(self):
        fake_now = [1000.0]
        atm = MockSkydiveAtmosphereBackend()
        ov = ScreenOverlayManager(
            backend=MockOverlayBackend(),
            cursor_backend=MockVirtualCursorBackend(),
            atmosphere_backend=atm,
            get_screen_rect=lambda: (0, 0, 1920, 1080),
            enable_expiry_timer=False,
        )
        eng = ScreenAnnotateEngine(
            backend=MockAnnotateCanvasBackend(),
            overlay_manager=ov,
            get_screen_rect=lambda: (0, 0, 1920, 1080),
            enable_expiry_timer=False,
            clock=lambda: fake_now[0],
        )
        ov.annotate_engine = eng
        try:
            r_short = eng.annotate_circle(cx=300, cy=300, radius=60, stay="short")
            r_long = eng.annotate_box(x1=400, y1=200, x2=600, y2=400, stay="long")
            r_keep = eng.annotate_text(x=500, y=500, text="常驻路标", stay="keep")
            self.assertTrue(r_short["ok"] and r_long["ok"] and r_keep["ok"])

            # Overlay switched to "annotating" mode with Chinese status label
            sky = ov.snapshot()["skydive"]
            self.assertEqual(sky["mode"], "annotating")
            self.assertEqual(sky["text"], "正在监控 · 标注中")
            self.assertTrue(sky["visible"])

            # At +7s: short (~6s) expired; long (~18s) and keep remain
            fake_now[0] = 1007.0
            removed = eng.prune_expired()
            self.assertEqual(removed, 1)
            ids_now = {a["id"] for a in eng.snapshot()["active_annotations"]}
            self.assertNotIn(r_short["id"], ids_now)
            self.assertIn(r_long["id"], ids_now)
            self.assertIn(r_keep["id"], ids_now)
            self.assertEqual(ov.snapshot()["skydive"]["mode"], "annotating")

            # At +25s: long expired; keep STILL persists indefinitely!
            fake_now[0] = 1025.0
            removed2 = eng.prune_expired()
            self.assertEqual(removed2, 1)
            ids_now2 = {a["id"] for a in eng.snapshot()["active_annotations"]}
            self.assertEqual(ids_now2, {r_keep["id"]})

            # At +9999s: keep STILL persists!
            fake_now[0] = 10999.0
            self.assertEqual(eng.prune_expired(), 0)
            self.assertEqual(eng.snapshot()["active_count"], 1)

            # Clear removes keep item and returns overlay gracefully to idle
            eng.annotate_clear()
            self.assertEqual(eng.snapshot()["active_count"], 0)
            self.assertEqual(ov.snapshot()["skydive"]["mode"], "idle")
            self.assertFalse(ov.snapshot()["skydive"]["visible"])
        finally:
            ov.close()

    def test_05_parse_line_command_all_six_primitives_and_prompts(self):
        # 1) annotate_circle
        p_cir = parse_line_command('annotate_circle 420 350 65 "紫金港" violet keep')
        self.assertIsNotNone(p_cir)
        self.assertEqual(p_cir["step"]["action"], "annotate_circle")
        self.assertEqual((p_cir["step"]["cx"], p_cir["step"]["cy"], p_cir["step"]["radius"]), (420.0, 350.0, 65.0))
        self.assertEqual(p_cir["step"]["text"], "紫金港")
        self.assertEqual(p_cir["step"]["color"], "violet")
        self.assertEqual(p_cir["step"]["stay"], "keep")

        # 2) annotate_box
        p_box = parse_line_command('annotate_box 100 120 320 260 "起点" red long')
        self.assertEqual(p_box["step"]["action"], "annotate_box")
        self.assertEqual(p_box["step"]["color"], "red")
        self.assertEqual(p_box["step"]["stay"], "long")

        # 3) annotate_arrow
        p_arr = parse_line_command('annotate_arrow 200 220 480 410 "往南" orange short')
        self.assertEqual(p_arr["step"]["action"], "annotate_arrow")
        self.assertEqual((p_arr["step"]["x1"], p_arr["step"]["y1"], p_arr["step"]["x2"], p_arr["step"]["y2"]), (200.0, 220.0, 480.0, 410.0))
        self.assertEqual(p_arr["step"]["stay"], "short")

        # 4a) annotate_path comma pairs
        p_pth = parse_line_command('annotate_path 180,220 340,310 520,460 720,620 "紫金港到西湖" 蓝紫 keep')
        self.assertEqual(p_pth["step"]["action"], "annotate_path")
        self.assertEqual(p_pth["step"]["points"], [[180.0, 220.0], [340.0, 310.0], [520.0, 460.0], [720.0, 620.0]])
        self.assertEqual(p_pth["step"]["text"], "紫金港到西湖")
        self.assertEqual(p_pth["step"]["stay"], "keep")

        # 4b) annotate_path JSON array
        p_pth_j = parse_line_command('annotate_path [[120,180],[450,420],[760,640]] "推荐路线" green long')
        self.assertEqual(p_pth_j["step"]["action"], "annotate_path")
        self.assertEqual(len(p_pth_j["step"]["points"]), 3)
        self.assertEqual(p_pth_j["step"]["color"], "green")

        # 5) annotate_text
        p_txt = parse_line_command('annotate_text 740 610 "西湖景区" large pink keep')
        self.assertEqual(p_txt["step"]["action"], "annotate_text")
        self.assertEqual((p_txt["step"]["x"], p_txt["step"]["y"]), (740.0, 610.0))
        self.assertEqual(p_txt["step"]["text"], "西湖景区")
        self.assertEqual(p_txt["step"]["size"], "large")
        self.assertEqual(p_txt["step"]["color"], "pink")
        self.assertEqual(p_txt["step"]["stay"], "keep")

        # 6) annotate_clear (all & by ID)
        p_clr1 = parse_line_command("annotate_clear")
        self.assertEqual(p_clr1["step"], {"action": "annotate_clear"})
        p_clr2 = parse_line_command("annotate_clear sh_pth_12345678")
        self.assertEqual(p_clr2["step"], {"action": "annotate_clear", "id": "sh_pth_12345678"})

        # Prompt guidance check in both gui_agent & gemini_live_client
        for term in ("annotate_path", "annotate_circle", "annotate_arrow", "annotate_text", "用笔画出来", "画一条路线"):
            self.assertIn(term, gui.GUI_AGENT_VISION_SYSTEM_PROMPT)
        for term in ("annotate_path", "annotate_circle", "annotate_text", "annotate_clear", "clear_annotate"):
            self.assertIn(term, gui.GUI_AGENT_STREAM_SYSTEM_PROMPT)
        self.assertLess(len(gui.GUI_AGENT_STREAM_SYSTEM_PROMPT.encode("utf-8")), 3716)
        self.assertIn("用笔画出来", glc.GEMINI_LIVE_SYSTEM_PROMPT)
        self.assertIn("画一条路线", glc.GEMINI_LIVE_SYSTEM_PROMPT)

    def test_06_gui_agent_e2e_map_route_and_text_json_and_stream_and_lifecycle(self):
        env = _SyntheticMapEnv()

        def _build_stack(vision_caller):
            sv = sf.ScreenVisionManager(
                grabber=env.grab,
                window_provider=env.window_provider,
                self_pid=99999,
            )
            ov = ScreenOverlayManager(
                backend=MockOverlayBackend(),
                cursor_backend=MockVirtualCursorBackend(),
                atmosphere_backend=MockSkydiveAtmosphereBackend(),
                get_last_capture_meta=sv.get_last_capture_meta,
                get_screen_rect=lambda: (0, 0, 1920, 1080),
                enable_expiry_timer=False,
            )
            ex = _MapDesktopExec(env.win)
            td = tempfile.TemporaryDirectory(prefix="sayhand-e2e-")
            dc = DesktopActionManager(
                config_path=Path(td.name) / "dc.json",
                executor=ex,
                get_last_capture_meta=sv.get_last_capture_meta,
                overlay_manager=ov,
                self_pid=99999,
                dodge_settle_s=0.0,
            )
            ga = GuiAgentManager(
                desktop_actions=dc,
                screen_vision=sv,
                screen_overlay=ov,
                config_path=Path(td.name) / "dc.json",
                vision_caller=vision_caller,
                allow_external=False,
                enable_fast_path=True,
            )
            return td, sv, ov, ex, dc, ga

        # Part A: JSON steps E2E ("把浙大紫金港到西湖的路线用笔画出来并写文字标注，留着看")
        json_rounds = [0]

        def _json_caller(**kw):
            json_rounds[0] += 1
            if json_rounds[0] == 1:
                return {
                    "status": "continue",
                    "thought": "当前屏幕已显示杭州地图，直接画路线、圈起点并写终点文字标注。",
                    "steps": [
                        {
                            "action": "annotate_circle",
                            "cx": 240,
                            "cy": 240,
                            "radius": 45,
                            "text": "浙大紫金港",
                            "color": "blue",
                            "stay": "keep",
                        },
                        {
                            "action": "annotate_path",
                            "points": [[240, 240], [380, 320], [540, 460], [720, 620]],
                            "text": "紫金港 -> 西湖",
                            "color": "violet",
                            "stay": "keep",
                        },
                        {
                            "action": "annotate_text",
                            "x": 740,
                            "y": 650,
                            "text": "西湖景区",
                            "size": "large",
                            "color": "pink",
                            "stay": "keep",
                        },
                    ],
                    "message": "正在地图上画出路线并标注。",
                }
            return {
                "status": "done",
                "thought": "路线与文字标注均已画完。",
                "steps": [],
                "message": "已经在地图上把浙大紫金港到西湖的路线用笔画出来并写好文字标注啦。",
            }

        with patch.object(sf, "_user32", None, create=True), patch.object(da, "_user32", None, create=True):
            td, sv, ov, ex, dc, ga = _build_stack(_json_caller)
            try:
                res = ga.run_goal("把浙大紫金港到西湖的路线用笔画出来，标上西湖文字，留着看")
                self.assertTrue(res["ok"], res)
                self.assertEqual(res["status"], "done")
                self.assertFalse(res.get("requires_confirmation"))
                self.assertFalse(res.get("result_unknown"))
                # Zero OS mouse/keyboard mutation
                self.assertEqual(ex.mutating_calls, [])
                # CRITICAL: Task completion MUST NOT wipe freshly drawn annotations!
                sh_snap = ov.annotate_engine.snapshot()
                self.assertEqual(sh_snap["active_count"], 3)
                kinds = [a["kind"] for a in sh_snap["active_annotations"]]
                self.assertEqual(kinds, ["circle", "path", "text"])
                self.assertTrue(all(a["keep"] for a in sh_snap["active_annotations"]))
                # Rendered frame has real non-empty pixels
                frame_img = ov.annotate_engine.render_frame(progress_override=1.0)
                self.assertIsNotNone(frame_img)
                self.assertIsNotNone(frame_img.getchannel("A").getbbox())

                # Emergency stop MUST immediately clear ALL annotations (including stay="keep")!
                stop_res = dc.emergency_stop("esc_key")
                self.assertTrue(stop_res["ok"])
                self.assertEqual(ov.annotate_engine.snapshot()["active_count"], 0)
                self.assertEqual(ov.snapshot()["skydive"]["mode"], "idle")
            finally:
                ov.close()
                td.cleanup()

        # Part B: Streaming line-command E2E
        stream_rounds = [0]

        def _stream_caller(**kw):
            stream_rounds[0] += 1
            if stream_rounds[0] == 1:
                return (
                    'annotate_path 220,230 390,340 560,480 730,610 "紫金港到西湖" violet long\n'
                    'annotate_arrow 680 540 730 610 "终点" orange long\n'
                    'annotate_text 750 640 "西湖断桥" large violet keep\n'
                )
            return "done 已在地图上画出紫金港到西湖路线并标出西湖断桥。\n"

        with patch.object(sf, "_user32", None, create=True), patch.object(da, "_user32", None, create=True):
            td2, sv2, ov2, ex2, dc2, ga2 = _build_stack(_stream_caller)
            try:
                res2 = ga2.run_goal("用笔画一下紫金港到西湖路线并标注文字")
                self.assertTrue(res2["ok"], res2)
                self.assertEqual(res2["status"], "done")
                self.assertFalse(res2.get("result_unknown"))
                self.assertEqual(ex2.mutating_calls, [])
                # Annotations remain alive after normal task completion
                self.assertEqual(ov2.annotate_engine.snapshot()["active_count"], 3)
                # Explicit gui_agent.emergency_stop() immediately wipes all annotations
                ga2.emergency_stop("user_esc")
                self.assertEqual(ov2.annotate_engine.snapshot()["active_count"], 0)
            finally:
                ov2.close()
                td2.cleanup()

    def test_07_headless_and_d1_guard_zero_win32_windows_and_zero_winmm(self):
        winmm_before = mic_winmm.get_winmm_call_counts()
        fake_user32 = Mock()
        fake_user32.CreateWindowExW.side_effect = AssertionError("CreateWindowExW MUST NOT be called in headless/D1 mode")
        fake_user32.RegisterClassExW.side_effect = AssertionError("RegisterClassExW MUST NOT be called in headless/D1 mode")
        fake_user32.SetWindowsHookExW.side_effect = AssertionError("SetWindowsHookExW MUST NOT be called in headless/D1 mode")
        fake_user32.GetAsyncKeyState.side_effect = AssertionError("GetAsyncKeyState MUST NOT be called in headless/D1 mode")

        # Case A: explicit headless=True
        with patch.object(sa, "_ann_user32", fake_user32), patch.object(so, "_ov_user32", fake_user32):
            eng = ScreenAnnotateEngine(headless=True, enable_expiry_timer=False)
            self.assertIsInstance(eng._backend, NullBlockedAnnotateCanvasBackend)
            r = eng.annotate_path(points=[[100, 100], [500, 500], [800, 700]], text="offline", stay="keep")
            self.assertTrue(r["ok"])
            self.assertIsNotNone(eng.render_frame(progress_override=1.0).getchannel("A").getbbox())
            eng.annotate_clear()
            eng.shutdown()
        fake_user32.CreateWindowExW.assert_not_called()
        fake_user32.RegisterClassExW.assert_not_called()

        # Case B: D1 offline guard (`sa._user32 = None` and/or `so._user32 = None`) with default constructor
        with patch.object(sa, "_user32", None), patch.object(sa, "_ann_user32", fake_user32):
            eng_d1 = ScreenAnnotateEngine(enable_expiry_timer=False)
            self.assertTrue(eng_d1.headless)
            self.assertIsInstance(eng_d1._backend, NullBlockedAnnotateCanvasBackend)
            r2 = eng_d1.annotate_text(x=500, y=500, text="D1 安全降级", size="normal")
            self.assertTrue(r2["ok"])
            eng_d1.shutdown()

        with patch.object(so, "_user32", None), patch.object(sa, "_ann_user32", fake_user32), patch.object(so, "_ov_user32", fake_user32):
            ov_d1 = ScreenOverlayManager(enable_expiry_timer=False)
            self.assertTrue(ov_d1.annotate_engine.headless)
            r3 = ov_d1.annotate_primitive({"action": "annotate_circle", "cx": 500, "cy": 500, "radius": 80})
            self.assertTrue(r3["ok"])
            ov_d1.close()

        fake_user32.CreateWindowExW.assert_not_called()
        fake_user32.RegisterClassExW.assert_not_called()
        fake_user32.SetWindowsHookExW.assert_not_called()
        fake_user32.GetAsyncKeyState.assert_not_called()
        self.assertEqual(mic_winmm.get_winmm_call_counts(), winmm_before)

    def test_08_no_english_debug_text_on_graphic_primitives_and_click_marker(self):
        # 1) Sanitizer drops internal/English debug strings & keeps clean user-readable labels
        dirty_samples = [
            "Click depth",
            "Click depth 2",
            "Click depth: 3",
            "Click depth...",
            "Click here",
            "Click target",
            "Left click button",
            "double click",
            "click_depth",
            "clickDepth",
            "depth=2",
            "stroke_width=5",
            "scope=window",
            "@look_closer 12",
            '@uia {"name":"确定"}',
            "annotate_circle",
            "annotate_box",
            "draw_box",
            "click_marker",
            "desktop_annotate",
            "left",
            "window",
            "sh_cir_1234abcd",
            "{'action': 'click'}",
        ]
        for bad in dirty_samples:
            self.assertEqual(
                sanitize_graphic_annotation_text(bad),
                "",
                f"Expected debug string to be stripped: {bad!r}",
            )

        for clean in ("紫金港校区", "报错位置", "紫金港 -> 西湖", "重点区域", "搜索框"):
            self.assertEqual(sanitize_graphic_annotation_text(clean), clean)

        # 2) All 4 graphic primitives strip English debug text and render pixel-identically to empty text
        screen_rect = (0, 0, 640, 360)
        now = 200.0
        eng = ScreenAnnotateEngine(
            backend=MockAnnotateCanvasBackend(),
            get_screen_rect=lambda: screen_rect,
            get_last_capture_meta=lambda: {"scope": "screen", "bbox": screen_rect},
            enable_expiry_timer=False,
            clock=lambda: now,
        )
        try:
            r_cir_clean = eng.annotate_circle(cx=500, cy=500, radius=140, color="violet")
            img_cir_clean = render_sayhand_annotations_rgba(
                [SayHandAnnotation(**{**eng._items[0].__dict__, "ann_id": "sh_cir_fixed01"})],
                screen_rect,
                now=now,
                progress_override=1.0,
            )
            eng.annotate_clear()

            r_cir_dirty = eng.annotate_circle(cx=500, cy=500, radius=140, text="Click depth 2", color="violet")
            self.assertTrue(r_cir_dirty["ok"])
            self.assertEqual(r_cir_dirty["text"], "")
            img_cir_dirty = render_sayhand_annotations_rgba(
                [SayHandAnnotation(**{**eng._items[0].__dict__, "ann_id": "sh_cir_fixed01", "text": "Click depth 2"})],
                screen_rect,
                now=now,
                progress_override=1.0,
            )
            # Even if SayHandAnnotation.text is forced directly, renderer MUST NOT draw English debug text
            self.assertEqual(img_cir_clean.tobytes(), img_cir_dirty.tobytes())

            # Same check for annotate_box, annotate_arrow, annotate_path
            r_box = eng.annotate_box(x1=150, y1=150, x2=450, y2=350, text="Click target", color="red")
            r_arr = eng.annotate_arrow(x1=150, y1=150, x2=450, y2=350, text="depth=3", color="orange")
            r_pth = eng.annotate_path(points=[[100, 100], [300, 300], [600, 500]], text="click_depth", color="green")
            self.assertEqual(r_box["text"], "")
            self.assertEqual(r_arr["text"], "")
            self.assertEqual(r_pth["text"], "")

            # Clean Chinese label on circle & explicit annotate_text STILL render visibly
            eng.annotate_clear()
            r_cir_zh = eng.annotate_circle(cx=500, cy=500, radius=140, text="重点区域", color="violet")
            self.assertEqual(r_cir_zh["text"], "重点区域")
            img_cir_zh = render_sayhand_annotations_rgba(
                [SayHandAnnotation(**{**eng._items[0].__dict__, "ann_id": "sh_cir_fixed01"})],
                screen_rect,
                now=now,
                progress_override=1.0,
            )
            self.assertNotEqual(img_cir_clean.tobytes(), img_cir_zh.tobytes())

            r_txt = eng.annotate_text(x=500, y=500, text="西湖断桥", size="normal", color="blue")
            self.assertTrue(r_txt["ok"])
            self.assertEqual(r_txt["text"], "西湖断桥")
        finally:
            eng.shutdown()

        # 3) Legacy ScreenOverlayManager draw_box/draw_arrow & click_marker NEVER emit debug text
        ov = ScreenOverlayManager(
            backend=MockOverlayBackend(),
            cursor_backend=MockVirtualCursorBackend(),
            atmosphere_backend=MockSkydiveAtmosphereBackend(),
            get_screen_rect=lambda: screen_rect,
            get_last_capture_meta=lambda: {"scope": "screen", "bbox": screen_rect},
            enable_expiry_timer=False,
        )
        try:
            r_leg_box = ov.annotate("draw_box", x1=100, y1=100, x2=300, y2=240, text="Click depth 1", color="red")
            self.assertTrue(r_leg_box["ok"])
            self.assertEqual(r_leg_box["text"], "")

            # Direct OverlayAnnotation with forced debug text still renders identically to empty text
            ann_clean = OverlayAnnotation("a1", "draw_box", 100, 100, 300, 240, "", (239, 68, 68), "#ef4444", "screen", now, now + 10, 10.0)
            ann_dirty = OverlayAnnotation("a2", "draw_box", 100, 100, 300, 240, "Click depth...", (239, 68, 68), "#ef4444", "screen", now, now + 10, 10.0)
            self.assertEqual(
                render_annotations_rgba([ann_clean], screen_rect).tobytes(),
                render_annotations_rgba([ann_dirty], screen_rect).tobytes(),
            )

            # click_marker never stores button name in .text and never draws text
            r_clk = ov.flash_click_marker(320, 180, button="left", color="red")
            self.assertTrue(r_clk["ok"])
            self.assertEqual(r_clk["button"], "left")
            self.assertEqual(ov._click_markers[0].text, "")
            self.assertEqual(ov.snapshot()["active_click_markers"][0]["text"], "")
            self.assertEqual(ov.snapshot()["active_click_markers"][0]["button"], "left")
        finally:
            ov.close()

        # 4) parse_line_command & quick_desktop_action strip English debug suffixes
        p_dirty = parse_line_command("annotate_circle 420 350 65 Click depth 2 violet long")
        self.assertIsNotNone(p_dirty)
        self.assertEqual(p_dirty["step"]["text"], "")
        self.assertEqual(p_dirty["step"]["color"], "violet")
        self.assertEqual(p_dirty["step"]["stay"], "long")

        p_kv = parse_line_command("annotate_box 100 120 300 240 scope=window depth=1 color=red stay=keep")
        self.assertEqual(p_kv["step"]["text"], "")
        self.assertEqual(p_kv["step"]["color"], "red")
        self.assertEqual(p_kv["step"]["stay"], "keep")

        p_dir = parse_line_command('annotate_circle 420 350 65 "紫金港" @look_closer 12 violet')
        self.assertEqual(p_dir["step"]["text"], "紫金港")

        # quick_desktop_action strips debug text on graphic annotate while preserving annotate_text
        td = tempfile.TemporaryDirectory(prefix="sayhand-nodebug-")
        try:
            ov_q = ScreenOverlayManager(
                backend=MockOverlayBackend(),
                cursor_backend=MockVirtualCursorBackend(),
                atmosphere_backend=MockSkydiveAtmosphereBackend(),
                get_screen_rect=lambda: screen_rect,
                get_last_capture_meta=lambda: {"scope": "screen", "bbox": screen_rect},
                enable_expiry_timer=False,
            )
            dc_q = DesktopActionManager(
                config_path=Path(td.name) / "dc.json",
                executor=NullBlockedDesktopExecutor(),
                get_last_capture_meta=lambda: {"scope": "screen", "bbox": screen_rect},
                overlay_manager=ov_q,
                self_pid=99999,
                dodge_settle_s=0.0,
            )
            q_cir = dc_q.quick_desktop_action(
                {"action": "annotate", "kind": "circle", "x": 400, "y": 300, "radius": 60, "text": "Click depth 1"}
            )
            self.assertTrue(q_cir["ok"], q_cir)
            self.assertEqual(q_cir["text"], "")
            ov_q.close()
        finally:
            td.cleanup()

    def test_09_bound_window_auto_clear_on_close_hide_minimize_switch_and_browser_tab_change(self):
        fake_user32 = Mock()
        fake_user32.IsWindow.side_effect = AssertionError("Win32 IsWindow MUST NOT be called when window_probe is injected")
        fake_user32.GetForegroundWindow.side_effect = AssertionError("Win32 GetForegroundWindow MUST NOT be called")
        fake_user32.CreateWindowExW.side_effect = AssertionError("Win32 CreateWindowExW MUST NOT be called")

        # Verify browser detection helper
        self.assertTrue(is_browser_window_context(title="高德地图 - Google Chrome", process_name="chrome.exe"))
        self.assertTrue(is_browser_window_context(title="知乎 - Microsoft Edge", process_name="msedge.exe"))
        self.assertFalse(is_browser_window_context(title="notes.txt - Notepad", process_name="notepad.exe"))

        state = {
            "hwnd": 7711,
            "fg_hwnd": 7711,
            "exists": True,
            "visible": True,
            "minimized": False,
            "title": "高德地图 - 杭州 - Google Chrome",
            "process_name": "chrome.exe",
            "class_name": "Chrome_WidgetWin_1",
        }

        def probe(_hwnd=None):
            return dict(state)

        scenarios = [
            ("window_closed", {"exists": False}),
            ("window_hidden", {"visible": False}),
            ("window_minimized", {"minimized": True}),
            ("foreground_switched", {"fg_hwnd": 9999}),
            ("browser_tab_changed", {"title": "新标签页 - Google Chrome"}),
        ]

        with patch.object(sa, "_ann_user32", fake_user32), patch.object(so, "_ov_user32", fake_user32):
            for label, mutation in scenarios:
                state.update(
                    {
                        "hwnd": 7711,
                        "fg_hwnd": 7711,
                        "exists": True,
                        "visible": True,
                        "minimized": False,
                        "title": "高德地图 - 杭州 - Google Chrome",
                        "process_name": "chrome.exe",
                    }
                )
                atm = MockSkydiveAtmosphereBackend()
                ov = ScreenOverlayManager(
                    backend=MockOverlayBackend(),
                    cursor_backend=MockVirtualCursorBackend(),
                    atmosphere_backend=atm,
                    window_probe=probe,
                    get_screen_rect=lambda: (0, 0, 1920, 1080),
                    enable_expiry_timer=False,
                )
                try:
                    # Draw BOTH persistent SayHand circle+text (stay="keep") AND legacy draw_box
                    r_cir = ov.annotate_primitive(
                        {"action": "annotate_circle", "cx": 500, "cy": 400, "radius": 80, "stay": "keep"}
                    )
                    r_txt = ov.annotate_primitive(
                        {"action": "annotate_text", "x": 520, "y": 420, "text": "目标位置", "stay": "keep"}
                    )
                    r_box = ov.annotate("draw_box", x1=100, y1=100, x2=300, y2=240, color="red", duration_s=30)
                    self.assertTrue(r_cir["ok"] and r_txt["ok"] and r_box["ok"])
                    self.assertEqual(r_cir["bound_hwnd"], 7711)
                    self.assertEqual(r_cir["bound_title"], "高德地图 - 杭州 - Google Chrome")
                    self.assertTrue(r_cir["is_browser"])
                    self.assertEqual(r_box["bound_hwnd"], 7711)
                    self.assertTrue(r_box["is_browser"])
                    self.assertEqual(ov.annotate_engine.snapshot()["active_count"], 2)
                    self.assertEqual(ov.snapshot()["active_count"], 1)
                    self.assertEqual(ov.snapshot()["skydive"]["mode"], "annotating")

                    # Apply page close / hide / minimize / focus switch / browser tab change
                    state.update(mutation)
                    removed = ov.prune_stale_window_annotations()
                    self.assertGreaterEqual(removed, 3, f"Scenario {label} failed to clear all annotations")
                    self.assertEqual(ov.annotate_engine.snapshot()["active_count"], 0, f"SayHand not cleared for {label}")
                    self.assertEqual(ov.snapshot()["active_count"], 0, f"Legacy overlay not cleared for {label}")
                    self.assertEqual(ov.snapshot()["skydive"]["mode"], "idle", f"Skydive not reset to idle for {label}")
                    self.assertFalse(ov.annotate_engine._backend.visible)
                    self.assertFalse(ov._backend.visible)
                finally:
                    ov.close()

            # Non-browser window title change (e.g. Notepad unsaved *) MUST NOT falsely clear while same window is active
            state.update(
                {
                    "hwnd": 8822,
                    "fg_hwnd": 8822,
                    "exists": True,
                    "visible": True,
                    "minimized": False,
                    "title": "notes.txt - Notepad",
                    "process_name": "notepad.exe",
                    "class_name": "Notepad",
                }
            )
            eng_nb = ScreenAnnotateEngine(
                backend=MockAnnotateCanvasBackend(),
                window_probe=probe,
                get_screen_rect=lambda: (0, 0, 1920, 1080),
                enable_expiry_timer=False,
            )
            try:
                r_nb = eng_nb.annotate_circle(cx=400, cy=400, radius=70, stay="keep")
                self.assertTrue(r_nb["ok"])
                self.assertFalse(r_nb["is_browser"])
                state["title"] = "*notes.txt - Notepad"
                self.assertEqual(eng_nb.prune_stale_window_annotations(), 0)
                self.assertEqual(eng_nb.snapshot()["active_count"], 1)
                # Closing the non-browser window DOES clear it
                state["exists"] = False
                self.assertEqual(eng_nb.prune_stale_window_annotations(), 1)
                self.assertEqual(eng_nb.snapshot()["active_count"], 0)
            finally:
                eng_nb.shutdown()

        fake_user32.IsWindow.assert_not_called()
        fake_user32.GetForegroundWindow.assert_not_called()
        fake_user32.CreateWindowExW.assert_not_called()

    def test_10_same_window_retains_per_stay_and_zero_idle_polling_when_empty(self):
        import time

        fake_now = [2000.0]
        probe_calls = [0]
        state = {
            "hwnd": 5511,
            "fg_hwnd": 5511,
            "exists": True,
            "visible": True,
            "minimized": False,
            "title": "杭州西湖 - Microsoft Edge",
            "process_name": "msedge.exe",
        }

        def probe(_hwnd=None):
            probe_calls[0] += 1
            return dict(state)

        # Part A: Same window & same browser page stays alive per `stay` without false clear
        eng = ScreenAnnotateEngine(
            backend=MockAnnotateCanvasBackend(),
            window_probe=probe,
            get_screen_rect=lambda: (0, 0, 1920, 1080),
            enable_expiry_timer=False,
            clock=lambda: fake_now[0],
        )
        try:
            r_short = eng.annotate_circle(cx=400, cy=300, radius=70, stay="short")
            r_keep = eng.annotate_text(x=500, y=500, text="西湖", stay="keep")
            self.assertTrue(r_short["ok"] and r_keep["ok"])

            # At +3s on same page: both MUST remain alive
            fake_now[0] = 2003.0
            self.assertEqual(eng.prune_stale_window_annotations(now=fake_now[0]), 0)
            self.assertEqual(eng.snapshot(now=fake_now[0])["active_count"], 2)

            # At +7s on same page: short (~6s) expires, keep STILL stays alive
            fake_now[0] = 2007.0
            self.assertEqual(eng.prune_expired(now=fake_now[0]), 1)
            self.assertEqual(eng.snapshot(now=fake_now[0])["active_count"], 1)

            # At +500s on same page: keep STILL stays alive
            fake_now[0] = 2500.0
            self.assertEqual(eng.prune_stale_window_annotations(now=fake_now[0]), 0)
            self.assertEqual(eng.snapshot(now=fake_now[0])["active_count"], 1)

            # Now user closes/switches browser tab -> keep clears immediately!
            state["title"] = "百度一下 - Microsoft Edge"
            self.assertEqual(eng.prune_stale_window_annotations(now=fake_now[0]), 1)
            self.assertEqual(eng.snapshot(now=fake_now[0])["active_count"], 0)
        finally:
            eng.shutdown()

        # Part B: Lightweight watch thread runs ONLY while active annotations exist, and stops at 0 (0 idle polling!)
        state.update({"exists": True, "visible": True, "minimized": False, "fg_hwnd": 5511, "title": "杭州西湖 - Microsoft Edge"})
        probe_calls[0] = 0
        eng_w = ScreenAnnotateEngine(
            backend=MockAnnotateCanvasBackend(),
            window_probe=probe,
            window_watch_interval_s=0.05,
            enable_window_watch=True,
            get_screen_rect=lambda: (0, 0, 1920, 1080),
            enable_expiry_timer=False,
        )
        try:
            # Before any annotation: 0 watcher threads, 0 probe calls
            self.assertIsNone(eng_w._anim_thread)
            self.assertEqual(probe_calls[0], 0)

            r_w = eng_w.annotate_circle(cx=500, cy=500, radius=80, stay="keep")
            self.assertTrue(r_w["ok"])
            self.assertIsNotNone(eng_w._anim_thread)

            # Close bound window -> watcher clears automatically within a short window
            state["exists"] = False
            deadline = time.monotonic() + 1.5
            while time.monotonic() < deadline and eng_w.has_active_annotations():
                time.sleep(0.02)
            self.assertFalse(eng_w.has_active_annotations(), "Watcher thread did not auto-clear closed window annotation")
            if eng_w._anim_thread is not None:
                eng_w._anim_thread.join(timeout=0.5)
                self.assertFalse(eng_w._anim_thread.is_alive(), "Watcher thread must exit when no active annotations remain")

            # After clearing to 0, ZERO further polling occurs!
            calls_after_exit = probe_calls[0]
            time.sleep(0.12)
            self.assertEqual(probe_calls[0], calls_after_exit, "Polling continued with 0 active annotations!")
        finally:
            eng_w.shutdown()

    def test_11_plateless_red_blue_pen_multiline_math_transparent_bg_and_font_fallback(self):
        # 1) resolve_text_plate_colors & is_plateless_mode semantics
        self.assertTrue(sa.is_plateless_mode("none"))
        self.assertTrue(sa.is_plateless_mode("transparent"))
        self.assertTrue(sa.is_plateless_mode("无底板"))
        self.assertTrue(sa.is_plateless_mode(False))
        self.assertFalse(sa.is_plateless_mode(None))
        self.assertFalse(sa.is_plateless_mode("dark"))

        p_none, t_red, halo_red = resolve_text_plate_colors((239, 68, 68), plate="none")
        self.assertEqual(p_none, (0, 0, 0))
        self.assertEqual(t_red, (239, 68, 68))
        self.assertEqual(halo_red, (255, 255, 255))

        # 2) Render multiline red-pen math annotation with plate="none"
        screen_rect = (0, 0, 960, 540)
        now = 300.0
        eng = ScreenAnnotateEngine(
            backend=MockAnnotateCanvasBackend(),
            get_screen_rect=lambda: screen_rect,
            get_last_capture_meta=lambda: {"scope": "screen", "bbox": screen_rect},
            enable_expiry_timer=False,
            clock=lambda: now,
        )
        try:
            math_text = "解：x² - 4 = 0\n得 x = ±2，√4 = 2\n且 x ≤ 3 ≠ 0 ≈ 2.0，π/2 ∠ ⊥ ∥ ∞ ∑ ∫ ⇒ ⊂"
            r_red = eng.annotate_text(
                x=200,
                y=260,
                text=math_text,
                size="normal",
                color="red",
                plate="none",
                stay="keep",
            )
            self.assertTrue(r_red["ok"], r_red)
            self.assertEqual(r_red["plate"], "none")
            self.assertEqual(r_red["plate_mode"], "none")
            self.assertTrue(r_red["keep"])
            self.assertIn("\n", r_red["text"])

            img = render_sayhand_annotations_rgba(eng._items, screen_rect, now=now, progress_override=1.0)
            self.assertIsNotNone(img)
            bbox = img.getchannel("A").getbbox()
            self.assertIsNotNone(bbox, "Plateless red math text rendered empty image")
            bx1, by1, bx2, by2 = bbox
            # Multiline text must span tall enough for multiple rows (3 lines at 24px > 60px)
            self.assertGreater(by2 - by1, 60, f"Expected multiline vertical height, got bbox={bbox}")

            # Verify strong red ink pixels exist AND interior/corner background inside bbox is genuinely transparent (alpha == 0)
            red_ink_pixels = 0
            transparent_inside_bbox = 0
            total_inside_bbox = 0
            px_access = img.load()
            for yy in range(by1, by2):
                for xx in range(bx1, bx2):
                    r_v, g_v, b_v, a_v = px_access[xx, yy]
                    total_inside_bbox += 1
                    if a_v == 0:
                        transparent_inside_bbox += 1
                    elif a_v >= 180 and r_v >= 190 and g_v <= 110 and b_v <= 110:
                        red_ink_pixels += 1
            self.assertGreater(red_ink_pixels, 150, f"Expected crisp red ink pixels, got {red_ink_pixels}")
            # A solid plate would have ~0% transparent pixels inside its bbox; plateless text MUST be mostly transparent background!
            transparent_ratio = transparent_inside_bbox / float(max(1, total_inside_bbox))
            self.assertGreater(
                transparent_ratio,
                0.55,
                f"Expected transparent background inside text bbox (no opaque plate), got ratio={transparent_ratio:.3f}",
            )

            # Verify corner pixels right outside glyph strokes are completely transparent (0,0,0,0)
            self.assertEqual(px_access[0, 0][3], 0)
            self.assertEqual(px_access[screen_rect[2] - 1, screen_rect[3] - 1][3], 0)

            # 3) Verify extended math fallback font renders symbols missing from YaHei (⇒, ⊂) without tofu!
            fonts = sa._load_annotate_font_chain(24)
            self.assertGreaterEqual(len(fonts), 1)
            runs = sa._split_font_runs("解：x² ⇒ x ∈ ℝ，A ⊂ B", fonts)
            self.assertTrue(len(runs) >= 1)
            if len(fonts) >= 2:
                # At least one math fallback font should be picked for symbols like ⇒ or ⊂
                used_fonts = {id(f) for _, f in runs}
                self.assertGreaterEqual(len(used_fonts), 2, f"Expected math fallback font in runs: {runs}")

            # 4) Verify blue pen + auto line-wrapping on long single-line explanation
            eng.annotate_clear()
            long_step = "解法一：设原方程为 x² - 5x + 6 = 0，因式分解得 (x - 2)(x - 3) = 0，因此 x₁ = 2 或 x₂ = 3。"
            r_blue = eng.annotate_text(
                x=150,
                y=200,
                text=long_step,
                size="normal",
                color="blue",
                plate="none",
                max_line_width_px=260,
                stay="long",
            )
            self.assertTrue(r_blue["ok"], r_blue)
            img_b = render_sayhand_annotations_rgba(eng._items, screen_rect, now=now, progress_override=1.0)
            bb_b = img_b.getchannel("A").getbbox()
            self.assertIsNotNone(bb_b)
            # Wrapped to <= 260px (+small pad/stroke) and taller than 1 line
            self.assertLessEqual(bb_b[2] - bb_b[0], 290, f"Auto-wrap exceeded max_line_width_px: {bb_b}")
            self.assertGreater(bb_b[3] - bb_b[1], 56, f"Expected wrapped multiline height: {bb_b}")

            # 5) Graphic sanitizer protection remains completely intact
            self.assertEqual(sanitize_graphic_annotation_text("Click depth 2"), "")
            r_cir_guard = eng.annotate_circle(cx=500, cy=500, radius=60, text="Click target", color="red")
            self.assertEqual(r_cir_guard["text"], "")
        finally:
            eng.shutdown()

        # 6) parse_line_command supports plate=none / none + \n for annotate_text
        p1 = parse_line_command(r'annotate_text 680 260 "解：x² - 4 = 0\n得 x = ±2" normal red plate=none keep')
        self.assertIsNotNone(p1)
        self.assertEqual(p1["step"]["action"], "annotate_text")
        self.assertEqual(p1["step"]["color"], "red")
        self.assertEqual(p1["step"]["plate"], "none")
        self.assertEqual(p1["step"]["stay"], "keep")
        self.assertIn("\n", p1["step"]["text"])

        p2 = parse_line_command('annotate_text 680 340 "答：选 B" small blue none long')
        self.assertIsNotNone(p2)
        self.assertEqual(p2["step"]["plate"], "none")
        self.assertEqual(p2["step"]["color"], "blue")
        self.assertEqual(p2["step"]["size"], "small")
        self.assertEqual(p2["step"]["stay"], "long")

    def test_12_exam_tutoring_intent_complex_plan_upgrade_hires_capture_and_prompt(self):
        exam_goals = [
            "帮我做一下屏幕上的数学试卷，把答案写在旁边",
            "辅导数学：解这道题并写出来",
            "用红笔批改这套电子试卷，在右侧空白处写步骤和答案",
            "请帮我做题，把第1到第3道填空题答案写在旁边",
            "帮我读题并算一下这道数学公式",
            "读一下屏幕上的数学公式",
            "Solve this math worksheet and annotate answers beside each problem",
        ]
        for g in exam_goals:
            self.assertTrue(gui._is_exam_tutoring_goal(g), f"Missed exam tutoring intent: {g!r}")
            self.assertTrue(gui._is_complex_plan_goal(g), f"Exam goal did not upgrade complex plan: {g!r}")
            self.assertTrue(gui._needs_deep_research_plan(g), f"Exam goal did not enable deep plan: {g!r}")

        # Normal non-exam goals MUST NOT trigger exam mode
        for non_exam in (
            "打开网易云音乐播一首歌",
            "查一下杭州今天天气",
            "把浙大紫金港到西湖的路线用笔画出来",
            "关掉多余的浏览器标签页",
        ):
            self.assertFalse(gui._is_exam_tutoring_goal(non_exam), f"False-positive exam intent: {non_exam!r}")

        # Complex plan upgrade sets reasoning effort to "medium" for both Gemini and OpenAI auto settings
        self.assertEqual(
            gui._gui_effort(gui.GUI_PROVIDER_GEMINI, gui.DEFAULT_GUI_PRIMARY_MODEL, "auto", planning=True, deep_plan=True),
            "medium",
        )
        self.assertEqual(
            gui._gui_effort(gui.GUI_PROVIDER_OPENAI, gui.DEFAULT_OPENAI_GUI_MODEL, "auto", planning=True, deep_plan=True),
            "medium",
        )

        # End-to-end offline run_goal on synthetic 2560x1368 exam sheet verifies:
        # 1) high-res capture (max_width == 1920, jpeg_quality == 85 -> output width 1920)
        # 2) deep_plan=True & exam_mode=True in call_meta + 2x look_closer & red-pen margin guidance in round prompt
        # 3) batch plateless red-pen annotate_text without touching mouse/keyboard
        self.assertEqual(gui.EXAM_TUTORING_CAPTURE_MAX_WIDTH, 1920)
        self.assertEqual(gui.EXAM_TUTORING_CAPTURE_QUALITY, 85)
        env = _SyntheticMapEnv()
        env.win_rect = (0, 0, 2560, 1368)
        env.win["rect"] = env.win_rect
        env.win["title"] = "2026 高一数学期中试卷.pdf - Microsoft Edge"
        env.img = Image.new("RGB", (2560, 1368), (248, 250, 252))
        env.grab = lambda bbox=None, *, all_screens=True, include_layered_windows=False: (
            env.img.copy()
            if bbox is None
            else env.img.crop((max(0, int(bbox[0])), max(0, int(bbox[1])), min(2560, int(bbox[2])), min(1368, int(bbox[3]))))
        )
        seen_capture_kwargs = []
        seen_call_meta = []
        seen_prompts = []
        seen_efforts = []

        sv = sf.ScreenVisionManager(
            grabber=env.grab,
            window_provider=env.window_provider,
            self_pid=99999,
        )
        orig_capture = sv.capture

        def _spy_capture(*a, **kw):
            seen_capture_kwargs.append(dict(kw))
            return orig_capture(*a, **kw)

        sv.capture = _spy_capture
        ov = ScreenOverlayManager(
            backend=MockOverlayBackend(),
            cursor_backend=MockVirtualCursorBackend(),
            atmosphere_backend=MockSkydiveAtmosphereBackend(),
            get_last_capture_meta=sv.get_last_capture_meta,
            get_screen_rect=lambda: (0, 0, 1920, 1080),
            enable_expiry_timer=False,
        )
        ex = _MapDesktopExec(env.win)
        td = tempfile.TemporaryDirectory(prefix="exam-e2e-")
        rounds = [0]

        def _exam_caller(**kw):
            rounds[0] += 1
            seen_call_meta.append(dict(kw.get("meta") or {}))
            seen_prompts.append(str(kw.get("prompt_text") or ""))
            seen_efforts.append(str(kw.get("thinking_level") or kw.get("reasoning_effort") or ""))
            if rounds[0] == 1:
                return {
                    "status": "continue",
                    "thought": "看清第1、2题，在题目右侧空白处用无底板红笔批量写出步骤和答案。",
                    "steps": [
                        {
                            "action": "annotate_text",
                            "x": 680,
                            "y": 240,
                            "text": "解：x² - 4 = 0\n得 x = ±2，√4 = 2",
                            "size": "normal",
                            "color": "red",
                            "plate": "none",
                            "stay": "keep",
                        },
                        {
                            "action": "annotate_text",
                            "x": 680,
                            "y": 480,
                            "text": "答：选 B（x ≥ 1）",
                            "size": "normal",
                            "color": "red",
                            "plate": "none",
                            "stay": "keep",
                        },
                    ],
                    "message": "已在试卷空白处红笔批注第1、2题答案。",
                }
            return {
                "status": "done",
                "thought": "两道题红笔旁注已完成且清晰不压原题。",
                "steps": [],
                "message": "已在试卷右侧空白处用红笔写好第1、2题解题步骤和答案。",
            }

        with patch.object(sf, "_user32", None, create=True), patch.object(da, "_user32", None, create=True):
            dc = DesktopActionManager(
                config_path=Path(td.name) / "dc.json",
                executor=ex,
                get_last_capture_meta=sv.get_last_capture_meta,
                overlay_manager=ov,
                self_pid=99999,
                dodge_settle_s=0.0,
            )
            ga = GuiAgentManager(
                desktop_actions=dc,
                screen_vision=sv,
                screen_overlay=ov,
                config_path=Path(td.name) / "dc.json",
                vision_caller=_exam_caller,
                allow_external=False,
                enable_fast_path=True,
            )
            try:
                res = ga.run_goal("帮我辅导这张数学试卷，把答案写在旁边")
                self.assertTrue(res["ok"], res)
                self.assertEqual(res["status"], "done")
                self.assertEqual(ex.mutating_calls, [])
                # High-resolution capture upgraded for exam reading (1920px / quality 85)
                self.assertTrue(seen_capture_kwargs)
                self.assertGreaterEqual(int(seen_capture_kwargs[0].get("max_width") or 0), 1920)
                self.assertGreaterEqual(int(seen_capture_kwargs[0].get("jpeg_quality") or 0), 85)
                self.assertEqual(int(sv.snapshot().get("last_frame_size", [0])[0]), 1920)
                # Complex plan & exam_mode upgraded (including runtime medium reasoning effort & 2x look_closer guidance)
                self.assertTrue(seen_call_meta[0].get("deep_plan"))
                self.assertTrue(seen_call_meta[0].get("exam_mode"))
                self.assertEqual(seen_efforts[0], "medium")
                self.assertIn('plate="none"', seen_prompts[0])
                self.assertIn("look_closer", seen_prompts[0])
                self.assertIn("2x", seen_prompts[0])
                for math_kw in ("分式", "指数", "根号", "上下标", "look_closer", "2x"):
                    self.assertIn(math_kw, gui.GUI_AGENT_VISION_SYSTEM_PROMPT)
                    self.assertIn(math_kw, gui.GUI_AGENT_STREAM_SYSTEM_PROMPT)
                # Both plateless red-pen notes remain alive on screen after task completion
                snap = ov.annotate_engine.snapshot()
                self.assertEqual(snap["active_count"], 2)
                self.assertTrue(all(a["plate_mode"] == "none" for a in snap["active_annotations"]))
                self.assertTrue(all(a["color_name"] == "red" for a in snap["active_annotations"]))
            finally:
                ov.close()
                td.cleanup()

    def test_13_bound_window_scroll_and_page_turn_auto_clear_and_unscrolled_retention(self):
        # Part A: window_probe scroll_seq / scrolled signal clears ONLY when scrolled; unscrolled stays intact
        state = {
            "hwnd": 7711,
            "fg_hwnd": 7711,
            "exists": True,
            "visible": True,
            "minimized": False,
            "title": "数学试卷.pdf - Microsoft Edge",
            "process_name": "msedge.exe",
            "scroll_seq": 10,
            "scrolled": False,
        }

        def probe(_hwnd=None):
            return dict(state)

        eng = ScreenAnnotateEngine(
            backend=MockAnnotateCanvasBackend(),
            window_probe=probe,
            get_screen_rect=lambda: (0, 0, 1920, 1080),
            enable_expiry_timer=False,
        )
        try:
            r1 = eng.annotate_text(x=680, y=260, text="解：x = ±2", color="red", plate="none", stay="keep")
            self.assertTrue(r1["ok"])
            self.assertEqual(r1["bound_hwnd"], 7711)
            # No scroll yet -> annotation stays alive
            self.assertEqual(eng.prune_stale_window_annotations(), 0)
            self.assertEqual(eng.snapshot()["active_count"], 1)

            # Scrolling a DIFFERENT window hwnd (8822) MUST NOT clear hwnd 7711's annotation
            clr_other = eng.notify_window_scroll(hwnd=8822, reason="other_window_scroll")
            self.assertEqual(clr_other["cleared_count"], 0)
            self.assertEqual(eng.snapshot()["active_count"], 1)

            # Scroll sequence changes on bound window 7711 -> auto-clears immediately
            state["scroll_seq"] = 11
            self.assertEqual(eng.prune_stale_window_annotations(), 1)
            self.assertEqual(eng.snapshot()["active_count"], 0)
            self.assertFalse(eng._backend.visible)

            # Re-annotate, then verify boolean scrolled=True flag also clears
            state["scrolled"] = False
            r2 = eng.annotate_text(x=680, y=320, text="答：A", color="red", plate="none", stay="keep")
            self.assertTrue(r2["ok"])
            self.assertEqual(eng.prune_stale_window_annotations(), 0)
            state["scrolled"] = True
            self.assertEqual(eng.prune_stale_window_annotations(), 1)
            self.assertEqual(eng.snapshot()["active_count"], 0)
        finally:
            eng.shutdown()

        # Part B: Parasite desktop_act scroll & desktop_hotkey PageDown/PageUp auto-clear bound annotations
        class _ScrollableExamExec(_MapDesktopExec):
            def scroll_at(self, x, y, delta, *, is_aborted=None):
                self.mutating_calls.append(("scroll", x, y, delta))
                return {"ok": True, "x": x, "y": y, "delta": delta, "effect_status": "SUCCESS"}

            def send_hotkey(self, canon, vks, *, extended=False, is_aborted=None):
                self.mutating_calls.append(("hotkey", canon))
                return {"ok": True, "keys": canon, "events_sent": 2 * len(vks)}

        win_exam = {
            "hwnd": 7711,
            "pid": 33333,
            "title": "数学试卷.pdf - Microsoft Edge",
            "process_name": "msedge.exe",
            "class_name": "Chrome_WidgetWin_1",
            "rect": (100, 80, 1300, 880),
            "visible": True,
            "minimized": False,
            "cloaked": False,
        }
        td = tempfile.TemporaryDirectory(prefix="scroll-clear-")
        ov = ScreenOverlayManager(
            backend=MockOverlayBackend(),
            cursor_backend=MockVirtualCursorBackend(),
            atmosphere_backend=MockSkydiveAtmosphereBackend(),
            window_probe=lambda _h=None: {
                "hwnd": 7711,
                "fg_hwnd": 7711,
                "exists": True,
                "visible": True,
                "minimized": False,
                "title": win_exam["title"],
                "process_name": "msedge.exe",
            },
            get_last_capture_meta=lambda: {"scope": "window", "bbox": win_exam["rect"], "hwnd": 7711, "window_title": win_exam["title"]},
            get_screen_rect=lambda: (0, 0, 1920, 1080),
            enable_expiry_timer=False,
        )
        ex_s = _ScrollableExamExec(win_exam)
        dc_s = DesktopActionManager(
            config_path=Path(td.name) / "dc.json",
            executor=ex_s,
            get_last_capture_meta=lambda: {"scope": "window", "bbox": win_exam["rect"], "hwnd": 7711, "window_title": win_exam["title"]},
            overlay_manager=ov,
            self_pid=99999,
            dodge_settle_s=0.0,
        )
        try:
            # 1) Draw red-pen margin note -> execute scroll -> auto-cleared!
            r_ann = ov.annotate_primitive(
                {"action": "annotate_text", "x": 700, "y": 300, "text": "解：x = ±2", "color": "red", "plate": "none", "stay": "keep"}
            )
            self.assertTrue(r_ann["ok"])
            self.assertEqual(ov.annotate_engine.snapshot()["active_count"], 1)

            res_scroll = dc_s.desktop_act([{"action": "scroll", "x_norm": 500, "y_norm": 500, "delta": -360}])
            self.assertTrue(res_scroll["ok"], res_scroll)
            self.assertEqual(ov.annotate_engine.snapshot()["active_count"], 0)
            self.assertEqual(ov.snapshot()["skydive"]["mode"], "idle")

            # 2) Draw note -> send non-paging hotkey (ctrl+c) -> MUST stay alive! Then PageDown -> auto-cleared!
            r_ann2 = ov.annotate_primitive(
                {"action": "annotate_text", "x": 700, "y": 360, "text": "答：C", "color": "red", "plate": "none", "stay": "keep"}
            )
            self.assertTrue(r_ann2["ok"])
            res_copy = dc_s.desktop_hotkey("ctrl+c")
            self.assertTrue(res_copy["ok"])
            self.assertEqual(ov.annotate_engine.snapshot()["active_count"], 1)

            res_pgdn = dc_s.desktop_hotkey("pagedown")
            self.assertTrue(res_pgdn["ok"])
            self.assertEqual(ov.annotate_engine.snapshot()["active_count"], 0)

            # 3) Draw note -> PageUp -> auto-cleared!
            r_ann3 = ov.annotate_primitive(
                {"action": "annotate_text", "x": 700, "y": 420, "text": "答：D", "color": "blue", "plate": "none", "stay": "keep"}
            )
            self.assertTrue(r_ann3["ok"])
            res_pgup = dc_s.desktop_hotkey("pageup")
            self.assertTrue(res_pgup["ok"])
            self.assertEqual(ov.annotate_engine.snapshot()["active_count"], 0)
        finally:
            ov.close()
            td.cleanup()

        # Part C: EventGatedLiveVisionStream visual_change callback clears on large content scroll (MAD >= 16), ignores tiny diff
        import relay_bridge as rb

        ov_rb = ScreenOverlayManager(
            backend=MockOverlayBackend(),
            cursor_backend=MockVirtualCursorBackend(),
            atmosphere_backend=MockSkydiveAtmosphereBackend(),
            window_probe=lambda _h=None: {"hwnd": 7711, "fg_hwnd": 7711, "exists": True, "visible": True, "minimized": False, "title": "试卷"},
            get_screen_rect=lambda: (0, 0, 1920, 1080),
            enable_expiry_timer=False,
        )
        try:
            dummy_bridge = type("_DummyBridge", (), {})()
            dummy_bridge._shutdown = sa.threading.Event()
            dummy_bridge.screen_overlay = ov_rb

            ov_rb.annotate_primitive(
                {"action": "annotate_text", "x": 650, "y": 300, "text": "答：2", "color": "red", "plate": "none", "stay": "keep"}
            )
            self.assertEqual(ov_rb.annotate_engine.snapshot()["active_count"], 1)
            # Small visual jitter (MAD=4.0) MUST NOT clear
            rb.VoiceCompanionBridge._on_live_vision_visual_change(dummy_bridge, {"hwnd": 7711, "mad": 4.0})
            self.assertEqual(ov_rb.annotate_engine.snapshot()["active_count"], 1)
            # Large scroll jump (MAD=24.0) on bound window 7711 MUST auto-clear
            rb.VoiceCompanionBridge._on_live_vision_visual_change(dummy_bridge, {"hwnd": 7711, "mad": 24.0})
            self.assertEqual(ov_rb.annotate_engine.snapshot()["active_count"], 0)
        finally:
            ov_rb.close()

    def test_14_prompt_and_live_setup_payload_budgets_strictly_met(self):
        import json

        stream_bytes = len(gui.GUI_AGENT_STREAM_SYSTEM_PROMPT.encode("utf-8"))
        self.assertLess(
            stream_bytes,
            3716,
            f"GUI_AGENT_STREAM_SYSTEM_PROMPT exceeded 3716B budget: {stream_bytes}B",
        )
        self.assertIn("plate=none", gui.GUI_AGENT_STREAM_SYSTEM_PROMPT)
        self.assertIn('plate="none"', gui.GUI_AGENT_VISION_SYSTEM_PROMPT)
        self.assertIn("严禁仅凭低清画面流直接回答", glc.GEMINI_LIVE_SYSTEM_PROMPT)
        self.assertIn("look_at_screen", glc.GEMINI_LIVE_SYSTEM_PROMPT)
        self.assertIn("operate_desktop", glc.GEMINI_LIVE_SYSTEM_PROMPT)

        client = glc.GeminiLiveClient(glc.GeminiLiveConfig(), allow_external=False)
        setup_payload = client.build_setup_payload()
        setup_bytes = len(json.dumps(setup_payload, ensure_ascii=False).encode("utf-8"))
        tools_bytes = len(
            json.dumps(setup_payload["setup"]["tools"][0]["functionDeclarations"], ensure_ascii=False).encode("utf-8")
        )
        self.assertLessEqual(setup_bytes, 16384, f"Live setup exceeded 16384B budget: {setup_bytes}B")
        self.assertLessEqual(tools_bytes, 9000, f"Live tools exceeded 9000B budget: {tools_bytes}B")


if __name__ == "__main__":
    unittest.main(verbosity=2)
