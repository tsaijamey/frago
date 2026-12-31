"""Claude Code 原始记录 → 统一记录（spec 20260729-session-workbench-webui Phase 1）。

一行 JSONL 进来，零条到多条 :class:`UnifiedRecord` 出去。判据表照调研
``research-claude-session-format.md`` 第 4.4 节的 23 条**按序命中**，顺序即语义：
先命中先归类，换序会改变归类结果。序 22b 是后补的一条，见下面第 2 点。四处硬纪律
写在这里，别在别处再判一遍：

1. **顺序取物理行序** — 本机 1212 个会话文件里 850 个（70.1%）时间戳倒挂，共 3973 处，
   根因是并行工具调用落盘时调用与结果交错。``seq`` 是输出序号，随入参的物理顺序单调
   递增，NEVER 按 ``ts`` 排。
2. **``type=="user"`` 里 86% 不是人说的话** — 59173 条里 51002 条是工具结果、2012 条是
   引擎注入的伪消息，真正人手打的只有 4360 条。归 ``user.say`` 是判据表的最后一条兜底，
   前面几条判据先把工具结果、打断、伪消息摘干净。**摘不干净的那 2138 条由序 22b 收尾**：
   斜杠命令落盘时被拆成三段标签，命令的回显、叹号直跑的 shell 与它的输出各自单独成条，
   后台任务跑完还会塞一条结构化通知。它们从前全归了 ``user.say``，界面于是把「你说」
   盖在了引擎的记事上——那段免责声明正文明写着「这不是用户说的话」，却顶着「你说」出现。
3. **无法归类的记录归 ``context.inject`` 并标记未识别** — NEVER 静默丢弃。丢掉的记录在
   界面上会凭空消失，人会以为那件事没发生过。判据表里写明"丢弃"的那几类是显式判据，
   不是兜底，落在 :class:`TranslationStats` 里逐类计数，差额随时可解释。

时间：``ts`` 是毫秒整数。原始记录的时间戳是带 ``Z`` 的 ISO 串（252516 条实测 100% 一
致），这里只做"字符串 → 毫秒"的换算，不取当前时间、不格式化、不落 ``datetime``，因此
不触碰项目的 naive local time 约定。

分层：核心数据层，NEVER import ``server/`` 或 ``cli/``。
"""

from __future__ import annotations

import contextlib
import json
import re
import shutil
from collections import OrderedDict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from threading import Lock
from typing import Any

from frago.session.adapters.record_cache import RecordListCache
from frago.session.unified_record import RecordKind, ToolFamily, UnifiedRecord
from frago.session.usage_tick import breakdown_from_claude_usage, build_tick

__all__ = [
    "ClaudeCodeRecordAdapter",
    "DeletedSessionFiles",
    "TranslationStats",
    "clear_cache",
    "delete_session_files",
    "find_session_file",
    "to_unified",
    "translate_records",
    "translate_with_stats",
]


# ── 判据表序 1 用到的十二种旁挂状态 ──────────────────────────────────
# 这十二类没有 uuid、不参与父子链，同一个键被反复覆写（``ai-title`` 出现 13282 次，
# 实际只对应 1120 个会话的标题演化）。
_STANDING_TITLE_TYPES = ("ai-title", "custom-title", "agent-name")
_STANDING_MODE_TYPES = ("mode", "permission-mode")
# 这几类是引擎给自己留的坐标与账目：续接从哪接、插话队列怎么动、哪些文件被备份过、
# 桥接会话是哪个。它们从前整条不出卡——理由是"一个字的人类内容都没有"。那个理由站不住：
# 界面上看不见，等于它们没发生过，而人无从知道自己看到的是全部还是被筛过的一部分。
# 现在一条不落全部出卡，摆法上降到最轻的一档，靠疏密而不是靠隐藏来控制注意力。
_STANDING_POINTER_TYPES = (
    "last-prompt",
    "queue-operation",
    "file-history-snapshot",
    "file-history-delta",
    "bridge-session",
    "pr-link",
    "frame-link",
    "atis-latch",
    "artifact-comment-monitor",
    "artifact-autoreact-ledger",
)
# 花费账本每轮重写一次。从前只留最后一条，现在每一次重写都出卡。
_STANDING_LAST_ONLY_TYPES = ("cost-state",)
_STANDING_TYPES = frozenset(
    _STANDING_TITLE_TYPES
    + _STANDING_MODE_TYPES
    + _STANDING_POINTER_TYPES
    + _STANDING_LAST_ONLY_TYPES
)

def _stop_hook_infos(value: Any) -> list[dict[str, Any]]:
    """收尾时叫起的那几个 hook：各是哪个命令、跑了多久。

    命令是一条绝对路径，摆全等于让人横着读一行路径。只留末段的文件名——认出是哪个 hook
    靠的就是那个名字，路径其余部分在回查原文时仍在。
    """
    out: list[dict[str, Any]] = []
    if not isinstance(value, list):
        return out
    for item in value:
        if not isinstance(item, dict):
            continue
        command = str(item.get("command") or "")
        out.append(
            {
                "name": command.rsplit("/", 1)[-1] or command,
                "command": command,
                "duration_ms": item.get("durationMs"),
            }
        )
    return out


def _pointer_summary(rtype: str, row: dict[str, Any]) -> str:
    """这一行坐标里，值得摆在卡上的那一个事实。

    取的是这类记录自己那个主键：续接位置取它指向的那条记录，插话队列取动作与那句话，
    文件改动取路径。形状拿不准的那几类（``atis-latch``、画布那两类）不编名字也不挑字段，
    整行压成一句摆上去——编一个名字比不解释更糟，人无从核对。
    """
    if rtype == "last-prompt":
        return str(row.get("leafUuid") or "")
    if rtype == "queue-operation":
        op = str(row.get("operation") or "")
        content = str(row.get("content") or "").strip()
        return f"{op} {content}".strip()
    if rtype == "file-history-delta":
        return str(row.get("trackingPath") or "")
    if rtype == "file-history-snapshot":
        return str(row.get("messageId") or "")
    if rtype == "bridge-session":
        return str(row.get("bridgeSessionId") or "")
    if rtype == "pr-link":
        return str(row.get("prUrl") or row.get("prNumber") or "")
    if rtype == "frame-link":
        return str(row.get("title") or row.get("frameUrl") or "")
    rest = {
        k: v for k, v in row.items() if k not in ("type", "sessionId", "uuid", "timestamp")
    }
    return json.dumps(rest, ensure_ascii=False)[:200] if rest else ""


# 旁挂状态各自把值存在哪个键上。
_STANDING_VALUE_KEY = {
    "ai-title": "aiTitle",
    "custom-title": "customTitle",
    "agent-name": "agentName",
    "mode": "mode",
    "permission-mode": "permissionMode",
}

# ── 引擎自己写的那几种旁白 ──────────────────────────────────────────
# 机器标记名直接摆给人看等于没说。这几种在本机数据里真出现过，各给一句人话。
_SYSTEM_SUBTYPE_LABEL = {
    "away_summary": "你不在时的小结",
    "local_command": "本地命令",
    "informational": "引擎提示",
}

# ── 判据表序 4：引擎侧报错的 subtype ──────────────────────────────────
_ENGINE_ERROR_SUBTYPES = frozenset(
    {
        "model_refusal_fallback",
        "model_consent_fallback",
        "empty_answer",
        "api_error",
        "error",
    }
)

# ── 判据表序 8：并入附件卡的四种 attachment ─────────────────────────
_MEDIA_ATTACHMENT_TYPES = frozenset(
    {"file", "already_read_file", "nested_memory", "compact_file_reference"}
)

# ── 判据表序 10：其余附件各自叫什么、正文在哪个键上 ──────────────────
# 机器名直接摆给人看等于没说。``total_tokens_reminder`` 抽样 120 场里 3250 条，是这一档
# 里最响的一个，从前它在界面上叫「total_tokens_reminder」。
#
# 正文的键**随类型而变**，取错的下场是卡片正文全空，看起来像"这次注入什么都没说"。
# 插话的三种下场各自怎么说。**标签直接写结果，不写过程**——"排队的输入"只交代了它
# 进过队列，而人要知道的是它到底送没送到。
_QUEUE_STATE_LABEL = {
    "absorbed": "插话 · 已并入当时那一轮",
    "submitted": "插话 · 已作为独立一轮发出",
    "pending": "插话 · 还在队列里",
}

_ATTACHMENT_LABEL = {
    "goal_status": "迭代目标",
    "queued_command": "插话",
    "total_tokens_reminder": "上下文余量",
    "skill_listing": "可用技能",
    "deferred_tools_delta": "工具清单变化",
    "agent_listing_delta": "可用 agent 变化",
    "edited_text_file": "文件被外部改过",
    "auto_mode": "自动模式",
    "plan_mode": "计划模式",
    "plan_mode_exit": "退出计划模式",
    "date_change": "日期换了",
    "command_permissions": "命令授权",
    "hook_cancelled": "旁路注入被取消",
    "task_reminder": "待办清单",
    "read_truncation_notice": "读取被截断",
}

# 正文取哪个键。列在这里的一律优先于默认的 ``content``。
_ATTACHMENT_BODY_KEY = {
    "goal_status": "condition",
    "queued_command": "prompt",
    "total_tokens_reminder": "text",
    "skill_listing": "content",
    "edited_text_file": "snippet",
    "date_change": "newDate",
    "plan_mode_exit": "planFilePath",
    "plan_mode": "planFilePath",
}

# 正文本身是个字符串数组的那几种：拼起来才是人话。
_ATTACHMENT_BODY_LIST_KEY = {
    "deferred_tools_delta": "addedNames",
    "agent_listing_delta": "addedLines",
    "command_permissions": "allowedTools",
}

