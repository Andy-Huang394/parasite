"""D4: inspect actual in-memory POSTs. --compare takes a trusted pre-D4 source directory."""
import base64
from collections import Counter
from io import BytesIO
import json
from pathlib import Path
import sys
from time import perf_counter_ns
from types import ModuleType
import unittest
from unittest.mock import Mock, patch

from PIL import Image
from verify_gui_look_closer import Board, IMAGE, URL, Reply, da, gui, gui_percentiles, isolated, locate_green
import screen_frames as sf


APIS = ('gemini', 'chat_completions', 'responses')
CHANGED = IMAGE.copy()
CHANGED.paste('red', (818, 378, 834, 394))


def parts(req):
    assert 'tools' not in req
    if 'contents' in req:
        user, image, *extra = req['contents'][0]['parts']
        assert len(extra) <= 1
        return req['systemInstruction']['parts'][0]['text'], user['text'], image['inlineData']['data']
    if 'input' in req:
        user, image, *extra = req['input'][0]['content']
        assert len(extra) <= 1
        system = req['instructions']
    else:
        user, image, *extra = req['messages'][1]['content']
        assert len(extra) <= 1
        system = req['messages'][0]['content']
        image = image['image_url']
        image = dict(image, image_url=image['url'])
    assert image['detail'] == 'high'
    return system, user['text'], image['image_url'].split(',')[1]


class Wire(Board):
    def __init__(self, api, path, lines=True, *, planner=gui, frames=sf, overlay=True):
        super().__init__(lines, 'normal' if path == 'chain' else path)
        self.api, self.planner, self.path = api, planner, path
        self.posts, self.verified = [], False
        self.dc._overlay_manager = Mock() if overlay else None
        self.screen = frames.ScreenVisionManager(window_provider=lambda: [self.window()],
                                                 grabber=lambda *a, **kw: CHANGED if self.hits else IMAGE)
        self.ga = planner.GuiAgentManager(desktop_actions=self.dc, screen_vision=self, uia_locator=self.locate,
                                         allow_external=False, enable_fast_path=False, profile_requests=True)
        self.ga._resolve_api_key = self.ga._resolve_openai_api_key = lambda **kw: ('', 'none')
        cfg = self.ga.config
        cfg.base_url = cfg.openai_base_url = URL
        if api != 'gemini':
            cfg.provider = 'openai_compat'
            cfg.openai_api_format = api
        if path == 'chain':
            self.replies.appendleft('press ctrl+f\n')

    def capture(self, **kw):
        self.frames += 1
        cap = self.screen.capture(**kw)
        self.meta = cap['capture_meta']
        if self.hits:
            self.verified = self.path != 'chain' or self.inputs == ['send_hotkey', 'click_at']
        return cap

    def post(self, endpoint, *, body, headers, **kw):
        assert endpoint.startswith(URL)
        review = headers['Accept'] == 'application/json'
        self.posts.append((body, review))
        if review:
            crop = base64.b64decode(parts(json.loads(body))[2])
            text = json.dumps(locate_green(crop))
        else:
            value = self.replies.popleft()
            text = value if isinstance(value, str) else json.dumps(value)
        if self.api == 'gemini':
            data = dict(candidates=[dict(content=dict(parts=[dict(text=text)]))])
        elif self.api == 'responses':
            data = dict(output_text=text) if review else dict(type='response.output_text.delta', delta=text)
        else:
            data = dict(choices=[{'message' if review else 'delta': dict(content=text)}])
        reply = Reply((('' if review else 'data: ') + json.dumps(data) + '\n').encode())
        return None, reply, reply.close

    def sample(self):
        with patch.object(self.planner, 'open_abortable_http', self.post):
            start = perf_counter_ns()
            result = self.run('先查找再点图钉' if self.path == 'chain' else '点击图钉')
            self.elapsed = (perf_counter_ns() - start) / 1e6
        expected = 'failed' if self.path == 'overlap' else 'done'
        assert result['status'] == expected, result
        assert self.ga._task_metrics.request_retries == 0
        assert len(self.posts) == len(self.ga._task_metrics.requests) == self.frames + int(self.path in ('review', 'local'))
        assert self.frames == 1 + (expected == 'done') + (self.path == 'chain')
        assert len(self.clicks) == int(expected == 'done')
        assert self.verified == (expected == 'done' and self.path != 'fallback')
        self.counts = Counter(requests=len(self.posts), accepted=int(self.verified), hits=self.hits,
                              miss=len(self.clicks)-self.hits, confirm=int(expected == 'need_confirm'),
                              refused=int(expected == 'failed'))
        self.pixels = []
        self.text_estimate = 0
        for index, (body, review) in enumerate(self.posts):
            system, prompt, encoded = parts(json.loads(body))
            jpeg = base64.b64decode(encoded, validate=True)
            with Image.open(BytesIO(jpeg)) as img:
                self.pixels.append((review, img.size, img.tobytes()))
                if review:
                    assert system == gui._REVIEW_SYSTEM and '点击图钉' not in prompt
                elif self.verified and index == len(self.posts) - 1:
                    r, g, _ = img.getpixel((round(img.width * .51625), round(img.height * .4825)))
                    assert r > g + 80
            text = system + prompt
            self.counts.update(text=len(text.encode()), jpeg=len(jpeg), b64=len(encoded), body=len(body))
            # Separate rough text heuristic, never image tokens or provider usage.
            ascii_chars = sum(ch.isascii() for ch in text)
            self.text_estimate += len(text) - ascii_chars + (ascii_chars + 3) // 4
        return self


class ContextTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(isolated())
        cls.enterClassContext(patch.object(da, '_user32', None, create=True))
        cls.enterClassContext(patch.object(gui, 'open_abortable_http', side_effect=AssertionError('transport')))

    def test_live_setup_not_per_round(self):
        from gemini_live_client import GeminiLiveClient, GeminiLiveConfig
        setup = GeminiLiveClient(GeminiLiveConfig(), allow_external=False).build_setup_payload()['setup']
        tools = setup['tools'][0]['functionDeclarations']
        self.assertCountEqual([tool['name'] for tool in tools], ['operate_desktop', 'quick_desktop_action',
                              'look_at_screen', 'dispatch_to_orca', 'check_orca_progress', 'steer_or_cancel_orca'])
        self.assertEqual(tools[0]['behavior'], 'NON_BLOCKING')
        self.assertTrue({'goal', 'confirmed', 'confirmation_token', 'selection_token', 'window_index', 'hwnd'}
                        <= tools[0]['parameters']['properties'].keys())
        print('Live declarations bytes per setup', len(json.dumps(tools, ensure_ascii=False).encode()))

    def test_wire_capabilities_and_budget(self):
        for api in APIS:
            for overlay in (True, False):
                w = Wire(api, 'local', overlay=overlay).sample()
                first, review, last = [parts(json.loads(body)) for body, _ in w.posts]
                for system, prompt, _ in (first, last):
                    self.assertEqual('clear_annotate' in system, overlay)
                    for term in ('@uia', 'automation_id', '@look_closer', '"look_closer":12', 'confirm',
                                 '付款', '转账', '下单', '删除', '卸载', '清空数据', '对外发送', '关闭窗口', '下一轮', '禁止猜点'):
                        self.assertIn(term, system)
                    self.assertNotIn('app_hint', prompt)
                    self.assertEqual(prompt.count('-1350'), 1)
                self.assertNotIn('candidates', last[1])
                self.assertIn('look_closer', last[1])
                self.assertIn('已用', last[1])
                self.assertNotIn('已用', first[1])
                self.assertNotIn('已执行历史', review[1])
                self.assertLess(len(first[0].encode()), 3716)

    def test_history_retains_observations_and_distinct_bounds(self):
        ok = dict(round=1, thought='观察到蓝色按钮', steps=[dict(action='click', x_norm=12, y_norm=34)],
                  completed_steps=1, ok=True, stale_target=False, error_code='', error='')
        bad = dict(ok, round=2, completed_steps=0, ok=False, stale_target=True, error_code='stale_target', error='changed')
        cap = dict(scope='screen', capture_meta=dict(bbox_list=[0, 0, 1920, 1080], bbox=[10, 20, 300, 400]))
        prompt = gui.GuiAgentManager._build_round_prompt(goal='goal', app_hint='Board', round_idx=3, max_rounds=6,
                                                        cap=cap, history=[ok, bad])
        self.assertIn('Board', prompt)
        self.assertIn('1920', prompt)
        self.assertIn('300', prompt)
        self.assertIn(json.dumps(bad, ensure_ascii=False), prompt)
        self.assertIn('观察到蓝色按钮', prompt)
        self.assertNotIn('"error": ""', prompt)
        self.assertIn('error', ok)

    def test_declared_actions_parse_and_dispatch(self):
        w = Wire('gemini', 'normal').sample()
        system = parts(json.loads(w.posts[0][0]))[0]
        for command, action in [('click 10 20', 'click'), ('double 10 20', 'double_click'), ('right 10 20', 'right_click'),
                                ('type "word" enter clear', 'type_text'), ('press ctrl+f', 'hotkey'), ('scroll -480', 'scroll'),
                                ('drag 1 2 3 4', 'drag'), ('open Board', 'open_app'), ('focus Board', 'focus_window'),
                                ('url https://example.invalid', 'open_url'), ('search pin', 'web_search'),
                                ('window maximize', 'window_action'), ('annotate box 1 2 3 4 "pin"', 'annotate'),
                                ('clear_annotate', 'annotate'), ('wait 50', 'wait')]:
            self.assertIn(command.split()[0], system)
            self.assertEqual(gui.parse_line_command(command)['step']['action'], action)
        for verb in ('confirm', 'done', 'failed'):
            self.assertIn(verb, system)
            self.assertEqual(gui.parse_line_command(verb + ' message')['kind'], verb)
        for example in (next(line for line in system.splitlines() if line.startswith('click ') and '@uia' in line),
                        next(line for line in system.splitlines() if line.startswith('{') and 'uia_target' in line)):
            board = Board(True, 'uia')
            board.replies[0] = example + '\n'
            self.assertTrue(board.run()['ok'])
            self.assertEqual((board.hits, len(board.lookups), board.inputs), (1, 1, ['click_at']))

    def test_overlay_contract_and_terminal_commands(self):
        for available in (True, False):
            board = Board(True, 'normal')
            board.dc._overlay_manager = overlay = Mock() if available else None
            if available:
                overlay.annotate.return_value = dict(ok=True)
            board.replies[0] = 'annotate box 10 20 30 40 "pin"\n'
            result = board.run()
            self.assertEqual(result['ok'], available)
            if available:
                self.assertEqual(overlay.annotate.call_args.kwargs['action'], 'draw_box')
            else:
                self.assertIn('overlay_unavailable', str(result))
        for verb, status in [('confirm', 'need_confirm'), ('failed', 'failed'), ('done', 'done')]:
            board = Board(True)
            board.replies[0] = verb + ' message\nclick 500 500\n'
            self.assertEqual(board.run()['status'], status)
            self.assertFalse(board.inputs)

    def test_unmarked_control_and_conflicts(self):
        for lines in (True, False):
            for path in ('chain', 'uia', 'review', 'overlap', 'fallback'):
                Wire('responses', path, lines).sample()
        board = Board(True)
        board.scope = 'screen'
        with patch.object(board.ga, '_vision_caller', wraps=board.vision) as caller:
            self.assertEqual(board.run()['status'], 'failed')
            self.assertIn('不支持局部复核', caller.call_args.kwargs['prompt_text'])
            self.assertFalse(board.inputs)

    def test_jpeg_pixels_and_signature(self):
        self.assertTrue(sf._encode_image_to_jpeg(IMAGE, max_width=1600, optimize_jpeg=True) ==
                        sf._encode_image_to_jpeg(IMAGE, max_width=1600))
        for image in (IMAGE, Image.effect_noise((950, 630), 65).convert('RGB')):
            manager = sf.ScreenVisionManager(grabber=lambda *a, **kw: image,
                                             window_provider=lambda: [dict(hwnd=42, rect=(0, 0, *image.size), title='Board')])
            for q in (30, 70, 95):
                def capture(trigger):
                    cap = manager.capture(trigger=trigger, scope='window', grid_overlay=True, max_width=1067, jpeg_quality=q)
                    return cap['jpeg_bytes'], manager._dedupe_state['last_thumb']
                ref, thumb = capture('tool_look_at_screen')
                out, thumb2 = capture('gui_agent')
                self.assertEqual(thumb, thumb2)
                with Image.open(BytesIO(ref)) as a, Image.open(BytesIO(out)) as b:
                    self.assertTrue(a.size == b.size and a.quantization == b.quantization and a.tobytes() == b.tobytes())
                if image is IMAGE and q == 70:
                    self.assertLess(len(out), len(ref))


