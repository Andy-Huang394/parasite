"""Isolated unit & loopback HTTP SSE E2E regression suite for parasite v45 (backend_version=45):
Freefall-Inspired Speedups — SSE Streaming Line-Command Grammar (execute line 1 before line 2 arrives)
+ 20ms Zero-Model Instant Command Layer (scroll + 15s repeat memory, browser-context-aware hotkeys,
safe bare-domain/URL launch with dangerous scheme rejection) + first_action_ms / stream_lines_executed telemetry.

STRICT ISOLATION GUARANTEES:
- Blocks WinMM microphone hardware (`set_winmm_blocked(True)` -> 0 WinMM calls).
- NEVER moves the real OS mouse cursor, NEVER sends real keyboard hotkeys, NEVER launches a real browser,
  NEVER creates any real Win32 overlay window, NEVER sends any real external network requests.
- Uses ONLY temp config files, mock desktop executors, mock screen grabbers, mock overlay backends,
  loopback HTTP SSE mock servers (127.0.0.1), and loopback Mock Breeze server.
"""

from __future__ import annotations

import asyncio
import http.server
import json
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
import urllib.request

sys.dont_write_bytecode = True

PROJECT_DIR = Path(__file__).resolve().parents[1]
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from PIL import Image  # noqa: E402

from desktop_actions import (  # noqa: E402
    DESKTOP_CONTROL_VERSION,
    DesktopActionManager,
    KNOWN_BROWSER_PROCESSES,
    is_known_browser_window,
)
from gui_agent import (  # noqa: E402
    GUI_AGENT_VERSION,
    GUI_PROVIDER_GEMINI,
    GUI_PROVIDER_OPENAI,
    GuiAgentManager,
    SCROLL_MEMORY_TTL_S,
    _match_fast_path,
    normalize_safe_instant_url,
    parse_line_command,
)
from mic_winmm import get_winmm_call_counts, set_winmm_blocked  # noqa: E402
from screen_frames import ScreenVisionManager  # noqa: E402
from screen_overlay import (  # noqa: E402
    MockOverlayBackend,
    MockVirtualCursorBackend,
    SCREEN_OVERLAY_VERSION,
    ScreenOverlayManager,
)
from server import CompanionServer  # noqa: E402


def _make_sample_image(width: int = 1280, height: int = 720, color: Tuple[int, int, int] = (24, 34, 48)) -> Image.Image:
    return Image.new("RGB", (width, height), color)


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _http_json(url: str, *, method: str = "GET", body: Optional[Dict[str, Any]] = None) -> Tuple[int, Dict[str, Any]]:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=6.0) as resp:
        return int(resp.status), json.loads(resp.read().decode("utf-8"))


