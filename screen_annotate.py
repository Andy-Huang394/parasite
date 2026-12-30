"""SayHand-style transparent click-through screen brush & text annotation engine (Stage 2 / item 252).

Pure Python stdlib (`ctypes` Win32 layered window + `UpdateLayeredWindow`) + Pillow renderer.
Zero new third-party GUI dependencies.

Key properties:
- Full-screen transparent click-through topmost window:
    WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW
  with `SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)` (0x11) so screenshots and
  vision models NEVER see drawn strokes (0 D1 self-interference).
- Safe headless / D1-offline-guard degradation to pure in-memory canvas state machine
  (ZERO `CreateWindowExW` / `RegisterClassExW` calls, ZERO WinMM, ZERO desktop interference).
- 6 progressive-stroke animated primitives (0..1000 normalized or physical pixel coords):
    * `annotate_circle` : organic hand-drawn circle/ellipse (center+radius or bbox)
    * `annotate_box`    : rounded highlight box drawn edge-by-edge
    * `annotate_arrow`  : directional arrow extending from start to tip + filled head
    * `annotate_path`   : multi-point Catmull-Rom smooth route/freehand brush
    * `annotate_text`   : high-contrast CN/EN text on rounded plate with auto WCAG ink & char reveal
    * `annotate_clear`  : erase by ID or clear all annotations
- Built-in EN/ZH palette (default `violet`), `stay` duration (`short` ~6s, `long` ~18s, `keep` persistent),
  and Skydive `screen_overlay.set_mode("annotating", "正在监控 · 标注中")` linkage.
"""

from __future__ import annotations

from collections import deque
import ctypes
from ctypes import wintypes
from dataclasses import dataclass, field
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


SAYHAND_ANNOTATE_VERSION = 1

ANNOTATE_PRIMITIVE_ACTIONS: Tuple[str, ...] = (
    "annotate_circle",
    "annotate_box",
    "annotate_arrow",
    "annotate_path",
    "annotate_text",
    "annotate_clear",
)
ANNOTATE_SCOPES: Tuple[str, ...] = ("window", "screen")

# Win32 layered click-through window style constants
WS_POPUP = 0x80000000
WS_EX_TOPMOST = 0x00000008
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_LAYERED = 0x00080000
WS_EX_NOACTIVATE = 0x08000000

ANNOTATE_REQUIRED_EX_STYLE = (
    WS_EX_LAYERED
    | WS_EX_TRANSPARENT
    | WS_EX_TOPMOST
    | WS_EX_NOACTIVATE
    | WS_EX_TOOLWINDOW
)
WDA_NONE = 0x00000000
WDA_EXCLUDEFROMCAPTURE = 0x00000011

# Stay presets matching SayHand annotate.rs semantics
STAY_PRESETS_S: Dict[str, float] = {
    "short": 6.0,
    "long": 18.0,
    "keep": math.inf,
}
STAY_ALIASES: Dict[str, str] = {
    "short": "short",
    "brief": "short",
    "quick": "short",
    "短": "short",
    "短暂": "short",
    "long": "long",
    "normal": "long",
    "default": "long",
    "长": "long",
    "较长": "long",
    "keep": "keep",
    "forever": "keep",
    "permanent": "keep",
    "persist": "keep",
    "stay": "keep",
    "常驻": "keep",
    "保持": "keep",
    "保留": "keep",
    "一直": "keep",
}
DEFAULT_STAY = "long"
MIN_STAY_DURATION_S = 0.5
MAX_STAY_DURATION_S = 300.0

DEFAULT_STROKE_ANIM_S = 0.42
DEFAULT_TEXT_ANIM_S = 0.30
DEFAULT_FADE_OUT_S = 0.35
DEFAULT_ANNOTATE_FPS = 30
MAX_ACTIVE_SAYHAND_ITEMS = 32
MAX_SAYHAND_AUDIT_LOG = 40

# Built-in SayHand palette (default: violet blue-purple)
DEFAULT_ANNOTATE_COLOR = "violet"
ANNOTATE_PALETTE: Dict[str, Tuple[int, int, int]] = {
    "violet": (139, 92, 246),
    "red": (239, 68, 68),
    "orange": (249, 115, 22),
    "yellow": (250, 204, 21),
    "green": (34, 197, 94),
    "blue": (59, 130, 246),
    "pink": (236, 72, 153),
    "white": (248, 250, 252),
    "black": (17, 24, 39),
    "gray": (148, 163, 184),
    # Helpful aliases & legacy colors
    "purple": (168, 85, 247),
    "indigo": (99, 102, 241),
    "cyan": (56, 217, 192),
    "teal": (45, 212, 191),
    "amber": (245, 158, 11),
    "rose": (244, 63, 94),
    "emerald": (16, 185, 129),
    "sky": (56, 189, 248),
    "grey": (148, 163, 184),
    # Chinese color names
    "紫": (139, 92, 246),
    "紫色": (139, 92, 246),
    "蓝紫": (139, 92, 246),
    "蓝紫色": (139, 92, 246),
    "红": (239, 68, 68),
    "红色": (239, 68, 68),
    "橙": (249, 115, 22),
    "橙色": (249, 115, 22),
    "橘": (249, 115, 22),
    "橘色": (249, 115, 22),
    "黄": (250, 204, 21),
    "黄色": (250, 204, 21),
    "绿": (34, 197, 94),
    "绿色": (34, 197, 94),
    "蓝": (59, 130, 246),
    "蓝色": (59, 130, 246),
    "青": (56, 217, 192),
    "青色": (56, 217, 192),
    "粉": (236, 72, 153),
    "粉色": (236, 72, 153),
    "粉红": (236, 72, 153),
    "粉红色": (236, 72, 153),
    "白": (248, 250, 252),
    "白色": (248, 250, 252),
    "黑": (17, 24, 39),
    "黑色": (17, 24, 39),
    "灰": (148, 163, 184),
    "灰色": (148, 163, 184),
}

TEXT_SIZE_MAP: Dict[str, int] = {
    "small": 18,
    "normal": 24,
    "large": 34,
    "huge": 48,
}
TEXT_SIZE_ALIASES: Dict[str, str] = {
    "small": "small",
    "sm": "small",
    "s": "small",
    "小": "small",
    "normal": "normal",
    "medium": "normal",
    "md": "normal",
    "m": "normal",
    "中": "normal",
    "标准": "normal",
    "large": "large",
    "lg": "large",
    "l": "large",
    "大": "large",
    "huge": "huge",
    "xl": "huge",
    "xxl": "huge",
    "超大": "huge",
    "特大": "huge",
}

DEFAULT_DARK_PLATE_RGB: Tuple[int, int, int] = (15, 20, 32)
LIGHT_TEXT_RGB: Tuple[int, int, int] = (248, 250, 252)
DARK_TEXT_RGB: Tuple[int, int, int] = (15, 23, 42)
DEFAULT_TEXT_MAX_CHARS: int = 600
DEFAULT_TEXT_MAX_LINE_WIDTH_PX: int = 520

PLATE_NONE_ALIASES = frozenset(
    {
        "none",
        "transparent",
        "clear",
        "no",
        "off",
        "false",
        "0",
        "plain",
        "bare",
        "无",
        "无底板",
        "透明",
        "纯字",
    }
)
_MATH_WRAP_BREAK_CHARS = frozenset(" \t，。；：、！？）】》,;+-=*/")

_HEX_COLOR_RE = re.compile(r"^#?([0-9a-fA-F]{6})$")
_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")
_CLICK_DEBUG_PREFIX_RE = re.compile(
    r"^(?:left|right|double|single)?[\s_\-]*click(?:\b|[\s_\-:=/])",
    re.IGNORECASE,
)
_CLICK_OR_DEPTH_DEBUG_RE = re.compile(
    r"\b(?:click[\s_\-]*(?:depth|marker|target|point|pos|coord|button|here|to|at|step|count|area|box|circle)|"
    r"depth[\s_\-:=]*\d+|click_depth|look_closer|stroke_width|coord_space|duration_s|effect_status|"
    r"annotate_(?:circle|box|arrow|path|text|clear)|draw_(?:box|arrow|circle|path)|"
    r"desktop_(?:annotate|click|act)|quick_desktop_action|show_annotation|clear_annotate)\b",
    re.IGNORECASE,
)
_KV_DEBUG_TOKEN_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_.\-]{0,31}\s*[:=]\s*[^\s]+$")
_DIRECTIVE_DEBUG_RE = re.compile(r"^@(?:uia|look_closer|note)\b", re.IGNORECASE)
_INTERNAL_ID_RE = re.compile(r"^(?:sh_(?:cir|box|arr|pth|txt)|ann|clk)_[0-9a-f]{4,}$", re.IGNORECASE)
_SNAKE_CASE_ID_RE = re.compile(r"^[a-z][a-z0-9]*(?:_[a-z0-9]+)+$", re.IGNORECASE)
_CAMEL_CASE_ID_RE = re.compile(r"^[a-z]+[A-Z][a-zA-Z0-9]*$")
_DEBUG_SINGLE_WORDS = frozenset(
    {
        "click", "clicks", "clicked", "clicking", "depth", "target", "marker", "overlay",
        "canvas", "window", "screen", "norm", "pixel", "px", "physical", "left", "right",
        "double", "middle", "short", "long", "keep", "default", "none", "null", "nil",
        "true", "false", "ok", "success", "failed", "error", "debug", "reason", "label",
        "text", "circle", "box", "arrow", "path", "route", "clear", "hover", "focus",
        "drag", "scroll", "wait", "step", "action", "tool", "status", "bbox", "hwnd",
        "pid", "uia", "scope", "stay", "color", "size", "plate", "radius", "stroke",
        "highlight", "annotation", "annotate", "pointer", "cursor", "ripple", "button",
    }
)
_ASCII_DEBUG_KEYWORDS_RE = re.compile(
    r"\b(?:click|depth|bbox|hwnd|pid|uia|coord|coords|x_norm|y_norm|stroke_width|"
    r"coord_space|duration_s|effect_status|look_closer|overlay|marker|tooltip|"
    r"debug|clickable|focus_window|open_app|window_action|desktop_act|desktop_click|"
    r"desktop_annotate|annotate_circle|annotate_box|annotate_arrow|annotate_path|"
    r"annotate_text|annotate_clear|draw_box|draw_arrow|click_marker)\b",
    re.IGNORECASE,
)

# Known desktop browser processes & title markers for tab-change auto-clear (item 262)
KNOWN_BROWSER_PROCESSES = frozenset(
    {
        "chrome.exe",
        "msedge.exe",
        "firefox.exe",
        "brave.exe",
        "arc.exe",
        "opera.exe",
        "vivaldi.exe",
        "360chrome.exe",
        "360se.exe",
        "qqbrowser.exe",
        "sogouexplorer.exe",
        "chromium.exe",
        "centbrowser.exe",
        "waterfox.exe",
        "librewolf.exe",
        "browser.exe",
        "iexplore.exe",
        "edge.exe",
        "chrome",
        "msedge",
        "firefox",
        "brave",
        "arc",
        "opera",
        "vivaldi",
        "360chrome",
        "360se",
        "qqbrowser",
        "sogouexplorer",
        "chromium",
        "centbrowser",
        "waterfox",
        "librewolf",
        "browser",
        "iexplore",
        "edge",
    }
)
_BROWSER_TITLE_MARKERS: Tuple[str, ...] = (
    "google chrome",
    "microsoft edge",
    "microsoft\u200b edge",
    "mozilla firefox",
    "- chrome",
    "— chrome",
    "- edge",
    "— edge",
    "- brave",
    "- opera",
    "- vivaldi",
    "- arc",
    "360安全浏览器",
    "360极速浏览器",
    "qq浏览器",
    "搜狗高速浏览器",
    "夸克浏览器",
)
DEFAULT_WINDOW_WATCH_INTERVAL_S = 0.20


def sanitize_graphic_annotation_text(text: Any) -> str:
    """Filter internal/English debug strings from graphic annotations (`circle`/`box`/`arrow`/`path`).

    Pure graphic annotations must NEVER render internal action names, field names, or
    `Click ...` / `depth` debug labels on screen. Clean user-readable labels (such as
    Chinese explanations or short non-debug captions) pass through untouched.
    """
    raw = str(text or "").strip()[:120]
    if not raw:
        return ""
    if _DIRECTIVE_DEBUG_RE.search(raw):
        return ""
    if _INTERNAL_ID_RE.fullmatch(raw):
        return ""
    if (raw.startswith("{") and raw.endswith("}")) or (raw.startswith("[") and raw.endswith("]")):
        return ""
    if _CLICK_OR_DEPTH_DEBUG_RE.search(raw):
        return ""
    if _CLICK_DEBUG_PREFIX_RE.search(raw):
        return ""

    has_cjk = bool(_CJK_CHAR_RE.search(raw))
    if has_cjk:
        return raw

    # Pure non-CJK (ASCII / English) strings: reject internal field names, code identifiers, and debug words.
    low = raw.lower()
    if low in _DEBUG_SINGLE_WORDS:
        return ""
    if _KV_DEBUG_TOKEN_RE.fullmatch(raw):
        return ""
    if _SNAKE_CASE_ID_RE.fullmatch(raw) or _CAMEL_CASE_ID_RE.fullmatch(raw):
        return ""
    if _ASCII_DEBUG_KEYWORDS_RE.search(raw):
        return ""
    parts = [p for p in re.split(r"[\s,;]+", raw) if p]
    if parts and all(
        (
            p.lower() in _DEBUG_SINGLE_WORDS
            or _KV_DEBUG_TOKEN_RE.fullmatch(p)
            or _SNAKE_CASE_ID_RE.fullmatch(p)
            or _CAMEL_CASE_ID_RE.fullmatch(p)
            or re.fullmatch(r"\d+(?:\.\d+)?", p)
        )
        for p in parts
    ):
        return ""
    return raw


def is_browser_window_context(
    *,
    title: str = "",
    process_name: str = "",
    class_name: str = "",
    is_browser: Optional[bool] = None,
) -> bool:
    """Return True when a bound window belongs to a web browser whose title tracks the active tab."""
    if isinstance(is_browser, bool):
        return is_browser
    proc = str(process_name or "").strip().lower()
    if proc:
        base = os.path.basename(proc)
        stem = base[:-4] if base.endswith(".exe") else base
        if base in KNOWN_BROWSER_PROCESSES or stem in KNOWN_BROWSER_PROCESSES:
            return True
    cls_l = str(class_name or "").strip().lower()
    if "mozillawindowclass" in cls_l:
        return True
    title_l = str(title or "").strip().lower()
    if title_l and any(marker in title_l for marker in _BROWSER_TITLE_MARKERS):
        return True
    return False


def _invoke_window_probe(
    probe: Optional[Callable[..., Any]],
    bound_hwnd: Optional[int],
) -> Optional[Dict[str, Any]]:
    """Invoke a dependency-injected `window_probe` supporting both `probe(hwnd)` and `probe()` signatures."""
    if probe is None:
        return None
    try:
        res = probe(bound_hwnd)
    except TypeError:
        try:
            res = probe()
        except Exception:
            return None
    except Exception:
        return None
    return res if isinstance(res, dict) else None


def evaluate_bound_window_invalidation(
    bound_hwnd: int,
    bound_title: str,
    is_browser: bool,
    probe_state: Optional[Dict[str, Any]],
    *,
    bound_scroll_seq: Optional[int] = None,
) -> Optional[str]:
    """Decide whether a window-bound annotation should be immediately auto-cleared.

    Returns an invalidation reason string (`window_closed` | `window_hidden` | `window_minimized` |
    `foreground_switched` | `browser_tab_changed` | `window_scrolled` | `window_content_changed`)
    or `None` when the bound page is still active and un-scrolled.
    """
    if not bound_hwnd or probe_state is None:
        return None
    if probe_state.get("exists") is False or probe_state.get("is_window") is False:
        return "window_closed"
    if probe_state.get("visible") is False or probe_state.get("is_visible") is False:
        return "window_hidden"
    if (
        probe_state.get("minimized") is True
        or probe_state.get("iconic") is True
        or probe_state.get("is_iconic") is True
    ):
        return "window_minimized"

    fg_key_present = "fg_hwnd" in probe_state or "foreground_hwnd" in probe_state
    if fg_key_present:
        fg_raw = probe_state.get("fg_hwnd") if "fg_hwnd" in probe_state else probe_state.get("foreground_hwnd")
        if fg_raw is not None:
            try:
                fg_hwnd = int(fg_raw or 0)
            except (TypeError, ValueError):
                fg_hwnd = 0
            if fg_hwnd != int(bound_hwnd):
                return "foreground_switched"

    if is_browser and str(bound_title or "").strip():
        cur_title_raw = None
        for tk in ("title", "window_title", "fg_title"):
            if tk in probe_state and probe_state[tk] is not None:
                cur_title_raw = probe_state[tk]
                break
        if cur_title_raw is not None:
            if str(cur_title_raw).strip() != str(bound_title).strip():
                return "browser_tab_changed"

    if (
        probe_state.get("scrolled") is True
        or probe_state.get("window_scrolled") is True
        or probe_state.get("page_turned") is True
    ):
        return "window_scrolled"
    if bound_scroll_seq is not None and "scroll_seq" in probe_state and probe_state.get("scroll_seq") is not None:
        try:
            if int(probe_state["scroll_seq"]) != int(bound_scroll_seq):
                return "window_scrolled"
        except (TypeError, ValueError):
            pass
    if probe_state.get("content_changed") is True:
        return "window_content_changed"
    return None


