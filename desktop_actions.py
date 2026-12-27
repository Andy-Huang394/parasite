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

from collections import deque
import ctypes
from ctypes import wintypes
from dataclasses import dataclass, field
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
    _win32_inspect_hwnd,
    ensure_dpi_awareness,
    enumerate_windows_z_order_win32,
    get_last_capture_meta as get_standalone_last_capture_meta,
    get_virtual_screen_rect_win32,
    match_sensitive_window,
    select_target_business_window,
)


DESKTOP_CONTROL_VERSION = 40
CONFIRMATION_TOKEN_TTL_S = 30.0
DEFAULT_MAX_CLICK_STEPS = 5
DEFAULT_MAX_ACT_STEPS = 12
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
    "annotate",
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
}

SAFE_HOTKEY_NAMES: Tuple[str, ...] = tuple(SAFE_HOTKEY_SPECS.keys())

# Explicitly blocked dangerous system / destructive shortcuts
DANGEROUS_HOTKEYS = frozenset(
    {
        "alt+f4",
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
        "alt+tab",
        "alt+esc",
        "ctrl+w",
        "ctrl+q",
        "ctrl+shift+q",
    }
)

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
)

_WINDOW_ACTION_LABELS: Dict[str, str] = {
    "minimize": "最小化",
    "maximize": "最大化",
    "restore": "还原",
    "snap_left": "左半屏",
    "snap_right": "右半屏",
    "center": "屏幕居中",
    "show_desktop": "显示桌面",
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
        "start",
        "开始",
        "任务栏",
        "desktop",
        "桌面",
    }
)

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
        "aliases": ("edge", "msedge", "microsoft edge", "微软浏览器", "浏览器"),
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
    "cursor": ("cursor",),
    "qq": ("qq", "腾讯qq"),
    "腾讯qq": ("qq", "腾讯qq"),
    "obsidian": ("obsidian",),
    "notion": ("notion",),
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
                "【低风险直做】通用窗口布局与状态操控工具：支持最小化（minimize）、最大化（maximize）、"
                "还原（restore）、左半屏（snap_left）、右半屏（snap_right）、屏幕居中（center）与显示桌面（show_desktop）。"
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
                        ],
                        "description": "要执行的窗口动作：minimize/maximize/restore/snap_left/snap_right/center/show_desktop。",
                    },
                    "query": {
                        "type": "STRING",
                        "description": "可选的目标窗口标题或进程名关键词（如 QQ音乐、Chrome、微信）；留空则自动选择最靠前的非 parasite 业务窗口，show_desktop 时无需填写。",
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
                "支持导航与编辑键：ctrl+f / ctrl+l / ctrl+a / ctrl+c / ctrl+v / ctrl+z / enter / esc / tab / space / "
                "backspace / up / down / left / right / pageup / pagedown。"
                "显式拒绝 alt+f4 / win+r / win+l / ctrl+alt+del / ctrl+shift+esc / shift+delete 等危险系统组合键。"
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
                "open_app / focus_window / window_action / annotate / wait。"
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
                                "annotate_action": {"type": "STRING", "description": "annotate 具体动作（draw_box/draw_arrow/label/clear）。"},
                                "color": {"type": "STRING", "description": "annotate 颜色。"},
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
    if title in PROTECTED_SHELL_TITLES:
        return True
    if proc == "explorer.exe" and (not title or title in PROTECTED_SHELL_TITLES or cls in PROTECTED_SHELL_CLASSES):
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


def _score_window_match(win: Dict[str, Any], query: str) -> int:
    q = (query or "").strip().lower()
    if not q:
        return 0
    title = str(win.get("title") or "").strip().lower()
    proc = str(win.get("process_name") or "").strip().lower()
    proc_stem = proc[:-4] if proc.endswith(".exe") else proc

    candidates = [q]
    if q in WINDOW_QUERY_ALIASES:
        candidates.extend(WINDOW_QUERY_ALIASES[q])
    else:
        for k, vals in WINDOW_QUERY_ALIASES.items():
            if q == k or q in vals:
                candidates.extend(vals)
                candidates.append(k)
                break

    best = 0
    for term in dict.fromkeys(candidates):
        if not term:
            continue
        if title == term or proc == term or proc_stem == term:
            best = max(best, 100)
        elif proc_stem.startswith(term) or title.startswith(term):
            best = max(best, 80)
        elif term in title:
            best = max(best, 65)
        elif term in proc:
            best = max(best, 55)
    return best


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
    parts = [p.strip().lower() for p in re.split(r"[\+\s]+", raw) if p.strip()]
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


def find_best_matching_window(
    windows: Sequence[Dict[str, Any]],
    query: str,
    *,
    skip_shell: bool = True,
) -> Optional[Dict[str, Any]]:
    """Fuzzy-match top-level window by title or process_name."""
    scored: List[Tuple[int, int, Dict[str, Any]]] = []
    for idx, win in enumerate(windows):
        if not isinstance(win, dict):
            continue
        if skip_shell and is_protected_shell_window(win):
            continue
        score = _score_window_match(win, query)
        if score > 0:
            scored.append((score, -idx, win))
    if not scored:
        return None
    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return dict(scored[0][2])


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

    def window_at_point(self, x: int, y: int) -> Optional[Dict[str, Any]]:
        return None


# ── Real Windows ctypes / Win32 Executor ─────────────────────────────────────────

if os.name == "nt":
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _SW_MAXIMIZE = 3
    _SW_SHOW = 5
    _SW_MINIMIZE = 6
    _SW_RESTORE = 9
    _WM_CLOSE = 0x0010
    _WM_SYSCOMMAND = 0x0112
    _SC_MINIMIZE = 0xF020
    _MONITOR_DEFAULTTONEAREST = 2
    _SWP_NOZORDER = 0x0004
    _SWP_SHOWWINDOW = 0x0040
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
    _VK_LBUTTON = 0x01
    _VK_RBUTTON = 0x02
    _VK_ESCAPE = 0x1B
    _VK_CONTROL = 0x11
    _VK_A = 0x41
    _VK_V = 0x56
    _VK_RETURN = 0x0D

    class _LASTINPUTINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]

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
    _user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(_MONITORINFO)]
    _user32.GetMonitorInfoW.restype = wintypes.BOOL
    _user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(_RECT)]
    _user32.GetWindowRect.restype = wintypes.BOOL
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


