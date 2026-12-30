"""Offline isolated regression suite for AirCue Top-3 High-Yield Upgrades (Item 258).

Strictly adheres to D1 offline guard: ZERO WinMM, ZERO real desktop/Win32 calls, ZERO external network.
Covers:
  1. Append-only KV-cache friendly vision history (`AppendOnlyVisionHistory`) with block hysteresis
     compaction (no old-round images, byte-identical prefix across Round 2..N, archive only on
     threshold) + Quota Firewall (`quota_firewall_enabled` explicit & auto CPA/limited-route)
     suppressing redundant `vision_hedge` double-fire, speculative `warm_ahead_vision`, and
     unnecessary `auto_second_look` while keeping default tests backward-compatible.
  2. Dual-layer `softPause / hardPause` Live dispatch gate (`LiveDispatchGate`) with 380ms
     noise auto-recovery vs hard invalidation on real stop words (`停`/`算了`/`别动`) and
     mid-task P1 steer redirects + 1.25s physical keyboard typing audio guard (`KeyboardAudioGuard`)
     excluding AI-injected synthetic keys and ALWAYS preserving Esc / explicit Stop emergency stop.
  3. Three-tier `ProgressTier` (`no_change` / `local_popup_only` / `meaningful_progress`) with
     20x10 spatial popover mask + Period 1/2/3/4 `ActionCycleBreaker` immediately injecting
     circuit-breaker strategy-switch / `working_notes` convergence prompt.
  4. Strict stream system prompt (<3716 bytes) and Gemini Live setup payload budget enforcement.
"""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw

PROJECT_DIR = Path(__file__).resolve().parents[1]
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))
TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

import desktop_actions as da
import gemini_live_client as glc
import gui_agent as gui
import screen_frames as sf
from speculative_early_act import SpeculativeEarlyActManager
from verify_gui_action_guard import CLICK, DONE, Fixture, batch, isolated
from verify_gui_first_round import Reply, URL
from verify_gui_user_control import live


def _make_scene(bg=(24, 30, 42), *, size=(1280, 720), rect=None, rect_color=(220, 90, 40)):
    img = Image.new("RGB", size, bg)
    if rect is not None:
        d = ImageDraw.Draw(img)
        d.rectangle(rect, fill=rect_color)
    return img


class FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, delta_s: float) -> float:
        self.now += float(delta_s)
        return self.now


