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

    def to_dict(self, now: Optional[float] = None) -> Dict[str, Any]:
        cur = time.monotonic() if now is None else now
        return {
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
        }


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
            if ann.text:
                _draw_pill_label(bx1, by1, ann.text, ann.rgb, above=True)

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
            if ann.text:
                _draw_pill_label(lx1, ly1, ann.text, ann.rgb, above=True)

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
                                "button": item.get("text", "left"),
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
    _ov_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _ov_gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

    _LRESULT = ctypes.c_ssize_t
    _WPARAM = ctypes.c_size_t
    _LPARAM = ctypes.c_ssize_t
    _OV_WNDPROC = ctypes.WINFUNCTYPE(_LRESULT, wintypes.HWND, wintypes.UINT, _WPARAM, _LPARAM)

    _WM_DESTROY = 0x0002
    _WM_MOUSEACTIVATE = 0x0021
    _WM_NCHITTEST = 0x0084
    _WM_APP_RENDER = 0x8000 + 211
    _WM_APP_CLEAR = 0x8000 + 212
    _WM_APP_CLOSE = 0x8000 + 213
    _MA_NOACTIVATE = 3
    _HTTRANSPARENT = -1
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
        if os.name != "nt":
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
        if hwnd and _ov_user32.IsWindow(hwnd):
            _ov_user32.PostMessageW(hwnd, _WM_APP_CLEAR, 0, 0)
        return {"ok": True, "backend": "win32", "visible": False, "cleared": True}

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._pending_annotations = []
            hwnd = self._hwnd
            thr = self._thread
        if hwnd and _ov_user32.IsWindow(hwnd):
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
        if os.name != "nt":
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
        if hwnd and _ov_user32.IsWindow(hwnd):
            _ov_user32.PostMessageW(hwnd, _WM_APP_CLEAR, 0, 0)
        return {"ok": True, "backend": "win32_virtual_cursor", "visible": False, "hidden": True}

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._pending_frame = None
            hwnd = self._hwnd
            thr = self._thread
        if hwnd and _ov_user32.IsWindow(hwnd):
            _ov_user32.PostMessageW(hwnd, _WM_APP_CLOSE, 0, 0)
        if thr is not None and thr.is_alive() and threading.current_thread() is not thr:
            thr.join(timeout=2.0)


# ── ScreenOverlayManager (Coordinate Resolution, Auto-Expiry & Esc Clear) ───────


