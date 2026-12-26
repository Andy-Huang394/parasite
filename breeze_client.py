"""Local Breeze TTS 2 HTTP client & local preset store.

Exposes ONLY parameters verified from Breeze-TTS-2.cpp v0.1.7 docs/server.md:
  - text (required)
  - instruction (voice design description or delivery direction)
  - voice_id (optional saved/cached voice from GET /v1/voices)
  - cfg_scale (float, default 1.0)
  - seed (int, default 42)
  - temperature (float, 0 = model default)
  - top_k (int, 0 = model default)
  - top_p (float, 0 = model default)
  - repetition_penalty (float, 0 = model default)
  - split_chars (int, 0 = single pass, default 600)
  - max_new_tokens (int, 0 = model default 750)

Never invents unsupported parameters (e.g., speed/pitch/volume).
"""

from __future__ import annotations

import http.client
import json
from pathlib import Path
import socket
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit
import uuid
from typing import Any, Callable, Dict, Iterator, List, Optional

BREEZE_BASE_URL = "http://127.0.0.1:8080"
BREEZE_SAMPLE_RATE = 24000
DEFAULT_VOICE_ID = "orca_clear_female"
DEFAULT_MALE_VOICE_ID = "orca_calm_male"


class VoiceSelectionError(ValueError):
    """Raised when a preset lacks a valid saved Breeze voice_id or Breeze is unreachable."""

    def __init__(self, message: str, code: str = "voice_invalid"):
        super().__init__(message)
        self.code = code


# Strict allowlist of safe UI-displayable fields returned for Breeze /v1/voices.
# Never expose ref_text, ref_audio, audio/base64, file paths, metadata, or non-saved cached items.
SAFE_VOICE_FIELDS = frozenset({"id", "voice_id", "name", "label", "saved", "seconds"})


# Verified Breeze /v1/audio/speech parameter metadata (used for UI hints & validation)
SUPPORTED_BREEZE_PARAMS = [
    {"key": "voice_id", "type": "string", "default": DEFAULT_VOICE_ID, "desc": "已保存的固定参考音色 ID（来自本地 /v1/voices；必填，用于锁定声线，禁止留空随机切换男/女声）"},
    {"key": "instruction", "type": "string", "default": "Speak clearly and naturally at a steady pace.", "desc": "语气与表达指导（仅调节节奏与语气，与上方固定音色严格分离）"},
    {"key": "cfg_scale", "type": "float", "default": 1.0, "min": 1.0, "max": 10.0, "desc": "引导强度（1.0 关闭；2.0–3.0 更贴合语气及 [笑]/[叹气] 等事件）"},
    {"key": "seed", "type": "int", "default": 42, "min": 0, "max": 2147483647, "desc": "随机种子（同音色下稳定复用采样节奏）"},
    {"key": "temperature", "type": "float", "default": 0.0, "min": 0.0, "max": 2.0, "desc": "采样温度（0 表示使用模型默认值）"},
    {"key": "top_k", "type": "int", "default": 0, "min": 0, "max": 500, "desc": "采样 Top-K（0 表示使用模型默认值）"},
    {"key": "top_p", "type": "float", "default": 0.0, "min": 0.0, "max": 1.0, "desc": "采样 Top-P（0 表示使用模型默认值）"},
    {"key": "repetition_penalty", "type": "float", "default": 0.0, "min": 0.0, "max": 3.0, "desc": "重复惩罚（0 表示使用模型默认值）"},
    {"key": "split_chars", "type": "int", "default": 600, "min": 0, "max": 4000, "desc": "长句切分字符阈值（0 表示整段一次生成）"},
    {"key": "max_new_tokens", "type": "int", "default": 0, "min": 0, "max": 2000, "desc": "单段最大帧数（12.5 帧/秒；0 表示模型默认 750）"},
]

