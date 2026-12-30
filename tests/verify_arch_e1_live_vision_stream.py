"""Arch E1: Gemini 4 Live Event-Gated Real-Time Desktop Vision Stream offline isolated test suite.

STRICT ISOLATION (D1 offline guard compatible):
- 0 WinMM calls, 0 real desktop captures, 0 real Win32 window enumeration, 0 network sockets, 0 disk image writes.
- Covers:
  1. Static screen -> 0 frames pushed (`frames_skipped_unchanged > 0`, `frames_sent == 0`, 0 JPEG encodes).
  2. Visual content change & foreground business window switch -> compact JPEG frames pushed at <= 1.0 FPS
     (`width <= 768`, `jpeg_quality=58`, compact byte size ~20-45 KB on realistic UI, D1 self-window & orb skip).
  3. User speech onset (`notify_user_speech` / `inputTranscription`) -> fast fill-in frame with 500ms debounce guard.
  4. Sensitive window blocklist (password / payment / private / 1Password / custom) -> pauses frame push with 0 grabs
     and increments `frames_skipped_sensitive > 0`.
  5. Lifecycle & permission boundaries: unauthorized / local mode / disconnected -> 0 background grabs;
     `emergency_stop` / Live disconnect / disable screen_vision / switch mode / `shutdown` -> immediate stop,
     buffer clear, and zero live worker threads (`live-vision-stream-*`).
  6. Sender queue congestion -> drops stale queued frames (`frames_dropped_busy > 0`), delivers latest frame,
     and NEVER blocks concurrent audio duplex (`send_pcm_16k` / `notify_user_speech`).
  7. `/api/status` (`get_snapshot`) & `get_telemetry` expose all 10 `live_vision_stream` fields + `GEMINI_LIVE_SYSTEM_PROMPT`
     contains the concise vision stream reference sentence within prompt budget.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from PIL import Image, ImageDraw

sys.dont_write_bytecode = True

PROJECT_DIR = Path(__file__).resolve().parent.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

import desktop_actions as da  # noqa: E402
import gemini_live_client as glc  # noqa: E402
import mic_winmm  # noqa: E402
import relay_bridge as rb  # noqa: E402
import screen_frames as sf  # noqa: E402
import screen_overlay as so  # noqa: E402


SELF_PID = 77771
SELF_HWND = 90001
WIN_A = {
    "hwnd": 90002,
    "title": "Dashboard - Google Chrome",
    "class_name": "Chrome_WidgetWin_1",
    "process_name": "chrome.exe",
    "pid": 20002,
    "rect": (0, 0, 1920, 1080),
    "visible": True,
    "minimized": False,
    "cloaked": False,
}
WIN_B = {
    "hwnd": 90003,
    "title": "main.py - Visual Studio Code",
    "class_name": "Chrome_WidgetWin_1",
    "process_name": "Code.exe",
    "pid": 20003,
    "rect": (0, 0, 1920, 1080),
    "visible": True,
    "minimized": False,
    "cloaked": False,
}
PARASITE_WIN = {
    "hwnd": SELF_HWND,
    "title": "parasite",
    "class_name": "ParasiteFramelessHost",
    "process_name": "pythonw.exe",
    "pid": SELF_PID,
    "rect": (200, 120, 680, 520),
    "visible": True,
    "minimized": False,
    "cloaked": False,
}
SENSITIVE_WINS = [
    {
        "hwnd": 90004,
        "title": "1Password Vault - Credentials",
        "class_name": "Chrome_WidgetWin_1",
        "process_name": "1Password.exe",
        "pid": 20004,
        "rect": (0, 0, 1920, 1080),
        "visible": True,
        "minimized": False,
        "cloaked": False,
    },
    {
        "hwnd": 90005,
        "title": "支付宝收银台 - 确认付款",
        "class_name": "Chrome_WidgetWin_1",
        "process_name": "chrome.exe",
        "pid": 20005,
        "rect": (0, 0, 1920, 1080),
        "visible": True,
        "minimized": False,
        "cloaked": False,
    },
    {
        "hwnd": 90006,
        "title": "私密密码笔记",
        "class_name": "Notepad",
        "process_name": "notepad.exe",
        "pid": 20006,
        "rect": (0, 0, 1920, 1080),
        "visible": True,
        "minimized": False,
        "cloaked": False,
    },
]


def _make_ui_scene(seed: int, size: tuple[int, int] = (1920, 1080)) -> Image.Image:
    """Create a realistic high-resolution synthetic desktop UI scene with cards, headers, and distinct blocks."""
    w, h = size
    bg_palette = [
        (24, 30, 42),
        (242, 245, 250),
        (36, 22, 48),
        (18, 46, 38),
        (48, 32, 20),
    ]
    accent_palette = [
        (64, 158, 255),
        (235, 87, 87),
        (46, 204, 113),
        (243, 156, 18),
        (155, 89, 182),
    ]
    bg = bg_palette[seed % len(bg_palette)]
    accent = accent_palette[seed % len(accent_palette)]
    img = Image.new("RGB", (w, h), bg)
    draw = ImageDraw.Draw(img)

    # Top bar & sidebar
    draw.rectangle([0, 0, w, 72], fill=(accent[0] // 2, accent[1] // 2, accent[2] // 2))
    draw.rectangle([0, 72, 280, h], fill=(max(0, bg[0] - 12), max(0, bg[1] - 12), max(0, bg[2] - 12)))

    # Content cards & synthetic UI widgets
    shift_x = (seed * 137) % 360
    shift_y = (seed * 89) % 240
    for row in range(3):
        for col in range(3):
            x1 = 320 + col * 480 + (shift_x // 4 if (row + col) % 2 == 0 else 0)
            y1 = 110 + row * 290 + (shift_y // 4 if row == 1 else 0)
            x2 = min(w - 40, x1 + 420)
            y2 = min(h - 40, y1 + 240)
            card_col = (
                (bg[0] + 28 + (seed * 23 + row * 31 + col * 17) % 80) % 256,
                (bg[1] + 24 + (seed * 19 + row * 29 + col * 23) % 80) % 256,
                (bg[2] + 32 + (seed * 13 + row * 17 + col * 37) % 80) % 256,
            )
            draw.rectangle([x1, y1, x2, y2], fill=card_col, outline=accent, width=3)
            # Simulated text rows / buttons inside card
            for line_idx in range(4):
                ly = y1 + 28 + line_idx * 42
                lw = 140 + ((seed * 41 + line_idx * 53 + col * 29) % 220)
                draw.rectangle([x1 + 24, ly, min(x2 - 24, x1 + 24 + lw), ly + 18], fill=accent)

    # Large unmistakable banner shifted by seed to ensure high MAD across scenes
    bx = 340 + ((seed * 251) % 900)
    by = 140 + ((seed * 193) % 520)
    draw.rectangle([bx, by, bx + 480, by + 260], fill=accent, outline=(255, 255, 255), width=4)
    return img


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self._lock = threading.Lock()
        self._now = float(start)

    def __call__(self) -> float:
        with self._lock:
            return self._now

    def advance(self, seconds: float) -> float:
        with self._lock:
            self._now += float(seconds)
            return self._now


class SyntheticDesktopEnv:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.windows = [dict(PARASITE_WIN), dict(WIN_A)]
        self.image = _make_ui_scene(0)
        self.grab_count = 0

    def get_windows(self) -> list[dict]:
        with self.lock:
            return [dict(w) for w in self.windows]

    def set_window(self, win: dict) -> None:
        with self.lock:
            self.windows = [dict(PARASITE_WIN), dict(win)]

    def set_scene(self, seed: int) -> None:
        with self.lock:
            self.image = _make_ui_scene(seed)

    def grab(self, bbox=None, *, all_screens: bool = True) -> Image.Image:
        with self.lock:
            self.grab_count += 1
            return self.image.copy()


def _wait_until(pred, *, timeout_s: float = 3.0, interval_s: float = 0.01, msg: str = "timeout") -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if pred():
            return
        time.sleep(interval_s)
    raise AssertionError(msg)


def _live_vision_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name.startswith("live-vision-stream-") and t.is_alive()]


class ArchE1LiveVisionStreamTests(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(patch.object(sf, "_user32", None, create=True))
        self.enterContext(patch.object(da, "_user32", None, create=True))
        self.enterContext(patch.object(so, "_user32", None, create=True))
        self.enterContext(patch.object(sf, "enumerate_windows_z_order_win32", side_effect=AssertionError("native_enum")))
        self.enterContext(patch.object(sf.ImageGrab, "grab", side_effect=AssertionError("native_grab")))
        mic_winmm.set_winmm_blocked(True)
        self._winmm_before = dict(mic_winmm.get_winmm_call_counts())

    def tearDown(self) -> None:
        self.assertEqual(dict(mic_winmm.get_winmm_call_counts()), self._winmm_before)
        _wait_until(lambda: len(_live_vision_threads()) == 0, timeout_s=2.0, msg="Leaked live-vision-stream threads")

    def _make_stream(self, env: SyntheticDesktopEnv, *, clock: FakeClock | None = None,
                     send_fn=None, allowed_box=None, poll_interval_s: float = 0.02):
        sv = sf.ScreenVisionManager(
            grabber=env.grab,
            window_provider=env.get_windows,
            self_pid=SELF_PID,
            get_self_hwnds=lambda: [SELF_HWND],
        )
        sent: list[tuple[bytes, str, float]] = []
        allowed = allowed_box if allowed_box is not None else [True]

        def _default_send(jpg: bytes, mime: str) -> bool:
            sent.append((jpg, mime, clock() if clock else time.monotonic()))
            return True

        stream = sf.EventGatedLiveVisionStream(
            screen_vision=sv,
            send_frame=send_fn if send_fn is not None else _default_send,
            is_allowed=lambda: bool(allowed[0]),
            poll_interval_s=poll_interval_s,
            clock=clock,
        )
        return sv, stream, sent, allowed

    def test_01_static_screen_sends_zero_frames(self) -> None:
        env = SyntheticDesktopEnv()
        clock = FakeClock(100.0)
        _sv, stream, sent, _allowed = self._make_stream(env, clock=clock, poll_interval_s=0.5)
        stream._active = True  # Drive poll_once deterministically without background race
        stream._session_epoch = 1

        # First poll establishes baseline without sending
        r0 = stream.poll_once(now=clock(), _epoch=1)
        self.assertEqual(r0["action"], "baseline")
        self.assertEqual(len(sent), 0)

        # Subsequent static polls skip unchanged frames with 0 JPEG sends
        for _ in range(5):
            clock.advance(1.5)
            r = stream.poll_once(now=clock(), _epoch=1)
            self.assertEqual(r["action"], "skipped_unchanged")

        snap = stream.snapshot()
        self.assertEqual(snap["frames_sent"], 0)
        self.assertEqual(snap["frames_skipped_unchanged"], 5)
        self.assertEqual(snap["last_frame_bytes"], 0)
        self.assertEqual(snap["last_trigger"], "")
        self.assertIsNone(snap["last_sent_age_ms"])
        self.assertEqual(len(sent), 0)
        stream._active = False

        # Also verify with real background worker threads running on static desktop
        self.assertTrue(stream.start())
        try:
            _wait_until(lambda: stream.snapshot()["frames_skipped_unchanged"] >= 7, timeout_s=2.0)
            snap_bg = stream.snapshot()
            self.assertEqual(snap_bg["frames_sent"], 0)
            self.assertGreater(snap_bg["frames_skipped_unchanged"], 0)
            self.assertEqual(len(sent), 0)
        finally:
            stream.stop(reason="test_done")

    def test_02_visual_change_and_window_switch_rate_limited_1fps_compact_jpeg(self) -> None:
        env = SyntheticDesktopEnv()
        clock = FakeClock(200.0)
        _sv, stream, sent, _allowed = self._make_stream(env, clock=clock, poll_interval_s=5.0)
        self.assertTrue(stream.start())
        try:
            # Wait for initial baseline from poll loop or establish deterministically
            _wait_until(lambda: stream._baseline_initialized, timeout_s=2.0)
            epoch = stream._session_epoch
            self.assertEqual(len(sent), 0)

            # 0) Changing ONLY Parasite's own window title/rect must be ignored (D1 self-window exclusion!)
            with env.lock:
                env.windows[0] = dict(PARASITE_WIN, title="parasite - breathing", rect=(220, 140, 700, 540))
            clock.advance(1.1)
            r_self = stream.poll_once(now=clock(), _epoch=epoch)
            self.assertEqual(r_self["action"], "skipped_unchanged")
            self.assertEqual(len(sent), 0)

            # 1) Substantial visual change -> sends 1 compact JPEG frame
            env.set_scene(1)
            clock.advance(1.1)
            r1 = stream.poll_once(now=clock(), _epoch=epoch)
            self.assertEqual(r1["action"], "enqueued")
            self.assertEqual(r1["trigger"], "visual_change")
            _wait_until(lambda: len(sent) == 1, timeout_s=2.0)

            # Verify compact JPEG dimensions (max_width=768) & compact byte size
            jpg1, mime1, _ts1 = sent[0]
            self.assertEqual(mime1, "image/jpeg")
            self.assertTrue(jpg1.startswith(b"\xff\xd8"))
            with Image.open(io.BytesIO(jpg1)) as im1:
                self.assertEqual(im1.width, 768)
                self.assertEqual(im1.height, 432)
            # Compact frame target (~20-45 KB, strictly well under 64 KB even on dense UI, > 2 KB real JPEG)
            self.assertGreater(len(jpg1), 2000)
            self.assertLess(len(jpg1), 60_000)

            # 2) Rapid visual change only 400ms later -> MUST be throttled by <= 1.0 FPS (1000ms) cap!
            env.set_scene(2)
            clock.advance(0.4)
            r_throttled = stream.poll_once(now=clock(), _epoch=epoch)
            self.assertEqual(r_throttled["action"], "throttled")
            self.assertEqual(r_throttled["trigger"], "visual_change")
            time.sleep(0.05)
            self.assertEqual(len(sent), 1)

            # 3) Advance past 1000ms total cooldown -> pending change is now pushed!
            clock.advance(0.7)
            r2 = stream.poll_once(now=clock(), _epoch=epoch)
            self.assertEqual(r2["action"], "enqueued")
            self.assertEqual(r2["trigger"], "visual_change")
            _wait_until(lambda: len(sent) == 2, timeout_s=2.0)

            # 4) Foreground business window switch (even with same visual pixels!) -> triggers `window_switch`
            # First within 500ms -> throttled by 1.0 FPS cap
            env.set_window(WIN_B)
            clock.advance(0.5)
            r_win_throttled = stream.poll_once(now=clock(), _epoch=epoch)
            self.assertEqual(r_win_throttled["action"], "throttled")
            self.assertEqual(r_win_throttled["trigger"], "window_switch")

            # After 1.05s total -> window switch pushes frame!
            clock.advance(0.6)
            r_win = stream.poll_once(now=clock(), _epoch=epoch)
            self.assertEqual(r_win["action"], "enqueued")
            self.assertEqual(r_win["trigger"], "window_switch")
            _wait_until(lambda: len(sent) == 3, timeout_s=2.0)

            snap = stream.snapshot()
            self.assertEqual(snap["frames_sent"], 3)
            self.assertEqual(snap["max_fps"], 1.0)
            self.assertEqual(snap["last_trigger"], "window_switch")
            self.assertEqual(snap["last_frame_bytes"], len(sent[-1][0]))
            self.assertIsNotNone(snap["last_sent_age_ms"])
        finally:
            stream.stop(reason="test_done")

    def test_03_user_speech_fast_fill_and_500ms_debounce(self) -> None:
        env = SyntheticDesktopEnv()
        clock = FakeClock(300.0)
        _sv, stream, sent, _allowed = self._make_stream(env, clock=clock, poll_interval_s=5.0)
        self.assertTrue(stream.start())
        try:
            _wait_until(lambda: stream._baseline_initialized, timeout_s=2.0)
            self.assertEqual(len(sent), 0)

            # 1) User starts speaking on a static screen -> immediate fast fill-in frame!
            self.assertTrue(stream.notify_user_speech())
            _wait_until(lambda: len(sent) == 1, timeout_s=2.0)
            self.assertEqual(stream.snapshot()["last_trigger"], "user_speech")

            # 2) Rapid repeated speech onset 200ms later (< 500ms) -> debounced/throttled!
            clock.advance(0.2)
            self.assertTrue(stream.notify_user_speech())
            time.sleep(0.08)
            self.assertEqual(len(sent), 1)

            # 3) Another visual change frame at +1.1s, then user speaks 600ms later (>= 500ms, < 1000ms)
            # -> fast fill-in IS permitted because 600ms >= 500ms speech debounce!
            env.set_scene(3)
            clock.advance(1.1)
            r_vis = stream.poll_once(now=clock(), _epoch=stream._session_epoch)
            self.assertEqual(r_vis["action"], "enqueued")
            _wait_until(lambda: len(sent) == 2, timeout_s=2.0)
            self.assertEqual(stream.snapshot()["last_trigger"], "visual_change")

            clock.advance(0.6)
            self.assertTrue(stream.notify_user_speech())
            _wait_until(lambda: len(sent) == 3, timeout_s=2.0)
            self.assertEqual(stream.snapshot()["last_trigger"], "user_speech")
        finally:
            stream.stop(reason="test_done")

    def test_04_sensitive_window_pauses_stream_with_zero_grabs(self) -> None:
        env = SyntheticDesktopEnv()
        clock = FakeClock(400.0)
        _sv, stream, sent, _allowed = self._make_stream(env, clock=clock, poll_interval_s=5.0)
        self.assertTrue(stream.start())
        try:
            _wait_until(lambda: stream._baseline_initialized, timeout_s=2.0)
            epoch = stream._session_epoch

            for idx, swin in enumerate(SENSITIVE_WINS, start=1):
                env.set_window(swin)
                env.set_scene(idx + 10)
                grabs_before = env.grab_count
                clock.advance(1.2)
                # Even if user speaks while sensitive window is active, privacy MUST win (0 grabs, 0 sends!)
                stream._speech_pending = True
                r = stream.poll_once(now=clock(), _epoch=epoch)
                self.assertEqual(r["action"], "skipped_sensitive", (swin["title"], r))
                self.assertEqual(env.grab_count, grabs_before, "Sensitive window must NEVER invoke grabber!")
                self.assertEqual(len(sent), 0)

            snap = stream.snapshot()
            self.assertEqual(snap["frames_sent"], 0)
            self.assertEqual(snap["frames_skipped_sensitive"], len(SENSITIVE_WINS))

            # Switch away from sensitive window to normal WIN_B -> resumes pushing cleanly!
            env.set_window(WIN_B)
            clock.advance(1.2)
            r_ok = stream.poll_once(now=clock(), _epoch=epoch)
            self.assertEqual(r_ok["action"], "enqueued")
            self.assertEqual(r_ok["trigger"], "window_switch")
            _wait_until(lambda: len(sent) == 1, timeout_s=2.0)
        finally:
            stream.stop(reason="test_done")

    def test_05_queue_congestion_drops_old_frames_without_blocking_audio_thread(self) -> None:
        env = SyntheticDesktopEnv()
        clock = FakeClock(500.0)
        send_started = threading.Event()
        release_send = threading.Event()
        sent_payloads: list[bytes] = []
        send_calls = 0

        def _slow_send(jpg: bytes, mime: str) -> bool:
            nonlocal send_calls
            send_calls += 1
            if send_calls == 1:
                send_started.set()
                release_send.wait(timeout=3.0)
            sent_payloads.append(jpg)
            return True

        _sv, stream, _sent, _allowed = self._make_stream(
            env,
            clock=clock,
            send_fn=_slow_send,
            poll_interval_s=5.0,
        )
        self.assertTrue(stream.start())
        try:
            _wait_until(lambda: stream._baseline_initialized, timeout_s=2.0)
            epoch = stream._session_epoch

            # Trigger frame 1 -> sender blocks inside _slow_send
            env.set_scene(1)
            clock.advance(1.1)
            self.assertEqual(stream.poll_once(now=clock(), _epoch=epoch)["action"], "enqueued")
            self.assertTrue(send_started.wait(timeout=2.0), "First frame never entered sender")

            # While sender is congested/blocked, simulate audio duplex thread calling notify_user_speech
            # AND sending PCM chunks concurrently — must have near-zero latency (< 25ms)!
            audio_latencies_ms: list[float] = []

            def _audio_loop() -> None:
                for _ in range(10):
                    t0 = time.perf_counter()
                    stream.notify_user_speech()
                    audio_latencies_ms.append((time.perf_counter() - t0) * 1000.0)
                    time.sleep(0.002)

            audio_th = threading.Thread(target=_audio_loop, daemon=True)
            audio_th.start()

            # Push 3 newer frames while frame 1 is still blocked: slot holds 1, 2 stale frames dropped!
            for scene_id in (2, 3, 4):
                env.set_scene(scene_id)
                clock.advance(1.1)
                t0 = time.perf_counter()
                res = stream.poll_once(now=clock(), _epoch=epoch)
                enqueue_ms = (time.perf_counter() - t0) * 1000.0
                self.assertEqual(res["action"], "enqueued")
                self.assertLess(enqueue_ms, 500.0, "Capture/enqueue must not block on slow sender")

            audio_th.join(timeout=2.0)
            self.assertEqual(len(audio_latencies_ms), 10)
            self.assertLess(max(audio_latencies_ms), 25.0, f"Audio thread blocked! {audio_latencies_ms}")

            snap_busy = stream.snapshot()
            self.assertGreaterEqual(snap_busy["frames_dropped_busy"], 2, snap_busy)

            # Unblock sender -> frame 1 finishes + only latest queued frame (scene 4) is sent (2 total, not 4!)
            release_send.set()
            _wait_until(lambda: stream.snapshot()["frames_sent"] == 2, timeout_s=2.0)
            self.assertEqual(len(sent_payloads), 2)
            self.assertGreaterEqual(stream.snapshot()["frames_dropped_busy"], 2)
        finally:
            release_send.set()
            stream.stop(reason="test_done")

    def test_06_gemini_live_client_nonblocking_drop_if_busy_and_prompt(self) -> None:
        # Verify concise vision stream sentence is present in GEMINI_LIVE_SYSTEM_PROMPT & within budget
        prompt = glc.GEMINI_LIVE_SYSTEM_PROMPT
        self.assertIn("实时桌面画面流", prompt)
        self.assertIn("那个弹窗", prompt)
        self.assertIn("右边那个", prompt)
        self.assertIn("这个页面", prompt)
        # Keep GEMINI_LIVE_SYSTEM_PROMPT compact and strictly bounded (our E1 addition is 1 concise sentence)
        self.assertLess(len(prompt.encode("utf-8")), 7200)

        # Verify GeminiLiveClient.send_image_frame(drop_if_busy=True) drops immediately when a video send is in flight
        # and does NOT block send_pcm_16k audio chunks!
        client = glc.GeminiLiveClient(glc.GeminiLiveConfig(), allow_external=False)
        sent_raw: list[dict] = []

        class _FakeLoop:
            def is_closed(self) -> bool:
                return False

        class _FakeWS:
            closed = False

            async def send_str(self, raw: str) -> None:
                sent_raw.append(json.loads(raw))

        client._loop = _FakeLoop()  # type: ignore[assignment]
        client._ws = _FakeWS()  # type: ignore[assignment]
        client._ws_send_lock = None

        # Simulate an in-flight video send -> drop_if_busy=True returns False immediately without touching loop!
        client._video_send_in_flight = True
        self.assertFalse(client.send_image_frame(b"\xff\xd8\xff\xd9", drop_if_busy=True))
        self.assertEqual(client.snapshot()["stats"]["image_frames_sent"], 0)

        # Audio send_pcm_16k is unaffected by _video_send_in_flight!
        dispatched: list[object] = []

        def _fake_run_coro(coro, _loop):
            dispatched.append(coro)
            coro.close()
            fut = SimpleNamespace(result=lambda timeout=None: True)
            return fut

        with patch.object(glc.asyncio, "run_coroutine_threadsafe", side_effect=_fake_run_coro):
            chunks_sent = client.send_pcm_16k(b"\x00\x01" * 1600)
            self.assertEqual(chunks_sent, 1)
            self.assertEqual(len(dispatched), 1)
            # Clear in-flight flag -> video frame sends normally via realtimeInput.video
            client._video_send_in_flight = False
            ok = client.send_image_frame(b"\xff\xd8\xff\xd9", mime_type="image/jpeg", wait=True, drop_if_busy=True)
            self.assertTrue(ok)
            self.assertEqual(client.snapshot()["stats"]["image_frames_sent"], 1)

    def test_07_bridge_lifecycle_permissions_emergency_stop_shutdown_and_status_telemetry(self) -> None:
        env = SyntheticDesktopEnv()
        sv = sf.ScreenVisionManager(
            grabber=env.grab,
            window_provider=env.get_windows,
            self_pid=SELF_PID,
            get_self_hwnds=lambda: [SELF_HWND],
        )
        dc = da.DesktopActionManager(
            executor=da.NullBlockedDesktopExecutor(),
            self_pid=SELF_PID,
            get_last_capture_meta=sv.get_last_capture_meta,
            sensitive_keywords_provider=lambda: list(sv.sensitive_keywords),
        )

        # Construct lightweight isolated VoiceCompanionBridge exercising real E1 lifecycle hooks
        b = object.__new__(rb.VoiceCompanionBridge)
        b._shutdown = threading.Event()
        b.epoch = SimpleNamespace(lock=threading.Lock(), value=1, next=lambda: 2)
        b._live_lock = threading.RLock()
        b._live_input_text = ""
        b._live_input_logged = False
        b._live_input_finished = False
        b._live_desktop_stopped = False
        b._live_stop_pending = False
        b._live_stop_consumed = False
        b._live_muted_until_turn_complete = False
        b._record_telemetry = lambda *a, **kw: None
        b._broadcast_json = lambda *a, **kw: None
        b._broadcast_voice_engine_updated = lambda *a, **kw: None
        b._broadcast_screen_vision_updated = lambda *a, **kw: None
        b._emit_turn = lambda *a, **kw: None
        b._emit_state = lambda *a, **kw: None
        b._now_ms = lambda: 0
        b._notify_fg_gui_idle = lambda: None
        b._sync_continuous_watch_thread = lambda: None
        b._stop_continuous_watch = lambda reason="": None
        b._sync_skydive_overlay = lambda **kw: None
        b._abort_live_breeze_stream = lambda **kw: 0
        b._close_mic = lambda: None
        b._close_continuous_mic = lambda: None
        b._clear_audio_queue_locked = lambda: None
        b._cancel_aborts = lambda **kw: None
        b._supersede_active_bg_task = lambda **kw: None
        b._cancel_thinking_filler = lambda *a, **kw: None
        b.cancel_voiceprint_enrollment = lambda **kw: None
        b._notify_fg_idle_changed = lambda: None
        b._bypass_playback_done_evt = threading.Event()
        b._cont_lock = threading.Lock()
        b.continuous_mode = False
        b.continuous_state = "off"
        b.continuous_barge_in_stage = ""
        b.fake_mic = True
        b.screen_vision = sv
        b.desktop_actions = dc
        b.speculative_early_act = SimpleNamespace(
            emergency_stop=lambda **kw: None,
            clear_emergency_stop=lambda: None,
            reset_turn=lambda **kw: None,
            discard_ahead=lambda **kw: None,
            feed_partial=lambda *a, **kw: None,
            set_enabled=lambda v: None,
            close=lambda: None,
            snapshot=lambda: {},
            _emergency_stopped=False,
        )
        b.gui_agent = SimpleNamespace(
            active=False,
            emergency_stop=lambda **kw: {"cleared_gui_confirmations": 0},
            snapshot=lambda: {"provider": "gemini_native", "active_model": "mock"},
        )
        b.skill_teaching = SimpleNamespace(revoke_and_clear=lambda **kw: None)
        b.skill_library = SimpleNamespace(revoke_and_clear=lambda **kw: None)
        b.thinking_filler = SimpleNamespace(shutdown=lambda: None)
        b.audio_purifier = SimpleNamespace(shutdown=lambda: None)
        b.screen_overlay = SimpleNamespace(shutdown=lambda: None)
        b.dual_brain = SimpleNamespace(close=lambda: None)
        b.chat_backends = SimpleNamespace(close=lambda: None)
        b.get_desktop_control_snapshot = lambda: {
            "desktop_control_enabled": dc.desktop_control_enabled,
            "confirm_high_risk": True,
            "gui_agent": {"provider": "gemini_native", "active_model": "mock"},
        }
        b.get_gemini_live_snapshot = lambda: {
            "connected": bool(b._live_client.is_connected),
            "voice_engine_mode": b.voice_engine.voice_engine_mode,
        }

        b.voice_engine = glc.VoiceEngineManager(config_path=None)
        b.voice_engine.voice_engine_mode = glc.VOICE_ENGINE_MODE_LOCAL

        live_frames: list[bytes] = []

        class _MockLiveClient:
            def __init__(self) -> None:
                self.is_connected = False

            def update_config(self, _cfg) -> None:
                return None

            def clear_resumption_handle(self, reason: str = "") -> None:
                return None

            def disconnect(self, *, clear_handle: bool = False) -> None:
                self.is_connected = False

            def shutdown(self) -> None:
                self.is_connected = False

            def send_image_frame(self, jpg: bytes, mime_type: str = "image/jpeg", **_kw) -> bool:
                if not self.is_connected:
                    return False
                live_frames.append(jpg)
                return True

            def snapshot(self) -> dict:
                return {"connected": self.is_connected, "stats": {"image_frames_sent": len(live_frames)}}

        b._live_client = _MockLiveClient()
        b.live_vision_stream = sf.EventGatedLiveVisionStream(
            screen_vision=b.screen_vision,
            send_frame=lambda jpg, mime: b._live_client.send_image_frame(
                jpg, mime_type=mime, wait=True, timeout_s=1.5, drop_if_busy=True
            ),
            is_allowed=b._is_live_vision_stream_allowed,
            poll_interval_s=0.02,
        )

        # 1) Local mode or disconnected -> MUST NOT activate or grab any frame!
        b._sync_live_vision_stream()
        self.assertFalse(b.get_live_vision_stream_snapshot()["active"])
        self.assertEqual(env.grab_count, 0)
        self.assertEqual(_live_vision_threads(), [])

        # Switch to gemini_live while disconnected -> still inactive, 0 grabs!
        b.voice_engine.voice_engine_mode = glc.VOICE_ENGINE_MODE_GEMINI_LIVE
        b._sync_live_vision_stream()
        self.assertFalse(b.get_live_vision_stream_snapshot()["active"])
        self.assertEqual(env.grab_count, 0)

        # Disable screen_vision & connect Live -> unauthorized -> MUST NOT activate or grab!
        b.set_screen_vision(screen_vision_enabled=False)
        b._live_client.is_connected = True
        b._on_live_connected()
        self.assertFalse(b.get_live_vision_stream_snapshot()["active"])
        self.assertEqual(env.grab_count, 0)
        self.assertEqual(_live_vision_threads(), [])

        # 2) Authorize screen_vision while Live connected -> activates immediately!
        b.set_screen_vision(screen_vision_enabled=True)
        self.assertTrue(b.get_live_vision_stream_snapshot()["active"])
        _wait_until(lambda: b.live_vision_stream._baseline_initialized, timeout_s=2.0)
        self.assertEqual(len(live_frames), 0)  # Static screen -> 0 frames sent

        # 3) inputTranscription onset triggers fast fill-in frame!
        b._on_live_input_transcription("帮我看下右边那个弹窗", False)
        _wait_until(lambda: len(live_frames) == 1, timeout_s=2.0)
        snap = b.get_live_vision_stream_snapshot()
        required_keys = {
            "enabled",
            "active",
            "max_fps",
            "frames_sent",
            "frames_skipped_unchanged",
            "frames_skipped_sensitive",
            "frames_dropped_busy",
            "last_frame_bytes",
            "last_trigger",
            "last_sent_age_ms",
        }
        self.assertTrue(required_keys.issubset(snap.keys()), snap)
        self.assertTrue(snap["enabled"])
        self.assertTrue(snap["active"])
        self.assertEqual(snap["max_fps"], 1.0)
        self.assertEqual(snap["frames_sent"], 1)
        self.assertEqual(snap["last_trigger"], "user_speech")
        self.assertGreater(snap["last_frame_bytes"], 2000)
        self.assertIsNotNone(snap["last_sent_age_ms"])

        # 4) Emergency stop -> immediately stops worker threads & clears buffers!
        b.emergency_stop_desktop(reason="manual_emergency_stop")
        self.assertFalse(b.get_live_vision_stream_snapshot()["active"])
        self.assertIsNone(b.live_vision_stream._pending_frame)
        self.assertEqual(_live_vision_threads(), [])

        # Clear emergency stop -> resumes cleanly!
        b.clear_desktop_emergency_stop()
        self.assertTrue(b.get_live_vision_stream_snapshot()["active"])

        # 5) Live disconnect -> immediately stops & zero leaked threads!
        b._live_client.is_connected = False
        b._on_live_disconnected("test_drop")
        self.assertFalse(b.get_live_vision_stream_snapshot()["active"])
        self.assertEqual(_live_vision_threads(), [])

        # Reconnect -> active; disable desktop_control alone keeps read-only screen_vision active,
        # while disabling screen_vision master switch immediately stops & clears threads!
        b._live_client.is_connected = True
        b._on_live_connected()
        self.assertTrue(b.get_live_vision_stream_snapshot()["active"])
        b.set_desktop_control(desktop_control_enabled=False)
        self.assertTrue(b.get_live_vision_stream_snapshot()["active"])
        b.set_screen_vision(screen_vision_enabled=False)
        self.assertFalse(b.get_live_vision_stream_snapshot()["active"])
        self.assertEqual(_live_vision_threads(), [])
        # Enabling desktop_control while screen_vision master switch is OFF must NOT bypass master kill switch
        b.set_desktop_control(desktop_control_enabled=True)
        self.assertFalse(b.get_live_vision_stream_snapshot()["active"])
        self.assertEqual(_live_vision_threads(), [])

        # Re-enable screen_vision -> active; switch voice_engine_mode to local -> stops immediately!
        b.set_screen_vision(screen_vision_enabled=True)
        self.assertTrue(b.get_live_vision_stream_snapshot()["active"])
        b.set_voice_engine(voice_engine_mode=glc.VOICE_ENGINE_MODE_LOCAL)
        self.assertFalse(b.get_live_vision_stream_snapshot()["active"])
        self.assertEqual(_live_vision_threads(), [])

        # Re-enable Live -> active; shutdown -> stops immediately & zero leaked threads!
        b.voice_engine.voice_engine_mode = glc.VOICE_ENGINE_MODE_GEMINI_LIVE
        b._live_client.is_connected = True
        b._on_live_connected()
        self.assertTrue(b.get_live_vision_stream_snapshot()["active"])
        b.shutdown()
        self.assertFalse(b.get_live_vision_stream_snapshot()["active"])
        self.assertEqual(_live_vision_threads(), [])

        # Verify /api/status (get_snapshot) & get_telemetry expose live_vision_stream key
        real_bridge = rb.VoiceCompanionBridge(
            project_dir=PROJECT_DIR,
            broadcast_json=lambda _p: None,
            broadcast_bytes=lambda _b: None,
            skip_asr_warm=True,
            skip_smart_turn_warm=True,
            fake_mic=True,
            auto_discover_orca_targets=False,
            async_prefetch_orca_targets=False,
            allow_filler_warm=False,
            screen_grabber=env.grab,
            screen_window_provider=env.get_windows,
            desktop_executor=da.NullBlockedDesktopExecutor(),
            screen_overlay_backend=so.NullBlockedOverlayBackend(),
        )
        try:
            status_snap = real_bridge.get_snapshot({"ok": False}, {"ok": False, "voices": []})
            telem_snap = real_bridge.get_telemetry()
            for container in (status_snap, telem_snap):
                self.assertIn("live_vision_stream", container)
                lvs_snap = container["live_vision_stream"]
                self.assertTrue(required_keys.issubset(lvs_snap.keys()), lvs_snap)
                self.assertTrue(lvs_snap["enabled"])
                self.assertFalse(lvs_snap["active"])
                self.assertEqual(lvs_snap["max_fps"], 1.0)
                self.assertEqual(lvs_snap["frames_sent"], 0)
        finally:
            real_bridge.shutdown()
            self.assertEqual(_live_vision_threads(), [])

    def test_08_live_prompt_forbids_lowres_math_reading_and_look_at_screen_hires_isolation(self) -> None:
        # 1) Live system prompt explicitly warns E1 stream is 768px low-res overview and forbids direct math/small-text reading
        prompt = glc.GEMINI_LIVE_SYSTEM_PROMPT
        for term in (
            "768px",
            "低清概览",
            "数学公式",
            "试卷",
            "严禁仅凭低清画面流直接回答",
            "look_at_screen",
            "operate_desktop",
            "complexity='plan'",
        ):
            self.assertIn(term, prompt, f"Missing item 265 anti-lowres guidance in Live prompt: {term!r}")

        # Strict payload budgets
        client = glc.GeminiLiveClient(glc.GeminiLiveConfig(), allow_external=False)
        setup_payload = client.build_setup_payload()
        setup_bytes = len(json.dumps(setup_payload, ensure_ascii=False).encode("utf-8"))
        tools_bytes = len(
            json.dumps(setup_payload["setup"]["tools"][0]["functionDeclarations"], ensure_ascii=False).encode("utf-8")
        )
        self.assertLess(len(prompt.encode("utf-8")), 7200)
        self.assertLessEqual(setup_bytes, 16384, f"Live setup exceeded 16384B budget: {setup_bytes}B")
        self.assertLessEqual(tools_bytes, 9000, f"Live tools exceeded 9000B budget: {tools_bytes}B")

        # 2) On a 2560x1368 high-DPI math exam window:
        #    - E1 live vision stream keeps compact 768px / quality 58
        #    - On-demand look_at_screen upgrades to high-res >= 1920px / quality >= 85
        self.assertEqual(sf.DEFAULT_LIVE_VISION_MAX_WIDTH, 768)
        self.assertEqual(sf.DEFAULT_LIVE_VISION_JPEG_QUALITY, 58)
        self.assertGreaterEqual(sf.DEFAULT_LOOK_AT_SCREEN_MAX_WIDTH, 1920)
        self.assertGreaterEqual(sf.DEFAULT_LOOK_AT_SCREEN_JPEG_QUALITY, 85)

        exam_win = {
            "hwnd": 91265,
            "title": "2026 高一数学试卷.pdf - Microsoft Edge",
            "class_name": "Chrome_WidgetWin_1",
            "process_name": "msedge.exe",
            "pid": 21265,
            "rect": (0, 0, 2560, 1368),
            "visible": True,
            "minimized": False,
            "cloaked": False,
        }
        exam_img = _make_ui_scene(7, size=(2560, 1368))
        env = SyntheticDesktopEnv()
        env.windows = [dict(PARASITE_WIN), dict(exam_win)]
        env.image = exam_img

        clock = FakeClock(800.0)
        sv, stream, sent, _allowed = self._make_stream(env, clock=clock, poll_interval_s=5.0)
        self.assertGreaterEqual(sv.max_width, 1920)
        self.assertGreaterEqual(sv.jpeg_quality, 85)

        # Direct ScreenVisionManager default capture(trigger="tool_look_at_screen") uses 1920px / q>=85
        cap_direct = sv.capture(scope="window", dedupe=False, trigger="tool_look_at_screen")
        self.assertTrue(cap_direct["ok"], cap_direct)
        self.assertEqual(cap_direct["width"], 1920)
        with Image.open(io.BytesIO(cap_direct["jpeg_bytes"])) as im_hd:
            self.assertEqual(im_hd.width, 1920)

        # E1 stream still outputs 768px compact frames
        self.assertTrue(stream.start())
        try:
            _wait_until(lambda: stream._baseline_initialized, timeout_s=2.0)
            self.assertTrue(stream.notify_user_speech())
            _wait_until(lambda: len(sent) == 1, timeout_s=2.0)
            with Image.open(io.BytesIO(sent[0][0])) as im_e1:
                self.assertEqual(im_e1.width, 768)
        finally:
            stream.stop(reason="test_done")

        # Even if persisted legacy settings had 1536/75, Bridge _on_live_tool_call("look_at_screen")
        # explicitly enforces max_width >= 1920 & jpeg_quality >= 85!
        sv.max_width = 1536
        sv.jpeg_quality = 75
        seen_cap_kwargs: list[dict] = []
        orig_cap = sv.capture

        def _spy_cap(*a, **kw):
            seen_cap_kwargs.append(dict(kw))
            return orig_cap(*a, **kw)

        sv.capture = _spy_cap  # type: ignore[method-assign]
        wire_events: list[tuple[str, object]] = []

        class _CaptureLiveClient:
            def send_image_frame(self, jpg: bytes, mime_type: str = "image/jpeg", **_kw) -> bool:
                wire_events.append(("image", jpg))
                return True

            def send_tool_response(self, call_id: str, name: str, response: dict, **_kw) -> bool:
                wire_events.append(("tool_response", (call_id, name, response)))
                return True

        b = object.__new__(rb.VoiceCompanionBridge)
        b._shutdown = threading.Event()
        b.epoch = SimpleNamespace(lock=threading.Lock(), value=1)
        b._live_lock = threading.RLock()
        b.screen_vision = sv
        b._live_client = _CaptureLiveClient()
        b._append_session_log = lambda *a, **kw: None
        b._record_telemetry = lambda *a, **kw: None

        rb.VoiceCompanionBridge._on_live_tool_call(
            b,
            "call_item265_hd",
            sf.SCREEN_VISION_TOOL_NAME,
            {"scope": "window", "focus": "数学公式题干"},
        )
        self.assertEqual(len(seen_cap_kwargs), 1)
        self.assertGreaterEqual(int(seen_cap_kwargs[0].get("max_width") or 0), 1920)
        self.assertGreaterEqual(int(seen_cap_kwargs[0].get("jpeg_quality") or 0), 85)
        self.assertEqual([ev[0] for ev in wire_events], ["image", "tool_response"])
        with Image.open(io.BytesIO(wire_events[0][1])) as im_wire:
            self.assertEqual(im_wire.width, 1920)
        resp_payload = wire_events[1][1][2]
        self.assertTrue(resp_payload["ok"])
        self.assertEqual(resp_payload["width"], 1920)


if __name__ == "__main__":
    unittest.main(verbosity=2)
