"""D1: synthetic pixels only. No native capture/window enumeration, input or external calls."""
import ctypes
import math
import os
from pathlib import Path
from statistics import median
import sys
from time import perf_counter_ns
import unittest
from unittest.mock import Mock, patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import screen_frames as sf
from desktop_actions import DesktopActionManager, NullBlockedDesktopExecutor
from screen_overlay import OverlayAnnotation, render_annotations_rgba, render_virtual_cursor_rgba


# Synthetic physical coordinates, including negative origins. Spans are half-open, not an HWND box.
LEFT, TOP = -480, -70
SIZE = (640, 360)
APP = dict(hwnd=17, title='Board', pid=10, rect=(LEFT, TOP, LEFT + 640, TOP + 360))
ORB = dict(hwnd=18, title='parasite', pid=11, rect=(-258, 58, -154, 162))
POINT = (LEFT + 320, TOP + 180)


def circle(x, y, radius=31):
    spans = []
    for dy in range(-radius, radius + 1):
        dx = math.isqrt(radius ** 2 - dy ** 2)
        spans.append((x - dx, y + dy, x + dx + 1, y + dy + 1))
    return tuple(spans)


class Board:
    def __init__(self):
        self.frame = Image.new('RGB', SIZE, 'black')
        self.region = ()
        self.calls = 0
        self.fail = False
        self.vision = sf.ScreenVisionManager(window_provider=lambda: [ORB, APP], self_pid=11)
        self.ex = NullBlockedDesktopExecutor()
        self.ex.list_windows = lambda _: [ORB, APP]
        self.ex.window_at_point = lambda x, y: APP
        self.ex.get_foreground_window = lambda **kw: APP
        self.ex.click_at = Mock(return_value=dict(ok=True))
        self.ex.hide_window = Mock(return_value=True)
        self.ex.show_window_noactivate = Mock(return_value=True)
        self.dc = DesktopActionManager(executor=self.ex, self_pid=11, compare_patch_at=self.vision.compare_patch_at,
                                       get_last_capture_meta=self.vision.get_last_capture_meta)

    def grab(self, bbox, *, all_screens, include_layered_windows=False):
        assert all_screens and not include_layered_windows
        self.calls += 1
        if self.fail:
            raise OSError('private detail')
        if bbox is None:
            return self.frame.copy()
        l, t, r, b = bbox
        return self.frame.crop((l - LEFT, t - TOP, r - LEFT, b - TOP))

    def paint(self, light, offset=44, *, changed=False):
        self.frame = Image.new('RGB', SIZE, 'black')
        if changed:
            self.frame.paste('white', (302, 144, 398, 216))
        self.region = circle(POINT[0] - offset, POINT[1])
        if light:
            for l, t, r, b in self.region:
                self.frame.paste('white', (l - LEFT, t - TOP, r - LEFT, b - TOP))

    def capture(self, **kw):
        result = self.vision.capture(scope='window', dedupe=False, **kw)
        assert result['ok'], result.get('error_code')
        return result

    def click(self):
        return self.dc.desktop_click(500, 500, scope='window', explicit_bbox=APP['rect'], explicit_scope='window')


native_region = getattr(sf, "_top_orb_region", None)


