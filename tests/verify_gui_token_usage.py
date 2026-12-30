"""Offline verification for GUI visual model token usage & cache-hit accounting (Item 264).

Follows D1 offline guard: 0 WinMM, 0 real desktop capture/input, 0 subprocess, 0 external network.
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
import io
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
from types import ModuleType
import unittest
from unittest.mock import Mock, patch

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from chat_backends import AbortToken
from desktop_actions import DesktopActionManager, NullBlockedDesktopExecutor
import gui_agent as gui
from gui_agent import (
    GUI_PROVIDER_GEMINI,
    GUI_PROVIDER_OPENAI,
    GuiAgentManager,
    build_openai_chat_vision_payload,
    extract_vision_usage,
)
import mic_winmm
import screen_frames
from screen_frames import ScreenVisionManager


class _FakeHTTPResponse:
    def __init__(self, body: bytes, *, status: int = 200, content_type: str = "text/event-stream") -> None:
        self.status = status
        self._buf = io.BytesIO(body)
        self._headers = {"Content-Type": content_type}
        self.closed = False

    def getheader(self, name: str, default: str = "") -> str:
        for k, v in self._headers.items():
            if k.lower() == name.lower():
                return v
        return default

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def readline(self, limit: int = -1) -> bytes:
        return self._buf.readline(limit)

    def close(self) -> None:
        self.closed = True


def _sse_bytes(events) -> bytes:
    out = bytearray()
    for evt in events:
        if isinstance(evt, str):
            out.extend(f"data: {evt}\n\n".encode("utf-8"))
        else:
            out.extend(b"data: " + json.dumps(evt, ensure_ascii=False).encode("utf-8") + b"\n\n")
    return bytes(out)


def _make_tiny_jpeg() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (64, 48), (24, 32, 48)).save(buf, format="JPEG", quality=70)
    return buf.getvalue()


class _FakeScreenVision:
    def __init__(self) -> None:
        self.default_scope = "window"
        self._jpeg = _make_tiny_jpeg()
        self._frame_idx = 0

    def capture(self, **_kwargs):
        self._frame_idx += 1
        img = Image.new("RGB", (128, 96), (20 + self._frame_idx * 10, 30, 40))
        return {
            "ok": True,
            "jpeg_bytes": self._jpeg,
            "raw_image": img,
            "width": 128,
            "height": 96,
            "scope": "window",
            "window_title": "TestApp",
            "window_hwnd": 1001,
            "grid_overlay": True,
            "capture_meta": {
                "scope": "window",
                "hwnd": 1001,
                "process_name": "testapp.exe",
                "bbox": [0, 0, 1280, 720],
            },
        }


def _make_manager(tmp_dir: Path, *, provider: str = GUI_PROVIDER_OPENAI, api_format: str = "responses") -> GuiAgentManager:
    ex = NullBlockedDesktopExecutor()
    ex.click_at = lambda x, y, **kw: {"ok": True}
    ex.get_foreground_window = lambda **kw: {"hwnd": 1001, "title": "TestApp", "process_name": "testapp.exe", "rect": (0, 0, 1280, 720)}
    dc = DesktopActionManager(executor=ex, config_path=tmp_dir / "dc.json")
    dc.update_settings(desktop_control_enabled=True, confirm_high_risk=False)
    sv = _FakeScreenVision()
    ga = GuiAgentManager(
        desktop_actions=dc,
        screen_vision=sv,  # type: ignore[arg-type]
        config_path=tmp_dir / "dc.json",
        allow_external=False,
        enable_fast_path=False,
        hedge_ms=0,
        quota_firewall_enabled=False,
    )
    if provider == GUI_PROVIDER_OPENAI:
        ga.update_config(
            provider=GUI_PROVIDER_OPENAI,
            openai_base_url="http://127.0.0.1:8317/v1",
            openai_model="gpt-6.1-terra",
            openai_api_format=api_format,
            reasoning_effort="none",
        )
    else:
        ga.config.base_url = "http://127.0.0.1:8318/v1beta"
        ga.update_config(
            provider=GUI_PROVIDER_GEMINI,
            primary_model="gemini-3-flash-preview",
            fallback_model="gemini-3.5-flash-lite",
        )
    return ga


@contextmanager
def isolated_offline_env():
    with tempfile.TemporaryDirectory(dir=Path.cwd()) as folder:
        env = dict.fromkeys(("USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA", "ORCA_RELAY_DIR"), folder)
        env.update(PARASITE_GUI_PRIMARY_MODEL="", PARASITE_GUI_FALLBACK_MODEL="")
        with (
            patch.dict(os.environ, env),
            patch.object(tempfile, "tempdir", folder),
            patch.object(mic_winmm, "_WINMM_BLOCKED", True),
            patch.object(gui.subprocess, "Popen", side_effect=AssertionError("subprocess blocked")) as popen,
            patch.object(socket.socket, "connect", side_effect=AssertionError("network socket blocked")) as connect,
            patch.object(screen_frames, "enumerate_windows_z_order_win32", side_effect=AssertionError("native windows blocked")) as windows,
            patch.object(screen_frames, "_default_pillow_grabber", side_effect=AssertionError("desktop grab blocked")) as grab,
        ):
            yield Path(folder)
            for blocked in (popen, connect, windows, grab):
                blocked.assert_not_called()
            assert not any(mic_winmm.get_winmm_call_counts().values()), "WinMM called during offline test!"


class GuiTokenUsageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp_root = cls.enterClassContext(isolated_offline_env())

    def test_extract_vision_usage_all_three_protocols(self) -> None:
        # 1) OpenAI Responses (nested response.usage as in SSE response.completed)
        resp_evt = {
            "type": "response.completed",
            "response": {
                "id": "resp_abc",
                "usage": {
                    "input_tokens": 2000,
                    "output_tokens": 120,
                    "input_tokens_details": {"cached_tokens": 1500},
                    "output_tokens_details": {"reasoning_tokens": 30},
                    "total_tokens": 2120,
                },
            },
        }
        self.assertEqual(
            extract_vision_usage(resp_evt),
            {
                "input_tokens": 2000,
                "cached_tokens": 1500,
                "output_tokens": 120,
                "reasoning_tokens": 30,
                "total_tokens": 2120,
            },
        )

        # 2) OpenAI Chat Completions
        chat_evt = {
            "choices": [],
            "usage": {
                "prompt_tokens": 1000,
                "completion_tokens": 80,
                "prompt_tokens_details": {"cached_tokens": 400},
                "completion_tokens_details": {"reasoning_tokens": 15},
                "total_tokens": 1080,
            },
        }
        self.assertEqual(
            extract_vision_usage(chat_evt),
            {
                "input_tokens": 1000,
                "cached_tokens": 400,
                "output_tokens": 80,
                "reasoning_tokens": 15,
                "total_tokens": 1080,
            },
        )

        # 3) Gemini Native usageMetadata
        gem_evt = {
            "candidates": [{"content": {"parts": [{"text": "done ok"}]}}],
            "usageMetadata": {
                "promptTokenCount": 1600,
                "candidatesTokenCount": 55,
                "cachedContentTokenCount": 1200,
                "thoughtsTokenCount": 45,
                "totalTokenCount": 1700,
            },
        }
        self.assertEqual(
            extract_vision_usage(gem_evt),
            {
                "input_tokens": 1600,
                "cached_tokens": 1200,
                "output_tokens": 55,
                "reasoning_tokens": 45,
                "total_tokens": 1700,
            },
        )

        # 4) Missing/invalid usage -> None (never fabricates, rejects booleans/negative)
        self.assertIsNone(extract_vision_usage({"choices": [{"delta": {"content": "hi"}}]}))
        self.assertIsNone(extract_vision_usage({"usage": {}}))
        self.assertIsNone(extract_vision_usage({"usage": {"input_tokens": True, "output_tokens": -5}}))
        self.assertIsNone(extract_vision_usage(None))

    def test_openai_responses_streaming_and_nonstreaming(self) -> None:
        ga = _make_manager(self.tmp_root / "oai_resp", provider=GUI_PROVIDER_OPENAI, api_format="responses")
        calls = {"n": 0}

        def fake_http(endpoint, *, method="POST", body=None, headers=None, timeout=10.0, abort_token=None):
            calls["n"] += 1
            if calls["n"] == 1:
                # Round 1: Streaming SSE with trailing response.completed usage
                sse = _sse_bytes(
                    [
                        {"type": "response.output_text.delta", "delta": "click 400 300 点击按钮\n"},
                        {
                            "type": "response.completed",
                            "response": {
                                "id": "resp_r1",
                                "usage": {
                                    "input_tokens": 2000,
                                    "output_tokens": 60,
                                    "input_tokens_details": {"cached_tokens": 1000},
                                    "output_tokens_details": {"reasoning_tokens": 10},
                                    "total_tokens": 2060,
                                },
                            },
                        },
                    ]
                )
                resp = _FakeHTTPResponse(sse, status=200, content_type="text/event-stream")
                return None, resp, resp.close
            # Round 2: Non-streaming JSON response (application/json)
            non_stream_body = json.dumps(
                {
                    "id": "resp_r2",
                    "output_text": json.dumps({"status": "done", "message": "已完成点击", "steps": []}),
                    "usage": {
                        "input_tokens": 2500,
                        "output_tokens": 40,
                        "input_tokens_details": {"cached_tokens": 2000},
                        "output_tokens_details": {"reasoning_tokens": 5},
                        "total_tokens": 2540,
                    },
                }
            ).encode("utf-8")
            resp = _FakeHTTPResponse(non_stream_body, status=200, content_type="application/json")
            return None, resp, resp.close

        with patch.object(gui, "open_abortable_http", side_effect=fake_http):
            res = ga.run_goal("点击测试按钮")
        self.assertTrue(res["ok"], res)
        self.assertEqual(calls["n"], 2)

        tu = ga.get_status()["token_usage"]
        sess = tu["session"]
        self.assertEqual(sess["input_tokens"], 4500)
        self.assertEqual(sess["cached_tokens"], 3000)
        self.assertEqual(sess["output_tokens"], 100)
        self.assertEqual(sess["reasoning_tokens"], 15)
        self.assertEqual(sess["total_tokens"], 4600)
        self.assertEqual(sess["calls"], 2)
        self.assertEqual(sess["reported_calls"], 2)
        self.assertEqual(sess["unreported_calls"], 0)
        self.assertAlmostEqual(sess["cache_hit_rate"], 66.7, places=1)

        lt = tu["last_task"]
        self.assertEqual(lt["goal"], "点击测试按钮")
        self.assertEqual(lt["model"], "gpt-6.1-terra")
        self.assertEqual(lt["rounds"], 2)
        self.assertEqual(lt["total_tokens"], 4600)
        self.assertEqual(lt["cached_tokens"], 3000)

        # Direct non-streaming helper `_default_call_openai_compat_vision` also records usage
        direct_body = json.dumps(
            {
                "id": "resp_direct",
                "output_text": json.dumps({"status": "done", "message": "direct ok", "steps": []}),
                "usage": {
                    "input_tokens": 500,
                    "output_tokens": 20,
                    "input_tokens_details": {"cached_tokens": 250},
                    "output_tokens_details": {"reasoning_tokens": 0},
                    "total_tokens": 520,
                },
            }
        ).encode("utf-8")

        def fake_direct(*_a, **_kw):
            resp = _FakeHTTPResponse(direct_body, status=200, content_type="application/json")
            return None, resp, resp.close

        with patch.object(gui, "open_abortable_http", side_effect=fake_direct):
            ga._default_call_openai_compat_vision(
                model="gpt-6.1-terra",
                prompt_text="ping",
                jpeg_bytes=_make_tiny_jpeg(),
                timeout_s=5.0,
                abort_token=AbortToken(),
            )
        sess_after = ga.get_status()["token_usage"]["session"]
        self.assertEqual(sess_after["calls"], 3)
        self.assertEqual(sess_after["total_tokens"], 5120)
        self.assertEqual(sess_after["cached_tokens"], 3250)
        self.assertEqual(sess_after["cache_hit_rate"], 65.0)

    def test_openai_chat_stream_options_and_fallback(self) -> None:
        # Payload builder attaches stream_options.include_usage when stream=True
        p_stream = build_openai_chat_vision_payload(
            model="gpt-4o", prompt_text="hi", jpeg_bytes=_make_tiny_jpeg(), stream=True
        )
        self.assertEqual(p_stream.get("stream_options"), {"include_usage": True})
        p_nostream = build_openai_chat_vision_payload(
            model="gpt-4o", prompt_text="hi", jpeg_bytes=_make_tiny_jpeg(), stream=False
        )
        self.assertNotIn("stream_options", p_nostream)

        ga = _make_manager(self.tmp_root / "oai_chat", provider=GUI_PROVIDER_OPENAI, api_format="chat_completions")
        ga.update_config(openai_model="gpt-4o")
        seen_bodies = []

        def fake_chat_http(endpoint, *, method="POST", body=None, headers=None, timeout=10.0, abort_token=None):
            req_json = json.loads(body.decode("utf-8"))
            seen_bodies.append(req_json)
            if len(seen_bodies) == 1:
                # Simulate strict gateway rejecting stream_options with HTTP 400
                resp = _FakeHTTPResponse(
                    b'{"error":{"message":"unknown parameter stream_options"}}',
                    status=400,
                    content_type="application/json",
                )
                return None, resp, resp.close
            # Retry succeeds without stream_options and still emits usage in final SSE chunk
            sse = _sse_bytes(
                [
                    {"choices": [{"delta": {"content": "done 已完成"}}]},
                    {
                        "choices": [],
                        "usage": {
                            "prompt_tokens": 1000,
                            "completion_tokens": 50,
                            "prompt_tokens_details": {"cached_tokens": 800},
                            "completion_tokens_details": {"reasoning_tokens": 10},
                            "total_tokens": 1050,
                        },
                    },
                    "[DONE]",
                ]
            )
            resp = _FakeHTTPResponse(sse, status=200, content_type="text/event-stream")
            return None, resp, resp.close

        with patch.object(gui, "open_abortable_http", side_effect=fake_chat_http):
            res = ga.run_goal("检查页面")
        self.assertTrue(res["ok"], res)
        self.assertEqual(len(seen_bodies), 2)
        self.assertEqual(seen_bodies[0].get("stream_options"), {"include_usage": True})
        self.assertNotIn("stream_options", seen_bodies[1])

        tu = ga.get_status()["token_usage"]
        # Failed 400 negotiation must NOT inflate calls/unreported_calls
        self.assertEqual(tu["session"]["calls"], 1)
        self.assertEqual(tu["session"]["reported_calls"], 1)
        self.assertEqual(tu["session"]["unreported_calls"], 0)
        self.assertEqual(tu["session"]["input_tokens"], 1000)
        self.assertEqual(tu["session"]["cached_tokens"], 800)
        self.assertEqual(tu["session"]["output_tokens"], 50)
        self.assertEqual(tu["session"]["reasoning_tokens"], 10)
        self.assertEqual(tu["session"]["total_tokens"], 1050)
        self.assertEqual(tu["session"]["cache_hit_rate"], 80.0)

    def test_gemini_native_cumulative_sse_and_unreported_and_multi_model_reset(self) -> None:
        ga = _make_manager(self.tmp_root / "gem_multi", provider=GUI_PROVIDER_GEMINI)
        call_no = {"n": 0}

        def fake_gemini_http(endpoint, *, method="POST", body=None, headers=None, timeout=10.0, abort_token=None):
            call_no["n"] += 1
            if call_no["n"] == 1:
                # Cumulative usageMetadata across 2 SSE chunks -> must NOT double-count!
                sse = _sse_bytes(
                    [
                        {
                            "candidates": [{"content": {"parts": [{"text": "click 500 500 点一下\n"}]}}],
                            "usageMetadata": {
                                "promptTokenCount": 1200,
                                "candidatesTokenCount": 12,
                                "cachedContentTokenCount": 600,
                                "thoughtsTokenCount": 20,
                                "totalTokenCount": 1232,
                            },
                        },
                        {
                            "candidates": [{"content": {"parts": [{"text": ""}]}}],
                            "usageMetadata": {
                                "promptTokenCount": 1200,
                                "candidatesTokenCount": 25,
                                "cachedContentTokenCount": 600,
                                "thoughtsTokenCount": 25,
                                "totalTokenCount": 1250,
                            },
                        },
                    ]
                )
                resp = _FakeHTTPResponse(sse, status=200, content_type="text/event-stream")
                return None, resp, resp.close
            # Call 2: gateway omits usageMetadata completely -> must record unreported_calls += 1, 0 fake tokens
            sse = _sse_bytes(
                [
                    {"candidates": [{"content": {"parts": [{"text": "done 完成操作"}]}}]},
                ]
            )
            resp = _FakeHTTPResponse(sse, status=200, content_type="text/event-stream")
            return None, resp, resp.close

        with patch.object(gui, "open_abortable_http", side_effect=fake_gemini_http):
            res1 = ga.run_goal("测试 Gemini 统计")
        self.assertTrue(res1["ok"], res1)

        tu1 = ga.get_status()["token_usage"]
        self.assertEqual(tu1["session"]["calls"], 2)
        self.assertEqual(tu1["session"]["reported_calls"], 1)
        self.assertEqual(tu1["session"]["unreported_calls"], 1)
        self.assertEqual(tu1["session"]["input_tokens"], 1200)
        self.assertEqual(tu1["session"]["cached_tokens"], 600)
        self.assertEqual(tu1["session"]["output_tokens"], 25)
        self.assertEqual(tu1["session"]["reasoning_tokens"], 25)
        self.assertEqual(tu1["session"]["total_tokens"], 1250)
        self.assertEqual(tu1["session"]["cache_hit_rate"], 50.0)
        self.assertEqual(tu1["last_task"]["rounds"], 2)
        self.assertEqual(tu1["last_task"]["total_tokens"], 1250)

        # Now switch to a second model and verify `by_model` aggregates independently while `last_task` updates
        ga.update_config(primary_model="gemini-3.5-flash")

        def fake_model2(*_a, **_kw):
            body = json.dumps(
                {
                    "candidates": [{"content": {"parts": [{"text": json.dumps({"status": "done", "message": "ok", "steps": []})}]}}],
                    "usageMetadata": {
                        "promptTokenCount": 800,
                        "candidatesTokenCount": 30,
                        "cachedContentTokenCount": 200,
                        "thoughtsTokenCount": 10,
                        "totalTokenCount": 840,
                    },
                }
            ).encode("utf-8")
            resp = _FakeHTTPResponse(body, status=200, content_type="application/json")
            return None, resp, resp.close

        with patch.object(gui, "open_abortable_http", side_effect=fake_model2):
            res2 = ga.run_goal("第二个模型任务")
        self.assertTrue(res2["ok"], res2)

        tu2 = ga.get_status()["token_usage"]
        self.assertIn("gemini-3-flash-preview", tu2["by_model"])
        self.assertIn("gemini-3.5-flash", tu2["by_model"])
        self.assertEqual(tu2["by_model"]["gemini-3-flash-preview"]["total_tokens"], 1250)
        self.assertEqual(tu2["by_model"]["gemini-3-flash-preview"]["unreported_calls"], 1)
        self.assertEqual(tu2["by_model"]["gemini-3.5-flash"]["total_tokens"], 840)
        self.assertEqual(tu2["by_model"]["gemini-3.5-flash"]["cache_hit_rate"], 25.0)
        self.assertEqual(tu2["session"]["total_tokens"], 2090)
        self.assertEqual(tu2["session"]["calls"], 3)
        self.assertEqual(tu2["session"]["reported_calls"], 2)
        self.assertEqual(tu2["session"]["unreported_calls"], 1)
        # Combined cache_hit_rate: (600 + 200) / (1200 + 800) = 800 / 2000 = 40.0%
        self.assertEqual(tu2["session"]["cache_hit_rate"], 40.0)
        self.assertEqual(tu2["last_task"]["goal"], "第二个模型任务")
        self.assertEqual(tu2["last_task"]["model"], "gemini-3.5-flash")
        self.assertEqual(tu2["last_task"]["total_tokens"], 840)
        self.assertEqual(tu2["last_task"]["rounds"], 1)

        # Reset zeroes everything cleanly
        reset_res = ga.reset_token_usage()
        self.assertTrue(reset_res["ok"])
        self.assertEqual(reset_res["previous_token_usage"]["session"]["total_tokens"], 2090)
        tu_zero = ga.get_status()["token_usage"]
        self.assertEqual(tu_zero["session"]["total_tokens"], 0)
        self.assertEqual(tu_zero["session"]["calls"], 0)
        self.assertEqual(tu_zero["session"]["reported_calls"], 0)
        self.assertEqual(tu_zero["session"]["unreported_calls"], 0)
        self.assertEqual(tu_zero["session"]["cache_hit_rate"], 0.0)
        self.assertEqual(tu_zero["last_task"]["total_tokens"], 0)
        self.assertEqual(tu_zero["last_task"]["goal"], "")
        self.assertEqual(tu_zero["by_model"], {})

    def test_thread_safety_and_post_review_usage(self) -> None:
        ga = _make_manager(self.tmp_root / "threads", provider=GUI_PROVIDER_OPENAI)

        # _post_review records usage
        review_body = json.dumps(
            {
                "output_text": '{"x": 100, "y": 100, "confident": true}',
                "usage": {
                    "input_tokens": 300,
                    "output_tokens": 20,
                    "input_tokens_details": {"cached_tokens": 150},
                    "total_tokens": 320,
                },
            }
        ).encode("utf-8")
        with patch.object(
            gui,
            "open_abortable_http",
            side_effect=lambda *a, **kw: (None, _FakeHTTPResponse(review_body, content_type="application/json"), lambda: None),
        ):
            ga._post_review(
                "http://127.0.0.1:8317/v1/responses",
                {"Content-Type": "application/json"},
                "responses",
                "gpt-6.1-terra",
                AbortToken(),
                prompt_text="review",
                jpeg_bytes=_make_tiny_jpeg(),
                timeout_s=5.0,
            )
        self.assertEqual(ga.get_status()["token_usage"]["session"]["total_tokens"], 320)

        # Concurrent writers + readers
        ga.reset_token_usage()

        def worker(idx: int) -> None:
            for _ in range(25):
                ga._record_vision_usage(
                    model=f"model-{idx % 2}",
                    usage={"input_tokens": 100, "cached_tokens": 50, "output_tokens": 10, "total_tokens": 110},
                )
                _ = ga.get_status()["token_usage"]

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        tu = ga.get_status()["token_usage"]
        self.assertEqual(tu["session"]["calls"], 100)
        self.assertEqual(tu["session"]["reported_calls"], 100)
        self.assertEqual(tu["session"]["total_tokens"], 11000)
        self.assertEqual(tu["session"]["cache_hit_rate"], 50.0)
        self.assertEqual(tu["by_model"]["model-0"]["calls"], 50)
        self.assertEqual(tu["by_model"]["model-1"]["calls"], 50)

    def test_api_status_and_reset_endpoint_and_frontend_hooks(self) -> None:
        from relay_bridge import VoiceCompanionBridge
        from server import CompanionServer

        ws_broadcasts = []
        cfg_dir = self.tmp_root / "server_api"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        bridge = VoiceCompanionBridge(
            project_dir=ROOT,
            broadcast_json=lambda payload: ws_broadcasts.append(payload),
            broadcast_bytes=lambda _b: None,
            skip_asr_warm=True,
            skip_smart_turn_warm=True,
            fake_mic=True,
            auto_discover_orca_targets=False,
            async_prefetch_orca_targets=False,
            allow_filler_warm=False,
            allow_real_window_switch=False,
            desktop_control_config_path=cfg_dir / "dc.json",
            desktop_executor=NullBlockedDesktopExecutor(),
            screen_grabber=lambda *_a, **_kw: Image.new("RGB", (64, 48)),
            screen_window_provider=lambda: [],
            gui_agent_enable_fast_path=False,
        )
        try:
            bridge.gui_agent._record_vision_usage(
                model="gpt-6.1-terra",
                usage={
                    "input_tokens": 3000,
                    "cached_tokens": 2100,
                    "output_tokens": 150,
                    "reasoning_tokens": 25,
                    "total_tokens": 3150,
                },
            )
            srv = CompanionServer.__new__(CompanionServer)
            srv.bridge = bridge
            srv.actual_port = 18765
            srv.breeze_base_url = "http://127.0.0.1:19999"
            srv.web_dir = ROOT / "web"
            srv._fake_mic = True
            srv.enable_test_hooks = True
            srv._get_breeze_autostart_status = None
            srv._get_host_runtime_status = None

            async def _stub_breeze():
                return ({"ok": False, "status": "offline"}, {"ok": False, "voices": []})

            srv._breeze_status = _stub_breeze

            # 1) Verify `/api/status` & `POST /api/desktop_control` reset with ZERO sockets (no event loop self-pipe)
            def _run_sync_coro(coro):
                try:
                    coro.send(None)
                except StopIteration as stop:
                    return stop.value
                raise AssertionError("Unexpected pending awaitable in sync offline handler test")

            async def _fake_to_thread(fn, *args, **kwargs):
                return fn(*args, **kwargs)

            with patch.object(asyncio, "to_thread", side_effect=_fake_to_thread):
                st_req = Mock()
                st_req.host = "127.0.0.1:18765"
                st_req.headers = {"Origin": "http://127.0.0.1:18765"}
                st_resp = _run_sync_coro(srv._handle_status(st_req))
                st_data = json.loads(st_resp.text)
                tu = st_data["desktop_control"]["gui_agent"]["token_usage"]
                self.assertEqual(tu["session"]["total_tokens"], 3150)
                self.assertEqual(tu["session"]["cache_hit_rate"], 70.0)
                self.assertEqual(tu["session"]["reported_calls"], 1)
                self.assertEqual(tu["session"]["unreported_calls"], 0)
                self.assertIn("last_task", tu)
                self.assertIn("gpt-6.1-terra", tu["by_model"])

                req = Mock()

                async def _json():
                    return {"reset_gui_token_usage": True}

                req.json = _json
                rst_resp = _run_sync_coro(srv._handle_set_desktop_control(req))
                rst_data = json.loads(rst_resp.text)
                self.assertTrue(rst_data["ok"])
                self.assertEqual(rst_data["gui_agent"]["token_usage"]["session"]["total_tokens"], 0)
                self.assertEqual(rst_data["gui_agent"]["token_usage"]["session"]["calls"], 0)
                self.assertEqual(rst_data["previous_token_usage"]["session"]["total_tokens"], 3150)

            # Verify WS broadcast `desktop_control_updated` was sent on reset
            updated_msgs = [m for m in ws_broadcasts if m.get("type") == "desktop_control_updated"]
            self.assertTrue(updated_msgs, "Expected desktop_control_updated WS broadcast on reset")
            last_ws_tu = updated_msgs[-1]["desktop_control"]["gui_agent"]["token_usage"]
            self.assertEqual(last_ws_tu["session"]["total_tokens"], 0)
            self.assertEqual(last_ws_tu["by_model"], {})
        finally:
            bridge.shutdown()

        # Verify frontend DOM & wiring markers exist
        html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
        app_js = (ROOT / "web" / "app.js").read_text(encoding="utf-8")
        css = (ROOT / "web" / "styles.css").read_text(encoding="utf-8")
        for marker in ("id=\"btn-gui-tokens\"", "id=\"gui-tokens-val\"", "id=\"drw-gui-token-bar\"", "id=\"drw-gui-token-summary\"", "id=\"drw-btn-reset-gui-tokens\""):
            self.assertIn(marker, html)
        for marker in ("syncGuiTokenUsageUi", "reset_gui_token_usage", "formatCompactTokens"):
            self.assertIn(marker, app_js)
        for marker in (".title-token-pill", ".dc-token-bar"):
            self.assertIn(marker, css)


if __name__ == "__main__":
    unittest.main(verbosity=2)
