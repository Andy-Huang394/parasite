"""Three-Tier Dual-Brain Voice Orchestrator for parasite v22.

Architecture:
  Tier 1 — Independent Typed Decision Router (`decision_router.py`):
    - Classifies utterances into `chitchat_fast` / `execute_orca` / `needs_confirm` /
      `progress_query` / `steer_modify` / `cancel_task` before the Fast Brain runs.
    - Switchable backends: `rules` (default zero-dep ms rules), `ollama_d1_omni` (pure CPU
      `num_gpu=0`, 800ms timeout auto-fallback), `jev_compat` (reserved cloud endpoint).
  Tier 2 — Fast Brain with Primary -> Fallback Auto-Failover (`chat_backends.py`):
    - Primary Fast Brain (recommended template: `gemini_native` / `gemini-3.5-flash-lite` /
      `thinking=minimal` with HTTP Keep-Alive & silent background warmup).
    - Fallback Fast Brain (e.g. `openai_compat` / `glm-5.3-flash` / `reasoning_effort=low`).
    - Seamless automatic failover on timeout, connection error, HTTP 429, or HTTP 5xx.
    - Graceful fallback to Single-Brain Orca when neither fast brain is configured or both fail.
  Tier 3 — Slow Brain (Orca Bot/Session such as `bot:parasite`):
    - Runs asynchronously in a non-blocking background lane with SharedContextLedger,
      progress observer, `--now` steer, cancel silent discard, and WHEN_IDLE etiquette.

Security guarantees:
  - Plaintext API keys are NEVER written to disk or repository files and NEVER returned
    by `/api/status`, `/api/dual_brain`, `/api/decision_router`, or telemetry.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import http.client
import json
import os
from pathlib import Path
import re
import socket
import sys
import threading
import time
from typing import Any, Callable, Deque, Dict, Iterator, List, Optional, Tuple
from urllib.parse import urlsplit

sys.dont_write_bytecode = True

from agent_command_policy import sanitize_for_speech  # noqa: E402
from chat_backends import (  # noqa: E402
    AbortToken,
    DEFAULT_GEMINI_BASE_URL,
    DEFAULT_GEMINI_MODEL,
    DEFAULT_GEMINI_THINKING_LEVEL,
    GeminiNativeChatBackend,
    GeminiNativeConfig,
    HTTPStatusError,
    KeepAliveHTTPPool,
    OllamaChatBackend,
    OllamaConfig,
    OpenAICompatChatBackend,
    OpenAICompatConfig,
    RequestAbortedError,
    is_loopback_host,
    parse_optional_bool,
    parse_optional_nonneg_int,
    validate_http_base_url,
    validate_reasoning_effort,
    validate_thinking_level,
)
from decision_router import (  # noqa: E402
    DecisionRouter,
    EXECUTION_ACK_TEMPLATES,
    classify_rules_decision,
)

SUPPORTED_FAST_BACKENDS: Tuple[str, ...] = ("gemini_native", "openai_compat", "ollama")
DEFAULT_FAST_BACKEND = "openai_compat"
DEFAULT_API_KEY_ENV = "OPENAI_API_KEY"
DEFAULT_FALLBACK_FAST_BACKEND = "openai_compat"
DEFAULT_FALLBACK_API_KEY_ENV = "ZHIPU_API_KEY"
DEFAULT_ACK_TIMEOUT_S = 0.5
DEFAULT_FAST_TIMEOUT_S = 35.0
DEFAULT_FALLBACK_TIMEOUT_S = 25.0
MAX_LEDGER_TURNS = 6

RECOMMENDED_FAST_TEMPLATES: Dict[str, Dict[str, Any]] = {
    "primary": {
        "fast_backend": "gemini_native",
        "base_url": DEFAULT_GEMINI_BASE_URL,
        "model": DEFAULT_GEMINI_MODEL,
        "thinking_level": DEFAULT_GEMINI_THINKING_LEVEL,
        "thinking_budget": None,
        "api_key_env": "GEMINI_API_KEY",
    },
    "fallback": {
        "fast_backend": "openai_compat",
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "model": "glm-5.3-flash",
        "reasoning_effort": "low",
        "enable_thinking": None,
        "api_key_env": "ZHIPU_API_KEY",
    },
    "fallback_bailian_qwen": {
        "fast_backend": "openai_compat",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "model": "qwen3.8-flash",
        "reasoning_effort": "",
        "enable_thinking": False,
        "api_key_env": "DASHSCOPE_API_KEY",
    },
}

_ENV_VAR_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")

DISPATCH_ORCA_MARKER = "[DISPATCH_ORCA]"
_DISPATCH_ORCA_RE = re.compile(r"\[\s*DISPATCH_ORCA\s*\]", re.I)
_DISPATCH_ORCA_CANON = "[DISPATCH_ORCA]"
DISPATCH_ORCA_FALLBACK_ACK = "好的，我这就交给后台帮你处理，做好了告诉你。"


def strip_dispatch_orca_marker(text: str) -> Tuple[str, bool]:
    """Strip `[DISPATCH_ORCA]` markers from fast-brain output; return `(cleaned, detected)`."""
    raw = text or ""
    if not raw:
        return "", False
    detected = bool(_DISPATCH_ORCA_RE.search(raw))
    if not detected:
        return raw, False
    cleaned = _DISPATCH_ORCA_RE.sub("", raw)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned).strip()
    return cleaned, True


class DispatchMarkerStreamFilter:
    """Streaming-safe interceptor that strips `[DISPATCH_ORCA]` across chunk boundaries.

    Guarantees `[DISPATCH_ORCA]` is NEVER emitted to Breeze TTS or displayed to the user,
    while signaling `triggered = True` immediately upon detection so the backend can
    dispatch the real background Orca task asynchronously.
    """

    def __init__(self) -> None:
        self._buf: str = ""
        self.triggered: bool = False

    @staticmethod
    def _pending_prefix_len(text: str) -> int:
        idx = text.rfind("[")
        if idx == -1:
            return 0
        tail = text[idx:]
        if "]" in tail:
            return 0
        # Allow optional whitespace right after `[` or before `]`
        compact = re.sub(r"\s+", "", tail).upper()
        if len(compact) <= len(_DISPATCH_ORCA_CANON) and _DISPATCH_ORCA_CANON.startswith(compact):
            return len(tail)
        return 0

    def feed(self, delta: str) -> str:
        if not delta:
            return ""
        combined = self._buf + delta
        if _DISPATCH_ORCA_RE.search(combined):
            self.triggered = True
            combined = _DISPATCH_ORCA_RE.sub("", combined)
        hold = self._pending_prefix_len(combined)
        if hold > 0:
            self._buf = combined[-hold:]
            return combined[:-hold]
        self._buf = ""
        return combined

    def flush(self) -> str:
        rem = self._buf
        self._buf = ""
        if not rem:
            return ""
        if _DISPATCH_ORCA_RE.search(rem):
            self.triggered = True
            rem = _DISPATCH_ORCA_RE.sub("", rem)
        return rem


FAST_BRAIN_SYSTEM_PROMPT = (
    "你是一个自然、简短、口语化的中文实时语音助手（快脑）。"
    "请直接开口给出核心回答，严禁在开头机械堆砌「嗯，我想想」「嗯，让我想想」「让我想想」「好的，让我想想」等无意义思考口头禅或拖延垫话。"
    "请直接用纯文本简洁回答，不使用 Markdown 符号、表格或代码块，便于语音合成直接朗读。"
    "一般 1 到 3 句话讲清核心即可。"
    "【执行能力边界与真派活协议】你（快脑）没有任何工具与执行能力，不能写代码、做游戏、做网页、写HTML、画图、建表格、做视频、做PPT、写文档、设提醒、查实时信息或操作电脑。"
    "严禁空口答应或声称「后台正在写」「我已经帮你开始做」「已经设好提醒」。"
    "凡用户要求你写、做、画、建、生成、开发、实现、制作、查任何东西而误入快脑时，你必须简短回复一句表示转交后台，并在回复末尾附带 [DISPATCH_ORCA]（后端会自动拦截剥离并真正派给后台 bot:parasite 执行，严禁向用户解释或念出该标记）。"
)

NO_ACTIVE_BG_TASK_CONSTRAINT = (
    "[系统事实约束·后台空闲] 当前后台无任何运行中任务，严禁编造后台正在处理、正在写代码或已经开始执行任务。"
    "若用户要求写、做、画、建、生成、开发、查任何实际任务，必须在回复末尾附带 [DISPATCH_ORCA] 触发真实后台派活。"
)

FAST_ACK_SYSTEM_PROMPT = (
    "你是实时语音助手。用户刚刚下达了一个需要后台工具执行的任务。"
    "请用极简、自然、口语化的中文只回一句话（8到18个字）表示收到并已交给后台处理，"
    "严禁开头加「嗯，我想想」「嗯，让我想想」等思考口头禅，绝不空口答应自己已经设好提醒或完成任务，不要展开解释，不要用 Markdown。"
)

STEER_ACK_TEMPLATE = "收到，已经帮你实时调整需求，继续在后台处理。"
CANCEL_ACK_TEMPLATE = "好的，后台任务已经取消，晚到的结果不会打扰你。"


class FastBrainUnavailableError(RuntimeError):
    """Raised when all configured fast brains (primary + fallback) fail before yielding audio."""

    def __init__(
        self,
        message: str,
        *,
        primary_error: str = "",
        fallback_error: str = "",
        failover_attempted: bool = False,
    ):
        super().__init__(message)
        self.primary_error = str(primary_error or "")
        self.fallback_error = str(fallback_error or "")
        self.failover_attempted = bool(failover_attempted)


def local_dual_brain_config_path() -> Optional[Path]:
    root = os.environ.get("LOCALAPPDATA")
    return Path(root) / "Orca Voice Companion" / "dual-brain.json" if root else None


def validate_env_var_name(name: str) -> str:
    clean = (name or "").strip()
    if not clean:
        return ""
    if not _ENV_VAR_NAME_RE.fullmatch(clean):
        raise ValueError(
            "密钥环境变量名仅支持字母、数字与下划线（如 GEMINI_API_KEY / OPENAI_API_KEY）；严禁在此粘贴明文密钥。"
        )
    return clean


def _is_failover_eligible_error(exc: BaseException) -> Tuple[bool, str, Optional[int]]:
    """Return `(eligible, reason_code, status_code)` for automatic primary -> fallback failover."""
    if isinstance(exc, RequestAbortedError):
        return False, "aborted", None
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return True, "timeout", None
    if isinstance(exc, HTTPStatusError):
        sc = int(exc.status_code)
        if sc == 429:
            return True, "http_429", sc
        if 500 <= sc < 600:
            return True, f"http_{sc}", sc
        return False, f"http_{sc}", sc
    if isinstance(exc, (ConnectionError, OSError, http.client.HTTPException)):
        return True, "connection_error", None
    msg = str(exc).lower()
    if "timed out" in msg or "timeout" in msg:
        return True, "timeout", None
    if "http 429" in msg:
        return True, "http_429", 429
    if re.search(r"http 5\d\d", msg):
        return True, "http_5xx", 500
    return False, "runtime_error", None


# ── Backward-compatible v20 Route & Interrupt Helpers (backed by decision_router rules) ──

def classify_dual_brain_route(text: str) -> Dict[str, Any]:
    """Classify a user utterance into `execute` vs `text_only` (v20-compatible wrapper)."""
    dec = classify_rules_decision(text, has_active_bg_task=False)
    route_class = "execute" if dec["label"] in ("execute_orca", "needs_confirm") else "text_only"
    return {
        "route_class": route_class,
        "label": dec["label"],
        "sub_intent": dec["sub_intent"],
        "reason": dec["reason"],
        "ack_template": dec["ack_template"] or (EXECUTION_ACK_TEMPLATES["execute"] if route_class == "execute" else ""),
    }


def classify_background_interrupt(text: str, *, has_active_bg_task: bool = True) -> Dict[str, Any]:
    """Classify a mid-task user utterance while a background Orca task is running (v20-compatible wrapper)."""
    if not has_active_bg_task:
        return {
            "category": "normal",
            "disturb_background": False,
            "should_steer_now": False,
            "should_cancel_bg": False,
            "reason": "no_active_bg_task",
        }
    dec = classify_rules_decision(text, has_active_bg_task=True)
    if dec["sub_intent"] == "empty":
        return {
            "category": "empty",
            "disturb_background": False,
            "should_steer_now": False,
            "should_cancel_bg": False,
            "reason": "empty_text",
        }
    lbl = dec["label"]
    cat_map = {
        "cancel_task": "cancel_task",
        "progress_query": "progress_query",
        "steer_modify": "steer_modify",
        "needs_confirm": "steer_modify",
        "execute_orca": "steer_modify",
        "chitchat_fast": "chitchat_or_qa",
    }
    return {
        "category": cat_map.get(lbl, "chitchat_or_qa"),
        "label": lbl,
        "disturb_background": bool(dec["disturb_background"]),
        "should_steer_now": bool(dec["should_steer_now"]),
        "should_cancel_bg": bool(dec["should_cancel_bg"]),
        "reason": dec["reason"],
    }


# ── Shared Short-Term Context Ledger (Last 6 Turns + Active openCommitment) ──

def _compact_summary(text: str, max_chars: int) -> str:
    clean = re.sub(r"\s+", " ", (text or "").strip())
    if len(clean) <= max_chars:
        return clean
    return clean[: max(1, max_chars - 1)].rstrip() + "…"


@dataclass
class LedgerTurn:
    turn_id: int
    timestamp_ms: int
    brain: str
    route_class: str
    user_summary: str
    assistant_summary: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "turn_id": self.turn_id,
            "timestamp_ms": self.timestamp_ms,
            "brain": self.brain,
            "route_class": self.route_class,
            "user_summary": self.user_summary,
            "assistant_summary": self.assistant_summary,
        }


class SharedContextLedger:
    """Thread-safe shared short-term memory between Fast Brain and Background Orca.

    Stores:
      - Rolling last `max_turns` (default 6) concise turn summaries.
      - Active (or most recent) background task `openCommitment`.
    """

    def __init__(self, *, max_turns: int = MAX_LEDGER_TURNS):
        self._lock = threading.RLock()
        self.max_turns = max(1, int(max_turns))
        self._seq: int = 0
        self._turns: Deque[LedgerTurn] = deque(maxlen=self.max_turns)
        self._open_commitment: Optional[Dict[str, Any]] = None

    @staticmethod
    def _now_ms() -> int:
        return int(time.time() * 1000)

    def record_turn(
        self,
        *,
        brain: str,
        route_class: str,
        user_text: str,
        assistant_text: str,
    ) -> Dict[str, Any]:
        with self._lock:
            self._seq += 1
            entry = LedgerTurn(
                turn_id=self._seq,
                timestamp_ms=self._now_ms(),
                brain=str(brain or "unknown"),
                route_class=str(route_class or "text_only"),
                user_summary=_compact_summary(user_text, 120),
                assistant_summary=_compact_summary(assistant_text, 160),
            )
            self._turns.append(entry)
            return entry.to_dict()

    def set_open_commitment(
        self,
        *,
        task_id: str,
        user_request: str,
        target_label: str,
        session_id: str,
        sub_intent: str = "",
    ) -> Dict[str, Any]:
        now_ms = self._now_ms()
        with self._lock:
            self._open_commitment = {
                "task_id": str(task_id),
                "user_request": _compact_summary(user_request, 160),
                "target_label": str(target_label or "Orca"),
                "session_id": str(session_id or ""),
                "sub_intent": str(sub_intent or ""),
                "status": "running",
                "current_stage_label": "",
                "steers": [],
                "result_summary": "",
                "started_at_ms": now_ms,
                "updated_at_ms": now_ms,
            }
            return dict(self._open_commitment)

    def update_open_commitment(
        self,
        task_id: str,
        *,
        status: Optional[str] = None,
        stage_label: Optional[str] = None,
        steer_note: Optional[str] = None,
        result_summary: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        with self._lock:
            oc = self._open_commitment
            if oc is None or oc.get("task_id") != task_id:
                return None
            if status is not None:
                oc["status"] = str(status)
            if stage_label is not None:
                oc["current_stage_label"] = str(stage_label)
            if steer_note:
                steers = list(oc.get("steers") or [])
                steers.append(_compact_summary(steer_note, 100))
                oc["steers"] = steers[-4:]
            if result_summary is not None:
                oc["result_summary"] = _compact_summary(result_summary, 180)
            oc["updated_at_ms"] = self._now_ms()
            return dict(oc)

    def get_active_commitment(self) -> Optional[Dict[str, Any]]:
        with self._lock:
            oc = self._open_commitment
            if oc is not None and oc.get("status") in ("running", "steered", "waiting_idle"):
                return dict(oc)
            return None

    def build_fast_brain_messages(
        self,
        user_text: str,
        *,
        system_prompt: str = FAST_BRAIN_SYSTEM_PROMPT,
        has_active_bg_task: Optional[bool] = None,
    ) -> List[Dict[str, str]]:
        """Compose chat messages carrying recent 6 turns + active openCommitment (or explicit idle anti-hallucination guard)."""
        with self._lock:
            recent = list(self._turns)
            oc = self.get_active_commitment()

        effective_oc = oc if (has_active_bg_task is None or has_active_bg_task) else None

        sys_parts: List[str] = [system_prompt.strip() or FAST_BRAIN_SYSTEM_PROMPT]
        if effective_oc is not None:
            stage = f"（当前阶段：{effective_oc['current_stage_label']}）" if effective_oc.get("current_stage_label") else ""
            steers_txt = f"；已补充要求：{' / '.join(effective_oc['steers'])}" if effective_oc.get("steers") else ""
            sys_parts.append(
                f"[共享短期账本·活跃后台任务] 后台 {effective_oc['target_label']} 正在处理用户任务"
                f"「{effective_oc['user_request']}」{stage}{steers_txt}。"
                "你只负责前台直接简短回答用户当前这句话，不要假装自己已经完成了后台任务。"
            )
        else:
            sys_parts.append(NO_ACTIVE_BG_TASK_CONSTRAINT)
        if recent:
            lines = ["[共享短期账本·最近对话摘要]"]
            for t in recent:
                lines.append(f"- [{t.brain}] 用户：{t.user_summary} -> 助手：{t.assistant_summary}")
            sys_parts.append("\n".join(lines))

        messages: List[Dict[str, str]] = [{"role": "system", "content": "\n\n".join(sys_parts)}]
        for t in recent:
            if t.user_summary:
                messages.append({"role": "user", "content": t.user_summary})
            if t.assistant_summary:
                messages.append({"role": "assistant", "content": t.assistant_summary})
        messages.append({"role": "user", "content": user_text})
        return messages

    def format_prompt_for_orca(self, user_text: str) -> str:
        """Enrich an Orca execution prompt with concise recent shared-ledger context when present."""
        with self._lock:
            recent = list(self._turns)
            oc = self.get_active_commitment()

        if not recent and oc is None:
            return user_text

        header_lines: List[str] = ["[共享短期上下文账本]"]
        if recent:
            for t in recent[-self.max_turns :]:
                header_lines.append(f"- ({t.brain}) 用户：{t.user_summary} | 助手：{t.assistant_summary}")
        if oc is not None:
            header_lines.append(f"- 当前进行中的承诺任务：{oc['user_request']}（状态：{oc['status']}）")
        header_lines.append("[当前用户指令]")
        header_lines.append(user_text)
        return "\n".join(header_lines)

    def clear(self) -> None:
        with self._lock:
            self._turns.clear()
            self._open_commitment = None

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "max_turns": self.max_turns,
                "turn_count": len(self._turns),
                "recent_turns": [t.to_dict() for t in self._turns],
                "open_commitment": dict(self._open_commitment) if self._open_commitment else None,
            }


# ── Dual-Brain Configuration (Primary + Fallback) & Manager ──

@dataclass
class FallbackFastBrainConfig:
    enabled: bool = True
    fast_backend: str = DEFAULT_FALLBACK_FAST_BACKEND
    base_url: str = ""
    model: str = ""
    api_key_env: str = DEFAULT_FALLBACK_API_KEY_ENV
    thinking_level: str = DEFAULT_GEMINI_THINKING_LEVEL
    thinking_budget: Optional[int] = None
    reasoning_effort: str = "low"
    enable_thinking: Optional[bool] = None
    timeout_s: float = DEFAULT_FALLBACK_TIMEOUT_S
    # Volatile in-memory API key only (NEVER persisted to disk or exposed in snapshots)
    runtime_api_key: str = field(default="", repr=False)

    @classmethod
    def from_env(cls) -> "FallbackFastBrainConfig":
        raw_enabled = os.environ.get("PARASITE_FALLBACK_FAST_BRAIN_ENABLED", "1").strip().lower()
        enabled = raw_enabled not in ("0", "false", "no", "off")
        fb = os.environ.get("PARASITE_FALLBACK_FAST_BRAIN_BACKEND", DEFAULT_FALLBACK_FAST_BACKEND).strip().lower()
        if fb not in SUPPORTED_FAST_BACKENDS:
            fb = DEFAULT_FALLBACK_FAST_BACKEND
        base_url = os.environ.get("PARASITE_FALLBACK_FAST_BRAIN_BASE_URL", "").strip().rstrip("/")
        if base_url:
            try:
                base_url = validate_http_base_url(base_url, field_name="fallback.base_url")
            except ValueError:
                base_url = ""
        model = os.environ.get("PARASITE_FALLBACK_FAST_BRAIN_MODEL", "").strip()[:120]
        raw_env = os.environ.get("PARASITE_FALLBACK_FAST_BRAIN_API_KEY_ENV", DEFAULT_FALLBACK_API_KEY_ENV).strip()
        try:
            api_key_env = validate_env_var_name(raw_env) or DEFAULT_FALLBACK_API_KEY_ENV
        except ValueError:
            api_key_env = DEFAULT_FALLBACK_API_KEY_ENV
        try:
            effort = validate_reasoning_effort(
                os.environ.get("PARASITE_FALLBACK_FAST_BRAIN_REASONING_EFFORT", "low"),
                default="low",
            )
        except ValueError:
            effort = "low"
        try:
            enable_thinking = parse_optional_bool(os.environ.get("PARASITE_FALLBACK_FAST_BRAIN_ENABLE_THINKING"))
        except ValueError:
            enable_thinking = None
        try:
            t_level = validate_thinking_level(
                os.environ.get("PARASITE_FALLBACK_FAST_BRAIN_THINKING_LEVEL", DEFAULT_GEMINI_THINKING_LEVEL),
                default=DEFAULT_GEMINI_THINKING_LEVEL,
            )
        except ValueError:
            t_level = DEFAULT_GEMINI_THINKING_LEVEL
        try:
            t_budget = parse_optional_nonneg_int(os.environ.get("PARASITE_FALLBACK_FAST_BRAIN_THINKING_BUDGET"))
        except ValueError:
            t_budget = None
        return cls(
            enabled=enabled,
            fast_backend=fb,
            base_url=base_url,
            model=model,
            api_key_env=api_key_env,
            thinking_level=t_level,
            thinking_budget=t_budget,
            reasoning_effort=effort,
            enable_thinking=enable_thinking,
        )

    def effective_model(self) -> str:
        if self.model.strip():
            return self.model.strip()
        if self.fast_backend == "gemini_native":
            return DEFAULT_GEMINI_MODEL
        if self.fast_backend == "ollama":
            return "qwen3.5:4b"
        return "glm-5.3-flash"

    def is_configured(self) -> bool:
        if not self.enabled or not self.base_url.strip():
            return False
        try:
            validate_http_base_url(self.base_url, field_name="fallback.base_url")
            return True
        except ValueError:
            return False

    def resolve_api_key(self) -> Tuple[str, str]:
        if self.runtime_api_key:
            return self.runtime_api_key, "runtime"
        if self.api_key_env:
            val = os.environ.get(self.api_key_env, "").strip()
            if val:
                return val, f"env:{self.api_key_env}"
        fallbacks = (
            ("PARASITE_FALLBACK_FAST_BRAIN_API_KEY", "GEMINI_API_KEY")
            if self.fast_backend == "gemini_native"
            else ("PARASITE_FALLBACK_FAST_BRAIN_API_KEY", "ZHIPU_API_KEY", "OPENAI_API_KEY")
        )
        for env_name in fallbacks:
            val = os.environ.get(env_name, "").strip()
            if val:
                return val, f"env:{env_name}"
        return "", "none"

    def to_persisted_dict(self) -> Dict[str, Any]:
        return {
            "enabled": self.enabled,
            "fast_backend": self.fast_backend,
            "base_url": self.base_url,
            "model": self.model,
            "api_key_env": self.api_key_env,
            "thinking_level": self.thinking_level,
            "thinking_budget": self.thinking_budget,
            "reasoning_effort": self.reasoning_effort,
            "enable_thinking": self.enable_thinking,
            "timeout_s": self.timeout_s,
        }

    def public_dict(self) -> Dict[str, Any]:
        key, source = self.resolve_api_key()
        configured = self.is_configured()
        return {
            "enabled": self.enabled,
            "fast_backend": self.fast_backend,
            "base_url": self.base_url,
            "model": self.model,
            "effective_model": self.effective_model(),
            "api_key_env": self.api_key_env,
            "thinking_level": self.thinking_level,
            "thinking_budget": self.thinking_budget,
            "reasoning_effort": self.reasoning_effort,
            "enable_thinking": self.enable_thinking,
            "has_api_key": bool(key),
            "api_key_source": source,
            "configured": configured,
            "local_only": bool(configured and is_loopback_host(urlsplit(self.base_url).hostname)),
            "timeout_s": self.timeout_s,
            "plaintext_secret_persisted": False,
        }


@dataclass
class DualBrainConfig:
    enabled: bool = False
    fast_backend: str = DEFAULT_FAST_BACKEND
    base_url: str = ""
    model: str = ""
    api_key_env: str = DEFAULT_API_KEY_ENV
    thinking_level: str = DEFAULT_GEMINI_THINKING_LEVEL
    thinking_budget: Optional[int] = None
    reasoning_effort: str = ""
    enable_thinking: Optional[bool] = None
    system_prompt: str = FAST_BRAIN_SYSTEM_PROMPT
    ack_timeout_s: float = DEFAULT_ACK_TIMEOUT_S
    timeout_s: float = DEFAULT_FAST_TIMEOUT_S
    # Volatile in-memory API key only (NEVER persisted to disk or exposed in snapshots)
    runtime_api_key: str = field(default="", repr=False)
    fallback: FallbackFastBrainConfig = field(default_factory=FallbackFastBrainConfig.from_env)

    @classmethod
    def from_env(cls) -> "DualBrainConfig":
        raw_enabled = os.environ.get("PARASITE_DUAL_BRAIN", "").strip().lower()
        enabled = raw_enabled in ("1", "true", "yes", "on")
        fast_backend = os.environ.get("PARASITE_FAST_BRAIN_BACKEND", "").strip().lower()
        if fast_backend not in SUPPORTED_FAST_BACKENDS:
            fast_backend = DEFAULT_FAST_BACKEND
        base_url = os.environ.get("PARASITE_FAST_BRAIN_BASE_URL", "").strip().rstrip("/")
        if base_url:
            try:
                base_url = validate_http_base_url(base_url, field_name="dual_brain.base_url")
            except ValueError:
                base_url = ""
        model = os.environ.get("PARASITE_FAST_BRAIN_MODEL", "").strip()[:120]
        default_env_name = "GEMINI_API_KEY" if fast_backend == "gemini_native" else DEFAULT_API_KEY_ENV
        raw_env_name = os.environ.get("PARASITE_FAST_BRAIN_API_KEY_ENV", default_env_name).strip()
        try:
            api_key_env = validate_env_var_name(raw_env_name) or default_env_name
        except ValueError:
            api_key_env = default_env_name
        try:
            t_level = validate_thinking_level(
                os.environ.get("PARASITE_FAST_BRAIN_THINKING_LEVEL", DEFAULT_GEMINI_THINKING_LEVEL),
                default=DEFAULT_GEMINI_THINKING_LEVEL,
            )
        except ValueError:
            t_level = DEFAULT_GEMINI_THINKING_LEVEL
        try:
            t_budget = parse_optional_nonneg_int(os.environ.get("PARASITE_FAST_BRAIN_THINKING_BUDGET"))
        except ValueError:
            t_budget = None
        try:
            effort = validate_reasoning_effort(os.environ.get("PARASITE_FAST_BRAIN_REASONING_EFFORT", ""))
        except ValueError:
            effort = ""
        try:
            enable_thinking = parse_optional_bool(os.environ.get("PARASITE_FAST_BRAIN_ENABLE_THINKING"))
        except ValueError:
            enable_thinking = None
        try:
            ack_timeout = float(os.environ.get("PARASITE_DUAL_BRAIN_ACK_TIMEOUT_S", str(DEFAULT_ACK_TIMEOUT_S)))
            ack_timeout = max(0.05, min(2.0, ack_timeout))
        except ValueError:
            ack_timeout = DEFAULT_ACK_TIMEOUT_S
        return cls(
            enabled=enabled,
            fast_backend=fast_backend,
            base_url=base_url,
            model=model,
            api_key_env=api_key_env,
            thinking_level=t_level,
            thinking_budget=t_budget,
            reasoning_effort=effort,
            enable_thinking=enable_thinking,
            ack_timeout_s=ack_timeout,
            fallback=FallbackFastBrainConfig.from_env(),
        )

    def effective_model(self) -> str:
        if self.model.strip():
            return self.model.strip()
        if self.fast_backend == "gemini_native":
            return DEFAULT_GEMINI_MODEL
        if self.fast_backend == "ollama":
            return "qwen3.5:4b"
        return "gpt-4o-mini"

    def is_primary_configured(self) -> bool:
        if not self.base_url.strip():
            return False
        try:
            validate_http_base_url(self.base_url, field_name="dual_brain.base_url")
            return True
        except ValueError:
            return False

    def is_fast_endpoint_configured(self) -> bool:
        return self.is_primary_configured() or self.fallback.is_configured()

    def resolve_api_key(self) -> Tuple[str, str]:
        """Return (key, source) without ever exposing the key value in public metadata."""
        if self.runtime_api_key:
            return self.runtime_api_key, "runtime"
        if self.api_key_env:
            val = os.environ.get(self.api_key_env, "").strip()
            if val:
                return val, f"env:{self.api_key_env}"
        fallbacks = (
            ("PARASITE_GEMINI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "PARASITE_FAST_BRAIN_API_KEY")
            if self.fast_backend == "gemini_native"
            else ("PARASITE_FAST_BRAIN_API_KEY", "OPENAI_API_KEY")
        )
        for fallback_env in fallbacks:
            val = os.environ.get(fallback_env, "").strip()
            if val:
                return val, f"env:{fallback_env}"
        return "", "none"

    def public_dict(self) -> Dict[str, Any]:
        key, source = self.resolve_api_key()
        primary_cfg = self.is_primary_configured()
        any_cfg = self.is_fast_endpoint_configured()
        return {
            "enabled": self.enabled,
            "fast_backend": self.fast_backend,
            "fast_backends_supported": list(SUPPORTED_FAST_BACKENDS),
            "base_url": self.base_url,
            "model": self.model,
            "effective_model": self.effective_model(),
            "api_key_env": self.api_key_env,
            "thinking_level": self.thinking_level,
            "thinking_budget": self.thinking_budget,
            "reasoning_effort": self.reasoning_effort,
            "enable_thinking": self.enable_thinking,
            "has_api_key": bool(key),
            "api_key_source": source,
            "primary_endpoint_configured": primary_cfg,
            "fast_endpoint_configured": any_cfg,
            "fast_endpoint_local_only": bool(primary_cfg and is_loopback_host(urlsplit(self.base_url).hostname)),
            "ack_timeout_s": self.ack_timeout_s,
            "timeout_s": self.timeout_s,
            "fallback": self.fallback.public_dict(),
            "failover_ready": self.fallback.is_configured(),
            "recommended_templates": RECOMMENDED_FAST_TEMPLATES,
            "plaintext_secret_persisted": False,
        }


class DualBrainManager:
    """Thread-safe Three-Tier Dual-Brain config, DecisionRouter, Fast-Brain Failover & Ledger manager."""

    def __init__(self, *, config_path: Optional[Path] = None, allow_external_warmup: bool = True):
        self._lock = threading.RLock()
        self.config_path = Path(config_path) if config_path is not None else None
        self._allow_external_warmup = bool(allow_external_warmup)
        self.config = DualBrainConfig.from_env()
        self.decision_router = DecisionRouter()
        self.ledger = SharedContextLedger(max_turns=MAX_LEDGER_TURNS)
        self._primary_pool = KeepAliveHTTPPool()
        self._fallback_pool = KeepAliveHTTPPool()
        self._primary_warmup_state: Dict[str, Any] = {
            "warmed_up": False,
            "warmup_in_progress": False,
            "warmup_ms": None,
            "warmup_at_ms": None,
            "warmup_count": 0,
            "warmup_status": "idle",
            "warmup_error": "",
        }
        self._last_fast_slot_used: str = ""
        self._last_fast_backend_used: str = ""
        self._last_failover: Optional[Dict[str, Any]] = None
        self._stats: Dict[str, int] = {
            "fast_text_turns": 0,
            "execute_dispatched_turns": 0,
            "ack_fast_brain_hits": 0,
            "ack_template_hits": 0,
            "bg_chitchat_turns": 0,
            "bg_progress_queries": 0,
            "bg_steer_turns": 0,
            "bg_cancel_turns": 0,
            "bg_late_results_discarded": 0,
            "when_idle_deferred_count": 0,
            "bg_completed_delivered": 0,
            "fallback_single_orca_turns": 0,
            "fast_failover_count": 0,
            "fast_all_failed_orca_fallback_count": 0,
            "reminder_execute_intercepts": 0,
            "fast_dispatch_orca_fallbacks": 0,
        }
        self._load_persisted()

    def _load_persisted(self) -> None:
        if self.config_path is None or not self.config_path.is_file():
            return
        try:
            data = json.loads(self.config_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(data, dict):
            return
        if isinstance(data.get("enabled"), bool):
            self.config.enabled = data["enabled"]
        fb = str(data.get("fast_backend") or "").strip().lower()
        if fb in SUPPORTED_FAST_BACKENDS:
            self.config.fast_backend = fb
        if isinstance(data.get("base_url"), str):
            raw_url = data["base_url"].strip().rstrip("/")
            if not raw_url:
                self.config.base_url = ""
            else:
                try:
                    self.config.base_url = validate_http_base_url(raw_url)
                except ValueError:
                    pass
        if isinstance(data.get("model"), str):
            self.config.model = data["model"].strip()[:120]
        if isinstance(data.get("api_key_env"), str):
            try:
                self.config.api_key_env = validate_env_var_name(data["api_key_env"]) or DEFAULT_API_KEY_ENV
            except ValueError:
                pass
        if isinstance(data.get("thinking_level"), str):
            try:
                self.config.thinking_level = validate_thinking_level(data["thinking_level"])
            except ValueError:
                pass
        if "thinking_budget" in data:
            try:
                self.config.thinking_budget = parse_optional_nonneg_int(data.get("thinking_budget"))
            except ValueError:
                pass
        if isinstance(data.get("reasoning_effort"), str):
            try:
                self.config.reasoning_effort = validate_reasoning_effort(data["reasoning_effort"])
            except ValueError:
                pass
        if "enable_thinking" in data:
            try:
                self.config.enable_thinking = parse_optional_bool(data.get("enable_thinking"))
            except ValueError:
                pass
        if isinstance(data.get("ack_timeout_s"), (int, float)):
            self.config.ack_timeout_s = max(0.05, min(2.0, float(data["ack_timeout_s"])))

        fb_obj = data.get("fallback")
        if isinstance(fb_obj, dict):
            if isinstance(fb_obj.get("enabled"), bool):
                self.config.fallback.enabled = fb_obj["enabled"]
            ffb = str(fb_obj.get("fast_backend") or "").strip().lower()
            if ffb in SUPPORTED_FAST_BACKENDS:
                self.config.fallback.fast_backend = ffb
            if isinstance(fb_obj.get("base_url"), str):
                raw_fb_url = fb_obj["base_url"].strip().rstrip("/")
                if not raw_fb_url:
                    self.config.fallback.base_url = ""
                else:
                    try:
                        self.config.fallback.base_url = validate_http_base_url(raw_fb_url)
                    except ValueError:
                        pass
            if isinstance(fb_obj.get("model"), str):
                self.config.fallback.model = fb_obj["model"].strip()[:120]
            if isinstance(fb_obj.get("api_key_env"), str):
                try:
                    self.config.fallback.api_key_env = (
                        validate_env_var_name(fb_obj["api_key_env"]) or DEFAULT_FALLBACK_API_KEY_ENV
                    )
                except ValueError:
                    pass
            if isinstance(fb_obj.get("thinking_level"), str):
                try:
                    self.config.fallback.thinking_level = validate_thinking_level(fb_obj["thinking_level"])
                except ValueError:
                    pass
            if "thinking_budget" in fb_obj:
                try:
                    self.config.fallback.thinking_budget = parse_optional_nonneg_int(fb_obj.get("thinking_budget"))
                except ValueError:
                    pass
            if isinstance(fb_obj.get("reasoning_effort"), str):
                try:
                    self.config.fallback.reasoning_effort = validate_reasoning_effort(fb_obj["reasoning_effort"])
                except ValueError:
                    pass
            if "enable_thinking" in fb_obj:
                try:
                    self.config.fallback.enable_thinking = parse_optional_bool(fb_obj.get("enable_thinking"))
                except ValueError:
                    pass

        dr_obj = data.get("decision_router")
        if isinstance(dr_obj, dict):
            self.decision_router.load_dict(dr_obj)

    def _save_persisted_locked(self) -> None:
        """Persist ONLY non-secret dual-brain & decision-router settings (NEVER writes plaintext api_key)."""
        if self.config_path is None:
            return
        payload = {
            "enabled": self.config.enabled,
            "fast_backend": self.config.fast_backend,
            "base_url": self.config.base_url,
            "model": self.config.model,
            "api_key_env": self.config.api_key_env,
            "thinking_level": self.config.thinking_level,
            "thinking_budget": self.config.thinking_budget,
            "reasoning_effort": self.config.reasoning_effort,
            "enable_thinking": self.config.enable_thinking,
            "ack_timeout_s": self.config.ack_timeout_s,
            "fallback": self.config.fallback.to_persisted_dict(),
            "decision_router": self.decision_router.config.to_persisted_dict(),
        }
        try:
            self.config_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.config_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            tmp.replace(self.config_path)
        except OSError:
            pass

    def configure(
        self,
        *,
        enabled: Optional[bool] = None,
        fast_backend: Optional[str] = None,
        base_url: Optional[str] = None,
        model: Optional[str] = None,
        api_key_env: Optional[str] = None,
        api_key: Optional[str] = None,
        clear_api_key: bool = False,
        thinking_level: Optional[str] = None,
        thinking_budget: Any = None,
        clear_thinking_budget: bool = False,
        reasoning_effort: Optional[str] = None,
        enable_thinking: Any = None,
        ack_timeout_s: Optional[float] = None,
        timeout_s: Optional[float] = None,
        # Fallback fast brain configuration (nested dict or flat kwargs)
        fallback: Optional[Dict[str, Any]] = None,
        fallback_enabled: Optional[bool] = None,
        fallback_backend: Optional[str] = None,
        fallback_base_url: Optional[str] = None,
        fallback_model: Optional[str] = None,
        fallback_api_key_env: Optional[str] = None,
        fallback_api_key: Optional[str] = None,
        clear_fallback_api_key: bool = False,
        fallback_thinking_level: Optional[str] = None,
        fallback_thinking_budget: Any = None,
        fallback_reasoning_effort: Optional[str] = None,
        fallback_enable_thinking: Any = None,
        # Decision router configuration (nested dict or flat kwargs)
        decision_router: Optional[Dict[str, Any]] = None,
        decision_router_backend: Optional[str] = None,
        decision_ollama_base_url: Optional[str] = None,
        decision_ollama_model: Optional[str] = None,
        decision_timeout_ms: Optional[int] = None,
        decision_jev_base_url: Optional[str] = None,
        decision_jev_model: Optional[str] = None,
        decision_jev_api_key_env: Optional[str] = None,
        decision_jev_api_key: Optional[str] = None,
        clear_decision_jev_api_key: bool = False,
        trigger_warmup: bool = True,
    ) -> Dict[str, Any]:
        should_warmup = False
        with self._lock:
            if enabled is not None:
                if type(enabled) is not bool:
                    raise ValueError("enabled 必须是布尔值")
                self.config.enabled = enabled
            if fast_backend is not None:
                fb = str(fast_backend).strip().lower()
                if fb not in SUPPORTED_FAST_BACKENDS:
                    raise ValueError(
                        f"不支持的快脑后端「{fb}」，仅支持：{', '.join(SUPPORTED_FAST_BACKENDS)}"
                    )
                self.config.fast_backend = fb
            if base_url is not None:
                raw_url = str(base_url).strip().rstrip("/")
                if not raw_url:
                    self.config.base_url = ""
                else:
                    self.config.base_url = validate_http_base_url(raw_url, field_name="dual_brain.base_url")
            if model is not None:
                self.config.model = str(model).strip()[:120]
            if api_key_env is not None:
                self.config.api_key_env = validate_env_var_name(str(api_key_env)) or DEFAULT_API_KEY_ENV
            if clear_api_key:
                self.config.runtime_api_key = ""
            elif api_key is not None and str(api_key).strip():
                self.config.runtime_api_key = str(api_key).strip()
            if thinking_level is not None:
                self.config.thinking_level = validate_thinking_level(str(thinking_level))
            if clear_thinking_budget:
                self.config.thinking_budget = None
            elif thinking_budget is not None:
                self.config.thinking_budget = parse_optional_nonneg_int(thinking_budget)
            if reasoning_effort is not None:
                self.config.reasoning_effort = validate_reasoning_effort(str(reasoning_effort))
            if enable_thinking is not None:
                self.config.enable_thinking = parse_optional_bool(enable_thinking)
            if ack_timeout_s is not None:
                val = float(ack_timeout_s)
                if not (0.05 <= val <= 2.0):
                    raise ValueError("ack_timeout_s 需在 0.05 至 2.0 秒之间")
                self.config.ack_timeout_s = round(val, 2)
            if timeout_s is not None:
                tval = float(timeout_s)
                if not (0.2 <= tval <= 120.0):
                    raise ValueError("timeout_s 需在 0.2 至 120 秒之间")
                self.config.timeout_s = round(tval, 2)

            # Merge fallback dict + flat kwargs
            fb_in: Dict[str, Any] = dict(fallback) if isinstance(fallback, dict) else {}
            if fallback_enabled is not None:
                fb_in["enabled"] = fallback_enabled
            if fallback_backend is not None:
                fb_in["fast_backend"] = fallback_backend
            if fallback_base_url is not None:
                fb_in["base_url"] = fallback_base_url
            if fallback_model is not None:
                fb_in["model"] = fallback_model
            if fallback_api_key_env is not None:
                fb_in["api_key_env"] = fallback_api_key_env
            if fallback_api_key is not None:
                fb_in["api_key"] = fallback_api_key
            if clear_fallback_api_key:
                fb_in["clear_api_key"] = True
            if fallback_thinking_level is not None:
                fb_in["thinking_level"] = fallback_thinking_level
            if fallback_thinking_budget is not None:
                fb_in["thinking_budget"] = fallback_thinking_budget
            if fallback_reasoning_effort is not None:
                fb_in["reasoning_effort"] = fallback_reasoning_effort
            if fallback_enable_thinking is not None:
                fb_in["enable_thinking"] = fallback_enable_thinking

            if fb_in:
                fc = self.config.fallback
                if "enabled" in fb_in and fb_in["enabled"] is not None:
                    if type(fb_in["enabled"]) is not bool:
                        raise ValueError("fallback.enabled 必须是布尔值")
                    fc.enabled = fb_in["enabled"]
                if fb_in.get("fast_backend") is not None:
                    ffb = str(fb_in["fast_backend"]).strip().lower()
                    if ffb not in SUPPORTED_FAST_BACKENDS:
                        raise ValueError(
                            f"不支持的备选快脑后端「{ffb}」，仅支持：{', '.join(SUPPORTED_FAST_BACKENDS)}"
                        )
                    fc.fast_backend = ffb
                if "base_url" in fb_in and fb_in["base_url"] is not None:
                    raw_furl = str(fb_in["base_url"]).strip().rstrip("/")
                    if not raw_furl:
                        fc.base_url = ""
                    else:
                        fc.base_url = validate_http_base_url(raw_furl, field_name="fallback.base_url")
                if "model" in fb_in and fb_in["model"] is not None:
                    fc.model = str(fb_in["model"]).strip()[:120]
                if "api_key_env" in fb_in and fb_in["api_key_env"] is not None:
                    fc.api_key_env = validate_env_var_name(str(fb_in["api_key_env"])) or DEFAULT_FALLBACK_API_KEY_ENV
                if fb_in.get("clear_api_key"):
                    fc.runtime_api_key = ""
                elif fb_in.get("api_key") is not None and str(fb_in["api_key"]).strip():
                    fc.runtime_api_key = str(fb_in["api_key"]).strip()
                if "thinking_level" in fb_in and fb_in["thinking_level"] is not None:
                    fc.thinking_level = validate_thinking_level(str(fb_in["thinking_level"]))
                if "thinking_budget" in fb_in:
                    fc.thinking_budget = parse_optional_nonneg_int(fb_in.get("thinking_budget"))
                if "reasoning_effort" in fb_in and fb_in["reasoning_effort"] is not None:
                    fc.reasoning_effort = validate_reasoning_effort(str(fb_in["reasoning_effort"]))
                if "enable_thinking" in fb_in:
                    fc.enable_thinking = parse_optional_bool(fb_in.get("enable_thinking"))
                if "timeout_s" in fb_in and fb_in["timeout_s"] is not None:
                    ft = float(fb_in["timeout_s"])
                    if not (0.2 <= ft <= 120.0):
                        raise ValueError("fallback.timeout_s 需在 0.2 至 120 秒之间")
                    fc.timeout_s = round(ft, 2)

            # Merge decision_router dict + flat kwargs
            dr_in: Dict[str, Any] = dict(decision_router) if isinstance(decision_router, dict) else {}
            if decision_router_backend is not None:
                dr_in["backend"] = decision_router_backend
            if decision_ollama_base_url is not None:
                dr_in["ollama_base_url"] = decision_ollama_base_url
            if decision_ollama_model is not None:
                dr_in["ollama_model"] = decision_ollama_model
            if decision_timeout_ms is not None:
                dr_in["timeout_ms"] = decision_timeout_ms
            if decision_jev_base_url is not None:
                dr_in["jev_base_url"] = decision_jev_base_url
            if decision_jev_model is not None:
                dr_in["jev_model"] = decision_jev_model
            if decision_jev_api_key_env is not None:
                dr_in["jev_api_key_env"] = decision_jev_api_key_env
            if decision_jev_api_key is not None:
                dr_in["jev_api_key"] = decision_jev_api_key
            if clear_decision_jev_api_key:
                dr_in["clear_jev_api_key"] = True

            if dr_in:
                self.decision_router.configure(
                    backend=dr_in.get("backend"),
                    ollama_base_url=dr_in.get("ollama_base_url"),
                    ollama_model=dr_in.get("ollama_model"),
                    timeout_ms=dr_in.get("timeout_ms"),
                    jev_base_url=dr_in.get("jev_base_url"),
                    jev_model=dr_in.get("jev_model"),
                    jev_api_key_env=dr_in.get("jev_api_key_env"),
                    jev_api_key=dr_in.get("jev_api_key"),
                    clear_jev_api_key=bool(dr_in.get("clear_jev_api_key", False)),
                )

            self._save_persisted_locked()
            should_warmup = bool(
                trigger_warmup
                and self.config.enabled
                and self.config.fast_backend == "gemini_native"
                and self.config.is_primary_configured()
            )
            snap = self.snapshot()

        if should_warmup:
            self.warmup_primary_async()
        return snap

    def configure_decision_router(self, **kwargs: Any) -> Dict[str, Any]:
        with self._lock:
            res = self.decision_router.configure(**kwargs)
            self._save_persisted_locked()
            return res

    def note_stat(self, key: str, delta: int = 1) -> None:
        with self._lock:
            self._stats[key] = self._stats.get(key, 0) + int(delta)

    def evaluate_mode(self, *, active_chat_backend: str = "orca") -> Dict[str, Any]:
        with self._lock:
            configured = self.config.is_fast_endpoint_configured()
            if not self.config.enabled:
                return {
                    "effective_active": False,
                    "mode": "off",
                    "fallback_reason": "",
                }
            if not configured:
                return {
                    "effective_active": False,
                    "mode": "fallback_single_orca",
                    "fallback_reason": "未配置快脑流式端点，已优雅回退现役 Orca 单脑模式",
                }
            if active_chat_backend != "orca":
                return {
                    "effective_active": False,
                    "mode": "bypassed_by_direct_backend",
                    "fallback_reason": f"当前主对话后端为 {active_chat_backend}，直连流式后端",
                }
            return {
                "effective_active": True,
                "mode": "active",
                "fallback_reason": "",
            }

    def _build_slot_client(
        self,
        slot: str,
        *,
        timeout_s: Optional[float] = None,
    ) -> Tuple[Any, str, str]:
        """Build `(client, backend_id, base_url)` for `primary` or `fallback` slot."""
        with self._lock:
            sys_prompt = self.config.system_prompt
            if slot == "primary":
                fb = self.config.fast_backend
                base_url = self.config.base_url
                model = self.config.effective_model()
                eff_timeout = float(self.config.timeout_s if timeout_s is None else timeout_s)
                key, _ = self.config.resolve_api_key()
                t_level = self.config.thinking_level
                t_budget = self.config.thinking_budget
                effort = self.config.reasoning_effort
                enable_thinking = self.config.enable_thinking
                api_key_env = self.config.api_key_env
                pool = self._primary_pool
            else:
                fc = self.config.fallback
                fb = fc.fast_backend
                base_url = fc.base_url
                model = fc.effective_model()
                eff_timeout = float(fc.timeout_s if timeout_s is None else timeout_s)
                key, _ = fc.resolve_api_key()
                t_level = fc.thinking_level
                t_budget = fc.thinking_budget
                effort = fc.reasoning_effort
                enable_thinking = fc.enable_thinking
                api_key_env = fc.api_key_env
                pool = self._fallback_pool

        if not base_url:
            raise FastBrainUnavailableError(f"未配置 {slot} 快脑流式端点")

        if fb == "gemini_native":
            client: Any = GeminiNativeChatBackend(
                GeminiNativeConfig(
                    base_url=base_url,
                    model=model,
                    system_prompt=sys_prompt,
                    thinking_level=t_level,
                    thinking_budget=t_budget,
                    timeout_s=eff_timeout,
                    api_key_env=api_key_env,
                    runtime_api_key=key,
                ),
                pool=pool,
            )
            return client, fb, base_url

        if fb == "ollama":
            client = OllamaChatBackend(
                OllamaConfig(
                    base_url=base_url,
                    model=model,
                    system_prompt=sys_prompt,
                    timeout_s=eff_timeout,
                )
            )
            return client, fb, base_url

        client = OpenAICompatChatBackend(
            OpenAICompatConfig(
                base_url=base_url,
                model=model,
                system_prompt=sys_prompt,
                timeout_s=eff_timeout,
                reasoning_effort=effort,
                enable_thinking=enable_thinking,
                runtime_api_key=key,
            ),
            pool=pool,
        )
        return client, fb, base_url

    def warmup_primary(
        self,
        *,
        timeout_s: float = 8.0,
        allow_external: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Silently warm Primary Gemini Native Keep-Alive connection to hide ~1.7s cold start."""
        eff_allow_ext = self._allow_external_warmup if allow_external is None else bool(allow_external)
        with self._lock:
            if not (self.config.enabled and self.config.fast_backend == "gemini_native" and self.config.is_primary_configured()):
                return self.primary_warmup_snapshot()
        try:
            client, fb, _ = self._build_slot_client("primary", timeout_s=timeout_s)
        except Exception as exc:
            with self._lock:
                self._primary_warmup_state["warmup_status"] = "skipped_unconfigured"
                self._primary_warmup_state["warmup_error"] = str(exc)
            return self.primary_warmup_snapshot()

        if fb != "gemini_native" or not isinstance(client, GeminiNativeChatBackend):
            return self.primary_warmup_snapshot()

        with self._lock:
            if self._primary_warmup_state["warmup_in_progress"]:
                return self.primary_warmup_snapshot()
            self._primary_warmup_state["warmup_in_progress"] = True
            self._primary_warmup_state["warmup_status"] = "warming"
            self._primary_warmup_state["warmup_error"] = ""

        wsnap = client.warmup(timeout_s=timeout_s, allow_external=eff_allow_ext)
        with self._lock:
            self._primary_warmup_state["warmup_in_progress"] = False
            self._primary_warmup_state["warmup_status"] = wsnap.get("warmup_status", "idle")
            self._primary_warmup_state["warmup_ms"] = wsnap.get("warmup_ms")
            self._primary_warmup_state["warmup_error"] = wsnap.get("warmup_error", "")
            if wsnap.get("warmed_up"):
                self._primary_warmup_state["warmed_up"] = True
                self._primary_warmup_state["warmup_at_ms"] = wsnap.get("warmup_at_ms")
                self._primary_warmup_state["warmup_count"] += 1
        return self.primary_warmup_snapshot()

    def warmup_primary_async(
        self,
        *,
        timeout_s: float = 8.0,
        allow_external: Optional[bool] = None,
    ) -> bool:
        with self._lock:
            if self._primary_warmup_state["warmup_in_progress"]:
                return False
            if not (self.config.enabled and self.config.fast_backend == "gemini_native" and self.config.is_primary_configured()):
                return False

        def _run() -> None:
            try:
                self.warmup_primary(timeout_s=timeout_s, allow_external=allow_external)
            except Exception:
                pass

        threading.Thread(target=_run, name="dual-brain-primary-warmup", daemon=True).start()
        return True

    def primary_warmup_snapshot(self) -> Dict[str, Any]:
        with self._lock:
            snap = dict(self._primary_warmup_state)
        snap.update(self._primary_pool.stats())
        return snap

    def close(self) -> None:
        self._primary_pool.close_all()
        self._fallback_pool.close_all()

    def _ordered_slots(self, *, fake_mic: bool = False) -> List[str]:
        with self._lock:
            slots: List[str] = []
            if self.config.is_primary_configured():
                if not fake_mic or is_loopback_host(urlsplit(self.config.base_url).hostname):
                    slots.append("primary")
            if self.config.fallback.is_configured():
                if not fake_mic or is_loopback_host(urlsplit(self.config.fallback.base_url).hostname):
                    slots.append("fallback")
            return slots

    def stream_fast_reply(
        self,
        user_text: str,
        *,
        abort_token: AbortToken,
        on_event: Optional[Callable[..., None]] = None,
        messages_override: Optional[List[Dict[str, str]]] = None,
        timeout_s: Optional[float] = None,
        fake_mic: bool = False,
        has_active_bg_task: Optional[bool] = None,
    ) -> Iterator[str]:
        """Stream incremental deltas with automatic Primary -> Fallback failover.

        Raises `FastBrainUnavailableError` when all configured fast brains fail before yielding
        any text chunk, allowing the caller to fall back cleanly to Single-Brain Orca.
        """
        slots = self._ordered_slots(fake_mic=fake_mic)
        if not slots:
            raise FastBrainUnavailableError("未配置可用的快脑流式端点")

        messages = (
            messages_override
            if messages_override is not None
            else self.ledger.build_fast_brain_messages(
                user_text,
                system_prompt=self.config.system_prompt,
                has_active_bg_task=has_active_bg_task,
            )
        )

        primary_err = ""
        fallback_err = ""
        failover_attempted = False

        for idx, slot in enumerate(slots):
            has_next = idx + 1 < len(slots)
            client, backend_id, _ = self._build_slot_client(slot, timeout_s=timeout_s)
            yielded_any = False

            def _wrapped_event(evt_name: str, **kw: Any) -> None:
                if on_event:
                    on_event(evt_name, fast_slot=slot, **kw)

            try:
                for delta in client.stream_reply(
                    user_text,
                    abort_token=abort_token,
                    on_event=_wrapped_event,
                    messages=messages,
                ):
                    if not yielded_any:
                        yielded_any = True
                        with self._lock:
                            self._last_fast_slot_used = slot
                            self._last_fast_backend_used = backend_id
                    yield delta
                return
            except RequestAbortedError:
                raise
            except Exception as exc:
                if abort_token.is_cancelled():
                    raise RequestAbortedError(abort_token.reason or "aborted") from None
                if slot == "primary":
                    primary_err = str(exc)
                else:
                    fallback_err = str(exc)

                if yielded_any:
                    raise

                eligible, reason_code, status_code = _is_failover_eligible_error(exc)
                if has_next and eligible:
                    next_slot = slots[idx + 1]
                    next_backend = (
                        self.config.fallback.fast_backend if next_slot == "fallback" else self.config.fast_backend
                    )
                    failover_attempted = True
                    self.note_stat("fast_failover_count")
                    failover_info = {
                        "from_slot": slot,
                        "from_backend": backend_id,
                        "to_slot": next_slot,
                        "to_backend": next_backend,
                        "reason": reason_code,
                        "status_code": status_code,
                        "error": str(exc)[:200],
                        "at_ms": int(time.time() * 1000),
                    }
                    with self._lock:
                        self._last_failover = failover_info
                    if on_event:
                        on_event("fast_brain_failover", **failover_info)
                    continue

                if not has_next and (eligible or failover_attempted):
                    raise FastBrainUnavailableError(
                        f"快脑均不可用（primary={primary_err or 'n/a'}；fallback={fallback_err or 'n/a'}）",
                        primary_error=primary_err,
                        fallback_error=fallback_err,
                        failover_attempted=failover_attempted,
                    ) from exc
                raise

    def generate_execution_ack(
        self,
        user_text: str,
        *,
        sub_intent: str,
        fallback_template: str,
        parent_abort: Optional[AbortToken] = None,
        fake_mic: bool = False,
    ) -> Dict[str, Any]:
        """Race Fast Brain (<= 0.5s) for a brief non-promising ack; fallback cleanly to intent template."""
        t0 = time.perf_counter()
        template = fallback_template or EXECUTION_ACK_TEMPLATES.get(sub_intent) or EXECUTION_ACK_TEMPLATES["execute"]
        with self._lock:
            configured = self.config.is_fast_endpoint_configured()
            ack_budget_s = max(0.05, min(0.5, float(self.config.ack_timeout_s)))

        if not configured:
            self.note_stat("ack_template_hits")
            return {
                "ack_text": template,
                "ack_source": "template",
                "ack_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            }

        ack_abort = AbortToken(generation=parent_abort.generation if parent_abort else 0)
        result_box: Dict[str, str] = {"text": ""}
        done_evt = threading.Event()

        def _worker() -> None:
            parts: List[str] = []
            try:
                ack_messages = [
                    {"role": "system", "content": FAST_ACK_SYSTEM_PROMPT},
                    {"role": "user", "content": user_text},
                ]
                for delta in self.stream_fast_reply(
                    user_text,
                    abort_token=ack_abort,
                    messages_override=ack_messages,
                    timeout_s=ack_budget_s,
                    fake_mic=fake_mic,
                ):
                    if ack_abort.is_cancelled():
                        break
                    parts.append(delta)
                    joined = "".join(parts).strip()
                    if len(joined) >= 22 or any(p in joined for p in ("。", "！", "!", "\n")):
                        break
                result_box["text"] = "".join(parts).strip()
            except Exception:
                result_box["text"] = ""
            finally:
                done_evt.set()

        th = threading.Thread(target=_worker, name="dual-brain-ack", daemon=True)
        th.start()
        deadline = time.monotonic() + ack_budget_s
        while not done_evt.is_set():
            if parent_abort is not None and parent_abort.is_cancelled():
                ack_abort.cancel(reason="parent_aborted")
                raise RequestAbortedError("aborted_during_ack")
            rem = deadline - time.monotonic()
            if rem <= 0:
                break
            done_evt.wait(timeout=min(0.025, rem))

        if not done_evt.is_set():
            ack_abort.cancel(reason="ack_budget_exceeded")

        raw_ack = sanitize_for_speech(result_box["text"]).strip()
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        if 4 <= len(raw_ack) <= 32:
            self.note_stat("ack_fast_brain_hits")
            return {
                "ack_text": raw_ack,
                "ack_source": "fast_brain",
                "ack_ms": elapsed_ms,
            }

        self.note_stat("ack_template_hits")
        return {
            "ack_text": template,
            "ack_source": "template",
            "ack_ms": elapsed_ms,
        }

    def snapshot(self, *, active_chat_backend: str = "orca") -> Dict[str, Any]:
        with self._lock:
            mode_info = self.evaluate_mode(active_chat_backend=active_chat_backend)
            return {
                **self.config.public_dict(),
                **mode_info,
                "primary_warmup": self.primary_warmup_snapshot(),
                "fallback_pool": self._fallback_pool.stats(),
                "last_fast_slot_used": self._last_fast_slot_used,
                "last_fast_backend_used": self._last_fast_backend_used,
                "last_failover": dict(self._last_failover) if self._last_failover else None,
                "decision_router": self.decision_router.snapshot(),
                "when_idle_etiquette": True,
                "interrupt_classes": [
                    "chitchat_or_qa",
                    "progress_query",
                    "steer_modify",
                    "cancel_task",
                ],
                "ledger": self.ledger.snapshot(),
                "stats": dict(self._stats),
            }
