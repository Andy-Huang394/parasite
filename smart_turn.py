"""Pipecat Smart Turn v3 local CPU semantic endpoint predictor (zero VRAM).

Implements the exact official Whisper-style 80-mel / 800-frame log-mel feature
extraction (16 kHz mono, last-8s window left-padded with zeros, periodic Hann
window, Slaney mel filterbank, zero-mean unit-variance normalization) and runs
`smart-turn-v3.2-cpu.onnx` via ONNX Runtime strictly on CPUExecutionProvider.
"""

from __future__ import annotations

from collections import deque
import os
from pathlib import Path
import threading
import time
from typing import Any, Deque, Dict, Optional

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

def _discover_default_smart_turn_dir() -> Path:
    project_root = Path(__file__).resolve().parent
    roots = [project_root / "models" / "smart-turn-v3"]
    local_app_data = (os.environ.get("LOCALAPPDATA") or "").strip()
    if local_app_data:
        roots.append(Path(local_app_data) / "Orca Voice Companion" / "models" / "smart-turn-v3")
    roots.append(Path.home() / ".cache" / "orca-voice-companion" / "models" / "smart-turn-v3")
    roots.append(project_root.parent / "asr-bench" / "models" / "smart-turn-v3")
    for cand_dir in roots:
        if any((cand_dir / n).is_file() for n in ("smart-turn-v3.2-cpu.onnx", "smart-turn-v3.1-cpu.onnx", "smart-turn-v3.0.onnx")):
            return cand_dir
    return project_root / "models" / "smart-turn-v3"


DEFAULT_SMART_TURN_MODEL_DIR = _discover_default_smart_turn_dir()
DEFAULT_SMART_TURN_MODEL = DEFAULT_SMART_TURN_MODEL_DIR / "smart-turn-v3.2-cpu.onnx"

SMART_TURN_SAMPLE_RATE = 16000
SMART_TURN_WINDOW_SECONDS = 8
SMART_TURN_MAX_SAMPLES = SMART_TURN_SAMPLE_RATE * SMART_TURN_WINDOW_SECONDS  # 128000
DEFAULT_SMART_TURN_THRESHOLD = 0.50

_N_FFT = 400
_HOP_LENGTH = 160
_N_MELS = 80
_MEL_FLOOR = 1e-10
_NORM_VARIANCE_EPS = 1e-7


def _hertz_to_mel_slaney(freq: np.ndarray) -> np.ndarray:
    min_log_hertz = 1000.0
    min_log_mel = 15.0
    logstep = 27.0 / np.log(6.4)
    arr = np.atleast_1d(np.asarray(freq, dtype=np.float64))
    mels = 3.0 * arr / 200.0
    log_region = arr >= min_log_hertz
    mels[log_region] = min_log_mel + np.log(arr[log_region] / min_log_hertz) * logstep
    return mels


def _mel_to_hertz_slaney(mels: np.ndarray) -> np.ndarray:
    min_log_hertz = 1000.0
    min_log_mel = 15.0
    logstep = np.log(6.4) / 27.0
    arr = np.atleast_1d(np.asarray(mels, dtype=np.float64))
    freq = 200.0 * arr / 3.0
    log_region = arr >= min_log_mel
    freq[log_region] = min_log_hertz * np.exp(logstep * (arr[log_region] - min_log_mel))
    return freq


