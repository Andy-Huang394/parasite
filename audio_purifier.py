"""Pure-CPU zero-VRAM three-layer local audio purification pipeline for parasite v41.

Sits directly between the microphone and local ASR / Gemini Live uplink:
  Layer 1 — Speaker-Echo Cancellation (AEC, default ON):
    - Captures live system playback via Windows WASAPI Loopback (pure ctypes COM,
      zero third-party audio dependencies, graceful degradation when unavailable)
      into a 16 kHz mono ring buffer.
    - Partitioned Block Frequency-Domain Adaptive Filter (PBFDAF / NLMS) +
      Double-Talk Detection (DTD) + correlation-based residual echo suppression
      to cancel loud music/video speaker bleed while preserving near-end owner speech.
  Layer 2 — Real-Time Environmental Noise Suppression (NS, default ON):
    - Smooth 80 Hz 4th-order Butterworth high-pass filter (removes AC hum / desk knocks)
      + adaptive noise-floor tracking + decision-directed Wiener spectral filter
      (< 2 ms per 32 ms frame on CPU, zero VRAM).
  Layer 3 — Local Owner Voiceprint Gate (Speaker Verification):
    - Reuses sherpa-onnx `SpeakerEmbeddingExtractor` on CPU with a lightweight Chinese
      3D-Speaker / WeSpeaker ONNX model (auto-discovered from ./models/speaker-id,
      %LOCALAPPDATA%/Orca Voice Companion/models/speaker-id, ../asr-bench/models/speaker-id,
      or env PARASITE_SPEAKER_MODEL_PATH).
    - Three sensitivity levels: strict (0.72), balanced (0.60, default), relaxed (0.48).
    - Owner voiceprint vector is stored strictly locally in
      `%LOCALAPPDATA%\\Orca Voice Companion\\owner-voiceprint.json` and NEVER uploaded.
    - Auto-enables after enrollment; passes through when unenrolled.
    - Integrates with both Local Dual-Brain (utterance-level gate before ASR/LLM)
      and Gemini Live (sliding-window gate before WebSocket audio uplink).

All hardware/model components support dependency injection (mock loopback / mock extractor)
for deterministic, zero-WinMM, zero-network isolated testing.
"""

from __future__ import annotations

from collections import deque
import ctypes as c
from ctypes import wintypes as wt
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import threading
import time
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

import numpy as np

AUDIO_PURIFIER_VERSION = 41
PURIFIER_SAMPLE_RATE = 16000
PURIFIER_FRAME_SAMPLES = 512  # 32 ms @ 16 kHz
PURIFIER_BLOCK_SAMPLES = 256  # 16 ms @ 16 kHz (exact divisor of 512)
DEFAULT_ENROLL_DURATION_S = 8.0

VOICEPRINT_THRESHOLDS: Dict[str, float] = {
    "strict": 0.72,
    "balanced": 0.60,
    "relaxed": 0.48,
}
DEFAULT_THRESHOLD_LEVEL = "balanced"
SUPPORTED_THRESHOLD_LEVELS: Tuple[str, ...] = ("strict", "balanced", "relaxed")

DEFAULT_SPEAKER_MODEL_FILENAME = "3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx"
PREFERRED_SPEAKER_MODEL_NAMES: Tuple[str, ...] = (
    "3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx",
    "3dspeaker_speech_eres2net_base_sv_zh-cn_3dspeaker_16k.onnx",
    "wespeaker_zh_cnceleb_resnet34.onnx",
    "wespeaker_zh_cnceleb_resnet34_LM.onnx",
)

LOCAL_ONLY_PRIVACY_NOTICE = (
    "主人声纹特征向量仅保存在本机 %LOCALAPPDATA%\\Orca Voice Companion\\owner-voiceprint.json，绝不上传云端。"
)


def local_audio_purifier_config_path() -> Optional[Path]:
    root = (os.environ.get("LOCALAPPDATA") or "").strip()
    return Path(root) / "Orca Voice Companion" / "audio-purifier.json" if root else None


def local_owner_voiceprint_path() -> Optional[Path]:
    root = (os.environ.get("LOCALAPPDATA") or "").strip()
    return Path(root) / "Orca Voice Companion" / "owner-voiceprint.json" if root else None


def discover_speaker_model_path(explicit_path: Optional[Path] = None) -> Path:
    """Locate local 3D-Speaker / WeSpeaker ONNX model without hardcoding personal paths."""
    if explicit_path is not None:
        return Path(explicit_path)

    env_path = (os.environ.get("PARASITE_SPEAKER_MODEL_PATH") or "").strip()
    if env_path:
        p = Path(env_path)
        if p.is_dir():
            for name in PREFERRED_SPEAKER_MODEL_NAMES:
                cand = p / name
                if cand.is_file():
                    return cand
            onnx_files = sorted(p.glob("*.onnx"))
            if onnx_files:
                return onnx_files[0]
        return p

    project_root = Path(__file__).resolve().parent
    roots: List[Path] = [project_root / "models" / "speaker-id"]
    local_app_data = (os.environ.get("LOCALAPPDATA") or "").strip()
    if local_app_data:
        roots.append(Path(local_app_data) / "Orca Voice Companion" / "models" / "speaker-id")
    roots.append(Path.home() / ".cache" / "orca-voice-companion" / "models" / "speaker-id")
    roots.append(project_root.parent / "asr-bench" / "models" / "speaker-id")

    for root in roots:
        if not root.is_dir():
            continue
        for name in PREFERRED_SPEAKER_MODEL_NAMES:
            cand = root / name
            if cand.is_file() and cand.stat().st_size > 0:
                return cand
        for pattern in ("3dspeaker*.onnx", "wespeaker*.onnx", "*.onnx"):
            matches = sorted(root.glob(pattern))
            for cand in matches:
                if cand.is_file() and cand.stat().st_size > 0:
                    return cand

    return project_root / "models" / "speaker-id" / DEFAULT_SPEAKER_MODEL_FILENAME


def _atomic_write_json(path: Optional[Path], payload: Dict[str, Any]) -> None:
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass


def pcm_s16le_to_float32(pcm_bytes: bytes) -> np.ndarray:
    if not pcm_bytes:
        return np.zeros(0, dtype=np.float32)
    usable = len(pcm_bytes) & ~1
    if usable <= 0:
        return np.zeros(0, dtype=np.float32)
    return np.frombuffer(pcm_bytes[:usable], dtype="<i2").astype(np.float32) / 32768.0


def float32_to_pcm_s16le(samples: np.ndarray) -> bytes:
    if samples.size == 0:
        return b""
    clipped = np.clip(samples, -1.0, 1.0)
    return np.round(clipped * 32767.0).astype("<i2").tobytes()


def l2_normalize(vec: np.ndarray) -> Optional[np.ndarray]:
    arr = np.asarray(vec, dtype=np.float32).reshape(-1)
    if arr.size == 0 or not np.all(np.isfinite(arr)):
        return None
    norm = float(np.linalg.norm(arr))
    if norm <= 1e-8:
        return None
    return (arr / norm).astype(np.float32)


def cosine_similarity(a: np.ndarray, b: np.ndarray) -> float:
    na = l2_normalize(a)
    nb = l2_normalize(b)
    if na is None or nb is None or na.size != nb.size:
        return 0.0
    val = float(np.dot(na, nb))
    return max(-1.0, min(1.0, val))


def _resample_linear(samples: np.ndarray, src_rate: int, dst_rate: int = PURIFIER_SAMPLE_RATE) -> np.ndarray:
    if samples.size == 0 or src_rate <= 0:
        return np.zeros(0, dtype=np.float32)
    if src_rate == dst_rate:
        return np.asarray(samples, dtype=np.float32)
    dst_len = max(1, int(round(samples.size * float(dst_rate) / float(src_rate))))
    if dst_len == samples.size:
        return np.asarray(samples, dtype=np.float32)
    x_old = np.linspace(0.0, 1.0, num=samples.size, endpoint=False, dtype=np.float64)
    x_new = np.linspace(0.0, 1.0, num=dst_len, endpoint=False, dtype=np.float64)
    return np.interp(x_new, x_old, samples).astype(np.float32)


# ──────────────────────────────────────────────────────────────────────────────
# Layer 1 Reference Capture: 16 kHz Mono Ring Buffer + Pure ctypes WASAPI Loopback
# ──────────────────────────────────────────────────────────────────────────────