DEFAULT_PRESETS: List[Dict[str, Any]] = [
    {
        "id": "default-clear",
        "name": "清晰标准 · 锁定女声（默认）",
        "instruction": "Speak clearly and naturally at a steady pace.",
        "voice_id": DEFAULT_VOICE_ID,
        "cfg_scale": 1.0,
        "seed": 42,
        "temperature": 0.0,
        "top_k": 0,
        "top_p": 0.0,
        "repetition_penalty": 0.0,
        "split_chars": 600,
        "max_new_tokens": 0,
        "sample_text": "你好，这是 parasite 的清晰播报试听。",
    },
    {
        "id": "calm-narrator",
        "name": "沉稳播报 · 锁定男声",
        "instruction": "Speak calmly and steadily in a warm, restrained tone.",
        "voice_id": DEFAULT_MALE_VOICE_ID,
        "cfg_scale": 1.5,
        "seed": 108,
        "temperature": 0.0,
        "top_k": 0,
        "top_p": 0.0,
        "repetition_penalty": 0.0,
        "split_chars": 600,
        "max_new_tokens": 0,
        "sample_text": "当前一切正常，本地语音通道已准备就绪。",
    },
    {
        "id": "expressive-cn",
        "name": "自然轻快 · 锁定女声（默认极速）",
        "instruction": "Speak naturally and expressively with light warmth.",
        "voice_id": DEFAULT_VOICE_ID,
        "cfg_scale": 1.0,
        "seed": 42,
        "temperature": 0.0,
        "top_k": 0,
        "top_p": 0.0,
        "repetition_penalty": 0.0,
        "split_chars": 600,
        "max_new_tokens": 0,
        "sample_text": "你好，今天状态很清晰，我们可以继续下一轮对话。",
    },
]


def _no_proxy_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _read_status_json(base_url: str, path: str, timeout: float) -> Dict[str, Any]:
    """Direct loopback GET; retry a transient failure once, never redirect or proxy."""
    url = urlsplit(base_url)
    host = url.hostname
    if url.scheme != "http" or host not in ("127.0.0.1", "localhost", "::1") or url.netloc != (
        (f"[{host}]" if host == "::1" else host) + (f":{url.port}" if url.port else "")
    ):
        return {"ok": False, "code": "invalid_endpoint", "error": "Breeze 状态接口必须是本机 HTTP 地址", "attempts": 0}
    for attempt in (1, 2):
        conn = http.client.HTTPConnection("127.0.0.1" if host == "localhost" else host, url.port, timeout=timeout)
        connected = False
        try:
            conn.connect()
            connected = True
            conn.request("GET", path)
            with conn.getresponse() as resp:
                if resp.status == 200:
                    return {"ok": True, "data": json.loads(resp.read(1024 * 1024 + 1)), "attempts": attempt}
                if resp.status in (429, 503):
                    code, error = "service_busy", f"Breeze 返回 HTTP {resp.status}（服务可能正在预热或忙碌）"
                else:
                    code, error = "http_error", f"Breeze ?? HTTP {resp.status}"
        except TimeoutError:
            code, error = ("read_timeout", "已连上 Breeze，但等待响应超时（可能繁忙，不能据此判定音色缺失）") if connected else (
                "connect_timeout", "连接本机 Breeze 超时")
        except (OSError, http.client.HTTPException):
            code, error = ("response_error", "Breeze 已连接，但响应中断或协议异常") if connected else (
                "connection_failed", "无法建立到本机 Breeze 的连接")
        except (ValueError, UnicodeError):
            code, error = "invalid_response", "Breeze 返回的状态数据格式异常"
        finally:
            conn.close()
        if attempt == 2 or code not in {"service_busy", "read_timeout", "connect_timeout", "connection_failed", "response_error"}:
            return {"ok": False, "code": code, "error": error, "attempts": attempt}
        time.sleep(0.15)


