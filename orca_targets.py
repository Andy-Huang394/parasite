"""Orca target Bot / Session discovery, background prefetch cache, and focus planning (v16).

Read-only discovery via local `orca` CLI:
  - `orca bot list --json`
  - `orca agent list --json`
  - `orca bot chats --bot <name> --json` (exact Home Chat resolution)

Default behavior:
  - Real runtime (`auto_discover=True`): automatically discovers local Orca Bots and
    active workspace chat sessions (non-blocking background prefetch when `async_prefetch=True`),
    caches `session_id` + `worktree_selector` + `focus_strategy` for instant first-utterance send,
    and binds by priority order:
      1. `bot:parasite` (dedicated voice Bot, if created and available)
      2. `bot:agent 开发` (fallback default Bot Home Chat)
    Whenever the user manually switches to another target, the persisted choice in
    `orca-target.json` always takes precedence over automatic default binding.
  - Isolated tests (`auto_discover=False`): defaults to the isolated dedicated pure-chat
    session (`isolated:dedicated`) without ever spawning real `orca` CLI subprocesses.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Sequence

sys.dont_write_bytecode = True

PRIMARY_BOT_NAME = (os.environ.get("ORCA_PRIMARY_BOT_NAME") or "parasite").strip() or "parasite"
DEFAULT_BOT_NAME = (os.environ.get("ORCA_DEFAULT_BOT_NAME") or "agent 开发").strip() or "agent 开发"
DEFAULT_BOT_PRIORITY: tuple[str, ...] = (PRIMARY_BOT_NAME, DEFAULT_BOT_NAME)
ISOLATED_TARGET_ID = "isolated:dedicated"
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
SELECTOR_PREFIXES = ("id:", "identity:", "folder:", "name:", "branch:", "path:", "issue:")

CliRunner = Callable[[List[str], float], Dict[str, Any]]


def resolve_orca_cli_executable() -> str:
    """Resolve the local Orca CLI executable, preferring native orca.exe on Windows."""
    env_cmd = os.environ.get("ORCA_CLI_COMMAND", "").strip()
    if env_cmd:
        return env_cmd
    if sys.platform == "win32":
        exe = shutil.which("orca.exe")
        if exe:
            return exe
    return shutil.which("orca") or "orca"


def normalize_worktree_selector(worktree_id: str, *, bot_name: str = "") -> str:
    """Build a canonical Orca `--worktree <selector>` string from worktreeId/bot_name."""
    wt = str(worktree_id or "").strip()
    if wt:
        if wt.startswith(SELECTOR_PREFIXES):
            return wt
        if "::" in wt:
            return f"id:{wt}"
        return wt
    bn = str(bot_name or "").strip()
    return f"name:{bn}" if bn else ""


def build_orca_focus_plan(target: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Build the official Orca CLI focus/switch plan for a given target Bot or Workspace Session.

    Empirically verified official Orca CLI paths on this host:
      - Bot targets (`kind == "bot"`): `orca bot chats open <session_id> --bot <bot_name> --focus`
        switches Orca's active workspace/tab directly to that Bot's Home Chat (since bot homes are
        `folder:<id>` workspaces which `orca worktree activate` does not support yet).
      - Non-folder Git worktree sessions: `orca worktree activate --worktree <selector>` activates
        the exact worktree in Orca.
      - Non-bot `folder:<id>` workspaces or targets missing CLI identifiers: falls back to
        `orca window focus main` + Win32 foreground activation and records the exact CLI limitation.
    """
    t = dict(target or {})
    tid = str(t.get("id") or "").strip()
    kind = str(t.get("kind") or "").strip()
    bot_name = str(t.get("bot_name") or "").strip()
    session_id = _clean_uuid(t.get("session_id") or "")
    worktree_id = str(t.get("worktree_id") or "").strip()
    selector = str(t.get("worktree_selector") or "").strip() or normalize_worktree_selector(
        worktree_id, bot_name=bot_name
    )
    workspace = str(t.get("workspace") or bot_name or t.get("short_name") or "").strip()

    if kind == "bot" and bot_name and session_id:
        return {
            "strategy": "bot_chat_open",
            "cli_args": ["bot", "chats", "open", session_id, "--bot", bot_name, "--focus"],
            "supported_by_cli": True,
            "limitation": "",
            "target_id": tid or f"bot:{bot_name}",
            "kind": kind,
            "bot_name": bot_name,
            "session_id": session_id,
            "worktree_id": worktree_id,
            "worktree_selector": selector,
            "workspace": workspace,
        }

    if worktree_id and not worktree_id.startswith("folder:"):
        wt_sel = selector or normalize_worktree_selector(worktree_id)
        return {
            "strategy": "worktree_activate",
            "cli_args": ["worktree", "activate", "--worktree", wt_sel],
            "supported_by_cli": True,
            "limitation": "",
            "target_id": tid,
            "kind": kind or "session",
            "bot_name": bot_name,
            "session_id": session_id,
            "worktree_id": worktree_id,
            "worktree_selector": wt_sel,
            "workspace": workspace,
        }

    limitation = (
        "folder_worktree_activate_unsupported_by_cli"
        if worktree_id.startswith("folder:")
        else ("missing_bot_session_id" if kind == "bot" else "missing_worktree_selector")
    )
    return {
        "strategy": "window_focus_only",
        "cli_args": ["window", "focus", "main"],
        "supported_by_cli": False,
        "limitation": limitation,
        "target_id": tid,
        "kind": kind,
        "bot_name": bot_name,
        "session_id": session_id,
        "worktree_id": worktree_id,
        "worktree_selector": selector,
        "workspace": workspace,
    }