# ── hook 注入 ───────────────────────────────────────────────────────
# 旁路的 LightAgent 把话塞进上下文，落盘时分两条走：hook 进程自己的执行记录
# （``hook_success``，正文是那一坨原始标准输出），以及引擎最终真的注进上下文的那份
# （``hook_additional_context``，正文已经解析成一段段人话）。同一句话记两遍，谁都不
# 标记谁，中栏于是把同一次注入摆两张卡，其中一张还是 JSON。
#
# 两条的对应关系由 ``toolUseID`` 给出（同一次 PreToolUse 的两条编号一模一样），
# SessionStart 那种多个 hook 合并成一条的情况则靠正文原样相等兜住。
_HOOK_CONTEXT_TYPE = "hook_additional_context"
_HOOK_RESULT_TYPE = "hook_success"

# ── 判据表序 15：派发子 agent 的两个工具名 ──────────────────────────
# 本机全部走 ``Agent``，``Task`` 一次都没出现，但两个名字都认——工具名不是封闭集合。
_SUBAGENT_TOOL_NAMES = frozenset({"agent", "task"})

# ── 工具大类 ────────────────────────────────────────────────────────
# 按大类分支，不按工具名穷举：MCP 工具名随用户配置变化，还出现过 ``bash`` / ``Bash``
# 的大小写变体，所以键一律小写后再查。
_TOOL_FAMILY_BY_NAME: dict[str, ToolFamily] = {
    "bash": "shell",
    "read": "file-read",
    "edit": "file-write",
    "write": "file-write",
    "notebookedit": "file-write",
    "grep": "search",
    "glob": "search",
    "toolsearch": "search",
    "webfetch": "web",
    "websearch": "web",
    "agent": "agent",
    "task": "agent",
    "taskcreate": "todo",
    "taskupdate": "todo",
    "tasklist": "todo",
    "taskget": "todo",
    "taskoutput": "todo",
    "taskstop": "todo",
    "todowrite": "todo",
    "askuserquestion": "ask",
    "schedulewakeup": "schedule",
    "croncreate": "schedule",
    "crondelete": "schedule",
    "cronlist": "schedule",
}

# 溢出转存的正文开头。转存时正文里没有任何"截断"字样，只有这一句加落盘路径。
_OFFLOAD_PREFIX = "Output too large ("

# 中段截断的标记形如 ``... [19339 characters truncated] ...``，保留头尾、中间挖空，
# 被挖掉的内容永久丢失。
_CLIPPED_HEAD = "characters truncated] ..."

# 内嵌图片的 base64 动辄二三十万字符，正文里不放，只留形状，原文按需取。
_IMAGE_PLACEHOLDER = "<image>"


# ── 判据表序 22b：顶着「用户消息」标记、其实是引擎写给模型看的那几种 ──
# 走到判据表最后一条兜底的记录里，有 2138 条不是人打的字。它们全归了 ``user.say``，
# 于是界面把「你说」这个标签盖在了引擎的记事上——最刺眼的是那段免责声明，正文明写着
# 「这不是用户说的话」，却顶着「你说」出现。
#
# 判据分两路，**先字段后正文**：
#
# - 后台任务通知在原始记录上有 ``origin.kind``（1275 条全带），判在字段上。
# - 其余四种没有任何可分的字段——``userType``、``entrypoint`` 与真人原话一模一样，
#   只能认正文开头那层包装。包装是引擎自己写死的固定标签，不是自然语言。
#
# **NEVER 改用 ``promptSource`` 当判据。** 它看着更干净（真人原话全是 ``typed``），
# 但斜杠命令与命令回显那 863 条上它压根不存在，而另有 260 条真人原话同样不存在——
# 老版本的引擎不写这个字段，缺失既不能证明是机器写的，也不能证明是人写的。
_LOCAL_OUTPUT_PREFIXES = ("<local-command-stdout>", "<local-command-stderr>")
_BASH_INPUT_PREFIX = "<bash-input>"
_BASH_OUTPUT_PREFIX = "<bash-stdout>"

#: 斜杠命令那层包装：命令名、命令说明、参数三段，整条正文就是它们拼起来的。
_COMMAND_ENVELOPE_RE = re.compile(
    r"^(?:\s*<(command-name|command-message|command-args)>[\s\S]*?</\1>)+\s*$"
)

# 后台任务跑完那一刻，四种下场。机器名直接摆给人看等于没说。
_TASK_STATUS_LABEL = {
    "completed": "后台任务完成",
    "failed": "后台任务失败",
    "killed": "后台任务被系统终止",
    "stopped": "后台任务被叫停",
}

# 正文尾部挂着的提醒块。人打的那句话在前面，引擎追加的提醒在后面，两段没有任何分隔，
# 摆在一起读起来像是人自己说的。剥出来单独放，正文只留人真正写下的那部分。
_TRAILING_REMINDER = re.compile(r"\s*<system-reminder>([\s\S]*?)</system-reminder>\s*$")


def _tagged(text: str, tag: str) -> str:
    """取 ``<tag>…</tag>`` 里那一段。没有这个标签返回空串，NEVER 抛。"""
    match = re.search(rf"<{tag}>([\s\S]*?)</{tag}>", text)
    return match.group(1).strip() if match else ""


def _task_notification_payload(text: str) -> dict[str, Any]:
    """后台任务通知那张卡的内容。两条来路（独立一条用户消息、agent 忙时走插话队列）共用。"""
    text = text.strip()
    status = _tagged(text, "status")
    return {
        "channel": "task-notification",
        "source": "task-notification",
        "label": _TASK_STATUS_LABEL.get(status, "后台任务有动静"),
        # 摘要是唯一一个每条都有的字段（1277 条全覆盖），正文取它。
        "body": _tagged(text, "summary") or text,
        "task_status": status,
        "task_id": _tagged(text, "task-id"),
        "output_file": _tagged(text, "output-file"),
    }


def _is_command_envelope(text: str) -> bool:
    """这条正文是不是整条都由斜杠命令那层包装构成。

    **判「整条正文就是这几段标签」，不判「以哪一段开头」。** 三段的先后顺序由引擎自己
    决定，同一个版本里两种都写得出来：内置命令是命令名排在最前面，技能类命令是命令说明
    排在最前面。按开头判，技能类那一批（本机 84 条，``/git-push``、``/pypi-publish``
    这些）永远认不出，那几段标签就原样摆到了「你说」卡片上——人看见自己「说」了一段
    尖括号。

    **也不判「正文里出现过这个标签」。** 一句自然语言里提到 ``<command-name>``（讨论
    这套包装本身的时候就会）是另一回事，整条正文从头到尾都是标签才是包装。
    """
    return "<command-name>" in text and bool(_COMMAND_ENVELOPE_RE.match(text))


def _split_trailing_reminders(text: str) -> tuple[str, list[str]]:
    """把正文尾部的提醒块剥下来。返回（人写的那部分，剥下来的几段）。

    只剥**结尾处**的完整块，且剥完必须还剩内容：正文整条就是一个提醒块时（那是引擎
    注入，判据表前面已经摘走）不该走到这里，真走到了也不能把正文剥空——剥空之后卡片
    上什么都不剩，看起来像这个人发了一条空消息。
    """
    body = text
    found: list[str] = []
    while True:
        match = _TRAILING_REMINDER.search(body)
        if match is None:
            break
        remainder = body[: match.start()].strip()
        if not remainder:
            break
        found.append(match.group(1).strip())
        body = remainder
    found.reverse()
    return body, found


@dataclass
class TranslationStats:
    """一次翻译的进出账。差额要能逐条解释，不能只报一个总数。

    ``lines_in`` 减去各类 ``merged_*``，再展开成块、加上 ``emitted_usage_ticks``，等于
    ``records_out``。**没有 ``dropped_*`` 这一项了**：除了并进别的卡的那三类，档案里的每
    一行都出卡。

    下面这五个计数器不参与配平，它们报的是"出了卡，但属于哪一类不起眼的东西"——用来回答
    "这一屏为什么这么长"，而不是用来解释差额。
    """

    lines_in: int = 0
    """喂进来多少行（含解析失败的）。"""

    records_out: int = 0
    """吐出多少条统一记录。"""

    pointer_states: int = 0
    """序 1：``last-prompt`` / ``queue-operation`` / ``file-history-*`` 等坐标行。"""

    standing_repeats: int = 0
    """序 1：值没变、引擎照旧重写了一遍的那些（标题、模式、花费账本）。"""

    hook_silent: int = 0
    """序 9：hook 跑过、退出码 0、一个字没说的那些。跑过本身是结果，照常出卡。"""

    hook_echo: int = 0
    """序 9：说的话已经由 ``hook_additional_context`` 记过一遍，这是同一句话的原始形态。"""

    stop_hook_quiet: int = 0
    """序 5：收尾 hook 既没追加上下文也没拦截的那些。卡上仍写着叫起了谁、各跑了多久。"""

    merged_truncation_notice: int = 0
    """序 7：并进对应工具结果的分页截断通知。"""

    merged_compact_summary: int = 0
    """序 17：并进压缩边界的摘要正文。"""

    merged_subagent_result: int = 0
    """序 19：并进子 agent 派发卡的返回。"""

    unparsable_lines: int = 0
    """JSON 解不开的行。仍会出一条标记未识别的记录，不静默吞。"""

    unrecognized: int = 0
    """判据表全落空、走兜底归 ``context.inject`` 的记录数。"""

    emitted_usage_ticks: int = 0
    """凭空多出来的那几条：一次调用返回后的用量刻度。

    这是账上**唯一一项加法**。它不对应档案里的某一行——用量在档案里是跟着内容块重复
    记的，一次调用记三四遍，刻度只留一条。不单列的话，行数与记录数的差额就解释不了，
    而那正是这张账存在的全部意义。
    """

    kinds: dict[str, int] = field(default_factory=dict)
    """各形态各出了多少条。"""