def check_health(base_url: str = BREEZE_BASE_URL, timeout: float = 0.6) -> Dict[str, Any]:
    res = _read_status_json(base_url, "/health", timeout)
    data = res.pop("data", None)
    if res["ok"] and isinstance(data, dict):
        try:
            status = str(data.get("status", "ok"))
            sample_rate = int(data.get("sample_rate", BREEZE_SAMPLE_RATE))
            ws_port = int(data.get("ws_port", 0))
        except (ValueError, TypeError, OverflowError):
            pass
        else:
            return {"online": True, "status": status, "sample_rate": sample_rate,
                    "ws_port": ws_port, "url": base_url, "attempts": res["attempts"]}
    if res["ok"]:
        res.update(code="invalid_response", error="Breeze /health 状态格式异常")
    return {"online": False, "status": res["code"], "sample_rate": BREEZE_SAMPLE_RATE,
            "ws_port": 0, "url": base_url, "error": res["error"], "attempts": res["attempts"]}


def _sanitize_saved_voice(raw: Any) -> Optional[Dict[str, Any]]:
    """Filter strictly to persistent saved=true Breeze voices and safe display fields only."""
    if not isinstance(raw, dict):
        return None
    if raw.get("saved") is not True:
        return None

    voice_id = str(raw.get("id") or raw.get("voice_id") or "").strip()
    if not voice_id or len(voice_id) > 64:
        return None
    if not all(ch.isalnum() or ch in "-_" for ch in voice_id):
        return None

    seconds = 0.0
    raw_sec = raw.get("seconds")
    if isinstance(raw_sec, (int, float)) and not isinstance(raw_sec, bool):
        sec_val = float(raw_sec)
        if sec_val == sec_val and 0.0 <= sec_val < 36000.0:
            seconds = round(sec_val, 2)

    label = f"{voice_id} ({seconds:.1f}s)" if seconds > 0.0 else voice_id
    return {
        "id": voice_id,
        "voice_id": voice_id,
        "name": voice_id,
        "label": label,
        "saved": True,
        "seconds": seconds,
    }


def list_voices(base_url: str = BREEZE_BASE_URL, timeout: float = 1.5) -> Dict[str, Any]:
    """Proxy GET /v1/voices with strict saved=true filtering and safe-field allowlist."""
    res = _read_status_json(base_url, "/v1/voices", timeout)
    raw_list = res.pop("data", None)
    if not res["ok"]:
        return {**res, "voices": []}
    if not isinstance(raw_list, list) or any(
        not isinstance(item, dict) or type(item.get("saved")) is not bool
        or (item["saved"] and _sanitize_saved_voice(item) is None) for item in raw_list
    ):
        return {**res, "ok": False, "code": "invalid_response", "voices": [], "error": "Breeze 音色库返回格式异常"}
    voices = {v["voice_id"]: v for item in raw_list if (v := _sanitize_saved_voice(item)) is not None}
    return {**res, "voices": list(voices.values())}


def sanitize_preset(raw: Dict[str, Any], preset_id: Optional[str] = None) -> Dict[str, Any]:
    """Validate and coerce a preset dictionary against real Breeze parameters only."""
    name = str(raw.get("name", "")).strip()[:64]
    if not name:
        raise ValueError("预设名称不能为空")

    instruction = str(raw.get("instruction", "")).strip()[:500]
    voice_id = str(raw.get("voice_id", "")).strip()[:64]
    if voice_id and not all(ch.isalnum() or ch in "-_" for ch in voice_id):
        raise ValueError("voice_id 仅允许字母、数字、连字符与下划线")

    def _float(key: str, default: float, lo: float, hi: float) -> float:
        try:
            v = float(raw.get(key, default))
        except (TypeError, ValueError):
            raise ValueError(f"{key} 必须是数字") from None
        if not (lo <= v <= hi):
            raise ValueError(f"{key} 超出允许范围 [{lo}, {hi}]")
        return round(v, 3)

    def _int(key: str, default: int, lo: int, hi: int) -> int:
        try:
            v = int(raw.get(key, default))
        except (TypeError, ValueError):
            raise ValueError(f"{key} 必须是整数") from None
        if not (lo <= v <= hi):
            raise ValueError(f"{key} 超出允许范围 [{lo}, {hi}]")
        return v

    sample_text = str(
        raw.get("sample_text", "你好，这是 parasite 的实时音色试听。")
    ).strip()[:240]

    return {
        "id": preset_id or str(raw.get("id") or f"preset-{uuid.uuid4().hex[:8]}"),
        "name": name,
        "instruction": instruction or "Speak clearly and naturally at a steady pace.",
        "voice_id": voice_id,
        "cfg_scale": _float("cfg_scale", 1.0, 1.0, 10.0),
        "seed": _int("seed", 42, 0, 2147483647),
        "temperature": _float("temperature", 0.0, 0.0, 2.0),
        "top_k": _int("top_k", 0, 0, 500),
        "top_p": _float("top_p", 0.0, 0.0, 1.0),
        "repetition_penalty": _float("repetition_penalty", 0.0, 0.0, 3.0),
        "split_chars": _int("split_chars", 600, 0, 4000),
        "max_new_tokens": _int("max_new_tokens", 0, 0, 2000),
        "sample_text": sample_text or "你好，这是 parasite 的实时音色试听。",
    }


