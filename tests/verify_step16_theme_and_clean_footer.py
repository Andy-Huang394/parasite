"""Isolated Playwright E2E regression suite for v29 (backend_version=29):

1. Tri-state Theme Switching (Day / Night / System):
   - Topbar quick cycle icon button (#btn-theme-toggle) cycles dark -> light -> system -> dark.
   - Settings Drawer Tab 3 3-state Liquid Ink-Drop Slider (#theme-mode-seg) with strict .goo-layer
     isolation (3 .goo-drop elements, button text filter === 'none') syncs bidirectionally.
   - Persistence via localStorage ('parasite_theme_v1') survives page reload.
   - Real-time prefers-color-scheme reactivity in 'system' mode (light <-> dark).

2. High-Contrast Visual Adaptation across 3 Core Modes + 62px Mini Orb:
   - Round Face: Dark = white face + black vertical eyes; Light = pure-black face + pure-white
     vertical eyes; Light disconnected = white dizzy spirals + dark orbiting crown stars.
   - Particle Cloud: Dark = luminous light cloud; Light = deep ink-gray 3D cloud.
   - Japlos Ring: Dark = warm champagne gold; Light = deep warm copper / charcoal-gold.
   - 62px Mini Orb: Syncs with light theme (pure-black circle + white eyes, cornerAlpha === 0,
     zero rectangular backing) + light frosted translucent bubble with dark readable text.

3. Clean Footer (Redundant whisper-bar visually removed, legacy hooks preserved):
   - footer.controls contains ONLY .dock-pill and .quick-text-form (no .whisper-bar child).
   - #ptt-hint / #whisper-mode / #whisper-backend / #btn-whisper-settings remain inside
     zero-visual-footprint #compat-hooks (opacity 0, height <= 2px) and #whisper-backend
     remains clickable to open Drawer Tab 2 for legacy regression compatibility.

4. Strict Isolation:
   - 0 WinMM hardware calls, 0 real external sends, 0 console/page errors, temp config paths only.
"""

from __future__ import annotations

import asyncio
import http.server
import json
import math
from pathlib import Path
import socketserver
import struct
import sys
import tempfile
import threading
from typing import Any, Dict, List
import urllib.request

sys.dont_write_bytecode = True

PROJECT_DIR = Path(__file__).resolve().parent.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from playwright.sync_api import sync_playwright  # noqa: E402
from server import CompanionServer  # noqa: E402


def _make_pcm16(freq_hz: float = 230.0, duration_ms: int = 320, rate: int = 24000, amp: float = 0.32) -> bytes:
    n = max(1, int(rate * duration_ms / 1000))
    vals = [
        int(max(-32767, min(32767, amp * 32767.0 * math.sin(2.0 * math.pi * freq_hz * i / rate))))
        for i in range(n)
    ]
    return struct.pack(f"<{n}h", *vals)


