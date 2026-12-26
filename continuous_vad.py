"""Local Silero VAD continuous speech detector & anti-echo barge-in state machine.

- Runs local silero_vad.onnx on CPU (1 thread, 0 VRAM), auto-discovered from ./models or ORCA_ASR_VAD_MODEL.
- Processes 16 kHz mono s16le / float32 audio in 512-sample (32 ms) frames.
- Provides:
  1. Pre-roll ring buffer so speech onset ("起音") is never clipped.
  2. Configurable silence tail threshold (default 1500 ms, slider 0.8s–3.0s persisted)
     for natural pause tolerance without cutting off mid-thought.
  3. Unfinished semantic sentence continuation grace (~1000 ms): if preliminary ASR looks
     clearly unfinished (short fragment without sentence-ending punctuation or ending in
     conjunctions/particles like 但是/不过/而且/还有/就是/然后/因为/所以/如果/或者/里/的/呢/啊/把/给),
     seamlessly extends listening and merges continuation audio into one combined utterance.
  4. Echo- and noise-resistant barge-in detection during TTS playback requiring both
     sustained multi-frame Silero speech probability AND elevated RMS energy before
     interrupting playback, preserving the onset audio into the new turn.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple
import unicodedata

import numpy as np

def _discover_default_silero_vad_model() -> Path:
    project_root = Path(__file__).resolve().parent
    roots: List[Path] = [project_root / "models"]
    local_app_data = (os.environ.get("LOCALAPPDATA") or "").strip()
    if local_app_data:
        roots.append(Path(local_app_data) / "Orca Voice Companion" / "models")
    roots.append(Path.home() / ".cache" / "orca-voice-companion" / "models")
    roots.append(project_root.parent / "asr-bench" / "models")
    for root in roots:
        cand = root / "silero_vad.onnx"
        if cand.is_file():
            return cand
    return project_root / "models" / "silero_vad.onnx"


DEFAULT_SILERO_VAD_MODEL = _discover_default_silero_vad_model()
VAD_SAMPLE_RATE = 16000
VAD_WINDOW_SAMPLES = 512  # 32 ms @ 16 kHz
VAD_FRAME_MS = (VAD_WINDOW_SAMPLES * 1000.0) / VAD_SAMPLE_RATE  # 32.0 ms
DEFAULT_SILENCE_MS = 1500
MIN_UI_SILENCE_MS = 800
MAX_UI_SILENCE_MS = 3000
DEFAULT_CONTINUATION_GRACE_MS = 1000
DEFAULT_SMART_TURN_SILENCE_MS = 480
DEFAULT_SMART_TURN_THRESHOLD = 0.50

_INCOMPLETE_MULTI_ENDINGS: Tuple[str, ...] = (
    "比如说", "但是", "不过", "而且", "还有", "就是", "然后", "因为", "所以",
    "如果", "或者", "并且", "以及", "还是", "虽然", "既然", "只要", "除非",
    "比如", "另外", "同时", "接着", "那个", "这个", "关于",
)
_INCOMPLETE_SINGLE_ENDINGS: Tuple[str, ...] = (
    "里", "的", "呢", "啊", "把", "给", "和", "跟", "与", "在", "从", "向", "对", "为", "被", "让",
)
_COMPLETE_SHORT_REPLIES = frozenset({
    "你好", "您好", "好的", "是的", "对的", "可以", "可以的", "行", "行吧", "没问题",
    "谢谢", "感谢", "明白", "知道了", "没事", "没事的", "不用了", "算了",
    "停止", "取消", "暂停", "再见", "拜拜", "嗯嗯", "好的谢谢",
})


def local_continuous_vad_config_path() -> Optional[Path]:
    root = os.environ.get("LOCALAPPDATA")
    return Path(root) / "Orca Voice Companion" / "continuous-vad.json" if root else None


def load_continuous_vad_prefs(path: Optional[Path]) -> Dict[str, Any]:
    if path is None or not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_continuous_vad_prefs(
    path: Optional[Path],
    *,
    silence_ms: int,
    continuation_grace_ms: int,
    smart_turn_enabled: Optional[bool] = None,
) -> None:
    if path is None:
        return
    payload: Dict[str, Any] = {
        "silence_ms": int(silence_ms),
        "pause_tolerance_s": round(int(silence_ms) / 1000.0, 2),
        "continuation_grace_ms": int(continuation_grace_ms),
        "saved_at": round(time.time(), 3),
    }
    if smart_turn_enabled is not None:
        payload["smart_turn_enabled"] = bool(smart_turn_enabled)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass


def is_likely_incomplete_utterance(text: str) -> Tuple[bool, str]:
    """Heuristic check for whether preliminary ASR text looks clearly unfinished mid-thought.

    Returns (is_incomplete, reason_code).
    Complete sentences & standard greetings return (False, "").
    """
    raw = unicodedata.normalize("NFKC", (text or "").strip())
    if not raw:
        return False, ""

    has_terminal_punct = bool(re.search(r"[。！？!?\.]+$", raw))
    has_pause_punct = bool(re.search(r"[，、,;；…—\-:：]+$", raw))
    body = re.sub(r"[\s，。！？、,;；.!?\-—…:：\"'“”‘’()（）]+$", "", raw)
    core = re.sub(r"[\s，。！？、,;；.!?\-—…:：\"'“”‘’()（）]+", "", raw)
    if not core:
        return False, ""
    if core in _COMPLETE_SHORT_REPLIES:
        return False, ""

    # 1. Trailing unfinished multi-character conjunction/connector (even if ASR appended a period on pause)
    for word in _INCOMPLETE_MULTI_ENDINGS:
        if body.endswith(word):
            return True, f"unfinished_word:{word}"

    # 2. Trailing unfinished single-character particle/preposition
    for ch in _INCOMPLETE_SINGLE_ENDINGS:
        if body.endswith(ch):
            return True, f"unfinished_char:{ch}"

    # 3. Explicitly ends with comma / pause punctuation / ellipsis
    if has_pause_punct:
        return True, "trailing_pause_punct"

    # 4. Very short fragment with no sentence-ending punctuation
    if not has_terminal_punct and len(core) <= 5:
        return True, f"short_no_terminal:{len(core)}"

    return False, ""


def _env_float(name: str, default: float, lo: float, hi: float) -> float:
    raw = os.environ.get(name, "").strip()
    if raw:
        try:
            return max(lo, min(hi, float(raw)))
        except ValueError:
            pass
    return default


def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    raw = os.environ.get(name, "").strip()
    if raw:
        try:
            return max(lo, min(hi, int(raw)))
        except ValueError:
            pass
    return default


@dataclass
class ContinuousVADConfig:
    silence_ms: int = DEFAULT_SILENCE_MS
    continuation_grace_ms: int = DEFAULT_CONTINUATION_GRACE_MS
    continuation_protection: bool = True
    max_continuation_extensions: int = 2
    smart_turn_enabled: bool = True
    smart_turn_silence_ms: int = DEFAULT_SMART_TURN_SILENCE_MS
    smart_turn_threshold: float = DEFAULT_SMART_TURN_THRESHOLD
    min_speech_ms: int = 250
    max_speech_s: float = 15.0
    vad_threshold: float = 0.50
    vad_neg_threshold: float = 0.35
    min_speech_rms: float = 0.008
    start_frames: int = 3
    preroll_frames: int = 14  # ~448 ms pre-roll preserves full onset even after barge-in confirm
    barge_in_prob_threshold: float = 0.65
    barge_in_rms_threshold: float = 0.035
    barge_in_confirm_frames: int = 5  # ~160 ms sustained high-energy speech (during speaking)
    barge_in_grace_ms: int = 220
    # Anti-burst gating for quiet waiting stages (thinking / synthesizing): no speaker echo,
    # still rejects brief 1-3 frame clicks/knocks and faint background noise.
    thinking_barge_in_prob_threshold: float = 0.60
    thinking_barge_in_rms_threshold: float = 0.018
    thinking_barge_in_confirm_frames: int = 4  # ~128 ms sustained speech
    thinking_barge_in_grace_ms: int = 80

    @classmethod
    def from_env(cls, persisted: Optional[Dict[str, Any]] = None) -> "ContinuousVADConfig":
        default_sil = DEFAULT_SILENCE_MS
        default_grace = DEFAULT_CONTINUATION_GRACE_MS
        default_smart_turn = True
        if isinstance(persisted, dict):
            if persisted.get("silence_ms") is not None:
                try:
                    default_sil = max(MIN_UI_SILENCE_MS, min(MAX_UI_SILENCE_MS, int(persisted["silence_ms"])))
                except (TypeError, ValueError):
                    pass
            if persisted.get("continuation_grace_ms") is not None:
                try:
                    default_grace = max(0, min(2500, int(persisted["continuation_grace_ms"])))
                except (TypeError, ValueError):
                    pass
            if isinstance(persisted.get("smart_turn_enabled"), bool):
                default_smart_turn = persisted["smart_turn_enabled"]
        env_st = os.environ.get("PARASITE_SMART_TURN_ENABLED", "").strip()
        if env_st:
            default_smart_turn = env_st not in ("0", "false", "False", "off", "no")
        return cls(
            silence_ms=_env_int("PARASITE_CONTINUOUS_SILENCE_MS", default_sil, 300, MAX_UI_SILENCE_MS),
            continuation_grace_ms=_env_int("PARASITE_CONTINUATION_GRACE_MS", default_grace, 0, 2500),
            continuation_protection=os.environ.get("PARASITE_CONTINUATION_PROTECTION", "1").strip() not in ("0", "false", "False"),
            max_continuation_extensions=_env_int("PARASITE_MAX_CONTINUATION_EXTENSIONS", 2, 0, 5),
            smart_turn_enabled=default_smart_turn,
            smart_turn_silence_ms=_env_int("PARASITE_SMART_TURN_SILENCE_MS", DEFAULT_SMART_TURN_SILENCE_MS, 320, 900),
            smart_turn_threshold=_env_float("PARASITE_SMART_TURN_THRESHOLD", DEFAULT_SMART_TURN_THRESHOLD, 0.1, 0.95),
            min_speech_ms=_env_int("PARASITE_CONTINUOUS_MIN_SPEECH_MS", 250, 120, 1500),
            max_speech_s=_env_float("PARASITE_CONTINUOUS_MAX_SPEECH_S", 15.0, 5.0, 30.0),
            vad_threshold=_env_float("PARASITE_VAD_THRESHOLD", 0.50, 0.2, 0.9),
            vad_neg_threshold=_env_float("PARASITE_VAD_NEG_THRESHOLD", 0.35, 0.1, 0.8),
            min_speech_rms=_env_float("PARASITE_VAD_MIN_RMS", 0.008, 0.001, 0.1),
            start_frames=_env_int("PARASITE_VAD_START_FRAMES", 3, 1, 12),
            preroll_frames=_env_int("PARASITE_VAD_PREROLL_FRAMES", 14, 6, 30),
            barge_in_prob_threshold=_env_float("PARASITE_BARGE_IN_PROB", 0.65, 0.35, 0.95),
            barge_in_rms_threshold=_env_float("PARASITE_BARGE_IN_RMS", 0.035, 0.01, 0.35),
            barge_in_confirm_frames=_env_int("PARASITE_BARGE_IN_FRAMES", 5, 2, 20),
            barge_in_grace_ms=_env_int("PARASITE_BARGE_IN_GRACE_MS", 220, 0, 1500),
            thinking_barge_in_prob_threshold=_env_float("PARASITE_THINKING_BARGE_IN_PROB", 0.60, 0.35, 0.95),
            thinking_barge_in_rms_threshold=_env_float("PARASITE_THINKING_BARGE_IN_RMS", 0.018, 0.005, 0.35),
            thinking_barge_in_confirm_frames=_env_int("PARASITE_THINKING_BARGE_IN_FRAMES", 4, 2, 20),
            thinking_barge_in_grace_ms=_env_int("PARASITE_THINKING_BARGE_IN_GRACE_MS", 80, 0, 1500),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "silence_ms": int(self.silence_ms),
            "pause_tolerance_s": round(int(self.silence_ms) / 1000.0, 2),
            "min_pause_tolerance_s": round(MIN_UI_SILENCE_MS / 1000.0, 2),
            "max_pause_tolerance_s": round(MAX_UI_SILENCE_MS / 1000.0, 2),
            "continuation_grace_ms": int(self.continuation_grace_ms),
            "continuation_protection": bool(self.continuation_protection),
            "max_continuation_extensions": int(self.max_continuation_extensions),
            "smart_turn_enabled": bool(self.smart_turn_enabled),
            "smart_turn_silence_ms": int(self.smart_turn_silence_ms),
            "smart_turn_threshold": round(float(self.smart_turn_threshold), 3),
            "min_speech_ms": int(self.min_speech_ms),
            "max_speech_s": round(float(self.max_speech_s), 2),
            "vad_threshold": round(float(self.vad_threshold), 3),
            "vad_neg_threshold": round(float(self.vad_neg_threshold), 3),
            "min_speech_rms": round(float(self.min_speech_rms), 4),
            "start_frames": int(self.start_frames),
            "preroll_frames": int(self.preroll_frames),
            "barge_in_prob_threshold": round(float(self.barge_in_prob_threshold), 3),
            "barge_in_rms_threshold": round(float(self.barge_in_rms_threshold), 4),
            "barge_in_confirm_frames": int(self.barge_in_confirm_frames),
            "barge_in_grace_ms": int(self.barge_in_grace_ms),
            "thinking_barge_in_prob_threshold": round(float(self.thinking_barge_in_prob_threshold), 3),
            "thinking_barge_in_rms_threshold": round(float(self.thinking_barge_in_rms_threshold), 4),
            "thinking_barge_in_confirm_frames": int(self.thinking_barge_in_confirm_frames),
            "thinking_barge_in_grace_ms": int(self.thinking_barge_in_grace_ms),
        }


class SileroFrameVAD:
    """Thread-safe 16 kHz / 512-sample CPU ONNX Silero VAD scorer (zero VRAM)."""

    def __init__(self, model_path: Optional[Path] = None):
        env_path = (
            os.environ.get("ORCA_ASR_VAD_MODEL")
            or os.environ.get("ORCA_SILERO_VAD_MODEL")
            or os.environ.get("QWEN3_ASR_VAD_MODEL")
        )
        if model_path is not None:
            self.model_path = Path(model_path)
        elif env_path and env_path.strip():
            self.model_path = Path(env_path.strip())
        else:
            self.model_path = DEFAULT_SILERO_VAD_MODEL
        self._lock = threading.Lock()
        self._session = None
        self._h = np.zeros((2, 1, 64), dtype=np.float32)
        self._c = np.zeros((2, 1, 64), dtype=np.float32)

    @property
    def ready(self) -> bool:
        return self._session is not None

    def warm(self) -> None:
        with self._lock:
            if self._session is not None:
                return
            if not self.model_path.is_file():
                raise FileNotFoundError(f"找不到本地 Silero VAD 模型：{self.model_path}")
            import onnxruntime as ort

            opts = ort.SessionOptions()
            opts.intra_op_num_threads = 1
            opts.inter_op_num_threads = 1
            self._session = ort.InferenceSession(
                str(self.model_path),
                sess_options=opts,
                providers=["CPUExecutionProvider"],
            )
            self._h = np.zeros((2, 1, 64), dtype=np.float32)
            self._c = np.zeros((2, 1, 64), dtype=np.float32)

    def reset(self) -> None:
        with self._lock:
            self._h.fill(0.0)
            self._c.fill(0.0)

    def score_frame(self, frame_f32: np.ndarray) -> Tuple[float, float]:
        """Score a 512-sample float32 frame in [-1, 1]; returns (speech_prob, rms)."""
        if frame_f32.size != VAD_WINDOW_SAMPLES:
            raise ValueError(f"Expected {VAD_WINDOW_SAMPLES} samples, got {frame_f32.size}")
        centered = frame_f32 - float(np.mean(frame_f32))
        rms = float(np.sqrt(np.mean(centered * centered)))
        with self._lock:
            if self._session is None:
                self.warm()
            x = np.ascontiguousarray(frame_f32, dtype=np.float32).reshape(1, VAD_WINDOW_SAMPLES)
            prob, new_h, new_c = self._session.run(
                None,
                {"x": x, "h": self._h, "c": self._c},
            )
            self._h = new_h
            self._c = new_c
            return float(prob[0, 0]), rms


class ContinuousSpeechDetector:
    """Frame-by-frame continuous listening & barge-in segmentation engine.

    Modes:
      - "off": ignores all incoming PCM.
      - "listening": detects speech start (prob >= vad_threshold & rms >= min_speech_rms
        for `start_frames` consecutive frames), transitions to "capturing" with pre-roll.
      - "capturing": buffers speech frames until consecutive silence >= `silence_ms`
        (or `max_speech_s`), then invokes `on_utterance(audio_f32, meta)`.
      - "monitoring_barge_in": active during TTS playback. Rejects echo/clicks; requires
        `barge_in_confirm_frames` consecutive frames with prob >= `barge_in_prob_threshold`
        and rms >= `barge_in_rms_threshold` (after `barge_in_grace_ms`). On trigger, invokes
        `on_barge_in(onset_f32, meta)` and immediately enters "capturing" with the full
        pre-roll + onset preserved!
      - "paused_busy": keeps mic open without buffering or starting overlapping turns.
    """

    def __init__(
        self,
        vad: SileroFrameVAD,
        config: Optional[ContinuousVADConfig] = None,
        *,
        on_speech_start: Optional[Callable[[Dict[str, Any]], None]] = None,
        on_barge_in: Optional[Callable[[np.ndarray, Dict[str, Any]], None]] = None,
        on_capture_chunk: Optional[Callable[[bytes, float], None]] = None,
        on_utterance: Optional[Callable[[np.ndarray, Dict[str, Any]], None]] = None,
        incomplete_checker: Optional[Callable[[np.ndarray], Tuple[bool, str, str]]] = None,
        on_continuation_grace: Optional[Callable[[Dict[str, Any]], None]] = None,
        on_continuation_merged: Optional[Callable[[Dict[str, Any]], None]] = None,
        smart_turn_predictor: Optional[Any] = None,
        on_smart_turn_decision: Optional[Callable[[Dict[str, Any]], None]] = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.vad = vad
        self.config = config or ContinuousVADConfig.from_env()
        self._on_speech_start = on_speech_start
        self._on_barge_in = on_barge_in
        self._on_capture_chunk = on_capture_chunk
        self._on_utterance = on_utterance
        self._incomplete_checker = incomplete_checker
        self._on_continuation_grace = on_continuation_grace
        self._on_continuation_merged = on_continuation_merged
        self._smart_turn_predictor = smart_turn_predictor
        self._on_smart_turn_decision = on_smart_turn_decision
        self._clock = clock

        self._lock = threading.RLock()
        self._mode: str = "off"
        self._barge_in_stage: str = ""
        self._byte_carry = bytearray()
        self._preroll: Deque[np.ndarray] = deque(maxlen=max(6, self.config.preroll_frames))
        self._start_streak: int = 0
        self._barge_in_streak: int = 0
        self._barge_in_rms_window: List[float] = []
        self._barge_in_ready_at: float = 0.0
        self._barge_in_peak_rms: float = 0.0
        self._barge_in_peak_prob: float = 0.0

        self._capture_frames: List[np.ndarray] = []
        self._speech_frames: int = 0
        self._silence_frames: int = 0
        self._capture_from_barge_in: bool = False
        self._capture_barge_in_stage: str = ""
        self._capture_onset_samples: int = 0

        # Unfinished semantic sentence continuation grace state
        self._grace_base_frames: List[np.ndarray] = []
        self._grace_tail_frames: List[np.ndarray] = []
        self._grace_base_speech_frames: int = 0
        self._grace_base_meta: Dict[str, Any] = {}
        self._grace_prelim_text: str = ""
        self._grace_reason: str = ""
        self._grace_silence_frames: int = 0
        self._grace_speech_streak: int = 0
        self._grace_extensions_used: int = 0
        self._grace_limit_frames_override: Optional[int] = None
        self._capture_was_merged: bool = False
        self._smart_turn_checked_for_pause: bool = False
        self._smart_turn_held_this_turn: bool = False

        self.barge_in_count: int = 0
        self.barge_in_by_stage: Dict[str, int] = {
            "thinking": 0,
            "synthesizing": 0,
            "speaking": 0,
        }
        self.barge_in_rejected_low_rms: int = 0
        self.barge_in_rejected_short_burst: int = 0
        self.utterances_emitted: int = 0
        self.continuation_grace_triggers: int = 0
        self.continuation_merges: int = 0
        self.continuation_grace_expirations: int = 0
        self.smart_turn_checks: int = 0
        self.smart_turn_fast_cuts: int = 0
        self.smart_turn_hold_waits: int = 0
        self.smart_turn_fallbacks: int = 0
        self.last_smart_turn_result: Optional[Dict[str, Any]] = None

    @property
    def mode(self) -> str:
        with self._lock:
            return self._mode

    @property
    def barge_in_stage(self) -> str:
        with self._lock:
            return self._barge_in_stage

    def update_config(
        self,
        *,
        silence_ms: Optional[int] = None,
        continuation_grace_ms: Optional[int] = None,
        continuation_protection: Optional[bool] = None,
        smart_turn_enabled: Optional[bool] = None,
        smart_turn_silence_ms: Optional[int] = None,
        smart_turn_threshold: Optional[float] = None,
        barge_in_rms: Optional[float] = None,
        barge_in_frames: Optional[int] = None,
        barge_in_grace_ms: Optional[int] = None,
        thinking_barge_in_rms: Optional[float] = None,
        thinking_barge_in_frames: Optional[int] = None,
        thinking_barge_in_grace_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        with self._lock:
            if silence_ms is not None:
                self.config.silence_ms = max(250, min(MAX_UI_SILENCE_MS, int(silence_ms)))
            if continuation_grace_ms is not None:
                self.config.continuation_grace_ms = max(0, min(2500, int(continuation_grace_ms)))
            if continuation_protection is not None:
                self.config.continuation_protection = bool(continuation_protection)
            if smart_turn_enabled is not None:
                self.config.smart_turn_enabled = bool(smart_turn_enabled)
            if smart_turn_silence_ms is not None:
                self.config.smart_turn_silence_ms = max(320, min(900, int(smart_turn_silence_ms)))
            if smart_turn_threshold is not None:
                self.config.smart_turn_threshold = max(0.1, min(0.95, float(smart_turn_threshold)))
            if barge_in_rms is not None:
                self.config.barge_in_rms_threshold = max(0.005, min(0.35, float(barge_in_rms)))
            if barge_in_frames is not None:
                self.config.barge_in_confirm_frames = max(2, min(20, int(barge_in_frames)))
            if barge_in_grace_ms is not None:
                self.config.barge_in_grace_ms = max(0, min(1500, int(barge_in_grace_ms)))
            if thinking_barge_in_rms is not None:
                self.config.thinking_barge_in_rms_threshold = max(0.005, min(0.35, float(thinking_barge_in_rms)))
            if thinking_barge_in_frames is not None:
                self.config.thinking_barge_in_confirm_frames = max(2, min(20, int(thinking_barge_in_frames)))
            if thinking_barge_in_grace_ms is not None:
                self.config.thinking_barge_in_grace_ms = max(0, min(1500, int(thinking_barge_in_grace_ms)))
            return self.config.to_dict()

    def _clear_grace_locked(self) -> None:
        self._grace_base_frames = []
        self._grace_tail_frames = []
        self._grace_base_speech_frames = 0
        self._grace_base_meta = {}
        self._grace_prelim_text = ""
        self._grace_reason = ""
        self._grace_silence_frames = 0
        self._grace_speech_streak = 0
        self._grace_extensions_used = 0
        self._grace_limit_frames_override = None
        self._capture_was_merged = False
        self._smart_turn_checked_for_pause = False
        self._smart_turn_held_this_turn = False

    def set_mode(self, mode: str, *, grace_ms: Optional[int] = None, stage: Optional[str] = None) -> None:
        if mode not in ("off", "listening", "monitoring_barge_in", "paused_busy"):
            raise ValueError(f"Unsupported continuous detector mode: {mode}")
        with self._lock:
            prev = self._mode
            # Seamless stage update (e.g., thinking -> synthesizing -> speaking) inside the same turn:
            # keep preroll and any in-progress speech onset streak intact so onset is never clipped!
            if prev == "monitoring_barge_in" and mode == "monitoring_barge_in":
                if stage is not None:
                    self._barge_in_stage = str(stage)
                if grace_ms is not None:
                    g = max(0, int(grace_ms))
                    self._barge_in_ready_at = self._clock() + (g / 1000.0)
                return

            self._mode = mode
            self._barge_in_stage = (
                (str(stage) if stage is not None else "speaking") if mode == "monitoring_barge_in" else ""
            )
            self._byte_carry.clear()
            self._start_streak = 0
            self._barge_in_streak = 0
            self._barge_in_rms_window = []
            self._barge_in_peak_rms = 0.0
            self._barge_in_peak_prob = 0.0
            self._capture_frames = []
            self._speech_frames = 0
            self._silence_frames = 0
            self._capture_from_barge_in = False
            self._capture_barge_in_stage = ""
            self._capture_onset_samples = 0
            self._clear_grace_locked()
            if mode in ("off", "paused_busy"):
                self._preroll.clear()
            if prev != mode:
                self.vad.reset()
            if mode == "monitoring_barge_in":
                default_grace = (
                    min(self.config.barge_in_grace_ms, self.config.thinking_barge_in_grace_ms)
                    if self._barge_in_stage in ("thinking", "synthesizing")
                    else self.config.barge_in_grace_ms
                )
                g = default_grace if grace_ms is None else max(0, int(grace_ms))
                self._barge_in_ready_at = self._clock() + (g / 1000.0)
                self._preroll.clear()

    def reset_all(self) -> None:
        with self._lock:
            self.set_mode("off")

    def feed_pcm_s16le(self, pcm_bytes: bytes) -> None:
        """Feed arbitrary-length 16 kHz mono s16le PCM bytes through Silero VAD."""
        if not pcm_bytes:
            return
        with self._lock:
            if self._mode in ("off", "paused_busy"):
                return
            self._byte_carry.extend(pcm_bytes)
            frame_bytes = VAD_WINDOW_SAMPLES * 2
            raw_frames: List[bytes] = []
            while len(self._byte_carry) >= frame_bytes:
                raw_frames.append(bytes(self._byte_carry[:frame_bytes]))
                del self._byte_carry[:frame_bytes]

        for raw in raw_frames:
            frame_f32 = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
            self._process_frame(raw, frame_f32)

    def _process_frame(self, raw_s16le: bytes, frame_f32: np.ndarray) -> None:
        prob, rms = self.vad.score_frame(frame_f32)

        cb_speech_start: Optional[Dict[str, Any]] = None
        cb_barge_in: Optional[Tuple[np.ndarray, Dict[str, Any]]] = None
        cb_chunk: Optional[Tuple[bytes, float]] = None
        cb_utterance: Optional[Tuple[np.ndarray, Dict[str, Any]]] = None
        cb_grace_started: Optional[Dict[str, Any]] = None
        cb_grace_merged: Optional[Dict[str, Any]] = None
        cb_smart_turn_decision: Optional[Dict[str, Any]] = None
        pending_incomplete_check: Optional[Tuple[np.ndarray, List[np.ndarray], int, Dict[str, Any], int]] = None
        pending_smart_turn_audio: Optional[Tuple[np.ndarray, float]] = None

        with self._lock:
            mode = self._mode
            if mode in ("off", "paused_busy"):
                return

            cfg = self.config
            silence_limit_frames = max(1, int(math.ceil(cfg.silence_ms / VAD_FRAME_MS)))
            grace_limit_frames = max(1, int(math.ceil(cfg.continuation_grace_ms / VAD_FRAME_MS))) if cfg.continuation_grace_ms > 0 else 0
            min_speech_frames = max(1, int(math.ceil(cfg.min_speech_ms / VAD_FRAME_MS)))
            max_capture_frames = max(10, int(math.ceil((cfg.max_speech_s * 1000.0) / VAD_FRAME_MS)))

            if mode == "listening":
                self._preroll.append(frame_f32.copy())
                is_speech = (prob >= cfg.vad_threshold) and (rms >= cfg.min_speech_rms)
                if is_speech:
                    self._start_streak += 1
                    if self._start_streak >= cfg.start_frames:
                        self._mode = "capturing"
                        self._capture_frames = list(self._preroll)
                        self._preroll.clear()
                        self._speech_frames = self._start_streak
                        self._silence_frames = 0
                        self._start_streak = 0
                        self._capture_from_barge_in = False
                        self._capture_onset_samples = sum(f.size for f in self._capture_frames)
                        self._clear_grace_locked()
                        cb_speech_start = {
                            "prob": round(prob, 3),
                            "rms": round(rms, 4),
                            "onset_samples": self._capture_onset_samples,
                        }
                        elapsed = (len(self._capture_frames) * VAD_WINDOW_SAMPLES) / float(VAD_SAMPLE_RATE)
                        cb_chunk = (raw_s16le, elapsed)
                else:
                    self._start_streak = 0

            elif mode == "monitoring_barge_in":
                self._preroll.append(frame_f32.copy())
                if self._clock() < self._barge_in_ready_at:
                    self._barge_in_streak = 0
                    self._barge_in_rms_window = []
                    return
                is_quiet_stage = self._barge_in_stage in ("thinking", "synthesizing")
                prob_thresh = (
                    cfg.thinking_barge_in_prob_threshold if is_quiet_stage else cfg.barge_in_prob_threshold
                )
                rms_thresh = (
                    cfg.thinking_barge_in_rms_threshold if is_quiet_stage else cfg.barge_in_rms_threshold
                )
                confirm_frames = (
                    cfg.thinking_barge_in_confirm_frames if is_quiet_stage else cfg.barge_in_confirm_frames
                )

                prob_ok = prob >= prob_thresh
                floor_rms_ok = rms >= cfg.min_speech_rms
                if prob_ok and floor_rms_ok:
                    self._barge_in_streak += 1
                    self._barge_in_rms_window.append(rms)
                    if len(self._barge_in_rms_window) > confirm_frames:
                        self._barge_in_rms_window.pop(0)
                    self._barge_in_peak_rms = max(self._barge_in_peak_rms, rms)
                    self._barge_in_peak_prob = max(self._barge_in_peak_prob, prob)
                    if self._barge_in_streak >= confirm_frames:
                        win = self._barge_in_rms_window
                        win_rms = float(math.sqrt(sum(v * v for v in win) / max(1, len(win))))
                        loud_frames = sum(1 for v in win if v >= rms_thresh)
                        min_loud = max(2, (confirm_frames + 1) // 2)
                        if win_rms >= rms_thresh and loud_frames >= min_loud:
                            # Confirmed barge-in! Preserve pre-roll + onset frames directly into new capture.
                            stage = self._barge_in_stage or "speaking"
                            self.barge_in_count += 1
                            self.barge_in_by_stage[stage] = self.barge_in_by_stage.get(stage, 0) + 1
                            self._mode = "capturing"
                            self._barge_in_stage = ""
                            self._capture_frames = list(self._preroll)
                            self._preroll.clear()
                            self._speech_frames = self._barge_in_streak
                            self._silence_frames = 0
                            self._capture_from_barge_in = True
                            self._capture_barge_in_stage = stage
                            self._clear_grace_locked()
                            onset_audio = np.concatenate(self._capture_frames) if self._capture_frames else frame_f32.copy()
                            self._capture_onset_samples = int(onset_audio.size)
                            meta = {
                                "barge_in": True,
                                "stage": stage,
                                "confirm_frames": self._barge_in_streak,
                                "window_rms": round(win_rms, 4),
                                "loud_frames": loud_frames,
                                "peak_rms": round(self._barge_in_peak_rms, 4),
                                "peak_prob": round(self._barge_in_peak_prob, 3),
                                "onset_samples": self._capture_onset_samples,
                                "onset_ms": round(self._capture_onset_samples * 1000.0 / VAD_SAMPLE_RATE, 1),
                            }
                            self._barge_in_streak = 0
                            self._barge_in_rms_window = []
                            self._barge_in_peak_rms = 0.0
                            self._barge_in_peak_prob = 0.0
                            cb_barge_in = (onset_audio, meta)
                            elapsed = (len(self._capture_frames) * VAD_WINDOW_SAMPLES) / float(VAD_SAMPLE_RATE)
                            cb_chunk = (raw_s16le, elapsed)
                        else:
                            self.barge_in_rejected_low_rms += 1
                else:
                    if prob_ok and not floor_rms_ok:
                        self.barge_in_rejected_low_rms += 1
                    if self._barge_in_streak > 0:
                        self.barge_in_rejected_short_burst += 1
                    self._barge_in_streak = 0
                    self._barge_in_rms_window = []
                    self._barge_in_peak_rms = 0.0
                    self._barge_in_peak_prob = 0.0

            elif mode == "grace_waiting":
                self._grace_tail_frames.append(frame_f32.copy())
                elapsed = ((len(self._grace_base_frames) + len(self._grace_tail_frames)) * VAD_WINDOW_SAMPLES) / float(VAD_SAMPLE_RATE)
                cb_chunk = (raw_s16le, elapsed)

                resumed_speech = (prob >= cfg.vad_threshold) and (rms >= cfg.min_speech_rms)
                if resumed_speech:
                    self._grace_speech_streak += 1
                    if self._grace_speech_streak >= cfg.start_frames:
                        # Seamless continuation merge! Keep concise inter-clause pause (~192ms = 6 frames) + new onset
                        keep_tail_n = min(len(self._grace_tail_frames), self._grace_speech_streak + 6)
                        merged_frames = [*self._grace_base_frames, *self._grace_tail_frames[-keep_tail_n:]]
                        self._mode = "capturing"
                        self._capture_frames = merged_frames
                        self._speech_frames = self._grace_base_speech_frames + self._grace_speech_streak
                        self._silence_frames = 0
                        self._capture_was_merged = True
                        self._smart_turn_checked_for_pause = False
                        self._grace_limit_frames_override = None
                        self._grace_base_frames = []
                        self._grace_tail_frames = []
                        self._grace_silence_frames = 0
                        self._grace_speech_streak = 0
                        self.continuation_merges += 1
                        cb_grace_merged = {
                            "preliminary_text": self._grace_prelim_text,
                            "reason": self._grace_reason,
                            "extensions_used": self._grace_extensions_used,
                            "merged_frames": len(merged_frames),
                        }
                else:
                    self._grace_speech_streak = 0
                    self._grace_silence_frames += 1
                    eff_grace_limit = (
                        self._grace_limit_frames_override
                        if self._grace_limit_frames_override is not None
                        else grace_limit_frames
                    )
                    hit_grace_end = self._grace_silence_frames >= eff_grace_limit
                    hit_total_max = (len(self._grace_base_frames) + len(self._grace_tail_frames)) >= max_capture_frames
                    if hit_grace_end or hit_total_max:
                        base_frames = self._grace_base_frames
                        meta = dict(self._grace_base_meta)
                        meta["preliminary_checked"] = True
                        meta["preliminary_text"] = self._grace_prelim_text
                        meta["continuation_grace_applied"] = True
                        meta["continuation_grace_expired"] = True
                        meta["continuation_reason"] = self._grace_reason
                        meta["continuation_merged"] = False
                        meta["endpoint_wait_ms"] = round(
                            float(meta.get("endpoint_wait_ms", meta.get("silence_ms", 0.0)))
                            + self._grace_silence_frames * VAD_FRAME_MS,
                            1,
                        )
                        self._clear_grace_locked()
                        audio_f32 = np.ascontiguousarray(np.concatenate(base_frames), dtype=np.float32)
                        self.utterances_emitted += 1
                        self.continuation_grace_expirations += 1
                        self._mode = "paused_busy"
                        self._preroll.clear()
                        self.vad.reset()
                        cb_utterance = (audio_f32, meta)

            elif mode == "capturing":
                self._capture_frames.append(frame_f32.copy())
                elapsed = (len(self._capture_frames) * VAD_WINDOW_SAMPLES) / float(VAD_SAMPLE_RATE)
                cb_chunk = (raw_s16le, elapsed)

                still_speech = (prob >= cfg.vad_neg_threshold) and (rms >= cfg.min_speech_rms * 0.6)
                if still_speech:
                    self._speech_frames += 1
                    self._silence_frames = 0
                    self._smart_turn_checked_for_pause = False
                else:
                    self._silence_frames += 1

                hit_silence = self._silence_frames >= silence_limit_frames
                hit_max = len(self._capture_frames) >= max_capture_frames
                smart_turn_limit_frames = max(1, int(math.ceil(cfg.smart_turn_silence_ms / VAD_FRAME_MS)))
                smart_turn_ready = (
                    cfg.smart_turn_enabled
                    and self._smart_turn_predictor is not None
                    and bool(getattr(self._smart_turn_predictor, "ready", False))
                )
                if (
                    smart_turn_ready
                    and (not hit_silence)
                    and (not hit_max)
                    and (not self._smart_turn_checked_for_pause)
                    and (self._silence_frames >= smart_turn_limit_frames)
                    and (self._silence_frames < silence_limit_frames)
                    and (self._speech_frames >= min_speech_frames)
                    and self._capture_frames
                ):
                    self._smart_turn_checked_for_pause = True
                    st_audio = np.ascontiguousarray(np.concatenate(self._capture_frames), dtype=np.float32)
                    pending_smart_turn_audio = (st_audio, float(cfg.smart_turn_threshold))

                if hit_silence or hit_max:
                    frames = self._capture_frames
                    speech_frames = self._speech_frames
                    sil_frames = self._silence_frames
                    from_barge = self._capture_from_barge_in
                    barge_stage = self._capture_barge_in_stage
                    onset_samples = self._capture_onset_samples
                    was_merged = self._capture_was_merged
                    was_st_held = self._smart_turn_held_this_turn

                    self._capture_frames = []
                    self._speech_frames = 0
                    self._silence_frames = 0
                    self._capture_from_barge_in = False
                    self._capture_barge_in_stage = ""
                    self._capture_onset_samples = 0

                    if speech_frames >= min_speech_frames and frames:
                        # Keep up to 5 frames (~160ms) of trailing silence for clean ASR end-of-word context
                        keep_tail = 5
                        trim_n = max(0, sil_frames - keep_tail)
                        kept = frames[:-trim_n] if trim_n > 0 and trim_n < len(frames) else frames
                        audio_f32 = np.ascontiguousarray(np.concatenate(kept), dtype=np.float32)
                        sil_ms_val = round(sil_frames * VAD_FRAME_MS, 1)
                        base_meta = {
                            "audio_ms": round(audio_f32.size * 1000.0 / VAD_SAMPLE_RATE, 1),
                            "speech_ms": round(speech_frames * VAD_FRAME_MS, 1),
                            "silence_ms": sil_ms_val,
                            "endpoint_wait_ms": sil_ms_val,
                            "from_barge_in": from_barge,
                            "barge_in_stage": barge_stage,
                            "onset_samples": onset_samples,
                            "cut_reason": (
                                "max_speech"
                                if hit_max
                                else ("silence_fallback_after_smart_turn" if was_st_held else "silence")
                            ),
                            "smart_turn_used": was_st_held,
                            "smart_turn_complete": False if was_st_held else None,
                            "continuation_merged": was_merged,
                            "continuation_extensions_used": self._grace_extensions_used,
                        }
                        can_check_continuation = (
                            (not hit_max)
                            and cfg.continuation_protection
                            and grace_limit_frames > 0
                            and self._incomplete_checker is not None
                            and self._grace_extensions_used < cfg.max_continuation_extensions
                        )
                        if can_check_continuation:
                            pending_incomplete_check = (audio_f32, kept, speech_frames, base_meta, 0)
                        else:
                            self._clear_grace_locked()
                            self.utterances_emitted += 1
                            self._mode = "paused_busy"
                            self._preroll.clear()
                            self.vad.reset()
                            cb_utterance = (audio_f32, base_meta)
                    else:
                        # Too short (noise spike): discard silently and resume listening
                        self._clear_grace_locked()
                        self._mode = "listening"
                        self._preroll.clear()
                        self.vad.reset()

        # Run Smart Turn v3 CPU inference strictly outside lock
        if pending_smart_turn_audio is not None and self._smart_turn_predictor is not None:
            st_audio, st_thresh = pending_smart_turn_audio
            st_result: Optional[Dict[str, Any]] = None
            try:
                st_result = self._smart_turn_predictor.predict(st_audio, threshold=st_thresh)
            except Exception:
                with self._lock:
                    self.smart_turn_fallbacks += 1
                st_result = None

            if isinstance(st_result, dict):
                with self._lock:
                    if self._mode == "capturing":
                        cfg = self.config
                        silence_limit_frames = max(1, int(math.ceil(cfg.silence_ms / VAD_FRAME_MS)))
                        grace_limit_frames = (
                            max(1, int(math.ceil(cfg.continuation_grace_ms / VAD_FRAME_MS)))
                            if cfg.continuation_grace_ms > 0
                            else 0
                        )
                        min_speech_frames = max(1, int(math.ceil(cfg.min_speech_ms / VAD_FRAME_MS)))
                        self.smart_turn_checks += 1
                        self.last_smart_turn_result = dict(st_result)
                        st_complete = bool(st_result.get("complete", False))
                        st_inf_ms = round(float(st_result.get("inference_ms") or 0.0), 1)
                        cb_smart_turn_decision = {
                            "complete": st_complete,
                            "probability": st_result.get("probability"),
                            "threshold": st_result.get("threshold", cfg.smart_turn_threshold),
                            "inference_ms": st_inf_ms,
                            "silence_ms": round(self._silence_frames * VAD_FRAME_MS, 1),
                        }
                        if st_complete and self._speech_frames >= min_speech_frames and self._capture_frames:
                            self.smart_turn_fast_cuts += 1
                            frames = self._capture_frames
                            speech_frames = self._speech_frames
                            sil_frames = self._silence_frames
                            from_barge = self._capture_from_barge_in
                            barge_stage = self._capture_barge_in_stage
                            onset_samples = self._capture_onset_samples
                            was_merged = self._capture_was_merged

                            self._capture_frames = []
                            self._speech_frames = 0
                            self._silence_frames = 0
                            self._capture_from_barge_in = False
                            self._capture_barge_in_stage = ""
                            self._capture_onset_samples = 0

                            keep_tail = 5
                            trim_n = max(0, sil_frames - keep_tail)
                            kept = frames[:-trim_n] if trim_n > 0 and trim_n < len(frames) else frames
                            audio_f32 = np.ascontiguousarray(np.concatenate(kept), dtype=np.float32)
                            sil_ms_val = round(sil_frames * VAD_FRAME_MS, 1)
                            base_meta = {
                                "audio_ms": round(audio_f32.size * 1000.0 / VAD_SAMPLE_RATE, 1),
                                "speech_ms": round(speech_frames * VAD_FRAME_MS, 1),
                                "silence_ms": sil_ms_val,
                                "endpoint_wait_ms": round(sil_ms_val + st_inf_ms, 1),
                                "from_barge_in": from_barge,
                                "barge_in_stage": barge_stage,
                                "onset_samples": onset_samples,
                                "cut_reason": "smart_turn_complete",
                                "smart_turn_used": True,
                                "smart_turn_complete": True,
                                "smart_turn_probability": st_result.get("probability"),
                                "smart_turn_ms": st_inf_ms,
                                "continuation_merged": was_merged,
                                "continuation_extensions_used": self._grace_extensions_used,
                            }
                            can_check_continuation = (
                                cfg.continuation_protection
                                and grace_limit_frames > 0
                                and self._incomplete_checker is not None
                                and self._grace_extensions_used < cfg.max_continuation_extensions
                            )
                            if can_check_continuation:
                                extra_grace = max(0, silence_limit_frames - sil_frames)
                                pending_incomplete_check = (audio_f32, kept, speech_frames, base_meta, extra_grace)
                            else:
                                self._clear_grace_locked()
                                self.utterances_emitted += 1
                                self._mode = "paused_busy"
                                self._preroll.clear()
                                self.vad.reset()
                                cb_utterance = (audio_f32, base_meta)
                        elif not st_complete:
                            self.smart_turn_hold_waits += 1
                            self._smart_turn_held_this_turn = True

        # Run semantic completeness check outside lock so ASR never blocks other threads
        if pending_incomplete_check is not None and self._incomplete_checker is not None:
            audio_f32, kept_frames, speech_frames, base_meta, extra_grace_frames = pending_incomplete_check
            is_incomplete = False
            inc_reason = ""
            prelim_text = ""
            prelim_t0 = time.perf_counter()
            try:
                is_incomplete, inc_reason, prelim_text = self._incomplete_checker(audio_f32)
            except Exception:
                is_incomplete, inc_reason, prelim_text = False, "", ""
            prelim_asr_ms = round((time.perf_counter() - prelim_t0) * 1000.0, 1)

            with self._lock:
                # Only act if detector hasn't been externally stopped/re-moded while checker ran
                if self._mode == "capturing":
                    base_meta["preliminary_asr_ms"] = prelim_asr_ms
                    if is_incomplete:
                        grace_limit_frames = (
                            max(1, int(math.ceil(self.config.continuation_grace_ms / VAD_FRAME_MS)))
                            if self.config.continuation_grace_ms > 0
                            else 0
                        )
                        self._mode = "grace_waiting"
                        self._grace_base_frames = kept_frames
                        self._grace_tail_frames = []
                        self._grace_base_speech_frames = speech_frames
                        self._grace_base_meta = base_meta
                        self._grace_prelim_text = prelim_text
                        self._grace_reason = inc_reason
                        self._grace_silence_frames = 0
                        self._grace_speech_streak = 0
                        self._grace_limit_frames_override = (
                            grace_limit_frames + extra_grace_frames if extra_grace_frames > 0 else None
                        )
                        self._grace_extensions_used += 1
                        self.continuation_grace_triggers += 1
                        cb_grace_started = {
                            "preliminary_text": prelim_text,
                            "reason": inc_reason,
                            "grace_ms": int(self.config.continuation_grace_ms),
                            "extensions_used": self._grace_extensions_used,
                        }
                    else:
                        base_meta["preliminary_checked"] = True
                        base_meta["preliminary_text"] = prelim_text
                        self._clear_grace_locked()
                        self.utterances_emitted += 1
                        self._mode = "paused_busy"
                        self._preroll.clear()
                        self.vad.reset()
                        cb_utterance = (audio_f32, base_meta)

        # Dispatch callbacks strictly outside lock to prevent deadlocks
        if cb_speech_start is not None and self._on_speech_start is not None:
            self._on_speech_start(cb_speech_start)
        if cb_barge_in is not None and self._on_barge_in is not None:
            self._on_barge_in(cb_barge_in[0], cb_barge_in[1])
        if cb_chunk is not None and self._on_capture_chunk is not None:
            self._on_capture_chunk(cb_chunk[0], cb_chunk[1])
        if cb_smart_turn_decision is not None and self._on_smart_turn_decision is not None:
            self._on_smart_turn_decision(cb_smart_turn_decision)
        if cb_grace_started is not None and self._on_continuation_grace is not None:
            self._on_continuation_grace(cb_grace_started)
        if cb_grace_merged is not None and self._on_continuation_merged is not None:
            self._on_continuation_merged(cb_grace_merged)
        if cb_utterance is not None and self._on_utterance is not None:
            self._on_utterance(cb_utterance[0], cb_utterance[1])

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "mode": self._mode,
                "barge_in_stage": self._barge_in_stage,
                "vad_model_ready": self.vad.ready,
                "vad_model_path": str(self.vad.model_path),
                "barge_in_count": self.barge_in_count,
                "barge_in_by_stage": dict(self.barge_in_by_stage),
                "barge_in_rejected_low_rms": self.barge_in_rejected_low_rms,
                "barge_in_rejected_short_burst": self.barge_in_rejected_short_burst,
                "utterances_emitted": self.utterances_emitted,
                "continuation_grace_triggers": self.continuation_grace_triggers,
                "continuation_merges": self.continuation_merges,
                "continuation_grace_expirations": self.continuation_grace_expirations,
                "smart_turn_checks": self.smart_turn_checks,
                "smart_turn_fast_cuts": self.smart_turn_fast_cuts,
                "smart_turn_hold_waits": self.smart_turn_hold_waits,
                "smart_turn_fallbacks": self.smart_turn_fallbacks,
                "last_smart_turn_result": dict(self.last_smart_turn_result) if self.last_smart_turn_result else None,
                **self.config.to_dict(),
            }
