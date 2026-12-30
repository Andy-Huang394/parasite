"""Local aiohttp HTTP + WebSocket server for Orca Voice Companion UI.

Strictly binds to 127.0.0.1 only. No external exposure, no background persistence
after window close.
"""

from __future__ import annotations

import asyncio
import base64
import json
import math
from pathlib import Path
import struct
import sys
import threading
from typing import Any, Callable, Dict, Optional, Set

sys.dont_write_bytecode = True

from aiohttp import WSMsgType, web  # noqa: E402
import numpy as np  # noqa: E402

from breeze_client import BREEZE_BASE_URL, VoiceSelectionError, check_health, list_voices  # noqa: E402
from relay_bridge import VoiceCompanionBridge  # noqa: E402


def _make_sine_pcm(freq_hz: float, duration_ms: int, rate: int, amp: float = 0.35) -> bytes:
    n = max(1, int(rate * duration_ms / 1000.0))
    t = np.arange(n, dtype=np.float32) / float(rate)
    # Add mild 2nd harmonic so F0 autocorrelation & multi-band FFT behave like voice
    wave = amp * (0.78 * np.sin(2.0 * math.pi * freq_hz * t) + 0.22 * np.sin(2.0 * math.pi * (freq_hz * 2.0) * t))
    # Gentle 8ms fade in/out to avoid click artifacts
    fade = min(int(rate * 0.008), n // 4)
    if fade > 0:
        ramp = np.linspace(0.0, 1.0, fade, dtype=np.float32)
        wave[:fade] *= ramp
        wave[-fade:] *= ramp[::-1]
    pcm = np.clip(wave * 32767.0, -32768, 32767).astype("<i2")
    return pcm.tobytes()


class CompanionServer:
    def __init__(
        self,
        project_dir: Path,
        host: str = "127.0.0.1",
        port: int = 0,
        enable_test_hooks: bool = False,
        skip_asr_warm: bool = False,
        fake_mic: bool = False,
        breeze_base_url: str = BREEZE_BASE_URL,
        presets_path: Optional[Path] = None,
        policy_path: Optional[Path] = None,
        chat_config_path: Optional[Path] = None,
        orca_target_config_path: Optional[Path] = None,
        orca_target_cli_runner: Optional[Callable[..., Any]] = None,
        auto_discover_orca_targets: Optional[bool] = None,
        async_prefetch_orca_targets: Optional[bool] = None,
        allow_filler_warm: Optional[bool] = None,
        filler_cache_dir: Optional[Path] = None,
        filler_config_path: Optional[Path] = None,
        vad_config_path: Optional[Path] = None,
        hotwords_config_path: Optional[Path] = None,
        dual_brain_config_path: Optional[Path] = None,
        voice_engine_config_path: Optional[Path] = None,
        desktop_control_config_path: Optional[Path] = None,
        desktop_executor: Optional[Any] = None,
        screen_vision_config_path: Optional[Path] = None,
        screen_grabber: Optional[Any] = None,
        screen_window_provider: Optional[Any] = None,
        screen_overlay_backend: Optional[Any] = None,
        gui_vision_caller: Optional[Callable[..., Any]] = None,
        gui_agent_enable_fast_path: bool = True,
        speculative_early_act_config_path: Optional[Path] = None,
        speculative_debounce_ms: int = 220,
        user_habits_config_path: Optional[Path] = None,
        skill_teaching_config_path: Optional[Path] = None,
        focus_prefs_path: Optional[Path] = None,
        smart_turn_model_path: Optional[Path] = None,
        skip_smart_turn_warm: bool = False,
        audio_purifier_config_path: Optional[Path] = None,
        owner_voiceprint_path: Optional[Path] = None,
        speaker_model_path: Optional[Path] = None,
        loopback_capture: Optional[Any] = None,
        speaker_extractor: Optional[Any] = None,
        on_switch_to_orca: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
        on_restore_parasite: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
        on_shutdown_requested: Optional[Callable[[], None]] = None,
        get_breeze_autostart_status: Optional[Callable[[], Dict[str, Any]]] = None,
        get_host_runtime_status: Optional[Callable[[], Dict[str, Any]]] = None,
    ):
        self.project_dir = Path(project_dir)
        self.web_dir = self.project_dir / "web"
        self.host = host
        self.port = port
        self.breeze_base_url = breeze_base_url
        self.enable_test_hooks = enable_test_hooks
        self.on_shutdown_requested = on_shutdown_requested
        self._get_breeze_autostart_status = get_breeze_autostart_status
        self._get_host_runtime_status = get_host_runtime_status
        self._fake_mic = bool(fake_mic)
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._clients: Set[web.WebSocketResponse] = set()
        self._clients_lock = threading.Lock()
        self._capture_ws: Optional[web.WebSocketResponse] = None
        self.actual_port: int = port

        effective_allow_filler_warm = (
            not (fake_mic or enable_test_hooks)
            if allow_filler_warm is None
            else bool(allow_filler_warm)
        )
        self.bridge = VoiceCompanionBridge(
            project_dir=self.project_dir,
            broadcast_json=self._broadcast_json_threadsafe,
            broadcast_bytes=self._broadcast_bytes_threadsafe,
            skip_asr_warm=skip_asr_warm,
            fake_mic=fake_mic,
            breeze_base_url=breeze_base_url,
            presets_path=presets_path,
            policy_path=policy_path,
            chat_config_path=chat_config_path,
            orca_target_config_path=orca_target_config_path,
            orca_target_cli_runner=orca_target_cli_runner,
            auto_discover_orca_targets=auto_discover_orca_targets,
            async_prefetch_orca_targets=async_prefetch_orca_targets,
            allow_filler_warm=effective_allow_filler_warm,
            filler_cache_dir=filler_cache_dir,
            filler_config_path=filler_config_path,
            vad_config_path=vad_config_path,
            hotwords_config_path=hotwords_config_path,
            dual_brain_config_path=dual_brain_config_path,
            voice_engine_config_path=voice_engine_config_path,
            desktop_control_config_path=desktop_control_config_path,
            desktop_executor=desktop_executor,
            screen_vision_config_path=screen_vision_config_path,
            screen_grabber=screen_grabber,
            screen_window_provider=screen_window_provider,
            screen_overlay_backend=screen_overlay_backend,
            gui_vision_caller=gui_vision_caller,
            gui_agent_enable_fast_path=gui_agent_enable_fast_path,
            speculative_early_act_config_path=speculative_early_act_config_path,
            speculative_debounce_ms=speculative_debounce_ms,
            user_habits_config_path=user_habits_config_path,
            skill_teaching_config_path=skill_teaching_config_path,
            focus_prefs_path=focus_prefs_path,
            smart_turn_model_path=smart_turn_model_path,
            skip_smart_turn_warm=skip_smart_turn_warm,
            audio_purifier_config_path=audio_purifier_config_path,
            owner_voiceprint_path=owner_voiceprint_path,
            speaker_model_path=speaker_model_path,
            loopback_capture=loopback_capture,
            speaker_extractor=speaker_extractor,
            on_switch_to_orca=on_switch_to_orca,
            on_restore_parasite=on_restore_parasite,
        )

    def _broadcast_json_threadsafe(self, payload: Dict[str, Any]) -> None:
        loop = self._loop
        if not loop or loop.is_closed():
            return
        text = json.dumps(payload, ensure_ascii=False)
        asyncio.run_coroutine_threadsafe(self._broadcast_text(text), loop)

    def _broadcast_bytes_threadsafe(self, data: bytes) -> None:
        loop = self._loop
        if not loop or loop.is_closed():
            return
        asyncio.run_coroutine_threadsafe(self._broadcast_binary(data), loop)

    async def _broadcast_text(self, text: str) -> None:
        with self._clients_lock:
            targets = list(self._clients)
        dead = []
        for ws in targets:
            try:
                if not ws.closed:
                    await ws.send_str(text)
            except Exception:
                dead.append(ws)
        if dead:
            with self._clients_lock:
                for ws in dead:
                    self._clients.discard(ws)

    async def _broadcast_binary(self, data: bytes) -> None:
        with self._clients_lock:
            targets = list(self._clients)
        dead = []
        for ws in targets:
            try:
                if not ws.closed:
                    await ws.send_bytes(data)
            except Exception:
                dead.append(ws)
        if dead:
            with self._clients_lock:
                for ws in dead:
                    self._clients.discard(ws)

    async def _handle_index(self, request: web.Request) -> web.StreamResponse:
        return web.FileResponse(self.web_dir / "index.html")

    async def _handle_favicon(self, request: web.Request) -> web.StreamResponse:
        ico = self.web_dir / "assets" / "parasite.ico"
        if ico.is_file():
            return web.FileResponse(ico)
        return web.Response(status=204)

    async def _breeze_status(self):
        return await asyncio.gather(
            asyncio.to_thread(check_health, self.breeze_base_url),
            asyncio.to_thread(list_voices, self.breeze_base_url),
        )

    def _default_breeze_autostart_status(self) -> Dict[str, Any]:
        return {
            "enabled": False,
            "mode": "disabled_test_mode" if (self._fake_mic or self.enable_test_hooks) else "not_configured",
            "started_by_parasite": False,
            "managed": False,
            "online": False,
            "url": self.breeze_base_url,
            "pid": None,
            "detail": "未启用 Breeze 自动拉起",
            "error": None,
        }

    def _default_host_runtime_status(self) -> Dict[str, Any]:
        return {
            "global_hotkey": {
                "enabled": False,
                "ready": False,
                "hook_installed": False,
                "ptt_key": "F8",
                "toggle_hotkey": "Ctrl+Alt+Space",
                "toggle_registered": False,
                "toggle_backend": "disabled",
                "single_source_dedupe": True,
                "ptt_held": False,
                "deduped_events": 0,
                "error": None,
            },
            "tray": {
                "enabled": False,
                "ready": False,
                "icon_added": False,
                "visible": False,
                "window_visible": False,
                "icon_loaded": False,
                "icon_source": "disabled",
                "icon_path": str(self.web_dir / "assets" / "parasite.ico"),
                "menu_items": ["显示/隐藏 parasite", "退出 parasite"],
                "error": None,
            },
            "window_icon": {
                "loaded": False,
                "source": "disabled",
                "path": str(self.web_dir / "assets" / "parasite.ico"),
                "small_handle": False,
                "big_handle": False,
            },
        }

    def notify_breeze_autostart_online(self, health: Dict[str, Any]) -> None:
        """Broadcast to connected UIs when an auto-started Breeze server becomes online."""
        self.bridge.on_presets_changed()
        autostart = (
            self._get_breeze_autostart_status()
            if self._get_breeze_autostart_status is not None
            else self._default_breeze_autostart_status()
        )
        self._broadcast_json_threadsafe(
            {
                "type": "breeze_autostart",
                "breeze": health,
                "breeze_autostart": autostart,
            }
        )

    async def _snapshot(self) -> Dict[str, Any]:
        health, voices = await self._breeze_status()
        snap = await asyncio.to_thread(self.bridge.get_snapshot, health, voices)
        autostart = (
            self._get_breeze_autostart_status()
            if self._get_breeze_autostart_status is not None
            else self._default_breeze_autostart_status()
        )
        host_status = (
            self._get_host_runtime_status()
            if self._get_host_runtime_status is not None
            else self._default_host_runtime_status()
        )
        snap["breeze_autostart"] = autostart
        snap["global_hotkey"] = host_status.get("global_hotkey", self._default_host_runtime_status()["global_hotkey"])
        snap["tray"] = host_status.get("tray", self._default_host_runtime_status()["tray"])
        snap["window_icon"] = host_status.get("window_icon", self._default_host_runtime_status()["window_icon"])
        return snap

    async def _handle_status(self, request: web.Request) -> web.Response:
        self._require_local_origin(request)  # The init snapshot also includes user_habits.
        return web.json_response(await self._snapshot())

    async def _handle_breeze_voices(self, request: web.Request) -> web.Response:
        observation = self.bridge.voice_failure_observation()
        health, res = await self._breeze_status()
        active_voice_check = await asyncio.to_thread(self.bridge.get_active_voice_check, res)
        self.bridge.clear_resolved_voice_error(observation, active_voice_check)
        return web.json_response({**res, "health": health, "active_voice_check": active_voice_check})

    async def _broadcast_presets_updated(self) -> None:
        vcheck = await asyncio.to_thread(self.bridge.get_active_voice_check)
        self.bridge.on_presets_changed()
        self._broadcast_json_threadsafe(
            {
                "type": "presets_updated",
                "presets": self.bridge.presets.snapshot(),
                "tts_generation_mode": self.bridge.get_tts_generation_mode(),
                "active_voice_check": vcheck,
                "thinking_filler": self.bridge.thinking_filler.snapshot(),
                "gemini_live": self.bridge.get_gemini_live_snapshot(),
            }
        )

    async def _handle_get_tts_mode(self, request: web.Request) -> web.Response:
        return web.json_response({"ok": True, **self.bridge.get_tts_generation_mode()})

    async def _handle_set_tts_mode(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "invalid json"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"ok": False, "error": "json object required"}, status=400)
        try:
            res = await asyncio.to_thread(
                self.bridge.set_tts_generation_mode,
                mode=body.get("mode"),
                cfg_scale=body.get("cfg_scale"),
            )
            await self._broadcast_presets_updated()
            return web.json_response({"ok": True, **res})
        except (ValueError, KeyError) as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def _handle_get_presets(self, request: web.Request) -> web.Response:
        return web.json_response(self.bridge.presets.snapshot())

    async def _handle_create_preset(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
            res = self.bridge.presets.create(body)
            await self._broadcast_presets_updated()
            return web.json_response(res, status=201)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)

    async def _handle_update_preset(self, request: web.Request) -> web.Response:
        preset_id = request.match_info["id"]
        try:
            body = await request.json()
            res = self.bridge.presets.update(preset_id, body)
            await self._broadcast_presets_updated()
            return web.json_response(res)
        except KeyError as exc:
            return web.json_response({"error": str(exc)}, status=404)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)

    async def _handle_delete_preset(self, request: web.Request) -> web.Response:
        preset_id = request.match_info["id"]
        try:
            res = self.bridge.presets.delete(preset_id)
            await self._broadcast_presets_updated()
            return web.json_response(res)
        except KeyError as exc:
            return web.json_response({"error": str(exc)}, status=404)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)

    async def _handle_activate_preset(self, request: web.Request) -> web.Response:
        preset_id = request.match_info["id"]
        try:
            res = self.bridge.presets.set_active(preset_id)
            await self._broadcast_presets_updated()
            return web.json_response(res)
        except KeyError as exc:
            return web.json_response({"error": str(exc)}, status=404)

    async def _handle_audition(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            body = {}
        try:
            gen = await asyncio.to_thread(
                self.bridge.audition_preset,
                body.get("preset"),
                body.get("text"),
            )
            return web.json_response({"ok": True, "generation": gen})
        except VoiceSelectionError as exc:
            status = 503 if getattr(exc, "code", "") == "breeze_offline" else 400
            return web.json_response(
                {"error": str(exc), "code": getattr(exc, "code", "voice_invalid")},
                status=status,
            )
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)

    async def _handle_continuous_mode(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "invalid json"}, status=400)
        if not isinstance(body, dict) or type(body.get("enabled")) is not bool:
            return web.json_response({"error": "enabled (bool) is required"}, status=400)
        res = await asyncio.to_thread(
            self.bridge.set_continuous_mode,
            body["enabled"],
            silence_ms=body.get("silence_ms"),
            pause_tolerance_s=body.get("pause_tolerance_s"),
            continuation_grace_ms=body.get("continuation_grace_ms"),
            continuation_protection=body.get("continuation_protection"),
            smart_turn_enabled=body.get("smart_turn_enabled"),
            smart_turn_silence_ms=body.get("smart_turn_silence_ms"),
            smart_turn_threshold=body.get("smart_turn_threshold"),
            barge_in_rms=body.get("barge_in_rms"),
            barge_in_frames=body.get("barge_in_frames"),
            barge_in_grace_ms=body.get("barge_in_grace_ms"),
            thinking_barge_in_rms=body.get("thinking_barge_in_rms"),
            thinking_barge_in_frames=body.get("thinking_barge_in_frames"),
            thinking_barge_in_grace_ms=body.get("thinking_barge_in_grace_ms"),
        )
        return web.json_response({"ok": "error" not in res, **res})

    async def _handle_get_continuous_config(self, request: web.Request) -> web.Response:
        return web.json_response(
            {
                "ok": True,
                "continuous_mode": self.bridge.continuous_mode,
                "continuous_state": self.bridge.continuous_state,
                "continuous_config": {
                    **self.bridge._cont_config.to_dict(),
                    "vad_model_ready": self.bridge._cont_vad.ready,
                    "vad_model_path": str(self.bridge._cont_vad.model_path),
                    "smart_turn_ready": self.bridge._smart_turn.ready,
                    "smart_turn_model_path": str(self.bridge._smart_turn.model_path),
                },
                "smart_turn": self.bridge._smart_turn_snapshot(),
            }
        )

    async def _handle_set_continuous_config(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "invalid json"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"ok": False, "error": "json object required"}, status=400)
        try:
            res = await asyncio.to_thread(
                self.bridge.update_continuous_config,
                silence_ms=body.get("silence_ms"),
                pause_tolerance_s=body.get("pause_tolerance_s"),
                continuation_grace_ms=body.get("continuation_grace_ms"),
                continuation_protection=body.get("continuation_protection"),
                smart_turn_enabled=body.get("smart_turn_enabled"),
                smart_turn_silence_ms=body.get("smart_turn_silence_ms"),
                smart_turn_threshold=body.get("smart_turn_threshold"),
            )
            return web.json_response({"ok": True, **res})
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def _handle_get_hotwords(self, request: web.Request) -> web.Response:
        return web.json_response({"ok": True, **self.bridge.hotwords.snapshot()})

    async def _handle_set_hotwords(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "invalid json"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"ok": False, "error": "json object required"}, status=400)
        try:
            snap = await asyncio.to_thread(
                self.bridge.update_hotwords,
                enabled=body.get("enabled"),
                custom_terms=body.get("custom_terms"),
                custom_replacements=body.get("custom_replacements"),
                custom_rules_text=body.get("custom_rules_text"),
            )
            return web.json_response({"ok": True, **snap})
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def _handle_get_latency(self, request: web.Request) -> web.Response:
        snap = self.bridge.latency_profiler.snapshot()
        return web.json_response({"ok": True, **snap})

    async def _handle_get_dual_brain(self, request: web.Request) -> web.Response:
        return web.json_response({"ok": True, **self.bridge.get_dual_brain_snapshot()})

    async def _handle_set_dual_brain(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "invalid json"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"ok": False, "error": "json object required"}, status=400)
        try:
            snap = await asyncio.to_thread(
                self.bridge.set_dual_brain,
                enabled=body.get("enabled"),
                fast_backend=body.get("fast_backend"),
                base_url=body.get("base_url"),
                model=body.get("model"),
                api_key_env=body.get("api_key_env"),
                api_key=body.get("api_key"),
                clear_api_key=bool(body.get("clear_api_key", False)),
                thinking_level=body.get("thinking_level"),
                thinking_budget=body.get("thinking_budget"),
                clear_thinking_budget=bool(body.get("clear_thinking_budget", False)),
                reasoning_effort=body.get("reasoning_effort"),
                enable_thinking=body.get("enable_thinking"),
                ack_timeout_s=body.get("ack_timeout_s"),
                timeout_s=body.get("timeout_s"),
                fallback=body.get("fallback"),
                fallback_enabled=body.get("fallback_enabled"),
                fallback_backend=body.get("fallback_backend"),
                fallback_base_url=body.get("fallback_base_url"),
                fallback_model=body.get("fallback_model"),
                fallback_api_key_env=body.get("fallback_api_key_env"),
                fallback_api_key=body.get("fallback_api_key"),
                clear_fallback_api_key=bool(body.get("clear_fallback_api_key", False)),
                fallback_thinking_level=body.get("fallback_thinking_level"),
                fallback_thinking_budget=body.get("fallback_thinking_budget"),
                fallback_reasoning_effort=body.get("fallback_reasoning_effort"),
                fallback_enable_thinking=body.get("fallback_enable_thinking"),
                decision_router=body.get("decision_router"),
                decision_router_backend=body.get("decision_router_backend"),
                decision_ollama_base_url=body.get("decision_ollama_base_url"),
                decision_ollama_model=body.get("decision_ollama_model"),
                decision_timeout_ms=body.get("decision_timeout_ms"),
                decision_jev_base_url=body.get("decision_jev_base_url"),
                decision_jev_model=body.get("decision_jev_model"),
                decision_jev_api_key_env=body.get("decision_jev_api_key_env"),
                decision_jev_api_key=body.get("decision_jev_api_key"),
                clear_decision_jev_api_key=bool(body.get("clear_decision_jev_api_key", False)),
            )
            return web.json_response({"ok": True, **snap})
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def _handle_get_decision_router(self, request: web.Request) -> web.Response:
        return web.json_response({"ok": True, **self.bridge.dual_brain.decision_router.snapshot()})

    async def _handle_set_decision_router(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "invalid json"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"ok": False, "error": "json object required"}, status=400)
        try:
            snap = await asyncio.to_thread(
                self.bridge.set_decision_router,
                backend=body.get("backend"),
                ollama_base_url=body.get("ollama_base_url"),
                ollama_model=body.get("ollama_model"),
                timeout_ms=body.get("timeout_ms"),
                jev_base_url=body.get("jev_base_url"),
                jev_model=body.get("jev_model"),
                jev_api_key_env=body.get("jev_api_key_env"),
                jev_api_key=body.get("jev_api_key"),
                clear_jev_api_key=bool(body.get("clear_jev_api_key", False)),
            )
            return web.json_response({"ok": True, **snap})
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def _handle_dual_brain_warmup(self, request: web.Request) -> web.Response:
        snap = await asyncio.to_thread(
            self.bridge.dual_brain.warmup_primary,
            allow_external=not self._fake_mic,
        )
        return web.json_response({"ok": True, "primary_warmup": snap})

    async def _handle_get_voice_engine(self, request: web.Request) -> web.Response:
        return web.json_response(
            {
                "ok": True,
                "voice_engine_mode": self.bridge.voice_engine.voice_engine_mode,
                "gemini_live": self.bridge.get_gemini_live_snapshot(),
            }
        )

    async def _handle_set_voice_engine(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "invalid json"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"ok": False, "error": "json object required"}, status=400)
        try:
            res = await asyncio.to_thread(
                self.bridge.set_voice_engine,
                voice_engine_mode=body.get("voice_engine_mode") if "voice_engine_mode" in body else body.get("mode"),
                ws_url=body.get("ws_url"),
                model=body.get("model"),
                voice_name=body.get("voice_name"),
                live_voice_output=body.get("live_voice_output"),
                thinking_level=body.get("thinking_level"),
                api_key_env=body.get("api_key_env"),
                api_key=body.get("api_key"),
                clear_api_key=bool(body.get("clear_api_key", False)),
                system_prompt=body.get("system_prompt"),
                auto_connect=bool(body.get("auto_connect", False)),
            )
            return web.json_response({"ok": True, **res})
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def _handle_connect_gemini_live(self, request: web.Request) -> web.Response:
        res = await asyncio.to_thread(self.bridge.connect_gemini_live)
        return web.json_response(res, status=200 if res.get("ok") else 400)

    async def _handle_disconnect_gemini_live(self, request: web.Request) -> web.Response:
        res = await asyncio.to_thread(self.bridge.disconnect_gemini_live)
        return web.json_response(res)

    async def _handle_discover_gemini_live_models(self, request: web.Request) -> web.Response:
        res = await asyncio.to_thread(self.bridge.discover_gemini_live_models)
        return web.json_response(res)

    def _require_local_origin(self, request: web.Request) -> None:
        # Browsers must connect from this app, never from a remote origin or DNS alias.
        if request.host not in {f"127.0.0.1:{self.actual_port}", f"localhost:{self.actual_port}"} or (
            request.headers.get("Origin") not in (None, f"http://{request.host}")
            or request.headers.get("Sec-Fetch-Site") == "cross-site"
        ):
            raise web.HTTPForbidden()

    async def _handle_get_user_habits(self, request: web.Request) -> web.Response:
        self._require_local_origin(request)
        return web.json_response({"ok": True, **self.bridge.get_user_habits_snapshot()})

    async def _handle_set_user_habits(self, request: web.Request) -> web.Response:
        self._require_local_origin(request)
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType()
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "invalid json"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"ok": False, "error": "json object required"}, status=400)
        try:
            if "source" in body:
                raise ValueError("经验笔记不接受外部来源。")
            res = await asyncio.to_thread(
                self.bridge.update_user_habits,
                confirmed=body.get("confirmed"),
                enabled=body.get("enabled"),
                action=str(body.get("action") or ""),
                intent=body.get("intent"),
                app_name=body.get("app_name"),
                locked=body.get("locked"),
                note=body.get("note"),
                text=body.get("text"),
                intent_defaults=body.get("intent_defaults") if isinstance(body.get("intent_defaults"), dict) else None,
                app_notes=body.get("app_notes") if isinstance(body.get("app_notes"), dict) else None,
            )
            return web.json_response({"ok": True, **res})
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def _handle_get_skill_teaching(self, request: web.Request) -> web.Response:
        self._require_local_origin(request)
        return web.json_response({"ok": True, **self.bridge.get_skill_teaching_snapshot()})

    async def _handle_skill_teaching(self, request: web.Request) -> web.Response:
        self._require_local_origin(request)
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType()
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "invalid json"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"ok": False, "error": "json object required"}, status=400)
        if any(str(k).strip().lower() == "source" for k in body.keys()):
            return web.json_response({"ok": False, "error": "技能学习接口不接受外部来源。"}, status=400)
        try:
            res = await asyncio.to_thread(self.bridge.handle_skill_teaching_action, body)
            return web.json_response(res)
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def _handle_get_skill_library(self, request: web.Request) -> web.Response:
        self._require_local_origin(request)
        return web.json_response({"ok": True, **self.bridge.get_skill_library_snapshot()})

    async def _handle_skill_library(self, request: web.Request) -> web.Response:
        self._require_local_origin(request)
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType()
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "invalid json"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"ok": False, "error": "json object required"}, status=400)
        if any(str(k).strip().lower() == "source" for k in body.keys()):
            return web.json_response({"ok": False, "error": "个人技能库接口不接受外部来源。"}, status=400)
        try:
            res = await asyncio.to_thread(self.bridge.handle_skill_library_action, body)
            return web.json_response(res)
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def _handle_get_audio_purifier(self, request: web.Request) -> web.Response:
        return web.json_response({"ok": True, **self.bridge.get_audio_purifier_snapshot()})

    async def _handle_set_audio_purifier(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "invalid json"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"ok": False, "error": "json object required"}, status=400)
        try:
            snap = await asyncio.to_thread(
                self.bridge.set_audio_purifier,
                aec_enabled=body.get("aec_enabled"),
                ns_enabled=body.get("ns_enabled"),
                voiceprint_enabled=body.get("voiceprint_enabled"),
                voiceprint_threshold_level=(
                    body.get("voiceprint_threshold_level")
                    if "voiceprint_threshold_level" in body
                    else body.get("threshold_level")
                ),
            )
            return web.json_response({"ok": True, **snap})
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def _handle_enroll_audio_purifier(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            return web.json_response({"ok": False, "error": "json object required"}, status=400)
        action = str(body.get("action") or "start").strip().lower()
        if action == "clear" or body.get("clear") is True:
            res = await asyncio.to_thread(self.bridge.clear_owner_voiceprint)
            return web.json_response(res)
        if action == "cancel" or body.get("cancel") is True:
            res = await asyncio.to_thread(self.bridge.cancel_voiceprint_enrollment)
            return web.json_response(res)
        res = await asyncio.to_thread(
            self.bridge.start_voiceprint_enrollment,
            duration_s=float(body.get("duration_s", 8.0) or 8.0),
            pcm_b64=body.get("pcm_b64") or body.get("audio_b64"),
        )
        return web.json_response(res, status=200 if res.get("ok") else 400)

    async def _handle_delete_audio_purifier_enroll(self, request: web.Request) -> web.Response:
        res = await asyncio.to_thread(self.bridge.clear_owner_voiceprint)
        return web.json_response(res)

    async def _handle_get_desktop_control(self, request: web.Request) -> web.Response:
        return web.json_response({"ok": True, **self.bridge.get_desktop_control_snapshot()})

    async def _handle_get_screen_vision(self, request: web.Request) -> web.Response:
        return web.json_response({"ok": True, **self.bridge.get_screen_vision_snapshot()})

    async def _handle_get_screen_overlay(self, request: web.Request) -> web.Response:
        return web.json_response({"ok": True, **self.bridge.get_screen_overlay_snapshot()})

    async def _handle_set_screen_overlay(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "invalid json"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"ok": False, "error": "json object required"}, status=400)
        action = str(body.get("action") or "").strip().lower()
        if action == "clear":
            res = await asyncio.to_thread(self.bridge.clear_screen_overlay, str(body.get("reason") or "api_clear"))
            return web.json_response({**res, "screen_overlay": self.bridge.get_screen_overlay_snapshot()})
        res = await asyncio.to_thread(self.bridge.screen_overlay.handle_tool_call, "desktop_annotate", body)
        return web.json_response(
            {**res, "screen_overlay": self.bridge.get_screen_overlay_snapshot()},
            status=200 if res.get("ok") else 400,
        )

    async def _handle_set_screen_vision(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "invalid json"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"ok": False, "error": "json object required"}, status=400)
        try:
            action = str(body.get("action") or "").strip().lower()
            if action == "capture_once" or body.get("capture_once") is True:
                res = await asyncio.to_thread(
                    self.bridge.capture_screen_once,
                    scope=body.get("scope"),
                    focus=str(body.get("focus") or ""),
                    trigger="manual_api",
                )
                return web.json_response(res, status=200 if res.get("ok") else 400)
            if action == "stop_watch":
                snap = await asyncio.to_thread(
                    self.bridge.set_screen_vision,
                    continuous_watch_enabled=False,
                )
                return web.json_response({"ok": True, **snap})
            snap = await asyncio.to_thread(
                self.bridge.set_screen_vision,
                screen_vision_enabled=body.get("screen_vision_enabled"),
                continuous_watch_enabled=body.get("continuous_watch_enabled"),
                default_scope=body.get("default_scope") if "default_scope" in body else body.get("scope"),
                max_width=body.get("max_width"),
                jpeg_quality=body.get("jpeg_quality"),
                watch_interval_s=body.get("watch_interval_s"),
                sensitive_keywords=body.get("sensitive_keywords"),
            )
            return web.json_response({"ok": True, **snap})
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def _handle_set_desktop_control(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "invalid json"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"ok": False, "error": "json object required"}, status=400)
        try:
            action = str(body.get("action") or "").strip().lower()
            if action == "emergency_stop" or body.get("emergency_stop") is True:
                reason = str(body.get("reason") or "manual_emergency_stop")
                res = await asyncio.to_thread(self.bridge.emergency_stop_desktop, reason)
                return web.json_response({"ok": True, **res})
            if action == "clear_emergency_stop" or body.get("clear_emergency_stop") is True:
                await asyncio.to_thread(self.bridge.clear_desktop_emergency_stop)
                snap = self.bridge.get_desktop_control_snapshot()
                return web.json_response({"ok": True, **snap})
            if action == "reset_click_budget":
                prev = await asyncio.to_thread(self.bridge.desktop_actions.reset_turn_click_budget, "manual_api")
                snap = self.bridge.get_desktop_control_snapshot()
                return web.json_response({"ok": True, "previous_click_count": prev, **snap})
            if action == "reset_gui_token_usage" or body.get("reset_gui_token_usage") is True:
                res = await asyncio.to_thread(
                    self.bridge.reset_gui_token_usage,
                    str(body.get("reason") or "manual_api"),
                )
                return web.json_response({"ok": True, **res["desktop_control"], **res})
            spec_dict = body.get("speculative_early_act") if isinstance(body.get("speculative_early_act"), dict) else {}
            spec_enabled = (
                body.get("speculative_early_act_enabled")
                if "speculative_early_act_enabled" in body
                else (
                    spec_dict.get("speculative_early_act_enabled")
                    if "speculative_early_act_enabled" in spec_dict
                    else spec_dict.get("enabled")
                )
            )
            snap = await asyncio.to_thread(
                self.bridge.set_desktop_control,
                desktop_control_enabled=body.get("desktop_control_enabled"),
                confirm_high_risk=body.get("confirm_high_risk"),
                speculative_early_act_enabled=spec_enabled,
                gui_agent=body.get("gui_agent") if isinstance(body.get("gui_agent"), dict) else None,
                gui_provider=(
                    body.get("gui_provider")
                    if "gui_provider" in body
                    else body.get("provider")
                ),
                gui_primary_model=(
                    body.get("gui_primary_model")
                    if "gui_primary_model" in body
                    else body.get("primary_model")
                ),
                gui_fallback_model=(
                    body.get("gui_fallback_model")
                    if "gui_fallback_model" in body
                    else body.get("fallback_model")
                ),
                gui_max_rounds=(
                    body.get("gui_max_rounds")
                    if "gui_max_rounds" in body
                    else body.get("max_rounds")
                ),
                gui_timeout_s=(
                    body.get("gui_timeout_s")
                    if "gui_timeout_s" in body
                    else body.get("timeout_s")
                ),
                gui_thinking_level=(
                    body.get("gui_thinking_level")
                    if "gui_thinking_level" in body
                    else body.get("thinking_level")
                ),
                gui_openai_base_url=(
                    body.get("gui_openai_base_url")
                    if "gui_openai_base_url" in body
                    else body.get("openai_base_url")
                ),
                gui_openai_model=(
                    body.get("gui_openai_model")
                    if "gui_openai_model" in body
                    else body.get("openai_model")
                ),
                gui_openai_api_format=(
                    body.get("gui_openai_api_format")
                    if "gui_openai_api_format" in body
                    else body.get("openai_api_format")
                ),
                gui_reasoning_effort=(
                    body.get("gui_reasoning_effort")
                    if "gui_reasoning_effort" in body
                    else body.get("reasoning_effort")
                ),
                gui_service_tier=(
                    body.get("gui_service_tier")
                    if "gui_service_tier" in body
                    else body.get("service_tier")
                ),
                gui_openai_api_key_env=(
                    body.get("gui_openai_api_key_env")
                    if "gui_openai_api_key_env" in body
                    else body.get("openai_api_key_env")
                ),
                gui_openai_api_key=(
                    body.get("gui_openai_api_key")
                    if "gui_openai_api_key" in body
                    else body.get("openai_api_key")
                ),
                clear_gui_openai_api_key=bool(
                    body.get("clear_gui_openai_api_key") or body.get("clear_openai_api_key")
                ),
                gui_capture_max_width=body.get("gui_capture_max_width"),
                gui_capture_quality=body.get("gui_capture_quality"),
            )
            return web.json_response({"ok": True, **snap})
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def _handle_test_gui_model(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            return web.json_response({"ok": False, "error": "json object required"}, status=400)
        try:
            res = await asyncio.to_thread(
                self.bridge.test_gui_model,
                provider=body.get("provider"),
                base_url=body.get("base_url") if "base_url" in body else body.get("openai_base_url"),
                model=body.get("model") if "model" in body else body.get("openai_model"),
                api_format=body.get("api_format") if "api_format" in body else body.get("openai_api_format"),
                reasoning_effort=body.get("reasoning_effort") if "reasoning_effort" in body else body.get("effort"),
                service_tier=body.get("service_tier"),
                api_key_env=body.get("api_key_env") if "api_key_env" in body else body.get("openai_api_key_env"),
                api_key=body.get("api_key") if "api_key" in body else body.get("openai_api_key"),
                timeout_s=float(body.get("timeout_s") or 10.0),
            )
            return web.json_response(res, status=200 if res.get("ok") else 400)
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc), "plaintext_secret_persisted": False}, status=400)

    async def _handle_select_desktop_window(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "invalid json"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"ok": False, "error": "json object required"}, status=400)
        action = str(body.get("action") or "select").strip().lower()
        sel_tok = str(body.get("selection_token") or "").strip()
        if action == "cancel":
            res = await asyncio.to_thread(self.bridge.cancel_desktop_window_selection, sel_tok)
            return web.json_response(res)
        res = await asyncio.to_thread(
            self.bridge.select_desktop_window,
            selection_token=sel_tok,
            window_index=body.get("window_index"),
            hwnd=body.get("hwnd"),
            confirmed=bool(body.get("confirmed", False)),
            confirmation_token=str(body.get("confirmation_token") or ""),
        )
        status = 200 if (res.get("ok") or res.get("requires_confirmation")) else 400
        return web.json_response(res, status=status)

    async def _handle_get_chat_backends(self, request: web.Request) -> web.Response:
        return web.json_response(self.bridge.chat_backends.snapshot())

    async def _handle_set_chat_backend(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "invalid json"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"error": "json object required"}, status=400)
        try:
            snap = await asyncio.to_thread(
                self.bridge.set_chat_backend,
                backend=body.get("backend"),
                base_url=body.get("base_url"),
                model=body.get("model"),
                api_key=body.get("api_key"),
                clear_api_key=bool(body.get("clear_api_key", False)),
                system_prompt=body.get("system_prompt"),
                reasoning_effort=body.get("reasoning_effort"),
                enable_thinking=body.get("enable_thinking"),
                thinking_level=body.get("thinking_level"),
                thinking_budget=body.get("thinking_budget"),
            )
            return web.json_response({"ok": True, **snap})
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def _handle_get_orca_targets(self, request: web.Request) -> web.Response:
        do_refresh = request.query.get("refresh", "").lower() in ("1", "true", "yes")
        if do_refresh:
            snap = await asyncio.to_thread(self.bridge.refresh_orca_targets)
        else:
            snap = self.bridge.orca_targets.snapshot()
        return web.json_response({"ok": True, **snap})

    async def _handle_refresh_orca_targets(self, request: web.Request) -> web.Response:
        snap = await asyncio.to_thread(self.bridge.refresh_orca_targets)
        return web.json_response({"ok": True, **snap})

    async def _handle_set_orca_target(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "invalid json"}, status=400)
        if not isinstance(body, dict) or not isinstance(body.get("target_id"), str):
            return web.json_response({"ok": False, "error": "target_id (str) is required"}, status=400)
        try:
            snap = await asyncio.to_thread(self.bridge.set_orca_target, body["target_id"])
            return web.json_response({"ok": True, **snap})
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def _handle_get_thinking_filler(self, request: web.Request) -> web.Response:
        return web.json_response({"ok": True, **self.bridge.thinking_filler.snapshot()})

    async def _handle_set_thinking_filler(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "invalid json"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"ok": False, "error": "json object required"}, status=400)
        try:
            snap = await asyncio.to_thread(
                self.bridge.set_thinking_filler,
                enabled=body.get("enabled"),
                delay_s=body.get("delay_s"),
            )
            return web.json_response({"ok": True, **snap})
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def _handle_get_orca_automations(self, request: web.Request) -> web.Response:
        do_refresh = request.query.get("refresh", "").lower() in ("1", "true", "yes")
        if do_refresh:
            snap = await asyncio.to_thread(self.bridge.refresh_orca_automations, force=True)
        else:
            snap = self.bridge.get_orca_automations_snapshot()
        return web.json_response({"ok": bool(snap.get("ok", True)), **snap})

    async def _handle_text_input(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "invalid json"}, status=400)
        if not isinstance(body, dict) or not isinstance(body.get("text"), str):
            return web.json_response({"ok": False, "error": "text (str) is required"}, status=400)
        try:
            res = await asyncio.to_thread(
                self.bridge.submit_text_input,
                body["text"],
                source=str(body.get("source") or "text_input"),
            )
            return web.json_response(res)
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def _handle_cancel_chat(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            body = {}
        gen = body.get("generation") if isinstance(body, dict) else None
        canceled = await asyncio.to_thread(
            self.bridge.cancel_chat_confirmation,
            int(gen) if isinstance(gen, int) else None,
        )
        return web.json_response({"ok": True, "canceled": canceled})

    async def _handle_focus_orca(self, request: web.Request) -> web.Response:
        res = await asyncio.to_thread(self.bridge.focus_orca_now, "manual_focus")
        return web.json_response({"ok": True, **res})

    async def _handle_get_do_not_disturb(self, request: web.Request) -> web.Response:
        return web.json_response(
            {
                "ok": True,
                "do_not_disturb": bool(self.bridge.do_not_disturb),
                "window_handoff": self.bridge._window_handoff_snapshot(),
            }
        )

    async def _handle_set_do_not_disturb(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "invalid json"}, status=400)
        if not isinstance(body, dict) or type(body.get("enabled")) is not bool:
            return web.json_response({"ok": False, "error": "enabled (bool) is required"}, status=400)
        try:
            res = await asyncio.to_thread(self.bridge.set_do_not_disturb, body["enabled"])
            return web.json_response({"ok": True, **res})
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def _handle_shutdown(self, request: web.Request) -> web.Response:
        self.bridge.shutdown()
        if self.on_shutdown_requested:
            self.on_shutdown_requested()
        return web.json_response({"ok": True})

    async def _handle_ws(self, request: web.Request) -> web.WebSocketResponse:
        self._require_local_origin(request)
        ws = web.WebSocketResponse(max_msg_size=4 * 1024 * 1024)
        await ws.prepare(request)
        memory = self.bridge.screen_vision.memory
        skill_teaching = getattr(self.bridge, "skill_teaching", None)
        skill_library = getattr(self.bridge, "skill_library", None)
        memory_seq = 0
        skill_seq = 0
        lib_seq = 0
        with self._clients_lock:
            if self._clients:
                memory.end()  # the capture source is shared, so fail closed with multiple UIs
                if skill_teaching is not None:
                    skill_teaching.revoke_and_clear(reason="multiple_ui_clients")
                if skill_library is not None:
                    skill_library.revoke_and_clear(reason="multiple_ui_clients")
            self._clients.add(ws)

        snap = await self._snapshot()
        await ws.send_str(json.dumps(snap, ensure_ascii=False))

        capture_generation = None
        capture_hotkey_seq = None
        completed_hotkey_seqs: list[int] = []
        release_policy = None
        release_canceled = threading.Event()
        try:
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                try:
                    cmd = json.loads(msg.data)
                except json.JSONDecodeError:
                    continue
                if not isinstance(cmd, dict):
                    continue
                action = cmd.get("type")
                raw_seq = cmd.get("hotkey_seq")
                hotkey_seq = raw_seq if type(raw_seq) is int else None
                if action == "visual_memory":
                    # Direct same-origin reply only. No HTTP fallback, broadcast, chat or tool route.
                    op = cmd.get("op")
                    seq = cmd.get("seq")
                    if (request.headers.get("Origin") != f"http://{request.host}"
                            or op not in ("enable", "disable", "clear", "status", "ask")
                            or type(seq) is not int or not memory_seq < seq < 2**53
                            or set(cmd) != {"type", "op", "seq", "confirmed"}
                            or cmd["confirmed"] is not (op == "enable")):
                        continue
                    memory_seq = seq
                    if op in ("clear", "disable"):
                        memory.end()
                    # Older UIs cannot opt desktop crops into action-local history.
                    await ws.send_str(json.dumps({"type": "visual_memory", "seq": seq, "enabled": False, "count": 0}))
                elif action == "skill_teaching":
                    seq = cmd.get("seq")
                    if (
                        request.headers.get("Origin") != f"http://{request.host}"
                        or type(seq) is not int
                        or not skill_seq < seq < 2**53
                        or any(str(k).strip().lower() == "source" for k in cmd.keys())
                        or skill_teaching is None
                    ):
                        continue
                    skill_seq = seq
                    try:
                        res = await asyncio.to_thread(self.bridge.handle_skill_teaching_action, cmd)
                        await ws.send_str(json.dumps({"type": "skill_teaching", "seq": seq, **res}, ensure_ascii=False))
                    except ValueError as exc:
                        await ws.send_str(
                            json.dumps({"type": "skill_teaching", "seq": seq, "ok": False, "error": str(exc)}, ensure_ascii=False)
                        )
                elif action == "skill_library":
                    seq = cmd.get("seq")
                    if (
                        request.headers.get("Origin") != f"http://{request.host}"
                        or type(seq) is not int
                        or not lib_seq < seq < 2**53
                        or any(str(k).strip().lower() == "source" for k in cmd.keys())
                        or skill_library is None
                    ):
                        continue
                    lib_seq = seq
                    try:
                        res = await asyncio.to_thread(self.bridge.handle_skill_library_action, cmd)
                        await ws.send_str(json.dumps({"type": "skill_library", "seq": seq, **res}, ensure_ascii=False))
                    except ValueError as exc:
                        await ws.send_str(
                            json.dumps({"type": "skill_library", "seq": seq, "ok": False, "error": str(exc)}, ensure_ascii=False)
                        )
                elif action == "mic_down" and self._capture_ws is None:
                    if hotkey_seq is not None and (
                        hotkey_seq == capture_hotkey_seq or hotkey_seq in completed_hotkey_seqs
                    ):
                        continue
                    self._capture_ws = ws
                    capture_hotkey_seq = hotkey_seq
                    release_canceled.set()  # A new hold invalidates an unsent prior release.
                    release_canceled = threading.Event()
                    with self.bridge.epoch.lock:
                        release_policy = (self.bridge.allow_chat, self.bridge.chat_policy_revision)
                    capture_generation = await asyncio.to_thread(self.bridge.start_recording)
                elif action == "mic_up" and self._capture_ws is ws and capture_generation is not None:
                    if hotkey_seq is not None and capture_hotkey_seq is not None and hotkey_seq != capture_hotkey_seq:
                        continue
                    generation, capture_generation = capture_generation, None
                    done_seq, capture_hotkey_seq = capture_hotkey_seq, None
                    if done_seq is not None:
                        completed_hotkey_seqs.append(done_seq)
                        if len(completed_hotkey_seqs) > 64:
                            completed_hotkey_seqs.pop(0)
                    try:
                        await asyncio.to_thread(
                            self.bridge.finish_recording,
                            bool(cmd.get("discard", False)), str(cmd.get("reason", "")),
                            capture_generation=generation, release_policy=release_policy,
                            release_canceled=release_canceled,
                        )
                    finally:
                        self._capture_ws = None
                elif action == "capture_cancel":
                    release_canceled.set()
                elif action == "stop":
                    release_canceled.set()
                    await asyncio.to_thread(
                        self.bridge.stop,
                        str(cmd.get("reason") or "已停止本地录播（不取消已交给 Orca 的任务）"),
                    )
                    if self._capture_ws is ws:
                        self._capture_ws = None
                        capture_generation = None
                elif action == "set_allow_chat" and type(cmd.get("enabled")) is bool:
                    await asyncio.to_thread(self.bridge.set_allow_chat, cmd["enabled"])
                elif action == "set_continuous_mode" and type(cmd.get("enabled")) is bool:
                    await asyncio.to_thread(
                        self.bridge.set_continuous_mode,
                        cmd["enabled"],
                        silence_ms=cmd.get("silence_ms"),
                        pause_tolerance_s=cmd.get("pause_tolerance_s"),
                        continuation_grace_ms=cmd.get("continuation_grace_ms"),
                        continuation_protection=cmd.get("continuation_protection"),
                        smart_turn_enabled=cmd.get("smart_turn_enabled"),
                        smart_turn_silence_ms=cmd.get("smart_turn_silence_ms"),
                        smart_turn_threshold=cmd.get("smart_turn_threshold"),
                        barge_in_rms=cmd.get("barge_in_rms"),
                        barge_in_frames=cmd.get("barge_in_frames"),
                        barge_in_grace_ms=cmd.get("barge_in_grace_ms"),
                        thinking_barge_in_rms=cmd.get("thinking_barge_in_rms"),
                        thinking_barge_in_frames=cmd.get("thinking_barge_in_frames"),
                        thinking_barge_in_grace_ms=cmd.get("thinking_barge_in_grace_ms"),
                    )
                elif action == "set_continuous_config":
                    try:
                        await asyncio.to_thread(
                            self.bridge.update_continuous_config,
                            silence_ms=cmd.get("silence_ms"),
                            pause_tolerance_s=cmd.get("pause_tolerance_s"),
                            continuation_grace_ms=cmd.get("continuation_grace_ms"),
                            continuation_protection=cmd.get("continuation_protection"),
                            smart_turn_enabled=cmd.get("smart_turn_enabled"),
                            smart_turn_silence_ms=cmd.get("smart_turn_silence_ms"),
                            smart_turn_threshold=cmd.get("smart_turn_threshold"),
                        )
                    except ValueError as exc:
                        await ws.send_str(
                            json.dumps({"type": "continuous_config_error", "error": str(exc)}, ensure_ascii=False)
                        )
                elif action == "set_hotwords":
                    try:
                        await asyncio.to_thread(
                            self.bridge.update_hotwords,
                            enabled=cmd.get("enabled"),
                            custom_terms=cmd.get("custom_terms"),
                            custom_replacements=cmd.get("custom_replacements"),
                            custom_rules_text=cmd.get("custom_rules_text"),
                        )
                    except ValueError as exc:
                        await ws.send_str(
                            json.dumps({"type": "hotwords_error", "error": str(exc)}, ensure_ascii=False)
                        )
                elif action == "set_dual_brain":
                    try:
                        await asyncio.to_thread(
                            self.bridge.set_dual_brain,
                            enabled=cmd.get("enabled"),
                            fast_backend=cmd.get("fast_backend"),
                            base_url=cmd.get("base_url"),
                            model=cmd.get("model"),
                            api_key_env=cmd.get("api_key_env"),
                            api_key=cmd.get("api_key"),
                            clear_api_key=bool(cmd.get("clear_api_key", False)),
                            thinking_level=cmd.get("thinking_level"),
                            thinking_budget=cmd.get("thinking_budget"),
                            clear_thinking_budget=bool(cmd.get("clear_thinking_budget", False)),
                            reasoning_effort=cmd.get("reasoning_effort"),
                            enable_thinking=cmd.get("enable_thinking"),
                            ack_timeout_s=cmd.get("ack_timeout_s"),
                            timeout_s=cmd.get("timeout_s"),
                            fallback=cmd.get("fallback"),
                            fallback_enabled=cmd.get("fallback_enabled"),
                            fallback_backend=cmd.get("fallback_backend"),
                            fallback_base_url=cmd.get("fallback_base_url"),
                            fallback_model=cmd.get("fallback_model"),
                            fallback_api_key_env=cmd.get("fallback_api_key_env"),
                            fallback_api_key=cmd.get("fallback_api_key"),
                            clear_fallback_api_key=bool(cmd.get("clear_fallback_api_key", False)),
                            fallback_thinking_level=cmd.get("fallback_thinking_level"),
                            fallback_thinking_budget=cmd.get("fallback_thinking_budget"),
                            fallback_reasoning_effort=cmd.get("fallback_reasoning_effort"),
                            fallback_enable_thinking=cmd.get("fallback_enable_thinking"),
                            decision_router=cmd.get("decision_router"),
                            decision_router_backend=cmd.get("decision_router_backend"),
                            decision_ollama_base_url=cmd.get("decision_ollama_base_url"),
                            decision_ollama_model=cmd.get("decision_ollama_model"),
                            decision_timeout_ms=cmd.get("decision_timeout_ms"),
                            decision_jev_base_url=cmd.get("decision_jev_base_url"),
                            decision_jev_model=cmd.get("decision_jev_model"),
                            decision_jev_api_key_env=cmd.get("decision_jev_api_key_env"),
                            decision_jev_api_key=cmd.get("decision_jev_api_key"),
                            clear_decision_jev_api_key=bool(cmd.get("clear_decision_jev_api_key", False)),
                        )
                    except ValueError as exc:
                        await ws.send_str(
                            json.dumps({"type": "dual_brain_error", "error": str(exc)}, ensure_ascii=False)
                        )
                elif action == "set_decision_router":
                    try:
                        await asyncio.to_thread(
                            self.bridge.set_decision_router,
                            backend=cmd.get("backend"),
                            ollama_base_url=cmd.get("ollama_base_url"),
                            ollama_model=cmd.get("ollama_model"),
                            timeout_ms=cmd.get("timeout_ms"),
                            jev_base_url=cmd.get("jev_base_url"),
                            jev_model=cmd.get("jev_model"),
                            jev_api_key_env=cmd.get("jev_api_key_env"),
                            jev_api_key=cmd.get("jev_api_key"),
                            clear_jev_api_key=bool(cmd.get("clear_jev_api_key", False)),
                        )
                    except ValueError as exc:
                        await ws.send_str(
                            json.dumps({"type": "dual_brain_error", "error": str(exc)}, ensure_ascii=False)
                        )
                elif action in ("set_voice_engine", "set_gemini_live"):
                    try:
                        await asyncio.to_thread(
                            self.bridge.set_voice_engine,
                            voice_engine_mode=cmd.get("voice_engine_mode") if "voice_engine_mode" in cmd else cmd.get("mode"),
                            ws_url=cmd.get("ws_url"),
                            model=cmd.get("model"),
                            voice_name=cmd.get("voice_name"),
                            live_voice_output=cmd.get("live_voice_output"),
                            thinking_level=cmd.get("thinking_level"),
                            api_key_env=cmd.get("api_key_env"),
                            api_key=cmd.get("api_key"),
                            clear_api_key=bool(cmd.get("clear_api_key", False)),
                            system_prompt=cmd.get("system_prompt"),
                            auto_connect=bool(cmd.get("auto_connect", False)),
                        )
                    except ValueError as exc:
                        await ws.send_str(
                            json.dumps({"type": "voice_engine_error", "error": str(exc)}, ensure_ascii=False)
                        )
                elif action == "connect_gemini_live":
                    await asyncio.to_thread(self.bridge.connect_gemini_live)
                elif action == "disconnect_gemini_live":
                    await asyncio.to_thread(self.bridge.disconnect_gemini_live)
                elif action == "set_user_habits":
                    try:
                        if "source" in cmd:
                            raise ValueError("经验笔记不接受外部来源。")
                        await asyncio.to_thread(
                            self.bridge.update_user_habits,
                            confirmed=cmd.get("confirmed"),
                            enabled=cmd.get("enabled"),
                            action=str(cmd.get("sub_action") or cmd.get("action_kind") or ""),
                            intent=cmd.get("intent"),
                            app_name=cmd.get("app_name"),
                            locked=cmd.get("locked"),
                            note=cmd.get("note"),
                            text=cmd.get("text"),
                            intent_defaults=cmd.get("intent_defaults") if isinstance(cmd.get("intent_defaults"), dict) else None,
                            app_notes=cmd.get("app_notes") if isinstance(cmd.get("app_notes"), dict) else None,
                        )
                    except ValueError as exc:
                        await ws.send_str(
                            json.dumps({"type": "user_habits_error", "error": str(exc)}, ensure_ascii=False)
                        )
                elif action == "set_audio_purifier":
                    try:
                        await asyncio.to_thread(
                            self.bridge.set_audio_purifier,
                            aec_enabled=cmd.get("aec_enabled"),
                            ns_enabled=cmd.get("ns_enabled"),
                            voiceprint_enabled=cmd.get("voiceprint_enabled"),
                            voiceprint_threshold_level=(
                                cmd.get("voiceprint_threshold_level")
                                if "voiceprint_threshold_level" in cmd
                                else cmd.get("threshold_level")
                            ),
                        )
                    except ValueError as exc:
                        await ws.send_str(
                            json.dumps({"type": "audio_purifier_error", "error": str(exc)}, ensure_ascii=False)
                        )
                elif action == "enroll_voiceprint":
                    res = await asyncio.to_thread(
                        self.bridge.start_voiceprint_enrollment,
                        duration_s=float(cmd.get("duration_s", 8.0) or 8.0),
                        pcm_b64=cmd.get("pcm_b64") or cmd.get("audio_b64"),
                    )
                    if not res.get("ok"):
                        await ws.send_str(
                            json.dumps({"type": "audio_purifier_error", "error": res.get("error") or "声纹录入失败"}, ensure_ascii=False)
                        )
                elif action == "cancel_enroll_voiceprint":
                    await asyncio.to_thread(self.bridge.cancel_voiceprint_enrollment)
                elif action == "clear_voiceprint":
                    await asyncio.to_thread(self.bridge.clear_owner_voiceprint)
                elif action == "set_desktop_control":
                    try:
                        spec_cmd = cmd.get("speculative_early_act") if isinstance(cmd.get("speculative_early_act"), dict) else {}
                        spec_en_cmd = (
                            cmd.get("speculative_early_act_enabled")
                            if "speculative_early_act_enabled" in cmd
                            else (
                                spec_cmd.get("speculative_early_act_enabled")
                                if "speculative_early_act_enabled" in spec_cmd
                                else spec_cmd.get("enabled")
                            )
                        )
                        await asyncio.to_thread(
                            self.bridge.set_desktop_control,
                            desktop_control_enabled=cmd.get("desktop_control_enabled"),
                            confirm_high_risk=cmd.get("confirm_high_risk"),
                            speculative_early_act_enabled=spec_en_cmd,
                            gui_agent=cmd.get("gui_agent") if isinstance(cmd.get("gui_agent"), dict) else None,
                            gui_provider=(
                                cmd.get("gui_provider")
                                if "gui_provider" in cmd
                                else cmd.get("provider")
                            ),
                            gui_primary_model=(
                                cmd.get("gui_primary_model")
                                if "gui_primary_model" in cmd
                                else cmd.get("primary_model")
                            ),
                            gui_fallback_model=(
                                cmd.get("gui_fallback_model")
                                if "gui_fallback_model" in cmd
                                else cmd.get("fallback_model")
                            ),
                            gui_max_rounds=(
                                cmd.get("gui_max_rounds")
                                if "gui_max_rounds" in cmd
                                else cmd.get("max_rounds")
                            ),
                            gui_timeout_s=(
                                cmd.get("gui_timeout_s")
                                if "gui_timeout_s" in cmd
                                else cmd.get("timeout_s")
                            ),
                            gui_thinking_level=(
                                cmd.get("gui_thinking_level")
                                if "gui_thinking_level" in cmd
                                else cmd.get("thinking_level")
                            ),
                            gui_openai_base_url=(
                                cmd.get("gui_openai_base_url")
                                if "gui_openai_base_url" in cmd
                                else cmd.get("openai_base_url")
                            ),
                            gui_openai_model=(
                                cmd.get("gui_openai_model")
                                if "gui_openai_model" in cmd
                                else cmd.get("openai_model")
                            ),
                            gui_openai_api_format=(
                                cmd.get("gui_openai_api_format")
                                if "gui_openai_api_format" in cmd
                                else cmd.get("openai_api_format")
                            ),
                            gui_reasoning_effort=(
                                cmd.get("gui_reasoning_effort")
                                if "gui_reasoning_effort" in cmd
                                else cmd.get("reasoning_effort")
                            ),
                            gui_service_tier=(
                                cmd.get("gui_service_tier")
                                if "gui_service_tier" in cmd
                                else cmd.get("service_tier")
                            ),
                            gui_openai_api_key_env=(
                                cmd.get("gui_openai_api_key_env")
                                if "gui_openai_api_key_env" in cmd
                                else cmd.get("openai_api_key_env")
                            ),
                            gui_openai_api_key=(
                                cmd.get("gui_openai_api_key")
                                if "gui_openai_api_key" in cmd
                                else cmd.get("openai_api_key")
                            ),
                            clear_gui_openai_api_key=bool(
                                cmd.get("clear_gui_openai_api_key") or cmd.get("clear_openai_api_key")
                            ),
                        )
                    except ValueError as exc:
                        await ws.send_str(
                            json.dumps({"type": "desktop_control_error", "error": str(exc)}, ensure_ascii=False)
                        )
                elif action == "desktop_emergency_stop":
                    await asyncio.to_thread(
                        self.bridge.emergency_stop_desktop,
                        str(cmd.get("reason") or "manual_emergency_stop"),
                    )
                elif action == "reset_gui_token_usage":
                    await asyncio.to_thread(
                        self.bridge.reset_gui_token_usage,
                        str(cmd.get("reason") or "manual_ws"),
                    )
                elif action == "select_desktop_window":
                    sub_act = str(cmd.get("sub_action") or "select").strip().lower()
                    sel_tok = str(cmd.get("selection_token") or "").strip()
                    if sub_act == "cancel":
                        await asyncio.to_thread(self.bridge.cancel_desktop_window_selection, sel_tok)
                    else:
                        await asyncio.to_thread(
                            self.bridge.select_desktop_window,
                            selection_token=sel_tok,
                            window_index=cmd.get("window_index"),
                            hwnd=cmd.get("hwnd"),
                            confirmed=bool(cmd.get("confirmed", False)),
                            confirmation_token=str(cmd.get("confirmation_token") or ""),
                        )
                elif action == "set_screen_vision":
                    try:
                        await asyncio.to_thread(
                            self.bridge.set_screen_vision,
                            screen_vision_enabled=cmd.get("screen_vision_enabled"),
                            continuous_watch_enabled=cmd.get("continuous_watch_enabled"),
                            default_scope=cmd.get("default_scope") if "default_scope" in cmd else cmd.get("scope"),
                            max_width=cmd.get("max_width"),
                            jpeg_quality=cmd.get("jpeg_quality"),
                            watch_interval_s=cmd.get("watch_interval_s"),
                            sensitive_keywords=cmd.get("sensitive_keywords"),
                        )
                    except ValueError as exc:
                        await ws.send_str(
                            json.dumps({"type": "screen_vision_error", "error": str(exc)}, ensure_ascii=False)
                        )
                elif action == "capture_screen_once":
                    res = await asyncio.to_thread(
                        self.bridge.capture_screen_once,
                        scope=cmd.get("scope"),
                        focus=str(cmd.get("focus") or ""),
                        trigger="manual_ws",
                    )
                    if not res.get("ok"):
                        await ws.send_str(
                            json.dumps({"type": "screen_vision_error", "error": res.get("error") or "截帧失败"}, ensure_ascii=False)
                        )
                elif action == "set_chat_backend":
                    try:
                        await asyncio.to_thread(
                            self.bridge.set_chat_backend,
                            backend=cmd.get("backend"),
                            base_url=cmd.get("base_url"),
                            model=cmd.get("model"),
                            api_key=cmd.get("api_key"),
                            clear_api_key=bool(cmd.get("clear_api_key", False)),
                            system_prompt=cmd.get("system_prompt"),
                            reasoning_effort=cmd.get("reasoning_effort"),
                            enable_thinking=cmd.get("enable_thinking"),
                            thinking_level=cmd.get("thinking_level"),
                            thinking_budget=cmd.get("thinking_budget"),
                        )
                    except ValueError as exc:
                        await ws.send_str(
                            json.dumps({"type": "chat_backend_error", "error": str(exc)}, ensure_ascii=False)
                        )
                elif action == "set_orca_target" and isinstance(cmd.get("target_id"), str):
                    try:
                        await asyncio.to_thread(self.bridge.set_orca_target, cmd["target_id"])
                    except ValueError as exc:
                        await ws.send_str(
                            json.dumps({"type": "orca_target_error", "error": str(exc)}, ensure_ascii=False)
                        )
                elif action == "refresh_orca_targets":
                    await asyncio.to_thread(self.bridge.refresh_orca_targets)
                elif action == "set_tts_mode":
                    try:
                        await asyncio.to_thread(
                            self.bridge.set_tts_generation_mode,
                            mode=cmd.get("mode"),
                            cfg_scale=cmd.get("cfg_scale"),
                        )
                        await self._broadcast_presets_updated()
                    except (ValueError, KeyError) as exc:
                        await ws.send_str(
                            json.dumps({"type": "tts_mode_error", "error": str(exc)}, ensure_ascii=False)
                        )
                elif action == "set_thinking_filler":
                    try:
                        await asyncio.to_thread(
                            self.bridge.set_thinking_filler,
                            enabled=cmd.get("enabled"),
                            delay_s=cmd.get("delay_s"),
                        )
                    except ValueError as exc:
                        await ws.send_str(
                            json.dumps({"type": "thinking_filler_error", "error": str(exc)}, ensure_ascii=False)
                        )
                elif action == "confirm_chat" and type(cmd.get("generation")) is int:
                    self.bridge.confirm_chat(cmd["generation"])
                elif action == "cancel_chat":
                    raw_gen = cmd.get("generation")
                    await asyncio.to_thread(
                        self.bridge.cancel_chat_confirmation,
                        int(raw_gen) if type(raw_gen) is int else None,
                    )
                elif action == "text_input" and isinstance(cmd.get("text"), str):
                    try:
                        await asyncio.to_thread(
                            self.bridge.submit_text_input,
                            cmd["text"],
                            source=str(cmd.get("source") or "text_input"),
                        )
                    except ValueError as exc:
                        await ws.send_str(
                            json.dumps({"type": "text_input_error", "error": str(exc)}, ensure_ascii=False)
                        )
                elif action == "focus_orca":
                    await asyncio.to_thread(self.bridge.focus_orca_now, "manual_focus")
                elif action == "set_do_not_disturb" and type(cmd.get("enabled")) is bool:
                    await asyncio.to_thread(self.bridge.set_do_not_disturb, cmd["enabled"])
                elif action == "refresh_orca_automations":
                    await asyncio.to_thread(self.bridge.refresh_orca_automations, force=True)
                elif action == "audition":
                    try:
                        await asyncio.to_thread(
                            self.bridge.audition_preset,
                            cmd.get("preset"),
                            cmd.get("text"),
                        )
                    except ValueError as exc:
                        await ws.send_str(json.dumps({"type": "audio_error", "detail": str(exc)}, ensure_ascii=False))
                elif action == "check_devices":
                    await asyncio.to_thread(self.bridge.refresh_devices)
                elif action == "playback_first_audio":
                    gen = int(cmd.get("generation", -1))
                    await asyncio.to_thread(
                        self.bridge.on_playback_first_audio,
                        gen,
                        client_playback_delay_ms=cmd.get("client_playback_delay_ms"),
                        prebuffer_wait_ms=cmd.get("prebuffer_wait_ms"),
                    )
                elif action == "playback_finished":
                    gen = int(cmd.get("generation", -1))
                    await asyncio.to_thread(self.bridge.on_playback_finished, gen)
                elif action == "ping":
                    await ws.send_str(json.dumps({"type": "pong"}))
        finally:
            memory.end()
            if skill_teaching is not None:
                skill_teaching.revoke_and_clear(reason="ws_disconnected")
            if skill_library is not None:
                skill_library.revoke_and_clear(reason="ws_disconnected")
            release_canceled.set()
            if self._capture_ws is ws:
                try:
                    if capture_generation is not None:
                        await asyncio.to_thread(self.bridge.finish_recording, True, "连接中断，已丢弃录音。",
                                                capture_generation=capture_generation)
                finally:
                    self._capture_ws = None
            with self._clients_lock:
                self._clients.discard(ws)
        return ws

    # ── Optional deterministic test endpoints (only mounted with --enable-test-hooks) ──

    async def _test_inject_mic(self, request: web.Request) -> web.Response:
        body = await request.json()
        freq = float(body.get("freq_hz", 210.0))
        duration_ms = int(body.get("duration_ms", 420))
        amp = float(body.get("amp", 0.35))
        run_utterance = bool(body.get("run_utterance", False))
        pcm = _make_sine_pcm(freq, duration_ms, 16000, amp)
        gen = await asyncio.to_thread(self.bridge.test_inject_mic_pcm, pcm, run_utterance)
        return web.json_response({"ok": True, "generation": gen, "bytes": len(pcm)})

    async def _test_inject_tts(self, request: web.Request) -> web.Response:
        body = await request.json()
        initial_wait_ms = int(body.get("initial_wait_ms", 0))
        label = str(body.get("label", "合成 PCM 播报"))
        raw_segs = body.get("segments") or [
            {"freq_hz": 220.0, "duration_ms": 600, "amp": 0.35, "gap_before_ms": 0}
        ]
        segs = []
        for s in raw_segs:
            if s.get("silence"):
                n = max(1, int(24000 * int(s.get("duration_ms", 600)) / 1000.0))
                pcm = b"\x00\x00" * n
            else:
                pcm = _make_sine_pcm(
                    float(s.get("freq_hz", 220.0)),
                    int(s.get("duration_ms", 600)),
                    24000,
                    float(s.get("amp", 0.35)),
                )
            segs.append({"pcm": pcm, "gap_before_ms": int(s.get("gap_before_ms", 0))})
        gen = await asyncio.to_thread(self.bridge.test_inject_tts_segments, segs, initial_wait_ms, label)
        return web.json_response({"ok": True, "generation": gen})

    async def _test_emit_stale(self, request: web.Request) -> web.Response:
        body = await request.json()
        stale_gen = int(body["stale_generation"])
        pcm = _make_sine_pcm(310.0, 260, 24000, 0.45)
        res = self.bridge.test_emit_stale_turn_packet(stale_gen, pcm)
        return web.json_response({"ok": True, **res})

    async def _test_mic_fault(self, request: web.Request) -> web.Response:
        body = await request.json()
        mode = str(body.get("mode", "permission_denied"))
        res = self.bridge.test_simulate_mic_fault(mode)
        return web.json_response({"ok": True, **res})

    async def _test_set_state(self, request: web.Request) -> web.Response:
        body = await request.json()
        state = str(body.get("state", "idle"))
        detail = str(body.get("detail", ""))
        transcript = body.get("transcript")
        result = body.get("result")
        with self.bridge.epoch.lock:
            gen = self.bridge.epoch.next() if body.get("bump_gen") else self.bridge.epoch.value
        if transcript is not None or result is not None:
            self.bridge._emit_turn(
                gen,
                **({} if transcript is None else {"transcript": transcript}),
                **({} if result is None else {"result": result}),
            )
        self.bridge._emit_state(
            gen,
            state,
            detail or state,
            phase=str(body.get("phase", "")),
            energy_reset=bool(body.get("energy_reset", True)),
        )
        return web.json_response({"ok": True, "generation": gen, "state": state})

    async def _test_run_text_turn(self, request: web.Request) -> web.Response:
        body = await request.json()
        text = str(body.get("text", ""))
        allow_chat = body.get("allow_chat")
        mock_reply = body.get("mock_reply")
        mock_delay_ms = int(body.get("mock_delay_ms", 180))
        mock_chat_probe = body.get("mock_chat_probe")
        wait_settled = bool(body.get("wait_settled", True))
        auto_confirm = bool(body.get("auto_confirm", False))
        explicit_confirm = bool(body.get("explicit_confirm", False))
        force_split = bool(body.get("force_split", False))
        res = await asyncio.to_thread(
            self.bridge.test_run_text_turn,
            text,
            allow_chat=allow_chat,
            mock_reply=mock_reply,
            mock_delay_ms=mock_delay_ms,
            mock_chat_probe=mock_chat_probe,
            wait_settled=wait_settled,
            auto_confirm=auto_confirm,
            explicit_confirm=explicit_confirm,
            force_split=force_split,
        )
        return web.json_response({"ok": True, **res})

    async def _test_thinking_filler(self, request: web.Request) -> web.Response:
        body = await request.json()
        if not isinstance(body, dict):
            return web.json_response({"ok": False, "error": "json object required"}, status=400)
        if body.get("clear"):
            self.bridge.thinking_filler.clear_cache(body.get("voice_id"))
        if "enabled" in body or "delay_s" in body:
            self.bridge.set_thinking_filler(
                enabled=body.get("enabled"),
                delay_s=body.get("delay_s"),
            )
        if body.get("seed_synthetic"):
            vid = str(body.get("voice_id") or self.bridge.presets.get_active().get("voice_id") or "").strip()
            dur_ms = int(body.get("duration_ms", 900))
            freqs = [210.0, 235.0, 260.0, 285.0]
            pcms = [_make_sine_pcm(f, dur_ms, 24000, 0.28) for f in freqs]
            snap = self.bridge.thinking_filler.seed_cached_pcm(vid, pcms)
            return web.json_response({"ok": True, **snap})
        return web.json_response({"ok": True, **self.bridge.thinking_filler.snapshot()})

    async def _test_feed_continuous_pcm(self, request: web.Request) -> web.Response:
        body = await request.json()
        pcm_b64 = body.get("pcm_b64")
        if pcm_b64:
            pcm = base64.b64decode(pcm_b64)
        elif body.get("silence_ms"):
            n = max(1, int(16000 * int(body["silence_ms"]) / 1000.0))
            pcm = b"\x00\x00" * n
        else:
            freq = float(body.get("freq_hz", 210.0))
            duration_ms = int(body.get("duration_ms", 420))
            amp = float(body.get("amp", 0.35))
            pcm = _make_sine_pcm(freq, duration_ms, 16000, amp)
        chunk_delay_ms = float(body.get("chunk_delay_ms", 0.0))
        res = await asyncio.to_thread(
            self.bridge.test_feed_continuous_pcm,
            pcm,
            chunk_delay_ms=chunk_delay_ms,
        )
        return web.json_response(res)

    async def _test_telemetry(self, request: web.Request) -> web.Response:
        return web.json_response(self.bridge.get_telemetry())

    async def close_clients(self) -> None:
        self.bridge.screen_vision.memory.end()
        skill_teaching = getattr(self.bridge, "skill_teaching", None)
        if skill_teaching is not None:
            skill_teaching.revoke_and_clear(reason="clients_closed")
        skill_library = getattr(self.bridge, "skill_library", None)
        if skill_library is not None:
            skill_library.revoke_and_clear(reason="clients_closed")
        with self._clients_lock:
            targets = list(self._clients)
        for ws in targets:
            try:
                if not ws.closed:
                    await ws.close(code=1001, message=b"shutdown")
            except Exception:
                pass

    def build_app(self) -> web.Application:
        app = web.Application()
        app.on_shutdown.append(lambda _app: self.close_clients())
        app.router.add_get("/", self._handle_index)
        app.router.add_get("/favicon.ico", self._handle_favicon)
        app.router.add_get("/ws", self._handle_ws)
        app.router.add_get("/api/status", self._handle_status)
        app.router.add_get("/api/breeze/voices", self._handle_breeze_voices)
        app.router.add_get("/api/presets", self._handle_get_presets)
        app.router.add_get("/api/tts_mode", self._handle_get_tts_mode)
        app.router.add_post("/api/tts_mode", self._handle_set_tts_mode)
        app.router.add_post("/api/presets", self._handle_create_preset)
        app.router.add_put("/api/presets/{id}", self._handle_update_preset)
        app.router.add_delete("/api/presets/{id}", self._handle_delete_preset)
        app.router.add_post("/api/presets/{id}/activate", self._handle_activate_preset)
        app.router.add_post("/api/audition", self._handle_audition)
        app.router.add_post("/api/continuous_mode", self._handle_continuous_mode)
        app.router.add_get("/api/continuous_config", self._handle_get_continuous_config)
        app.router.add_post("/api/continuous_config", self._handle_set_continuous_config)
        app.router.add_get("/api/hotwords", self._handle_get_hotwords)
        app.router.add_post("/api/hotwords", self._handle_set_hotwords)
        app.router.add_get("/api/latency", self._handle_get_latency)
        app.router.add_get("/api/dual_brain", self._handle_get_dual_brain)
        app.router.add_post("/api/dual_brain", self._handle_set_dual_brain)
        app.router.add_post("/api/dual_brain/warmup", self._handle_dual_brain_warmup)
        app.router.add_get("/api/voice_engine", self._handle_get_voice_engine)
        app.router.add_post("/api/voice_engine", self._handle_set_voice_engine)
        app.router.add_get("/api/gemini_live", self._handle_get_voice_engine)
        app.router.add_post("/api/gemini_live", self._handle_set_voice_engine)
        app.router.add_post("/api/gemini_live/connect", self._handle_connect_gemini_live)
        app.router.add_post("/api/gemini_live/disconnect", self._handle_disconnect_gemini_live)
        app.router.add_get("/api/gemini_live/models", self._handle_discover_gemini_live_models)
        app.router.add_get("/api/user_habits", self._handle_get_user_habits)
        app.router.add_post("/api/user_habits", self._handle_set_user_habits)
        app.router.add_get("/api/skill_teaching", self._handle_get_skill_teaching)
        app.router.add_post("/api/skill_teaching", self._handle_skill_teaching)
        app.router.add_get("/api/skill_library", self._handle_get_skill_library)
        app.router.add_post("/api/skill_library", self._handle_skill_library)
        app.router.add_get("/api/audio_purifier", self._handle_get_audio_purifier)
        app.router.add_post("/api/audio_purifier", self._handle_set_audio_purifier)
        app.router.add_post("/api/audio_purifier/enroll", self._handle_enroll_audio_purifier)
        app.router.add_delete("/api/audio_purifier/enroll", self._handle_delete_audio_purifier_enroll)
        app.router.add_get("/api/desktop_control", self._handle_get_desktop_control)
        app.router.add_post("/api/desktop_control", self._handle_set_desktop_control)
        app.router.add_post("/api/desktop_control/select_window", self._handle_select_desktop_window)
        app.router.add_post("/api/desktop_control/test_gui_model", self._handle_test_gui_model)
        app.router.add_get("/api/screen_vision", self._handle_get_screen_vision)
        app.router.add_post("/api/screen_vision", self._handle_set_screen_vision)
        app.router.add_get("/api/screen_overlay", self._handle_get_screen_overlay)
        app.router.add_post("/api/screen_overlay", self._handle_set_screen_overlay)
        app.router.add_get("/api/decision_router", self._handle_get_decision_router)
        app.router.add_post("/api/decision_router", self._handle_set_decision_router)
        app.router.add_get("/api/chat_backends", self._handle_get_chat_backends)
        app.router.add_post("/api/chat_backend", self._handle_set_chat_backend)
        app.router.add_get("/api/orca_targets", self._handle_get_orca_targets)
        app.router.add_post("/api/orca_targets/refresh", self._handle_refresh_orca_targets)
        app.router.add_post("/api/orca_target", self._handle_set_orca_target)
        app.router.add_get("/api/orca_automations", self._handle_get_orca_automations)
        app.router.add_post("/api/text_input", self._handle_text_input)
        app.router.add_post("/api/cancel_chat", self._handle_cancel_chat)
        app.router.add_post("/api/focus_orca", self._handle_focus_orca)
        app.router.add_get("/api/do_not_disturb", self._handle_get_do_not_disturb)
        app.router.add_post("/api/do_not_disturb", self._handle_set_do_not_disturb)
        app.router.add_get("/api/thinking_filler", self._handle_get_thinking_filler)
        app.router.add_post("/api/thinking_filler", self._handle_set_thinking_filler)
        app.router.add_post("/api/shutdown", self._handle_shutdown)
        if self.enable_test_hooks:
            app.router.add_post("/api/test/inject_mic", self._test_inject_mic)
            app.router.add_post("/api/test/inject_tts", self._test_inject_tts)
            app.router.add_post("/api/test/emit_stale", self._test_emit_stale)
            app.router.add_post("/api/test/mic_fault", self._test_mic_fault)
            app.router.add_post("/api/test/set_state", self._test_set_state)
            app.router.add_post("/api/test/run_text_turn", self._test_run_text_turn)
            app.router.add_post("/api/test/thinking_filler", self._test_thinking_filler)
            app.router.add_post("/api/test/feed_continuous_pcm", self._test_feed_continuous_pcm)
            app.router.add_get("/api/test/telemetry", self._test_telemetry)
        app.router.add_static("/static", self.web_dir)
        return app

    async def start(self) -> web.AppRunner:
        self._loop = asyncio.get_running_loop()
        app = self.build_app()
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, self.host, self.port)
        await site.start()
        sockets = site._server.sockets
        self.actual_port = int(sockets[0].getsockname()[1])
        return runner