def local_orca_target_config_path() -> Optional[Path]:
    root = os.environ.get("LOCALAPPDATA")
    return Path(root) / "Orca Voice Companion" / "orca-target.json" if root else None


def _creation_flags() -> int:
    if sys.platform == "win32":
        return getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return 0


def default_orca_cli_runner(args: List[str], timeout: float = 12.0) -> Dict[str, Any]:
    """Execute a local `orca ... --environment local --json` command and return its `result`."""
    cmd = [resolve_orca_cli_executable(), *args, "--environment", "local", "--json"]
    clean_env = {
        k: v
        for k, v in os.environ.items()
        if k.upper() not in {"ORCA_PAIRING_CODE", "ORCA_ENVIRONMENT"}
    }
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=clean_env,
            creationflags=_creation_flags(),
        )
    except FileNotFoundError as exc:
        raise RuntimeError("未找到本机 orca CLI 命令") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"orca {' '.join(args)} 查询超时") from exc

    raw = (proc.stdout or "").strip()
    if not raw:
        err = (proc.stderr or "").strip() or f"exit={proc.returncode}"
        raise RuntimeError(f"orca {' '.join(args)} 返回为空（{err}）")

    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise RuntimeError(f"orca {' '.join(args)} 输出非有效 JSON") from exc

    if not isinstance(parsed, dict) or parsed.get("ok") is not True:
        err_obj = parsed.get("error") if isinstance(parsed, dict) else None
        if isinstance(err_obj, dict):
            msg = str(err_obj.get("message") or err_obj.get("code") or err_obj)
        else:
            msg = str(err_obj or (proc.stderr or "").strip() or f"exit={proc.returncode}")
        raise RuntimeError(f"orca {' '.join(args)} 失败：{msg}")

    result = parsed.get("result")
    return result if isinstance(result, dict) else {}


