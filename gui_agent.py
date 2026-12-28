"""General-purpose standalone visual GUI engine ("Mouth-Brain Separation" / Skydive + sayhand pattern).

Designed for parasite v39 (backend_version=39):
- Decouples fast full-duplex voice conversation (Gemini Live) from visual GUI execution.
- Uses ONLY Python standard library (`http.client` / `urllib` via `chat_backends.open_abortable_http`
  with automatic system proxy awareness and loopback bypass) — ZERO new third-party dependencies.
- Default free dual-model visual engine:
    * primary_model  : `gemini-3-flash-preview`
    * fallback_model : `gemini-3.5-flash-lite` (auto-failover on HTTP 429/503/5xx/timeout/network error)
  with automatic `thinkingConfig` fallback for models that reject `thinkingLevel`.
- Persists ONLY non-secret model & loop settings under the `gui_agent` key of
  `%LOCALAPPDATA%\\Orca Voice Companion\\desktop-control.json`.
- API keys come STRICTLY from environment variables or volatile in-memory runtime resolvers;
  NEVER persisted to disk, NEVER logged, NEVER exposed in snapshots or errors.
- Uses `screen_frames.ScreenVisionManager` (0-1000 coordinate grid ruler, in-memory JPEG only)
  and `desktop_actions.DesktopActionManager.desktop_act()` as the unified safe executor
  (pointer lease, human takeover abort, pre-click pixel validation, 0.45s red click marker,
  post-action settle wait, and high-risk confirmation guardrails).
- Supports injectable `vision_caller` for 100% isolated unit & E2E tests (zero real network or desktop).
"""

from __future__ import annotations

import atexit
import base64
from collections import deque
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import re
import socket
import subprocess
import threading
import time
from typing import Any, Callable, Deque, Dict, Iterator, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit
import uuid

from chat_backends import (
    AbortToken,
    DEFAULT_GEMINI_BASE_URL,
    HTTPStatusError,
    RequestAbortedError,
    is_loopback_host,
    open_abortable_http,
    validate_http_base_url,
    validate_reasoning_effort,
    validate_thinking_level,
)
from desktop_actions import (
    DESKTOP_CONTROL_VERSION,
    DesktopActionManager,
    clean_app_or_window_query,
    detect_high_risk_click,
    is_known_browser_window,
    local_desktop_control_config_path,
)
from screen_frames import ScreenVisionManager, normalize_scope


GUI_AGENT_VERSION = 46
OPERATE_DESKTOP_TOOL_NAME = "operate_desktop"
SCROLL_MEMORY_TTL_S = 15.0

GUI_PROVIDER_GEMINI = "gemini_native"
GUI_PROVIDER_OPENAI = "openai_compat"
SUPPORTED_GUI_PROVIDERS: Tuple[str, ...] = (GUI_PROVIDER_GEMINI, GUI_PROVIDER_OPENAI)
SUPPORTED_OPENAI_API_FORMATS: Tuple[str, ...] = ("auto", "chat_completions", "responses")
SUPPORTED_OPENAI_SERVICE_TIERS: Tuple[str, ...] = ("auto", "fast", "priority")

DEFAULT_GUI_PRIMARY_MODEL = "gemini-3-flash-preview"
DEFAULT_GUI_FALLBACK_MODEL = "gemini-3.5-flash-lite"
DEFAULT_OPENAI_GUI_BASE_URL = "https://api.openai.com/v1"
DEFAULT_OPENAI_GUI_MODEL = "gpt-6.1-terra"
DEFAULT_OPENAI_GUI_API_FORMAT = "auto"
DEFAULT_OPENAI_GUI_EFFORT = "none"
DEFAULT_OPENAI_GUI_SERVICE_TIER = "auto"
DEFAULT_OPENAI_GUI_KEY_ENV = "OPENAI_API_KEY"

DEFAULT_GUI_CAPTURE_MAX_WIDTH = 1067
DEFAULT_GUI_CAPTURE_QUALITY = 70
DEFAULT_GUI_PER_ROUND_TIMEOUT_S = 12.0

DEFAULT_GUI_MAX_ROUNDS = 6
DEFAULT_GUI_MAX_CLICK_STEPS = 12
DEFAULT_GUI_TIMEOUT_S = 30.0
DEFAULT_GUI_THINKING_LEVEL = "low"
DEFAULT_GUI_CONFIRM_TTL_S = 30.0
DEFAULT_PRIMARY_429_COOLDOWN_S = 600.0
MAX_GUI_AUDIT_LOG = 30
_UIA_LOCATABLE_ACTIONS = frozenset({"click", "double_click", "right_click"})
_UIA_CONTROL_TYPES = frozenset(
    {
        "button", "checkbox", "combobox", "dataitem", "edit", "hyperlink",
        "listitem", "menuitem", "tabitem", "text", "treeitem",
    }
)

RECOMMENDED_GUI_AGENT_MODELS: Tuple[Dict[str, str], ...] = (
    {
        "id": "gemini-3-flash-preview",
        "label": "gemini-3-flash-preview（默认免费 · 推荐）",
    },
    {
        "id": "gemini-3.5-flash-lite",
        "label": "gemini-3.5-flash-lite（免费兜底 · 极速）",
    },
    {
        "id": "gemini-3.1-flash-lite-preview",
        "label": "gemini-3.1-flash-lite-preview（3.1 轻量预览）",
    },
    {
        "id": "gemini-3.5-flash",
        "label": "gemini-3.5-flash（3.5 标准视觉）",
    },
)

RECOMMENDED_GUI_MODEL_IDS: Tuple[str, ...] = tuple(m["id"] for m in RECOMMENDED_GUI_AGENT_MODELS)

RECOMMENDED_OPENAI_GUI_MODELS: Tuple[Dict[str, str], ...] = (
    {
        "id": "gpt-6.1-terra",
        "label": "gpt-6.1-terra（CPA/OpenAI 推荐 · 极速视觉）",
    },
    {
        "id": "gpt-5.4",
        "label": "gpt-5.4（高精度多模态视觉）",
    },
    {
        "id": "gpt-4o",
        "label": "gpt-4o（通用稳定多模态）",
    },
    {
        "id": "deepseek-vl",
        "label": "deepseek-vl（开源兼容视觉）",
    },
)

RECOMMENDED_OPENAI_GUI_MODEL_IDS: Tuple[str, ...] = tuple(m["id"] for m in RECOMMENDED_OPENAI_GUI_MODELS)

_ENV_VAR_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")

GUI_AGENT_VISION_SYSTEM_PROMPT = (
    "你是一个独立、通用的 Windows 桌面视觉 GUI 操控引擎（不绑定任何特定软件）。\n"
    "每一轮你会收到：用户的操作目标（goal）、可选应用提示（app_hint）、当前截图（四边已标注 0-1000 红色坐标网格标尺）、"
    "当前窗口信息（标题/进程名/物理边界）以及前几轮已执行步骤与结果 evidence。\n"
    "你必须严格输出合法 JSON 对象（不要输出任何 Markdown 代码块或多余文字），字段如下：\n"
    "{\n"
    '  "status": "continue" | "done" | "need_confirm" | "failed",\n'
    '  "thought": "简短观察当前画面、判断上一步是否生效以及本轮策略",\n'
    '  "steps": [ ... ],\n'
    '  "message": "给用户的简短中文结果或进度说明",\n'
    '  "confirm_summary": "仅 status=need_confirm 时填写，简短说明待用户口头确认的高风险动作"\n'
    "}\n\n"
    "【可用 steps 原子动作格式（全部坐标为 0-1000 归一化数值）】\n"
    '- {"action": "click", "x_norm": 320, "y_norm": 45, "scope": "window", "reason": "点击搜索框"}\n'
    '- {"action": "double_click", "x_norm": 410, "y_norm": 265, "scope": "window", "reason": "双击列表第一行播放"}\n'
    '- {"action": "right_click", "x_norm": 500, "y_norm": 300, "scope": "window", "reason": "打开右键菜单"}\n'
    '- {"action": "type_text", "text": "关键词", "clear_first": true, "press_enter": true}\n'
    '- {"action": "hotkey", "keys": "media_next"}  (支持 media_play_pause/media_next/media_prev/volume_up/volume_down/volume_mute/ctrl+f/ctrl+l/ctrl+a/ctrl+c/ctrl+v/ctrl+z/enter/esc/tab/space/backspace/up/down/left/right/pageup/pagedown)\n'
    '- {"action": "scroll", "x_norm": 500, "y_norm": 500, "delta": -360, "scope": "window"}\n'
    '- {"action": "drag", "x1_norm": 200, "y1_norm": 200, "x2_norm": 500, "y2_norm": 200, "scope": "window"}\n'
    '- {"action": "open_app", "app_name": "应用名"}\n'
    '- {"action": "focus_window", "query": "窗口关键词"}\n'
    '- {"action": "window_action", "window_action": "minimize|maximize|restore|snap_left|snap_right|center|show_desktop|shrink|enlarge|resize", "query": "", "scale": 0.8, "width_pct": 60, "height_pct": 70}\n'
    '- {"action": "close_window", "query": "窗口关键词"}\n'
    '- {"action": "web_search", "query": "搜索词", "engine": "google|bing|baidu|github|bilibili|youtube|zhihu|douyin"}\n'
    '- {"action": "open_url", "url": "https://example.com"}\n'
    '- {"action": "annotate", "annotate_action": "draw_box|draw_arrow|label|clear", "x1": 100, "y1": 100, "x2": 300, "y2": 200, "text": "标注说明", "color": "cyan", "scope": "window"}\n'
    '- {"action": "wait", "ms": 600}\n\n'
    'click、double_click、right_click 可附加 "uia_target":{"name":"搜索","control_type":"edit"}；'
    '须提供确定的 name 或 automation_id，不要猜测。保留视觉坐标，UIA 未唯一命中帧内控件时按原坐标执行。\n'
    "【通用桌面交互常识与严守准则（绝不假设任何固定 App 坐标）】\n"
    "1. 坐标精准读数与单坐标系绑定：严格对照当前这张截图四边的 0-1000 红色坐标网格标尺"
    "（100 间隔红线、50 间隔四边刻度、上/左 100..900 数字胶囊）读出目标中心精确到十位数的坐标"
    "（例如 x=315, y=42，绝不瞎估整百）；执行层会自动把你输出的坐标严格绑定到本轮截帧的精确物理边界，无需手动换算 scope。\n"
    "2. 前台浏览器实时信息查询优先起手（web_search / open_url）：当用户目标涉及查实时信息（查天气、搜附近好吃的餐厅/点评、看开源大模型排行榜、查新闻/股价/汇率/攻略、打开指定网站）"
    "且当前截图不在对应网页时，首轮应直接优先安排 `web_search`（用默认浏览器直接打开搜索页）或 `open_url` + `wait`（如 1200-1800ms 等页面加载稳定），"
    "无需浪费轮次去桌面找浏览器图标；下一轮再观察新截图，用 `click` 点开最有价值的结果页并适当 `scroll` 把核心信息清晰展示在用户眼前；"
    "确认结果页已打开并看到真实数据后返回 `status=\"done\"`，并在 `message` 中把页面上亲眼看到的真实核心结论简短准确地汇报给用户（严禁编造页面未出现的信息）。\n"
    "3. 列表优先双击：在桌面软件列表（如音乐软件歌曲列表、文件资源管理器列表、播放列表）触发播放或打开条目时，"
    "优先使用 `double_click` 双击目标行，而不是反复单击。\n"
    "4. 搜索框一步连招：在搜索框或输入框内搜内容时，优先合并为一步连招："
    "[{\"action\":\"click\",...}, {\"action\":\"type_text\",\"text\":\"...\",\"clear_first\":true,\"press_enter\":true}]，"
    "减少无谓轮次。\n"
    "5. 必须视觉验收、绝不谎称完成：每次执行完 `steps` 后，必须在下一轮观察新截图验证目标是否真正达成"
    "（例如底部播放栏歌曲名/进度条是否变化、目标窗口或结果网页是否已打开、标注是否已绘制），"
    "确认真的生效后才返回 `status=\"done\"`，绝不口头谎称完成；"
    "若发现上一步没有生效或返回 `stale_target`，必须在 `thought` 中分析原因并立刻换招"
    "（例如改用 `double_click`、点显式播放按钮、滚动列表、改用快捷键等）。\n"
    "6. 应用未在前台时先切/开：如果提供了 `app_hint` 或目标指向某应用而当前截图不是该应用（且非 `web_search`/`open_url` 直接打开网页场景），"
    "首轮先在 `steps` 中安排 `focus_window` 或 `open_app` + `wait`。\n"
    "7. 不可逆高风险必确认：凡涉及付款/支付/转账/下单/购买/提交订单/删除/彻底删除/卸载/"
    "清空回收站/清空数据/清空记录/格式化/对外发送/群发/关闭窗口等不可逆高风险操作，"
    "若用户尚未确认，必须返回 `status=\"need_confirm\"` 并在 `confirm_summary` 写明待确认内容，"
    "同时可在 `steps` 中给出用户确认后要执行的步骤（不要擅自执行）。\n"
    "8. 屏幕画框标注：当用户要求圈出、标出、指向屏幕上某按钮或报错时，对照 0-1000 标尺使用 `annotate` 步骤，"
    "执行完观察确认后返回 `status=\"done\"`。\n"
    "9. 窗口缩放与多窗口消歧：调用 `window_action` 执行 `shrink`/`enlarge`/`resize` 后若返回 `resized=false`（`not_resizable_or_min_size_reached`），"
    "必须直接返回 `status=\"done\"` 并在 `message` 中如实告知用户该窗口为固定大小或已触及最小尺寸限制，不要反复重试。"
)

GUI_AGENT_STREAM_SYSTEM_PROMPT = (
    "你是一个独立、通用的 Windows 桌面视觉 GUI 操控引擎（流式一行一指令极速模式，不绑定任何特定软件）。\n"
    "每一轮你会收到：用户目标（goal）、可选应用提示（app_hint）、当前截图（四边已标注 0-1000 红色坐标网格标尺）、"
    "当前窗口信息以及前几轮执行历史 evidence。\n"
    "【极速流式输出规范（严格一行一条指令，不要输出 Markdown 代码块，也不要多余废话；每吐完一行换行后系统会立刻实时执行！）】\n"
    "- click X Y [reason]            （0-1000 坐标左键点击，如 click 320 45 点击搜索框）\n"
    "- double X Y [reason]           （0-1000 坐标双击，列表播放/打开优先用双击）\n"
    "- right X Y [reason]            （0-1000 坐标右键）\n"
    "以上三种点击优先保持流式；仅当确定控件 name 或 automation_id 时，在行末追加 @uia 和单行 JSON 对象，"
    "可选 control_type。不要猜测，必须保留视觉坐标，未唯一命中时按原坐标执行。示例：\n"
    'click 320 45 点击搜索框 @uia {"name":"搜索 文件","control_type":"edit"}\n'
    "- type \"文本\" [enter] [clear]   （输入文字，可选 trailing enter/clear 标志）\n"
    "- press KEY[+KEY]               （安全快捷键，如 press ctrl+f / press media_next / press enter）\n"
    "- scroll DY [X Y]               （滚轮滚动，负值向下如 scroll -480 500 500）\n"
    "- drag X1 Y1 X2 Y2              （拖拽）\n"
    "- open app_name                 （打开软件，如 open QQ音乐）\n"
    "- focus query                   （切换聚焦窗口）\n"
    "- url https://...               （默认浏览器直接打开 http/https 网址）\n"
    "- search query                  （默认浏览器直接搜索实时信息）\n"
    "- window minimize|maximize|restore|shrink|enlarge|snap_left|snap_right|center|show_desktop [target]\n"
    "- annotate box X1 Y1 X2 Y2 \"说明\" [color] / annotate arrow X1 Y1 [X2 Y2] \"说明\" [color] / annotate label X1 Y1 \"说明\" [color] / clear_annotate\n"
    "- wait MS                       （等待毫秒，如 wait 1200）\n"
    "- confirm 待确认的高风险动作说明  （涉及付款/转账/下单/删除/卸载/清空数据/对外发送/关闭窗口时必须输出此行中断并等用户确认）\n"
    "- done 给用户的简短中文结论       （视觉确认目标已真正达成后输出，严禁谎称完成或编造页面未出现的信息）\n"
    "- failed 无法完成的原因\n\n"
    "【可选的整轮 JSON 模式】仅当可确定普通点击目标的 name 或 automation_id 时，可改用下列完整 JSON，"
    "不可混入行命令。click、double_click、right_click 都要保留视觉坐标，不得猜测控件信息；高风险动作仍须先 confirm。\n"
    '{"status":"continue","steps":[{"action":"click","x_norm":320,"y_norm":45,"reason":"点击搜索框",'
    '"uia_target":{"name":"搜索","control_type":"edit"}}]}\n'
    "【执行准则】\n"
    "1. 严格对照四边 0-1000 红色标尺读出精确到十位数的目标中心坐标；\n"
    "2. 查实时信息且当前不在目标网页时，首轮优先输出 `search 关键词` 或 `url https://...` + `wait 1200`；\n"
    "3. 搜索框操作优先连发两行：`click X Y 点击搜索框` 后紧跟 `type \"关键词\" enter clear`；\n"
    "4. 动作发完后留待下一轮观察新截图验收，确认真的生效后再输出 `done 真实结论`；\n"
    "5. 若某次窗口缩放返回 `resized=false`，直接输出 `done` 如实告知用户，不要反复重试。"
)

_LINE_CMD_ENGINES = frozenset({"google", "bing", "baidu", "github", "bilibili", "youtube", "zhihu", "douyin"})
_LINE_CMD_WINDOW_OPS = frozenset(
    {
        "minimize",
        "maximize",
        "restore",
        "shrink",
        "enlarge",
        "snap_left",
        "snap_right",
        "center",
        "show_desktop",
        "resize",
    }
)
_LINE_CMD_COLOR_NAMES = frozenset(
    {
        "cyan", "teal", "red", "rose", "orange", "amber", "yellow", "green", "emerald",
        "blue", "sky", "purple", "violet", "pink", "white",
        "红", "红色", "黄", "黄色", "橙", "橙色", "绿", "绿色", "蓝", "蓝色", "青", "青色", "紫", "紫色", "白", "白色",
    }
)
_HEX_COLOR_TOKEN_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
_KNOWN_LINE_VERBS = frozenset(
    {
        "click", "double", "double_click", "dblclick", "right", "right_click",
        "type", "type_text", "press", "hotkey", "key", "scroll", "drag",
        "open", "open_app", "focus", "focus_window", "close", "close_window",
        "url", "open_url", "search", "web_search", "window", "window_action",
        "annotate", "clear_annotate", "wait", "confirm", "need_confirm",
        "done", "failed", "fail", "thought", "think",
    }
)


def _tokenize_line_command(text: str) -> List[Tuple[str, bool]]:
    """Quote-aware tokenizer preserving backslashes and tracking whether each token was quoted."""
    tokens: List[Tuple[str, bool]] = []
    i = 0
    n = len(text)
    while i < n:
        while i < n and text[i].isspace():
            i += 1
        if i >= n:
            break
        ch = text[i]
        if ch in ('"', "'"):
            quote_ch = ch
            i += 1
            buf: List[str] = []
            while i < n:
                c = text[i]
                if c == "\\" and i + 1 < n and text[i + 1] in (quote_ch, "\\", "n", "t"):
                    nxt = text[i + 1]
                    if nxt == "n":
                        buf.append("\n")
                    elif nxt == "t":
                        buf.append("\t")
                    else:
                        buf.append(nxt)
                    i += 2
                    continue
                if c == quote_ch:
                    i += 1
                    break
                buf.append(c)
                i += 1
            tokens.append(("".join(buf), True))
        else:
            start = i
            while i < n and not text[i].isspace():
                i += 1
            tokens.append((text[start:i], False))
    return tokens


def _parse_norm_coord_token(tok: str) -> Optional[float]:
    clean = str(tok or "").strip().rstrip(",，")
    if not clean:
        return None
    try:
        val = float(clean)
    except ValueError:
        return None
    if not math.isfinite(val) or val < 0.0 or val > 1000.0:
        return None
    return val


def _is_color_token(tok: str) -> bool:
    low = str(tok or "").strip().lower()
    return low in _LINE_CMD_COLOR_NAMES or bool(_HEX_COLOR_TOKEN_RE.fullmatch(low))


def parse_line_command(line: str) -> Optional[Dict[str, Any]]:
    """Parse a single streaming line-command (v45) into a structured step or control directive.

    Returns:
      - `{"kind": "step", "step": {...}, "raw": ...}` for executable desktop_actions steps
      - `{"kind": "done", "message": ...}`
      - `{"kind": "failed", "message": ...}`
      - `{"kind": "confirm", "summary": ...}`
      - `{"kind": "thought", "thought": ...}`
      - `None` for blank lines, comments, markdown fences, or unrecognized non-command lines.
    """
    raw = str(line or "").strip()
    if not raw:
        return None
    if raw.startswith("#") or raw.startswith("//") or raw.startswith("```"):
        return None
    if raw[0] in ("{", "}", "[", "]"):
        return None

    # Allow optional bullet prefix ("- click 100 200" or "* click 100 200") when followed by a known verb
    if len(raw) > 2 and raw[0] in ("-", "*", "•") and raw[1].isspace():
        candidate = raw[2:].strip()
        first_word = candidate.split(None, 1)[0].lower() if candidate else ""
        if first_word in _KNOWN_LINE_VERBS:
            raw = candidate

    tokens = _tokenize_line_command(raw)
    if not tokens:
        return None
    verb = tokens[0][0].lower()
    args = tokens[1:]

    def _join(seq: Sequence[Tuple[str, bool]]) -> str:
        return " ".join(t[0] for t in seq).strip()

    if verb in ("thought", "think"):
        txt = _join(args)
        return {"kind": "thought", "thought": txt, "raw": raw} if txt else None

    if verb == "done":
        return {"kind": "done", "message": _join(args) or "已完成桌面操作并视觉验证生效。", "raw": raw}

    if verb in ("failed", "fail"):
        return {"kind": "failed", "message": _join(args) or "视觉引擎判断无法完成该操作。", "raw": raw}

    if verb in ("confirm", "need_confirm"):
        return {"kind": "confirm", "summary": _join(args) or "高风险操作需要用户口头确认", "raw": raw}

    if verb in ("click", "double", "double_click", "dblclick", "right", "right_click"):
        if len(args) < 2:
            return None
        x_val = _parse_norm_coord_token(args[0][0])
        y_val = _parse_norm_coord_token(args[1][0])
        if x_val is None or y_val is None:
            return None
        action = "click" if verb == "click" else ("double_click" if verb in ("double", "double_click", "dblclick") else "right_click")
        click_step = {
            "action": action,
            "x_norm": x_val,
            "y_norm": y_val,
            "scope": "window",
            "reason": _join(args[2:]),
        }
        # Decode the original suffix, not rejoined tokens: JSON names may contain spaces and escapes.
        marker = re.search(r"\s+@uia\s+(?=\{)", raw, re.IGNORECASE)
        if marker:
            try:
                target = _clean_uia_target(json.loads(raw[marker.end():]))
            except (ValueError, RecursionError):
                target = None
            if target:
                click_step["uia_target"] = target
                click_step["reason"] = _join(_tokenize_line_command(raw[:marker.start()])[3:])
        return {"kind": "step", "step": click_step, "raw": raw}

    if verb in ("type", "type_text"):
        if not args:
            return None
        press_enter = False
        clear_first = False
        end_idx = len(args)
        while end_idx > 1:
            tok_val, was_q = args[end_idx - 1]
            low_t = tok_val.lower()
            if not was_q and low_t in ("enter", "press_enter"):
                press_enter = True
                end_idx -= 1
            elif not was_q and low_t in ("clear", "clear_first"):
                clear_first = True
                end_idx -= 1
            else:
                break
        text_val = _join(args[:end_idx])
        if not text_val:
            return None
        return {
            "kind": "step",
            "step": {
                "action": "type_text",
                "text": text_val,
                "press_enter": press_enter,
                "clear_first": clear_first,
            },
            "raw": raw,
        }

    if verb in ("press", "hotkey", "key"):
        keys_val = _join(args)
        if not keys_val:
            return None
        return {
            "kind": "step",
            "step": {"action": "hotkey", "keys": keys_val},
            "raw": raw,
        }

    if verb == "scroll":
        if not args:
            return None
        first_tok = args[0][0].strip().rstrip(",，").lower()
        rest_idx = 1
        if first_tok in ("down", "up"):
            sign = -1.0 if first_tok == "down" else 1.0
            dy_val = sign * 360.0
            if len(args) >= 2:
                try:
                    amt = float(args[1][0].rstrip(",，"))
                    if math.isfinite(amt) and amt != 0:
                        dy_val = sign * abs(amt)
                        rest_idx = 2
                except ValueError:
                    pass
        else:
            try:
                dy_val = float(first_tok)
            except ValueError:
                return None
            if not math.isfinite(dy_val):
                return None
        step: Dict[str, Any] = {"action": "scroll", "delta": dy_val, "scope": "window"}
        if len(args) >= rest_idx + 2:
            x_val = _parse_norm_coord_token(args[rest_idx][0])
            y_val = _parse_norm_coord_token(args[rest_idx + 1][0])
            if x_val is not None and y_val is not None:
                step["x_norm"] = x_val
                step["y_norm"] = y_val
        return {"kind": "step", "step": step, "raw": raw}

    if verb == "drag":
        if len(args) < 4:
            return None
        coords = [_parse_norm_coord_token(args[i][0]) for i in range(4)]
        if any(c is None for c in coords):
            return None
        return {
            "kind": "step",
            "step": {
                "action": "drag",
                "x1_norm": coords[0],
                "y1_norm": coords[1],
                "x2_norm": coords[2],
                "y2_norm": coords[3],
                "scope": "window",
            },
            "raw": raw,
        }

    if verb in ("open", "open_app"):
        app_name = _join(args)
        if not app_name:
            return None
        return {
            "kind": "step",
            "step": {"action": "open_app", "app_name": app_name},
            "raw": raw,
        }

    if verb in ("focus", "focus_window"):
        q_val = _join(args)
        if not q_val:
            return None
        return {
            "kind": "step",
            "step": {"action": "focus_window", "query": q_val},
            "raw": raw,
        }

    if verb in ("close", "close_window"):
        q_val = _join(args)
        if not q_val:
            return None
        return {
            "kind": "step",
            "step": {"action": "close_window", "query": q_val},
            "raw": raw,
        }

    if verb in ("url", "open_url"):
        if not args:
            return None
        raw_u = args[0][0].strip()
        if not raw_u:
            return None
        return {
            "kind": "step",
            "step": {"action": "open_url", "url": raw_u},
            "raw": raw,
        }

    if verb in ("search", "web_search"):
        if not args:
            return None
        engine = "google"
        q_tokens = list(args)
        if len(q_tokens) >= 2 and not q_tokens[0][1] and q_tokens[0][0].lower().startswith("engine="):
            cand_eng = q_tokens[0][0].split("=", 1)[1].strip().lower()
            if cand_eng in _LINE_CMD_ENGINES:
                engine = cand_eng
                q_tokens = q_tokens[1:]
        elif len(q_tokens) >= 2 and not q_tokens[-1][1] and q_tokens[-1][0].lower().startswith("engine="):
            cand_eng = q_tokens[-1][0].split("=", 1)[1].strip().lower()
            if cand_eng in _LINE_CMD_ENGINES:
                engine = cand_eng
                q_tokens = q_tokens[:-1]
        elif len(q_tokens) == 2 and q_tokens[0][1] and not q_tokens[1][1] and q_tokens[1][0].lower() in _LINE_CMD_ENGINES:
            engine = q_tokens[1][0].lower()
            q_tokens = q_tokens[:1]
        q_val = _join(q_tokens)
        if not q_val:
            return None
        return {
            "kind": "step",
            "step": {"action": "web_search", "query": q_val, "engine": engine},
            "raw": raw,
        }

    if verb in ("window", "window_action"):
        if not args:
            return None
        op = args[0][0].strip().lower()
        if op not in _LINE_CMD_WINDOW_OPS:
            return None
        target = _join(args[1:])
        return {
            "kind": "step",
            "step": {"action": "window_action", "window_action": op, "query": target},
            "raw": raw,
        }

    if verb == "clear_annotate":
        return {
            "kind": "step",
            "step": {"action": "annotate", "annotate_action": "clear"},
            "raw": raw,
        }

    if verb == "annotate":
        if not args:
            return None
        sub = args[0][0].strip().lower()
        if sub == "clear":
            return {
                "kind": "step",
                "step": {"action": "annotate", "annotate_action": "clear"},
                "raw": raw,
            }
        if sub in ("box", "draw_box"):
            if len(args) < 5:
                return None
            coords = [_parse_norm_coord_token(args[i][0]) for i in range(1, 5)]
            if any(c is None for c in coords):
                return None
            rem = list(args[5:])
            color = "cyan"
            if rem and not rem[-1][1] and _is_color_token(rem[-1][0]):
                color = rem[-1][0].strip().lower()
                rem = rem[:-1]
            return {
                "kind": "step",
                "step": {
                    "action": "annotate",
                    "annotate_action": "draw_box",
                    "x1": coords[0],
                    "y1": coords[1],
                    "x2": coords[2],
                    "y2": coords[3],
                    "text": _join(rem),
                    "color": color,
                    "scope": "window",
                },
                "raw": raw,
            }
        if sub in ("arrow", "draw_arrow"):
            if len(args) < 3:
                return None
            x1 = _parse_norm_coord_token(args[1][0])
            y1 = _parse_norm_coord_token(args[2][0])
            if x1 is None or y1 is None:
                return None
            x2: Optional[float] = None
            y2: Optional[float] = None
            rem_start = 3
            if len(args) >= 5:
                cx2 = _parse_norm_coord_token(args[3][0])
                cy2 = _parse_norm_coord_token(args[4][0])
                if cx2 is not None and cy2 is not None:
                    x2, y2 = cx2, cy2
                    rem_start = 5
            rem = list(args[rem_start:])
            color = "cyan"
            if rem and not rem[-1][1] and _is_color_token(rem[-1][0]):
                color = rem[-1][0].strip().lower()
                rem = rem[:-1]
            step_a: Dict[str, Any] = {
                "action": "annotate",
                "annotate_action": "draw_arrow",
                "x1": x1,
                "y1": y1,
                "text": _join(rem),
                "color": color,
                "scope": "window",
            }
            if x2 is not None and y2 is not None:
                step_a["x2"] = x2
                step_a["y2"] = y2
            return {"kind": "step", "step": step_a, "raw": raw}
        if sub == "label":
            if len(args) < 4:
                return None
            x1 = _parse_norm_coord_token(args[1][0])
            y1 = _parse_norm_coord_token(args[2][0])
            if x1 is None or y1 is None:
                return None
            rem = list(args[3:])
            color = "cyan"
            if len(rem) >= 2 and not rem[-1][1] and _is_color_token(rem[-1][0]):
                color = rem[-1][0].strip().lower()
                rem = rem[:-1]
            label_text = _join(rem)
            if not label_text:
                return None
            return {
                "kind": "step",
                "step": {
                    "action": "annotate",
                    "annotate_action": "label",
                    "x1": x1,
                    "y1": y1,
                    "text": label_text,
                    "color": color,
                    "scope": "window",
                },
                "raw": raw,
            }
        return None

    if verb == "wait":
        if not args:
            return None
        tok = args[0][0].strip().lower()
        mult = 1.0
        if tok.endswith("ms"):
            tok = tok[:-2]
        elif tok.endswith("s"):
            tok = tok[:-1]
            mult = 1000.0
        try:
            ms_val = float(tok) * mult
        except ValueError:
            return None
        if not math.isfinite(ms_val):
            return None
        ms_int = max(0, min(3000, int(round(ms_val))))
        return {
            "kind": "step",
            "step": {"action": "wait", "ms": ms_int},
            "raw": raw,
        }

    return None


