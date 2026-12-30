"""End-to-end per-turn stage latency profiler for Orca Voice Companion UI.

Tracks exact millisecond breakdowns for each voice turn:
  - endpoint_wait_ms: silence/endpointing wait before utterance cut (0 for PTT)
  - asr_ms: local Qwen3-ASR transcription time (including preliminary check if reused)
  - backend_ms: chat/agent backend latency (to reply or first streaming sentence)
  - tts_first_audio_ms: TTS enqueue to first non-silent PCM audio chunk emitted
  - total_turn_ms: end-to-end turn latency (endpoint_wait + processing to first audio / settle)

Exposes `last_turn_latency` and rolling 10-turn averages for `/api/status` and
the collapsed Settings Drawer diagnostics pane.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import math
from statistics import median
import threading
import time
from typing import Any, Deque, Dict, List, Optional


LATENCY_FIELDS = (
    "endpoint_wait_ms",
    "asr_ms",
    "backend_ms",
    "tts_first_audio_ms",
    "total_turn_ms",
)


def _round_ms(val: Optional[float]) -> Optional[float]:
    if val is None:
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if num < 0:
        num = 0.0
    return round(num, 1)


class TurnLatencyProfiler:
    """Thread-safe rolling per-turn latency profiler (default window: 10 turns)."""

    def __init__(self, window_size: int = 10) -> None:
        self.window_size = max(1, int(window_size))
        self._lock = threading.Lock()
        self._active: Dict[int, Dict[str, Any]] = {}
        self._history: Deque[Dict[str, Any]] = deque(maxlen=self.window_size)
        self._by_gen: Dict[int, Dict[str, Any]] = {}
        self._last: Optional[Dict[str, Any]] = None
        self._total_turns: int = 0

    def start_turn(
        self,
        generation: int,
        *,
        trigger: str = "ptt",
        endpoint_wait_ms: float = 0.0,
        smart_turn_ms: Optional[float] = None,
        cut_reason: str = "",
        start_perf: Optional[float] = None,
    ) -> None:
        t0 = time.perf_counter() if start_perf is None else float(start_perf)
        with self._lock:
            self._active[int(generation)] = {
                "generation": int(generation),
                "trigger": str(trigger or "ptt"),
                "cut_reason": str(cut_reason or ""),
                "route": "",
                "chat_backend": "",
                "start_perf": t0,
                "endpoint_wait_ms": _round_ms(endpoint_wait_ms) or 0.0,
                "smart_turn_ms": _round_ms(smart_turn_ms),
                "asr_ms": None,
                "backend_ms": None,
                "tts_first_audio_ms": None,
                "client_playback_delay_ms": None,
                "client_prebuffer_wait_ms": None,
                "total_turn_ms": None,
                "tts_enqueue_perf": None,
                "committed": False,
                "recorded_at": None,
            }
            # Bound active dict size against abandoned generations
            if len(self._active) > 32:
                oldest_key = min(self._active.keys())
                if oldest_key != int(generation):
                    self._active.pop(oldest_key, None)

    def mark_asr(
        self,
        generation: int,
        *,
        asr_ms: float,
        route: str = "",
        chat_backend: str = "",
    ) -> None:
        with self._lock:
            rec = self._active.get(int(generation))
            if rec is None:
                return
            rec["asr_ms"] = _round_ms(asr_ms)
            if route:
                rec["route"] = str(route)
            if chat_backend:
                rec["chat_backend"] = str(chat_backend)

    def mark_backend(
        self,
        generation: int,
        *,
        backend_ms: float,
        route: str = "",
        chat_backend: str = "",
    ) -> None:
        with self._lock:
            rec = self._active.get(int(generation))
            if rec is None:
                return
            rec["backend_ms"] = _round_ms(backend_ms)
            if route:
                rec["route"] = str(route)
            if chat_backend:
                rec["chat_backend"] = str(chat_backend)

    def mark_tts_enqueued(self, generation: int, *, enqueue_perf: Optional[float] = None) -> None:
        t_enq = time.perf_counter() if enqueue_perf is None else float(enqueue_perf)
        with self._lock:
            rec = self._active.get(int(generation))
            if rec is None:
                return
            if rec["tts_enqueue_perf"] is None:
                rec["tts_enqueue_perf"] = t_enq

    def mark_tts_first_audio(
        self,
        generation: int,
        *,
        tts_first_audio_ms: Optional[float] = None,
        now_perf: Optional[float] = None,
    ) -> Optional[Dict[str, Any]]:
        t_now = time.perf_counter() if now_perf is None else float(now_perf)
        with self._lock:
            rec = self._active.get(int(generation))
            if rec is None:
                return None
            if tts_first_audio_ms is not None:
                tts_ms = _round_ms(tts_first_audio_ms)
            elif rec.get("tts_enqueue_perf") is not None:
                tts_ms = _round_ms((t_now - float(rec["tts_enqueue_perf"])) * 1000.0)
            else:
                tts_ms = 0.0
            rec["tts_first_audio_ms"] = tts_ms
            wall_ms = max(0.0, (t_now - float(rec["start_perf"])) * 1000.0)
            stage_sum_ms = (
                float(rec.get("asr_ms") or 0.0)
                + float(rec.get("backend_ms") or 0.0)
                + float(tts_ms or 0.0)
            )
            rec["total_turn_ms"] = _round_ms(float(rec["endpoint_wait_ms"] or 0.0) + max(wall_ms, stage_sum_ms))
            return self._commit_locked(rec)

    def finalize_turn(
        self,
        generation: int,
        *,
        route: str = "",
        chat_backend: str = "",
        now_perf: Optional[float] = None,
        only_if_uncommitted: bool = True,
    ) -> Optional[Dict[str, Any]]:
        t_now = time.perf_counter() if now_perf is None else float(now_perf)
        with self._lock:
            rec = self._active.get(int(generation))
            if rec is None:
                return None
            if route:
                rec["route"] = str(route)
            if chat_backend:
                rec["chat_backend"] = str(chat_backend)
            if rec["committed"] and only_if_uncommitted:
                pub = self._by_gen.get(int(generation))
                if pub is not None:
                    if route:
                        pub["route"] = str(route)
                    if chat_backend:
                        pub["chat_backend"] = str(chat_backend)
                return dict(pub) if pub is not None else None
            wall_ms = (t_now - float(rec["start_perf"])) * 1000.0
            if rec["total_turn_ms"] is None:
                rec["total_turn_ms"] = _round_ms(float(rec["endpoint_wait_ms"] or 0.0) + max(0.0, wall_ms))
            return self._commit_locked(rec)

    def record_client_playback(
        self,
        generation: int,
        *,
        client_playback_delay_ms: Optional[float] = None,
        prebuffer_wait_ms: Optional[float] = None,
    ) -> Optional[Dict[str, Any]]:
        """Attach client-side WebAudio scheduling latency reported by web/audio-player.js."""
        with self._lock:
            pub = self._by_gen.get(int(generation))
            active = self._active.get(int(generation))
            d_ms = _round_ms(client_playback_delay_ms)
            p_ms = _round_ms(prebuffer_wait_ms)
            if active is not None:
                if d_ms is not None:
                    active["client_playback_delay_ms"] = d_ms
                if p_ms is not None:
                    active["client_prebuffer_wait_ms"] = p_ms
            if pub is not None:
                if d_ms is not None:
                    pub["client_playback_delay_ms"] = d_ms
                if p_ms is not None:
                    pub["client_prebuffer_wait_ms"] = p_ms
                if self._last is not None and self._last.get("generation") == int(generation):
                    self._last = dict(pub)
                return dict(pub)
            return None

    def _public_record(self, rec: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "generation": rec["generation"],
            "trigger": rec["trigger"],
            "cut_reason": rec["cut_reason"],
            "route": rec["route"],
            "chat_backend": rec["chat_backend"],
            "endpoint_wait_ms": rec["endpoint_wait_ms"],
            "smart_turn_ms": rec["smart_turn_ms"],
            "asr_ms": rec["asr_ms"],
            "backend_ms": rec["backend_ms"],
            "tts_first_audio_ms": rec["tts_first_audio_ms"],
            "client_playback_delay_ms": rec["client_playback_delay_ms"],
            "client_prebuffer_wait_ms": rec["client_prebuffer_wait_ms"],
            "total_turn_ms": rec["total_turn_ms"],
            "recorded_at": rec["recorded_at"],
        }

    def _commit_locked(self, rec: Dict[str, Any]) -> Dict[str, Any]:
        rec["recorded_at"] = round(time.time(), 3)
        pub = self._public_record(rec)
        gen = int(rec["generation"])
        if not rec["committed"]:
            rec["committed"] = True
            self._total_turns += 1
            self._history.append(pub)
        else:
            # Update existing committed entry in-place
            for idx, item in enumerate(self._history):
                if item.get("generation") == gen:
                    self._history[idx] = pub
                    break
        self._by_gen[gen] = pub
        # Keep _by_gen bounded to current history
        valid_gens = {item["generation"] for item in self._history}
        for k in list(self._by_gen.keys()):
            if k not in valid_gens:
                self._by_gen.pop(k, None)
        self._last = dict(pub)
        return dict(pub)

    def _compute_averages_locked(self) -> Dict[str, Optional[float]]:
        avgs: Dict[str, Optional[float]] = {}
        for field in LATENCY_FIELDS:
            vals = [float(item[field]) for item in self._history if item.get(field) is not None]
            avgs[field] = round(sum(vals) / len(vals), 1) if vals else None
        return avgs

    def get_last_turn(self) -> Optional[Dict[str, Any]]:
        with self._lock:
            return dict(self._last) if self._last is not None else None

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            recent: List[Dict[str, Any]] = [dict(item) for item in self._history]
            return {
                "ready": True,
                "window_size": self.window_size,
                "turn_count": self._total_turns,
                "recent_count": len(recent),
                "last_turn_latency": dict(self._last) if self._last is not None else None,
                "recent_avg_ms": self._compute_averages_locked(),
                "recent_turns": recent,
            }


def gui_percentiles(samples):
    """B4 convention: median and nearest-rank P95, excluding missing events only."""
    values = sorted(v for v in samples if v is not None)
    n = len(values)
    return dict(n=n, p50=round(median(values), 4) if n else None,
                p95=round(values[math.ceil(.95 * n) - 1], 4) if n else None)


@dataclass
class GuiTaskMetrics:
    """Opt-in, single task / single writer. Never retain prompts, frames or model output."""

    feedback_ms: Optional[float] = None
    dispatch_ms: Optional[float] = None
    interrupt_ms: Optional[float] = None
    step_ms: List[float] = field(default_factory=list)
    clicks: List[Optional[bool]] = field(default_factory=list)
    dispatches_after_stop: int = 0
    after_stop: int = 0
    action_retries: int = 0
    reported_done: bool = False
    verified: Optional[bool] = None
    requests: List[Dict[str, int]] = field(default_factory=list)
    request_retries: int = 0
    _last_round: Optional[int] = None

    _plan_request: int = -1

    def begin_request(self, round_idx: int, *, review: bool = False) -> None:
        # A nested local review isn't a retry. Parent SSE can still yield usage afterwards.
        if review:
            self.requests.append({})
            return
        self._plan_request = len(self.requests)
        # Same round: parameter retry, endpoint negotiation or model failover.
        self.request_retries += int(round_idx == self._last_round)
        self._last_round = round_idx
        self.requests.append({})

    def observe_usage(self, event: Any, *, review: bool = False) -> None:
        # Cumulative usage can be repeated on many SSE chunks. Keep the last
        # available value per field per POST, never infer totals or read ahead.
        if not isinstance(event, dict) or not self.requests:
            return
        response = event.get("response")
        usage = event.get("usageMetadata") or event.get("usage")
        if not usage and isinstance(response, dict):
            usage = response.get("usage")
        if not isinstance(usage, dict):
            return
        for name, keys in (
            ("input", ("promptTokenCount", "prompt_tokens", "input_tokens")),
            ("output", ("candidatesTokenCount", "completion_tokens", "output_tokens")),
            ("total", ("totalTokenCount", "total_tokens")),
        ):
            for key in keys:
                value = usage.get(key)
                if type(value) is int and value >= 0:
                    self.requests[-1 if review else self._plan_request][name] = value
                    break


def summarize_gui_tasks(tasks: List[GuiTaskMetrics]) -> Dict[str, Any]:
    """Aggregate after the worker goes idle. A model 'done' is not an oracle."""
    clicks = [hit for task in tasks for hit in task.clicks]
    requests = [req for task in tasks for req in task.requests]
    verified = sum(t.verified is True for t in tasks)
    hits, misses = clicks.count(True), clicks.count(False)
    tokens = {}
    for key in ("input", "output", "total"):
        values = [r[key] for r in requests if key in r]
        tokens[key] = dict(known_requests=len(values), sum=sum(values) if values else None)
    return dict(
        tasks=len(tasks), dispatched=sum(t.dispatch_ms is not None for t in tasks),
        reported_done=sum(t.reported_done for t in tasks), verified=verified,
        failed=sum(t.verified is False for t in tasks), unknown=sum(t.verified is None for t in tasks),
        completion_rate=verified / len(tasks) if tasks else None,
        clicks=len(clicks), hits=hits, misses=misses, unknown_clicks=clicks.count(None),
        misclick_rate=misses / (hits + misses) if hits + misses else None,
        dispatches_after_stop=sum(t.dispatches_after_stop for t in tasks),
        after_stop=sum(t.after_stop for t in tasks),
        action_retries=sum(t.action_retries for t in tasks),
        requests=len(requests), request_retries=sum(t.request_retries for t in tasks), tokens=tokens,
        feedback_ms=gui_percentiles(t.feedback_ms for t in tasks),
        dispatch_ms=gui_percentiles(t.dispatch_ms for t in tasks),
        step_ms=gui_percentiles(ms for t in tasks for ms in t.step_ms),
        interrupt_ms=gui_percentiles(t.interrupt_ms for t in tasks),
    )
