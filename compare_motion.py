"""Objective before/after particle motion amplitude benchmark & screenshot comparator.

Feeds the EXACT same 4-tier synthetic 16 kHz PCM audio (silence, soft, medium, loud)
into the companion UI on an isolated port (18766, --fake-mic, headless Edge) and
measures BOTH internal sphere telemetry AND real rendered canvas pixel radius from center.
Never touches the owner's visible window or the read-only prototype directory.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import urllib.request
from typing import Any, Dict

sys.dont_write_bytecode = True

PROJECT_DIR = Path(__file__).resolve().parent
SCREENSHOT_DIR = PROJECT_DIR / "screenshots"
EVIDENCE_DIR = PROJECT_DIR / "evidence"
PORT = 18766
BASE_URL = f"http://127.0.0.1:{PORT}"

# Identical 4-tier synthetic voice stimulus across before & after runs
TIERS = [
    {"id": "silence", "label": "静音", "freq_hz": 0.0, "amp": 0.0, "duration_ms": 900},
    {"id": "soft", "label": "轻声", "freq_hz": 190.0, "amp": 0.06, "duration_ms": 1300},
    {"id": "medium", "label": "中声", "freq_hz": 215.0, "amp": 0.20, "duration_ms": 1300},
    {"id": "loud", "label": "重声", "freq_hz": 240.0, "amp": 0.45, "duration_ms": 1300},
]


def http_json(method: str, path: str, body: Any = None, timeout: float = 10.0) -> Any:
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        f"{BASE_URL}{path}",
        data=data,
        headers={"Content-Type": "application/json"} if data is not None else {},
        method=method,
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def wait_ready(timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            st = http_json("GET", "/api/status", timeout=4.0)
            if st.get("type") == "init":
                return
        except Exception:
            time.sleep(0.15)
    raise RuntimeError("Compare server did not become ready")


def measure_canvas_radius_px(page) -> Dict[str, float]:
    """Scan rendered <canvas id='orb-canvas'> pixels to compute actual particle bounding radius in CSS px."""
    return page.evaluate("""() => {
        const canvas = document.getElementById('orb-canvas');
        const ctx = canvas.getContext('2d');
        const W = canvas.width, H = canvas.height;
        const rect = canvas.getBoundingClientRect();
        const dprX = W / Math.max(1, rect.width);
        const cx = W / 2, cy = H / 2;
        const img = ctx.getImageData(0, 0, W, H).data;
        let maxR = 0;
        let brightCount = 0;
        let sumR = 0;
        // Count pixels clearly brighter than subtle core halo (alpha >= 95) to isolate particles
        for (let y = 0; y < H; y++) {
            for (let x = 0; x < W; x++) {
                const a = img[(y * W + x) * 4 + 3];
                if (a >= 95) {
                    const dx = x - cx, dy = y - cy;
                    const r = Math.hypot(dx, dy);
                    if (r > maxR) maxR = r;
                    sumR += r;
                    brightCount++;
                }
            }
        }
        return {
            canvasCssW: Number(rect.width.toFixed(1)),
            maxRadiusCssPx: Number((maxR / dprX).toFixed(2)),
            meanRadiusCssPx: Number((brightCount ? (sumR / brightCount) / dprX : 0).toFixed(2)),
            particlePixels: brightCount,
        };
    }""")


def run_phase(phase: str, intensity: str | None = None) -> Dict[str, Any]:
    SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)

    presets_path = PROJECT_DIR / "presets.json"
    presets_backup = presets_path.read_text(encoding="utf-8") if presets_path.is_file() else None

    env = {**os.environ, "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1"}
    proc = subprocess.Popen(
        [
            sys.executable,
            "-B",
            str(PROJECT_DIR / "launcher.py"),
            "--port",
            str(PORT),
            "--no-browser",
            "--no-lock",
            "--enable-test-hooks",
            "--skip-asr-warm",
            "--fake-mic",
        ],
        cwd=str(PROJECT_DIR),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )

    results: Dict[str, Any] = {
        "phase": phase,
        "intensity": intensity or "baseline",
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "tiers": {},
    }

    try:
        wait_ready()
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            browser = p.chromium.launch(
                channel="msedge",
                headless=True,
                args=["--autoplay-policy=no-user-gesture-required"],
            )
            ctx = browser.new_context(viewport={"width": 460, "height": 740}, device_scale_factor=2)
            page = ctx.new_page()
            page.goto(BASE_URL, wait_until="networkidle")
            page.wait_for_function("() => window.__ORCA_VOICE_DEBUG__ && window.__ORCA_VOICE_DEBUG__.getSnapshot().sphere.frameCount >= 5")

            if intensity:
                page.evaluate(f"() => window.__ORCA_VOICE_DEBUG__.setMotionIntensity && window.__ORCA_VOICE_DEBUG__.setMotionIntensity('{intensity}')")
                time.sleep(0.15)

            for tier in TIERS:
                tid = tier["id"]
                if tier["amp"] == 0.0:
                    # Pure recording state with zero-amplitude PCM
                    th = threading.Thread(
                        target=lambda t=tier: http_json("POST", "/api/test/inject_mic", {"freq_hz": 200.0, "duration_ms": t["duration_ms"], "amp": 0.0, "run_utterance": False}),
                        daemon=True,
                    )
                    th.start()
                    time.sleep(0.35)
                else:
                    th = threading.Thread(
                        target=lambda t=tier: http_json("POST", "/api/test/inject_mic", {"freq_hz": t["freq_hz"], "duration_ms": t["duration_ms"], "amp": t["amp"], "run_utterance": False}),
                        daemon=True,
                    )
                    th.start()
                    time.sleep(0.55)

                # Sample peak across 6 consecutive animation frames for objective max radial expansion
                best_px = None
                best_snap = None
                for _ in range(6):
                    px = measure_canvas_radius_px(page)
                    snap = page.evaluate("() => window.__ORCA_VOICE_DEBUG__.getSnapshot()")
                    if best_px is None or px["maxRadiusCssPx"] > best_px["maxRadiusCssPx"]:
                        best_px = px
                        best_snap = snap
                    time.sleep(0.04)

                shot_name = f"compare_{phase}_{tid}.png"
                shot_path = SCREENSHOT_DIR / shot_name
                page.screenshot(path=str(shot_path))
                th.join(timeout=4)

                results["tiers"][tid] = {
                    "label": tier["label"],
                    "input_amp": tier["amp"],
                    "smooth_level": best_snap["sphere"]["smoothLevel"],
                    "outer_displacement": best_snap["sphere"]["outerDisplacement"],
                    "inner_displacement": best_snap["sphere"]["innerDisplacement"],
                    "max_radius_css_px": best_px["maxRadiusCssPx"],
                    "mean_radius_css_px": best_px["meanRadiusCssPx"],
                    "canvas_css_w": best_px["canvasCssW"],
                    "screenshot": str(shot_path),
                }

                # Reset cleanly between tiers
                page.keyboard.press("Escape")
                time.sleep(0.12)

            browser.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        if presets_backup is not None:
            presets_path.write_text(presets_backup, encoding="utf-8")

    out_file = EVIDENCE_DIR / f"motion_compare_{phase}.json"
    out_file.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"PHASE {phase} SAVED -> {out_file}")
    print(json.dumps(results["tiers"], ensure_ascii=False, indent=2))
    return results


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--phase", required=True, choices=["before", "after_normal", "after_strong"])
    args = parser.parse_args()
    intensity = None
    if args.phase == "after_normal":
        intensity = "normal"
    elif args.phase == "after_strong":
        intensity = "strong"
    run_phase(args.phase, intensity)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