class AirCuePillar1KVAndQuotaFirewallTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(isolated())
        cls.enterClassContext(patch.object(da, "_user32", None, create=True))
        cls.enterClassContext(patch.object(gui, "open_abortable_http", side_effect=AssertionError("transport")))

    def test_append_only_prefix_stability_and_block_hysteresis_compaction(self):
        hist = gui.AppendOnlyVisionHistory(
            goal="整理多页搜索结果并汇总",
            app_hint="Edge",
            compact_trigger_rounds=5,
            keep_recent_rounds=2,
        )
        p0 = hist.render_prefix(record_metrics=True)
        self.assertIn("用户目标 (goal): 整理多页搜索结果并汇总", p0)
        self.assertIn("目标应用提示 (app_hint): Edge", p0)

        prefixes = []
        for r in range(1, 6):
            compacted = hist.commit_round(
                {
                    "round": r,
                    "steps": [{"action": "scroll", "delta": -480}],
                    "ok": True,
                    "completed_steps": 1,
                    "stale_target": False,
                    "error": "",
                    "error_code": "",
                    "thought": "",
                    "progress_tier": "meaningful_progress",
                    # Ephemeral binary/image fields MUST be stripped from text history
                    "jpeg_bytes": b"FAKE_OLD_JPEG_BYTES",
                    "raw_image": "SHOULD_NOT_APPEAR",
                    "image_b64": "AAAA",
                }
            )
            self.assertFalse(compacted, f"Should not compact before trigger at round {r}")
            pref = hist.render_prefix(record_metrics=True)
            self.assertNotIn("FAKE_OLD_JPEG_BYTES", pref)
            self.assertNotIn("SHOULD_NOT_APPEAR", pref)
            self.assertNotIn('"error": ""', pref)
            if prefixes:
                # Strict append-only guarantee: every round extends previous prefix byte-for-byte!
                self.assertTrue(pref.startswith(prefixes[-1]), f"Round {r} mutated earlier KV prefix!")
            prefixes.append(pref)

        self.assertEqual(hist.compaction_count, 0)
        self.assertGreaterEqual(hist.prefix_reused_rounds, 4)

        # Round 6 exceeds trigger (6 > 5) -> ONE block hysteresis compaction archives R1-R4, keeps R5-R6
        compacted_6 = hist.commit_round(
            {"round": 6, "steps": [{"action": "click", "x_norm": 400, "y_norm": 300}], "ok": True, "completed_steps": 1}
        )
        self.assertTrue(compacted_6)
        self.assertEqual(hist.compaction_count, 1)
        self.assertEqual(hist.archived_rounds_count, 4)
        p6 = hist.render_prefix(record_metrics=True)
        self.assertIn("[已归档历史块 R1-R4]:", p6)
        self.assertEqual(len(hist.committed_entries), 2)

        # Round 7 and 8 after compaction are ONCE AGAIN strictly append-only byte-for-byte!
        self.assertFalse(
            hist.commit_round({"round": 7, "steps": [{"action": "scroll", "delta": -360}], "ok": True, "completed_steps": 1})
        )
        p7 = hist.render_prefix(record_metrics=True)
        self.assertTrue(p7.startswith(p6))
        self.assertFalse(
            hist.commit_round({"round": 8, "steps": [{"action": "scroll", "delta": -360}], "ok": True, "completed_steps": 1})
        )
        p8 = hist.render_prefix(record_metrics=True)
        self.assertTrue(p8.startswith(p7))
        self.assertEqual(hist.compaction_count, 1)

    def test_e2e_multi_round_kv_prefix_and_single_current_image_only(self):
        f = Fixture()
        f.ga._vision_caller = None
        f.ga.config.provider = gui.GUI_PROVIDER_OPENAI
        f.ga.config.openai_base_url = URL
        f.ga.config.openai_model = "gpt-4o"
        f.ga.config.openai_api_format = "chat_completions"
        f.ga.config.max_rounds = 8
        f.ga._kv_compact_trigger_rounds = 3
        f.ga._kv_compact_keep_recent = 2
        f.ga._resolve_openai_api_key = lambda **kw: ("", "none")

        # Distinct visual frames per round so ProgressTier sees real changes
        frame_idx = [0]

        def grab(*args, **kwargs):
            frame_idx[0] += 1
            c = min(240, 20 + frame_idx[0] * 35)
            return _make_scene((c, 40, 60))

        real_sv = sf.ScreenVisionManager(
            window_provider=lambda: [{**f.window(), "rect": (0, 0, 1280, 720)}],
            grabber=grab,
        )
        f.ga.screen_vision = real_sv
        f.dc._get_last_capture_meta = real_sv.get_last_capture_meta
        f.dc._compare_patch_at = lambda *a, **kw: {"ok": True, "changed": False, "mad": 0.0}

        replies = [
            "@note 第一项数据=100\nclick 200 300 按钮1\n",
            "@note 第二项数据=200\nclick 400 300 按钮2\n",
            "@note 第三项数据=300\nclick 600 300 按钮3\n",
            "@note 第四项数据=400\nclick 800 300 按钮4\n",
            "done 全部四项汇总完成\n",
        ]
        seen_bodies = []

        def fake_post(endpoint, *, body, headers, **kw):
            payload = json.loads(body)
            seen_bodies.append(payload)
            txt = replies[len(seen_bodies) - 1]
            data = {"choices": [{"delta": {"content": txt}}]}
            resp = Reply(b"data: " + json.dumps(data, ensure_ascii=False).encode("utf-8") + b"\n")
            return None, resp, resp.close

        with patch.object(gui, "open_abortable_http", fake_post):
            res = f.ga.run_goal("逐项收集四组数据并汇总", scope="window")

        self.assertTrue(res["ok"], res)
        self.assertEqual(len(seen_bodies), 5)

        # Every round sends ONLY the single current frame image (old round images discarded!)
        prompts = []
        for idx, body in enumerate(seen_bodies):
            content = body["messages"][1]["content"]
            img_parts = [p for p in content if p.get("type") == "image_url"]
            self.assertEqual(len(img_parts), 1, f"Round {idx + 1} must carry only current frame image")
            prompts.append(content[0]["text"])

        # Extract stable prefix before dynamic "第 X/8 轮" line
        def _prefix_part(p: str) -> str:
            return p.split("\n第 ", 1)[0]

        p2_pre, p3_pre, p4_pre = _prefix_part(prompts[1]), _prefix_part(prompts[2]), _prefix_part(prompts[3])
        self.assertTrue(p3_pre.startswith(p2_pre), "Round 3 KV prefix must extend Round 2 byte-for-byte!")
        self.assertTrue(p4_pre.startswith(p3_pre), "Round 4 KV prefix must extend Round 3 byte-for-byte!")
        # Round 5 has 4 committed rounds > trigger=3 -> block hysteresis compaction archived R1-R2!
        self.assertIn("[已归档历史块 R1-R2]:", prompts[4])
        # All working_notes survive compaction intact!
        for note in ("第一项数据=100", "第二项数据=200", "第三项数据=300", "第四项数据=400"):
            self.assertIn(note, prompts[4])
        stats = f.ga.snapshot()["stats"]
        self.assertGreaterEqual(stats["kv_prefix_reused_rounds"], 2)
        self.assertEqual(stats["kv_block_compactions"], 1)

    def test_quota_firewall_blocks_hedge_ahead_and_auto_cpa_route(self):
        # 1) Explicit quota_firewall_enabled=True blocks concurrent vision_hedge even when primary stalls > hedge_ms
        f = Fixture()
        calls = []

        def slow_primary(**kw):
            calls.append(kw["model"])
            time.sleep(0.08)
            return "done ok\n"

        ga_fw = gui.GuiAgentManager(
            desktop_actions=f.dc,
            screen_vision=f,
            allow_external=False,
            enable_fast_path=False,
            vision_caller=slow_primary,
            hedge_ms=25,
            quota_firewall_enabled=True,
        )
        r_fw = ga_fw.run_goal("测试配额防火墙关闭对冲双发", scope="window")
        self.assertTrue(r_fw["ok"], r_fw)
        self.assertEqual(len(calls), 1, "Quota firewall MUST suppress concurrent hedge double-fire!")
        snap_fw = ga_fw.snapshot()
        self.assertTrue(snap_fw["quota_firewall_active"])
        self.assertEqual(snap_fw["quota_firewall_reason"], "explicit_enabled")
        self.assertEqual(snap_fw["stats"]["vision_hedge_fired"], 0)
        self.assertGreaterEqual(snap_fw["stats"]["quota_firewall_hedge_blocked"], 1)

        # 2) Explicit quota_firewall_enabled=True blocks speculative warm_ahead_vision (0 extra calls)
        warm_calls = []
        ga_fw._vision_caller = lambda **kw: (warm_calls.append(kw) or "done ahead\n")
        cap = f.capture(scope="window")
        warm_res = ga_fw.warm_ahead_vision(goal="帮我打开设置", cap=cap, abort_token=gui.AbortToken(0))
        self.assertIsNone(warm_res)
        self.assertEqual(warm_calls, [])
        self.assertGreaterEqual(ga_fw.snapshot()["stats"]["quota_firewall_ahead_blocked"], 1)

        # 3) Auto mode (quota_firewall_enabled=None) auto-activates for CPA routes (`cpa/gpt-6.1-sol`)
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "desktop-control.json"
            ga_cpa = gui.GuiAgentManager(
                desktop_actions=f.dc,
                screen_vision=f,
                config_path=cfg_path,
                allow_external=False,
                enable_fast_path=False,
            )
            ga_cpa.update_config(
                provider="openai_compat",
                openai_base_url="http://127.0.0.1:8317/v1",
                openai_model="cpa/gpt-6.1-sol",
            )
            s_cpa = ga_cpa.snapshot()
            self.assertTrue(s_cpa["quota_firewall_active"])
            self.assertEqual(s_cpa["quota_firewall_reason"], "auto_cpa_route")
            # Auto CPA firewall suppresses speculative ahead preflight
            self.assertIsNone(ga_cpa.warm_ahead_vision(goal="点搜索框", cap=cap, abort_token=gui.AbortToken(0)))
            self.assertGreaterEqual(ga_cpa.snapshot()["stats"]["quota_firewall_ahead_blocked"], 1)

            # Explicit override persists cleanly to desktop-control.json and reloads
            ga_cpa.update_config(quota_firewall_enabled=True)
            ga_reloaded = gui.GuiAgentManager(
                desktop_actions=f.dc,
                screen_vision=f,
                config_path=cfg_path,
                allow_external=False,
                enable_fast_path=False,
            )
            self.assertIs(ga_reloaded.config.quota_firewall_enabled, True)
            ga_reloaded.update_config(quota_firewall_enabled=False)
            self.assertFalse(ga_reloaded.snapshot()["quota_firewall_active"])
            self.assertEqual(ga_reloaded.snapshot()["quota_firewall_reason"], "explicit_disabled")


