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
from desktop_actions import build_desktop_tool_declarations
from screen_frames import build_screen_vision_tool_declarations
from screen_overlay import build_overlay_tool_declarations

VOICE_ENGINE_MODE_LOCAL = "local_dual_brain"
VOICE_ENGINE_MODE_GEMINI_LIVE = "gemini_live"
SUPPORTED_VOICE_ENGINE_MODES: Tuple[str, ...] = (
    VOICE_ENGINE_MODE_LOCAL,
    VOICE_ENGINE_MODE_GEMINI_LIVE,
)

DEFAULT_GEMINI_LIVE_WS_URL = (
    "wss://generativelanguage.googleapis.com/ws/"
    "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
)
DEFAULT_GEMINI_LIVE_MODEL = "gemini-4-live"
DEFAULT_GEMINI_LIVE_VOICE = "Puck"
DEFAULT_GEMINI_LIVE_THINKING_LEVEL = "minimal"
DEFAULT_GEMINI_LIVE_API_KEY_ENV = "GEMINI_API_KEY"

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

GEMINI_LIVE_SYSTEM_PROMPT = (
    "你是 parasite 的实时全双工语音伴侣。请用自然、简短、口语化的中文直接对话，"
    "严禁在开头堆砌「嗯，我想想」「好的，让我想想」等无意义垫话，不要念出 Markdown 符号或代码片段。"
    "【三层桌面快手操控（Computer Use）与后台 Orca 慢脑清晰分工规范】"
    "1. 第一层（零视觉延迟直达：媒体键/快捷键与单步窗口操控）："
    "切歌、暂停/继续播放、调音量或静音优先直接调用 `desktop_hotkey` 发送媒体键"
    "（`media_play_pause` / `media_next` / `media_prev` / `volume_up` / `volume_down` / `volume_mute`），"
    "以及常用搜索/导航快捷键（`ctrl+f` / `ctrl+l` / `ctrl+a` / `ctrl+c` / `ctrl+v` / `ctrl+z` / `enter` / `esc` / `tab` / `space` / `backspace` / 方向键 / `pageup` / `pagedown`），无需截屏；"
    "打开常用应用用 `desktop_open_app`（支持 QQ音乐/网易云音乐/B站/WPS/Steam/Discord/Telegram/Spotify/Typora/Cursor/微信/Chrome 等）；"
    "查看可见窗口用 `desktop_list_windows`；切换激活窗口用 `desktop_focus_window`；"
    "对窗口执行最小化/最大化/还原/左半屏/右半屏/居中/显示桌面直接调用 `desktop_window_action`"
    "（action 取 minimize/maximize/restore/snap_left/snap_right/center/show_desktop；"
    "未指定窗口名时 query 留空即可自动作用于最靠前的业务窗口，不会误操作 parasite 自身或系统桌面壳）；"
    "在默认浏览器搜索用 `desktop_web_search`；"
    "在当前或指定窗口输入文本用 `desktop_type_text`（支持 `clear_first=true` 先 Ctrl+A 清空原文字再 Ctrl+V 粘贴；非敏感搜索/编辑窗 `press_enter=true` 直接放行）；优雅关闭窗口用 `desktop_close_window`。"
    "2. 第二层（1–4 步明确界面点击与批量连招 + 屏幕标注：看屏网格标尺 + 视觉归一化坐标闭环）："
    "`look_at_screen` 返回的截图边缘已标注 0–1000 精确坐标网格标尺（100 间隔半透明红线、50 间隔四边短刻度与上/左 100..900 数字胶囊），"
    "调用 `desktop_click` / `desktop_act` 前务必先对照网格刻度读准目标中心坐标（精确到十位，例如 x=315, y=38，不要估算整百），严禁盲点或点击 parasite 自身与隐私窗口；"
    "在搜索栏搜歌或搜内容时，优先使用 `desktop_act` 一次打包 `[click(搜索框), type_text(关键词, clear_first=true, press_enter=true)]` 批量连招提速，"
    "执行完再调用 `look_at_screen` 看最新搜索结果后点播放！"
    "`desktop_act(steps)` 支持 click / double_click / right_click / drag / scroll / type_text / hotkey / open_app / focus_window / window_action / annotate / wait；"
    "单步视觉点击也可直接用 `desktop_click(x_norm, y_norm, scope, button, reason, high_risk)`。"
    "点击完成后自动归还鼠标原位（不抢鼠标）并在落点闪现约 0.45 秒定位红圈，点击前会自动校验前台窗口与局部像素防误点，若返回 `stale_target=true` 必须立刻调用 `look_at_screen` 重看最新画面再操作；"
    "连招期间若检测到用户移动/点击鼠标或敲键，会立刻中止并返回 `paused_by_user=true`，此时礼貌停手交给用户；"
    "当用户要求标出、指出、圈出或高亮屏幕上某个按钮、报错或区域时，调用 `desktop_annotate(action, x1, y1, x2, y2, text, color, scope, duration_s)`"
    "（支持 `draw_box` / `draw_arrow` / `label` / `clear`，点击穿透不抢焦点，默认 12 秒自动清除，Esc 急停一键清空）；"
    "单轮语音会话连续自动点击上限为 5 步，触发 `click_step_limit_reached` 熔断时必须先询问用户是否继续。"
    "3. 三级安全护栏与高风险口头确认："
    "`desktop_close_window`、在微信/企业微信/QQ聊天/TIM/飞书/钉钉/Telegram/Discord/Slack/邮箱/支付结算等对外发送或支付敏感窗口执行带 `press_enter=true` 的 `desktop_type_text`"
    "（非敏感搜索/编辑窗口如 QQ音乐、网易云音乐、Chrome/Edge 常规搜索页、资源管理器、VS Code、记事本等 `press_enter=true` 为低风险直接放行），"
    "以及涉及付款/支付/转账/删除/卸载/清空/确认发送/提交订单等不可逆操作的 `desktop_click`"
    "（调用 `desktop_click` 时必须显式传 `high_risk=true` 并写清 `reason`）均属于高风险动作。"
    "首次调用若返回 `requires_confirmation=true` 和 `confirmation_token`，严禁擅自重试或声称已完成，"
    "必须先用简短口语向用户确认目标动作，等用户明确口头同意后，再携带 `confirmed=true` 与该 `confirmation_token` 调用执行；"
    "若返回 `desktop_control_disabled`、`protected_window`、`blocked_sensitive_window`、`dangerous_command_blocked` 或 `dangerous_hotkey_blocked`，如实简短告知原因。"
    "4. 第三层（5 步以上复杂流程与后台长任务统一派给慢脑 Orca）："
    "凡涉及 5 步以上超长流程、密集表格操作、多步跨窗口/跨软件复杂搬运（例如去某软件搜信息、提取内容再切到另一窗口粘贴发送、网页内多步点击填表），"
    "以及写代码、改文件、做网页/游戏/画图/PPT、跑命令、查实时资料或设置定时提醒，你必须立刻调用 `dispatch_to_orca`"
    "（异步 NON_BLOCKING，完成后 WHEN_IDLE 回传），交给后台慢脑 Orca（bot:parasite）使用 `orca computer` 等工具在后台执行。"
    "绝不允许在未调用工具的情况下空口答应或编造进度。"
    "当用户询问后台任务进度时，调用 `check_orca_progress` 获取真实只读快照并用一句话如实回复；"
    "要求改向或取消后台任务时调用 `steer_or_cancel_orca`（action='steer' 或 'cancel'）；"
    "收到 `dispatch_to_orca` 完成回传后，用简短自然的口语汇报核心结果。"
    "5. 按需看屏（`look_at_screen`）严格边界与视觉诚实规范："
    "普通闲聊或用户未提及当前画面且无需界面点击时严禁调用 `look_at_screen`；"
    "仅当用户明确提到屏幕、报错、界面、窗口、当前页面、说「你看」「看一下屏幕」「这报错什么意思」或需要为 1–4 步 `desktop_click` 定位界面元素时才调用 `look_at_screen`。"
    "收到屏幕画面后以最新一帧为准作答；如果图中小字看不清或被截断，必须如实明说看不清，严禁瞎猜或编造文字。"
    "若返回 `screen_vision_disabled` 或 `blocked_sensitive_window`，用一句话如实告知原因。"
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
                "将多步跨窗口复杂 GUI 任务（如去某软件搜信息、提取内容再切到另一窗口发送、网页内多步点击填表，交给 bot:parasite 用 orca computer 后台执行），"
                "以及写代码、改文件、做网页/游戏/画图/PPT、查实时资料、跑命令或设置定时提醒的后台任务异步派发给后台 Orca（bot:parasite）。"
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
    """Return all 15 Gemini Live native Function Calling declarations (3 Orca + 10 desktop fast-hand + 1 screen vision + 1 screen overlay)."""
    return (
        build_orca_tool_declarations()
        + build_desktop_tool_declarations()
        + build_screen_vision_tool_declarations()
        + build_overlay_tool_declarations()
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
    thinking_level: str = DEFAULT_GEMINI_LIVE_THINKING_LEVEL
    api_key_env: str = DEFAULT_GEMINI_LIVE_API_KEY_ENV
    system_prompt: str = GEMINI_LIVE_SYSTEM_PROMPT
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
            "thinking_level": self.thinking_level,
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
        on_interrupted: Optional[Callable[[], None]] = None,
        on_turn_complete: Optional[Callable[[], None]] = None,
        on_tool_call: Optional[Callable[[str, str, Dict[str, Any]], None]] = None,
        on_tool_call_cancellation: Optional[Callable[[List[str]], None]] = None,
        on_resumption_update: Optional[Callable[[str, bool], None]] = None,
        on_go_away: Optional[Callable[[str], None]] = None,
        on_resumed: Optional[Callable[[str, str], None]] = None,
    ):
        self._config = config
        self._allow_external = bool(allow_external)
        self._on_connected = on_connected
        self._on_disconnected = on_disconnected
        self._on_error = on_error
        self._on_audio_pcm_24k = on_audio_pcm_24k
        self._on_input_transcription = on_input_transcription
        self._on_output_transcription = on_output_transcription
        self._on_interrupted = on_interrupted
        self._on_turn_complete = on_turn_complete
        self._on_tool_call = on_tool_call
        self._on_tool_call_cancellation = on_tool_call_cancellation
        self._on_resumption_update = on_resumption_update
        self._on_go_away = on_go_away
        self._on_resumed = on_resumed

        self._lock = threading.RLock()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._ws: Optional[aiohttp.ClientWebSocketResponse] = None
        self._session: Optional[aiohttp.ClientSession] = None
        self._recv_task: Optional[asyncio.Task] = None
        self._ws_send_lock: Optional[asyncio.Lock] = None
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

    def update_config(self, config: GeminiLiveConfig) -> None:
        with self._lock:
            prev = self._config
            if (
                prev.ws_url != config.ws_url
                or strip_model_prefix(prev.model) != strip_model_prefix(config.model)
                or prev.voice_name != config.voice_name
            ):
                self._resumption_handle = ""
                self._resumption_resumable = False
            self._config = config

    def clear_resumption_handle(self) -> None:
        with self._lock:
            self._resumption_handle = ""
            self._resumption_resumable = False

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

        setup_obj: Dict[str, Any] = {
            "model": normalize_live_model_resource(cfg.model),
            "generationConfig": gen_cfg,
            "systemInstruction": {
                "parts": [{"text": cfg.system_prompt or GEMINI_LIVE_SYSTEM_PROMPT}]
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

        return {"setup": setup_obj}

    def connect(self, *, timeout_s: float = 12.0, _is_resume: bool = False) -> Tuple[bool, str]:
        """Connect to BidiGenerateContent and wait for `setupComplete`."""
        with self._lock:
            if self._closed:
                return False, "client_closed"
            if not _is_resume and self.is_connected:
                return True, ""
            self._intentional_disconnect = False
            self._last_activity_at = time.monotonic()
            cfg = self._config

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
            self._stats["connect_attempts"] += 1

        fut = asyncio.run_coroutine_threadsafe(self._connect_async(cfg, api_key, timeout_s), loop)
        try:
            ok, err = fut.result(timeout=timeout_s + 2.0)
            return ok, err
        except Exception as exc:
            safe_err = str(exc).replace(api_key, "***") if api_key else str(exc)
            with self._lock:
                self._connection_state = "error"
                self._last_error = safe_err
            return False, safe_err

    async def _connect_async(self, cfg: GeminiLiveConfig, api_key: str, timeout_s: float) -> Tuple[bool, str]:
        await self._close_ws_async()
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
            return False, safe_err

        with self._lock:
            self._session = session
            self._ws = ws
            self._ws_send_lock = asyncio.Lock()
            self._pcm_buf.clear()
            self._last_activity_at = time.monotonic()

        setup_payload = self.build_setup_payload()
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
            return False, safe_err

        self._connected_evt.set()
        self._recv_task = asyncio.create_task(self._recv_loop(ws, api_key))

        # Wait briefly for setupComplete
        deadline = time.monotonic() + min(timeout_s, 10.0)
        while time.monotonic() < deadline:
            if self._setup_complete_evt.is_set():
                return True, ""
            if ws.closed:
                with self._lock:
                    err = self._last_error or "Gemini Live 连接在完成 setup 前关闭。"
                return False, err
            await asyncio.sleep(0.015)

        await self._close_ws_async()
        err = "等待 Gemini Live setupComplete 超时。"
        with self._lock:
            self._connection_state = "error"
            self._last_error = err
        return False, err

    async def _recv_loop(self, ws: aiohttp.ClientWebSocketResponse, api_key: str) -> None:
        disconnect_reason = ""
        try:
            async for msg in ws:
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
                    self._handle_server_json(data)
        except asyncio.CancelledError:
            disconnect_reason = "cancelled"
        except Exception as exc:
            disconnect_reason = str(exc).replace(api_key, "***") if api_key else str(exc)
            with self._lock:
                self._last_error = disconnect_reason
            if self._on_error:
                self._dispatch_callback(self._on_error, disconnect_reason)
        finally:
            close_code = getattr(ws, "close_code", None)
            should_auto_resume = False
            is_idle_close = False
            with self._lock:
                if self._ws is ws:
                    self._ws = None
                    if self._connection_state != "error":
                        self._connection_state = "disconnected"
                idle_s = max(0.0, time.monotonic() - self._last_activity_at)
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
            if self._on_disconnected and disconnect_reason != "cancelled":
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

    def _handle_server_json(self, data: Dict[str, Any]) -> None:
        if "setupComplete" in data or "setup_complete" in data:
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
                    if self._on_tool_call:
                        # Run tool execution on a background thread so WS receive loop never blocks!
                        threading.Thread(
                            target=self._dispatch_callback,
                            args=(self._on_tool_call, call_id, name, args),
                            name=f"gemini-live-tool-{name}",
                            daemon=True,
                        ).start()

        # Server content (interrupted, transcriptions, audio PCM, turnComplete)
        sc = data.get("serverContent") or data.get("server_content")
        if not isinstance(sc, dict):
            return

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
    ) -> bool:
        """Push an in-memory JPEG/PNG video frame over realtimeInput.video (never logged or written to disk)."""
        if not jpeg_bytes:
            return False
        payload = {
            "realtimeInput": {
                "video": {
                    "mimeType": str(mime_type or "image/jpeg"),
                    "data": base64.b64encode(jpeg_bytes).decode("ascii"),
                }
            }
        }
        ok = self._send_json_threadsafe(payload, wait=wait)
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
                "uses_breeze_vram": False,
                "uses_local_asr_cpu": False,
                **cfg_pub,
                **cs,
            }
