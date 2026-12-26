"""Agent Command Mode safety policy (2A), deliverable detection, and Head+Tail spoken distiller (v18).

Policy 2A:
  - Normal queries, web search, reading/writing code, running tests/builds, and dispatching
    subagents are direct-sent on release (when ordinary chat + auto_send_on_release are enabled).
  - ONLY explicit high-risk destructive or external-broadcast operations trigger a lightweight
    secondary confirmation button (Esc / F8 cancels immediately without sending):
      1. Recursive/bulk directory or file deletion (`rm -rf`, `Remove-Item`, `rmdir /s`, 删目录/清空文件夹...)
      2. Destructive Git history / force ops (`git push --force` / `-f`, `git reset --hard`, `git clean -fd`, 强推/删主分支)
      3. Disk / database wipe or format (格式化磁盘/清空数据库/DROP TABLE/TRUNCATE/关机重启)
      4. External communications / public broadcast / financial ops (发邮件/发 Slack/发群消息/发微信/飞书/转账付款)

Deliverable Detection:
  - Distinguishes substantive work deliverables (`::orca-visual`, Markdown code blocks, tables,
    images, created/modified file paths or artifact links, structured/long reports) from pure
    short spoken Q&A so parasite yields foreground to the Orca main window only when there is
    real visual/file/report output to inspect.

Spoken Sanitizer & Head+Tail Distiller (v18):
  - Applied ONLY to the text sent to Breeze TTS; full Markdown/code/visual replies remain intact.
  - Completely strips `::orca-visual{...}` tags, all standalone filenames (`.html`, `.py`, `.md`,
    `.json`, `.png`, etc.), local file paths, URLs, code blocks, pipe tables, and technical
    bracketed metadata.
  - Pure natural-language replies (no code blocks/tables/visuals/files) use a relaxed threshold
    (~260 chars) so away-from-screen speech carries richer context without premature truncation.
  - When replies are long or carry a visual/work deliverable, automatically detects interactive
    tail questions/confirmations/choices (last 1-2 sentences) and distills in Head + Tail mode:
    Head core conclusion (1-2 sentences) + short transition cue (`细节我放屏幕上了。` or visual hint)
    + COMPLETE preserved tail interactive question(s). Replies without tail questions close
    gracefully in Head-only mode.
"""

from __future__ import annotations

import re
import sys
from typing import Any, Dict, List, Optional, Tuple
import unicodedata

sys.dont_write_bytecode = True

CODE_BLOCK_SPOKEN_HINT = "细节代码可在窗口查看。"
VISUAL_OPENED_SPOKEN_HINT = "页面已经为你打开了。"
DELIVERABLE_OPENED_SPOKEN_HINT = "详细结果已经在窗口为你打开了。"
LONG_REPLY_SPOKEN_HINT = "完整内容可在窗口查看。"
TAIL_BRIDGE_SPOKEN_HINT = "细节我放屏幕上了。"
EMPTY_SPOKEN_FALLBACK = "细节内容可在窗口查看。"
DEFAULT_MAX_SPOKEN_CHARS = 180
PLAIN_TEXT_MAX_SPOKEN_CHARS = 260


# ── Policy 2A: High-Risk Destructive / External-Send Patterns ──

_HIGH_RISK_RULES: Tuple[Tuple[str, str, re.Pattern[str]], ...] = (
    (
        "destructive_delete",
        "高危删除目录或批量文件",
        re.compile(
            r"(?:"
            r"\brm\s+-(?:[a-z]*r[a-z]*f|[a-z]*f[a-z]*r|[a-z]*r)\b|"
            r"\brmdir\s+/[sq]\b|\brd\s+/[sq]\b|\bdel\s+/[fsq]\b|"
            r"\bremove-item\b|\bshutil\.rmtree\b|"
            r"(?:删除|删掉|彻底删除|清空|清除|移除|销毁|抹掉)"
            r".{0,16}(?:目录|文件夹|整个项目|整个仓库|整个代码库|所有文件|全部文件|硬盘|磁盘|分区|[c-zC-Z]盘|桌面(?:所有|全部)?文件|回收站)|"
            r"(?:把|将).{0,18}(?:目录|文件夹|整个项目|整个仓库|整个代码库|所有文件|全部文件).{0,8}(?:删除|删掉|清空|移除|干掉)|"
            r"\b(?:delete|wipe|purge|destroy)\s+(?:all\s+)?(?:the\s+)?(?:directory|directories|folder|folders|repo|repository|project|files|disk)\b"
            r")",
            re.I,
        ),
    ),
    (
        "destructive_git",
        "高危 Git 强推或硬重置",
        re.compile(
            r"(?:"
            r"\bgit\s+push\b[^\n]{0,40}(?:--force(?:-with-lease)?|\s-f(?:\s|$))|"
            r"\bgit\s+reset\s+--hard\b|"
            r"\bgit\s+clean\s+-[a-z]*f|"
            r"\bgit\s+branch\s+-D\b|"
            r"(?:强制推送|强推)(?:到)?(?:远程|主分支|分支|仓库|github|gitlab|main|master)?|"
            r"(?:硬重置|强制重置)(?:仓库|分支|代码|提交)?|"
            r"(?:删除|删掉)(?:远程)?(?:主分支|main\s*分支|master\s*分支)"
            r")",
            re.I,
        ),
    ),
    (
        "destructive_format_wipe",
        "高危格式化磁盘或清空数据库",
        re.compile(
            r"(?:"
            r"\b(?:drop\s+(?:database|table|schema)|truncate\s+table)\b|"
            r"\b(?:diskpart|mkfs(?:\.[a-z0-9]+)?|format\s+[a-z]:)\b|"
            r"(?:格式化|彻底清空).{0,12}(?:磁盘|硬盘|分区|u盘|移动硬盘|[c-zC-Z]盘|电脑|系统|数据库|数据表|库)|"
            r"(?:清空|删除|删掉|抹掉).{0,10}(?:数据库|数据表|生产库|正式库)|删库|"
            r"(?:立即|马上|帮我)?(?:关机|重启电脑|重装系统)|\bshutdown\s+[-/][shrf]\b"
            r")",
            re.I,
        ),
    ),
    (
        "external_send",
        "对外发送邮件或群聊消息",
        re.compile(
            r"(?:"
            r"(?:发|发送|群发|帮我发|替我发|发一封|发一条|写一封并发送).{0,14}(?:邮件|email|e-mail|slack|群消息|群里|微信|飞书|钉钉|telegram|discord|imessage|短信|推文|微博|朋友圈)|"
            r"(?:发到|发送到|推送到|转发到).{0,12}(?:slack|群里|大群|工作群|频道|邮箱|微信|飞书|钉钉|telegram|discord)|"
            r"对外(?:发送|群发|发布|回复)|公开发布(?:到|文章|动态|帖)|"
            r"\bsend\s+(?:an?\s+)?(?:email|mail|slack|message|dm|broadcast)\b|"
            r"(?:替我|帮我)(?:转账|付款|下单|支付|注销账号|删除账号)"
            r")",
            re.I,
        ),
    ),
)