def build_operate_desktop_tool_declaration() -> Dict[str, Any]:
    """Return the unified high-level Gemini Live Function Calling declaration for `operate_desktop`."""
    return {
        "name": OPERATE_DESKTOP_TOOL_NAME,
        "description": (
            "【Act-First 前台浏览器查询与通用桌面视觉操控引擎（嘴脑分离 · NON_BLOCKING 边说边做）】"
            "凡涉及实时信息查询与页面浏览（查天气、搜附近好吃的餐厅/点评、看开源大模型排行榜、查新闻/股价/攻略、打开网页）、"
            "以及一切本机桌面 GUI 操作（打开/切换/关闭/最小化/最大化/还原/左半屏/右半屏/居中/显示桌面/缩小一点/放大一点/调整大小、"
            "切歌/暂停/调音量、搜歌播放、点击按钮、输入文字、滚屏拖拽、透明点击穿透屏幕画框/箭头标注），"
            "一律立刻调用本工具交给前台独立视觉引擎（gui_agent）闭环执行（严禁凭记忆瞎答、严禁口头教用户自己去搜、严禁误派给后台 dispatch_to_orca）。"
            "本工具为 NON_BLOCKING 非阻塞异步执行：发起调用后你无需干等，可立即用简短口语回应一句（如「好，我马上在屏幕上帮你查」）并继续聆听；"
            "视觉引擎完成、需确认或消歧后会通过 WHEN_IDLE 回传真实结果与页面上看到的结论，由你自然口头汇报。"
            "若返回 `requires_confirmation=true` 和 `confirmation_token`，严禁擅自重试或声称完成，"
            "必须先用简短口语向用户确认，等用户明确同意后再携带 `confirmed=true` 与该 `confirmation_token` 重新调用。"
            "若返回 `status='disambiguation_required'`（`multiple_windows_matched`）与 `candidates`、`selection_token`，"
            "严禁盲切，应简短口语播报前 3-4 个编号与精简标题询问切到第几个，得到用户回复后携带 `selection_token` 与 `window_index`（或 `hwnd`）再次调用。"
        ),
        "behavior": "NON_BLOCKING",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "goal": {
                    "type": "STRING",
                    "description": "清晰完整的桌面操控或屏幕标注目标，例如「打开 QQ 音乐搜索并播放稻香」「把当前窗口缩小一点」「把当前窗口放左半屏」「切下一首歌」「用红框标出报错按钮」。",
                },
                "app_hint": {
                    "type": "STRING",
                    "description": "可选：目标应用或窗口名称提示（例如 QQ音乐、Chrome、记事本、VS Code）。",
                },
                "confirmed": {
                    "type": "BOOLEAN",
                    "description": "仅当此前调用返回 requires_confirmation=true 且用户已明确口头同意后传 true。",
                },
                "confirmation_token": {
                    "type": "STRING",
                    "description": "此前调用返回的 30 秒单次有效 confirmation_token；与 confirmed=true 配套使用。",
                },
                "selection_token": {
                    "type": "STRING",
                    "description": "此前调用返回 disambiguation_required 时的 30 秒有效 selection_token；与 window_index 或 hwnd 配套直达目标窗口。",
                },
                "window_index": {
                    "type": "INTEGER",
                    "description": "多窗口消歧时用户指定的候选编号（从 1 开始）。",
                },
                "hwnd": {
                    "type": "INTEGER",
                    "description": "可选：多窗口消歧后直接指定的窗口句柄。",
                },
            },
            "required": ["goal"],
        },
    }


def _strip_model_prefix(model: str) -> str:
    clean = str(model or "").strip()
    if clean.startswith("models/"):
        clean = clean[len("models/"):]
    return clean


def _validate_model_id(model: str, *, field_name: str, allow_empty: bool = False) -> str:
    clean = _strip_model_prefix(model)
    if not clean:
        if allow_empty:
            return ""
        raise ValueError(f"{field_name} 不能为空。")
    if len(clean) > 128 or any(ch.isspace() for ch in clean):
        raise ValueError(f"{field_name} 格式无效（不能包含空格且不超过 128 字符）。")
    return clean


def _validate_gui_provider(val: Optional[str], *, default: str = GUI_PROVIDER_GEMINI) -> str:
    clean = (val if val is not None else default).strip().lower()
    if clean in ("gemini", "gemini_native"):
        return GUI_PROVIDER_GEMINI
    if clean in ("openai", "openai_compat", "cpa", "cpa_compat"):
        return GUI_PROVIDER_OPENAI
    raise ValueError(f"gui_agent.provider 无效「{clean}」，支持：{', '.join(SUPPORTED_GUI_PROVIDERS)}")


def _validate_openai_api_format(val: Optional[str], *, default: str = DEFAULT_OPENAI_GUI_API_FORMAT) -> str:
    clean = (val if val is not None else default).strip().lower()
    if not clean:
        return default
    if clean in ("chat", "chat_completions", "completions"):
        return "chat_completions"
    if clean in ("responses", "response"):
        return "responses"
    if clean == "auto":
        return "auto"
    raise ValueError(f"openai_api_format 无效「{clean}」，支持：{', '.join(SUPPORTED_OPENAI_API_FORMATS)}")


def _validate_openai_service_tier(val: Optional[str], *, default: str = DEFAULT_OPENAI_GUI_SERVICE_TIER) -> str:
    clean = (val if val is not None else default).strip().lower()
    if not clean or clean in ("default", "none"):
        return "auto"
    if clean not in SUPPORTED_OPENAI_SERVICE_TIERS:
        raise ValueError(f"service_tier 无效「{clean}」，支持：{', '.join(SUPPORTED_OPENAI_SERVICE_TIERS)}")
    return clean


def _validate_env_var_name(val: Optional[str], *, default: str = DEFAULT_OPENAI_GUI_KEY_ENV) -> str:
    clean = (val if val is not None else default).strip()
    if not clean:
        return default
    if not _ENV_VAR_NAME_RE.match(clean):
        raise ValueError("api_key_env 必须是合法的环境变量名（仅字母/数字/下划线，禁止直接填明文密钥）。")
    return clean


def resolve_openai_compat_endpoint(base_url: str, api_format: str = "chat_completions") -> str:
    """Resolve `/v1/chat/completions` or `/v1/responses` URL cleanly from user/CPA base_url."""
    base = validate_http_base_url(base_url or DEFAULT_OPENAI_GUI_BASE_URL, field_name="gui_agent.openai_base_url")
    clean = base.rstrip("/")
    parsed = urlsplit(clean)
    path = (parsed.path or "").rstrip("/")
    fmt = "responses" if api_format == "responses" else "chat_completions"
    if fmt == "responses":
        if path.endswith("/responses"):
            return clean
        if path.endswith("/chat/completions"):
            return clean[: -len("/chat/completions")] + "/responses"
        if not path:
            return clean + "/v1/responses"
        return clean + "/responses"
    if path.endswith("/chat/completions"):
        return clean
    if path.endswith("/responses"):
        return clean[: -len("/responses")] + "/chat/completions"
    if not path:
        return clean + "/v1/chat/completions"
    return clean + "/chat/completions"


def _extract_openai_chat_response_text(data: Any) -> str:
    if not isinstance(data, dict):
        return ""
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    first = choices[0] if isinstance(choices[0], dict) else {}
    msg = first.get("message") if isinstance(first.get("message"), dict) else {}
    content = msg.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: List[str] = []
        for item in content:
            if isinstance(item, dict):
                txt = item.get("text")
                if isinstance(txt, str) and txt:
                    parts.append(txt)
            elif isinstance(item, str) and item:
                parts.append(item)
        return "".join(parts).strip()
    return ""


def _extract_openai_responses_text(data: Any) -> str:
    if not isinstance(data, dict):
        return ""
    out_txt = data.get("output_text")
    if isinstance(out_txt, str) and out_txt.strip():
        return out_txt.strip()
    outputs = data.get("output")
    if isinstance(outputs, list):
        parts: List[str] = []
        for item in outputs:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "output_text" and isinstance(item.get("text"), str):
                parts.append(item["text"])
                continue
            content = item.get("content")
            if isinstance(content, list):
                for c in content:
                    if not isinstance(c, dict):
                        continue
                    ctype = str(c.get("type") or "").lower()
                    if ctype in ("output_text", "text") and isinstance(c.get("text"), str):
                        parts.append(c["text"])
        joined = "".join(parts).strip()
        if joined:
            return joined
    return _extract_openai_chat_response_text(data)


def build_openai_chat_vision_payload(
    *,
    model: str,
    prompt_text: str,
    jpeg_bytes: bytes,
    reasoning_effort: str = DEFAULT_OPENAI_GUI_EFFORT,
    service_tier: str = DEFAULT_OPENAI_GUI_SERVICE_TIER,
    use_json_format: bool = True,
    use_max_completion_tokens: bool = False,
    include_temperature: bool = True,
    stream: bool = False,
    use_line_grammar: bool = False,
) -> Dict[str, Any]:
    """Construct standard OpenAI / CPA `/v1/chat/completions` multimodal vision payload."""
    img_b64 = base64.b64encode(jpeg_bytes).decode("ascii")
    sys_prompt = GUI_AGENT_STREAM_SYSTEM_PROMPT if use_line_grammar else GUI_AGENT_VISION_SYSTEM_PROMPT
    payload: Dict[str, Any] = {
        "model": _strip_model_prefix(model),
        "messages": [
            {"role": "system", "content": sys_prompt},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt_text},
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": f"data:image/jpeg;base64,{img_b64}",
                            "detail": "high",
                        },
                    },
                ],
            },
        ],
    }
    if stream:
        payload["stream"] = True
    if include_temperature:
        payload["temperature"] = 0.1
    if use_max_completion_tokens:
        payload["max_completion_tokens"] = 2048
    else:
        payload["max_tokens"] = 2048
    if use_json_format and not use_line_grammar:
        payload["response_format"] = {"type": "json_object"}
    if reasoning_effort:
        payload["reasoning_effort"] = reasoning_effort
    if service_tier and service_tier != "auto":
        payload["service_tier"] = service_tier
    return payload


def build_openai_responses_vision_payload(
    *,
    model: str,
    prompt_text: str,
    jpeg_bytes: bytes,
    reasoning_effort: str = DEFAULT_OPENAI_GUI_EFFORT,
    service_tier: str = DEFAULT_OPENAI_GUI_SERVICE_TIER,
    stream: bool = False,
    use_line_grammar: bool = False,
) -> Dict[str, Any]:
    """Construct OpenAI / CPA `/v1/responses` multimodal `input_image` vision payload."""
    img_b64 = base64.b64encode(jpeg_bytes).decode("ascii")
    sys_prompt = GUI_AGENT_STREAM_SYSTEM_PROMPT if use_line_grammar else GUI_AGENT_VISION_SYSTEM_PROMPT
    payload: Dict[str, Any] = {
        "model": _strip_model_prefix(model),
        "instructions": sys_prompt,
        "input": [
            {
                "role": "user",
                "content": [
                    {"type": "input_text", "text": prompt_text},
                    {
                        "type": "input_image",
                        "image_url": f"data:image/jpeg;base64,{img_b64}",
                        "detail": "high",
                    },
                ],
            }
        ],
        "max_output_tokens": 2048,
    }
    if stream:
        payload["stream"] = True
    if reasoning_effort:
        payload["reasoning"] = {"effort": reasoning_effort}
    if service_tier and service_tier != "auto":
        payload["service_tier"] = service_tier
    return payload


def _extract_gemini_response_text(data: Any) -> str:
    if not isinstance(data, dict):
        return ""
    cands = data.get("candidates")
    if not isinstance(cands, list) or not cands:
        return ""
    first = cands[0] if isinstance(cands[0], dict) else {}
    content = first.get("content") if isinstance(first.get("content"), dict) else {}
    parts = content.get("parts") if isinstance(content.get("parts"), list) else []
    out: List[str] = []
    for p in parts:
        if not isinstance(p, dict):
            continue
        if p.get("thought") is True:
            continue
        txt = p.get("text")
        if isinstance(txt, str) and txt:
            out.append(txt)
    return "".join(out).strip()


def parse_vision_plan_json(raw: Any) -> Dict[str, Any]:
    """Parse structured vision model output (dict or JSON string, tolerating fenced JSON)."""
    if isinstance(raw, dict):
        obj = dict(raw)
    else:
        text = str(raw or "").strip()
        if not text:
            raise ValueError("视觉模型返回空内容。")
        if text.startswith("```"):
            m = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.S | re.I)
            if m:
                text = m.group(1).strip()
        try:
            obj = json.loads(text)
        except ValueError:
            start = text.find("{")
            end = text.rfind("}")
            if start >= 0 and end > start:
                obj = json.loads(text[start : end + 1])
            else:
                raise ValueError(f"视觉模型输出无法解析为 JSON：{text[:120]}") from None

    if not isinstance(obj, dict):
        raise ValueError("视觉模型输出必须为 JSON 对象。")

    status = str(obj.get("status") or "").strip().lower()
    if status not in ("continue", "done", "need_confirm", "failed"):
        raise ValueError(f"视觉模型返回了无效的 status：{status!r}")

    steps = obj.get("steps")
    if steps is None:
        steps_list: List[Dict[str, Any]] = []
    elif isinstance(steps, list):
        steps_list = [dict(s) for s in steps if isinstance(s, dict)]
    else:
        steps_list = []

    return {
        "status": status,
        "thought": str(obj.get("thought") or "").strip(),
        "steps": steps_list,
        "message": str(obj.get("message") or "").strip(),
        "confirm_summary": str(obj.get("confirm_summary") or obj.get("action_summary") or "").strip(),
        "scope": str(obj.get("scope") or "").strip().lower(),
    }


_SECRET_SANITIZE_PATTERNS: Tuple[re.Pattern[str], ...] = (
    re.compile(r"AIza[0-9A-Za-z\-_]{10,}"),
    re.compile(r"sk-[0-9A-Za-z\-_]{10,}"),
    re.compile(r"(?i)bearer\s+[0-9A-Za-z\-_.~+/=]{8,}"),
    re.compile(r"(?i)(?:api[_-]?key|x-goog-api-key|key)\s*[:=]\s*[^\s&'\",;}{]+"),
)


def _sanitize_vision_error(exc_or_msg: Any, api_key: str = "") -> str:
    """Return a concise, secret-free error summary safe for audit_log and last_event."""
    raw = str(exc_or_msg or "").strip()
    if not raw:
        return ""
    if api_key:
        raw = raw.replace(api_key, "***")
    for pat in _SECRET_SANITIZE_PATTERNS:
        raw = pat.sub("***", raw)
    raw = re.sub(r"\s+", " ", raw).strip()
    return raw[:180]


def build_vision_request_payload(
    *,
    prompt_text: str,
    jpeg_bytes: bytes,
    thinking_level: str = DEFAULT_GUI_THINKING_LEVEL,
    use_thinking: bool = True,
    use_line_grammar: bool = False,
) -> Dict[str, Any]:
    """Construct the Gemini v1beta `:generateContent` / `:streamGenerateContent` multimodal payload."""
    img_b64 = base64.b64encode(jpeg_bytes).decode("ascii")
    gen_cfg: Dict[str, Any] = {
        "temperature": 0.1,
        "maxOutputTokens": 2048,
    }
    if not use_line_grammar:
        gen_cfg["responseMimeType"] = "application/json"
    if use_thinking and thinking_level:
        gen_cfg["thinkingConfig"] = {"thinkingLevel": thinking_level}
    sys_prompt = GUI_AGENT_STREAM_SYSTEM_PROMPT if use_line_grammar else GUI_AGENT_VISION_SYSTEM_PROMPT
    return {
        "systemInstruction": {
            "parts": [{"text": sys_prompt}],
        },
        "contents": [
            {
                "role": "user",
                "parts": [
                    {"text": prompt_text},
                    {
                        "inlineData": {
                            "mimeType": "image/jpeg",
                            "data": img_b64,
                        }
                    },
                ],
            }
        ],
        "generationConfig": gen_cfg,
    }


def _extract_frame_bbox_list(cap: Dict[str, Any]) -> Optional[List[int]]:
    """Extract canonical physical `[left, top, right, bottom]` list from a capture result."""
    meta = cap.get("capture_meta") if isinstance(cap.get("capture_meta"), dict) else {}
    for cand in (meta.get("bbox_list"), meta.get("bbox"), cap.get("frame_bbox"), cap.get("bbox")):
        if isinstance(cand, dict):
            try:
                l, t, r, b = int(cand["left"]), int(cand["top"]), int(cand["right"]), int(cand["bottom"])
            except (KeyError, TypeError, ValueError):
                continue
        elif isinstance(cand, (list, tuple)) and len(cand) == 4:
            try:
                l, t, r, b = int(cand[0]), int(cand[1]), int(cand[2]), int(cand[3])
            except (TypeError, ValueError):
                continue
        else:
            continue
        if (r - l) >= 16 and (b - t) >= 16:
            return [l, t, r, b]
    return None


def _clean_uia_target(raw: Any) -> Optional[Dict[str, str]]:
    """Accept only a small, declarative UIA selector; it is never executed as code."""
    if not isinstance(raw, dict):
        return None
    target: Dict[str, str] = {}
    for key in ("name", "automation_id"):
        value = str(raw.get(key) or "").strip()
        if value and len(value) <= 160:
            target[key] = value
    control_type = str(raw.get("control_type") or "").strip().lower()
    if control_type in _UIA_CONTROL_TYPES:
        target["control_type"] = control_type
    # A type alone is too broad to be a safe locator.
    return target if (target.get("name") or target.get("automation_id")) else None


def _uia_rect_in_frame(raw_rect: Any, frame_bbox: Optional[Sequence[int]]) -> Optional[Tuple[int, int, int, int]]:
    if not isinstance(raw_rect, (list, tuple)) or len(raw_rect) != 4:
        return None
    try:
        left, top, right, bottom = (int(round(float(v))) for v in raw_rect)
    except (TypeError, ValueError):
        return None
    if right - left < 5 or bottom - top < 5:
        return None
    if not isinstance(frame_bbox, (list, tuple)) or len(frame_bbox) != 4:
        return None
    try:
        f_left, f_top, f_right, f_bottom = (int(v) for v in frame_bbox)
    except (TypeError, ValueError):
        return None
    if f_right <= f_left or f_bottom <= f_top:
        return None
    # Require the complete UIA rectangle to be inside this exact visual frame.
    if left < f_left or top < f_top or right > f_right or bottom > f_bottom:
        return None
    return left, top, right, bottom


def _uia_hwnd_matches(located: Dict[str, Any], frame_hwnd: int) -> bool:
    if not frame_hwnd:
        return True
    root = int(located.get("root_hwnd") or 0)
    if root and root != frame_hwnd:
        return False
    child = int(located.get("hwnd") or 0)
    if not child or child == frame_hwnd:
        return True
    # A distinct HWND is valid only for a verified descendant of this UIA query root.
    if root != frame_hwnd or os.name != "nt":
        return False
    import ctypes

    return bool(ctypes.windll.user32.IsChild(ctypes.c_void_p(root), ctypes.c_void_p(child)))


_UIA_TIMEOUT = 1.2
_UIA_SCRIPT = r'''
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
function Find-Target($request) {
  $root = if ([int64]$request.hwnd -gt 0) {
    # Enter UIA via a CLR frame: the PowerShell dynamic call site can break .NET Framework's
    # default proxy initialization, making native buttons appear as generic panes.
    [System.Windows.Automation.AutomationElement].GetMethod('FromHandle').Invoke(
      $null, @([IntPtr]::new([int64]$request.hwnd)))
  } else {
    [System.Windows.Automation.AutomationElement]::RootElement
  }
  if ($null -eq $root) { throw 'uia_root_unavailable' }
  $conditions = [System.Collections.Generic.List[System.Windows.Automation.Condition]]::new()
  if ($request.target.automation_id) {
    $conditions.Add([System.Windows.Automation.PropertyCondition]::new(
      [System.Windows.Automation.AutomationElement]::AutomationIdProperty, [string]$request.target.automation_id))
  }
  if ($request.target.name) {
    $conditions.Add([System.Windows.Automation.PropertyCondition]::new(
      [System.Windows.Automation.AutomationElement]::NameProperty, [string]$request.target.name))
  }
  if ($request.target.control_type) {
    $field = [System.Windows.Automation.ControlType].GetField([string]$request.target.control_type, [System.Reflection.BindingFlags]'IgnoreCase,Public,Static')
    if ($null -eq $field) { throw 'uia_invalid_control_type' }
    $conditions.Add([System.Windows.Automation.PropertyCondition]::new(
      [System.Windows.Automation.AutomationElement]::ControlTypeProperty, $field.GetValue($null)))
  }
  $condition = if ($conditions.Count -eq 1) { $conditions[0] } else { [System.Windows.Automation.AndCondition]::new($conditions.ToArray()) }
  $matches = $root.FindAll([System.Windows.Automation.TreeScope]::Descendants, $condition)
  if ($matches.Count -ne 1) {
    return @{ok=$false; error_code='uia_not_unique'; match_count=[int]$matches.Count}
  }
  $element = $matches[0]
  $rect = $element.Current.BoundingRectangle
  if ($rect.IsEmpty -or $rect.Width -lt 5 -or $rect.Height -lt 5) { throw 'uia_invalid_rect' }
  @{ok=$true; rect=@([int][Math]::Round($rect.Left), [int][Math]::Round($rect.Top), [int][Math]::Round($rect.Right), [int][Math]::Round($rect.Bottom))
    hwnd=[int64]$element.Current.NativeWindowHandle
    root_hwnd=[int64]$root.Current.NativeWindowHandle
  }
}
while ($null -ne ($line = [Console]::In.ReadLine())) {
  $request = $line | ConvertFrom-Json
  try {
    $result = Find-Target $request
  } catch {
    $result = @{ok=$false; error_code='uia_lookup_failed'}
    $Error.Clear()
  }
  $result.request_id = $request.request_id
  [Console]::Out.WriteLine(($result | ConvertTo-Json -Compress))
  [Console]::Out.Flush()
  $line = $request = $result = $null
}
'''