# ── Pure Helpers: Color, Luminance Contrast, Stay & Coordinates ───────────────


def parse_annotate_color(color: Optional[str]) -> Tuple[Tuple[int, int, int], str, str]:
    """Parse EN/ZH color name or `#RRGGBB` into `(rgb, hex_str, normalized_name)`.

    Defaults to SayHand `violet` `(139, 92, 246)`.
    """
    raw = str(color or "").strip().lower()
    if raw in ANNOTATE_PALETTE:
        rgb = ANNOTATE_PALETTE[raw]
        return rgb, f"#{rgb[0]:02x}{rgb[1]:02x}{rgb[2]:02x}", raw
    m = _HEX_COLOR_RE.fullmatch(raw)
    if m:
        hx = m.group(1)
        rgb = (int(hx[0:2], 16), int(hx[2:4], 16), int(hx[4:6], 16))
        return rgb, f"#{hx.lower()}", f"#{hx.lower()}"
    rgb = ANNOTATE_PALETTE[DEFAULT_ANNOTATE_COLOR]
    return rgb, f"#{rgb[0]:02x}{rgb[1]:02x}{rgb[2]:02x}", DEFAULT_ANNOTATE_COLOR


def relative_luminance(rgb: Tuple[int, int, int]) -> float:
    """Compute WCAG 2.1 relative luminance in `[0.0, 1.0]` for an sRGB `(r, g, b)` tuple."""
    def _lin(ch: int) -> float:
        c = max(0.0, min(255.0, float(ch))) / 255.0
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = rgb
    return 0.2126 * _lin(r) + 0.7152 * _lin(g) + 0.0722 * _lin(b)


def contrast_ratio(rgb1: Tuple[int, int, int], rgb2: Tuple[int, int, int]) -> float:
    """Return WCAG contrast ratio in `[1.0, 21.0]` between two sRGB tuples."""
    l1 = relative_luminance(rgb1)
    l2 = relative_luminance(rgb2)
    hi, lo = (l1, l2) if l1 >= l2 else (l2, l1)
    return (hi + 0.05) / (lo + 0.05)


def pick_contrast_text_rgb(plate_rgb: Tuple[int, int, int]) -> Tuple[int, int, int]:
    """Automatically select high-contrast white or dark text color for a given plate background."""
    white_cr = contrast_ratio(plate_rgb, LIGHT_TEXT_RGB)
    dark_cr = contrast_ratio(plate_rgb, DARK_TEXT_RGB)
    return DARK_TEXT_RGB if dark_cr > white_cr else LIGHT_TEXT_RGB


def is_plateless_mode(plate: Optional[Any]) -> bool:
    """Return True when `plate` requests transparent no-plate pen text (e.g. `plate="none"`)."""
    if plate is False:
        return True
    if plate is None or plate is True or isinstance(plate, (tuple, list)):
        return False
    return str(plate).strip().lower() in PLATE_NONE_ALIASES


def resolve_text_plate_colors(
    accent_rgb: Tuple[int, int, int],
    *,
    plate: Optional[Any] = None,
) -> Tuple[Tuple[int, int, int], Tuple[int, int, int], Tuple[int, int, int]]:
    """Resolve `(plate_rgb, text_rgb, border_rgb)` for `annotate_text`.

    - Default (`plate=None` or `"dark"`): dark rounded plate `(15, 20, 32)` with white text and `accent_rgb` rim.
    - `plate="none"` / `"transparent"` / `False`: transparent background (no plate drawn), direct colored ink
      `text_rgb=accent_rgb`, and subtle contrasting glyph halo `border_rgb` (soft white for red/blue/dark ink,
      dark for very bright ink) for crisp readability over white/light-gray digital worksheets.
    - `plate="accent"` / `"color"` / `"colored"`: plate filled with `accent_rgb`, auto-picked white/black text!
    - `plate=<color name or #RRGGBB>`: plate filled with that color, auto-picked white/black text!
    """
    if is_plateless_mode(plate):
        # Direct colored ink with gentle contrasting glyph-outline halo; no background plate will be rendered.
        halo_rgb = DARK_TEXT_RGB if relative_luminance(accent_rgb) >= 0.72 else (255, 255, 255)
        return (0, 0, 0), accent_rgb, halo_rgb
    if plate is None or plate is True:
        plate_rgb = DEFAULT_DARK_PLATE_RGB
        border_rgb = accent_rgb
    elif isinstance(plate, (tuple, list)) and len(plate) == 3:
        plate_rgb = (
            max(0, min(255, int(plate[0]))),
            max(0, min(255, int(plate[1]))),
            max(0, min(255, int(plate[2]))),
        )
        border_rgb = accent_rgb
    else:
        p_raw = str(plate or "").strip().lower()
        if p_raw in ("", "default", "dark", "auto"):
            plate_rgb = DEFAULT_DARK_PLATE_RGB
            border_rgb = accent_rgb
        elif p_raw in ("accent", "color", "colored", "fill"):
            plate_rgb = accent_rgb
            border_rgb = pick_contrast_text_rgb(plate_rgb)
        else:
            plate_rgb, _, _ = parse_annotate_color(p_raw)
            border_rgb = accent_rgb if contrast_ratio(plate_rgb, accent_rgb) >= 1.8 else pick_contrast_text_rgb(plate_rgb)
    text_rgb = pick_contrast_text_rgb(plate_rgb)
    return plate_rgb, text_rgb, border_rgb


def normalize_stay(stay: Optional[Any], duration_s: Optional[Any] = None) -> Tuple[str, float]:
    """Resolve `(stay_label, duration_seconds)` where `keep` maps to `math.inf`."""
    if stay is not None and str(stay).strip():
        raw = str(stay).strip().lower()
        if raw in STAY_ALIASES:
            canon = STAY_ALIASES[raw]
            return canon, STAY_PRESETS_S[canon]
        # Allow numeric string in stay
        try:
            num = float(raw)
            if math.isfinite(num) and num > 0:
                clamped = max(MIN_STAY_DURATION_S, min(MAX_STAY_DURATION_S, num))
                return "custom", clamped
        except ValueError:
            pass
    if duration_s is not None:
        if isinstance(duration_s, str) and duration_s.strip().lower() in STAY_ALIASES:
            canon = STAY_ALIASES[duration_s.strip().lower()]
            return canon, STAY_PRESETS_S[canon]
        try:
            num = float(duration_s)
            if math.isinf(num) and num > 0:
                return "keep", math.inf
            if math.isfinite(num) and num > 0:
                clamped = max(MIN_STAY_DURATION_S, min(MAX_STAY_DURATION_S, num))
                return "custom", clamped
        except (TypeError, ValueError):
            pass
    return DEFAULT_STAY, STAY_PRESETS_S[DEFAULT_STAY]


def normalize_text_size(size: Optional[Any]) -> Tuple[str, int]:
    """Normalize text size preset (`small` | `normal` | `large` | `huge`) to `(name, px)`."""
    raw = str(size or "normal").strip().lower()
    canon = TEXT_SIZE_ALIASES.get(raw, "normal")
    return canon, TEXT_SIZE_MAP[canon]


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


def _validate_pixel(val: Any, name: str) -> int:
    if isinstance(val, bool) or val is None:
        raise ValueError(f"像素坐标 {name} 必须为有限数字。")
    try:
        num = float(val)
    except (TypeError, ValueError):
        raise ValueError(f"像素坐标 {name} 必须为有限数字。") from None
    if not math.isfinite(num):
        raise ValueError(f"像素坐标 {name} 必须为有限数字。")
    return int(round(num))


def map_norm_to_pixel(x_norm: float, y_norm: float, bbox: Tuple[int, int, int, int]) -> Tuple[int, int]:
    """Map 0..1000 normalized `(x_norm, y_norm)` into physical pixels inside `bbox`."""
    left, top, right, bottom = bbox
    w = max(1, right - left)
    h = max(1, bottom - top)
    px = left + int(round((x_norm / 1000.0) * w))
    py = top + int(round((y_norm / 1000.0) * h))
    px = max(left, min(right - 1, px))
    py = max(top, min(bottom - 1, py))
    return (px, py)


def _ease_out_cubic(t: float) -> float:
    c = max(0.0, min(1.0, float(t)))
    return 1.0 - ((1.0 - c) ** 3)


def _catmull_rom_spline(
    pts: Sequence[Tuple[float, float]],
    *,
    samples_per_segment: int = 12,
) -> List[Tuple[float, float]]:
    """Interpolate a smooth Catmull-Rom curve passing through every control point."""
    n = len(pts)
    if n <= 1:
        return list(pts)
    if n == 2:
        p0, p1 = pts[0], pts[1]
        out: List[Tuple[float, float]] = []
        steps = max(4, samples_per_segment)
        for i in range(steps + 1):
            t = i / float(steps)
            out.append((p0[0] + (p1[0] - p0[0]) * t, p0[1] + (p1[1] - p0[1]) * t))
        return out

    out = []
    segs = max(4, samples_per_segment)
    for i in range(n - 1):
        p0 = pts[i - 1] if i > 0 else pts[0]
        p1 = pts[i]
        p2 = pts[i + 1]
        p3 = pts[i + 2] if (i + 2) < n else pts[-1]
        for s in range(segs):
            t = s / float(segs)
            t2 = t * t
            t3 = t2 * t
            x = 0.5 * (
                (2.0 * p1[0])
                + (-p0[0] + p2[0]) * t
                + (2.0 * p0[0] - 5.0 * p1[0] + 4.0 * p2[0] - p3[0]) * t2
                + (-p0[0] + 3.0 * p1[0] - 3.0 * p2[0] + p3[0]) * t3
            )
            y = 0.5 * (
                (2.0 * p1[1])
                + (-p0[1] + p2[1]) * t
                + (2.0 * p0[1] - 5.0 * p1[1] + 4.0 * p2[1] - p3[1]) * t2
                + (-p0[1] + 3.0 * p1[1] - 3.0 * p2[1] + p3[1]) * t3
            )
            out.append((x, y))
    out.append(pts[-1])
    return out


def _slice_polyline_by_progress(
    pts: Sequence[Tuple[float, float]],
    progress: float,
) -> List[Tuple[float, float]]:
    """Return the prefix of polyline `pts` corresponding to arc-length fraction `progress` in `[0, 1]`."""
    if not pts:
        return []
    p = max(0.0, min(1.0, float(progress)))
    if len(pts) == 1 or p <= 0.0:
        return [pts[0]]
    if p >= 1.0:
        return list(pts)

    cum: List[float] = [0.0]
    total = 0.0
    for i in range(1, len(pts)):
        dx = pts[i][0] - pts[i - 1][0]
        dy = pts[i][1] - pts[i - 1][1]
        total += math.hypot(dx, dy)
        cum.append(total)
    if total <= 1e-6:
        return [pts[0], pts[-1]]

    target_len = total * p
    out: List[Tuple[float, float]] = [pts[0]]
    for i in range(1, len(pts)):
        if cum[i] <= target_len:
            out.append(pts[i])
        else:
            seg_len = max(1e-6, cum[i] - cum[i - 1])
            frac = max(0.0, min(1.0, (target_len - cum[i - 1]) / seg_len))
            ix = pts[i - 1][0] + (pts[i][0] - pts[i - 1][0]) * frac
            iy = pts[i - 1][1] + (pts[i][1] - pts[i - 1][1]) * frac
            out.append((ix, iy))
            break
    return out


def _sample_organic_circle(
    cx: float,
    cy: float,
    rx: float,
    ry: float,
    *,
    seed_phase: float = 0.35,
    steps: int = 72,
) -> List[Tuple[float, float]]:
    """Sample a smooth hand-drawn-feel circle/ellipse with subtle organic pen wobble & tiny overshoot."""
    eff_rx = max(6.0, float(rx))
    eff_ry = max(6.0, float(ry))
    pts: List[Tuple[float, float]] = []
    # Start near top-left (-110 deg) and sweep ~372 deg for natural hand-drawn closure
    start_rad = math.radians(-110.0)
    sweep_rad = math.radians(372.0)
    for i in range(steps + 1):
        u = i / float(steps)
        ang = start_rad + sweep_rad * u
        wobble = 1.0 + 0.016 * math.sin(3.0 * ang + seed_phase) + 0.010 * math.cos(5.0 * ang - seed_phase)
        pts.append((cx + math.cos(ang) * eff_rx * wobble, cy + math.sin(ang) * eff_ry * wobble))
    return pts


def _sample_rounded_box_perimeter(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    radius: float = 12.0,
) -> List[Tuple[float, float]]:
    """Sample a rounded rectangle clockwise from top-left for progressive 4-edge stroke animation."""
    bx1, bx2 = sorted((float(x1), float(x2)))
    by1, by2 = sorted((float(y1), float(y2)))
    w = max(12.0, bx2 - bx1)
    h = max(12.0, by2 - by1)
    r = max(2.0, min(float(radius), w * 0.35, h * 0.35))
    pts: List[Tuple[float, float]] = []

    def _add_line(ax: float, ay: float, bx: float, by: float, segs: int = 12) -> None:
        for i in range(segs):
            t = i / float(segs)
            pts.append((ax + (bx - ax) * t, ay + (by - ay) * t))

    def _add_arc(acx: float, acy: float, start_deg: float, end_deg: float, segs: int = 6) -> None:
        for i in range(segs):
            t = i / float(segs)
            ang = math.radians(start_deg + (end_deg - start_deg) * t)
            pts.append((acx + math.cos(ang) * r, acy + math.sin(ang) * r))

    # Top edge -> TR arc -> Right edge -> BR arc -> Bottom edge -> BL arc -> Left edge -> TL arc
    _add_line(bx1 + r, by1, bx2 - r, by1)
    _add_arc(bx2 - r, by1 + r, -90.0, 0.0)
    _add_line(bx2, by1 + r, bx2, by2 - r)
    _add_arc(bx2 - r, by2 - r, 0.0, 90.0)
    _add_line(bx2 - r, by2, bx1 + r, by2)
    _add_arc(bx1 + r, by2 - r, 90.0, 180.0)
    _add_line(bx1, by2 - r, bx1, by1 + r)
    _add_arc(bx1 + r, by1 + r, 180.0, 270.0)
    pts.append((bx1 + r, by1))
    return pts


# ── Annotation Item Data Model ───────────────────────────────────────────────


@dataclass
class SayHandAnnotation:
    ann_id: str
    kind: str  # circle | box | arrow | path | text
    rgb: Tuple[int, int, int]
    color_name: str
    color_hex: str
    stay: str  # short | long | keep | custom
    duration_s: float  # math.inf when stay == "keep"
    created_at: float
    expires_at: float  # math.inf when stay == "keep"
    scope: str = "window"
    text: str = ""
    size: str = "normal"
    size_px: int = 24
    plate_rgb: Tuple[int, int, int] = DEFAULT_DARK_PLATE_RGB
    text_rgb: Tuple[int, int, int] = LIGHT_TEXT_RGB
    border_rgb: Tuple[int, int, int] = (139, 92, 246)
    plate_mode: str = "solid"  # solid | none
    max_line_width_px: int = 0
    x1_px: int = 0
    y1_px: int = 0
    x2_px: int = 0
    y2_px: int = 0
    cx_px: int = 0
    cy_px: int = 0
    rx_px: int = 0
    ry_px: int = 0
    points_px: List[Tuple[int, int]] = field(default_factory=list)
    stroke_width: int = 5
    anim_duration_s: float = DEFAULT_STROKE_ANIM_S
    fade_out_s: float = DEFAULT_FADE_OUT_S
    bound_hwnd: int = 0
    bound_title: str = ""
    bound_process: str = ""
    is_browser: bool = False
    bound_scroll_seq: Optional[int] = None

    def stroke_progress(self, now: Optional[float] = None) -> float:
        cur = time.monotonic() if now is None else float(now)
        if self.anim_duration_s <= 1e-4:
            return 1.0
        raw = (cur - self.created_at) / self.anim_duration_s
        return _ease_out_cubic(raw)

    def opacity(self, now: Optional[float] = None) -> float:
        cur = time.monotonic() if now is None else float(now)
        if math.isinf(self.expires_at):
            return 1.0
        rem = self.expires_at - cur
        if rem <= 0.0:
            return 0.0
        if self.fade_out_s > 0.0 and rem < self.fade_out_s:
            return max(0.0, min(1.0, rem / self.fade_out_s))
        return 1.0

    def is_expired(self, now: Optional[float] = None) -> bool:
        if math.isinf(self.expires_at):
            return False
        cur = time.monotonic() if now is None else float(now)
        return cur >= self.expires_at

    def needs_animation_frame(self, now: Optional[float] = None) -> bool:
        cur = time.monotonic() if now is None else float(now)
        if (cur - self.created_at) < self.anim_duration_s + 0.04:
            return True
        if not math.isinf(self.expires_at):
            rem = self.expires_at - cur
            if 0.0 < rem <= self.fade_out_s + 0.04:
                return True
        return False

    def to_dict(self, now: Optional[float] = None) -> Dict[str, Any]:
        cur = time.monotonic() if now is None else float(now)
        keep = math.isinf(self.expires_at)
        return {
            "id": self.ann_id,
            "kind": self.kind,
            "action": f"annotate_{self.kind}",
            "color": self.color_hex,
            "color_name": self.color_name,
            "stay": self.stay,
            "keep": keep,
            "duration_s": None if keep else round(self.duration_s, 2),
            "remaining_s": None if keep else round(max(0.0, self.expires_at - cur), 2),
            "progress": round(self.stroke_progress(cur), 3),
            "opacity": round(self.opacity(cur), 3),
            "scope": self.scope,
            "text": self.text,
            "size": self.size,
            "plate": self.plate_mode,
            "plate_mode": self.plate_mode,
            "plate_rgb": list(self.plate_rgb),
            "text_rgb": list(self.text_rgb),
            "x1_px": self.x1_px,
            "y1_px": self.y1_px,
            "x2_px": self.x2_px,
            "y2_px": self.y2_px,
            "cx_px": self.cx_px,
            "cy_px": self.cy_px,
            "rx_px": self.rx_px,
            "ry_px": self.ry_px,
            "points_px": [list(pt) for pt in self.points_px],
            "bound_hwnd": self.bound_hwnd,
            "bound_title": self.bound_title,
            "is_browser": bool(self.is_browser),
        }