class _MockBreezeHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def do_GET(self) -> None:
        if self.path == "/health":
            payload = {"status": "ok", "model": "mock-breeze"}
        elif self.path == "/v1/voices":
            payload = {"voices": [{"voice_id": "v_default", "name": "MockVoice"}]}
        else:
            self.send_response(404)
            self.end_headers()
            return
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class _V45MockDesktopExecutor:
    """Strictly isolated in-memory desktop executor recording timestamps & calls (0 real OS input)."""

    def __init__(
        self,
        *,
        windows: Optional[List[Dict[str, Any]]] = None,
        foreground_window: Optional[Dict[str, Any]] = None,
        on_click: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> None:
        self.windows: List[Dict[str, Any]] = [dict(w) for w in (windows or [])]
        self.foreground_window: Optional[Dict[str, Any]] = dict(foreground_window) if foreground_window else None
        self.on_click = on_click
        self.cursor: Tuple[int, int] = (1400, 820)
        self.clicks: List[Dict[str, Any]] = []
        self.types: List[Dict[str, Any]] = []
        self.hotkeys: List[Dict[str, Any]] = []
        self.scrolls: List[Dict[str, Any]] = []
        self.drags: List[Dict[str, Any]] = []
        self.opened_urls: List[str] = []
        self.opened_apps: List[str] = []
        self.window_actions: List[Dict[str, Any]] = []
        self.focused_hwnds: List[int] = []
        self.takeover_active: bool = False
        self.takeover_reason: str = "user_left_mouse_pressed"

    def get_screen_rect(self) -> Tuple[int, int, int, int]:
        return (0, 0, 1920, 1080)

    def get_cursor_pos(self) -> Tuple[int, int]:
        return self.cursor

    def set_cursor_pos(self, x: int, y: int) -> bool:
        self.cursor = (int(x), int(y))
        return True

    def get_foreground_window(self, *, self_pid: Optional[int] = None) -> Optional[Dict[str, Any]]:
        if self.foreground_window is not None:
            return dict(self.foreground_window)
        return dict(self.windows[0]) if self.windows else None

    def get_top_business_window(self, *, self_pid: Optional[int] = None) -> Optional[Dict[str, Any]]:
        return self.get_foreground_window(self_pid=self_pid)

    def list_windows(self, filter_text: str = "") -> List[Dict[str, Any]]:
        ft = str(filter_text or "").strip().lower()
        out = [dict(w) for w in self.windows]
        if ft:
            out = [w for w in out if ft in str(w.get("title") or "").lower() or ft in str(w.get("process_name") or "").lower()]
        return out

    def window_at_point(self, x: int, y: int) -> Optional[Dict[str, Any]]:
        for w in self.windows:
            rect = w.get("rect")
            if isinstance(rect, (tuple, list)) and len(rect) == 4:
                if rect[0] <= x < rect[2] and rect[1] <= y < rect[3]:
                    return dict(w)
        return self.get_foreground_window()

    def check_human_takeover(self) -> Tuple[bool, str]:
        return (True, self.takeover_reason) if self.takeover_active else (False, "")

    def click_at(self, x: int, y: int, *, button: str = "left", is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped"}
        rec = {"ok": True, "x": int(x), "y": int(y), "button": button, "t_mono": time.monotonic()}
        self.clicks.append(rec)
        if self.on_click is not None:
            self.on_click(rec)
        return dict(rec)

    def type_text(
        self,
        text: str,
        *,
        press_enter: bool = False,
        clear_first: bool = False,
        target_window: Optional[Dict[str, Any]] = None,
        is_aborted: Callable[[], bool],
    ) -> Dict[str, Any]:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped"}
        rec = {
            "ok": True,
            "text": text,
            "press_enter": bool(press_enter),
            "clear_first": bool(clear_first),
            "t_mono": time.monotonic(),
        }
        self.types.append(rec)
        return dict(rec)

    def send_hotkey(
        self,
        canonical_keys: str,
        vks: Any,
        *,
        extended: bool = False,
        is_aborted: Callable[[], bool],
    ) -> Dict[str, Any]:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped"}
        rec = {"ok": True, "keys": canonical_keys, "vks": list(vks), "t_mono": time.monotonic()}
        self.hotkeys.append(rec)
        return dict(rec)

    def scroll_at(
        self,
        x: Optional[int],
        y: Optional[int],
        delta: int,
        *,
        is_aborted: Callable[[], bool],
    ) -> Dict[str, Any]:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped"}
        rec = {"ok": True, "x": x, "y": y, "delta": int(delta), "t_mono": time.monotonic()}
        self.scrolls.append(rec)
        return dict(rec)

    def drag_to(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        *,
        duration_ms: int = 220,
        is_aborted: Callable[[], bool],
    ) -> Dict[str, Any]:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped"}
        rec = {"ok": True, "x1": int(x1), "y1": int(y1), "x2": int(x2), "y2": int(y2), "t_mono": time.monotonic()}
        self.drags.append(rec)
        return dict(rec)

    def open_url(self, url: str, *, is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped"}
        self.opened_urls.append(url)
        return {"ok": True, "url": url}

    def open_app(self, app_name: str, *, is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped"}
        self.opened_apps.append(app_name)
        return {"ok": True, "app_name": app_name}

    def focus_window(self, hwnd: int, window_info: Dict[str, Any], *, is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped"}
        self.focused_hwnds.append(int(hwnd))
        return {"ok": True, "hwnd": int(hwnd), "title": str(window_info.get("title") or "")}

    def window_action(
        self,
        action: str,
        hwnd: int,
        window_info: Dict[str, Any],
        *,
        is_aborted: Callable[[], bool],
        scale: Optional[float] = None,
        width_pct: Optional[float] = None,
        height_pct: Optional[float] = None,
    ) -> Dict[str, Any]:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped"}
        rec = {"ok": True, "action": action, "hwnd": int(hwnd), "resized": True}
        self.window_actions.append(rec)
        return dict(rec)


def _start_sse_mock_server() -> Tuple[http.server.ThreadingHTTPServer, str, Dict[str, Any]]:
    """Loopback SSE mock server supporting OpenAI /v1/chat/completions, /v1/responses, and Gemini :streamGenerateContent."""
    state: Dict[str, Any] = {
        "requests": [],
        "chunks_to_send": [],  # List[Tuple[str, float, Optional[threading.Event]]]
        "chunk_sent_times": [],
        "mode": "openai_sse",  # "openai_sse" | "gemini_sse" | "openai_json_fallback"
        "server_closed_early": False,
    }

    class _SSEHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length).decode("utf-8", "replace")
            body = json.loads(raw) if raw else {}
            state["requests"].append({"path": self.path, "body": body})
            mode = state["mode"]

            if mode == "openai_json_fallback":
                payload_obj = {
                    "id": "chat_json_fb",
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": json.dumps(
                                    {
                                        "status": "done",
                                        "thought": "JSON 回退路径测试",
                                        "steps": [],
                                        "message": "JSON 无缝回退成功",
                                    },
                                    ensure_ascii=False,
                                ),
                            }
                        }
                    ],
                }
                raw_out = json.dumps(payload_obj, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw_out)))
                self.end_headers()
                self.wfile.write(raw_out)
                return

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()

            try:
                for item in list(state["chunks_to_send"]):
                    text_piece, delay_s, gate_evt = item
                    if gate_evt is not None:
                        gate_evt.wait(timeout=4.0)
                    if delay_s > 0:
                        time.sleep(delay_s)
                    if mode == "gemini_sse":
                        evt = {"candidates": [{"content": {"parts": [{"text": text_piece}]}}]}
                    else:
                        evt = {"id": "cmpl_sse", "choices": [{"index": 0, "delta": {"content": text_piece}}]}
                    wire = f"data: {json.dumps(evt, ensure_ascii=False)}\n\n".encode("utf-8")
                    state["chunk_sent_times"].append((text_piece, time.monotonic()))
                    self.wfile.write(wire)
                    self.wfile.flush()
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                state["server_closed_early"] = True

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _SSEHandler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, name="v45-sse-mock", daemon=True)
    th.start()
    return srv, f"http://127.0.0.1:{port}/v1", state


# ── Test 1: Streaming Line-Command Grammar Parser ────────────────────────────


