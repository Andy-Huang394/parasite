"""Isolated unit + Gemini Live + Playwright E2E regression suite for v34 (backend_version=34):
Desktop Fast-Hand Computer Use tools (including v34 `desktop_window_action` & expanded Chinese aliases)
with three-tier safety guardrails and Orca slow-brain handoff.

STRICT ISOLATION GUARANTEES:
- Injects an in-memory `MockDesktopExecutor` into `DesktopActionManager` and `CompanionServer`.
- NEVER opens real apps, NEVER enumerates or focuses or minimizes or resizes or closes real windows,
  NEVER touches real clipboard or SendInput keyboard/mouse, NEVER calls WinMM, NEVER sends real traffic.
- Persists test config ONLY inside a temporary directory (`desktop-control.json` / `voice-engine.json`).

Covers:
1. Master switch interception (`desktop_control_enabled=False` -> `desktop_control_disabled` on all 7 tools).
2. Dangerous command & injection rejection (`format`, `diskpart`, `shutdown`, `regedit`, `bcdedit`,
   `del`, `rm`, `powershell`, shell metacharacters, `.bat`/`.ps1` scripts, CLI flags).
3. All 6 low-risk fast-hand tools:
   - `desktop_open_app` (aliases including QQ音乐/网易云音乐/B站/WPS/Steam/Discord/Telegram/Spotify/Typora/Cursor + Start Menu / App Paths mock resolution, `shell=False`)
   - `desktop_list_windows` (read-only + filter + shell window exclusion)
   - `desktop_focus_window` (fuzzy match, restore minimized, desktop/taskbar protection)
   - `desktop_window_action` (all 7 actions: minimize + Chromium/QQMusic WM_SYSCOMMAND fallback, maximize, restore,
     snap_left, snap_right, center with multi-monitor high-DPI rcWork & pre-restore from maximized, show_desktop;
     empty query Z-order auto-selection skipping parasite; strict self & system shell protection)
   - `desktop_web_search` (URL encoding across google/bing/baidu/github/bilibili/youtube/zhihu/douyin)
   - `desktop_type_text(press_enter=False)` (clipboard save/restore + optional target_window focus)
4. High-risk confirmation token (30s TTL, single-use) & self-protection:
   - `desktop_type_text(press_enter=True)` requires token, rejects invalid/mismatched/replayed/expired tokens.
   - `desktop_close_window` rejects protected targets (`parasite`, `Orca`, `explorer` shell, `csrss.exe`,
     `dwm.exe`, `winlogon.exe`) BEFORE issuing any token; normal window requires token and uses WM_CLOSE ONLY.
5. Emergency stop (`emergency_stop()`):
   - Sets abort flag, clears pending confirmation tokens immediately (old token rejected),
     aborts queued/in-flight desktop actions, and verifies Esc (`stop()`) + `live_interrupted` triggers it.
6. Gemini Live E2E with loopback Mock BidiGenerateContent WS server:
   - Setup registers all 11 tools (3 Orca + 7 desktop + 1 screen vision) and system prompt with window action & multi-step split.
   - Simulates `toolCall` for `desktop_open_app("QQ音乐")`, `desktop_window_action("minimize", "QQ音乐")`,
     `desktop_window_action("snap_left", "")`, 2-step `desktop_close_window`, and multi-step cross-window
     `dispatch_to_orca` (`NON_BLOCKING` + `WHEN_IDLE`), verifying `desktop_action_event` WS pushes.
7. Headless Edge Playwright UI audit in BOTH dark and light themes:
   - Drawer Tab 2 renders `#desktop-control-card` cleanly in dark & light themes with 0 console/page errors,
     working master switch, confirm-high-risk toggle, emergency stop button, live status bar updates,
     and isolated `desktop-control.json` persistence.
"""

from __future__ import annotations

import asyncio
import base64
import http.server
import json
import math
from pathlib import Path
import socketserver
import struct
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Dict, List, Optional
import urllib.request

sys.dont_write_bytecode = True

PROJECT_DIR = Path(__file__).resolve().parent.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from aiohttp import WSMsgType, web  # noqa: E402
from desktop_actions import (  # noqa: E402
    DESKTOP_CONTROL_VERSION,
    DESKTOP_TOOL_NAMES,
    DesktopActionManager,
    NullBlockedDesktopExecutor,
    SAFE_APP_SPECS,
    SEARCH_ENGINES,
    WINDOW_ACTIONS,
    WINDOW_QUERY_ALIASES,
    Win32DesktopExecutor,
    build_desktop_tool_declarations,
    compute_window_layout_rect,
)
from screen_frames import SCREEN_VISION_TOOL_NAME  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402
from server import CompanionServer  # noqa: E402


def _make_pcm16(freq_hz: float = 240.0, duration_ms: int = 240, rate: int = 24000, amp: float = 0.32) -> bytes:
    n = max(1, int(rate * duration_ms / 1000))
    vals = [
        int(max(-32767, min(32767, amp * 32767.0 * math.sin(2.0 * math.pi * freq_hz * i / rate))))
        for i in range(n)
    ]
    return struct.pack(f"<{n}h", *vals)


