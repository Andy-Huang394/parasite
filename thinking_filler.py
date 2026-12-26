"""Dynamic per-voice thinking-wait filler phrase cache for parasite (v13).

Design guarantees:
- Strictly tied to the user's current active preset voice_id from presets.json;
  never hardcodes or overwrites presets.json.
- In normal production mode (allow_breeze_warm=True), pre-synthesizes 4 short natural
  Chinese filler phrases via local Breeze only while the app is idle, storing 24 kHz
  s16le PCM into the user's local cache directory (%LOCALAPPDATA%/Orca Voice Companion/thinking-filler-cache).
- Immediately aborts any background warming HTTP request if a real turn / audition /
  recording starts so single-slot Breeze (--parallel 1) is never blocked.
- In isolated test / --offline-breeze mode (allow_breeze_warm=False), NEVER contacts
  real Breeze; tests may seed synthetic cached PCM directly in memory or an isolated dir.
- Runtime playback reads directly from cached PCM (0 ms, zero Breeze requests).
- Toggle state (enabled, default True) & delay_s (default 2.2s) persist to local
  thinking-filler.json (separate from presets.json).
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import random
import re
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from breeze_client import (
    BREEZE_BASE_URL,
    BREEZE_SAMPLE_RATE,
    stream_speech_pcm,
    validate_preset_voice,
)
from chat_backends import AbortToken

INTENT_GENERAL = "general_think"
INTENT_SEARCH = "search_research"
INTENT_VISUAL = "visual_draw"
INTENT_CODE = "code_build"

# Intent-bucketed natural Mandarin transition phrases (4 buckets, 1 crisp clip per bucket in default
# pool so per-voice disk caching stays lightweight on single-slot Breeze and backward-compatible).
INTENT_FILLER_BUCKETS: Dict[str, Tuple[str, ...]] = {
    INTENT_GENERAL: ("嗯，让我想想。",),
    INTENT_SEARCH: ("稍等，我帮你查查。",),
    INTENT_VISUAL: ("好，我这就开始画。",),
    INTENT_CODE: ("收到，我先看看代码。",),
}

DEFAULT_FILLER_PHRASES: Tuple[str, ...] = (
    "嗯，让我想想。",
    "稍等，我帮你查查。",
    "好，我这就开始画。",
    "收到，我先看看代码。",
)

_INTENT_VISUAL_RE = re.compile(
    r"(?:画图|画个|画一|绘制|做页面|做个页面|做网页|生成页面|网页|界面|海报|图表|流程图|架构图|"
    r"可视化|动画|渲染|原型|设计图|圣诞树|\bui\b|\bsvg\b|\bhtml\b|\bcanvas\b|mermaid)",
    re.I,
)
_INTENT_CODE_RE = re.compile(
    r"(?:代码|写个|改一下|修改|修复|重构|函数|脚本|接口|模块|编译|构建|单测|测试|报错|bug|debug|"
    r"\bgit\b|python|javascript|typescript|\brust\b|\bsql\b|部署|实现|优化|加个功能|写一个)",
    re.I,
)
_INTENT_SEARCH_RE = re.compile(
    r"(?:查一下|查查|查资料|搜索|调研|检索|对比|看看文档|查新闻|天气|最新|价格|版本|了解一下|帮我找|翻一下|查询|看看现在)",
    re.I,
)


def classify_filler_intent(user_text: str) -> str:
    """Classify a user request into one of the 4 transition filler intent buckets (<1ms, zero LLM)."""
    text = (user_text or "").strip()
    if not text:
        return INTENT_GENERAL
    if _INTENT_VISUAL_RE.search(text):
        return INTENT_VISUAL
    if _INTENT_CODE_RE.search(text):
        return INTENT_CODE
    if _INTENT_SEARCH_RE.search(text):
        return INTENT_SEARCH
    return INTENT_GENERAL

DEFAULT_FILLER_DELAY_S = 2.2
MIN_FILLER_DELAY_S = 0.05
MAX_FILLER_DELAY_S = 15.0

# 24 kHz mono s16le PCM sanity bounds (80 ms .. 10 s)
MIN_PCM_BYTES = int(BREEZE_SAMPLE_RATE * 2 * 0.08)
MAX_PCM_BYTES = int(BREEZE_SAMPLE_RATE * 2 * 10.0)
SAFE_VOICE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def local_filler_cache_dir() -> Optional[Path]:
    root = os.environ.get("LOCALAPPDATA")
    return (Path(root) / "Orca Voice Companion" / "thinking-filler-cache") if root else None


def local_filler_config_path() -> Optional[Path]:
    root = os.environ.get("LOCALAPPDATA")
    return (Path(root) / "Orca Voice Companion" / "thinking-filler.json") if root else None


def _env_default_delay_s() -> float:
    raw = os.environ.get("PARASITE_FILLER_DELAY_S", "").strip()
    if raw:
        try:
            v = float(raw)
            if MIN_FILLER_DELAY_S <= v <= MAX_FILLER_DELAY_S:
                return round(v, 3)
        except ValueError:
            pass
    return DEFAULT_FILLER_DELAY_S


def _phrase_key(voice_id: str, idx: int, phrase: str) -> str:
    digest = hashlib.sha256(f"{voice_id}|{phrase}".encode("utf-8")).hexdigest()[:10]
    return f"phrase_{idx}_{digest}.pcm"


class ThinkingFillerManager:
    """Thread-safe local PCM cache & idle pre-synthesizer for thinking wait fillers."""

    def __init__(
        self,
        *,
        breeze_base_url: str = BREEZE_BASE_URL,
        cache_dir: Optional[Path] = None,
        config_path: Optional[Path] = None,
        allow_breeze_warm: bool = True,
        phrases: Sequence[str] = DEFAULT_FILLER_PHRASES,
        default_delay_s: Optional[float] = None,
        is_idle_fn: Optional[Callable[[], bool]] = None,
        get_active_preset_fn: Optional[Callable[[], Dict[str, Any]]] = None,
        on_status_changed: Optional[Callable[[Dict[str, Any]], None]] = None,
    ):
        self.breeze_base_url = breeze_base_url
        self.cache_dir: Optional[Path] = Path(cache_dir) if cache_dir is not None else None
        self.config_path: Optional[Path] = Path(config_path) if config_path is not None else None
        self.allow_breeze_warm = bool(allow_breeze_warm)
        self.phrases: Tuple[str, ...] = tuple(str(p).strip() for p in phrases if str(p).strip()) or DEFAULT_FILLER_PHRASES
        self._bucket_indices: Dict[str, List[int]] = self._build_bucket_indices()
        self._is_idle_fn = is_idle_fn or (lambda: True)
        self._get_active_preset_fn = get_active_preset_fn
        self._on_status_changed = on_status_changed

        self._lock = threading.RLock()
        self._enabled: bool = True
        self._delay_s: float = round(
            float(default_delay_s) if default_delay_s is not None else _env_default_delay_s(),
            3,
        )
        self._mem_cache: Dict[str, Dict[int, bytes]] = {}
        self._last_phrase_idx: Optional[int] = None
        self._played_count: int = 0
        self._interrupted_count: int = 0
        self._last_phrase: str = ""
        self._last_intent: str = INTENT_GENERAL
        self._last_error: str = ""
        self._warming: bool = False
        self._warm_voice_id: str = ""
        self._warm_abort: Optional[AbortToken] = None
        self._warm_generation: int = 0
        self._disk_loaded_count: int = 0
        self._breeze_warm_requests: int = 0
        self._breeze_warm_yields: int = 0
        self._resume_needed: bool = False
        self._warm_idle_evt = threading.Event()
        self._warm_idle_evt.set()
        self._shutdown = threading.Event()
        self._warm_trigger = threading.Event()
        self._target_preset: Optional[Dict[str, Any]] = None

        self._load_config()
        # Immediately preload any persisted disk cache for active voice (0 Breeze calls)
        init_vid = self._active_voice_id()
        if init_vid:
            with self._lock:
                self._ensure_loaded_from_disk_locked(init_vid)

        self._warm_thread: Optional[threading.Thread] = None
        if self.allow_breeze_warm:
            self._warm_thread = threading.Thread(
                target=self._warm_loop,
                name="thinking-filler-warm",
                daemon=True,
            )
            self._warm_thread.start()

    def _load_config(self) -> None:
        if self.config_path is None:
            return
        try:
            if self.config_path.is_file():
                data = json.loads(self.config_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    if isinstance(data.get("enabled"), bool):
                        self._enabled = data["enabled"]
                    raw_delay = data.get("delay_s")
                    if isinstance(raw_delay, (int, float)) and not isinstance(raw_delay, bool):
                        v = float(raw_delay)
                        if MIN_FILLER_DELAY_S <= v <= MAX_FILLER_DELAY_S:
                            self._delay_s = round(v, 3)
        except (OSError, ValueError):
            pass

    def _save_config_locked(self) -> None:
        if self.config_path is None:
            return
        try:
            self.config_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.config_path.with_suffix(".tmp")
            payload = {
                "enabled": self._enabled,
                "delay_s": self._delay_s,
            }
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            tmp.replace(self.config_path)
        except OSError:
            pass

    def _active_voice_id(self, voice_id: Optional[str] = None) -> str:
        if voice_id is not None:
            return str(voice_id).strip()
        if self._get_active_preset_fn is not None:
            try:
                preset = self._get_active_preset_fn() or {}
                return str(preset.get("voice_id") or "").strip()
            except Exception:
                return ""
        with self._lock:
            if self._target_preset:
                return str(self._target_preset.get("voice_id") or "").strip()
        return ""

    def _voice_cache_dir(self, voice_id: str) -> Optional[Path]:
        if self.cache_dir is None or not SAFE_VOICE_ID_RE.fullmatch(voice_id):
            return None
        return self.cache_dir / voice_id

    def _phrase_path(self, voice_id: str, idx: int) -> Optional[Path]:
        vdir = self._voice_cache_dir(voice_id)
        if vdir is None or not (0 <= idx < len(self.phrases)):
            return None
        return vdir / _phrase_key(voice_id, idx, self.phrases[idx])

    def _is_valid_pcm(self, pcm: bytes) -> bool:
        return isinstance(pcm, (bytes, bytearray)) and MIN_PCM_BYTES <= len(pcm) <= MAX_PCM_BYTES and (len(pcm) % 2 == 0)

    def _ensure_loaded_from_disk_locked(self, voice_id: str) -> Dict[int, bytes]:
        bucket = self._mem_cache.setdefault(voice_id, {})
        vdir = self._voice_cache_dir(voice_id)
        if vdir is None or not vdir.is_dir():
            return bucket
        for idx in range(len(self.phrases)):
            if idx in bucket:
                continue
            path = self._phrase_path(voice_id, idx)
            if path is not None and path.is_file():
                try:
                    raw = path.read_bytes()
                    if self._is_valid_pcm(raw):
                        bucket[idx] = raw
                        self._disk_loaded_count += 1
                except OSError:
                    pass
        return bucket

    def _store_cached_pcm(self, voice_id: str, idx: int, pcm: bytes) -> None:
        if not SAFE_VOICE_ID_RE.fullmatch(voice_id) or not (0 <= idx < len(self.phrases)):
            return
        if not self._is_valid_pcm(pcm):
            return
        raw = bytes(pcm)
        with self._lock:
            self._mem_cache.setdefault(voice_id, {})[idx] = raw
        path = self._phrase_path(voice_id, idx)
        if path is not None:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp = path.with_suffix(".pcm.tmp")
                tmp.write_bytes(raw)
                tmp.replace(path)
                manifest_path = path.parent / "manifest.json"
                manifest = {
                    "voice_id": voice_id,
                    "sample_rate": BREEZE_SAMPLE_RATE,
                    "format": "s16le",
                    "phrases": list(self.phrases),
                    "updated_at": round(time.time(), 3),
                }
                mtmp = manifest_path.with_suffix(".json.tmp")
                mtmp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                mtmp.replace(manifest_path)
            except OSError:
                pass

    @property
    def enabled(self) -> bool:
        with self._lock:
            return self._enabled

    @property
    def delay_s(self) -> float:
        with self._lock:
            return self._delay_s

    def configure(
        self,
        *,
        enabled: Optional[bool] = None,
        delay_s: Optional[float] = None,
    ) -> Dict[str, Any]:
        with self._lock:
            if enabled is not None:
                if type(enabled) is not bool:
                    raise ValueError("enabled 必须是布尔值")
                self._enabled = enabled
                if not enabled:
                    self._cancel_warm_locked()
            if delay_s is not None:
                try:
                    val = float(delay_s)
                except (TypeError, ValueError):
                    raise ValueError("delay_s 必须是数字") from None
                if not (MIN_FILLER_DELAY_S <= val <= MAX_FILLER_DELAY_S):
                    raise ValueError(f"delay_s 超出范围 [{MIN_FILLER_DELAY_S}, {MAX_FILLER_DELAY_S}]")
                self._delay_s = round(val, 3)
            self._save_config_locked()
        if self.enabled and self.allow_breeze_warm:
            preset = self._get_active_preset_fn() if self._get_active_preset_fn else None
            if preset:
                self.schedule_warm(preset)
        snap = self.snapshot()
        self._notify_status(snap)
        return snap

    def seed_cached_pcm(self, voice_id: str, pcms: Sequence[bytes]) -> Dict[str, Any]:
        """Seed cached 24kHz s16le PCM phrases directly (used by isolated tests; never calls Breeze)."""
        vid = str(voice_id or "").strip()
        if not SAFE_VOICE_ID_RE.fullmatch(vid):
            raise ValueError(f"非法 voice_id: {vid!r}")
        for idx, pcm in enumerate(pcms[: len(self.phrases)]):
            self._store_cached_pcm(vid, idx, bytes(pcm))
        snap = self.snapshot(voice_id=vid)
        self._notify_status(snap)
        return snap

    def clear_cache(self, voice_id: Optional[str] = None) -> None:
        with self._lock:
            if voice_id is None:
                self._mem_cache.clear()
            else:
                self._mem_cache.pop(str(voice_id).strip(), None)

    def _build_bucket_indices(self) -> Dict[str, List[int]]:
        mapping: Dict[str, List[int]] = {k: [] for k in INTENT_FILLER_BUCKETS}
        for idx, phrase in enumerate(self.phrases):
            matched_bucket = None
            for bkey, bphrases in INTENT_FILLER_BUCKETS.items():
                if phrase in bphrases:
                    matched_bucket = bkey
                    break
            if matched_bucket is not None:
                mapping[matched_bucket].append(idx)
            else:
                mapping[INTENT_GENERAL].append(idx)
        return mapping

    def pick_for_intent(
        self,
        voice_id: Optional[str] = None,
        *,
        intent: Optional[str] = None,
        user_text: str = "",
    ) -> Optional[Dict[str, Any]]:
        """Pick a cached transition clip matched to the user's intent bucket (0 ms, falls back cleanly)."""
        resolved_intent = (
            intent
            if intent in INTENT_FILLER_BUCKETS
            else (classify_filler_intent(user_text) if user_text else None)
        )
        vid = self._active_voice_id(voice_id)
        if not vid:
            return None
        with self._lock:
            if not self._enabled:
                return None
            bucket = self._ensure_loaded_from_disk_locked(vid)
            available = sorted(idx for idx, data in bucket.items() if self._is_valid_pcm(data))
            if not available:
                return None

            bucket_avail: List[int] = []
            if resolved_intent is not None:
                wanted = self._bucket_indices.get(resolved_intent) or []
                bucket_avail = [i for i in wanted if i in available]

            pool = bucket_avail if bucket_avail else available
            candidates = (
                [i for i in pool if i != self._last_phrase_idx]
                if len(pool) >= 2 and self._last_phrase_idx in pool
                else pool
            )
            chosen_idx = random.choice(candidates)
            pcm = bucket[chosen_idx]
            phrase = self.phrases[chosen_idx]
            self._last_phrase_idx = chosen_idx
            self._played_count += 1
            self._last_phrase = phrase
            self._last_intent = resolved_intent or INTENT_GENERAL
        duration_ms = round((len(pcm) / 2.0) * 1000.0 / BREEZE_SAMPLE_RATE, 1)
        return {
            "index": chosen_idx,
            "phrase": phrase,
            "intent": resolved_intent or INTENT_GENERAL,
            "bucket_matched": bool(bucket_avail),
            "voice_id": vid,
            "pcm": pcm,
            "bytes": len(pcm),
            "duration_ms": duration_ms,
        }

    def pick_random_cached(
        self,
        voice_id: Optional[str] = None,
        *,
        intent: Optional[str] = None,
        user_text: str = "",
    ) -> Optional[Dict[str, Any]]:
        """Pick a cached filler clip for the active voice_id (0 ms, intent-aware when provided)."""
        return self.pick_for_intent(voice_id, intent=intent, user_text=user_text)

    def note_interrupted(self) -> None:
        with self._lock:
            self._interrupted_count += 1

    def cancel_warm(self, *, reason: str = "preempted_by_user", wait_timeout: float = 0.0) -> bool:
        """Immediately cancel/yield any in-flight background Breeze warm request to keep Breeze free."""
        with self._lock:
            was_active = self._cancel_warm_locked(reason=reason)
        if was_active and wait_timeout > 0.0:
            self._warm_idle_evt.wait(timeout=max(0.0, float(wait_timeout)))
        return was_active

    def _cancel_warm_locked(self, *, reason: str = "preempted_by_user") -> bool:
        was_active = bool(self._warming or self._warm_abort is not None)
        self._warm_generation += 1
        tok = self._warm_abort
        self._warm_abort = None
        if was_active:
            self._breeze_warm_yields += 1
            if reason == "preempted_by_user":
                self._resume_needed = True
        if tok is not None:
            try:
                tok.cancel(reason=reason)
            except Exception:
                pass
        return was_active

    def resume_warm_if_needed(self, preset: Optional[Dict[str, Any]] = None) -> None:
        """Resume deferred background caching once the user's formal turn has settled and app is idle."""
        if not self.allow_breeze_warm or self._shutdown.is_set():
            return
        with self._lock:
            if not self._enabled or not self._resume_needed:
                return
            self._resume_needed = False
        self.schedule_warm(preset)

    def schedule_warm(self, preset: Optional[Dict[str, Any]] = None) -> None:
        """Request background idle pre-synthesis for the given (or active) preset."""
        if not self.allow_breeze_warm or self._shutdown.is_set():
            return
        if preset is None and self._get_active_preset_fn is not None:
            try:
                preset = self._get_active_preset_fn()
            except Exception:
                preset = None
        if not preset:
            return
        with self._lock:
            self._target_preset = dict(preset)
            if not self._enabled:
                return
            vid = str(preset.get("voice_id") or "").strip()
            if self._warm_voice_id and vid != self._warm_voice_id:
                self._cancel_warm_locked()
        self._warm_trigger.set()

    def _notify_status(self, snap: Optional[Dict[str, Any]] = None) -> None:
        cb = self._on_status_changed
        if cb is None:
            return
        try:
            cb(snap if snap is not None else self.snapshot())
        except Exception:
            pass

    def _wait_interruptible(self, seconds: float, *, expected_gen: Optional[int] = None) -> bool:
        deadline = time.monotonic() + max(0.0, seconds)
        while time.monotonic() < deadline:
            if self._shutdown.is_set():
                return False
            if expected_gen is not None:
                with self._lock:
                    if expected_gen != self._warm_generation or not self._enabled:
                        return False
                if not self._is_idle_fn():
                    return False
            time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
        return not self._shutdown.is_set()

    def _warm_loop(self) -> None:
        # Small initial grace so app startup / ASR warm-up settles cleanly
        if not self._wait_interruptible(0.45):
            return
        while not self._shutdown.is_set():
            self._warm_trigger.wait(timeout=15.0)
            if self._shutdown.is_set():
                break
            self._warm_trigger.clear()

            with self._lock:
                if not self._enabled:
                    continue
                preset = dict(self._target_preset) if self._target_preset else None
                my_gen = self._warm_generation
            if preset is None and self._get_active_preset_fn is not None:
                try:
                    preset = self._get_active_preset_fn()
                except Exception:
                    preset = None
            if not preset:
                continue

            voice_id = str(preset.get("voice_id") or "").strip()
            if not voice_id or not SAFE_VOICE_ID_RE.fullmatch(voice_id):
                continue

            with self._lock:
                bucket = self._ensure_loaded_from_disk_locked(voice_id)
                missing = [i for i in range(len(self.phrases)) if i not in bucket]
            if not missing:
                with self._lock:
                    self._last_error = ""
                    self._resume_needed = False
                continue

            # Wait until bridge is idle before touching local Breeze
            if not self._is_idle_fn():
                with self._lock:
                    self._resume_needed = True
                if self._wait_interruptible(1.2):
                    self._warm_trigger.set()
                continue

            # Verify Breeze is online and voice_id is valid without blocking UI
            try:
                vcheck = validate_preset_voice(preset, base_url=self.breeze_base_url, timeout=1.5)
            except Exception as exc:
                with self._lock:
                    self._last_error = str(exc)
                continue

            if not vcheck.get("valid"):
                with self._lock:
                    self._last_error = str(vcheck.get("message") or vcheck.get("code") or "voice_invalid")
                continue

            # Re-check generation & idle state right after validate_preset_voice so user never loses Breeze slot
            with self._lock:
                if self._shutdown.is_set() or not self._enabled or my_gen != self._warm_generation:
                    self._resume_needed = True
                    continue
                if not self._is_idle_fn():
                    self._breeze_warm_yields += 1
                    self._resume_needed = True
                    continue
                self._warming = True
                self._warm_voice_id = voice_id
                self._last_error = ""
                self._warm_idle_evt.clear()
            self._notify_status()

            try:
                for idx in missing:
                    if self._shutdown.is_set():
                        break
                    with self._lock:
                        if not self._enabled or my_gen != self._warm_generation:
                            self._resume_needed = True
                            break
                        cur_vid = self._active_voice_id()
                        if cur_vid and cur_vid != voice_id:
                            break
                        if idx in self._mem_cache.get(voice_id, {}):
                            continue
                    # Yield immediately if user started recording/speaking/thinking
                    if not self._is_idle_fn():
                        with self._lock:
                            self._breeze_warm_yields += 1
                            self._resume_needed = True
                        break

                    abort_tok = AbortToken(generation=my_gen)
                    with self._lock:
                        if my_gen != self._warm_generation or not self._enabled:
                            self._resume_needed = True
                            break
                        self._warm_abort = abort_tok
                        self._breeze_warm_requests += 1

                    phrase = self.phrases[idx]
                    # Keep the user's exact voice_id and tone settings
                    filler_preset = dict(preset)
                    filler_preset["voice_id"] = voice_id
                    filler_preset["split_chars"] = 0
                    filler_preset["max_new_tokens"] = 180

                    def _still_ok(g: int = my_gen, vid: str = voice_id, tok: AbortToken = abort_tok) -> bool:
                        if self._shutdown.is_set() or tok.is_cancelled():
                            return False
                        with self._lock:
                            if not self._enabled or g != self._warm_generation:
                                return False
                        if not self._is_idle_fn():
                            return False
                        cur = self._active_voice_id()
                        return not cur or cur == vid

                    chunks: List[bytes] = []
                    try:
                        for chunk in stream_speech_pcm(
                            phrase,
                            filler_preset,
                            alive=_still_ok,
                            base_url=self.breeze_base_url,
                            timeout=18.0,
                            skip_voice_check=True,
                            abort_token=abort_tok,
                        ):
                            if not _still_ok():
                                chunks.clear()
                                break
                            if chunk:
                                chunks.append(chunk)
                    except Exception as exc:
                        with self._lock:
                            if not abort_tok.is_cancelled():
                                self._last_error = str(exc)
                        chunks.clear()
                    finally:
                        with self._lock:
                            if self._warm_abort is abort_tok:
                                self._warm_abort = None

                    if chunks and _still_ok():
                        pcm = b"".join(chunks)
                        if self._is_valid_pcm(pcm):
                            self._store_cached_pcm(voice_id, idx, pcm)
                            self._notify_status()
                    elif not _still_ok():
                        with self._lock:
                            self._resume_needed = True
                        break

                    if not self._wait_interruptible(0.35, expected_gen=my_gen):
                        with self._lock:
                            if self._enabled and not self._shutdown.is_set():
                                self._resume_needed = True
                        break
            finally:
                with self._lock:
                    self._warming = False
                    self._warm_voice_id = ""
                    self._warm_abort = None
                self._warm_idle_evt.set()
                self._notify_status()

    def snapshot(self, *, voice_id: Optional[str] = None) -> Dict[str, Any]:
        vid = self._active_voice_id(voice_id)
        with self._lock:
            bucket = self._ensure_loaded_from_disk_locked(vid) if vid else {}
            cached_indices = sorted(idx for idx, data in bucket.items() if self._is_valid_pcm(data))
            cached_count = len(cached_indices)
            total = len(self.phrases)
            fully_cached = bool(vid and cached_count >= total)
            ready = bool(self._enabled and vid and cached_count > 0)
            if not self._enabled:
                state = "disabled"
            elif not vid:
                state = "voice_unconfigured"
            elif fully_cached:
                state = "ready"
            elif self._warming:
                state = "warming"
            elif cached_count > 0:
                state = "partial"
            elif not self.allow_breeze_warm:
                state = "offline_test_mode"
            else:
                state = "idle_uncached"
            return {
                "enabled": self._enabled,
                "delay_s": self._delay_s,
                "ready": ready,
                "fully_cached": fully_cached,
                "state": state,
                "voice_id": vid,
                "cached_count": cached_count,
                "total_phrases": total,
                "phrases": list(self.phrases),
                "intent_buckets": {k: list(v) for k, v in INTENT_FILLER_BUCKETS.items()},
                "last_intent": self._last_intent,
                "cache_dir": str(self.cache_dir) if self.cache_dir is not None else "",
                "warming": self._warming,
                "allow_breeze_warm": self.allow_breeze_warm,
                "disk_loaded_count": self._disk_loaded_count,
                "breeze_warm_requests": self._breeze_warm_requests,
                "breeze_warm_yields": self._breeze_warm_yields,
                "played_count": self._played_count,
                "interrupted_count": self._interrupted_count,
                "last_phrase": self._last_phrase,
                "last_error": self._last_error,
                "fast_brain_suppressed": True,
            }

    def shutdown(self) -> None:
        self._shutdown.set()
        self.cancel_warm()
        self._warm_trigger.set()
