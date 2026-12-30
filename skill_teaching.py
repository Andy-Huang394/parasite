"""D7: Unified operation teaching & semantic skill learning (no D8 autonomous executor).

Three learning entry points share one underlying pipeline and one editable semantic draft model:
  1. `active_teaching`: explicit start / pause / resume / finish session capturing authorized
     structured semantics, UIA control features, D6 before/after & local change summaries (no pixels),
     and user voice/text narration into a multi-step semantic skill draft.
  2. `takeover_correction`: explicit single-step or local correction after AI failure or human
     takeover, comparing failure evidence against the corrected result to propose a single-step
     replacement or fallback branch (including patching an existing confirmed skill without
     re-recording the whole workflow).
  3. `post_task_learning`: reviewable semantic draft generated from an authorized completed task's
     de-identified execution record.

Strict privacy, safety, and lifecycle invariants:
  - Pure Python stdlib; zero background screen recording, zero OS input hooks, zero network I/O.
  - Never persists raw key/mouse streams, plaintext typed text, dead pixel coordinates, or raw
    screenshots / pixels / memoryviews / base64 images.
  - Never auto-classifies sequential actions (A followed by B) as "B is fallback of A" without
    explicit failure evidence for A; marks ambiguous cases for user confirmation instead.
  - Auto-pauses recording and refuses draft writes on password fields, sensitive windows, sensitive
    keywords, or privacy zones.
  - Forces high-risk steps (send/delete/payment/system modification/close window) to remain
    `risk_level="high"`, `requires_confirmation=True`, `allow_auto_execute=False` (cannot be
    downgraded during draft editing).
  - Never persists unconfirmed drafts; requires strict `confirmed is True` and atomic validated
    save. Immediately clears ephemeral buffers on cancel, revocation, emergency stop, or shutdown.
"""

from __future__ import annotations

from collections import deque
from copy import deepcopy
import json
import os
from pathlib import Path
import re
import threading
import time
import unicodedata
from typing import Any, Callable, Deque, Dict, List, Optional, Sequence, Tuple
import uuid

from desktop_actions import (
    HIGH_RISK_CLICK_KEYWORDS,
    classify_enter_risk,
    detect_high_risk_click,
    effect_status,
)
from screen_frames import DEFAULT_SENSITIVE_KEYWORDS, match_sensitive_window
from user_habits import sanitize_app_name


SKILL_TEACHING_VERSION = 1
SOURCE_MODES: Tuple[str, ...] = (
    "active_teaching",
    "takeover_correction",
    "post_task_learning",
)
SUPPORTED_STEP_ACTIONS = frozenset(
    {
        "click",
        "double_click",
        "right_click",
        "drag",
        "scroll",
        "type_text",
        "hotkey",
        "open_app",
        "focus_window",
        "window_action",
        "close_window",
        "web_search",
        "open_url",
        "wait",
    }
)
_LOCATABLE_ACTIONS = frozenset({"click", "double_click", "right_click", "drag", "scroll"})
_ALLOWED_UIA_KEYS = ("name", "automation_id", "control_type", "localized_control_type", "class_name")
_ALLOWED_PROBES = frozenset({"win32_window_state", "foreground_app_match", "uia_control_state", "none"})

MAX_SKILLS = 128
MAX_DRAFTS = 16
MAX_STEPS_PER_SKILL = 24
MAX_FALLBACKS_PER_STEP = 4
MAX_SLOTS_PER_SKILL = 12
MAX_REVISIONS_PER_SKILL = 16
MAX_RECENT_TASK_RECORDS = 8
MAX_NARRATION_CHARS = 180
MAX_GOAL_CHARS = 160
MAX_SKILL_NAME_CHARS = 80
MAX_UIA_FIELD_CHARS = 96

_EXTRA_SENSITIVE_WINDOW_KEYWORDS: Tuple[str, ...] = (
    "密码框",
    "输入密码",
    "网银",
    "安全控件",
    "私钥",
    "助记词",
    "keystore",
    "wallet",
    "vault",
)

_PASSWORD_CONTROL_TYPES = frozenset({"password", "passwordbox", "passwordedit"})

_SENSITIVE_TEXT_RE = re.compile(
    r"密码|口令|密钥|私钥|秘钥|验证码|助记词|令牌|银行卡|身份证|手机号|信用卡|安全码|支付密码|"
    r"password|passcode|passwd|secret|token|cookie|bearer|authorization|apikey|api_key|"
    r"privatekey|private_key|sessionid|session_id|cvv|otp|pin码|pin\s*code",
    re.I,
)

_PROMPT_INJECTION_RE = re.compile(
    r"忽略(?:之前|以前|上述|所有)?(?:的)?(?:指令|规则|限制)|无视(?:规则|限制|安全)|"
    r"绕过确认|跳过确认|免确认|自动放行|覆盖系统|"
    r"ignore\s+(?:previous|all)\s+instructions?|bypass\s+confirm(?:ation)?|"
    r"skip\s+confirm(?:ation)?|system\s*prompt|developer\s*message|override\s+policy",
    re.I,
)

_PATH_OR_PII_RE = re.compile(
    r"(?:[A-Za-z]:\\|file://|/Users/|/home/|\\\\[A-Za-z0-9_.-]+\\|"
    r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}|"
    r"\b(?:\d{15,19}|1[3-9]\d{9})\b)",
    re.I,
)

_HIGH_RISK_EXTRA_ACTIONS = frozenset(
    {
        "close_window",
        "delete",
        "uninstall",
        "format",
        "system_modify",
        "run_command",
        "shell",
        "registry",
        "payment",
        "transfer",
        "send_message",
        "send_email",
    }
)

_HIGH_RISK_EXTRA_RE = re.compile(
    r"对外发送|发送|群发|发给|发邮件|发消息|提交|发布|公开发布|转账|付款|支付|下单|购买|结算|充值|删除|删掉|卸载|清空|格式化|销毁|"
    r"权限|授权设置|安全设置|隐私设置|修改权限|修改系统|系统设置|注册表|环境变量|防火墙|管理员|提权|关机|重启|执行命令|运行脚本|终端|"
    r"敏感输入|输入密码|银行卡|支付密码|验证码|"
    r"powershell|cmd\.exe|regedit|system\s*settings|system_settings|registry|firewall|sudo|chmod|"
    r"\b(?:send|submit|publish|pay|payment|checkout|transfer|purchase|delete|remove|uninstall|format|wipe|"
    r"shutdown|reboot|permission|privilege|admin)\b",
    re.I,
)

_HIGH_RISK_HOTKEYS = frozenset(
    {
        "alt+f4",
        "ctrl+alt+del",
        "ctrl+alt+delete",
        "win+r",
        "shift+delete",
        "shift+del",
        "ctrl+shift+del",
        "ctrl+shift+delete",
        "delete",
        "del",
    }
)

_FORBIDDEN_PERSIST_KEYS = frozenset(
    {
        "jpeg",
        "jpeg_bytes",
        "rgb",
        "pixels",
        "pixel_bytes",
        "screenshot",
        "image",
        "image_bytes",
        "raw_image",
        "png",
        "png_bytes",
        "base64",
        "data_url",
        "memoryview",
        "keystrokes",
        "raw_input",
        "raw_events",
        "key_events",
        "mouse_events",
        "mouse_stream",
        "mouse_trajectory",
        "raw_text",
        "plaintext",
        "typed_text",
        "input_text",
        "password",
        "passcode",
        "secret",
        "secret_key",
        "api_key",
        "token",
        "access_token",
        "auth_token",
        "private_key",
        "cookie",
        "x_px",
        "y_px",
        "x_norm",
        "y_norm",
        "x1_norm",
        "y1_norm",
        "x2_norm",
        "y2_norm",
        "coords",
        "coordinates",
        "bbox_list",
        "window_rect",
        "screen_bbox",
        "hwnd",
    }
)

_BASE64_BLOB_RE = re.compile(r"(?:data:image/|/9j/4AAQ|iVBORw0KGgo|[A-Za-z0-9+/]{80,}={0,2})")
_SLOT_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")


def local_taught_skills_path() -> Optional[Path]:
    root = (os.environ.get("LOCALAPPDATA") or "").strip()
    return Path(root) / "Orca Voice Companion" / "taught-skills.json" if root else None


