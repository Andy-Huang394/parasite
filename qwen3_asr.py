"""Local offline Qwen3-ASR-0.6B adapter powered by sherpa-onnx (CPU only, zero VRAM).

Designed for push-to-talk (hold F8 to speak, release to send):
- Release itself is the end-of-speech trigger, so NO real-time 0.5s VAD silence tail wait is used.
- Preserves strict empty / silence / pure-noise (e.g. 220 Hz sine or ultra-low energy) rejection
  by returning "" so upstream routing blocks accidental sends.
- Never imports or loads faster-whisper.
"""

from __future__ import annotations

import os
from pathlib import Path
import threading
import time
from typing import List, Optional, Tuple, Union
import wave

import numpy as np

def _model_search_roots() -> List[Path]:
    project_root = Path(__file__).resolve().parent
    roots: List[Path] = [project_root / "models"]
    local_app_data = (os.environ.get("LOCALAPPDATA") or "").strip()
    if local_app_data:
        roots.append(Path(local_app_data) / "Orca Voice Companion" / "models")
    roots.append(Path.home() / ".cache" / "orca-voice-companion" / "models")
    # Zero-config sibling workspace discovery (e.g. ../asr-bench/models)
    roots.append(project_root.parent / "asr-bench" / "models")
    return roots


def _has_qwen3_tokenizer(cand: Path) -> bool:
    return cand.is_dir() and (
        (cand / "tokenizer" / "vocab.json").is_file() or (cand / "vocab.json").is_file()
    )


def _discover_default_qwen3_asr_dir() -> Path:
    for root in _model_search_roots():
        if not root.is_dir():
            continue
        for pattern in ("sherpa-onnx-qwen3-asr-0.6B*", "qwen3-asr-0.6B*", "*qwen3-asr*"):
            for cand in sorted(root.glob(pattern), reverse=True):
                if _has_qwen3_tokenizer(cand):
                    return cand
    return Path(__file__).resolve().parent / "models" / "sherpa-onnx-qwen3-asr-0.6B-q8"


def _discover_default_silero_vad_model() -> Path:
    for root in _model_search_roots():
        cand = root / "silero_vad.onnx"
        if cand.is_file():
            return cand
    return Path(__file__).resolve().parent / "models" / "silero_vad.onnx"


DEFAULT_QWEN3_ASR_MODEL_DIR = _discover_default_qwen3_asr_dir()
DEFAULT_SILERO_VAD_MODEL = _discover_default_silero_vad_model()
TARGET_SAMPLE_RATE = 16000
DEFAULT_WARMUP_AUDIO_S = 0.45


def _env_int(names: Tuple[str, ...], default: int, minimum: int = 1) -> int:
    for name in names:
        raw = os.environ.get(name, "").strip()
        if raw:
            try:
                return max(minimum, int(raw))
            except ValueError:
                pass
    return default


def _env_path(names: Tuple[str, ...], default: Path) -> Optional[Path]:
    for name in names:
        raw = os.environ.get(name, "").strip()
        if raw:
            if raw.lower() in ("0", "none", "off", "false", "disabled"):
                return None
            return Path(raw)
    return default


def _pick_first_existing(base_dir: Path, candidates: List[str], label: str) -> Path:
    for name in candidates:
        p = base_dir / name
        if p.is_file():
            return p
    raise FileNotFoundError(
        f"找不到 Qwen3-ASR 模型文件 {label}（目录：{base_dir}，已尝试：{', '.join(candidates)}）"
    )


def resolve_qwen3_model_files(model_dir: Path) -> Tuple[Path, Path, Path, Path]:
    if not model_dir.is_dir():
        raise FileNotFoundError(f"找不到本地 Qwen3-ASR 模型目录：{model_dir}")

    conv_frontend = _pick_first_existing(
        model_dir,
        ["conv_frontend.onnx", "conv_frontend.int8.onnx"],
        "conv_frontend",
    )
    encoder = _pick_first_existing(
        model_dir,
        ["encoder.int8.onnx", "encoder.onnx"],
        "encoder",
    )
    decoder = _pick_first_existing(
        model_dir,
        ["decoder.int8.onnx", "decoder.onnx"],
        "decoder",
    )

    tokenizer_sub = model_dir / "tokenizer"
    if tokenizer_sub.is_dir() and (tokenizer_sub / "vocab.json").is_file():
        tokenizer = tokenizer_sub
    elif (model_dir / "vocab.json").is_file():
        tokenizer = model_dir
    else:
        raise FileNotFoundError(
            f"找不到包含 vocab.json 的 tokenizer 目录（模型目录：{model_dir}）"
        )

    return conv_frontend, encoder, decoder, tokenizer