class Win32DesktopExecutor:
    """Real Windows stdlib-only desktop executor (`ctypes` Win32 + `webbrowser` + `winreg`)."""

    _SHORTCUT_IGNORE_TOKENS = ("卸载", "uninstall", "uninst", "修复", "repair", "readme", "帮助")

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

    def open_app(self, app_name: str, *, is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "动作已被急停中止。"}
        resolved = self.resolve_app_target(app_name)
        if resolved is None:
            return {
                "ok": False,
                "error_code": "app_not_found",
                "error": f"未在本机常用应用列表、App Paths 或开始菜单中找到「{app_name}」。",
            }
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "动作已被急停中止。"}
        kind = resolved["kind"]
        target = resolved["target"]
        try:
            if kind == "exe":
                # Strict shell=False launch
                creation_flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                proc = subprocess.Popen(
                    [target],
                    shell=False,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=creation_flags,
                )
                return {
                    "ok": True,
                    "app_name": resolved["display_name"],
                    "canonical": resolved["canonical"],
                    "resolved_path": target,
                    "source": resolved["source"],
                    "pid": proc.pid,
                }
            if kind in ("uri", "shortcut"):
                os.startfile(target)  # type: ignore[attr-defined]
                return {
                    "ok": True,
                    "app_name": resolved["display_name"],
                    "canonical": resolved["canonical"],
                    "resolved_path": target,
                    "source": resolved["source"],
                }
            return {"ok": False, "error_code": "unsupported_target", "error": f"不支持的启动目标类型：{kind}"}
        except Exception as exc:
            return {"ok": False, "error_code": "launch_failed", "error": f"启动应用失败：{exc}"}

    @staticmethod
    def _query_process_name(pid: int) -> str:
        if os.name != "nt" or not pid:
            return ""
        handle = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return ""
        try:
            buf_len = wintypes.DWORD(512)
            buf = ctypes.create_unicode_buffer(512)
            ok = _kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(buf_len))
            if ok and buf.value:
                return Path(buf.value).name
            return ""
        finally:
            _kernel32.CloseHandle(handle)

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
                entry = {
                    "hwnd": int(hwnd),
                    "title": title,
                    "process_name": proc_name,
                    "class_name": cls_name,
                    "pid": pid,
                    "minimized": minimized,
                    "maximized": maximized,
                }
                if is_protected_shell_window(entry):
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
    ) -> Dict[str, Any]:
        if os.name != "nt" and user32_api is None:
            return {"ok": False, "error_code": "unsupported_os", "error": "仅支持 Windows 桌面。"}
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "动作已被急停中止。"}
        api = user32_api if user32_api is not None else _user32
        hwnd_i = int(hwnd)
        title = str(window_info.get("title") or "")
        proc_name = str(window_info.get("process_name") or "")

        try:
            if action == "minimize":
                api.ShowWindow(hwnd_i, _SW_MINIMIZE)
                fallback_used = False
                method = "SW_MINIMIZE"
                still_visible = bool(api.IsWindowVisible(hwnd_i))
                is_min = bool(api.IsIconic(hwnd_i))
                if still_visible and not is_min:
                    if settle_delay_s > 0:
                        time.sleep(settle_delay_s)
                    still_visible = bool(api.IsWindowVisible(hwnd_i))
                    is_min = bool(api.IsIconic(hwnd_i))
                    if still_visible and not is_min:
                        api.PostMessageW(hwnd_i, _WM_SYSCOMMAND, _SC_MINIMIZE, 0)
                        fallback_used = True
                        method = "SW_MINIMIZE+WM_SYSCOMMAND_SC_MINIMIZE"
                return {
                    "ok": True,
                    "action": "minimize",
                    "hwnd": hwnd_i,
                    "title": title,
                    "process_name": proc_name,
                    "method": method,
                    "fallback_used": fallback_used,
                }

            if action == "maximize":
                if api.IsIconic(hwnd_i):
                    api.ShowWindow(hwnd_i, _SW_RESTORE)
                api.ShowWindow(hwnd_i, _SW_MAXIMIZE)
                return {
                    "ok": True,
                    "action": "maximize",
                    "hwnd": hwnd_i,
                    "title": title,
                    "process_name": proc_name,
                    "method": "SW_MAXIMIZE",
                }

            if action == "restore":
                api.ShowWindow(hwnd_i, _SW_RESTORE)
                return {
                    "ok": True,
                    "action": "restore",
                    "hwnd": hwnd_i,
                    "title": title,
                    "process_name": proc_name,
                    "method": "SW_RESTORE",
                }

            if action in ("snap_left", "snap_right", "center"):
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

                was_maximized = bool(api.IsZoomed(hwnd_i))
                was_minimized = bool(api.IsIconic(hwnd_i))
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
                ok = bool(api.SetWindowPos(hwnd_i, 0, x, y, w, h, _SWP_NOZORDER | _SWP_SHOWWINDOW))
                if not ok:
                    return {"ok": False, "error_code": "set_window_pos_failed", "error": "调整窗口位置与尺寸失败。"}
                return {
                    "ok": True,
                    "action": action,
                    "hwnd": hwnd_i,
                    "title": title,
                    "process_name": proc_name,
                    "method": "SetWindowPos",
                    "restored_from_maximized": was_maximized,
                    "work_area": list(work_area),
                    "rect": {"x": x, "y": y, "width": w, "height": h},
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

        had_prev, prev_text = self._get_clipboard_text()
        if not self._set_clipboard_text(text):
            return {"ok": False, "error_code": "clipboard_busy", "error": "剪贴板被占用，无法写入文本。"}

        restored_clip = False
        try:
            if is_aborted():
                return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "动作已被急停中止。"}
            if clear_first:
                self._send_key_combo(
                    [
                        (_VK_CONTROL, 0),
                        (_VK_A, 0),
                        (_VK_A, _KEYEVENTF_KEYUP),
                        (_VK_CONTROL, _KEYEVENTF_KEYUP),
                    ]
                )
                time.sleep(0.03)
                if is_aborted():
                    return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "动作已被急停中止。"}
            self._send_key_combo(
                [
                    (_VK_CONTROL, 0),
                    (_VK_V, 0),
                    (_VK_V, _KEYEVENTF_KEYUP),
                    (_VK_CONTROL, _KEYEVENTF_KEYUP),
                ]
            )
            time.sleep(0.06)
            if press_enter and not is_aborted():
                self._send_key_combo([(_VK_RETURN, 0), (_VK_RETURN, _KEYEVENTF_KEYUP)])
                time.sleep(0.04)
            return {
                "ok": True,
                "chars": len(text),
                "clear_first": bool(clear_first),
                "press_enter": bool(press_enter),
                "target_window": target_window.get("title") if isinstance(target_window, dict) else "",
                "clipboard_restored": True,
            }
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

    def is_user_input_active(self) -> Tuple[bool, str]:
        if os.name != "nt":
            return False, ""
        if _user32.GetAsyncKeyState(_VK_ESCAPE) & 0x8000:
            return True, "user_escape_pressed"
        if _user32.GetAsyncKeyState(_VK_LBUTTON) & 0x8000:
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
        is_aborted: Callable[[], bool],
    ) -> Dict[str, Any]:
        if os.name != "nt":
            return {"ok": False, "error_code": "unsupported_os", "error": "仅支持 Windows 桌面。"}
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "动作已被急停中止。"}
        ensure_dpi_awareness()
        px, py = int(x), int(y)
        orig_cursor = self.get_cursor_pos()
        cursor_restored = False
        try:
            if not _user32.SetCursorPos(px, py):
                return {"ok": False, "error_code": "set_cursor_failed", "error": "移动鼠标光标到目标位置失败。"}
            if is_aborted():
                return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "动作已被急停中止。"}
            if button == "right":
                sent = self._send_mouse_flags([_MOUSEEVENTF_RIGHTDOWN, _MOUSEEVENTF_RIGHTUP])
            elif button == "double":
                sent1 = self._send_mouse_flags([_MOUSEEVENTF_LEFTDOWN, _MOUSEEVENTF_LEFTUP])
                time.sleep(0.025)
                if is_aborted():
                    return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "动作已被急停中止。"}
                sent2 = self._send_mouse_flags([_MOUSEEVENTF_LEFTDOWN, _MOUSEEVENTF_LEFTUP])
                sent = sent1 + sent2
            else:
                sent = self._send_mouse_flags([_MOUSEEVENTF_LEFTDOWN, _MOUSEEVENTF_LEFTUP])
            if sent <= 0:
                return {"ok": False, "error_code": "send_input_failed", "error": "发送鼠标点击事件失败。"}
            # Pointer Lease: brief settle then restore original cursor position immediately
            if orig_cursor is not None:
                time.sleep(0.005)
                cursor_restored = self.set_cursor_pos(orig_cursor[0], orig_cursor[1])
            return {
                "ok": True,
                "x": px,
                "y": py,
                "button": button,
                "events_sent": sent,
                "cursor_restored": cursor_restored,
                "original_cursor": list(orig_cursor) if orig_cursor is not None else None,
                "method": "SetCursorPos+SendInput+PointerLease",
            }
        except Exception as exc:
            return {"ok": False, "error_code": "click_failed", "error": f"鼠标点击执行失败：{exc}"}
        finally:
            if orig_cursor is not None and not cursor_restored:
                try:
                    self.set_cursor_pos(orig_cursor[0], orig_cursor[1])
                except Exception:
                    pass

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
        if os.name != "nt":
            return {"ok": False, "error_code": "unsupported_os", "error": "仅支持 Windows 桌面。"}
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "动作已被急停中止。"}
        ensure_dpi_awareness()
        sx, sy, ex, ey = int(x1), int(y1), int(x2), int(y2)
        dur_s = max(0.04, min(1.5, float(duration_ms) / 1000.0))
        steps = max(4, min(24, int(round(dur_s / 0.016))))
        orig_cursor = self.get_cursor_pos()
        down_sent = False
        cursor_restored = False
        try:
            if not _user32.SetCursorPos(sx, sy):
                return {"ok": False, "error_code": "set_cursor_failed", "error": "移动鼠标到拖拽起点失败。"}
            time.sleep(0.01)
            if self._send_mouse_flags([_MOUSEEVENTF_LEFTDOWN]) <= 0:
                return {"ok": False, "error_code": "send_input_failed", "error": "发送鼠标按下事件失败。"}
            down_sent = True
            for i in range(1, steps + 1):
                if is_aborted():
                    return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "拖拽已急停中止。"}
                frac = i / float(steps)
                cx = int(round(sx + (ex - sx) * frac))
                cy = int(round(sy + (ey - sy) * frac))
                _user32.SetCursorPos(cx, cy)
                time.sleep(dur_s / float(steps))
            self._send_mouse_flags([_MOUSEEVENTF_LEFTUP])
            down_sent = False
            if orig_cursor is not None:
                time.sleep(0.005)
                cursor_restored = self.set_cursor_pos(orig_cursor[0], orig_cursor[1])
            return {
                "ok": True,
                "x1": sx,
                "y1": sy,
                "x2": ex,
                "y2": ey,
                "cursor_restored": cursor_restored,
                "original_cursor": list(orig_cursor) if orig_cursor is not None else None,
                "method": "SetCursorPos+SendInput+Drag",
            }
        except Exception as exc:
            return {"ok": False, "error_code": "drag_failed", "error": f"鼠标拖拽执行失败：{exc}"}
        finally:
            if down_sent:
                try:
                    self._send_mouse_flags([_MOUSEEVENTF_LEFTUP])
                except Exception:
                    pass
            if orig_cursor is not None and not cursor_restored:
                try:
                    self.set_cursor_pos(orig_cursor[0], orig_cursor[1])
                except Exception:
                    pass

    def scroll_at(
        self,
        x: Optional[int],
        y: Optional[int],
        delta: int,
        *,
        is_aborted: Callable[[], bool],
    ) -> Dict[str, Any]:
        if os.name != "nt":
            return {"ok": False, "error_code": "unsupported_os", "error": "仅支持 Windows 桌面。"}
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "动作已被急停中止。"}
        ensure_dpi_awareness()
        wheel_delta = int(delta)
        orig_cursor = self.get_cursor_pos()
        moved = False
        cursor_restored = False
        try:
            if x is not None and y is not None:
                if _user32.SetCursorPos(int(x), int(y)):
                    moved = True
                    time.sleep(0.005)
            sent = self._send_mouse_flags([_MOUSEEVENTF_WHEEL], mouse_data=wheel_delta)
            if sent <= 0:
                return {"ok": False, "error_code": "send_input_failed", "error": "发送鼠标滚轮事件失败。"}
            if moved and orig_cursor is not None:
                time.sleep(0.005)
                cursor_restored = self.set_cursor_pos(orig_cursor[0], orig_cursor[1])
            return {
                "ok": True,
                "x": int(x) if x is not None else None,
                "y": int(y) if y is not None else None,
                "delta": wheel_delta,
                "events_sent": sent,
                "cursor_restored": cursor_restored if moved else True,
                "original_cursor": list(orig_cursor) if orig_cursor is not None else None,
                "method": "SendInput+MOUSEEVENTF_WHEEL",
            }
        except Exception as exc:
            return {"ok": False, "error_code": "scroll_failed", "error": f"鼠标滚轮执行失败：{exc}"}
        finally:
            if moved and orig_cursor is not None and not cursor_restored:
                try:
                    self.set_cursor_pos(orig_cursor[0], orig_cursor[1])
                except Exception:
                    pass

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
            if sent <= 0:
                return {"ok": False, "error_code": "send_input_failed", "error": "发送快捷键事件失败。"}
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


