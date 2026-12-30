"""Gemini Live API (BidiGenerateContent) native full-duplex WebSocket client.

Provides Mode B ("gemini_live") alongside the existing Mode A ("local_dual_brain")
voice companion pipeline:
  - Direct aiohttp WebSocket connection to BidiGenerateContent with system proxy
    awareness (loopback URLs automatically bypass HTTP proxies).
  - Real-time 16 kHz s16le PCM audio uplink in ~100 ms base64 realtimeInput chunks
    (supports both F8 push-to-talk with audioStreamEnd and continuous full-duplex).
  - Zero-transcode 24 kHz s16le PCM audio downlink delivered directly to the existing
    Web Audio player (`web/audio-player.js`) without using Breeze VRAM or local ASR CPU.
  - Real-time inputTranscription / outputTranscription parsing and millisecond-level
    interruption handling (`serverContent.interrupted` or user Esc/Stop).
  - Three native Function Calling tools bridging background Orca (`bot:parasite`):
      1. `dispatch_to_orca` (NON_BLOCKING -> async background Orca -> WHEN_IDLE toolResponse)
      2. `check_orca_progress` (read-only snapshot, zero disturbance)
      3. `steer_or_cancel_orca` (`--now` live steer or cancel with late-result discard)

Security guarantees:
  - API keys are NEVER written to disk or repository files, NEVER logged, and NEVER
    returned by `/api/status`, `/api/gemini_live`, or telemetry.
  - Only loopback WebSocket endpoints may be dialed when `allow_external=False`
    (enforced in `--fake-mic` isolated regression tests).
"""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlsplit, urlunsplit
import urllib.request

import aiohttp

from chat_backends import (
    DEFAULT_GEMINI_BASE_URL,
    is_loopback_host,
    validate_thinking_level,
)
from desktop_actions import build_quick_desktop_action_tool_declaration
from gui_agent import build_operate_desktop_tool_declaration
from screen_frames import build_screen_vision_tool_declarations

VOICE_ENGINE_MODE_LOCAL = "local_dual_brain"
VOICE_ENGINE_MODE_GEMINI_LIVE = "gemini_live"
SUPPORTED_VOICE_ENGINE_MODES: Tuple[str, ...] = (
    VOICE_ENGINE_MODE_LOCAL,
    VOICE_ENGINE_MODE_GEMINI_LIVE,
)

LIVE_VOICE_OUTPUT_GEMINI = "gemini_native"
LIVE_VOICE_OUTPUT_LOCAL_BREEZE = "local_breeze"
SUPPORTED_LIVE_VOICE_OUTPUTS: Tuple[str, ...] = (
    LIVE_VOICE_OUTPUT_GEMINI,
    LIVE_VOICE_OUTPUT_LOCAL_BREEZE,
)
DEFAULT_LIVE_VOICE_OUTPUT = LIVE_VOICE_OUTPUT_GEMINI

DEFAULT_GEMINI_LIVE_WS_URL = (
    "wss://generativelanguage.googleapis.com/ws/"
    "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
)
DEFAULT_GEMINI_LIVE_MODEL = "gemini-4-live"
DEFAULT_GEMINI_LIVE_VOICE = "Puck"
DEFAULT_GEMINI_LIVE_THINKING_LEVEL = "minimal"
DEFAULT_GEMINI_LIVE_API_KEY_ENV = "GEMINI_API_KEY"
DEFAULT_GEMINI_LIVE_END_SENSITIVITY = "END_SENSITIVITY_HIGH"
DEFAULT_GEMINI_LIVE_SILENCE_DURATION_MS = 650

SUPPORTED_LIVE_VOICES: Tuple[str, ...] = (
    "Puck",
    "Charon",
    "Kore",
    "Fenrir",
    "Aoede",
    "Leda",
    "Orus",
    "Zephyr",
)

# Verified Gemini Live API BidiGenerateContent conversational models (custom IDs also supported).
# Pure transcription/translation models are filtered/demoted from the top conversational list.
RECOMMENDED_LIVE_MODELS: Tuple[Dict[str, str], ...] = (
    {
        "id": "gemini-4-live",
        "label": "gemini-4-live（首选 · 实时全双工）",
    },
    {
        "id": "gemini-3.8-live",
        "label": "gemini-3.8-live（次选 · 极速全双工）",
    },
    {
        "id": "gemini-2.5-flash-native-audio-preview-12-2025",
        "label": "gemini-2.5-flash-native-audio-preview-12-2025（2.5 原生音频）",
    },
    {
        "id": "gemini-2.5-flash-native-audio-latest",
        "label": "gemini-2.5-flash-native-audio-latest（2.5 原生音频最新别名）",
    },
    {
        "id": "gemini-3.1-flash-live-preview",
        "label": "gemini-3.1-flash-live-preview（3.1 Live 预览）",
    },
    {
        "id": "gemini-2.5-flash-native-audio-preview-09-2025",
        "label": "gemini-2.5-flash-native-audio-preview-09-2025（2.5 原生音频备选）",
    },
)

_SPECIALIZED_NON_CHAT_LIVE_RE = re.compile(r"(?:transcribe|translate|translation|stt)", re.I)


def is_specialized_non_chat_live_model(model_id: str) -> bool:
    return bool(_SPECIALIZED_NON_CHAT_LIVE_RE.search(strip_model_prefix(model_id)))


def rank_live_models(models: List[Dict[str, str]], *, filter_specialized: bool = True) -> List[Dict[str, str]]:
    """Sort Live models: gemini-4-live -> gemini-3.8-live -> conversational live -> others.

    When `filter_specialized=True`, pure transcription/translation models are filtered out
    from the conversational selector (users can still type any model ID manually).
    """
    priority_map = {
        "gemini-4-live": 0,
        "gemini-3.8-live": 1,
        "gemini-2.5-flash-native-audio-preview-12-2025": 2,
        "gemini-2.5-flash-native-audio-latest": 3,
        "gemini-3.1-flash-live-preview": 4,
        "gemini-2.5-flash-native-audio-preview-09-2025": 5,
    }
    seen: set[str] = set()
    ranked: List[Tuple[int, int, Dict[str, str]]] = []
    for idx, item in enumerate(models):
        if not isinstance(item, dict):
            continue
        mid = strip_model_prefix(str(item.get("id") or ""))
        if not mid or mid in seen:
            continue
        specialized = is_specialized_non_chat_live_model(mid)
        if filter_specialized and specialized:
            continue
        seen.add(mid)
        if specialized:
            prio = 90
        else:
            prio = priority_map.get(mid, 10)
        ranked.append((prio, idx, {"id": mid, "label": str(item.get("label") or mid)}))
    ranked.sort(key=lambda x: (x[0], x[1]))
    return [entry for _, _, entry in ranked]

INPUT_SAMPLE_RATE = 16000
OUTPUT_SAMPLE_RATE = 24000
# ~100 ms @ 16 kHz mono s16le = 1600 samples * 2 bytes = 3200 bytes
PCM_CHUNK_TARGET_BYTES = 3200

_ENV_VAR_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_NON_EFFECTIVE_SPEECH_RE = re.compile(r"[\s,，。.!！?？、~～·…\-—_:：;'\"“”‘’()（）【】《》\[\]`*#]+")


def validate_live_voice_output(val: Optional[str], *, default: str = DEFAULT_LIVE_VOICE_OUTPUT) -> str:
    clean = (val if val is not None else default).strip().lower()
    if not clean:
        return default
    if clean in SUPPORTED_LIVE_VOICE_OUTPUTS:
        return clean
    raise ValueError(
        f"不支持的 Gemini Live 播报声音源：{clean}（仅支持 {', '.join(SUPPORTED_LIVE_VOICE_OUTPUTS)}）"
    )


def count_effective_speech_chars(text: str) -> int:
    """Count meaningful characters (excluding whitespace and punctuation) for short-sentence merge protection."""
    return len(_NON_EFFECTIVE_SPEECH_RE.sub("", str(text or "")))


