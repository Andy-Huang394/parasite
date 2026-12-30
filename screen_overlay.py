"""Transparent click-through Win32 screen annotation overlay & `desktop_annotate` tool.

Designed for parasite v37 (backend_version=37):
- Pure Python stdlib (`ctypes` Win32 layered window APIs) + existing Pillow renderer.
- Zero new third-party dependencies.
- Extended window styles strictly enforce click-through & no focus theft:
    WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW
- High-DPI zero-offset coordinate mapping using `screen_frames.get_last_capture_meta()`
  (maps 0..1000 normalized coordinates to physical screen pixels).
- Supports 4 actions: `draw_box`, `draw_arrow`, `label`, `clear`.
- Auto-expires annotations after `duration_s` (default 12s) and clears immediately on Esc / emergency_stop.
- Clean backend injection (`OverlayBackend` / `MockOverlayBackend` / `NullBlockedOverlayBackend`)
  guarantees automated tests NEVER create a real topmost Win32 overlay window.
"""

from __future__ import annotations

from collections import deque
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import math
import os
import re
import threading
import time
from typing import Any, Callable, Deque, Dict, List, Optional, Protocol, Sequence, Tuple
import uuid

try:
    from PIL import Image, ImageDraw, ImageFont
except ImportError:  # pragma: no cover - Pillow checked at runtime
    Image = None  # type: ignore
    ImageDraw = None  # type: ignore
    ImageFont = None  # type: ignore

from screen_annotate import (
    DEFAULT_WINDOW_WATCH_INTERVAL_S,
    _invoke_window_probe,
    evaluate_bound_window_invalidation,
    is_browser_window_context,
    probe_win32_window_context,
    sanitize_graphic_annotation_text,
)
from screen_frames import (
    ensure_dpi_awareness,
    enumerate_windows_z_order_win32,
    get_last_capture_meta as get_standalone_last_capture_meta,
    get_virtual_screen_rect_win32,
    select_target_business_window,
)


SCREEN_OVERLAY_VERSION = 45
SCREEN_OVERLAY_TOOL_NAME = "desktop_annotate"
SCREEN_OVERLAY_TOOL_NAMES: Tuple[str, ...] = (SCREEN_OVERLAY_TOOL_NAME,)

# Independent transparent click-through virtual AI cursor constants (v44)
VIRTUAL_CURSOR_CANVAS_SIZE = 128
VIRTUAL_CURSOR_HOTSPOT: Tuple[int, int] = (44, 44)
DEFAULT_VIRTUAL_CURSOR_GLIDE_MS = 240
DEFAULT_VIRTUAL_CURSOR_FPS = 60
DEFAULT_VIRTUAL_CURSOR_RIPPLE_MS = 180

ANNOTATE_ACTIONS: Tuple[str, ...] = ("draw_box", "draw_arrow", "label", "clear")
ANNOTATE_SCOPES: Tuple[str, ...] = ("window", "screen")
DEFAULT_ANNOTATE_DURATION_S = 12.0
MIN_ANNOTATE_DURATION_S = 1.0
MAX_ANNOTATE_DURATION_S = 60.0
DEFAULT_CLICK_MARKER_DURATION_S = 0.45
MIN_CLICK_MARKER_DURATION_S = 0.1
MAX_CLICK_MARKER_DURATION_S = 3.0
DEFAULT_CLICK_MARKER_RADIUS_PX = 20
MAX_ACTIVE_CLICK_MARKERS = 6
MAX_ACTIVE_ANNOTATIONS = 20
MAX_OVERLAY_AUDIT_LOG = 30

# Win32 layered click-through window style constants (exported for verification)
WS_POPUP = 0x80000000
WS_EX_TOPMOST = 0x00000008
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_LAYERED = 0x00080000
WS_EX_NOACTIVATE = 0x08000000

OVERLAY_REQUIRED_EX_STYLE = (
    WS_EX_LAYERED
    | WS_EX_TRANSPARENT
    | WS_EX_TOPMOST
    | WS_EX_NOACTIVATE
    | WS_EX_TOOLWINDOW
)
CAPSULE_REQUIRED_EX_STYLE = (
    WS_EX_LAYERED
    | WS_EX_TOPMOST
    | WS_EX_NOACTIVATE
    | WS_EX_TOOLWINDOW
)

# Win32 display affinity flag: excludes overlay windows from desktop capture / vision models (0 D1 pollution)
WDA_NONE = 0x00000000
WDA_EXCLUDEFROMCAPTURE = 0x00000011

# Skydive Visual Atmosphere Layer constants (Stage 1 / item 251 + Stage 2 / item 252 annotating + item 261 ahead)
SKYDIVE_MODES: Tuple[str, ...] = ("idle", "listening", "thinking", "ahead", "acting", "annotating")
SKYDIVE_MODE_ALIASES: Dict[str, str] = {
    "idle": "idle",
    "stopped": "idle",
    "stop": "idle",
    "off": "idle",
    "hidden": "idle",
    "none": "idle",
    "listening": "listening",
    "listen": "listening",
    "recording": "listening",
    "live": "listening",
    "live_duplex": "listening",
    "thinking": "thinking",
    "think": "thinking",
    "planning": "thinking",
    "waiting": "thinking",
    "live_thinking": "thinking",
    "speaking": "thinking",
    "ahead": "ahead",
    "preflight": "ahead",
    "prewarm": "ahead",
    "warmup": "ahead",
    "speculative": "ahead",
    "acting": "acting",
    "act": "acting",
    "executing": "acting",
    "operating": "acting",
    "running": "acting",
    "annotating": "annotating",
    "annotate": "annotating",
    "drawing": "annotating",
    "marking": "annotating",
}
SKYDIVE_MODE_STYLES: Dict[str, Dict[str, Any]] = {
    "listening": {
        "primary_rgb": (34, 211, 238),    # cyan
        "secondary_rgb": (59, 130, 246),  # bright blue
        "dot_rgb": (56, 217, 192),        # mint-cyan
        "label": "正在监控 · 聆听中",
        "breath_hz": 0.55,
        "flow_speed": 1.15,
    },
    "thinking": {
        "primary_rgb": (99, 102, 241),    # indigo-blue
        "secondary_rgb": (168, 85, 247),  # violet
        "dot_rgb": (129, 140, 248),       # periwinkle
        "label": "正在监控 · 思考中",
        "breath_hz": 0.75,
        "flow_speed": 1.55,
    },
    "ahead": {
        "primary_rgb": (245, 158, 11),    # warm amber-gold preflight glow
        "secondary_rgb": (56, 189, 248),  # luminous sky-blue accent
        "dot_rgb": (251, 191, 36),        # amber pulse dot
        "label": "正在监控 · 抢跑预热",
        "breath_hz": 1.15,
        "flow_speed": 2.25,
    },
    "acting": {
        "primary_rgb": (168, 85, 247),    # vivid violet
        "secondary_rgb": (56, 189, 248),  # luminous sky-blue
        "dot_rgb": (192, 132, 252),       # lavender pulse
        "label": "正在监控 · 执行中",
        "breath_hz": 1.05,
        "flow_speed": 2.05,
    },
    "annotating": {
        "primary_rgb": (139, 92, 246),    # SayHand blue-violet brush glow
        "secondary_rgb": (236, 72, 153),  # luminous magenta-pink accent
        "dot_rgb": (167, 139, 250),       # soft violet pulse
        "label": "正在监控 · 标注中",
        "breath_hz": 0.85,
        "flow_speed": 1.65,
    },
    "idle": {
        "primary_rgb": (0, 0, 0),
        "secondary_rgb": (0, 0, 0),
        "dot_rgb": (148, 163, 184),
        "label": "",
        "breath_hz": 0.0,
        "flow_speed": 0.0,
    },
}
SKYDIVE_DEFAULT_FPS = 30
SKYDIVE_BORDER_GLOW_DEPTH_PX = 34
SKYDIVE_CAPSULE_WIDTH_PX = 296
SKYDIVE_CAPSULE_HEIGHT_PX = 42
SKYDIVE_CAPSULE_TOP_MARGIN_PX = 14
SKYDIVE_FADE_OUT_S = 0.22
DEFAULT_VIRTUAL_CURSOR_MOVE_MS = 180

NAMED_OVERLAY_COLORS: Dict[str, Tuple[int, int, int]] = {
    "cyan": (56, 217, 192),
    "teal": (45, 212, 191),
    "red": (239, 68, 68),
    "rose": (244, 63, 94),
    "orange": (249, 115, 22),
    "amber": (245, 158, 11),
    "yellow": (250, 204, 21),
    "green": (34, 197, 94),
    "emerald": (16, 185, 129),
    "blue": (59, 130, 246),
    "sky": (56, 189, 248),
    "purple": (168, 85, 247),
    "violet": (139, 92, 246),
    "pink": (236, 72, 153),
    "white": (248, 250, 252),
    "红": (239, 68, 68),
    "红色": (239, 68, 68),
    "黄": (245, 158, 11),
    "黄色": (245, 158, 11),
    "橙": (249, 115, 22),
    "橙色": (249, 115, 22),
    "绿": (34, 197, 94),
    "绿色": (34, 197, 94),
    "蓝": (59, 130, 246),
    "蓝色": (59, 130, 246),
    "青": (56, 217, 192),
    "青色": (56, 217, 192),
    "紫": (168, 85, 247),
    "紫色": (168, 85, 247),
    "白": (248, 250, 252),
    "白色": (248, 250, 252),
}

_HEX_COLOR_RE = re.compile(r"^#?([0-9a-fA-F]{6})$")


def build_overlay_tool_declarations() -> List[Dict[str, Any]]:
    """Return the native Gemini Live Function Calling declaration for `desktop_annotate`."""
    return [
        {
            "name": SCREEN_OVERLAY_TOOL_NAME,
            "description": (
                "【透明点击穿透屏幕画框标注】在用户屏幕上叠加透明点击穿透、不抢焦点的高亮标注"
                "（基于最近一次 `look_at_screen` 帧的 0–1000 归一化坐标，高 DPI 零偏移）。"
                "支持 4 种动作：draw_box（高亮圆角框 + 可选顶部标签）、draw_arrow（指向箭头 + 标签）、"
                "label（悬浮文字标注）、clear（立即清空全部标注）。"
                "当用户要求「帮我标出/指出/圈出屏幕上哪里报错/那个按钮在哪」时优先调用；"
                "标注默认 12 秒自动清除，用户按 Esc 急停也会一键清空。"
            ),
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "action": {
                        "type": "STRING",
                        "enum": ["draw_box", "draw_arrow", "label", "clear"],
                        "description": "标注动作：draw_box（圆角框）、draw_arrow（指向箭头）、label（悬浮文字）、clear（清空全部）。",
                    },
                    "x1": {
                        "type": "NUMBER",
                        "description": "起点或左上角水平归一化坐标（0 到 1000）。draw_box/draw_arrow/label 必填。",
                    },
                    "y1": {
                        "type": "NUMBER",
                        "description": "起点或左上角垂直归一化坐标（0 到 1000）。draw_box/draw_arrow/label 必填。",
                    },
                    "x2": {
                        "type": "NUMBER",
                        "description": "终点或右下角水平归一化坐标（0 到 1000）。draw_box 必填，draw_arrow 可选（不填则自动从右上方指向 x1,y1）。",
                    },
                    "y2": {
                        "type": "NUMBER",
                        "description": "终点或右下角垂直归一化坐标（0 到 1000）。draw_box 必填，draw_arrow 可选。",
                    },
                    "text": {
                        "type": "STRING",
                        "description": "可选标注文字（label 必填，draw_box/draw_arrow 作为顶部或尾部提示标签，建议简短清晰）。",
                    },
                    "color": {
                        "type": "STRING",
                        "description": "标注颜色，支持 red/amber/green/blue/cyan/purple/white 或 #RRGGBB 十六进制色值，默认 cyan。",
                    },
                    "scope": {
                        "type": "STRING",
                        "enum": ["window", "screen"],
                        "description": "坐标参考范围：window 对应最近活动业务窗口（默认），screen 对应全屏/虚拟桌面。",
                    },
                    "duration_s": {
                        "type": "NUMBER",
                        "description": "标注自动消失时长（秒），默认 12 秒（范围 1 到 60）。",
                    },
                },
                "required": ["action"],
            },
        }
    ]


# ── Pure Helpers: Color Parsing, Coordinate Mapping & Pillow Renderer ────────────


def parse_overlay_color(color: Optional[str]) -> Tuple[Tuple[int, int, int], str]:
    """Parse color name or `#RRGGBB` into `(r, g, b)` tuple and normalized `#RRGGBB` hex string."""
    raw = str(color or "").strip().lower()
    if raw in NAMED_OVERLAY_COLORS:
        rgb = NAMED_OVERLAY_COLORS[raw]
        return rgb, f"#{rgb[0]:02x}{rgb[1]:02x}{rgb[2]:02x}"
    m = _HEX_COLOR_RE.fullmatch(raw)
    if m:
        hx = m.group(1)
        rgb = (int(hx[0:2], 16), int(hx[2:4], 16), int(hx[4:6], 16))
        return rgb, f"#{hx.lower()}"
    rgb = NAMED_OVERLAY_COLORS["cyan"]
    return rgb, f"#{rgb[0]:02x}{rgb[1]:02x}{rgb[2]:02x}"


def _extract_bbox_tuple(raw_bbox: Any) -> Optional[Tuple[int, int, int, int]]:
    if isinstance(raw_bbox, dict):
        try:
            l = int(raw_bbox["left"])
            t = int(raw_bbox["top"])
            r = int(raw_bbox["right"])
            b = int(raw_bbox["bottom"])
        except (KeyError, TypeError, ValueError):
            return None
    elif isinstance(raw_bbox, (tuple, list)) and len(raw_bbox) == 4:
        try:
            l, t, r, b = (int(raw_bbox[0]), int(raw_bbox[1]), int(raw_bbox[2]), int(raw_bbox[3]))
        except (TypeError, ValueError):
            return None
    else:
        return None
    if (r - l) < 16 or (b - t) < 16:
        return None
    return (l, t, r, b)


def _validate_norm(val: Any, name: str) -> float:
    if isinstance(val, bool) or val is None:
        raise ValueError(f"坐标 {name} 必须为 0 到 1000 之间的数字。")
    try:
        num = float(val)
    except (TypeError, ValueError):
        raise ValueError(f"坐标 {name} 必须为 0 到 1000 之间的数字。") from None
    if not math.isfinite(num) or num < 0.0 or num > 1000.0:
        raise ValueError(f"归一化坐标 {name} 必须在 0 到 1000 之间。")
    return num


def map_norm_point(x_norm: float, y_norm: float, bbox: Tuple[int, int, int, int]) -> Tuple[int, int]:
    left, top, right, bottom = bbox
    w = max(1, right - left)
    h = max(1, bottom - top)
    px = left + int(round((x_norm / 1000.0) * w))
    py = top + int(round((y_norm / 1000.0) * h))
    px = max(left, min(right - 1, px))
    py = max(top, min(bottom - 1, py))
    return (px, py)


@dataclass
class OverlayAnnotation:
    ann_id: str
    action: str  # draw_box | draw_arrow | label
    x1_px: int
    y1_px: int
    x2_px: int
    y2_px: int
    text: str
    rgb: Tuple[int, int, int]
    color_hex: str
    scope: str
    created_at: float
    expires_at: float
    duration_s: float
    button: str = ""
    bound_hwnd: int = 0
    bound_title: str = ""
    bound_process: str = ""
    is_browser: bool = False

    def to_dict(self, now: Optional[float] = None) -> Dict[str, Any]:
        cur = time.monotonic() if now is None else now
        out = {
            "id": self.ann_id,
            "action": self.action,
            "x1_px": self.x1_px,
            "y1_px": self.y1_px,
            "x2_px": self.x2_px,
            "y2_px": self.y2_px,
            "text": self.text,
            "color": self.color_hex,
            "scope": self.scope,
            "duration_s": self.duration_s,
            "remaining_s": round(max(0.0, self.expires_at - cur), 2),
            "bound_hwnd": self.bound_hwnd,
            "bound_title": self.bound_title,
            "is_browser": bool(self.is_browser),
        }
        if self.button:
            out["button"] = self.button
        return out


def _load_overlay_font(size_px: int = 18) -> Any:
    if ImageFont is None:
        return None
    candidates = [
        os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts", "msyhbd.ttc"),
        os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts", "msyh.ttc"),
        os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts", "simhei.ttf"),
        os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts", "segoeui.ttf"),
    ]
    for path in candidates:
        if os.path.isfile(path):
            try:
                return ImageFont.truetype(path, size_px)
            except Exception:
                continue
    try:
        return ImageFont.load_default()
    except Exception:
        return None


def render_annotations_rgba(
    annotations: Sequence[OverlayAnnotation],
    screen_rect: Tuple[int, int, int, int],
) -> Optional["Image.Image"]:
    """Render all active annotations into a transparent RGBA Pillow Image covering `screen_rect`."""
    if Image is None or ImageDraw is None:
        return None
    vx, vy, vr, vb = screen_rect
    vw = max(16, int(vr - vx))
    vh = max(16, int(vb - vy))
    img = Image.new("RGBA", (vw, vh), (0, 0, 0, 0))
    if not annotations:
        return img
    draw = ImageDraw.Draw(img, "RGBA")
    font = _load_overlay_font(18)

    def _draw_pill_label(anchor_x: int, anchor_y: int, label_text: str, rgb: Tuple[int, int, int], above: bool = True) -> None:
        clean = str(label_text or "").strip()
        if not clean:
            return
        try:
            tb = draw.textbbox((0, 0), clean, font=font)
            tw = max(10, tb[2] - tb[0])
            th = max(14, tb[3] - tb[1])
        except Exception:
            tw = max(12, len(clean) * 14)
            th = 20
        pad_x, pad_y = 10, 5
        pw = tw + pad_x * 2
        ph = th + pad_y * 2
        px = max(4, min(vw - pw - 4, anchor_x))
        if above:
            py = anchor_y - ph - 6
            if py < 4:
                py = anchor_y + 6
        else:
            py = anchor_y - ph // 2
        py = max(4, min(vh - ph - 4, py))
        # Dark translucent pill with crisp accent border for legibility on any wallpaper
        draw.rounded_rectangle(
            [px, py, px + pw, py + ph],
            radius=8,
            fill=(15, 18, 26, 224),
            outline=(rgb[0], rgb[1], rgb[2], 245),
            width=2,
        )
        draw.text((px + pad_x, py + pad_y - 1), clean, fill=(248, 250, 252, 255), font=font)

    for ann in annotations:
        r, g, b = ann.rgb
        lx1 = int(ann.x1_px - vx)
        ly1 = int(ann.y1_px - vy)
        lx2 = int(ann.x2_px - vx)
        ly2 = int(ann.y2_px - vy)

        if ann.action == "draw_box":
            bx1, bx2 = sorted((lx1, lx2))
            by1, by2 = sorted((ly1, ly2))
            if bx2 - bx1 < 16:
                cx = (bx1 + bx2) // 2
                bx1, bx2 = cx - 8, cx + 8
            if by2 - by1 < 16:
                cy = (by1 + by2) // 2
                by1, by2 = cy - 8, cy + 8
            # Subtle outer glow halo
            draw.rounded_rectangle(
                [bx1 - 3, by1 - 3, bx2 + 3, by2 + 3],
                radius=12,
                fill=None,
                outline=(r, g, b, 95),
                width=4,
            )
            # Soft translucent tint fill + crisp accent rounded border
            draw.rounded_rectangle(
                [bx1, by1, bx2, by2],
                radius=10,
                fill=(r, g, b, 34),
                outline=(r, g, b, 245),
                width=3,
            )
            box_label = sanitize_graphic_annotation_text(ann.text)
            if box_label:
                _draw_pill_label(bx1, by1, box_label, ann.rgb, above=True)

        elif ann.action == "draw_arrow":
            dx = lx2 - lx1
            dy = ly2 - ly1
            dist = math.hypot(dx, dy)
            if dist < 8.0:
                lx1, ly1 = lx2 + 72, ly2 - 72
                dx = lx2 - lx1
                dy = ly2 - ly1
                dist = math.hypot(dx, dy)
            ux, uy = dx / dist, dy / dist
            head_len = min(22.0, max(12.0, dist * 0.28))
            head_w = head_len * 0.58
            shaft_x2 = lx2 - ux * (head_len * 0.72)
            shaft_y2 = ly2 - uy * (head_len * 0.72)
            # Soft outer glow shaft
            draw.line([(lx1, ly1), (shaft_x2, shaft_y2)], fill=(r, g, b, 90), width=8)
            # Main crisp shaft
            draw.line([(lx1, ly1), (shaft_x2, shaft_y2)], fill=(r, g, b, 250), width=4)
            # Filled arrowhead triangle pointing at (lx2, ly2)
            base_x = lx2 - ux * head_len
            base_y = ly2 - uy * head_len
            px_perp = -uy * head_w
            py_perp = ux * head_w
            tri = [
                (lx2, ly2),
                (base_x + px_perp, base_y + py_perp),
                (base_x - px_perp, base_y - py_perp),
            ]
            draw.polygon(tri, fill=(r, g, b, 252))
            arrow_label = sanitize_graphic_annotation_text(ann.text)
            if arrow_label:
                _draw_pill_label(lx1, ly1, arrow_label, ann.rgb, above=True)

        elif ann.action == "label":
            if ann.text:
                _draw_pill_label(lx1, ly1, ann.text, ann.rgb, above=False)

        elif ann.action == "click_marker":
            rad = max(10, min(48, abs(lx2 - lx1) or DEFAULT_CLICK_MARKER_RADIUS_PX))
            # Soft outer glow ring
            draw.ellipse(
                [lx1 - rad - 3, ly1 - rad - 3, lx1 + rad + 3, ly1 + rad + 3],
                fill=None,
                outline=(r, g, b, 92),
                width=4,
            )
            # Crisp main targeting circle
            draw.ellipse(
                [lx1 - rad, ly1 - rad, lx1 + rad, ly1 + rad],
                fill=(r, g, b, 34),
                outline=(r, g, b, 248),
                width=3,
            )
            # Center pinpoint dot & subtle cardinal ticks
            draw.ellipse(
                [lx1 - 3, ly1 - 3, lx1 + 3, ly1 + 3],
                fill=(r, g, b, 255),
            )
            tick_in = max(5, rad - 6)
            tick_out = rad + 5
            draw.line([(lx1 - tick_out, ly1), (lx1 - tick_in, ly1)], fill=(r, g, b, 210), width=2)
            draw.line([(lx1 + tick_in, ly1), (lx1 + tick_out, ly1)], fill=(r, g, b, 210), width=2)
            draw.line([(lx1, ly1 - tick_out), (lx1, ly1 - tick_in)], fill=(r, g, b, 210), width=2)
            draw.line([(lx1, ly1 + tick_in), (lx1, ly1 + tick_out)], fill=(r, g, b, 210), width=2)

    return img


