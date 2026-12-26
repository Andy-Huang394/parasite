"""Long-task read-only progress observer, 4-gate anti-disturbance milestone controller,
and progress-query interrupt intent router for parasite v17.

Design principles (inspired by Gemini Live WHEN_IDLE/SILENT + DSH 4-gate throttling):
- Strictly read-only polling (`orca agent read <session_id> --limit 30 --json`) every 3–4s
  while a long Orca command task is running; zero mutations, zero remote side effects.
- Maps raw intermediate tool/step entries into natural high-level semantic stages
  (查资料 / 读代码 / 写代码 / 生成页面 / 跑测试 / 并行处理 / 等待确认) without ever
  leaking raw tool names, file paths, or code syntax.
- Every milestone announcement MUST pass all 4 anti-disturbance gates:
    1. Substantive stage transition & never repeat a stage already announced in this task.
    2. Cooldown >= 15s since the last spoken audio (filler, milestone, or status reply).
    3. WHEN_IDLE: user is NOT currently recording/speaking and formal reply has not started.
    4. Budget <= 3 milestone announcements per task; every spoken phrase strictly <= 18 chars.
- Interrupt intent router distinguishes pure progress queries (「做到哪了 / 画好了吗 / 还要多久 /
  进度如何 / 怎么样了」) from requirement changes / new commands / stop directives so progress
  questions are answered locally in seconds with ZERO `orca agent send --now` disturbance.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import re
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
import unicodedata

sys.dont_write_bytecode = True

DEFAULT_POLL_INTERVAL_S = 3.5
DEFAULT_MIN_MILESTONE_INTERVAL_S = 15.0
DEFAULT_MAX_MILESTONES_PER_TASK = 3
MAX_MILESTONE_SPOKEN_CHARS = 18


STAGE_DEFINITIONS: Dict[str, Dict[str, str]] = {
    "research": {
        "label": "查资料",
        "phrase": "正在帮你查相关资料。",
    },
    "reading": {
        "label": "读代码",
        "phrase": "正在看相关代码和结构。",
    },
    "visual": {
        "label": "生成页面",
        "phrase": "正在生成页面和视觉效果。",
    },
    "coding": {
        "label": "写代码",
        "phrase": "已经开始动手改代码了。",
    },
    "testing": {
        "label": "跑测试",
        "phrase": "改得差不多了，正在跑测试。",
    },
    "delegating": {
        "label": "并行处理",
        "phrase": "正在后台并行处理几个步骤。",
    },
    "blocked": {
        "label": "等待确认",
        "phrase": "这边卡住了，可能需要确认。",
    },
}

_VISUAL_SIGNAL_RE = re.compile(
    r"(?:generate_image|orca-visual|canvas|three\.js|webgl|mermaid|svg|chart|"
    r"\.(?:html?|svg|png|jpe?g|webp|css)\b|"
    r"画图|画一|画个|绘制|生成页面|可视化|页面布局|视觉效果|做页面|圣诞树|界面原型)",
    re.I,
)
_TESTING_SIGNAL_RE = re.compile(
    r"(?:run_command|execute_command|bash|powershell|terminal|pytest|unittest|vitest|jest|"
    r"cargo\s+test|npm\s+test|verify_|\btest\b|\bbuild\b|\blint\b|playwright|"
    r"跑测试|运行测试|验证|构建|回归测试|单测)",
    re.I,
)
_CODING_SIGNAL_RE = re.compile(
    r"(?:edit_file|write_file|replace_file_content|multi_replace|apply_patch|patch_file|"
    r"create_file|save_file|notebook_edit|"
    r"写代码|改代码|修改代码|实现功能|写入文件|重构代码|修复)",
    re.I,
)
_RESEARCH_SIGNAL_RE = re.compile(
    r"(?:search_web|web_search|web_read|anysearch|read_url|fetch_url|browser_navigate|"
    r"browser_search|deep_research|perplexity|tavily|"
    r"查资料|搜索|检索|查网页|调研|翻资料)",
    re.I,
)
_READING_SIGNAL_RE = re.compile(
    r"(?:read_file|view_file|grep_search|grep|find_by_name|list_dir|glob|find_context|"
    r"read_context|codebase_search|ripgrep|view_file_outline|view_code_item|"
    r"读代码|看代码|查看文件|分析结构|检查源码)",
    re.I,
)
_DELEGATING_SIGNAL_RE = re.compile(
    r"(?:invoke_subagent|worker-start|run_workflow|swarm|subagent|delegate|拆分任务|子任务)",
    re.I,
)
_BLOCKED_SIGNAL_RE = re.compile(
    r"(?:waiting_user|needs_user|approval_required|permission_required|needs_approval|"
    r"等待确认|需要确认|请确认|审批|授权确认|验证码)",
    re.I,
)


def clamp_milestone_phrase(text: str, max_chars: int = MAX_MILESTONE_SPOKEN_CHARS) -> str:
    """Ensure every spoken milestone phrase is strictly <= 18 chars and free of technical leaks."""
    s = unicodedata.normalize("NFKC", (text or "").strip())
    s = re.sub(r"\s+", "", s)
    if not s:
        return "正在后台处理中。"
    if len(s) <= max_chars:
        return s
    trimmed = s[: max(1, max_chars - 1)].rstrip("，、,;；:：")
    if not trimmed:
        trimmed = s[: max(1, max_chars - 1)]
    return trimmed + "。"


def _entry_text_blob(entry: Any) -> Tuple[str, str]:
    """Extract normalized (tool_name, combined_signal_text) from an Orca read entry."""
    if not isinstance(entry, dict):
        return "", ""
    kind = str(entry.get("kind") or entry.get("type") or "").strip().lower()
    role = str(entry.get("role") or "").strip().lower()
    if role == "user":
        return "", ""
    tool_name = str(
        entry.get("name")
        or entry.get("tool")
        or entry.get("toolName")
        or entry.get("commandName")
        or ""
    ).strip()
    parts: List[str] = [kind, tool_name]
    for key in ("state", "status", "title", "summary", "text", "command", "path", "file", "detail", "label"):
        val = entry.get(key)
        if isinstance(val, str) and val.strip():
            parts.append(val.strip()[:240])
    for nested_key in ("args", "arguments", "input", "params"):
        nested = entry.get(nested_key)
        if isinstance(nested, dict):
            for nk in ("Path", "path", "file", "CommandLine", "command", "query", "toolSummary"):
                nv = nested.get(nk)
                if isinstance(nv, str) and nv.strip():
                    parts.append(nv.strip()[:160])
        elif isinstance(nested, str) and nested.strip():
            parts.append(nested.strip()[:160])
    return tool_name.lower(), " ".join(p for p in parts if p)


def classify_entry_stage(entry: Any) -> Optional[Tuple[str, str]]:
    """Map an intermediate Orca entry to a high-level semantic stage `(stage_key, label)`."""
    if not isinstance(entry, dict):
        return None
    role = str(entry.get("role") or "").strip().lower()
    if role == "user":
        return None
    kind = str(entry.get("kind") or entry.get("type") or "").strip().lower()
    tool_name, blob = _entry_text_blob(entry)
    if not blob:
        return None

    if _BLOCKED_SIGNAL_RE.search(blob):
        return "blocked", STAGE_DEFINITIONS["blocked"]["label"]
    if _DELEGATING_SIGNAL_RE.search(tool_name) or _DELEGATING_SIGNAL_RE.search(blob):
        return "delegating", STAGE_DEFINITIONS["delegating"]["label"]

    # Check visual generation before generic coding when writing HTML/SVG/images/pages
    if _VISUAL_SIGNAL_RE.search(blob):
        if kind != "message" or any(k in blob for k in ("生成页面", "画图", "绘制", "可视化", "orca-visual", ".html")):
            return "visual", STAGE_DEFINITIONS["visual"]["label"]

    # Explicit tool-name routing takes top priority for accuracy
    if tool_name:
        if _RESEARCH_SIGNAL_RE.search(tool_name):
            return "research", STAGE_DEFINITIONS["research"]["label"]
        if _TESTING_SIGNAL_RE.search(tool_name):
            return "testing", STAGE_DEFINITIONS["testing"]["label"]
        if _CODING_SIGNAL_RE.search(tool_name):
            return "coding", STAGE_DEFINITIONS["coding"]["label"]
        if _READING_SIGNAL_RE.search(tool_name):
            return "reading", STAGE_DEFINITIONS["reading"]["label"]

    # Fallback signal scan on entry text/arguments (for tool calls or intermediate assistant notes)
    if _TESTING_SIGNAL_RE.search(blob):
        return "testing", STAGE_DEFINITIONS["testing"]["label"]
    if _CODING_SIGNAL_RE.search(blob):
        return "coding", STAGE_DEFINITIONS["coding"]["label"]
    if _RESEARCH_SIGNAL_RE.search(blob):
        return "research", STAGE_DEFINITIONS["research"]["label"]
    if _READING_SIGNAL_RE.search(blob):
        return "reading", STAGE_DEFINITIONS["reading"]["label"]
    return None


class MilestoneGate:
    """Enforces the 4 anti-disturbance gates for long-task spoken milestone feedback."""

    def __init__(
        self,
        *,
        started_at: Optional[float] = None,
        min_interval_s: float = DEFAULT_MIN_MILESTONE_INTERVAL_S,
        max_milestones: int = DEFAULT_MAX_MILESTONES_PER_TASK,
    ):
        self.min_interval_s = max(0.0, float(min_interval_s))
        self.max_milestones = max(0, int(max_milestones))
        now = time.monotonic() if started_at is None else float(started_at)
        self.started_at: float = now
        self.last_spoken_at: float = now
        self.announced_stages: List[str] = []
        self.announced_phrases: List[str] = []
        self.announced_count: int = 0
        self.gate_rejections: Dict[str, int] = {
            "no_transition": 0,
            "duplicate_stage": 0,
            "cooldown": 0,
            "user_busy": 0,
            "formal_started": 0,
            "budget_exhausted": 0,
        }
        self._lock = threading.Lock()

    def note_spoken(self, now: Optional[float] = None) -> None:
        """Record any spoken audio (thinking filler / milestone / status reply) for cooldown gating."""
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            if ts > self.last_spoken_at:
                self.last_spoken_at = ts

    def evaluate(
        self,
        stage: str,
        *,
        now: Optional[float] = None,
        user_idle: bool = True,
        formal_started: bool = False,
        custom_phrase: str = "",
    ) -> Dict[str, Any]:
        ts = time.monotonic() if now is None else float(now)
        stage_key = str(stage or "").strip()
        with self._lock:
            # Gate 1: substantive stage transition & no duplicates
            if not stage_key or stage_key not in STAGE_DEFINITIONS:
                self.gate_rejections["no_transition"] += 1
                return {"allow": False, "blocked_by": "no_transition", "stage": stage_key, "phrase": ""}
            if stage_key in self.announced_stages:
                self.gate_rejections["duplicate_stage"] += 1
                return {"allow": False, "blocked_by": "duplicate_stage", "stage": stage_key, "phrase": ""}

            # Gate 4 (budget check before timing/idle so cap is strictly enforced)
            if self.announced_count >= self.max_milestones:
                self.gate_rejections["budget_exhausted"] += 1
                return {"allow": False, "blocked_by": "budget_exhausted", "stage": stage_key, "phrase": ""}

            # Gate 3: WHEN_IDLE (never talk over user recording/speaking or formal reply)
            if formal_started:
                self.gate_rejections["formal_started"] += 1
                return {"allow": False, "blocked_by": "formal_started", "stage": stage_key, "phrase": ""}
            if not user_idle:
                self.gate_rejections["user_busy"] += 1
                return {"allow": False, "blocked_by": "user_busy", "stage": stage_key, "phrase": ""}

            # Gate 2: minimum cooldown >= 15s since last spoken
            since_last = ts - self.last_spoken_at
            if since_last < self.min_interval_s:
                self.gate_rejections["cooldown"] += 1
                return {
                    "allow": False,
                    "blocked_by": "cooldown",
                    "stage": stage_key,
                    "since_last_s": round(since_last, 3),
                    "phrase": "",
                }

            raw_phrase = custom_phrase or STAGE_DEFINITIONS[stage_key]["phrase"]
            phrase = clamp_milestone_phrase(raw_phrase, MAX_MILESTONE_SPOKEN_CHARS)
            return {
                "allow": True,
                "blocked_by": "",
                "stage": stage_key,
                "stage_label": STAGE_DEFINITIONS[stage_key]["label"],
                "phrase": phrase,
                "since_last_s": round(since_last, 3),
                "ordinal": self.announced_count + 1,
            }

    def record_announced(self, stage: str, phrase: str, *, now: Optional[float] = None) -> None:
        ts = time.monotonic() if now is None else float(now)
        safe_phrase = clamp_milestone_phrase(phrase, MAX_MILESTONE_SPOKEN_CHARS)
        with self._lock:
            if stage not in self.announced_stages:
                self.announced_stages.append(stage)
            self.announced_phrases.append(safe_phrase)
            self.announced_count += 1
            if ts > self.last_spoken_at:
                self.last_spoken_at = ts

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "min_interval_s": self.min_interval_s,
                "max_milestones": self.max_milestones,
                "announced_count": self.announced_count,
                "announced_stages": list(self.announced_stages),
                "announced_phrases": list(self.announced_phrases),
                "gate_rejections": dict(self.gate_rejections),
            }


# ── Progress-Query vs Steer/Cancel Interrupt Intent Router ──

_CANCEL_INTENT_RE = re.compile(
    r"(?:别做了|不要做了|别弄了|别画了|别写了|别跑了|别查了|先停一下|停一下|停止任务|取消任务|取消吧|算了别|暂停一下|终止任务|不用做了|先别做了|先别弄了)",
    re.I,
)

_STEER_MODIFY_RE = re.compile(
    r"(?:改成|换成|改为|改一下|换个|换一种|加上|添加|补上|增加|删掉|去掉|移除|不要用|别用|跳过|重写|重新|"
    r"顺便|另外|再帮我|帮我改|帮我写|帮我画|帮我查|直接告诉|只说|不用.{1,10}了|别.{1,6}了|"
    r"颜色|深色|浅色|风格|格式|语言|框架|方案)",
    re.I,
)

_PROGRESS_QUERY_RE = re.compile(
    r"(?:做到哪|做哪了|进行到哪|搞到哪|写到哪|画到哪|跑到哪|查到哪|进展|进度|"
    r"画好了吗|画好了没|画完了吗|画完了没|写好了吗|写好了没|改好了吗|改好了没|"
    r"跑完了吗|跑完了没|测完了吗|测完了没|查好了吗|查完了吗|弄好了吗|弄好了没|"
    r"搞定了吗|搞定了没|完成了吗|完成了没|做好了吗|做好了没|好了没|好了吗|好没好|"
    r"还要多久|还需多久|多久能好|多久完|还有多久|"
    r"怎么样了|咋样了|现在怎样|现在怎么样|情况怎么样|目前怎么样|现在情况|"
    r"现在在干嘛|在干嘛|在干什么|在做什么|进行得怎么样|卡住了吗|卡了吗|有结果了吗|出结果了吗)",
    re.I,
)

_PUNCT_STRIP_RE = re.compile(r"[\s,，。.!！?？、~～…·“”\"'（）()【】\[\]]+")


def classify_interrupt_intent(text: str, *, has_active_task: bool = False) -> Dict[str, Any]:
    """Classify a user's mid-task utterance into progress_query (zero --now) vs steer/cancel (--now)."""
    normalized = unicodedata.normalize("NFKC", (text or "").strip())
    core = _PUNCT_STRIP_RE.sub("", normalized)
    if not has_active_task:
        return {
            "intent": "normal",
            "is_progress_query": False,
            "should_steer_now": False,
            "reason": "no_active_task",
        }
    if not core:
        return {
            "intent": "empty",
            "is_progress_query": False,
            "should_steer_now": False,
            "reason": "empty_text",
        }

    # Explicit stop / cancel or modification / new-command cues ALWAYS override progress query
    if _CANCEL_INTENT_RE.search(normalized):
        return {
            "intent": "cancel",
            "is_progress_query": False,
            "should_steer_now": True,
            "reason": "cancel_directive",
        }
    if _STEER_MODIFY_RE.search(normalized):
        return {
            "intent": "steer",
            "is_progress_query": False,
            "should_steer_now": True,
            "reason": "requirement_change_or_new_command",
        }

    # Concise pure progress question -> local bypass answer, ZERO --now!
    if len(core) <= 28 and _PROGRESS_QUERY_RE.search(normalized):
        return {
            "intent": "progress_query",
            "is_progress_query": True,
            "should_steer_now": False,
            "reason": "pure_progress_query",
        }

    return {
        "intent": "steer",
        "is_progress_query": False,
        "should_steer_now": True,
        "reason": "new_instruction_during_active_task",
    }