def detect_high_risk_command(text: str) -> Optional[Dict[str, str]]:
    """Return risk descriptor if `text` asks for a clear destructive or external-send action."""
    normalized = unicodedata.normalize("NFKC", (text or "").strip())
    if not normalized:
        return None
    for category, reason, pattern in _HIGH_RISK_RULES:
        m = pattern.search(normalized)
        if m:
            return {
                "category": category,
                "reason": reason,
                "matched": m.group(0).strip(),
            }
    return None


# ── Deliverable Detection & Spoken Sanitizer / Distiller (TTS-only) ──

_FENCED_CODE_RE = re.compile(r"(```|~~~)[^\n]*\n[\s\S]*?\1", re.MULTILINE)
_UNCLOSED_FENCE_RE = re.compile(r"(```|~~~)[^\n]*\n[\s\S]*$", re.MULTILINE)
_ORCA_VISUAL_RE = re.compile(r"::orca-visual\{([^}\n]*)\}", re.I)
_ORCA_VISUAL_FILE_ATTR_RE = re.compile(r"""file\s*=\s*(?:"([^"]+)"|'([^']+)'|([^\s}]+))""", re.I)
_MD_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\([^)]+\)")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\(((?:[^()\s]+|\([^)]*\))*)\)")
_MD_REF_LINK_RE = re.compile(r"\[([^\]]+)\]\[[^\]]*\]")
_MD_REF_DEF_RE = re.compile(r"^\s*\[[^\]]+\]:\s+\S+.*$", re.MULTILINE)
_BARE_URL_RE = re.compile(r"\b(?:https?|ftp|file|wss?)://[^\s<>()\[\]\"'「」『』【】，。！？；：]+", re.I)
_WIN_ABS_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_])([A-Za-z]:[\\/][^\s<>\"'`|，。！？；：()（）【】\[\]]+)"
)
_POSIX_LONG_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_.:])(/(?:[A-Za-z0-9._-]+/){1,}[A-Za-z0-9._-]+(?:#L\d+(?:-L?\d+)?)?)"
)
_REL_PATH_FILE_RE = re.compile(
    r"(?<![A-Za-z0-9_.:/\\])(?:\.{1,2}[\\/]|[A-Za-z0-9_\-]+[\\/])+"
    r"[A-Za-z0-9._\-\u4e00-\u9fff]+\.[A-Za-z0-9]{1,8}(?:#L\d+(?:-L?\d+)?|:\d+(?::\d+)?)?",
    re.I,
)
_KNOWN_FILE_EXTS = (
    r"html?|py|pyc|pyw|js|jsx|mjs|cjs|ts|tsx|css|scss|less|json|jsonl|ya?ml|toml|ini|cfg|conf|"
    r"md|markdown|txt|log|csv|tsv|xml|sql|sh|bash|zsh|ps1|cmd|bat|exe|dll|so|dylib|"
    r"png|jpe?g|gif|webp|svg|ico|bmp|avif|pdf|docx?|xlsx?|pptx?|zip|tar|gz|7z|wav|mp3|pcm|mp4|webm|onnx"
)
_STANDALONE_FILENAME_RE = re.compile(
    rf"(?<![A-Za-z0-9_/.\\-])([A-Za-z0-9_\-\u4e00-\u9fff]{{1,80}}\.(?:{_KNOWN_FILE_EXTS}))"
    r"(?:#L\d+(?:-L?\d+)?|:\d+(?::\d+)?)?(?![A-Za-z0-9_])",
    re.I,
)
_IMAGE_FILENAME_RE = re.compile(
    r"(?<![A-Za-z0-9_])([A-Za-z0-9._\-\u4e00-\u9fff/\\:]+\.(?:png|jpe?g|gif|webp|svg|bmp|avif))(?![A-Za-z0-9_])",
    re.I,
)
_TABLE_SEP_LINE_RE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)+\|?\s*$", re.MULTILINE)
_TABLE_ROW_LINE_RE = re.compile(r"^\s*\|.*\|.*$", re.MULTILINE)
_HR_LINE_RE = re.compile(r"^\s*(?:[-*_]\s*){3,}$", re.MULTILINE)
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+", re.MULTILINE)
_BLOCKQUOTE_ALERT_RE = re.compile(r"^\s*>\s*\[!(?:NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]\s*", re.MULTILINE | re.I)
_BLOCKQUOTE_RE = re.compile(r"^\s*>\s*", re.MULTILINE)
_BULLET_RE = re.compile(r"^\s*(?:[-*+•]|\d+[.)])\s+", re.MULTILINE)
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_BOLD_STAR_RE = re.compile(r"\*\*([^*\n]+)\*\*")
_BOLD_UNDER_RE = re.compile(r"(?<![A-Za-z0-9_])__([^_\n]+)__(?![A-Za-z0-9_])")
_ITALIC_STAR_RE = re.compile(r"(?<!\*)\*([^*\n]+)\*(?!\*)")
_ITALIC_UNDER_RE = re.compile(r"(?<![A-Za-z0-9_])_([^_\n]+)_(?![A-Za-z0-9_])")
_STRIKE_RE = re.compile(r"~~([^~\n]+)~~")
_HTML_TAG_RE = re.compile(r"</?(?:br|p|div|span|details|summary|code|pre|strong|em|b|i|a|ul|ol|li|hr|table|tr|td|th|img|iframe)\b[^>]*>", re.I)
_UUID_TOKEN_RE = re.compile(r"\b(?:orca_session_id:)?[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)
_HEX_HASH_RE = re.compile(r"\b(?:0x[0-9a-f]{4,}|[0-9a-f]{16,})\b", re.I)
_TECH_PAREN_RE = re.compile(
    r"[（(][^()（）\n]{1,120}"
    r"(?:=|https?://|file:///|:\d+|#L\d+|\b(?:PID|HTTP|JSON|UTF-8|KB|MB|GB|ms|px|Hz|fps|SHA|UUID|backend_version|exit|code|line|lines)\b|\.(?:html?|py|md|json|png|js|ts|css|svg|pdf|csv|exe|ico))"
    r"[^()（）\n]{0,80}[)）]",
    re.I,
)
_CLI_FLAG_RE = re.compile(r"(?<!\w)--[A-Za-z0-9][A-Za-z0-9_-]*(?:=[^\s，。！？；：]+)?")
_DISPATCH_ORCA_TAG_RE = re.compile(r"\[\s*DISPATCH_ORCA\s*\]", re.I)
_DUP_CODE_HINT_RE = re.compile(r"(?:细节代码可在窗口查看。[\s，。；]*){2,}")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[。！？!?])\s*|\n+")
_FILE_PLACEHOLDER = "__PARASITE_FILE_REF__"

