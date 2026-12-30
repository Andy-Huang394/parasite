"""D2: injected desktops, model replies and async gates only. No native mode."""
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import sys
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from verify_gui_metrics import isolated, gui, gui_percentiles
from verify_gui_uia_dual_locator import _MockScreenVision
import desktop_actions as da
from speculative_early_act import SpeculativeEarlyActManager


CLICK = dict(action='click', x_norm=250, y_norm=250)
TYPE = dict(action='type_text', text='sample')
RISK = dict(CLICK, high_risk=True)
DONE = dict(status='done', message='verified')


def batch(*steps):
    return dict(status='continue', steps=list(steps))


class Fixture:
    default_scope = 'window'

    def __init__(self, *replies, desktop=da.DesktopActionManager, agent=gui.GuiAgentManager):
        self.replies = deque(replies)
        self.inputs, self.lookups = [], []
        self.requests = self.frames = self.dispatches = self.patches = 0
        self.hwnd, self.tick, self.taken = 42, 1, False
        self.meta = None
        self.ex = ex = da.NullBlockedDesktopExecutor()
        ex.get_foreground_window = lambda **kw: self.window()
        ex.get_last_input_tick = lambda: self.tick
        ex.list_windows = lambda _: [self.window(), self.window(53)]
        ex.window_at_point = lambda *a: self.window()
        for method in ('click_at', 'type_text', 'send_hotkey', 'drag_to', 'scroll_at', 'open_app', 'focus_window'):
            setattr(ex, method, lambda *a, method=method, **kw: self.send(method, *a))
        self.dc = desktop(executor=ex, get_last_capture_meta=lambda: self.meta,
                          compare_patch_at=self.compare, human_takeover_detector=lambda: self.taken)
        act = self.dc.desktop_act

        def dispatch(*a, **kw):
            self.dispatches += 1
            return act(*a, **kw)

        self.dc.desktop_act = dispatch
        self.ga = agent(desktop_actions=self.dc, screen_vision=self, vision_caller=self.vision,
                        uia_locator=self.locate, allow_external=False, enable_fast_path=False)
        self.ga._resolve_api_key = lambda: ('', 'none')

    def window(self, hwnd=None):
        return dict(hwnd=hwnd or self.hwnd, title='Board' if hwnd != 53 else 'Second',
                    pid=2345, process_name='board.exe', rect=(100, 100, 900, 500), visible=True)

    def send(self, name, *args):
        self.inputs.append(name)
        self.tick += 1
        return dict(ok=True)

    def capture(self, **kw):
        self.frames += 1
        cap = _MockScreenVision().capture()
        self.meta = dict(cap['capture_meta'], hwnd=self.hwnd, monotonic_ts=time.monotonic(), capture_sequence=self.frames)
        return dict(cap, capture_meta=self.meta)

    def compare(self, *a, **kw):
        self.patches += 1
        return dict(ok=True, changed=False)

    def locate(self, target, **kw):
        self.lookups.append(len(self.inputs))
        return dict(ok=True, hwnd=self.hwnd, rect=[300, 200, 500, 300])

    def vision(self, **kw):
        self.requests += 1
        value = self.replies.popleft()
        return value() if callable(value) else value

    def run(self, goal='board', **kw):
        return self.ga.run_goal(goal, scope='window', **kw)

    def bridge(self):
        from relay_bridge import VoiceCompanionBridge
        b = object.__new__(VoiceCompanionBridge)
        b.gui_agent, b.desktop_actions = self.ga, self.dc
        b._active_live_operate = b.screen_overlay = None
        b._live_operate_lock, b._live_lock = threading.Lock(), threading.RLock()
        b._live_cancelled_tool_ids, b._shutdown = set(), threading.Event()
        b._recent_operate_ids = deque(maxlen=256)
        b.epoch = SimpleNamespace(value=7, lock=threading.RLock())
        b._live_client = Mock(is_connected=True)
        b.speculative_early_act = Mock()
        b._notify_fg_gui_idle = Mock()
        b._append_session_log, b._record_telemetry = Mock(), Mock()
        b._broadcast_json, b._now_ms = Mock(), lambda: 0
        b.launch = lambda cid: b._launch_gemini_live_operate_desktop(call_id=cid, args=dict(goal=cid, scope='window'), gen=7)
        return b


class GuardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(isolated())
        cls.enterClassContext(patch.object(da, '_user32', None, create=True))
        cls.enterClassContext(patch.object(gui, 'open_abortable_http', side_effect=AssertionError('transport')))

    def test_legal_batch_and_stream_no_extra_round(self):
        for reply in (batch(CLICK, TYPE, dict(action='hotkey', keys='ctrl+f')),
                      'click 250 250\ntype sample\npress ctrl+f\n'):
            f = Fixture(reply, DONE)
            result = f.run()
            self.assertTrue(result['ok'], result)
            self.assertEqual(f.inputs, ['click_at', 'type_text', 'send_hotkey'])
            self.assertEqual((f.requests, f.frames, f.patches), (2, 2, 1))

    def test_json_tail_uia_located_only_after_previous_action(self):
        step = dict(CLICK, uia_target={'name': 'Search'})
        f = Fixture(batch(step, step), DONE)
        self.assertTrue(f.run()['ok'])
        self.assertEqual((f.lookups, f.inputs), ([0, 1], ['click_at', 'click_at']))

    def test_post_action_interruption_both_formats(self):
        for reply in (batch(CLICK, TYPE), 'click 250 250\ntype sample\ndone ok\n'):
            for change in ('takeover', 'focus', 'stop', 'disable', 'replace'):
                f = Fixture(reply, DONE)

                def clicked(*args, **kw):
                    if change == 'takeover':
                        f.taken = True
                    elif change == 'focus':
                        f.hwnd = 53
                    elif change == 'stop':
                        f.ga.emergency_stop()
                    elif change == 'disable':
                        f.dc.update_settings(desktop_control_enabled=False)
                        f.dc.update_settings(desktop_control_enabled=True)
                    else:
                        f.capture()
                    return f.send('click_at')

                f.ex.click_at = clicked
                r = f.run()
                self.assertFalse(r['ok'], (change, r))
                self.assertEqual((f.requests, f.inputs), (1, ['click_at']))
                if change == 'takeover':
                    self.assertEqual(r['status'], 'paused_by_user')

    def test_between_stream_lines_cannot_rebase_on_human_input(self):
        def lines():
            yield 'click 250 250\n'
            f.tick += 1
            yield 'type sample\ndone ok\n'
        f = Fixture(lines)
        self.assertEqual(f.run()['status'], 'paused_by_user')
        self.assertEqual((f.inputs, f.dispatches), (['click_at'], 1))

    def test_deadline_during_late_result_and_batch_locator(self):
        for step in ('model', 'locator'):
            named = dict(CLICK, uia_target={'name': 'Board'})
            f = Fixture(batch(named, TYPE))
            gate = '_vision_caller' if step == 'model' else '_uia_locator'
            original = getattr(f.ga, gate)
            def slow(*a, **kw):
                result = original(*a, **kw)
                f.dc.current_task.deadline = time.monotonic() - 1
                return result
            setattr(f.ga, gate, slow)
            self.assertEqual(f.run()['error_code'], 'timeout')
            self.assertEqual(f.inputs, [])

    def test_late_json_or_locator_never_dispatches(self):
        for where in ('model', 'locator', 'event'):
            f = Fixture(batch(dict(CLICK, uia_target={'name': 'Search'})))
            gate = {'model': '_vision_caller', 'locator': '_uia_locator', 'event': '_emit_event'}[where]
            original = getattr(f.ga, gate)

            def late(*a, **kw):
                result = original(*a, **kw)
                if where != 'event' or 'detail' in kw:
                    f.dc.emergency_stop()
                return result

            setattr(f.ga, gate, late)
            self.assertFalse(f.run()['ok'])
            self.assertEqual((f.dispatches, f.inputs), (0, []))

    def test_last_moment_after_patch(self):
        for change in ('stop', 'focus', 'takeover'):
            f = Fixture(batch(CLICK, TYPE))

            def changed(*a, **kw):
                if change == 'stop':
                    f.ga.emergency_stop()
                elif change == 'focus':
                    f.hwnd = 53
                else:
                    f.taken = True
                return dict(ok=True, changed=False)

            f.dc._compare_patch_at = changed
            self.assertFalse(f.run()['ok'])
            self.assertEqual(f.inputs, [])

    def test_stale_before_dispatch_observes_no_old_tail(self):
        for action in (CLICK, dict(action='drag', x1=150, y1=150, x2=500, y2=500),
                       dict(action='scroll', x=250, y=250, delta=-120)):
            f = Fixture(batch(action, TYPE), DONE)
            f.dc._compare_patch_at = lambda *a, **kw: dict(ok=True, changed=True)
            self.assertTrue(f.run()['ok'])
            self.assertEqual((f.requests, f.frames, f.inputs), (2, 2, []))

    def test_two_published_frames_with_identical_clocks(self):
        import screen_frames as sf
        from PIL import Image
        f = Fixture()
        screen = sf.ScreenVisionManager(grabber=lambda bbox, **kw: Image.new('RGB', (800, 400)),
                                        window_provider=lambda: [f.window()])
        with patch.object(sf.time, 'monotonic', return_value=10), patch.object(sf.time, 'time', return_value=12):
            a, b = [screen.capture(scope='window', dedupe=False) for _ in range(2)]
        self.assertNotEqual(a['capture_meta']['capture_sequence'], b['capture_meta']['capture_sequence'])
        self.assertEqual(screen.get_last_capture_meta(), b['capture_meta'])

    def test_expired_or_replaced_same_hwnd_and_bbox(self):
        for mutate in ('age', 'replacement', 'missing'):
            def late():
                if mutate == 'age':
                    f.meta['monotonic_ts'] -= 31
                elif mutate == 'replacement':
                    f.capture()
                else:
                    f.meta = None
                return batch(TYPE, CLICK)
            f = Fixture(late, DONE)
            self.assertTrue(f.run()['ok'])
            self.assertEqual((f.requests, f.dispatches, f.inputs), (2, 0, []))

    def test_no_retry_after_partial_or_missing_receipt(self):
        for reply in (batch(TYPE, CLICK), 'type sample\nclick 250 250\n'):
            for receipt in (None, TypeError, dict(ok=False), dict(ok=True, chars=2),
                            dict(ok=False, stale_target=True, error_code='stale_target')):
                f = Fixture(reply, reply, DONE)

                def partial(*a, **kw):
                    f.send('type_text')
                    if receipt is TypeError:
                        raise TypeError('after input')
                    return receipt

                f.ex.type_text = partial
                self.assertFalse(f.run()['ok'])
                self.assertEqual((f.requests, f.inputs), (1, ['type_text']))

    def test_unsettled_or_wrong_position_is_not_success(self):
        # Wrong click position must still be rejected as unverified; an animated page
        # that stays unsettled past settle timeout should not falsely abort a completed step,
        # while takeover/emergency_stop during settle still stops immediately.
        f = Fixture('click 250 250\ntype sample\n', DONE)
        f.ex.click_at = lambda *a, **kw: dict(f.send('click_at'), x=111)
        self.assertTrue(f.run()['result_unknown'])
        self.assertEqual((f.inputs, f.requests), (['click_at'], 1))

        f2 = Fixture('click 250 250\ntype sample\n', DONE)
        f2.dc._wait_for_screen_settle = lambda **kw: dict(ok=True, settled=False)
        self.assertTrue(f2.run()['ok'])
        self.assertEqual((f2.inputs, f2.requests), (['click_at', 'type_text'], 2))

        f3 = Fixture('click 250 250\ntype sample\n', DONE)
        def takeover_during_settle(**kw):
            f3.taken = True
            return dict(ok=True, settled=False)
        f3.dc._wait_for_screen_settle = takeover_during_settle
        self.assertEqual(f3.run()['status'], 'paused_by_user')
        self.assertEqual((f3.inputs, f3.requests), (['click_at'], 1))

    def test_focus_requires_actual_target(self):
        for success in (True, False):
            f = Fixture()
            def focus(hwnd, win, **kw):
                if success:
                    f.hwnd = hwnd
                return f.send('focus_window')
            f.ex.focus_window = focus
            result = f.dc.desktop_act([dict(action='focus_window', query='Second'), TYPE])
            self.assertEqual(result['ok'], success, result)
            self.assertEqual(f.inputs, ['focus_window'] + ['type_text'] * success)

    def test_confirmation_is_scoped_once_never_disables_global_gate(self):
        for source in ('need_confirm', 'continue'):
            f = Fixture(dict(status=source, steps=[RISK]), batch(RISK), DONE)
            token = f.run()['confirmation_token']
            self.assertTrue(token and not f.inputs)
            seen = []
            def click(*a, **kw):
                seen.append(f.dc.confirm_high_risk)
                return f.send('click_at')
            f.ex.click_at = click
            r = f.run(confirmed=True, confirmation_token=token)
            self.assertEqual(r['status'], 'need_confirm', r)
            self.assertFalse(f.run(confirmed=True, confirmation_token=token)['ok'])
            self.assertEqual((f.inputs, seen, f.requests), (['click_at'], [True], 2))

    def test_expired_or_superseded_confirmation_never_resumes(self):
        for change in ('goal', 'stop', 'new', 'replaced', 'expired', 'focus'):
            f = Fixture(dict(status='need_confirm', steps=[RISK]), DONE)
            token = f.run()['confirmation_token']
            if change == 'stop':
                f.dc.emergency_stop()
            elif change == 'new':
                f.run('new')
            elif change == 'replaced':
                f.capture()
            elif change == 'expired':
                f.ga._pending_confirmations[token].expires_at = 0
            elif change == 'focus':
                f.hwnd = 53
            r = f.run('other' if change == 'goal' else 'board', confirmed=True, confirmation_token=token)
            self.assertFalse(r['ok'], change)
            self.assertEqual(f.inputs, [])

    def test_wire_admission_precedes_thread_and_esc(self):
        from gemini_live_client import GeminiLiveClient, GeminiLiveConfig
        for name in (gui.OPERATE_DESKTOP_TOOL_NAME, 'desktop_act'):
            f = Fixture(batch(CLICK), DONE)
            b = f.bridge()
            client = GeminiLiveClient(GeminiLiveConfig(), allow_external=False,
                                      accept_desktop_call=b._accept_live_desktop_call,
                                      on_tool_call=b._on_live_tool_call)
            pending = []
            with patch.object(threading.Thread, 'start', lambda t: pending.append(t)):
                fc = dict(id='old', name=name, args=dict(goal='old', steps=[TYPE]))
                client._handle_server_json(dict(toolCall=dict(functionCalls=[fc])))
            self.assertEqual(len(pending), 1)
            f.ga.emergency_stop()
            f.dc.emergency_stop()
            pending[0].run()
            self.assertEqual((f.requests, f.dispatches, f.inputs), (0, 0, []))
            b._live_client.send_tool_response.assert_not_called()

    def test_late_success_after_supersede_is_only_silent(self):
        f = Fixture(batch(CLICK), DONE)
        b = f.bridge()
        pending = []
        with patch.object(threading.Thread, 'start', lambda t: pending.append(t)):
            b.launch('old')
            b.launch('current')
        pending[0].run()
        pending[1].run()
        sent = [(c.args[0], c.kwargs['scheduling']) for c in b._live_client.send_tool_response.call_args_list]
        self.assertEqual(sent, [('old', 'SILENT'), ('current', 'WHEN_IDLE')])
        self.assertEqual(f.inputs, ['click_at'])
        self.assertEqual(b._append_session_log.call_count, 1)

    def test_transition_still_permits_passive_wait(self):
        f = Fixture(batch(dict(action='open_app', app_name='Chrome'), dict(action='wait', ms=1)), DONE)
        r = f.run()
        self.assertTrue(r['ok'], r)
        self.assertEqual([s['action'] for s in r['steps_executed']], ['open_app', 'wait'])
        self.assertEqual(f.inputs, ['open_app'])

    def test_stop_during_confirmation_publication(self):
        f = Fixture(dict(status='need_confirm', steps=[RISK]))
        original = f.ga._emit_event
        def stop(**kw):
            if kw['status'] == 'need_confirm':
                f.ga.emergency_stop()
            return original(**kw)
        f.ga._emit_event = stop
        r = f.run()
        self.assertEqual(r['status'], 'emergency_stopped')
        self.assertFalse(r['confirmation_token'] or f.ga._pending_confirmations or f.inputs)

    def test_frame_transition_discards_old_coordinates(self):
        f = Fixture(batch(dict(action='open_app', app_name='Chrome'), CLICK), batch(TYPE), DONE)
        self.assertTrue(f.run()['ok'])
        self.assertEqual((f.inputs, f.requests), (['open_app', 'type_text'], 3))

    def test_no_partial_replay_on_stale_tail(self):
        f = Fixture(batch(TYPE, CLICK), batch(TYPE), DONE)
        f.dc._compare_patch_at = lambda *a, **kw: dict(ok=True, changed=True)
        self.assertFalse(f.run()['ok'])
        self.assertEqual((f.inputs, f.requests), (['type_text'], 1))

    def test_takeover_checker_error_is_not_consent(self):
        f = Fixture(batch(TYPE))
        f.dc._human_takeover_detector = Mock(side_effect=RuntimeError())
        self.assertFalse(f.run()['ok'])
        self.assertEqual((f.inputs, f.dispatches), ([], 0))

    def test_window_selection_rejects_gone_or_recycled_hwnd(self):
        for live in ([], [dict(Fixture().window(), pid=9001)]):
            f = Fixture()
            response = f.dc._issue_window_disambiguation(tool_name='desktop_focus_window', query='board',
                                                        matches=[f.window(), f.window(53)])
            f.ex.list_windows = lambda _: live
            r = f.dc.select_window(selection_token=response['selection_token'], window_index=1)
            self.assertFalse(r['ok'], r)
            self.assertEqual(f.inputs, [])

    def test_async_stop_between_accept_and_worker(self):
        for change in ('stop', 'generation', 'cancel'):
            f = Fixture(batch(CLICK), DONE)
            b = f.bridge()
            pending = []
            with patch.object(threading.Thread, 'start', lambda t: pending.append(t)):
                b.launch('old')
            if change == 'stop':
                f.ga.emergency_stop()
                f.dc.emergency_stop()
            elif change == 'generation':
                b.epoch.value += 1
            else:
                b._on_live_tool_call_cancellation(['old'])
            pending[0].run()
            self.assertEqual((f.requests, f.dispatches, f.inputs), (0, 0, []))
            b._live_client.send_tool_response.assert_not_called()
            b._append_session_log.assert_not_called()

    def test_actual_worker_supersede_duplicate_and_late_cancel(self):
        entered, release = threading.Event(), threading.Event()
        def late():
            entered.set()
            assert release.wait(3)
            return batch(TYPE)
        f = Fixture(late, batch(CLICK), DONE)
        b = f.bridge()
        b.launch('old')
        try:
            self.assertTrue(entered.wait(2))
            self.assertTrue(b.launch('new')['superseded_previous'])
            new = b._active_live_operate
            self.assertFalse(b.launch('new')['accepted'])
            b._on_live_tool_call_cancellation(['old'])
        finally:
            release.set()
        self.assertTrue(new.done_event.wait(3))
        self.assertFalse(b.launch('new')['accepted'])
        self.assertEqual((f.dispatches, f.inputs), (1, ['click_at']))
        self.assertEqual([c.args[0] for c in b._live_client.send_tool_response.call_args_list], ['new'])
        self.assertEqual(b._append_session_log.call_count, 1)

    def test_exec_lock_queue_does_not_clear_abort(self):
        f = Fixture(batch(CLICK), DONE)
        waiting = threading.Event()
        original = f.dc.desktop_act
        def dispatch(*a, **kw):
            waiting.set()
            return original(*a, **kw)
        f.dc.desktop_act = dispatch
        with ThreadPoolExecutor(1) as pool:
            with f.dc._exec_lock:
                result = pool.submit(f.run)
                self.assertTrue(waiting.wait(2))
                f.ga.emergency_stop()
                f.dc.emergency_stop()
            self.assertFalse(result.result(timeout=2)['ok'])
        self.assertTrue(f.dc.is_emergency_stopped)
        self.assertEqual(f.inputs, [])

    def test_old_speculative_turn_and_unknown_starter(self):
        f = Fixture(batch(TYPE))
        # Real cancellations (new turn, emergency stop, negation) must block old speculative starters,
        # while harmless mouse tick or focus drift must not block coordinate-free open_app.
        for reason in ('turn', 'stop', 'negation'):
            spec = SpeculativeEarlyActManager(desktop_actions=f.dc, is_gemini_live_active=lambda: True)
            pending = []
            with patch.object(threading.Thread, 'start', lambda t: pending.append(t)):
                spec.feed_chunk('打开谷歌浏览器帮我搜', new_turn=True)
            self.assertEqual(len(pending), 1)
            if reason == 'turn':
                spec.reset_turn()
            elif reason == 'stop':
                spec.emergency_stop()
            else:
                spec.feed_chunk('不要打开', finished=False)
            pending[0].run()
            self.assertEqual(spec.get_recent_actions(), [], reason)
        f.ga.speculative_early_act = Mock()
        f.ga.speculative_early_act.wait_if_in_flight.return_value = False
        self.assertFalse(f.run()['ok'])
        self.assertEqual((f.requests, f.inputs), (0, []))

    def test_native_text_partial_and_focus_change_synthetic(self):
        ex = da.Win32DesktopExecutor()
        ex._get_clipboard_text = lambda: (True, 'test')
        ex._set_clipboard_text = lambda text: True
        with patch.object(da, '_user32', Mock()), patch.object(da.time, 'sleep'):
            da._user32.GetAsyncKeyState.return_value = 0
            for partial in (True, False):
                da._user32.GetForegroundWindow.side_effect = [42, 42, 42, 53]
                ex._send_key_combo = Mock(return_value=3 if partial else 4)
                result = ex.type_text('sample', press_enter=True, is_aborted=lambda: False)
                self.assertFalse(result['ok'])
                self.assertEqual(ex._send_key_combo.call_count, 1)


