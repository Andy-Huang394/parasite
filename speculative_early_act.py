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

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit

from desktop_actions import (
    DesktopActionManager,
    SAFE_APP_SPECS,
    clean_app_or_window_query,
    find_matching_windows,
    is_dangerous_app_request,
    is_protected_shell_window,
    is_self_parasite_window,
    should_disambiguate_windows,
)

SPECULATIVE_EARLY_ACT_VERSION = 48
DEFAULT_SPECULATIVE_DEBOUNCE_MS = 220
DEFAULT_SPECULATIVE_DEDUPE_WINDOW_S = 10.0
MAX_RECENT_SPECULATIVE_ACTIONS = 20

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

# Extra well-known explicit app aliases (ensures map apps etc. resolve cleanly even before L2 index warms)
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

# Explicit reversible starter verb prefixes
_URL_VERB_RE = re.compile(
    r"^(?:打开|访问|进入|浏览|去|上|open|visit|go\s+to)(?:一下|个|一个|网页|网站)?\s*",
    re.I,
)
_FOCUS_VERB_RE = re.compile(
    r"^(?:切换到|切到|切回|切换回|转到|聚焦到|聚焦|回到|切去|switch\s+to|focus\s+on|focus)(?:一下)?\s*",
    re.I,
)
_OPEN_APP_VERB_RE = re.compile(
    r"^(?:打开|启动|开启|拉起|唤起|开一下|开个|open|launch)(?:一下|个|一个)?\s*",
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


class SpeculativeEarlyActManager:
    """Zero-model-cost speculative starter engine wired to Gemini Live `inputTranscription`."""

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

        self._lock = threading.RLock()
        self._exec_lock = threading.Lock()
        self._in_flight_evt = threading.Event()
        self._in_flight_evt.set()

        self.enabled: bool = True
        self._closed: bool = False
        self._emergency_stopped: bool = False
        self._emergency_stop_reason: str = ""
        self._abort_epoch: int = 0

        # Active turn state
        self._turn_id: int = 1
        self._turn_text: str = ""
        self._turn_negated: bool = False
        self._turn_negation_counted: bool = False
        self._turn_executed_keys: set[Tuple[str, str]] = set()
        self._timer_seq: int = 0
        self._pending_timer: Optional[threading.Timer] = None
        self._pending_candidate: Optional[SpeculativeCandidate] = None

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
        with self._lock:
            self.enabled = enabled
            if not enabled:
                self._cancel_pending_timer_locked()
            self._save_locked()
        return self.snapshot()

    # ── Lifecycle & Guardrail Control ────────────────────────────────────────────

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

    def reset_turn(self, *, clear_emergency: bool = False) -> None:
        """Start a fresh user utterance turn (preserves the 10-second recent action ledger)."""
        with self._lock:
            self._cancel_pending_timer_locked()
            self._turn_id += 1
            self._turn_text = ""
            self._turn_negated = False
            self._turn_negation_counted = False
            self._turn_executed_keys.clear()
            if clear_emergency:
                self._emergency_stopped = False
                self._emergency_stop_reason = ""

    def emergency_stop(self, reason: str = "manual_emergency_stop") -> Dict[str, Any]:
        """Immediately cancel any pending debounce timer and block further speculation."""
        with self._lock:
            self._abort_epoch += 1
            self._emergency_stopped = True
            self._emergency_stop_reason = str(reason or "manual_emergency_stop")
            had_pending = self._pending_timer is not None
            self._cancel_pending_timer_locked()
        return {
            "ok": True,
            "emergency_stopped": True,
            "reason": str(reason or "manual_emergency_stop"),
            "cancelled_pending_timer": had_pending,
        }

    def clear_emergency_stop(self) -> None:
        with self._lock:
            self._emergency_stopped = False
            self._emergency_stop_reason = ""

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._cancel_pending_timer_locked()

    def wait_if_in_flight(self, timeout_s: float = 0.45) -> bool:
        """Wait briefly if a speculative starter action is currently executing."""
        return self._in_flight_evt.wait(timeout=max(0.0, float(timeout_s)))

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
            app_index = getattr(executor, "_app_index", None)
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

        # 3a. Direct safe URL / complete common TLD domain (`open_url`)
        m_url_verb = _URL_VERB_RE.match(body)
        if m_url_verb:
            rest_url = body[m_url_verb.end():].strip()
            if rest_url:
                if _UNSAFE_URL_SCHEME_RE.match(rest_url):
                    return None, "unsafe_url"
                m_u = _SAFE_EXPLICIT_URL_PREFIX_RE.match(rest_url)
                if m_u:
                    raw_url = m_u.group("url")
                    after_u = rest_url[m_u.end():]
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
                            matched_phrase=f"{m_url_verb.group(0)}{raw_url}".strip(),
                        ),
                        "matched",
                    )

        # Build known app catalog (SAFE_APP_SPECS + L1 windows + cached L2 AppIndex)
        catalog = self._build_known_app_catalog()

        # 3b. Focus explicit window (`focus_window`)
        m_focus = _FOCUS_VERB_RE.match(body)
        if m_focus:
            rest_focus = body[m_focus.end():].strip()
            hit = self._match_prefix_entity(rest_focus, catalog, finished=finished)
            if hit is not None:
                raw_m, canon, disp, needs_deb, trig = hit
                bad, _ = is_dangerous_app_request(raw_m)
                if bad:
                    return None, "irreversible"
                return (
                    SpeculativeCandidate(
                        action_type="focus_window",
                        raw_target=raw_m,
                        canonical_target=canon,
                        display_name=disp,
                        needs_debounce=needs_deb,
                        trigger_mode=trig,
                        matched_phrase=f"{m_focus.group(0)}{raw_m}".strip(),
                    ),
                    "matched",
                )
            return None, "none"

        # 3c. Open explicit known app (`open_app`)
        m_open = _OPEN_APP_VERB_RE.match(body)
        if m_open:
            rest_open = body[m_open.end():].strip()
            if _UNSAFE_URL_SCHEME_RE.match(rest_open):
                return None, "unsafe_url"
            hit = self._match_prefix_entity(rest_open, catalog, finished=finished)
            if hit is not None:
                raw_m, canon, disp, needs_deb, trig = hit
                bad, _ = is_dangerous_app_request(raw_m)
                if bad:
                    return None, "irreversible"
                return (
                    SpeculativeCandidate(
                        action_type="open_app",
                        raw_target=raw_m,
                        canonical_target=canon,
                        display_name=disp,
                        needs_debounce=needs_deb,
                        trigger_mode=trig,
                        matched_phrase=f"{m_open.group(0)}{raw_m}".strip(),
                    ),
                    "matched",
                )
            return None, "none"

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
                return {"action": "ignored", "reason": parse_reason}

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

            if not cand.needs_debounce:
                self._cancel_pending_timer_locked()
                self._schedule_execution_locked(cand, turn_id=turn_id, abort_epoch=abort_epoch)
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
                self._execute_candidate(cand, turn_id=turn_id, abort_epoch=abort_epoch)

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
        abort_epoch: int,
    ) -> None:
        # Mark in-flight immediately so a fast-arriving operate_desktop can synchronize cleanly
        self._in_flight_evt.clear()
        if self._sync_exec:
            self._execute_candidate(cand, turn_id=turn_id, abort_epoch=abort_epoch)
            return

        def _runner() -> None:
            self._execute_candidate(cand, turn_id=turn_id, abort_epoch=abort_epoch)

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
        abort_epoch: int,
    ) -> Optional[Dict[str, Any]]:
        self._in_flight_evt.clear()
        try:
            with self._exec_lock:
                with self._lock:
                    if self._closed or self._abort_epoch != abort_epoch or self._turn_negated:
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

    # ── Status Snapshot ──────────────────────────────────────────────────────────

    def snapshot(self) -> Dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            self._prune_recent_locked(now)
            recent = [r.to_public_dict(now) for r in self._recent_actions if r.ok]
            return {
                "version": SPECULATIVE_EARLY_ACT_VERSION,
                "enabled": bool(self.enabled),
                "speculative_early_act_enabled": bool(self.enabled),
                "debounce_ms": int(self.debounce_ms),
                "dedupe_window_s": float(self.dedupe_window_s),
                "config_path": str(self.config_path) if self.config_path is not None else "",
                "emergency_stopped": bool(self._emergency_stopped),
                "last_emergency_stop_reason": self._emergency_stop_reason,
                "speculative_hits": int(self._stats["speculative_hits"]),
                "speculative_skipped_dedupe": int(self._stats["speculative_skipped_dedupe"]),
                "speculative_blocked_negation": int(self._stats["speculative_blocked_negation"]),
                "speculative_skipped_ambiguous": int(self._stats["speculative_skipped_ambiguous"]),
                "speculative_reused_by_gui_agent": int(self._stats["speculative_reused_by_gui_agent"]),
                "last_speculative_action": dict(self._last_speculative_action) if self._last_speculative_action else None,
                "recent_actions": recent,
            }