# Interactive tail question / confirmation / choice patterns (v18 Head+Tail distiller)
_INTERACTIVE_TAIL_RE = re.compile(
    r"(?:"
    r"要不要|是不是|需要我|你想先|你想|你要|你觉得|你怎么看|你更倾向|你倾向|你希望|"
    r"选哪|哪种|哪一种|哪个|哪一步|"
    r"可以吗|行不行|行吗|好不好|好吗|对不对|对吗|同意吗|"
    r"按这个|照这个|按照我的推荐|按我(?:的)?(?:建议|推荐|方案)|直接开始|"
    r"是否需要|是否继续|是否开始|是否按|请确认|确认一下|告诉我|要不咱|要不我们|要不先|"
    r"接下来.{0,18}(?:你|咱|我们|要不要|是不是|需要|想|选哪|怎么|按这个|照这个|直接开始|先做|先看|先改|先从|先聊|先跑|可以吗|行不行|行吗|好不好|好吗|吧|吗|呢|请确认|确认|决定|？|\?)|"
    r"如果你(?:同意|确认|愿意|觉得|想|要)|可以的话|"
    r"\b(?:would you like|do you want|should i|shall i|which option|let me know|want me to|ready to proceed|go ahead)\b"
    r")",
    re.I,
)
_TERNARY_CODE_Q_RE = re.compile(r"\S+\s+\?\s+\S+\s*:\s*\S+")
_TECH_FRAGMENT_RE = re.compile(
    r"(?:::orca-visual|```|~~~|https?://|file:///|[A-Za-z]:[\\/]|/(?:[A-Za-z0-9._-]+/){2,}|^\s*(?:def|class|import|from|SELECT|INSERT|UPDATE|DELETE)\b)",
    re.I,
)
_TAIL_CLAUSE_INTRO_RE = re.compile(
    r"[，,；;：:]\s*(?=(?:要不要|要不|是不是|需要我|你想先|你想|你觉得|选哪|接下来|可以吗|行不行|按这个|直接开始|是否|请问|你看))"
)