# ── 小工具 ──────────────────────────────────────────────────────────
def _as_dict(value: Any) -> dict[str, Any]:
    """取一个大概率是 dict 的值。``toolUseResult`` 同名不同型（49177 条 dict、1726 条
    纯字符串），取字段前必须判类型，否则失败的工具结果会当场把翻译层打断。"""
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _parse_ts(raw: Any) -> int | None:
    """ISO8601 串 → epoch 毫秒。解不开返回 None，让调用方沿用上一条的时刻。"""
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return int(datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError:
        return None


def _is_silent_stdout(value: Any) -> bool:
    """这个 hook 是不是「什么都没说」。

    原判据只认空串，结果零命中：本机 52604 条 hook 记录里标准输出没有一条是空串。
    hook 的惯例是吐一个空的 JSON 对象表示「我没话说」——46531 条走的正是这条路，
    只认空串等于放五万条纯噪音进时间线，中栏会被淹掉。

    带 ``hookSpecificOutput`` 的 6073 条是真有话说的，一条都不能拦。
    """
    if value is None or value == "":
        return True
    if not isinstance(value, str):
        return False
    stripped = value.strip()
    if not stripped:
        return True
    try:
        parsed = json.loads(stripped)
    except (ValueError, TypeError):
        return False
    return isinstance(parsed, dict) and not parsed


def _hook_blocks(value: Any) -> list[str]:
    """一次 hook 注入的正文，按段拆开。

    ``content`` 一律是字符串数组：一次事件上挂了几个 hook，就有几段，各说各的
    （SessionStart 那次实测两段）。合成一整块会让人分不出这是两个 hook 各说了一句
    还是一个 hook 说了很长一句，所以段界保留到界面。
    """
    if isinstance(value, str):
        text = value.strip()
        return [text] if text else []
    blocks: list[str] = []
    for item in _as_list(value):
        text = item if isinstance(item, str) else json.dumps(item, ensure_ascii=False)
        text = text.strip()
        if text:
            blocks.append(text)
    return blocks


def _hook_stdout_context(stdout: Any) -> str:
    """hook 进程的标准输出里，真正被注进上下文的那一段。

    约定的形状是 ``{"hookSpecificOutput": {"additionalContext": "..."}}``。解不开、
    或者里面根本没有这一段时返回空串——那说明这次 hook 没往上下文里塞话，它的标准
    输出只是自言自语。
    """
    if not isinstance(stdout, str) or not stdout.strip():
        return ""
    try:
        parsed = json.loads(stdout)
    except (ValueError, TypeError):
        return ""
    if not isinstance(parsed, dict):
        return ""
    specific = _as_dict(parsed.get("hookSpecificOutput"))
    context = specific.get("additionalContext")
    return context.strip() if isinstance(context, str) else ""


def _hook_event_of(hook_name: str, fallback: Any = None) -> tuple[str, str]:
    """``PreToolUse:Bash`` → ``("PreToolUse", "Bash")``。

    冒号后那半截是这次 hook 挂在哪个工具上（``SessionStart:clear`` 则是启动方式）。
    界面靠它一眼分出「这是拦在 Bash 前面的那条」还是「开场就注进来的那条」。
    """
    name = hook_name or (fallback if isinstance(fallback, str) else "") or ""
    event, _, target = name.partition(":")
    return event, target


def _tool_family(tool_name: str) -> ToolFamily:
    """工具名 → 渲染分支用的大类。认不出的一律 ``other``，NEVER 抛。"""
    if tool_name.startswith("mcp__"):
        return "mcp"
    return _TOOL_FAMILY_BY_NAME.get(tool_name.lower(), "other")


def _text_of(content: Any) -> str:
    """把 ``content`` 收敛成一段可显示的文本。

    ``message.content`` 可以是字符串（7296 条）或块数组（51877 条）；块数组里还可能混
    着内嵌图片，base64 单张二三十万字符，正文里只留形状。
    """
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    pieces: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            pieces.append(str(block.get("text", "")))
        elif btype in ("image", "document"):
            pieces.append(_IMAGE_PLACEHOLDER)
    return "\n".join(p for p in pieces if p)


def _media_blocks(content: Any) -> list[dict[str, Any]]:
    """挑出块数组里的图片与文档，只留形状与体量，不搬 base64。"""
    out: list[dict[str, Any]] = []
    for block in _as_list(content):
        if not isinstance(block, dict) or block.get("type") not in ("image", "document"):
            continue
        source = _as_dict(block.get("source"))
        data = source.get("data")
        out.append(
            {
                "media_type": source.get("media_type", ""),
                "source_kind": source.get("type", ""),
                "bytes": len(data) if isinstance(data, str) else 0,
                "block_type": block.get("type"),
            }
        )
    return out


def _attachment_body(attachment: dict[str, Any], atype: str) -> str:
    """这种附件的正文在哪个键上。查不到就退回 ``content``。

    退回是明写的：本表没登记过的附件类型仍然要有正文，NEVER 因为不认识就留空——留空
    在界面上跟"这次什么都没说"长得一模一样，人分不出是引擎没说还是我们没读。
    """
    list_key = _ATTACHMENT_BODY_LIST_KEY.get(atype)
    if list_key is not None:
        return "\n".join(str(x) for x in _as_list(attachment.get(list_key)))
    key = _ATTACHMENT_BODY_KEY.get(atype)
    if key is not None:
        value = attachment.get(key)
        if value:
            return str(value)
    body = attachment.get("content")
    if isinstance(body, list):
        return "\n".join(str(x) for x in body)
    return _text_of(body)


_PATH_CACHE_CAPACITY = 512
_path_cache: OrderedDict[tuple[str, str], Path] = OrderedDict()
_path_cache_lock = Lock()


def find_session_file(session_id: str, root: Path | None = None) -> Path | None:
    """按会话编号找到那个 JSONL。找不到返回 None，NEVER 抛。

    ``~/.claude/projects/`` 下每个项目一个目录，会话文件名就是会话编号加 ``.jsonl``。
    命中路径缓存前会校验 ``is_file()``，文件被删时自动失效重扫；找不到（None）不缓存，
    避免新建会话刚落盘时被负缓存挡住。
    """
    base = root if root is not None else Path.home() / ".claude" / "projects"
    cache_key = (str(base), session_id)
    with _path_cache_lock:
        cached = _path_cache.get(cache_key)
    if cached is not None:
        if cached.is_file():
            with _path_cache_lock:
                if _path_cache.get(cache_key) == cached:
                    _path_cache.move_to_end(cache_key)
            return cached
        with _path_cache_lock:
            if _path_cache.get(cache_key) == cached:
                del _path_cache[cache_key]

    if not base.is_dir():
        return None
    for candidate in base.glob(f"*/{session_id}.jsonl"):
        with _path_cache_lock:
            _path_cache[cache_key] = candidate
            _path_cache.move_to_end(cache_key)
            while len(_path_cache) > _PATH_CACHE_CAPACITY:
                _path_cache.popitem(last=False)
        return candidate
    return None


@dataclass
class DeletedSessionFiles:
    """一场会话删掉了哪些东西。

    ``problems`` 是删了但没删干净的地方，原样带出来给界面说。为空表示两样都删掉了。
    """

    session_id: str
    project_dir: str
    file: str
    directory: str
    """同名的会话目录。它本来就没建过时为假，此时这个路径并不存在。"""
    directory_removed: bool
    freed_bytes: int
    problems: list[str] = field(default_factory=list)


def _tree_bytes(root: Path) -> int:
    """目录下所有文件加起来多少字节。量不出来就当 0——这是个报数，不该让它挡住删除。"""
    total = 0
    for item in root.rglob("*"):
        try:
            if item.is_file():
                total += item.stat().st_size
        except OSError:
            continue
    return total


def delete_session_files(
    session_id: str, root: Path | None = None
) -> DeletedSessionFiles | None:
    """删掉一场会话在本机 Claude Code 里的原始记录：那个 JSONL，外带同名的会话目录。

    ``root`` 是记录根目录，与 :func:`find_session_file` 同一道口子，测试用。

    找不到返回 None，NEVER 抛——"本机已经没有它了"和"删不动"是两回事，由调用方各说各话。
    删不动（权限、被占用）一律把 ``OSError`` 抛出去，不吞。

    **先删 JSONL。** 会话清单是按这个文件扫出来的，它在，这一场就还在列表里。会话目录
    （``<项目目录>/<会话编号>/``）是它的附属，Claude Code 往里放自定义标题之类的私货。
    顺序反过来的话，目录没了而文件删不动，人看到的会是"说删了，它还在"。

    **目录删不掉不算整件事失败。** 要的结果（清单里不再有它）已经达成，把那句实话放进
    ``problems`` 带回去就行——把一件已经做成的事说成没做成，人会以为要重来一遍。

    目标目录的判据只有一条：与记录文件同级、且目录名就是这场会话的编号。项目目录的名字
    由工作目录编码而来、一律以 ``-`` 开头，撞不上裸的会话编号，所以这一条比对就是全部
    的安全边界，不用再加别的。
    """
    path = find_session_file(session_id, root)
    if path is None:
        return None

    project_dir = path.parent
    session_dir = project_dir / session_id

    freed = 0
    with contextlib.suppress(OSError):
        freed += path.stat().st_size
    path.unlink()

    directory_removed = False
    problems: list[str] = []
    if session_dir.is_dir() and session_dir.name == session_id:
        try:
            freed += _tree_bytes(session_dir)
            shutil.rmtree(session_dir)
            directory_removed = True
        except OSError as exc:
            problems.append(f"会话目录没删掉：{exc}")

    return DeletedSessionFiles(
        session_id=session_id,
        project_dir=str(project_dir),
        file=str(path),
        directory=str(session_dir),
        directory_removed=directory_removed,
        freed_bytes=freed,
        problems=problems,
    )


# ── 翻译主体 ────────────────────────────────────────────────────────
class _Translator:
    """一场会话翻一次。状态只在这一次翻译里活着，翻完即弃。

    两趟：第一趟建索引（工具名、分页截断通知、压缩摘要、旁挂状态的末次位置、引擎最终
    注进上下文的那些话），第二趟按判据表逐行归类。第一趟是必须的——序 19 要知道某个
    工具结果对应的调用是不是 ``Agent``，而调用在结果之前；序 7 要把分页通知并进工具
    结果，而通知在结果之后；序 9 要判 hook 进程说的话是不是已经被原样记过一遍，而那
    条记录可能在它前面也可能在它后面。
    """

    def __init__(
        self,
        rows: Sequence[dict[str, Any]],
        session_id: str,
        trace_dir: Path | None = None,
    ) -> None:
        self._rows = rows
        self._session_id = session_id
        self._trace_dir = trace_dir
        self._records: list[UnifiedRecord] = []
        self._stats = TranslationStats(lines_in=len(rows))
        self._last_ts = 0

        # 第一趟索引
        self._tool_name_by_call: dict[str, str] = {}
        self._call_record_by_call: dict[str, UnifiedRecord] = {}
        self._truncation_banner: dict[str, str] = {}
        self._summary_for_boundary: dict[int, str] = {}
        # 引擎最终注进上下文的那些话，按 toolUseID 与原文两个口径各存一份。hook 进程
        # 自己那条执行记录靠它判「我说的话已经有人原样记过了」。
        self._injected_by_call: dict[str, set[str]] = {}
        self._injected_texts: set[str] = set()
        self._last_standing_index: dict[str, int] = {}
        self._last_title_index = -1
        # 插话的下场：正文 → 依次的结局（同一句话可能被插过不止一次）。
        self._queue_outcome: dict[str, list[str]] = {}
        # 每一次模型调用的用量落在哪一行上。键是那次调用的身份，值是（行下标，用量）。
        self._usage_last: dict[str, tuple[int, dict[str, Any]]] = {}
        # 上一格倒过来：行下标 → 该在这一行之后插刻度的那份用量。
        self._usage_at: dict[int, dict[str, Any]] = {}

        # 第二趟游标
        # 到上一条刻度为止，这场会话一共烧了多少。刻度是流水，所以它只增不减。
        self._usage_total = 0
        self._dispatch_by_call: dict[str, UnifiedRecord] = {}
        self._group_by_call: dict[str, str | None] = {}
        self._standing_value: dict[str, str] = {}

    # ── 第一趟 ──────────────────────────────────────────────────
    def _build_index(self) -> None:
        self._index_queue_outcomes()
        pending_boundary: int | None = None
        for i, row in enumerate(self._rows):
            rtype = row.get("type")
            if rtype == "assistant":
                message = _as_dict(row.get("message"))
                for block in _as_list(message.get("content")):
                    if isinstance(block, dict) and block.get("type") == "tool_use":
                        call_id = block.get("id")
                        if isinstance(call_id, str):
                            self._tool_name_by_call[call_id] = str(block.get("name", ""))
                self._index_usage(i, row, message)
            elif rtype == "attachment":
                attachment = _as_dict(row.get("attachment"))
                atype = attachment.get("type")
                if atype == "read_truncation_notice":
                    call_id = attachment.get("toolUseID")
                    if isinstance(call_id, str):
                        self._truncation_banner[call_id] = str(attachment.get("banner", ""))
                elif atype == _HOOK_CONTEXT_TYPE:
                    blocks = set(_hook_blocks(attachment.get("content")))
                    self._injected_texts |= blocks
                    call_id = attachment.get("toolUseID")
                    if isinstance(call_id, str) and call_id:
                        self._injected_by_call.setdefault(call_id, set()).update(blocks)
            elif rtype == "system" and row.get("subtype") == "compact_boundary":
                pending_boundary = i
            # 摘要正文取紧随压缩边界之后的那一条；边界的 parentUuid 是 null，
            # 只按 parentUuid 串链的读法会在这里把会话断成两截。
            elif (
                rtype == "user"
                and row.get("isCompactSummary") is True
                and pending_boundary is not None
            ):
                self._summary_for_boundary[pending_boundary] = _text_of(
                    _as_dict(row.get("message")).get("content")
                )
                pending_boundary = None

            if isinstance(rtype, str) and rtype in _STANDING_TYPES:
                self._last_standing_index[rtype] = i
                if rtype in _STANDING_TITLE_TYPES:
                    self._last_title_index = i

        # 倒过来按行下标查。取的是**每次调用的最后一行**，刻度因此落在那次回复的内容
        # 之后——先看见它说了什么，再看见这一次花了多少，顺序与人读的顺序一致。
        self._usage_at = dict(self._usage_last.values())

    def _index_usage(self, index: int, row: dict[str, Any], message: dict[str, Any]) -> None:
        """记下这一行带的用量，**同一次调用只认一份**。

        一次 API 响应在档案里被拆成好几行（思考一行、正文一行、每个工具调用各一行），
        每一行都原样重复同一份 ``usage``。照行计数会把一轮的花费乘上三四倍——本机抽样
        里一轮吐三行是常态，累计数会当场翻三倍，而界面上没有任何东西解释得了这个差。

        去重的身份按 ``message.id`` → ``requestId`` → ``uuid`` 依次退让，与用量月历
        （``token_calendar``）同一套，两处报的数因此必然一致。
        """
        usage = _as_dict(message.get("usage"))
        if not usage:
            return
        key = message.get("id") or row.get("requestId") or row.get("uuid")
        if not isinstance(key, str) or not key:
            return
        self._usage_last[key] = (index, usage)

    def _index_queue_outcomes(self) -> None:
        """人在 agent 干活时插的那些话，各自最后怎么了。

        这段话不在会话记录里以「用户消息」的形式存在——**它唯一的痕迹就是那张排队卡**，
        而卡本身只说进过队列，不说下场。下场记在另一类记录上，而那类记录从前被整条丢弃，
        于是界面上那句话永远停在"排队的输入"这个说法上：人看到"排队"，自然以为它还在等，
        或者压根没进去。实际上它九秒后就已经送达了。

        两种下场，判据取自实测（抽样 200 场）：

        - **并入当时那一轮**（``remove``，带正文，301 条里 298 条从未成为用户消息）：
          引擎把这句话折进正在跑的那一轮，模型收到了，但它不另立一条用户消息。新版本
          在 ``reason`` 里明写 ``absorbed_mid_turn``，老版本什么都不写，行为是一样的。
        - **作为独立一轮发出**（``dequeue``，207 条）：紧随其后就有一条内容一模一样的
          用户消息，四例四中。

        ``dequeue`` **不带正文**，所以对不上具体哪一句——只能按先进先出弹队首。带正文的
        ``remove`` 则直接按正文摘。两种匹配方式混用是数据形状逼的，不是偷懒。
        """
        pending: list[str] = []
        for row in self._rows:
            if row.get("type") != "queue-operation":
                continue
            op = row.get("operation")
            content = str(row.get("content") or "").strip()
            if op == "enqueue":
                pending.append(content)
                continue
            if op == "remove":
                if content:
                    if content in pending:
                        pending.remove(content)
                    self._queue_outcome.setdefault(content, []).append("absorbed")
                elif pending:
                    self._queue_outcome.setdefault(pending.pop(0), []).append("absorbed")
                continue
            if op == "dequeue" and pending:
                self._queue_outcome.setdefault(pending.pop(0), []).append("submitted")

    def _take_queue_outcome(self, prompt: str) -> str:
        """取这句插话的下场。对不上就说"还在队列里"，NEVER 猜一个。"""
        outcomes = self._queue_outcome.get(prompt.strip())
        if not outcomes:
            return "pending"
        return outcomes.pop(0)

    # ── 发条 ────────────────────────────────────────────────────
    def _emit(
        self,
        row: dict[str, Any],
        kind: RecordKind,
        payload: dict[str, Any],
        *,
        record_id: str | None = None,
        group_id: str | None = None,
        raw_available: bool = True,
    ) -> UnifiedRecord:
        ts = _parse_ts(row.get("timestamp"))
        if ts is None:
            # 旁挂状态没有时间字段。沿用上一条的时刻，好过写 0 让界面显示 1970 年。
            ts = self._last_ts
        else:
            self._last_ts = ts
        agent_id = row.get("agentId")
        record = UnifiedRecord(
            id=record_id or str(row.get("uuid") or f"{self._session_id}#{len(self._records)}"),
            session_id=str(row.get("sessionId") or self._session_id),
            group_id=group_id,
            seq=len(self._records),
            ts=ts,
            kind=kind,
            agent_path=[str(agent_id)] if isinstance(agent_id, str) and agent_id else [],
            payload=payload,
            # 报错类的原文入口恒不给挂——响应头里带 Cloudflare 登录凭据。
            raw_available=False if kind == "error" else raw_available,
        )
        self._records.append(record)
        self._stats.kinds[kind] = self._stats.kinds.get(kind, 0) + 1
        return record

    def _emit_unrecognized(self, row: dict[str, Any], label: str) -> None:
        """兜底。判据表全落空时走这里，NEVER 静默丢弃。"""
        self._stats.unrecognized += 1
        self._emit(
            row,
            "context.inject",
            {
                "channel": "unrecognized",
                "source": "unrecognized",
                "unrecognized": True,
                "label": label,
                "body": json.dumps(row, ensure_ascii=False),
            },
        )

    # ── 第二趟 ──────────────────────────────────────────────────
    def run(self) -> tuple[list[UnifiedRecord], TranslationStats]:
        self._build_index()
        for i, row in enumerate(self._rows):
            self._translate_row(i, row)
        self._stats.records_out = len(self._records)
        return self._records, self._stats

    def _translate_row(self, index: int, row: dict[str, Any]) -> None:
        rtype = row.get("type")
        if rtype == "__unparsable__":
            self._stats.unparsable_lines += 1
            self._emit_unrecognized(row, "这一行的 JSON 解不开")
            return
        if isinstance(rtype, str) and rtype in _STANDING_TYPES:
            self._rule_01_standing(index, rtype, row)
            return
        if rtype == "system":
            self._rules_02_to_05_system(index, row)
            return
        if rtype == "attachment":
            self._rules_06_to_10_attachment(row)
            return
        if rtype == "assistant":
            self._rules_11_to_16_assistant(row)
            self._emit_usage_tick(index, row)
            return
        if rtype == "user":
            self._rules_17_to_23_user(row)
            return
        self._emit_unrecognized(row, f"未知的顶层类型 {rtype!r}")

    def _emit_usage_tick(self, index: int, row: dict[str, Any]) -> None:
        """一次调用返回后的用量刻度。这一行没带用量就什么都不发。

        **分组键留空**，刻度因此不进上面那次回复的归组容器，而是独立成一行横在两次回复
        之间——它说的不是"这次回复的一部分"，是"到这里为止烧了多少"。
        """
        usage = self._usage_at.get(index)
        if usage is None:
            return
        breakdown = breakdown_from_claude_usage(usage)
        msg_dict = _as_dict(row.get("message"))
        model = msg_dict.get("model")
        raw_window = (
            usage.get("context_window")
            or msg_dict.get("context_window")
            or row.get("context_window")
        )
        payload = build_tick(
            breakdown,
            total_before=self._usage_total,
            context_window=(
                int(raw_window)
                if isinstance(raw_window, int | float) and not isinstance(raw_window, bool) and raw_window > 0
                else None
            ),
            model=model if isinstance(model, str) and model else None,
        )
        self._usage_total = int(payload["total_tokens"])
        self._stats.emitted_usage_ticks += 1
        self._emit(
            row,
            "usage.tick",
            payload,
            record_id=f"{self._session_id}#usage-{index}",
            # 刻度是算出来的，不是档案里的某一行，按编号回查原文必定落空。挂一个点不开
            # 的入口比不挂更糟——人会以为是取原文这条路坏了。
            raw_available=False,
        )

    # 序 1：十二种旁挂状态
    def _rule_01_standing(self, index: int, rtype: str, row: dict[str, Any]) -> None:
        if rtype in _STANDING_POINTER_TYPES:
            self._stats.pointer_states += 1
            payload: dict[str, Any] = {
                "field": rtype,
                "source_type": rtype,
                "from": None,
                "to": _pointer_summary(rtype, row),
                # 坐标行不是"某个值从 A 变成了 B"，它没有前值可言。标出来，好让界面
                # 知道别按状态变更那套摆法去找箭头。
                "pointer": True,
            }
            if rtype == "queue-operation":
                # 入队那一行是人刚插的那句话最早的痕迹：agent 还在忙，插话卡要等它被并入
                # 或发出才落盘。动作与原文分开给，界面拿原文去对输入区的信封、按动作推下场，
                # 不必再从 ``to`` 那一句里拆。
                payload["operation"] = str(row.get("operation") or "")
                payload["content"] = str(row.get("content") or "").strip()
            self._emit(
                row,
                "session.state",
                payload,
                record_id=f"{self._session_id}#state-{index}",
            )
            return
        if rtype in _STANDING_LAST_ONLY_TYPES:
            self._rule_01_cost(index, rtype, row)
            return
        value = str(row.get(_STANDING_VALUE_KEY[rtype], ""))
        field_name = "title" if rtype in _STANDING_TITLE_TYPES else rtype
        previous = self._standing_value.get(rtype)
        # 同一个值被反复重写是常态（实测一场里标题写了 262 次，取值自始至终只有一个）。
        # 从前这些重写整条不出卡，人看到的是"标题定过一次"；实际发生的是"引擎每轮都把它
        # 重写了一遍"。两件事不一样，所以每一次重写都出卡，只是把没变的那些标出来——
        # 没变就不摆箭头，摆箭头等于谎称值动过。
        repeat = previous == value
        if repeat:
            self._stats.standing_repeats += 1
        self._standing_value[rtype] = value
        self._emit(
            row,
            "session.state",
            {
                "field": field_name,
                "source_type": rtype,
                "from": None if repeat else previous,
                "to": value,
                "repeat": repeat,
            },
            record_id=f"{self._session_id}#state-{index}",
        )

    def _rule_01_cost(self, index: int, rtype: str, row: dict[str, Any]) -> None:
        """这场会话的花费账本。每轮重写一次，每一次都出卡。

        账本本身是一坨数字，机器名摆出来等于没说。正文写成一句人话，原始数字留在载荷里
        给要细看的人。从前只留最后一条，那一条报的是终值，中途涨得快还是慢一概看不出；
        现在每轮那一条都在，账是怎么涨起来的看得见。
        """
        if index != self._last_standing_index.get(rtype, index):
            self._stats.standing_repeats += 1
        cost = row.get("totalCostUSD")
        duration_ms = row.get("totalDuration")
        pieces: list[str] = []
        if isinstance(cost, int | float):
            pieces.append(f"花费 ${cost:.4f}")
        if isinstance(duration_ms, int | float) and duration_ms:
            pieces.append(f"历时 {duration_ms / 60000:.1f} 分钟")
        added, removed = row.get("totalLinesAdded"), row.get("totalLinesRemoved")
        if isinstance(added, int) and isinstance(removed, int) and (added or removed):
            pieces.append(f"改动 +{added} / -{removed} 行")
        self._emit(
            row,
            "session.state",
            {
                "field": "cost",
                "source_type": rtype,
                "from": None,
                "to": "，".join(pieces) or "（账本是空的）",
                "total_cost_usd": cost,
                "total_duration_ms": duration_ms,
                "model_usage": row.get("modelUsage"),
            },
            record_id=f"{self._session_id}#state-{index}",
        )

    # 序 2～5：引擎侧事件
    def _rules_02_to_05_system(self, index: int, row: dict[str, Any]) -> None:
        subtype = row.get("subtype")

        # 序 2：上下文压缩边界
        if subtype == "compact_boundary":
            meta = _as_dict(row.get("compactMetadata"))
            self._emit(
                row,
                "context.compact",
                {
                    "trigger": meta.get("trigger"),
                    "tokens_before": meta.get("preTokens"),
                    "tokens_after": meta.get("postTokens"),
                    "summary_text": self._summary_for_boundary.get(index, ""),
                    "bridge_from": row.get("logicalParentUuid"),
                },
            )
            return

        # 序 3：一次模型调用的边界。归 ``call.envelope``，载荷原样保留。
        # 早先按兜底塞进注入内容，本机 5324 条会把那一格淹掉——注入内容那一格是给真正
        # 被注入的东西留的，边界标记混进去，人分不出哪条是别人塞进来的话。
        if subtype == "turn_duration":
            self._emit(
                row,
                "call.envelope",
                {
                    "channel": "turn-duration",
                    "label": "轮次耗时",
                    "duration_ms": row.get("durationMs"),
                    "message_count": row.get("messageCount"),
                },
            )
            return

        # 序 4：引擎侧报错（或生命周期停机通知）
        if (
            subtype in _ENGINE_ERROR_SUBTYPES
            or row.get("level") == "error"
            or (subtype == "informational" and row.get("level") == "warning")
        ):
            content = str(row.get("content") or "")
            if (
                subtype == "informational"
                and "这一场由" in content
                and "停下：" in content
            ):
                self._emit(
                    row,
                    "context.inject",
                    {
                        "channel": "lifecycle-stop",
                        "source": "system",
                        "label": "运行已停下",
                        "body": content,
                        "level": row.get("level"),
                    },
                )
                return
            self._emit(
                row,
                "error",
                {
                    "scope": "engine",
                    "code": str(subtype or ""),
                    "message": content,
                },
            )
            return

        # 序 4b：本地命令。新版本的引擎不再把斜杠命令写成「用户消息」，改写成引擎侧记事，
        # 一条记命令本身、一条记它打印出来的东西（本机 101 条，``/rename``、``/goal``、
        # ``/model`` 这些）。落盘形态换了，人做的事没换：命令仍然是人敲的那一下，输出仍然
        # 是贴回上下文的东西。所以两条各自归回本来那一档，跟老写法落在同一种记录上。
        #
        # 不归回去的后果有两层。看得见的一层是这条命令在「对话」那一档里整个消失，只在
        # 「系统」那一档摆着一段尖括号，人以为命令没发出去——它其实已经跑完了。另一层是
        # 输入区上方那个信封：它等的是一条「你说」记录来跟自己对上，等不到就一直挂着说
        # 没进去，直到等满上限自己撤掉。
        if subtype == "local_command":
            content = _text_of(row.get("content")).lstrip()
            if _is_command_envelope(content):
                self._emit_slash_command(row, content, [])
                return
            if self._emit_local_output(row, content):
                return

        # 序 5：其余 subtype 归注入内容；Stop hook 汇总一条不落全部出卡
        if subtype == "stop_hook_summary":
            blocks = _hook_blocks(row.get("hookAdditionalContext"))
            # 既没追加上下文也没拦住的那些从前整条丢掉，理由是"它是空的"。它不空：这一行
            # 记着这一轮收尾时叫起了哪几个 hook、各跑了多少毫秒、有没有报错。丢掉之后，
            # 一场会话里收尾 hook 跑了几十次这件事在界面上完全看不到。
            quiet = not blocks and row.get("preventedContinuation") is not True
            if quiet:
                self._stats.stop_hook_quiet += 1
            # 收尾时被拦下来的那次，追加的上下文就在 ``hookAdditionalContext`` 里，
            # 而 ``content`` 这个键在这类记录上压根不存在。照 ``content`` 取，正文永远
            # 是空的，人会以为拦是拦了但没说理由。
            self._emit(
                row,
                "context.inject",
                {
                    "channel": "hook",
                    "source": "hook",
                    "hook_event": "Stop",
                    "hook_target": "",
                    "label": "Stop",
                    "blocks": blocks,
                    "body": "\n\n".join(blocks),
                    "level": row.get("level"),
                    "prevented_continuation": row.get("preventedContinuation"),
                    "stop_reason": row.get("stopReason"),
                    # 这一轮收尾叫起了谁、各跑了多久、谁报了错。没说话的那些卡上就剩这个，
                    # 没有它，卡上会是一片空白，跟"什么都没发生"分不开。
                    "hook_infos": _stop_hook_infos(row.get("hookInfos")),
                    "hook_errors": _hook_blocks(row.get("hookErrors")),
                    "quiet": quiet,
                },
            )
            return
        self._emit(
            row,
            "context.inject",
            {
                "channel": str(subtype or "system"),
                "source": "system",
                "label": _SYSTEM_SUBTYPE_LABEL.get(str(subtype or ""), str(subtype or "system")),
                "body": _text_of(row.get("content")),
                "level": row.get("level"),
                "prevented_continuation": row.get("preventedContinuation"),
                "stop_reason": row.get("stopReason"),
            },
        )

    # 序 6～10：附件
    def _rules_06_to_10_attachment(self, row: dict[str, Any]) -> None:
        attachment = _as_dict(row.get("attachment"))
        atype = attachment.get("type")

        # 序 6：待办清单
        if atype == "task_reminder":
            items = _as_list(attachment.get("content"))
            self._emit(
                row,
                "todo.snapshot",
                {
                    "items": items,
                    "item_count": attachment.get("itemCount", len(items)),
                    # 引擎被动重发，一个字没改也发（本机 4964 条），界面默认折叠。
                    "source": "engine-reminder",
                },
            )
            return

        # 序 7：Read 分页截断通知不独立成条，第一趟已并进对应的工具结果
        if atype == "read_truncation_notice":
            self._stats.merged_truncation_notice += 1
            return

        # 序 8：文件类附件
        if atype in _MEDIA_ATTACHMENT_TYPES:
            self._emit(
                row,
                "media.attach",
                {
                    "media_type": "file",
                    "ref": attachment.get("filename") or attachment.get("path") or "",
                    "display_name": attachment.get("displayPath")
                    or attachment.get("filename")
                    or "",
                    "bytes": len(json.dumps(attachment.get("content"), ensure_ascii=False))
                    if attachment.get("content") is not None
                    else 0,
                    "attachment_type": atype,
                },
            )
            return

        # 序 9a：引擎最终注进上下文的那份 hook 内容。旁路的 LightAgent 说的话就在这里，
        # 它跟"附件"是两回事，所以自带 ``source="hook"``，界面据此单独立一格。
        if atype == _HOOK_CONTEXT_TYPE:
            self._emit_hook_inject(row, attachment, _hook_blocks(attachment.get("content")))
            return

        # 序 9b：hook 进程自己的执行记录
        if atype == _HOOK_RESULT_TYPE:
            self._rule_09_hook_result(row, attachment)
            return

        # 序 10：其余附件。**正文取哪个键随附件类型而变**（见 ``_ATTACHMENT_BODY_KEY``），
        # 取错的下场是卡片正文全空，看起来像"这次注入什么都没说"。排队的输入正文在
        # ``prompt``、目标状态在 ``condition``、上下文余量在 ``text``，全是真有人写下或
        # 引擎真的说了的话，NEVER 让它们空着。
        key = str(atype or "")
        payload: dict[str, Any] = {
            "channel": key or "attachment",
            "source": "attachment",
            # 标签按「本表给的人话 > hook 名 > 机器类型名」依次退让。退到机器名说明这是
            # 一种本表还没认过的附件，那时把机器名摆出来好过摆一句编造的人话。
            "label": _ATTACHMENT_LABEL.get(key)
            or str(attachment.get("hookName") or key or "attachment"),
            "body": _attachment_body(attachment, key),
            "exit_code": attachment.get("exitCode"),
            "stdout": attachment.get("stdout"),
            "stderr": attachment.get("stderr"),
        }
        if atype == "queued_command" and attachment.get("commandMode") == "task-notification":
            # 后台任务在 agent 忙时跑完，通知也走插话这条队列进来——本机 3676 条插话里
            # 1908 条是它，``commandMode`` 两边分得一条不差。它不是人说的话，当插话摆出来
            # 就是一张「插话」卡里躺着一坨尖括号；跟序 22b 那一路的任务通知是同一件事。
            self._emit(row, "context.inject", _task_notification_payload(payload["body"]))
            return
        if atype == "queued_command":
            # 这是**人在 agent 干活时插的一句话**，不是引擎记账。它在会话记录里没有
            # 「用户消息」那种形态，这张卡是它唯一的痕迹——所以下场必须写在卡上：
            # 只说"进过队列"不说"后来怎么了"，等于让人以为它还在等或者压根没进去。
            state = self._take_queue_outcome(str(attachment.get("prompt") or ""))
            payload["queue_state"] = state
            payload["label"] = _QUEUE_STATE_LABEL[state]
        elif atype == "goal_status":
            payload["goal_met"] = attachment.get("met")
        elif atype == "edited_text_file":
            payload["ref"] = attachment.get("filename")
        elif atype == "hook_cancelled":
            # 这是一次 hook **没跑成**。当普通附件摆出来的话，界面上看不出它跟正常注入
            # 有什么区别，人会以为那句话注进去了。
            payload["hook_event"] = str(attachment.get("hookEvent") or "")
            payload["timed_out"] = attachment.get("timedOut")
            payload["duration_ms"] = attachment.get("durationMs")
            payload["body"] = payload["body"] or (
                f"{attachment.get('hookName') or 'hook'} 超时未返回"
                f"（{attachment.get('timeoutMs')} 毫秒）"
                if attachment.get("timedOut")
                else f"{attachment.get('hookName') or 'hook'} 被取消"
            )
        self._emit(row, "context.inject", payload)

    def _emit_hook_inject(
        self,
        row: dict[str, Any],
        attachment: dict[str, Any],
        blocks: list[str],
        extra: dict[str, Any] | None = None,
    ) -> None:
        """发一条 hook 注入卡。

        ``hook_event`` 与 ``hook_target`` 拆开给：界面要能一眼分出「开场注进来的」、
        「你按下回车时注进来的」和「拦在某个工具前面注进来的」，这三者对读的人意义
        完全不同，混成一个 ``PreToolUse:Bash`` 的机器串等于没分。
        """
        hook_name = str(attachment.get("hookName") or "")
        event, target = _hook_event_of(hook_name, attachment.get("hookEvent"))
        payload: dict[str, Any] = {
            "channel": "hook",
            "source": "hook",
            "hook_event": event or "hook",
            "hook_target": target,
            "label": hook_name or event or "hook",
            "blocks": blocks,
            "body": "\n\n".join(blocks),
        }
        if extra:
            payload.update(extra)
        self._emit(row, "context.inject", payload)

    def _rule_09_hook_result(self, row: dict[str, Any], attachment: dict[str, Any]) -> None:
        """序 9：hook 进程自己那条执行记录。**一条不落全部出卡。**

        两种情况从前不出卡，现在都出：**什么都没说**（本机 52604 条里 46531 条，正文空、
        标准输出是空对象、退出码为 0），以及**说过的话引擎已经原样记过一遍**。

        改回来的理由是同一条：跑过而没说话，本身就是一个结果。藏起来之后，人在
        「hook 注入」那一档看到的是"这一轮没有 hook 动过"，而实际上动过十几个、只是都
        没开口——这两件事在界面上必须分得开。回声同理：它不是重复信息，它是同一句话的
        原始形态，收着就是了，不该当不存在。

        两类各自标出来（``silent`` / ``echo``），界面据此决定摆多重，而不是决定摆不摆。
        """
        stdout = attachment.get("stdout")
        content = attachment.get("content")
        exit_code = attachment.get("exitCode")
        stderr = str(attachment.get("stderr") or "").strip()
        healthy = exit_code == 0 and not stderr

        if healthy and not content and _is_silent_stdout(stdout):
            self._stats.hook_silent += 1
            self._emit_hook_inject(
                row,
                attachment,
                [],
                {"exit_code": exit_code, "stderr": stderr, "silent": True},
            )
            return

        injected = _hook_stdout_context(stdout)
        call_id = attachment.get("toolUseID")
        echoed = self._injected_by_call.get(call_id, set()) if isinstance(call_id, str) else set()
        if healthy and injected and (injected in echoed or injected in self._injected_texts):
            self._stats.hook_echo += 1
            self._emit_hook_inject(
                row,
                attachment,
                _hook_blocks(injected),
                {"exit_code": exit_code, "stderr": stderr, "echo": True},
            )
            return

        blocks = _hook_blocks(injected) or _hook_blocks(content) or _hook_blocks(stdout)
        self._emit_hook_inject(
            row,
            attachment,
            blocks,
            {
                "exit_code": exit_code,
                "stderr": stderr,
                # 标准输出原样留着：形状不合约定的 hook（比如只吐一句 ``decision``）
                # 正文里看不出全貌，那时人要看的就是它原来吐了什么。
                "stdout": stdout,
                "command": str(attachment.get("command") or ""),
                "duration_ms": attachment.get("durationMs"),
            },
        )

    # 序 11～16：模型回复
    def _rules_11_to_16_assistant(self, row: dict[str, Any]) -> None:
        message = _as_dict(row.get("message"))
        group_id = message.get("id")
        group = str(group_id) if isinstance(group_id, str) else None
        model = message.get("model")

        # 序 11：引擎伪造的报错气泡。type 也是 assistant、也有 text 块，不看这个布尔
        # 值就会在界面上显示成"模型说：API Error: ..."。
        if row.get("isApiErrorMessage") is True:
            self._emit(
                row,
                "error",
                {
                    "scope": "api",
                    "code": str(row.get("error") or row.get("apiErrorStatus") or ""),
                    "message": _text_of(message.get("content")),
                },
                group_id=group,
            )
            return

        blocks = _as_list(message.get("content"))
        if not blocks:
            self._emit_unrecognized(row, "assistant 记录没有任何内容块")
            return

        multi = len(blocks) > 1
        emitted = 0
        for pos, block in enumerate(blocks):
            if not isinstance(block, dict):
                continue
            rid = f"{row.get('uuid')}#{pos}" if multi else str(row.get("uuid"))
            btype = block.get("type")

            # 序 12：模型降级
            if btype == "fallback":
                self._emit(
                    row,
                    "session.state",
                    {
                        "field": "model",
                        "from": _as_dict(block.get("from")).get("model"),
                        "to": _as_dict(block.get("to")).get("model"),
                    },
                    record_id=rid,
                    group_id=group,
                )
            # 序 13：思考（signature 与内容无关，丢弃）
            elif btype == "thinking":
                self._emit(
                    row,
                    "agent.think",
                    {"text": str(block.get("thinking", "")), "model": model},
                    record_id=rid,
                    group_id=group,
                )
            # 序 14：回复正文
            elif btype == "text":
                self._emit(
                    row,
                    "agent.say",
                    {"text": str(block.get("text", "")), "model": model},
                    record_id=rid,
                    group_id=group,
                )
            # 序 15 / 16：工具调用
            elif btype == "tool_use":
                self._emit_tool_call(row, block, rid, group)
            else:
                self._emit_unrecognized(row, f"assistant 内未知的块类型 {btype!r}")
            emitted += 1

        if emitted == 0:
            self._emit_unrecognized(row, "assistant 记录的内容块全部无法解析")

    def _emit_tool_call(
        self,
        row: dict[str, Any],
        block: dict[str, Any],
        record_id: str,
        group: str | None,
    ) -> None:
        call_id = str(block.get("id", ""))
        tool_name = str(block.get("name", ""))
        args = _as_dict(block.get("input"))
        # 模型吐出的 JSON 没解析成功时的原样兜底，参数结构不可信。
        args_unparsed = args.get("__unparsedToolInput")
        self._group_by_call[call_id] = group

        # 序 15：派发子 agent
        if tool_name.lower() in _SUBAGENT_TOOL_NAMES:
            record = self._emit(
                row,
                "subagent.dispatch",
                {
                    "call_id": call_id,
                    "agent_ref": None,
                    "agent_type": args.get("subagent_type"),
                    "description": args.get("description"),
                    "prompt": args.get("prompt"),
                    "status": None,
                    "stats": {},
                    # 93 次派发只有 92 个轨迹文件，"点了展开但没有轨迹"必须容忍。
                    "trace_available": False,
                },
                record_id=record_id,
                group_id=group,
            )
            self._dispatch_by_call[call_id] = record
            return

        # 序 16：普通工具调用
        call_rec = self._emit(
            row,
            "tool.call",
            {
                "call_id": call_id,
                "tool_name": tool_name,
                "tool_family": _tool_family(tool_name),
                "args": args,
                "args_unparsed": args_unparsed,
            },
            record_id=record_id,
            group_id=group,
        )
        if call_id:
            self._call_record_by_call[call_id] = call_rec

    # 序 17～23：顶着 user 标记的那几类东西
    def _rules_17_to_23_user(self, row: dict[str, Any]) -> None:
        # 序 17：压缩摘要不独立成条，第一趟已并进压缩边界
        if row.get("isCompactSummary") is True:
            self._stats.merged_compact_summary += 1
            return

        message = _as_dict(row.get("message"))
        content = message.get("content")
        blocks = _as_list(content)
        results = [b for b in blocks if isinstance(b, dict) and b.get("type") == "tool_result"]

        # 序 18～20：工具结果（59173 条 user 里 51002 条走这条路）
        if results:
            multi = len(blocks) > 1
            for pos, block in enumerate(results):
                rid = f"{row.get('uuid')}#{pos}" if multi else str(row.get("uuid"))
                self._emit_tool_result(row, block, rid)
            leftovers = [
                b for b in blocks if isinstance(b, dict) and b.get("type") != "tool_result"
            ]
            if leftovers:
                self._emit_unrecognized(row, "工具结果记录里混着非工具结果的块")
            return

        # 序 21：用户打断。这类记录不带 isMeta，只看 isMeta 过滤不掉；正文里那句
        # ``[Request interrupted by user]`` 是伪造的，不当用户发言渲染。
        if row.get("interruptedMessageId"):
            text = _text_of(content)
            self._emit(
                row,
                "interrupt",
                {
                    "target": row.get("interruptedMessageId"),
                    "phase": "tool" if "for tool use" in text else "generating",
                    "text": text,
                },
            )
            return

        # 序 22：引擎注入的伪用户消息（本机 2012 条）
        if row.get("isMeta") is True:
            self._emit(
                row,
                "context.inject",
                {
                    "channel": "engine",
                    "source": "engine",
                    "label": "引擎注入",
                    "body": _text_of(content),
                    "images": _media_blocks(content),
                },
            )
            return

        # 序 22b：顶着「用户消息」标记、其实是引擎写给模型看的那几种。判据与常量的
        # 出处见 ``_SLASH_COMMAND_PREFIX`` 那一段。
        if self._rule_22b_engine_bookkeeping(row, content):
            return

        # 序 23：其余归用户发言。到这里才是人说的话。
        text, reminders = _split_trailing_reminders(_text_of(content))
        self._emit(
            row,
            "user.say",
            {
                "text": text,
                "images": _media_blocks(content),
                "input_mode": row.get("promptSource"),
                # 引擎追加在这句话尾巴上的提醒。摆回正文里会读成人自己说的。
                "reminders": reminders,
                # 判据表的兜底不该被误读成"这是工具结果"，显式写死 False 供上层断言。
                "is_tool_result": False,
            },
        )

    def _rule_22b_engine_bookkeeping(self, row: dict[str, Any], content: Any) -> bool:
        """序 22b。归掉了返回 True，没认出来返回 False 交给序 23。

        五种各归各的，判据是「这句话是谁写的」：

        - **斜杠命令**与**叹号直跑的命令**是人的动作，留在 ``user.say``，只是把那层
          包装拆掉、把命令本身挪进 ``command``。人敲的确实是这一下，包装是引擎加的。
        - **命令的回显**与**后台任务通知**不是人说的，归 ``context.inject``：它们就是
          被塞进上下文的东西，跟 hook 注入是同一类事。
        """
        text = _text_of(content)
        stripped = text.lstrip()
        if not stripped:
            return False

        # 后台任务跑完的通知。判在字段上，不认正文——正文的标签集合随任务类型变化
        # （``event`` / ``note`` / ``result`` 只在一部分里出现），认字段稳得多。
        if _as_dict(row.get("origin")).get("kind") == "task-notification":
            self._emit(row, "context.inject", _task_notification_payload(stripped))
            return True

        # 斜杠命令。落盘时被拆成三段：命令名、命令说明、参数。**命令说明丢掉**——它是
        # 命令名去掉斜杠（``/goal`` 与 ``goal``），摆出来是把同一个词说两遍。
        if _is_command_envelope(stripped):
            self._emit_slash_command(row, stripped, _media_blocks(content))
            return True

        # 叹号直跑的 shell。命令本身就是全部内容，没有另外的正文。
        if stripped.startswith(_BASH_INPUT_PREFIX):
            self._emit(
                row,
                "user.say",
                {
                    "text": "",
                    "images": [],
                    "input_mode": "bash-command",
                    "command": _tagged(stripped, "bash-input"),
                    "is_tool_result": False,
                },
            )
            return True

        # 叹号命令的输出。标准输出与标准错误恒成对出现（本机 140 条全是这个形状），
        # 两股分开留着——出错时人要一眼看到是哪一股在说话。
        if stripped.startswith(_BASH_OUTPUT_PREFIX):
            out = _tagged(stripped, "bash-stdout")
            err = _tagged(stripped, "bash-stderr")
            self._emit(
                row,
                "context.inject",
                {
                    "channel": "local-command-output",
                    "source": "local-command",
                    "label": "命令输出",
                    "body": out,
                    "stdout": out,
                    "stderr": err,
                },
            )
            return True

        # 斜杠命令的回显。跑在本机、结果贴回上下文，形态上跟叹号那一路是同一件事。
        return self._emit_local_output(row, stripped)

    def _emit_slash_command(
        self, row: dict[str, Any], text: str, images: list[dict[str, Any]]
    ) -> None:
        """把斜杠命令那层包装拆开，落成人敲的那一下。

        命令本身进 ``command``，参数进 ``text``。界面靠 ``command`` 这一栏亮命令卡片；
        输入区上方那个等着落地的信封也靠这两半拼回人打的原话来跟自己比对，缺了它就一直
        挂着说没进去。
        """
        self._emit(
            row,
            "user.say",
            {
                "text": _tagged(text, "command-args"),
                "images": images,
                "input_mode": "slash-command",
                "command": _tagged(text, "command-name"),
                "is_tool_result": False,
            },
        )

    def _emit_local_output(self, row: dict[str, Any], text: str) -> bool:
        """命令打印给人看的那一段。认出来落成注入内容返回 True，不是这形状返回 False。"""
        for prefix in _LOCAL_OUTPUT_PREFIXES:
            if not text.startswith(prefix):
                continue
            tag = prefix[1:-1]
            body = _tagged(text, tag)
            is_err = tag.endswith("stderr")
            self._emit(
                row,
                "context.inject",
                {
                    "channel": "local-command-output",
                    "source": "local-command",
                    "label": "命令输出",
                    "body": body,
                    "stdout": "" if is_err else body,
                    "stderr": body if is_err else "",
                },
            )
            return True

        return False

    def _emit_tool_result(
        self, row: dict[str, Any], block: dict[str, Any], record_id: str
    ) -> None:
        call_id = str(block.get("tool_use_id", ""))
        tool_use_result = row.get("toolUseResult")
        result_dict = _as_dict(tool_use_result)
        denial = row.get("toolDenialKind")
        group = self._group_by_call.get(call_id)

        # 序 19：子 agent 的返回并进派发卡，不独立成条
        dispatch = self._dispatch_by_call.get(call_id)
        is_subagent = self._tool_name_by_call.get(call_id, "").lower() in _SUBAGENT_TOOL_NAMES
        if is_subagent and dispatch is not None:
            agent_id = result_dict.get("agentId")
            dispatch.payload["agent_ref"] = agent_id
            dispatch.payload["status"] = result_dict.get("status") or (
                "denied" if denial else "completed"
            )
            dispatch.payload["stats"] = {
                "tool_stats": result_dict.get("toolStats", {}),
                "total_tokens": result_dict.get("totalTokens"),
                "total_duration_ms": result_dict.get("totalDurationMs"),
                "total_tool_use_count": result_dict.get("totalToolUseCount"),
                "resolved_model": result_dict.get("resolvedModel"),
            }
            dispatch.payload["content"] = result_dict.get("content")
            dispatch.payload["trace_available"] = self._has_trace(agent_id)
            self._stats.merged_subagent_result += 1
            return

        # 序 18 & 20：安全拦截结构化投影（Contract 4: RecordGuardBlockProjection）
        from frago.ontology.projectors import project_record_guard_block
        from frago.security.redaction import redact_string

        tool_name = self._tool_name_by_call.get(call_id, "")
        status = _result_status(block, result_dict, denial)
        body_kind, body = _result_body(block.get("content"))
        guard_block = project_record_guard_block(
            status=status,
            reason=str(denial) if denial else None,
            body=body if isinstance(body, str) else "",
            tool_name=tool_name,
            denial_kind=str(denial) if denial else None,
        )
        if guard_block is not None and status != "denied":
            status = "denied"

        forbids_raw = bool(
            guard_block
            and (
                guard_block.get("category") == "secret_leak_guard"
                or guard_block.get("can_expand_raw") is False
            )
        )
        hides_args = bool(
            guard_block
            and (
                guard_block.get("hide_call_args") is True
                or guard_block.get("category") == "secret_leak_guard"
            )
        )
        if hides_args and isinstance(body, str):
            body = redact_string(body)

        # 若防泄密 / 禁展开参数命中，同步抹除配对 tool.call 的原始入参并禁止取原文（/raw 返 403）
        if (hides_args or forbids_raw) and call_id in self._call_record_by_call:
            paired_call = self._call_record_by_call[call_id]
            if hides_args:
                paired_call.payload["args"] = {}
                paired_call.payload["args_unparsed"] = None
            if guard_block is not None:
                paired_call.payload["guard_block"] = guard_block
            if forbids_raw:
                paired_call.raw_available = False

        # 序 18：被拦截的调用出两条——拦截标记 + 状态为 denied 的结果
        if denial:
            perm_payload: dict[str, Any] = {
                "call_id": call_id,
                "decision": "denied",
                "reason": redact_string(str(denial)) if hides_args else str(denial),
                "mode": row.get("permissionMode"),
                "classifier_notes": row.get("classifierMetaLines"),
            }
            if guard_block is not None:
                perm_payload["guard_block"] = guard_block
            self._emit(
                row,
                "permission.outcome",
                perm_payload,
                record_id=f"{record_id}#permission",
                group_id=group,
                raw_available=not forbids_raw,
            )

        # 序 20：工具结果本体
        truncation, ref = self._result_truncation(call_id, result_dict, body)
        result_payload: dict[str, Any] = {
            "call_id": call_id,
            "tool_name": tool_name,
            "status": status,
            "body": body,
            "body_kind": body_kind,
            "truncation": truncation,
            "truncation_ref": ref,
            "duration_ms": result_dict.get("durationMs"),
        }
        if guard_block is not None:
            result_payload["guard_block"] = guard_block
        self._emit(
            row,
            "tool.result",
            result_payload,
            record_id=record_id,
            group_id=group,
            raw_available=not forbids_raw,
        )

    def _result_truncation(
        self, call_id: str, result_dict: dict[str, Any], body: str
    ) -> tuple[str, str | None]:
        """三条都要查。两家都有"看着完整其实不完整"的坑，用布尔一定会误判。"""
        persisted = result_dict.get("persistedOutputPath")
        if persisted or body.startswith(_OFFLOAD_PREFIX):
            return "offloaded", str(persisted) if persisted else body.split("\n", 1)[0]
        banner = self._truncation_banner.get(call_id)
        if banner:
            return "offloaded", banner
        if _CLIPPED_HEAD in body:
            return "clipped", None
        return "none", None

    def _has_trace(self, agent_id: Any) -> bool:
        if self._trace_dir is None or not isinstance(agent_id, str) or not agent_id:
            return False
        return (self._trace_dir / f"agent-{agent_id}.jsonl").is_file()


def _result_status(
    block: dict[str, Any], result_dict: dict[str, Any], denial: Any
) -> str:
    """被拒 → 出错 → 被打断 → 正常。**顺序不能换。**

    ``is_error`` 有三态，其中"键不存在"占 40.5%，所以只认 ``is True``：写
    ``"is_error" in block`` 或 ``not block["is_error"]`` 都会把两万条成功判成失败。
    """
    if denial:
        return "denied"
    if block.get("is_error") is True:
        return "error"
    if result_dict.get("interrupted") is True:
        return "interrupted"
    return "ok"


def _result_body(content: Any) -> tuple[str, str]:
    """工具结果的正文形状。图片只留形状，base64 不进 payload。"""
    if isinstance(content, str):
        return "text", content
    blocks = _as_list(content)
    kinds = {b.get("type") for b in blocks if isinstance(b, dict)}
    if kinds == {"image"}:
        return "image", f"{_IMAGE_PLACEHOLDER} × {len(blocks)}"
    return "blocks", _text_of(content)


# ── 对外入口 ────────────────────────────────────────────────────────
def translate_records(
    rows: Sequence[dict[str, Any]],
    session_id: str = "",
    trace_dir: Path | None = None,
) -> list[UnifiedRecord]:
    """一场会话的原始记录 → 统一记录。``seq`` 随入参物理顺序递增，NEVER 按 ``ts`` 排。"""
    records, _ = translate_with_stats(rows, session_id, trace_dir)
    return records


def translate_with_stats(
    rows: Sequence[dict[str, Any]],
    session_id: str = "",
    trace_dir: Path | None = None,
) -> tuple[list[UnifiedRecord], TranslationStats]:
    """同 :func:`translate_records`，另附一份进出账，用来解释行数与记录数的差额。"""
    return _Translator(rows, session_id, trace_dir).run()


def _read_rows(path: Path) -> list[dict[str, Any]]:
    """逐行读，解不开的行不跳过——留一个占位让翻译层出一条标记未识别的记录。"""
    rows: list[dict[str, Any]] = []
    with path.open(encoding="utf-8", errors="replace") as handle:
        for line in handle:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                rows.append({"type": "__unparsable__", "raw_line": stripped[:2000]})
                continue
            rows.append(parsed if isinstance(parsed, dict) else {"type": "__unparsable__"})
    return rows


# ── 翻译结果的缓存 ──────────────────────────────────────────────────
# 一场会话被看的时候，同一个文件会被反复整翻：页面每五秒取一次增量、文件每动一次
# 推一次、取原文再来一次。本机最大那场 82 MB，翻一遍 0.33 秒——安静着不动也照烧不误。
#
# 失效判据是**文件大小加修改时刻**，与 ``session_index`` 那侧同口径：会话文件只会往
# 尾部追加，两者任一变了就是真的变了。判据一改必须 bump 版本号，否则改对了判据、
# 命令行现算是对的、界面上还是旧的。
#
# 留最近 32 场：后台有多场会话并行跑、巡检与列表轮询交错时，容量太小（如 4）会反复互踢缓存。
_CACHE_CAPACITY = 32
_cache: RecordListCache[UnifiedRecord] = RecordListCache(
    max_entries=_CACHE_CAPACITY,
    name="claude_code_records",
)


def _file_fingerprint(path: Path) -> tuple[int, int] | None:
    """返回文件大小与纳秒修改时刻；文件读不到属性时返回 None，NEVER 抛。"""
    try:
        stat = path.stat()
    except OSError:
        return None
    return (stat.st_size, stat.st_mtime_ns)


def _cache_get(path: Path) -> list[UnifiedRecord] | None:
    """缓存里那份还算不算数。文件读不到属性时当没缓存，NEVER 因此抛。"""
    return _cache.get(str(path), _file_fingerprint(path))


def _cache_put(path: Path, records: list[UnifiedRecord]) -> None:
    _cache.put(str(path), _file_fingerprint(path), records)


def clear_cache() -> None:
    """把记录缓存与路径缓存一并清空。给测试用，也给"判据改了要重算"那一刻用。"""
    _cache.clear()
    with _path_cache_lock:
        _path_cache.clear()


def to_unified(source: Path | str | Iterable[dict[str, Any]]) -> list[UnifiedRecord]:
    """翻一个会话文件（或一串已解析好的原始记录）。

    传路径时会话编号取文件名；子 agent 的轨迹在同目录下的 ``<会话编号>/subagents/``
    里，用来判断派发卡的轨迹取不取得到。

    传路径这一路带缓存，**返回的列表是共享的**：调用方只许读与切片，NEVER 原地改动
    里面的记录——改了会串到下一个拿到同一份缓存的人身上。
    """
    if isinstance(source, str | Path):
        path = Path(source)
        cached = _cache_get(path)
        if cached is not None:
            return cached
        rows = _read_rows(path)
        trace_dir = path.parent / path.stem / "subagents"
        records = translate_records(rows, path.stem, trace_dir if trace_dir.is_dir() else None)
        _cache_put(path, records)
        return records
    return translate_records(list(source))


class ClaudeCodeRecordAdapter:
    """Claude Code 这一家的翻译层。形状对齐 ``adapters.RecordAdapter``。

    登记进注册表的动作留给统一入口那一步做，这里只提供能力。
    """

    family = "claude-code"

    def __init__(self, root: Path | None = None) -> None:
        self._root = root

    def to_unified(
        self, session_id: str, after: int = 0, limit: int = 200, tail: bool = False
    ) -> list[UnifiedRecord]:
        """取这场会话从 ``after`` 起的统一记录，最多 ``limit`` 条。

        ``after`` 是本批第一条的 ``seq``，下一批传"上一批最后一条的 seq 加一"。默认 0
        即从头取，正好落在第一条上。这里没有把它做成"上一批最后一条的 seq"的排他游标，
        否则默认值 0 会把第 0 条吃掉——会话的第一条通常正是用户开口那句。

        ``after`` 不是绝对下标：会话被重新解析后 ``seq`` 可能变，界面拿着过期的游标只
        会错位，过期时从 0 重拉。

        ``tail=True`` 时忽略 ``after``，取整场最后 ``limit`` 条。整场本来就要全翻一遍，
        尾部读取不比头部贵。
        """
        path = find_session_file(session_id, self._root)
        if path is None:
            return []
        if tail:
            return to_unified(path)[-limit:]
        return [r for r in to_unified(path) if r.seq >= after][:limit]

    def read_raw(self, session_id: str, record_id: str) -> dict[str, Any] | None:
        """取单条记录的原文。取不到返回 None，NEVER 抛。

        报错类的原文恒不给取——响应头里带 Cloudflare 登录凭据。服务层拦一道，这里再
        拦一道，两道都不能省。
        """
        path = find_session_file(session_id, self._root)
        if path is None:
            return None
        record = next((r for r in to_unified(path) if r.id == record_id), None)
        if record is None or not record.is_raw_readable():
            return None
        base_id = record_id.split("#", 1)[0]
        return next((row for row in _read_rows(path) if row.get("uuid") == base_id), None)
