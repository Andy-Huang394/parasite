"""D0: python -B tests/verify_gui_metrics.py [--bench --repeats 20]. No native mode."""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
from time import perf_counter_ns
from types import ModuleType
import unittest
from unittest.mock import Mock, patch

from PIL import Image
from verify_gui_first_round import COMPLEX, SIMPLE, Reply, Scenario, gui
from verify_gui_latency import Probe, make_manager, screen_frames
from desktop_actions import DesktopActionManager, NullBlockedDesktopExecutor
from latency_profiler import GuiTaskMetrics, gui_percentiles, summarize_gui_tasks
import mic_winmm


# Ground truth is in physical pixels, independent of the returned model coordinates.
TARGETS = {'Settings': (440, 280, 520, 360), 'Theme': (1400, 920, 1480, 1000)}


class TimedDesktop(DesktopActionManager):
    def __init__(self, probe):
        executor = NullBlockedDesktopExecutor()
        executor.click_at = probe.click_at
        super().__init__(executor=executor)
        self.probe = probe
        self.retry_target = None

    def desktop_act(self, steps, **kwargs):
        self.probe.mark('dispatch')
        self.probe.row.dispatches_after_stop += int('stop' in self.probe.times)
        self.probe.routes.extend(bool(s.get('uia_resolved')) for s in steps)
        return super().desktop_act(steps, **kwargs)

    def desktop_click(self, x, y, **kwargs):
        p = self.probe
        started = perf_counter_ns()
        try:
            if self.retry_target == (x, y):
                p.row.action_retries += 1
            if p.case == 'stale' and not p.row.step_ms:
                result = dict(ok=False, stale_target=True, error_code='stale_target')
            else:
                result = super().desktop_click(x, y, **kwargs)
            self.retry_target = None if result.get('ok') else (x, y)
            return result
        finally:
            p.row.step_ms.append((perf_counter_ns() - started) / 1e6)
            if p.case == 'stop' and p.complex and 'stop' not in p.times:
                p.stop()


class TaskProbe(Probe):
    root, rect = 42, (0, 0, 1920, 1280)
    default_scope = 'window'
    image = Image.linear_gradient('L').resize((1920, 1280)).convert('RGB')

    def __init__(self, complex_task, route, batch, case):
        self.complex, self.route, self.batch, self.case = complex_task, route, batch, case
        self.times, self.routes, self.feedback_ns = {}, [], None
        self.wires = self.state = 0
        self.observed = None
        self.manager = make_manager(self, self, uia_locator=self.locate, profile_requests=True)
        self.manager.desktop_actions = TimedDesktop(self)

    @property
    def row(self):
        return self.manager._task_metrics

    def capture(self, **kwargs):
        frame = super().capture(**kwargs)
        if self.row.clicks:
            # Only a subsequent observation can verify the independent board state.
            self.observed = self.state == 1 + self.complex
        return frame

    def locate(self, target, *, hwnd):
        if self.route == 'fallback':
            return dict(ok=False, error_code='uia_not_unique')
        return dict(ok=True, hwnd=hwnd, rect=TARGETS[target['name']])

    def click_at(self, x, y, **kwargs):
        # An actual synthetic input, not a planned step or a desktop_act return.
        self.row.after_stop += int('stop' in self.times)
        name = 'Settings' if self.state == 0 else 'Theme'
        l, t, r, b = TARGETS[name]
        hit = self.state < 2 and l <= x < r and t <= y < b
        self.row.clicks.append(hit)
        if hit:
            self.state += 1
        return {'ok': True}  # Even a misclick can be successfully delivered.

    def stop(self):
        self.mark('stop')
        self.manager.emergency_stop()
        self.manager.desktop_actions.emergency_stop()

    def commands(self):
        steps, lines = [], []
        for name, pos in [('Settings', 250), ('Theme', 750)][:1 + self.complex]:
            if self.case == 'miss' or self.route == 'uia':
                pos = 111  # UIA must actually replace the visual fallback.
            step = dict(action='click', x_norm=pos, y_norm=pos)
            line = f'click {pos} {pos}'
            if self.route != 'visual':
                step['uia_target'] = dict(name=name)
                line += ' @uia ' + json.dumps(step['uia_target'])
            steps.append(step)
            lines.append(line + '\n')
        return json.dumps(dict(status='continue', steps=steps)) if self.batch else ''.join(lines)

    def post(self, endpoint, **kwargs):
        self.wires += 1
        if self.case == 'retry' and self.wires == 1:
            reply = Reply(b'thinkingConfig unsupported')
            reply.status = 400
            return None, reply, reply.close
        if self.case == 'stop' and not self.complex:
            self.stop()
        if self.case == 'failed':
            text = 'failed unavailable\n'
        elif self.row.clicks:
            text = 'done ok\n'
        else:
            text = self.commands()
            if self.case == 'unknown':
                text += 'done ok\n'  # same stream, no post-action observation
        event = {'candidates': [{'content': {'parts': [{'text': text}]}}]}
        # Cumulative snapshots, including a duplicated prompt count.
        usage = dict(promptTokenCount=10, candidatesTokenCount=3, totalTokenCount=13)
        event['usageMetadata'] = usage
        events = [{'usageMetadata': {'promptTokenCount': 10}}, event]
        reply = Reply(b''.join(b'data: ' + json.dumps(e).encode() + b'\n' for e in events))
        return None, reply, reply.close

    def sample(self, source='text'):
        from relay_bridge import VoiceCompanionBridge
        with patch.object(gui, 'open_abortable_http', self.post):
            self.drive(VoiceCompanionBridge, source, COMPLEX if self.complex else SIMPLE)
        snap = self.manager.snapshot()
        status, stats = snap['last_status'], snap['stats']
        t, row = self.times, self.row
        assert stats['runs'] == 1 and len(row.requests) == self.wires
        assert t['feedback'] <= t['operate_desktop_accepted'] <= t['capture'] <= t['idle']
        row.feedback_ms = (t['feedback'] - t['input']) / 1e6
        if 'dispatch' in t:
            row.dispatch_ms = (t['dispatch'] - t['input']) / 1e6
        if 'stop' in t:
            row.interrupt_ms = (t['idle'] - t['stop']) / 1e6
        row.reported_done = status == 'done'
        if status in ('emergency_stopped', 'paused_by_user', 'failed'):
            row.verified = False
        elif row.reported_done:
            row.verified = self.observed
        expected = 1 + self.complex
        if self.case == 'stop':
            assert status in ('emergency_stopped', 'paused_by_user'), status
            assert row.interrupt_ms is not None and not row.after_stop and not row.dispatches_after_stop
            expected = int(self.complex)
        elif self.case == 'failed':
            assert status == 'failed'
            expected = 0
        else:
            assert row.reported_done, (status, self.wires, len(row.step_ms))
            assert row.verified is {'unknown': None, 'miss': False}.get(self.case, True)
        assert len(row.clicks) == expected and len(row.step_ms) == expected + (self.case == 'stale')
        assert (row.dispatch_ms is not None) == bool(expected)
        assert len(self.routes) >= len(row.step_ms)
        assert all(hit == (self.route == 'uia') for hit in self.routes)
        assert stats['uia_locator_hits'] >= expected * (self.route == 'uia')
        assert stats['uia_locator_fallbacks'] >= expected * (self.route == 'fallback')
        assert row.request_retries == (self.case == 'retry')
        return row


