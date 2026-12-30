"""D6. Run only through the D1 offline guard. No live provider or native input."""
import gc
import json
from pathlib import Path
import sys
import threading
import time
import tracemalloc
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw

from verify_gui_metrics import isolated, gui_percentiles
from verify_gui_action_guard import Fixture, CLICK, RISK, DONE, batch, gui, da
import screen_frames as sf
from visual_memory import Grant, IsolatedWindowSource, VisualMemory


WINDOW = dict(hwnd=42, pid=2345, rect=(100, 100, 900, 500), process_name='board.exe',
              class_name='BoardWindow', title='Board', visible=True, maximized=False,
              minimized=False, cloaked=False, is_tool_window=False, ex_style=0)
REGIONS = ((268, 168, 332, 232), (660, 280, 788, 408))
BASE = Image.new('RGB', (800, 400), 'black')
TOAST = BASE.copy()
ImageDraw.Draw(TOAST).text((564, 184), 'notice 77', fill='white')


class Source(IsolatedWindowSource):
    def __init__(self):
        self.count = 0
        self.grant = Grant(42, 1, REGIONS, True, True)
        self.live = True
        self.issued = False
        self.image = BASE

    def __call__(self, bbox, **kw):
        self.count += 1
        assert bbox == WINDOW['rect']
        return self.image

    def claim(self, meta, point):
        if self.issued:
            return None
        self.issued = True
        return self.grant

    def valid(self, grant, image=None):
        return self.live and grant is self.grant


def fixture():
    f = Fixture(batch(CLICK), DONE)
    source = Source()
    screen = sf.ScreenVisionManager(grabber=source, window_provider=lambda: [WINDOW], self_pid=123)
    f.ga.screen_vision = screen
    f.dc._get_last_capture_meta = screen.get_last_capture_meta
    f.dc._wait_for_screen_settle = screen.wait_for_screen_settle
    return f, screen, source


def setup(f, screen):
    task = f.ga.admit_goal().task
    task.frame = screen.capture(trigger='gui_agent', grid_overlay=False)['capture_meta']
    return task