def _clean_uuid(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    val = raw.strip()
    if val.startswith("orca_session_id:"):
        val = val[len("orca_session_id:") :]
    return val.lower() if UUID_RE.fullmatch(val) else ""


def _truncate(text: str, limit: int = 28) -> str:
    s = re.sub(r"\s+", " ", (text or "").strip())
    if len(s) <= limit:
        return s
    return s[: max(1, limit - 1)].rstrip() + "…"


class OrcaTargetManager:
    """Thread-safe discovery, selection, and persistence for Orca Bot / Session targets."""

    def __init__(
        self,
        *,
        get_isolated_info: Callable[[], Dict[str, str]],
        config_path: Optional[Path] = None,
        cli_runner: Optional[CliRunner] = None,
        auto_discover: bool = False,
        async_prefetch: bool = False,
        on_prefetched: Optional[Callable[[Dict[str, Any]], None]] = None,
        default_bot_name: str = DEFAULT_BOT_NAME,
        preferred_bot_names: Optional[Sequence[str]] = None,
    ):
        self._lock = threading.RLock()
        self._get_isolated_info = get_isolated_info
        self.config_path = Path(config_path) if config_path is not None else None
        self._cli_runner: CliRunner = cli_runner or default_orca_cli_runner
        self._auto_discover = bool(auto_discover)
        self._async_prefetch = bool(async_prefetch)
        self._on_prefetched = on_prefetched
        self.default_bot_name = (default_bot_name or DEFAULT_BOT_NAME).strip()
        if preferred_bot_names is not None:
            cleaned_pref = tuple(str(n).strip() for n in preferred_bot_names if str(n).strip())
            self.preferred_bot_names: tuple[str, ...] = cleaned_pref or (self.default_bot_name,)
        elif self.default_bot_name == DEFAULT_BOT_NAME:
            self.preferred_bot_names = DEFAULT_BOT_PRIORITY
        else:
            self.preferred_bot_names = (self.default_bot_name,)

        self.discovery_ok: bool = False
        self.discovery_error: str = ""
        self.refreshed_at: float = 0.0
        self.prefetched: bool = False
        self.prefetch_in_progress: bool = False
        self.prefetch_ms: Optional[float] = None
        self._prefetch_done = threading.Event()
        self._has_persisted_choice: bool = False

        isolated = self._build_isolated_target()
        self.targets: List[Dict[str, Any]] = [isolated]
        self.active_target: Dict[str, Any] = dict(isolated)

        self._load_persisted()
        if self._auto_discover:
            if self._async_prefetch:
                self.start_background_prefetch(auto_bind_default=not self._has_persisted_choice)
            else:
                t0 = time.perf_counter()
                self.refresh(auto_bind_default=not self._has_persisted_choice)
                with self._lock:
                    self.prefetched = True
                    self.prefetch_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                self._prefetch_done.set()
        else:
            self._prefetch_done.set()

    def start_background_prefetch(
        self,
        *,
        auto_bind_default: Optional[bool] = None,
        on_done: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> None:
        """Prefetch Orca targets, session_ids & worktree selectors in a daemon thread without blocking startup."""
        with self._lock:
            if self.prefetch_in_progress:
                return
            self.prefetch_in_progress = True
            self._prefetch_done.clear()
            bind_flag = (not self._has_persisted_choice) if auto_bind_default is None else bool(auto_bind_default)
            cb = on_done or self._on_prefetched

        def _worker() -> None:
            t0 = time.perf_counter()
            snap: Optional[Dict[str, Any]] = None
            try:
                snap = self.refresh(auto_bind_default=bind_flag)
            finally:
                elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                with self._lock:
                    self.prefetch_in_progress = False
                    self.prefetched = True
                    self.prefetch_ms = elapsed_ms
                self._prefetch_done.set()
                if cb is not None:
                    try:
                        cb(snap if snap is not None else self.snapshot())
                    except Exception:
                        pass

        threading.Thread(target=_worker, name="orca-target-prefetch", daemon=True).start()

    def wait_prefetch(self, timeout: float = 3.0) -> bool:
        """Wait up to `timeout` seconds for any in-flight startup prefetch to finish."""
        return bool(self._prefetch_done.wait(timeout=max(0.0, float(timeout))))

    def _enrich_target_focus_fields(self, target: Dict[str, Any]) -> Dict[str, Any]:
        t = dict(target)
        wt = str(t.get("worktree_id") or "").strip()
        bn = str(t.get("bot_name") or "").strip()
        t["worktree_selector"] = str(t.get("worktree_selector") or "").strip() or normalize_worktree_selector(
            wt, bot_name=bn
        )
        plan = build_orca_focus_plan(t)
        t["focus_strategy"] = plan["strategy"]
        return t

    def _bot_priority_rank(self, bot_name: str) -> int:
        b = (bot_name or "").strip()
        if not b:
            return len(self.preferred_bot_names)
        for idx, pref in enumerate(self.preferred_bot_names):
            if b == pref:
                return idx
        b_low = b.lower()
        for idx, pref in enumerate(self.preferred_bot_names):
            if pref.isascii() and b_low == pref.lower():
                return idx
        return len(self.preferred_bot_names)

    def _build_isolated_target(self) -> Dict[str, Any]:
        info = self._get_isolated_info() or {}
        cid = _clean_uuid(info.get("chat_id") or "")
        wt = str(info.get("worktree_id") or "")
        return self._enrich_target_focus_fields(
            {
                "id": ISOLATED_TARGET_ID,
                "kind": "isolated",
                "name": "隔离纯聊会话（TEST · 禁工具）",
                "short_name": "隔离纯聊",
                "bot_name": "",
                "session_id": cid,
                "worktree_id": wt,
                "workspace": "Orca-Voice-Relay-TEST",
                "agent": "codex",
                "state": "idle",
                "command_mode": False,
                "is_default_bot": False,
                "updated_at": 0,
                "available": bool(cid),
            }
        )

    def _load_persisted(self) -> None:
        if self.config_path is None or not self.config_path.is_file():
            return
        try:
            data = json.loads(self.config_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(data, dict):
            return

        tid = str(data.get("target_id") or "").strip()
        kind = str(data.get("kind") or "").strip()
        if tid == ISOLATED_TARGET_ID or kind == "isolated":
            self.active_target = self._build_isolated_target()
            self._has_persisted_choice = True
            return

        if kind not in ("bot", "session"):
            return
        sid = _clean_uuid(data.get("session_id") or "")
        bot_name = str(data.get("bot_name") or "").strip() if kind == "bot" else ""
        if kind == "bot" and not bot_name:
            return
        if kind == "session" and not sid:
            return

        short_name = str(data.get("short_name") or bot_name or "Orca 会话").strip()[:48]
        name = str(data.get("name") or (f"{bot_name}（Bot Home）" if kind == "bot" else short_name)).strip()[:96]
        restored = self._enrich_target_focus_fields(
            {
                "id": tid or (f"bot:{bot_name}" if kind == "bot" else f"session:{sid}"),
                "kind": kind,
                "name": name,
                "short_name": short_name,
                "bot_name": bot_name,
                "session_id": sid,
                "worktree_id": str(data.get("worktree_id") or "").strip(),
                "worktree_selector": str(data.get("worktree_selector") or "").strip(),
                "workspace": str(data.get("workspace") or bot_name).strip(),
                "agent": str(data.get("agent") or "").strip(),
                "state": "unknown",
                "command_mode": True,
                "is_default_bot": (kind == "bot" and self._bot_priority_rank(bot_name) < len(self.preferred_bot_names)),
                "updated_at": 0,
                "available": bool(sid),
            }
        )
        self.active_target = restored
        self._has_persisted_choice = True
        if not any(t["id"] == restored["id"] for t in self.targets):
            self.targets.insert(0, dict(restored))

    def _save_persisted_locked(self) -> None:
        if self.config_path is None:
            return
        t = self.active_target
        payload = {
            "target_id": t["id"],
            "kind": t["kind"],
            "bot_name": t.get("bot_name", ""),
            "session_id": t.get("session_id", ""),
            "worktree_id": t.get("worktree_id", ""),
            "worktree_selector": t.get("worktree_selector", ""),
            "focus_strategy": t.get("focus_strategy", ""),
            "workspace": t.get("workspace", ""),
            "agent": t.get("agent", ""),
            "name": t.get("name", ""),
            "short_name": t.get("short_name", ""),
            "command_mode": bool(t.get("command_mode", False)),
            "saved_at": round(time.time(), 3),
        }
        try:
            self.config_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.config_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            tmp.replace(self.config_path)
        except OSError:
            pass

    def _resolve_bot_home_chat_id(self, bot_name: str, timeout: float = 10.0) -> Optional[Dict[str, Any]]:
        """Query `orca bot chats --bot <name> --json` and pick the active open Home Chat."""
        try:
            res = self._cli_runner(["bot", "chats", "--bot", bot_name], timeout)
        except Exception:
            return None
        chats = res.get("chats")
        if not isinstance(chats, list):
            return None
        # Prefer open home chat, then any open chat, then newest chat
        open_chats = [c for c in chats if isinstance(c, dict) and not c.get("closed")]
        home_open = [c for c in open_chats if c.get("home") is True]
        chosen = (home_open or open_chats or [c for c in chats if isinstance(c, dict)])
        if not chosen:
            return None
        best = max(chosen, key=lambda c: int(c.get("lastActivityAt") or 0))
        cid = _clean_uuid(best.get("id") or "")
        if not cid:
            return None
        return {
            "session_id": cid,
            "title": str(best.get("title") or "Home"),
            "updated_at": int(best.get("lastActivityAt") or 0),
        }

    def refresh(self, *, auto_bind_default: bool = False) -> Dict[str, Any]:
        """Run read-only Orca CLI discovery and update available targets + active binding."""
        isolated = self._build_isolated_target()
        errors: List[str] = []
        bots_raw: List[Dict[str, Any]] = []
        agents_raw: List[Dict[str, Any]] = []

        try:
            bot_res = self._cli_runner(["bot", "list"], 10.0)
            if isinstance(bot_res.get("bots"), list):
                bots_raw = [b for b in bot_res["bots"] if isinstance(b, dict)]
        except Exception as exc:
            errors.append(str(exc))

        try:
            agent_res = self._cli_runner(["agent", "list"], 10.0)
            if isinstance(agent_res.get("agents"), list):
                agents_raw = [a for a in agent_res["agents"] if isinstance(a, dict)]
        except Exception as exc:
            errors.append(str(exc))

        if errors and not bots_raw and not agents_raw:
            with self._lock:
                self.discovery_ok = False
                self.discovery_error = "；".join(errors)
                self.refreshed_at = round(time.time(), 3)
                # Refresh isolated session_id in case it rotated
                updated_targets = [
                    isolated if t["id"] == ISOLATED_TARGET_ID else t for t in self.targets
                ]
                if not any(t["id"] == ISOLATED_TARGET_ID for t in updated_targets):
                    updated_targets.append(isolated)
                self.targets = updated_targets
                if self.active_target["id"] == ISOLATED_TARGET_ID:
                    self.active_target = dict(isolated)
                return self.snapshot()

        # Index local chat sessions from `orca agent list`
        local_chats: List[Dict[str, Any]] = []
        by_session_id: Dict[str, Dict[str, Any]] = {}
        by_workspace: Dict[str, List[Dict[str, Any]]] = {}
        for a in agents_raw:
            if a.get("kind") != "chat":
                continue
            host_id = a.get("hostId")
            if host_id not in (None, "", "local"):
                continue
            sid = _clean_uuid(a.get("orcaSessionId") or "")
            if not sid:
                continue
            local_chats.append(a)
            by_session_id[sid] = a
            ws = str(a.get("workspace") or "").strip()
            if ws:
                by_workspace.setdefault(ws, []).append(a)

        bot_names_set = {str(b.get("name") or "").strip() for b in bots_raw if b.get("name")}
        with self._lock:
            current_active_id = self.active_target.get("id", "")
            current_active_bot = (
                self.active_target.get("bot_name", "")
                if self.active_target.get("kind") == "bot"
                else ""
            )

        bot_targets: List[Dict[str, Any]] = []
        used_session_ids: set[str] = set()

        for b in bots_raw:
            bname = str(b.get("name") or "").strip()
            if not bname:
                continue
            priority_rank = self._bot_priority_rank(bname)
            is_preferred = priority_rank < len(self.preferred_bot_names)
            ws_chats = by_workspace.get(bname, [])
            resolved_sid = ""
            resolved_state = "unknown"
            resolved_wt = ""
            resolved_agent = str(b.get("agent") or "")
            resolved_updated = 0

            # Always resolve exact Home Chat via `bot chats` for preferred default bots
            # ("parasite" -> "agent 开发"), currently selected bot, or bots missing from `agent list`.
            need_home_lookup = is_preferred or (bname == current_active_bot) or (len(ws_chats) == 0)
            home_info = self._resolve_bot_home_chat_id(bname) if need_home_lookup else None
            if home_info and home_info.get("session_id"):
                resolved_sid = home_info["session_id"]
                resolved_updated = int(home_info.get("updated_at") or 0)
                matched = by_session_id.get(resolved_sid)
                if matched:
                    resolved_state = str(matched.get("state") or "done")
                    resolved_wt = str(matched.get("worktreeId") or "")
                    resolved_agent = str(matched.get("agent") or resolved_agent)
                    resolved_updated = max(resolved_updated, int(matched.get("updatedAt") or 0))
            elif ws_chats:
                # Pick matching Home / bot-titled chat or most recently updated chat
                preferred = [
                    c for c in ws_chats if str(c.get("title") or "").strip() in (bname, "Home")
                ]
                best = max(preferred or ws_chats, key=lambda c: int(c.get("updatedAt") or 0))
                resolved_sid = _clean_uuid(best.get("orcaSessionId") or "")
                resolved_state = str(best.get("state") or "done")
                resolved_wt = str(best.get("worktreeId") or "")
                resolved_agent = str(best.get("agent") or resolved_agent)
                resolved_updated = int(best.get("updatedAt") or 0)

            if resolved_sid:
                used_session_ids.add(resolved_sid)

            paused_suffix = " · 已暂停" if b.get("paused") else ""
            bot_targets.append(
                self._enrich_target_focus_fields(
                    {
                        "id": f"bot:{bname}",
                        "kind": "bot",
                        "name": f"{bname}（Bot Home{paused_suffix}）",
                        "short_name": bname,
                        "bot_name": bname,
                        "session_id": resolved_sid,
                        "worktree_id": resolved_wt,
                        "workspace": bname,
                        "agent": resolved_agent,
                        "state": resolved_state,
                        "command_mode": True,
                        "is_default_bot": False,
                        "priority_rank": priority_rank,
                        "updated_at": resolved_updated,
                        "available": bool(resolved_sid),
                    }
                )
            )

        # Sort bots: preferred priority order ("parasite" > "agent 开发") first, then most recently active
        bot_targets.sort(
            key=lambda item: (
                int(item.get("priority_rank", len(self.preferred_bot_names))),
                0 if item["available"] else 1,
                -int(item.get("updated_at") or 0),
                item["short_name"],
            )
        )

        # Pick the highest-priority available preferred bot as the automatic default
        auto_default_bot: Optional[Dict[str, Any]] = None
        for cand in bot_targets:
            if int(cand.get("priority_rank", len(self.preferred_bot_names))) < len(self.preferred_bot_names) and cand["available"]:
                auto_default_bot = cand
                cand["is_default_bot"] = True
                break
        for cand in bot_targets:
            cand.pop("priority_rank", None)

        # Active non-bot workspace chat sessions (skip temporary voice-relay test worktrees)
        iso_sid = isolated.get("session_id", "")
        session_targets: List[Dict[str, Any]] = []
        for a in local_chats:
            sid = _clean_uuid(a.get("orcaSessionId") or "")
            if not sid or sid in used_session_ids or sid == iso_sid:
                continue
            ws = str(a.get("workspace") or "").strip()
            wt = str(a.get("worktreeId") or "").strip()
            if ws in bot_names_set:
                continue
            if "Orca-Voice-Relay-TEST" in ws or "Orca-Voice-Relay-TEST" in wt or "Orca-Voice-TEST-" in ws:
                continue
            title = str(a.get("title") or "").strip()
            short_ws = _truncate(ws or "工作区", 18)
            short_title = _truncate(title, 26)
            display = f"{short_ws} · {short_title}" if (short_title and short_title != short_ws) else short_ws
            session_targets.append(
                self._enrich_target_focus_fields(
                    {
                        "id": f"session:{sid}",
                        "kind": "session",
                        "name": display,
                        "short_name": short_ws,
                        "bot_name": "",
                        "session_id": sid,
                        "worktree_id": wt,
                        "workspace": ws,
                        "agent": str(a.get("agent") or ""),
                        "state": str(a.get("state") or "done"),
                        "command_mode": True,
                        "is_default_bot": False,
                        "updated_at": int(a.get("updatedAt") or 0),
                        "available": True,
                    }
                )
            )

        session_targets.sort(key=lambda item: (-int(item.get("updated_at") or 0), item["name"]))
        session_targets = session_targets[:15]

        combined: List[Dict[str, Any]] = [*bot_targets, *session_targets, isolated]
        by_id = {t["id"]: t for t in combined}

        with self._lock:
            self.targets = combined
            self.discovery_ok = len(errors) == 0
            self.discovery_error = "；".join(errors)
            self.refreshed_at = round(time.time(), 3)

            should_auto_bind = auto_bind_default or (
                self._auto_discover
                and not self._has_persisted_choice
                and self.active_target.get("id") == ISOLATED_TARGET_ID
            )
            if should_auto_bind and auto_default_bot is not None and auto_default_bot["available"]:
                self.active_target = dict(auto_default_bot)
            elif self.active_target.get("id") in by_id:
                self.active_target = dict(by_id[self.active_target["id"]])
            elif self.active_target.get("id") == ISOLATED_TARGET_ID:
                self.active_target = dict(isolated)
            else:
                # Keep persisted custom target visible even if temporarily offline/not in top 15
                preserved = dict(self.active_target)
                preserved["available"] = bool(preserved.get("session_id"))
                self.active_target = preserved
                self.targets.insert(0, dict(preserved))

            return self.snapshot()

    def select_target(self, target_id: str) -> Dict[str, Any]:
        """Switch active Orca target and persist choice (no real message is sent)."""
        tid = (target_id or "").strip()
        if not tid:
            raise ValueError("target_id 不能为空")

        if tid == ISOLATED_TARGET_ID:
            isolated = self._build_isolated_target()
            with self._lock:
                self.active_target = dict(isolated)
                self._has_persisted_choice = True
                if not any(t["id"] == ISOLATED_TARGET_ID for t in self.targets):
                    self.targets.append(dict(isolated))
                self._save_persisted_locked()
                return self.snapshot()

        with self._lock:
            found = next((dict(t) for t in self.targets if t["id"] == tid), None)

        if found is None and tid.startswith(("bot:", "session:")):
            self.refresh(auto_bind_default=False)
            with self._lock:
                found = next((dict(t) for t in self.targets if t["id"] == tid), None)

        if found is None:
            raise ValueError(f"未找到目标会话「{tid}」，请先点击刷新列表后重试。")

        # For Bot targets, verify fresh Home Chat ID via `orca bot chats --bot <name>`
        if found["kind"] == "bot" and found.get("bot_name"):
            home_info = self._resolve_bot_home_chat_id(found["bot_name"])
            if home_info and home_info.get("session_id"):
                found["session_id"] = home_info["session_id"]
                found["available"] = True
                found["updated_at"] = max(
                    int(found.get("updated_at") or 0), int(home_info.get("updated_at") or 0)
                )

        if not _clean_uuid(found.get("session_id") or ""):
            raise ValueError(f"目标「{found.get('short_name') or tid}」暂无可用 Chat 会话 ID。")

        found = self._enrich_target_focus_fields(found)
        with self._lock:
            self.active_target = dict(found)
            self._has_persisted_choice = True
            self.targets = [dict(found) if t["id"] == found["id"] else t for t in self.targets]
            self._save_persisted_locked()
            return self.snapshot()

    def get_active_target(self) -> Dict[str, Any]:
        with self._lock:
            if self.active_target.get("id") == ISOLATED_TARGET_ID:
                self.active_target = self._build_isolated_target()
            return dict(self.active_target)

    def is_command_mode(self) -> bool:
        with self._lock:
            return bool(self.active_target.get("command_mode", False))

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            if self.active_target.get("id") == ISOLATED_TARGET_ID:
                iso = self._build_isolated_target()
                self.active_target = dict(iso)
                self.targets = [
                    dict(iso) if t["id"] == ISOLATED_TARGET_ID else t for t in self.targets
                ]
            active_t = dict(self.active_target)
            return {
                "orca_target": active_t,
                "orca_targets": [dict(t) for t in self.targets],
                "orca_command_mode": bool(active_t.get("command_mode", False)),
                "orca_targets_discovery_ok": self.discovery_ok,
                "orca_targets_error": self.discovery_error,
                "orca_targets_refreshed_at": self.refreshed_at,
                "orca_targets_prefetched": self.prefetched,
                "orca_targets_prefetch_in_progress": self.prefetch_in_progress,
                "orca_targets_prefetch_ms": self.prefetch_ms,
                "orca_target_cache_ready": bool(
                    _clean_uuid(active_t.get("session_id") or "")
                    and (active_t.get("worktree_selector") or active_t.get("bot_name"))
                ),
                "primary_bot_name": self.preferred_bot_names[0],
                "default_bot_name": self.default_bot_name,
                "preferred_bot_names": list(self.preferred_bot_names),
            }