def test_1_line_command_grammar_parser() -> None:
    print("[1/5] Testing v45 parse_line_command() full grammar coverage (case-insensitive + quote-aware)...")
    assert GUI_AGENT_VERSION >= 45, GUI_AGENT_VERSION
    assert DESKTOP_CONTROL_VERSION >= 45, DESKTOP_CONTROL_VERSION
    assert SCREEN_OVERLAY_VERSION == 45, SCREEN_OVERLAY_VERSION

    # Click / double / right
    p_click = parse_line_command('CLICK 320 45 "点击 搜索框"')
    assert p_click is not None and p_click["kind"] == "step"
    assert p_click["step"] == {"action": "click", "x_norm": 320.0, "y_norm": 45.0, "scope": "window", "reason": "点击 搜索框"}

    p_dbl = parse_line_command("double 410 265 双击第一行播放")
    assert p_dbl is not None and p_dbl["step"]["action"] == "double_click" and p_dbl["step"]["x_norm"] == 410.0

    p_right = parse_line_command("Right 500 300 打开菜单")
    assert p_right is not None and p_right["step"]["action"] == "right_click" and p_right["step"]["y_norm"] == 300.0

    # Type with quoted text + trailing flags in any order + quoted "enter" literal
    p_type1 = parse_line_command('type "周杰伦 稻香" enter clear')
    assert p_type1 is not None and p_type1["step"] == {
        "action": "type_text", "text": "周杰伦 稻香", "press_enter": True, "clear_first": True,
    }
    p_type2 = parse_line_command("TYPE 'hello world' CLEAR ENTER")
    assert p_type2 is not None and p_type2["step"] == {
        "action": "type_text", "text": "hello world", "press_enter": True, "clear_first": True,
    }
    p_type3 = parse_line_command('type "enter"')
    assert p_type3 is not None and p_type3["step"] == {
        "action": "type_text", "text": "enter", "press_enter": False, "clear_first": False,
    }

    # Press / hotkey
    p_press = parse_line_command("press ctrl+shift+tab")
    assert p_press is not None and p_press["step"] == {"action": "hotkey", "keys": "ctrl+shift+tab"}

    # Scroll & drag
    p_scr1 = parse_line_command("scroll -480 500 500")
    assert p_scr1 is not None and p_scr1["step"] == {"action": "scroll", "delta": -480.0, "scope": "window", "x_norm": 500.0, "y_norm": 500.0}
    p_scr2 = parse_line_command("scroll -360")
    assert p_scr2 is not None and p_scr2["step"] == {"action": "scroll", "delta": -360.0, "scope": "window"}
    p_drag = parse_line_command("drag 100 200 500 250")
    assert p_drag is not None and p_drag["step"] == {
        "action": "drag", "x1_norm": 100.0, "y1_norm": 200.0, "x2_norm": 500.0, "y2_norm": 250.0, "scope": "window",
    }

    # Open / url / search
    p_open = parse_line_command("open QQ音乐")
    assert p_open is not None and p_open["step"] == {"action": "open_app", "app_name": "QQ音乐"}
    p_url = parse_line_command("url https://github.com/Andy-Huang394/parasite")
    assert p_url is not None and p_url["step"] == {"action": "open_url", "url": "https://github.com/Andy-Huang394/parasite"}
    p_search1 = parse_line_command("search 上海今天天气")
    assert p_search1 is not None and p_search1["step"] == {"action": "web_search", "query": "上海今天天气", "engine": "google"}
    p_search2 = parse_line_command('search "开源大模型" bilibili')
    assert p_search2 is not None and p_search2["step"] == {"action": "web_search", "query": "开源大模型", "engine": "bilibili"}

    # Window ops
    for op in ("minimize", "maximize", "restore", "shrink", "enlarge", "snap_left", "snap_right", "center", "show_desktop"):
        pw = parse_line_command(f"window {op} Chrome")
        assert pw is not None and pw["step"] == {"action": "window_action", "window_action": op, "query": "Chrome"}, (op, pw)

    # Annotate & clear_annotate
    p_box = parse_line_command('annotate box 100 120 300 220 "报错按钮" red')
    assert p_box is not None and p_box["step"]["annotate_action"] == "draw_box" and p_box["step"]["color"] == "red" and p_box["step"]["text"] == "报错按钮"
    p_arr = parse_line_command('annotate arrow 200 200 400 300 "看这里" amber')
    assert p_arr is not None and p_arr["step"]["annotate_action"] == "draw_arrow" and p_arr["step"]["x2"] == 400.0 and p_arr["step"]["color"] == "amber"
    p_lbl = parse_line_command('annotate label 300 150 "状态正常" green')
    assert p_lbl is not None and p_lbl["step"]["annotate_action"] == "label" and p_lbl["step"]["text"] == "状态正常" and p_lbl["step"]["color"] == "green"
    p_clr = parse_line_command("clear_annotate")
    assert p_clr is not None and p_clr["step"] == {"action": "annotate", "annotate_action": "clear"}

    # Wait / confirm / done / failed / ignored
    p_wait = parse_line_command("wait 850")
    assert p_wait is not None and p_wait["step"] == {"action": "wait", "ms": 850}
    p_wait_s = parse_line_command("wait 1.2s")
    assert p_wait_s is not None and p_wait_s["step"] == {"action": "wait", "ms": 1200}
    p_conf = parse_line_command("confirm 确认提交 299 元订单")
    assert p_conf is not None and p_conf["kind"] == "confirm" and "299" in p_conf["summary"]
    p_done = parse_line_command("done 已在页面确认播放稻香")
    assert p_done is not None and p_done["kind"] == "done" and "稻香" in p_done["message"]
    p_fail = parse_line_command("failed 页面需要登录")
    assert p_fail is not None and p_fail["kind"] == "failed" and "登录" in p_fail["message"]
    assert parse_line_command("") is None
    assert parse_line_command("# comment") is None
    assert parse_line_command("```") is None
    print("    PASSED: All streaming line commands parsed accurately.")


