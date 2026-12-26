"""Auto-detection and hidden (no-console) launcher for local Breeze TTS 2 server.

Design guarantees:
- Strictly disabled in isolated test modes (--fake-mic, --offline-breeze, --enable-test-hooks).
- Checks http://127.0.0.1:8080/health bypassing system proxies first.
- If Breeze is already online, reuses it directly and NEVER terminates external Breeze on exit.
- If offline and local breeze-server.exe + model .gguf exist (paths overridable via env vars),
  starts Breeze hidden (CREATE_NO_WINDOW + SW_HIDE, zero black console window) with
  `--host 127.0.0.1 --port 8080 --webui`, working directory set to `v0.1.7-q4`, and logs written there.
"""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Dict, Mapping, Optional, Tuple
from urllib.parse import urlsplit

sys.dont_write_bytecode = True

from breeze_client import BREEZE_BASE_URL, check_health  # noqa: E402

def _default_breeze_root(environ: Optional[Mapping[str, str]] = None) -> Path:
    env = os.environ if environ is None else environ
    local_app_data = (env.get("LOCALAPPDATA") or "").strip()
    base = Path(local_app_data) if local_app_data else (Path.home() / "AppData" / "Local")
    return base / "Programs" / "Breeze-TTS-2"


def _discover_default_breeze_workdir(environ: Optional[Mapping[str, str]] = None) -> Path:
    root = _default_breeze_root(environ)
    preferred = root / "v0.1.7-q4"
    if preferred.is_dir():
        return preferred
    repo_models = Path(__file__).resolve().parent / "models" / "breeze-tts-2"
    if repo_models.is_dir():
        return repo_models
    if root.is_dir():
        for sub in sorted(root.iterdir(), reverse=True):
            if sub.is_dir() and (any(sub.glob("*.gguf")) or any(sub.rglob("breeze-server.exe"))):
                return sub
    return preferred


def _discover_default_breeze_exe(workdir: Path) -> Path:
    preferred = workdir / "breeze-tts-2-v0.1.7-windows-x64-vulkan" / "breeze-server.exe"
    if preferred.is_file():
        return preferred
    direct = workdir / "breeze-server.exe"
    if direct.is_file():
        return direct
    if workdir.is_dir():
        for cand in sorted(workdir.rglob("breeze-server.exe")):
            if cand.is_file():
                return cand
    return preferred


DEFAULT_BREEZE_WORKDIR = _discover_default_breeze_workdir()
DEFAULT_BREEZE_EXE = _discover_default_breeze_exe(DEFAULT_BREEZE_WORKDIR)
DEFAULT_BREEZE_MODEL_NAME = "breeze-tts-2-q4_k.gguf"

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)


def _env_truthy(val: Optional[str], default: bool) -> bool:
    if val is None or val.strip() == "":
        return default
    low = val.strip().lower()
    if low in ("0", "false", "no", "off", "disable", "disabled"):
        return False
    if low in ("1", "true", "yes", "on", "enable", "enabled"):
        return True
    return default


def resolve_breeze_paths(
    env: Optional[Mapping[str, str]] = None,
) -> Tuple[Path, Path, Optional[Path]]:
    """Resolve Breeze executable, working directory, and .gguf model path with env overrides."""
    environ = os.environ if env is None else env
    exe_override = (
        environ.get("PARASITE_BREEZE_EXE")
        or environ.get("BREEZE_SERVER_EXE")
        or ""
    ).strip()
    exe_path = Path(exe_override) if exe_override else DEFAULT_BREEZE_EXE

    workdir_override = (
        environ.get("PARASITE_BREEZE_WORKDIR")
        or environ.get("BREEZE_WORKDIR")
        or ""
    ).strip()
    if workdir_override:
        workdir = Path(workdir_override)
    elif exe_override:
        parent_up = exe_path.parent.parent
        if parent_up.is_dir() and (
            (parent_up / DEFAULT_BREEZE_MODEL_NAME).is_file()
            or (parent_up / "voices").is_dir()
            or any(parent_up.glob("*.gguf"))
        ):
            workdir = parent_up
        else:
            workdir = exe_path.parent
    else:
        workdir = DEFAULT_BREEZE_WORKDIR

    model_override = (
        environ.get("PARASITE_BREEZE_MODEL")
        or environ.get("BREEZE_MODEL_PATH")
        or ""
    ).strip()
    model_path: Optional[Path] = None
    if model_override:
        model_path = Path(model_override)
    else:
        search_dirs = [workdir]
        if exe_path.parent != workdir:
            search_dirs.append(exe_path.parent)
        for d in search_dirs:
            cand = d / DEFAULT_BREEZE_MODEL_NAME
            if cand.is_file():
                model_path = cand
                break
            if d.is_dir():
                ggufs = sorted(d.glob("*.gguf"))
                if ggufs:
                    model_path = ggufs[0]
                    break
        if model_path is None:
            model_path = workdir / DEFAULT_BREEZE_MODEL_NAME

    return exe_path, workdir, model_path