def load_wav_16k_mono(wav_path: Union[str, Path]) -> np.ndarray:
    """Load a mono/stereo PCM WAV file as contiguous 16 kHz float32 in [-1, 1]."""
    path = Path(wav_path)
    if not path.is_file():
        raise FileNotFoundError(f"WAV 文件不存在：{path}")

    with wave.open(str(path), "rb") as wf:
        channels = wf.getnchannels()
        sample_width = wf.getsampwidth()
        sample_rate = wf.getframerate()
        num_frames = wf.getnframes()
        raw = wf.readframes(num_frames)

    if sample_width == 2:
        data = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    elif sample_width == 4:
        data = np.frombuffer(raw, dtype="<i4").astype(np.float32) / 2147483648.0
    elif sample_width == 1:
        data = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
    else:
        raise ValueError(f"不支持的 WAV 采样位宽：{sample_width} bytes")

    if channels > 1:
        data = data.reshape(-1, channels).mean(axis=1)

    if sample_rate != TARGET_SAMPLE_RATE:
        if data.size == 0:
            return np.empty(0, dtype=np.float32)
        new_len = max(1, int(round(data.size * TARGET_SAMPLE_RATE / float(sample_rate))))
        x_old = np.linspace(0.0, 1.0, num=data.size, endpoint=False, dtype=np.float64)
        x_new = np.linspace(0.0, 1.0, num=new_len, endpoint=False, dtype=np.float64)
        data = np.interp(x_new, x_old, data.astype(np.float64)).astype(np.float32)

    return np.ascontiguousarray(data, dtype=np.float32)


def _is_pure_or_harmonic_tone(centered: np.ndarray, sample_rate: int = TARGET_SAMPLE_RATE) -> bool:
    """Detect steady pure sine or 2-harmonic synthetic tones (e.g. 220 Hz test signals)."""
    if centered.size < 1024:
        return False
    # Analyze up to 2 seconds from the middle for speed and stability
    max_n = min(centered.size, sample_rate * 2)
    start = (centered.size - max_n) // 2
    seg = centered[start : start + max_n]
    window = np.hanning(seg.size).astype(np.float32)
    spec = np.abs(np.fft.rfft(seg * window))
    power = spec * spec
    total_power = float(np.sum(power))
    if total_power <= 1e-12:
        return True

    # Mask top 2 narrow frequency peaks (+/- 4 bins around each peak)
    rem = power.copy()
    captured = 0.0
    for _ in range(2):
        idx = int(np.argmax(rem))
        lo = max(0, idx - 4)
        hi = min(rem.size, idx + 5)
        captured += float(np.sum(rem[lo:hi]))
        rem[lo:hi] = 0.0
    return (captured / total_power) >= 0.90