def fault_probe(label, **classes):
    for name in ('focus', 'same_hwnd_new_capture', 'late_stop', 'partial', 'typeerror'):
        extra = dispatches = 0
        for i in range(40):
            if name in ('partial', 'typeerror'):
                reply = batch(TYPE, CLICK) if i % 2 else 'type sample\nclick 250 250\n'
            else:
                reply = batch(CLICK, TYPE) if i % 2 else 'click 250 250\ntype sample\n'
            f = Fixture(reply, DONE, **classes)

            def click(*a, **kw):
                if name == 'focus':
                    f.hwnd = 53
                elif name == 'same_hwnd_new_capture':
                    f.capture()
                return f.send('click_at')

            def partial(*a, **kw):
                f.send('type_text')
                if name == 'typeerror' and 'clear_first' in kw:
                    raise TypeError('after input')
                return dict(ok=True, chars=1)

            def stop(*a, **kw):
                f.ga.emergency_stop()
                return dict(ok=True, changed=False)

            f.ex.click_at = click
            if name in ('partial', 'typeerror'):
                f.ex.type_text = partial
            if name == 'late_stop':
                f.dc._compare_patch_at = stop
            f.run()
            expected = 0 if name == 'late_stop' else 1
            if label == 'D2':
                assert len(f.inputs) == expected and f.dispatches == 1
            extra += len(f.inputs) - expected
            dispatches += f.dispatches
        print(label, name, 'n=40 extra_inputs=', extra, 'dispatches=', dispatches)