class _UiaWorker:
    """Reuse only the hidden UIAutomationClient host, never an element or rectangle."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen] = None
        self._unused: Optional[threading.Event] = None

    @staticmethod
    def _start() -> subprocess.Popen:
        return subprocess.Popen(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", _UIA_SCRIPT],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

    def prepare(self) -> Optional[threading.Event]:
        """Overlap only process startup; no selector, UIA query or action until query()."""
        if self._proc is not None or not self._lock.acquire(blocking=False):
            return None
        if self._proc is not None:
            self._lock.release()
            return None
        owner = self._unused = threading.Event()

        def launch() -> None:
            try:
                self._proc = self._start()
            except (OSError, ValueError, RuntimeError):
                self._unused = None  # Best effort; query retains its timeout and fallback.
            finally:
                self._lock.release()
                if owner.is_set():
                    self.close_if_unused(owner)  # Cancelled while Popen was still in flight.

        # Reserve the normal query lock before spawning, so even an immediate reply
        # cannot race a second host into existence. Popen must not delay the request.
        try:
            threading.Thread(target=launch, daemon=True, name="gui-uia-start").start()
        except RuntimeError:
            self._unused = None
            self._lock.release()
            return None
        return owner

    def close_if_unused(self, owner: threading.Event) -> None:
        # Never stall cancellation on Popen or another manager's active query.
        owner.set()
        if self._unused is owner and self._lock.acquire(blocking=False):
            try:
                if self._unused is owner:
                    self._discard()
            finally:
                self._lock.release()

    def _discard(self) -> None:
        self._unused = None
        proc, self._proc = self._proc, None
        if proc is not None:
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            proc.stdout.close()
            proc.stdin.close()

    def close(self) -> None:
        with self._lock:
            self._discard()

    def query(self, target: Dict[str, str], hwnd: int) -> Dict[str, Any]:
        # One outstanding request. Lock contention and startup share the same deadline.
        deadline = time.monotonic() + _UIA_TIMEOUT
        if not self._lock.acquire(timeout=_UIA_TIMEOUT):
            return {"ok": False, "error_code": "uia_timeout"}
        try:
            if self._proc is not None and self._proc.poll() is not None:
                self._discard()
            if self._proc is None:
                self._proc = self._start()
            self._unused = None
            proc = self._proc
            request_id = uuid.uuid4().hex
            # ASCII survives Windows PowerShell's legacy code page; selectors never enter argv.
            payload = json.dumps({"request_id": request_id, "target": target, "hwnd": hwnd}, ensure_ascii=True)
            line = ""

            def exchange() -> None:
                nonlocal line
                try:
                    proc.stdin.write(payload + "\n")
                    proc.stdin.flush()
                    line = proc.stdout.readline(4096)
                except (OSError, ValueError):
                    pass  # Broken pipe or a timed-out worker; never log selector data.

            io = threading.Thread(target=exchange, daemon=True)
            io.start()
            io.join(max(0, deadline - time.monotonic()))
            if io.is_alive() or time.monotonic() >= deadline:
                self._discard()  # Kill before closing pipes to unblock pending I/O.
                io.join(timeout=0.1)
                return {"ok": False, "error_code": "uia_timeout"}
            try:
                result = json.loads(line) if line.endswith("\n") else None
            except ValueError:
                result = None
            if (isinstance(result, dict) and isinstance(result.get("ok"), bool)
                    and result.pop("request_id", None) == request_id):
                return result
            self._discard()
            return {"ok": False, "error_code": "uia_invalid_response"}
        except (OSError, ValueError, RuntimeError):
            self._discard()
            return {"ok": False, "error_code": "uia_unavailable"}
        finally:
            self._lock.release()


_uia_worker = _UiaWorker()
atexit.register(_uia_worker.close)


def _default_uia_locator(target: Dict[str, str], *, hwnd: int = 0) -> Dict[str, Any]:
    """Resolve one Windows UIA element without invoking it. Failure is intentionally non-fatal."""
    if os.name != "nt":
        return {"ok": False, "error_code": "uia_unsupported_os"}
    return _uia_worker.query(target, int(hwnd or 0))


def _is_retryable_vision_error(exc: Exception) -> Tuple[bool, str]:
    if isinstance(exc, HTTPStatusError):
        code = int(exc.status_code)
        if code in (429, 500, 502, 503, 504):
            return True, f"http_{code}"
        return False, f"http_{code}"
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return True, "timeout"
    msg_l = str(exc).lower()
    if any(tok in msg_l for tok in ("429", "503", "502", "504", "timed out", "timeout", "temporarily unavailable", "resource_exhausted", "overloaded")):
        return True, "transient_error"
    if isinstance(exc, (OSError, ConnectionError)):
        return True, "network_error"
    return False, "error"


def _is_thinking_config_unsupported_error(exc: Exception) -> bool:
    if not isinstance(exc, HTTPStatusError) or int(exc.status_code) != 400:
        return False
    hay = f"{exc} {exc.body}".lower()
    return any(tok in hay for tok in ("thinkingconfig", "thinkinglevel", "thinking_config", "thinking_level", "thinking is not supported"))


def _validate_gui_effort(value: str, provider: str) -> str:
    # "auto" is local to GUI requests; an explicit empty string still means omit.
    if value.strip().lower() == "auto":
        return "auto"
    if provider == GUI_PROVIDER_OPENAI:
        return validate_reasoning_effort(value)
    return validate_thinking_level(value)


def _gui_effort(provider: str, model: str, setting: str, *, planning: bool = False) -> str:
    """Resolve per attempt, never changing stored settings or probing unknown models."""
    model = _strip_model_prefix(model)
    if provider == GUI_PROVIDER_OPENAI and model in ("gpt-4o", "deepseek-vl"):
        return ""  # Even the legacy "none" is an unsupported parameter on these presets.
    if setting != "auto":
        return setting
    if provider == GUI_PROVIDER_OPENAI:
        if model not in (DEFAULT_OPENAI_GUI_MODEL, "gpt-5.4"):
            return ""
        return "low" if planning else DEFAULT_OPENAI_GUI_EFFORT
    if model not in RECOMMENDED_GUI_MODEL_IDS:
        return ""
    return DEFAULT_GUI_THINKING_LEVEL if planning else "minimal"


@dataclass
class GuiAgentConfig:
    provider: str = GUI_PROVIDER_GEMINI
    primary_model: str = DEFAULT_GUI_PRIMARY_MODEL
    fallback_model: str = DEFAULT_GUI_FALLBACK_MODEL
    max_rounds: int = DEFAULT_GUI_MAX_ROUNDS
    timeout_s: float = DEFAULT_GUI_TIMEOUT_S
    thinking_level: str = "auto"
    base_url: str = DEFAULT_GEMINI_BASE_URL
    openai_base_url: str = DEFAULT_OPENAI_GUI_BASE_URL
    openai_model: str = DEFAULT_OPENAI_GUI_MODEL
    openai_api_format: str = DEFAULT_OPENAI_GUI_API_FORMAT
    reasoning_effort: str = "auto"
    service_tier: str = DEFAULT_OPENAI_GUI_SERVICE_TIER
    openai_api_key_env: str = DEFAULT_OPENAI_GUI_KEY_ENV
    capture_max_width: int = DEFAULT_GUI_CAPTURE_MAX_WIDTH
    capture_quality: int = DEFAULT_GUI_CAPTURE_QUALITY

    def active_model_id(self) -> str:
        if self.provider == GUI_PROVIDER_OPENAI:
            return _strip_model_prefix(self.openai_model) or DEFAULT_OPENAI_GUI_MODEL
        return _strip_model_prefix(self.primary_model) or DEFAULT_GUI_PRIMARY_MODEL

    def public_dict(self) -> Dict[str, Any]:
        return {
            "provider": self.provider,
            "supported_providers": list(SUPPORTED_GUI_PROVIDERS),
            "primary_model": _strip_model_prefix(self.primary_model) or DEFAULT_GUI_PRIMARY_MODEL,
            "fallback_model": _strip_model_prefix(self.fallback_model),
            "active_model": self.active_model_id(),
            "max_rounds": int(self.max_rounds),
            "timeout_s": float(self.timeout_s),
            "thinking_level": self.thinking_level,
            "openai_base_url": self.openai_base_url,
            "openai_model": _strip_model_prefix(self.openai_model) or DEFAULT_OPENAI_GUI_MODEL,
            "openai_api_format": self.openai_api_format,
            "reasoning_effort": self.reasoning_effort,
            "service_tier": self.service_tier,
            "openai_api_key_env": self.openai_api_key_env,
            "capture_max_width": int(self.capture_max_width),
            "capture_quality": int(self.capture_quality),
            "recommended_models": [dict(m) for m in RECOMMENDED_GUI_AGENT_MODELS],
            "recommended_openai_models": [dict(m) for m in RECOMMENDED_OPENAI_GUI_MODELS],
        }


@dataclass
class _PendingGuiConfirmation:
    token: str
    goal: str
    app_hint: str
    summary: str
    source: str  # "vision_model" | "desktop_actions"
    pending_steps: List[Dict[str, Any]]
    intercepted_step_index: int
    created_at: float
    expires_at: float
    frame_bbox: Optional[List[int]] = None
    frame_scope: str = ""


_DESKTOP_WIDE_GOAL_RE = re.compile(
    r"(?:整个屏幕|全屏|整个桌面|桌面上|桌面图标|任务栏|多窗口|跨窗口|所有窗口|全部窗口|full\s*screen|entire\s*screen|desktop\s*icon)",
    re.I,
)

_WEB_LOOKUP_GOAL_RE = re.compile(
    r"(?:https?://|天气|气温|下雨|餐厅|美食|好吃的|点评|外卖|排行榜|榜单|排名|大模型排行|开源模型|"
    r"新闻|热搜|股价|汇率|攻略|百科|搜索|搜一下|查一下|查一查|查查|网页|网站|浏览器|"
    r"\b(?:weather|restaurant|leaderboard|benchmark|news|stock|price|search|google|bing|baidu|github|bilibili|youtube|zhihu)\b)",
    re.I,
)


def _is_web_lookup_goal(goal: str) -> bool:
    return bool(_WEB_LOOKUP_GOAL_RE.search(str(goal or "")))


# Only a hint for the first visual request, never an authorization or action router.
_PLAN_GOAL_RE = re.compile(
    r"先.{1,80}再|然后|接着|随后|[并再](?:且|去|把|点|搜|播|打开|输入|检查|导出|保存|按|切换|选择|复制|粘贴)|"
    r"跨(?:窗口|应用)|批量|逐个|分别|对比|比较|汇总|筛选|如果|发送|关闭窗口|"
    r"(?:这个|那个|这里|那里|它|弄一下|处理一下)[。！!？?]*$|\b(?:then|compare|batch|send|that|it)\b",
    re.I,
)


def _needs_first_round_plan(goal: str) -> bool:
    return bool(_PLAN_GOAL_RE.search(goal) or detect_high_risk_click(goal)[0])


# ── Conservative Zero-Vision Fast-Path & 20ms Instant Command Layer (v45) ──

_MULTI_STEP_CONNECTOR_RE = re.compile(
    r"(?:然后|并且|接着|再去|再点|再把|再搜|再播|并把|并点|并搜|并播|输入|搜索|搜一下|搜歌|查一下|点击|双击|右键|画框|标出|圈出|指向|打开.+并|play\s+\S+)",
    re.I,
)

_URL_SCHEME_PREFIX_RE = re.compile(r"^([a-zA-Z][a-zA-Z0-9+.-]*):")
_BARE_DOMAIN_RE = re.compile(
    r"^(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)+([a-zA-Z]{2,24})(?::\d{1,5})?(?:/[^\s]*)?$"
)
_LOCALHOST_URL_RE = re.compile(r"^localhost(?::\d{1,5})(?:/[^\s]*)?$", re.I)
_NON_DOMAIN_FILE_EXTS = frozenset(
    {
        "exe", "bat", "cmd", "ps1", "psm1", "vbs", "js", "ts", "jsx", "tsx", "py", "pyw",
        "txt", "md", "json", "yaml", "yml", "xml", "csv", "ini", "cfg", "log",
        "doc", "docx", "xls", "xlsx", "ppt", "pptx", "pdf",
        "png", "jpg", "jpeg", "gif", "webp", "svg", "bmp", "ico",
        "mp3", "mp4", "wav", "flac", "avi", "mkv", "mov",
        "zip", "rar", "7z", "tar", "gz", "lnk", "dll", "msi", "reg", "html", "htm", "css",
    }
)


def normalize_safe_instant_url(raw: str) -> Tuple[Optional[str], Optional[str]]:
    """Validate and normalize a bare domain or explicit URL for zero-model instant launch.

    Returns `(safe_url, error_code)`:
      - Valid `http://` or `https://` URL -> `(url, None)`
      - Valid bare domain (e.g. `github.com`, `bilibili.com/video`) -> `("https://" + domain, None)`
      - Dangerous / non-http(s) scheme (`javascript:`, `file:`, `data:`, `vbscript:`, etc.)
        -> `(None, "invalid_url_scheme")`
      - Not a URL/domain -> `(None, None)`
    """
    cand = str(raw or "").strip().strip("。！!？?，,；;\"'“”‘’()（）[]【】")
    if not cand or len(cand) > 2048 or any(ord(c) < 32 or c.isspace() for c in cand):
        return None, None

    m_scheme = _URL_SCHEME_PREFIX_RE.match(cand)
    if m_scheme:
        scheme = m_scheme.group(1).lower()
        if scheme in ("http", "https"):
            parsed = urlsplit(cand)
            if parsed.hostname:
                return cand, None
            return None, "invalid_url"
        # Windows drive path like C:\... is not a web URL, reject as unsafe scheme if file/js/etc.
        if len(scheme) == 1 and len(cand) >= 3 and cand[2] in ("\\", "/"):
            return None, "invalid_url_scheme"
        return None, "invalid_url_scheme"

    if _LOCALHOST_URL_RE.fullmatch(cand):
        return f"http://{cand}", None

    m_dom = _BARE_DOMAIN_RE.fullmatch(cand)
    if m_dom:
        tld = m_dom.group(1).lower()
        if tld in _NON_DOMAIN_FILE_EXTS:
            return None, None
        return f"https://{cand}", None

    return None, None


_BROWSER_NAV_FAST_PATTERNS: Tuple[Tuple[str, str, str], ...] = (
    ("ctrl+tab", "切换下一个标签页", r"(?:帮我|请)?(?:切到|切换到|切)?(?:下一个|下个)(?:标签页|标签|tab)[。！!？?]*|(?:next\s*tab)[。！!？?]*"),
    ("ctrl+shift+tab", "切换上一个标签页", r"(?:帮我|请)?(?:切到|切换到|切)?(?:上一个|上个)(?:标签页|标签|tab)[。！!？?]*|(?:prev(?:ious)?\s*tab)[。！!？?]*"),
    ("ctrl+t", "新建标签页", r"(?:帮我|请)?(?:新建|新开|打开新|开个新|开一个新|新)(?:标签页|标签|tab)[。！!？?]*|(?:new\s*tab)[。！!？?]*"),
    ("ctrl+r", "刷新当前页面", r"(?:帮我|请)?(?:刷新页面|刷新网页|刷新一下|刷新|重新加载|reload|refresh)[。！!？?]*"),
    ("alt+left", "网页后退", r"(?:帮我|请)?(?:网页后退|页面后退|后退一下|后退|返回上一页|上一页|go\s*back)[。！!？?]*"),
    ("alt+right", "网页前进", r"(?:帮我|请)?(?:网页前进|页面前进|前进一下|前进|go\s*forward)[。！!？?]*"),
    ("ctrl+=", "放大网页", r"(?:帮我|请)?(?:网页放大|放大网页|页面放大|放大页面|网页放大一点|页面放大一点|zoom\s*in)[。！!？?]*"),
    ("ctrl+-", "缩小网页", r"(?:帮我|请)?(?:网页缩小|缩小网页|页面缩小|缩小页面|网页缩小一点|页面缩小一点|zoom\s*out)[。！!？?]*"),
    ("ctrl+0", "恢复网页默认缩放", r"(?:帮我|请)?(?:恢复缩放|重置缩放|恢复默认缩放|恢复网页缩放|网页恢复默认大小|reset\s*zoom)[。！!？?]*"),
    ("ctrl+f", "打开页面查找", r"(?:帮我|请)?(?:页面查找|页内查找|网页查找|在页面查找|查找页面|find\s*in\s*page)[。！!？?]*"),
)


def _match_fast_path(
    goal: str,
    app_hint: str = "",
    *,
    foreground_window: Optional[Dict[str, Any]] = None,
    last_scroll: Optional[Dict[str, Any]] = None,
    now: Optional[float] = None,
) -> Optional[Tuple[str, Dict[str, Any]]]:
    """Match unambiguous single-step 20ms instant commands that need zero vision latency.

    Returns `(kind, args)` or `None` to enter the full visual closed-loop.
    Browser navigation shortcuts strictly require `is_known_browser_window(foreground_window)`
    and safely return `None` (falling back to visual model) on non-browser windows.
    """
    clean = str(goal or "").strip()
    if not clean:
        return None

    # 0. Direct URL / bare-domain instant open (allowed up to 240 chars; strictly validates http/https!)
    if len(clean) <= 240 and not _MULTI_STEP_CONNECTOR_RE.search(clean):
        m_url_cmd = re.fullmatch(
            r"(?:(?:帮我|请)?(?:打开|访问|进入|去|浏览|open|visit|go\s*to)\s*(?:一下|网页|网站)?\s*)?(?P<target>\S+)[。！!？?]*",
            clean,
            re.I,
        )
        if m_url_cmd:
            raw_target = (m_url_cmd.group("target") or "").strip()
            safe_url, url_err = normalize_safe_instant_url(raw_target)
            if url_err == "invalid_url_scheme":
                return ("open_url", {"url": raw_target, "unsafe_scheme": True})
            if safe_url:
                return ("open_url", {"url": safe_url})

    if len(clean) > 48:
        return None
    if _MULTI_STEP_CONNECTOR_RE.search(clean):
        return None

    low = clean.lower()

    # 0b. Scroll instant commands + 15s scroll memory ("再来一点" / "再滚一点" / "继续滑")
    if re.fullmatch(
        r"(?:帮我|请)?(?:往下滑|向下滚|往下滚|向下滑|下滑|下滚|往下滚一下|向下滚动|往下滑一点|向下翻|往下翻|scroll\s*down)[。！!？?]*",
        low,
    ):
        return ("scroll", {"delta": -480, "direction": "down", "label": "向下滚动"})
    if re.fullmatch(
        r"(?:帮我|请)?(?:向上滑|往上滚|往上滑|向上滚|上滑|上滚|往上滚一下|向上滚动|往上滑一点|向上翻|往上翻|scroll\s*up)[。！!？?]*",
        low,
    ):
        return ("scroll", {"delta": 480, "direction": "up", "label": "向上滚动"})
    if re.fullmatch(
        r"(?:帮我|请)?(?:滚到底|滑到底|拉到底|滚到底部|滑到底部|到底部|scroll\s*(?:to\s*)?bottom)[。！!？?]*",
        low,
    ):
        return ("scroll", {"delta": -3600, "direction": "down", "extreme": "bottom", "label": "滚动到底部"})
    if re.fullmatch(
        r"(?:帮我|请)?(?:回到顶部|滚到顶部|滑到顶部|滚到头|滑到头|拉到顶|回顶部|scroll\s*(?:to\s*)?top)[。！!？?]*",
        low,
    ):
        return ("scroll", {"delta": 3600, "direction": "up", "extreme": "top", "label": "回到顶部"})

    cur_now = time.monotonic() if now is None else float(now)
    scroll_mem_fresh = (
        isinstance(last_scroll, dict)
        and int(last_scroll.get("delta") or 0) != 0
        and 0.0 <= (cur_now - float(last_scroll.get("ts") or 0.0)) <= SCROLL_MEMORY_TTL_S
    )

    if re.fullmatch(
        r"(?:帮我|请)?(?:再来一点|再滚一点|再滑一点|稍微再滚一点|再往下一点|再往上一点|再往下滚一点|再往上滚一点|scroll\s*a\s*bit\s*more)[。！!？?]*",
        low,
    ):
        explicit_dir: Optional[str] = None
        if any(k in clean for k in ("往下", "向下")):
            explicit_dir = "down"
        elif any(k in clean for k in ("往上", "向上")):
            explicit_dir = "up"
        if scroll_mem_fresh and isinstance(last_scroll, dict):
            prev_d = int(last_scroll["delta"])
            sign = (-1 if explicit_dir == "down" else (1 if explicit_dir == "up" else (-1 if prev_d < 0 else 1)))
            mag = max(120, min(600, int(round(abs(prev_d) * 0.5))))
            return (
                "scroll",
                {
                    "delta": sign * mag,
                    "direction": "down" if sign < 0 else "up",
                    "from_memory": True,
                    "half_step": True,
                    "label": "继续微调滚动",
                },
            )
        if explicit_dir is not None:
            return (
                "scroll",
                {
                    "delta": -240 if explicit_dir == "down" else 240,
                    "direction": explicit_dir,
                    "from_memory": False,
                    "half_step": True,
                    "label": "微调滚动",
                },
            )
        return None

    if re.fullmatch(
        r"(?:帮我|请)?(?:继续滑|继续滚|继续滚动|继续往下滑|继续往上滑|继续往下滚|继续往上滚|再滚一下|再滑一下|keep\s*scrolling)[。！!？?]*",
        low,
    ):
        explicit_dir = None
        if any(k in clean for k in ("往下", "向下")):
            explicit_dir = "down"
        elif any(k in clean for k in ("往上", "向上")):
            explicit_dir = "up"
        if scroll_mem_fresh and isinstance(last_scroll, dict):
            prev_d = int(last_scroll["delta"])
            sign = (-1 if explicit_dir == "down" else (1 if explicit_dir == "up" else (-1 if prev_d < 0 else 1)))
            mag = max(240, min(960, abs(prev_d)))
            return (
                "scroll",
                {
                    "delta": sign * mag,
                    "direction": "down" if sign < 0 else "up",
                    "from_memory": True,
                    "half_step": False,
                    "label": "继续滚动",
                },
            )
        if explicit_dir is not None:
            return (
                "scroll",
                {
                    "delta": -480 if explicit_dir == "down" else 480,
                    "direction": explicit_dir,
                    "from_memory": False,
                    "half_step": False,
                    "label": "继续滚动",
                },
            )
        return None

    # 0c. Browser-context-aware navigation hotkeys (strictly ONLY when foreground window is a known browser!)
    for b_keys, b_label, b_pat in _BROWSER_NAV_FAST_PATTERNS:
        if re.fullmatch(b_pat, low):
            if is_known_browser_window(foreground_window):
                proc_name = str((foreground_window or {}).get("process_name") or "")
                return (
                    "hotkey",
                    {
                        "keys": b_keys,
                        "label": b_label,
                        "browser_only": True,
                        "browser_process": proc_name,
                    },
                )
            # Non-browser foreground window: NEVER press browser shortcut; fall back safely to vision model!
            return None

    # 1. Media & volume hotkeys (zero vision overhead)
    if re.fullmatch(r"(?:帮我|请)?(?:下一首|下一曲|切下一首|切歌|换一首歌|切到下一首|next\s*track)[。！!？?]*", low):
        return ("hotkey", {"keys": "media_next", "label": "切到下一首"})
    if re.fullmatch(r"(?:帮我|请)?(?:上一首|上一曲|切上一首|切回上一首|prev(?:ious)?\s*track)[。！!？?]*", low):
        return ("hotkey", {"keys": "media_prev", "label": "切回上一首"})
    if re.fullmatch(r"(?:帮我|请)?(?:暂停|暂停播放|暂停音乐|继续播放|恢复播放|播放暂停|play\s*pause)[。！!？?]*", low):
        return ("hotkey", {"keys": "media_play_pause", "label": "暂停/继续播放"})
    if re.fullmatch(r"(?:帮我|请)?(?:调大音量|声音大一点|大声点|音量加|音量调大|volume\s*up)[。！!？?]*", low):
        return ("hotkey", {"keys": "volume_up", "label": "调大音量"})
    if re.fullmatch(r"(?:帮我|请)?(?:调小音量|声音小一点|小声点|音量减|音量调小|volume\s*down)[。！!？?]*", low):
        return ("hotkey", {"keys": "volume_down", "label": "调小音量"})
    if re.fullmatch(r"(?:帮我|请)?(?:静音|取消静音|关掉声音|mute|unmute)[。！!？?]*", low):
        return ("hotkey", {"keys": "volume_mute", "label": "静音切换"})

    # 2. Clear screen annotations
    if re.fullmatch(r"(?:帮我|请)?(?:清空|清除|取消|关闭)(?:屏幕)?(?:所有|全部)?(?:标注|画框|箭头|高亮)[。！!？?]*", low):
        return ("clear_overlay", {})

    # 3. Single-step explicit window actions
    if re.fullmatch(r"(?:帮我|请)?(?:显示桌面|返回桌面|回到桌面|全部最小化|最小化全部窗口?)[。！!？?]*", low):
        return ("window_action", {"action": "show_desktop", "query": ""})

    wa_patterns: Tuple[Tuple[str, str], ...] = (
        ("minimize", r"(?:帮我|请)?(?:把(?P<q1>.{0,24}?)(?:窗口|窗|框|界面)?最小化|最小化(?P<q2>.{0,24}?)(?:窗口|窗|框|界面)?|收起(?P<q3>.{0,24}?)(?:窗口|窗|框|界面)?)[。！!？?]*"),
        ("maximize", r"(?:帮我|请)?(?:把(?P<q1>.{0,24}?)(?:窗口|窗|框|界面)?最大化|最大化(?P<q2>.{0,24}?)(?:窗口|窗|框|界面)?)[。！!？?]*"),
        ("restore", r"(?:帮我|请)?(?:把(?P<q1>.{0,24}?)(?:窗口|窗|框|界面)?还原|还原(?P<q2>.{0,24}?)(?:窗口|窗|框|界面)?)[。！!？?]*"),
        ("snap_left", r"(?:帮我|请)?(?:把(?P<q1>.{0,24}?)(?:窗口|窗|框|界面)?(?:放到?|靠|移到)?左半屏|(?P<q2>.{0,24}?)(?:窗口|窗|框|界面)?左分屏)[。！!？?]*"),
        ("snap_right", r"(?:帮我|请)?(?:把(?P<q1>.{0,24}?)(?:窗口|窗|框|界面)?(?:放到?|靠|移到)?右半屏|(?P<q2>.{0,24}?)(?:窗口|窗|框|界面)?右分屏)[。！!？?]*"),
        ("center", r"(?:帮我|请)?(?:把(?P<q1>.{0,24}?)(?:窗口|窗|框|界面)?(?:屏幕)?居中|居中(?P<q2>.{0,24}?)(?:窗口|窗|框|界面)?)[。！!？?]*"),
        (
            "shrink",
            r"(?:帮我|请)?(?:"
            r"把(?P<q1>.{0,24}?)(?:窗口|窗|框|界面|页面)?(?:缩小一点|缩小点|缩小|变小一点|变小|小一点)"
            r"|(?P<q3>.{0,20}?)(?:窗口|窗|框|界面|页面)(?:缩小一点|缩小点|缩小|变小一点|变小|小一点)"
            r"|(?:缩小一点|缩小点|缩小|变小一点|变小)(?P<q2>.{0,24}?)(?:窗口|窗|框|界面|页面)?"
            r")[。！!？?]*",
        ),
        (
            "enlarge",
            r"(?:帮我|请)?(?:"
            r"把(?P<q1>.{0,24}?)(?:窗口|窗|框|界面|页面)?(?:放大一点|放大点|放大|变大一点|变大|大一点)"
            r"|(?P<q3>.{0,20}?)(?:窗口|窗|框|界面|页面)(?:放大一点|放大点|放大|变大一点|变大|大一点)"
            r"|(?:放大一点|放大点|放大|变大一点|变大)(?P<q2>.{0,24}?)(?:窗口|窗|框|界面|页面)?"
            r")[。！!？?]*",
        ),
    )
    _GENERIC_WINDOW_TOKENS = ("当前", "这个", "当前这个", "那个", "它", "窗口", "窗", "框", "界面", "页面")
    for wa_op, pat in wa_patterns:
        m = re.fullmatch(pat, clean)
        if m:
            raw_q = next((v for v in m.groupdict().values() if v), "").strip()
            if wa_op in ("shrink", "enlarge") and any(bad in raw_q for bad in ("声音", "音量", "字体", "字号", "图片", "画面", "网页", "文字")):
                continue
            cleaned_q = clean_app_or_window_query(raw_q)["cleaned"] if raw_q else ""
            if raw_q in _GENERIC_WINDOW_TOKENS or cleaned_q in _GENERIC_WINDOW_TOKENS:
                cleaned_q = ""
            eff_q = cleaned_q or str(app_hint or "").strip()
            return ("window_action", {"action": wa_op, "query": eff_q})

    # 3b. Explicit resize with percentage or scale (e.g. "把记事本窗口调整大小为60%" / "把框调整大小到 70%")
    m_resize = re.fullmatch(
        r"(?:帮我|请)?(?:把(?P<q1>.{0,24}?)(?:窗口|窗|框|界面)?(?:调整大小|改大小|调整尺寸|缩放)(?:到|为)?|(?:调整大小|调整尺寸|缩放)(?P<q2>.{0,24}?)(?:窗口|窗|框|界面)?(?:到|为)?)\s*(?P<num>\d+(?:\.\d+)?)\s*(?P<pct>%|％|倍)?[。！!？?]*",
        clean,
    )
    if m_resize:
        raw_q = (m_resize.group("q1") or m_resize.group("q2") or "").strip()
        cleaned_q = clean_app_or_window_query(raw_q)["cleaned"] if raw_q else ""
        if raw_q in _GENERIC_WINDOW_TOKENS or cleaned_q in _GENERIC_WINDOW_TOKENS:
            cleaned_q = ""
        eff_q = cleaned_q or str(app_hint or "").strip()
        val = float(m_resize.group("num"))
        unit = m_resize.group("pct") or ""
        if unit in ("%", "％"):
            return ("window_action", {"action": "resize", "query": eff_q, "width_pct": val, "height_pct": val})
        return ("window_action", {"action": "resize", "query": eff_q, "scale": val})

    # 4. Single-step explicit close window (still goes through desktop_close_window confirmation & self-protection!)
    m_close = re.fullmatch(
        r"(?:帮我|请)?(?:关闭|关掉)(?P<q>.{1,24}?)(?:窗口|应用|软件)?[。！!？?]*",
        clean,
    )
    if m_close:
        raw_q = (m_close.group("q") or "").strip()
        if raw_q and raw_q not in ("声音", "音乐", "麦克风", "看屏", "盯屏", "连续对话", "静音"):
            cleaned_q = clean_app_or_window_query(raw_q)["cleaned"]
            eff_q = "" if raw_q in ("当前", "这个", "当前这个") else (cleaned_q or raw_q)
            eff_q = eff_q or str(app_hint or "").strip()
            if eff_q:
                return ("close_window", {"query": eff_q})

    # 5. Single-step explicit focus window (zero visual latency)
    m_focus = re.fullmatch(
        r"(?:帮我|请)?(?:切换到|切到|切回|切换回|转到|聚焦到|聚焦|回到|切去)(?P<q>.{1,28}?)[。！!？?]*",
        clean,
    )
    if m_focus:
        raw_q = (m_focus.group("q") or "").strip()
        cleaned_q = clean_app_or_window_query(raw_q)["cleaned"] or raw_q
        if cleaned_q and cleaned_q not in ("桌面", "下一首", "上一首", "本地模式", "本地双脑", "中文", "英文"):
            return ("focus_window", {"query": cleaned_q})

    # 6. Single-step explicit open app (zero visual latency; L1 running/tray -> L2 AppIndex -> L3 fuzzy)
    m_open = re.fullmatch(
        r"(?:帮我|请)?(?:打开|启动|开启)(?:一下)?(?P<q>.{1,28}?)[。！!？?]*",
        clean,
    )
    if m_open:
        raw_q = (m_open.group("q") or "").strip()
        cleaned_q = clean_app_or_window_query(raw_q)["cleaned"] or raw_q
        _NON_APP_OPEN_EXCLUDE = (
            "麦克风", "麦", "连续对话", "免提", "看屏", "盯屏", "持续盯屏", "声音", "静音",
            "防打扰", "免打扰", "设置抽屉", "控制台", "指挥台", "菜单", "右键菜单", "下拉框",
            "网页", "链接", "这个按钮", "那个按钮", "新标签页", "标签页",
            "天气", "排行榜", "榜单", "餐厅", "美食", "点评", "新闻", "股价", "攻略",
        )
        if cleaned_q and not any(ex in raw_q or ex == cleaned_q for ex in _NON_APP_OPEN_EXCLUDE):
            return ("open_app", {"app_name": cleaned_q})

    return None


class GuiAgentManager:
    """Standalone general-purpose visual GUI engine with auto-failover and safety guardrails."""

    def __init__(
        self,
        *,
        desktop_actions: DesktopActionManager,
        screen_vision: ScreenVisionManager,
        screen_overlay: Optional[Any] = None,
        config_path: Optional[Path] = None,
        api_key_resolver: Optional[Callable[[], Tuple[str, str]]] = None,
        vision_caller: Optional[Callable[..., Any]] = None,
        uia_locator: Optional[Callable[..., Dict[str, Any]]] = None,
        on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
        on_state_change: Optional[Callable[[bool, Dict[str, Any]], None]] = None,
        allow_external: bool = True,
        enable_fast_path: bool = True,
        enable_uia_overlap: bool = False,
        confirmation_ttl_s: float = DEFAULT_GUI_CONFIRM_TTL_S,
        primary_429_cooldown_s: float = DEFAULT_PRIMARY_429_COOLDOWN_S,
        base_url: Optional[str] = None,
        user_habits: Optional[Any] = None,
        speculative_early_act: Optional[Any] = None,
    ):
        self.desktop_actions = desktop_actions
        self.screen_vision = screen_vision
        self.screen_overlay = screen_overlay
        self.user_habits = user_habits
        self.speculative_early_act = speculative_early_act
        self.config_path = Path(config_path) if config_path is not None else None
        self._api_key_resolver = api_key_resolver
        self._vision_caller = vision_caller
        self._uia_locator = uia_locator or _default_uia_locator
        self._enable_uia_overlap = enable_uia_overlap and uia_locator is None and vision_caller is None
        self._on_event = on_event
        self._on_state_change = on_state_change
        self._allow_external = bool(allow_external)
        self._enable_fast_path = bool(enable_fast_path)
        self._confirmation_ttl_s = max(0.05, float(confirmation_ttl_s))
        self._primary_429_cooldown_s = max(0.0, float(primary_429_cooldown_s))

        self._lock = threading.RLock()
        self._run_lock = threading.Lock()
        self.config = GuiAgentConfig(
            primary_model=(os.environ.get("PARASITE_GUI_PRIMARY_MODEL") or "").strip() or DEFAULT_GUI_PRIMARY_MODEL,
            fallback_model=(os.environ.get("PARASITE_GUI_FALLBACK_MODEL") or "").strip() or DEFAULT_GUI_FALLBACK_MODEL,
            base_url=(base_url or os.environ.get("PARASITE_GEMINI_BASE_URL") or DEFAULT_GEMINI_BASE_URL).strip().rstrip("/"),
        )
        # Volatile in-memory OpenAI/CPA API key (NEVER persisted to disk or exposed in snapshots/errors)
        self._openai_memory_api_key: str = ""
        self._abort_epoch: int = 0
        self._active_aborts: List[AbortToken] = []
        self._pending_confirmations: Dict[str, _PendingGuiConfirmation] = {}

        # Primary HTTP 429 in-memory cooldown state (v42)
        self._primary_cooldown_until: float = 0.0
        self._primary_cooldown_model: str = ""
        self._primary_cooldown_reason: str = ""

        # Recent 15s scroll memory for instant "再来一点 / 继续滑" follow-ups (v45)
        self._last_scroll_memory: Optional[Dict[str, Any]] = None

        # Live runtime telemetry
        self._active: bool = False
        self._current_goal: str = ""
        self._current_round: int = 0
        self._current_model: str = ""
        self._last_goal: str = ""
        self._last_status: str = "idle"
        self._last_rounds: int = 0
        self._last_model_used: str = ""
        self._last_message: str = ""
        self._last_round_ms: Optional[float] = None
        self._last_first_action_ms: Optional[float] = None
        self._last_primary_error_reason: str = ""
        self._last_event: Optional[Dict[str, Any]] = None
        self._audit_log: Deque[Dict[str, Any]] = deque(maxlen=MAX_GUI_AUDIT_LOG)
        self._stats: Dict[str, Any] = {
            "runs": 0,
            "succeeded": 0,
            "failed": 0,
            "need_confirm": 0,
            "disambiguation_required": 0,
            "paused_by_user": 0,
            "emergency_stopped": 0,
            "fast_path_hits": 0,
            "failovers": 0,
            "primary_429_hits": 0,
            "cooldown_skips": 0,
            "stream_lines_executed": 0,
            "first_action_ms": None,
            "uia_locator_hits": 0,
            "uia_locator_fallbacks": 0,
        }
        self._load()

    @property
    def active(self) -> bool:
        with self._lock:
            return bool(self._active)

    def clear_primary_cooldown(self) -> None:
        with self._lock:
            self._primary_cooldown_until = 0.0
            self._primary_cooldown_model = ""
            self._primary_cooldown_reason = ""

    def _is_primary_in_cooldown_locked(self, primary: str, now: Optional[float] = None) -> Tuple[bool, float]:
        cur = time.monotonic() if now is None else now
        if self._primary_cooldown_model == primary and cur < self._primary_cooldown_until:
            return True, max(0.0, self._primary_cooldown_until - cur)
        return False, 0.0

    # ── Persistence under desktop-control.json -> "gui_agent" (zero secrets) ──

    def _load(self) -> None:
        if self.config_path is None or not self.config_path.is_file():
            return
        try:
            data = json.loads(self.config_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(data, dict):
            return
        ga = data.get("gui_agent")
        if not isinstance(ga, dict):
            return
        if isinstance(ga.get("provider"), str) and ga["provider"].strip():
            try:
                self.config.provider = _validate_gui_provider(ga["provider"])
            except ValueError:
                pass
        if isinstance(ga.get("primary_model"), str) and ga["primary_model"].strip():
            try:
                self.config.primary_model = _validate_model_id(ga["primary_model"], field_name="primary_model")
            except ValueError:
                pass
        if isinstance(ga.get("fallback_model"), str):
            try:
                self.config.fallback_model = _validate_model_id(
                    ga["fallback_model"], field_name="fallback_model", allow_empty=True
                )
            except ValueError:
                pass
        if isinstance(ga.get("max_rounds"), int) and 1 <= ga["max_rounds"] <= 12:
            self.config.max_rounds = int(ga["max_rounds"])
        if isinstance(ga.get("timeout_s"), (int, float)) and 3.0 <= float(ga["timeout_s"]) <= 120.0:
            self.config.timeout_s = round(float(ga["timeout_s"]), 1)
        if isinstance(ga.get("thinking_level"), str):
            try:
                self.config.thinking_level = _validate_gui_effort(ga["thinking_level"], GUI_PROVIDER_GEMINI)
            except ValueError:
                pass
        if isinstance(ga.get("openai_base_url"), str) and ga["openai_base_url"].strip():
            try:
                self.config.openai_base_url = validate_http_base_url(
                    ga["openai_base_url"], field_name="gui_agent.openai_base_url"
                )
            except ValueError:
                pass
        if isinstance(ga.get("openai_model"), str) and ga["openai_model"].strip():
            try:
                self.config.openai_model = _validate_model_id(ga["openai_model"], field_name="openai_model")
            except ValueError:
                pass
        if isinstance(ga.get("openai_api_format"), str) and ga["openai_api_format"].strip():
            try:
                self.config.openai_api_format = _validate_openai_api_format(ga["openai_api_format"])
            except ValueError:
                pass
        if isinstance(ga.get("reasoning_effort"), str):
            try:
                self.config.reasoning_effort = _validate_gui_effort(ga["reasoning_effort"], GUI_PROVIDER_OPENAI)
            except ValueError:
                pass
        if isinstance(ga.get("service_tier"), str):
            try:
                self.config.service_tier = _validate_openai_service_tier(ga["service_tier"])
            except ValueError:
                pass
        if isinstance(ga.get("openai_key_env"), str) and ga["openai_key_env"].strip():
            try:
                self.config.openai_api_key_env = _validate_env_var_name(ga["openai_key_env"])
            except ValueError:
                pass
        elif isinstance(ga.get("openai_api_key_env"), str) and ga["openai_api_key_env"].strip():
            try:
                self.config.openai_api_key_env = _validate_env_var_name(ga["openai_api_key_env"])
            except ValueError:
                pass
        if isinstance(ga.get("capture_max_width"), int) and 480 <= ga["capture_max_width"] <= 2560:
            self.config.capture_max_width = int(ga["capture_max_width"])
        if isinstance(ga.get("capture_quality"), int) and 30 <= ga["capture_quality"] <= 95:
            self.config.capture_quality = int(ga["capture_quality"])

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
        existing.setdefault("desktop_control_enabled", bool(self.desktop_actions.desktop_control_enabled))
        existing.setdefault("confirm_high_risk", bool(self.desktop_actions.confirm_high_risk))
        existing["version"] = DESKTOP_CONTROL_VERSION
        # STRICT ZERO-SECRET PERSISTENCE: NEVER persist any api_key!
        ga_saved: Dict[str, Any] = {
            "provider": self.config.provider,
            "primary_model": self.config.primary_model,
            "fallback_model": self.config.fallback_model,
            "max_rounds": int(self.config.max_rounds),
            "timeout_s": float(self.config.timeout_s),
            "thinking_level": self.config.thinking_level,
            "capture_max_width": int(self.config.capture_max_width),
            "capture_quality": int(self.config.capture_quality),
        }
        has_custom_openai = (
            self.config.provider == GUI_PROVIDER_OPENAI
            or self.config.openai_base_url != DEFAULT_OPENAI_GUI_BASE_URL
            or self.config.openai_model != DEFAULT_OPENAI_GUI_MODEL
            or self.config.openai_api_format != DEFAULT_OPENAI_GUI_API_FORMAT
            or self.config.reasoning_effort != "auto"
            or self.config.service_tier != DEFAULT_OPENAI_GUI_SERVICE_TIER
            or self.config.openai_api_key_env != DEFAULT_OPENAI_GUI_KEY_ENV
        )
        if has_custom_openai:
            ga_saved.update(
                {
                    "openai_base_url": self.config.openai_base_url,
                    "openai_model": self.config.openai_model,
                    "openai_api_format": self.config.openai_api_format,
                    "reasoning_effort": self.config.reasoning_effort,
                    "service_tier": self.config.service_tier,
                    "openai_key_env": self.config.openai_api_key_env,
                }
            )
        existing["gui_agent"] = ga_saved
        try:
            self.config_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.config_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(existing, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            tmp.replace(self.config_path)
        except OSError:
            pass

    def update_config(
        self,
        *,
        provider: Optional[str] = None,
        primary_model: Optional[str] = None,
        fallback_model: Optional[str] = None,
        max_rounds: Optional[int] = None,
        timeout_s: Optional[float] = None,
        thinking_level: Optional[str] = None,
        openai_base_url: Optional[str] = None,
        openai_model: Optional[str] = None,
        openai_api_format: Optional[str] = None,
        reasoning_effort: Optional[str] = None,
        service_tier: Optional[str] = None,
        openai_api_key_env: Optional[str] = None,
        openai_api_key: Optional[str] = None,
        clear_openai_api_key: bool = False,
        capture_max_width: Optional[int] = None,
        capture_quality: Optional[int] = None,
    ) -> Dict[str, Any]:
        with self._lock:
            if provider is not None:
                self.config.provider = _validate_gui_provider(provider)
            if primary_model is not None:
                new_pm = _validate_model_id(primary_model, field_name="primary_model")
                if new_pm != self.config.primary_model:
                    self._primary_cooldown_until = 0.0
                    self._primary_cooldown_model = ""
                    self._primary_cooldown_reason = ""
                self.config.primary_model = new_pm
            if fallback_model is not None:
                self.config.fallback_model = _validate_model_id(
                    fallback_model, field_name="fallback_model", allow_empty=True
                )
            if max_rounds is not None:
                try:
                    mr = int(max_rounds)
                except (TypeError, ValueError) as exc:
                    raise ValueError("max_rounds 必须为整数（1 到 12）。") from exc
                if mr < 1 or mr > 12:
                    raise ValueError("max_rounds 必须在 1 到 12 之间。")
                self.config.max_rounds = mr
            if timeout_s is not None:
                try:
                    ts = float(timeout_s)
                except (TypeError, ValueError) as exc:
                    raise ValueError("timeout_s 必须为数字（3 到 120 秒）。") from exc
                if ts < 3.0 or ts > 120.0:
                    raise ValueError("timeout_s 必须在 3 到 120 秒之间。")
                self.config.timeout_s = round(ts, 1)
            if thinking_level is not None:
                self.config.thinking_level = _validate_gui_effort(thinking_level, GUI_PROVIDER_GEMINI)
            if openai_base_url is not None:
                clean_bu = str(openai_base_url or "").strip()
                self.config.openai_base_url = (
                    validate_http_base_url(clean_bu, field_name="gui_agent.openai_base_url")
                    if clean_bu
                    else DEFAULT_OPENAI_GUI_BASE_URL
                )
            if openai_model is not None:
                self.config.openai_model = _validate_model_id(openai_model, field_name="openai_model")
            if openai_api_format is not None:
                self.config.openai_api_format = _validate_openai_api_format(openai_api_format)
            if reasoning_effort is not None:
                self.config.reasoning_effort = _validate_gui_effort(reasoning_effort, GUI_PROVIDER_OPENAI)
            if service_tier is not None:
                self.config.service_tier = _validate_openai_service_tier(service_tier)
            if openai_api_key_env is not None:
                self.config.openai_api_key_env = _validate_env_var_name(openai_api_key_env)
            if clear_openai_api_key:
                self._openai_memory_api_key = ""
            elif openai_api_key is not None:
                clean_k = str(openai_api_key).strip()
                if clean_k:
                    self._openai_memory_api_key = clean_k
            if capture_max_width is not None:
                mw = int(capture_max_width)
                if mw < 480 or mw > 2560:
                    raise ValueError("capture_max_width 必须在 480 到 2560 之间。")
                self.config.capture_max_width = mw
            if capture_quality is not None:
                jq = int(capture_quality)
                if jq < 30 or jq > 95:
                    raise ValueError("capture_quality 必须在 30 到 95 之间。")
                self.config.capture_quality = jq
            self._save()
        return self.snapshot()

    def _resolve_openai_api_key(
        self,
        *,
        env_name_override: Optional[str] = None,
        memory_key_override: Optional[str] = None,
    ) -> Tuple[str, str]:
        if memory_key_override is not None and str(memory_key_override).strip():
            return str(memory_key_override).strip(), "memory_probe"
        with self._lock:
            mem = self._openai_memory_api_key
            cfg_env = self.config.openai_api_key_env or DEFAULT_OPENAI_GUI_KEY_ENV
        if mem:
            return mem, "memory"
        env_name = (env_name_override or cfg_env).strip() or DEFAULT_OPENAI_GUI_KEY_ENV
        val = (os.environ.get(env_name) or "").strip()
        if val:
            return val, f"env:{env_name}"
        if env_name == DEFAULT_OPENAI_GUI_KEY_ENV:
            for alt_env in ("CPA_API_KEY", "PARASITE_GUI_OPENAI_API_KEY"):
                alt_val = (os.environ.get(alt_env) or "").strip()
                if alt_val:
                    return alt_val, f"env:{alt_env}"
        return "", "none"

    def _resolve_api_key(self) -> Tuple[str, str]:
        if self.config.provider == GUI_PROVIDER_OPENAI:
            return self._resolve_openai_api_key()
        if self._api_key_resolver is not None:
            try:
                key, src = self._api_key_resolver()
                if key:
                    return str(key).strip(), str(src or "runtime")
            except Exception:
                pass
        for env_name in ("PARASITE_GEMINI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
            val = (os.environ.get(env_name) or "").strip()
            if val:
                return val, f"env:{env_name}"
        return "", "none"

    def emergency_stop(self, reason: str = "manual_emergency_stop") -> Dict[str, Any]:
        """Abort any in-flight vision HTTP call/loop and clear all pending GUI confirmations."""
        with self._lock:
            self._abort_epoch += 1
            cleared = len(self._pending_confirmations)
            self._pending_confirmations.clear()
            tokens = list(self._active_aborts)
        for tok in tokens:
            try:
                tok.cancel(reason)
            except Exception:
                pass
        if self.screen_overlay is not None:
            hide_fn = getattr(self.screen_overlay, "hide_cursor", None)
            if callable(hide_fn):
                try:
                    hide_fn(reason=f"gui_emergency_stop:{reason}")
                except Exception:
                    pass
        return {
            "ok": True,
            "cleared_gui_confirmations": cleared,
            "abort_epoch": self._abort_epoch,
        }

    def _prune_expired_confirmations_locked(self) -> None:
        now = time.monotonic()
        expired = [k for k, v in self._pending_confirmations.items() if now >= v.expires_at]
        for k in expired:
            self._pending_confirmations.pop(k, None)

    def _emit_event(
        self,
        *,
        status: str,
        summary: str,
        round_idx: int = 0,
        max_rounds: int = 0,
        model: str = "",
        goal: str = "",
        detail: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        det = dict(detail or {})
        with self._lock:
            cur_first_ms = det.get("first_action_ms", self._last_first_action_ms)
            cur_stream_cnt = int(det.get("stream_lines_executed", self._stats.get("stream_lines_executed", 0)))
        det.setdefault("first_action_ms", cur_first_ms)
        det.setdefault("stream_lines_executed", cur_stream_cnt)
        evt = {
            "id": uuid.uuid4().hex[:10],
            "ts": round(time.time(), 3),
            "tool": OPERATE_DESKTOP_TOOL_NAME,
            "status": status,
            "round": int(round_idx),
            "max_rounds": int(max_rounds or self.config.max_rounds),
            "model": str(model or ""),
            "goal": str(goal or "")[:120],
            "summary": str(summary or "")[:200],
            "first_action_ms": cur_first_ms,
            "stream_lines_executed": cur_stream_cnt,
            "detail": det,
        }
        with self._lock:
            self._last_event = evt
            self._audit_log.appendleft(evt)
        if self._on_event is not None:
            try:
                self._on_event(dict(evt))
            except Exception:
                pass
        return evt

    def _set_active_state(self, active: bool, *, goal: str = "", round_idx: int = 0, model: str = "") -> None:
        with self._lock:
            self._active = bool(active)
            if active:
                self._current_goal = str(goal or "")[:120]
                self._current_round = int(round_idx)
                self._current_model = str(model or self.config.primary_model)
            else:
                self._current_round = 0
                self._current_goal = ""
                self._current_model = ""
            payload = {
                "active": self._active,
                "goal": self._current_goal,
                "round": self._current_round,
                "max_rounds": self.config.max_rounds,
                "model": self._current_model,
            }
        if self._on_state_change is not None:
            try:
                self._on_state_change(bool(active), payload)
            except Exception:
                pass

    def snapshot(self) -> Dict[str, Any]:
        key, key_source = self._resolve_api_key()
        oai_key, oai_key_source = self._resolve_openai_api_key()
        with self._lock:
            self._prune_expired_confirmations_locked()
            primary = _strip_model_prefix(self.config.primary_model) or DEFAULT_GUI_PRIMARY_MODEL
            cd_active, cd_rem = self._is_primary_in_cooldown_locked(primary)
            return {
                "ready": True,
                "version": GUI_AGENT_VERSION,
                "tool": OPERATE_DESKTOP_TOOL_NAME,
                **self.config.public_dict(),
                "has_api_key": bool(key),
                "api_key_source": key_source,
                "has_openai_api_key": bool(oai_key),
                "openai_api_key_source": oai_key_source,
                "has_openai_memory_api_key": bool(self._openai_memory_api_key),
                "plaintext_secret_persisted": False,
                "active": bool(self._active),
                "current_goal": self._current_goal,
                "current_round": self._current_round,
                "current_model": self._current_model,
                "last_goal": self._last_goal,
                "last_status": self._last_status,
                "last_rounds": self._last_rounds,
                "last_model_used": self._last_model_used,
                "last_message": self._last_message,
                "last_round_ms": self._last_round_ms,
                "first_action_ms": self._last_first_action_ms,
                "stream_lines_executed": int(self._stats.get("stream_lines_executed", 0)),
                "last_primary_error_reason": self._last_primary_error_reason,
                "primary_cooldown_active": bool(cd_active),
                "primary_cooldown_remaining_s": round(cd_rem, 1) if cd_active else 0.0,
                "primary_cooldown_model": self._primary_cooldown_model if cd_active else "",
                "primary_cooldown_reason": self._primary_cooldown_reason if cd_active else "",
                "primary_cooldown_window_s": float(self._primary_429_cooldown_s),
                "max_click_steps": DEFAULT_GUI_MAX_CLICK_STEPS,
                "pending_confirmation_count": len(self._pending_confirmations),
                "last_event": dict(self._last_event) if self._last_event else None,
                "recent_events": list(self._audit_log)[:10],
                "stats": dict(self._stats),
            }

    # ── Vision HTTP Transport (stdlib only + system proxy + thinkingConfig fallback) ──

    def _default_call_gemini_vision(
        self,
        *,
        model: str,
        prompt_text: str,
        jpeg_bytes: bytes,
        thinking_level: str,
        timeout_s: float,
        abort_token: AbortToken,
    ) -> Dict[str, Any]:
        base = validate_http_base_url(self.config.base_url, field_name="gui_agent.base_url")
        host = urlsplit(base).hostname
        is_local = is_loopback_host(host)
        if not self._allow_external and not is_local:
            raise PermissionError("隔离测试模式禁止向外部 Gemini Vision 接口发起真实网络请求。")

        api_key, _ = self._resolve_api_key()
        if not api_key and not is_local:
            raise RuntimeError("未检测到 GEMINI_API_KEY 环境变量或内存临时密钥，无法调用 GUI 视觉引擎。")

        clean_model = _strip_model_prefix(model)
        thinking_level = _gui_effort(GUI_PROVIDER_GEMINI, clean_model, thinking_level)
        endpoint = f"{base}/models/{clean_model}:generateContent"

        def _invoke(use_thinking: bool) -> Dict[str, Any]:
            body_obj = build_vision_request_payload(
                prompt_text=prompt_text,
                jpeg_bytes=jpeg_bytes,
                thinking_level=thinking_level,
                use_thinking=use_thinking,
            )
            payload = json.dumps(body_obj, ensure_ascii=False).encode("utf-8")
            headers = {
                "Content-Type": "application/json",
                "Accept": "application/json",
            }
            if api_key:
                headers["x-goog-api-key"] = api_key

            conn, resp, closer = open_abortable_http(
                endpoint,
                method="POST",
                body=payload,
                headers=headers,
                timeout=max(1.5, float(timeout_s)),
                abort_token=abort_token,
            )
            try:
                raw_bytes = resp.read(2 * 1024 * 1024)
                raw_text = raw_bytes.decode("utf-8", "replace")
                if resp.status != 200:
                    safe_body = _sanitize_vision_error(raw_text[:600], api_key=api_key)
                    raise HTTPStatusError(
                        resp.status,
                        f"GUI 视觉模型（{clean_model}）返回 HTTP {resp.status}：{safe_body}",
                        body=safe_body,
                    )
                data = json.loads(raw_text)
                text_out = _extract_gemini_response_text(data)
                return parse_vision_plan_json(text_out)
            finally:
                try:
                    abort_token.unregister(closer)
                except Exception:
                    pass
                closer()

        try:
            return _invoke(bool(thinking_level))
        except Exception as exc:
            if thinking_level and _is_thinking_config_unsupported_error(exc):
                return _invoke(False)
            if api_key and api_key in str(exc):
                raise RuntimeError(_sanitize_vision_error(exc, api_key=api_key)) from None
            raise

    def _default_call_openai_compat_vision(
        self,
        *,
        model: str,
        prompt_text: str,
        jpeg_bytes: bytes,
        timeout_s: float,
        abort_token: AbortToken,
    ) -> Dict[str, Any]:
        with self._lock:
            base_url = self.config.openai_base_url or DEFAULT_OPENAI_GUI_BASE_URL
            api_format = self.config.openai_api_format or DEFAULT_OPENAI_GUI_API_FORMAT
            effort = _gui_effort(GUI_PROVIDER_OPENAI, model, self.config.reasoning_effort)
            tier = self.config.service_tier
        base = validate_http_base_url(base_url, field_name="gui_agent.openai_base_url")
        host = urlsplit(base).hostname
        is_local = is_loopback_host(host)
        if not self._allow_external and not is_local:
            raise PermissionError("隔离测试模式禁止向外部 OpenAI / CPA 中转站发起真实网络请求。")

        api_key, _ = self._resolve_openai_api_key()
        if not api_key and not is_local:
            raise RuntimeError(
                f"未检测到环境变量 {self.config.openai_api_key_env} 或临时内存密钥，无法调用 OpenAI/CPA 视觉引擎。"
            )

        clean_model = _strip_model_prefix(model) or DEFAULT_OPENAI_GUI_MODEL

        def _post_json(endpoint: str, body_obj: Dict[str, Any]) -> Tuple[int, str]:
            payload = json.dumps(body_obj, ensure_ascii=False).encode("utf-8")
            headers = {
                "Content-Type": "application/json",
                "Accept": "application/json",
            }
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"
            conn, resp, closer = open_abortable_http(
                endpoint,
                method="POST",
                body=payload,
                headers=headers,
                timeout=max(1.5, float(timeout_s)),
                abort_token=abort_token,
            )
            try:
                raw_bytes = resp.read(2 * 1024 * 1024)
                return int(resp.status), raw_bytes.decode("utf-8", "replace")
            finally:
                try:
                    abort_token.unregister(closer)
                except Exception:
                    pass
                closer()

        def _invoke_chat() -> Dict[str, Any]:
            endpoint = resolve_openai_compat_endpoint(base, "chat_completions")
            use_json = True
            use_mct = False
            inc_temp = True
            cur_effort = effort
            cur_tier = tier
            for _attempt in range(3):
                body_obj = build_openai_chat_vision_payload(
                    model=clean_model,
                    prompt_text=prompt_text,
                    jpeg_bytes=jpeg_bytes,
                    reasoning_effort=cur_effort,
                    service_tier=cur_tier,
                    use_json_format=use_json,
                    use_max_completion_tokens=use_mct,
                    include_temperature=inc_temp,
                )
                status, raw_text = _post_json(endpoint, body_obj)
                if status == 200:
                    data = json.loads(raw_text)
                    text_out = _extract_openai_chat_response_text(data)
                    return parse_vision_plan_json(text_out)
                safe_body = _sanitize_vision_error(raw_text[:600], api_key=api_key)
                low_b = safe_body.lower()
                if status == 400:
                    changed = False
                    if "max_completion_tokens" in low_b and not use_mct:
                        use_mct = True
                        changed = True
                    if "temperature" in low_b and inc_temp:
                        inc_temp = False
                        changed = True
                    if "reasoning_effort" in low_b and cur_effort:
                        cur_effort = ""
                        changed = True
                    if "service_tier" in low_b and cur_tier != "auto":
                        cur_tier = "auto"
                        changed = True
                    if "response_format" in low_b and use_json:
                        use_json = False
                        changed = True
                    if changed:
                        continue
                raise HTTPStatusError(
                    status,
                    f"OpenAI/CPA 视觉模型（{clean_model}）返回 HTTP {status}：{safe_body}",
                    body=safe_body,
                )
            raise RuntimeError(f"OpenAI/CPA 视觉模型（{clean_model}）请求参数协商失败。")

        def _invoke_responses() -> Dict[str, Any]:
            endpoint = resolve_openai_compat_endpoint(base, "responses")
            cur_effort = effort
            cur_tier = tier
            for _attempt in range(2):
                body_obj = build_openai_responses_vision_payload(
                    model=clean_model,
                    prompt_text=prompt_text,
                    jpeg_bytes=jpeg_bytes,
                    reasoning_effort=cur_effort,
                    service_tier=cur_tier,
                )
                status, raw_text = _post_json(endpoint, body_obj)
                if status == 200:
                    data = json.loads(raw_text)
                    text_out = _extract_openai_responses_text(data)
                    return parse_vision_plan_json(text_out)
                safe_body = _sanitize_vision_error(raw_text[:600], api_key=api_key)
                low_b = safe_body.lower()
                if status == 400:
                    changed = False
                    if "reasoning" in low_b and cur_effort:
                        cur_effort = ""
                        changed = True
                    if "service_tier" in low_b and cur_tier != "auto":
                        cur_tier = "auto"
                        changed = True
                    if changed:
                        continue
                raise HTTPStatusError(
                    status,
                    f"OpenAI/CPA Responses 视觉模型（{clean_model}）返回 HTTP {status}：{safe_body}",
                    body=safe_body,
                )
            raise RuntimeError(f"OpenAI/CPA Responses 视觉模型（{clean_model}）请求失败。")

        prefer_responses = api_format == "responses" or (
            api_format == "auto" and base.rstrip("/").endswith("/responses")
        )
        try:
            if prefer_responses:
                try:
                    return _invoke_responses()
                except HTTPStatusError as exc:
                    if api_format == "auto" and exc.status_code in (404, 405):
                        return _invoke_chat()
                    raise
            try:
                return _invoke_chat()
            except HTTPStatusError as exc:
                low_msg = f"{exc} {exc.body}".lower()
                if api_format == "auto" and exc.status_code in (400, 404, 405, 422) and (
                    exc.status_code in (404, 405)
                    or "responses" in low_msg
                    or "not a chat model" in low_msg
                    or "unsupported endpoint" in low_msg
                ):
                    return _invoke_responses()
                raise
        except Exception as exc:
            if api_key and api_key in str(exc):
                raise RuntimeError(_sanitize_vision_error(exc, api_key=api_key)) from None
            raise

    # ── v45 SSE Streaming Transport (Gemini :streamGenerateContent & OpenAI/CPA stream=True) ──

    @staticmethod
    def _extract_gemini_stream_delta_text(data: Any) -> str:
        """Extract raw text delta from a Gemini SSE chunk WITHOUT stripping newlines."""
        if not isinstance(data, dict):
            return ""
        cands = data.get("candidates")
        if not isinstance(cands, list) or not cands:
            return ""
        first = cands[0] if isinstance(cands[0], dict) else {}
        content = first.get("content") if isinstance(first.get("content"), dict) else {}
        parts = content.get("parts") if isinstance(content.get("parts"), list) else []
        out: List[str] = []
        for p in parts:
            if not isinstance(p, dict):
                continue
            if p.get("thought") is True:
                continue
            txt = p.get("text")
            if isinstance(txt, str) and txt:
                out.append(txt)
        return "".join(out)

    @staticmethod
    def _extract_openai_chat_stream_delta_text(data: Any) -> str:
        """Extract raw text delta from an OpenAI/CPA chat completions SSE chunk WITHOUT stripping newlines."""
        if not isinstance(data, dict):
            return ""
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            return ""
        first = choices[0] if isinstance(choices[0], dict) else {}
        delta = first.get("delta") if isinstance(first.get("delta"), dict) else None
        if delta is not None:
            content = delta.get("content")
            if isinstance(content, str):
                return content
            if isinstance(content, list):
                parts: List[str] = []
                for item in content:
                    if isinstance(item, dict) and isinstance(item.get("text"), str):
                        parts.append(item["text"])
                    elif isinstance(item, str):
                        parts.append(item)
                return "".join(parts)
            return ""
        msg = first.get("message") if isinstance(first.get("message"), dict) else {}
        content = msg.get("content")
        if isinstance(content, str):
            return content
        return ""

    def _stream_gemini_vision(
        self,
        *,
        model: str,
        next_prompt: Callable[[], str],
        jpeg_bytes: bytes,
        thinking_level: str,
        timeout_s: float,
        abort_token: AbortToken,
    ) -> Iterator[str]:
        base = validate_http_base_url(self.config.base_url, field_name="gui_agent.base_url")
        host = urlsplit(base).hostname
        is_local = is_loopback_host(host)
        if not self._allow_external and not is_local:
            raise PermissionError("隔离测试模式禁止向外部 Gemini Vision 接口发起真实网络请求。")

        api_key, _ = self._resolve_api_key()
        if not api_key and not is_local:
            raise RuntimeError("未检测到 GEMINI_API_KEY 环境变量或内存临时密钥，无法调用 GUI 视觉引擎。")

        clean_model = _strip_model_prefix(model)
        endpoint = f"{base}/models/{clean_model}:streamGenerateContent?alt=sse"

        def _open_stream(use_thinking: bool) -> Tuple[Any, Any, Callable[[], None]]:
            body_obj = build_vision_request_payload(
                prompt_text=next_prompt(),
                jpeg_bytes=jpeg_bytes,
                thinking_level=thinking_level,
                use_thinking=use_thinking,
                use_line_grammar=True,
            )
            payload = json.dumps(body_obj, ensure_ascii=False).encode("utf-8")
            headers = {
                "Content-Type": "application/json",
                "Accept": "text/event-stream",
            }
            if api_key:
                headers["x-goog-api-key"] = api_key
            conn, resp, closer = open_abortable_http(
                endpoint,
                method="POST",
                body=payload,
                headers=headers,
                timeout=max(1.5, float(timeout_s)),
                abort_token=abort_token,
            )
            if resp.status != 200:
                try:
                    raw_text = resp.read(256 * 1024).decode("utf-8", "replace")
                finally:
                    try:
                        abort_token.unregister(closer)
                    except Exception:
                        pass
                    closer()
                safe_body = _sanitize_vision_error(raw_text[:600], api_key=api_key)
                raise HTTPStatusError(
                    resp.status,
                    f"GUI 视觉模型（{clean_model}）返回 HTTP {resp.status}：{safe_body}",
                    body=safe_body,
                )
            return conn, resp, closer

        try:
            try:
                _conn, resp, closer = _open_stream(bool(thinking_level))
            except Exception as exc:
                if thinking_level and _is_thinking_config_unsupported_error(exc):
                    _conn, resp, closer = _open_stream(False)
                else:
                    raise
        except Exception as exc:
            if api_key and api_key in str(exc):
                raise RuntimeError(_sanitize_vision_error(exc, api_key=api_key)) from None
            raise

        def _iter_chunks() -> Iterator[str]:
            try:
                ctype = (resp.getheader("Content-Type") or "").lower()
                if "application/json" in ctype and "text/event-stream" not in ctype:
                    raw_text = resp.read(2 * 1024 * 1024).decode("utf-8", "replace")
                    if abort_token.is_cancelled():
                        raise RequestAbortedError(abort_token.reason or "aborted")
                    data = json.loads(raw_text)
                    items = data if isinstance(data, list) else [data]
                    for item in items:
                        piece = self._extract_gemini_stream_delta_text(item)
                        if piece:
                            yield piece
                    return

                while not abort_token.is_cancelled():
                    raw_line = resp.readline()
                    if abort_token.is_cancelled():
                        raise RequestAbortedError(abort_token.reason or "aborted")
                    if not raw_line:
                        break
                    line = raw_line.decode("utf-8", "replace").strip()
                    if not line or line.startswith(":"):
                        continue
                    if not line.startswith("data:"):
                        continue
                    data_str = line[5:].strip()
                    if not data_str:
                        continue
                    if data_str == "[DONE]":
                        break
                    try:
                        evt = json.loads(data_str)
                    except ValueError:
                        continue
                    if isinstance(evt, dict) and evt.get("error"):
                        err_obj = evt["error"]
                        err_code = err_obj.get("code", 500) if isinstance(err_obj, dict) else 500
                        err_msg = err_obj.get("message", str(err_obj)) if isinstance(err_obj, dict) else str(err_obj)
                        safe_err = _sanitize_vision_error(err_msg, api_key=api_key)
                        if isinstance(err_code, int) and err_code >= 400:
                            raise HTTPStatusError(err_code, f"Gemini 视觉流返回错误：{safe_err}", body=safe_err)
                        raise RuntimeError(f"Gemini 视觉流返回错误：{safe_err}")
                    piece = self._extract_gemini_stream_delta_text(evt)
                    if piece:
                        yield piece
            except RequestAbortedError:
                raise
            except Exception as exc:
                if abort_token.is_cancelled():
                    raise RequestAbortedError(abort_token.reason or "aborted") from None
                if api_key and api_key in str(exc):
                    raise RuntimeError(_sanitize_vision_error(exc, api_key=api_key)) from None
                raise
            finally:
                try:
                    abort_token.unregister(closer)
                except Exception:
                    pass
                closer()

        return _iter_chunks()

    def _stream_openai_compat_vision(
        self,
        *,
        model: str,
        next_prompt: Callable[[], str],
        jpeg_bytes: bytes,
        timeout_s: float,
        abort_token: AbortToken,
        effort: str,
    ) -> Iterator[str]:
        with self._lock:
            base_url = self.config.openai_base_url or DEFAULT_OPENAI_GUI_BASE_URL
            api_format = self.config.openai_api_format or DEFAULT_OPENAI_GUI_API_FORMAT
            tier = self.config.service_tier
        base = validate_http_base_url(base_url, field_name="gui_agent.openai_base_url")
        host = urlsplit(base).hostname
        is_local = is_loopback_host(host)
        if not self._allow_external and not is_local:
            raise PermissionError("隔离测试模式禁止向外部 OpenAI / CPA 中转站发起真实网络请求。")

        api_key, _ = self._resolve_openai_api_key()
        if not api_key and not is_local:
            raise RuntimeError(
                f"未检测到环境变量 {self.config.openai_api_key_env} 或临时内存密钥，无法调用 OpenAI/CPA 视觉引擎。"
            )

        clean_model = _strip_model_prefix(model) or DEFAULT_OPENAI_GUI_MODEL

        def _open_post(endpoint: str, body_obj: Dict[str, Any]) -> Tuple[int, Any, Callable[[], None], str]:
            payload = json.dumps(body_obj, ensure_ascii=False).encode("utf-8")
            headers = {
                "Content-Type": "application/json",
                "Accept": "text/event-stream, application/json",
            }
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"
            _conn, resp, closer = open_abortable_http(
                endpoint,
                method="POST",
                body=payload,
                headers=headers,
                timeout=max(1.5, float(timeout_s)),
                abort_token=abort_token,
            )
            status = int(resp.status)
            if status != 200:
                try:
                    err_txt = resp.read(256 * 1024).decode("utf-8", "replace")
                finally:
                    try:
                        abort_token.unregister(closer)
                    except Exception:
                        pass
                    closer()
                return status, None, lambda: None, err_txt
            return status, resp, closer, ""

        def _open_chat() -> Tuple[Any, Callable[[], None], str]:
            endpoint = resolve_openai_compat_endpoint(base, "chat_completions")
            use_mct = False
            inc_temp = True
            cur_effort = effort
            cur_tier = tier
            for _attempt in range(3):
                body_obj = build_openai_chat_vision_payload(
                    model=clean_model,
                    prompt_text=next_prompt(),
                    jpeg_bytes=jpeg_bytes,
                    reasoning_effort=cur_effort,
                    service_tier=cur_tier,
                    use_json_format=False,
                    use_max_completion_tokens=use_mct,
                    include_temperature=inc_temp,
                    stream=True,
                    use_line_grammar=True,
                )
                status, resp, closer, raw_err = _open_post(endpoint, body_obj)
                if status == 200 and resp is not None:
                    return resp, closer, "chat_completions"
                safe_body = _sanitize_vision_error(raw_err[:600], api_key=api_key)
                low_b = safe_body.lower()
                if status == 400:
                    changed = False
                    if "max_completion_tokens" in low_b and not use_mct:
                        use_mct = True
                        changed = True
                    if "temperature" in low_b and inc_temp:
                        inc_temp = False
                        changed = True
                    if "reasoning_effort" in low_b and cur_effort:
                        cur_effort = ""
                        changed = True
                    if "service_tier" in low_b and cur_tier != "auto":
                        cur_tier = "auto"
                        changed = True
                    if changed:
                        continue
                raise HTTPStatusError(
                    status,
                    f"OpenAI/CPA 视觉模型（{clean_model}）返回 HTTP {status}：{safe_body}",
                    body=safe_body,
                )
            raise RuntimeError(f"OpenAI/CPA 视觉模型（{clean_model}）请求参数协商失败。")

        def _open_responses() -> Tuple[Any, Callable[[], None], str]:
            endpoint = resolve_openai_compat_endpoint(base, "responses")
            cur_effort = effort
            cur_tier = tier
            for _attempt in range(2):
                body_obj = build_openai_responses_vision_payload(
                    model=clean_model,
                    prompt_text=next_prompt(),
                    jpeg_bytes=jpeg_bytes,
                    reasoning_effort=cur_effort,
                    service_tier=cur_tier,
                    stream=True,
                    use_line_grammar=True,
                )
                status, resp, closer, raw_err = _open_post(endpoint, body_obj)
                if status == 200 and resp is not None:
                    return resp, closer, "responses"
                safe_body = _sanitize_vision_error(raw_err[:600], api_key=api_key)
                low_b = safe_body.lower()
                if status == 400:
                    changed = False
                    if "reasoning" in low_b and cur_effort:
                        cur_effort = ""
                        changed = True
                    if "service_tier" in low_b and cur_tier != "auto":
                        cur_tier = "auto"
                        changed = True
                    if changed:
                        continue
                raise HTTPStatusError(
                    status,
                    f"OpenAI/CPA Responses 视觉模型（{clean_model}）返回 HTTP {status}：{safe_body}",
                    body=safe_body,
                )
            raise RuntimeError(f"OpenAI/CPA Responses 视觉模型（{clean_model}）请求失败。")

        prefer_responses = api_format == "responses" or (
            api_format == "auto" and base.rstrip("/").endswith("/responses")
        )
        try:
            if prefer_responses:
                try:
                    resp, closer, used_fmt = _open_responses()
                except HTTPStatusError as exc:
                    if api_format == "auto" and exc.status_code in (404, 405):
                        resp, closer, used_fmt = _open_chat()
                    else:
                        raise
            else:
                try:
                    resp, closer, used_fmt = _open_chat()
                except HTTPStatusError as exc:
                    low_msg = f"{exc} {exc.body}".lower()
                    if api_format == "auto" and exc.status_code in (400, 404, 405, 422) and (
                        exc.status_code in (404, 405)
                        or "responses" in low_msg
                        or "not a chat model" in low_msg
                        or "unsupported endpoint" in low_msg
                    ):
                        resp, closer, used_fmt = _open_responses()
                    else:
                        raise
        except Exception as exc:
            if api_key and api_key in str(exc):
                raise RuntimeError(_sanitize_vision_error(exc, api_key=api_key)) from None
            raise

        def _iter_chunks() -> Iterator[str]:
            emitted_any = False
            try:
                ctype = (resp.getheader("Content-Type") or "").lower()
                if "application/json" in ctype and "text/event-stream" not in ctype:
                    raw_text = resp.read(2 * 1024 * 1024).decode("utf-8", "replace")
                    if abort_token.is_cancelled():
                        raise RequestAbortedError(abort_token.reason or "aborted")
                    data = json.loads(raw_text)
                    txt = (
                        _extract_openai_responses_text(data)
                        if used_fmt == "responses"
                        else _extract_openai_chat_response_text(data)
                    )
                    if txt:
                        yield txt
                    return

                while not abort_token.is_cancelled():
                    raw_line = resp.readline()
                    if abort_token.is_cancelled():
                        raise RequestAbortedError(abort_token.reason or "aborted")
                    if not raw_line:
                        break
                    line = raw_line.decode("utf-8", "replace").strip()
                    if not line or line.startswith(":") or line.startswith("event:"):
                        continue
                    if not line.startswith("data:"):
                        continue
                    data_str = line[5:].strip()
                    if not data_str:
                        continue
                    if data_str == "[DONE]":
                        break
                    try:
                        evt = json.loads(data_str)
                    except ValueError:
                        continue
                    if not isinstance(evt, dict):
                        continue
                    if evt.get("error"):
                        err_obj = evt["error"]
                        err_msg = err_obj.get("message", str(err_obj)) if isinstance(err_obj, dict) else str(err_obj)
                        raise RuntimeError(f"OpenAI/CPA 视觉流返回错误：{_sanitize_vision_error(err_msg, api_key=api_key)}")
                    piece = ""
                    if used_fmt == "responses":
                        etype = str(evt.get("type") or "")
                        if etype == "response.output_text.delta" and isinstance(evt.get("delta"), str):
                            piece = evt["delta"]
                        elif etype == "response.completed" and not emitted_any:
                            piece = _extract_openai_responses_text(evt.get("response"))
                        elif isinstance(evt.get("choices"), list):
                            piece = self._extract_openai_chat_stream_delta_text(evt)
                    else:
                        piece = self._extract_openai_chat_stream_delta_text(evt)
                    if piece:
                        emitted_any = True
                        yield piece
            except RequestAbortedError:
                raise
            except Exception as exc:
                if abort_token.is_cancelled():
                    raise RequestAbortedError(abort_token.reason or "aborted") from None
                if api_key and api_key in str(exc):
                    raise RuntimeError(_sanitize_vision_error(exc, api_key=api_key)) from None
                raise
            finally:
                try:
                    abort_token.unregister(closer)
                except Exception:
                    pass
                closer()

        return _iter_chunks()

    def test_connectivity(
        self,
        *,
        provider: Optional[str] = None,
        base_url: Optional[str] = None,
        model: Optional[str] = None,
        api_format: Optional[str] = None,
        reasoning_effort: Optional[str] = None,
        service_tier: Optional[str] = None,
        api_key_env: Optional[str] = None,
        api_key: Optional[str] = None,
        timeout_s: float = 10.0,
    ) -> Dict[str, Any]:
        """Run a minimal text-only connectivity probe against the configured or candidate GUI model.

        STRICT SECURITY: NEVER persists any key or temporary override to disk and NEVER echoes secrets.
        """
        with self._lock:
            eff_provider = _validate_gui_provider(provider if provider is not None else self.config.provider)
            eff_gem_base = self.config.base_url or DEFAULT_GEMINI_BASE_URL
            eff_oai_base = (
                validate_http_base_url(base_url, field_name="gui_agent.openai_base_url")
                if (base_url is not None and str(base_url).strip())
                else (self.config.openai_base_url or DEFAULT_OPENAI_GUI_BASE_URL)
            )
            eff_model = (
                _validate_model_id(model, field_name="model")
                if (model is not None and str(model).strip())
                else (self.config.openai_model if eff_provider == GUI_PROVIDER_OPENAI else self.config.primary_model)
            )
            eff_format = _validate_openai_api_format(
                api_format if api_format is not None else self.config.openai_api_format
            )
            effort = self.config.reasoning_effort if reasoning_effort is None else _validate_gui_effort(
                reasoning_effort, GUI_PROVIDER_OPENAI
            )
            eff_effort = _gui_effort(GUI_PROVIDER_OPENAI, eff_model, effort)
            eff_tier = _validate_openai_service_tier(
                service_tier if service_tier is not None else self.config.service_tier
            )
            eff_key_env = (
                _validate_env_var_name(api_key_env)
                if (api_key_env is not None and str(api_key_env).strip())
                else self.config.openai_api_key_env
            )

        t0 = time.perf_counter()
        probe_timeout = max(2.0, min(20.0, float(timeout_s or 10.0)))
        abort_tok = AbortToken(generation=0)

        if eff_provider == GUI_PROVIDER_GEMINI:
            base = validate_http_base_url(
                base_url if (base_url is not None and str(base_url).strip()) else eff_gem_base,
                field_name="gui_agent.base_url",
            )
            is_local = is_loopback_host(urlsplit(base).hostname)
            if not self._allow_external and not is_local:
                return {
                    "ok": False,
                    "provider": eff_provider,
                    "model": eff_model,
                    "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                    "error_code": "external_blocked_in_isolated_mode",
                    "error": "隔离测试模式禁止向外部 Gemini 接口发起真实连通性探针。",
                    "plaintext_secret_persisted": False,
                }
            eff_key = str(api_key or "").strip()
            if not eff_key:
                # Resolve Gemini key
                if self._api_key_resolver is not None:
                    try:
                        k_res, _ = self._api_key_resolver()
                        eff_key = str(k_res or "").strip()
                    except Exception:
                        eff_key = ""
                if not eff_key:
                    for en in ("PARASITE_GEMINI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
                        v = (os.environ.get(en) or "").strip()
                        if v:
                            eff_key = v
                            break
            if not eff_key and not is_local:
                return {
                    "ok": False,
                    "provider": eff_provider,
                    "model": eff_model,
                    "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                    "error_code": "missing_api_key",
                    "error": "未检测到 GEMINI_API_KEY 环境变量或临时密钥。",
                    "plaintext_secret_persisted": False,
                }
            endpoint = f"{base}/models/{_strip_model_prefix(eff_model)}:generateContent"
            body = json.dumps(
                {
                    "contents": [{"role": "user", "parts": [{"text": "Reply OK"}]}],
                    "generationConfig": {"maxOutputTokens": 16, "temperature": 0.0},
                },
                ensure_ascii=False,
            ).encode("utf-8")
            headers = {"Content-Type": "application/json", "Accept": "application/json"}
            if eff_key:
                headers["x-goog-api-key"] = eff_key
            try:
                conn, resp, closer = open_abortable_http(
                    endpoint,
                    method="POST",
                    body=body,
                    headers=headers,
                    timeout=probe_timeout,
                    abort_token=abort_tok,
                )
                try:
                    raw = resp.read(256 * 1024).decode("utf-8", "replace")
                    latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                    if resp.status != 200:
                        return {
                            "ok": False,
                            "provider": eff_provider,
                            "model": eff_model,
                            "status_code": int(resp.status),
                            "latency_ms": latency_ms,
                            "error_code": f"http_{resp.status}",
                            "error": _sanitize_vision_error(raw[:240], api_key=eff_key) or f"HTTP {resp.status}",
                            "plaintext_secret_persisted": False,
                        }
                    data = json.loads(raw)
                    preview = _extract_gemini_response_text(data)[:60]
                    return {
                        "ok": True,
                        "provider": eff_provider,
                        "model": eff_model,
                        "api_format": "gemini_generate_content",
                        "status_code": 200,
                        "latency_ms": latency_ms,
                        "reply_preview": preview or "OK",
                        "plaintext_secret_persisted": False,
                    }
                finally:
                    try:
                        abort_tok.unregister(closer)
                    except Exception:
                        pass
                    closer()
            except Exception as exc:
                return {
                    "ok": False,
                    "provider": eff_provider,
                    "model": eff_model,
                    "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                    "error_code": "probe_failed",
                    "error": _sanitize_vision_error(exc, api_key=eff_key),
                    "plaintext_secret_persisted": False,
                }

        # OpenAI / CPA compat minimal text probe
        is_local = is_loopback_host(urlsplit(eff_oai_base).hostname)
        if not self._allow_external and not is_local:
            return {
                "ok": False,
                "provider": eff_provider,
                "model": eff_model,
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                "error_code": "external_blocked_in_isolated_mode",
                "error": "隔离测试模式禁止向外部 OpenAI / CPA 中转站发起真实连通性探针。",
                "plaintext_secret_persisted": False,
            }
        eff_key, key_src = self._resolve_openai_api_key(
            env_name_override=eff_key_env,
            memory_key_override=api_key,
        )
        if not eff_key and not is_local:
            return {
                "ok": False,
                "provider": eff_provider,
                "model": eff_model,
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                "error_code": "missing_api_key",
                "error": f"未检测到环境变量 {eff_key_env} 或临时内存密钥。",
                "plaintext_secret_persisted": False,
            }

        def _probe_once(fmt: str) -> Tuple[int, str, str]:
            endpoint = resolve_openai_compat_endpoint(eff_oai_base, fmt)
            if fmt == "responses":
                payload_obj: Dict[str, Any] = {
                    "model": eff_model,
                    "input": "Reply OK",
                    "max_output_tokens": 16,
                }
                if eff_effort:
                    payload_obj["reasoning"] = {"effort": eff_effort}
            else:
                payload_obj = {
                    "model": eff_model,
                    "messages": [{"role": "user", "content": "Reply OK"}],
                    "max_tokens": 16,
                }
                if eff_effort:
                    payload_obj["reasoning_effort"] = eff_effort
            if eff_tier and eff_tier != "auto":
                payload_obj["service_tier"] = eff_tier
            headers = {"Content-Type": "application/json", "Accept": "application/json"}
            if eff_key:
                headers["Authorization"] = f"Bearer {eff_key}"
            conn, resp, closer = open_abortable_http(
                endpoint,
                method="POST",
                body=json.dumps(payload_obj, ensure_ascii=False).encode("utf-8"),
                headers=headers,
                timeout=probe_timeout,
                abort_token=abort_tok,
            )
            try:
                raw = resp.read(256 * 1024).decode("utf-8", "replace")
                return int(resp.status), raw, fmt
            finally:
                try:
                    abort_tok.unregister(closer)
                except Exception:
                    pass
                closer()

        prefer_resp = eff_format == "responses" or (
            eff_format == "auto" and eff_oai_base.rstrip("/").endswith("/responses")
        )
        order = ["responses", "chat_completions"] if prefer_resp else ["chat_completions", "responses"]
        if eff_format != "auto":
            order = [order[0]]

        last_err = ""
        last_status = 0
        for idx_f, fmt in enumerate(order):
            try:
                st_code, raw_txt, used_fmt = _probe_once(fmt)
                last_status = st_code
                latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                if st_code == 200:
                    data = json.loads(raw_txt)
                    preview = (
                        _extract_openai_responses_text(data)
                        if used_fmt == "responses"
                        else _extract_openai_chat_response_text(data)
                    )[:60]
                    return {
                        "ok": True,
                        "provider": eff_provider,
                        "model": eff_model,
                        "api_format": used_fmt,
                        "api_key_source": key_src,
                        "status_code": 200,
                        "latency_ms": latency_ms,
                        "reply_preview": preview or "OK",
                        "plaintext_secret_persisted": False,
                    }
                last_err = _sanitize_vision_error(raw_txt[:240], api_key=eff_key) or f"HTTP {st_code}"
                if idx_f == 0 and len(order) > 1 and st_code in (400, 404, 405, 422):
                    continue
                return {
                    "ok": False,
                    "provider": eff_provider,
                    "model": eff_model,
                    "api_format": used_fmt,
                    "status_code": st_code,
                    "latency_ms": latency_ms,
                    "error_code": f"http_{st_code}",
                    "error": last_err,
                    "plaintext_secret_persisted": False,
                }
            except Exception as exc:
                last_err = _sanitize_vision_error(exc, api_key=eff_key)
                if idx_f == 0 and len(order) > 1:
                    continue
                return {
                    "ok": False,
                    "provider": eff_provider,
                    "model": eff_model,
                    "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                    "error_code": "probe_failed",
                    "error": last_err,
                    "plaintext_secret_persisted": False,
                }
        return {
            "ok": False,
            "provider": eff_provider,
            "model": eff_model,
            "status_code": last_status,
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            "error_code": f"http_{last_status}" if last_status else "probe_failed",
            "error": last_err or "连通性测试失败",
            "plaintext_secret_persisted": False,
        }

    def _consume_vision_stream(
        self,
        chunk_iter: Iterator[str],
        *,
        t_attempt: float,
        abort_token: AbortToken,
        is_aborted: Optional[Callable[[], bool]] = None,
        on_stream_step: Optional[Callable[[Dict[str, Any], float], Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Consume a streaming text iterator line-by-line, dispatching each command immediately on `\\n`.

        Seamlessly falls back to `parse_vision_plan_json` if the model outputs JSON instead of lines.
        Closes `chunk_iter` immediately on terminal commands (`done`/`failed`/`confirm`) or halt signals.
        """
        full_parts: List[str] = []
        line_buf = ""
        json_mode = False
        stream_thoughts: List[str] = []
        buffered_steps: List[Dict[str, Any]] = []
        executed_steps: List[Dict[str, Any]] = []
        executed_results: List[Dict[str, Any]] = []
        stream_halt: Optional[Dict[str, Any]] = None
        terminal_kind: Optional[str] = None
        terminal_msg: str = ""
        confirm_summary: str = ""
        first_action_ms: Optional[float] = None
        stream_lines_executed = 0

        def _aborted_now() -> bool:
            return abort_token.is_cancelled() or (is_aborted is not None and is_aborted())

        def _handle_line(raw_line: str) -> bool:
            """Return True to stop streaming immediately."""
            nonlocal terminal_kind, terminal_msg, confirm_summary, first_action_ms, stream_lines_executed, stream_halt
            parsed = parse_line_command(raw_line)
            if parsed is None:
                return False
            kind = parsed["kind"]
            if kind == "thought":
                stream_thoughts.append(parsed["thought"])
                return False
            if kind == "done":
                terminal_kind = "done"
                terminal_msg = parsed["message"]
                return True
            if kind == "failed":
                terminal_kind = "failed"
                terminal_msg = parsed["message"]
                return True
            if kind == "confirm":
                terminal_kind = "need_confirm"
                confirm_summary = parsed["summary"]
                terminal_msg = parsed["summary"]
                return True
            if kind == "step":
                step = dict(parsed["step"])
                if first_action_ms is None:
                    first_action_ms = round((time.perf_counter() - t_attempt) * 1000.0, 1)
                if on_stream_step is not None:
                    outcome = on_stream_step(step, first_action_ms)
                    stream_lines_executed += 1
                    executed_steps.append(step)
                    executed_results.append(outcome)
                    if outcome.get("stop_stream"):
                        stream_halt = outcome
                        return True
                else:
                    buffered_steps.append(step)
                    stream_lines_executed += 1
            return False

        stopped_early = False
        try:
            for chunk in chunk_iter:
                if _aborted_now():
                    raise RequestAbortedError(abort_token.reason or "emergency_stop")
                if not isinstance(chunk, str) or not chunk:
                    continue
                full_parts.append(chunk)
                line_buf += chunk

                if not json_mode and stream_lines_executed == 0 and terminal_kind is None and not stream_thoughts:
                    probe = "".join(full_parts).lstrip()
                    if probe.startswith("{") or probe.startswith("```json"):
                        json_mode = True
                        continue

                if json_mode:
                    continue

                while "\n" in line_buf:
                    raw_line, line_buf = line_buf.split("\n", 1)
                    if _aborted_now():
                        raise RequestAbortedError(abort_token.reason or "emergency_stop")
                    if _handle_line(raw_line):
                        stopped_early = True
                        break
                if stopped_early:
                    break

            # A cancelled transport can end before yielding its first SSE chunk.
            if not stopped_early and _aborted_now():
                raise RequestAbortedError(abort_token.reason or "emergency_stop")
            if not stopped_early and not json_mode and line_buf.strip():
                _handle_line(line_buf)
        finally:
            close_fn = getattr(chunk_iter, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass

        full_text = "".join(full_parts).strip()
        if json_mode or (
            stream_lines_executed == 0
            and terminal_kind is None
            and not stream_thoughts
            and ("{" in full_text and "}" in full_text)
        ):
            plan = parse_vision_plan_json(full_text)
            plan["streamed"] = False
            plan["stream_lines_executed"] = 0
            plan["first_action_ms"] = None
            return plan

        if stream_lines_executed == 0 and terminal_kind is None and not stream_thoughts:
            # Empty or unparseable output: try JSON parser for a clear error message
            return parse_vision_plan_json(full_text)

        return {
            "status": terminal_kind or "continue",
            "thought": "; ".join(stream_thoughts),
            "steps": buffered_steps,
            "message": terminal_msg,
            "confirm_summary": confirm_summary,
            "scope": "",
            "streamed": True,
            "stream_lines_executed": stream_lines_executed,
            "first_action_ms": first_action_ms,
            "stream_executed_steps": executed_steps,
            "stream_step_results": executed_results,
            "stream_halt": stream_halt,
            "stopped_early": stopped_early,
        }

    def _call_vision_with_failover(
        self,
        *,
        round_idx: int,
        next_prompt: Callable[[], str],
        jpeg_bytes: bytes,
        meta: Dict[str, Any],
        timeout_s: float,
        abort_token: AbortToken,
        is_aborted: Optional[Callable[[], bool]] = None,
        on_stream_step: Optional[Callable[[Dict[str, Any], float], Dict[str, Any]]] = None,
    ) -> Tuple[Dict[str, Any], str, Optional[Dict[str, Any]], Dict[str, Any]]:
        with self._lock:
            provider = self.config.provider
            primary = (
                (self.config.openai_model or DEFAULT_OPENAI_GUI_MODEL)
                if provider == GUI_PROVIDER_OPENAI
                else (self.config.primary_model or DEFAULT_GUI_PRIMARY_MODEL)
            )
            fallback = "" if provider == GUI_PROVIDER_OPENAI else (self.config.fallback_model or "")
            thinking_setting = (
                self.config.reasoning_effort if provider == GUI_PROVIDER_OPENAI else self.config.thinking_level
            )
            in_cooldown, cd_remaining_s = (
                (False, 0.0)
                if provider == GUI_PROVIDER_OPENAI
                else self._is_primary_in_cooldown_locked(primary)
            )
            cd_reason = self._primary_cooldown_reason

        skipped_by_cooldown = bool(in_cooldown and fallback and fallback != primary)
        if skipped_by_cooldown:
            models_to_try = [fallback]
            with self._lock:
                self._stats["cooldown_skips"] += 1
        else:
            models_to_try = [primary]
            if fallback and fallback != primary:
                models_to_try.append(fallback)

        api_key_for_redact, _ = self._resolve_api_key()
        failover_info: Optional[Dict[str, Any]] = None
        last_exc: Optional[Exception] = None
        primary_error_reason = ""
        t_round_start = time.perf_counter()
        primary_ms: Optional[float] = None
        fallback_ms: Optional[float] = None

        if skipped_by_cooldown:
            primary_error_reason = f"http_429_cooldown({round(cd_remaining_s, 1)}s)"
            failover_info = {
                "from_model": primary,
                "to_model": fallback,
                "reason": "http_429_cooldown",
                "skipped_primary_by_cooldown": True,
                "cooldown_remaining_s": round(cd_remaining_s, 1),
                "primary_error_reason": cd_reason or "http_429",
                "primary_ms": 0.0,
            }

        for idx, model_id in enumerate(models_to_try):
            if abort_token.is_cancelled() or (is_aborted is not None and is_aborted()):
                raise RequestAbortedError(abort_token.reason or "emergency_stop")
            with self._lock:
                self._current_model = model_id

            elapsed_round_s = time.perf_counter() - t_round_start
            rem_round_s = max(2.0, timeout_s - elapsed_round_s)
            if idx == 0 and len(models_to_try) > 1 and timeout_s > 6.0:
                attempt_timeout = min(rem_round_s, max(DEFAULT_GUI_PER_ROUND_TIMEOUT_S, min(timeout_s * 0.75, 16.0)))
            else:
                attempt_timeout = min(rem_round_s, max(DEFAULT_GUI_PER_ROUND_TIMEOUT_S, 18.0))

            planning = bool(meta.get("first_round_plan"))
            thinking_level = _gui_effort(provider, model_id, thinking_setting, planning=planning)
            t_attempt = time.perf_counter()
            steps_dispatched_this_attempt = 0

            def _tracked_on_step(step: Dict[str, Any], fa_ms: float) -> Dict[str, Any]:
                nonlocal steps_dispatched_this_attempt
                steps_dispatched_this_attempt += 1
                assert on_stream_step is not None
                return on_stream_step(step, fa_ms)

            eff_on_step = _tracked_on_step if on_stream_step is not None else None
            try:
                if self._vision_caller is not None:
                    raw_out = self._vision_caller(
                        model=model_id,
                        round_idx=round_idx,
                        prompt_text=next_prompt(),
                        jpeg_bytes=jpeg_bytes,
                        meta={**meta, "app_note_injected": idx == 0 and bool(meta.get("app_note_injected"))},
                        thinking_level=thinking_level,
                        timeout_s=attempt_timeout,
                    )
                    if isinstance(raw_out, dict):
                        plan = parse_vision_plan_json(raw_out)
                        plan["streamed"] = False
                        plan["stream_lines_executed"] = 0
                        plan["first_action_ms"] = None
                    elif isinstance(raw_out, str):
                        plan = self._consume_vision_stream(
                            iter([raw_out]),
                            t_attempt=t_attempt,
                            abort_token=abort_token,
                            is_aborted=is_aborted,
                            on_stream_step=eff_on_step,
                        )
                    elif hasattr(raw_out, "__iter__") and not isinstance(raw_out, (bytes, bytearray, list)):
                        plan = self._consume_vision_stream(
                            iter(raw_out),
                            t_attempt=t_attempt,
                            abort_token=abort_token,
                            is_aborted=is_aborted,
                            on_stream_step=eff_on_step,
                        )
                    else:
                        plan = parse_vision_plan_json(raw_out)
                        plan["streamed"] = False
                        plan["stream_lines_executed"] = 0
                        plan["first_action_ms"] = None
                elif provider == GUI_PROVIDER_OPENAI:
                    stream_it = self._stream_openai_compat_vision(
                        effort=thinking_level,
                        model=model_id,
                        next_prompt=next_prompt,
                        jpeg_bytes=jpeg_bytes,
                        timeout_s=attempt_timeout,
                        abort_token=abort_token,
                    )
                    plan = self._consume_vision_stream(
                        stream_it,
                        t_attempt=t_attempt,
                        abort_token=abort_token,
                        is_aborted=is_aborted,
                        on_stream_step=eff_on_step,
                    )
                else:
                    stream_it = self._stream_gemini_vision(
                        model=model_id,
                        next_prompt=next_prompt,
                        jpeg_bytes=jpeg_bytes,
                        thinking_level=thinking_level,
                        timeout_s=attempt_timeout,
                        abort_token=abort_token,
                    )
                    plan = self._consume_vision_stream(
                        stream_it,
                        t_attempt=t_attempt,
                        abort_token=abort_token,
                        is_aborted=is_aborted,
                        on_stream_step=eff_on_step,
                    )
                attempt_ms = round((time.perf_counter() - t_attempt) * 1000.0, 1)
                if idx == 0 and not skipped_by_cooldown:
                    primary_ms = attempt_ms
                else:
                    fallback_ms = attempt_ms
                round_ms = round((time.perf_counter() - t_round_start) * 1000.0, 1)
                round_meta = {
                    "round_ms": round_ms,
                    "primary_ms": primary_ms,
                    "fallback_ms": fallback_ms,
                    "primary_error_reason": primary_error_reason,
                    "skipped_primary_by_cooldown": skipped_by_cooldown,
                    "t_attempt": t_attempt,
                    "first_action_ms": plan.get("first_action_ms"),
                    "stream_lines_executed": int(plan.get("stream_lines_executed") or 0),
                    "streamed": bool(plan.get("streamed", False)),
                }
                return plan, model_id, failover_info, round_meta
            except RequestAbortedError:
                raise
            except Exception as exc:
                attempt_ms = round((time.perf_counter() - t_attempt) * 1000.0, 1)
                if idx == 0 and not skipped_by_cooldown:
                    primary_ms = attempt_ms
                else:
                    fallback_ms = attempt_ms
                last_exc = exc
                retryable, reason = _is_retryable_vision_error(exc)
                safe_err = _sanitize_vision_error(exc, api_key=api_key_for_redact)
                is_429 = (
                    (isinstance(exc, HTTPStatusError) and int(exc.status_code) == 429)
                    or reason == "http_429"
                    or "429" in safe_err
                    or "resource_exhausted" in safe_err.lower()
                )
                if idx == 0 and not skipped_by_cooldown:
                    primary_error_reason = f"{reason}: {safe_err}" if safe_err else reason
                    if is_429 and self._primary_429_cooldown_s > 0 and fallback and fallback != primary:
                        with self._lock:
                            self._primary_cooldown_until = time.monotonic() + self._primary_429_cooldown_s
                            self._primary_cooldown_model = primary
                            self._primary_cooldown_reason = safe_err or "http_429"
                            self._stats["primary_429_hits"] += 1
                if idx == 0 and len(models_to_try) > 1 and retryable and steps_dispatched_this_attempt == 0:
                    failover_info = {
                        "from_model": model_id,
                        "to_model": models_to_try[1],
                        "reason": reason,
                        "primary_error_reason": primary_error_reason,
                        "primary_ms": primary_ms,
                        "error": safe_err,
                        "cooldown_armed": bool(is_429 and self._primary_429_cooldown_s > 0),
                    }
                    with self._lock:
                        self._stats["failovers"] += 1
                    self._emit_event(
                        status="failover",
                        round_idx=round_idx,
                        model=models_to_try[1],
                        goal=str(meta.get("goal") or ""),
                        summary=f"GUI 引擎 第 {round_idx}/{self.config.max_rounds} 轮 · {model_id} 触发 {reason}，自动切至 {models_to_try[1]}",
                        detail={
                            **failover_info,
                            "round_ms": round((time.perf_counter() - t_round_start) * 1000.0, 1),
                        },
                    )
                    continue
                raise

        assert last_exc is not None
        raise last_exc

    # ── Prompt Construction ──

    @staticmethod
    def _build_round_prompt(
        *,
        goal: str,
        app_hint: str,
        round_idx: int,
        max_rounds: int,
        cap: Dict[str, Any],
        history: Sequence[Dict[str, Any]],
        user_confirmed: bool = False,
        app_note_section: str = "",
        speculative_section: str = "",
        first_round_plan: bool = False,
    ) -> str:
        meta = cap.get("capture_meta") if isinstance(cap.get("capture_meta"), dict) else {}
        bbox = meta.get("bbox") or {}
        frame_bbox_list = _extract_frame_bbox_list(cap)
        win_title = str(cap.get("window_title") or meta.get("window_title") or "")
        proc_name = str(meta.get("process_name") or "")
        scope = str(cap.get("scope") or "window")
        lines = [
            f"用户目标 (goal): {goal}",
            f"目标应用提示 (app_hint): {app_hint or '无'}",
            f"当前轮次: 第 {round_idx}/{max_rounds} 轮",
            f"当前截图范围 (单坐标系锁定): scope={scope}, frame_bbox={json.dumps(frame_bbox_list or bbox, ensure_ascii=False)}（分辨率 {cap.get('width', 0)}x{cap.get('height', 0)}，四边已叠加 0-1000 坐标标尺）",
            f"当前前台业务窗口: title={win_title!r}, process={proc_name!r}, bbox={json.dumps(bbox, ensure_ascii=False)}",
        ]
        if speculative_section and round_idx == 1:
            lines.append(str(speculative_section).strip())
        if app_note_section:
            lines.append(str(app_note_section).strip())
        if user_confirmed:
            lines.append("用户确认状态: 用户已明确口头确认允许执行此前请求的高风险操作，请继续完成并验证。")
        if app_hint and round_idx == 1 and not speculative_section:
            hint_l = app_hint.lower()
            if hint_l not in win_title.lower() and hint_l not in proc_name.lower():
                lines.append(
                    f"提示：当前前台窗口似乎不是 {app_hint}，如需切换或启动该应用，请在 steps 开头安排 focus_window 或 open_app + wait。"
                )
        if round_idx == 1 and _is_web_lookup_goal(goal):
            lines.append(
                "实时网页查询起手提示：当前目标涉及实时信息查询或浏览网页。"
                "若当前画面尚未显示目标网页，首轮请优先直接调用 `web_search`（或 `open_url`）+ `wait` 用默认浏览器打开结果页；"
                "下一轮看图点开高价值结果页并滚动展示核心内容，最后在 `message` 中把页面上亲眼看到的真实结论简短汇报给用户。"
            )
        if history:
            lines.append("已执行历史与上一步结果 evidence:")
            for item in history[-5:]:
                lines.append(json.dumps(item, ensure_ascii=False))
            lines.append("请仔细观察最新截图，验证上一步是否真正生效；确认达成才返回 status='done'，否则反思并调整策略。")
        elif first_round_plan:
            lines.append(
                "首轮轻规划：按依赖拆成至多三步，确定验收依据，不输出计划。直接给出当前画面支持的安全指令，"
                "需新画面再判断时停在此处。目标不明用 failed 请用户补充，高风险先 confirm。"
            )
        else:
            lines.append("请观察当前截图，规划本轮步骤（或如目标已达成直接返回 done）。")
        return "\n".join(lines)

    # ── Fast Path Execution ──

    def _run_fast_path(
        self,
        fp_kind: str,
        fp_args: Dict[str, Any],
        *,
        goal: str,
        confirmed: bool,
        confirmation_token: str,
        foreground_window: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        with self._lock:
            self._stats["fast_path_hits"] += 1
        if fp_kind == "scroll":
            delta = int(fp_args.get("delta") or -480)
            fg = foreground_window
            fg_rect = fg.get("rect") if isinstance(fg, dict) else None
            if isinstance(fg_rect, (tuple, list)) and len(fg_rect) == 4:
                step_scroll: Dict[str, Any] = {
                    "action": "scroll",
                    "delta": delta,
                    "x_norm": 500,
                    "y_norm": 500,
                    "scope": "window",
                }
                res = self.desktop_actions.desktop_act(
                    [step_scroll],
                    explicit_bbox=[int(v) for v in fg_rect],
                    explicit_scope="window",
                )
                if not res.get("ok") and res.get("error_code") in ("protected_window", "window_bbox_unavailable"):
                    res = self.desktop_actions.desktop_act([{"action": "scroll", "delta": delta}])
            else:
                res = self.desktop_actions.desktop_act([{"action": "scroll", "delta": delta}])
            ok = bool(res.get("ok"))
            if ok:
                with self._lock:
                    self._last_scroll_memory = {
                        "delta": delta,
                        "direction": "down" if delta < 0 else "up",
                        "ts": time.monotonic(),
                    }
            msg = str(res.get("message") or fp_args.get("label") or ("已完成滚动" if ok else res.get("error") or "滚动失败"))
            status = "done" if ok else ("blocked" if res.get("blocked") else "failed")
            return {
                "ok": ok,
                "status": status,
                "message": msg,
                "rounds": 0,
                "model_used": "fast_path",
                "fast_path": True,
                "steps_executed": [{"action": "scroll", "delta": delta}],
                "evidence": [res],
                "requires_confirmation": False,
                "confirmation_token": "",
                "delta": delta,
                "from_scroll_memory": bool(fp_args.get("from_memory", False)),
                **({"error_code": res["error_code"]} if res.get("error_code") else {}),
            }

        if fp_kind == "open_url":
            target_url = str(fp_args.get("url") or "")
            if self.speculative_early_act is not None and not fp_args.get("unsafe_scheme"):
                try:
                    spec_hit = self.speculative_early_act.match_recent_action("open_url", target_url)
                except Exception:
                    spec_hit = None
                if spec_hit is not None:
                    try:
                        self.speculative_early_act.record_dedupe_reuse(spec_hit)
                    except Exception:
                        pass
                    return {
                        "ok": True,
                        "status": "done",
                        "blocked": False,
                        "message": f"前置抢跑已打开网址：{spec_hit.get('display_name') or target_url}，已直接复用无需重复打开。",
                        "rounds": 0,
                        "model_used": "fast_path",
                        "fast_path": True,
                        "reused_speculative": True,
                        "speculative_action": spec_hit,
                        "steps_executed": [],
                        "evidence": [{"ok": True, "reused_speculative": True, "speculative_action": spec_hit}],
                        "requires_confirmation": False,
                        "confirmation_token": "",
                        "url": str(spec_hit.get("raw_target") or target_url),
                    }
            res = self.desktop_actions.desktop_open_url(target_url)
            ok = bool(res.get("ok"))
            msg = str(
                res.get("message")
                or res.get("error")
                or (f"已打开网址：{res.get('url') or target_url}" if ok else "打开网址失败")
            )
            status = "done" if ok else ("blocked" if res.get("blocked") else "failed")
            return {
                "ok": ok,
                "status": status,
                "blocked": bool(res.get("blocked", False)),
                "message": msg,
                "rounds": 0,
                "model_used": "fast_path",
                "fast_path": True,
                "steps_executed": [{"action": "open_url", "url": target_url}] if ok else [],
                "evidence": [res],
                "requires_confirmation": False,
                "confirmation_token": "",
                "url": str(res.get("url") or target_url),
                **({"error_code": res["error_code"]} if res.get("error_code") else {}),
            }

        if fp_kind == "hotkey":
            res = self.desktop_actions.desktop_hotkey(fp_args["keys"])
            ok = bool(res.get("ok"))
            msg = str(res.get("message") or fp_args.get("label") or ("已执行快捷键" if ok else res.get("error") or "执行失败"))
            status = "done" if ok else ("blocked" if res.get("blocked") else "failed")
            return {
                "ok": ok,
                "status": status,
                "message": msg,
                "rounds": 0,
                "model_used": "fast_path",
                "fast_path": True,
                "steps_executed": [{"action": "hotkey", "keys": fp_args["keys"]}],
                "evidence": [res],
                "requires_confirmation": False,
                "confirmation_token": "",
                **({"error_code": res["error_code"]} if res.get("error_code") else {}),
            }

        if fp_kind == "clear_overlay":
            if self.screen_overlay is not None:
                res = self.screen_overlay.clear(reason="gui_agent_clear")
            else:
                res = {"ok": True, "cleared_count": 0}
            return {
                "ok": bool(res.get("ok", True)),
                "status": "done",
                "message": "已清空屏幕标注。",
                "rounds": 0,
                "model_used": "fast_path",
                "fast_path": True,
                "steps_executed": [{"action": "annotate", "annotate_action": "clear"}],
                "evidence": [res],
                "requires_confirmation": False,
                "confirmation_token": "",
            }

        if fp_kind == "open_app":
            if self.speculative_early_act is not None:
                try:
                    spec_hit = self.speculative_early_act.match_recent_action("open_app", fp_args["app_name"])
                except Exception:
                    spec_hit = None
                if spec_hit is not None:
                    try:
                        self.speculative_early_act.record_dedupe_reuse(spec_hit)
                    except Exception:
                        pass
                    disp = str(spec_hit.get("display_name") or fp_args["app_name"])
                    return {
                        "ok": True,
                        "status": "done",
                        "message": f"前置抢跑已打开 {disp}，已直接复用无需重复打开。",
                        "rounds": 0,
                        "model_used": "fast_path",
                        "fast_path": True,
                        "reused_speculative": True,
                        "speculative_action": spec_hit,
                        "steps_executed": [],
                        "evidence": [{"ok": True, "reused_speculative": True, "speculative_action": spec_hit}],
                        "requires_confirmation": False,
                        "confirmation_token": "",
                    }
            res = self.desktop_actions.desktop_open_app(fp_args["app_name"])
            ok = bool(res.get("ok"))
            msg = str(res.get("message") or res.get("error") or (f"已打开 {res.get('app_name') or fp_args['app_name']}" if ok else "打开应用失败"))
            status = "done" if ok else ("blocked" if res.get("blocked") else "failed")
            return {
                "ok": ok,
                "status": status,
                "message": msg,
                "rounds": 0,
                "model_used": "fast_path",
                "fast_path": True,
                "steps_executed": [{"action": "open_app", "app_name": fp_args["app_name"]}],
                "evidence": [res],
                "requires_confirmation": False,
                "confirmation_token": "",
                **({"error_code": res["error_code"]} if res.get("error_code") else {}),
                **({"candidates": res["candidates"], "fuzzy_fallback": bool(res.get("fuzzy_fallback"))} if res.get("candidates") else {}),
            }

        if fp_kind == "focus_window":
            if self.speculative_early_act is not None:
                try:
                    spec_hit = self.speculative_early_act.match_recent_action("focus_window", fp_args["query"])
                except Exception:
                    spec_hit = None
                if spec_hit is not None:
                    try:
                        self.speculative_early_act.record_dedupe_reuse(spec_hit)
                    except Exception:
                        pass
                    disp = str(spec_hit.get("display_name") or fp_args["query"])
                    return {
                        "ok": True,
                        "status": "done",
                        "message": f"前置抢跑已切换到窗口：{disp}，已直接复用无需重复切窗。",
                        "rounds": 0,
                        "model_used": "fast_path",
                        "fast_path": True,
                        "reused_speculative": True,
                        "speculative_action": spec_hit,
                        "steps_executed": [],
                        "evidence": [{"ok": True, "reused_speculative": True, "speculative_action": spec_hit}],
                        "requires_confirmation": False,
                        "confirmation_token": "",
                    }
            res = self.desktop_actions.desktop_focus_window(fp_args["query"])
            if res.get("status") == "disambiguation_required" or res.get("error_code") == "multiple_windows_matched":
                return {
                    "ok": False,
                    "status": "disambiguation_required",
                    "error_code": "multiple_windows_matched",
                    "query": str(res.get("query") or fp_args["query"]),
                    "tool": str(res.get("tool") or "desktop_focus_window"),
                    "candidates": list(res.get("candidates") or []),
                    "selection_token": str(res.get("selection_token") or ""),
                    "expires_in_s": int(res.get("expires_in_s") or 30),
                    "message": str(res.get("message") or "匹配到多个同名窗口，请确认要切换到第几个。"),
                    "rounds": 0,
                    "model_used": "fast_path",
                    "fast_path": True,
                    "steps_executed": [],
                    "evidence": [res],
                    "requires_confirmation": False,
                    "confirmation_token": "",
                }
            ok = bool(res.get("ok"))
            msg = str(res.get("message") or res.get("error") or (f"已切换到窗口：{res.get('title') or fp_args['query']}" if ok else "切换窗口失败"))
            status = "done" if ok else ("blocked" if res.get("blocked") else "failed")
            return {
                "ok": ok,
                "status": status,
                "message": msg,
                "rounds": 0,
                "model_used": "fast_path",
                "fast_path": True,
                "steps_executed": [{"action": "focus_window", "query": fp_args["query"]}],
                "evidence": [res],
                "requires_confirmation": False,
                "confirmation_token": "",
                **({"error_code": res["error_code"]} if res.get("error_code") else {}),
            }

        if fp_kind == "window_action":
            res = self.desktop_actions.desktop_window_action(
                fp_args["action"],
                fp_args.get("query", ""),
                scale=fp_args.get("scale"),
                width_pct=fp_args.get("width_pct"),
                height_pct=fp_args.get("height_pct"),
            )
            if res.get("status") == "disambiguation_required" or res.get("error_code") == "multiple_windows_matched":
                return {
                    "ok": False,
                    "status": "disambiguation_required",
                    "error_code": "multiple_windows_matched",
                    "query": str(res.get("query") or fp_args.get("query", "")),
                    "tool": str(res.get("tool") or "desktop_window_action"),
                    "candidates": list(res.get("candidates") or []),
                    "selection_token": str(res.get("selection_token") or ""),
                    "expires_in_s": int(res.get("expires_in_s") or 30),
                    "message": str(res.get("message") or "匹配到多个同名窗口，请确认要操作第几个。"),
                    "rounds": 0,
                    "model_used": "fast_path",
                    "fast_path": True,
                    "steps_executed": [],
                    "evidence": [res],
                    "requires_confirmation": False,
                    "confirmation_token": "",
                }
            ok = bool(res.get("ok"))
            msg = str(res.get("message") or res.get("error") or ("窗口操作已完成" if ok else "窗口操作失败"))
            status = "done" if ok else ("blocked" if res.get("blocked") else "failed")
            return {
                "ok": ok,
                "status": status,
                "message": msg,
                "rounds": 0,
                "model_used": "fast_path",
                "fast_path": True,
                "steps_executed": [{"action": "window_action", "window_action": fp_args["action"], "query": fp_args.get("query", "")}],
                "evidence": [res],
                "requires_confirmation": False,
                "confirmation_token": "",
                **({"resized": res["resized"], "reason": res.get("reason", "")} if "resized" in res else {}),
                **({"error_code": res["error_code"]} if res.get("error_code") else {}),
            }

        if fp_kind == "close_window":
            res = self.desktop_actions.desktop_close_window(
                fp_args["query"],
                confirmed=confirmed,
                confirmation_token=confirmation_token,
            )
            if res.get("status") == "disambiguation_required" or res.get("error_code") == "multiple_windows_matched":
                return {
                    "ok": False,
                    "status": "disambiguation_required",
                    "error_code": "multiple_windows_matched",
                    "query": str(res.get("query") or fp_args["query"]),
                    "tool": str(res.get("tool") or "desktop_close_window"),
                    "candidates": list(res.get("candidates") or []),
                    "selection_token": str(res.get("selection_token") or ""),
                    "expires_in_s": int(res.get("expires_in_s") or 30),
                    "message": str(res.get("message") or "匹配到多个同名窗口，请确认要关闭第几个。"),
                    "rounds": 0,
                    "model_used": "fast_path",
                    "fast_path": True,
                    "steps_executed": [],
                    "evidence": [res],
                    "requires_confirmation": False,
                    "confirmation_token": "",
                }
            if res.get("requires_confirmation"):
                return {
                    "ok": False,
                    "status": "need_confirm",
                    "message": str(res.get("action_summary") or res.get("message") or "关闭窗口属于高风险动作，请先口头确认。"),
                    "action_summary": str(res.get("action_summary") or ""),
                    "rounds": 0,
                    "model_used": "fast_path",
                    "fast_path": True,
                    "steps_executed": [],
                    "evidence": [res],
                    "requires_confirmation": True,
                    "confirmation_token": str(res.get("confirmation_token") or ""),
                    "expires_in_s": int(res.get("expires_in_s") or self._confirmation_ttl_s),
                }
            ok = bool(res.get("ok"))
            msg = str(res.get("message") or res.get("error") or ("已关闭窗口" if ok else "关闭窗口失败"))
            status = "done" if ok else ("blocked" if res.get("blocked") else "failed")
            return {
                "ok": ok,
                "status": status,
                "message": msg,
                "rounds": 0,
                "model_used": "fast_path",
                "fast_path": True,
                "steps_executed": [{"action": "close_window", "query": fp_args["query"]}],
                "evidence": [res],
                "requires_confirmation": False,
                "confirmation_token": "",
                **({"error_code": res["error_code"]} if res.get("error_code") else {}),
            }

        return {
            "ok": False,
            "status": "failed",
            "message": f"未知快速路径：{fp_kind}",
            "rounds": 0,
            "model_used": "fast_path",
            "steps_executed": [],
            "evidence": [],
            "requires_confirmation": False,
            "confirmation_token": "",
        }

    # ── Main Closed-Loop Execution: run_goal ──

    def run_goal(
        self,
        goal: str,
        *,
        app_hint: str = "",
        confirmed: bool = False,
        confirmation_token: str = "",
        scope: Optional[str] = None,
        selection_token: str = "",
        window_index: Optional[int] = None,
        hwnd: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Execute a natural-language desktop GUI goal in a closed visual observe->act->verify loop."""
        clean_goal = str(goal or "").strip()
        clean_hint = str(app_hint or "").strip()
        clean_tok = str(confirmation_token or "").strip()
        clean_sel_tok = str(selection_token or "").strip()

        if not clean_goal and not clean_sel_tok and hwnd is None:
            return {
                "ok": False,
                "status": "failed",
                "error_code": "empty_goal",
                "message": "请提供明确的桌面操控目标（goal）。",
                "rounds": 0,
                "model_used": "",
                "steps_executed": [],
                "evidence": [],
                "requires_confirmation": False,
                "confirmation_token": "",
            }

        # Layer 2 verbal preference lock (e.g. "以后听歌都默认用 QQ 音乐")
        if clean_goal and not clean_sel_tok and self.user_habits is not None:
            try:
                vp = self.user_habits.apply_verbal_preference(clean_goal)
            except Exception:
                vp = None
            if isinstance(vp, dict) and vp.get("matched"):
                return {
                    "ok": True,
                    "status": "done",
                    "fast_path": True,
                    "model_used": "user_habits",
                    "message": str(vp.get("message") or "已更新并锁定默认软件偏好。"),
                    "habit_updated": {
                        "intent": vp.get("intent"),
                        "app_name": vp.get("app_name"),
                        "locked": True,
                    },
                    "rounds": 0,
                    "steps_executed": [],
                    "evidence": [],
                    "requires_confirmation": False,
                    "confirmation_token": "",
                }

        # Master switch guardrail
        if not self.desktop_actions.desktop_control_enabled:
            self._emit_event(
                status="blocked",
                goal=clean_goal,
                summary="桌面操控总开关已关闭，已拦截本次 GUI 视觉操作",
                detail={"error_code": "desktop_control_disabled"},
            )
            return {
                "ok": False,
                "status": "blocked",
                "blocked": True,
                "error_code": "desktop_control_disabled",
                "message": "桌面操控总开关已关闭（desktop_control_disabled），已拦截本次操作。",
                "rounds": 0,
                "model_used": "",
                "steps_executed": [],
                "evidence": [],
                "requires_confirmation": False,
                "confirmation_token": "",
            }

        # Capture epoch tokens BEFORE waiting on _run_lock so an emergency_stop during queueing aborts cleanly
        with self._lock:
            entry_ga_epoch = self._abort_epoch
        entry_dc_epoch = int(self.desktop_actions.snapshot().get("abort_epoch", 0))

        # Check pending GUI confirmation record first (when resuming after user verbal confirmation)
        resumed_confirm: Optional[_PendingGuiConfirmation] = None
        if confirmed and clean_tok:
            with self._lock:
                self._prune_expired_confirmations_locked()
                resumed_confirm = self._pending_confirmations.pop(clean_tok, None)

        with self._run_lock:
            # Synchronize briefly if a speculative early-act starter is literally mid-execution
            if self.speculative_early_act is not None:
                try:
                    self.speculative_early_act.wait_if_in_flight(timeout_s=0.45)
                except Exception:
                    pass
            # Verify abort epochs & master switch IMMEDIATELY after acquiring _run_lock
            # (prevents queued fast_path or visual_loop from running after emergency_stop or falsely clearing _abort_flag!)
            with self._lock:
                ga_epoch_now = self._abort_epoch
            dc_epoch_now = int(self.desktop_actions.snapshot().get("abort_epoch", 0))
            if (
                ga_epoch_now != entry_ga_epoch
                or dc_epoch_now != entry_dc_epoch
                or not self.desktop_actions.desktop_control_enabled
            ):
                with self._lock:
                    self._last_goal = clean_goal[:120]
                    self._last_status = "emergency_stopped"
                    self._last_rounds = 0
                    self._last_message = "排队期间触发急停，已中止操作。"
                    self._stats["emergency_stopped"] += 1
                self._emit_event(
                    status="emergency_stopped",
                    round_idx=0,
                    model="fast_path",
                    goal=clean_goal,
                    summary="排队期间触发急停，已安全中止（未清除急停标志）",
                    detail={"error_code": "emergency_stopped", "entry_epoch": entry_ga_epoch, "current_epoch": ga_epoch_now},
                )
                return {
                    "ok": False,
                    "status": "emergency_stopped",
                    "aborted": True,
                    "emergency_stopped": True,
                    "error_code": "emergency_stopped",
                    "message": "已触发急停，排队中的桌面操控已中止。",
                    "rounds": 0,
                    "model_used": "",
                    "steps_executed": [],
                    "evidence": [],
                    "requires_confirmation": False,
                    "confirmation_token": "",
                }

            # Direct window selection resolution after disambiguation_required (zero vision latency, lock+epoch protected)
            if clean_sel_tok or (hwnd is not None and not clean_goal):
                with self._lock:
                    self._stats["runs"] += 1
                self._set_active_state(True, goal=clean_goal or "选择目标窗口", round_idx=0, model="fast_path")
                try:
                    sel_res = self.desktop_actions.select_window(
                        selection_token=clean_sel_tok,
                        window_index=window_index,
                        hwnd=hwnd,
                        confirmed=confirmed,
                        confirmation_token=clean_tok,
                    )
                finally:
                    self._set_active_state(False)
                ok = bool(sel_res.get("ok"))
                status = (
                    "need_confirm"
                    if sel_res.get("requires_confirmation")
                    else ("done" if ok else ("blocked" if sel_res.get("blocked") else "failed"))
                )
                msg = str(sel_res.get("message") or sel_res.get("error") or ("已切换到目标窗口" if ok else "选择目标窗口失败"))
                with self._lock:
                    self._last_goal = (clean_goal or "选择目标窗口")[:120]
                    self._last_status = status
                    self._last_rounds = 0
                    self._last_model_used = "fast_path"
                    self._last_message = msg[:200]
                    if status == "done":
                        self._stats["succeeded"] += 1
                    elif status == "need_confirm":
                        self._stats["need_confirm"] += 1
                    else:
                        self._stats["failed"] += 1
                self._emit_event(
                    status="executed" if ok else ("pending_confirmation" if status == "need_confirm" else status),
                    round_idx=0,
                    model="fast_path",
                    goal=clean_goal or "选择目标窗口",
                    summary=f"窗口消歧直达 · {msg}",
                    detail={"fast_path": True, "selection_token": clean_sel_tok},
                )
                return {
                    "ok": ok,
                    "status": status,
                    "message": msg,
                    "rounds": 0,
                    "model_used": "fast_path",
                    "fast_path": True,
                    "steps_executed": [{"action": "select_window", "selection_token": clean_sel_tok, "window_index": window_index, "hwnd": hwnd}],
                    "evidence": [sel_res],
                    "requires_confirmation": bool(sel_res.get("requires_confirmation", False)),
                    "confirmation_token": str(sel_res.get("confirmation_token") or ""),
                    **({"error_code": sel_res["error_code"]} if sel_res.get("error_code") else {}),
                }

            # Conservative zero-vision 20ms instant command layer (now strictly under _run_lock + epoch guard!)
            if self._enable_fast_path and resumed_confirm is None:
                fg_win_fn = getattr(self.desktop_actions, "get_foreground_business_window", None)
                live_fg_win: Optional[Dict[str, Any]] = None
                if callable(fg_win_fn):
                    try:
                        live_fg_win = fg_win_fn()
                    except Exception:
                        live_fg_win = None
                with self._lock:
                    scroll_mem_snap = dict(self._last_scroll_memory) if self._last_scroll_memory else None
                t_fp_start = time.perf_counter()
                fp = _match_fast_path(
                    clean_goal,
                    clean_hint,
                    foreground_window=live_fg_win,
                    last_scroll=scroll_mem_snap,
                )
                if fp is not None:
                    fp_kind, fp_args = fp
                    with self._lock:
                        self._stats["runs"] += 1
                    self._set_active_state(True, goal=clean_goal, round_idx=0, model="fast_path")
                    try:
                        fp_first_ms = round((time.perf_counter() - t_fp_start) * 1000.0, 1)
                        res = self._run_fast_path(
                            fp_kind,
                            fp_args,
                            goal=clean_goal,
                            confirmed=confirmed,
                            confirmation_token=clean_tok,
                            foreground_window=live_fg_win,
                        )
                        res.setdefault("first_action_ms", fp_first_ms)
                        res.setdefault("stream_lines_executed", 0)
                    finally:
                        self._set_active_state(False)

                    # Re-check epoch in case emergency_stop fired concurrently during fast_path
                    with self._lock:
                        aborted_mid_fp = self._abort_epoch != entry_ga_epoch
                    if aborted_mid_fp or res.get("aborted") or res.get("error_code") == "emergency_stopped":
                        res = {
                            **res,
                            "ok": False,
                            "status": "emergency_stopped",
                            "aborted": True,
                            "emergency_stopped": True,
                            "error_code": "emergency_stopped",
                            "message": "已触发急停，快速路径操作已中止。",
                        }

                    with self._lock:
                        self._last_goal = clean_goal
                        self._last_status = res["status"]
                        self._last_rounds = 0
                        self._last_model_used = res.get("model_used", "fast_path")
                        self._last_message = res.get("message", "")
                        self._last_first_action_ms = res.get("first_action_ms")
                        self._stats["first_action_ms"] = res.get("first_action_ms")
                        if res["status"] == "done":
                            self._stats["succeeded"] += 1
                        elif res["status"] == "need_confirm":
                            self._stats["need_confirm"] += 1
                        elif res["status"] == "disambiguation_required":
                            self._stats["disambiguation_required"] += 1
                        elif res["status"] == "emergency_stopped":
                            self._stats["emergency_stopped"] += 1
                        else:
                            self._stats["failed"] += 1
                    ev_st = (
                        "executed"
                        if res["ok"]
                        else ("pending_confirmation" if res["status"] == "need_confirm" else res["status"])
                    )
                    self._emit_event(
                        status=ev_st,
                        round_idx=0,
                        model="fast_path",
                        goal=clean_goal,
                        summary=f"快速路径 · {res.get('message', clean_goal)}",
                        detail={
                            "fast_path": True,
                            "kind": fp_kind,
                            "first_action_ms": res.get("first_action_ms"),
                            "stream_lines_executed": int(self._stats.get("stream_lines_executed", 0)),
                            **(
                                {
                                    "error_code": res.get("error_code"),
                                    "query": res.get("query"),
                                    "candidates": res.get("candidates"),
                                    "selection_token": res.get("selection_token"),
                                    "expires_in_s": res.get("expires_in_s"),
                                }
                                if res["status"] == "disambiguation_required"
                                else {}
                            ),
                        },
                    )
                    return res

            # If caller sent confirmed=True with a ga_ token that is missing/expired/cleared by emergency_stop -> reject!
            if confirmed and resumed_confirm is None and (not clean_tok or clean_tok.startswith("ga_")):
                err_code = "missing_confirmation_token" if not clean_tok else "invalid_or_expired_token"
                msg = (
                    "高风险操作必须提供有效的 confirmation_token。"
                    if not clean_tok
                    else "确认令牌无效、已过期或已被急停清空，请重新确认后再执行。"
                )
                self._emit_event(
                    status="blocked",
                    goal=clean_goal,
                    summary=f"高风险确认令牌校验失败：{msg}",
                    detail={"error_code": err_code},
                )
                return {
                    "ok": False,
                    "status": "need_confirm",
                    "blocked": True,
                    "requires_confirmation": True,
                    "confirmation_token": "",
                    "error_code": err_code,
                    "message": msg,
                    "rounds": 0,
                    "model_used": "",
                    "steps_executed": [],
                    "evidence": [],
                }

            # v40: Explicitly reset & elevate per-goal click budget to 12 so self-recovery never hits the 5-click wall
            self.desktop_actions.reset_turn_click_budget(
                reason="gui_agent_run_goal",
                max_steps=DEFAULT_GUI_MAX_CLICK_STEPS,
            )
            effective_hint = clean_hint
            if not effective_hint and self.user_habits is not None:
                try:
                    effective_hint = str(
                        self.user_habits.resolve_soft_app_hint(goal=clean_goal, app_hint="") or ""
                    ).strip()
                except Exception:
                    effective_hint = ""
            return self._run_visual_loop(
                goal=clean_goal,
                app_hint=effective_hint,
                explicit_app_hint=clean_hint,
                confirmed=bool(confirmed),
                confirmation_token=clean_tok,
                resumed_confirm=resumed_confirm,
                scope=scope,
                entry_ga_epoch=entry_ga_epoch,
                entry_dc_epoch=entry_dc_epoch,
            )

    def _choose_initial_scope(self, requested_scope: Optional[str], goal: str, app_hint: str) -> str:
        """Prefer `window` when a target business app window is visible (sharper text & exact window lock);
        use `screen` for explicit screen requests or desktop/cross-window tasks.
        """
        if requested_scope is not None and str(requested_scope).strip().lower() in ("window", "screen"):
            return normalize_scope(requested_scope)
        if _DESKTOP_WIDE_GOAL_RE.search(goal or ""):
            return "screen"
        peek_fn = getattr(self.screen_vision, "peek_top_business_window", None)
        if callable(peek_fn):
            try:
                top_win = peek_fn()
                if isinstance(top_win, dict) and top_win.get("rect"):
                    return "window"
            except Exception:
                pass
        return normalize_scope(None, default=self.screen_vision.default_scope)

    def _resolve_uia_steps(
        self,
        steps: Sequence[Dict[str, Any]],
        *,
        frame_bbox: Optional[Sequence[int]],
        frame_hwnd: int = 0,
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """Prefer a unique UIA rectangle, otherwise retain the vision coordinates unchanged.

        This is deliberately a locator only: every final action still runs through desktop_act,
        preserving its pixel validation, pointer lease, human-takeover abort, and confirmation checks.
        """
        prepared: List[Dict[str, Any]] = []
        outcomes: List[Dict[str, Any]] = []
        for index, raw_step in enumerate(steps):
            step = dict(raw_step)
            action = str(step.get("action") or step.get("type") or "").strip().lower()
            target = _clean_uia_target(step.get("uia_target"))
            if action not in _UIA_LOCATABLE_ACTIONS or target is None:
                prepared.append(step)
                continue
            try:
                located = self._uia_locator(target, hwnd=int(frame_hwnd or 0))
            except Exception:
                located = {"ok": False, "error_code": "uia_locator_error"}
            rect = _uia_rect_in_frame(located.get("rect") if isinstance(located, dict) else None, frame_bbox)
            if (
                isinstance(located, dict)
                and located.get("ok")
                and rect is not None
                and _uia_hwnd_matches(located, frame_hwnd)
            ):
                assert frame_bbox is not None
                f_left, f_top, f_right, f_bottom = (int(v) for v in frame_bbox)
                left, top, right, bottom = rect
                step["x_norm"] = round((((left + right) / 2.0 - f_left) / (f_right - f_left)) * 1000.0, 1)
                step["y_norm"] = round((((top + bottom) / 2.0 - f_top) / (f_bottom - f_top)) * 1000.0, 1)
                step["uia_resolved"] = True
                outcomes.append({"step": index, "status": "hit", "rect": list(rect)})
                with self._lock:
                    self._stats["uia_locator_hits"] = int(self._stats.get("uia_locator_hits", 0)) + 1
            else:
                # The original visual coordinates are the explicit, safe fallback.
                reason = str(located.get("error_code") or "uia_out_of_frame") if isinstance(located, dict) else "uia_invalid_response"
                outcomes.append({"step": index, "status": "visual_fallback", "reason": reason})
                with self._lock:
                    self._stats["uia_locator_fallbacks"] = int(self._stats.get("uia_locator_fallbacks", 0)) + 1
            prepared.append(step)
        return prepared, outcomes

    def _run_visual_loop(
        self,
        *,
        goal: str,
        app_hint: str,
        explicit_app_hint: str,
        confirmed: bool,
        confirmation_token: str,
        resumed_confirm: Optional[_PendingGuiConfirmation],
        scope: Optional[str],
        entry_ga_epoch: Optional[int] = None,
        entry_dc_epoch: Optional[int] = None,
    ) -> Dict[str, Any]:
        with self._lock:
            self._stats["runs"] += 1
            start_ga_epoch = self._abort_epoch if entry_ga_epoch is None else int(entry_ga_epoch)
            max_rounds = int(self.config.max_rounds)
            total_timeout_s = float(self.config.timeout_s)
            primary_model = self.config.active_model_id()
            cap_max_width = int(self.config.capture_max_width or DEFAULT_GUI_CAPTURE_MAX_WIDTH)
            cap_quality = int(self.config.capture_quality or DEFAULT_GUI_CAPTURE_QUALITY)

        start_dc_epoch = (
            int(self.desktop_actions.snapshot().get("abort_epoch", 0))
            if entry_dc_epoch is None
            else int(entry_dc_epoch)
        )
        abort_tok = AbortToken(generation=start_ga_epoch)
        with self._lock:
            self._active_aborts.append(abort_tok)

        def _is_aborted() -> bool:
            if abort_tok.is_cancelled():
                return True
            if not self.desktop_actions.desktop_control_enabled:
                return True
            with self._lock:
                if self._abort_epoch != start_ga_epoch:
                    return True
            cur_dc_epoch = int(self.desktop_actions.snapshot().get("abort_epoch", 0))
            if cur_dc_epoch != start_dc_epoch:
                return True
            return False

        steps_executed: List[Dict[str, Any]] = []
        evidence: List[Dict[str, Any]] = []
        history: List[Dict[str, Any]] = []
        note_injected = False
        thoughts: List[str] = []
        failover_events: List[Dict[str, Any]] = []
        round_timings_ms: List[float] = []
        last_round_ms: Optional[float] = None
        goal_first_action_ms: Optional[float] = None
        prepared_host = None
        goal_stream_lines: int = 0
        last_primary_error_reason: str = ""
        model_used = primary_model
        rounds_done = 0
        start_ts = time.monotonic()
        eff_scope = self._choose_initial_scope(scope, goal, app_hint)

        self._set_active_state(True, goal=goal, round_idx=1, model=primary_model)
        self._emit_event(
            status="running",
            round_idx=1,
            max_rounds=max_rounds,
            model=primary_model,
            goal=goal,
            summary=f"GUI 引擎启动 · {primary_model}：{goal[:60]}",
        )

        try:
            # If resuming a confirmed high-risk batch that already had concrete pending steps, execute them first!
            if resumed_confirm is not None and resumed_confirm.pending_steps:
                prep_steps: List[Dict[str, Any]] = []
                for s_idx, raw_s in enumerate(resumed_confirm.pending_steps):
                    st = dict(raw_s)
                    if resumed_confirm.source == "desktop_actions" and s_idx == 0:
                        st["confirmed"] = True
                        st["confirmation_token"] = confirmation_token
                    prep_steps.append(st)

                # For vision-model-originated confirmation, temporarily approve high-risk confirmation
                # inside desktop_act because the user explicitly confirmed this exact GUI token.
                resumed_bbox = resumed_confirm.frame_bbox
                resumed_scope = resumed_confirm.frame_scope or None
                if resumed_confirm.source == "vision_model":
                    act_res = self._exec_steps_user_confirmed(
                        prep_steps,
                        explicit_bbox=resumed_bbox,
                        explicit_scope=resumed_scope,
                    )
                else:
                    act_res = self.desktop_actions.desktop_act(
                        prep_steps,
                        explicit_bbox=resumed_bbox,
                        explicit_scope=resumed_scope,
                    )

                steps_executed.extend(prep_steps)
                evidence.append({"round": 0, "resumed_confirmed": True, "result": act_res})
                history.append(
                    {
                        "round": 0,
                        "resumed_confirmed": True,
                        "steps": prep_steps,
                        "ok": bool(act_res.get("ok")),
                        "error_code": act_res.get("error_code", ""),
                        "error": act_res.get("error", ""),
                    }
                )
                if act_res.get("paused_by_user") or act_res.get("error_code") == "paused_by_user":
                    return self._finalize_result(
                        goal=goal,
                        ok=False,
                        status="paused_by_user",
                        message=str(act_res.get("error") or "检测到人类接管，已立即停止操作。"),
                        rounds=0,
                        model_used=model_used,
                        steps_executed=steps_executed,
                        evidence=evidence,
                        thoughts=thoughts,
                        failover_events=failover_events,
                        extra={"paused_by_user": True, "aborted": True, "error_code": "paused_by_user"},
                    )
                if _is_aborted() or act_res.get("aborted") or act_res.get("error_code") == "emergency_stopped":
                    return self._finalize_result(
                        goal=goal,
                        ok=False,
                        status="emergency_stopped",
                        message="已触发急停，操作中止。",
                        rounds=0,
                        model_used=model_used,
                        steps_executed=steps_executed,
                        evidence=evidence,
                        thoughts=thoughts,
                        failover_events=failover_events,
                        extra={"emergency_stopped": True, "aborted": True, "error_code": "emergency_stopped"},
                    )

            for round_idx in range(1, max_rounds + 1):
                if _is_aborted():
                    return self._finalize_result(
                        goal=goal,
                        ok=False,
                        status="emergency_stopped",
                        message="已触发急停，操作已中止。",
                        rounds=rounds_done,
                        model_used=model_used,
                        steps_executed=steps_executed,
                        evidence=evidence,
                        thoughts=thoughts,
                        failover_events=failover_events,
                        extra={"emergency_stopped": True, "aborted": True, "error_code": "emergency_stopped"},
                    )

                elapsed = time.monotonic() - start_ts
                remaining = total_timeout_s - elapsed
                if remaining <= 0.15:
                    return self._finalize_result(
                        goal=goal,
                        ok=False,
                        status="failed",
                        message=f"GUI 视觉操控超过总时长上限（{total_timeout_s:.0f} 秒），已安全停止。",
                        rounds=rounds_done,
                        model_used=model_used,
                        steps_executed=steps_executed,
                        evidence=evidence,
                        thoughts=thoughts,
                        failover_events=failover_events,
                        extra={"error_code": "timeout"},
                    )

                rounds_done = round_idx
                with self._lock:
                    self._current_round = round_idx

                # 1) Capture fresh frame with 0-1000 coordinate grid ruler (strictly in RAM; 1067px/q70 speedup)
                try:
                    cap = self.screen_vision.capture(
                        scope=eff_scope,
                        dedupe=False,
                        trigger="gui_agent",
                        focus=goal[:80],
                        grid_overlay=True,
                        max_width=cap_max_width,
                        jpeg_quality=cap_quality,
                    )
                except TypeError:
                    cap = self.screen_vision.capture(
                        scope=eff_scope,
                        dedupe=False,
                        trigger="gui_agent",
                        focus=goal[:80],
                        grid_overlay=True,
                    )
                if not cap.get("ok") or not cap.get("jpeg_bytes"):
                    err_code = str(cap.get("error_code") or "capture_failed")
                    err_msg = str(cap.get("error") or "截帧失败，无法继续 GUI 视觉操控。")
                    return self._finalize_result(
                        goal=goal,
                        ok=False,
                        status="blocked" if cap.get("blocked") else "failed",
                        message=err_msg,
                        rounds=rounds_done,
                        model_used=model_used,
                        steps_executed=steps_executed,
                        evidence=evidence,
                        thoughts=thoughts,
                        failover_events=failover_events,
                        extra={"blocked": bool(cap.get("blocked")), "error_code": err_code},
                    )

                # 2) Lock single-coordinate-system contract for this round (frame_scope + physical frame_bbox)
                frame_meta = cap.get("capture_meta") if isinstance(cap.get("capture_meta"), dict) else {}
                frame_scope = normalize_scope(frame_meta.get("scope") or cap.get("scope"), default=eff_scope)
                frame_bbox = _extract_frame_bbox_list(cap)
                frame_hwnd = int(frame_meta.get("hwnd") or cap.get("window_hwnd") or 0)

                # Build prompt & invoke vision model (with automatic primary -> fallback failover)
                speculative_section = ""
                recent_speculative_actions: List[Dict[str, Any]] = []
                if round_idx == 1 and self.speculative_early_act is not None:
                    try:
                        recent_speculative_actions = list(self.speculative_early_act.get_recent_actions() or [])
                        speculative_section = str(
                            self.speculative_early_act.build_gui_agent_context_section() or ""
                        ).strip()
                    except Exception:
                        recent_speculative_actions = []
                        speculative_section = ""
                app_note_section = ""
                # A scene default alone is not a target. Send one bounded hint on
                # the first matching frame only, never from titles or screen text.
                process_name = str(frame_meta.get("process_name") or "")
                if not note_injected and self.user_habits is not None and (explicit_app_hint or process_name):
                    try:
                        app_note_section = self.user_habits.build_gui_agent_note_section(
                            app_hint=app_hint, process_name=process_name,
                        )
                        note_injected = bool(app_note_section)
                    except Exception:
                        app_note_section = ""
                first_round_plan = round_idx == 1 and resumed_confirm is None and _needs_first_round_plan(goal)

                def _next_prompt() -> str:
                    # Consume the note per wire request, not per round: parameter retries,
                    # endpoint negotiation and model failover must not resend it.
                    nonlocal app_note_section
                    note, app_note_section = app_note_section, ""
                    return self._build_round_prompt(
                        first_round_plan=first_round_plan,
                        goal=goal,
                        app_hint=app_hint,
                        round_idx=round_idx,
                        max_rounds=max_rounds,
                        cap=cap,
                        history=history,
                        user_confirmed=bool(confirmed and resumed_confirm is not None),
                        app_note_section=note,
                        speculative_section=speculative_section,
                    )

                call_meta = {
                    "first_round_plan": first_round_plan,
                    "goal": goal,
                    "app_hint": app_hint,
                    "scope": frame_scope,
                    "window_title": cap.get("window_title", ""),
                    "process_name": frame_meta.get("process_name", ""),
                    "window_hwnd": frame_hwnd,
                    "bbox": frame_meta.get("bbox"),
                    "frame_bbox": frame_bbox,
                    "width": cap.get("width", 0),
                    "height": cap.get("height", 0),
                    "grid_overlay": bool(cap.get("grid_overlay", True)),
                    "app_note_injected": bool(app_note_section),
                    "speculative_context_injected": bool(speculative_section),
                    "recent_speculative_actions": recent_speculative_actions,
                }

                # 2b) Real-time per-line streaming executor (dispatched the instant each `\n` arrives!)
                uia_outcomes: List[Dict[str, Any]] = []
                round_start_lines = goal_stream_lines

                def _on_stream_step(step: Dict[str, Any], fa_ms: float) -> Dict[str, Any]:
                    nonlocal goal_first_action_ms, goal_stream_lines
                    line_outcomes = []
                    if step.get("uia_target"):
                        locator_start = time.perf_counter()
                        resolved, line_outcomes = self._resolve_uia_steps(
                            [step], frame_bbox=frame_bbox, frame_hwnd=frame_hwnd,
                        )
                        if _is_aborted():
                            raise RequestAbortedError(abort_tok.reason or "emergency_stop")
                        # Keep the stream's executed-step history in sync with the actual dispatch.
                        step.update(resolved[0])
                        for outcome in line_outcomes:
                            outcome["step"] = goal_stream_lines - round_start_lines
                        uia_outcomes.extend(line_outcomes)
                        # Include the locator wait, not just time to the first parsed line.
                        fa_ms = round(fa_ms + (time.perf_counter() - locator_start) * 1000, 1)
                    if goal_first_action_ms is None:
                        goal_first_action_ms = float(fa_ms)
                        with self._lock:
                            self._last_first_action_ms = goal_first_action_ms
                            self._stats["first_action_ms"] = goal_first_action_ms
                    with self._lock:
                        self._stats["stream_lines_executed"] = int(self._stats.get("stream_lines_executed", 0)) + 1
                    goal_stream_lines += 1

                    if confirmed and resumed_confirm is not None:
                        act_res_s = self._exec_steps_user_confirmed(
                            [step],
                            explicit_bbox=frame_bbox,
                            explicit_scope=frame_scope,
                        )
                    else:
                        act_res_s = self.desktop_actions.desktop_act(
                            [step],
                            explicit_bbox=frame_bbox,
                            explicit_scope=frame_scope,
                        )

                    if act_res_s.get("ok"):
                        steps_executed.append(step)
                        if step.get("action") == "scroll":
                            s_delta = int(act_res_s.get("delta") or step.get("delta") or -360)
                            with self._lock:
                                self._last_scroll_memory = {
                                    "delta": s_delta,
                                    "direction": "down" if s_delta < 0 else "up",
                                    "ts": time.monotonic(),
                                }
                    evidence.append(
                        {
                            "round": round_idx,
                            "model": self._current_model or model_used,
                            "stream_line": True,
                            "steps": [step],
                            **({"uia_locator": line_outcomes} if line_outcomes else {}),
                            "result": act_res_s,
                        }
                    )

                    if act_res_s.get("paused_by_user") or act_res_s.get("error_code") == "paused_by_user":
                        return {"stop_stream": True, "halt_kind": "paused_by_user", "step": step, "act_res": act_res_s}
                    if _is_aborted() or act_res_s.get("aborted") or act_res_s.get("error_code") == "emergency_stopped":
                        return {"stop_stream": True, "halt_kind": "emergency_stopped", "step": step, "act_res": act_res_s}
                    if act_res_s.get("status") == "disambiguation_required" or act_res_s.get("error_code") == "multiple_windows_matched":
                        return {"stop_stream": True, "halt_kind": "disambiguation_required", "step": step, "act_res": act_res_s}
                    if act_res_s.get("requires_confirmation"):
                        return {"stop_stream": True, "halt_kind": "need_confirm", "step": step, "act_res": act_res_s}
                    if act_res_s.get("stale_target") or act_res_s.get("error_code") == "stale_target":
                        return {"stop_stream": True, "halt_kind": "stale_target", "step": step, "act_res": act_res_s}
                    if not act_res_s.get("ok"):
                        return {"stop_stream": True, "halt_kind": "step_failed", "step": step, "act_res": act_res_s}
                    return {"stop_stream": False, "ok": True, "step": step, "act_res": act_res_s}

                # Only explicit, single named-control clicks on a vetted window. No
                # host for chat, fast paths, generic visual tasks or injected backends.
                if (self._enable_uia_overlap and os.name == "nt" and round_idx == 1
                        and not first_round_plan and not confirmed and frame_scope == "window"
                        and frame_hwnd > 0 and frame_bbox
                        and re.fullmatch(r"(?:请|帮我)?(?:点击|单击|双击|右击|点一下)[\w “”\-]{1,40}"
                                         r"(?:按钮|菜单项|输入框|搜索框|复选框|选项卡)[。！!]?", goal)
                        and not _is_aborted()):
                    prepared_host = _uia_worker.prepare()

                try:
                    plan, used_this_round, fo, round_meta = self._call_vision_with_failover(
                        round_idx=round_idx,
                        next_prompt=_next_prompt,
                        jpeg_bytes=cap["jpeg_bytes"],
                        meta=call_meta,
                        timeout_s=min(remaining, 24.0),
                        abort_token=abort_tok,
                        is_aborted=_is_aborted,
                        on_stream_step=_on_stream_step,
                    )
                except RequestAbortedError:
                    return self._finalize_result(
                        goal=goal,
                        ok=False,
                        status="emergency_stopped",
                        message="已触发急停，中断了视觉推理请求。",
                        rounds=rounds_done,
                        model_used=model_used,
                        steps_executed=steps_executed,
                        evidence=evidence,
                        thoughts=thoughts,
                        failover_events=failover_events,
                        round_ms=last_round_ms,
                        first_action_ms=goal_first_action_ms,
                        stream_lines_executed=goal_stream_lines,
                        primary_error_reason=last_primary_error_reason,
                        extra={"emergency_stopped": True, "aborted": True, "error_code": "emergency_stopped"},
                    )
                except Exception as exc:
                    api_key_redact, _ = self._resolve_api_key()
                    safe_err = _sanitize_vision_error(exc, api_key=api_key_redact)
                    last_primary_error_reason = safe_err
                    return self._finalize_result(
                        goal=goal,
                        ok=False,
                        status="failed",
                        message=f"视觉模型调用失败：{safe_err}",
                        rounds=rounds_done,
                        model_used=model_used,
                        steps_executed=steps_executed,
                        evidence=evidence,
                        thoughts=thoughts,
                        failover_events=failover_events,
                        round_ms=last_round_ms,
                        first_action_ms=goal_first_action_ms,
                        stream_lines_executed=goal_stream_lines,
                        primary_error_reason=safe_err,
                        extra={"error_code": "vision_call_failed"},
                    )

                model_used = used_this_round
                last_round_ms = round_meta.get("round_ms")
                if isinstance(last_round_ms, (int, float)):
                    round_timings_ms.append(float(last_round_ms))
                if round_meta.get("primary_error_reason"):
                    last_primary_error_reason = str(round_meta["primary_error_reason"])
                if fo is not None:
                    failover_events.append(fo)

                plan_status = plan["status"]
                plan_thought = plan["thought"]
                plan_steps = plan["steps"]
                plan_msg = plan["message"]
                streamed_round = bool(plan.get("streamed", False))
                stream_halt = plan.get("stream_halt") if isinstance(plan.get("stream_halt"), dict) else None
                stream_exec_steps = list(plan.get("stream_executed_steps") or [])
                if not streamed_round and plan_steps:
                    plan_steps, uia_outcomes = self._resolve_uia_steps(
                        plan_steps,
                        frame_bbox=frame_bbox,
                        frame_hwnd=frame_hwnd,
                    )
                    if uia_outcomes:
                        evidence.append({"round": round_idx, "uia_locator": uia_outcomes})
                if plan_thought:
                    thoughts.append(f"R{round_idx}: {plan_thought}")
                if plan.get("scope") in ("window", "screen"):
                    eff_scope = plan["scope"]

                # Handle mid-stream halts immediately (stream socket already closed!)
                if stream_halt is not None:
                    hk = str(stream_halt.get("halt_kind") or "")
                    h_act = stream_halt.get("act_res") if isinstance(stream_halt.get("act_res"), dict) else {}
                    h_step = stream_halt.get("step") if isinstance(stream_halt.get("step"), dict) else {}
                    if hk == "paused_by_user":
                        return self._finalize_result(
                            goal=goal,
                            ok=False,
                            status="paused_by_user",
                            message=str(h_act.get("error") or "检测到你正在操作键鼠，已立即停手交还控制权。"),
                            rounds=rounds_done,
                            model_used=model_used,
                            steps_executed=steps_executed,
                            evidence=evidence,
                            thoughts=thoughts,
                            failover_events=failover_events,
                            round_ms=last_round_ms,
                            first_action_ms=goal_first_action_ms,
                            stream_lines_executed=goal_stream_lines,
                            primary_error_reason=last_primary_error_reason,
                            extra={
                                "paused_by_user": True,
                                "aborted": True,
                                "takeover_reason": str(h_act.get("takeover_reason") or "human_takeover"),
                                "error_code": "paused_by_user",
                            },
                        )
                    if hk == "emergency_stopped":
                        return self._finalize_result(
                            goal=goal,
                            ok=False,
                            status="emergency_stopped",
                            message="已触发急停（Esc / Stop），已立即中止流式桌面操控。",
                            rounds=rounds_done,
                            model_used=model_used,
                            steps_executed=steps_executed,
                            evidence=evidence,
                            thoughts=thoughts,
                            failover_events=failover_events,
                            round_ms=last_round_ms,
                            first_action_ms=goal_first_action_ms,
                            stream_lines_executed=goal_stream_lines,
                            primary_error_reason=last_primary_error_reason,
                            extra={"emergency_stopped": True, "aborted": True, "error_code": "emergency_stopped"},
                        )
                    if hk == "disambiguation_required":
                        return self._finalize_result(
                            goal=goal,
                            ok=False,
                            status="disambiguation_required",
                            message=str(h_act.get("error") or "匹配到多个同名窗口，请确认要操作第几个。"),
                            rounds=rounds_done,
                            model_used=model_used,
                            steps_executed=steps_executed,
                            evidence=evidence,
                            thoughts=thoughts,
                            failover_events=failover_events,
                            round_ms=last_round_ms,
                            first_action_ms=goal_first_action_ms,
                            stream_lines_executed=goal_stream_lines,
                            primary_error_reason=last_primary_error_reason,
                            extra={
                                "error_code": "multiple_windows_matched",
                                "query": str(h_act.get("query") or ""),
                                "candidates": list(h_act.get("candidates") or []),
                                "selection_token": str(h_act.get("selection_token") or ""),
                                "expires_in_s": int(h_act.get("expires_in_s") or 30),
                            },
                        )
                    if hk == "need_confirm":
                        dc_tok = str(h_act.get("confirmation_token") or "")
                        summary = str(h_act.get("action_summary") or h_act.get("error") or f"高风险操作：{goal}")
                        if dc_tok:
                            now_m = time.monotonic()
                            with self._lock:
                                self._pending_confirmations[dc_tok] = _PendingGuiConfirmation(
                                    token=dc_tok,
                                    goal=goal,
                                    app_hint=app_hint,
                                    summary=summary,
                                    source="desktop_actions",
                                    pending_steps=[h_step] if h_step else [],
                                    intercepted_step_index=0,
                                    created_at=now_m,
                                    expires_at=now_m + self._confirmation_ttl_s,
                                    frame_bbox=list(frame_bbox) if frame_bbox else None,
                                    frame_scope=frame_scope,
                                )
                        return self._finalize_result(
                            goal=goal,
                            ok=False,
                            status="need_confirm",
                            message=str(h_act.get("error") or f"高风险操作需要口头确认：{summary}"),
                            rounds=rounds_done,
                            model_used=model_used,
                            steps_executed=steps_executed,
                            evidence=evidence,
                            thoughts=thoughts,
                            failover_events=failover_events,
                            requires_confirmation=True,
                            confirmation_token=dc_tok,
                            round_ms=last_round_ms,
                            first_action_ms=goal_first_action_ms,
                            stream_lines_executed=goal_stream_lines,
                            primary_error_reason=last_primary_error_reason,
                            extra={
                                "action_summary": summary,
                                "expires_in_s": int(h_act.get("expires_in_s") or self._confirmation_ttl_s),
                            },
                        )
                    # stale_target or step_failed: record in history and let next round re-capture fresh frame!
                    history.append(
                        {
                            "round": round_idx,
                            "streamed": True,
                            "thought": plan_thought,
                            "steps": stream_exec_steps,
                            "ok": False,
                            "completed_steps": max(0, len(stream_exec_steps) - 1),
                            "stale_target": bool(hk == "stale_target" or h_act.get("stale_target")),
                            "error_code": str(h_act.get("error_code") or hk),
                            "error": str(h_act.get("error") or "")[:160],
                        }
                    )
                    continue

                if _is_aborted():
                    return self._finalize_result(
                        goal=goal,
                        ok=False,
                        status="emergency_stopped",
                        message="已触发急停，操作已中止。",
                        rounds=rounds_done,
                        model_used=model_used,
                        steps_executed=steps_executed,
                        evidence=evidence,
                        thoughts=thoughts,
                        failover_events=failover_events,
                        round_ms=last_round_ms,
                        first_action_ms=goal_first_action_ms,
                        stream_lines_executed=goal_stream_lines,
                        primary_error_reason=last_primary_error_reason,
                        extra={"emergency_stopped": True, "aborted": True, "error_code": "emergency_stopped"},
                    )

                self._emit_event(
                    status="running" if plan_status == "continue" else plan_status,
                    round_idx=round_idx,
                    max_rounds=max_rounds,
                    model=model_used,
                    goal=goal,
                    summary=(
                        f"GUI 引擎 第 {round_idx}/{max_rounds} 轮 · {model_used}"
                        + (f" ({last_round_ms:.0f}ms)" if isinstance(last_round_ms, (int, float)) else "")
                        + (f"：{plan_thought[:56]}" if plan_thought else "")
                    ),
                    detail={
                        "status": plan_status,
                        "streamed": streamed_round,
                        "planned_steps": len(stream_exec_steps) if streamed_round else len(plan_steps),
                        "frame_scope": frame_scope,
                        "frame_bbox": frame_bbox,
                        "round_ms": last_round_ms,
                        "first_action_ms": goal_first_action_ms,
                        "stream_lines_executed": int(self._stats.get("stream_lines_executed", 0)),
                        "uia_locator": uia_outcomes,
                        "primary_error_reason": round_meta.get("primary_error_reason", ""),
                    },
                )

                # 3) Terminal statuses from vision model
                if plan_status == "done":
                    if self.user_habits is not None:
                        already_rec = False
                        for ev_item in evidence:
                            r_obj = ev_item.get("result") if isinstance(ev_item, dict) else None
                            if isinstance(r_obj, dict):
                                if r_obj.get("habit_recorded"):
                                    already_rec = True
                                    break
                                sub_results = r_obj.get("results")
                                if isinstance(sub_results, list) and any(
                                    isinstance(sr, dict) and sr.get("habit_recorded") for sr in sub_results
                                ):
                                    already_rec = True
                                    break
                        if not already_rec:
                            target_app = str(app_hint or "").strip()
                            if not target_app:
                                for st in steps_executed:
                                    if isinstance(st, dict):
                                        if st.get("action") == "open_app" and st.get("app_name"):
                                            target_app = str(st["app_name"]).strip()
                                            break
                                        if st.get("action") == "focus_window" and st.get("query"):
                                            target_app = str(st["query"]).strip()
                                            break
                            if not target_app:
                                target_app = str(frame_meta.get("process_name") or cap.get("window_title") or "").strip()
                            try:
                                self.user_habits.record_success(
                                    app_name=target_app,
                                    goal=goal,
                                    source="gui_agent",
                                )
                            except Exception:
                                pass
                    return self._finalize_result(
                        goal=goal,
                        ok=True,
                        status="done",
                        message=plan_msg or "已完成桌面操作并视觉验证生效。",
                        rounds=rounds_done,
                        model_used=model_used,
                        steps_executed=steps_executed,
                        evidence=evidence,
                        thoughts=thoughts,
                        failover_events=failover_events,
                        round_ms=last_round_ms,
                        first_action_ms=goal_first_action_ms,
                        stream_lines_executed=goal_stream_lines,
                        primary_error_reason=last_primary_error_reason,
                        extra={"round_timings_ms": round_timings_ms},
                    )

                if plan_status == "failed":
                    return self._finalize_result(
                        goal=goal,
                        ok=False,
                        status="failed",
                        message=plan_msg or plan_thought or "视觉引擎判断无法完成该操作。",
                        rounds=rounds_done,
                        model_used=model_used,
                        steps_executed=steps_executed,
                        evidence=evidence,
                        thoughts=thoughts,
                        failover_events=failover_events,
                        round_ms=last_round_ms,
                        first_action_ms=goal_first_action_ms,
                        stream_lines_executed=goal_stream_lines,
                        primary_error_reason=last_primary_error_reason,
                        extra={"round_timings_ms": round_timings_ms},
                    )

                if plan_status == "need_confirm":
                    confirm_summary = plan["confirm_summary"] or plan_msg or f"高风险操作：{goal}"
                    if not self.desktop_actions.confirm_high_risk:
                        # High-risk confirmation switch explicitly turned off -> execute steps if provided
                        if plan_steps:
                            plan_status = "continue"
                        else:
                            return self._finalize_result(
                                goal=goal,
                                ok=False,
                                status="failed",
                                message=confirm_summary,
                                rounds=rounds_done,
                                model_used=model_used,
                                steps_executed=steps_executed,
                                evidence=evidence,
                                thoughts=thoughts,
                                failover_events=failover_events,
                                round_ms=last_round_ms,
                                first_action_ms=goal_first_action_ms,
                                stream_lines_executed=goal_stream_lines,
                            )
                    else:
                        tok = f"ga_{uuid.uuid4().hex[:12]}"
                        now_m = time.monotonic()
                        with self._lock:
                            self._pending_confirmations[tok] = _PendingGuiConfirmation(
                                token=tok,
                                goal=goal,
                                app_hint=app_hint,
                                summary=confirm_summary,
                                source="vision_model",
                                pending_steps=list(plan_steps),
                                intercepted_step_index=0,
                                created_at=now_m,
                                expires_at=now_m + self._confirmation_ttl_s,
                                frame_bbox=list(frame_bbox) if frame_bbox else None,
                                frame_scope=frame_scope,
                            )
                        return self._finalize_result(
                            goal=goal,
                            ok=False,
                            status="need_confirm",
                            message=(
                                f"该操作属于高风险动作（{confirm_summary}），请先向用户口头确认；"
                                "确认后再携带 confirmed=true 与 confirmation_token 调用 operate_desktop。"
                            ),
                            rounds=rounds_done,
                            model_used=model_used,
                            steps_executed=steps_executed,
                            evidence=evidence,
                            thoughts=thoughts,
                            failover_events=failover_events,
                            requires_confirmation=True,
                            confirmation_token=tok,
                            round_ms=last_round_ms,
                            first_action_ms=goal_first_action_ms,
                            stream_lines_executed=goal_stream_lines,
                            extra={
                                "action_summary": confirm_summary,
                                "expires_in_s": int(self._confirmation_ttl_s),
                            },
                        )

                # If steps were already executed live via streaming line commands, record history & advance to next verification round!
                if streamed_round and stream_exec_steps:
                    history.append(
                        {
                            "round": round_idx,
                            "streamed": True,
                            "thought": plan_thought,
                            "steps": stream_exec_steps,
                            "ok": True,
                            "completed_steps": len(stream_exec_steps),
                            "stale_target": False,
                            "error_code": "",
                            "error": "",
                        }
                    )
                    continue

                # 4) JSON fallback: Execute planned steps through unified desktop_actions.desktop_act()
                if not plan_steps:
                    history.append(
                        {
                            "round": round_idx,
                            "thought": plan_thought,
                            "steps": [],
                            "note": "模型本轮未提供执行步骤，请检查目标或直接返回 done/failed。",
                        }
                    )
                    continue

                if goal_first_action_ms is None:
                    t_att = round_meta.get("t_attempt")
                    if isinstance(t_att, (int, float)):
                        goal_first_action_ms = round((time.perf_counter() - float(t_att)) * 1000.0, 1)
                        with self._lock:
                            self._last_first_action_ms = goal_first_action_ms
                            self._stats["first_action_ms"] = goal_first_action_ms

                if confirmed and resumed_confirm is not None:
                    act_res = self._exec_steps_user_confirmed(
                        plan_steps,
                        explicit_bbox=frame_bbox,
                        explicit_scope=frame_scope,
                    )
                else:
                    act_res = self.desktop_actions.desktop_act(
                        plan_steps,
                        explicit_bbox=frame_bbox,
                        explicit_scope=frame_scope,
                    )

                completed_cnt = int(act_res.get("completed_steps") or 0)
                if act_res.get("ok"):
                    steps_executed.extend(plan_steps)
                elif completed_cnt > 0:
                    steps_executed.extend(plan_steps[:completed_cnt])

                evidence.append(
                    {
                        "round": round_idx,
                        "model": model_used,
                        "thought": plan_thought,
                        "steps": plan_steps,
                        "result": act_res,
                    }
                )

                # Check human takeover immediately
                if act_res.get("paused_by_user") or act_res.get("error_code") == "paused_by_user":
                    return self._finalize_result(
                        goal=goal,
                        ok=False,
                        status="paused_by_user",
                        message=str(act_res.get("error") or "检测到你正在操作键鼠，已立即停手交还控制权。"),
                        rounds=rounds_done,
                        model_used=model_used,
                        steps_executed=steps_executed,
                        evidence=evidence,
                        thoughts=thoughts,
                        failover_events=failover_events,
                        extra={
                            "paused_by_user": True,
                            "aborted": True,
                            "takeover_reason": str(act_res.get("takeover_reason") or "human_takeover"),
                            "error_code": "paused_by_user",
                        },
                    )

                # Check emergency stop immediately
                if _is_aborted() or act_res.get("aborted") or act_res.get("error_code") == "emergency_stopped":
                    return self._finalize_result(
                        goal=goal,
                        ok=False,
                        status="emergency_stopped",
                        message="已触发急停（Esc / Stop），已立即中止后续桌面操控。",
                        rounds=rounds_done,
                        model_used=model_used,
                        steps_executed=steps_executed,
                        evidence=evidence,
                        thoughts=thoughts,
                        failover_events=failover_events,
                        extra={"emergency_stopped": True, "aborted": True, "error_code": "emergency_stopped"},
                    )

                # Check multi-window disambiguation immediately (never blindly retry!)
                if act_res.get("status") == "disambiguation_required" or act_res.get("error_code") == "multiple_windows_matched":
                    return self._finalize_result(
                        goal=goal,
                        ok=False,
                        status="disambiguation_required",
                        message=str(act_res.get("error") or "匹配到多个同名窗口，请确认要操作第几个。"),
                        rounds=rounds_done,
                        model_used=model_used,
                        steps_executed=steps_executed,
                        evidence=evidence,
                        thoughts=thoughts,
                        failover_events=failover_events,
                        round_ms=last_round_ms,
                        primary_error_reason=last_primary_error_reason,
                        extra={
                            "error_code": "multiple_windows_matched",
                            "query": str(act_res.get("query") or ""),
                            "candidates": list(act_res.get("candidates") or []),
                            "selection_token": str(act_res.get("selection_token") or ""),
                            "expires_in_s": int(act_res.get("expires_in_s") or 30),
                        },
                    )

                # Check high-risk confirmation interception from desktop_actions
                if act_res.get("requires_confirmation"):
                    dc_tok = str(act_res.get("confirmation_token") or "")
                    stopped_idx = int(act_res.get("stopped_at_step") or 0)
                    rem_steps = list(plan_steps[stopped_idx:]) if 0 <= stopped_idx < len(plan_steps) else list(plan_steps)
                    summary = str(act_res.get("action_summary") or act_res.get("error") or f"高风险操作：{goal}")
                    if dc_tok:
                        now_m = time.monotonic()
                        with self._lock:
                            self._pending_confirmations[dc_tok] = _PendingGuiConfirmation(
                                token=dc_tok,
                                goal=goal,
                                app_hint=app_hint,
                                summary=summary,
                                source="desktop_actions",
                                pending_steps=rem_steps,
                                intercepted_step_index=stopped_idx,
                                created_at=now_m,
                                expires_at=now_m + self._confirmation_ttl_s,
                                frame_bbox=list(frame_bbox) if frame_bbox else None,
                                frame_scope=frame_scope,
                            )
                    return self._finalize_result(
                        goal=goal,
                        ok=False,
                        status="need_confirm",
                        message=str(act_res.get("error") or f"高风险操作需要口头确认：{summary}"),
                        rounds=rounds_done,
                        model_used=model_used,
                        steps_executed=steps_executed,
                        evidence=evidence,
                        thoughts=thoughts,
                        failover_events=failover_events,
                        requires_confirmation=True,
                        confirmation_token=dc_tok,
                        extra={
                            "action_summary": summary,
                            "expires_in_s": int(act_res.get("expires_in_s") or self._confirmation_ttl_s),
                        },
                    )

                history.append(
                    {
                        "round": round_idx,
                        "thought": plan_thought,
                        "steps": plan_steps,
                        "ok": bool(act_res.get("ok")),
                        "completed_steps": completed_cnt,
                        "stale_target": bool(act_res.get("stale_target", False)),
                        "error_code": str(act_res.get("error_code") or ""),
                        "error": str(act_res.get("error") or "")[:160],
                    }
                )

            return self._finalize_result(
                goal=goal,
                ok=False,
                status="failed",
                message=f"已执行 {max_rounds} 轮视觉尝试仍未确认目标达成，请检查当前界面状态。",
                rounds=rounds_done,
                model_used=model_used,
                steps_executed=steps_executed,
                evidence=evidence,
                thoughts=thoughts,
                failover_events=failover_events,
                round_ms=last_round_ms,
                primary_error_reason=last_primary_error_reason,
                extra={"error_code": "max_rounds_exceeded", "round_timings_ms": round_timings_ms},
            )
        finally:
            with self._lock:
                try:
                    self._active_aborts.remove(abort_tok)
                except ValueError:
                    pass
            if prepared_host is not None:
                _uia_worker.close_if_unused(prepared_host)
            if self.screen_overlay is not None:
                hide_fn = getattr(self.screen_overlay, "hide_cursor", None)
                if callable(hide_fn):
                    try:
                        hide_fn(reason="gui_agent_goal_finished")
                    except Exception:
                        pass
            self._set_active_state(False)

    def _exec_steps_user_confirmed(
        self,
        steps: List[Dict[str, Any]],
        *,
        explicit_bbox: Optional[Any] = None,
        explicit_scope: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Execute steps explicitly confirmed by user via GUI Agent's 30s token."""
        prev_confirm = self.desktop_actions.confirm_high_risk
        try:
            with self.desktop_actions._state_lock:
                self.desktop_actions.confirm_high_risk = False
            return self.desktop_actions.desktop_act(
                steps,
                explicit_bbox=explicit_bbox,
                explicit_scope=explicit_scope,
            )
        finally:
            with self.desktop_actions._state_lock:
                self.desktop_actions.confirm_high_risk = prev_confirm

    def _finalize_result(
        self,
        *,
        goal: str,
        ok: bool,
        status: str,
        message: str,
        rounds: int,
        model_used: str,
        steps_executed: List[Dict[str, Any]],
        evidence: List[Dict[str, Any]],
        thoughts: List[str],
        failover_events: List[Dict[str, Any]],
        requires_confirmation: bool = False,
        confirmation_token: str = "",
        round_ms: Optional[float] = None,
        first_action_ms: Optional[float] = None,
        stream_lines_executed: int = 0,
        primary_error_reason: str = "",
        extra: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        safe_primary_err = _sanitize_vision_error(primary_error_reason)
        with self._lock:
            self._last_goal = goal[:120]
            self._last_status = status
            self._last_rounds = int(rounds)
            self._last_model_used = str(model_used or "")
            self._last_message = str(message or "")[:200]
            self._last_round_ms = float(round_ms) if isinstance(round_ms, (int, float)) else None
            if isinstance(first_action_ms, (int, float)):
                self._last_first_action_ms = float(first_action_ms)
                self._stats["first_action_ms"] = float(first_action_ms)
            self._last_primary_error_reason = safe_primary_err
            if status == "done":
                self._stats["succeeded"] += 1
            elif status == "need_confirm":
                self._stats["need_confirm"] += 1
            elif status == "disambiguation_required":
                self._stats["disambiguation_required"] += 1
            elif status == "paused_by_user":
                self._stats["paused_by_user"] += 1
            elif status == "emergency_stopped":
                self._stats["emergency_stopped"] += 1
            else:
                self._stats["failed"] += 1
            total_stream_lines = int(self._stats.get("stream_lines_executed", 0))

        ev_status = {
            "done": "executed",
            "need_confirm": "pending_confirmation",
            "disambiguation_required": "disambiguation_required",
            "paused_by_user": "emergency_stopped",
            "emergency_stopped": "emergency_stopped",
            "blocked": "blocked",
            "failed": "error",
        }.get(status, status)

        self._emit_event(
            status=ev_status,
            round_idx=rounds,
            max_rounds=self.config.max_rounds,
            model=model_used,
            goal=goal,
            summary=(
                f"GUI 引擎（第 {rounds}/{self.config.max_rounds} 轮 · {model_used or 'local'}）：{message[:90]}"
            ),
            detail={
                "status": status,
                "rounds": rounds,
                "model_used": model_used,
                "steps_count": len(steps_executed),
                "failover_used": bool(failover_events),
                "requires_confirmation": requires_confirmation,
                "round_ms": self._last_round_ms,
                "first_action_ms": first_action_ms if isinstance(first_action_ms, (int, float)) else self._last_first_action_ms,
                "stream_lines_executed": total_stream_lines,
                "goal_stream_lines_executed": int(stream_lines_executed),
                "primary_error_reason": safe_primary_err,
            },
        )

        out: Dict[str, Any] = {
            "ok": bool(ok),
            "status": status,
            "message": message,
            "rounds": int(rounds),
            "model_used": str(model_used or ""),
            "steps_executed": steps_executed,
            "evidence": evidence,
            "requires_confirmation": bool(requires_confirmation),
            "confirmation_token": str(confirmation_token or ""),
            "failover_used": bool(failover_events),
            "failover_events": failover_events,
            "round_ms": self._last_round_ms,
            "first_action_ms": first_action_ms if isinstance(first_action_ms, (int, float)) else self._last_first_action_ms,
            "stream_lines_executed": int(stream_lines_executed),
            "primary_error_reason": safe_primary_err,
            "thoughts": thoughts,
        }
        if extra:
            out.update(extra)
        return out

    def handle_tool_call(self, name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        if name != OPERATE_DESKTOP_TOOL_NAME:
            return {"ok": False, "error_code": "unknown_gui_tool", "error": f"未知 GUI 工具：{name}"}
        params = args if isinstance(args, dict) else {}
        return self.run_goal(
            str(params.get("goal") or ""),
            app_hint=str(params.get("app_hint") or ""),
            confirmed=bool(params.get("confirmed", False)),
            confirmation_token=str(params.get("confirmation_token") or ""),
            scope=str(params.get("scope") or "").strip() or None,
            selection_token=str(params.get("selection_token") or ""),
            window_index=params.get("window_index"),
            hwnd=params.get("hwnd"),
        )