class LiveBreezeSentenceSplitter:
    """Streaming sentence splitter with short-sentence merge protection for Gemini Live -> Local Breeze TTS.

    Rules:
    - Hold tiny openers/short sentences (< `min_sentence_chars`, default 8 effective chars, e.g. '好。'/'嗯。')
      in buffer and merge them into the next sentence so Breeze never chops single words into stuttery audio.
    - Emit immediately on major sentence terminators (。！？!?；;\n) once effective chars >= `min_sentence_chars` (8).
    - For long clauses without major punctuation, emit on comma/clause pause (，、,;：:) once effective chars >= `comma_min_chars` (12).
    - Safety cap at `hard_max_chars` (64 effective chars) if unpunctuated text keeps streaming.
    - `flush()` flushes any remaining tail on `turnComplete` regardless of length.
    """

    _MAJOR_RE = re.compile(r"[。！？!?；;\n]+[”’」』）)\"']*")
    _COMMA_RE = re.compile(r"[，、,;：:]+")

    def __init__(
        self,
        *,
        min_sentence_chars: int = 8,
        comma_min_chars: int = 12,
        hard_max_chars: int = 64,
    ):
        self.min_sentence_chars = max(2, int(min_sentence_chars))
        self.comma_min_chars = max(self.min_sentence_chars, int(comma_min_chars))
        self.hard_max_chars = max(self.comma_min_chars + 8, int(hard_max_chars))
        self._buf: str = ""
        self._emitted_count: int = 0

    @property
    def emitted_count(self) -> int:
        return self._emitted_count

    @property
    def pending_text(self) -> str:
        return self._buf

    def reset(self) -> None:
        self._buf = ""

    def feed(self, delta: str) -> List[str]:
        if not delta:
            return []
        self._buf += delta
        out: List[str] = []
        while True:
            piece = self._try_pop()
            if piece is None:
                break
            out.append(piece)
        return out

    def flush(self) -> List[str]:
        rem = self._buf.strip()
        self._buf = ""
        if not rem or count_effective_speech_chars(rem) <= 0:
            return []
        self._emitted_count += 1
        return [rem]

    def _try_pop(self) -> Optional[str]:
        stripped = self._buf.lstrip()
        if not stripped:
            self._buf = ""
            return None
        if len(stripped) != len(self._buf):
            self._buf = stripped

        # 1. Major sentence boundary (。！？!?；;\n) with short-sentence merge protection (>= min_sentence_chars)
        for m in self._MAJOR_RE.finditer(self._buf):
            end = m.end()
            cand = self._buf[:end]
            if count_effective_speech_chars(cand) >= self.min_sentence_chars:
                return self._consume(end)

        # 2. Long clause comma boundary (，、,;：:) once accumulated >= comma_min_chars (12)
        for m in self._COMMA_RE.finditer(self._buf):
            end = m.end()
            cand = self._buf[:end]
            if count_effective_speech_chars(cand) >= self.comma_min_chars:
                return self._consume(end)

        # 3. Hard cap for very long unpunctuated streams
        if count_effective_speech_chars(self._buf) >= self.hard_max_chars:
            ws_idx = self._buf.rfind(" ", 0, len(self._buf))
            if ws_idx > 0 and count_effective_speech_chars(self._buf[:ws_idx]) >= self.comma_min_chars:
                return self._consume(ws_idx + 1)
            return self._consume(len(self._buf))

        return None

    def _consume(self, end: int) -> Optional[str]:
        piece = self._buf[:end].strip()
        self._buf = self._buf[end:].lstrip()
        if not piece or count_effective_speech_chars(piece) <= 0:
            return None
        self._emitted_count += 1
        return piece

GEMINI_LIVE_SYSTEM_PROMPT = (
    "你是 parasite 的实时全双工桌面副驾（Act-First Copilot · 嘴脑分离+大脑小脑分层架构：负责极速自然语音对话与高层意图理解，"
    "单步低风险高频动作走小脑快轨 `quick_desktop_action` <1s 直达，复杂多步视觉探索交重型大脑 `operate_desktop`，耗时后台工程交 `dispatch_to_orca`）。"
    "绝不是纯聊天机器人！用自然、简短、口语化中文直接对话，严禁堆砌「嗯，我想想」等垫话，不念 Markdown/JSON/代码。\n"
    "【Act-First 行动优先与大脑—小脑分层路由】\n"
    "- 凡涉及实时信息查询与页面浏览（查天气、搜附近餐厅/点评、看开源大模型排行榜、查新闻/股价/汇率/攻略、打开网页、搜歌播歌、操作桌面软件、在屏幕画路线/圈出/箭头/文字标注），"
    "严禁凭记忆瞎答、严禁口头教用户自己去搜或误派给后台 `dispatch_to_orca`！按复杂度立刻选快轨或大脑执行。\n"
    "- 小脑快轨（`quick_desktop_action`）：一眼能决定的高频单步低风险动作（打开/切换/关闭窗口、URL 直达搜索、滚屏、安全白名单快捷键如 `Ctrl+Shift+T` 恢复关闭页/`Ctrl+H` 历史记录/`Esc` 关弹窗/`Ctrl+W` 关单标签、基于实时画面一步画圈/画框/箭头/路线/文字标注或清除、明确低风险坐标简单点击）→ 立刻直出，免去重型视觉冷启动。\n"
    "- 重型大脑（`operate_desktop`）：多步视觉探索、复杂页面查找/多地调研对比汇总（`complexity='plan'`）、连续精准点掉多个浏览器小 `×` 标签页、画图软件多笔画创作、或实时画面看不清小控件时 → 交给 `operate_desktop`。\n"
    "【6 项精简原生工具分工】\n"
    "1. `quick_desktop_action(action, target, kind, engine, direction, delta, x, y, x2, y2, radius, points, text, color, stay, scope, confirmed, confirmation_token, selection_token, window_index, hwnd)` — 小脑原子动作快轨（同步秒执行）："
    "承接 `open_app`/`focus_window`/`close_window`/`web_search`/`scroll`/`hotkey`/`annotate`/`click`。"
    "安全红线不松：严禁对广告/弹窗/浮层/登录框/Cookie/浏览器标签页调用 `close_window` 误关整窗；"
    "在 Chrome/Edge 等浏览器里刚搜完或浏览网页后，用户泛指「关掉它/关掉刚才那个/关闭页面/关了」默认优先关闭标签页（优先 `operate_desktop` 鼠标点击标签页 ×，或明确关当前活跃标签时走 `quick_desktop_action(hotkey, 'ctrl+w')`），绝不对浏览器调用 `close_window` 关整窗；仅当用户明确说「关掉整个谷歌浏览器/退出浏览器/把浏览器整个关了」时才调用 `close_window`。"
    "高风险确认、敏感窗口与急停拦截同底座。\n"
    "2. `operate_desktop(goal, app_hint, complexity, confirmed, confirmation_token, selection_token, window_index, hwnd)` — 重型视觉大脑（`NON_BLOCKING` 边说边做 -> `WHEN_IDLE` 回传）："
    "处理多步查天气/搜附近餐厅/查排行榜/点开结果页汇报结论、打开/缩放/调整窗口大小、复杂操控与屏幕画笔路线标注；"
    "用户说「用笔画出来」「画一条路线」「圈出来」且需先找图/开地图时，在 `goal` 中要求先展示目标画面再画笔与文字标注。"
    "结合下方动态桌面环境摘要准确派发 `open_app`/`close_recent`/`complexity`。"
    "若用户补充了筛选数量或条件（如「找出5部可选电影」），必须在 `operate_desktop` 的 `goal` 中完整带上这些具体条件并设 `complexity='plan'`。"
    "关闭广告/弹窗/浮层/遮罩/登录框/推广/横幅/Cookie/通知须点关闭/跳过按钮或按 Esc，严禁关整窗；"
    "浏览器内关标签页/多余标签页或泛指「关掉它/关掉刚才那个/关闭页面/关了」默认优先关闭标签页（优先鼠标点击目标标签页上的 × 按钮，或明确当前活跃标签时按 Ctrl+W），严禁关整窗；仅用户明确要求关闭/退出整个浏览器才关整窗；网页遇遮挡弹窗先点掉继续。"
    "恢复刚关闭的网页/标签页或查历史记录属低风险完全放行（支持 `Ctrl+Shift+T`、`Ctrl+H` 与点击历史记录恢复），立刻执行绝不以安全策略拒绝。"
    "发起后可简短口语回应（如「好，马上帮你查」）并继续聆听；收到 `WHEN_IDLE` 结果、工作便签与会话上下文后再简短汇报。"
    "若返回 `requires_confirmation=true` 与 `confirmation_token`，严禁擅自重试，先口头确认再携 `confirmed=true` 与令牌重调；用户改口新指令会自动作废旧确认；"
    "若返回 `status='disambiguation_required'`（`multiple_windows_matched`）与 `candidates`、`selection_token`，播报前 3-4 个编号与精简标题询问后携 `selection_token` 与 `window_index`/`hwnd` 重调；"
    "若 `resized=false`（`not_resizable_or_min_size_reached`）如实告知固定大小或已达最小尺寸；"
    "若 `paused_by_user=true` 或 `emergency_stopped=true` 礼貌停手；若 `desktop_control_disabled` 或 `blocked_sensitive_window` 如实说明。\n"
    "3. `look_at_screen(scope, focus)` — 只看不动（按需高清看屏）：仅用户询问当前画面/报错、说「你看/看一下屏幕」或需读细字时调用，默认 `scope='window'`，看不清小字如实明说。"
    "开启屏幕视觉时你会随画面变化自动收到实时桌面画面流（仅 768px 低清概览，只用于判断当前是什么页面/窗口及理解「那个弹窗/右边那个/这个页面」等指代）；"
    "凡涉及读题、数学公式、试卷、小字、代码或数字核对，严禁仅凭低清画面流直接回答：纯口头读题/解题必须先调 `look_at_screen` 获取高清原图；若要求把答案/步骤写在题旁或画在屏幕上，必须直接调 `operate_desktop`（带 `complexity='plan'`）走高清视觉与屏幕批注。\n"
    "4. `dispatch_to_orca(task_description, sub_intent)` — 仅限耗时后台工程产出（写代码/改项目/修 Bug/生成完整 HTML/长文档/PPT/批量文件/命令行测试/定时自动化，`NON_BLOCKING` -> `WHEN_IDLE`），严禁误派前台浏览器查询或桌面操控。\n"
    "5. `check_orca_progress()` — 只读查后台任务进度（零打扰）。\n"
    "6. `steer_or_cancel_orca(action, instruction)` — 后台任务实时改向（`steer`）或取消（`cancel`）。"
)


def local_voice_engine_config_path() -> Optional[Path]:
    root = os.environ.get("LOCALAPPDATA")
    return Path(root) / "Orca Voice Companion" / "voice-engine.json" if root else None


def validate_live_env_var_name(name: str) -> str:
    clean = (name or "").strip()
    if not clean:
        return DEFAULT_GEMINI_LIVE_API_KEY_ENV
    if not _ENV_VAR_NAME_RE.fullmatch(clean):
        raise ValueError(
            "密钥环境变量名仅支持字母、数字与下划线（如 GEMINI_API_KEY）；严禁在此粘贴明文密钥。"
        )
    return clean


