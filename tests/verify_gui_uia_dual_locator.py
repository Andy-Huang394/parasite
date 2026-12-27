"""Isolated regression for GUI Agent UIA-first / visual-coordinate fallback.

No real UIA process, screen capture, network, mouse, keyboard, or microphone is used.
"""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import threading
from typing import Any, Dict, List
import unittest
from unittest.mock import Mock, call, patch

sys.dont_write_bytecode = True
PROJECT_DIR = Path(__file__).resolve().parents[1]
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

import gui_agent  # noqa: E402
from gui_agent import GuiAgentManager  # noqa: E402
from mic_winmm import get_winmm_call_counts, set_winmm_blocked  # noqa: E402


class _MockDesktopActions:
    def __init__(self) -> None:
        self.desktop_control_enabled = True
        self.confirm_high_risk = True
        self._state_lock = threading.RLock()
        self.calls: List[List[Dict[str, Any]]] = []

    def snapshot(self) -> Dict[str, Any]:
        return {"abort_epoch": 0}

    def reset_turn_click_budget(self, **_kwargs: Any) -> None:
        return

    def desktop_act(self, steps: List[Dict[str, Any]], **kwargs: Any) -> Dict[str, Any]:
        assert kwargs == {"explicit_bbox": [100, 100, 900, 500], "explicit_scope": "window"}, kwargs
        self.calls.append([dict(step) for step in steps])
        return {"ok": True, "completed_steps": len(steps), "total_steps": len(steps)}


class _MockScreenVision:
    default_scope = "window"

    def capture(self, **_kwargs: Any) -> Dict[str, Any]:
        return {
            "ok": True,
            "jpeg_bytes": b"mock-frame",
            "width": 800,
            "height": 400,
            "scope": "window",
            "window_hwnd": 42,
            "capture_meta": {
                "scope": "window",
                "bbox": [100, 100, 900, 500],
                "hwnd": 42,
                "window_title": "Mock application",
                "process_name": "mock.exe",
            },
        }


def _check_injected_locator() -> None:
    desktop = _MockDesktopActions()
    locator_calls: List[Dict[str, Any]] = []

    def uia_locator(target: Dict[str, str], *, hwnd: int = 0) -> Dict[str, Any]:
        locator_calls.append({"target": dict(target), "hwnd": hwnd})
        if target.get("name") == "Duplicate":
            return {"ok": False, "error_code": "uia_not_unique"}
        return {"ok": True, "rect": [300, 200, 500, 300], "hwnd": 42}

    plans = iter(
        [
            {
                "status": "continue",
                "steps": [
                    {
                        "action": "click",
                        "x_norm": 111,
                        "y_norm": 222,
                        "scope": "window",
                        "reason": "visual fallback coordinate",
                        "uia_target": {"name": "Search", "control_type": "edit"},
                    }
                ],
            },
            {"status": "done", "message": "verified"},
        ]
    )
    manager = GuiAgentManager(
        desktop_actions=desktop,
        screen_vision=_MockScreenVision(),
        vision_caller=lambda **_kwargs: next(plans),
        uia_locator=uia_locator,
        allow_external=False,
        enable_fast_path=False,
    )
    result = manager.run_goal("click search")
    assert result["ok"] and result["status"] == "done", result
    assert locator_calls == [{"target": {"name": "Search", "control_type": "edit"}, "hwnd": 42}]
    [[executed]] = desktop.calls
    assert executed["action"] == "click" and executed["uia_resolved"] is True
    assert (executed["x_norm"], executed["y_norm"]) == (375.0, 375.0), executed
    assert manager.snapshot()["stats"]["uia_locator_hits"] == 1
    calls_before = len(locator_calls)
    steps, outcomes = manager._resolve_uia_steps(
        [
            {"action": "click", "x_norm": 111, "y_norm": 222, "uia_target": {"name": "Duplicate"}},
            {"action": "type_text", "text": "unchanged", "uia_target": {"name": "ignored"}},
        ],
        frame_bbox=[100, 100, 900, 500],
        frame_hwnd=42,
    )
    assert len(locator_calls) == calls_before + 1
    assert (steps[0]["x_norm"], steps[0]["y_norm"]) == (111, 222)
    assert "uia_resolved" not in steps[0]
    assert outcomes == [{"step": 0, "status": "visual_fallback", "reason": "uia_not_unique"}], outcomes
    assert steps[1] == {"action": "type_text", "text": "unchanged", "uia_target": {"name": "ignored"}}
    assert manager.snapshot()["stats"]["uia_locator_fallbacks"] == 1