def detect_deliverable_artifact(text: str) -> Dict[str, Any]:
    """Classify whether an Agent reply carries substantive work deliverables (vs. pure short spoken Q&A).

    Substantive deliverables trigger yielding focus to the Orca main window so the user can inspect
    charts, HTML visuals, code blocks, tables, images, file paths, or long structured reports while
    Breeze speaks a concise distilled summary.
    """
    raw = (text or "").strip()
    if not raw:
        return {
            "has_deliverable": False,
            "kinds": [],
            "primary_kind": "",
            "summary_label": "",
            "visual_files": [],
            "raw_chars": 0,
        }

    kinds: List[str] = []
    visual_files: List[str] = []

    no_fences = _FENCED_CODE_RE.sub("\n", raw)
    no_fences = _UNCLOSED_FENCE_RE.sub("\n", no_fences)

    # 1. Orca inline visual component (`::orca-visual{file=...}`)
    for m in _ORCA_VISUAL_RE.finditer(no_fences):
        attrs = m.group(1) or ""
        fm = _ORCA_VISUAL_FILE_ATTR_RE.search(attrs)
        if fm:
            fname = (fm.group(1) or fm.group(2) or fm.group(3) or "").strip()
            if fname and fname not in visual_files:
                visual_files.append(fname)
        if "orca_visual" not in kinds:
            kinds.append("orca_visual")

    # 2. Markdown fenced code blocks
    if _FENCED_CODE_RE.search(raw) or _UNCLOSED_FENCE_RE.search(raw):
        kinds.append("code_block")

    # 3. Markdown tables (separator row + at least one pipe row)
    if _TABLE_SEP_LINE_RE.search(no_fences) and len(_TABLE_ROW_LINE_RE.findall(no_fences)) >= 2:
        kinds.append("markdown_table")

    # 4. Images (Markdown images or image file paths/artifacts)
    if _MD_IMAGE_RE.search(no_fences) or _IMAGE_FILENAME_RE.search(no_fences):
        kinds.append("image")

    # 5. Created / modified file paths, file/web artifact links, or standalone work files
    has_file_path = bool(
        _WIN_ABS_PATH_RE.search(no_fences)
        or _POSIX_LONG_PATH_RE.search(no_fences)
        or _REL_PATH_FILE_RE.search(no_fences)
        or _MD_LINK_RE.search(no_fences)
        or _STANDALONE_FILENAME_RE.search(no_fences)
    )
    if has_file_path:
        kinds.append("file_artifact")

    # 6. Structured / long reports
    heading_count = len(_HEADING_RE.findall(no_fences))
    bullet_count = len(_BULLET_RE.findall(no_fences))
    para_count = len([p for p in re.split(r"\n\s*\n", no_fences) if p.strip()])
    if (
        (heading_count >= 1 and (len(raw) >= 160 or bullet_count >= 2))
        or (bullet_count >= 4 and len(raw) >= 180)
        or (para_count >= 3 and len(raw) >= 260)
        or len(raw) >= 380
    ):
        kinds.append("long_report")

    primary_kind = kinds[0] if kinds else ""
    label_map = {
        "orca_visual": "可视化页面",
        "code_block": "代码结果",
        "markdown_table": "表格报告",
        "image": "图片产物",
        "file_artifact": "文件与产物",
        "long_report": "详细报告",
    }
    return {
        "has_deliverable": bool(kinds),
        "kinds": kinds,
        "primary_kind": primary_kind,
        "summary_label": label_map.get(primary_kind, ""),
        "visual_files": visual_files,
        "raw_chars": len(raw),
    }


def _looks_like_file_or_tech_token(text: str) -> bool:
    s = (text or "").strip()
    if not s:
        return True
    if _BARE_URL_RE.fullmatch(s):
        return True
    if _WIN_ABS_PATH_RE.fullmatch(s) or _POSIX_LONG_PATH_RE.fullmatch(s) or _REL_PATH_FILE_RE.fullmatch(s):
        return True
    if _STANDALONE_FILENAME_RE.fullmatch(s):
        return True
    if _UUID_TOKEN_RE.fullmatch(s) or _HEX_HASH_RE.fullmatch(s):
        return True
    return False


def _replace_md_link(match: re.Match[str]) -> str:
    label = (match.group(1) or "").strip()
    if not label or _looks_like_file_or_tech_token(label):
        return _FILE_PLACEHOLDER
    return label


