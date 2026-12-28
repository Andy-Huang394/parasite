"""Opt-in Windows UIA acceptance: python -B tests/verify_gui_uia_native.py --native

Only our two non-activating synthetic windows are allowed as UIA roots. No desktop
capture, model, network or input. Cold calls include PowerShell startup; final reap is measured separately.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, ExitStack
import ctypes as c
from ctypes import wintypes as w
import json
import math
from pathlib import Path
import statistics
import sys
import time
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import gui_agent as gui


@contextmanager
def windows():
    user = c.WinDLL("user32", use_last_error=True)
    user.CreateWindowExW.argtypes = [w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD, *([c.c_int] * 4),
                                    w.HWND, w.HMENU, w.HINSTANCE, w.LPVOID]
    user.CreateWindowExW.restype = w.HWND
    user.SetThreadDpiAwarenessContext.argtypes = [w.HANDLE]
    user.SetThreadDpiAwarenessContext.restype = w.HANDLE
    user.GetWindowRect.argtypes = [w.HWND, c.POINTER(w.RECT)]
    user.SetLayeredWindowAttributes.argtypes = [w.HWND, w.DWORD, w.BYTE, w.DWORD]
    user.SetWindowPos.argtypes = [w.HWND, w.HWND, *([c.c_int] * 4), w.UINT]
    user.DestroyWindow.argtypes = [w.HWND]
    user.PeekMessageW.argtypes = [c.POINTER(w.MSG), w.HWND, w.UINT, w.UINT, w.UINT]
    user.DispatchMessageW.argtypes = [c.POINTER(w.MSG)]
    user.DispatchMessageW.restype = c.c_ssize_t

    def check(value):
        if not value:
            raise c.WinError(c.get_last_error())
        return value

    def rect(hwnd):
        r = w.RECT()
        check(user.GetWindowRect(hwnd, c.byref(r)))
        return [r.left, r.top, r.right, r.bottom]

    with ExitStack() as cleanup:
        previous = check(user.SetThreadDpiAwarenessContext(-4))  # physical coordinates
        cleanup.callback(user.SetThreadDpiAwarenessContext, previous)
        roots = []
        buttons = {}
        for key, names in (("A", ["中文唯一", "重复", "重复", "同名"]), ("B", ["同名", "仅乙窗"])):
            # WS_EX_NOACTIVATE | TOOLWINDOW | LAYERED | TRANSPARENT; WS_POPUP.
            root = check(user.CreateWindowExW(0x080800A0, "STATIC", "A2-" + key, 0x80000000,
                                              -24000, -24000, 480, 320, None, None, None, None))
            cleanup.callback(lambda h=root: check(user.DestroyWindow(h)))
            roots.append(root)
            check(user.SetLayeredWindowAttributes(root, 0, 0, 2))  # alpha=0 before showing
            for i, name in enumerate(names):
                child = check(user.CreateWindowExW(0, "BUTTON", name, 0x50000000, 40 + i * 30,
                                                   24 + i * 64, 160, 40, root, 101 + i, None, None))
                buttons[key, i] = child
            # SWP_SHOWWINDOW | NOACTIVATE | NOZORDER | NOMOVE | NOSIZE
            check(user.SetWindowPos(root, None, 0, 0, 0, 0, 0x57))
        assert len(set(roots + list(buttons.values()))) == 2 + len(buttons)
        assert rect(roots[0]) == rect(roots[1])  # foreign controls also fit in frame A
        msg = w.MSG()

        def pump():
            for root in roots:
                while user.PeekMessageW(c.byref(msg), root, 0, 0, 1):
                    user.DispatchMessageW(c.byref(msg))

        yield roots, buttons, {h: rect(h) for h in roots + list(buttons.values())}, pump


class SyntheticIO:
    desktop_control_enabled = True
    default_scope = "window"

    def __init__(self, root, bbox):
        self.root, self.bbox, self.calls = root, bbox, []

    def capture(self, **kwargs):
        l, t, r, b = self.bbox
        return {"ok": True, "jpeg_bytes": b"synthetic", "width": r - l, "height": b - t,
                "capture_meta": {"scope": "window", "bbox": self.bbox, "hwnd": self.root}}

    def snapshot(self):
        return {"abort_epoch": 0}

    def reset_turn_click_budget(self, **kwargs):
        pass

    def desktop_act(self, steps, **kwargs):
        assert kwargs == {"explicit_bbox": self.bbox, "explicit_scope": "window"}
        self.calls.append([dict(step) for step in steps])
        return {"ok": True, "completed_steps": len(steps)}


def run(roots, buttons, rects, repeats):
    a, b = roots
    unique = buttons["A", 0]
    edge = rects[unique]
    full = rects[a]
    # case, frame, query root, selector, expected child or None, bbox, expected count
    cases = [
        ("unique", a, a, "中文唯一", unique, full, 1),
        ("typed", a, a, "中文唯一", unique, full, 1),
        ("same-A", a, a, "同名", buttons["A", 3], full, 1),
        ("same-B", b, b, "同名", buttons["B", 0], full, 1),
        ("edge", a, a, "中文唯一", unique, edge, 1),
        ("duplicate", a, a, "重复", None, full, 2),
        ("absent", a, a, "未创建", None, full, 0),
        ("other-only", a, a, "仅乙窗", None, full, 0),
        ("foreign-result", a, b, "仅乙窗", None, full, 1),
        ("clipped", a, a, "中文唯一", None, [edge[0] + 1, *edge[1:]], 1),
    ]
    rows = []
    for _ in range(repeats):
        for case, root, query_root, name, expected, bbox, count in cases:
            target = {"name": name}
            if case == "typed":
                target["control_type"] = "button"
            for mode in ("json", "stream"):
                io = SyntheticIO(root, bbox)
                queries = []

                def measure(selector, *, hwnd):
                    # One intentional cross-wire exercises the frame guard with a real B result.
                    if not (hwnd == root and root in roots and query_root in roots and selector == target):
                        raise RuntimeError("refusing unscoped query")
                    before = gui._uia_worker._proc
                    start = time.perf_counter_ns()
                    located = gui._default_uia_locator(selector, hwnd=query_root)
                    ms = (time.perf_counter_ns() - start) / 1e6
                    after = gui._uia_worker._proc
                    cold = before is None or (after is not None and before is not after)
                    queries.append((located, ms, "cold" if cold else "warm"))
                    return located

                step = dict(action="click", scope="window", x_norm=111, y_norm=222, uia_target=target)
                if mode == "json":
                    replies = iter([json.dumps({"status": "continue", "steps": [step]}), '{"status":"done"}'])
                else:
                    replies = iter([iter(['click 111 222 @u', 'ia ' + json.dumps(target, ensure_ascii=False),
                                          '\n', 'done ok\n'])])
                agent = gui.GuiAgentManager(desktop_actions=io, screen_vision=io, allow_external=False,
                                            enable_fast_path=False, vision_caller=lambda **kw: next(replies),
                                            uia_locator=measure)
                result = agent.run_goal("A2", scope="window")
                assert result["ok"] and result["status"] == "done", result
                assert result["stream_lines_executed"] == int(mode == "stream")
                [(raw, ms, phase)] = queries
                [[sent]] = io.calls
                [out] = [o for e in result["evidence"] for o in e.get("uia_locator", [])]
                hit = out["status"] == "hit"
                assert sent["action"] == "click" and bool(sent.get("uia_resolved")) == hit
                x, y = sent["x_norm"], sent["y_norm"]
                l, t, r, bot = bbox
                truth = rects.get(expected)
                correct = bool(
                    hit and truth and raw.get("rect") == out["rect"] == truth
                    and raw.get("hwnd") == expected
                    and abs(l + (r - l) * x / 1000 - (truth[0] + truth[2]) / 2) < 0.1
                    and abs(t + (bot - t) * y / 1000 - (truth[1] + truth[3]) / 2) < 0.1
                )
                reason = out.get("reason", "hit")
                fallback = (not hit and (x, y) == (111, 222) and out["status"] == "visual_fallback")
                if expected:
                    valid = correct
                elif count != 1:
                    valid = fallback and reason == "uia_not_unique" and raw.get("match_count") == count
                else:
                    rejected = unique if case == "clipped" else buttons["B", 1]
                    valid = (fallback and reason == "uia_out_of_frame" and raw.get("ok") is True
                             and raw.get("hwnd") == rejected and raw.get("rect") == rects[rejected])
                rows.append((mode, phase, ms, bool(expected), correct, hit and not correct, fallback,
                             reason == "uia_timeout", valid))
                print(mode, case, phase, f"{ms:.2f}ms", reason, "ok" if valid else "FAIL", flush=True)
    proc = gui._uia_worker._proc
    start = time.perf_counter_ns()
    gui._uia_worker.close()
    reap_ms = (time.perf_counter_ns() - start) / 1e6
    assert proc is None or (proc.poll() is not None and proc.stdin.closed and proc.stdout.closed)
    print(f"final reap={reap_ms:.2f}ms; queries + reap={sum(r[2] for r in rows) + reap_ms:.2f}ms")
    for label in ("json", "stream", "cold", "warm", "all"):
        samples = [r for r in rows if label == "all" or label in r[:2]]
        if not samples:
            print(f"{label} n=0")
            continue
        times = sorted(r[2] for r in samples)
        pos, hits, wrong, fallbacks, timeouts, passed = map(sum, list(zip(*samples))[3:])
        print(f"{label} n={len(times)} hits={hits}/{pos} wrong={wrong} fallback={fallbacks} "
              f"timeouts={timeouts} passed={passed} median={statistics.median(times):.2f}ms "
              f"p95={times[math.ceil(len(times) * .95) - 1]:.2f}ms")
    return all(r[-1] for r in rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--native", required=True, action="store_true")
    parser.add_argument("--repeats", type=int, choices=range(1, 11), default=2)
    args = parser.parse_args()
    if sys.platform != "win32" or not __debug__:
        parser.error("requires Windows and enabled assertions")
    with (patch.object(gui.GuiAgentManager, "_resolve_api_key", return_value=("", "none")),
          patch.object(gui.GuiAgentManager, "_resolve_openai_api_key", return_value=("", "none")),
          patch.object(gui, "open_abortable_http", side_effect=AssertionError("network disabled")),
          windows() as (roots, buttons, rects, pump), ThreadPoolExecutor(1) as pool):
        job = pool.submit(run, roots, buttons, rects, args.repeats)
        while not job.done():
            pump()
            time.sleep(.003)
        passed = job.result()
    print("Synthetic windows destroyed")
    sys.exit(0 if passed else 1)
