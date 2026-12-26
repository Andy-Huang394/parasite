"""Pluggable chat backend abstractions, HTTP stream cancellation, and streaming sentence splitter.

Designed with clean, typed interfaces and zero external dependencies so the same
contract can be ported directly to Tauri 2 / Rust in a later phase.

Supported backends:
  - "orca"          : Dedicated local Orca voice Chat (default; preserves strict isolation & attribution).
  - "openai_compat" : OpenAI-compatible POST /chat/completions SSE streaming backend
                      (supports optional `reasoning_effort` & `enable_thinking` passthrough).
  - "ollama"        : Local Ollama POST /api/chat NDJSON streaming backend.
  - "gemini_native" : Google AI Studio native `:streamGenerateContent?alt=sse` streaming backend
                      (supports `thinkingLevel=minimal`, `thinkingBudget`, HTTP Keep-Alive reuse,
                       and background silent warmup to hide cold start).

Security guarantees:
  - API keys are NEVER written to the repository or persisted to disk.
  - API keys are accepted only via environment variables or volatile in-memory runtime updates,
    and are never returned by /api/status, /api/chat_backends, or telemetry.
  - Loopback endpoints bypass system HTTP proxies cleanly.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
import http.client
import json
import os
from pathlib import Path
import re
import select
import socket
import ssl
import threading
import time
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple
from urllib.parse import urlsplit
import urllib.request

DEFAULT_CHAT_BACKEND = "orca"
SUPPORTED_CHAT_BACKENDS: Tuple[str, ...] = ("orca", "openai_compat", "ollama", "gemini_native")

DEFAULT_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"
DEFAULT_GEMINI_THINKING_LEVEL = "minimal"
SUPPORTED_THINKING_LEVELS: Tuple[str, ...] = ("", "minimal", "low", "medium", "high")
SUPPORTED_REASONING_EFFORTS: Tuple[str, ...] = ("", "none", "minimal", "low", "medium", "high")

DEFAULT_SYSTEM_PROMPT = (
    "你是一个自然、简短、口语化的中文语音助手。"
    "请直接开口自然回答，严禁在开头机械加「嗯，我想想」「嗯，让我想想」等无意义思考口头禅。"
    "请直接用纯文本简洁回答，不使用 Markdown 符号、表格或代码块，便于语音合成朗读。"
)


class RequestAbortedError(RuntimeError):
    """Raised internally when an in-flight chat or TTS request is aborted by barge-in or stop."""

    def __init__(self, reason: str = "aborted"):
        super().__init__(reason)
        self.reason = reason


class HTTPStatusError(RuntimeError):
    """Raised when an upstream HTTP backend returns a non-200 status code."""

    def __init__(self, status_code: int, message: str, *, body: str = ""):
        super().__init__(message)
        self.status_code = int(status_code)
        self.body = str(body or "")


class AbortToken:
    """Thread-safe cooperative + forceful cancellation token for HTTP streams and subprocesses.

    Registering a closer guarantees immediate socket shutdown / process termination even
    when the worker thread is blocked inside `getresponse()`, `readline()`, or `read1()`.
    """

    def __init__(self, generation: int = 0):
        self.generation = int(generation)
        self._lock = threading.Lock()
        self._event = threading.Event()
        self._closers: List[Callable[[], None]] = []
        self.reason: str = ""
        self.cancelled_at: Optional[float] = None
        self.aborted_handles: int = 0

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    def is_cancelled(self) -> bool:
        return self._event.is_set()

    def register(self, closer: Callable[[], None]) -> Callable[[], None]:
        """Register a cancellation callback. Invokes immediately if already cancelled."""
        invoke_now = False
        with self._lock:
            if self._event.is_set():
                invoke_now = True
            else:
                self._closers.append(closer)
        if invoke_now:
            try:
                closer()
            except Exception:
                pass
            with self._lock:
                self.aborted_handles += 1
        return closer

    def unregister(self, closer: Callable[[], None]) -> None:
        with self._lock:
            try:
                self._closers.remove(closer)
            except ValueError:
                pass

    def cancel(self, reason: str = "cancelled") -> bool:
        """Cancel this token and immediately invoke all registered closers."""
        with self._lock:
            if self._event.is_set():
                return False
            self._event.set()
            self.reason = str(reason or "cancelled")
            self.cancelled_at = time.monotonic()
            closers = list(self._closers)
            self._closers.clear()
        invoked = 0
        for closer in closers:
            try:
                closer()
                invoked += 1
            except Exception:
                pass
        with self._lock:
            self.aborted_handles += invoked
        return True


def make_http_conn_closer(
    conn: http.client.HTTPConnection,
    sock_box: Optional[List[Optional[socket.socket]]] = None,
) -> Callable[[], None]:
    """Build a thread-safe closer that forcefully unblocks any active socket read/connect.

    Also closes any socket captured in `sock_box` because CPython `HTTPConnection.getresponse()`
    detaches `conn.sock = None` when `resp.will_close` is True (moving ownership to `resp.fp`).
    """

    def _close() -> None:
        candidates: List[Optional[socket.socket]] = [getattr(conn, "sock", None)]
        if sock_box:
            candidates.append(sock_box[0])
        seen: set[int] = set()
        for sock in candidates:
            if sock is None or id(sock) in seen:
                continue
            seen.add(id(sock))
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                real_close = getattr(sock, "_real_close", None)
                if callable(real_close):
                    real_close()
                else:
                    sock.close()
            except Exception:
                pass
        try:
            conn.close()
        except Exception:
            pass

    return _close


def is_loopback_host(host: Optional[str]) -> bool:
    return (host or "").lower() in ("127.0.0.1", "localhost", "::1")


def validate_thinking_level(val: Optional[str], *, default: str = "") -> str:
    clean = (val if val is not None else default).strip().lower()
    if clean in ("none", "off", "disabled"):
        return ""
    if clean not in SUPPORTED_THINKING_LEVELS:
        raise ValueError(
            f"thinking_level 无效「{clean}」，支持：{', '.join(x or 'none' for x in SUPPORTED_THINKING_LEVELS)}"
        )
    return clean


def validate_reasoning_effort(val: Optional[str], *, default: str = "") -> str:
    clean = (val if val is not None else default).strip().lower()
    if clean in ("off", "disabled", "default"):
        return ""
    if clean not in SUPPORTED_REASONING_EFFORTS:
        raise ValueError(
            f"reasoning_effort 无效「{clean}」，支持：{', '.join(x or 'default' for x in SUPPORTED_REASONING_EFFORTS)}"
        )
    return clean


def parse_optional_bool(val: Any) -> Optional[bool]:
    if val is None:
        return None
    if isinstance(val, bool):
        return val
    s = str(val).strip().lower()
    if not s or s in ("auto", "default", "null", "none"):
        return None
    if s in ("1", "true", "yes", "on"):
        return True
    if s in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"布尔参数无效：{val!r}")


def parse_optional_nonneg_int(val: Any, *, field_name: str = "thinking_budget") -> Optional[int]:
    if val is None or val == "":
        return None
    try:
        iv = int(val)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} 必须为非负整数") from exc
    if iv < 0:
        raise ValueError(f"{field_name} 不能为负数")
    return iv


def _create_http_connection(
    scheme: str,
    host: str,
    port: int,
    *,
    timeout: float,
) -> http.client.HTTPConnection:
    """Create an HTTP/HTTPS connection; loopback always connects directly, non-loopback respects system proxy."""
    use_proxy = not is_loopback_host(host)
    if use_proxy:
        try:
            proxies = urllib.request.getproxies()
            proxy_url = proxies.get(scheme) or proxies.get("https") or proxies.get("http") or ""
            if proxy_url:
                if "://" not in proxy_url:
                    proxy_url = f"http://{proxy_url}"
                p = urlsplit(proxy_url)
                if p.hostname:
                    p_host = "127.0.0.1" if p.hostname.lower() == "localhost" else p.hostname
                    p_port = p.port or (443 if (p.scheme or "").lower() == "https" else 8080)
                    if scheme == "https":
                        ctx = ssl.create_default_context()
                        conn: http.client.HTTPConnection = http.client.HTTPSConnection(
                            p_host, p_port, timeout=timeout, context=ctx
                        )
                        conn.set_tunnel(host, port)
                        return conn
        except Exception:
            pass

    if scheme == "https":
        ctx = ssl.create_default_context()
        return http.client.HTTPSConnection(host, port, timeout=timeout, context=ctx)
    return http.client.HTTPConnection(host, port, timeout=timeout)


def _is_idle_conn_alive(conn: http.client.HTTPConnection) -> bool:
    """Check whether a pooled idle HTTPConnection socket is still open and readable-clean."""
    sock = getattr(conn, "sock", None)
    if sock is None:
        return False
    prev_resp = getattr(conn, "_HTTPConnection__response", None)
    if prev_resp is not None and not prev_resp.isclosed():
        return False
    try:
        rlist, _, xlist = select.select([sock], [], [sock], 0.0)
        if xlist:
            return False
        if rlist:
            # Data or EOF waiting on an idle connection -> treat as stale/closed.
            return False
        return True
    except Exception:
        return False


class KeepAliveHTTPPool:
    """Thread-safe HTTP/1.1 Keep-Alive connection pool fully compatible with AbortToken TCP abort.

    - Reuses warm TLS/TCP sockets across turns to eliminate ~1.7s Gemini cold start overhead.
    - Every checked-out connection registers `make_http_conn_closer(conn)` on `abort_token`
      so barge-in/stop still shuts down the active TCP socket immediately.
    - Aborted or errored connections are forcefully closed and NEVER returned to the pool.
    """

    def __init__(self, *, max_idle_per_host: int = 4, idle_ttl_s: float = 90.0):
        self._lock = threading.Lock()
        self._max_idle_per_host = max(1, int(max_idle_per_host))
        self._idle_ttl_s = max(5.0, float(idle_ttl_s))
        self._idle: Dict[Tuple[str, str, int], List[Tuple[http.client.HTTPConnection, float]]] = {}
        self.connections_created: int = 0
        self.connections_reused: int = 0
        self.connections_closed: int = 0

    def _checkout(
        self,
        key: Tuple[str, str, int],
        *,
        timeout: float,
    ) -> Tuple[http.client.HTTPConnection, bool]:
        now = time.monotonic()
        stale: List[http.client.HTTPConnection] = []
        chosen: Optional[http.client.HTTPConnection] = None
        with self._lock:
            bucket = self._idle.get(key)
            while bucket:
                conn, ts = bucket.pop()
                if (now - ts) > self._idle_ttl_s or not _is_idle_conn_alive(conn):
                    stale.append(conn)
                    continue
                chosen = conn
                self.connections_reused += 1
                break
            if chosen is None:
                self.connections_created += 1
        for sc in stale:
            make_http_conn_closer(sc)()
            with self._lock:
                self.connections_closed += 1
        if chosen is not None:
            chosen.timeout = timeout
            sock = getattr(chosen, "sock", None)
            if sock is not None:
                try:
                    sock.settimeout(timeout)
                except Exception:
                    pass
            return chosen, True
        scheme, host, port = key
        return _create_http_connection(scheme, host, port, timeout=timeout), False

    def _checkin(self, key: Tuple[str, str, int], conn: http.client.HTTPConnection) -> None:
        evict: Optional[http.client.HTTPConnection] = None
        with self._lock:
            bucket = self._idle.setdefault(key, [])
            if len(bucket) >= self._max_idle_per_host:
                evict, _ = bucket.pop(0)
            bucket.append((conn, time.monotonic()))
        if evict is not None:
            make_http_conn_closer(evict)()
            with self._lock:
                self.connections_closed += 1

    def open_request(
        self,
        url: str,
        *,
        method: str = "POST",
        body: Optional[bytes] = None,
        headers: Optional[Dict[str, str]] = None,
        timeout: float = 45.0,
        abort_token: Optional[AbortToken] = None,
    ) -> Tuple[
        http.client.HTTPConnection,
        http.client.HTTPResponse,
        Callable[[], None],
        Callable[[bool], None],
        bool,
    ]:
        """Open a keep-alive HTTP request with immediate AbortToken socket shutdown.

        Returns `(conn, resp, closer, release_fn, reused)`.
        Caller MUST invoke `release_fn(keep_alive=True/False)` in `finally`.
        """
        if abort_token is not None and abort_token.is_cancelled():
            raise RequestAbortedError(abort_token.reason or "aborted")

        parts = urlsplit(url)
        scheme = (parts.scheme or "").lower()
        if scheme not in ("http", "https") or not parts.hostname:
            raise ValueError(f"无效的 HTTP/HTTPS 地址：{url}")

        host = "127.0.0.1" if parts.hostname.lower() == "localhost" else parts.hostname
        port = parts.port or (443 if scheme == "https" else 80)
        path = parts.path or "/"
        if parts.query:
            path = f"{path}?{parts.query}"
        key = (scheme, host, port)

        req_headers = dict(headers or {})
        req_headers.setdefault("Host", parts.netloc)
        req_headers["Connection"] = "keep-alive"

        for attempt in range(2):
            conn, reused = self._checkout(key, timeout=timeout)
            sock_box: List[Optional[socket.socket]] = [getattr(conn, "sock", None)]
            closer = make_http_conn_closer(conn, sock_box)
            if abort_token is not None:
                abort_token.register(closer)
            try:
                if abort_token is not None and abort_token.is_cancelled():
                    raise RequestAbortedError(abort_token.reason or "aborted")
                if getattr(conn, "sock", None) is None:
                    conn.connect()
                sock_box[0] = getattr(conn, "sock", None)
                if abort_token is not None and abort_token.is_cancelled():
                    raise RequestAbortedError(abort_token.reason or "aborted")
                conn.request(method, path, body=body, headers=req_headers)
                resp = conn.getresponse()

                released = False

                def _release(keep_alive: bool = False) -> None:
                    nonlocal released
                    if released:
                        return
                    released = True
                    if abort_token is not None:
                        abort_token.unregister(closer)
                    can_reuse = (
                        bool(keep_alive)
                        and (abort_token is None or not abort_token.is_cancelled())
                        and not getattr(resp, "will_close", True)
                        and getattr(conn, "sock", None) is not None
                    )
                    if can_reuse and not resp.isclosed():
                        try:
                            # Drain tiny trailing bytes (e.g. final chunk terminator) cleanly.
                            sock = getattr(conn, "sock", None)
                            if sock is not None:
                                sock.settimeout(0.25)
                            resp.read(4096)
                        except Exception:
                            can_reuse = False
                    if can_reuse and resp.isclosed() and getattr(conn, "sock", None) is not None:
                        self._checkin(key, conn)
                    else:
                        closer()
                        with self._lock:
                            self.connections_closed += 1

                return conn, resp, closer, _release, reused
            except Exception as exc:
                if abort_token is not None:
                    abort_token.unregister(closer)
                closer()
                with self._lock:
                    self.connections_closed += 1
                if abort_token is not None and abort_token.is_cancelled():
                    raise RequestAbortedError(abort_token.reason or "aborted") from None
                # Retry once on fresh socket if a pooled keep-alive socket went stale before response headers
                if (
                    reused
                    and attempt == 0
                    and isinstance(
                        exc,
                        (
                            http.client.RemoteDisconnected,
                            http.client.BadStatusLine,
                            http.client.CannotSendRequest,
                            ConnectionResetError,
                            ConnectionAbortedError,
                            BrokenPipeError,
                        ),
                    )
                ):
                    continue
                raise

        raise RuntimeError("KeepAliveHTTPPool open_request exhausted")

    def close_all(self) -> None:
        conns: List[http.client.HTTPConnection] = []
        with self._lock:
            for bucket in self._idle.values():
                for conn, _ in bucket:
                    conns.append(conn)
            self._idle.clear()
        for conn in conns:
            make_http_conn_closer(conn)()
            with self._lock:
                self.connections_closed += 1

    def stats(self) -> Dict[str, int]:
        with self._lock:
            pool_size = sum(len(b) for b in self._idle.values())
            return {
                "keep_alive_connections_created": self.connections_created,
                "keep_alive_reuses": self.connections_reused,
                "keep_alive_connections_closed": self.connections_closed,
                "keep_alive_pool_size": pool_size,
            }


def open_abortable_http(
    url: str,
    *,
    method: str = "POST",
    body: Optional[bytes] = None,
    headers: Optional[Dict[str, str]] = None,
    timeout: float = 45.0,
    abort_token: Optional[AbortToken] = None,
) -> Tuple[http.client.HTTPConnection, http.client.HTTPResponse, Callable[[], None]]:
    """Open an HTTP/HTTPS request with immediate AbortToken socket shutdown support.

    Always connects directly for loopback endpoints (bypassing system proxy).
    """
    if abort_token is not None and abort_token.is_cancelled():
        raise RequestAbortedError(abort_token.reason or "aborted")

    parts = urlsplit(url)
    scheme = (parts.scheme or "").lower()
    if scheme not in ("http", "https") or not parts.hostname:
        raise ValueError(f"无效的 HTTP/HTTPS 地址：{url}")

    host = "127.0.0.1" if parts.hostname.lower() == "localhost" else parts.hostname
    port = parts.port or (443 if scheme == "https" else 80)
    path = parts.path or "/"
    if parts.query:
        path = f"{path}?{parts.query}"

    conn = _create_http_connection(scheme, host, port, timeout=timeout)
    sock_box: List[Optional[socket.socket]] = [None]
    closer = make_http_conn_closer(conn, sock_box)
    if abort_token is not None:
        abort_token.register(closer)

    try:
        if abort_token is not None and abort_token.is_cancelled():
            raise RequestAbortedError(abort_token.reason or "aborted")
        conn.connect()
        sock_box[0] = getattr(conn, "sock", None)
        if abort_token is not None and abort_token.is_cancelled():
            raise RequestAbortedError(abort_token.reason or "aborted")
        req_headers = dict(headers or {})
        req_headers.setdefault("Host", parts.netloc)
        req_headers.setdefault("Connection", "close")
        conn.request(method, path, body=body, headers=req_headers)
        resp = conn.getresponse()
        return conn, resp, closer
    except Exception:
        if abort_token is not None:
            abort_token.unregister(closer)
        closer()
        if abort_token is not None and abort_token.is_cancelled():
            raise RequestAbortedError(abort_token.reason or "aborted") from None
        raise


def validate_http_base_url(url: str, *, field_name: str = "base_url") -> str:
    clean = (url or "").strip().rstrip("/")
    if not clean:
        raise ValueError(f"{field_name} 不能为空")
    parts = urlsplit(clean)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError(f"{field_name} 必须是有效的 http:// 或 https:// 地址")
    return clean


class StreamingSentenceSplitter:
    """Incremental sentence/clause splitter for streaming LLM tokens -> Breeze TTS pipeline.

    Goals:
    - Emit the first complete sentence as soon as it reaches `first_min_chars` (default 10)
      so Breeze starts synthesizing & playing while the LLM is still generating subsequent sentences.
    - Never split tiny 2-3 char openers ("好的。") alone unless the entire stream ends.
    - Cap long unpunctuated clauses at `first_max_chars` / `next_max_chars` on clean pause boundaries.
    """

    _MAJOR_RE = re.compile(r"[。！？!?；;\n]+[”’」』）)\"']*")
    _CLAUSE_RE = re.compile(r"[，、,;；\s]+")

    def __init__(
        self,
        *,
        first_min_chars: int = 10,
        first_max_chars: int = 48,
        next_min_chars: int = 16,
        next_max_chars: int = 120,
    ):
        self.first_min_chars = max(4, int(first_min_chars))
        self.first_max_chars = max(self.first_min_chars + 4, int(first_max_chars))
        self.next_min_chars = max(6, int(next_min_chars))
        self.next_max_chars = max(self.next_min_chars + 10, int(next_max_chars))
        self._buf: str = ""
        self._emitted_count: int = 0

    @property
    def emitted_count(self) -> int:
        return self._emitted_count

    def feed(self, token_delta: str) -> List[str]:
        if not token_delta:
            return []
        self._buf += token_delta
        out: List[str] = []
        while True:
            piece = self._try_pop_piece()
            if piece is None:
                break
            out.append(piece)
        return out

    def flush(self) -> List[str]:
        rem = self._buf.strip()
        self._buf = ""
        if not rem:
            return []
        self._emitted_count += 1
        return [rem]

    def _try_pop_piece(self) -> Optional[str]:
        stripped = self._buf.lstrip()
        if not stripped:
            self._buf = ""
            return None
        if len(stripped) != len(self._buf):
            self._buf = stripped

        is_first = self._emitted_count == 0
        min_chars = self.first_min_chars if is_first else self.next_min_chars
        max_chars = self.first_max_chars if is_first else self.next_max_chars

        # 1. Prefer complete major sentence boundary once buffer >= min_chars
        for m in self._MAJOR_RE.finditer(self._buf):
            end = m.end()
            if end >= min_chars:
                if end <= max_chars:
                    return self._consume(end)
                break

        # 2. If buffer exceeded max_chars without a major boundary, cut at latest clause pause
        if len(self._buf) >= max_chars:
            window = self._buf[:max_chars]
            clause_matches = list(self._CLAUSE_RE.finditer(window))
            for m in reversed(clause_matches):
                if m.end() >= min_chars:
                    return self._consume(m.end())
            return self._consume(max_chars)

        return None

    def _consume(self, end: int) -> Optional[str]:
        piece = self._buf[:end].strip()
        self._buf = self._buf[end:].lstrip()
        if not piece:
            return None
        self._emitted_count += 1
        return piece


@dataclass
class OpenAICompatConfig:
    base_url: str = "http://127.0.0.1:8000/v1"
    model: str = "gpt-4o-mini"
    system_prompt: str = DEFAULT_SYSTEM_PROMPT
    timeout_s: float = 45.0
    reasoning_effort: str = ""
    enable_thinking: Optional[bool] = None
    max_tokens: Optional[int] = None
    # Runtime in-memory API key only; NEVER serialized to disk or returned to clients.
    runtime_api_key: str = field(default="", repr=False)

    @classmethod
    def from_env(cls) -> "OpenAICompatConfig":
        base = (
            os.environ.get("PARASITE_OPENAI_BASE_URL")
            or os.environ.get("OPENAI_BASE_URL")
            or "http://127.0.0.1:8000/v1"
        ).strip().rstrip("/")
        model = (
            os.environ.get("PARASITE_OPENAI_MODEL")
            or os.environ.get("OPENAI_MODEL")
            or "gpt-4o-mini"
        ).strip()
        sys_prompt = os.environ.get("PARASITE_SYSTEM_PROMPT", "").strip() or DEFAULT_SYSTEM_PROMPT
        try:
            effort = validate_reasoning_effort(os.environ.get("PARASITE_OPENAI_REASONING_EFFORT", ""))
        except ValueError:
            effort = ""
        try:
            enable_thinking = parse_optional_bool(os.environ.get("PARASITE_OPENAI_ENABLE_THINKING"))
        except ValueError:
            enable_thinking = None
        return cls(
            base_url=base,
            model=model,
            system_prompt=sys_prompt,
            reasoning_effort=effort,
            enable_thinking=enable_thinking,
        )

    def resolve_api_key(self) -> Tuple[str, str]:
        """Return (api_key, source) where source is 'runtime' | 'env' | 'none'."""
        if self.runtime_api_key:
            return self.runtime_api_key, "runtime"
        env_key = (
            os.environ.get("PARASITE_OPENAI_API_KEY")
            or os.environ.get("OPENAI_API_KEY")
            or ""
        ).strip()
        if env_key:
            return env_key, "env"
        return "", "none"

    def public_dict(self) -> Dict[str, Any]:
        key, source = self.resolve_api_key()
        return {
            "base_url": self.base_url,
            "model": self.model,
            "system_prompt": self.system_prompt,
            "reasoning_effort": self.reasoning_effort,
            "enable_thinking": self.enable_thinking,
            "max_tokens": self.max_tokens,
            "has_api_key": bool(key),
            "api_key_source": source,
            "timeout_s": self.timeout_s,
        }


@dataclass
class GeminiNativeConfig:
    base_url: str = DEFAULT_GEMINI_BASE_URL
    model: str = DEFAULT_GEMINI_MODEL
    system_prompt: str = DEFAULT_SYSTEM_PROMPT
    thinking_level: str = DEFAULT_GEMINI_THINKING_LEVEL
    thinking_budget: Optional[int] = None
    max_output_tokens: int = 256
    temperature: float = 0.7
    timeout_s: float = 35.0
    api_key_env: str = "GEMINI_API_KEY"
    # Runtime in-memory API key only; NEVER serialized to disk or returned to clients.
    runtime_api_key: str = field(default="", repr=False)

    @classmethod
    def from_env(cls) -> "GeminiNativeConfig":
        base = (
            os.environ.get("PARASITE_GEMINI_BASE_URL")
            or os.environ.get("GEMINI_BASE_URL")
            or DEFAULT_GEMINI_BASE_URL
        ).strip().rstrip("/")
        model = (
            os.environ.get("PARASITE_GEMINI_MODEL")
            or os.environ.get("GEMINI_MODEL")
            or DEFAULT_GEMINI_MODEL
        ).strip()
        sys_prompt = os.environ.get("PARASITE_SYSTEM_PROMPT", "").strip() or DEFAULT_SYSTEM_PROMPT
        try:
            t_level = validate_thinking_level(
                os.environ.get("PARASITE_GEMINI_THINKING_LEVEL", DEFAULT_GEMINI_THINKING_LEVEL),
                default=DEFAULT_GEMINI_THINKING_LEVEL,
            )
        except ValueError:
            t_level = DEFAULT_GEMINI_THINKING_LEVEL
        try:
            t_budget = parse_optional_nonneg_int(os.environ.get("PARASITE_GEMINI_THINKING_BUDGET"))
        except ValueError:
            t_budget = None
        return cls(
            base_url=base,
            model=model,
            system_prompt=sys_prompt,
            thinking_level=t_level,
            thinking_budget=t_budget,
        )

    def resolve_api_key(self) -> Tuple[str, str]:
        """Return (api_key, source) where source is 'runtime' | 'env' | 'none'."""
        if self.runtime_api_key:
            return self.runtime_api_key, "runtime"
        if self.api_key_env:
            env_val = os.environ.get(self.api_key_env, "").strip()
            if env_val:
                return env_val, f"env:{self.api_key_env}"
        for env_name in ("PARASITE_GEMINI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
            env_key = os.environ.get(env_name, "").strip()
            if env_key:
                return env_key, f"env:{env_name}"
        return "", "none"

    def public_dict(self) -> Dict[str, Any]:
        key, source = self.resolve_api_key()
        return {
            "base_url": self.base_url,
            "model": self.model,
            "system_prompt": self.system_prompt,
            "thinking_level": self.thinking_level,
            "thinking_budget": self.thinking_budget,
            "max_output_tokens": self.max_output_tokens,
            "temperature": self.temperature,
            "api_key_env": self.api_key_env,
            "has_api_key": bool(key),
            "api_key_source": source,
            "timeout_s": self.timeout_s,
        }


@dataclass
class OllamaConfig:
    base_url: str = "http://127.0.0.1:11434"
    model: str = "qwen3.5:4b"
    system_prompt: str = DEFAULT_SYSTEM_PROMPT
    timeout_s: float = 45.0

    @classmethod
    def from_env(cls) -> "OllamaConfig":
        raw_host = (
            os.environ.get("PARASITE_OLLAMA_BASE_URL")
            or os.environ.get("OLLAMA_HOST")
            or "http://127.0.0.1:11434"
        ).strip().rstrip("/")
        if raw_host and not raw_host.startswith(("http://", "https://")):
            raw_host = "http://" + raw_host
        model = (
            os.environ.get("PARASITE_OLLAMA_MODEL")
            or os.environ.get("OLLAMA_MODEL")
            or "qwen3.5:4b"
        ).strip()
        sys_prompt = os.environ.get("PARASITE_SYSTEM_PROMPT", "").strip() or DEFAULT_SYSTEM_PROMPT
        return cls(base_url=raw_host, model=model, system_prompt=sys_prompt)

    def public_dict(self) -> Dict[str, Any]:
        return {
            "base_url": self.base_url,
            "model": self.model,
            "system_prompt": self.system_prompt,
            "timeout_s": self.timeout_s,
        }


class ChatBackend(ABC):
    """Abstract chat backend contract (mirrors planned Rust trait `ChatBackend`)."""

    backend_id: str = ""
    display_name: str = ""
    supports_streaming: bool = False
    local_only: bool = True

    @abstractmethod
    def describe(self) -> Dict[str, Any]:
        """Return redacted public metadata safe for /api/status."""

    @abstractmethod
    def stream_reply(
        self,
        text: str,
        *,
        abort_token: AbortToken,
        on_event: Optional[Callable[..., None]] = None,
    ) -> Iterator[str]:
        """Yield incremental reply text deltas (or full reply for non-streaming backends)."""


class OpenAICompatChatBackend(ChatBackend):
    """OpenAI-compatible `/v1/chat/completions` SSE streaming backend with true HTTP abort & Keep-Alive."""

    backend_id = "openai_compat"
    display_name = "OpenAI 兼容（SSE 流式）"
    supports_streaming = True
    local_only = False

    def __init__(self, config: OpenAICompatConfig, *, pool: Optional[KeepAliveHTTPPool] = None):
        self.config = config
        self.pool = pool if pool is not None else KeepAliveHTTPPool()

    def describe(self) -> Dict[str, Any]:
        return {
            "id": self.backend_id,
            "name": self.display_name,
            "supports_streaming": self.supports_streaming,
            "local_only": is_loopback_host(urlsplit(self.config.base_url).hostname),
            "config": self.config.public_dict(),
            "pool": self.pool.stats(),
        }

    def _endpoint_url(self) -> str:
        base = validate_http_base_url(self.config.base_url, field_name="openai_compat.base_url")
        if base.endswith("/chat/completions"):
            return base
        return f"{base}/chat/completions"

    def stream_reply(
        self,
        text: str,
        *,
        abort_token: AbortToken,
        on_event: Optional[Callable[..., None]] = None,
        messages: Optional[List[Dict[str, str]]] = None,
    ) -> Iterator[str]:
        endpoint = self._endpoint_url()
        api_key, _ = self.config.resolve_api_key()
        if messages is not None:
            req_messages = [dict(m) for m in messages]
        else:
            req_messages = []
            if self.config.system_prompt:
                req_messages.append({"role": "system", "content": self.config.system_prompt})
            req_messages.append({"role": "user", "content": text})

        body_obj: Dict[str, Any] = {
            "model": self.config.model,
            "messages": req_messages,
            "stream": True,
        }
        if self.config.reasoning_effort:
            body_obj["reasoning_effort"] = self.config.reasoning_effort
        if self.config.enable_thinking is not None:
            body_obj["enable_thinking"] = bool(self.config.enable_thinking)
        if self.config.max_tokens is not None and int(self.config.max_tokens) > 0:
            body_obj["max_tokens"] = int(self.config.max_tokens)

        payload = json.dumps(body_obj, ensure_ascii=False).encode("utf-8")

        headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        }
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        conn, resp, _closer, release_fn, reused = self.pool.open_request(
            endpoint,
            method="POST",
            body=payload,
            headers=headers,
            timeout=self.config.timeout_s,
            abort_token=abort_token,
        )
        if on_event:
            on_event(
                "backend_connect",
                backend=self.backend_id,
                model=self.config.model,
                keep_alive_reused=reused,
            )

        clean_done = False
        try:
            if resp.status != 200:
                err_body = ""
                try:
                    err_body = resp.read(2048).decode("utf-8", "replace").strip()
                except Exception:
                    pass
                raise HTTPStatusError(
                    resp.status,
                    f"OpenAI 兼容接口返回 HTTP {resp.status}" + (f"：{err_body}" if err_body else ""),
                    body=err_body,
                )

            ctype = (resp.getheader("Content-Type") or "").lower()
            if "application/json" in ctype and "text/event-stream" not in ctype:
                raw = resp.read(2 * 1024 * 1024).decode("utf-8", "replace")
                if abort_token.is_cancelled():
                    raise RequestAbortedError(abort_token.reason)
                clean_done = True
                data = json.loads(raw)
                choices = data.get("choices") or []
                if choices and isinstance(choices[0], dict):
                    msg = choices[0].get("message") or {}
                    content = str(msg.get("content") or "")
                    if content:
                        yield content
                return

            while not abort_token.is_cancelled():
                raw_line = resp.readline()
                if abort_token.is_cancelled():
                    raise RequestAbortedError(abort_token.reason)
                if not raw_line:
                    clean_done = True
                    break
                line = raw_line.decode("utf-8", "replace").strip()
                if not line or line.startswith(":"):
                    continue
                if not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                if not data_str:
                    continue
                if data_str == "[DONE]":
                    clean_done = True
                    break
                try:
                    evt = json.loads(data_str)
                except ValueError:
                    continue
                if isinstance(evt, dict) and evt.get("error"):
                    err_obj = evt["error"]
                    err_msg = err_obj.get("message", str(err_obj)) if isinstance(err_obj, dict) else str(err_obj)
                    raise RuntimeError(f"OpenAI 兼容流返回错误：{err_msg}")
                choices = evt.get("choices") if isinstance(evt, dict) else None
                if not choices or not isinstance(choices, list):
                    continue
                first = choices[0] if isinstance(choices[0], dict) else {}
                delta = first.get("delta") if isinstance(first.get("delta"), dict) else {}
                content = delta.get("content")
                if isinstance(content, str) and content:
                    yield content
        except RequestAbortedError:
            raise
        except Exception:
            if abort_token.is_cancelled():
                raise RequestAbortedError(abort_token.reason or "aborted") from None
            raise
        finally:
            release_fn(clean_done and not abort_token.is_cancelled())


class GeminiNativeChatBackend(ChatBackend):
    """Google AI Studio native `:streamGenerateContent?alt=sse` streaming backend.

    Features:
      - Exact native request format (`systemInstruction`, `contents`, `generationConfig.thinkingConfig`)
        matching local 683ms median TTFT benchmarks (`gemini-3.5-flash-lite` + `thinkingLevel=minimal`).
      - `x-goog-api-key` authentication header (never persists plaintext key).
      - HTTP/1.1 Keep-Alive connection reuse via `KeepAliveHTTPPool`, fully compatible with
        `AbortToken` immediate TCP socket shutdown.
      - Background silent warmup (`warmup()` / `warmup_async()`) to hide the ~1.7s cold start.
    """

    backend_id = "gemini_native"
    display_name = "Gemini 原生（SSE 流式 · Keep-Alive）"
    supports_streaming = True
    local_only = False

    def __init__(self, config: GeminiNativeConfig, *, pool: Optional[KeepAliveHTTPPool] = None):
        self.config = config
        self.pool = pool if pool is not None else KeepAliveHTTPPool()
        self._warm_lock = threading.Lock()
        self._warmed_up: bool = False
        self._warmup_in_progress: bool = False
        self._warmup_ms: Optional[float] = None
        self._warmup_at_ms: Optional[int] = None
        self._warmup_count: int = 0
        self._warmup_status: str = "idle"
        self._warmup_error: str = ""

    def describe(self) -> Dict[str, Any]:
        return {
            "id": self.backend_id,
            "name": self.display_name,
            "supports_streaming": self.supports_streaming,
            "local_only": is_loopback_host(urlsplit(self.config.base_url).hostname),
            "config": self.config.public_dict(),
            "warmup": self.warmup_snapshot(),
        }

    def warmup_snapshot(self) -> Dict[str, Any]:
        with self._warm_lock:
            base = {
                "warmed_up": self._warmed_up,
                "warmup_in_progress": self._warmup_in_progress,
                "warmup_ms": self._warmup_ms,
                "warmup_at_ms": self._warmup_at_ms,
                "warmup_count": self._warmup_count,
                "warmup_status": self._warmup_status,
                "warmup_error": self._warmup_error,
            }
        base.update(self.pool.stats())
        return base

    def _endpoint_url(self) -> str:
        base = validate_http_base_url(self.config.base_url, field_name="gemini_native.base_url")
        model = (self.config.model or DEFAULT_GEMINI_MODEL).strip()
        if ":streamGenerateContent" in base:
            if "alt=sse" in base:
                return base
            sep = "&" if "?" in base else "?"
            return f"{base}{sep}alt=sse"
        if base.endswith(f"/models/{model}"):
            return f"{base}:streamGenerateContent?alt=sse"
        if base.endswith("/models"):
            return f"{base}/{model}:streamGenerateContent?alt=sse"
        return f"{base}/models/{model}:streamGenerateContent?alt=sse"

    def _build_payload(
        self,
        text: str,
        *,
        messages: Optional[List[Dict[str, str]]] = None,
        max_output_tokens: Optional[int] = None,
    ) -> Dict[str, Any]:
        sys_parts: List[str] = []
        contents: List[Dict[str, Any]] = []
        if messages is not None:
            for msg in messages:
                role = str(msg.get("role") or "user").strip().lower()
                content = str(msg.get("content") or "").strip()
                if not content:
                    continue
                if role == "system":
                    sys_parts.append(content)
                else:
                    gem_role = "model" if role in ("assistant", "model") else "user"
                    if contents and contents[-1]["role"] == gem_role:
                        contents[-1]["parts"].append({"text": content})
                    else:
                        contents.append({"role": gem_role, "parts": [{"text": content}]})
        else:
            if self.config.system_prompt:
                sys_parts.append(self.config.system_prompt)
            if text:
                contents.append({"role": "user", "parts": [{"text": text}]})

        if not contents:
            contents.append({"role": "user", "parts": [{"text": text or "你好"}]})

        gen_cfg: Dict[str, Any] = {
            "maxOutputTokens": int(
                max_output_tokens if max_output_tokens is not None else self.config.max_output_tokens
            ),
            "temperature": float(self.config.temperature),
        }
        thinking_cfg: Dict[str, Any] = {}
        if self.config.thinking_level:
            thinking_cfg["thinkingLevel"] = self.config.thinking_level
        if self.config.thinking_budget is not None:
            thinking_cfg["thinkingBudget"] = int(self.config.thinking_budget)
        if thinking_cfg:
            gen_cfg["thinkingConfig"] = thinking_cfg

        body_obj: Dict[str, Any] = {
            "contents": contents,
            "generationConfig": gen_cfg,
        }
        if sys_parts:
            body_obj["systemInstruction"] = {"parts": [{"text": "\n\n".join(sys_parts)}]}
        return body_obj

    @staticmethod
    def _extract_chunk_text(evt: Any) -> str:
        if not isinstance(evt, dict):
            return ""
        cands = evt.get("candidates")
        if not isinstance(cands, list) or not cands:
            return ""
        first = cands[0] if isinstance(cands[0], dict) else {}
        content = first.get("content") if isinstance(first.get("content"), dict) else {}
        parts = content.get("parts") if isinstance(content.get("parts"), list) else []
        out: List[str] = []
        for p in parts:
            if not isinstance(p, dict):
                continue
            if p.get("thought") is True:
                continue
            t = p.get("text")
            if isinstance(t, str) and t:
                out.append(t)
        return "".join(out)

    def stream_reply(
        self,
        text: str,
        *,
        abort_token: AbortToken,
        on_event: Optional[Callable[..., None]] = None,
        messages: Optional[List[Dict[str, str]]] = None,
        max_output_tokens: Optional[int] = None,
        timeout_s: Optional[float] = None,
    ) -> Iterator[str]:
        endpoint = self._endpoint_url()
        api_key, _ = self.config.resolve_api_key()
        body_obj = self._build_payload(
            text,
            messages=messages,
            max_output_tokens=max_output_tokens,
        )
        payload = json.dumps(body_obj, ensure_ascii=False).encode("utf-8")

        headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        }
        if api_key:
            headers["x-goog-api-key"] = api_key

        eff_timeout = float(self.config.timeout_s if timeout_s is None else timeout_s)
        conn, resp, _closer, release_fn, reused = self.pool.open_request(
            endpoint,
            method="POST",
            body=payload,
            headers=headers,
            timeout=eff_timeout,
            abort_token=abort_token,
        )
        if on_event:
            on_event(
                "backend_connect",
                backend=self.backend_id,
                model=self.config.model,
                thinking_level=self.config.thinking_level,
                keep_alive_reused=reused,
            )

        clean_done = False
        try:
            if resp.status != 200:
                err_body = ""
                try:
                    err_body = resp.read(2048).decode("utf-8", "replace").strip()
                except Exception:
                    pass
                raise HTTPStatusError(
                    resp.status,
                    f"Gemini 原生接口返回 HTTP {resp.status}" + (f"：{err_body}" if err_body else ""),
                    body=err_body,
                )

            ctype = (resp.getheader("Content-Type") or "").lower()
            if "application/json" in ctype and "text/event-stream" not in ctype:
                raw = resp.read(2 * 1024 * 1024).decode("utf-8", "replace")
                if abort_token.is_cancelled():
                    raise RequestAbortedError(abort_token.reason)
                clean_done = True
                data = json.loads(raw)
                items = data if isinstance(data, list) else [data]
                for item in items:
                    piece = self._extract_chunk_text(item)
                    if piece:
                        yield piece
                return

            while not abort_token.is_cancelled():
                raw_line = resp.readline()
                if abort_token.is_cancelled():
                    raise RequestAbortedError(abort_token.reason)
                if not raw_line:
                    clean_done = True
                    break
                line = raw_line.decode("utf-8", "replace").strip()
                if not line or line.startswith(":"):
                    continue
                if not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                if not data_str:
                    continue
                if data_str == "[DONE]":
                    clean_done = True
                    break
                try:
                    evt = json.loads(data_str)
                except ValueError:
                    continue
                if isinstance(evt, dict) and evt.get("error"):
                    err_obj = evt["error"]
                    err_code = err_obj.get("code", 500) if isinstance(err_obj, dict) else 500
                    err_msg = err_obj.get("message", str(err_obj)) if isinstance(err_obj, dict) else str(err_obj)
                    if isinstance(err_code, int) and err_code >= 400:
                        raise HTTPStatusError(err_code, f"Gemini 原生流返回错误：{err_msg}")
                    raise RuntimeError(f"Gemini 原生流返回错误：{err_msg}")
                piece = self._extract_chunk_text(evt)
                if piece:
                    yield piece
        except RequestAbortedError:
            raise
        except Exception:
            if abort_token.is_cancelled():
                raise RequestAbortedError(abort_token.reason or "aborted") from None
            raise
        finally:
            release_fn(clean_done and not abort_token.is_cancelled())

    def warmup(self, *, timeout_s: float = 8.0, allow_external: bool = True) -> Dict[str, Any]:
        """Silently warm TLS + HTTP/1.1 Keep-Alive connection to hide Gemini ~1.7s cold start."""
        try:
            endpoint = self._endpoint_url()
        except ValueError as exc:
            with self._warm_lock:
                self._warmup_status = "skipped_unconfigured"
                self._warmup_error = str(exc)
            return self.warmup_snapshot()

        host = urlsplit(endpoint).hostname
        is_local = is_loopback_host(host)
        if not allow_external and not is_local:
            with self._warm_lock:
                self._warmup_status = "skipped_isolated"
                self._warmup_error = ""
            return self.warmup_snapshot()

        api_key, _ = self.config.resolve_api_key()
        if not is_local and not api_key:
            with self._warm_lock:
                self._warmup_status = "skipped_no_key"
                self._warmup_error = ""
            return self.warmup_snapshot()

        with self._warm_lock:
            if self._warmup_in_progress:
                return self.warmup_snapshot()
            self._warmup_in_progress = True
            self._warmup_status = "warming"
            self._warmup_error = ""

        t0 = time.perf_counter()
        try:
            tok = AbortToken(generation=0)
            for _ in self.stream_reply(
                "hi",
                abort_token=tok,
                messages=[{"role": "user", "content": "hi"}],
                max_output_tokens=1,
                timeout_s=max(1.0, float(timeout_s)),
            ):
                pass
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            with self._warm_lock:
                self._warmed_up = True
                self._warmup_ms = elapsed_ms
                self._warmup_at_ms = int(time.time() * 1000)
                self._warmup_count += 1
                self._warmup_status = "ready"
                self._warmup_error = ""
        except Exception as exc:
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            with self._warm_lock:
                self._warmup_ms = elapsed_ms
                self._warmup_status = "failed"
                self._warmup_error = str(exc)[:200]
        finally:
            with self._warm_lock:
                self._warmup_in_progress = False
        return self.warmup_snapshot()

    def warmup_async(self, *, timeout_s: float = 8.0, allow_external: bool = True) -> bool:
        with self._warm_lock:
            if self._warmup_in_progress:
                return False

        def _run() -> None:
            try:
                self.warmup(timeout_s=timeout_s, allow_external=allow_external)
            except Exception:
                pass

        threading.Thread(target=_run, name="gemini-keepalive-warmup", daemon=True).start()
        return True


class OllamaChatBackend(ChatBackend):
    """Local Ollama `/api/chat` NDJSON streaming backend with true HTTP abort."""

    backend_id = "ollama"
    display_name = "Ollama 本地（流式）"
    supports_streaming = True
    local_only = True

    def __init__(self, config: OllamaConfig):
        self.config = config

    def describe(self) -> Dict[str, Any]:
        return {
            "id": self.backend_id,
            "name": self.display_name,
            "supports_streaming": self.supports_streaming,
            "local_only": is_loopback_host(urlsplit(self.config.base_url).hostname),
            "config": self.config.public_dict(),
        }

    def _endpoint_url(self) -> str:
        base = validate_http_base_url(self.config.base_url, field_name="ollama.base_url")
        if base.endswith("/api/chat"):
            return base
        return f"{base}/api/chat"

    def stream_reply(
        self,
        text: str,
        *,
        abort_token: AbortToken,
        on_event: Optional[Callable[..., None]] = None,
        messages: Optional[List[Dict[str, str]]] = None,
    ) -> Iterator[str]:
        endpoint = self._endpoint_url()
        if messages is not None:
            req_messages = [dict(m) for m in messages]
        else:
            req_messages = []
            if self.config.system_prompt:
                req_messages.append({"role": "system", "content": self.config.system_prompt})
            req_messages.append({"role": "user", "content": text})

        payload = json.dumps(
            {
                "model": self.config.model,
                "messages": req_messages,
                "stream": True,
            },
            ensure_ascii=False,
        ).encode("utf-8")

        if on_event:
            on_event("backend_connect", backend=self.backend_id, model=self.config.model)

        conn, resp, closer = open_abortable_http(
            endpoint,
            method="POST",
            body=payload,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/x-ndjson, application/json",
            },
            timeout=self.config.timeout_s,
            abort_token=abort_token,
        )
        try:
            if resp.status != 200:
                err_body = ""
                try:
                    err_body = resp.read(2048).decode("utf-8", "replace").strip()
                except Exception:
                    pass
                raise HTTPStatusError(
                    resp.status,
                    f"Ollama 接口返回 HTTP {resp.status}" + (f"：{err_body}" if err_body else ""),
                    body=err_body,
                )

            while not abort_token.is_cancelled():
                raw_line = resp.readline()
                if abort_token.is_cancelled():
                    raise RequestAbortedError(abort_token.reason)
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", "replace").strip()
                if not line:
                    continue
                try:
                    evt = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(evt, dict):
                    continue
                if evt.get("error"):
                    raise RuntimeError(f"Ollama 返回错误：{evt['error']}")
                msg = evt.get("message")
                if isinstance(msg, dict):
                    content = msg.get("content")
                    if isinstance(content, str) and content:
                        yield content
                if evt.get("done") is True:
                    break
        except RequestAbortedError:
            raise
        except Exception:
            if abort_token.is_cancelled():
                raise RequestAbortedError(abort_token.reason or "aborted") from None
            raise
        finally:
            abort_token.unregister(closer)
            closer()


class OrcaChatBackend(ChatBackend):
    """Adapter descriptor for the default dedicated local Orca voice Chat backend."""

    backend_id = "orca"
    display_name = "Orca 专用语音 Chat（默认）"
    supports_streaming = False
    local_only = True

    def __init__(self, get_chat_info: Callable[[], Dict[str, Any]]):
        self._get_chat_info = get_chat_info

    def describe(self) -> Dict[str, Any]:
        return {
            "id": self.backend_id,
            "name": self.display_name,
            "supports_streaming": self.supports_streaming,
            "local_only": True,
            "config": self._get_chat_info(),
        }

    def stream_reply(
        self,
        text: str,
        *,
        abort_token: AbortToken,
        on_event: Optional[Callable[..., None]] = None,
    ) -> Iterator[str]:
        # Orca execution is orchestrated directly by VoiceCompanionBridge to preserve
        # strict preflight/chat_lock/authorization invariants.
        raise NotImplementedError("OrcaChatBackend executes via VoiceCompanionBridge.orca")


class ChatBackendManager:
    """Thread-safe registry & non-secret config persistence for pluggable chat backends."""

    def __init__(
        self,
        *,
        get_orca_info: Callable[[], Dict[str, Any]],
        config_path: Optional[Path] = None,
    ):
        self._lock = threading.RLock()
        self.config_path = Path(config_path) if config_path is not None else None
        env_backend = os.environ.get("PARASITE_CHAT_BACKEND", "").strip().lower()
        self.active_backend_id: str = (
            env_backend if env_backend in SUPPORTED_CHAT_BACKENDS else DEFAULT_CHAT_BACKEND
        )
        self.openai_config = OpenAICompatConfig.from_env()
        self.ollama_config = OllamaConfig.from_env()
        self.gemini_config = GeminiNativeConfig.from_env()
        self._orca = OrcaChatBackend(get_orca_info)
        self._openai = OpenAICompatChatBackend(self.openai_config)
        self._ollama = OllamaChatBackend(self.ollama_config)
        self._gemini = GeminiNativeChatBackend(self.gemini_config)
        self._load_persisted()

    def _load_persisted(self) -> None:
        if self.config_path is None or not self.config_path.is_file():
            return
        try:
            data = json.loads(self.config_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(data, dict):
            return
        backend = str(data.get("backend") or "").strip().lower()
        if backend in SUPPORTED_CHAT_BACKENDS:
            self.active_backend_id = backend
        oc = data.get("openai_compat")
        if isinstance(oc, dict):
            if isinstance(oc.get("base_url"), str) and oc["base_url"].strip():
                try:
                    self.openai_config.base_url = validate_http_base_url(oc["base_url"])
                except ValueError:
                    pass
            if isinstance(oc.get("model"), str) and oc["model"].strip():
                self.openai_config.model = oc["model"].strip()[:120]
            if isinstance(oc.get("system_prompt"), str) and oc["system_prompt"].strip():
                self.openai_config.system_prompt = oc["system_prompt"].strip()[:800]
            if isinstance(oc.get("reasoning_effort"), str):
                try:
                    self.openai_config.reasoning_effort = validate_reasoning_effort(oc["reasoning_effort"])
                except ValueError:
                    pass
            if "enable_thinking" in oc:
                try:
                    self.openai_config.enable_thinking = parse_optional_bool(oc.get("enable_thinking"))
                except ValueError:
                    pass
        ol = data.get("ollama")
        if isinstance(ol, dict):
            if isinstance(ol.get("base_url"), str) and ol["base_url"].strip():
                try:
                    self.ollama_config.base_url = validate_http_base_url(ol["base_url"])
                except ValueError:
                    pass
            if isinstance(ol.get("model"), str) and ol["model"].strip():
                self.ollama_config.model = ol["model"].strip()[:120]
            if isinstance(ol.get("system_prompt"), str) and ol["system_prompt"].strip():
                self.ollama_config.system_prompt = ol["system_prompt"].strip()[:800]
        gm = data.get("gemini_native")
        if isinstance(gm, dict):
            if isinstance(gm.get("base_url"), str) and gm["base_url"].strip():
                try:
                    self.gemini_config.base_url = validate_http_base_url(gm["base_url"])
                except ValueError:
                    pass
            if isinstance(gm.get("model"), str) and gm["model"].strip():
                self.gemini_config.model = gm["model"].strip()[:120]
            if isinstance(gm.get("system_prompt"), str) and gm["system_prompt"].strip():
                self.gemini_config.system_prompt = gm["system_prompt"].strip()[:800]
            if isinstance(gm.get("thinking_level"), str):
                try:
                    self.gemini_config.thinking_level = validate_thinking_level(gm["thinking_level"])
                except ValueError:
                    pass
            if "thinking_budget" in gm:
                try:
                    self.gemini_config.thinking_budget = parse_optional_nonneg_int(gm.get("thinking_budget"))
                except ValueError:
                    pass

    def _save_persisted_locked(self) -> None:
        """Persist ONLY non-secret backend settings (NEVER writes api_key to disk)."""
        if self.config_path is None:
            return
        payload = {
            "backend": self.active_backend_id,
            "openai_compat": {
                "base_url": self.openai_config.base_url,
                "model": self.openai_config.model,
                "system_prompt": self.openai_config.system_prompt,
                "reasoning_effort": self.openai_config.reasoning_effort,
                "enable_thinking": self.openai_config.enable_thinking,
            },
            "ollama": {
                "base_url": self.ollama_config.base_url,
                "model": self.ollama_config.model,
                "system_prompt": self.ollama_config.system_prompt,
            },
            "gemini_native": {
                "base_url": self.gemini_config.base_url,
                "model": self.gemini_config.model,
                "system_prompt": self.gemini_config.system_prompt,
                "thinking_level": self.gemini_config.thinking_level,
                "thinking_budget": self.gemini_config.thinking_budget,
            },
        }
        try:
            self.config_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.config_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            tmp.replace(self.config_path)
        except OSError:
            pass

    def get_active(self) -> ChatBackend:
        with self._lock:
            if self.active_backend_id == "openai_compat":
                return self._openai
            if self.active_backend_id == "ollama":
                return self._ollama
            if self.active_backend_id == "gemini_native":
                return self._gemini
            return self._orca

    def warmup_if_active_async(self, *, allow_external: bool = True) -> bool:
        with self._lock:
            is_gem = self.active_backend_id == "gemini_native"
        if is_gem:
            return self._gemini.warmup_async(allow_external=allow_external)
        return False

    def close(self) -> None:
        self._openai.pool.close_all()
        self._gemini.pool.close_all()

    def configure(
        self,
        *,
        backend: Optional[str] = None,
        base_url: Optional[str] = None,
        model: Optional[str] = None,
        api_key: Optional[str] = None,
        clear_api_key: bool = False,
        system_prompt: Optional[str] = None,
        reasoning_effort: Optional[str] = None,
        enable_thinking: Any = None,
        thinking_level: Optional[str] = None,
        thinking_budget: Any = None,
        allow_external_warmup: bool = True,
    ) -> Dict[str, Any]:
        trigger_warmup = False
        with self._lock:
            target = (backend or self.active_backend_id).strip().lower()
            if target not in SUPPORTED_CHAT_BACKENDS:
                raise ValueError(
                    f"不支持的对话后端「{target}」，仅支持：{', '.join(SUPPORTED_CHAT_BACKENDS)}"
                )

            if target == "openai_compat":
                if base_url is not None and str(base_url).strip():
                    self.openai_config.base_url = validate_http_base_url(
                        str(base_url), field_name="openai_compat.base_url"
                    )
                if model is not None and str(model).strip():
                    self.openai_config.model = str(model).strip()[:120]
                if clear_api_key:
                    self.openai_config.runtime_api_key = ""
                elif api_key is not None and str(api_key).strip():
                    self.openai_config.runtime_api_key = str(api_key).strip()
                if system_prompt is not None and str(system_prompt).strip():
                    self.openai_config.system_prompt = str(system_prompt).strip()[:800]
                if reasoning_effort is not None:
                    self.openai_config.reasoning_effort = validate_reasoning_effort(str(reasoning_effort))
                if enable_thinking is not None:
                    self.openai_config.enable_thinking = parse_optional_bool(enable_thinking)
            elif target == "ollama":
                if base_url is not None and str(base_url).strip():
                    self.ollama_config.base_url = validate_http_base_url(
                        str(base_url), field_name="ollama.base_url"
                    )
                if model is not None and str(model).strip():
                    self.ollama_config.model = str(model).strip()[:120]
                if system_prompt is not None and str(system_prompt).strip():
                    self.ollama_config.system_prompt = str(system_prompt).strip()[:800]
            elif target == "gemini_native":
                if base_url is not None and str(base_url).strip():
                    self.gemini_config.base_url = validate_http_base_url(
                        str(base_url), field_name="gemini_native.base_url"
                    )
                if model is not None and str(model).strip():
                    self.gemini_config.model = str(model).strip()[:120]
                if clear_api_key:
                    self.gemini_config.runtime_api_key = ""
                elif api_key is not None and str(api_key).strip():
                    self.gemini_config.runtime_api_key = str(api_key).strip()
                if system_prompt is not None and str(system_prompt).strip():
                    self.gemini_config.system_prompt = str(system_prompt).strip()[:800]
                if thinking_level is not None:
                    self.gemini_config.thinking_level = validate_thinking_level(str(thinking_level))
                if thinking_budget is not None:
                    self.gemini_config.thinking_budget = parse_optional_nonneg_int(thinking_budget)
                trigger_warmup = True

            self.active_backend_id = target
            self._save_persisted_locked()
            snap = self.snapshot()
        if trigger_warmup:
            self._gemini.warmup_async(allow_external=allow_external_warmup)
        return snap

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            active = self.get_active()
            return {
                "chat_backend": self.active_backend_id,
                "chat_backend_name": active.display_name,
                "chat_backend_streaming": active.supports_streaming,
                "chat_backends_supported": list(SUPPORTED_CHAT_BACKENDS),
                "chat_backends": [
                    self._orca.describe(),
                    self._openai.describe(),
                    self._ollama.describe(),
                    self._gemini.describe(),
                ],
                "chat_backend_config": {
                    "backend": self.active_backend_id,
                    "openai_compat": self.openai_config.public_dict(),
                    "ollama": self.ollama_config.public_dict(),
                    "gemini_native": self.gemini_config.public_dict(),
                },
            }