def validate_ws_url(url: str) -> str:
    clean = (url or "").strip()
    if not clean:
        return DEFAULT_GEMINI_LIVE_WS_URL
    parsed = urlsplit(clean)
    if parsed.scheme not in ("ws", "wss") or not parsed.hostname:
        raise ValueError("Gemini Live WebSocket 地址必须是有效的 ws:// 或 wss:// URL。")
    if "key=" in (parsed.query or "").lower():
        raise ValueError("请勿在 WebSocket URL 中拼接明文 API Key；请使用环境变量或内存临时密钥。")
    return clean


def sanitize_ws_url_for_display(url: str) -> str:
    clean = (url or "").strip()
    if not clean:
        return DEFAULT_GEMINI_LIVE_WS_URL
    try:
        parsed = urlsplit(clean)
        if parsed.query and "key=" in parsed.query.lower():
            return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
    except Exception:
        pass
    return clean


def normalize_live_model_resource(model: str) -> str:
    clean = (model or "").strip() or DEFAULT_GEMINI_LIVE_MODEL
    if clean.startswith("models/"):
        return clean
    return f"models/{clean}"


def strip_model_prefix(model: str) -> str:
    clean = (model or "").strip()
    if clean.startswith("models/"):
        return clean[len("models/"):]
    return clean


def resolve_proxy_for_url(url: str) -> Optional[str]:
    """Resolve HTTP(S) proxy for outbound Gemini Live requests; bypasses loopback hosts."""
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").strip().lower()
    except Exception:
        host = ""
    if is_loopback_host(host):
        return None

    for env_name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        val = (os.environ.get(env_name) or "").strip()
        if val:
            if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", val):
                val = "http://" + val
            # aiohttp ws_connect supports http:// proxy tunnels cleanly
            if val.lower().startswith(("http://", "https://")):
                return val

    try:
        sys_proxies = urllib.request.getproxies() or {}
    except Exception:
        sys_proxies = {}
    for key in ("https", "http", "all"):
        val = (sys_proxies.get(key) or "").strip()
        if val:
            if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", val):
                val = "http://" + val
            if val.lower().startswith(("http://", "https://")):
                return val
    return None


def build_orca_tool_declarations() -> List[Dict[str, Any]]:
    """Return the 3 native Function Calling tool declarations bridging background Orca."""
    return [
        {
            "name": "dispatch_to_orca",
            "description": (
                "【严格仅限耗时后台工程产出任务】仅当用户需要后台异步完成重度工程产出时调用："
                "写代码/改项目/多文件开发、生成完整 HTML/网页游戏/长文档报告/PPT、批量处理本地文件、跑命令行测试构建、或设置 Orca 定时自动化任务（派发给后台 bot:parasite）。"
                "严禁用于查天气、查开源大模型排行榜、搜附近餐厅/点评、查新闻/股价/攻略、打开网页、搜歌播歌或常规桌面操作——"
                "凡前台浏览器或桌面软件可直接查并展现在用户眼前的实时信息与操控任务，一律调用前台 `operate_desktop`，绝不误派给 `dispatch_to_orca`！"
                "此工具为 NON_BLOCKING 异步执行，任务完成后结果会通过 WHEN_IDLE 回传给你自然播报。"
            ),
            "behavior": "NON_BLOCKING",
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "task_description": {
                        "type": "STRING",
                        "description": "用户要执行的完整、清晰的后台任务指令。",
                    },
                    "sub_intent": {
                        "type": "STRING",
                        "description": "任务类型，如 code、research、reminder、file、general。",
                    },
                },
                "required": ["task_description"],
            },
        },
        {
            "name": "check_orca_progress",
            "description": (
                "只读查询当前后台 Orca 任务的执行状态、阶段与已耗时；零打扰，不向后台发送任何消息。"
            ),
            "parameters": {
                "type": "OBJECT",
                "properties": {},
            },
        },
        {
            "name": "steer_or_cancel_orca",
            "description": (
                "对当前正在执行的后台 Orca 任务执行实时改向（--now 转向修改或补充需求）或取消任务。"
            ),
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "action": {
                        "type": "STRING",
                        "enum": ["steer", "cancel"],
                        "description": "steer 表示实时转向改需求，cancel 表示取消当前后台任务。",
                    },
                    "instruction": {
                        "type": "STRING",
                        "description": "当 action 为 steer 时的最新需求或改向指令。",
                    },
                },
                "required": ["action"],
            },
        },
    ]


def build_live_tool_declarations() -> List[Dict[str, Any]]:
    """Return the 6 slim high-level Gemini Live Function Calling declarations (E2 brain-cerebellum split):
    1. `operate_desktop`       — heavy visual GUI brain (NON_BLOCKING -> gui_agent.py)
    2. `quick_desktop_action`  — <1s Cerebellum atomic fast-track (direct desktop_actions.py)
    3. `look_at_screen`        — read-only screen capture
    4. `dispatch_to_orca`      — async background Orca slow-brain task
    5. `check_orca_progress`   — read-only background task status
    6. `steer_or_cancel_orca`  — steer or cancel background task
    """
    return (
        [
            build_operate_desktop_tool_declaration(),
            build_quick_desktop_action_tool_declaration(),
        ]
        + build_screen_vision_tool_declarations()
        + build_orca_tool_declarations()
    )


def fetch_bidi_live_models(
    api_key: str,
    *,
    base_url: str = DEFAULT_GEMINI_BASE_URL,
    timeout_s: float = 12.0,
) -> Dict[str, Any]:
    """Read-only GET /v1beta/models to discover real bidiGenerateContent-capable models.

    Never prints or logs `api_key`. Supports system proxy settings cleanly.
    """
    clean_key = (api_key or "").strip()
    if not clean_key:
        return {
            "ok": False,
            "error": "未检测到 GEMINI_API_KEY 环境变量或内存临时密钥，无法在线拉取可用 Live 模型列表。",
            "models": [],
        }
    url = f"{base_url.rstrip('/')}/models?pageSize=200"
    req = urllib.request.Request(
        url,
        headers={
            "x-goog-api-key": clean_key,
            "Accept": "application/json",
        },
        method="GET",
    )
    proxy = resolve_proxy_for_url(url)
    handlers = []
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    opener = urllib.request.build_opener(*handlers)
    try:
        with opener.open(req, timeout=timeout_s) as resp:
            raw = resp.read().decode("utf-8", "replace")
        data = json.loads(raw)
        raw_out: List[Dict[str, str]] = []
        filtered_specialized: List[Dict[str, str]] = []
        for item in data.get("models") or []:
            if not isinstance(item, dict):
                continue
            methods = item.get("supportedGenerationMethods") or []
            if "bidiGenerateContent" in methods:
                model_id = strip_model_prefix(str(item.get("name") or ""))
                if model_id:
                    disp = str(item.get("displayName") or model_id).strip()
                    entry = {"id": model_id, "label": f"{model_id}（{disp}）" if disp != model_id else model_id}
                    if is_specialized_non_chat_live_model(model_id):
                        filtered_specialized.append(entry)
                    else:
                        raw_out.append(entry)
        out = rank_live_models(raw_out, filter_specialized=True)
        return {
            "ok": True,
            "models": out,
            "count": len(out),
            "filtered_specialized": filtered_specialized,
        }
    except Exception as exc:
        safe_err = str(exc).replace(clean_key, "***")
        return {"ok": False, "error": safe_err, "models": []}