class DesktopActionManager:
    """Thread-safe coordinator for desktop Computer Use tools and three-tier safety guardrails."""

    def __init__(
        self,
        *,
        config_path: Optional[Path] = None,
        executor: Optional[DesktopExecutor] = None,
        on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
        confirmation_ttl_s: float = CONFIRMATION_TOKEN_TTL_S,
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
    ):
        self.config_path = Path(config_path) if config_path is not None else None
        self._executor: DesktopExecutor = executor if executor is not None else Win32DesktopExecutor()
        self._on_event = on_event
        self._confirmation_ttl_s = max(0.05, float(confirmation_ttl_s))
        self._self_pid = self_pid
        self._get_last_capture_meta = get_last_capture_meta
        self._sensitive_keywords_provider = sensitive_keywords_provider
        self._default_max_click_steps = max(1, int(max_click_steps))
        self._max_click_steps = self._default_max_click_steps
        self._capture_meta_max_age_s = max(0.5, float(capture_meta_max_age_s))
        self._compare_patch_at = compare_patch_at
        self._wait_for_screen_settle = wait_for_screen_settle
        self._overlay_manager = overlay_manager
        self._human_takeover_detector = human_takeover_detector
        self._patch_mad_threshold = max(1.0, float(patch_mad_threshold))
        self._on_act_state_change = on_act_state_change
        self._turn_click_count: int = 0
        self._desktop_act_active: bool = False

        self._state_lock = threading.RLock()
        self._exec_lock = threading.Lock()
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

        self._pending_tokens: Dict[str, PendingConfirmation] = {}
        self._audit_log: Deque[Dict[str, Any]] = deque(maxlen=MAX_AUDIT_LOG)
        self._last_event: Optional[Dict[str, Any]] = None
        self._stats: Dict[str, int] = {
            "executed": 0,
            "blocked": 0,
            "pending_confirmations_issued": 0,
            "confirmed_executions": 0,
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
                    self._pending_tokens.clear()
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

    def reset_turn_click_budget(
        self,
        reason: str = "new_user_turn",
        max_steps: Optional[int] = None,
    ) -> int:
        """Reset the per-turn automatic click step counter.

        When `max_steps` is provided (e.g. `gui_agent.run_goal()` setting `max_steps=12`),
        temporarily elevates/configures the per-task click circuit breaker for this run;
        when omitted (normal user turns), restores the safe default (`self._default_max_click_steps`).
        """
        with self._state_lock:
            prev = self._turn_click_count
            self._turn_click_count = 0
            if max_steps is not None:
                self._max_click_steps = max(1, min(30, int(max_steps)))
            else:
                self._max_click_steps = self._default_max_click_steps
            return prev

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
                if age_mono > self._capture_meta_max_age_s or age_mono < -5.0:
                    return None
            except (TypeError, ValueError):
                return None
        if meta.get("timestamp") is not None:
            try:
                age_wall = time.time() - float(meta["timestamp"])
                has_ts = True
                if age_wall > self._capture_meta_max_age_s or age_wall < -60.0:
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

    def emergency_stop(self, reason: str = "manual_emergency_stop") -> Dict[str, Any]:
        """Set abort flag, immediately clear all pending confirmation tokens, and abort queued actions."""
        with self._state_lock:
            self._abort_epoch += 1
            epoch_now = self._abort_epoch
            self._abort_flag.set()
            cleared_tokens = len(self._pending_tokens)
            self._pending_tokens.clear()
            queued_snapshot = self._queued_actions
            running_tool = self._running_tool
            self._emergency_stop_count += 1
            self._last_emergency_stop_reason = str(reason or "manual_emergency_stop")
            self._last_emergency_stop_at = round(time.time(), 3)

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
            "aborted_queued_actions": queued_snapshot,
            "overlay_cleared": overlay_cleared,
            "desktop_control": self.snapshot(),
        }

    def snapshot(self) -> Dict[str, Any]:
        with self._state_lock:
            self._prune_expired_tokens_locked()
            now = time.monotonic()
            pending = [p.public_dict(now) for p in self._pending_tokens.values()]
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
                "pending_confirmations": pending,
                "pending_confirmation_count": len(pending),
                "turn_click_count": self._turn_click_count,
                "max_click_steps": self._max_click_steps,
                "tools": list(DESKTOP_TOOL_NAMES),
                "last_event": dict(self._last_event) if self._last_event is not None else None,
                "audit_log": list(self._audit_log),
                "stats": dict(self._stats),
            }

    # ── High-Risk Confirmation Token Protocol ────────────────────────────────────

    def _check_or_issue_confirmation(
        self,
        *,
        tool_name: str,
        fingerprint: str,
        summary: str,
        confirmed: bool,
        confirmation_token: str,
        meta: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Return None if approved to proceed; otherwise return a confirmation/rejection payload."""
        with self._state_lock:
            if not self.confirm_high_risk:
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

    def _run_guarded(
        self,
        tool_name: str,
        risk_level: str,
        fn: Callable[[Callable[[], bool]], Dict[str, Any]],
    ) -> Dict[str, Any]:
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
                    if my_epoch != self._abort_epoch:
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
                        return (my_epoch != self._abort_epoch) or (not self.desktop_control_enabled)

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

    # ── Six Desktop Fast-Hand Tool Implementations ───────────────────────────────

    def desktop_open_app(self, app_name: str) -> Dict[str, Any]:
        clean = str(app_name or "").strip()

        def _exec(is_aborted: Callable[[], bool]) -> Dict[str, Any]:
            dangerous, reason = is_dangerous_app_request(clean)
            if dangerous:
                self._record_event(
                    tool="desktop_open_app",
                    status="blocked",
                    risk_level="high",
                    summary=f"已拒绝危险命令：{clean[:60]}",
                    detail={"error_code": "dangerous_command_blocked", "reason": reason},
                )
                return {
                    "ok": False,
                    "blocked": True,
                    "error_code": "dangerous_command_blocked",
                    "error": reason,
                }
            res = self._executor.open_app(clean, is_aborted=is_aborted)
            if res.get("ok"):
                disp = str(res.get("app_name") or clean)
                self._record_event(
                    tool="desktop_open_app",
                    status="executed",
                    risk_level="low",
                    summary=f"已打开应用：{disp}",
                    detail={"app_name": disp, "source": res.get("source", "")},
                )
            elif res.get("aborted"):
                self._record_event(
                    tool="desktop_open_app",
                    status="emergency_stopped",
                    risk_level="low",
                    summary=f"打开应用已急停中止：{clean}",
                )
            else:
                self._record_event(
                    tool="desktop_open_app",
                    status="error",
                    risk_level="low",
                    summary=f"打开应用失败：{clean}（{res.get('error', '')}）",
                    detail={"error_code": res.get("error_code", "open_failed")},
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

    def desktop_focus_window(self, query: str) -> Dict[str, Any]:
        q = str(query or "").strip()

        def _exec(is_aborted: Callable[[], bool]) -> Dict[str, Any]:
            if not q:
                return {"ok": False, "error_code": "empty_query", "error": "窗口名称不能为空。"}
            all_wins = self._executor.list_windows("") or []
            # First check if query specifically matches a protected shell window only
            matched = find_best_matching_window(all_wins, q, skip_shell=True)
            if matched is None:
                shell_match = find_best_matching_window(all_wins, q, skip_shell=False)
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

            res = self._executor.focus_window(int(matched["hwnd"]), matched, is_aborted=is_aborted)
            if res.get("ok"):
                self._record_event(
                    tool="desktop_focus_window",
                    status="executed",
                    risk_level="low",
                    summary=f"已切换窗口：{matched.get('title', q)}",
                    detail={"hwnd": matched.get("hwnd"), "title": matched.get("title"), "process_name": matched.get("process_name")},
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

    def desktop_window_action(self, action: str, query: str = "") -> Dict[str, Any]:
        raw_action = str(action or "").strip()
        q = str(query or "").strip()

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
                    if prot:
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
                    r_min = self._executor.window_action("minimize", int(w.get("hwnd") or 0), w, is_aborted=is_aborted)
                    if r_min.get("aborted"):
                        self._record_event(
                            tool="desktop_window_action",
                            status="emergency_stopped",
                            risk_level="low",
                            summary="显示桌面动作已急停中止",
                        )
                        return r_min
                    if r_min.get("ok"):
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

            if q:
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
                matched = find_best_matching_window(eligible, q, skip_shell=False)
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
                    if isinstance(w, dict) and not is_protected_window_action_target(w, self_pid=self._self_pid)[0]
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

            res = self._executor.window_action(canon_action, int(matched["hwnd"]), matched, is_aborted=is_aborted)
            if res.get("ok"):
                win_title = str(matched.get("title") or q)
                out = {
                    **res,
                    "action": canon_action,
                    "action_label": action_label,
                    "auto_selected_by_z_order": auto_selected,
                }
                self._record_event(
                    tool="desktop_window_action",
                    status="executed",
                    risk_level="low",
                    summary=f"已{action_label}窗口：{win_title}",
                    detail={
                        "action": canon_action,
                        "hwnd": matched.get("hwnd"),
                        "title": win_title,
                        "process_name": matched.get("process_name"),
                        "auto_selected_by_z_order": auto_selected,
                        "method": res.get("method", ""),
                        "fallback_used": bool(res.get("fallback_used", False)),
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

            res = self._executor.open_url(url, is_aborted=is_aborted)
            if res.get("ok"):
                self._record_event(
                    tool="desktop_web_search",
                    status="executed",
                    risk_level="low",
                    summary=f"已在 {eng_label} 搜索：{q[:40]}",
                    detail={"engine": canon_eng, "query": q[:120], "url": url},
                )
                return {"ok": True, "engine": canon_eng, "engine_label": eng_label, "query": q, "url": url}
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

            try:
                res = self._executor.type_text(
                    raw_text,
                    press_enter=do_enter,
                    clear_first=do_clear,
                    target_window=matched_win,
                    is_aborted=is_aborted,
                )
            except TypeError:
                res = self._executor.type_text(
                    raw_text,
                    press_enter=do_enter,
                    target_window=matched_win,
                    is_aborted=is_aborted,
                )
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
    ) -> Dict[str, Any]:
        q = str(query or "").strip()

        def _exec(is_aborted: Callable[[], bool]) -> Dict[str, Any]:
            if not q:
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
            matched = find_best_matching_window(all_wins, q, skip_shell=False)
            if matched is None:
                self._record_event(
                    tool="desktop_close_window",
                    status="error",
                    risk_level="high",
                    summary=f"未找到待关闭窗口：{q}",
                    detail={"error_code": "window_not_found"},
                )
                return {"ok": False, "error_code": "window_not_found", "error": f"未找到匹配「{q}」的可见窗口。"}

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
            fp = json.dumps({"hwnd": win_hwnd, "title": win_title.lower()}, ensure_ascii=False, sort_keys=True)
            gate = self._check_or_issue_confirmation(
                tool_name="desktop_close_window",
                fingerprint=fp,
                summary=f"优雅关闭窗口「{win_title}」",
                confirmed=bool(confirmed),
                confirmation_token=str(confirmation_token or ""),
                meta={"hwnd": win_hwnd, "title": win_title, "process_name": matched.get("process_name", "")},
            )
            if gate is not None:
                return gate

            res = self._executor.close_window_graceful(win_hwnd, matched, is_aborted=is_aborted)
            if res.get("ok"):
                self._record_event(
                    tool="desktop_close_window",
                    status="executed",
                    risk_level="high",
                    summary=f"已优雅关闭窗口（WM_CLOSE）：{win_title}",
                    detail={"hwnd": win_hwnd, "title": win_title, "method": res.get("method", "WM_CLOSE")},
                )
            elif res.get("aborted"):
                self._record_event(
                    tool="desktop_close_window",
                    status="emergency_stopped",
                    risk_level="high",
                    summary=f"关闭窗口已急停中止：{win_title}",
                )
            else:
                self._record_event(
                    tool="desktop_close_window",
                    status="error",
                    risk_level="high",
                    summary=f"关闭窗口失败：{win_title}",
                    detail={"error": res.get("error", "")},
                )
            return res

        return self._run_guarded("desktop_close_window", "high", _exec)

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
            meta = self._resolve_fresh_capture_meta()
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
            if isinstance(hit_win, dict):
                if is_self_parasite_window(hit_win, self_pid=self._self_pid):
                    self._record_event(
                        tool="desktop_click",
                        status="blocked",
                        risk_level="high",
                        summary=f"点击坐标落入 parasite 自身窗口，已拦截：({px}, {py})",
                        detail={"error_code": "protected_window", "x": px, "y": py, "window_title": hit_win.get("title", "")},
                    )
                    return {
                        "ok": False,
                        "blocked": True,
                        "error_code": "protected_window",
                        "error": "点击坐标落入 parasite 自身窗口，已禁止点击。",
                    }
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

            if self._compare_patch_at is not None and (
                bbox_source == "last_capture_meta"
                or (bbox_source == "explicit_frame_bbox" and meta_matches_bbox)
            ):
                try:
                    patch_res = self._compare_patch_at(px, py, radius=32, threshold=self._patch_mad_threshold)
                except TypeError:
                    patch_res = self._compare_patch_at(px, py, 32)
                except Exception:
                    patch_res = None
                if isinstance(patch_res, dict) and patch_res.get("ok") and patch_res.get("changed"):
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
                            "可能出现弹窗遮挡或按钮移位；已拒绝点击，请先调用 look_at_screen 重看最新画面。"
                        ),
                    }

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
            win_desc = str((hit_win or target_win or {}).get("title") or ("全屏" if clean_scope == "screen" else "活动窗口"))
            if is_high_risk:
                fp = json.dumps(
                    {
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

            # 7. Execute click via injected executor with Pointer Lease cursor restore
            get_cur_fn = getattr(self._executor, "get_cursor_pos", None)
            set_cur_fn = getattr(self._executor, "set_cursor_pos", None)
            manage_lease = (
                not isinstance(self._executor, Win32DesktopExecutor)
                and callable(get_cur_fn)
                and callable(set_cur_fn)
            )
            orig_cursor: Optional[Tuple[int, int]] = None
            if manage_lease:
                try:
                    cpos = get_cur_fn()
                    if isinstance(cpos, (tuple, list)) and len(cpos) == 2:
                        orig_cursor = (int(cpos[0]), int(cpos[1]))
                except Exception:
                    orig_cursor = None
            try:
                res = self._executor.click_at(px, py, button=clean_button, is_aborted=is_aborted)
            finally:
                if manage_lease and orig_cursor is not None:
                    try:
                        set_cur_fn(orig_cursor[0], orig_cursor[1])
                    except Exception:
                        pass
            if manage_lease and orig_cursor is not None and isinstance(res, dict) and res.get("ok"):
                res.setdefault("cursor_restored", True)
                res.setdefault("original_cursor", [orig_cursor[0], orig_cursor[1]])
            if res.get("ok"):
                with self._state_lock:
                    self._turn_click_count += 1
                    new_count = self._turn_click_count
                click_marker_info: Optional[Dict[str, Any]] = None
                if self._overlay_manager is not None:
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

            res = self._executor.send_hotkey(canon, vks, extended=extended, is_aborted=is_aborted)
            if res.get("ok"):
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

    def _desktop_drag_step(
        self,
        step: Dict[str, Any],
        is_aborted: Callable[[], bool],
        *,
        explicit_bbox: Optional[Any] = None,
        explicit_scope: Optional[str] = None,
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

        for pt_x, pt_y in ((px1, py1), (px2, py2)):
            hw = self._inspect_window_at_point(pt_x, pt_y, cached_windows=all_wins)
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
        get_cur_fn = getattr(self._executor, "get_cursor_pos", None)
        set_cur_fn = getattr(self._executor, "set_cursor_pos", None)
        manage_lease = (
            not isinstance(self._executor, Win32DesktopExecutor)
            and callable(get_cur_fn)
            and callable(set_cur_fn)
        )
        orig_cursor: Optional[Tuple[int, int]] = None
        if manage_lease:
            try:
                cp = get_cur_fn()
                if isinstance(cp, (tuple, list)) and len(cp) == 2:
                    orig_cursor = (int(cp[0]), int(cp[1]))
            except Exception:
                orig_cursor = None
        try:
            res = drag_fn(px1, py1, px2, py2, duration_ms=dur_ms, is_aborted=is_aborted)
        finally:
            if manage_lease and orig_cursor is not None:
                try:
                    set_cur_fn(orig_cursor[0], orig_cursor[1])
                except Exception:
                    pass
        if isinstance(res, dict) and res.get("ok"):
            with self._state_lock:
                self._turn_click_count += 1
                new_count = self._turn_click_count
            if manage_lease and orig_cursor is not None:
                res.setdefault("cursor_restored", True)
                res.setdefault("original_cursor", [orig_cursor[0], orig_cursor[1]])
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
            if isinstance(hw, dict):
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

        get_cur_fn = getattr(self._executor, "get_cursor_pos", None)
        set_cur_fn = getattr(self._executor, "set_cursor_pos", None)
        manage_lease = (
            px is not None
            and py is not None
            and not isinstance(self._executor, Win32DesktopExecutor)
            and callable(get_cur_fn)
            and callable(set_cur_fn)
        )
        orig_cursor: Optional[Tuple[int, int]] = None
        if manage_lease:
            try:
                cp = get_cur_fn()
                if isinstance(cp, (tuple, list)) and len(cp) == 2:
                    orig_cursor = (int(cp[0]), int(cp[1]))
            except Exception:
                orig_cursor = None
        try:
            res = scroll_fn(px, py, wheel_delta, is_aborted=is_aborted)
        finally:
            if manage_lease and orig_cursor is not None:
                try:
                    set_cur_fn(orig_cursor[0], orig_cursor[1])
                except Exception:
                    pass
        if isinstance(res, dict) and res.get("ok"):
            if manage_lease and orig_cursor is not None:
                res.setdefault("cursor_restored", True)
                res.setdefault("original_cursor", [orig_cursor[0], orig_cursor[1]])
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
                detail={"action": "scroll", "x": px, "y": py, "delta": wheel_delta},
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
                pass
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
                pass
        if isinstance(self._executor, Win32DesktopExecutor):
            active_now, active_reason = self._executor.is_user_input_active()
            if active_now:
                return True, active_reason
            if baseline_input_tick is not None:
                cur_tick = self._executor.get_last_input_tick()
                if cur_tick is not None and cur_tick != baseline_input_tick:
                    return True, "user_input_detected"
            if baseline_cursor is not None:
                cur_pos = self._executor.get_cursor_pos()
                if cur_pos is not None:
                    dist = math.hypot(cur_pos[0] - baseline_cursor[0], cur_pos[1] - baseline_cursor[1])
                    if dist > 22.0:
                        return True, "user_cursor_moved"
        return False, ""

    def desktop_act(
        self,
        steps: Any,
        *,
        explicit_bbox: Optional[Any] = None,
        explicit_scope: Optional[str] = None,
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
        if len(steps) > DEFAULT_MAX_ACT_STEPS:
            return {
                "ok": False,
                "blocked": True,
                "error_code": "too_many_steps",
                "error": f"单次 desktop_act 最多支持 {DEFAULT_MAX_ACT_STEPS} 步，当前传入 {len(steps)} 步。",
            }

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
            baseline_tick: Optional[int] = None
            baseline_cursor: Optional[Tuple[int, int]] = None
            if isinstance(self._executor, Win32DesktopExecutor):
                baseline_tick = self._executor.get_last_input_tick()
                baseline_cursor = self._executor.get_cursor_pos()

            try:
                for idx, raw_step in enumerate(steps):
                    taken, reason = self._check_human_takeover(
                        is_aborted,
                        baseline_input_tick=baseline_tick,
                        baseline_cursor=baseline_cursor,
                    )
                    if taken:
                        self._record_event(
                            tool="desktop_act",
                            status="emergency_stopped",
                            risk_level="high",
                            summary=f"人类接管即停（第 {idx + 1}/{len(steps)} 步前，原因：{reason}）",
                            detail={"paused_by_user": True, "reason": reason, "stopped_at_step": idx},
                        )
                        return {
                            "ok": False,
                            "paused_by_user": True,
                            "aborted": True,
                            "takeover_reason": reason,
                            "error_code": "paused_by_user",
                            "stopped_at_step": idx,
                            "completed_steps": len(evidence),
                            "total_steps": len(steps),
                            "evidence": evidence,
                            "error": f"检测到人类接管或急停（{reason}），已立即中止后续连招步骤。",
                        }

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
                        )
                        had_visual_action = True
                    elif act == "drag":
                        step_res = self._desktop_drag_step(
                            raw_step,
                            is_aborted,
                            explicit_bbox=step_explicit_bbox,
                            explicit_scope=step_explicit_scope,
                        )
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
                        step_res = self.desktop_focus_window(str(raw_step.get("query") or ""))
                        had_visual_action = True
                    elif act == "window_action":
                        wa_op = str(
                            raw_step.get("window_action")
                            or raw_step.get("op")
                            or raw_step.get("sub_action")
                            or ""
                        )
                        step_res = self.desktop_window_action(wa_op, str(raw_step.get("query") or ""))
                        had_visual_action = True
                    elif act == "close_window":
                        step_res = self.desktop_close_window(
                            str(raw_step.get("query") or ""),
                            confirmed=bool(raw_step.get("confirmed", False)),
                            confirmation_token=str(raw_step.get("confirmation_token") or ""),
                        )
                        had_visual_action = True
                    elif act == "web_search":
                        step_res = self.desktop_web_search(
                            str(raw_step.get("query") or ""),
                            str(raw_step.get("engine") or "google"),
                        )
                        had_visual_action = True
                    elif act == "annotate":
                        if self._overlay_manager is None:
                            step_res = {"ok": False, "error_code": "overlay_unavailable", "error": "屏幕标注覆盖层未初始化。"}
                        else:
                            ann_act = str(
                                raw_step.get("annotate_action")
                                or raw_step.get("sub_action")
                                or raw_step.get("op")
                                or "draw_box"
                            )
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
                                baseline_input_tick=baseline_tick,
                                baseline_cursor=baseline_cursor,
                            )
                            if t_hit:
                                wait_aborted_reason = t_reason
                                break
                            time.sleep(min(0.02, max(0.002, end_t - time.monotonic())))
                        if wait_aborted_reason:
                            return {
                                "ok": False,
                                "paused_by_user": True,
                                "aborted": True,
                                "takeover_reason": wait_aborted_reason,
                                "error_code": "paused_by_user",
                                "stopped_at_step": idx,
                                "completed_steps": len(evidence),
                                "total_steps": len(steps),
                                "evidence": evidence,
                                "error": f"等待期间检测到人类接管或急停（{wait_aborted_reason}），已中止后续步骤。",
                            }
                        step_res = {"ok": True, "waited_ms": wait_ms}
                    else:
                        step_res = {"ok": False, "error_code": "unsupported_act_step", "error": f"不支持的动作：{act}"}

                    # Refresh post-step baseline immediately after our own synthetic input completes
                    if isinstance(self._executor, Win32DesktopExecutor) and act != "wait":
                        baseline_tick = self._executor.get_last_input_tick()
                        baseline_cursor = self._executor.get_cursor_pos()

                    step_record = {"step": idx, "action": act, **step_res}
                    evidence.append(step_record)

                    if not step_res.get("ok"):
                        out: Dict[str, Any] = {
                            "ok": False,
                            "paused_by_user": bool(step_res.get("paused_by_user", False)),
                            "stale_target": bool(step_res.get("stale_target", False)),
                            "blocked": bool(step_res.get("blocked", False)),
                            "requires_confirmation": bool(step_res.get("requires_confirmation", False)),
                            "circuit_broken": bool(step_res.get("circuit_broken", False)),
                            "error_code": str(step_res.get("error_code") or "step_failed"),
                            "error": str(step_res.get("error") or step_res.get("message") or f"第 {idx + 1} 步执行失败"),
                            "stopped_at_step": idx,
                            "completed_steps": idx,
                            "total_steps": len(steps),
                            "evidence": evidence,
                        }
                        if step_res.get("confirmation_token"):
                            out["confirmation_token"] = step_res["confirmation_token"]
                            out["expires_in_s"] = step_res.get("expires_in_s", int(self._confirmation_ttl_s))
                            out["action_summary"] = step_res.get("action_summary", "")
                        if step_res.get("stale_reason"):
                            out["stale_reason"] = step_res["stale_reason"]
                        return out

                    # Post-step human takeover check before proceeding to next step
                    if idx + 1 < len(steps):
                        taken_post, reason_post = self._check_human_takeover(
                            is_aborted,
                            baseline_input_tick=baseline_tick,
                            baseline_cursor=baseline_cursor,
                        )
                        if taken_post:
                            self._record_event(
                                tool="desktop_act",
                                status="emergency_stopped",
                                risk_level="high",
                                summary=f"人类接管即停（第 {idx + 1}/{len(steps)} 步后，原因：{reason_post}）",
                                detail={"paused_by_user": True, "reason": reason_post, "stopped_at_step": idx + 1},
                            )
                            return {
                                "ok": False,
                                "paused_by_user": True,
                                "aborted": True,
                                "takeover_reason": reason_post,
                                "error_code": "paused_by_user",
                                "stopped_at_step": idx + 1,
                                "completed_steps": len(evidence),
                                "total_steps": len(steps),
                                "evidence": evidence,
                                "error": f"检测到人类接管或急停（{reason_post}），已立即中止后续连招步骤。",
                            }

                settle_info: Optional[Dict[str, Any]] = None
                if had_visual_action and self._wait_for_screen_settle is not None:
                    try:
                        settle_info = self._wait_for_screen_settle(quiet_ms=350, max_settle_ms=2000)
                    except Exception:
                        settle_info = None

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
                }
            finally:
                with self._state_lock:
                    self._desktop_act_active = False
                if self._on_act_state_change is not None:
                    try:
                        self._on_act_state_change(False)
                    except Exception:
                        pass

        return self._run_guarded("desktop_act", "low", _exec)

    # ── Unified Tool Dispatcher for Gemini Live ──────────────────────────────────

    def handle_tool_call(self, name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        params = args if isinstance(args, dict) else {}
        if name == "desktop_open_app":
            return self.desktop_open_app(str(params.get("app_name") or ""))
        if name == "desktop_list_windows":
            return self.desktop_list_windows(str(params.get("filter_text") or ""))
        if name == "desktop_focus_window":
            return self.desktop_focus_window(str(params.get("query") or ""))
        if name == "desktop_window_action":
            return self.desktop_window_action(
                str(params.get("action") or ""),
                str(params.get("query") or ""),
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