class LoopbackRingBuffer:
    """Thread-safe 16 kHz mono float32 ring buffer for speaker loopback reference audio."""

    def __init__(self, capacity_samples: int = PURIFIER_SAMPLE_RATE * 2):
        self.capacity = max(PURIFIER_FRAME_SAMPLES * 4, int(capacity_samples))
        self._buf = np.zeros(self.capacity, dtype=np.float32)
        self._read_pos = 0
        self._write_pos = 0
        self._count = 0
        self._lock = threading.Lock()
        self._last_rms = 0.0
        self._total_written = 0

    def clear(self) -> None:
        with self._lock:
            self._buf.fill(0.0)
            self._read_pos = 0
            self._write_pos = 0
            self._count = 0
            self._last_rms = 0.0

    def write(self, samples: np.ndarray) -> None:
        arr = np.asarray(samples, dtype=np.float32).reshape(-1)
        n = int(arr.size)
        if n <= 0:
            return
        rms = float(np.sqrt(np.mean(arr * arr))) if n > 0 else 0.0
        with self._lock:
            self._last_rms = rms
            self._total_written += n
            if n >= self.capacity:
                arr = arr[-self.capacity :]
                self._buf[:] = arr
                self._read_pos = 0
                self._write_pos = 0
                self._count = self.capacity
                return
            overflow = (self._count + n) - self.capacity
            if overflow > 0:
                self._read_pos = (self._read_pos + overflow) % self.capacity
                self._count -= overflow
            first = min(n, self.capacity - self._write_pos)
            self._buf[self._write_pos : self._write_pos + first] = arr[:first]
            rem = n - first
            if rem > 0:
                self._buf[0:rem] = arr[first:]
            self._write_pos = (self._write_pos + n) % self.capacity
            self._count += n

    def read(self, n_samples: int, *, max_backlog_samples: Optional[int] = None) -> np.ndarray:
        """Pop exact `n_samples` float32 samples; drops excessive stale backlog & pads zeros if underrun."""
        n = max(0, int(n_samples))
        if n == 0:
            return np.zeros(0, dtype=np.float32)
        with self._lock:
            if max_backlog_samples is not None and self._count > max_backlog_samples:
                drop = self._count - max_backlog_samples
                self._read_pos = (self._read_pos + drop) % self.capacity
                self._count -= drop
            avail = min(n, self._count)
            out = np.zeros(n, dtype=np.float32)
            if avail > 0:
                first = min(avail, self.capacity - self._read_pos)
                out[:first] = self._buf[self._read_pos : self._read_pos + first]
                rem = avail - first
                if rem > 0:
                    out[first:avail] = self._buf[0:rem]
                self._read_pos = (self._read_pos + avail) % self.capacity
                self._count -= avail
            return out

    @property
    def available(self) -> int:
        with self._lock:
            return self._count

    @property
    def last_rms(self) -> float:
        with self._lock:
            return self._last_rms


class BaseLoopbackCapture:
    """Abstract interface for speaker loopback capture (supports real WASAPI and mocks)."""

    @property
    def available(self) -> bool:
        return False

    @property
    def running(self) -> bool:
        return False

    @property
    def backend_name(self) -> str:
        return "none"

    @property
    def last_error(self) -> str:
        return ""

    def start(self) -> bool:
        return False

    def stop(self) -> None:
        return

    def read_reference(self, n_samples: int) -> np.ndarray:
        return np.zeros(max(0, int(n_samples)), dtype=np.float32)

    def clear(self) -> None:
        return


class NullBlockedLoopbackCapture(BaseLoopbackCapture):
    """Fail-closed no-op loopback used in isolated `--fake-mic` tests (never touches real OS audio)."""

    @property
    def backend_name(self) -> str:
        return "disabled_isolated"


class MockLoopbackCapture(BaseLoopbackCapture):
    """Deterministic in-memory loopback capture for unit & E2E testing."""

    def __init__(self, capacity_samples: int = PURIFIER_SAMPLE_RATE * 10):
        self._ring = LoopbackRingBuffer(capacity_samples=capacity_samples)
        self._running = False
        self.start_calls = 0
        self.stop_calls = 0

    @property
    def available(self) -> bool:
        return True

    @property
    def running(self) -> bool:
        return self._running

    @property
    def backend_name(self) -> str:
        return "mock_loopback"

    def start(self) -> bool:
        self.start_calls += 1
        self._running = True
        return True

    def stop(self) -> None:
        self.stop_calls += 1
        self._running = False

    def clear(self) -> None:
        self._ring.clear()

    def push_float32(self, samples: np.ndarray) -> None:
        self._ring.write(samples)

    def push_pcm_s16le(self, pcm_bytes: bytes) -> None:
        self._ring.write(pcm_s16le_to_float32(pcm_bytes))

    def read_reference(self, n_samples: int) -> np.ndarray:
        # In deterministic mock tests, preserve exact queued alignment without dropping backlog.
        return self._ring.read(n_samples, max_backlog_samples=None)


# ── Pure ctypes Windows Core Audio WASAPI Loopback ──


class _GUID(c.Structure):
    _fields_ = [
        ("Data1", wt.DWORD),
        ("Data2", wt.WORD),
        ("Data3", wt.WORD),
        ("Data4", c.c_ubyte * 8),
    ]

    @classmethod
    def from_str(cls, text: str) -> "_GUID":
        s = text.strip().strip("{}").replace("-", "")
        d1 = int(s[0:8], 16)
        d2 = int(s[8:12], 16)
        d3 = int(s[12:16], 16)
        d4 = (c.c_ubyte * 8)(*[int(s[16 + i * 2 : 18 + i * 2], 16) for i in range(8)])
        return cls(d1, d2, d3, d4)


class _WAVEFORMATEX(c.Structure):
    _pack_ = 1
    _fields_ = [
        ("wFormatTag", wt.WORD),
        ("nChannels", wt.WORD),
        ("nSamplesPerSec", wt.DWORD),
        ("nAvgBytesPerSec", wt.DWORD),
        ("nBlockAlign", wt.WORD),
        ("wBitsPerSample", wt.WORD),
        ("cbSize", wt.WORD),
    ]


class _WAVEFORMATEXTENSIBLE(c.Structure):
    _pack_ = 1
    _fields_ = [
        ("Format", _WAVEFORMATEX),
        ("wValidBitsPerSample", wt.WORD),
        ("dwChannelMask", wt.DWORD),
        ("SubFormat", _GUID),
    ]