def validate_preset_voice(
    preset: Dict[str, Any],
    base_url: str = BREEZE_BASE_URL,
    timeout: float = 1.5,
    *,
    voices_res: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Verify that the preset binds a non-empty saved=true voice_id present in live /v1/voices.

    Never silently falls back to ungrounded Voice Design or substitutes another voice.
    """
    voice_id = str(preset.get("voice_id", "")).strip()
    if voices_res is None:
        voices_res = list_voices(base_url=base_url, timeout=timeout)
    raw_voices = voices_res.get("voices", []) if voices_res.get("ok") else []
    safe_voices = [
        cleaned
        for v in raw_voices
        for cleaned in [_sanitize_saved_voice(v)]
        if cleaned is not None
    ]
    available_ids = [v["voice_id"] for v in safe_voices]
    if not voice_id:
        return {
            "valid": False,
            "code": "voice_id_empty",
            "voice_id": "",
            "available_voices": available_ids,
            "breeze_online": bool(voices_res.get("ok")),
            "message": (
                "当前预设未绑定固定参考音色（voice_id 为空）。为防止连续对话随机切换男/女声，"
                "已拦截本次播报；请打开「音色预设」从 Breeze 音色库选择已保存持久音色并保存。"
            ),
        }
    if not voices_res.get("ok"):
        return {
            "valid": False,
            "code": "breeze_offline",
            "voice_id": voice_id,
            "available_voices": [],
            "breeze_online": None,
            "failure_code": voices_res.get("code"),
            "message": (
                f"未能校验固定音色「{voice_id}」：{voices_res.get('error', '状态未知')}。"
                "本轮不播报、不换音色。可重新检查 Breeze；不会重发问答或合成。"
            ),
        }
    matched = next((v for v in safe_voices if v["voice_id"] == voice_id), None)
    if matched is None:
        hint = f"当前已保存音色：{', '.join(available_ids)}" if available_ids else "当前 Breeze 音色库暂无已保存持久音色"
        return {
            "valid": False,
            "code": "voice_id_not_found",
            "voice_id": voice_id,
            "available_voices": available_ids,
            "breeze_online": True,
            "message": (
                f"预设绑定的音色「{voice_id}」不在当前本地 Breeze 已保存音色库中（可能已移除、未保存或仅为临时缓存）。"
                f"已拦截播报且绝不静默换声（{hint}）；请打开「音色预设」刷新音色库并重新选择。"
            ),
        }
    return {
        "valid": True,
        "code": "ok",
        "voice_id": voice_id,
        "available_voices": available_ids,
        "breeze_online": True,
        "voice": matched,
        "message": f"已锁定已保存音色：{voice_id}",
    }


def build_speech_fields(text: str, preset: Dict[str, Any]) -> Dict[str, str]:
    """Build exact multipart form fields for POST /v1/audio/speech with mandatory voice_id."""
    clean_text = (text or "").strip()
    if not clean_text:
        raise ValueError("播报文本不能为空")
    voice_id = str(preset.get("voice_id", "")).strip()
    if not voice_id:
        raise VoiceSelectionError(
            "当前预设未绑定固定参考音色（voice_id 为空）。已拦截合成，不会静默回退为随机声线。"
        )

    fields: Dict[str, str] = {
        "text": clean_text,
        "voice_id": voice_id,
        "seed": str(int(preset.get("seed", 42))),
        "cfg_scale": str(float(preset.get("cfg_scale", 1.0))),
    }
    instruction = str(preset.get("instruction", "")).strip()
    if instruction:
        fields["instruction"] = instruction

    # Only transmit optional sampling fields when explicitly non-zero / non-default
    for key in ("temperature", "top_p", "repetition_penalty"):
        val = float(preset.get(key, 0.0))
        if val > 0.0:
            fields[key] = str(val)
    for key in ("top_k", "max_new_tokens"):
        val = int(preset.get(key, 0))
        if val > 0:
            fields[key] = str(val)
    split_chars = int(preset.get("split_chars", 600))
    if split_chars != 600:
        fields["split_chars"] = str(split_chars)
    return fields


def stream_speech_pcm(
    text: str,
    preset: Dict[str, Any],
    alive: Callable[[], bool] = lambda: True,
    base_url: str = BREEZE_BASE_URL,
    timeout: float = 20.0,
    *,
    skip_voice_check: bool = False,
    on_request_built: Optional[Callable[[Dict[str, Any]], None]] = None,
    abort_token: Optional[Any] = None,
) -> Iterator[bytes]:
    """Stream real 24 kHz s16le mono PCM chunks from local Breeze HTTP API.

    Strictly requires a valid saved/cached voice_id from /v1/voices.
    Supports immediate TCP socket abort via `abort_token` during TTFT or mid-stream.
    """
    def _still_alive() -> bool:
        if abort_token is not None and abort_token.is_cancelled():
            return False
        return bool(alive())

    if not _still_alive():
        return
    clean_text = (text or "").strip()
    if not clean_text:
        return

    if not skip_voice_check:
        vcheck = validate_preset_voice(preset, base_url=base_url, timeout=min(timeout, 2.0))
        if not vcheck["valid"]:
            if vcheck["code"] == "breeze_offline":
                raise RuntimeError(vcheck["message"])
            raise VoiceSelectionError(vcheck["message"])

    fields = build_speech_fields(clean_text, preset)
    boundary = "OrcaVoiceBreeze" + uuid.uuid4().hex
    parts = [
        f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'
        for k, v in fields.items()
    ]
    payload = ("".join(parts) + f"--{boundary}--\r\n").encode("utf-8")

    parsed_url = urlsplit(f"{base_url.rstrip('/')}/v1/audio/speech")
    host = "127.0.0.1" if (parsed_url.hostname or "").lower() == "localhost" else (parsed_url.hostname or "127.0.0.1")
    port = parsed_url.port or 80
    path = parsed_url.path or "/v1/audio/speech"

    def _make_closer(c: http.client.HTTPConnection) -> Callable[[], None]:
        def _close() -> None:
            sock = getattr(c, "sock", None)
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except Exception:
                    pass
                try:
                    sock.close()
                except Exception:
                    pass
            try:
                c.close()
            except Exception:
                pass
        return _close

    # Per Breeze docs/server.md, single-slot server (--parallel 1) returns 409 briefly when
    # winding down a previous/cancelled stream; fast initial backoff keeps pipelined prefetch snappy.
    retry_delays = (0.06, 0.14, 0.28, 0.55, 0.95, 1.4)
    conn: Optional[http.client.HTTPConnection] = None
    resp: Optional[http.client.HTTPResponse] = None
    closer: Optional[Callable[[], None]] = None

    for attempt in range(len(retry_delays) + 1):
        if not _still_alive():
            return
        c = http.client.HTTPConnection(host, port, timeout=timeout)
        c_closer = _make_closer(c)
        if abort_token is not None:
            abort_token.register(c_closer)
        try:
            c.connect()
            if not _still_alive():
                raise OSError("aborted")
            c.request(
                "POST",
                path,
                body=payload,
                headers={
                    "Content-Type": f"multipart/form-data; boundary={boundary}",
                    "Content-Length": str(len(payload)),
                    "Connection": "close",
                },
            )
            r = c.getresponse()
        except Exception as exc:
            if abort_token is not None:
                abort_token.unregister(c_closer)
            c_closer()
            if not _still_alive():
                return
            raise RuntimeError(f"无法连接本地 Breeze 服务（{base_url}）：{exc}") from None

        if r.status == 200:
            conn, resp, closer = c, r, c_closer
            break

        body = ""
        try:
            body = r.read(4096).decode("utf-8", "replace")
        except Exception:
            pass
        status_code = r.status
        if abort_token is not None:
            abort_token.unregister(c_closer)
        c_closer()

        if not _still_alive():
            return
        if status_code == 409 and attempt < len(retry_delays):
            wait_s = retry_delays[attempt]
            deadline = time.monotonic() + wait_s
            while time.monotonic() < deadline and _still_alive():
                time.sleep(0.05)
            continue
        if status_code == 409:
            raise RuntimeError("Breeze 正在处理上一条合成请求（409 繁忙），请稍后重试或先停止当前播报。") from None
        if status_code == 404:
            raise VoiceSelectionError(
                f"预设音色「{fields.get('voice_id', '')}」已失效（Breeze 404：{body}）。已拦截播报且不会随机换声线，请在「音色预设」中重新选择有效音色。"
            ) from None
        raise RuntimeError(f"Breeze 请求失败（HTTP {status_code}）：{body}") from None

    if resp is None or conn is None or closer is None or not _still_alive():
        if abort_token is not None and closer is not None:
            abort_token.unregister(closer)
        if closer is not None:
            closer()
        return

    if on_request_built is not None:
        # Privacy-safe audit record: never stores raw user text, only char length + TTS params
        safe_meta = {k: v for k, v in fields.items() if k != "text"}
        safe_meta["text_chars"] = len(clean_text)
        safe_meta["base_url"] = base_url
        on_request_built(safe_meta)

    try:
        ctype = resp.headers.get_content_type()
        sfmt = resp.headers.get("X-Sample-Format")
        srate = resp.headers.get("X-Sample-Rate")
        if (ctype, sfmt, srate) != ("audio/pcm", "s16le", str(BREEZE_SAMPLE_RATE)):
            raise RuntimeError(
                f"Breeze 返回格式不符合约定 24kHz s16le PCM（实际：{ctype}, {sfmt}, {srate}）"
            )
        carry = b""
        while _still_alive():
            try:
                chunk = resp.read1(3840)
            except Exception:
                if not _still_alive():
                    return
                raise
            if not chunk:
                break
            data = carry + chunk
            even = len(data) & ~1
            carry = data[even:]
            if even and _still_alive():
                yield data[:even]
        if _still_alive() and carry:
            raise RuntimeError("Breeze 返回了不完整的 PCM 采样字节")
    finally:
        if abort_token is not None:
            abort_token.unregister(closer)
        closer()


class PresetStore:
    """Thread-safe JSON persistence for local Breeze voice presets."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.RLock()
        self._data: Dict[str, Any] = {"active_id": DEFAULT_PRESETS[0]["id"], "presets": []}
        self._load()

    def _load(self) -> None:
        with self._lock:
            if self.path.is_file():
                try:
                    loaded = json.loads(self.path.read_text(encoding="utf-8"))
                    presets = [sanitize_preset(p, p.get("id")) for p in loaded.get("presets", [])]
                    if presets:
                        active_id = loaded.get("active_id")
                        if not any(p["id"] == active_id for p in presets):
                            active_id = presets[0]["id"]
                        self._data = {"active_id": active_id, "presets": presets}
                        return
                except Exception:
                    pass
            example_candidates = [
                self.path.with_name("presets.example.json"),
                Path(__file__).resolve().parent / "presets.example.json",
            ]
            for example_path in example_candidates:
                if example_path.is_file():
                    try:
                        loaded = json.loads(example_path.read_text(encoding="utf-8"))
                        presets = [sanitize_preset(p, p.get("id")) for p in loaded.get("presets", [])]
                        if presets:
                            active_id = loaded.get("active_id")
                            if not any(p["id"] == active_id for p in presets):
                                active_id = presets[0]["id"]
                            self._data = {"active_id": active_id, "presets": presets}
                            self._save_locked()
                            return
                    except Exception:
                        pass
            self._data = {
                "active_id": DEFAULT_PRESETS[0]["id"],
                "presets": [dict(p) for p in DEFAULT_PRESETS],
            }
            self._save_locked()

    def _save_locked(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self._data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "active_id": self._data["active_id"],
                "presets": [dict(p) for p in self._data["presets"]],
                "supported_params": SUPPORTED_BREEZE_PARAMS,
            }

    def get_active(self) -> Dict[str, Any]:
        with self._lock:
            active_id = self._data["active_id"]
            for p in self._data["presets"]:
                if p["id"] == active_id:
                    return dict(p)
            return dict(self._data["presets"][0])

    def set_active(self, preset_id: str) -> Dict[str, Any]:
        with self._lock:
            if not any(p["id"] == preset_id for p in self._data["presets"]):
                raise KeyError("未找到指定预设")
            self._data["active_id"] = preset_id
            self._save_locked()
            return self.snapshot()

    def create(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            preset = sanitize_preset(payload, preset_id=f"preset-{uuid.uuid4().hex[:8]}")
            self._data["presets"].append(preset)
            self._data["active_id"] = preset["id"]
            self._save_locked()
            return {"preset": preset, **self.snapshot()}

    def update(self, preset_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            for idx, existing in enumerate(self._data["presets"]):
                if existing["id"] == preset_id:
                    updated = sanitize_preset(payload, preset_id=preset_id)
                    self._data["presets"][idx] = updated
                    self._save_locked()
                    return {"preset": updated, **self.snapshot()}
            raise KeyError("未找到指定预设")

    def set_active_cfg_scale(self, cfg_scale: float) -> Dict[str, Any]:
        """Update ONLY the active preset's cfg_scale while strictly preserving voice_id and other fields."""
        try:
            val = round(float(cfg_scale), 3)
        except (TypeError, ValueError):
            raise ValueError("cfg_scale 必须是数字") from None
        if not (1.0 <= val <= 10.0):
            raise ValueError("cfg_scale 超出允许范围 [1.0, 10.0]")
        with self._lock:
            active_id = self._data["active_id"]
            for idx, existing in enumerate(self._data["presets"]):
                if existing["id"] == active_id:
                    updated = dict(existing)
                    updated["cfg_scale"] = val
                    self._data["presets"][idx] = sanitize_preset(updated, preset_id=active_id)
                    self._save_locked()
                    return {"preset": dict(self._data["presets"][idx]), **self.snapshot()}
            raise KeyError("未找到当前活跃预设")

    def delete(self, preset_id: str) -> Dict[str, Any]:
        with self._lock:
            if len(self._data["presets"]) <= 1:
                raise ValueError("至少保留一个本地音色预设")
            before = len(self._data["presets"])
            self._data["presets"] = [p for p in self._data["presets"] if p["id"] != preset_id]
            if len(self._data["presets"]) == before:
                raise KeyError("未找到指定预设")
            if self._data["active_id"] == preset_id:
                self._data["active_id"] = self._data["presets"][0]["id"]
            self._save_locked()
            return self.snapshot()
