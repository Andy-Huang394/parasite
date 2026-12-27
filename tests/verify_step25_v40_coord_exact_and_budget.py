"""Isolated unit + HTTP mock + CompanionServer regression suite for parasite v40 (backend_version=40).

Verifies the 3 real-world v39 bug fixes with 100% strict isolation (ZERO real mouse/keyboard,
ZERO real desktop screenshots, ZERO real external network, ZERO WinMM):

1. Single-Coordinate-System Contract & Zero Pixel Drift:
   - `gui_agent` passes exact per-round `explicit_bbox` + `explicit_scope` from the captured frame
     to every `click` / `double_click` / `right_click` / `drag` / `scroll` / `annotate` step in `desktop_act`.
   - Even when `screen_vision.default_scope == "screen"` (or `last_capture_meta` is stale/mismatched)
     and the vision model outputs `"scope": "window"`, `desktop_click` uses `bbox_source="explicit_frame_bbox"`
     and NEVER falls back to `fallback_top_window`.
   - Exact mathematical 0-pixel-error verification between `screen_frames` 0-1000 grid ruler
     (`compute_grid_ruler_pixel` + `draw_coordinate_grid_overlay`) and `desktop_actions.map_normalized_to_physical`
     on both non-zero offset high-DPI window `[150, 150, 1800, 1260]` and full screen `[0, 0, 2560, 1440]`.
   - Smart initial scope preference: prefers `scope="window"` when target business app is visible in foreground
     (even if `screen-vision.json` had `default_scope="screen"`), and `scope="screen"` for desktop/cross-window goals.
2. Vision Payload, Fast Failover & Sanitized Observability (`round_ms` + `primary_error_reason`):
   - `build_vision_request_payload` constructs valid Gemini v1beta `inlineData` + `responseMimeType` +
     `maxOutputTokens=2048` + `thinkingConfig`.
   - Simulated primary HTTP 503 leaking fake secrets triggers clean failover to `gemini-3.5-flash-lite`
     and records `round_ms` + redacted `primary_error_reason` (zero secret leak!) in `audit_log` and `last_event`.
3. Per-Goal 12-Click Budget & Reset (`reset_turn_click_budget(max_steps=12)`):
   - Standalone non-`gui_agent` clicks retain safe `max_click_steps=5` limit.
   - `gui_agent.run_goal()` elevates & resets click budget to 12 per goal: >5 clicks (6..12) succeed,
     13th click within same goal trips circuit breaker, and a new `run_goal()` resets cleanly to 0/12.
   - Plain `reset_turn_click_budget()` (normal user turn) restores default `max_click_steps=5`.
4. Live `/api/status` reports `backend_version == 40` and v40 subsystem versions with 0 WinMM calls.
"""

from __future__ import annotations

import asyncio
import base64
import http.server
import io
import json
from pathlib import Path
import socketserver
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
import urllib.request

import numpy as np
from PIL import Image, ImageDraw

sys.dont_write_bytecode = True

PROJECT_DIR = Path(__file__).resolve().parent.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from desktop_actions import (  # noqa: E402
    DEFAULT_MAX_CLICK_STEPS,
    DESKTOP_CONTROL_VERSION,
    DesktopActionManager,
    map_normalized_to_physical,
)
from gui_agent import (  # noqa: E402
    DEFAULT_GUI_FALLBACK_MODEL,
    DEFAULT_GUI_MAX_CLICK_STEPS,
    DEFAULT_GUI_PRIMARY_MODEL,
    GUI_AGENT_VERSION,
    GuiAgentManager,
    _sanitize_vision_error,
    build_vision_request_payload,
)
from mic_winmm import get_winmm_call_counts, set_winmm_blocked  # noqa: E402
from screen_frames import (  # noqa: E402
    SCREEN_VISION_VERSION,
    ScreenVisionManager,
    compute_grid_ruler_pixel,
    draw_coordinate_grid_overlay,
)
from screen_overlay import (  # noqa: E402
    SCREEN_OVERLAY_VERSION,
    MockOverlayBackend,
    ScreenOverlayManager,
)
from server import CompanionServer  # noqa: E402


WINDOW_BBOX: Tuple[int, int, int, int] = (150, 150, 1800, 1260)  # 1650 x 1110 non-zero offset
SCREEN_BBOX: Tuple[int, int, int, int] = (0, 0, 2560, 1440)      # 2560 x 1440 high-DPI screen


def _api_get(base_url: str, path: str) -> Dict[str, Any]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(base_url + path, timeout=8) as r:
        return json.loads(r.read().decode("utf-8"))