_CLSID_MMDeviceEnumerator = _GUID.from_str("{BCDE0395-E52F-467C-8E3D-C4579291692E}")
_IID_IMMDeviceEnumerator = _GUID.from_str("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
_IID_IAudioClient = _GUID.from_str("{1CB9AD4C-DBFA-4C32-B178-C2F568A703B2}")
_IID_IAudioCaptureClient = _GUID.from_str("{C8ADBD64-E71E-48A0-A4DE-185C395CD317}")
_KSDATAFORMAT_SUBTYPE_PCM = _GUID.from_str("{00000001-0000-0010-8000-00AA00389B71}")
_KSDATAFORMAT_SUBTYPE_IEEE_FLOAT = _GUID.from_str("{00000003-0000-0010-8000-00AA00389B71}")

_CLSCTX_ALL = 23
_COINIT_MULTITHREADED = 0x0
_ERENDER = 0
_ECONSOLE = 0
_AUDCLNT_SHAREMODE_SHARED = 0
_AUDCLNT_STREAMFLAGS_LOOPBACK = 0x00020000
_AUDCLNT_BUFFERFLAGS_SILENT = 0x2
_WAVE_FORMAT_PCM = 1
_WAVE_FORMAT_IEEE_FLOAT = 3
_WAVE_FORMAT_EXTENSIBLE = 0xFFFE


def _com_vtable_fn(obj_ptr: int, index: int, restype: Any, *argtypes: Any):
    vtable_ptr = c.cast(obj_ptr, c.POINTER(c.POINTER(c.c_void_p))).contents
    fn_addr = vtable_ptr[index]
    proto = c.WINFUNCTYPE(restype, c.c_void_p, *argtypes)
    return proto(fn_addr)


def _com_release(obj_ptr: Optional[int]) -> None:
    if not obj_ptr:
        return
    try:
        rel = _com_vtable_fn(obj_ptr, 2, wt.ULONG)
        rel(obj_ptr)
    except Exception:
        pass


def _guid_equals(a: _GUID, b: _GUID) -> bool:
    return (
        a.Data1 == b.Data1
        and a.Data2 == b.Data2
        and a.Data3 == b.Data3
        and bytes(a.Data4) == bytes(b.Data4)
    )


class WasapiLoopbackCapture(BaseLoopbackCapture):
    """Pure ctypes Windows WASAPI Loopback speaker capture into a 16 kHz mono ring buffer.

    Never touches microphone devices; gracefully degrades to silence on any OS/device error.
    """

    def __init__(self, *, max_backlog_samples: int = PURIFIER_FRAME_SAMPLES * 4):
        self._ring = LoopbackRingBuffer(capacity_samples=PURIFIER_SAMPLE_RATE * 2)
        self._max_backlog_samples = max(PURIFIER_FRAME_SAMPLES * 2, int(max_backlog_samples))
        self._lock = threading.Lock()
        self._stop_evt = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._available = (os.name == "nt")
        self._running = False
        self._last_error = ""
        self._device_rate = 48000
        self._device_channels = 2

    @property
    def available(self) -> bool:
        return self._available

    @property
    def running(self) -> bool:
        return self._running

    @property
    def backend_name(self) -> str:
        return "wasapi_ctypes_loopback"

    @property
    def last_error(self) -> str:
        return self._last_error

    def clear(self) -> None:
        self._ring.clear()

    def read_reference(self, n_samples: int) -> np.ndarray:
        if not self._running:
            return np.zeros(max(0, int(n_samples)), dtype=np.float32)
        return self._ring.read(n_samples, max_backlog_samples=self._max_backlog_samples)

    def start(self) -> bool:
        if os.name != "nt":
            self._available = False
            self._last_error = "non_windows"
            return False
        with self._lock:
            if self._running and self._thread is not None and self._thread.is_alive():
                return True
            self._stop_evt.clear()
            self._ring.clear()
            ready_evt = threading.Event()
            ok_holder = [False]
            self._thread = threading.Thread(
                target=self._capture_thread,
                args=(ready_evt, ok_holder),
                name="wasapi-loopback-capture",
                daemon=True,
            )
            self._thread.start()
        ready_evt.wait(timeout=1.5)
        return bool(ok_holder[0])

    def stop(self) -> None:
        self._stop_evt.set()
        with self._lock:
            th = self._thread
            self._thread = None
            self._running = False
        if th is not None and th.is_alive() and threading.current_thread() is not th:
            th.join(timeout=1.2)
        self._ring.clear()

    def _capture_thread(self, ready_evt: threading.Event, ok_holder: List[bool]) -> None:
        ole32 = c.windll.ole32
        ole32.CoInitializeEx.argtypes = [c.c_void_p, wt.DWORD]
        ole32.CoInitializeEx.restype = c.c_long
        ole32.CoUninitialize.argtypes = []
        ole32.CoUninitialize.restype = None
        ole32.CoCreateInstance.argtypes = [
            c.POINTER(_GUID),
            c.c_void_p,
            wt.DWORD,
            c.POINTER(_GUID),
            c.POINTER(c.c_void_p),
        ]
        ole32.CoCreateInstance.restype = c.c_long
        ole32.CoTaskMemFree.argtypes = [c.c_void_p]
        ole32.CoTaskMemFree.restype = None

        co_init_hr = ole32.CoInitializeEx(None, _COINIT_MULTITHREADED)
        co_inited = co_init_hr in (0, 1)

        enumerator = c.c_void_p()
        device = c.c_void_p()
        audio_client = c.c_void_p()
        capture_client = c.c_void_p()
        mix_fmt_ptr = c.c_void_p()
        started = False

        try:
            hr = ole32.CoCreateInstance(
                c.byref(_CLSID_MMDeviceEnumerator),
                None,
                _CLSCTX_ALL,
                c.byref(_IID_IMMDeviceEnumerator),
                c.byref(enumerator),
            )
            if hr < 0 or not enumerator.value:
                raise OSError(f"CoCreateInstance(MMDeviceEnumerator) hr=0x{hr & 0xFFFFFFFF:08X}")

            get_default = _com_vtable_fn(
                enumerator.value, 4, c.c_long, c.c_int, c.c_int, c.POINTER(c.c_void_p)
            )
            hr = get_default(enumerator.value, _ERENDER, _ECONSOLE, c.byref(device))
            if hr < 0 or not device.value:
                raise OSError(f"GetDefaultAudioEndpoint hr=0x{hr & 0xFFFFFFFF:08X}")

            activate = _com_vtable_fn(
                device.value, 3, c.c_long, c.POINTER(_GUID), wt.DWORD, c.c_void_p, c.POINTER(c.c_void_p)
            )
            hr = activate(device.value, c.byref(_IID_IAudioClient), _CLSCTX_ALL, None, c.byref(audio_client))
            if hr < 0 or not audio_client.value:
                raise OSError(f"IMMDevice.Activate(IAudioClient) hr=0x{hr & 0xFFFFFFFF:08X}")

            get_mix_fmt = _com_vtable_fn(audio_client.value, 8, c.c_long, c.POINTER(c.c_void_p))
            hr = get_mix_fmt(audio_client.value, c.byref(mix_fmt_ptr))
            if hr < 0 or not mix_fmt_ptr.value:
                raise OSError(f"IAudioClient.GetMixFormat hr=0x{hr & 0xFFFFFFFF:08X}")

            wfx = c.cast(mix_fmt_ptr.value, c.POINTER(_WAVEFORMATEX)).contents
            src_rate = int(wfx.nSamplesPerSec)
            src_channels = max(1, int(wfx.nChannels))
            bits = int(wfx.wBitsPerSample)
            tag = int(wfx.wFormatTag)
            is_float = False
            if tag == _WAVE_FORMAT_IEEE_FLOAT:
                is_float = True
            elif tag == _WAVE_FORMAT_PCM:
                is_float = False
            elif tag == _WAVE_FORMAT_EXTENSIBLE:
                wfxe = c.cast(mix_fmt_ptr.value, c.POINTER(_WAVEFORMATEXTENSIBLE)).contents
                if _guid_equals(wfxe.SubFormat, _KSDATAFORMAT_SUBTYPE_IEEE_FLOAT):
                    is_float = True
                elif _guid_equals(wfxe.SubFormat, _KSDATAFORMAT_SUBTYPE_PCM):
                    is_float = False
                else:
                    raise OSError("unsupported_wasapi_subformat")
            else:
                raise OSError(f"unsupported_wasapi_format_tag={tag}")

            self._device_rate = src_rate
            self._device_channels = src_channels

            # Initialize shared loopback stream (100 ms buffer = 1_000_000 * 100ns units)
            initialize = _com_vtable_fn(
                audio_client.value,
                3,
                c.c_long,
                c.c_int,
                wt.DWORD,
                c.c_longlong,
                c.c_longlong,
                c.c_void_p,
                c.c_void_p,
            )
            hr = initialize(
                audio_client.value,
                _AUDCLNT_SHAREMODE_SHARED,
                _AUDCLNT_STREAMFLAGS_LOOPBACK,
                1_000_000,
                0,
                mix_fmt_ptr.value,
                None,
            )
            if hr < 0:
                raise OSError(f"IAudioClient.Initialize(LOOPBACK) hr=0x{hr & 0xFFFFFFFF:08X}")

            get_service = _com_vtable_fn(
                audio_client.value, 14, c.c_long, c.POINTER(_GUID), c.POINTER(c.c_void_p)
            )
            hr = get_service(audio_client.value, c.byref(_IID_IAudioCaptureClient), c.byref(capture_client))
            if hr < 0 or not capture_client.value:
                raise OSError(f"IAudioClient.GetService(IAudioCaptureClient) hr=0x{hr & 0xFFFFFFFF:08X}")

            start_fn = _com_vtable_fn(audio_client.value, 10, c.c_long)
            hr = start_fn(audio_client.value)
            if hr < 0:
                raise OSError(f"IAudioClient.Start hr=0x{hr & 0xFFFFFFFF:08X}")
            started = True

            get_next_pkt = _com_vtable_fn(capture_client.value, 5, c.c_long, c.POINTER(wt.UINT))
            get_buffer = _com_vtable_fn(
                capture_client.value,
                3,
                c.c_long,
                c.POINTER(c.c_void_p),
                c.POINTER(wt.UINT),
                c.POINTER(wt.DWORD),
                c.POINTER(c.c_uint64),
                c.POINTER(c.c_uint64),
            )
            release_buf = _com_vtable_fn(capture_client.value, 4, c.c_long, wt.UINT)

            self._available = True
            self._running = True
            self._last_error = ""
            ok_holder[0] = True
            ready_evt.set()

            bytes_per_sample = max(2, bits // 8)
            frame_align = src_channels * bytes_per_sample
            pkt_frames = wt.UINT(0)
            data_ptr = c.c_void_p()
            num_frames = wt.UINT(0)
            flags = wt.DWORD(0)
            dev_pos = c.c_uint64(0)
            qpc_pos = c.c_uint64(0)

            while not self._stop_evt.is_set():
                got_any = False
                while not self._stop_evt.is_set():
                    hr = get_next_pkt(capture_client.value, c.byref(pkt_frames))
                    if hr < 0 or pkt_frames.value == 0:
                        break
                    hr = get_buffer(
                        capture_client.value,
                        c.byref(data_ptr),
                        c.byref(num_frames),
                        c.byref(flags),
                        c.byref(dev_pos),
                        c.byref(qpc_pos),
                    )
                    if hr < 0:
                        break
                    nf = int(num_frames.value)
                    got_any = True
                    try:
                        if nf > 0:
                            if (flags.value & _AUDCLNT_BUFFERFLAGS_SILENT) or not data_ptr.value:
                                mono = np.zeros(nf, dtype=np.float32)
                            else:
                                nbytes = nf * frame_align
                                raw = c.string_at(data_ptr.value, nbytes)
                                if is_float and bits == 32:
                                    arr = np.frombuffer(raw, dtype="<f4")
                                elif (not is_float) and bits == 16:
                                    arr = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
                                elif (not is_float) and bits == 32:
                                    arr = np.frombuffer(raw, dtype="<i4").astype(np.float32) / 2147483648.0
                                else:
                                    arr = np.zeros(nf * src_channels, dtype=np.float32)
                                if src_channels > 1 and arr.size >= nf * src_channels:
                                    mono = arr[: nf * src_channels].reshape(nf, src_channels).mean(axis=1).astype(np.float32)
                                else:
                                    mono = arr[:nf].astype(np.float32)
                            resampled = _resample_linear(mono, src_rate, PURIFIER_SAMPLE_RATE)
                            self._ring.write(resampled)
                    finally:
                        release_buf(capture_client.value, num_frames.value)
                if not got_any:
                    self._stop_evt.wait(0.010)
        except Exception as exc:
            self._last_error = str(exc)
            self._available = False
            self._running = False
            if not ready_evt.is_set():
                ready_evt.set()
        finally:
            self._running = False
            if started and audio_client.value:
                try:
                    stop_fn = _com_vtable_fn(audio_client.value, 11, c.c_long)
                    stop_fn(audio_client.value)
                except Exception:
                    pass
            if mix_fmt_ptr.value:
                try:
                    ole32.CoTaskMemFree(mix_fmt_ptr.value)
                except Exception:
                    pass
            _com_release(capture_client.value)
            _com_release(audio_client.value)
            _com_release(device.value)
            _com_release(enumerator.value)
            if co_inited:
                try:
                    ole32.CoUninitialize()
                except Exception:
                    pass
            if not ready_evt.is_set():
                ready_evt.set()


# ──────────────────────────────────────────────────────────────────────────────
# Layer 1 DSP: Pure-CPU NumPy Block NLMS (PBFDAF) + Double-Talk + Residual RES
# ──────────────────────────────────────────────────────────────────────────────


class BlockNLMSAEC:
    """Partitioned Block Frequency-Domain Adaptive Echo Canceller (PBFDAF) + DTD + RES.

    - Processes 16 kHz mono float32 audio in 256-sample (16 ms) blocks with 512-pt FFT.
    - 8 partitions cover up to 128 ms acoustic echo delay tail.
    - Pure NumPy CPU (~0.25 ms per 32 ms frame), zero VRAM.
    """

    def __init__(
        self,
        block_size: int = PURIFIER_BLOCK_SAMPLES,
        num_partitions: int = 8,
        step_size: float = 0.55,
        far_active_rms: float = 0.004,
    ):
        self.block_size = int(block_size)
        self.fft_size = self.block_size * 2
        self.num_bins = self.fft_size // 2 + 1
        self.num_partitions = max(2, int(num_partitions))
        self.step_size = float(step_size)
        self.far_active_rms = float(far_active_rms)
        self._lock = threading.Lock()
        self.reset()

    def reset(self) -> None:
        with self._lock:
            self._x_overlap = np.zeros(self.fft_size, dtype=np.float32)
            self._X_hist = np.zeros((self.num_partitions, self.num_bins), dtype=np.complex64)
            self._W = np.zeros((self.num_partitions, self.num_bins), dtype=np.complex64)
            self._P_xx = np.full(self.num_bins, 1e-4, dtype=np.float32)
            self._erle_db: float = 0.0
            self._active: bool = False
            self._last_loopback_rms: float = 0.0
            self._frames_processed: int = 0
            self._converged_blocks: int = 0
            self._mic_carry = np.zeros(0, dtype=np.float32)
            self._ref_carry = np.zeros(0, dtype=np.float32)
            self._res_window = np.hanning(self.block_size).astype(np.float32)

    @property
    def active(self) -> bool:
        with self._lock:
            return self._active

    @property
    def erle_db(self) -> float:
        with self._lock:
            return round(self._erle_db, 1)

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "aec_active": bool(self._active),
                "aec_erle_db": round(self._erle_db, 1),
                "loopback_rms": round(self._last_loopback_rms, 4),
                "aec_frames_processed": int(self._frames_processed),
            }

    def process(self, mic_f32: np.ndarray, ref_f32: np.ndarray) -> np.ndarray:
        """Cancel far-end speaker echo `ref_f32` from `mic_f32` (equal length 16 kHz float32)."""
        mic = np.asarray(mic_f32, dtype=np.float32).reshape(-1)
        ref = np.asarray(ref_f32, dtype=np.float32).reshape(-1)
        n = mic.size
        if n == 0:
            return np.zeros(0, dtype=np.float32)
        if ref.size < n:
            padded = np.zeros(n, dtype=np.float32)
            padded[: ref.size] = ref
            ref = padded
        elif ref.size > n:
            ref = ref[:n]

        with self._lock:
            if self._mic_carry.size > 0:
                mic_all = np.concatenate([self._mic_carry, mic])
                ref_all = np.concatenate([self._ref_carry, ref])
            else:
                mic_all = mic
                ref_all = ref

            B = self.block_size
            num_blocks = mic_all.size // B
            out_parts: List[np.ndarray] = []
            for i in range(num_blocks):
                s = i * B
                out_parts.append(self._process_block_locked(mic_all[s : s + B], ref_all[s : s + B]))

            rem_start = num_blocks * B
            self._mic_carry = mic_all[rem_start:].copy()
            self._ref_carry = ref_all[rem_start:].copy()

            if not out_parts:
                return mic.copy()
            combined = np.concatenate(out_parts)
            if combined.size == n:
                return combined
            if combined.size > n:
                return combined[-n:]
            out = np.zeros(n, dtype=np.float32)
            out[: combined.size] = combined
            return out

    def _process_block_locked(self, d: np.ndarray, x: np.ndarray) -> np.ndarray:
        B = self.block_size
        N = self.fft_size
        self._frames_processed += 1

        # Shift far-end overlap buffer and push spectrum into partition delay line
        self._x_overlap[:B] = self._x_overlap[B:]
        self._x_overlap[B:] = x
        X_curr = np.fft.rfft(self._x_overlap).astype(np.complex64)
        self._X_hist[1:] = self._X_hist[:-1]
        self._X_hist[0] = X_curr

        rms_x = float(np.sqrt(np.mean(x * x)))
        # Also consider recent partitions so echo tail right after music stops is still cancelled
        hist_energy = float(np.mean(np.abs(self._X_hist) ** 2)) / float(N * N)
        rms_x_eff = max(rms_x, math.sqrt(max(0.0, hist_energy)) * 1.4)
        self._last_loopback_rms = rms_x

        if rms_x_eff < self.far_active_rms:
            self._active = False
            self._erle_db *= 0.90
            return d.copy()

        # Linear echo estimate: overlap-save last B samples
        Y_hat = np.sum(self._W * self._X_hist, axis=0)
        y_hat = np.fft.irfft(Y_hat, n=N)[B:].astype(np.float32)
        e = d - y_hat

        pow_d = float(np.mean(d * d)) + 1e-10
        pow_e = float(np.mean(e * e)) + 1e-10
        pow_y = float(np.mean(y_hat * y_hat)) + 1e-10

        # Double-Talk Detection (DTD):
        # Detect strong uncorrelated near-end voice so filter weights don't diverge
        # and near-end speech isn't suppressed by the residual post-filter.
        corr_dy = abs(float(np.dot(d, y_hat))) / (math.sqrt(pow_d * pow_y) * B + 1e-8)
        corr_ey = abs(float(np.dot(e, y_hat))) / (math.sqrt(pow_e * pow_y) * B + 1e-8)
        w_norm = float(np.sum(np.abs(self._W) ** 2))
        converged = self._converged_blocks >= 8 and w_norm > 1e-4

        near_end_dominant = False
        if converged:
            # Once filter has learned the room path, sudden large residual uncorrelated with y_hat = double-talk!
            if pow_e > 0.45 * pow_d and corr_ey < 0.25 and pow_e > 1.8 * (pow_y * 0.15 + 1e-5):
                near_end_dominant = True
            elif math.sqrt(pow_d) > 2.2 * rms_x_eff and corr_dy < 0.45:
                near_end_dominant = True

        # Per-bin power spectrum normalization
        S_xx = np.sum((self._X_hist.real ** 2 + self._X_hist.imag ** 2), axis=0).astype(np.float32)
        self._P_xx = 0.72 * self._P_xx + 0.28 * S_xx

        mu = 0.04 if near_end_dominant else self.step_size
        e_pad = np.zeros(N, dtype=np.float32)
        e_pad[B:] = e
        E_spec = np.fft.rfft(e_pad).astype(np.complex64)

        norm_E = E_spec / (self._P_xx + 1e-4)
        dW = (mu * np.conj(self._X_hist) * norm_E[None, :]).astype(np.complex64)
        # Constrained overlap-save gradient projection (keep first B impulse samples only)
        dw_time = np.fft.irfft(dW, n=N, axis=1)
        dw_time[:, B:] = 0.0
        self._W = (0.9998 * self._W + np.fft.rfft(dw_time, n=N, axis=1).astype(np.complex64)).astype(np.complex64)
        if not near_end_dominant:
            self._converged_blocks += 1

        # Correlation-based Residual Echo Suppression (RES)
        out = e
        if not near_end_dominant and pow_y > 1e-7:
            # Suppress residual echo correlated with y_hat in frequency domain
            E_blk = np.fft.rfft(e)
            Y_blk = np.fft.rfft(y_hat)
            P_e = (E_blk.real ** 2 + E_blk.imag ** 2).astype(np.float32)
            P_y = (Y_blk.real ** 2 + Y_blk.imag ** 2).astype(np.float32)
            # Only apply gentle spectral post-suppression where residual energy is small relative to estimated echo
            # or still correlated with speaker playback.
            alpha_res = 0.22 + 0.65 * min(1.0, corr_ey * 2.5)
            gain = np.maximum(0.12, (P_e - alpha_res * P_y) / (P_e + 1e-8))
            gain = np.minimum(1.0, gain).astype(np.float32)
            out = np.fft.irfft(E_blk * gain, n=B).astype(np.float32)

        pow_out = float(np.mean(out * out)) + 1e-10
        inst_erle = 10.0 * math.log10(max(1.0, pow_d / pow_out)) if pow_d > 1e-7 else 0.0
        self._erle_db = 0.80 * self._erle_db + 0.20 * min(35.0, max(0.0, inst_erle))
        self._active = bool(rms_x_eff >= self.far_active_rms and (self._erle_db >= 1.5 or pow_y > 1e-6))
        return np.clip(out, -1.0, 1.0)


# ──────────────────────────────────────────────────────────────────────────────
# Layer 2 DSP: Pure-CPU Real-Time Noise Suppressor (<2ms/frame, 80Hz HPF + Wiener)
# ──────────────────────────────────────────────────────────────────────────────


class RealtimeNoiseSuppressor:
    """Ultra-lightweight pure-CPU STFT noise suppressor (80 Hz Butterworth HPF + Decision-Directed Wiener).

    - 50% overlap Hann STFT (N=512, hop=256) for artifact-free overlap-add reconstruction.
    - 80 Hz 4th-order Butterworth high-pass curve suppresses AC/fan rumble and desk thumps.
    - Asymmetric noise floor tracker + Decision-Directed Wiener gain suppresses steady
      background noise (fans, air conditioning, broadband hiss) without degrading speech clarity.
    - Typical runtime: ~0.2 ms per 32 ms frame on CPU (zero VRAM).
    """

    def __init__(
        self,
        sample_rate: int = PURIFIER_SAMPLE_RATE,
        fft_size: int = 512,
        hop_size: int = 256,
        highpass_hz: float = 80.0,
        over_subtraction: float = 1.35,
        gain_floor: float = 0.08,
    ):
        self.sample_rate = int(sample_rate)
        self.fft_size = int(fft_size)
        self.hop_size = int(hop_size)
        self.num_bins = self.fft_size // 2 + 1
        self.highpass_hz = float(highpass_hz)
        self.over_subtraction = float(over_subtraction)
        self.gain_floor = float(gain_floor)

        # Periodic sqrt-Hann window satisfies exact COLA at 50% overlap (w^2 sums to 1.0)
        n = np.arange(self.fft_size, dtype=np.float32)
        hann = 0.5 - 0.5 * np.cos(2.0 * math.pi * n / float(self.fft_size))
        self._win = np.sqrt(np.maximum(hann, 0.0)).astype(np.float32)

        freqs = np.fft.rfftfreq(self.fft_size, d=1.0 / float(self.sample_rate)).astype(np.float32)
        # 4th-order Butterworth high-pass magnitude response at 80 Hz (DC bin strictly 0)
        ratio4 = (freqs / max(1.0, self.highpass_hz)) ** 4
        self._hp_gain = (ratio4 / (1.0 + ratio4)).astype(np.float32)
        self._hp_gain[0] = 0.0

        self._lock = threading.Lock()
        self.reset()

    def reset(self) -> None:
        with self._lock:
            self._in_buf = np.zeros(self.fft_size, dtype=np.float32)
            self._out_overlap = np.zeros(self.hop_size, dtype=np.float32)
            self._in_carry = np.zeros(0, dtype=np.float32)
            self._noise_psd: Optional[np.ndarray] = None
            self._prev_gain = np.ones(self.num_bins, dtype=np.float32)
            self._prev_post_snr = np.ones(self.num_bins, dtype=np.float32)
            self._init_frames = 0
            self._frames_processed = 0
            self._last_frame_ms = 0.0
            self._avg_frame_ms = 0.0

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "ns_frames_processed": int(self._frames_processed),
                "ns_last_frame_ms": round(self._last_frame_ms, 3),
                "ns_avg_frame_ms": round(self._avg_frame_ms, 3),
                "highpass_hz": self.highpass_hz,
            }

    def process(self, samples_f32: np.ndarray) -> np.ndarray:
        arr = np.asarray(samples_f32, dtype=np.float32).reshape(-1)
        n = arr.size
        if n == 0:
            return np.zeros(0, dtype=np.float32)

        t0 = time.perf_counter()
        with self._lock:
            if self._in_carry.size > 0:
                work = np.concatenate([self._in_carry, arr])
            else:
                work = arr

            H = self.hop_size
            num_hops = work.size // H
            out_parts: List[np.ndarray] = []
            for i in range(num_hops):
                s = i * H
                out_parts.append(self._process_hop_locked(work[s : s + H]))

            rem_start = num_hops * H
            self._in_carry = work[rem_start:].copy()

            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            self._last_frame_ms = elapsed_ms
            self._avg_frame_ms = (
                elapsed_ms if self._frames_processed <= 2 else (0.9 * self._avg_frame_ms + 0.1 * elapsed_ms)
            )

            if not out_parts:
                return arr.copy()
            combined = np.concatenate(out_parts)
            if combined.size == n:
                return combined
            if combined.size > n:
                return combined[-n:]
            out = np.zeros(n, dtype=np.float32)
            out[: combined.size] = combined
            return out

    def _process_hop_locked(self, hop: np.ndarray) -> np.ndarray:
        H = self.hop_size
        N = self.fft_size
        self._frames_processed += 1

        self._in_buf[:H] = self._in_buf[H:]
        self._in_buf[H:] = hop

        spec = np.fft.rfft(self._in_buf * self._win)
        # Apply 80 Hz high-pass first so low-frequency rumble doesn't skew noise floor
        spec_hp = spec * self._hp_gain
        power = (spec_hp.real ** 2 + spec_hp.imag ** 2).astype(np.float32)

        # Initialize noise PSD conservatively so immediate speech onset (t=0) is never treated as noise.
        # Broadband stationary noise has high spectral flatness (>0.45); harmonic speech/tones have low flatness (<0.30).
        geo_mean = float(np.exp(np.mean(np.log(power[3:] + 1e-10))))
        arith_mean = float(np.mean(power[3:]) + 1e-10)
        flatness = geo_mean / arith_mean
        hop_rms = float(np.sqrt(np.mean(hop * hop)))
        looks_like_noise = (flatness > 0.42 and hop_rms < 0.18) or hop_rms < 0.008

        if self._noise_psd is None:
            if looks_like_noise:
                self._noise_psd = np.maximum(power, 1e-8).astype(np.float32)
            else:
                # Quiet baseline floor (~-60 dBFS) when speech starts immediately on frame 0
                self._noise_psd = np.full(self.num_bins, 1e-6, dtype=np.float32)
            self._init_frames = 1
        elif self._init_frames < 6:
            if looks_like_noise:
                self._noise_psd = np.maximum(0.65 * self._noise_psd + 0.35 * power, 1e-8)
            else:
                self._noise_psd = np.maximum(np.minimum(self._noise_psd, power) * 0.5 + self._noise_psd * 0.5, 1e-8)
            self._init_frames += 1
        else:
            post_snr_raw = power / (self._noise_psd + 1e-9)
            # Asymmetric per-bin adaptive noise tracking
            alpha = np.where(
                power < self._noise_psd,
                0.28,
                np.where(
                    looks_like_noise,
                    0.12,
                    np.where(post_snr_raw < 2.0, 0.04, 0.001),
                ),
            ).astype(np.float32)
            self._noise_psd = np.maximum(
                (1.0 - alpha) * self._noise_psd + alpha * power,
                1e-9,
            )

        post_snr = np.minimum(power / (self._noise_psd + 1e-9), 1000.0).astype(np.float32)
        # Decision-directed a priori SNR estimation (prevents musical noise)
        beta = 0.85
        priori_snr = (
            beta * (self._prev_gain ** 2) * self._prev_post_snr
            + (1.0 - beta) * np.maximum(post_snr - 1.0, 0.0)
        ).astype(np.float32)

        wiener_gain = priori_snr / (priori_snr + self.over_subtraction)
        gain = np.clip(wiener_gain, self.gain_floor, 1.0).astype(np.float32)

        self._prev_gain = gain
        self._prev_post_snr = post_snr

        enhanced = np.fft.irfft(spec_hp * gain, n=N).astype(np.float32) * self._win
        out_hop = self._out_overlap + enhanced[:H]
        self._out_overlap = enhanced[H:].copy()
        return np.clip(out_hop, -1.0, 1.0)


