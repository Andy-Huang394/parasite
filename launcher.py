"""Standalone Windows desktop launcher for Orca Voice Companion UI.

- Single-instance lock (companion.lock) prevents duplicate windows.
- Starts local 127.0.0.1 aiohttp server + launches standalone Edge --app window
  (with Chrome fallback) using an isolated runtime profile so closing the window
  immediately exits the browser process and tears down the Python backend cleanly.
- Zero leftover background voice processes, zero autostart registration.
"""

from __future__ import annotations

import argparse
import asyncio
import msvcrt
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Optional

sys.dont_write_bytecode = True

PROJECT_DIR = Path(__file__).resolve().parent
WINDOW_TITLE = "parasite"

BROWSER_CANDIDATES = [
    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
    Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
    Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
    Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
]


def find_browser() -> Optional[Path]:
    for cand in BROWSER_CANDIDATES:
        if cand.is_file():
            return cand
    for name in ("msedge.exe", "chrome.exe"):
        found = shutil.which(name)
        if found:
            return Path(found)
    return None


async def run_app(args: argparse.Namespace) -> int:
    from breeze_autostart import BreezeAutoStarter
    from server import CompanionServer

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()

    def request_stop() -> None:
        if not loop.is_closed():
            loop.call_soon_threadsafe(stop_event.set)

    is_isolated_test = bool(args.fake_mic or args.offline_breeze or args.enable_test_hooks)
    autostart_enabled = not (is_isolated_test or args.no_breeze_autostart)
    autostart_disabled_reason = (
        "disabled_test_mode"
        if is_isolated_test
        else ("disabled_by_flag" if args.no_breeze_autostart else "")
    )

    server_holder: dict[str, CompanionServer] = {}
    frameless_win = None
    frameless_thread: Optional[threading.Thread] = None

    def _on_breeze_online(health: dict) -> None:
        srv = server_holder.get("server")
        if srv is not None:
            srv.notify_breeze_autostart_online(health)

    breeze_autostarter = BreezeAutoStarter(
        base_url=args.breeze_url,
        enabled=autostart_enabled,
        disabled_reason=autostart_disabled_reason,
        on_online=_on_breeze_online,
    )
    breeze_state = await asyncio.to_thread(breeze_autostarter.ensure_started)
    if autostart_enabled:
        print(
            f"[orca-voice-companion] breeze autostart: {breeze_state.get('mode')} ({breeze_state.get('detail')})",
            flush=True,
        )

    def _get_host_runtime_status() -> dict:
        if frameless_win is not None:
            return frameless_win.get_runtime_status()
        return {
            "global_hotkey": {
                "enabled": False,
                "ready": False,
                "hook_installed": False,
                "ptt_key": "F8",
                "toggle_hotkey": "Ctrl+Alt+Space",
                "toggle_registered": False,
                "toggle_backend": "disabled",
                "single_source_dedupe": True,
                "ptt_held": False,
                "deduped_events": 0,
                "error": None,
            },
            "tray": {
                "enabled": False,
                "ready": False,
                "icon_added": False,
                "visible": False,
                "window_visible": False,
                "icon_loaded": False,
                "icon_source": "disabled",
                "icon_path": str(PROJECT_DIR / "web" / "assets" / "parasite.ico"),
                "menu_items": ["显示/隐藏 parasite", "退出 parasite"],
                "error": None,
            },
            "window_icon": {
                "loaded": False,
                "source": "disabled",
                "path": str(PROJECT_DIR / "web" / "assets" / "parasite.ico"),
                "small_handle": False,
                "big_handle": False,
            },
        }

    server = CompanionServer(
        project_dir=PROJECT_DIR,
        host="127.0.0.1",
        port=args.port,
        enable_test_hooks=args.enable_test_hooks,
        skip_asr_warm=args.skip_asr_warm,
        fake_mic=args.fake_mic,
        breeze_base_url=args.breeze_url,
        presets_path=Path(args.presets_path) if args.presets_path else None,
        policy_path=Path(args.policy_path) if args.policy_path else None,
        allow_filler_warm=not is_isolated_test,
        on_shutdown_requested=request_stop,
        get_breeze_autostart_status=breeze_autostarter.snapshot,
        get_host_runtime_status=_get_host_runtime_status,
    )
    server_holder["server"] = server
    runner = await server.start()
    url = f"http://127.0.0.1:{server.actual_port}/"
    print(f"[orca-voice-companion] listening at {url}", flush=True)

    browser_proc: Optional[subprocess.Popen] = None
    profile_dir: Optional[Path] = None

    def launch_framed_browser() -> None:
        nonlocal browser_proc, profile_dir
        browser = find_browser()
        if browser is None:
            print("[orca-voice-companion] 未找到 Microsoft Edge 或 Chrome，请手动打开：", url, flush=True)
            return
        profile_dir = Path(tempfile.mkdtemp(prefix="orca-voice-ui-profile-"))
        cmd = [
            str(browser),
            f"--app={url}",
            f"--user-data-dir={profile_dir}",
            f"--window-size={args.width},{args.height}",
            "--autoplay-policy=no-user-gesture-required",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-features=TranslateUI",
        ]
        browser_proc = subprocess.Popen(cmd, cwd=str(PROJECT_DIR))
        print(f"[orca-voice-companion] launched standalone window PID={browser_proc.pid} ({browser.name})", flush=True)

        def watch_browser() -> None:
            browser_proc.wait()
            request_stop()

        threading.Thread(target=watch_browser, daemon=True).start()

    if not args.no_browser:
        if args.framed:
            launch_framed_browser()
        else:
            from frameless_host import FramelessWebViewWindow, WebView2UnavailableError, find_webview2_dll

            if find_webview2_dll() is None:
                print("[orca-voice-companion] 未检测到 WebView2 Runtime，自动回退到 --framed Edge --app 窗口。", flush=True)
                launch_framed_browser()
            else:
                profile_dir = Path(tempfile.mkdtemp(prefix="orca-voice-wv2-profile-"))
                ready_evt = threading.Event()
                init_err: list[BaseException] = []

                def on_win_ready(hwnd: int) -> None:
                    print(f"[orca-voice-companion] launched frameless window HWND={hwnd} (WebView2)", flush=True)
                    ready_evt.set()

                frameless_win = FramelessWebViewWindow(
                    url=url,
                    title=args.title or WINDOW_TITLE,
                    width_dip=args.width,
                    height_dip=args.height,
                    user_data_dir=profile_dir,
                    zoom_factor=args.zoom,
                    topmost=args.topmost,
                    enable_global_hotkey=not (is_isolated_test or args.no_global_hotkey),
                    enable_tray=not (is_isolated_test or args.no_tray),
                    on_ready=on_win_ready,
                )
                if not is_isolated_test:
                    server.bridge.set_window_handoff_callbacks(
                        on_switch_to_orca=frameless_win.yield_to_orca,
                        on_restore_parasite=frameless_win.restore_parasite_foreground,
                    )

                def run_frameless_thread() -> None:
                    try:
                        frameless_win.run()
                    except WebView2UnavailableError as exc:
                        init_err.append(exc)
                    except BaseException as exc:
                        init_err.append(exc)
                    finally:
                        ready_evt.set()
                        if not init_err:
                            request_stop()

                frameless_thread = threading.Thread(target=run_frameless_thread, daemon=True)
                frameless_thread.start()
                await asyncio.to_thread(ready_evt.wait, 12.0)
                if init_err:
                    print(f"[orca-voice-companion] 无边框窗口初始化失败（{init_err[0]}），自动回退到 --framed Edge --app 窗口。", flush=True)
                    frameless_win = None
                    frameless_thread = None
                    launch_framed_browser()

    try:
        await stop_event.wait()
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        if frameless_win is not None:
            try:
                frameless_win.close_async()
            except Exception:
                pass
        server.bridge.shutdown()
        try:
            await server.close_clients()
        except Exception:
            pass
        await runner.cleanup()
        breeze_autostarter.shutdown()
        if frameless_thread is not None and frameless_thread.is_alive():
            frameless_thread.join(timeout=4.0)
        if browser_proc and browser_proc.poll() is None:
            try:
                browser_proc.terminate()
                browser_proc.wait(timeout=3)
            except Exception:
                try:
                    browser_proc.kill()
                except Exception:
                    pass
        if profile_dir and profile_dir.exists():
            # Best-effort cleanup of transient isolated browser profile
            for _ in range(5):
                try:
                    shutil.rmtree(profile_dir, ignore_errors=False)
                    break
                except Exception:
                    time.sleep(0.2)
            shutil.rmtree(profile_dir, ignore_errors=True)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="parasite Standalone Desktop Window")
    parser.add_argument("--port", type=int, default=0, help="Local 127.0.0.1 port (0 = ephemeral)")
    parser.add_argument("--width", type=int, default=1180, help="Initial window width (default 1180 wide console)")
    parser.add_argument("--height", type=int, default=720, help="Initial window height")
    parser.add_argument("--no-browser", action="store_true", help="Run local server only (for automated tests)")
    parser.add_argument("--framed", action="store_true", help="Fallback to standard OS-framed Edge --app window")
    parser.add_argument("--zoom", type=float, default=1.0, help="Initial WebView2 zoom factor (e.g. 2.0 for 200%% test)")
    parser.add_argument("--topmost", action="store_true", help="Keep frameless floating window always on top")
    parser.add_argument("--title", type=str, default=WINDOW_TITLE, help="Standalone window title")
    parser.add_argument("--enable-test-hooks", action="store_true", help="Enable deterministic test endpoints")
    parser.add_argument("--skip-asr-warm", action="store_true", help="Skip Whisper warm-up (for fast UI tests)")
    parser.add_argument("--fake-mic", action="store_true", help="Use in-memory fake microphone stub (never opens WinMM hardware)")
    parser.add_argument("--offline-breeze", action="store_true", help="Isolated offline Breeze mode (never auto-launches real Breeze)")
    parser.add_argument("--no-breeze-autostart", action="store_true", help="Disable automatic hidden Breeze launch")
    parser.add_argument("--no-global-hotkey", action="store_true", help="Disable system-level Win32 global hotkey hook")
    parser.add_argument("--no-tray", action="store_true", help="Disable Win32 system tray icon")
    parser.add_argument("--breeze-url", type=str, default="http://127.0.0.1:8080", help="Local Breeze HTTP base URL")
    parser.add_argument("--presets-path", type=str, default="", help="Optional custom presets JSON path (for isolated tests)")
    parser.add_argument("--policy-path", type=Path, help="Override local conversation preference file for isolated tests")
    parser.add_argument("--no-lock", action="store_true", help="Disable single-instance lock (for isolated tests)")
    args = parser.parse_args()
    if args.policy_path and not args.fake_mic:
        parser.error("--policy-path requires --fake-mic")

    def _handle_sig(_sig, _frame):
        raise KeyboardInterrupt()

    signal.signal(signal.SIGINT, _handle_sig)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_sig)

    if args.no_lock:
        return asyncio.run(run_app(args))

    lock_path = PROJECT_DIR / "companion.lock"
    with lock_path.open("a+b") as lock_file:
        lock_file.seek(0)
        try:
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            print("parasite 窗口已在运行中（单实例保护，未重复打开）。", flush=True)
            return 2
        try:
            return asyncio.run(run_app(args))
        finally:
            try:
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