class _MockBreezeHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def do_GET(self) -> None:
        if self.path == "/health":
            payload = {"status": "ok", "model_loaded": True}
        elif self.path == "/v1/voices":
            payload = {"voices": [{"voice_id": "mock_v40", "name": "Mock V40"}]}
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


class _MockFailoverVisionHTTPHandler(http.server.BaseHTTPRequestHandler):
    requests_seen: List[Dict[str, Any]] = []

    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode("utf-8", "replace")
        body = json.loads(raw)
        api_key = self.headers.get("x-goog-api-key", "")
        self.requests_seen.append({"path": self.path, "body": body, "api_key": api_key})

        if DEFAULT_GUI_PRIMARY_MODEL in self.path:
            # Simulate HTTP 503 whose body echoes synthetic secret-like patterns; must be redacted!
            fake_g_tok = "AIza" + "FakeLeakToken1234567890"
            fake_o_tok = "sk-" + "fakeLeakSecret123456"
            err_payload = {
                "error": {
                    "code": 503,
                    "message": (
                        f"Model overloaded for key={api_key} "
                        f"Bearer secretTokenValue99999999 {fake_g_tok} {fake_o_tok}"
                    ),
                }
            }
            out = json.dumps(err_payload).encode("utf-8")
            self.send_response(503)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
            return

        ok_plan = {
            "status": "done",
            "thought": "Fallback model completed visual check cleanly",
            "steps": [],
            "message": "备模型兜底验收完成。",
        }
        resp_obj = {
            "candidates": [
                {
                    "content": {
                        "role": "model",
                        "parts": [{"text": json.dumps(ok_plan, ensure_ascii=False)}],
                    }
                }
            ]
        }
        out = json.dumps(resp_obj, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


class MockV40ScreenEnv:
    """In-memory high-DPI screen & non-zero offset window environment (ZERO real screenshots)."""

    def __init__(self, win_bbox: Tuple[int, int, int, int] = WINDOW_BBOX, scr_bbox: Tuple[int, int, int, int] = SCREEN_BBOX):
        self.win_bbox = win_bbox
        self.scr_bbox = scr_bbox
        self.show_window = True
        self.grab_history: List[Optional[Tuple[int, int, int, int]]] = []

    def window_provider(self) -> List[Dict[str, Any]]:
        if not self.show_window:
            return []
        return [
            {
                "hwnd": 40001,
                "title": "QQ音乐 - 音乐馆",
                "class_name": "TXGuiFoundation",
                "process_name": "QQMusic.exe",
                "pid": 40100,
                "rect": self.win_bbox,
                "visible": True,
                "minimized": False,
                "cloaked": False,
            }
        ]

    def grab(self, bbox: Optional[Tuple[int, int, int, int]] = None, *, all_screens: bool = True) -> Image.Image:
        self.grab_history.append(bbox)
        if bbox is None:
            w = self.scr_bbox[2] - self.scr_bbox[0]
            h = self.scr_bbox[3] - self.scr_bbox[1]
            return Image.new("RGB", (w, h), (16, 20, 28))
        l, t, r, b = (int(bbox[0]), int(bbox[1]), int(bbox[2]), int(bbox[3]))
        return Image.new("RGB", (max(16, r - l), max(16, b - t)), (22, 30, 44))


class MockV40DesktopExecutor:
    """In-memory desktop executor recording exact physical coordinates (ZERO real Win32 calls)."""

    def __init__(self, screen_env: MockV40ScreenEnv):
        self.screen_env = screen_env
        self.clicks: List[Dict[str, Any]] = []
        self.drags: List[Dict[str, Any]] = []
        self.scrolls: List[Dict[str, Any]] = []
        self.cursor: Tuple[int, int] = (20, 30)

    def list_windows(self, filter_text: str = "") -> List[Dict[str, Any]]:
        return self.screen_env.window_provider()

    def get_foreground_window(self) -> Optional[Dict[str, Any]]:
        wins = self.screen_env.window_provider()
        return dict(wins[0]) if wins else None

    def get_top_business_window(self, self_pid: Optional[int] = None) -> Optional[Dict[str, Any]]:
        wins = self.screen_env.window_provider()
        return dict(wins[0]) if wins else None

    def window_at_point(self, px: int, py: int) -> Optional[Dict[str, Any]]:
        wins = self.screen_env.window_provider()
        if wins:
            l, t, r, b = wins[0]["rect"]
            if l <= px < r and t <= py < b:
                return dict(wins[0])
        return None

    def get_screen_rect(self) -> Tuple[int, int, int, int]:
        return self.screen_env.scr_bbox

    def get_cursor_pos(self) -> Tuple[int, int]:
        return self.cursor

    def set_cursor_pos(self, x: int, y: int) -> bool:
        self.cursor = (int(x), int(y))
        return True

    def click_at(self, px: int, py: int, *, button: str = "left", is_aborted: Callable[[], bool]) -> Dict[str, Any]:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped"}
        self.clicks.append({"x": int(px), "y": int(py), "button": button})
        return {"ok": True, "x": int(px), "y": int(py), "button": button}

    def drag_to(
        self,
        px1: int,
        py1: int,
        px2: int,
        py2: int,
        *,
        duration_ms: int = 220,
        is_aborted: Callable[[], bool],
    ) -> Dict[str, Any]:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped"}
        self.drags.append({"x1": int(px1), "y1": int(py1), "x2": int(px2), "y2": int(py2)})
        return {"ok": True, "x1": int(px1), "y1": int(py1), "x2": int(px2), "y2": int(py2)}

    def scroll_at(
        self,
        px: Optional[int],
        py: Optional[int],
        delta: int,
        *,
        is_aborted: Callable[[], bool],
    ) -> Dict[str, Any]:
        if is_aborted():
            return {"ok": False, "aborted": True, "error_code": "emergency_stopped"}
        self.scrolls.append({"x": px, "y": py, "delta": int(delta)})
        return {"ok": True, "x": px, "y": py, "delta": int(delta)}


def test_grid_ruler_and_physical_mapping_zero_error() -> None:
    print("[1/5] Verifying 0-pixel mathematical correspondence (grid ruler <-> physical bbox)...")

    for label, bbox in (("offset_window", WINDOW_BBOX), ("full_screen", SCREEN_BBOX)):
        left, top, right, bottom = bbox
        bw = right - left
        bh = bottom - top

        # 1a. Verify exact mathematical identity across dense sample points including (330, 145)
        for xn in (0, 50, 100, 250, 330, 440, 500, 645, 750, 900, 1000):
            for yn in (0, 50, 100, 145, 210, 310, 500, 800, 900, 1000):
                px, py = map_normalized_to_physical(xn, yn, bbox)
                exp_x = max(left, min(right - 1, left + int(round((xn / 1000.0) * bw))))
                exp_y = max(top, min(bottom - 1, top + int(round((yn / 1000.0) * bh))))
                assert px == exp_x and py == exp_y, f"{label} ({xn},{yn}): got ({px},{py}) != expected ({exp_x},{exp_y})"

                # Verify compute_grid_ruler_pixel matches physical offset with 0 pixel error!
                gx = compute_grid_ruler_pixel(xn, bw)
                gy = compute_grid_ruler_pixel(yn, bh)
                assert left + gx == px, f"{label} x ruler drift: {left + gx} != {px}"
                assert top + gy == py, f"{label} y ruler drift: {top + gy} != {py}"

        # 1b. Verify actual drawn red grid pixels in draw_coordinate_grid_overlay align at 0px error
        clean_img = Image.new("RGB", (bw, bh), (20, 20, 20))
        gridded = draw_coordinate_grid_overlay(clean_img)
        arr = np.asarray(gridded, dtype=np.int16)
        for val in (100, 300, 500, 700, 900):
            px_phys, py_phys = map_normalized_to_physical(val, val, bbox)
            rel_x = px_phys - left
            rel_y = py_phys - top
            # Check vertical line at mid-height (away from top pill labels) and horizontal line at mid-width
            sample_y = bh // 2
            sample_x = bw // 2
            # Red channel elevated significantly over background 20 on the exact pixel column/row
            assert arr[sample_y, rel_x, 0] > 60, f"{label} vertical grid line at {val} (x={rel_x}) missing!"
            assert arr[rel_y, sample_x, 0] > 60, f"{label} horizontal grid line at {val} (y={rel_y}) missing!"
            # Neighboring non-line pixel away from intersections remains background 20
            if rel_x + 5 < bw and abs(sample_y - compute_grid_ruler_pixel(500, bh)) > 6:
                assert arr[sample_y, rel_x + 5, 0] == 20

    # Specifically assert the real v39 bug numbers:
    # (330, 145) in screen [0,0,2560,1440] == (845, 209), whereas in window [150,150,1800,1260] == (694, 311)
    assert map_normalized_to_physical(330, 145, SCREEN_BBOX) == (845, 209)
    assert map_normalized_to_physical(330, 145, WINDOW_BBOX) == (694, 311)
    print("    PASSED: 0-pixel grid ruler <-> physical pixel identity verified.")


def test_single_coordinate_contract_never_fallbacks() -> None:
    print("[2/5] Verifying explicit_bbox propagation eliminates fallback_top_window drift...")

    screen_env = MockV40ScreenEnv(win_bbox=WINDOW_BBOX, scr_bbox=SCREEN_BBOX)
    mock_exec = MockV40DesktopExecutor(screen_env)
    mock_overlay = MockOverlayBackend()
    sv_mgr = ScreenVisionManager(
        grabber=screen_env.grab,
        window_provider=screen_env.window_provider,
        self_pid=99999,
    )
    # Reproduce real user's screen-vision.json setting: default_scope = "screen"!
    sv_mgr.default_scope = "screen"
    ov_mgr = ScreenOverlayManager(
        backend=mock_overlay,
        get_last_capture_meta=sv_mgr.get_last_capture_meta,
        get_screen_rect=lambda: SCREEN_BBOX,
        enable_expiry_timer=False,
    )
    dc_mgr = DesktopActionManager(
        executor=mock_exec,
        self_pid=99999,
        get_last_capture_meta=sv_mgr.get_last_capture_meta,
        sensitive_keywords_provider=lambda: list(sv_mgr.sensitive_keywords),
        overlay_manager=ov_mgr,
    )

    # Case A: Forced scope="screen" capture, while vision model mistakenly writes "scope": "window" on all steps!
    # In v39 this threw away last_capture_meta -> fallback_top_window [150,150,1800,1260] -> (694, 311) (151px drift!).
    # In v40 gui_agent passes explicit_bbox=[0,0,2560,1440] & explicit_scope="screen" -> exact (845, 209)!
    rounds_seen: List[Dict[str, Any]] = []

    def _screen_scope_vision(**kwargs: Any) -> Dict[str, Any]:
        rounds_seen.append(dict(kwargs["meta"]))
        if kwargs["round_idx"] == 1:
            return {
                "status": "continue",
                "thought": "全屏截图上搜索框位于 (330, 145)，即使误填 scope=window 也必须锁死本帧物理边界",
                "steps": [
                    {"action": "click", "x_norm": 330, "y_norm": 145, "scope": "window", "reason": "点击搜索框"},
                    {"action": "double_click", "x_norm": 500, "y_norm": 500, "scope": "window", "reason": "双击条目"},
                    {"action": "right_click", "x_norm": 750, "y_norm": 250, "scope": "window", "reason": "右键菜单"},
                    {"action": "drag", "x1_norm": 100, "y1_norm": 200, "x2_norm": 600, "y2_norm": 200, "scope": "window"},
                    {"action": "annotate", "annotate_action": "draw_box", "x1": 300, "y1": 100, "x2": 400, "y2": 200, "text": "搜索框", "scope": "window"},
                ],
                "message": "执行全套动作",
            }
        return {"status": "done", "thought": "完成", "steps": [], "message": "ok"}

    ga = GuiAgentManager(
        desktop_actions=dc_mgr,
        screen_vision=sv_mgr,
        screen_overlay=ov_mgr,
        vision_caller=_screen_scope_vision,
        allow_external=False,
        enable_fast_path=False,
    )
    res_scr = ga.run_goal("在全屏桌面里点击搜索框", scope="screen")
    assert res_scr["ok"] is True and res_scr["status"] == "done", res_scr
    assert rounds_seen[0]["scope"] == "screen"
    assert rounds_seen[0]["frame_bbox"] == list(SCREEN_BBOX), rounds_seen[0]

    act_ev = res_scr["evidence"][0]["result"]["evidence"]
    # Verify ZERO steps used fallback_top_window; ALL used explicit_frame_bbox!
    for idx in (0, 1, 2, 3, 4):
        assert act_ev[idx]["bbox_source"] == "explicit_frame_bbox", act_ev[idx]
        assert act_ev[idx]["bbox"] == list(SCREEN_BBOX), act_ev[idx]
    assert (act_ev[0]["x"], act_ev[0]["y"]) == (845, 209), f"Expected exact screen (845,209), got {(act_ev[0]['x'], act_ev[0]['y'])}"
    assert (act_ev[1]["x"], act_ev[1]["y"]) == (1280, 720), act_ev[1]
    assert (act_ev[2]["x"], act_ev[2]["y"]) == (1920, 360), act_ev[2]
    assert (act_ev[3]["x1"], act_ev[3]["y1"], act_ev[3]["x2"], act_ev[3]["y2"]) == (256, 288, 1536, 288), act_ev[3]
    assert (act_ev[4]["x1_px"], act_ev[4]["y1_px"], act_ev[4]["x2_px"], act_ev[4]["y2_px"]) == (768, 144, 1024, 288), act_ev[4]

    # Case B: Smart default scope! Even though sv_mgr.default_scope == "screen", when target app window is open
    # and goal is an app task (not desktop-wide), gui_agent prefers scope="window" -> bbox=[150,150,1800,1260]!
    mock_exec.clicks.clear()
    win_rounds: List[Dict[str, Any]] = []

    def _window_pref_vision(**kwargs: Any) -> Dict[str, Any]:
        win_rounds.append(dict(kwargs["meta"]))
        if kwargs["round_idx"] == 1:
            return {
                "status": "continue",
                "thought": "窗口截图更清晰，点击 (330, 145)",
                "steps": [
                    # Deliberately omit scope or pass wrong scope="screen" -> still locked to captured window bbox!
                    {"action": "click", "x_norm": 330, "y_norm": 145, "scope": "screen", "reason": "点击窗口内搜索框"},
                ],
                "message": "点击窗口内搜索框",
            }
        return {"status": "done", "thought": "ok", "steps": [], "message": "done"}

    ga_win = GuiAgentManager(
        desktop_actions=dc_mgr,
        screen_vision=sv_mgr,
        screen_overlay=ov_mgr,
        vision_caller=_window_pref_vision,
        allow_external=False,
        enable_fast_path=False,
    )
    res_win = ga_win.run_goal("在QQ音乐中搜索并播放晴天", app_hint="QQ音乐")
    assert res_win["ok"] is True, res_win
    assert win_rounds[0]["scope"] == "window", f"Expected smart window scope, got {win_rounds[0]}"
    assert win_rounds[0]["frame_bbox"] == list(WINDOW_BBOX), win_rounds[0]
    ev_win = res_win["evidence"][0]["result"]["evidence"][0]
    assert ev_win["bbox_source"] == "explicit_frame_bbox", ev_win
    assert ev_win["bbox"] == list(WINDOW_BBOX), ev_win
    assert (ev_win["x"], ev_win["y"]) == (694, 311), ev_win

    # Case C: Even if last_capture_meta is completely None/expired, explicit_bbox on desktop_click works with 0 drift!
    dc_no_meta = DesktopActionManager(
        executor=mock_exec,
        self_pid=99999,
        get_last_capture_meta=lambda: None,
        overlay_manager=ov_mgr,
    )
    r_direct = dc_no_meta.desktop_click(
        330,
        145,
        scope="window",
        explicit_bbox=WINDOW_BBOX,
        explicit_scope="window",
        reason="无缓存直传边界点击",
    )
    assert r_direct["ok"] is True and r_direct["bbox_source"] == "explicit_frame_bbox", r_direct
    assert (r_direct["x"], r_direct["y"]) == (694, 311), r_direct

    ov_mgr.shutdown()
    print("    PASSED: explicit_frame_bbox strictly enforced with 0px error & smart window scope.")


def test_gui_agent_click_budget_12_and_reset() -> None:
    print("[3/5] Verifying standalone 5-click limit vs gui_agent 12-click self-recovery budget & reset...")

    screen_env = MockV40ScreenEnv(win_bbox=WINDOW_BBOX, scr_bbox=SCREEN_BBOX)
    mock_exec = MockV40DesktopExecutor(screen_env)
    sv_mgr = ScreenVisionManager(grabber=screen_env.grab, window_provider=screen_env.window_provider, self_pid=99999)
    dc_mgr = DesktopActionManager(
        executor=mock_exec,
        self_pid=99999,
        get_last_capture_meta=sv_mgr.get_last_capture_meta,
    )
    sv_mgr.capture(scope="window", dedupe=False, trigger="gui_agent", grid_overlay=True)

    # 3a. Standalone non-gui_agent calls still enforce safe max_click_steps=5
    assert DEFAULT_MAX_CLICK_STEPS == 5
    assert DEFAULT_GUI_MAX_CLICK_STEPS == 12
    for i in range(5):
        r = dc_mgr.desktop_click(200 + i * 20, 200, scope="window", reason=f"普通点击 {i + 1}")
        assert r["ok"] is True and r["max_click_steps"] == 5, r
    r6 = dc_mgr.desktop_click(400, 200, scope="window", reason="第6次普通点击应被熔断")
    assert r6["ok"] is False and r6["error_code"] == "click_step_limit_reached" and r6["max_click_steps"] == 5, r6

    # 3b. gui_agent.run_goal() resets & elevates budget to 12: 8 clicks (exceeding 5!) succeed cleanly
    mock_exec.clicks.clear()

    def _eight_click_recovery_vision(**kwargs: Any) -> Dict[str, Any]:
        r_idx = kwargs["round_idx"]
        if r_idx <= 4:
            # 2 clicks per round x 4 rounds = 8 total clicks (>5!)
            return {
                "status": "continue",
                "thought": f"第 {r_idx} 轮纠偏点击（2 次）",
                "steps": [
                    {"action": "click", "x_norm": 250 + r_idx * 40, "y_norm": 200, "reason": f"纠偏点击 A-{r_idx}"},
                    {"action": "click", "x_norm": 260 + r_idx * 40, "y_norm": 260, "reason": f"纠偏点击 B-{r_idx}"},
                ],
                "message": f"纠偏第 {r_idx} 轮",
            }
        return {"status": "done", "thought": "8 次纠偏点击全部成功完成", "steps": [], "message": "已成功纠偏并完成。"}

    ga = GuiAgentManager(
        desktop_actions=dc_mgr,
        screen_vision=sv_mgr,
        vision_caller=_eight_click_recovery_vision,
        allow_external=False,
        enable_fast_path=False,
    )
    r_rec = ga.run_goal("多步纠偏自救任务")
    assert r_rec["ok"] is True and r_rec["status"] == "done", r_rec
    assert len(mock_exec.clicks) == 8, f"Expected 8 clicks to succeed, got {len(mock_exec.clicks)}"
    assert dc_mgr.snapshot()["turn_click_count"] == 8 and dc_mgr.snapshot()["max_click_steps"] == 12

    # 3c. 12 clicks succeed and 13th click in SAME goal is still circuit-broken (anti-infinite-loop preserved!)
    mock_exec.clicks.clear()

    def _thirteen_click_vision(**kwargs: Any) -> Dict[str, Any]:
        r_idx = kwargs["round_idx"]
        if r_idx <= 3:
            # 4 clicks per round x 3 = 12 clicks
            return {
                "status": "continue",
                "thought": f"第 {r_idx} 轮 4 次点击",
                "steps": [
                    {"action": "click", "x_norm": 200 + j * 50, "y_norm": 200 + r_idx * 30, "reason": f"点击 {r_idx}-{j}"}
                    for j in range(4)
                ],
                "message": "执行中",
            }
        if r_idx == 4:
            # 13th click must be blocked by 12-step circuit breaker!
            return {
                "status": "continue",
                "thought": "尝试第 13 次点击（应触发 12 次防死循环熔断）",
                "steps": [{"action": "click", "x_norm": 500, "y_norm": 500, "reason": "第13次点击"}],
                "message": "尝试第13次",
            }
        return {"status": "done", "thought": "观察到熔断后停止", "steps": [], "message": "已停止"}

    ga_13 = GuiAgentManager(
        desktop_actions=dc_mgr,
        screen_vision=sv_mgr,
        vision_caller=_thirteen_click_vision,
        allow_external=False,
        enable_fast_path=False,
    )
    r_13 = ga_13.run_goal("测试12次点击上限保护")
    assert len(mock_exec.clicks) == 12, f"Expected exactly 12 clicks before breaker, got {len(mock_exec.clicks)}"
    ev_r4 = r_13["evidence"][3]["result"]
    assert ev_r4["ok"] is False and ev_r4["error_code"] == "click_step_limit_reached", ev_r4
    assert ev_r4["evidence"][0]["max_click_steps"] == 12, ev_r4

    # 3d. Starting a NEW run_goal resets count to 0/12 cleanly; normal reset_turn_click_budget() restores 5!
    mock_exec.clicks.clear()
    r_new = ga_13.run_goal("新目标重新计数测试")
    assert len(mock_exec.clicks) == 12, "New goal should have reset turn_click_count to 0 and allowed 12 clicks again!"

    dc_mgr.reset_turn_click_budget("new_user_turn")
    snap_norm = dc_mgr.snapshot()
    assert snap_norm["turn_click_count"] == 0 and snap_norm["max_click_steps"] == 5, snap_norm
    print("    PASSED: 5-click standalone guard, 12-click gui_agent recovery budget, and per-goal reset verified.")


def test_payload_and_redacted_failover_observability() -> None:
    print("[4/5] Verifying Gemini vision payload construction, round_ms, and sanitized primary_error_reason...")

    # 4a. Verify payload schema directly
    tiny_img = Image.new("RGB", (64, 64), (10, 20, 30))
    buf = io.BytesIO()
    tiny_img.save(buf, format="JPEG", quality=75)
    jpg = buf.getvalue()

    payload_with_think = build_vision_request_payload(
        prompt_text="test prompt",
        jpeg_bytes=jpg,
        thinking_level="low",
        use_thinking=True,
    )
    parts = payload_with_think["contents"][0]["parts"]
    assert parts[0]["text"] == "test prompt"
    assert parts[1]["inlineData"]["mimeType"] == "image/jpeg"
    assert base64.b64decode(parts[1]["inlineData"]["data"]) == jpg
    gen_cfg = payload_with_think["generationConfig"]
    assert gen_cfg["responseMimeType"] == "application/json"
    assert gen_cfg["maxOutputTokens"] == 2048
    assert gen_cfg["thinkingConfig"] == {"thinkingLevel": "low"}

    payload_no_think = build_vision_request_payload(
        prompt_text="test prompt",
        jpeg_bytes=jpg,
        thinking_level="low",
        use_thinking=False,
    )
    assert "thinkingConfig" not in payload_no_think["generationConfig"]

    # 4b. Verify _sanitize_vision_error redacts all secret patterns
    syn_g = "AIza" + "SyAbCdEfGhIjKlMnOpQrSt"
    syn_o = "sk-" + "TestSecret123456789"
    leaked = f"HTTP 503 key=MY_SECRET_KEY_40 {syn_g} {syn_o} Bearer abcdefgh12345678"
    cleaned = _sanitize_vision_error(leaked, api_key="MY_SECRET_KEY_40")
    for forbidden in ("MY_SECRET_KEY_40", syn_g[:8], syn_o[:8], "abcdefgh12345678"):
        assert forbidden not in cleaned, f"Secret leaked in sanitized error: {cleaned}"

    # 4c. Real stdlib HTTP transport against loopback mock returning 503 with fake secrets -> failover to fallback!
    srv = socketserver.TCPServer(("127.0.0.1", 0), _MockFailoverVisionHTTPHandler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        _MockFailoverVisionHTTPHandler.requests_seen.clear()
        screen_env = MockV40ScreenEnv(win_bbox=WINDOW_BBOX, scr_bbox=SCREEN_BBOX)
        mock_exec = MockV40DesktopExecutor(screen_env)
        sv_mgr = ScreenVisionManager(grabber=screen_env.grab, window_provider=screen_env.window_provider, self_pid=99999)
        dc_mgr = DesktopActionManager(executor=mock_exec, self_pid=99999, get_last_capture_meta=sv_mgr.get_last_capture_meta)

        events: List[Dict[str, Any]] = []
        fake_key = "FAKE_V40_RUNTIME_API_KEY_98765"
        ga = GuiAgentManager(
            desktop_actions=dc_mgr,
            screen_vision=sv_mgr,
            base_url=f"http://127.0.0.1:{port}/v1beta",
            api_key_resolver=lambda: (fake_key, "runtime"),
            on_event=events.append,
            allow_external=False,
            enable_fast_path=False,
        )
        res = ga.run_goal("验证主模型 503 脱敏记录与耗时统计")
        assert res["ok"] is True and res["status"] == "done", res
        assert res["failover_used"] is True and res["model_used"] == DEFAULT_GUI_FALLBACK_MODEL, res
        assert isinstance(res.get("round_ms"), (int, float)) and res["round_ms"] >= 0.0, res
        assert "http_503" in str(res.get("primary_error_reason") or ""), res

        snap = ga.snapshot()
        assert snap["version"] >= 40
        assert isinstance(snap["last_round_ms"], (int, float)) and snap["last_round_ms"] >= 0.0
        assert "http_503" in snap["last_primary_error_reason"]
        assert isinstance(snap["last_event"]["detail"]["round_ms"], (int, float))
        assert "http_503" in snap["last_event"]["detail"]["primary_error_reason"]

        # Verify ZERO secret leakage anywhere in result, snapshot, or audit events!
        blob = json.dumps({"res": res, "snap": snap, "events": events}, ensure_ascii=False)
        for forbidden in (fake_key, "FakeLeakToken", "fakeLeakSecret", "secretTokenValue99999999"):
            assert forbidden not in blob, f"Secret {forbidden!r} leaked in gui_agent telemetry!"

        # Verify loopback HTTP requests used exact inlineData + maxOutputTokens=2048
        assert len(_MockFailoverVisionHTTPHandler.requests_seen) == 2
        req0_body = _MockFailoverVisionHTTPHandler.requests_seen[0]["body"]
        assert req0_body["generationConfig"]["maxOutputTokens"] == 2048
        assert req0_body["contents"][0]["parts"][1]["inlineData"]["mimeType"] == "image/jpeg"
    finally:
        srv.shutdown()
        srv.server_close()

    print("    PASSED: payload schema, round_ms, and redacted primary_error_reason verified.")


def test_companion_server_v40_status() -> None:
    print("[5/5] Verifying isolated CompanionServer /api/status reports backend_version=40...")

    assert SCREEN_VISION_VERSION >= 40, SCREEN_VISION_VERSION
    assert SCREEN_OVERLAY_VERSION >= 40, SCREEN_OVERLAY_VERSION
    assert DESKTOP_CONTROL_VERSION >= 40, DESKTOP_CONTROL_VERSION
    assert GUI_AGENT_VERSION >= 40, GUI_AGENT_VERSION

    mock_breeze = socketserver.TCPServer(("127.0.0.1", 0), _MockBreezeHandler)
    breeze_port = mock_breeze.server_address[1]
    threading.Thread(target=mock_breeze.serve_forever, daemon=True).start()

    with tempfile.TemporaryDirectory(prefix="parasite-v40-srv-") as td:
        tmp = Path(td)
        presets_path = tmp / "presets.json"
        presets_path.write_text(
            json.dumps(
                {
                    "active_id": "p40",
                    "presets": [{"id": "p40", "name": "Mock V40", "voice_id": "mock_v40", "instruction": "Clear.", "cfg_scale": 1.0, "seed": 42}],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        srv_loop = asyncio.new_event_loop()
        srv_ready = threading.Event()
        srv_stop = threading.Event()
        holder: Dict[str, Any] = {}

        def _fake_orca_cli(args: List[str], timeout: int = 8) -> Tuple[int, str]:
            if args[:2] == ["bot", "list"]:
                return 0, json.dumps({"ok": True, "result": {"bots": [{"name": "parasite", "worktreeId": "wt-v40", "orcaSessionId": "40404040-1111-2222-3333-444444444444"}]}})
            return 0, json.dumps({"ok": True, "result": {}})

        def _run() -> None:
            asyncio.set_event_loop(srv_loop)

            async def _main() -> None:
                srv = CompanionServer(
                    project_dir=PROJECT_DIR,
                    host="127.0.0.1",
                    port=0,
                    enable_test_hooks=True,
                    skip_asr_warm=True,
                    skip_smart_turn_warm=True,
                    fake_mic=True,
                    breeze_base_url=f"http://127.0.0.1:{breeze_port}",
                    presets_path=presets_path,
                    policy_path=tmp / "policy.json",
                    chat_config_path=tmp / "chat.json",
                    orca_target_config_path=tmp / "orca-target.json",
                    orca_target_cli_runner=_fake_orca_cli,
                    auto_discover_orca_targets=True,
                    async_prefetch_orca_targets=False,
                    allow_filler_warm=False,
                    filler_cache_dir=tmp / "fillers",
                    filler_config_path=tmp / "filler-cfg.json",
                    vad_config_path=tmp / "vad.json",
                    hotwords_config_path=tmp / "hotwords.json",
                    dual_brain_config_path=tmp / "dual-brain.json",
                    voice_engine_config_path=tmp / "voice-engine.json",
                    desktop_control_config_path=tmp / "desktop-control.json",
                    screen_vision_config_path=tmp / "screen-vision.json",
                    focus_prefs_path=tmp / "focus-prefs.json",
                )
                runner = await srv.start()
                holder["port"] = srv.actual_port
                srv_ready.set()
                while not srv_stop.is_set():
                    await asyncio.sleep(0.03)
                srv.bridge.shutdown()
                await runner.cleanup()

            srv_loop.run_until_complete(_main())
            srv_loop.close()

        t = threading.Thread(target=_run, daemon=True)
        t.start()
        assert srv_ready.wait(timeout=10.0), "CompanionServer failed to start"
        try:
            st = _api_get(f"http://127.0.0.1:{holder['port']}", "/api/status")
            assert st["backend_version"] >= 40, st
            assert st["gui_agent"]["version"] >= 40, st["gui_agent"]
            assert st["gui_agent"]["max_click_steps"] == 12, st["gui_agent"]
            assert st["desktop_control"]["version"] >= 40, st["desktop_control"]
            assert st["desktop_control"]["max_click_steps"] == 5, st["desktop_control"]
            assert st["screen_vision"]["version"] >= 40, st["screen_vision"]
            assert st["screen_overlay"]["version"] >= 40, st["screen_overlay"]
        finally:
            srv_stop.set()
            t.join(timeout=8.0)
            mock_breeze.shutdown()
            mock_breeze.server_close()

    print("    PASSED: /api/status backend_version=40 & subsystem versions verified.")


def main() -> None:
    set_winmm_blocked(True)
    before_winmm = dict(get_winmm_call_counts())
    test_grid_ruler_and_physical_mapping_zero_error()
    test_single_coordinate_contract_never_fallbacks()
    test_gui_agent_click_budget_12_and_reset()
    test_payload_and_redacted_failover_observability()
    test_companion_server_v40_status()
    after_winmm = dict(get_winmm_call_counts())
    assert after_winmm == before_winmm, f"Unexpected WinMM calls in isolated test: {before_winmm} -> {after_winmm}"
    print(
        "E2E test passed: v40 backend_version=40, single-coordinate explicit_frame_bbox (0px drift on offset window & full screen), "
        "smart window scope, 12-click gui_agent recovery budget + 5-click standalone guard, "
        "Gemini vision payload + round_ms + redacted primary_error_reason, 0 WinMM!"
    )


if __name__ == "__main__":
    main()