@contextmanager
def isolated():
    if not __debug__:
        raise RuntimeError('assertions required')
    with tempfile.TemporaryDirectory(dir=Path.cwd()) as folder:
        env = dict.fromkeys(('USERPROFILE', 'HOME', 'APPDATA', 'LOCALAPPDATA', 'ORCA_RELAY_DIR'), folder)
        env.update(PARASITE_GUI_PRIMARY_MODEL='', PARASITE_GUI_FALLBACK_MODEL='')
        with (patch.dict(os.environ, env), patch.object(tempfile, 'tempdir', folder),
              patch.object(mic_winmm, '_WINMM_BLOCKED', True),
              patch.dict(sys.modules, {'numpy': ModuleType('numpy'), 'smart_turn': Mock()}),
              patch.object(gui.subprocess, 'Popen', side_effect=AssertionError('process')) as popen,
              patch.object(socket.socket, 'connect', side_effect=AssertionError('socket')) as connect,
              patch.object(screen_frames, 'enumerate_windows_z_order_win32', side_effect=AssertionError('windows')) as windows,
              patch.object(screen_frames, '_default_pillow_grabber', side_effect=AssertionError('grab')) as grab):
            yield
            for blocked in (popen, connect, windows, grab):
                blocked.assert_not_called()
            assert not any(mic_winmm.get_winmm_call_counts().values())
            print('WinMM=0 process=0 connect=0 windows=0 desktop_grab=0')


class MetricsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(isolated())

    def test_denominators_and_missing_events(self):
        self.assertEqual(gui_percentiles([None]), dict(n=0, p50=None, p95=None))
        self.assertEqual(gui_percentiles(range(20)), dict(n=20, p50=9.5, p95=18))
        r = summarize_gui_tasks([GuiTaskMetrics(clicks=[None], dispatch_ms=0, after_stop=1)])
        self.assertEqual((r['unknown'], r['unknown_clicks'], r['after_stop']), (1, 1, 1))
        self.assertEqual((r['completion_rate'], r['misclick_rate'], r['dispatch_ms']['n']), (0, None, 1))
        self.assertIsNone(r['tokens']['total']['sum'])

    def test_done_is_not_proof(self):
        rows = [TaskProbe(False, 'visual', False, case).sample() for case in ('ok', 'miss', 'unknown', 'failed')]
        r = summarize_gui_tasks(rows)
        self.assertEqual((r['tasks'], r['dispatched'], r['reported_done']), (4, 3, 3))
        self.assertEqual((r['verified'], r['failed'], r['unknown'], r['completion_rate']), (1, 2, 1, .25))
        self.assertEqual((r['hits'], r['misses'], r['misclick_rate']), (2, 1, 1/3))

    def test_retry_is_not_verification_round(self):
        a = TaskProbe(False, 'fallback', False, 'retry').sample()
        b = TaskProbe(False, 'uia', True, 'stale').sample()
        r = summarize_gui_tasks([a, b])
        self.assertEqual((r['requests'], r['request_retries'], r['action_retries']), (6, 1, 1))
        self.assertEqual(r['tokens']['total'], dict(known_requests=5, sum=65))
        self.assertEqual((r['step_ms']['n'], r['clicks']), (3, 2))

    def test_no_replay_and_stop(self):
        for batch in (False, True):
            for case in ('ok', 'stop'):
                TaskProbe(True, 'uia', batch, case).sample('transcript')
                TaskProbe(False, 'visual', batch, case).sample()

    def test_request_window_and_no_payload_retention(self):
        s = Scenario()
        self.assertTrue(s.run(SIMPLE)['ok'])
        self.assertIsNone(s.manager._task_metrics)
        s.manager._profile_requests = True
        self.assertTrue(s.run(SIMPLE, (503, 'busy'), 'click 10 20\n', 'done ok\n')['ok'])
        row = s.manager._task_metrics
        self.assertEqual((row.requests, row.request_retries), ([{}, {}, {}], 1))
        self.assertTrue(s.run(SIMPLE, 'done ok\n')['ok'])
        self.assertEqual(s.manager._task_metrics.requests, [{}])
        self.assertNotIn(SIMPLE, repr(row))
        self.assertNotIn('mock-frame', repr(row))

    def test_openai_cumulative_and_unread_tail(self):
        for api in ('responses', 'chat_completions'):
            s = Scenario(api)
            s.manager._profile_requests = True
            usage = {'response': {'usage': {'input_tokens': 5, 'output_tokens': 0}}} if api == 'responses' else {
                'usage': {'prompt_tokens': 5, 'completion_tokens': 0}}
            terminal = {'type': 'response.output_text.delta', 'delta': 'done ok\n'} if api == 'responses' else {
                'choices': [{'delta': {'content': 'done ok\n'}}]}
            events = [usage, usage, terminal, {'usage': {'total_tokens': 999}}]
            reply = Reply(b''.join(b'data: ' + json.dumps(e).encode() + b'\n' for e in events))
            s.post = lambda *a, **kw: (None, reply, reply.close)
            self.assertTrue(s.run(SIMPLE)['ok'])
            self.assertEqual(s.manager._task_metrics.requests, [dict(input=5, output=0)])


def bench(repeats):
    groups = {}
    for i in range(-1, repeats):
        for complex_task in (False, True):
            for route in ('uia', 'visual', 'fallback'):
                for case in ('ok', 'stop'):
                    p = TaskProbe(complex_task, route, bool(i % 2), case)
                    row = p.sample()
                    if i >= 0:
                        key = ('complex' if complex_task else 'simple') + '/' + route + '/' + case
                        groups.setdefault(key, []).append(row)
    groups['controls'] = [TaskProbe(False, 'visual', False, case).sample()
                          for case in ('miss', 'unknown', 'failed', 'retry', 'stale')]
    for key, rows in groups.items():
        print(key, json.dumps(summarize_gui_tasks(rows)))

    # Interleaved B2 in-memory microbenchmark, avoiding JPEG and thread startup noise.
    s = Scenario()
    timings = {False: [], True: []}
    for i in range(-20, 1000):
        for enabled in (i % 2 == 1, i % 2 == 0):
            s.manager._profile_requests = enabled
            s.manager._task_metrics = None
            start = perf_counter_ns()
            result = s.run(SIMPLE)
            elapsed = (perf_counter_ns() - start) / 1e6
            assert result['ok'] and len(s.requests) == 2 and len(s.calls) == 1
            if i >= 0:
                timings[enabled].append(elapsed)
    print('profile_requests_ms', json.dumps({str(k): gui_percentiles(v) for k, v in timings.items()}))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bench', action='store_true')
    parser.add_argument('--repeats', type=int, default=20, choices=range(2, 101, 2), metavar='EVEN')
    args = parser.parse_args()
    if args.bench:
        with isolated():
            bench(args.repeats)
    else:
        unittest.main(argv=[sys.argv[0]], verbosity=2)