def format_progress_reply(snapshot: Dict[str, Any]) -> str:
    """Turn a live TaskProgressObserver snapshot into a natural, colleague-style spoken status update."""
    elapsed = max(1, int(round(float(snapshot.get("elapsed_s") or 0.0))))
    cur_stage = str(snapshot.get("current_stage") or "").strip()
    cur_label = str(snapshot.get("current_stage_label") or "").strip()
    visited = list(snapshot.get("visited_stage_labels") or [])
    step_count = int(snapshot.get("step_count") or 0)

    if cur_stage == "blocked":
        return f"已经跑了 {elapsed} 秒，这边似乎卡在确认步骤了，麻烦看一眼窗口。"

    if cur_label:
        prev_labels = [lbl for lbl in visited if lbl != cur_label]
        if prev_labels:
            prev = prev_labels[-1]
            return f"还在处理中，已经跑了 {elapsed} 秒，刚刚完成{prev}，现在正在{cur_label}。"
        return f"还在处理中，已经跑了 {elapsed} 秒，目前正在{cur_label}，请稍等一下。"

    if step_count > 0:
        return f"还在后台推进中，已经跑了 {elapsed} 秒，完成了 {step_count} 个中间步骤，马上就好。"
    if elapsed < 10:
        return f"刚发过去 {elapsed} 秒，助手正在思考和准备，很快就有进展。"
    return f"还在后台处理中，已经跑了 {elapsed} 秒，正在继续推进，有结果我马上告诉你。"