# ──────────────────────────────────────────────────────────────────────────────
# Layer 3: Local CPU Speaker Embedding Extractor (sherpa-onnx 3D-Speaker)
# ──────────────────────────────────────────────────────────────────────────────


class SherpaSpeakerExtractor:
    """Thread-safe pure-CPU sherpa-onnx SpeakerEmbeddingExtractor wrapper (zero VRAM)."""

    def __init__(self, model_path: Optional[Path] = None, *, num_threads: int = 2):
        self.model_path = discover_speaker_model_path(model_path)
        self.num_threads = max(1, int(num_threads))
        self._lock = threading.Lock()
        self._extractor: Any = None
        self._dim: int = 0
        self._error: str = ""

    @property
    def model_available(self) -> bool:
        return self.model_path.is_file() and self.model_path.stat().st_size > 0

    @property
    def ready(self) -> bool:
        return self._extractor is not None

    @property
    def dim(self) -> int:
        return self._dim

    @property
    def error(self) -> str:
        return self._error

    @property
    def model_name(self) -> str:
        return self.model_path.name

    def warm(self) -> bool:
        with self._lock:
            if self._extractor is not None:
                return True
            if not self.model_available:
                self._error = f"未找到本地声纹模型：{self.model_path.name}（可运行 scripts/download_models.py --only speaker-id 下载）"
                return False
            try:
                import sherpa_onnx  # noqa: PLC0415

                cfg = sherpa_onnx.SpeakerEmbeddingExtractorConfig(
                    model=str(self.model_path),
                    num_threads=self.num_threads,
                    debug=False,
                    provider="cpu",
                )
                ext = sherpa_onnx.SpeakerEmbeddingExtractor(cfg)
                self._extractor = ext
                self._dim = int(ext.dim)
                self._error = ""
                return True
            except Exception as exc:
                self._error = f"加载本地声纹模型失败：{exc}"
                return False

    def extract_embedding(
        self,
        audio_f32: np.ndarray,
        sample_rate: int = PURIFIER_SAMPLE_RATE,
    ) -> Optional[np.ndarray]:
        arr = np.asarray(audio_f32, dtype=np.float32).reshape(-1)
        if arr.size < int(sample_rate * 0.30):
            return None
        if sample_rate != PURIFIER_SAMPLE_RATE:
            arr = _resample_linear(arr, sample_rate, PURIFIER_SAMPLE_RATE)
        with self._lock:
            if self._extractor is None and not self.warm():
                return None
            try:
                stream = self._extractor.create_stream()
                stream.accept_waveform(PURIFIER_SAMPLE_RATE, arr.tolist())
                stream.input_finished()
                if hasattr(self._extractor, "is_ready") and not self._extractor.is_ready(stream):
                    return None
                raw_vec = self._extractor.compute(stream)
                return l2_normalize(np.asarray(raw_vec, dtype=np.float32))
            except Exception as exc:
                self._error = f"声纹提取失败：{exc}"
                return None


