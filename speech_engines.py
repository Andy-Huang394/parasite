"""Pluggable ASR & TTS engine contracts and concrete local adapters.

Provides clean typed interfaces (mirroring future Tauri 2 / Rust traits) while
keeping local CPU Qwen3-ASR-0.6B and local Breeze TTS 2 (locked saved voice_id)
as the defaults with zero regression.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, Optional, Protocol, runtime_checkable

from breeze_client import (
    BREEZE_BASE_URL,
    BREEZE_SAMPLE_RATE,
    check_health,
    list_voices,
    stream_speech_pcm,
    validate_preset_voice,
)
from chat_backends import AbortToken
from qwen3_asr import Qwen3OfflineASR


@dataclass(frozen=True)
class ASREngineConfig:
    engine: str = "qwen3_asr"
    provider: str = "cpu"
    model_id: str = ""
    num_threads: int = 4

    def to_dict(self) -> Dict[str, Any]:
        return {
            "engine": self.engine,
            "provider": self.provider,
            "model_id": self.model_id,
            "num_threads": self.num_threads,
        }


@dataclass(frozen=True)
class TTSEngineConfig:
    engine: str = "breeze"
    base_url: str = BREEZE_BASE_URL
    sample_rate: int = BREEZE_SAMPLE_RATE
    parallel_slots: int = 1
    voice_lock_enforced: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return {
            "engine": self.engine,
            "base_url": self.base_url,
            "sample_rate": self.sample_rate,
            "parallel_slots": self.parallel_slots,
            "voice_lock_enforced": self.voice_lock_enforced,
        }


@runtime_checkable
class ASREngine(Protocol):
    """Minimal offline ASR engine contract."""

    def transcribe(self, audio_input: Any) -> str: ...


@runtime_checkable
class TTSEngine(Protocol):
    """Minimal streaming TTS engine contract with abort support."""

    engine_id: str
    sample_rate: int

    def check_health(self) -> Dict[str, Any]: ...

    def list_voices(self) -> Dict[str, Any]: ...

    def validate_preset_voice(
        self,
        preset: Dict[str, Any],
        *,
        voices_res: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]: ...

    def stream_speech_pcm(
        self,
        text: str,
        preset: Dict[str, Any],
        *,
        alive: Callable[[], bool] = lambda: True,
        abort_token: Optional[AbortToken] = None,
        skip_voice_check: bool = False,
        on_request_built: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> Iterator[bytes]: ...

    def snapshot(self) -> Dict[str, Any]: ...


class Qwen3ASREngineAdapter:
    """Adapter exposing Qwen3OfflineASR through the pluggable ASREngine contract."""

    engine_id = "qwen3_asr"

    def __init__(self, inner: Optional[Qwen3OfflineASR] = None):
        self.inner = inner or Qwen3OfflineASR()
        self.model_id = self.inner.model_id
        self.provider = self.inner.provider
        self.num_threads = self.inner.num_threads

    def load_model(self) -> None:
        self.inner.load_model()

    def warmup_inference(self, duration_s: Optional[float] = None) -> float:
        return self.inner.warmup_inference(duration_s=duration_s)

    def warm(self, *, run_dummy_inference: bool = True) -> None:
        self.inner.warm(run_dummy_inference=run_dummy_inference)

    @property
    def warmed_up(self) -> bool:
        return bool(getattr(self.inner, "warmed_up", False))

    @property
    def warmup_ms(self) -> Optional[float]:
        return getattr(self.inner, "warmup_ms", None)

    def transcribe(self, audio_input: Any) -> str:
        return self.inner.transcribe(audio_input)

    def snapshot(
        self,
        *,
        ready: bool = False,
        error: Optional[str] = None,
        warmed_up: Optional[bool] = None,
        warmup_ms: Optional[float] = None,
    ) -> Dict[str, Any]:
        cfg = ASREngineConfig(
            engine=self.engine_id,
            provider=self.provider,
            model_id=self.model_id,
            num_threads=self.num_threads,
        )
        return {
            **cfg.to_dict(),
            "ready": bool(ready),
            "warmed_up": bool(self.warmed_up if warmed_up is None else warmed_up),
            "warmup_ms": self.warmup_ms if warmup_ms is None else warmup_ms,
            "error": error,
        }


class BreezeTTSEngineAdapter:
    """Adapter exposing local Breeze TTS 2 HTTP API through the pluggable TTSEngine contract."""

    engine_id = "breeze"
    sample_rate = BREEZE_SAMPLE_RATE

    def __init__(self, base_url: str = BREEZE_BASE_URL, *, parallel_slots: int = 1):
        self.base_url = base_url
        self.parallel_slots = max(1, int(parallel_slots))

    def check_health(self, timeout: float = 0.6) -> Dict[str, Any]:
        return check_health(self.base_url, timeout=timeout)

    def list_voices(self, timeout: float = 1.5) -> Dict[str, Any]:
        return list_voices(self.base_url, timeout=timeout)

    def validate_preset_voice(
        self,
        preset: Dict[str, Any],
        *,
        voices_res: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        return validate_preset_voice(preset, base_url=self.base_url, voices_res=voices_res)

    def stream_speech_pcm(
        self,
        text: str,
        preset: Dict[str, Any],
        *,
        alive: Callable[[], bool] = lambda: True,
        abort_token: Optional[AbortToken] = None,
        skip_voice_check: bool = False,
        on_request_built: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> Iterator[bytes]:
        return stream_speech_pcm(
            text,
            preset,
            alive=alive,
            base_url=self.base_url,
            skip_voice_check=skip_voice_check,
            on_request_built=on_request_built,
            abort_token=abort_token,
        )

    def snapshot(self) -> Dict[str, Any]:
        cfg = TTSEngineConfig(
            engine=self.engine_id,
            base_url=self.base_url,
            sample_rate=self.sample_rate,
            parallel_slots=self.parallel_slots,
            voice_lock_enforced=True,
        )
        return cfg.to_dict()


def describe_asr_engine(
    asr: Any,
    *,
    ready: bool,
    error: Optional[str],
    fallback_model: str,
    fallback_provider: str,
    fallback_threads: int,
    warmed_up: Optional[bool] = None,
    warmup_ms: Optional[float] = None,
) -> Dict[str, Any]:
    """Safely describe any ASR engine or test stub for /api/status."""
    eff_warmed = bool(getattr(asr, "warmed_up", False)) if warmed_up is None else bool(warmed_up)
    eff_ms = getattr(asr, "warmup_ms", None) if warmup_ms is None else warmup_ms
    if isinstance(asr, Qwen3ASREngineAdapter):
        return asr.snapshot(ready=ready, error=error, warmed_up=eff_warmed, warmup_ms=eff_ms)
    return {
        "engine": getattr(asr, "engine_id", "qwen3_asr"),
        "provider": getattr(asr, "provider", fallback_provider),
        "model_id": getattr(asr, "model_id", fallback_model),
        "num_threads": getattr(asr, "num_threads", fallback_threads),
        "ready": bool(ready),
        "warmed_up": eff_warmed,
        "warmup_ms": eff_ms,
        "error": error,
    }
