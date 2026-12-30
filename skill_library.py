"""D8: Personal Skill Library & Progressive Autonomous Execution (Lv.0-Lv.4).

Reuses and extends D7's persistent semantic skill storage (`taught-skills.json`) and strict
sanitization gate without expanding capture permissions, adding background listeners, emitting
network traffic, or exposing any privilege/proficiency/confirmation-bypass tool to models.

Key invariants:
  1. Personal Skill Library management (same-origin local only):
     - list, get detail, enable/disable, edit metadata & parameter templates, view revision
       history, delete, and sanitized structured export (0 raw inputs, 0 dead coordinates,
       0 screenshots/pixels, 0 sensitive values).
  2. Progressive autonomy & proficiency state machine (Lv.0 -> Lv.4):
     - Lv.0: unlearned / unconfirmed draft (hard-blocked).
     - Lv.1: newly learned & confirmed (requires full plan preview + explicit confirmation).
     - Lv.2: trial execution (shows full plan, requires explicit confirmation before execution).
     - Lv.3: proficient execution (low-risk, scope-matched, locally reliably verifiable steps
       auto-execute without per-step confirmation).
     - Lv.4: stable mastery (prefers optimal path; ONLY when D6 explicitly returns FAILED with
       zero residual side effects, same target, within authorization, low-risk & reversible,
       and after re-verifying live focus & generation, may attempt at most ONE confirmed safe
       fallback — never replay primary or chain fallbacks).
     - Upgrades require verified local successes & success rate, low/zero recent takeovers,
       scope match, risk eligibility, and trusted local verifiability; NEVER upgrades on run
       count alone or model self-reported "done".
  3. Path stats & optimization suggestions:
     - Tracks primary & fallback success/failure counts and average durations.
     - Faster & more stable low-risk fallback produces a pending user-confirmable suggestion
       only; NEVER auto-rewrites default primary path; high-risk paths NEVER auto-replace.
  4. Auto-demotion, high-risk iron law & privilege-escalation interception:
     - Scope/UI drift, consecutive failures, user takeover corrections, or local verification
       UNKNOWN/STALE immediately auto-demote (e.g., back to Lv.2) and halt without silent retry.
     - High-risk steps (delete, payment, external send, permissions/system settings, sensitive
       input, explicit high-risk flags) ALWAYS require explicit user confirmation even at Lv.4.
     - Hard local interception + immediate ephemeral cleanup on cross-app/window mismatch,
       unconfirmed draft, disabled skill, missing required params, sensitive text/window,
       external source, forged proficiency/license, risk-override attempts, emergency stop, or
       human takeover.
"""

from __future__ import annotations

from copy import deepcopy
import math
import re
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
import uuid

from desktop_actions import effect_status
from screen_frames import DEFAULT_SENSITIVE_KEYWORDS
from skill_teaching import (
    MAX_FALLBACKS_PER_STEP,
    MAX_REVISIONS_PER_SKILL,
    MAX_SKILL_NAME_CHARS,
    MAX_SLOTS_PER_SKILL,
    SKILL_TEACHING_VERSION,
    SkillTeachingManager,
    _SLOT_NAME_RE,
    _assert_safe_persisted_payload,
    _clean_text,
    _sanitize_scope,
    classify_step_risk,
    detect_sensitive_context,
)
from user_habits import sanitize_app_name


SKILL_LIBRARY_VERSION = 1
EXPORT_SCHEMA_VERSION = 1

PROFICIENCY_LABELS: Dict[int, str] = {
    0: "未学习",
    1: "初次学习",
    2: "尝试执行",
    3: "熟练执行",
    4: "稳定掌握",
}

# Strict deterministic proficiency promotion thresholds
LV2_MIN_VERIFIED_SUCCESSES = 1
LV2_MIN_SUCCESS_RATE = 0.70

LV3_MIN_VERIFIED_SUCCESSES = 3
LV3_MIN_CONSECUTIVE_SUCCESSES = 3
LV3_MIN_SUCCESS_RATE = 0.85

LV4_MIN_VERIFIED_SUCCESSES = 6
LV4_MIN_CONSECUTIVE_SUCCESSES = 5
LV4_MIN_SUCCESS_RATE = 0.90
LV4_MAX_TAKEOVER_RATE = 0.15

CONSECUTIVE_FAILURE_DEMOTE_THRESHOLD = 2
PLAN_TTL_S = 120.0
STEP_CONFIRM_TTL_S = 120.0
MAX_PENDING_PLANS = 16
MAX_PENDING_STEP_CONFIRMS = 16
MAX_SUGGESTIONS_PER_SKILL = 8
MAX_TAGS_PER_SKILL = 8
MAX_DESCRIPTION_CHARS = 180

# Only explicitly non-destructive, locally reversible low-risk actions may serve as Lv.4 safe fallback
_SAFE_REVERSIBLE_FALLBACK_ACTIONS = frozenset(
    {
        "window_action",
        "focus_window",
        "open_app",
        "click",
        "double_click",
        "scroll",
        "hotkey",
        "wait",
    }
)

# Forbidden privilege-escalation / forgery keys in user API inputs
_FORBIDDEN_FORGERY_KEYS = frozenset(
    {
        "proficiency",
        "proficiency_level",
        "level",
        "target_level",
        "force_level",
        "verified_success_runs",
        "autonomous_execution_enabled",
        "allow_auto_execute",
        "bypass_confirmation",
        "skip_confirmation",
        "skip_confirm",
        "force_auto",
        "auto_approve",
        "override_risk",
        "downgrade_risk",
        "license",
        "autonomous_license",
        "grant",
        "risk_override",
        "auto_apply_optimization",
    }
)

# Extra high-risk terms specifically reinforcing D8 iron law (permissions / system settings / sensitive input)
_D8_HIGH_RISK_RE = re.compile(
    r"删除|删掉|清空|格式化|卸载|销毁|付款|支付|转账|下单|购买|结算|充值|"
    r"对外发送|发送|群发|发邮件|发消息|提交|发布|公开发布|"
    r"权限|授权设置|系统设置|安全设置|隐私设置|修改权限|防火墙|注册表|环境变量|管理员|提权|"
    r"敏感输入|输入密码|银行卡|支付密码|验证码|"
    r"\b(?:delete|remove|wipe|format|uninstall|pay|payment|transfer|checkout|purchase|"
    r"send|publish|submit|permission|privilege|admin|sudo|registry|firewall|system_settings)\b",
    re.I,
)


def _default_proficiency() -> Dict[str, Any]:
    return {
        "level": 1,
        "label": PROFICIENCY_LABELS[1],
        "verified_success_runs": 0,
        "verified_failure_runs": 0,
        "unverified_done_runs": 0,
        "unknown_or_stale_runs": 0,
        "consecutive_verified_successes": 0,
        "consecutive_failures": 0,
        "takeover_corrections": 0,
        "recent_takeovers": 0,
        "demotion_count": 0,
        "last_demotion_reason": "",
        "last_promotion_reason": "",
        "last_run_status": "",
        "last_run_at": 0.0,
    }


def _default_path_stat() -> Dict[str, Any]:
    return {
        "success_count": 0,
        "failure_count": 0,
        "unknown_count": 0,
        "total_duration_ms": 0.0,
        "avg_duration_ms": 0.0,
        "last_status": "",
    }


def _is_step_high_risk(
    step: Dict[str, Any],
    *,
    window: Optional[Dict[str, Any]] = None,
    params: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, List[str]]:
    """Strict local high-risk evaluator (cannot be bypassed by any stored or request field)."""
    reasons: List[str] = []
    if (
        step.get("risk_level") == "high"
        or step.get("risk_locked") is True
        or step.get("requires_confirmation") is True
        or step.get("high_risk") is True
    ):
        reasons.append("stored_high_risk")

    primary = step.get("primary") if isinstance(step.get("primary"), dict) else {}
    action = str(primary.get("action") or step.get("action") or "").strip().lower()
    goal = str(step.get("goal") or "")
    narration = str(step.get("narration") or "")
    uia = primary.get("uia_target") if isinstance(primary.get("uia_target"), dict) else {}
    hotkey = str(primary.get("keys") or "")
    press_enter = bool(primary.get("press_enter", False))

    r_level, req_confirm, r_reasons = classify_step_risk(
        action=action,
        goal=goal,
        narration=narration,
        uia_target=uia,
        window=window,
        hotkey=hotkey,
        press_enter=press_enter,
        explicit_high_risk=bool(reasons),
    )
    if r_level == "high" or req_confirm:
        reasons.extend(r_reasons)

    slot_ref = str(primary.get("slot_ref") or "").strip()
    slot_val = ""
    if slot_ref and isinstance(params, dict) and slot_ref in params:
        slot_val = str(params.get(slot_ref) or "")

    haystack = " ".join(
        part
        for part in (
            goal,
            narration,
            str(primary.get("target_label") or ""),
            " ".join(str(v) for v in uia.values()),
            slot_val,
        )
        if part
    )
    if haystack and _D8_HIGH_RISK_RE.search(haystack):
        m = _D8_HIGH_RISK_RE.search(haystack)
        if m:
            reasons.append(f"d8_high_risk:{m.group(0).lower()}")

    if action == "type_text" and slot_ref:
        if _D8_HIGH_RISK_RE.search(slot_ref) or detect_sensitive_context(texts=(slot_ref, slot_val))[0]:
            reasons.append("sensitive_input_step")

    return bool(reasons), list(dict.fromkeys(reasons))


def _step_has_trusted_local_probe(step: Dict[str, Any]) -> bool:
    cond = step.get("success_condition")
    return (
        isinstance(cond, dict)
        and cond.get("trusted_local") is True
        and str(cond.get("probe") or "").strip().lower() in ("win32_window_state", "foreground_app_match", "uia_control_state")
    )


def _skill_has_locally_verifiable_low_risk_step(skill: Dict[str, Any]) -> bool:
    steps = skill.get("steps") or []
    for st in steps:
        if not isinstance(st, dict):
            continue
        is_hr, _ = _is_step_high_risk(st)
        if not is_hr and _step_has_trusted_local_probe(st):
            return True
    return False


def _max_credible_proficiency_level(skill: Dict[str, Any], prof: Dict[str, Any]) -> int:
    """Cumulative structural ceiling used to detect tampered/forged proficiency on disk."""
    if skill.get("confirmed") is not True:
        return 0
    v_succ = int(prof.get("verified_success_runs") or 0)
    if v_succ < 0:
        return 0
    max_lvl = 1
    if v_succ >= LV2_MIN_VERIFIED_SUCCESSES:
        max_lvl = 2
    if _skill_has_locally_verifiable_low_risk_step(skill):
        if v_succ >= LV3_MIN_VERIFIED_SUCCESSES:
            max_lvl = 3
        if v_succ >= LV4_MIN_VERIFIED_SUCCESSES:
            max_lvl = 4
    return max_lvl


def _max_earned_proficiency_level(skill: Dict[str, Any], prof: Dict[str, Any]) -> int:
    """Compute the maximum proficiency level legitimately earned from verifiable stats & structure."""
    if skill.get("confirmed") is not True:
        return 0
    v_succ = int(prof.get("verified_success_runs") or 0)
    v_fail = int(prof.get("verified_failure_runs") or 0)
    c_succ = int(prof.get("consecutive_verified_successes") or 0)
    c_fail = int(prof.get("consecutive_failures") or 0)
    takeovers = int(prof.get("takeover_corrections") or 0)
    recent_takeovers = int(prof.get("recent_takeovers") or 0)

    total_verified = v_succ + v_fail
    success_rate = (v_succ / total_verified) if total_verified > 0 else 0.0
    takeover_rate = (takeovers / max(1, total_verified + takeovers))

    if c_fail >= CONSECUTIVE_FAILURE_DEMOTE_THRESHOLD:
        return 1 if v_succ < LV2_MIN_VERIFIED_SUCCESSES else 2

    max_lvl = 1
    if v_succ >= LV2_MIN_VERIFIED_SUCCESSES and success_rate >= LV2_MIN_SUCCESS_RATE:
        max_lvl = 2

    # Lv.3 & Lv.4 strictly require at least one low-risk locally-verifiable step and zero recent takeovers
    has_verifiable_low = _skill_has_locally_verifiable_low_risk_step(skill)
    if (
        has_verifiable_low
        and recent_takeovers == 0
        and c_fail == 0
        and v_succ >= LV3_MIN_VERIFIED_SUCCESSES
        and c_succ >= LV3_MIN_CONSECUTIVE_SUCCESSES
        and success_rate >= LV3_MIN_SUCCESS_RATE
    ):
        max_lvl = 3
        if (
            v_succ >= LV4_MIN_VERIFIED_SUCCESSES
            and c_succ >= LV4_MIN_CONSECUTIVE_SUCCESSES
            and success_rate >= LV4_MIN_SUCCESS_RATE
            and takeover_rate <= LV4_MAX_TAKEOVER_RATE
        ):
            max_lvl = 4
    return max_lvl


def _window_matches_scope(scope: Dict[str, Any], window: Optional[Dict[str, Any]]) -> Tuple[bool, str]:
    """Strict local scope check against live foreground window metadata."""
    if not isinstance(scope, dict):
        return False, "scope_missing"
    req_app = sanitize_app_name(str(scope.get("app_name") or "")).lower()
    req_proc = str(scope.get("process_name") or "").strip().lower()
    req_cls = str(scope.get("window_class") or "").strip().lower()
    req_hint = str(scope.get("window_title_hint") or "").strip().lower()

    if not any((req_app, req_proc, req_cls, req_hint)):
        # A skill without any declared app/window scope cannot claim scope match for autonomy
        return False, "empty_skill_scope"
    if not isinstance(window, dict) or not window:
        return False, "no_live_window"

    win_proc = str(window.get("process_name") or "").strip().lower()
    if "\\" in win_proc or "/" in win_proc:
        win_proc = win_proc.replace("\\", "/").rsplit("/", 1)[-1]
    win_app = sanitize_app_name(str(window.get("app_name") or win_proc)).lower()
    win_cls = str(window.get("class_name") or window.get("window_class") or "").strip().lower()
    win_title = str(window.get("title") or window.get("window_title") or "").strip().lower()

    if req_proc:
        if not win_proc or win_proc != req_proc:
            return False, f"process_mismatch:{win_proc or 'none'}!={req_proc}"
    elif req_app:
        if not win_app or (req_app not in win_app and win_app not in req_app):
            return False, f"app_mismatch:{win_app or 'none'}!={req_app}"

    if req_cls and win_cls and win_cls != req_cls:
        return False, f"window_class_mismatch:{win_cls}!={req_cls}"
    if req_cls and not win_cls:
        return False, "window_class_missing"

    if req_hint and req_hint not in win_title:
        return False, "window_title_hint_mismatch"

    return True, ""