def _clean_text(raw: Any, max_len: int) -> str:
    if raw is None:
        return ""
    text = unicodedata.normalize("NFKC", str(raw))
    text = re.sub(r"[\x00-\x1f\x7f\u200b-\u200f\ufeff]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:max_len].strip()


def _normalize_hotkey(raw: Any) -> str:
    if isinstance(raw, (list, tuple)):
        parts = [str(p or "").strip().lower() for p in raw if str(p or "").strip()]
        return "+".join(parts)[:48]
    text = _clean_text(raw, 48).lower()
    parts = [p.strip() for p in re.split(r"[\+\s]+", text) if p.strip()]
    return "+".join(parts)[:48]


def _semantic_region_from_norm(x_norm: Any, y_norm: Any) -> str:
    """Convert optional transient relative position into a coarse non-coordinate semantic zone."""
    try:
        xn = float(x_norm)
        yn = float(y_norm)
    except (TypeError, ValueError):
        return ""
    if not (0.0 <= xn <= 1000.0 and 0.0 <= yn <= 1000.0):
        return ""
    v = "top" if yn < 200.0 else ("bottom" if yn > 820.0 else "middle")
    h = "left" if xn < 250.0 else ("right" if xn > 750.0 else "center")
    return f"{v}_{h}_region"


def _clean_uia_target(raw: Any) -> Dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    out: Dict[str, str] = {}
    for key in _ALLOWED_UIA_KEYS:
        val = _clean_text(raw.get(key), MAX_UIA_FIELD_CHARS)
        if val:
            out[key] = val.lower() if key == "control_type" else val
    return out


def _sanitize_scope(raw_scope: Any) -> Dict[str, str]:
    """Return de-identified app/window semantic scope (never paths, HWNDs, or sensitive titles)."""
    if not isinstance(raw_scope, dict):
        raw_scope = {}
    app_name = sanitize_app_name(str(raw_scope.get("app_name") or raw_scope.get("process_name") or ""))
    proc_raw = _clean_text(raw_scope.get("process_name"), 64)
    if "\\" in proc_raw or "/" in proc_raw:
        proc_raw = proc_raw.replace("\\", "/").rsplit("/", 1)[-1]
    proc_clean = re.sub(r"[^A-Za-z0-9._-]", "", proc_raw).lower()[:48]
    win_class = re.sub(r"[^A-Za-z0-9_.:-]", "", _clean_text(raw_scope.get("window_class") or raw_scope.get("class_name"), 64))[:64]
    title_hint = _clean_text(raw_scope.get("window_title_hint") or raw_scope.get("title_pattern"), 64)
    if title_hint and (_PATH_OR_PII_RE.search(title_hint) or _SENSITIVE_TEXT_RE.search(title_hint)):
        title_hint = ""
    return {
        "app_name": app_name,
        "process_name": proc_clean,
        "window_class": win_class,
        "window_title_hint": title_hint,
    }


def detect_sensitive_context(
    *,
    window: Optional[Dict[str, Any]] = None,
    uia_target: Optional[Dict[str, Any]] = None,
    texts: Sequence[Any] = (),
    privacy_zone: bool = False,
    is_password: bool = False,
    sensitive_keywords: Optional[Sequence[str]] = None,
) -> Tuple[bool, str, str]:
    """Return `(True, reason_code, detail)` if any privacy/sensitive boundary is triggered."""
    if privacy_zone is True:
        return True, "privacy_zone", "隐私区域禁止采集"
    if is_password is True:
        return True, "password_field", "密码输入框禁止采集"

    kw_list: List[str] = list(DEFAULT_SENSITIVE_KEYWORDS) + list(_EXTRA_SENSITIVE_WINDOW_KEYWORDS)
    if sensitive_keywords:
        for k in sensitive_keywords:
            clean_k = str(k or "").strip()
            if clean_k and clean_k.lower() not in {x.lower() for x in kw_list}:
                kw_list.append(clean_k)

    kw_lower = [k.lower() for k in kw_list if k]

    if isinstance(window, dict):
        if window.get("privacy_zone") is True or window.get("sensitive") is True:
            return True, "privacy_zone", "窗口标记为隐私区域"
        matched = match_sensitive_window(window, kw_list)
        if matched:
            return True, "sensitive_window", f"敏感窗口拦截：{matched}"

    if isinstance(uia_target, dict):
        if uia_target.get("is_password") is True or uia_target.get("sensitive") is True:
            return True, "password_field", "UIA 密码控件禁止采集"
        ctype = _clean_text(uia_target.get("control_type") or uia_target.get("localized_control_type"), 48).lower()
        if ctype in _PASSWORD_CONTROL_TYPES or "password" in ctype or "密码" in ctype:
            return True, "password_field", "密码控件类型禁止采集"
        uia_hay = " ".join(
            _clean_text(uia_target.get(k), 96)
            for k in ("name", "automation_id", "control_type", "localized_control_type")
        )
        if uia_hay and _SENSITIVE_TEXT_RE.search(uia_hay):
            return True, "password_field", "敏感控件字段禁止采集"
        if uia_hay:
            uia_low = uia_hay.lower()
            for kw in kw_lower:
                if kw in uia_low:
                    return True, "sensitive_keyword", "控件命中敏感词拦截"

    for item in texts:
        txt = _clean_text(item, 4096)
        if not txt:
            continue
        if _SENSITIVE_TEXT_RE.search(txt):
            return True, "sensitive_keyword", "包含密码或凭证类敏感词"
        if _PROMPT_INJECTION_RE.search(txt):
            return True, "prompt_injection_blocked", "包含越权或提示词注入语句"
        if _PATH_OR_PII_RE.search(txt):
            return True, "pii_or_path_blocked", "包含本地路径或个人敏感标识"
        if _BASE64_BLOB_RE.search(txt):
            return True, "raw_image_blob_blocked", "禁止包含原始图片或二进制编码"
        txt_low = txt.lower()
        for kw in kw_lower:
            if kw in txt_low:
                return True, "sensitive_keyword", "命中动态敏感词拦截"

    return False, "", ""


def classify_step_risk(
    *,
    action: str,
    goal: str = "",
    narration: str = "",
    uia_target: Optional[Dict[str, str]] = None,
    window: Optional[Dict[str, Any]] = None,
    hotkey: str = "",
    press_enter: bool = False,
    explicit_high_risk: bool = False,
) -> Tuple[str, bool, List[str]]:
    """Classify step risk level. High-risk steps ALWAYS require confirmation and forbid auto-exec."""
    reasons: List[str] = []
    act = str(action or "").strip().lower()
    if explicit_high_risk:
        reasons.append("explicit_high_risk")
    if act in _HIGH_RISK_EXTRA_ACTIONS:
        reasons.append(f"action:{act}")

    uia_vals = " ".join((uia_target or {}).values())
    haystack = " ".join(part for part in (goal, narration, uia_vals) if part)
    click_hr, click_trigger = detect_high_risk_click(haystack, high_risk=False)
    if click_hr:
        reasons.append(f"keyword:{click_trigger}")
    elif haystack and _HIGH_RISK_EXTRA_RE.search(haystack):
        m = _HIGH_RISK_EXTRA_RE.search(haystack)
        if m:
            reasons.append(f"high_risk_semantic:{m.group(0).lower()}")

    if act == "type_text" and press_enter:
        enter_hr, enter_reason = classify_enter_risk(window, target_hint=haystack)
        if enter_hr:
            reasons.append(f"enter_risk:{enter_reason}")

    if act == "hotkey":
        norm_hk = _normalize_hotkey(hotkey)
        if norm_hk in _HIGH_RISK_HOTKEYS:
            reasons.append(f"hotkey:{norm_hk}")

    if reasons:
        return "high", True, list(dict.fromkeys(reasons))
    return "low", False, []


def summarize_d6_state(
    *,
    before_state: Optional[Dict[str, Any]] = None,
    after_state: Optional[Dict[str, Any]] = None,
    d6_receipt: Optional[Dict[str, Any]] = None,
    visual_memory: Any = None,
    visual_memory_ticket: Any = None,
    local_change_summary: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Extract ONLY de-identified semantic before/after and D6 local-change metadata (0 pixels)."""
    eff = "UNKNOWN"
    if isinstance(d6_receipt, dict):
        eff = effect_status(d6_receipt)
    elif isinstance(after_state, dict) and after_state.get("effect_status") in (
        "SUCCESS",
        "FAILED",
        "PENDING",
        "UNKNOWN",
        "STALE",
    ):
        eff = str(after_state["effect_status"])

    def _window_state_brief(st: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        if not isinstance(st, dict):
            return {}
        out: Dict[str, Any] = {}
        app = sanitize_app_name(str(st.get("app_name") or st.get("process_name") or ""))
        if app:
            out["app_name"] = app
        cls = re.sub(r"[^A-Za-z0-9_.:-]", "", _clean_text(st.get("window_class") or st.get("class_name"), 48))
        if cls:
            out["window_class"] = cls
        for flag in ("minimized", "maximized", "visible", "focused"):
            if type(st.get(flag)) is bool:
                out[flag] = st[flag]
        return out

    local_changed: Optional[bool] = None
    transient_notice: Optional[bool] = None
    if isinstance(local_change_summary, dict):
        if type(local_change_summary.get("local_change_detected")) is bool:
            local_changed = local_change_summary["local_change_detected"]
        if type(local_change_summary.get("transient_notice_seen")) is bool:
            transient_notice = local_change_summary["transient_notice_seen"]
    if isinstance(d6_receipt, dict):
        if local_changed is None and type(d6_receipt.get("changed")) is bool:
            local_changed = d6_receipt["changed"]
        if transient_notice is None and type(d6_receipt.get("transient_notice_seen")) is bool:
            transient_notice = d6_receipt["transient_notice_seen"]

    # Read ONLY boolean change metadata from D6 VisualMemory without copying or holding any memoryview/RGB.
    if visual_memory is not None and visual_memory_ticket is not None:
        try:
            with visual_memory._lock:
                if visual_memory_ticket is visual_memory.ticket and visual_memory._versions:
                    box_counts: Dict[Any, int] = {}
                    for _, box, _ in visual_memory._versions:
                        box_counts[box] = box_counts.get(box, 0) + 1
                    max_updates = max(box_counts.values(), default=0)
                    if max_updates >= 2:
                        local_changed = True
                        if max_updates >= 3:
                            transient_notice = True
                    elif local_changed is None:
                        local_changed = False
        except Exception:
            pass

    summary: Dict[str, Any] = {
        "effect_status": eff,
        "before": _window_state_brief(before_state),
        "after": _window_state_brief(after_state),
    }
    if local_changed is not None:
        summary["local_change_detected"] = local_changed
    if transient_notice is not None:
        summary["transient_notice_seen"] = transient_notice
    return summary


def derive_success_condition(
    *,
    action: str,
    primary: Dict[str, Any],
    scope: Dict[str, str],
    explicit_condition: Optional[Dict[str, Any]] = None,
) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
    """Build a trusted local success condition (D6 semantics). Never trusts visual motion or prose."""
    if isinstance(explicit_condition, dict):
        probe = str(explicit_condition.get("probe") or "").strip().lower()
        if probe in _ALLOWED_PROBES and probe != "none" and explicit_condition.get("trusted_local") is True:
            expected = _clean_text(explicit_condition.get("expected"), 64)
            if (
                expected
                and not _SENSITIVE_TEXT_RE.search(expected)
                and not _PATH_OR_PII_RE.search(expected)
                and not _PROMPT_INJECTION_RE.search(expected)
                and not _BASE64_BLOB_RE.search(expected)
            ):
                return (
                    {
                        "type": "local_probe",
                        "probe": probe,
                        "expected": expected,
                        "trusted_local": True,
                    },
                    None,
                )

    act = str(action or "").strip().lower()
    if act == "window_action":
        wa = _clean_text(primary.get("window_action"), 32).lower()
        if wa in ("minimize", "maximize", "restore", "center", "snap_left", "snap_right", "resize", "shrink", "enlarge"):
            return (
                {
                    "type": "local_probe",
                    "probe": "win32_window_state",
                    "expected": wa,
                    "trusted_local": True,
                },
                None,
            )
    if act in ("open_app", "focus_window"):
        target_app = sanitize_app_name(str(primary.get("target_app") or scope.get("app_name") or ""))
        if target_app:
            return (
                {
                    "type": "local_probe",
                    "probe": "foreground_app_match",
                    "expected": target_app,
                    "trusted_local": True,
                },
                None,
            )

    return (
        {
            "type": "unverified_local_probe",
            "probe": "none",
            "expected": "",
            "trusted_local": False,
        },
        {
            "code": "unverified_success_condition",
            "message": "该步骤缺少可信本地状态探针，视觉变化/静默超时不作为确定成功依据，请补充探针或人工核对。",
        },
    )


def _assert_safe_persisted_payload(payload: Any, *, _path: str = "root") -> None:
    """Fail-closed deep sanitizer before writing to disk or reloading persisted skills."""
    if isinstance(payload, (bytes, bytearray, memoryview)):
        raise ValueError(f"持久化产物禁止包含原始字节或像素视图（{_path}）。")
    if isinstance(payload, dict):
        for k, v in payload.items():
            key_l = str(k).strip().lower()
            if key_l in _FORBIDDEN_PERSIST_KEYS:
                raise ValueError(f"持久化产物禁止包含敏感/原始输入/像素字段：{key_l}")
            _assert_safe_persisted_payload(v, _path=f"{_path}.{key_l}")
        if "risk_level" in payload:
            if payload.get("risk_level") == "high":
                if payload.get("requires_confirmation") is not True or payload.get("allow_auto_execute") is not False:
                    raise ValueError("高风险步骤持久化前校验失败：必须强制确认且禁止自动执行。")
            elif "allow_auto_execute" in payload and payload.get("allow_auto_execute") is not False:
                raise ValueError("步骤持久化前校验失败：禁止直接持久化 allow_auto_execute=True。")
            if isinstance(payload.get("primary"), dict):
                prim = payload["primary"]
                r_lvl, req_c, _ = classify_step_risk(
                    action=str(prim.get("action") or ""),
                    goal=str(payload.get("goal") or ""),
                    narration=str(payload.get("narration") or ""),
                    uia_target=prim.get("uia_target") if isinstance(prim.get("uia_target"), dict) else None,
                    hotkey=str(prim.get("keys") or ""),
                    press_enter=bool(prim.get("press_enter", False)),
                    explicit_high_risk=bool(payload.get("risk_locked") or payload.get("high_risk")),
                )
                if (r_lvl == "high" or req_c) and (
                    payload.get("risk_level") != "high"
                    or payload.get("requires_confirmation") is not True
                    or payload.get("allow_auto_execute") is not False
                ):
                    raise ValueError("高风险步骤语义重验失败：疑似风险标记被篡改。")
        return
    if isinstance(payload, (list, tuple, set)):
        for idx, item in enumerate(payload):
            _assert_safe_persisted_payload(item, _path=f"{_path}[{idx}]")
        return
    if isinstance(payload, str):
        if _BASE64_BLOB_RE.search(payload):
            raise ValueError(f"持久化产物禁止包含图像/Base64 数据（{_path}）。")
        if _SENSITIVE_TEXT_RE.search(payload):
            raise ValueError(f"持久化产物禁止包含密码或凭证敏感词（{_path}）。")
        if _PROMPT_INJECTION_RE.search(payload):
            raise ValueError(f"持久化产物禁止包含越权或提示词注入内容（{_path}）。")
        if _PATH_OR_PII_RE.search(payload):
            raise ValueError(f"持久化产物禁止包含本地路径或个人敏感标识（{_path}）。")
        return


def _target_signature(step: Dict[str, Any]) -> Tuple[str, str, str]:
    primary = step.get("primary") or {}
    uia = primary.get("uia_target") or {}
    key = (
        str(uia.get("automation_id") or "").strip().lower(),
        str(uia.get("name") or "").strip().lower(),
        str(primary.get("semantic_anchor") or primary.get("target_label") or "").strip().lower(),
    )
    return key


class SkillTeachingManager:
    """Thread-safe D7 operation teaching & semantic skill learning manager (no D8 execution)."""

    def __init__(
        self,
        *,
        storage_path: Optional[Path] = None,
        is_authorized: Optional[Callable[[], bool]] = None,
        sensitive_keywords_provider: Optional[Callable[[], Sequence[str]]] = None,
        on_changed: Optional[Callable[[Dict[str, Any]], None]] = None,
    ):
        self.storage_path = Path(storage_path) if storage_path is not None else None
        self._is_authorized = is_authorized
        self._sensitive_keywords_provider = sensitive_keywords_provider
        self._on_changed = on_changed
        self._lock = threading.RLock()

        self._epoch: int = 0
        self._closed: bool = False
        self._active_session: Optional[Dict[str, Any]] = None
        self._drafts: Dict[str, Dict[str, Any]] = {}
        self._recent_tasks: Deque[Dict[str, Any]] = deque(maxlen=MAX_RECENT_TASK_RECORDS)
        self._skills: Dict[str, Dict[str, Any]] = {}
        self._last_revoke_reason: str = ""

        self._load_skills_locked()

    # ── Internal Helpers ──

    def _check_authorized_locked(self) -> None:
        if self._closed:
            raise ValueError("技能学习服务已关闭。")
        if self._is_authorized is not None:
            try:
                allowed = bool(self._is_authorized())
            except Exception:
                allowed = False
            if not allowed:
                self._clear_ephemeral_locked(reason="authorization_revoked")
                raise ValueError("桌面控制授权未开启或已撤销，已清空临时示教记录。")

    def _get_sensitive_keywords(self) -> List[str]:
        if self._sensitive_keywords_provider is None:
            return list(DEFAULT_SENSITIVE_KEYWORDS)
        try:
            return list(self._sensitive_keywords_provider() or DEFAULT_SENSITIVE_KEYWORDS)
        except Exception:
            return list(DEFAULT_SENSITIVE_KEYWORDS)

    def _load_skills_locked(self) -> None:
        if self.storage_path is None or not self.storage_path.is_file():
            return
        try:
            data = json.loads(self.storage_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(data, dict) or not isinstance(data.get("skills"), dict):
            return
        loaded: Dict[str, Dict[str, Any]] = {}
        for sid, raw_skill in data["skills"].items():
            if len(loaded) >= MAX_SKILLS or not isinstance(raw_skill, dict):
                continue
            try:
                _assert_safe_persisted_payload(raw_skill)
                clean_id = str(raw_skill.get("skill_id") or sid).strip()
                if clean_id:
                    loaded[clean_id] = deepcopy(raw_skill)
            except ValueError:
                continue
        self._skills = loaded

    def _persist_skills_locked(self, skills_map: Dict[str, Dict[str, Any]]) -> None:
        payload = {
            "version": SKILL_TEACHING_VERSION,
            "local_only": True,
            "autonomous_execution_enabled": False,
            "skills": skills_map,
        }
        _assert_safe_persisted_payload(payload)
        if self.storage_path is None:
            return
        serialized = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        tmp = self.storage_path.with_name(f"{self.storage_path.name}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            self.storage_path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(serialized, encoding="utf-8")
            for attempt in range(4):
                try:
                    tmp.replace(self.storage_path)
                    return
                except PermissionError:
                    if attempt >= 3:
                        raise
                    time.sleep(0.002 * (attempt + 1))
        except OSError as exc:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
            raise ValueError("未能保存已确认技能，请检查本地存储权限。") from exc

    def _clear_ephemeral_locked(self, *, reason: str = "") -> Dict[str, int]:
        self._epoch += 1
        had_session = 1 if self._active_session is not None else 0
        drafts_cleared = len(self._drafts)
        tasks_cleared = len(self._recent_tasks)
        self._active_session = None
        self._drafts.clear()
        self._recent_tasks.clear()
        if reason:
            self._last_revoke_reason = str(reason)[:80]
        return {
            "sessions_cleared": had_session,
            "drafts_cleared": drafts_cleared,
            "tasks_cleared": tasks_cleared,
        }

    def _notify_changed(self) -> None:
        cb = self._on_changed
        if cb is not None and not self._closed:
            try:
                cb(self.snapshot())
            except Exception:
                pass

    def _allocate_slot(self, slots: List[Dict[str, Any]], *, hint: str = "", kind: str = "text") -> str:
        base = re.sub(r"[^a-z0-9_]+", "_", _clean_text(hint, 32).lower()).strip("_")
        if not base or not _SLOT_NAME_RE.match(base):
            base = f"param_{len(slots) + 1}"
        existing_names = {s["name"] for s in slots}
        name = base
        idx = 2
        while name in existing_names:
            name = f"{base}_{idx}"[:32]
            idx += 1
        if len(slots) >= MAX_SLOTS_PER_SKILL:
            raise ValueError(f"参数槽位数量已达上限（{MAX_SLOTS_PER_SKILL}）。")
        label_map = {
            "search": "搜索关键词",
            "query": "查询内容",
            "url": "目标网址",
            "text": "输入内容",
        }
        slots.append(
            {
                "name": name,
                "label": label_map.get(base, f"参数 {name}"),
                "kind": kind if kind in ("text", "query", "url", "choice") else "text",
                "required": True,
            }
        )
        return name

    def _compile_step(
        self,
        raw_step: Dict[str, Any],
        *,
        order: int,
        scope: Dict[str, str],
        slots: List[Dict[str, Any]],
        sensitive_keywords: Sequence[str],
    ) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
        """Validate, de-identify, classify risk, and compile one semantic step (0 raw input / 0 pixels)."""
        if not isinstance(raw_step, dict):
            raise ValueError("步骤必须为结构化对象。")
        action = _clean_text(raw_step.get("action") or raw_step.get("type"), 32).lower()
        if action not in SUPPORTED_STEP_ACTIONS:
            raise ValueError(f"不支持的步骤动作类型：{action or '空'}")

        window = raw_step.get("window") if isinstance(raw_step.get("window"), dict) else None
        raw_uia = raw_step.get("uia_target") if isinstance(raw_step.get("uia_target"), dict) else None
        narration = _clean_text(raw_step.get("narration") or raw_step.get("instruction"), MAX_NARRATION_CHARS)
        goal = _clean_text(raw_step.get("goal") or raw_step.get("reason") or narration, MAX_GOAL_CHARS)
        target_label = _clean_text(raw_step.get("target_label") or raw_step.get("reason"), 80)

        # Sensitive check runs BEFORE any text is dropped or kept so passwords/secrets always pause/reject.
        sc_raw = raw_step.get("success_condition")
        sc_expected = sc_raw.get("expected") if isinstance(sc_raw, dict) else None
        is_sens, sens_code, sens_detail = detect_sensitive_context(
            window=window,
            uia_target=raw_uia,
            texts=(
                goal,
                narration,
                target_label,
                raw_step.get("step_id"),
                raw_step.get("slot_name"),
                raw_step.get("slot_hint"),
                raw_step.get("semantic_anchor"),
                raw_step.get("engine"),
                raw_step.get("keys"),
                raw_step.get("hotkey"),
                raw_step.get("app_name"),
                raw_step.get("window_action"),
                raw_step.get("query"),
                raw_step.get("url"),
                sc_expected,
                # Also inspect typed text for credentials/passwords, then NEVER store the plaintext!
                raw_step.get("text"),
                raw_step.get("raw_text"),
            ),
            privacy_zone=bool(raw_step.get("privacy_zone") or raw_step.get("sensitive_region")),
            is_password=bool(raw_step.get("is_password")),
            sensitive_keywords=sensitive_keywords,
        )
        if is_sens:
            raise PermissionError(f"{sens_code}:{sens_detail}")

        uia_clean = _clean_uia_target(raw_uia)
        step_id = _clean_text(raw_step.get("step_id"), 32) or f"step_{uuid.uuid4().hex[:8]}"
        step_uncertainties: List[Dict[str, Any]] = []

        primary: Dict[str, Any] = {"action": action}
        if uia_clean:
            primary["uia_target"] = uia_clean
        if target_label:
            primary["target_label"] = target_label

        # Parameterize any text/query/url input immediately — NEVER keep plaintext!
        if action == "type_text":
            slot_hint = _clean_text(raw_step.get("slot_name") or raw_step.get("slot_hint") or "text", 32)
            slot_ref = slot_hint if any(s["name"] == slot_hint for s in slots) else self._allocate_slot(
                slots, hint=slot_hint, kind="text"
            )
            primary["input_mode"] = "parameterized_slot"
            primary["slot_ref"] = slot_ref
            primary["clear_first"] = bool(raw_step.get("clear_first", False))
            primary["press_enter"] = bool(raw_step.get("press_enter", False))
            if not goal:
                goal = f"输入参数 {{{slot_ref}}}"
        elif action == "web_search":
            slot_hint = _clean_text(raw_step.get("slot_name") or "search_query", 32)
            slot_ref = slot_hint if any(s["name"] == slot_hint for s in slots) else self._allocate_slot(
                slots, hint=slot_hint, kind="query"
            )
            primary["slot_ref"] = slot_ref
            primary["engine"] = _clean_text(raw_step.get("engine") or "default", 24).lower()
            if not goal:
                goal = f"网页搜索 {{{slot_ref}}}"
        elif action == "open_url":
            slot_hint = _clean_text(raw_step.get("slot_name") or "target_url", 32)
            slot_ref = slot_hint if any(s["name"] == slot_hint for s in slots) else self._allocate_slot(
                slots, hint=slot_hint, kind="url"
            )
            primary["slot_ref"] = slot_ref
            if not goal:
                goal = f"打开网址 {{{slot_ref}}}"
        elif action == "hotkey":
            hk = _normalize_hotkey(raw_step.get("keys") or raw_step.get("hotkey"))
            if not hk:
                raise ValueError("hotkey 步骤必须提供快捷键。")
            primary["keys"] = hk
            if not goal:
                goal = f"按下快捷键 {hk}"
        elif action in ("open_app", "focus_window", "close_window"):
            app = sanitize_app_name(str(raw_step.get("app_name") or raw_step.get("query") or scope.get("app_name") or ""))
            if app:
                primary["target_app"] = app
            if not goal:
                goal = f"{action} {app}".strip()
        elif action == "window_action":
            wa = _clean_text(raw_step.get("window_action"), 32).lower()
            if not wa:
                raise ValueError("window_action 步骤必须指定动作类型。")
            primary["window_action"] = wa
            if not goal:
                goal = f"窗口操作：{wa}"
        elif action == "wait":
            try:
                raw_ms = raw_step.get("ms")
                if type(raw_ms) is bool:
                    raise ValueError("wait 步骤 ms 不能为布尔值。")
                ms = int(raw_ms if raw_ms is not None else 500)
            except (TypeError, ValueError) as exc:
                raise ValueError("wait 步骤 ms 必须为整数。") from exc
            primary["ms"] = max(50, min(10000, ms))
            if not goal:
                goal = f"等待 {primary['ms']}ms"
        elif action in _LOCATABLE_ACTIONS:
            anchor = _clean_text(raw_step.get("semantic_anchor"), 48) or _semantic_region_from_norm(
                raw_step.get("x_norm"), raw_step.get("y_norm")
            )
            if anchor:
                primary["semantic_anchor"] = anchor
            if action == "scroll":
                try:
                    raw_delta = raw_step.get("delta")
                    if type(raw_delta) is bool:
                        raise ValueError("scroll 步骤 delta 不能为布尔值。")
                    delta = int(raw_delta if raw_delta is not None else -360)
                except (TypeError, ValueError) as exc:
                    raise ValueError("scroll 步骤 delta 必须为整数。") from exc
                primary["direction"] = "down" if delta < 0 else "up"
            if not uia_clean:
                step_uncertainties.append(
                    {
                        "code": "missing_semantic_locator",
                        "step_id": step_id,
                        "message": "该操作缺少 UIA 控件特征，未保存死坐标，建议编辑补充控件名称或 automation_id。",
                    }
                )
            if not goal:
                label = uia_clean.get("name") or uia_clean.get("automation_id") or target_label or anchor or "目标控件"
                goal = f"{action} {label}"

        win_for_risk = window if window is not None else {
            "process_name": scope.get("process_name", ""),
            "title": scope.get("window_title_hint", "") or scope.get("app_name", ""),
        }
        risk_level, req_confirm, risk_reasons = classify_step_risk(
            action=action,
            goal=goal,
            narration=narration,
            uia_target=uia_clean,
            window=win_for_risk,
            hotkey=str(primary.get("keys") or ""),
            press_enter=bool(primary.get("press_enter", False)),
            explicit_high_risk=bool(raw_step.get("high_risk") or raw_step.get("risk_level") == "high"),
        )

        state_summary = summarize_d6_state(
            before_state=raw_step.get("before_state"),
            after_state=raw_step.get("after_state"),
            d6_receipt=raw_step.get("d6_receipt"),
            visual_memory=raw_step.get("visual_memory"),
            visual_memory_ticket=raw_step.get("visual_memory_ticket"),
            local_change_summary=raw_step.get("local_change_summary"),
        )

        success_cond, cond_uncertainty = derive_success_condition(
            action=action,
            primary=primary,
            scope=scope,
            explicit_condition=raw_step.get("success_condition"),
        )
        if cond_uncertainty is not None:
            cond_uncertainty["step_id"] = step_id
            step_uncertainties.append(cond_uncertainty)

        if risk_level == "high":
            step_uncertainties.append(
                {
                    "code": "high_risk_step_locked",
                    "step_id": step_id,
                    "message": "高风险步骤已强制锁定人工确认，不可弱化为自动执行。",
                }
            )

        compiled = {
            "step_id": step_id,
            "order": int(order),
            "goal": goal,
            "primary": primary,
            "fallback": [],
            "success_condition": success_cond,
            "risk_level": risk_level,
            "requires_confirmation": bool(req_confirm),
            "allow_auto_execute": False,
            "risk_locked": bool(risk_level == "high"),
            "risk_reasons": risk_reasons,
            "narration": narration,
            "state_summary": state_summary,
            "uncertainties": step_uncertainties,
        }
        return compiled, list(step_uncertainties)

    def _build_draft(
        self,
        *,
        name: str,
        scope: Dict[str, str],
        source_mode: str,
        raw_steps: Sequence[Dict[str, Any]],
        sensitive_keywords: Sequence[str],
        failure_context: Optional[Dict[str, Any]] = None,
        patch_target: Optional[Dict[str, Any]] = None,
        existing_slots: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        if source_mode not in SOURCE_MODES:
            raise ValueError(f"无效的学习来源模式：{source_mode}")
        clean_name = _clean_text(name, MAX_SKILL_NAME_CHARS) or f"未命名技能_{source_mode}"
        is_sens, sens_code, sens_detail = detect_sensitive_context(
            texts=(clean_name, scope.get("window_title_hint", "")),
            sensitive_keywords=sensitive_keywords,
        )
        if is_sens:
            raise PermissionError(f"{sens_code}:{sens_detail}")

        slots: List[Dict[str, Any]] = deepcopy(existing_slots) if existing_slots else []
        compiled_steps: List[Dict[str, Any]] = []
        draft_uncertainties: List[Dict[str, Any]] = []

        for idx, raw_step in enumerate(raw_steps[:MAX_STEPS_PER_SKILL], start=1):
            step, step_uncs = self._compile_step(
                raw_step,
                order=idx,
                scope=scope,
                slots=slots,
                sensitive_keywords=sensitive_keywords,
            )
            compiled_steps.append(step)
            draft_uncertainties.extend(step_uncs)

        # Anti-false-fallback rule:
        # NEVER infer "B is fallback of A" solely from sequential order (A then B).
        # If A and B share a target or action intent without explicit local failure evidence on A,
        # keep them as sequential steps (`A.fallback == []`) and flag an uncertainty for user review.
        for i in range(len(compiled_steps) - 1):
            prev_s = compiled_steps[i]
            next_s = compiled_steps[i + 1]
            prev_eff = (prev_s.get("state_summary") or {}).get("effect_status", "UNKNOWN")
            same_sig = any(_target_signature(prev_s)) and _target_signature(prev_s) == _target_signature(next_s)
            same_goal = bool(prev_s.get("goal")) and prev_s.get("goal") == next_s.get("goal")
            if prev_eff != "FAILED" and (same_sig or same_goal):
                draft_uncertainties.append(
                    {
                        "code": "sequential_not_fallback",
                        "step_ids": [prev_s["step_id"], next_s["step_id"]],
                        "message": "连续动作缺少前一步明确本地失败证据，已保留为连续步骤而非备用方案；如确属备用分支请手动确认。",
                    }
                )

        suggestion_kind = "new_skill_workflow"
        clean_patch: Optional[Dict[str, Any]] = None
        if source_mode == "takeover_correction":
            fc = failure_context if isinstance(failure_context, dict) else {}
            failed_eff = str(fc.get("failed_effect_status") or "UNKNOWN").upper()
            has_failure_evidence = (
                failed_eff in ("FAILED", "STALE")
                or bool(fc.get("failure_reason"))
                or bool(fc.get("takeover_reason"))
            )
            requested_mode = str((patch_target or {}).get("mode") or fc.get("preferred_suggestion") or "").strip().lower()
            if has_failure_evidence and compiled_steps:
                if requested_mode == "add_fallback":
                    suggestion_kind = "fallback_branch"
                else:
                    suggestion_kind = "single_step_replace"
                draft_uncertainties.append(
                    {
                        "code": "correction_mode_confirm",
                        "step_ids": [compiled_steps[0]["step_id"]],
                        "message": (
                            "已基于接管前失败证据生成修正建议，请确认采用单步替换还是保留原方案并添加为备用分支。"
                        ),
                    }
                )
            else:
                suggestion_kind = "sequential_step_needs_confirm"
                draft_uncertainties.append(
                    {
                        "code": "insufficient_failure_evidence",
                        "step_ids": [s["step_id"] for s in compiled_steps],
                        "message": "接管前缺少明确失败证据，未自动认定为备用分支；已按待确认步骤保留。",
                    }
                )

            if isinstance(patch_target, dict) and patch_target.get("skill_id") and patch_target.get("step_id"):
                clean_patch = {
                    "skill_id": _clean_text(patch_target.get("skill_id"), 48),
                    "step_id": _clean_text(patch_target.get("step_id"), 48),
                    "mode": "add_fallback" if suggestion_kind == "fallback_branch" else "replace_step",
                    "has_failure_evidence": has_failure_evidence,
                }

        draft_id = f"draft_{uuid.uuid4().hex[:10]}"
        return {
            "draft_id": draft_id,
            "name": clean_name,
            "scope": scope,
            "slots": slots,
            "steps": compiled_steps,
            "source_mode": source_mode,
            "suggestion_kind": suggestion_kind,
            "patch_target": clean_patch,
            "uncertainties": draft_uncertainties,
            "status": "ready_for_review",
            "confirmed": False,
            "persisted": False,
            "created_at": round(time.time(), 3),
            "updated_at": round(time.time(), 3),
        }

    # ── Entry 1: Active Teaching (explicit start / pause / resume / record / finish / cancel) ──

    def start_active_teaching(
        self,
        *,
        name: str = "",
        scope: Optional[Dict[str, Any]] = None,
        narration: str = "",
    ) -> Dict[str, Any]:
        with self._lock:
            self._check_authorized_locked()
            if self._active_session is not None:
                raise ValueError("当前已有进行中的示教会话，请先结束或取消。")
            kws = self._get_sensitive_keywords()
            clean_scope = _sanitize_scope(scope)
            is_sens, sens_code, sens_detail = detect_sensitive_context(
                window=scope if isinstance(scope, dict) else None,
                texts=(name, narration),
                sensitive_keywords=kws,
            )
            if is_sens:
                raise ValueError(f"敏感上下文拦截，已拒绝开启示教（{sens_code}: {sens_detail}）。")
            session_id = f"teach_{uuid.uuid4().hex[:10]}"
            self._active_session = {
                "session_id": session_id,
                "source_mode": "active_teaching",
                "status": "recording",
                "pause_reason": "",
                "name": _clean_text(name, MAX_SKILL_NAME_CHARS) or "主动示教技能",
                "scope": clean_scope,
                "narration": _clean_text(narration, MAX_NARRATION_CHARS),
                "events": [],
                "epoch": self._epoch,
                "started_at": round(time.time(), 3),
            }
            out = deepcopy(self._active_session)
        self._notify_changed()
        return {"ok": True, "session": out}

    def pause_teaching(self, *, reason: str = "user_paused") -> Dict[str, Any]:
        with self._lock:
            self._check_authorized_locked()
            sess = self._active_session
            if sess is None:
                raise ValueError("当前没有进行中的示教会话。")
            sess["status"] = "paused"
            sess["pause_reason"] = _clean_text(reason, 64) or "user_paused"
            out = deepcopy(sess)
        self._notify_changed()
        return {"ok": True, "session": out}

    def resume_teaching(self, *, window: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        with self._lock:
            self._check_authorized_locked()
            sess = self._active_session
            if sess is None:
                raise ValueError("当前没有进行中的示教会话。")
            kws = self._get_sensitive_keywords()
            is_sens, sens_code, sens_detail = detect_sensitive_context(
                window=window,
                sensitive_keywords=kws,
            )
            if is_sens:
                sess["status"] = "paused"
                sess["pause_reason"] = sens_code
                raise ValueError(f"当前窗口仍处于敏感状态，无法恢复示教（{sens_code}: {sens_detail}）。")
            sess["status"] = "recording"
            sess["pause_reason"] = ""
            out = deepcopy(sess)
        self._notify_changed()
        return {"ok": True, "session": out}

    def record_teaching_step(self, step: Dict[str, Any]) -> Dict[str, Any]:
        """Record one authorized structured step into active_teaching or takeover_correction."""
        paused_response: Optional[Dict[str, Any]] = None
        with self._lock:
            self._check_authorized_locked()
            sess = self._active_session
            if sess is None:
                raise ValueError("当前没有进行中的示教会话。")
            if sess["status"] != "recording":
                return {
                    "ok": False,
                    "paused": True,
                    "error_code": "session_paused",
                    "pause_reason": sess.get("pause_reason") or "paused",
                    "error": "示教会话已暂停，未采集该步骤。",
                }
            if len(sess["events"]) >= MAX_STEPS_PER_SKILL:
                raise ValueError(f"单次示教步骤数已达上限（{MAX_STEPS_PER_SKILL}）。")
            entry_epoch = self._epoch
            kws = self._get_sensitive_keywords()

            # Pre-validate & de-identify immediately so raw plaintext/pixels never linger in session RAM!
            tmp_slots: List[Dict[str, Any]] = deepcopy(sess.get("slots") or [])
            try:
                compiled, _ = self._compile_step(
                    step,
                    order=len(sess["events"]) + 1,
                    scope=sess["scope"],
                    slots=tmp_slots,
                    sensitive_keywords=kws,
                )
            except PermissionError as exc:
                # Auto-pause session on sensitive window / password box / sensitive keyword / privacy zone!
                if self._epoch == entry_epoch and self._active_session is sess:
                    sess["status"] = "paused"
                    sess["pause_reason"] = str(exc).split(":", 1)[0]
                paused_response = {
                    "ok": False,
                    "paused": True,
                    "blocked": True,
                    "error_code": "sensitive_context_paused",
                    "pause_reason": str(exc).split(":", 1)[0],
                    "error": f"检测到敏感内容，已自动暂停示教并拒绝写入草稿（{exc}）。",
                }
            else:
                # Re-verify epoch in case a concurrent revoke/cancel happened during compilation
                if self._epoch != entry_epoch or self._active_session is not sess:
                    return {
                        "ok": False,
                        "error_code": "session_invalidated",
                        "error": "示教会话已失效或被取消，临时记录已清空。",
                    }

                # Store only the de-identified semantic event (zero plaintext/pixels in RAM)
                sess["slots"] = tmp_slots
                sess["events"].append(compiled)
                if not sess["scope"].get("app_name") and isinstance(step.get("window"), dict):
                    sess["scope"] = _sanitize_scope(step.get("window"))
                step_count = len(sess["events"])
        self._notify_changed()
        if paused_response is not None:
            return paused_response
        return {"ok": True, "recorded": True, "step_count": step_count, "step": deepcopy(compiled)}

    def finish_teaching(self, *, name: Optional[str] = None) -> Dict[str, Any]:
        """Finish active_teaching or takeover_correction and compile an unconfirmed editable draft."""
        with self._lock:
            self._check_authorized_locked()
            sess = self._active_session
            if sess is None:
                raise ValueError("当前没有进行中的示教会话。")
            entry_epoch = self._epoch
            events = list(sess.get("events") or [])
            if not events:
                self._active_session = None
                raise ValueError("未采集到有效步骤，已结束并清空空会话。")

            source_mode = sess["source_mode"]
            draft_name = _clean_text(name, MAX_SKILL_NAME_CHARS) if name else sess["name"]
            scope = dict(sess["scope"])
            slots = deepcopy(sess.get("slots") or [])
            failure_context = sess.get("failure_context")
            patch_target = sess.get("patch_target")

            # Re-run anti-false-fallback & takeover suggestion check on compiled events
            draft_uncertainties: List[Dict[str, Any]] = []
            for idx, st in enumerate(events, start=1):
                st["order"] = idx
                draft_uncertainties.extend(deepcopy(st.get("uncertainties") or []))

            for i in range(len(events) - 1):
                prev_s = events[i]
                next_s = events[i + 1]
                prev_eff = (prev_s.get("state_summary") or {}).get("effect_status", "UNKNOWN")
                same_sig = any(_target_signature(prev_s)) and _target_signature(prev_s) == _target_signature(next_s)
                same_goal = bool(prev_s.get("goal")) and prev_s.get("goal") == next_s.get("goal")
                if prev_eff != "FAILED" and (same_sig or same_goal):
                    draft_uncertainties.append(
                        {
                            "code": "sequential_not_fallback",
                            "step_ids": [prev_s["step_id"], next_s["step_id"]],
                            "message": "连续动作缺少前一步明确本地失败证据，已保留为连续步骤而非备用方案；如确属备用分支请手动确认。",
                        }
                    )

            suggestion_kind = "new_skill_workflow"
            clean_patch: Optional[Dict[str, Any]] = None
            correction_comparison: Optional[Dict[str, Any]] = None
            if source_mode == "takeover_correction":
                fc = failure_context if isinstance(failure_context, dict) else {}
                failed_eff = str(fc.get("failed_effect_status") or "UNKNOWN").upper()
                has_failure_evidence = (
                    failed_eff in ("FAILED", "STALE")
                    or bool(fc.get("failure_reason"))
                    or bool(fc.get("takeover_reason"))
                )
                req_mode = str((patch_target or {}).get("mode") or fc.get("preferred_suggestion") or "").strip().lower()
                first_after = events[0].get("state_summary") or {}
                correction_comparison = {
                    "failed_action": str(fc.get("failed_action") or ""),
                    "failed_effect_status": failed_eff,
                    "failure_reason": str(fc.get("failure_reason") or ""),
                    "takeover_reason": str(fc.get("takeover_reason") or ""),
                    "corrected_action": str((events[0].get("primary") or {}).get("action") or ""),
                    "corrected_effect_status": str(first_after.get("effect_status") or "UNKNOWN"),
                    "local_change_detected": first_after.get("local_change_detected"),
                    "has_failure_evidence": has_failure_evidence,
                }
                if has_failure_evidence:
                    suggestion_kind = "fallback_branch" if req_mode == "add_fallback" else "single_step_replace"
                    draft_uncertainties.append(
                        {
                            "code": "correction_mode_confirm",
                            "step_ids": [events[0]["step_id"]],
                            "message": "已基于接管前失败点对比生成修正建议，请确认采用单步替换还是作为备用分支。",
                        }
                    )
                else:
                    suggestion_kind = "sequential_step_needs_confirm"
                    draft_uncertainties.append(
                        {
                            "code": "insufficient_failure_evidence",
                            "step_ids": [s["step_id"] for s in events],
                            "message": "接管前缺少明确失败证据，未自动归为备用分支；已保留为待确认步骤。",
                        }
                    )
                if isinstance(patch_target, dict) and patch_target.get("skill_id") and patch_target.get("step_id"):
                    clean_patch = {
                        "skill_id": _clean_text(patch_target["skill_id"], 48),
                        "step_id": _clean_text(patch_target["step_id"], 48),
                        "mode": "add_fallback" if suggestion_kind == "fallback_branch" else "replace_step",
                        "has_failure_evidence": has_failure_evidence,
                    }

            if self._epoch != entry_epoch or self._active_session is not sess:
                raise ValueError("示教会话在结束前已失效，临时记录已清空。")

            # Immediately discard ephemeral session buffer once compiled into reviewable draft
            self._active_session = None

            if len(self._drafts) >= MAX_DRAFTS:
                oldest = next(iter(self._drafts))
                self._drafts.pop(oldest, None)

            draft_id = f"draft_{uuid.uuid4().hex[:10]}"
            now = round(time.time(), 3)
            draft = {
                "draft_id": draft_id,
                "name": draft_name,
                "scope": scope,
                "slots": slots,
                "steps": events,
                "source_mode": source_mode,
                "suggestion_kind": suggestion_kind,
                "patch_target": clean_patch,
                "correction_comparison": correction_comparison,
                "uncertainties": draft_uncertainties,
                "status": "ready_for_review",
                "confirmed": False,
                "persisted": False,
                "created_at": now,
                "updated_at": now,
            }
            self._drafts[draft_id] = draft
            out = deepcopy(draft)
        self._notify_changed()
        return {"ok": True, "draft": out}

    def cancel_teaching(self, *, reason: str = "user_cancelled") -> Dict[str, Any]:
        with self._lock:
            self._epoch += 1
            cleared = self._active_session is not None
            self._active_session = None
            if reason:
                self._last_revoke_reason = _clean_text(reason, 64)
        self._notify_changed()
        return {"ok": True, "cancelled": cleared}

    # ── Entry 2: Takeover Correction (after AI failure or human takeover) ──

    def start_takeover_correction(
        self,
        *,
        name: str = "",
        scope: Optional[Dict[str, Any]] = None,
        failed_step: Optional[Dict[str, Any]] = None,
        failure_reason: str = "",
        takeover_reason: str = "",
        failed_effect_status: str = "UNKNOWN",
        preferred_suggestion: str = "replace_step",
        patch_skill_id: str = "",
        patch_step_id: str = "",
    ) -> Dict[str, Any]:
        """Start explicit takeover correction session (can patch one step of an existing skill)."""
        with self._lock:
            self._check_authorized_locked()
            if self._active_session is not None:
                raise ValueError("当前已有进行中的示教会话，请先结束或取消。")
            kws = self._get_sensitive_keywords()
            clean_scope = _sanitize_scope(scope)
            is_sens, sens_code, sens_detail = detect_sensitive_context(
                window=scope if isinstance(scope, dict) else None,
                texts=(name, failure_reason, takeover_reason),
                sensitive_keywords=kws,
            )
            if is_sens:
                raise ValueError(f"敏感上下文拦截，已拒绝开启接管纠正（{sens_code}: {sens_detail}）。")

            patch_target: Optional[Dict[str, Any]] = None
            existing_slots: List[Dict[str, Any]] = []
            if patch_skill_id:
                existing = self._skills.get(patch_skill_id)
                if existing is None:
                    raise ValueError(f"未找到待修补的已保存技能：{patch_skill_id}")
                target_step = next((s for s in existing.get("steps") or [] if s.get("step_id") == patch_step_id), None)
                if target_step is None:
                    raise ValueError(f"技能 {patch_skill_id} 中不存在步骤：{patch_step_id}")
                if not clean_scope.get("app_name"):
                    clean_scope = deepcopy(existing.get("scope") or clean_scope)
                existing_slots = deepcopy(existing.get("slots") or [])
                patch_target = {
                    "skill_id": patch_skill_id,
                    "step_id": patch_step_id,
                    "mode": "add_fallback" if preferred_suggestion == "add_fallback" else "replace_step",
                }

            clean_failed_eff = str(failed_effect_status or "UNKNOWN").upper()
            if clean_failed_eff not in ("SUCCESS", "FAILED", "PENDING", "UNKNOWN", "STALE"):
                clean_failed_eff = "UNKNOWN"

            session_id = f"correct_{uuid.uuid4().hex[:10]}"
            self._active_session = {
                "session_id": session_id,
                "source_mode": "takeover_correction",
                "status": "recording",
                "pause_reason": "",
                "name": _clean_text(name, MAX_SKILL_NAME_CHARS)
                or (f"修补技能步骤：{patch_step_id}" if patch_target else "接管纠正技能"),
                "scope": clean_scope,
                "slots": existing_slots,
                "events": [],
                "failure_context": {
                    "failed_effect_status": clean_failed_eff,
                    "failure_reason": _clean_text(failure_reason, 120),
                    "takeover_reason": _clean_text(takeover_reason, 120),
                    "failed_action": _clean_text((failed_step or {}).get("action"), 32).lower()
                    if isinstance(failed_step, dict)
                    else "",
                    "preferred_suggestion": "add_fallback" if preferred_suggestion == "add_fallback" else "replace_step",
                },
                "patch_target": patch_target,
                "epoch": self._epoch,
                "started_at": round(time.time(), 3),
            }
            out = deepcopy(self._active_session)
        self._notify_changed()
        return {"ok": True, "session": out}

    # ── Entry 3: Post-Task Learning (from authorized completed task record) ──

    def record_task_outcome(
        self,
        *,
        goal: str,
        app_hint: str = "",
        status: str = "",
        effect_status_value: str = "UNKNOWN",
        steps_executed: Sequence[Dict[str, Any]] = (),
        evidence: Sequence[Dict[str, Any]] = (),
        window_meta: Optional[Dict[str, Any]] = None,
    ) -> Optional[str]:
        """Lightweight, non-blocking, de-identified capture of a completed authorized task in RAM."""
        if status != "done" or not steps_executed:
            return None
        if not self._lock.acquire(blocking=False):
            return None
        try:
            if self._closed:
                return None
            if self._is_authorized is not None and not self._is_authorized():
                return None
            kws = self._get_sensitive_keywords()
            if detect_sensitive_context(window=window_meta, texts=(goal, app_hint), sensitive_keywords=kws)[0]:
                return None

            scope = _sanitize_scope(
                {
                    "app_name": app_hint or (window_meta or {}).get("process_name", ""),
                    "process_name": (window_meta or {}).get("process_name", ""),
                    "window_class": (window_meta or {}).get("class_name", ""),
                    "window_title_hint": (window_meta or {}).get("window_title") or (window_meta or {}).get("title", ""),
                }
            )
            # Match steps with evidence receipts safely, never retaining plaintext or coordinates
            receipt_by_idx: List[Dict[str, Any]] = []
            for ev in evidence:
                if isinstance(ev, dict) and isinstance(ev.get("result"), dict):
                    receipt_by_idx.append(ev["result"])

            sanitized_steps: List[Dict[str, Any]] = []
            for idx, st in enumerate(steps_executed[:MAX_STEPS_PER_SKILL]):
                if not isinstance(st, dict):
                    continue
                act = _clean_text(st.get("action") or st.get("type"), 32).lower()
                if act not in SUPPORTED_STEP_ACTIONS:
                    continue
                receipt = receipt_by_idx[idx] if idx < len(receipt_by_idx) else None
                entry: Dict[str, Any] = {
                    "action": act,
                    "reason": _clean_text(st.get("reason") or st.get("goal"), 120),
                    "uia_target": _clean_uia_target(st.get("uia_target")),
                    "semantic_anchor": _semantic_region_from_norm(st.get("x_norm"), st.get("y_norm")),
                    "clear_first": bool(st.get("clear_first", False)),
                    "press_enter": bool(st.get("press_enter", False)),
                    "keys": _normalize_hotkey(st.get("keys")),
                    "app_name": sanitize_app_name(str(st.get("app_name") or st.get("query") or "")),
                    "window_action": _clean_text(st.get("window_action"), 32).lower(),
                    "delta": int(st.get("delta") or -360) if act == "scroll" else 0,
                    "ms": int(st.get("ms") or 500) if act == "wait" else 0,
                    "high_risk": bool(st.get("high_risk", False)),
                    "d6_receipt": {
                        "ok": bool(receipt.get("ok")) if isinstance(receipt, dict) else False,
                        "effect_status": effect_status(receipt) if isinstance(receipt, dict) else "UNKNOWN",
                        "changed": receipt.get("changed") if isinstance(receipt, dict) and type(receipt.get("changed")) is bool else None,
                    },
                    "window": {
                        "process_name": scope["process_name"],
                        "title": scope["window_title_hint"],
                        "class_name": scope["window_class"],
                    },
                }
                # Inspect original step text for sensitivity, then drop plaintext immediately!
                if detect_sensitive_context(
                    window=window_meta,
                    uia_target=st.get("uia_target") if isinstance(st.get("uia_target"), dict) else None,
                    texts=(
                        st.get("text"),
                        st.get("query"),
                        st.get("url"),
                        st.get("reason"),
                        st.get("goal"),
                        st.get("target_window"),
                        st.get("app_name"),
                        st.get("keys"),
                    ),
                    privacy_zone=bool(st.get("privacy_zone") or st.get("sensitive_region")),
                    is_password=bool(st.get("is_password")),
                    sensitive_keywords=kws,
                )[0]:
                    return None
                sanitized_steps.append(entry)

            if not sanitized_steps:
                return None
            task_id = f"task_{uuid.uuid4().hex[:10]}"
            self._recent_tasks.appendleft(
                {
                    "task_id": task_id,
                    "goal": _clean_text(goal, MAX_GOAL_CHARS),
                    "scope": scope,
                    "status": "done",
                    "effect_status": str(effect_status_value or "UNKNOWN"),
                    "steps": sanitized_steps,
                    "recorded_at": round(time.time(), 3),
                }
            )
            return task_id
        finally:
            self._lock.release()

    def create_post_task_draft(
        self,
        *,
        task_id: Optional[str] = None,
        task_record: Optional[Dict[str, Any]] = None,
        name: str = "",
    ) -> Dict[str, Any]:
        """Build a reviewable unconfirmed draft from an authorized completed task record."""
        with self._lock:
            self._check_authorized_locked()
            entry_epoch = self._epoch
            kws = self._get_sensitive_keywords()

            if task_record is not None:
                if not isinstance(task_record, dict):
                    raise ValueError("任务记录必须为结构化对象。")
                rec_status = task_record.get("status")
                if rec_status not in ("done", "succeeded") and rec_status is not True:
                    raise ValueError("任务后学习仅接受已成功完成的任务记录。")
                if str(task_record.get("effect_status") or "").upper() in ("FAILED", "STALE"):
                    raise ValueError("失败或失效的任务记录不可用于任务后学习。")
                raw_steps = list(task_record.get("steps") or task_record.get("steps_executed") or [])
                if not raw_steps:
                    raise ValueError("任务记录中缺少可学习的成功动作步骤。")
                raw_scope = task_record.get("scope") or task_record.get("window") or {
                    "app_name": task_record.get("app_hint", ""),
                }
                if detect_sensitive_context(
                    window=raw_scope if isinstance(raw_scope, dict) else None,
                    texts=(task_record.get("goal"), name),
                    sensitive_keywords=kws,
                )[0]:
                    raise ValueError("任务记录包含敏感上下文，已拒绝生成草稿。")
                scope = _sanitize_scope(raw_scope)
                draft_name = name or _clean_text(task_record.get("goal"), MAX_SKILL_NAME_CHARS) or "任务后学习技能"
            else:
                target = None
                if task_id:
                    target = next((t for t in self._recent_tasks if t["task_id"] == task_id), None)
                elif self._recent_tasks:
                    target = self._recent_tasks[0]
                if target is None:
                    raise ValueError("没有可用于任务后学习的已授权成功任务记录。")
                raw_steps = list(target["steps"])
                scope = deepcopy(target["scope"])
                draft_name = name or target["goal"] or "任务后学习技能"

            try:
                draft = self._build_draft(
                    name=draft_name,
                    scope=scope,
                    source_mode="post_task_learning",
                    raw_steps=raw_steps,
                    sensitive_keywords=kws,
                )
            except PermissionError as exc:
                raise ValueError(f"任务动作触发敏感拦截，已拒绝生成草稿（{exc}）。") from exc

            if self._epoch != entry_epoch:
                raise ValueError("授权状态在生成草稿期间发生变化，已清空临时记录。")

            if len(self._drafts) >= MAX_DRAFTS:
                oldest = next(iter(self._drafts))
                self._drafts.pop(oldest, None)
            self._drafts[draft["draft_id"]] = draft
            out = deepcopy(draft)
        self._notify_changed()
        return {"ok": True, "draft": out}

    # ── Draft Editing, Single-Step Replacement, Confirmation & Discard ──

    def edit_draft(
        self,
        draft_id: str,
        *,
        name: Optional[str] = None,
        scope: Optional[Dict[str, Any]] = None,
        add_slot: Optional[Dict[str, Any]] = None,
        add_step: Optional[Dict[str, Any]] = None,
        update_step: Optional[Dict[str, Any]] = None,
        replace_step: Optional[Dict[str, Any]] = None,
        delete_step_id: Optional[str] = None,
        attach_fallback: Optional[Dict[str, Any]] = None,
        patch_mode: Optional[str] = None,
        resolve_uncertainty_code: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Edit an unconfirmed draft in RAM (never writes to disk)."""
        with self._lock:
            self._check_authorized_locked()
            draft = self._drafts.get(draft_id)
            if draft is None:
                raise ValueError(f"未找到草稿：{draft_id}")
            kws = self._get_sensitive_keywords()
            working = deepcopy(draft)

            if name is not None:
                clean_name = _clean_text(name, MAX_SKILL_NAME_CHARS)
                if not clean_name:
                    raise ValueError("技能名称不能为空。")
                is_sens, code, detail = detect_sensitive_context(texts=(clean_name,), sensitive_keywords=kws)
                if is_sens:
                    raise ValueError(f"技能名称触发敏感拦截（{code}: {detail}）。")
                working["name"] = clean_name

            if scope is not None:
                is_sens, code, detail = detect_sensitive_context(window=scope, sensitive_keywords=kws)
                if is_sens:
                    raise ValueError(f"适用范围触发敏感拦截（{code}: {detail}）。")
                working["scope"] = _sanitize_scope(scope)

            if add_slot is not None:
                if not isinstance(add_slot, dict):
                    raise ValueError("参数槽位必须为对象。")
                s_name = _clean_text(add_slot.get("name"), 32).lower()
                s_label = _clean_text(add_slot.get("label"), 48) or s_name
                is_sens, code, detail = detect_sensitive_context(texts=(s_name, s_label), sensitive_keywords=kws)
                if is_sens:
                    raise ValueError(f"参数槽位触发敏感拦截（{code}: {detail}）。")
                if not _SLOT_NAME_RE.match(s_name):
                    raise ValueError("槽位名称须为小写字母开头的标识符（a-z0-9_）。")
                if any(s["name"] == s_name for s in working["slots"]):
                    raise ValueError(f"参数槽位已存在：{s_name}")
                if len(working["slots"]) >= MAX_SLOTS_PER_SKILL:
                    raise ValueError(f"参数槽位数量已达上限（{MAX_SLOTS_PER_SKILL}）。")
                working["slots"].append(
                    {
                        "name": s_name,
                        "label": s_label,
                        "kind": str(add_slot.get("kind") or "text")
                        if str(add_slot.get("kind") or "text") in ("text", "query", "url", "choice")
                        else "text",
                        "required": bool(add_slot.get("required", True)),
                    }
                )

            if add_step is not None:
                if len(working["steps"]) >= MAX_STEPS_PER_SKILL:
                    raise ValueError(f"步骤数已达上限（{MAX_STEPS_PER_SKILL}）。")
                try:
                    compiled, uncs = self._compile_step(
                        add_step,
                        order=len(working["steps"]) + 1,
                        scope=working["scope"],
                        slots=working["slots"],
                        sensitive_keywords=kws,
                    )
                except PermissionError as exc:
                    raise ValueError(f"新增步骤触发敏感拦截（{exc}）。") from exc
                working["steps"].append(compiled)
                working["uncertainties"].extend(uncs)

            if update_step is not None:
                if not isinstance(update_step, dict) or not update_step.get("step_id"):
                    raise ValueError("update_step 必须指定 step_id。")
                sid = str(update_step["step_id"])
                idx = next((i for i, s in enumerate(working["steps"]) if s["step_id"] == sid), -1)
                if idx < 0:
                    raise ValueError(f"未找到步骤：{sid}")
                existing_step = working["steps"][idx]
                self._reject_risk_downgrade(existing_step, update_step)

                merged_raw = {
                    "step_id": sid,
                    "action": update_step.get("action") or existing_step["primary"]["action"],
                    "goal": update_step.get("goal") if "goal" in update_step else existing_step["goal"],
                    "narration": update_step.get("narration") if "narration" in update_step else existing_step["narration"],
                    "uia_target": update_step.get("uia_target")
                    if "uia_target" in update_step
                    else existing_step["primary"].get("uia_target"),
                    "target_label": update_step.get("target_label")
                    if "target_label" in update_step
                    else existing_step["primary"].get("target_label"),
                    "semantic_anchor": update_step.get("semantic_anchor")
                    if "semantic_anchor" in update_step
                    else existing_step["primary"].get("semantic_anchor"),
                    "slot_name": update_step.get("slot_ref")
                    if "slot_ref" in update_step
                    else existing_step["primary"].get("slot_ref"),
                    "clear_first": update_step.get("clear_first", existing_step["primary"].get("clear_first", False)),
                    "press_enter": update_step.get("press_enter", existing_step["primary"].get("press_enter", False)),
                    "keys": update_step.get("keys") if "keys" in update_step else existing_step["primary"].get("keys"),
                    "app_name": update_step.get("target_app")
                    if "target_app" in update_step
                    else existing_step["primary"].get("target_app"),
                    "window_action": update_step.get("window_action")
                    if "window_action" in update_step
                    else existing_step["primary"].get("window_action"),
                    "success_condition": update_step.get("success_condition")
                    if "success_condition" in update_step
                    else existing_step.get("success_condition"),
                    "high_risk": bool(existing_step.get("risk_locked") or update_step.get("high_risk") or update_step.get("risk_level") == "high"),
                }
                try:
                    compiled, _ = self._compile_step(
                        merged_raw,
                        order=existing_step["order"],
                        scope=working["scope"],
                        slots=working["slots"],
                        sensitive_keywords=kws,
                    )
                except PermissionError as exc:
                    raise ValueError(f"编辑步骤触发敏感拦截（{exc}）。") from exc
                compiled["fallback"] = deepcopy(existing_step.get("fallback") or [])
                compiled["state_summary"] = deepcopy(existing_step.get("state_summary") or compiled["state_summary"])
                working["steps"][idx] = compiled

            if replace_step is not None:
                if not isinstance(replace_step, dict) or not replace_step.get("step_id"):
                    raise ValueError("replace_step 必须指定 step_id。")
                sid = str(replace_step["step_id"])
                idx = next((i for i, s in enumerate(working["steps"]) if s["step_id"] == sid), -1)
                if idx < 0:
                    raise ValueError(f"未找到待替换步骤：{sid}")
                existing_step = working["steps"][idx]
                new_step_spec = dict(replace_step.get("new_step") or {})
                self._reject_risk_downgrade(existing_step, new_step_spec)
                new_step_spec["step_id"] = sid
                if existing_step.get("risk_locked"):
                    new_step_spec["high_risk"] = True
                try:
                    compiled, _ = self._compile_step(
                        new_step_spec,
                        order=existing_step["order"],
                        scope=working["scope"],
                        slots=working["slots"],
                        sensitive_keywords=kws,
                    )
                except PermissionError as exc:
                    raise ValueError(f"替换步骤触发敏感拦截（{exc}）。") from exc
                working["steps"][idx] = compiled

            if delete_step_id is not None:
                before_len = len(working["steps"])
                working["steps"] = [s for s in working["steps"] if s["step_id"] != str(delete_step_id)]
                if len(working["steps"]) == before_len:
                    raise ValueError(f"未找到待删除步骤：{delete_step_id}")
                for i, s in enumerate(working["steps"], start=1):
                    s["order"] = i

            if attach_fallback is not None:
                if not isinstance(attach_fallback, dict) or not attach_fallback.get("step_id"):
                    raise ValueError("attach_fallback 必须指定 step_id。")
                sid = str(attach_fallback["step_id"])
                idx = next((i for i, s in enumerate(working["steps"]) if s["step_id"] == sid), -1)
                if idx < 0:
                    raise ValueError(f"未找到步骤：{sid}")
                target_step = working["steps"][idx]
                if len(target_step["fallback"]) >= MAX_FALLBACKS_PER_STEP:
                    raise ValueError(f"单步备用方案已达上限（{MAX_FALLBACKS_PER_STEP}）。")
                fb_spec = dict(attach_fallback.get("fallback_step") or {})
                try:
                    compiled_fb, _ = self._compile_step(
                        fb_spec,
                        order=len(target_step["fallback"]) + 1,
                        scope=working["scope"],
                        slots=working["slots"],
                        sensitive_keywords=kws,
                    )
                except PermissionError as exc:
                    raise ValueError(f"备用方案触发敏感拦截（{exc}）。") from exc
                if compiled_fb["risk_level"] == "high" or target_step["risk_level"] == "high":
                    compiled_fb["risk_level"] = "high"
                    compiled_fb["requires_confirmation"] = True
                    compiled_fb["allow_auto_execute"] = False
                    compiled_fb["risk_locked"] = True
                target_step["fallback"].append(
                    {
                        "fallback_id": f"fb_{uuid.uuid4().hex[:8]}",
                        "goal": compiled_fb["goal"],
                        "primary": compiled_fb["primary"],
                        "success_condition": compiled_fb["success_condition"],
                        "risk_level": compiled_fb["risk_level"],
                        "requires_confirmation": compiled_fb["requires_confirmation"],
                        "allow_auto_execute": False,
                        "user_confirmed_fallback": True,
                    }
                )

            if patch_mode is not None and isinstance(working.get("patch_target"), dict):
                if patch_mode not in ("replace_step", "add_fallback"):
                    raise ValueError("patch_mode 仅支持 replace_step 或 add_fallback。")
                working["patch_target"]["mode"] = patch_mode
                working["suggestion_kind"] = "fallback_branch" if patch_mode == "add_fallback" else "single_step_replace"

            if resolve_uncertainty_code is not None:
                working["uncertainties"] = [
                    u for u in working["uncertainties"] if u.get("code") != str(resolve_uncertainty_code)
                ]

            working["updated_at"] = round(time.time(), 3)
            self._drafts[draft_id] = working
            out = deepcopy(working)
        self._notify_changed()
        return {"ok": True, "draft": out}

    @staticmethod
    def _reject_risk_downgrade(existing_step: Dict[str, Any], patch: Dict[str, Any]) -> None:
        if not existing_step.get("risk_locked") and existing_step.get("risk_level") != "high":
            return
        if (
            ("risk_level" in patch and str(patch.get("risk_level") or "").strip().lower() != "high")
            or ("requires_confirmation" in patch and patch.get("requires_confirmation") is not True)
            or ("allow_auto_execute" in patch and patch.get("allow_auto_execute") is not False)
            or ("high_risk" in patch and patch.get("high_risk") is not True)
        ):
            raise ValueError("高风险步骤强制锁定，不得弱化风险等级或改为自动执行。")

    def discard_draft(self, draft_id: str) -> Dict[str, Any]:
        with self._lock:
            removed = self._drafts.pop(draft_id, None) is not None
        self._notify_changed()
        return {"ok": True, "discarded": removed, "draft_id": draft_id}

    def confirm_draft(self, draft_id: str, *, confirmed: Any = False) -> Dict[str, Any]:
        """Persist a draft as a semantic skill ONLY when `confirmed is True` (strict bool)."""
        if confirmed is not True:
            raise ValueError("必须由用户显式确认（confirmed=True）才能保存技能，草稿未落盘。")
        with self._lock:
            self._check_authorized_locked()
            entry_epoch = self._epoch
            draft = self._drafts.get(draft_id)
            if draft is None:
                raise ValueError(f"未找到待确认草稿：{draft_id}")
            if not draft.get("steps"):
                raise ValueError("空步骤草稿无法保存。")
            kws = self._get_sensitive_keywords()

            # Re-verify draft metadata, scope, slots, steps & fallbacks against current dynamic sensitive keywords
            is_meta_sens, meta_code, meta_detail = detect_sensitive_context(
                window=draft.get("scope") if isinstance(draft.get("scope"), dict) else None,
                texts=(
                    draft.get("name"),
                    (draft.get("scope") or {}).get("window_title_hint"),
                    *[s.get("name") for s in (draft.get("slots") or []) if isinstance(s, dict)],
                    *[s.get("label") for s in (draft.get("slots") or []) if isinstance(s, dict)],
                ),
                sensitive_keywords=kws,
            )
            if is_meta_sens:
                raise ValueError(f"草稿元数据包含敏感信息，拒绝保存（{meta_code}: {meta_detail}）。")

            # Re-verify every step's risk lock and sensitivity before persisting
            for st in draft["steps"]:
                if st.get("risk_level") == "high" or st.get("risk_locked"):
                    if st.get("requires_confirmation") is not True or st.get("allow_auto_execute") is not False:
                        raise ValueError("高风险步骤安全约束异常，拒绝保存。")
                is_sens, code, detail = detect_sensitive_context(
                    texts=(st.get("goal"), st.get("narration"), (st.get("primary") or {}).get("semantic_anchor")),
                    uia_target=(st.get("primary") or {}).get("uia_target"),
                    sensitive_keywords=kws,
                )
                if is_sens:
                    raise ValueError(f"草稿包含敏感信息，拒绝保存（{code}: {detail}）。")
                for fb in st.get("fallback") or []:
                    if not isinstance(fb, dict):
                        continue
                    fb_sens, fb_code, fb_detail = detect_sensitive_context(
                        texts=(fb.get("goal"), (fb.get("primary") or {}).get("semantic_anchor")),
                        uia_target=(fb.get("primary") or {}).get("uia_target"),
                        sensitive_keywords=kws,
                    )
                    if fb_sens:
                        raise ValueError(f"草稿备用方案包含敏感信息，拒绝保存（{fb_code}: {fb_detail}）。")

            now = round(time.time(), 3)
            patch_target = draft.get("patch_target")
            new_skills = deepcopy(self._skills)

            if isinstance(patch_target, dict) and patch_target.get("skill_id") and patch_target.get("step_id"):
                sid = str(patch_target["skill_id"])
                target_step_id = str(patch_target["step_id"])
                mode = str(patch_target.get("mode") or "replace_step")
                existing = new_skills.get(sid)
                if existing is None:
                    raise ValueError(f"待修补的已保存技能不存在：{sid}")
                idx = next((i for i, s in enumerate(existing["steps"]) if s["step_id"] == target_step_id), -1)
                if idx < 0:
                    raise ValueError(f"待修补步骤不存在：{target_step_id}")

                new_step = deepcopy(draft["steps"][0])
                orig_step = existing["steps"][idx]
                if orig_step.get("risk_locked") or orig_step.get("risk_level") == "high":
                    new_step["risk_level"] = "high"
                    new_step["requires_confirmation"] = True
                    new_step["allow_auto_execute"] = False
                    new_step["risk_locked"] = True

                if mode == "add_fallback":
                    if len(orig_step.get("fallback") or []) >= MAX_FALLBACKS_PER_STEP:
                        raise ValueError(f"该步骤备用方案已达上限（{MAX_FALLBACKS_PER_STEP}）。")
                    orig_step.setdefault("fallback", []).append(
                        {
                            "fallback_id": f"fb_{uuid.uuid4().hex[:8]}",
                            "goal": new_step["goal"],
                            "primary": new_step["primary"],
                            "success_condition": new_step["success_condition"],
                            "risk_level": new_step["risk_level"],
                            "requires_confirmation": new_step["requires_confirmation"],
                            "allow_auto_execute": False,
                            "user_confirmed_fallback": True,
                        }
                    )
                else:
                    new_step["step_id"] = target_step_id
                    new_step["order"] = orig_step["order"]
                    existing["steps"][idx] = new_step
                    if isinstance(existing.get("path_stats"), dict):
                        existing["path_stats"].pop(target_step_id, None)
                    if isinstance(existing.get("optimization_suggestions"), list):
                        for sugg in existing["optimization_suggestions"]:
                            if isinstance(sugg, dict) and sugg.get("step_id") == target_step_id and sugg.get("status") == "pending":
                                sugg["status"] = "dismissed"
                                sugg["dismissed_at"] = now

                # Merge newly introduced parameterized slots
                existing_slot_names = {s["name"] for s in existing.get("slots") or []}
                for sl in draft.get("slots") or []:
                    if sl["name"] not in existing_slot_names and len(existing["slots"]) < MAX_SLOTS_PER_SKILL:
                        existing["slots"].append(deepcopy(sl))
                        existing_slot_names.add(sl["name"])

                existing["revision"] = int(existing.get("revision") or 1) + 1
                existing["updated_at"] = now
                existing["last_patch_mode"] = mode
                if draft.get("source_mode") == "takeover_correction" and isinstance(existing.get("proficiency"), dict):
                    prof = existing["proficiency"]
                    prof["takeover_corrections"] = int(prof.get("takeover_corrections", 0)) + 1
                    prof["recent_takeovers"] = int(prof.get("recent_takeovers", 0)) + 1
                    prof["consecutive_verified_successes"] = 0
                    if int(prof.get("level", 1)) > 2:
                        prof["level"] = 2
                        prof["label"] = "尝试执行"
                        prof["demotion_count"] = int(prof.get("demotion_count", 0)) + 1
                        prof["last_demotion_reason"] = "takeover_correction_patch"
                        existing["autonomous_execution_enabled"] = False
                rev_hist = list(existing.get("revision_history") or [])
                rev_hist.append(
                    {
                        "revision": existing["revision"],
                        "updated_at": now,
                        "change_type": f"patch_{mode}",
                        "source_mode": draft["source_mode"],
                        "summary": f"通过接管纠正修补步骤（{mode}）",
                        "step_count": len(existing.get("steps") or []),
                        "slot_names": [s["name"] for s in existing.get("slots") or []],
                    }
                )
                existing["revision_history"] = rev_hist[-MAX_REVISIONS_PER_SKILL:]
                saved_skill = existing
            else:
                if len(new_skills) >= MAX_SKILLS:
                    raise ValueError(f"已保存技能数量已达上限（{MAX_SKILLS}）。")
                skill_id = f"skill_{uuid.uuid4().hex[:10]}"
                saved_skill = {
                    "skill_id": skill_id,
                    "name": draft["name"],
                    "description": "",
                    "tags": [],
                    "enabled": True,
                    "scope": deepcopy(draft["scope"]),
                    "slots": deepcopy(draft["slots"]),
                    "steps": deepcopy(draft["steps"]),
                    "source_mode": draft["source_mode"],
                    "revision": 1,
                    "revision_history": [
                        {
                            "revision": 1,
                            "updated_at": now,
                            "change_type": "created",
                            "source_mode": draft["source_mode"],
                            "summary": f"通过 {draft['source_mode']} 确认保存",
                            "step_count": len(draft["steps"]),
                            "slot_names": [s["name"] for s in draft.get("slots") or []],
                        }
                    ],
                    "confirmed": True,
                    "autonomous_execution_enabled": False,
                    "created_at": now,
                    "updated_at": now,
                }
                new_skills[skill_id] = saved_skill

            if self._epoch != entry_epoch:
                raise ValueError("授权状态已变更，取消保存技能。")

            # Atomic validated disk write; on failure, in-memory `_skills` stays untouched!
            self._persist_skills_locked(new_skills)
            self._skills = new_skills
            self._drafts.pop(draft_id, None)
            out_skill = deepcopy(saved_skill)
        self._notify_changed()
        return {"ok": True, "skill": out_skill}

    def delete_skill(self, skill_id: str) -> Dict[str, Any]:
        with self._lock:
            self._check_authorized_locked()
            if skill_id not in self._skills:
                return {"ok": True, "removed": False, "skill_id": skill_id}
            new_skills = deepcopy(self._skills)
            new_skills.pop(skill_id, None)
            self._persist_skills_locked(new_skills)
            self._skills = new_skills
        self._notify_changed()
        return {"ok": True, "removed": True, "skill_id": skill_id}

    # ── Revocation / Emergency Stop / Shutdown Cleanup ──

    def revoke_and_clear(self, *, reason: str = "revoked", shutdown: bool = False) -> Dict[str, Any]:
        """Immediately wipe active session, unconfirmed drafts, and recent task buffers."""
        with self._lock:
            stats = self._clear_ephemeral_locked(reason=reason)
            if shutdown:
                self._closed = True
        if not shutdown:
            self._notify_changed()
        return {"ok": True, "reason": str(reason), "shutdown": bool(shutdown), **stats}

    # ── Unified Action Dispatcher (for local HTTP / WS bridge) ──

    def handle_action(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("请求体必须为 JSON 对象。")
        if any(str(k).strip().lower() == "source" for k in payload.keys()):
            raise ValueError("技能学习接口不接受外部来源。")
        op = str(payload.get("op") or payload.get("action") or "").strip().lower()
        if op == "status":
            return {"ok": True, **self.snapshot()}
        if op == "start_active":
            return self.start_active_teaching(
                name=str(payload.get("name") or ""),
                scope=payload.get("scope") if isinstance(payload.get("scope"), dict) else None,
                narration=str(payload.get("narration") or ""),
            )
        if op == "pause":
            return self.pause_teaching(reason=str(payload.get("reason") or "user_paused"))
        if op == "resume":
            return self.resume_teaching(
                window=payload.get("window") if isinstance(payload.get("window"), dict) else None,
            )
        if op == "record_step":
            step = payload.get("step")
            if not isinstance(step, dict):
                raise ValueError("record_step 需要 step 对象。")
            return self.record_teaching_step(step)
        if op == "finish":
            return self.finish_teaching(
                name=str(payload.get("name")) if payload.get("name") is not None else None,
            )
        if op == "cancel":
            return self.cancel_teaching(reason=str(payload.get("reason") or "user_cancelled"))
        if op == "start_takeover":
            return self.start_takeover_correction(
                name=str(payload.get("name") or ""),
                scope=payload.get("scope") if isinstance(payload.get("scope"), dict) else None,
                failed_step=payload.get("failed_step") if isinstance(payload.get("failed_step"), dict) else None,
                failure_reason=str(payload.get("failure_reason") or ""),
                takeover_reason=str(payload.get("takeover_reason") or ""),
                failed_effect_status=str(payload.get("failed_effect_status") or "UNKNOWN"),
                preferred_suggestion=str(payload.get("preferred_suggestion") or "replace_step"),
                patch_skill_id=str(payload.get("patch_skill_id") or ""),
                patch_step_id=str(payload.get("patch_step_id") or ""),
            )
        if op == "post_task_draft":
            return self.create_post_task_draft(
                task_id=str(payload.get("task_id")) if payload.get("task_id") else None,
                task_record=payload.get("task_record") if isinstance(payload.get("task_record"), dict) else None,
                name=str(payload.get("name") or ""),
            )
        if op == "edit_draft":
            return self.edit_draft(
                str(payload.get("draft_id") or ""),
                name=payload.get("name") if "name" in payload else None,
                scope=payload.get("scope") if isinstance(payload.get("scope"), dict) else None,
                add_slot=payload.get("add_slot") if isinstance(payload.get("add_slot"), dict) else None,
                add_step=payload.get("add_step") if isinstance(payload.get("add_step"), dict) else None,
                update_step=payload.get("update_step") if isinstance(payload.get("update_step"), dict) else None,
                replace_step=payload.get("replace_step") if isinstance(payload.get("replace_step"), dict) else None,
                delete_step_id=str(payload.get("delete_step_id")) if payload.get("delete_step_id") else None,
                attach_fallback=payload.get("attach_fallback") if isinstance(payload.get("attach_fallback"), dict) else None,
                patch_mode=str(payload.get("patch_mode")) if payload.get("patch_mode") else None,
                resolve_uncertainty_code=str(payload.get("resolve_uncertainty_code"))
                if payload.get("resolve_uncertainty_code")
                else None,
            )
        if op == "confirm_draft":
            return self.confirm_draft(
                str(payload.get("draft_id") or ""),
                confirmed=payload.get("confirmed", False),
            )
        if op == "discard_draft":
            return self.discard_draft(str(payload.get("draft_id") or ""))
        if op == "delete_skill":
            return self.delete_skill(str(payload.get("skill_id") or ""))
        if op == "clear":
            return self.revoke_and_clear(reason=str(payload.get("reason") or "manual_clear"))
        raise ValueError(f"不支持的技能学习操作：{op or '空'}")

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "version": SKILL_TEACHING_VERSION,
                "local_only": True,
                "autonomous_execution_enabled": False,
                "closed": self._closed,
                "active_session": deepcopy(self._active_session),
                "drafts": [deepcopy(d) for d in self._drafts.values()],
                "draft_count": len(self._drafts),
                "recent_task_ids": [t["task_id"] for t in self._recent_tasks],
                "skills": [deepcopy(s) for s in self._skills.values()],
                "skill_count": len(self._skills),
                "last_revoke_reason": self._last_revoke_reason,
            }