class _StubBreezeHandler(http.server.BaseHTTPRequestHandler):
    pcm = _make_pcm16()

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
            body = json.dumps({
                "voices": [
                    {"voice_id": "v29-test-voice", "name": "测试锁定音色", "duration_sec": 6.5}
                ]
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        if length:
            self.rfile.read(length)
        if self.path == "/v1/audio/speech":
            self.send_response(200)
            self.send_header("Content-Type", "audio/pcm")
            self.send_header("X-Sample-Rate", "24000")
            self.send_header("Content-Length", str(len(self.pcm)))
            self.end_headers()
            self.wfile.write(self.pcm)
        else:
            self.send_response(404)
            self.end_headers()


def _api_get(base_url: str, path: str) -> Dict[str, Any]:
    with urllib.request.urlopen(base_url + path, timeout=6) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _api_post(base_url: str, path: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    req = urllib.request.Request(
        base_url + path,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=6) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _sample_canvas_stats(page) -> Dict[str, Any]:
    return page.evaluate(
        """() => {
            const c = document.getElementById('orb-canvas');
            const ctx = c.getContext('2d');
            const w = c.width, h = c.height;
            const d = ctx.getImageData(0, 0, w, h).data;
            const cornerAlpha = d[3] + d[(w - 1) * 4 + 3] + d[((h - 1) * w) * 4 + 3] + d[(h * w - 1) * 4 + 3];
            const cx = Math.round(w / 2), cy = Math.round(h / 2);
            const rBox = Math.round(Math.min(w, h) * 0.34);
            let brightCount = 0, darkCount = 0, opaqueCount = 0;
            let sumLuma = 0, sumR = 0, sumB = 0;
            for (let y = Math.max(0, cy - rBox); y <= Math.min(h - 1, cy + rBox); y++) {
                for (let x = Math.max(0, cx - rBox); x <= Math.min(w - 1, cx + rBox); x++) {
                    const i = (y * w + x) * 4;
                    const a = d[i + 3];
                    if (a < 140) continue;
                    const r = d[i], g = d[i + 1], b = d[i + 2];
                    const luma = 0.299 * r + 0.587 * g + 0.114 * b;
                    opaqueCount++;
                    sumLuma += luma;
                    sumR += r;
                    sumB += b;
                    if (r > 210 && g > 205 && b > 200) brightCount++;
                    if (r < 48 && g < 52 && b < 60) darkCount++;
                }
            }
            // Crown zone above sphere (for disconnected orbiting stars audit)
            let crownDarkCount = 0;
            const yTop = Math.max(0, cy - Math.round(h * 0.42));
            const yBot = Math.max(0, cy - Math.round(h * 0.27));
            const xLeft = Math.max(0, cx - Math.round(w * 0.25));
            const xRight = Math.min(w - 1, cx + Math.round(w * 0.25));
            for (let y = yTop; y <= yBot; y++) {
                for (let x = xLeft; x <= xRight; x++) {
                    const i = (y * w + x) * 4;
                    if (d[i + 3] > 100 && d[i] < 90 && d[i + 1] < 90 && d[i + 2] < 100) {
                        crownDarkCount++;
                    }
                }
            }
            return {
                w, h, cornerAlpha, brightCount, darkCount, opaqueCount, crownDarkCount,
                avgLuma: opaqueCount ? Number((sumLuma / opaqueCount).toFixed(1)) : 0,
                avgR: opaqueCount ? Number((sumR / opaqueCount).toFixed(1)) : 0,
                avgB: opaqueCount ? Number((sumB / opaqueCount).toFixed(1)) : 0,
            };
        }"""
    )


def test_e2e_v29_theme_and_clean_footer() -> None:
    breeze_srv = socketserver.TCPServer(("127.0.0.1", 0), _StubBreezeHandler)
    breeze_port = breeze_srv.server_address[1]
    breeze_thread = threading.Thread(target=breeze_srv.serve_forever, daemon=True)
    breeze_thread.start()

    with tempfile.TemporaryDirectory(prefix="parasite_v29_theme_test_") as tmp:
        td = Path(tmp)
        presets_path = td / "presets.json"
        presets_path.write_text(
            json.dumps(
                {
                    "active_id": "v29-default",
                    "presets": [
                        {
                            "id": "v29-default",
                            "name": "测试锁定音色",
                            "voice_id": "v29-test-voice",
                            "instruction": "Speak clearly.",
                            "cfg_scale": 1.0,
                            "seed": 42,
                            "temperature": 0.0,
                            "top_k": 0,
                            "top_p": 0.0,
                            "repetition_penalty": 0.0,
                            "split_chars": 600,
                            "max_new_tokens": 0,
                            "sample_text": "你好。",
                        }
                    ],
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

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
            policy_path=td / "policy.json",
            chat_config_path=td / "chat.json",
            orca_target_config_path=td / "orca_target.json",
            auto_discover_orca_targets=False,
            async_prefetch_orca_targets=False,
            allow_filler_warm=False,
            filler_cache_dir=td / "filler",
            filler_config_path=td / "filler.json",
            vad_config_path=td / "vad.json",
            hotwords_config_path=td / "hotwords.json",
            dual_brain_config_path=td / "dual_brain.json",
            focus_prefs_path=td / "focus.json",
        )

        loop = asyncio.new_event_loop()
        ready_evt = threading.Event()
        runner_box: Dict[str, Any] = {}

        def _run_srv() -> None:
            asyncio.set_event_loop(loop)

            async def _boot() -> None:
                runner_box["runner"] = await srv.start()
                ready_evt.set()

            loop.run_until_complete(_boot())
            loop.run_forever()

        srv_thread = threading.Thread(target=_run_srv, daemon=True)
        srv_thread.start()
        assert ready_evt.wait(timeout=8.0), "Isolated CompanionServer failed to start"
        base_url = f"http://127.0.0.1:{srv.actual_port}"

        console_errors: List[str] = []
        page_errors: List[str] = []

        try:
            # 1. Verify /api/status reports backend_version >= 29
            st0 = _api_get(base_url, "/api/status")
            assert st0["backend_version"] >= 29, st0
            assert st0["three_tier_architecture"]["version"] >= 29, st0["three_tier_architecture"]

            with sync_playwright() as p:
                browser = p.chromium.launch(
                    channel="msedge",
                    headless=True,
                    args=["--autoplay-policy=no-user-gesture-required"],
                )
                try:
                    page = browser.new_page(viewport={"width": 1180, "height": 720})
                    page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
                    page.on("pageerror", lambda e: page_errors.append(str(e)))
                    page.emulate_media(color_scheme="dark")
                    page.goto(base_url, wait_until="networkidle")
                    page.wait_for_function(
                        "() => (window.__ORCA_VOICE_DEBUG__?.getSnapshot()?.backendVersion || 0) >= 29",
                        timeout=8000,
                    )

                    # 2. Verify Clean Footer: whisper-bar visually removed from footer, legacy hooks preserved in #compat-hooks
                    footer_audit = page.evaluate(
                        """() => {
                            const footer = document.querySelector('footer.controls');
                            const footerChildren = Array.from(footer.children).map((el) => el.className);
                            const pttHint = document.getElementById('ptt-hint');
                            const compat = document.getElementById('compat-hooks');
                            const wb = document.getElementById('whisper-backend');
                            const wm = document.getElementById('whisper-mode');
                            const ws = document.getElementById('btn-whisper-settings');
                            const compatStyle = getComputedStyle(compat);
                            return {
                                footerChildren,
                                whisperInFooter: Boolean(footer.querySelector('.whisper-bar, #ptt-hint')),
                                whisperInCompat: Boolean(compat && pttHint && compat.contains(pttHint)),
                                compatOpacity: compatStyle.opacity,
                                compatHeight: compat.getBoundingClientRect().height,
                                hasAllHooks: Boolean(pttHint && wb && wm && ws),
                                wbText: wb ? wb.textContent.trim() : '',
                            };
                        }"""
                    )
                    assert footer_audit["footerChildren"] == ["dock-pill", "quick-text-form"], footer_audit
                    assert footer_audit["whisperInFooter"] is False, footer_audit
                    assert footer_audit["whisperInCompat"] is True, footer_audit
                    assert footer_audit["compatOpacity"] == "0" and footer_audit["compatHeight"] <= 2.5, footer_audit
                    assert footer_audit["hasAllHooks"] is True and footer_audit["wbText"], footer_audit

                    # Verify legacy #whisper-backend click still opens drawer Tab 2 (compat with verify_step4)
                    page.locator("#whisper-backend").click()
                    page.locator("#presets-drawer").wait_for(state="visible")
                    assert page.locator('.d-tab[data-tab="chat"].active').count() == 1
                    page.click("#btn-close-drawer")
                    page.locator("#presets-drawer").wait_for(state="hidden")

                    # 3. Verify Default Dark Theme & Round Face Dark Palette (white face + black eyes)
                    snap_dark = page.evaluate("() => window.__ORCA_VOICE_DEBUG__.getSnapshot()")
                    assert snap_dark["themePreference"] == "dark" and snap_dark["resolvedTheme"] == "dark", snap_dark
                    assert snap_dark["sphere"]["theme"] == "dark", snap_dark["sphere"]
                    page.wait_for_timeout(160)
                    dark_face = _sample_canvas_stats(page)
                    assert dark_face["brightCount"] > 3000 and dark_face["darkCount"] > 300, dark_face

                    # 4. Topbar Quick Toggle cycles dark -> light -> system -> dark
                    page.click("#btn-theme-toggle")
                    page.wait_for_function("() => document.documentElement.dataset.themePref === 'light'")
                    assert page.evaluate("() => document.documentElement.dataset.theme") == "light"
                    assert page.evaluate("() => localStorage.getItem('parasite_theme_v1')") == "light"

                    # Verify Light Mode CSS palette + zero horizontal overflow on 1180x720 console
                    light_css = page.evaluate(
                        """() => {
                            const parseRgb = (s) => (s.match(/\\d+/g) || []).slice(0, 3).map(Number);
                            const bg = parseRgb(getComputedStyle(document.body).backgroundColor);
                            const fg = parseRgb(getComputedStyle(document.body).color);
                            return {
                                bgLuma: 0.299 * bg[0] + 0.587 * bg[1] + 0.114 * bg[2],
                                fgLuma: 0.299 * fg[0] + 0.587 * fg[1] + 0.114 * fg[2],
                                scrollW: document.documentElement.scrollWidth,
                                clientW: document.documentElement.clientWidth,
                            };
                        }"""
                    )
                    assert light_css["bgLuma"] > 225, light_css
                    assert light_css["fgLuma"] < 60, light_css
                    assert light_css["scrollW"] <= light_css["clientW"] + 1, light_css

                    # 5. Verify Light Mode High-Contrast Visual Modes (Face / Error / Particle / Japlos Ring)
                    page.wait_for_timeout(180)
                    light_face = _sample_canvas_stats(page)
                    assert light_face["darkCount"] > 3000 and light_face["brightCount"] > 300, light_face
                    assert light_face["darkCount"] > light_face["brightCount"] * 2, light_face

                    # Disconnected (error) in Light Mode -> white spirals + dark crown stars above sphere
                    _api_post(base_url, "/api/test/set_state", {"state": "error", "detail": "断联测试"})
                    page.wait_for_function("() => document.documentElement.dataset.state === 'error'")
                    page.wait_for_timeout(200)
                    light_err = _sample_canvas_stats(page)
                    assert light_err["brightCount"] > 120, f"Expected white dizzy spirals in light error mode: {light_err}"
                    assert light_err["crownDarkCount"] > 10, f"Expected dark orbiting crown stars in light error mode: {light_err}"
                    _api_post(base_url, "/api/test/set_state", {"state": "idle", "detail": "恢复待机"})
                    page.wait_for_function("() => document.documentElement.dataset.state === 'idle'")

                    # Particle Cloud in Light vs Dark
                    page.evaluate("() => window.__ORCA_VOICE_DEBUG__.setOrbMode('particle')")
                    page.wait_for_timeout(200)
                    light_particle = _sample_canvas_stats(page)
                    assert light_particle["opaqueCount"] > 500 and light_particle["avgLuma"] < 120, light_particle

                    # Japlos Ring in Light Mode (deep warm copper / charcoal-gold)
                    page.evaluate("() => window.__ORCA_VOICE_DEBUG__.setOrbMode('ring')")
                    page.wait_for_timeout(200)
                    light_ring = _sample_canvas_stats(page)
                    assert light_ring["opaqueCount"] > 3000 and light_ring["avgLuma"] < 145, light_ring
                    assert light_ring["avgR"] > light_ring["avgB"] + 15, f"Expected warm copper/gold bias: {light_ring}"

                    # Switch back to Round Face and verify 460x720 Compact Float zero overflow
                    page.evaluate("() => window.__ORCA_VOICE_DEBUG__.setOrbMode('face')")
                    page.set_viewport_size({"width": 460, "height": 720})
                    page.wait_for_timeout(160)
                    compact_overflow = page.evaluate(
                        "() => ({ layout: document.documentElement.dataset.layout, sw: document.documentElement.scrollWidth, cw: document.documentElement.clientWidth })"
                    )
                    assert compact_overflow["layout"] == "compact" and compact_overflow["sw"] <= compact_overflow["cw"] + 1, compact_overflow

                    # 6. Verify 62px Mini Orb in Light Mode (pure-black circle + white eyes, cornerAlpha === 0, light bubble + dark text)
                    page.click("#btn-mini-orb")
                    page.wait_for_function("() => document.documentElement.dataset.layout === 'mini_orb'")
                    page.evaluate("() => window.__ORCA_VOICE_DEBUG__.hideMiniOrbBubble()")
                    page.set_viewport_size({"width": 104, "height": 104})
                    page.wait_for_timeout(180)
                    mini_light = _sample_canvas_stats(page)
                    assert mini_light["cornerAlpha"] == 0, f"Light mini orb corners must be transparent! {mini_light}"
                    assert mini_light["darkCount"] > 300 and mini_light["brightCount"] > 50, mini_light

                    # Show light mini-orb bubble and verify high contrast readability
                    page.set_viewport_size({"width": 268, "height": 276})
                    page.evaluate("() => window.__ORCA_LAYOUT_SHELL__.setOrbDockState({ dockEdge: '', bubbleDir: 'top', vAlign: 'center', expanded: true })")
                    page.evaluate("() => window.__ORCA_VOICE_DEBUG__.showMiniOrbBubble('浅色气泡可读性验证', { autoFadeMs: 0 })")
                    page.wait_for_timeout(180)
                    bubble_css = page.evaluate(
                        """() => {
                            const b = document.getElementById('mini-orb-bubble');
                            const parseRgb = (s) => (s.match(/\\d+/g) || []).slice(0, 3).map(Number);
                            const bg = parseRgb(getComputedStyle(b).backgroundColor);
                            const fg = parseRgb(getComputedStyle(b).color);
                            return {
                                shown: b.classList.contains('show'),
                                bgLuma: 0.299 * bg[0] + 0.587 * bg[1] + 0.114 * bg[2],
                                fgLuma: 0.299 * fg[0] + 0.587 * fg[1] + 0.114 * fg[2],
                            };
                        }"""
                    )
                    assert bubble_css["shown"] is True and bubble_css["bgLuma"] > 225 and bubble_css["fgLuma"] < 50, bubble_css

                    # Restore wide layout for Drawer 3-state Liquid Ink-Drop Slider & System Theme test
                    page.evaluate("() => window.__ORCA_LAYOUT_SHELL__.expandWide({ requestHostResize: false })")
                    page.set_viewport_size({"width": 1180, "height": 720})
                    page.wait_for_timeout(160)

                    # 7. Verify Persistence across Reload ('light' persists)
                    page.reload(wait_until="networkidle")
                    page.wait_for_function("() => (window.__ORCA_VOICE_DEBUG__?.getSnapshot()?.backendVersion || 0) >= 29")
                    assert page.evaluate("() => document.documentElement.dataset.themePref") == "light"
                    assert page.evaluate("() => document.documentElement.dataset.theme") == "light"

                    # 8. Open Drawer Tab 3 (diag) -> Audit Liquid Ink-Drop 3-State Slider (#theme-mode-seg)
                    page.click("#btn-presets")
                    page.click('.d-tab[data-tab="diag"]')
                    page.wait_for_selector("#theme-mode-seg", state="visible")
                    page.wait_for_timeout(180)

                    slider_audit = page.evaluate(
                        """() => {
                            const seg = document.getElementById('theme-mode-seg');
                            const layer = seg.querySelector('.goo-layer');
                            const btns = Array.from(seg.querySelectorAll('button[data-theme-mode]'));
                            return {
                                hasLayer: Boolean(layer),
                                layerHasGoo: getComputedStyle(layer).filter.includes('url('),
                                dropsCount: layer.querySelectorAll('.goo-drop').length,
                                modes: btns.map((b) => b.dataset.themeMode),
                                allTextSharp: btns.every((b) => getComputedStyle(b).filter === 'none'),
                                activeMode: seg.querySelector('.theme-mode-btn.active')?.dataset.themeMode,
                            };
                        }"""
                    )
                    assert slider_audit["hasLayer"] and slider_audit["layerHasGoo"], slider_audit
                    assert slider_audit["dropsCount"] == 3 and slider_audit["allTextSharp"], slider_audit
                    assert slider_audit["modes"] == ["light", "dark", "system"], slider_audit
                    assert slider_audit["activeMode"] == "light", slider_audit

                    # Click '跟随系统' in Drawer slider -> responds to OS prefers-color-scheme live!
                    page.click("#btn-theme-system")
                    page.wait_for_function("() => document.documentElement.dataset.themePref === 'system'")
                    assert page.evaluate("() => localStorage.getItem('parasite_theme_v1')") == "system"
                    # Currently emulated dark -> resolved must be dark
                    assert page.evaluate("() => document.documentElement.dataset.theme") == "dark"
                    assert "跟随系统 · 黑夜" in page.locator("#theme-mode-badge").inner_text()

                    # Flip OS prefers-color-scheme to light -> real-time flip to light!
                    page.emulate_media(color_scheme="light")
                    page.wait_for_function("() => document.documentElement.dataset.theme === 'light'", timeout=4000)
                    assert page.evaluate("() => window.__ORCA_VOICE_DEBUG__.getSnapshot().sphere.theme") == "light"
                    assert "跟随系统 · 白天" in page.locator("#theme-mode-badge").inner_text()

                    # Reload while in system + light -> still system + light
                    page.reload(wait_until="networkidle")
                    page.wait_for_function("() => (window.__ORCA_VOICE_DEBUG__?.getSnapshot()?.backendVersion || 0) >= 29")
                    assert page.evaluate("() => document.documentElement.dataset.themePref") == "system"
                    assert page.evaluate("() => document.documentElement.dataset.theme") == "light"

                    # Flip OS prefers-color-scheme back to dark -> real-time flip to dark!
                    page.emulate_media(color_scheme="dark")
                    page.wait_for_function("() => document.documentElement.dataset.theme === 'dark'", timeout=4000)
                    assert page.evaluate("() => window.__ORCA_VOICE_DEBUG__.getSnapshot().sphere.theme") == "dark"

                    # Click topbar button once more from system -> cycles back to dark
                    page.click("#btn-theme-toggle")
                    page.wait_for_function("() => document.documentElement.dataset.themePref === 'dark'")
                    assert page.evaluate("() => localStorage.getItem('parasite_theme_v1')") == "dark"

                    # 9. Verify 0 WinMM hardware opens & 0 console/page errors
                    tele = _api_get(base_url, "/api/test/telemetry")
                    assert tele["winmm_open_calls"] == 0 and tele["winmm_enumerate_calls"] == 0 and tele["real_mic_opens"] == 0, tele
                    assert not console_errors, f"Console errors: {console_errors}"
                    assert not page_errors, f"Page errors: {page_errors}"
                finally:
                    browser.close()
        finally:
            async def _shutdown() -> None:
                srv.bridge.shutdown()
                if runner_box.get("runner") is not None:
                    await runner_box["runner"].cleanup()
                loop.stop()

            try:
                asyncio.run_coroutine_threadsafe(_shutdown(), loop).result(timeout=5)
            except Exception:
                loop.call_soon_threadsafe(loop.stop)
            srv_thread.join(timeout=5)
            breeze_srv.shutdown()
            breeze_srv.server_close()

    print(
        "E2E test passed: v29 backend_version=29, tri-state Day/Night/System theme + live prefers-color-scheme "
        "+ localStorage persistence + high-contrast Face/Particle/Japlos/MiniOrb + clean footer (whisper-bar "
        "hidden in compat-hooks); 0 WinMM, 0 real sends, 0 console errors."
    )


def main() -> None:
    test_e2e_v29_theme_and_clean_footer()


if __name__ == "__main__":
    main()