class ScreenOverlayManager:
    """Thread-safe coordinator for `desktop_annotate` click-through screen overlays."""

    def __init__(
        self,
        *,
        backend: Optional[OverlayBackend] = None,
        cursor_backend: Optional[VirtualCursorBackend] = None,
        get_last_capture_meta: Optional[Callable[[], Optional[Dict[str, Any]]]] = None,
        get_screen_rect: Optional[Callable[[], Optional[Tuple[int, int, int, int]]]] = None,
        get_top_business_window: Optional[Callable[[], Optional[Dict[str, Any]]]] = None,
        on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
        self_pid: Optional[int] = None,
        enable_expiry_timer: bool = True,
    ) -> None:
        self._backend: OverlayBackend = backend if backend is not None else Win32OverlayBackend()
        if cursor_backend is not None:
            self._cursor_backend: VirtualCursorBackend = cursor_backend
        elif isinstance(self._backend, Win32OverlayBackend):
            self._cursor_backend = Win32VirtualCursorBackend()
        elif isinstance(self._backend, NullBlockedOverlayBackend):
            self._cursor_backend = NullBlockedVirtualCursorBackend()
        else:
            self._cursor_backend = MockVirtualCursorBackend()
        self._get_last_capture_meta = get_last_capture_meta
        self._get_screen_rect = get_screen_rect
        self._get_top_business_window = get_top_business_window
        self._on_event = on_event
        self._self_pid = self_pid
        self._enable_expiry_timer = bool(enable_expiry_timer)

        self._lock = threading.RLock()
        self._annotations: List[OverlayAnnotation] = []
        self._click_markers: List[OverlayAnnotation] = []
        self._expiry_timer: Optional[threading.Timer] = None
        self._audit_log: Deque[Dict[str, Any]] = deque(maxlen=MAX_OVERLAY_AUDIT_LOG)
        self._click_marker_history: Deque[Dict[str, Any]] = deque(maxlen=MAX_OVERLAY_AUDIT_LOG)
        self._last_event: Optional[Dict[str, Any]] = None
        self._last_click_marker: Optional[Dict[str, Any]] = None
        self._total_drawn: int = 0
        self._total_cleared: int = 0
        self._click_marker_count: int = 0
        # Virtual AI cursor state (v44)
        self._cursor_pos: Optional[Tuple[int, int]] = None
        self._cursor_visible: bool = False
        self._cursor_anim_epoch: int = 0
        self._cursor_glide_count: int = 0
        self._cursor_ripple_count: int = 0
        self._cursor_hide_count: int = 0
        self._cursor_aborted_count: int = 0
        self._closed: bool = False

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

    def prune_expired(self) -> int:
        """Remove expired annotations and transient click markers, re-rendering or hiding overlay."""
        with self._lock:
            now = time.monotonic()
            before_ann = len(self._annotations)
            before_clk = len(self._click_markers)
            self._annotations = [a for a in self._annotations if a.expires_at > now]
            self._click_markers = [m for m in self._click_markers if m.expires_at > now]
            removed_ann = before_ann - len(self._annotations)
            removed_clk = before_clk - len(self._click_markers)
            removed_total = removed_ann + removed_clk
            remaining_all = self._all_render_items_locked()
            if removed_ann > 0:
                self._total_cleared += removed_ann
            self._schedule_next_expiry_locked()
        if removed_total > 0:
            if remaining_all:
                self._backend.render(remaining_all, self._resolve_virtual_screen_rect())
            else:
                self._backend.clear()
        return removed_total

    def clear(self, reason: str = "manual_clear") -> Dict[str, Any]:
        with self._lock:
            cleared = len(self._annotations)
            cleared_markers = len(self._click_markers)
            self._annotations.clear()
            self._click_markers.clear()
            self._cancel_timer_locked()
            self._total_cleared += cleared
        b_res = self._backend.clear()
        self.hide_cursor(reason=f"clear:{reason}")
        self._emit_event(
            {
                "action": "clear",
                "reason": str(reason or "clear"),
                "cleared_count": cleared,
                "cleared_click_markers": cleared_markers,
                "active_count": 0,
                "summary": f"已清空屏幕标注（共 {cleared} 项）",
            }
        )
        return {
            "ok": True,
            "action": "clear",
            "reason": str(reason or "clear"),
            "cleared_count": cleared,
            "cleared_click_markers": cleared_markers,
            "active_count": 0,
            "backend": b_res.get("backend", ""),
        }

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
            text=btn,
            rgb=rgb,
            color_hex=color_hex,
            scope="screen",
            created_at=now,
            expires_at=now + dur,
            duration_s=dur,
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

        clean_text = str(text or "").strip()[:120]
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
            "active_count": len(active_list),
            "click_through": True,
            "no_activate": True,
            "backend": b_res.get("backend", ""),
        }

    def handle_tool_call(self, name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        if name != SCREEN_OVERLAY_TOOL_NAME:
            return {"ok": False, "error_code": "unknown_overlay_tool", "error": f"未知标注工具：{name}"}
        params = args if isinstance(args, dict) else {}
        return self.annotate(
            action=str(params.get("action") or ""),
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
                    "glide_count": self._cursor_glide_count,
                    "ripple_count": self._cursor_ripple_count,
                    "hide_count": self._cursor_hide_count,
                    "aborted_count": self._cursor_aborted_count,
                },
            }

    def shutdown(self) -> None:
        with self._lock:
            self._closed = True
            self._cursor_anim_epoch += 1
            self._cursor_visible = False
            self._annotations.clear()
            self._click_markers.clear()
            self._cancel_timer_locked()
        try:
            self._cursor_backend.close()
        except Exception:
            pass
        try:
            self._backend.close()
        except Exception:
            pass