class AirCuePillar2DualGateAndKeyboardGuardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(isolated())
        cls.enterClassContext(patch.object(da, "_user32", None, create=True))
        cls.enterClassContext(patch.object(gui, "open_abortable_http", side_effect=AssertionError("transport")))

    def test_dispatch_gate_soft_pause_380ms_auto_recovery_and_hard_escalation(self):
        clk = FakeClock(10.0)
        gate = da.LiveDispatchGate(recovery_ms=380, clock=clk, use_background_timer=False)
        self.assertEqual(gate.mode, "open")
        self.assertEqual(gate.generation, 0)

        # softPause freezes without bumping generation
        res = gate.soft_pause(reason="cough_noise")
        self.assertTrue(res["soft_paused"])
        self.assertEqual(gate.mode, "soft_paused")
        self.assertEqual(gate.generation, 0)

        # Still frozen at 350ms
        clk.advance(0.350)
        self.assertEqual(gate.mode, "soft_paused")

        # Auto-recovers cleanly at 380ms with generation unchanged!
        clk.advance(0.035)
        self.assertEqual(gate.mode, "open")
        self.assertEqual(gate.generation, 0)
        self.assertEqual(gate.snapshot()["stats"]["soft_auto_resumes"], 1)

        # softPause -> escalate to hardPause atomically increments generation
        gate.soft_pause(reason="partial_speech")
        self.assertEqual(gate.mode, "soft_paused")
        new_gen = gate.escalate_soft_pause_to_hard(reason="voice_stop")
        self.assertEqual(new_gen, 1)
        self.assertEqual(gate.mode, "hard_paused")
        self.assertEqual(gate.snapshot()["stats"]["escalations_to_hard"], 1)
        ok, why = gate.wait_before_dispatch()
        self.assertFalse(ok)
        self.assertEqual(why, "voice_stop")

        gate.clear_hard_pause(reason="new_turn")
        self.assertEqual(gate.mode, "open")
        self.assertEqual(gate.wait_before_dispatch(), (True, "open"))

    def test_live_soft_pause_noise_recovers_vs_hard_stop_and_steer(self):
        # 1) Noise / cough (`serverContent.interrupted` with no words for 380ms) during active gui_agent:
        #    MUST softPause briefly and auto-resume WITHOUT killing the running desktop task!
        f = Fixture()
        b = live(f)
        b.screen_vision = SimpleNamespace(memory=SimpleNamespace(end=Mock()))
        b._abort_live_breeze_stream = Mock(return_value=0)
        b._clear_audio_queue_locked = Mock()
        b._cancel_aborts = Mock()
        b.voice_engine = SimpleNamespace(gemini_live=SimpleNamespace(live_voice_output="native"))
        client = glc.GeminiLiveClient(
            glc.GeminiLiveConfig(),
            allow_external=False,
            on_interrupted=b._on_live_interrupted,
            on_input_transcription=b._on_live_input_transcription,
            on_turn_complete=b._on_live_turn_complete,
            accept_desktop_call=b._accept_live_desktop_call,
        )
        b.receive = client._handle_server_json
        b.hear = lambda text, final=True: b.receive(
            dict(serverContent=dict(inputTranscription=dict(text=text, finished=final)))
        )

        # Configure real-clock 380ms gate on desktop_actions
        f.dc.dispatch_gate = da.LiveDispatchGate(recovery_ms=380)
        entered_r1 = threading.Event()
        proceed_r1 = threading.Event()
        round_calls = [0]

        def vision_noise(**kw):
            round_calls[0] += 1
            if round_calls[0] == 1:
                entered_r1.set()
                proceed_r1.wait(timeout=2.0)
                return batch(CLICK)
            return DONE

        f.ga._vision_caller = vision_noise
        result_box = {}

        def _worker():
            result_box["res"] = f.run()

        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        self.assertTrue(entered_r1.wait(timeout=2.0))
        self.assertTrue(f.ga.active)

        # Fire ambient-noise `interrupted` while gui_agent is active
        t_irq = time.monotonic()
        b.receive(dict(serverContent=dict(interrupted=True)))
        self.assertEqual(f.dc.dispatch_gate.mode, "soft_paused")
        self.assertFalse(f.dc.is_emergency_stopped)
        # Release R1 action while gate is soft-paused -> it freezes until 380ms recovery, then succeeds!
        proceed_r1.set()
        t.join(timeout=3.0)
        elapsed_ms = (time.monotonic() - t_irq) * 1000.0
        self.assertFalse(t.is_alive())
        self.assertTrue(result_box["res"]["ok"], result_box["res"])
        self.assertEqual(result_box["res"]["status"], "done")
        self.assertEqual(f.inputs, ["click_at"])
        self.assertGreaterEqual(elapsed_ms, 340.0, "Dispatch must have waited through the 380ms softPause window")
        self.assertGreaterEqual(f.dc.dispatch_gate.snapshot()["stats"]["soft_auto_resumes"], 1)

        # 2) True stop phrase ("算了" / "别动" / "停") during active task -> hardPause + emergency_stop!
        for stop_word in ("停", "算了", "别动"):
            f2 = Fixture()
            b2 = live(f2)
            b2.screen_vision = SimpleNamespace(memory=SimpleNamespace(end=Mock()))
            b2._abort_live_breeze_stream = Mock(return_value=0)
            b2._clear_audio_queue_locked = Mock()
            b2._cancel_aborts = Mock()
            b2.voice_engine = SimpleNamespace(gemini_live=SimpleNamespace(live_voice_output="native"))
            c2 = glc.GeminiLiveClient(
                glc.GeminiLiveConfig(),
                allow_external=False,
                on_interrupted=b2._on_live_interrupted,
                on_input_transcription=b2._on_live_input_transcription,
                on_turn_complete=b2._on_live_turn_complete,
                accept_desktop_call=b2._accept_live_desktop_call,
            )
            b2.receive = c2._handle_server_json
            b2.hear = lambda text, final=True, _b=b2: _b.receive(
                dict(serverContent=dict(inputTranscription=dict(text=text, finished=final)))
            )
            e2 = threading.Event()
            p2 = threading.Event()

            def _vis_stop(**kw):
                e2.set()
                p2.wait(timeout=2.0)
                return batch(CLICK)

            f2.ga._vision_caller = _vis_stop
            box2 = {}
            th2 = threading.Thread(target=lambda: box2.setdefault("res", f2.run()), daemon=True)
            th2.start()
            self.assertTrue(e2.wait(timeout=2.0))
            b2.receive(dict(serverContent=dict(interrupted=True)))
            self.assertEqual(f2.dc.dispatch_gate.mode, "soft_paused")
            b2.hear(stop_word, final=True)
            p2.set()
            th2.join(timeout=2.0)
            self.assertEqual(box2["res"]["status"], "emergency_stopped", stop_word)
            self.assertEqual(f2.inputs, [], f"Zero clicks allowed after stop word {stop_word!r}")
            self.assertEqual(f2.dc.dispatch_gate.mode, "hard_paused")

        # 3) Mid-task correction/steer ("不对，点右边那个") during softPause -> escalates stale step & steers P1!
        f3 = Fixture()
        b3 = live(f3)
        b3.screen_vision = SimpleNamespace(memory=SimpleNamespace(end=Mock()))
        b3._abort_live_breeze_stream = Mock(return_value=0)
        b3._clear_audio_queue_locked = Mock()
        b3._cancel_aborts = Mock()
        b3.voice_engine = SimpleNamespace(gemini_live=SimpleNamespace(live_voice_output="native"))
        c3 = glc.GeminiLiveClient(
            glc.GeminiLiveConfig(),
            allow_external=False,
            on_interrupted=b3._on_live_interrupted,
            on_input_transcription=b3._on_live_input_transcription,
            on_turn_complete=b3._on_live_turn_complete,
            accept_desktop_call=b3._accept_live_desktop_call,
        )
        b3.receive = c3._handle_server_json
        b3.hear = lambda text, final=False: b3.receive(
            dict(serverContent=dict(inputTranscription=dict(text=text, finished=final)))
        )

        e3 = threading.Event()
        prompts_3 = []

        def _vis_steer(**kw):
            prompts_3.append(kw["prompt_text"])
            if len(prompts_3) == 1:
                e3.set()
                # Hold briefly so partial steer arrives right after softPause
                time.sleep(0.08)
                return "@note 已定位菜单\nclick 100 100 旧按钮\n"
            return "done 已按新指示点击右边按钮\n"

        f3.ga._vision_caller = _vis_steer
        box3 = {}
        th3 = threading.Thread(target=lambda: box3.setdefault("res", f3.run()), daemon=True)
        th3.start()
        self.assertTrue(e3.wait(timeout=2.0))
        b3.receive(dict(serverContent=dict(interrupted=True)))
        self.assertEqual(f3.dc.dispatch_gate.mode, "soft_paused")
        # Mid-sentence correction partial immediately escalates stale step & injects steer_message
        b3.hear("不对，点右边那个", final=False)
        th3.join(timeout=3.0)
        self.assertTrue(box3["res"]["ok"], box3["res"])
        self.assertEqual(len(prompts_3), 2)
        self.assertIn("不对，点右边那个", prompts_3[1])
        self.assertIn("已定位菜单", prompts_3[1])
        # The stale old click MUST NOT have fired after steer escalation!
        self.assertEqual(f3.inputs, [])

    def test_keyboard_audio_guard_1250ms_window_synthetic_exclusion_and_esc_bypass(self):
        clk = FakeClock(50.0)
        guard = da.KeyboardAudioGuard(window_s=1.25, clock=clk)

        # Idle: not suppressed
        sup, _ = guard.is_mic_suppressed(speech_active=False)
        self.assertFalse(sup)

        # AI-injected synthetic keyboard event MUST NOT arm suppression
        guard.note_synthetic_key_event()
        self.assertFalse(guard.note_physical_key_event(vk=0x41, from_poll=True))
        sup_syn, _ = guard.is_mic_suppressed(speech_active=False)
        self.assertFalse(sup_syn)
        self.assertGreaterEqual(guard.snapshot()["synthetic_ignored"], 1)

        # Real physical typing at t=50.2 arms 1.25s sliding window (50.2 .. 51.45)
        clk.advance(0.20)
        self.assertTrue(guard.note_physical_key_event(vk=0x41))  # 'A'
        sup_1, meta_1 = guard.is_mic_suppressed(speech_active=False, count_chunk=True)
        self.assertTrue(sup_1)
        self.assertAlmostEqual(meta_1["remaining_s"], 1.25, places=2)

        # Still suppressed at +1.20s, and while user is already speaking (`speech_active=True`) never clips!
        clk.advance(1.20)
        self.assertTrue(guard.is_mic_suppressed(speech_active=False)[0])
        self.assertFalse(guard.is_mic_suppressed(speech_active=True)[0])

        # Sliding refresh at +1.20s (t=51.40) pushes expiry out to t=52.65
        self.assertTrue(guard.note_physical_key_event(vk=0x42))  # 'B'
        clk.advance(0.50)  # t=51.90
        self.assertTrue(guard.is_mic_suppressed(speech_active=False)[0])

        # Expires cleanly after 1.25s of quiet keyboard
        clk.advance(0.80)  # t=52.70 (> 51.40 + 1.25)
        self.assertFalse(guard.is_mic_suppressed(speech_active=False)[0])

        # Esc key (0x1B) NEVER arms suppression
        self.assertFalse(guard.note_physical_key_event(vk=da._VK_ESCAPE))
        self.assertFalse(guard.is_mic_suppressed(speech_active=False)[0])

        # Wired into VoiceRelayBridge: suppresses PCM & false `interrupted`, while explicit Stop / Esc still works!
        f = Fixture()
        f.dc.keyboard_audio_guard = da.KeyboardAudioGuard(window_s=1.25, clock=clk)
        b = live(f)
        b.screen_vision = SimpleNamespace(memory=SimpleNamespace(end=Mock()))
        b._abort_live_breeze_stream = Mock(return_value=0)
        b._clear_audio_queue_locked = Mock()
        b._cancel_aborts = Mock()
        b.voice_engine = SimpleNamespace(gemini_live=SimpleNamespace(live_voice_output="native"))

        f.dc.keyboard_audio_guard.note_physical_key_event(vk=0x43)  # User typing 'C'
        raw_pcm = b"\x11\x22" * 160
        out_pcm, muted = b._filter_live_mic_pcm_with_keyboard_guard(raw_pcm)
        self.assertTrue(muted)
        self.assertEqual(len(out_pcm), len(raw_pcm))
        self.assertEqual(out_pcm, bytes(len(raw_pcm)), "Suppressed mic chunk must become silent PCM")

        # False `interrupted` during 1.25s typing window is suppressed (does NOT pause or kill task!)
        b._on_live_interrupted()
        self.assertEqual(f.dc.dispatch_gate.mode, "open")
        self.assertEqual(f.dc.snapshot()["abort_epoch"], 0)
        self.assertGreaterEqual(f.dc.keyboard_audio_guard.snapshot()["suppressed_interrupts"], 1)

        # Explicit Stop button (`emergency_stop_desktop`) STILL triggers immediate emergency stop even during typing!
        b.emergency_stop_desktop(reason="manual_stop_button")
        self.assertTrue(f.dc.is_emergency_stopped)
        self.assertEqual(f.dc.dispatch_gate.mode, "hard_paused")


