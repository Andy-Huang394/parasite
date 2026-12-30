"""Local Desktop Computer Use ("Fast-Hand") tools with three-tier safety guardrails.

Designed for parasite v34 (backend_version=34) Gemini Live full-duplex mode:
  - Uses ONLY Python standard library (`ctypes` / Win32 API / `webbrowser` / `urllib.parse` / `winreg`).
  - Zero third-party dependencies, zero `shell=True`, zero `TerminateProcess` / `taskkill /F`.
  - Independent config persistence at `%LOCALAPPDATA%\\Orca Voice Companion\\desktop-control.json`.
  - Clean executor injection (`DesktopExecutor` / `MockDesktopExecutor`) so isolated tests never
    touch real desktop windows, clipboard, keyboard/mouse, or launch real processes.

Three-tier safety guardrails:
  1. Master Switch (`desktop_control_enabled`, default True):
     When disabled, intercepts ALL 7 desktop tools and returns `desktop_control_disabled`.
  2. High-Risk Confirmation (`confirm_high_risk`, default True):
     Low-risk single-step tools (including `desktop_window_action`) execute directly in milliseconds;
     high-risk tools (`desktop_close_window`, `desktop_type_text(..., press_enter=True)`) require a
     short-lived single-use `confirmation_token` (30s TTL) after verbal user confirmation.
  3. Emergency Stop (`emergency_stop()`):
     Sets abort flag, increments abort epoch, immediately clears all pending confirmation tokens,
     and aborts queued / in-flight desktop actions. Bound to Esc, Stop, and interrupt events.
"""

from __future__ import annotations

import base64
from collections import deque
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
from dataclasses import dataclass, field
import difflib
import inspect
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time
from typing import Any, Callable, Deque, Dict, List, Optional, Protocol, Sequence, Tuple
from urllib.parse import quote, quote_plus
import uuid
import webbrowser

try:
    import winreg  # type: ignore
except ImportError:  # pragma: no cover - Windows stdlib
    winreg = None

from screen_frames import (
    DEFAULT_SENSITIVE_KEYWORDS,
    LIVE_VISION_EXTRA_SENSITIVE_KEYWORDS,
    _win32_inspect_hwnd,
    ensure_dpi_awareness,
    enumerate_windows_z_order_win32,
    get_last_capture_meta as get_standalone_last_capture_meta,
    get_virtual_screen_rect_win32,
    match_sensitive_window,
    select_target_business_window,
)
from session_action_ledger import (
    SessionActionLedger,
    parse_anaphoric_window_reference,
)


DESKTOP_CONTROL_VERSION = 46
CONFIRMATION_TOKEN_TTL_S = 30.0
WINDOW_SELECTION_TOKEN_TTL_S = 30.0
APP_INDEX_DEFAULT_TTL_S = 600.0
DEFAULT_MAX_CLICK_STEPS = 5
DEFAULT_MAX_ACT_STEPS = 12
MAX_ELEVATED_CLICK_STEPS = 80
PAINT_MAX_CLICK_STEPS = 60
PAINT_MAX_ACT_STEPS = 32
DEFAULT_ACT_SETTLE_QUIET_MS = 150
DEFAULT_ACT_SETTLE_MAX_MS = 700
DEFAULT_CAPTURE_META_MAX_AGE_S = 30.0
DEFAULT_PATCH_MAD_THRESHOLD = 25.0
MAX_AUDIT_LOG = 30
MAX_LIST_WINDOWS = 40
MAX_TYPE_TEXT_CHARS = 4000

DESKTOP_TOOL_NAMES: Tuple[str, ...] = (
    "desktop_open_app",
    "desktop_list_windows",
    "desktop_focus_window",
    "desktop_window_action",
    "desktop_web_search",
    "desktop_type_text",
    "desktop_close_window",
    "desktop_click",
    "desktop_hotkey",
    "desktop_act",
)

QUICK_DESKTOP_ACTION_TOOL_NAME = "quick_desktop_action"
QUICK_DESKTOP_SUPPORTED_ACTIONS: Tuple[str, ...] = (
    "open_app",
    "focus_window",
    "close_window",
    "web_search",
    "scroll",
    "hotkey",
    "annotate",
    "click",
)

ACT_SUPPORTED_ACTIONS: Tuple[str, ...] = (
    "click",
    "double_click",
    "right_click",
    "drag",
    "scroll",
    "type_text",
    "hotkey",
    "open_app",
    "focus_window",
    "window_action",
    "close_window",
    "web_search",
    "open_url",
    "annotate",
    "annotate_circle",
    "annotate_box",
    "annotate_arrow",
    "annotate_path",
    "annotate_text",
    "annotate_clear",
    "wait",
)

CLICK_SCOPES: Tuple[str, ...] = ("window", "screen")
CLICK_BUTTONS: Tuple[str, ...] = ("left", "double", "right")

HIGH_RISK_CLICK_KEYWORDS: Tuple[str, ...] = (
    "付款",
    "支付",
    "转账",
    "汇款",
    "下单",
    "购买",
    "提交订单",
    "确认支付",
    "立即购买",
    "结算",
    "充值",
    "删除",
    "删掉",
    "永久删除",
    "彻底删除",
    "卸载",
    "清空回收站",
    "清空数据",
    "清空记录",
    "清空数据库",
    "清空聊天记录",
    "清空历史",
    "清空文件夹",
    "清空目录",
    "清空磁盘",
    "格式化",
    "销毁",
    "对外发送",
    "群发",
    "确认发送",
    "发送消息",
    "发送邮件",
    "提交表单",
    "提交申请",
    "发布内容",
    "公开发布",
    "修改系统设置",
    "更改系统设置",
    "同意授权",
    "允许访问",
    "pay",
    "payment",
    "checkout",
    "transfer",
    "purchase",
    "buy now",
    "place order",
    "delete",
    "uninstall",
    "erase",
    "format",
    "wipe",
    "clear all",
    "empty recycle bin",
    "empty trash",
    "clear data",
    "clear history",
    "confirm send",
    "send externally",
    "broadcast",
    "submit form",
    "publish",
)

# Outbound messaging / mail / payment sensitive processes for smart press_enter=True risk grading.
# Uses EXACT process name or stem matching ONLY (never naive substring!) so qqmusic.exe is NEVER
# misclassified as qq.exe chat!
OUTBOUND_SEND_PROCESS_EXACT = frozenset(
    {
        "wechat.exe",
        "wechat",
        "weixin.exe",
        "weixin",
        "wxwork.exe",
        "wxwork",
        "qq.exe",
        "qq",
        "tim.exe",
        "tim",
        "feishu.exe",
        "feishu",
        "lark.exe",
        "lark",
        "dingtalk.exe",
        "dingtalk",
        "dingtalklauncher.exe",
        "dingtalklauncher",
        "telegram.exe",
        "telegram",
        "discord.exe",
        "discord",
        "slack.exe",
        "slack",
        "outlook.exe",
        "outlook",
        "olk.exe",
        "olk",
        "hxoutlook.exe",
        "hxoutlook",
        "thunderbird.exe",
        "thunderbird",
        "foxmail.exe",
        "foxmail",
        "whatsapp.exe",
        "whatsapp",
        "signal.exe",
        "signal",
        "teams.exe",
        "teams",
        "ms-teams.exe",
        "ms-teams",
        "skype.exe",
        "skype",
        "line.exe",
        "line",
    }
)

# Window title keywords indicating outbound social messaging, email compose, or payment/checkout
OUTBOUND_SEND_TITLE_KEYWORDS: Tuple[str, ...] = (
    "wechat",
    "weixin",
    "微信",
    "企业微信",
    "腾讯qq",
    "feishu",
    "飞书",
    "lark",
    "dingtalk",
    "钉钉",
    "telegram",
    "discord",
    "slack",
    "whatsapp",
    "outlook",
    "thunderbird",
    "foxmail",
    "gmail",
    "webmail",
    "邮箱",
    "支付",
    "付款",
    "结算",
    "下单",
    "转账",
    "汇款",
    "收银台",
    "提交订单",
    "确认支付",
    "立即购买",
    "支付宝",
    "alipay",
    "checkout",
    "payment",
    "pay now",
    "place order",
    "transfer",
)

# Token-boundary regexes for short English words so "qqmusic" / "QQ音乐" / "Runtime" / "thumbnail" never false-match
_QQ_CHAT_TITLE_RE = re.compile(
    r"(?<![a-z0-9])qq(?![a-z0-9])(?!\s*(?:音乐|music|浏览器|browser|影音|player|游戏|game|拼音|输入法))",
    re.I,
)
_TIM_CHAT_TITLE_RE = re.compile(r"(?<![a-z0-9])tim(?![a-z0-9])", re.I)
_MAIL_TITLE_RE = re.compile(r"(?<![a-z0-9])(?:e-?mail|webmail|gmail|foxmail|mail)(?![a-z0-9])", re.I)

# Whitelisted safe single keys & key combos -> (Win32 VK sequence, category, extended_main_key)
SAFE_HOTKEY_SPECS: Dict[str, Tuple[Tuple[int, ...], str, bool]] = {
    # Media & volume keys (zero visual latency)
    "media_play_pause": ((0xB3,), "media", True),
    "media_next": ((0xB0,), "media", True),
    "media_prev": ((0xB1,), "media", True),
    "volume_up": ((0xAF,), "media", True),
    "volume_down": ((0xAE,), "media", True),
    "volume_mute": ((0xAD,), "media", True),
    # Safe navigation / search / editing keys
    "ctrl+f": ((0x11, 0x46), "navigation", False),
    "ctrl+l": ((0x11, 0x4C), "navigation", False),
    "ctrl+a": ((0x11, 0x41), "editing", False),
    "ctrl+c": ((0x11, 0x43), "editing", False),
    "ctrl+v": ((0x11, 0x56), "editing", False),
    "ctrl+z": ((0x11, 0x5A), "editing", False),
    "enter": ((0x0D,), "navigation", False),
    "esc": ((0x1B,), "navigation", False),
    "tab": ((0x09,), "navigation", False),
    "space": ((0x20,), "navigation", False),
    "backspace": ((0x08,), "editing", False),
    "up": ((0x26,), "navigation", True),
    "down": ((0x28,), "navigation", True),
    "left": ((0x25,), "navigation", True),
    "right": ((0x27,), "navigation", True),
    "pageup": ((0x21,), "navigation", True),
    "pagedown": ((0x22,), "navigation", True),
    "home": ((0x24,), "navigation", True),
    "end": ((0x23,), "navigation", True),
    "ctrl+home": ((0x11, 0x24), "navigation", True),
    "ctrl+end": ((0x11, 0x23), "navigation", True),
    # Safe browser navigation / zoom / history-restore shortcuts (v45+ instant command layer)
    "ctrl+tab": ((0x11, 0x09), "browser", False),
    "ctrl+shift+tab": ((0x11, 0x10, 0x09), "browser", False),
    "ctrl+t": ((0x11, 0x54), "browser", False),
    "ctrl+shift+t": ((0x11, 0x10, 0x54), "browser", False),
    "ctrl+h": ((0x11, 0x48), "browser", False),
    "ctrl+r": ((0x11, 0x52), "browser", False),
    "alt+left": ((0x12, 0x25), "browser", True),
    "alt+right": ((0x12, 0x27), "browser", True),
    "ctrl+=": ((0x11, 0xBB), "browser", False),
    "ctrl+-": ((0x11, 0xBD), "browser", False),
    "ctrl+0": ((0x11, 0x30), "browser", False),
    # Regular foreground window / tab control shortcuts (guarded against protected processes at runtime)
    "ctrl+w": ((0x11, 0x57), "window", False),
    "alt+tab": ((0x12, 0x09), "window", False),
    "alt+f4": ((0x12, 0x73), "window", False),
}

# Known foreground browser processes allowed for zero-model browser instant hotkeys (v45)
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
    }
)

# Generic browser queries that must resolve dynamically (running -> default -> discovered), NEVER hardcoded
GENERIC_BROWSER_QUERIES = frozenset(
    {
        "浏览器",
        "默认浏览器",
        "网页浏览器",
        "browser",
        "web browser",
        "default browser",
    }
)

_BROWSER_PROGID_MAP: Tuple[Tuple[str, str, str, str], ...] = (
    ("chrome", "chrome", "Google Chrome", "chrome.exe"),
    ("msedge", "edge", "Microsoft Edge", "msedge.exe"),
    ("edge", "edge", "Microsoft Edge", "msedge.exe"),
    ("firefox", "firefox", "Mozilla Firefox", "firefox.exe"),
    ("brave", "brave", "Brave", "brave.exe"),
    ("vivaldi", "vivaldi", "Vivaldi", "vivaldi.exe"),
    ("opera", "opera", "Opera", "opera.exe"),
    ("arc", "arc", "Arc", "arc.exe"),
    ("360chrome", "360chrome", "360极速浏览器", "360chrome.exe"),
    ("qqbrowser", "qqbrowser", "QQ浏览器", "qqbrowser.exe"),
)

_BROWSER_PROCESS_META: Dict[str, Tuple[str, str]] = {
    "chrome.exe": ("chrome", "Google Chrome"),
    "msedge.exe": ("edge", "Microsoft Edge"),
    "firefox.exe": ("firefox", "Mozilla Firefox"),
    "brave.exe": ("brave", "Brave"),
    "vivaldi.exe": ("vivaldi", "Vivaldi"),
    "opera.exe": ("opera", "Opera"),
    "arc.exe": ("arc", "Arc"),
    "360chrome.exe": ("360chrome", "360极速浏览器"),
    "360se.exe": ("360se", "360安全浏览器"),
    "qqbrowser.exe": ("qqbrowser", "QQ浏览器"),
}


def is_generic_browser_query(query: str) -> bool:
    """Return True when the user asked for a generic browser ('浏览器' / 'browser') rather than a specific brand."""
    raw = str(query or "").strip().lower()
    if not raw:
        return False
    compact = re.sub(r"\s+", " ", raw)
    if compact in GENERIC_BROWSER_QUERIES or re.sub(r"\s+", "", compact) in GENERIC_BROWSER_QUERIES:
        return True
    return False


def _browser_meta_from_prog_id(prog_id: str) -> Optional[Dict[str, str]]:
    clean = str(prog_id or "").strip()
    if not clean:
        return None
    low = clean.lower()
    for needle, canon, disp, proc in _BROWSER_PROGID_MAP:
        if needle in low:
            return {
                "canonical": canon,
                "display_name": disp,
                "process_name": proc,
                "prog_id": clean,
                "source": "system_default_browser",
            }
    # Unknown ProgId: derive a safe generic display label without hardcoding
    stem = re.sub(r"(?:htm|html|url|stable|beta|dev|nightly|[\.\-][0-9a-f]{4,})$", "", clean, flags=re.I).strip(" .-_")
    if stem:
        return {
            "canonical": stem.lower(),
            "display_name": stem,
            "process_name": "",
            "prog_id": clean,
            "source": "system_default_browser",
        }
    return None


def detect_default_browser(
    *,
    registry_reader: Optional[Callable[[], str]] = None,
) -> Optional[Dict[str, str]]:
    """Detect the system default HTTPS/HTTP browser safely (mockable via `registry_reader`)."""
    if registry_reader is not None:
        try:
            prog_id = str(registry_reader() or "").strip()
        except Exception:
            return None
        return _browser_meta_from_prog_id(prog_id)

    if os.name != "nt" or winreg is None:
        return None
    for scheme in ("https", "http"):
        sub = rf"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\{scheme}\UserChoice"
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, sub, 0, winreg.KEY_READ) as key:
                val, _ = winreg.QueryValueEx(key, "ProgId")
                meta = _browser_meta_from_prog_id(str(val or ""))
                if meta is not None:
                    return meta
        except OSError:
            continue
    return None


def resolve_generic_browser_target(
    *,
    live_windows: Sequence[Dict[str, Any]] = (),
    foreground_window: Optional[Dict[str, Any]] = None,
    app_entries: Sequence[Dict[str, Any]] = (),
    default_browser_provider: Optional[Callable[[], Optional[Dict[str, str]]]] = None,
) -> Optional[Dict[str, Any]]:
    """Dynamically resolve generic '浏览器'/'browser' to the active, running, default, or installed browser.

    Priority:
      1) Current foreground window if it is a known browser;
      2) Visible (preferring non-minimized) running browser window;
      3) System default browser (via `default_browser_provider`, never hardcoded);
      4) First browser discovered dynamically in `app_entries` (`AppIndex`).
    """
    def _from_window(w: Dict[str, Any], source: str) -> Dict[str, Any]:
        proc = str(w.get("process_name") or "").strip().lower().rsplit("\\", 1)[-1].rsplit("/", 1)[-1]
        proc_key = proc if proc.endswith(".exe") else f"{proc}.exe"
        canon, disp = _BROWSER_PROCESS_META.get(proc_key, (proc.removesuffix(".exe") or "browser", proc or "Browser"))
        return {
            "canonical": canon,
            "display_name": disp,
            "process_name": proc_key,
            "query": disp,
            "hwnd": int(w.get("hwnd") or 0),
            "title": str(w.get("title") or ""),
            "window": dict(w),
            "source": source,
        }

    # 1) Foreground browser window
    if isinstance(foreground_window, dict) and is_known_browser_window(foreground_window):
        if not is_protected_shell_window(foreground_window) and not is_self_parasite_window(foreground_window):
            return _from_window(foreground_window, "running_foreground_browser")

    # 2) Any running visible browser window (non-minimized preferred)
    running_browsers: List[Dict[str, Any]] = []
    for w in live_windows or ():
        if not isinstance(w, dict):
            continue
        if is_protected_shell_window(w) or is_self_parasite_window(w):
            continue
        if is_known_browser_window(w):
            running_browsers.append(w)
    if running_browsers:
        running_browsers.sort(key=lambda item: (1 if item.get("minimized") else 0))
        return _from_window(running_browsers[0], "running_browser_window")

    # 3) System default browser via provider
    if default_browser_provider is not None:
        try:
            default_meta = default_browser_provider()
        except Exception:
            default_meta = None
        if isinstance(default_meta, dict) and (default_meta.get("canonical") or default_meta.get("display_name")):
            canon = str(default_meta.get("canonical") or "").strip().lower()
            disp = str(default_meta.get("display_name") or canon).strip()
            proc = str(default_meta.get("process_name") or "").strip()
            return {
                "canonical": canon or disp.lower(),
                "display_name": disp,
                "process_name": proc,
                "query": disp or canon,
                "hwnd": 0,
                "title": "",
                "source": str(default_meta.get("source") or "system_default_browser"),
            }

    # 4) Dynamically discovered browser from AppIndex entries
    for ent in app_entries or ():
        if not isinstance(ent, dict):
            continue
        target = str(ent.get("target") or "").strip()
        stem = Path(target).stem.lower() if target else ""
        proc_key = f"{stem}.exe" if stem else ""
        name = str(ent.get("name") or "").strip()
        name_l = name.lower()
        if proc_key in _BROWSER_PROCESS_META:
            canon, disp = _BROWSER_PROCESS_META[proc_key]
            return {
                "canonical": canon,
                "display_name": name or disp,
                "process_name": proc_key,
                "query": name or disp,
                "hwnd": 0,
                "title": "",
                "source": "discovered_installed_browser",
            }
        for needle, canon, disp, proc in _BROWSER_PROGID_MAP:
            if needle in name_l:
                return {
                    "canonical": canon,
                    "display_name": name or disp,
                    "process_name": proc,
                    "query": name or disp,
                    "hwnd": 0,
                    "title": "",
                    "source": "discovered_installed_browser",
                }
    return None


def is_known_browser_window(win: Optional[Dict[str, Any]]) -> bool:
    """Return True strictly when `win` belongs to a known desktop web browser process."""
    if not isinstance(win, dict):
        return False
    proc = str(win.get("process_name") or "").strip().lower()
    if not proc:
        return False
    base = proc.rsplit("\\", 1)[-1].rsplit("/", 1)[-1]
    return base in KNOWN_BROWSER_PROCESSES

SAFE_HOTKEY_NAMES: Tuple[str, ...] = tuple(SAFE_HOTKEY_SPECS.keys())
QUICK_SAFE_HOTKEYS = frozenset(k for k in SAFE_HOTKEY_SPECS.keys() if k != "alt+f4")

# Regular foreground window/tab control shortcuts allowed on non-protected windows
WINDOW_CONTROL_HOTKEYS = frozenset(
    {
        "ctrl+w",
        "alt+tab",
        "alt+f4",
    }
)

# Explicitly blocked dangerous system / destructive shortcuts (always rejected)
DANGEROUS_HOTKEYS = frozenset(
    {
        "win+r",
        "win+l",
        "win+x",
        "win+d",
        "win+e",
        "win+tab",
        "win+pause",
        "ctrl+alt+delete",
        "ctrl+alt+end",
        "ctrl+shift+esc",
        "shift+delete",
        "alt+esc",
        "ctrl+q",
        "ctrl+shift+q",
    }
)

# Common editing / authoring apps that may carry unsaved work
EDITING_APP_PROCESSES = frozenset(
    {
        "notepad.exe",
        "notepad",
        "notepad++.exe",
        "notepad++",
        "code.exe",
        "code",
        "code - insiders.exe",
        "winword.exe",
        "excel.exe",
        "powerpnt.exe",
        "wps.exe",
        "et.exe",
        "wpp.exe",
        "obsidian.exe",
        "obsidian",
        "typora.exe",
        "sublime_text.exe",
        "devenv.exe",
        "pycharm64.exe",
        "idea64.exe",
        "wordpad.exe",
        "mspaint.exe",
        "photoshop.exe",
        "illustrator.exe",
        "premiere.exe",
        "cursor.exe",
        "windsurf.exe",
    }
)

_UNSAVED_TITLE_RE = re.compile(r"(?:\*|●|未保存|\bunsaved\b|\bmodified\b)", re.I)

# In-page ad / popup / floating-layer keywords that MUST NEVER trigger whole-window `close_window`
_AD_OR_POPUP_TARGET_RE = re.compile(
    r"(?:"
    r"弹出的?广告|弹窗广告|广告弹窗|开屏广告|插屏广告|悬浮广告|网页广告|广告|"
    r"弹窗|弹框|浮层|遮罩|蒙层|登录框|注册框|推广|横幅|通知|提示框|悬浮窗|遮挡|"
    r"\bcookies?\b|\bpop[\s\-]?ups?\b|\bmodals?\b|\bbanners?\b|\boverlays?\b|\btoasts?\b|"
    r"\badvert(?:isement)?s?\b|\bads?\b"
    r")",
    re.I,
)


def is_ad_or_popup_close_target(text: str) -> bool:
    """Return True when a close query/goal refers to an in-page ad, popup, overlay, banner, Cookie or login box."""
    clean = str(text or "").strip()
    if not clean:
        return False
    return bool(_AD_OR_POPUP_TARGET_RE.search(clean))


# Browser tab target keywords that MUST NEVER trigger whole-window `close_window`
_BROWSER_TAB_TARGET_RE = re.compile(
    r"(?:"
    r"标签页|网页标签|浏览器标签|"
    r"(?:上面的?|顶部的?|多余的?|当前的?|这个|那个|这几个|那几个|几个|多个|其他|其它|所有|全部|空白|新|左侧|右侧|左边|右边|前面|后面|后台)?标签(?!打印|编辑|管理|系统|纸)|"
    r"\b(?:browser\s+)?tabs?\b"
    r")",
    re.I,
)
_BROWSER_TAB_CLOSE_VERB_RE = re.compile(r"(?:关闭|关掉|关了|关上|清理|清掉|删掉|\bclose\b)", re.I)
_BROWSER_TAB_RESTORE_RE = re.compile(r"(?:恢复|还原|重新打开|重开|撤回关闭|撤销关闭|\breopen\b|\brestore\b)", re.I)
_BROWSER_TAB_NON_CLOSE_RE = re.compile(
    r"(?:新建|新开|打开新|开个新|开一个新|切到|切换到|切回|切换|下一个|上一个|\b(?:new|next|prev|previous|switch)\b)",
    re.I,
)


def is_browser_tab_close_target(text: str) -> bool:
    """Return True when a close query/goal refers to closing browser tab(s) rather than the whole window."""
    clean = str(text or "").strip()
    if not clean:
        return False
    if not _BROWSER_TAB_TARGET_RE.search(clean):
        return False
    if _BROWSER_TAB_RESTORE_RE.search(clean):
        return False
    if _BROWSER_TAB_NON_CLOSE_RE.search(clean) and not _BROWSER_TAB_CLOSE_VERB_RE.search(clean):
        return False
    return True


# Browser page / webpage close target keywords (closing a page on a browser means closing the tab, NEVER the whole browser)
_BROWSER_PAGE_TARGET_RE = re.compile(
    r"(?:"
    r"搜索结果页|搜索页|结果页|网页|当前页面|当前页|这个页面|那个页面|这一页|那一页|"
    r"刚才的?页面|刚才那个页面|刚打开的?页面|刚开的?页面|刚刚打开的?页面|刚打开的?页|刚才那页|页面|"
    r"\b(?:web\s*pages?|this\s+page|that\s+page|current\s+page|the\s+page|pages?)\b"
    r")",
    re.I,
)

# Explicit whole-browser close/quit/exit indicators (the ONLY case where closing a whole browser window is authorized)
_EXPLICIT_BROWSER_NAME_RE = re.compile(
    r"(?:"
    r"谷歌浏览器|google\s*chrome|\bchrome\b|微软浏览器|microsoft\s*edge|\bmsedge\b|\bedge\b|"
    r"火狐浏览器|火狐|\bfirefox\b|\bbrave\b|arc浏览器|\barc\b|\bopera\b|\bvivaldi\b|"
    r"360极速浏览器|360安全浏览器|360浏览器|qq浏览器|浏览器|\bbrowser\b"
    r")",
    re.I,
)
_EXPLICIT_WHOLE_QUALIFIER_RE = re.compile(
    r"(?:整个|整扇|全部|所有|退出|彻底关闭|\bentire\b|\bwhole\b|\bquit\b|\bexit\b)",
    re.I,
)
_BARE_CLOSE_CMD_RE = re.compile(
    r"^(?:那个|呃|嗯|请|请你|帮我|给我|麻烦|先|现在|马上|立刻|直接|\s)*"
    r"(?:关闭|关掉|关了|关上|关一下|close)(?:吧|呀|啊|呢|一下)?[。！!？?\s]*$",
    re.I,
)
_CLOSE_VERB_EXTRACT_RE = re.compile(
    r"^(?:那个|呃|嗯|请|请你|帮我|给我|麻烦|先|现在|马上|立刻|直接|\s)*"
    r"(?:"
    r"把(?P<q1>.{1,32}?)(?:整个|全部)?(?:关闭|关掉|关了|关上|退出)"
    r"|(?:关闭|关掉|关了|关上|退出)(?:一下)?(?:整个)?(?P<q2>.{1,32}?)"
    r"|(?:close|quit|exit)\s+(?:the\s+)?(?:entire\s+|whole\s+)?(?P<q3>.{1,32}?)"
    r")(?:吧|呀|啊|呢|一下)?[。！!？?\s]*$",
    re.I,
)


def is_explicit_whole_browser_close_request(text: str) -> bool:
    """Return True strictly when the user explicitly requests closing/exiting the whole browser window/app."""
    clean = str(text or "").strip()
    if not clean:
        return False
    if is_ad_or_popup_close_target(clean) or is_browser_tab_close_target(clean):
        return False
    has_browser_name = bool(_EXPLICIT_BROWSER_NAME_RE.search(clean))
    if not has_browser_name:
        return False
    # If the text mentions a page/tab noun, only allow whole-browser close if an explicit whole/exit qualifier is present
    if _BROWSER_PAGE_TARGET_RE.search(clean) and not _EXPLICIT_WHOLE_QUALIFIER_RE.search(clean):
        return False
    return True


def is_browser_page_close_target(text: str) -> bool:
    """Return True when a close query/goal refers to closing a web page (tab) rather than the whole browser."""
    clean = str(text or "").strip()
    if not clean:
        return False
    if is_explicit_whole_browser_close_request(clean):
        return False
    if not _BROWSER_PAGE_TARGET_RE.search(clean):
        return False
    if _BROWSER_TAB_RESTORE_RE.search(clean):
        return False
    if _BROWSER_TAB_NON_CLOSE_RE.search(clean) and not _BROWSER_TAB_CLOSE_VERB_RE.search(clean):
        return False
    return True


def _extract_close_target_core(text: str) -> Tuple[str, bool]:
    """Return `(core_target, is_bare_close)` by stripping leading/trailing close verbs."""
    clean = str(text or "").strip()
    if not clean:
        return "", True
    if _BARE_CLOSE_CMD_RE.fullmatch(clean):
        return "", True
    m = _CLOSE_VERB_EXTRACT_RE.fullmatch(clean)
    if m:
        core = (m.group("q1") or m.group("q2") or m.group("q3") or "").strip()
        return core, (not core)
    return clean, False


def _mentions_non_browser_app(text: str) -> bool:
    """Return True if `text` explicitly names a known non-browser application (e.g. 微信/记事本/画图)."""
    low = str(text or "").strip().lower()
    if not low:
        return False
    for canon, spec in SAFE_APP_SPECS.items():
        if canon in ("chrome", "edge"):
            continue
        for al in spec.get("aliases", ()):
            al_l = str(al).lower()
            if len(al_l) >= 2 and al_l in low:
                return True
    return False


def should_prefer_browser_tab_close(
    text: str,
    *,
    target_window: Optional[Dict[str, Any]] = None,
    foreground_window: Optional[Dict[str, Any]] = None,
    recent_window: Optional[Dict[str, Any]] = None,
) -> bool:
    """Return True when a close request MUST close a browser tab rather than closing the whole browser window.

    Rules:
      - Explicit whole-browser close/exit requests ("关掉整个谷歌浏览器", "退出浏览器", "关闭 Chrome") -> False.
      - Explicit browser tab targets ("关掉标签页", "多余的标签") -> True.
      - Explicit page/webpage targets ("关闭页面", "关掉这个页面", "关掉网页", "关闭搜索页") -> True on browser context.
      - Generic/singular-anaphoric close ("关掉它", "关掉刚才那个", "把刚才那个关了", "关了") when the target,
        foreground, or recent session window is a known browser -> True (never close the whole browser window!).
      - Non-browser windows (Notepad, Calculator, Paint, WeChat) and plural multi-window closes -> False.
    """
    clean = str(text or "").strip()
    if is_explicit_whole_browser_close_request(clean):
        return False
    if is_browser_tab_close_target(clean):
        return True

    if target_window is not None:
        in_browser = is_known_browser_window(target_window)
    else:
        in_browser = is_known_browser_window(foreground_window) or is_known_browser_window(recent_window)

    if is_browser_page_close_target(clean):
        if target_window is not None:
            return in_browser
        if in_browser:
            return True
        return not _mentions_non_browser_app(clean)

    if not in_browser:
        return False

    core, is_bare = _extract_close_target_core(clean)
    if is_bare or not core:
        return True

    # If the user explicitly asked to close a non-browser app while a browser happens to be in foreground, allow it
    if _mentions_non_browser_app(core):
        return False

    ana = parse_anaphoric_window_reference(core)
    if not ana["is_anaphoric"] and core != clean:
        ana = parse_anaphoric_window_reference(clean)
    if ana["is_anaphoric"] and not ana["plural"]:
        # Even "关掉它" / "关掉刚才那个" / "把刚才那个关了" / "关掉刚打开的" on a browser defaults to closing tab,
        # unless the user explicitly requested closing the entire window ("整个窗口"/"浏览器窗口").
        if "窗口" not in clean or "页面" in clean or "网页" in clean or "标签" in clean:
            return True
    return False


# Known tray-resident apps whose main window becomes `IsWindowVisible(hwnd) == False` when minimized to tray
TRAY_RESIDENT_APP_PROCESSES = frozenset(
    {
        "wechat.exe",
        "weixin.exe",
        "qq.exe",
        "tim.exe",
        "wxwork.exe",
        "dingtalk.exe",
        "dingtalklauncher.exe",
        "feishu.exe",
        "lark.exe",
        "telegram.exe",
        "discord.exe",
        "slack.exe",
        "teams.exe",
        "ms-teams.exe",
    }
)

WECHAT_APP_PROCESSES = frozenset({"wechat.exe", "weixin.exe"})
_WECHAT_WAKE_HOTKEY_CANON = "ctrl+alt+w"
_WECHAT_WAKE_HOTKEY_VKS: Tuple[int, ...] = (0x11, 0x12, 0x57)

_TRAY_BUTTON_NAME_HINTS: Dict[str, Tuple[str, ...]] = {
    "wechat.exe": ("微信", "WeChat", "Weixin"),
    "weixin.exe": ("微信", "WeChat", "Weixin"),
    "wxwork.exe": ("企业微信", "WXWork", "WeCom"),
    "qq.exe": ("QQ", "腾讯QQ"),
    "tim.exe": ("TIM", "QQ"),
    "dingtalk.exe": ("钉钉", "DingTalk"),
    "dingtalklauncher.exe": ("钉钉", "DingTalk"),
    "feishu.exe": ("飞书", "Feishu", "Lark"),
    "lark.exe": ("飞书", "Lark", "Feishu"),
    "telegram.exe": ("Telegram",),
    "discord.exe": ("Discord",),
    "slack.exe": ("Slack",),
    "teams.exe": ("Teams", "Microsoft Teams"),
    "ms-teams.exe": ("Teams", "Microsoft Teams"),
}

_TRAY_LOGIN_WINDOW_CLASSES = frozenset(
    {
        "wechatloginwndforpc",
        "wechatloginwnd",
        "wxloginwnd",
        "weixinloginwnd",
        "loginwnd",
        "txloginwnd",
    }
)

_TRAY_LOGIN_TITLE_RE = re.compile(
    r"(?:扫码登录|扫描二维码登录|手机微信扫码|微信登录|登录微信|qq登录|企业微信登录|钉钉登录|飞书登录|"
    r"\b(?:wechat|weixin|qq|lark|feishu|dingtalk|telegram|discord)\s*login\b|\bsign\s*in\b)",
    re.I,
)

_TRAY_IGNORED_CLASS_SUBSTRINGS: Tuple[str, ...] = (
    "trayiconmessagewindow",
    "wxtrayicon",
    "trayicon",
    "messagewindow",
    "hotplug",
    "displayicc",
    "powermessagewindow",
    "systemmessagewindow",
    "chrome_systemmessagewindow",
    "base_powermessagewindow",
    "statusbar",
    "tooltip",
    "msctfime",
    "gdi+ hook",
    "cicmarshal",
    "cef-osc-widget",
    "shadowwnd",
    "toast",
    "notifywnd",
    "msghelper",
    "savebits",
    "popupdropshadow",
    "qwindowpopup",
    "qwindowtool",
    "dummy",
)

_TRAY_IGNORED_TITLE_SUBSTRINGS: Tuple[str, ...] = (
    "trayiconmessagewindow",
    "wxtrayiconmessagewindow",
    "wxtrayicon",
    "messagewindow",
    "hotplug",
    "displayicc",
    "powermessagewindow",
    "systemmessagewindow",
    "msctfime",
    "gdi+ hook",
)

_TRAY_IGNORED_EXACT_NAMES = frozenset({"ime", "default ime"})

_QT5_QWINDOW_ICON_RE = re.compile(r"^qt\d+.*qwindowicon$", re.I)

_TRAY_MAIN_CLASS_EXACT_SCORES: Dict[str, int] = {
    "wechatmainwndforpc": 280,
    "weworkwindow": 260,
    "wxworkwindow": 260,
    "standardframe_dingtalk": 260,
    "dingtalkmainframe": 260,
    "txguifoundation": 220,
    "chrome_widgetwin_1": 180,
}


def _normalize_exe_basename(process_name: str) -> str:
    proc = str(process_name or "").strip().lower()
    if not proc:
        return ""
    base = proc.rsplit("\\", 1)[-1].rsplit("/", 1)[-1]
    if not base.endswith(".exe"):
        base = f"{base}.exe"
    return base


def is_tray_resident_process(process_name: str) -> bool:
    """Return True if `process_name` belongs to a known system-tray-resident desktop application."""
    base = _normalize_exe_basename(process_name)
    return bool(base and base in TRAY_RESIDENT_APP_PROCESSES)


def is_wechat_process(process_name: str) -> bool:
    """Return True strictly when `process_name` is WeChat 3.x (`WeChat.exe`) or WeChat 4.x (`Weixin.exe`)."""
    base = _normalize_exe_basename(process_name)
    return bool(base and base in WECHAT_APP_PROCESSES)


def build_tray_button_name_candidates(
    query: str = "",
    process_name: str = "",
    window_title: str = "",
) -> List[str]:
    """Build ordered system-tray button name keywords for UIA tray wakeup (e.g. ['微信', 'WeChat', 'Weixin'])."""
    raw_items: List[str] = []
    base = _normalize_exe_basename(process_name)
    if base and base in _TRAY_BUTTON_NAME_HINTS:
        raw_items.extend(_TRAY_BUTTON_NAME_HINTS[base])
    for candidate in (window_title, query):
        c = str(candidate or "").strip()
        if c:
            raw_items.append(c)
    if base:
        stem = base[:-4]
        if stem:
            raw_items.append(stem)
    out: List[str] = []
    seen: set[str] = set()
    for item in raw_items:
        clean = str(item or "").strip()
        if not clean:
            continue
        low = clean.lower()
        if low in seen:
            continue
        if len(clean) == 1 and clean.isascii():
            continue
        seen.add(low)
        out.append(clean)
    return out


def is_tray_login_window(win: Optional[Dict[str, Any]]) -> bool:
    """Return True when a hidden/top-level window is a login sub-window (e.g. `WeChatLoginWndForPC`)."""
    if not isinstance(win, dict):
        return False
    cls_l = str(win.get("class_name") or "").strip().lower()
    if cls_l:
        if cls_l in _TRAY_LOGIN_WINDOW_CLASSES:
            return True
        if "loginwnd" in cls_l or ("login" in cls_l and "main" not in cls_l):
            return True
    title = str(win.get("title") or "").strip()
    if title and _TRAY_LOGIN_TITLE_RE.search(title):
        return True
    return False


def is_tray_ignored_window(win: Optional[Dict[str, Any]]) -> bool:
    """Hard-exclude message-only, tray-icon helper, hotplug, IME, login, tool, and protected shell windows."""
    if not isinstance(win, dict):
        return True
    if is_protected_shell_window(win):
        return True
    if is_tray_login_window(win):
        return True

    ex_style = int(win.get("ex_style") or 0)
    if bool(win.get("is_tool_window", False)) or bool(ex_style & WS_EX_TOOLWINDOW_FLAG):
        return True

    cls_l = str(win.get("class_name") or "").strip().lower()
    title_l = str(win.get("title") or "").strip().lower()

    if cls_l:
        if (
            cls_l in _TRAY_IGNORED_EXACT_NAMES
            or cls_l.startswith("msctfime")
            or any(sub in cls_l for sub in _TRAY_IGNORED_CLASS_SUBSTRINGS)
        ):
            return True

    if title_l:
        if (
            title_l in _TRAY_IGNORED_EXACT_NAMES
            or title_l.startswith("msctfime")
            or any(sub in title_l for sub in _TRAY_IGNORED_TITLE_SUBSTRINGS)
        ):
            return True

    return False


def score_tray_hidden_main_window(
    win: Optional[Dict[str, Any]],
    *,
    query: str = "",
    process_name: str = "",
) -> int:
    """Score a hidden top-level window for L1.5 tray main-window wakeup.

    Returns -1 to hard-exclude tool windows, 0x0/tiny message windows, tray icon message windows
    (`Qt51514WxTrayIconMessageWindowClass`), system message / hotplug / IME / MSCTFIME windows,
    protected shell windows, and login sub-windows (`WeChatLoginWndForPC`).
    Higher positive scores indicate higher-confidence logged-in main windows (e.g. WeChat 4.x
    `Qt5*QWindowIcon` titled "微信", WeChat 3.x `WeChatMainWndForPC`, QQ/DingTalk/Feishu/WXWork).
    """
    if is_tray_ignored_window(win):
        return -1
    assert isinstance(win, dict)

    cls_raw = str(win.get("class_name") or "").strip()
    cls_l = cls_raw.lower()
    title = str(win.get("title") or "").strip()
    title_l = title.lower()

    # Check window dimensions: strictly reject 0x0 message windows & tiny non-minimized helper windows
    rect = win.get("rect")
    area_bonus = 0
    minimized = bool(win.get("minimized", False))
    if isinstance(rect, (tuple, list)) and len(rect) == 4:
        try:
            w = int(rect[2]) - int(rect[0])
            h = int(rect[3]) - int(rect[1])
        except (TypeError, ValueError):
            w, h = 0, 0
        if w <= 0 or h <= 0:
            return -1
        if not minimized and (w < 120 or h < 80):
            return -1
        if w >= 300 and h >= 200:
            area_bonus = 40
        elif w >= 160 and h >= 100:
            area_bonus = 20

    # Score known main window classes
    class_score = _TRAY_MAIN_CLASS_EXACT_SCORES.get(cls_l, 0)
    if class_score == 0 and cls_l and _QT5_QWINDOW_ICON_RE.fullmatch(cls_l):
        class_score = 220

    # Skip owned popup/child windows unless explicitly matching a known main window class
    owner_hwnd = int(win.get("owner_hwnd") or 0)
    if owner_hwnd > 0 and class_score < 200:
        return -1

    # Title match against target app aliases (e.g. "微信", "WeChat", "QQ", "企业微信", "钉钉", "飞书")
    title_score = 0
    title_matched = False
    if title_l:
        seed_terms: List[str] = []
        if query:
            seed_terms.extend(_expand_query_aliases(query))
        proc = str(process_name or win.get("process_name") or "").strip().lower()
        proc_base = _normalize_exe_basename(proc)
        if proc_base and proc_base in _TRAY_BUTTON_NAME_HINTS:
            seed_terms.extend(t.lower() for t in _TRAY_BUTTON_NAME_HINTS[proc_base])
        proc_stem = proc_base[:-4] if proc_base.endswith(".exe") else proc
        if proc_stem:
            seed_terms.extend(_expand_query_aliases(proc_stem))
        for term in dict.fromkeys(t for t in seed_terms if t):
            if title_l == term:
                title_score = max(title_score, 160)
                title_matched = True
            elif len(term) >= 2 and term in title_l:
                title_score = max(title_score, 120)
                title_matched = True
        if title_score == 0:
            title_score = 35

    synergy_bonus = 60 if (class_score >= 180 and title_matched) else 0
    total = class_score + title_score + synergy_bonus + area_bonus
    return total if total > 0 else -1


PAINT_APP_PROCESSES: frozenset[str] = frozenset(
    {
        "mspaint.exe",
        "mspaint",
        "paintstudio.view.exe",
        "paintdotnet.exe",
        "krita.exe",
        "gimp.exe",
        "gimp-2.10.exe",
        "gimp-3.0.exe",
        "sai.exe",
        "sai2.exe",
        "clipstudiopaint.exe",
        "medibangpaintpro.exe",
        "firealpaca.exe",
        "photoshop.exe",
        "sketchbook.exe",
        "inkscape.exe",
        "whiteboard.exe",
        "microsoft.whiteboard.exe",
        "excalidraw.exe",
    }
)

_PAINT_APP_HINT_RE = re.compile(
    r"(?:画图|画板|绘图|小画家|白板|画布|\bmspaint\b|\bpaint\b|\bkrita\b|\bgimp\b|\bphotoshop\b|\bwhiteboard\b|\bsketchbook\b|\bexcalidraw\b|\binkscape\b|\bcanvas\b)",
    re.I,
)

_DRAWING_INTENT_RE = re.compile(
    r"(?:"
    r"画(?:一只|一个|一幅|一张|一条|一朵|一棵|一座|一栋|一间|一颗|一片|一轮|一艘|一辆|一架|个人|个|只|幅|张|点|些|画|"
    r"老虎|猫|狗|猪|鸟|鱼|龙|马|熊|兔|花|树|太阳|月亮|星星|房子|汽车|人|头像|笑脸|爱心|"
    r"简笔画|素描|线条|轮廓|风景|图案|几何|形状|圆|方|三角|五角星|曲线|涂鸦|出来|一下|一画|给我看|看看|大|小)|"
    r"继续画|接着画|加几笔|补几笔|添几笔|加条纹|加胡须|"
    r"绘画|作画|素描|涂鸦|涂色|上色|上颜色|填色|描边|描线|勾线|简笔画|手绘|临摹|画画|"
    r"\b(?:draw|paint|sketch|doodle|illustrate|color\s+in)\b"
    r")",
    re.I,
)


def is_paint_app_window(win: Optional[Dict[str, Any]]) -> bool:
    """Return True when `win` belongs to Windows Paint or another recognized drawing/canvas app."""
    if not isinstance(win, dict):
        return False
    proc = str(win.get("process_name") or "").strip().lower()
    if proc:
        base = proc.rsplit("\\", 1)[-1].rsplit("/", 1)[-1]
        if base in PAINT_APP_PROCESSES:
            return True
    title = str(win.get("title") or "").strip()
    if title and _PAINT_APP_HINT_RE.search(title):
        # Avoid matching a web browser page that happens to mention "paint" unless it's a known paint app
        if not is_known_browser_window(win):
            return True
    return False


def is_paint_or_drawing_task(
    goal: str,
    *,
    app_hint: str = "",
    foreground_window: Optional[Dict[str, Any]] = None,
) -> bool:
    """Return True for low-risk creative drawing/painting tasks eligible for a relaxed step/round budget.

    Strictly returns False whenever any high-risk keyword is present in `goal`, or when there is no
    recognized Paint/drawing app context (foreground window, `app_hint`, or explicit goal target).
    """
    clean_goal = str(goal or "").strip()
    if not clean_goal:
        return False
    if detect_high_risk_click(clean_goal)[0]:
        return False
    if not _DRAWING_INTENT_RE.search(clean_goal):
        return False
    if is_paint_app_window(foreground_window):
        return True
    if app_hint and _PAINT_APP_HINT_RE.search(str(app_hint)):
        return True
    if _PAINT_APP_HINT_RE.search(clean_goal):
        return True
    return False


def has_unsaved_window_indicator(win: Optional[Dict[str, Any]]) -> bool:
    """Return True when a window title clearly signals unsaved edits (e.g. `*`, `未保存`, `unsaved`)."""
    if not isinstance(win, dict):
        return False
    title = str(win.get("title") or "").strip()
    if not title:
        return False
    return bool(_UNSAVED_TITLE_RE.search(title))


def is_editing_app_window(win: Optional[Dict[str, Any]]) -> bool:
    """Return True when `win` belongs to a known document/code/media editing application."""
    if not isinstance(win, dict):
        return False
    proc = str(win.get("process_name") or "").strip().lower()
    if proc:
        base = proc.rsplit("\\", 1)[-1].rsplit("/", 1)[-1]
        if base in EDITING_APP_PROCESSES:
            return True
    title = str(win.get("title") or "").strip().lower()
    if any(tok in title for tok in ("记事本", "notepad", "visual studio code", "microsoft word", "microsoft excel", "wps")):
        return True
    return False


def classify_close_window_risk(
    win: Optional[Dict[str, Any]],
    *,
    explicit_user_request: bool = True,
    agent_opened: bool = False,
    target_explicitly_mentioned: bool = True,
) -> Tuple[bool, str]:
    """Graded confirmation classifier for `desktop_close_window`.

    Returns `(requires_confirmation, reason_code)`:
      - Unsaved edit marker in title (`*` / `未保存` / `unsaved` / `●`) -> ALWAYS confirm.
      - Agent-opened window in current session (without unsaved marker) -> direct execute (zero confirm).
      - Regular browsing / read-only window + explicit user close request -> direct execute (zero confirm).
      - Unmentioned / unrelated editing app -> confirm.
    """
    if has_unsaved_window_indicator(win):
        return True, "unsaved_edits"
    if agent_opened and explicit_user_request:
        return False, "agent_opened_recent"
    editing = is_editing_app_window(win)
    if not editing and explicit_user_request:
        return False, "safe_readonly_or_browser"
    if editing and (not explicit_user_request or not target_explicitly_mentioned):
        return True, "unmentioned_editing_app"
    if not explicit_user_request:
        return True, "unmentioned_window"
    return False, "explicit_clean_window"

_HOTKEY_TOKEN_ALIASES: Dict[str, str] = {
    "control": "ctrl",
    "lctrl": "ctrl",
    "rctrl": "ctrl",
    "menu": "alt",
    "lalt": "alt",
    "ralt": "alt",
    "lshift": "shift",
    "rshift": "shift",
    "windows": "win",
    "lwin": "win",
    "rwin": "win",
    "meta": "win",
    "super": "win",
    "cmd": "win",
    "return": "enter",
    "escape": "esc",
    "del": "delete",
    "pgup": "pageup",
    "page_up": "pageup",
    "prior": "pageup",
    "pgdn": "pagedown",
    "page_down": "pagedown",
    "next": "pagedown",
    "play_pause": "media_play_pause",
    "media_play": "media_play_pause",
    "playpause": "media_play_pause",
    "next_track": "media_next",
    "media_next_track": "media_next",
    "prev_track": "media_prev",
    "previous_track": "media_prev",
    "media_prev_track": "media_prev",
    "media_previous": "media_prev",
    "vol_up": "volume_up",
    "vol_down": "volume_down",
    "vol_mute": "volume_mute",
    "mute": "volume_mute",
    "arrow_up": "up",
    "arrow_down": "down",
    "arrow_left": "left",
    "arrow_right": "right",
    "back": "backspace",
    "plus": "=",
    "equal": "=",
    "equals": "=",
    "minus": "-",
    "dash": "-",
    "hyphen": "-",
}

_MODIFIER_ORDER: Tuple[str, ...] = ("ctrl", "alt", "shift", "win")

WINDOW_ACTIONS: Tuple[str, ...] = (
    "minimize",
    "maximize",
    "restore",
    "snap_left",
    "snap_right",
    "center",
    "show_desktop",
    "shrink",
    "enlarge",
    "resize",
)

_WINDOW_ACTION_LABELS: Dict[str, str] = {
    "minimize": "最小化",
    "maximize": "最大化",
    "restore": "还原",
    "snap_left": "左半屏",
    "snap_right": "右半屏",
    "center": "屏幕居中",
    "show_desktop": "显示桌面",
    "shrink": "缩小",
    "enlarge": "放大",
    "resize": "调整大小",
}

_WINDOW_ACTION_ALIASES: Dict[str, str] = {
    "minimize": "minimize",
    "min": "minimize",
    "最小化": "minimize",
    "收起": "minimize",
    "maximize": "maximize",
    "max": "maximize",
    "最大化": "maximize",
    "全屏放大": "maximize",
    "restore": "restore",
    "还原": "restore",
    "恢复": "restore",
    "snap_left": "snap_left",
    "left": "snap_left",
    "左半屏": "snap_left",
    "左分屏": "snap_left",
    "靠左分屏": "snap_left",
    "snap_right": "snap_right",
    "right": "snap_right",
    "右半屏": "snap_right",
    "右分屏": "snap_right",
    "靠右分屏": "snap_right",
    "center": "center",
    "居中": "center",
    "屏幕居中": "center",
    "show_desktop": "show_desktop",
    "desktop": "show_desktop",
    "显示桌面": "show_desktop",
    "全部最小化": "show_desktop",
    "最小化全部": "show_desktop",
    "shrink": "shrink",
    "smaller": "shrink",
    "scale_down": "shrink",
    "zoom_out": "shrink",
    "缩小": "shrink",
    "缩小一点": "shrink",
    "缩小点": "shrink",
    "变小": "shrink",
    "变小一点": "shrink",
    "小一点": "shrink",
    "把框缩小": "shrink",
    "框缩小": "shrink",
    "框缩小一点": "shrink",
    "框缩小点": "shrink",
    "把框变小": "shrink",
    "把框变小一点": "shrink",
    "框变小": "shrink",
    "框小一点": "shrink",
    "把窗缩小": "shrink",
    "窗缩小": "shrink",
    "把界面缩小": "shrink",
    "界面缩小": "shrink",
    "把窗口缩小": "shrink",
    "窗口缩小": "shrink",
    "enlarge": "enlarge",
    "bigger": "enlarge",
    "larger": "enlarge",
    "grow": "enlarge",
    "scale_up": "enlarge",
    "zoom_in": "enlarge",
    "放大": "enlarge",
    "放大一点": "enlarge",
    "放大点": "enlarge",
    "变大": "enlarge",
    "变大一点": "enlarge",
    "大一点": "enlarge",
    "把框放大": "enlarge",
    "框放大": "enlarge",
    "框放大一点": "enlarge",
    "框放大点": "enlarge",
    "把框变大": "enlarge",
    "把框变大一点": "enlarge",
    "框变大": "enlarge",
    "框大一点": "enlarge",
    "把窗放大": "enlarge",
    "窗放大": "enlarge",
    "把界面放大": "enlarge",
    "界面放大": "enlarge",
    "把窗口放大": "enlarge",
    "窗口放大": "enlarge",
    "resize": "resize",
    "scale": "resize",
    "set_size": "resize",
    "调整大小": "resize",
    "改大小": "resize",
    "调整尺寸": "resize",
    "缩放": "resize",
}


def local_desktop_control_config_path() -> Optional[Path]:
    root = (os.environ.get("LOCALAPPDATA") or "").strip()
    return Path(root) / "Orca Voice Companion" / "desktop-control.json" if root else None


# ── Safety Blocklists & Protected Targets ────────────────────────────────────────

# Explicitly forbidden destructive / shell / admin commands for desktop_open_app
DANGEROUS_APP_TOKENS = frozenset(
    {
        "format",
        "diskpart",
        "shutdown",
        "reboot",
        "restart",
        "logoff",
        "regedit",
        "reg",
        "bcdedit",
        "del",
        "erase",
        "rd",
        "rmdir",
        "rm",
        "powershell",
        "pwsh",
        "cmd",
        "wscript",
        "cscript",
        "mshta",
        "certutil",
        "bitsadmin",
        "netsh",
        "sc",
        "schtasks",
        "taskkill",
        "tskill",
        "wmic",
        "icacls",
        "takeown",
        "cipher",
        "vssadmin",
        "sfc",
        "dism",
        "bash",
        "sh",
        "wsl",
        "rundll32",
        "regsvr32",
        "msiexec",
        "net",
        "net1",
        "attrib",
        "mountvol",
        "chkdsk",
        "fsutil",
        "bootrec",
    }
)

# Shell metacharacters / command injection patterns strictly blocked in app_name
SHELL_INJECTION_RE = re.compile(
    r"(?:[;&|`$><\r\n]|&&|\|\||\$\(|%COMSPEC%|/c\b|-enc(?:odedcommand)?\b|"
    r"\biex\b|invoke-expression|start-process|\.\.[\\/]|^\\\\)",
    re.I,
)

# Forbidden script extensions that must never be launched by desktop_open_app
FORBIDDEN_EXTENSIONS = frozenset(
    {".bat", ".cmd", ".ps1", ".psm1", ".vbs", ".vbe", ".js", ".jse", ".wsf", ".wsh", ".hta", ".scr", ".msi", ".reg", ".com", ".pif"}
)

# Critical system & self processes that MUST NEVER be closed via desktop_close_window
PROTECTED_CLOSE_PROCESSES = frozenset(
    {
        "orca.exe",
        "breeze-server.exe",
        "csrss.exe",
        "wininit.exe",
        "winlogon.exe",
        "lsass.exe",
        "services.exe",
        "smss.exe",
        "dwm.exe",
        "svchost.exe",
        "system",
        "ntoskrnl.exe",
        "registry",
        "shellexperiencehost.exe",
        "startmenuexperiencehost.exe",
        "searchhost.exe",
        "searchapp.exe",
        "taskhostw.exe",
        "sihost.exe",
        "ctfmon.exe",
        "fontdrvhost.exe",
        "runtimebroker.exe",
        "applicationframehost.exe",
        "textinputhost.exe",
        "lockapp.exe",
        "securityhealthsystray.exe",
    }
)

# Desktop / taskbar shell window classes protected from both focus hijacking and closing
PROTECTED_SHELL_CLASSES = frozenset(
    {
        "progman",
        "workerw",
        "shell_traywnd",
        "shell_secondarytraywnd",
        "traynotifywnd",
        "statusbarwnd",
        "cef-osc-widget",
        "qt51514wxtrayiconmessagewindowclass",
        "windows.ui.core.corewindow",
        "dv2controlhost",
        "ms_candidateswindow",
    }
)

PROTECTED_SHELL_TITLES = frozenset(
    {
        "program manager",
        "windows input experience",
        "microsoft text input application",
        "statusbarwnd",
        "traynotifywnd",
        "cef-osc-widget",
        "start",
        "开始",
        "任务栏",
        "desktop",
        "桌面",
    }
)

WIDGET_WINDOW_CLASSES = frozenset(
    {
        "statusbarwnd",
        "traynotifywnd",
        "shell_traywnd",
        "shell_secondarytraywnd",
        "progman",
        "workerw",
        "cef-osc-widget",
        "qt51514wxtrayiconmessagewindowclass",
        "tooltips_class32",
        "ime",
        "msctfime ui",
    }
)

WIDGET_WINDOW_CLASS_SUBSTRINGS: Tuple[str, ...] = (
    "trayiconmessagewindowclass",
    "cef-osc-widget",
    "statusbarwnd",
)

MIN_BUSINESS_WINDOW_WIDTH = 220
MIN_BUSINESS_WINDOW_HEIGHT = 140
WS_EX_TOOLWINDOW_FLAG = 0x00000080

# Built-in safe application alias map: canonical key -> metadata
SAFE_APP_SPECS: Dict[str, Dict[str, Any]] = {
    "chrome": {
        "aliases": ("chrome", "google chrome", "谷歌浏览器", "谷歌"),
        "exes": ("chrome.exe",),
        "shortcut_hints": ("google chrome", "chrome"),
        "known_paths": (
            r"%PROGRAMFILES%\Google\Chrome\Application\chrome.exe",
            r"%PROGRAMFILES(X86)%\Google\Chrome\Application\chrome.exe",
            r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe",
        ),
        "display_name": "Google Chrome",
    },
    "edge": {
        "aliases": ("edge", "msedge", "microsoft edge", "微软浏览器"),
        "exes": ("msedge.exe",),
        "shortcut_hints": ("microsoft edge", "edge"),
        "known_paths": (
            r"%PROGRAMFILES(X86)%\Microsoft\Edge\Application\msedge.exe",
            r"%PROGRAMFILES%\Microsoft\Edge\Application\msedge.exe",
        ),
        "display_name": "Microsoft Edge",
    },
    "notepad": {
        "aliases": ("notepad", "记事本"),
        "exes": ("notepad.exe",),
        "shortcut_hints": ("notepad", "记事本"),
        "known_paths": (r"%WINDIR%\System32\notepad.exe",),
        "display_name": "记事本",
    },
    "calc": {
        "aliases": ("calc", "calculator", "计算器"),
        "exes": ("calc.exe",),
        "shortcut_hints": ("calculator", "计算器"),
        "known_paths": (r"%WINDIR%\System32\calc.exe",),
        "display_name": "计算器",
    },
    "explorer": {
        "aliases": ("explorer", "文件资源管理器", "资源管理器", "我的电脑", "此电脑"),
        "exes": ("explorer.exe",),
        "shortcut_hints": ("file explorer", "文件资源管理器"),
        "known_paths": (r"%WINDIR%\explorer.exe",),
        "display_name": "文件资源管理器",
    },
    "vscode": {
        "aliases": ("vscode", "code", "vs code", "visual studio code"),
        "exes": ("Code.exe",),
        "shortcut_hints": ("visual studio code", "vscode"),
        "known_paths": (
            r"%LOCALAPPDATA%\Programs\Microsoft VS Code\Code.exe",
            r"%PROGRAMFILES%\Microsoft VS Code\Code.exe",
        ),
        "display_name": "Visual Studio Code",
    },
    "wechat": {
        "aliases": ("wechat", "weixin", "微信"),
        "exes": ("Weixin.exe", "WeChat.exe"),
        "shortcut_hints": ("weixin", "wechat", "微信"),
        "known_paths": (
            r"%PROGRAMFILES%\Tencent\Weixin\Weixin.exe",
            r"%PROGRAMFILES%\Tencent\WeChat\WeChat.exe",
            r"%PROGRAMFILES(X86)%\Tencent\WeChat\WeChat.exe",
        ),
        "display_name": "微信",
    },
    "wxwork": {
        "aliases": ("wxwork", "wecom", "企业微信", "企微"),
        "exes": ("WXWork.exe",),
        "shortcut_hints": ("wxwork", "企业微信", "wecom"),
        "known_paths": (
            r"%PROGRAMFILES(X86)%\WXWork\WXWork.exe",
            r"%PROGRAMFILES%\WXWork\WXWork.exe",
        ),
        "display_name": "企业微信",
    },
    "qq": {
        "aliases": ("qq", "腾讯qq"),
        "exes": ("QQ.exe",),
        "shortcut_hints": ("qq", "腾讯qq"),
        "known_paths": (
            r"%PROGRAMFILES%\Tencent\QQNT\QQ.exe",
            r"%PROGRAMFILES(X86)%\Tencent\QQ\Bin\QQ.exe",
        ),
        "display_name": "QQ",
    },
    "feishu": {
        "aliases": ("feishu", "lark", "飞书"),
        "exes": ("Feishu.exe", "Lark.exe"),
        "shortcut_hints": ("feishu", "飞书", "lark"),
        "known_paths": (
            r"%LOCALAPPDATA%\Feishu\Feishu.exe",
            r"%PROGRAMFILES%\Feishu\Feishu.exe",
        ),
        "display_name": "飞书",
    },
    "dingtalk": {
        "aliases": ("dingtalk", "钉钉"),
        "exes": ("DingTalkLauncher.exe", "DingTalk.exe"),
        "shortcut_hints": ("dingtalk", "钉钉"),
        "known_paths": (
            r"%PROGRAMFILES(X86)%\DingDing\DingtalkLauncher.exe",
            r"%PROGRAMFILES%\DingDing\DingtalkLauncher.exe",
        ),
        "display_name": "钉钉",
    },
    "notion": {
        "aliases": ("notion",),
        "exes": ("Notion.exe",),
        "shortcut_hints": ("notion",),
        "known_paths": (r"%LOCALAPPDATA%\Programs\Notion\Notion.exe",),
        "display_name": "Notion",
    },
    "obsidian": {
        "aliases": ("obsidian",),
        "exes": ("Obsidian.exe",),
        "shortcut_hints": ("obsidian",),
        "known_paths": (
            r"%LOCALAPPDATA%\Programs\obsidian\Obsidian.exe",
            r"%LOCALAPPDATA%\Obsidian\Obsidian.exe",
        ),
        "display_name": "Obsidian",
    },
    "settings": {
        "aliases": ("settings", "windows settings", "系统设置", "设置"),
        "uri": "ms-settings:",
        "exes": (),
        "shortcut_hints": (),
        "known_paths": (),
        "display_name": "Windows 设置",
    },
    "taskmgr": {
        "aliases": ("taskmgr", "task manager", "任务管理器"),
        "exes": ("Taskmgr.exe",),
        "shortcut_hints": ("task manager", "任务管理器"),
        "known_paths": (r"%WINDIR%\System32\Taskmgr.exe",),
        "display_name": "任务管理器",
    },
    "orca": {
        "aliases": ("orca", "欧卡"),
        "exes": ("Orca.exe",),
        "shortcut_hints": ("orca",),
        "known_paths": (
            r"%LOCALAPPDATA%\Programs\orca\Orca.exe",
            r"%PROGRAMFILES%\Orca\Orca.exe",
        ),
        "display_name": "Orca",
    },
    "qqmusic": {
        "aliases": ("qqmusic", "qq music", "qq音乐", "qq 音乐", "腾讯音乐"),
        "exes": ("QQMusic.exe",),
        "shortcut_hints": ("qq音乐", "qqmusic", "qq music"),
        "known_paths": (
            r"%PROGRAMFILES(X86)%\Tencent\QQMusic\QQMusic.exe",
            r"%PROGRAMFILES%\Tencent\QQMusic\QQMusic.exe",
            r"%LOCALAPPDATA%\Tencent\QQMusic\QQMusic.exe",
        ),
        "display_name": "QQ音乐",
    },
    "cloudmusic": {
        "aliases": ("cloudmusic", "netease cloud music", "netease music", "网易云音乐", "网易云"),
        "exes": ("cloudmusic.exe",),
        "shortcut_hints": ("网易云音乐", "cloudmusic", "netease cloud music"),
        "known_paths": (
            r"%PROGRAMFILES(X86)%\Netease\CloudMusic\cloudmusic.exe",
            r"%PROGRAMFILES%\Netease\CloudMusic\cloudmusic.exe",
            r"%LOCALAPPDATA%\Netease\CloudMusic\cloudmusic.exe",
        ),
        "display_name": "网易云音乐",
    },
    "bilibili": {
        "aliases": ("bilibili", "b站", "哔哩哔哩", "bili"),
        "exes": ("哔哩哔哩.exe", "bilibili.exe"),
        "shortcut_hints": ("哔哩哔哩", "bilibili", "b站"),
        "known_paths": (
            r"%PROGRAMFILES%\bilibili\哔哩哔哩.exe",
            r"%PROGRAMFILES(X86)%\bilibili\哔哩哔哩.exe",
            r"%LOCALAPPDATA%\Programs\bilibili\哔哩哔哩.exe",
        ),
        "display_name": "哔哩哔哩",
    },
    "wps": {
        "aliases": ("wps", "wps office", "金山文档", "wps文字", "wps表格"),
        "exes": ("ksolaunch.exe", "wps.exe"),
        "shortcut_hints": ("wps office", "wps"),
        "known_paths": (
            r"%LOCALAPPDATA%\Kingsoft\WPS Office\ksolaunch.exe",
            r"%PROGRAMFILES(X86)%\Kingsoft\WPS Office\ksolaunch.exe",
            r"%PROGRAMFILES%\Kingsoft\WPS Office\ksolaunch.exe",
        ),
        "display_name": "WPS Office",
    },
    "steam": {
        "aliases": ("steam", "蒸汽平台"),
        "exes": ("steam.exe",),
        "shortcut_hints": ("steam",),
        "known_paths": (
            r"%PROGRAMFILES(X86)%\Steam\steam.exe",
            r"%PROGRAMFILES%\Steam\steam.exe",
        ),
        "display_name": "Steam",
    },
    "discord": {
        "aliases": ("discord",),
        "exes": ("Discord.exe",),
        "shortcut_hints": ("discord",),
        "known_paths": (
            r"%LOCALAPPDATA%\Discord\Discord.exe",
        ),
        "display_name": "Discord",
    },
    "telegram": {
        "aliases": ("telegram", "tg", "电报", "telegram desktop"),
        "exes": ("Telegram.exe",),
        "shortcut_hints": ("telegram", "telegram desktop"),
        "known_paths": (
            r"%APPDATA%\Telegram Desktop\Telegram.exe",
            r"%LOCALAPPDATA%\Telegram Desktop\Telegram.exe",
            r"%PROGRAMFILES%\Telegram Desktop\Telegram.exe",
        ),
        "display_name": "Telegram",
    },
    "spotify": {
        "aliases": ("spotify", "声田"),
        "exes": ("Spotify.exe",),
        "shortcut_hints": ("spotify",),
        "known_paths": (
            r"%APPDATA%\Spotify\Spotify.exe",
            r"%LOCALAPPDATA%\Microsoft\WindowsApps\Spotify.exe",
        ),
        "display_name": "Spotify",
    },
    "typora": {
        "aliases": ("typora",),
        "exes": ("Typora.exe",),
        "shortcut_hints": ("typora",),
        "known_paths": (
            r"%PROGRAMFILES%\Typora\Typora.exe",
            r"%PROGRAMFILES(X86)%\Typora\Typora.exe",
            r"%LOCALAPPDATA%\Programs\Typora\Typora.exe",
        ),
        "display_name": "Typora",
    },
    "cursor": {
        "aliases": ("cursor", "cursor ide"),
        "exes": ("Cursor.exe",),
        "shortcut_hints": ("cursor",),
        "known_paths": (
            r"%LOCALAPPDATA%\Programs\cursor\Cursor.exe",
            r"%PROGRAMFILES%\Cursor\Cursor.exe",
        ),
        "display_name": "Cursor",
    },
    "amap": {
        "aliases": ("高德地图", "amap"),
        "exes": ("Amap.exe",),
        "shortcut_hints": ("高德地图", "amap"),
        "known_paths": (),
        "display_name": "高德地图",
    },
    "baidumap": {
        "aliases": ("百度地图", "baidumap"),
        "exes": ("BaiduMap.exe",),
        "shortcut_hints": ("百度地图", "baidumap"),
        "known_paths": (),
        "display_name": "百度地图",
    },
}

_ALIAS_TO_CANONICAL: Dict[str, str] = {}
for _canon, _spec in SAFE_APP_SPECS.items():
    for _al in _spec.get("aliases", ()):
        _ALIAS_TO_CANONICAL[_al.lower()] = _canon

# Search engine URL templates
SEARCH_ENGINES: Dict[str, Tuple[str, str]] = {
    "google": ("https://www.google.com/search?q={q_plus}", "Google"),
    "bing": ("https://www.bing.com/search?q={q_plus}", "Bing"),
    "baidu": ("https://www.baidu.com/s?wd={q_plus}", "百度"),
    "github": ("https://github.com/search?q={q_plus}", "GitHub"),
    "bilibili": ("https://search.bilibili.com/all?keyword={q_plus}", "Bilibili"),
    "youtube": ("https://www.youtube.com/results?search_query={q_plus}", "YouTube"),
    "zhihu": ("https://www.zhihu.com/search?type=content&q={q_plus}", "知乎"),
    "douyin": ("https://www.douyin.com/search/{q_path}", "抖音"),
}

_SEARCH_ENGINE_ALIASES: Dict[str, str] = {
    "google": "google",
    "谷歌": "google",
    "bing": "bing",
    "必应": "bing",
    "baidu": "baidu",
    "百度": "baidu",
    "github": "github",
    "bilibili": "bilibili",
    "b站": "bilibili",
    "哔哩哔哩": "bilibili",
    "youtube": "youtube",
    "油管": "youtube",
    "zhihu": "zhihu",
    "知乎": "zhihu",
    "douyin": "douyin",
    "抖音": "douyin",
}

# Window query fuzzy aliases (e.g. Chinese app name -> process/title hints)
WINDOW_QUERY_ALIASES: Dict[str, Tuple[str, ...]] = {
    "微信": ("weixin", "wechat", "微信"),
    "wechat": ("weixin", "wechat", "微信"),
    "weixin": ("weixin", "wechat", "微信"),
    "企业微信": ("wxwork", "企业微信", "wecom"),
    "企微": ("wxwork", "企业微信", "wecom"),
    "wxwork": ("wxwork", "企业微信", "wecom"),
    "谷歌浏览器": ("chrome", "google chrome"),
    "chrome": ("chrome", "google chrome"),
    "微软浏览器": ("msedge", "edge"),
    "edge": ("msedge", "edge"),
    "记事本": ("notepad", "记事本"),
    "notepad": ("notepad", "记事本"),
    "计算器": ("calc", "calculator", "计算器"),
    "vscode": ("code", "visual studio code", "vscode"),
    "飞书": ("feishu", "lark", "飞书"),
    "钉钉": ("dingtalk", "钉钉"),
    "资源管理器": ("explorer", "文件资源管理器"),
    "任务管理器": ("taskmgr", "任务管理器"),
    "欧卡": ("orca",),
    "qq音乐": ("qqmusic", "qq音乐", "qq 音乐"),
    "qqmusic": ("qqmusic", "qq音乐", "qq 音乐"),
    "qq 音乐": ("qqmusic", "qq音乐", "qq 音乐"),
    "腾讯音乐": ("qqmusic", "qq音乐", "qq 音乐"),
    "网易云音乐": ("cloudmusic", "网易云音乐", "网易云"),
    "网易云": ("cloudmusic", "网易云音乐", "网易云"),
    "cloudmusic": ("cloudmusic", "网易云音乐", "网易云"),
    "b站": ("bilibili", "哔哩哔哩", "b站"),
    "哔哩哔哩": ("bilibili", "哔哩哔哩", "b站"),
    "bilibili": ("bilibili", "哔哩哔哩", "b站"),
    "wps": ("wps", "ksolaunch", "wps office"),
    "wps office": ("wps", "ksolaunch", "wps office"),
    "steam": ("steam",),
    "discord": ("discord",),
    "telegram": ("telegram",),
    "tg": ("telegram",),
    "电报": ("telegram",),
    "spotify": ("spotify",),
    "typora": ("typora",),
    "高德地图": ("amap", "高德地图"),
    "amap": ("amap", "高德地图"),
    "百度地图": ("baidumap", "百度地图"),
    "baidumap": ("baidumap", "百度地图"),
    "cursor": ("cursor",),
    "qq": ("qq", "腾讯qq"),
    "腾讯qq": ("qq", "腾讯qq"),
    "obsidian": ("obsidian",),
    "notion": ("notion",),
}


def build_quick_desktop_action_tool_declaration() -> Dict[str, Any]:
    """Return the ultra-slim Gemini Live Cerebellum fast-track declaration (Arch E2, D4-budget safe)."""
    return {
        "name": QUICK_DESKTOP_ACTION_TOOL_NAME,
        "description": (
            "【小脑快轨·<1s单步低风险直达】免外部视觉模型直执行："
            "open_app/focus_window/close_window(严禁对广告/弹窗/标签页及浏览器内泛指关掉它用;仅明确关整个浏览器时用)/"
            "web_search/scroll/hotkey(白名单安全键如ctrl+shift+t/ctrl+h/esc/ctrl+w)/"
            "annotate(circle/box/arrow/path/text/clear)/click(明确低风险坐标)。"
            "多步探索/调研/浏览器关标签点×/画图用operate_desktop。"
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING", "enum": list(QUICK_DESKTOP_SUPPORTED_ACTIONS)},
                "target": {"type": "STRING", "description": "应用/窗口/搜索词/快捷键/点击说明"},
                "kind": {"type": "STRING", "description": "annotate类型或click键"},
                "engine": {"type": "STRING", "description": "搜索引擎"},
                "direction": {"type": "STRING", "description": "scroll方向down/up"},
                "delta": {"type": "INTEGER", "description": "滚轮增量"},
                "x": {"type": "NUMBER", "description": "0-1000 X/X1/CX"},
                "y": {"type": "NUMBER", "description": "0-1000 Y/Y1/CY"},
                "x2": {"type": "NUMBER", "description": "0-1000 X2"},
                "y2": {"type": "NUMBER", "description": "0-1000 Y2"},
                "radius": {"type": "NUMBER", "description": "圆半径"},
                "points": {"type": "ARRAY", "items": {"type": "ARRAY", "items": {"type": "NUMBER"}}},
                "text": {"type": "STRING", "description": "标注文字（纯图形标注可留空，勿填英文调试字）"},
                "color": {"type": "STRING", "description": "标注色"},
                "stay": {"type": "STRING", "description": "short/long/keep"},
                "scope": {"type": "STRING", "description": "window/screen"},
                "confirmed": {"type": "BOOLEAN"},
                "confirmation_token": {"type": "STRING"},
                "selection_token": {"type": "STRING"},
                "window_index": {"type": "INTEGER"},
                "hwnd": {"type": "INTEGER"},
            },
            "required": ["action"],
        },
    }


def build_desktop_tool_declarations() -> List[Dict[str, Any]]:
    """Return the 9 Gemini Live native Function Calling declarations for fast-hand Computer Use."""
    return [
        {
            "name": "desktop_open_app",
            "description": (
                "【低风险直做】快速打开本机常用桌面应用（如 chrome/edge/notepad/calc/explorer/vscode/"
                "wechat/weixin/qq/qqmusic/QQ音乐/cloudmusic/网易云音乐/bilibili/B站/wps/steam/discord/"
                "telegram/spotify/typora/cursor/feishu/dingtalk/notion/obsidian/settings/taskmgr/orca 等）。"
                "结合安全别名表、App Paths 与开始菜单快捷方式查找，仅用于单步打开应用，严禁执行危险系统命令。"
            ),
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "app_name": {
                        "type": "STRING",
                        "description": "要打开的应用名称或常用别名，例如 QQ音乐、网易云音乐、B站、wps、steam、cursor、notepad、chrome、wechat、obsidian。",
                    },
                },
                "required": ["app_name"],
            },
        },
        {
            "name": "desktop_list_windows",
            "description": (
                "【低风险只读】枚举当前桌面可见的顶层窗口列表（返回标题、进程名、hwnd），"
                "用于在切换、缩放、输入或关闭窗口前准确确认目标窗口。"
            ),
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "filter_text": {
                        "type": "STRING",
                        "description": "可选的窗口标题或进程名过滤关键词；留空则返回全部可见顶层窗口。",
                    },
                },
            },
        },
        {
            "name": "desktop_focus_window",
            "description": (
                "【低风险直做】按窗口标题或进程名模糊匹配顶层窗口并切到前台激活（若最小化则自动还原）。"
            ),
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "query": {
                        "type": "STRING",
                        "description": "目标窗口的标题关键词或进程名（如 QQ音乐、微信、记事本、Chrome、VS Code）。",
                    },
                },
                "required": ["query"],
            },
        },
        {
            "name": "desktop_window_action",
            "description": (
                "【低风险直做】通用窗口布局、缩放与状态操控工具：支持最小化（minimize）、最大化（maximize）、"
                "还原（restore）、左半屏（snap_left）、右半屏（snap_right）、屏幕居中（center）、"
                "显示桌面（show_desktop）、缩小一点（shrink，默认 scale=0.8）、放大一点（enlarge，默认 scale=1.25）"
                "与精确调整大小（resize，支持 scale 或 width_pct/height_pct）。"
                "当 query 留空（且非 show_desktop）时，按 Z-order 自动定位最靠前的可见非 parasite 业务窗口；"
                "严禁最小化或缩放 parasite 自身及系统桌面壳（Progman/WorkerW/Shell_TrayWnd）。"
            ),
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "action": {
                        "type": "STRING",
                        "enum": [
                            "minimize",
                            "maximize",
                            "restore",
                            "snap_left",
                            "snap_right",
                            "center",
                            "show_desktop",
                            "shrink",
                            "enlarge",
                            "resize",
                        ],
                        "description": "要执行的窗口动作：minimize/maximize/restore/snap_left/snap_right/center/show_desktop/shrink/enlarge/resize。",
                    },
                    "query": {
                        "type": "STRING",
                        "description": "可选的目标窗口标题或进程名关键词（如 QQ音乐、Chrome、微信）；留空则自动选择最靠前的非 parasite 业务窗口，show_desktop 时无需填写。",
                    },
                    "scale": {
                        "type": "NUMBER",
                        "description": "可选缩放比例（如 shrink 默认 0.8，enlarge 默认 1.25，resize 可传任意 0.25~3.0 比例）。",
                    },
                    "width_pct": {
                        "type": "NUMBER",
                        "description": "resize 可选目标宽度占工作区百分比（25~100 或 0.25~1.0）。",
                    },
                    "height_pct": {
                        "type": "NUMBER",
                        "description": "resize 可选目标高度占工作区百分比（25~100 或 0.25~1.0）。",
                    },
                    "hwnd": {
                        "type": "INTEGER",
                        "description": "可选：多窗口消歧后指定的精确窗口句柄。",
                    },
                    "window_index": {
                        "type": "INTEGER",
                        "description": "可选：多窗口消歧候选项编号（从 1 开始）。",
                    },
                    "selection_token": {
                        "type": "STRING",
                        "description": "可选：上一次 disambiguation_required 返回的 30 秒有效 selection_token。",
                    },
                },
                "required": ["action"],
            },
        },
        {
            "name": "desktop_web_search",
            "description": (
                "【低风险直做】在默认浏览器中直接打开指定搜索引擎的搜索结果页。"
                "支持 google、bing、baidu、github、bilibili、youtube、zhihu、douyin。"
            ),
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "query": {
                        "type": "STRING",
                        "description": "要搜索的关键词内容。",
                    },
                    "engine": {
                        "type": "STRING",
                        "enum": ["google", "bing", "baidu", "github", "bilibili", "youtube", "zhihu", "douyin"],
                        "description": "搜索引擎，默认 google。",
                    },
                },
                "required": ["query"],
            },
        },
        {
            "name": "desktop_type_text",
            "description": (
                "向当前活动窗口或指定窗口输入中英文文本（通过剪贴板安全粘贴并恢复原剪贴板）。"
                "支持可选 clear_first=true（粘贴前先发 Ctrl+A 全选清空输入框原有残留文字，搜索框换歌/重新搜索时强烈推荐）。"
                "智能分级 press_enter=true：在非敏感搜索/编辑窗口（如 QQMusic.exe、网易云音乐、Chrome/Edge 常规搜索页、资源管理器、VS Code、记事本等）"
                "判定为低风险搜索/换行操作直接放行；在对外发送/支付敏感窗口（微信/WeChat/QQ.exe/TIM/飞书/钉钉/Telegram/Discord/Slack/邮箱/支付结算等）"
                "仍严格走高风险 30 秒一次性 confirmation_token 二次确认。"
            ),
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "text": {
                        "type": "STRING",
                        "description": "要输入到目标窗口的文本内容。",
                    },
                    "target_window": {
                        "type": "STRING",
                        "description": "可选：先切换并聚焦的目标窗口标题或进程名；留空则直接输入当前前台窗口。",
                    },
                    "clear_first": {
                        "type": "BOOLEAN",
                        "description": "粘贴前是否先发 Ctrl+A 全选清空输入框原有残留文字再 Ctrl+V 粘贴（搜索框换歌/重新搜索时推荐设为 true）。默认 false。",
                    },
                    "press_enter": {
                        "type": "BOOLEAN",
                        "description": "输入后是否按下回车键。非敏感搜索/编辑窗口直接放行；微信/QQ聊天/飞书/钉钉/邮箱/支付等对外发送窗口须先口头确认。默认 false。",
                    },
                    "confirmed": {
                        "type": "BOOLEAN",
                        "description": "仅在用户明确口头同意执行高风险动作后设为 true。",
                    },
                    "confirmation_token": {
                        "type": "STRING",
                        "description": "上一次高风险调用返回的短期确认令牌（30 秒有效）。",
                    },
                },
                "required": ["text"],
            },
        },
        {
            "name": "desktop_close_window",
            "description": (
                "【高风险必确认】向指定顶层窗口发送优雅关闭消息（WM_CLOSE）。"
                "禁止关闭 parasite 自身、Orca、桌面壳及关键系统进程。"
                "首次调用会返回 requires_confirmation=true 与 confirmation_token；"
                "必须先向用户口头确认，用户明确同意后再携带 confirmed=true 与 confirmation_token 再次调用。"
            ),
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "query": {
                        "type": "STRING",
                        "description": "要关闭的窗口标题关键词或进程名。",
                    },
                    "confirmed": {
                        "type": "BOOLEAN",
                        "description": "仅在用户明确口头同意关闭该窗口后设为 true。",
                    },
                    "confirmation_token": {
                        "type": "STRING",
                        "description": "上一次调用返回的短期确认令牌（30 秒有效）。",
                    },
                },
                "required": ["query"],
            },
        },
        {
            "name": "desktop_click",
            "description": (
                "【视觉归一化坐标鼠标点击】基于最近一次 `look_at_screen` 看到的画面，使用 0–1000 归一化坐标"
                "（左上角 0,0，右下角 1000,1000）在目标窗口或全屏执行精确鼠标左键/双击/右键点击。"
                "每次点击前必须先看最新屏幕帧确认坐标；严禁点击 parasite 自身或敏感隐私窗口（密码管理器/无痕窗口）。"
                "单轮语音会话连续自动点击上限 5 步（超限自动熔断）；涉及付款/支付/转账/删除/卸载/清空/确认发送/提交订单等高风险点击"
                "必须传 `high_risk=true` 并写清 `reason`，先拿到 `confirmation_token` 口头向用户确认同意后再携带 `confirmed=true` 与令牌执行。"
            ),
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "x_norm": {
                        "type": "NUMBER",
                        "description": "水平归一化坐标，范围 0 到 1000（0=最左，1000=最右）。",
                    },
                    "y_norm": {
                        "type": "NUMBER",
                        "description": "垂直归一化坐标，范围 0 到 1000（0=最顶，1000=最底）。",
                    },
                    "scope": {
                        "type": "STRING",
                        "enum": ["window", "screen"],
                        "description": "坐标参考范围：window 对应最近活动业务窗口（默认），screen 对应全屏/虚拟桌面。",
                    },
                    "button": {
                        "type": "STRING",
                        "enum": ["left", "double", "right"],
                        "description": "鼠标按键动作：left（左键单击，默认）、double（左键双击）、right（右键单击）。",
                    },
                    "reason": {
                        "type": "STRING",
                        "description": "简短说明点击目标与意图（例如「点击 QQ 音乐搜索框」「点击播放按钮」）。",
                    },
                    "high_risk": {
                        "type": "BOOLEAN",
                        "description": "若点击涉及付款/删除/卸载/发送/提交订单等不可逆操作，必须设为 true 走二次确认。默认 false。",
                    },
                    "confirmed": {
                        "type": "BOOLEAN",
                        "description": "仅在高风险点击获得用户明确口头同意后设为 true。",
                    },
                    "confirmation_token": {
                        "type": "STRING",
                        "description": "上一次高风险点击返回的短期确认令牌（30 秒有效）。",
                    },
                },
                "required": ["x_norm", "y_norm"],
            },
        },
        {
            "name": "desktop_hotkey",
            "description": (
                "【低风险直做】发送白名单安全媒体键与常用导航/搜索快捷键（零视觉延迟，无需截屏）。"
                "支持媒体键：media_play_pause / media_next / media_prev / volume_up / volume_down / volume_mute；"
                "支持导航与编辑键：ctrl+f / ctrl+l / ctrl+a / ctrl+c / ctrl+v / ctrl+z / ctrl+shift+t / ctrl+h / enter / esc / tab / space / "
                "backspace / up / down / left / right / pageup / pagedown。"
                "显式拒绝 win+r / win+l / ctrl+alt+del / ctrl+shift+esc / shift+delete 等危险系统组合键。"
            ),
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "keys": {
                        "type": "STRING",
                        "description": "要发送的白名单按键或组合键，例如 media_play_pause、media_next、volume_up、ctrl+f、enter、space。",
                    },
                },
                "required": ["keys"],
            },
        },
        {
            "name": "desktop_act",
            "description": (
                "【批量连招加速执行】一次接收多步桌面动作数组（最多 12 步），按序执行并汇总每步证据 evidence。"
                "支持的步骤 action 类型：click / double_click / right_click / drag / scroll / type_text / hotkey / "
                "open_app / focus_window / window_action / annotate / annotate_circle / annotate_box / annotate_arrow / annotate_path / annotate_text / annotate_clear / wait。"
                "内置四大安全与体验保障：① 不抢鼠标（点击/滚动后几毫秒内立刻归还光标原位）；"
                "② 点击前自动核验前台窗口与目标局部像素块，若弹窗遮挡或按钮移位立刻拒绝并返回 stale_target=true 提示先 look_at_screen 重看画面；"
                "③ 人类接管即停：每步前后检测用户键鼠输入或急停，一旦检测到立刻中止后续步骤并返回 paused_by_user=true；"
                "④ 高风险步仍走 30 秒一次性 confirmation_token 二次确认，单轮 5 步连点上限与敏感窗口黑名单全程生效。"
            ),
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "steps": {
                        "type": "ARRAY",
                        "description": "按序执行的动作步骤数组，每个元素为包含 action 字段的对象。",
                        "items": {
                            "type": "OBJECT",
                            "properties": {
                                "action": {
                                    "type": "STRING",
                                    "enum": [
                                        "click",
                                        "double_click",
                                        "right_click",
                                        "drag",
                                        "scroll",
                                        "type_text",
                                        "hotkey",
                                        "open_app",
                                        "focus_window",
                                        "window_action",
                                        "annotate",
                                        "annotate_circle",
                                        "annotate_box",
                                        "annotate_arrow",
                                        "annotate_path",
                                        "annotate_text",
                                        "annotate_clear",
                                        "wait",
                                    ],
                                    "description": "本步动作类型。",
                                },
                                "x_norm": {"type": "NUMBER", "description": "0-1000 水平坐标（click/double_click/right_click/scroll）。"},
                                "y_norm": {"type": "NUMBER", "description": "0-1000 垂直坐标（click/double_click/right_click/scroll）。"},
                                "x1_norm": {"type": "NUMBER", "description": "drag/annotate 起点 0-1000 水平坐标。"},
                                "y1_norm": {"type": "NUMBER", "description": "drag/annotate 起点 0-1000 垂直坐标。"},
                                "x2_norm": {"type": "NUMBER", "description": "drag/annotate 终点 0-1000 水平坐标。"},
                                "y2_norm": {"type": "NUMBER", "description": "drag/annotate 终点 0-1000 垂直坐标。"},
                                "scope": {"type": "STRING", "enum": ["window", "screen"], "description": "坐标参考范围，默认 window。"},
                                "delta": {"type": "NUMBER", "description": "scroll 滚轮增量（正数向上滚，负数向下滚，单位为滚轮格数或 120 像素增量）。"},
                                "direction": {"type": "STRING", "enum": ["up", "down"], "description": "scroll 方向（可选，配合 amount 使用）。"},
                                "amount": {"type": "NUMBER", "description": "scroll 滚动格数，默认 3。"},
                                "text": {"type": "STRING", "description": "type_text 输入内容或 annotate 标注文字。"},
                                "target_window": {"type": "STRING", "description": "type_text 可选目标窗口。"},
                                "clear_first": {"type": "BOOLEAN", "description": "type_text 粘贴前是否先发 Ctrl+A 全选清空原有残留文字（搜索栏搜歌/重搜推荐 true）。默认 false。"},
                                "press_enter": {"type": "BOOLEAN", "description": "type_text 是否回车（非敏感搜索/编辑窗直接放行；社交聊天/邮箱/支付窗口须口头二次确认）。"},
                                "keys": {"type": "STRING", "description": "hotkey 白名单按键或组合键。"},
                                "app_name": {"type": "STRING", "description": "open_app 应用名称。"},
                                "query": {"type": "STRING", "description": "focus_window / window_action 窗口关键词。"},
                                "window_action": {"type": "STRING", "description": "window_action 具体动作名（minimize/maximize/restore/snap_left/snap_right/center/show_desktop）。"},
                                "annotate_action": {"type": "STRING", "description": "annotate 具体动作（draw_box/draw_arrow/label/clear/circle/path/text）。"},
                                "cx": {"type": "NUMBER", "description": "annotate_circle 圆心 0-1000 水平坐标。"},
                                "cy": {"type": "NUMBER", "description": "annotate_circle 圆心 0-1000 垂直坐标。"},
                                "radius": {"type": "NUMBER", "description": "annotate_circle 0-1000 归一化半径。"},
                                "points": {
                                    "type": "ARRAY",
                                    "description": "annotate_path 多点路线 [[x1,y1],[x2,y2],...]（0-1000 坐标）。",
                                    "items": {"type": "ARRAY", "items": {"type": "NUMBER"}},
                                },
                                "size": {"type": "STRING", "enum": ["small", "normal", "large", "huge"], "description": "annotate_text 字号。"},
                                "stay": {"type": "STRING", "enum": ["short", "long", "keep"], "description": "标注停留时长：short(~6s)/long(~18s)/keep(常驻)。"},
                                "plate": {"type": "STRING", "description": "annotate_text 底板配色，默认深色高对比底板。"},
                                "id": {"type": "STRING", "description": "annotate_clear 可选指定擦除的标注 ID。"},
                                "color": {"type": "STRING", "description": "annotate 颜色（默认 violet，支持中英文色名或 #RRGGBB）。"},
                                "duration_s": {"type": "NUMBER", "description": "annotate 自动消失秒数。"},
                                "ms": {"type": "NUMBER", "description": "wait 等待毫秒数（上限 3000ms）。"},
                                "duration_ms": {"type": "NUMBER", "description": "drag 拖动耗时或 wait 等待毫秒数。"},
                                "reason": {"type": "STRING", "description": "本步意图说明。"},
                                "high_risk": {"type": "BOOLEAN", "description": "高风险标记。"},
                                "confirmed": {"type": "BOOLEAN", "description": "高风险口头确认标记。"},
                                "confirmation_token": {"type": "STRING", "description": "30 秒一次性高风险确认令牌。"},
                            },
                            "required": ["action"],
                        },
                    },
                },
                "required": ["steps"],
            },
        },
    ]


# ── Pure Validation & Classification Helpers ─────────────────────────────────────


def is_dangerous_app_request(app_name: str) -> Tuple[bool, str]:
    """Validate `app_name` against shell injection, script execution, and dangerous system commands."""
    raw = (app_name or "").strip()
    if not raw:
        return True, "应用名称不能为空。"
    if len(raw) > 160:
        return True, "应用名称过长，已拒绝。"
    if SHELL_INJECTION_RE.search(raw):
        return True, "检测到命令注入或 Shell 元字符，已拒绝执行。"

    lowered = raw.lower().strip().strip('"').strip("'")
    # Split on whitespace / slashes to inspect command tokens
    parts = [p for p in re.split(r"[\s/\\]+", lowered) if p]
    if not parts:
        return True, "应用名称无效。"

    for part in parts:
        stem = part[:-4] if part.endswith(".exe") else part
        if stem in DANGEROUS_APP_TOKENS or part in DANGEROUS_APP_TOKENS:
            return True, f"出于安全策略，已显式拒绝危险系统命令：{part}"
        suffix = Path(part).suffix.lower()
        if suffix in FORBIDDEN_EXTENSIONS:
            return True, f"出于安全策略，禁止直接运行脚本或安装包类型：{suffix}"

    # Also block extra CLI arguments like "notepad foo.txt" or "chrome --remote-debugging-port=9222"
    if re.search(r"\s--?[a-zA-Z0-9]", raw):
        return True, "禁止携带命令行开关参数，已拒绝执行。"

    return False, ""


def is_protected_shell_window(win: Dict[str, Any]) -> bool:
    """Return True if window is the Windows desktop shell / taskbar / system overlay."""
    cls = str(win.get("class_name") or "").strip().lower()
    title = str(win.get("title") or "").strip().lower()
    proc = str(win.get("process_name") or "").strip().lower()
    if cls in PROTECTED_SHELL_CLASSES:
        return True
    if cls and any(sub in cls for sub in WIDGET_WINDOW_CLASS_SUBSTRINGS):
        return True
    if title in PROTECTED_SHELL_TITLES:
        return True
    if proc == "explorer.exe" and (not title or title in PROTECTED_SHELL_TITLES or cls in PROTECTED_SHELL_CLASSES):
        return True
    return False


def is_tool_or_widget_window(
    win: Dict[str, Any],
    *,
    min_width: int = MIN_BUSINESS_WINDOW_WIDTH,
    min_height: int = MIN_BUSINESS_WINDOW_HEIGHT,
) -> bool:
    """Return True if `win` is a WS_EX_TOOLWINDOW widget, known tray/status/overlay widget,
    or a tiny non-minimized floating widget (< 220x140) that should NOT be auto-selected as
    the default foreground business software window.
    """
    if not isinstance(win, dict):
        return True
    if win.get("is_tool_window") is True:
        return True
    try:
        ex_style = int(win.get("ex_style") or 0)
    except (TypeError, ValueError):
        ex_style = 0
    if ex_style & WS_EX_TOOLWINDOW_FLAG:
        return True

    cls_l = str(win.get("class_name") or "").strip().lower()
    title_l = str(win.get("title") or "").strip().lower()
    if cls_l in WIDGET_WINDOW_CLASSES or cls_l in PROTECTED_SHELL_CLASSES:
        return True
    if cls_l and any(sub in cls_l for sub in WIDGET_WINDOW_CLASS_SUBSTRINGS):
        return True
    if title_l in PROTECTED_SHELL_TITLES:
        return True

    # Only check small-dimension widget filter when window is not minimized (minimized windows have -32000 dummy rects)
    if win.get("minimized") is not True:
        w_val: Optional[int] = None
        h_val: Optional[int] = None
        rect = win.get("rect")
        if isinstance(rect, (tuple, list)) and len(rect) == 4:
            try:
                w_val = int(rect[2]) - int(rect[0])
                h_val = int(rect[3]) - int(rect[1])
            except (TypeError, ValueError):
                w_val, h_val = None, None
        elif isinstance(rect, dict) and all(k in rect for k in ("left", "top", "right", "bottom")):
            try:
                w_val = int(rect["right"]) - int(rect["left"])
                h_val = int(rect["bottom"]) - int(rect["top"])
            except (TypeError, ValueError):
                w_val, h_val = None, None
        elif "width" in win and "height" in win:
            try:
                w_val = int(win["width"])
                h_val = int(win["height"])
            except (TypeError, ValueError):
                w_val, h_val = None, None
        if w_val is not None and h_val is not None:
            if w_val < int(min_width) or h_val < int(min_height):
                return True
    return False


def is_self_parasite_window(
    win: Dict[str, Any],
    *,
    self_pid: Optional[int] = None,
) -> bool:
    """Return True if `win` belongs to parasite itself (by PID, title, or host class)."""
    cur_pid = os.getpid() if self_pid is None else int(self_pid)
    try:
        win_pid = int(win.get("pid") or 0)
    except (TypeError, ValueError):
        win_pid = 0
    if win_pid and win_pid == cur_pid:
        return True
    title_l = str(win.get("title") or "").strip().lower()
    cls_l = str(win.get("class_name") or "").strip().lower()
    if "parasite" in title_l or "orca voice companion" in title_l:
        return True
    if "parasite" in cls_l:
        return True
    return False


def is_protected_window_action_target(
    win: Dict[str, Any],
    *,
    self_pid: Optional[int] = None,
) -> Tuple[bool, str]:
    """Return `(True, reason)` if `win` must never be minimized/resized/snapped by `desktop_window_action`."""
    if is_self_parasite_window(win, self_pid=self_pid):
        return True, "禁止最小化或缩放 parasite 自身窗口。"
    if is_protected_shell_window(win):
        return True, "禁止最小化或缩放 Windows 系统桌面壳或任务栏窗口。"
    return False, ""


def normalize_window_action(action: str) -> Optional[str]:
    key = (action or "").strip().lower()
    return _WINDOW_ACTION_ALIASES.get(key)


def compute_window_layout_rect(
    action: str,
    work_area: Tuple[int, int, int, int],
    current_rect: Optional[Tuple[int, int, int, int]] = None,
) -> Tuple[int, int, int, int]:
    """Compute `(x, y, width, height)` inside monitor `rcWork` for snap_left/snap_right/center.

    Strictly guarantees the returned rect stays within `[work_left, work_right] x [work_top, work_bottom]`,
    including multi-monitor setups with negative coordinates and high-DPI displays.
    """
    wl, wt, wr, wb = int(work_area[0]), int(work_area[1]), int(work_area[2]), int(work_area[3])
    work_w = max(1, wr - wl)
    work_h = max(1, wb - wt)

    if action == "snap_left":
        w = max(1, work_w // 2)
        return (wl, wt, w, work_h)
    if action == "snap_right":
        left_w = work_w // 2
        w = max(1, work_w - left_w)
        return (wl + left_w, wt, w, work_h)
    if action == "center":
        min_w = min(320, work_w)
        min_h = min(240, work_h)
        w = max(min_w, int(round(work_w * 0.72)))
        h = max(min_h, int(round(work_h * 0.76)))
        if current_rect is not None and len(current_rect) == 4:
            cur_w = int(current_rect[2]) - int(current_rect[0])
            cur_h = int(current_rect[3]) - int(current_rect[1])
            if cur_w >= 200 and cur_h >= 160:
                if cur_w >= work_w - 8 and cur_h >= work_h - 8:
                    w = max(min_w, int(round(work_w * 0.76)))
                    h = max(min_h, int(round(work_h * 0.80)))
                else:
                    w = max(min_w, min(cur_w, work_w))
                    h = max(min_h, min(cur_h, work_h))
        w = max(1, min(w, work_w))
        h = max(1, min(h, work_h))
        x = wl + max(0, (work_w - w) // 2)
        y = wt + max(0, (work_h - h) // 2)
        if x + w > wr:
            x = max(wl, wr - w)
        if y + h > wb:
            y = max(wt, wb - h)
        return (x, y, w, h)
    raise ValueError(f"Unsupported layout action: {action}")


def _pct_or_ratio_to_fraction(val: Any, *, field_name: str) -> float:
    if isinstance(val, bool):
        raise ValueError(f"{field_name} 必须为正数。")
    try:
        fv = float(val)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} 必须为有效数字。") from exc
    if not math.isfinite(fv) or fv <= 0.0:
        raise ValueError(f"{field_name} 必须大于 0。")
    frac = fv if fv <= 1.0 else (fv / 100.0)
    return max(0.05, min(1.0, frac))


def compute_window_resize_rect(
    action: str,
    work_area: Tuple[int, int, int, int],
    current_rect: Tuple[int, int, int, int],
    *,
    scale: Optional[float] = None,
    width_pct: Optional[float] = None,
    height_pct: Optional[float] = None,
) -> Tuple[int, int, int, int]:
    """Compute center-anchored `(x, y, width, height)` for shrink / enlarge / resize.

    - Default scales: `shrink` -> 0.8, `enlarge` -> 1.25.
    - `resize` supports optional `scale` or `width_pct`/`height_pct` (accepts 0..1 ratio or 1..100 percent).
    - Clamps size to `[max(360, work_w*0.25), work_w] x [max(260, work_h*0.25), work_h]`.
    - Keeps center anchor `(cx, cy)` and clamps `(x, y)` strictly inside multi-monitor `rcWork`.
    """
    wl, wt, wr, wb = int(work_area[0]), int(work_area[1]), int(work_area[2]), int(work_area[3])
    work_w = max(1, wr - wl)
    work_h = max(1, wb - wt)

    cl, ct, cr, cb = int(current_rect[0]), int(current_rect[1]), int(current_rect[2]), int(current_rect[3])
    cur_w = max(1, cr - cl)
    cur_h = max(1, cb - ct)
    cx = (cl + cr) / 2.0
    cy = (ct + cb) / 2.0

    parsed_scale: Optional[float] = None
    if scale is not None:
        if isinstance(scale, bool):
            raise ValueError("scale 必须为正数。")
        try:
            parsed_scale = float(scale)
        except (TypeError, ValueError) as exc:
            raise ValueError("scale 必须为有效数字。") from exc
        if not math.isfinite(parsed_scale) or parsed_scale <= 0.05 or parsed_scale > 5.0:
            raise ValueError("scale 必须在 0.05 到 5.0 之间。")

    if action == "shrink":
        eff_s = 0.8 if parsed_scale is None else parsed_scale
        new_w = int(round(cur_w * eff_s))
        new_h = int(round(cur_h * eff_s))
    elif action == "enlarge":
        eff_s = 1.25 if parsed_scale is None else parsed_scale
        new_w = int(round(cur_w * eff_s))
        new_h = int(round(cur_h * eff_s))
    elif action == "resize":
        if width_pct is not None or height_pct is not None:
            new_w = (
                int(round(work_w * _pct_or_ratio_to_fraction(width_pct, field_name="width_pct")))
                if width_pct is not None
                else (int(round(cur_w * parsed_scale)) if parsed_scale is not None else cur_w)
            )
            new_h = (
                int(round(work_h * _pct_or_ratio_to_fraction(height_pct, field_name="height_pct")))
                if height_pct is not None
                else (int(round(cur_h * parsed_scale)) if parsed_scale is not None else cur_h)
            )
        elif parsed_scale is not None:
            new_w = int(round(cur_w * parsed_scale))
            new_h = int(round(cur_h * parsed_scale))
        else:
            new_w = int(round(work_w * 0.72))
            new_h = int(round(work_h * 0.76))
    else:
        raise ValueError(f"Unsupported resize action: {action}")

    min_w = min(work_w, max(360, int(round(work_w * 0.25))))
    min_h = min(work_h, max(260, int(round(work_h * 0.25))))
    w = max(min_w, min(work_w, new_w))
    h = max(min_h, min(work_h, new_h))

    x = int(round(cx - (w / 2.0)))
    y = int(round(cy - (h / 2.0)))
    if x < wl:
        x = wl
    if x + w > wr:
        x = max(wl, wr - w)
    if y < wt:
        y = wt
    if y + h > wb:
        y = max(wt, wb - h)
    return (x, y, w, h)


def is_protected_close_window(
    win: Dict[str, Any],
    *,
    self_pid: Optional[int] = None,
) -> Tuple[bool, str]:
    """Return `(True, reason)` if closing `win` is strictly forbidden."""
    cur_pid = os.getpid() if self_pid is None else int(self_pid)
    try:
        win_pid = int(win.get("pid") or 0)
    except (TypeError, ValueError):
        win_pid = 0
    title = str(win.get("title") or "").strip()
    title_l = title.lower()
    proc = str(win.get("process_name") or "").strip().lower()
    cls = str(win.get("class_name") or "").strip().lower()

    if win_pid and win_pid == cur_pid:
        return True, "禁止关闭 parasite 自身进程窗口。"
    if "parasite" in title_l or "orca voice companion" in title_l:
        return True, "禁止关闭 parasite 自身窗口。"
    if proc == "orca.exe" or title_l == "orca" or title_l.startswith("orca ") or title_l.endswith(" - orca") or "onorca" in title_l:
        return True, "禁止关闭 Orca 主窗口。"
    if is_protected_shell_window(win) or (proc == "explorer.exe" and cls in ("progman", "workerw", "shell_traywnd", "shell_secondarytraywnd", "")):
        return True, "禁止关闭 Windows explorer 桌面壳或任务栏。"
    if proc in PROTECTED_CLOSE_PROCESSES:
        return True, f"禁止关闭受保护的系统或核心服务进程（{proc}）。"
    return False, ""


def build_search_url(query: str, engine: str = "google") -> Tuple[str, str, str]:
    """Return `(canonical_engine, display_name, https_url)` or raise `ValueError`."""
    clean_q = (query or "").strip()
    if not clean_q:
        raise ValueError("搜索关键词不能为空。")
    if len(clean_q) > 500:
        clean_q = clean_q[:500]
    eng_raw = (engine or "google").strip().lower()
    canon = _SEARCH_ENGINE_ALIASES.get(eng_raw)
    if not canon or canon not in SEARCH_ENGINES:
        supported = ", ".join(SEARCH_ENGINES.keys())
        raise ValueError(f"不支持的搜索引擎「{engine}」，可选：{supported}")
    template, label = SEARCH_ENGINES[canon]
    url = template.format(
        q_plus=quote_plus(clean_q),
        q_path=quote(clean_q, safe=""),
    )
    if not url.startswith("https://"):
        raise ValueError("生成的搜索地址协议不安全。")
    return canon, label, url


_QUERY_PREFIX_STOPWORDS: Tuple[str, ...] = (
    "请帮我",
    "帮我把",
    "帮我将",
    "帮我",
    "请你",
    "请把",
    "请",
    "当前的",
    "当前这个",
    "当前",
    "这一个",
    "那一个",
    "刚才那个",
    "刚才的",
    "这个",
    "那个",
    "整个",
    "整扇",
    "我的",
    "本机的",
    "本机",
    "打开一下",
    "切一下",
    "看一下",
    "看下",
    "切换到",
    "切换回",
    "切到",
    "切回",
    "切去",
    "回到",
    "聚焦到",
    "聚焦",
    "打开",
    "启动",
    "把",
    "将",
    "一下",
    "一下子",
)

_QUERY_SUFFIX_STOPWORDS: Tuple[str, ...] = (
    "的窗口",
    "的页面",
    "的界面",
    "的软件",
    "的应用",
    "的客户端",
    "的程序",
    "客户端",
    "窗口",
    "页面",
    "界面",
    "软件",
    "应用",
    "程序",
    "整个",
    "一下子",
    "一下",
    "吧",
    "呀",
    "啊",
    "呢",
    "的",
)

_KNOWN_APP_ALIASES_BY_LEN: Tuple[str, ...] = tuple(
    sorted(
        {
            *(k.lower() for k in WINDOW_QUERY_ALIASES.keys()),
            *(a.lower() for spec in SAFE_APP_SPECS.values() for a in spec.get("aliases", ())),
        },
        key=len,
        reverse=True,
    )
)


def clean_app_or_window_query(raw_query: str) -> Dict[str, Any]:
    """Strip conversational Chinese/English prefix & suffix modifiers while preserving raw keywords.

    Examples:
      - "当前微信登录页面" -> cleaned="微信登录", app_token="微信", sub_tokens=["登录"]
      - "当前微信窗口"     -> cleaned="微信",     app_token="微信", sub_tokens=[]
      - "这个 Chrome 窗口" -> cleaned="Chrome",   app_token="Chrome", sub_tokens=[]
    """
    raw = str(raw_query or "").strip()
    cleaned = re.sub(r"^[，,。！!？?\s]+|[，,。！!？?\s]+$", "", raw)

    changed = True
    while changed and cleaned:
        changed = False
        for pref in _QUERY_PREFIX_STOPWORDS:
            if cleaned.startswith(pref) and len(cleaned) > len(pref):
                cand = cleaned[len(pref) :].strip()
                if cand:
                    cleaned = cand
                    changed = True
                    break
        if changed:
            continue
        for suf in _QUERY_SUFFIX_STOPWORDS:
            if cleaned.endswith(suf) and len(cleaned) > len(suf):
                cand = cleaned[: -len(suf)].strip()
                if cand:
                    cleaned = cand
                    changed = True
                    break

    # If the entire string was only generic filler like "当前窗口"/"这个", treat as empty current-window cue
    if cleaned in ("当前", "这个", "那个", "当前这个", "窗口", "页面", "当前窗口", "这个窗口", "当前页面"):
        cleaned = ""

    app_token = cleaned
    sub_tokens: List[str] = []
    if cleaned:
        low = cleaned.lower()
        # First check whitespace / dash delimited parts (e.g. "Chrome GitHub" or "微信 - 登录")
        split_parts = [p.strip() for p in re.split(r"[\s\-—–/|]+", cleaned) if p.strip()]
        if len(split_parts) >= 2:
            matched_alias_part = False
            for idx, part in enumerate(split_parts):
                if part.lower() in WINDOW_QUERY_ALIASES or part.lower() in _ALIAS_TO_CANONICAL:
                    app_token = part
                    sub_tokens = [p for i, p in enumerate(split_parts) if i != idx]
                    matched_alias_part = True
                    break
            if not matched_alias_part:
                app_token = split_parts[0]
                sub_tokens = split_parts[1:]
        else:
            # Check longest known app alias prefix inside contiguous CJK/mixed string (e.g. "微信登录" -> "微信" + "登录")
            for al in _KNOWN_APP_ALIASES_BY_LEN:
                if len(al) < 2:
                    continue
                if low.startswith(al) and len(cleaned) > len(al):
                    rem = cleaned[len(al) :].strip(" -—–_:/|的")
                    if rem:
                        app_token = cleaned[: len(al)]
                        sub_tokens = [rem]
                    break

    tokens: List[str] = []
    for tok in [cleaned, app_token, *sub_tokens]:
        t = str(tok or "").strip()
        if t and t not in tokens:
            tokens.append(t)

    return {
        "raw": raw,
        "cleaned": cleaned,
        "app_token": app_token,
        "sub_tokens": sub_tokens,
        "tokens": tokens,
        "had_stopwords": cleaned != raw,
    }


def _expand_query_aliases(term: str) -> List[str]:
    q = (term or "").strip().lower()
    if not q:
        return []
    candidates = [q]
    if q in WINDOW_QUERY_ALIASES:
        candidates.extend(WINDOW_QUERY_ALIASES[q])
    else:
        for k, vals in WINDOW_QUERY_ALIASES.items():
            if q == k or q in vals:
                candidates.extend(vals)
                candidates.append(k)
                break
    canon = _ALIAS_TO_CANONICAL.get(q)
    if canon and canon in SAFE_APP_SPECS:
        spec = SAFE_APP_SPECS[canon]
        candidates.extend(str(a).lower() for a in spec.get("aliases", ()))
        for exe in spec.get("exes", ()):
            ex_l = str(exe).lower()
            candidates.append(ex_l)
            if ex_l.endswith(".exe"):
                candidates.append(ex_l[:-4])
    return list(dict.fromkeys(c for c in candidates if c))


def _score_window_match_detail(win: Dict[str, Any], query: str) -> Dict[str, Any]:
    parsed = clean_app_or_window_query(query)
    raw_q = parsed["raw"].lower()
    cleaned_q = parsed["cleaned"].lower()
    app_q = parsed["app_token"].lower()
    sub_qs = [s.lower() for s in parsed["sub_tokens"] if s.strip()]

    effective_q = cleaned_q or raw_q
    if not effective_q:
        return {"score": 0, "sub_token_hit": False, "exact_subtitle_hit": False}

    title = str(win.get("title") or "").strip().lower()
    proc = str(win.get("process_name") or "").strip().lower()
    proc_stem = proc[:-4] if proc.endswith(".exe") else proc

    # Base match terms from cleaned query + app_token + raw query
    base_terms: List[str] = []
    for seed in (cleaned_q, app_q, raw_q):
        if seed:
            base_terms.extend(_expand_query_aliases(seed))
    base_terms = list(dict.fromkeys(base_terms))

    best = 0
    exact_subtitle_hit = False
    for term in base_terms:
        if not term:
            continue
        if title == term or proc == term or proc_stem == term:
            best = max(best, 100)
            if title == term and (term == cleaned_q or term == raw_q):
                exact_subtitle_hit = True
        elif proc_stem.startswith(term) or title.startswith(term):
            best = max(best, 80)
        elif term in title:
            best = max(best, 65)
            # If the user supplied a multi-token/specific title phrase (different from generic app_token)
            if term == cleaned_q and cleaned_q != app_q and len(cleaned_q) >= 3:
                best = max(best, 95)
                exact_subtitle_hit = True
        elif term in proc:
            best = max(best, 55)

    # Sub-token bonus: preserves specificity like "登录" in "当前微信登录页面" or "GitHub" in "Chrome GitHub"
    # Only boosts windows that already matched the primary app/query term (never false-matches unrelated titles on a stray word like "Manager")
    sub_hits = 0
    if best > 0:
        for st in sub_qs:
            if st and (st in title or st in proc):
                sub_hits += 1
        if sub_hits > 0:
            best += 30 * sub_hits
            exact_subtitle_hit = True

    return {
        "score": best,
        "sub_token_hit": sub_hits > 0,
        "exact_subtitle_hit": exact_subtitle_hit,
    }


def _score_window_match(win: Dict[str, Any], query: str) -> int:
    return int(_score_window_match_detail(win, query)["score"])


def _extract_bbox_tuple(raw_bbox: Any) -> Optional[Tuple[int, int, int, int]]:
    """Normalize a bbox dict `{left, top, right, bottom}` or 4-sequence into a valid `(l, t, r, b)` tuple."""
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


def map_normalized_to_physical(
    x_norm: float,
    y_norm: float,
    bbox: Any,
) -> Tuple[int, int]:
    """Map 0..1000 normalized coordinates to exact physical screen pixels inside `bbox` (zero DPI drift)."""
    rect = _extract_bbox_tuple(bbox)
    if rect is None:
        raise ValueError("无效的物理像素边界矩形（bbox）。")
    if isinstance(x_norm, bool) or isinstance(y_norm, bool):
        raise ValueError("坐标必须为 0 到 1000 之间的数字。")
    try:
        xn = float(x_norm)
        yn = float(y_norm)
    except (TypeError, ValueError):
        raise ValueError("坐标必须为 0 到 1000 之间的数字。") from None
    if not (math.isfinite(xn) and math.isfinite(yn)):
        raise ValueError("坐标不能为 NaN 或无穷大。")
    if xn < 0.0 or xn > 1000.0 or yn < 0.0 or yn > 1000.0:
        raise ValueError("归一化坐标 x_norm 与 y_norm 必须在 0 到 1000 之间。")
    left, top, right, bottom = rect
    width = right - left
    height = bottom - top
    px = left + int(round((xn / 1000.0) * width))
    py = top + int(round((yn / 1000.0) * height))
    px = max(left, min(right - 1, px))
    py = max(top, min(bottom - 1, py))
    return (px, py)


def detect_high_risk_click(reason: str = "", high_risk: bool = False) -> Tuple[bool, str]:
    """Return `(True, trigger_reason)` if a click requires secondary confirmation."""
    if bool(high_risk):
        return True, "explicit_high_risk"
    clean = str(reason or "").strip().lower()
    if not clean:
        return False, ""
    for kw in HIGH_RISK_CLICK_KEYWORDS:
        if kw.lower() in clean:
            return True, kw
    return False, ""


def classify_enter_risk(
    win: Optional[Dict[str, Any]],
    *,
    target_hint: str = "",
) -> Tuple[bool, str]:
    """Classify whether `press_enter=True` on `win` is high-risk (outbound chat/mail/payment) or low-risk (search/edit).

    Guarantees:
    - Exact process/stem check (`qq.exe` != `qqmusic.exe`): QQMusic.exe, CloudMusic.exe, Chrome/Edge search,
      Explorer, VS Code, Notepad, Obsidian are classified as low-risk search/newline enters.
    - Outbound chat/mail apps (`WeChat`/`Weixin`/`QQ.exe`/`TIM`/`Feishu`/`Lark`/`DingTalk`/`Telegram`/
      `Discord`/`Slack`/`Outlook`/`Thunderbird`/`Foxmail`) or payment/checkout/mail titles are strictly
      classified as high-risk and require confirmation when `confirm_high_risk=True`.
    - Fails closed (`True, "unknown_active_window"`) if neither window metadata nor target hint is available.
    """
    proc_raw = ""
    title_raw = ""
    if isinstance(win, dict):
        proc_raw = str(win.get("process_name") or "").strip().lower()
        title_raw = str(win.get("title") or "").strip().lower()

    hint_raw = str(target_hint or "").strip().lower()

    if not proc_raw and not title_raw and not hint_raw:
        return True, "unknown_active_window"

    # 1. Exact process name / stem matching (strictly separates qq.exe from qqmusic.exe!)
    if proc_raw:
        proc_base = os.path.basename(proc_raw)
        proc_stem = proc_base[:-4] if proc_base.endswith(".exe") else proc_base
        if proc_base in OUTBOUND_SEND_PROCESS_EXACT or proc_stem in OUTBOUND_SEND_PROCESS_EXACT:
            return True, f"process:{proc_base}"

    # 2. Check target_hint exact process/app token if window process wasn't matched
    if hint_raw and not proc_raw:
        hint_base = os.path.basename(hint_raw)
        hint_stem = hint_base[:-4] if hint_base.endswith(".exe") else hint_base
        if hint_base in OUTBOUND_SEND_PROCESS_EXACT or hint_stem in OUTBOUND_SEND_PROCESS_EXACT:
            return True, f"target_hint:{hint_base}"

    # 3. Title (and fallback hint) keyword + token-boundary matching (catches web chat/mail & payment pages)
    text_to_scan = title_raw if title_raw else hint_raw
    if text_to_scan:
        for kw in OUTBOUND_SEND_TITLE_KEYWORDS:
            if kw in text_to_scan:
                return True, f"title:{kw}"
        if _QQ_CHAT_TITLE_RE.search(text_to_scan):
            return True, "title:qq"
        if _TIM_CHAT_TITLE_RE.search(text_to_scan):
            return True, "title:tim"
        if _MAIL_TITLE_RE.search(text_to_scan):
            return True, "title:mail"

    return False, "non_sensitive_window"


def normalize_and_validate_hotkey(keys: Any) -> Dict[str, Any]:
    """Normalize a hotkey string/list and classify it against explicit blocklist & safe allowlist."""
    if isinstance(keys, (list, tuple)):
        raw = "+".join(str(k or "").strip() for k in keys if str(k or "").strip())
    else:
        raw = str(keys or "").strip()
    if not raw:
        return {
            "ok": False,
            "blocked": False,
            "error_code": "empty_hotkey",
            "error": "快捷键参数 keys 不能为空。",
        }
    norm_raw = re.sub(r"\+\s*\+\s*$", "+=", raw)
    parts = [p.strip().lower() for p in re.split(r"[\+\s]+", norm_raw) if p.strip()]
    if not parts:
        return {
            "ok": False,
            "blocked": False,
            "error_code": "empty_hotkey",
            "error": "快捷键参数 keys 无效。",
        }
    mapped = [_HOTKEY_TOKEN_ALIASES.get(p, p) for p in parts]
    mods: List[str] = []
    non_mods: List[str] = []
    for tok in mapped:
        if tok in _MODIFIER_ORDER:
            if tok not in mods:
                mods.append(tok)
        else:
            non_mods.append(tok)
    ordered_mods = [m for m in _MODIFIER_ORDER if m in mods]
    canonical = "+".join(ordered_mods + non_mods)

    if canonical in DANGEROUS_HOTKEYS or "win" in ordered_mods:
        return {
            "ok": False,
            "blocked": True,
            "canonical": canonical,
            "error_code": "dangerous_hotkey_blocked",
            "error": f"出于安全策略，已显式拒绝危险系统组合键：{canonical}",
        }

    spec = SAFE_HOTKEY_SPECS.get(canonical)
    if spec is None:
        return {
            "ok": False,
            "blocked": True,
            "canonical": canonical,
            "error_code": "hotkey_not_allowed",
            "error": f"快捷键「{canonical}」不在白名单安全按键范围内，已拒绝执行。",
        }

    vks, category, extended = spec
    return {
        "ok": True,
        "blocked": False,
        "canonical": canonical,
        "vks": vks,
        "category": category,
        "extended": extended,
    }


def find_matching_windows(
    windows: Sequence[Dict[str, Any]],
    query: str,
    *,
    skip_shell: bool = True,
    skip_self: bool = False,
    self_pid: Optional[int] = None,
    min_score: int = 1,
    session_ledger: Optional[SessionActionLedger] = None,
) -> List[Dict[str, Any]]:
    """Return all matching top-level windows sorted by session-weighted `(score DESC, recency DESC, z_order ASC)`."""
    scored: List[Tuple[int, int, float, int, Dict[str, Any], Dict[str, Any], bool, bool]] = []
    for idx, win in enumerate(windows):
        if not isinstance(win, dict):
            continue
        if skip_shell and is_protected_shell_window(win):
            continue
        if skip_self and is_self_parasite_window(win, self_pid=self_pid):
            continue
        det = _score_window_match_detail(win, query)
        score = int(det["score"])
        if score < min_score and is_generic_browser_query(query) and is_known_browser_window(win):
            score = 78 if win.get("minimized") else 85
            det = {**det, "score": score, "generic_browser_match": True}
        win_hwnd = int(win.get("hwnd") or 0)
        agent_opened = False
        agent_touched = False
        touched_ts = 0.0
        if session_ledger is not None and win_hwnd > 0:
            entry = session_ledger.get_window_entry(win_hwnd)
            if entry is not None:
                agent_opened = bool(entry.get("opened_by_agent"))
                agent_touched = True
                touched_ts = -float(entry.get("age_s") or 0.0)
                # Also allow matching against keywords recorded when agent opened/searched this window
                if score < min_score and query:
                    ql = query.strip().lower()
                    kws = [str(k).lower() for k in (entry.get("keywords") or [])]
                    if any(ql in kw or kw in ql for kw in kws if kw):
                        score = max(score, 75)
        if score >= min_score:
            eff_score = score + (25 if agent_opened else (10 if agent_touched else 0))
            scored.append((eff_score, 1 if agent_opened else 0, touched_ts, -idx, det, win, agent_opened, agent_touched))
    scored.sort(key=lambda x: (x[0], x[1], x[2], x[3]), reverse=True)
    out: List[Dict[str, Any]] = []
    for eff_score, _opened_flag, touched_ts, _neg_idx, det, win, agent_opened, agent_touched in scored:
        item = dict(win)
        item["_match_score"] = eff_score
        item["_base_match_score"] = int(det["score"])
        item["_sub_token_hit"] = bool(det["sub_token_hit"])
        item["_exact_subtitle_hit"] = bool(det["exact_subtitle_hit"])
        item["_agent_opened"] = agent_opened
        item["_agent_touched"] = agent_touched
        item["_agent_touched_ts"] = touched_ts
        out.append(item)
    return out


def should_disambiguate_windows(matches: Sequence[Dict[str, Any]], query: str = "") -> bool:
    """Return True when >= 2 high-score windows match without a unique session-owned or exact sub-title winner."""
    high = [m for m in matches if int(m.get("_match_score") or 0) >= 55]
    if len(high) < 2:
        return False
    top = high[0]
    second = high[1]
    # Prefer a unique session agent-opened window over unrelated background windows
    if top.get("_agent_opened") and not second.get("_agent_opened"):
        return False
    top_score = int(top.get("_match_score") or 0)
    second_score = int(second.get("_match_score") or 0)
    # Unique exact sub-title hit (e.g. "微信登录" matching "微信 - 登录" over generic "微信")
    if top_score - second_score >= 20:
        return False
    if top.get("_exact_subtitle_hit") and not second.get("_exact_subtitle_hit"):
        return False
    # Multiple windows of the same process or same high match tier -> disambiguation required!
    return True


def find_best_matching_window(
    windows: Sequence[Dict[str, Any]],
    query: str,
    *,
    skip_shell: bool = True,
) -> Optional[Dict[str, Any]]:
    """Fuzzy-match top-level window by title or process_name (compat wrapper over `find_matching_windows`)."""
    matches = find_matching_windows(windows, query, skip_shell=skip_shell)
    if not matches:
        return None
    best = dict(matches[0])
    best.pop("_match_score", None)
    best.pop("_sub_token_hit", None)
    best.pop("_exact_subtitle_hit", None)
    return best


# ── Local Full AppIndex Cache (L2 Universal Discovery + L3 Fuzzy Top-3) ──────────


class AppIndex:
    """TTL-cached local Windows application index (Get-StartApps + Shortcuts + Registry + Synonym Map).

    - TTL default 600s in RAM; zero disk persistence.
    - Supports injectable `provider` so unit tests NEVER invoke PowerShell or touch the real filesystem/registry.
    - `SAFE_APP_SPECS` acts only as a Chinese/English synonym enrichment dictionary, NEVER as a hard allowlist.
    - Dangerous commands and script extensions remain strictly blocked.
    """

    _SHORTCUT_IGNORE_TOKENS = ("卸载", "uninstall", "uninst", "修复", "repair", "readme", "帮助", "manual", "license")
    _SAFE_UWP_ID_RE = re.compile(r"^[A-Za-z0-9._!\-]+$")

    def __init__(
        self,
        *,
        ttl_s: float = APP_INDEX_DEFAULT_TTL_S,
        provider: Optional[Callable[[], Sequence[Dict[str, Any]]]] = None,
    ):
        self.ttl_s = max(1.0, float(ttl_s))
        self._provider = provider
        self._lock = threading.RLock()
        self._entries: List[Dict[str, Any]] = []
        self._built_at: float = 0.0
        self._build_count: int = 0

    def invalidate(self) -> None:
        with self._lock:
            self._built_at = 0.0

    def peek_cached_entries(self) -> List[Dict[str, Any]]:
        """Non-blocking snapshot of discovered apps: returns custom-provider or already-cached entries only."""
        with self._lock:
            if self._entries:
                return list(self._entries)
            has_provider = self._provider is not None
        if has_provider:
            return self.get_entries()
        return []

    def warm_async(self) -> bool:
        """Kick off a non-blocking background AppIndex scan if not yet cached."""
        with self._lock:
            if self._built_at > 0 and (time.monotonic() - self._built_at) < self.ttl_s:
                return False
            if getattr(self, "_warming", False):
                return False
            self._warming = True

        def _bg() -> None:
            try:
                self.get_entries()
            except Exception:
                pass
            finally:
                with self._lock:
                    self._warming = False

        threading.Thread(target=_bg, name="app-index-warm", daemon=True).start()
        return True

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            age_s = round(max(0.0, time.monotonic() - self._built_at), 1) if self._built_at > 0 else None
            return {
                "entry_count": len(self._entries),
                "build_count": self._build_count,
                "ttl_s": self.ttl_s,
                "cache_age_s": age_s,
                "has_custom_provider": self._provider is not None,
            }

    @classmethod
    def _is_entry_safe(cls, entry: Dict[str, Any]) -> bool:
        name = str(entry.get("name") or "").strip()
        kind = str(entry.get("kind") or "").strip().lower()
        target = str(entry.get("target") or "").strip()
        if not name or not target or kind not in ("exe", "shortcut", "uwp", "uri"):
            return False
        if kind == "uri":
            if not re.match(r"^[a-zA-Z][a-zA-Z0-9+\-.]*:$", target) and not target.startswith("ms-settings:"):
                return False
            return True
        if kind == "uwp":
            app_id = str(entry.get("app_id") or "").strip()
            if not app_id and target.lower().startswith("shell:appsfolder\\"):
                app_id = target[len("shell:AppsFolder\\") :].strip()
            if not app_id or not cls._SAFE_UWP_ID_RE.fullmatch(app_id):
                return False
            return True
        # exe or shortcut
        if SHELL_INJECTION_RE.search(target):
            return False
        p = Path(target)
        suf = p.suffix.lower()
        if suf in FORBIDDEN_EXTENSIONS:
            return False
        if kind == "exe" and suf != ".exe":
            return False
        if kind == "shortcut" and suf != ".lnk":
            return False
        stem = p.stem.lower()
        if stem in DANGEROUS_APP_TOKENS:
            return False
        return True

    @classmethod
    def _enrich_entry(cls, raw: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if not isinstance(raw, dict):
            return None
        name = str(raw.get("name") or raw.get("display_name") or "").strip()
        kind = str(raw.get("kind") or "exe").strip().lower()
        target = str(raw.get("target") or raw.get("path") or "").strip()
        app_id = str(raw.get("app_id") or "").strip()
        source = str(raw.get("source") or "custom_provider").strip()
        if kind == "uwp" and app_id and not target:
            target = f"shell:AppsFolder\\{app_id}"
        entry: Dict[str, Any] = {
            "name": name,
            "kind": kind,
            "target": target,
            "app_id": app_id,
            "source": source,
            "aliases": [str(a).strip() for a in (raw.get("aliases") or ()) if str(a).strip()],
        }
        if not cls._is_entry_safe(entry):
            return None
        # Attach synonym aliases from SAFE_APP_SPECS when name/exe stem matches
        aliases_l = {name.lower(), *(a.lower() for a in entry["aliases"])}
        exe_stem = ""
        if kind in ("exe", "shortcut"):
            exe_stem = Path(target).stem.lower()
            if exe_stem:
                aliases_l.add(exe_stem)
        for canon, spec in SAFE_APP_SPECS.items():
            spec_aliases = {str(a).lower() for a in spec.get("aliases", ())}
            spec_exes = {str(e).lower() for e in spec.get("exes", ())}
            spec_stems = {e[:-4] if e.endswith(".exe") else e for e in spec_exes}
            if (aliases_l & spec_aliases) or (exe_stem and exe_stem in spec_stems):
                aliases_l.add(canon)
                aliases_l.update(spec_aliases)
                aliases_l.update(spec_stems)
        entry["aliases"] = sorted(a for a in aliases_l if a)
        return entry

    def _scan_get_start_apps(self) -> List[Dict[str, Any]]:
        if os.name != "nt":
            return []
        entries: List[Dict[str, Any]] = []
        try:
            creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            proc = subprocess.run(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; Get-StartApps | ConvertTo-Json -Compress",
                ],
                shell=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=6.0,
                creationflags=creation_flags,
            )
            if proc.returncode != 0 or not proc.stdout.strip():
                return []
            parsed = json.loads(proc.stdout.strip())
            items = [parsed] if isinstance(parsed, dict) else (parsed if isinstance(parsed, list) else [])
            for item in items:
                if not isinstance(item, dict):
                    continue
                name = str(item.get("Name") or "").strip()
                app_id = str(item.get("AppID") or "").strip()
                if not name or not app_id:
                    continue
                name_l = name.lower()
                if any(tok in name_l for tok in self._SHORTCUT_IGNORE_TOKENS):
                    continue
                exp = os.path.expandvars(app_id.strip('"'))
                if exp.lower().endswith(".exe") and Path(exp).is_file():
                    entries.append({"name": name, "kind": "exe", "target": exp, "source": "start_apps"})
                elif self._SAFE_UWP_ID_RE.fullmatch(app_id):
                    entries.append(
                        {
                            "name": name,
                            "kind": "uwp",
                            "app_id": app_id,
                            "target": f"shell:AppsFolder\\{app_id}",
                            "source": "start_apps_uwp",
                        }
                    )
        except Exception:
            pass
        return entries

    def _scan_shortcuts(self) -> List[Dict[str, Any]]:
        if os.name != "nt":
            return []
        entries: List[Dict[str, Any]] = []
        roots: List[Tuple[Path, str]] = []
        for env_key in ("APPDATA", "PROGRAMDATA"):
            base = (os.environ.get(env_key) or "").strip()
            if base:
                p = Path(base) / "Microsoft" / "Windows" / "Start Menu" / "Programs"
                if p.is_dir():
                    roots.append((p, "start_menu_shortcut"))
        for env_key in ("USERPROFILE", "PUBLIC"):
            base = (os.environ.get(env_key) or "").strip()
            if base:
                p = Path(base) / "Desktop"
                if p.is_dir():
                    roots.append((p, "desktop_shortcut"))
        for root, src in roots:
            try:
                it = root.rglob("*.lnk") if src == "start_menu_shortcut" else root.glob("*.lnk")
                for entry in it:
                    if not entry.is_file():
                        continue
                    stem = entry.stem.strip()
                    if not stem or any(tok in stem.lower() for tok in self._SHORTCUT_IGNORE_TOKENS):
                        continue
                    entries.append({"name": stem, "kind": "shortcut", "target": str(entry), "source": src})
            except OSError:
                continue
        return entries

    def _scan_registry_apps(self) -> List[Dict[str, Any]]:
        if os.name != "nt" or winreg is None:
            return []
        entries: List[Dict[str, Any]] = []
        view_flags = [winreg.KEY_READ]
        for flag_name in ("KEY_WOW64_64KEY", "KEY_WOW64_32KEY"):
            fv = getattr(winreg, flag_name, 0)
            if fv:
                view_flags.append(winreg.KEY_READ | fv)

        # 1) App Paths
        app_paths_sub = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths"
        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            for access in view_flags:
                try:
                    with winreg.OpenKey(hive, app_paths_sub, 0, access) as root_k:
                        i = 0
                        while i < 500:
                            try:
                                sub_name = winreg.EnumKey(root_k, i)
                            except OSError:
                                break
                            i += 1
                            try:
                                with winreg.OpenKey(root_k, sub_name, 0, access) as sk:
                                    val, _ = winreg.QueryValueEx(sk, None)
                                    cand = os.path.expandvars(str(val or "").strip().strip('"'))
                                    if cand and Path(cand).suffix.lower() == ".exe" and Path(cand).is_file():
                                        stem = Path(sub_name).stem or Path(cand).stem
                                        entries.append(
                                            {"name": stem, "kind": "exe", "target": cand, "source": "app_paths_registry"}
                                        )
                            except OSError:
                                continue
                except OSError:
                    continue

        # 2) Uninstall entries (DisplayName + DisplayIcon .exe)
        uninst_sub = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"
        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            for access in view_flags:
                try:
                    with winreg.OpenKey(hive, uninst_sub, 0, access) as root_k:
                        i = 0
                        while i < 800:
                            try:
                                sub_name = winreg.EnumKey(root_k, i)
                            except OSError:
                                break
                            i += 1
                            try:
                                with winreg.OpenKey(root_k, sub_name, 0, access) as sk:
                                    disp_name, _ = winreg.QueryValueEx(sk, "DisplayName")
                                    disp_name = str(disp_name or "").strip()
                                    if not disp_name or any(tok in disp_name.lower() for tok in self._SHORTCUT_IGNORE_TOKENS):
                                        continue
                                    exe_cand = ""
                                    try:
                                        icon_raw, _ = winreg.QueryValueEx(sk, "DisplayIcon")
                                        icon_str = os.path.expandvars(str(icon_raw or "").strip())
                                        icon_str = icon_str.split(",")[0].strip().strip('"')
                                        if icon_str.lower().endswith(".exe") and Path(icon_str).is_file():
                                            if not any(tok in Path(icon_str).stem.lower() for tok in self._SHORTCUT_IGNORE_TOKENS):
                                                exe_cand = icon_str
                                    except OSError:
                                        pass
                                    if exe_cand:
                                        entries.append(
                                            {"name": disp_name, "kind": "exe", "target": exe_cand, "source": "uninstall_registry"}
                                        )
                            except OSError:
                                continue
                except OSError:
                    continue
        return entries

    def _scan_safe_spec_fallbacks(self) -> List[Dict[str, Any]]:
        entries: List[Dict[str, Any]] = []
        for canon, spec in SAFE_APP_SPECS.items():
            disp = str(spec.get("display_name") or canon)
            aliases = [canon, *(str(a) for a in spec.get("aliases", ()))]
            if spec.get("uri"):
                entries.append(
                    {
                        "name": disp,
                        "kind": "uri",
                        "target": str(spec["uri"]),
                        "source": "safe_uri_alias",
                        "aliases": aliases,
                    }
                )
                continue
            for p_tmpl in spec.get("known_paths", ()):
                cand = os.path.expandvars(p_tmpl)
                if cand and Path(cand).is_file():
                    entries.append(
                        {
                            "name": disp,
                            "kind": "exe",
                            "target": cand,
                            "source": "known_path",
                            "aliases": aliases,
                        }
                    )
                    break
            else:
                for exe in spec.get("exes", ()):
                    hit = shutil.which(exe)
                    if hit and Path(hit).suffix.lower() == ".exe":
                        entries.append(
                            {
                                "name": disp,
                                "kind": "exe",
                                "target": hit,
                                "source": "path_which",
                                "aliases": aliases,
                            }
                        )
                        break
        return entries

    def get_entries(self, *, force_refresh: bool = False) -> List[Dict[str, Any]]:
        now = time.monotonic()
        with self._lock:
            if not force_refresh and self._built_at > 0 and (now - self._built_at) < self.ttl_s:
                return list(self._entries)

        raw_items: List[Dict[str, Any]] = []
        if self._provider is not None:
            raw_items.extend(self._provider() or ())
        else:
            raw_items.extend(self._scan_get_start_apps())
            raw_items.extend(self._scan_shortcuts())
            raw_items.extend(self._scan_registry_apps())
            raw_items.extend(self._scan_safe_spec_fallbacks())

        dedup: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for item in raw_items:
            enriched = self._enrich_entry(item)
            if enriched is None:
                continue
            key = (enriched["kind"], enriched["target"].lower())
            if key not in dedup:
                dedup[key] = enriched
            else:
                merged_al = sorted(set(dedup[key]["aliases"]) | set(enriched["aliases"]))
                dedup[key]["aliases"] = merged_al

        result = list(dedup.values())
        with self._lock:
            self._entries = result
            self._built_at = time.monotonic()
            self._build_count += 1
        return list(result)

    def search(self, query: str, *, top_k: int = 3) -> Dict[str, Any]:
        parsed = clean_app_or_window_query(query)
        cleaned = parsed["cleaned"] or parsed["raw"]
        app_tok = parsed["app_token"] or cleaned
        query_terms = list(
            dict.fromkeys(
                [
                    *_expand_query_aliases(cleaned),
                    *_expand_query_aliases(app_tok),
                    cleaned.lower(),
                    app_tok.lower(),
                ]
            )
        )
        query_terms = [t for t in query_terms if t]
        entries = self.get_entries()
        if not query_terms or not entries:
            return {"best": None, "candidates": [], "cleaned_query": cleaned}

        scored: List[Tuple[float, int, Dict[str, Any]]] = []
        source_rank = {
            "start_apps": 5,
            "start_apps_uwp": 4,
            "app_paths_registry": 4,
            "known_path": 3,
            "start_menu_shortcut": 3,
            "desktop_shortcut": 2,
            "uninstall_registry": 2,
            "path_which": 2,
            "safe_uri_alias": 5,
        }
        for entry in entries:
            name_l = entry["name"].lower()
            al_list = [name_l, *(str(a).lower() for a in entry.get("aliases", ()))]
            if entry["kind"] in ("exe", "shortcut"):
                al_list.append(Path(entry["target"]).stem.lower())
            al_list = list(dict.fromkeys(a for a in al_list if a))

            best_s = 0.0
            for qt in query_terms:
                for cand_name in al_list:
                    if cand_name == qt:
                        best_s = max(best_s, 100.0)
                    elif cand_name.startswith(qt) or qt.startswith(cand_name):
                        ratio = min(len(qt), len(cand_name)) / max(1, max(len(qt), len(cand_name)))
                        best_s = max(best_s, 78.0 + 14.0 * ratio)
                    elif len(qt) >= 2 and qt in cand_name:
                        best_s = max(best_s, 74.0)
                    elif len(cand_name) >= 2 and cand_name in qt:
                        best_s = max(best_s, 70.0)
                    else:
                        seq_r = difflib.SequenceMatcher(None, qt, cand_name).ratio()
                        # Character overlap bonus for short Chinese app names
                        ch_overlap = len(set(qt) & set(cand_name)) / max(1, len(set(qt)))
                        sim = max(seq_r, ch_overlap * 0.72) * 68.0
                        best_s = max(best_s, sim)

            if best_s >= 25.0:
                prio = source_rank.get(entry.get("source", ""), 1)
                scored.append((round(best_s, 1), prio, entry))

        scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
        top_candidates: List[Dict[str, Any]] = []
        seen_names: set[str] = set()
        for sc, _prio, ent in scored:
            nm_key = ent["name"].lower()
            if nm_key in seen_names:
                continue
            seen_names.add(nm_key)
            top_candidates.append(
                {
                    "name": ent["name"],
                    "kind": ent["kind"],
                    "target": ent["target"],
                    "source": ent["source"],
                    "score": sc,
                }
            )
            if len(top_candidates) >= max(1, int(top_k)):
                break

        best_entry: Optional[Dict[str, Any]] = None
        if scored and scored[0][0] >= 70.0:
            best_entry = {**scored[0][2], "score": scored[0][0]}
        return {
            "best": best_entry,
            "candidates": top_candidates,
            "cleaned_query": cleaned,
        }


# ── Executor Interface (Real Win32 vs Isolated Mock/Blocked) ─────────────────────


class DesktopExecutor(Protocol):
    def open_app(self, app_name: str, *, is_aborted: Callable[[], bool]) -> Dict[str, Any]: ...
    def list_windows(self, filter_text: str = "") -> List[Dict[str, Any]]: ...
    def focus_window(self, hwnd: int, window_info: Dict[str, Any], *, is_aborted: Callable[[], bool]) -> Dict[str, Any]: ...
    def window_action(
        self,
        action: str,
        hwnd: int,
        window_info: Dict[str, Any],
        *,
        is_aborted: Callable[[], bool],
    ) -> Dict[str, Any]: ...
    def open_url(self, url: str, *, is_aborted: Callable[[], bool]) -> Dict[str, Any]: ...
    def type_text(
        self,
        text: str,
        *,
        press_enter: bool = False,
        clear_first: bool = False,
        target_window: Optional[Dict[str, Any]] = None,
        is_aborted: Callable[[], bool],
    ) -> Dict[str, Any]: ...
    def close_window_graceful(
        self,
        hwnd: int,
        window_info: Dict[str, Any],
        *,
        is_aborted: Callable[[], bool],
    ) -> Dict[str, Any]: ...
    def click_at(
        self,
        x: int,
        y: int,
        *,
        button: str = "left",
        is_aborted: Callable[[], bool],
    ) -> Dict[str, Any]: ...
    def send_hotkey(
        self,
        canonical_keys: str,
        vks: Sequence[int],
        *,
        extended: bool = False,
        is_aborted: Callable[[], bool],
    ) -> Dict[str, Any]: ...


class NullBlockedDesktopExecutor:
    """Fail-closed default executor for isolated `--fake-mic` mode when no mock is injected.

    Guarantees ZERO real Win32 / clipboard / browser / process side effects in tests.
    """

    def open_app(self, app_name: str, *, is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        return {"ok": False, "error_code": "isolated_executor_blocked", "error": "隔离测试模式禁止真实桌面操控。"}

    def list_windows(self, filter_text: str = "") -> List[Dict[str, Any]]:
        return []

    def focus_window(self, hwnd: int, window_info: Dict[str, Any], *, is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        return {"ok": False, "error_code": "isolated_executor_blocked", "error": "隔离测试模式禁止真实切窗。"}

    def window_action(
        self,
        action: str,
        hwnd: int,
        window_info: Dict[str, Any],
        *,
        is_aborted: Callable[[], bool],
    ) -> Dict[str, Any]:
        return {"ok": False, "error_code": "isolated_executor_blocked", "error": "隔离测试模式禁止真实窗口缩放与最小化。"}

    def open_url(self, url: str, *, is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        return {"ok": False, "error_code": "isolated_executor_blocked", "error": "隔离测试模式禁止打开真实浏览器。"}

    def type_text(
        self,
        text: str,
        *,
        press_enter: bool = False,
        clear_first: bool = False,
        target_window: Optional[Dict[str, Any]] = None,
        is_aborted: Callable[[], bool],
    ) -> Dict[str, Any]:
        return {"ok": False, "error_code": "isolated_executor_blocked", "error": "隔离测试模式禁止真实键鼠输入。"}

    def close_window_graceful(
        self,
        hwnd: int,
        window_info: Dict[str, Any],
        *,
        is_aborted: Callable[[], bool],
    ) -> Dict[str, Any]:
        return {"ok": False, "error_code": "isolated_executor_blocked", "error": "隔离测试模式禁止关闭真实窗口。"}

    def click_at(
        self,
        x: int,
        y: int,
        *,
        button: str = "left",
        is_aborted: Callable[[], bool],
    ) -> Dict[str, Any]:
        return {"ok": False, "error_code": "isolated_executor_blocked", "error": "隔离测试模式禁止真实鼠标点击。"}

    def send_hotkey(
        self,
        canonical_keys: str,
        vks: Sequence[int],
        *,
        extended: bool = False,
        is_aborted: Callable[[], bool],
    ) -> Dict[str, Any]:
        return {"ok": False, "error_code": "isolated_executor_blocked", "error": "隔离测试模式禁止发送真实系统快捷键。"}

    def drag_to(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        *,
        duration_ms: int = 220,
        is_aborted: Callable[[], bool],
    ) -> Dict[str, Any]:
        return {"ok": False, "error_code": "isolated_executor_blocked", "error": "隔离测试模式禁止真实鼠标拖拽。"}

    def scroll_at(
        self,
        x: Optional[int],
        y: Optional[int],
        delta: int,
        *,
        is_aborted: Callable[[], bool],
    ) -> Dict[str, Any]:
        return {"ok": False, "error_code": "isolated_executor_blocked", "error": "隔离测试模式禁止真实鼠标滚轮。"}

    def get_screen_rect(self) -> Optional[Tuple[int, int, int, int]]:
        return (0, 0, 1920, 1080)

    def hide_window(self, hwnd: int) -> bool:
        """Temporarily hide a window (e.g. parasite floating overlay dodging a click point) via SW_HIDE."""
        if os.name != "nt" or not hwnd:
            return False
        try:
            _user32.ShowWindow(int(hwnd), _SW_HIDE)
            return True
        except Exception:
            return False

    def show_window_noactivate(self, hwnd: int) -> bool:
        """Restore a temporarily hidden window without stealing foreground focus via SW_SHOWNOACTIVATE."""
        if os.name != "nt" or not hwnd:
            return False
        try:
            _user32.ShowWindow(int(hwnd), _SW_SHOWNOACTIVATE)
            return True
        except Exception:
            return False

    def window_at_point(self, x: int, y: int) -> Optional[Dict[str, Any]]:
        return None


# ── Real Windows ctypes / Win32 Executor ─────────────────────────────────────────

if os.name == "nt":
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _SW_HIDE = 0
    _SW_MAXIMIZE = 3
    _SW_SHOWNOACTIVATE = 4
    _SW_SHOW = 5
    _SW_MINIMIZE = 6
    _SW_RESTORE = 9
    _GWL_EXSTYLE = -20
    _WS_EX_TOOLWINDOW = 0x00000080
    _WM_CLOSE = 0x0010
    _WM_SYSCOMMAND = 0x0112
    _SC_MINIMIZE = 0xF020
    _MONITOR_DEFAULTTONEAREST = 2
    _SWP_NOZORDER = 0x0004
    _SWP_NOACTIVATE = 0x0010
    _SWP_SHOWWINDOW = 0x0040
    _TH32CS_SNAPPROCESS = 0x00000002
    _INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value
    _CF_UNICODETEXT = 13
    _GMEM_MOVEABLE = 0x0002
    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    _INPUT_MOUSE = 0
    _INPUT_KEYBOARD = 1
    _KEYEVENTF_EXTENDEDKEY = 0x0001
    _KEYEVENTF_KEYUP = 0x0002
    _MOUSEEVENTF_LEFTDOWN = 0x0002
    _MOUSEEVENTF_LEFTUP = 0x0004
    _MOUSEEVENTF_RIGHTDOWN = 0x0008
    _MOUSEEVENTF_RIGHTUP = 0x0010
    _MOUSEEVENTF_WHEEL = 0x0800
    _GA_ROOT = 2
    _GW_OWNER = 4
    _ASFW_ANY = 0xFFFFFFFF
    _VK_LBUTTON = 0x01
    _VK_RBUTTON = 0x02
    _VK_ESCAPE = 0x1B
    _VK_CONTROL = 0x11
    _VK_MENU = 0x12
    _VK_A = 0x41
    _VK_V = 0x56
    _VK_W = 0x57
    _VK_RETURN = 0x0D

    class _LASTINPUTINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]

    class _PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_void_p),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    _ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32

    class _RECT(ctypes.Structure):
        _fields_ = [
            ("left", wintypes.LONG),
            ("top", wintypes.LONG),
            ("right", wintypes.LONG),
            ("bottom", wintypes.LONG),
        ]

    class _MONITORINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("rcMonitor", _RECT),
            ("rcWork", _RECT),
            ("dwFlags", wintypes.DWORD),
        ]

    class _MOUSEINPUT(ctypes.Structure):
        _fields_ = [
            ("dx", wintypes.LONG),
            ("dy", wintypes.LONG),
            ("mouseData", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", _ULONG_PTR),
        ]

    class _KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ("wVk", wintypes.WORD),
            ("wScan", wintypes.WORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", _ULONG_PTR),
        ]

    class _HARDWAREINPUT(ctypes.Structure):
        _fields_ = [
            ("uMsg", wintypes.DWORD),
            ("wParamL", wintypes.WORD),
            ("wParamH", wintypes.WORD),
        ]

    class _INPUT_UNION(ctypes.Union):
        _fields_ = [
            ("mi", _MOUSEINPUT),
            ("ki", _KEYBDINPUT),
            ("hi", _HARDWAREINPUT),
        ]

    class _INPUT(ctypes.Structure):
        _fields_ = [
            ("type", wintypes.DWORD),
            ("union", _INPUT_UNION),
        ]

    _kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    _kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    _kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    _kernel32.GlobalLock.restype = wintypes.LPVOID
    _kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    _kernel32.GlobalUnlock.restype = wintypes.BOOL
    _kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    _kernel32.GlobalFree.restype = wintypes.HGLOBAL
    _kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    _kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    _kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    _kernel32.Process32FirstW.restype = wintypes.BOOL
    _kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    _kernel32.Process32NextW.restype = wintypes.BOOL
    _user32.OpenClipboard.argtypes = [wintypes.HWND]
    _user32.OpenClipboard.restype = wintypes.BOOL
    _user32.CloseClipboard.argtypes = []
    _user32.CloseClipboard.restype = wintypes.BOOL
    _user32.EmptyClipboard.argtypes = []
    _user32.EmptyClipboard.restype = wintypes.BOOL
    _user32.GetClipboardData.argtypes = [wintypes.UINT]
    _user32.GetClipboardData.restype = wintypes.HANDLE
    _user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    _user32.SetClipboardData.restype = wintypes.HANDLE
    _user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
    _user32.IsClipboardFormatAvailable.restype = wintypes.BOOL
    _user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(_INPUT), ctypes.c_int]
    _user32.SendInput.restype = wintypes.UINT
    _user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    _user32.PostMessageW.restype = wintypes.BOOL
    _user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    _user32.ShowWindow.restype = wintypes.BOOL
    _user32.IsIconic.argtypes = [wintypes.HWND]
    _user32.IsIconic.restype = wintypes.BOOL
    _user32.IsZoomed.argtypes = [wintypes.HWND]
    _user32.IsZoomed.restype = wintypes.BOOL
    _user32.IsWindowVisible.argtypes = [wintypes.HWND]
    _user32.IsWindowVisible.restype = wintypes.BOOL
    _user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
    _user32.MonitorFromWindow.restype = wintypes.HMONITOR
    _user32.MonitorFromRect.argtypes = [ctypes.POINTER(_RECT), wintypes.DWORD]
    _user32.MonitorFromRect.restype = wintypes.HMONITOR
    _user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(_MONITORINFO)]
    _user32.GetMonitorInfoW.restype = wintypes.BOOL
    _user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(_RECT)]
    _user32.GetWindowRect.restype = wintypes.BOOL
    _user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    _user32.GetWindowLongW.restype = ctypes.c_long
    _user32.SetWindowPos.argtypes = [
        wintypes.HWND,
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    _user32.SetWindowPos.restype = wintypes.BOOL
    _user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
    _user32.SetCursorPos.restype = wintypes.BOOL
    _user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
    _user32.GetCursorPos.restype = wintypes.BOOL
    _user32.GetLastInputInfo.argtypes = [ctypes.POINTER(_LASTINPUTINFO)]
    _user32.GetLastInputInfo.restype = wintypes.BOOL
    _user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
    _user32.GetAsyncKeyState.restype = ctypes.c_short
    _user32.GetForegroundWindow.argtypes = []
    _user32.GetForegroundWindow.restype = wintypes.HWND
    _user32.WindowFromPoint.argtypes = [wintypes.POINT]
    _user32.WindowFromPoint.restype = wintypes.HWND
    _user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    _user32.GetAncestor.restype = wintypes.HWND
    _user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
    _user32.GetWindow.restype = wintypes.HWND
    _user32.AllowSetForegroundWindow.argtypes = [wintypes.DWORD]
    _user32.AllowSetForegroundWindow.restype = wintypes.BOOL
    _user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
    _user32.AttachThreadInput.restype = wintypes.BOOL
    _user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    _user32.SetForegroundWindow.restype = wintypes.BOOL
    _user32.BringWindowToTop.argtypes = [wintypes.HWND]
    _user32.BringWindowToTop.restype = wintypes.BOOL
    _user32.IsWindow.argtypes = [wintypes.HWND]
    _user32.IsWindow.restype = wintypes.BOOL


_UIA_TRAY_WAKE_SCRIPT = r'''
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$rawB64 = $env:ORCA_TRAY_NAMES_B64
if ([string]::IsNullOrWhiteSpace($rawB64)) {
  @{ok=$false; reason='empty_names'} | ConvertTo-Json -Compress
  exit 0
}
$names = @([System.Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($rawB64)) | ConvertFrom-Json)
if ($names.Count -eq 0) {
  @{ok=$false; reason='empty_names'} | ConvertTo-Json -Compress
  exit 0
}

function Match-TrayButton($container, $keywords) {
  if ($null -eq $container) { return $null }
  $btnCond = [System.Windows.Automation.PropertyCondition]::new(
    [System.Windows.Automation.AutomationElement]::ControlTypeProperty,
    [System.Windows.Automation.ControlType]::Button
  )
  $btns = $container.FindAll([System.Windows.Automation.TreeScope]::Descendants, $btnCond)
  foreach ($btn in $btns) {
    try {
      $cur = $btn.Current
      $bname = [string]$cur.Name
      if ([string]::IsNullOrWhiteSpace($bname)) { continue }
      $aid = [string]$cur.AutomationId
      # Never click a pinned taskbar launcher button (only real system tray notification icons)
      if ($aid -like 'Appid:*') { continue }
      $bnameL = $bname.ToLowerInvariant()
      foreach ($kw in $keywords) {
        $kwStr = [string]$kw
        if ([string]::IsNullOrWhiteSpace($kwStr)) { continue }
        if ($bnameL.Contains($kwStr.ToLowerInvariant())) {
          return $btn
        }
      }
    } catch { continue }
  }
  return $null
}

function Invoke-TrayElement($el) {
  if ($null -eq $el) { return $false }
  try {
    $pat = $null
    if ($el.TryGetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern, [ref]$pat)) {
      $pat.Invoke()
      return $true
    }
  } catch {}
  try {
    $pat = $null
    if ($el.TryGetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern, [ref]$pat)) {
      $pat.Select()
      return $true
    }
  } catch {}
  return $false
}

$root = [System.Windows.Automation.AutomationElement]::RootElement
$trayWndCond = [System.Windows.Automation.PropertyCondition]::new(
  [System.Windows.Automation.AutomationElement]::ClassNameProperty,
  'Shell_TrayWnd'
)
$shellTray = $root.FindFirst([System.Windows.Automation.TreeScope]::Children, $trayWndCond)
if ($null -eq $shellTray) {
  @{ok=$false; reason='shell_tray_not_found'} | ConvertTo-Json -Compress
  exit 0
}

$notifyCond = [System.Windows.Automation.PropertyCondition]::new(
  [System.Windows.Automation.AutomationElement]::ClassNameProperty,
  'TrayNotifyWnd'
)
$trayNotify = $shellTray.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $notifyCond)
$searchRoot = if ($null -ne $trayNotify) { $trayNotify } else { $shellTray }

# 1) Direct visible tray notification icon
$hit = Match-TrayButton $searchRoot $names
if ($null -ne $hit) {
  $invoked = Invoke-TrayElement $hit
  @{ok=$invoked; area='tray_notify'; button_name=[string]$hit.Current.Name; reason=$(if ($invoked) { 'invoked' } else { 'invoke_unsupported' })} | ConvertTo-Json -Compress
  exit 0
}

# 2) Hidden icons overflow flyout (Win11 TopLevelWindowForOverflowXamlIsland / Win10 NotifyIconOverflowWindow)
$chevronKeywords = @('显示隐藏的图标', '隐藏的图标', 'show hidden icons', 'notification chevron')
$chevron = Match-TrayButton $searchRoot $chevronKeywords
if ($null -eq $chevron) {
  @{ok=$false; reason='tray_button_not_found'} | ConvertTo-Json -Compress
  exit 0
}

if (-not (Invoke-TrayElement $chevron)) {
  @{ok=$false; reason='chevron_invoke_failed'} | ConvertTo-Json -Compress
  exit 0
}

Start-Sleep -Milliseconds 150
$overflowClasses = @('TopLevelWindowForOverflowXamlIsland', 'NotifyIconOverflowWindow')
$overflowHit = $null
foreach ($ocls in $overflowClasses) {
  $ocond = [System.Windows.Automation.PropertyCondition]::new(
    [System.Windows.Automation.AutomationElement]::ClassNameProperty,
    $ocls
  )
  $ownd = $root.FindFirst([System.Windows.Automation.TreeScope]::Children, $ocond)
  if ($null -ne $ownd) {
    $overflowHit = Match-TrayButton $ownd $names
    if ($null -ne $overflowHit) { break }
  }
}

if ($null -ne $overflowHit) {
  $invoked = Invoke-TrayElement $overflowHit
  @{ok=$invoked; area='tray_overflow'; button_name=[string]$overflowHit.Current.Name; reason=$(if ($invoked) { 'invoked' } else { 'invoke_unsupported' })} | ConvertTo-Json -Compress
  exit 0
}

# Close overflow flyout cleanly if icon was not found
[void](Invoke-TrayElement $chevron)
@{ok=$false; reason='tray_button_not_found_in_overflow'} | ConvertTo-Json -Compress
'''


def _wake_system_tray_button_uia_win32(
    target_names: Sequence[str],
    *,
    is_aborted: Callable[[], bool],
    timeout_s: float = 2.5,
) -> Dict[str, Any]:
    """Tier 2 real-Windows helper: find and natively invoke the app's system tray icon via UIA."""
    if os.name != "nt":
        return {"ok": False, "skipped": True, "reason": "non_windows"}
    if is_aborted():
        return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "动作已被急停中止。"}
    clean_names = [str(n).strip() for n in (target_names or ()) if str(n).strip()]
    if not clean_names:
        return {"ok": False, "reason": "empty_target_names"}
    payload_b64 = base64.b64encode(json.dumps(clean_names, ensure_ascii=False).encode("utf-8")).decode("ascii")
    env = dict(os.environ)
    env["ORCA_TRAY_NAMES_B64"] = payload_b64
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", _UIA_TRAY_WAKE_SCRIPT],
            shell=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(0.5, float(timeout_s)),
            env=env,
            creationflags=creation_flags,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "reason": "uia_tray_timeout"}
    except Exception as exc:
        return {"ok": False, "reason": f"uia_tray_exec_error:{exc}"}
    if is_aborted():
        return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "动作已被急停中止。"}
    raw_out = (proc.stdout or "").strip()
    if not raw_out:
        return {"ok": False, "reason": f"uia_tray_empty_output(rc={proc.returncode})"}
    for line in reversed(raw_out.splitlines()):
        line_s = line.strip()
        if line_s.startswith("{") and line_s.endswith("}"):
            try:
                parsed = json.loads(line_s)
                if isinstance(parsed, dict):
                    return parsed
            except Exception:
                continue
    return {"ok": False, "reason": "uia_tray_unparseable_output"}


class _PointerYield(Exception):
    def result(self, attempted: bool) -> Dict[str, Any]:
        stopped = str(self) == "emergency_stop"
        return {"ok": False, "aborted": True, "paused_by_user": not stopped,
                "error_code": "emergency_stopped" if stopped else "paused_by_user",
                "takeover_reason": str(self), "result_unknown": attempted,
                "error": "已急停。" if stopped else "检测到输入或无法核实鼠标位置，已交还控制权。"}


class _PointerLease:
    """Observe only. Never adopt a foreign position, even during a drag or cleanup."""

    def __init__(self, executor, is_aborted: Callable[[], bool], task: Optional[DesktopTask] = None):
        self.executor = executor
        self.is_aborted = is_aborted
        self.tick = task.tick if task else executor.get_last_input_tick()
        self.original = self.expected = task.cursor if task else executor.get_cursor_pos()
        self.attempted = False
        self.dragging = False

    def check(self) -> None:
        if self.is_aborted():
            raise _PointerYield("emergency_stop")
        active, reason = self.executor.is_user_input_active(own_drag=self.dragging)
        if active:
            raise _PointerYield(reason)
        if self.tick is None or self.executor.get_last_input_tick() != self.tick:
            raise _PointerYield("user_input_detected")
        cur_pos = self.executor.get_cursor_pos()
        if (self.expected is None or cur_pos is None
                or math.hypot(cur_pos[0] - self.expected[0], cur_pos[1] - self.expected[1]) > 2.0):
            raise _PointerYield("cursor_readback_mismatch")
        if self.is_aborted():
            raise _PointerYield("emergency_stop")

    def move(self, x: int, y: int) -> None:
        self.check()
        if not self.executor.set_cursor_pos(x, y):
            raise _PointerYield("cursor_move_failed")
        self.expected = (x, y)
        self.check()

    def sent(self) -> None:
        # Only SendInput may advance our input baseline, never a sleep or a readback.
        self.attempted = True
        self.tick = self.executor.get_last_input_tick()
        self.check()

    def wait(self, seconds: float) -> None:
        slices = max(1, math.ceil(seconds / 0.010))
        for _ in range(slices):
            time.sleep(seconds / slices)
            self.check()

    def restore(self) -> None:
        self.wait(0.005)
        if self.original != self.expected:
            self.move(*self.original)


class Win32DesktopExecutor:
    """Real Windows stdlib-only desktop executor (`ctypes` Win32 + `webbrowser` + `winreg`)."""

    _SHORTCUT_IGNORE_TOKENS = ("卸载", "uninstall", "uninst", "修复", "repair", "readme", "帮助")

    def __init__(
        self,
        *,
        app_index: Optional[AppIndex] = None,
        window_lister: Optional[Callable[[str], List[Dict[str, Any]]]] = None,
        process_provider: Optional[Callable[[], Sequence[Dict[str, Any]]]] = None,
        hidden_window_lister: Optional[Callable[[Sequence[int]], List[Dict[str, Any]]]] = None,
        restore_hidden_window_fn: Optional[Callable[[int, Dict[str, Any], Callable[[], bool]], Dict[str, Any]]] = None,
        user32_api: Optional[Any] = None,
        tray_icon_waker: Optional[Callable[[Sequence[str], Callable[[], bool]], Dict[str, Any]]] = None,
        tray_hotkey_sender: Optional[Callable[[str, Sequence[int], Callable[[], bool]], Dict[str, Any]]] = None,
        focus_fn: Optional[Callable[[int, Dict[str, Any], Callable[[], bool]], Dict[str, Any]]] = None,
        launcher_fn: Optional[Callable[[str, str], Dict[str, Any]]] = None,
        default_browser_provider: Optional[Callable[[], Optional[Dict[str, str]]]] = None,
        self_pid: Optional[int] = None,
    ):
        self.app_index: AppIndex = app_index if app_index is not None else AppIndex()
        self._window_lister = window_lister
        self._process_provider = process_provider
        self._hidden_window_lister = hidden_window_lister
        self._restore_hidden_window_fn = restore_hidden_window_fn
        self._user32_api = user32_api
        self._tray_icon_waker = tray_icon_waker
        self._tray_hotkey_sender = tray_hotkey_sender
        self._focus_fn = focus_fn
        self._launcher_fn = launcher_fn
        self._default_browser_provider = default_browser_provider
        self._self_pid = self_pid

    def _is_real_desktop_mode(self) -> bool:
        """Return True ONLY on real Windows with no offline/test mock hooks injected."""
        return (
            os.name == "nt"
            and _user32 is not None
            and self._user32_api is None
            and self._process_provider is None
            and self._window_lister is None
            and self._hidden_window_lister is None
            and self._focus_fn is None
        )

    def _lookup_app_paths_registry(self, exe_name: str) -> Optional[str]:
        if winreg is None or not exe_name:
            return None
        key_sub = rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe_name}"
        view_flags = [winreg.KEY_READ]
        for flag_name in ("KEY_WOW64_64KEY", "KEY_WOW64_32KEY"):
            flag_val = getattr(winreg, flag_name, 0)
            if flag_val:
                view_flags.append(winreg.KEY_READ | flag_val)
        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            for access in view_flags:
                try:
                    with winreg.OpenKey(hive, key_sub, 0, access) as k:
                        val, _ = winreg.QueryValueEx(k, None)
                        cand = os.path.expandvars(str(val or "").strip().strip('"'))
                        if cand and Path(cand).is_file() and Path(cand).suffix.lower() == ".exe":
                            return cand
                except OSError:
                    continue
        return None

    def _lookup_start_menu_shortcut(self, hints: Sequence[str]) -> Optional[str]:
        clean_hints = [h.strip().lower() for h in hints if h and h.strip()]
        if not clean_hints:
            return None
        roots: List[Path] = []
        for env_key in ("APPDATA", "PROGRAMDATA"):
            base = (os.environ.get(env_key) or "").strip()
            if base:
                p = Path(base) / "Microsoft" / "Windows" / "Start Menu" / "Programs"
                if p.is_dir():
                    roots.append(p)
        exact_match: Optional[Path] = None
        sub_match: Optional[Path] = None
        for root in roots:
            try:
                for entry in root.rglob("*.lnk"):
                    if not entry.is_file():
                        continue
                    stem = entry.stem.lower()
                    if any(tok in stem for tok in self._SHORTCUT_IGNORE_TOKENS):
                        continue
                    for h in clean_hints:
                        if stem == h:
                            exact_match = entry
                            break
                        if len(h) >= 2 and h in stem and sub_match is None:
                            sub_match = entry
                    if exact_match is not None:
                        return str(exact_match)
            except OSError:
                continue
        return str(sub_match) if sub_match is not None else None

    def resolve_app_target(self, app_name: str) -> Optional[Dict[str, str]]:
        raw = (app_name or "").strip()
        lower = raw.lower()
        canon = _ALIAS_TO_CANONICAL.get(lower)
        spec = SAFE_APP_SPECS.get(canon) if canon else None

        if spec is not None:
            if spec.get("uri"):
                return {
                    "kind": "uri",
                    "target": str(spec["uri"]),
                    "canonical": canon or lower,
                    "display_name": str(spec.get("display_name") or raw),
                    "source": "safe_uri_alias",
                }
            for exe in spec.get("exes", ()):
                reg_hit = self._lookup_app_paths_registry(exe)
                if reg_hit:
                    return {
                        "kind": "exe",
                        "target": reg_hit,
                        "canonical": canon or lower,
                        "display_name": str(spec.get("display_name") or raw),
                        "source": "app_paths_registry",
                    }
            for p_tmpl in spec.get("known_paths", ()):
                cand = os.path.expandvars(p_tmpl)
                if cand and Path(cand).is_file():
                    return {
                        "kind": "exe",
                        "target": cand,
                        "canonical": canon or lower,
                        "display_name": str(spec.get("display_name") or raw),
                        "source": "known_path",
                    }
            for exe in spec.get("exes", ()):
                which_hit = shutil.which(exe)
                if which_hit and Path(which_hit).suffix.lower() == ".exe":
                    return {
                        "kind": "exe",
                        "target": which_hit,
                        "canonical": canon or lower,
                        "display_name": str(spec.get("display_name") or raw),
                        "source": "path_which",
                    }
            lnk = self._lookup_start_menu_shortcut(spec.get("shortcut_hints", ()))
            if lnk:
                return {
                    "kind": "shortcut",
                    "target": lnk,
                    "canonical": canon or lower,
                    "display_name": str(spec.get("display_name") or raw),
                    "source": "start_menu_shortcut",
                }
            return None

        # Non-builtin safe lookup: App Paths registry (.exe) -> Start Menu (.lnk)
        exe_candidate = raw if lower.endswith(".exe") else f"{raw}.exe"
        reg_hit = self._lookup_app_paths_registry(exe_candidate)
        if reg_hit:
            return {
                "kind": "exe",
                "target": reg_hit,
                "canonical": lower,
                "display_name": raw,
                "source": "app_paths_registry",
            }
        lnk = self._lookup_start_menu_shortcut([raw])
        if lnk:
            return {
                "kind": "shortcut",
                "target": lnk,
                "canonical": lower,
                "display_name": raw,
                "source": "start_menu_shortcut",
            }
        return None

    def _launch_target(self, kind: str, target: str) -> Dict[str, Any]:
        if self._launcher_fn is not None:
            return dict(self._launcher_fn(kind, target))
        if kind == "exe":
            creation_flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            proc = subprocess.Popen(
                [target],
                shell=False,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=creation_flags,
            )
            return {"ok": True, "pid": proc.pid, "shell": False}
        if kind in ("uri", "shortcut", "uwp"):
            os.startfile(target)  # type: ignore[attr-defined]
            return {"ok": True, "shell": False}
        return {"ok": False, "error_code": "unsupported_target", "error": f"不支持的启动目标类型：{kind}"}

    @staticmethod
    def _query_process_image_path(pid: int) -> str:
        if os.name != "nt" or not pid:
            return ""
        handle = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return ""
        try:
            buf_len = wintypes.DWORD(1024)
            buf = ctypes.create_unicode_buffer(1024)
            ok = _kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(buf_len))
            if ok and buf.value:
                return str(buf.value).strip()
            return ""
        finally:
            _kernel32.CloseHandle(handle)

    def _find_running_tray_processes(self, query: str) -> List[Dict[str, Any]]:
        """L1.5 / L1b: Find ALL running processes matching `query` (e.g. tray-minimized WeChat.exe / Weixin.exe)
        and resolve their real executable paths via `QueryFullProcessImageNameW`.
        """
        parsed = clean_app_or_window_query(query)
        cleaned = parsed["cleaned"] or parsed["raw"]
        app_tok = parsed["app_token"] or cleaned
        terms = list(
            dict.fromkeys(
                [
                    *_expand_query_aliases(cleaned),
                    *_expand_query_aliases(app_tok),
                    cleaned.lower(),
                    app_tok.lower(),
                ]
            )
        )
        terms = [t for t in terms if t]
        if not terms:
            return []

        def _match_proc_name(proc_name: str) -> int:
            pn = (proc_name or "").strip().lower()
            if not pn:
                return 0
            stem = pn[:-4] if pn.endswith(".exe") else pn
            if stem in DANGEROUS_APP_TOKENS or pn in PROTECTED_CLOSE_PROCESSES:
                return 0
            best = 0
            for t in terms:
                t_stem = t[:-4] if t.endswith(".exe") else t
                if pn == t or stem == t_stem:
                    best = max(best, 100)
                elif len(t_stem) >= 3 and stem.startswith(t_stem):
                    best = max(best, 80)
            return best

        hits: List[Tuple[int, Dict[str, Any]]] = []
        if self._process_provider is not None:
            for proc in self._process_provider() or ():
                if not isinstance(proc, dict):
                    continue
                pname = str(proc.get("process_name") or proc.get("name") or "").strip()
                sc = _match_proc_name(pname)
                if sc <= 0:
                    continue
                exe_path = str(proc.get("exe_path") or proc.get("path") or "").strip()
                if exe_path and (not exe_path.lower().endswith(".exe") or SHELL_INJECTION_RE.search(exe_path)):
                    continue
                pid_i = int(proc.get("pid") or 0)
                if not exe_path and pid_i <= 0:
                    continue
                hits.append(
                    (
                        sc,
                        {
                            "pid": pid_i,
                            "process_name": pname,
                            "exe_path": exe_path,
                            "score": sc,
                        },
                    )
                )
            hits.sort(key=lambda item: (-item[0], int(item[1].get("pid") or 0)))
            return [item[1] for item in hits]

        if os.name != "nt":
            return []
        snap = _kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
        if not snap or snap == _INVALID_HANDLE_VALUE:
            return []
        try:
            pe = _PROCESSENTRY32W()
            pe.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
            ok = bool(_kernel32.Process32FirstW(snap, ctypes.byref(pe)))
            while ok:
                pname = str(pe.szExeFile or "").strip()
                sc = _match_proc_name(pname)
                if sc > 0:
                    pid_i = int(pe.th32ProcessID)
                    exe_path = self._query_process_image_path(pid_i)
                    if exe_path and exe_path.lower().endswith(".exe") and Path(exe_path).is_file():
                        hits.append(
                            (
                                sc,
                                {
                                    "pid": pid_i,
                                    "process_name": pname,
                                    "exe_path": exe_path,
                                    "score": sc,
                                },
                            )
                        )
                    elif pid_i > 0 and is_tray_resident_process(pname):
                        hits.append(
                            (
                                sc,
                                {
                                    "pid": pid_i,
                                    "process_name": pname,
                                    "exe_path": "",
                                    "score": sc,
                                },
                            )
                        )
                ok = bool(_kernel32.Process32NextW(snap, ctypes.byref(pe)))
            hits.sort(key=lambda item: (-item[0], int(item[1].get("pid") or 0)))
            return [item[1] for item in hits]
        finally:
            _kernel32.CloseHandle(snap)

    def _find_running_tray_process(self, query: str) -> Optional[Dict[str, Any]]:
        """Return the highest-scoring running process matching `query` (backward-compatible helper)."""
        hits = self._find_running_tray_processes(query)
        return hits[0] if hits else None

    def _enumerate_hidden_windows_for_pids(
        self,
        pids: Sequence[int],
        *,
        process_map: Optional[Dict[int, str]] = None,
    ) -> List[Dict[str, Any]]:
        """Enumerate hidden top-level windows (`IsWindowVisible(hwnd) == False`) belonging to `pids`."""
        pid_set = {int(p) for p in pids if int(p or 0) > 0}
        if not pid_set:
            return []

        if self._hidden_window_lister is not None:
            raw = self._hidden_window_lister(sorted(pid_set)) or []
            out: List[Dict[str, Any]] = []
            for w in raw:
                if not isinstance(w, dict):
                    continue
                wpid = int(w.get("pid") or 0)
                if wpid and wpid not in pid_set:
                    continue
                if bool(w.get("visible", False)):
                    continue
                entry = dict(w)
                if not entry.get("process_name") and process_map and wpid in process_map:
                    entry["process_name"] = process_map[wpid]
                out.append(entry)
            return out

        # Strict offline isolation: never touch real Win32 EnumWindows when process_provider is mocked
        if self._process_provider is not None and self._user32_api is None:
            return []

        api = self._user32_api if self._user32_api is not None else (_user32 if os.name == "nt" else None)
        if api is None:
            return []

        out = []
        if self._user32_api is not None and hasattr(api, "enum_hidden_windows_for_pids"):
            for w in api.enum_hidden_windows_for_pids(sorted(pid_set)) or ():
                if isinstance(w, dict) and not bool(w.get("visible", False)):
                    entry = dict(w)
                    wpid = int(entry.get("pid") or 0)
                    if not entry.get("process_name") and process_map and wpid in process_map:
                        entry["process_name"] = process_map[wpid]
                    out.append(entry)
            return out

        if os.name != "nt":
            return []

        WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def _enum_hidden_cb(hwnd: int, _lparam: int) -> bool:
            try:
                pid_val = wintypes.DWORD(0)
                api.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_val))
                wpid = int(pid_val.value)
                if wpid not in pid_set:
                    return True
                if api.IsWindowVisible(hwnd):
                    return True
                length = int(api.GetWindowTextLengthW(hwnd) or 0)
                title = ""
                if length > 0:
                    title_buf = ctypes.create_unicode_buffer(length + 1)
                    api.GetWindowTextW(hwnd, title_buf, length + 1)
                    title = title_buf.value.strip()
                cls_buf = ctypes.create_unicode_buffer(256)
                api.GetClassNameW(hwnd, cls_buf, 256)
                cls_name = cls_buf.value.strip()
                ex_style = int(api.GetWindowLongW(hwnd, _GWL_EXSTYLE))
                is_tool_win = bool(ex_style & _WS_EX_TOOLWINDOW)
                minimized = bool(api.IsIconic(hwnd))
                get_win_fn = getattr(api, "GetWindow", None)
                owner_hwnd = int(get_win_fn(hwnd, _GW_OWNER) or 0) if callable(get_win_fn) else 0
                rect_tuple: Optional[Tuple[int, int, int, int]] = None
                rc = _RECT()
                if api.GetWindowRect(hwnd, ctypes.byref(rc)):
                    rect_tuple = (int(rc.left), int(rc.top), int(rc.right), int(rc.bottom))
                proc_name = (process_map or {}).get(wpid) or self._query_process_name(wpid)
                out.append(
                    {
                        "hwnd": int(hwnd),
                        "pid": wpid,
                        "title": title,
                        "class_name": cls_name,
                        "process_name": proc_name,
                        "ex_style": ex_style,
                        "is_tool_window": is_tool_win,
                        "minimized": minimized,
                        "visible": False,
                        "owner_hwnd": owner_hwnd,
                        **({"rect": rect_tuple} if rect_tuple is not None else {}),
                    }
                )
                return len(out) < 256
            except Exception:
                return True

        api.EnumWindows(WNDENUMPROC(_enum_hidden_cb), 0)
        return out

    def _sleep_abortable(self, seconds: float, *, is_aborted: Callable[[], bool], slice_s: float = 0.018) -> bool:
        """Sleep up to `seconds` in short slices; return False if aborted during wait."""
        if seconds <= 0:
            return not is_aborted()
        deadline = time.monotonic() + float(seconds)
        while True:
            if is_aborted():
                return False
            rem = deadline - time.monotonic()
            if rem <= 0:
                return True
            time.sleep(min(slice_s, rem))

    def _wake_hidden_tray_window(
        self,
        hwnd: int,
        window_info: Dict[str, Any],
        *,
        is_aborted: Callable[[], bool],
    ) -> Dict[str, Any]:
        """Tier 1: Win32 strong restore (`ShowWindow(SW_SHOW)` + `ShowWindow(SW_RESTORE)` +
        `AllowSetForegroundWindow` / `AttachThreadInput` + `SetForegroundWindow`), followed by
        a ~50ms settle and MANDATORY `IsWindowVisible(hwnd)` verification.
        """
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "动作已被急停中止。"}
        hwnd_i = int(hwnd)
        if self._restore_hidden_window_fn is not None:
            r = dict(self._restore_hidden_window_fn(hwnd_i, window_info, is_aborted))
            if r.get("ok") and "verified_visible" not in r:
                r["verified_visible"] = True
            return r

        api = self._user32_api
        use_real_win32 = api is None and self._focus_fn is None and os.name == "nt" and _user32 is not None
        if api is None and use_real_win32:
            api = _user32

        if api is not None:
            try:
                allow_fn = getattr(api, "AllowSetForegroundWindow", None)
                if callable(allow_fn):
                    try:
                        allow_fn(_ASFW_ANY if os.name == "nt" else 0xFFFFFFFF)
                    except Exception:
                        pass

                api.ShowWindow(hwnd_i, _SW_SHOW)
                api.ShowWindow(hwnd_i, _SW_RESTORE)
                attached_fg = False
                attached_tgt = False
                cur_tid = 0
                fg_tid = 0
                tgt_tid = 0
                if use_real_win32:
                    fg_hwnd = api.GetForegroundWindow()
                    cur_tid = _kernel32.GetCurrentThreadId()
                    fg_tid = api.GetWindowThreadProcessId(fg_hwnd, None) if fg_hwnd else 0
                    tgt_tid = api.GetWindowThreadProcessId(hwnd_i, None)
                    if fg_tid and fg_tid != cur_tid:
                        attached_fg = bool(api.AttachThreadInput(cur_tid, fg_tid, True))
                    if tgt_tid and tgt_tid != cur_tid:
                        attached_tgt = bool(api.AttachThreadInput(cur_tid, tgt_tid, True))
                try:
                    bring_fn = getattr(api, "BringWindowToTop", None)
                    if callable(bring_fn):
                        bring_fn(hwnd_i)
                    api.SetForegroundWindow(hwnd_i)
                finally:
                    if use_real_win32:
                        if attached_tgt:
                            api.AttachThreadInput(cur_tid, tgt_tid, False)
                        if attached_fg:
                            api.AttachThreadInput(cur_tid, fg_tid, False)

                # Short settle (~54ms on real Win32) so Qt5/WeChat 4.x event loop settles before visibility check
                if use_real_win32:
                    if not self._sleep_abortable(0.054, is_aborted=is_aborted, slice_s=0.018):
                        return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "动作已被急停中止。"}

                # MANDATORY visibility verification: NEVER report ok=True if IsWindowVisible(hwnd) is False!
                is_vis_fn = getattr(api, "IsWindowVisible", None)
                vis_now = bool(is_vis_fn(hwnd_i)) if callable(is_vis_fn) else False
                if vis_now:
                    return {
                        "ok": True,
                        "verified_visible": True,
                        "wakeup_method": "win32_show",
                        "hwnd": hwnd_i,
                        "title": str(window_info.get("title") or ""),
                        "process_name": str(window_info.get("process_name") or ""),
                        "class_name": str(window_info.get("class_name") or ""),
                        "restored": True,
                        "shown": True,
                    }
                return {
                    "ok": False,
                    "verified_visible": False,
                    "error_code": "tray_window_not_visible_after_show",
                    "error": "ShowWindow 后目标主窗口仍处于隐藏态（IsWindowVisible=False）。",
                }
            except Exception as exc:
                return {
                    "ok": False,
                    "verified_visible": False,
                    "error_code": "tray_window_restore_failed",
                    "error": f"唤醒托盘隐藏窗口失败：{exc}",
                }

        if self._focus_fn is not None:
            return dict(self._focus_fn(hwnd_i, window_info, is_aborted))

        return {"ok": False, "error_code": "unsupported_os", "error": "仅支持 Windows 桌面。"}

    def _wake_via_system_tray_icon(
        self,
        target_names: Sequence[str],
        *,
        is_aborted: Callable[[], bool],
    ) -> Dict[str, Any]:
        """Tier 2: Native Windows UIA taskbar/overflow tray icon wakeup (DI-mockable; skipped in offline mode)."""
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "动作已被急停中止。"}
        if self._tray_icon_waker is not None:
            return dict(self._tray_icon_waker(list(target_names), is_aborted) or {})
        if not self._is_real_desktop_mode():
            return {"ok": False, "skipped": True, "reason": "offline_or_mocked"}
        return _wake_system_tray_button_uia_win32(target_names, is_aborted=is_aborted)

    def _wake_via_wechat_hotkey(
        self,
        *,
        is_aborted: Callable[[], bool],
    ) -> Dict[str, Any]:
        """Tier 3: WeChat-exclusive fallback global show hotkey `ctrl+alt+w` (DI-mockable; skipped in offline mode)."""
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "动作已被急停中止。"}
        if self._tray_hotkey_sender is not None:
            return dict(self._tray_hotkey_sender(_WECHAT_WAKE_HOTKEY_CANON, _WECHAT_WAKE_HOTKEY_VKS, is_aborted) or {})
        if not self._is_real_desktop_mode():
            return {"ok": False, "skipped": True, "reason": "offline_or_mocked"}
        return self.send_hotkey(
            _WECHAT_WAKE_HOTKEY_CANON,
            _WECHAT_WAKE_HOTKEY_VKS,
            extended=False,
            is_aborted=is_aborted,
        )

    def _verify_tray_wakeup_visible(
        self,
        candidate_hwnds: Sequence[int],
        *,
        pid_set: set[int],
        scored_by_hwnd: Dict[int, Dict[str, Any]],
        query: str,
        primary_proc: Dict[str, Any],
        wait_s: float,
        is_aborted: Callable[[], bool],
    ) -> Dict[str, Any]:
        """Poll & verify that a target tray-resident main window actually became visible (`IsWindowVisible == True`)."""
        api = self._user32_api if self._user32_api is not None else (_user32 if self._is_real_desktop_mode() else None)
        is_vis_fn = getattr(api, "IsWindowVisible", None) if api is not None else None
        real_mode = self._is_real_desktop_mode()

        def _probe_once() -> Optional[Tuple[int, Dict[str, Any]]]:
            if callable(is_vis_fn):
                for h in candidate_hwnds:
                    try:
                        if bool(is_vis_fn(int(h))):
                            return int(h), dict(scored_by_hwnd.get(int(h)) or {"hwnd": int(h)})
                    except Exception:
                        continue
            # Also check if the app created or showed another valid main window belonging to `pid_set`
            try:
                vis_wins = self._window_lister("") if self._window_lister is not None else (self.list_windows("") if real_mode else [])
            except Exception:
                vis_wins = []
            best_vis: Optional[Tuple[int, int, Dict[str, Any]]] = None
            for w in vis_wins or ():
                if not isinstance(w, dict):
                    continue
                wpid = int(w.get("pid") or 0)
                if pid_set and wpid not in pid_set:
                    continue
                if is_tray_ignored_window(w):
                    continue
                wh = int(w.get("hwnd") or 0)
                if wh <= 0:
                    continue
                if callable(is_vis_fn):
                    try:
                        if not bool(is_vis_fn(wh)):
                            continue
                    except Exception:
                        continue
                sc = score_tray_hidden_main_window(
                    w,
                    query=query,
                    process_name=str(w.get("process_name") or primary_proc.get("process_name") or ""),
                )
                if sc > 0 and (best_vis is None or sc > best_vis[0]):
                    best_vis = (sc, wh, dict(w))
            if best_vis is not None:
                return best_vis[1], best_vis[2]
            return None

        deadline = time.monotonic() + (max(0.0, float(wait_s)) if real_mode else 0.0)
        while True:
            if is_aborted():
                return {"visible": False, "aborted": True, "error_code": "emergency_stopped", "error": "动作已被急停中止。"}
            hit = _probe_once()
            if hit is not None:
                vis_hwnd, vis_win = hit
                if real_mode and api is not None:
                    try:
                        if int(api.GetForegroundWindow() or 0) != vis_hwnd:
                            allow_fn = getattr(api, "AllowSetForegroundWindow", None)
                            if callable(allow_fn):
                                allow_fn(_ASFW_ANY)
                            bring_fn = getattr(api, "BringWindowToTop", None)
                            if callable(bring_fn):
                                bring_fn(vis_hwnd)
                            api.SetForegroundWindow(vis_hwnd)
                    except Exception:
                        pass
                return {"visible": True, "hwnd": vis_hwnd, "window": vis_win}
            if not real_mode or time.monotonic() >= deadline:
                return {"visible": False}
            if not self._sleep_abortable(0.025, is_aborted=is_aborted, slice_s=0.025):
                return {"visible": False, "aborted": True, "error_code": "emergency_stopped", "error": "动作已被急停中止。"}

    def open_app(self, app_name: str, *, is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        """Universal app discovery & activation (L1 visible -> L1.5 tray hidden main window -> L1b -> L2 AppIndex -> L3 fuzzy Top-3)."""
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "动作已被急停中止。"}

        parsed = clean_app_or_window_query(app_name)
        cleaned = parsed["cleaned"] or parsed["raw"]

        # ── L1a: Running visible / minimized top-level window first ──
        try:
            wins = self._window_lister("") if self._window_lister is not None else self.list_windows("")
        except Exception:
            wins = []

        # Dynamic generic browser resolution ('浏览器'/'browser' -> running -> default -> discovered)
        generic_browser_meta: Optional[Dict[str, Any]] = None
        if is_generic_browser_query(cleaned):
            fg_win = None
            if self._window_lister is None:
                try:
                    fg_win = self.get_foreground_window()
                except Exception:
                    fg_win = None
            db_provider = self._default_browser_provider
            if db_provider is None and self._window_lister is None and self.app_index._provider is None:
                db_provider = detect_default_browser
            generic_browser_meta = resolve_generic_browser_target(
                live_windows=wins or (),
                foreground_window=fg_win,
                app_entries=self.app_index.peek_cached_entries(),
                default_browser_provider=db_provider,
            )
            if generic_browser_meta is not None:
                if generic_browser_meta.get("window") and int(generic_browser_meta.get("hwnd") or 0) > 0:
                    top_win = dict(generic_browser_meta["window"])
                    if is_aborted():
                        return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "动作已被急停中止。"}
                    if self._focus_fn is not None:
                        fres = self._focus_fn(int(top_win["hwnd"]), top_win, is_aborted)
                    else:
                        fres = self.focus_window(int(top_win["hwnd"]), top_win, is_aborted=is_aborted)
                    if fres.get("result_unknown") or fres.get("aborted"):
                        return fres
                    if fres.get("ok"):
                        return {
                            "ok": True,
                            "app_name": str(generic_browser_meta.get("display_name") or top_win.get("title") or cleaned),
                            "cleaned_query": cleaned,
                            "resolved_from_generic": "browser",
                            "resolved_browser": str(generic_browser_meta.get("canonical") or ""),
                            "browser_resolution_source": str(generic_browser_meta.get("source") or ""),
                            "source": f"generic_browser:{generic_browser_meta.get('source', 'running')}",
                            "activated_existing_window": True,
                            "hwnd": int(top_win["hwnd"]),
                            "title": str(top_win.get("title") or ""),
                            "process_name": str(top_win.get("process_name") or ""),
                            "restored": bool(fres.get("restored", False)),
                            "shell": False,
                        }
                cleaned = str(generic_browser_meta.get("query") or generic_browser_meta.get("canonical") or cleaned)
        win_matches = find_matching_windows(
            wins or [],
            cleaned,
            skip_shell=True,
            skip_self=True,
            self_pid=self._self_pid,
            min_score=65,
        )
        if win_matches:
            top_win = win_matches[0]
            if is_aborted():
                return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "动作已被急停中止。"}
            if self._focus_fn is not None:
                fres = self._focus_fn(int(top_win["hwnd"]), top_win, is_aborted)
            else:
                fres = self.focus_window(int(top_win["hwnd"]), top_win, is_aborted=is_aborted)
            if fres.get("result_unknown") or fres.get("aborted"):
                return fres
            if fres.get("ok"):
                return {
                    "ok": True,
                    "app_name": str(top_win.get("title") or cleaned),
                    "cleaned_query": cleaned,
                    "source": "l1_running_window",
                    "activated_existing_window": True,
                    "hwnd": int(top_win["hwnd"]),
                    "title": str(top_win.get("title") or ""),
                    "process_name": str(top_win.get("process_name") or ""),
                    "restored": bool(fres.get("restored", False)),
                    "shell": False,
                }

        # ── L1.5: Tray-resident hidden main window wakeup (3-tier progressive wakeup + mandatory IsWindowVisible verify) ──
        tray_procs = self._find_running_tray_processes(cleaned)
        if tray_procs:
            primary_proc = tray_procs[0]
            pid_map = {int(p["pid"]): str(p["process_name"]) for p in tray_procs if int(p.get("pid") or 0) > 0}
            pid_set = set(pid_map.keys())
            hidden_wins = self._enumerate_hidden_windows_for_pids(list(pid_map.keys()), process_map=pid_map)

            scored_hidden: List[Tuple[int, int, Dict[str, Any]]] = []
            login_hidden: List[Dict[str, Any]] = []
            for hw in hidden_wins:
                if is_tray_login_window(hw):
                    login_hidden.append(hw)
                    continue
                sc = score_tray_hidden_main_window(
                    hw,
                    query=cleaned,
                    process_name=str(hw.get("process_name") or primary_proc.get("process_name") or ""),
                )
                if sc > 0:
                    rect = hw.get("rect")
                    area = 0
                    if isinstance(rect, (tuple, list)) and len(rect) == 4:
                        try:
                            area = max(0, (int(rect[2]) - int(rect[0])) * (int(rect[3]) - int(rect[1])))
                        except (TypeError, ValueError):
                            area = 0
                    scored_hidden.append((sc, area, hw))

            scored_hidden.sort(key=lambda item: (-item[0], -item[1], int(item[2].get("hwnd") or 0)))

            is_tray_app = is_tray_resident_process(primary_proc["process_name"])
            has_tray_hooks = (
                self._user32_api is not None
                or self._hidden_window_lister is not None
                or self._tray_icon_waker is not None
                or self._tray_hotkey_sender is not None
                or self._is_real_desktop_mode()
            )

            # Login-only guard: process is running with ONLY a login sub-window (e.g. WeChatLoginWndForPC)
            # -> NEVER wake login window, NEVER send ctrl+alt+w, NEVER spawn a duplicate login process!
            if is_tray_app and login_hidden and not scored_hidden:
                return {
                    "ok": False,
                    "error_code": "tray_app_login_required",
                    "source": "l1_5_tray_hidden_window",
                    "activated_from_tray": False,
                    "avoided_duplicate_launch": True,
                    "login_only_detected": True,
                    "verified_visible": False,
                    "app_name": cleaned or primary_proc["process_name"],
                    "cleaned_query": cleaned,
                    "existing_pid": int(primary_proc.get("pid") or 0),
                    "process_name": primary_proc["process_name"],
                    "error": (
                        f"检测到「{cleaned or primary_proc['process_name']}」进程已在运行，但当前未找到可恢复的已登录主窗口"
                        "（仅检测到登录子窗）；为避免重复弹出新登录界面已跳过重拉进程。"
                    ),
                }

            wakeup_attempts: List[str] = []

            def _build_tray_success(win_d: Dict[str, Any], method: str, restored_flag: bool = True) -> Dict[str, Any]:
                return {
                    "ok": True,
                    "app_name": str(win_d.get("title") or cleaned or primary_proc["process_name"]),
                    "cleaned_query": cleaned,
                    "source": "l1_5_tray_hidden_window",
                    "wakeup_method": method,
                    "wakeup_attempts": list(wakeup_attempts),
                    "verified_visible": True,
                    "activated_existing_window": True,
                    "activated_from_tray": True,
                    "hwnd": int(win_d.get("hwnd") or 0),
                    "title": str(win_d.get("title") or ""),
                    "class_name": str(win_d.get("class_name") or ""),
                    "existing_pid": int(win_d.get("pid") or primary_proc.get("pid") or 0),
                    "process_name": str(win_d.get("process_name") or primary_proc["process_name"]),
                    "resolved_path": str(primary_proc.get("exe_path") or ""),
                    "restored": bool(restored_flag),
                    "shell": False,
                }

            # Tier 1: Win32 strong restore + mandatory IsWindowVisible(hwnd) check
            for _sc, _area, cand_w in scored_hidden:
                if is_aborted():
                    return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "动作已被急停中止。"}
                if "win32_show" not in wakeup_attempts:
                    wakeup_attempts.append("win32_show")
                wres = self._wake_hidden_tray_window(int(cand_w["hwnd"]), cand_w, is_aborted=is_aborted)
                if wres.get("aborted"):
                    return wres
                if wres.get("ok") and wres.get("verified_visible", False):
                    return _build_tray_success(
                        cand_w,
                        str(wres.get("wakeup_method") or "win32_show"),
                        bool(wres.get("restored", True)),
                    )

            # Tier 2 & Tier 3: when Tier 1 left the real main window still hidden (`IsWindowVisible == False`)
            if is_tray_app and (scored_hidden or has_tray_hooks):
                primary_cand = scored_hidden[0][2] if scored_hidden else None
                candidate_hwnds = [int(item[2]["hwnd"]) for item in scored_hidden if int(item[2].get("hwnd") or 0) > 0]
                scored_by_hwnd = {int(item[2]["hwnd"]): item[2] for item in scored_hidden if int(item[2].get("hwnd") or 0) > 0}
                tray_names = build_tray_button_name_candidates(
                    query=cleaned,
                    process_name=primary_proc["process_name"],
                    window_title=str(primary_cand.get("title") or "") if primary_cand else "",
                )

                # Tier 2: System tray icon native UIA wakeup (for Qt5 WeChat 4.x internal tray-hidden state)
                if is_aborted():
                    return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "动作已被急停中止。"}
                t2_res = self._wake_via_system_tray_icon(tray_names, is_aborted=is_aborted)
                if t2_res.get("aborted"):
                    return t2_res
                if not t2_res.get("skipped"):
                    wakeup_attempts.append("tray_icon_uia")
                    ver2 = self._verify_tray_wakeup_visible(
                        candidate_hwnds,
                        pid_set=pid_set,
                        scored_by_hwnd=scored_by_hwnd,
                        query=cleaned,
                        primary_proc=primary_proc,
                        wait_s=0.30,
                        is_aborted=is_aborted,
                    )
                    if ver2.get("aborted"):
                        return ver2
                    if ver2.get("visible"):
                        return _build_tray_success(dict(ver2["window"]), "tray_icon_uia", True)

                # Tier 3: WeChat-exclusive fallback global hotkey `ctrl+alt+w` (ONLY if process is WeChat/Weixin & still hidden)
                if is_wechat_process(primary_proc["process_name"]):
                    if is_aborted():
                        return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "动作已被急停中止。"}
                    t3_res = self._wake_via_wechat_hotkey(is_aborted=is_aborted)
                    if t3_res.get("aborted"):
                        return t3_res
                    if not t3_res.get("skipped"):
                        wakeup_attempts.append("wechat_hotkey")
                        ver3 = self._verify_tray_wakeup_visible(
                            candidate_hwnds,
                            pid_set=pid_set,
                            scored_by_hwnd=scored_by_hwnd,
                            query=cleaned,
                            primary_proc=primary_proc,
                            wait_s=0.30,
                            is_aborted=is_aborted,
                        )
                        if ver3.get("aborted"):
                            return ver3
                        if ver3.get("visible"):
                            return _build_tray_success(dict(ver3["window"]), "wechat_hotkey", True)

                # NEVER lie (`ok=True`) and NEVER relaunch `Weixin.exe` / pop up a duplicate login window!
                disp_name = str(
                    (primary_cand.get("title") if primary_cand else "")
                    or cleaned
                    or primary_proc["process_name"]
                )
                return {
                    "ok": False,
                    "error_code": "tray_wakeup_unverified",
                    "source": "l1_5_tray_hidden_window",
                    "wakeup_attempts": list(wakeup_attempts),
                    "verified_visible": False,
                    "activated_from_tray": False,
                    "avoided_duplicate_launch": True,
                    "login_only_detected": False,
                    "app_name": disp_name,
                    "cleaned_query": cleaned,
                    "existing_pid": int((primary_cand.get("pid") if primary_cand else 0) or primary_proc.get("pid") or 0),
                    "process_name": str((primary_cand.get("process_name") if primary_cand else "") or primary_proc["process_name"]),
                    **({"hwnd": int(primary_cand["hwnd"])} if primary_cand and int(primary_cand.get("hwnd") or 0) > 0 else {}),
                    "error": (
                        f"「{disp_name}」进程已在后台托盘运行，但自动唤醒后主窗口仍未显现（IsWindowVisible=False）；"
                        f"为避免重复弹出新登录界面已跳过重拉进程，请直接点击屏幕右下角系统托盘中的「{disp_name}」图标。"
                    ),
                }

            # ── L1b: Running process with no enumerable hidden windows (single-instance activation fallback) ──
            if is_aborted():
                return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "动作已被急停中止。"}
            exe_path = str(primary_proc.get("exe_path") or "")
            if exe_path:
                try:
                    lres = self._launch_target("exe", exe_path)
                    if lres.get("ok"):
                        return {
                            "ok": True,
                            "app_name": cleaned or primary_proc["process_name"],
                            "cleaned_query": cleaned,
                            "resolved_path": exe_path,
                            "source": "l1_tray_process",
                            "activated_from_tray": True,
                            "existing_pid": int(primary_proc.get("pid") or 0),
                            "process_name": primary_proc["process_name"],
                            "shell": False,
                            **({"pid": lres["pid"]} if lres.get("pid") else {}),
                        }
                    return lres
                except Exception:
                    return _unverified("tray_launch_exception", attempted=True)

        # ── L2: Full local AppIndex (Get-StartApps + Shortcuts + Registry + Synonym Map, TTL 600s) ──
        search_res = self.app_index.search(cleaned, top_k=3)
        best = search_res.get("best")
        candidates = list(search_res.get("candidates") or [])

        if best is None:
            # Backward-compatible direct fallback via resolve_app_target for edge cases (only when no custom provider)
            if self._process_provider is None and self.app_index._provider is None:
                legacy = self.resolve_app_target(cleaned)
                if legacy is not None:
                    best = {
                        "name": legacy["display_name"],
                        "kind": legacy["kind"],
                        "target": legacy["target"],
                        "source": legacy["source"],
                        "score": 85.0,
                    }

        if best is not None:
            if is_aborted():
                return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "动作已被急停中止。"}
            kind = str(best["kind"])
            target = str(best["target"])
            try:
                lres = self._launch_target(kind, target)
                if not lres.get("ok"):
                    return lres
                return {
                    "ok": True,
                    "app_name": str(best.get("name") or cleaned),
                    "cleaned_query": cleaned,
                    "kind": kind,
                    "resolved_path": target,
                    "source": f"l2_app_index:{best.get('source', 'index')}",
                    "score": best.get("score", 100.0),
                    "shell": False,
                    **(
                        {
                            "resolved_from_generic": "browser",
                            "resolved_browser": str(generic_browser_meta.get("canonical") or ""),
                            "browser_resolution_source": str(generic_browser_meta.get("source") or ""),
                        }
                        if generic_browser_meta is not None
                        else {}
                    ),
                    **({"pid": lres["pid"]} if lres.get("pid") else {}),
                }
            except Exception as exc:
                return {"ok": False, "error_code": "launch_failed", "error": f"启动应用失败：{exc}"}

        # ── L3: Fuzzy Top-3 candidate fallback for verbal confirmation ──
        if candidates:
            cand_names = "、".join(c["name"] for c in candidates[:3])
            return {
                "ok": False,
                "error_code": "app_not_found",
                "fuzzy_fallback": True,
                "query": app_name,
                "cleaned_query": cleaned,
                "candidates": candidates[:3],
                "error": f"未精确找到「{cleaned}」，最接近的应用候选：{cand_names}，请确认要打开哪一个。",
            }

        return {
            "ok": False,
            "error_code": "app_not_found",
            "fuzzy_fallback": False,
            "query": app_name,
            "cleaned_query": cleaned,
            "candidates": [],
            "error": f"未在本机运行进程、开始菜单应用、快捷方式或注册表中找到「{cleaned}」。",
        }

    @staticmethod
    def _query_process_name(pid: int) -> str:
        img = Win32DesktopExecutor._query_process_image_path(pid)
        return Path(img).name if img else ""

    def list_windows(self, filter_text: str = "") -> List[Dict[str, Any]]:
        if os.name != "nt":
            return []
        out: List[Dict[str, Any]] = []
        ft = (filter_text or "").strip().lower()
        WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def _enum_cb(hwnd: int, _lparam: int) -> bool:
            try:
                if not _user32.IsWindowVisible(hwnd):
                    return True
                length = _user32.GetWindowTextLengthW(hwnd)
                if length <= 0:
                    return True
                title_buf = ctypes.create_unicode_buffer(length + 1)
                _user32.GetWindowTextW(hwnd, title_buf, length + 1)
                title = title_buf.value.strip()
                if not title:
                    return True
                cls_buf = ctypes.create_unicode_buffer(256)
                _user32.GetClassNameW(hwnd, cls_buf, 256)
                cls_name = cls_buf.value.strip()
                pid_val = wintypes.DWORD(0)
                _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_val))
                pid = int(pid_val.value)
                proc_name = self._query_process_name(pid)
                minimized = bool(_user32.IsIconic(hwnd))
                maximized = bool(_user32.IsZoomed(hwnd))
                ex_style = int(_user32.GetWindowLongW(hwnd, _GWL_EXSTYLE))
                is_tool_win = bool(ex_style & _WS_EX_TOOLWINDOW)
                rect_tuple: Optional[Tuple[int, int, int, int]] = None
                if not minimized:
                    rc = _RECT()
                    if _user32.GetWindowRect(hwnd, ctypes.byref(rc)):
                        rect_tuple = (int(rc.left), int(rc.top), int(rc.right), int(rc.bottom))
                entry = {
                    "hwnd": int(hwnd),
                    "title": title,
                    "process_name": proc_name,
                    "class_name": cls_name,
                    "pid": pid,
                    "ex_style": ex_style,
                    "is_tool_window": is_tool_win,
                    "minimized": minimized,
                    "maximized": maximized,
                    **({"rect": rect_tuple} if rect_tuple is not None else {}),
                }
                if is_protected_shell_window(entry):
                    return True
                if not is_self_parasite_window(entry, self_pid=self._self_pid) and is_tool_or_widget_window(entry):
                    return True
                if ft:
                    if ft not in title.lower() and ft not in proc_name.lower():
                        return True
                out.append(entry)
                return len(out) < MAX_LIST_WINDOWS
            except Exception:
                return True

        _user32.EnumWindows(WNDENUMPROC(_enum_cb), 0)
        return out

    def focus_window(self, hwnd: int, window_info: Dict[str, Any], *, is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        if os.name != "nt":
            return {"ok": False, "error_code": "unsupported_os", "error": "仅支持 Windows 桌面。"}
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "动作已被急停中止。"}
        try:
            restored = False
            if _user32.IsIconic(hwnd):
                _user32.ShowWindow(hwnd, _SW_RESTORE)
                restored = True
            else:
                _user32.ShowWindow(hwnd, _SW_SHOW)

            fg_hwnd = _user32.GetForegroundWindow()
            cur_tid = _kernel32.GetCurrentThreadId()
            fg_tid = _user32.GetWindowThreadProcessId(fg_hwnd, None) if fg_hwnd else 0
            tgt_tid = _user32.GetWindowThreadProcessId(hwnd, None)
            attached_fg = False
            attached_tgt = False
            try:
                if fg_tid and fg_tid != cur_tid:
                    attached_fg = bool(_user32.AttachThreadInput(cur_tid, fg_tid, True))
                if tgt_tid and tgt_tid != cur_tid:
                    attached_tgt = bool(_user32.AttachThreadInput(cur_tid, tgt_tid, True))
                _user32.BringWindowToTop(hwnd)
                _user32.SetForegroundWindow(hwnd)
            finally:
                if attached_tgt:
                    _user32.AttachThreadInput(cur_tid, tgt_tid, False)
                if attached_fg:
                    _user32.AttachThreadInput(cur_tid, fg_tid, False)
            fg_now = int(_user32.GetForegroundWindow() or 0)
            if fg_now != int(hwnd):
                get_anc = getattr(_user32, "GetAncestor", None)
                for _ in range(8):
                    if is_aborted():
                        return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "动作已被急停中止。"}
                    time.sleep(0.01)
                    fg_now = int(_user32.GetForegroundWindow() or 0)
                    if fg_now == int(hwnd):
                        break
                    if callable(get_anc) and fg_now and int(get_anc(fg_now, 2) or 0) == int(hwnd):
                        fg_now = int(hwnd)
                        break
                if fg_now != int(hwnd):
                    return _unverified("focus_not_acquired", attempted=True)
            return {
                "ok": True,
                "hwnd": int(hwnd),
                "title": window_info.get("title", ""),
                "process_name": window_info.get("process_name", ""),
                "restored": restored,
            }
        except Exception as exc:
            return {"ok": False, "error_code": "focus_failed", "error": f"切换窗口失败：{exc}"}

    def window_action(
        self,
        action: str,
        hwnd: int,
        window_info: Dict[str, Any],
        *,
        is_aborted: Callable[[], bool],
        user32_api: Optional[Any] = None,
        settle_delay_s: float = 0.03,
        center_task: Optional[DesktopTask] = None,
        scale: Optional[float] = None,
        width_pct: Optional[float] = None,
        height_pct: Optional[float] = None,
    ) -> Dict[str, Any]:
        if os.name != "nt" and user32_api is None:
            return {"ok": False, "error_code": "unsupported_os", "error": "仅支持 Windows 桌面。"}
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "动作已被急停中止。"}
        api = user32_api if user32_api is not None else _user32
        hwnd_i = int(hwnd)
        title = str(window_info.get("title") or "")
        proc_name = str(window_info.get("process_name") or "")

        def read_rect():
            rc = _RECT()
            if api.GetWindowRect(hwnd_i, ctypes.byref(rc)):
                return rc.left, rc.top, rc.right, rc.bottom
            return None

        def verified(matches):
            # A successful dispatch is not a successful effect. Never send again
            # merely because a transition is slow or a local probe is missing.
            pid = wintypes.DWORD()
            if not api.GetWindowThreadProcessId(hwnd_i, ctypes.byref(pid)) or not pid.value:
                return {"ok": False, "effect_status": "UNKNOWN", "result_unknown": True}
            if pid.value != window_info.get("pid") or is_aborted():
                return {"ok": False, "effect_status": "STALE", "result_unknown": True}
            if matches is not True:
                return {"ok": False, "effect_status": "UNKNOWN" if matches is None else "PENDING",
                        "result_unknown": True}
            return {"ok": True, "effect_status": "SUCCESS"}

        try:
            if action == "minimize":
                api.ShowWindow(hwnd_i, _SW_MINIMIZE)
                if not api.IsIconic(hwnd_i) and settle_delay_s > 0 and not is_aborted():
                    time.sleep(settle_delay_s)
                # No SC_MINIMIZE replay: an unchanged window is not proof of failure.
                return {**verified(bool(api.IsIconic(hwnd_i))), "action": action, "hwnd": hwnd_i,
                        "title": title, "process_name": proc_name, "method": "SW_MINIMIZE", "fallback_used": False}

            if action == "maximize":
                if api.IsIconic(hwnd_i):
                    api.ShowWindow(hwnd_i, _SW_RESTORE)
                if is_aborted():
                    return {"ok": False, "aborted": True, "error_code": "emergency_stopped"}
                api.ShowWindow(hwnd_i, _SW_MAXIMIZE)
                return {
                    **verified(bool(api.IsZoomed(hwnd_i)) and not api.IsIconic(hwnd_i)),
                    "action": "maximize",
                    "hwnd": hwnd_i,
                    "title": title,
                    "process_name": proc_name,
                    "method": "SW_MAXIMIZE",
                }

            if action == "restore":
                api.ShowWindow(hwnd_i, _SW_RESTORE)
                return {
                    **verified(not api.IsIconic(hwnd_i) and not api.IsZoomed(hwnd_i) and bool(api.IsWindowVisible(hwnd_i))),
                    "action": "restore",
                    "hwnd": hwnd_i,
                    "title": title,
                    "process_name": proc_name,
                    "method": "SW_RESTORE",
                }

            if action in ("snap_left", "snap_right", "center"):
                alternative = False
                hmon = api.MonitorFromWindow(hwnd_i, _MONITOR_DEFAULTTONEAREST)
                if not hmon:
                    # Explicit preflight failure BEFORE any ShowWindow, input or move.
                    # Only a literal foreground-center goal gets a second, read-only
                    # monitor resolution strategy. There is still at most one move.
                    failed = {"ok": False, "error_code": "monitor_info_failed", "effect_status": "FAILED",
                              "error": "无法定位目标窗口所在显示器。"}
                    if (action != "center" or center_task is None or not center_task.center_origin
                            or center_task.alternative_used or center_task.approved_step or center_task.frame is not None):
                        return failed
                    denied = center_task.center_guard(window_info)
                    if denied:
                        return denied
                    center_task.alternative_used = alternative = True
                    hmon = api.MonitorFromRect(ctypes.byref(_RECT(*window_info["rect"])), 0)
                    if not hmon:
                        denied = center_task.check()
                        return denied if denied else {**failed, "fallback_used": True}
                mi = _MONITORINFO()
                mi.cbSize = ctypes.sizeof(_MONITORINFO)
                if not api.GetMonitorInfoW(hmon, ctypes.byref(mi)):
                    return {"ok": False, "error_code": "monitor_info_failed", "error": "无法获取显示器工作区信息。"}
                work_area = (
                    int(mi.rcWork.left),
                    int(mi.rcWork.top),
                    int(mi.rcWork.right),
                    int(mi.rcWork.bottom),
                )

                was_maximized = bool(api.IsZoomed(hwnd_i))
                was_minimized = bool(api.IsIconic(hwnd_i))
                if alternative and (was_maximized or was_minimized):
                    return _unverified("center_target_changed")
                if was_maximized or was_minimized:
                    api.ShowWindow(hwnd_i, _SW_RESTORE)
                    if settle_delay_s > 0:
                        time.sleep(settle_delay_s)

                cur_rect_tuple: Optional[Tuple[int, int, int, int]] = None
                cur_rc = _RECT()
                if api.GetWindowRect(hwnd_i, ctypes.byref(cur_rc)):
                    cur_rect_tuple = (
                        int(cur_rc.left),
                        int(cur_rc.top),
                        int(cur_rc.right),
                        int(cur_rc.bottom),
                    )

                x, y, w, h = compute_window_layout_rect(action, work_area, cur_rect_tuple)
                if is_aborted():
                    return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "动作已被急停中止。"}
                if alternative:
                    l, t, r, b = window_info["rect"]
                    if (cur_rect_tuple != (l, t, r, b) or (w, h) != (r-l, b-t)
                            or not (work_area[0] <= l < r <= work_area[2] and work_area[1] <= t < b <= work_area[3])):
                        return _unverified("center_geometry_changed")
                    denied = center_task.center_guard(window_info)
                    if denied or is_aborted():
                        return denied or _unverified("center_task_changed")
                flags = _SWP_NOZORDER | (_SWP_NOACTIVATE if alternative else _SWP_SHOWWINDOW)
                if not api.SetWindowPos(hwnd_i, 0, x, y, w, h, flags):
                    return _unverified("set_window_pos_failed", attempted=True)
                actual = read_rect()
                if alternative:
                    denied = center_task.check()
                    if denied:
                        return {**denied, "result_unknown": True, "input_delivered": True}
                return {
                    **verified(None if actual is None else actual == (x, y, x+w, y+h)),
                    "fallback_used": alternative,
                    **({"primary_effect": "FAILED", "strategy": "MonitorFromRect"} if alternative else {}),
                    "action": action,
                    "hwnd": hwnd_i,
                    "title": title,
                    "process_name": proc_name,
                    "method": "SetWindowPos",
                    "restored_from_maximized": was_maximized,
                    "work_area": list(work_area),
                    "rect": {"x": x, "y": y, "width": w, "height": h},
                }

            if action in ("shrink", "enlarge", "resize"):
                hmon = api.MonitorFromWindow(hwnd_i, _MONITOR_DEFAULTTONEAREST)
                if not hmon:
                    return {"ok": False, "error_code": "monitor_info_failed", "error": "无法定位目标窗口所在显示器。"}
                mi = _MONITORINFO()
                mi.cbSize = ctypes.sizeof(_MONITORINFO)
                if not api.GetMonitorInfoW(hmon, ctypes.byref(mi)):
                    return {"ok": False, "error_code": "monitor_info_failed", "error": "无法获取显示器工作区信息。"}
                work_area = (
                    int(mi.rcWork.left),
                    int(mi.rcWork.top),
                    int(mi.rcWork.right),
                    int(mi.rcWork.bottom),
                )

                was_minimized = bool(api.IsIconic(hwnd_i))
                was_maximized = bool(api.IsZoomed(hwnd_i))
                if was_maximized or was_minimized:
                    api.ShowWindow(hwnd_i, _SW_RESTORE)
                    if settle_delay_s > 0:
                        time.sleep(settle_delay_s)

                before_rc = _RECT()
                if not api.GetWindowRect(hwnd_i, ctypes.byref(before_rc)):
                    return {"ok": False, "error_code": "get_window_rect_failed", "error": "无法读取目标窗口当前尺寸。"}
                before_tuple = (
                    int(before_rc.left),
                    int(before_rc.top),
                    int(before_rc.right),
                    int(before_rc.bottom),
                )
                before_w = max(1, before_tuple[2] - before_tuple[0])
                before_h = max(1, before_tuple[3] - before_tuple[1])

                try:
                    x, y, w, h = compute_window_resize_rect(
                        action,
                        work_area,
                        before_tuple,
                        scale=scale,
                        width_pct=width_pct,
                        height_pct=height_pct,
                    )
                except ValueError as exc:
                    return {"ok": False, "error_code": "invalid_resize_params", "error": str(exc)}

                if is_aborted():
                    return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "动作已被急停中止。"}

                ok = bool(api.SetWindowPos(hwnd_i, 0, x, y, w, h, _SWP_NOZORDER | _SWP_NOACTIVATE))
                if not ok:
                    return {"ok": False, "error_code": "set_window_pos_failed", "error": "调整窗口尺寸失败。"}

                if settle_delay_s > 0:
                    time.sleep(min(settle_delay_s, 0.02))

                after_rc = _RECT()
                if api.GetWindowRect(hwnd_i, ctypes.byref(after_rc)):
                    after_x = int(after_rc.left)
                    after_y = int(after_rc.top)
                    after_w = max(1, int(after_rc.right) - int(after_rc.left))
                    after_h = max(1, int(after_rc.bottom) - int(after_rc.top))
                else:
                    return _unverified("resize_readback_unavailable", attempted=True)

                resized = (abs(after_w - before_w) >= 2) or (abs(after_h - before_h) >= 2)
                reason = "ok" if resized else "not_resizable_or_min_size_reached"
                return {
                    **verified((after_x, after_y, after_w, after_h) == (x, y, w, h)),
                    "action": action,
                    "hwnd": hwnd_i,
                    "title": title,
                    "process_name": proc_name,
                    "method": "SetWindowPos",
                    "resized": resized,
                    "reason": reason,
                    "restored_from_maximized": was_maximized,
                    "restored_from_minimized": was_minimized,
                    "work_area": list(work_area),
                    "before_rect": {"x": before_tuple[0], "y": before_tuple[1], "width": before_w, "height": before_h},
                    "requested_rect": {"x": x, "y": y, "width": w, "height": h},
                    "after_rect": {"x": after_x, "y": after_y, "width": after_w, "height": after_h},
                    "rect": {"x": after_x, "y": after_y, "width": after_w, "height": after_h},
                    **(
                        {"message": f"窗口「{title}」尺寸未变化（可能为固定大小窗口或已触及应用最小/最大尺寸下限）。"}
                        if not resized
                        else {}
                    ),
                }

            return {"ok": False, "error_code": "invalid_window_action", "error": f"不支持的窗口动作：{action}"}
        except Exception as exc:
            return {"ok": False, "error_code": "window_action_failed", "error": f"执行窗口动作失败：{exc}"}

    def open_url(self, url: str, *, is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "动作已被急停中止。"}
        try:
            opened = bool(webbrowser.open(url, new=2))
            return {"ok": opened, "url": url}
        except Exception as exc:
            return {"ok": False, "error_code": "browser_open_failed", "error": f"打开浏览器失败：{exc}"}

    @staticmethod
    def _get_clipboard_text() -> Tuple[bool, Optional[str]]:
        if os.name != "nt":
            return False, None
        for _ in range(5):
            if _user32.OpenClipboard(None):
                try:
                    if not _user32.IsClipboardFormatAvailable(_CF_UNICODETEXT):
                        return True, None
                    handle = _user32.GetClipboardData(_CF_UNICODETEXT)
                    if not handle:
                        return True, None
                    ptr = _kernel32.GlobalLock(handle)
                    if not ptr:
                        return True, None
                    try:
                        return True, ctypes.wstring_at(ptr)
                    finally:
                        _kernel32.GlobalUnlock(handle)
                finally:
                    _user32.CloseClipboard()
            time.sleep(0.015)
        return False, None

    @staticmethod
    def _set_clipboard_text(text: str) -> bool:
        if os.name != "nt":
            return False
        encoded = (text + "\x00").encode("utf-16-le")
        for _ in range(5):
            if _user32.OpenClipboard(None):
                hmem = None
                try:
                    _user32.EmptyClipboard()
                    hmem = _kernel32.GlobalAlloc(_GMEM_MOVEABLE, len(encoded))
                    if not hmem:
                        return False
                    ptr = _kernel32.GlobalLock(hmem)
                    if not ptr:
                        _kernel32.GlobalFree(hmem)
                        hmem = None
                        return False
                    try:
                        ctypes.memmove(ptr, encoded, len(encoded))
                    finally:
                        _kernel32.GlobalUnlock(hmem)
                    if not _user32.SetClipboardData(_CF_UNICODETEXT, hmem):
                        _kernel32.GlobalFree(hmem)
                        hmem = None
                        return False
                    # Clipboard now owns hmem
                    hmem = None
                    return True
                finally:
                    if hmem is not None:
                        _kernel32.GlobalFree(hmem)
                    _user32.CloseClipboard()
            time.sleep(0.015)
        return False

    @staticmethod
    def _send_key_combo(keys: Sequence[Tuple[int, int]]) -> int:
        arr = (_INPUT * len(keys))()
        for idx, (vk, flags) in enumerate(keys):
            arr[idx].type = _INPUT_KEYBOARD
            arr[idx].union.ki = _KEYBDINPUT(wVk=vk, wScan=0, dwFlags=flags, time=0, dwExtraInfo=0)
        return int(_user32.SendInput(len(keys), arr, ctypes.sizeof(_INPUT)))

    def type_text(
        self,
        text: str,
        *,
        press_enter: bool = False,
        clear_first: bool = False,
        target_window: Optional[Dict[str, Any]] = None,
        input_task: Optional[DesktopTask] = None,
        is_aborted: Callable[[], bool],
    ) -> Dict[str, Any]:
        if os.name != "nt":
            return {"ok": False, "error_code": "unsupported_os", "error": "仅支持 Windows 桌面。"}
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "动作已被急停中止。"}
        if target_window is not None:
            fres = self.focus_window(int(target_window["hwnd"]), target_window, is_aborted=is_aborted)
            if not fres.get("ok"):
                return fres
            time.sleep(0.08)
            if is_aborted():
                return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "动作已被急停中止。"}

        expected = int(target_window["hwnd"] if target_window else _user32.GetForegroundWindow() or 0)

        lease = _PointerLease(self, is_aborted, input_task) if input_task else None

        def ready() -> bool:
            if lease:
                lease.check()
            return (not is_aborted() and bool(expected) and expected == int(_user32.GetForegroundWindow() or 0)
                    and not self.is_user_input_active()[0])

        try:
            if not ready():
                return _unverified("input_focus_lost", attempted=True)
        except _PointerYield as exc:
            return exc.result(False)
        had_prev, prev_text = self._get_clipboard_text()
        if not self._set_clipboard_text(text):
            return {"ok": False, "error_code": "clipboard_busy", "error": "剪贴板被占用，无法写入文本。"}

        restored_clip = False
        try:
            if is_aborted():
                return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "动作已被急停中止。"}
            for vk in ([_VK_A, _VK_V] if clear_first else [_VK_V]):
                if not ready() or self._send_key_combo([
                    (_VK_CONTROL, 0), (vk, 0), (vk, _KEYEVENTF_KEYUP), (_VK_CONTROL, _KEYEVENTF_KEYUP),
                ]) != 4:
                    return _unverified("incomplete_text", attempted=True)
                if lease:
                    lease.sent()
                time.sleep(0.03 if vk == _VK_A else 0.06)
            if press_enter:
                if not ready() or self._send_key_combo([(_VK_RETURN, 0), (_VK_RETURN, _KEYEVENTF_KEYUP)]) != 2:
                    return _unverified("incomplete_enter", attempted=True)
                time.sleep(0.04)
            return {
                "ok": True,
                "chars": len(text),
                "clear_first": bool(clear_first),
                "press_enter": bool(press_enter),
                "target_window": target_window.get("title") if isinstance(target_window, dict) else "",
                "clipboard_restored": True,
            }
        except _PointerYield as exc:
            return exc.result(True)
        finally:
            time.sleep(0.06)
            if had_prev and prev_text is not None:
                restored_clip = self._set_clipboard_text(prev_text)
            elif had_prev:
                # Previous clipboard had no text; clear our temporary text
                if _user32.OpenClipboard(None):
                    try:
                        _user32.EmptyClipboard()
                        restored_clip = True
                    finally:
                        _user32.CloseClipboard()
            _ = restored_clip

    def close_window_graceful(
        self,
        hwnd: int,
        window_info: Dict[str, Any],
        *,
        is_aborted: Callable[[], bool],
    ) -> Dict[str, Any]:
        if os.name != "nt":
            return {"ok": False, "error_code": "unsupported_os", "error": "仅支持 Windows 桌面。"}
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "动作已被急停中止。"}
        ok = bool(_user32.PostMessageW(int(hwnd), _WM_CLOSE, 0, 0))
        if not ok:
            return {"ok": False, "error_code": "wm_close_failed", "error": "发送 WM_CLOSE 失败。"}
        return {
            "ok": True,
            "method": "WM_CLOSE",
            "hwnd": int(hwnd),
            "title": window_info.get("title", ""),
            "process_name": window_info.get("process_name", ""),
        }

    def get_top_business_window(self, *, self_pid: Optional[int] = None) -> Optional[Dict[str, Any]]:
        """Return top-most visible non-parasite non-shell window with accurate DWM physical rect."""
        if os.name != "nt":
            return None
        z_wins = enumerate_windows_z_order_win32()
        return select_target_business_window(z_wins, self_pid=self_pid)

    def get_screen_rect(self) -> Optional[Tuple[int, int, int, int]]:
        """Return physical-pixel virtual screen bounding box (or primary screen fallback)."""
        if os.name != "nt":
            return None
        return get_virtual_screen_rect_win32()

    def hide_window(self, hwnd: int) -> bool:
        """Temporarily hide a window (e.g. parasite floating overlay dodging a click point) via SW_HIDE."""
        if os.name != "nt" or not hwnd:
            return False
        try:
            _user32.ShowWindow(int(hwnd), _SW_HIDE)
            return True
        except Exception:
            return False

    def show_window_noactivate(self, hwnd: int) -> bool:
        """Restore a temporarily hidden window without stealing foreground focus via SW_SHOWNOACTIVATE."""
        if os.name != "nt" or not hwnd:
            return False
        try:
            _user32.ShowWindow(int(hwnd), _SW_SHOWNOACTIVATE)
            return True
        except Exception:
            return False

    def window_at_point(self, x: int, y: int) -> Optional[Dict[str, Any]]:
        """Inspect top-level window located at physical pixel `(x, y)`."""
        if os.name != "nt":
            return None
        ensure_dpi_awareness()
        try:
            pt = wintypes.POINT(int(x), int(y))
            hwnd = int(_user32.WindowFromPoint(pt) or 0)
            if not hwnd:
                return None
            root = int(_user32.GetAncestor(wintypes.HWND(hwnd), _GA_ROOT) or hwnd)
            return _win32_inspect_hwnd(root)
        except Exception:
            return None

    def get_cursor_pos(self) -> Optional[Tuple[int, int]]:
        if os.name != "nt":
            return None
        ensure_dpi_awareness()
        pt = wintypes.POINT()
        if _user32.GetCursorPos(ctypes.byref(pt)):
            return (int(pt.x), int(pt.y))
        return None

    def set_cursor_pos(self, x: int, y: int) -> bool:
        if os.name != "nt":
            return False
        ensure_dpi_awareness()
        return bool(_user32.SetCursorPos(int(x), int(y)))

    def get_foreground_window(self, *, self_pid: Optional[int] = None) -> Optional[Dict[str, Any]]:
        """Inspect current foreground business window (skipping parasite itself when topmost/floating)."""
        if os.name != "nt":
            return None
        ensure_dpi_awareness()
        try:
            fg = int(_user32.GetForegroundWindow() or 0)
            if fg:
                info = _win32_inspect_hwnd(fg)
                if info is not None and not is_self_parasite_window(info, self_pid=self_pid):
                    return info
        except Exception:
            pass
        return self.get_top_business_window(self_pid=self_pid)

    def get_last_input_tick(self) -> Optional[int]:
        if os.name != "nt":
            return None
        lii = _LASTINPUTINFO()
        lii.cbSize = ctypes.sizeof(_LASTINPUTINFO)
        if _user32.GetLastInputInfo(ctypes.byref(lii)):
            return int(lii.dwTime)
        return None

    def is_user_input_active(self, *, own_drag: bool = False) -> Tuple[bool, str]:
        if os.name != "nt":
            return False, ""
        if _user32.GetAsyncKeyState(_VK_ESCAPE) & 0x8000:
            return True, "user_escape_pressed"
        if not own_drag and _user32.GetAsyncKeyState(_VK_LBUTTON) & 0x8000:
            return True, "user_left_mouse_pressed"
        if _user32.GetAsyncKeyState(_VK_RBUTTON) & 0x8000:
            return True, "user_right_mouse_pressed"
        return False, ""

    @staticmethod
    def _send_mouse_flags(flags_seq: Sequence[int], mouse_data: int = 0) -> int:
        arr = (_INPUT * len(flags_seq))()
        for idx, fl in enumerate(flags_seq):
            arr[idx].type = _INPUT_MOUSE
            arr[idx].union.mi = _MOUSEINPUT(
                dx=0,
                dy=0,
                mouseData=wintypes.DWORD(mouse_data & 0xFFFFFFFF),
                dwFlags=fl,
                time=0,
                dwExtraInfo=0,
            )
        return int(_user32.SendInput(len(flags_seq), arr, ctypes.sizeof(_INPUT)))

    def click_at(
        self,
        x: int,
        y: int,
        *,
        button: str = "left",
        input_task: Optional[DesktopTask] = None,
        is_aborted: Callable[[], bool],
    ) -> Dict[str, Any]:
        if os.name != "nt":
            return {"ok": False, "error_code": "unsupported_os", "error": "仅支持 Windows 桌面。"}
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "动作已被急停中止。"}
        ensure_dpi_awareness()
        px, py = int(x), int(y)
        lease = _PointerLease(self, is_aborted, input_task)
        try:
            lease.move(px, py)
            down, up = ((_MOUSEEVENTF_RIGHTDOWN, _MOUSEEVENTF_RIGHTUP) if button == "right"
                        else (_MOUSEEVENTF_LEFTDOWN, _MOUSEEVENTF_LEFTUP))
            clicks = 2 if button == "double" else 1
            for i in range(clicks):
                if i:
                    lease.wait(0.025)
                sent = self._send_mouse_flags([down, up])
                if sent != 2:
                    if sent == 1:
                        self._send_mouse_flags([up])  # release only our own partial down
                    return _unverified("incomplete_click", attempted=True)
                lease.sent()
            lease.restore()
            return {"ok": True, "x": px, "y": py, "button": button, "events_sent": 2 * clicks,
                    "cursor_restored": True, "original_cursor": list(lease.original),
                    "method": "SetCursorPos+SendInput+PointerLease"}
        except _PointerYield as exc:
            return exc.result(lease.attempted)
        except Exception:
            return _unverified("click_failed", attempted=True)

    def drag_to(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        *,
        duration_ms: int = 220,
        input_task: Optional[DesktopTask] = None,
        is_aborted: Callable[[], bool],
    ) -> Dict[str, Any]:
        if os.name != "nt":
            return {"ok": False, "error_code": "unsupported_os", "error": "仅支持 Windows 桌面。"}
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "动作已被急停中止。"}
        ensure_dpi_awareness()
        sx, sy, ex, ey = int(x1), int(y1), int(x2), int(y2)
        dur_s = max(0.04, min(1.5, float(duration_ms) / 1000.0))
        steps = max(4, min(24, int(round(dur_s / 0.016))))
        lease = _PointerLease(self, is_aborted, input_task)
        try:
            lease.move(sx, sy)
            lease.wait(0.01)
            if self._send_mouse_flags([_MOUSEEVENTF_LEFTDOWN]) != 1:
                return _unverified("incomplete_drag", attempted=True)
            lease.dragging = True
            lease.sent()
            for i in range(1, steps + 1):
                frac = i / float(steps)
                lease.move(int(round(sx + (ex - sx) * frac)), int(round(sy + (ey - sy) * frac)))
                lease.wait(dur_s / float(steps))
            released = self._send_mouse_flags([_MOUSEEVENTF_LEFTUP])
            lease.dragging = False
            if released != 1:
                return _unverified("incomplete_drag", attempted=True)
            lease.sent()
            lease.restore()
            return {"ok": True, "x1": sx, "y1": sy, "x2": ex, "y2": ey,
                    "cursor_restored": True, "original_cursor": list(lease.original),
                    "method": "SetCursorPos+SendInput+Drag"}
        except _PointerYield as exc:
            return exc.result(lease.attempted)
        except Exception:
            return _unverified("drag_failed", attempted=True)
        finally:
            if lease.dragging:
                try:
                    self._send_mouse_flags([_MOUSEEVENTF_LEFTUP])
                except Exception:
                    pass

    def scroll_at(
        self,
        x: Optional[int],
        y: Optional[int],
        delta: int,
        *,
        input_task: Optional[DesktopTask] = None,
        is_aborted: Callable[[], bool],
    ) -> Dict[str, Any]:
        if os.name != "nt":
            return {"ok": False, "error_code": "unsupported_os", "error": "仅支持 Windows 桌面。"}
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "动作已被急停中止。"}
        ensure_dpi_awareness()
        wheel_delta = int(delta)
        lease = _PointerLease(self, is_aborted, input_task)
        moved = x is not None and y is not None
        try:
            if moved:
                lease.move(int(x), int(y))
                lease.wait(0.005)
            else:
                lease.check()
            sent = self._send_mouse_flags([_MOUSEEVENTF_WHEEL], mouse_data=wheel_delta)
            if sent != 1:
                return _unverified("incomplete_scroll", attempted=True)
            lease.sent()
            if moved:
                lease.restore()
            return {"ok": True, "x": x, "y": y, "delta": wheel_delta, "events_sent": sent,
                    "cursor_restored": True, "original_cursor": list(lease.original),
                    "method": "SendInput+MOUSEEVENTF_WHEEL"}
        except _PointerYield as exc:
            return exc.result(lease.attempted)
        except Exception:
            return _unverified("scroll_failed", attempted=True)

    def send_hotkey(
        self,
        canonical_keys: str,
        vks: Sequence[int],
        *,
        extended: bool = False,
        is_aborted: Callable[[], bool],
    ) -> Dict[str, Any]:
        if os.name != "nt":
            return {"ok": False, "error_code": "unsupported_os", "error": "仅支持 Windows 桌面。"}
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "动作已被急停中止。"}
        vk_list = [int(v) for v in vks if int(v) > 0]
        if not vk_list:
            return {"ok": False, "error_code": "invalid_hotkey", "error": "无效的虚拟键码序列。"}
        try:
            events: List[Tuple[int, int]] = []
            last_idx = len(vk_list) - 1
            for idx, vk in enumerate(vk_list):
                ext = _KEYEVENTF_EXTENDEDKEY if (extended and idx == last_idx) else 0
                events.append((vk, ext))
            for idx in range(last_idx, -1, -1):
                vk = vk_list[idx]
                ext = _KEYEVENTF_EXTENDEDKEY if (extended and idx == last_idx) else 0
                events.append((vk, ext | _KEYEVENTF_KEYUP))
            sent = self._send_key_combo(events)
            if sent != len(events):
                return _unverified("incomplete_hotkey", attempted=True)
            return {
                "ok": True,
                "keys": canonical_keys,
                "vks": vk_list,
                "events_sent": sent,
                "method": "SendInput",
            }
        except Exception as exc:
            return {"ok": False, "error_code": "hotkey_failed", "error": f"发送快捷键失败：{exc}"}


# ── Pending Confirmation Token & Manager ─────────────────────────────────────────


@dataclass
class PendingConfirmation:
    token: str
    tool_name: str
    fingerprint: str
    summary: str
    created_at: float
    expires_at: float
    meta: Dict[str, Any] = field(default_factory=dict)

    def public_dict(self, now: Optional[float] = None) -> Dict[str, Any]:
        cur = time.monotonic() if now is None else now
        return {
            "token": self.token,
            "tool": self.tool_name,
            "summary": self.summary,
            "remaining_s": round(max(0.0, self.expires_at - cur), 1),
            "meta": dict(self.meta),
        }


@dataclass
class PendingWindowSelection:
    token: str
    tool_name: str
    query: str
    candidates: List[Dict[str, Any]]
    created_at: float
    expires_at: float
    action_args: Dict[str, Any] = field(default_factory=dict)

    def public_dict(self, now: Optional[float] = None) -> Dict[str, Any]:
        cur = time.monotonic() if now is None else now
        return {
            "selection_token": self.token,
            "tool": self.tool_name,
            "query": self.query,
            "candidates": [dict(c) for c in self.candidates],
            "remaining_s": round(max(0.0, self.expires_at - cur), 1),
            "expires_in_s": int(round(max(1.0, self.expires_at - self.created_at))),
            "action_args": dict(self.action_args),
        }


def effect_status(receipt: Dict[str, Any]) -> str:
    """Trusted local effect, distinct from protocol completion and model prose."""
    if any(receipt.get(k) for k in ("stale_target", "paused_by_user", "aborted", "emergency_stopped")):
        return "STALE"
    state = receipt.get("effect_status")
    if state in ("PENDING", "STALE"):
        return state
    if receipt.get("result_unknown") or receipt.get("error_code") == "timeout":
        return "UNKNOWN"
    if state == "SUCCESS" and receipt.get("ok") is True:
        return state
    if state == "FAILED" and receipt.get("ok") is False:
        return state
    return "UNKNOWN"


def _unverified(reason: str, *, attempted: bool = False) -> Dict[str, Any]:
    return {
        "ok": False, "blocked": True, "stale_target": not attempted,
        "error_code": "result_unverified" if attempted else "stale_target",
        "stale_reason": reason, "result_unknown": attempted,
        "error": "动作结果无法核实，已停止，未重试。" if attempted else "目标依据失效，需重新观察。",
    }


class DesktopTask:
    """One admission, not one call to desktop_act. Never rebase on a newer abort epoch."""

    def __init__(self, manager: DesktopActionManager, cancelled: Callable[[], bool]):
        self.manager = manager
        self.epoch = manager._abort_epoch
        self.cancelled = cancelled
        self.frame: Optional[Dict[str, Any]] = None
        self.deadline: Optional[float] = None
        self.approved_step = False
        self.observation = None
        self.center_origin = None
        self.alternative_used = False
        self.needs_observation = False
        self.focus = self.live_focus()
        cursor = getattr(manager._executor, "get_cursor_pos", None)
        self.cursor = cursor() if callable(cursor) else None
        self.refresh_tick()

    def aborted(self) -> bool:
        return (self.epoch != self.manager._abort_epoch or not self.manager.desktop_control_enabled
                or self.cancelled())

    def live_focus(self) -> Optional[int]:
        executor = self.manager._executor
        try:
            if isinstance(executor, Win32DesktopExecutor):
                # get_foreground_window can fall back to a different Z-order window.
                return int(_user32.GetForegroundWindow() or 0)
            read = getattr(executor, "get_foreground_window", None)
            if not callable(read):  # legacy injected executor without a foreground probe
                return None
            try:
                fg = read(self_pid=self.manager._self_pid)
            except TypeError:
                fg = read()
            return int((fg or {}).get("hwnd") or 0)
        except Exception:
            return 0

    def refresh_tick(self) -> None:
        # Pointer leases restore the original position. Never adopt a transient injected position.
        read = getattr(self.manager._executor, "get_last_input_tick", None)
        self.tick = read() if callable(read) else None

    def owns_review_point(self, px: int, py: int, bbox: Any) -> bool:
        """A local review needs positive evidence, not the legacy no-probe fallback."""
        frame = self.frame or {}
        try:
            if (not self.focus or frame.get("scope") != "window" or frame.get("hwnd") != self.focus
                    or not frame.get("capture_sequence") or frame.get("monotonic_ts") is None
                    or self.manager._get_last_capture_meta is None or self.manager._compare_patch_at is None
                    or _extract_bbox_tuple(frame.get("bbox")) != tuple(bbox)):
                return False
            hit = self.manager._executor.window_at_point(px, py)
            return bool(hit and hit.get("hwnd") == self.focus and _extract_bbox_tuple(hit.get("rect")) == tuple(bbox)
                        and not is_self_parasite_window(hit, self_pid=self.manager._self_pid)
                        and not match_sensitive_window(hit, self.manager._current_sensitive_keywords()))
        except Exception:
            return False

    def center_guard(self, target):
        """Fresh positive identity and control evidence before planning AND applying B."""
        denied = self.check()
        if denied:
            return denied
        if (not self.focus or target.get("hwnd") != self.focus or not target.get("pid")
                or self.tick is None or self.cursor is None or not target.get("rect")
                or not target.get("process_name") or not target.get("class_name") or not target.get("title")):
            return _unverified("center_identity_unknown")
        live = self.manager._executor.list_windows("")
        fields = ("hwnd", "pid", "class_name", "process_name", "title", "rect")
        if (not live or not self.center_origin
                or any(self.center_origin.get(k) != target[k] for k in fields if k != "rect")
                or any(live[0].get(k) != target[k] for k in fields)
                or live[0].get("maximized") is not False or live[0].get("minimized") is not False
                or is_protected_window_action_target(live[0], self_pid=self.manager._self_pid)[0]
                or is_tool_or_widget_window(live[0])
                or match_sensitive_window(live[0], self.manager._current_sensitive_keywords())):
            return _unverified("center_target_changed")
        return self.check()

    def check_result(self) -> Optional[Dict[str, Any]]:
        denied = self.check()
        if not denied or denied.get("stale_reason") == "observe_after_transition":
            return None
        if denied.get("stale_target"):
            return _unverified(denied["stale_reason"], attempted=True)
        return denied

    def check(self, *, require_focus: bool = True, require_pointer_still: bool = True) -> Optional[Dict[str, Any]]:
        taken, reason = self.manager._check_human_takeover(
            self.aborted,
            baseline_input_tick=self.tick if require_pointer_still else None,
            baseline_cursor=self.cursor if require_pointer_still else None,
        )
        if taken:
            stopped = reason == "emergency_stop"
            return {"ok": False, "aborted": True, "paused_by_user": not stopped,
                    "error_code": "emergency_stopped" if stopped else "paused_by_user",
                    "takeover_reason": reason, "error": "已急停或检测到人类接管。"}
        if self.deadline is not None and time.monotonic() >= self.deadline:
            return {"ok": False, "blocked": True, "error_code": "timeout", "error": "结果迟到，已停止操作。"}
        if self.needs_observation:
            return _unverified("observe_after_transition")
        if require_focus:
            if self.focus is not None and self.focus > 0 and self.live_focus() != self.focus:
                return _unverified("foreground_window_changed")
            if self.frame is not None:
                if self.frame.get("scope") == "window" and self.focus is not None and (not self.focus or self.frame.get("hwnd") != self.focus):
                    return _unverified("frame_window_changed")
                if self.frame.get("monotonic_ts") is not None:
                    age = time.monotonic() - float(self.frame["monotonic_ts"])
                    if not -5.0 <= age <= self.manager._capture_meta_max_age_s:
                        return _unverified("frame_expired_or_replaced")
                if self.manager._get_last_capture_meta is not None:
                    current = self.manager._resolve_fresh_capture_meta()
                    if not current or any(current.get(k) != self.frame.get(k) for k in
                                          ("capture_sequence", "monotonic_ts", "timestamp", "scope", "hwnd", "bbox")):
                        return _unverified("frame_expired_or_replaced")
        return None


DEFAULT_SOFT_PAUSE_RECOVERY_MS = 380
DEFAULT_KEYBOARD_AUDIO_GUARD_S = 1.25
DEFAULT_SYNTHETIC_KEY_TOLERANCE_S = 0.08
# Typing keys probed for physical keyboard activity (explicitly EXCLUDES VK_ESCAPE=0x1B so Esc always emergency-stops!)
_PHYSICAL_TYPING_POLL_VKS: Tuple[int, ...] = (
    0x08, 0x09, 0x0D, 0x20,  # Backspace, Tab, Enter, Space
    *range(0x30, 0x3A),      # 0..9
    *range(0x41, 0x5B),      # A..Z
    *range(0x60, 0x6A),      # Numpad 0..9
    0xBA, 0xBB, 0xBC, 0xBD, 0xBE, 0xBF, 0xC0, 0xDB, 0xDC, 0xDD, 0xDE,
)


class LiveDispatchGate:
    """Two-tier (`softPause` / `hardPause`) Live action dispatch gate with 380ms noise auto-recovery.

    - `soft_pause()`: freezes outgoing GUI actions WITHOUT incrementing `generation` or killing
      in-flight model work. If no valid semantic speech arrives within `recovery_ms` (default 380ms),
      automatically resumes seamlessly (`resume_soft_pause(auto=True)`).
    - `hard_pause()` / `escalate_soft_pause_to_hard()`: atomically increments `generation` and
      invalidates any waiting/queued action (used for real stop phrases or mid-task corrections/steers).
    """

    def __init__(
        self,
        *,
        recovery_ms: int = DEFAULT_SOFT_PAUSE_RECOVERY_MS,
        clock: Optional[Callable[[], float]] = None,
        use_background_timer: bool = True,
    ) -> None:
        self._recovery_ms: int = max(20, int(recovery_ms))
        self._clock: Callable[[], float] = clock or time.monotonic
        self._use_background_timer: bool = bool(use_background_timer and clock is None)
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._mode: str = "open"  # "open" | "soft_paused" | "hard_paused"
        self._generation: int = 0
        self._soft_pause_since: float = 0.0
        self._soft_pause_deadline: float = 0.0
        self._soft_pause_reason: str = ""
        self._hard_pause_reason: str = ""
        self._soft_token: int = 0
        self._timer: Optional[threading.Timer] = None
        self._stats: Dict[str, int] = {
            "soft_pauses": 0,
            "soft_auto_resumes": 0,
            "soft_manual_resumes": 0,
            "hard_pauses": 0,
            "escalations_to_hard": 0,
        }

    def _cancel_timer_locked(self) -> None:
        t = self._timer
        self._timer = None
        if t is not None:
            try:
                t.cancel()
            except Exception:
                pass

    def _maybe_auto_resume_locked(self, now: Optional[float] = None) -> bool:
        if self._mode != "soft_paused":
            return False
        cur = self._clock() if now is None else float(now)
        if cur >= self._soft_pause_deadline:
            self._cancel_timer_locked()
            self._mode = "open"
            self._soft_pause_reason = ""
            self._stats["soft_auto_resumes"] += 1
            self._cond.notify_all()
            return True
        return False

    @property
    def mode(self) -> str:
        with self._lock:
            self._maybe_auto_resume_locked()
            return self._mode

    @property
    def generation(self) -> int:
        with self._lock:
            return self._generation

    def soft_pause(
        self,
        reason: str = "live_transient_audio",
        *,
        recovery_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Soft-freeze outgoing dispatches WITHOUT incrementing generation; auto-recovers after `recovery_ms`."""
        eff_ms = self._recovery_ms if recovery_ms is None else max(10, int(recovery_ms))
        with self._lock:
            if self._mode == "hard_paused":
                return {
                    "mode": self._mode,
                    "generation": self._generation,
                    "soft_paused": False,
                    "reason": self._hard_pause_reason,
                }
            now = self._clock()
            was_soft = self._mode == "soft_paused"
            self._mode = "soft_paused"
            self._soft_pause_since = now
            self._soft_pause_deadline = now + (eff_ms / 1000.0)
            self._soft_pause_reason = str(reason or "live_transient_audio")
            self._soft_token += 1
            tok = self._soft_token
            if not was_soft:
                self._stats["soft_pauses"] += 1
            self._cancel_timer_locked()
            if self._use_background_timer:
                def _on_timeout(expected_tok: int = tok) -> None:
                    with self._lock:
                        if self._mode == "soft_paused" and self._soft_token == expected_tok:
                            self._timer = None
                            self._mode = "open"
                            self._soft_pause_reason = ""
                            self._stats["soft_auto_resumes"] += 1
                            self._cond.notify_all()

                timer = threading.Timer(eff_ms / 1000.0, _on_timeout)
                timer.daemon = True
                self._timer = timer
                timer.start()
            return {
                "mode": self._mode,
                "generation": self._generation,
                "soft_paused": True,
                "recovery_ms": eff_ms,
                "reason": self._soft_pause_reason,
            }

    def resume_soft_pause(self, reason: str = "noise_cleared", *, auto: bool = False) -> bool:
        """Resume a soft pause WITHOUT changing generation."""
        with self._lock:
            if self._mode != "soft_paused":
                return False
            self._cancel_timer_locked()
            self._mode = "open"
            self._soft_pause_reason = ""
            if auto:
                self._stats["soft_auto_resumes"] += 1
            else:
                self._stats["soft_manual_resumes"] += 1
            self._cond.notify_all()
            return True

    def hard_pause(self, reason: str = "voice_stop") -> int:
        """Hard-invalidate waiting/pending dispatches and atomically increment generation."""
        with self._lock:
            was_soft = self._mode == "soft_paused"
            self._cancel_timer_locked()
            self._mode = "hard_paused"
            self._hard_pause_reason = str(reason or "voice_stop")
            self._soft_pause_reason = ""
            self._generation += 1
            self._stats["hard_pauses"] += 1
            if was_soft:
                self._stats["escalations_to_hard"] += 1
            gen = self._generation
            self._cond.notify_all()
            return gen

    def escalate_soft_pause_to_hard(self, reason: str = "voice_correction") -> int:
        """Atomically escalate an active soft pause (or open gate) to hard invalidation."""
        return self.hard_pause(reason=reason)

    def clear_hard_pause(self, reason: str = "fresh_instruction") -> None:
        """Re-open gate after a hard pause or steer handoff."""
        with self._lock:
            self._cancel_timer_locked()
            self._mode = "open"
            self._soft_pause_reason = ""
            self._hard_pause_reason = ""
            self._cond.notify_all()

    def wait_before_dispatch(
        self,
        *,
        is_aborted: Optional[Callable[[], bool]] = None,
        max_wait_s: float = 1.5,
    ) -> Tuple[bool, str]:
        """Gate check right before executing a desktop step.

        - Returns `(True, "open")` immediately when open.
        - Blocks briefly in ~12ms slices during `soft_paused`, auto-resuming at 380ms if no hard pause arrives.
        - Returns `(False, reason)` immediately if `hard_paused` or `is_aborted()`.
        """
        deadline = self._clock() + max(0.05, float(max_wait_s))
        with self._lock:
            while True:
                if is_aborted is not None and is_aborted():
                    return False, "emergency_stopped"
                self._maybe_auto_resume_locked()
                if self._mode == "open":
                    return True, "open"
                if self._mode == "hard_paused":
                    return False, self._hard_pause_reason or "hard_paused"
                now = self._clock()
                rem_soft = max(0.0, self._soft_pause_deadline - now)
                rem_max = max(0.0, deadline - now)
                if rem_max <= 0.0:
                    self._maybe_auto_resume_locked(now)
                    if self._mode == "open":
                        return True, "soft_pause_resumed"
                    return False, self._soft_pause_reason or "soft_pause_timeout"
                wait_slice = min(0.012, rem_soft if rem_soft > 0.0 else 0.012, rem_max)
                self._cond.wait(timeout=max(0.001, wait_slice))

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            self._maybe_auto_resume_locked()
            now = self._clock()
            rem_ms = (
                round(max(0.0, (self._soft_pause_deadline - now) * 1000.0), 1)
                if self._mode == "soft_paused"
                else 0.0
            )
            return {
                "mode": self._mode,
                "generation": self._generation,
                "recovery_ms": self._recovery_ms,
                "soft_pause_remaining_ms": rem_ms,
                "soft_pause_reason": self._soft_pause_reason,
                "hard_pause_reason": self._hard_pause_reason,
                "stats": dict(self._stats),
            }


class KeyboardAudioGuard:
    """1.25s sliding-window microphone guard against user physical keyboard typing noise.

    - Ignores AI-injected synthetic keyboard events (within `synthetic_tolerance_s`).
    - NEVER suppresses Esc emergency stop (`VK_ESCAPE = 0x1B`) or explicit Stop button actions.
    - Only suppresses idle/non-speaking mic frames (`speech_active=False`) so an already-started
      voice command or stop phrase is never clipped.
    """

    def __init__(
        self,
        *,
        window_s: float = DEFAULT_KEYBOARD_AUDIO_GUARD_S,
        synthetic_tolerance_s: float = DEFAULT_SYNTHETIC_KEY_TOLERANCE_S,
        clock: Optional[Callable[[], float]] = None,
        key_probe: Optional[Callable[[], Optional[int]]] = None,
        enabled: bool = True,
    ) -> None:
        self.window_s: float = max(0.05, float(window_s))
        self.synthetic_tolerance_s: float = max(0.0, float(synthetic_tolerance_s))
        self._clock: Callable[[], float] = clock or time.monotonic
        self._key_probe: Optional[Callable[[], Optional[int]]] = key_probe
        self.enabled: bool = bool(enabled)
        self._lock = threading.RLock()
        self._last_physical_key_at: float = -1e9
        self._last_synthetic_key_at: float = -1e9
        self._last_vk: int = 0
        self._suppressed_chunks: int = 0
        self._suppressed_interrupts: int = 0
        self._synthetic_ignored: int = 0

    def note_synthetic_key_event(self, *, now: Optional[float] = None) -> None:
        """Record an AI-injected keyboard event so polling never mistakes it for human typing."""
        ts = self._clock() if now is None else float(now)
        with self._lock:
            self._last_synthetic_key_at = ts

    def note_physical_key_event(
        self,
        *,
        vk: int = 0,
        synthetic: bool = False,
        from_poll: bool = False,
        now: Optional[float] = None,
    ) -> bool:
        """Record a user physical key event; returns True if the 1.25s guard window was armed/refreshed."""
        ts = self._clock() if now is None else float(now)
        if synthetic:
            self.note_synthetic_key_event(now=ts)
            return False
        # Esc emergency stop ALWAYS bypasses keyboard audio suppression
        if int(vk or 0) == _VK_ESCAPE:
            return False
        with self._lock:
            if from_poll and abs(ts - self._last_synthetic_key_at) <= self.synthetic_tolerance_s:
                self._synthetic_ignored += 1
                return False
            self._last_physical_key_at = ts
            self._last_vk = int(vk or 0)
            return True

    def poll_physical_keyboard(self, *, executor: Optional[Any] = None, now: Optional[float] = None) -> bool:
        """Poll physical typing keys (uses injectable `key_probe` in tests; Win32 GetAsyncKeyState on real Windows)."""
        if not self.enabled:
            return False
        ts = self._clock() if now is None else float(now)
        if self._key_probe is not None:
            try:
                vk = self._key_probe()
            except Exception:
                return False
            if vk is None or int(vk) <= 0:
                return False
            return self.note_physical_key_event(vk=int(vk), from_poll=True, now=ts)
        if os.name != "nt" or _user32 is None or not isinstance(executor, Win32DesktopExecutor):
            return False
        with self._lock:
            if abs(ts - self._last_synthetic_key_at) <= self.synthetic_tolerance_s:
                self._synthetic_ignored += 1
                return False
        try:
            for vk in _PHYSICAL_TYPING_POLL_VKS:
                if _user32.GetAsyncKeyState(vk) & 0x8000:
                    return self.note_physical_key_event(vk=vk, from_poll=True, now=ts)
        except Exception:
            return False
        return False

    def is_mic_suppressed(
        self,
        *,
        speech_active: bool = False,
        now: Optional[float] = None,
        count_chunk: bool = False,
        count_interrupt: bool = False,
    ) -> Tuple[bool, Dict[str, Any]]:
        """Return `(suppressed, meta)` for the 1.25s sliding keyboard guard window."""
        ts = self._clock() if now is None else float(now)
        with self._lock:
            if not self.enabled or speech_active:
                return False, {"suppressed": False, "reason": "speech_active" if speech_active else "disabled", "remaining_s": 0.0}
            age = ts - self._last_physical_key_at
            if 0.0 <= age < self.window_s:
                rem = max(0.0, self.window_s - age)
                if count_chunk:
                    self._suppressed_chunks += 1
                if count_interrupt:
                    self._suppressed_interrupts += 1
                return True, {
                    "suppressed": True,
                    "reason": "keyboard_typing_guard",
                    "remaining_s": round(rem, 3),
                    "last_vk": self._last_vk,
                }
            return False, {"suppressed": False, "reason": "window_expired", "remaining_s": 0.0}

    def snapshot(self, *, now: Optional[float] = None) -> Dict[str, Any]:
        ts = self._clock() if now is None else float(now)
        with self._lock:
            age = ts - self._last_physical_key_at
            active = bool(self.enabled and 0.0 <= age < self.window_s)
            return {
                "enabled": self.enabled,
                "window_s": self.window_s,
                "active": active,
                "remaining_s": round(max(0.0, self.window_s - age), 3) if active else 0.0,
                "suppressed_chunks": self._suppressed_chunks,
                "suppressed_interrupts": self._suppressed_interrupts,
                "synthetic_ignored": self._synthetic_ignored,
            }


class DesktopActionManager:
    """Thread-safe coordinator for desktop Computer Use tools and three-tier safety guardrails."""

    def __init__(
        self,
        *,
        config_path: Optional[Path] = None,
        executor: Optional[DesktopExecutor] = None,
        on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
        confirmation_ttl_s: float = CONFIRMATION_TOKEN_TTL_S,
        selection_ttl_s: float = WINDOW_SELECTION_TOKEN_TTL_S,
        self_pid: Optional[int] = None,
        get_last_capture_meta: Optional[Callable[[], Optional[Dict[str, Any]]]] = None,
        sensitive_keywords_provider: Optional[Callable[[], Sequence[str]]] = None,
        max_click_steps: int = DEFAULT_MAX_CLICK_STEPS,
        capture_meta_max_age_s: float = DEFAULT_CAPTURE_META_MAX_AGE_S,
        compare_patch_at: Optional[Callable[..., Dict[str, Any]]] = None,
        wait_for_screen_settle: Optional[Callable[..., Dict[str, Any]]] = None,
        overlay_manager: Optional[Any] = None,
        human_takeover_detector: Optional[Callable[[], Tuple[bool, str]]] = None,
        patch_mad_threshold: float = DEFAULT_PATCH_MAD_THRESHOLD,
        on_act_state_change: Optional[Callable[[bool], None]] = None,
        dodge_settle_s: Optional[float] = None,
        user_habits: Optional[Any] = None,
        session_ledger: Optional[SessionActionLedger] = None,
        default_browser_provider: Optional[Callable[[], Optional[Dict[str, str]]]] = None,
    ):
        self.config_path = Path(config_path) if config_path is not None else None
        self._executor: DesktopExecutor = executor if executor is not None else Win32DesktopExecutor(self_pid=self_pid)
        self._on_event = on_event
        self._user_habits = user_habits
        self._default_browser_provider = default_browser_provider
        self.session_ledger: SessionActionLedger = (
            session_ledger if session_ledger is not None else SessionActionLedger()
        )
        self._confirmation_ttl_s = max(0.05, float(confirmation_ttl_s))
        self._selection_ttl_s = max(0.05, float(selection_ttl_s))
        self._self_pid = self_pid
        self._get_last_capture_meta = get_last_capture_meta
        self._sensitive_keywords_provider = sensitive_keywords_provider
        self._default_max_click_steps = max(1, int(max_click_steps))
        self._max_click_steps = self._default_max_click_steps
        self._default_max_act_steps = DEFAULT_MAX_ACT_STEPS
        self._max_act_steps = self._default_max_act_steps
        self._capture_meta_max_age_s = max(0.5, float(capture_meta_max_age_s))
        self._compare_patch_at = compare_patch_at
        self._wait_for_screen_settle = wait_for_screen_settle
        self._overlay_manager = overlay_manager
        self._human_takeover_detector = human_takeover_detector
        self._patch_mad_threshold = max(1.0, float(patch_mad_threshold))
        self._on_act_state_change = on_act_state_change
        self._dodge_settle_s: float = (
            max(0.0, float(dodge_settle_s))
            if dodge_settle_s is not None
            else (0.025 if isinstance(self._executor, Win32DesktopExecutor) else 0.0)
        )
        self._turn_click_count: int = 0
        self._desktop_act_active: bool = False

        self._state_lock = threading.RLock()
        self._exec_lock = threading.Lock()
        self._task_local = threading.local()
        self._active_observation = None
        self._guarded_tid: int = 0
        self._guarded_is_aborted: Optional[Callable[[], bool]] = None

        self.desktop_control_enabled: bool = True
        self.confirm_high_risk: bool = True

        self._abort_flag = threading.Event()
        self._abort_epoch: int = 0
        self._emergency_stop_count: int = 0
        self._last_emergency_stop_reason: str = ""
        self._last_emergency_stop_at: Optional[float] = None
        self._queued_actions: int = 0
        self._running_tool: str = ""
        self.dispatch_gate: LiveDispatchGate = LiveDispatchGate()
        self.keyboard_audio_guard: KeyboardAudioGuard = KeyboardAudioGuard()

        self._pending_tokens: Dict[str, PendingConfirmation] = {}
        self._pending_selections: Dict[str, PendingWindowSelection] = {}
        self._audit_log: Deque[Dict[str, Any]] = deque(maxlen=MAX_AUDIT_LOG)
        self._last_event: Optional[Dict[str, Any]] = None
        self._stats: Dict[str, int] = {
            "executed": 0,
            "blocked": 0,
            "pending_confirmations_issued": 0,
            "confirmed_executions": 0,
            "disambiguations_issued": 0,
            "disambiguations_resolved": 0,
            "aborted": 0,
            "errors": 0,
        }
        self._load()

    def _load(self) -> None:
        if self.config_path is None or not self.config_path.is_file():
            return
        try:
            data = json.loads(self.config_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(data, dict):
            return
        if isinstance(data.get("desktop_control_enabled"), bool):
            self.desktop_control_enabled = data["desktop_control_enabled"]
        if isinstance(data.get("confirm_high_risk"), bool):
            self.confirm_high_risk = data["confirm_high_risk"]

    def _save(self) -> None:
        if self.config_path is None:
            return
        existing: Dict[str, Any] = {}
        if self.config_path.is_file():
            try:
                parsed = json.loads(self.config_path.read_text(encoding="utf-8"))
                if isinstance(parsed, dict):
                    existing = dict(parsed)
            except (OSError, ValueError):
                existing = {}
        existing["desktop_control_enabled"] = bool(self.desktop_control_enabled)
        existing["confirm_high_risk"] = bool(self.confirm_high_risk)
        existing["version"] = DESKTOP_CONTROL_VERSION
        try:
            self.config_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.config_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(existing, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            tmp.replace(self.config_path)
        except OSError:
            pass

    def _prune_expired_tokens_locked(self) -> None:
        now = time.monotonic()
        expired = [tok for tok, item in self._pending_tokens.items() if now >= item.expires_at]
        for tok in expired:
            self._pending_tokens.pop(tok, None)

    def _prune_expired_selections_locked(self) -> None:
        now = time.monotonic()
        expired = [tok for tok, item in self._pending_selections.items() if now >= item.expires_at]
        for tok in expired:
            self._pending_selections.pop(tok, None)

    @property
    def desktop_act_active(self) -> bool:
        with self._state_lock:
            return bool(self._desktop_act_active)

    @property
    def running_tool(self) -> str:
        with self._state_lock:
            return str(self._running_tool or "")

    def _record_event(
        self,
        *,
        tool: str,
        status: str,
        summary: str,
        risk_level: str = "low",
        detail: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        evt = {
            "id": uuid.uuid4().hex[:10],
            "ts": round(time.time(), 3),
            "tool": tool,
            "status": status,  # executed | pending_confirmation | blocked | emergency_stopped | error
            "risk_level": risk_level,
            "summary": summary,
            "detail": dict(detail or {}),
        }
        with self._state_lock:
            self._audit_log.appendleft(evt)
            self._last_event = evt
            if status == "executed":
                self._stats["executed"] += 1
            elif status == "blocked":
                self._stats["blocked"] += 1
            elif status == "pending_confirmation":
                self._stats["pending_confirmations_issued"] += 1
            elif status == "emergency_stopped":
                self._stats["aborted"] += 1
            elif status == "error":
                self._stats["errors"] += 1
        if self._on_event is not None:
            try:
                self._on_event(evt)
            except Exception:
                pass
        return evt

    def update_settings(
        self,
        *,
        desktop_control_enabled: Optional[bool] = None,
        confirm_high_risk: Optional[bool] = None,
    ) -> Dict[str, Any]:
        with self._state_lock:
            if desktop_control_enabled is not None:
                if type(desktop_control_enabled) is not bool:
                    raise ValueError("desktop_control_enabled 必须为布尔值。")
                self.desktop_control_enabled = desktop_control_enabled
                if not desktop_control_enabled:
                    self._abort_epoch += 1
                    if self._active_observation is not None:
                        self._active_observation.end()
                    self._pending_tokens.clear()
                    self._pending_selections.clear()
            if confirm_high_risk is not None:
                if type(confirm_high_risk) is not bool:
                    raise ValueError("confirm_high_risk 必须为布尔值。")
                self.confirm_high_risk = confirm_high_risk
            self._save()
        return self.snapshot()

    @property
    def is_emergency_stopped(self) -> bool:
        return self._abort_flag.is_set()

    def clear_emergency_stop(self) -> None:
        with self._state_lock:
            self._abort_flag.clear()
        self.dispatch_gate.clear_hard_pause(reason="clear_emergency_stop")

    def reset_turn_click_budget(
        self,
        reason: str = "new_user_turn",
        max_steps: Optional[int] = None,
        max_act_steps: Optional[int] = None,
    ) -> int:
        """Reset the per-turn automatic click step counter.

        When `max_steps` is provided (e.g. `gui_agent.run_goal()` setting `max_steps=12`, or `60` for
        low-risk painting/drawing tasks), temporarily elevates/configures the per-task click circuit
        breaker for this run; when omitted (normal user turns), restores the safe default
        (`self._default_max_click_steps` and `self._default_max_act_steps`).
        """
        with self._state_lock:
            prev = self._turn_click_count
            self._turn_click_count = 0
            if max_steps is not None:
                self._max_click_steps = max(1, min(MAX_ELEVATED_CLICK_STEPS, int(max_steps)))
            else:
                self._max_click_steps = self._default_max_click_steps
            if max_act_steps is not None:
                self._max_act_steps = max(1, min(MAX_ELEVATED_CLICK_STEPS, int(max_act_steps)))
            else:
                self._max_act_steps = self._default_max_act_steps
            return prev

    def elevate_turn_click_budget(
        self,
        *,
        max_steps: int,
        max_act_steps: Optional[int] = None,
    ) -> None:
        """Raise the current turn's click/batch caps without resetting `turn_click_count`."""
        with self._state_lock:
            self._max_click_steps = max(
                self._max_click_steps,
                max(1, min(MAX_ELEVATED_CLICK_STEPS, int(max_steps))),
            )
            if max_act_steps is not None:
                self._max_act_steps = max(
                    self._max_act_steps,
                    max(1, min(MAX_ELEVATED_CLICK_STEPS, int(max_act_steps))),
                )

    def _current_sensitive_keywords(self) -> List[str]:
        if self._sensitive_keywords_provider is not None:
            try:
                kws = list(self._sensitive_keywords_provider() or [])
                if kws:
                    return kws
            except Exception:
                pass
        return list(DEFAULT_SENSITIVE_KEYWORDS)

    def _resolve_fresh_capture_meta(self) -> Optional[Dict[str, Any]]:
        meta: Optional[Dict[str, Any]] = None
        if self._get_last_capture_meta is not None:
            try:
                meta = self._get_last_capture_meta()
            except Exception:
                meta = None
        else:
            meta = get_standalone_last_capture_meta()
        if not isinstance(meta, dict):
            return None
        if _extract_bbox_tuple(meta.get("bbox")) is None:
            return None
        has_ts = False
        if meta.get("monotonic_ts") is not None:
            try:
                age_mono = time.monotonic() - float(meta["monotonic_ts"])
                has_ts = True
                if not math.isfinite(age_mono) or age_mono > self._capture_meta_max_age_s or age_mono < -5.0:
                    return None
            except (TypeError, ValueError):
                return None
        if meta.get("timestamp") is not None:
            try:
                age_wall = time.time() - float(meta["timestamp"])
                has_ts = True
                if not math.isfinite(age_wall) or age_wall > self._capture_meta_max_age_s or age_wall < -60.0:
                    return None
            except (TypeError, ValueError):
                return None
        if not has_ts:
            return None
        return meta

    def _inspect_window_at_point(
        self,
        px: int,
        py: int,
        cached_windows: Optional[Sequence[Dict[str, Any]]] = None,
    ) -> Optional[Dict[str, Any]]:
        fn = getattr(self._executor, "window_at_point", None)
        if callable(fn):
            try:
                hit = fn(px, py)
                if isinstance(hit, dict):
                    return hit
            except Exception:
                pass
        wins = cached_windows if cached_windows is not None else (self._executor.list_windows("") or [])
        for w in wins:
            if not isinstance(w, dict) or w.get("minimized") is True or w.get("visible") is False:
                continue
            rect = _extract_bbox_tuple(w.get("rect"))
            if rect is None:
                continue
            l, t, r, b = rect
            if l <= px < r and t <= py < b:
                return dict(w)
        return None

    def _find_underlying_business_window_at_point(
        self,
        px: int,
        py: int,
        *,
        target_win: Optional[Dict[str, Any]] = None,
        cached_windows: Optional[Sequence[Dict[str, Any]]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Find the nearest visible non-parasite window underneath parasite at physical `(px, py)`.

        Returns the underlying window dict (including sensitive windows so callers can block them
        with `blocked_sensitive_window`), or `None` if only parasite / desktop shell is at `(px, py)`.
        """
        wins = cached_windows if cached_windows is not None else (self._executor.list_windows("") or [])
        for w in wins:
            if not isinstance(w, dict) or w.get("minimized") is True or w.get("visible") is False:
                continue
            if is_self_parasite_window(w, self_pid=self._self_pid):
                continue
            if is_protected_shell_window(w):
                continue
            if is_tool_or_widget_window(w):
                continue
            rect = _extract_bbox_tuple(w.get("rect"))
            if rect is None:
                continue
            l, t, r, b = rect
            if l <= px < r and t <= py < b:
                return dict(w)
        if isinstance(target_win, dict) and not is_self_parasite_window(target_win, self_pid=self._self_pid):
            if not is_protected_shell_window(target_win):
                trect = _extract_bbox_tuple(target_win.get("rect"))
                if trect is not None and trect[0] <= px < trect[2] and trect[1] <= py < trect[3]:
                    return dict(target_win)
        return None

    def _prepare_parasite_dodge(
        self,
        hit_win: Dict[str, Any],
        px: int,
        py: int,
        *,
        target_win: Optional[Dict[str, Any]],
        cached_windows: Sequence[Dict[str, Any]],
        sensitive_kws: Sequence[str],
    ) -> Tuple[str, Dict[str, Any]]:
        """Decide whether a click/drag/scroll hitting parasite can safely dodge (`SW_HIDE -> act -> SW_SHOWNOACTIVATE`)
        or must be blocked (`protected_window` / `blocked_sensitive_window`).
        """
        underlying = self._find_underlying_business_window_at_point(
            px,
            py,
            target_win=target_win,
            cached_windows=cached_windows,
        )
        if underlying is None:
            return (
                "block",
                {
                    "ok": False,
                    "blocked": True,
                    "error_code": "protected_window",
                    "error": "点击坐标落入 parasite 自身窗口且下方无业务窗口，已禁止点击。",
                },
            )
        under_kw = match_sensitive_window(underlying, sensitive_kws)
        if under_kw is not None:
            return (
                "block",
                {
                    "ok": False,
                    "blocked": True,
                    "error_code": "blocked_sensitive_window",
                    "matched_keyword": under_kw,
                    "window_title": str(underlying.get("title") or ""),
                    "error": f"parasite 下方目标窗口命中敏感隐私黑名单（{under_kw}），已禁止点击。",
                },
            )
        hide_fn = getattr(self._executor, "hide_window", None)
        show_fn = getattr(self._executor, "show_window_noactivate", None)
        parasite_hwnd = int(hit_win.get("hwnd") or 0)
        if not (callable(hide_fn) and callable(show_fn) and parasite_hwnd > 0):
            return (
                "block",
                {
                    "ok": False,
                    "blocked": True,
                    "error_code": "protected_window",
                    "error": "点击坐标落入 parasite 自身窗口，已禁止点击。",
                },
            )
        return (
            "dodge",
            {
                "parasite_hwnd": parasite_hwnd,
                "underlying_win": underlying,
                "hide_fn": hide_fn,
                "show_fn": show_fn,
            },
        )

    def emergency_stop(self, reason: str = "manual_emergency_stop", *, latch: bool = True) -> Dict[str, Any]:
        """Set abort flag, immediately clear all pending confirmation tokens, and abort queued actions."""
        with self._state_lock:
            self._abort_epoch += 1
            epoch_now = self._abort_epoch
            if self._active_observation is not None:
                self._active_observation.end()
            if latch:
                self._abort_flag.set()
            cleared_tokens = len(self._pending_tokens)
            self._pending_tokens.clear()
            cleared_selections = len(self._pending_selections)
            self._pending_selections.clear()
            queued_snapshot = self._queued_actions
            running_tool = self._running_tool
            self._emergency_stop_count += 1
            self._last_emergency_stop_reason = str(reason or "manual_emergency_stop")
            self._last_emergency_stop_at = round(time.time(), 3)
        if latch:
            self.dispatch_gate.hard_pause(reason=str(reason or "manual_emergency_stop"))
        else:
            self.dispatch_gate.clear_hard_pause(reason=str(reason or "non_latch_stop"))

        overlay_cleared = 0
        if self._overlay_manager is not None:
            try:
                ov_res = self._overlay_manager.clear(reason=f"emergency_stop:{reason}")
                if isinstance(ov_res, dict):
                    overlay_cleared = int(ov_res.get("cleared_count") or 0)
            except Exception:
                pass

        summary = (
            f"桌面快手急停触发（{reason}）：已清空 {cleared_tokens} 个待确认令牌"
            + (f"，中止排队动作 {queued_snapshot} 项" if queued_snapshot else "")
            + (f"，清空标注 {overlay_cleared} 项" if overlay_cleared else "")
        )
        self._record_event(
            tool=running_tool or "emergency_stop",
            status="emergency_stopped",
            risk_level="high",
            summary=summary,
            detail={
                "reason": reason,
                "abort_epoch": epoch_now,
                "cleared_tokens": cleared_tokens,
                "aborted_queued_actions": queued_snapshot,
                "overlay_cleared": overlay_cleared,
            },
        )
        return {
            "ok": True,
            "emergency_stopped": True,
            "reason": reason,
            "abort_epoch": epoch_now,
            "cleared_tokens": cleared_tokens,
            "cleared_selections": cleared_selections,
            "aborted_queued_actions": queued_snapshot,
            "overlay_cleared": overlay_cleared,
            "desktop_control": self.snapshot(),
        }

    def snapshot(self) -> Dict[str, Any]:
        with self._state_lock:
            self._prune_expired_tokens_locked()
            self._prune_expired_selections_locked()
            now = time.monotonic()
            pending = [p.public_dict(now) for p in self._pending_tokens.values()]
            pending_sels = [s.public_dict(now) for s in self._pending_selections.values()]
            latest_sel = pending_sels[-1] if pending_sels else None
            return {
                "ready": True,
                "version": DESKTOP_CONTROL_VERSION,
                "desktop_control_enabled": bool(self.desktop_control_enabled),
                "confirm_high_risk": bool(self.confirm_high_risk),
                "abort_flag": bool(self._abort_flag.is_set()),
                "abort_epoch": self._abort_epoch,
                "emergency_stop_count": self._emergency_stop_count,
                "last_emergency_stop_reason": self._last_emergency_stop_reason,
                "last_emergency_stop_at": self._last_emergency_stop_at,
                "queued_actions": self._queued_actions,
                "running_tool": self._running_tool,
                "desktop_act_active": bool(self._desktop_act_active),
                "dispatch_gate": self.dispatch_gate.snapshot(),
                "keyboard_audio_guard": self.keyboard_audio_guard.snapshot(),
                "pending_confirmations": pending,
                "pending_confirmation_count": len(pending),
                "pending_window_selection": latest_sel,
                "pending_window_selection_count": len(pending_sels),
                "turn_click_count": self._turn_click_count,
                "max_click_steps": self._max_click_steps,
                "max_act_steps": self._max_act_steps,
                "tools": list(DESKTOP_TOOL_NAMES),
                "last_event": dict(self._last_event) if self._last_event is not None else None,
                "audit_log": list(self._audit_log),
                "stats": dict(self._stats),
            }

    # ── High-Risk Confirmation Token Protocol ────────────────────────────────────

    def retire_pending_actions(self) -> None:
        """A different goal cannot later resume an earlier close or window choice."""
        with self._state_lock:
            self._pending_tokens.clear()
            self._pending_selections.clear()

    def _check_or_issue_confirmation(
        self,
        *,
        tool_name: str,
        fingerprint: str,
        summary: str,
        confirmed: bool,
        confirmation_token: str,
        meta: Optional[Dict[str, Any]] = None,
        mandatory: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Return None if approved to proceed; otherwise return a confirmation/rejection payload."""
        with self._state_lock:
            task = self.current_task
            if task is not None and task.aborted():
                return {"ok": False, "aborted": True, "error_code": "emergency_stopped"}
            if task is not None and task.approved_step:
                task.approved_step = False
                return None
            if not mandatory and not self.confirm_high_risk:
                return None
            self._prune_expired_tokens_locked()
            tok = (confirmation_token or "").strip()

            if confirmed:
                if not tok:
                    self._record_event(
                        tool=tool_name,
                        status="blocked",
                        risk_level="high",
                        summary=f"高风险动作缺少确认令牌，已拦截：{summary}",
                        detail={"error_code": "missing_confirmation_token"},
                    )
                    return {
                        "ok": False,
                        "blocked": True,
                        "requires_confirmation": True,
                        "error_code": "missing_confirmation_token",
                        "error": "高风险动作必须携带有效的 confirmation_token；请先发起请求获取令牌并向用户口头确认。",
                    }
                pending = self._pending_tokens.get(tok)
                if pending is None:
                    self._record_event(
                        tool=tool_name,
                        status="blocked",
                        risk_level="high",
                        summary=f"确认令牌无效、已过期或已被急停清空：{summary}",
                        detail={"error_code": "invalid_or_expired_token"},
                    )
                    return {
                        "ok": False,
                        "blocked": True,
                        "requires_confirmation": True,
                        "error_code": "invalid_or_expired_token",
                        "error": "确认令牌无效、已过期或已被急停清空，请重新发起确认后再执行。",
                    }
                if pending.tool_name != tool_name or pending.fingerprint != fingerprint:
                    self._record_event(
                        tool=tool_name,
                        status="blocked",
                        risk_level="high",
                        summary=f"确认令牌与目标操作不匹配，已拦截：{summary}",
                        detail={"error_code": "token_mismatch"},
                    )
                    return {
                        "ok": False,
                        "blocked": True,
                        "requires_confirmation": True,
                        "error_code": "token_mismatch",
                        "error": "确认令牌与当前操作参数不匹配，请重新向用户口头确认。",
                    }
                # Single-use consumption
                self._pending_tokens.pop(tok, None)
                self._stats["confirmed_executions"] += 1
                return None

            # Issue a fresh 30s TTL confirmation token
            now = time.monotonic()
            new_token = f"dc_{uuid.uuid4().hex[:12]}"
            self._pending_tokens[new_token] = PendingConfirmation(
                token=new_token,
                tool_name=tool_name,
                fingerprint=fingerprint,
                summary=summary,
                created_at=now,
                expires_at=now + self._confirmation_ttl_s,
                meta=dict(meta or {}),
            )

        self._record_event(
            tool=tool_name,
            status="pending_confirmation",
            risk_level="high",
            summary=f"等待用户口头确认：{summary}",
            detail={"confirmation_token": new_token, "expires_in_s": int(self._confirmation_ttl_s), **(meta or {})},
        )
        return {
            "ok": False,
            "requires_confirmation": True,
            "confirmation_token": new_token,
            "expires_in_s": int(self._confirmation_ttl_s),
            "tool": tool_name,
            "risk_level": "high",
            "action_summary": summary,
            "message": (
                f"该操作属于高风险动作（{summary}），请先用简短口语向用户确认是否执行；"
                "得到用户明确同意后，再携带 confirmed=True 与 confirmation_token 调用执行。"
            ),
        }

    # ── Serialized Execution Wrapper (with Master Switch & Emergency Stop Guard) ─

    @property
    def current_task(self) -> Optional[DesktopTask]:
        return getattr(self._task_local, "task", None)

    @contextmanager
    def bind_task(self, task: DesktopTask):
        previous = self.current_task
        self._task_local.task = task
        try:
            yield
        finally:
            self._task_local.task = previous

    def _send_pointer(self, fn: Callable, *args: Any, target: Tuple[int, int],
                      is_aborted: Callable[[], bool], **kwargs: Any) -> Dict[str, Any]:
        # Win32 checks every movement itself. Older adapters may leave the cursor at target.
        read = getattr(self._executor, "get_cursor_pos", None)
        move = getattr(self._executor, "set_cursor_pos", None)
        if isinstance(self._executor, Win32DesktopExecutor):
            return self._send_once(fn, *args, input_task=self.current_task, is_aborted=is_aborted, **kwargs)
        if None in target or not callable(read) or not callable(move):
            return self._send_once(fn, *args, is_aborted=is_aborted, **kwargs)
        try:
            origin = read()
            if origin is None:
                return _PointerYield("cursor_unavailable").result(False)
            res = self._send_once(fn, *args, is_aborted=is_aborted, **kwargs)
            if not res.get("ok"):
                return res
            task = self.current_task
            taken, reason = self._check_human_takeover(is_aborted, baseline_input_tick=task.tick if task else None)
            if taken:
                # The adapter already acknowledged the input. Yield before any restoration.
                return {**_PointerYield(reason).result(True), "input_delivered": True}
            pos = read()
            if pos != origin:
                if (pos != target or "cursor_restored" in res or read() != target
                        or is_aborted() or not move(*origin) or read() != origin):
                    return _PointerYield("cursor_readback_mismatch").result(True)
            res.update(cursor_restored=True, original_cursor=list(origin))
            return res
        except Exception:
            if self.current_task is None:
                raise
            return _unverified("pointer_exception", attempted=True)

    def _send_once(self, fn: Callable, *args: Any, is_aborted: Callable[[], bool],
                   target_hwnd: int = 0, optional: Optional[Dict[str, Any]] = None,
                   check_focus: bool = True, check_pointer: bool = True, **kwargs: Any) -> Dict[str, Any]:
        # Adapt older executor signatures BEFORE dispatch. A TypeError inside an executor
        # may happen after SendInput; retrying with fewer arguments would send twice.
        if optional:
            try:
                inspect.signature(fn).bind(*args, **kwargs, **optional, is_aborted=is_aborted)
            except TypeError:
                if optional.get("clear_first"):
                    return {"ok": False, "error_code": "clear_first_unsupported"}
            else:
                kwargs.update(optional)
        task = self.current_task
        if task is not None:
            denied = task.check(require_focus=check_focus, require_pointer_still=check_pointer)
            if denied:
                return denied
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped"}
        try:
            result = fn(*args, **kwargs, is_aborted=is_aborted)
        except Exception:
            if task is None:
                raise
            return _unverified("executor_exception", attempted=True)
        if not isinstance(result, dict) or type(result.get("ok")) is not bool:
            return _unverified("missing_receipt", attempted=True)
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped"}
        if result.get("paused_by_user") and not result["ok"]:
            return result
        if result.get("result_unknown"):
            unknown = _unverified(result.get("stale_reason") or "executor_unverified", attempted=True)
            if result.get("effect_status") in ("STALE", "PENDING"):
                unknown["effect_status"] = result["effect_status"]
            return unknown
        if result["ok"] and any(result.get(key) for key in
                                ("blocked", "aborted", "stale_target", "paused_by_user", "requires_confirmation")):
            return _unverified("inconsistent_receipt", attempted=True)
        if not result["ok"]:
            # Only pre-dispatch checks may request an automatic re-observation.
            if result.get("stale_target") or result.get("error_code") == "stale_target":
                return {**_unverified("executor_stale", attempted=True), "effect_status": "STALE"}
            if not any(result.get(k) for k in ("error_code", "blocked", "aborted", "requires_confirmation")):
                return _unverified("missing_failure_reason", attempted=True)
            return result
        if task is not None:
            if target_hwnd and task.focus is not None:
                if result.get("hwnd", target_hwnd) != target_hwnd or task.live_focus() != target_hwnd:
                    return _unverified("focus_not_acquired", attempted=True)
                task.focus = target_hwnd
                result["effect_status"] = "SUCCESS"
            task.refresh_tick()
        return result

    def _run_guarded(
        self,
        tool_name: str,
        risk_level: str,
        fn: Callable[[Callable[[], bool]], Dict[str, Any]],
    ) -> Dict[str, Any]:
        task = self.current_task
        cur_tid = threading.get_ident()
        nested_is_aborted: Optional[Callable[[], bool]] = None
        with self._state_lock:
            if not self.desktop_control_enabled:
                self._record_event(
                    tool=tool_name,
                    status="blocked",
                    risk_level=risk_level,
                    summary=f"总开关已关闭，已拦截 {tool_name}",
                    detail={"error_code": "desktop_control_disabled"},
                )
                return {
                    "ok": False,
                    "blocked": True,
                    "error_code": "desktop_control_disabled",
                    "error": "桌面快手操控总开关已关闭（desktop_control_disabled），已拦截本次桌面操作。",
                }
            if self._guarded_tid == cur_tid and self._guarded_is_aborted is not None:
                nested_is_aborted = self._guarded_is_aborted
            else:
                my_epoch = self._abort_epoch
                self._queued_actions += 1

        if nested_is_aborted is not None:
            if nested_is_aborted():
                return {
                    "ok": False,
                    "aborted": True,
                    "error_code": "emergency_stopped",
                    "error": "动作已被急停中止。",
                }
            return fn(nested_is_aborted)

        try:
            with self._exec_lock:
                with self._state_lock:
                    if not self.desktop_control_enabled:
                        self._record_event(
                            tool=tool_name,
                            status="blocked",
                            risk_level=risk_level,
                            summary=f"排队期间总开关关闭，已拦截 {tool_name}",
                            detail={"error_code": "desktop_control_disabled"},
                        )
                        return {
                            "ok": False,
                            "blocked": True,
                            "error_code": "desktop_control_disabled",
                            "error": "桌面快手操控总开关已关闭（desktop_control_disabled）。",
                        }
                    if my_epoch != self._abort_epoch or (task is not None and task.aborted()):
                        self._record_event(
                            tool=tool_name,
                            status="emergency_stopped",
                            risk_level=risk_level,
                            summary=f"排队动作已因急停中止：{tool_name}",
                            detail={"error_code": "emergency_stopped", "queued_epoch": my_epoch, "current_epoch": self._abort_epoch},
                        )
                        return {
                            "ok": False,
                            "aborted": True,
                            "error_code": "emergency_stopped",
                            "error": "动作在排队期间已被急停中止。",
                        }
                    # Fresh post-stop user-initiated action clears the previous abort latch
                    self._abort_flag.clear()
                    self._running_tool = tool_name

                def _is_aborted() -> bool:
                    with self._state_lock:
                        return (my_epoch != self._abort_epoch or not self.desktop_control_enabled
                                or (task is not None and task.aborted()))

                with self._state_lock:
                    self._guarded_tid = cur_tid
                    self._guarded_is_aborted = _is_aborted

                try:
                    return fn(_is_aborted)
                finally:
                    with self._state_lock:
                        self._guarded_tid = 0
                        self._guarded_is_aborted = None
                        if self._running_tool == tool_name:
                            self._running_tool = ""
        finally:
            with self._state_lock:
                self._queued_actions = max(0, self._queued_actions - 1)

    # ── Multi-Window Disambiguation Helpers (v42) ────────────────────────────────

    def _issue_window_disambiguation(
        self,
        *,
        tool_name: str,
        query: str,
        matches: Sequence[Dict[str, Any]],
        action_args: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        candidates: List[Dict[str, Any]] = []
        for idx, w in enumerate(matches[:8], start=1):
            candidates.append(
                {
                    "index": idx,
                    "hwnd": int(w.get("hwnd") or 0),
                    "pid": w.get("pid"),
                    "title": str(w.get("title") or "").strip(),
                    "process_name": str(w.get("process_name") or "").strip(),
                    "minimized": bool(w.get("minimized", False)),
                }
            )
        now = time.monotonic()
        tok = f"ws_{uuid.uuid4().hex[:12]}"
        with self._state_lock:
            self._prune_expired_selections_locked()
            self._pending_selections[tok] = PendingWindowSelection(
                token=tok,
                tool_name=tool_name,
                query=query,
                candidates=candidates,
                created_at=now,
                expires_at=now + self._selection_ttl_s,
                action_args=dict(action_args or {}),
            )
            self._stats["disambiguations_issued"] += 1

        preview_lines = [f"{c['index']}. {c['title'] or c['process_name']}" for c in candidates[:4]]
        summary = f"匹配到 {len(candidates)} 个「{query}」窗口，请选择：{' / '.join(preview_lines)}"
        self._record_event(
            tool=tool_name,
            status="disambiguation_required",
            risk_level="low",
            summary=summary,
            detail={
                "error_code": "multiple_windows_matched",
                "query": query,
                "tool": tool_name,
                "candidates": candidates,
                "selection_token": tok,
                "expires_in_s": int(self._selection_ttl_s),
                "action_args": dict(action_args or {}),
            },
        )
        return {
            "ok": False,
            "status": "disambiguation_required",
            "error_code": "multiple_windows_matched",
            "query": query,
            "tool": tool_name,
            "candidates": candidates,
            "selection_token": tok,
            "expires_in_s": int(self._selection_ttl_s),
            "message": summary,
        }

    def _resolve_disambiguated_candidate(
        self,
        *,
        all_wins: Sequence[Dict[str, Any]],
        selection_token: str = "",
        hwnd: Optional[int] = None,
        window_index: Optional[int] = None,
        matches: Optional[Sequence[Dict[str, Any]]] = None,
    ) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
        """Resolve an explicit `selection_token` / `hwnd` / `window_index`.

        Returns `(matched_window, error_payload)`.
        """
        tok = str(selection_token or "").strip()
        req_hwnd: Optional[int] = None
        if hwnd is not None and not isinstance(hwnd, bool):
            try:
                req_hwnd = int(hwnd)
            except (TypeError, ValueError):
                return None, {"ok": False, "error_code": "invalid_hwnd", "error": "无效的窗口句柄 hwnd。"}
        req_idx: Optional[int] = None
        if window_index is not None and not isinstance(window_index, bool):
            try:
                req_idx = int(window_index)
            except (TypeError, ValueError):
                return None, {"ok": False, "error_code": "invalid_window_index", "error": "无效的窗口序号 window_index。"}

        win_by_hwnd = {int(w.get("hwnd") or 0): dict(w) for w in all_wins if isinstance(w, dict) and w.get("hwnd")}

        if tok:
            with self._state_lock:
                self._prune_expired_selections_locked()
                pending = self._pending_selections.get(tok)
            if pending is None:
                return None, {
                    "ok": False,
                    "error_code": "invalid_or_expired_selection_token",
                    "error": "窗口选择令牌无效、已过期或已被急停清空，请重新查询窗口。",
                }
            chosen: Optional[Dict[str, Any]] = None
            if req_hwnd is not None:
                chosen = next((c for c in pending.candidates if int(c["hwnd"]) == req_hwnd), None)
            elif req_idx is not None:
                chosen = next((c for c in pending.candidates if int(c["index"]) == req_idx), None)
            else:
                return None, {
                    "ok": False,
                    "error_code": "missing_window_choice",
                    "error": "请提供 window_index（编号）或 hwnd 以确认目标窗口。",
                }
            if chosen is None:
                return None, {
                    "ok": False,
                    "error_code": "invalid_window_choice",
                    "error": f"未在候选列表中找到指定窗口（index={req_idx}, hwnd={req_hwnd}）。",
                }
            with self._state_lock:
                self._pending_selections.pop(tok, None)
                self._stats["disambiguations_resolved"] += 1
            live_win = win_by_hwnd.get(int(chosen["hwnd"]))
            if (not live_win or any(chosen.get(k) and chosen[k] != live_win.get(k)
                                    for k in ("pid", "process_name"))):
                return None, _unverified("window_selection_expired")
            return live_win, None

        if req_hwnd is not None:
            live_win = win_by_hwnd.get(req_hwnd)
            if live_win is not None:
                return live_win, None
            return None, {"ok": False, "error_code": "window_not_found", "error": f"未找到句柄为 {req_hwnd} 的可见窗口。"}

        if req_idx is not None and matches is not None:
            if 1 <= req_idx <= len(matches):
                return dict(matches[req_idx - 1]), None
            return None, {
                "ok": False,
                "error_code": "invalid_window_choice",
                "error": f"窗口序号 {req_idx} 超出候选范围（共 {len(matches)} 个）。",
            }

        return None, None

    def select_window(
        self,
        *,
        selection_token: str = "",
        window_index: Optional[int] = None,
        hwnd: Optional[int] = None,
        confirmed: bool = False,
        confirmation_token: str = "",
    ) -> Dict[str, Any]:
        """Resolve a pending `disambiguation_required` selection (by token + index/hwnd) and execute immediately."""
        tok = str(selection_token or "").strip()
        pending: Optional[PendingWindowSelection] = None
        if tok:
            with self._state_lock:
                self._prune_expired_selections_locked()
                pending = self._pending_selections.get(tok)
            if pending is None:
                return {
                    "ok": False,
                    "error_code": "invalid_or_expired_selection_token",
                    "error": "窗口选择令牌无效、已过期或已被清空，请重新发起切窗。",
                }
            tool_name = pending.tool_name
            q = pending.query
            a_args = dict(pending.action_args)
            if tool_name == "desktop_window_action":
                res = self.desktop_window_action(
                    str(a_args.get("action") or "restore"),
                    q,
                    scale=a_args.get("scale"),
                    width_pct=a_args.get("width_pct"),
                    height_pct=a_args.get("height_pct"),
                    hwnd=hwnd,
                    window_index=window_index,
                    selection_token=tok,
                )
            elif tool_name == "desktop_close_window":
                res = self.desktop_close_window(
                    q,
                    confirmed=bool(confirmed or a_args.get("confirmed", False)),
                    confirmation_token=str(confirmation_token or a_args.get("confirmation_token") or ""),
                    hwnd=hwnd,
                    window_index=window_index,
                    selection_token=tok,
                )
            else:
                res = self.desktop_focus_window(
                    q,
                    hwnd=hwnd,
                    window_index=window_index,
                    selection_token=tok,
                )
            res = dict(res)
            res["selection_resolved"] = bool(res.get("ok") or res.get("requires_confirmation"))
            res["selection_token"] = tok
            if res.get("ok") and self._user_habits is not None:
                try:
                    app_cand = str(res.get("process_name") or res.get("title") or q or "").strip()
                    rec = self._user_habits.record_success(
                        app_name=app_cand,
                        goal=q,
                        source="window_disambiguation",
                    )
                    if isinstance(rec, dict) and rec.get("recorded"):
                        res["habit_recorded"] = True
                except Exception:
                    pass
            return res

        if hwnd is not None:
            res = self.desktop_focus_window("", hwnd=hwnd)
            res = dict(res)
            res["selection_resolved"] = bool(res.get("ok"))
            return res

        return {
            "ok": False,
            "error_code": "missing_selection_token",
            "error": "请提供有效的 selection_token 或 hwnd。",
        }

    def cancel_window_selection(self, selection_token: str = "") -> Dict[str, Any]:
        tok = str(selection_token or "").strip()
        with self._state_lock:
            self._prune_expired_selections_locked()
            if tok:
                removed = 1 if self._pending_selections.pop(tok, None) is not None else 0
            else:
                removed = len(self._pending_selections)
                self._pending_selections.clear()
        return {"ok": True, "cancelled": removed, "selection_token": tok}

    # ── Session Ledger Helpers ───────────────────────────────────────────────────

    def _safe_list_windows(self) -> List[Dict[str, Any]]:
        try:
            wins = self._executor.list_windows("") or []
            return [dict(w) for w in wins if isinstance(w, dict)]
        except Exception:
            return []

    def _record_post_open_window(
        self,
        pre_hwnds: Sequence[int],
        *,
        keyword: str = "",
        app_name: str = "",
        action: str = "open_app",
        res: Optional[Dict[str, Any]] = None,
        prefer_browser: bool = False,
    ) -> List[int]:
        """Record newly opened or surfaced window(s) into `self.session_ledger`."""
        recorded: List[int] = []
        pre_set = {int(h) for h in pre_hwnds if int(h or 0) > 0}
        if isinstance(res, dict):
            direct_hwnd = int(res.get("hwnd") or 0)
            if direct_hwnd > 0:
                self.session_ledger.record_window_touch(
                    direct_hwnd,
                    process_name=str(res.get("process_name") or ""),
                    title=str(res.get("title") or app_name or ""),
                    keyword=keyword or app_name,
                    opened_by_agent=True,
                    action=action,
                )
                recorded.append(direct_hwnd)
                return recorded

        post_wins = self._safe_list_windows()
        new_wins = [
            w for w in post_wins
            if int(w.get("hwnd") or 0) > 0
            and int(w.get("hwnd") or 0) not in pre_set
            and not is_protected_shell_window(w)
            and not is_self_parasite_window(w, self_pid=self._self_pid)
        ]
        for w in new_wins:
            h = int(w.get("hwnd") or 0)
            self.session_ledger.record_window_touch(
                h,
                process_name=str(w.get("process_name") or ""),
                title=str(w.get("title") or ""),
                keyword=keyword or app_name,
                opened_by_agent=True,
                action=action,
            )
            recorded.append(h)
        if recorded:
            return recorded

        if app_name:
            matches = find_matching_windows(post_wins, app_name, skip_shell=True, skip_self=True, self_pid=self._self_pid)
            if matches:
                top = matches[0]
                h = int(top.get("hwnd") or 0)
                if h > 0:
                    self.session_ledger.record_window_touch(
                        h,
                        process_name=str(top.get("process_name") or ""),
                        title=str(top.get("title") or ""),
                        keyword=keyword or app_name,
                        opened_by_agent=True,
                        action=action,
                    )
                    recorded.append(h)
                    return recorded

        if prefer_browser:
            fg = self.get_foreground_business_window()
            if isinstance(fg, dict) and is_known_browser_window(fg):
                h = int(fg.get("hwnd") or 0)
                if h > 0:
                    self.session_ledger.record_window_touch(
                        h,
                        process_name=str(fg.get("process_name") or ""),
                        title=str(fg.get("title") or ""),
                        keyword=keyword or app_name,
                        opened_by_agent=True,
                        action=action,
                    )
                    recorded.append(h)
        return recorded

    # ── Desktop Fast-Hand Tool Implementations ───────────────────────────────────

    def desktop_open_app(self, app_name: str) -> Dict[str, Any]:
        raw = str(app_name or "").strip()
        parsed = clean_app_or_window_query(raw)
        clean = parsed["cleaned"] or raw

        def _exec(is_aborted: Callable[[], bool]) -> Dict[str, Any]:
            # Strictly validate BOTH raw and cleaned input against dangerous commands & injection
            dangerous_raw, reason_raw = is_dangerous_app_request(raw)
            if dangerous_raw:
                self._record_event(
                    tool="desktop_open_app",
                    status="blocked",
                    risk_level="high",
                    summary=f"已拒绝危险命令：{raw[:60]}",
                    detail={"error_code": "dangerous_command_blocked", "reason": reason_raw},
                )
                return {
                    "ok": False,
                    "blocked": True,
                    "error_code": "dangerous_command_blocked",
                    "error": reason_raw,
                }
            if clean != raw:
                dangerous_clean, reason_clean = is_dangerous_app_request(clean)
                if dangerous_clean:
                    self._record_event(
                        tool="desktop_open_app",
                        status="blocked",
                        risk_level="high",
                        summary=f"已拒绝危险命令：{clean[:60]}",
                        detail={"error_code": "dangerous_command_blocked", "reason": reason_clean},
                    )
                    return {
                        "ok": False,
                        "blocked": True,
                        "error_code": "dangerous_command_blocked",
                        "error": reason_clean,
                    }

            pre_hwnds = [int(w.get("hwnd") or 0) for w in self._safe_list_windows()]
            effective_query = clean
            generic_browser_meta: Optional[Dict[str, Any]] = None
            if is_generic_browser_query(clean):
                generic_browser_meta = self.resolve_generic_browser()
                if generic_browser_meta is not None:
                    # For non-Win32 executors (e.g. test doubles) or explicit default-browser override,
                    # forward the dynamically resolved browser name so '浏览器' never dead-ends on Edge.
                    if not isinstance(self._executor, Win32DesktopExecutor) or self._default_browser_provider is not None:
                        if generic_browser_meta.get("window") and int(generic_browser_meta.get("hwnd") or 0) > 0:
                            win_info = dict(generic_browser_meta["window"])
                            fres = self._send_once(
                                self._executor.focus_window,
                                int(win_info["hwnd"]),
                                win_info,
                                is_aborted=is_aborted,
                                check_focus=False,
                                check_pointer=False,
                            )
                            if isinstance(fres, dict) and fres.get("ok"):
                                res = {
                                    **fres,
                                    "ok": True,
                                    "app_name": str(generic_browser_meta.get("display_name") or win_info.get("title") or clean),
                                    "cleaned_query": clean,
                                    "resolved_from_generic": "browser",
                                    "resolved_browser": str(generic_browser_meta.get("canonical") or ""),
                                    "browser_resolution_source": str(generic_browser_meta.get("source") or ""),
                                    "source": f"generic_browser:{generic_browser_meta.get('source', 'running')}",
                                    "activated_existing_window": True,
                                }
                            else:
                                effective_query = str(
                                    generic_browser_meta.get("query") or generic_browser_meta.get("canonical") or clean
                                )
                                res = self._send_once(
                                    self._executor.open_app,
                                    effective_query,
                                    is_aborted=is_aborted,
                                    check_focus=False,
                                    check_pointer=False,
                                )
                        else:
                            effective_query = str(
                                generic_browser_meta.get("query") or generic_browser_meta.get("canonical") or clean
                            )
                            res = self._send_once(
                                self._executor.open_app,
                                effective_query,
                                is_aborted=is_aborted,
                                check_focus=False,
                                check_pointer=False,
                            )
                    else:
                        res = self._send_once(
                            self._executor.open_app,
                            effective_query,
                            is_aborted=is_aborted,
                            check_focus=False,
                            check_pointer=False,
                        )
                else:
                    res = self._send_once(
                        self._executor.open_app,
                        effective_query,
                        is_aborted=is_aborted,
                        check_focus=False,
                        check_pointer=False,
                    )
            else:
                res = self._send_once(
                    self._executor.open_app,
                    effective_query,
                    is_aborted=is_aborted,
                    check_focus=False,
                    check_pointer=False,
                )
            if isinstance(res, dict) and generic_browser_meta is not None:
                res = {
                    **res,
                    "resolved_from_generic": "browser",
                    "resolved_browser": str(res.get("resolved_browser") or generic_browser_meta.get("canonical") or ""),
                    "browser_resolution_source": str(
                        res.get("browser_resolution_source") or generic_browser_meta.get("source") or ""
                    ),
                }
            if isinstance(res, dict) and parsed["had_stopwords"]:
                res = {**res, "raw_query": raw, "cleaned_query": clean}
            if res.get("ok"):
                disp = str(res.get("app_name") or clean)
                src = str(res.get("source") or "")
                verb = "已拉回" if src in ("l1_running_window", "l1_5_tray_hidden_window", "l1_tray_process") else "已打开应用"
                rec_hwnds = self._record_post_open_window(
                    pre_hwnds,
                    keyword=clean,
                    app_name=disp,
                    action="open_app",
                    res=res,
                )
                if rec_hwnds and "hwnd" not in res:
                    res = {**res, "hwnd": rec_hwnds[0]}
                if self._user_habits is not None:
                    try:
                        rec = self._user_habits.record_success(
                            app_name=disp,
                            goal=raw,
                            source="desktop_open_app",
                        )
                        if isinstance(rec, dict) and rec.get("recorded"):
                            res = {**res, "habit_recorded": True}
                    except Exception:
                        pass
                self._record_event(
                    tool="desktop_open_app",
                    status="executed",
                    risk_level="low",
                    summary=f"{verb}：{disp}",
                    detail={"app_name": disp, "source": src, "cleaned_query": clean},
                )
            elif res.get("paused_by_user"):
                self._record_event(
                    tool="desktop_open_app",
                    status="paused_by_user",
                    risk_level="low",
                    summary=f"检测到人工接管，已暂停打开应用：{clean}",
                )
            elif res.get("aborted"):
                self._record_event(
                    tool="desktop_open_app",
                    status="emergency_stopped",
                    risk_level="low",
                    summary=f"打开应用已急停中止：{clean}",
                )
            else:
                cands = res.get("candidates") or []
                self._record_event(
                    tool="desktop_open_app",
                    status="error",
                    risk_level="low",
                    summary=f"打开应用失败：{clean}（{res.get('error', '')}）",
                    detail={
                        "error_code": res.get("error_code", "open_failed"),
                        "fuzzy_fallback": bool(res.get("fuzzy_fallback", False)),
                        "candidates": cands[:3],
                    },
                )
            return res

        return self._run_guarded("desktop_open_app", "low", _exec)

    def desktop_list_windows(self, filter_text: str = "") -> Dict[str, Any]:
        ft = str(filter_text or "").strip()

        def _exec(is_aborted: Callable[[], bool]) -> Dict[str, Any]:
            if is_aborted():
                return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "动作已被急停中止。"}
            raw_wins = self._executor.list_windows(ft) or []
            filtered: List[Dict[str, Any]] = []
            ft_l = ft.lower()
            for w in raw_wins:
                if not isinstance(w, dict):
                    continue
                if is_protected_shell_window(w):
                    continue
                title = str(w.get("title") or "").strip()
                proc = str(w.get("process_name") or "").strip()
                if ft_l and ft_l not in title.lower() and ft_l not in proc.lower():
                    continue
                filtered.append(
                    {
                        "hwnd": int(w.get("hwnd") or 0),
                        "title": title,
                        "process_name": proc,
                        "minimized": bool(w.get("minimized", False)),
                    }
                )
                if len(filtered) >= MAX_LIST_WINDOWS:
                    break
            self._record_event(
                tool="desktop_list_windows",
                status="executed",
                risk_level="low",
                summary=f"已列出 {len(filtered)} 个可见窗口" + (f"（筛选：{ft}）" if ft else ""),
                detail={"count": len(filtered), "filter_text": ft},
            )
            return {"ok": True, "read_only": True, "count": len(filtered), "windows": filtered}

        return self._run_guarded("desktop_list_windows", "low", _exec)

    def _get_executor_app_index(self) -> Optional[AppIndex]:
        idx = getattr(self._executor, "app_index", None) or getattr(self._executor, "_app_index", None)
        return idx if isinstance(idx, AppIndex) else None

    def warm_app_index_async(self) -> bool:
        """Non-blocking background warmup of Start Menu / AppIndex cache (no-op for isolated executors)."""
        idx = self._get_executor_app_index()
        if idx is None:
            return False
        if idx._provider is None and not isinstance(self._executor, Win32DesktopExecutor):
            return False
        return idx.warm_async()

    def resolve_generic_browser(self) -> Optional[Dict[str, Any]]:
        """Resolve generic '浏览器'/'browser' to the active, running, default, or installed browser."""
        wins = self._safe_list_windows()
        fg = None
        try:
            fg = self.get_foreground_business_window()
        except Exception:
            fg = None
        app_entries: List[Dict[str, Any]] = []
        idx = self._get_executor_app_index()
        if idx is not None:
            try:
                app_entries = idx.peek_cached_entries()
            except Exception:
                app_entries = []
        db_provider = self._default_browser_provider
        if db_provider is None:
            exec_prov = getattr(self._executor, "_default_browser_provider", None)
            if callable(exec_prov):
                db_provider = exec_prov
            elif (
                isinstance(self._executor, Win32DesktopExecutor)
                and getattr(self._executor, "_window_lister", None) is None
                and (idx is None or idx._provider is None)
            ):
                db_provider = detect_default_browser
        return resolve_generic_browser_target(
            live_windows=wins,
            foreground_window=fg,
            app_entries=app_entries,
            default_browser_provider=db_provider,
        )

    def get_dynamic_discovery_snapshot(
        self,
        *,
        max_apps: int = 24,
        max_windows: int = 10,
    ) -> Dict[str, Any]:
        """Return safe, read-only dynamic snapshot of running business windows, discovered apps & browser."""
        wins_raw = self._safe_list_windows()
        windows: List[Dict[str, Any]] = []
        seen_hwnds: set[int] = set()
        for w in wins_raw:
            if not isinstance(w, dict):
                continue
            if is_protected_shell_window(w) or is_self_parasite_window(w):
                continue
            hwnd = int(w.get("hwnd") or 0)
            if hwnd > 0 and hwnd in seen_hwnds:
                continue
            if hwnd > 0:
                seen_hwnds.add(hwnd)
            title = str(w.get("title") or "").strip()
            proc = str(w.get("process_name") or "").strip()
            if not title and not proc:
                continue
            windows.append(
                {
                    "hwnd": hwnd,
                    "title": title[:64],
                    "process_name": proc[:40],
                    "minimized": bool(w.get("minimized", False)),
                }
            )
            if len(windows) >= max(1, int(max_windows)):
                break

        apps: List[Dict[str, str]] = []
        seen_apps: set[str] = set()
        idx = self._get_executor_app_index()
        if idx is not None:
            try:
                entries = idx.peek_cached_entries()
            except Exception:
                entries = []
            for ent in entries:
                if not isinstance(ent, dict):
                    continue
                name = str(ent.get("name") or "").strip()
                if not name:
                    continue
                key = name.lower()
                if key in seen_apps:
                    continue
                bad, _ = is_dangerous_app_request(name)
                if bad:
                    continue
                seen_apps.add(key)
                apps.append(
                    {
                        "name": name[:40],
                        "kind": str(ent.get("kind") or ""),
                        "source": str(ent.get("source") or ""),
                    }
                )
                if len(apps) >= max(1, int(max_apps)):
                    break

        browser = self.resolve_generic_browser()
        browser_public = (
            {
                "canonical": str(browser.get("canonical") or ""),
                "display_name": str(browser.get("display_name") or ""),
                "process_name": str(browser.get("process_name") or ""),
                "source": str(browser.get("source") or ""),
            }
            if isinstance(browser, dict)
            else None
        )
        return {
            "windows": windows,
            "apps": apps,
            "resolved_browser": browser_public,
        }

    def build_live_discovery_context(
        self,
        *,
        max_apps: int = 20,
        max_windows: int = 8,
        max_bytes: int = 960,
    ) -> str:
        """Build a compact, D4-budget-bounded dynamic app & active window section for Gemini Live."""
        snap = self.get_dynamic_discovery_snapshot(max_apps=max_apps, max_windows=max_windows)
        windows = snap.get("windows") or []
        apps = snap.get("apps") or []
        browser = snap.get("resolved_browser")
        if not windows and not apps and not browser:
            return ""

        budget = max(240, int(max_bytes))
        header = "【动态桌面环境摘要（按需用于准确派发 open_app/close_recent/complexity）】"
        lines: List[str] = [header]

        def _encoded_len(parts: Sequence[str]) -> int:
            return len("\n".join(parts).encode("utf-8"))

        if isinstance(browser, dict) and browser.get("display_name"):
            b_line = f"- 当前/默认浏览器（泛称「浏览器」优先解析）: {browser['display_name']}"
            if _encoded_len([*lines, b_line]) <= budget:
                lines.append(b_line)

        if windows:
            w_items: List[str] = []
            for w in windows:
                proc_stem = str(w.get("process_name") or "").removesuffix(".exe")
                ttl = str(w.get("title") or "").strip()[:28]
                item = f"{ttl}({proc_stem})" if (ttl and proc_stem and proc_stem.lower() not in ttl.lower()) else (ttl or proc_stem)
                if not item:
                    continue
                cand_line = "- 当前可见窗口: " + " | ".join([*w_items, item])
                if _encoded_len([*lines, cand_line]) > budget:
                    break
                w_items.append(item)
            if w_items:
                lines.append("- 当前可见窗口: " + " | ".join(w_items))

        if apps:
            a_items: List[str] = []
            for a in apps:
                name = str(a.get("name") or "").strip()[:24]
                if not name:
                    continue
                cand_line = "- 本机已发现应用: " + "、".join([*a_items, name])
                if _encoded_len([*lines, cand_line]) > budget:
                    break
                a_items.append(name)
            if a_items:
                lines.append("- 本机已发现应用: " + "、".join(a_items))

        if len(lines) <= 1:
            return ""
        out = "\n".join(lines)
        while len(out.encode("utf-8")) > budget and len(lines) > 1:
            lines.pop()
            out = "\n".join(lines)
        return out if len(lines) > 1 else ""

    def desktop_focus_window(
        self,
        query: str,
        *,
        hwnd: Optional[int] = None,
        window_index: Optional[int] = None,
        selection_token: str = "",
    ) -> Dict[str, Any]:
        raw_q = str(query or "").strip()
        parsed = clean_app_or_window_query(raw_q)
        q = parsed["cleaned"] or raw_q

        def _exec(is_aborted: Callable[[], bool]) -> Dict[str, Any]:
            if not q and hwnd is None and not selection_token:
                return {"ok": False, "error_code": "empty_query", "error": "窗口名称不能为空。"}
            all_wins = self._executor.list_windows("") or []
            ana = parse_anaphoric_window_reference(raw_q)
            if not ana["is_anaphoric"] and q != raw_q:
                ana = parse_anaphoric_window_reference(q)
            matches = (
                find_matching_windows(all_wins, q, skip_shell=True, session_ledger=self.session_ledger)
                if (q and not ana["is_anaphoric"])
                else []
            )

            matched: Optional[Dict[str, Any]] = None
            if selection_token or hwnd is not None or window_index is not None:
                matched, sel_err = self._resolve_disambiguated_candidate(
                    all_wins=all_wins,
                    selection_token=selection_token,
                    hwnd=hwnd,
                    window_index=window_index,
                    matches=matches,
                )
                if sel_err is not None:
                    return sel_err
            elif ana["is_anaphoric"]:
                non_shell = [
                    w for w in all_wins
                    if isinstance(w, dict)
                    and not is_protected_shell_window(w)
                    and not is_self_parasite_window(w, self_pid=self._self_pid)
                ]
                recent_wins = self.session_ledger.get_recent_windows(
                    live_windows=non_shell,
                    opened_only=bool(ana["prefer_opened"]),
                    limit=6,
                )
                if not recent_wins and ana["prefer_opened"]:
                    recent_wins = self.session_ledger.get_recent_windows(
                        live_windows=non_shell,
                        opened_only=False,
                        limit=6,
                    )
                if recent_wins:
                    fg = self.get_foreground_business_window()
                    fg_hwnd = int((fg or {}).get("hwnd") or 0)
                    if fg_hwnd and int(recent_wins[0].get("hwnd") or 0) == fg_hwnd and len(recent_wins) >= 2:
                        matched = dict(recent_wins[1])
                    else:
                        matched = dict(recent_wins[0])
            else:
                if matches:
                    if should_disambiguate_windows(matches, q):
                        return self._issue_window_disambiguation(
                            tool_name="desktop_focus_window",
                            query=q,
                            matches=matches,
                        )
                    matched = dict(matches[0])

            if matched is None:
                shell_match = find_best_matching_window(all_wins, q, skip_shell=False) if q else None
                if shell_match is not None and is_protected_shell_window(shell_match):
                    self._record_event(
                        tool="desktop_focus_window",
                        status="blocked",
                        risk_level="low",
                        summary=f"已保护系统桌面/任务栏窗口，拒绝切窗：{q}",
                        detail={"error_code": "protected_window"},
                    )
                    return {
                        "ok": False,
                        "blocked": True,
                        "error_code": "protected_window",
                        "error": "受保护的桌面或任务栏系统窗口不允许切窗接管。",
                    }
                self._record_event(
                    tool="desktop_focus_window",
                    status="error",
                    risk_level="low",
                    summary=f"未找到匹配窗口：{q}",
                    detail={"error_code": "window_not_found"},
                )
                return {"ok": False, "error_code": "window_not_found", "error": f"未找到标题或进程匹配「{q}」的可见窗口。"}

            if is_protected_shell_window(matched):
                self._record_event(
                    tool="desktop_focus_window",
                    status="blocked",
                    risk_level="low",
                    summary=f"已保护系统桌面/任务栏窗口，拒绝切窗：{matched.get('title') or q}",
                    detail={"error_code": "protected_window"},
                )
                return {
                    "ok": False,
                    "blocked": True,
                    "error_code": "protected_window",
                    "error": "受保护的桌面或任务栏系统窗口不允许切窗接管。",
                }

            res = self._send_once(self._executor.focus_window, int(matched["hwnd"]), matched,
                                  target_hwnd=int(matched["hwnd"]), is_aborted=is_aborted,
                                  check_focus=False, check_pointer=False)
            if res.get("ok"):
                self.session_ledger.record_window_touch(
                    int(matched.get("hwnd") or 0),
                    process_name=str(matched.get("process_name") or ""),
                    title=str(matched.get("title") or ""),
                    keyword=q if not ana["is_anaphoric"] else "",
                    opened_by_agent=False,
                    action="focus_window",
                )
                self._record_event(
                    tool="desktop_focus_window",
                    status="executed",
                    risk_level="low",
                    summary=f"已切换窗口：{matched.get('title', q)}",
                    detail={"hwnd": matched.get("hwnd"), "title": matched.get("title"), "process_name": matched.get("process_name")},
                )
            elif res.get("paused_by_user"):
                self._record_event(
                    tool="desktop_focus_window",
                    status="paused_by_user",
                    risk_level="low",
                    summary=f"检测到人工接管，已暂停切换窗口：{q}",
                )
            elif res.get("aborted"):
                self._record_event(
                    tool="desktop_focus_window",
                    status="emergency_stopped",
                    risk_level="low",
                    summary=f"切换窗口已急停中止：{q}",
                )
            else:
                self._record_event(
                    tool="desktop_focus_window",
                    status="error",
                    risk_level="low",
                    summary=f"切换窗口失败：{q}",
                    detail={"error": res.get("error", "")},
                )
            return res

        return self._run_guarded("desktop_focus_window", "low", _exec)

    def desktop_window_action(
        self,
        action: str,
        query: str = "",
        *,
        scale: Optional[float] = None,
        width_pct: Optional[float] = None,
        height_pct: Optional[float] = None,
        hwnd: Optional[int] = None,
        window_index: Optional[int] = None,
        selection_token: str = "",
    ) -> Dict[str, Any]:
        raw_action = str(action or "").strip()
        raw_q = str(query or "").strip()
        parsed_q = clean_app_or_window_query(raw_q)
        q = parsed_q["cleaned"] if raw_q else ""
        if q in ("框", "窗", "窗口", "界面", "页面", "当前", "这个", "那个", "它"):
            q = ""

        def _exec(is_aborted: Callable[[], bool]) -> Dict[str, Any]:
            if is_aborted():
                return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "动作已被急停中止。"}

            canon_action = normalize_window_action(raw_action)
            if canon_action is None:
                supported = ", ".join(WINDOW_ACTIONS)
                self._record_event(
                    tool="desktop_window_action",
                    status="error",
                    risk_level="low",
                    summary=f"无效窗口动作：{raw_action}",
                    detail={"error_code": "invalid_window_action"},
                )
                return {
                    "ok": False,
                    "error_code": "invalid_window_action",
                    "error": f"不支持的窗口动作「{raw_action}」，可选：{supported}",
                }

            action_label = _WINDOW_ACTION_LABELS.get(canon_action, canon_action)

            if canon_action == "show_desktop":
                all_wins = self._executor.list_windows("") or []
                minimized_wins: List[Dict[str, Any]] = []
                skipped_protected = 0
                already_minimized = 0
                for w in all_wins:
                    if not isinstance(w, dict):
                        continue
                    prot, _ = is_protected_window_action_target(w, self_pid=self._self_pid)
                    if prot or is_tool_or_widget_window(w):
                        skipped_protected += 1
                        continue
                    if w.get("minimized"):
                        already_minimized += 1
                        continue
                    if is_aborted():
                        self._record_event(
                            tool="desktop_window_action",
                            status="emergency_stopped",
                            risk_level="low",
                            summary="显示桌面动作已急停中止",
                        )
                        return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "动作已被急停中止。"}
                    r_min = self._send_once(self._executor.window_action, "minimize", int(w.get("hwnd") or 0), w, is_aborted=is_aborted)
                    if r_min.get("aborted"):
                        self._record_event(
                            tool="desktop_window_action",
                            status="emergency_stopped",
                            risk_level="low",
                            summary="显示桌面动作已急停中止",
                        )
                        return r_min
                    if not r_min.get("ok"):
                        return r_min
                    if self.current_task and self.current_task.focus == w.get("hwnd"):
                        self.current_task.focus = self.current_task.live_focus()
                    minimized_wins.append(
                        {
                            "hwnd": int(w.get("hwnd") or 0),
                            "title": str(w.get("title") or ""),
                            "process_name": str(w.get("process_name") or ""),
                            "method": r_min.get("method", "SW_MINIMIZE"),
                            "fallback_used": bool(r_min.get("fallback_used", False)),
                        }
                    )
                self._record_event(
                    tool="desktop_window_action",
                    status="executed",
                    risk_level="low",
                    summary=f"已显示桌面：最小化 {len(minimized_wins)} 个业务窗口（已保留 parasite）",
                    detail={
                        "action": "show_desktop",
                        "minimized_count": len(minimized_wins),
                        "already_minimized_count": already_minimized,
                        "skipped_protected_count": skipped_protected,
                    },
                )
                return {
                    "ok": True,
                    "action": "show_desktop",
                    "action_label": action_label,
                    "minimized_count": len(minimized_wins),
                    "already_minimized_count": already_minimized,
                    "skipped_protected_count": skipped_protected,
                    "parasite_preserved": True,
                    "windows": minimized_wins,
                }

            all_wins = self._executor.list_windows("") or []
            auto_selected = False
            matched: Optional[Dict[str, Any]] = None

            if selection_token or hwnd is not None or window_index is not None:
                eligible = [
                    w for w in all_wins
                    if isinstance(w, dict) and not is_protected_window_action_target(w, self_pid=self._self_pid)[0]
                ]
                matches = find_matching_windows(eligible, q, skip_shell=False) if q else eligible
                matched, sel_err = self._resolve_disambiguated_candidate(
                    all_wins=all_wins,
                    selection_token=selection_token,
                    hwnd=hwnd,
                    window_index=window_index,
                    matches=matches,
                )
                if sel_err is not None:
                    return sel_err
            elif q:
                q_l = q.lower()
                if q_l in (
                    "parasite",
                    "orca voice companion",
                    "progman",
                    "workerw",
                    "shell_traywnd",
                    "shell_secondarytraywnd",
                    "program manager",
                    "任务栏",
                    "桌面",
                    "desktop",
                ):
                    self._record_event(
                        tool="desktop_window_action",
                        status="blocked",
                        risk_level="low",
                        summary=f"已保护自身/系统壳窗口，拒绝{action_label}：{q}",
                        detail={"action": canon_action, "error_code": "protected_window"},
                    )
                    return {
                        "ok": False,
                        "blocked": True,
                        "error_code": "protected_window",
                        "error": f"禁止对 parasite 自身或系统桌面壳执行{action_label}：{q}",
                    }

                eligible = [
                    w for w in all_wins
                    if isinstance(w, dict) and not is_protected_window_action_target(w, self_pid=self._self_pid)[0]
                ]
                matches = find_matching_windows(eligible, q, skip_shell=False)
                if matches:
                    if should_disambiguate_windows(matches, q):
                        return self._issue_window_disambiguation(
                            tool_name="desktop_window_action",
                            query=q,
                            matches=matches,
                            action_args={
                                "action": canon_action,
                                "scale": scale,
                                "width_pct": width_pct,
                                "height_pct": height_pct,
                            },
                        )
                    matched = dict(matches[0])
                if matched is None:
                    any_match = find_best_matching_window(all_wins, q, skip_shell=False)
                    if any_match is not None:
                        prot, prot_reason = is_protected_window_action_target(any_match, self_pid=self._self_pid)
                        if prot:
                            self._record_event(
                                tool="desktop_window_action",
                                status="blocked",
                                risk_level="low",
                                summary=f"自保护拦截窗口操控（{action_label}）：{any_match.get('title') or q}",
                                detail={"action": canon_action, "error_code": "protected_window", "reason": prot_reason},
                            )
                            return {
                                "ok": False,
                                "blocked": True,
                                "error_code": "protected_window",
                                "error": prot_reason,
                            }
                    self._record_event(
                        tool="desktop_window_action",
                        status="error",
                        risk_level="low",
                        summary=f"未找到待{action_label}的窗口：{q}",
                        detail={"action": canon_action, "error_code": "window_not_found"},
                    )
                    return {
                        "ok": False,
                        "error_code": "window_not_found",
                        "error": f"未找到标题或进程匹配「{q}」的可见窗口。",
                    }
            else:
                auto_selected = True
                candidates = [
                    w for w in all_wins
                    if isinstance(w, dict)
                    and not is_protected_window_action_target(w, self_pid=self._self_pid)[0]
                    and not is_tool_or_widget_window(w)
                ]
                if not candidates:
                    self._record_event(
                        tool="desktop_window_action",
                        status="error",
                        risk_level="low",
                        summary=f"未找到可{action_label}的可见业务窗口",
                        detail={"action": canon_action, "error_code": "window_not_found"},
                    )
                    return {
                        "ok": False,
                        "error_code": "window_not_found",
                        "error": "当前没有可操作的非 parasite 可见业务窗口。",
                    }
                if canon_action == "restore":
                    matched = next((w for w in candidates if w.get("maximized") or w.get("minimized")), candidates[0])
                else:
                    matched = next((w for w in candidates if not w.get("minimized")), candidates[0])

            prot, prot_reason = is_protected_window_action_target(matched, self_pid=self._self_pid)
            if prot:
                self._record_event(
                    tool="desktop_window_action",
                    status="blocked",
                    risk_level="low",
                    summary=f"自保护拦截窗口操控（{action_label}）：{matched.get('title') or q}",
                    detail={"action": canon_action, "error_code": "protected_window", "reason": prot_reason},
                )
                return {
                    "ok": False,
                    "blocked": True,
                    "error_code": "protected_window",
                    "error": prot_reason,
                }

            options = None
            if (canon_action == "center" and auto_selected and self.current_task is not None
                    and self.current_task.center_origin and isinstance(self._executor, Win32DesktopExecutor)):
                options = dict(center_task=self.current_task)
            if canon_action in ("shrink", "enlarge", "resize"):
                options = dict(scale=scale, width_pct=width_pct, height_pct=height_pct)
            res = self._send_once(self._executor.window_action, canon_action, int(matched["hwnd"]), matched,
                                  is_aborted=is_aborted, optional=options)
            if res.get("ok"):
                win_title = str(matched.get("title") or q)
                self.session_ledger.record_window_touch(
                    int(matched.get("hwnd") or 0),
                    process_name=str(matched.get("process_name") or ""),
                    title=win_title,
                    keyword=q,
                    opened_by_agent=False,
                    action=f"window_action:{canon_action}",
                )
                out = {
                    **res,
                    "action": canon_action,
                    "action_label": action_label,
                    "auto_selected_by_z_order": auto_selected,
                }
                if canon_action in ("shrink", "enlarge", "resize") and res.get("resized") is False:
                    sum_txt = str(
                        res.get("message")
                        or f"窗口「{win_title}」尺寸未变化（固定大小或已达最小/最大尺寸下限）"
                    )
                else:
                    sum_txt = f"已{action_label}窗口：{win_title}"
                self._record_event(
                    tool="desktop_window_action",
                    status="executed",
                    risk_level="low",
                    summary=sum_txt,
                    detail={
                        "action": canon_action,
                        "hwnd": matched.get("hwnd"),
                        "title": win_title,
                        "process_name": matched.get("process_name"),
                        "auto_selected_by_z_order": auto_selected,
                        "method": res.get("method", ""),
                        "fallback_used": bool(res.get("fallback_used", False)),
                        **({"resized": res.get("resized"), "reason": res.get("reason", "")} if "resized" in res else {}),
                    },
                )
                return out
            if res.get("aborted"):
                self._record_event(
                    tool="desktop_window_action",
                    status="emergency_stopped",
                    risk_level="low",
                    summary=f"{action_label}窗口已急停中止：{matched.get('title') or q}",
                )
                return res
            self._record_event(
                tool="desktop_window_action",
                status="error",
                risk_level="low",
                summary=f"{action_label}窗口失败：{matched.get('title') or q}",
                detail={"action": canon_action, "error": res.get("error", "")},
            )
            return res

        return self._run_guarded("desktop_window_action", "low", _exec)

    def desktop_web_search(self, query: str, engine: str = "google") -> Dict[str, Any]:
        q = str(query or "").strip()
        eng = str(engine or "google").strip()

        def _exec(is_aborted: Callable[[], bool]) -> Dict[str, Any]:
            try:
                canon_eng, eng_label, url = build_search_url(q, eng)
            except ValueError as exc:
                self._record_event(
                    tool="desktop_web_search",
                    status="error",
                    risk_level="low",
                    summary=f"搜索参数无效：{exc}",
                )
                return {"ok": False, "error_code": "invalid_search_params", "error": str(exc)}

            pre_hwnds = [int(w.get("hwnd") or 0) for w in self._safe_list_windows()]
            res = self._send_once(self._executor.open_url, url, is_aborted=is_aborted,
                                  check_focus=False, check_pointer=False)
            if res.get("ok"):
                rec_hwnds = self._record_post_open_window(
                    pre_hwnds,
                    keyword=q,
                    action="web_search",
                    res=res,
                    prefer_browser=True,
                )
                self._record_event(
                    tool="desktop_web_search",
                    status="executed",
                    risk_level="low",
                    summary=f"已在 {eng_label} 搜索：{q[:40]}",
                    detail={"engine": canon_eng, "query": q[:120], "url": url},
                )
                return {
                    "ok": True,
                    "engine": canon_eng,
                    "engine_label": eng_label,
                    "query": q,
                    "url": url,
                    **({"hwnd": rec_hwnds[0]} if rec_hwnds else {}),
                }
            if res.get("aborted"):
                self._record_event(
                    tool="desktop_web_search",
                    status="emergency_stopped",
                    risk_level="low",
                    summary=f"网页搜索已急停中止：{q[:40]}",
                )
                return res
            self._record_event(
                tool="desktop_web_search",
                status="error",
                risk_level="low",
                summary=f"打开网页搜索失败：{res.get('error', '')}",
            )
            return res

        return self._run_guarded("desktop_web_search", "low", _exec)

    def desktop_open_url(self, url: str) -> Dict[str, Any]:
        """Safely open an http:// or https:// URL in the default browser."""
        raw = str(url or "").strip()

        def _exec(is_aborted: Callable[[], bool]) -> Dict[str, Any]:
            if not raw or len(raw) > 2048 or any(ord(c) < 32 for c in raw):
                return {"ok": False, "error_code": "invalid_url", "error": "URL 为空或包含非法控制字符。"}
            low = raw.lower()
            if not (low.startswith("http://") or low.startswith("https://")):
                return {
                    "ok": False,
                    "blocked": True,
                    "error_code": "invalid_url_scheme",
                    "error": "仅允许打开 http:// 或 https:// 网页地址。",
                }
            pre_hwnds = [int(w.get("hwnd") or 0) for w in self._safe_list_windows()]
            res = self._send_once(self._executor.open_url, raw, is_aborted=is_aborted,
                                  check_focus=False, check_pointer=False)
            if res.get("ok"):
                rec_hwnds = self._record_post_open_window(
                    pre_hwnds,
                    keyword=raw[:80],
                    action="open_url",
                    res=res,
                    prefer_browser=True,
                )
                self._record_event(
                    tool="desktop_open_url",
                    status="executed",
                    risk_level="low",
                    summary=f"已在默认浏览器打开网页：{raw[:60]}",
                    detail={"url": raw[:200]},
                )
                return {"ok": True, "url": raw, **({"hwnd": rec_hwnds[0]} if rec_hwnds else {})}
            if res.get("paused_by_user"):
                self._record_event(
                    tool="desktop_open_url",
                    status="paused_by_user",
                    risk_level="low",
                    summary=f"检测到人工接管，已暂停打开网页：{raw[:40]}",
                )
                return res
            if res.get("aborted"):
                self._record_event(
                    tool="desktop_open_url",
                    status="emergency_stopped",
                    risk_level="low",
                    summary=f"打开网页已急停中止：{raw[:40]}",
                )
                return res
            self._record_event(
                tool="desktop_open_url",
                status="error",
                risk_level="low",
                summary=f"打开网页失败：{res.get('error', '')}",
            )
            return res

        return self._run_guarded("desktop_open_url", "low", _exec)

    def get_foreground_business_window(self) -> Optional[Dict[str, Any]]:
        """Inspect the LIVE foreground business window (never stale capture meta, skipping self/tool widgets)."""
        fg_fn = getattr(self._executor, "get_foreground_window", None)
        if callable(fg_fn):
            try:
                fg = fg_fn(self_pid=self._self_pid)
            except TypeError:
                try:
                    fg = fg_fn()
                except Exception:
                    fg = None
            except Exception:
                fg = None
            if (
                isinstance(fg, dict)
                and not is_self_parasite_window(fg, self_pid=self._self_pid)
                and not is_protected_shell_window(fg)
                and not is_tool_or_widget_window(fg)
            ):
                return dict(fg)
        top_fn = getattr(self._executor, "get_top_business_window", None)
        if callable(top_fn):
            try:
                tw = top_fn(self_pid=self._self_pid)
            except TypeError:
                try:
                    tw = top_fn()
                except Exception:
                    tw = None
            except Exception:
                tw = None
            if (
                isinstance(tw, dict)
                and not is_self_parasite_window(tw, self_pid=self._self_pid)
                and not is_protected_shell_window(tw)
                and not is_tool_or_widget_window(tw)
            ):
                return dict(tw)
        try:
            wins = self._executor.list_windows("") or []
        except Exception:
            wins = []
        picked = select_target_business_window(wins, self_pid=self._self_pid)
        if isinstance(picked, dict):
            return dict(picked)
        for w in wins:
            if not isinstance(w, dict) or w.get("minimized") is True or w.get("visible") is False:
                continue
            if (
                is_self_parasite_window(w, self_pid=self._self_pid)
                or is_protected_shell_window(w)
                or is_tool_or_widget_window(w)
            ):
                continue
            return dict(w)
        return None

    def _resolve_active_window_for_type_text(self) -> Optional[Dict[str, Any]]:
        """Best-effort inspection of the current foreground business window for smart press_enter classification."""
        fg_fn = getattr(self._executor, "get_foreground_window", None)
        if callable(fg_fn):
            try:
                fg = fg_fn(self_pid=self._self_pid)
            except TypeError:
                try:
                    fg = fg_fn()
                except Exception:
                    fg = None
            except Exception:
                fg = None
            if isinstance(fg, dict) and not is_self_parasite_window(fg, self_pid=self._self_pid):
                return fg
        meta = self._resolve_fresh_capture_meta()
        if isinstance(meta, dict) and (meta.get("window_title") or meta.get("process_name")):
            return {
                "hwnd": int(meta.get("hwnd") or 0),
                "title": str(meta.get("window_title") or ""),
                "process_name": str(meta.get("process_name") or ""),
            }
        top_fn = getattr(self._executor, "get_top_business_window", None)
        if callable(top_fn):
            try:
                tw = top_fn(self_pid=self._self_pid)
            except TypeError:
                try:
                    tw = top_fn()
                except Exception:
                    tw = None
            except Exception:
                tw = None
            if isinstance(tw, dict) and not is_self_parasite_window(tw, self_pid=self._self_pid):
                return tw
        try:
            wins = self._executor.list_windows("") or []
        except Exception:
            wins = []
        for w in wins:
            if not isinstance(w, dict) or w.get("minimized") is True or w.get("visible") is False:
                continue
            if is_self_parasite_window(w, self_pid=self._self_pid) or is_protected_shell_window(w):
                continue
            return dict(w)
        return None

    def desktop_type_text(
        self,
        text: str,
        target_window: str = "",
        press_enter: bool = False,
        clear_first: bool = False,
        confirmed: bool = False,
        confirmation_token: str = "",
    ) -> Dict[str, Any]:
        raw_text = "" if text is None else str(text)
        target_q = str(target_window or "").strip()
        do_enter = bool(press_enter)
        do_clear = bool(clear_first)

        def _exec(is_aborted: Callable[[], bool]) -> Dict[str, Any]:
            if not raw_text:
                return {"ok": False, "error_code": "empty_text", "error": "输入文本不能为空。"}
            if len(raw_text) > MAX_TYPE_TEXT_CHARS:
                return {
                    "ok": False,
                    "error_code": "text_too_long",
                    "error": f"输入文本超过最大长度限制（{MAX_TYPE_TEXT_CHARS} 字符）。",
                }

            matched_win: Optional[Dict[str, Any]] = None
            if target_q:
                all_wins = self._executor.list_windows("") or []
                matched_win = find_best_matching_window(all_wins, target_q, skip_shell=True)
                if matched_win is None:
                    self._record_event(
                        tool="desktop_type_text",
                        status="error",
                        risk_level="high" if do_enter else "low",
                        summary=f"输入失败，未找到目标窗口：{target_q}",
                    )
                    return {"ok": False, "error_code": "window_not_found", "error": f"未找到目标窗口「{target_q}」。"}

            active_win = matched_win if matched_win is not None else self._resolve_active_window_for_type_text()
            is_sensitive_enter = False
            enter_risk_reason = "no_enter"
            if do_enter:
                is_sensitive_enter, enter_risk_reason = classify_enter_risk(active_win, target_hint=target_q)
            effective_risk = "high" if (do_enter and is_sensitive_enter) else "low"

            if do_enter and is_sensitive_enter:
                tgt_desc = (
                    (matched_win.get("title") if matched_win else "")
                    or (active_win.get("title") if isinstance(active_win, dict) else "")
                    or target_q
                    or "当前活动窗口"
                )
                preview = raw_text[:40] + ("…" if len(raw_text) > 40 else "")
                fp = json.dumps(
                    {
                        "text": raw_text,
                        "target": target_q.lower(),
                        "hwnd": (active_win or {}).get("hwnd"),
                        "press_enter": True,
                        "clear_first": do_clear,
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                )
                gate = self._check_or_issue_confirmation(
                    tool_name="desktop_type_text",
                    fingerprint=fp,
                    summary=f"向「{tgt_desc}」输入并回车发送：「{preview}」",
                    confirmed=bool(confirmed),
                    confirmation_token=str(confirmation_token or ""),
                    meta={
                        "target_window": tgt_desc,
                        "press_enter": True,
                        "clear_first": do_clear,
                        "chars": len(raw_text),
                        "enter_risk_reason": enter_risk_reason,
                    },
                )
                if gate is not None:
                    gate["enter_risk_level"] = "high"
                    gate["enter_risk_reason"] = enter_risk_reason
                    return gate

            self.keyboard_audio_guard.note_synthetic_key_event()
            res = self._send_once(
                self._executor.type_text, raw_text, press_enter=do_enter, target_window=matched_win,
                target_hwnd=int((matched_win or {}).get("hwnd") or 0), is_aborted=is_aborted,
                optional={"clear_first": do_clear},
                **({"input_task": self.current_task} if isinstance(self._executor, Win32DesktopExecutor) else {}),
            )
            self.keyboard_audio_guard.note_synthetic_key_event()
            if res.get("ok") and (res.get("chars", len(raw_text)) != len(raw_text)
                                  or res.get("press_enter", do_enter) != do_enter
                                  or res.get("clear_first", do_clear) != do_clear):
                return _unverified("incomplete_text", attempted=True)
            if res.get("ok"):
                tgt_desc = (
                    (matched_win.get("title", "") if matched_win else "")
                    or (active_win.get("title", "") if isinstance(active_win, dict) else "")
                    or "当前窗口"
                )
                res.setdefault("clear_first", do_clear)
                res["enter_risk_level"] = effective_risk
                res["enter_risk_reason"] = enter_risk_reason
                self._record_event(
                    tool="desktop_type_text",
                    status="executed",
                    risk_level=effective_risk,
                    summary=(
                        f"已向「{tgt_desc}」"
                        + ("清空并" if do_clear else "")
                        + f"输入 {len(raw_text)} 字"
                        + ("并回车" if do_enter else "")
                    ),
                    detail={
                        "target_window": tgt_desc,
                        "chars": len(raw_text),
                        "clear_first": do_clear,
                        "press_enter": do_enter,
                        "enter_risk_level": effective_risk,
                        "enter_risk_reason": enter_risk_reason,
                    },
                )
            elif res.get("aborted"):
                self._record_event(
                    tool="desktop_type_text",
                    status="emergency_stopped",
                    risk_level=effective_risk,
                    summary="输入文本动作已急停中止",
                )
            else:
                self._record_event(
                    tool="desktop_type_text",
                    status="error",
                    risk_level=effective_risk,
                    summary=f"输入文本失败：{res.get('error', '')}",
                )
            return res

        return self._run_guarded("desktop_type_text", "low", _exec)

    def desktop_close_window(
        self,
        query: str,
        confirmed: bool = False,
        confirmation_token: str = "",
        *,
        hwnd: Optional[int] = None,
        window_index: Optional[int] = None,
        selection_token: str = "",
        explicit_user_request: bool = True,
        count: Optional[int] = None,
    ) -> Dict[str, Any]:
        raw_q = str(query or "").strip()
        core_q, is_bare_close_q = _extract_close_target_core(raw_q)
        parsed_q = clean_app_or_window_query(core_q if (core_q and core_q != raw_q) else raw_q)
        q = parsed_q["cleaned"] or core_q or raw_q

        def _exec(is_aborted: Callable[[], bool]) -> Dict[str, Any]:
            ana = parse_anaphoric_window_reference(core_q or raw_q)
            if not ana["is_anaphoric"] and q != raw_q:
                ana = parse_anaphoric_window_reference(q)
            if not ana["is_anaphoric"] and is_bare_close_q:
                ana = {"is_anaphoric": True, "plural": False, "count": 1, "prefer_opened": False}
            req_count = count if (isinstance(count, int) and count > 0) else ana.get("count")
            is_plural_recent = bool(ana["is_anaphoric"] and ana["plural"]) or (isinstance(req_count, int) and req_count >= 2)

            # Never close a top-level browser/app window when the target describes an in-page ad/popup/overlay
            if hwnd is None and not selection_token and is_ad_or_popup_close_target(raw_q):
                self._record_event(
                    tool="desktop_close_window",
                    status="blocked",
                    risk_level="low",
                    summary=f"拦截广告/弹窗目标误走整窗关闭：{raw_q}",
                    detail={"error_code": "ad_popup_not_window", "query": raw_q},
                )
                return {
                    "ok": False,
                    "blocked": True,
                    "error_code": "ad_popup_not_window",
                    "error": (
                        f"「{raw_q}」属于网页广告/弹窗/浮层，严禁调用 close_window 关闭整个浏览器窗口；"
                        "请改用视觉/UIA点击弹窗内的关闭/跳过按钮（×/关闭/跳过/稍后再说）或按 Esc。"
                    ),
                }

            # Never close a top-level browser window when the target describes closing browser tab(s) or web page(s)
            if hwnd is None and not selection_token and (
                is_browser_tab_close_target(raw_q)
                or (is_browser_page_close_target(raw_q) and not _mentions_non_browser_app(raw_q))
            ):
                self._record_event(
                    tool="desktop_close_window",
                    status="blocked",
                    risk_level="low",
                    summary=f"拦截浏览器标签页/页面目标误走整窗关闭：{raw_q}",
                    detail={"error_code": "browser_tab_not_window", "query": raw_q},
                )
                return {
                    "ok": False,
                    "blocked": True,
                    "error_code": "browser_tab_not_window",
                    "browser_tab_first": True,
                    "suggested_action": "close_tab",
                    "error": (
                        f"「{raw_q}」属于浏览器标签页/页面，严禁调用 close_window 关闭整个浏览器窗口；"
                        "请改为通过视觉/UIA鼠标点击目标标签页上的 × 关闭按钮（多标签可单轮连续点击多个 ×），或在明确关闭当前活跃标签页时使用 hotkey('ctrl+w')。"
                    ),
                }

            if not q and hwnd is None and not selection_token and not is_plural_recent and not ana["is_anaphoric"]:
                return {"ok": False, "error_code": "empty_query", "error": "要关闭的窗口名称不能为空。"}

            # Fast pre-check for explicitly protected names or critical system processes even if not listed
            q_l = q.lower()
            q_exe = q_l if q_l.endswith(".exe") else f"{q_l}.exe"
            if (
                q_l in ("parasite", "orca", "explorer", "explorer.exe", "program manager", "任务栏", "桌面", "desktop")
                or q_l in PROTECTED_CLOSE_PROCESSES
                or q_exe in PROTECTED_CLOSE_PROCESSES
            ):
                self._record_event(
                    tool="desktop_close_window",
                    status="blocked",
                    risk_level="high",
                    summary=f"受保护核心窗口禁止关闭：{q}",
                    detail={"error_code": "protected_window"},
                )
                return {
                    "ok": False,
                    "blocked": True,
                    "error_code": "protected_window",
                    "error": f"禁止关闭受保护窗口或系统核心进程：{q}",
                }

            all_wins = self._executor.list_windows("") or []
            non_prot_all = [
                w for w in all_wins
                if isinstance(w, dict) and not is_protected_close_window(w, self_pid=self._self_pid)[0]
            ]

            # Plural session-ledger close (e.g. "关掉刚才那两个" / "把刚打开的那两个关掉") -> ONLY agent-opened/recent windows!
            if is_plural_recent and not selection_token and hwnd is None and window_index is None:
                recent_opened = self.session_ledger.get_recent_windows(
                    live_windows=non_prot_all,
                    opened_only=True,
                    limit=12,
                )
                candidates = recent_opened
                if not candidates:
                    candidates = self.session_ledger.get_recent_windows(
                        live_windows=non_prot_all,
                        opened_only=False,
                        limit=12,
                    )
                if not candidates:
                    self._record_event(
                        tool="desktop_close_window",
                        status="error",
                        risk_level="low",
                        summary=f"本会话没有可关闭的最近自开窗口：{raw_q or q}",
                        detail={"error_code": "window_not_found"},
                    )
                    return {
                        "ok": False,
                        "error_code": "window_not_found",
                        "error": "本会话近期没有找到可关闭的自开窗口（不会误关无关后台应用）。",
                    }
                targets = candidates[:req_count] if (isinstance(req_count, int) and req_count > 0) else candidates
                closed_items: List[Dict[str, Any]] = []
                for target_w in targets:
                    if is_aborted():
                        return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "动作已被急停中止。"}
                    w_hwnd = int(target_w.get("hwnd") or 0)
                    w_title = str(target_w.get("title") or target_w.get("process_name") or f"hwnd={w_hwnd}")
                    needs_confirm, risk_reason = classify_close_window_risk(
                        target_w,
                        explicit_user_request=explicit_user_request,
                        agent_opened=self.session_ledger.is_agent_opened(w_hwnd),
                        target_explicitly_mentioned=True,
                    )
                    if needs_confirm:
                        fp = json.dumps({"hwnd": w_hwnd, "title": w_title.lower()}, ensure_ascii=False, sort_keys=True)
                        gate = self._check_or_issue_confirmation(
                            tool_name="desktop_close_window",
                            fingerprint=fp,
                            summary=f"关闭可能含未保存内容的窗口「{w_title}」（{risk_reason}）",
                            confirmed=bool(confirmed),
                            confirmation_token=str(confirmation_token or ""),
                            meta={"hwnd": w_hwnd, "title": w_title, "process_name": target_w.get("process_name", ""), "risk_reason": risk_reason},
                        )
                        if gate is not None:
                            return {**gate, "closed_windows": closed_items, "closed_count": len(closed_items)}
                    r_one = self._send_once(self._executor.close_window_graceful, w_hwnd, target_w, is_aborted=is_aborted)
                    if not r_one.get("ok"):
                        return {**r_one, "closed_windows": closed_items, "closed_count": len(closed_items)}
                    self.session_ledger.record_window_closed(w_hwnd)
                    closed_items.append(
                        {
                            "hwnd": w_hwnd,
                            "title": w_title,
                            "process_name": str(target_w.get("process_name") or ""),
                        }
                    )
                titles_str = "、".join(c["title"] for c in closed_items)
                msg = f"已关闭本会话打开的 {len(closed_items)} 个窗口：{titles_str}"
                self._record_event(
                    tool="desktop_close_window",
                    status="executed",
                    risk_level="low",
                    summary=msg,
                    detail={"closed_windows": closed_items, "closed_count": len(closed_items)},
                )
                return {
                    "ok": True,
                    "closed_windows": closed_items,
                    "closed_count": len(closed_items),
                    "message": msg,
                }

            if q and not ana["is_anaphoric"]:
                if is_generic_browser_query(q):
                    browser_wins = [w for w in non_prot_all if is_known_browser_window(w)]
                    fg_bw = self.get_foreground_business_window()
                    fg_bw_hwnd = int((fg_bw or {}).get("hwnd") or 0) if isinstance(fg_bw, dict) else 0
                    browser_wins.sort(
                        key=lambda w: (
                            1 if int(w.get("hwnd") or 0) == fg_bw_hwnd else 0,
                            1 if self.session_ledger.is_agent_opened(int(w.get("hwnd") or 0)) else 0,
                        ),
                        reverse=True,
                    )
                    matches = browser_wins
                else:
                    matches = find_matching_windows(all_wins, q, skip_shell=False, session_ledger=self.session_ledger)
            else:
                matches = []
            matched: Optional[Dict[str, Any]] = None
            if selection_token or hwnd is not None or window_index is not None:
                matched, sel_err = self._resolve_disambiguated_candidate(
                    all_wins=all_wins,
                    selection_token=selection_token,
                    hwnd=hwnd,
                    window_index=window_index,
                    matches=matches,
                )
                if sel_err is not None:
                    return sel_err
            elif ana["is_anaphoric"]:
                recent_wins = self.session_ledger.get_recent_windows(
                    live_windows=non_prot_all,
                    opened_only=bool(ana["prefer_opened"]),
                    limit=6,
                )
                if not recent_wins and ana["prefer_opened"]:
                    recent_wins = self.session_ledger.get_recent_windows(
                        live_windows=non_prot_all,
                        opened_only=False,
                        limit=6,
                    )
                if recent_wins:
                    matched = dict(recent_wins[0])
                else:
                    fg = self.get_foreground_business_window()
                    if isinstance(fg, dict) and not is_protected_close_window(fg, self_pid=self._self_pid)[0]:
                        matched = dict(fg)
            elif matches:
                # Filter out protected windows before deciding whether disambiguation is needed
                non_prot = [m for m in matches if not is_protected_close_window(m, self_pid=self._self_pid)[0]]
                if len(non_prot) >= 2 and should_disambiguate_windows(non_prot, q):
                    return self._issue_window_disambiguation(
                        tool_name="desktop_close_window",
                        query=q,
                        matches=non_prot,
                        action_args={"confirmed": bool(confirmed), "confirmation_token": str(confirmation_token or "")},
                    )
                matched = dict(non_prot[0] if non_prot else matches[0])

            if matched is None:
                self._record_event(
                    tool="desktop_close_window",
                    status="error",
                    risk_level="low",
                    summary=f"未找到待关闭窗口：{raw_q or q}",
                    detail={"error_code": "window_not_found"},
                )
                return {"ok": False, "error_code": "window_not_found", "error": f"未找到匹配「{raw_q or q}」的可见窗口。"}

            # Browser tab-first guard: never close an entire browser window on generic/anaphoric/page close requests
            if (
                hwnd is None
                and not selection_token
                and should_prefer_browser_tab_close(raw_q, target_window=matched)
            ):
                b_title = str(matched.get("title") or matched.get("process_name") or "")
                b_hwnd = int(matched.get("hwnd") or 0)
                self._record_event(
                    tool="desktop_close_window",
                    status="blocked",
                    risk_level="low",
                    summary=f"拦截浏览器泛指关窗，优先关闭标签页：{raw_q or q} -> {b_title}",
                    detail={"error_code": "browser_tab_not_window", "query": raw_q, "hwnd": b_hwnd},
                )
                return {
                    "ok": False,
                    "blocked": True,
                    "error_code": "browser_tab_not_window",
                    "browser_tab_first": True,
                    "suggested_action": "close_tab",
                    "hwnd": b_hwnd,
                    "title": b_title,
                    "process_name": str(matched.get("process_name") or ""),
                    "error": (
                        f"当前目标为浏览器窗口「{b_title}」，对浏览器的泛指关闭（「关掉它/关掉刚才那个/关闭页面/关了」）"
                        "默认优先关闭标签页，严禁直接调用 close_window 关闭整个浏览器窗口；"
                        "请改为通过视觉/UIA鼠标点击目标标签页上的 × 关闭按钮，或在明确关闭当前活跃标签页时使用 hotkey('ctrl+w')。"
                        "仅当用户明确说「关掉整个谷歌浏览器」「退出浏览器」等整窗指令时才允许关闭整个浏览器。"
                    ),
                }

            protected, prot_reason = is_protected_close_window(matched, self_pid=self._self_pid)
            if protected:
                self._record_event(
                    tool="desktop_close_window",
                    status="blocked",
                    risk_level="high",
                    summary=f"自保护拦截关窗：{matched.get('title') or matched.get('process_name')}",
                    detail={"error_code": "protected_window", "reason": prot_reason},
                )
                return {
                    "ok": False,
                    "blocked": True,
                    "error_code": "protected_window",
                    "error": prot_reason,
                }

            win_title = str(matched.get("title") or q)
            win_hwnd = int(matched.get("hwnd") or 0)
            agent_opened = self.session_ledger.is_agent_opened(win_hwnd)
            target_explicitly_mentioned = bool(
                (q and not ana["is_anaphoric"]) or hwnd is not None or bool(selection_token)
            )
            needs_confirm, risk_reason = classify_close_window_risk(
                matched,
                explicit_user_request=explicit_user_request,
                agent_opened=agent_opened,
                target_explicitly_mentioned=target_explicitly_mentioned,
            )
            eff_risk_level = "high" if needs_confirm else "low"
            if needs_confirm:
                fp = json.dumps({"hwnd": win_hwnd, "title": win_title.lower()}, ensure_ascii=False, sort_keys=True)
                sum_prefix = "关闭可能含未保存编辑的窗口" if risk_reason == "unsaved_edits" else "关闭编辑类窗口"
                gate = self._check_or_issue_confirmation(
                    tool_name="desktop_close_window",
                    fingerprint=fp,
                    summary=f"{sum_prefix}「{win_title}」",
                    confirmed=bool(confirmed),
                    confirmation_token=str(confirmation_token or ""),
                    meta={
                        "hwnd": win_hwnd,
                        "title": win_title,
                        "process_name": matched.get("process_name", ""),
                        "risk_reason": risk_reason,
                    },
                )
                if gate is not None:
                    return gate

            res = self._send_once(self._executor.close_window_graceful, win_hwnd, matched, is_aborted=is_aborted)
            if res.get("ok"):
                self.session_ledger.record_window_closed(win_hwnd)
                self._record_event(
                    tool="desktop_close_window",
                    status="executed",
                    risk_level=eff_risk_level,
                    summary=f"已优雅关闭窗口（WM_CLOSE）：{win_title}",
                    detail={
                        "hwnd": win_hwnd,
                        "title": win_title,
                        "method": res.get("method", "WM_CLOSE"),
                        "close_risk_reason": risk_reason,
                        "zero_confirm": not needs_confirm,
                    },
                )
                return {**res, "hwnd": win_hwnd, "title": win_title, "zero_confirm": not needs_confirm}
            elif res.get("aborted"):
                self._record_event(
                    tool="desktop_close_window",
                    status="emergency_stopped",
                    risk_level=eff_risk_level,
                    summary=f"关闭窗口已急停中止：{win_title}",
                )
            else:
                self._record_event(
                    tool="desktop_close_window",
                    status="error",
                    risk_level=eff_risk_level,
                    summary=f"关闭窗口失败：{win_title}",
                    detail={"error": res.get("error", "")},
                )
            return res

        return self._run_guarded("desktop_close_window", "low", _exec)

    def _detect_uipi_elevated_window(self, win: Optional[Dict[str, Any]]) -> bool:
        """Best-effort UIPI (elevated/admin) window check; strictly offline-safe on mock executors."""
        if not isinstance(win, dict):
            return False
        if win.get("elevated") is True or win.get("is_elevated") is True or win.get("uipi_elevated") is True:
            return True
        if os.name != "nt" or _user32 is None or not isinstance(self._executor, Win32DesktopExecutor):
            return False
        pid = int(win.get("pid") or 0)
        if pid <= 0 or pid == self._self_pid:
            return False
        try:
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            handle = k32.OpenProcess(0x1000, False, wintypes.DWORD(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
            if not handle:
                return ctypes.get_last_error() == 5  # ERROR_ACCESS_DENIED -> elevated/protected process
            k32.CloseHandle(handle)
        except Exception:
            return False
        return False

    def desktop_click(
        self,
        x_norm: Any,
        y_norm: Any,
        scope: str = "window",
        button: str = "left",
        reason: str = "",
        high_risk: bool = False,
        confirmed: bool = False,
        confirmation_token: str = "",
        explicit_bbox: Optional[Any] = None,
        explicit_scope: Optional[str] = None,
        human_takeover_checker: Optional[Callable[[], Tuple[bool, str]]] = None,
        reviewed: bool = False,
        insist: bool = False,
        frame_meta: Optional[Dict[str, Any]] = None,
        patch_comparator: Optional[Callable[..., Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        eff_scope_raw = explicit_scope if str(explicit_scope or "").strip().lower() in CLICK_SCOPES else scope
        clean_scope = str(eff_scope_raw or "window").strip().lower()
        clean_button = str(button or "left").strip().lower()
        clean_reason = str(reason or "").strip()
        is_high_risk, risk_trigger = detect_high_risk_click(clean_reason, high_risk=bool(high_risk))
        risk_level = "high" if is_high_risk else "low"

        def _exec(is_aborted: Callable[[], bool]) -> Dict[str, Any]:
            if is_aborted():
                return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "动作已被急停中止。"}

            # 1. Strict parameter validation
            if isinstance(x_norm, bool) or isinstance(y_norm, bool):
                return {"ok": False, "error_code": "invalid_coordinates", "error": "坐标 x_norm 与 y_norm 必须为 0 到 1000 之间的数字。"}
            try:
                xn = float(x_norm)
                yn = float(y_norm)
            except (TypeError, ValueError):
                return {"ok": False, "error_code": "invalid_coordinates", "error": "坐标 x_norm 与 y_norm 必须为 0 到 1000 之间的数字。"}
            if not (math.isfinite(xn) and math.isfinite(yn)) or xn < 0.0 or xn > 1000.0 or yn < 0.0 or yn > 1000.0:
                self._record_event(
                    tool="desktop_click",
                    status="error",
                    risk_level=risk_level,
                    summary=f"点击坐标越界：({x_norm}, {y_norm})",
                    detail={"error_code": "invalid_coordinates"},
                )
                return {"ok": False, "error_code": "invalid_coordinates", "error": "归一化坐标 x_norm 与 y_norm 必须在 0 到 1000 之间。"}

            if clean_scope not in CLICK_SCOPES:
                return {
                    "ok": False,
                    "error_code": "invalid_scope",
                    "error": f"不支持的点击范围「{clean_scope}」，可选：window 或 screen。",
                }
            if clean_button not in CLICK_BUTTONS:
                return {
                    "ok": False,
                    "error_code": "invalid_button",
                    "error": f"不支持的鼠标按键「{clean_button}」，可选：left / double / right。",
                }

            sensitive_kws = self._current_sensitive_keywords()
            meta = frame_meta if isinstance(frame_meta, dict) and _extract_bbox_tuple(frame_meta.get("bbox")) is not None else self._resolve_fresh_capture_meta()
            all_wins_cache: Optional[List[Dict[str, Any]]] = None

            def _get_wins() -> List[Dict[str, Any]]:
                nonlocal all_wins_cache
                if all_wins_cache is None:
                    all_wins_cache = list(self._executor.list_windows("") or [])
                return all_wins_cache

            # 2. Resolve physical pixel bbox (zero DPI drift; single-coordinate-system priority)
            #    Priority 1: explicit_bbox passed directly from the round's captured frame
            #    Priority 2: same-scope & fresh last_capture_meta
            #    Priority 3: fallback top window / virtual screen (only when neither exists)
            bbox: Optional[Tuple[int, int, int, int]] = None
            bbox_source = ""
            target_win: Optional[Dict[str, Any]] = None

            explicit_rect = _extract_bbox_tuple(explicit_bbox)
            if explicit_rect is not None:
                bbox = explicit_rect
                bbox_source = "explicit_frame_bbox"
                if clean_scope == "window":
                    meta_rect = _extract_bbox_tuple(meta.get("bbox")) if isinstance(meta, dict) else None
                    if meta is not None and meta_rect == explicit_rect:
                        target_win = {
                            "hwnd": int(meta.get("hwnd") or 0),
                            "title": str(meta.get("window_title") or ""),
                            "process_name": str(meta.get("process_name") or ""),
                            "rect": bbox,
                        }
                    else:
                        for w in _get_wins():
                            if isinstance(w, dict) and _extract_bbox_tuple(w.get("rect")) == explicit_rect:
                                target_win = dict(w)
                                break
            elif clean_scope == "window":
                if meta is not None and meta.get("scope") == "window":
                    bbox = _extract_bbox_tuple(meta.get("bbox"))
                    if bbox is not None:
                        bbox_source = "last_capture_meta"
                        target_win = {
                            "hwnd": int(meta.get("hwnd") or 0),
                            "title": str(meta.get("window_title") or ""),
                            "process_name": str(meta.get("process_name") or ""),
                            "rect": bbox,
                        }
                if bbox is None:
                    top_fn = getattr(self._executor, "get_top_business_window", None)
                    if callable(top_fn):
                        try:
                            target_win = top_fn(self_pid=self._self_pid)
                        except TypeError:
                            target_win = top_fn()
                    else:
                        for w in _get_wins():
                            if not isinstance(w, dict) or w.get("minimized") is True or w.get("visible") is False:
                                continue
                            if is_self_parasite_window(w, self_pid=self._self_pid):
                                continue
                            if is_protected_shell_window(w):
                                continue
                            if _extract_bbox_tuple(w.get("rect")) is not None:
                                target_win = dict(w)
                                break
                    if isinstance(target_win, dict):
                        bbox = _extract_bbox_tuple(target_win.get("rect"))
                        if bbox is not None:
                            bbox_source = "fallback_top_window"
                if bbox is None:
                    self._record_event(
                        tool="desktop_click",
                        status="error",
                        risk_level=risk_level,
                        summary="未能获取可点击的活动业务窗口坐标范围",
                        detail={"error_code": "window_bbox_unavailable"},
                    )
                    return {
                        "ok": False,
                        "error_code": "window_bbox_unavailable",
                        "error": "未找到最近看屏记录或可见业务窗口边界，请先调用 look_at_screen 确认画面后再点击。",
                    }
            else:
                if meta is not None and meta.get("scope") == "screen":
                    bbox = _extract_bbox_tuple(meta.get("bbox"))
                    if bbox is not None:
                        bbox_source = "last_capture_meta"
                if bbox is None:
                    scr_fn = getattr(self._executor, "get_screen_rect", None)
                    if callable(scr_fn):
                        bbox = _extract_bbox_tuple(scr_fn())
                        if bbox is not None:
                            bbox_source = "fallback_virtual_screen"
                if bbox is None:
                    bbox = (0, 0, 1920, 1080)
                    bbox_source = "fallback_default_screen"

            # 3. Map normalized 0..1000 coordinates to physical pixels
            px, py = map_normalized_to_physical(xn, yn, bbox)

            # 4. Target window & hit-point safety guardrails (parasite self + sensitive blocklist)
            if isinstance(target_win, dict):
                if is_self_parasite_window(target_win, self_pid=self._self_pid):
                    self._record_event(
                        tool="desktop_click",
                        status="blocked",
                        risk_level="high",
                        summary=f"禁止点击 parasite 自身窗口：({px}, {py})",
                        detail={"error_code": "protected_window", "x": px, "y": py},
                    )
                    return {
                        "ok": False,
                        "blocked": True,
                        "error_code": "protected_window",
                        "error": "目标窗口属于 parasite 自身，已禁止点击。",
                    }
                matched_kw = match_sensitive_window(target_win, sensitive_kws)
                if matched_kw is not None:
                    self._record_event(
                        tool="desktop_click",
                        status="blocked",
                        risk_level="high",
                        summary=f"隐私拦截点击敏感窗口（{matched_kw}）",
                        detail={"error_code": "blocked_sensitive_window", "matched_keyword": matched_kw, "x": px, "y": py},
                    )
                    return {
                        "ok": False,
                        "blocked": True,
                        "error_code": "blocked_sensitive_window",
                        "matched_keyword": matched_kw,
                        "window_title": str(target_win.get("title") or ""),
                        "error": f"目标窗口命中敏感隐私黑名单（{matched_kw}），已禁止点击。",
                    }

            hit_win = self._inspect_window_at_point(px, py, cached_windows=_get_wins())
            dodge_info: Optional[Dict[str, Any]] = None
            if isinstance(hit_win, dict):
                if is_self_parasite_window(hit_win, self_pid=self._self_pid):
                    dodge_decision, dodge_payload = self._prepare_parasite_dodge(
                        hit_win,
                        px,
                        py,
                        target_win=target_win,
                        cached_windows=_get_wins(),
                        sensitive_kws=sensitive_kws,
                    )
                    if dodge_decision != "dodge":
                        err_code = str(dodge_payload.get("error_code") or "protected_window")
                        self._record_event(
                            tool="desktop_click",
                            status="blocked",
                            risk_level="high",
                            summary=f"点击坐标落入受保护区域，已拦截（{err_code}）：({px}, {py})",
                            detail={"error_code": err_code, "x": px, "y": py, "window_title": hit_win.get("title", "")},
                        )
                        return dodge_payload
                    dodge_info = dodge_payload
                else:
                    hit_kw = match_sensitive_window(hit_win, sensitive_kws)
                    if hit_kw is not None:
                        self._record_event(
                            tool="desktop_click",
                            status="blocked",
                            risk_level="high",
                            summary=f"点击坐标落入敏感隐私窗口（{hit_kw}），已拦截",
                            detail={"error_code": "blocked_sensitive_window", "matched_keyword": hit_kw, "x": px, "y": py},
                        )
                        return {
                            "ok": False,
                            "blocked": True,
                            "error_code": "blocked_sensitive_window",
                            "matched_keyword": hit_kw,
                            "window_title": str(hit_win.get("title") or ""),
                            "error": f"点击坐标落入敏感隐私窗口（{hit_kw}），已禁止点击。",
                        }

            # 4b. Pre-click foreground window & local pixel-patch verification (v37/v40 anti-misclick)
            meta_matches_bbox = (
                meta is not None
                and _extract_bbox_tuple(meta.get("bbox")) == bbox
            )
            if (
                clean_scope == "window"
                and meta is not None
                and (bbox_source == "last_capture_meta" or (bbox_source == "explicit_frame_bbox" and meta_matches_bbox))
            ):
                expected_hwnd = int(meta.get("hwnd") or 0)
                if expected_hwnd:
                    fg_fn = getattr(self._executor, "get_foreground_window", None)
                    if callable(fg_fn):
                        try:
                            try:
                                fg_win = fg_fn(self_pid=self._self_pid)
                            except TypeError:
                                fg_win = fg_fn()
                        except Exception:
                            fg_win = None
                        if (
                            isinstance(fg_win, dict)
                            and int(fg_win.get("hwnd") or 0) != 0
                            and not is_self_parasite_window(fg_win, self_pid=self._self_pid)
                            and int(fg_win["hwnd"]) != expected_hwnd
                        ):
                            self._record_event(
                                tool="desktop_click",
                                status="blocked",
                                risk_level=risk_level,
                                summary=f"前台窗口已切走（现为 {fg_win.get('title') or fg_win.get('hwnd')}），已拒绝点击",
                                detail={
                                    "error_code": "stale_target",
                                    "stale_reason": "foreground_window_changed",
                                    "expected_hwnd": expected_hwnd,
                                    "actual_hwnd": int(fg_win["hwnd"]),
                                    "x": px,
                                    "y": py,
                                },
                            )
                            return {
                                "ok": False,
                                "blocked": True,
                                "stale_target": True,
                                "stale_reason": "foreground_window_changed",
                                "error_code": "stale_target",
                                "expected_hwnd": expected_hwnd,
                                "actual_hwnd": int(fg_win["hwnd"]),
                                "actual_title": str(fg_win.get("title") or ""),
                                "error": "目标前台窗口已切走，为防止误点已拒绝本次点击；请先调用 look_at_screen 重看最新画面。",
                            }

            def _unverified_target(reason: str) -> Dict[str, Any]:
                self._record_event(
                    tool="desktop_click", status="blocked", risk_level=risk_level,
                    summary="目标遮挡或缺少可靠像素依据，已拒绝点击",
                    detail={"error_code": "stale_target", "stale_reason": reason},
                )
                return {
                    "ok": False, "blocked": True, "stale_target": True,
                    "error_code": "stale_target", "stale_reason": reason,
                    "error": "目标遮挡或缺少可靠像素依据；请移开浮窗并调用 look_at_screen 重看最新画面。",
                }

            patch_skipped_by_insist = False

            def _verify_patch() -> Optional[Dict[str, Any]]:
                nonlocal patch_skipped_by_insist
                cmp_fn = patch_comparator if patch_comparator is not None else self._compare_patch_at
                if cmp_fn is None:
                    return None
                if not meta_matches_bbox or meta.get("scope") != clean_scope:
                    return _unverified_target("patch_reference_unavailable")
                # A vanished 16px icon can be diluted below the threshold in a 64px patch.
                radius = 8 if reviewed else 32
                try:
                    try:
                        patch_res = cmp_fn(px, py, radius=radius, threshold=self._patch_mad_threshold)
                    except TypeError:
                        patch_res = cmp_fn(px, py, radius)
                except Exception:
                    patch_res = None
                if (not isinstance(patch_res, dict) or patch_res.get("ok") is not True
                        or patch_res.get("skipped") or not isinstance(patch_res.get("changed"), bool)):
                    return _unverified_target("patch_unavailable")
                if patch_res["changed"]:
                    if insist:
                        patch_skipped_by_insist = True
                        return None
                    self._record_event(
                        tool="desktop_click",
                        status="blocked",
                        risk_level=risk_level,
                        summary=f"点击前目标区域像素突变（差异 {patch_res.get('mad')}），已防误点拦截",
                        detail={
                            "error_code": "stale_target",
                            "stale_reason": "patch_pixels_changed",
                            "patch_mad": patch_res.get("mad"),
                            "threshold": patch_res.get("threshold"),
                            "x": px,
                            "y": py,
                        },
                    )
                    return {
                        "ok": False,
                        "blocked": True,
                        "stale_target": True,
                        "stale_reason": "patch_pixels_changed",
                        "error_code": "stale_target",
                        "patch_mad": patch_res.get("mad"),
                        "threshold": patch_res.get("threshold"),
                        "x": px,
                        "y": py,
                        "error": (
                            f"点击前检测到目标点周围局部像素发生突变（差异 {patch_res.get('mad')}），"
                            "可能出现弹窗遮挡或按钮移位；若是动态视频/动画区域可携带 insist=true 跳过局部突变拦截，"
                            "否则请先调用 look_at_screen 重看最新画面。"
                        ),
                    }

                return None

            if dodge_info is None:
                rejection = self._verify_pointer_target(px, py, hit_win, compare=False) or _verify_patch()
                if rejection:
                    return rejection
            elif self._compare_patch_at is None and isinstance(self._executor, Win32DesktopExecutor):
                return _unverified_target("patch_unavailable")

            # 5. Anti-infinite-loop circuit breaker (max 5 consecutive clicks per voice turn)
            with self._state_lock:
                cur_steps = self._turn_click_count
                max_steps = self._max_click_steps
            if cur_steps >= max_steps:
                self._record_event(
                    tool="desktop_click",
                    status="blocked",
                    risk_level="high",
                    summary=f"单轮连续自动点击已达上限（{max_steps} 次），已自动熔断拦截",
                    detail={
                        "error_code": "click_step_limit_reached",
                        "turn_click_count": cur_steps,
                        "max_click_steps": max_steps,
                        "x": px,
                        "y": py,
                    },
                )
                return {
                    "ok": False,
                    "blocked": True,
                    "circuit_broken": True,
                    "error_code": "click_step_limit_reached",
                    "turn_click_count": cur_steps,
                    "max_click_steps": max_steps,
                    "error": f"本轮语音会话连续自动点击已达上限（{max_steps} 次），已自动熔断拦截；请先向用户确认是否继续，或等待用户新一轮发言后再执行。",
                }

            # 6. High-risk click secondary confirmation (30s single-use token)
            eff_win_obj = (dodge_info["underlying_win"] if dodge_info is not None else (hit_win or target_win)) or {}
            win_desc = str(eff_win_obj.get("title") or ("全屏" if clean_scope == "screen" else "活动窗口"))
            uipi_elevated = self._detect_uipi_elevated_window(eff_win_obj)
            if is_high_risk:
                binding = {}
                if reviewed:
                    task = self.current_task
                    if task is None or not task.owns_review_point(px, py, bbox):
                        return _unverified_target("frame_window_changed")
                    binding = dict(review_point=[px, py], hwnd=task.focus, bbox=bbox,
                                   capture_sequence=task.frame["capture_sequence"], frame_time=task.frame["monotonic_ts"])
                fp = json.dumps(
                    {
                        **binding,
                        "x_norm": round(xn, 2),
                        "y_norm": round(yn, 2),
                        "scope": clean_scope,
                        "button": clean_button,
                        "reason": clean_reason.lower(),
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                )
                reason_hint = clean_reason or f"高风险位置 ({int(round(xn))}, {int(round(yn))})"
                gate = self._check_or_issue_confirmation(
                    tool_name="desktop_click",
                    mandatory=reviewed,
                    fingerprint=fp,
                    summary=f"在「{win_desc}」执行高风险点击：{reason_hint}",
                    confirmed=bool(confirmed),
                    confirmation_token=str(confirmation_token or ""),
                    meta={
                        "x_norm": round(xn, 2),
                        "y_norm": round(yn, 2),
                        "x": px,
                        "y": py,
                        "scope": clean_scope,
                        "button": clean_button,
                        "reason": clean_reason,
                        "risk_trigger": risk_trigger,
                    },
                )
                if gate is not None:
                    return gate

            # 6b. Skydive-style virtual AI cursor smooth glide to (px, py) BEFORE Pointer Lease click (v44)
            #     If human input or emergency_stop fires mid-glide, immediately abort & hide cursor without clicking!
            vc_glide_info: Optional[Dict[str, Any]] = None
            if self._overlay_manager is not None:
                anim_fn = getattr(self._overlay_manager, "animate_cursor_to", None)
                if callable(anim_fn):
                    glide_base_tick: Optional[int] = None
                    glide_base_cursor: Optional[Tuple[int, int]] = None
                    if isinstance(self._executor, Win32DesktopExecutor):
                        glide_base_tick = self._executor.get_last_input_tick()
                        glide_base_cursor = self._executor.get_cursor_pos()

                    def _glide_abort_check() -> Tuple[bool, str]:
                        if is_aborted():
                            return True, "emergency_stop"
                        if human_takeover_checker is not None:
                            try:
                                hit, rsn = human_takeover_checker()
                                if hit:
                                    return True, str(rsn or "human_takeover")
                            except Exception:
                                pass
                        return self._check_human_takeover(
                            is_aborted,
                            baseline_input_tick=glide_base_tick,
                            baseline_cursor=glide_base_cursor,
                        )

                    try:
                        vc_glide_info = anim_fn(
                            px,
                            py,
                            duration_ms=240,
                            click_ripple=False,
                            abort_check=_glide_abort_check,
                        )
                    except Exception:
                        vc_glide_info = None

                    if isinstance(vc_glide_info, dict) and vc_glide_info.get("aborted"):
                        ab_reason = str(vc_glide_info.get("abort_reason") or "aborted")
                        hide_fn = getattr(self._overlay_manager, "hide", None) or getattr(self._overlay_manager, "hide_cursor", None)
                        if callable(hide_fn):
                            try:
                                hide_fn(reason=f"click_glide_aborted:{ab_reason}")
                            except Exception:
                                pass
                        if ab_reason == "emergency_stop" or is_aborted():
                            self._record_event(
                                tool="desktop_click",
                                status="emergency_stopped",
                                risk_level=risk_level,
                                summary=f"虚拟光标滑行期间触发急停，已中止点击：({px}, {py})",
                                detail={"error_code": "emergency_stopped", "x": px, "y": py, "abort_reason": ab_reason},
                            )
                            return {
                                "ok": False,
                                "aborted": True,
                                "emergency_stopped": True,
                                "error_code": "emergency_stopped",
                                "error": "虚拟光标滑行期间触发急停，已立即中止点击并隐藏虚拟光标。",
                                "virtual_cursor": vc_glide_info,
                            }
                        self._record_event(
                            tool="desktop_click",
                            status="emergency_stopped",
                            risk_level="high",
                            summary=f"虚拟光标滑行期间检测到人类接管（{ab_reason}），已中止点击",
                            detail={"paused_by_user": True, "takeover_reason": ab_reason, "x": px, "y": py},
                        )
                        return {
                            "ok": False,
                            "paused_by_user": True,
                            "aborted": True,
                            "takeover_reason": ab_reason,
                            "error_code": "paused_by_user",
                            "error": f"虚拟光标滑行期间检测到人类接管（{ab_reason}），已立即中止点击并隐藏虚拟光标。",
                            "virtual_cursor": vc_glide_info,
                        }

                    # The host can move over a verified point during the 240 ms glide.
                    # Recheck hit ownership, not the animated pixels, without a second grab.
                    hit_fn = getattr(self._executor, "window_at_point", None)
                    if dodge_info is None and self._compare_patch_at is not None and callable(hit_fn):
                        try:
                            current = hit_fn(px, py)
                        except Exception:
                            current = None
                        if (not isinstance(current, dict) or not current.get("hwnd")
                                or is_self_parasite_window(current, self_pid=self._self_pid)
                                or current["hwnd"] != (hit_win or {}).get("hwnd")):
                            return _unverified_target("hit_window_changed")

            # 7. Execute click via injected executor with Pointer Lease cursor restore & optional parasite auto-dodge
            dodged_parasite = False
            dodged_hwnd = 0
            try:
                if dodge_info is not None:
                    dodged_hwnd = int(dodge_info["parasite_hwnd"])
                    hide_ok = bool(dodge_info["hide_fn"](dodged_hwnd))
                    if not hide_ok:
                        self._record_event(
                            tool="desktop_click",
                            status="blocked",
                            risk_level="high",
                            summary=f"parasite 浮窗避让隐藏失败，已安全拦截点击：({px}, {py})",
                            detail={"error_code": "protected_window", "x": px, "y": py, "dodged_hwnd": dodged_hwnd},
                        )
                        return {
                            "ok": False,
                            "blocked": True,
                            "error_code": "protected_window",
                            "error": "parasite 浮窗临时避让失败，为防误点自身已拦截本次点击。",
                        }
                    dodged_parasite = True
                    if self._dodge_settle_s > 0:
                        time.sleep(self._dodge_settle_s)
                    # Re-check exposed window at (px, py) after hiding parasite (if executor provides live window_at_point)
                    exposed = None
                    wap_fn = getattr(self._executor, "window_at_point", None)
                    if callable(wap_fn):
                        try:
                            exposed = wap_fn(px, py)
                        except Exception:
                            exposed = None
                        if isinstance(exposed, dict):
                            if is_self_parasite_window(exposed, self_pid=self._self_pid) or is_protected_shell_window(exposed):
                                self._record_event(
                                    tool="desktop_click",
                                    status="blocked",
                                    risk_level="high",
                                    summary=f"避让后目标点仍为受保护窗口，已安全拦截：({px}, {py})",
                                    detail={"error_code": "protected_window", "x": px, "y": py, "window_title": exposed.get("title", "")},
                                )
                                return {
                                    "ok": False,
                                    "blocked": True,
                                    "error_code": "protected_window",
                                    "error": "避让后下方无有效业务窗口，已禁止点击。",
                                }
                            exp_kw = match_sensitive_window(exposed, sensitive_kws)
                            if exp_kw is not None:
                                self._record_event(
                                    tool="desktop_click",
                                    status="blocked",
                                    risk_level="high",
                                    summary=f"避让后目标点命中敏感隐私窗口（{exp_kw}），已拦截",
                                    detail={"error_code": "blocked_sensitive_window", "matched_keyword": exp_kw, "x": px, "y": py},
                                )
                                return {
                                    "ok": False,
                                    "blocked": True,
                                    "error_code": "blocked_sensitive_window",
                                    "matched_keyword": exp_kw,
                                    "window_title": str(exposed.get("title") or ""),
                                    "error": f"避让后目标窗口命中敏感隐私黑名单（{exp_kw}），已禁止点击。",
                                }
                    # Hiding self is not evidence that the exposed target is still the one observed.
                    expected = int((meta or {}).get("hwnd") or 0) if clean_scope == "window" else 0
                    expected = expected or int(dodge_info["underlying_win"].get("hwnd") or 0)
                    if not isinstance(exposed, dict) or not expected or int(exposed.get("hwnd") or 0) != expected:
                        return _unverified_target("exposed_window_unverified")
                    rejection = _verify_patch()
                    if rejection:
                        return rejection
                if reviewed:
                    task = self.current_task
                    if task is None or not task.owns_review_point(px, py, bbox):
                        return _unverified_target("frame_window_changed")
                task = self.current_task
                if task is not None and task.observation is not None and not is_high_risk and not dodged_parasite:
                    # Only the already authorized pre-click frame and existing settle polls.
                    with self._state_lock:
                        self._active_observation = task.observation
                    task.observation.begin(task, (px, py))
                res = self._send_pointer(self._executor.click_at, px, py, target=(px, py), button=clean_button, is_aborted=is_aborted)
                if res.get("ok") and (res.get("x", px) != px or res.get("y", py) != py
                                      or res.get("button", clean_button) != clean_button
                                      or ("events_sent" in res and res["events_sent"] != (4 if clean_button == "double" else 2))):
                    return _unverified("click_position_mismatch", attempted=True)
            finally:
                if dodged_parasite and dodge_info is not None:
                    try:
                        if self._dodge_settle_s > 0:
                            time.sleep(min(self._dodge_settle_s, 0.015))
                        dodge_info["show_fn"](dodged_hwnd)
                    except Exception:
                        pass
            if dodged_parasite and isinstance(res, dict):
                res["parasite_dodged"] = True
                res["dodged_hwnd"] = dodged_hwnd
            if res.get("ok"):
                with self._state_lock:
                    self._turn_click_count += 1
                    new_count = self._turn_click_count
                click_marker_info: Optional[Dict[str, Any]] = None
                vc_ripple_info: Optional[Dict[str, Any]] = None
                if self._overlay_manager is not None:
                    ripple_fn = getattr(self._overlay_manager, "play_cursor_click_ripple", None)
                    if callable(ripple_fn):
                        try:
                            vc_ripple_info = ripple_fn(px, py)
                        except Exception:
                            vc_ripple_info = None
                    flash_fn = getattr(self._overlay_manager, "flash_click_marker", None)
                    if callable(flash_fn):
                        try:
                            click_marker_info = flash_fn(
                                px,
                                py,
                                duration_s=0.45,
                                color="red",
                                button=clean_button,
                            )
                        except Exception:
                            click_marker_info = None
                vc_summary: Optional[Dict[str, Any]] = None
                if isinstance(vc_glide_info, dict) or isinstance(vc_ripple_info, dict):
                    vc_summary = {
                        "glided": bool(isinstance(vc_glide_info, dict) and vc_glide_info.get("ok")),
                        "frames_rendered": int((vc_glide_info or {}).get("frames_rendered") or 0),
                        "start": (vc_glide_info or {}).get("start"),
                        "target": [px, py],
                        "ripple_played": bool(isinstance(vc_ripple_info, dict) and vc_ripple_info.get("ripple_played")),
                    }
                btn_label = {"left": "左键点击", "double": "双击", "right": "右键点击"}.get(clean_button, clean_button)
                detail_str = f"（{clean_reason}）" if clean_reason else ""
                self._record_event(
                    tool="desktop_click",
                    status="executed",
                    risk_level=risk_level,
                    summary=f"已在「{win_desc}」{btn_label} ({px}, {py}){detail_str} [{new_count}/{max_steps}]",
                    detail={
                        "x_norm": round(xn, 2),
                        "y_norm": round(yn, 2),
                        "x": px,
                        "y": py,
                        "scope": clean_scope,
                        "button": clean_button,
                        "reason": clean_reason,
                        "bbox": list(bbox),
                        "bbox_source": bbox_source,
                        "window_title": win_desc,
                        "turn_click_count": new_count,
                        "max_click_steps": max_steps,
                        "click_marker_flashed": bool(isinstance(click_marker_info, dict) and click_marker_info.get("ok")),
                        "virtual_cursor_glided": bool(vc_summary and vc_summary.get("glided")),
                        "parasite_dodged": bool(dodged_parasite),
                        **({"dodged_hwnd": dodged_hwnd} if dodged_parasite else {}),
                    },
                )
                return {
                    **res,
                    "ok": True,
                    "x_norm": round(xn, 2),
                    "y_norm": round(yn, 2),
                    "x": px,
                    "y": py,
                    "scope": clean_scope,
                    "button": clean_button,
                    "reason": clean_reason,
                    "bbox": list(bbox),
                    "bbox_source": bbox_source,
                    "window_title": win_desc,
                    "turn_click_count": new_count,
                    "max_click_steps": max_steps,
                    "click_marker": click_marker_info,
                    **({"virtual_cursor": vc_summary} if vc_summary is not None else {}),
                    "parasite_dodged": bool(dodged_parasite),
                    **({"dodged_hwnd": dodged_hwnd} if dodged_parasite else {}),
                    **({"insist": True, "patch_skipped_by_insist": True} if patch_skipped_by_insist else {}),
                    **(
                        {
                            "uipi_elevated_target": True,
                            "uipi_warning": "目标窗口疑似管理员提权窗口（UIPI），普通权限点击可能被系统拦截；若界面无响应请提示用户手动操作。",
                        }
                        if uipi_elevated
                        else {}
                    ),
                }
            if res.get("aborted"):
                self._record_event(
                    tool="desktop_click",
                    status="emergency_stopped",
                    risk_level=risk_level,
                    summary=f"鼠标点击已急停中止：({px}, {py})",
                )
                return res
            self._record_event(
                tool="desktop_click",
                status="error",
                risk_level=risk_level,
                summary=f"鼠标点击失败：{res.get('error', '')}",
                detail={"error_code": res.get("error_code", "click_failed"), "x": px, "y": py},
            )
            return res

        return self._run_guarded("desktop_click", risk_level, _exec)

    def desktop_hotkey(self, keys: Any) -> Dict[str, Any]:
        def _exec(is_aborted: Callable[[], bool]) -> Dict[str, Any]:
            if is_aborted():
                return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "动作已被急停中止。"}

            parsed = normalize_and_validate_hotkey(keys)
            if not parsed.get("ok"):
                err_code = str(parsed.get("error_code") or "hotkey_not_allowed")
                is_blocked = bool(parsed.get("blocked"))
                canon = str(parsed.get("canonical") or keys)
                self._record_event(
                    tool="desktop_hotkey",
                    status="blocked" if is_blocked else "error",
                    risk_level="high" if err_code == "dangerous_hotkey_blocked" else "low",
                    summary=f"已拦截快捷键：{canon}（{err_code}）" if is_blocked else f"快捷键参数无效：{keys}",
                    detail={"error_code": err_code, "keys": canon},
                )
                return {
                    "ok": False,
                    "blocked": is_blocked,
                    "error_code": err_code,
                    "keys": canon,
                    "error": str(parsed.get("error") or "快捷键不允许执行。"),
                }

            canon = str(parsed["canonical"])
            vks = tuple(parsed["vks"])
            category = str(parsed["category"])
            extended = bool(parsed["extended"])

            # Guard foreground window close shortcuts against protected system / self processes
            if canon in ("alt+f4", "ctrl+w"):
                fg_fn = getattr(self._executor, "get_foreground_window", None)
                fg_win = None
                if callable(fg_fn):
                    try:
                        fg_win = fg_fn(self_pid=self._self_pid)
                    except TypeError:
                        try:
                            fg_win = fg_fn()
                        except Exception:
                            fg_win = None
                    except Exception:
                        fg_win = None
                if isinstance(fg_win, dict):
                    prot, prot_reason = is_protected_close_window(fg_win, self_pid=self._self_pid)
                    if prot:
                        self._record_event(
                            tool="desktop_hotkey",
                            status="blocked",
                            risk_level="high",
                            summary=f"受保护前台窗口拦截快捷键 {canon}：{fg_win.get('title') or fg_win.get('process_name')}",
                            detail={"error_code": "protected_window", "keys": canon, "reason": prot_reason},
                        )
                        return {
                            "ok": False,
                            "blocked": True,
                            "error_code": "protected_window",
                            "keys": canon,
                            "error": f"当前前台为受保护进程/窗口，已拦截 {canon}：{prot_reason}",
                        }

            self.keyboard_audio_guard.note_synthetic_key_event()
            res = self._send_once(self._executor.send_hotkey, canon, vks, extended=extended, is_aborted=is_aborted)
            self.keyboard_audio_guard.note_synthetic_key_event()
            if res.get("ok") and res.get("events_sent", 2 * len(vks)) != 2 * len(vks):
                return _unverified("incomplete_hotkey", attempted=True)
            if res.get("ok"):
                if canon in ("pageup", "pagedown"):
                    self._notify_overlay_window_scroll(reason=f"desktop_hotkey:{canon}")
                self._record_event(
                    tool="desktop_hotkey",
                    status="executed",
                    risk_level="low",
                    summary=f"已发送快捷键：{canon}",
                    detail={"keys": canon, "category": category, "vks": list(vks)},
                )
                return {
                    **res,
                    "ok": True,
                    "keys": canon,
                    "category": category,
                    "vks": list(vks),
                }
            if res.get("aborted"):
                self._record_event(
                    tool="desktop_hotkey",
                    status="emergency_stopped",
                    risk_level="low",
                    summary=f"快捷键动作已急停中止：{canon}",
                )
                return res
            self._record_event(
                tool="desktop_hotkey",
                status="error",
                risk_level="low",
                summary=f"发送快捷键失败：{canon}（{res.get('error', '')}）",
                detail={"error_code": res.get("error_code", "hotkey_failed"), "keys": canon},
            )
            return res

        return self._run_guarded("desktop_hotkey", "low", _exec)

    # ── v37 Drag, Scroll & Batch Combo (`desktop_act`) with Human Takeover Stop ──

    def _resolve_scope_bbox_for_act(
        self,
        clean_scope: str,
        meta: Optional[Dict[str, Any]],
        all_wins: List[Dict[str, Any]],
        *,
        explicit_bbox: Optional[Any] = None,
    ) -> Tuple[Optional[Tuple[int, int, int, int]], str, Optional[Dict[str, Any]]]:
        bbox: Optional[Tuple[int, int, int, int]] = None
        bbox_source = ""
        target_win: Optional[Dict[str, Any]] = None
        explicit_rect = _extract_bbox_tuple(explicit_bbox)
        if explicit_rect is not None:
            bbox = explicit_rect
            bbox_source = "explicit_frame_bbox"
            if clean_scope == "window":
                meta_rect = _extract_bbox_tuple(meta.get("bbox")) if isinstance(meta, dict) else None
                if meta is not None and meta_rect == explicit_rect:
                    target_win = {
                        "hwnd": int(meta.get("hwnd") or 0),
                        "title": str(meta.get("window_title") or ""),
                        "process_name": str(meta.get("process_name") or ""),
                        "rect": bbox,
                    }
                else:
                    for w in all_wins:
                        if isinstance(w, dict) and _extract_bbox_tuple(w.get("rect")) == explicit_rect:
                            target_win = dict(w)
                            break
            return bbox, bbox_source, target_win
        if clean_scope == "window":
            if meta is not None and meta.get("scope") == "window":
                bbox = _extract_bbox_tuple(meta.get("bbox"))
                if bbox is not None:
                    bbox_source = "last_capture_meta"
                    target_win = {
                        "hwnd": int(meta.get("hwnd") or 0),
                        "title": str(meta.get("window_title") or ""),
                        "process_name": str(meta.get("process_name") or ""),
                        "rect": bbox,
                    }
            if bbox is None:
                top_fn = getattr(self._executor, "get_top_business_window", None)
                if callable(top_fn):
                    try:
                        target_win = top_fn(self_pid=self._self_pid)
                    except TypeError:
                        target_win = top_fn()
                else:
                    for w in all_wins:
                        if not isinstance(w, dict) or w.get("minimized") is True or w.get("visible") is False:
                            continue
                        if is_self_parasite_window(w, self_pid=self._self_pid) or is_protected_shell_window(w):
                            continue
                        if _extract_bbox_tuple(w.get("rect")) is not None:
                            target_win = dict(w)
                            break
                if isinstance(target_win, dict):
                    bbox = _extract_bbox_tuple(target_win.get("rect"))
                    if bbox is not None:
                        bbox_source = "fallback_top_window"
        else:
            if meta is not None and meta.get("scope") == "screen":
                bbox = _extract_bbox_tuple(meta.get("bbox"))
                if bbox is not None:
                    bbox_source = "last_capture_meta"
            if bbox is None:
                scr_fn = getattr(self._executor, "get_screen_rect", None)
                if callable(scr_fn):
                    bbox = _extract_bbox_tuple(scr_fn())
                    if bbox is not None:
                        bbox_source = "fallback_virtual_screen"
            if bbox is None:
                bbox = (0, 0, 1920, 1080)
                bbox_source = "fallback_default_screen"
        return bbox, bbox_source, target_win

    def _verify_pointer_target(self, x: int, y: int, hit: Optional[Dict[str, Any]], *,
                               compare: bool = True) -> Optional[Dict[str, Any]]:
        task = self.current_task
        if task is None or not task.frame:
            return None
        if task.frame.get("scope") == "window" and task.frame.get("hwnd"):
            if (hit or isinstance(self._executor, Win32DesktopExecutor)) and (hit or {}).get("hwnd") != task.frame["hwnd"]:
                return _unverified("hit_window_changed")
        if compare and self._compare_patch_at is not None:
            try:
                patch = self._compare_patch_at(x, y, radius=32, threshold=self._patch_mad_threshold)
            except Exception:
                patch = None
            if (not isinstance(patch, dict) or patch.get("ok") is not True
                    or patch.get("skipped") or patch.get("changed") is not False):
                return _unverified("patch_changed_or_unavailable")
        return None

    def _desktop_drag_step(
        self,
        step: Dict[str, Any],
        is_aborted: Callable[[], bool],
        *,
        explicit_bbox: Optional[Any] = None,
        explicit_scope: Optional[str] = None,
        skip_patch_compare: bool = False,
    ) -> Dict[str, Any]:
        eff_scope_raw = explicit_scope if str(explicit_scope or "").strip().lower() in CLICK_SCOPES else step.get("scope")
        clean_scope = str(eff_scope_raw or "window").strip().lower()
        clean_reason = str(step.get("reason") or "").strip()
        is_high_risk, risk_trigger = detect_high_risk_click(clean_reason, high_risk=bool(step.get("high_risk", False)))
        risk_level = "high" if is_high_risk else "low"
        if clean_scope not in CLICK_SCOPES:
            return {"ok": False, "error_code": "invalid_scope", "error": f"不支持的范围：{clean_scope}"}

        x1_raw = step.get("x1_norm") if "x1_norm" in step else step.get("x1")
        y1_raw = step.get("y1_norm") if "y1_norm" in step else step.get("y1")
        x2_raw = step.get("x2_norm") if "x2_norm" in step else step.get("x2")
        y2_raw = step.get("y2_norm") if "y2_norm" in step else step.get("y2")
        try:
            if any(isinstance(v, bool) or v is None for v in (x1_raw, y1_raw, x2_raw, y2_raw)):
                raise ValueError("drag 必须提供 0 到 1000 之间的 x1/y1/x2/y2 坐标。")
            x1n, y1n, x2n, y2n = float(x1_raw), float(y1_raw), float(x2_raw), float(y2_raw)
        except (TypeError, ValueError) as exc:
            return {"ok": False, "error_code": "invalid_coordinates", "error": str(exc)}

        sensitive_kws = self._current_sensitive_keywords()
        meta = self._resolve_fresh_capture_meta()
        all_wins = list(self._executor.list_windows("") or [])
        eff_bbox = step.get("explicit_bbox") if step.get("explicit_bbox") is not None else explicit_bbox
        bbox, bbox_source, target_win = self._resolve_scope_bbox_for_act(
            clean_scope,
            meta,
            all_wins,
            explicit_bbox=eff_bbox,
        )
        if bbox is None:
            return {"ok": False, "error_code": "window_bbox_unavailable", "error": "未能获取活动业务窗口范围。"}

        try:
            px1, py1 = map_normalized_to_physical(x1n, y1n, bbox)
            px2, py2 = map_normalized_to_physical(x2n, y2n, bbox)
        except ValueError as exc:
            return {"ok": False, "error_code": "invalid_coordinates", "error": str(exc)}

        compare_drag_patch = not (skip_patch_compare or bool(step.get("insist", False)))
        for pt_x, pt_y in ((px1, py1), (px2, py2)):
            hw = self._inspect_window_at_point(pt_x, pt_y, cached_windows=all_wins)
            rejection = self._verify_pointer_target(pt_x, pt_y, hw, compare=compare_drag_patch)
            if rejection:
                return rejection
            if isinstance(hw, dict):
                if is_self_parasite_window(hw, self_pid=self._self_pid):
                    return {"ok": False, "blocked": True, "error_code": "protected_window", "error": "禁止拖拽 parasite 自身窗口。"}
                mkw = match_sensitive_window(hw, sensitive_kws)
                if mkw is not None:
                    return {
                        "ok": False,
                        "blocked": True,
                        "error_code": "blocked_sensitive_window",
                        "matched_keyword": mkw,
                        "error": f"拖拽坐标落入敏感窗口（{mkw}），已拦截。",
                    }

        with self._state_lock:
            cur_steps = self._turn_click_count
            max_steps = self._max_click_steps
        if cur_steps >= max_steps:
            return {
                "ok": False,
                "blocked": True,
                "circuit_broken": True,
                "error_code": "click_step_limit_reached",
                "turn_click_count": cur_steps,
                "max_click_steps": max_steps,
                "error": f"本轮语音会话连续鼠标操作已达上限（{max_steps} 次），已自动熔断。",
            }

        if is_high_risk:
            fp = json.dumps(
                {"action": "drag", "x1": round(x1n, 2), "y1": round(y1n, 2), "x2": round(x2n, 2), "y2": round(y2n, 2), "reason": clean_reason.lower()},
                ensure_ascii=False,
                sort_keys=True,
            )
            gate = self._check_or_issue_confirmation(
                tool_name="desktop_act",
                fingerprint=fp,
                summary=f"执行高风险拖拽：{clean_reason or f'({int(x1n)},{int(y1n)})->({int(x2n)},{int(y2n)})'}",
                confirmed=bool(step.get("confirmed", False)),
                confirmation_token=str(step.get("confirmation_token") or ""),
                meta={"action": "drag", "risk_trigger": risk_trigger},
            )
            if gate is not None:
                return gate

        drag_fn = getattr(self._executor, "drag_to", None)
        if not callable(drag_fn):
            return {"ok": False, "error_code": "drag_unsupported", "error": "当前执行器不支持 drag_to。"}

        dur_ms = int(step.get("duration_ms") or 220)
        if self._overlay_manager is not None:
            move_fn = getattr(self._overlay_manager, "move_to", None)
            if callable(move_fn):
                try:
                    move_fn(px1, py1, duration_ms=120)
                except Exception:
                    pass
            pulse_fn = getattr(self._overlay_manager, "pulse_click", None)
            if callable(pulse_fn):
                try:
                    pulse_fn(px1, py1)
                except Exception:
                    pass
        res = self._send_pointer(drag_fn, px1, py1, px2, py2, target=(px2, py2),
                                 duration_ms=dur_ms, is_aborted=is_aborted)
        if isinstance(res, dict) and res.get("ok"):
            if self._overlay_manager is not None:
                move_fn = getattr(self._overlay_manager, "move_to", None)
                if callable(move_fn):
                    try:
                        move_fn(px2, py2, duration_ms=min(220, max(60, dur_ms)))
                    except Exception:
                        pass
            with self._state_lock:
                self._turn_click_count += 1
                new_count = self._turn_click_count
            res.update(
                {
                    "ok": True,
                    "x1": px1,
                    "y1": py1,
                    "x2": px2,
                    "y2": py2,
                    "scope": clean_scope,
                    "bbox": list(bbox),
                    "bbox_source": bbox_source,
                    "turn_click_count": new_count,
                }
            )
            self._record_event(
                tool="desktop_act",
                status="executed",
                risk_level=risk_level,
                summary=f"已拖拽 ({px1},{py1}) -> ({px2},{py2})",
                detail={"action": "drag", "x1": px1, "y1": py1, "x2": px2, "y2": py2},
            )
        return res

    def _notify_overlay_window_scroll(
        self,
        hwnd: Optional[int] = None,
        *,
        reason: str = "window_scrolled",
    ) -> None:
        """Notify overlay/annotation engine that a bound window scrolled/page-turned so stale notes auto-clear."""
        ov = self._overlay_manager
        if ov is None:
            return
        has_ann_fn = getattr(ov, "has_active_annotations", None)
        if callable(has_ann_fn):
            try:
                if not has_ann_fn():
                    return
            except Exception:
                pass
        notify_fn = getattr(ov, "notify_window_scroll", None)
        if not callable(notify_fn):
            return
        target_hwnd = 0
        try:
            target_hwnd = int(hwnd or 0)
        except (TypeError, ValueError):
            target_hwnd = 0
        if target_hwnd <= 0:
            fg_fn = getattr(self._executor, "get_foreground_window", None)
            if callable(fg_fn):
                try:
                    fg_win = fg_fn(self_pid=self._self_pid)
                except TypeError:
                    try:
                        fg_win = fg_fn()
                    except Exception:
                        fg_win = None
                except Exception:
                    fg_win = None
                if isinstance(fg_win, dict):
                    try:
                        target_hwnd = int(fg_win.get("hwnd") or 0)
                    except (TypeError, ValueError):
                        target_hwnd = 0
        if target_hwnd <= 0:
            meta = self._resolve_fresh_capture_meta()
            if isinstance(meta, dict):
                try:
                    target_hwnd = int(meta.get("hwnd") or 0)
                except (TypeError, ValueError):
                    target_hwnd = 0
        try:
            notify_fn(hwnd=target_hwnd if target_hwnd > 0 else None, reason=reason)
        except Exception:
            pass

    def _desktop_scroll_step(
        self,
        step: Dict[str, Any],
        is_aborted: Callable[[], bool],
        *,
        explicit_bbox: Optional[Any] = None,
        explicit_scope: Optional[str] = None,
    ) -> Dict[str, Any]:
        eff_scope_raw = explicit_scope if str(explicit_scope or "").strip().lower() in CLICK_SCOPES else step.get("scope")
        clean_scope = str(eff_scope_raw or "window").strip().lower()
        if clean_scope not in CLICK_SCOPES:
            return {"ok": False, "error_code": "invalid_scope", "error": f"不支持的范围：{clean_scope}"}

        # Resolve wheel delta (supports delta directly, or direction + amount)
        raw_delta = step.get("delta")
        if raw_delta is None:
            clicks = step.get("clicks")
            if clicks is not None:
                raw_delta = float(clicks) * 120.0
            else:
                direction = str(step.get("direction") or "down").strip().lower()
                amt = float(step.get("amount") or 3)
                raw_delta = (amt if direction == "up" else -amt) * 120.0
        try:
            delta_val = float(raw_delta)
        except (TypeError, ValueError):
            return {"ok": False, "error_code": "invalid_scroll_delta", "error": "滚轮增量 delta 无效。"}
        # If model passed small click count like -3 or 5, convert to Win32 WHEEL_DELTA (120 per notch)
        if 0 < abs(delta_val) <= 20:
            wheel_delta = int(round(delta_val * 120.0))
        else:
            wheel_delta = int(round(delta_val))
        if wheel_delta == 0:
            wheel_delta = -360

        px: Optional[int] = None
        py: Optional[int] = None
        scroll_bbox: Optional[Tuple[int, int, int, int]] = None
        scroll_bbox_source: str = ""
        scroll_target_hwnd: int = 0
        x_raw = step.get("x_norm") if "x_norm" in step else step.get("x")
        y_raw = step.get("y_norm") if "y_norm" in step else step.get("y")
        sensitive_kws = self._current_sensitive_keywords()
        all_wins = list(self._executor.list_windows("") or [])
        if x_raw is not None and y_raw is not None:
            meta = self._resolve_fresh_capture_meta()
            eff_bbox = step.get("explicit_bbox") if step.get("explicit_bbox") is not None else explicit_bbox
            scroll_bbox, scroll_bbox_source, _ = self._resolve_scope_bbox_for_act(
                clean_scope,
                meta,
                all_wins,
                explicit_bbox=eff_bbox,
            )
            if scroll_bbox is None:
                return {"ok": False, "error_code": "window_bbox_unavailable", "error": "未能获取滚动目标窗口范围。"}
            try:
                px, py = map_normalized_to_physical(float(x_raw), float(y_raw), scroll_bbox)
            except (TypeError, ValueError) as exc:
                return {"ok": False, "error_code": "invalid_coordinates", "error": str(exc)}
            hw = self._inspect_window_at_point(px, py, cached_windows=all_wins)
            rejection = self._verify_pointer_target(px, py, hw)
            if rejection:
                return rejection
            if isinstance(hw, dict):
                try:
                    scroll_target_hwnd = int(hw.get("hwnd") or 0)
                except (TypeError, ValueError):
                    scroll_target_hwnd = 0
                if is_self_parasite_window(hw, self_pid=self._self_pid):
                    return {"ok": False, "blocked": True, "error_code": "protected_window", "error": "禁止滚动 parasite 自身窗口。"}
                mkw = match_sensitive_window(hw, sensitive_kws)
                if mkw is not None:
                    return {
                        "ok": False,
                        "blocked": True,
                        "error_code": "blocked_sensitive_window",
                        "matched_keyword": mkw,
                        "error": f"滚动坐标落入敏感窗口（{mkw}），已拦截。",
                    }

        scroll_fn = getattr(self._executor, "scroll_at", None)
        if not callable(scroll_fn):
            return {"ok": False, "error_code": "scroll_unsupported", "error": "当前执行器不支持 scroll_at。"}

        if self._overlay_manager is not None and px is not None and py is not None:
            move_fn = getattr(self._overlay_manager, "move_to", None)
            if callable(move_fn):
                try:
                    move_fn(px, py, duration_ms=120)
                except Exception:
                    pass
            pulse_fn = getattr(self._overlay_manager, "pulse_click", None)
            if callable(pulse_fn):
                try:
                    pulse_fn(px, py)
                except Exception:
                    pass

        res = self._send_pointer(scroll_fn, px, py, wheel_delta, target=(px, py), is_aborted=is_aborted)
        if isinstance(res, dict) and res.get("ok"):
            self._notify_overlay_window_scroll(
                hwnd=scroll_target_hwnd if scroll_target_hwnd > 0 else None,
                reason="desktop_scroll",
            )
            res.update(
                {
                    "ok": True,
                    "x": px,
                    "y": py,
                    "delta": wheel_delta,
                    "scope": clean_scope,
                    **({"bbox": list(scroll_bbox), "bbox_source": scroll_bbox_source} if scroll_bbox is not None else {}),
                }
            )
            self._record_event(
                tool="desktop_act",
                status="executed",
                risk_level="low",
                summary=f"已滚轮滚动（delta={wheel_delta}）",
                detail={"action": "scroll", "x": px, "y": py, "delta": wheel_delta, "hwnd": scroll_target_hwnd},
            )
        return res

    def _check_human_takeover(
        self,
        is_aborted: Callable[[], bool],
        *,
        baseline_input_tick: Optional[int] = None,
        baseline_cursor: Optional[Tuple[int, int]] = None,
    ) -> Tuple[bool, str]:
        if is_aborted():
            return True, "emergency_stop"
        if self._human_takeover_detector is not None:
            try:
                hit = self._human_takeover_detector()
                if isinstance(hit, tuple) and len(hit) >= 2:
                    if bool(hit[0]):
                        return True, str(hit[1] or "human_takeover")
                elif bool(hit):
                    return True, "human_takeover"
            except Exception:
                return True, "takeover_check_unavailable"
        exec_chk = getattr(self._executor, "check_human_takeover", None)
        if callable(exec_chk):
            try:
                hit = exec_chk()
                if isinstance(hit, tuple) and len(hit) >= 2:
                    if bool(hit[0]):
                        return True, str(hit[1] or "human_takeover")
                elif bool(hit):
                    return True, "human_takeover"
            except Exception:
                return True, "takeover_check_unavailable"
        if isinstance(self._executor, Win32DesktopExecutor):
            active_now, active_reason = self._executor.is_user_input_active()
            if active_now:
                return True, active_reason
        if baseline_input_tick is not None:
            cur_tick = self._executor.get_last_input_tick()
            if cur_tick != baseline_input_tick:
                return True, "user_input_detected"
        if baseline_cursor is not None:
            cur_pos = self._executor.get_cursor_pos()
            if cur_pos is None:
                return True, "cursor_unavailable"
            dist = math.hypot(cur_pos[0] - baseline_cursor[0], cur_pos[1] - baseline_cursor[1])
            if dist > 8.0:
                return True, "user_cursor_moved"
        return False, ""

    def desktop_act(
        self,
        steps: Any,
        *,
        explicit_bbox: Optional[Any] = None,
        explicit_scope: Optional[str] = None,
        prepare_step: Optional[Callable[[int, Dict[str, Any]], Optional[Dict[str, Any]]]] = None,
        quiet_ms: Optional[int] = None,
        max_settle_ms: Optional[int] = None,
        max_steps: Optional[int] = None,
        prior_drag_mutated: bool = False,
    ) -> Dict[str, Any]:
        """Execute a batch sequence of desktop actions with pointer lease, pre-click patch checks,
        single-coordinate-system `explicit_bbox` binding, and instant human-takeover abort (`paused_by_user=True`).
        """
        if not isinstance(steps, list) or not steps:
            return {
                "ok": False,
                "error_code": "invalid_steps",
                "error": "desktop_act 必须提供非空的 steps 动作数组。",
            }
        with self._state_lock:
            eff_max_act_steps = self._max_act_steps
        if max_steps is not None:
            eff_max_act_steps = max(1, min(MAX_ELEVATED_CLICK_STEPS, int(max_steps)))
        if len(steps) > eff_max_act_steps:
            return {
                "ok": False,
                "blocked": True,
                "error_code": "too_many_steps",
                "max_act_steps": eff_max_act_steps,
                "error": f"单次 desktop_act 最多支持 {eff_max_act_steps} 步，当前传入 {len(steps)} 步。",
            }

        task = self.current_task or DesktopTask(self, lambda: False)

        def _exec(is_aborted: Callable[[], bool]) -> Dict[str, Any]:
            with self._state_lock:
                self._desktop_act_active = True
            if self._on_act_state_change is not None:
                try:
                    self._on_act_state_change(True)
                except Exception:
                    pass

            evidence: List[Dict[str, Any]] = []
            had_visual_action = False
            drag_mutated = bool(prior_drag_mutated)

            def stopped(reason: Dict[str, Any]) -> Dict[str, Any]:
                if reason.get("paused_by_user") or reason.get("emergency_stopped"):
                    if self._overlay_manager is not None:
                        hide_fn = getattr(self._overlay_manager, "hide", None) or getattr(self._overlay_manager, "hide_cursor", None)
                        if callable(hide_fn):
                            try:
                                hide_fn(reason="desktop_act_paused")
                            except Exception:
                                pass
                if reason.get("paused_by_user"):
                    self._record_event(tool="desktop_act", status="emergency_stopped", risk_level="high",
                                       summary="人类接管，已停止后续操作。",
                                       detail={"paused_by_user": True, "stopped_at_step": len(evidence)})
                return {**reason, "stopped_at_step": len(evidence), "completed_steps": len(evidence),
                        "total_steps": len(steps), "evidence": evidence}

            try:
                for idx, raw_step in enumerate(steps):
                    step_act = (
                        str(raw_step.get("action") or raw_step.get("type") or "").strip().lower()
                        if isinstance(raw_step, dict)
                        else ""
                    )
                    coord_free = step_act in (
                        "open_app",
                        "focus_window",
                        "open_url",
                        "web_search",
                        "annotate",
                        "annotate_circle",
                        "annotate_box",
                        "annotate_arrow",
                        "annotate_path",
                        "annotate_text",
                        "annotate_clear",
                    )
                    denied = task.check(require_focus=not coord_free, require_pointer_still=not coord_free)
                    passive = step_act == "wait"
                    if denied and not (passive and denied.get("stale_reason") == "observe_after_transition"):
                        return stopped(denied)
                    if not passive:
                        gate_ok, gate_reason = self.dispatch_gate.wait_before_dispatch(
                            is_aborted=lambda: is_aborted() or task.aborted(),
                        )
                        if not gate_ok:
                            if gate_reason == "voice_steer":
                                return stopped(
                                    {
                                        "ok": False,
                                        "blocked": True,
                                        "error_code": "dispatch_gate_steered",
                                        "gate_reason": gate_reason,
                                        "error": "收到用户转向指令，已冻结并跳过旧动作。",
                                    }
                                )
                            return stopped(
                                {
                                    "ok": False,
                                    "aborted": True,
                                    "emergency_stopped": True,
                                    "error_code": "emergency_stopped",
                                    "gate_reason": gate_reason,
                                    "error": f"派发门控硬暂停（{gate_reason}），已中止后续动作。",
                                }
                            )

                    if not isinstance(raw_step, dict):
                        return {
                            "ok": False,
                            "paused_by_user": False,
                            "error_code": "invalid_step_item",
                            "stopped_at_step": idx,
                            "completed_steps": len(evidence),
                            "total_steps": len(steps),
                            "evidence": evidence,
                            "error": f"第 {idx + 1} 步格式无效（必须为对象）。",
                        }

                    act = str(raw_step.get("action") or raw_step.get("type") or "").strip().lower()
                    if act not in ACT_SUPPORTED_ACTIONS:
                        return {
                            "ok": False,
                            "paused_by_user": False,
                            "error_code": "unsupported_act_step",
                            "stopped_at_step": idx,
                            "completed_steps": len(evidence),
                            "total_steps": len(steps),
                            "evidence": evidence,
                            "error": f"第 {idx + 1} 步不支持的动作类型：{act}",
                        }

                    if idx:
                        task.approved_step = False
                    if prepare_step is not None and not passive:
                        rejection = prepare_step(idx, raw_step)
                        denied = task.check() or rejection
                        if denied:
                            return stopped(denied)

                    step_explicit_bbox = (
                        raw_step.get("explicit_bbox")
                        if raw_step.get("explicit_bbox") is not None
                        else explicit_bbox
                    )
                    step_explicit_scope = (
                        str(raw_step.get("explicit_scope") or "").strip().lower()
                        or str(explicit_scope or "").strip().lower()
                        or None
                    )

                    if act not in ("drag", "wait"):
                        drag_mutated = False

                    if act in ("click", "double_click", "right_click"):
                        btn = "left" if act == "click" else ("double" if act == "double_click" else "right")
                        if act == "click" and raw_step.get("button"):
                            btn = str(raw_step.get("button"))
                        x_val = raw_step.get("x_norm") if "x_norm" in raw_step else raw_step.get("x")
                        y_val = raw_step.get("y_norm") if "y_norm" in raw_step else raw_step.get("y")
                        step_res = self.desktop_click(
                            x_val,
                            y_val,
                            scope=str(raw_step.get("scope") or "window"),
                            button=btn,
                            reason=str(raw_step.get("reason") or ""),
                            high_risk=bool(raw_step.get("high_risk", False)),
                            confirmed=bool(raw_step.get("confirmed", False)),
                            confirmation_token=str(raw_step.get("confirmation_token") or ""),
                            explicit_bbox=step_explicit_bbox,
                            explicit_scope=step_explicit_scope,
                            reviewed="look_closer" in raw_step,
                            insist=bool(raw_step.get("insist", False)),
                            human_takeover_checker=lambda: self._check_human_takeover(
                                is_aborted,
                                baseline_input_tick=task.tick,
                                baseline_cursor=task.cursor,
                            ),
                        )
                        had_visual_action = True
                    elif act == "drag":
                        step_res = self._desktop_drag_step(
                            raw_step,
                            is_aborted,
                            explicit_bbox=step_explicit_bbox,
                            explicit_scope=step_explicit_scope,
                            skip_patch_compare=drag_mutated,
                        )
                        if isinstance(step_res, dict) and step_res.get("ok"):
                            drag_mutated = True
                        had_visual_action = True
                    elif act == "scroll":
                        step_res = self._desktop_scroll_step(
                            raw_step,
                            is_aborted,
                            explicit_bbox=step_explicit_bbox,
                            explicit_scope=step_explicit_scope,
                        )
                        had_visual_action = True
                    elif act == "type_text":
                        step_res = self.desktop_type_text(
                            str(raw_step.get("text") or ""),
                            target_window=str(raw_step.get("target_window") or ""),
                            press_enter=bool(raw_step.get("press_enter", False)),
                            clear_first=bool(raw_step.get("clear_first", False)),
                            confirmed=bool(raw_step.get("confirmed", False)),
                            confirmation_token=str(raw_step.get("confirmation_token") or ""),
                        )
                    elif act == "hotkey":
                        step_res = self.desktop_hotkey(raw_step.get("keys"))
                    elif act == "open_app":
                        step_res = self.desktop_open_app(str(raw_step.get("app_name") or ""))
                        had_visual_action = True
                    elif act == "focus_window":
                        step_res = self.desktop_focus_window(
                            str(raw_step.get("query") or ""),
                            hwnd=raw_step.get("hwnd"),
                            window_index=raw_step.get("window_index"),
                            selection_token=str(raw_step.get("selection_token") or ""),
                        )
                        had_visual_action = True
                    elif act == "window_action":
                        wa_op = str(
                            raw_step.get("window_action")
                            or raw_step.get("op")
                            or raw_step.get("sub_action")
                            or ""
                        )
                        step_res = self.desktop_window_action(
                            wa_op,
                            str(raw_step.get("query") or ""),
                            scale=raw_step.get("scale"),
                            width_pct=raw_step.get("width_pct"),
                            height_pct=raw_step.get("height_pct"),
                            hwnd=raw_step.get("hwnd"),
                            window_index=raw_step.get("window_index"),
                            selection_token=str(raw_step.get("selection_token") or ""),
                        )
                        had_visual_action = True
                    elif act == "close_window":
                        step_res = self.desktop_close_window(
                            str(raw_step.get("query") or ""),
                            confirmed=bool(raw_step.get("confirmed", False)),
                            confirmation_token=str(raw_step.get("confirmation_token") or ""),
                            hwnd=raw_step.get("hwnd"),
                            window_index=raw_step.get("window_index"),
                            selection_token=str(raw_step.get("selection_token") or ""),
                            explicit_user_request=bool(raw_step.get("explicit_user_request", True)),
                            count=raw_step.get("count"),
                        )
                        had_visual_action = True
                    elif act == "web_search":
                        step_res = self.desktop_web_search(
                            str(raw_step.get("query") or ""),
                            str(raw_step.get("engine") or "google"),
                        )
                        had_visual_action = True
                    elif act == "open_url":
                        step_res = self.desktop_open_url(str(raw_step.get("url") or ""))
                        had_visual_action = True
                    elif act in (
                        "annotate_circle",
                        "annotate_box",
                        "annotate_arrow",
                        "annotate_path",
                        "annotate_text",
                        "annotate_clear",
                    ):
                        if self._overlay_manager is None:
                            step_res = {"ok": False, "error_code": "overlay_unavailable", "error": "屏幕标注覆盖层未初始化。"}
                        else:
                            prim_fn = getattr(self._overlay_manager, "annotate_primitive", None)
                            if callable(prim_fn):
                                step_res = prim_fn(
                                    raw_step,
                                    explicit_bbox=step_explicit_bbox,
                                    explicit_scope=step_explicit_scope,
                                )
                            else:
                                legacy_map = {
                                    "annotate_box": "draw_box",
                                    "annotate_arrow": "draw_arrow",
                                    "annotate_text": "label",
                                    "annotate_clear": "clear",
                                }
                                step_res = self._overlay_manager.annotate(
                                    action=legacy_map.get(act, act),
                                    x1=raw_step.get("x1") if "x1" in raw_step else (raw_step.get("x") if "x" in raw_step else raw_step.get("x1_norm")),
                                    y1=raw_step.get("y1") if "y1" in raw_step else (raw_step.get("y") if "y" in raw_step else raw_step.get("y1_norm")),
                                    x2=raw_step.get("x2") if "x2" in raw_step else raw_step.get("x2_norm"),
                                    y2=raw_step.get("y2") if "y2" in raw_step else raw_step.get("y2_norm"),
                                    text=str(raw_step.get("text") or ""),
                                    color=str(raw_step.get("color") or "violet"),
                                    scope=str(raw_step.get("scope") or "window"),
                                    duration_s=raw_step.get("duration_s", 18.0),
                                    explicit_bbox=step_explicit_bbox,
                                    explicit_scope=step_explicit_scope,
                                )
                            if isinstance(step_res, dict) and step_res.get("ok") is True:
                                step_res = dict(step_res)
                                step_res.setdefault("effect_status", "SUCCESS")
                    elif act == "annotate":
                        if self._overlay_manager is None:
                            step_res = {"ok": False, "error_code": "overlay_unavailable", "error": "屏幕标注覆盖层未初始化。"}
                        else:
                            ann_act = str(
                                raw_step.get("annotate_action")
                                or raw_step.get("sub_action")
                                or raw_step.get("op")
                                or "draw_box"
                            ).strip().lower()
                            sayhand_sub = {
                                "circle",
                                "draw_circle",
                                "annotate_circle",
                                "path",
                                "route",
                                "polyline",
                                "draw_path",
                                "annotate_path",
                                "text",
                                "annotate_text",
                                "annotate_box",
                                "annotate_arrow",
                                "annotate_clear",
                            }
                            prim_fn = getattr(self._overlay_manager, "annotate_primitive", None)
                            if ann_act in sayhand_sub and callable(prim_fn):
                                step_res = prim_fn(
                                    raw_step,
                                    explicit_bbox=step_explicit_bbox,
                                    explicit_scope=step_explicit_scope,
                                )
                            else:
                                step_res = self._overlay_manager.annotate(
                                    action=ann_act,
                                    x1=raw_step.get("x1") if "x1" in raw_step else raw_step.get("x1_norm"),
                                    y1=raw_step.get("y1") if "y1" in raw_step else raw_step.get("y1_norm"),
                                    x2=raw_step.get("x2") if "x2" in raw_step else raw_step.get("x2_norm"),
                                    y2=raw_step.get("y2") if "y2" in raw_step else raw_step.get("y2_norm"),
                                    text=str(raw_step.get("text") or ""),
                                    color=str(raw_step.get("color") or "cyan"),
                                    scope=str(raw_step.get("scope") or "window"),
                                    duration_s=raw_step.get("duration_s", 12.0),
                                    explicit_bbox=step_explicit_bbox,
                                    explicit_scope=step_explicit_scope,
                                )
                            if isinstance(step_res, dict) and step_res.get("ok") is True:
                                step_res = dict(step_res)
                                step_res.setdefault("effect_status", "SUCCESS")
                    elif act == "wait":
                        raw_ms = raw_step.get("ms") if "ms" in raw_step else raw_step.get("duration_ms")
                        if raw_ms is None and "seconds" in raw_step:
                            raw_ms = float(raw_step.get("seconds") or 0) * 1000.0
                        wait_ms = max(0, min(3000, int(round(float(raw_ms or 200)))))
                        end_t = time.monotonic() + (wait_ms / 1000.0)
                        wait_aborted_reason = ""
                        while time.monotonic() < end_t:
                            t_hit, t_reason = self._check_human_takeover(
                                is_aborted,
                                baseline_input_tick=task.tick,
                                baseline_cursor=task.cursor,
                            )
                            if t_hit:
                                wait_aborted_reason = t_reason
                                break
                            time.sleep(min(0.02, max(0.002, end_t - time.monotonic())))
                        if wait_aborted_reason:
                            if self._overlay_manager is not None:
                                hide_fn = getattr(self._overlay_manager, "hide", None) or getattr(self._overlay_manager, "hide_cursor", None)
                                if callable(hide_fn):
                                    try:
                                        hide_fn(reason=f"desktop_act_wait_paused:{wait_aborted_reason}")
                                    except Exception:
                                        pass
                            return {
                                "ok": False,
                                "paused_by_user": wait_aborted_reason != "emergency_stop",
                                "aborted": True,
                                "takeover_reason": wait_aborted_reason,
                                "error_code": "emergency_stopped" if wait_aborted_reason == "emergency_stop" else "paused_by_user",
                                "stopped_at_step": idx,
                                "completed_steps": len(evidence),
                                "total_steps": len(steps),
                                "evidence": evidence,
                                "error": f"等待期间检测到人类接管或急停（{wait_aborted_reason}），已中止后续步骤。",
                            }
                        step_res = {"ok": True, "waited_ms": wait_ms}
                    else:
                        step_res = {"ok": False, "error_code": "unsupported_act_step", "error": f"不支持的动作：{act}"}

                    if not isinstance(step_res, dict) or (step_res.get("ok") and step_res["ok"] is not True):
                        step_res = _unverified("invalid_receipt", attempted=True)
                    step_record = {"step": idx, "action": act, **step_res, "effect_status": effect_status(step_res)}
                    evidence.append(step_record)

                    if not step_res.get("ok"):
                        if step_res.get("paused_by_user") or step_res.get("aborted") or step_res.get("emergency_stopped"):
                            if self._overlay_manager is not None:
                                hide_fn = getattr(self._overlay_manager, "hide", None) or getattr(self._overlay_manager, "hide_cursor", None)
                                if callable(hide_fn):
                                    try:
                                        hide_fn(reason="desktop_act_step_aborted")
                                    except Exception:
                                        pass
                        stopped_at = idx + int(bool(step_res.get("input_delivered")))
                        out: Dict[str, Any] = {
                            "ok": False,
                            "paused_by_user": bool(step_res.get("paused_by_user", False)),
                            "aborted": bool(step_res.get("aborted", False)),
                            "emergency_stopped": bool(step_res.get("emergency_stopped", False)),
                            "stale_target": bool(step_res.get("stale_target", False)),
                            "result_unknown": bool(step_res.get("result_unknown", False)),
                            "blocked": bool(step_res.get("blocked", False)),
                            "requires_confirmation": bool(step_res.get("requires_confirmation", False)),
                            "circuit_broken": bool(step_res.get("circuit_broken", False)),
                            "effect_status": step_record["effect_status"],
                            "error_code": str(step_res.get("error_code") or "step_failed"),
                            "error": str(step_res.get("error") or step_res.get("message") or f"第 {idx + 1} 步执行失败"),
                            "stopped_at_step": stopped_at,
                            "completed_steps": stopped_at,
                            "total_steps": len(steps),
                            "evidence": evidence,
                        }
                        if step_res.get("takeover_reason"):
                            out["takeover_reason"] = step_res["takeover_reason"]
                        if step_res.get("confirmation_token"):
                            out["confirmation_token"] = step_res["confirmation_token"]
                            out["expires_in_s"] = step_res.get("expires_in_s", int(self._confirmation_ttl_s))
                            out["action_summary"] = step_res.get("action_summary", "")
                        if step_res.get("status") == "disambiguation_required" or step_res.get("error_code") == "multiple_windows_matched":
                            out["status"] = "disambiguation_required"
                            out["query"] = step_res.get("query", "")
                            out["candidates"] = list(step_res.get("candidates") or [])
                            out["selection_token"] = str(step_res.get("selection_token") or "")
                            out["expires_in_s"] = int(step_res.get("expires_in_s") or self._selection_ttl_s)
                        if step_res.get("stale_reason"):
                            out["stale_reason"] = step_res["stale_reason"]
                        return out

                    # A launch or layout change has no safe mapping onto the old frame.
                    # Explicit focus is different: _send_once already checked the new HWND.
                    if (act in ("open_app", "open_url", "web_search", "close_window", "window_action")
                            or (task.frame and task.frame.get("scope") == "window" and task.focus is not None
                                and task.focus != task.frame.get("hwnd"))):
                        task.needs_observation = True
                    denied = task.check_result()
                    if denied:
                        return stopped(denied)

                settle_info: Optional[Dict[str, Any]] = None
                if had_visual_action and self._wait_for_screen_settle is not None:
                    eff_quiet_ms = DEFAULT_ACT_SETTLE_QUIET_MS if quiet_ms is None else max(50, int(quiet_ms))
                    eff_max_settle_ms = (
                        DEFAULT_ACT_SETTLE_MAX_MS
                        if max_settle_ms is None
                        else max(eff_quiet_ms, int(max_settle_ms))
                    )
                    try:
                        settle_info = self._wait_for_screen_settle(
                            quiet_ms=eff_quiet_ms,
                            max_settle_ms=eff_max_settle_ms,
                        )
                    except Exception:
                        settle_info = None
                    denied = task.check_result()
                    if denied:
                        return stopped(denied)
                self._record_event(
                    tool="desktop_act",
                    status="executed",
                    risk_level="low",
                    summary=f"批量连招已完成（{len(evidence)}/{len(steps)} 步）",
                    detail={"completed_steps": len(evidence), "total_steps": len(steps)},
                )
                return {
                    "ok": True,
                    "completed_steps": len(evidence),
                    "total_steps": len(steps),
                    "paused_by_user": False,
                    "stale_target": False,
                    "evidence": evidence,
                    "settle": settle_info,
                    "effect_status": "SUCCESS" if evidence and all(s["effect_status"] == "SUCCESS" for s in evidence) else "UNKNOWN",
                }
            finally:
                with self._state_lock:
                    self._desktop_act_active = False
                    if self._active_observation is not None:
                        self._active_observation.finish()
                        self._active_observation = None
                if self._on_act_state_change is not None:
                    try:
                        self._on_act_state_change(False)
                    except Exception:
                        pass

        with self.bind_task(task):
            return self._run_guarded("desktop_act", "low", _exec)

    # ── Arch E2: Cerebellum Fast-Track Atomic Action (`quick_desktop_action`) ────

    def _is_meta_fresh(self, meta: Optional[Dict[str, Any]]) -> bool:
        if not isinstance(meta, dict):
            return False
        if _extract_bbox_tuple(meta.get("bbox")) is None:
            return False
        if meta.get("monotonic_ts") is not None:
            try:
                age = time.monotonic() - float(meta["monotonic_ts"])
                return math.isfinite(age) and (-5.0 <= age <= self._capture_meta_max_age_s)
            except (TypeError, ValueError):
                return False
        return False

    def _check_sensitive_foreground_for_quick_action(self, action_name: str) -> Optional[Dict[str, Any]]:
        """Block current-window quick actions (`hotkey`/`scroll`/`annotate`/`click`) when a sensitive window is active."""
        sensitive_kws = list(self._current_sensitive_keywords()) + list(LIVE_VISION_EXTRA_SENSITIVE_KEYWORDS)
        fg = self.get_foreground_business_window()
        if isinstance(fg, dict):
            matched_kw = match_sensitive_window(fg, sensitive_kws)
            if matched_kw is not None:
                self._record_event(
                    tool=QUICK_DESKTOP_ACTION_TOOL_NAME,
                    status="blocked",
                    risk_level="high",
                    summary=f"快轨 {action_name} 命中敏感隐私窗口（{matched_kw}），已拦截",
                    detail={
                        "error_code": "blocked_sensitive_window",
                        "quick_action": action_name,
                        "matched_keyword": matched_kw,
                        "window_title": str(fg.get("title") or ""),
                    },
                )
                return {
                    "ok": False,
                    "blocked": True,
                    "error_code": "blocked_sensitive_window",
                    "matched_keyword": matched_kw,
                    "window_title": str(fg.get("title") or ""),
                    "error": f"当前前台窗口命中敏感隐私黑名单（{matched_kw}），小脑快轨已禁止执行 {action_name}。",
                }
        return None

    def quick_desktop_action(
        self,
        args: Dict[str, Any],
        *,
        live_frame_meta: Optional[Dict[str, Any]] = None,
        live_patch_comparator: Optional[Callable[..., Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Arch E2 Cerebellum fast-track executor (<1s) reusing 100% of `desktop_actions` safety red lines."""
        params = args if isinstance(args, dict) else {}
        action = str(params.get("action") or "").strip().lower()
        if action not in QUICK_DESKTOP_SUPPORTED_ACTIONS:
            self._record_event(
                tool=QUICK_DESKTOP_ACTION_TOOL_NAME,
                status="blocked",
                risk_level="low",
                summary=f"不支持的快轨动作：{action or '(empty)'}",
                detail={"error_code": "unsupported_quick_action", "quick_action": action},
            )
            return {
                "ok": False,
                "blocked": True,
                "fast_track": True,
                "quick_action": action,
                "bypassed_vision_model": True,
                "error_code": "unsupported_quick_action",
                "error": f"小脑快轨不支持动作「{action}」，仅支持：{', '.join(QUICK_DESKTOP_SUPPORTED_ACTIONS)}。",
            }

        with self._state_lock:
            enabled = bool(self.desktop_control_enabled)
            stopped_flag = bool(self._abort_flag.is_set())
        if not enabled:
            self._record_event(
                tool=QUICK_DESKTOP_ACTION_TOOL_NAME,
                status="blocked",
                risk_level="low",
                summary=f"桌面控制总开关关闭，快轨拦截：{action}",
                detail={"error_code": "desktop_control_disabled", "quick_action": action},
            )
            return {
                "ok": False,
                "blocked": True,
                "fast_track": True,
                "quick_action": action,
                "bypassed_vision_model": True,
                "error_code": "desktop_control_disabled",
                "error": "桌面控制总开关已关闭，已拦截小脑快轨动作。",
            }
        if stopped_flag:
            self._record_event(
                tool=QUICK_DESKTOP_ACTION_TOOL_NAME,
                status="emergency_stopped",
                risk_level="high",
                summary=f"急停状态生效，快轨拦截：{action}",
                detail={"error_code": "emergency_stopped", "quick_action": action},
            )
            return {
                "ok": False,
                "blocked": True,
                "aborted": True,
                "emergency_stopped": True,
                "fast_track": True,
                "quick_action": action,
                "bypassed_vision_model": True,
                "error_code": "emergency_stopped",
                "error": "当前处于桌面急停状态，已拦截小脑快轨动作。",
            }

        coord_free = action in ("open_app", "focus_window", "close_window", "web_search", "annotate")
        task = self.current_task
        if task is not None:
            denied = task.check(require_focus=not coord_free, require_pointer_still=not coord_free)
            if denied:
                return {
                    **denied,
                    "blocked": True,
                    "fast_track": True,
                    "quick_action": action,
                    "bypassed_vision_model": True,
                }

        # Select freshest visual frame metadata (E1 Live vision stream vs standalone look_at_screen)
        screen_meta = self._resolve_fresh_capture_meta()
        live_meta_ok = self._is_meta_fresh(live_frame_meta)
        eff_meta: Optional[Dict[str, Any]] = screen_meta
        eff_patch_cmp: Optional[Callable[..., Dict[str, Any]]] = self._compare_patch_at
        if live_meta_ok and isinstance(live_frame_meta, dict):
            live_ts = float(live_frame_meta.get("monotonic_ts") or 0.0)
            scr_ts = float((screen_meta or {}).get("monotonic_ts") or -1.0)
            if screen_meta is None or live_ts >= scr_ts:
                eff_meta = live_frame_meta
                if live_patch_comparator is not None:
                    eff_patch_cmp = live_patch_comparator

        req_scope = str(params.get("scope") or "").strip().lower()
        eff_scope = req_scope if req_scope in CLICK_SCOPES else str((eff_meta or {}).get("scope") or "window").strip().lower()
        if eff_scope not in CLICK_SCOPES:
            eff_scope = "window"
        eff_bbox: Optional[Tuple[int, int, int, int]] = None
        if isinstance(eff_meta, dict) and str(eff_meta.get("scope") or "").strip().lower() == eff_scope:
            eff_bbox = _extract_bbox_tuple(eff_meta.get("bbox"))

        res: Dict[str, Any]
        if action == "open_app":
            app_name = str(params.get("target") or params.get("app_name") or "").strip()
            res = self.desktop_open_app(app_name)
        elif action == "focus_window":
            query = str(params.get("target") or params.get("query") or "").strip()
            res = self.desktop_focus_window(
                query,
                hwnd=params.get("hwnd"),
                window_index=params.get("window_index"),
                selection_token=str(params.get("selection_token") or ""),
            )
        elif action == "close_window":
            query = str(params.get("target") or params.get("query") or "").strip()
            res = self.desktop_close_window(
                query,
                confirmed=bool(params.get("confirmed", False)),
                confirmation_token=str(params.get("confirmation_token") or ""),
                hwnd=params.get("hwnd"),
                window_index=params.get("window_index"),
                selection_token=str(params.get("selection_token") or ""),
                explicit_user_request=True,
                count=params.get("count"),
            )
        elif action == "web_search":
            query = str(params.get("target") or params.get("query") or "").strip()
            engine = str(params.get("engine") or "google").strip()
            res = self.desktop_web_search(query, engine=engine)
        elif action == "scroll":
            sens_err = self._check_sensitive_foreground_for_quick_action("scroll")
            if sens_err is not None:
                res = sens_err
            else:
                step: Dict[str, Any] = {"action": "scroll", "scope": eff_scope}
                if params.get("delta") is not None:
                    step["delta"] = params.get("delta")
                elif params.get("clicks") is not None:
                    step["clicks"] = params.get("clicks")
                else:
                    step["direction"] = str(params.get("direction") or params.get("target") or "down").strip().lower()
                    if params.get("amount") is not None:
                        step["amount"] = params.get("amount")
                if params.get("x") is not None or params.get("x_norm") is not None:
                    step["x_norm"] = params.get("x") if "x" in params else params.get("x_norm")
                if params.get("y") is not None or params.get("y_norm") is not None:
                    step["y_norm"] = params.get("y") if "y" in params else params.get("y_norm")
                act_res = self.desktop_act(
                    [step],
                    explicit_bbox=eff_bbox,
                    explicit_scope=eff_scope if eff_bbox is not None else None,
                    quiet_ms=50,
                    max_settle_ms=150,
                )
                res = dict(act_res)
                if res.get("ok") and isinstance(res.get("evidence"), list) and res["evidence"]:
                    ev0 = res["evidence"][0]
                    if isinstance(ev0, dict):
                        for k in ("delta", "x", "y", "scope", "bbox", "bbox_source"):
                            if k in ev0 and k not in res:
                                res[k] = ev0[k]
        elif action == "hotkey":
            sens_err = self._check_sensitive_foreground_for_quick_action("hotkey")
            if sens_err is not None:
                res = sens_err
            else:
                raw_keys = params.get("target") if params.get("target") is not None else params.get("keys")
                parsed_hk = normalize_and_validate_hotkey(raw_keys)
                if parsed_hk.get("ok") and str(parsed_hk.get("canonical") or "") not in QUICK_SAFE_HOTKEYS:
                    canon_hk = str(parsed_hk.get("canonical") or "")
                    self._record_event(
                        tool=QUICK_DESKTOP_ACTION_TOOL_NAME,
                        status="blocked",
                        risk_level="high",
                        summary=f"快轨拦截整窗关闭快捷键：{canon_hk}",
                        detail={"error_code": "dangerous_hotkey_blocked", "keys": canon_hk},
                    )
                    res = {
                        "ok": False,
                        "blocked": True,
                        "error_code": "dangerous_hotkey_blocked",
                        "keys": canon_hk,
                        "error": f"小脑快轨禁止发送 {canon_hk}；如需关闭窗口请使用 close_window。",
                    }
                else:
                    res = self.desktop_hotkey(raw_keys)
        elif action == "annotate":
            raw_kind = str(
                params.get("kind")
                or params.get("annotate_action")
                or params.get("sub_action")
                or "circle"
            ).strip().lower()
            ann_map = {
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
            }
            prim_act = ann_map.get(raw_kind)
            if not prim_act:
                res = {
                    "ok": False,
                    "blocked": True,
                    "error_code": "unsupported_annotate_kind",
                    "error": f"不支持的标注类型「{raw_kind}」，可选：circle/box/arrow/path/text/clear。",
                }
            else:
                sens_err = None if prim_act == "annotate_clear" else self._check_sensitive_foreground_for_quick_action("annotate")
                if sens_err is not None:
                    res = sens_err
                else:
                    step = {
                        "action": prim_act,
                        "scope": eff_scope,
                        "color": str(params.get("color") or "violet"),
                        "stay": params.get("stay") or "long",
                        "size": params.get("size") or "normal",
                    }
                    ann_text = str(params.get("text") or "").strip()
                    if not ann_text and prim_act == "annotate_text":
                        ann_text = str(params.get("target") or "").strip()
                    if prim_act != "annotate_text":
                        from screen_annotate import sanitize_graphic_annotation_text

                        ann_text = sanitize_graphic_annotation_text(ann_text)
                    if ann_text:
                        step["text"] = ann_text
                    if prim_act == "annotate_circle":
                        if "cx" in params or "x" in params or "x_norm" in params:
                            step["cx"] = params.get("cx", params.get("x", params.get("x_norm")))
                        if "cy" in params or "y" in params or "y_norm" in params:
                            step["cy"] = params.get("cy", params.get("y", params.get("y_norm")))
                        step["radius"] = params.get("radius", params.get("r", 60))
                        for k in ("x1", "y1", "x2", "y2"):
                            if k in params:
                                step[k] = params[k]
                    elif prim_act in ("annotate_box", "annotate_arrow"):
                        step["x1"] = params.get("x1", params.get("x", params.get("x1_norm")))
                        step["y1"] = params.get("y1", params.get("y", params.get("y1_norm")))
                        if "x2" in params or "x2_norm" in params:
                            step["x2"] = params.get("x2", params.get("x2_norm"))
                        if "y2" in params or "y2_norm" in params:
                            step["y2"] = params.get("y2", params.get("y2_norm"))
                    elif prim_act == "annotate_path":
                        step["points"] = params.get("points") or []
                    elif prim_act == "annotate_text":
                        step["x"] = params.get("x", params.get("x1", params.get("x_norm")))
                        step["y"] = params.get("y", params.get("y1", params.get("y_norm")))
                        if "plate" in params and params.get("plate") is not None:
                            step["plate"] = params.get("plate")
                    elif prim_act == "annotate_clear":
                        clear_id = str(params.get("id") or params.get("ann_id") or params.get("target") or "").strip()
                        if clear_id:
                            step["id"] = clear_id
                    act_res = self.desktop_act(
                        [step],
                        explicit_bbox=eff_bbox,
                        explicit_scope=eff_scope if eff_bbox is not None else None,
                    )
                    res = dict(act_res)
                    if isinstance(res.get("evidence"), list) and res["evidence"]:
                        ev0 = res["evidence"][0]
                        if isinstance(ev0, dict):
                            for k in ("id", "kind", "color", "stay", "text", "cleared_count", "active_count", "points_px"):
                                if k in ev0 and k not in res:
                                    res[k] = ev0[k]
        else:  # click
            sens_err = self._check_sensitive_foreground_for_quick_action("click")
            if sens_err is not None:
                res = sens_err
            else:
                x_val = params.get("x") if "x" in params else params.get("x_norm")
                y_val = params.get("y") if "y" in params else params.get("y_norm")
                btn = str(params.get("kind") or params.get("button") or "left").strip().lower()
                reason = str(params.get("target") or params.get("reason") or "").strip()
                takeover_chk = (
                    (lambda: self._check_human_takeover(
                        lambda: bool(self._abort_flag.is_set()) or (task is not None and task.aborted()),
                        baseline_input_tick=task.tick,
                        baseline_cursor=task.cursor,
                    ))
                    if task is not None
                    else None
                )
                res = self.desktop_click(
                    x_val,
                    y_val,
                    scope=eff_scope,
                    button=btn,
                    reason=reason,
                    high_risk=bool(params.get("high_risk", False)),
                    confirmed=bool(params.get("confirmed", False)),
                    confirmation_token=str(params.get("confirmation_token") or ""),
                    explicit_bbox=eff_bbox,
                    explicit_scope=eff_scope if eff_bbox is not None else None,
                    human_takeover_checker=takeover_chk,
                    frame_meta=eff_meta,
                    patch_comparator=eff_patch_cmp,
                )

        out = dict(res) if isinstance(res, dict) else {"ok": False, "error_code": "invalid_receipt"}
        out["fast_track"] = True
        out["quick_action"] = action
        out["bypassed_vision_model"] = True
        return out

    # ── Unified Tool Dispatcher for Gemini Live ──────────────────────────────────

    def handle_tool_call(self, name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        params = args if isinstance(args, dict) else {}
        if name == QUICK_DESKTOP_ACTION_TOOL_NAME:
            return self.quick_desktop_action(params)
        if name == "desktop_open_app":
            return self.desktop_open_app(str(params.get("app_name") or ""))
        if name == "desktop_list_windows":
            return self.desktop_list_windows(str(params.get("filter_text") or ""))
        if name == "desktop_focus_window":
            return self.desktop_focus_window(
                str(params.get("query") or ""),
                hwnd=params.get("hwnd"),
                window_index=params.get("window_index"),
                selection_token=str(params.get("selection_token") or ""),
            )
        if name == "desktop_window_action":
            return self.desktop_window_action(
                str(params.get("action") or ""),
                str(params.get("query") or ""),
                scale=params.get("scale"),
                width_pct=params.get("width_pct"),
                height_pct=params.get("height_pct"),
                hwnd=params.get("hwnd"),
                window_index=params.get("window_index"),
                selection_token=str(params.get("selection_token") or ""),
            )
        if name == "desktop_web_search":
            return self.desktop_web_search(
                str(params.get("query") or ""),
                str(params.get("engine") or "google"),
            )
        if name == "desktop_type_text":
            return self.desktop_type_text(
                str(params.get("text") or ""),
                target_window=str(params.get("target_window") or ""),
                press_enter=bool(params.get("press_enter", False)),
                clear_first=bool(params.get("clear_first", False)),
                confirmed=bool(params.get("confirmed", False)),
                confirmation_token=str(params.get("confirmation_token") or ""),
            )
        if name == "desktop_close_window":
            return self.desktop_close_window(
                str(params.get("query") or ""),
                confirmed=bool(params.get("confirmed", False)),
                confirmation_token=str(params.get("confirmation_token") or ""),
                hwnd=params.get("hwnd"),
                window_index=params.get("window_index"),
                selection_token=str(params.get("selection_token") or ""),
            )
        if name == "desktop_click":
            return self.desktop_click(
                params.get("x_norm"),
                params.get("y_norm"),
                scope=str(params.get("scope") or "window"),
                button=str(params.get("button") or "left"),
                reason=str(params.get("reason") or ""),
                high_risk=bool(params.get("high_risk", False)),
                confirmed=bool(params.get("confirmed", False)),
                confirmation_token=str(params.get("confirmation_token") or ""),
            )
        if name == "desktop_hotkey":
            return self.desktop_hotkey(params.get("keys"))
        if name == "desktop_act":
            return self.desktop_act(params.get("steps"))
        return {"ok": False, "error_code": "unknown_desktop_tool", "error": f"未知桌面工具：{name}"}