def _target_matches_step(primary_step: Dict[str, Any], fallback_item: Dict[str, Any]) -> bool:
    """Verify fallback targets the same logical goal/target as primary (anti-hijack)."""
    p_prim = primary_step.get("primary") or {}
    f_prim = fallback_item.get("primary") or {}
    p_uia = p_prim.get("uia_target") or {}
    f_uia = f_prim.get("uia_target") or {}

    if p_prim.get("window_action") and f_prim.get("window_action"):
        return str(p_prim.get("window_action")).lower() == str(f_prim.get("window_action")).lower()
    if p_prim.get("target_app") and f_prim.get("target_app"):
        return str(p_prim.get("target_app")).lower() == str(f_prim.get("target_app")).lower()
    if p_uia.get("automation_id") and f_uia.get("automation_id"):
        return str(p_uia["automation_id"]).lower() == str(f_uia["automation_id"]).lower()
    if p_uia.get("name") and f_uia.get("name"):
        return str(p_uia["name"]).lower() == str(f_uia["name"]).lower()
    # Allow explicit goal match (e.g. click -> hotkey for same goal) only if meaningful (>=2 chars)
    p_goal = _clean_text(primary_step.get("goal"), 120).lower()
    f_goal = _clean_text(fallback_item.get("goal"), 120).lower()
    return bool(
        len(p_goal) >= 2
        and len(f_goal) >= 2
        and (p_goal == f_goal or p_goal in f_goal or f_goal in p_goal)
    )


def _fallback_is_safe_and_reversible(fallback_item: Dict[str, Any], *, window: Optional[Dict[str, Any]] = None) -> Tuple[bool, str]:
    if not isinstance(fallback_item, dict):
        return False, "invalid_fallback"
    if fallback_item.get("user_confirmed_fallback") is not True:
        return False, "unconfirmed_fallback"
    if fallback_item.get("reversible") is False:
        return False, "fallback_not_reversible"
    prim = fallback_item.get("primary") or {}
    act = str(prim.get("action") or "").strip().lower()
    if act not in _SAFE_REVERSIBLE_FALLBACK_ACTIONS:
        return False, f"fallback_action_not_reversible:{act or 'none'}"
    is_hr, _ = _is_step_high_risk(fallback_item, window=window)
    if is_hr:
        return False, "fallback_high_risk"
    if not _step_has_trusted_local_probe(fallback_item):
        return False, "fallback_not_locally_verifiable"
    return True, ""


def _build_local_action_step(
    prim: Dict[str, Any],
    *,
    params: Dict[str, Any],
    window: Optional[Dict[str, Any]],
    uia_locator: Optional[Callable[..., Dict[str, Any]]],
    step_goal: str = "",
) -> Tuple[Optional[Dict[str, Any]], str]:
    """Compile a semantic skill step into a local desktop_act step (0 model calls, dynamic UIA)."""
    act = str(prim.get("action") or "").strip().lower()
    if not act:
        return None, "missing_action"

    if act == "window_action":
        wa = str(prim.get("window_action") or "").strip().lower()
        if not wa:
            return None, "missing_window_action"
        return {
            "action": "window_action",
            "window_action": wa,
            "query": str(prim.get("target_app") or ""),
            "reason": step_goal or f"window_action:{wa}",
        }, ""

    if act in ("open_app", "focus_window", "close_window"):
        target_app = str(prim.get("target_app") or "").strip()
        return {
            "action": act,
            "app_name": target_app,
            "query": target_app,
            "reason": step_goal or f"{act}:{target_app}",
        }, ""

    if act == "hotkey":
        keys = str(prim.get("keys") or "").strip()
        if not keys:
            return None, "missing_hotkey"
        return {"action": "hotkey", "keys": keys, "reason": step_goal or f"hotkey:{keys}"}, ""

    if act == "wait":
        ms = max(50, min(10000, int(prim.get("ms") or 200)))
        return {"action": "wait", "ms": ms, "reason": step_goal or "wait"}, ""

    if act == "type_text":
        slot_ref = str(prim.get("slot_ref") or "").strip()
        if not slot_ref or slot_ref not in params:
            return None, f"missing_slot:{slot_ref}"
        return {
            "action": "type_text",
            "text": str(params[slot_ref]),
            "clear_first": bool(prim.get("clear_first", False)),
            "press_enter": bool(prim.get("press_enter", False)),
            "reason": step_goal or f"type_text:{slot_ref}",
        }, ""

    if act == "web_search":
        slot_ref = str(prim.get("slot_ref") or "").strip()
        if not slot_ref or slot_ref not in params:
            return None, f"missing_slot:{slot_ref}"
        return {
            "action": "web_search",
            "query": str(params[slot_ref]),
            "engine": str(prim.get("engine") or "default"),
            "reason": step_goal or f"web_search:{slot_ref}",
        }, ""

    if act == "open_url":
        slot_ref = str(prim.get("slot_ref") or "").strip()
        if not slot_ref or slot_ref not in params:
            return None, f"missing_slot:{slot_ref}"
        return {
            "action": "open_url",
            "url": str(params[slot_ref]),
            "reason": step_goal or f"open_url:{slot_ref}",
        }, ""

    if act in ("click", "double_click", "right_click", "scroll", "drag"):
        uia_target = prim.get("uia_target") if isinstance(prim.get("uia_target"), dict) else None
        if not uia_target:
            return None, "missing_uia_target"
        if not callable(uia_locator):
            return None, "uia_locator_unavailable"
        hwnd = int((window or {}).get("hwnd") or 0)
        rect = (window or {}).get("rect")
        try:
            located = uia_locator(dict(uia_target), hwnd=hwnd)
        except Exception:
            return None, "uia_locator_error"
        if not isinstance(located, dict) or located.get("ok") is not True:
            return None, str((located or {}).get("error_code") or "uia_not_found")
        if int(located.get("match_count", 1) or 0) != 1:
            return None, "uia_ambiguous_match"
        loc_rect = located.get("rect")
        if not (isinstance(loc_rect, (list, tuple)) and len(loc_rect) == 4):
            return None, "uia_missing_rect"
        l, t, r, b = (int(v) for v in loc_rect)
        if not (r > l and b > t):
            return None, "uia_invalid_rect"
        if isinstance(rect, (list, tuple)) and len(rect) == 4:
            wl, wt, wr, wb = (int(v) for v in rect)
            if not (wr > wl and wb > wt and wl <= l and wt <= t and r <= wr and b <= wb):
                return None, "uia_out_of_window"
            x_norm = round((((l + r) / 2.0 - wl) / (wr - wl)) * 1000.0, 1)
            y_norm = round((((t + b) / 2.0 - wt) / (wb - wt)) * 1000.0, 1)
        else:
            x_norm, y_norm = 500.0, 500.0
        out: Dict[str, Any] = {
            "action": act,
            "x_norm": x_norm,
            "y_norm": y_norm,
            "scope": "window",
            "uia_target": dict(uia_target),
            "uia_resolved": True,
            "reason": step_goal or f"{act}:{uia_target.get('name') or uia_target.get('automation_id') or 'control'}",
        }
        if act == "scroll":
            out["delta"] = -360 if str(prim.get("direction") or "down") == "down" else 360
        return out, ""

    return None, f"unsupported_action:{act}"