# ── Skydive-Style Independent Virtual AI Cursor Rendering & Trajectory (v44) ───


def compute_virtual_cursor_trajectory(
    start_x: int,
    start_y: int,
    target_x: int,
    target_y: int,
    *,
    duration_ms: int = DEFAULT_VIRTUAL_CURSOR_GLIDE_MS,
    fps: int = DEFAULT_VIRTUAL_CURSOR_FPS,
) -> List[Tuple[int, int]]:
    """Compute a 60fps cubic-eased gentle-arc trajectory from `(start_x, start_y)` to `(target_x, target_y)`."""
    sx, sy = int(start_x), int(start_y)
    tx, ty = int(target_x), int(target_y)
    eff_fps = max(15, min(120, int(fps or DEFAULT_VIRTUAL_CURSOR_FPS)))
    eff_dur = max(40, min(1200, int(duration_ms or DEFAULT_VIRTUAL_CURSOR_GLIDE_MS)))
    steps = max(4, min(60, int(round((eff_dur / 1000.0) * eff_fps))))

    dx = float(tx - sx)
    dy = float(ty - sy)
    dist = math.hypot(dx, dy)
    if dist >= 12.0:
        arc_h = min(36.0, dist * 0.10)
        nx, ny = -dy / dist, dx / dist
        # Prefer gentle upward bow for mostly horizontal travel
        if ny > 0.35:
            nx, ny = -nx, -ny
    else:
        arc_h = 0.0
        nx, ny = 0.0, 0.0

    pts: List[Tuple[int, int]] = []
    for i in range(steps + 1):
        t = float(i) / float(steps)
        # Cubic ease-in-out
        if t < 0.5:
            e = 4.0 * t * t * t
        else:
            e = 1.0 - ((-2.0 * t + 2.0) ** 3) / 2.0
        if i == 0:
            pts.append((sx, sy))
        elif i == steps:
            pts.append((tx, ty))
        else:
            arc = math.sin(math.pi * e) * arc_h
            px = int(round(sx + dx * e + nx * arc))
            py = int(round(sy + dy * e + ny * arc))
            pts.append((px, py))
    return pts


def ease_out_cubic(t: float) -> float:
    """Standard easeOutCubic curve: fast launch, silky deceleration into target."""
    clamped = max(0.0, min(1.0, float(t)))
    return 1.0 - ((1.0 - clamped) ** 3)


def compute_ease_out_cubic_trajectory(
    start_x: int,
    start_y: int,
    target_x: int,
    target_y: int,
    *,
    duration_ms: int = DEFAULT_VIRTUAL_CURSOR_MOVE_MS,
    fps: int = DEFAULT_VIRTUAL_CURSOR_FPS,
) -> List[Tuple[int, int]]:
    """Compute an `easeOutCubic` smooth interpolation trajectory from `(start_x, start_y)` to `(target_x, target_y)`."""
    sx, sy = int(start_x), int(start_y)
    tx, ty = int(target_x), int(target_y)
    eff_fps = max(15, min(120, int(fps or DEFAULT_VIRTUAL_CURSOR_FPS)))
    eff_dur = max(30, min(1200, int(duration_ms or DEFAULT_VIRTUAL_CURSOR_MOVE_MS)))
    steps = max(4, min(60, int(round((eff_dur / 1000.0) * eff_fps))))

    dx = float(tx - sx)
    dy = float(ty - sy)
    pts: List[Tuple[int, int]] = []
    for i in range(steps + 1):
        if i == 0:
            pts.append((sx, sy))
        elif i == steps:
            pts.append((tx, ty))
        else:
            e = ease_out_cubic(float(i) / float(steps))
            px = int(round(sx + dx * e))
            py = int(round(sy + dy * e))
            pts.append((px, py))
    return pts


# ── Skydive Visual Atmosphere Layer Renderers (Border Glow + Top Status Capsule) ──


def normalize_skydive_mode(mode: Optional[str]) -> str:
    """Normalize mode aliases into one of `('idle', 'listening', 'thinking', 'ahead', 'acting', 'annotating')`."""
    clean = str(mode or "idle").strip().lower()
    return SKYDIVE_MODE_ALIASES.get(clean, "idle")


def get_skydive_mode_style(mode: Optional[str]) -> Dict[str, Any]:
    """Return a copy of the visual palette & default Chinese label for `mode`."""
    norm = normalize_skydive_mode(mode)
    style = SKYDIVE_MODE_STYLES[norm]
    return {
        "mode": norm,
        "primary_rgb": tuple(style["primary_rgb"]),
        "secondary_rgb": tuple(style["secondary_rgb"]),
        "dot_rgb": tuple(style["dot_rgb"]),
        "label": str(style["label"]),
        "breath_hz": float(style["breath_hz"]),
        "flow_speed": float(style["flow_speed"]),
    }


def compute_capsule_layout(
    screen_rect: Tuple[int, int, int, int],
    *,
    width: int = SKYDIVE_CAPSULE_WIDTH_PX,
    height: int = SKYDIVE_CAPSULE_HEIGHT_PX,
    top_margin: int = SKYDIVE_CAPSULE_TOP_MARGIN_PX,
) -> Dict[str, Any]:
    """Compute top-center floating capsule bounds and right-side Stop button hit rectangle."""
    sx, sy, sr, sb = (int(screen_rect[0]), int(screen_rect[1]), int(screen_rect[2]), int(screen_rect[3]))
    sw = max(120, sr - sx)
    sh = max(80, sb - sy)
    cw = max(180, min(int(width), sw - 16))
    ch = max(32, min(int(height), sh - 16))
    cx = sx + (sw - cw) // 2
    cy = sy + max(4, min(int(top_margin), max(4, sh - ch - 4)))

    stop_w = 64
    stop_h = max(24, ch - 14)
    stop_pad_r = 8
    stop_lx1 = cw - stop_pad_r - stop_w
    stop_ly1 = (ch - stop_h) // 2
    stop_lx2 = cw - stop_pad_r
    stop_ly2 = stop_ly1 + stop_h
    return {
        "x": cx,
        "y": cy,
        "width": cw,
        "height": ch,
        "rect": (cx, cy, cx + cw, cy + ch),
        "stop_rect_local": (stop_lx1, stop_ly1, stop_lx2, stop_ly2),
        "stop_rect_screen": (cx + stop_lx1, cy + stop_ly1, cx + stop_lx2, cy + stop_ly2),
    }


def _point_in_rect(x: int, y: int, rect: Sequence[int]) -> bool:
    if len(rect) != 4:
        return False
    return int(rect[0]) <= int(x) < int(rect[2]) and int(rect[1]) <= int(y) < int(rect[3])