# ── Test 2: SSE Streaming Real-Time Execution (Line 1 Before Line 2) + JSON Fallback ──


def test_2_sse_realtime_execution_and_json_fallback() -> None:
    print("[2/5] Testing SSE real-time line-by-line dispatch (Line 1 executes BEFORE Line 2 arrives) & JSON fallback...")
    sse_srv, sse_base_url, sse_state = _start_sse_mock_server()
    try:
        edge_win = {
            "hwnd": 45001,
            "title": "GitHub - Microsoft Edge",
            "class_name": "Chrome_WidgetWin_1",
            "process_name": "msedge.exe",
            "pid": 45001,
            "rect": (100, 100, 1380, 820),
            "visible": True,
            "minimized": False,
        }
        with tempfile.TemporaryDirectory() as td:
            dc_path = Path(td) / "desktop-control.json"
            sv = ScreenVisionManager(
                config_path=Path(td) / "sv.json",
                grabber=lambda bbox=None, all_screens=True: _make_sample_image(1280, 720),
                window_provider=lambda: [edge_win],
                self_pid=99999,
            )
            ov = ScreenOverlayManager(
                backend=MockOverlayBackend(),
                cursor_backend=MockVirtualCursorBackend(),
                get_last_capture_meta=sv.get_last_capture_meta,
                self_pid=99999,
            )

            # Gate that opens ONLY after Line 1 click executes -> proves Line 1 runs BEFORE Line 2 is even sent!
            line1_executed_evt = threading.Event()
            exec_mock = _V45MockDesktopExecutor(
                windows=[edge_win],
                foreground_window=edge_win,
                on_click=lambda _rec: line1_executed_evt.set(),
            )
            dc = DesktopActionManager(
                config_path=dc_path,
                executor=exec_mock,
                get_last_capture_meta=sv.get_last_capture_meta,
                compare_patch_at=sv.compare_patch_at,
                overlay_manager=ov,
                self_pid=99999,
                dodge_settle_s=0.0,
            )
            ga = GuiAgentManager(
                desktop_actions=dc,
                screen_vision=sv,
                screen_overlay=ov,
                config_path=dc_path,
                allow_external=False,
                enable_fast_path=True,
            )
            ga.update_config(
                provider=GUI_PROVIDER_OPENAI,
                openai_base_url=sse_base_url,
                openai_model="gpt-6.1-terra",
                openai_api_format="chat_completions",
                reasoning_effort="none",
            )

            # 2a. OpenAI SSE: Line 1 click -> gate waits for Line 1 execution + 120ms -> Line 2 type -> Line 3 done -> Line 4 MUST NOT run!
            sse_state["mode"] = "openai_sse"
            sse_state["chunk_sent_times"].clear()
            sse_state["chunks_to_send"] = [
                ("click 300 200 ", 0.0, None),
                ("点击搜索框\n", 0.0, None),
                ('type "parasite v45" enter clear\n', 0.12, line1_executed_evt),
                ("done 已在搜索框输入并回车\n", 0.02, None),
                ("click 900 900 不该执行的尾行\n", 0.05, None),
            ]

            res = ga.run_goal("在页面搜索框输入 parasite v45 并回车")
            assert res["ok"] is True and res["status"] == "done", res
            assert len(exec_mock.clicks) == 1, f"Expected exactly 1 click (trailing line after done must be aborted): {exec_mock.clicks}"
            assert len(exec_mock.types) == 1 and exec_mock.types[0]["text"] == "parasite v45", exec_mock.types
            assert exec_mock.types[0]["press_enter"] is True and exec_mock.types[0]["clear_first"] is True

            # Verify strict real-time ordering: Line 1 click completed BEFORE Line 2 was even written by server!
            t_click1 = exec_mock.clicks[0]["t_mono"]
            line2_sends = [t for txt, t in sse_state["chunk_sent_times"] if "parasite v45" in txt]
            assert line2_sends, sse_state["chunk_sent_times"]
            assert t_click1 < line2_sends[0], f"Line 1 executed ({t_click1}) AFTER Line 2 sent ({line2_sends[0]})!"

            # Verify explicit_bbox binding on streamed click + first_action_ms & stream_lines_executed telemetry
            click_ev = res["evidence"][0]["result"]["evidence"][0]
            assert click_ev["bbox_source"] == "explicit_frame_bbox", click_ev
            assert isinstance(res.get("first_action_ms"), (int, float)) and res["first_action_ms"] >= 0.0, res
            assert res["stream_lines_executed"] == 2, res
            snap = ga.snapshot()
            assert snap["stats"]["stream_lines_executed"] == 2, snap["stats"]
            assert isinstance(snap["stats"]["first_action_ms"], (int, float)), snap["stats"]
            assert isinstance(snap["last_event"]["first_action_ms"], (int, float)), snap["last_event"]
            assert snap["last_event"]["stream_lines_executed"] == 2, snap["last_event"]
            assert sse_state["requests"][-1]["body"].get("stream") is True, sse_state["requests"][-1]["body"]

            # 2b. Gemini Native `:streamGenerateContent?alt=sse` real-time streaming test
            gem_line1_evt = threading.Event()
            exec_mock.clicks.clear()
            exec_mock.types.clear()
            exec_mock.on_click = lambda _rec: gem_line1_evt.set()
            ga_gem = GuiAgentManager(
                desktop_actions=dc,
                screen_vision=sv,
                screen_overlay=ov,
                config_path=Path(td) / "dc_gem.json",
                base_url=sse_base_url,
                allow_external=False,
            )
            sse_state["mode"] = "gemini_sse"
            sse_state["chunk_sent_times"].clear()
            sse_state["requests"].clear()
            sse_state["chunks_to_send"] = [
                ("click 450 250 点按钮\n", 0.0, None),
                ("done Gemini流式完成\n", 0.08, gem_line1_evt),
            ]
            res_gem = ga_gem.run_goal("点一下页面按钮")
            assert res_gem["ok"] is True and res_gem["status"] == "done", res_gem
            assert ":streamGenerateContent?alt=sse" in sse_state["requests"][0]["path"], sse_state["requests"][0]["path"]
            assert len(exec_mock.clicks) == 1
            t_gem_click = exec_mock.clicks[0]["t_mono"]
            t_gem_done_send = [t for txt, t in sse_state["chunk_sent_times"] if "done" in txt][0]
            assert t_gem_click < t_gem_done_send, "Gemini SSE Line 1 must execute before Line 2 arrives!"
            assert res_gem["stream_lines_executed"] == 1

            # 2c. Seamless JSON fallback (both HTTP JSON response and mock dict vision_caller)
            sse_state["mode"] = "openai_json_fallback"
            res_fb_http = ga.run_goal("检查页面是否已就绪")
            assert res_fb_http["ok"] is True and res_fb_http["status"] == "done" and "JSON 无缝回退成功" in res_fb_http["message"], res_fb_http

            ga_dict = GuiAgentManager(
                desktop_actions=dc,
                screen_vision=sv,
                screen_overlay=ov,
                vision_caller=lambda **_kw: {"status": "done", "thought": "dict fallback", "steps": [], "message": "字典兼容成功"},
                allow_external=False,
            )
            res_dict = ga_dict.run_goal("核对结果")
            assert res_dict["ok"] is True and "字典兼容成功" in res_dict["message"], res_dict
    finally:
        sse_srv.shutdown()
        sse_srv.server_close()
    print("    PASSED: OpenAI SSE + Gemini SSE executed Line 1 before Line 2 arrived, early-aborted after done, and fell back to JSON seamlessly.")