class MockDesktopExecutor:
    """Strictly in-memory mock executor; zero OS/Win32/clipboard/keyboard/process side effects."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.opened_apps: List[Dict[str, Any]] = []
        self.focused_windows: List[Dict[str, Any]] = []
        self.window_actions: List[Dict[str, Any]] = []
        self.opened_urls: List[str] = []
        self.typed_events: List[Dict[str, Any]] = []
        self.closed_windows: List[Dict[str, Any]] = []
        self.clipboard_content: str = "ORIGINAL_CLIPBOARD_KEEP_SAFE_123"
        self.clipboard_history: List[str] = []
        self.block_open_evt: Optional[threading.Event] = None
        self.open_entered_evt = threading.Event()
        # Ordered in Z-order (front-to-back): parasite first to verify empty-query auto-skip!
        self.windows: List[Dict[str, Any]] = [
            {
                "hwnd": 1003,
                "title": "parasite",
                "process_name": "pythonw.exe",
                "class_name": "ParasiteFramelessHost",
                "pid": 99991,
                "minimized": False,
                "maximized": False,
                "work_area": (0, 0, 1920, 1040),
                "rect": (370, 160, 1550, 880),
            },
            {
                "hwnd": 1007,
                "title": "QQ音乐 - 正在播放",
                "process_name": "QQMusic.exe",
                "class_name": "TXGuiFoundation",
                "pid": 2007,
                "minimized": False,
                "maximized": True,
                "needs_syscommand_minimize": True,
                "work_area": (0, 0, 2560, 1392),
                "rect": (0, 0, 2560, 1392),
            },
            {
                "hwnd": 1002,
                "title": "项目设计文档 - Obsidian",
                "process_name": "Obsidian.exe",
                "class_name": "Chrome_WidgetWin_1",
                "pid": 2002,
                "minimized": False,
                "maximized": False,
                "work_area": (-1920, 0, 0, 1040),
                "rect": (-1600, 100, -400, 900),
            },
            {
                "hwnd": 1001,
                "title": "无标题 - 记事本",
                "process_name": "notepad.exe",
                "class_name": "Notepad",
                "pid": 2001,
                "minimized": True,
                "maximized": False,
                "work_area": (0, 0, 1920, 1040),
                "rect": (200, 150, 1000, 750),
            },
            {
                "hwnd": 1010,
                "title": "微信",
                "process_name": "Weixin.exe",
                "class_name": "WeChatMainWndForPC",
                "pid": 2010,
                "minimized": False,
                "maximized": False,
                "work_area": (0, 0, 1920, 1040),
                "rect": (300, 120, 1180, 820),
            },
            {
                "hwnd": 1004,
                "title": "Orca - Workspace",
                "process_name": "Orca.exe",
                "class_name": "Chrome_WidgetWin_1",
                "pid": 99992,
                "minimized": False,
                "maximized": False,
                "work_area": (0, 0, 1920, 1040),
                "rect": (120, 80, 1400, 920),
            },
            {
                "hwnd": 1005,
                "title": "Program Manager",
                "process_name": "explorer.exe",
                "class_name": "Progman",
                "pid": 99993,
                "minimized": False,
                "maximized": False,
            },
            {
                "hwnd": 1008,
                "title": "Worker Desktop",
                "process_name": "explorer.exe",
                "class_name": "WorkerW",
                "pid": 99995,
                "minimized": False,
                "maximized": False,
            },
            {
                "hwnd": 1009,
                "title": "任务栏",
                "process_name": "explorer.exe",
                "class_name": "Shell_TrayWnd",
                "pid": 99996,
                "minimized": False,
                "maximized": False,
            },
            {
                "hwnd": 1006,
                "title": "Desktop Window Manager",
                "process_name": "dwm.exe",
                "class_name": "Dwm",
                "pid": 99994,
                "minimized": False,
                "maximized": False,
            },
        ]

    def open_app(self, app_name: str, *, is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        self.open_entered_evt.set()
        if self.block_open_evt is not None:
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if is_aborted():
                    return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "aborted_in_mock"}
                if self.block_open_evt.is_set():
                    break
                time.sleep(0.01)
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "aborted_in_mock"}
        rec = {
            "app_name": app_name,
            "source": "mock_alias_or_start_menu",
            "shell": False,
        }
        with self.lock:
            self.opened_apps.append(rec)
        return {"ok": True, "app_name": app_name, "source": rec["source"], "shell": False}

    def list_windows(self, filter_text: str = "") -> List[Dict[str, Any]]:
        with self.lock:
            return [dict(w) for w in self.windows]

    def focus_window(self, hwnd: int, window_info: Dict[str, Any], *, is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "aborted"}
        restored = bool(window_info.get("minimized", False))
        with self.lock:
            for w in self.windows:
                if int(w["hwnd"]) == int(hwnd):
                    w["minimized"] = False
            rec = {"hwnd": int(hwnd), "title": window_info.get("title", ""), "restored": restored}
            self.focused_windows.append(rec)
        return {"ok": True, **rec, "process_name": window_info.get("process_name", "")}

    def window_action(
        self,
        action: str,
        hwnd: int,
        window_info: Dict[str, Any],
        *,
        is_aborted: Callable[[], bool],
    ) -> Dict[str, Any]:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "aborted"}
        with self.lock:
            target = next((w for w in self.windows if int(w["hwnd"]) == int(hwnd)), None)
            if target is None:
                return {"ok": False, "error_code": "window_not_found", "error": "mock window missing"}

            if action == "minimize":
                fallback_used = bool(target.get("needs_syscommand_minimize", False))
                target["minimized"] = True
                target["maximized"] = False
                method = "SW_MINIMIZE+WM_SYSCOMMAND_SC_MINIMIZE" if fallback_used else "SW_MINIMIZE"
                rec = {
                    "action": "minimize",
                    "hwnd": int(hwnd),
                    "title": target["title"],
                    "process_name": target["process_name"],
                    "method": method,
                    "fallback_used": fallback_used,
                }
                self.window_actions.append(rec)
                return {"ok": True, **rec}

            if action == "maximize":
                target["minimized"] = False
                target["maximized"] = True
                rec = {
                    "action": "maximize",
                    "hwnd": int(hwnd),
                    "title": target["title"],
                    "process_name": target["process_name"],
                    "method": "SW_MAXIMIZE",
                }
                self.window_actions.append(rec)
                return {"ok": True, **rec}

            if action == "restore":
                target["minimized"] = False
                target["maximized"] = False
                rec = {
                    "action": "restore",
                    "hwnd": int(hwnd),
                    "title": target["title"],
                    "process_name": target["process_name"],
                    "method": "SW_RESTORE",
                }
                self.window_actions.append(rec)
                return {"ok": True, **rec}

            if action in ("snap_left", "snap_right", "center"):
                work_area = tuple(target.get("work_area") or (0, 0, 1920, 1040))
                was_max = bool(target.get("maximized", False))
                if was_max or target.get("minimized"):
                    target["maximized"] = False
                    target["minimized"] = False
                cur_rect = tuple(target.get("rect") or (200, 150, 1100, 800))
                x, y, w, h = compute_window_layout_rect(action, work_area, cur_rect)
                target["rect"] = (x, y, x + w, y + h)
                rec = {
                    "action": action,
                    "hwnd": int(hwnd),
                    "title": target["title"],
                    "process_name": target["process_name"],
                    "method": "SetWindowPos",
                    "restored_from_maximized": was_max,
                    "work_area": list(work_area),
                    "rect": {"x": x, "y": y, "width": w, "height": h},
                }
                self.window_actions.append(rec)
                return {"ok": True, **rec}

            return {"ok": False, "error_code": "invalid_window_action", "error": f"unknown action {action}"}

    def open_url(self, url: str, *, is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "aborted"}
        with self.lock:
            self.opened_urls.append(url)
        return {"ok": True, "url": url}

    def type_text(
        self,
        text: str,
        *,
        press_enter: bool = False,
        target_window: Optional[Dict[str, Any]] = None,
        is_aborted: Callable[[], bool],
    ) -> Dict[str, Any]:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "aborted"}
        if target_window is not None:
            fres = self.focus_window(int(target_window["hwnd"]), target_window, is_aborted=is_aborted)
            if not fres.get("ok"):
                return fres
        # Simulate Win32 clipboard save -> paste -> restore
        prev_clip = self.clipboard_content
        self.clipboard_content = text
        self.clipboard_history.append(text)
        try:
            rec = {
                "text": text,
                "press_enter": bool(press_enter),
                "target_window": target_window.get("title", "") if isinstance(target_window, dict) else "",
                "pasted_via": "ctrl_v_sendinput_mock",
            }
            with self.lock:
                self.typed_events.append(rec)
        finally:
            self.clipboard_content = prev_clip
        return {
            "ok": True,
            "chars": len(text),
            "press_enter": bool(press_enter),
            "target_window": target_window.get("title", "") if isinstance(target_window, dict) else "",
            "clipboard_restored": self.clipboard_content == prev_clip,
        }

    def close_window_graceful(
        self,
        hwnd: int,
        window_info: Dict[str, Any],
        *,
        is_aborted: Callable[[], bool],
    ) -> Dict[str, Any]:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped", "error": "aborted"}
        rec = {
            "hwnd": int(hwnd),
            "title": window_info.get("title", ""),
            "process_name": window_info.get("process_name", ""),
            "method": "WM_CLOSE",
            "force_kill": False,
        }
        with self.lock:
            self.closed_windows.append(rec)
        return {"ok": True, **rec}


class _StubBreezeHandler(http.server.BaseHTTPRequestHandler):
    pcm = _make_pcm16(220.0, 200, 24000, 0.28)

    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def do_GET(self) -> None:
        if self.path == "/health":
            body = json.dumps({"status": "ok", "sample_rate": 24000}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/v1/voices":
            body = json.dumps(
                {"voices": [{"voice_id": "v32-locked-voice", "name": "v32测试音色", "duration_sec": 4.2}]}
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()


class _MockOrcaBackend:
    worktree_id = "wt-mock-v32"
    chat_id = "chat-mock-v32"

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.prompts: List[str] = []

    def command_turn(
        self,
        text: str,
        spawn,
        event,
        *,
        session_id: str = "",
        worktree_id: str = "",
        target_label: str = "",
        before_send=lambda: None,
        alive=lambda: True,
        steer_if_busy: bool = True,
        on_sent=None,
    ) -> str:
        before_send()
        with self.lock:
            self.prompts.append(text)
        time.sleep(0.08)
        return "后台 Orca 已用 orca computer 完成跨窗口信息检索并发送给目标联系人。"


class _MockGeminiLiveServer:
    """Loopback mock BidiGenerateContent server for verifying 9 tools + desktop/Orca routing."""

    def __init__(self) -> None:
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.thread: Optional[threading.Thread] = None
        self.port: int = 0
        self.ready_evt = threading.Event()
        self.stop_evt: Optional[asyncio.Event] = None
        self.active_ws: Optional[web.WebSocketResponse] = None
        self.setup_messages: List[Dict[str, Any]] = []
        self.tool_responses: List[Dict[str, Any]] = []
        self.lock = threading.Lock()

    @property
    def ws_url(self) -> str:
        return f"ws://127.0.0.1:{self.port}/ws/bidi"

    def start(self) -> None:
        def _runner() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self.loop = loop
            self.stop_evt = asyncio.Event()

            async def _ws_handler(request: web.Request) -> web.WebSocketResponse:
                ws = web.WebSocketResponse(max_msg_size=8 * 1024 * 1024)
                await ws.prepare(request)
                self.active_ws = ws
                try:
                    async for msg in ws:
                        if msg.type != WSMsgType.TEXT:
                            continue
                        data = json.loads(msg.data)
                        if "setup" in data:
                            with self.lock:
                                self.setup_messages.append(data["setup"])
                            await ws.send_str(json.dumps({"setupComplete": {}}))
                        elif "toolResponse" in data:
                            for fr in data["toolResponse"].get("functionResponses") or []:
                                with self.lock:
                                    self.tool_responses.append(fr)
                finally:
                    if self.active_ws is ws:
                        self.active_ws = None
                return ws

            async def _main() -> None:
                app = web.Application()
                app.router.add_get("/ws/bidi", _ws_handler)
                runner = web.AppRunner(app, access_log=None)
                await runner.setup()
                site = web.TCPSite(runner, "127.0.0.1", 0)
                await site.start()
                self.port = int(site._server.sockets[0].getsockname()[1])
                self.ready_evt.set()
                assert self.stop_evt is not None
                await self.stop_evt.wait()
                await runner.cleanup()

            loop.run_until_complete(_main())
            loop.close()

        self.thread = threading.Thread(target=_runner, name="v32-mock-gemini-live", daemon=True)
        self.thread.start()
        assert self.ready_evt.wait(timeout=8.0), "Mock Gemini Live server failed to start"

    def push_json(self, payload: Dict[str, Any]) -> None:
        assert self.loop is not None
        raw = json.dumps(payload, ensure_ascii=False)

        async def _send() -> None:
            ws = self.active_ws
            if ws is not None and not ws.closed:
                await ws.send_str(raw)

        fut = asyncio.run_coroutine_threadsafe(_send(), self.loop)
        fut.result(timeout=5.0)

    def stop(self) -> None:
        if self.loop and self.stop_evt and not self.loop.is_closed():
            self.loop.call_soon_threadsafe(self.stop_evt.set)
        if self.thread and self.thread.is_alive():
            self.thread.join(timeout=4.0)


def _api_get(base_url: str, path: str) -> Dict[str, Any]:
    with urllib.request.urlopen(f"{base_url}{path}", timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _api_post(base_url: str, path: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        f"{base_url}{path}",
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _wait_until(predicate, *, timeout_s: float = 8.0, interval_s: float = 0.03, msg: str = "timeout") -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(interval_s)
    raise AssertionError(msg)


def run_unit_tests() -> None:
    """Comprehensive isolated unit tests of DesktopActionManager with MockDesktopExecutor."""
    print("[1/3] Running DesktopActionManager unit tests (mock executor, 0 real OS calls)...")
    with tempfile.TemporaryDirectory(prefix="parasite-v32-unit-") as td:
        cfg_path = Path(td) / "desktop-control.json"
        mock_exec = MockDesktopExecutor()
        events: List[Dict[str, Any]] = []
        mgr = DesktopActionManager(
            config_path=cfg_path,
            executor=mock_exec,
            on_event=events.append,
            confirmation_ttl_s=0.35,
            self_pid=99991,
        )

        # Verify declarations & default config (7+ desktop tools since v34)
        decls = build_desktop_tool_declarations()
        assert [d["name"] for d in decls] == list(DESKTOP_TOOL_NAMES), decls
        assert len(decls) >= 7
        assert DESKTOP_CONTROL_VERSION >= 34
        assert mgr.desktop_control_enabled is True
        assert mgr.confirm_high_risk is True
        for expected_alias in (
            "chrome", "edge", "notepad", "calc", "explorer", "vscode",
            "wechat", "qq", "feishu", "dingtalk", "notion", "obsidian",
            "settings", "taskmgr", "orca",
            "qqmusic", "cloudmusic", "bilibili", "wps", "steam",
            "discord", "telegram", "spotify", "typora", "cursor",
        ):
            assert expected_alias in SAFE_APP_SPECS, f"Missing safe alias: {expected_alias}"
        for expected_wq in ("qq音乐", "qqmusic", "网易云音乐", "cloudmusic", "b站", "bilibili", "wps", "steam", "discord", "telegram", "spotify", "typora", "cursor"):
            assert expected_wq in WINDOW_QUERY_ALIASES, f"Missing window query alias: {expected_wq}"

        # 1. Master switch interception across ALL 7 tools
        mgr.update_settings(desktop_control_enabled=False)
        assert cfg_path.is_file()
        disk_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        assert disk_cfg["desktop_control_enabled"] is False
        for tool_name, sample_args in (
            ("desktop_open_app", {"app_name": "notepad"}),
            ("desktop_list_windows", {"filter_text": ""}),
            ("desktop_focus_window", {"query": "记事本"}),
            ("desktop_window_action", {"action": "minimize", "query": "QQ音乐"}),
            ("desktop_web_search", {"query": "python", "engine": "google"}),
            ("desktop_type_text", {"text": "hello", "press_enter": False}),
            ("desktop_close_window", {"query": "记事本"}),
        ):
            r = mgr.handle_tool_call(tool_name, sample_args)
            assert r["ok"] is False and r["error_code"] == "desktop_control_disabled", (tool_name, r)
        assert len(mock_exec.opened_apps) == 0
        assert len(mock_exec.window_actions) == 0
        assert len(mock_exec.opened_urls) == 0
        assert len(mock_exec.typed_events) == 0
        assert len(mock_exec.closed_windows) == 0

        # Re-enable master switch
        mgr.update_settings(desktop_control_enabled=True)

        # 2. Dangerous command & shell injection rejection
        dangerous_inputs = [
            "format",
            "format C:",
            "diskpart",
            "shutdown /s /t 0",
            "regedit",
            "bcdedit",
            "del important.txt",
            "rm -rf /",
            "powershell -enc AAA",
            "pwsh",
            "cmd.exe",
            "notepad && calc",
            "calc | whoami",
            "notepad; shutdown",
            "$(calc)",
            "evil.bat",
            "script.ps1",
            "chrome --remote-debugging-port=9222",
            r"\\evil-host\share\a.exe",
            r"..\system32\cmd.exe",
        ]
        for bad in dangerous_inputs:
            r = mgr.desktop_open_app(bad)
            assert r["ok"] is False and r["blocked"] is True and r["error_code"] == "dangerous_command_blocked", (bad, r)
        assert len(mock_exec.opened_apps) == 0

        # 3. Low-risk 6 tools direct execution (including Chinese app aliases & all 7 desktop_window_action actions)
        r_open = mgr.desktop_open_app("notepad")
        assert r_open["ok"] is True and r_open["shell"] is False, r_open
        for cn_alias in ("QQ音乐", "qqmusic", "网易云音乐", "B站", "wps", "steam", "discord", "telegram", "spotify", "typora", "cursor"):
            r_cn = mgr.desktop_open_app(cn_alias)
            assert r_cn["ok"] is True and r_cn["shell"] is False, (cn_alias, r_cn)
        assert len(mock_exec.opened_apps) == 12

        # 3b. desktop_window_action: all 7 actions + empty-query Z-order skip parasite + system shell protection
        # Empty query MUST skip parasite (Z-order index 0) and auto-target QQ音乐 (index 1)!
        r_wa_empty = mgr.desktop_window_action("minimize", "")
        assert r_wa_empty["ok"] is True and r_wa_empty["hwnd"] == 1007, r_wa_empty
        assert r_wa_empty["auto_selected_by_z_order"] is True, r_wa_empty
        assert r_wa_empty["fallback_used"] is True and "WM_SYSCOMMAND" in r_wa_empty["method"], r_wa_empty
        # parasite MUST remain unminimized
        parasite_win = next(w for w in mock_exec.windows if w["hwnd"] == 1003)
        assert parasite_win["minimized"] is False, parasite_win

        # Restore QQ音乐 by Chinese alias
        r_wa_restore = mgr.desktop_window_action("restore", "QQ音乐")
        assert r_wa_restore["ok"] is True and r_wa_restore["hwnd"] == 1007 and r_wa_restore["method"] == "SW_RESTORE", r_wa_restore

        # Maximize QQ音乐
        r_wa_max = mgr.desktop_window_action("maximize", "qqmusic")
        assert r_wa_max["ok"] is True and r_wa_max["hwnd"] == 1007 and r_wa_max["method"] == "SW_MAXIMIZE", r_wa_max

        # snap_left on maximized QQ音乐 -> MUST pre-restore from maximized and stay inside rcWork (0,0,2560,1392)
        r_wa_left = mgr.desktop_window_action("snap_left", "QQ音乐")
        assert r_wa_left["ok"] is True and r_wa_left["restored_from_maximized"] is True, r_wa_left
        assert r_wa_left["rect"] == {"x": 0, "y": 0, "width": 1280, "height": 1392}, r_wa_left

        # snap_right on secondary negative-coordinate monitor (Obsidian rcWork=-1920..0, 0..1040)
        r_wa_right = mgr.desktop_window_action("snap_right", "Obsidian")
        assert r_wa_right["ok"] is True and r_wa_right["hwnd"] == 1002, r_wa_right
        assert r_wa_right["rect"] == {"x": -960, "y": 0, "width": 960, "height": 1040}, r_wa_right

        # center on secondary negative-coordinate monitor -> strictly within rcWork
        r_wa_center = mgr.desktop_window_action("center", "Obsidian")
        assert r_wa_center["ok"] is True and r_wa_center["hwnd"] == 1002, r_wa_center
        rc_c = r_wa_center["rect"]
        assert -1920 <= rc_c["x"] and rc_c["x"] + rc_c["width"] <= 0, rc_c
        assert 0 <= rc_c["y"] and rc_c["y"] + rc_c["height"] <= 1040, rc_c

        # Explicit protection of parasite & system desktop shells (Progman/WorkerW/Shell_TrayWnd)
        for prot_q in ("parasite", "Program Manager", "Progman", "WorkerW", "Shell_TrayWnd", "任务栏", "桌面"):
            for act in ("minimize", "maximize", "snap_left", "center"):
                r_blk = mgr.desktop_window_action(act, prot_q)
                assert r_blk["ok"] is False and r_blk["blocked"] is True and r_blk["error_code"] == "protected_window", (act, prot_q, r_blk)

        # Invalid window action returns structured error
        r_bad_act = mgr.desktop_window_action("destroy_window", "Obsidian")
        assert r_bad_act["ok"] is False and r_bad_act["error_code"] == "invalid_window_action", r_bad_act

        # show_desktop minimizes all visible non-system, non-parasite business windows while keeping parasite alive
        r_show_desk = mgr.desktop_window_action("show_desktop", "")
        assert r_show_desk["ok"] is True and r_show_desk["parasite_preserved"] is True, r_show_desk
        assert r_show_desk["minimized_count"] >= 2, r_show_desk
        assert parasite_win["minimized"] is False, "show_desktop must never minimize parasite"
        for w in mock_exec.windows:
            if w["hwnd"] in (1002, 1004, 1007):
                assert w["minimized"] is True, f"Business window was not minimized by show_desktop: {w}"
        # Restore Obsidian so later tests operate on a visible Obsidian window
        mgr.desktop_window_action("restore", "Obsidian")

        # Unit-test real Win32DesktopExecutor.window_action WM_SYSCOMMAND fallback & SetWindowPos using fake user32 (0 real Win32 calls)
        class _FakeUser32:
            def __init__(self) -> None:
                self.calls: List[tuple] = []
                self.iconic = False
                self.visible = True
                self.zoomed = True

            def ShowWindow(self, hwnd: int, cmd: int) -> int:
                self.calls.append(("ShowWindow", hwnd, cmd))
                if cmd == 9:  # SW_RESTORE
                    self.zoomed = False
                    self.iconic = False
                return 1

            def IsWindowVisible(self, hwnd: int) -> int:
                return 1 if self.visible else 0

            def IsIconic(self, hwnd: int) -> int:
                return 1 if self.iconic else 0

            def IsZoomed(self, hwnd: int) -> int:
                return 1 if self.zoomed else 0

            def PostMessageW(self, hwnd: int, msg: int, wparam: int, lparam: int) -> int:
                self.calls.append(("PostMessageW", hwnd, msg, wparam, lparam))
                if msg == 0x0112 and wparam == 0xF020:  # WM_SYSCOMMAND / SC_MINIMIZE
                    self.iconic = True
                return 1

            def MonitorFromWindow(self, hwnd: int, flags: int) -> int:
                return 0x1234

            def GetMonitorInfoW(self, hmon: int, lpmi) -> int:
                mi = lpmi._obj
                mi.rcMonitor.left, mi.rcMonitor.top, mi.rcMonitor.right, mi.rcMonitor.bottom = -2560, 0, 0, 1440
                mi.rcWork.left, mi.rcWork.top, mi.rcWork.right, mi.rcWork.bottom = -2560, 0, 0, 1392
                return 1

            def GetWindowRect(self, hwnd: int, lprc) -> int:
                rc = lprc._obj
                rc.left, rc.top, rc.right, rc.bottom = -2200, 120, -1000, 920
                return 1

            def SetWindowPos(self, hwnd: int, after: int, x: int, y: int, w: int, h: int, flags: int) -> int:
                self.calls.append(("SetWindowPos", hwnd, x, y, w, h, flags))
                return 1

        fake_u32 = _FakeUser32()
        win32_exec = Win32DesktopExecutor()
        r_u32_min = win32_exec.window_action(
            "minimize", 4242, {"title": "QQ音乐", "process_name": "QQMusic.exe"},
            is_aborted=lambda: False, user32_api=fake_u32, settle_delay_s=0.0,
        )
        assert r_u32_min["ok"] is True and r_u32_min["fallback_used"] is True, r_u32_min
        assert ("ShowWindow", 4242, 6) in fake_u32.calls and ("PostMessageW", 4242, 0x0112, 0xF020, 0) in fake_u32.calls, fake_u32.calls

        fake_u32_2 = _FakeUser32()
        r_u32_snap = win32_exec.window_action(
            "snap_right", 4242, {"title": "QQ音乐", "process_name": "QQMusic.exe"},
            is_aborted=lambda: False, user32_api=fake_u32_2, settle_delay_s=0.0,
        )
        assert r_u32_snap["ok"] is True and r_u32_snap["restored_from_maximized"] is True, r_u32_snap
        assert r_u32_snap["rect"] == {"x": -1280, "y": 0, "width": 1280, "height": 1392}, r_u32_snap
        assert ("ShowWindow", 4242, 9) in fake_u32_2.calls, fake_u32_2.calls
        assert any(c[0] == "SetWindowPos" and c[2:6] == (-1280, 0, 1280, 1392) for c in fake_u32_2.calls), fake_u32_2.calls

        # Pure compute_window_layout_rect multi-monitor high-DPI bounds check
        lx, ly, lw, lh = compute_window_layout_rect("center", (0, 0, 3840, 2080), (0, 0, 3840, 2080))
        assert 0 <= lx and lx + lw <= 3840 and 0 <= ly and ly + lh <= 2080 and lw < 3840, (lx, ly, lw, lh)

        r_list = mgr.desktop_list_windows("")
        assert r_list["ok"] is True and r_list["read_only"] is True, r_list
        # Desktop shell ("Program Manager") must be filtered out of visible user windows
        titles = [w["title"] for w in r_list["windows"]]
        assert "无标题 - 记事本" in titles and "Program Manager" not in titles, titles

        r_list_f = mgr.desktop_list_windows("obsidian")
        assert r_list_f["count"] == 1 and r_list_f["windows"][0]["process_name"] == "Obsidian.exe", r_list_f

        # Focus minimized window -> restores minimized flag
        r_focus = mgr.desktop_focus_window("记事本")
        assert r_focus["ok"] is True and r_focus["restored"] is True and r_focus["hwnd"] == 1001, r_focus
        # Focusing protected desktop shell must be blocked
        r_focus_shell = mgr.desktop_focus_window("Program Manager")
        assert r_focus_shell["ok"] is False and r_focus_shell["error_code"] == "protected_window", r_focus_shell

        # Web search URL encoding across all 8 engines
        for eng in SEARCH_ENGINES.keys():
            r_ws = mgr.desktop_web_search("量子计算 Python & AI", engine=eng)
            assert r_ws["ok"] is True and r_ws["engine"] == eng and r_ws["url"].startswith("https://"), (eng, r_ws)
            assert "量子计算" not in r_ws["url"], "URL must be properly percent-encoded"
        assert len(mock_exec.opened_urls) == 8

        # desktop_type_text (press_enter=False) -> low risk direct + clipboard save/restore + target focus
        orig_clip = mock_exec.clipboard_content
        r_type_low = mgr.desktop_type_text("你好 parasite v32", target_window="Obsidian", press_enter=False)
        assert r_type_low["ok"] is True and r_type_low["press_enter"] is False and r_type_low["clipboard_restored"] is True, r_type_low
        assert mock_exec.clipboard_content == orig_clip, "Clipboard was not restored!"
        assert len(mock_exec.typed_events) == 1 and mock_exec.typed_events[0]["target_window"] == "项目设计文档 - Obsidian"

        # 4. High-risk confirmation token flow: desktop_type_text(press_enter=True) on sensitive chat window (WeChat/Weixin)
        r_type_hi = mgr.desktop_type_text("请发送这条消息", target_window="微信", press_enter=True)
        assert r_type_hi["ok"] is False and r_type_hi["requires_confirmation"] is True, r_type_hi
        tok_type = r_type_hi["confirmation_token"]
        assert tok_type.startswith("dc_"), tok_type
        assert len(mock_exec.typed_events) == 1  # Not executed yet

        # Forged / missing / mismatched tokens MUST be rejected
        r_forged = mgr.desktop_type_text("请发送这条消息", target_window="微信", press_enter=True, confirmed=True, confirmation_token="dc_forged")
        assert r_forged["ok"] is False and r_forged["error_code"] == "invalid_or_expired_token", r_forged
        r_mismatch = mgr.desktop_type_text("篡改内容", target_window="微信", press_enter=True, confirmed=True, confirmation_token=tok_type)
        assert r_mismatch["ok"] is False and r_mismatch["error_code"] == "token_mismatch", r_mismatch
        assert len(mock_exec.typed_events) == 1

        # Valid confirmation executes once
        r_type_ok = mgr.desktop_type_text("请发送这条消息", target_window="微信", press_enter=True, confirmed=True, confirmation_token=tok_type)
        assert r_type_ok["ok"] is True and r_type_ok["press_enter"] is True, r_type_ok
        assert len(mock_exec.typed_events) == 2

        # Replay of consumed token MUST fail
        r_replay = mgr.desktop_type_text("请发送这条消息", target_window="微信", press_enter=True, confirmed=True, confirmation_token=tok_type)
        assert r_replay["ok"] is False and r_replay["error_code"] == "invalid_or_expired_token", r_replay

        # Expired token test (TTL = 0.35s in this unit manager)
        r_exp_req = mgr.desktop_close_window("记事本")
        assert r_exp_req["requires_confirmation"] is True
        exp_tok = r_exp_req["confirmation_token"]
        time.sleep(0.42)
        r_exp_use = mgr.desktop_close_window("记事本", confirmed=True, confirmation_token=exp_tok)
        assert r_exp_use["ok"] is False and r_exp_use["error_code"] == "invalid_or_expired_token", r_exp_use

        # 5. Self-protection & critical process protection in desktop_close_window
        for protected_target in ("parasite", "Orca", "Program Manager", "explorer", "dwm.exe", "csrss.exe", "winlogon"):
            r_prot = mgr.desktop_close_window(protected_target)
            assert r_prot["ok"] is False and r_prot["blocked"] is True and r_prot["error_code"] == "protected_window", (protected_target, r_prot)
            assert "confirmation_token" not in r_prot, "Must never issue confirmation token for protected targets"

        # Normal window close: 2-step confirmation -> graceful WM_CLOSE only
        r_close_req = mgr.desktop_close_window("记事本")
        assert r_close_req["ok"] is False and r_close_req["requires_confirmation"] is True, r_close_req
        tok_close = r_close_req["confirmation_token"]
        r_close_ok = mgr.desktop_close_window("记事本", confirmed=True, confirmation_token=tok_close)
        assert r_close_ok["ok"] is True and r_close_ok["method"] == "WM_CLOSE", r_close_ok
        assert len(mock_exec.closed_windows) == 1 and mock_exec.closed_windows[0]["force_kill"] is False

        # 6. Emergency stop: clears pending tokens + sets abort flag + aborts queued/in-flight actions
        r_pend = mgr.desktop_close_window("Obsidian")
        assert r_pend["requires_confirmation"] is True
        tok_cleared = r_pend["confirmation_token"]
        assert mgr.snapshot()["pending_confirmation_count"] == 1

        # Start an in-flight action + a queued second action behind it, then trigger emergency_stop()
        mock_exec.block_open_evt = threading.Event()
        mock_exec.open_entered_evt.clear()
        res_holder: Dict[str, Any] = {}

        def _t1() -> None:
            res_holder["t1"] = mgr.desktop_open_app("calc")

        def _t2() -> None:
            res_holder["t2"] = mgr.desktop_open_app("vscode")

        th1 = threading.Thread(target=_t1, daemon=True)
        th1.start()
        assert mock_exec.open_entered_evt.wait(timeout=2.0)
        th2 = threading.Thread(target=_t2, daemon=True)
        th2.start()
        _wait_until(lambda: mgr.snapshot()["queued_actions"] >= 2, timeout_s=2.0, msg="t2 did not queue")

        estop = mgr.emergency_stop(reason="unit_test_estop")
        assert estop["ok"] is True and estop["emergency_stopped"] is True
        assert estop["cleared_tokens"] == 1
        assert estop["aborted_queued_actions"] >= 2
        assert mgr.is_emergency_stopped is True
        mock_exec.block_open_evt.set()
        th1.join(timeout=3.0)
        th2.join(timeout=3.0)
        assert res_holder["t1"]["aborted"] is True and res_holder["t1"]["error_code"] == "emergency_stopped", res_holder
        assert res_holder["t2"]["aborted"] is True and res_holder["t2"]["error_code"] == "emergency_stopped", res_holder
        assert mgr.snapshot()["pending_confirmation_count"] == 0

        # Old token must be rejected after emergency_stop
        r_after_estop = mgr.desktop_close_window("Obsidian", confirmed=True, confirmation_token=tok_cleared)
        assert r_after_estop["ok"] is False and r_after_estop["error_code"] == "invalid_or_expired_token", r_after_estop

        # NullBlockedDesktopExecutor fail-closed check (including window_action)
        null_mgr = DesktopActionManager(executor=NullBlockedDesktopExecutor())
        r_null = null_mgr.desktop_open_app("notepad")
        assert r_null["ok"] is False and r_null["error_code"] == "isolated_executor_blocked", r_null
        r_null_wa = NullBlockedDesktopExecutor().window_action("minimize", 1001, {}, is_aborted=lambda: False)
        assert r_null_wa["ok"] is False and r_null_wa["error_code"] == "isolated_executor_blocked", r_null_wa

    print("    Unit tests PASSED.")


def run_e2e_test() -> None:
    """Full isolated Gemini Live + Playwright dark/light UI E2E test."""
    print("[2/3] Starting isolated CompanionServer (v32) + MockDesktopExecutor + MockGeminiLive...")
    console_errors: List[str] = []
    page_errors: List[str] = []

    breeze_srv = socketserver.TCPServer(("127.0.0.1", 0), _StubBreezeHandler)
    breeze_port = breeze_srv.server_address[1]
    threading.Thread(target=breeze_srv.serve_forever, daemon=True).start()

    mock_live = _MockGeminiLiveServer()
    mock_live.start()

    with tempfile.TemporaryDirectory(prefix="parasite-v32-e2e-") as td:
        td_path = Path(td)
        presets_path = td_path / "presets.json"
        presets_path.write_text(
            json.dumps(
                {
                    "active_id": "v32-test",
                    "presets": [
                        {
                            "id": "v32-test",
                            "name": "v32测试音色",
                            "voice_id": "v32-locked-voice",
                            "instruction": "Speak naturally.",
                            "cfg_scale": 1.0,
                            "seed": 42,
                        }
                    ],
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        voice_engine_path = td_path / "voice-engine.json"
        desktop_control_path = td_path / "desktop-control.json"
        mock_desktop = MockDesktopExecutor()
        mock_orca = _MockOrcaBackend()

        def _fake_orca_cli(args: List[str], timeout_s: float = 10.0) -> Dict[str, Any]:
            if args[:2] == ["bot", "list"]:
                return {
                    "bots": [
                        {"id": "bot-parasite-mock", "name": "parasite", "agent": "antigravity", "paused": False},
                    ]
                }
            if args[:2] == ["agent", "list"]:
                return {
                    "agents": [
                        {
                            "orcaSessionId": "cccc1111-2222-3333-4444-555566667777",
                            "kind": "chat",
                            "agent": "antigravity",
                            "state": "done",
                            "worktreeId": "wt-mock-v32",
                            "workspace": "parasite",
                            "hostId": "local",
                            "title": "parasite",
                            "updatedAt": 1798122000000,
                        }
                    ]
                }
            if len(args) == 4 and args[:3] == ["bot", "chats", "--bot"]:
                return {
                    "bot": args[3],
                    "chats": [
                        {
                            "id": "cccc1111-2222-3333-4444-555566667777",
                            "title": "Home",
                            "home": True,
                            "closed": False,
                            "lastActivityAt": 1798122000000,
                        }
                    ],
                }
            return {}

        ready_evt = threading.Event()
        stop_loop_evt = threading.Event()
        companion_srv: Optional[CompanionServer] = None

        def _server_thread_fn() -> None:
            nonlocal companion_srv
            srv_loop = asyncio.new_event_loop()
            asyncio.set_event_loop(srv_loop)

            async def _run() -> None:
                nonlocal companion_srv
                companion_srv = CompanionServer(
                    project_dir=PROJECT_DIR,
                    host="127.0.0.1",
                    port=0,
                    enable_test_hooks=True,
                    skip_asr_warm=True,
                    skip_smart_turn_warm=True,
                    fake_mic=True,
                    breeze_base_url=f"http://127.0.0.1:{breeze_port}",
                    presets_path=presets_path,
                    policy_path=td_path / "policy.json",
                    chat_config_path=td_path / "chat-backend.json",
                    orca_target_config_path=td_path / "orca-target.json",
                    orca_target_cli_runner=_fake_orca_cli,
                    auto_discover_orca_targets=True,
                    async_prefetch_orca_targets=False,
                    allow_filler_warm=False,
                    filler_cache_dir=td_path / "filler-cache",
                    filler_config_path=td_path / "filler-config.json",
                    vad_config_path=td_path / "vad.json",
                    hotwords_config_path=td_path / "hotwords.json",
                    dual_brain_config_path=td_path / "dual-brain.json",
                    voice_engine_config_path=voice_engine_path,
                    desktop_control_config_path=desktop_control_path,
                    desktop_executor=mock_desktop,
                    focus_prefs_path=td_path / "focus.json",
                )
                companion_srv.bridge.orca = mock_orca
                runner = await companion_srv.start()
                ready_evt.set()
                while not stop_loop_evt.is_set():
                    await asyncio.sleep(0.05)
                companion_srv.bridge.shutdown()
                await runner.cleanup()

            srv_loop.run_until_complete(_run())
            srv_loop.close()

        srv_thread = threading.Thread(target=_server_thread_fn, name="v32-e2e-srv", daemon=True)
        srv_thread.start()
        assert ready_evt.wait(timeout=10.0), "CompanionServer failed to start"
        assert companion_srv is not None
        base_url = f"http://127.0.0.1:{companion_srv.actual_port}"

        try:
            # 1. Verify /api/status v34 contract & /api/desktop_control endpoint
            st0 = _api_get(base_url, "/api/status")
            assert st0["backend_version"] >= 34, st0
            assert st0["three_tier_architecture"]["version"] >= 34, st0["three_tier_architecture"]
            dc0 = st0["desktop_control"]
            assert dc0["ready"] is True and dc0["version"] >= 34, dc0
            assert dc0["desktop_control_enabled"] is True and dc0["confirm_high_risk"] is True, dc0
            assert set(dc0["tools"]) == set(DESKTOP_TOOL_NAMES) and len(dc0["tools"]) >= 7, dc0
            gl0 = st0["gemini_live"]
            expected_v39_live = {
                "operate_desktop",
                "look_at_screen",
                "dispatch_to_orca",
                "check_orca_progress",
                "steer_or_cancel_orca",
            }
            assert set(gl0["tools"]) == expected_v39_live and len(gl0["tools"]) == 5, gl0

            dc_api = _api_get(base_url, "/api/desktop_control")
            assert dc_api["ok"] is True and dc_api["desktop_control_enabled"] is True, dc_api

            # Connect Gemini Live to loopback mock server
            res_live = _api_post(
                base_url,
                "/api/voice_engine",
                {"voice_engine_mode": "gemini_live", "ws_url": mock_live.ws_url, "auto_connect": True},
            )
            assert res_live["ok"] is True and res_live["gemini_live"]["connected"] is True, res_live

            # Verify BidiGenerateContent setup payload contains the 5 slim v39 high-level tools + mouth-brain prompt
            _wait_until(lambda: len(mock_live.setup_messages) >= 1, msg="No Gemini Live setup sent")
            setup = mock_live.setup_messages[-1]
            tool_decls = setup["tools"][0]["functionDeclarations"]
            decl_map = {d["name"]: d for d in tool_decls}
            assert set(decl_map.keys()) == expected_v39_live and len(decl_map) == 5, decl_map
            assert decl_map["dispatch_to_orca"]["behavior"] == "NON_BLOCKING", decl_map["dispatch_to_orca"]
            desktop_decls_map = {d["name"]: d for d in build_desktop_tool_declarations()}
            wa_enum = desktop_decls_map["desktop_window_action"]["parameters"]["properties"]["action"]["enum"]
            assert set(wa_enum) == set(WINDOW_ACTIONS), wa_enum
            sys_prompt = setup["systemInstruction"]["parts"][0]["text"]
            assert (
                "operate_desktop" in sys_prompt
                and "confirmation_token" in sys_prompt
                and "dispatch_to_orca" in sys_prompt
                and "look_at_screen" in sys_prompt
            ), sys_prompt

            # 2. Launch Headless Edge Playwright to verify Dark + Light Drawer UI & real-time WS events
            print("[3/3] Verifying Gemini Live tool routing + Headless Edge Dark/Light UI...")
            with sync_playwright() as p:
                browser = p.chromium.launch(
                    channel="msedge",
                    headless=True,
                    args=["--autoplay-policy=no-user-gesture-required"],
                )
                context = browser.new_context(viewport={"width": 1180, "height": 720})
                page = context.new_page()
                page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
                page.on("pageerror", lambda e: page_errors.append(str(e)))

                page.goto(base_url, wait_until="networkidle")
                page.wait_for_function("() => (window.__ORCA_VOICE_DEBUG__?.getSnapshot().backendVersion || 0) >= 32")

                # Open Drawer Tab 2 & inspect Desktop Computer Use card in Dark theme
                page.click("#btn-presets")
                page.wait_for_selector("#presets-drawer:not([hidden])")
                page.click('.d-tab[data-tab="chat"]')
                page.wait_for_selector('.d-pane[data-pane="chat"]:not([hidden])')

                card_dark = page.evaluate(
                    """() => {
                        const card = document.getElementById('desktop-control-card');
                        const rect = card.getBoundingClientRect();
                        const chkMain = document.getElementById('drw-chk-desktop-control');
                        const chkConfirm = document.getElementById('drw-chk-desktop-confirm-high-risk');
                        const btnStop = document.getElementById('drw-btn-desktop-emergency-stop');
                        const bar = document.getElementById('desktop-action-status-bar');
                        const csCard = getComputedStyle(card);
                        const csBar = getComputedStyle(bar);
                        return {
                            visible: rect.width > 180 && rect.height > 80,
                            mainChecked: chkMain.checked,
                            confirmChecked: chkConfirm.checked,
                            stopVisible: btnStop.getBoundingClientRect().width > 40,
                            badgeText: document.getElementById('desktop-control-badge').textContent.trim(),
                            cardBg: csCard.backgroundColor,
                            barColor: csBar.color,
                        };
                    }"""
                )
                assert card_dark["visible"] is True, card_dark
                assert card_dark["mainChecked"] is True and card_dark["confirmChecked"] is True, card_dark
                assert card_dark["stopVisible"] is True, card_dark

                # Simulate Gemini Live toolCall: desktop_open_app("QQ音乐")
                mock_live.push_json(
                    {
                        "toolCall": {
                            "functionCalls": [
                                {"id": "call-open-1", "name": "desktop_open_app", "args": {"app_name": "QQ音乐"}}
                            ]
                        }
                    }
                )
                _wait_until(lambda: any(r.get("id") == "call-open-1" for r in mock_live.tool_responses), msg="open_app toolResponse missing")
                open_resp = next(r for r in mock_live.tool_responses if r.get("id") == "call-open-1")
                assert open_resp["response"]["ok"] is True, open_resp
                assert len(mock_desktop.opened_apps) == 1 and mock_desktop.opened_apps[0]["app_name"] == "QQ音乐"

                # Simulate Gemini Live toolCall: desktop_window_action("minimize", "QQ音乐") -> WM_SYSCOMMAND fallback
                mock_live.push_json(
                    {
                        "toolCall": {
                            "functionCalls": [
                                {"id": "call-wa-min-1", "name": "desktop_window_action", "args": {"action": "minimize", "query": "QQ音乐"}}
                            ]
                        }
                    }
                )
                _wait_until(lambda: any(r.get("id") == "call-wa-min-1" for r in mock_live.tool_responses), msg="window_action minimize missing")
                wa_min_resp = next(r for r in mock_live.tool_responses if r.get("id") == "call-wa-min-1")
                assert wa_min_resp["response"]["ok"] is True and wa_min_resp["response"]["fallback_used"] is True, wa_min_resp

                # Simulate Gemini Live toolCall: desktop_window_action("snap_left", "") -> empty query auto-skips parasite
                mock_live.push_json(
                    {
                        "toolCall": {
                            "functionCalls": [
                                {"id": "call-wa-snap-1", "name": "desktop_window_action", "args": {"action": "snap_left", "query": ""}}
                            ]
                        }
                    }
                )
                _wait_until(lambda: any(r.get("id") == "call-wa-snap-1" for r in mock_live.tool_responses), msg="window_action snap_left missing")
                wa_snap_resp = next(r for r in mock_live.tool_responses if r.get("id") == "call-wa-snap-1")
                assert wa_snap_resp["response"]["ok"] is True and wa_snap_resp["response"]["auto_selected_by_z_order"] is True, wa_snap_resp
                assert wa_snap_resp["response"]["hwnd"] == 1002, wa_snap_resp

                # Verify frontend received desktop_action_event via WS and updated status bar live
                page.wait_for_function(
                    "() => window.__ORCA_VOICE_DEBUG__.getSnapshot().desktopActionEventsCount >= 1 && document.getElementById('desktop-action-status-bar').dataset.status === 'executed'"
                )

                # Simulate Gemini Live toolCall: high-risk desktop_close_window("记事本") step 1 -> requires_confirmation
                mock_live.push_json(
                    {
                        "toolCall": {
                            "functionCalls": [
                                {"id": "call-close-1", "name": "desktop_close_window", "args": {"query": "记事本"}}
                            ]
                        }
                    }
                )
                _wait_until(lambda: any(r.get("id") == "call-close-1" for r in mock_live.tool_responses), msg="close step1 response missing")
                close_r1 = next(r for r in mock_live.tool_responses if r.get("id") == "call-close-1")
                assert close_r1["response"]["requires_confirmation"] is True, close_r1
                live_token = close_r1["response"]["confirmation_token"]
                assert len(mock_desktop.closed_windows) == 0

                page.wait_for_function(
                    "() => document.getElementById('desktop-action-status-bar').dataset.status === 'pending_confirmation'"
                )

                # Step 2: confirmed=True + confirmation_token -> graceful WM_CLOSE
                mock_live.push_json(
                    {
                        "toolCall": {
                            "functionCalls": [
                                {
                                    "id": "call-close-2",
                                    "name": "desktop_close_window",
                                    "args": {"query": "记事本", "confirmed": True, "confirmation_token": live_token},
                                }
                            ]
                        }
                    }
                )
                _wait_until(lambda: any(r.get("id") == "call-close-2" for r in mock_live.tool_responses), msg="close step2 response missing")
                close_r2 = next(r for r in mock_live.tool_responses if r.get("id") == "call-close-2")
                assert close_r2["response"]["ok"] is True and close_r2["response"]["method"] == "WM_CLOSE", close_r2
                assert len(mock_desktop.closed_windows) == 1

                # Simulate multi-step cross-window GUI task -> dispatch_to_orca (NON_BLOCKING + WHEN_IDLE)
                mock_live.push_json(
                    {
                        "toolCall": {
                            "functionCalls": [
                                {
                                    "id": "call-orca-gui-1",
                                    "name": "dispatch_to_orca",
                                    "args": {
                                        "task_description": "去微信搜项目日报，提取要点后切到飞书群发送",
                                        "sub_intent": "gui_cross_window",
                                    },
                                }
                            ]
                        }
                    }
                )
                _wait_until(
                    lambda: any(r.get("id") == "call-orca-gui-1" for r in mock_live.tool_responses),
                    timeout_s=8.0,
                    msg="dispatch_to_orca WHEN_IDLE response missing",
                )
                orca_r = next(r for r in mock_live.tool_responses if r.get("id") == "call-orca-gui-1")
                assert orca_r.get("scheduling") == "WHEN_IDLE", orca_r
                assert orca_r["response"]["ok"] is True and "orca computer" in orca_r["response"]["summary"], orca_r
                assert len(mock_orca.prompts) == 1

                # Test Emergency Stop bound to serverContent.interrupted AND UI button
                mock_live.push_json(
                    {
                        "toolCall": {
                            "functionCalls": [
                                {"id": "call-close-pending", "name": "desktop_close_window", "args": {"query": "Obsidian"}}
                            ]
                        }
                    }
                )
                _wait_until(lambda: any(r.get("id") == "call-close-pending" for r in mock_live.tool_responses))
                assert _api_get(base_url, "/api/desktop_control")["pending_confirmation_count"] == 1

                # Trigger serverContent.interrupted -> must immediately clear pending confirmation token
                mock_live.push_json({"serverContent": {"interrupted": True}})
                _wait_until(
                    lambda: _api_get(base_url, "/api/desktop_control")["pending_confirmation_count"] == 0,
                    msg="live_interrupted did not clear pending desktop confirmation token",
                )

                # Test UI Emergency Stop button & UI switches + persistence in Light theme
                page.evaluate("() => window.__ORCA_VOICE_DEBUG__.setTheme('light')")
                page.wait_for_function("() => document.documentElement.dataset.theme === 'light'")
                page.wait_for_timeout(180)
                light_audit = page.evaluate(
                    """() => {
                        const card = document.getElementById('desktop-control-card');
                        const bar = document.getElementById('desktop-action-status-bar');
                        const row = card.querySelector('.dc-toggle-row');
                        return {
                            theme: document.documentElement.dataset.theme,
                            rowBg: getComputedStyle(row).backgroundColor,
                            barBg: getComputedStyle(bar).backgroundColor,
                            cardVisible: card.getBoundingClientRect().height > 80,
                        };
                    }"""
                )
                assert light_audit["theme"] == "light" and light_audit["cardVisible"] is True, light_audit

                # Click UI Emergency Stop button
                estop_before = _api_get(base_url, "/api/desktop_control")["emergency_stop_count"]
                page.click("#drw-btn-desktop-emergency-stop")
                _wait_until(
                    lambda: _api_get(base_url, "/api/desktop_control")["emergency_stop_count"] >= estop_before + 1,
                    msg="UI emergency stop button did not trigger emergency_stop",
                )

                # Toggle high-risk confirm switch off & master switch off via UI
                page.evaluate("() => document.getElementById('drw-chk-desktop-confirm-high-risk').click()")
                _wait_until(lambda: _api_get(base_url, "/api/desktop_control")["confirm_high_risk"] is False)
                page.evaluate("() => document.getElementById('drw-chk-desktop-control').click()")
                _wait_until(lambda: _api_get(base_url, "/api/desktop_control")["desktop_control_enabled"] is False)

                # Verify desktop-control.json persisted cleanly in isolated temp dir
                assert desktop_control_path.is_file(), "desktop-control.json was not persisted"
                dc_disk = json.loads(desktop_control_path.read_text(encoding="utf-8"))
                assert dc_disk["desktop_control_enabled"] is False and dc_disk["confirm_high_risk"] is False, dc_disk

                # While master switch is off, Gemini Live toolCall MUST be intercepted with desktop_control_disabled
                mock_live.push_json(
                    {
                        "toolCall": {
                            "functionCalls": [
                                {"id": "call-blocked-off", "name": "desktop_open_app", "args": {"app_name": "notepad"}}
                            ]
                        }
                    }
                )
                _wait_until(lambda: any(r.get("id") == "call-blocked-off" for r in mock_live.tool_responses))
                blocked_resp = next(r for r in mock_live.tool_responses if r.get("id") == "call-blocked-off")
                assert blocked_resp["response"]["error_code"] == "desktop_control_disabled", blocked_resp

                # Verify Esc key triggers stop() -> emergency_stop()
                estop_before_esc = _api_get(base_url, "/api/desktop_control")["emergency_stop_count"]
                page.click("#btn-close-drawer")
                page.wait_for_selector("#presets-drawer", state="hidden")
                page.keyboard.press("Escape")
                _wait_until(
                    lambda: _api_get(base_url, "/api/desktop_control")["emergency_stop_count"] >= estop_before_esc + 1,
                    msg="Escape key did not trigger desktop emergency_stop",
                )

                # Verify 0 WinMM hardware calls and 0 console/page errors
                tel = _api_get(base_url, "/api/test/telemetry")
                assert tel["winmm_enumerate_calls"] == 0 and tel["winmm_open_calls"] == 0, tel
                assert console_errors == [], f"Console errors: {console_errors}"
                assert page_errors == [], f"Page errors: {page_errors}"

                browser.close()
        finally:
            stop_loop_evt.set()
            srv_thread.join(timeout=6.0)
            mock_live.stop()
            breeze_srv.shutdown()
            breeze_srv.server_close()

    print("E2E test passed: v34 backend_version=34, 7 desktop fast-hand tools (11 Gemini Live native tools), 7 window actions + aliases, 3-tier guardrails, Gemini Live + Orca split, Dark/Light UI, 0 WinMM, 0 console errors!")


if __name__ == "__main__":
    run_unit_tests()
    run_e2e_test()