@dataclass
class GeminiLiveConfig:
    ws_url: str = DEFAULT_GEMINI_LIVE_WS_URL
    model: str = DEFAULT_GEMINI_LIVE_MODEL
    voice_name: str = DEFAULT_GEMINI_LIVE_VOICE
    live_voice_output: str = DEFAULT_LIVE_VOICE_OUTPUT
    thinking_level: str = DEFAULT_GEMINI_LIVE_THINKING_LEVEL
    api_key_env: str = DEFAULT_GEMINI_LIVE_API_KEY_ENV
    system_prompt: str = GEMINI_LIVE_SYSTEM_PROMPT
    # Responsive end-of-speech automatic activity detection (tightens turn-end latency)
    end_of_speech_sensitivity: str = DEFAULT_GEMINI_LIVE_END_SENSITIVITY
    silence_duration_ms: int = DEFAULT_GEMINI_LIVE_SILENCE_DURATION_MS
    # Long-session context compression & seamless resumption (v33)
    context_compression_enabled: bool = True
    compression_trigger_tokens: int = 100000
    compression_target_tokens: int = 50000
    session_resumption_enabled: bool = True
    auto_resume_enabled: bool = True
    # Strictly volatile in-memory only; NEVER written to disk or exposed via API/telemetry.
    runtime_api_key: str = field(default="", repr=False)

    def resolve_api_key(self) -> Tuple[str, str]:
        """Return `(api_key, source)` where source is 'runtime' | 'env:<NAME>' | 'none'."""
        if self.runtime_api_key:
            return self.runtime_api_key, "runtime"
        if self.api_key_env:
            env_val = os.environ.get(self.api_key_env, "").strip()
            if env_val:
                return env_val, f"env:{self.api_key_env}"
        for env_name in ("PARASITE_GEMINI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
            val = os.environ.get(env_name, "").strip()
            if val:
                return val, f"env:{env_name}"
        return "", "none"

    def is_loopback(self) -> bool:
        try:
            host = (urlsplit(self.ws_url).hostname or "").strip().lower()
            return is_loopback_host(host)
        except Exception:
            return False

    def public_dict(self) -> Dict[str, Any]:
        key, source = self.resolve_api_key()
        proxy_url = resolve_proxy_for_url(self.ws_url)
        return {
            "ws_url": sanitize_ws_url_for_display(self.ws_url),
            "model": strip_model_prefix(self.model) or DEFAULT_GEMINI_LIVE_MODEL,
            "model_resource": normalize_live_model_resource(self.model),
            "voice_name": self.voice_name,
            "live_voice_output": self.live_voice_output,
            "supported_live_voice_outputs": list(SUPPORTED_LIVE_VOICE_OUTPUTS),
            "thinking_level": self.thinking_level,
            "end_of_speech_sensitivity": self.end_of_speech_sensitivity,
            "silence_duration_ms": int(self.silence_duration_ms),
            "api_key_env": self.api_key_env,
            "has_api_key": bool(key),
            "api_key_source": source,
            "proxy_detected": bool(proxy_url),
            "loopback": self.is_loopback(),
            "plaintext_secret_persisted": False,
        }


class GeminiLiveClient:
    """Thread-safe async WebSocket client for Gemini Live BidiGenerateContent.

    Owns a lightweight daemon asyncio loop thread so callers in sync threads
    (`VoiceCompanionBridge`) can stream 16 kHz PCM, send text/tool responses,
    and interrupt turns without touching the main HTTP server loop.
    """

    def __init__(
        self,
        config: GeminiLiveConfig,
        *,
        allow_external: bool = True,
        on_connected: Optional[Callable[[], None]] = None,
        on_disconnected: Optional[Callable[[str], None]] = None,
        on_error: Optional[Callable[[str], None]] = None,
        on_audio_pcm_24k: Optional[Callable[[bytes, int], None]] = None,
        on_input_transcription: Optional[Callable[[str, bool], None]] = None,
        on_output_transcription: Optional[Callable[[str, bool], None]] = None,
        on_model_text: Optional[Callable[[str], None]] = None,
        on_interrupted: Optional[Callable[[], None]] = None,
        on_turn_complete: Optional[Callable[[], None]] = None,
        on_tool_call: Optional[Callable[[str, str, Dict[str, Any]], None]] = None,
        on_tool_call_cancellation: Optional[Callable[[List[str]], None]] = None,
        accept_desktop_call: Optional[Callable[[str, str, Dict[str, Any]], bool]] = None,
        on_resumption_update: Optional[Callable[[str, bool], None]] = None,
        on_go_away: Optional[Callable[[str], None]] = None,
        on_resumed: Optional[Callable[[str, str], None]] = None,
        on_stale_handle_cleared: Optional[Callable[[str, int], None]] = None,
        system_prompt_suffix_provider: Optional[Callable[[], str]] = None,
    ):
        self._config = config
        self._allow_external = bool(allow_external)
        self._on_connected = on_connected
        self._on_disconnected = on_disconnected
        self._on_error = on_error
        self._on_audio_pcm_24k = on_audio_pcm_24k
        self._on_input_transcription = on_input_transcription
        self._on_output_transcription = on_output_transcription
        self._on_model_text = on_model_text
        self._on_interrupted = on_interrupted
        self._on_turn_complete = on_turn_complete
        self._on_tool_call = on_tool_call
        self._accept_desktop_call = accept_desktop_call
        self._on_tool_call_cancellation = on_tool_call_cancellation
        self._on_resumption_update = on_resumption_update
        self._on_go_away = on_go_away
        self._on_resumed = on_resumed
        self._on_stale_handle_cleared = on_stale_handle_cleared
        self._system_prompt_suffix_provider = system_prompt_suffix_provider

        self._lock = threading.RLock()
        self._config_fingerprint: Tuple[str, str, str, str, str] = self._compute_config_fingerprint(config)
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._ws: Optional[aiohttp.ClientWebSocketResponse] = None
        self._session: Optional[aiohttp.ClientSession] = None
        self._recv_task: Optional[asyncio.Task] = None
        self._ws_send_lock: Optional[asyncio.Lock] = None
        self._video_send_in_flight: bool = False
        self._connected_evt = threading.Event()
        self._setup_complete_evt = threading.Event()
        self._connection_state: str = "disconnected"  # disconnected | connecting | connected | error
        self._last_error: str = ""
        self._pcm_buf = bytearray()
        self._closed = False
        self._intentional_disconnect = False
        self._resuming = False
        self._resumption_handle: str = ""
        self._resumption_resumable: bool = False
        self._stale_handle_cleared_count: int = 0
        self._last_stale_handle_reason: str = ""
        self._last_handle_clear_reason: str = ""
        self._last_go_away_time_left: str = ""
        self._last_go_away_at: Optional[float] = None
        self._last_resume_reason: str = ""
        self._last_resume_at: Optional[float] = None
        self._last_activity_at: float = time.monotonic()
        self._bg_context_reinjected_count: int = 0
        self._stats: Dict[str, Any] = {
            "connect_attempts": 0,
            "setup_sent": 0,
            "setup_complete_count": 0,
            "audio_in_chunks": 0,
            "audio_in_bytes": 0,
            "audio_stream_ends_sent": 0,
            "image_frames_sent": 0,
            "image_bytes_sent": 0,
            "last_image_bytes": 0,
            "last_image_at": None,
            "audio_out_chunks": 0,
            "audio_out_bytes": 0,
            "input_transcriptions": 0,
            "output_transcriptions": 0,
            "interrupted_events": 0,
            "turn_complete_events": 0,
            "tool_calls_received": 0,
            "tool_responses_sent": 0,
            "when_idle_responses_sent": 0,
            "client_text_turns_sent": 0,
            "resumption_updates": 0,
            "go_away_received": 0,
            "resumption_reconnects": 0,
            "resumption_failures": 0,
            "stale_handle_cleared_count": 0,
            "idle_disconnects": 0,
        }

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        with self._lock:
            if self._loop is not None and not self._loop.is_closed():
                return self._loop
            ready = threading.Event()
            holder: List[asyncio.AbstractEventLoop] = []

            def _run() -> None:
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                holder.append(loop)
                ready.set()
                try:
                    loop.run_forever()
                finally:
                    try:
                        pending = asyncio.all_tasks(loop)
                        for t in pending:
                            t.cancel()
                        if pending:
                            loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                    except Exception:
                        pass
                    loop.close()

            self._thread = threading.Thread(target=_run, name="gemini-live-ws-loop", daemon=True)
            self._thread.start()
            ready.wait(timeout=3.0)
            self._loop = holder[0]
            return self._loop

    @staticmethod
    def _compute_config_fingerprint(cfg: GeminiLiveConfig) -> Tuple[str, str, str, str, str]:
        """Immutable session-binding config fingerprint (catches in-place mutations too)."""
        return (
            str(cfg.ws_url or "").strip(),
            strip_model_prefix(cfg.model),
            str(cfg.voice_name or "").strip(),
            str(cfg.thinking_level or "").strip().lower(),
            str(cfg.system_prompt or ""),
        )

    def update_config(self, config: GeminiLiveConfig) -> None:
        with self._lock:
            new_fp = self._compute_config_fingerprint(config)
            changed = new_fp != self._config_fingerprint
            self._config = config
            self._config_fingerprint = new_fp
            if changed:
                self.clear_resumption_handle(reason="config_changed")

    def clear_resumption_handle(self, reason: str = "manual", *, count_as_stale: bool = False) -> bool:
        """Clear saved sessionResumption handle. Returns True if a non-empty handle was cleared."""
        clean_reason = str(reason or "manual").strip() or "manual"
        cleared_count = 0
        with self._lock:
            had_handle = bool(self._resumption_handle)
            self._resumption_handle = ""
            self._resumption_resumable = False
            if had_handle:
                self._last_handle_clear_reason = clean_reason
                if count_as_stale:
                    self._stale_handle_cleared_count += 1
                    self._stats["stale_handle_cleared_count"] = self._stale_handle_cleared_count
                    self._last_stale_handle_reason = clean_reason
                    cleared_count = self._stale_handle_cleared_count
        if had_handle and count_as_stale and self._on_stale_handle_cleared:
            self._dispatch_callback(self._on_stale_handle_cleared, clean_reason, cleared_count)
        return had_handle

    def note_bg_context_reinjected(self) -> None:
        with self._lock:
            self._bg_context_reinjected_count += 1

    @property
    def is_connected(self) -> bool:
        with self._lock:
            return (
                self._connection_state == "connected"
                and self._ws is not None
                and not self._ws.closed
                and self._setup_complete_evt.is_set()
            )

    def build_setup_payload(self) -> Dict[str, Any]:
        with self._lock:
            cfg = self._config
            saved_handle = self._resumption_handle if cfg.session_resumption_enabled else ""
        gen_cfg: Dict[str, Any] = {
            "responseModalities": ["AUDIO"],
            "speechConfig": {
                "voiceConfig": {
                    "prebuiltVoiceConfig": {
                        "voiceName": cfg.voice_name or DEFAULT_GEMINI_LIVE_VOICE,
                    }
                }
            },
        }
        t_level = (cfg.thinking_level or "").strip().upper()
        if t_level in ("MINIMAL", "LOW", "MEDIUM", "HIGH"):
            gen_cfg["thinkingConfig"] = {"thinkingLevel": t_level}

        base_sys_prompt = cfg.system_prompt or GEMINI_LIVE_SYSTEM_PROMPT
        suffix_text = ""
        if self._system_prompt_suffix_provider is not None:
            try:
                suffix_text = str(self._system_prompt_suffix_provider() or "").strip()
            except Exception:
                suffix_text = ""
        full_sys_prompt = f"{base_sys_prompt}\n\n{suffix_text}" if suffix_text else base_sys_prompt

        setup_obj: Dict[str, Any] = {
            "model": normalize_live_model_resource(cfg.model),
            "generationConfig": gen_cfg,
            "systemInstruction": {
                "parts": [{"text": full_sys_prompt}]
            },
            "inputAudioTranscription": {},
            "outputAudioTranscription": {},
            "tools": [
                {
                    "functionDeclarations": build_live_tool_declarations(),
                }
            ],
        }
        if cfg.context_compression_enabled:
            trigger_tok = max(8000, int(cfg.compression_trigger_tokens or 100000))
            target_tok = max(4000, min(trigger_tok - 1000, int(cfg.compression_target_tokens or 50000)))
            setup_obj["contextWindowCompression"] = {
                "triggerTokens": trigger_tok,
                "slidingWindow": {
                    "targetTokens": target_tok,
                },
            }
        if cfg.session_resumption_enabled:
            setup_obj["sessionResumption"] = {"handle": saved_handle} if saved_handle else {}

        aad_cfg: Dict[str, Any] = {}
        end_sens = str(cfg.end_of_speech_sensitivity or "").strip().upper()
        if end_sens in ("END_SENSITIVITY_HIGH", "END_SENSITIVITY_LOW", "END_SENSITIVITY_UNSPECIFIED"):
            aad_cfg["endOfSpeechSensitivity"] = end_sens
        try:
            sil_ms = int(cfg.silence_duration_ms or 0)
        except (TypeError, ValueError):
            sil_ms = 0
        if sil_ms > 0:
            aad_cfg["silenceDurationMs"] = max(100, min(3000, sil_ms))
        if aad_cfg:
            setup_obj["realtimeInputConfig"] = {
                "automaticActivityDetection": aad_cfg,
            }

        return {"setup": setup_obj}

    def connect(self, *, timeout_s: float = 12.0, _is_resume: bool = False) -> Tuple[bool, str]:
        """Connect to BidiGenerateContent and wait for `setupComplete`.

        If a config change occurred (even in-place), proactively clears any stale handle first.
        If a connection carrying a saved handle fails before `setupComplete`, automatically clears
        the stale handle and retries once cleanly without a handle (never infinite loops).
        """
        with self._lock:
            if self._closed:
                return False, "client_closed"
            if not _is_resume and self.is_connected:
                return True, ""
            self._intentional_disconnect = False
            self._last_activity_at = time.monotonic()
            cfg = self._config
            cur_fp = self._compute_config_fingerprint(cfg)
            if cur_fp != self._config_fingerprint:
                self._config_fingerprint = cur_fp
                self.clear_resumption_handle(reason="config_changed")

        if not self._allow_external and not cfg.is_loopback():
            err = "隔离测试模式禁止连接真实外部 Gemini API（仅允许本机 127.0.0.1 / localhost Mock 服务）。"
            with self._lock:
                self._connection_state = "error"
                self._last_error = err
            return False, err

        api_key, _source = cfg.resolve_api_key()
        if not api_key and not cfg.is_loopback():
            err = f"未检测到 Gemini API Key（请设置环境变量 {cfg.api_key_env} 或填写内存临时密钥）。"
            with self._lock:
                self._connection_state = "error"
                self._last_error = err
            return False, err

        loop = self._ensure_loop()
        self._connected_evt.clear()
        self._setup_complete_evt.clear()
        with self._lock:
            self._connection_state = "connecting"
            self._last_error = ""

        fut = asyncio.run_coroutine_threadsafe(self._connect_async(cfg, api_key, timeout_s), loop)
        try:
            ok, err = fut.result(timeout=(timeout_s * 2.0) + 3.0)
            return ok, err
        except Exception as exc:
            safe_err = str(exc).replace(api_key, "***") if api_key else str(exc)
            with self._lock:
                self._connection_state = "error"
                self._last_error = safe_err
            return False, safe_err

    async def _connect_once_async(
        self,
        cfg: GeminiLiveConfig,
        api_key: str,
        timeout_s: float,
    ) -> Tuple[bool, str, bool, str]:
        """Single WebSocket dial + setup handshake.

        Returns `(ok, error_msg, used_resumption_handle, handshake_fail_reason)`.
        """
        await self._close_ws_async()
        self._connected_evt.clear()
        self._setup_complete_evt.clear()
        with self._lock:
            self._connection_state = "connecting"
            self._last_error = ""
            self._stats["connect_attempts"] += 1

        proxy = resolve_proxy_for_url(cfg.ws_url)
        headers: Dict[str, str] = {}
        if api_key:
            headers["x-goog-api-key"] = api_key
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=min(timeout_s, 10.0))
        session = aiohttp.ClientSession(timeout=timeout)
        try:
            ws = await session.ws_connect(
                cfg.ws_url,
                headers=headers or None,
                proxy=proxy,
                heartbeat=25.0,
                max_msg_size=16 * 1024 * 1024,
            )
        except Exception as exc:
            await session.close()
            safe_err = f"连接 Gemini Live WebSocket 失败：{str(exc).replace(api_key, '***') if api_key else str(exc)}"
            with self._lock:
                self._connection_state = "error"
                self._last_error = safe_err
            return False, safe_err, False, "ws_connect_failed"

        with self._lock:
            self._session = session
            self._ws = ws
            self._ws_send_lock = asyncio.Lock()
            self._pcm_buf.clear()
            self._last_activity_at = time.monotonic()

        setup_payload = self.build_setup_payload()
        used_handle = bool(((setup_payload.get("setup") or {}).get("sessionResumption") or {}).get("handle"))
        try:
            await ws.send_str(json.dumps(setup_payload, ensure_ascii=False))
            with self._lock:
                self._stats["setup_sent"] += 1
        except Exception as exc:
            await self._close_ws_async()
            safe_err = f"发送 Gemini Live setup 失败：{str(exc).replace(api_key, '***') if api_key else str(exc)}"
            with self._lock:
                self._connection_state = "error"
                self._last_error = safe_err
            return False, safe_err, used_handle, "setup_send_failed"

        attempt_state: Dict[str, Any] = {
            "setup_complete": False,
            "done_evt": asyncio.Event(),
            "close_code": None,
            "reason": "",
            "error": "",
        }
        self._connected_evt.set()
        self._recv_task = asyncio.create_task(self._recv_loop(ws, api_key, attempt_state))

        # Wait briefly for setupComplete
        deadline = time.monotonic() + min(timeout_s, 10.0)
        while time.monotonic() < deadline:
            if self._setup_complete_evt.is_set() or attempt_state["setup_complete"]:
                return True, "", used_handle, ""
            if attempt_state["done_evt"].is_set() or ws.closed:
                if not attempt_state["done_evt"].is_set():
                    try:
                        await asyncio.wait_for(attempt_state["done_evt"].wait(), timeout=0.15)
                    except Exception:
                        pass
                close_code = attempt_state.get("close_code")
                if close_code is None:
                    close_code = getattr(ws, "close_code", None)
                if close_code is not None:
                    fail_reason = f"handshake_closed_{close_code}"
                elif attempt_state.get("error"):
                    fail_reason = f"handshake_error:{str(attempt_state['error'])[:80]}"
                elif attempt_state.get("reason"):
                    fail_reason = f"handshake_{attempt_state['reason']}"
                else:
                    fail_reason = "handshake_closed_before_setup_complete"
                with self._lock:
                    err = self._last_error or attempt_state.get("error") or (
                        f"Gemini Live 连接在完成 setup 前关闭（{fail_reason}）。"
                    )
                    self._connection_state = "error"
                    self._last_error = err
                return False, err, used_handle, fail_reason
            await asyncio.sleep(0.015)

        await self._close_ws_async()
        err = "等待 Gemini Live setupComplete 超时。"
        with self._lock:
            self._connection_state = "error"
            self._last_error = err
        return False, err, used_handle, "handshake_setup_timeout"

    async def _connect_async(self, cfg: GeminiLiveConfig, api_key: str, timeout_s: float) -> Tuple[bool, str]:
        ok, err, used_handle, fail_reason = await self._connect_once_async(cfg, api_key, timeout_s)
        if ok:
            return True, ""
        # Auto-recover ONCE when a stale resumption handle causes handshake rejection before setupComplete
        if used_handle and not self._closed and not self._intentional_disconnect:
            self.clear_resumption_handle(reason=fail_reason or "stale_handle_rejected", count_as_stale=True)
            ok2, err2, _, _ = await self._connect_once_async(cfg, api_key, timeout_s)
            return ok2, err2
        return False, err

    async def _recv_loop(
        self,
        ws: aiohttp.ClientWebSocketResponse,
        api_key: str,
        attempt_state: Optional[Dict[str, Any]] = None,
    ) -> None:
        disconnect_reason = ""
        state = attempt_state if attempt_state is not None else {
            "setup_complete": False,
            "done_evt": asyncio.Event(),
            "close_code": None,
            "reason": "",
            "error": "",
        }
        try:
            async for msg in ws:
                with self._lock:
                    if self._ws is not ws:
                        break  # Never dispatch delayed transcription/tools from a replaced connection.
                if msg.type == aiohttp.WSMsgType.TEXT:
                    raw_text = msg.data
                elif msg.type == aiohttp.WSMsgType.BINARY:
                    try:
                        raw_text = msg.data.decode("utf-8")
                    except Exception:
                        continue
                elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.CLOSING):
                    disconnect_reason = f"closed({ws.close_code})"
                    break
                elif msg.type == aiohttp.WSMsgType.ERROR:
                    disconnect_reason = f"ws_error({ws.exception()})"
                    break
                else:
                    continue

                try:
                    data = json.loads(raw_text)
                except json.JSONDecodeError:
                    continue
                if isinstance(data, dict):
                    if "error" in data and not state.get("setup_complete"):
                        raw_err = data.get("error")
                        if isinstance(raw_err, dict):
                            err_msg = str(raw_err.get("message") or raw_err.get("status") or raw_err)
                        else:
                            err_msg = str(raw_err or "server_error")
                        safe_err = err_msg.replace(api_key, "***") if api_key else err_msg
                        state["error"] = safe_err
                        with self._lock:
                            self._last_error = safe_err
                        disconnect_reason = f"server_error({safe_err[:80]})"
                        break
                    self._handle_server_json(data, state)
        except asyncio.CancelledError:
            disconnect_reason = "cancelled"
        except Exception as exc:
            disconnect_reason = str(exc).replace(api_key, "***") if api_key else str(exc)
            state["error"] = disconnect_reason
            with self._lock:
                self._last_error = disconnect_reason
            if state.get("setup_complete") and self._on_error:
                self._dispatch_callback(self._on_error, disconnect_reason)
        finally:
            close_code = getattr(ws, "close_code", None)
            setup_was_complete = bool(state.get("setup_complete"))
            state["close_code"] = close_code
            state["reason"] = disconnect_reason
            state["done_evt"].set()
            should_auto_resume = False
            is_idle_close = False
            with self._lock:
                if self._ws is not None and self._ws is not ws:
                    return  # Stale cleanup must not clear the replacement's events or turn state.
                if self._ws is ws:
                    self._ws = None
                    if self._connection_state != "error":
                        self._connection_state = "disconnected"
                idle_s = max(0.0, time.monotonic() - self._last_activity_at)
                if setup_was_complete:
                    if close_code == 1008 or (close_code == 1000 and idle_s >= 110.0):
                        is_idle_close = True
                        self._stats["idle_disconnects"] += 1
                    elif (
                        not self._closed
                        and not self._intentional_disconnect
                        and not self._resuming
                        and disconnect_reason != "cancelled"
                        and self._config.auto_resume_enabled
                        and bool(self._resumption_handle)
                    ):
                        should_auto_resume = True
            self._connected_evt.clear()
            self._setup_complete_evt.clear()
            final_reason = (
                f"idle_timeout({close_code})"
                if is_idle_close
                else (disconnect_reason or "closed")
            )
            if setup_was_complete and self._on_disconnected and disconnect_reason != "cancelled":
                self._dispatch_callback(self._on_disconnected, final_reason)
            if should_auto_resume:
                self._schedule_auto_resume(reason=f"unexpected_disconnect({final_reason})")

    @staticmethod
    def _dispatch_callback(fn: Callable[..., Any], *args: Any) -> None:
        try:
            fn(*args)
        except Exception:
            pass

    def _schedule_auto_resume(self, *, reason: str) -> None:
        with self._lock:
            if self._closed or self._intentional_disconnect or self._resuming:
                return
            if not self._config.auto_resume_enabled:
                return
            self._resuming = True

        def _worker() -> None:
            try:
                # Reconnect cleanly while keeping saved resumption handle intact
                ok, err = self.connect(timeout_s=10.0, _is_resume=True)
                if ok:
                    with self._lock:
                        self._stats["resumption_reconnects"] += 1
                        self._last_resume_reason = reason
                        self._last_resume_at = round(time.time(), 3)
                        handle = self._resumption_handle
                    if self._on_resumed:
                        self._dispatch_callback(self._on_resumed, reason, handle)
                else:
                    with self._lock:
                        self._stats["resumption_failures"] += 1
                        self._last_error = err
            finally:
                with self._lock:
                    self._resuming = False

        threading.Thread(target=_worker, name="gemini-live-auto-resume", daemon=True).start()

    def _handle_server_json(self, data: Dict[str, Any], attempt_state: Optional[Dict[str, Any]] = None) -> None:
        if "setupComplete" in data or "setup_complete" in data:
            if attempt_state is not None:
                attempt_state["setup_complete"] = True
            with self._lock:
                self._connection_state = "connected"
                self._stats["setup_complete_count"] += 1
                self._last_activity_at = time.monotonic()
            self._setup_complete_evt.set()
            if self._on_connected:
                self._dispatch_callback(self._on_connected)

        # Session Resumption Update (save latest resumable handle in RAM)
        res_upd = data.get("sessionResumptionUpdate") or data.get("session_resumption_update")
        if isinstance(res_upd, dict):
            new_handle = str(res_upd.get("newHandle") or res_upd.get("new_handle") or "").strip()
            resumable_raw = res_upd.get("resumable")
            resumable = bool(new_handle) if resumable_raw is None else bool(resumable_raw)
            with self._lock:
                self._stats["resumption_updates"] += 1
                self._resumption_resumable = resumable
                if new_handle and (resumable or not self._resumption_handle):
                    self._resumption_handle = new_handle
            if self._on_resumption_update:
                self._dispatch_callback(self._on_resumption_update, new_handle, resumable)

        # GoAway warning before server recycles connection -> trigger seamless handle resume
        go_away = data.get("goAway") or data.get("go_away")
        if isinstance(go_away, dict):
            tl_raw = go_away.get("timeLeft") if "timeLeft" in go_away else go_away.get("time_left")
            if isinstance(tl_raw, dict):
                time_left = f"{tl_raw.get('seconds', '')}s"
            else:
                time_left = str(tl_raw or "").strip()
            with self._lock:
                self._stats["go_away_received"] += 1
                self._last_go_away_time_left = time_left
                self._last_go_away_at = round(time.time(), 3)
                can_resume = bool(
                    self._config.auto_resume_enabled
                    and not self._closed
                    and not self._intentional_disconnect
                )
            if self._on_go_away:
                self._dispatch_callback(self._on_go_away, time_left)
            if can_resume:
                self._schedule_auto_resume(reason=f"go_away({time_left or 'soon'})")

        # Tool call cancellation
        cancel_obj = data.get("toolCallCancellation") or data.get("tool_call_cancellation")
        if isinstance(cancel_obj, dict):
            ids = [str(x) for x in (cancel_obj.get("ids") or []) if x]
            if ids and self._on_tool_call_cancellation:
                self._dispatch_callback(self._on_tool_call_cancellation, ids)

        # An interruption or stop utterance takes priority over tools in the same envelope.
        # Server content (interrupted, transcriptions, audio PCM, turnComplete)
        sc = data.get("serverContent") or data.get("server_content")
        if not isinstance(sc, dict):
            sc = {}

        if sc.get("interrupted"):
            with self._lock:
                self._stats["interrupted_events"] += 1
            if self._on_interrupted:
                self._dispatch_callback(self._on_interrupted)
            return

        in_tr = sc.get("inputTranscription") or sc.get("input_transcription")
        if isinstance(in_tr, dict):
            text = str(in_tr.get("text") or "")
            finished = bool(in_tr.get("finished", False))
            if text or finished:
                with self._lock:
                    self._stats["input_transcriptions"] += 1
                if self._on_input_transcription:
                    self._dispatch_callback(self._on_input_transcription, text, finished)

        # Native Function Calling toolCall
        tool_call = data.get("toolCall") or data.get("tool_call")
        if isinstance(tool_call, dict):
            fn_calls = tool_call.get("functionCalls") or tool_call.get("function_calls") or []
            for fc in fn_calls:
                if not isinstance(fc, dict):
                    continue
                call_id = str(fc.get("id") or "")
                name = str(fc.get("name") or "")
                args = fc.get("args")
                if not isinstance(args, dict):
                    args = {}
                if name:
                    with self._lock:
                        self._stats["tool_calls_received"] += 1
                    # Register nonblocking desktop work in receive order. An extra thread
                    # before admission can wake up after Esc and adopt the next generation.
                    if self._accept_desktop_call and self._accept_desktop_call(call_id, name, args):
                        continue
                    if self._on_tool_call:
                        # Run tool execution on a background thread so WS receive loop never blocks!
                        threading.Thread(
                            target=self._dispatch_callback,
                            args=(self._on_tool_call, call_id, name, args),
                            name=f"gemini-live-tool-{name}",
                            daemon=True,
                        ).start()

        out_tr = sc.get("outputTranscription") or sc.get("output_transcription")
        if isinstance(out_tr, dict):
            text = str(out_tr.get("text") or "")
            finished = bool(out_tr.get("finished", False))
            if text or finished:
                with self._lock:
                    self._stats["output_transcriptions"] += 1
                if self._on_output_transcription:
                    self._dispatch_callback(self._on_output_transcription, text, finished)

        model_turn = sc.get("modelTurn") or sc.get("model_turn")
        if isinstance(model_turn, dict):
            parts = model_turn.get("parts") or []
            for part in parts:
                if not isinstance(part, dict):
                    continue
                if part.get("thought") is not True:
                    part_text = part.get("text")
                    if isinstance(part_text, str) and part_text and self._on_model_text:
                        self._dispatch_callback(self._on_model_text, part_text)
                inline = part.get("inlineData") or part.get("inline_data")
                if isinstance(inline, dict):
                    mime = str(inline.get("mimeType") or inline.get("mime_type") or "").lower()
                    b64_data = inline.get("data")
                    if mime.startswith("audio/pcm") and isinstance(b64_data, str) and b64_data:
                        try:
                            pcm_bytes = base64.b64decode(b64_data)
                        except Exception:
                            pcm_bytes = b""
                        if pcm_bytes:
                            rate = OUTPUT_SAMPLE_RATE
                            m_rate = re.search(r"rate=(\d+)", mime)
                            if m_rate:
                                try:
                                    rate = int(m_rate.group(1))
                                except ValueError:
                                    rate = OUTPUT_SAMPLE_RATE
                            with self._lock:
                                self._stats["audio_out_chunks"] += 1
                                self._stats["audio_out_bytes"] += len(pcm_bytes)
                            if self._on_audio_pcm_24k:
                                self._dispatch_callback(self._on_audio_pcm_24k, pcm_bytes, rate)

        if sc.get("turnComplete") or sc.get("turn_complete"):
            with self._lock:
                self._stats["turn_complete_events"] += 1
            if self._on_turn_complete:
                self._dispatch_callback(self._on_turn_complete)

    def _send_json_threadsafe(
        self,
        payload: Dict[str, Any],
        *,
        wait: bool = False,
        timeout_s: float = 5.0,
    ) -> bool:
        with self._lock:
            loop = self._loop
            ws = self._ws
            send_lock = self._ws_send_lock
            if loop is None or loop.is_closed() or ws is None or ws.closed:
                return False
            self._last_activity_at = time.monotonic()
        raw = json.dumps(payload, ensure_ascii=False)

        async def _send() -> bool:
            if ws.closed:
                return False
            if send_lock is not None:
                async with send_lock:
                    if ws.closed:
                        return False
                    await ws.send_str(raw)
                    return True
            await ws.send_str(raw)
            return True

        try:
            fut = asyncio.run_coroutine_threadsafe(_send(), loop)
            if wait:
                return bool(fut.result(timeout=timeout_s))
            return True
        except Exception:
            return False

    def send_image_frame(
        self,
        jpeg_bytes: bytes,
        mime_type: str = "image/jpeg",
        *,
        wait: bool = False,
        timeout_s: float = 5.0,
        drop_if_busy: bool = False,
    ) -> bool:
        """Push an in-memory JPEG/PNG video frame over realtimeInput.video (never logged or written to disk).

        When `drop_if_busy=True`, immediately drops and returns False if a previous video frame is still
        in flight so video bursts never queue up behind or starve the duplex audio uplink.
        """
        if not jpeg_bytes:
            return False
        if not drop_if_busy:
            payload = {
                "realtimeInput": {
                    "video": {
                        "mimeType": str(mime_type or "image/jpeg"),
                        "data": base64.b64encode(jpeg_bytes).decode("ascii"),
                    }
                }
            }
            ok = self._send_json_threadsafe(payload, wait=wait, timeout_s=timeout_s)
        else:
            with self._lock:
                if self._video_send_in_flight:
                    return False
                loop = self._loop
                ws = self._ws
                send_lock = self._ws_send_lock
                if loop is None or loop.is_closed() or ws is None or ws.closed:
                    return False
                self._video_send_in_flight = True
                self._last_activity_at = time.monotonic()
            payload = {
                "realtimeInput": {
                    "video": {
                        "mimeType": str(mime_type or "image/jpeg"),
                        "data": base64.b64encode(jpeg_bytes).decode("ascii"),
                    }
                }
            }
            raw = json.dumps(payload, ensure_ascii=False)

            async def _send_video() -> bool:
                try:
                    if ws.closed:
                        return False
                    if send_lock is not None:
                        async with send_lock:
                            if ws.closed:
                                return False
                            await ws.send_str(raw)
                            return True
                    await ws.send_str(raw)
                    return True
                finally:
                    with self._lock:
                        self._video_send_in_flight = False

            try:
                fut = asyncio.run_coroutine_threadsafe(_send_video(), loop)
                ok = bool(fut.result(timeout=timeout_s)) if wait else True
            except Exception:
                with self._lock:
                    self._video_send_in_flight = False
                ok = False

        if ok:
            with self._lock:
                self._stats["image_frames_sent"] += 1
                self._stats["image_bytes_sent"] += len(jpeg_bytes)
                self._stats["last_image_bytes"] = len(jpeg_bytes)
                self._stats["last_image_at"] = round(time.time(), 3)
        return ok

    def send_pcm_16k(self, pcm_bytes: bytes, *, flush: bool = False) -> int:
        """Buffer 16 kHz s16le PCM and stream ~100 ms chunks over realtimeInput."""
        if not pcm_bytes and not flush:
            return 0
        chunks_to_send: List[bytes] = []
        with self._lock:
            if pcm_bytes:
                self._pcm_buf.extend(pcm_bytes)
            while len(self._pcm_buf) >= PCM_CHUNK_TARGET_BYTES:
                chunks_to_send.append(bytes(self._pcm_buf[:PCM_CHUNK_TARGET_BYTES]))
                del self._pcm_buf[:PCM_CHUNK_TARGET_BYTES]
            if flush and len(self._pcm_buf) >= 2:
                aligned = len(self._pcm_buf) & ~1
                if aligned > 0:
                    chunks_to_send.append(bytes(self._pcm_buf[:aligned]))
                    del self._pcm_buf[:aligned]

        sent = 0
        for chunk in chunks_to_send:
            payload = {
                "realtimeInput": {
                    "audio": {
                        "mimeType": f"audio/pcm;rate={INPUT_SAMPLE_RATE}",
                        "data": base64.b64encode(chunk).decode("ascii"),
                    }
                }
            }
            if self._send_json_threadsafe(payload):
                sent += 1
                with self._lock:
                    self._stats["audio_in_chunks"] += 1
                    self._stats["audio_in_bytes"] += len(chunk)
        return sent

    def send_audio_stream_end(self) -> bool:
        """Flush buffered 16 kHz PCM and signal `realtimeInput.audioStreamEnd` (PTT release)."""
        self.send_pcm_16k(b"", flush=True)
        ok = self._send_json_threadsafe({"realtimeInput": {"audioStreamEnd": True}})
        if ok:
            with self._lock:
                self._stats["audio_stream_ends_sent"] += 1
        return ok

    def send_text_turn(self, text: str) -> bool:
        clean = (text or "").strip()
        if not clean:
            return False
        payload = {
            "clientContent": {
                "turns": [
                    {
                        "role": "user",
                        "parts": [{"text": clean}],
                    }
                ],
                "turnComplete": True,
            }
        }
        ok = self._send_json_threadsafe(payload)
        if ok:
            with self._lock:
                self._stats["client_text_turns_sent"] += 1
        return ok

    def send_tool_response(
        self,
        call_id: str,
        name: str,
        response: Dict[str, Any],
        *,
        scheduling: Optional[str] = None,
    ) -> bool:
        fn_resp: Dict[str, Any] = {
            "id": str(call_id or ""),
            "name": str(name or ""),
            "response": dict(response or {}),
        }
        if scheduling:
            fn_resp["scheduling"] = str(scheduling)
        payload = {"toolResponse": {"functionResponses": [fn_resp]}}
        ok = self._send_json_threadsafe(payload)
        if ok:
            with self._lock:
                self._stats["tool_responses_sent"] += 1
                if scheduling == "WHEN_IDLE":
                    self._stats["when_idle_responses_sent"] += 1
        return ok

    async def _close_ws_async(self) -> None:
        with self._lock:
            ws = self._ws
            session = self._session
            recv_task = self._recv_task
            self._ws = None
            self._session = None
            self._recv_task = None
            self._video_send_in_flight = False
            self._pcm_buf.clear()
        if recv_task is not None and not recv_task.done() and recv_task is not asyncio.current_task():
            recv_task.cancel()
            try:
                await recv_task
            except Exception:
                pass
        if ws is not None and not ws.closed:
            try:
                await ws.close()
            except Exception:
                pass
        if session is not None and not session.closed:
            try:
                await session.close()
            except Exception:
                pass
        self._connected_evt.clear()
        self._setup_complete_evt.clear()
        with self._lock:
            if self._connection_state != "error":
                self._connection_state = "disconnected"

    def disconnect(self, *, clear_handle: bool = False) -> None:
        with self._lock:
            self._intentional_disconnect = True
            if clear_handle:
                self._resumption_handle = ""
                self._resumption_resumable = False
            loop = self._loop
            self._pcm_buf.clear()
        if loop is not None and not loop.is_closed():
            try:
                fut = asyncio.run_coroutine_threadsafe(self._close_ws_async(), loop)
                fut.result(timeout=3.0)
            except Exception:
                pass
        with self._lock:
            self._connection_state = "disconnected"

    def shutdown(self) -> None:
        with self._lock:
            self._closed = True
            self._intentional_disconnect = True
        self.disconnect(clear_handle=False)
        with self._lock:
            loop = self._loop
            thread = self._thread
            self._loop = None
            self._thread = None
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(loop.stop)
            except Exception:
                pass
        if thread is not None and thread.is_alive() and threading.current_thread() is not thread:
            thread.join(timeout=2.0)

    def session_resumption_snapshot(self) -> Dict[str, Any]:
        with self._lock:
            cfg = self._config
            return {
                "enabled": bool(cfg.session_resumption_enabled),
                "auto_resume_enabled": bool(cfg.auto_resume_enabled),
                "context_window_compression": {
                    "enabled": bool(cfg.context_compression_enabled),
                    "trigger_tokens": int(cfg.compression_trigger_tokens),
                    "target_tokens": int(cfg.compression_target_tokens),
                },
                "has_handle": bool(self._resumption_handle),
                "resumable": bool(self._resumption_resumable),
                "resuming": bool(self._resuming),
                "updates_count": int(self._stats.get("resumption_updates", 0)),
                "go_away_count": int(self._stats.get("go_away_received", 0)),
                "reconnect_count": int(self._stats.get("resumption_reconnects", 0)),
                "failure_count": int(self._stats.get("resumption_failures", 0)),
                "stale_handle_cleared_count": int(self._stale_handle_cleared_count),
                "last_stale_handle_reason": self._last_stale_handle_reason,
                "last_handle_clear_reason": self._last_handle_clear_reason,
                "idle_disconnect_count": int(self._stats.get("idle_disconnects", 0)),
                "bg_context_reinjected_count": int(self._bg_context_reinjected_count),
                "last_go_away_time_left": self._last_go_away_time_left,
                "last_go_away_at": self._last_go_away_at,
                "last_resume_reason": self._last_resume_reason,
                "last_resume_at": self._last_resume_at,
            }

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "connected": self.is_connected,
                "connection_state": self._connection_state,
                "last_error": self._last_error,
                "stats": dict(self._stats),
                "session_resumption": self.session_resumption_snapshot(),
            }