# ── Test 3: Mid-Stream Human Takeover, Emergency Stop, Confirm & Stale Target ─


def test_3_mid_stream_safety_interrupts() -> None:
    print("[3/5] Testing mid-stream human takeover (paused_by_user), emergency_stop, confirm & stale_target aborts...")
    sse_srv, sse_base_url, sse_state = _start_sse_mock_server()
    try:
        app_win = {
            "hwnd": 45002,
            "title": "Muse - 音乐",
            "class_name": "Chrome_WidgetWin_1",
            "process_name": "Muse.exe",
            "pid": 45002,
            "rect": (120, 90, 1400, 810),
            "visible": True,
            "minimized": False,
        }
        with tempfile.TemporaryDirectory() as td:
            dc_path = Path(td) / "desktop-control.json"
            frame_color = [(24, 34, 48)]
            sv = ScreenVisionManager(
                config_path=Path(td) / "sv.json",
                grabber=lambda bbox=None, all_screens=True: _make_sample_image(1280, 720, frame_color[0]),
                window_provider=lambda: [app_win],
                self_pid=99999,
            )
            ov = ScreenOverlayManager(
                backend=MockOverlayBackend(),
                cursor_backend=MockVirtualCursorBackend(),
                get_last_capture_meta=sv.get_last_capture_meta,
                self_pid=99999,
            )
            exec_mock = _V45MockDesktopExecutor(windows=[app_win], foreground_window=app_win)
            dc = DesktopActionManager(
                config_path=dc_path,
                executor=exec_mock,
                get_last_capture_meta=sv.get_last_capture_meta,
                compare_patch_at=sv.compare_patch_at,
                overlay_manager=ov,
                self_pid=99999,
                dodge_settle_s=0.0,
            )
            ga = GuiAgentManager(
                desktop_actions=dc,
                screen_vision=sv,
                screen_overlay=ov,
                config_path=dc_path,
                allow_external=False,
            )
            ga.update_config(
                provider=GUI_PROVIDER_OPENAI,
                openai_base_url=sse_base_url,
                openai_model="gpt-6.1-terra",
                openai_api_format="chat_completions",
            )

            # 3a. Human takeover right after Line 1 -> Line 2 MUST NOT execute and status == paused_by_user
            exec_mock.takeover_active = False
            exec_mock.on_click = lambda _rec: setattr(exec_mock, "takeover_active", True)
            sse_state["mode"] = "openai_sse"
            sse_state["chunks_to_send"] = [
                ("click 200 200 点第一下\n", 0.0, None),
                ("click 300 300 人类接管后不该点\n", 0.02, None),
                ('type "不该输入" enter\n', 0.02, None),
            ]
            r_take = ga.run_goal("测试中途人类接管")
            assert r_take["status"] == "paused_by_user" and r_take.get("paused_by_user") is True, r_take
            assert len(exec_mock.clicks) == 1, exec_mock.clicks
            assert len(exec_mock.types) == 0, exec_mock.types

            # 3b. Emergency stop mid-stream while server is blocked before Line 2
            exec_mock.takeover_active = False
            exec_mock.on_click = None
            exec_mock.clicks.clear()
            exec_mock.types.clear()
            block_evt = threading.Event()
            clicked_evt = threading.Event()
            exec_mock.on_click = lambda _rec: clicked_evt.set()
            sse_state["chunks_to_send"] = [
                ("click 220 220 第一步\n", 0.0, None),
                ('type "急停后不该执行" enter\n', 0.0, block_evt),
            ]

            def _trigger_estop() -> None:
                if clicked_evt.wait(timeout=4.0):
                    time.sleep(0.05)
                    ga.emergency_stop(reason="test_mid_stream_estop")
                    block_evt.set()

            th_es = threading.Thread(target=_trigger_estop, daemon=True)
            th_es.start()
            r_es = ga.run_goal("测试流式中途急停")
            th_es.join(timeout=4.0)
            assert r_es["status"] == "emergency_stopped" and r_es.get("emergency_stopped") is True, r_es
            assert len(exec_mock.clicks) == 1 and len(exec_mock.types) == 0

            # 3c. Streamed `confirm` line immediately interrupts and issues ga_ token without running trailing lines
            exec_mock.on_click = None
            exec_mock.clicks.clear()
            sse_state["chunks_to_send"] = [
                ("confirm 确认彻底删除所选项目\n", 0.0, None),
                ("click 500 500 不该执行的危险点击\n", 0.02, None),
            ]
            r_conf = ga.run_goal("删除选中的项目")
            assert r_conf["status"] == "need_confirm" and r_conf["requires_confirmation"] is True, r_conf
            assert r_conf["confirmation_token"].startswith("ga_"), r_conf
            assert len(exec_mock.clicks) == 0

            # 3d. Streamed `stale_target` aborts remaining lines in round 1 and recovers cleanly in round 2!
            round_calls = [0]
            def _stale_stream_caller(**kw: Any):
                round_calls[0] += 1
                if round_calls[0] == 1:
                    # Mutate live screen color so compare_patch_at detects stale_target before Line 1 click!
                    frame_color[0] = (235, 220, 40)
                    def _gen1():
                        yield "click 400 300 点旧按钮\n"
                        yield 'type "旧图不该输入" enter\n'
                    return _gen1()
                # Round 2 sees stale_target in history and finishes cleanly
                assert "stale_target" in kw["prompt_text"], kw["prompt_text"]
                return iter(["done 已重看新画面并完成处理\n"])

            ga_stale = GuiAgentManager(
                desktop_actions=dc,
                screen_vision=sv,
                screen_overlay=ov,
                vision_caller=_stale_stream_caller,
                allow_external=False,
            )
            exec_mock.types.clear()
            r_stale = ga_stale.run_goal("点击界面按钮并输入")
            assert r_stale["ok"] is True and r_stale["rounds"] == 2, r_stale
            assert len(exec_mock.types) == 0, "Line 2 after stale_target MUST NOT execute!"
    finally:
        sse_srv.shutdown()
        sse_srv.server_close()
    print("    PASSED: Mid-stream human takeover, emergency_stop, confirm, and stale_target all aborted immediately.")


