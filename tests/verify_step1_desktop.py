"""Isolated unit & Playwright regression tests for Step 1 (backend_version=9):
- Global hotkey parsing, env override, and single-source F8 deduplication (Python + Browser + WS)
- Win32 system tray lifecycle (add/toggle/menu/TaskbarCreated/idempotent cleanup + GDI icon)
- Breeze auto-detection, proxy-bypass reuse, hidden no-console launch, and test-mode isolation

Strictly isolated: 0 WinMM calls, 0 console errors, 0 real Win32 global hooks, 0 real Breeze spawns.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Dict, List
from unittest.mock import patch

sys.dont_write_bytecode = True

from playwright.sync_api import sync_playwright

_TESTS_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _TESTS_DIR.parent
for _p in (str(_REPO_ROOT), str(_TESTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from breeze_autostart import (
    BreezeAutoStarter,
    CREATE_NO_WINDOW,
    build_breeze_command,
    resolve_breeze_paths,
)
from frameless_host import (
    DEFAULT_PTT_HOTKEY,
    DEFAULT_TOGGLE_HOTKEY,
    GlobalHotkeyCoordinator,
    IDM_TRAY_EXIT,
    IDM_TRAY_TOGGLE,
    MOD_ALT,
    MOD_CONTROL,
    MOD_SHIFT,
    TRAY_MENU_LABELS,
    TrayLifecycleController,
    VK_F8,
    VK_SPACE,
    _create_parasite_icon,
    parse_hotkey_spec,
    resolve_hotkey_config,
    user32,
)
from relay_bridge import CompanionOrca, FakeStubMicrophone, proto_relay
from server import CompanionServer
from verify_conversation_breeze import fixture, request

ROOT = Path(__file__).resolve().parent.parent
PROMPT = "今天天气不错我们聊两句吧"


class _FakeClock:
    def __init__(self, start: float = 100.0):
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> None:
        self.t += dt


def test_global_hotkey_parsing_and_dedupe() -> None:
    # Default parsing
    ptt_def, tog_def = resolve_hotkey_config({})
    assert ptt_def.vk == VK_F8 and ptt_def.modifiers == 0 and ptt_def.label == DEFAULT_PTT_HOTKEY
    assert tog_def.vk == VK_SPACE and tog_def.modifiers == (MOD_CONTROL | MOD_ALT)
    assert tog_def.label == DEFAULT_TOGGLE_HOTKEY

    # Env overrides
    ptt_ov, tog_ov = resolve_hotkey_config(
        {"PARASITE_PTT_HOTKEY": "F9", "PARASITE_TOGGLE_HOTKEY": "Ctrl+Shift+K"}
    )
    assert ptt_ov.label == "F9" and ptt_ov.vk == 0x78
    assert tog_ov.label == "Ctrl+Shift+K" and tog_ov.modifiers == (MOD_CONTROL | MOD_SHIFT) and tog_ov.vk == ord("K")

    # Invalid override safely falls back to default
    bad_tog = parse_hotkey_spec("NotAKey", default=DEFAULT_TOGGLE_HOTKEY, require_modifier=True)
    assert bad_tog.label == DEFAULT_TOGGLE_HOTKEY
    no_mod = parse_hotkey_spec("Space", default=DEFAULT_TOGGLE_HOTKEY, require_modifier=True)
    assert no_mod.label == DEFAULT_TOGGLE_HOTKEY

    # Single-source deduplication state machine
    clk = _FakeClock()
    coord = GlobalHotkeyCoordinator(clock=clk, toggle_debounce_s=0.2)

    ev1 = coord.on_key_down("global_hook")
    assert ev1 == {"type": "global_hotkey", "action": "ptt_down", "source": "global_hook", "seq": 1}
    # OS key repeats & competing DOM keydown must be ignored
    assert coord.on_key_down("global_hook") is None
    assert coord.on_key_down("dom_keydown") is None
    # Competing DOM keyup cannot release a global_hook hold
    assert coord.on_key_up("dom_keyup") is None
    assert coord.ptt_held is True

    up1 = coord.on_key_up("global_hook")
    assert up1 == {
        "type": "global_hotkey",
        "action": "ptt_up",
        "source": "global_hook",
        "seq": 1,
        "discard": False,
        "reason": "",
    }
    # Duplicate / stray keyups ignored
    assert coord.on_key_up("global_hook") is None
    assert coord.ptt_held is False

    # Esc cancellation resets active hold with discard=True
    ev2 = coord.on_key_down("global_hook")
    assert ev2 and ev2["seq"] == 2
    cancel_ev = coord.force_cancel("Esc cancel")
    assert cancel_ev and cancel_ev["discard"] is True and cancel_ev["seq"] == 2
    assert coord.ptt_held is False
    assert coord.on_key_up("global_hook") is None  # Subsequent physical F8 release ignored

    # Toggle debounce prevents flicker
    t1 = coord.on_toggle_hotkey()
    assert t1 and t1["action"] == "toggle_visibility"
    assert coord.on_toggle_hotkey() is None  # Within 200ms debounce
    clk.advance(0.25)
    t2 = coord.on_toggle_hotkey()
    assert t2 and t2["toggle_count"] == 2

    stats = coord.stats()
    assert stats["deduped_events"] >= 6
    print("Unit test passed: global hotkey env override, single-source dedupe, Esc cancel & toggle debounce.")


def test_tray_lifecycle_and_icon() -> None:
    events: List[str] = []
    tray = TrayLifecycleController(
        add_icon_fn=lambda: (events.append("add"), True)[1],
        delete_icon_fn=lambda: (events.append("delete"), True)[1],
        show_window_fn=lambda: events.append("show"),
        hide_window_fn=lambda: events.append("hide"),
        exit_app_fn=lambda: events.append("exit"),
        initially_visible=True,
    )

    # Install is idempotent
    assert tray.install() is True
    assert tray.install() is True
    assert tray.add_calls == 1
    snap = tray.snapshot(enabled=True)
    assert snap["ready"] is True and snap["icon_added"] is True and snap["window_visible"] is True
    assert tuple(snap["menu_items"]) == TRAY_MENU_LABELS

    # Left click toggles hide -> show
    assert tray.handle_left_click() is False
    assert tray.window_visible is False
    assert tray.handle_left_click() is True
    assert tray.window_visible is True

    # Right-click context menu: toggle & exit
    assert tray.handle_menu_command(IDM_TRAY_TOGGLE) == "toggled"
    assert tray.window_visible is False
    assert tray.handle_menu_command(IDM_TRAY_EXIT) == "exit_requested"

    # TaskbarCreated re-adds tray icon cleanly
    assert tray.on_taskbar_recreated() is True
    assert tray.add_calls == 2

    # Cleanup is strictly idempotent (WM_CLOSE + WM_DESTROY + finally -> single NIM_DELETE)
    tray.cleanup()
    tray.cleanup()
    assert tray.delete_calls == 1
    assert tray.icon_added is False
    assert tray.snapshot(enabled=True)["ready"] is False
    assert events == ["add", "hide", "show", "hide", "exit", "add", "delete"]

    # Programmatic GDI parasite orb icon creates & destroys cleanly
    hicon, owned = _create_parasite_icon(32)
    assert hicon != 0 and owned is True
    assert bool(user32.DestroyIcon(hicon)) is True
    print("Unit test passed: Win32 tray lifecycle (add/toggle/menu/TaskbarCreated/idempotent cleanup) & GDI icon.")


class _FakeProc:
    def __init__(self, pid: int = 42424):
        self.pid = pid
        self.returncode = None
        self.terminated = False
        self.killed = False

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated = True
        self.returncode = 0

    def kill(self):
        self.killed = True
        self.returncode = -9

    def wait(self, timeout=None):
        return self.returncode


def test_breeze_autostart_policies() -> None:
    # 1. Isolated test mode: NEVER calls health check or spawns anything
    calls: List[str] = []
    disabled = BreezeAutoStarter(
        base_url="http://127.0.0.1:8080",
        enabled=False,
        disabled_reason="disabled_test_mode",
        health_checker=lambda *a, **kw: calls.append("health") or {"online": False},
        popen_factory=lambda *a, **kw: calls.append("popen"),
    )
    snap_dis = disabled.ensure_started()
    assert snap_dis["enabled"] is False and snap_dis["mode"] == "disabled_test_mode"
    assert snap_dis["started_by_parasite"] is False and calls == []

    # 2. Already online: reuses existing Breeze and NEVER kills on shutdown
    spawned: List[Any] = []
    reused = BreezeAutoStarter(
        base_url="http://127.0.0.1:8080",
        enabled=True,
        health_checker=lambda url, timeout=0.6: {"online": True, "status": "ok", "sample_rate": 24000},
        popen_factory=lambda *a, **kw: spawned.append((a, kw)),
    )
    snap_reused = reused.ensure_started()
    assert snap_reused["mode"] == "reused_existing"
    assert snap_reused["online"] is True
    assert snap_reused["started_by_parasite"] is False
    assert snap_reused["managed"] is False
    assert spawned == []
    reused.shutdown()  # Must be a safe no-op
    assert reused.snapshot()["mode"] == "reused_existing"

    # 3. Offline + binary & model exist via env override: hidden no-console launch + log files + managed teardown
    with tempfile.TemporaryDirectory() as td:
        workdir = Path(td) / "v0.1.7-q4"
        bin_dir = workdir / "breeze-tts-2-v0.1.7-windows-x64-vulkan"
        bin_dir.mkdir(parents=True)
        fake_exe = bin_dir / "breeze-server.exe"
        fake_exe.write_bytes(b"MZ")
        fake_model = workdir / "breeze-tts-2-q4_k.gguf"
        fake_model.write_bytes(b"GGUF")

        env = {"PARASITE_BREEZE_EXE": str(fake_exe)}
        resolved_exe, resolved_wd, resolved_model = resolve_breeze_paths(env)
        assert resolved_exe == fake_exe and resolved_wd == workdir and resolved_model == fake_model
        cmd = build_breeze_command(resolved_exe, resolved_model, "127.0.0.1", 8080)
        assert cmd == [str(fake_exe), str(fake_model), "--host", "127.0.0.1", "--port", "8080", "--webui"]

        health_calls = {"n": 0}
        online_evt = threading.Event()
        fake_proc = _FakeProc(pid=51515)
        popen_records: List[Dict[str, Any]] = []

        def fake_health(url: str, timeout: float = 0.6) -> Dict[str, Any]:
            health_calls["n"] += 1
            if health_calls["n"] == 1:
                return {"online": False, "status": "connection_failed"}
            return {"online": True, "status": "ok", "sample_rate": 24000}

        def fake_popen(argv, **kwargs):
            popen_records.append({"argv": list(argv), **kwargs})
            return fake_proc

        starter = BreezeAutoStarter(
            base_url="http://127.0.0.1:8080",
            enabled=True,
            env=env,
            health_checker=fake_health,
            popen_factory=fake_popen,
            on_online=lambda _h: online_evt.set(),
            poll_interval_s=0.05,
            startup_timeout_s=3.0,
        )
        snap_start = starter.ensure_started()
        assert snap_start["mode"] in ("starting", "started_online")
        assert snap_start["started_by_parasite"] is True
        assert snap_start["managed"] is True
        assert snap_start["pid"] == 51515
        assert len(popen_records) == 1
        rec = popen_records[0]
        assert rec["argv"] == cmd
        assert Path(rec["cwd"]) == workdir
        if sys.platform == "win32":
            assert rec["creationflags"] == CREATE_NO_WINDOW
            assert rec["startupinfo"].wShowWindow == 0
        assert Path(snap_start["log_path"]).parent == workdir
        assert Path(snap_start["err_log_path"]).parent == workdir

        assert online_evt.wait(2.5), "on_online callback did not fire"
        snap_online = starter.snapshot()
        assert snap_online["mode"] == "started_online" and snap_online["online"] is True

        # Teardown kills parasite-owned process cleanly
        starter.shutdown()
        assert fake_proc.terminated is True
        assert starter.snapshot()["mode"] == "stopped_on_exit"

        # 4. Missing binary returns missing_binary without spawning
        missing = BreezeAutoStarter(
            base_url="http://127.0.0.1:8080",
            enabled=True,
            env={"PARASITE_BREEZE_EXE": str(workdir / "does-not-exist.exe")},
            health_checker=lambda *a, **kw: {"online": False, "status": "connection_failed"},
            popen_factory=lambda *a, **kw: (_ for _ in ()).throw(AssertionError("Should not spawn")),
        )
        assert missing.ensure_started()["mode"] == "missing_binary"

    print("Unit test passed: Breeze autostart policies (test-disabled, reuse-existing, hidden launch, missing binary).")


class _StubASR:
    def transcribe(self, samples):
        assert samples.size == 8000
        return PROMPT


class _StubOrca(CompanionOrca):
    def __init__(self):
        self.worktree_id = proto_relay.WORKTREE
        self.chat_state_path = None
        self.auto_rotate = False
        self.chat_id = proto_relay.CHAT
        self.sent: List[str] = []
        self.entries: List[Dict[str, str]] = []
        self.rid = "d301998e-4412-4412-4412-123456789abc"

    def call(self, args, _spawn, _event, _name, *_opts):
        base = {"kind": "chat", "orcaSessionId": self.chat_id}
        if args[1] == "show":
            return {**base, "places": [{**base, "hostId": "local", "worktreeId": self.worktree_id, "state": "idle"}]}
        if args[1] == "read":
            return {**base, "source": "chat", "state": "done", "limited": False, "entries": list(self.entries)}
        if args[1] == "wait":
            return {**base, "requestId": self.rid, "status": "done", "turn": "own", "outcome": "success"}
        wire = args[4]
        self.sent.append(json.loads(wire.split("对话 JSON：", 1)[1]))
        marker = re.search(r"VOICE-[0-9a-f]{32}", wire)[0]
        self.entries.extend([
            {"kind": "message", "role": "user", "text": wire},
            {"kind": "message", "role": "assistant", "text": marker + "\n收到，全局热键单源去重生效。"},
        ])
        return {"status": "accepted", "receipt": {**base, "requestId": self.rid, "delivery": "admitted_submitted"}}


def test_browser_global_f8_single_source_dedupe() -> None:
    with tempfile.TemporaryDirectory() as td, fixture() as (breeze, modes, hits), sync_playwright() as pw:
        prefs = Path(td) / "mode.json"
        prefs.write_text('{"ordinary_chat":true,"auto_send_on_release":true}', encoding="utf-8")
        presets = Path(td) / "presets.json"
        presets.write_text(
            '{"active_id":"fixed","presets":[{"id":"fixed","name":"Test","voice_id":"f05_taiwan_sweet"}]}',
            encoding="utf-8",
        )
        modes["/v1/voices"] = "missing"  # Prevents any Breeze synthesis POST

        orca = _StubOrca()
        holder: Dict[str, Any] = {}
        ready = threading.Event()
        exit_ = threading.Event()

        async def run():
            srv = CompanionServer(
                ROOT,
                fake_mic=True,
                skip_asr_warm=True,
                enable_test_hooks=True,
                policy_path=prefs,
                presets_path=presets,
                breeze_base_url=breeze,
            )
            srv.bridge.asr = _StubASR()
            srv.bridge.orca = orca
            holder["server"] = srv
            runner = await srv.start()
            ready.set()
            await asyncio.to_thread(exit_.wait)
            srv.bridge.shutdown()
            await runner.cleanup()

        thread = threading.Thread(target=lambda: asyncio.run(run()), daemon=True)
        browser = pw.chromium.launch(channel="msedge", headless=True)
        errors: List[str] = []
        with patch.object(FakeStubMicrophone, "close", return_value=b"\x00\x00" * 8000):
            thread.start()
            assert ready.wait(8)
            url = f"http://127.0.0.1:{holder['server'].actual_port}"
            try:
                status = request(url, "/api/status")
                assert status["backend_version"] >= 9, status
                assert status["breeze_autostart"]["enabled"] is False
                assert status["breeze_autostart"]["mode"] == "disabled_test_mode"
                assert status["global_hotkey"]["enabled"] is False
                assert status["global_hotkey"]["single_source_dedupe"] is True
                assert status["tray"]["enabled"] is False
                assert tuple(status["tray"]["menu_items"]) == TRAY_MENU_LABELS

                page = browser.new_page()
                page.add_init_script(
                    """
                    window.__ORCA_WINDOW_SHELL__ = {
                      frameless: true,
                      globalHotkeyActive: true,
                      trayActive: true,
                      visible: true,
                      post() { return true; },
                      startDrag() { return true; },
                      startResize() { return true; },
                      minimize() { return true; },
                      hideToTray() { return true; },
                      toggleMaximize() { return true; },
                      close() { return true; },
                      setZoom() { return true; },
                    };
                    const NativeWs = window.WebSocket;
                    window.WebSocket = class extends NativeWs {
                      constructor(...args) { super(...args); window.testSocket = this; }
                    };
                    """
                )
                page.on("pageerror", lambda e: errors.append(str(e)))
                page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
                page.goto(url)
                page.wait_for_function("document.querySelector('#chat-mode-badge').textContent === '普通对话 · 松手发送'")

                # Simulate focused window receiving BOTH native global hook AND DOM keydown/keyup + blur during hold!
                page.evaluate(
                    """() => {
                      window.dispatchEvent(new CustomEvent('orca:global-hotkey', {
                        detail: { type: 'global_hotkey', action: 'ptt_down', source: 'global_hook', seq: 1 }
                      }));
                      // Competing DOM F8 keydown + repeat must be deduplicated
                      window.dispatchEvent(new KeyboardEvent('keydown', { key: 'F8' }));
                      window.dispatchEvent(new KeyboardEvent('keydown', { key: 'F8', repeat: true }));
                      // Duplicate native ptt_down with same seq must also be ignored
                      window.dispatchEvent(new CustomEvent('orca:global-hotkey', {
                        detail: { type: 'global_hotkey', action: 'ptt_down', source: 'global_hook', seq: 1 }
                      }));
                    }"""
                )
                page.wait_for_function("document.querySelector('#state-pill').dataset.state === 'recording'")
                # Blur while holding global F8 MUST NOT discard recording (works unfocused!)
                page.evaluate("window.dispatchEvent(new Event('blur'))")
                time.sleep(0.1)
                assert page.evaluate("document.querySelector('#state-pill').dataset.state") == "recording"

                # Release via BOTH DOM keyup AND native ptt_up + duplicate ptt_up + raw duplicate WS mic_up
                page.evaluate(
                    """() => {
                      window.dispatchEvent(new KeyboardEvent('keyup', { key: 'F8' }));
                      window.dispatchEvent(new CustomEvent('orca:global-hotkey', {
                        detail: { type: 'global_hotkey', action: 'ptt_up', source: 'global_hook', seq: 1, discard: false }
                      }));
                      window.dispatchEvent(new CustomEvent('orca:global-hotkey', {
                        detail: { type: 'global_hotkey', action: 'ptt_up', source: 'global_hook', seq: 1, discard: false }
                      }));
                      window.testSocket.send(JSON.stringify({ type: 'mic_up', source: 'global-f8', hotkey_seq: 1 }));
                    }"""
                )
                page.wait_for_function("document.querySelector('#state-pill').dataset.state === 'error'")
                assert orca.sent == [PROMPT], f"Expected strictly 1 send, got {orca.sent}"
                assert page.locator("#turn-result").inner_text() == "收到，全局热键单源去重生效。"

                dbg = page.evaluate("() => window.__ORCA_VOICE_DEBUG__.getSnapshot()")
                assert dbg["globalHotkeyActive"] is True
                assert dbg["dedupedLocalF8Events"] >= 3, dbg

                # Esc during global hold cleanly discards without sending
                page.evaluate(
                    """() => {
                      window.dispatchEvent(new CustomEvent('orca:global-hotkey', {
                        detail: { type: 'global_hotkey', action: 'ptt_down', source: 'global_hook', seq: 2 }
                      }));
                    }"""
                )
                page.wait_for_function("document.querySelector('#state-pill').dataset.state === 'recording'")
                page.evaluate(
                    """() => {
                      window.dispatchEvent(new CustomEvent('orca:global-hotkey', {
                        detail: { type: 'global_hotkey', action: 'ptt_up', source: 'global_hook', seq: 2, discard: true, reason: 'Esc 取消' }
                      }));
                    }"""
                )
                page.wait_for_function("document.querySelector('#state-pill').dataset.state === 'stopped'")
                assert orca.sent == [PROMPT], f"Canceled turn must not send: {orca.sent}"

                t = request(url, "/api/test/telemetry")
                assert not t["tts_requests"]
                assert t["winmm_open_calls"] == 0 and t["winmm_enumerate_calls"] == 0 and t["real_mic_opens"] == 0
            finally:
                browser.close()
                exit_.set()
                thread.join(8)

        assert not thread.is_alive() and not errors, errors
        assert all(method == "GET" for method, *_ in hits), hits
    print("Browser test passed: global F8 + focused DOM keydown/keyup single-source dedupe -> strictly 1 send; 0 WinMM, 0 console errors.")


def main() -> None:
    test_global_hotkey_parsing_and_dedupe()
    test_tray_lifecycle_and_icon()
    test_breeze_autostart_policies()
    test_browser_global_f8_single_source_dedupe()
    print("ALL Step 1 isolated tests PASSED.")


if __name__ == "__main__":
    main()
