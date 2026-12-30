"""Lightweight in-RAM session action & window ownership ledger for oscar P0.

Tracks:
- Recent session task summaries (last ~2 hours, capped at 12 tasks) with a 60s
  hot-handoff window (`just_done`) for seamless cross-turn continuity.
- Windows opened, searched into, or focused/manipulated by parasite during the
  current session (HWND, process_name, title, keywords, opened_by_agent,
  timestamps), enabling accurate anaphoric window resolution ("关掉刚才那两个",
  "切回刚才那个") without pulling unrelated background windows into disambiguation.

Zero disk persistence, zero external dependencies, strictly thread-safe.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import re
import threading
import time
from typing import Any, Deque, Dict, List, Optional, Sequence, Tuple


DEFAULT_LEDGER_TTL_S = 7200.0  # ~2 hours
DEFAULT_HOT_HANDOFF_S = 60.0
DEFAULT_MAX_TASKS = 12
DEFAULT_MAX_WINDOWS = 32


_ANAPHORIC_SINGLE_RE = re.compile(
    r"^(?:它|这个|那个|这一个|那一个|刚才那个|刚刚那个|刚才的|刚打开的|刚开的|刚刚打开的|"
    r"刚才打开的|刚才切过的|当前|当前这个|当前窗口|这个窗口|那个窗口|刚才的窗口|刚开的窗口|"
    r"刚才那个窗口|刚打开的窗口|上一个|上个|刚才那一个|it|that|this|last\s*one|recent\s*window)$",
    re.I,
)

_ANAPHORIC_PLURAL_RE = re.compile(
    r"^(?:它们|这两个|那两个|这2个|那2个|刚才那两个|刚才那2个|刚才这两个|刚打开的那两个|刚打开的两个|"
    r"刚开的那两个|刚才打开的那两个|刚才打开的两个|刚刚打开的那两个|那两扇|这两扇|"
    r"刚才那三个|刚才那3个|这三个|那三个|刚打开的那三个|刚才打开的那三个|"
    r"刚才那几个|刚才这几个|刚开的几个|刚开的这几个|刚打开的几个|刚打开的这几个|"
    r"刚才打开的几个|刚才打开的窗口|刚打开的窗口|刚才开的窗口|那些窗口|这几个|那几个|"
    r"all\s*recent|both|those\s*two|the\s*two|recent\s*windows)$",
    re.I,
)

_CN_COUNT_MAP: Dict[str, int] = {
    "两": 2,
    "二": 2,
    "2": 2,
    "三": 3,
    "3": 3,
    "四": 4,
    "4": 4,
    "五": 5,
    "5": 5,
}

_COUNT_EXTRACT_RE = re.compile(r"(?:那|这|刚才|刚刚|刚开|刚打开|打开的)?\s*([两二三四五2345])\s*(?:个|扇|张)")


def parse_anaphoric_window_reference(raw_query: str) -> Dict[str, Any]:
    """Classify whether `raw_query` refers to recently agent-opened/touched session window(s).

    Returns a dict:
      - `is_anaphoric`: bool
      - `plural`: bool (True for "刚才那两个", "它们", "刚开的几个", etc.)
      - `count`: Optional[int] (exact requested count like 2/3 when stated, else None for "all recent" or 1 for single)
      - `prefer_opened`: bool (True when wording mentions opened/刚开/刚打开/plural recent)
    """
    clean = str(raw_query or "").strip()
    # Strip trailing generic nouns for clean matching
    core = re.sub(r"(?:窗口|窗|框|界面|页面|标签页|标签|应用|软件)$", "", clean).strip()
    if not clean:
        return {"is_anaphoric": False, "plural": False, "count": None, "prefer_opened": False}

    prefer_opened = any(
        tok in clean for tok in ("刚开", "刚打开", "刚刚打开", "刚才打开", "刚才开", "opened", "both", "those two")
    )

    if _ANAPHORIC_PLURAL_RE.fullmatch(clean) or (core and _ANAPHORIC_PLURAL_RE.fullmatch(core)):
        m_cnt = _COUNT_EXTRACT_RE.search(clean)
        cnt: Optional[int] = None
        if m_cnt:
            cnt = _CN_COUNT_MAP.get(m_cnt.group(1))
        elif any(tok in clean.lower() for tok in ("both", "two")):
            cnt = 2
        return {"is_anaphoric": True, "plural": True, "count": cnt, "prefer_opened": True}

    if _ANAPHORIC_SINGLE_RE.fullmatch(clean) or (core and _ANAPHORIC_SINGLE_RE.fullmatch(core)):
        return {"is_anaphoric": True, "plural": False, "count": 1, "prefer_opened": prefer_opened}

    # Colloquial composite like "刚才打开的两个网页" / "刚才那两个浏览器"
    m_cnt = _COUNT_EXTRACT_RE.search(clean)
    if m_cnt and any(tok in clean for tok in ("刚才", "刚刚", "刚开", "刚打开", "那", "这")):
        cnt = _CN_COUNT_MAP.get(m_cnt.group(1))
        if cnt and cnt >= 2:
            return {"is_anaphoric": True, "plural": True, "count": cnt, "prefer_opened": True}

    return {"is_anaphoric": False, "plural": False, "count": None, "prefer_opened": False}


@dataclass
class TouchedWindowEntry:
    hwnd: int
    process_name: str = ""
    title: str = ""
    keywords: List[str] = field(default_factory=list)
    opened_by_agent: bool = False
    last_action: str = ""
    first_ts: float = 0.0
    last_touched_ts: float = 0.0

    def public_dict(self, now: float) -> Dict[str, Any]:
        return {
            "hwnd": int(self.hwnd),
            "process_name": self.process_name,
            "title": self.title,
            "keywords": list(self.keywords[-6:]),
            "opened_by_agent": bool(self.opened_by_agent),
            "last_action": self.last_action,
            "age_s": round(max(0.0, now - self.last_touched_ts), 1),
        }


@dataclass
class TaskSummaryEntry:
    goal: str
    status: str
    summary: str = ""
    notes: List[str] = field(default_factory=list)
    opened_hwnds: List[int] = field(default_factory=list)
    focused_hwnds: List[int] = field(default_factory=list)
    closed_hwnds: List[int] = field(default_factory=list)
    ts: float = 0.0
    wall_ts: float = 0.0

    def public_dict(self, now: float) -> Dict[str, Any]:
        return {
            "goal": self.goal,
            "status": self.status,
            "summary": self.summary,
            "notes": list(self.notes),
            "opened_hwnds": list(self.opened_hwnds),
            "focused_hwnds": list(self.focused_hwnds),
            "closed_hwnds": list(self.closed_hwnds),
            "age_s": round(max(0.0, now - self.ts), 1),
        }


class SessionActionLedger:
    """Thread-safe in-RAM ledger of recent session actions, summaries, and agent-touched windows."""

    def __init__(
        self,
        *,
        ttl_s: float = DEFAULT_LEDGER_TTL_S,
        hot_handoff_s: float = DEFAULT_HOT_HANDOFF_S,
        max_tasks: int = DEFAULT_MAX_TASKS,
        max_windows: int = DEFAULT_MAX_WINDOWS,
    ) -> None:
        self._lock = threading.RLock()
        self._ttl_s = max(60.0, float(ttl_s))
        self._hot_handoff_s = max(5.0, float(hot_handoff_s))
        self._max_tasks = max(4, int(max_tasks))
        self._max_windows = max(8, int(max_windows))
        self._windows: Dict[int, TouchedWindowEntry] = {}
        self._tasks: Deque[TaskSummaryEntry] = deque(maxlen=self._max_tasks)
        self._closed_hwnds: Deque[Tuple[int, float]] = deque(maxlen=64)

    def _prune_locked(self, now: float) -> None:
        cutoff = now - self._ttl_s
        stale_hwnds = [h for h, entry in self._windows.items() if entry.last_touched_ts < cutoff]
        for h in stale_hwnds:
            self._windows.pop(h, None)
        while self._tasks and self._tasks[0].ts < cutoff:
            self._tasks.popleft()
        while self._closed_hwnds and self._closed_hwnds[0][1] < cutoff:
            self._closed_hwnds.popleft()
        if len(self._windows) > self._max_windows:
            ordered = sorted(self._windows.items(), key=lambda kv: kv[1].last_touched_ts)
            for h, _ in ordered[: len(self._windows) - self._max_windows]:
                self._windows.pop(h, None)

    def record_window_touch(
        self,
        hwnd: int,
        *,
        process_name: str = "",
        title: str = "",
        keyword: str = "",
        opened_by_agent: bool = False,
        action: str = "",
        now: Optional[float] = None,
    ) -> Optional[Dict[str, Any]]:
        try:
            h = int(hwnd or 0)
        except (TypeError, ValueError):
            return None
        if h <= 0:
            return None
        ts = time.monotonic() if now is None else float(now)
        proc = str(process_name or "").strip()
        ttl = str(title or "").strip()[:160]
        kw = str(keyword or "").strip()[:120]
        act = str(action or "").strip()[:40]
        with self._lock:
            self._prune_locked(ts)
            existing = self._windows.get(h)
            if existing is None:
                kws = [kw] if kw else []
                entry = TouchedWindowEntry(
                    hwnd=h,
                    process_name=proc,
                    title=ttl,
                    keywords=kws,
                    opened_by_agent=bool(opened_by_agent),
                    last_action=act,
                    first_ts=ts,
                    last_touched_ts=ts,
                )
                self._windows[h] = entry
            else:
                if proc:
                    existing.process_name = proc
                if ttl:
                    existing.title = ttl
                if kw and kw not in existing.keywords:
                    existing.keywords.append(kw)
                    if len(existing.keywords) > 8:
                        existing.keywords = existing.keywords[-8:]
                if opened_by_agent:
                    existing.opened_by_agent = True
                if act:
                    existing.last_action = act
                existing.last_touched_ts = ts
                entry = existing
            return entry.public_dict(ts)

    def record_window_closed(self, hwnd: int, *, now: Optional[float] = None) -> None:
        try:
            h = int(hwnd or 0)
        except (TypeError, ValueError):
            return
        if h <= 0:
            return
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            self._windows.pop(h, None)
            self._closed_hwnds.append((h, ts))

    def record_task_summary(
        self,
        *,
        goal: str,
        status: str,
        summary: str = "",
        notes: Sequence[str] = (),
        opened_hwnds: Sequence[int] = (),
        focused_hwnds: Sequence[int] = (),
        closed_hwnds: Sequence[int] = (),
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        ts = time.monotonic() if now is None else float(now)
        clean_notes = [str(n).strip()[:240] for n in notes if str(n or "").strip()][:12]
        entry = TaskSummaryEntry(
            goal=str(goal or "").strip()[:160],
            status=str(status or "").strip()[:32],
            summary=str(summary or "").strip()[:220],
            notes=clean_notes,
            opened_hwnds=[int(h) for h in opened_hwnds if int(h or 0) > 0][:12],
            focused_hwnds=[int(h) for h in focused_hwnds if int(h or 0) > 0][:12],
            closed_hwnds=[int(h) for h in closed_hwnds if int(h or 0) > 0][:12],
            ts=ts,
            wall_ts=time.time(),
        )
        with self._lock:
            self._prune_locked(ts)
            self._tasks.append(entry)
            return entry.public_dict(ts)

    def get_window_entry(self, hwnd: int, *, now: Optional[float] = None) -> Optional[Dict[str, Any]]:
        try:
            h = int(hwnd or 0)
        except (TypeError, ValueError):
            return None
        if h <= 0:
            return None
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            self._prune_locked(ts)
            entry = self._windows.get(h)
            return entry.public_dict(ts) if entry is not None else None

    def is_agent_opened(self, hwnd: int, *, within_s: Optional[float] = None, now: Optional[float] = None) -> bool:
        try:
            h = int(hwnd or 0)
        except (TypeError, ValueError):
            return False
        if h <= 0:
            return False
        ts = time.monotonic() if now is None else float(now)
        max_age = self._ttl_s if within_s is None else float(within_s)
        with self._lock:
            self._prune_locked(ts)
            entry = self._windows.get(h)
            if entry is None or not entry.opened_by_agent:
                return False
            return (ts - entry.last_touched_ts) <= max_age

    def is_agent_touched(self, hwnd: int, *, within_s: Optional[float] = None, now: Optional[float] = None) -> bool:
        try:
            h = int(hwnd or 0)
        except (TypeError, ValueError):
            return False
        if h <= 0:
            return False
        ts = time.monotonic() if now is None else float(now)
        max_age = self._ttl_s if within_s is None else float(within_s)
        with self._lock:
            self._prune_locked(ts)
            entry = self._windows.get(h)
            if entry is None:
                return False
            return (ts - entry.last_touched_ts) <= max_age

    def get_recent_windows(
        self,
        *,
        live_windows: Optional[Sequence[Dict[str, Any]]] = None,
        opened_only: bool = False,
        within_s: Optional[float] = None,
        limit: int = 10,
        now: Optional[float] = None,
    ) -> List[Dict[str, Any]]:
        """Return recent session windows sorted by `(opened_by_agent DESC, last_touched_ts DESC)`.

        When `live_windows` is provided, intersects by `hwnd` and returns enriched live window dicts
        so callers always operate on fresh OS window metadata (title/rect/pid/process_name).
        """
        ts = time.monotonic() if now is None else float(now)
        max_age = self._ttl_s if within_s is None else float(within_s)
        with self._lock:
            self._prune_locked(ts)
            entries = [
                e
                for e in self._windows.values()
                if (ts - e.last_touched_ts) <= max_age and (not opened_only or e.opened_by_agent)
            ]
        entries.sort(key=lambda e: (1 if e.opened_by_agent else 0, e.last_touched_ts), reverse=True)

        if live_windows is None:
            return [e.public_dict(ts) for e in entries[: max(1, int(limit))]]

        live_by_hwnd: Dict[int, Dict[str, Any]] = {}
        for w in live_windows:
            if isinstance(w, dict) and w.get("hwnd"):
                try:
                    live_by_hwnd[int(w["hwnd"])] = w
                except (TypeError, ValueError):
                    continue

        out: List[Dict[str, Any]] = []
        for e in entries:
            live = live_by_hwnd.get(int(e.hwnd))
            if live is None:
                continue
            merged = dict(live)
            merged["_agent_opened"] = bool(e.opened_by_agent)
            merged["_agent_touched"] = True
            merged["_agent_touched_ts"] = float(e.last_touched_ts)
            merged["_agent_keywords"] = list(e.keywords)
            out.append(merged)
            if len(out) >= max(1, int(limit)):
                break
        return out

    def get_just_done_context(self, *, within_s: Optional[float] = None, now: Optional[float] = None) -> Optional[Dict[str, Any]]:
        ts = time.monotonic() if now is None else float(now)
        window_s = self._hot_handoff_s if within_s is None else float(within_s)
        with self._lock:
            self._prune_locked(ts)
            if not self._tasks:
                return None
            last = self._tasks[-1]
            if (ts - last.ts) <= window_s:
                return last.public_dict(ts)
            return None

    def get_recent_tasks(self, *, limit: int = 8, now: Optional[float] = None) -> List[Dict[str, Any]]:
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            self._prune_locked(ts)
            items = list(self._tasks)[-max(1, int(limit)) :]
        return [t.public_dict(ts) for t in items]

    def build_gui_prompt_section(self, *, now: Optional[float] = None) -> str:
        """Build a concise prompt block for `gui_agent` when session history exists."""
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            self._prune_locked(ts)
            wins = sorted(
                self._windows.values(),
                key=lambda e: (1 if e.opened_by_agent else 0, e.last_touched_ts),
                reverse=True,
            )[:6]
            tasks = list(self._tasks)[-5:]
        if not wins and not tasks:
            return ""

        lines: List[str] = ["本会话最近动作与自开窗口账本（用于准确理解「刚才那个/那两个/切回去」指代）:"]
        if wins:
            win_parts: List[str] = []
            for w in wins:
                tag = "自开" if w.opened_by_agent else "切过"
                age = int(max(0.0, ts - w.last_touched_ts))
                label = w.title or w.process_name or f"hwnd={w.hwnd}"
                kw_part = f" 关键词={'/'.join(w.keywords[-2:])}" if w.keywords else ""
                win_parts.append(f"[{tag} {age}s前 hwnd={w.hwnd} {w.process_name}] {label[:48]}{kw_part}")
            lines.append("- 最近操作窗口: " + " | ".join(win_parts))

        if tasks:
            last = tasks[-1]
            if (ts - last.ts) <= self._hot_handoff_s:
                age = int(max(0.0, ts - last.ts))
                just_msg = last.summary[:90] if last.summary else last.status
                lines.append(f"- 刚刚完成（{age}s前衔接上下文）: {last.goal[:60]} -> {just_msg}")
            earlier = tasks[:-1] if (ts - last.ts) <= self._hot_handoff_s else tasks
            if earlier:
                brief = [f"{t.goal[:36]}({t.status})" for t in earlier[-4:]]
                lines.append("- 近期任务摘要: " + " ; ".join(brief))
            # Preserve any recent task notes
            recent_notes: List[str] = []
            for t in tasks[-2:]:
                for n in t.notes[-3:]:
                    if n not in recent_notes:
                        recent_notes.append(n)
            if recent_notes:
                lines.append("- 近期任务便签: " + " ; ".join(n[:80] for n in recent_notes[-4:]))

        return "\n".join(lines)

    def build_live_context_section(self, *, now: Optional[float] = None) -> str:
        """Build a concise session ledger summary for Gemini Live system prompt or tool context."""
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            self._prune_locked(ts)
            wins = sorted(
                self._windows.values(),
                key=lambda e: (1 if e.opened_by_agent else 0, e.last_touched_ts),
                reverse=True,
            )[:5]
            tasks = list(self._tasks)[-4:]
        if not wins and not tasks:
            return ""
        parts: List[str] = ["【本会话近期操作与自开窗口记忆】"]
        if wins:
            w_desc = ", ".join(
                f"{'自开' if w.opened_by_agent else '最近'}:{w.title[:30] or w.process_name}(hwnd={w.hwnd})"
                for w in wins
            )
            parts.append(f"- 近期操作窗口：{w_desc}")
        if tasks:
            t_desc = "；".join(f"{t.goal[:30]}->{t.status}" for t in tasks)
            parts.append(f"- 近期任务：{t_desc}")
        return "\n".join(parts)

    def snapshot(self, *, now: Optional[float] = None) -> Dict[str, Any]:
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            self._prune_locked(ts)
            wins = sorted(
                self._windows.values(),
                key=lambda e: (1 if e.opened_by_agent else 0, e.last_touched_ts),
                reverse=True,
            )
            return {
                "window_count": len(wins),
                "windows": [w.public_dict(ts) for w in wins],
                "task_count": len(self._tasks),
                "tasks": [t.public_dict(ts) for t in self._tasks],
                "just_done": self.get_just_done_context(now=ts),
            }

    def clear(self) -> None:
        with self._lock:
            self._windows.clear()
            self._tasks.clear()
            self._closed_hwnds.clear()
