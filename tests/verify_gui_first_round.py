"""B2: exercise the real streaming transports with in-memory SSE and a fake desktop.

Use --bench for warm run_goal -> first on_event / desktop_act entry, not first_action_ms.
"""

from io import BytesIO
import json
from math import ceil
from pathlib import Path
from statistics import median
import sys
import tempfile
from time import perf_counter_ns, sleep
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_gui_uia_dual_locator import _MockDesktopActions, _MockScreenVision, gui_agent as gui


FAST = "往下滑"
SIMPLE = "点击设置按钮"
COMPLEX = "先点击设置，然后切换主题并检查预览"
VAGUE = "帮我弄一下那个"
RISK = "删除选中的文件"
CLICK = 'click 111 222 设置 @uia {"name":"设置"}\n'
URL = "http://127.0.0.1/v1"  # Only for URL validation; HTTP is replaced, including loopback.


class Reply(BytesIO):
    status = 200

    def getheader(self, _name):
        return "text/event-stream"


class Scenario(_MockDesktopActions):
    def __init__(self, api="gemini", *, path=None, **config):
        super().__init__()
        self.api = api
        self.manager = gui.GuiAgentManager(
            desktop_actions=self, screen_vision=_MockScreenVision(), config_path=path,
            base_url=URL, allow_external=False, uia_locator=self.locate, on_event=self.feedback,
        )
        self.manager._resolve_api_key = lambda: ("", "none")
        self.manager._resolve_openai_api_key = lambda **kw: ("", "none")
        if api != "gemini":
            config.update(provider="openai_compat", openai_base_url=URL, openai_api_format=api)
        self.manager.update_config(**config)

    def feedback(self, _event):
        self.feedback_ns = self.feedback_ns or perf_counter_ns()

    def locate(self, _target, *, hwnd):
        assert hwnd == 42
        if self.delay:
            sleep(self.delay)
        self.located_ns = perf_counter_ns()
        return {"ok": True, "hwnd": hwnd, "rect": [300, 200, 500, 300]}

    def desktop_act(self, steps, **kwargs):
        self.dispatch_ns = self.dispatch_ns or perf_counter_ns()
        self.calls.append(steps)
        return {"ok": True, "completed_steps": len(steps)}

    def post(self, endpoint, *, body, **_kwargs):
        self.requests.append(json.loads(body))
        text = next(self.lines)
        if isinstance(text, tuple):
            status, error = text
            reply = Reply(error.encode())
            reply.status = status
        else:
            if self.api == "gemini":
                evt = {"candidates": [{"content": {"parts": [{"text": text}]}}]}
            elif self.api == "responses":
                evt = {"type": "response.output_text.delta", "delta": text}
            else:
                evt = {"choices": [{"delta": {"content": text}}]}
            reply = Reply(b"data: " + json.dumps(evt).encode() + b"\n")
        return None, reply, reply.close

    def run(self, goal, *lines, delay=0):
        self.calls.clear()
        self.requests = []
        self.lines = iter(lines or [CLICK, "done 已验收\n"])
        self.feedback_ns = self.dispatch_ns = self.located_ns = None
        self.delay = delay
        with patch.object(gui, "open_abortable_http", self.post):
            self.start_ns = perf_counter_ns()
            return self.manager.run_goal(goal)

    def levels(self):
        if self.api == "gemini":
            return [p["generationConfig"].get("thinkingConfig", {}).get("thinkingLevel") for p in self.requests]
        if self.api == "responses":
            return [p.get("reasoning", {}).get("effort") for p in self.requests]
        return [p.get("reasoning_effort") for p in self.requests]