class Offline(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(isolated())
        cls.enterClassContext(patch.object(gui, 'open_abortable_http', side_effect=AssertionError('transport')))


class MemoryTests(Offline):
    def setUp(self):
        self.f, self.s, self.source = fixture()
        self.m = self.s.memory
        self.addCleanup(self.m.end)

    def start(self):
        self.task = setup(self.f, self.s)
        return self.m.begin(self.task, (300, 200))

    def test_desktop_crop_has_no_grant_and_no_observer(self):
        grab = Mock(return_value=BASE)
        s = sf.ScreenVisionManager(grabber=grab, window_provider=lambda: [WINDOW])
        with patch.object(threading, 'Timer') as timer:
            task = setup(self.f, s)
            self.assertIsNone(s.memory.begin(task, (300, 200)))
            self.assertFalse(s.memory.available)
            self.assertIsNone(s.memory.observer())
            timer.assert_not_called()
            grab.assert_called_once()
        self.assertFalse(sf.ScreenVisionManager().memory.available)

    def test_requires_proven_grant(self):
        for grant in (None, {'confirmed': True}, Grant(42, 1, REGIONS, False, True),
                      Grant(42, 1, REGIONS, True, False), Grant(43, 1, REGIONS, True, True),
                      Grant(42, 1, REGIONS[::-1], True, True), Grant(42, 1, (REGIONS[0], WINDOW['rect']), True, True)):
            self.source.grant, self.source.issued = grant, False
            self.assertIsNone(self.start(), grant)
            self.assertIsNone(self.m._versions)
        self.source.grant, self.source.issued = Grant(42, 1, REGIONS, True, True), False
        with patch.object(threading.Timer, 'start', side_effect=RuntimeError('timer')):
            self.assertIsNone(self.start())
            self.assertIsNone(self.m.ticket)

    def test_json_and_stream_use_existing_polls_recover_transient_only_locally(self):
        for plan in (batch(CLICK), 'click 250 250\n'):
            f, screen, source = fixture()
            f.replies[0] = plan
            m = screen.memory
            observed = []
            def settle(**kw):
                ticket = m.ticket
                for image in (TOAST, BASE):
                    source.image = image
                    res = screen.wait_for_screen_settle(**kw)
                    observed.append(time.perf_counter())
                if ticket:
                    # Consume the views during the action; revocation releases them.
                    samples = [m.tiles_at(ticket, t) for t in observed]
                    observed.extend([(len(tiles), tiles[(560, 180, 624, 244)] == img.crop((560, 180, 624, 244)).tobytes())
                                     for tiles, img in zip(samples, (TOAST, BASE))])
                    observed.append(samples[0][(560, 180, 624, 244)])
                return res
            f.dc._wait_for_screen_settle = settle
            res = f.run()
            self.assertTrue(res['ok'], res)
            self.assertEqual(observed[2:4], [(5, True), (5, True)], res)
            with self.assertRaises(ValueError):
                observed[4].tobytes()
            self.assertTrue(res['result_unknown'])
            self.assertFalse(res['auto_retry'])
            self.assertIsNone(m.ticket)
            self.assertEqual((f.requests, source.count, f.inputs), (2, 4, ['click_at']))
            self.assertEqual(res['effect_status'], 'UNKNOWN')
            self.assertNotIn('notice 77', json.dumps(res))
            self.assertEqual(screen.snapshot()['frames_sent'], 0)

    def test_window_generation_takeover_and_end(self):
        for reason in ('focus', 'generation', 'takeover', 'revoke', 'screen', 'replace', 'stop'):
            f, screen, source = fixture()
            task = setup(f, screen)
            m = screen.memory
            ticket = m.begin(task, (300, 200))
            self.assertIsNotNone(ticket)
            if reason == 'focus': f.hwnd += 1
            if reason == 'generation': source.grant = Grant(42, 2, REGIONS, True, True)
            if reason == 'takeover': f.taken = True
            if reason == 'revoke': screen.update_settings(screen_vision_enabled=False)
            if reason == 'screen': source.live = False
            if reason == 'replace': screen.capture()
            if reason == 'stop': f.ga.emergency_stop()
            self.assertIsNone(m.tiles_at(ticket, time.perf_counter()))
            self.assertFalse(m.observe(ticket, task.frame, TOAST))
            self.assertIsNone(m._versions)

    def test_late_grant_revoke_no_refill(self):
        task = setup(self.f, self.s)
        entered, release = threading.Event(), threading.Event()
        def late(*args):
            entered.set()
            release.wait(2)
            return self.source.grant
        self.source.claim = late
        thread = threading.Thread(target=self.m.begin, args=(task, (300, 200)))
        thread.start()
        self.assertTrue(entered.wait(2))
        self.s.update_settings(screen_vision_enabled=False)
        self.s.update_settings(screen_vision_enabled=True)
        release.set()
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertIsNone(self.m._versions)

    def test_stop_during_settle_capture(self):
        entered, release = threading.Event(), threading.Event()
        def settle(**kw):
            entered.set()
            release.wait(2)
            return self.s.wait_for_screen_settle(**kw)
        self.f.dc._wait_for_screen_settle = settle
        result = []
        thread = threading.Thread(target=lambda: result.append(self.f.run()))
        thread.start()
        self.assertTrue(entered.wait(2))
        self.assertIsNotNone(self.m.ticket)
        self.f.dc.emergency_stop()
        self.assertIsNone(self.m.ticket)
        release.set()
        thread.join(2)
        self.assertFalse(result[0]['ok'])
        self.assertEqual(self.source.count, 1)
        self.assertEqual(self.f.inputs, ['click_at'])
        self.assertIsNone(self.m._versions)

    def test_active_expiry(self):
        ticket = self.start()
        self.assertIsNotNone(ticket)
        timer = self.m._timer
        self.assertLessEqual(timer.interval, 5)
        self.assertGreater(timer.interval, 4)
        timer.join(5.5)
        self.assertIsNone(self.m._versions)
        self.assertIsNone(self.m.tiles_at(ticket, time.perf_counter()))
        self.assertFalse(self.m.observe(ticket, self.task.frame, TOAST))

    def test_dedupe_does_not_renew_ttl_and_shutdown_blocks_observer(self):
        task = setup(self.f, self.s)
        deduped = self.s.capture(trigger='gui_agent', dedupe=True, grid_overlay=False)
        self.assertTrue(deduped['ok'] and deduped['deduped'])
        self.assertIsNone(self.m.begin(task, (300, 200)))
        self.assertIsNone(self.m.ticket)

        # Shutdown after begin must keep the local ticket guard so settle aborts instead of unguarded grab.
        self.source.issued = False
        f, screen, source = fixture()
        task2 = setup(f, screen)
        ticket = screen.memory.begin(task2, (300, 200))
        self.assertIsNotNone(ticket)
        before_grabs = source.count
        screen.memory.end(shutdown=True)
        self.assertFalse(screen.memory.available)
        obs = screen.memory.observer()
        self.assertIsNotNone(obs)
        settle = screen.wait_for_screen_settle()
        self.assertEqual((settle['ok'], settle['error_code'], source.count), (False, 'observation_revoked', before_grabs))
        screen.memory.finish()
        self.assertIsNone(screen.memory.observer())

    def test_budget_cap_max_8_tiles_and_memory_release(self):
        # Two full 128x128 regions -> 8 tiles (max allowed), 59 full updates = 472 = CAPACITY.
        max_regions = ((236, 136, 364, 264), (660, 280, 788, 408))
        self.source.grant = Grant(42, 1, max_regions, True, True)
        light = Image.new('RGB', BASE.size, 'white')
        task = setup(self.f, self.s)
        gc.collect()
        tracemalloc.start()
        try:
            baseline, _ = tracemalloc.get_traced_memory()
            ticket = self.m.begin(task, (300, 200))
            self.assertIsNotNone(ticket)
            self.assertEqual(len(self.m._boxes), 8)
            for i in range(self.m.CAPACITY // 8 - 1):
                self.assertTrue(self.m.observe(ticket, task.frame, BASE if i % 2 else light))
            self.assertEqual(len(self.m._versions), self.m.CAPACITY)
            restored = self.m.tiles_at(ticket, time.perf_counter())
            self.assertEqual(len(restored), 8)
            live, peak = tracemalloc.get_traced_memory()
            self.assertLess(peak - baseline, self.m.LIMIT)
            self.assertFalse(self.m.observe(ticket, task.frame, light if self.m._latest[next(iter(self.m._latest))][0] == 0 else BASE))
            peak = max(peak, tracemalloc.get_traced_memory()[1])
            self.assertLess(peak - baseline, self.m.LIMIT)
            self.assertIsNone(self.m.ticket)
            self.assertIsNone(self.m._versions)
            with self.assertRaises(ValueError):
                next(iter(restored.values())).tobytes()
            restored = None
            gc.collect()
            after_live, _ = tracemalloc.get_traced_memory()
            self.assertLess(after_live - baseline, 64 * 1024)
        finally:
            tracemalloc.stop()
            self.m.end()

    def test_concurrent_observe_tiles_at_and_end_race(self):
        ticket = self.start()
        self.assertIsNotNone(ticket)
        light = Image.new('RGB', BASE.size, 'white')
        errors = []
        views = []
        stop_evt = threading.Event()
        def writer():
            try:
                for i in range(40):
                    if not self.m.observe(ticket, self.task.frame, BASE if i % 2 else light):
                        break
            except Exception as exc:
                errors.append(exc)
        def reader():
            try:
                while not stop_evt.is_set():
                    res = self.m.tiles_at(ticket, time.perf_counter())
                    if res is None:
                        break
                    views.extend(res.values())
            except Exception as exc:
                errors.append(exc)
        t1 = threading.Thread(target=writer)
        t2 = threading.Thread(target=reader)
        t1.start(); t2.start()
        time.sleep(0.002)
        self.m.end()
        stop_evt.set()
        t1.join(2); t2.join(2)
        self.assertFalse(errors, errors)
        self.assertIsNone(self.m.ticket)
        self.assertIsNone(self.m._versions)
        for v in views:
            with self.assertRaises(ValueError):
                v.tobytes()

    def test_real_ws_handler_private_response_and_close(self):
        self.s = sf.ScreenVisionManager(grabber=Mock(return_value=BASE), window_provider=lambda: [WINDOW])
        self.m, self.grab, self.capture = self.s.memory, self.s._grabber, self.s.capture
        # No server startup, event loop, audio, sockets, user paths or chat/desktop objects.
        with patch.dict(sys.modules, {'relay_bridge': Mock(), 'aiohttp': Mock(), 'numpy': Mock()}):
            import server
            host = object.__new__(server.CompanionServer)
            host._clients_lock, host._clients = threading.Lock(), set()
            host._capture_ws, host.actual_port = None, 12345
            host.bridge = SimpleNamespace(screen_vision=self.s, _shutdown=threading.Event())
            async def snapshot():
                return {'type': 'init'}
            host._snapshot = snapshot
            request = SimpleNamespace(host='127.0.0.1:12345', headers={})
            data = []
            def cmd(op, seq, **kw):
                obj = dict(type='visual_memory', op=op, seq=seq, confirmed=op=='enable')
                obj.update(kw)
                return SimpleNamespace(type=server.WSMsgType.TEXT, data=json.dumps(obj))
            class Socket:
                async def prepare(self, request): pass
                async def send_str(self, text): data.append(json.loads(text))
                async def __aiter__(sock):
                    yield cmd('enable', 1, confirmed=False)
                    yield cmd('enable', 2, source='tool')
                    yield cmd('enable', 3)
                    self.capture()
                    yield cmd('status', 4)
                    yield cmd('ask', 5, action='click')
                    yield cmd('ask', 6)
                    yield cmd('clear', 7)
                    yield cmd('ask', 6)
                    yield cmd('ask', 8)
                    self.capture()
            server.web.WebSocketResponse.side_effect = lambda **kw: Socket()
            for origin in (None, 'http://' + request.host):
                request.headers['Origin'] = origin
                data.clear()
                with self.assertRaises(StopIteration):
                    host._handle_ws(request).send(None)
                self.assertIsNone(self.m._versions)
                if not origin:
                    self.assertEqual(data, [{'type': 'init'}])
            self.assertEqual([d['seq'] for d in data[1:]], [3, 4, 6, 7, 8])
            self.assertEqual([d['seq'] for d in data if 'answer' in d], [])
            self.assertTrue(all(not d['enabled'] and not d['count'] for d in data[1:]))
            self.assertFalse(any('Calculator' in str(d) or 'jpeg' in str(d) for d in data))
            self.assertEqual(self.grab.call_count, 4)


class WinApi:
    """Only the existing Win32 window layout path, never an actual HWND."""
    def __init__(self):
        self.focus, self.tick, self.pid = 42, 1, 2345
        self.rect = WINDOW['rect']
        self.a, self.b, self.moves = 0, 0, 0
        self.primary, self.secondary, self.apply, self.read = 0, 1, True, True
        self.on_b = self.on_move = lambda: None

    def GetForegroundWindow(self): return self.focus
    def IsZoomed(self, hwnd): return False
    def IsIconic(self, hwnd): return False
    def IsWindowVisible(self, hwnd): return True
    def GetWindowThreadProcessId(self, hwnd, ptr):
        ptr._obj.value = self.pid
        return 1
    def MonitorFromWindow(self, hwnd, flags):
        self.a += 1
        return self.primary
    def MonitorFromRect(self, ptr, flags):
        self.b += 1
        self.on_b()
        return self.secondary
    def GetMonitorInfoW(self, monitor, ptr):
        ptr._obj.rcWork = da._RECT(0, 0, 1280, 720)
        return True
    def GetWindowRect(self, hwnd, ptr):
        rc = ptr._obj
        rc.left, rc.top, rc.right, rc.bottom = self.rect
        return self.read
    def SetWindowPos(self, hwnd, z, x, y, w, h, flags):
        self.moves += 1
        if self.apply:
            self.rect = x, y, x+w, y+h
        self.on_move()
        return True


class PolicyTests(Offline):
    def desktop(self):
        api = WinApi()
        self.enterContext(patch.object(da, '_user32', api))
        f = Fixture()
        ex = object.__new__(da.Win32DesktopExecutor)
        ex.list_windows = lambda _: [dict(WINDOW, pid=api.pid, rect=api.rect)]
        ex.get_foreground_window = lambda **kw: ex.list_windows('')[0]
        ex.get_cursor_pos = lambda: (10, 10)
        ex.get_last_input_tick = lambda: api.tick
        ex.is_user_input_active = lambda: (False, '')
        f.dc._executor = ex
        f.ga._enable_fast_path = True
        return api, f

    def test_only_local_condition_classifies(self):
        for plan in (dict(status='done', effect_status='SUCCESS'), dict(status='failed', effect_status='FAILED')):
            f = Fixture(batch(dict(CLICK, fallback='center', effect_status='SUCCESS')), plan)
            self.assertEqual(f.run()['effect_status'], 'UNKNOWN')
            self.assertEqual(f.inputs, ['click_at'])
        f = Fixture(batch(RISK))
        self.assertTrue(f.run()['requires_confirmation'])
        self.assertFalse(f.inputs)
        for receipt in ({'changed': True}, {'changed': False}, {'settled': True},
                        {'ok': False, 'error_code': 'timeout'}, {'message': 'SUCCESS'}):
            self.assertEqual(da.effect_status(receipt), 'UNKNOWN')

    def test_success_failure_pending_unknown(self):
        for primary, secondary, apply, read, expected, moves in (
                (1, 1, True, True, 'SUCCESS', 1), (0, 1, True, True, 'SUCCESS', 1),
                (0, 0, True, True, 'FAILED', 0), (1, 1, False, True, 'PENDING', 1),
                (0, 1, False, True, 'PENDING', 1), (1, 1, True, False, 'UNKNOWN', 1)):
            api, f = self.desktop()
            api.primary, api.secondary, api.apply, api.read = primary, secondary, apply, read
            result = f.run('把当前窗口居中')
            self.assertEqual(result.get('effect_status'), expected, result)
            self.assertEqual((api.a, api.b, api.moves, f.requests), (1, int(not primary), moves, 0))
            if not primary and expected == 'SUCCESS':
                self.assertEqual(result['evidence'][0]['primary_effect'], 'FAILED')

    def test_policy_denies_untrusted_or_nonforeground(self):
        for goal in ('把Board窗口居中', '把当前窗口移到左半屏'):
            api, f = self.desktop()
            result = f.run(goal)
            self.assertFalse(result['ok'], result)
            self.assertEqual((api.a, api.b, api.moves), (1, 0, 0))
        api, f = self.desktop()
        f.ga._enable_fast_path = False
        f.replies.append(batch(dict(action='window_action', window_action='center', allow_center_alternative=True)))
        result = f.run()
        self.assertFalse(result['ok'], result)
        self.assertEqual((api.a, api.b, api.moves), (1, 0, 0))

    def test_races_never_dispatch_or_replay(self):
        for change in ('pid', 'focus', 'tick', 'takeover', 'disable', 'timeout', 'stop', 'geometry'):
            api, f = self.desktop()
            def interrupt():
                if change == 'pid': api.pid += 1
                if change == 'focus': api.focus += 1
                if change == 'tick': api.tick += 1
                if change == 'takeover': f.taken = True
                if change == 'disable':
                    f.dc.update_settings(desktop_control_enabled=False)
                    f.dc.update_settings(desktop_control_enabled=True)
                if change == 'timeout': f.dc.current_task.deadline = time.monotonic()-1
                if change == 'stop': f.ga.emergency_stop()
                if change == 'geometry': api.rect = (200, 200, 900, 500)
            api.on_b = interrupt
            res = f.run('把当前窗口居中')
            self.assertFalse(res['ok'], (change, res))
            self.assertEqual((api.a, api.b, api.moves), (1, 1, 0))
            self.assertEqual(res['effect_status'], 'UNKNOWN' if change == 'timeout' else 'STALE', (change, res))

    def test_partial_ambiguous_no_replay(self):
        api, f = self.desktop()
        api.primary = 1
        def partial(): raise TypeError('after input')
        api.on_move = partial
        self.assertEqual(f.run('把当前窗口居中')['effect_status'], 'UNKNOWN')
        self.assertEqual((api.a, api.b, api.moves), (1, 0, 1))
        api, f = self.desktop()
        api.ShowWindow = Mock()
        api.PostMessageW = Mock()
        res = f.run('最小化当前窗口')
        self.assertEqual(res['effect_status'], 'PENDING', res)
        api.PostMessageW.assert_not_called()
        api.ShowWindow.assert_called_once()

    def test_settle_timeout_is_unknown_not_stale_and_no_auto_retry(self):
        f, screen, source = fixture()
        f.dc._wait_for_screen_settle = lambda **kw: {'ok': True, 'settled': False, 'timed_out': True, 'polls': 4}
        res = f.run()
        # Settle timeout on an animated page does not falsely abort the visual loop,
        # while D6 still reports effect_status=UNKNOWN, no auto_retry, no duplicate click, and clears memory ticket.
        self.assertTrue(res['ok'], res)
        self.assertEqual(res['effect_status'], 'UNKNOWN', res)
        self.assertTrue(res['result_unknown'])
        self.assertFalse(res['auto_retry'])
        self.assertEqual(f.inputs, ['click_at'])
        self.assertIsNone(screen.memory.ticket)

    def test_monitor_from_rect_failure_with_concurrent_stop_is_stale(self):
        api, f = self.desktop()
        api.primary, api.secondary = 0, 0
        api.on_b = lambda: f.ga.emergency_stop()
        res = f.run('把当前窗口居中')
        self.assertFalse(res['ok'], res)
        self.assertEqual(res['effect_status'], 'STALE', res)
        self.assertEqual((api.a, api.b, api.moves), (1, 1, 0))


def bench():
    f, screen, source = fixture()
    task = setup(f, screen)
    m = screen.memory
    light = Image.new('RGB', BASE.size, 'white')
    tracemalloc.start()
    try:
        ticket = m.begin(task, (300, 200))
        assert ticket
        for i in range(m.CAPACITY // 5 - 1):
            assert m.observe(ticket, task.frame, BASE if i % 2 else light)
        count = len(m._versions)
        live, peak = tracemalloc.get_traced_memory()
        assert not m.observe(ticket, task.frame, light if m._latest[next(iter(m._latest))][0] == 0 else BASE)
        peak = max(peak, tracemalloc.get_traced_memory()[1])
        assert m.ticket is None and peak < m.LIMIT
        print('versions', count, 'cap', m.CAPACITY, 'live', live, 'peak', peak, 'budget', m.LIMIT)
    finally:
        tracemalloc.stop()
        m.end()
    # Worst-case 8-tile (two 128x128 regions) peak and post-clear release check.
    f8, screen8, source8 = fixture()
    source8.grant = Grant(42, 1, ((236, 136, 364, 264), (660, 280, 788, 408)), True, True)
    task8 = setup(f8, screen8)
    m8 = screen8.memory
    gc.collect()
    tracemalloc.start()
    try:
        base8, _ = tracemalloc.get_traced_memory()
        ticket8 = m8.begin(task8, (300, 200))
        assert ticket8
        for i in range(m8.CAPACITY // 8 - 1):
            assert m8.observe(ticket8, task8.frame, BASE if i % 2 else light)
        count8 = len(m8._versions)
        assert m8.tiles_at(ticket8, time.perf_counter())
        live8, peak8 = tracemalloc.get_traced_memory()
        assert not m8.observe(ticket8, task8.frame, light if m8._latest[next(iter(m8._latest))][0] == 0 else BASE)
        peak8 = max(peak8, tracemalloc.get_traced_memory()[1])
        gc.collect()
        after8, _ = tracemalloc.get_traced_memory()
        assert m8.ticket is None and peak8 - base8 < m8.LIMIT
        print('max8_versions', count8, 'cap', m8.CAPACITY, 'live', live8 - base8, 'peak', peak8 - base8, 'after_clear', after8 - base8, 'budget', m8.LIMIT)
    finally:
        tracemalloc.stop()
        m8.end()
    times = {'tile_update': [], 'reconstruct': [], 'json_act_off': [], 'json_act_on': []}
    for i in range(330):
        if not m.ticket:
            source.issued = False
            task = setup(f, screen)
            ticket = m.begin(task, (300, 200))
        start = time.perf_counter_ns()
        ok = m.observe(ticket, task.frame, BASE if i % 2 else light)
        mid = time.perf_counter_ns()
        if not ok:
            continue
        restored = m.tiles_at(ticket, time.perf_counter())
        end = time.perf_counter_ns()
        assert restored
        if i >= 30:
            times['tile_update'].append((mid-start)/1e6)
            times['reconstruct'].append((end-mid)/1e6)
    m.end()
    for i in range(130):
        for on in (i%2, 1-i%2):
            f, screen, source = fixture()
            if not on:
                screen._grabber = lambda *a, **kw: BASE
                screen.memory = VisualMemory(screen, None)
            start = time.perf_counter_ns()
            result = f.run()
            elapsed = time.perf_counter_ns()-start
            assert result['ok'] and f.inputs == ['click_at'] and f.requests == 2
            if on: assert source.issued
            if i >= 10:
                times['json_act_on' if on else 'json_act_off'].append(elapsed / 1e6)
    print({k: gui_percentiles(v) for k, v in times.items()})


if __name__ == '__main__':
    if '--bench' in sys.argv:
        with isolated(): bench()
    else:
        unittest.main(verbosity=2)