class DualLocatorTests(unittest.TestCase):
    def setUp(self):
        set_winmm_blocked(True)
        self.addCleanup(set_winmm_blocked, False)
        self.enterContext(patch("gui_agent.os.name", "nt"))
        self.enterContext(patch.object(GuiAgentManager, "_resolve_api_key", return_value=("", "none")))
        self.enterContext(patch.object(GuiAgentManager, "_resolve_openai_api_key", return_value=("", "none")))
        self.http = self.enterContext(patch("gui_agent.open_abortable_http"))
        self.spawn = self.enterContext(patch("gui_agent.subprocess.Popen"))
        self.proc = self.spawn.return_value
        self.step = {
            "action": "click", "scope": "window", "x_norm": 111, "y_norm": 222,
            "reason": "点击搜索框", "uia_target": {"name": "搜索", "control_type": "edit"},
        }

    def tearDown(self):
        self.assertFalse(any(get_winmm_call_counts().values()))

    def test_injected_hit_ambiguity_and_non_click(self):
        _check_injected_locator()
        self.http.assert_not_called()
        self.spawn.assert_not_called()

    def _stream_manager(self, *, chunks=None, locator=None):
        self.desktop = _MockDesktopActions()
        self.manager = GuiAgentManager(
            desktop_actions=self.desktop, screen_vision=_MockScreenVision(),
            vision_caller=(lambda **_kw: iter(chunks)) if chunks is not None else None,
            uia_locator=locator, base_url="http://127.0.0.1/v1", allow_external=False, enable_fast_path=False,
        )
        return self.manager

    def test_stream_prompt_and_split_sse_click_before_next_line(self):
        manager = self._stream_manager()
        self.proc.communicate.return_value = ('{"ok":true,"rect":[300,200,500,300],"hwnd":42}', None)

        def event(text):
            data = {"candidates": [{"content": {"parts": [{"text": text}]}}]}
            return b"data: " + json.dumps(data).encode() + b"\n"

        def lines():
            yield event('click 111 222 "点击 搜索框" @u')
            yield event('ia {"name": "搜索 ')
            yield event('文件", "control_type":"Edit"}\r')
            self.spawn.assert_not_called()
            self.assertEqual(self.desktop.calls, [])
            yield event("\n")
            self.assertEqual(len(self.desktop.calls), 1, "must dispatch before reading the second line")
            yield event("done 已完成\nclick 111 222 不应重放\n")
            self.fail("stream must close at done")

        resp, closer = Mock(status=200), Mock()
        resp.getheader.return_value = "text/event-stream"
        resp.readline.side_effect = lines()
        self.http.return_value = None, resp, closer
        result = manager.run_goal("点击搜索框")
        self.assertTrue(result["ok"], result)
        self.http.assert_called_once()
        closer.assert_called_once()
        prompt = json.loads(self.http.call_args.kwargs["body"])["systemInstruction"]["parts"][0]["text"]
        example = next(line for line in prompt.splitlines() if line.startswith("click ") and "@uia" in line)
        target = {"name": "搜索 文件", "control_type": "edit"}
        self.assertEqual(gui_agent.parse_line_command(example)["step"]["uia_target"], target)
        self.proc.communicate.assert_called_once()
        self.assertEqual(json.loads(self.proc.communicate.call_args.args[0]), {"target": target, "hwnd": 42})
        expected = dict(self.step, reason="点击 搜索框", uia_target=target, x_norm=375, y_norm=375, uia_resolved=True)
        self.assertEqual(self.desktop.calls, [[expected]])
        self.assertEqual(result["steps_executed"], [expected])
        self.assertEqual(result["stream_lines_executed"], 1)
        self.assertEqual(result["evidence"][0]["uia_locator"], [{"step": 0, "status": "hit", "rect": [300, 200, 500, 300]}])
        self.assertEqual(manager.snapshot()["stats"]["uia_locator_hits"], 1)

    def test_stream_legacy_and_invalid_selectors_skip_lookup(self):
        chunks = ['CLICK 111 222 "点击 搜索框"\nright 111 222\n',
                  'double 111 222 @uia {"control_type":"button"}\nclick 111 222 @uia {bad}\ndone 好']
        result = self._stream_manager(chunks=chunks).run_goal("测试旧指令")
        self.assertTrue(result["ok"], result)
        self.spawn.assert_not_called()
        self.http.assert_not_called()
        steps = result["steps_executed"]
        self.assertEqual([s["action"] for s in steps], ["click", "right_click", "double_click", "click"])
        self.assertEqual([s["reason"] for s in steps[:2]], ["点击 搜索框", ""])
        self.assertTrue(all((s["x_norm"], s["y_norm"]) == (111, 222) and "uia_target" not in s for s in steps))
        self.assertEqual(self.desktop.calls, [[s] for s in steps])

    def test_stream_double_ambiguity_and_right_exception_fall_back_once_each(self):
        locator = Mock(side_effect=[{"ok": False, "error_code": "uia_not_unique", "match_count": 2}, RuntimeError()])
        chunks = ['double 111 222 @uia {"automation_id":"my id"}\n',
                  'right 444 333 菜单 @uia {"name":"我的  文件"}\ndone 完成\n']
        result = self._stream_manager(chunks=chunks, locator=locator).run_goal("测试回退")
        self.assertTrue(result["ok"], result)
        self.assertEqual(locator.call_args_list, [call({"automation_id": "my id"}, hwnd=42), call({"name": "我的  文件"}, hwnd=42)])
        self.assertEqual([(s["action"], s["x_norm"], s["y_norm"]) for [s] in self.desktop.calls],
                         [("double_click", 111, 222), ("right_click", 444, 333)])
        self.assertEqual([e["uia_locator"][0] for e in result["evidence"]], [
            {"step": 0, "status": "visual_fallback", "reason": "uia_not_unique"},
            {"step": 1, "status": "visual_fallback", "reason": "uia_locator_error"},
        ])
        self.assertEqual(self.manager.snapshot()["stats"]["uia_locator_fallbacks"], 2)

    def test_stream_timeout_reaps_then_dispatches_visual_once(self):
        self.proc.communicate.side_effect = [subprocess.TimeoutExpired("mock", 1.2), ("", None)]
        chunks = ['click 111 222 点击搜索框 @uia {"name":"搜索","control_type":"edit"}\ndone 完成\n']
        result = self._stream_manager(chunks=chunks).run_goal("测试超时")
        self.assertTrue(result["ok"], result)
        self.proc.kill.assert_called_once()
        self.assertEqual(self.proc.communicate.call_count, 2)
        self.assertEqual(self.desktop.calls, [[self.step]])
        self.assertEqual(result["evidence"][0]["uia_locator"][0]["reason"], "uia_timeout")

    def test_stream_stop_during_lookup_prevents_hit_or_fallback_dispatch(self):
        def stop(*_args, **_kwargs):
            self.manager.emergency_stop()
            return located

        for located in ({"ok": True, "rect": [300, 200, 500, 300]}, {"ok": False}):
            chunks = ['click 111 222 @uia {"name":"搜索"}\nclick 123 456\n']
            result = self._stream_manager(chunks=chunks, locator=stop).run_goal("测试急停")
            self.assertEqual(result["status"], "emergency_stopped", result)
            self.assertEqual(self.desktop.calls, [])
            self.assertEqual(result["stream_lines_executed"], 0)

    def test_stream_disconnect_after_click_does_not_fail_over_or_replay(self):
        def disconnect():
            yield 'click 111 222 @uia {"name":"搜索"}\n'
            raise TimeoutError("stream timed out")

        locator = Mock(return_value={"ok": True, "rect": [300, 200, 500, 300]})
        manager = self._stream_manager(chunks=disconnect(), locator=locator)
        result = manager.run_goal("测试流中断")
        self.assertEqual(result["status"], "failed", result)
        self.assertEqual(manager.snapshot()["stats"]["failovers"], 0)
        self.assertEqual(len(self.desktop.calls), 1)
        self.assertEqual(result["steps_executed"], self.desktop.calls[0])
        locator.assert_called_once()

    def test_stream_stale_target_rechecks_frame_with_resolved_history(self):
        locator = Mock(return_value={"ok": True, "rect": [300, 200, 500, 300]})
        manager = self._stream_manager(locator=locator)
        manager._vision_caller = Mock(side_effect=['click 111 222 @uia {"name":"搜索"}\nclick 123 456\n', 'done 已复查\n'])
        self.desktop.desktop_act = Mock(return_value={"ok": False, "stale_target": True, "error_code": "stale_target"})
        result = manager.run_goal("测试过期画面")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["rounds"], 2)
        self.desktop.desktop_act.assert_called_once()
        prompt = manager._vision_caller.call_args.kwargs["prompt_text"]
        self.assertIn("stale_target", prompt)
        self.assertIn(json.dumps(self.desktop.desktop_act.call_args.args[0], ensure_ascii=False), prompt)
        self.assertEqual(result["steps_executed"], [])

    def test_stream_safety_halt_never_retries_visual_or_runs_tail(self):
        for status, halt in (("paused_by_user", {"paused_by_user": True}), ("need_confirm", {"requires_confirmation": True})):
            chunks = ['click 111 222 @uia {"name":"搜索"}\nclick 123 456\n']
            locator = Mock(return_value={"ok": True, "rect": [300, 200, 500, 300]})
            manager = self._stream_manager(chunks=chunks, locator=locator)
            self.desktop.desktop_act = Mock(return_value={"ok": False, **halt})
            result = manager.run_goal("测试拦截")
            self.assertEqual(result["status"], status, result)
            self.desktop.desktop_act.assert_called_once()
            self.assertTrue(self.desktop.desktop_act.call_args.args[0][0]["uia_resolved"])
            self.assertEqual(result["steps_executed"], [])

    def _run_json(self, *, api="gemini", hit=False, fallback=None):
        # Mock only the HTTP and process boundaries. Use the normal provider, parser and run_goal loop.
        def response(plan):
            text = json.dumps(plan, ensure_ascii=False)
            if api == "gemini":
                body = {"candidates": [{"content": {"parts": [{"text": text}]}}]}
            elif api == "responses":
                body = {"output_text": text}
            else:
                body = {"choices": [{"message": {"content": text}}]}
            resp = Mock(status=200)
            resp.getheader.return_value = "application/json"
            resp.read.return_value = json.dumps(body).encode()
            return None, resp, Mock()

        self.http.side_effect = [response({"status": "continue", "steps": [self.step]}), response({"status": "done"})]
        desktop = _MockDesktopActions()
        manager = GuiAgentManager(
            desktop_actions=desktop, screen_vision=_MockScreenVision(),
            base_url="http://127.0.0.1/v1", allow_external=False,
        )
        if api != "gemini":
            manager.config.provider = gui_agent.GUI_PROVIDER_OPENAI
            manager.config.openai_base_url = "http://127.0.0.1/v1"
            manager.config.openai_api_format = api
        result = manager.run_goal("点击搜索框")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["status"], "done")
        self.assertEqual(self.http.call_count, 2)
        self.assertEqual(result["stream_lines_executed"], 0)
        expected = dict(self.step)
        if hit:
            expected.update(x_norm=375.0, y_norm=375.0, uia_resolved=True)
        self.assertEqual(desktop.calls, [[expected]])
        self.assertEqual(result["steps_executed"], [expected])
        outcomes = [row for ev in result["evidence"] for row in ev.get("uia_locator", [])]
        if fallback:
            self.assertEqual(outcomes, [{"step": 0, "status": "visual_fallback", "reason": fallback}])
        elif hit:
            self.assertEqual(outcomes, [{"step": 0, "status": "hit", "rect": [300, 200, 500, 300]}])
        else:
            self.assertEqual(outcomes, [])
        if hit or fallback:
            self.spawn.assert_called_once()
        else:
            self.spawn.assert_not_called()
        return json.loads(self.http.call_args_list[0].kwargs["body"])

    def _check_prompt_and_hit(self, api):
        self.proc.communicate.return_value = (json.dumps({"ok": True, "rect": [300, 200, 500, 300], "hwnd": 42}), None)
        payload = self._run_json(api=api, hit=True)
        if api == "gemini":
            prompt = payload["systemInstruction"]["parts"][0]["text"]
        elif api == "responses":
            prompt = payload["instructions"]
        else:
            prompt = payload["messages"][0]["content"]
        example = next(line for line in prompt.splitlines() if "uia_target" in line)
        plan = gui_agent.parse_vision_plan_json(example)
        self.assertEqual(plan["status"], "continue")
        self.assertEqual(plan["steps"][0]["uia_target"], self.step["uia_target"])
        self.assertTrue({"action", "x_norm", "y_norm"} <= plan["steps"][0].keys())
        self.assertIn("uia_target", gui_agent.GUI_AGENT_VISION_SYSTEM_PROMPT)
        self.proc.communicate.assert_called_once()
        request = self.proc.communicate.call_args.args[0]
        self.assertTrue(request.isascii())
        self.assertEqual(json.loads(request), {"hwnd": 42, "target": self.step["uia_target"]})

    def test_gemini_prompt_json_to_single_click(self):
        self._check_prompt_and_hit("gemini")

    def test_chat_prompt_json_to_single_click(self):
        self._check_prompt_and_hit("chat_completions")

    def test_responses_prompt_json_to_single_click(self):
        self._check_prompt_and_hit("responses")

    def test_timeout_kills_reaps_and_falls_back_once(self):
        self.proc.communicate.side_effect = [subprocess.TimeoutExpired("mock", 1.2), ("", None)]
        self._run_json(fallback="uia_timeout")
        first = self.proc.communicate.call_args_list[0]
        self.assertEqual(first.kwargs["timeout"], 1.2)
        self.assertEqual(self.proc.method_calls, [call.communicate(*first.args, timeout=1.2), call.kill(), call.communicate()])

    def test_unavailable_falls_back_once(self):
        self.spawn.side_effect = FileNotFoundError("mock PowerShell unavailable")
        self._run_json(fallback="uia_unavailable")

    def test_wrong_window_falls_back_once(self):
        self.proc.communicate.return_value = (json.dumps({"ok": True, "rect": [300, 200, 500, 300], "hwnd": 43}), None)
        self._run_json(fallback="uia_out_of_frame")

    def test_partially_outside_frame_falls_back_once(self):
        self.proc.communicate.return_value = (json.dumps({"ok": True, "rect": [99, 200, 500, 300], "hwnd": 42}), None)
        self._run_json(fallback="uia_out_of_frame")

    def test_no_selector_skips_lookup_and_clicks_once(self):
        self.step.pop("uia_target")
        self._run_json()

    def test_type_only_skips_lookup_and_clicks_once(self):
        self.step["uia_target"] = {"control_type": "edit"}
        self._run_json()

    def test_no_match_falls_back_once(self):
        self.proc.communicate.return_value = (json.dumps({"ok": False, "error_code": "uia_not_unique", "match_count": 0}), None)
        self._run_json(fallback="uia_not_unique")

    def test_ambiguous_falls_back_once(self):
        self.proc.communicate.return_value = (json.dumps({"ok": False, "error_code": "uia_not_unique", "match_count": 2}), None)
        self._run_json(fallback="uia_not_unique")


if __name__ == "__main__":
    unittest.main(verbosity=2)