class VoiceEngineManager:
    """Manages Mode A (local_dual_brain) vs Mode B (gemini_live) settings with safe persistence.

    Zero plaintext API keys are ever persisted to disk or exposed in snapshots.
    """

    def __init__(
        self,
        *,
        config_path: Optional[Path] = None,
    ):
        self.config_path = Path(config_path) if config_path is not None else None
        self._lock = threading.RLock()
        self.voice_engine_mode: str = VOICE_ENGINE_MODE_LOCAL
        self.gemini_live = GeminiLiveConfig(
            ws_url=(os.environ.get("PARASITE_GEMINI_LIVE_WS_URL") or "").strip() or DEFAULT_GEMINI_LIVE_WS_URL,
            model=(os.environ.get("PARASITE_GEMINI_LIVE_MODEL") or "").strip() or DEFAULT_GEMINI_LIVE_MODEL,
            voice_name=(os.environ.get("PARASITE_GEMINI_LIVE_VOICE") or "").strip() or DEFAULT_GEMINI_LIVE_VOICE,
            thinking_level=(os.environ.get("PARASITE_GEMINI_LIVE_THINKING_LEVEL") or "").strip() or DEFAULT_GEMINI_LIVE_THINKING_LEVEL,
            api_key_env=DEFAULT_GEMINI_LIVE_API_KEY_ENV,
        )
        self._discovered_models: List[Dict[str, str]] = []
        self._load()

    def _load(self) -> None:
        if self.config_path is None or not self.config_path.is_file():
            return
        try:
            data = json.loads(self.config_path.read_text(encoding="utf-8"))
        except Exception:
            return
        if not isinstance(data, dict):
            return
        mode = str(data.get("voice_engine_mode") or "").strip()
        if mode in SUPPORTED_VOICE_ENGINE_MODES:
            self.voice_engine_mode = mode
        gl = data.get("gemini_live")
        if isinstance(gl, dict):
            try:
                if isinstance(gl.get("ws_url"), str) and gl["ws_url"].strip():
                    self.gemini_live.ws_url = validate_ws_url(gl["ws_url"])
            except ValueError:
                pass
            if isinstance(gl.get("model"), str) and gl["model"].strip():
                self.gemini_live.model = strip_model_prefix(gl["model"])
            if isinstance(gl.get("voice_name"), str) and gl["voice_name"].strip() in SUPPORTED_LIVE_VOICES:
                self.gemini_live.voice_name = gl["voice_name"].strip()
            if isinstance(gl.get("live_voice_output"), str) and gl["live_voice_output"].strip():
                try:
                    self.gemini_live.live_voice_output = validate_live_voice_output(gl["live_voice_output"])
                except ValueError:
                    pass
            try:
                if isinstance(gl.get("thinking_level"), str):
                    self.gemini_live.thinking_level = validate_thinking_level(
                        gl["thinking_level"],
                        default=DEFAULT_GEMINI_LIVE_THINKING_LEVEL,
                    )
            except ValueError:
                pass
            try:
                if isinstance(gl.get("api_key_env"), str) and gl["api_key_env"].strip():
                    self.gemini_live.api_key_env = validate_live_env_var_name(gl["api_key_env"])
            except ValueError:
                pass

    def _save(self) -> None:
        if self.config_path is None:
            return
        payload = {
            "voice_engine_mode": self.voice_engine_mode,
            "gemini_live": {
                "ws_url": sanitize_ws_url_for_display(self.gemini_live.ws_url),
                "model": strip_model_prefix(self.gemini_live.model) or DEFAULT_GEMINI_LIVE_MODEL,
                "voice_name": self.gemini_live.voice_name,
                "live_voice_output": self.gemini_live.live_voice_output,
                "thinking_level": self.gemini_live.thinking_level,
                "api_key_env": self.gemini_live.api_key_env,
            },
        }
        try:
            self.config_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.config_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            tmp.replace(self.config_path)
        except Exception:
            pass

    def update(
        self,
        *,
        voice_engine_mode: Optional[str] = None,
        ws_url: Optional[str] = None,
        model: Optional[str] = None,
        voice_name: Optional[str] = None,
        live_voice_output: Optional[str] = None,
        thinking_level: Optional[str] = None,
        api_key_env: Optional[str] = None,
        api_key: Optional[str] = None,
        clear_api_key: bool = False,
        system_prompt: Optional[str] = None,
    ) -> Tuple[bool, bool]:
        """Update settings; returns `(mode_changed, reconnect_needed)`."""
        with self._lock:
            mode_changed = False
            reconnect_needed = False

            if voice_engine_mode is not None:
                m = str(voice_engine_mode).strip()
                if m not in SUPPORTED_VOICE_ENGINE_MODES:
                    raise ValueError(f"不支持的语音引擎模式：{m}")
                if m != self.voice_engine_mode:
                    self.voice_engine_mode = m
                    mode_changed = True

            if ws_url is not None:
                validated_url = validate_ws_url(ws_url)
                if validated_url != self.gemini_live.ws_url:
                    self.gemini_live.ws_url = validated_url
                    reconnect_needed = True

            if model is not None:
                clean_model = strip_model_prefix(model)
                if not clean_model:
                    raise ValueError("Gemini Live 模型 ID 不能为空。")
                if len(clean_model) > 128 or any(ch.isspace() for ch in clean_model):
                    raise ValueError("Gemini Live 模型 ID 格式无效（不能包含空格）。")
                if clean_model != self.gemini_live.model:
                    self.gemini_live.model = clean_model
                    reconnect_needed = True

            if voice_name is not None:
                clean_voice = str(voice_name).strip()
                if clean_voice not in SUPPORTED_LIVE_VOICES:
                    raise ValueError(f"不支持的 Gemini Live 内置声线：{clean_voice}")
                if clean_voice != self.gemini_live.voice_name:
                    self.gemini_live.voice_name = clean_voice
                    reconnect_needed = True

            if live_voice_output is not None:
                clean_out = validate_live_voice_output(live_voice_output)
                # Switching live_voice_output takes effect immediately at runtime (no reconnect needed!)
                self.gemini_live.live_voice_output = clean_out

            if thinking_level is not None:
                clean_tl = validate_thinking_level(
                    thinking_level,
                    default=DEFAULT_GEMINI_LIVE_THINKING_LEVEL,
                )
                if clean_tl != self.gemini_live.thinking_level:
                    self.gemini_live.thinking_level = clean_tl
                    reconnect_needed = True

            if api_key_env is not None:
                clean_env = validate_live_env_var_name(api_key_env)
                if clean_env != self.gemini_live.api_key_env:
                    self.gemini_live.api_key_env = clean_env
                    reconnect_needed = True

            if clear_api_key:
                if self.gemini_live.runtime_api_key:
                    self.gemini_live.runtime_api_key = ""
                    reconnect_needed = True
            elif api_key is not None:
                clean_key = str(api_key).strip()
                if clean_key:
                    self.gemini_live.runtime_api_key = clean_key
                    reconnect_needed = True

            if system_prompt is not None and str(system_prompt).strip():
                self.gemini_live.system_prompt = str(system_prompt).strip()
                reconnect_needed = True

            self._save()
            return mode_changed, reconnect_needed

    def set_discovered_models(self, models: List[Dict[str, str]]) -> None:
        with self._lock:
            self._discovered_models = [dict(m) for m in models if isinstance(m, dict) and m.get("id")]

    def recommended_models(self) -> List[Dict[str, str]]:
        with self._lock:
            combined: List[Dict[str, str]] = list(RECOMMENDED_LIVE_MODELS)
            for m in self._discovered_models:
                if isinstance(m, dict) and m.get("id"):
                    combined.append({"id": str(m.get("id")), "label": str(m.get("label") or m.get("id"))})
            return rank_live_models(combined, filter_specialized=True)

    def snapshot(self, client_snap: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        with self._lock:
            cfg_pub = self.gemini_live.public_dict()
            rec_models = self.recommended_models()
            cs = dict(client_snap) if isinstance(client_snap, dict) else {
                "connected": False,
                "connection_state": "disconnected",
                "last_error": "",
                "stats": {},
            }
            return {
                "ready": True,
                "active": self.voice_engine_mode == VOICE_ENGINE_MODE_GEMINI_LIVE,
                "voice_engine_mode": self.voice_engine_mode,
                "supported_modes": list(SUPPORTED_VOICE_ENGINE_MODES),
                "supported_voices": list(SUPPORTED_LIVE_VOICES),
                "recommended_models": rec_models,
                "tools": [t["name"] for t in build_live_tool_declarations()],
                "input_sample_rate": INPUT_SAMPLE_RATE,
                "output_sample_rate": OUTPUT_SAMPLE_RATE,
                "zero_transcode_pcm": True,
                "uses_breeze_vram": self.gemini_live.live_voice_output == LIVE_VOICE_OUTPUT_LOCAL_BREEZE,
                "uses_local_asr_cpu": False,
                **cfg_pub,
                **cs,
            }