class PlanningTests(unittest.TestCase):
    def test_instant_and_visual_simple(self):
        s = Scenario()
        self.assertTrue(s.run(FAST)["fast_path"])
        self.assertEqual((len(s.requests), len(s.calls)), (0, 1))
        self.assertTrue(s.run(SIMPLE)["ok"])
        self.assertEqual(s.levels(), ["minimal", "minimal"])
        self.assertNotIn("首轮轻规划", str(s.requests))
        self.assertEqual(len(s.calls), 1)
        self.assertTrue(s.calls[0][0]["uia_resolved"])

    def test_plan_once_in_same_request_and_verify_cheaply(self):
        for api in ("gemini", "chat_completions", "responses"):
            with self.subTest(api=api):
                s = Scenario(api)
                self.assertTrue(s.run(COMPLEX)["ok"])
                first, verify = s.requests
                self.assertIn("首轮轻规划", str(first))
                self.assertNotIn("首轮轻规划", str(verify))
                self.assertEqual(s.levels(), ["low", "minimal" if api == "gemini" else "none"])
                self.assertEqual(len(s.calls), 1)
                self.assertTrue(s.run(SIMPLE)["ok"])
                self.assertEqual(s.levels(), ["minimal" if api == "gemini" else "none"] * 2)

    def test_ambiguous_and_risky_no_trailing_action(self):
        for goal, line, status in ((VAGUE, "failed 请指明目标", "failed"), (RISK, "confirm 删除文件", "need_confirm")):
            s = Scenario()
            result = s.run(goal, line + "\n" + CLICK)
            self.assertEqual(result["status"], status)
            self.assertEqual(s.calls, [])
            self.assertEqual(s.levels(), ["low"])
            self.assertIn("首轮轻规划", str(s.requests))
            if goal == RISK:
                self.assertTrue(result["confirmation_token"])
                self.assertEqual(s.manager.emergency_stop()["cleared_gui_confirmations"], 1)

    def test_manual_settings_survive_save_and_reload(self):
        with tempfile.TemporaryDirectory() as folder:
            for api, key, levels in (("gemini", "thinking_level", ("low", "high", "")),
                                     ("responses", "reasoning_effort", ("none", "medium", ""))):
                for level in levels:
                    path = Path(folder) / (api + ".json")
                    Scenario(api, path=path, **{key: level})
                    s = Scenario(api, path=path)
                    for goal in (SIMPLE, COMPLEX):
                        self.assertTrue(s.run(goal)["ok"])
                        self.assertEqual(s.levels(), [level or None] * 2)
                    self.assertEqual(getattr(s.manager.config, key), level)

    def test_unlisted_models_and_fallback_never_inherit_auto_parameters(self):
        for api, model in (("chat_completions", "gpt-4o"), ("responses", "deepseek-vl"), ("responses", "custom")):
            s = Scenario(api, openai_model=model)
            self.assertTrue(s.run(COMPLEX)["ok"])
            self.assertEqual(s.levels(), [None, None])
        s = Scenario(fallback_model="other-vision")
        self.assertTrue(s.run(COMPLEX, (503, "busy"), CLICK, "done verified\n")["ok"])
        self.assertEqual(s.levels(), ["low", None, "minimal"])
        self.assertEqual(len(s.calls), 1)

    def test_manual_and_auto_connectivity_probe(self):
        for model, setting, expected in (("gpt-5.4", "auto", "none"), ("custom", "auto", None),
                                         ("gpt-4o", "none", None), ("custom", "low", "low")):
            s = Scenario("responses", openai_model=model, reasoning_effort=setting)
            with patch.object(gui, "open_abortable_http", return_value=(None, Reply(b'{}'), lambda: None)) as post:
                self.assertTrue(s.manager.test_connectivity(reasoning_effort=setting)["ok"])
                payload = json.loads(post.call_args.kwargs["body"])
                self.assertEqual(payload.get("reasoning", {}).get("effort"), expected)
                self.assertEqual(s.manager.config.reasoning_effort, setting)

    def test_explicit_auto_and_compound_goals(self):
        s = Scenario(thinking_level="auto")
        for goal in ("先选中表格再复制到新文档", "筛选后按金额排序", "点一下那个", "click settings then choose theme"):
            self.assertTrue(s.run(goal, "done 已核实\n")["ok"])
            self.assertEqual(s.levels(), ["low"], goal)
        self.assertTrue(s.run(SIMPLE)["ok"])
        self.assertEqual(s.levels(), ["minimal", "minimal"])

    def test_rejected_parameter_retries_before_dispatch_only(self):
        for api, field in (("gemini", "thinkingConfig"), ("chat_completions", "reasoning_effort"), ("responses", "reasoning")):
            s = Scenario(api)
            self.assertTrue(s.run(COMPLEX, (400, field + " unsupported"), CLICK + "done ok\n")["ok"])
            self.assertEqual(s.levels(), ["low", None])
            self.assertEqual(len(s.calls), 1)


def bench(n=200):
    def stats(numbers):
        if not numbers:
            return "-"
        return f"{median(numbers)/1e6:.4f}/{sorted(numbers)[ceil(.95*n)-1]/1e6:.4f}"

    print(f"n={n} per case, warmup=10, ms median/P95; mock SSE, UIA sleep=1ms")
    for goal, lines in ((FAST, ()), (SIMPLE, ()), (COMPLEX, ()), (VAGUE, ("failed 请指明目标\n",)), (RISK, ("confirm 删除文件\n",))):
        s = Scenario()
        feedback, dispatch = [], []
        expected = 0 if goal == FAST else 1 if lines else 2
        for i in range(n + 10):
            result = s.run(goal, *lines, delay=.001)
            assert len(s.requests) == expected and len(s.calls) == int(not lines), result
            assert result["status"] == {VAGUE: "failed", RISK: "need_confirm"}.get(goal, "done"), result
            if i >= 10:
                feedback.append(s.feedback_ns - s.start_ns)
                if s.dispatch_ns:
                    if goal != FAST:
                        assert s.start_ns < s.located_ns <= s.dispatch_ns
                    dispatch.append(s.dispatch_ns - s.start_ns)
        print(f"{goal}: feedback={stats(feedback)} dispatch={stats(dispatch)} requests/run={expected}")


if __name__ == "__main__":
    with patch.object(gui.subprocess, "Popen", side_effect=AssertionError("no UIA process")):
        if "--bench" in sys.argv:
            bench()
        else:
            unittest.main(verbosity=2)