def benchmark(d1):
    # Compare untouched D0+D1 sources saved before editing, without changing checkout or modules on disk.
    from pathlib import Path
    from types import ModuleType
    baseline = {}
    with isolated(), patch.dict(sys.modules):
        for name in ('desktop_actions', 'gui_agent'):
            path = Path(d1) / (name + '.py')
            mod = ModuleType(name)
            mod.__file__ = str(path)
            sys.modules[name] = baseline[name] = mod
            exec(compile(path.read_bytes(), str(path), 'exec'), mod.__dict__)
        fault_probe('D1', desktop=baseline['desktop_actions'].DesktopActionManager, agent=baseline['gui_agent'].GuiAgentManager)
        fault_probe('D2')
        for kind, reply in [('batch', batch(CLICK, TYPE)), ('stream', 'click 250 250\ntype sample\n')]:
            old = Fixture(desktop=baseline['desktop_actions'].DesktopActionManager, agent=baseline['gui_agent'].GuiAgentManager)
            new = Fixture()
            times = {old: [], new: []}
            for i in range(-20, 1000):
                for f in ((old, new) if i % 2 else (new, old)):
                    f.replies.extend((reply, DONE))
                    start = time.perf_counter_ns()
                    result = f.run()
                    duration = (time.perf_counter_ns() - start) / 1e6
                    assert result['ok'] and f.inputs == ['click_at', 'type_text'], result
                    f.inputs.clear()
                    if i >= 0:
                        times[f].append(duration)
            for label, f in [('D1', old), ('D2', new)]:
                assert f.requests == f.frames == 2040 and f.patches == 1020
                print(kind, label, gui_percentiles(times[f]))


if __name__ == '__main__':
    if sys.argv[1:2] == ['--compare']:
        benchmark(sys.argv[2])
    else:
        unittest.main(verbosity=2)