def build_breeze_command(
    exe_path: Path,
    model_path: Path,
    host: str = "127.0.0.1",
    port: int = 8080,
) -> list[str]:
    return [
        str(exe_path),
        str(model_path),
        "--host",
        str(host),
        "--port",
        str(int(port)),
        "--webui",
    ]


def _make_hidden_startupinfo() -> Any:
    if sys.platform != "win32":
        return None
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 0  # SW_HIDE
    return si


class BreezeAutoStarter:
    """Manages local Breeze health check, reuse, hidden auto-launch, and safe teardown."""

    def __init__(
        self,
        base_url: str = BREEZE_BASE_URL,
        *,
        enabled: bool = True,
        disabled_reason: str = "",
        env: Optional[Mapping[str, str]] = None,
        health_checker: Callable[..., Dict[str, Any]] = check_health,
        popen_factory: Callable[..., Any] = subprocess.Popen,
        on_online: Optional[Callable[[Dict[str, Any]], None]] = None,
        poll_interval_s: float = 0.5,
        startup_timeout_s: float = 25.0,
    ):
        self.base_url = base_url.rstrip("/")
        self._env = os.environ if env is None else env
        env_enabled = _env_truthy(self._env.get("PARASITE_BREEZE_AUTOSTART"), True)
        self.enabled = bool(enabled and env_enabled)
        self._disabled_reason = disabled_reason or (
            "disabled_by_env" if not env_enabled else "disabled"
        )
        self.keep_alive = _env_truthy(self._env.get("PARASITE_BREEZE_KEEP_ALIVE"), False)
        self._health_checker = health_checker
        self._popen_factory = popen_factory
        self._on_online = on_online
        self._poll_interval_s = float(poll_interval_s)
        self._startup_timeout_s = float(startup_timeout_s)

        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._proc: Any = None
        self._monitor_thread: Optional[threading.Thread] = None

        exe_path, workdir, model_path = resolve_breeze_paths(self._env)
        self._exe_path = exe_path
        self._workdir = workdir
        self._model_path = model_path

        self._mode: str = "idle" if self.enabled else self._disabled_reason
        self._started_by_parasite: bool = False
        self._online: bool = False
        self._pid: Optional[int] = None
        self._log_path: Optional[Path] = None
        self._err_log_path: Optional[Path] = None
        self._detail: str = (
            "待检测本地 Breeze 服务"
            if self.enabled
            else f"隔离/禁用模式，不自动拉起本地 Breeze（{self._disabled_reason}）"
        )
        self._error: Optional[str] = None

    def _parse_loopback_target(self) -> Optional[Tuple[str, int]]:
        parsed = urlsplit(self.base_url)
        host = parsed.hostname
        if parsed.scheme != "http" or host not in ("127.0.0.1", "localhost", "::1"):
            return None
        port = parsed.port or 80
        norm_host = "127.0.0.1" if host == "localhost" else host
        return norm_host, int(port)

    def ensure_started(self) -> Dict[str, Any]:
        """Check local Breeze health; reuse if online or hidden-launch if offline and installed."""
        with self._lock:
            if not self.enabled:
                self._mode = self._disabled_reason
                self._started_by_parasite = False
                return self.snapshot()

            target = self._parse_loopback_target()
            if target is None:
                self._mode = "unsupported_url"
                self._detail = f"非本机 HTTP Breeze 地址（{self.base_url}），跳过自动拉起"
                return self.snapshot()
            host, port = target

        # Direct loopback health check (bypasses system HTTP proxy)
        health = self._health_checker(self.base_url, timeout=0.6)
        if health.get("online"):
            with self._lock:
                self._mode = "reused_existing"
                self._started_by_parasite = False
                self._online = True
                self._pid = None
                self._error = None
                self._detail = "检测到本地 Breeze 已在线，直接复用（退出时不终止外部 Breeze）"
                return self.snapshot()

        with self._lock:
            exe_path, workdir, model_path = resolve_breeze_paths(self._env)
            self._exe_path = exe_path
            self._workdir = workdir
            self._model_path = model_path

            if not exe_path.is_file():
                self._mode = "missing_binary"
                self._online = False
                self._error = f"未找到本地 breeze-server.exe：{exe_path}"
                self._detail = self._error
                return self.snapshot()

            if model_path is None or not model_path.is_file():
                self._mode = "missing_model"
                self._online = False
                self._error = f"未找到本地 Breeze 模型文件：{model_path}"
                self._detail = self._error
                return self.snapshot()

            if not workdir.is_dir():
                workdir = exe_path.parent
                self._workdir = workdir

            stamp = time.strftime("%Y%m%d-%H%M%S")
            log_path = workdir / f"server-autostart-{stamp}.log"
            err_log_path = workdir / f"server-autostart-{stamp}.err.log"
            cmd = build_breeze_command(exe_path, model_path, host=host, port=port)

            out_f = None
            err_f = None
            try:
                out_f = log_path.open("ab")
                err_f = err_log_path.open("ab")
                kwargs: Dict[str, Any] = {
                    "cwd": str(workdir),
                    "stdin": subprocess.DEVNULL,
                    "stdout": out_f,
                    "stderr": err_f,
                }
                if sys.platform == "win32":
                    kwargs["creationflags"] = CREATE_NO_WINDOW
                    si = _make_hidden_startupinfo()
                    if si is not None:
                        kwargs["startupinfo"] = si
                proc = self._popen_factory(cmd, **kwargs)
            except Exception as exc:
                self._mode = "launch_failed"
                self._online = False
                self._error = f"隐藏拉起 Breeze 失败：{exc}"
                self._detail = self._error
                return self.snapshot()
            finally:
                for fh in (out_f, err_f):
                    if fh is not None:
                        try:
                            fh.close()
                        except Exception:
                            pass

            self._proc = proc
            self._pid = getattr(proc, "pid", None)
            self._log_path = log_path
            self._err_log_path = err_log_path
            self._started_by_parasite = True
            self._online = False
            self._error = None
            self._mode = "starting"
            self._detail = f"已隐藏无黑框拉起本地 Breeze（PID={self._pid}），等待就绪…"

            self._monitor_thread = threading.Thread(
                target=self._wait_for_online,
                name="breeze-autostart-monitor",
                daemon=True,
            )
            self._monitor_thread.start()
            return self.snapshot()

    def _wait_for_online(self) -> None:
        deadline = time.monotonic() + self._startup_timeout_s
        while not self._stop.is_set() and time.monotonic() < deadline:
            proc = self._proc
            if proc is not None and proc.poll() is not None:
                rc = proc.returncode
                with self._lock:
                    self._mode = "exited_early"
                    self._online = False
                    self._error = f"自动拉起的 Breeze 进程提前退出（returncode={rc}），请查看 {self._err_log_path}"
                    self._detail = self._error
                return
            health = self._health_checker(self.base_url, timeout=0.6)
            if health.get("online"):
                with self._lock:
                    self._mode = "started_online"
                    self._online = True
                    self._error = None
                    self._detail = f"本地 Breeze 已由 parasite 隐藏拉起并在线（PID={self._pid}）"
                if self._on_online is not None:
                    try:
                        self._on_online(health)
                    except Exception:
                        pass
                return
            self._stop.wait(self._poll_interval_s)

        if not self._stop.is_set():
            with self._lock:
                if self._mode == "starting":
                    self._mode = "start_timeout"
                    self._error = f"等待自动拉起的 Breeze 就绪超时（>{int(self._startup_timeout_s)}s）"
                    self._detail = self._error

    def shutdown(self) -> None:
        """Cleanly terminate Breeze ONLY if parasite spawned it (never kills external Breeze)."""
        self._stop.set()
        with self._lock:
            proc = self._proc
            should_stop = bool(proc is not None and self._started_by_parasite and not self.keep_alive)
        if not should_stop:
            return
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3.0)
                except Exception:
                    try:
                        proc.kill()
                        proc.wait(timeout=2.0)
                    except Exception:
                        pass
        finally:
            with self._lock:
                self._mode = "stopped_on_exit"
                self._online = False
                self._proc = None

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "enabled": self.enabled,
                "mode": self._mode,
                "started_by_parasite": self._started_by_parasite,
                "managed": bool(self._started_by_parasite and not self.keep_alive),
                "online": self._online,
                "url": self.base_url,
                "exe_path": str(self._exe_path),
                "workdir": str(self._workdir),
                "model_path": str(self._model_path) if self._model_path else None,
                "pid": self._pid,
                "log_path": str(self._log_path) if self._log_path else None,
                "err_log_path": str(self._err_log_path) if self._err_log_path else None,
                "detail": self._detail,
                "error": self._error,
            }
