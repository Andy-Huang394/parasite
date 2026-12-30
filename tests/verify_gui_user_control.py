"""D5 synthetic-only checks. See docs/d5-user-control.md for the isolation wrapper."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
from pathlib import Path
import sys
import threading
import time
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from verify_gui_action_guard import CLICK, DONE, TYPE, RISK, Fixture, batch, da, gui, gui_percentiles, isolated
from verify_gui_first_round import URL, Reply
from gemini_live_client import GeminiLiveClient, GeminiLiveConfig
from speculative_early_act import SpeculativeEarlyActManager


class Pointer:
    """Use production click/scroll/drag code with no actual Win32 calls or audio."""
    def __init__(self, mod=da):
        self.mod = mod
        self.ex = object.__new__(mod.Win32DesktopExecutor)
        self.ex.get_cursor_pos = lambda: self.pos
        self.ex.get_last_input_tick = lambda: self.tick
        self.ex._send_mouse_flags = self.send
        self.reset()

    def reset(self, when='', event='move', timed=False):
        self.when, self.event, self.timed = when, event, timed
        self.pos, self.tick, self.held = (17, 23), 1, False
        self.ops, self.after, self.releases = [], [], 0
        self.start, self.abort = 0, False

    def GetAsyncKeyState(self, vk):
        return 0x8000 if self.held and vk == self.mod._VK_LBUTTON else 0

    def SetCursorPos(self, x, y):
        self.pos = (x, y)
        self.record('move')
        self.trigger('readback')
        return True

    def record(self, name):
        self.ops.append(name)
        if self.start:
            if name == 'release':
                self.releases += 1
            else:
                self.after.append(name)

    def send(self, flags, **kw):
        self.tick += 1
        self.held = flags == [self.mod._MOUSEEVENTF_LEFTDOWN]
        self.record('down' if self.held else 'release' if flags == [self.mod._MOUSEEVENTF_LEFTUP] else 'send')
        return len(flags)

    def trigger(self, where):
        if self.start or self.when != where:
            return
        self.start = time.perf_counter_ns()
        if self.event == 'stop':
            self.abort = True
        elif self.event == 'tick':
            self.tick += 1
        else:
            self.pos = (-111, 90)  # same input tick, movement alone must suffice

    def wait(self, seconds):
        where = 'drag' if self.held else 'between' if seconds > .005 and 'send' in self.ops else 'settle'
        self.trigger(where)
        if self.timed:
            time.sleep(seconds)

    @contextmanager
    def sandbox(self):
        with (patch.object(self.mod, '_user32', self), patch.object(self.mod, 'ensure_dpi_awareness', lambda: None),
              patch.object(self.mod, 'time', SimpleNamespace(sleep=self.wait))):
            yield self

    def run(self, kind):
        kwargs = dict(is_aborted=lambda: self.abort)
        if kind == 'drag':
            return self.ex.drag_to(80, 90, 240, 300, duration_ms=220, **kwargs)
        if kind == 'scroll':
            return self.ex.scroll_at(80, 90, -120, **kwargs)
        return self.ex.click_at(80, 90, button=kind, **kwargs)


def live(f):
    b = f.bridge()
    b.is_gemini_live_mode = lambda: True
    b.is_live_local_breeze_output = lambda: False
    b._live_input_text = b._live_output_text = ''
    b._live_speaking_gen = None
    b._live_breeze_splitter = Mock()
    b._live_input_logged = b._live_muted_until_turn_complete = b.continuous_mode = False
    b._emit_turn, b._emit_state, b._maybe_apply_verbal_habit = Mock(), Mock(), Mock()
    b.get_desktop_control_snapshot = lambda: {}
    b.ui_state = 'idle'
    client = GeminiLiveClient(GeminiLiveConfig(), allow_external=False,
                              on_input_transcription=b._on_live_input_transcription,
                              on_turn_complete=b._on_live_turn_complete,
                              accept_desktop_call=b._accept_live_desktop_call)
    b.receive = client._handle_server_json
    b.hear = lambda text, final=True: b.receive(dict(serverContent=dict(inputTranscription=dict(text=text, finished=final))))
    return b


def function(cid, name='operate_desktop'):
    return dict(functionCalls=[dict(id=cid, name=name, args=dict(goal='board', steps=[TYPE]))])


def stop_stream(pool, provider='gemini', first=False):
    f = Fixture()
    b = live(f)
    f.ga._vision_caller = None
    f.ga.config.base_url = URL
    if provider != 'gemini':
        f.ga._resolve_openai_api_key = lambda **kw: ('', 'none')
        f.ga.update_config(provider='openai_compat', openai_base_url=URL, openai_api_format=provider)
    entered, closed = threading.Event(), threading.Event()
    requests = []

    class Stream(Reply):
        def readline(self):
            if first and not f.inputs:
                text = 'type sample\n'
            else:
                entered.set()
                assert closed.wait(2)
                text = 'click 250 250\ndone ok\n'  # buffered late bytes even after close
            data = (dict(candidates=[dict(content=dict(parts=[dict(text=text)]))]) if provider == 'gemini'
                    else dict(type='response.output_text.delta', delta=text) if provider == 'responses'
                    else dict(choices=[dict(delta=dict(content=text))]))
            return b'data: ' + json.dumps(data).encode() + b'\n'

    def post(*args, abort_token, **kw):
        requests.append(1)
        return None, Stream(), abort_token.register(closed.set)

    with patch.object(gui, 'open_abortable_http', post):
        worker = pool.submit(f.run)
        assert entered.wait(2), worker.result(timeout=2)
        before = (len(f.inputs), f.dispatches)
        start = time.perf_counter_ns()
        b.hear('停止操作！')
        assert closed.is_set()
        result = worker.result(timeout=2)
        elapsed = (time.perf_counter_ns() - start) / 1e6
    assert result['status'] == 'emergency_stopped' and len(requests) == 1, result
    assert before == (int(first), int(first)) == (len(f.inputs), f.dispatches)
    return elapsed


class ControlTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(isolated())
        cls.enterClassContext(patch.object(da, '_user32', None))
        cls.enterClassContext(patch.object(gui, 'open_abortable_http', side_effect=AssertionError('transport')))

    def test_move_readback_double_drag_scroll_and_restore(self):
        with Pointer().sandbox() as p:
            for kind in ('left', 'right', 'double', 'scroll', 'drag'):
                p.reset()
                self.assertTrue(p.run(kind)['ok'], kind)
                self.assertEqual((p.pos, p.held), ((17, 23), False))
                for when in ['readback', 'settle'] + (['drag'] if kind == 'drag' else ['between'] if kind == 'double' else []):
                    for event in ('move', 'tick', 'stop'):
                        p.reset(when, event)
                        result = p.run(kind)
                        self.assertFalse(result['ok'], (kind, when, event, result))
                        self.assertEqual(result.get('paused_by_user', False), event != 'stop')
                        self.assertTrue(p.start and not p.after and not p.held, (kind, when, event, p.ops))
                        self.assertEqual(p.releases, int(when == 'drag'))
                        if event == 'move':
                            self.assertEqual(p.pos, (-111, 90))

    def test_change_between_admission_and_move_or_paste_and_enter(self):
        with Pointer().sandbox() as p:
            baseline = SimpleNamespace(tick=p.tick, cursor=p.pos)
            p.pos = (100, 101)
            self.assertTrue(p.ex.click_at(80, 90, is_aborted=lambda: False, input_task=baseline)['paused_by_user'])
            self.assertFalse(p.ops)
            p.reset('between')
            p.GetForegroundWindow = lambda: 42
            p.ex._get_clipboard_text = lambda: (True, 'dummy')
            p.ex._set_clipboard_text = lambda text: True
            def keys(events):
                p.record('send')
                p.tick += 1
                return len(events)
            p.ex._send_key_combo = keys
            result = p.ex.type_text('sample', press_enter=True, input_task=baseline, is_aborted=lambda: False)
            self.assertTrue(result['paused_by_user'] and result['result_unknown'])
            self.assertEqual(p.ops, ['send'])

    def test_lost_probe_and_failed_restore_no_second_warp(self):
        with Pointer().sandbox() as p:
            p.pos = None
            self.assertFalse(p.run('left')['ok'])
            self.assertFalse(p.ops)
            p.reset()
            move = p.SetCursorPos
            p.SetCursorPos = lambda x, y: move(x, y) and x != 17
            self.assertTrue(p.run('left')['result_unknown'])
            self.assertEqual(p.ops, ['move', 'send', 'move'])

    def test_adapter_takeover_or_exception_never_restores_or_types(self):
        for mode in ('move', 'exception', 'stop', 'detector', 'failed_restore'):
            for reply in (batch(CLICK, TYPE), 'click 250 250\ntype sample\n'):
                f = Fixture(reply)
                f.pos = (10, 10)
                f.ex.get_cursor_pos = lambda: f.pos
                f.ex.set_cursor_pos = Mock()
                def click(x, y, **kw):
                    f.pos = (-999, 50) if mode == 'move' else (x, y)
                    f.send('click_at')
                    if mode == 'exception':
                        raise ValueError('unknown')
                    if mode == 'stop':
                        f.ga.emergency_stop()
                    if mode == 'failed_restore':
                        return dict(ok=True, cursor_restored=False)
                    f.taken = mode == 'detector'
                    return dict(ok=True)
                f.ex.click_at = click
                result = f.run()
                self.assertFalse(result['ok'])
                self.assertEqual(f.inputs, ['click_at'])
                f.ex.set_cursor_pos.assert_not_called()

    def test_positive_negative_and_incomplete_transcription(self):
        positives = ['停', '停下', '停止', '停止操作。', '紧急停止！', '请先停一下', '立刻停手', '别动',
                     'STOP!', 'stop now', '我来接管', '急停', '住手！', '停止桌面操作', '别点了']
        negatives = ['不要停', '别停下', '别停止操作', '不要停止', '不能停', '我没说停', '“停”', '他说停止',
                     '输入停止', '急停按钮', '到停车场', '停止播放', '点击停止按钮', '停？', '取消订单',
                     '不停地滚动', 'stopwatch', 'nonstop', '停止是什么意思', '请说“紧急停止”', '停在这里吗', '停...', '停车', '']
        for words in positives + negatives:
            f = Fixture()
            b = live(f)
            b.hear(words)
            self.assertEqual(f.dc._abort_epoch, int(words in positives), words)
            if words in positives:
                b.hear(words)
                b.hear('打开记事本')
                self.assertEqual((f.dc._abort_epoch, f.ga._abort_epoch), (1, 1))
                b.speculative_early_act.feed_partial.assert_not_called()
                self.assertEqual(b._emit_turn.call_args.kwargs['reason_code'], 'voice_stop')
        for head, tail in [('停', '车场'), ('停止', '播放'), ('急停', '按钮'), ('停', '停止操作'), ('停', '止操作'), ('停', '')]:
            f = Fixture()
            b = live(f)
            b.hear(head, False)
            self.assertEqual(f.dc._abort_epoch, 0)
            b.hear(tail)
            self.assertEqual(f.dc._abort_epoch, int(head == '停' and tail != '车场'))
        print('intent: positive', len(positives), 'negative', len(negatives), 'partial', 6)

    def test_explicit_early_stop_without_final_and_old_transcript_after_cancel(self):
        for words in ('立即停止操作', '紧急停止操作', '马上停手', '立刻停手', '别再点了', '我来接管'):
            f = Fixture()
            live(f).hear(words, False)
            self.assertEqual(f.ga._abort_epoch, 1, words)
        f = Fixture()
        b = live(f)
        b.hear('填表')
        pending = []
        with patch.object(threading.Thread, 'start', lambda t: pending.append(t)):
            b.launch('old')
            b._on_live_tool_call_cancellation(['old'])
            b.hear('')
            b.hear('填表')
            self.assertFalse(b.launch('retry')['accepted'])
        pending[0].run()
        self.assertEqual((f.dispatches, f.inputs), (0, []))

    def test_boundary_same_packet_old_ids_and_fresh_instruction(self):
        for name in ('operate_desktop', 'desktop_act'):
            f = Fixture(batch(CLICK), DONE)
            b = live(f)
            pending = []
            with patch.object(threading.Thread, 'start', lambda t: pending.append(t)):
                b.receive(dict(toolCall=function('same', name), serverContent=dict(inputTranscription=dict(text='停止！'))))
                b.receive(dict(toolCall=function('late', name)))
                b.receive(dict(serverContent=dict(turnComplete=True)))
                b.receive(dict(toolCall=function('later', name)))
                self.assertEqual((len(pending), f.dc._abort_epoch), (0, 1))
                b.hear('打开新的窗口')
                b.receive(dict(toolCall=function('same', name)))
                b.receive(dict(toolCall=function('fresh', name)))
            for t in pending:
                t.run()
            self.assertEqual(f.inputs, ['click_at' if name == 'operate_desktop' else 'type_text'])

    def test_turn_complete_and_interrupted_priority(self):
        f = Fixture()
        b = live(f)
        b.hear('打开浏览器')
        b.hear('停', False)
        b.receive(dict(serverContent=dict(turnComplete=True)))
        self.assertEqual(f.ga._abort_epoch, 1)
        calls, interrupts = Mock(), Mock()
        client = GeminiLiveClient(GeminiLiveConfig(), allow_external=False, on_interrupted=interrupts, accept_desktop_call=calls)
        client._handle_server_json(dict(toolCall=function('old'), serverContent=dict(interrupted=True)))
        interrupts.assert_called_once()
        calls.assert_not_called()

    def test_stop_clears_confirmation_and_late_worker(self):
        f = Fixture(batch(RISK), DONE)
        b = live(f)
        token = f.run()['confirmation_token']
        queued = []
        with patch.object(threading.Thread, 'start', lambda t: queued.append(t)):
            b.launch('old')
        b.hear('停下')
        queued[0].run()
        self.assertFalse(f.run(confirmed=True, confirmation_token=token)['ok'])
        self.assertFalse(f.inputs or f.ga._pending_confirmations)
        b._live_client.send_tool_response.assert_not_called()

    def test_cancel_inflight_stream_even_after_first_action(self):
        with ThreadPoolExecutor(1) as pool:
            for provider in ('gemini', 'chat_completions', 'responses'):
                for first in (True, False):
                    stop_stream(pool, provider, first)

    def test_raw_local_asr_current_only_before_hotword_or_routing(self):
        for mode in ('fresh', 'late', 'release_cancelled'):
            f = Fixture()
            b = live(f)
            b._active_fg_turns, b._fg_idle_cond = 0, threading.Condition()
            b._active_aborts, b._active_abort_lock = {}, threading.Lock()
            b._formal_audio_started, b._filler_lock = {}, threading.Lock()
            b.thinking_filler, b.presets, b.latency_profiler = Mock(), Mock(), Mock()
            b._cancel_thinking_filler, b._broadcast_latency_updated = Mock(), Mock()
            b.chat_backends, b.hotwords, b.last_route = Mock(), Mock(), ''
            b.epoch.current = lambda token: token == b.epoch.value
            cancelled = threading.Event()
            def transcribe(_):
                if mode == 'late':
                    b.epoch.value += 1
                if mode == 'release_cancelled':
                    cancelled.set()
                return '停止操作'
            b.asr = Mock(transcribe=transcribe)
            b._run_utterance(7, None, time.perf_counter(), False, from_continuous=True, release_canceled=cancelled)
            self.assertEqual(f.dc._abort_epoch, int(mode == 'fresh'))
            b.chat_backends.get_active.assert_not_called()
            b.hotwords.normalize.assert_not_called()

    def test_continuous_preliminary_text_cannot_create_or_hide_a_stop(self):
        b = live(Fixture())
        b.audio_purifier = SimpleNamespace(voiceprint_enabled=False)
        for raw, replacement in [('不要停', '停止操作'), ('停止操作', '不要停'), ('立刻停手', '聊天')]:
            b.asr = Mock(transcribe=lambda _: raw)
            b.hotwords = Mock(normalize=Mock(return_value={'text': replacement}))
            incomplete, _, text = b._check_continuous_incomplete(None)
            self.assertEqual(text, raw)
            if raw == '立刻停手':
                self.assertFalse(incomplete)
                b.hotwords.normalize.assert_not_called()
        self.assertEqual(b.desktop_actions._abort_epoch, 0)

    def test_manual_stop_and_unknown_result_quarantine_pending_final(self):
        for mode in ('manual', 'cancel', 'exception'):
            f = Fixture()
            b = live(f)
            b.hear('帮我填', False)
            pending = []
            with patch.object(threading.Thread, 'start', lambda t: pending.append(t)):
                b.launch('old')
                if mode == 'manual':
                    b.emergency_stop_desktop()
                elif mode == 'cancel':
                    b._on_live_tool_call_cancellation(['old'])
                else:
                    f.ga.handle_tool_call = Mock(side_effect=TimeoutError('synthetic'))
                pending.pop().run()
                b.hear('帮我填表')
                self.assertFalse(b.launch('retry')['accepted'])
                self.assertFalse(pending or f.inputs)
            b._on_live_turn_complete()
            self.assertTrue(b._live_desktop_blocked())
            b.hear('打开新的窗口')
            self.assertFalse(b._live_desktop_blocked())

    def test_replaced_socket_neither_stops_nor_resets_new_turn(self):
        from gemini_live_client import aiohttp
        cb = Mock()
        client = GeminiLiveClient(GeminiLiveConfig(), allow_external=False, on_disconnected=cb,
                                  on_input_transcription=cb, accept_desktop_call=cb)
        async def old():
            envelope = dict(toolCall=function('late'), serverContent=dict(inputTranscription=dict(text='停！')))
            yield SimpleNamespace(type=aiohttp.WSMsgType.TEXT, data=json.dumps(envelope))
        client._ws = object()
        client._connected_evt.set()
        client._setup_complete_evt.set()
        state = dict(setup_complete=True, done_evt=threading.Event())
        with self.assertRaises(StopIteration):  # in-memory async iterator, no event loop or sockets
            client._recv_loop(old(), '', state).send(None)
        cb.assert_not_called()
        self.assertTrue(state['done_evt'].is_set() and client._connected_evt.is_set() and client._setup_complete_evt.is_set())

    def test_window_selection_failure_and_confirmation_are_distinct(self):
        for receipt, recovery in [(dict(result_unknown=True), 'verify_first'), (dict(paused_by_user=True), 'user_control'),
                                  (dict(requires_confirmation=True), None)]:
            f = Fixture()
            f.dc.select_window = Mock(return_value=dict(ok=False, **receipt))
            result = f.run(selection_token='fixture')
            self.assertEqual(result.get('recovery'), recovery)
            self.assertEqual(result['requires_confirmation'], recovery is None)
            self.assertFalse(f.inputs or f.requests)
            f.dc.select_window.assert_called_once()

    def test_recovery_before_and_after_input(self):
        def timeout():
            raise TimeoutError('transient')
        def broken():
            yield 'type sample\n'
            timeout()
        for replies, expected, calls, inputs in [
            ((timeout, batch(TYPE), DONE), None, 3, ['type_text']),
            ((timeout, timeout), 'retry_observation', 2, []),
            ((broken, batch(TYPE)), 'verify_first', 1, ['type_text']),
            ((batch(TYPE), timeout, batch(TYPE)), 'verify_first', 2, ['type_text']),
            ((batch(CLICK),), 'user_control', 1, []),
        ]:
            f = Fixture(*replies)
            f.ga.config.fallback_model = 'fixture-second'
            f.taken = expected == 'user_control'
            result = f.run()
            self.assertEqual((result.get('recovery'), f.requests, f.inputs), (expected, calls, inputs), result)
            if expected:
                self.assertFalse(result['auto_retry'])
        f = Fixture(batch(TYPE))
        f.ex.type_text = lambda *a, **kw: None
        b = live(f)
        pending = []
        with patch.object(threading.Thread, 'start', lambda t: pending.append(t)):
            b.launch('missing')
            pending.pop().run()
            self.assertFalse(b.launch('again')['accepted'])
        self.assertEqual(f.requests, 1)

    def test_no_failover_after_takeover_permanent_refusal_or_approved_click(self):
        def timeout():
            raise TimeoutError('synthetic')
        def takeover():
            f.taken = True
            timeout()
        def rejected():
            raise gui.HTTPStatusError(403, 'synthetic refusal')
        for failure, recovery in [(takeover, 'user_control'), (rejected, 'check_configuration')]:
            f = Fixture(failure, batch(TYPE))
            f.ga.config.fallback_model = 'fixture-second'
            self.assertEqual(f.run()['recovery'], recovery)
            self.assertEqual((f.requests, f.inputs), (1, []))
        f = Fixture(batch(RISK), timeout, batch(CLICK))
        f.ga.config.fallback_model = 'fixture-second'
        token = f.run()['confirmation_token']
        result = f.run(confirmed=True, confirmation_token=token)
        self.assertEqual(result['recovery'], 'verify_first')
        self.assertFalse(f.run(confirmed=True, confirmation_token=token)['ok'])
        self.assertEqual((f.requests, f.inputs), (2, ['click_at']))

    def test_fast_scroll_never_downgrades_unavailable_window_to_current_cursor(self):
        f = Fixture()
        f.ga._enable_fast_path = True
        f.dc.desktop_act = Mock(return_value=dict(ok=False, error_code='window_bbox_unavailable'))
        result = f.run('向下滚动')
        self.assertEqual(result.get('recovery'), 'check_target', result)
        f.dc.desktop_act.assert_called_once()

    def test_unknown_speculative_starter_no_replay(self):
        f = Fixture(batch(CLICK))
        spec = SpeculativeEarlyActManager(desktop_actions=f.dc, is_gemini_live_active=lambda: True, sync_exec=True)
        f.ga.speculative_early_act = spec
        def unknown(*a, **kw):
            f.send('open_app')
        f.ex.open_app = unknown
        spec.feed_chunk('打开谷歌浏览器帮我搜', new_turn=True)
        spec.feed_chunk('天气', finished=True)
        self.assertEqual(f.run()['recovery'], 'verify_first')
        self.assertEqual((f.inputs, f.requests), (['open_app'], 0))
        b = live(f)
        b.speculative_early_act = spec
        b._on_live_turn_complete()
        self.assertFalse(spec.wait_if_in_flight())
        self.assertEqual(f.run()['recovery'], 'verify_first')
        self.assertEqual((f.inputs, f.requests), (['open_app'], 0))
        b.hear('检查新的窗口')
        self.assertTrue(spec.wait_if_in_flight())

    def test_live_multi_turn_voice_without_finished_and_barge_in_recovery(self):
        """Repro real-machine Gemini Live regression:
        1) First turn '帮我打开谷歌浏览器。' with mouse tick/focus drift + turnComplete mid-launch must succeed;
        2) Repeated serverContent.interrupted (normal barge-in) must NOT latch abort_flag/emergency_stopped/_live_desktop_stopped;
        3) Subsequent multi-turn utterances omitting finished=True ('哦。搜索。', '明天的天气。', '明天杭州天气怎么样？') must execute normally.
        """
        f = Fixture(batch(CLICK), DONE, batch(TYPE), DONE)
        spec = SpeculativeEarlyActManager(desktop_actions=f.dc, is_gemini_live_active=lambda: True)
        f.ga.speculative_early_act = spec
        b = live(f)
        b.speculative_early_act = spec
        b.screen_vision = SimpleNamespace(memory=SimpleNamespace(end=Mock()))
        b._abort_live_breeze_stream = Mock(return_value=0)
        b._clear_audio_queue_locked = Mock()
        b._cancel_aborts = Mock()
        b.epoch.next = lambda: (setattr(b.epoch, 'value', b.epoch.value + 1) or b.epoch.value)
        b.voice_engine = SimpleNamespace(gemini_live=SimpleNamespace(live_voice_output='native'))
        # Re-bind receive client so serverContent.interrupted routes to b._on_live_interrupted
        client = GeminiLiveClient(
            GeminiLiveConfig(),
            allow_external=False,
            on_interrupted=b._on_live_interrupted,
            on_input_transcription=b._on_live_input_transcription,
            on_turn_complete=b._on_live_turn_complete,
            accept_desktop_call=b._accept_live_desktop_call,
        )
        b.receive = client._handle_server_json
        b.hear = lambda text, final=False: b.receive(dict(serverContent=dict(inputTranscription=dict(text=text, finished=final))))

        # 1) Turn 1: user says '帮我打开谷歌浏览器。' (finished=False), nudges mouse & focus changes, turnComplete arrives before thread finishes
        pending = []
        with patch.object(threading.Thread, 'start', lambda t: pending.append(t)):
            b.hear('帮我打开谷歌浏览器。', final=False)
        self.assertEqual(len(pending), 1)
        f.tick += 1
        f.hwnd = 0
        b.receive(dict(serverContent=dict(turnComplete=True)))
        pending.pop().run()
        self.assertEqual(spec.snapshot()['speculative_hits'], 1)
        self.assertTrue(spec.wait_if_in_flight())
        self.assertEqual(f.inputs, ['open_app'])
        # Audit log must NOT record emergency_stopped for desktop_open_app
        self.assertFalse(any(e.get('status') == 'emergency_stopped' for e in f.dc.snapshot()['audit_log']))

        # 2) Two consecutive normal full-duplex barge-ins (live_interrupted) must NOT lock desktop_control or speculative_early_act
        f.hwnd = 42
        b.receive(dict(serverContent=dict(interrupted=True)))
        b.receive(dict(serverContent=dict(interrupted=True)))
        self.assertFalse(f.dc.is_emergency_stopped)
        self.assertFalse(spec.snapshot()['emergency_stopped'])
        self.assertFalse(b._live_desktop_blocked())
        self.assertGreaterEqual(f.dc.snapshot()['abort_epoch'], 2)

        # 3) Subsequent turns omitting finished=True execute operate_desktop normally (zero deadlock!)
        for idx, (utterance, cid) in enumerate((('哦。搜索。', 'call-search'), ('明天杭州天气怎么样？', 'call-weather'))):
            b.hear(utterance, final=False)
            workers = []
            with patch.object(threading.Thread, 'start', lambda t: workers.append(t)):
                b.receive(dict(toolCall=function(cid, 'operate_desktop')))
            self.assertEqual(len(workers), 1, utterance)
            workers.pop().run()
            b.receive(dict(serverContent=dict(turnComplete=True)))
        self.assertEqual(f.inputs, ['open_app', 'click_at', 'type_text'])
        self.assertEqual(f.ga.snapshot()['stats']['runs'], 2)
        spec.close()

    def test_explicit_stop_and_takeover_block_replay_but_unlock_on_fresh_live_partial(self):
        """Real voice_stop / manual emergency_stop / human takeover still block old replay,
        and cleanly unlock when the user speaks a genuinely new non-stop utterance even with finished=False."""
        for mode in ('voice_stop', 'manual_stop', 'takeover'):
            replies = (batch(CLICK), batch(CLICK), DONE) if mode == 'takeover' else (batch(CLICK), DONE)
            f = Fixture(*replies)
            spec = SpeculativeEarlyActManager(desktop_actions=f.dc, is_gemini_live_active=lambda: True, sync_exec=True)
            f.ga.speculative_early_act = spec
            b = live(f)
            b.speculative_early_act = spec
            if mode == 'voice_stop':
                b.hear('停止操作！', final=False)
            elif mode == 'manual_stop':
                b.hear('帮我填', final=False)
                b.emergency_stop_desktop(reason='manual_emergency_stop')
            else:
                f.taken = True
                workers = []
                with patch.object(threading.Thread, 'start', lambda t: workers.append(t)):
                    b.receive(dict(toolCall=function('takeover-old', 'operate_desktop')))
                workers.pop().run()
                f.taken = False

            # Same-turn spontaneous retry MUST stay blocked!
            self.assertTrue(b._live_desktop_blocked(), mode)
            workers = []
            with patch.object(threading.Thread, 'start', lambda t: workers.append(t)):
                b.receive(dict(toolCall=function('retry-' + mode, 'operate_desktop')))
            self.assertEqual(workers, [], mode)

            # Turn completes: still blocked until user actually gives a new non-stop instruction
            b.receive(dict(serverContent=dict(turnComplete=True)))
            self.assertTrue(b._live_desktop_blocked(), mode)

            # Fresh user instruction arrives WITHOUT finished=True -> unlocks cleanly!
            b.hear('打开记事本查一下', final=False)
            self.assertFalse(b._live_desktop_blocked(), mode)
            self.assertFalse(f.dc.is_emergency_stopped, mode)
            self.assertFalse(spec.snapshot()['emergency_stopped'], mode)
            with patch.object(threading.Thread, 'start', lambda t: workers.append(t)):
                b.receive(dict(toolCall=function('fresh-' + mode, 'operate_desktop')))
            self.assertEqual(len(workers), 1, mode)
            workers.pop().run()
            self.assertIn('click_at', f.inputs, mode)
            spec.close()

    def test_non_fatal_failure_does_not_lock_live_desktop_and_clear_unlocks(self):
        """Normal target failure (auto_retry=False without paused_by_user/result_unknown) must not lock Live desktop;
        clear_desktop_emergency_stop must clear _live_desktop_stopped + desktop_actions + speculative_early_act."""
        f = Fixture(batch(CLICK), DONE)
        spec = SpeculativeEarlyActManager(desktop_actions=f.dc, is_gemini_live_active=lambda: True, sync_exec=True)
        b = live(f)
        b.speculative_early_act = spec
        f.ga.handle_tool_call = Mock(return_value=dict(
            ok=False, status='failed', error_code='window_not_found', auto_retry=False, recovery='check_target',
        ))
        workers = []
        with patch.object(threading.Thread, 'start', lambda t: workers.append(t)):
            b.receive(dict(toolCall=function('miss-1', 'operate_desktop')))
        workers.pop().run()
        self.assertFalse(b._live_desktop_blocked())

        # Succeeded task with D6 effect_status=UNKNOWN / result_unknown=True must NOT lock Live desktop!
        f.ga.handle_tool_call = Mock(return_value=dict(
            ok=True, status='done', effect_status='UNKNOWN', result_unknown=True, auto_retry=False,
        ))
        workers = []
        with patch.object(threading.Thread, 'start', lambda t: workers.append(t)):
            b.receive(dict(toolCall=function('done-unknown-1', 'operate_desktop')))
        workers.pop().run()
        self.assertFalse(b._live_desktop_blocked())

        b.emergency_stop_desktop(reason='manual_emergency_stop')
        self.assertTrue(b._live_desktop_blocked())
        self.assertTrue(f.dc.is_emergency_stopped)
        self.assertTrue(spec.snapshot()['emergency_stopped'])
        b.clear_desktop_emergency_stop()
        self.assertFalse(b._live_desktop_blocked())
        self.assertFalse(f.dc.is_emergency_stopped)
        self.assertFalse(spec.snapshot()['emergency_stopped'])
        spec.close()


def benchmark(baseline):
    # Explicit, trusted pre-edit files only; do not substitute git HEAD for D4.
    with isolated(), patch.dict(sys.modules):
        import relay_bridge
        old = {}
        for name in ('desktop_actions', 'gui_agent', 'relay_bridge'):
            path = Path(baseline) / (name + '.py')
            mod = ModuleType(name)
            mod.__file__ = str(path)
            sys.modules[name] = old[name] = mod
            exec(compile(path.read_bytes(), str(path), 'exec'), mod.__dict__)
            if name == 'desktop_actions':
                mod._user32 = None
        for label, bridge, options in [
            ('D4', old['relay_bridge'], dict(desktop=old['desktop_actions'].DesktopActionManager,
                                             agent=old['gui_agent'].GuiAgentManager)),
            ('D5', relay_bridge, {}),
        ]:
            with patch.dict(sys.modules, relay_bridge=bridge):
                after_voice = replay = 0
                for _ in range(40):
                    def late():
                        yield 'type sample\n'
                        b.hear('停止操作！')
                        yield 'click 250 250\ndone ok\n'
                    f = Fixture(late, **options)
                    b = live(f)
                    f.run()
                    assert f.inputs[:1] == ['type_text']
                    after_voice += len(f.inputs) - 1
                    def timeout():
                        raise TimeoutError('synthetic timeout')
                    f = Fixture(batch(TYPE), timeout, batch(TYPE), DONE, **options)
                    f.ga.config.fallback_model = 'fixture-second'
                    f.run()
                    assert f.inputs[:1] == ['type_text']
                    replay += len(f.inputs) - 1
                print(label, 'n=40 stream_after_voice', after_voice, 'n=40 verification_timeout_replay', replay)
                assert (after_voice, replay) == ((0, 0) if label == 'D5' else (40, 40))
        pointers = [Pointer(old['desktop_actions']), Pointer()]
        for label, pointer in zip(('D4', 'D5'), pointers):
            with pointer.sandbox() as p:
                for event in ('move', 'stop'):
                    extras = releases = 0
                    for kind, when in [('left', 'readback'), ('right', 'settle'), ('double', 'between'),
                                       ('scroll', 'settle'), ('drag', 'drag')]:
                        for _ in range(20):
                            p.reset(when, event)
                            p.run(kind)
                            assert p.start
                            extras += len(p.after)
                            releases += p.releases
                    print(label, event, 'n=100 extra_commands', extras, 'cleanup_up', releases)
                    if label == 'D5':
                        assert not extras and releases == 20
        with pointers[0].sandbox(), pointers[1].sandbox():
            for kind in ('left', 'double', 'drag', 'scroll'):
                def normal(i, timed=False):
                    p = pointers[i]
                    p.reset(timed=timed)
                    return p.run(kind)
                compare(kind, normal)
                if kind in ('double', 'drag'):
                    compare(kind + '_with_waits', lambda i: normal(i, True), repeats=20, warmup=1)
        for protocol, reply in [('batch', batch(CLICK, TYPE)), ('lines', 'click 250 250\ntype sample\n')]:
            pair = [Fixture(desktop=old['desktop_actions'].DesktopActionManager, agent=old['gui_agent'].GuiAgentManager), Fixture()]
            def run(i):
                f = pair[i]
                f.inputs.clear()
                f.replies.extend([reply, DONE])
                result = f.run()
                assert f.inputs == ['click_at', 'type_text']
                return result
            compare(protocol, run)
            assert all((f.frames, f.requests, f.patches) == (2040, 2040, 1020) for f in pair)
    with isolated():
        with Pointer().sandbox() as p:
            for event in ('move', 'stop'):
                samples = []
                for _ in range(60):
                    p.reset('drag', event, timed=True)
                    result = p.run('drag')
                    samples.append((time.perf_counter_ns() - p.start) / 1e6)
                    assert p.start and not result['ok'] and not p.after and p.releases == 1
                print('drag', event, gui_percentiles(samples), 'extra=0 cleanup_up=60')
        with ThreadPoolExecutor(1) as pool:
            values = [stop_stream(pool, provider, first) for _ in range(20)
                      for provider in ('gemini', 'chat_completions', 'responses') for first in (False, True)]
            print('voice to stopped', gui_percentiles(values), 'extra_dispatch=0 extra_input=0')


def compare(label, run, *, repeats=1000, warmup=20):
    timings = [[], []]
    for n in range(-warmup, repeats):
        for i in ((1, 0) if n % 2 else (0, 1)):
            start = time.perf_counter_ns()
            result = run(i)
            elapsed = (time.perf_counter_ns() - start) / 1e6
            assert result['ok'], result
            if n >= 0:
                timings[i].append(elapsed)
    print(label, 'D4', gui_percentiles(timings[0]), 'D5', gui_percentiles(timings[1]))


if __name__ == '__main__':
    if sys.argv[1:2] == ['--compare']:
        benchmark(sys.argv[2])
    else:
        unittest.main(verbosity=2)