# ── Pillow Progressive-Stroke RGBA & Premultiplied BGRA Renderers ────────────


_FONT_CHAIN_CACHE: Dict[int, List[Any]] = {}
_FONT_NOTDEF_CACHE: Dict[int, bytes] = {}
_FONT_GLYPH_CACHE: Dict[Tuple[int, str], bool] = {}


def _load_annotate_font_chain(size_px: int = 24) -> List[Any]:
    """Load cached primary CJK font + math/symbol fallback fonts (Cambria Math / Segoe UI Symbol)."""
    if ImageFont is None:
        return []
    eff_sz = max(12, min(96, int(size_px)))
    cached = _FONT_CHAIN_CACHE.get(eff_sz)
    if cached is not None:
        return cached

    fonts_dir = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts")
    # Primary CJK + Latin UI font first, followed by Windows math/symbol fallback fonts
    primary_candidates: List[Tuple[str, int]] = [
        (os.path.join(fonts_dir, "msyhbd.ttc"), 0),
        (os.path.join(fonts_dir, "msyh.ttc"), 0),
        (os.path.join(fonts_dir, "simhei.ttf"), 0),
        (os.path.join(fonts_dir, "segoeui.ttf"), 0),
    ]
    math_fallback_candidates: List[Tuple[str, int]] = [
        (os.path.join(fonts_dir, "cambria.ttc"), 1),  # Cambria Math
        (os.path.join(fonts_dir, "seguisym.ttf"), 0),  # Segoe UI Symbol
        (os.path.join(fonts_dir, "cambria.ttc"), 0),  # Cambria Regular
        (os.path.join(fonts_dir, "msyh.ttc"), 0),
    ]

    chain: List[Any] = []
    seen_keys: set[Tuple[str, int]] = set()
    for path, idx in primary_candidates:
        if os.path.isfile(path):
            try:
                chain.append(ImageFont.truetype(path, eff_sz, index=idx))
                seen_keys.add((os.path.normcase(path), idx))
                break
            except Exception:
                continue

    for path, idx in math_fallback_candidates:
        key = (os.path.normcase(path), idx)
        if key in seen_keys or not os.path.isfile(path):
            continue
        try:
            chain.append(ImageFont.truetype(path, eff_sz, index=idx))
            seen_keys.add(key)
        except Exception:
            continue

    if not chain:
        try:
            chain.append(ImageFont.load_default())
        except Exception:
            pass

    _FONT_CHAIN_CACHE[eff_sz] = chain
    return chain


def _load_annotate_font(size_px: int = 24) -> Any:
    chain = _load_annotate_font_chain(size_px)
    return chain[0] if chain else None


def _font_has_glyph(font: Any, ch: str) -> bool:
    if not ch or ch.isspace():
        return True
    fid = id(font)
    key = (fid, ch)
    hit = _FONT_GLYPH_CACHE.get(key)
    if hit is not None:
        return hit
    try:
        notdef = _FONT_NOTDEF_CACHE.get(fid)
        if notdef is None:
            notdef = bytes(font.getmask("\ufffe"))
            _FONT_NOTDEF_CACHE[fid] = notdef
        glyph_bytes = bytes(font.getmask(ch))
        ok = bool(glyph_bytes) and (not notdef or glyph_bytes != notdef)
    except Exception:
        ok = True
    if len(_FONT_GLYPH_CACHE) > 4096:
        _FONT_GLYPH_CACHE.clear()
    _FONT_GLYPH_CACHE[key] = ok
    return ok


def _split_font_runs(line: str, fonts: Sequence[Any]) -> List[Tuple[str, Any]]:
    """Split a single line into `(text_run, font)` segments with automatic math-symbol font fallback."""
    if not line:
        return []
    if not fonts:
        return [(line, None)]
    if len(fonts) == 1:
        return [(line, fonts[0])]

    primary = fonts[0]
    runs: List[Tuple[str, Any]] = []
    cur_font = primary
    buf: List[str] = []

    for ch in line:
        chosen = primary
        if not ch.isspace() and not _font_has_glyph(primary, ch):
            for fb in fonts[1:]:
                if _font_has_glyph(fb, ch):
                    chosen = fb
                    break
        if buf and chosen is not cur_font:
            runs.append(("".join(buf), cur_font))
            buf = [ch]
            cur_font = chosen
        else:
            if not buf:
                cur_font = chosen
            buf.append(ch)
    if buf:
        runs.append(("".join(buf), cur_font))
    return runs


def _measure_run_width(draw: "ImageDraw.ImageDraw", run_text: str, font: Any, size_px: int) -> float:
    if not run_text:
        return 0.0
    try:
        return float(draw.textlength(run_text, font=font))
    except Exception:
        try:
            tb = draw.textbbox((0, 0), run_text, font=font)
            return float(max(0, tb[2] - tb[0]))
        except Exception:
            return float(len(run_text) * size_px * 0.68)


def _measure_line_runs(
    draw: "ImageDraw.ImageDraw",
    line: str,
    fonts: Sequence[Any],
    size_px: int,
) -> Tuple[int, int, List[Tuple[str, Any, float]]]:
    """Measure a single line across fallback font runs -> `(width_px, height_px, [(run, font, adv)])`."""
    if not line:
        return 0, max(12, int(round(size_px * 0.72))), []
    runs = _split_font_runs(line, fonts)
    total_w = 0.0
    max_h = max(16, int(round(size_px * 1.12)))
    measured: List[Tuple[str, Any, float]] = []
    for run_text, run_font in runs:
        adv = _measure_run_width(draw, run_text, run_font, size_px)
        try:
            tb = draw.textbbox((0, 0), run_text, font=run_font)
            rh = max(0, tb[3] - tb[1])
            if rh > max_h:
                max_h = rh
        except Exception:
            pass
        total_w += adv
        measured.append((run_text, run_font, adv))
    return max(1, int(math.ceil(total_w))), max_h, measured