def compare(folder):
    with isolated(), patch.dict(sys.modules), patch.object(da, '_user32', None, create=True):
        for name in ('screen_frames', 'gui_agent'):
            path = Path(folder) / (name + '.py')
            sys.modules[name] = mod = ModuleType(name)
            mod.__file__ = str(path)
            exec(compile(path.read_bytes(), str(path), 'exec'), mod.__dict__)
        sources = {'D3': dict(planner=sys.modules['gui_agent'], frames=sys.modules['screen_frames']), 'current': {}}
        text_estimates = Counter()
        for path in ('normal', 'chain', 'uia', 'local', 'review', 'overlap', 'fallback'):
            totals, times = {k: Counter() for k in sources}, {k: [] for k in sources}
            for i in range(-2, 12):
                pair = []
                for key in (list(sources) if i % 2 else reversed(sources)):
                    w = Wire(APIS[i % 3], path, lines=bool(i % 2), **sources[key]).sample()
                    pair.append(w.pixels)
                    if i >= 0:
                        totals[key].update(w.counts)
                        text_estimates[key] += w.text_estimate
                        times[key].append(w.elapsed)
                assert pair[0] == pair[1], path
            for key in sources:
                print(path, key, dict(totals[key]), 'ms', gui_percentiles(times[key]))
            for field in ('text', 'jpeg', 'body'):
                assert totals['current'][field] < totals['D3'][field], (path, field)
        print('rough text-only estimate; not billed usage', dict(text_estimates))


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == '--compare':
        compare(sys.argv[2])
    else:
        unittest.main(verbosity=2)
