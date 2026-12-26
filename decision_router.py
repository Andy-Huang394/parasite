"""Independent Typed Decision Router Layer for parasite v22.

Sits in front of the Fast Brain and outputs strictly typed routing decisions:
  - `chitchat_fast`  : Casual chat, conceptual Q&A, inline translation/polishing -> Fast Brain SSE.
  - `execute_orca`   : Reminders/alarms/schedules, real-time info, computer/local ops, coding,
                       drawing/pages, research/actions -> parallel background Orca (`bot:parasite`)
                       while Fast Brain speaks only a brief non-promising ack.
  - `needs_confirm`  : Irreversible or high-risk action -> pause for explicit confirmation gate.
  - `progress_query` : Mid-task progress check -> local snapshot bypass, 0 disturbance to background.
  - `steer_modify`   : Mid-task requirement change / constraint addition -> `orca agent send --now`.
  - `cancel_task`    : Mid-task stop/cancel -> cancel background task and discard late results.

Switchable router backends:
  1. `rules`          : Default zero-dependency sub-millisecond deterministic rule classifier.
  2. `ollama_d1_omni` : Local Ollama `d1-omni:600m` (`/v1/systemone`) with mandatory
                        `options.num_gpu = 0` (pure CPU inference; never competes with Breeze TTS
                        for RTX 4060 VRAM) and 800ms timeout / missing-model auto-fallback to `rules`.
  3. `jev_compat`     : Reserved cloud typed decision endpoint (e.g. TypeSafe AI Jev / OpenRouter),
                        timeout/unconfigured auto-fallback to `rules`; never persists plaintext keys.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
import re
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Tuple
import unicodedata
from urllib.parse import urlsplit

sys.dont_write_bytecode = True

from agent_command_policy import detect_high_risk_command  # noqa: E402
from chat_backends import (  # noqa: E402
    AbortToken,
    is_loopback_host,
    open_abortable_http,
    validate_http_base_url,
)
from progress_observer import _PROGRESS_QUERY_RE  # noqa: E402

DECISION_LABELS: Tuple[str, ...] = (
    "chitchat_fast",
    "execute_orca",
    "needs_confirm",
    "progress_query",
    "steer_modify",
    "cancel_task",
)

SUPPORTED_ROUTER_BACKENDS: Tuple[str, ...] = ("rules", "ollama_d1_omni", "jev_compat")
DEFAULT_ROUTER_BACKEND = "rules"
DEFAULT_OLLAMA_ROUTER_URL = "http://127.0.0.1:11434"
DEFAULT_OLLAMA_ROUTER_MODEL = "d1-omni:600m"
DEFAULT_ROUTER_TIMEOUT_MS = 800
DEFAULT_JEV_API_KEY_ENV = "JEV_API_KEY"
DEFAULT_JEV_MODEL = "jev-mini"

_ENV_VAR_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_PUNCT_STRIP_RE = re.compile(r"[\s,，。.!！?？、~～…·“”\"'（）()【】\[\]]+")

EXECUTION_ACK_TEMPLATES: Dict[str, str] = {
    "reminder_schedule": "好的，我让后台帮你把提醒日程设上，弄好了告诉你。",
    "realtime_info": "好的，我这就去查一下，有结果告诉你。",
    "local_ops_code": "收到，我先在后台帮你处理，好了叫你。",
    "visual_page": "没问题，我这就开始做，做好了告诉你。",
    "research_action": "好的，我先去帮你调研整理，稍后同步你。",
    "execute": "好的，我先在后台帮你跑着，好了告诉你。",
}


def validate_router_env_var_name(name: str) -> str:
    clean = (name or "").strip()
    if not clean:
        return ""
    if not _ENV_VAR_NAME_RE.fullmatch(clean):
        raise ValueError(
            "决策层密钥环境变量名仅支持字母、数字与下划线（如 JEV_API_KEY）；严禁粘贴明文密钥。"
        )
    return clean


# ── Deterministic Rule Classifier Patterns ──

_PURE_TEXT_TRANSFORM_LEAD_RE = re.compile(
    r"^\s*(?:请|麻烦|帮我|帮忙|能不能|可以)?\s*"
    r"(?:把|将)?[^。\n]{0,60}?"
    r"(?:翻译成|翻译一下|翻译为|润色一下|润色成|改写成|改得更|缩写一下|扩写一下|用英语怎么说|用英文怎么说|用日语怎么说|怎么翻译|translate\b)",
    re.I,
)

# Explicit reminder / alarm / calendar schedule interceptor (prevents fast-brain empty promises!)
_REMINDER_SCHEDULE_RE = re.compile(
    r"(?:"
    r"设提醒|设个提醒|设置提醒|建提醒|建个提醒|加提醒|加个提醒|定时提醒|提醒事项|待办提醒|备忘录提醒|"
    r"提醒我|别忘了提醒|记得提醒|到点提醒|准点提醒|按时提醒|"
    r"定闹钟|定个闹钟|设闹钟|设个闹钟|设置闹钟|加闹钟|开闹钟|建闹钟|闹钟|"
    r"叫我起床|叫醒我|准点叫我|(?:半小时|一小时|两小时|[一二两三四五六七八九十\d]+(?:分钟|小时|刻钟))后(?:叫我|提醒|喊我)|"
    r"(?:明早|明天|后天|大后天|今晚|今天下午|今天晚上|下周[一二三四五六七日天]?|每天|每周|每月|周[一二三四五六日天]|星期[一二三四五六日天])"
    r".{0,14}(?:提醒|闹钟|日程|日历|叫我|开会|打卡|吃药|预约|排期)|"
    r"(?:加到|加入|写进|创建|新建|安排|排一个|排个|约一个|约个|记一个|记个|查一下|看看).{0,8}(?:日程|日历|提醒|闹钟|待办|会议|行程)|"
    r"(?:帮我|给我|请).{0,6}(?:定一个|定个|设一个|设个|建一个|建个).{0,8}(?:提醒|闹钟|日程|定时|倒计时)|"
    r"倒计时[一二两三四五六七八九十\d]+|定时任务|cron|"
    r"\b(?:set\s+(?:an?\s+)?(?:alarm|reminder|timer)|remind\s+me|schedule\s+a\s+meeting|add\s+to\s+calendar)\b"
    r")",
    re.I,
)

_VISUAL_PAGE_RE = re.compile(
    r"(?:"
    r"画图|画一个|画个|画一张|画幅|绘制|生图|生成图片|配图|插画|海报|图标|"
    r"流程图|架构图|思维导图|柱状图|折线图|饼图|可视化|图表|mermaid|svg|canvas|webgl|three\.js|"
    r"做页面|做个页面|做网页|做个网页|写网页|写个网页|生成页面|生成网页|做一个.{0,12}(?:页面|网页|界面|仪表盘|看板|原型|小游戏|游戏|动画|视频|卡片|图表)|"
    r"做个.{0,12}(?:页面|网页|界面|仪表盘|看板|原型|小游戏|游戏|动画|视频|卡片|图表|demo)|"
    r"前端页面|仪表盘|dashboard|界面原型|做视频|用代码做视频"
    r")",
    re.I,
)

# Creation / development / execution verb-object combinations (v25 safeguard #1: prevents empty promises)
_CREATION_DEV_VISUAL_RE = re.compile(
    r"(?:"
    r"(?:写|做|画|建|新建|创建|生成|开发|实现|制作|搭建|编写|打造|设计|搞|弄|整|来|搓)"
    r"[^。！？!?\n]{0,16}"
    r"(?:游戏|小游戏|贪吃蛇|俄罗斯方块|五子棋|扫雷|打砖块|推箱子|网页|页面|网站|站点|html|视频|动画|ppt|幻灯片|演示文稿|"
    r"图表|图片|流程图|架构图|思维导图|海报|插画|配图|看板|仪表盘|原型|demo|"
    r"(?:一张|一幅|个|张|幅)图(?![灵谋书示片表]))|"
    r"\b(?:write|build|create|make|generate|develop|implement|code|draw|design)\s+"
    r"(?:(?:me\s+)?(?:a|an|the)\s+)?(?:[\w-]+\s+){0,4}"
    r"(?:game|snake|webpage|web\s*page|website|html|chart|diagram|video|ppt|slides|dashboard)\b"
    r")",
    re.I,
)

_CREATION_DEV_CODE_RE = re.compile(
    r"(?:"
    r"(?:写|做|建|新建|创建|生成|开发|实现|制作|搭建|编写|打造|设计|搞|弄|整|来|搓)"
    r"[^。！？!?\n]{0,16}"
    r"(?:工具|小工具|脚本|程序|代码|文档|报告|表格|报表|数据表|对比表|统计表|计划表|日程表|时间表|排班表|清单表|"
    r"excel|csv|应用|小程序|插件|扩展|计算器|番茄钟|计时器|\bapp\b|"
    r"(?:一个|个|张|份)表(?![达现示面演扬情态率]))|"
    r"\b(?:write|build|create|make|generate|develop|implement|code)\s+"
    r"(?:(?:me\s+)?(?:a|an|the)\s+)?(?:[\w-]+\s+){0,4}"
    r"(?:tool|script|program|code|doc|document|table|app|application|plugin)\b"
    r")",
    re.I,
)

_REALTIME_INFO_RE = re.compile(
    r"(?:"
    r"天气|气温|下雨|下雪|台风|空气质量|pm2\.5|天气预报|"
    r"新闻|热点|热搜|头条|最新消息|快讯|时事|大新闻|"
    r"股价|股票|行情|汇率|大盘|涨跌|市值|基金净值|金价|油价|比特币|以太坊|\b(?:btc|eth|nvda|aapl|tsla|msft)\b|"
    r"(?:今天|今日|现在|本周|最近|刚刚|最新)(?:的)?(?:天气|新闻|股价|行情|价格|版本|发布|进展|动态|日期|星期几|几号|几点|发生了什么|有什么)|"
    r"几点了|几月几号|星期几|礼拜几|"
    r"联网查|上网查|搜一下|搜索一下|查一下.{0,14}(?:最新|价格|天气|新闻|股价|版本|资料|数据|车票|高铁|机票|航班|比分)|"
    r"\b(?:weather|stock price|latest news|breaking news|exchange rate)\b"
    r")",
    re.I,
)

_LOCAL_OPS_CODE_RE = re.compile(
    r"(?:"
    r"本地文件|文件夹|目录|磁盘|硬盘|桌面|剪贴板|截屏|截图|进程|端口|环境变量|注册表|系统设置|操作电脑|控制电脑|"
    r"(?:调大|调小|静音|调高|调低|设置).{0,6}(?:音量|亮度)|"
    r"(?:暂停|继续|恢复|切到|切换).{0,6}(?:播放|音乐|下一首|上一首)|"
    r"(?:读|看|查|改|写|修|删|建|新建|创建|重命名|移动|复制|打开|关闭|启动|重启|运行|执行|跑|编译|构建|打包|部署|测试|调试|重构|修复|检查|排查|提交|推送|拉取|合并|安装|卸载)"
    r".{0,14}(?:文件|代码|源码|脚本|项目|仓库|工程|程序|应用|软件|浏览器|服务|进程|端口|测试|单测|回归|日志|配置|数据库|终端|命令|页面|接口|bug|报错|异常|分支|依赖|包|obsidian|vault|笔记|收藏夹|待办)|"
    r"(?:帮我|给我|去|顺便)(?:改|写|修|删|跑|运行|执行|测试|调试|重构|部署|拉取|提交|启动|打开|关闭|查一下|看看|整理)"
    r".{0,16}(?:代码|文件|项目|仓库|脚本|服务|测试|日志|笔记|待办|电脑|本机|系统|orca|parasite|breeze)|"
    r"\b(?:git\s+\w+|pytest|npm\s+\w+|pip\s+\w+|python\s+|powershell|bash|cmd|rm\s+-|grep|rg\b|curl\b|orca\s+)\b|"
    r"[A-Za-z]:[\\/][^\s]+|"
    r"[A-Za-z0-9_\-]+\.(?:py|js|ts|tsx|jsx|html|css|json|md|yml|yaml|toml|sh|ps1|sql|log|csv|png|svg)\b"
    r")",
    re.I,
)

_RESEARCH_ACTION_RE = re.compile(
    r"(?:"
    r"深度调研|调研一下|做个调研|帮我调研|调研|竞品分析|写一份报告|写个报告|生成报告|对比调研|"
    r"发邮件|发消息|发微信|发飞书|发slack|创建任务|派子|子agent|同步.{0,8}(?:收藏|笔记|待办)|"
    r"查一下.{0,16}(?:文档|官网|仓库|github|arxiv|论文|评测|benchmark|报价|方案)|"
    r"帮我(?:查|搜|找|统计|分析一下这个|看看这个|梳理一下|汇总一下|整理一下.{0,10}(?:文件|资料|笔记|项目|仓库|数据))"
    r")",
    re.I,
)

_PURE_CONCEPT_OR_CHAT_RE = re.compile(
    r"(?:"
    r"什么是|什么叫|是什么|怎么理解|原理是什么|有什么区别|区别是什么|为什么会|为什么|介绍一下|解释一下|举例说明|"
    r"翻译|润色|改写|缩句|扩写|起个名字|取个名字|写一段.{0,8}(?:文案|祝福|诗|话|开场白|标题)|"
    r"你好|您好|早上好|晚上好|下午好|在吗|谢谢|多谢|辛苦了|哈哈|呵呵|讲个笑话|陪我聊|聊聊天|聊聊|再见|拜拜|晚安|"
    r"你觉得呢|怎么看|不错|挺好|可以啊|厉害|赞|加油|有点累|好困|开心"
    r")",
    re.I,
)

_BG_CANCEL_RE = re.compile(
    r"(?:"
    r"别做了|不要做了|别弄了|别画了|别写了|别跑了|别查了|别搞了|别执行了|"
    r"停一下|先停一下|停了吧|停掉|停下来|停止任务|停止后台|停止执行|"
    r"取消任务|取消后台|取消吧|取消掉|算了别|算了不用|不用做了|不用查了|不用画了|不用写了|"
    r"先别做了|先别弄了|终止任务|中止任务|暂停任务|撤回任务|"
    r"\b(?:cancel|abort|stop)\s+(?:the\s+)?(?:task|job|background|it)\b"
    r")",
    re.I,
)

_BG_STEER_MODIFY_RE = re.compile(
    r"(?:"
    r"改成|换成|改为|改一下|改一改|修改一下|调整一下|换个|换一种|换掉|"
    r"加上|添加|补上|补充|再加|增加|多加|少放|去掉|删掉|移除|不要用|别用|跳过|重写|重新|"
    r"记住要|记得把|注意要|要求改成|条件改成|需求改成|需求改一下|补个条件|加个条件|加个要求|"
    r"别忘了|顺便把|顺便帮我改|顺便加上|另外再加|另外把|再帮我加|再帮我改|"
    r"换成深色|换成浅色|深色主题|浅色主题|配色改|风格改|格式改|用英文写|用中文写|加上图表|输出成|"
    r"(?:刚才|刚刚|正在做|后台)(?:那个|这个|的).{0,10}(?:改|换|加|补|删|去|调整|用)"
    r")",
    re.I,
)


def classify_rules_decision(
    text: str,
    *,
    has_active_bg_task: bool = False,
) -> Dict[str, Any]:
    """Sub-millisecond deterministic typed decision classifier.

    Returns dict with keys:
      label, sub_intent, route_class, reason, ack_template, risk,
      disturb_background, should_steer_now, should_cancel_bg, confidence.
    """
    normalized = unicodedata.normalize("NFKC", (text or "").strip())
    core = _PUNCT_STRIP_RE.sub("", normalized)
    if not core:
        return {
            "label": "chitchat_fast",
            "sub_intent": "empty",
            "route_class": "text_only",
            "reason": "empty_text",
            "ack_template": "",
            "risk": None,
            "disturb_background": False,
            "should_steer_now": False,
            "should_cancel_bg": False,
            "confidence": 1.0,
        }

    # Check high-risk / irreversible commands first (except explicit cancel while running)
    risk_info = detect_high_risk_command(normalized)

    if has_active_bg_task:
        # 1. Explicit cancel directive
        if _BG_CANCEL_RE.search(normalized):
            return {
                "label": "cancel_task",
                "sub_intent": "cancel_task",
                "route_class": "cancel_task",
                "reason": "explicit_cancel_directive",
                "ack_template": "",
                "risk": None,
                "disturb_background": False,
                "should_steer_now": False,
                "should_cancel_bg": True,
                "confidence": 0.99,
            }
        # 2. High-risk mid-task command -> needs_confirm
        if risk_info is not None:
            return {
                "label": "needs_confirm",
                "sub_intent": "high_risk_steer",
                "route_class": "needs_confirm",
                "reason": f"high_risk_{risk_info.get('category', 'action')}",
                "ack_template": "",
                "risk": risk_info,
                "disturb_background": True,
                "should_steer_now": True,
                "should_cancel_bg": False,
                "confidence": 0.99,
            }
        # 3. Requirement change / condition addition -> steer_modify
        if _BG_STEER_MODIFY_RE.search(normalized):
            return {
                "label": "steer_modify",
                "sub_intent": "steer_modify",
                "route_class": "steer_modify",
                "reason": "requirement_change_or_condition",
                "ack_template": "",
                "risk": None,
                "disturb_background": True,
                "should_steer_now": True,
                "should_cancel_bg": False,
                "confidence": 0.95,
            }
        # 4. Pure progress query -> progress_query (0 disturbance to background)
        if len(core) <= 30 and _PROGRESS_QUERY_RE.search(normalized):
            return {
                "label": "progress_query",
                "sub_intent": "progress_query",
                "route_class": "progress_query",
                "reason": "pure_progress_query",
                "ack_template": "",
                "risk": None,
                "disturb_background": False,
                "should_steer_now": False,
                "should_cancel_bg": False,
                "confidence": 0.97,
            }

    # Inline pure text transformation (translation / polishing) without local ops or reminder
    if (
        _PURE_TEXT_TRANSFORM_LEAD_RE.search(normalized)
        and not _LOCAL_OPS_CODE_RE.search(normalized)
        and not _REMINDER_SCHEDULE_RE.search(normalized)
    ):
        return {
            "label": "chitchat_fast",
            "sub_intent": "translate_or_polish",
            "route_class": "text_only",
            "reason": "pure_text_transform",
            "ack_template": "",
            "risk": None,
            "disturb_background": False,
            "should_steer_now": False,
            "should_cancel_bg": False,
            "confidence": 0.96,
        }

    # High-risk irreversible action -> needs_confirm
    if risk_info is not None:
        return {
            "label": "needs_confirm",
            "sub_intent": "high_risk_action",
            "route_class": "needs_confirm",
            "reason": f"high_risk_{risk_info.get('category', 'action')}",
            "ack_template": "",
            "risk": risk_info,
            "disturb_background": has_active_bg_task,
            "should_steer_now": has_active_bg_task,
            "should_cancel_bg": False,
            "confidence": 0.99,
        }

    # Explicit execution categories (strictly intercepted before fast brain)
    exec_match: Optional[Tuple[str, str]] = None
    if _REMINDER_SCHEDULE_RE.search(normalized):
        exec_match = ("reminder_schedule", "reminder_alarm_or_schedule")
    elif _VISUAL_PAGE_RE.search(normalized):
        exec_match = ("visual_page", "visual_or_page_generation")
    elif _CREATION_DEV_VISUAL_RE.search(normalized):
        exec_match = ("visual_page", "creation_dev_visual_execution")
    elif _LOCAL_OPS_CODE_RE.search(normalized):
        exec_match = ("local_ops_code", "local_file_code_or_computer_ops")
    elif _CREATION_DEV_CODE_RE.search(normalized):
        exec_match = ("local_ops_code", "creation_dev_code_execution")
    elif _REALTIME_INFO_RE.search(normalized):
        exec_match = ("realtime_info", "realtime_external_info")
    elif _RESEARCH_ACTION_RE.search(normalized):
        exec_match = ("research_action", "research_or_action_directive")

    if exec_match is not None:
        sub_intent, reason = exec_match
        if has_active_bg_task:
            return {
                "label": "steer_modify",
                "sub_intent": sub_intent,
                "route_class": "steer_modify",
                "reason": f"execution_directive_during_bg_{sub_intent}",
                "ack_template": EXECUTION_ACK_TEMPLATES.get(sub_intent, EXECUTION_ACK_TEMPLATES["execute"]),
                "risk": None,
                "disturb_background": True,
                "should_steer_now": True,
                "should_cancel_bg": False,
                "confidence": 0.93,
            }
        return {
            "label": "execute_orca",
            "sub_intent": sub_intent,
            "route_class": "execute",
            "reason": reason,
            "ack_template": EXECUTION_ACK_TEMPLATES.get(sub_intent, EXECUTION_ACK_TEMPLATES["execute"]),
            "risk": None,
            "disturb_background": False,
            "should_steer_now": False,
            "should_cancel_bg": False,
            "confidence": 0.96,
        }

    if _PURE_CONCEPT_OR_CHAT_RE.search(normalized):
        return {
            "label": "chitchat_fast",
            "sub_intent": "concept_or_chitchat",
            "route_class": "text_only",
            "reason": "pure_text_qa_or_chitchat",
            "ack_template": "",
            "risk": None,
            "disturb_background": False,
            "should_steer_now": False,
            "should_cancel_bg": False,
            "confidence": 0.94,
        }

    return {
        "label": "chitchat_fast",
        "sub_intent": "general_text",
        "route_class": "text_only",
        "reason": "default_pure_text",
        "ack_template": "",
        "risk": None,
        "disturb_background": False,
        "should_steer_now": False,
        "should_cancel_bg": False,
        "confidence": 0.85,
    }


def _map_external_choice_to_label(raw_choice: str, *, has_active_bg_task: bool) -> Optional[str]:
    c = (raw_choice or "").strip().lower()
    mapping = {
        "chitchat_fast": "chitchat_fast",
        "chat_only": "chitchat_fast",
        "chitchat_or_qa": "chitchat_fast",
        "fast_chat": "chitchat_fast",
        "execute_orca": "execute_orca",
        "dispatch_slow": "execute_orca",
        "device_control": "execute_orca",
        "execute": "execute_orca",
        "needs_confirm": "needs_confirm",
        "confirm": "needs_confirm",
        "progress_query": "progress_query",
        "steer_modify": "steer_modify",
        "cancel_task": "cancel_task",
        "interrupt": "cancel_task",
    }
    label = mapping.get(c)
    if label is None:
        return None
    if not has_active_bg_task and label in ("progress_query", "steer_modify", "cancel_task"):
        return None
    if has_active_bg_task and label == "execute_orca":
        return "steer_modify"
    return label


@dataclass
class DecisionRouterConfig:
    backend: str = DEFAULT_ROUTER_BACKEND
    ollama_base_url: str = DEFAULT_OLLAMA_ROUTER_URL
    ollama_model: str = DEFAULT_OLLAMA_ROUTER_MODEL
    # Forced pure CPU inference for d1-omni:600m so it NEVER steals 4060 VRAM from Breeze TTS.
    ollama_num_gpu: int = 0
    timeout_ms: int = DEFAULT_ROUTER_TIMEOUT_MS
    jev_base_url: str = ""
    jev_model: str = DEFAULT_JEV_MODEL
    jev_api_key_env: str = DEFAULT_JEV_API_KEY_ENV
    # Volatile in-memory key only; NEVER serialized to disk or exposed in snapshots.
    runtime_jev_api_key: str = field(default="", repr=False)

    @classmethod
    def from_env(cls) -> "DecisionRouterConfig":
        backend = os.environ.get("PARASITE_DECISION_ROUTER_BACKEND", DEFAULT_ROUTER_BACKEND).strip().lower()
        if backend not in SUPPORTED_ROUTER_BACKENDS:
            backend = DEFAULT_ROUTER_BACKEND
        ollama_url = (
            os.environ.get("PARASITE_DECISION_OLLAMA_URL")
            or os.environ.get("PARASITE_OLLAMA_BASE_URL")
            or DEFAULT_OLLAMA_ROUTER_URL
        ).strip().rstrip("/")
        if ollama_url and not ollama_url.startswith(("http://", "https://")):
            ollama_url = "http://" + ollama_url
        ollama_model = (
            os.environ.get("PARASITE_DECISION_OLLAMA_MODEL")
            or DEFAULT_OLLAMA_ROUTER_MODEL
        ).strip()[:120]
        try:
            timeout_ms = int(os.environ.get("PARASITE_DECISION_TIMEOUT_MS", str(DEFAULT_ROUTER_TIMEOUT_MS)))
            timeout_ms = max(100, min(3000, timeout_ms))
        except ValueError:
            timeout_ms = DEFAULT_ROUTER_TIMEOUT_MS
        jev_url = os.environ.get("PARASITE_JEV_BASE_URL", "").strip().rstrip("/")
        if jev_url:
            try:
                jev_url = validate_http_base_url(jev_url, field_name="decision_router.jev_base_url")
            except ValueError:
                jev_url = ""
        jev_model = os.environ.get("PARASITE_JEV_MODEL", DEFAULT_JEV_MODEL).strip()[:120] or DEFAULT_JEV_MODEL
        raw_env = os.environ.get("PARASITE_JEV_API_KEY_ENV", DEFAULT_JEV_API_KEY_ENV).strip()
        try:
            jev_env = validate_router_env_var_name(raw_env) or DEFAULT_JEV_API_KEY_ENV
        except ValueError:
            jev_env = DEFAULT_JEV_API_KEY_ENV
        return cls(
            backend=backend,
            ollama_base_url=ollama_url or DEFAULT_OLLAMA_ROUTER_URL,
            ollama_model=ollama_model or DEFAULT_OLLAMA_ROUTER_MODEL,
            ollama_num_gpu=0,
            timeout_ms=timeout_ms,
            jev_base_url=jev_url,
            jev_model=jev_model,
            jev_api_key_env=jev_env,
        )

    def resolve_jev_api_key(self) -> Tuple[str, str]:
        if self.runtime_jev_api_key:
            return self.runtime_jev_api_key, "runtime"
        if self.jev_api_key_env:
            val = os.environ.get(self.jev_api_key_env, "").strip()
            if val:
                return val, f"env:{self.jev_api_key_env}"
        for fb in ("PARASITE_JEV_API_KEY", "JEV_API_KEY"):
            val = os.environ.get(fb, "").strip()
            if val:
                return val, f"env:{fb}"
        return "", "none"

    def to_persisted_dict(self) -> Dict[str, Any]:
        """Non-secret persisted fields only (NEVER writes plaintext keys)."""
        return {
            "backend": self.backend,
            "ollama_base_url": self.ollama_base_url,
            "ollama_model": self.ollama_model,
            "ollama_num_gpu": 0,
            "timeout_ms": self.timeout_ms,
            "jev_base_url": self.jev_base_url,
            "jev_model": self.jev_model,
            "jev_api_key_env": self.jev_api_key_env,
        }

    def public_dict(self) -> Dict[str, Any]:
        key, source = self.resolve_jev_api_key()
        return {
            "backend": self.backend,
            "backends_supported": list(SUPPORTED_ROUTER_BACKENDS),
            "labels": list(DECISION_LABELS),
            "ollama_base_url": self.ollama_base_url,
            "ollama_model": self.ollama_model,
            "ollama_num_gpu": 0,
            "timeout_ms": self.timeout_ms,
            "jev_base_url": self.jev_base_url,
            "jev_model": self.jev_model,
            "jev_api_key_env": self.jev_api_key_env,
            "jev_configured": bool(self.jev_base_url),
            "jev_has_api_key": bool(key),
            "jev_api_key_source": source,
            "plaintext_secret_persisted": False,
        }


class DecisionRouter:
    """Thread-safe independent typed decision router with automatic rules fallback."""

    def __init__(self, config: Optional[DecisionRouterConfig] = None):
        self._lock = threading.RLock()
        self.config = config if config is not None else DecisionRouterConfig.from_env()
        self._last_decision: Optional[Dict[str, Any]] = None
        self._stats: Dict[str, Any] = {
            "total_decisions": 0,
            "rules_hits": 0,
            "ollama_hits": 0,
            "jev_hits": 0,
            "fallback_to_rules_count": 0,
            "by_label": {lbl: 0 for lbl in DECISION_LABELS},
        }

    def load_dict(self, data: Any) -> None:
        if not isinstance(data, dict):
            return
        with self._lock:
            backend = str(data.get("backend") or "").strip().lower()
            if backend in SUPPORTED_ROUTER_BACKENDS:
                self.config.backend = backend
            if isinstance(data.get("ollama_base_url"), str) and data["ollama_base_url"].strip():
                try:
                    self.config.ollama_base_url = validate_http_base_url(data["ollama_base_url"])
                except ValueError:
                    pass
            if isinstance(data.get("ollama_model"), str) and data["ollama_model"].strip():
                self.config.ollama_model = data["ollama_model"].strip()[:120]
            # Always force pure CPU (num_gpu=0) regardless of external config
            self.config.ollama_num_gpu = 0
            if isinstance(data.get("timeout_ms"), (int, float)):
                self.config.timeout_ms = max(100, min(3000, int(data["timeout_ms"])))
            if isinstance(data.get("jev_base_url"), str):
                raw_jev = data["jev_base_url"].strip().rstrip("/")
                if not raw_jev:
                    self.config.jev_base_url = ""
                else:
                    try:
                        self.config.jev_base_url = validate_http_base_url(raw_jev)
                    except ValueError:
                        pass
            if isinstance(data.get("jev_model"), str) and data["jev_model"].strip():
                self.config.jev_model = data["jev_model"].strip()[:120]
            if isinstance(data.get("jev_api_key_env"), str):
                try:
                    self.config.jev_api_key_env = (
                        validate_router_env_var_name(data["jev_api_key_env"]) or DEFAULT_JEV_API_KEY_ENV
                    )
                except ValueError:
                    pass

    def configure(
        self,
        *,
        backend: Optional[str] = None,
        ollama_base_url: Optional[str] = None,
        ollama_model: Optional[str] = None,
        timeout_ms: Optional[int] = None,
        jev_base_url: Optional[str] = None,
        jev_model: Optional[str] = None,
        jev_api_key_env: Optional[str] = None,
        jev_api_key: Optional[str] = None,
        clear_jev_api_key: bool = False,
    ) -> Dict[str, Any]:
        with self._lock:
            if backend is not None:
                b = str(backend).strip().lower()
                if b not in SUPPORTED_ROUTER_BACKENDS:
                    raise ValueError(
                        f"不支持的决策分流后端「{b}」，仅支持：{', '.join(SUPPORTED_ROUTER_BACKENDS)}"
                    )
                self.config.backend = b
            if ollama_base_url is not None:
                raw_o = str(ollama_base_url).strip().rstrip("/")
                if raw_o:
                    self.config.ollama_base_url = validate_http_base_url(
                        raw_o, field_name="decision_router.ollama_base_url"
                    )
            if ollama_model is not None and str(ollama_model).strip():
                self.config.ollama_model = str(ollama_model).strip()[:120]
            self.config.ollama_num_gpu = 0
            if timeout_ms is not None:
                val = int(timeout_ms)
                if not (100 <= val <= 3000):
                    raise ValueError("决策层超时需在 100 至 3000 毫秒之间")
                self.config.timeout_ms = val
            if jev_base_url is not None:
                raw_j = str(jev_base_url).strip().rstrip("/")
                if not raw_j:
                    self.config.jev_base_url = ""
                else:
                    self.config.jev_base_url = validate_http_base_url(
                        raw_j, field_name="decision_router.jev_base_url"
                    )
            if jev_model is not None and str(jev_model).strip():
                self.config.jev_model = str(jev_model).strip()[:120]
            if jev_api_key_env is not None:
                self.config.jev_api_key_env = (
                    validate_router_env_var_name(str(jev_api_key_env)) or DEFAULT_JEV_API_KEY_ENV
                )
            if clear_jev_api_key:
                self.config.runtime_jev_api_key = ""
            elif jev_api_key is not None and str(jev_api_key).strip():
                self.config.runtime_jev_api_key = str(jev_api_key).strip()
            return self.snapshot()

    @staticmethod
    def _build_systemone_payload(
        *,
        model: str,
        utterance: str,
        has_active_bg_task: bool,
        include_ollama_cpu_options: bool,
    ) -> Dict[str, Any]:
        if has_active_bg_task:
            criteria = {
                "chitchat_fast": "Casual chat, short Q&A, or translation unrelated to the running background task; answer immediately without disturbing background work.",
                "progress_query": "Asking about progress, status, or ETA of the running background task.",
                "steer_modify": "Changing requirements, adding constraints, or issuing a new execution task to steer the running background task.",
                "cancel_task": "Stopping, aborting, or cancelling the running background task.",
            }
        else:
            criteria = {
                "chitchat_fast": "Casual chat, conceptual question, or inline text translation/polishing answerable immediately by speaking without tools or background work.",
                "execute_orca": "Needs background work or tools: setting reminders/alarms/schedules, real-time info (weather/news/stocks), computer/OS control, coding/files, drawing/webpages, or research/sending messages.",
            }

        body: Dict[str, Any] = {
            "model": model,
            "state": {
                "user_utterance": utterance,
                "has_active_bg_task": bool(has_active_bg_task),
            },
            "questions": {
                "route": {
                    "type": "choice",
                    "instructions": (
                        "The user is speaking to a real-time Chinese voice assistant. "
                        "Classify this utterance strictly into the matching route choice."
                    ),
                    "criteria": criteria,
                },
                "needs_confirmation": {
                    "type": "noul",
                    "instructions": (
                        "Should the assistant ask for explicit confirmation first because the action "
                        "is irreversible, destructive, or affects other people?"
                    ),
                    "criteria": {
                        "true": "Yes, require explicit user confirmation first",
                        "false": "No confirmation needed",
                    },
                },
            },
        }
        if include_ollama_cpu_options:
            body["keep_alive"] = "30m"
            # CRITICAL: Pure CPU inference so d1-omni:600m NEVER steals RTX 4060 VRAM from Breeze TTS!
            body["options"] = {"num_gpu": 0}
        return body

    def _call_systemone_endpoint(
        self,
        *,
        endpoint: str,
        body: Dict[str, Any],
        timeout_s: float,
        headers: Optional[Dict[str, str]] = None,
        has_active_bg_task: bool,
    ) -> Tuple[str, float, bool]:
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req_headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if headers:
            req_headers.update(headers)
        tok = AbortToken(generation=0)
        conn, resp, closer = open_abortable_http(
            endpoint,
            method="POST",
            body=payload,
            headers=req_headers,
            timeout=timeout_s,
            abort_token=tok,
        )
        try:
            raw = resp.read(256 * 1024).decode("utf-8", "replace")
            if resp.status != 200:
                raise RuntimeError(f"HTTP {resp.status}: {raw[:200]}")
            obj = json.loads(raw)
        finally:
            tok.unregister(closer)
            closer()

        if not isinstance(obj, dict):
            raise RuntimeError("decision_response_not_object")
        answers = obj.get("answers") if isinstance(obj.get("answers"), dict) else obj
        route_ans = answers.get("route") if isinstance(answers.get("route"), dict) else {}
        raw_choice = str(route_ans.get("choice") or obj.get("label") or obj.get("decision") or "").strip()
        label = _map_external_choice_to_label(raw_choice, has_active_bg_task=has_active_bg_task)
        if not label:
            raise RuntimeError(f"invalid_decision_choice:{raw_choice!r}")

        probs = route_ans.get("probabilities") if isinstance(route_ans.get("probabilities"), dict) else {}
        confidence = float(probs.get(raw_choice, 0.9) or 0.9)

        confirm_ans = answers.get("needs_confirmation")
        needs_confirm = False
        if isinstance(confirm_ans, dict):
            if str(confirm_ans.get("choice", "")).strip().lower() == "true":
                needs_confirm = True
            elif isinstance(confirm_ans.get("noul"), (int, float)) and float(confirm_ans["noul"]) >= 0.7:
                needs_confirm = True
        elif isinstance(confirm_ans, bool):
            needs_confirm = confirm_ans

        return label, confidence, needs_confirm

    def _route_via_ollama_d1_omni(
        self,
        utterance: str,
        *,
        has_active_bg_task: bool,
        fake_mic: bool,
    ) -> Tuple[str, float, bool]:
        with self._lock:
            base = self.config.ollama_base_url.rstrip("/")
            model = self.config.ollama_model
            timeout_s = max(0.1, min(3.0, self.config.timeout_ms / 1000.0))
        if not base:
            raise RuntimeError("ollama_base_url_empty")
        if fake_mic and not is_loopback_host(urlsplit(base).hostname):
            raise RuntimeError("fake_mic_blocks_non_loopback_ollama")
        endpoint = base if base.endswith("/v1/systemone") else f"{base}/v1/systemone"
        body = self._build_systemone_payload(
            model=model,
            utterance=utterance,
            has_active_bg_task=has_active_bg_task,
            include_ollama_cpu_options=True,
        )
        return self._call_systemone_endpoint(
            endpoint=endpoint,
            body=body,
            timeout_s=timeout_s,
            has_active_bg_task=has_active_bg_task,
        )

    def _route_via_jev_compat(
        self,
        utterance: str,
        *,
        has_active_bg_task: bool,
        fake_mic: bool,
    ) -> Tuple[str, float, bool]:
        with self._lock:
            base = self.config.jev_base_url.rstrip("/")
            model = self.config.jev_model
            timeout_s = max(0.1, min(3.0, self.config.timeout_ms / 1000.0))
            api_key, _ = self.config.resolve_jev_api_key()
        if not base:
            raise RuntimeError("jev_base_url_unconfigured")
        if fake_mic and not is_loopback_host(urlsplit(base).hostname):
            raise RuntimeError("fake_mic_blocks_non_loopback_jev")
        endpoint = base if ("/systemone" in base or "/decide" in base) else f"{base}/v1/systemone"
        headers: Dict[str, str] = {}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        body = self._build_systemone_payload(
            model=model,
            utterance=utterance,
            has_active_bg_task=has_active_bg_task,
            include_ollama_cpu_options=False,
        )
        return self._call_systemone_endpoint(
            endpoint=endpoint,
            body=body,
            timeout_s=timeout_s,
            headers=headers,
            has_active_bg_task=has_active_bg_task,
        )

    def route(
        self,
        text: str,
        *,
        has_active_bg_task: bool = False,
        fake_mic: bool = False,
    ) -> Dict[str, Any]:
        """Classify utterance through the configured decision backend with automatic rules fallback."""
        t0 = time.perf_counter()
        rules_dec = classify_rules_decision(text, has_active_bg_task=has_active_bg_task)
        with self._lock:
            selected_backend = self.config.backend

        backend_used = "rules"
        fallback_used = False
        fallback_reason = ""
        final_dec = dict(rules_dec)

        if selected_backend in ("ollama_d1_omni", "jev_compat") and (text or "").strip():
            try:
                if selected_backend == "ollama_d1_omni":
                    ext_label, ext_conf, ext_confirm = self._route_via_ollama_d1_omni(
                        text,
                        has_active_bg_task=has_active_bg_task,
                        fake_mic=fake_mic,
                    )
                else:
                    ext_label, ext_conf, ext_confirm = self._route_via_jev_compat(
                        text,
                        has_active_bg_task=has_active_bg_task,
                        fake_mic=fake_mic,
                    )

                # Safety rails:
                # 1. High-risk rule ALWAYS enforces `needs_confirm` unless explicitly cancelling.
                # 2. Explicit reminder/alarm/schedule or creation/dev directives NEVER slip into `chitchat_fast` (no empty promises).
                # 3. Model's `needs_confirmation=true` upgrades execution to `needs_confirm`.
                if rules_dec["label"] == "needs_confirm":
                    eff_label = "needs_confirm"
                    eff_reason = rules_dec["reason"]
                elif rules_dec["sub_intent"] == "reminder_schedule" and ext_label == "chitchat_fast":
                    eff_label = "steer_modify" if has_active_bg_task else "execute_orca"
                    eff_reason = "reminder_safety_guard"
                elif (
                    rules_dec["reason"] in (
                        "creation_dev_visual_execution",
                        "creation_dev_code_execution",
                        "visual_or_page_generation",
                    )
                    and ext_label == "chitchat_fast"
                ):
                    eff_label = "steer_modify" if has_active_bg_task else "execute_orca"
                    eff_reason = "creation_dev_safety_guard"
                elif ext_confirm and ext_label in ("execute_orca", "steer_modify"):
                    eff_label = "needs_confirm"
                    eff_reason = f"{selected_backend}_needs_confirmation"
                else:
                    eff_label = ext_label
                    eff_reason = f"{selected_backend}_classified"

                sub_intent = rules_dec["sub_intent"]
                if eff_label == "execute_orca" and rules_dec["route_class"] != "execute":
                    sub_intent = "execute"

                final_dec = {
                    "label": eff_label,
                    "sub_intent": sub_intent,
                    "route_class": (
                        "text_only"
                        if eff_label == "chitchat_fast"
                        else ("execute" if eff_label == "execute_orca" else eff_label)
                    ),
                    "reason": eff_reason,
                    "ack_template": (
                        EXECUTION_ACK_TEMPLATES.get(sub_intent, EXECUTION_ACK_TEMPLATES["execute"])
                        if eff_label == "execute_orca"
                        else ""
                    ),
                    "risk": rules_dec["risk"]
                    or (
                        {
                            "category": "decision_router_confirm",
                            "reason": "决策层判定涉及不可逆或外部影响操作",
                        }
                        if eff_label == "needs_confirm"
                        else None
                    ),
                    "disturb_background": eff_label in ("steer_modify", "needs_confirm") and has_active_bg_task,
                    "should_steer_now": eff_label == "steer_modify" and has_active_bg_task,
                    "should_cancel_bg": eff_label == "cancel_task" and has_active_bg_task,
                    "confidence": round(ext_conf, 3),
                }
                backend_used = selected_backend
            except Exception as exc:
                fallback_used = True
                fallback_reason = str(exc)[:180]
                backend_used = "rules"

        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        final_dec["backend_configured"] = selected_backend
        final_dec["backend_used"] = backend_used
        final_dec["fallback_used"] = fallback_used
        final_dec["fallback_reason"] = fallback_reason
        final_dec["latency_ms"] = latency_ms
        final_dec["has_active_bg_task"] = bool(has_active_bg_task)

        with self._lock:
            self._stats["total_decisions"] += 1
            if backend_used == "rules":
                self._stats["rules_hits"] += 1
            elif backend_used == "ollama_d1_omni":
                self._stats["ollama_hits"] += 1
            elif backend_used == "jev_compat":
                self._stats["jev_hits"] += 1
            if fallback_used:
                self._stats["fallback_to_rules_count"] += 1
            lbl = final_dec["label"]
            self._stats["by_label"][lbl] = self._stats["by_label"].get(lbl, 0) + 1
            self._last_decision = {
                "label": lbl,
                "sub_intent": final_dec["sub_intent"],
                "backend_configured": selected_backend,
                "backend_used": backend_used,
                "fallback_used": fallback_used,
                "fallback_reason": fallback_reason,
                "latency_ms": latency_ms,
                "reason": final_dec["reason"],
                "confidence": final_dec.get("confidence", 1.0),
                "has_active_bg_task": bool(has_active_bg_task),
                "at_ms": int(time.time() * 1000),
            }
        return final_dec

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return {
                **self.config.public_dict(),
                "last_decision": dict(self._last_decision) if self._last_decision else None,
                "stats": {
                    **{k: v for k, v in self._stats.items() if k != "by_label"},
                    "by_label": dict(self._stats["by_label"]),
                },
            }