def _build_mel_filterbank(
    num_frequency_bins: int = _N_FFT // 2 + 1,
    num_mel_filters: int = _N_MELS,
    min_frequency: float = 0.0,
    max_frequency: float = SMART_TURN_SAMPLE_RATE / 2.0,
    sampling_rate: int = SMART_TURN_SAMPLE_RATE,
) -> np.ndarray:
    mel_min = float(_hertz_to_mel_slaney(np.array([min_frequency], dtype=np.float64))[0])
    mel_max = float(_hertz_to_mel_slaney(np.array([max_frequency], dtype=np.float64))[0])
    mel_freqs = np.linspace(mel_min, mel_max, num_mel_filters + 2)
    filter_freqs = _mel_to_hertz_slaney(mel_freqs)
    fft_freqs = np.linspace(0, sampling_rate // 2, num_frequency_bins)

    filter_diff = np.diff(filter_freqs)
    slopes = np.expand_dims(filter_freqs, 0) - np.expand_dims(fft_freqs, 1)
    down_slopes = -slopes[:, :-2] / filter_diff[:-1]
    up_slopes = slopes[:, 2:] / filter_diff[1:]
    mel_filters = np.maximum(np.zeros(1), np.minimum(down_slopes, up_slopes))

    enorm = 2.0 / (filter_freqs[2 : num_mel_filters + 2] - filter_freqs[:num_mel_filters])
    mel_filters *= np.expand_dims(enorm, 0)
    return mel_filters


_HANN_WINDOW = np.hanning(_N_FFT + 1)[:-1].astype(np.float64)
_MEL_FILTERS = _build_mel_filterbank()


def truncate_audio_to_last_n_seconds(
    audio_array: np.ndarray,
    n_seconds: int = SMART_TURN_WINDOW_SECONDS,
    sample_rate: int = SMART_TURN_SAMPLE_RATE,
) -> np.ndarray:
    """Truncate 16 kHz audio to last N seconds or left-pad with zeros to N seconds."""
    arr = np.asarray(audio_array, dtype=np.float32).reshape(-1)
    max_samples = int(n_seconds * sample_rate)
    if arr.size > max_samples:
        return np.ascontiguousarray(arr[-max_samples:], dtype=np.float32)
    if arr.size < max_samples:
        pad = max_samples - arr.size
        return np.ascontiguousarray(np.pad(arr, (pad, 0), mode="constant", constant_values=0.0), dtype=np.float32)
    return np.ascontiguousarray(arr, dtype=np.float32)


def compute_whisper_log_mel_features(
    audio_array: np.ndarray,
    *,
    do_normalize: bool = True,
) -> np.ndarray:
    """Compute official Whisper-style (80, 800) float32 log-mel features for Smart Turn v3.

    Mirrors Pipecat's `_whisper_features.compute_whisper_log_mel_features` /
    `transformers.WhisperFeatureExtractor(chunk_length=8)` without requiring `transformers`.
    """
    x = truncate_audio_to_last_n_seconds(audio_array, n_seconds=SMART_TURN_WINDOW_SECONDS)
    if do_normalize:
        x = (x - x.mean()) / np.sqrt(x.var() + _NORM_VARIANCE_EPS)

    pad = _N_FFT // 2
    padded = np.pad(x.astype(np.float64), (pad, pad), mode="reflect")
    windows = sliding_window_view(padded, _N_FFT)[::_HOP_LENGTH]
    spec = np.fft.rfft(windows * _HANN_WINDOW, axis=-1)
    magnitudes = (np.abs(spec) ** 2).T  # (201, 801)

    mel_spec = np.maximum(_MEL_FLOOR, _MEL_FILTERS.T @ magnitudes)
    log_spec = np.log10(mel_spec)
    log_spec = log_spec[:, :-1]  # (80, 800)
    log_spec = np.maximum(log_spec, log_spec.max() - 8.0)
    log_spec = (log_spec + 4.0) / 4.0
    return np.ascontiguousarray(log_spec, dtype=np.float32)


def resolve_smart_turn_model_path(model_path: Optional[Path] = None) -> Path:
    if model_path is not None:
        return Path(model_path)
    for env_key in ("ORCA_SMART_TURN_MODEL", "PARASITE_SMART_TURN_MODEL", "SMART_TURN_MODEL_PATH"):
        raw = os.environ.get(env_key, "").strip()
        if raw:
            return Path(raw)
    env_dir = os.environ.get("ORCA_SMART_TURN_MODEL_DIR", "").strip()
    search_dirs = [Path(env_dir)] if env_dir else []
    search_dirs.append(DEFAULT_SMART_TURN_MODEL_DIR)
    for base_dir in search_dirs:
        for name in ("smart-turn-v3.2-cpu.onnx", "smart-turn-v3.1-cpu.onnx", "smart-turn-v3.0.onnx"):
            cand = base_dir / name
            if cand.is_file():
                return cand
    return DEFAULT_SMART_TURN_MODEL


def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    raw = os.environ.get(name, "").strip()
    if raw:
        try:
            return max(lo, min(hi, int(raw)))
        except ValueError:
            pass
    return default


def _env_float(name: str, default: float, lo: float, hi: float) -> float:
    raw = os.environ.get(name, "").strip()
    if raw:
        try:
            return max(lo, min(hi, float(raw)))
        except ValueError:
            pass
    return default


class SmartTurnV3Predictor:
    """Thread-safe CPU-only ONNX Runtime wrapper for Pipecat Smart Turn v3."""

    def __init__(
        self,
        model_path: Optional[Path] = None,
        *,
        threshold: Optional[float] = None,
        num_threads: Optional[int] = None,
    ) -> None:
        self.model_path: Path = resolve_smart_turn_model_path(model_path)
        self.threshold: float = (
            max(0.1, min(0.95, float(threshold)))
            if threshold is not None
            else _env_float("PARASITE_SMART_TURN_THRESHOLD", DEFAULT_SMART_TURN_THRESHOLD, 0.1, 0.95)
        )
        self.num_threads: int = (
            max(1, min(8, int(num_threads)))
            if num_threads is not None
            else _env_int("PARASITE_SMART_TURN_THREADS", 4, 1, 8)
        )
        self.provider: str = "cpu"
        self._lock = threading.Lock()
        self._session = None
        self._input_name: str = "input_features"
        self._error: Optional[str] = None
        self._warmup_ms: Optional[float] = None

        self._inference_count: int = 0
        self._complete_count: int = 0
        self._incomplete_count: int = 0
        self._recent_ms: Deque[float] = deque(maxlen=20)
        self._last_inference_ms: Optional[float] = None
        self._last_feature_ms: Optional[float] = None
        self._last_onnx_ms: Optional[float] = None
        self._last_probability: Optional[float] = None
        self._last_complete: Optional[bool] = None

    @property
    def ready(self) -> bool:
        return self._session is not None

    @property
    def error(self) -> Optional[str]:
        return self._error

    def warm(self) -> bool:
        """Load the int8 ONNX model on CPU and run one silent dummy inference."""
        with self._lock:
            if self._session is not None:
                return True
            if not self.model_path.is_file():
                self._error = f"找不到本地 Smart Turn v3 模型：{self.model_path}"
                return False
            t0 = time.perf_counter()
            try:
                import onnxruntime as ort

                opts = ort.SessionOptions()
                opts.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
                opts.inter_op_num_threads = 1
                opts.intra_op_num_threads = self.num_threads
                opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
                session = ort.InferenceSession(
                    str(self.model_path),
                    sess_options=opts,
                    providers=["CPUExecutionProvider"],
                )
                inputs = session.get_inputs()
                self._input_name = inputs[0].name if inputs else "input_features"
                dummy_mel = compute_whisper_log_mel_features(
                    np.zeros(SMART_TURN_SAMPLE_RATE, dtype=np.float32),
                    do_normalize=True,
                )
                _ = session.run(None, {self._input_name: np.expand_dims(dummy_mel, axis=0)})
                self._session = session
                self._error = None
                self._warmup_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                return True
            except Exception as exc:
                self._session = None
                self._error = f"Smart Turn v3 加载失败：{exc}"
                return False

    def predict(
        self,
        audio_f32: np.ndarray,
        *,
        threshold: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Predict whether the speaker has completed their turn.

        Args:
            audio_f32: 1-D 16 kHz float32 waveform (normalized in [-1, 1]).
            threshold: Optional override for completion probability threshold.
        """
        thresh = self.threshold if threshold is None else max(0.05, min(0.95, float(threshold)))
        if self._session is None:
            if not self.warm():
                raise RuntimeError(self._error or "Smart Turn v3 不可用")

        t0 = time.perf_counter()
        log_mel = compute_whisper_log_mel_features(audio_f32, do_normalize=True)
        input_features = np.expand_dims(log_mel, axis=0)  # (1, 80, 800)
        t1 = time.perf_counter()

        with self._lock:
            if self._session is None:
                raise RuntimeError(self._error or "Smart Turn v3 会话未初始化")
            outputs = self._session.run(None, {self._input_name: input_features})
            t2 = time.perf_counter()
            prob = float(np.asarray(outputs[0]).reshape(-1)[0])
            complete = bool(prob >= thresh)
            feat_ms = round((t1 - t0) * 1000.0, 1)
            onnx_ms = round((t2 - t1) * 1000.0, 1)
            total_ms = round((t2 - t0) * 1000.0, 1)

            self._inference_count += 1
            if complete:
                self._complete_count += 1
            else:
                self._incomplete_count += 1
            self._recent_ms.append(total_ms)
            self._last_inference_ms = total_ms
            self._last_feature_ms = feat_ms
            self._last_onnx_ms = onnx_ms
            self._last_probability = round(prob, 4)
            self._last_complete = complete

        return {
            "complete": complete,
            "prediction": 1 if complete else 0,
            "probability": round(prob, 4),
            "threshold": round(thresh, 3),
            "inference_ms": total_ms,
            "feature_ms": feat_ms,
            "onnx_ms": onnx_ms,
            "used_fallback": False,
        }

    def snapshot(self, *, enabled: Optional[bool] = None) -> Dict[str, Any]:
        with self._lock:
            avg_ms = (
                round(sum(self._recent_ms) / len(self._recent_ms), 1)
                if self._recent_ms
                else None
            )
            return {
                "enabled": True if enabled is None else bool(enabled),
                "ready": self._session is not None,
                "available": self._session is not None,
                "model_path": str(self.model_path),
                "model_name": self.model_path.name,
                "model_exists": self.model_path.is_file(),
                "provider": self.provider,
                "num_threads": self.num_threads,
                "threshold": round(self.threshold, 3),
                "warmup_ms": self._warmup_ms,
                "inference_count": self._inference_count,
                "complete_count": self._complete_count,
                "incomplete_count": self._incomplete_count,
                "last_inference_ms": self._last_inference_ms,
                "last_feature_ms": self._last_feature_ms,
                "last_onnx_ms": self._last_onnx_ms,
                "avg_inference_ms": avg_ms,
                "last_probability": self._last_probability,
                "last_complete": self._last_complete,
                "error": self._error,
            }