# ── Test 4: 20ms Zero-Model Instant Command Layer ────────────────────────────


def test_4_instant_20ms_command_layer() -> None:
    print("[4/5] Testing 20ms zero-model instant command layer (scroll+15s memory, browser guard, URL whitelist)...")
    # 4a. URL normalization & dangerous scheme rejection
    assert normalize_safe_instant_url("github.com") == ("https://github.com", None)
    assert normalize_safe_instant_url("bilibili.com/video/BV123") == ("https://bilibili.com/video/BV123", None)
    assert normalize_safe_instant_url("https://example.com/path?a=1") == ("https://example.com/path?a=1", None)
    assert normalize_safe_instant_url("http://127.0.0.1:8080") == ("http://127.0.0.1:8080", None)
    assert normalize_safe_instant_url("javascript:alert(1)") == (None, "invalid_url_scheme")
    assert normalize_safe_instant_url("file:///C:/Windows/System32/cmd.exe") == (None, "invalid_url_scheme")
    assert normalize_safe_instant_url("data:text/html,<h1>x</h1>") == (None, "invalid_url_scheme")
    assert normalize_safe_instant_url("vbscript:msgbox(1)") == (None, "invalid_url_scheme")
    assert normalize_safe_instant_url("calc.exe") == (None, None)  # Local executable is NOT treated as web domain!
    assert normalize_safe_instant_url("notes.txt") == (None, None)

    # 4b. Browser process classification
    for proc in ("chrome.exe", "msedge.exe", "firefox.exe", "brave.exe", "arc.exe", "opera.exe"):
        assert proc in KNOWN_BROWSER_PROCESSES
        assert is_known_browser_window({"process_name": proc}) is True
    for non_b in ("notepad.exe", "Code.exe", "Weixin.exe", "QQMusic.exe", ""):
        assert is_known_browser_window({"process_name": non_b}) is False

    # 4c. Live GuiAgentManager instant-command tests (0 vision calls for instant hits!)
    chrome_win = {
        "hwnd": 55001,
        "title": "GitHub - Google Chrome",
        "class_name": "Chrome_WidgetWin_1",
        "process_name": "chrome.exe",
        "pid": 55001,
        "rect": (80, 60, 1480, 900),
        "visible": True,
        "minimized": False,
    }
    notepad_win = {
        "hwnd": 55002,
        "title": "无标题 - 记事本",
        "class_name": "Notepad",
        "process_name": "notepad.exe",
        "pid": 55002,
        "rect": (200, 120, 1000, 720),
        "visible": True,
        "minimized": False,
    }
    vision_calls: List[str] = []

    def _mock_vision_counter(**kw: Any) -> Dict[str, Any]:
        vision_calls.append(str(kw.get("meta", {}).get("goal") or ""))
        return {"status": "done", "thought": "视觉兜底", "steps": [], "message": "已由视觉模型安全接管"}

    with tempfile.TemporaryDirectory() as td:
        dc_path = Path(td) / "desktop-control.json"
        exec_mock = _V45MockDesktopExecutor(windows=[chrome_win, notepad_win], foreground_window=chrome_win)
        sv = ScreenVisionManager(
            config_path=Path(td) / "sv.json",
            grabber=lambda bbox=None, all_screens=True: _make_sample_image(1280, 720),
            window_provider=lambda: [exec_mock.foreground_window] if exec_mock.foreground_window else [chrome_win],
            self_pid=99999,
        )
        dc = DesktopActionManager(
            config_path=dc_path,
            executor=exec_mock,
            get_last_capture_meta=sv.get_last_capture_meta,
            self_pid=99999,
        )
        ga = GuiAgentManager(
            desktop_actions=dc,
            screen_vision=sv,
            config_path=dc_path,
            vision_caller=_mock_vision_counter,
            allow_external=False,
        )

        # Scroll instant commands (0 vision calls)
        for phrase, expected_sign in (
            ("往下滑", -1),
            ("向下滚", -1),
            ("向上滑", 1),
            ("往上滚", 1),
            ("滚到底", -1),
            ("回到顶部", 1),
        ):
            r = ga.run_goal(phrase)
            assert r["ok"] is True and r["fast_path"] is True and r["rounds"] == 0, (phrase, r)
            assert (r["delta"] < 0) == (expected_sign < 0), (phrase, r)
        assert len(vision_calls) == 0

        # 15s scroll memory: "往下滑" (-480) -> "再来一点" (-240 half) -> "继续滑" (-240 repeat)
        r_down = ga.run_goal("往下滑")
        assert r_down["delta"] == -480
        r_bit = ga.run_goal("再来一点")
        assert r_bit["ok"] is True and r_bit["fast_path"] is True and r_bit["from_scroll_memory"] is True and r_bit["delta"] == -240, r_bit
        r_cont = ga.run_goal("继续滑")
        assert r_cont["ok"] is True and r_cont["fast_path"] is True and r_cont["from_scroll_memory"] is True and r_cont["delta"] == -240, r_cont

        # Direction flip: "向上滑" (+480) -> "再滚一点" (+240)
        r_up = ga.run_goal("向上滑")
        assert r_up["delta"] == 480
        r_up_bit = ga.run_goal("再滚一点")
        assert r_up_bit["ok"] is True and r_up_bit["delta"] == 240 and r_up_bit["from_scroll_memory"] is True, r_up_bit
        assert len(vision_calls) == 0

        # Expired (>15s) scroll memory MUST NOT blindly scroll -> falls back to vision!
        expired_mem = {"delta": -480, "direction": "down", "ts": 100.0}
        assert _match_fast_path("再来一点", last_scroll=expired_mem, now=100.0 + SCROLL_MEMORY_TTL_S + 1.0) is None
        assert _match_fast_path("再滚一点", last_scroll=expired_mem, now=100.0 + SCROLL_MEMORY_TTL_S + 1.0) is None
        assert _match_fast_path("继续滑", last_scroll=expired_mem, now=100.0 + SCROLL_MEMORY_TTL_S + 1.0) is None

        # Browser navigation hotkeys: ALLOWED when Chrome is foreground (all 10!)
        exec_mock.foreground_window = chrome_win
        exec_mock.hotkeys.clear()
        browser_cases = [
            ("下一个标签页", "ctrl+tab"),
            ("上一个标签页", "ctrl+shift+tab"),
            ("新建标签页", "ctrl+t"),
            ("刷新页面", "ctrl+r"),
            ("后退", "alt+left"),
            ("前进", "alt+right"),
            ("网页放大", "ctrl+="),
            ("网页缩小", "ctrl+-"),
            ("恢复缩放", "ctrl+0"),
            ("页面查找", "ctrl+f"),
        ]
        for phrase, exp_key in browser_cases:
            r = ga.run_goal(phrase)
            assert r["ok"] is True and r["fast_path"] is True and r["rounds"] == 0, (phrase, r)
            assert exec_mock.hotkeys[-1]["keys"] == exp_key, (phrase, exec_mock.hotkeys[-1])
        assert len(vision_calls) == 0

        # Browser navigation hotkeys: SAFELY FALL BACK TO VISION when Notepad is foreground (0 hotkeys pressed!)
        exec_mock.foreground_window = notepad_win
        hk_before = len(exec_mock.hotkeys)
        for phrase, _exp_key in browser_cases:
            assert _match_fast_path(phrase, foreground_window=notepad_win) is None, f"Should not fast-path {phrase} in notepad!"
        r_np = ga.run_goal("刷新页面")
        assert r_np["ok"] is True and r_np["rounds"] == 1 and not r_np.get("fast_path"), r_np
        assert len(exec_mock.hotkeys) == hk_before, "Browser hotkey MUST NOT be pressed when non-browser is foreground!"
        assert len(vision_calls) == 1

        # Direct URL / bare-domain instant open + dangerous scheme rejection (0 vision calls!)
        vision_before = len(vision_calls)
        exec_mock.opened_urls.clear()
        for phrase, exp_url in (
            ("打开 github.com", "https://github.com"),
            ("打开 bilibili.com", "https://bilibili.com"),
            ("打开 https://docs.python.org/3/", "https://docs.python.org/3/"),
        ):
            r_u = ga.run_goal(phrase)
            assert r_u["ok"] is True and r_u["fast_path"] is True and r_u["rounds"] == 0, (phrase, r_u)
            assert exec_mock.opened_urls[-1] == exp_url, (phrase, exec_mock.opened_urls)

        opened_before = len(exec_mock.opened_urls)
        for bad_phrase in (
            "打开 javascript:alert(1)",
            "打开 file:///C:/Windows/System32/cmd.exe",
            "打开 data:text/html,<script>alert(1)</script>",
        ):
            r_bad = ga.run_goal(bad_phrase)
            assert r_bad["ok"] is False and r_bad.get("blocked") is True and r_bad.get("error_code") == "invalid_url_scheme", (bad_phrase, r_bad)
        assert len(exec_mock.opened_urls) == opened_before, "Dangerous URL scheme MUST NEVER call executor.open_url!"
        assert len(vision_calls) == vision_before, "Direct URL open/reject must use 0 vision model calls!"

        # Existing window_action fast path still intact (shrink / snap_left)
        r_sh = ga.run_goal("把当前窗口缩小一点")
        assert r_sh["ok"] is True and r_sh["fast_path"] is True and r_sh["rounds"] == 0, r_sh
    print("    PASSED: Scroll+15s memory, browser context guard (10 hotkeys), bare-domain URL & dangerous scheme rejection all verified.")