class Interference(unittest.TestCase):
    def setUp(self):
        self.b = b = Board()
        self.enterContext(patch.object(sf, '_user32', None, create=True))
        self.enterContext(patch.object(sf, 'ensure_dpi_awareness', lambda: None))
        self.enterContext(patch.object(sf, 'get_virtual_screen_rect_win32', lambda: APP['rect']))
        self.enterContext(patch.object(sf, 'enumerate_windows_z_order_win32', side_effect=AssertionError('native')))
        self.enterContext(patch.object(sf, '_top_orb_region', lambda: b.region, create=True))
        self.enterContext(patch.object(sf.ImageGrab, 'grab', b.grab))

    def test_metrics(self):
        b = self.b
        fp = fn = settle_fp = settle_fn = 0
        durations = {key: [] for key in ('capture', 'patch', 'poll')}
        for i in range(-2, 20):
            for changed in (False, True):
                b.paint(i % 2, 43 + i % 5)
                start = perf_counter_ns()
                b.capture()
                captured = perf_counter_ns()
                b.paint(not i % 2, 43 + i % 5, changed=changed)
                start_patch = perf_counter_ns()
                result = b.vision.compare_patch_at(*POINT)
                patched = perf_counter_ns()
                poll = b.vision.wait_for_screen_settle(mock_fast=True)
                end = perf_counter_ns()
                self.assertTrue(result['ok'] and poll['ok'])
                if i < 0:
                    continue
                fp += not changed and result['changed']
                fn += changed and not result['changed']
                settle_fp += not changed and poll['changed_seen']
                settle_fn += changed and not poll['changed_seen']
                durations['capture'].append((captured - start) / 1e6)
                durations['patch'].append((patched - start_patch) / 1e6)
                durations['poll'].append((end - patched) / 1e6)
        print(f'patch FP={fp}/20 FN={fn}/20 poll FP={settle_fp}/20 FN={settle_fn}/20')
        for key, data in durations.items():
            print(f'{key} n={len(data)} median/p95={median(data):.4f}/{sorted(data)[37]:.4f} ms')
        self.assertEqual((fp, fn, settle_fp, settle_fn), (0, 0, 0, 0))

    def test_dodge(self):
        b = self.b
        b.paint(True, 0)
        b.capture()
        b.ex.window_at_point = Mock(side_effect=[ORB, APP])
        res = b.click()
        print('covered: stale=', res.get('stale_target', False), 'clicks=', b.ex.click_at.call_count)
        self.assertTrue(res.get('stale_target'))
        b.ex.click_at.assert_not_called()

    def test_failed_patch(self):
        b = self.b
        b.capture()
        b.fail = True
        res = b.click()
        print('failed patch: stale=', res.get('stale_target', False), 'clicks=', b.ex.click_at.call_count)
        self.assertTrue(res.get('stale_target'))
        self.assertNotIn('private detail', str(res))
        b.ex.click_at.assert_not_called()

    def test_boundary(self):
        b = self.b
        b.frame.paste('white', (0, 0, 32, 32))
        b.capture()
        live = b.vision.compare_patch_at(LEFT, TOP)
        print('unchanged corner MAD=', live['mad'])
        self.assertTrue(live['ok'] and not live['changed'])
        b.frame.paste('black', (0, 0, 32, 32))
        self.assertTrue(b.vision.compare_patch_at(LEFT, TOP)['changed'])
        self.assertFalse(b.vision.compare_patch_at(LEFT - 1, TOP)['ok'])


    def test_exact_region_and_dedupe(self):
        b = self.b
        b.paint(True)
        frame = b.capture(grid_overlay=False)
        b.paint(False)
        self.assertTrue(b.vision.capture(scope='window', dedupe=True)['deduped'])
        self.assertNotIn('_orb_runs', str(frame['capture_meta']))
        self.assertEqual(frame['jpeg_bytes'], b.capture(grid_overlay=False)['jpeg_bytes'])
        # Inside the host canvas but outside the circular HRGN: must still see the app.
        b.frame.paste('white', (308, 155, 328, 176))
        self.assertTrue(b.vision.compare_patch_at(*POINT)['changed'])
        self.assertEqual(b.click()['stale_reason'], 'patch_pixels_changed')
        b.ex.click_at.assert_not_called()

    def test_occlusion_and_moving_region(self):
        b = self.b
        for offset in (0, 35, 36):
            b.paint(False, offset)
            b.capture()
            self.assertFalse(b.vision.compare_patch_at(*POINT)['ok'])
        b.paint(False)
        b.capture()
        b.region = ()
        self.assertTrue(b.click()['stale_target'])
        with patch.object(sf, '_top_orb_region', side_effect=[(), circle(*POINT)]):
            b.capture()
        self.assertTrue(b.click()['stale_target'])
        b.ex.click_at.assert_not_called()

    def test_untrusted_or_large_region(self):
        b = self.b
        for runs in [(APP['rect'],), circle(*POINT, radius=100)]:
            b.region = runs
            b.frame.paste('black', (0, 0, *SIZE))
            b.capture()
            b.frame.paste('white', (250, 110, 390, 250))
            self.assertTrue(b.vision.wait_for_screen_settle(mock_fast=True)['changed_seen'])
            self.assertTrue(b.click()['stale_target'])
        b.ex.click_at.assert_not_called()

    def test_host_enters_during_virtual_glide(self):
        b = self.b
        b.capture()
        b.ex.window_at_point = Mock(side_effect=[APP, ORB])
        b.dc._overlay_manager = Mock()
        b.dc._overlay_manager.animate_cursor_to.return_value = dict(ok=True, glided=True)
        self.assertTrue(b.click().get('stale_target'))
        b.ex.click_at.assert_not_called()

    def test_no_region_preserves_pixels(self):
        b = self.b
        b.frame = Image.linear_gradient('L').resize(SIZE).convert('RGB')
        result = b.capture(grid_overlay=False)
        self.assertEqual(result['jpeg_bytes'], sf._encode_image_to_jpeg(b.frame)[0])
        self.assertTrue(b.click()['ok'])
        self.assertEqual(b.calls, 2)

    def test_recheck_after_dodge(self):
        b = self.b
        b.capture()
        for exposed in [None, dict(APP, hwnd=73), APP]:
            b.ex.window_at_point = Mock(side_effect=[ORB, exposed])
            b.frame.paste('white', (300, 160, 340, 200))
            self.assertTrue(b.click()['stale_target'])
        b.ex.click_at.assert_not_called()
        b.frame.paste('black', (300, 160, 340, 200))
        b.ex.window_at_point = Mock(side_effect=[ORB, APP])
        self.assertTrue(b.click()['parasite_dodged'])
        self.assertEqual(b.ex.show_window_noactivate.call_count, 4)
        b.ex.click_at.assert_called_once()

    def test_missing_or_inconsistent_evidence(self):
        b = self.b
        self.assertFalse(b.vision.compare_patch_at(*POINT)['ok'])
        b.capture()
        with patch.object(sf.ImageGrab, 'grab', return_value=Image.new('RGB', (1, 1))):
            self.assertTrue(b.click()['stale_target'])
        for result in [None, {}, dict(ok=True, skipped=True, changed=False), dict(ok=True), TypeError()]:
            b.dc._compare_patch_at = Mock(return_value=result, side_effect=result if isinstance(result, Exception) else None)
            self.assertTrue(b.click()['stale_target'])
        b.ex.click_at.assert_not_called()

    def test_master_switch_invalidates_evidence(self):
        b = self.b
        b.capture()
        b.vision.update_settings(screen_vision_enabled=False)
        self.assertFalse(b.vision.compare_patch_at(*POINT)['ok'])
        self.assertFalse(b.vision.wait_for_screen_settle(mock_fast=True)['ok'])
        self.assertTrue(b.click()['stale_target'])
        self.assertEqual(b.calls, 1)

    def test_failed_observation_invalidates_evidence(self):
        b = self.b
        b.capture()
        b.fail = True
        self.assertFalse(b.vision.capture()['ok'])
        b.fail = False
        self.assertTrue(b.click()['stale_target'])
        b.ex.click_at.assert_not_called()

    def test_uncertain_topmost_host_veto_only(self):
        b = self.b
        host = dict(ORB, pid=os.getpid(), class_name=f'OrcaVoiceFramelessHost_{os.getpid()}_2', ex_style=0x08000008)
        b.vision._window_provider = lambda: [APP, host]
        b.capture()
        self.assertFalse(b.vision.compare_patch_at(*POINT)['ok'])
        b.frame.paste('white', (225, 130, 320, 224))
        self.assertTrue(b.vision.wait_for_screen_settle(mock_fast=True)['changed_seen'])

    def test_sensitive_block(self):
        b = self.b
        b.vision._window_provider = lambda: [ORB, dict(APP, title='1Password')]
        self.assertTrue(b.vision.capture()['blocked'])
        self.assertFalse(b.vision.wait_for_screen_settle(mock_fast=True)['ok'])
        self.assertEqual(b.calls, 0)

    def test_screen_scope_and_negative_origin(self):
        b = self.b
        b.paint(True)
        self.assertTrue(b.vision.capture(scope='screen')['ok'])
        b.paint(False)
        self.assertEqual(b.vision.compare_patch_at(*POINT)['mad'], 0)
        self.assertFalse(b.vision.wait_for_screen_settle(scope='screen', mock_fast=True)['changed_seen'])
        b.region = circle(LEFT, TOP)
        b.capture()
        self.assertFalse(b.vision.compare_patch_at(LEFT, TOP)['ok'])
        self.assertTrue(b.vision.compare_patch_at(LEFT + 639, TOP + 359)['ok'])

    def test_settle_clock(self):
        b = self.b
        for changing in [False, True]:
            b.paint(False)
            b.capture()
            clock = Mock()
            now = 0.0
            clock.time = clock.monotonic = clock.perf_counter = lambda: now
            def tick(delay):
                nonlocal now
                now += delay
                bright = round(now * 20) % 2 == 1
                b.paint(bright, changed=changing and bright)
            clock.sleep = tick
            with patch.object(sf, 'time', clock):
                res = b.vision.wait_for_screen_settle(quiet_ms=100, max_settle_ms=250, poll_interval_ms=50)
            print('clock changing=', changing, 'settled=', res['settled'], 'ms=', res['elapsed_ms'])
            self.assertEqual(res['settled'], not changing)
            self.assertEqual(res['changed_seen'], changing)
            self.assertEqual(res['elapsed_ms'], 250 if changing else 100)

    def test_layered_risk_only(self):
        # Force-composite rendered layers as a risk probe, NOT evidence Pillow captured either.
        b = self.b
        b.capture()
        x, y = POINT
        cursor = render_virtual_cursor_rgba(ripple_progress=.3)
        ann = OverlayAnnotation('mock', 'draw_box', x-23, y-23, x+23, y+23, '', (255, 255, 255),
                                '#ffffff', 'window', 0, 10, 10)
        box = render_annotations_rgba([ann], APP['rect'])
        for name, layer, pos in [('cursor', cursor, (276, 136)), ('annotation', box, (0, 0))]:
            b.frame.paste('black', (0, 0, *SIZE))
            b.frame.paste(layer, pos, layer)
            result = b.vision.compare_patch_at(*POINT)
            print(name, 'simulated MAD=', result['mad'], 'changed=', result['changed'])
            self.assertGreater(result['mad'], 0)
            b.frame.paste('white', (302, 162, 338, 198))
            self.assertTrue(b.vision.compare_patch_at(*POINT)['changed'])

    @unittest.skipUnless(os.name == 'nt', 'GDI memory region only')
    def test_region_reader(self):
        # Real GDI HRGN in RAM; all HWND and User32 operations are fakes.
        api = Mock()
        api.GetTopWindow.return_value = 1
        api.IsIconic.return_value = 0
        api.GetWindowLongW.return_value = 0x08000008
        api.GetWindowThreadProcessId.side_effect = lambda h, p: setattr(p._obj, 'value', os.getpid())
        api.GetClassNameW.side_effect = lambda h, n, z: setattr(n, 'value', f'OrcaVoiceFramelessHost_{os.getpid()}_1')
        def bounds(h, p):
            p._obj.left, p._obj.top, p._obj.right, p._obj.bottom = ORB['rect']
            return True
        api.GetWindowRect.side_effect = bounds
        gdi = sf._gdi32
        gdi.CreateEllipticRgn.restype = ctypes.c_void_p
        gdi.CombineRgn.argtypes = [ctypes.c_void_p] * 3 + [ctypes.c_int]
        ellipse = gdi.CreateEllipticRgn(20, 20, 84, 84)
        self.assertTrue(ellipse)
        try:
            api.GetWindowRgn.side_effect = lambda h, r: gdi.CombineRgn(r, ellipse, None, 5)
            with patch.object(sf, '_user32', api):
                runs = native_region()
                self.assertGreater(len(runs), 1)
                self.assertTrue(sf._clip_runs(runs, (-207, 109, -206, 110)))
                self.assertFalse(sf._clip_runs(runs, (-238, 78, -237, 79)))
                api.GetWindowRgn.side_effect = None
                api.GetWindowRgn.return_value = 0
                self.assertEqual(native_region(), (ORB['rect'],))
                api.GetWindowLongW.return_value |= 0x80000
                api.GetWindow.return_value = 0
                self.assertEqual(native_region(), ())
                api.GetWindowThreadProcessId.side_effect = None
                self.assertEqual(native_region(), ())
        finally:
            gdi.DeleteObject(ellipse)


if __name__ == '__main__':
    unittest.main(verbosity=2)
