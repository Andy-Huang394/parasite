"""D3. Synthetic JPEG, in-memory model/HTTP replies, and D2's guarded fake desktop only."""
import base64
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from io import BytesIO
import json
import time
import unittest
from unittest.mock import Mock, patch

from PIL import Image, ImageChops
from verify_gui_action_guard import DONE, Fixture, batch, da, gui, gui_percentiles, isolated
from verify_gui_first_round import URL, Reply
from screen_frames import _encode_image_to_jpeg, compare_patch_at


BBOX = (-1350, -700, 250, 100)
TARGET = (-532, -322, -516, -306)
POINT = dict(x_norm=601.5625, y_norm=445.3125, confidence=.98, high_risk=False)
IMAGE = Image.new('RGB', (1600, 800), 'black')
IMAGE.paste('blue', (0, 0, 40, 40))  # outside the intended crop
IMAGE.paste('gray', (720, 320, 756, 356))  # already masked in the authorized frame
IMAGE.paste('lime', (818, 378, 834, 394))
JPEG = _encode_image_to_jpeg(IMAGE, max_width=800, grid_overlay=True)[0]


def command(lines, path='review', size=8, reason='pin'):
    x, y = (516.25, 482.5) if path == 'normal' else (500, 500)
    step = dict(action='click', reason=reason, x_norm=x, y_norm=y)
    text = f'click {x} {y} ' + reason
    if path in ('review', 'uia', 'no_selector', 'wrong_review'):
        step['look_closer'] = size
        text += ' @look_closer ' + str(size)
    if path not in ('normal', 'no_selector'):
        step['uia_target'] = {'name': 'pin'}
        text += ' @uia {"name":"pin"}'
    return text + '\n' if lines else batch(step)


def locate_green(jpeg):
    # Independent color segmentation on the actual transmitted crop, not the inverse transform.
    with Image.open(BytesIO(jpeg)) as tile:
        r, g, b = tile.split()
        mask = ImageChops.subtract(g, ImageChops.lighter(r, b)).point(lambda v: 255 if v > 110 else 0)
        l, t, right, bottom = mask.getbbox()
        return dict(POINT, x_norm=(l + right) * 500 / tile.width, y_norm=(t + bottom) * 500 / tile.height)


class Board(Fixture):
    screen_vision_enabled = True
    bbox = BBOX
    image = JPEG
    scope = 'window'
    review = None
    before = None

    def __init__(self, lines, path='review', **kw):
        self.local = path in ('local', 'wrong_local', 'overlap')
        self.overlap = path == 'overlap'
        super().__init__(command(lines, 'review' if self.local else path, **kw), DONE)
        self.clicks, self.tiles = [], []
        self.ex.click_at = self.click
        self.hit = path == 'uia'
        if path in ('wrong_review', 'wrong_local'):
            self.review = lambda: dict(POINT, x_norm=500, y_norm=500)

    def capture(self, **kw):
        cap = super().capture(**kw)
        self.meta.update(scope=self.scope, bbox=self.bbox)
        return dict(cap, jpeg_bytes=self.image, scope=self.scope)

    def click(self, x, y, **kw):
        self.clicks.append((x, y))
        return self.send('click_at')

    def window(self, hwnd=None):
        return dict(super().window(hwnd), rect=self.bbox)

    def locate(self, target, **kw):
        self.lookups.append(target)
        if self.hit:
            return dict(ok=True, hwnd=42, rect=TARGET)
        miss = dict(ok=False, error_code='uia_not_unique', match_count=2)
        if self.local:
            # Two same-name UIA controls. Coordinates come from the independent fake desktop,
            # not the vision reply. Count-only 'review'/'wrong_review' are unchanged.
            second = (-564, -308, -548, -292) if self.overlap else (-1032, -522, -1016, -506)
            miss.update(root_hwnd=42, candidates=[dict(hwnd=0, rect=second),
                                                 dict(hwnd=42, rect=(-533, -323, -515, -305))])
        return miss

    def vision(self, **kw):
        if kw['meta'].get('look_closer'):
            self.requests += 1
            self.tiles.append(kw['jpeg_bytes'])
            if self.review:
                return self.review()
            return locate_green(kw['jpeg_bytes'])
        if self.before:
            self.before()
        return super().vision(**kw)

    @property
    def hits(self):
        l, t, r, b = TARGET
        return sum(l <= x < r and t <= y < b for x, y in self.clicks)


class ReviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(isolated())
        cls.enterClassContext(patch.object(da, '_user32', None, create=True))
        cls.enterClassContext(patch.object(gui, 'open_abortable_http', side_effect=AssertionError('transport')))

    def test_hit_miss_and_cost(self):
        for lines in (False, True):
            paths = ['normal', 'fallback', 'uia', 'review', 'no_selector', 'wrong_review',
                     'local', 'wrong_local', 'overlap']
            samples = {path: [] for path in paths}
            for i in range(22):
                for path in paths[i % len(paths):] + paths[:i % len(paths)]:
                    f = Board(lines, path)
                    start = time.perf_counter_ns()
                    r = f.run()
                    elapsed = (time.perf_counter_ns() - start) / 1e6
                    confirm = False
                    refused = path in ('wrong_local', 'overlap')
                    extra = int(path in ('review', 'no_selector', 'wrong_review', 'local', 'wrong_local'))
                    self.assertEqual(r['status'], 'failed' if refused else 'done', r)
                    self.assertEqual(bool(r.get('confirmation_token')), confirm)
                    self.assertEqual(len(f.clicks), int(not refused))
                    self.assertEqual((f.frames, f.dispatches, f.patches), (1 + len(f.clicks), int(not refused), int(not refused)))
                    self.assertEqual((len(f.tiles), f.requests), (extra, f.frames + extra))
                    self.assertEqual(f.hits, int(path in ('normal', 'uia', 'review', 'no_selector', 'local')), (path, f.clicks))
                    self.assertEqual(len(f.lookups), int(path not in ('normal', 'no_selector')))
                    if i >= 2:
                        samples[path].append((elapsed, f.hits, int(confirm), int(refused), len(f.clicks)-f.hits,
                                              len(f.tiles), f.requests))
            for path, items in samples.items():
                ms, *counts = zip(*items)
                print('lines' if lines else 'json', path, 'auto_hit/confirm/refuse/miss/extra/requests',
                      *map(sum, counts), 'ms', gui_percentiles(ms))

    def test_crop_only_authorized_pixels(self):
        f = Board(True, 'local')
        with patch.object(f, 'get_last_frame_image', create=True, side_effect=AssertionError('raw')) as raw:
            r = f.run()
            raw.assert_not_called()
        self.assertTrue(r['ok'], r)
        self.assertNotIn('jpeg', str(r))
        with Image.open(BytesIO(f.tiles[0])) as tile:
            self.assertEqual(tile.size, (512, 512))
            self.assertTrue(all(110 <= c <= 145 for c in tile.getpixel((124, 124))))
            red, green, blue = tile.split()
            self.assertLess(ImageChops.subtract(blue, ImageChops.lighter(red, green)).getextrema()[1], 80)

    def test_edges_and_scaled_negative_origins(self):
        for lines in (False, True):
            for l, t, r, b in (BBOX, (-941, -523, 60, -22), (-400, 0, 400, 400)):
                for x, y in ((0, 0), (0, 1000), (1000, 0), (1000, 1000)):
                    f = Board(lines)
                    f.bbox = (l, t, r, b)
                    f.replies[0] = (f'click {x} {y} pin @look_closer 5\n' if lines else
                                    batch(dict(action='click', reason='pin', x_norm=x, y_norm=y, look_closer=5)))
                    f.review = lambda: dict(POINT, x_norm=x, y_norm=y)
                    result = f.run()
                    self.assertTrue(result['ok'], result)
                    self.assertEqual(f.clicks, [(l if not x else r - 1, t if not y else b - 1)])
                    with Image.open(BytesIO(f.tiles[0])) as tile:
                        self.assertEqual(tile.size, (260 if x else 256, 260 if y else 256))

    def test_uia_and_planner_confidence(self):
        for lines in (False, True):
            for invalid in (dict(match_count=2), dict(hwnd=53), dict(hwnd=0), dict(confidence=.7),
                            dict(rect=(0, 0, 800, 400)), dict(rect=(0, 0, float('inf'), 5))):
                f = Board(lines)
                f.ga._uia_locator = Mock(return_value={**dict(ok=True, hwnd=42, rect=TARGET), **invalid})
                result = f.run()
                self.assertFalse(result['ok'], result)
                self.assertEqual((f.inputs, len(f.tiles)), ([], 0))
        for path in ('normal', 'review'):
            f = Board(False, path)
            f.replies[0]['steps'][0].update(confidence=.4, confirmed=True, uia_resolved=True)
            self.assertEqual(f.run()['status'], 'failed' if path == 'normal' else 'need_confirm')
            self.assertFalse(f.inputs)

    def test_one_native_locator_request_only_for_marked_selector(self):
        for path in ('fallback', 'local'):
            f = Board(False, path)
            f.ga._uia_locator = gui._default_uia_locator
            with (patch.object(gui.os, 'name', 'nt'),
                  patch.object(gui._uia_worker, 'query', return_value=f.locate({})) as query):
                result = f.run()
            self.assertTrue(result['ok'], result)
            query.assert_called_once()
            target, hwnd = query.call_args.args
            self.assertEqual(hwnd, 42)
            self.assertEqual('_review' in target, path == 'local')
            self.assertNotIn('candidates', str(result))

    def test_conflicts_incomplete_evidence_and_model_forgery(self):
        for lines in (False, True):
            for change in ('foreign', 'missing', 'partial', 'outside', 'wide', 'overlap', 'duplicate', 'low_confidence'):
                f = Board(lines, 'local')
                data = f.locate({})
                far, near = data['candidates']
                if change == 'foreign':
                    data['root_hwnd'] = 53
                elif change == 'missing':
                    data['match_count'] = 3
                elif change == 'partial':
                    far['rect'] = (-685, -310, -670, -300)
                elif change == 'outside':
                    near['rect'] = (-800, -480, -790, -470)
                elif change == 'wide':
                    near['rect'] = (-600, -325, -490, -300)
                elif change == 'overlap':
                    far['rect'] = (-526, -319, -514, -310)
                elif change == 'duplicate':
                    far['rect'] = near['rect']
                else:
                    near['confidence'] = .1
                f.ga._uia_locator = Mock(return_value=data)
                self.assertEqual(f.run()['status'], 'failed', change)
                self.assertEqual((f.dispatches, f.requests, f.inputs), (0, 1, []))
        f = Board(False, 'no_selector')
        f.replies[0]['steps'][0].update(review_uia=Board(False, 'local').locate({}), uia_resolved=True,
                                        candidates=[dict(rect=TARGET)], confirmed=True, high_risk=True)
        self.assertEqual(f.run()['status'], 'need_confirm')
        self.assertFalse(f.inputs)

    def test_half_open_candidate_boundaries_independent_of_reply(self):
        for lines in (False, True):
            for dx, dy in ((-18, 10), (0, 0), (9, -11)):
                # Vary the UIA geometry independently of both crop center and the original green fixture.
                for rx, ry, ok in ((0, 0, True), (7.5, 7.5, True), (8, 4, False), (4, 8, False), (-.5, 4, False)):
                    f = Board(lines, 'local')
                    data = f.locate({})
                    x, y = -550 + dx*2, -300 + dy*2
                    data['candidates'][1]['rect'] = (x, y, x+16, y+16)
                    f.ga._uia_locator = Mock(return_value=data)
                    f.review = lambda: dict(POINT, x_norm=500+(dx+rx)*1000/128, y_norm=500+(dy+ry)*1000/128)
                    self.assertEqual(f.run()['ok'], ok)
                    self.assertEqual(f.clicks, [(x+rx*2, y+ry*2)] if ok else [])
                    self.assertEqual(len(f.tiles), 1)

    def test_confirmation_binding_and_replay(self):
        for lines in (False, True):
            for change in ('goal', 'window', 'frame', 'target', 'replay', 'token_scope'):
                f = Board(lines)
                f.dc.confirm_high_risk = False
                f.review = lambda: dict(POINT, high_risk=True)
                first = f.run()
                self.assertEqual(first['status'], 'need_confirm')
                self.assertFalse(f.inputs)
                token = first['confirmation_token']
                self.assertIn('pin', first['action_summary'])
                self.assertIn('Board', first['action_summary'])
                if change == 'window':
                    f.hwnd = 53
                if change == 'frame':
                    f.meta = dict(f.meta, capture_sequence=2)
                if change == 'target':
                    f.dc._compare_patch_at = lambda *a, **kw: dict(ok=True, changed=True)
                if change == 'replay':
                    step = next(ev['steps'][0] for ev in first['evidence'] if ev.get('steps'))
                    step.update(x_norm=10, high_risk=False, reason='substituted')
                if change == 'token_scope':
                    f.dc.confirm_high_risk = True
                    step = f.ga._pending_confirmations[token].pending_steps[0]
                    result = f.dc.desktop_click(step['x_norm'], step['y_norm'], high_risk=True,
                                                reason=step['reason'], confirmed=True, confirmation_token=token)
                    self.assertEqual(result['error_code'], 'token_mismatch')
                goal = 'another' if change == 'goal' else 'board'
                result = f.run(goal, confirmed=True, confirmation_token=token)
                self.assertEqual(result['ok'], change in ('replay', 'token_scope'), change)
                self.assertFalse(f.run(confirmed=True, confirmation_token=token)['ok'])
                self.assertEqual((len(f.clicks), f.hits, len(f.tiles)), (int(result['ok']), int(result['ok']), 1))

    def test_planner_confirmation_cannot_hide_uncertainty_or_run_a_tail(self):
        f = Board(False)
        f.replies[0].update(status='need_confirm', confirm_summary='pin')
        f.replies[0]['steps'].append(dict(action='type_text', text='tail'))
        first = f.run()
        self.assertFalse(f.inputs)
        self.assertIn('pin', first['action_summary'])
        token = first['confirmation_token']
        self.assertTrue(f.run(confirmed=True, confirmation_token=token)['ok'])
        self.assertFalse(f.run(confirmed=True, confirmation_token=token)['ok'])
        self.assertEqual((f.inputs, f.hits, len(f.tiles)), (['click_at'], 1, 1))

    def test_http_abort_closes_parent_and_review_without_late_dispatch(self):
        for lines in (False, True):
            f = Board(lines)
            f.ga._vision_caller = None
            f.ga.config.base_url = URL
            waiting, stopped, parent_closed = Event(), Event(), Event()
            requests = []

            class LateReply(Reply):
                def read(self, size):
                    waiting.set()
                    assert stopped.wait(2)
                    return super().read(size)

            def post(endpoint, *, abort_token, headers, **kw):
                local = headers['Accept'] == 'application/json'
                requests.append(local)
                text = json.dumps(POINT) if local else command(True) if lines else json.dumps(command(False))
                data = json.dumps(dict(candidates=[dict(content=dict(parts=[dict(text=text)]))])).encode()
                reply = LateReply(data) if local else Reply(b'data: ' + data + b'\n')
                close = abort_token.register(stopped.set if local else parent_closed.set)
                return None, reply, close

            with patch.object(gui, 'open_abortable_http', post), ThreadPoolExecutor(1) as pool:
                worker = pool.submit(f.run)
                self.assertTrue(waiting.wait(2))
                self.assertEqual(parent_closed.is_set(), not lines)
                f.ga.emergency_stop()
                self.assertTrue(stopped.is_set() and parent_closed.is_set())
                self.assertEqual(worker.result(timeout=2)['status'], 'emergency_stopped')
            self.assertEqual((requests, f.dispatches, f.inputs), ([False, True], 0, []))

    def test_fail_closed_invalid_or_recursive_result(self):
        for lines in (False, True):
            for answer in (None, {}, 'click 500 500', command(False), dict(POINT, look_closer=5),
                           dict(POINT, confidence=.89), dict(POINT, x_norm=1), dict(POINT, high_risk=0),
                           dict(POINT, confidence=True), dict(POINT, x_norm=float('nan')), dict(POINT, y_norm=1001)):
                f = Board(lines)
                f.review = lambda: answer
                self.assertFalse(f.run()['ok'])
                self.assertEqual((f.requests, f.dispatches, f.inputs), (2, 0, []))
            f = Board(lines)
            f.review = Mock(side_effect=TimeoutError('sensitive payload'))
            self.assertNotIn('sensitive payload', str(f.run()))
            self.assertEqual((f.requests, f.dispatches, f.inputs), (2, 0, []))

    def test_no_review_on_untrusted_frame_or_invalid_marker(self):
        for lines in (False, True):
            for mutation in ('size', 'off', 'screen', 'hidden', 'stale', 'missing', 'changed', 'jpeg', 'moved', 'sensitive', 'dimensions'):
                f = Board(lines, size=25 if mutation == 'size' else 10)
                if mutation == 'off':
                    f.screen_vision_enabled = False
                if mutation == 'screen':
                    f.scope = 'screen'
                if mutation == 'hidden':
                    f.ex.window_at_point = lambda *a: f.window(53)
                if mutation == 'missing':
                    f.dc._compare_patch_at = None
                if mutation == 'changed':
                    f.before = lambda: setattr(f, 'meta', dict(f.meta, capture_sequence=22))
                if mutation == 'stale':
                    f.before = lambda: f.meta.update(monotonic_ts=0)
                if mutation == 'dimensions':
                    f.bbox = (0, 0, 800, 200)
                if mutation == 'jpeg':
                    f.image = b'broken'
                if mutation == 'moved':
                    f.ex.window_at_point = lambda *a: dict(f.window(), rect=(5, 5, 1605, 805))
                if mutation == 'sensitive':
                    f.dc._sensitive_keywords_provider = lambda: ['Board']
                self.assertFalse(f.run()['ok'], mutation)
                self.assertEqual((f.requests, f.inputs), (1, []), mutation)

    def test_stale_late_stop_and_patch_races(self):
        for lines in (False, True):
            for change in ('frame', 'focus', 'takeover', 'stop', 'deadline', 'hidden', 'off', 'patch', 'late'):
                f = Board(lines)
                def review():
                    if change == 'frame':
                        f.meta = dict(f.meta, capture_sequence=2)
                    if change == 'focus':
                        f.hwnd = 53
                    if change == 'takeover':
                        f.tick += 1
                    if change == 'stop':
                        f.ga.emergency_stop()
                    if change == 'deadline':
                        f.dc.current_task.deadline = time.monotonic() - 1
                    if change == 'hidden':
                        f.ex.window_at_point = lambda *a: f.window(53)
                    if change == 'off':
                        f.screen_vision_enabled = False
                    if change == 'late':
                        clock.return_value += 5
                    return POINT
                def patch_hit(*a, **kw):
                    f.ex.window_at_point = lambda *a: f.window(53)
                    return f.compare(*a, **kw)
                if change == 'patch':
                    f.dc._compare_patch_at = patch_hit
                f.review = review
                with patch.object(time, 'monotonic', return_value=time.monotonic()) as clock:
                    result = f.run()
                self.assertFalse(result['ok'], (change, result))
                self.assertEqual((f.requests, f.inputs), (2, []), change)
                if change == 'stop':
                    self.assertEqual(result['status'], 'emergency_stopped')
                if change != 'patch':
                    self.assertEqual(f.dispatches, 0)

    def test_vanished_small_target(self):
        empty = IMAGE.copy()
        empty.paste('black', (818, 378, 834, 394))

        def grab(rect, **kw):
            return empty.crop(tuple(v - BBOX[i % 2] for i, v in enumerate(rect)))

        def compare(x, y, **kw):
            result = compare_patch_at(x, y, **kw, cached_image=IMAGE, cached_bbox=BBOX, grabber=grab)
            results.append(result)
            return result

        for lines in (False, True):
            results = []
            f = Board(lines)
            f.dc._compare_patch_at = compare
            f.review = lambda: POINT
            outcome = f.run()
            self.assertEqual(len(results), 1)
            print('vanished target: radius', results[0]['radius'], 'MAD', results[0]['mad'], 'clicks', len(f.clicks))
            self.assertFalse(f.clicks)
            self.assertEqual(outcome['stale_reason'], 'patch_pixels_changed')

    def test_confirmation_preserves_risk_and_exact_step(self):
        for lines in (False, True):
            for src in ('review', 'goal', 'reason', 'uia'):
                f = Board(lines, 'uia' if src == 'uia' else 'local', reason='delete' if src in ('reason', 'uia') else 'pin')
                goal = 'delete' if src == 'goal' else 'board'
                f.dc.confirm_high_risk = False
                f.review = lambda: dict(POINT, high_risk=src == 'review')
                first = f.run(goal)
                self.assertEqual(first['status'], 'need_confirm', first)
                self.assertFalse(f.clicks)
                token = first['confirmation_token']
                result = f.run(goal, confirmed=True, confirmation_token=token)
                self.assertTrue(result['ok'], result)
                self.assertFalse(f.run(goal, confirmed=True, confirmation_token=token)['ok'])
                self.assertEqual((f.hits, len(f.clicks), len(f.tiles)), (1, 1, int(src != 'uia')))

    def test_budget_across_rounds_and_batch(self):
        for lines in (False, True):
            # 1) Same round/batch MUST still allow at most 1 look_closer (2nd in same round refused)
            f = Board(lines, 'local')
            if lines:
                f.replies[0] += command(lines, 'no_selector') + 'type tail\n'
            else:
                f.replies[0]['steps'].extend([command(False)['steps'][0], dict(action='type_text', text='tail')])
            self.assertFalse(f.run()['ok'])
            self.assertEqual((len(f.tiles), f.hits, f.inputs), (1, 1, ['click_at']))

            # 2) Across rounds: allowed on demand within task budget, refused once task budget is exhausted
            f2 = Board(lines, 'local')
            f2.replies.insert(1, command(lines, 'no_selector'))
            self.assertTrue(f2.run()['ok'])
            self.assertEqual((len(f2.tiles), f2.hits, f2.inputs), (2, 2, ['click_at', 'click_at']))

            f3 = Board(lines, 'local')
            f3.ga._max_reviews_per_task = 1
            f3.replies.insert(1, command(lines, 'no_selector'))
            self.assertFalse(f3.run()['ok'])
            self.assertEqual((len(f3.tiles), f3.hits, f3.inputs), (1, 1, ['click_at']))

    def test_wire_routes_nested_usage_and_no_post_retry(self):
        for lines in (False, True):
            for api in ('gemini', 'chat_completions', 'responses'):
                for status in (200, 400, 429):
                    f = Board(lines, 'local')
                    f.ga._vision_caller = None
                    f.ga._profile_requests = True
                    f.ga.config.base_url = f.ga.config.openai_base_url = URL
                    f.ga._resolve_openai_api_key = lambda: ('', 'none')
                    if api != 'gemini':
                        f.ga.config.provider = 'openai_compat'
                        f.ga.config.openai_api_format = api
                    requests = []
                    def post(endpoint, *, body, headers, **kw):
                        req = json.loads(body)
                        review = headers['Accept'] == 'application/json'
                        requests.append((endpoint, req, review))
                        if review:
                            text = json.dumps(POINT)
                        elif len(requests) == 1:
                            text = command(True) if lines else json.dumps(command(False))
                        else:
                            text = 'done ok\n'
                        if api == 'gemini':
                            data = dict(candidates=[dict(content=dict(parts=[dict(text=text)]))])
                        elif api == 'responses':
                            data = dict(output_text=text) if review else dict(type='response.output_text.delta', delta=text)
                        else:
                            data = dict(choices=[{'message' if review else 'delta': dict(content=text)}])
                        if review:
                            data['usage'] = dict(total_tokens=5)
                            resp = Reply(json.dumps(data).encode())
                            resp.status = status
                        else:
                            resp = Reply(b'data: ' + json.dumps(data).encode() + b'\ndata: {"usage":{"total_tokens":11}}\n')
                        return None, resp, resp.close
                    with patch.object(gui, 'open_abortable_http', post):
                        result = f.run('private goal')
                    self.assertEqual(result['ok'], status == 200, (api, result))
                    self.assertEqual([item[2] for item in requests], [False, True] + [False] * int(status == 200))
                    endpoint, req, _ = requests[1]
                    self.assertEqual(endpoint.split(':streamGenerate')[0].split(':generate')[0], requests[0][0].split(':streamGenerate')[0])
                    self.assertNotIn('private goal', str(req))
                    self.assertIn(gui._REVIEW_SYSTEM, str(req))
                    if api == 'gemini':
                        encoded = req['contents'][0]['parts'][1]['inlineData']['data']
                    elif api == 'responses':
                        encoded = req['input'][0]['content'][1]['image_url'].split(',')[1]
                    else:
                        encoded = req['messages'][1]['content'][1]['image_url']['url'].split(',')[1]
                    with Image.open(BytesIO(base64.b64decode(encoded))) as img:
                        self.assertEqual(img.size, (512, 512))
                    metrics = f.ga._task_metrics
                    self.assertEqual((len(metrics.requests), metrics.request_retries), (len(requests), 0))
                    if status == 200:
                        self.assertEqual([r.get('total') for r in metrics.requests], [11, 5, None])
                    self.assertEqual((f.hits, len(f.inputs)), (int(status == 200),) * 2)


if __name__ == '__main__':
    unittest.main(verbosity=2)
