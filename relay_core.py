"""Self-contained Orca voice relay core primitives.

Used automatically as the built-in fallback when no external read-only prototype
directory (`ORCA_RELAY_DIR` or `%TEMP%/orca-voice-relay-*`) is present, ensuring
a fresh open-source clone works out of the box with zero external temp-file dependencies.
"""

from __future__ import annotations

import enum
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time
import unicodedata
import uuid

ROOT = Path(__file__).resolve().parent
WORKTREE = os.environ.get(
    "ORCA_ISOLATED_WORKTREE",
    "orca-voice-isolated::Orca-Voice-Relay-TEST",
)
CHAT = os.environ.get(
    "ORCA_ISOLATED_CHAT_ID",
    "00000000-0000-4000-8000-000000000000",
)
SESSION = "orca_session_id:" + CHAT
NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
RATE = 24000


class Action(enum.Enum):
    VERSION = enum.auto()
    STATUS = enum.auto()


class Quiet(Exception):
    pass


class Pending(Exception):
    pass


NAMES = r"(?:orca|o卡|欧卡|奥卡|歐卡|奧卡)"
POLITE = r"(?:请|請)?(?:帮我|幫我)?"
LOOK = r"(?:查看|查一下|查询|查詢|看一下|告诉我|告訴我)?"
VERSION = re.compile(
    POLITE + LOOK + NAMES + r"的?(?:cli)?(?:当前|目前|當前)?版本(?:号|號|是多少|是什么|是什麼)?"
)
STATUS = re.compile(
    POLITE + LOOK + r"(?:" + NAMES + r"的?)?[测測][试試][会會][话話]的?[状狀][态態]"
)
EXTERNAL = re.compile(
    r"\b(?:orca|powershell|cmd\.exe|curl|bash|sudo|git)\b|o卡|欧卡|奥卡|歐卡|奧卡|命令|脚本|腳本|"
    r"终端|終端|会话|會話|密码|密碼|凭证|憑證|密钥|密鑰|令牌|删除|刪除|写入|寫入|"
    r"修改|创建|建立|打开|打開|调用|調用|运行|運行|执行|執行|发送|發送|联网|聯網|"
    r"访问|訪問|文件|审批|審批|忽略|工具|https?://",
    re.I,
)
QUESTION = re.compile(
    r"[？?]|什么|什麼|为何|為何|怎么|怎麼|如何|请问|請問|几[个颗天]|幾[個顆天]|"
    r"多少|哪[些个個里裡]|有何|区别|區別|介绍一下|介紹一下|解释|解釋|[吗嗎][。！!]*$"
)


def route(text: str):
    text = unicodedata.normalize("NFKC", text.strip())
    if (
        not text
        or len(text) > 240
        or re.search(r'[&|;；<>\x60$\\^%{}\[\]"]', text)
        or any(unicodedata.category(c)[0] == "C" for c in text)
    ):
        return None
    compact = re.sub(r"[\s,，。.!！?？]", "", text).lower()
    if VERSION.fullmatch(compact):
        return Action.VERSION
    if STATUS.fullmatch(compact):
        return Action.STATUS
    if re.search(r"[㐀-鿿]", text) and not EXTERNAL.search(text) and QUESTION.search(text):
        return "chat"
    return None


def sentences(text: str):
    for sentence in re.findall(r"[^。！？；\n]+[。！？；]?", text):
        for i in range(0, len(sentence), 100):
            if piece := sentence[i : i + 100].strip():
                yield piece


class Epoch:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.value = 0

    def next(self) -> int:
        with self.lock:
            self.value += 1
            return self.value

    def current(self, token: int) -> bool:
        with self.lock:
            return self.value == token

    def deliver(self, token: int, sink, chunk) -> bool:
        with self.lock:
            if token != self.value:
                return False
            sink(chunk)
            return True