def _wrap_multiline_text(
    draw: "ImageDraw.ImageDraw",
    text: str,
    fonts: Sequence[Any],
    size_px: int,
    max_width_px: int,
) -> List[str]:
    """Split on explicit `\\n` and gracefully wrap long lines to fit `max_width_px`."""
    eff_max_w = max(int(size_px * 4), int(max_width_px))
    out_lines: List[str] = []
    raw_paragraphs = str(text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")

    for para in raw_paragraphs:
        if not para.strip():
            if out_lines:
                out_lines.append("")
            continue
        rem = para.rstrip()
        while rem:
            w_full, _, _ = _measure_line_runs(draw, rem, fonts, size_px)
            if w_full <= eff_max_w or len(rem) <= 1:
                out_lines.append(rem)
                break
            # Binary search max prefix fitting within eff_max_w
            lo, hi = 1, len(rem)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                w_mid, _, _ = _measure_line_runs(draw, rem[:mid], fonts, size_px)
                if w_mid <= eff_max_w:
                    lo = mid
                else:
                    hi = mid - 1
            cut = max(1, lo)
            # Prefer a clean break on whitespace / CJK punctuation / math operator in the latter 60% of the line
            if cut < len(rem):
                min_break = max(1, int(cut * 0.45))
                best_break = -1
                for idx in range(cut, min_break, -1):
                    if rem[idx - 1] in _MATH_WRAP_BREAK_CHARS:
                        best_break = idx
                        break
                if best_break > 0:
                    cut = best_break
            chunk = rem[:cut].rstrip()
            out_lines.append(chunk if chunk else rem[:cut])
            rem = rem[cut:].lstrip()
    return out_lines or [str(text or "").strip()]


def _normalize_annotate_text_content(text: Any, *, max_chars: int = DEFAULT_TEXT_MAX_CHARS) -> str:
    """Normalize explicit `\\n` / literal `\\\\n` line breaks while preserving multiline layout."""
    raw = str(text or "")
    raw = raw.replace("\r\n", "\n").replace("\r", "\n").replace("\\n", "\n")
    lines = [ln.rstrip() for ln in raw.split("\n")]
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    return "\n".join(lines)[:max_chars]


def _draw_thick_polyline(
    draw: "ImageDraw.ImageDraw",
    pts: Sequence[Tuple[float, float]],
    *,
    fill: Tuple[int, int, int, int],
    width: int,
) -> None:
    if not pts:
        return
    w = max(1, int(width))
    r = max(1, w // 2)
    if len(pts) == 1:
        x, y = pts[0]
        draw.ellipse([x - r, y - r, x + r, y + r], fill=fill)
        return
    draw.line(list(pts), fill=fill, width=w, joint="curve")
    # Smooth round caps on start & end points
    sx, sy = pts[0]
    ex, ey = pts[-1]
    draw.ellipse([sx - r, sy - r, sx + r, sy + r], fill=fill)
    draw.ellipse([ex - r, ey - r, ex + r, ey + r], fill=fill)


def _rgba_image_to_premultiplied_bgra(img: "Image.Image") -> bytes:
    """Convert RGBA Pillow Image to top-down premultiplied 32-bit BGRA for Win32 UpdateLayeredWindow."""
    rgba = img.convert("RGBA")
    try:
        import numpy as np

        arr = np.asarray(rgba, dtype=np.uint16)
        alpha = arr[:, :, 3:4]
        out = np.empty_like(arr, dtype=np.uint8)
        out[:, :, 0] = ((arr[:, :, 2] * alpha + 127) // 255).astype(np.uint8)
        out[:, :, 1] = ((arr[:, :, 1] * alpha + 127) // 255).astype(np.uint8)
        out[:, :, 2] = ((arr[:, :, 0] * alpha + 127) // 255).astype(np.uint8)
        out[:, :, 3] = arr[:, :, 3].astype(np.uint8)
        return out.tobytes()
    except Exception:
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


def render_sayhand_annotations_rgba(
    annotations: Sequence[SayHandAnnotation],
    screen_rect: Tuple[int, int, int, int],
    *,
    now: Optional[float] = None,
    progress_override: Optional[float] = None,
) -> Optional["Image.Image"]:
    """Render all active SayHand progressive-stroke annotations into a transparent RGBA Pillow Image."""
    if Image is None or ImageDraw is None:
        return None
    vx, vy, vr, vb = screen_rect
    vw = max(16, int(vr - vx))
    vh = max(16, int(vb - vy))
    img = Image.new("RGBA", (vw, vh), (0, 0, 0, 0))
    if not annotations:
        return img

    draw = ImageDraw.Draw(img, "RGBA")
    cur = time.monotonic() if now is None else float(now)
    font_chain_cache: Dict[int, List[Any]] = {}

    def _get_fonts(sz: int) -> List[Any]:
        if sz not in font_chain_cache:
            font_chain_cache[sz] = _load_annotate_font_chain(sz)
        return font_chain_cache[sz]

    def _scale_alpha(base_a: int, op: float) -> int:
        return max(0, min(255, int(round(base_a * op))))

    def _draw_text_runs_line(
        x_start: float,
        y_top: float,
        line_text: str,
        fonts: Sequence[Any],
        *,
        size_px: int,
        fill_rgba: Tuple[int, int, int, int],
        stroke_width: int = 0,
        stroke_rgba: Optional[Tuple[int, int, int, int]] = None,
        shadow_rgba: Optional[Tuple[int, int, int, int]] = None,
    ) -> None:
        if not line_text:
            return
        cur_x = float(x_start)
        runs = _split_font_runs(line_text, fonts)
        for run_text, run_font in runs:
            if shadow_rgba is not None and shadow_rgba[3] > 0:
                try:
                    draw.text(
                        (cur_x + 1.0, y_top + 1.0),
                        run_text,
                        fill=shadow_rgba,
                        font=run_font,
                    )
                except Exception:
                    pass
            try:
                if stroke_width > 0 and stroke_rgba is not None and stroke_rgba[3] > 0:
                    draw.text(
                        (cur_x, y_top),
                        run_text,
                        fill=fill_rgba,
                        font=run_font,
                        stroke_width=stroke_width,
                        stroke_fill=stroke_rgba,
                    )
                else:
                    draw.text((cur_x, y_top), run_text, fill=fill_rgba, font=run_font)
            except TypeError:
                draw.text((cur_x, y_top), run_text, fill=fill_rgba, font=run_font)
            cur_x += _measure_run_width(draw, run_text, run_font, size_px)

    def _draw_text_plate(
        anchor_x: int,
        anchor_y: int,
        text_full: str,
        *,
        size_px: int,
        plate_rgb: Tuple[int, int, int],
        text_rgb: Tuple[int, int, int],
        border_rgb: Tuple[int, int, int],
        progress: float,
        op: float,
        above: bool = False,
        center_anchor: bool = False,
        plate_mode: str = "solid",
        max_line_width_px: int = 0,
    ) -> None:
        clean = _normalize_annotate_text_content(text_full)
        if not clean or progress <= 0.005 or op <= 0.005:
            return
        fonts = _get_fonts(size_px)
        default_wrap_w = min(DEFAULT_TEXT_MAX_LINE_WIDTH_PX, max(160, int(vw * 0.44)))
        wrap_w = int(max_line_width_px) if int(max_line_width_px or 0) >= 80 else default_wrap_w
        lines = _wrap_multiline_text(draw, clean, fonts, size_px, wrap_w)
        line_gap = max(4, int(round(size_px * 0.28)))

        measured_lines: List[Tuple[str, int, int]] = []
        tw = 12
        th = 0
        for idx_l, ln in enumerate(lines):
            lw, lh, _ = _measure_line_runs(draw, ln, fonts, size_px)
            measured_lines.append((ln, lw, lh))
            tw = max(tw, lw)
            th += lh + (line_gap if idx_l > 0 else 0)
        th = max(th, max(16, int(round(size_px * 1.15))))

        # Progressive character-by-character reveal across lines
        total_chars = max(1, sum(len(ln) for ln, _, _ in measured_lines))
        vis_budget = max(1, min(total_chars, int(math.ceil(total_chars * progress))))
        tr, tg, tb_c = text_rgb
        br, bg, bb = border_rgb

        if str(plate_mode or "solid").strip().lower() == "none":
            # Plateless transparent pen ink (ideal for red/blue margin notes on digital exam sheets):
            # ZERO opaque background rectangle — only crisp colored ink + subtle 1px glyph halo.
            pad_x = 4
            pad_y = 3
            bw = tw + pad_x * 2
            bh = th + pad_y * 2
            if center_anchor and len(measured_lines) == 1:
                px = anchor_x - bw // 2
                py = anchor_y - bh // 2
            else:
                # Multiline margin notes anchor at (anchor_x, anchor_y) flowing right & downward
                px = anchor_x
                py = anchor_y - (measured_lines[0][2] // 2 if measured_lines else 0)
            px = max(4, min(max(4, vw - bw - 4), int(px)))
            py = max(4, min(max(4, vh - bh - 4), int(py)))

            ink_rgba = (tr, tg, tb_c, _scale_alpha(252, op))
            halo_rgba = (br, bg, bb, _scale_alpha(185, op))
            shadow_rgba = (br, bg, bb, _scale_alpha(90, op))
            cur_y = float(py + pad_y)
            rem_chars = vis_budget
            for ln, _lw, lh in measured_lines:
                if rem_chars <= 0:
                    break
                if ln:
                    vis_ln = ln[:rem_chars]
                    rem_chars -= len(vis_ln)
                    _draw_text_runs_line(
                        float(px + pad_x),
                        cur_y,
                        vis_ln,
                        fonts,
                        size_px=size_px,
                        fill_rgba=ink_rgba,
                        stroke_width=1,
                        stroke_rgba=halo_rgba,
                        shadow_rgba=shadow_rgba,
                    )
                cur_y += lh + line_gap
            return

        pad_x = max(10, int(size_px * 0.55))
        pad_y = max(6, int(size_px * 0.34))
        pw = tw + pad_x * 2
        ph = th + pad_y * 2

        if center_anchor:
            px = anchor_x - pw // 2
            py = anchor_y - ph // 2
        else:
            px = anchor_x
            if above:
                py = anchor_y - ph - 8
                if py < 4:
                    py = anchor_y + 8
            else:
                py = anchor_y - ph // 2
        px = max(4, min(max(4, vw - pw - 4), int(px)))
        py = max(4, min(max(4, vh - ph - 4), int(py)))

        radius = max(8, min(16, ph // 3))
        pr, pg, pb = plate_rgb

        # Soft outer shadow / halo for crisp separation from any desktop wallpaper or map
        draw.rounded_rectangle(
            [px - 2, py - 1, px + pw + 2, py + ph + 3],
            radius=radius + 2,
            fill=(0, 0, 0, _scale_alpha(78, op)),
        )
        draw.rounded_rectangle(
            [px, py, px + pw, py + ph],
            radius=radius,
            fill=(pr, pg, pb, _scale_alpha(232, op)),
            outline=(br, bg, bb, _scale_alpha(245, op)),
            width=2,
        )

        ink_rgba = (tr, tg, tb_c, _scale_alpha(255, op))
        cur_y = float(py + pad_y)
        rem_chars = vis_budget
        for ln, _lw, lh in measured_lines:
            if rem_chars <= 0:
                break
            if ln:
                vis_ln = ln[:rem_chars]
                rem_chars -= len(vis_ln)
                _draw_text_runs_line(
                    float(px + pad_x),
                    cur_y,
                    vis_ln,
                    fonts,
                    size_px=size_px,
                    fill_rgba=ink_rgba,
                )
            cur_y += lh + line_gap

    for ann in annotations:
        op = ann.opacity(cur)
        if op <= 0.005:
            continue
        prog = (
            max(0.0, min(1.0, float(progress_override)))
            if progress_override is not None
            else ann.stroke_progress(cur)
        )
        if prog <= 0.002:
            continue

        r, g, b = ann.rgb
        sw = max(3, int(ann.stroke_width))
        halo_col = (r, g, b, _scale_alpha(88, op))
        core_col = (r, g, b, _scale_alpha(248, op))
        graphic_label = sanitize_graphic_annotation_text(ann.text) if ann.kind != "text" else str(ann.text or "").strip()

        if ann.kind == "circle":
            lcx = float(ann.cx_px - vx)
            lcy = float(ann.cy_px - vy)
            rx = max(8.0, float(ann.rx_px))
            ry = max(8.0, float(ann.ry_px or ann.rx_px))
            seed = (sum(ord(c) for c in ann.ann_id) % 17) * 0.37
            full_pts = _sample_organic_circle(lcx, lcy, rx, ry, seed_phase=seed)
            vis_pts = _slice_polyline_by_progress(full_pts, prog)
            if prog > 0.35:
                fill_a = _scale_alpha(int(26 * min(1.0, (prog - 0.35) / 0.65)), op)
                draw.ellipse(
                    [lcx - rx, lcy - ry, lcx + rx, lcy + ry],
                    fill=(r, g, b, fill_a),
                )
            _draw_thick_polyline(draw, vis_pts, fill=halo_col, width=sw + 6)
            _draw_thick_polyline(draw, vis_pts, fill=core_col, width=sw)
            if graphic_label and prog > 0.25:
                _draw_text_plate(
                    int(lcx),
                    int(lcy - ry),
                    graphic_label,
                    size_px=18,
                    plate_rgb=ann.plate_rgb,
                    text_rgb=ann.text_rgb,
                    border_rgb=ann.rgb,
                    progress=min(1.0, (prog - 0.25) / 0.75),
                    op=op,
                    above=True,
                    center_anchor=False,
                )

        elif ann.kind == "box":
            lx1, lx2 = sorted((float(ann.x1_px - vx), float(ann.x2_px - vx)))
            ly1, ly2 = sorted((float(ann.y1_px - vy), float(ann.y2_px - vy)))
            if lx2 - lx1 < 16:
                mid = (lx1 + lx2) * 0.5
                lx1, lx2 = mid - 8.0, mid + 8.0
            if ly2 - ly1 < 16:
                mid = (ly1 + ly2) * 0.5
                ly1, ly2 = mid - 8.0, mid + 8.0
            if prog > 0.30:
                fill_a = _scale_alpha(int(30 * min(1.0, (prog - 0.30) / 0.70)), op)
                draw.rounded_rectangle(
                    [lx1, ly1, lx2, ly2],
                    radius=10,
                    fill=(r, g, b, fill_a),
                )
            perim = _sample_rounded_box_perimeter(lx1, ly1, lx2, ly2, radius=10.0)
            vis_pts = _slice_polyline_by_progress(perim, prog)
            _draw_thick_polyline(draw, vis_pts, fill=halo_col, width=sw + 6)
            _draw_thick_polyline(draw, vis_pts, fill=core_col, width=sw)
            if graphic_label and prog > 0.25:
                _draw_text_plate(
                    int(lx1),
                    int(ly1),
                    graphic_label,
                    size_px=18,
                    plate_rgb=ann.plate_rgb,
                    text_rgb=ann.text_rgb,
                    border_rgb=ann.rgb,
                    progress=min(1.0, (prog - 0.25) / 0.75),
                    op=op,
                    above=True,
                )

        elif ann.kind == "arrow":
            lx1 = float(ann.x1_px - vx)
            ly1 = float(ann.y1_px - vy)
            lx2 = float(ann.x2_px - vx)
            ly2 = float(ann.y2_px - vy)
            dx = lx2 - lx1
            dy = ly2 - ly1
            dist = math.hypot(dx, dy)
            if dist < 8.0:
                lx1, ly1 = lx2 + 76.0, ly2 - 76.0
                dx = lx2 - lx1
                dy = ly2 - ly1
                dist = math.hypot(dx, dy)
            ux, uy = dx / dist, dy / dist
            tip_x = lx1 + dx * prog
            tip_y = ly1 + dy * prog

            head_scale = max(0.0, min(1.0, (prog - 0.55) / 0.45)) if prog > 0.55 else 0.0
            head_len = min(24.0, max(12.0, dist * 0.24)) * max(0.35, head_scale)
            head_w = head_len * 0.58
            shaft_back = head_len * 0.68 if head_scale > 0.0 else 0.0
            shaft_ex = tip_x - ux * min(shaft_back, dist * prog * 0.5)
            shaft_ey = tip_y - uy * min(shaft_back, dist * prog * 0.5)

            _draw_thick_polyline(draw, [(lx1, ly1), (shaft_ex, shaft_ey)], fill=halo_col, width=sw + 6)
            _draw_thick_polyline(draw, [(lx1, ly1), (shaft_ex, shaft_ey)], fill=core_col, width=sw)

            if head_scale > 0.01:
                base_x = tip_x - ux * head_len
                base_y = tip_y - uy * head_len
                px_perp = -uy * head_w
                py_perp = ux * head_w
                tri = [
                    (tip_x, tip_y),
                    (base_x + px_perp, base_y + py_perp),
                    (base_x - px_perp, base_y - py_perp),
                ]
                draw.polygon(tri, fill=(r, g, b, _scale_alpha(252, op)))

            if graphic_label and prog > 0.2:
                _draw_text_plate(
                    int(lx1),
                    int(ly1),
                    graphic_label,
                    size_px=18,
                    plate_rgb=ann.plate_rgb,
                    text_rgb=ann.text_rgb,
                    border_rgb=ann.rgb,
                    progress=min(1.0, (prog - 0.2) / 0.8),
                    op=op,
                    above=True,
                )

        elif ann.kind == "path":
            if len(ann.points_px) < 2:
                continue
            local_ctrl = [(float(px - vx), float(py - vy)) for px, py in ann.points_px]
            smooth_pts = _catmull_rom_spline(local_ctrl, samples_per_segment=12)
            vis_pts = _slice_polyline_by_progress(smooth_pts, prog)
            if len(vis_pts) >= 2:
                _draw_thick_polyline(draw, vis_pts, fill=halo_col, width=sw + 8)
                _draw_thick_polyline(draw, vis_pts, fill=core_col, width=sw)
                # Subtle inner bright center highlight for map/route brush clarity
                inner_col = (
                    min(255, r + 48),
                    min(255, g + 48),
                    min(255, b + 48),
                    _scale_alpha(175, op),
                )
                _draw_thick_polyline(draw, vis_pts, fill=inner_col, width=max(2, sw - 3))
            # Start dot & moving brush tip dot
            sx, sy = vis_pts[0]
            ex, ey = vis_pts[-1]
            pin_r = max(5, sw)
            draw.ellipse(
                [sx - pin_r, sy - pin_r, sx + pin_r, sy + pin_r],
                fill=(r, g, b, _scale_alpha(255, op)),
                outline=(255, 255, 255, _scale_alpha(240, op)),
                width=2,
            )
            draw.ellipse(
                [ex - pin_r, ey - pin_r, ex + pin_r, ey + pin_r],
                fill=(255, 255, 255, _scale_alpha(245, op)),
                outline=(r, g, b, _scale_alpha(255, op)),
                width=3,
            )
            if graphic_label and prog > 0.25:
                mid_pt = vis_pts[len(vis_pts) // 2]
                _draw_text_plate(
                    int(mid_pt[0]),
                    int(mid_pt[1]),
                    graphic_label,
                    size_px=19,
                    plate_rgb=ann.plate_rgb,
                    text_rgb=ann.text_rgb,
                    border_rgb=ann.rgb,
                    progress=min(1.0, (prog - 0.25) / 0.75),
                    op=op,
                    above=True,
                )

        elif ann.kind == "text":
            lx = int(ann.x1_px - vx)
            ly = int(ann.y1_px - vy)
            _draw_text_plate(
                lx,
                ly,
                ann.text,
                size_px=ann.size_px,
                plate_rgb=ann.plate_rgb,
                text_rgb=ann.text_rgb,
                border_rgb=ann.border_rgb,
                progress=prog,
                op=op,
                above=False,
                center_anchor=(ann.plate_mode != "none"),
                plate_mode=ann.plate_mode,
                max_line_width_px=ann.max_line_width_px,
            )

    return img


def render_sayhand_annotations_bgra(
    annotations: Sequence[SayHandAnnotation],
    screen_rect: Tuple[int, int, int, int],
    *,
    now: Optional[float] = None,
    progress_override: Optional[float] = None,
) -> bytes:
    """Render SayHand annotations directly into premultiplied 32-bit BGRA bytes."""
    vx, vy, vr, vb = screen_rect
    vw = max(16, int(vr - vx))
    vh = max(16, int(vb - vy))
    img = render_sayhand_annotations_rgba(
        annotations,
        screen_rect,
        now=now,
        progress_override=progress_override,
    )
    if img is None:
        return bytes(vw * vh * 4)
    return _rgba_image_to_premultiplied_bgra(img)


# ── Canvas Backend Protocol & In-Memory Mock / Null Backends ─────────────────


class AnnotateCanvasBackend(Protocol):
    instant_animation: bool

    def render(
        self,
        annotations: Sequence[SayHandAnnotation],
        screen_rect: Tuple[int, int, int, int],
        *,
        now: Optional[float] = None,
    ) -> Dict[str, Any]: ...

    def clear(self) -> Dict[str, Any]: ...

    def close(self) -> None: ...


class MockAnnotateCanvasBackend:
    """Pure in-memory annotation canvas backend for headless/offline tests (ZERO Win32 windows)."""

    instant_animation: bool = True

    def __init__(self, *, render_pixels: bool = False) -> None:
        self.lock = threading.Lock()
        self.render_pixels = bool(render_pixels)
        self.render_calls: int = 0
        self.clear_calls: int = 0
        self.closed: bool = False
        self.visible: bool = False
        self.ex_style: int = ANNOTATE_REQUIRED_EX_STYLE
        self.display_affinity: int = WDA_EXCLUDEFROMCAPTURE
        self.last_screen_rect: Tuple[int, int, int, int] = (0, 0, 1920, 1080)
        self.active_annotations: List[SayHandAnnotation] = []
        self.last_rgba_image: Optional["Image.Image"] = None

    def render(
        self,
        annotations: Sequence[SayHandAnnotation],
        screen_rect: Tuple[int, int, int, int],
        *,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        items = list(annotations)
        img = None
        if self.render_pixels and items:
            img = render_sayhand_annotations_rgba(items, screen_rect, now=now)
        with self.lock:
            self.render_calls += 1
            self.active_annotations = items
            self.last_screen_rect = screen_rect
            self.visible = bool(items)
            self.last_rgba_image = img
        return {
            "ok": True,
            "backend": "mock_sayhand",
            "visible": bool(items),
            "active_count": len(items),
            "ex_style": self.ex_style,
            "display_affinity": self.display_affinity,
            "exclude_from_capture": True,
            "click_through": True,
            "no_activate": True,
        }

    def clear(self) -> Dict[str, Any]:
        with self.lock:
            self.clear_calls += 1
            self.active_annotations = []
            self.visible = False
            self.last_rgba_image = None
        return {
            "ok": True,
            "backend": "mock_sayhand",
            "visible": False,
            "cleared": True,
            "exclude_from_capture": True,
        }

    def close(self) -> None:
        with self.lock:
            self.closed = True
            self.visible = False
            self.active_annotations = []
            self.last_rgba_image = None


class NullBlockedAnnotateCanvasBackend(MockAnnotateCanvasBackend):
    """Fail-closed pure-memory canvas for headless/D1-guarded runs (NEVER calls CreateWindowExW)."""

    def render(
        self,
        annotations: Sequence[SayHandAnnotation],
        screen_rect: Tuple[int, int, int, int],
        *,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        res = super().render(annotations, screen_rect, now=now)
        res["backend"] = "isolated_null_sayhand"
        return res

    def clear(self) -> Dict[str, Any]:
        res = super().clear()
        res["backend"] = "isolated_null_sayhand"
        return res


# ── Pure-ctypes Win32 Full-Screen Transparent Click-Through Canvas ───────────


if os.name == "nt":
    _ann_user32 = ctypes.WinDLL("user32", use_last_error=True)
    _user32 = _ann_user32  # Also patchable by D1 offline guard (`sa._user32 = None`)
    _ann_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _ann_gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

    _LRESULT = ctypes.c_ssize_t
    _WPARAM = ctypes.c_size_t
    _LPARAM = ctypes.c_ssize_t
    _ANN_WNDPROC = ctypes.WINFUNCTYPE(_LRESULT, wintypes.HWND, wintypes.UINT, _WPARAM, _LPARAM)
    _ANN_HOOKPROC = ctypes.WINFUNCTYPE(_LRESULT, ctypes.c_int, _WPARAM, _LPARAM)

    _WM_DESTROY = 0x0002
    _WM_MOUSEACTIVATE = 0x0021
    _WM_NCHITTEST = 0x0084
    _WM_MOUSEWHEEL = 0x020A
    _WM_MOUSEHWHEEL = 0x020E
    _WM_APP_RENDER = 0x8000 + 231
    _WM_APP_CLEAR = 0x8000 + 232
    _WM_APP_CLOSE = 0x8000 + 233
    _WM_APP_USER_SCROLL = 0x8000 + 234
    _WH_MOUSE_LL = 14
    _VK_PRIOR = 0x21  # PageUp
    _VK_NEXT = 0x22  # PageDown
    _MA_NOACTIVATE = 3
    _HTTRANSPARENT = -1
    _SW_HIDE = 0
    _HWND_TOPMOST = ctypes.c_void_p(-1)
    _SWP_NOACTIVATE = 0x0010
    _SWP_SHOWWINDOW = 0x0040
    _ULW_ALPHA = 0x00000002
    _AC_SRC_OVER = 0x00
    _AC_SRC_ALPHA = 0x01
    _BI_RGB = 0
    _DIB_RGB_COLORS = 0

    class _ANN_WNDCLASSEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.UINT),
            ("style", wintypes.UINT),
            ("lpfnWndProc", _ANN_WNDPROC),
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

    class _ANN_POINT(ctypes.Structure):
        _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]

    class _ANN_SIZE(ctypes.Structure):
        _fields_ = [("cx", wintypes.LONG), ("cy", wintypes.LONG)]

    class _ANN_BLENDFUNCTION(ctypes.Structure):
        _fields_ = [
            ("BlendOp", ctypes.c_ubyte),
            ("BlendFlags", ctypes.c_ubyte),
            ("SourceConstantAlpha", ctypes.c_ubyte),
            ("AlphaFormat", ctypes.c_ubyte),
        ]

    class _ANN_BITMAPINFOHEADER(ctypes.Structure):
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

    class _ANN_BITMAPINFO(ctypes.Structure):
        _fields_ = [
            ("bmiHeader", _ANN_BITMAPINFOHEADER),
            ("bmiColors", wintypes.DWORD * 3),
        ]

    class _ANN_MSG(ctypes.Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND),
            ("message", wintypes.UINT),
            ("wParam", _WPARAM),
            ("lParam", _LPARAM),
            ("time", wintypes.DWORD),
            ("pt", _ANN_POINT),
        ]

    _ann_kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    _ann_kernel32.GetModuleHandleW.restype = wintypes.HMODULE
    _ann_user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, _WPARAM, _LPARAM]
    _ann_user32.DefWindowProcW.restype = _LRESULT
    _ann_user32.RegisterClassExW.argtypes = [ctypes.POINTER(_ANN_WNDCLASSEXW)]
    _ann_user32.RegisterClassExW.restype = wintypes.ATOM
    _ann_user32.CreateWindowExW.argtypes = [
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, ctypes.c_void_p,
    ]
    _ann_user32.CreateWindowExW.restype = wintypes.HWND
    _ann_user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    _ann_user32.ShowWindow.restype = wintypes.BOOL
    _ann_user32.SetWindowPos.argtypes = [
        wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
        ctypes.c_int, ctypes.c_int, wintypes.UINT,
    ]
    _ann_user32.SetWindowPos.restype = wintypes.BOOL
    _ann_user32.DestroyWindow.argtypes = [wintypes.HWND]
    _ann_user32.DestroyWindow.restype = wintypes.BOOL
    _ann_user32.IsWindow.argtypes = [wintypes.HWND]
    _ann_user32.IsWindow.restype = wintypes.BOOL
    _ann_user32.IsWindowVisible.argtypes = [wintypes.HWND]
    _ann_user32.IsWindowVisible.restype = wintypes.BOOL
    _ann_user32.IsIconic.argtypes = [wintypes.HWND]
    _ann_user32.IsIconic.restype = wintypes.BOOL
    _ann_user32.GetForegroundWindow.argtypes = []
    _ann_user32.GetForegroundWindow.restype = wintypes.HWND
    _ann_user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    _ann_user32.GetWindowTextLengthW.restype = ctypes.c_int
    _ann_user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    _ann_user32.GetWindowTextW.restype = ctypes.c_int
    _ann_user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    _ann_user32.GetClassNameW.restype = ctypes.c_int
    _ann_user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    _ann_user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    try:
        _ann_kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        _ann_kernel32.OpenProcess.restype = wintypes.HANDLE
        _ann_kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        _ann_kernel32.CloseHandle.restype = wintypes.BOOL
        _ann_kernel32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        ]
        _ann_kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    except Exception:
        pass
    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    _ann_user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, _WPARAM, _LPARAM]
    _ann_user32.PostMessageW.restype = wintypes.BOOL
    _ann_user32.GetMessageW.argtypes = [ctypes.POINTER(_ANN_MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
    _ann_user32.GetMessageW.restype = wintypes.BOOL
    _ann_user32.TranslateMessage.argtypes = [ctypes.POINTER(_ANN_MSG)]
    _ann_user32.TranslateMessage.restype = wintypes.BOOL
    _ann_user32.DispatchMessageW.argtypes = [ctypes.POINTER(_ANN_MSG)]
    _ann_user32.DispatchMessageW.restype = _LRESULT
    _ann_user32.PostQuitMessage.argtypes = [ctypes.c_int]
    _ann_user32.PostQuitMessage.restype = None
    _ann_user32.GetDC.argtypes = [wintypes.HWND]
    _ann_user32.GetDC.restype = wintypes.HDC
    _ann_user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    _ann_user32.ReleaseDC.restype = ctypes.c_int
    _ann_user32.UpdateLayeredWindow.argtypes = [
        wintypes.HWND,
        wintypes.HDC,
        ctypes.POINTER(_ANN_POINT),
        ctypes.POINTER(_ANN_SIZE),
        wintypes.HDC,
        ctypes.POINTER(_ANN_POINT),
        wintypes.COLORREF,
        ctypes.POINTER(_ANN_BLENDFUNCTION),
        wintypes.DWORD,
    ]
    _ann_user32.UpdateLayeredWindow.restype = wintypes.BOOL
    try:
        _ann_user32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
        _ann_user32.SetWindowDisplayAffinity.restype = wintypes.BOOL
    except Exception:
        pass
    try:
        _ann_user32.SetWindowsHookExW.argtypes = [ctypes.c_int, _ANN_HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
        _ann_user32.SetWindowsHookExW.restype = wintypes.HANDLE
        _ann_user32.UnhookWindowsHookEx.argtypes = [wintypes.HANDLE]
        _ann_user32.UnhookWindowsHookEx.restype = wintypes.BOOL
        _ann_user32.CallNextHookEx.argtypes = [wintypes.HANDLE, ctypes.c_int, _WPARAM, _LPARAM]
        _ann_user32.CallNextHookEx.restype = _LRESULT
        _ann_user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
        _ann_user32.GetAsyncKeyState.restype = ctypes.c_short
    except Exception:
        pass

    _ann_gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
    _ann_gdi32.CreateCompatibleDC.restype = wintypes.HDC
    _ann_gdi32.DeleteDC.argtypes = [wintypes.HDC]
    _ann_gdi32.DeleteDC.restype = wintypes.BOOL
    _ann_gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    _ann_gdi32.SelectObject.restype = wintypes.HGDIOBJ
    _ann_gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    _ann_gdi32.DeleteObject.restype = wintypes.BOOL
    _ann_gdi32.CreateDIBSection.argtypes = [
        wintypes.HDC, ctypes.POINTER(_ANN_BITMAPINFO), wintypes.UINT,
        ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.DWORD,
    ]
    _ann_gdi32.CreateDIBSection.restype = wintypes.HBITMAP
else:
    _ann_user32 = None  # type: ignore[assignment]
    _user32 = None  # type: ignore[assignment]
    _ann_kernel32 = None  # type: ignore[assignment]
    _ann_gdi32 = None  # type: ignore[assignment]


def _win32_annotate_available() -> bool:
    """Return True strictly when Win32 layered canvas APIs are live and NOT blocked by D1 offline guard."""
    if os.name != "nt":
        return False
    if _ann_user32 is None or _user32 is None or _ann_gdi32 is None or _ann_kernel32 is None:
        return False
    if str(os.environ.get("PARASITE_HEADLESS_OVERLAY") or "").strip().lower() in ("1", "true", "yes", "on"):
        return False
    # Also respect D1 offline guard patched on screen_overlay._user32 if already imported
    import sys

    so_mod = sys.modules.get("screen_overlay")
    if so_mod is not None and getattr(so_mod, "_user32", object()) is None:
        return False
    return True


def _apply_exclude_from_capture(hwnd: int) -> bool:
    if not hwnd or not _win32_annotate_available():
        return False
    try:
        fn = getattr(_ann_user32, "SetWindowDisplayAffinity", None)
        if fn is None:
            return False
        return bool(fn(wintypes.HWND(hwnd), wintypes.DWORD(WDA_EXCLUDEFROMCAPTURE)))
    except Exception:
        return False


def _get_window_title_win32(hwnd: int) -> str:
    if not hwnd or not _win32_annotate_available():
        return ""
    try:
        length = int(_ann_user32.GetWindowTextLengthW(wintypes.HWND(hwnd)) or 0)
        if length <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(min(1024, length + 2))
        copied = int(_ann_user32.GetWindowTextW(wintypes.HWND(hwnd), buf, len(buf)) or 0)
        return str(buf.value[:copied]).strip()
    except Exception:
        return ""


def _get_window_class_win32(hwnd: int) -> str:
    if not hwnd or not _win32_annotate_available():
        return ""
    try:
        buf = ctypes.create_unicode_buffer(256)
        copied = int(_ann_user32.GetClassNameW(wintypes.HWND(hwnd), buf, len(buf)) or 0)
        return str(buf.value[:copied]).strip()
    except Exception:
        return ""


def _get_window_pid_win32(hwnd: int) -> int:
    if not hwnd or not _win32_annotate_available():
        return 0
    try:
        pid = wintypes.DWORD(0)
        _ann_user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
        return int(pid.value or 0)
    except Exception:
        return 0


def _get_window_process_name_win32(hwnd: int) -> str:
    if not hwnd or not _win32_annotate_available():
        return ""
    pid = _get_window_pid_win32(hwnd)
    if pid <= 0:
        return ""
    handle = None
    try:
        handle = _ann_kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return ""
        size = wintypes.DWORD(512)
        buf = ctypes.create_unicode_buffer(512)
        if _ann_kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return os.path.basename(str(buf.value[: size.value])).strip()
    except Exception:
        return ""
    finally:
        if handle:
            try:
                _ann_kernel32.CloseHandle(handle)
            except Exception:
                pass
    return ""


def probe_win32_window_context(
    bound_hwnd: Optional[int] = None,
    *,
    self_pid: Optional[int] = None,
    include_meta: bool = False,
) -> Optional[Dict[str, Any]]:
    """Probe live Win32 window state for binding or auto-clearing annotations (NEVER runs in headless/D1)."""
    if not _win32_annotate_available():
        return None
    eff_self_pid = int(self_pid) if self_pid is not None else os.getpid()
    try:
        fg_hwnd = int(_ann_user32.GetForegroundWindow() or 0)
    except Exception:
        fg_hwnd = 0

    if bound_hwnd is None or int(bound_hwnd or 0) <= 0:
        target_hwnd = fg_hwnd
        if target_hwnd > 0 and eff_self_pid and _get_window_pid_win32(target_hwnd) == eff_self_pid:
            target_hwnd = 0
        if target_hwnd <= 0:
            try:
                tw = select_target_business_window(enumerate_windows_z_order_win32(), self_pid=eff_self_pid)
                if isinstance(tw, dict) and int(tw.get("hwnd") or 0) > 0:
                    target_hwnd = int(tw["hwnd"])
            except Exception:
                target_hwnd = 0
        if target_hwnd <= 0:
            return None
        exists = bool(_ann_user32.IsWindow(wintypes.HWND(target_hwnd)))
        visible = bool(_ann_user32.IsWindowVisible(wintypes.HWND(target_hwnd))) if exists else False
        minimized = bool(_ann_user32.IsIconic(wintypes.HWND(target_hwnd))) if exists else False
        title = _get_window_title_win32(target_hwnd) if exists else ""
        cls_name = _get_window_class_win32(target_hwnd) if exists else ""
        proc_name = _get_window_process_name_win32(target_hwnd) if exists else ""
        return {
            "hwnd": target_hwnd,
            "fg_hwnd": fg_hwnd or target_hwnd,
            "exists": exists,
            "visible": visible,
            "minimized": minimized,
            "title": title,
            "process_name": proc_name,
            "class_name": cls_name,
            "is_browser": is_browser_window_context(
                title=title,
                process_name=proc_name,
                class_name=cls_name,
            ),
        }

    bh = int(bound_hwnd)
    try:
        exists = bool(_ann_user32.IsWindow(wintypes.HWND(bh)))
        visible = bool(_ann_user32.IsWindowVisible(wintypes.HWND(bh))) if exists else False
        minimized = bool(_ann_user32.IsIconic(wintypes.HWND(bh))) if exists else False
        title = _get_window_title_win32(bh) if exists else ""
    except Exception:
        return None
    out: Dict[str, Any] = {
        "hwnd": bh,
        "fg_hwnd": fg_hwnd,
        "exists": exists,
        "visible": visible,
        "minimized": minimized,
        "title": title,
    }
    if include_meta and exists:
        cls_name = _get_window_class_win32(bh)
        proc_name = _get_window_process_name_win32(bh)
        out["class_name"] = cls_name
        out["process_name"] = proc_name
        out["is_browser"] = is_browser_window_context(
            title=title,
            process_name=proc_name,
            class_name=cls_name,
        )
    return out


class Win32AnnotateCanvasBackend:
    """Lazy-initialized Win32 full-screen transparent click-through layered canvas (`WDA_EXCLUDEFROMCAPTURE`)."""

    instant_animation: bool = False

    def __init__(self, *, on_user_scroll: Optional[Callable[[int], None]] = None) -> None:
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._ready_evt = threading.Event()
        self._hwnd: int = 0
        self._wndproc_ref: Optional[Any] = None
        self._mouse_hook: Optional[Any] = None
        self._mouse_hook_ref: Optional[Any] = None
        self._on_user_scroll: Optional[Callable[[int], None]] = on_user_scroll
        self._pending_items: List[SayHandAnnotation] = []
        self._pending_rect: Tuple[int, int, int, int] = (0, 0, 1920, 1080)
        self._pending_now: Optional[float] = None
        self._closed: bool = False
        self._class_name = f"ParasiteSayHandAnnotateCanvas_{os.getpid()}_{uuid.uuid4().hex[:6]}"

    def set_on_user_scroll(self, callback: Optional[Callable[[int], None]]) -> None:
        with self._lock:
            self._on_user_scroll = callback

    def _install_scroll_hook_on_ui_thread(self, hwnd: int) -> None:
        if self._mouse_hook or not _win32_annotate_available():
            return
        set_hook = getattr(_ann_user32, "SetWindowsHookExW", None)
        call_next = getattr(_ann_user32, "CallNextHookEx", None)
        if not callable(set_hook) or not callable(call_next):
            return

        @_ANN_HOOKPROC
        def _ll_mouse_proc(n_code: int, wparam: int, lparam: int) -> int:
            if n_code >= 0 and wparam in (_WM_MOUSEWHEEL, _WM_MOUSEHWHEEL):
                try:
                    fg = int(_ann_user32.GetForegroundWindow() or 0)
                    if hwnd:
                        _ann_user32.PostMessageW(hwnd, _WM_APP_USER_SCROLL, fg, 0)
                except Exception:
                    pass
            return call_next(self._mouse_hook, n_code, wparam, lparam)

        try:
            hook = set_hook(_WH_MOUSE_LL, _ll_mouse_proc, None, 0)
            if hook:
                self._mouse_hook = hook
                self._mouse_hook_ref = _ll_mouse_proc
        except Exception:
            self._mouse_hook = None
            self._mouse_hook_ref = None

    def _uninstall_scroll_hook_on_ui_thread(self) -> None:
        hook = self._mouse_hook
        self._mouse_hook = None
        self._mouse_hook_ref = None
        if hook and _win32_annotate_available():
            unhook = getattr(_ann_user32, "UnhookWindowsHookEx", None)
            if callable(unhook):
                try:
                    unhook(hook)
                except Exception:
                    pass

    def _ensure_window(self) -> bool:
        if not _win32_annotate_available():
            return False
        with self._lock:
            if self._closed:
                return False
            if self._hwnd and _ann_user32.IsWindow(self._hwnd):
                return True
            if self._thread is None or not self._thread.is_alive():
                self._ready_evt.clear()
                self._thread = threading.Thread(
                    target=self._ui_loop,
                    name="parasite-sayhand-annotate-ui",
                    daemon=True,
                )
                self._thread.start()
        self._ready_evt.wait(timeout=2.5)
        with self._lock:
            return bool(self._hwnd and _ann_user32.IsWindow(self._hwnd))

    def _ui_loop(self) -> None:
        if not _win32_annotate_available():
            self._ready_evt.set()
            return
        ensure_dpi_awareness()
        hinst = _ann_kernel32.GetModuleHandleW(None)

        @_ANN_WNDPROC
        def _wndproc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
            if msg == _WM_MOUSEACTIVATE:
                return _MA_NOACTIVATE
            if msg == _WM_NCHITTEST:
                return _HTTRANSPARENT
            if msg == _WM_APP_RENDER:
                self._paint_on_ui_thread(hwnd)
                return 0
            if msg == _WM_APP_USER_SCROLL:
                with self._lock:
                    cb = self._on_user_scroll
                if callable(cb):
                    try:
                        cb(int(wparam or 0))
                    except Exception:
                        pass
                return 0
            if msg == _WM_APP_CLEAR:
                self._uninstall_scroll_hook_on_ui_thread()
                _ann_user32.ShowWindow(hwnd, _SW_HIDE)
                return 0
            if msg == _WM_APP_CLOSE:
                self._uninstall_scroll_hook_on_ui_thread()
                _ann_user32.DestroyWindow(hwnd)
                return 0
            if msg == _WM_DESTROY:
                self._uninstall_scroll_hook_on_ui_thread()
                _ann_user32.PostQuitMessage(0)
                return 0
            return _ann_user32.DefWindowProcW(hwnd, msg, wparam, lparam)

        self._wndproc_ref = _wndproc
        wc = _ANN_WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(_ANN_WNDCLASSEXW)
        wc.lpfnWndProc = _wndproc
        wc.hInstance = hinst
        wc.lpszClassName = self._class_name
        _ann_user32.RegisterClassExW(ctypes.byref(wc))

        hwnd = _ann_user32.CreateWindowExW(
            ANNOTATE_REQUIRED_EX_STYLE,
            self._class_name,
            "parasite-sayhand-annotate",
            WS_POPUP,
            0,
            0,
            16,
            16,
            None,
            None,
            hinst,
            None,
        )
        if hwnd:
            _apply_exclude_from_capture(int(hwnd))
        with self._lock:
            self._hwnd = int(hwnd or 0)
        self._ready_evt.set()
        if not hwnd:
            return

        msg_struct = _ANN_MSG()
        while _ann_user32.GetMessageW(ctypes.byref(msg_struct), None, 0, 0) > 0:
            _ann_user32.TranslateMessage(ctypes.byref(msg_struct))
            _ann_user32.DispatchMessageW(ctypes.byref(msg_struct))

        with self._lock:
            self._hwnd = 0

    def _paint_on_ui_thread(self, hwnd: int) -> None:
        with self._lock:
            items = list(self._pending_items)
            rect = self._pending_rect
            now_val = self._pending_now
        if not items:
            self._uninstall_scroll_hook_on_ui_thread()
            _ann_user32.ShowWindow(hwnd, _SW_HIDE)
            return
        if any(a.bound_hwnd > 0 for a in items):
            self._install_scroll_hook_on_ui_thread(hwnd)
        else:
            self._uninstall_scroll_hook_on_ui_thread()

        vx, vy, vr, vb = rect
        w = max(16, int(vr - vx))
        h = max(16, int(vb - vy))
        bgra = render_sayhand_annotations_bgra(items, rect, now=now_val)
        if len(bgra) != w * h * 4:
            return

        screen_dc = _ann_user32.GetDC(None)
        if not screen_dc:
            return
        mem_dc = _ann_gdi32.CreateCompatibleDC(screen_dc)
        if not mem_dc:
            _ann_user32.ReleaseDC(None, screen_dc)
            return

        bmi = _ANN_BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_ANN_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = w
        bmi.bmiHeader.biHeight = -h  # top-down DIB
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = _BI_RGB
        bmi.bmiHeader.biSizeImage = w * h * 4

        bits_ptr = ctypes.c_void_p()
        hbmp = _ann_gdi32.CreateDIBSection(
            mem_dc,
            ctypes.byref(bmi),
            _DIB_RGB_COLORS,
            ctypes.byref(bits_ptr),
            None,
            0,
        )
        if not hbmp or not bits_ptr.value:
            if hbmp:
                _ann_gdi32.DeleteObject(hbmp)
            _ann_gdi32.DeleteDC(mem_dc)
            _ann_user32.ReleaseDC(None, screen_dc)
            return

        old_obj = None
        try:
            ctypes.memmove(bits_ptr.value, bgra, len(bgra))
            old_obj = _ann_gdi32.SelectObject(mem_dc, hbmp)
            pt_dst = _ANN_POINT(vx, vy)
            size_dst = _ANN_SIZE(w, h)
            pt_src = _ANN_POINT(0, 0)
            blend = _ANN_BLENDFUNCTION(_AC_SRC_OVER, 0, 255, _AC_SRC_ALPHA)
            _apply_exclude_from_capture(int(hwnd))
            _ann_user32.SetWindowPos(
                hwnd,
                _HWND_TOPMOST,
                vx,
                vy,
                w,
                h,
                _SWP_NOACTIVATE | _SWP_SHOWWINDOW,
            )
            _ann_user32.UpdateLayeredWindow(
                hwnd,
                screen_dc,
                ctypes.byref(pt_dst),
                ctypes.byref(size_dst),
                mem_dc,
                ctypes.byref(pt_src),
                0,
                ctypes.byref(blend),
                _ULW_ALPHA,
            )
        finally:
            if old_obj:
                _ann_gdi32.SelectObject(mem_dc, old_obj)
            _ann_gdi32.DeleteObject(hbmp)
            _ann_gdi32.DeleteDC(mem_dc)
            _ann_user32.ReleaseDC(None, screen_dc)

    def render(
        self,
        annotations: Sequence[SayHandAnnotation],
        screen_rect: Tuple[int, int, int, int],
        *,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        if not self._ensure_window():
            return {
                "ok": False,
                "backend": "win32_sayhand",
                "error_code": "annotate_canvas_unavailable",
                "error": "无法创建透明标注画布窗口。",
            }
        with self._lock:
            self._pending_items = list(annotations)
            self._pending_rect = screen_rect
            self._pending_now = now
            hwnd = self._hwnd
        if hwnd:
            _ann_user32.PostMessageW(hwnd, _WM_APP_RENDER, 0, 0)
        return {
            "ok": True,
            "backend": "win32_sayhand",
            "visible": bool(annotations),
            "active_count": len(annotations),
            "ex_style": ANNOTATE_REQUIRED_EX_STYLE,
            "display_affinity": WDA_EXCLUDEFROMCAPTURE,
            "exclude_from_capture": True,
            "click_through": True,
            "no_activate": True,
        }

    def clear(self) -> Dict[str, Any]:
        with self._lock:
            self._pending_items = []
            hwnd = self._hwnd
        if hwnd and _win32_annotate_available() and _ann_user32.IsWindow(hwnd):
            _ann_user32.PostMessageW(hwnd, _WM_APP_CLEAR, 0, 0)
        return {
            "ok": True,
            "backend": "win32_sayhand",
            "visible": False,
            "cleared": True,
            "exclude_from_capture": True,
        }

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._pending_items = []
            hwnd = self._hwnd
            thr = self._thread
        if hwnd and _win32_annotate_available() and _ann_user32.IsWindow(hwnd):
            _ann_user32.PostMessageW(hwnd, _WM_APP_CLOSE, 0, 0)
        if thr is not None and thr.is_alive() and threading.current_thread() is not thr:
            thr.join(timeout=2.0)


# ── SayHand Screen Annotation Engine ─────────────────────────────────────────


class ScreenAnnotateEngine:
    """Thread-safe SayHand-style progressive-stroke screen brush & text annotation engine."""

    def __init__(
        self,
        *,
        backend: Optional[AnnotateCanvasBackend] = None,
        overlay_manager: Optional[Any] = None,
        get_last_capture_meta: Optional[Callable[[], Optional[Dict[str, Any]]]] = None,
        get_screen_rect: Optional[Callable[[], Optional[Tuple[int, int, int, int]]]] = None,
        get_top_business_window: Optional[Callable[[], Optional[Dict[str, Any]]]] = None,
        window_probe: Optional[Callable[..., Any]] = None,
        window_watch_interval_s: float = DEFAULT_WINDOW_WATCH_INTERVAL_S,
        enable_window_watch: Optional[bool] = None,
        on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
        self_pid: Optional[int] = None,
        enable_expiry_timer: bool = True,
        headless: Optional[bool] = None,
        enabled: bool = True,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self._enabled = bool(enabled)
        win32_ok = _win32_annotate_available()
        inferred_headless = (
            (not self._enabled)
            or (headless is True)
            or (not win32_ok)
            or (backend is not None and not isinstance(backend, Win32AnnotateCanvasBackend))
        )
        self._headless = bool(inferred_headless)

        if backend is not None:
            self._backend: AnnotateCanvasBackend = backend
        elif self._headless:
            self._backend = NullBlockedAnnotateCanvasBackend()
        else:
            self._backend = Win32AnnotateCanvasBackend()
        if isinstance(self._backend, Win32AnnotateCanvasBackend):
            self._backend.set_on_user_scroll(self._on_win32_user_scroll)

        self._overlay_manager = overlay_manager
        self._get_last_capture_meta = get_last_capture_meta
        self._get_screen_rect = get_screen_rect
        self._get_top_business_window = get_top_business_window
        self._window_probe = window_probe
        self._window_watch_interval_s = max(0.05, min(2.0, float(window_watch_interval_s or DEFAULT_WINDOW_WATCH_INTERVAL_S)))
        self._enable_window_watch = (
            bool(enable_window_watch)
            if enable_window_watch is not None
            else (not self._headless and isinstance(self._backend, Win32AnnotateCanvasBackend))
        )
        self._on_event = on_event
        self._self_pid = self_pid
        self._enable_expiry_timer = bool(enable_expiry_timer)
        self._clock = clock or time.monotonic

        self._lock = threading.RLock()
        self._items: List[SayHandAnnotation] = []
        self._expiry_timer: Optional[threading.Timer] = None
        self._anim_thread: Optional[threading.Thread] = None
        self._anim_stop_evt = threading.Event()
        self._audit_log: Deque[Dict[str, Any]] = deque(maxlen=MAX_SAYHAND_AUDIT_LOG)
        self._last_event: Optional[Dict[str, Any]] = None
        self._total_drawn: int = 0
        self._total_cleared: int = 0
        self._overlay_mode_owned: bool = False
        self._closed: bool = False

    @property
    def headless(self) -> bool:
        return self._headless

    def _now(self) -> float:
        return float(self._clock())

    def set_overlay_manager(self, overlay_manager: Optional[Any]) -> None:
        with self._lock:
            self._overlay_manager = overlay_manager

    def has_active_annotations(self, *, now: Optional[float] = None) -> bool:
        cur = self._now() if now is None else float(now)
        with self._lock:
            return any(not a.is_expired(cur) for a in self._items)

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

    def _sync_overlay_annotating_mode(self, active: bool) -> None:
        ov = self._overlay_manager
        if ov is None:
            return
        set_mode_fn = getattr(ov, "set_mode", None)
        if not callable(set_mode_fn):
            return
        if active:
            with self._lock:
                self._overlay_mode_owned = True
            try:
                set_mode_fn("annotating", "正在监控 · 标注中")
            except Exception:
                pass
        else:
            with self._lock:
                was_owned = self._overlay_mode_owned
                self._overlay_mode_owned = False
            if was_owned:
                try:
                    # Only fade back to idle if overlay is currently in annotating mode
                    cur_mode = ""
                    snap_fn = getattr(ov, "snapshot", None)
                    if callable(snap_fn):
                        cur_mode = str(((snap_fn() or {}).get("skydive") or {}).get("mode") or "")
                    if not cur_mode or cur_mode == "annotating":
                        set_mode_fn("idle")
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
        if isinstance(self._backend, Win32AnnotateCanvasBackend):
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
            if isinstance(self._backend, Win32AnnotateCanvasBackend):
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

    def _resolve_point(
        self,
        x: Any,
        y: Any,
        *,
        bbox: Tuple[int, int, int, int],
        coord_space: str,
        x_name: str = "x",
        y_name: str = "y",
    ) -> Tuple[int, int]:
        if coord_space in ("pixel", "px", "physical"):
            return (_validate_pixel(x, x_name), _validate_pixel(y, y_name))
        nx = _validate_norm(x, x_name)
        ny = _validate_norm(y, y_name)
        return map_norm_to_pixel(nx, ny, bbox)

    def _cancel_timer_locked(self) -> None:
        if self._expiry_timer is not None:
            try:
                self._expiry_timer.cancel()
            except Exception:
                pass
            self._expiry_timer = None

    def _schedule_next_expiry_locked(self) -> None:
        self._cancel_timer_locked()
        if not self._enable_expiry_timer or self._closed:
            return
        finite_exp = [a.expires_at for a in self._items if not math.isinf(a.expires_at)]
        if not finite_exp:
            return
        now = self._now()
        soonest = min(finite_exp)
        delay = max(0.02, soonest - now + 0.02)
        timer = threading.Timer(delay, self.prune_expired)
        timer.daemon = True
        timer.name = "parasite-sayhand-expiry"
        self._expiry_timer = timer
        timer.start()

    def _probe_window_state(self, bound_hwnd: Optional[int]) -> Optional[Dict[str, Any]]:
        """Query bound window state via injected `window_probe` or live Win32 (0 Win32 calls when headless/D1)."""
        if self._window_probe is not None:
            return _invoke_window_probe(self._window_probe, bound_hwnd)
        if not self._headless and isinstance(self._backend, Win32AnnotateCanvasBackend) and _win32_annotate_available():
            return probe_win32_window_context(bound_hwnd, self_pid=self._self_pid)
        return None

    def _capture_bound_window_context(self) -> Tuple[int, str, str, bool]:
        """Capture `(bound_hwnd, bound_title, bound_process, is_browser)` for the target foreground window."""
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

        if not self._headless and isinstance(self._backend, Win32AnnotateCanvasBackend) and _win32_annotate_available():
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

        ib = is_browser_window_context(title=bt, process_name=bp, class_name=bc)
        return bh, bt, bp, ib

    def _can_probe_windows(self) -> bool:
        return (
            self._window_probe is not None
            or (
                not self._headless
                and isinstance(self._backend, Win32AnnotateCanvasBackend)
                and _win32_annotate_available()
            )
        )

    def _on_win32_user_scroll(self, fg_hwnd: int) -> None:
        """Invoked from Win32 UI thread when user scrolls mouse wheel while annotations are active."""
        if self._closed or self._headless:
            return
        with self._lock:
            if not self._items:
                return
        self.notify_window_scroll(hwnd=fg_hwnd if fg_hwnd > 0 else None, reason="user_mouse_wheel")

    def _poll_win32_page_keys(self, cur: float, snapshot_items: Sequence[SayHandAnnotation]) -> Optional[int]:
        """Detect live Win32 user PageUp/PageDown key press on the foreground bound window (0 calls in headless/D1)."""
        if (
            self._headless
            or self._window_probe is not None
            or not isinstance(self._backend, Win32AnnotateCanvasBackend)
            or not _win32_annotate_available()
        ):
            return None
        get_key = getattr(_ann_user32, "GetAsyncKeyState", None)
        if not callable(get_key):
            return None
        eligible = [a for a in snapshot_items if a.bound_hwnd > 0 and (cur - a.created_at) >= 0.25]
        if not eligible:
            return None
        try:
            pgup = int(get_key(_VK_PRIOR) or 0)
            pgdn = int(get_key(_VK_NEXT) or 0)
            if not ((pgup & 0x8001) or (pgdn & 0x8001)):
                return None
            fg = int(_ann_user32.GetForegroundWindow() or 0)
            if fg > 0 and any(a.bound_hwnd == fg for a in eligible):
                return fg
        except Exception:
            return None
        return None

    def _capture_bound_scroll_seq(self) -> Optional[int]:
        if self._window_probe is None:
            return None
        st = _invoke_window_probe(self._window_probe, None)
        if isinstance(st, dict) and st.get("scroll_seq") is not None:
            try:
                return int(st["scroll_seq"])
            except (TypeError, ValueError):
                return None
        return None

    def notify_window_scroll(
        self,
        hwnd: Optional[int] = None,
        *,
        reason: str = "window_scrolled",
    ) -> Dict[str, Any]:
        """Auto-clear annotations bound to a scrolled/page-turned window to prevent misaligned overlays."""
        clean_reason = str(reason or "window_scrolled").strip() or "window_scrolled"
        try:
            target_hwnd = int(hwnd or 0)
        except (TypeError, ValueError):
            target_hwnd = 0

        with self._lock:
            if self._closed or not self._items:
                return {
                    "ok": True,
                    "cleared_count": 0,
                    "active_count": 0,
                    "reason": clean_reason,
                    "hwnd": target_hwnd,
                }
            before = len(self._items)
            kept: List[SayHandAnnotation] = []
            for a in self._items:
                if target_hwnd > 0:
                    should_clear = (a.bound_hwnd == target_hwnd) or (a.bound_hwnd <= 0 and a.scope == "window")
                else:
                    should_clear = (a.bound_hwnd > 0) or (a.scope == "window")
                if not should_clear:
                    kept.append(a)
            self._items = kept
            removed = before - len(self._items)
            remaining = list(self._items)
            became_empty = before > 0 and len(remaining) == 0
            if removed > 0:
                self._total_cleared += removed
                if not remaining:
                    self._cancel_timer_locked()
                    self._stop_anim_thread_locked()
                else:
                    self._schedule_next_expiry_locked()

        if removed > 0:
            if remaining:
                self._backend.render(remaining, self._resolve_virtual_screen_rect(), now=self._now())
            else:
                self._backend.clear()
                if became_empty:
                    self._sync_overlay_annotating_mode(False)
            self._emit_event(
                {
                    "action": "annotate_clear",
                    "id": None,
                    "reason": f"auto_clear:{clean_reason}",
                    "hwnd": target_hwnd,
                    "cleared_count": removed,
                    "active_count": len(remaining),
                    "summary": f"目标页面已滚动翻页，自动清除旧标注（{removed} 项）",
                }
            )
        return {
            "ok": True,
            "effect_status": "SUCCESS",
            "action": "annotate_clear",
            "reason": clean_reason,
            "hwnd": target_hwnd,
            "cleared_count": removed,
            "active_count": len(remaining),
        }

    def _prune_stale_items_pass(self, cur: float) -> Tuple[int, List[str], List[SayHandAnnotation], bool]:
        """Prune expired and bound-window-invalidated annotations.

        Returns `(removed_count, stale_reasons, remaining_items, became_empty)`.
        """
        with self._lock:
            if self._closed:
                return 0, [], [], False
            snapshot_items = list(self._items)

        probe_cache: Dict[int, Optional[Dict[str, Any]]] = {}
        invalid_ids: Dict[str, str] = {}
        if self._can_probe_windows():
            scrolled_fg_hwnd = self._poll_win32_page_keys(cur, snapshot_items)
            for a in snapshot_items:
                if a.is_expired(cur) or a.bound_hwnd <= 0:
                    continue
                if scrolled_fg_hwnd and a.bound_hwnd == scrolled_fg_hwnd:
                    invalid_ids[a.ann_id] = "user_page_key"
                    continue
                if a.bound_hwnd not in probe_cache:
                    probe_cache[a.bound_hwnd] = self._probe_window_state(a.bound_hwnd)
                reason = evaluate_bound_window_invalidation(
                    a.bound_hwnd,
                    a.bound_title,
                    a.is_browser,
                    probe_cache[a.bound_hwnd],
                    bound_scroll_seq=a.bound_scroll_seq,
                )
                if reason is not None:
                    invalid_ids[a.ann_id] = reason

        stale_reasons: List[str] = []
        with self._lock:
            if self._closed:
                return 0, [], [], False
            before = len(self._items)
            kept: List[SayHandAnnotation] = []
            for a in self._items:
                if a.is_expired(cur):
                    continue
                if a.ann_id in invalid_ids:
                    stale_reasons.append(invalid_ids[a.ann_id])
                    continue
                kept.append(a)
            self._items = kept
            removed = before - len(self._items)
            remaining = list(self._items)
            became_empty = before > 0 and len(remaining) == 0
            if removed > 0:
                self._total_cleared += removed
                if not remaining:
                    self._cancel_timer_locked()
                else:
                    self._schedule_next_expiry_locked()
        return removed, stale_reasons, remaining, became_empty

    def _stop_anim_thread_locked(self) -> None:
        self._anim_stop_evt.set()

    def _ensure_anim_thread_locked(self) -> None:
        if self._closed or not self._enabled or not self._items:
            return
        needs_anim_loop = (not self._headless) and (not bool(getattr(self._backend, "instant_animation", True)))
        needs_watch_loop = bool(self._enable_window_watch) and self._can_probe_windows()
        if not needs_anim_loop and not needs_watch_loop:
            return
        if self._anim_thread is not None and self._anim_thread.is_alive():
            return
        self._anim_stop_evt.clear()
        thr = threading.Thread(
            target=self._anim_loop,
            name="parasite-sayhand-anim",
            daemon=True,
        )
        self._anim_thread = thr
        thr.start()

    def _anim_loop(self) -> None:
        anim_interval = 1.0 / float(DEFAULT_ANNOTATE_FPS)
        while not self._anim_stop_evt.is_set():
            t0 = self._now()
            keep_running, fast_anim = self._tick_internal(now=t0)
            if not keep_running:
                return
            wait_s = anim_interval if fast_anim else self._window_watch_interval_s
            rem = wait_s - (self._now() - t0)
            if rem > 0.002:
                if self._anim_stop_evt.wait(timeout=rem):
                    return

    def _tick_internal(self, *, now: Optional[float] = None) -> Tuple[bool, bool]:
        """Advance progressive-stroke animation, prune expired & closed-window items.

        Returns `(keep_loop_running, needs_fast_animation_frame)`.
        """
        cur = self._now() if now is None else float(now)
        removed, stale_reasons, items, became_empty = self._prune_stale_items_pass(cur)

        if stale_reasons:
            primary_reason = stale_reasons[0]
            self._emit_event(
                {
                    "action": "annotate_clear",
                    "id": None,
                    "reason": f"auto_clear:{primary_reason}",
                    "cleared_count": len(stale_reasons),
                    "active_count": len(items),
                    "summary": f"目标页面已切换或关闭，自动清除标注（{len(stale_reasons)} 项）",
                }
            )

        if not items:
            if removed > 0 or became_empty:
                self._backend.clear()
            if became_empty:
                self._sync_overlay_annotating_mode(False)
            return False, False

        needs_anim = any(a.needs_animation_frame(cur) for a in items)
        approaching_fade = any(
            (not math.isinf(a.expires_at)) and (0.0 < (a.expires_at - cur) <= a.fade_out_s + self._window_watch_interval_s + 0.05)
            for a in items
        )
        # Only re-render when animating or when items changed (zero wasted redraws during calm window watch)
        if needs_anim or removed > 0:
            scr = self._resolve_virtual_screen_rect()
            self._backend.render(items, scr, now=cur)

        keep_watching = bool(self._enable_window_watch) and self._can_probe_windows()
        keep_running = needs_anim or approaching_fade or keep_watching
        return keep_running, (needs_anim or approaching_fade)

    def tick(self, *, now: Optional[float] = None) -> bool:
        """Advance progressive-stroke animation & prune expired/stale-window items. Returns True if loop should continue."""
        keep_running, _ = self._tick_internal(now=now)
        return keep_running

    def prune_stale_window_annotations(self, *, now: Optional[float] = None) -> int:
        """Immediately prune annotations whose bound window closed, minimized/hid, lost focus, or changed browser tab."""
        return self.prune_expired(now=now)

    def prune_expired(self, *, now: Optional[float] = None) -> int:
        """Remove expired (non-`keep`) and stale-bound-window annotations and update or hide canvas."""
        cur = self._now() if now is None else float(now)
        removed, stale_reasons, remaining, became_empty = self._prune_stale_items_pass(cur)
        if removed > 0:
            if remaining:
                self._backend.render(remaining, self._resolve_virtual_screen_rect(), now=cur)
            else:
                self._backend.clear()
                self._sync_overlay_annotating_mode(False)
            if stale_reasons:
                primary_reason = stale_reasons[0]
                self._emit_event(
                    {
                        "action": "annotate_clear",
                        "id": None,
                        "reason": f"auto_clear:{primary_reason}",
                        "cleared_count": len(stale_reasons),
                        "active_count": len(remaining),
                        "summary": f"目标页面已切换或关闭，自动清除标注（{len(stale_reasons)} 项）",
                    }
                )
        return removed

    def _add_item(
        self,
        item: SayHandAnnotation,
        *,
        bbox: Tuple[int, int, int, int],
        bbox_source: str,
        summary_label: str,
    ) -> Dict[str, Any]:
        cur = item.created_at
        if item.bound_hwnd <= 0:
            bh, bt, bp, ib = self._capture_bound_window_context()
            item.bound_hwnd = bh
            item.bound_title = bt
            item.bound_process = bp
            item.is_browser = ib
        if item.bound_scroll_seq is None:
            item.bound_scroll_seq = self._capture_bound_scroll_seq()
        with self._lock:
            if self._closed:
                return {"ok": False, "error_code": "annotate_closed", "error": "标注画布已关闭。"}
            self._items = [a for a in self._items if not a.is_expired(cur)]
            self._items.append(item)
            if len(self._items) > MAX_ACTIVE_SAYHAND_ITEMS:
                self._items = self._items[-MAX_ACTIVE_SAYHAND_ITEMS:]
            self._total_drawn += 1
            active_list = list(self._items)
            self._schedule_next_expiry_locked()

        scr = self._resolve_virtual_screen_rect()
        # In instant/headless mode render at full progress unless animated explicitly; live Win32 starts at progress=0->1
        render_now = (
            cur + item.anim_duration_s
            if (self._headless or bool(getattr(self._backend, "instant_animation", True)))
            else cur
        )
        b_res = self._backend.render(active_list, scr, now=render_now)
        if not b_res.get("ok"):
            return {
                "ok": False,
                "error_code": str(b_res.get("error_code") or "annotate_render_failed"),
                "error": str(b_res.get("error") or "屏幕画笔标注渲染失败。"),
            }

        with self._lock:
            self._ensure_anim_thread_locked()

        self._sync_overlay_annotating_mode(True)
        summary = f"已绘制{summary_label}" + (f"：{item.text}" if item.text else "")
        self._emit_event(
            {
                "action": f"annotate_{item.kind}",
                "kind": item.kind,
                "id": item.ann_id,
                "text": item.text,
                "color": item.color_hex,
                "stay": item.stay,
                "scope": item.scope,
                "active_count": len(active_list),
                "summary": summary,
            }
        )
        return {
            "ok": True,
            "effect_status": "SUCCESS",
            "id": item.ann_id,
            "kind": item.kind,
            "action": f"annotate_{item.kind}",
            "scope": item.scope,
            "bbox": list(bbox),
            "bbox_source": bbox_source,
            "color": item.color_hex,
            "color_name": item.color_name,
            "stay": item.stay,
            "keep": math.isinf(item.expires_at),
            "duration_s": None if math.isinf(item.expires_at) else round(item.duration_s, 2),
            "text": item.text,
            "size": item.size,
            "plate": item.plate_mode,
            "plate_mode": item.plate_mode,
            "plate_rgb": list(item.plate_rgb),
            "text_rgb": list(item.text_rgb),
            "x1_px": item.x1_px,
            "y1_px": item.y1_px,
            "x2_px": item.x2_px,
            "y2_px": item.y2_px,
            "cx_px": item.cx_px,
            "cy_px": item.cy_px,
            "rx_px": item.rx_px,
            "ry_px": item.ry_px,
            "points_px": [list(pt) for pt in item.points_px],
            "bound_hwnd": item.bound_hwnd,
            "bound_title": item.bound_title,
            "is_browser": bool(item.is_browser),
            "active_count": len(active_list),
            "click_through": True,
            "no_activate": True,
            "exclude_from_capture": True,
            "display_affinity": WDA_EXCLUDEFROMCAPTURE,
            "ex_style": ANNOTATE_REQUIRED_EX_STYLE,
            "backend": b_res.get("backend", ""),
        }

    def _prepare_scope(
        self,
        scope: str,
        explicit_bbox: Optional[Any],
        explicit_scope: Optional[str],
    ) -> Tuple[str, Tuple[int, int, int, int], str]:
        eff_scope = (
            str(explicit_scope).strip().lower()
            if str(explicit_scope or "").strip().lower() in ANNOTATE_SCOPES
            else str(scope or "window").strip().lower()
        )
        if eff_scope not in ANNOTATE_SCOPES:
            eff_scope = "window"
        bbox, bbox_source = self._resolve_scope_bbox(eff_scope, explicit_bbox=explicit_bbox)
        return eff_scope, bbox, bbox_source

    # ── 6 Public SayHand Primitives ──────────────────────────────────────────

    def annotate_circle(
        self,
        *,
        cx: Any = None,
        cy: Any = None,
        radius: Any = None,
        rx: Any = None,
        ry: Any = None,
        x1: Any = None,
        y1: Any = None,
        x2: Any = None,
        y2: Any = None,
        text: str = "",
        color: Optional[str] = None,
        stay: Optional[Any] = None,
        duration_s: Optional[Any] = None,
        scope: str = "window",
        coord_space: str = "norm",
        explicit_bbox: Optional[Any] = None,
        explicit_scope: Optional[str] = None,
        stroke_width: int = 5,
    ) -> Dict[str, Any]:
        eff_scope, bbox, bbox_source = self._prepare_scope(scope, explicit_bbox, explicit_scope)
        cs = str(coord_space or "norm").strip().lower()
        bw = max(1, bbox[2] - bbox[0])
        bh = max(1, bbox[3] - bbox[1])
        try:
            if cx is not None and cy is not None:
                pcx, pcy = self._resolve_point(cx, cy, bbox=bbox, coord_space=cs, x_name="cx", y_name="cy")
                if cs in ("pixel", "px", "physical"):
                    prx = _validate_pixel(rx if rx is not None else (radius if radius is not None else 48), "radius")
                    pry = _validate_pixel(ry if ry is not None else prx, "ry")
                else:
                    r_norm = _validate_norm(radius if radius is not None else (rx if rx is not None else 55.0), "radius")
                    rx_norm = _validate_norm(rx, "rx") if rx is not None else r_norm
                    ry_norm = _validate_norm(ry, "ry") if ry is not None else r_norm
                    prx = max(8, int(round((rx_norm / 1000.0) * bw)))
                    pry = max(8, int(round((ry_norm / 1000.0) * bh)))
                px1, py1, px2, py2 = pcx - prx, pcy - pry, pcx + prx, pcy + pry
            elif x1 is not None and y1 is not None and x2 is not None and y2 is not None:
                px1, py1 = self._resolve_point(x1, y1, bbox=bbox, coord_space=cs, x_name="x1", y_name="y1")
                px2, py2 = self._resolve_point(x2, y2, bbox=bbox, coord_space=cs, x_name="x2", y_name="y2")
                lx1, lx2 = sorted((px1, px2))
                ly1, ly2 = sorted((py1, py2))
                pcx = (lx1 + lx2) // 2
                pcy = (ly1 + ly2) // 2
                prx = max(10, (lx2 - lx1) // 2)
                pry = max(10, (ly2 - ly1) // 2)
                px1, py1, px2, py2 = lx1, ly1, lx2, ly2
            else:
                raise ValueError("annotate_circle 需要提供 (cx, cy, radius) 或 (x1, y1, x2, y2)。")
        except ValueError as exc:
            return {"ok": False, "error_code": "invalid_coordinates", "error": str(exc)}

        rgb, color_hex, color_name = parse_annotate_color(color)
        stay_name, dur = normalize_stay(stay, duration_s)
        plate_rgb, text_rgb, border_rgb = resolve_text_plate_colors(rgb)
        now = self._now()
        item = SayHandAnnotation(
            ann_id=f"sh_cir_{uuid.uuid4().hex[:8]}",
            kind="circle",
            rgb=rgb,
            color_name=color_name,
            color_hex=color_hex,
            stay=stay_name,
            duration_s=dur,
            created_at=now,
            expires_at=math.inf if math.isinf(dur) else (now + dur),
            scope=eff_scope,
            text=sanitize_graphic_annotation_text(text),
            plate_rgb=plate_rgb,
            text_rgb=text_rgb,
            border_rgb=border_rgb,
            x1_px=px1,
            y1_px=py1,
            x2_px=px2,
            y2_px=py2,
            cx_px=pcx,
            cy_px=pcy,
            rx_px=prx,
            ry_px=pry,
            stroke_width=max(3, min(14, int(stroke_width))),
        )
        return self._add_item(item, bbox=bbox, bbox_source=bbox_source, summary_label="圆圈标注")

    def annotate_box(
        self,
        *,
        x1: Any = None,
        y1: Any = None,
        x2: Any = None,
        y2: Any = None,
        text: str = "",
        color: Optional[str] = None,
        stay: Optional[Any] = None,
        duration_s: Optional[Any] = None,
        scope: str = "window",
        coord_space: str = "norm",
        explicit_bbox: Optional[Any] = None,
        explicit_scope: Optional[str] = None,
        stroke_width: int = 5,
    ) -> Dict[str, Any]:
        eff_scope, bbox, bbox_source = self._prepare_scope(scope, explicit_bbox, explicit_scope)
        cs = str(coord_space or "norm").strip().lower()
        try:
            px1, py1 = self._resolve_point(x1, y1, bbox=bbox, coord_space=cs, x_name="x1", y_name="y1")
            px2, py2 = self._resolve_point(x2, y2, bbox=bbox, coord_space=cs, x_name="x2", y_name="y2")
        except ValueError as exc:
            return {"ok": False, "error_code": "invalid_coordinates", "error": str(exc)}

        rgb, color_hex, color_name = parse_annotate_color(color)
        stay_name, dur = normalize_stay(stay, duration_s)
        plate_rgb, text_rgb, border_rgb = resolve_text_plate_colors(rgb)
        now = self._now()
        item = SayHandAnnotation(
            ann_id=f"sh_box_{uuid.uuid4().hex[:8]}",
            kind="box",
            rgb=rgb,
            color_name=color_name,
            color_hex=color_hex,
            stay=stay_name,
            duration_s=dur,
            created_at=now,
            expires_at=math.inf if math.isinf(dur) else (now + dur),
            scope=eff_scope,
            text=sanitize_graphic_annotation_text(text),
            plate_rgb=plate_rgb,
            text_rgb=text_rgb,
            border_rgb=border_rgb,
            x1_px=min(px1, px2),
            y1_px=min(py1, py2),
            x2_px=max(px1, px2),
            y2_px=max(py1, py2),
            stroke_width=max(3, min(14, int(stroke_width))),
        )
        return self._add_item(item, bbox=bbox, bbox_source=bbox_source, summary_label="高亮方框")

    def annotate_arrow(
        self,
        *,
        x1: Any = None,
        y1: Any = None,
        x2: Any = None,
        y2: Any = None,
        text: str = "",
        color: Optional[str] = None,
        stay: Optional[Any] = None,
        duration_s: Optional[Any] = None,
        scope: str = "window",
        coord_space: str = "norm",
        explicit_bbox: Optional[Any] = None,
        explicit_scope: Optional[str] = None,
        stroke_width: int = 5,
    ) -> Dict[str, Any]:
        eff_scope, bbox, bbox_source = self._prepare_scope(scope, explicit_bbox, explicit_scope)
        cs = str(coord_space or "norm").strip().lower()
        try:
            if x2 is None or y2 is None:
                if cs in ("pixel", "px", "physical"):
                    tx, ty = self._resolve_point(x1, y1, bbox=bbox, coord_space=cs, x_name="x1", y_name="y1")
                    px2, py2 = tx, ty
                    px1 = tx + 80 if tx + 90 < bbox[2] else tx - 80
                    py1 = ty - 80 if ty - 90 > bbox[1] else ty + 80
                else:
                    nx2 = _validate_norm(x1, "x1")
                    ny2 = _validate_norm(y1, "y1")
                    nx1 = min(1000.0, nx2 + 85.0) if nx2 <= 860.0 else max(0.0, nx2 - 85.0)
                    ny1 = max(0.0, ny2 - 85.0) if ny2 >= 140.0 else min(1000.0, ny2 + 85.0)
                    px1, py1 = map_norm_to_pixel(nx1, ny1, bbox)
                    px2, py2 = map_norm_to_pixel(nx2, ny2, bbox)
            else:
                px1, py1 = self._resolve_point(x1, y1, bbox=bbox, coord_space=cs, x_name="x1", y_name="y1")
                px2, py2 = self._resolve_point(x2, y2, bbox=bbox, coord_space=cs, x_name="x2", y_name="y2")
        except ValueError as exc:
            return {"ok": False, "error_code": "invalid_coordinates", "error": str(exc)}

        rgb, color_hex, color_name = parse_annotate_color(color)
        stay_name, dur = normalize_stay(stay, duration_s)
        plate_rgb, text_rgb, border_rgb = resolve_text_plate_colors(rgb)
        now = self._now()
        item = SayHandAnnotation(
            ann_id=f"sh_arr_{uuid.uuid4().hex[:8]}",
            kind="arrow",
            rgb=rgb,
            color_name=color_name,
            color_hex=color_hex,
            stay=stay_name,
            duration_s=dur,
            created_at=now,
            expires_at=math.inf if math.isinf(dur) else (now + dur),
            scope=eff_scope,
            text=sanitize_graphic_annotation_text(text),
            plate_rgb=plate_rgb,
            text_rgb=text_rgb,
            border_rgb=border_rgb,
            x1_px=px1,
            y1_px=py1,
            x2_px=px2,
            y2_px=py2,
            stroke_width=max(3, min(14, int(stroke_width))),
        )
        return self._add_item(item, bbox=bbox, bbox_source=bbox_source, summary_label="指向箭头")

    def annotate_path(
        self,
        *,
        points: Sequence[Any],
        text: str = "",
        color: Optional[str] = None,
        stay: Optional[Any] = None,
        duration_s: Optional[Any] = None,
        scope: str = "window",
        coord_space: str = "norm",
        explicit_bbox: Optional[Any] = None,
        explicit_scope: Optional[str] = None,
        stroke_width: int = 6,
    ) -> Dict[str, Any]:
        eff_scope, bbox, bbox_source = self._prepare_scope(scope, explicit_bbox, explicit_scope)
        cs = str(coord_space or "norm").strip().lower()
        if not isinstance(points, (list, tuple)) or len(points) < 2:
            return {
                "ok": False,
                "error_code": "invalid_path_points",
                "error": "annotate_path 至少需要 2 个坐标点 points: [[x1,y1], [x2,y2], ...]。",
            }
        mapped_pts: List[Tuple[int, int]] = []
        try:
            for idx, raw_pt in enumerate(points[:120]):
                if isinstance(raw_pt, dict):
                    rx_v = raw_pt.get("x") if "x" in raw_pt else raw_pt.get("x_norm")
                    ry_v = raw_pt.get("y") if "y" in raw_pt else raw_pt.get("y_norm")
                elif isinstance(raw_pt, (list, tuple)) and len(raw_pt) >= 2:
                    rx_v, ry_v = raw_pt[0], raw_pt[1]
                else:
                    raise ValueError(f"第 {idx + 1} 个路径点格式无效，应为 [x, y]。")
                mapped_pts.append(
                    self._resolve_point(rx_v, ry_v, bbox=bbox, coord_space=cs, x_name=f"points[{idx}].x", y_name=f"points[{idx}].y")
                )
        except ValueError as exc:
            return {"ok": False, "error_code": "invalid_coordinates", "error": str(exc)}

        rgb, color_hex, color_name = parse_annotate_color(color)
        stay_name, dur = normalize_stay(stay, duration_s)
        plate_rgb, text_rgb, border_rgb = resolve_text_plate_colors(rgb)
        now = self._now()
        xs = [p[0] for p in mapped_pts]
        ys = [p[1] for p in mapped_pts]
        item = SayHandAnnotation(
            ann_id=f"sh_pth_{uuid.uuid4().hex[:8]}",
            kind="path",
            rgb=rgb,
            color_name=color_name,
            color_hex=color_hex,
            stay=stay_name,
            duration_s=dur,
            created_at=now,
            expires_at=math.inf if math.isinf(dur) else (now + dur),
            scope=eff_scope,
            text=sanitize_graphic_annotation_text(text),
            plate_rgb=plate_rgb,
            text_rgb=text_rgb,
            border_rgb=border_rgb,
            x1_px=min(xs),
            y1_px=min(ys),
            x2_px=max(xs),
            y2_px=max(ys),
            points_px=mapped_pts,
            stroke_width=max(3, min(16, int(stroke_width))),
            anim_duration_s=max(DEFAULT_STROKE_ANIM_S, min(0.85, 0.28 + 0.04 * len(mapped_pts))),
        )
        return self._add_item(item, bbox=bbox, bbox_source=bbox_source, summary_label="路线画笔")

    def annotate_text(
        self,
        *,
        x: Any = None,
        y: Any = None,
        text: str = "",
        size: Optional[Any] = "normal",
        color: Optional[str] = None,
        plate: Optional[Any] = None,
        max_line_width_px: Optional[Any] = None,
        stay: Optional[Any] = None,
        duration_s: Optional[Any] = None,
        scope: str = "window",
        coord_space: str = "norm",
        explicit_bbox: Optional[Any] = None,
        explicit_scope: Optional[str] = None,
    ) -> Dict[str, Any]:
        clean_text = _normalize_annotate_text_content(text, max_chars=DEFAULT_TEXT_MAX_CHARS)
        if not clean_text:
            return {
                "ok": False,
                "error_code": "empty_annotate_text",
                "error": "annotate_text 必须提供非空 text 文字内容。",
            }
        eff_scope, bbox, bbox_source = self._prepare_scope(scope, explicit_bbox, explicit_scope)
        cs = str(coord_space or "norm").strip().lower()
        try:
            px, py = self._resolve_point(x, y, bbox=bbox, coord_space=cs, x_name="x", y_name="y")
        except ValueError as exc:
            return {"ok": False, "error_code": "invalid_coordinates", "error": str(exc)}

        rgb, color_hex, color_name = parse_annotate_color(color)
        size_name, size_px = normalize_text_size(size)
        plate_mode = "none" if is_plateless_mode(plate) else "solid"
        plate_rgb, text_rgb, border_rgb = resolve_text_plate_colors(rgb, plate=plate)
        stay_name, dur = normalize_stay(stay, duration_s)
        try:
            mlw = int(max_line_width_px or 0)
        except (TypeError, ValueError):
            mlw = 0
        now = self._now()
        item = SayHandAnnotation(
            ann_id=f"sh_txt_{uuid.uuid4().hex[:8]}",
            kind="text",
            rgb=rgb,
            color_name=color_name,
            color_hex=color_hex,
            stay=stay_name,
            duration_s=dur,
            created_at=now,
            expires_at=math.inf if math.isinf(dur) else (now + dur),
            scope=eff_scope,
            text=clean_text,
            size=size_name,
            size_px=size_px,
            plate_rgb=plate_rgb,
            text_rgb=text_rgb,
            border_rgb=border_rgb,
            plate_mode=plate_mode,
            max_line_width_px=max(0, min(1400, mlw)),
            x1_px=px,
            y1_px=py,
            x2_px=px,
            y2_px=py,
            anim_duration_s=DEFAULT_TEXT_ANIM_S,
        )
        return self._add_item(item, bbox=bbox, bbox_source=bbox_source, summary_label="文字标注")

    def annotate_clear(
        self,
        *,
        ann_id: Optional[str] = None,
        reason: str = "manual_clear",
    ) -> Dict[str, Any]:
        target_id = str(ann_id or "").strip()
        with self._lock:
            if target_id:
                before = len(self._items)
                self._items = [a for a in self._items if a.ann_id != target_id]
                removed = before - len(self._items)
            else:
                removed = len(self._items)
                self._items.clear()
            self._total_cleared += removed
            remaining = list(self._items)
            if not remaining:
                self._cancel_timer_locked()
                self._stop_anim_thread_locked()
            else:
                self._schedule_next_expiry_locked()

        if remaining:
            b_res = self._backend.render(remaining, self._resolve_virtual_screen_rect(), now=self._now())
        else:
            b_res = self._backend.clear()
            self._sync_overlay_annotating_mode(False)

        self._emit_event(
            {
                "action": "annotate_clear",
                "id": target_id or None,
                "reason": str(reason or "manual_clear"),
                "cleared_count": removed,
                "active_count": len(remaining),
                "summary": f"已擦除屏幕标注（{removed} 项）",
            }
        )
        return {
            "ok": True,
            "effect_status": "SUCCESS",
            "action": "annotate_clear",
            "id": target_id or None,
            "reason": str(reason or "manual_clear"),
            "cleared_count": removed,
            "active_count": len(remaining),
            "backend": b_res.get("backend", ""),
        }

    def clear(self, reason: str = "manual_clear", ann_id: Optional[str] = None) -> Dict[str, Any]:
        """Alias for `annotate_clear` for uniform manager lifecycle calls."""
        return self.annotate_clear(ann_id=ann_id, reason=reason)

    def dispatch_step(
        self,
        step: Dict[str, Any],
        *,
        explicit_bbox: Optional[Any] = None,
        explicit_scope: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Unified dispatcher for any of the 6 `annotate_*` step dicts."""
        if not isinstance(step, dict):
            return {"ok": False, "error_code": "invalid_step_item", "error": "标注步骤必须为字典。"}
        act = str(step.get("action") or step.get("type") or "").strip().lower()
        if act == "annotate":
            sub = str(step.get("annotate_action") or step.get("sub_action") or step.get("op") or "box").strip().lower()
            act = {
                "circle": "annotate_circle",
                "draw_circle": "annotate_circle",
                "annotate_circle": "annotate_circle",
                "box": "annotate_box",
                "draw_box": "annotate_box",
                "annotate_box": "annotate_box",
                "arrow": "annotate_arrow",
                "draw_arrow": "annotate_arrow",
                "annotate_arrow": "annotate_arrow",
                "path": "annotate_path",
                "route": "annotate_path",
                "polyline": "annotate_path",
                "draw_path": "annotate_path",
                "annotate_path": "annotate_path",
                "text": "annotate_text",
                "label": "annotate_text",
                "annotate_text": "annotate_text",
                "clear": "annotate_clear",
                "annotate_clear": "annotate_clear",
            }.get(sub, f"annotate_{sub}")

        common = dict(
            color=step.get("color"),
            stay=step.get("stay"),
            duration_s=step.get("duration_s"),
            scope=str(step.get("scope") or "window"),
            coord_space=str(step.get("coord_space") or "norm"),
            explicit_bbox=step.get("explicit_bbox") if step.get("explicit_bbox") is not None else explicit_bbox,
            explicit_scope=step.get("explicit_scope") or explicit_scope,
        )

        if act == "annotate_circle":
            cx_v = step.get("cx") if "cx" in step else (step.get("x") if "x" in step else step.get("x_norm"))
            cy_v = step.get("cy") if "cy" in step else (step.get("y") if "y" in step else step.get("y_norm"))
            r_v = step.get("radius") if "radius" in step else step.get("r")
            return self.annotate_circle(
                cx=cx_v,
                cy=cy_v,
                radius=r_v,
                rx=step.get("rx"),
                ry=step.get("ry"),
                x1=step.get("x1") if "x1" in step else step.get("x1_norm"),
                y1=step.get("y1") if "y1" in step else step.get("y1_norm"),
                x2=step.get("x2") if "x2" in step else step.get("x2_norm"),
                y2=step.get("y2") if "y2" in step else step.get("y2_norm"),
                text=str(step.get("text") or ""),
                stroke_width=int(step.get("stroke_width") or 5),
                **common,
            )
        if act == "annotate_box":
            return self.annotate_box(
                x1=step.get("x1") if "x1" in step else step.get("x1_norm"),
                y1=step.get("y1") if "y1" in step else step.get("y1_norm"),
                x2=step.get("x2") if "x2" in step else step.get("x2_norm"),
                y2=step.get("y2") if "y2" in step else step.get("y2_norm"),
                text=str(step.get("text") or ""),
                stroke_width=int(step.get("stroke_width") or 5),
                **common,
            )
        if act == "annotate_arrow":
            return self.annotate_arrow(
                x1=step.get("x1") if "x1" in step else step.get("x1_norm"),
                y1=step.get("y1") if "y1" in step else step.get("y1_norm"),
                x2=step.get("x2") if "x2" in step else step.get("x2_norm"),
                y2=step.get("y2") if "y2" in step else step.get("y2_norm"),
                text=str(step.get("text") or ""),
                stroke_width=int(step.get("stroke_width") or 5),
                **common,
            )
        if act == "annotate_path":
            return self.annotate_path(
                points=step.get("points") or [],
                text=str(step.get("text") or ""),
                stroke_width=int(step.get("stroke_width") or 6),
                **common,
            )
        if act == "annotate_text":
            x_v = step.get("x") if "x" in step else (step.get("x1") if "x1" in step else step.get("x_norm"))
            y_v = step.get("y") if "y" in step else (step.get("y1") if "y1" in step else step.get("y_norm"))
            return self.annotate_text(
                x=x_v,
                y=y_v,
                text=str(step.get("text") or ""),
                size=step.get("size", "normal"),
                plate=step.get("plate"),
                max_line_width_px=step.get("max_line_width_px"),
                **common,
            )
        if act == "annotate_clear":
            return self.annotate_clear(
                ann_id=step.get("id") or step.get("ann_id"),
                reason=str(step.get("reason") or "tool_clear"),
            )
        return {
            "ok": False,
            "error_code": "invalid_annotate_action",
            "error": f"不支持的标注动作「{act}」，可选：{', '.join(ANNOTATE_PRIMITIVE_ACTIONS)}",
        }

    def render_frame(
        self,
        *,
        now: Optional[float] = None,
        progress_override: Optional[float] = None,
        screen_rect: Optional[Tuple[int, int, int, int]] = None,
    ) -> Optional["Image.Image"]:
        """Render current active annotations into a Pillow RGBA Image (pure memory, safe in headless)."""
        cur = self._now() if now is None else float(now)
        with self._lock:
            items = [a for a in self._items if not a.is_expired(cur)]
        rect = screen_rect if screen_rect is not None else self._resolve_virtual_screen_rect()
        return render_sayhand_annotations_rgba(items, rect, now=cur, progress_override=progress_override)

    def snapshot(self, *, now: Optional[float] = None) -> Dict[str, Any]:
        cur = self._now() if now is None else float(now)
        self.prune_expired(now=cur)
        with self._lock:
            active = [a.to_dict(cur) for a in self._items]
            return {
                "ready": True,
                "version": SAYHAND_ANNOTATE_VERSION,
                "enabled": bool(self._enabled),
                "headless": bool(self._headless),
                "supported_actions": list(ANNOTATE_PRIMITIVE_ACTIONS),
                "default_color": DEFAULT_ANNOTATE_COLOR,
                "default_stay": DEFAULT_STAY,
                "stay_presets_s": {
                    "short": STAY_PRESETS_S["short"],
                    "long": STAY_PRESETS_S["long"],
                    "keep": None,
                },
                "ex_style": ANNOTATE_REQUIRED_EX_STYLE,
                "display_affinity": WDA_EXCLUDEFROMCAPTURE,
                "exclude_from_capture": True,
                "click_through": True,
                "no_activate": True,
                "active_count": len(active),
                "active_annotations": active,
                "total_drawn": self._total_drawn,
                "total_cleared": self._total_cleared,
                "last_event": dict(self._last_event) if self._last_event else None,
            }

    def shutdown(self) -> None:
        with self._lock:
            self._closed = True
            self._items.clear()
            self._cancel_timer_locked()
            self._stop_anim_thread_locked()
            thr = self._anim_thread
        if thr is not None and thr.is_alive() and threading.current_thread() is not thr:
            thr.join(timeout=1.0)
        try:
            self._backend.close()
        except Exception:
            pass
        self._sync_overlay_annotating_mode(False)
