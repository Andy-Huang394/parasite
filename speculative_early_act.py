"""Zero-model-cost Speculative Early-Act engine for parasite v48 (backend_version=48).

Listens to Gemini Live real-time `inputTranscription` incremental streams and
pre-executes ONLY 100% reversible, zero-side-effect starter actions while the
user is still mid-sentence:
  a) Open explicit known application (`open_app`), reusing `desktop_actions` L1/L2
     universal app resolution & alias dictionary;
  b) Focus explicit single-target window (`focus_window`), silently skipping when
     multi-window disambiguation is required or no window matches;
  c) Open explicit safe URL / complete common TLD domain (`open_url`: `.com`/`.cn`/
     `.org`/`.io`/`.net`/`.dev`, strictly `http`/`https` only).

Strict safety & seamless-handoff guarantees:
  - Zero new third-party dependencies (Python standard library only).
  - Independent config persistence at `%LOCALAPPDATA%\\Orca Voice Companion\\speculative-early-act.json`
    (NEVER touches or overwrites `desktop-control.json`).
  - Hard-constrained by `speculative_early_act_enabled`, `desktop_control_enabled`,
    `emergency_stop()`, human takeover state, and Gemini Live mode.
  - Negation words (`别`/`不要`/`取消`/`不是`/`先别` etc.) immediately suppress
    speculation for the turn and increment `speculative_blocked_negation`.
  - Irreversible/side-effect actions (close/delete/send/pay/type/click/hotkey)
    are NEVER matched or speculated.
  - Truncation protection: requires either a clear trailing continuation/boundary
    marker (e.g. `帮我`/`搜`/`查`/`找`/`放`/`看`/`然后`/`去`/`里`/`，`/`。`) or
    ~220ms text stability debounce before firing.
  - 10-second per-target deduplication ledger shared with `gui_agent.py` so the
    subsequent full `operate_desktop(goal=...)` call automatically skips duplicate
    fast-path `open_app`/`focus_window`/`open_url` and informs Round-1 vision
    context that the starter action is already done.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit
import uuid

from chat_backends import AbortToken
from desktop_actions import (
    DesktopActionManager,
    DesktopTask,
    SAFE_APP_SPECS,
    clean_app_or_window_query,
    find_matching_windows,
    is_dangerous_app_request,
    is_generic_browser_query,
    is_protected_shell_window,
    is_self_parasite_window,
    should_disambiguate_windows,
)

SPECULATIVE_EARLY_ACT_VERSION = 48
DEFAULT_SPECULATIVE_DEBOUNCE_MS = 220
DEFAULT_SPECULATIVE_DEDUPE_WINDOW_S = 10.0
DEFAULT_AHEAD_PREFLIGHT_TTL_S = 6.0
DEFAULT_AHEAD_VISION_DEBOUNCE_MS = 230
DEFAULT_AHEAD_CAPTURE_MAX_WIDTH = 1067
DEFAULT_AHEAD_CAPTURE_QUALITY = 70
MAX_RECENT_SPECULATIVE_ACTIONS = 20

# SayHand `phrases`-level ultra-short meta-control table (6 categories, zero business regexes)
META_CONTROL_PHRASES: Dict[str, Tuple[str, ...]] = {
    "stop": ("停", "停下", "停止", "停手", "住手", "别动", "别点了", "算了", "算了吧", "stop", "halt"),
    "confirm": ("确认", "确定", "好的", "可以", "行", "同意", "继续", "执行", "yes", "ok", "confirm"),
    "cancel": ("取消", "不要", "不用了", "先别", "别", "cancel", "nevermind"),
    "reject": ("不对", "错了", "不是这个", "换一个", "no", "nope", "wrong"),
    "done": ("好了", "行了", "可以了", "够了", "done", "enough"),
    "turn_around": ("等等", "等一下", "先等等", "换一下", "改一下", "其实", "不对我要", "wait", "actually"),
}

_META_QUESTION_EXCLUDE_RE = re.compile(
    r"(?:是不是|对不对|好不好|行不行|能不能|可以吗|行吗|好吗|对吗|不是.{0,12}吗|[？?]$)",
    re.I,
)


def classify_meta_control_phrase(text: str) -> Optional[str]:
    """Classify ultra-short SayHand-style meta-control phrases while excluding interrogatives."""
    clean = str(text or "").strip().strip("。！!，,、；; ")
    if not clean or len(clean) > 16:
        return None
    if _META_QUESTION_EXCLUDE_RE.search(str(text or "").strip()):
        return None
    low = clean.lower()
    for category, phrases in META_CONTROL_PHRASES.items():
        if low in phrases:
            return category
    return None


# Lightweight desktop-operation intent detector for read-only `ahead` preflight (ZERO action side effects)
_AHEAD_VISUAL_INTENT_RE = re.compile(
    r"(?:点击|点一下|点开|双击|右键|搜索|搜一下|查一下|查一查|查查|查找|翻页|往下翻|往上翻|滚动|下滑|上滑|"
    r"看看.{0,12}(?:页面|网页|屏幕|窗口|排行榜|热搜|天气|结果|消息|价格|邮件)|"
    r"帮我(?:找|查|搜|看|点|填|写|选|发|改|关|切|划|滚|画|标|打开|新建|保存|下载|对比|汇总|总结)|"
    r"给我(?:找|查|搜|看|点|打开|关掉|切到)|"
    r"把.{1,20}(?:关掉|关闭|切到|居中|最大化|最小化|左半屏|右半屏|缩小|放大|删|发|点)|"
    r"在.{1,16}(?:里|中|上)(?:搜|查|找|点|看|发|写|新建)|"
    r"打开(?:网页|网站|链接|浏览器|刚才)|"
    r"\b(?:click|search|scroll|find|check|open|close|switch|focus|summarize|compare)\b)",
    re.I,
)

_AHEAD_SCREEN_SCOPE_RE = re.compile(
    r"(?:整个屏幕|全屏|整个桌面|桌面图标|任务栏|多窗口|跨窗口|刚才打开的|刚才那两个|刚才那个|关掉那两个|切换窗口|full\s*screen)",
    re.I,
)

_AHEAD_CHITCHAT_ONLY_RE = re.compile(
    r"^(?:你好|哈喽|嗨|早上好|晚上好|谢谢|多谢|辛苦了|哈哈+|呵呵|嗯+|哦+|好的|没事|再见|拜拜|"
    r"讲个笑话|聊聊天|今天天气怎么样呀|你叫什么|你是谁|hello|hi|thanks|bye)[。！!？?，,\s]*$",
    re.I,
)


def detect_ahead_visual_intent(text: str) -> Tuple[bool, str]:
    """Return `(should_preflight, scope)` for read-only `ahead` visual preflight (never executes actions)."""
    clean = str(text or "").strip()
    if len(clean) < 3:
        return False, "window"
    if _NEGATION_RE.search(clean):
        return False, "window"
    if classify_meta_control_phrase(clean) is not None:
        return False, "window"
    if _AHEAD_CHITCHAT_ONLY_RE.fullmatch(clean):
        return False, "window"
    if not _AHEAD_VISUAL_INTENT_RE.search(clean):
        return False, "window"
    scope = "screen" if _AHEAD_SCREEN_SCOPE_RE.search(clean) else "window"
    return True, scope


def _goal_overlap_compatible(hint: str, goal: str) -> bool:
    """Verify whether the live `operate_desktop` goal matches the `ahead` preflight transcript hint."""
    a = re.sub(r"[\s，,。！!？?、；;\"'“”‘’()（）]+", "", str(hint or "").strip().lower())
    b = re.sub(r"[\s，,。！!？?、；;\"'“”‘’()（）]+", "", str(goal or "").strip().lower())
    if not a or not b:
        return False
    if a in b or b in a:
        return True
    # Strip generic polite fillers before character/bigram overlap comparison
    fillers = ("请", "帮我", "给我", "麻烦", "一下", "先", "那个", "现在", "立刻", "马上")
    ca, cb = a, b
    for f in fillers:
        ca = ca.replace(f, "")
        cb = cb.replace(f, "")
    if not ca or not cb:
        return False
    if ca in cb or cb in ca:
        return True
    # Compare character sets (works cleanly for Chinese & English without heavy NLP)
    sa = set(ca)
    sb = set(cb)
    inter = len(sa & sb)
    denom = max(1, min(len(sa), len(sb)))
    return (inter / float(denom)) >= 0.45


# Built-in explicit alias exclusions that are too generic/ambiguous for mid-sentence speculation
_AMBIGUOUS_SPECULATIVE_ALIASES = frozenset(
    {
        "settings",
        "设置",
        "code",
        "bili",
        "tg",
    }
)

# Minimal fallback aliases for common Chinese map apps before L2 AppIndex warms
_EXTRA_SPECULATIVE_APP_ALIASES: Dict[str, Tuple[str, Tuple[str, ...]]] = {
    "amap": ("高德地图", ("高德地图", "amap")),
    "baidumap": ("百度地图", ("百度地图", "baidumap")),
}

# Negation markers that immediately suppress speculation for the active turn
_NEGATION_RE = re.compile(
    r"(?:千万别|千万不要|先别|先不要|先不开|暂时别|暂不|暂时不|别帮我|不用帮我|"
    r"不要|不用|不必|无须|无需|取消|不是|并非|算了|别|不打开|不开|别开|别切|不切|不访问|别访问|"
    r"等会再|待会再|一会再|一会儿再|"
    r"\bdon['’]?t\b|\bdo\s+not\b|\bnever\b|\bcancel\b|\bstop\b)",
    re.I,
)

# Action-like cue for counting negation suppressions accurately
_POTENTIAL_STARTER_CUE_RE = re.compile(
    r"(?:打开|启动|开启|拉起|唤起|开一下|开个|切到|切换到|切回|切换回|转到|聚焦|回到|切去|访问|进入|浏览|去|开|"
    r"\bopen\b|\blaunch\b|\bswitch\s+to\b|\bfocus\b|\bvisit\b|\bgo\s+to\b)",
    re.I,
)

# Explicit irreversible/destructive verb guard (defense-in-depth; never matched anyway)
_IRREVERSIBLE_PREFIX_RE = re.compile(
    r"^(?:那个|呃|嗯|哎|诶|请|帮我|给我|麻烦|先|现在|马上|立刻|直接|\s)*"
    r"(?:关闭|关掉|关一下|退出|结束|杀死|删除|删掉|移除|卸载|清空|格式化|销毁|"
    r"发送|发给|给.{0,16}发|群发|回复|转发|邮件|"
    r"付款|支付|转账|汇款|下单|购买|结算|充值|"
    r"点击|双击|右键|输入|打字|粘贴|复制|剪切|按下|敲|按一下|"
    r"\bclose\b|\bdelete\b|\bremove\b|\buninstall\b|\bsend\b|\bpay\b|\bclick\b|\btype\b)",
    re.I,
)

# Leading filler / polite prefix before starter verbs
_LEADING_FILLER_RE = re.compile(
    r"^(?:那个|呃|嗯|啊|哎|诶|喂|嗨|你好|哈喽|请|请你|麻烦|麻烦你|帮我|给我|替我|"
    r"先|先帮我|帮我先|请你先|给我先|现在|马上|立刻|快|直接|能不能|可以|帮|，|,|、|\s)+",
    re.I,
)

# Unified slim reversible starter verb prefix (replaces multiple overlapping business regexes)
_STARTER_VERB_RE = re.compile(
    r"^(?:"
    r"(?P<focus>切换到|切到|切回|切换回|转到|聚焦到|聚焦|回到|切去|switch\s+to|focus\s+on|focus)(?:一下)?|"
    r"(?P<open>打开|启动|开启|拉起|唤起|开一下|开个|open|launch)(?:一下|个|一个)?|"
    r"(?P<url>访问|进入|浏览|去|上|visit|go\s+to)(?:一下|个|一个|网页|网站)?"
    r")\s*",
    re.I,
)

# Unsafe / non-http(s) URL scheme prefix detector
_UNSAFE_URL_SCHEME_RE = re.compile(
    r"^(?:javascript|vbscript|file|data|about|chrome|edge|ms-msdt|ms-settings|cmd|powershell|shell|ftp|mailto|tel):",
    re.I,
)

# Complete common TLD URL / bare domain matcher (strictly http/https or complete .com/.cn/.org/.io/.net/.dev)
_SAFE_EXPLICIT_URL_PREFIX_RE = re.compile(
    r"^(?P<url>(?:https?://)?(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)+"
    r"(?:com\.cn|org\.cn|net\.cn|com|cn|org|io|net|dev)"
    r"(?::\d{1,5})?(?:/[^\s，,。！!？?、；;\"'“”‘’()（）]*)?)",
    re.I,
)

# Trailing continuation / clause boundary markers that confirm the entity token is complete
_BOUNDARY_AFTER_ENTITY_RE = re.compile(
    r"^(?:帮我|给我|替我|请|去|里|里面|中|上|搜|查|找|放|播|听|看|点|写|打|问|改|发|聊|刷|翻|滚|滑|"
    r"登录|登陆|新建|打开|输入|下载|看看|搜一下|查一下|找一下|放一首|听一下|看一下|"
    r"然后|接着|再|并|并且|顺便|顺手|"
    r"[，,。、；;！!？?])",
    re.I,
)


def local_speculative_early_act_config_path() -> Optional[Path]:
    root = (os.environ.get("LOCALAPPDATA") or "").strip()
    return Path(root) / "Orca Voice Companion" / "speculative-early-act.json" if root else None


def normalize_speculative_url(raw: str) -> Optional[Tuple[str, str, str]]:
    """Validate and normalize an explicit http/https or common-TLD bare domain.

    Returns `(full_url, canonical_key, display_name)` or `None`.
    Strictly allows `http`/`https` ONLY; rejects dangerous schemes.
    """
    cand = str(raw or "").strip().strip("。！!？?，,；;\"'“”‘’()（）[]【】")
    if not cand or len(cand) > 512 or any(ord(c) < 32 or c.isspace() for c in cand):
        return None
    if _UNSAFE_URL_SCHEME_RE.match(cand):
        return None
    m = _SAFE_EXPLICIT_URL_PREFIX_RE.fullmatch(cand)
    if not m:
        return None
    url = m.group("url")
    if not re.match(r"^https?://", url, re.I):
        url = "https://" + url
    parsed = urlsplit(url)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if scheme not in ("http", "https") or not host:
        return None
    path = (parsed.path or "").rstrip("/")
    port = f":{parsed.port}" if parsed.port else ""
    canonical = f"{scheme}://{host}{port}{path}".lower()
    display = f"{host}{port}{path}" if path else f"{host}{port}"
    return url, canonical, display


def canonicalize_speculative_target(action_type: str, target: str) -> Tuple[str, str]:
    """Return `(canonical_target, display_name)` for deduplication and cross-layer handoff."""
    raw = str(target or "").strip()
    act = str(action_type or "").strip().lower()
    if act == "open_url":
        norm = normalize_speculative_url(raw)
        if norm is not None:
            return norm[1], norm[2]
        cleaned = raw.lower().rstrip("/")
        if cleaned and not re.match(r"^https?://", cleaned):
            cleaned = "https://" + cleaned
        return cleaned, raw

    parsed = clean_app_or_window_query(raw)
    cleaned = (parsed["cleaned"] or raw).strip()
    low = cleaned.lower()
    low_nospace = re.sub(r"\s+", "", low)

    for canon, spec in SAFE_APP_SPECS.items():
        disp = str(spec.get("display_name") or canon)
        for al in (canon, *(str(a) for a in spec.get("aliases", ()))):
            al_l = al.lower()
            if low == al_l or low_nospace == re.sub(r"\s+", "", al_l):
                return canon, disp
        for exe in spec.get("exes", ()):
            stem = str(exe).lower()
            if stem.endswith(".exe"):
                stem = stem[:-4]
            if low == stem or low == str(exe).lower():
                return canon, disp

    for canon, (disp, aliases) in _EXTRA_SPECULATIVE_APP_ALIASES.items():
        for al in (canon, *aliases):
            al_l = al.lower()
            if low == al_l or low_nospace == re.sub(r"\s+", "", al_l):
                return canon, disp

    return low_nospace or low, cleaned or raw


@dataclass
class SpeculativeCandidate:
    action_type: str       # "open_app" | "focus_window" | "open_url"
    raw_target: str
    canonical_target: str
    display_name: str
    needs_debounce: bool
    trigger_mode: str      # "boundary" | "debounce" | "finished"
    matched_phrase: str


@dataclass
class SpeculativeActionRecord:
    action_type: str
    canonical_target: str
    display_name: str
    raw_target: str
    turn_id: int
    timestamp_mono: float
    timestamp_wall: float
    ok: bool
    summary: str
    trigger_mode: str = ""
    source: str = ""

    def to_public_dict(self, now_mono: Optional[float] = None) -> Dict[str, Any]:
        now = time.monotonic() if now_mono is None else float(now_mono)
        age_s = round(max(0.0, now - self.timestamp_mono), 2)
        return {
            "action_type": self.action_type,
            "canonical_target": self.canonical_target,
            "display_name": self.display_name,
            "raw_target": self.raw_target,
            "turn_id": self.turn_id,
            "age_s": age_s,
            "timestamp": round(self.timestamp_wall, 3),
            "ok": bool(self.ok),
            "summary": self.summary,
            "trigger_mode": self.trigger_mode,
            "source": self.source,
        }


class AheadStreamBuffer:
    """Thread-safe RAM-only streaming buffer for read-only `ahead` vision pre-inference.

    Allows `gui_agent` Round 1 to attach to an already in-flight streaming vision request
    without cancelling or issuing a duplicate HTTP call, while preserving instant abort & cleanup.
    """

    def __init__(self, *, abort_token: AbortToken, model: str = ""):
        self.abort_token = abort_token
        self.model = str(model or "")
        self._cond = threading.Condition()
        self._chunks: List[str] = []
        self._raw_dict: Optional[Dict[str, Any]] = None
        self._done: bool = False
        self._error: Optional[BaseException] = None
        self._cleared: bool = False
        self.first_chunk_evt = threading.Event()
        self.done_evt = threading.Event()

    def push(self, chunk: str) -> None:
        if not isinstance(chunk, str) or not chunk:
            return
        with self._cond:
            if self._cleared or self._done:
                return
            self._chunks.append(chunk)
            self.first_chunk_evt.set()
            self._cond.notify_all()

    def set_dict_result(self, payload: Dict[str, Any]) -> None:
        with self._cond:
            if self._cleared or self._done:
                return
            self._raw_dict = dict(payload)
            self._done = True
            self.first_chunk_evt.set()
            self.done_evt.set()
            self._cond.notify_all()

    def finish(self, error: Optional[BaseException] = None) -> None:
        with self._cond:
            if not self._done:
                if error is not None and self._error is None:
                    self._error = error
                self._done = True
                self.done_evt.set()
                self._cond.notify_all()

    def clear(self) -> None:
        with self._cond:
            self._cleared = True
            self._chunks.clear()
            self._raw_dict = None
            self._done = True
            self.done_evt.set()
            self._cond.notify_all()

    def snapshot_ready_payload(self) -> Any:
        with self._cond:
            if not self._done or self._cleared or self._error is not None:
                return None
            if self._raw_dict is not None:
                return dict(self._raw_dict)
            if self._chunks:
                return "".join(self._chunks)
            return None

    def has_dict_result(self) -> bool:
        with self._cond:
            return self._raw_dict is not None

    def get_dict_result(self) -> Optional[Dict[str, Any]]:
        with self._cond:
            return dict(self._raw_dict) if self._raw_dict is not None else None

    def iter_chunks(
        self,
        *,
        external_abort: Optional[AbortToken] = None,
        is_aborted: Optional[Callable[[], bool]] = None,
        timeout_s: float = 20.0,
    ) -> Any:
        """Yield buffered and live incoming text chunks until EOF or abort."""
        ext_closer = None
        if external_abort is not None:
            def _on_ext_abort() -> None:
                try:
                    self.abort_token.cancel(reason=external_abort.reason or "aborted")
                except Exception:
                    pass
                with self._cond:
                    self._cond.notify_all()
            try:
                ext_closer = external_abort.register(_on_ext_abort)
            except Exception:
                ext_closer = None

        idx = 0
        deadline = time.monotonic() + max(0.5, float(timeout_s))
        try:
            while True:
                if (
                    self.abort_token.is_cancelled()
                    or (external_abort is not None and external_abort.is_cancelled())
                    or (is_aborted is not None and is_aborted())
                ):
                    self.abort_token.cancel(reason=(external_abort.reason if external_abort is not None else "") or "aborted")
                    raise RuntimeError("ahead_stream_aborted")
                with self._cond:
                    while idx >= len(self._chunks) and not self._done:
                        rem = deadline - time.monotonic()
                        if rem <= 0:
                            self.abort_token.cancel(reason="ahead_stream_timeout")
                            raise TimeoutError("ahead 视觉流等待超时")
                        if (
                            self.abort_token.is_cancelled()
                            or (external_abort is not None and external_abort.is_cancelled())
                            or (is_aborted is not None and is_aborted())
                        ):
                            self.abort_token.cancel(reason="aborted")
                            raise RuntimeError("ahead_stream_aborted")
                        self._cond.wait(timeout=min(0.05, rem))
                    if idx < len(self._chunks):
                        chunk = self._chunks[idx]
                        idx += 1
                    else:
                        err = self._error
                        raw_dict = dict(self._raw_dict) if self._raw_dict is not None else None
                        chunk = None
                if chunk is not None:
                    yield chunk
                    continue
                if raw_dict is not None:
                    yield json.dumps(raw_dict, ensure_ascii=False)
                    return
                if err is not None:
                    raise err
                return
        finally:
            if external_abort is not None and ext_closer is not None:
                try:
                    external_abort.unregister(ext_closer)
                except Exception:
                    pass
            # Closing early (e.g. terminal `done` line) immediately cancels upstream HTTP socket
            if not self.done_evt.is_set():
                try:
                    self.abort_token.cancel(reason="ahead_stream_closed")
                except Exception:
                    pass


@dataclass
class AheadPreflightFlight:
    """In-RAM read-only speculative visual preflight buffer (ZERO desktop action side effects)."""

    flight_id: str
    turn_id: int
    goal_hint: str
    scope: str
    created_mono: float
    expires_mono: float
    abort_epoch: int
    gui_epoch: int
    dc_epoch: int
    window_hwnd: int = 0
    frame_bbox: Optional[List[int]] = None
    capture: Optional[Dict[str, Any]] = None
    vision_raw: Any = None
    vision_stream: Optional[AheadStreamBuffer] = None
    vision_model: str = ""
    vision_error: str = ""
    vision_started: bool = False
    responses_chain: Optional[Dict[str, Any]] = None
    review_route: Optional[Dict[str, Any]] = None
    vision_timer: Optional[threading.Timer] = None
    vision_timer_seq: int = 0
    ready_evt: threading.Event = field(default_factory=threading.Event)
    vision_done_evt: threading.Event = field(default_factory=threading.Event)
    abort_token: AbortToken = field(default_factory=AbortToken)
    cancelled: bool = False
    consumed: bool = False
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def cancel_vision_timer(self) -> None:
        timer = None
        with self._lock:
            self.vision_timer_seq += 1
            timer = self.vision_timer
            self.vision_timer = None
        if timer is not None:
            try:
                timer.cancel()
            except Exception:
                pass

    def release(
        self,
        reason: str = "discarded",
        *,
        keep_capture: bool = False,
        keep_vision: bool = False,
    ) -> None:
        """Cancel any in-flight read-only prewarm and release raw_image / JPEG buffers from RAM."""
        raw_to_close = None
        timer_to_cancel = None
        stream_to_clear = None
        with self._lock:
            self.vision_timer_seq += 1
            timer_to_cancel = self.vision_timer
            self.vision_timer = None
            if not keep_vision:
                self.cancelled = True
            if not keep_capture and isinstance(self.capture, dict):
                raw_to_close = self.capture.pop("raw_image", None)
                self.capture.pop("jpeg_bytes", None)
                self.capture = None
            if not keep_capture and not keep_vision:
                self.vision_raw = None
                stream_to_clear = self.vision_stream
                self.vision_stream = None
                self.responses_chain = None
                self.review_route = None
            elif not keep_vision:
                stream_to_clear = self.vision_stream
                self.vision_stream = None
        if timer_to_cancel is not None:
            try:
                timer_to_cancel.cancel()
            except Exception:
                pass
        if not keep_vision:
            try:
                self.abort_token.cancel(reason=reason)
            except Exception:
                pass
            if stream_to_clear is not None:
                try:
                    stream_to_clear.clear()
                except Exception:
                    pass
        if raw_to_close is not None:
            close_fn = getattr(raw_to_close, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass
        self.ready_evt.set()
        if not keep_vision:
            self.vision_done_evt.set()


class SpeculativeEarlyActManager:
    """Zero-model-cost speculative starter + SayHand-style read-only `ahead` visual preflight engine."""

    def __init__(
        self,
        *,
        desktop_actions: DesktopActionManager,
        config_path: Optional[Path] = None,
        debounce_ms: int = DEFAULT_SPECULATIVE_DEBOUNCE_MS,
        dedupe_window_s: float = DEFAULT_SPECULATIVE_DEDUPE_WINDOW_S,
        is_gemini_live_active: Optional[Callable[[], bool]] = None,
        is_human_takeover: Optional[Callable[[], bool]] = None,
        is_gui_busy: Optional[Callable[[], bool]] = None,
        on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
        sync_exec: bool = False,
        screen_vision: Optional[Any] = None,
        ahead_vision_warmer: Optional[Callable[..., Any]] = None,
        get_gui_epoch: Optional[Callable[[], int]] = None,
        get_current_hwnd: Optional[Callable[[], int]] = None,
        ahead_enabled: bool = True,
        ahead_ttl_s: float = DEFAULT_AHEAD_PREFLIGHT_TTL_S,
        ahead_vision_debounce_ms: int = DEFAULT_AHEAD_VISION_DEBOUNCE_MS,
        ahead_capture_params_provider: Optional[Callable[[], Tuple[int, int]]] = None,
    ):
        self.desktop_actions = desktop_actions
        self.config_path = Path(config_path) if config_path is not None else None
        self.debounce_ms = max(20, min(1500, int(debounce_ms)))
        self.dedupe_window_s = max(1.0, min(60.0, float(dedupe_window_s)))
        self._is_gemini_live_active = is_gemini_live_active or (lambda: True)
        self._is_human_takeover = is_human_takeover or (lambda: False)
        self._is_gui_busy = is_gui_busy or (lambda: False)
        self._on_event = on_event
        self._sync_exec = bool(sync_exec)
        self._screen_vision = screen_vision
        self._ahead_vision_warmer = ahead_vision_warmer
        self._get_gui_epoch = get_gui_epoch or (lambda: 0)
        self._get_current_hwnd = get_current_hwnd
        self.ahead_enabled: bool = bool(ahead_enabled)
        self.ahead_ttl_s: float = max(0.2, min(30.0, float(ahead_ttl_s)))
        self.ahead_vision_debounce_ms: int = max(0, min(1500, int(ahead_vision_debounce_ms)))
        self._ahead_capture_params_provider = ahead_capture_params_provider

        self._lock = threading.RLock()
        self._exec_lock = threading.Lock()
        self._in_flight_evt = threading.Event()
        self._in_flight_evt.set()

        self.enabled: bool = True
        self._closed: bool = False
        self._emergency_stopped: bool = False
        self._emergency_stop_reason: str = ""
        self._abort_epoch: int = 0
        self._turn_unverified = False

        # Active turn state
        self._turn_id: int = 1
        self._turn_text: str = ""
        self._turn_negated: bool = False
        self._turn_negation_counted: bool = False
        self._turn_executed_keys: set[Tuple[str, str]] = set()
        self._turn_operate_arrived: bool = False
        self._timer_seq: int = 0
        self._pending_timer: Optional[threading.Timer] = None
        self._pending_candidate: Optional[SpeculativeCandidate] = None

        # Active read-only `ahead` preflight buffer (in RAM only, zero side effects)
        self._ahead_flight: Optional[AheadPreflightFlight] = None

        # Recent 10-second speculative action ledger (shared with gui_agent.py)
        self._recent_actions: List[SpeculativeActionRecord] = []
        self._last_speculative_action: Optional[Dict[str, Any]] = None

        # Stats
        self._stats: Dict[str, int] = {
            "speculative_hits": 0,
            "speculative_skipped_dedupe": 0,
            "speculative_blocked_negation": 0,
            "speculative_skipped_ambiguous": 0,
            "speculative_blocked_guardrail": 0,
            "speculative_reused_by_gui_agent": 0,
            "ahead_started": 0,
            "ahead_hits": 0,
            "ahead_frame_reused": 0,
            "ahead_plan_reused": 0,
            "ahead_discarded": 0,
        }

        self._load()

    # ── Independent Persistence (NEVER touches desktop-control.json) ─────────────

    def _load(self) -> None:
        if self.config_path is None:
            return
        try:
            if not self.config_path.is_file():
                return
            data = json.loads(self.config_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("speculative_early_act_enabled"), bool):
                self.enabled = bool(data["speculative_early_act_enabled"])
        except (OSError, ValueError):
            pass

    def _save_locked(self) -> None:
        if self.config_path is None:
            return
        try:
            self.config_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.config_path.with_suffix(".tmp")
            payload = {
                "version": SPECULATIVE_EARLY_ACT_VERSION,
                "speculative_early_act_enabled": bool(self.enabled),
            }
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            tmp.replace(self.config_path)
        except OSError:
            pass

    def set_enabled(self, enabled: bool) -> Dict[str, Any]:
        if type(enabled) is not bool:
            raise ValueError("speculative_early_act_enabled 必须为布尔值。")
        flight_to_release: Optional[AheadPreflightFlight] = None
        with self._lock:
            self.enabled = enabled
            if not enabled:
                self._abort_epoch += 1
                self._cancel_pending_timer_locked()
                flight_to_release = self._pop_ahead_locked(count_discard=True)
            self._save_locked()
        if flight_to_release is not None:
            flight_to_release.release(reason="speculative_disabled")
        return self.snapshot()

    # ── Lifecycle & Guardrail Control ────────────────────────────────────────────

    def _pop_ahead_locked(self, *, count_discard: bool = False) -> Optional[AheadPreflightFlight]:
        flight = self._ahead_flight
        self._ahead_flight = None
        if flight is not None and count_discard and not flight.consumed:
            self._stats["ahead_discarded"] += 1
        return flight

    def discard_ahead(self, reason: str = "discarded") -> bool:
        """Silently discard any buffered `ahead` preflight frame/vision result and free RAM immediately."""
        with self._lock:
            flight = self._pop_ahead_locked(count_discard=True)
        if flight is None:
            return False
        flight.release(reason=reason)
        return True

    def mark_operate_desktop_arrived(self) -> None:
        """Signal that `operate_desktop` has been invoked for the current turn so turnComplete won't prematurely drop `ahead`."""
        with self._lock:
            self._turn_operate_arrived = True

    def has_active_ahead(self) -> bool:
        with self._lock:
            f = self._ahead_flight
            return bool(f is not None and not f.cancelled and not f.consumed and time.monotonic() <= f.expires_mono)

    def _cancel_pending_timer_locked(self) -> None:
        self._timer_seq += 1
        t = self._pending_timer
        self._pending_timer = None
        self._pending_candidate = None
        if t is not None:
            try:
                t.cancel()
            except Exception:
                pass

    def reset_turn(self, *, clear_emergency: bool = False, preserve_unverified: bool = False) -> None:
        """Start a fresh user turn or close out turn text on turnComplete.

        When `preserve_unverified=True` (used by turnComplete / disconnect), an already-launched
        reversible starter is allowed to finish instead of being aborted mid-flight, while any
        genuinely unverified starter receipt is preserved until the next user turn.
        Any unclaimed `ahead` preflight (e.g. pure chitchat that never dispatched `operate_desktop`)
        is immediately discarded and freed.
        """
        flight_to_release: Optional[AheadPreflightFlight] = None
        with self._lock:
            self._cancel_pending_timer_locked()
            if not preserve_unverified:
                self._turn_id += 1
                flight_to_release = self._pop_ahead_locked(count_discard=True)
            elif not self._turn_operate_arrived:
                flight_to_release = self._pop_ahead_locked(count_discard=True)
            self._turn_text = ""
            self._turn_negated = False
            self._turn_negation_counted = False
            self._turn_executed_keys.clear()
            self._turn_operate_arrived = False
            self._turn_unverified = bool(preserve_unverified and self._turn_unverified)
            if clear_emergency:
                self._emergency_stopped = False
                self._emergency_stop_reason = ""
        if flight_to_release is not None:
            flight_to_release.release(reason="turn_reset_or_chitchat")

    def cancel_active(self, reason: str = "live_interrupted") -> Dict[str, Any]:
        """Cancel any pending debounce timer, `ahead` preflight, or in-flight starter without latching emergency_stopped."""
        flight_to_release: Optional[AheadPreflightFlight] = None
        with self._lock:
            self._abort_epoch += 1
            self._turn_id += 1
            self._turn_text = ""
            self._turn_negated = False
            self._turn_negation_counted = False
            self._turn_executed_keys.clear()
            self._turn_operate_arrived = False
            self._turn_unverified = False
            had_pending = self._pending_timer is not None
            self._cancel_pending_timer_locked()
            flight_to_release = self._pop_ahead_locked(count_discard=True)
        if flight_to_release is not None:
            flight_to_release.release(reason=str(reason or "live_interrupted"))
        return {
            "ok": True,
            "emergency_stopped": bool(self._emergency_stopped),
            "reason": str(reason or "live_interrupted"),
            "cancelled_pending_timer": had_pending,
            "discarded_ahead": flight_to_release is not None,
        }

    def emergency_stop(self, reason: str = "manual_emergency_stop") -> Dict[str, Any]:
        """Immediately cancel any pending debounce timer / `ahead` preflight and block further speculation."""
        flight_to_release: Optional[AheadPreflightFlight] = None
        with self._lock:
            self._abort_epoch += 1
            self._emergency_stopped = True
            self._emergency_stop_reason = str(reason or "manual_emergency_stop")
            had_pending = self._pending_timer is not None
            self._cancel_pending_timer_locked()
            flight_to_release = self._pop_ahead_locked(count_discard=True)
        if flight_to_release is not None:
            flight_to_release.release(reason=str(reason or "manual_emergency_stop"))
        return {
            "ok": True,
            "emergency_stopped": True,
            "reason": str(reason or "manual_emergency_stop"),
            "cancelled_pending_timer": had_pending,
            "discarded_ahead": flight_to_release is not None,
        }

    def clear_emergency_stop(self) -> None:
        with self._lock:
            self._emergency_stopped = False
            self._emergency_stop_reason = ""

    def close(self) -> None:
        flight_to_release: Optional[AheadPreflightFlight] = None
        with self._lock:
            self._closed = True
            self._cancel_pending_timer_locked()
            flight_to_release = self._pop_ahead_locked(count_discard=True)
        if flight_to_release is not None:
            flight_to_release.release(reason="closed")

    def wait_if_in_flight(self, timeout_s: float = 0.45) -> bool:
        """Wait briefly if a speculative starter action is currently executing."""
        if not self._in_flight_evt.wait(timeout=max(0.0, float(timeout_s))):
            return False
        with self._lock:
            return not self._turn_unverified

    # ── Known App Catalog (SAFE_APP_SPECS + L1 Windows + Cached L2 AppIndex) ─────

    def _build_known_app_catalog(self) -> List[Tuple[str, str, str]]:
        """Return `(alias_lower, canonical_target, display_name)` sorted by alias length DESC."""
        entries: Dict[str, Tuple[str, str]] = {}

        # 1. Built-in SAFE_APP_SPECS synonym table
        for canon, spec in SAFE_APP_SPECS.items():
            disp = str(spec.get("display_name") or canon)
            for al in (canon, *(str(a) for a in spec.get("aliases", ()))):
                al_clean = al.strip().lower()
                if not al_clean or al_clean in _AMBIGUOUS_SPECULATIVE_ALIASES:
                    continue
                entries.setdefault(al_clean, (canon, disp))

        # 2. Extra well-known explicit app aliases (e.g. 高德地图 / 百度地图)
        for canon, (disp, aliases) in _EXTRA_SPECULATIVE_APP_ALIASES.items():
            for al in aliases:
                al_clean = al.strip().lower()
                if al_clean and al_clean not in _AMBIGUOUS_SPECULATIVE_ALIASES:
                    entries.setdefault(al_clean, (canon, disp))

        # 3. L1 running non-shell windows (read-only)
        executor = getattr(self.desktop_actions, "_executor", None)
        if executor is not None:
            list_fn = getattr(executor, "list_windows", None)
            if callable(list_fn):
                try:
                    wins = list_fn("") or []
                except Exception:
                    wins = []
                for w in wins:
                    if not isinstance(w, dict):
                        continue
                    if is_protected_shell_window(w) or is_self_parasite_window(w):
                        continue
                    proc = str(w.get("process_name") or "").strip()
                    title = str(w.get("title") or "").strip()
                    if proc:
                        stem = proc[:-4] if proc.lower().endswith(".exe") else proc
                        stem_l = stem.lower()
                        if len(stem_l) >= 2 and stem_l not in _AMBIGUOUS_SPECULATIVE_ALIASES:
                            bad, _ = is_dangerous_app_request(stem)
                            if not bad:
                                canon, disp = canonicalize_speculative_target("open_app", stem)
                                entries.setdefault(stem_l, (canon, disp or stem))
                    if title and len(title) <= 24:
                        t_l = title.lower()
                        if len(t_l) >= 2 and t_l not in _AMBIGUOUS_SPECULATIVE_ALIASES:
                            bad, _ = is_dangerous_app_request(title)
                            if not bad:
                                canon, disp = canonicalize_speculative_target("open_app", title)
                                entries.setdefault(t_l, (canon, disp or title))

            # 4. L2 AppIndex entries (ONLY non-blocking: already cached OR custom test provider!)
            app_index = getattr(executor, "app_index", None) or getattr(executor, "_app_index", None)
            if app_index is not None:
                l2_entries: List[Dict[str, Any]] = []
                try:
                    stats = app_index.stats()
                    if stats.get("has_custom_provider") or (stats.get("entry_count", 0) > 0):
                        l2_entries = list(app_index.get_entries() or [])
                except Exception:
                    l2_entries = []
                for ent in l2_entries:
                    if not isinstance(ent, dict):
                        continue
                    name = str(ent.get("name") or "").strip()
                    if not name:
                        continue
                    bad, _ = is_dangerous_app_request(name)
                    if bad:
                        continue
                    canon, disp = canonicalize_speculative_target("open_app", name)
                    for al in (name, *(str(a) for a in (ent.get("aliases") or ()))):
                        al_l = al.strip().lower()
                        if len(al_l) < 2 or al_l in _AMBIGUOUS_SPECULATIVE_ALIASES:
                            continue
                        entries.setdefault(al_l, (canon, disp or name))

        # 5. Dynamic generic '浏览器'/'browser' resolution (running -> default -> discovered; never hardcoded)
        resolve_browser = getattr(self.desktop_actions, "resolve_generic_browser", None)
        if callable(resolve_browser):
            try:
                bmeta = resolve_browser()
            except Exception:
                bmeta = None
            if isinstance(bmeta, dict) and bmeta.get("canonical"):
                b_canon = str(bmeta["canonical"]).strip().lower()
                b_disp = str(bmeta.get("display_name") or b_canon).strip()
                entries["浏览器"] = (b_canon, b_disp)
                entries["browser"] = (b_canon, b_disp)

        # Sort longest alias first so "谷歌浏览器" beats "谷歌" and "qq音乐" beats "qq"
        sorted_items = sorted(entries.items(), key=lambda kv: (-len(kv[0]), kv[0]))
        return [(al, pair[0], pair[1]) for al, pair in sorted_items]

    @staticmethod
    def _match_prefix_entity(
        rest: str,
        catalog: Sequence[Tuple[str, str, str]],
        *,
        finished: bool,
    ) -> Optional[Tuple[str, str, str, bool, str]]:
        """Match a known app/window alias strictly at the START of `rest`.

        Returns `(raw_matched, canonical, display_name, needs_debounce, trigger_mode)` or `None`.
        """
        if not rest:
            return None
        rest_l = rest.lower()
        all_aliases = [item[0] for item in catalog]

        for al, canon, disp in catalog:
            if not rest_l.startswith(al):
                continue
            end = len(al)
            matched_raw = rest[:end]
            after = rest[end:]
            after_l = rest_l[end:]

            # If alias ends with ASCII alnum and next char is ASCII alnum (e.g. "qq" in "qqmusic"), skip!
            if al[-1].isascii() and al[-1].isalnum() and after and after[0].isascii() and after[0].isalnum():
                continue

            # Check if a longer known alias starts with `al` (e.g. "qq" -> "qq音乐" / "qq 音乐", "谷歌" -> "谷歌浏览器")
            has_longer_extension = any(
                other != al and other.startswith(al)
                for other in all_aliases
            )

            # Case 1: Remainder is empty (end of current partial transcript)
            if not after:
                if finished:
                    return matched_raw, canon, disp, False, "finished"
                return matched_raw, canon, disp, True, "debounce"

            # Case 2: Remainder is pure whitespace (user may still say "QQ 音乐" or "VS Code")
            if not after.strip():
                if finished:
                    return matched_raw, canon, disp, False, "finished"
                return matched_raw, canon, disp, True, "debounce"

            # Case 3: Remainder starts with whitespace followed by non-space text
            if after[0].isspace():
                after_ws_l = after_l.lstrip()
                # Check if `al + " " + after_ws_l` is a prefix of a longer alias (e.g. "qq " + "音")
                if has_longer_extension:
                    probe = al + " " + after_ws_l
                    if any(other.startswith(probe) for other in all_aliases if other != al):
                        return None
                if _BOUNDARY_AFTER_ENTITY_RE.match(after_ws_l):
                    return matched_raw, canon, disp, False, "boundary"
                # Whitespace + next word after a non-extending alias confirms word boundary
                if not has_longer_extension:
                    return matched_raw, canon, disp, False, "boundary"
                if finished:
                    return matched_raw, canon, disp, False, "finished"
                return matched_raw, canon, disp, True, "debounce"

            # Case 4: Remainder starts directly with a clear continuation / punctuation boundary
            if _BOUNDARY_AFTER_ENTITY_RE.match(after):
                return matched_raw, canon, disp, False, "boundary"

            # Case 5: Remainder starts with a non-boundary fragment (e.g. "打开QQ音" -> remainder "音")
            # DO NOT match truncated mid-word entity!
            return None

        return None

    # ── Parsing Partial Utterance ────────────────────────────────────────────────

    def parse_candidate(self, text: str, *, finished: bool = False) -> Tuple[Optional[SpeculativeCandidate], str]:
        """Parse an incremental user utterance for a strictly safe, reversible starter action.

        Returns `(candidate, reason)` where `reason` is:
          - `"matched"` when a safe candidate was extracted
          - `"negated"` when negation words suppress speculation
          - `"irreversible"` when destructive/side-effect verbs are present
          - `"unsafe_url"` when a dangerous URL scheme was rejected
          - `"none"` when no safe starter matches yet
        """
        clean = str(text or "").strip()
        if not clean:
            return None, "none"

        # 1. Negation check FIRST (strictly suppress any negated utterance!)
        if _NEGATION_RE.search(clean):
            return None, "negated"

        # 2. Irreversible / destructive prefix guard
        if _IRREVERSIBLE_PREFIX_RE.match(clean):
            return None, "irreversible"

        # Strip optional leading polite / filler words
        body = _LEADING_FILLER_RE.sub("", clean).strip()
        if not body:
            return None, "none"

        # 3. Unified slim reversible starter extraction (open_url | focus_window | open_app)
        m_verb = _STARTER_VERB_RE.match(body)
        if not m_verb:
            return None, "none"

        rest = body[m_verb.end():].strip()
        if not rest:
            return None, "none"

        is_focus = bool(m_verb.group("focus"))
        is_open = bool(m_verb.group("open"))
        is_url_only = bool(m_verb.group("url"))

        # 3a. Direct safe URL / complete common TLD domain (`open_url`)
        if is_open or is_url_only:
            if _UNSAFE_URL_SCHEME_RE.match(rest):
                return None, "unsafe_url"
            m_u = _SAFE_EXPLICIT_URL_PREFIX_RE.match(rest)
            if m_u:
                raw_url = m_u.group("url")
                after_u = rest[m_u.end():]
                # Reject mid-domain continuation like ".comx" or ".com.foo"
                if after_u and (after_u[0].isascii() and (after_u[0].isalnum() or after_u[0] in (".", "-", "_"))):
                    return None, "none"
                norm = normalize_speculative_url(raw_url)
                if norm is None:
                    return None, "unsafe_url"
                full_url, canon_url, disp_url = norm
                if not after_u:
                    needs_deb = not finished
                    trig = "finished" if finished else "debounce"
                elif after_u[0].isspace() or _BOUNDARY_AFTER_ENTITY_RE.match(after_u):
                    needs_deb = False
                    trig = "boundary"
                else:
                    return None, "none"
                return (
                    SpeculativeCandidate(
                        action_type="open_url",
                        raw_target=full_url,
                        canonical_target=canon_url,
                        display_name=disp_url,
                        needs_debounce=needs_deb,
                        trigger_mode=trig,
                        matched_phrase=f"{m_verb.group(0)}{raw_url}".strip(),
                    ),
                    "matched",
                )
            if is_url_only:
                return None, "none"

        # 3b. Dynamic catalog match (`focus_window` or `open_app`)
        catalog = self._build_known_app_catalog()
        hit = self._match_prefix_entity(rest, catalog, finished=finished)
        if hit is not None:
            raw_m, canon, disp, needs_deb, trig = hit
            bad, _ = is_dangerous_app_request(raw_m)
            if bad:
                return None, "irreversible"
            act_type = "focus_window" if is_focus else "open_app"
            return (
                SpeculativeCandidate(
                    action_type=act_type,
                    raw_target=raw_m,
                    canonical_target=canon,
                    display_name=disp,
                    needs_debounce=needs_deb,
                    trigger_mode=trig,
                    matched_phrase=f"{m_verb.group(0)}{raw_m}".strip(),
                ),
                "matched",
            )

        return None, "none"

    # ── Guardrail & Dedupe Checks ────────────────────────────────────────────────

    def _guardrail_block_reason(self) -> Optional[str]:
        if self._closed:
            return "closed"
        if not self.enabled:
            return "speculative_disabled"
        if not self._is_gemini_live_active():
            return "not_gemini_live"
        if not self.desktop_actions.desktop_control_enabled:
            return "desktop_control_disabled"
        if self._turn_unverified:
            return "starter_unverified"
        if self._emergency_stopped or self.desktop_actions.is_emergency_stopped:
            return "emergency_stopped"
        if self._is_human_takeover():
            return "human_takeover"
        if self._is_gui_busy():
            return "gui_busy"
        return None

    def _prune_recent_locked(self, now_mono: Optional[float] = None) -> None:
        now = time.monotonic() if now_mono is None else float(now_mono)
        cutoff = now - self.dedupe_window_s
        if self._recent_actions:
            self._recent_actions = [r for r in self._recent_actions if r.timestamp_mono >= cutoff]

    def _is_duplicate_locked(self, action_type: str, canonical_target: str, turn_id: int) -> bool:
        key = (action_type, canonical_target)
        if key in self._turn_executed_keys:
            return True
        now = time.monotonic()
        self._prune_recent_locked(now)
        for rec in self._recent_actions:
            if not rec.ok:
                continue
            if rec.action_type == action_type and rec.canonical_target == canonical_target:
                return True
            # If open_app already opened & brought the app to front, skip redundant focus_window
            if action_type == "focus_window" and rec.action_type == "open_app" and rec.canonical_target == canonical_target:
                return True
        return False

    # ── Streaming Feed Entrypoint ────────────────────────────────────────────────

    def feed_partial(
        self,
        text: str,
        *,
        finished: bool = False,
        new_turn: bool = False,
    ) -> Dict[str, Any]:
        """Process cumulative partial `inputTranscription` text from Gemini Live.

        Always non-blocking (schedules debounce or lightweight background execution
        unless `sync_exec=True` is set for deterministic tests).
        """
        clean = str(text or "").strip()
        with self._lock:
            if new_turn:
                self.reset_turn()

            # Check hard guardrails first
            block_reason = self._guardrail_block_reason()
            if block_reason is not None:
                self._cancel_pending_timer_locked()
                if block_reason in ("speculative_disabled", "desktop_control_disabled", "emergency_stopped", "human_takeover"):
                    self._stats["speculative_blocked_guardrail"] += 1
                return {"action": "blocked", "reason": block_reason}

            if not clean:
                return {"action": "ignored", "reason": "empty"}

            # Ignore identical repeated partial frames unless transitioning to finished=True
            if clean == self._turn_text and not finished:
                return {"action": "ignored", "reason": "unchanged"}
            self._turn_text = clean

            # If this turn was already suppressed by negation, stay suppressed
            if self._turn_negated:
                self._cancel_pending_timer_locked()
                neg_flight = self._pop_ahead_locked(count_discard=True)
                if neg_flight is not None:
                    neg_flight.release(reason="turn_negated")
                if not self._turn_negation_counted and _POTENTIAL_STARTER_CUE_RE.search(clean):
                    self._turn_negation_counted = True
                    self._stats["speculative_blocked_negation"] += 1
                    self._emit_event(
                        {
                            "status": "blocked_negation",
                            "action_type": "",
                            "canonical_target": "",
                            "display_name": "",
                            "summary": "检测到否定词，已抑制半句抢跑",
                            "timestamp": round(time.time(), 3),
                        }
                    )
                return {"action": "blocked_negation", "reason": "turn_already_negated"}

            cand, parse_reason = self.parse_candidate(clean, finished=finished)

            if parse_reason == "negated":
                had_pending = self._pending_timer is not None
                self._cancel_pending_timer_locked()
                neg_flight = self._pop_ahead_locked(count_discard=True)
                if neg_flight is not None:
                    neg_flight.release(reason="negation_detected")
                self._turn_negated = True
                if not self._turn_negation_counted and (had_pending or _POTENTIAL_STARTER_CUE_RE.search(clean)):
                    self._turn_negation_counted = True
                    self._stats["speculative_blocked_negation"] += 1
                    evt = {
                        "status": "blocked_negation",
                        "action_type": "",
                        "canonical_target": "",
                        "display_name": "",
                        "summary": "检测到否定词，已抑制半句抢跑",
                        "timestamp": round(time.time(), 3),
                    }
                    self._emit_event(evt)
                return {"action": "blocked_negation", "reason": "negation_detected"}

            if cand is None:
                self._cancel_pending_timer_locked()
                ahead_started = False
                ahead_evt: Optional[Dict[str, Any]] = None
                if parse_reason != "unsafe_url":
                    ahead_started = self._maybe_schedule_ahead_locked(clean, finished=bool(finished))
                    if ahead_started and self._ahead_flight is not None:
                        fl = self._ahead_flight
                        ahead_evt = {
                            "status": "ahead_started",
                            "action_type": "ahead_preflight",
                            "canonical_target": fl.scope,
                            "display_name": fl.goal_hint[:48],
                            "flight_id": fl.flight_id,
                            "summary": f"抢跑预热：{fl.goal_hint[:48]}",
                            "timestamp": round(time.time(), 3),
                        }
                out_ignored: Dict[str, Any] = {"action": "ignored", "reason": parse_reason}
                if ahead_started:
                    out_ignored["ahead_started"] = True
                if ahead_evt is not None:
                    self._emit_event(ahead_evt)
                return out_ignored

            # A reversible starter is about to mutate foreground window state, so drop any pre-launch ahead frame
            stale_pre = self._pop_ahead_locked(count_discard=True)
            if stale_pre is not None:
                stale_pre.release(reason="superseded_by_starter")

            # Same-turn / 10-second deduplication check
            if self._is_duplicate_locked(cand.action_type, cand.canonical_target, self._turn_id):
                self._cancel_pending_timer_locked()
                self._stats["speculative_skipped_dedupe"] += 1
                return {
                    "action": "skipped_dedupe",
                    "action_type": cand.action_type,
                    "canonical_target": cand.canonical_target,
                }

            turn_id = self._turn_id
            abort_epoch = self._abort_epoch
            task = DesktopTask(self.desktop_actions, lambda: (
                self._closed or not self.enabled or self._abort_epoch != abort_epoch
                or self._turn_id != turn_id or self._turn_negated
            ))

            if not cand.needs_debounce:
                self._cancel_pending_timer_locked()
                self._schedule_execution_locked(cand, turn_id=turn_id, task=task)
                return {
                    "action": "triggered",
                    "trigger_mode": cand.trigger_mode,
                    "action_type": cand.action_type,
                    "canonical_target": cand.canonical_target,
                    "display_name": cand.display_name,
                }

            # Needs ~220ms stability debounce (cancels previous timer if candidate/text changed)
            self._cancel_pending_timer_locked()
            seq = self._timer_seq
            self._pending_candidate = cand
            delay_s = self.debounce_ms / 1000.0

            def _on_debounce_fire() -> None:
                with self._lock:
                    if seq != self._timer_seq or self._closed:
                        return
                    self._pending_timer = None
                    self._pending_candidate = None
                    if self._turn_id != turn_id or self._abort_epoch != abort_epoch or self._turn_negated:
                        return
                    if self._guardrail_block_reason() is not None:
                        return
                    if self._is_duplicate_locked(cand.action_type, cand.canonical_target, turn_id):
                        self._stats["speculative_skipped_dedupe"] += 1
                        return
                self._execute_candidate(cand, turn_id=turn_id, task=task)

            timer = threading.Timer(delay_s, _on_debounce_fire)
            timer.daemon = True
            timer.name = f"speculative-debounce-{seq}"
            self._pending_timer = timer
            timer.start()
            return {
                "action": "debouncing",
                "debounce_ms": self.debounce_ms,
                "action_type": cand.action_type,
                "canonical_target": cand.canonical_target,
                "display_name": cand.display_name,
            }

    def feed_chunk(self, chunk: str, *, finished: bool = False, new_turn: bool = False) -> Dict[str, Any]:
        """Convenience incremental chunk feeder (supports either delta chunks or cumulative text)."""
        piece = str(chunk or "")
        with self._lock:
            if new_turn:
                self.reset_turn()
            if not piece:
                accumulated = self._turn_text
            elif self._turn_text and piece.startswith(self._turn_text):
                accumulated = piece
            else:
                accumulated = self._turn_text + piece
        return self.feed_partial(accumulated, finished=finished, new_turn=False)

    # ── Safe Execution Worker ────────────────────────────────────────────────────

    def _schedule_execution_locked(
        self,
        cand: SpeculativeCandidate,
        *,
        turn_id: int,
        task: DesktopTask,
    ) -> None:
        # Mark in-flight immediately so a fast-arriving operate_desktop can synchronize cleanly
        self._in_flight_evt.clear()
        if self._sync_exec:
            self._execute_candidate(cand, turn_id=turn_id, task=task)
            return

        def _runner() -> None:
            self._execute_candidate(cand, turn_id=turn_id, task=task)

        threading.Thread(
            target=_runner,
            name=f"speculative-act-{cand.action_type}-{cand.canonical_target[:16]}",
            daemon=True,
        ).start()

    def _execute_candidate(
        self,
        cand: SpeculativeCandidate,
        *,
        turn_id: int,
        task: DesktopTask,
    ) -> Optional[Dict[str, Any]]:
        self._in_flight_evt.clear()
        try:
            with self._exec_lock, self.desktop_actions.bind_task(task):
                with self._lock:
                    if task.aborted():
                        return None
                    if self._guardrail_block_reason() is not None:
                        return None
                    if self._is_duplicate_locked(cand.action_type, cand.canonical_target, turn_id):
                        self._stats["speculative_skipped_dedupe"] += 1
                        return None

                # Double-check disambiguation for focus_window BEFORE invoking desktop_focus_window
                # so multi-window ambiguity silently skips without emitting mid-speech popups!
                if cand.action_type == "focus_window":
                    executor = getattr(self.desktop_actions, "_executor", None)
                    list_fn = getattr(executor, "list_windows", None)
                    if not callable(list_fn):
                        return None
                    try:
                        all_wins = list_fn("") or []
                    except Exception:
                        all_wins = []
                    matches = find_matching_windows(all_wins, cand.raw_target, skip_shell=True, skip_self=True)
                    if not matches or should_disambiguate_windows(matches, cand.raw_target):
                        with self._lock:
                            self._stats["speculative_skipped_ambiguous"] += 1
                        return {"ok": False, "skipped": True, "reason": "ambiguous_or_missing_window"}

                if task.check(require_focus=False, require_pointer_still=False) or self._guardrail_block_reason() is not None:
                    return None
                # Execute strictly reversible single action via desktop_actions
                if cand.action_type == "open_app":
                    res = self.desktop_actions.desktop_open_app(cand.raw_target)
                    verb_label = "已提前拉起"
                elif cand.action_type == "focus_window":
                    res = self.desktop_actions.desktop_focus_window(cand.raw_target)
                    verb_label = "已提前切窗"
                elif cand.action_type == "open_url":
                    res = self.desktop_actions.desktop_open_url(cand.raw_target)
                    verb_label = "已提前打开"
                else:
                    return None

                ok = bool(isinstance(res, dict) and res.get("ok"))
                if not ok:
                    if not isinstance(res, dict) or res.get("result_unknown"):
                        with self._lock:
                            if not task.aborted() and turn_id == self._turn_id:
                                self._turn_unverified = True
                    return res

                disp_name = cand.display_name
                if cand.action_type == "open_app" and isinstance(res, dict) and res.get("app_name"):
                    disp_name = str(res["app_name"])
                elif cand.action_type == "focus_window" and isinstance(res, dict) and res.get("title"):
                    disp_name = str(res["title"])[:48]

                summary = f"{verb_label}：{disp_name}（等待后续指令）"
                now_mono = time.monotonic()
                now_wall = time.time()
                rec = SpeculativeActionRecord(
                    action_type=cand.action_type,
                    canonical_target=cand.canonical_target,
                    display_name=disp_name,
                    raw_target=cand.raw_target,
                    turn_id=turn_id,
                    timestamp_mono=now_mono,
                    timestamp_wall=now_wall,
                    ok=True,
                    summary=summary,
                    trigger_mode=cand.trigger_mode,
                    source=str((res or {}).get("source") or ""),
                )

                with self._lock:
                    if task.aborted():
                        return None
                    self._prune_recent_locked(now_mono)
                    self._recent_actions.append(rec)
                    if len(self._recent_actions) > MAX_RECENT_SPECULATIVE_ACTIONS:
                        self._recent_actions = self._recent_actions[-MAX_RECENT_SPECULATIVE_ACTIONS:]
                    self._turn_executed_keys.add((cand.action_type, cand.canonical_target))
                    self._stats["speculative_hits"] += 1
                    pub = rec.to_public_dict(now_mono)
                    self._last_speculative_action = pub

                evt = {
                    "status": "executed",
                    "action_type": cand.action_type,
                    "canonical_target": cand.canonical_target,
                    "display_name": disp_name,
                    "raw_target": cand.raw_target,
                    "trigger_mode": cand.trigger_mode,
                    "summary": summary,
                    "timestamp": round(now_wall, 3),
                }
                self._emit_event(evt)
                return {**res, "speculative": True, "speculative_action": pub}
        finally:
            self._in_flight_evt.set()

    def _emit_event(self, evt: Dict[str, Any]) -> None:
        if self._on_event is not None:
            try:
                self._on_event(dict(evt))
            except Exception:
                pass

    # ── Handoff API for gui_agent.py ─────────────────────────────────────────────

    def get_recent_actions(self, *, max_age_s: Optional[float] = None) -> List[Dict[str, Any]]:
        """Return successful speculative actions completed within the last `max_age_s` seconds (default 10s)."""
        window = self.dedupe_window_s if max_age_s is None else max(0.0, float(max_age_s))
        now = time.monotonic()
        with self._lock:
            self._prune_recent_locked(now)
            out = [
                r.to_public_dict(now)
                for r in self._recent_actions
                if r.ok and (now - r.timestamp_mono) <= window
            ]
        return out

    def match_recent_action(
        self,
        action_type: str,
        target: str,
        *,
        max_age_s: Optional[float] = None,
    ) -> Optional[Dict[str, Any]]:
        """Check whether `(action_type, target)` was already completed speculatively within 10s."""
        canon, _disp = canonicalize_speculative_target(action_type, target)
        if not canon:
            return None
        recent = self.get_recent_actions(max_age_s=max_age_s)
        for rec in reversed(recent):
            if rec["action_type"] == action_type and rec["canonical_target"] == canon:
                return rec
            if action_type == "focus_window" and rec["action_type"] == "open_app" and rec["canonical_target"] == canon:
                return rec
            if action_type == "open_app" and rec["action_type"] == "focus_window" and rec["canonical_target"] == canon:
                return rec
        return None

    def record_dedupe_reuse(self, rec: Optional[Dict[str, Any]] = None) -> None:
        """Record that `gui_agent` reused a recent speculative starter and skipped re-executing it."""
        with self._lock:
            self._stats["speculative_skipped_dedupe"] += 1
            self._stats["speculative_reused_by_gui_agent"] += 1

    def build_gui_agent_context_section(self, *, max_age_s: Optional[float] = None) -> str:
        """Build a concise Round-1 visual prompt section informing `gui_agent` of pre-completed steps."""
        recent = self.get_recent_actions(max_age_s=max_age_s)
        if not recent:
            return ""
        action_labels = {
            "open_app": "已打开并置前应用",
            "focus_window": "已切换并置前窗口",
            "open_url": "已打开网址",
        }
        lines = ["前置起手抢跑已完成（无需重复打开/切换，请直接观察当前画面执行用户的后续目标）:"]
        for rec in recent[-3:]:
            lbl = action_labels.get(rec["action_type"], rec["action_type"])
            lines.append(
                f"- {lbl}：{rec['display_name']}（{rec['canonical_target']}，约 {rec['age_s']:.1f}s 前已完成）"
            )
        return "\n".join(lines)

    # ── SayHand-Style Read-Only `ahead` Visual Preflight (Zero Side Effects) ─────

    def _resolve_live_hwnd(self) -> int:
        if self._get_current_hwnd is not None:
            try:
                return int(self._get_current_hwnd() or 0)
            except Exception:
                return 0
        fg_fn = getattr(self.desktop_actions, "get_foreground_business_window", None)
        if callable(fg_fn):
            try:
                w = fg_fn()
                if isinstance(w, dict):
                    return int(w.get("hwnd") or 0)
            except Exception:
                pass
        return 0

    def set_ahead_vision_warmer(self, warmer: Optional[Callable[..., Any]]) -> None:
        with self._lock:
            self._ahead_vision_warmer = warmer

    def set_ahead_capture_params_provider(self, provider: Optional[Callable[[], Tuple[int, int]]]) -> None:
        with self._lock:
            self._ahead_capture_params_provider = provider

    def _resolve_ahead_capture_params(self) -> Tuple[int, int]:
        prov = self._ahead_capture_params_provider
        if callable(prov):
            try:
                mw, jq = prov()
                return max(480, min(2560, int(mw))), max(30, min(95, int(jq)))
            except Exception:
                pass
        return DEFAULT_AHEAD_CAPTURE_MAX_WIDTH, DEFAULT_AHEAD_CAPTURE_QUALITY

    def _arm_ahead_vision_timer(self, flight: AheadPreflightFlight, *, immediate: bool = False) -> None:
        """Schedule read-only vision pre-inference after short debounce (~230ms) or immediately."""
        warmer = self._ahead_vision_warmer
        if not callable(warmer):
            return
        with flight._lock:
            if flight.cancelled or flight.consumed or flight.vision_started:
                return
            flight.vision_timer_seq += 1
            seq = flight.vision_timer_seq
            old_timer = flight.vision_timer
            flight.vision_timer = None
            has_cap = isinstance(flight.capture, dict) and bool(flight.capture.get("jpeg_bytes"))
        if old_timer is not None:
            try:
                old_timer.cancel()
            except Exception:
                pass

        if immediate or self._sync_exec or self.ahead_vision_debounce_ms <= 0:
            if not has_cap:
                return
            if self._sync_exec:
                self._run_ahead_vision_warm(flight)
            else:
                threading.Thread(
                    target=self._run_ahead_vision_warm,
                    args=(flight,),
                    name=f"speculative-ahead-vis-{flight.flight_id}",
                    daemon=True,
                ).start()
            return

        delay_s = self.ahead_vision_debounce_ms / 1000.0

        def _fire() -> None:
            with flight._lock:
                if seq != flight.vision_timer_seq or flight.cancelled or flight.consumed or flight.vision_started:
                    return
                flight.vision_timer = None
            self._run_ahead_vision_warm(flight)

        timer = threading.Timer(delay_s, _fire)
        timer.daemon = True
        timer.name = f"speculative-ahead-deb-{flight.flight_id}-{seq}"
        with flight._lock:
            if seq == flight.vision_timer_seq and not flight.cancelled and not flight.consumed and not flight.vision_started:
                flight.vision_timer = timer
            else:
                timer = None
        if timer is not None:
            timer.start()

    def _run_ahead_vision_warm(self, flight: AheadPreflightFlight) -> None:
        """Execute ONE read-only buffered Round-1 vision pre-inference (ZERO desktop actions)."""
        warmer = self._ahead_vision_warmer
        if not callable(warmer):
            flight.vision_done_evt.set()
            return
        with self._lock:
            if (
                flight.cancelled
                or flight.consumed
                or self._closed
                or not self.enabled
                or not self.ahead_enabled
                or self._emergency_stopped
                or self._turn_negated
                or flight.abort_epoch != self._abort_epoch
                or time.monotonic() > flight.expires_mono
                or not self.desktop_actions.desktop_control_enabled
                or (self._screen_vision is not None and not bool(getattr(self._screen_vision, "screen_vision_enabled", False)))
                or self._is_human_takeover()
                or self._is_gui_busy()
            ):
                flight.vision_done_evt.set()
                return
        with flight._lock:
            if flight.cancelled or flight.consumed or flight.vision_started:
                return
            if not isinstance(flight.capture, dict) or not flight.capture.get("jpeg_bytes"):
                return
            flight.vision_started = True
            goal_snap = str(flight.goal_hint or "")
            cap = flight.capture

        try:
            if flight.cancelled or flight.abort_token.is_cancelled():
                return
            try:
                warm_out = warmer(
                    goal=goal_snap,
                    cap=cap,
                    abort_token=flight.abort_token,
                    flight=flight,
                )
            except TypeError:
                warm_out = warmer(
                    goal=goal_snap,
                    cap=cap,
                    abort_token=flight.abort_token,
                )
            if not flight.cancelled and not flight.abort_token.is_cancelled() and warm_out is not None:
                model_id = ""
                raw_payload = warm_out
                resp_chain = None
                rev_route = None
                if isinstance(warm_out, dict) and "vision_raw" in warm_out:
                    raw_payload = warm_out.get("vision_raw")
                    model_id = str(warm_out.get("model") or "")
                    if isinstance(warm_out.get("responses_chain"), dict):
                        resp_chain = warm_out.get("responses_chain")
                    if isinstance(warm_out.get("review_route"), dict):
                        rev_route = warm_out.get("review_route")
                with flight._lock:
                    if not flight.cancelled:
                        flight.vision_raw = raw_payload
                        if model_id:
                            flight.vision_model = model_id
                        if resp_chain is not None:
                            flight.responses_chain = resp_chain
                        if rev_route is not None:
                            flight.review_route = rev_route
        except Exception as exc:
            with flight._lock:
                flight.vision_error = str(exc)[:160]
        finally:
            flight.vision_done_evt.set()

    def _maybe_schedule_ahead_locked(self, clean_text: str, *, finished: bool = False) -> bool:
        """Start or refresh a read-only `ahead` visual preflight (frame + debounced buffered vision warm).

        Strictly NEVER executes any mouse, keyboard, window, or external side-effect action.
        """
        if not self.ahead_enabled or self._screen_vision is None:
            return False
        if not bool(getattr(self._screen_vision, "screen_vision_enabled", False)):
            return False
        should_pre, scope = detect_ahead_visual_intent(clean_text)
        if not should_pre:
            return False

        now = time.monotonic()
        cur = self._ahead_flight
        if (
            cur is not None
            and not cur.cancelled
            and not cur.consumed
            and cur.turn_id == self._turn_id
            and now <= cur.expires_mono
            and cur.scope == scope
        ):
            # Already pre-flighting for this turn & scope; refresh goal_hint and reset vision debounce if not started yet
            need_rearm = False
            with cur._lock:
                if len(clean_text) >= len(cur.goal_hint):
                    cur.goal_hint = clean_text[:200]
                if not cur.vision_started and isinstance(cur.capture, dict) and cur.capture.get("jpeg_bytes"):
                    need_rearm = True
            if need_rearm and callable(self._ahead_vision_warmer):
                self._arm_ahead_vision_timer(cur, immediate=bool(finished))
            return False

        # Discard stale flight from an earlier turn/scope before launching fresh preflight
        old_flight = self._pop_ahead_locked(count_discard=True)
        if old_flight is not None:
            old_flight.release(reason="superseded_by_new_ahead")

        try:
            gui_epoch = int(self._get_gui_epoch() or 0)
        except Exception:
            gui_epoch = 0
        try:
            dc_epoch = int(getattr(self.desktop_actions, "_abort_epoch", 0) or 0)
        except Exception:
            dc_epoch = 0
        cur_hwnd = self._resolve_live_hwnd()

        flight = AheadPreflightFlight(
            flight_id=f"ahead-{uuid.uuid4().hex[:8]}",
            turn_id=self._turn_id,
            goal_hint=clean_text[:200],
            scope=scope,
            created_mono=now,
            expires_mono=now + self.ahead_ttl_s,
            abort_epoch=self._abort_epoch,
            gui_epoch=gui_epoch,
            dc_epoch=dc_epoch,
            window_hwnd=cur_hwnd,
        )
        self._ahead_flight = flight
        self._stats["ahead_started"] += 1

        if self._sync_exec:
            self._run_ahead_flight(flight, immediate_vision=True)
        else:
            threading.Thread(
                target=self._run_ahead_flight,
                args=(flight,),
                kwargs={"immediate_vision": bool(finished)},
                name=f"speculative-ahead-{flight.flight_id}",
                daemon=True,
            ).start()
        return True

    def _run_ahead_flight(self, flight: AheadPreflightFlight, *, immediate_vision: bool = False) -> None:
        """Read-only worker: captures one authorized compact frame and schedules debounced vision pre-inference."""
        sv = self._screen_vision
        if sv is None:
            flight.release(reason="no_screen_vision")
            return
        scheduled_async_vision = False
        try:
            with self._lock:
                if (
                    flight.cancelled
                    or self._closed
                    or self._emergency_stopped
                    or self._turn_negated
                    or flight.abort_epoch != self._abort_epoch
                    or not self.desktop_actions.desktop_control_enabled
                    or not bool(getattr(sv, "screen_vision_enabled", False))
                ):
                    flight.release(reason="guardrail_cancelled")
                    return

            # 1) Pre-capture one compact authorized frame (1067px/q70 + ephemeral RAM raw_image for P1 2x second_look)
            cap_mw, cap_jq = self._resolve_ahead_capture_params()
            try:
                cap = sv.capture(
                    scope=flight.scope,
                    dedupe=False,
                    trigger="gui_agent",
                    focus=flight.goal_hint[:80],
                    grid_overlay=True,
                    max_width=cap_mw,
                    jpeg_quality=cap_jq,
                    include_raw_image=True,
                )
            except TypeError:
                try:
                    cap = sv.capture(
                        scope=flight.scope,
                        dedupe=False,
                        trigger="gui_agent",
                        focus=flight.goal_hint[:80],
                        grid_overlay=True,
                        include_raw_image=True,
                    )
                except TypeError:
                    try:
                        cap = sv.capture(
                            scope=flight.scope,
                            dedupe=False,
                            trigger="gui_agent",
                            focus=flight.goal_hint[:80],
                            grid_overlay=True,
                        )
                    except TypeError:
                        cap = sv.capture(scope=flight.scope)

            if not isinstance(cap, dict) or not cap.get("ok") or not cap.get("jpeg_bytes"):
                if isinstance(cap, dict) and cap.get("raw_image") is not None:
                    close_fn = getattr(cap["raw_image"], "close", None)
                    if callable(close_fn):
                        try:
                            close_fn()
                        except Exception:
                            pass
                flight.release(reason="ahead_capture_failed")
                return

            frame_meta = cap.get("capture_meta") if isinstance(cap.get("capture_meta"), dict) else {}
            cap_hwnd = int(frame_meta.get("hwnd") or cap.get("window_hwnd") or flight.window_hwnd or 0)
            raw_bbox = frame_meta.get("bbox_list") or frame_meta.get("bbox")
            cap_bbox = [int(v) for v in raw_bbox] if isinstance(raw_bbox, (list, tuple)) and len(raw_bbox) == 4 else None

            with self._lock:
                stale = (
                    flight.cancelled
                    or self._closed
                    or self._emergency_stopped
                    or self._turn_negated
                    or flight.abort_epoch != self._abort_epoch
                    or not bool(getattr(sv, "screen_vision_enabled", False))
                )
            if stale:
                raw_img = cap.pop("raw_image", None)
                if raw_img is not None:
                    close_fn = getattr(raw_img, "close", None)
                    if callable(close_fn):
                        try:
                            close_fn()
                        except Exception:
                            pass
                flight.release(reason="aborted_after_capture")
                return

            with flight._lock:
                if flight.cancelled:
                    raw_img = cap.pop("raw_image", None)
                    if raw_img is not None:
                        close_fn = getattr(raw_img, "close", None)
                        if callable(close_fn):
                            try:
                                close_fn()
                            except Exception:
                                pass
                    return
                flight.capture = cap
                if cap_hwnd > 0:
                    flight.window_hwnd = cap_hwnd
                flight.frame_bbox = cap_bbox
            flight.ready_evt.set()

            # 2) Optional read-only first-round vision pre-inference (short debounce unless sync/finished; NEVER executes actions)
            if callable(self._ahead_vision_warmer) and not flight.cancelled and not flight.abort_token.is_cancelled():
                if self._sync_exec:
                    self._run_ahead_vision_warm(flight)
                else:
                    scheduled_async_vision = True
                    self._arm_ahead_vision_timer(flight, immediate=immediate_vision)
        finally:
            flight.ready_evt.set()
            if not scheduled_async_vision:
                flight.vision_done_evt.set()

    def go_ahead(
        self,
        *,
        goal: str,
        scope: str,
        current_hwnd: int = 0,
        gui_epoch: int = 0,
        dc_epoch: int = 0,
        wait_frame_s: float = 0.15,
        wait_vision_s: float = 0.12,
    ) -> Optional[Dict[str, Any]]:
        """Atomically claim a valid `ahead` preflight buffer (completed OR in-flight) for `gui_agent` Round 1."""
        with self._lock:
            flight = self._ahead_flight
            if flight is None:
                return None
            # Pop immediately so a flight can NEVER be reused twice
            self._ahead_flight = None

        def _reject(reason: str) -> None:
            with self._lock:
                self._stats["ahead_discarded"] += 1
            flight.release(reason=reason)

        # Wait briefly if capture is in the middle of finishing
        if not flight.ready_evt.is_set() and wait_frame_s > 0:
            flight.ready_evt.wait(timeout=max(0.0, float(wait_frame_s)))

        now = time.monotonic()
        with self._lock:
            if (
                flight.cancelled
                or flight.consumed
                or self._closed
                or not self.enabled
                or not self.ahead_enabled
                or self._emergency_stopped
                or self._turn_negated
                or not self.desktop_actions.desktop_control_enabled
                or (self._screen_vision is not None and not bool(getattr(self._screen_vision, "screen_vision_enabled", False)))
                or flight.abort_epoch != self._abort_epoch
            ):
                _reject("guardrail_or_cancelled")
                return None

        if now > flight.expires_mono:
            _reject("ttl_expired")
            return None

        if gui_epoch and flight.gui_epoch and flight.gui_epoch != int(gui_epoch):
            _reject("gui_epoch_changed")
            return None
        if dc_epoch and flight.dc_epoch and flight.dc_epoch != int(dc_epoch):
            _reject("dc_epoch_changed")
            return None

        eff_scope = str(scope or "").strip().lower()
        if eff_scope and flight.scope != eff_scope:
            _reject("scope_mismatch")
            return None

        live_hwnd = int(current_hwnd or 0) or self._resolve_live_hwnd()
        if flight.window_hwnd > 0 and live_hwnd > 0 and flight.window_hwnd != live_hwnd:
            _reject("window_changed")
            return None

        if not _goal_overlap_compatible(flight.goal_hint, goal):
            _reject("goal_mismatch")
            return None

        # Prevent a not-yet-fired debounce timer from launching after handoff
        flight.cancel_vision_timer()

        # If a warmer is already in flight and has not attached a stream buffer, wait briefly first
        if flight.vision_started and flight.vision_stream is None and not flight.vision_done_evt.is_set() and wait_vision_s > 0:
            flight.vision_done_evt.wait(timeout=max(0.0, float(wait_vision_s)))

        with flight._lock:
            if flight.cancelled or not isinstance(flight.capture, dict) or not flight.capture.get("jpeg_bytes"):
                _reject("capture_unavailable")
                return None
            cap = flight.capture
            vision_raw = flight.vision_raw
            vision_stream = flight.vision_stream
            vision_model = flight.vision_model
            vision_started = flight.vision_started
            vision_done = flight.vision_done_evt.is_set()
            vision_error = flight.vision_error
            responses_chain = flight.responses_chain
            review_route = flight.review_route
            flight.consumed = True
            flight.capture = None
            flight.vision_raw = None

        in_flight_handoff = False
        inflight_flight_ref: Optional[AheadPreflightFlight] = None
        if vision_raw is not None:
            # Completed warmer -> hand over finished payload directly (never pass a cleared stream!)
            vision_stream = None
            flight.release(reason="consumed_go_ahead", keep_capture=True, keep_vision=False)
        elif vision_stream is not None and not vision_error:
            # Live streaming warmer (either still streaming or buffered in AheadStreamBuffer) -> hand off WITHOUT cancelling!
            ready_snap = vision_stream.snapshot_ready_payload()
            if ready_snap is not None:
                vision_raw = ready_snap
                vision_stream = None
                flight.release(reason="consumed_go_ahead", keep_capture=True, keep_vision=False)
            else:
                in_flight_handoff = True
                flight.release(reason="consumed_go_ahead_inflight", keep_capture=True, keep_vision=True)
        elif vision_started and not vision_done and not vision_error:
            # Non-streaming custom warmer still running in background -> wait on the SAME in-flight request in gui_agent!
            in_flight_handoff = True
            inflight_flight_ref = flight
            flight.release(reason="consumed_go_ahead_inflight", keep_capture=True, keep_vision=True)
        else:
            # Warmer did not start yet or errored before go_ahead -> still reuse pre-captured frame!
            flight.release(reason="consumed_go_ahead", keep_capture=True, keep_vision=False)

        age_ms = round(max(0.0, (time.monotonic() - flight.created_mono) * 1000.0), 1)
        has_plan = (vision_raw is not None) or in_flight_handoff
        with self._lock:
            self._stats["ahead_hits"] += 1
            self._stats["ahead_frame_reused"] += 1
            if has_plan:
                self._stats["ahead_plan_reused"] += 1

        self._emit_event(
            {
                "status": "ahead_hit",
                "action_type": "ahead_preflight",
                "canonical_target": flight.scope,
                "display_name": str(goal or flight.goal_hint)[:48],
                "flight_id": flight.flight_id,
                "reused_frame": True,
                "reused_plan": has_plan,
                "ahead_plan_reused": has_plan,
                "age_ms": age_ms,
                "summary": "抢跑命中：已复用预飞视觉计划" if has_plan else "抢跑命中：已复用预飞画面",
                "timestamp": round(time.time(), 3),
            }
        )

        return {
            "flight_id": flight.flight_id,
            "cap": cap,
            "vision_raw": vision_raw,
            "vision_stream": vision_stream,
            "inflight_flight": inflight_flight_ref,
            "vision_abort_token": flight.abort_token if in_flight_handoff else None,
            "vision_model": vision_model,
            "responses_chain": responses_chain,
            "review_route": review_route,
            "in_flight": in_flight_handoff,
            "goal_hint": flight.goal_hint,
            "scope": flight.scope,
            "window_hwnd": flight.window_hwnd,
            "age_ms": age_ms,
            "reused_frame": True,
            "reused_plan": has_plan,
        }

    # ── Status Snapshot ──────────────────────────────────────────────────────────

    def snapshot(self) -> Dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            self._prune_recent_locked(now)
            recent = [r.to_public_dict(now) for r in self._recent_actions if r.ok]
            ahead_active = bool(
                self._ahead_flight is not None
                and not self._ahead_flight.cancelled
                and not self._ahead_flight.consumed
                and now <= self._ahead_flight.expires_mono
            )
            return {
                "version": SPECULATIVE_EARLY_ACT_VERSION,
                "enabled": bool(self.enabled),
                "speculative_early_act_enabled": bool(self.enabled),
                "ahead_enabled": bool(self.ahead_enabled),
                "ahead_active": ahead_active,
                "debounce_ms": int(self.debounce_ms),
                "dedupe_window_s": float(self.dedupe_window_s),
                "ahead_ttl_s": float(self.ahead_ttl_s),
                "config_path": str(self.config_path) if self.config_path is not None else "",
                "emergency_stopped": bool(self._emergency_stopped),
                "last_emergency_stop_reason": self._emergency_stop_reason,
                "speculative_hits": int(self._stats["speculative_hits"]),
                "speculative_skipped_dedupe": int(self._stats["speculative_skipped_dedupe"]),
                "speculative_blocked_negation": int(self._stats["speculative_blocked_negation"]),
                "speculative_skipped_ambiguous": int(self._stats["speculative_skipped_ambiguous"]),
                "speculative_reused_by_gui_agent": int(self._stats["speculative_reused_by_gui_agent"]),
                "ahead_started": int(self._stats["ahead_started"]),
                "ahead_hits": int(self._stats["ahead_hits"]),
                "ahead_frame_reused": int(self._stats["ahead_frame_reused"]),
                "ahead_plan_reused": int(self._stats["ahead_plan_reused"]),
                "ahead_discarded": int(self._stats["ahead_discarded"]),
                "last_speculative_action": dict(self._last_speculative_action) if self._last_speculative_action else None,
                "recent_actions": recent,
            }