class TaskProgressObserver:
    """Background read-only observer polling `orca agent read` during a long command turn."""

    def __init__(
        self,
        *,
        task_id: str,
        session_id: str,
        target_label: str,
        user_text: str,
        baseline_entry_count: int = 0,
        read_fn: Callable[[], Dict[str, Any]],
        is_user_idle_fn: Callable[[], bool],
        is_formal_started_fn: Callable[[], bool],
        on_progress: Optional[Callable[[Dict[str, Any]], None]] = None,
        on_milestone: Optional[Callable[[str, str, Dict[str, Any]], None]] = None,
        poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
        min_milestone_interval_s: float = DEFAULT_MIN_MILESTONE_INTERVAL_S,
        max_milestones: int = DEFAULT_MAX_MILESTONES_PER_TASK,
        started_at: Optional[float] = None,
    ):
        self.task_id = task_id
        self.session_id = session_id
        self.target_label = target_label
        self.user_text = user_text
        self.baseline_entry_count = max(0, int(baseline_entry_count))
        self._read_fn = read_fn
        self._is_user_idle_fn = is_user_idle_fn
        self._is_formal_started_fn = is_formal_started_fn
        self._on_progress = on_progress
        self._on_milestone = on_milestone
        self.poll_interval_s = max(0.03, float(poll_interval_s))
        self.started_at = time.monotonic() if started_at is None else float(started_at)
        self.gate = MilestoneGate(
            started_at=self.started_at,
            min_interval_s=min_milestone_interval_s,
            max_milestones=max_milestones,
        )

        self._lock = threading.RLock()
        self._stop_evt = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._active: bool = False
        self._poll_count: int = 0
        self._step_count: int = 0
        self._current_stage: str = ""
        self._current_stage_label: str = ""
        self._visited_stages: List[str] = []
        self._visited_stage_labels: List[str] = []
        self._last_poll_at: float = 0.0
        self._last_error: str = ""
        self._latest_milestone_phrase: str = ""

    def note_spoken(self, now: Optional[float] = None) -> None:
        self.gate.note_spoken(now=now)

    def start(self) -> None:
        with self._lock:
            if self._active or self._stop_evt.is_set():
                return
            self._active = True
            self._thread = threading.Thread(
                target=self._poll_loop,
                name=f"progress-obs-{self.task_id}",
                daemon=True,
            )
            self._thread.start()

    def stop(self) -> None:
        self._stop_evt.set()
        with self._lock:
            self._active = False

    def _interruptible_wait(self, seconds: float) -> bool:
        deadline = time.monotonic() + max(0.0, seconds)
        while time.monotonic() < deadline:
            if self._stop_evt.is_set() or self._is_formal_started_fn():
                return False
            time.sleep(min(0.04, max(0.0, deadline - time.monotonic())))
        return (not self._stop_evt.is_set()) and (not self._is_formal_started_fn())

    def poll_once(self, *, allow_milestone_speak: bool = True, now: Optional[float] = None) -> Dict[str, Any]:
        """Execute one read-only snapshot poll, update ledger, and optionally evaluate MilestoneGate."""
        if self._stop_evt.is_set():
            return self.snapshot()
        ts = time.monotonic() if now is None else float(now)
        try:
            payload = self._read_fn()
        except Exception as exc:
            with self._lock:
                self._last_error = str(exc)
            return self.snapshot()

        entries = payload.get("entries") if isinstance(payload, dict) else None
        if not isinstance(entries, list):
            return self.snapshot()

        new_entries = entries[self.baseline_entry_count :] if len(entries) >= self.baseline_entry_count else entries
        # Anchor past our own newly-sent user entry if present
        start_idx = 0
        for i, item in enumerate(new_entries):
            if isinstance(item, dict) and item.get("kind") == "message" and item.get("role") == "user":
                start_idx = i + 1
        step_entries = new_entries[start_idx:]

        detected_stage = ""
        detected_label = ""
        non_user_steps = 0
        ordered_stages: List[Tuple[str, str]] = []
        for entry in step_entries:
            if isinstance(entry, dict) and entry.get("role") != "user":
                non_user_steps += 1
            res = classify_entry_stage(entry)
            if res is not None:
                st_key, st_lbl = res
                detected_stage, detected_label = st_key, st_lbl
                ordered_stages.append((st_key, st_lbl))

        changed = False
        with self._lock:
            self._poll_count += 1
            self._last_poll_at = ts
            self._last_error = ""
            if non_user_steps != self._step_count:
                self._step_count = non_user_steps
                changed = True
            for st_key, st_lbl in ordered_stages:
                if st_key not in self._visited_stages:
                    self._visited_stages.append(st_key)
                    self._visited_stage_labels.append(st_lbl)
                    changed = True
            if detected_stage and detected_stage != self._current_stage:
                self._current_stage = detected_stage
                self._current_stage_label = detected_label
                changed = True

        snap = self.snapshot(now=ts)
        if changed and self._on_progress is not None and not self._stop_evt.is_set():
            try:
                self._on_progress(snap)
            except Exception:
                pass

        if allow_milestone_speak and detected_stage and not self._stop_evt.is_set():
            decision = self.gate.evaluate(
                detected_stage,
                now=ts,
                user_idle=bool(self._is_user_idle_fn()),
                formal_started=bool(self._is_formal_started_fn()),
            )
            if decision["allow"] and not self._stop_evt.is_set() and not self._is_formal_started_fn():
                phrase = decision["phrase"]
                self.gate.record_announced(detected_stage, phrase, now=ts)
                with self._lock:
                    self._latest_milestone_phrase = phrase
                snap_after = self.snapshot(now=ts)
                if self._on_milestone is not None:
                    try:
                        self._on_milestone(detected_stage, phrase, snap_after)
                    except Exception:
                        pass
                return snap_after
        return snap

    def _poll_loop(self) -> None:
        # Wait one poll interval before first read-only poll so fast turns (<3s) incur zero extra reads
        while self._interruptible_wait(self.poll_interval_s):
            self.poll_once(allow_milestone_speak=True)

    def snapshot(self, *, now: Optional[float] = None) -> Dict[str, Any]:
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            elapsed = max(0.0, ts - self.started_at)
            gate_snap = self.gate.snapshot()
            return {
                "task_id": self.task_id,
                "active": self._active and not self._stop_evt.is_set(),
                "session_id": self.session_id,
                "target_label": self.target_label,
                "elapsed_s": round(elapsed, 1),
                "poll_interval_s": self.poll_interval_s,
                "poll_count": self._poll_count,
                "step_count": self._step_count,
                "current_stage": self._current_stage,
                "current_stage_label": self._current_stage_label,
                "visited_stages": list(self._visited_stages),
                "visited_stage_labels": list(self._visited_stage_labels),
                "latest_milestone_phrase": self._latest_milestone_phrase,
                "announced_count": gate_snap["announced_count"],
                "max_milestones": gate_snap["max_milestones"],
                "min_interval_s": gate_snap["min_interval_s"],
                "announced_stages": gate_snap["announced_stages"],
                "announced_phrases": gate_snap["announced_phrases"],
                "gate_rejections": gate_snap["gate_rejections"],
                "last_error": self._last_error,
            }
