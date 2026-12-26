"""Personal proper-noun hotwords & exact homophone normalization for local ASR.

- Built-in dictionary covers high-frequency personal / engineering proper nouns
  (Orca, parasite, Muse, Breeze, 鹈鹕, Anthropic, Gemini, Tauri, Rust,
  sherpa-onnx, FunASR, GitHub, etc.).
- Strictly performs targeted proper-noun & exact homophone normalization using a
  single-pass longest-match regex (with Latin word boundaries and URL/path
  pass-through) so ordinary Chinese/English conversation is NEVER altered.
- Generates a comma-separated native hotwords string for sherpa-onnx Qwen3-ASR
  (`OfflineRecognizer.from_qwen3_asr(..., hotwords=...)`).
- Persists user-customized hotwords and alias mappings to a local JSON file.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Dict, List, Optional, Tuple


# Built-in canonical terms (also exported to sherpa-onnx Qwen3-ASR native hotwords)
BUILTIN_HOTWORD_TERMS: Tuple[str, ...] = (
    "Orca",
    "parasite",
    "Muse",
    "Breeze",
    "鹈鹕",
    "Anthropic",
    "Gemini",
    "Tauri",
    "Rust",
    "sherpa-onnx",
    "FunASR",
    "GitHub",
    "Claude",
    "OpenAI",
    "Ollama",
    "Playwright",
    "WebView2",
    "Qwen3-ASR",
    "Silero VAD",
    "Smart Turn",
    "Obsidian",
    "FastAPI",
    "TypeScript",
    "Python",
    "ONNX",
)

# Built-in exact homophone & casing normalization rules: alias -> canonical
# Carefully curated so NO common Chinese word or English substring is ever mis-corrected.
BUILTIN_HOMOPHONE_MAP: Dict[str, str] = {
    # Orca
    "欧卡": "Orca",
    "奥卡": "Orca",
    "欧喀": "Orca",
    "歐卡": "Orca",
    "奧卡": "Orca",
    "o卡": "Orca",
    "O卡": "Orca",
    "orca": "Orca",
    # parasite
    "帕拉赛特": "parasite",
    "帕拉塞特": "parasite",
    "佩拉赛特": "parasite",
    "parasite": "parasite",
    # Muse
    "缪斯": "Muse",
    "谬斯": "Muse",
    "妙斯": "Muse",
    "muse": "Muse",
    # Breeze
    "布里兹": "Breeze",
    "布瑞兹": "Breeze",
    "布里斯": "Breeze",
    "breeze": "Breeze",
    # 鹈鹕 (avoid 提壶 which appears in ordinary idioms like 提壶倒水)
    "提胡": "鹈鹕",
    "题胡": "鹈鹕",
    "蹄胡": "鹈鹕",
    "涕胡": "鹈鹕",
    "锑胡": "鹈鹕",
    # Anthropic
    "安索匹克": "Anthropic",
    "安瑟匹克": "Anthropic",
    "安思罗匹克": "Anthropic",
    "安斯拉匹克": "Anthropic",
    "anthropic": "Anthropic",
    # Gemini
    "杰米尼": "Gemini",
    "杰米奈": "Gemini",
    "吉米尼": "Gemini",
    "吉米奈": "Gemini",
    "gemini": "Gemini",
    # Tauri
    "陶瑞": "Tauri",
    "托瑞": "Tauri",
    "塔瑞": "Tauri",
    "tauri": "Tauri",
    # Rust (avoid bare 拉斯 which collides with 拉斯维加斯)
    "拉斯特": "Rust",
    "rust": "Rust",
    # sherpa-onnx
    "雪帕": "sherpa-onnx",
    "夏帕": "sherpa-onnx",
    "sherpa onnx": "sherpa-onnx",
    "sherpa_onnx": "sherpa-onnx",
    "sherpaonnx": "sherpa-onnx",
    "sherpa-onnx": "sherpa-onnx",
    # FunASR
    "泛ASR": "FunASR",
    "凡ASR": "FunASR",
    "fun asr": "FunASR",
    "fun-asr": "FunASR",
    "funasr": "FunASR",
    # GitHub
    "给特哈布": "GitHub",
    "基特哈布": "GitHub",
    "吉特哈布": "GitHub",
    "git hub": "GitHub",
    "github": "GitHub",
    # Companion engineering proper nouns
    "克劳德": "Claude",
    "claude": "Claude",
    "open ai": "OpenAI",
    "openai": "OpenAI",
    "奥拉玛": "Ollama",
    "欧拉玛": "Ollama",
    "ollama": "Ollama",
    "playwright": "Playwright",
    "webview2": "WebView2",
    "web view 2": "WebView2",
    "webview 2": "WebView2",
    "qwen3-asr": "Qwen3-ASR",
    "qwen3 asr": "Qwen3-ASR",
    "qwen 3 asr": "Qwen3-ASR",
    "silero vad": "Silero VAD",
    "silero-vad": "Silero VAD",
    "silerovad": "Silero VAD",
    "smart turn": "Smart Turn",
    "smart-turn": "Smart Turn",
    "smartturn": "Smart Turn",
    "obsidian": "Obsidian",
    "fastapi": "FastAPI",
    "fast api": "FastAPI",
    "typescript": "TypeScript",
    "type script": "TypeScript",
    "python": "Python",
    "onnx": "ONNX",
}

_URL_OR_EMAIL_PATTERN = r"https?://\S+|[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}"
_ASCII_WORD_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _\-+#.]*[A-Za-z0-9]$|^[A-Za-z0-9]$")
_LATIN_EDGE_START_RE = re.compile(r"^[A-Za-z0-9_]")
_LATIN_EDGE_END_RE = re.compile(r"[A-Za-z0-9_]$")


def local_hotwords_config_path() -> Optional[Path]:
    root = os.environ.get("LOCALAPPDATA")
    return Path(root) / "Orca Voice Companion" / "hotwords.json" if root else None


def parse_custom_rules_text(raw_text: str) -> Tuple[List[str], Dict[str, str]]:
    """Parse user-friendly multi-line custom hotwords & replacement rules.

    Supported line formats:
      - `错词 => 正词` / `错词 -> 正词` / `错词=正词` / `错词:正词`
      - `错词1, 错词2 => 正词` (multiple comma-separated aliases on the left)
      - `专名` (standalone term: adds to native ASR hotwords & exact casing)
      - Blank lines and `#` comment lines are ignored.
    """
    terms: List[str] = []
    seen_terms: set[str] = set()
    replacements: Dict[str, str] = {}

    for raw_line in (raw_text or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        sep_match = re.search(r"\s*(?:=>|->|＝>|＝|=|：)\s*", line)
        if sep_match:
            left = line[: sep_match.start()].strip()
            right = line[sep_match.end() :].strip()
            if not left or not right or len(right) > 64:
                continue
            if right not in seen_terms:
                seen_terms.add(right)
                terms.append(right)
            for alias in re.split(r"[,，/|]+", left):
                a = alias.strip()
                if a and len(a) <= 64 and a != right:
                    replacements[a] = right
        else:
            for item in re.split(r"[,，]+", line):
                term = item.strip()
                if term and len(term) <= 64 and term not in seen_terms:
                    seen_terms.add(term)
                    terms.append(term)
    return terms, replacements


def format_custom_rules_text(
    custom_terms: List[str],
    custom_replacements: Dict[str, str],
) -> str:
    """Render persisted custom terms & replacements into clean editable lines."""
    lines: List[str] = []
    grouped: Dict[str, List[str]] = {}
    for alias, target in custom_replacements.items():
        a = str(alias).strip()
        t = str(target).strip()
        if not a or not t:
            continue
        grouped.setdefault(t, []).append(a)
    covered_targets = set(grouped.keys())
    for target, aliases in grouped.items():
        lines.append(f"{', '.join(aliases)} => {target}")
    for term in custom_terms:
        t = str(term).strip()
        if t and t not in covered_targets:
            lines.append(t)
    return "\n".join(lines)


def _is_latin_token(text: str) -> bool:
    return bool(_ASCII_WORD_RE.match(text))


class HotwordManager:
    """Thread-safe personal proper-noun hotword & exact homophone normalizer."""

    def __init__(
        self,
        config_path: Optional[Path] = None,
        *,
        enabled: bool = True,
        native_asr_supported: bool = True,
    ) -> None:
        self.config_path: Optional[Path] = Path(config_path) if config_path is not None else None
        self._lock = threading.RLock()
        self.enabled: bool = bool(enabled)
        self.native_asr_supported: bool = bool(native_asr_supported)
        self.custom_terms: List[str] = []
        self.custom_replacements: Dict[str, str] = {}

        self._compiled_regex: Optional[re.Pattern[str]] = None
        self._lookup_lower: Dict[str, str] = {}
        self._lookup_exact: Dict[str, str] = {}
        self._total_normalized_turns: int = 0
        self._total_replacements: int = 0
        self._last_hits: List[Dict[str, str]] = []

        self._load_persisted()
        self._rebuild_matcher_locked()

    def _load_persisted(self) -> None:
        if self.config_path is None or not self.config_path.is_file():
            return
        try:
            data = json.loads(self.config_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(data, dict):
            return
        if isinstance(data.get("enabled"), bool):
            self.enabled = data["enabled"]
        raw_terms = data.get("custom_terms")
        if isinstance(raw_terms, list):
            cleaned_terms: List[str] = []
            seen: set[str] = set()
            for item in raw_terms:
                t = str(item).strip()
                if t and len(t) <= 64 and t not in seen:
                    seen.add(t)
                    cleaned_terms.append(t)
            self.custom_terms = cleaned_terms
        raw_repl = data.get("custom_replacements")
        if isinstance(raw_repl, dict):
            cleaned_repl: Dict[str, str] = {}
            for k, v in raw_repl.items():
                ks = str(k).strip()
                vs = str(v).strip()
                if ks and vs and len(ks) <= 64 and len(vs) <= 64 and ks != vs:
                    cleaned_repl[ks] = vs
            self.custom_replacements = cleaned_repl

    def _save_persisted_locked(self) -> None:
        if self.config_path is None:
            return
        payload = {
            "enabled": bool(self.enabled),
            "custom_terms": list(self.custom_terms),
            "custom_replacements": dict(self.custom_replacements),
            "saved_at": round(time.time(), 3),
        }
        try:
            self.config_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.config_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            tmp.replace(self.config_path)
        except OSError:
            pass

    def _rebuild_matcher_locked(self) -> None:
        merged: Dict[str, str] = dict(BUILTIN_HOMOPHONE_MAP)
        # User custom terms also normalize their exact ASCII case if Latin
        for term in self.custom_terms:
            if _is_latin_token(term):
                merged[term.lower()] = term
        # User custom replacements take precedence over built-ins
        for alias, target in self.custom_replacements.items():
            merged[alias] = target
            if _is_latin_token(target):
                merged.setdefault(target.lower(), target)

        self._lookup_exact = {}
        self._lookup_lower = {}
        # Longest patterns first so compound names like "sherpa-onnx" beat "onnx"
        items = sorted(merged.items(), key=lambda kv: (-len(kv[0]), kv[0]))
        parts: List[str] = [_URL_OR_EMAIL_PATTERN]
        seen_pat: set[str] = set()
        for alias, target in items:
            if not alias or not target:
                continue
            key_lower = alias.lower()
            self._lookup_exact[alias] = target
            self._lookup_lower[key_lower] = target

            escaped = re.escape(alias)
            if _LATIN_EDGE_START_RE.search(alias):
                escaped = r"(?<![A-Za-z0-9_])" + escaped
            if _LATIN_EDGE_END_RE.search(alias):
                escaped = escaped + r"(?![A-Za-z0-9_])"
            if escaped.lower() in seen_pat:
                continue
            seen_pat.add(escaped.lower())
            parts.append(escaped)

        self._compiled_regex = re.compile("|".join(parts), re.IGNORECASE) if parts else None

    def get_native_hotwords_list(self) -> List[str]:
        with self._lock:
            out: List[str] = []
            seen: set[str] = set()
            for t in BUILTIN_HOTWORD_TERMS:
                if t not in seen:
                    seen.add(t)
                    out.append(t)
            for t in self.custom_terms:
                if t and t not in seen:
                    seen.add(t)
                    out.append(t)
            for t in self.custom_replacements.values():
                if t and t not in seen:
                    seen.add(t)
                    out.append(t)
            return out

    def get_native_hotwords_str(self) -> str:
        """Comma-separated UTF-8 hotwords string for sherpa-onnx Qwen3-ASR."""
        if not self.enabled:
            return ""
        # Strip commas from individual terms so ASCII ',' stays a clean delimiter
        cleaned = [t.replace(",", " ").strip() for t in self.get_native_hotwords_list() if t.strip()]
        return ",".join(cleaned)

    def normalize(self, text: str, *, record_stats: bool = True) -> Dict[str, Any]:
        """Apply exact proper-noun & homophone normalization without touching ordinary speech."""
        original = text or ""
        with self._lock:
            if not self.enabled or not original.strip() or self._compiled_regex is None:
                return {"text": original, "original": original, "changed": False, "hits": []}

            hits: List[Dict[str, str]] = []

            def _replace(match: re.Match[str]) -> str:
                matched = match.group(0)
                # Pass-through URLs and emails untouched
                if "://" in matched or "@" in matched:
                    return matched
                target = self._lookup_exact.get(matched)
                if target is None:
                    target = self._lookup_lower.get(matched.lower())
                if target is None or target == matched:
                    return matched
                hits.append({"from": matched, "to": target})
                return target

            corrected = self._compiled_regex.sub(_replace, original)
            changed = corrected != original
            if record_stats and changed:
                self._total_normalized_turns += 1
                self._total_replacements += len(hits)
                self._last_hits = hits[-10:]
            return {
                "text": corrected,
                "original": original,
                "changed": changed,
                "hits": hits,
            }

    def update_config(
        self,
        *,
        enabled: Optional[bool] = None,
        custom_terms: Optional[List[str]] = None,
        custom_replacements: Optional[Dict[str, str]] = None,
        custom_rules_text: Optional[str] = None,
    ) -> Dict[str, Any]:
        with self._lock:
            if enabled is not None:
                if type(enabled) is not bool:
                    raise ValueError("enabled 必须是布尔值")
                self.enabled = enabled
            if custom_rules_text is not None:
                if not isinstance(custom_rules_text, str):
                    raise ValueError("custom_rules_text 必须是字符串")
                parsed_terms, parsed_repl = parse_custom_rules_text(custom_rules_text)
                self.custom_terms = parsed_terms
                self.custom_replacements = parsed_repl
            else:
                if custom_terms is not None:
                    if not isinstance(custom_terms, list):
                        raise ValueError("custom_terms 必须是数组")
                    cleaned_t: List[str] = []
                    seen: set[str] = set()
                    for item in custom_terms:
                        t = str(item).strip()
                        if t and len(t) <= 64 and t not in seen:
                            seen.add(t)
                            cleaned_t.append(t)
                    self.custom_terms = cleaned_t
                if custom_replacements is not None:
                    if not isinstance(custom_replacements, dict):
                        raise ValueError("custom_replacements 必须是对象")
                    cleaned_r: Dict[str, str] = {}
                    for k, v in custom_replacements.items():
                        ks = str(k).strip()
                        vs = str(v).strip()
                        if ks and vs and len(ks) <= 64 and len(vs) <= 64 and ks != vs:
                            cleaned_r[ks] = vs
                    self.custom_replacements = cleaned_r

            self._rebuild_matcher_locked()
            self._save_persisted_locked()
            return self.snapshot()

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            native_terms = self.get_native_hotwords_list()
            return {
                "ready": True,
                "enabled": bool(self.enabled),
                "native_asr_hotwords_supported": bool(self.native_asr_supported),
                "native_hotword_count": len(native_terms),
                "builtin_term_count": len(BUILTIN_HOTWORD_TERMS),
                "builtin_rule_count": len(BUILTIN_HOMOPHONE_MAP),
                "builtin_terms": list(BUILTIN_HOTWORD_TERMS),
                "custom_terms": list(self.custom_terms),
                "custom_replacements": dict(self.custom_replacements),
                "custom_rules_text": format_custom_rules_text(self.custom_terms, self.custom_replacements),
                "config_path": str(self.config_path) if self.config_path else "",
                "total_normalized_turns": self._total_normalized_turns,
                "total_replacements": self._total_replacements,
                "last_hits": list(self._last_hits),
            }