# ── Test 5: Live CompanionServer /api/status v45 Telemetry ───────────────────


def test_5_companion_server_v45_status() -> None:
    print("[5/5] Testing CompanionServer /api/status backend_version=45 & v45 telemetry fields...")
    breeze_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockBreezeHandler)
    breeze_port = breeze_srv.server_address[1]
    threading.Thread(target=breeze_srv.serve_forever, name="mock-breeze-v45", daemon=True).start()

    try:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            presets_path = td_p / "presets.json"
            presets_path.write_text(
                json.dumps(
                    {
                        "active_id": "p1",
                        "presets": [{"id": "p1", "name": "Mock", "voice_id": "v_default", "instruction": "Speak clearly."}],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            srv_exec = _V45MockDesktopExecutor(windows=[], foreground_window=None)
            srv = CompanionServer(
                project_dir=PROJECT_DIR,
                host="127.0.0.1",
                port=_find_free_port(),
                enable_test_hooks=True,
                skip_asr_warm=True,
                skip_smart_turn_warm=True,
                fake_mic=True,
                breeze_base_url=f"http://127.0.0.1:{breeze_port}",
                presets_path=presets_path,
                policy_path=td_p / "policy.json",
                chat_config_path=td_p / "chat.json",
                orca_target_config_path=td_p / "orca.json",
                auto_discover_orca_targets=False,
                allow_filler_warm=False,
                filler_cache_dir=td_p / "fillers",
                filler_config_path=td_p / "filler.json",
                vad_config_path=td_p / "vad.json",
                hotwords_config_path=td_p / "hotwords.json",
                dual_brain_config_path=td_p / "dual-brain.json",
                voice_engine_config_path=td_p / "voice-engine.json",
                desktop_control_config_path=td_p / "desktop-control.json",
                desktop_executor=srv_exec,
                screen_vision_config_path=td_p / "screen-vision.json",
                screen_grabber=lambda bbox=None, all_screens=True: _make_sample_image(1280, 720),
                screen_window_provider=lambda: [],
                screen_overlay_backend=MockOverlayBackend(),
                focus_prefs_path=td_p / "focus.json",
                audio_purifier_config_path=td_p / "audio-purifier.json",
                owner_voiceprint_path=td_p / "vp.json",
            )
            srv_ready = threading.Event()
            srv_stop = threading.Event()

            def _run_srv() -> None:
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)

                async def _main() -> None:
                    runner = await srv.start()
                    srv_ready.set()
                    try:
                        while not srv_stop.is_set():
                            await asyncio.sleep(0.03)
                    finally:
                        srv.bridge.shutdown()
                        await runner.cleanup()

                try:
                    loop.run_until_complete(_main())
                finally:
                    loop.close()

            th = threading.Thread(target=_run_srv, name="v45-companion-srv", daemon=True)
            th.start()
            assert srv_ready.wait(timeout=8.0), "CompanionServer failed to start"
            base_url = f"http://127.0.0.1:{srv.actual_port}"
            try:
                code, st = _http_json(f"{base_url}/api/status")
                assert code == 200 and st["backend_version"] >= 45, st
                assert st["gui_agent"]["version"] >= 45, st["gui_agent"]
                assert st["desktop_control"]["version"] >= 45, st["desktop_control"]
                assert st["screen_overlay"]["version"] >= 45, st["screen_overlay"]
                assert "stream_lines_executed" in st["gui_agent"]["stats"], st["gui_agent"]["stats"]
                assert "first_action_ms" in st["gui_agent"]["stats"], st["gui_agent"]["stats"]
                assert "first_action_ms" in st["gui_agent"], st["gui_agent"]
                assert "stream_lines_executed" in st["gui_agent"], st["gui_agent"]
            finally:
                srv_stop.set()
                th.join(timeout=8.0)
    finally:
        breeze_srv.shutdown()
        breeze_srv.server_close()
    print("    PASSED: /api/status reports backend_version=45 with v45 streaming telemetry fields.")


def main() -> None:
    set_winmm_blocked(True)
    test_1_line_command_grammar_parser()
    test_2_sse_realtime_execution_and_json_fallback()
    test_3_mid_stream_safety_interrupts()
    test_4_instant_20ms_command_layer()
    test_5_companion_server_v45_status()
    winmm_counts = get_winmm_call_counts()
    assert sum(winmm_counts.values()) == 0, f"Unexpected WinMM calls in isolated test: {winmm_counts}"
    print(
        "\nALL v45 TESTS PASSED: backend_version=45, SSE line-command streaming (Line 1 before Line 2), "
        "JSON fallback, mid-stream safety aborts, 20ms instant command layer, first_action_ms telemetry, 0 WinMM calls."
    )


if __name__ == "__main__":
    main()
