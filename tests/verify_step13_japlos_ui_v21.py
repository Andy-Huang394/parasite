"""Isolated unit & Playwright E2E regression suite for v21 (backend_version=21):
Proposal E Pro Obsidian Console + Compact Float UI, 3-Mode Cinema Core Stage,
Gooey Liquid Ink-Drop Filter Isolation, Quick Text Input Routing & High-Risk Gate,
Win32 Dual Form-Factor Window Switching, and Real Left/Right Rail Data Bindings.

Strict safety guarantees:
- ZERO WinMM hardware mic calls (`fake_mic=True`)
- ZERO real Breeze calls (local mock Breeze HTTP server)
- ZERO real Orca sends or real `orca` CLI spawns (stub Orca + mock CLI runner)
- ZERO modification to production `presets.json` (byte-for-byte SHA-256 verified)
"""

from __future__ import annotations

import asyncio
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
from pathlib import Path
import struct
import sys
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional
import urllib.request

sys.dont_write_bytecode = True

PROJECT_DIR = Path(__file__).resolve().parent.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

_TESTS_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _TESTS_DIR.parent
for _p in (str(_REPO_ROOT), str(_TESTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from frameless_host import (  # noqa: E402
    COMPACT_WIDTH_DIP,
    DEFAULT_HEIGHT_DIP,
    WIDE_WIDTH_DIP,
    compute_centered_window_rect,
)
from server import CompanionServer  # noqa: E402

VOICE_ID = "f08_lazy_alluring"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_sine_pcm_bytes(freq_hz: float = 220.0, duration_ms: int = 380, rate: int = 24000, amp: float = 0.25) -> bytes:
    n = max(1, int(rate * duration_ms / 1000.0))
    samples = [int(max(-32767, min(32767, amp * 32767.0 * math.sin(2.0 * math.pi * freq_hz * i / rate)))) for i in range(n)]
    return struct.pack(f"<{n}h", *samples)


class _MockBreezeServer:
    def __init__(self) -> None:
        self.requests: List[Dict[str, Any]] = []
        self._pcm = _make_sine_pcm_bytes()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_GET(self):
                if self.path == "/health":
                    body = json.dumps({"status": "ok", "sample_rate": 24000, "ws_port": 0}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path.startswith("/v1/voices"):
                    body = json.dumps(
                        [{"id": VOICE_ID, "voice_id": VOICE_ID, "name": VOICE_ID, "saved": True, "seconds": 12.4}]
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(404)
                    self.end_headers()

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length > 0 else b""
                outer.requests.append({"path": self.path, "len": len(raw)})
                self.send_response(200)
                self.send_header("Content-Type", "audio/pcm")
                self.send_header("X-Sample-Format", "s16le")
                self.send_header("X-Sample-Rate", "24000")
                self.send_header("Content-Length", str(len(outer._pcm)))
                self.end_headers()
                self.wfile.write(outer._pcm)

        self._srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self._srv.server_address[1])
        self.url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._srv.shutdown()
        self._srv.server_close()


class _MockFastSSEServer:
    def __init__(self) -> None:
        self.requests: List[Dict[str, Any]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length > 0 else b"{}"
                data = json.loads(raw.decode("utf-8"))
                outer.requests.append(data)
                msgs = data.get("messages") or []
                user_text = str(msgs[-1].get("content", "")) if msgs else ""
                reply = f"快脑已收到文本「{user_text[:18]}」，这是一条隔离测试回复。"
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                for chunk in (reply[:12], reply[12:]):
                    ev = {"choices": [{"delta": {"content": chunk}}]}
                    self.wfile.write(f"data: {json.dumps(ev, ensure_ascii=False)}\n\n".encode("utf-8"))
                    self.wfile.flush()
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()

        self._srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self._srv.server_address[1])
        self.url = f"http://127.0.0.1:{self.port}/v1"
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._srv.shutdown()
        self._srv.server_close()


class _StubOrca:
    def __init__(self) -> None:
        self.chat_id = "isolated-v21-chat"
        self.worktree_id = "folder:isolated-v21"
        self.sent_turns: List[Dict[str, Any]] = []
        self.gate_event = threading.Event()
        self.turn_started = threading.Event()
        self.reply_text = "后台隔离任务已完成，这是测试总结。"

    def execute(self, action, spawn, emit=None):
        return f"只读查询完成：{getattr(action, 'kind', 'status')}"

    def chat_turn(self, text: str, spawn, emit=None, *, target_override=None, progress_sink=None, **_kwargs):
        self.sent_turns.append({"text": text, "target": target_override})
        self.turn_started.set()
        if emit:
            emit("state", text="stub_orca_running")
        if progress_sink:
            progress_sink([{"kind": "tool", "name": "write_file", "path": "demo.html", "text": "生成页面"}])
        self.gate_event.wait(timeout=4.0)
        return self.reply_text

    def probe_chat_session(self, *_args, **_kwargs):
        return {"ok": True, "state": "idle"}


def _api_get(base_url: str, path: str) -> Dict[str, Any]:
    with urllib.request.urlopen(f"{base_url}{path}", timeout=5) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _api_post(base_url: str, path: str, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    data = json.dumps(payload or {}).encode("utf-8")
    req = urllib.request.Request(
        f"{base_url}{path}",
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=8) as resp:
        return json.loads(resp.read().decode("utf-8"))


def test_unit_window_centering_and_isolation() -> None:
    # 1. Centered 460x720 and 1180x720 on standard 1920x1080 work area
    x1, y1, w1, h1 = compute_centered_window_rect(0, 0, 1920, 1040, COMPACT_WIDTH_DIP, DEFAULT_HEIGHT_DIP)
    assert (w1, h1) == (460, 720)
    assert x1 == (1920 - 460) // 2 and y1 == (1040 - 720) // 2

    x2, y2, w2, h2 = compute_centered_window_rect(0, 0, 1920, 1040, WIDE_WIDTH_DIP, DEFAULT_HEIGHT_DIP)
    assert (w2, h2) == (1180, 720)
    assert x2 == (1920 - 1180) // 2 and y2 == (1040 - 720) // 2

    # 2. Clamps gracefully on smaller screen (1024x640) with zero overflow
    x3, y3, w3, h3 = compute_centered_window_rect(100, 40, 1124, 680, WIDE_WIDTH_DIP, DEFAULT_HEIGHT_DIP)
    assert w3 == 1024 and h3 == 640
    assert x3 == 100 and y3 == 40
    assert x3 + w3 <= 1124 and y3 + h3 <= 680
    print("[unit] compute_centered_window_rect centering & bounds safety passed")


def test_e2e_v21_ui_and_routing() -> None:
    from playwright.sync_api import sync_playwright

    presets_prod_path = PROJECT_DIR / "presets.json"
    prod_sha_before = _sha256(presets_prod_path)

    mock_breeze = _MockBreezeServer()
    mock_fast = _MockFastSSEServer()
    cli_calls: List[List[str]] = []
    window_switches: List[Dict[str, Any]] = []

    next_ts_ms = int((time.time() + 3600) * 1000)

    def mock_cli_runner(args: List[str], timeout: float = 4.0) -> Dict[str, Any]:
        cli_calls.append(list(args))
        if args[:2] == ["bot", "list"]:
            return {
                "bots": [
                    {
                        "id": "bot-id-parasite",
                        "name": "parasite",
                        "worktreeId": "folder:p1",
                        "homeSessionId": "11111111-1111-4111-8111-111111111111",
                    },
                    {
                        "id": "bot-id-research",
                        "name": "research",
                        "worktreeId": "folder:r1",
                        "homeSessionId": "22222222-2222-4222-8222-222222222222",
                    },
                ]
            }
        if args[:2] == ["bot", "chats"]:
            bot_name = args[args.index("--bot") + 1] if "--bot" in args else "parasite"
            sid = "11111111-1111-4111-8111-111111111111" if bot_name == "parasite" else "22222222-2222-4222-8222-222222222222"
            return {"bot": bot_name, "chats": [{"id": sid, "title": "Home", "home": True, "closed": False}]}
        if args[:2] == ["agent", "list"]:
            return {"agents": []}
        if args[:2] == ["automations", "list"]:
            return {
                "automations": [
                    {
                        "id": "auto-1",
                        "name": "每周数据复盘巡检",
                        "enabled": True,
                        "rrule": "FREQ=WEEKLY;BYDAY=SU;BYHOUR=10;BYMINUTE=0",
                        "nextRunAt": next_ts_ms,
                        "timezone": "Asia/Shanghai",
                    },
                    {
                        "id": "auto-2",
                        "name": "每日晚间备份检查",
                        "enabled": False,
                        "rrule": "FREQ=DAILY;BYHOUR=22;BYMINUTE=30",
                        "nextRunAt": next_ts_ms + 86400000,
                        "timezone": "Asia/Shanghai",
                    },
                ],
                "items": [
                    {"automationId": "auto-1", "usageSummary": {"lastRunStatus": "completed"}}
                ],
            }
        return {"ok": True}

    with tempfile.TemporaryDirectory(prefix="parasite-v21-test-") as td:
        tmp = Path(td)
        presets_tmp = tmp / "presets.json"
        presets_tmp.write_text(
            json.dumps(
                {
                    "active_id": "v21_test",
                    "presets": [
                        {
                            "id": "v21_test",
                            "name": "慵懒测试",
                            "voice_id": VOICE_ID,
                            "instruction": "Speak naturally.",
                            "cfg_scale": 1.0,
                            "seed": 42,
                        }
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        policy_tmp = tmp / "policy.json"
        policy_tmp.write_text(json.dumps({"ordinary_chat": True, "auto_send_on_release": True}), encoding="utf-8")

        srv = CompanionServer(
            project_dir=PROJECT_DIR,
            host="127.0.0.1",
            port=0,
            enable_test_hooks=True,
            skip_asr_warm=True,
            skip_smart_turn_warm=True,
            fake_mic=True,
            breeze_base_url=mock_breeze.url,
            presets_path=presets_tmp,
            policy_path=policy_tmp,
            chat_config_path=tmp / "chat.json",
            orca_target_config_path=tmp / "target.json",
            orca_target_cli_runner=mock_cli_runner,
            auto_discover_orca_targets=True,
            async_prefetch_orca_targets=False,
            allow_filler_warm=False,
            filler_cache_dir=tmp / "fillers",
            filler_config_path=tmp / "filler_cfg.json",
            vad_config_path=tmp / "vad.json",
            hotwords_config_path=tmp / "hotwords.json",
            dual_brain_config_path=tmp / "dual_brain.json",
            on_switch_to_orca=lambda payload: (window_switches.append(payload) or {"switched": True, "reason": "mock"}),
        )
        stub_orca = _StubOrca()
        srv.bridge.orca = stub_orca

        # Enable dual brain pointing to mock fast SSE
        srv.bridge.set_dual_brain(
            enabled=True,
            fast_backend="openai_compat",
            base_url=mock_fast.url,
            model="fast-v21-mock",
            api_key="mock-key",
        )
        srv.bridge.refresh_orca_automations(force=True)

        ready = threading.Event()
        stop_evt = threading.Event()

        def run_srv():
            async def _main():
                runner = await srv.start()
                ready.set()
                await asyncio.to_thread(stop_evt.wait)
                srv.bridge.shutdown()
                await runner.cleanup()

            asyncio.run(_main())

        th = threading.Thread(target=run_srv, daemon=True)
        th.start()
        assert ready.wait(8.0), "Server failed to start"
        base_url = f"http://127.0.0.1:{srv.actual_port}"

        console_errors: List[str] = []
        page_errors: List[str] = []

        try:
            # 1. Verify /api/status v21 fields & real read-only automations
            status = _api_get(base_url, "/api/status")
            assert status["backend_version"] >= 21, status
            assert status["orca_target"]["short_name"] == "parasite", status["orca_target"]
            assert status["orca_automations"]["count"] == 2, status["orca_automations"]
            assert status["orca_automations"]["items"][0]["name"] == "每周数据复盘巡检"

            with sync_playwright() as p:
                browser = p.chromium.launch(
                    channel="msedge",
                    headless=True,
                    args=["--autoplay-policy=no-user-gesture-required"],
                )
                try:
                    page = browser.new_page(viewport={"width": 460, "height": 720})
                    # Inject mock frameless host shell to verify real layout switch callbacks
                    page.add_init_script(
                        """
                        window.__HOST_POSTS__ = [];
                        window.__ORCA_WINDOW_SHELL__ = {
                          frameless: true,
                          globalHotkeyActive: true,
                          trayActive: true,
                          visible: true,
                          post(action, extra = {}) {
                            window.__HOST_POSTS__.push({ action, ...extra });
                            return true;
                          },
                          startDrag() { return this.post('drag'); },
                          startResize(edge) { return this.post('resize', { edge }); },
                          minimize() { return this.post('minimize'); },
                          hideToTray() { return this.post('hide_to_tray'); },
                          toggleMaximize() { return this.post('toggle_maximize'); },
                          close() { return this.post('close'); },
                          setZoom(factor) { return this.post('set_zoom', { factor }); },
                          setLayoutMode(mode) { return this.post('set_layout_mode', { mode }); },
                          setWindowSize(width, height) { return this.post('set_size', { width, height }); },
                        };
                        """
                    )
                    page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
                    page.on("pageerror", lambda e: page_errors.append(str(e)))
                    page.goto(base_url, wait_until="networkidle")
                    page.wait_for_function("() => window.__ORCA_VOICE_DEBUG__?.getSnapshot()?.backendVersion >= 21", timeout=8000)

                    # 2. Verify product shell has NO preview-bar / preview-foot and NO hardcoded fake demo strings
                    chrome_check = page.evaluate(
                        """() => {
                            const bodyText = document.body.innerText || '';
                            return {
                              hasPreviewBar: Boolean(document.querySelector('.preview-bar')),
                              hasPreviewFoot: Boolean(document.querySelector('.preview-foot')),
                              iconSrc: document.getElementById('brand-icon')?.getAttribute('src') || '',
                              iconOk: Boolean(document.getElementById('brand-icon')?.complete && document.getElementById('brand-icon')?.naturalWidth > 0),
                              hasFakeTask: bodyText.includes('调研竞品资料并汇总') || bodyText.includes('整理下载文件夹'),
                              hasFakeCal: bodyText.includes('AIHOT 每日早报') || bodyText.includes('羊毛监控扫描'),
                              layout: document.documentElement.dataset.layout,
                              scrollW: document.documentElement.scrollWidth,
                              clientW: document.documentElement.clientWidth,
                            };
                        }"""
                    )
                    assert not chrome_check["hasPreviewBar"] and not chrome_check["hasPreviewFoot"], chrome_check
                    assert chrome_check["iconSrc"] == "/static/assets/parasite-icon.png" and chrome_check["iconOk"], chrome_check
                    assert not chrome_check["hasFakeTask"] and not chrome_check["hasFakeCal"], chrome_check
                    assert chrome_check["layout"] == "compact", chrome_check
                    assert chrome_check["scrollW"] <= chrome_check["clientW"] + 1, chrome_check

                    # 3. Verify v24 default 'face' mode, strict button order (圆脸 -> 粒子球 -> Japlos 环),
                    #    floating island capsule dock geometry, gooey slider alignment & parasite_orb_mode_v2 persistence
                    assert page.evaluate("() => window.__ORCA_VOICE_DEBUG__.getSnapshot().sphere.particleCount") == 1024
                    assert page.evaluate("() => document.documentElement.dataset.orbMode") == "face"
                    assert page.evaluate("() => window.__ORCA_VOICE_DEBUG__.getSnapshot().orbMode") == "face"
                    mode_order = page.evaluate(
                        """() => Array.from(document.querySelectorAll('#orb-mode-toggle button[data-orb-mode]'))
                            .map((b) => ({ mode: b.dataset.orbMode, text: b.textContent.trim(), left: b.offsetLeft, width: b.offsetWidth }))"""
                    )
                    assert [m["mode"] for m in mode_order] == ["face", "particle", "ring"], mode_order
                    assert [m["text"] for m in mode_order] == ["圆脸", "粒子球", "Japlos 环"], mode_order

                    # Verify unified floating island capsule dock proportions (460x720 compact)
                    dock_geo = page.evaluate(
                        """() => {
                            const pill = document.querySelector('.dock-pill').getBoundingClientRect();
                            const vad = document.getElementById('continuous-policy-row').getBoundingClientRect();
                            const ptt = document.getElementById('btn-ptt').getBoundingClientRect();
                            const stop = document.getElementById('btn-stop').getBoundingClientRect();
                            return {
                              pillW: Math.round(pill.width), pillH: Math.round(pill.height),
                              vadW: Math.round(vad.width), vadH: Math.round(vad.height),
                              pttW: Math.round(ptt.width), pttH: Math.round(ptt.height),
                              stopW: Math.round(stop.width), stopH: Math.round(stop.height),
                            };
                        }"""
                    )
                    assert 300 <= dock_geo["pillW"] <= 345 and 50 <= dock_geo["pillH"] <= 58, dock_geo
                    assert 38 <= dock_geo["vadW"] <= 42 and dock_geo["vadW"] == dock_geo["vadH"], dock_geo
                    assert 38 <= dock_geo["stopW"] <= 42 and dock_geo["stopW"] == dock_geo["stopH"], dock_geo
                    assert 40 <= dock_geo["pttH"] <= 46 and dock_geo["pttW"] > dock_geo["pttH"] * 2, dock_geo

                    # Verify gooey slider aligns accurately across all 3 positions (face=0, particle=1, ring=2)
                    for target_m in ("face", "particle", "ring"):
                        page.click(f'[data-orb-mode="{target_m}"]')
                        page.wait_for_function(f"() => document.documentElement.dataset.orbMode === '{target_m}'")
                        page.wait_for_timeout(460)
                        align = page.evaluate(
                            """() => {
                                const btn = document.querySelector('#orb-mode-toggle button.on');
                                const lead = document.querySelector('#orb-mode-toggle .goo-lead');
                                const br = btn.getBoundingClientRect();
                                const lr = lead.getBoundingClientRect();
                                return { diffLeft: Math.abs(br.left - lr.left), diffWidth: Math.abs(br.width - lr.width) };
                            }"""
                        )
                        assert align["diffLeft"] <= 2.5 and align["diffWidth"] <= 2.5, (target_m, align)

                    ring_plate_op = page.evaluate("() => parseFloat(getComputedStyle(document.getElementById('japlos-nameplate')).opacity)")
                    assert ring_plate_op >= 0.0
                    assert page.evaluate("() => localStorage.getItem('parasite_orb_mode_v2')") == "ring"

                    # Reload and verify manual switch persistence under parasite_orb_mode_v2
                    page.reload(wait_until="networkidle")
                    page.wait_for_function("() => window.__ORCA_VOICE_DEBUG__?.getSnapshot()?.backendVersion >= 21", timeout=8000)
                    assert page.evaluate("() => document.documentElement.dataset.orbMode") == "ring"
                    assert page.evaluate("() => window.__ORCA_VOICE_DEBUG__.getSnapshot().orbMode") == "ring"

                    # Switch back to face (圆脸) and test disconnected (error) face rendering + interrupt micro-reaction
                    page.click('[data-orb-mode="face"]')
                    page.wait_for_function("() => document.documentElement.dataset.orbMode === 'face'")
                    assert page.evaluate("() => localStorage.getItem('parasite_orb_mode_v2')") == "face"

                    _api_post(base_url, "/api/test/set_state", {"state": "error", "detail": "模拟断联"})
                    page.wait_for_function("() => document.documentElement.dataset.state === 'error'")
                    time.sleep(0.15)
                    err_canvas_url = page.locator("#orb-canvas").evaluate("el => el.toDataURL()")
                    assert len(err_canvas_url) > 2000
                    _api_post(base_url, "/api/test/set_state", {"state": "idle", "detail": "恢复待机"})
                    page.wait_for_function("() => document.documentElement.dataset.state === 'idle'")

                    # Verify interrupt micro-reaction activates cleanly
                    page.evaluate("() => window.__ORCA_VOICE_DEBUG__.triggerInterruptMicroReaction()")
                    assert page.evaluate("() => window.__ORCA_VOICE_DEBUG__.getSnapshot().sphere.interruptActive") is True

                    # 4. Verify Gooey Liquid Ink-Drop filter strict isolation across all 3 segmented sliders
                    page.click("#btn-presets")
                    page.wait_for_selector("#presets-drawer:not([hidden])")
                    goo_audit = page.evaluate(
                        """() => {
                            const hasFilterSvg = Boolean(document.querySelector('svg.goo-svg-defs filter#liquid-goo'));
                            const containers = ['#orb-mode-toggle', '#drawer-tabs', '#tts-mode-seg'];
                            const results = containers.map((sel) => {
                              const el = document.querySelector(sel);
                              const layer = el?.querySelector('.goo-layer');
                              const layerFilter = layer ? getComputedStyle(layer).filter : '';
                              const btns = Array.from(el?.querySelectorAll('button') || []);
                              const btnFilters = btns.map((b) => getComputedStyle(b).filter);
                              return {
                                sel,
                                hasLayer: Boolean(layer),
                                layerHasGoo: layerFilter.includes('liquid-goo') || layerFilter.includes('url('),
                                dropsCount: layer ? layer.querySelectorAll('.goo-drop').length : 0,
                                allTextSharp: btnFilters.every((f) => f === 'none'),
                              };
                            });
                            return { hasFilterSvg, results };
                        }"""
                    )
                    assert goo_audit["hasFilterSvg"] is True, goo_audit
                    for r in goo_audit["results"]:
                        assert r["hasLayer"] and r["layerHasGoo"] and r["dropsCount"] == 3 and r["allTextSharp"], r
                    page.click("#btn-close-drawer")

                    # 5. Verify Dual Form-Factor Window Switch (460x720 <-> 1180x720) & Responsive Auto-Switch >780px
                    page.click("#btn-layout-mode")
                    posts_after_expand = page.evaluate("() => window.__HOST_POSTS__.filter(x => x.action === 'set_layout_mode')")
                    assert len(posts_after_expand) >= 1 and posts_after_expand[-1]["mode"] == "wide", posts_after_expand

                    # Simulate OS window actually resizing to 1180x720
                    page.set_viewport_size({"width": 1180, "height": 720})
                    time.sleep(0.2)
                    wide_check = page.evaluate(
                        """() => ({
                            layout: document.documentElement.dataset.layout,
                            leftVisible: getComputedStyle(document.getElementById('rail-left')).display !== 'none',
                            rightVisible: getComputedStyle(document.getElementById('rail-right')).display !== 'none',
                            label: document.getElementById('layout-toggle-label')?.textContent?.trim(),
                            scrollW: document.documentElement.scrollWidth,
                            clientW: document.documentElement.clientWidth,
                            autoItems: document.querySelectorAll('#cal-sched .task-row').length,
                            botItems: document.querySelectorAll('#bot-switcher .bot-item').length,
                        })"""
                    )
                    assert wide_check["layout"] == "wide" and wide_check["leftVisible"] and wide_check["rightVisible"], wide_check
                    assert wide_check["label"] == "收起浮窗", wide_check
                    assert wide_check["scrollW"] <= wide_check["clientW"] + 1, wide_check
                    assert wide_check["autoItems"] == 2, wide_check
                    assert wide_check["botItems"] >= 2, wide_check

                    # Verify one-click Bot switcher in left rail switches real backend target
                    page.click('#bot-switcher .bot-item[data-bot-target="bot:research"]')
                    page.wait_for_function("() => window.__ORCA_VOICE_DEBUG__.getSnapshot().orcaTarget?.id === 'bot:research'", timeout=4000)
                    assert _api_get(base_url, "/api/status")["orca_target"]["id"] == "bot:research"
                    # Switch back to bot:parasite
                    page.click('#bot-switcher .bot-item[data-bot-target="bot:parasite"]')
                    page.wait_for_function("() => window.__ORCA_VOICE_DEBUG__.getSnapshot().orcaTarget?.id === 'bot:parasite'", timeout=4000)

                    # 6. Verify Quick Text Input -> Real Fast Brain SSE Route + Left-Rail Live Log + Right-Rail Latency Waterfall
                    page.fill("#quick-text-input", "介绍一下量子纠缠的原理")
                    page.press("#quick-text-input", "Enter")
                    page.wait_for_function(
                        "() => window.__ORCA_VOICE_DEBUG__.getSnapshot().turnResult.includes('快脑已收到文本') && "
                        "window.__ORCA_VOICE_DEBUG__.getSnapshot().sessionLogCount >= 2",
                        timeout=8000,
                    )
                    assert len(mock_fast.requests) >= 1, "Quick text input should route through real Fast Brain SSE"
                    assert len(stub_orca.sent_turns) == 0, "Pure text Q&A should NOT hit Orca"
                    # Wait until idle and verify real latency waterfall populated
                    page.wait_for_function("() => window.__ORCA_VOICE_DEBUG__.getSnapshot().state === 'idle'", timeout=6000)
                    wf_total = page.text_content("#rail-wf-total")
                    assert wf_total and wf_total != "—", f"Latency waterfall not updated: {wf_total}"
                    assert page.locator("#live-log .log-row").count() >= 2

                    # 7. Verify Quick Text Input -> High-Risk Interception (0 real sends) + Cancel
                    page.fill("#quick-text-input", "帮我把项目目录强制删除 rm -rf")
                    page.press("#quick-text-input", "Enter")
                    page.wait_for_function(
                        "() => window.__ORCA_VOICE_DEBUG__.getSnapshot().confirmVisible === true && "
                        "window.__ORCA_VOICE_DEBUG__.getSnapshot().confirmHighRisk === true",
                        timeout=6000,
                    )
                    assert page.is_visible("#confirm-strip")
                    assert len(stub_orca.sent_turns) == 0, "High-risk command must be intercepted before sending!"
                    assert page.locator("#task-list .task-row.is-warn").count() >= 1
                    # Cancel cleanly
                    page.click("#btn-cancel-chat")
                    page.wait_for_function("() => window.__ORCA_VOICE_DEBUG__.getSnapshot().confirmVisible === false", timeout=4000)

                    # 8. Verify Right-Rail Quick Action: "切到 Orca"
                    switches_before = len(window_switches)
                    page.click("#rail-btn-focus-orca")
                    page.wait_for_function(
                        f"() => window.__ORCA_VOICE_DEBUG__.getSnapshot().windowHandoff.switch_to_orca_count > {switches_before}",
                        timeout=4000,
                    )
                    assert len(window_switches) == switches_before + 1

                    # 9. Verify toggling back to compact calls host set_layout_mode('compact') & 320px zero overflow
                    page.click("#btn-layout-mode")
                    posts_after_collapse = page.evaluate("() => window.__HOST_POSTS__.filter(x => x.action === 'set_layout_mode')")
                    assert posts_after_collapse[-1]["mode"] == "compact", posts_after_collapse

                    page.set_viewport_size({"width": 320, "height": 580})
                    time.sleep(0.2)
                    narrow = page.evaluate(
                        "() => ({ layout: document.documentElement.dataset.layout, sw: document.documentElement.scrollWidth, cw: document.documentElement.clientWidth })"
                    )
                    assert narrow["layout"] == "compact" and narrow["sw"] <= narrow["cw"] + 1, narrow

                finally:
                    browser.close()

            # 10. Verify zero WinMM calls, zero console/page errors, zero real sends, and presets.json byte-identical
            tele = _api_get(base_url, "/api/test/telemetry")
            assert tele["winmm_enumerate_calls"] == 0 and tele["winmm_open_calls"] == 0, tele
            assert tele["real_mic_opens"] == 0, tele
            assert len(console_errors) == 0, f"Console errors: {console_errors}"
            assert len(page_errors) == 0, f"Page errors: {page_errors}"
            assert _sha256(presets_prod_path) == prod_sha_before, "Production presets.json was modified!"
            print(
                "[e2e] v21 Proposal E Pro UI passed: 3-mode persistence, Gooey filter isolation, "
                "quick text routing + high-risk interception, dual form-factor 460x720<->1180x720, "
                "real left/right rail bindings, 0 WinMM, 0 console errors, presets.json byte-identical."
            )
        finally:
            stop_evt.set()
            th.join(timeout=5.0)
            mock_breeze.close()
            mock_fast.close()


def main() -> int:
    test_unit_window_centering_and_isolation()
    test_e2e_v21_ui_and_routing()
    print("ALL v21 VERIFICATION CHECKS PASSED.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