class AirCuePillar3ProgressTierCycleBreakerAndBudgetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(isolated())
        cls.enterClassContext(patch.object(da, "_user32", None, create=True))
        cls.enterClassContext(patch.object(gui, "open_abortable_http", side_effect=AssertionError("transport")))

    def test_progress_tier_no_change_local_popup_and_meaningful_progress(self):
        base_img = _make_scene((24, 30, 42))
        _, base_thumb = sf.compute_frame_signature(base_img)
        base_grid = gui.compute_grid_20x10_luma(base_img)
        prev_info = {
            "hwnd": 42,
            "title": "Workspace",
            "scope": "window",
            "bbox": [0, 0, 1280, 720],
            "whole_thumb": base_thumb,
            "grid_20x10": base_grid,
        }

        # 1) Identical frame -> no_change
        r_none = gui.classify_round_progress(
            prev_info=prev_info,
            cur_info=dict(prev_info),
            executed_steps=[{"action": "click", "x_norm": 500, "y_norm": 500}],
        )
        self.assertEqual(r_none["tier"], gui.PROGRESS_TIER_NO_CHANGE)

        # 2) Small localized popover box (120x90) near toolbar -> local_popup_only
        pop_img = _make_scene((24, 30, 42), rect=(200, 60, 320, 150), rect_color=(240, 240, 240))
        _, pop_thumb = sf.compute_frame_signature(pop_img)
        pop_grid = gui.compute_grid_20x10_luma(pop_img)
        r_pop = gui.classify_round_progress(
            prev_info=prev_info,
            cur_info={**prev_info, "whole_thumb": pop_thumb, "grid_20x10": pop_grid},
            executed_steps=[{"action": "click", "x_norm": 200, "y_norm": 120}],
        )
        self.assertEqual(r_pop["tier"], gui.PROGRESS_TIER_LOCAL_POPUP_ONLY)

        # 3) Broad workspace change -> meaningful_progress
        changed_img = _make_scene((210, 215, 225))
        _, ch_thumb = sf.compute_frame_signature(changed_img)
        ch_grid = gui.compute_grid_20x10_luma(changed_img)
        r_big = gui.classify_round_progress(
            prev_info=prev_info,
            cur_info={**prev_info, "whole_thumb": ch_thumb, "grid_20x10": ch_grid},
            executed_steps=[{"action": "click", "x_norm": 500, "y_norm": 500}],
        )
        self.assertEqual(r_big["tier"], gui.PROGRESS_TIER_MEANINGFUL_PROGRESS)

        # 4) Window title switch -> meaningful_progress
        r_win = gui.classify_round_progress(
            prev_info=prev_info,
            cur_info={**prev_info, "title": "Workspace - Results"},
            executed_steps=[{"action": "click", "x_norm": 500, "y_norm": 500}],
        )
        self.assertEqual(r_win["tier"], gui.PROGRESS_TIER_MEANINGFUL_PROGRESS)

    def test_cycle_breaker_detects_periods_1_2_3_4_and_stagnation(self):
        # Period 1: A -> A (jittered coordinates within 20-unit bucket + no_change)
        cb1 = gui.ActionCycleBreaker()
        r1 = cb1.record(round_idx=1, steps=[{"action": "click", "x_norm": 502, "y_norm": 301}], progress_tier="no_change")
        self.assertFalse(r1["tripped"])
        r2 = cb1.record(round_idx=2, steps=[{"action": "click", "x_norm": 498, "y_norm": 304}], progress_tier="no_change")
        self.assertTrue(r2["tripped"])
        self.assertEqual(r2["period"], 1)
        self.assertIn("周期 1 步重复循环", r2["prompt_warning"])

        # Period 2: A -> B -> A -> B (even when frames toggle visually!)
        cb2 = gui.ActionCycleBreaker()
        seq2 = [
            [{"action": "click", "x_norm": 200, "y_norm": 200}],
            [{"action": "click", "x_norm": 800, "y_norm": 200}],
            [{"action": "click", "x_norm": 202, "y_norm": 199}],
            [{"action": "click", "x_norm": 799, "y_norm": 201}],
        ]
        res2 = None
        for idx, st in enumerate(seq2, start=1):
            res2 = cb2.record(round_idx=idx, steps=st, progress_tier="meaningful_progress")
            if idx < 4:
                self.assertFalse(res2["tripped"])
        self.assertTrue(res2["tripped"])
        self.assertEqual(res2["period"], 2)
        self.assertIn("周期 2 步重复循环", res2["prompt_warning"])

        # Period 3: A -> B -> C -> A -> B -> C
        cb3 = gui.ActionCycleBreaker()
        base3 = [
            [{"action": "click", "x_norm": 100, "y_norm": 100}],
            [{"action": "click", "x_norm": 500, "y_norm": 100}],
            [{"action": "scroll", "delta": -480}],
        ]
        res3 = None
        for idx, st in enumerate(base3 + base3, start=1):
            res3 = cb3.record(round_idx=idx, steps=st, progress_tier="meaningful_progress")
            if idx < 6:
                self.assertFalse(res3["tripped"])
        self.assertTrue(res3["tripped"])
        self.assertEqual(res3["period"], 3)
        self.assertIn("周期 3 步重复循环", res3["prompt_warning"])

        # Period 4: A -> B -> C -> D -> A -> B -> C -> D
        cb4 = gui.ActionCycleBreaker()
        base4 = [
            [{"action": "click", "x_norm": 100, "y_norm": 200}],
            [{"action": "click", "x_norm": 300, "y_norm": 200}],
            [{"action": "click", "x_norm": 500, "y_norm": 200}],
            [{"action": "click", "x_norm": 700, "y_norm": 200}],
        ]
        res4 = None
        for idx, st in enumerate(base4 + base4, start=1):
            res4 = cb4.record(round_idx=idx, steps=st, progress_tier="meaningful_progress")
            if idx < 8:
                self.assertFalse(res4["tripped"])
        self.assertTrue(res4["tripped"])
        self.assertEqual(res4["period"], 4)
        self.assertIn("周期 4 步重复循环", res4["prompt_warning"])

        # Consecutive no_change across distinct actions triggers stagnation breaker
        cb_nc = gui.ActionCycleBreaker()
        self.assertFalse(cb_nc.record(round_idx=1, steps=[{"action": "scroll", "delta": -480}], progress_tier="no_change")["tripped"])
        r_nc = cb_nc.record(round_idx=2, steps=[{"action": "click", "x_norm": 400, "y_norm": 400}], progress_tier="no_change")
        self.assertTrue(r_nc["tripped"])
        self.assertEqual(r_nc["reason"], "consecutive_no_change")

        # Paint mode productive drag strokes are exempted from false positive
        cb_paint = gui.ActionCycleBreaker(paint_mode=True)
        for idx in range(1, 5):
            r_p = cb_paint.record(
                round_idx=idx,
                steps=[{"action": "drag", "x1_norm": 300, "y1_norm": 300, "x2_norm": 600, "y2_norm": 300}],
                progress_tier="meaningful_progress",
            )
            self.assertFalse(r_p["tripped"])

    def test_e2e_gui_agent_injects_cycle_breaker_warning_on_ab_loop(self):
        f = Fixture()
        f.ga.config.max_rounds = 8
        # Alternating two-state visual frames (A <-> B)
        frame_toggle = [0]

        def grab(*args, **kwargs):
            frame_toggle[0] += 1
            bg = (24, 30, 42) if frame_toggle[0] % 2 == 1 else (90, 110, 140)
            return _make_scene(bg)

        real_sv = sf.ScreenVisionManager(
            window_provider=lambda: [{**f.window(), "rect": (0, 0, 1280, 720)}],
            grabber=grab,
        )
        f.ga.screen_vision = real_sv
        f.dc._get_last_capture_meta = real_sv.get_last_capture_meta
        f.dc._compare_patch_at = lambda *a, **kw: {"ok": True, "changed": False, "mad": 0.0}

        prompts_seen = []
        plan_seq = [
            "@note 已打开主页面\nclick 200 300 菜单A\n",
            "click 800 300 菜单B\n",
            "click 200 300 菜单A\n",
            "click 800 300 菜单B\n",
            "done 收到熔断警告，已基于工作便签立即收口汇总\n",
        ]

        def vision_cb(**kw):
            prompts_seen.append(kw["prompt_text"])
            return plan_seq[len(prompts_seen) - 1]

        f.ga._vision_caller = vision_cb
        res = f.ga.run_goal("查找设置并总结", scope="window")
        self.assertTrue(res["ok"], res)
        self.assertEqual(len(prompts_seen), 5)
        self.assertIn("【循环熔断警告】", prompts_seen[4])
        self.assertIn("周期 2 步重复循环", prompts_seen[4])
        self.assertIn("严禁再次重复上述循环路径", prompts_seen[4])
        self.assertIn("working_notes", prompts_seen[4])
        self.assertGreaterEqual(f.ga.snapshot()["stats"]["cycle_breaker_trips"], 1)

    def test_prompt_and_live_setup_payload_budgets_preserved(self):
        stream_prompt_bytes = len(gui.GUI_AGENT_STREAM_SYSTEM_PROMPT.encode("utf-8"))
        self.assertLess(
            stream_prompt_bytes,
            3716,
            f"GUI_AGENT_STREAM_SYSTEM_PROMPT exceeded 3716B budget: {stream_prompt_bytes}B",
        )
        client = glc.GeminiLiveClient(glc.GeminiLiveConfig(), allow_external=False)
        setup_payload = client.build_setup_payload()
        setup_bytes = len(json.dumps(setup_payload, ensure_ascii=False).encode("utf-8"))
        tools = setup_payload["setup"]["tools"][0]["functionDeclarations"]
        tools_bytes = len(json.dumps(tools, ensure_ascii=False).encode("utf-8"))
        self.assertLessEqual(setup_bytes, 16384, f"Live setup payload exceeded 16KB budget: {setup_bytes}B")
        self.assertLessEqual(tools_bytes, 9000, f"Live tool declarations exceeded 9KB budget: {tools_bytes}B")
        self.assertCountEqual(
            [t["name"] for t in tools],
            [
                "operate_desktop",
                "quick_desktop_action",
                "look_at_screen",
                "dispatch_to_orca",
                "check_orca_progress",
                "steer_or_cancel_orca",
            ],
        )


if __name__ == "__main__":
    unittest.main()