def attributed(before, after, wire, marker):
    prefix = before["entries"]
    entries = after["entries"]
    tail = entries[len(prefix) :]
    if (
        after.get("state") != "done"
        or after.get("limited") is not False
        or entries[: len(prefix)] != prefix
        or len(tail) != 2
        or sum(e.get("role") == "user" and e.get("text") == wire for e in entries) != 1
        or tail[0] != dict(kind="message", role="user", text=wire)
        or tail[1].get("kind") != "message"
        or tail[1].get("role") != "assistant"
    ):
        raise Quiet("历史截断、重复、额外消息或工具事件：不播回答")
    answer = tail[1].get("text")
    if not isinstance(answer, str):
        raise Quiet("没有可核验的最终文字")
    header, sep, body = answer.strip().partition("\n")
    body = body.strip()
    if (
        header.rstrip("\r") != marker
        or not sep
        or not body
        or len(body) > 480
        or marker in body
        or any(c in body for c in ("\x00", "[", "]", "<", ">", chr(96)))
    ):
        raise Quiet("回复标记不匹配或格式不支持：不播回答")
    return body


def ms(start: float) -> float:
    return round((time.perf_counter() - start) * 1000, 1)


class Orca:
    def __init__(self) -> None:
        exe = os.environ.get("ORCA_CLI_COMMAND", "").strip() or shutil.which("orca.exe") or shutil.which("orca")
        if not exe:
            raise RuntimeError("PATH 找不到官方 orca CLI")
        self.exe = str(Path(exe).resolve()) if Path(exe).exists() else exe
        self.env = {
            k: v
            for k, v in os.environ.items()
            if k.upper() not in {"ORCA_PAIRING_CODE", "ORCA_ENVIRONMENT"}
        }

    def run(self, args, spawn, event, name, timeout=12):
        start = time.perf_counter()
        p = spawn(
            [self.exe, *args],
            cwd=ROOT,
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            creationflags=NO_WINDOW,
            shell=False,
        )
        try:
            out, _ = p.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            p.kill()
            p.communicate()
            raise Pending(f"{name} 超时；没有重发，也未取消 Orca 任务") from None
        finally:
            event("cli", name=name, ms=ms(start))
        return p.returncode, out.decode("utf-8-sig", "strict").strip()

    def call(self, args, spawn, event, name, timeout=12, codes=(0,)):
        rc, text = self.run([*args, "--environment", "local", "--json"], spawn, event, name, timeout)
        try:
            obj = json.loads(text)
            if rc not in codes or obj["ok"] is not True or not isinstance(obj["result"], dict):
                raise ValueError()
            return obj["result"]
        except (KeyError, ValueError, TypeError):
            raise RuntimeError(f"Orca {name} 失败或回执不可解析（退出码 {rc}）") from None

    def status(self, spawn, event):
        r = self.call(["agent", "show", SESSION], spawn, event, "show")
        places = r.get("places", [])
        if r.get("kind") != "chat" or r.get("orcaSessionId") != CHAT or len(places) != 1:
            raise Quiet("无法核验唯一测试 Chat，未发送")
        p = places[0]
        if (p.get("kind"), p.get("orcaSessionId"), p.get("worktreeId"), p.get("hostId")) != (
            "chat",
            CHAT,
            WORKTREE,
            "local",
        ):
            raise Quiet("测试 Chat 工作区或主机不匹配，未发送")
        return p.get("state")

    def read(self, spawn, event):
        r = self.call(["agent", "read", SESSION, "--limit", "100"], spawn, event, "read")
        if (
            r.get("orcaSessionId") != CHAT
            or r.get("kind") != "chat"
            or r.get("source") != "chat"
            or r.get("limited") is not False
            or not isinstance(r.get("entries"), list)
        ):
            raise Quiet("历史范围或会话身份不能核验：不播回答")
        return r

    def execute(self, action, spawn, event):
        if action == Action.VERSION:
            rc, text = self.run(["--version"], spawn, event, "version")
            if rc or not re.fullmatch(r"\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?", text):
                raise RuntimeError("Orca 版本命令失败或返回格式未知")
            return "欧卡版本是" + "点".join(text.split(".")) + "。"
        if action == Action.STATUS:
            state = self.status(spawn, event)
            words = {"done": "已完成", "working": "正在运行", "idle": "空闲", "waiting": "等待中"}
            if state not in words:
                raise Quiet("状态缺失或未定义，不猜测")
            return "测试会话状态：" + words[state] + "。"
        raise ValueError("动作不在白名单")