def render_skydive_border_bgra(
    width: int,
    height: int,
    *,
    mode: str = "listening",
    phase: float = 0.0,
    opacity: float = 1.0,
    glow_depth: int = SKYDIVE_BORDER_GLOW_DEPTH_PX,
) -> bytes:
    """Render a soft feathered 4-edge Skydive flowing ambient aura into premultiplied 32-bit BGRA bytes.

    Only the 4 thin edge bands (`glow_depth` px inward) contain alpha; the entire interior is 100% transparent.
    """
    w = max(16, int(width))
    h = max(16, int(height))
    norm_mode = normalize_skydive_mode(mode)
    eff_op = max(0.0, min(1.0, float(opacity)))
    if norm_mode == "idle" or eff_op <= 0.004:
        return bytes(w * h * 4)

    style = SKYDIVE_MODE_STYLES[norm_mode]
    p_r, p_g, p_b = style["primary_rgb"]
    s_r, s_g, s_b = style["secondary_rgb"]
    d = max(4, min(int(glow_depth), w // 3, h // 3))
    ph = float(phase)
    breath = 0.78 + 0.22 * math.sin(ph * 1.45)
    max_alpha = 178.0 * eff_op * breath

    try:
        import numpy as np

        buf = np.zeros((h, w, 4), dtype=np.uint8)
        falloff = ((1.0 - (np.arange(d, dtype=np.float32) / float(d))) ** 2.15) * np.float32(max_alpha)
        # Subtle inner luminous rim boost on outermost 3px for crisp Skydive edge feel
        falloff[: min(3, d)] = np.minimum(210.0 * eff_op * breath, falloff[: min(3, d)] * 1.15)

        xs = np.linspace(0.0, 2.0 * math.pi, w, endpoint=False, dtype=np.float32)
        ys = np.linspace(0.0, 2.0 * math.pi, h, endpoint=False, dtype=np.float32)

        def _paint_band(
            slice_view: "np.ndarray",
            alpha_2d: "np.ndarray",
            wave_1d: "np.ndarray",
            axis_vertical: bool,
        ) -> None:
            mix = (0.5 + 0.5 * np.sin(wave_1d)).astype(np.float32)
            if axis_vertical:
                mix2 = mix[:, None]
            else:
                mix2 = mix[None, :]
            shimmer = (0.86 + 0.14 * np.cos(wave_1d * 2.0 - ph * 0.6)).astype(np.float32)
            shimmer2 = shimmer[:, None] if axis_vertical else shimmer[None, :]
            a = np.clip(alpha_2d * shimmer2, 0.0, 255.0)
            a_u8 = a.astype(np.uint8)
            existing_a = slice_view[:, :, 3]
            # Smooth corner blending: take stronger glow per pixel
            mask = a_u8 > existing_a
            if not np.any(mask):
                return
            r = (p_r * (1.0 - mix2) + s_r * mix2) * (a / 255.0)
            g = (p_g * (1.0 - mix2) + s_g * mix2) * (a / 255.0)
            b = (p_b * (1.0 - mix2) + s_b * mix2) * (a / 255.0)
            slice_view[:, :, 0] = np.where(mask, b.astype(np.uint8), slice_view[:, :, 0])
            slice_view[:, :, 1] = np.where(mask, g.astype(np.uint8), slice_view[:, :, 1])
            slice_view[:, :, 2] = np.where(mask, r.astype(np.uint8), slice_view[:, :, 2])
            slice_view[:, :, 3] = np.where(mask, a_u8, existing_a)

        # Top edge (0..d-1)
        _paint_band(buf[:d, :, :], falloff[:, None], xs - ph, axis_vertical=False)
        # Bottom edge (h-d..h-1)
        _paint_band(buf[h - d :, :, :], falloff[::-1, None], -xs - ph + 1.57, axis_vertical=False)
        # Left edge (0..d-1)
        _paint_band(buf[:, :d, :], falloff[None, :], -ys - ph + 3.14, axis_vertical=True)
        # Right edge (w-d..w-1)
        _paint_band(buf[:, w - d :, :], falloff[None, ::-1], ys - ph + 4.71, axis_vertical=True)

        return buf.tobytes()
    except Exception:
        # Pure-stdlib fallback (no numpy)
        out = bytearray(w * h * 4)
        fall = [((1.0 - (i / float(d))) ** 2.15) * max_alpha for i in range(d)]

        def _put(x: int, y: int, a_val: float, mix: float) -> None:
            idx = (y * w + x) * 4
            a_i = max(0, min(255, int(a_val)))
            if a_i <= out[idx + 3]:
                return
            r = int((p_r * (1.0 - mix) + s_r * mix) * a_i / 255.0)
            g = int((p_g * (1.0 - mix) + s_g * mix) * a_i / 255.0)
            b = int((p_b * (1.0 - mix) + s_b * mix) * a_i / 255.0)
            out[idx] = b
            out[idx + 1] = g
            out[idx + 2] = r
            out[idx + 3] = a_i

        for x in range(w):
            mix_t = 0.5 + 0.5 * math.sin((2.0 * math.pi * x / w) - ph)
            mix_b = 0.5 + 0.5 * math.sin((-2.0 * math.pi * x / w) - ph + 1.57)
            for i in range(d):
                _put(x, i, fall[i], mix_t)
                _put(x, h - 1 - i, fall[i], mix_b)
        for y in range(h):
            mix_l = 0.5 + 0.5 * math.sin((-2.0 * math.pi * y / h) - ph + 3.14)
            mix_r = 0.5 + 0.5 * math.sin((2.0 * math.pi * y / h) - ph + 4.71)
            for i in range(d):
                _put(i, y, fall[i], mix_l)
                _put(w - 1 - i, y, fall[i], mix_r)
        return bytes(out)


def render_skydive_border_rgba(
    width: int,
    height: int,
    *,
    mode: str = "listening",
    phase: float = 0.0,
    opacity: float = 1.0,
    glow_depth: int = SKYDIVE_BORDER_GLOW_DEPTH_PX,
) -> Optional["Image.Image"]:
    """Render the Skydive 4-edge feathered glow border as a Pillow RGBA Image."""
    if Image is None:
        return None
    w = max(16, int(width))
    h = max(16, int(height))
    bgra = render_skydive_border_bgra(w, h, mode=mode, phase=phase, opacity=opacity, glow_depth=glow_depth)
    return Image.frombytes("RGBA", (w, h), bgra, "raw", "BGRA")


def render_status_capsule_rgba(
    *,
    mode: str = "listening",
    text: Optional[str] = None,
    phase: float = 0.0,
    opacity: float = 1.0,
    width: int = SKYDIVE_CAPSULE_WIDTH_PX,
    height: int = SKYDIVE_CAPSULE_HEIGHT_PX,
    stop_hovered: bool = False,
) -> Optional["Image.Image"]:
    """Render the centered top-of-screen frosted dark '正在监控' status capsule + '停止' button."""
    if Image is None or ImageDraw is None:
        return None
    cw = max(180, int(width))
    ch = max(32, int(height))
    scale = 2
    hi_w, hi_h = cw * scale, ch * scale
    eff_op = max(0.0, min(1.0, float(opacity)))
    norm_mode = normalize_skydive_mode(mode)
    style = SKYDIVE_MODE_STYLES[norm_mode]
    label = str(text).strip() if text is not None and str(text).strip() else str(style["label"] or "正在监控")

    canvas = Image.new("RGBA", (hi_w, hi_h), (0, 0, 0, 0))
    if eff_op <= 0.004 or norm_mode == "idle":
        return canvas.resize((cw, ch), Image.LANCZOS)

    draw = ImageDraw.Draw(canvas, "RGBA")
    pr, pg, pb = style["primary_rgb"]
    dr, dg, db = style["dot_rgb"]
    ph = float(phase)
    radius = (hi_h // 2) - 2

    # 1. Soft ambient drop glow behind dark frosted pill
    draw.rounded_rectangle(
        [2, 2, hi_w - 3, hi_h - 3],
        radius=radius,
        fill=(10, 14, 24, int(round(226 * eff_op))),
        outline=(pr, pg, pb, int(round(145 * eff_op))),
        width=2 * scale,
    )
    # Subtle top glass highlight inset
    draw.rounded_rectangle(
        [5, 4, hi_w - 6, hi_h - 5],
        radius=max(4, radius - 3),
        fill=None,
        outline=(255, 255, 255, int(round(28 * eff_op))),
        width=scale,
    )

    # 2. Pulsing status dot on left
    pulse = 0.55 + 0.45 * math.sin(ph * 2.4)
    dot_cx = 22 * scale
    dot_cy = hi_h // 2
    halo_r = int(round((7.5 + 3.0 * pulse) * scale))
    core_r = int(round(4.5 * scale))
    draw.ellipse(
        [dot_cx - halo_r, dot_cy - halo_r, dot_cx + halo_r, dot_cy + halo_r],
        fill=(dr, dg, db, int(round(92 * pulse * eff_op))),
    )
    draw.ellipse(
        [dot_cx - core_r, dot_cy - core_r, dot_cx + core_r, dot_cy + core_r],
        fill=(dr, dg, db, int(round(252 * eff_op))),
    )
    draw.ellipse(
        [dot_cx - 2 * scale, dot_cy - 2 * scale, dot_cx + 2 * scale, dot_cy + 2 * scale],
        fill=(255, 255, 255, int(round(210 * eff_op))),
    )

    # 3. Crisp Chinese status text in center-left
    font_main = _load_overlay_font(14 * scale)
    text_x = 38 * scale
    try:
        tb = draw.textbbox((0, 0), label, font=font_main)
        th = max(12, tb[3] - tb[1])
        text_y = (hi_h - th) // 2 - tb[1]
    except Exception:
        text_y = (hi_h - 16 * scale) // 2
    draw.text((text_x, text_y), label, fill=(244, 247, 252, int(round(250 * eff_op))), font=font_main)

    # 4. Refined right-side '停止' pill button
    layout = compute_capsule_layout((0, 0, cw, ch), width=cw, height=ch, top_margin=0)
    sx1, sy1, sx2, sy2 = [v * scale for v in layout["stop_rect_local"]]
    btn_fill_a = int(round((118 if stop_hovered else 64) * eff_op))
    btn_border_a = int(round((235 if stop_hovered else 185) * eff_op))
    draw.rounded_rectangle(
        [sx1, sy1, sx2, sy2],
        radius=(sy2 - sy1) // 2,
        fill=(239, 68, 68, btn_fill_a),
        outline=(248, 113, 113, btn_border_a),
        width=max(1, int(round(1.5 * scale))),
    )
    # Small square stop glyph + '停止'
    sq_size = 7 * scale
    sq_x = sx1 + 11 * scale
    sq_y = (sy1 + sy2 - sq_size) // 2
    draw.rounded_rectangle(
        [sq_x, sq_y, sq_x + sq_size, sq_y + sq_size],
        radius=2 * scale,
        fill=(254, 202, 202, int(round(248 * eff_op))),
    )
    font_btn = _load_overlay_font(12 * scale)
    btn_text = "停止"
    try:
        btb = draw.textbbox((0, 0), btn_text, font=font_btn)
        bth = max(10, btb[3] - btb[1])
        bty = (sy1 + sy2 - bth) // 2 - btb[1]
    except Exception:
        bty = (sy1 + sy2 - 14 * scale) // 2
    draw.text((sq_x + sq_size + 5 * scale, bty), btn_text, fill=(255, 241, 242, int(round(252 * eff_op))), font=font_btn)

    return canvas.resize((cw, ch), Image.LANCZOS)


class SkydiveAtmosphereBackend(Protocol):
    instant_animation: bool

    def update(
        self,
        *,
        mode: str,
        text: str,
        phase: float,
        opacity: float,
        screen_rect: Tuple[int, int, int, int],
        capsule_layout: Dict[str, Any],
    ) -> Dict[str, Any]: ...

    def hide(self) -> Dict[str, Any]: ...
    def close(self) -> None: ...


class MockSkydiveAtmosphereBackend:
    """Pure in-memory Skydive atmosphere backend for offline/headless tests (NEVER creates Win32 windows)."""

    instant_animation: bool = True

    def __init__(self, *, on_stop_clicked: Optional[Callable[[], Any]] = None) -> None:
        self.lock = threading.Lock()
        self._on_stop_clicked = on_stop_clicked
        self.frames: List[Dict[str, Any]] = []
        self.hide_calls: int = 0
        self.visible: bool = False
        self.closed: bool = False
        self.last_mode: str = "idle"
        self.last_text: str = ""
        self.last_phase: float = 0.0
        self.last_opacity: float = 0.0
        self.last_screen_rect: Optional[Tuple[int, int, int, int]] = None
        self.last_capsule_layout: Optional[Dict[str, Any]] = None
        self.ex_style: int = OVERLAY_REQUIRED_EX_STYLE
        self.capsule_ex_style: int = CAPSULE_REQUIRED_EX_STYLE
        self.display_affinity: int = WDA_EXCLUDEFROMCAPTURE
        self.exclude_from_capture: bool = True

    def update(
        self,
        *,
        mode: str,
        text: str,
        phase: float,
        opacity: float,
        screen_rect: Tuple[int, int, int, int],
        capsule_layout: Dict[str, Any],
    ) -> Dict[str, Any]:
        norm = normalize_skydive_mode(mode)
        eff_op = round(max(0.0, min(1.0, float(opacity))), 3)
        eff_ph = round(float(phase), 4)
        vis = norm != "idle" and eff_op > 0.004
        rec = {
            "mode": norm,
            "text": str(text or ""),
            "phase": eff_ph,
            "opacity": eff_op,
            "visible": vis,
            "screen_rect": tuple(int(v) for v in screen_rect),
            "capsule_layout": dict(capsule_layout),
            "ts": round(time.time(), 3),
        }
        with self.lock:
            self.visible = vis
            self.last_mode = norm
            self.last_text = str(text or "")
            self.last_phase = eff_ph
            self.last_opacity = eff_op
            self.last_screen_rect = rec["screen_rect"]
            self.last_capsule_layout = dict(capsule_layout)
            self.frames.append(rec)
        return {
            "ok": True,
            "backend": "mock_skydive",
            "mode": norm,
            "text": str(text or ""),
            "visible": vis,
            "opacity": eff_op,
            "ex_style": self.ex_style,
            "capsule_ex_style": self.capsule_ex_style,
            "display_affinity": self.display_affinity,
            "exclude_from_capture": True,
            "click_through": True,
            "no_activate": True,
        }

    def hide(self) -> Dict[str, Any]:
        with self.lock:
            self.hide_calls += 1
            self.visible = False
            self.last_mode = "idle"
            self.last_opacity = 0.0
        return {
            "ok": True,
            "backend": "mock_skydive",
            "visible": False,
            "hidden": True,
            "exclude_from_capture": True,
        }

    def close(self) -> None:
        with self.lock:
            self.closed = True
            self.visible = False
            self.last_mode = "idle"
            self.last_opacity = 0.0


class NullBlockedSkydiveAtmosphereBackend(MockSkydiveAtmosphereBackend):
    """Fail-closed in-memory Skydive atmosphere backend for headless/offline/D1-guarded runs (ZERO Win32 windows)."""

    def update(
        self,
        *,
        mode: str,
        text: str,
        phase: float,
        opacity: float,
        screen_rect: Tuple[int, int, int, int],
        capsule_layout: Dict[str, Any],
    ) -> Dict[str, Any]:
        res = super().update(
            mode=mode,
            text=text,
            phase=phase,
            opacity=opacity,
            screen_rect=screen_rect,
            capsule_layout=capsule_layout,
        )
        res["backend"] = "isolated_null_skydive"
        return res

    def hide(self) -> Dict[str, Any]:
        res = super().hide()
        res["backend"] = "isolated_null_skydive"
        return res


def render_virtual_cursor_rgba(
    *,
    trail_offsets: Sequence[Tuple[float, float]] = (),
    ripple_progress: float = 0.0,
    alpha: float = 1.0,
) -> Optional["Image.Image"]:
    """Render a crisp high-DPI 2x-supersampled minimalist vector AI pointer + optional trail & click ripple.

    Hotspot tip sits exactly at `VIRTUAL_CURSOR_HOTSPOT` `(44, 44)` on the `128x128` RGBA canvas.
    """
    if Image is None or ImageDraw is None:
        return None
    size = VIRTUAL_CURSOR_CANVAS_SIZE
    scale = 2
    hi = size * scale
    hx = VIRTUAL_CURSOR_HOTSPOT[0] * scale
    hy = VIRTUAL_CURSOR_HOTSPOT[1] * scale
    eff_alpha = max(0.0, min(1.0, float(alpha)))

    canvas = Image.new("RGBA", (hi, hi), (0, 0, 0, 0))
    if eff_alpha <= 0.01:
        return canvas.resize((size, size), Image.LANCZOS)
    draw = ImageDraw.Draw(canvas, "RGBA")

    # 1. Click ripple ring centered at tip hotspot (hx, hy)
    rp = max(0.0, min(1.0, float(ripple_progress)))
    if rp > 0.0:
        fade = max(0.0, (1.0 - rp) ** 1.35) * eff_alpha
        outer_r = int(round((7.0 + 26.0 * rp) * scale))
        inner_r = int(round((4.0 + 20.0 * rp) * scale))
        a_halo = int(round(125 * fade))
        a_ring = int(round(235 * fade))
        if a_halo > 2:
            draw.ellipse(
                [hx - outer_r, hy - outer_r, hx + outer_r, hy + outer_r],
                fill=None,
                outline=(56, 217, 192, a_halo),
                width=5 * scale,
            )
        if a_ring > 2:
            draw.ellipse(
                [hx - inner_r, hy - inner_r, hx + inner_r, hy + inner_r],
                fill=(56, 217, 192, int(round(36 * fade))),
                outline=(226, 252, 248, a_ring),
                width=2 * scale,
            )

    # 2. Subtle luminous motion trail behind the pointer during glide
    if trail_offsets:
        total = max(1, len(trail_offsets))
        for idx, (ox, oy) in enumerate(trail_offsets):
            weight = float(idx + 1) / float(total + 1)
            tx_hi = hx + int(round(max(-38.0, min(68.0, float(ox))) * scale))
            ty_hi = hy + int(round(max(-38.0, min(68.0, float(oy))) * scale))
            rad = max(2, int(round((2.2 + 3.0 * weight) * scale)))
            a_dot = int(round(88 * weight * eff_alpha))
            if a_dot > 3:
                draw.ellipse(
                    [tx_hi - rad, ty_hi - rad, tx_hi + rad, ty_hi + rad],
                    fill=(110, 236, 218, a_dot),
                )

    # 3. Minimalist cyan/white micro-glow aura at bottom-right of pointer
    glow_cx = hx + 14 * scale
    glow_cy = hy + 19 * scale
    for r_g, a_g in ((14, 24), (10, 44), (6, 78)):
        a_val = int(round(a_g * eff_alpha))
        if a_val > 1:
            rr = r_g * scale
            draw.ellipse(
                [glow_cx - rr, glow_cy - rr, glow_cx + rr, glow_cy + rr],
                fill=(78, 228, 206, a_val),
            )

    # 4. Crisp vector AI arrow pointer anchored at exact tip (hx, hy)
    poly_base: Tuple[Tuple[float, float], ...] = (
        (0.0, 0.0),
        (0.0, 25.0),
        (6.4, 19.6),
        (11.2, 29.4),
        (14.8, 27.8),
        (10.0, 18.2),
        (18.4, 17.5),
    )
    shadow_poly = [(hx + int(round((x + 1.2) * scale)), hy + int(round((y + 2.0) * scale))) for x, y in poly_base]
    main_poly = [(hx + int(round(x * scale)), hy + int(round(y * scale))) for x, y in poly_base]

    draw.polygon(shadow_poly, fill=(10, 16, 28, int(round(105 * eff_alpha))))
    draw.polygon(
        main_poly,
        fill=(252, 253, 255, int(round(255 * eff_alpha))),
        outline=(15, 23, 42, int(round(248 * eff_alpha))),
    )
    # Crisp dark outline stroke for razor-sharp edges on both light & dark wallpapers
    outline_pts = list(main_poly) + [main_poly[0]]
    draw.line(outline_pts, fill=(15, 23, 42, int(round(248 * eff_alpha))), width=2 * scale, joint="curve")

    # Tiny signature cyan/white spark gem at bottom-right
    gem_x = hx + int(round(16.5 * scale))
    gem_y = hy + int(round(21.5 * scale))
    draw.ellipse(
        [gem_x - 3 * scale, gem_y - 3 * scale, gem_x + 3 * scale, gem_y + 3 * scale],
        fill=(56, 217, 192, int(round(220 * eff_alpha))),
    )
    draw.ellipse(
        [gem_x - 1 * scale, gem_y - 1 * scale, gem_x + 1 * scale, gem_y + 1 * scale],
        fill=(255, 255, 255, int(round(245 * eff_alpha))),
    )

    return canvas.resize((size, size), Image.LANCZOS)


class VirtualCursorBackend(Protocol):
    instant_animation: bool

    def show_frame(
        self,
        x: int,
        y: int,
        *,
        trail_offsets: Sequence[Tuple[float, float]] = (),
        ripple_progress: float = 0.0,
        alpha: float = 1.0,
    ) -> Dict[str, Any]: ...

    def hide(self) -> Dict[str, Any]: ...
    def close(self) -> None: ...


class MockVirtualCursorBackend:
    """In-memory mock virtual cursor backend for isolated tests (NEVER creates a Win32 window)."""

    instant_animation: bool = True

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.frames: List[Dict[str, Any]] = []
        self.ripple_frames: List[Dict[str, Any]] = []
        self.hide_calls: int = 0
        self.visible: bool = False
        self.closed: bool = False
        self.last_pos: Optional[Tuple[int, int]] = None
        self.ex_style: int = OVERLAY_REQUIRED_EX_STYLE

    def show_frame(
        self,
        x: int,
        y: int,
        *,
        trail_offsets: Sequence[Tuple[float, float]] = (),
        ripple_progress: float = 0.0,
        alpha: float = 1.0,
    ) -> Dict[str, Any]:
        px, py = int(x), int(y)
        rp = round(max(0.0, min(1.0, float(ripple_progress))), 3)
        al = round(max(0.0, min(1.0, float(alpha))), 3)
        rec = {
            "x": px,
            "y": py,
            "trail_len": len(trail_offsets),
            "ripple_progress": rp,
            "alpha": al,
            "ts": round(time.time(), 3),
        }
        with self.lock:
            self.visible = True
            self.last_pos = (px, py)
            self.frames.append(rec)
            if rp > 0.0:
                self.ripple_frames.append(rec)
        return {
            "ok": True,
            "backend": "mock_virtual_cursor",
            "visible": True,
            "x": px,
            "y": py,
            "ex_style": self.ex_style,
            "click_through": True,
            "no_activate": True,
        }

    def hide(self) -> Dict[str, Any]:
        with self.lock:
            self.hide_calls += 1
            self.visible = False
        return {
            "ok": True,
            "backend": "mock_virtual_cursor",
            "visible": False,
            "hidden": True,
        }

    def close(self) -> None:
        with self.lock:
            self.closed = True
            self.visible = False


class NullBlockedVirtualCursorBackend(MockVirtualCursorBackend):
    """Default safe in-memory virtual cursor backend for `--fake-mic` isolated runs (ZERO Win32 windows)."""

    def show_frame(
        self,
        x: int,
        y: int,
        *,
        trail_offsets: Sequence[Tuple[float, float]] = (),
        ripple_progress: float = 0.0,
        alpha: float = 1.0,
    ) -> Dict[str, Any]:
        res = super().show_frame(
            x,
            y,
            trail_offsets=trail_offsets,
            ripple_progress=ripple_progress,
            alpha=alpha,
        )
        res["backend"] = "isolated_null_virtual_cursor"
        return res

    def hide(self) -> Dict[str, Any]:
        res = super().hide()
        res["backend"] = "isolated_null_virtual_cursor"
        return res


# ── Backend Protocol: Mock / NullBlocked / Pure ctypes Win32 Layered Overlay ────


class OverlayBackend(Protocol):
    def render(self, annotations: Sequence[OverlayAnnotation], screen_rect: Tuple[int, int, int, int]) -> Dict[str, Any]: ...
    def clear(self) -> Dict[str, Any]: ...
    def close(self) -> None: ...


class MockOverlayBackend:
    """In-memory mock overlay backend for isolated tests (NEVER creates a Win32 window)."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.render_calls: List[Dict[str, Any]] = []
        self.click_marker_events: List[Dict[str, Any]] = []
        self._seen_click_marker_ids: set[str] = set()
        self.clear_calls: int = 0
        self.closed: bool = False
        self.visible: bool = False
        self.active_annotations: List[Dict[str, Any]] = []
        self.last_screen_rect: Optional[Tuple[int, int, int, int]] = None
        self.ex_style: int = OVERLAY_REQUIRED_EX_STYLE

    def render(self, annotations: Sequence[OverlayAnnotation], screen_rect: Tuple[int, int, int, int]) -> Dict[str, Any]:
        items = [a.to_dict() for a in annotations]
        with self.lock:
            self.active_annotations = items
            self.last_screen_rect = tuple(int(v) for v in screen_rect)  # type: ignore[assignment]
            self.visible = len(items) > 0
            now_ts = round(time.time(), 3)
            for item in items:
                if item.get("action") == "click_marker":
                    mid = str(item.get("id") or "")
                    if mid and mid not in self._seen_click_marker_ids:
                        self._seen_click_marker_ids.add(mid)
                        self.click_marker_events.append(
                            {
                                "id": mid,
                                "x_px": item["x1_px"],
                                "y_px": item["y1_px"],
                                "color": item["color"],
                                "duration_s": item["duration_s"],
                                "button": item.get("button") or item.get("text") or "left",
                                "ts": now_ts,
                            }
                        )
            self.render_calls.append(
                {
                    "count": len(items),
                    "annotations": items,
                    "screen_rect": list(screen_rect),
                    "ts": now_ts,
                }
            )
        return {
            "ok": True,
            "backend": "mock",
            "rendered_count": len(items),
            "visible": len(items) > 0,
            "ex_style": self.ex_style,
            "click_through": True,
            "no_activate": True,
        }

    def clear(self) -> Dict[str, Any]:
        with self.lock:
            self.clear_calls += 1
            self.active_annotations = []
            self.visible = False
        return {"ok": True, "backend": "mock", "visible": False, "cleared": True}

    def close(self) -> None:
        with self.lock:
            self.closed = True
            self.visible = False
            self.active_annotations = []


class NullBlockedOverlayBackend(MockOverlayBackend):
    """Default safe in-memory backend for `--fake-mic` isolated test runs (ZERO Win32 windows)."""

    def render(self, annotations: Sequence[OverlayAnnotation], screen_rect: Tuple[int, int, int, int]) -> Dict[str, Any]:
        res = super().render(annotations, screen_rect)
        res["backend"] = "isolated_null"
        return res

    def clear(self) -> Dict[str, Any]:
        res = super().clear()
        res["backend"] = "isolated_null"
        return res


# ── Real Pure-ctypes Win32 Layered Click-Through Topmost Overlay Backend ────────

if os.name == "nt":
    _ov_user32 = ctypes.WinDLL("user32", use_last_error=True)
    _user32 = _ov_user32  # Also cleared by D1 offline guard (`so._user32 = None`)
    _ov_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _ov_gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

    _LRESULT = ctypes.c_ssize_t
    _WPARAM = ctypes.c_size_t
    _LPARAM = ctypes.c_ssize_t
    _OV_WNDPROC = ctypes.WINFUNCTYPE(_LRESULT, wintypes.HWND, wintypes.UINT, _WPARAM, _LPARAM)

    _WM_DESTROY = 0x0002
    _WM_MOUSEACTIVATE = 0x0021
    _WM_NCHITTEST = 0x0084
    _WM_LBUTTONDOWN = 0x0201
    _WM_LBUTTONUP = 0x0202
    _WM_APP_RENDER = 0x8000 + 211
    _WM_APP_CLEAR = 0x8000 + 212
    _WM_APP_CLOSE = 0x8000 + 213
    _MA_NOACTIVATE = 3
    _HTTRANSPARENT = -1
    _HTCLIENT = 1
    _SW_HIDE = 0
    _SW_SHOWNOACTIVATE = 4
    _HWND_TOPMOST = ctypes.c_void_p(-1)
    _SWP_NOACTIVATE = 0x0010
    _SWP_SHOWWINDOW = 0x0040
    _ULW_ALPHA = 0x00000002
    _AC_SRC_OVER = 0x00
    _AC_SRC_ALPHA = 0x01
    _BI_RGB = 0
    _DIB_RGB_COLORS = 0
    _SM_CXSCREEN = 0
    _SM_CYSCREEN = 1

    class _OV_WNDCLASSEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.UINT),
            ("style", wintypes.UINT),
            ("lpfnWndProc", _OV_WNDPROC),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wintypes.HINSTANCE),
            ("hIcon", wintypes.HICON),
            ("hCursor", wintypes.HANDLE),
            ("hbrBackground", wintypes.HBRUSH),
            ("lpszMenuName", wintypes.LPCWSTR),
            ("lpszClassName", wintypes.LPCWSTR),
            ("hIconSm", wintypes.HICON),
        ]

    class _OV_POINT(ctypes.Structure):
        _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]

    class _OV_SIZE(ctypes.Structure):
        _fields_ = [("cx", wintypes.LONG), ("cy", wintypes.LONG)]

    class _OV_BLENDFUNCTION(ctypes.Structure):
        _fields_ = [
            ("BlendOp", ctypes.c_ubyte),
            ("BlendFlags", ctypes.c_ubyte),
            ("SourceConstantAlpha", ctypes.c_ubyte),
            ("AlphaFormat", ctypes.c_ubyte),
        ]

    class _OV_BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [
            ("biSize", wintypes.DWORD),
            ("biWidth", wintypes.LONG),
            ("biHeight", wintypes.LONG),
            ("biPlanes", wintypes.WORD),
            ("biBitCount", wintypes.WORD),
            ("biCompression", wintypes.DWORD),
            ("biSizeImage", wintypes.DWORD),
            ("biXPelsPerMeter", wintypes.LONG),
            ("biYPelsPerMeter", wintypes.LONG),
            ("biClrUsed", wintypes.DWORD),
            ("biClrImportant", wintypes.DWORD),
        ]

    class _OV_BITMAPINFO(ctypes.Structure):
        _fields_ = [
            ("bmiHeader", _OV_BITMAPINFOHEADER),
            ("bmiColors", wintypes.DWORD * 3),
        ]

    class _OV_MSG(ctypes.Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND),
            ("message", wintypes.UINT),
            ("wParam", _WPARAM),
            ("lParam", _LPARAM),
            ("time", wintypes.DWORD),
            ("pt", _OV_POINT),
        ]

    _ov_kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    _ov_kernel32.GetModuleHandleW.restype = wintypes.HMODULE
    _ov_user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, _WPARAM, _LPARAM]
    _ov_user32.DefWindowProcW.restype = _LRESULT
    _ov_user32.RegisterClassExW.argtypes = [ctypes.POINTER(_OV_WNDCLASSEXW)]
    _ov_user32.RegisterClassExW.restype = wintypes.ATOM
    _ov_user32.CreateWindowExW.argtypes = [
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, ctypes.c_void_p,
    ]
    _ov_user32.CreateWindowExW.restype = wintypes.HWND
    _ov_user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    _ov_user32.ShowWindow.restype = wintypes.BOOL
    _ov_user32.SetWindowPos.argtypes = [
        wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
        ctypes.c_int, ctypes.c_int, wintypes.UINT,
    ]
    _ov_user32.SetWindowPos.restype = wintypes.BOOL
    _ov_user32.DestroyWindow.argtypes = [wintypes.HWND]
    _ov_user32.DestroyWindow.restype = wintypes.BOOL
    _ov_user32.IsWindow.argtypes = [wintypes.HWND]
    _ov_user32.IsWindow.restype = wintypes.BOOL
    _ov_user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, _WPARAM, _LPARAM]
    _ov_user32.PostMessageW.restype = wintypes.BOOL
    _ov_user32.GetMessageW.argtypes = [ctypes.POINTER(_OV_MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
    _ov_user32.GetMessageW.restype = wintypes.BOOL
    _ov_user32.TranslateMessage.argtypes = [ctypes.POINTER(_OV_MSG)]
    _ov_user32.TranslateMessage.restype = wintypes.BOOL
    _ov_user32.DispatchMessageW.argtypes = [ctypes.POINTER(_OV_MSG)]
    _ov_user32.DispatchMessageW.restype = _LRESULT
    _ov_user32.PostQuitMessage.argtypes = [ctypes.c_int]
    _ov_user32.PostQuitMessage.restype = None
    _ov_user32.GetDC.argtypes = [wintypes.HWND]
    _ov_user32.GetDC.restype = wintypes.HDC
    _ov_user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    _ov_user32.ReleaseDC.restype = ctypes.c_int
    _ov_user32.UpdateLayeredWindow.argtypes = [
        wintypes.HWND,
        wintypes.HDC,
        ctypes.POINTER(_OV_POINT),
        ctypes.POINTER(_OV_SIZE),
        wintypes.HDC,
        ctypes.POINTER(_OV_POINT),
        wintypes.COLORREF,
        ctypes.POINTER(_OV_BLENDFUNCTION),
        wintypes.DWORD,
    ]
    _ov_user32.UpdateLayeredWindow.restype = wintypes.BOOL

    _ov_gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
    _ov_gdi32.CreateCompatibleDC.restype = wintypes.HDC
    _ov_gdi32.DeleteDC.argtypes = [wintypes.HDC]
    _ov_gdi32.DeleteDC.restype = wintypes.BOOL
    _ov_gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    _ov_gdi32.SelectObject.restype = wintypes.HGDIOBJ
    _ov_gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    _ov_gdi32.DeleteObject.restype = wintypes.BOOL
    _ov_gdi32.CreateDIBSection.argtypes = [
        wintypes.HDC, ctypes.POINTER(_OV_BITMAPINFO), wintypes.UINT,
        ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.DWORD,
    ]
    _ov_gdi32.CreateDIBSection.restype = wintypes.HBITMAP
    _ov_user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    _ov_user32.GetSystemMetrics.restype = ctypes.c_int
    try:
        _ov_user32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
        _ov_user32.SetWindowDisplayAffinity.restype = wintypes.BOOL
    except Exception:
        pass
else:
    _ov_user32 = None  # type: ignore[assignment]
    _user32 = None  # type: ignore[assignment]
    _ov_kernel32 = None  # type: ignore[assignment]
    _ov_gdi32 = None  # type: ignore[assignment]


def _win32_overlay_available() -> bool:
    """Return True strictly when Win32 overlay APIs are live and NOT blocked by D1 offline guard."""
    if os.name != "nt":
        return False
    if _ov_user32 is None or _user32 is None or _ov_gdi32 is None or _ov_kernel32 is None:
        return False
    if str(os.environ.get("PARASITE_HEADLESS_OVERLAY") or "").strip().lower() in ("1", "true", "yes", "on"):
        return False
    return True


def _apply_exclude_from_capture(hwnd: int) -> bool:
    """Call `SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)` to guarantee 0 D1 capture pollution."""
    if not hwnd or not _win32_overlay_available():
        return False
    try:
        fn = getattr(_ov_user32, "SetWindowDisplayAffinity", None)
        if fn is None:
            return False
        return bool(fn(wintypes.HWND(hwnd), wintypes.DWORD(WDA_EXCLUDEFROMCAPTURE)))
    except Exception:
        return False


def get_primary_monitor_rect_win32() -> Optional[Tuple[int, int, int, int]]:
    """Return physical-pixel primary monitor bounds `(0, 0, width, height)` when Win32 overlay APIs are active."""
    if not _win32_overlay_available():
        return None
    ensure_dpi_awareness()
    try:
        pw = int(_ov_user32.GetSystemMetrics(_SM_CXSCREEN))
        ph = int(_ov_user32.GetSystemMetrics(_SM_CYSCREEN))
        if pw >= 16 and ph >= 16:
            return (0, 0, pw, ph)
    except Exception:
        pass
    return None


def _rgba_image_to_premultiplied_bgra(img: "Image.Image") -> bytes:
    """Convert RGBA Pillow Image into top-down premultiplied BGRA bytes for Win32 UpdateLayeredWindow."""
    rgba = img.convert("RGBA")
    r_b, g_b, b_b, a_b = rgba.split()
    try:
        import numpy as np  # optional fast path (already in project requirements)

        arr = np.asarray(rgba, dtype=np.uint16)
        alpha = arr[:, :, 3:4]
        out = np.empty_like(arr, dtype=np.uint8)
        out[:, :, 0] = ((arr[:, :, 2] * alpha + 127) // 255).astype(np.uint8)
        out[:, :, 1] = ((arr[:, :, 1] * alpha + 127) // 255).astype(np.uint8)
        out[:, :, 2] = ((arr[:, :, 0] * alpha + 127) // 255).astype(np.uint8)
        out[:, :, 3] = arr[:, :, 3].astype(np.uint8)
        return out.tobytes()
    except Exception:
        # Pure stdlib fallback
        raw = rgba.tobytes()
        buf = bytearray(len(raw))
        for i in range(0, len(raw), 4):
            a = raw[i + 3]
            if a == 0:
                continue
            buf[i] = (raw[i + 2] * a + 127) // 255
            buf[i + 1] = (raw[i + 1] * a + 127) // 255
            buf[i + 2] = (raw[i] * a + 127) // 255
            buf[i + 3] = a
        return bytes(buf)


class Win32OverlayBackend:
    """Lazy-initialized pure ctypes Win32 click-through topmost layered overlay window.

    Never creates a window until the first real annotation is rendered.
    Guarantees zero focus stealing and 100% mouse click pass-through.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._ready_evt = threading.Event()
        self._hwnd: int = 0
        self._wndproc_ref: Optional[Any] = None
        self._pending_annotations: List[OverlayAnnotation] = []
        self._pending_screen_rect: Tuple[int, int, int, int] = (0, 0, 1920, 1080)
        self._closed: bool = False
        self._class_name = f"ParasiteScreenOverlayHost_{os.getpid()}_{uuid.uuid4().hex[:6]}"

    def _ensure_window(self) -> bool:
        if not _win32_overlay_available():
            return False
        with self._lock:
            if self._closed:
                return False
            if self._hwnd and _ov_user32.IsWindow(self._hwnd):
                return True
            if self._thread is None or not self._thread.is_alive():
                self._ready_evt.clear()
                self._thread = threading.Thread(
                    target=self._ui_thread_main,
                    name="parasite-screen-overlay-ui",
                    daemon=True,
                )
                self._thread.start()
        self._ready_evt.wait(timeout=3.0)
        with self._lock:
            return bool(self._hwnd and _ov_user32.IsWindow(self._hwnd))

    def _ui_thread_main(self) -> None:
        ensure_dpi_awareness()
        hinst = _ov_kernel32.GetModuleHandleW(None)

        def _wndproc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
            if msg == _WM_MOUSEACTIVATE:
                return _MA_NOACTIVATE
            if msg == _WM_NCHITTEST:
                return _HTTRANSPARENT
            if msg == _WM_APP_RENDER:
                self._paint_layered_ui(hwnd)
                return 0
            if msg == _WM_APP_CLEAR:
                _ov_user32.ShowWindow(hwnd, _SW_HIDE)
                return 0
            if msg == _WM_APP_CLOSE:
                _ov_user32.DestroyWindow(hwnd)
                return 0
            if msg == _WM_DESTROY:
                _ov_user32.PostQuitMessage(0)
                return 0
            return int(_ov_user32.DefWindowProcW(hwnd, msg, wparam, lparam))

        self._wndproc_ref = _OV_WNDPROC(_wndproc)
        wc = _OV_WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(_OV_WNDCLASSEXW)
        wc.lpfnWndProc = self._wndproc_ref
        wc.hInstance = hinst
        wc.lpszClassName = self._class_name
        _ov_user32.RegisterClassExW(ctypes.byref(wc))

        virt = get_virtual_screen_rect_win32() or (0, 0, 1920, 1080)
        vx, vy, vr, vb = virt
        hwnd = int(
            _ov_user32.CreateWindowExW(
                OVERLAY_REQUIRED_EX_STYLE,
                self._class_name,
                "parasite-screen-overlay",
                WS_POPUP,
                vx,
                vy,
                max(16, vr - vx),
                max(16, vb - vy),
                None,
                None,
                hinst,
                None,
            )
            or 0
        )
        with self._lock:
            self._hwnd = hwnd
        if hwnd:
            _apply_exclude_from_capture(hwnd)
        self._ready_evt.set()
        if not hwnd:
            return

        msg = _OV_MSG()
        while _ov_user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            _ov_user32.TranslateMessage(ctypes.byref(msg))
            _ov_user32.DispatchMessageW(ctypes.byref(msg))
        with self._lock:
            self._hwnd = 0

    def _paint_layered_ui(self, hwnd: int) -> None:
        with self._lock:
            anns = list(self._pending_annotations)
            rect = self._pending_screen_rect
        if not anns:
            _ov_user32.ShowWindow(hwnd, _SW_HIDE)
            return
        img = render_annotations_rgba(anns, rect)
        if img is None:
            return
        vx, vy, vr, vb = rect
        w = max(16, int(vr - vx))
        h = max(16, int(vb - vy))
        bgra = _rgba_image_to_premultiplied_bgra(img)

        hdc_screen = _ov_user32.GetDC(None)
        hdc_mem = _ov_gdi32.CreateCompatibleDC(hdc_screen)
        bmi = _OV_BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_OV_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = w
        bmi.bmiHeader.biHeight = -h  # top-down DIB
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = _BI_RGB
        bits_ptr = ctypes.c_void_p()
        hbmp = _ov_gdi32.CreateDIBSection(hdc_mem, ctypes.byref(bmi), _DIB_RGB_COLORS, ctypes.byref(bits_ptr), None, 0)
        if not hbmp or not bits_ptr.value:
            _ov_gdi32.DeleteDC(hdc_mem)
            _ov_user32.ReleaseDC(None, hdc_screen)
            return
        try:
            ctypes.memmove(bits_ptr.value, bgra, len(bgra))
            old_bmp = _ov_gdi32.SelectObject(hdc_mem, hbmp)
            try:
                pt_dst = _OV_POINT(vx, vy)
                pt_src = _OV_POINT(0, 0)
                sz = _OV_SIZE(w, h)
                blend = _OV_BLENDFUNCTION(_AC_SRC_OVER, 0, 255, _AC_SRC_ALPHA)
                _ov_user32.ShowWindow(hwnd, _SW_SHOWNOACTIVATE)
                _ov_user32.SetWindowPos(
                    hwnd,
                    _HWND_TOPMOST,
                    vx,
                    vy,
                    w,
                    h,
                    _SWP_NOACTIVATE | _SWP_SHOWWINDOW,
                )
                _ov_user32.UpdateLayeredWindow(
                    hwnd,
                    hdc_screen,
                    ctypes.byref(pt_dst),
                    ctypes.byref(sz),
                    hdc_mem,
                    ctypes.byref(pt_src),
                    0,
                    ctypes.byref(blend),
                    _ULW_ALPHA,
                )
            finally:
                _ov_gdi32.SelectObject(hdc_mem, old_bmp)
        finally:
            _ov_gdi32.DeleteObject(hbmp)
            _ov_gdi32.DeleteDC(hdc_mem)
            _ov_user32.ReleaseDC(None, hdc_screen)

    def render(self, annotations: Sequence[OverlayAnnotation], screen_rect: Tuple[int, int, int, int]) -> Dict[str, Any]:
        if not annotations:
            return self.clear()
        if not self._ensure_window():
            return {"ok": False, "backend": "win32", "error_code": "overlay_window_unavailable", "error": "无法创建透明标注覆盖层窗口。"}
        with self._lock:
            self._pending_annotations = list(annotations)
            self._pending_screen_rect = screen_rect
            hwnd = self._hwnd
        if hwnd:
            _ov_user32.PostMessageW(hwnd, _WM_APP_RENDER, 0, 0)
        return {
            "ok": True,
            "backend": "win32",
            "rendered_count": len(annotations),
            "visible": True,
            "ex_style": OVERLAY_REQUIRED_EX_STYLE,
            "click_through": True,
            "no_activate": True,
        }

    def clear(self) -> Dict[str, Any]:
        with self._lock:
            self._pending_annotations = []
            hwnd = self._hwnd
        if hwnd and _win32_overlay_available() and _ov_user32.IsWindow(hwnd):
            _ov_user32.PostMessageW(hwnd, _WM_APP_CLEAR, 0, 0)
        return {"ok": True, "backend": "win32", "visible": False, "cleared": True}

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._pending_annotations = []
            hwnd = self._hwnd
            thr = self._thread
        if hwnd and _win32_overlay_available() and _ov_user32.IsWindow(hwnd):
            _ov_user32.PostMessageW(hwnd, _WM_APP_CLOSE, 0, 0)
        if thr is not None and thr.is_alive() and threading.current_thread() is not thr:
            thr.join(timeout=2.0)


class Win32VirtualCursorBackend:
    """Independent 128x128 pure-ctypes Win32 click-through topmost layered virtual AI cursor window.

    Lazy-initialized ONLY on first real `show_frame()` call.
    Uses `WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW`
    so it NEVER steals focus, NEVER intercepts mouse clicks, and animates smoothly at 60fps.
    """

    instant_animation: bool = False

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._ready_evt = threading.Event()
        self._hwnd: int = 0
        self._wndproc_ref: Optional[Any] = None
        self._pending_frame: Optional[Tuple[int, int, Tuple[Tuple[float, float], ...], float, float]] = None
        self._closed: bool = False
        self._class_name = f"ParasiteVirtualCursorHost_{os.getpid()}_{uuid.uuid4().hex[:6]}"

    def _ensure_window(self) -> bool:
        if not _win32_overlay_available():
            return False
        with self._lock:
            if self._closed:
                return False
            if self._hwnd and _ov_user32.IsWindow(self._hwnd):
                return True
            if self._thread is None or not self._thread.is_alive():
                self._ready_evt.clear()
                self._thread = threading.Thread(
                    target=self._ui_thread_main,
                    name="parasite-virtual-cursor-ui",
                    daemon=True,
                )
                self._thread.start()
        self._ready_evt.wait(timeout=3.0)
        with self._lock:
            return bool(self._hwnd and _ov_user32.IsWindow(self._hwnd))

    def _ui_thread_main(self) -> None:
        ensure_dpi_awareness()
        hinst = _ov_kernel32.GetModuleHandleW(None)

        def _wndproc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
            if msg == _WM_MOUSEACTIVATE:
                return _MA_NOACTIVATE
            if msg == _WM_NCHITTEST:
                return _HTTRANSPARENT
            if msg == _WM_APP_RENDER:
                self._paint_cursor_ui(hwnd)
                return 0
            if msg == _WM_APP_CLEAR:
                _ov_user32.ShowWindow(hwnd, _SW_HIDE)
                return 0
            if msg == _WM_APP_CLOSE:
                _ov_user32.DestroyWindow(hwnd)
                return 0
            if msg == _WM_DESTROY:
                _ov_user32.PostQuitMessage(0)
                return 0
            return int(_ov_user32.DefWindowProcW(hwnd, msg, wparam, lparam))

        self._wndproc_ref = _OV_WNDPROC(_wndproc)
        wc = _OV_WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(_OV_WNDCLASSEXW)
        wc.lpfnWndProc = self._wndproc_ref
        wc.hInstance = hinst
        wc.lpszClassName = self._class_name
        _ov_user32.RegisterClassExW(ctypes.byref(wc))

        sz = VIRTUAL_CURSOR_CANVAS_SIZE
        hwnd = int(
            _ov_user32.CreateWindowExW(
                OVERLAY_REQUIRED_EX_STYLE,
                self._class_name,
                "parasite-virtual-cursor",
                WS_POPUP,
                0,
                0,
                sz,
                sz,
                None,
                None,
                hinst,
                None,
            )
            or 0
        )
        with self._lock:
            self._hwnd = hwnd
        if hwnd:
            _apply_exclude_from_capture(hwnd)
        self._ready_evt.set()
        if not hwnd:
            return

        msg = _OV_MSG()
        while _ov_user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            _ov_user32.TranslateMessage(ctypes.byref(msg))
            _ov_user32.DispatchMessageW(ctypes.byref(msg))
        with self._lock:
            self._hwnd = 0

    def _paint_cursor_ui(self, hwnd: int) -> None:
        with self._lock:
            frame = self._pending_frame
        if frame is None:
            _ov_user32.ShowWindow(hwnd, _SW_HIDE)
            return
        px, py, trail_offsets, ripple_progress, alpha = frame
        img = render_virtual_cursor_rgba(
            trail_offsets=trail_offsets,
            ripple_progress=ripple_progress,
            alpha=alpha,
        )
        if img is None:
            return
        w = VIRTUAL_CURSOR_CANVAS_SIZE
        h = VIRTUAL_CURSOR_CANVAS_SIZE
        dst_x = int(px) - VIRTUAL_CURSOR_HOTSPOT[0]
        dst_y = int(py) - VIRTUAL_CURSOR_HOTSPOT[1]
        bgra = _rgba_image_to_premultiplied_bgra(img)

        hdc_screen = _ov_user32.GetDC(None)
        hdc_mem = _ov_gdi32.CreateCompatibleDC(hdc_screen)
        bmi = _OV_BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_OV_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = w
        bmi.bmiHeader.biHeight = -h
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = _BI_RGB
        bits_ptr = ctypes.c_void_p()
        hbmp = _ov_gdi32.CreateDIBSection(
            hdc_mem, ctypes.byref(bmi), _DIB_RGB_COLORS, ctypes.byref(bits_ptr), None, 0
        )
        if not hbmp or not bits_ptr.value:
            _ov_gdi32.DeleteDC(hdc_mem)
            _ov_user32.ReleaseDC(None, hdc_screen)
            return
        try:
            ctypes.memmove(bits_ptr.value, bgra, len(bgra))
            old_bmp = _ov_gdi32.SelectObject(hdc_mem, hbmp)
            try:
                pt_dst = _OV_POINT(dst_x, dst_y)
                pt_src = _OV_POINT(0, 0)
                sz_obj = _OV_SIZE(w, h)
                blend = _OV_BLENDFUNCTION(_AC_SRC_OVER, 0, 255, _AC_SRC_ALPHA)
                _ov_user32.ShowWindow(hwnd, _SW_SHOWNOACTIVATE)
                _ov_user32.SetWindowPos(
                    hwnd,
                    _HWND_TOPMOST,
                    dst_x,
                    dst_y,
                    w,
                    h,
                    _SWP_NOACTIVATE | _SWP_SHOWWINDOW,
                )
                _ov_user32.UpdateLayeredWindow(
                    hwnd,
                    hdc_screen,
                    ctypes.byref(pt_dst),
                    ctypes.byref(sz_obj),
                    hdc_mem,
                    ctypes.byref(pt_src),
                    0,
                    ctypes.byref(blend),
                    _ULW_ALPHA,
                )
            finally:
                _ov_gdi32.SelectObject(hdc_mem, old_bmp)
        finally:
            _ov_gdi32.DeleteObject(hbmp)
            _ov_gdi32.DeleteDC(hdc_mem)
            _ov_user32.ReleaseDC(None, hdc_screen)

    def show_frame(
        self,
        x: int,
        y: int,
        *,
        trail_offsets: Sequence[Tuple[float, float]] = (),
        ripple_progress: float = 0.0,
        alpha: float = 1.0,
    ) -> Dict[str, Any]:
        if not self._ensure_window():
            return {
                "ok": False,
                "backend": "win32_virtual_cursor",
                "error_code": "virtual_cursor_unavailable",
                "error": "无法创建透明虚拟光标层窗口。",
            }
        trail_tuple = tuple((float(ox), float(oy)) for ox, oy in trail_offsets)
        with self._lock:
            self._pending_frame = (int(x), int(y), trail_tuple, float(ripple_progress), float(alpha))
            hwnd = self._hwnd
        if hwnd:
            _ov_user32.PostMessageW(hwnd, _WM_APP_RENDER, 0, 0)
        return {
            "ok": True,
            "backend": "win32_virtual_cursor",
            "visible": True,
            "x": int(x),
            "y": int(y),
            "ex_style": OVERLAY_REQUIRED_EX_STYLE,
            "click_through": True,
            "no_activate": True,
        }

    def hide(self) -> Dict[str, Any]:
        with self._lock:
            self._pending_frame = None
            hwnd = self._hwnd
        if hwnd and _win32_overlay_available() and _ov_user32.IsWindow(hwnd):
            _ov_user32.PostMessageW(hwnd, _WM_APP_CLEAR, 0, 0)
        return {"ok": True, "backend": "win32_virtual_cursor", "visible": False, "hidden": True}

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._pending_frame = None
            hwnd = self._hwnd
            thr = self._thread
        if hwnd and _win32_overlay_available() and _ov_user32.IsWindow(hwnd):
            _ov_user32.PostMessageW(hwnd, _WM_APP_CLOSE, 0, 0)
        if thr is not None and thr.is_alive() and threading.current_thread() is not thr:
            thr.join(timeout=2.0)


class Win32SkydiveAtmosphereBackend:
    """Pure-ctypes Win32 layered Skydive ambient edge-glow border + top-center '正在监控' status capsule.

    - Border window: `WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW`
      (100% click-through everywhere, `WDA_EXCLUDEFROMCAPTURE` so screenshots never see it).
    - Top status capsule: `WS_EX_LAYERED | WS_EX_TOPMOST | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW`,
      `WDA_EXCLUDEFROMCAPTURE`, `_WM_MOUSEACTIVATE -> _MA_NOACTIVATE` (never steals focus), and
      `_WM_NCHITTEST` returns `_HTCLIENT` strictly inside the small '停止' button rect (`_HTTRANSPARENT`
      everywhere else!).
    - Lazy-initialized ONLY on first real `update()`. Zero windows created at `__init__` or when offline-guarded.
    """

    instant_animation: bool = False

    def __init__(self, *, on_stop_clicked: Optional[Callable[[], Any]] = None) -> None:
        self._lock = threading.Lock()
        self._on_stop_clicked = on_stop_clicked
        self._thread: Optional[threading.Thread] = None
        self._ready_evt = threading.Event()
        self._border_hwnd: int = 0
        self._capsule_hwnd: int = 0
        self._border_wndproc_ref: Optional[Any] = None
        self._capsule_wndproc_ref: Optional[Any] = None
        self._pending_state: Optional[Dict[str, Any]] = None
        self._active_stop_rect_screen: Tuple[int, int, int, int] = (0, 0, 0, 0)
        self._closed: bool = False
        self._border_class_name = f"ParasiteSkydiveBorderHost_{os.getpid()}_{uuid.uuid4().hex[:6]}"
        self._capsule_class_name = f"ParasiteSkydiveCapsuleHost_{os.getpid()}_{uuid.uuid4().hex[:6]}"
        # Reusable DIB cache owned strictly by the UI thread
        self._border_dib_size: Tuple[int, int] = (0, 0)
        self._border_hdc: int = 0
        self._border_hbmp: int = 0
        self._border_old_bmp: int = 0
        self._border_bits_ptr: int = 0

    def _ensure_windows(self) -> bool:
        if not _win32_overlay_available():
            return False
        with self._lock:
            if self._closed:
                return False
            if self._border_hwnd and _ov_user32.IsWindow(self._border_hwnd):
                return True
            if self._thread is None or not self._thread.is_alive():
                self._ready_evt.clear()
                self._thread = threading.Thread(
                    target=self._ui_thread_main,
                    name="parasite-skydive-atmosphere-ui",
                    daemon=True,
                )
                self._thread.start()
        self._ready_evt.wait(timeout=3.0)
        with self._lock:
            return bool(self._border_hwnd and _win32_overlay_available() and _ov_user32.IsWindow(self._border_hwnd))

    def _release_border_dib_ui(self) -> None:
        if not _win32_overlay_available():
            self._border_dib_size = (0, 0)
            self._border_hdc = 0
            self._border_hbmp = 0
            self._border_old_bmp = 0
            self._border_bits_ptr = 0
            return
        try:
            if self._border_hdc and self._border_old_bmp:
                _ov_gdi32.SelectObject(self._border_hdc, self._border_old_bmp)
            if self._border_hbmp:
                _ov_gdi32.DeleteObject(self._border_hbmp)
            if self._border_hdc:
                _ov_gdi32.DeleteDC(self._border_hdc)
        except Exception:
            pass
        self._border_dib_size = (0, 0)
        self._border_hdc = 0
        self._border_hbmp = 0
        self._border_old_bmp = 0
        self._border_bits_ptr = 0

    def _ui_thread_main(self) -> None:
        if not _win32_overlay_available():
            self._ready_evt.set()
            return
        ensure_dpi_awareness()
        hinst = _ov_kernel32.GetModuleHandleW(None)

        def _border_wndproc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
            if msg == _WM_MOUSEACTIVATE:
                return _MA_NOACTIVATE
            if msg == _WM_NCHITTEST:
                return _HTTRANSPARENT
            if msg == _WM_APP_RENDER:
                self._paint_atmosphere_ui()
                return 0
            if msg == _WM_APP_CLEAR:
                self._hide_windows_ui()
                return 0
            if msg == _WM_APP_CLOSE:
                self._release_border_dib_ui()
                cap = self._capsule_hwnd
                if cap and _ov_user32.IsWindow(cap):
                    _ov_user32.DestroyWindow(cap)
                _ov_user32.DestroyWindow(hwnd)
                return 0
            if msg == _WM_DESTROY:
                self._release_border_dib_ui()
                _ov_user32.PostQuitMessage(0)
                return 0
            return int(_ov_user32.DefWindowProcW(hwnd, msg, wparam, lparam))

        def _capsule_wndproc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
            if msg == _WM_MOUSEACTIVATE:
                return _MA_NOACTIVATE
            if msg == _WM_NCHITTEST:
                sx = ctypes.c_short(lparam & 0xFFFF).value
                sy = ctypes.c_short((lparam >> 16) & 0xFFFF).value
                with self._lock:
                    stop_rect = self._active_stop_rect_screen
                if _point_in_rect(sx, sy, stop_rect):
                    return _HTCLIENT
                return _HTTRANSPARENT
            if msg == _WM_LBUTTONDOWN:
                cb = self._on_stop_clicked
                if callable(cb):
                    threading.Thread(
                        target=cb,
                        name="parasite-skydive-stop-click",
                        daemon=True,
                    ).start()
                return 0
            return int(_ov_user32.DefWindowProcW(hwnd, msg, wparam, lparam))

        self._border_wndproc_ref = _OV_WNDPROC(_border_wndproc)
        wc_b = _OV_WNDCLASSEXW()
        wc_b.cbSize = ctypes.sizeof(_OV_WNDCLASSEXW)
        wc_b.lpfnWndProc = self._border_wndproc_ref
        wc_b.hInstance = hinst
        wc_b.lpszClassName = self._border_class_name
        _ov_user32.RegisterClassExW(ctypes.byref(wc_b))

        self._capsule_wndproc_ref = _OV_WNDPROC(_capsule_wndproc)
        wc_c = _OV_WNDCLASSEXW()
        wc_c.cbSize = ctypes.sizeof(_OV_WNDCLASSEXW)
        wc_c.lpfnWndProc = self._capsule_wndproc_ref
        wc_c.hInstance = hinst
        wc_c.lpszClassName = self._capsule_class_name
        _ov_user32.RegisterClassExW(ctypes.byref(wc_c))

        scr = get_primary_monitor_rect_win32() or (0, 0, 1920, 1080)
        sx, sy, sr, sb = scr
        border_hwnd = int(
            _ov_user32.CreateWindowExW(
                OVERLAY_REQUIRED_EX_STYLE,
                self._border_class_name,
                "parasite-skydive-border",
                WS_POPUP,
                sx,
                sy,
                max(16, sr - sx),
                max(16, sb - sy),
                None,
                None,
                hinst,
                None,
            )
            or 0
        )
        cap_layout = compute_capsule_layout(scr)
        capsule_hwnd = int(
            _ov_user32.CreateWindowExW(
                CAPSULE_REQUIRED_EX_STYLE,
                self._capsule_class_name,
                "parasite-skydive-capsule",
                WS_POPUP,
                cap_layout["x"],
                cap_layout["y"],
                cap_layout["width"],
                cap_layout["height"],
                None,
                None,
                hinst,
                None,
            )
            or 0
        )
        if border_hwnd:
            _apply_exclude_from_capture(border_hwnd)
        if capsule_hwnd:
            _apply_exclude_from_capture(capsule_hwnd)
        with self._lock:
            self._border_hwnd = border_hwnd
            self._capsule_hwnd = capsule_hwnd
        self._ready_evt.set()
        if not border_hwnd:
            return

        msg = _OV_MSG()
        while _ov_user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            _ov_user32.TranslateMessage(ctypes.byref(msg))
            _ov_user32.DispatchMessageW(ctypes.byref(msg))
        with self._lock:
            self._border_hwnd = 0
            self._capsule_hwnd = 0

    def _hide_windows_ui(self) -> None:
        with self._lock:
            self._active_stop_rect_screen = (0, 0, 0, 0)
            b_hwnd = self._border_hwnd
            c_hwnd = self._capsule_hwnd
        if b_hwnd and _ov_user32.IsWindow(b_hwnd):
            _ov_user32.ShowWindow(b_hwnd, _SW_HIDE)
        if c_hwnd and _ov_user32.IsWindow(c_hwnd):
            _ov_user32.ShowWindow(c_hwnd, _SW_HIDE)

    def _ensure_border_dib_ui(self, hdc_screen: int, w: int, h: int) -> bool:
        if self._border_dib_size == (w, h) and self._border_hdc and self._border_bits_ptr:
            return True
        self._release_border_dib_ui()
        hdc_mem = _ov_gdi32.CreateCompatibleDC(hdc_screen)
        if not hdc_mem:
            return False
        bmi = _OV_BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_OV_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = w
        bmi.bmiHeader.biHeight = -h
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = _BI_RGB
        bits_ptr = ctypes.c_void_p()
        hbmp = _ov_gdi32.CreateDIBSection(
            hdc_mem, ctypes.byref(bmi), _DIB_RGB_COLORS, ctypes.byref(bits_ptr), None, 0
        )
        if not hbmp or not bits_ptr.value:
            _ov_gdi32.DeleteDC(hdc_mem)
            return False
        old_bmp = _ov_gdi32.SelectObject(hdc_mem, hbmp)
        self._border_dib_size = (w, h)
        self._border_hdc = int(hdc_mem)
        self._border_hbmp = int(hbmp)
        self._border_old_bmp = int(old_bmp or 0)
        self._border_bits_ptr = int(bits_ptr.value)
        return True

    def _paint_atmosphere_ui(self) -> None:
        with self._lock:
            st = dict(self._pending_state) if self._pending_state is not None else None
            b_hwnd = self._border_hwnd
            c_hwnd = self._capsule_hwnd
        if not st or st.get("mode") == "idle" or float(st.get("opacity", 0.0)) <= 0.004:
            self._hide_windows_ui()
            return

        rect = st["screen_rect"]
        sx, sy, sr, sb = int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3])
        bw = max(16, sr - sx)
        bh = max(16, sb - sy)
        mode = str(st["mode"])
        text = str(st["text"])
        phase = float(st["phase"])
        opacity = float(st["opacity"])
        cap_layout = st["capsule_layout"]

        hdc_screen = _ov_user32.GetDC(None)
        if not hdc_screen:
            return
        try:
            blend = _OV_BLENDFUNCTION(_AC_SRC_OVER, 0, 255, _AC_SRC_ALPHA)
            pt_src = _OV_POINT(0, 0)

            # 1. Paint 4-edge ambient glow border
            if b_hwnd and _ov_user32.IsWindow(b_hwnd) and self._ensure_border_dib_ui(hdc_screen, bw, bh):
                bgra = render_skydive_border_bgra(bw, bh, mode=mode, phase=phase, opacity=opacity)
                ctypes.memmove(self._border_bits_ptr, bgra, len(bgra))
                pt_dst = _OV_POINT(sx, sy)
                sz = _OV_SIZE(bw, bh)
                _ov_user32.ShowWindow(b_hwnd, _SW_SHOWNOACTIVATE)
                _ov_user32.SetWindowPos(
                    b_hwnd, _HWND_TOPMOST, sx, sy, bw, bh, _SWP_NOACTIVATE | _SWP_SHOWWINDOW
                )
                _ov_user32.UpdateLayeredWindow(
                    b_hwnd, hdc_screen, ctypes.byref(pt_dst), ctypes.byref(sz),
                    self._border_hdc, ctypes.byref(pt_src), 0, ctypes.byref(blend), _ULW_ALPHA,
                )

            # 2. Paint top-center frosted '正在监控' status capsule
            if c_hwnd and _ov_user32.IsWindow(c_hwnd):
                cw = int(cap_layout["width"])
                ch = int(cap_layout["height"])
                cx = int(cap_layout["x"])
                cy = int(cap_layout["y"])
                with self._lock:
                    self._active_stop_rect_screen = tuple(int(v) for v in cap_layout["stop_rect_screen"])  # type: ignore[assignment]
                cap_img = render_status_capsule_rgba(
                    mode=mode, text=text, phase=phase, opacity=opacity, width=cw, height=ch
                )
                if cap_img is not None:
                    cap_bgra = _rgba_image_to_premultiplied_bgra(cap_img)
                    hdc_cap = _ov_gdi32.CreateCompatibleDC(hdc_screen)
                    bmi = _OV_BITMAPINFO()
                    bmi.bmiHeader.biSize = ctypes.sizeof(_OV_BITMAPINFOHEADER)
                    bmi.bmiHeader.biWidth = cw
                    bmi.bmiHeader.biHeight = -ch
                    bmi.bmiHeader.biPlanes = 1
                    bmi.bmiHeader.biBitCount = 32
                    bmi.bmiHeader.biCompression = _BI_RGB
                    c_bits = ctypes.c_void_p()
                    c_hbmp = _ov_gdi32.CreateDIBSection(
                        hdc_cap, ctypes.byref(bmi), _DIB_RGB_COLORS, ctypes.byref(c_bits), None, 0
                    )
                    if c_hbmp and c_bits.value:
                        try:
                            ctypes.memmove(c_bits.value, cap_bgra, len(cap_bgra))
                            old_c = _ov_gdi32.SelectObject(hdc_cap, c_hbmp)
                            try:
                                pt_c = _OV_POINT(cx, cy)
                                sz_c = _OV_SIZE(cw, ch)
                                _ov_user32.ShowWindow(c_hwnd, _SW_SHOWNOACTIVATE)
                                _ov_user32.SetWindowPos(
                                    c_hwnd, _HWND_TOPMOST, cx, cy, cw, ch, _SWP_NOACTIVATE | _SWP_SHOWWINDOW
                                )
                                _ov_user32.UpdateLayeredWindow(
                                    c_hwnd, hdc_screen, ctypes.byref(pt_c), ctypes.byref(sz_c),
                                    hdc_cap, ctypes.byref(pt_src), 0, ctypes.byref(blend), _ULW_ALPHA,
                                )
                            finally:
                                _ov_gdi32.SelectObject(hdc_cap, old_c)
                        finally:
                            _ov_gdi32.DeleteObject(c_hbmp)
                    _ov_gdi32.DeleteDC(hdc_cap)
        finally:
            _ov_user32.ReleaseDC(None, hdc_screen)

    def update(
        self,
        *,
        mode: str,
        text: str,
        phase: float,
        opacity: float,
        screen_rect: Tuple[int, int, int, int],
        capsule_layout: Dict[str, Any],
    ) -> Dict[str, Any]:
        norm = normalize_skydive_mode(mode)
        eff_op = max(0.0, min(1.0, float(opacity)))
        if norm == "idle" or eff_op <= 0.004:
            return self.hide()
        if not self._ensure_windows():
            return {
                "ok": False,
                "backend": "win32_skydive",
                "error_code": "skydive_overlay_unavailable",
                "error": "无法创建 Skydive 透明氛围层窗口。",
            }
        with self._lock:
            self._pending_state = {
                "mode": norm,
                "text": str(text or ""),
                "phase": float(phase),
                "opacity": eff_op,
                "screen_rect": tuple(int(v) for v in screen_rect),
                "capsule_layout": dict(capsule_layout),
            }
            b_hwnd = self._border_hwnd
        if b_hwnd and _win32_overlay_available():
            _ov_user32.PostMessageW(b_hwnd, _WM_APP_RENDER, 0, 0)
        return {
            "ok": True,
            "backend": "win32_skydive",
            "mode": norm,
            "text": str(text or ""),
            "visible": True,
            "opacity": round(eff_op, 3),
            "ex_style": OVERLAY_REQUIRED_EX_STYLE,
            "capsule_ex_style": CAPSULE_REQUIRED_EX_STYLE,
            "display_affinity": WDA_EXCLUDEFROMCAPTURE,
            "exclude_from_capture": True,
            "click_through": True,
            "no_activate": True,
        }

    def hide(self) -> Dict[str, Any]:
        with self._lock:
            self._pending_state = None
            self._active_stop_rect_screen = (0, 0, 0, 0)
            b_hwnd = self._border_hwnd
        if b_hwnd and _win32_overlay_available() and _ov_user32.IsWindow(b_hwnd):
            _ov_user32.PostMessageW(b_hwnd, _WM_APP_CLEAR, 0, 0)
        return {
            "ok": True,
            "backend": "win32_skydive",
            "visible": False,
            "hidden": True,
            "exclude_from_capture": True,
        }

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._pending_state = None
            self._active_stop_rect_screen = (0, 0, 0, 0)
            b_hwnd = self._border_hwnd
            thr = self._thread
        if b_hwnd and _win32_overlay_available() and _ov_user32.IsWindow(b_hwnd):
            _ov_user32.PostMessageW(b_hwnd, _WM_APP_CLOSE, 0, 0)
        if thr is not None and thr.is_alive() and threading.current_thread() is not thr:
            thr.join(timeout=2.0)


# ── ScreenOverlayManager (Coordinate Resolution, Auto-Expiry & Esc Clear) ───────


class ScreenOverlayManager:
    """Thread-safe coordinator for `desktop_annotate` overlays, virtual AI cursor, and Skydive atmosphere layer."""

    def __init__(
        self,
        *,
        backend: Optional[OverlayBackend] = None,
        cursor_backend: Optional[VirtualCursorBackend] = None,
        atmosphere_backend: Optional[SkydiveAtmosphereBackend] = None,
        annotate_engine: Optional[Any] = None,
        get_last_capture_meta: Optional[Callable[[], Optional[Dict[str, Any]]]] = None,
        get_screen_rect: Optional[Callable[[], Optional[Tuple[int, int, int, int]]]] = None,
        get_top_business_window: Optional[Callable[[], Optional[Dict[str, Any]]]] = None,
        window_probe: Optional[Callable[..., Any]] = None,
        window_watch_interval_s: float = DEFAULT_WINDOW_WATCH_INTERVAL_S,
        enable_window_watch: Optional[bool] = None,
        on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
        on_emergency_stop: Optional[Callable[[str], Any]] = None,
        self_pid: Optional[int] = None,
        enable_expiry_timer: bool = True,
        headless: Optional[bool] = None,
        enabled: bool = True,
    ) -> None:
        self._enabled: bool = bool(enabled)
        win32_ok = _win32_overlay_available()
        inferred_headless = (
            (not self._enabled)
            or (headless is True)
            or (not win32_ok)
            or (backend is not None and not isinstance(backend, Win32OverlayBackend))
        )
        self._headless: bool = bool(inferred_headless)

        if backend is not None:
            self._backend: OverlayBackend = backend
        elif self._headless:
            self._backend = NullBlockedOverlayBackend()
        else:
            self._backend = Win32OverlayBackend()

        if cursor_backend is not None:
            self._cursor_backend: VirtualCursorBackend = cursor_backend
        elif self._headless or not isinstance(self._backend, Win32OverlayBackend):
            if isinstance(self._backend, NullBlockedOverlayBackend) or self._headless:
                self._cursor_backend = NullBlockedVirtualCursorBackend()
            else:
                self._cursor_backend = MockVirtualCursorBackend()
        else:
            self._cursor_backend = Win32VirtualCursorBackend()

        if atmosphere_backend is not None:
            self._atmosphere_backend: SkydiveAtmosphereBackend = atmosphere_backend
        elif self._headless or not isinstance(self._backend, Win32OverlayBackend):
            if isinstance(self._backend, NullBlockedOverlayBackend) or self._headless:
                self._atmosphere_backend = NullBlockedSkydiveAtmosphereBackend(
                    on_stop_clicked=self._on_atmosphere_stop_clicked
                )
            else:
                self._atmosphere_backend = MockSkydiveAtmosphereBackend(
                    on_stop_clicked=self._on_atmosphere_stop_clicked
                )
        else:
            self._atmosphere_backend = Win32SkydiveAtmosphereBackend(
                on_stop_clicked=self._on_atmosphere_stop_clicked
            )

        self._get_last_capture_meta = get_last_capture_meta
        self._get_screen_rect = get_screen_rect
        self._get_top_business_window = get_top_business_window
        self._window_probe = window_probe
        self._window_watch_interval_s = max(0.05, min(2.0, float(window_watch_interval_s or DEFAULT_WINDOW_WATCH_INTERVAL_S)))
        self._enable_window_watch = (
            bool(enable_window_watch)
            if enable_window_watch is not None
            else (not self._headless and isinstance(self._backend, Win32OverlayBackend))
        )
        self._on_event = on_event
        self._on_emergency_stop = on_emergency_stop
        self._self_pid = self_pid
        self._enable_expiry_timer = bool(enable_expiry_timer)

        self._lock = threading.RLock()
        self._annotations: List[OverlayAnnotation] = []
        self._click_markers: List[OverlayAnnotation] = []
        self._expiry_timer: Optional[threading.Timer] = None
        self._window_watch_thread: Optional[threading.Thread] = None
        self._window_watch_stop_evt = threading.Event()
        self._audit_log: Deque[Dict[str, Any]] = deque(maxlen=MAX_OVERLAY_AUDIT_LOG)
        self._click_marker_history: Deque[Dict[str, Any]] = deque(maxlen=MAX_OVERLAY_AUDIT_LOG)
        self._last_event: Optional[Dict[str, Any]] = None
        self._last_click_marker: Optional[Dict[str, Any]] = None
        self._total_drawn: int = 0
        self._total_cleared: int = 0
        self._click_marker_count: int = 0
        # Virtual AI cursor state (v44 + Stage 1 easeOutCubic move_to/pulse_click)
        self._cursor_pos: Optional[Tuple[int, int]] = None
        self._cursor_visible: bool = False
        self._cursor_anim_epoch: int = 0
        self._cursor_glide_count: int = 0
        self._cursor_ripple_count: int = 0
        self._cursor_hide_count: int = 0
        self._cursor_aborted_count: int = 0
        # Skydive Visual Atmosphere Layer state (Stage 1 / item 251)
        self._skydive_mode: str = "idle"
        self._skydive_render_mode: str = "idle"
        self._skydive_text: str = ""
        self._skydive_custom_text: Optional[str] = None
        self._skydive_visible: bool = False
        self._skydive_opacity: float = 0.0
        self._skydive_target_opacity: float = 0.0
        self._skydive_phase: float = 0.0
        self._skydive_anim_epoch: int = 0
        self._skydive_anim_thread: Optional[threading.Thread] = None
        self._skydive_anim_stop_evt = threading.Event()
        self._skydive_mode_changes: int = 0
        self._skydive_stop_clicks: int = 0
        self._skydive_hide_count: int = 0
        self._skydive_last_capsule_layout: Optional[Dict[str, Any]] = None
        self._closed: bool = False

        # SayHand-style progressive-stroke brush & text annotation engine (Stage 2 / item 252)
        if annotate_engine is not None:
            self.annotate_engine = annotate_engine
            set_ov_fn = getattr(self.annotate_engine, "set_overlay_manager", None)
            if callable(set_ov_fn):
                set_ov_fn(self)
        else:
            from screen_annotate import ScreenAnnotateEngine

            self.annotate_engine = ScreenAnnotateEngine(
                overlay_manager=self,
                get_last_capture_meta=get_last_capture_meta,
                get_screen_rect=get_screen_rect,
                get_top_business_window=get_top_business_window,
                window_probe=window_probe,
                window_watch_interval_s=window_watch_interval_s,
                enable_window_watch=enable_window_watch,
                on_event=on_event,
                self_pid=self_pid,
                enable_expiry_timer=enable_expiry_timer,
                headless=True if self._headless else None,
                enabled=self._enabled,
            )

    def _emit_event(self, evt: Dict[str, Any]) -> None:
        clean = dict(evt)
        clean.setdefault("ts", round(time.time(), 3))
        with self._lock:
            self._last_event = dict(clean)
            self._audit_log.appendleft(dict(clean))
        if self._on_event is not None:
            try:
                self._on_event(dict(clean))
            except Exception:
                pass

    def _resolve_virtual_screen_rect(self) -> Tuple[int, int, int, int]:
        if self._get_screen_rect is not None:
            try:
                rect = _extract_bbox_tuple(self._get_screen_rect())
                if rect is not None:
                    return rect
            except Exception:
                pass
        if isinstance(self._backend, Win32OverlayBackend):
            virt = get_virtual_screen_rect_win32()
            if virt is not None:
                return virt
        meta = self._get_capture_meta()
        if isinstance(meta, dict):
            mb = _extract_bbox_tuple(meta.get("bbox"))
            if mb is not None:
                return (min(0, mb[0]), min(0, mb[1]), max(1920, mb[2]), max(1080, mb[3]))
        return (0, 0, 1920, 1080)

    def _get_capture_meta(self) -> Optional[Dict[str, Any]]:
        if self._get_last_capture_meta is not None:
            try:
                return self._get_last_capture_meta()
            except Exception:
                return None
        return get_standalone_last_capture_meta()

    def _resolve_scope_bbox(
        self,
        scope: str,
        *,
        explicit_bbox: Optional[Any] = None,
    ) -> Tuple[Tuple[int, int, int, int], str]:
        eb = _extract_bbox_tuple(explicit_bbox)
        if eb is not None:
            return eb, "explicit_frame_bbox"
        meta = self._get_capture_meta()
        if scope == "window":
            if isinstance(meta, dict) and meta.get("scope") == "window":
                mb = _extract_bbox_tuple(meta.get("bbox"))
                if mb is not None:
                    return mb, "last_capture_meta"
            if self._get_top_business_window is not None:
                try:
                    tw = self._get_top_business_window()
                    if isinstance(tw, dict):
                        tb = _extract_bbox_tuple(tw.get("rect"))
                        if tb is not None:
                            return tb, "top_business_window"
                except Exception:
                    pass
            if isinstance(self._backend, Win32OverlayBackend):
                tw = select_target_business_window(enumerate_windows_z_order_win32(), self_pid=self._self_pid)
                if isinstance(tw, dict):
                    tb = _extract_bbox_tuple(tw.get("rect"))
                    if tb is not None:
                        return tb, "win32_top_window"
            return self._resolve_virtual_screen_rect(), "fallback_virtual_screen"

        if isinstance(meta, dict) and meta.get("scope") == "screen":
            mb = _extract_bbox_tuple(meta.get("bbox"))
            if mb is not None:
                return mb, "last_capture_meta"
        return self._resolve_virtual_screen_rect(), "virtual_screen"

    def _cancel_timer_locked(self) -> None:
        if self._expiry_timer is not None:
            try:
                self._expiry_timer.cancel()
            except Exception:
                pass
            self._expiry_timer = None

    def _all_render_items_locked(self) -> List[OverlayAnnotation]:
        return list(self._annotations) + list(self._click_markers)

    def _schedule_next_expiry_locked(self) -> None:
        self._cancel_timer_locked()
        all_items = self._all_render_items_locked()
        if not self._enable_expiry_timer or self._closed or not all_items:
            return
        now = time.monotonic()
        soonest = min(a.expires_at for a in all_items)
        delay = max(0.02, soonest - now + 0.015)
        timer = threading.Timer(delay, self.prune_expired)
        timer.daemon = True
        timer.name = "parasite-overlay-expiry"
        self._expiry_timer = timer
        timer.start()

    def _can_probe_windows(self) -> bool:
        return (
            self._window_probe is not None
            or (
                not self._headless
                and isinstance(self._backend, Win32OverlayBackend)
                and _win32_overlay_available()
            )
        )

    def _probe_window_state(self, bound_hwnd: Optional[int]) -> Optional[Dict[str, Any]]:
        if self._window_probe is not None:
            return _invoke_window_probe(self._window_probe, bound_hwnd)
        if not self._headless and isinstance(self._backend, Win32OverlayBackend) and _win32_overlay_available():
            return probe_win32_window_context(bound_hwnd, self_pid=self._self_pid)
        return None

    def _capture_bound_window_context(self) -> Tuple[int, str, str, bool]:
        if self._window_probe is not None:
            st = _invoke_window_probe(self._window_probe, None)
            if isinstance(st, dict):
                raw_hwnd = st.get("fg_hwnd") if st.get("fg_hwnd") is not None else st.get("hwnd")
                try:
                    bh = int(raw_hwnd or 0)
                except (TypeError, ValueError):
                    bh = 0
                if bh > 0:
                    bt = str(st.get("title") or st.get("fg_title") or st.get("window_title") or "").strip()
                    bp = str(st.get("process_name") or "").strip()
                    bc = str(st.get("class_name") or "").strip()
                    ib = is_browser_window_context(
                        title=bt,
                        process_name=bp,
                        class_name=bc,
                        is_browser=st.get("is_browser") if isinstance(st.get("is_browser"), bool) else None,
                    )
                    return bh, bt, bp, ib

        bh = 0
        bt = ""
        bp = ""
        bc = ""
        meta = self._get_capture_meta()
        if isinstance(meta, dict):
            try:
                bh = int(meta.get("hwnd") or 0)
            except (TypeError, ValueError):
                bh = 0
            bt = str(meta.get("window_title") or meta.get("title") or "").strip()
            bp = str(meta.get("process_name") or "").strip()
            bc = str(meta.get("class_name") or "").strip()

        if bh <= 0 and self._get_top_business_window is not None:
            try:
                tw = self._get_top_business_window()
                if isinstance(tw, dict):
                    bh = int(tw.get("hwnd") or 0)
                    bt = bt or str(tw.get("title") or "").strip()
                    bp = bp or str(tw.get("process_name") or "").strip()
                    bc = bc or str(tw.get("class_name") or "").strip()
            except Exception:
                pass

        if not self._headless and isinstance(self._backend, Win32OverlayBackend) and _win32_overlay_available():
            live = probe_win32_window_context(bh if bh > 0 else None, self_pid=self._self_pid, include_meta=True)
            if isinstance(live, dict) and int(live.get("hwnd") or 0) > 0:
                live_hwnd = int(live["hwnd"])
                live_title = str(live.get("title") or "").strip()
                live_proc = str(live.get("process_name") or bp).strip()
                live_cls = str(live.get("class_name") or bc).strip()
                live_is_browser = is_browser_window_context(
                    title=live_title or bt,
                    process_name=live_proc,
                    class_name=live_cls,
                    is_browser=live.get("is_browser") if isinstance(live.get("is_browser"), bool) else None,
                )
                return live_hwnd, (live_title or bt), live_proc, live_is_browser

        return bh, bt, bp, is_browser_window_context(title=bt, process_name=bp, class_name=bc)

    def _stop_window_watch_locked(self) -> None:
        self._window_watch_stop_evt.set()

    def _ensure_window_watch_locked(self) -> None:
        if self._closed or not self._enabled or not self._annotations:
            return
        if not self._enable_window_watch or not self._can_probe_windows():
            return
        if self._window_watch_thread is not None and self._window_watch_thread.is_alive():
            return
        self._window_watch_stop_evt.clear()
        thr = threading.Thread(
            target=self._window_watch_loop,
            name="parasite-overlay-window-watch",
            daemon=True,
        )
        self._window_watch_thread = thr
        thr.start()

    def _window_watch_loop(self) -> None:
        while not self._window_watch_stop_evt.is_set():
            with self._lock:
                if self._closed or not self._annotations:
                    return
            self.prune_expired()
            with self._lock:
                if self._closed or not self._annotations:
                    return
            if self._window_watch_stop_evt.wait(timeout=self._window_watch_interval_s):
                return

    def prune_stale_window_annotations(self) -> int:
        """Prune stale bound-window annotations across both legacy overlay and SayHand engine."""
        removed = self.prune_expired()
        eng = getattr(self, "annotate_engine", None)
        if eng is not None and hasattr(eng, "prune_stale_window_annotations"):
            try:
                removed += int(eng.prune_stale_window_annotations() or 0)
            except Exception:
                pass
        return removed

    def notify_window_scroll(
        self,
        hwnd: Optional[int] = None,
        *,
        reason: str = "window_scrolled",
        include_legacy: bool = False,
    ) -> Dict[str, Any]:
        """Auto-clear bound SayHand annotations (and optionally legacy overlay boxes) when target window scrolls."""
        clean_reason = str(reason or "window_scrolled").strip() or "window_scrolled"
        try:
            target_hwnd = int(hwnd or 0)
        except (TypeError, ValueError):
            target_hwnd = 0

        removed_legacy = 0
        if include_legacy:
            with self._lock:
                if self._annotations:
                    before = len(self._annotations)
                    kept_anns: List[OverlayAnnotation] = []
                    for a in self._annotations:
                        if target_hwnd > 0:
                            should_clear = (a.bound_hwnd == target_hwnd) or (a.bound_hwnd <= 0 and a.scope == "window")
                        else:
                            should_clear = (a.bound_hwnd > 0) or (a.scope == "window")
                        if not should_clear:
                            kept_anns.append(a)
                    self._annotations = kept_anns
                    removed_legacy = before - len(self._annotations)
                    remaining_all = self._all_render_items_locked()
                    if removed_legacy > 0:
                        self._total_cleared += removed_legacy
                        if not self._annotations:
                            self._stop_window_watch_locked()
                        self._schedule_next_expiry_locked()
                else:
                    remaining_all = []

            if removed_legacy > 0:
                if remaining_all:
                    self._backend.render(remaining_all, self._resolve_virtual_screen_rect())
                else:
                    self._backend.clear()
                self._emit_event(
                    {
                        "action": "clear",
                        "reason": f"auto_clear:{clean_reason}",
                        "hwnd": target_hwnd,
                        "cleared_count": removed_legacy,
                        "active_count": len(self._annotations),
                        "summary": f"目标页面已滚动翻页，自动清除旧标注（{removed_legacy} 项）",
                    }
                )

        removed_sayhand = 0
        eng = getattr(self, "annotate_engine", None)
        if eng is not None and hasattr(eng, "notify_window_scroll"):
            try:
                res_sh = eng.notify_window_scroll(hwnd=target_hwnd if target_hwnd > 0 else None, reason=clean_reason)
                if isinstance(res_sh, dict):
                    removed_sayhand = int(res_sh.get("cleared_count") or 0)
            except Exception:
                pass

        return {
            "ok": True,
            "reason": clean_reason,
            "hwnd": target_hwnd,
            "cleared_count": removed_legacy + removed_sayhand,
            "legacy_cleared": removed_legacy,
            "sayhand_cleared": removed_sayhand,
            "active_annotations": self.has_active_annotations(),
        }

    def prune_expired(self) -> int:
        """Remove expired or stale-bound-window annotations and transient click markers, re-rendering or hiding overlay."""
        with self._lock:
            now = time.monotonic()
            snapshot_anns = list(self._annotations)

        probe_cache: Dict[int, Optional[Dict[str, Any]]] = {}
        invalid_ids: Dict[str, str] = {}
        if snapshot_anns and self._can_probe_windows():
            for a in snapshot_anns:
                if a.expires_at <= now or a.bound_hwnd <= 0:
                    continue
                if a.bound_hwnd not in probe_cache:
                    probe_cache[a.bound_hwnd] = self._probe_window_state(a.bound_hwnd)
                reason = evaluate_bound_window_invalidation(
                    a.bound_hwnd,
                    a.bound_title,
                    a.is_browser,
                    probe_cache[a.bound_hwnd],
                )
                if reason is not None:
                    invalid_ids[a.ann_id] = reason

        stale_reasons: List[str] = []
        with self._lock:
            before_ann = len(self._annotations)
            before_clk = len(self._click_markers)
            kept_anns: List[OverlayAnnotation] = []
            for a in self._annotations:
                if a.expires_at <= now:
                    continue
                if a.ann_id in invalid_ids:
                    stale_reasons.append(invalid_ids[a.ann_id])
                    continue
                kept_anns.append(a)
            self._annotations = kept_anns
            self._click_markers = [m for m in self._click_markers if m.expires_at > now]
            removed_ann = before_ann - len(self._annotations)
            removed_clk = before_clk - len(self._click_markers)
            removed_total = removed_ann + removed_clk
            remaining_all = self._all_render_items_locked()
            if removed_ann > 0:
                self._total_cleared += removed_ann
            if not self._annotations:
                self._stop_window_watch_locked()
            self._schedule_next_expiry_locked()
        if removed_total > 0:
            if remaining_all:
                self._backend.render(remaining_all, self._resolve_virtual_screen_rect())
            else:
                self._backend.clear()
            if stale_reasons:
                self._emit_event(
                    {
                        "action": "clear",
                        "reason": f"auto_clear:{stale_reasons[0]}",
                        "cleared_count": len(stale_reasons),
                        "active_count": len(self._annotations),
                        "summary": f"目标页面已切换或关闭，自动清除标注（{len(stale_reasons)} 项）",
                    }
                )
        return removed_total

    def has_active_annotations(self) -> bool:
        with self._lock:
            now = time.monotonic()
            has_legacy = any(a.expires_at > now for a in self._annotations)
        eng = getattr(self, "annotate_engine", None)
        has_sayhand = bool(eng is not None and eng.has_active_annotations())
        return has_legacy or has_sayhand

    def annotate_primitive(
        self,
        step: Dict[str, Any],
        *,
        explicit_bbox: Optional[Any] = None,
        explicit_scope: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Dispatch a SayHand progressive-stroke primitive (`annotate_circle/box/arrow/path/text/clear`)."""
        eng = getattr(self, "annotate_engine", None)
        if eng is None:
            return {"ok": False, "error_code": "annotate_engine_unavailable", "error": "屏幕画笔标注引擎未初始化。"}
        act = str(step.get("action") or step.get("type") or "").strip().lower()
        if act == "annotate_clear" and not (step.get("id") or step.get("ann_id")):
            # Clear both SayHand brush canvas and any legacy overlay items
            sh_res = eng.dispatch_step(step, explicit_bbox=explicit_bbox, explicit_scope=explicit_scope)
            leg_cleared = 0
            with self._lock:
                leg_cleared = len(self._annotations)
                self._annotations.clear()
                if not self._click_markers:
                    self._cancel_timer_locked()
            if leg_cleared > 0:
                self._backend.clear()
            if isinstance(sh_res, dict):
                sh_res["cleared_count"] = int(sh_res.get("cleared_count") or 0) + leg_cleared
            return sh_res
        return eng.dispatch_step(step, explicit_bbox=explicit_bbox, explicit_scope=explicit_scope)

    def clear(self, reason: str = "manual_clear") -> Dict[str, Any]:
        with self._lock:
            cleared = len(self._annotations)
            cleared_markers = len(self._click_markers)
            self._annotations.clear()
            self._click_markers.clear()
            self._cancel_timer_locked()
            self._stop_window_watch_locked()
            self._total_cleared += cleared
        sayhand_cleared = 0
        eng = getattr(self, "annotate_engine", None)
        if eng is not None:
            try:
                sh_res = eng.clear(reason=reason)
                if isinstance(sh_res, dict):
                    sayhand_cleared = int(sh_res.get("cleared_count") or 0)
            except Exception:
                pass
        total_cleared = cleared + sayhand_cleared
        b_res = self._backend.clear()
        self.hide_cursor(reason=f"clear:{reason}")
        reason_l = str(reason or "").strip().lower()
        if any(tok in reason_l for tok in ("emergency_stop", "takeover", "paused_by_user", "stop_or_esc", "shutdown")):
            self._hide_atmosphere_only(reason=f"clear:{reason}")
        self._emit_event(
            {
                "action": "clear",
                "reason": str(reason or "clear"),
                "cleared_count": total_cleared,
                "sayhand_cleared_count": sayhand_cleared,
                "cleared_click_markers": cleared_markers,
                "active_count": 0,
                "summary": f"已清空屏幕标注（共 {total_cleared} 项）",
            }
        )
        return {
            "ok": True,
            "effect_status": "SUCCESS",
            "action": "clear",
            "reason": str(reason or "clear"),
            "cleared_count": total_cleared,
            "sayhand_cleared_count": sayhand_cleared,
            "cleared_click_markers": cleared_markers,
            "active_count": 0,
            "backend": b_res.get("backend", ""),
        }

    # ── Skydive Visual Atmosphere Layer Controls (Stage 1 / item 251) ─────────

    def _resolve_atmosphere_screen_rect(self) -> Tuple[int, int, int, int]:
        if self._get_screen_rect is not None:
            try:
                rect = _extract_bbox_tuple(self._get_screen_rect())
                if rect is not None:
                    return rect
            except Exception:
                pass
        if isinstance(self._atmosphere_backend, Win32SkydiveAtmosphereBackend) and _win32_overlay_available():
            prim = get_primary_monitor_rect_win32()
            if prim is not None:
                return prim
            virt = get_virtual_screen_rect_win32()
            if virt is not None:
                return virt
        return self._resolve_virtual_screen_rect()

    def set_emergency_stop_callback(self, callback: Optional[Callable[[str], Any]]) -> None:
        with self._lock:
            self._on_emergency_stop = callback

    def _on_atmosphere_stop_clicked(self) -> None:
        self.trigger_stop_button(reason="overlay_stop_button")

    def get_capsule_layout(self) -> Dict[str, Any]:
        with self._lock:
            if self._skydive_last_capsule_layout is not None:
                return dict(self._skydive_last_capsule_layout)
        return compute_capsule_layout(self._resolve_atmosphere_screen_rect())

    def trigger_stop_button(self, reason: str = "overlay_stop_button") -> Dict[str, Any]:
        """Invoke the registered `emergency_stop` callback and immediately hide the atmosphere & cursor."""
        clean_reason = str(reason or "overlay_stop_button").strip() or "overlay_stop_button"
        with self._lock:
            self._skydive_stop_clicks += 1
            cb = self._on_emergency_stop
        self.hide(reason=f"stop_button:{clean_reason}")
        eng = getattr(self, "annotate_engine", None)
        if eng is not None:
            try:
                eng.clear(reason=f"stop_button:{clean_reason}")
            except Exception:
                pass
        cb_result: Any = None
        cb_invoked = False
        if callable(cb):
            cb_invoked = True
            try:
                cb_result = cb(clean_reason)
            except TypeError:
                try:
                    cb_result = cb()
                except Exception:
                    cb_result = None
            except Exception:
                cb_result = None
        return {
            "ok": True,
            "triggered": True,
            "reason": clean_reason,
            "callback_invoked": cb_invoked,
            "callback_result": cb_result,
            "visible": False,
        }

    def handle_capsule_click(self, x: int, y: int) -> Dict[str, Any]:
        """Hit-test screen coordinates `(x, y)` against the top status capsule's '停止' button.

        Outside the Stop button (or when hidden), clicks pass 100% through (`click_through=True`).
        """
        with self._lock:
            visible = self._skydive_visible and self._skydive_mode != "idle"
            layout = dict(self._skydive_last_capsule_layout) if self._skydive_last_capsule_layout else None
        if not visible or layout is None:
            return {"hit": False, "triggered": False, "click_through": True}
        if _point_in_rect(int(x), int(y), layout["stop_rect_screen"]):
            res = self.trigger_stop_button(reason="overlay_stop_button")
            return {"hit": True, "click_through": False, **res}
        return {"hit": False, "triggered": False, "click_through": True}

    def _stop_atmosphere_anim_locked(self) -> None:
        self._skydive_anim_epoch += 1
        self._skydive_anim_stop_evt.set()

    def _ensure_atmosphere_anim_thread_locked(self) -> None:
        if self._closed or not self._enabled or self._headless:
            return
        if bool(getattr(self._atmosphere_backend, "instant_animation", False)):
            return
        if self._skydive_anim_thread is not None and self._skydive_anim_thread.is_alive():
            return
        self._skydive_anim_stop_evt.clear()
        epoch = self._skydive_anim_epoch
        thr = threading.Thread(
            target=self._atmosphere_anim_loop,
            args=(epoch,),
            name="parasite-skydive-anim",
            daemon=True,
        )
        self._skydive_anim_thread = thr
        thr.start()

    def _atmosphere_anim_loop(self, start_epoch: int) -> None:
        interval = 1.0 / float(SKYDIVE_DEFAULT_FPS)
        last_t = time.monotonic()
        while True:
            with self._lock:
                if self._closed or self._skydive_anim_stop_evt.is_set():
                    return
                if self._skydive_mode == "idle" and self._skydive_opacity <= 0.004:
                    self._skydive_visible = False
                    self._skydive_render_mode = "idle"
                    return
            now = time.monotonic()
            dt = max(0.005, min(0.1, now - last_t))
            last_t = now
            res = self.tick_atmosphere(dt)
            if not res.get("visible") and res.get("mode") == "idle":
                return
            rem = interval - (time.monotonic() - now)
            if rem > 0.001:
                if self._skydive_anim_stop_evt.wait(timeout=rem):
                    return

    def tick_atmosphere(self, dt_s: float = 1.0 / float(SKYDIVE_DEFAULT_FPS)) -> Dict[str, Any]:
        """Advance ambient border flow/breathing phase & fade opacity by `dt_s` and render one frame."""
        dt = max(0.0, min(0.5, float(dt_s)))
        with self._lock:
            if self._closed or not self._enabled:
                return {"ok": False, "mode": "idle", "visible": False, "opacity": 0.0}
            mode = self._skydive_mode
            render_mode = self._skydive_render_mode if mode == "idle" else mode
            target_op = self._skydive_target_opacity
            style = get_skydive_mode_style(render_mode)
            if render_mode != "idle":
                self._skydive_phase = (self._skydive_phase + dt * style["flow_speed"]) % (2.0 * math.pi * 100.0)
            fade_rate = 1.0 / max(0.05, SKYDIVE_FADE_OUT_S)
            if self._skydive_opacity < target_op:
                self._skydive_opacity = min(target_op, self._skydive_opacity + dt * fade_rate * 1.4)
            elif self._skydive_opacity > target_op:
                self._skydive_opacity = max(target_op, self._skydive_opacity - dt * fade_rate)
            op = self._skydive_opacity
            ph = self._skydive_phase
            text = self._skydive_text
            should_hide = (mode == "idle" and op <= 0.004) or render_mode == "idle"
            if should_hide:
                self._skydive_opacity = 0.0
                self._skydive_visible = False
                self._skydive_render_mode = "idle"
                self._skydive_last_capsule_layout = None
        if should_hide:
            self._atmosphere_backend.hide()
            return {"ok": True, "mode": "idle", "visible": False, "opacity": 0.0, "phase": round(ph, 4)}
        scr = self._resolve_atmosphere_screen_rect()
        cap_layout = compute_capsule_layout(scr)
        with self._lock:
            self._skydive_visible = True
            self._skydive_last_capsule_layout = dict(cap_layout)
        b_res = self._atmosphere_backend.update(
            mode=render_mode,
            text=text,
            phase=ph,
            opacity=op,
            screen_rect=scr,
            capsule_layout=cap_layout,
        )
        return {
            "ok": bool(b_res.get("ok", True)),
            "mode": mode,
            "render_mode": render_mode,
            "text": text,
            "visible": bool(b_res.get("visible", op > 0.004)),
            "opacity": round(op, 3),
            "phase": round(ph, 4),
            "capsule_layout": cap_layout,
            "exclude_from_capture": True,
            "backend": b_res.get("backend", ""),
        }

    def set_mode(self, mode: str, text: Optional[str] = None) -> Dict[str, Any]:
        """Switch Skydive atmosphere mode (`listening` | `thinking` | `ahead` | `acting` | `annotating` | `idle`) & top capsule text."""
        norm = normalize_skydive_mode(mode)
        style = get_skydive_mode_style(norm)
        custom = str(text).strip()[:80] if text is not None and str(text).strip() else None
        eff_text = custom if custom is not None else style["label"]

        with self._lock:
            if self._closed:
                return {"ok": False, "mode": "idle", "visible": False, "error_code": "overlay_closed"}
            if not self._enabled:
                self._skydive_mode = norm
                self._skydive_text = eff_text
                self._skydive_visible = False
                self._skydive_opacity = 0.0
                return {
                    "ok": True,
                    "enabled": False,
                    "mode": norm,
                    "text": eff_text,
                    "visible": False,
                    "palette": style,
                }

            prev_mode = self._skydive_mode
            self._skydive_mode = norm
            self._skydive_custom_text = custom
            if norm != prev_mode:
                self._skydive_mode_changes += 1

            instant = bool(getattr(self._atmosphere_backend, "instant_animation", False)) or self._headless

            if norm == "idle":
                self._skydive_target_opacity = 0.0
                if instant or self._skydive_opacity <= 0.004:
                    self._skydive_render_mode = "idle"
                    self._skydive_text = ""
                    self._skydive_opacity = 0.0
                    self._skydive_visible = False
                    self._skydive_last_capsule_layout = None
                    self._stop_atmosphere_anim_locked()
                    do_instant_hide = True
                else:
                    # Smooth fade-out on real Win32 backend; timer exits automatically at opacity==0
                    do_instant_hide = False
                    self._ensure_atmosphere_anim_thread_locked()
            else:
                self._skydive_render_mode = norm
                self._skydive_text = eff_text
                self._skydive_target_opacity = 1.0
                if instant or self._skydive_opacity < 0.25:
                    self._skydive_opacity = 1.0 if instant else max(0.35, self._skydive_opacity)
                self._skydive_visible = True
                do_instant_hide = False

            ph = self._skydive_phase
            op = self._skydive_opacity
            render_mode = self._skydive_render_mode

        if norm == "idle":
            if do_instant_hide:
                b_res = self._atmosphere_backend.hide()
                return {
                    "ok": bool(b_res.get("ok", True)),
                    "mode": "idle",
                    "text": "",
                    "visible": False,
                    "opacity": 0.0,
                    "palette": style,
                    "exclude_from_capture": True,
                    "backend": b_res.get("backend", ""),
                }
            return {
                "ok": True,
                "mode": "idle",
                "fading_out": True,
                "text": "",
                "visible": True,
                "opacity": round(op, 3),
                "palette": style,
                "exclude_from_capture": True,
            }

        scr = self._resolve_atmosphere_screen_rect()
        cap_layout = compute_capsule_layout(scr)
        with self._lock:
            self._skydive_last_capsule_layout = dict(cap_layout)
        b_res = self._atmosphere_backend.update(
            mode=render_mode,
            text=eff_text,
            phase=ph,
            opacity=op,
            screen_rect=scr,
            capsule_layout=cap_layout,
        )
        with self._lock:
            if not instant and self._skydive_mode != "idle" and not self._closed:
                self._ensure_atmosphere_anim_thread_locked()
        return {
            "ok": bool(b_res.get("ok", True)),
            "mode": norm,
            "text": eff_text,
            "visible": bool(b_res.get("visible", True)),
            "opacity": round(op, 3),
            "phase": round(ph, 4),
            "palette": style,
            "capsule_layout": cap_layout,
            "exclude_from_capture": True,
            "display_affinity": WDA_EXCLUDEFROMCAPTURE,
            "ex_style": OVERLAY_REQUIRED_EX_STYLE,
            "capsule_ex_style": CAPSULE_REQUIRED_EX_STYLE,
            "backend": b_res.get("backend", ""),
        }

    def render_current_border_frame(self, *, size: Optional[Tuple[int, int]] = None) -> bytes:
        """Render the current 32-bit premultiplied BGRA border frame buffer (pure memory, safe in headless)."""
        with self._lock:
            mode = self._skydive_render_mode if self._skydive_visible else self._skydive_mode
            phase = self._skydive_phase
            opacity = self._skydive_opacity if self._skydive_visible else 0.0
        if size is not None:
            w, h = int(size[0]), int(size[1])
        else:
            sx, sy, sr, sb = self._resolve_atmosphere_screen_rect()
            w, h = max(16, sr - sx), max(16, sb - sy)
        return render_skydive_border_bgra(w, h, mode=mode, phase=phase, opacity=opacity)

    def _hide_atmosphere_only(self, reason: str = "hide") -> Dict[str, Any]:
        with self._lock:
            self._stop_atmosphere_anim_locked()
            self._skydive_mode = "idle"
            self._skydive_render_mode = "idle"
            self._skydive_text = ""
            self._skydive_custom_text = None
            self._skydive_opacity = 0.0
            self._skydive_target_opacity = 0.0
            self._skydive_visible = False
            self._skydive_last_capsule_layout = None
            self._skydive_hide_count += 1
        res = self._atmosphere_backend.hide()
        return {
            "ok": bool(res.get("ok", True)),
            "hidden": True,
            "visible": False,
            "reason": str(reason or "hide"),
            "backend": res.get("backend", ""),
        }

    def hide(self, reason: str = "hide") -> Dict[str, Any]:
        """Immediately hide Skydive ambient border, top status capsule, and virtual cursor (0 idle CPU)."""
        atm_res = self._hide_atmosphere_only(reason=reason)
        cur_res = self.hide_cursor(reason=reason)
        return {
            "ok": bool(atm_res.get("ok", True)) and bool(cur_res.get("ok", True)),
            "hidden": True,
            "visible": False,
            "mode": "idle",
            "reason": str(reason or "hide"),
            "atmosphere": atm_res,
            "cursor": cur_res,
        }

    def close(self) -> None:
        """Immediately hide and release all overlay windows, timers, and resources (idempotent)."""
        self.shutdown()

    def move_to(
        self,
        x: int,
        y: int,
        duration_ms: int = DEFAULT_VIRTUAL_CURSOR_MOVE_MS,
        *,
        start_pos: Optional[Tuple[int, int]] = None,
        blocking: Optional[bool] = None,
        abort_check: Optional[Callable[[], Any]] = None,
        fps: int = DEFAULT_VIRTUAL_CURSOR_FPS,
    ) -> Dict[str, Any]:
        """Smoothly move the visible virtual AI cursor to `(x, y)` using `easeOutCubic` interpolation.

        Non-blocking by default on live Win32 so desktop actions are never slowed down;
        completes synchronously with zero sleep in headless/mock mode for deterministic testing.
        """
        tx, ty = int(x), int(y)
        with self._lock:
            if self._closed:
                return {"ok": False, "aborted": True, "abort_reason": "closed", "frames_rendered": 0}
            if not self._enabled:
                self._cursor_pos = (tx, ty)
                return {"ok": True, "enabled": False, "target": [tx, ty], "frames_rendered": 0}
            self._cursor_anim_epoch += 1
            my_epoch = self._cursor_anim_epoch
            prev_pos = self._cursor_pos

        if start_pos is not None and len(start_pos) == 2:
            sx, sy = int(start_pos[0]), int(start_pos[1])
        elif prev_pos is not None:
            sx, sy = int(prev_pos[0]), int(prev_pos[1])
        else:
            vx, vy, vr, vb = self._resolve_atmosphere_screen_rect()
            sx = vx + max(1, (vr - vx) // 2)
            sy = vy + int(round((vb - vy) * 0.62))

        eff_dur_ms = max(30, min(1200, int(duration_ms or DEFAULT_VIRTUAL_CURSOR_MOVE_MS)))
        eff_fps = max(15, min(120, int(fps or DEFAULT_VIRTUAL_CURSOR_FPS)))
        trajectory = compute_ease_out_cubic_trajectory(
            sx, sy, tx, ty, duration_ms=eff_dur_ms, fps=eff_fps
        )
        instant = bool(getattr(self._cursor_backend, "instant_animation", False)) or self._headless
        do_block = instant if blocking is None else bool(blocking)

        def _run_move() -> Dict[str, Any]:
            frame_interval_s = (eff_dur_ms / 1000.0) / float(max(1, len(trajectory) - 1))
            t0 = time.monotonic()
            rendered_pts: List[List[int]] = []
            recent_pts: Deque[Tuple[int, int]] = deque(maxlen=4)

            for idx, (px, py) in enumerate(trajectory):
                aborted, abort_reason = self._eval_cursor_abort(abort_check)
                if aborted:
                    with self._lock:
                        self._cursor_aborted_count += 1
                    self.hide_cursor(reason=f"move_aborted:{abort_reason}")
                    return {
                        "ok": False,
                        "aborted": True,
                        "abort_reason": abort_reason or "aborted",
                        "frames_rendered": len(rendered_pts),
                        "start": [sx, sy],
                        "target": [tx, ty],
                        "trajectory": rendered_pts,
                    }
                with self._lock:
                    if self._closed or self._cursor_anim_epoch != my_epoch:
                        return {
                            "ok": False,
                            "aborted": True,
                            "abort_reason": "superseded_or_hidden",
                            "frames_rendered": len(rendered_pts),
                            "start": [sx, sy],
                            "target": [tx, ty],
                            "trajectory": rendered_pts,
                        }
                    self._cursor_pos = (px, py)
                    self._cursor_visible = True
                trail_offsets = [(float(rx - px), float(ry - py)) for (rx, ry) in recent_pts]
                self._cursor_backend.show_frame(
                    px, py, trail_offsets=trail_offsets, ripple_progress=0.0, alpha=1.0
                )
                recent_pts.append((px, py))
                rendered_pts.append([px, py])
                if not instant and idx + 1 < len(trajectory):
                    rem = (t0 + (idx + 1) * frame_interval_s) - time.monotonic()
                    if rem > 0.001:
                        time.sleep(min(0.025, rem))

            with self._lock:
                self._cursor_pos = (tx, ty)
                self._cursor_visible = True
                self._cursor_glide_count += 1
            return {
                "ok": True,
                "aborted": False,
                "easing": "easeOutCubic",
                "start": [sx, sy],
                "target": [tx, ty],
                "duration_ms": eff_dur_ms,
                "frames_rendered": len(rendered_pts),
                "trajectory": rendered_pts,
                "click_through": True,
                "no_activate": True,
                "exclude_from_capture": True,
            }

        if do_block:
            return _run_move()

        threading.Thread(
            target=_run_move,
            name="parasite-virtual-cursor-move",
            daemon=True,
        ).start()
        return {
            "ok": True,
            "async_move": True,
            "easing": "easeOutCubic",
            "start": [sx, sy],
            "target": [tx, ty],
            "duration_ms": eff_dur_ms,
            "frames_planned": len(trajectory),
            "click_through": True,
            "no_activate": True,
            "exclude_from_capture": True,
        }

    def pulse_click(
        self,
        x: int,
        y: int,
        *,
        duration_ms: int = DEFAULT_VIRTUAL_CURSOR_RIPPLE_MS,
        abort_check: Optional[Callable[[], Any]] = None,
    ) -> Dict[str, Any]:
        """Render an expanding click ripple ring at `(x, y)` on the transparent virtual AI cursor layer."""
        if not self._enabled:
            return {"ok": True, "enabled": False, "x": int(x), "y": int(y), "ripple_played": False}
        return self.play_cursor_click_ripple(
            int(x),
            int(y),
            duration_ms=duration_ms,
            abort_check=abort_check,
        )

    # ── Independent Virtual AI Cursor Controls (v44) ──────────────────────────

    @staticmethod
    def _eval_cursor_abort(abort_check: Optional[Callable[[], Any]]) -> Tuple[bool, str]:
        if abort_check is None:
            return False, ""
        try:
            res = abort_check()
        except Exception:
            return False, ""
        if isinstance(res, tuple) and len(res) >= 2:
            return bool(res[0]), str(res[1] or "aborted")
        return bool(res), ("aborted" if res else "")

    def hide_cursor(self, reason: str = "hide") -> Dict[str, Any]:
        """Immediately hide & fade out the transparent click-through virtual AI cursor."""
        with self._lock:
            self._cursor_anim_epoch += 1
            was_visible = self._cursor_visible
            self._cursor_visible = False
            self._cursor_hide_count += 1
        res = self._cursor_backend.hide()
        return {
            "ok": bool(res.get("ok", True)),
            "hidden": True,
            "was_visible": was_visible,
            "visible": False,
            "reason": str(reason or "hide"),
            "backend": res.get("backend", ""),
        }

    def play_cursor_click_ripple(
        self,
        x: int,
        y: int,
        *,
        duration_ms: int = DEFAULT_VIRTUAL_CURSOR_RIPPLE_MS,
        abort_check: Optional[Callable[[], Any]] = None,
    ) -> Dict[str, Any]:
        """Play a crisp expanding click ripple ring at `(x, y)` on the virtual AI cursor layer."""
        px, py = int(x), int(y)
        with self._lock:
            if self._closed:
                return {"ok": False, "aborted": True, "ripple_played": False}
            self._cursor_anim_epoch += 1
            my_epoch = self._cursor_anim_epoch
            self._cursor_pos = (px, py)
            self._cursor_visible = True
            self._cursor_ripple_count += 1

        instant = bool(getattr(self._cursor_backend, "instant_animation", False))
        progress_steps = (0.18, 0.44, 0.72, 1.0)
        eff_dur_s = max(0.06, min(0.5, float(duration_ms or DEFAULT_VIRTUAL_CURSOR_RIPPLE_MS) / 1000.0))
        step_sleep_s = eff_dur_s / float(len(progress_steps))

        if instant:
            for p in progress_steps:
                aborted, reason = self._eval_cursor_abort(abort_check)
                if aborted:
                    self.hide_cursor(reason=f"ripple_aborted:{reason}")
                    return {"ok": False, "aborted": True, "abort_reason": reason, "ripple_played": False}
                with self._lock:
                    if self._closed or self._cursor_anim_epoch != my_epoch:
                        return {"ok": False, "aborted": True, "ripple_played": False}
                self._cursor_backend.show_frame(px, py, ripple_progress=p, alpha=1.0)
            # Leave cursor resting cleanly at target (without ring) until hide_cursor()
            self._cursor_backend.show_frame(px, py, ripple_progress=0.0, alpha=1.0)
            return {"ok": True, "x": px, "y": py, "ripple_played": True, "frames": len(progress_steps)}

        def _ripple_worker() -> None:
            for p in progress_steps:
                aborted, reason = self._eval_cursor_abort(abort_check)
                if aborted:
                    self.hide_cursor(reason=f"ripple_aborted:{reason}")
                    return
                with self._lock:
                    if self._closed or self._cursor_anim_epoch != my_epoch:
                        return
                self._cursor_backend.show_frame(px, py, ripple_progress=p, alpha=1.0)
                time.sleep(step_sleep_s)
            with self._lock:
                if self._closed or self._cursor_anim_epoch != my_epoch:
                    return
            self._cursor_backend.show_frame(px, py, ripple_progress=0.0, alpha=1.0)

        threading.Thread(
            target=_ripple_worker,
            name="parasite-virtual-cursor-ripple",
            daemon=True,
        ).start()
        return {"ok": True, "x": px, "y": py, "ripple_played": True, "async_ripple": True}

    def animate_cursor_to(
        self,
        target_x: int,
        target_y: int,
        duration_ms: int = DEFAULT_VIRTUAL_CURSOR_GLIDE_MS,
        click_ripple: bool = True,
        *,
        start_pos: Optional[Tuple[int, int]] = None,
        abort_check: Optional[Callable[[], Any]] = None,
        fps: int = DEFAULT_VIRTUAL_CURSOR_FPS,
    ) -> Dict[str, Any]:
        """Smoothly glide the transparent virtual AI cursor to `(target_x, target_y)` at 60fps.

        Uses cubic ease-in-out + gentle arc trajectory. In mock/isolated mode completes with zero sleep
        while rendering every interpolated frame and honoring `abort_check` at every step.
        """
        tx, ty = int(target_x), int(target_y)
        with self._lock:
            if self._closed:
                return {"ok": False, "aborted": True, "abort_reason": "closed", "frames_rendered": 0}
            self._cursor_anim_epoch += 1
            my_epoch = self._cursor_anim_epoch
            prev_pos = self._cursor_pos

        if start_pos is not None and len(start_pos) == 2:
            sx, sy = int(start_pos[0]), int(start_pos[1])
        elif prev_pos is not None:
            sx, sy = int(prev_pos[0]), int(prev_pos[1])
        else:
            vx, vy, vr, vb = self._resolve_virtual_screen_rect()
            sx = vx + max(1, (vr - vx) // 2)
            sy = vy + int(round((vb - vy) * 0.62))

        eff_dur_ms = max(40, min(1200, int(duration_ms or DEFAULT_VIRTUAL_CURSOR_GLIDE_MS)))
        eff_fps = max(15, min(120, int(fps or DEFAULT_VIRTUAL_CURSOR_FPS)))
        trajectory = compute_virtual_cursor_trajectory(
            sx,
            sy,
            tx,
            ty,
            duration_ms=eff_dur_ms,
            fps=eff_fps,
        )
        instant = bool(getattr(self._cursor_backend, "instant_animation", False))
        frame_interval_s = (eff_dur_ms / 1000.0) / float(max(1, len(trajectory) - 1))
        t0 = time.monotonic()

        rendered_pts: List[List[int]] = []
        recent_pts: Deque[Tuple[int, int]] = deque(maxlen=4)

        for idx, (px, py) in enumerate(trajectory):
            aborted, abort_reason = self._eval_cursor_abort(abort_check)
            if aborted:
                with self._lock:
                    self._cursor_aborted_count += 1
                self.hide_cursor(reason=f"glide_aborted:{abort_reason}")
                return {
                    "ok": False,
                    "aborted": True,
                    "abort_reason": abort_reason or "aborted",
                    "frames_rendered": len(rendered_pts),
                    "start": [sx, sy],
                    "target": [tx, ty],
                    "trajectory": rendered_pts,
                    "ripple_played": False,
                    "click_through": True,
                    "no_activate": True,
                }
            with self._lock:
                if self._closed or self._cursor_anim_epoch != my_epoch:
                    return {
                        "ok": False,
                        "aborted": True,
                        "abort_reason": "superseded_or_hidden",
                        "frames_rendered": len(rendered_pts),
                        "start": [sx, sy],
                        "target": [tx, ty],
                        "trajectory": rendered_pts,
                        "ripple_played": False,
                        "click_through": True,
                        "no_activate": True,
                    }
                self._cursor_pos = (px, py)
                self._cursor_visible = True

            trail_offsets = [(float(rx - px), float(ry - py)) for (rx, ry) in recent_pts]
            b_res = self._cursor_backend.show_frame(
                px,
                py,
                trail_offsets=trail_offsets,
                ripple_progress=0.0,
                alpha=1.0,
            )
            if not b_res.get("ok"):
                return {
                    "ok": False,
                    "aborted": False,
                    "error_code": str(b_res.get("error_code") or "virtual_cursor_render_failed"),
                    "error": str(b_res.get("error") or "虚拟光标渲染失败。"),
                    "frames_rendered": len(rendered_pts),
                    "start": [sx, sy],
                    "target": [tx, ty],
                    "trajectory": rendered_pts,
                    "ripple_played": False,
                }
            recent_pts.append((px, py))
            rendered_pts.append([px, py])

            if not instant and idx + 1 < len(trajectory):
                target_t = t0 + (idx + 1) * frame_interval_s
                rem = target_t - time.monotonic()
                if rem > 0.001:
                    time.sleep(min(0.025, rem))

        with self._lock:
            self._cursor_pos = (tx, ty)
            self._cursor_visible = True
            self._cursor_glide_count += 1

        ripple_played = False
        if click_ripple:
            rip_res = self.play_cursor_click_ripple(tx, ty, abort_check=abort_check)
            if rip_res.get("aborted"):
                return {
                    "ok": False,
                    "aborted": True,
                    "abort_reason": str(rip_res.get("abort_reason") or "aborted"),
                    "frames_rendered": len(rendered_pts),
                    "start": [sx, sy],
                    "target": [tx, ty],
                    "trajectory": rendered_pts,
                    "ripple_played": False,
                    "click_through": True,
                    "no_activate": True,
                }
            ripple_played = bool(rip_res.get("ripple_played"))

        return {
            "ok": True,
            "aborted": False,
            "start": [sx, sy],
            "target": [tx, ty],
            "frames_rendered": len(rendered_pts),
            "duration_ms": eff_dur_ms,
            "trajectory": rendered_pts,
            "ripple_played": ripple_played,
            "click_through": True,
            "no_activate": True,
            "ex_style": OVERLAY_REQUIRED_EX_STYLE,
        }

    def flash_click_marker(
        self,
        px: int,
        py: int,
        *,
        duration_s: float = DEFAULT_CLICK_MARKER_DURATION_S,
        color: str = "red",
        button: str = "left",
        radius: int = DEFAULT_CLICK_MARKER_RADIUS_PX,
    ) -> Dict[str, Any]:
        """Flash a lightweight click-through red targeting ring at physical `(px, py)` for ~0.45s.

        Never steals focus, never blocks mouse input, and in mock/isolated mode only records
        the event without creating any real Win32 window.
        """
        try:
            dur = float(duration_s)
            if not math.isfinite(dur):
                dur = DEFAULT_CLICK_MARKER_DURATION_S
        except (TypeError, ValueError):
            dur = DEFAULT_CLICK_MARKER_DURATION_S
        dur = round(max(MIN_CLICK_MARKER_DURATION_S, min(MAX_CLICK_MARKER_DURATION_S, dur)), 3)
        rad = max(10, min(48, int(radius)))
        px_i, py_i = int(px), int(py)
        btn = str(button or "left").strip().lower() or "left"
        rgb, color_hex = parse_overlay_color(color or "red")

        now = time.monotonic()
        marker = OverlayAnnotation(
            ann_id=f"clk_{uuid.uuid4().hex[:8]}",
            action="click_marker",
            x1_px=px_i,
            y1_px=py_i,
            x2_px=px_i + rad,
            y2_px=py_i + rad,
            text="",
            rgb=rgb,
            color_hex=color_hex,
            scope="screen",
            created_at=now,
            expires_at=now + dur,
            duration_s=dur,
            button=btn,
        )

        marker_meta = {
            "id": marker.ann_id,
            "action": "click_marker",
            "x_px": px_i,
            "y_px": py_i,
            "radius": rad,
            "button": btn,
            "color": color_hex,
            "duration_s": dur,
            "ts": round(time.time(), 3),
        }

        with self._lock:
            self._annotations = [a for a in self._annotations if a.expires_at > now]
            self._click_markers = [m for m in self._click_markers if m.expires_at > now]
            self._click_markers.append(marker)
            if len(self._click_markers) > MAX_ACTIVE_CLICK_MARKERS:
                self._click_markers = self._click_markers[-MAX_ACTIVE_CLICK_MARKERS:]
            self._click_marker_count += 1
            self._last_click_marker = dict(marker_meta)
            self._click_marker_history.appendleft(dict(marker_meta))
            render_items = self._all_render_items_locked()
            self._schedule_next_expiry_locked()

        screen_rect = self._resolve_virtual_screen_rect()
        b_res = self._backend.render(render_items, screen_rect)
        if not b_res.get("ok"):
            return {
                "ok": False,
                "error_code": str(b_res.get("error_code") or "click_marker_render_failed"),
                "error": str(b_res.get("error") or "点击定位红圈渲染失败。"),
            }

        self._emit_event(
            {
                **marker_meta,
                "active_count": len(self._annotations),
                "summary": f"点击落点闪圈：({px_i}, {py_i}) · {dur}s",
            }
        )
        return {
            "ok": True,
            **marker_meta,
            "click_through": True,
            "no_activate": True,
            "backend": b_res.get("backend", ""),
        }

    def annotate(
        self,
        action: str,
        x1: Any = None,
        y1: Any = None,
        x2: Any = None,
        y2: Any = None,
        text: str = "",
        color: str = "cyan",
        scope: str = "window",
        duration_s: Any = DEFAULT_ANNOTATE_DURATION_S,
        explicit_bbox: Optional[Any] = None,
        explicit_scope: Optional[str] = None,
    ) -> Dict[str, Any]:
        clean_action = str(action or "").strip().lower()
        if clean_action not in ANNOTATE_ACTIONS:
            return {
                "ok": False,
                "error_code": "invalid_annotate_action",
                "error": f"不支持的标注动作「{action}」，可选：{', '.join(ANNOTATE_ACTIONS)}",
            }
        if clean_action == "clear":
            return self.clear(reason="tool_clear")

        eff_scope_raw = explicit_scope if str(explicit_scope or "").strip().lower() in ANNOTATE_SCOPES else scope
        clean_scope = str(eff_scope_raw or "window").strip().lower()
        if clean_scope not in ANNOTATE_SCOPES:
            return {
                "ok": False,
                "error_code": "invalid_scope",
                "error": f"不支持的标注范围「{scope}」，可选：window 或 screen。",
            }

        try:
            dur = DEFAULT_ANNOTATE_DURATION_S if duration_s is None else float(duration_s)
            if not math.isfinite(dur):
                dur = DEFAULT_ANNOTATE_DURATION_S
        except (TypeError, ValueError):
            dur = DEFAULT_ANNOTATE_DURATION_S
        dur = max(MIN_ANNOTATE_DURATION_S, min(MAX_ANNOTATE_DURATION_S, dur))

        clean_text = (
            str(text or "").strip()[:120]
            if clean_action == "label"
            else sanitize_graphic_annotation_text(text)
        )
        if clean_action == "label" and not clean_text:
            return {
                "ok": False,
                "error_code": "empty_label_text",
                "error": "label 标注动作必须提供非空 text 文字内容。",
            }

        try:
            nx1 = _validate_norm(x1, "x1")
            ny1 = _validate_norm(y1, "y1")
            if clean_action == "draw_box":
                nx2 = _validate_norm(x2, "x2")
                ny2 = _validate_norm(y2, "y2")
            elif clean_action == "draw_arrow":
                if x2 is None or y2 is None:
                    # Smart default: draw arrow from top-right pointing toward (nx1, ny1)
                    nx2, ny2 = nx1, ny1
                    nx1 = min(1000.0, nx2 + 85.0) if nx2 <= 860.0 else max(0.0, nx2 - 85.0)
                    ny1 = max(0.0, ny2 - 85.0) if ny2 >= 140.0 else min(1000.0, ny2 + 85.0)
                else:
                    nx2 = _validate_norm(x2, "x2")
                    ny2 = _validate_norm(y2, "y2")
            else:
                nx2, ny2 = nx1, ny1
        except ValueError as exc:
            return {"ok": False, "error_code": "invalid_coordinates", "error": str(exc)}

        bbox, bbox_source = self._resolve_scope_bbox(clean_scope, explicit_bbox=explicit_bbox)
        px1, py1 = map_norm_point(nx1, ny1, bbox)
        px2, py2 = map_norm_point(nx2, ny2, bbox)
        rgb, color_hex = parse_overlay_color(color)

        now = time.monotonic()
        bound_hwnd, bound_title, bound_proc, is_browser = self._capture_bound_window_context()
        ann = OverlayAnnotation(
            ann_id=f"ann_{uuid.uuid4().hex[:8]}",
            action=clean_action,
            x1_px=px1,
            y1_px=py1,
            x2_px=px2,
            y2_px=py2,
            text=clean_text,
            rgb=rgb,
            color_hex=color_hex,
            scope=clean_scope,
            created_at=now,
            expires_at=now + dur,
            duration_s=round(dur, 2),
            bound_hwnd=bound_hwnd,
            bound_title=bound_title,
            bound_process=bound_proc,
            is_browser=is_browser,
        )

        with self._lock:
            self._annotations = [a for a in self._annotations if a.expires_at > now]
            self._click_markers = [m for m in self._click_markers if m.expires_at > now]
            self._annotations.append(ann)
            if len(self._annotations) > MAX_ACTIVE_ANNOTATIONS:
                self._annotations = self._annotations[-MAX_ACTIVE_ANNOTATIONS:]
            self._total_drawn += 1
            active_list = list(self._annotations)
            render_items = self._all_render_items_locked()
            self._schedule_next_expiry_locked()
            self._ensure_window_watch_locked()

        screen_rect = self._resolve_virtual_screen_rect()
        b_res = self._backend.render(render_items, screen_rect)
        if not b_res.get("ok"):
            return {
                "ok": False,
                "error_code": str(b_res.get("error_code") or "overlay_render_failed"),
                "error": str(b_res.get("error") or "屏幕标注渲染失败。"),
            }

        action_label = {"draw_box": "画框标注", "draw_arrow": "箭头标注", "label": "文字标注"}.get(clean_action, clean_action)
        summary = f"已添加{action_label}" + (f"：{clean_text}" if clean_text else f"（{px1},{py1}）")
        self._emit_event(
            {
                "action": clean_action,
                "id": ann.ann_id,
                "text": clean_text,
                "color": color_hex,
                "scope": clean_scope,
                "duration_s": ann.duration_s,
                "active_count": len(active_list),
                "summary": summary,
            }
        )
        return {
            "ok": True,
            "effect_status": "SUCCESS",
            "id": ann.ann_id,
            "action": clean_action,
            "scope": clean_scope,
            "bbox": list(bbox),
            "bbox_source": bbox_source,
            "x1_px": px1,
            "y1_px": py1,
            "x2_px": px2,
            "y2_px": py2,
            "text": clean_text,
            "color": color_hex,
            "duration_s": ann.duration_s,
            "bound_hwnd": ann.bound_hwnd,
            "bound_title": ann.bound_title,
            "is_browser": bool(ann.is_browser),
            "active_count": len(active_list),
            "click_through": True,
            "no_activate": True,
            "backend": b_res.get("backend", ""),
        }

    def handle_tool_call(self, name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        if name != SCREEN_OVERLAY_TOOL_NAME:
            return {"ok": False, "error_code": "unknown_overlay_tool", "error": f"未知标注工具：{name}"}
        params = args if isinstance(args, dict) else {}
        act = str(params.get("action") or "").strip().lower()
        if act in (
            "annotate_circle",
            "annotate_box",
            "annotate_arrow",
            "annotate_path",
            "annotate_text",
            "annotate_clear",
            "circle",
            "path",
            "route",
            "text",
        ):
            step_copy = dict(params)
            if not act.startswith("annotate_"):
                step_copy["action"] = {
                    "circle": "annotate_circle",
                    "path": "annotate_path",
                    "route": "annotate_path",
                    "text": "annotate_text",
                }.get(act, f"annotate_{act}")
            return self.annotate_primitive(step_copy)
        return self.annotate(
            action=act,
            x1=params.get("x1"),
            y1=params.get("y1"),
            x2=params.get("x2"),
            y2=params.get("y2"),
            text=str(params.get("text") or ""),
            color=str(params.get("color") or "cyan"),
            scope=str(params.get("scope") or "window"),
            duration_s=params.get("duration_s", DEFAULT_ANNOTATE_DURATION_S),
        )

    def snapshot(self) -> Dict[str, Any]:
        self.prune_expired()
        with self._lock:
            now = time.monotonic()
            active = [a.to_dict(now) for a in self._annotations]
            active_markers = [m.to_dict(now) for m in self._click_markers]
            return {
                "ready": True,
                "version": SCREEN_OVERLAY_VERSION,
                "tools": list(SCREEN_OVERLAY_TOOL_NAMES),
                "supported_actions": list(ANNOTATE_ACTIONS),
                "default_duration_s": DEFAULT_ANNOTATE_DURATION_S,
                "click_marker_default_duration_s": DEFAULT_CLICK_MARKER_DURATION_S,
                "ex_style": OVERLAY_REQUIRED_EX_STYLE,
                "click_through": True,
                "no_activate": True,
                "active_count": len(active),
                "active_annotations": active,
                "active_click_markers": active_markers,
                "click_marker_count": self._click_marker_count,
                "last_click_marker": dict(self._last_click_marker) if self._last_click_marker else None,
                "total_drawn": self._total_drawn,
                "total_cleared": self._total_cleared,
                "last_event": dict(self._last_event) if self._last_event else None,
                "virtual_cursor": {
                    "ready": True,
                    "visible": bool(self._cursor_visible),
                    "position": list(self._cursor_pos) if self._cursor_pos is not None else None,
                    "ex_style": OVERLAY_REQUIRED_EX_STYLE,
                    "click_through": True,
                    "no_activate": True,
                    "exclude_from_capture": True,
                    "glide_count": self._cursor_glide_count,
                    "ripple_count": self._cursor_ripple_count,
                    "hide_count": self._cursor_hide_count,
                    "aborted_count": self._cursor_aborted_count,
                },
                "skydive": {
                    "ready": True,
                    "enabled": bool(self._enabled),
                    "headless": bool(self._headless),
                    "mode": self._skydive_mode,
                    "visible": bool(self._skydive_visible),
                    "text": self._skydive_text,
                    "opacity": round(self._skydive_opacity, 3),
                    "phase": round(self._skydive_phase, 4),
                    "palette": get_skydive_mode_style(self._skydive_mode),
                    "animation_running": bool(
                        self._skydive_anim_thread is not None and self._skydive_anim_thread.is_alive()
                    ),
                    "ex_style": OVERLAY_REQUIRED_EX_STYLE,
                    "capsule_ex_style": CAPSULE_REQUIRED_EX_STYLE,
                    "display_affinity": WDA_EXCLUDEFROMCAPTURE,
                    "exclude_from_capture": True,
                    "click_through": True,
                    "no_activate": True,
                    "capsule_layout": dict(self._skydive_last_capsule_layout)
                    if self._skydive_last_capsule_layout is not None
                    else None,
                    "mode_changes": self._skydive_mode_changes,
                    "stop_clicks": self._skydive_stop_clicks,
                    "hide_count": self._skydive_hide_count,
                },
                "sayhand_annotate": (
                    self.annotate_engine.snapshot()
                    if getattr(self, "annotate_engine", None) is not None
                    else None
                ),
            }

    def shutdown(self) -> None:
        with self._lock:
            self._closed = True
            self._cursor_anim_epoch += 1
            self._cursor_visible = False
            self._stop_atmosphere_anim_locked()
            self._skydive_mode = "idle"
            self._skydive_render_mode = "idle"
            self._skydive_text = ""
            self._skydive_opacity = 0.0
            self._skydive_target_opacity = 0.0
            self._skydive_visible = False
            self._skydive_last_capsule_layout = None
            anim_thr = self._skydive_anim_thread
            watch_thr = self._window_watch_thread
            self._stop_window_watch_locked()
            self._annotations.clear()
            self._click_markers.clear()
            self._cancel_timer_locked()
        if anim_thr is not None and anim_thr.is_alive() and threading.current_thread() is not anim_thr:
            anim_thr.join(timeout=1.0)
        if watch_thr is not None and watch_thr.is_alive() and threading.current_thread() is not watch_thr:
            watch_thr.join(timeout=1.0)
        eng = getattr(self, "annotate_engine", None)
        if eng is not None:
            try:
                eng.shutdown()
            except Exception:
                pass
        try:
            self._atmosphere_backend.close()
        except Exception:
            pass
        try:
            self._cursor_backend.close()
        except Exception:
            pass
        try:
            self._backend.close()
        except Exception:
            pass


# Public alias for Skydive Visual Atmosphere Layer callers
SkydiveOverlay = ScreenOverlayManager