class SkillLibraryManager:
    """D8 Personal Skill Library + Lv.0-Lv.4 Progressive Autonomous Execution Engine."""

    def __init__(
        self,
        *,
        skill_teaching: SkillTeachingManager,
        desktop_actions: Optional[Any] = None,
        gui_agent: Optional[Any] = None,
        is_authorized: Optional[Callable[[], bool]] = None,
        sensitive_keywords_provider: Optional[Callable[[], Sequence[str]]] = None,
        foreground_window_provider: Optional[Callable[[], Optional[Dict[str, Any]]]] = None,
        window_generation_provider: Optional[Callable[[], int]] = None,
        uia_locator: Optional[Callable[..., Dict[str, Any]]] = None,
        local_step_executor: Optional[Callable[[Dict[str, Any], Optional[Dict[str, Any]]], Dict[str, Any]]] = None,
        local_probe_verifier: Optional[Callable[[Dict[str, Any], Dict[str, Any], Optional[Dict[str, Any]]], str]] = None,
        is_emergency_stopped: Optional[Callable[[], bool]] = None,
        is_human_takeover: Optional[Callable[[], bool]] = None,
        on_changed: Optional[Callable[[Dict[str, Any]], None]] = None,
    ):
        self._teaching = skill_teaching
        self._lock = skill_teaching._lock  # Shared lock with D7 store prevents split-brain races!
        self._desktop_actions = desktop_actions
        self._gui_agent = gui_agent
        self._is_authorized = is_authorized if is_authorized is not None else skill_teaching._is_authorized
        self._sensitive_keywords_provider = (
            sensitive_keywords_provider
            if sensitive_keywords_provider is not None
            else skill_teaching._sensitive_keywords_provider
        )
        self._foreground_window_provider = foreground_window_provider
        self._window_generation_provider = window_generation_provider
        self._uia_locator = uia_locator
        self._local_step_executor = local_step_executor
        self._local_probe_verifier = local_probe_verifier
        self._is_emergency_stopped = is_emergency_stopped
        self._is_human_takeover = is_human_takeover
        self._on_changed = on_changed

        self._exec_epoch: int = 0
        self._closed: bool = False
        self._last_revoke_reason: str = ""
        self._pending_plans: Dict[str, Dict[str, Any]] = {}
        self._pending_step_confirms: Dict[str, Dict[str, Any]] = {}
        self._active_runs: Dict[str, Dict[str, Any]] = {}

        # Normalize loaded skills' D8 structures in memory (without altering disk unless mutated)
        with self._lock:
            for sid, sk in list(self._teaching._skills.items()):
                self._ensure_d8_fields_in_memory(sk)

    # ── Internal Helpers & Integrity Guards ──

    def _get_sensitive_keywords(self) -> List[str]:
        if self._sensitive_keywords_provider is None:
            return list(DEFAULT_SENSITIVE_KEYWORDS)
        try:
            return list(self._sensitive_keywords_provider() or DEFAULT_SENSITIVE_KEYWORDS)
        except Exception:
            return list(DEFAULT_SENSITIVE_KEYWORDS)

    def _check_authorized_locked(self) -> None:
        if self._closed or self._teaching._closed:
            self._clear_ephemeral_locked(reason="service_closed")
            raise ValueError("个人技能库服务已关闭。")
        if self._is_authorized is not None:
            try:
                allowed = bool(self._is_authorized())
            except Exception:
                allowed = False
            if not allowed:
                self._clear_ephemeral_locked(reason="authorization_revoked")
                raise ValueError("桌面控制授权未开启或已撤销，已清空技能执行临时状态。")

    def _check_stop_or_takeover_locked(self) -> Tuple[Optional[str], str]:
        if self._closed or self._teaching._closed:
            self._clear_ephemeral_locked(reason="service_closed")
            return "service_closed", "个人技能库服务已关闭。"
        if self._is_emergency_stopped is not None:
            try:
                if bool(self._is_emergency_stopped()):
                    self._clear_ephemeral_locked(reason="emergency_stopped")
                    return "emergency_stopped", "已触发急停，技能执行已立即中止并清理临时态。"
            except Exception:
                self._clear_ephemeral_locked(reason="emergency_stop_check_error")
                return "emergency_stopped", "急停状态核验异常，已安全中止执行。"
        if self._desktop_actions is not None:
            try:
                dc_snap = self._desktop_actions.snapshot()
                if dc_snap.get("emergency_stopped") is True:
                    self._clear_ephemeral_locked(reason="emergency_stopped")
                    return "emergency_stopped", "桌面控制已处于急停状态，已中止技能执行。"
            except Exception:
                pass
        if self._is_human_takeover is not None:
            try:
                if bool(self._is_human_takeover()):
                    self._clear_ephemeral_locked(reason="human_takeover")
                    return "paused_by_user", "检测到人类接管键鼠，技能执行已立即中止并清理临时态。"
            except Exception:
                self._clear_ephemeral_locked(reason="takeover_check_error")
                return "paused_by_user", "接管状态核验异常，已安全中止执行。"
        return None, ""

    def _get_live_window(self, explicit_window: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
        if callable(self._foreground_window_provider):
            try:
                win = self._foreground_window_provider()
                return dict(win) if isinstance(win, dict) else None
            except Exception:
                return None
        if self._desktop_actions is not None:
            fn = getattr(self._desktop_actions, "get_foreground_business_window", None)
            if callable(fn):
                try:
                    win = fn()
                    return dict(win) if isinstance(win, dict) else None
                except Exception:
                    return None
        if isinstance(explicit_window, dict) and explicit_window:
            return dict(explicit_window)
        return None

    def _get_window_generation(self, window: Optional[Dict[str, Any]] = None) -> int:
        if callable(self._window_generation_provider):
            try:
                return int(self._window_generation_provider())
            except Exception:
                return 0
        if isinstance(window, dict) and isinstance(window.get("generation"), int):
            return int(window["generation"])
        return 0

    def _get_uia_locator(self) -> Optional[Callable[..., Dict[str, Any]]]:
        if callable(self._uia_locator):
            return self._uia_locator
        if self._gui_agent is not None:
            loc = getattr(self._gui_agent, "_uia_locator", None)
            if callable(loc):
                return loc
        return None

    def _prune_ephemeral_locked(self) -> None:
        now = time.monotonic()
        for pid in [k for k, v in self._pending_plans.items() if now >= v.get("expires_at", 0.0)]:
            self._pending_plans.pop(pid, None)
        for cid in [k for k, v in self._pending_step_confirms.items() if now >= v.get("expires_at", 0.0)]:
            self._pending_step_confirms.pop(cid, None)

    def _clear_ephemeral_locked(self, *, reason: str = "", skill_id: Optional[str] = None) -> Dict[str, int]:
        self._exec_epoch += 1
        if skill_id is None:
            plans_n = len(self._pending_plans)
            confirms_n = len(self._pending_step_confirms)
            runs_n = len(self._active_runs)
            self._pending_plans.clear()
            self._pending_step_confirms.clear()
            self._active_runs.clear()
        else:
            plans_n = sum(1 for v in self._pending_plans.values() if v.get("skill_id") == skill_id)
            confirms_n = sum(1 for v in self._pending_step_confirms.values() if v.get("skill_id") == skill_id)
            runs_n = sum(1 for v in self._active_runs.values() if v.get("skill_id") == skill_id)
            self._pending_plans = {k: v for k, v in self._pending_plans.items() if v.get("skill_id") != skill_id}
            self._pending_step_confirms = {
                k: v for k, v in self._pending_step_confirms.items() if v.get("skill_id") != skill_id
            }
            self._active_runs = {k: v for k, v in self._active_runs.items() if v.get("skill_id") != skill_id}
        if reason:
            self._last_revoke_reason = _clean_text(reason, 80)
        return {
            "plans_cleared": plans_n,
            "step_confirms_cleared": confirms_n,
            "runs_cleared": runs_n,
        }

    def _notify_changed(self) -> None:
        cb = self._on_changed
        if cb is not None and not self._closed:
            try:
                cb(self.snapshot())
            except Exception:
                pass

    @staticmethod
    def _reject_forgery_payload(payload: Dict[str, Any]) -> None:
        if not isinstance(payload, dict):
            return
        for key in payload.keys():
            kl = str(key).strip().lower()
            if kl == "source":
                raise ValueError("external_source_blocked: 个人技能库不接受外部来源请求。")
            if kl in _FORBIDDEN_FORGERY_KEYS:
                if "risk" in kl or "confirm" in kl or "auto" in kl:
                    raise ValueError(f"risk_override_blocked: 禁止通过请求字段绕过风险确认或强制自动执行（{kl}）。")
                raise ValueError(f"forged_proficiency_blocked: 禁止伪造或直接篡改熟练度与授权许可（{kl}）。")

    def _ensure_d8_fields_in_memory(self, skill: Dict[str, Any]) -> None:
        skill.setdefault("enabled", True)
        skill.setdefault("description", "")
        skill.setdefault("tags", [])
        if not isinstance(skill.get("revision_history"), list) or not skill["revision_history"]:
            skill["revision_history"] = [
                {
                    "revision": int(skill.get("revision") or 1),
                    "updated_at": float(skill.get("updated_at") or skill.get("created_at") or 0.0),
                    "change_type": "created",
                    "source_mode": str(skill.get("source_mode") or "active_teaching"),
                    "summary": "初始确认版本",
                    "step_count": len(skill.get("steps") or []),
                    "slot_names": [s.get("name", "") for s in (skill.get("slots") or []) if isinstance(s, dict)],
                }
            ]
        prof = skill.get("proficiency")
        if not isinstance(prof, dict):
            prof = _default_proficiency()
            skill["proficiency"] = prof
        else:
            for k, v in _default_proficiency().items():
                prof.setdefault(k, v)
        skill.setdefault("path_stats", {})
        skill.setdefault("optimization_suggestions", [])

    def _check_proficiency_integrity(self, skill: Dict[str, Any]) -> Tuple[bool, str]:
        """Detect tampered/forged proficiency, path stats, optimization suggestions, or risk flags on disk."""
        if skill.get("confirmed") is not True:
            return False, "unconfirmed_draft_blocked"
        steps = skill.get("steps")
        if not isinstance(steps, list) or not steps:
            return False, "forged_proficiency_blocked"

        # 1) Ensure high-risk steps & fallbacks were never tampered on disk
        step_by_id: Dict[str, Dict[str, Any]] = {}
        fb_ids_by_step: Dict[str, set] = {}
        for st in steps:
            if not isinstance(st, dict):
                return False, "risk_override_blocked"
            sid_k = str(st.get("step_id") or "").strip()
            if sid_k:
                step_by_id[sid_k] = st
            if st.get("allow_auto_execute") is not False:
                return False, "risk_override_blocked"
            is_hr, _ = _is_step_high_risk(st)
            if is_hr and (
                st.get("risk_level") != "high"
                or st.get("requires_confirmation") is not True
                or st.get("allow_auto_execute") is not False
            ):
                return False, "risk_override_blocked"
            fb_list = st.get("fallback") or []
            if not isinstance(fb_list, list):
                return False, "risk_override_blocked"
            fb_ids: set = set()
            for fb in fb_list:
                if not isinstance(fb, dict):
                    return False, "risk_override_blocked"
                fb_id = str(fb.get("fallback_id") or "").strip()
                if fb_id:
                    fb_ids.add(fb_id)
                if fb.get("allow_auto_execute") is not False:
                    return False, "risk_override_blocked"
                fb_hr, _ = _is_step_high_risk(fb)
                if (is_hr or fb_hr) and (
                    fb.get("risk_level") != "high"
                    or fb.get("requires_confirmation") is not True
                    or fb.get("allow_auto_execute") is not False
                ):
                    return False, "risk_override_blocked"
            if sid_k:
                fb_ids_by_step[sid_k] = fb_ids

        # 2) Validate proficiency counters, monotonicity, rates & autonomous license
        prof = skill.get("proficiency")
        if not isinstance(prof, dict):
            if skill.get("autonomous_execution_enabled") is True:
                return False, "forged_license_blocked"
            return True, ""
        raw_level = prof.get("level", 1)
        if type(raw_level) is not int or not (1 <= raw_level <= 4):
            return False, "forged_proficiency_blocked"

        int_fields = (
            "verified_success_runs",
            "verified_failure_runs",
            "unverified_done_runs",
            "unknown_or_stale_runs",
            "consecutive_verified_successes",
            "consecutive_failures",
            "takeover_corrections",
            "recent_takeovers",
            "demotion_count",
        )
        vals: Dict[str, int] = {}
        for f in int_fields:
            raw_v = prof.get(f, 0)
            if type(raw_v) is not int or raw_v < 0:
                return False, "forged_proficiency_blocked"
            vals[f] = raw_v

        v_succ = vals["verified_success_runs"]
        v_fail = vals["verified_failure_runs"]
        c_succ = vals["consecutive_verified_successes"]
        c_fail = vals["consecutive_failures"]
        takeovers = vals["takeover_corrections"]
        recent_tk = vals["recent_takeovers"]

        if c_succ > v_succ or c_fail > v_fail or recent_tk > takeovers:
            return False, "forged_proficiency_blocked"

        rev = skill.get("revision", 1)
        if type(rev) is not int or rev < raw_level:
            return False, "forged_proficiency_blocked"

        max_credible = _max_credible_proficiency_level(skill, prof)
        if raw_level > max_credible:
            return False, "forged_proficiency_blocked"

        if raw_level >= 3:
            if c_fail >= CONSECUTIVE_FAILURE_DEMOTE_THRESHOLD or recent_tk > 0:
                return False, "forged_proficiency_blocked"
            # Even allowing at most (CONSECUTIVE_FAILURE_DEMOTE_THRESHOLD - 1) post-promotion failure,
            # success rate before that failure must have met the level's promotion threshold.
            eff_fail = max(0, v_fail - max(0, CONSECUTIVE_FAILURE_DEMOTE_THRESHOLD - 1))
            adj_rate = v_succ / max(1, v_succ + eff_fail)
            if raw_level == 3 and adj_rate < LV3_MIN_SUCCESS_RATE:
                return False, "forged_proficiency_blocked"
            if raw_level == 4:
                if adj_rate < LV4_MIN_SUCCESS_RATE:
                    return False, "forged_proficiency_blocked"
                tk_rate = takeovers / max(1, v_succ + v_fail + takeovers)
                if tk_rate > LV4_MAX_TAKEOVER_RATE:
                    return False, "forged_proficiency_blocked"

        if skill.get("autonomous_execution_enabled") is True and raw_level < 3:
            return False, "forged_license_blocked"
        if skill.get("autonomous_execution_enabled") is True and not _skill_has_locally_verifiable_low_risk_step(skill):
            return False, "forged_license_blocked"

        # 3) Validate path_stats integrity (anti-tamper)
        p_stats = skill.get("path_stats")
        if p_stats is not None:
            if not isinstance(p_stats, dict):
                return False, "forged_path_stats_blocked"
            for st_id, pmap in p_stats.items():
                if st_id not in step_by_id or not isinstance(pmap, dict):
                    return False, "forged_path_stats_blocked"
                valid_paths = {"primary"} | fb_ids_by_step.get(st_id, set())
                for pk, rec in pmap.items():
                    if pk not in valid_paths or not isinstance(rec, dict):
                        return False, "forged_path_stats_blocked"
                    sc = rec.get("success_count", 0)
                    fc = rec.get("failure_count", 0)
                    uc = rec.get("unknown_count", 0)
                    if any(type(x) is not int or x < 0 for x in (sc, fc, uc)):
                        return False, "forged_path_stats_blocked"
                    tot_ms = rec.get("total_duration_ms", 0.0)
                    avg_ms = rec.get("avg_duration_ms", 0.0)
                    if (
                        type(tot_ms) not in (int, float)
                        or type(avg_ms) not in (int, float)
                        or not math.isfinite(float(tot_ms))
                        or not math.isfinite(float(avg_ms))
                        or float(tot_ms) < 0.0
                        or float(avg_ms) < 0.0
                    ):
                        return False, "forged_path_stats_blocked"
                    tot_obs = sc + fc + uc
                    if tot_obs == 0 and (float(tot_ms) > 0.0 or float(avg_ms) > 0.0):
                        return False, "forged_path_stats_blocked"
                    if tot_obs > 0 and abs(float(avg_ms) - (float(tot_ms) / tot_obs)) > 1.0:
                        return False, "forged_path_stats_blocked"

        # 4) Validate optimization_suggestions integrity (anti-tamper / never auto-applied)
        suggs = skill.get("optimization_suggestions")
        if suggs is not None:
            if not isinstance(suggs, list):
                return False, "forged_optimization_blocked"
            for sugg in suggs:
                if not isinstance(sugg, dict):
                    return False, "forged_optimization_blocked"
                if sugg.get("auto_applied") is not False or sugg.get("requires_user_confirmation") is not True:
                    return False, "forged_optimization_blocked"
                if sugg.get("status") == "pending":
                    s_st = step_by_id.get(str(sugg.get("step_id") or ""))
                    if s_st is None or _is_step_high_risk(s_st)[0]:
                        return False, "forged_optimization_blocked"
                    c_fb = next(
                        (f for f in (s_st.get("fallback") or []) if f.get("fallback_id") == sugg.get("candidate_fallback_id")),
                        None,
                    )
                    if c_fb is None or not _fallback_is_safe_and_reversible(c_fb)[0] or not _target_matches_step(s_st, c_fb):
                        return False, "forged_optimization_blocked"

        return True, ""

    def _persist_skills_locked(self, skills_map: Dict[str, Dict[str, Any]]) -> None:
        self._teaching._persist_skills_locked(skills_map)

    def _append_revision(self, skill: Dict[str, Any], *, change_type: str, summary: str, now: float) -> None:
        skill["revision"] = int(skill.get("revision") or 1) + 1
        skill["updated_at"] = now
        hist = list(skill.get("revision_history") or [])
        hist.append(
            {
                "revision": skill["revision"],
                "updated_at": now,
                "change_type": _clean_text(change_type, 40),
                "source_mode": str(skill.get("source_mode") or "active_teaching"),
                "summary": _clean_text(summary, 120),
                "step_count": len(skill.get("steps") or []),
                "slot_names": [s["name"] for s in (skill.get("slots") or []) if isinstance(s, dict)],
                "proficiency_level": int((skill.get("proficiency") or {}).get("level", 1)),
            }
        )
        skill["revision_history"] = hist[-MAX_REVISIONS_PER_SKILL:]

    def _skill_summary(self, skill: Dict[str, Any]) -> Dict[str, Any]:
        self._ensure_d8_fields_in_memory(skill)
        prof = skill["proficiency"]
        steps = skill.get("steps") or []
        hr_count = sum(1 for st in steps if _is_step_high_risk(st)[0])
        verifiable_low_count = sum(
            1 for st in steps if not _is_step_high_risk(st)[0] and _step_has_trusted_local_probe(st)
        )
        pending_sugg = sum(
            1 for s in (skill.get("optimization_suggestions") or []) if isinstance(s, dict) and s.get("status") == "pending"
        )
        return {
            "skill_id": skill["skill_id"],
            "name": skill["name"],
            "description": skill.get("description", ""),
            "tags": list(skill.get("tags") or []),
            "enabled": bool(skill.get("enabled", True)),
            "confirmed": bool(skill.get("confirmed", False)),
            "scope": deepcopy(skill.get("scope") or {}),
            "revision": int(skill.get("revision") or 1),
            "step_count": len(steps),
            "high_risk_step_count": hr_count,
            "locally_verifiable_low_risk_steps": verifiable_low_count,
            "slot_count": len(skill.get("slots") or []),
            "proficiency_level": int(prof.get("level", 1)),
            "proficiency_label": PROFICIENCY_LABELS.get(int(prof.get("level", 1)), "初次学习"),
            "autonomous_execution_enabled": bool(skill.get("autonomous_execution_enabled", False)),
            "verified_success_runs": int(prof.get("verified_success_runs", 0)),
            "verified_failure_runs": int(prof.get("verified_failure_runs", 0)),
            "takeover_corrections": int(prof.get("takeover_corrections", 0)),
            "pending_suggestions": pending_sugg,
            "created_at": skill.get("created_at", 0.0),
            "updated_at": skill.get("updated_at", 0.0),
        }

    # ── 1. Personal Skill Library CRUD & Sanitized Structured Export ──

    def list_skills(
        self,
        *,
        enabled_only: bool = False,
        app_name: str = "",
        min_level: Optional[int] = None,
        query: str = "",
    ) -> Dict[str, Any]:
        with self._lock:
            self._check_authorized_locked()
            items: List[Dict[str, Any]] = []
            app_q = _clean_text(app_name, 48).lower()
            text_q = _clean_text(query, 64).lower()
            for sk in self._teaching._skills.values():
                self._ensure_d8_fields_in_memory(sk)
                summary = self._skill_summary(sk)
                if enabled_only and not summary["enabled"]:
                    continue
                if app_q:
                    sc = summary["scope"]
                    hay = f"{sc.get('app_name', '')} {sc.get('process_name', '')}".lower()
                    if app_q not in hay:
                        continue
                if min_level is not None and summary["proficiency_level"] < int(min_level):
                    continue
                if text_q:
                    hay = f"{summary['name']} {summary['description']} {' '.join(summary['tags'])}".lower()
                    if text_q not in hay:
                        continue
                items.append(summary)
            items.sort(key=lambda x: (-x["proficiency_level"], -float(x["updated_at"] or 0.0), x["name"]))
            return {"ok": True, "skills": items, "count": len(items)}

    def get_skill(self, skill_id: str) -> Dict[str, Any]:
        with self._lock:
            self._check_authorized_locked()
            sk = self._teaching._skills.get(str(skill_id or "").strip())
            if sk is None:
                raise ValueError(f"未找到技能：{skill_id}")
            self._ensure_d8_fields_in_memory(sk)
            detail = deepcopy(sk)
            level = int(detail["proficiency"]["level"])
            for st in detail.get("steps") or []:
                is_hr, hr_reasons = _is_step_high_risk(st)
                st["effective_high_risk"] = is_hr
                st["effective_requires_confirmation"] = True if is_hr else (
                    level < 3 or not _step_has_trusted_local_probe(st)
                )
                if is_hr:
                    st["risk_level"] = "high"
                    st["requires_confirmation"] = True
                    st["allow_auto_execute"] = False
                    st["risk_reasons"] = list(dict.fromkeys(list(st.get("risk_reasons") or []) + hr_reasons))
            return {"ok": True, "skill": detail}

    def set_skill_enabled(self, skill_id: str, *, enabled: Any) -> Dict[str, Any]:
        if type(enabled) is not bool:
            raise ValueError("enabled 必须为严格布尔值（true/false）。")
        with self._lock:
            self._check_authorized_locked()
            sid = str(skill_id or "").strip()
            if sid not in self._teaching._skills:
                raise ValueError(f"未找到技能：{sid}")
            new_skills = deepcopy(self._teaching._skills)
            sk = new_skills[sid]
            self._ensure_d8_fields_in_memory(sk)
            now = round(time.time(), 3)
            sk["enabled"] = enabled
            if not enabled:
                self._clear_ephemeral_locked(reason="skill_disabled", skill_id=sid)
            self._append_revision(
                sk,
                change_type="enable" if enabled else "disable",
                summary="启用技能" if enabled else "禁用技能",
                now=now,
            )
            self._persist_skills_locked(new_skills)
            self._teaching._skills = new_skills
            out = self._skill_summary(sk)
        self._notify_changed()
        return {"ok": True, "skill": out}

    def edit_skill_metadata(
        self,
        skill_id: str,
        *,
        name: Optional[str] = None,
        description: Optional[str] = None,
        tags: Optional[Sequence[str]] = None,
        scope: Optional[Dict[str, Any]] = None,
        add_slot: Optional[Dict[str, Any]] = None,
        update_slot: Optional[Dict[str, Any]] = None,
        remove_slot_name: Optional[str] = None,
        extra_payload: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        if extra_payload:
            self._reject_forgery_payload(extra_payload)
        with self._lock:
            self._check_authorized_locked()
            sid = str(skill_id or "").strip()
            if sid not in self._teaching._skills:
                raise ValueError(f"未找到技能：{sid}")
            kws = self._get_sensitive_keywords()
            new_skills = deepcopy(self._teaching._skills)
            sk = new_skills[sid]
            self._ensure_d8_fields_in_memory(sk)
            changes: List[str] = []

            if name is not None:
                clean_name = _clean_text(name, MAX_SKILL_NAME_CHARS)
                if not clean_name:
                    raise ValueError("技能名称不能为空。")
                is_sens, code, detail = detect_sensitive_context(texts=(clean_name,), sensitive_keywords=kws)
                if is_sens:
                    raise ValueError(f"技能名称触发敏感拦截（{code}: {detail}）。")
                sk["name"] = clean_name
                changes.append("name")

            if description is not None:
                clean_desc = _clean_text(description, MAX_DESCRIPTION_CHARS)
                if clean_desc:
                    is_sens, code, detail = detect_sensitive_context(texts=(clean_desc,), sensitive_keywords=kws)
                    if is_sens:
                        raise ValueError(f"技能描述触发敏感拦截（{code}: {detail}）。")
                sk["description"] = clean_desc
                changes.append("description")

            if tags is not None:
                if not isinstance(tags, (list, tuple)):
                    raise ValueError("tags 必须为字符串列表。")
                clean_tags: List[str] = []
                for raw_t in tags[:MAX_TAGS_PER_SKILL]:
                    t = _clean_text(raw_t, 24)
                    if not t:
                        continue
                    is_sens, code, detail = detect_sensitive_context(texts=(t,), sensitive_keywords=kws)
                    if is_sens:
                        raise ValueError(f"技能标签触发敏感拦截（{code}: {detail}）。")
                    if t not in clean_tags:
                        clean_tags.append(t)
                sk["tags"] = clean_tags
                changes.append("tags")

            if scope is not None:
                if not isinstance(scope, dict):
                    raise ValueError("scope 必须为对象。")
                is_sens, code, detail = detect_sensitive_context(window=scope, sensitive_keywords=kws)
                if is_sens:
                    raise ValueError(f"适用范围触发敏感拦截（{code}: {detail}）。")
                new_scope = _sanitize_scope(scope)
                old_scope = _sanitize_scope(sk.get("scope"))
                sk["scope"] = new_scope
                if new_scope != old_scope:
                    prof = sk["proficiency"]
                    prof["consecutive_verified_successes"] = 0
                    if int(prof.get("level", 1)) >= 3:
                        prof["level"] = 2
                        prof["label"] = PROFICIENCY_LABELS[2]
                        prof["demotion_count"] = int(prof.get("demotion_count", 0)) + 1
                        prof["last_demotion_reason"] = "scope_edited"
                        sk["autonomous_execution_enabled"] = False
                changes.append("scope")

            slots: List[Dict[str, Any]] = list(sk.get("slots") or [])
            if add_slot is not None:
                if not isinstance(add_slot, dict):
                    raise ValueError("add_slot 必须为对象。")
                s_name = _clean_text(add_slot.get("name"), 32).lower()
                s_label = _clean_text(add_slot.get("label"), 48) or s_name
                s_hint = _clean_text(add_slot.get("placeholder") or add_slot.get("default_hint"), 48)
                is_sens, code, detail = detect_sensitive_context(texts=(s_name, s_label, s_hint), sensitive_keywords=kws)
                if is_sens:
                    raise ValueError(f"参数模板触发敏感拦截（{code}: {detail}）。")
                if not _SLOT_NAME_RE.match(s_name):
                    raise ValueError("槽位名称须为小写字母开头的标识符（a-z0-9_）。")
                if any(s["name"] == s_name for s in slots):
                    raise ValueError(f"参数槽位已存在：{s_name}")
                if len(slots) >= MAX_SLOTS_PER_SKILL:
                    raise ValueError(f"参数槽位数量已达上限（{MAX_SLOTS_PER_SKILL}）。")
                kind = str(add_slot.get("kind") or "text")
                slot_obj: Dict[str, Any] = {
                    "name": s_name,
                    "label": s_label,
                    "kind": kind if kind in ("text", "query", "url", "choice") else "text",
                    "required": bool(add_slot.get("required", True)),
                }
                if s_hint:
                    slot_obj["placeholder"] = s_hint
                slots.append(slot_obj)
                changes.append(f"add_slot:{s_name}")

            if update_slot is not None:
                if not isinstance(update_slot, dict) or not update_slot.get("name"):
                    raise ValueError("update_slot 必须指定 name。")
                s_name = _clean_text(update_slot.get("name"), 32).lower()
                target = next((s for s in slots if s["name"] == s_name), None)
                if target is None:
                    raise ValueError(f"未找到参数槽位：{s_name}")
                if "label" in update_slot:
                    s_label = _clean_text(update_slot.get("label"), 48)
                    is_sens, code, detail = detect_sensitive_context(texts=(s_label,), sensitive_keywords=kws)
                    if is_sens:
                        raise ValueError(f"参数标签触发敏感拦截（{code}: {detail}）。")
                    if s_label:
                        target["label"] = s_label
                if "placeholder" in update_slot or "default_hint" in update_slot:
                    s_hint = _clean_text(update_slot.get("placeholder", update_slot.get("default_hint")), 48)
                    is_sens, code, detail = detect_sensitive_context(texts=(s_hint,), sensitive_keywords=kws)
                    if is_sens:
                        raise ValueError(f"参数提示触发敏感拦截（{code}: {detail}）。")
                    if s_hint:
                        target["placeholder"] = s_hint
                    else:
                        target.pop("placeholder", None)
                if "kind" in update_slot:
                    kind = str(update_slot.get("kind") or "text")
                    if kind in ("text", "query", "url", "choice"):
                        target["kind"] = kind
                if "required" in update_slot and type(update_slot["required"]) is bool:
                    target["required"] = update_slot["required"]
                changes.append(f"update_slot:{s_name}")

            if remove_slot_name is not None:
                r_name = _clean_text(remove_slot_name, 32).lower()
                # Do not allow removing a slot still referenced by any primary or fallback step
                referenced = set()
                for st in sk.get("steps") or []:
                    ref_p = str((st.get("primary") or {}).get("slot_ref") or "")
                    if ref_p:
                        referenced.add(ref_p)
                    for fb in st.get("fallback") or []:
                        ref_f = str((fb.get("primary") or {}).get("slot_ref") or "")
                        if ref_f:
                            referenced.add(ref_f)
                if r_name in referenced:
                    raise ValueError(f"参数槽位 {r_name} 仍被技能步骤引用，无法删除。")
                before = len(slots)
                slots = [s for s in slots if s["name"] != r_name]
                if len(slots) == before:
                    raise ValueError(f"未找到待删除参数槽位：{r_name}")
                changes.append(f"remove_slot:{r_name}")

            if not changes:
                raise ValueError("未提供任何可编辑的元数据或参数模板字段。")

            sk["slots"] = slots
            now = round(time.time(), 3)
            self._append_revision(sk, change_type="edit_metadata", summary=f"编辑元数据：{', '.join(changes)}", now=now)
            # Invalidate pending plans for this skill since metadata/scope/slots changed
            self._clear_ephemeral_locked(reason="skill_metadata_edited", skill_id=sid)
            self._persist_skills_locked(new_skills)
            self._teaching._skills = new_skills
            out = deepcopy(sk)
        self._notify_changed()
        return {"ok": True, "skill": out}

    def get_skill_revisions(self, skill_id: str) -> Dict[str, Any]:
        with self._lock:
            self._check_authorized_locked()
            sk = self._teaching._skills.get(str(skill_id or "").strip())
            if sk is None:
                raise ValueError(f"未找到技能：{skill_id}")
            self._ensure_d8_fields_in_memory(sk)
            return {
                "ok": True,
                "skill_id": sk["skill_id"],
                "current_revision": int(sk.get("revision") or 1),
                "revisions": deepcopy(sk.get("revision_history") or []),
            }

    def delete_skill(self, skill_id: str) -> Dict[str, Any]:
        with self._lock:
            self._check_authorized_locked()
            sid = str(skill_id or "").strip()
            self._clear_ephemeral_locked(reason="skill_deleted", skill_id=sid)
            res = self._teaching.delete_skill(sid)
        self._notify_changed()
        return res

    def export_skills(self, *, skill_id: Optional[str] = None) -> Dict[str, Any]:
        """Produce a strictly de-identified structured export (0 raw input, coords, pixels, or secrets)."""
        with self._lock:
            self._check_authorized_locked()
            if skill_id is not None:
                sid = str(skill_id or "").strip()
                sk = self._teaching._skills.get(sid)
                if sk is None:
                    raise ValueError(f"未找到待导出技能：{sid}")
                targets = [sk]
            else:
                targets = list(self._teaching._skills.values())

            exported: List[Dict[str, Any]] = []
            for sk in targets:
                self._ensure_d8_fields_in_memory(sk)
                clean_steps: List[Dict[str, Any]] = []
                for st in sk.get("steps") or []:
                    is_hr, hr_reasons = _is_step_high_risk(st)
                    clean_fbs: List[Dict[str, Any]] = []
                    for fb in st.get("fallback") or []:
                        fb_hr, _ = _is_step_high_risk(fb)
                        clean_fbs.append(
                            {
                                "fallback_id": str(fb.get("fallback_id") or ""),
                                "goal": str(fb.get("goal") or ""),
                                "primary": deepcopy(fb.get("primary") or {}),
                                "success_condition": deepcopy(fb.get("success_condition") or {}),
                                "risk_level": "high" if (is_hr or fb_hr) else "low",
                                "requires_confirmation": True if (is_hr or fb_hr) else bool(fb.get("requires_confirmation", False)),
                                "allow_auto_execute": False,
                                "user_confirmed_fallback": bool(fb.get("user_confirmed_fallback", False)),
                            }
                        )
                    clean_steps.append(
                        {
                            "step_id": str(st.get("step_id") or ""),
                            "order": int(st.get("order") or 0),
                            "goal": str(st.get("goal") or ""),
                            "primary": deepcopy(st.get("primary") or {}),
                            "fallback": clean_fbs,
                            "success_condition": deepcopy(st.get("success_condition") or {}),
                            "risk_level": "high" if is_hr else "low",
                            "requires_confirmation": True if is_hr else bool(st.get("requires_confirmation", False)),
                            "allow_auto_execute": False,
                            "risk_locked": bool(is_hr or st.get("risk_locked")),
                            "risk_reasons": list(dict.fromkeys(list(st.get("risk_reasons") or []) + hr_reasons)),
                            "narration": str(st.get("narration") or ""),
                        }
                    )
                exported.append(
                    {
                        "skill_id": sk["skill_id"],
                        "name": sk["name"],
                        "description": sk.get("description", ""),
                        "tags": list(sk.get("tags") or []),
                        "enabled": bool(sk.get("enabled", True)),
                        "scope": _sanitize_scope(sk.get("scope")),
                        "slots": deepcopy(sk.get("slots") or []),
                        "steps": clean_steps,
                        "source_mode": str(sk.get("source_mode") or "active_teaching"),
                        "revision": int(sk.get("revision") or 1),
                        "proficiency_summary": {
                            "level": int(sk["proficiency"].get("level", 1)),
                            "label": PROFICIENCY_LABELS.get(int(sk["proficiency"].get("level", 1)), "初次学习"),
                            "verified_success_runs": int(sk["proficiency"].get("verified_success_runs", 0)),
                            "verified_failure_runs": int(sk["proficiency"].get("verified_failure_runs", 0)),
                            "takeover_corrections": int(sk["proficiency"].get("takeover_corrections", 0)),
                        },
                        "path_stats": deepcopy(sk.get("path_stats") or {}),
                    }
                )

            bundle = {
                "export_version": EXPORT_SCHEMA_VERSION,
                "local_only": True,
                "redacted": True,
                "exported_sanitized": True,
                "exported_at": round(time.time(), 3),
                "skill_count": len(exported),
                "skills": exported,
            }
            # Fail-closed deep check before returning export bundle!
            _assert_safe_persisted_payload(bundle)
            return {"ok": True, "export": bundle}

    # ── 2. Parameter Validation, Plan Preview & Progressive Execution ──

    def _validate_params_locked(
        self,
        skill: Dict[str, Any],
        params: Optional[Dict[str, Any]],
        *,
        window: Optional[Dict[str, Any]],
    ) -> Tuple[Optional[Dict[str, str]], Optional[str], str]:
        kws = self._get_sensitive_keywords()
        # Check live window sensitivity first
        is_win_sens, win_code, win_detail = detect_sensitive_context(window=window, sensitive_keywords=kws)
        if is_win_sens:
            return None, "sensitive_context_blocked", f"当前窗口命中敏感拦截（{win_code}: {win_detail}）。"

        raw_params = params if isinstance(params, dict) else {}
        clean_params: Dict[str, str] = {}
        missing: List[str] = []

        for slot in skill.get("slots") or []:
            if not isinstance(slot, dict):
                continue
            s_name = str(slot.get("name") or "").strip()
            if not s_name:
                continue
            required = bool(slot.get("required", True))
            val = raw_params.get(s_name)
            if val is None or str(val).strip() == "":
                if required:
                    missing.append(s_name)
                continue
            str_val = _clean_text(val, 240)
            is_sens, s_code, s_detail = detect_sensitive_context(texts=(str_val,), sensitive_keywords=kws)
            if is_sens:
                return None, "sensitive_context_blocked", f"参数 {s_name} 触发敏感拦截（{s_code}: {s_detail}）。"
            clean_params[s_name] = str_val

        # Also check any extra supplied params for sensitive injection
        for k, v in raw_params.items():
            if str(k) not in clean_params and v is not None:
                is_sens, s_code, s_detail = detect_sensitive_context(texts=(str(k), str(v)), sensitive_keywords=kws)
                if is_sens:
                    return None, "sensitive_context_blocked", f"额外参数触发敏感拦截（{s_code}: {s_detail}）。"

        if missing:
            return None, "missing_required_params", f"缺少必填参数：{', '.join(missing)}"
        return clean_params, None, ""

    def _build_plan_preview(
        self,
        skill: Dict[str, Any],
        *,
        window: Optional[Dict[str, Any]],
        params: Dict[str, str],
    ) -> Dict[str, Any]:
        level = int(skill["proficiency"]["level"])
        plan_steps: List[Dict[str, Any]] = []
        any_high_risk = False
        any_unverified = False
        for st in skill.get("steps") or []:
            is_hr, hr_reasons = _is_step_high_risk(st, window=window, params=params)
            trusted = _step_has_trusted_local_probe(st)
            if is_hr:
                any_high_risk = True
            if not trusted:
                any_unverified = True
            auto_eligible = bool(level >= 3 and not is_hr and trusted)
            plan_steps.append(
                {
                    "step_id": st["step_id"],
                    "order": int(st.get("order") or 0),
                    "goal": st.get("goal", ""),
                    "action": (st.get("primary") or {}).get("action", ""),
                    "risk_level": "high" if is_hr else "low",
                    "risk_reasons": hr_reasons,
                    "trusted_local_probe": trusted,
                    "auto_execute_eligible": auto_eligible,
                    "requires_confirmation": not auto_eligible,
                    "fallback_count": len(st.get("fallback") or []),
                    "lv4_safe_fallback_eligible": bool(
                        level >= 4
                        and not is_hr
                        and trusted
                        and any(_fallback_is_safe_and_reversible(fb, window=window)[0] for fb in (st.get("fallback") or []))
                    ),
                }
            )
        return {
            "skill_id": skill["skill_id"],
            "name": skill["name"],
            "revision": int(skill.get("revision") or 1),
            "proficiency_level": level,
            "proficiency_label": PROFICIENCY_LABELS.get(level, "初次学习"),
            "scope": deepcopy(skill.get("scope") or {}),
            "param_keys": sorted(params.keys()),
            "steps": plan_steps,
            "has_high_risk_steps": any_high_risk,
            "has_unverified_steps": any_unverified,
        }

    def _preflight_skill_locked(
        self,
        skill_id: str,
        *,
        params: Optional[Dict[str, Any]],
        window: Optional[Dict[str, Any]],
    ) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, str]], Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
        """Run all local hard-interception checks before planning or executing a skill.

        Returns `(skill, clean_params, live_window, blocked_response_or_None)`.
        """
        stop_code, stop_msg = self._check_stop_or_takeover_locked()
        if stop_code is not None:
            return None, None, None, {
                "ok": False,
                "blocked": True,
                "aborted": True,
                "status": stop_code,
                "error_code": stop_code,
                "error": stop_msg,
            }

        sid = str(skill_id or "").strip()
        # Explicitly reject unconfirmed drafts (Lv.0)
        if sid in self._teaching._drafts:
            self._clear_ephemeral_locked(reason="unconfirmed_draft_blocked")
            return None, None, None, {
                "ok": False,
                "blocked": True,
                "status": "blocked",
                "proficiency_level": 0,
                "error_code": "unconfirmed_draft_blocked",
                "error": "Lv.0 未确认草稿禁止执行，请先经用户显式确认保存。",
            }

        skill = self._teaching._skills.get(sid)
        if skill is None:
            return None, None, None, {
                "ok": False,
                "blocked": True,
                "status": "blocked",
                "proficiency_level": 0,
                "error_code": "skill_not_found",
                "error": f"未找到已确认技能（Lv.0 未学习）：{sid}",
            }

        self._ensure_d8_fields_in_memory(skill)
        if skill.get("confirmed") is not True:
            self._clear_ephemeral_locked(reason="unconfirmed_draft_blocked", skill_id=sid)
            return None, None, None, {
                "ok": False,
                "blocked": True,
                "status": "blocked",
                "proficiency_level": 0,
                "error_code": "unconfirmed_draft_blocked",
                "error": "技能未经用户显式确认，禁止执行。",
            }

        if skill.get("enabled") is not True:
            self._clear_ephemeral_locked(reason="skill_disabled", skill_id=sid)
            return None, None, None, {
                "ok": False,
                "blocked": True,
                "status": "blocked",
                "error_code": "skill_disabled",
                "error": f"技能已禁用，禁止执行：{skill['name']}",
            }

        integrity_ok, integrity_err = self._check_proficiency_integrity(skill)
        if not integrity_ok:
            self._clear_ephemeral_locked(reason=integrity_err, skill_id=sid)
            return None, None, None, {
                "ok": False,
                "blocked": True,
                "status": "blocked",
                "error_code": integrity_err,
                "error": f"检测到伪造熟练度/许可或风险篡改（{integrity_err}），已硬拦截。",
            }

        live_window = self._get_live_window(window)
        clean_params, param_err, param_msg = self._validate_params_locked(skill, params, window=live_window)
        if param_err is not None:
            self._clear_ephemeral_locked(reason=param_err, skill_id=sid)
            return None, None, None, {
                "ok": False,
                "blocked": True,
                "status": "blocked",
                "error_code": param_err,
                "error": param_msg,
            }

        scope_ok, scope_reason = _window_matches_scope(skill.get("scope") or {}, live_window)
        if not scope_ok:
            # Scope drift on Lv.3/Lv.4 auto-demotes back to Lv.2 immediately!
            demoted = False
            if int(skill["proficiency"].get("level", 1)) >= 3:
                self._demote_skill_locked(sid, reason=f"scope_drift:{scope_reason}", target_max_level=2)
                demoted = True
            self._clear_ephemeral_locked(reason="scope_mismatch", skill_id=sid)
            return None, None, None, {
                "ok": False,
                "blocked": True,
                "status": "blocked",
                "demoted": demoted,
                "proficiency_level": int(self._teaching._skills[sid]["proficiency"]["level"]),
                "error_code": "scope_mismatch",
                "error": f"当前应用/窗口与技能适用范围不匹配（{scope_reason}），已拦截执行。",
            }

        return skill, clean_params, live_window, None

    def plan_skill_execution(
        self,
        skill_id: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        window: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Generate a reviewable execution plan & single-use plan_id (needed for Lv.1/Lv.2 confirmation)."""
        with self._lock:
            self._check_authorized_locked()
            self._prune_ephemeral_locked()
            skill, clean_params, live_window, blocked = self._preflight_skill_locked(
                skill_id, params=params, window=window
            )
            if blocked is not None:
                return blocked
            assert skill is not None and clean_params is not None

            plan = self._build_plan_preview(skill, window=live_window, params=clean_params)
            level = int(skill["proficiency"]["level"])
            needs_plan_confirm = bool(level < 3 or plan["has_unverified_steps"])
            plan_id = f"plan_{uuid.uuid4().hex[:12]}"
            if len(self._pending_plans) >= MAX_PENDING_PLANS:
                oldest = next(iter(self._pending_plans))
                self._pending_plans.pop(oldest, None)
            self._pending_plans[plan_id] = {
                "plan_id": plan_id,
                "skill_id": skill["skill_id"],
                "skill_revision": int(skill.get("revision") or 1),
                "exec_epoch": self._exec_epoch,
                "window_hwnd": int((live_window or {}).get("hwnd") or 0),
                "window_generation": self._get_window_generation(live_window),
                "window_process": str((live_window or {}).get("process_name") or "").lower(),
                "params": dict(clean_params),
                "created_at": time.monotonic(),
                "expires_at": time.monotonic() + PLAN_TTL_S,
            }
            return {
                "ok": True,
                "status": "need_confirm" if needs_plan_confirm else "ready_auto",
                "requires_confirmation": needs_plan_confirm,
                "plan_id": plan_id,
                "plan": plan,
            }

    def execute_skill(
        self,
        skill_id: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        window: Optional[Dict[str, Any]] = None,
        confirmed: Any = False,
        plan_id: str = "",
        step_confirm_id: str = "",
        extra_payload: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Execute a confirmed personal skill under Lv.0-Lv.4 progressive autonomy & safety rules."""
        if extra_payload:
            self._reject_forgery_payload(extra_payload)

        with self._lock:
            self._check_authorized_locked()
            self._prune_ephemeral_locked()

            # Check whether resuming a paused per-step high-risk confirmation
            resumed_state: Optional[Dict[str, Any]] = None
            approved_step_id: str = ""
            if step_confirm_id:
                pending = self._pending_step_confirms.get(step_confirm_id)
                if pending is None:
                    self._clear_ephemeral_locked(reason="invalid_step_confirm")
                    return {
                        "ok": False,
                        "blocked": True,
                        "status": "blocked",
                        "error_code": "invalid_step_confirmation",
                        "error": "高风险步骤确认凭据无效或已过期，已拒绝执行。",
                    }
                if confirmed is not True:
                    return {
                        "ok": False,
                        "blocked": True,
                        "status": "need_confirm",
                        "requires_confirmation": True,
                        "step_confirm_id": step_confirm_id,
                        "error_code": "confirmation_required",
                        "error": "必须由用户显式确认（confirmed=True）才能继续高风险步骤。",
                    }
                if pending["skill_id"] != str(skill_id or "").strip() or pending["exec_epoch"] != self._exec_epoch:
                    self._pending_step_confirms.pop(step_confirm_id, None)
                    return {
                        "ok": False,
                        "blocked": True,
                        "status": "blocked",
                        "error_code": "stale_step_confirmation",
                        "error": "授权或执行代际已变更，高风险步骤确认已失效。",
                    }
                self._pending_step_confirms.pop(step_confirm_id, None)
                resumed_state = pending
                approved_step_id = str(pending["step_id"])
                if params is None:
                    params = dict(pending.get("params") or {})

            skill, clean_params, live_window, blocked = self._preflight_skill_locked(
                skill_id, params=params, window=window
            )
            if blocked is not None:
                return blocked
            assert skill is not None and clean_params is not None

            sid = skill["skill_id"]
            level = int(skill["proficiency"]["level"])
            skill_rev = int(skill.get("revision") or 1)
            entry_epoch = self._exec_epoch
            entry_hwnd = int((live_window or {}).get("hwnd") or 0)
            entry_gen = self._get_window_generation(live_window)

            if resumed_state is not None:
                if (
                    resumed_state["skill_revision"] != skill_rev
                    or (resumed_state["window_hwnd"] and resumed_state["window_hwnd"] != entry_hwnd)
                    or resumed_state["window_generation"] != entry_gen
                    or dict(resumed_state.get("params") or {}) != clean_params
                ):
                    self._demote_skill_locked(sid, reason="stale_confirmation_context", target_max_level=2)
                    self._clear_ephemeral_locked(reason="stale_confirmation_context", skill_id=sid)
                    return {
                        "ok": False,
                        "blocked": True,
                        "status": "aborted",
                        "error_code": "stale_context",
                        "error": "确认期间窗口焦点、代际、参数或技能版本已变化，已中止执行并降级。",
                    }

            # Lv.1 & Lv.2 MUST present full plan and receive explicit user confirmation (`confirmed is True` + valid plan_id)
            plan_confirmed_for_run = False
            if resumed_state is not None:
                plan_confirmed_for_run = bool(resumed_state.get("plan_confirmed", False))
            elif level < 3:
                if confirmed is not True or not plan_id:
                    plan_res = self.plan_skill_execution(sid, params=clean_params, window=live_window)
                    if not plan_res.get("ok"):
                        return plan_res
                    return {
                        "ok": False,
                        "status": "need_confirm",
                        "requires_confirmation": True,
                        "proficiency_level": level,
                        "plan_id": plan_res["plan_id"],
                        "plan": plan_res["plan"],
                        "error_code": "plan_confirmation_required",
                        "message": f"当前技能熟练度为 Lv.{level}（{PROFICIENCY_LABELS[level]}），请先确认完整执行计划。",
                    }
                p_rec = self._pending_plans.get(plan_id)
                if (
                    p_rec is None
                    or p_rec["skill_id"] != sid
                    or p_rec["skill_revision"] != skill_rev
                    or p_rec["exec_epoch"] != entry_epoch
                    or (p_rec["window_hwnd"] and p_rec["window_hwnd"] != entry_hwnd)
                    or p_rec["window_generation"] != entry_gen
                    or dict(p_rec.get("params") or {}) != clean_params
                ):
                    self._pending_plans.pop(plan_id, None)
                    return {
                        "ok": False,
                        "blocked": True,
                        "status": "blocked",
                        "error_code": "invalid_or_stale_plan",
                        "error": "计划确认凭据无效、已过期、参数不一致或窗口上下文已变化，请重新生成计划确认。",
                    }
                self._pending_plans.pop(plan_id, None)
                plan_confirmed_for_run = True

            run_id = resumed_state["run_id"] if resumed_state is not None else f"run_{uuid.uuid4().hex[:10]}"
            start_idx = int(resumed_state["step_index"]) if resumed_state is not None else 0
            step_results: List[Dict[str, Any]] = list(resumed_state.get("step_results") or []) if resumed_state else []
            steps = deepcopy(skill.get("steps") or [])
            self._active_runs[run_id] = {
                "run_id": run_id,
                "skill_id": sid,
                "started_at": time.monotonic(),
                "epoch": entry_epoch,
            }

        # Execute steps sequentially with strict pre/post re-verification (0 model calls!)
        t_run_start = time.perf_counter()
        all_locally_verified = True
        any_fallback_used = False
        try:
            for idx in range(start_idx, len(steps)):
                step = steps[idx]
                step_id = str(step.get("step_id") or f"step_{idx + 1}")

                with self._lock:
                    if self._exec_epoch != entry_epoch or run_id not in self._active_runs:
                        return {
                            "ok": False,
                            "aborted": True,
                            "status": "aborted",
                            "error_code": "execution_revoked",
                            "error": "技能执行在运行中被撤权或中止。",
                            "steps_results": step_results,
                            "model_calls": 0,
                        }
                    stop_code, stop_msg = self._check_stop_or_takeover_locked()
                    if stop_code is not None:
                        if stop_code == "paused_by_user":
                            self._demote_skill_locked(sid, reason="user_takeover_correction", target_max_level=2, is_takeover=True)
                        return {
                            "ok": False,
                            "aborted": True,
                            "status": stop_code,
                            "error_code": stop_code,
                            "error": stop_msg,
                            "steps_results": step_results,
                            "model_calls": 0,
                        }
                    # Re-check authorization & live window scope before EVERY step
                    try:
                        self._check_authorized_locked()
                    except ValueError as exc:
                        return {
                            "ok": False,
                            "aborted": True,
                            "status": "blocked",
                            "error_code": "authorization_revoked",
                            "error": str(exc),
                            "steps_results": step_results,
                            "model_calls": 0,
                        }
                    cur_win = self._get_live_window(window)
                    cur_gen = self._get_window_generation(cur_win)
                    cur_hwnd = int((cur_win or {}).get("hwnd") or 0)
                    is_win_sens, w_code, w_detail = detect_sensitive_context(
                        window=cur_win, sensitive_keywords=self._get_sensitive_keywords()
                    )
                    if is_win_sens:
                        self._clear_ephemeral_locked(reason="sensitive_window_mid_run", skill_id=sid)
                        return {
                            "ok": False,
                            "blocked": True,
                            "aborted": True,
                            "status": "blocked",
                            "error_code": "sensitive_context_blocked",
                            "error": f"执行中检测到敏感窗口（{w_code}: {w_detail}），已立即中止。",
                            "steps_results": step_results,
                            "model_calls": 0,
                        }
                    scope_ok, scope_reason = _window_matches_scope(skill.get("scope") or {}, cur_win)
                    if not scope_ok or (entry_hwnd and cur_hwnd != entry_hwnd) or cur_gen != entry_gen:
                        self._demote_skill_locked(
                            sid,
                            reason=f"scope_drift:{scope_reason or 'window_or_generation_changed'}",
                            target_max_level=2,
                        )
                        self._clear_ephemeral_locked(reason="scope_drift", skill_id=sid)
                        cur_sk_ref = self._teaching._skills.get(sid)
                        cur_lvl = int((cur_sk_ref.get("proficiency") or {}).get("level", 1)) if cur_sk_ref else 0
                        return {
                            "ok": False,
                            "blocked": True,
                            "aborted": True,
                            "status": "aborted",
                            "demoted": True,
                            "proficiency_level": cur_lvl,
                            "error_code": "scope_drift",
                            "error": f"执行期间窗口/应用或代际发生漂移（{scope_reason or 'focus_or_generation_changed'}），已自动降级并中止。",
                            "steps_results": step_results,
                            "model_calls": 0,
                        }

                    # High-risk iron law: ALWAYS require explicit per-step confirmation even at Lv.4!
                    is_hr, hr_reasons = _is_step_high_risk(step, window=cur_win, params=clean_params)
                    trusted_probe = _step_has_trusted_local_probe(step)
                    needs_step_confirm = False
                    confirm_reason = ""
                    if is_hr:
                        needs_step_confirm = approved_step_id != step_id
                        confirm_reason = f"高风险步骤强制确认（{', '.join(hr_reasons)}）"
                    elif level >= 3 and not trusted_probe and not plan_confirmed_for_run:
                        needs_step_confirm = approved_step_id != step_id
                        confirm_reason = "该步骤缺少可信本地核验探针，需人工确认后执行"

                    if needs_step_confirm:
                        c_id = f"stepc_{uuid.uuid4().hex[:12]}"
                        if len(self._pending_step_confirms) >= MAX_PENDING_STEP_CONFIRMS:
                            oldest = next(iter(self._pending_step_confirms))
                            self._pending_step_confirms.pop(oldest, None)
                        self._pending_step_confirms[c_id] = {
                            "confirm_id": c_id,
                            "run_id": run_id,
                            "skill_id": sid,
                            "skill_revision": skill_rev,
                            "step_id": step_id,
                            "step_index": idx,
                            "exec_epoch": entry_epoch,
                            "window_hwnd": cur_hwnd,
                            "window_generation": cur_gen,
                            "params": dict(clean_params),
                            "plan_confirmed": plan_confirmed_for_run,
                            "step_results": deepcopy(step_results),
                            "expires_at": time.monotonic() + STEP_CONFIRM_TTL_S,
                        }
                        self._active_runs.pop(run_id, None)
                        return {
                            "ok": False,
                            "status": "need_confirm",
                            "requires_confirmation": True,
                            "high_risk_step": is_hr,
                            "proficiency_level": level,
                            "step_id": step_id,
                            "step_goal": step.get("goal", ""),
                            "step_confirm_id": c_id,
                            "risk_reasons": hr_reasons,
                            "error_code": "high_risk_confirmation_required" if is_hr else "unverified_step_confirmation_required",
                            "message": confirm_reason,
                            "steps_results": step_results,
                            "model_calls": 0,
                        }

                # Consume single-use per-step approval once we pass the gate
                if approved_step_id == step_id:
                    approved_step_id = ""

                # Execute Primary path locally (0 model calls!)
                t_step0 = time.perf_counter()
                prim_res, prim_eff, prim_side_effect = self._execute_single_path(
                    step_prim=step.get("primary") or {},
                    step_meta=step,
                    params=clean_params,
                    window=cur_win,
                    confirmed_high_risk=is_hr,
                )
                prim_ms = round((time.perf_counter() - t_step0) * 1000.0, 3)

                with self._lock:
                    self._record_path_stat_locked(sid, step_id, "primary", prim_eff, prim_ms, persist=False)

                # Check if execution triggered human takeover or emergency stop
                if prim_res.get("paused_by_user") or prim_res.get("error_code") == "paused_by_user":
                    with self._lock:
                        self._demote_skill_locked(sid, reason="user_takeover_correction", target_max_level=2, is_takeover=True)
                        self._clear_ephemeral_locked(reason="human_takeover", skill_id=sid)
                        cur_sk_ref = self._teaching._skills.get(sid)
                        cur_lvl = int((cur_sk_ref.get("proficiency") or {}).get("level", 1)) if cur_sk_ref else 0
                    return {
                        "ok": False,
                        "aborted": True,
                        "paused_by_user": True,
                        "demoted": True,
                        "status": "paused_by_user",
                        "proficiency_level": cur_lvl,
                        "error_code": "paused_by_user",
                        "error": "执行中检测到用户接管，已立即停手、清理临时态并降级。",
                        "steps_results": step_results,
                        "model_calls": 0,
                    }

                if prim_res.get("aborted") or prim_res.get("error_code") == "emergency_stopped":
                    with self._lock:
                        self._clear_ephemeral_locked(reason="emergency_stopped", skill_id=sid)
                    return {
                        "ok": False,
                        "aborted": True,
                        "emergency_stopped": True,
                        "status": "emergency_stopped",
                        "error_code": "emergency_stopped",
                        "error": "执行中触发急停，已立即中止并清理临时态。",
                        "steps_results": step_results,
                        "model_calls": 0,
                    }

                # Handle UNKNOWN / STALE / PENDING strictly: NO silent retry, NO fallback, auto-demote!
                if prim_eff in ("UNKNOWN", "STALE", "PENDING"):
                    all_locally_verified = False
                    step_results.append(
                        {
                            "step_id": step_id,
                            "path": "primary",
                            "effect_status": prim_eff,
                            "duration_ms": prim_ms,
                            "fallback_used": False,
                            "auto_retry": False,
                        }
                    )
                    # If Lv.3/Lv.4 or STALE -> auto-demote and halt immediately!
                    with self._lock:
                        demoted = False
                        if level >= 3 or prim_eff == "STALE":
                            self._demote_skill_locked(
                                sid,
                                reason=f"local_verification_{prim_eff.lower()}",
                                target_max_level=2,
                            )
                            demoted = True
                        self._record_unverified_or_unknown_locked(sid, prim_eff)
                        self._active_runs.pop(run_id, None)
                        cur_sk_ref = self._teaching._skills.get(sid)
                        cur_lvl = int((cur_sk_ref.get("proficiency") or {}).get("level", 1)) if cur_sk_ref else 0
                    return {
                        "ok": False,
                        "status": "unverified_halted",
                        "effect_status": prim_eff,
                        "result_unknown": True,
                        "auto_retry": False,
                        "demoted": demoted,
                        "proficiency_level": cur_lvl,
                        "error_code": f"local_verification_{prim_eff.lower()}",
                        "error": f"本地核验返回 {prim_eff}，禁止静默重试或回放，已中止执行。",
                        "steps_results": step_results,
                        "model_calls": 0,
                    }

                if prim_eff == "SUCCESS":
                    step_results.append(
                        {
                            "step_id": step_id,
                            "path": "primary",
                            "effect_status": "SUCCESS",
                            "duration_ms": prim_ms,
                            "fallback_used": False,
                        }
                    )
                    continue

                # prim_eff == "FAILED": ONLY Lv.4 under strict 6-condition gate may try ONE safe fallback!
                fallback_attempted = False
                fallback_succeeded = False
                fallback_block_reason = ""
                if level == 4 and not is_hr and prim_side_effect is False:
                    candidates = [fb for fb in (step.get("fallback") or []) if isinstance(fb, dict)]
                    eligible_fb: Optional[Dict[str, Any]] = None
                    for fb in candidates:
                        safe_ok, safe_reason = _fallback_is_safe_and_reversible(fb, window=cur_win)
                        if not safe_ok:
                            fallback_block_reason = safe_reason
                            continue
                        if not _target_matches_step(step, fb):
                            fallback_block_reason = "fallback_target_mismatch"
                            continue
                        eligible_fb = fb
                        break

                    if eligible_fb is not None:
                        # Re-verify live focus, scope, authorization, stop/takeover & generation BEFORE fallback!
                        with self._lock:
                            recheck_stop, recheck_msg = self._check_stop_or_takeover_locked()
                            fb_win = self._get_live_window(window)
                            fb_gen = self._get_window_generation(fb_win)
                            fb_hwnd = int((fb_win or {}).get("hwnd") or 0)
                            fb_scope_ok, fb_scope_reason = _window_matches_scope(skill.get("scope") or {}, fb_win)
                            fb_auth_ok = True
                            try:
                                self._check_authorized_locked()
                            except ValueError:
                                fb_auth_ok = False
                            fb_sens, _, _ = detect_sensitive_context(
                                window=fb_win, sensitive_keywords=self._get_sensitive_keywords()
                            )
                            reverify_ok = (
                                recheck_stop is None
                                and fb_auth_ok
                                and not fb_sens
                                and self._exec_epoch == entry_epoch
                                and fb_scope_ok
                                and (not entry_hwnd or fb_hwnd == entry_hwnd)
                                and fb_gen == entry_gen
                            )
                        if not reverify_ok:
                            with self._lock:
                                self._demote_skill_locked(
                                    sid,
                                    reason=f"fallback_reverify_failed:{recheck_stop or fb_scope_reason or 'focus_or_gen_changed'}",
                                    target_max_level=2,
                                )
                                self._clear_ephemeral_locked(reason="fallback_reverify_failed", skill_id=sid)
                                cur_sk_ref = self._teaching._skills.get(sid)
                                cur_lvl = int((cur_sk_ref.get("proficiency") or {}).get("level", 1)) if cur_sk_ref else 0
                            return {
                                "ok": False,
                                "aborted": True,
                                "demoted": True,
                                "status": "aborted",
                                "effect_status": "STALE",
                                "proficiency_level": cur_lvl,
                                "error_code": "fallback_reverify_failed",
                                "error": "备用方案执行前重验焦点/代际/授权失败，已禁止切换并自动降级。",
                                "steps_results": step_results,
                                "model_calls": 0,
                            }

                        # Execute at most ONE safe fallback (never replay primary!)
                        fallback_attempted = True
                        any_fallback_used = True
                        fb_id = str(eligible_fb.get("fallback_id") or "fb_1")
                        t_fb0 = time.perf_counter()
                        fb_res, fb_eff, _ = self._execute_single_path(
                            step_prim=eligible_fb.get("primary") or {},
                            step_meta=eligible_fb,
                            params=clean_params,
                            window=fb_win,
                            confirmed_high_risk=False,
                        )
                        fb_ms = round((time.perf_counter() - t_fb0) * 1000.0, 3)
                        with self._lock:
                            self._record_path_stat_locked(sid, step_id, fb_id, fb_eff, fb_ms, persist=False)
                            if fb_eff == "SUCCESS":
                                self._maybe_generate_optimization_suggestion_locked(sid, step_id, fb_id)

                        if fb_res.get("paused_by_user") or fb_res.get("error_code") == "paused_by_user":
                            with self._lock:
                                self._demote_skill_locked(
                                    sid, reason="user_takeover_correction", target_max_level=2, is_takeover=True
                                )
                                self._clear_ephemeral_locked(reason="human_takeover", skill_id=sid)
                                cur_sk_ref = self._teaching._skills.get(sid)
                                cur_lvl = int((cur_sk_ref.get("proficiency") or {}).get("level", 1)) if cur_sk_ref else 0
                            return {
                                "ok": False,
                                "aborted": True,
                                "paused_by_user": True,
                                "demoted": True,
                                "status": "paused_by_user",
                                "fallback_attempted": True,
                                "proficiency_level": cur_lvl,
                                "error_code": "paused_by_user",
                                "error": "备用方案执行中检测到用户接管，已立即停手、清理临时态并降级。",
                                "steps_results": step_results,
                                "model_calls": 0,
                            }

                        if fb_res.get("aborted") or fb_res.get("error_code") == "emergency_stopped":
                            with self._lock:
                                self._clear_ephemeral_locked(reason="emergency_stopped", skill_id=sid)
                            return {
                                "ok": False,
                                "aborted": True,
                                "emergency_stopped": True,
                                "status": "emergency_stopped",
                                "fallback_attempted": True,
                                "error_code": "emergency_stopped",
                                "error": "备用方案执行中触发急停，已立即中止并清理临时态。",
                                "steps_results": step_results,
                                "model_calls": 0,
                            }

                        if fb_eff in ("UNKNOWN", "STALE", "PENDING"):
                            step_results.append(
                                {
                                    "step_id": step_id,
                                    "path": fb_id,
                                    "primary_effect_status": "FAILED",
                                    "effect_status": fb_eff,
                                    "duration_ms": fb_ms,
                                    "fallback_used": True,
                                    "fallback_attempts": 1,
                                    "auto_retry": False,
                                }
                            )
                            with self._lock:
                                self._demote_skill_locked(
                                    sid,
                                    reason=f"fallback_local_verification_{fb_eff.lower()}",
                                    target_max_level=2,
                                )
                                self._record_unverified_or_unknown_locked(sid, fb_eff)
                                self._active_runs.pop(run_id, None)
                                cur_sk_ref = self._teaching._skills.get(sid)
                                cur_lvl = int((cur_sk_ref.get("proficiency") or {}).get("level", 1)) if cur_sk_ref else 0
                            return {
                                "ok": False,
                                "status": "unverified_halted",
                                "effect_status": fb_eff,
                                "result_unknown": True,
                                "auto_retry": False,
                                "fallback_attempted": True,
                                "demoted": True,
                                "proficiency_level": cur_lvl,
                                "error_code": f"local_verification_{fb_eff.lower()}",
                                "error": f"备用方案本地核验返回 {fb_eff}，已自动降级并中止，禁止重试。",
                                "steps_results": step_results,
                                "model_calls": 0,
                            }

                        if fb_eff == "SUCCESS":
                            fallback_succeeded = True
                            step_results.append(
                                {
                                    "step_id": step_id,
                                    "path": fb_id,
                                    "primary_effect_status": "FAILED",
                                    "effect_status": "SUCCESS",
                                    "duration_ms": fb_ms,
                                    "primary_duration_ms": prim_ms,
                                    "fallback_used": True,
                                    "fallback_attempts": 1,
                                }
                            )
                            continue
                        else:
                            step_results.append(
                                {
                                    "step_id": step_id,
                                    "path": fb_id,
                                    "primary_effect_status": "FAILED",
                                    "effect_status": fb_eff,
                                    "duration_ms": fb_ms,
                                    "fallback_used": True,
                                    "fallback_attempts": 1,
                                    "auto_retry": False,
                                }
                            )
                else:
                    if level < 4:
                        fallback_block_reason = "proficiency_below_lv4"
                    elif is_hr:
                        fallback_block_reason = "high_risk_no_auto_fallback"
                    elif prim_side_effect is not False:
                        fallback_block_reason = "residual_side_effect_present"

                if not fallback_succeeded:
                    if not fallback_attempted:
                        step_results.append(
                            {
                                "step_id": step_id,
                                "path": "primary",
                                "effect_status": "FAILED",
                                "duration_ms": prim_ms,
                                "fallback_used": False,
                                "fallback_skipped_reason": fallback_block_reason,
                                "auto_retry": False,
                            }
                        )
                    with self._lock:
                        demoted, new_lvl = self._record_verified_failure_locked(
                            sid,
                            reason=f"step_failed:{step_id}" + (":fallback_failed" if fallback_attempted else ""),
                        )
                        self._active_runs.pop(run_id, None)
                    return {
                        "ok": False,
                        "status": "failed",
                        "effect_status": "FAILED",
                        "auto_retry": False,
                        "fallback_attempted": fallback_attempted,
                        "fallback_skipped_reason": fallback_block_reason,
                        "demoted": demoted,
                        "proficiency_level": new_lvl,
                        "error_code": "step_execution_failed",
                        "error": f"步骤 {step_id} 执行失败（未重放主路径）。",
                        "steps_results": step_results,
                        "model_calls": 0,
                    }

            # All steps succeeded with trusted local verification!
            total_ms = round((time.perf_counter() - t_run_start) * 1000.0, 3)
            with self._lock:
                if (
                    self._exec_epoch != entry_epoch
                    or run_id not in self._active_runs
                    or sid not in self._teaching._skills
                ):
                    self._active_runs.pop(run_id, None)
                    return {
                        "ok": False,
                        "aborted": True,
                        "status": "aborted",
                        "error_code": "execution_revoked",
                        "error": "技能执行在收尾前已被撤权、删除或中止，未计入熟练度升级。",
                        "steps_results": step_results,
                        "model_calls": 0,
                    }
                self._active_runs.pop(run_id, None)
                promoted, old_lvl, new_lvl, promo_reason = self._record_verified_success_locked(
                    sid,
                    scope_matched=True,
                    locally_verified=all_locally_verified,
                )
                sk_now = deepcopy(self._teaching._skills[sid])
            self._notify_changed()
            return {
                "ok": True,
                "status": "done",
                "effect_status": "SUCCESS",
                "skill_id": sid,
                "run_id": run_id,
                "duration_ms": total_ms,
                "fallback_used": any_fallback_used,
                "promoted": promoted,
                "previous_level": old_lvl,
                "proficiency_level": new_lvl,
                "proficiency_label": PROFICIENCY_LABELS.get(new_lvl, ""),
                "promotion_reason": promo_reason,
                "steps_results": step_results,
                "pending_suggestions": [
                    s for s in (sk_now.get("optimization_suggestions") or []) if s.get("status") == "pending"
                ],
                "model_calls": 0,
            }
        finally:
            with self._lock:
                self._active_runs.pop(run_id, None)

    def _execute_single_path(
        self,
        *,
        step_prim: Dict[str, Any],
        step_meta: Dict[str, Any],
        params: Dict[str, str],
        window: Optional[Dict[str, Any]],
        confirmed_high_risk: bool,
    ) -> Tuple[Dict[str, Any], str, bool]:
        """Execute one semantic step locally via UIA/structured rule + D6 local verification.

        Returns `(raw_receipt, verified_effect_status, has_residual_side_effect)`.
        Fail-closed: if `residual_side_effect` is not explicitly False on FAILED, assume True!
        """
        action_step, build_err = _build_local_action_step(
            step_prim,
            params=params,
            window=window,
            uia_locator=self._get_uia_locator(),
            step_goal=str(step_meta.get("goal") or ""),
        )
        if build_err or action_step is None:
            # Preflight build/UIA locator failure happens BEFORE any OS input -> zero residual side effect!
            return (
                {"ok": False, "error_code": build_err or "build_failed", "effect_status": "FAILED", "residual_side_effect": False},
                "FAILED",
                False,
            )

        if callable(self._local_step_executor):
            try:
                receipt = self._local_step_executor(action_step, window) or {}
            except Exception as exc:
                return (
                    {"ok": False, "error_code": "executor_exception", "error": str(exc), "effect_status": "UNKNOWN"},
                    "UNKNOWN",
                    True,
                )
        elif self._desktop_actions is not None:
            bbox = (window or {}).get("rect")
            step_for_act = {**action_step, "confirmed": True} if confirmed_high_risk else dict(action_step)
            try:
                receipt = self._desktop_actions.desktop_act(
                    [step_for_act],
                    explicit_bbox=bbox,
                    explicit_scope="window",
                ) or {}
            except Exception as exc:
                return (
                    {"ok": False, "error_code": "desktop_act_exception", "error": str(exc), "effect_status": "UNKNOWN"},
                    "UNKNOWN",
                    True,
                )
        else:
            return (
                {"ok": False, "error_code": "no_local_executor", "effect_status": "UNKNOWN"},
                "UNKNOWN",
                True,
            )

        if receipt.get("aborted") or receipt.get("error_code") == "emergency_stopped":
            return receipt, "STALE", True
        if receipt.get("paused_by_user") or receipt.get("error_code") == "paused_by_user":
            return receipt, "STALE", True

        # Local condition verification (NEVER trust prose/model "done" alone!)
        if callable(self._local_probe_verifier):
            try:
                eff = str(self._local_probe_verifier(step_meta, receipt, window) or "UNKNOWN").upper()
            except Exception:
                eff = "UNKNOWN"
        else:
            # Check D6 effect_status; require trusted local probe for SUCCESS
            eff = effect_status(receipt)
            if eff == "SUCCESS" and not _step_has_trusted_local_probe(step_meta):
                eff = "UNKNOWN"
            elif eff == "UNKNOWN" and receipt.get("ok") is False and receipt.get("error_code"):
                # Explicit local preflight/execution failure code without ambiguous state
                if receipt.get("effect_status") == "FAILED":
                    eff = "FAILED"

        if eff not in ("SUCCESS", "FAILED", "PENDING", "UNKNOWN", "STALE"):
            eff = "UNKNOWN"

        # Fail-closed residual side-effect determination:
        # Only False when explicitly attested clean (e.g., preflight failure before OS injection).
        if eff == "FAILED":
            if receipt.get("residual_side_effect") is False or receipt.get("side_effect_committed") is False:
                has_side_effect = False
            else:
                has_side_effect = True
        else:
            has_side_effect = eff != "SUCCESS"

        return receipt, eff, has_side_effect

    # ── 3. Proficiency Transitions, Path Stats & Optimization Suggestions ──

    def record_unverified_model_done(self, skill_id: str) -> Dict[str, Any]:
        """Record a model self-reported 'done' without trusted local verification: NEVER promotes!"""
        with self._lock:
            self._check_authorized_locked()
            sid = str(skill_id or "").strip()
            if sid not in self._teaching._skills:
                raise ValueError(f"未找到技能：{sid}")
            new_skills = deepcopy(self._teaching._skills)
            sk = new_skills[sid]
            self._ensure_d8_fields_in_memory(sk)
            prof = sk["proficiency"]
            prof["unverified_done_runs"] = int(prof.get("unverified_done_runs", 0)) + 1
            prof["last_run_status"] = "model_done_unverified"
            prof["last_run_at"] = round(time.time(), 3)
            self._persist_skills_locked(new_skills)
            self._teaching._skills = new_skills
            lvl = int(prof["level"])
        return {
            "ok": True,
            "promoted": False,
            "proficiency_level": lvl,
            "reason": "model_done_not_locally_verified",
        }

    def record_takeover_correction(self, skill_id: str, *, reason: str = "user_takeover_correction") -> Dict[str, Any]:
        """External hook when user takes over or corrects a skill: auto-demotes & clears ephemeral state."""
        with self._lock:
            self._check_authorized_locked()
            sid = str(skill_id or "").strip()
            if sid not in self._teaching._skills:
                raise ValueError(f"未找到技能：{sid}")
            old_lvl = int((self._teaching._skills[sid].get("proficiency") or {}).get("level", 1))
            demoted = self._demote_skill_locked(sid, reason=reason, target_max_level=2, is_takeover=True)
            self._clear_ephemeral_locked(reason="takeover_correction", skill_id=sid)
            new_lvl = int(self._teaching._skills[sid]["proficiency"]["level"])
        self._notify_changed()
        return {
            "ok": True,
            "skill_id": sid,
            "demoted": demoted,
            "previous_level": old_lvl,
            "proficiency_level": new_lvl,
            "reason": _clean_text(reason, 80),
        }

    def _record_verified_success_locked(
        self,
        skill_id: str,
        *,
        scope_matched: bool,
        locally_verified: bool,
    ) -> Tuple[bool, int, int, str]:
        if skill_id not in self._teaching._skills:
            return False, 0, 0, "skill_removed"
        new_skills = deepcopy(self._teaching._skills)
        sk = new_skills[skill_id]
        self._ensure_d8_fields_in_memory(sk)
        prof = sk["proficiency"]
        old_lvl = int(prof.get("level", 1))
        now = round(time.time(), 3)

        if not locally_verified or not scope_matched:
            prof["unverified_done_runs"] = int(prof.get("unverified_done_runs", 0)) + 1
            prof["last_run_status"] = "unverified"
            prof["last_run_at"] = now
            self._persist_skills_locked(new_skills)
            self._teaching._skills = new_skills
            return False, old_lvl, old_lvl, "not_eligible_for_promotion"

        prof["verified_success_runs"] = int(prof.get("verified_success_runs", 0)) + 1
        prof["consecutive_verified_successes"] = int(prof.get("consecutive_verified_successes", 0)) + 1
        prof["consecutive_failures"] = 0
        # Decay recent_takeovers only after clean consecutive locally-verified successes
        if int(prof.get("recent_takeovers", 0)) > 0 and prof["consecutive_verified_successes"] >= LV3_MIN_CONSECUTIVE_SUCCESSES:
            prof["recent_takeovers"] = max(0, int(prof["recent_takeovers"]) - 1)
        prof["last_run_status"] = "verified_success"
        prof["last_run_at"] = now

        earned = _max_earned_proficiency_level(sk, prof)
        # Progressive step-by-step promotion (at most +1 level per verified run)
        new_lvl = min(old_lvl + 1, earned) if earned > old_lvl else old_lvl
        promoted = new_lvl > old_lvl
        promo_reason = ""
        if promoted:
            prof["level"] = new_lvl
            prof["label"] = PROFICIENCY_LABELS[new_lvl]
            promo_reason = f"promoted_lv{old_lvl}_to_lv{new_lvl}"
            prof["last_promotion_reason"] = promo_reason
            sk["autonomous_execution_enabled"] = bool(new_lvl >= 3 and _skill_has_locally_verifiable_low_risk_step(sk))
            self._append_revision(
                sk,
                change_type="proficiency_promoted",
                summary=f"熟练度升级：Lv.{old_lvl} -> Lv.{new_lvl}",
                now=now,
            )
        else:
            sk["autonomous_execution_enabled"] = bool(old_lvl >= 3 and _skill_has_locally_verifiable_low_risk_step(sk))

        self._persist_skills_locked(new_skills)
        self._teaching._skills = new_skills
        return promoted, old_lvl, new_lvl, promo_reason

    def _record_verified_failure_locked(self, skill_id: str, *, reason: str) -> Tuple[bool, int]:
        if skill_id not in self._teaching._skills:
            return False, 0
        new_skills = deepcopy(self._teaching._skills)
        sk = new_skills[skill_id]
        self._ensure_d8_fields_in_memory(sk)
        prof = sk["proficiency"]
        old_lvl = int(prof.get("level", 1))
        now = round(time.time(), 3)

        prof["verified_failure_runs"] = int(prof.get("verified_failure_runs", 0)) + 1
        prof["consecutive_failures"] = int(prof.get("consecutive_failures", 0)) + 1
        prof["consecutive_verified_successes"] = 0
        prof["last_run_status"] = "verified_failure"
        prof["last_run_at"] = now

        new_lvl = old_lvl
        demoted = False
        if prof["consecutive_failures"] >= CONSECUTIVE_FAILURE_DEMOTE_THRESHOLD:
            new_lvl = 2 if old_lvl >= 3 else 1
            if new_lvl < old_lvl:
                demoted = True
                prof["level"] = new_lvl
                prof["label"] = PROFICIENCY_LABELS[new_lvl]
                prof["demotion_count"] = int(prof.get("demotion_count", 0)) + 1
                prof["last_demotion_reason"] = _clean_text(f"consecutive_failures:{reason}", 80)
                sk["autonomous_execution_enabled"] = False
                self._append_revision(
                    sk,
                    change_type="proficiency_demoted",
                    summary=f"连续失败自动降级：Lv.{old_lvl} -> Lv.{new_lvl}",
                    now=now,
                )
        self._persist_skills_locked(new_skills)
        self._teaching._skills = new_skills
        return demoted, new_lvl

    def _record_unverified_or_unknown_locked(self, skill_id: str, eff: str) -> None:
        if skill_id not in self._teaching._skills:
            return
        new_skills = deepcopy(self._teaching._skills)
        sk = new_skills[skill_id]
        self._ensure_d8_fields_in_memory(sk)
        prof = sk["proficiency"]
        prof["unknown_or_stale_runs"] = int(prof.get("unknown_or_stale_runs", 0)) + 1
        prof["consecutive_verified_successes"] = 0
        prof["last_run_status"] = f"local_{eff.lower()}"
        prof["last_run_at"] = round(time.time(), 3)
        self._persist_skills_locked(new_skills)
        self._teaching._skills = new_skills

    def _demote_skill_locked(
        self,
        skill_id: str,
        *,
        reason: str,
        target_max_level: int = 2,
        is_takeover: bool = False,
    ) -> bool:
        if skill_id not in self._teaching._skills:
            return False
        new_skills = deepcopy(self._teaching._skills)
        sk = new_skills[skill_id]
        self._ensure_d8_fields_in_memory(sk)
        prof = sk["proficiency"]
        old_lvl = int(prof.get("level", 1))
        now = round(time.time(), 3)

        prof["consecutive_verified_successes"] = 0
        if is_takeover:
            prof["takeover_corrections"] = int(prof.get("takeover_corrections", 0)) + 1
            prof["recent_takeovers"] = int(prof.get("recent_takeovers", 0)) + 1
            if old_lvl <= 2 and prof["recent_takeovers"] >= 2:
                target_max_level = 1

        new_lvl = min(old_lvl, max(1, int(target_max_level)))
        demoted = new_lvl < old_lvl
        safe_reason = _clean_text(reason, 80) or "policy_demote"
        if detect_sensitive_context(texts=(safe_reason,), sensitive_keywords=self._get_sensitive_keywords())[0]:
            safe_reason = "sensitive_context_demote"
        if demoted:
            prof["level"] = new_lvl
            prof["label"] = PROFICIENCY_LABELS[new_lvl]
            prof["demotion_count"] = int(prof.get("demotion_count", 0)) + 1
            prof["last_demotion_reason"] = safe_reason
            sk["autonomous_execution_enabled"] = False
            self._append_revision(
                sk,
                change_type="proficiency_demoted",
                summary=f"异常自动降级（{safe_reason[:48]}）：Lv.{old_lvl} -> Lv.{new_lvl}",
                now=now,
            )
        self._persist_skills_locked(new_skills)
        self._teaching._skills = new_skills
        return demoted

    def _record_path_stat_locked(
        self,
        skill_id: str,
        step_id: str,
        path_key: str,
        eff: str,
        duration_ms: float,
        *,
        persist: bool = True,
    ) -> None:
        if skill_id not in self._teaching._skills:
            return
        if persist:
            new_skills = deepcopy(self._teaching._skills)
            sk = new_skills[skill_id]
        else:
            sk = self._teaching._skills[skill_id]
        self._ensure_d8_fields_in_memory(sk)
        p_stats = sk.setdefault("path_stats", {})
        step_map = p_stats.setdefault(step_id, {})
        st = step_map.setdefault(path_key, _default_path_stat())

        if eff == "SUCCESS":
            st["success_count"] = int(st.get("success_count", 0)) + 1
        elif eff == "FAILED":
            st["failure_count"] = int(st.get("failure_count", 0)) + 1
        else:
            st["unknown_count"] = int(st.get("unknown_count", 0)) + 1

        total_obs = int(st["success_count"]) + int(st["failure_count"]) + int(st["unknown_count"])
        st["total_duration_ms"] = round(float(st.get("total_duration_ms", 0.0)) + max(0.0, float(duration_ms)), 3)
        st["avg_duration_ms"] = round(st["total_duration_ms"] / max(1, total_obs), 3)
        st["last_status"] = eff

        if persist:
            self._persist_skills_locked(new_skills)
            self._teaching._skills = new_skills

    def record_path_observation(
        self,
        skill_id: str,
        step_id: str,
        path_key: str,
        *,
        effect_status_value: str,
        duration_ms: float,
    ) -> Dict[str, Any]:
        """Record a verified local path observation and check if an optimization suggestion should be emitted."""
        eff = str(effect_status_value or "UNKNOWN").upper()
        if eff not in ("SUCCESS", "FAILED", "PENDING", "UNKNOWN", "STALE"):
            eff = "UNKNOWN"
        with self._lock:
            self._check_authorized_locked()
            sid = str(skill_id or "").strip()
            if sid not in self._teaching._skills:
                raise ValueError(f"未找到技能：{sid}")
            self._record_path_stat_locked(sid, str(step_id), str(path_key), eff, float(duration_ms))
            sugg = None
            if path_key != "primary" and eff == "SUCCESS":
                sugg = self._maybe_generate_optimization_suggestion_locked(sid, str(step_id), str(path_key))
            return {
                "ok": True,
                "path_stats": deepcopy((self._teaching._skills[sid].get("path_stats") or {}).get(str(step_id), {})),
                "suggestion_created": sugg,
            }

    def _maybe_generate_optimization_suggestion_locked(
        self,
        skill_id: str,
        step_id: str,
        fallback_id: str,
    ) -> Optional[Dict[str, Any]]:
        """Generate a PENDING user-confirmable suggestion ONLY (never auto-rewrites default primary)."""
        sk = self._teaching._skills.get(skill_id)
        if sk is None:
            return None
        step = next((s for s in (sk.get("steps") or []) if s.get("step_id") == step_id), None)
        if step is None:
            return None
        # High-risk steps/fallbacks MUST NEVER receive automatic replacement suggestions!
        if _is_step_high_risk(step)[0]:
            return None
        fb = next((f for f in (step.get("fallback") or []) if f.get("fallback_id") == fallback_id), None)
        if fb is None:
            return None
        safe_ok, _ = _fallback_is_safe_and_reversible(fb)
        if not safe_ok or not _target_matches_step(step, fb):
            return None

        step_stats = (sk.get("path_stats") or {}).get(step_id) or {}
        p_st = step_stats.get("primary") or _default_path_stat()
        f_st = step_stats.get(fallback_id) or _default_path_stat()

        f_succ = int(f_st.get("success_count", 0))
        f_fail = int(f_st.get("failure_count", 0))
        p_succ = int(p_st.get("success_count", 0))
        p_fail = int(p_st.get("failure_count", 0))
        if f_succ < 2 or f_fail > 0:
            return None

        f_rate = f_succ / max(1, f_succ + f_fail)
        p_rate = p_succ / max(1, p_succ + p_fail) if (p_succ + p_fail) > 0 else 0.0
        f_avg = float(f_st.get("avg_duration_ms", 0.0))
        p_avg = float(p_st.get("avg_duration_ms", 0.0))

        more_stable = f_rate > p_rate and p_fail >= 1
        faster_and_stable = f_rate >= p_rate and p_avg > 0.0 and f_avg < p_avg * 0.85
        if not (more_stable or faster_and_stable):
            return None

        new_skills = deepcopy(self._teaching._skills)
        sk_mut = new_skills[skill_id]
        suggs = list(sk_mut.get("optimization_suggestions") or [])
        # Avoid duplicating an already pending suggestion for the same step & fallback
        for existing in suggs:
            if (
                existing.get("status") == "pending"
                and existing.get("step_id") == step_id
                and existing.get("candidate_fallback_id") == fallback_id
            ):
                return deepcopy(existing)

        sugg_id = f"opt_{uuid.uuid4().hex[:10]}"
        suggestion = {
            "suggestion_id": sugg_id,
            "step_id": step_id,
            "candidate_fallback_id": fallback_id,
            "status": "pending",
            "requires_user_confirmation": True,
            "auto_applied": False,
            "risk_level": "low",
            "reason": "备用路径更稳定且更快" if (more_stable and faster_and_stable) else (
                "备用路径成功率高于主路径" if more_stable else "备用路径平均耗时显著低于主路径"
            ),
            "primary_stats": deepcopy(p_st),
            "candidate_stats": deepcopy(f_st),
            "created_at": round(time.time(), 3),
        }
        suggs.append(suggestion)
        sk_mut["optimization_suggestions"] = suggs[-MAX_SUGGESTIONS_PER_SKILL:]
        self._persist_skills_locked(new_skills)
        self._teaching._skills = new_skills
        return deepcopy(suggestion)

    def apply_optimization_suggestion(
        self,
        skill_id: str,
        suggestion_id: str,
        *,
        confirmed: Any = False,
    ) -> Dict[str, Any]:
        """Promote a suggested low-risk fallback to primary ONLY upon strict `confirmed is True`."""
        if confirmed is not True:
            raise ValueError("必须由用户显式确认（confirmed=True）才能应用路径优化建议，默认路径未修改。")
        with self._lock:
            self._check_authorized_locked()
            sid = str(skill_id or "").strip()
            if sid not in self._teaching._skills:
                raise ValueError(f"未找到技能：{sid}")
            new_skills = deepcopy(self._teaching._skills)
            sk = new_skills[sid]
            self._ensure_d8_fields_in_memory(sk)
            sugg = next(
                (s for s in (sk.get("optimization_suggestions") or []) if s.get("suggestion_id") == suggestion_id),
                None,
            )
            if sugg is None or sugg.get("status") != "pending":
                raise ValueError(f"未找到待确认的优化建议：{suggestion_id}")

            step_id = sugg["step_id"]
            fb_id = sugg["candidate_fallback_id"]
            step = next((st for st in (sk.get("steps") or []) if st.get("step_id") == step_id), None)
            if step is None:
                raise ValueError(f"待优化步骤不存在：{step_id}")
            if _is_step_high_risk(step)[0]:
                raise ValueError("高风险步骤禁止路径优化替换。")
            fb_idx = next((i for i, f in enumerate(step.get("fallback") or []) if f.get("fallback_id") == fb_id), -1)
            if fb_idx < 0:
                raise ValueError(f"待应用备用路径不存在：{fb_id}")
            fb = step["fallback"][fb_idx]
            safe_ok, safe_reason = _fallback_is_safe_and_reversible(fb)
            if not safe_ok:
                raise ValueError(f"候选路径不符合低风险安全要求，拒绝替换（{safe_reason}）。")
            if not _target_matches_step(step, fb):
                raise ValueError("候选路径与原步骤目标不一致，拒绝替换。")

            # Swap old primary into fallback list and promote confirmed fallback to primary
            old_primary = {
                "fallback_id": f"fb_{uuid.uuid4().hex[:8]}",
                "goal": step["goal"],
                "primary": deepcopy(step["primary"]),
                "success_condition": deepcopy(step["success_condition"]),
                "risk_level": "low",
                "requires_confirmation": False,
                "allow_auto_execute": False,
                "user_confirmed_fallback": True,
            }
            step["primary"] = deepcopy(fb["primary"])
            step["success_condition"] = deepcopy(fb["success_condition"])
            if fb.get("goal"):
                step["goal"] = fb["goal"]
            step["fallback"][fb_idx] = old_primary
            p_stats = sk.get("path_stats")
            if isinstance(p_stats, dict) and isinstance(p_stats.get(step_id), dict):
                st_map = p_stats[step_id]
                old_p_stat = st_map.pop("primary", None)
                promoted_stat = st_map.pop(fb_id, None)
                if promoted_stat is not None:
                    st_map["primary"] = promoted_stat
                if old_p_stat is not None:
                    st_map[old_primary["fallback_id"]] = old_p_stat

            now = round(time.time(), 3)
            sugg["status"] = "applied"
            sugg["applied_at"] = now
            self._append_revision(
                sk,
                change_type="optimization_applied",
                summary=f"用户确认应用步骤 {step_id} 路径优化（{fb_id}）",
                now=now,
            )
            self._clear_ephemeral_locked(reason="optimization_applied", skill_id=sid)
            self._persist_skills_locked(new_skills)
            self._teaching._skills = new_skills
            out = deepcopy(sk)
        self._notify_changed()
        return {"ok": True, "skill": out, "suggestion_id": suggestion_id}

    def dismiss_optimization_suggestion(self, skill_id: str, suggestion_id: str) -> Dict[str, Any]:
        with self._lock:
            self._check_authorized_locked()
            sid = str(skill_id or "").strip()
            if sid not in self._teaching._skills:
                raise ValueError(f"未找到技能：{sid}")
            new_skills = deepcopy(self._teaching._skills)
            sk = new_skills[sid]
            sugg = next(
                (s for s in (sk.get("optimization_suggestions") or []) if s.get("suggestion_id") == suggestion_id),
                None,
            )
            if sugg is None:
                raise ValueError(f"未找到优化建议：{suggestion_id}")
            sugg["status"] = "dismissed"
            sugg["dismissed_at"] = round(time.time(), 3)
            self._persist_skills_locked(new_skills)
            self._teaching._skills = new_skills
        self._notify_changed()
        return {"ok": True, "dismissed": True, "suggestion_id": suggestion_id}

    # ── 4. Revocation / Emergency Stop / Shutdown Cleanup ──

    def revoke_and_clear(self, *, reason: str = "revoked", shutdown: bool = False) -> Dict[str, Any]:
        """Immediately cancel and wipe all pending plans, step confirmations, and active runs."""
        with self._lock:
            stats = self._clear_ephemeral_locked(reason=reason)
            if shutdown:
                self._closed = True
        if not shutdown:
            self._notify_changed()
        return {"ok": True, "reason": str(reason), "shutdown": bool(shutdown), **stats}

    # ── 5. Unified Local Action Dispatcher (HTTP / WS same-origin only) ──

    def handle_action(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("请求体必须为 JSON 对象。")
        self._reject_forgery_payload(payload)
        op = str(payload.get("op") or payload.get("action") or "").strip().lower()
        if op == "status":
            return {"ok": True, **self.snapshot()}
        if op == "list":
            raw_min_lvl = payload.get("min_level")
            min_lvl_val: Optional[int] = None
            if raw_min_lvl is not None:
                if type(raw_min_lvl) is bool:
                    raise ValueError("min_level 必须为整数。")
                try:
                    min_lvl_val = int(raw_min_lvl)
                except (TypeError, ValueError) as exc:
                    raise ValueError("min_level 必须为整数。") from exc
            return self.list_skills(
                enabled_only=bool(payload.get("enabled_only", False)),
                app_name=str(payload.get("app_name") or ""),
                min_level=min_lvl_val,
                query=str(payload.get("query") or ""),
            )
        if op == "detail":
            return self.get_skill(str(payload.get("skill_id") or ""))
        if op == "set_enabled":
            return self.set_skill_enabled(
                str(payload.get("skill_id") or ""),
                enabled=payload.get("enabled"),
            )
        if op == "edit_metadata":
            return self.edit_skill_metadata(
                str(payload.get("skill_id") or ""),
                name=payload.get("name") if "name" in payload else None,
                description=payload.get("description") if "description" in payload else None,
                tags=payload.get("tags") if "tags" in payload else None,
                scope=payload.get("scope") if "scope" in payload else None,
                add_slot=payload.get("add_slot") if "add_slot" in payload else None,
                update_slot=payload.get("update_slot") if "update_slot" in payload else None,
                remove_slot_name=payload.get("remove_slot_name") if "remove_slot_name" in payload else None,
            )
        if op == "revisions":
            return self.get_skill_revisions(str(payload.get("skill_id") or ""))
        if op == "delete":
            return self.delete_skill(str(payload.get("skill_id") or ""))
        if op == "export":
            return self.export_skills(
                skill_id=str(payload["skill_id"]) if payload.get("skill_id") else None,
            )
        if op == "plan":
            if "window" in payload:
                raise ValueError("window_spoof_blocked: 规划接口不接受外部伪造窗口上下文，必须由本地实时核验。")
            return self.plan_skill_execution(
                str(payload.get("skill_id") or ""),
                params=payload.get("params") if isinstance(payload.get("params"), dict) else None,
            )
        if op == "execute":
            if "window" in payload:
                raise ValueError("window_spoof_blocked: 执行接口不接受外部伪造窗口上下文，必须由本地实时核验。")
            return self.execute_skill(
                str(payload.get("skill_id") or ""),
                params=payload.get("params") if isinstance(payload.get("params"), dict) else None,
                confirmed=payload.get("confirmed", False),
                plan_id=str(payload.get("plan_id") or ""),
                step_confirm_id=str(payload.get("step_confirm_id") or ""),
            )
        if op == "apply_optimization":
            return self.apply_optimization_suggestion(
                str(payload.get("skill_id") or ""),
                str(payload.get("suggestion_id") or ""),
                confirmed=payload.get("confirmed", False),
            )
        if op == "dismiss_optimization":
            return self.dismiss_optimization_suggestion(
                str(payload.get("skill_id") or ""),
                str(payload.get("suggestion_id") or ""),
            )
        if op == "takeover_correction":
            return self.record_takeover_correction(
                str(payload.get("skill_id") or ""),
                reason=str(payload.get("reason") or "user_takeover_correction"),
            )
        if op == "clear":
            return self.revoke_and_clear(reason=str(payload.get("reason") or "manual_clear"))
        raise ValueError(f"不支持的个人技能库操作：{op or '空'}")

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            self._prune_ephemeral_locked()
            summaries = [self._skill_summary(sk) for sk in self._teaching._skills.values()]
            return {
                "version": SKILL_LIBRARY_VERSION,
                "local_only": True,
                "closed": self._closed,
                "skill_count": len(summaries),
                "enabled_count": sum(1 for s in summaries if s["enabled"]),
                "autonomous_ready_count": sum(1 for s in summaries if s["enabled"] and s["proficiency_level"] >= 3),
                "pending_plans": len(self._pending_plans),
                "pending_step_confirms": len(self._pending_step_confirms),
                "active_runs": len(self._active_runs),
                "last_revoke_reason": self._last_revoke_reason,
                "skills": summaries,
            }