@dataclass
class VoiceprintCheckResult:
    allowed: bool
    similarity: Optional[float]
    threshold: float
    reason: str
    elapsed_ms: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "allowed": bool(self.allowed),
            "similarity": None if self.similarity is None else round(float(self.similarity), 4),
            "threshold": round(float(self.threshold), 3),
            "reason": self.reason,
            "elapsed_ms": round(float(self.elapsed_ms), 2),
        }


# ──────────────────────────────────────────────────────────────────────────────
# Unified Three-Layer AudioPurifierManager (Config + AEC + NS + Voiceprint Gate)
# ──────────────────────────────────────────────────────────────────────────────


class AudioPurifierManager:
    """Thread-safe coordinator for parasite v41 local 3-layer CPU audio purification."""

    def __init__(
        self,
        *,
        config_path: Optional[Path] = None,
        voiceprint_path: Optional[Path] = None,
        speaker_model_path: Optional[Path] = None,
        loopback_capture: Optional[BaseLoopbackCapture] = None,
        speaker_extractor: Optional[Any] = None,
        allow_real_loopback: bool = True,
        on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
    ):
        self.config_path = Path(config_path) if config_path is not None else None
        self.voiceprint_path = Path(voiceprint_path) if voiceprint_path is not None else None
        self._on_event = on_event
        self._lock = threading.RLock()

        # Persisted settings
        self.aec_enabled: bool = True
        self.ns_enabled: bool = True
        self.voiceprint_enabled: bool = False
        self.voiceprint_threshold_level: str = DEFAULT_THRESHOLD_LEVEL

        # Local-only owner voiceprint state (never uploaded)
        self._owner_embedding: Optional[np.ndarray] = None
        self._owner_meta: Dict[str, Any] = {}

        # Sub-components (dependency-injectable for isolated testing)
        if loopback_capture is not None:
            self.loopback: BaseLoopbackCapture = loopback_capture
        elif allow_real_loopback:
            self.loopback = WasapiLoopbackCapture()
        else:
            self.loopback = NullBlockedLoopbackCapture()

        self.aec = BlockNLMSAEC()
        self.ns = RealtimeNoiseSuppressor()
        self.extractor: Any = (
            speaker_extractor
            if speaker_extractor is not None
            else SherpaSpeakerExtractor(model_path=speaker_model_path)
        )

        # Stats & live telemetry
        self.blocked_non_owner_count: int = 0
        self.verified_owner_count: int = 0
        self.last_similarity: Optional[float] = None
        self.last_decision: str = "idle"
        self.last_verify_ms: float = 0.0
        self._last_aec_active_emitted: bool = False

        # Enrollment UI state (updated by bridge during ~8s recording)
        self._enrollment_state: Dict[str, Any] = {
            "active": False,
            "status": "idle",  # idle | recording | processing | completed | failed | canceled
            "duration_s": DEFAULT_ENROLL_DURATION_S,
            "elapsed_s": 0.0,
            "remaining_s": 0.0,
            "message": "",
        }

        # Gemini Live sliding-window speaker gate state
        self._live_gate_speech_rms: float = 0.015
        self._live_gate_window_samples: int = int(PURIFIER_SAMPLE_RATE * 1.2)
        self._live_gate_min_verify_samples: int = int(PURIFIER_SAMPLE_RATE * 0.48)
        self._live_gate_reverify_step: int = int(PURIFIER_SAMPLE_RATE * 0.64)
        self._live_gate_silence_reset_samples: int = int(PURIFIER_SAMPLE_RATE * 0.70)
        self._live_gate_state: str = "idle"  # idle | buffering | owner_open | non_owner_muted
        self._live_pending_pcm = bytearray()
        self._live_sliding_f32: Deque[np.ndarray] = deque()
        self._live_sliding_len: int = 0
        self._live_samples_since_verify: int = 0
        self._live_silence_samples: int = 0
        self._live_blocked_burst_counted: bool = False
        self._live_forwarded_any_owner_audio: bool = False

        self._load_config()
        self._load_voiceprint()

    @property
    def voiceprint_enrolled(self) -> bool:
        with self._lock:
            return self._owner_embedding is not None

    @property
    def voiceprint_threshold(self) -> float:
        with self._lock:
            return VOICEPRINT_THRESHOLDS.get(self.voiceprint_threshold_level, VOICEPRINT_THRESHOLDS[DEFAULT_THRESHOLD_LEVEL])

    def _load_config(self) -> None:
        if self.config_path is None or not self.config_path.is_file():
            return
        try:
            data = json.loads(self.config_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(data, dict):
            return
        if isinstance(data.get("aec_enabled"), bool):
            self.aec_enabled = data["aec_enabled"]
        if isinstance(data.get("ns_enabled"), bool):
            self.ns_enabled = data["ns_enabled"]
        if isinstance(data.get("voiceprint_enabled"), bool):
            self.voiceprint_enabled = data["voiceprint_enabled"]
        lvl = str(data.get("voiceprint_threshold_level") or "").strip().lower()
        if lvl in VOICEPRINT_THRESHOLDS:
            self.voiceprint_threshold_level = lvl

    def _save_config(self) -> None:
        if self.config_path is None:
            return
        payload = {
            "version": AUDIO_PURIFIER_VERSION,
            "aec_enabled": bool(self.aec_enabled),
            "ns_enabled": bool(self.ns_enabled),
            "voiceprint_enabled": bool(self.voiceprint_enabled),
            "voiceprint_threshold_level": self.voiceprint_threshold_level,
            "saved_at": round(time.time(), 3),
        }
        _atomic_write_json(self.config_path, payload)

    def _load_voiceprint(self) -> None:
        if self.voiceprint_path is None or not self.voiceprint_path.is_file():
            return
        try:
            data = json.loads(self.voiceprint_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(data, dict):
            return
        raw_vec = data.get("embedding")
        if not isinstance(raw_vec, list) or len(raw_vec) < 8:
            return
        vec = l2_normalize(np.asarray(raw_vec, dtype=np.float32))
        if vec is None:
            return
        self._owner_embedding = vec
        self._owner_meta = {
            "dim": int(vec.size),
            "model_name": str(data.get("model_name") or ""),
            "enrolled_at": data.get("enrolled_at"),
            "sample_count": int(data.get("sample_count") or 1),
            "duration_s": float(data.get("duration_s") or 0.0),
        }

    def _emit_event(self, kind: str, **fields: Any) -> None:
        if self._on_event is None:
            return
        event = {
            "kind": kind,
            "ts": round(time.time(), 3),
            **fields,
        }
        try:
            self._on_event(event)
        except Exception:
            pass

    def warm_speaker_model(self) -> bool:
        try:
            if hasattr(self.extractor, "warm"):
                return bool(self.extractor.warm())
            return bool(getattr(self.extractor, "ready", False))
        except Exception:
            return False

    def start_loopback(self) -> bool:
        with self._lock:
            if not self.aec_enabled:
                return False
        try:
            return bool(self.loopback.start())
        except Exception:
            return False

    def stop_loopback(self) -> None:
        try:
            self.loopback.stop()
        except Exception:
            pass

    def reset_stream_state(self) -> None:
        with self._lock:
            self.aec.reset()
            self.ns.reset()
            self.reset_live_gate()

    def reset_live_gate(self) -> None:
        with self._lock:
            self._live_gate_state = "idle"
            self._live_pending_pcm.clear()
            self._live_sliding_f32.clear()
            self._live_sliding_len = 0
            self._live_samples_since_verify = 0
            self._live_silence_samples = 0
            self._live_blocked_burst_counted = False
            self._live_forwarded_any_owner_audio = False

    def live_gate_forwarded_owner_audio(self) -> bool:
        with self._lock:
            return bool(self._live_forwarded_any_owner_audio)

    def update_config(
        self,
        *,
        aec_enabled: Optional[bool] = None,
        ns_enabled: Optional[bool] = None,
        voiceprint_enabled: Optional[bool] = None,
        voiceprint_threshold_level: Optional[str] = None,
    ) -> Dict[str, Any]:
        with self._lock:
            if aec_enabled is not None:
                if type(aec_enabled) is not bool:
                    raise ValueError("aec_enabled 必须是布尔值")
                if aec_enabled != self.aec_enabled:
                    self.aec_enabled = aec_enabled
                    if not aec_enabled:
                        self.stop_loopback()
                        self.aec.reset()
            if ns_enabled is not None:
                if type(ns_enabled) is not bool:
                    raise ValueError("ns_enabled 必须是布尔值")
                if ns_enabled != self.ns_enabled:
                    self.ns_enabled = ns_enabled
                    if not ns_enabled:
                        self.ns.reset()
            if voiceprint_enabled is not None:
                if type(voiceprint_enabled) is not bool:
                    raise ValueError("voiceprint_enabled 必须是布尔值")
                self.voiceprint_enabled = voiceprint_enabled
                self.reset_live_gate()
            if voiceprint_threshold_level is not None:
                lvl = str(voiceprint_threshold_level).strip().lower()
                if lvl not in VOICEPRINT_THRESHOLDS:
                    raise ValueError(
                        f"不支持的声纹阈值档位：{voiceprint_threshold_level}（可选：strict / balanced / relaxed）"
                    )
                self.voiceprint_threshold_level = lvl
            self._save_config()
            snap = self.snapshot()
        self._emit_event("config_updated", summary="音频净化与声纹门禁配置已更新")
        return snap

    def set_enrollment_state(
        self,
        *,
        active: bool,
        status: str,
        duration_s: float = DEFAULT_ENROLL_DURATION_S,
        elapsed_s: float = 0.0,
        remaining_s: float = 0.0,
        message: str = "",
        emit: bool = True,
    ) -> None:
        with self._lock:
            self._enrollment_state = {
                "active": bool(active),
                "status": str(status),
                "duration_s": round(float(duration_s), 2),
                "elapsed_s": round(max(0.0, float(elapsed_s)), 2),
                "remaining_s": round(max(0.0, float(remaining_s)), 2),
                "message": str(message),
            }
        if emit:
            self._emit_event(
                f"enroll_{status}",
                summary=message or f"声纹录入：{status}",
                enrollment=dict(self._enrollment_state),
            )

    def process_float32(self, samples_f32: np.ndarray) -> np.ndarray:
        """Apply Layer 1 (AEC) + Layer 2 (NS) on 16 kHz mono float32 audio."""
        arr = np.asarray(samples_f32, dtype=np.float32).reshape(-1)
        if arr.size == 0:
            return arr
        with self._lock:
            do_aec = self.aec_enabled
            do_ns = self.ns_enabled

        out = arr
        aec_now_active = False
        if do_aec:
            ref = self.loopback.read_reference(out.size)
            out = self.aec.process(out, ref)
            aec_now_active = self.aec.active
        if do_ns:
            out = self.ns.process(out)

        emit_aec_change = False
        with self._lock:
            if aec_now_active != self._last_aec_active_emitted:
                self._last_aec_active_emitted = aec_now_active
                emit_aec_change = True
        if emit_aec_change:
            self._emit_event(
                "aec_state_changed",
                aec_active=aec_now_active,
                aec_erle_db=self.aec.erle_db,
                summary=(
                    f"防外放串麦活跃中（抑制约 {self.aec.erle_db:.1f} dB）"
                    if aec_now_active
                    else "外放回声抑制待命"
                ),
            )
        return out

    def process_pcm_s16le(self, pcm_bytes: bytes) -> bytes:
        if not pcm_bytes:
            return b""
        with self._lock:
            if not self.aec_enabled and not self.ns_enabled:
                return pcm_bytes
        cleaned = self.process_float32(pcm_s16le_to_float32(pcm_bytes))
        return float32_to_pcm_s16le(cleaned)

    def _split_enrollment_segments(
        self,
        audio_f32: np.ndarray,
        sample_rate: int = PURIFIER_SAMPLE_RATE,
    ) -> List[np.ndarray]:
        """Extract voiced segments (or 3 overlapping windows) from an enrollment recording."""
        arr = np.asarray(audio_f32, dtype=np.float32).reshape(-1)
        if sample_rate != PURIFIER_SAMPLE_RATE:
            arr = _resample_linear(arr, sample_rate, PURIFIER_SAMPLE_RATE)
        min_seg = int(PURIFIER_SAMPLE_RATE * 0.5)
        if arr.size < min_seg:
            return []

        # Energy-based voice activity segmentation (32 ms frames)
        hop = PURIFIER_FRAME_SAMPLES
        n_frames = arr.size // hop
        frame_rms = np.array(
            [float(np.sqrt(np.mean(arr[i * hop : (i + 1) * hop] ** 2))) for i in range(n_frames)],
            dtype=np.float32,
        )
        if frame_rms.size == 0 or float(np.max(frame_rms)) < 0.008:
            return []

        thresh = max(0.010, float(np.percentile(frame_rms, 75)) * 0.25)
        active_frames = [arr[i * hop : (i + 1) * hop] for i in range(n_frames) if frame_rms[i] >= thresh]
        voiced = np.concatenate(active_frames) if active_frames else arr
        if voiced.size < min_seg:
            voiced = arr

        # Slice into up to 3 balanced segments (~1.5-2.5s each) for robust average embedding
        if voiced.size >= PURIFIER_SAMPLE_RATE * 2:
            n_parts = 3 if voiced.size >= int(PURIFIER_SAMPLE_RATE * 2.4) else 2
            seg_len = voiced.size // n_parts
            return [voiced[i * seg_len : (i + 1) * seg_len] for i in range(n_parts)]
        return [voiced]

    def enroll_from_audio(
        self,
        audio_f32: np.ndarray,
        *,
        sample_rate: int = PURIFIER_SAMPLE_RATE,
        segments: Optional[List[np.ndarray]] = None,
    ) -> Dict[str, Any]:
        """Enroll owner voiceprint from PCM float32 audio (or explicit segment list), persist locally & auto-enable."""
        if not self.warm_speaker_model():
            err = getattr(self.extractor, "error", "") or "本地声纹模型未就绪，无法录入声纹。"
            self.set_enrollment_state(active=False, status="failed", message=err)
            return {"ok": False, "error": err, "audio_purifier": self.snapshot()}

        if segments is not None:
            seg_list = [np.asarray(s, dtype=np.float32).reshape(-1) for s in segments if np.asarray(s).size > 0]
            total_dur = sum(s.size for s in seg_list) / float(max(1, sample_rate))
        else:
            arr = np.asarray(audio_f32, dtype=np.float32).reshape(-1)
            total_dur = arr.size / float(max(1, sample_rate))
            seg_list = self._split_enrollment_segments(arr, sample_rate=sample_rate)

        if not seg_list:
            err = "未检测到足够清晰的人声（请靠近麦克风自然说出 3 句话）。"
            self.set_enrollment_state(active=False, status="failed", message=err)
            return {"ok": False, "error": err, "audio_purifier": self.snapshot()}

        embeddings: List[np.ndarray] = []
        for seg in seg_list:
            emb = self.extractor.extract_embedding(seg, sample_rate)
            if emb is not None:
                embeddings.append(emb)

        if not embeddings:
            err = "未能从录音中提取有效声纹特征，请提高音量重试。"
            self.set_enrollment_state(active=False, status="failed", message=err)
            return {"ok": False, "error": err, "audio_purifier": self.snapshot()}

        mean_vec = l2_normalize(np.mean(np.stack(embeddings, axis=0), axis=0))
        if mean_vec is None:
            err = "声纹向量归一化失败，请重试。"
            self.set_enrollment_state(active=False, status="failed", message=err)
            return {"ok": False, "error": err, "audio_purifier": self.snapshot()}

        now_ts = round(time.time(), 3)
        model_name = str(getattr(self.extractor, "model_name", DEFAULT_SPEAKER_MODEL_FILENAME))
        meta = {
            "dim": int(mean_vec.size),
            "model_name": model_name,
            "enrolled_at": now_ts,
            "sample_count": len(embeddings),
            "duration_s": round(total_dur, 2),
        }

        with self._lock:
            self._owner_embedding = mean_vec
            self._owner_meta = meta
            # Automatically enable voiceprint gate upon successful enrollment
            self.voiceprint_enabled = True
            self.last_decision = "enrolled"
            self.reset_live_gate()
            self._save_config()
            if self.voiceprint_path is not None:
                _atomic_write_json(
                    self.voiceprint_path,
                    {
                        "version": 1,
                        **meta,
                        "local_only": True,
                        "embedding": [round(float(v), 7) for v in mean_vec.tolist()],
                    },
                )

        msg = f"主人声纹录入完成（{len(embeddings)} 段特征 · {mean_vec.size} 维），声纹门禁已自动开启。"
        self.set_enrollment_state(
            active=False,
            status="completed",
            duration_s=total_dur,
            elapsed_s=total_dur,
            remaining_s=0.0,
            message=msg,
        )
        return {"ok": True, "message": msg, "audio_purifier": self.snapshot()}

    def clear_voiceprint(self) -> Dict[str, Any]:
        """Remove local owner voiceprint file & disable speaker gate."""
        with self._lock:
            self._owner_embedding = None
            self._owner_meta = {}
            self.voiceprint_enabled = False
            self.last_similarity = None
            self.last_decision = "cleared"
            self.reset_live_gate()
            self._save_config()
            if self.voiceprint_path is not None and self.voiceprint_path.exists():
                try:
                    self.voiceprint_path.unlink()
                except OSError:
                    pass
            self._enrollment_state = {
                "active": False,
                "status": "idle",
                "duration_s": DEFAULT_ENROLL_DURATION_S,
                "elapsed_s": 0.0,
                "remaining_s": 0.0,
                "message": "已清除本地主人声纹，默认放行所有语音。",
            }
            snap = self.snapshot()
        self._emit_event("voiceprint_cleared", summary="已清除本地主人声纹（未录入时默认放行）")
        return {"ok": True, "message": "已清除本地主人声纹", "audio_purifier": snap}

    def verify_utterance(
        self,
        audio_f32: np.ndarray,
        *,
        sample_rate: int = PURIFIER_SAMPLE_RATE,
        source: str = "local_dual_brain",
        count_stats: bool = True,
    ) -> VoiceprintCheckResult:
        """Verify whether `audio_f32` matches the locally enrolled owner voiceprint."""
        with self._lock:
            enabled = self.voiceprint_enabled
            owner = self._owner_embedding
            thresh = self.voiceprint_threshold

        if owner is None:
            return VoiceprintCheckResult(True, None, thresh, "bypassed_unenrolled", 0.0)
        if not enabled:
            return VoiceprintCheckResult(True, None, thresh, "bypassed_disabled", 0.0)

        arr = np.asarray(audio_f32, dtype=np.float32).reshape(-1)
        if arr.size < int(sample_rate * 0.30):
            return VoiceprintCheckResult(True, None, thresh, "too_short_bypass", 0.0)

        t0 = time.perf_counter()
        if not self.warm_speaker_model():
            return VoiceprintCheckResult(True, None, thresh, "model_unavailable_bypass", 0.0)
        emb = self.extractor.extract_embedding(arr, sample_rate)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        if emb is None:
            return VoiceprintCheckResult(True, None, thresh, "extract_failed_bypass", elapsed_ms)

        sim = cosine_similarity(emb, owner)
        allowed = sim >= thresh
        reason = "owner_verified" if allowed else "non_owner_rejected"

        with self._lock:
            self.last_similarity = sim
            self.last_verify_ms = elapsed_ms
            self.last_decision = reason
            if count_stats:
                if allowed:
                    self.verified_owner_count += 1
                else:
                    self.blocked_non_owner_count += 1

        if not allowed and count_stats:
            self._emit_event(
                "non_owner_blocked",
                source=source,
                similarity=round(sim, 3),
                threshold=round(thresh, 3),
                blocked_non_owner_count=self.blocked_non_owner_count,
                summary=f"声纹门禁已拦截非主人语音（相似度 {sim:.2f} < 阈值 {thresh:.2f}）",
            )
        return VoiceprintCheckResult(allowed, sim, thresh, reason, elapsed_ms)

    def filter_live_pcm_s16le(self, pcm_bytes: bytes) -> Tuple[bytes, Dict[str, Any]]:
        """Purify (AEC+NS) and run sliding-window owner voiceprint gating before Gemini Live uplink.

        Returns `(pcm_to_send_bytes, meta)`. When non-owner speech is detected, returns `b""`
        so non-owner audio is muted/blocked and never pushed to the Gemini Live WebSocket.
        """
        if not pcm_bytes:
            return b"", {"decision": "empty", "blocked": False}

        # Always run Layer 1 (AEC) + Layer 2 (NS) first
        cleaned_f32 = self.process_float32(pcm_s16le_to_float32(pcm_bytes))
        cleaned_pcm = float32_to_pcm_s16le(cleaned_f32)

        with self._lock:
            gate_active = bool(self.voiceprint_enabled and self._owner_embedding is not None)
            thresh = self.voiceprint_threshold

        if not gate_active:
            with self._lock:
                self._live_forwarded_any_owner_audio = True
            return cleaned_pcm, {"decision": "bypassed", "blocked": False}

        rms = float(np.sqrt(np.mean(cleaned_f32 * cleaned_f32))) if cleaned_f32.size > 0 else 0.0
        is_speech_chunk = rms >= self._live_gate_speech_rms

        verify_audio: Optional[np.ndarray] = None
        should_emit_block = False

        with self._lock:
            if not is_speech_chunk:
                self._live_silence_samples += cleaned_f32.size
                if self._live_silence_samples >= self._live_gate_silence_reset_samples:
                    # Speech burst ended; reset gate back to idle for the next speaker
                    self._live_gate_state = "idle"
                    self._live_pending_pcm.clear()
                    self._live_sliding_f32.clear()
                    self._live_sliding_len = 0
                    self._live_samples_since_verify = 0
                    self._live_blocked_burst_counted = False
                    return b"", {"decision": "silence_idle", "blocked": False}

                if self._live_gate_state == "owner_open":
                    self._live_forwarded_any_owner_audio = True
                    return cleaned_pcm, {"decision": "owner_tail", "blocked": False}
                if self._live_gate_state == "buffering":
                    self._live_pending_pcm.extend(cleaned_pcm)
                    return b"", {"decision": "buffering", "blocked": False}
                return b"", {"decision": "muted_silence", "blocked": self._live_gate_state == "non_owner_muted"}

            # Active speech chunk
            self._live_silence_samples = 0
            self._live_sliding_f32.append(cleaned_f32)
            self._live_sliding_len += cleaned_f32.size
            while self._live_sliding_len > self._live_gate_window_samples and len(self._live_sliding_f32) > 1:
                dropped = self._live_sliding_f32.popleft()
                self._live_sliding_len -= dropped.size

            if self._live_gate_state == "idle":
                self._live_gate_state = "buffering"
                self._live_pending_pcm.clear()
                self._live_samples_since_verify = 0
                self._live_blocked_burst_counted = False

            if self._live_gate_state == "buffering":
                self._live_pending_pcm.extend(cleaned_pcm)
                self._live_samples_since_verify += cleaned_f32.size
                if self._live_sliding_len >= self._live_gate_min_verify_samples:
                    verify_audio = np.concatenate(list(self._live_sliding_f32))
                    self._live_samples_since_verify = 0
                else:
                    return b"", {"decision": "buffering", "blocked": False}
            else:
                self._live_samples_since_verify += cleaned_f32.size
                if (
                    self._live_sliding_len >= self._live_gate_min_verify_samples
                    and self._live_samples_since_verify >= self._live_gate_reverify_step
                ):
                    verify_audio = np.concatenate(list(self._live_sliding_f32))
                    self._live_samples_since_verify = 0

        # Run sliding-window speaker verification outside lock
        check_res: Optional[VoiceprintCheckResult] = None
        if verify_audio is not None:
            check_res = self.verify_utterance(
                verify_audio,
                source="gemini_live",
                count_stats=False,
            )

        with self._lock:
            if check_res is not None:
                if check_res.allowed:
                    self._live_gate_state = "owner_open"
                    self._live_blocked_burst_counted = False
                    if check_res.reason == "owner_verified":
                        self.verified_owner_count += 1
                    flushed = bytes(self._live_pending_pcm)
                    self._live_pending_pcm.clear()
                    out_bytes = flushed if flushed else cleaned_pcm
                    self._live_forwarded_any_owner_audio = True
                    return out_bytes, {
                        "decision": "owner_verified",
                        "blocked": False,
                        "similarity": check_res.similarity,
                        "threshold": thresh,
                    }
                else:
                    self._live_gate_state = "non_owner_muted"
                    self._live_pending_pcm.clear()
                    if not self._live_blocked_burst_counted:
                        self._live_blocked_burst_counted = True
                        self.blocked_non_owner_count += 1
                        should_emit_block = True
                    block_sim = check_res.similarity
                    block_cnt = self.blocked_non_owner_count
            elif self._live_gate_state == "owner_open":
                self._live_forwarded_any_owner_audio = True
                return cleaned_pcm, {"decision": "owner_open", "blocked": False}
            else:
                return b"", {"decision": "non_owner_muted", "blocked": True}

        if should_emit_block:
            sim_val = 0.0 if block_sim is None else float(block_sim)
            self._emit_event(
                "non_owner_blocked",
                source="gemini_live",
                similarity=round(sim_val, 3),
                threshold=round(thresh, 3),
                blocked_non_owner_count=block_cnt,
                summary=f"Gemini Live 声纹门禁已静音拦截非主人语音（相似度 {sim_val:.2f} < 阈值 {thresh:.2f}）",
            )
        return b"", {
            "decision": "non_owner_muted",
            "blocked": True,
            "similarity": None if check_res is None else check_res.similarity,
            "threshold": thresh,
        }

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            aec_stats = self.aec.stats()
            ns_stats = self.ns.stats()
            enrolled = self._owner_embedding is not None
            model_available = bool(getattr(self.extractor, "model_available", getattr(self.extractor, "ready", False)))
            model_ready = bool(getattr(self.extractor, "ready", False))
            model_name = str(getattr(self.extractor, "model_name", DEFAULT_SPEAKER_MODEL_FILENAME))
            model_error = str(getattr(self.extractor, "error", ""))
            return {
                "version": AUDIO_PURIFIER_VERSION,
                "cpu_only": True,
                "uses_vram": False,
                "aec_enabled": bool(self.aec_enabled),
                "ns_enabled": bool(self.ns_enabled),
                "voiceprint_enabled": bool(self.voiceprint_enabled),
                "voiceprint_active": bool(self.voiceprint_enabled and enrolled),
                "voiceprint_enrolled": enrolled,
                "voiceprint_threshold_level": self.voiceprint_threshold_level,
                "voiceprint_threshold": round(self.voiceprint_threshold, 3),
                "supported_threshold_levels": {k: v for k, v in VOICEPRINT_THRESHOLDS.items()},
                "voiceprint_dim": int(self._owner_meta.get("dim", 0)) if enrolled else 0,
                "voiceprint_enrolled_at": self._owner_meta.get("enrolled_at") if enrolled else None,
                "voiceprint_sample_count": int(self._owner_meta.get("sample_count", 0)) if enrolled else 0,
                "voiceprint_duration_s": float(self._owner_meta.get("duration_s", 0.0)) if enrolled else 0.0,
                "model_available": model_available,
                "model_ready": model_ready,
                "model_name": model_name,
                "model_error": model_error,
                "loopback_available": bool(self.loopback.available),
                "loopback_running": bool(self.loopback.running),
                "loopback_backend": str(self.loopback.backend_name),
                "loopback_error": str(self.loopback.last_error),
                **aec_stats,
                **ns_stats,
                "blocked_non_owner_count": int(self.blocked_non_owner_count),
                "verified_owner_count": int(self.verified_owner_count),
                "last_similarity": None if self.last_similarity is None else round(float(self.last_similarity), 4),
                "last_decision": self.last_decision,
                "last_verify_ms": round(float(self.last_verify_ms), 2),
                "enrollment": dict(self._enrollment_state),
                "local_only_notice": LOCAL_ONLY_PRIVACY_NOTICE,
                "voiceprint_uploaded_to_cloud": False,
            }

    def shutdown(self) -> None:
        self.stop_loopback()