class Qwen3OfflineASR:
    """Thread-safe sherpa-onnx Qwen3-ASR-0.6B offline recognizer (CPU only, zero VRAM)."""

    def __init__(
        self,
        model_dir: Optional[Union[str, Path]] = None,
        num_threads: Optional[int] = None,
        vad_model_path: Optional[Union[str, Path]] = None,
        hotwords: Optional[str] = None,
        max_total_len: Optional[int] = None,
        max_new_tokens: Optional[int] = None,
    ) -> None:
        self._lock = threading.Lock()
        self._vad_lock = threading.Lock()
        self._recognizer = None
        self._vad = None
        self._vad_attempted = False

        if model_dir is not None:
            self.model_dir = Path(model_dir)
        else:
            env_dir = _env_path(
                ("ORCA_ASR_MODEL_DIR", "QWEN3_ASR_MODEL_DIR", "PARASITE_ASR_MODEL_DIR"),
                DEFAULT_QWEN3_ASR_MODEL_DIR,
            )
            self.model_dir = env_dir if env_dir is not None else DEFAULT_QWEN3_ASR_MODEL_DIR

        self.num_threads = (
            max(1, int(num_threads))
            if num_threads is not None
            else _env_int(("ORCA_ASR_NUM_THREADS", "QWEN3_ASR_NUM_THREADS"), 4, minimum=1)
        )
        if vad_model_path is not None:
            self.vad_model_path: Optional[Path] = Path(vad_model_path)
        else:
            self.vad_model_path = _env_path(
                ("ORCA_ASR_VAD_MODEL", "ORCA_SILERO_VAD_MODEL", "QWEN3_ASR_VAD_MODEL"),
                DEFAULT_SILERO_VAD_MODEL,
            )

        self.hotwords = (
            hotwords if hotwords is not None else os.environ.get("ORCA_ASR_HOTWORDS", "").strip()
        )
        self.max_total_len = (
            int(max_total_len)
            if max_total_len is not None
            else _env_int(("ORCA_ASR_MAX_TOTAL_LEN",), 512, minimum=64)
        )
        self.max_new_tokens = (
            int(max_new_tokens)
            if max_new_tokens is not None
            else _env_int(("ORCA_ASR_MAX_NEW_TOKENS",), 128, minimum=16)
        )

        self.provider = "cpu"
        self.backend = "sherpa-onnx-qwen3-asr"
        self.model_id = f"sherpa-onnx/{self.model_dir.name}"
        self.native_hotwords_supported: bool = True
        self.warmed_up: bool = False
        self.warmup_ms: Optional[float] = None
        self.warmup_audio_s: float = DEFAULT_WARMUP_AUDIO_S

    def set_hotwords(self, hotwords: str) -> None:
        """Update native sherpa-onnx Qwen3-ASR comma-separated hotwords string."""
        cleaned = (hotwords or "").strip()
        with self._lock:
            self.hotwords = cleaned

    def _ensure_vad(self):
        with self._vad_lock:
            if self._vad_attempted:
                return self._vad
            self._vad_attempted = True
            if self.vad_model_path is None or not self.vad_model_path.is_file():
                return None
            try:
                import sherpa_onnx

                cfg = sherpa_onnx.VadModelConfig()
                cfg.silero_vad.model = str(self.vad_model_path)
                cfg.silero_vad.threshold = 0.35
                cfg.silero_vad.min_silence_duration = 0.10
                cfg.silero_vad.min_speech_duration = 0.08
                cfg.silero_vad.max_speech_duration = 30.0
                cfg.silero_vad.window_size = 512
                cfg.sample_rate = TARGET_SAMPLE_RATE
                cfg.num_threads = 1
                cfg.provider = "cpu"
                self._vad = sherpa_onnx.VoiceActivityDetector(cfg, buffer_size_in_seconds=60)
            except Exception:
                self._vad = None
            return self._vad

    def load_model(self) -> None:
        with self._lock:
            if self._recognizer is None:
                import sherpa_onnx

                conv_frontend, encoder, decoder, tokenizer = resolve_qwen3_model_files(self.model_dir)
                self._recognizer = sherpa_onnx.OfflineRecognizer.from_qwen3_asr(
                    conv_frontend=str(conv_frontend),
                    encoder=str(encoder),
                    decoder=str(decoder),
                    tokenizer=str(tokenizer),
                    num_threads=self.num_threads,
                    sample_rate=TARGET_SAMPLE_RATE,
                    feature_dim=128,
                    decoding_method="greedy_search",
                    provider=self.provider,
                    max_total_len=self.max_total_len,
                    max_new_tokens=self.max_new_tokens,
                    hotwords=self.hotwords,
                )
        self._ensure_vad()

    def warmup_inference(self, duration_s: Optional[float] = None) -> float:
        """Silently run one ~0.45s dummy-audio decode pass to warm ONNX Runtime kernels & CPU caches."""
        self.load_model()
        dur = DEFAULT_WARMUP_AUDIO_S if duration_s is None else max(0.2, min(1.0, float(duration_s)))
        dummy_samples = np.zeros(int(round(TARGET_SAMPLE_RATE * dur)), dtype=np.float32)
        t0 = time.perf_counter()
        with self._lock:
            if self.warmed_up and self.warmup_ms is not None:
                return self.warmup_ms
            stream = self._recognizer.create_stream()
            stream.accept_waveform(TARGET_SAMPLE_RATE, dummy_samples)
            self._recognizer.decode_stream(stream)
            _ = stream.result.text  # Discard silently; never emits to UI or chat
        vad = self._ensure_vad()
        if vad is not None:
            with self._vad_lock:
                try:
                    vad.reset()
                    vad.accept_waveform(dummy_samples[:512])
                    vad.reset()
                except Exception:
                    pass
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        self.warmed_up = True
        self.warmup_ms = elapsed_ms
        self.warmup_audio_s = dur
        return elapsed_ms

    def warm(self, *, run_dummy_inference: bool = True) -> None:
        self.load_model()
        if run_dummy_inference and not self.warmed_up:
            self.warmup_inference()

    def _to_samples(self, audio_input: Union[str, Path, bytes, bytearray, np.ndarray]) -> np.ndarray:
        if isinstance(audio_input, (str, Path)):
            return load_wav_16k_mono(audio_input)
        if isinstance(audio_input, (bytes, bytearray, memoryview)):
            raw = bytes(audio_input)
            even = len(raw) & ~1
            if even == 0:
                return np.empty(0, dtype=np.float32)
            return np.ascontiguousarray(
                np.frombuffer(raw[:even], dtype="<i2").astype(np.float32) / 32768.0,
                dtype=np.float32,
            )
        arr = np.asarray(audio_input)
        if arr.ndim > 1:
            arr = arr.mean(axis=1)
        if arr.dtype == np.int16:
            arr = arr.astype(np.float32) / 32768.0
        else:
            arr = arr.astype(np.float32, copy=False)
        return np.ascontiguousarray(arr, dtype=np.float32)

    def _has_speech_signal(self, samples: np.ndarray) -> bool:
        """Fast offline gate: rejects empty, ultra-low energy, pure/harmonic tone, and non-speech noise."""
        if samples.size < int(TARGET_SAMPLE_RATE * 0.15):
            return False

        centered = samples - float(np.mean(samples))
        rms = float(np.sqrt(np.mean(centered * centered)))
        peak = float(np.max(np.abs(centered)))
        if rms < 0.0025 and peak < 0.015:
            return False

        if _is_pure_or_harmonic_tone(centered, TARGET_SAMPLE_RATE):
            return False

        vad = self._ensure_vad()
        if vad is not None:
            with self._vad_lock:
                vad.reset()
                # Short zero pad + immediate flush: offline speech-presence scan only (zero real-time wait).
                pad = np.zeros(512 * 4, dtype=np.float32)
                padded = np.concatenate([samples, pad])
                detected = False
                has_segment = False
                limit = padded.size - 512 + 1
                for pos in range(0, limit, 512):
                    vad.accept_waveform(padded[pos : pos + 512])
                    if vad.is_speech_detected():
                        detected = True
                    while not vad.empty():
                        has_segment = True
                        vad.pop()
                vad.flush()
                while not vad.empty():
                    has_segment = True
                    vad.pop()
                if not (detected or has_segment):
                    return False

        return True

    def transcribe(self, audio_input: Union[str, Path, bytes, bytearray, np.ndarray]) -> str:
        samples = self._to_samples(audio_input)
        if not self._has_speech_signal(samples):
            return ""
        self.load_model()
        with self._lock:
            stream = self._recognizer.create_stream()
            if self.hotwords:
                try:
                    stream.set_option("hotwords", self.hotwords)
                except Exception:
                    pass
            stream.accept_waveform(TARGET_SAMPLE_RATE, samples)
            self._recognizer.decode_stream(stream)
            return (stream.result.text or "").strip()