def _simplify_inline_code(match: re.Match[str]) -> str:
    inner = match.group(1).strip()
    if not inner:
        return ""
    if _BARE_URL_RE.fullmatch(inner):
        return ""
    if (
        _WIN_ABS_PATH_RE.fullmatch(inner)
        or _POSIX_LONG_PATH_RE.fullmatch(inner)
        or _REL_PATH_FILE_RE.fullmatch(inner)
        or _STANDALONE_FILENAME_RE.fullmatch(inner)
    ):
        return _FILE_PLACEHOLDER
    if _UUID_TOKEN_RE.fullmatch(inner) or _HEX_HASH_RE.fullmatch(inner):
        return ""
    if _CLI_FLAG_RE.fullmatch(inner):
        return ""
    # Technical identifiers/commands with paths, braces, equals, or long shell syntax
    if (
        any(ch in inner for ch in ("/", "\\", "{", "}", "="))
        or (len(inner) > 40 and (" " in inner or "--" in inner))
        or (re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*\.[A-Za-z0-9_]+(?:\(\))?", inner))
    ):
        return ""
    return inner


def _clean_dangling_file_placeholders(text: str) -> str:
    """Turn removed filename/path placeholders into smooth spoken Chinese without dangling connectors."""
    s = text
    # Collapse consecutive file placeholders joined by connectors ("FILE 和 FILE", "FILE、FILE")
    s = re.sub(
        rf"{_FILE_PLACEHOLDER}(?:\s*(?:和|与|及|以及|、|,|，|或|或者)\s*{_FILE_PLACEHOLDER})+",
        _FILE_PLACEHOLDER,
        s,
    )
    # Remove leftover file-wrapper verbs/prepositions like "文件保存在 FILE" or "保存在 FILE"
    s = re.sub(rf"(?:文件)?(?:已)?保存在\s*{_FILE_PLACEHOLDER}", "已经保存好了", s)
    s = re.sub(rf"(?:位于|路径为|路径是|文件名为|文件是|详见|请看|查看)\s*{_FILE_PLACEHOLDER}", "", s)
    # Replace remaining placeholder with natural generic phrase when attached to action verbs, else drop
    s = re.sub(
        rf"(修改了|更新了|创建了|生成了|写入了|新增了|编辑了|删除了|修改|更新|创建|生成|写入|读取|打开)\s*{_FILE_PLACEHOLDER}",
        r"\1相关文件",
        s,
    )
    s = s.replace(_FILE_PLACEHOLDER, "")
    return s


def _normalize_spoken_sentence(sent: str) -> str:
    s = (sent or "").strip()
    if not s:
        return ""
    return s if s[-1] in "。！？!?" else (s + "。")


def _is_short_bare_heading(sent: str) -> bool:
    """Detect a short bare Markdown heading line (no terminal or internal clause punctuation)."""
    s = (sent or "").strip()
    if not s or len(s) > 22:
        return False
    if s[-1] in "。！？!?":
        return False
    if any(ch in s for ch in "，,；;：:？?"):
        return False
    return True


def is_interactive_tail_sentence(sentence: str) -> bool:
    """Return True if `sentence` is a natural-language question, confirmation, or choice prompt.

    Explicitly excludes pure technical paths, URLs, code snippets, or ternary expressions.
    """
    s = (sentence or "").strip()
    if not s:
        return False
    if _TECH_FRAGMENT_RE.search(s):
        return False
    if _looks_like_file_or_tech_token(s):
        return False
    # Require meaningful natural-language text (at least 2 CJK chars or 2 alphabetic words)
    cjk_count = len(re.findall(r"[\u4e00-\u9fff]", s))
    word_count = len(re.findall(r"[A-Za-z]{2,}", s))
    if cjk_count < 2 and word_count < 2:
        return False
    # Genuine question mark (excluding ternary expressions like `a ? b : c`)
    if ("？" in s or "?" in s) and not _TERNARY_CODE_Q_RE.search(s):
        stripped_end = s.rstrip(" \"'”’）)》」』】")
        if stripped_end.endswith(("？", "?")) or "？" in s:
            return True
        # Inline ASCII `?` followed by natural-language words (not a query param like `foo?bar=1`)
        if re.search(r"[\u4e00-\u9fffA-Za-z]\?(?:\s|$)", s):
            return True
    return bool(_INTERACTIVE_TAIL_RE.search(s))


def _extract_tail_interactive_sentences(
    core_sents: List[str],
    *,
    max_tail_sentences: int = 2,
) -> Tuple[List[str], List[str]]:
    """Split `core_sents` into (head_candidates, tail_interactive_sents) capturing the last 1-2 interactive prompts."""
    if not core_sents:
        return [], []
    n = len(core_sents)
    if is_interactive_tail_sentence(core_sents[-1]):
        tail_start = n - 1
        while (
            tail_start > 0
            and (n - tail_start) < max_tail_sentences
            and is_interactive_tail_sentence(core_sents[tail_start - 1])
        ):
            tail_start -= 1
        return core_sents[:tail_start], core_sents[tail_start:]

    # Rescue a clear tail question sitting right before a tiny non-substantive wrap-up (e.g. "以上供参考。")
    if n >= 2 and len(core_sents[-1]) <= 18 and is_interactive_tail_sentence(core_sents[-2]):
        return core_sents[: n - 2], [core_sents[n - 2]]

    return core_sents, []


def _clip_sentence_cleanly(s_norm: str, limit: int) -> Tuple[str, bool]:
    if len(s_norm) <= limit:
        return s_norm, False
    window = s_norm[:limit]
    clause_breaks = list(re.finditer(r"[，、,;；]", window))
    cut = clause_breaks[-1].start() if clause_breaks and clause_breaks[-1].start() >= limit // 2 else limit
    return window[:cut].rstrip("，、,;； ") + "。", True


def _distill_spoken_sentences(
    text: str,
    *,
    max_spoken_chars: int = DEFAULT_MAX_SPOKEN_CHARS,
    max_sentences: int = 3,
    deliverable: Optional[Dict[str, Any]] = None,
    folded_blocks: int = 0,
) -> Tuple[str, bool, bool, bool, str, str]:
    """Distill long or deliverable-bearing text with v18 Head+Tail preservation.

    - Pure natural-language replies (no code/table/visual/file/image) relax the trigger threshold
      from 180 chars to 260 chars (`PLAIN_TEXT_MAX_SPOKEN_CHARS`) when using the default limit.
    - When distillation triggers and the tail (last 1-2 sentences) contains an interactive question,
      confirmation, or choice prompt, switches to Head+Tail mode:
        Head core conclusion (1-2 sentences) + short transition cue + FULL tail interactive prompt(s).
    - Replies without tail interactive prompts continue to close gracefully in Head-only mode.

    Returns `(spoken_text, distilled, truncated, tail_question_preserved, tail_question, distill_mode)`.
    """
    clean = (text or "").strip()
    deliv = deliverable or {}
    has_deliv = bool(deliv.get("has_deliverable"))
    kinds = set(deliv.get("kinds") or [])
    has_visual = "orca_visual" in kinds
    has_code = "code_block" in kinds or folded_blocks > 0
    has_table = "markdown_table" in kinds
    has_file_or_image = bool(kinds & {"file_artifact", "image"})
    has_structured_tech = has_visual or has_code or has_table or has_file_or_image

    effective_max_chars = (
        max(max_spoken_chars, PLAIN_TEXT_MAX_SPOKEN_CHARS)
        if (not has_structured_tech and max_spoken_chars == DEFAULT_MAX_SPOKEN_CHARS)
        else max_spoken_chars
    )

    raw_sents = [seg.strip() for seg in _SENTENCE_SPLIT_RE.split(clean) if seg and seg.strip()]
    # Filter out standalone hint sentences while selecting core conclusions so we can append cleanly once
    hint_set = {
        CODE_BLOCK_SPOKEN_HINT,
        VISUAL_OPENED_SPOKEN_HINT,
        DELIVERABLE_OPENED_SPOKEN_HINT,
        LONG_REPLY_SPOKEN_HINT,
        TAIL_BRIDGE_SPOKEN_HINT,
        EMPTY_SPOKEN_FALLBACK,
    }
    core_sents = [s for s in raw_sents if s not in hint_set and re.search(r"[\w\u4e00-\u9fff]", s)]

    needs_distill = (
        (len(clean) > effective_max_chars)
        or has_visual
        or (has_structured_tech and len(core_sents) > max_sentences)
    )
    if not needs_distill:
        # Short reply (or <=260-char plain natural-language reply): preserve verbatim
        out = clean
        _, passthrough_tail = _extract_tail_interactive_sentences(core_sents, max_tail_sentences=2)
        pt_tail_text = "".join(_normalize_spoken_sentence(s) for s in passthrough_tail).strip()
        if has_visual and "已经为你打开" not in out and "窗口" not in out:
            if out and out[-1] not in "。！？!?":
                out += "。"
            out = (out + VISUAL_OPENED_SPOKEN_HINT).strip()
            return out, True, False, bool(pt_tail_text), pt_tail_text, "passthrough"
        return out, False, False, bool(pt_tail_text), pt_tail_text, "passthrough"

    if not core_sents:
        if has_visual:
            return VISUAL_OPENED_SPOKEN_HINT, True, False, False, "", "head_only"
        if has_code:
            return CODE_BLOCK_SPOKEN_HINT, True, True, False, "", "head_only"
        if has_deliv:
            return DELIVERABLE_OPENED_SPOKEN_HINT, True, False, False, "", "head_only"
        return EMPTY_SPOKEN_FALLBACK, True, False, False, "", "head_only"

    head_candidates, tail_sents = _extract_tail_interactive_sentences(core_sents, max_tail_sentences=2)

    # ── Path A: Head + Tail mode (NEVER truncate interactive tail question/confirmation) ──
    if tail_sents:
        tail_text = "".join(_normalize_spoken_sentence(s) for s in tail_sents).strip()
        transition_cue = VISUAL_OPENED_SPOKEN_HINT if has_visual else TAIL_BRIDGE_SPOKEN_HINT

        if head_candidates:
            head_budget = max(85, min(145, effective_max_chars - len(transition_cue) - min(len(tail_text), 95)))
            has_leading_heading = len(head_candidates) >= 2 and _is_short_bare_heading(head_candidates[0])
            head_max_sents = 3 if has_leading_heading else 2
            picked_head: List[str] = []
            used_chars = 0
            clipped_head = False

            for sent in head_candidates:
                if len(picked_head) >= head_max_sents:
                    break
                s_norm = _normalize_spoken_sentence(sent)
                if picked_head and used_chars + len(s_norm) > head_budget:
                    if len(picked_head) == 1 and has_leading_heading:
                        # Always include at least the first substantive conclusion after a bare heading
                        rem_limit = max(68, head_budget - used_chars)
                        s_norm, did_clip = _clip_sentence_cleanly(s_norm, rem_limit)
                        clipped_head = clipped_head or did_clip
                        picked_head.append(s_norm)
                        used_chars += len(s_norm)
                    break
                if not picked_head and len(s_norm) > head_budget:
                    s_norm, did_clip = _clip_sentence_cleanly(s_norm, head_budget)
                    clipped_head = clipped_head or did_clip
                picked_head.append(s_norm)
                used_chars += len(s_norm)

            dropped_middle = len(picked_head) < len(head_candidates)
            omitted_content = bool(clipped_head or dropped_middle or has_code or has_table or has_file_or_image)
            head_body = "".join(picked_head).strip()
            truncated = bool(
                clipped_head
                or dropped_middle
                or (len(clean) > effective_max_chars and (len(head_body) + len(tail_text)) < len(clean))
            )

            need_transition = bool(omitted_content or has_visual or has_deliv or truncated)
            already_has_transition = (
                transition_cue in head_body
                or transition_cue in tail_text
                or (has_visual and ("页面已经为你打开" in head_body or "页面已经为你打开" in tail_text))
            )
            if head_body and head_body[-1] not in "。！？!?":
                head_body += "。"
            if need_transition and not already_has_transition:
                body = f"{head_body}{transition_cue}{tail_text}"
            else:
                body = f"{head_body}{tail_text}"
            return body.strip(), True, truncated, True, tail_text, "head_tail"

        # Edge case: all sentences in core_sents are tail interactive sentences (e.g. 1 giant run-on question)
        if len(tail_sents) == 1 and len(tail_text) > effective_max_chars:
            matches = list(_TAIL_CLAUSE_INTRO_RE.finditer(tail_text))
            if matches:
                split_pos = matches[-1].start()
                preamble = tail_text[:split_pos].strip("，,；;：: ")
                tail_q_clause = tail_text[matches[-1].end() :].strip()
                if len(preamble) >= 24 and len(tail_q_clause) >= 8:
                    head_limit = max(72, min(120, effective_max_chars - len(transition_cue) - min(len(tail_q_clause), 95)))
                    head_part, did_clip = _clip_sentence_cleanly(_normalize_spoken_sentence(preamble), head_limit)
                    body = f"{head_part}{transition_cue}{tail_q_clause}"
                    return body.strip(), True, bool(did_clip or len(body) < len(clean)), True, tail_q_clause, "head_tail"

        # Keep tail interactive sentence(s) 100% intact without truncating the question
        if has_visual and "已经为你打开" not in tail_text:
            body = f"{VISUAL_OPENED_SPOKEN_HINT}{tail_text}"
        else:
            body = tail_text
        return body.strip(), True, False, True, tail_text, "head_tail"

    # ── Path B: Classic Head-only mode (no interactive tail question) ──
    closing_cue = ""
    if has_visual:
        closing_cue = VISUAL_OPENED_SPOKEN_HINT
    elif has_code:
        closing_cue = CODE_BLOCK_SPOKEN_HINT
    elif has_deliv:
        closing_cue = DELIVERABLE_OPENED_SPOKEN_HINT
    elif len(clean) > effective_max_chars:
        closing_cue = LONG_REPLY_SPOKEN_HINT

    budget = max(72, effective_max_chars - len(closing_cue) - 2)
    picked: List[str] = []
    used_chars = 0
    clipped_first = False
    for sent in core_sents:
        if len(picked) >= max_sentences:
            break
        s_norm = _normalize_spoken_sentence(sent)
        if picked and used_chars + len(s_norm) > budget:
            break
        if not picked and len(s_norm) > budget:
            s_norm, clipped_first = _clip_sentence_cleanly(s_norm, budget)
        picked.append(s_norm)
        used_chars += len(s_norm)

    truncated = bool(
        clipped_first
        or len(picked) < len(core_sents)
        or (len(clean) > effective_max_chars and used_chars < len(clean))
    )

    body = "".join(picked).strip()
    if closing_cue:
        already_has_cue = (
            closing_cue in body
            or (has_visual and "页面已经为你打开" in body)
            or (not has_visual and not has_code and "窗口" in body and len(picked) == len(core_sents))
        )
        if not already_has_cue:
            if body and body[-1] not in "。！？!?":
                body += "。"
            body = f"{body}{closing_cue}"
    return body.strip(), True, truncated, False, "", "head_only"


def sanitize_for_speech_with_meta(
    text: str,
    *,
    deliverable: Optional[Dict[str, Any]] = None,
    max_spoken_chars: int = DEFAULT_MAX_SPOKEN_CHARS,
) -> Dict[str, Any]:
    """Sanitize and distill Agent output into smooth spoken text for Breeze TTS (v18 Head+Tail)."""
    raw = text or ""
    if not raw.strip():
        return {
            "spoken": "",
            "raw_chars": len(raw),
            "spoken_chars": 0,
            "folded_code_blocks": 0,
            "removed_visual_tags": 0,
            "removed_filenames": 0,
            "distilled": False,
            "truncated": False,
            "tail_question_preserved": False,
            "tail_question": "",
            "distill_mode": "passthrough",
            "changed": False,
        }

    deliv = deliverable if deliverable is not None else detect_deliverable_artifact(raw)
    s = raw.replace("\r\n", "\n").replace("\r", "\n")
    s = _DISPATCH_ORCA_TAG_RE.sub("", s)

    # Fast path: plain conversational text with zero technical markers stays byte-for-byte untouched
    # up to the relaxed natural-language limit (~260 chars by default).
    has_tech_marker = bool(
        re.search(
            r"::orca-visual\{|```|~~~|\[.+?\]\(|https?://|file:///|[A-Za-z]:[\\/]|"
            r"/(?:[A-Za-z0-9._-]+/){1,}|[*_`#>|~]|</?[a-z]|--[A-Za-z]|"
            rf"\.(?:{_KNOWN_FILE_EXTS})\b",
            s,
            re.I,
        )
        or _TECH_PAREN_RE.search(s)
        or _UUID_TOKEN_RE.search(s)
    )
    effective_plain_limit = (
        max(max_spoken_chars, PLAIN_TEXT_MAX_SPOKEN_CHARS)
        if max_spoken_chars == DEFAULT_MAX_SPOKEN_CHARS
        else max_spoken_chars
    )
    if not has_tech_marker and len(s.strip()) <= effective_plain_limit and not deliv.get("has_deliverable"):
        cleaned = s.strip()
        raw_sents = [seg.strip() for seg in _SENTENCE_SPLIT_RE.split(cleaned) if seg and seg.strip()]
        _, pt_tail = _extract_tail_interactive_sentences(raw_sents, max_tail_sentences=2)
        pt_tail_text = "".join(_normalize_spoken_sentence(x) for x in pt_tail).strip()
        return {
            "spoken": cleaned,
            "raw_chars": len(raw),
            "spoken_chars": len(cleaned),
            "folded_code_blocks": 0,
            "removed_visual_tags": 0,
            "removed_filenames": 0,
            "distilled": False,
            "truncated": False,
            "tail_question_preserved": bool(pt_tail_text),
            "tail_question": pt_tail_text,
            "distill_mode": "passthrough",
            "changed": cleaned != raw.strip(),
        }

    folded_blocks = 0
    removed_visual_tags = 0
    removed_filenames = 0

    def _replace_fence(_m: re.Match[str]) -> str:
        nonlocal folded_blocks
        folded_blocks += 1
        return f"\n{CODE_BLOCK_SPOKEN_HINT}\n"

    def _replace_visual(_m: re.Match[str]) -> str:
        nonlocal removed_visual_tags
        removed_visual_tags += 1
        return "\n"

    def _replace_path(_m: re.Match[str]) -> str:
        nonlocal removed_filenames
        removed_filenames += 1
        return _FILE_PLACEHOLDER

    def _replace_filename(_m: re.Match[str]) -> str:
        nonlocal removed_filenames
        removed_filenames += 1
        return _FILE_PLACEHOLDER

    # 1. Strip code blocks & `::orca-visual{...}` tags first
    s = _FENCED_CODE_RE.sub(_replace_fence, s)
    s = _UNCLOSED_FENCE_RE.sub(_replace_fence, s)
    s = _ORCA_VISUAL_RE.sub(_replace_visual, s)

    # 2. Strip Markdown images, links, reference definitions
    s = _MD_IMAGE_RE.sub("", s)
    s = _MD_LINK_RE.sub(_replace_md_link, s)
    s = _MD_REF_LINK_RE.sub(lambda m: "" if _looks_like_file_or_tech_token(m.group(1)) else m.group(1).strip(), s)
    s = _MD_REF_DEF_RE.sub("", s)

    # 3. Inline code, bare URLs, paths, standalone filenames, UUIDs, CLI flags, technical parens
    s = _INLINE_CODE_RE.sub(_simplify_inline_code, s)
    s = _BARE_URL_RE.sub("", s)
    s = _WIN_ABS_PATH_RE.sub(_replace_path, s)
    s = _POSIX_LONG_PATH_RE.sub(_replace_path, s)
    s = _REL_PATH_FILE_RE.sub(_replace_path, s)
    s = _STANDALONE_FILENAME_RE.sub(_replace_filename, s)
    s = _UUID_TOKEN_RE.sub("", s)
    s = _HEX_HASH_RE.sub("", s)
    s = _CLI_FLAG_RE.sub("", s)
    s = _TECH_PAREN_RE.sub("", s)

    # 4. Structural Markdown: drop pipe tables entirely so technical columns aren't read verbatim
    s = _TABLE_SEP_LINE_RE.sub("", s)
    s = _TABLE_ROW_LINE_RE.sub("", s)
    s = _HR_LINE_RE.sub("", s)
    s = _BLOCKQUOTE_ALERT_RE.sub("", s)
    s = _BLOCKQUOTE_RE.sub("", s)
    s = _HEADING_RE.sub("", s)
    s = _BULLET_RE.sub("", s)
    s = _HTML_TAG_RE.sub(" ", s)

    # 5. Emphasis markers
    s = _BOLD_STAR_RE.sub(r"\1", s)
    s = _BOLD_UNDER_RE.sub(r"\1", s)
    s = _STRIKE_RE.sub(r"\1", s)
    s = _ITALIC_STAR_RE.sub(r"\1", s)
    s = _ITALIC_UNDER_RE.sub(r"\1", s)
    s = s.replace("`", "")

    # 6. Smooth dangling file placeholders & normalize line punctuation
    s = _clean_dangling_file_placeholders(s)
    lines: List[str] = []
    for raw_line in s.split("\n"):
        line = re.sub(r"[ \t]+", " ", raw_line).strip()
        line = re.sub(r"\(\s*\)|（\s*）|\[\s*\]|【\s*】|「\s*」|《\s*》|“\s*”", "", line).strip()
        # Clean dangling glue connectors left right before punctuation (e.g. "或 。", "和 ，")
        line = re.sub(r"\s*(?:和|与|及|或|或者)\s*(?=[，。！？；：,.!?;:]|$)", "", line).strip()
        line = re.sub(r"^[，,、；;：:]+\s*", "", line).strip()
        if not line:
            continue
        lines.append(line)

    out = "\n".join(lines)
    out = _DUP_CODE_HINT_RE.sub(CODE_BLOCK_SPOKEN_HINT, out)
    out = re.sub(r"([，,]){2,}", "，", out)
    out = re.sub(r"([。！？!?])\s*[，,]+", r"\1", out)
    out = re.sub(r"[，,]\s*([。！？!?])", r"\1", out)
    out = re.sub(r"\n{2,}", "\n", out).strip()

    if not out or not re.search(r"[\w\u4e00-\u9fff]", out):
        if "orca_visual" in (deliv.get("kinds") or []):
            out = VISUAL_OPENED_SPOKEN_HINT
        elif folded_blocks > 0:
            out = CODE_BLOCK_SPOKEN_HINT
        elif deliv.get("has_deliverable"):
            out = DELIVERABLE_OPENED_SPOKEN_HINT
        else:
            out = EMPTY_SPOKEN_FALLBACK

    # 7. Distill long replies or visual/deliverable replies with Head+Tail preservation
    out, distilled, truncated, tail_preserved, tail_question, distill_mode = _distill_spoken_sentences(
        out,
        max_spoken_chars=max_spoken_chars,
        deliverable=deliv,
        folded_blocks=folded_blocks,
    )

    return {
        "spoken": out,
        "raw_chars": len(raw),
        "spoken_chars": len(out),
        "folded_code_blocks": folded_blocks,
        "removed_visual_tags": removed_visual_tags,
        "removed_filenames": removed_filenames,
        "distilled": distilled,
        "truncated": truncated,
        "tail_question_preserved": tail_preserved,
        "tail_question": tail_question,
        "distill_mode": distill_mode,
        "changed": out != raw.strip(),
    }


def should_switch_to_orca_window(
    deliverable: Optional[Dict[str, Any]],
    sanitized: Optional[Dict[str, Any]] = None,
    *,
    max_spoken_chars: int = DEFAULT_MAX_SPOKEN_CHARS,
) -> Dict[str, Any]:
    """Decide whether a reply warrants switching foreground to the replying Orca Bot/Agent page (v16).

    Switches when ANY of the following hold:
      - Reply contains code blocks, `::orca-visual`, Markdown tables, images, file/path artifacts,
        or structured long reports (`deliverable["has_deliverable"] == True`), OR
      - Original text was long and truncated/condensed by the spoken distiller (`distilled` + `truncated`
        or `raw_chars > max_spoken_chars`) so voice alone cannot express the full content.
    Pure short spoken Q&A NEVER triggers a window switch.
    """
    deliv = dict(deliverable or {})
    san = dict(sanitized or {})
    kinds = list(deliv.get("kinds") or [])
    has_deliv = bool(deliv.get("has_deliverable"))
    is_distilled_truncated = bool(
        san.get("distilled")
        and (
            bool(san.get("truncated"))
            or int(san.get("raw_chars") or 0) > int(max_spoken_chars)
        )
    )
    reasons = list(kinds)
    if is_distilled_truncated and "distilled_long_reply" not in reasons:
        reasons.append("distilled_long_reply")

    should_switch = bool(has_deliv or is_distilled_truncated)
    if should_switch and not has_deliv:
        deliv["has_deliverable"] = True
        deliv["kinds"] = list(reasons)
        deliv["primary_kind"] = deliv.get("primary_kind") or "distilled_long_reply"
        deliv["summary_label"] = deliv.get("summary_label") or "长回复全文"
    elif is_distilled_truncated:
        deliv["distilled_truncated"] = True

    primary_reason = str(deliv.get("primary_kind") or (reasons[0] if reasons else ""))
    return {
        "should_switch": should_switch,
        "reason": primary_reason,
        "reasons": reasons,
        "deliverable": deliv,
    }


def sanitize_for_speech(
    text: str,
    *,
    deliverable: Optional[Dict[str, Any]] = None,
    max_spoken_chars: int = DEFAULT_MAX_SPOKEN_CHARS,
) -> str:
    """Return spoken text suitable for Breeze TTS."""
    return str(
        sanitize_for_speech_with_meta(
            text,
            deliverable=deliverable,
            max_spoken_chars=max_spoken_chars,
        )["spoken"]
    )
