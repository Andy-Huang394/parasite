"""B4: python -B tests/verify_gui_latency.py [--native [--baseline] [--wait-ms 350]]

Synthetic Live text/final transcript -> accepted event -> in-memory JPEG and Gemini
SSE -> actual desktop_act stub entry. Cold = fresh UIA process, NOT app launch.
No sockets, ASR, playback or desktop input. Only query our own offscreen root.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import json
import math
import os
from pathlib import Path
import statistics
import sys
import tempfile
import threading
import time
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from PIL import Image
from verify_gui_first_round import CLICK, COMPLEX, FAST, SIMPLE, Scenario, URL, gui
from verify_gui_uia_native import windows
import screen_frames


def make_manager(s, screen, **kwargs):
    agent = gui.GuiAgentManager(desktop_actions=s, screen_vision=screen, base_url=URL,
                                allow_external=False, on_event=s.feedback, **kwargs)
    agent._resolve_api_key = lambda: ('', 'none')
    agent._resolve_openai_api_key = lambda **kw: ('', 'none')
    return agent


class ResponseTests(unittest.TestCase):
    def setUp(self):
        self.s = Scenario()
        self.screen = self.s.manager.screen_vision
        self.s.manager = make_manager(self.s, self.screen, enable_uia_overlap=True)
        self.enterContext(patch.object(gui.os, 'name', 'nt'))
        self.spawn = self.enterContext(patch.object(gui.subprocess, 'Popen'))
        self.worker = self.enterContext(patch.object(gui, '_uia_worker', gui._UiaWorker()))
        self.addCleanup(self.worker.close)
        self.proc = self.spawn.return_value
        self.proc.poll.return_value = None
        self.closed = threading.Event()
        self.proc.stdin.close.side_effect = self.closed.set

    def test_overlap_but_no_selector_before_reply(self):
        requested, started = threading.Event(), threading.Event()
        post = self.s.post

        def launch(*a, **kw):
            started.set()
            if not requested.wait(1):
                raise RuntimeError('request blocked by Popen')
            return self.proc

        def request(*a, **kw):
            self.assertTrue(started.wait(1))
            self.proc.stdin.write.assert_not_called()
            requested.set()
            return post(*a, **kw)

        def read(size):
            req = json.loads(self.proc.stdin.write.call_args.args[0])
            time.sleep(.01)
            return json.dumps(dict(ok=True, hwnd=42, rect=[300, 200, 500, 300],
                                   request_id=req['request_id'])) + '\n'

        self.spawn.side_effect = launch
        self.proc.stdout.readline.side_effect = read
        self.s.post = request
        result = self.s.run(SIMPLE, CLICK + 'done ok\n')
        self.assertTrue(result['ok'], result)
        self.assertGreaterEqual(result['first_action_ms'], 9)
        self.assertEqual(len(self.s.calls), 1)
        self.assertTrue(self.s.calls[0][0]['uia_resolved'])
        self.spawn.assert_called_once()
        self.assertNotIn('设置', str(self.spawn.call_args))
        self.proc.stdin.write.assert_called_once()
        self.proc.kill.assert_not_called()

    def test_no_selector_reaps_without_query_or_duplicate(self):
        self.assertTrue(self.s.run(SIMPLE, 'click 10 20\ndone ok\n')['ok'])
        self.assertEqual(len(self.s.calls), 1)
        self.assertTrue(self.closed.wait(1))
        self.proc.stdin.write.assert_not_called()
        self.proc.kill.assert_called_once()
        self.proc.wait.assert_called_once()
        self.proc.stdout.close.assert_called_once()

    def test_stop_during_launch_does_not_wait_or_dispatch(self):
        stop_returned = threading.Event()
        post = self.s.post

        def launch(*a, **kw):
            if not stop_returned.wait(2):
                raise RuntimeError('stop hung on Popen')
            return self.proc

        def request(*a, **kw):
            self.s.manager.emergency_stop()
            return post(*a, **kw)

        self.spawn.side_effect = launch
        self.s.post = request
        try:
            result = self.s.run(SIMPLE, CLICK + 'done ok\n')
        finally:
            stop_returned.set()
        self.assertEqual(result['status'], 'emergency_stopped')
        self.assertEqual(self.s.calls, [])
        self.assertTrue(self.closed.wait(1))
        self.proc.stdin.write.assert_not_called()
        self.proc.wait.assert_called_once()

    def test_unrelated_disabled_injected_and_blocked_never_launch(self):
        for goal in (FAST, COMPLEX, '查看设置', '不要点击设置按钮', '点击删除按钮'):
            self.assertTrue(self.s.run(goal, 'done ok\n')['ok'])
        for config in (dict(enable_uia_overlap=False), dict(enable_uia_overlap=True, uia_locator=self.s.locate),
                       dict(enable_uia_overlap=True, vision_caller=lambda **kw: 'done ok\n')):
            self.s.manager = make_manager(self.s, self.screen, **config)
            self.assertTrue(self.s.run(SIMPLE, 'done ok\n')['ok'])
        self.s.manager = make_manager(self.s, self.screen, enable_uia_overlap=True)
        self.screen.capture = lambda **kw: dict(ok=False, blocked=True)
        self.assertFalse(self.s.run(SIMPLE)['ok'])
        self.spawn.assert_not_called()

    def test_only_the_blank_ruler_is_cached(self):
        grid = screen_frames._cached_grid
        grid.cache_clear()
        self.addCleanup(grid.cache_clear)
        for color in ('navy', 'orange'):
            img = Image.new('RGB', (640, 480), color)
            original = img.tobytes()
            with patch.object(screen_frames, '_cached_grid', screen_frames._build_grid):
                expected = screen_frames._encode_image_to_jpeg(img.convert('RGB'), grid_overlay=True)
            actual = screen_frames._encode_image_to_jpeg(img, grid_overlay=True)
            self.assertEqual(actual, expected)
            self.assertEqual(img.tobytes(), original)
            self.assertEqual(actual[3:], screen_frames.compute_frame_signature(img))
        self.assertEqual(grid.cache_info().hits, 1)
        self.assertEqual(grid.cache_info().maxsize, 1)


class Probe(Scenario):
    def capture(self, **kw):
        self.mark('capture')
        frame = screen_frames.capture_frame_detailed(
            scope='window', window_provider=lambda: [dict(hwnd=self.root, rect=self.rect, title='B4')],
            grabber=lambda *a, **k: self.image, dedupe=False, dedupe_state={},
            grid_overlay=kw['grid_overlay'], max_width=kw['max_width'], quality=kw['jpeg_quality'])
        self.mark('encoded')
        assert frame['capture_meta']['hwnd'] == self.root
        return frame

    def post(self, *args, **kwargs):
        self.mark('request')
        reply = super().post(*args, **kwargs)
        self.mark('wait')
        if self.wait_ms:
            time.sleep(self.wait_ms / 1000)
        self.mark('reply')
        return reply

    def query(self, target, hwnd):
        if hwnd != self.root or target != {'name': '中文唯一', 'control_type': 'button'}:
            raise AssertionError('unscoped UIA')
        self.mark('lookup')
        result = self.real_query(target, self.root)
        self.mark('located')
        return result

    def spawn(self, *args, **kwargs):
        self.mark('spawn')
        return self.popen(*args, **kwargs)

    def desktop_act(self, steps, **kwargs):
        self.mark('dispatch')
        return super().desktop_act(steps, **kwargs)

    def mark(self, name):
        self.times.setdefault(name, time.perf_counter_ns())

    def drive(self, bridge_cls, source, goal):
        """Shared B4/D0 input and async worker boundaries; callers inject transport."""
        done = threading.Event()
        bridge = object.__new__(bridge_cls)
        bridge._t0 = time.monotonic()
        noop = lambda *a, **kw: None
        bridge._live_operate_lock = bridge._live_lock = threading.RLock()
        bridge._active_live_operate = bridge.screen_overlay = None
        bridge._shutdown = threading.Event()
        bridge._live_cancelled_tool_ids = set()
        bridge._live_input_text, bridge._live_input_logged = '', False
        bridge.allow_chat, bridge.auto_send_on_release, bridge.chat_policy_revision = True, True, 1
        bridge.epoch = SimpleNamespace(lock=threading.RLock(), value=1, next=lambda: 1)
        bridge.thinking_filler = SimpleNamespace(cancel_warm=noop)
        bridge.speculative_early_act = SimpleNamespace(feed_partial=noop, reset_turn=noop)
        bridge._close_mic = bridge._clear_audio_queue_locked = bridge._cancel_aborts = noop
        bridge._maybe_apply_verbal_habit = bridge._append_session_log = bridge._abort_live_breeze_stream = noop
        bridge._emit_state = bridge._record_telemetry = noop
        bridge.is_gemini_live_mode = lambda: True
        bridge._emit_turn = lambda *a, **kw: self.mark('feedback')
        bridge._broadcast_json = lambda event: self.mark(event['type'])
        bridge.desktop_actions, bridge.gui_agent = self, self.manager

        def idle():
            self.mark('idle')
            done.set()

        bridge._notify_fg_gui_idle = idle

        def tool(text):
            bridge._on_live_tool_call('fixture', gui.OPERATE_DESKTOP_TOOL_NAME, {'goal': text, 'scope': 'window'})

        bridge._live_client = SimpleNamespace(connect=lambda: (True, ''), send_text_turn=tool, is_connected=False)
        self.mark('input')
        if source == 'text':
            bridge.submit_text_input(goal)
        else:
            bridge._on_live_input_transcription(goal, finished=True)
            tool(goal)
        assert done.wait(5)

    def measure(self, bridge_cls, source, phase):
        self.times, self.requests, self.feedback_ns, self.dispatch_ns = {}, [], None, None
        self.calls.clear()
        uia = phase in ('cold', 'warm')
        tag = ' @uia {"name":"中文唯一","control_type":"button"}' if uia else ''
        self.lines = iter([f'click 111 222{tag}\ndone ok\n'])
        before = gui._uia_worker._proc
        assert (before is not None) == (phase == 'warm')
        goal = '点击中文唯一按钮'
        if phase == 'visual':
            goal = '查看设置'
        with (patch.object(gui, 'open_abortable_http', self.post),
              patch.object(gui._uia_worker, 'query', self.query),
              patch.object(gui.subprocess, 'Popen', self.spawn)):
            self.drive(bridge_cls, source, goal)
        [[step]] = self.calls
        assert bool(step.get('uia_resolved')) == uia and len(self.requests) == 1
        if phase != 'cold':
            assert gui._uia_worker._proc is before
        t = self.times
        assert ('spawn' in t) == (phase == 'cold')
        if phase == 'cold':
            assert t['encoded'] <= t['spawn'] <= t['located']
            if self.manager._enable_uia_overlap and self.wait_ms >= 100:
                assert t['spawn'] < t['reply']
            elif not self.manager._enable_uia_overlap:
                assert t['spawn'] >= t['lookup']
        assert t['reply'] <= t.get('lookup', t['dispatch']) <= t['dispatch']
        assert t['feedback'] <= t['operate_desktop_accepted'] <= t['capture'] < t['dispatch']

        def ms(end, start='input'):
            return (t[end] - t[start]) / 1e6

        return dict(feedback=ms('feedback'), accepted=ms('operate_desktop_accepted'),
                    jpeg=ms('encoded', 'capture'), pack=ms('request', 'encoded'), request=ms('request'),
                    fake_wait=ms('reply', 'wait'), uia=ms('located', 'lookup') if uia else 0,
                    spawn_to_hit=ms('located', 'spawn') if phase == 'cold' else 0,
                    dispatch=ms('dispatch'))


def run(bridge_cls, root, bbox, args):
    probe = Probe()
    probe.root, probe.rect, probe.wait_ms = root, bbox, args.wait_ms
    probe.image = Image.linear_gradient('L').resize((1920, 1280)).convert('RGB')
    probe.manager = make_manager(probe, probe, enable_uia_overlap=not args.baseline)
    probe.real_query, probe.popen = gui._uia_worker.query, gui.subprocess.Popen
    rows = {}
    for _ in range(args.repeats):
        for source in ('text', 'transcript'):
            try:
                for phase in ('cold', 'warm', 'warm'):
                    row = probe.measure(bridge_cls, source, phase)
                    rows.setdefault((source, phase), []).append(row)
            finally:
                proc = gui._uia_worker._proc
                gui._uia_worker.close()
                assert proc is None or (proc.poll() is not None and proc.stdin.closed and proc.stdout.closed)
            rows.setdefault((source, 'visual'), []).append(probe.measure(bridge_cls, source, 'visual'))
    print(f'UIA process cold/warm; baseline={args.baseline}; injected wait={args.wait_ms}ms; median/nearest-rank p95 (ms)')
    for (source, phase), samples in rows.items():
        print(source, phase, f'n={len(samples)}', end=' ')
        for key in samples[0]:
            values = sorted(s[key] for s in samples)
            print(f'{key}={statistics.median(values):.3f}/{values[math.ceil(.95*len(values))-1]:.3f}', end=' ')
        print()


if __name__ == '__main__':
    if len(sys.argv) == 1:
        unittest.main(verbosity=2)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--native', required=True, action='store_true')
    parser.add_argument('--baseline', action='store_true', help='replay serial spawn, second RGB copy and fresh grid')
    parser.add_argument('--repeats', type=int, default=20, metavar='N', choices=range(1, 101))
    parser.add_argument('--wait-ms', type=int, default=0, metavar='MS', choices=range(501))
    args = parser.parse_args()
    if sys.platform != 'win32' or not __debug__:
        parser.error('requires Windows and assertions')
    with tempfile.TemporaryDirectory(dir=Path.cwd()) as folder, patch.dict(os.environ, LOCALAPPDATA=folder,
            ORCA_RELAY_DIR=folder), patch.object(tempfile, 'tempdir', folder), patch.dict(sys.modules, {
                'numpy': ModuleType('numpy'), 'smart_turn': Mock()}):
        from relay_bridge import VoiceCompanionBridge
        with windows() as (roots, buttons, rects, pump), ThreadPoolExecutor(1) as pool, ExitStack() as stack:
            if args.baseline:
                # Reproduce the pre-B4 successful path in this checkout without reverting user edits.
                encode = screen_frames._encode_image_to_jpeg
                stack.enter_context(patch.object(screen_frames, '_cached_grid', screen_frames._build_grid))
                stack.enter_context(patch.object(screen_frames, '_encode_image_to_jpeg',
                                                 lambda image, **kw: encode(image.convert('RGB'), **kw)))
            job = pool.submit(run, VoiceCompanionBridge, roots[0], rects[roots[0]], args)
            while not job.done():
                pump()
                time.sleep(.003)
            job.result()
