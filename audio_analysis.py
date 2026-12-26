"""Real-time PCM audio analysis (RMS, 3-band spectral energy, F0 pitch).

Used for both 16 kHz microphone input and 24 kHz Breeze TTS playback PCM.
Never fabricates energy for silent inputs.
"""

from __future__ import annotations

import math
from typing import Dict

import numpy as np


def analyze_pcm_float32(samples: np.ndarray, sample_rate: int) -> Dict[str, float]:
    """Compute real RMS, normalized level, 3-band FFT energies, and F0 pitch (Hz).

    Returns strictly zero metrics for empty or near-silent buffers.
    """
    if samples.size == 0:
        return {
            "rms": 0.0,
            "level": 0.0,
            "db": -96.0,
            "low": 0.0,
            "mid": 0.0,
            "high": 0.0,
            "pitch_hz": 0.0,
            "pitch_norm": 0.0,
            "voiced": 0.0,
        }

    x = np.asarray(samples, dtype=np.float32)
    # Remove DC offset so steady bias never registers as audio energy.
    x = x - float(np.mean(x))
    rms = float(np.sqrt(np.mean(x * x)))

    if rms < 1e-4:
        return {
            "rms": 0.0,
            "level": 0.0,
            "db": -96.0,
            "low": 0.0,
            "mid": 0.0,
            "high": 0.0,
            "pitch_hz": 0.0,
            "pitch_norm": 0.0,
            "voiced": 0.0,
        }

    db = max(-96.0, 20.0 * math.log10(max(rms, 1e-6)))
    # Smooth perceptual level mapping in [0, 1]
    level = min(1.0, max(0.0, rms * 3.6))

    # 3-band spectral energy via Hann-windowed rFFT
    n = x.size
    window = np.hanning(n).astype(np.float32) if n >= 8 else np.ones(n, dtype=np.float32)
    spec = np.abs(np.fft.rfft(x * window)) / max(n * 0.5, 1.0)
    freqs = np.fft.rfftfreq(n, d=1.0 / float(sample_rate))

    def band_energy(lo: float, hi: float, gain: float) -> float:
        mask = (freqs >= lo) & (freqs < hi)
        if not np.any(mask):
            return 0.0
        val = float(np.sqrt(np.mean(spec[mask] * spec[mask])))
        return min(1.0, max(0.0, val * gain))

    low = band_energy(70.0, 320.0, 12.0)
    mid = band_energy(320.0, 2200.0, 18.0)
    high = band_energy(2200.0, min(8000.0, sample_rate * 0.48), 28.0)

    # Lightweight autocorrelation F0 pitch estimation (human voice 75..450 Hz)
    pitch_hz = 0.0
    pitch_norm = 0.0
    voiced = 0.0
    if rms >= 0.008 and n >= int(sample_rate / 75):
        min_lag = max(1, int(sample_rate / 450.0))
        max_lag = min(n - 2, int(sample_rate / 75.0))
        if max_lag > min_lag + 2:
            # FFT-based autocorrelation for fast O(N log N) execution
            fft_len = 1 << (2 * n - 1).bit_length()
            xf = np.fft.rfft(x, n=fft_len)
            ac = np.fft.irfft(xf * np.conj(xf), n=fft_len)[: max_lag + 1]
            r0 = float(ac[0])
            if r0 > 1e-8:
                segment = ac[min_lag : max_lag + 1] / r0
                best_idx = int(np.argmax(segment))
                peak = float(segment[best_idx])
                if peak >= 0.42:
                    lag = min_lag + best_idx
                    # Parabolic refinement around peak
                    if 0 < best_idx < segment.size - 1:
                        y0, y1, y2 = (
                            float(segment[best_idx - 1]),
                            float(segment[best_idx]),
                            float(segment[best_idx + 1]),
                        )
                        denom = (y0 - 2.0 * y1 + y2)
                        if abs(denom) > 1e-7:
                            lag = lag + 0.5 * (y0 - y2) / denom
                    if lag > 0:
                        pitch_hz = float(sample_rate / lag)
                        # Normalize 85..340 Hz into [0, 1]
                        pitch_norm = min(1.0, max(0.0, (pitch_hz - 85.0) / (340.0 - 85.0)))
                        voiced = min(1.0, max(0.0, (peak - 0.35) / 0.55))

    return {
        "rms": round(rms, 5),
        "level": round(level, 4),
        "db": round(db, 1),
        "low": round(low, 4),
        "mid": round(mid, 4),
        "high": round(high, 4),
        "pitch_hz": round(pitch_hz, 1),
        "pitch_norm": round(pitch_norm, 4),
        "voiced": round(voiced, 4),
    }


def analyze_pcm_int16(pcm_bytes: bytes, sample_rate: int) -> Dict[str, float]:
    """Analyze signed 16-bit little-endian mono PCM bytes."""
    even = len(pcm_bytes) & ~1
    if even == 0:
        return analyze_pcm_float32(np.empty(0, dtype=np.float32), sample_rate)
    arr = np.frombuffer(pcm_bytes[:even], dtype="<i2").astype(np.float32) / 32768.0
    return analyze_pcm_float32(arr, sample_rate)
