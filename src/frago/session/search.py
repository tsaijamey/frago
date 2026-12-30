"""跨 claude / opencode / codex 三套会话备份的语义检索。

## 解决什么问题

"上个月那次把浏览器扩展桥接调通的会话"——人记得的是这么一句话，而备份里存的是
一堆 JSONL 记录。一句话和一堆记录之间隔着一步：得先想清楚这件事在当时的会话里
会以哪些字面量出现（``extension bridge``、``桥接``、``chrome extension``、
``ws://``、报错原文……），才谈得上检索。

这一步恰恰是代码做不好而模型做得好的。所以分工是：**模型负责把一句话摊成关键词
组合，代码负责拿着关键词把备份翻个底朝天**。反过来（让模型自己去 grep）会退化成
一轮一轮的试探，慢且不可复现。

## 为什么搜备份而不搜 Claude 自己的目录

``~/.claude/projects`` 会随时间滚动删除旧会话——那里现存的只是历史的一小截，
搜它等于宣布几个月前的事没发生过。``~/.frago/sessions`` 是 frago 的备份，只增
不减，30 秒一轮跟到最新，对还活着的会话与源文件逐字节相等。所以检索的语料是
备份，不是原目录。

备份里有两代格式，都搜：

  ``<核>/<会话 id>/raw.jsonl``     原文逐字节副本，claude 侧是原转录、
                                  opencode 侧是一行一个原始片段、
                                  codex 侧是 rollout 原文
  ``<核>/<会话 id>/steps.jsonl``   早期的加工副本，工具返回值等内容已被摘掉

老会话往往只剩 steps.jsonl，而它们的原文已随 Claude 的滚动删除永久消失。这类
会话在结果里标 ``摘要副本``——在那儿搜不到 NEVER 等于那件事没发生过。

## 时间从记录里取，不看文件时间

备份文件的 mtime 是"什么时候备的"，批量回填过的文件全是同一个时刻，跟会话什么
时候发生的毫无关系。所以 ``--days`` 读的是记录自己带的时间：claude 与 codex
记录是 ``timestamp``，opencode 片段是 ``time.start/end``。从文件尾往回扫，遇到第一条
带时间的就停——实测中位数退 2 条记录、p99 退 5 条。

极少数会话（只有 ``mode`` / ``permission-mode`` 这类元数据记录的空壳）文件里
根本没有时间。给了 ``--days`` 时它们被排除，并在告警里报数——NEVER 让"判不出
时间"悄悄消失成"不在范围内"。

## 计数口径

排序看的是**命中了几个不同的关键词**，其次才是命中密度。原因是 JSONL 的一行是
一整条记录，动辄几万字符，同一个词在一行里出现一百次不代表这个会话更相关；
而同时命中五个不同的关键词，几乎一定就是要找的那场会话。所以密度按"命中的
不同行数"算，不按原始匹配数算。

ripgrep 侧对每个文件设了匹配行数上限（见 :data:`RG_MAX_LINES_PER_FILE`）——
上限触顶的会话会在结果里标出来，NEVER 让"数到这就不数了"看起来像"总共就这些"。
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from frago.session.claude_sessions import _scan_file
from frago.session.storage import get_session_base_dir

logger = logging.getLogger(__name__)

# 每个文件最多计多少个匹配行。够用来排序，又不至于让 ripgrep 把一个巨型会话的
# 每一行都吐出来。触顶会在结果里标注。
RG_MAX_LINES_PER_FILE = 40

# 每个会话最多留几段上下文。
MAX_SNIPPETS_PER_SESSION = 3

# 一段上下文在命中词两侧各取多少字符。
SNIPPET_RADIUS = 140

# 从文件尾往回找时间戳，一次读多少字节。实测一个块就覆盖 p99。
TAIL_BLOCK_BYTES = 64 * 1024

# 往回找的总上限。超过这个还没找到，就当这个文件没有时间。
TAIL_MAX_BYTES = 4 * 1024 * 1024

# 关键词扩展这一轮给模型多少秒。扩展只是产出十来个词，超时说明这条路不通，
# 退回字面量而不是干等。
EXPAND_TIMEOUT_S = 180

# 太短或太通用的词会匹配到一切，扩展结果里出现就丢掉。
MIN_TERM_LEN_ASCII = 3
MIN_TERM_LEN_CJK = 2

# 备份里的两代文件名。两个都搜。
RAW_FILENAME = "raw.jsonl"
STEPS_FILENAME = "steps.jsonl"
AGY_TRANSCRIPT_FILENAMES = ("transcript_full.jsonl", "transcript.jsonl")
RG_TIMEOUT_S = 30

# 备份根下的一级目录 → 会话所属的核。``claude-misc`` 是早期归档出来的一批
# claude 会话，同源同格式，归到 claude 下。
#
# 这张表 MUST 与会话备份的写入侧对齐：备份多了一个核而这里没登记，那个核的会话
# 既不计入语料规模，命中了也会在归属那一步被丢掉，结果只显示"没有命中"。
_CORE_DIRS = {
    "claude": "claude",
    "claude-misc": "claude",
    "opencode": "opencode",
    "codex": "codex",
    "coreagent": "coreagent",
    "agy": "agy",
}

_ASCII_ONLY = re.compile(r"^[\x00-\x7f]+$")

_EXPAND_PROMPT = """\
你是关键词扩展器。把下面这句自然语言检索意图，扩展成用于 ripgrep 的**字面量\
子串**，用来在我本地的 AI 编程会话记录里做全文检索。

检索意图：{query}

规则：
- 只输出一个 JSON 对象，不要解释、不要 markdown 代码块、不要前后缀。
- 形如 {{"terms": ["...", "..."], "note": "一句话说明扩展思路"}}
- terms 是**字面量子串**（不是正则），匹配时大小写不敏感，给 8 到 14 个。
- 中文与英文变体都要给——会话里两种语言混用。
- 覆盖这几类：核心名词、同义说法、相关技术名词、可能出现的命令名 / 文件名 / \
函数名 / 报错原文。
- NEVER 给单字或过于通用的词（"的"、"the"、"code"、"file"、"问题"），它们会匹配到一切。
- 每个词至少 2 个汉字或 3 个英文字母。

现在只输出那个 JSON 对象。"""


@dataclass(frozen=True)
class KeywordPlan:
    """一次检索用的关键词集合及其来历。"""

    terms: list[str]
    note: str
    source: str
    """``agent`` 模型扩展 / ``explicit`` 调用方直接给 / ``literal`` 退回原句切词。"""


@dataclass
class Snippet:
    term: str
    text: str


@dataclass
class SessionHit:
    """一个命中的会话。"""

    source: str
    """``claude``、``opencode``、``codex``、``coreagent`` 或 ``agy``。"""

    session_id: str
    title: str | None
    cwd: str | None
    last_activity: float
    """最后活动时刻（epoch 秒），从记录自己带的时间取；判不出时为 0。"""

    matched_terms: list[str]
    hit_lines: int
    """命中的不同记录数（claude / codex 是行，opencode 是片段）。"""

    location: str
    resume_command: str
    capped: bool = False
    """该会话触到了每文件计数上限，实际命中量只多不少。"""

    degraded: bool = False
    """这场只剩早期的加工副本，工具返回值等内容已被摘掉，搜不到 NEVER 等于没发生。"""

    snippets: list[Snippet] = field(default_factory=list)

    @property
    def rank(self) -> tuple[int, int, float]:
        """命中的不同关键词数 > 命中密度 > 最近活动。"""
        return (len(self.matched_terms), self.hit_lines, self.last_activity)


@dataclass
class SearchResult:
    query: str
    plan: KeywordPlan
    hits: list[SessionHit]
    corpus_root: str
    scanned_sessions: int
    duration_ms: int
    warnings: list[str] = field(default_factory=list)


# ── 关键词扩展 ──────────────────────────────────────────────────────
def _clean_terms(raw: Any) -> list[str]:
    """把模型给的 terms 洗成可用的字面量：去重、去空白、按长度下限过滤。"""
    if not isinstance(raw, list):
        return []
    seen: set[str] = set()
    cleaned: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            continue
        term = item.strip()
        if not term:
            continue
        floor = MIN_TERM_LEN_ASCII if _ASCII_ONLY.match(term) else MIN_TERM_LEN_CJK
        if len(term) < floor:
            continue
        key = term.lower()
        if key in seen:
            continue
        seen.add(key)
        cleaned.append(term)
    return cleaned


def _parse_expansion(text: str) -> tuple[list[str], str] | None:
    """从模型输出里抠出那个 JSON 对象。抠不出来返回 None。"""
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        parsed = json.loads(text[start : end + 1])
    except (ValueError, TypeError):
        return None
    if not isinstance(parsed, dict):
        return None
    terms = _clean_terms(parsed.get("terms"))
    if not terms:
        return None
    note = parsed.get("note")
    return terms, note if isinstance(note, str) else ""


def literal_terms(query: str) -> list[str]:
    """退路：把原句按非文字字符切开当关键词。

    模型不可用时它保证命令仍然出结果——差的检索远好过没有检索。
    """
    pieces = re.split(r"[^\w一-鿿]+", query)
    return _clean_terms([p for p in pieces if p])


def expand_query(
    query: str,
    *,
    agent_type: str | None = None,
    model: str | None = None,
    timeout_s: float = EXPAND_TIMEOUT_S,
) -> KeywordPlan:
    """让模型把一句话摊成关键词组合。

    任何一步不成（没配 agent、后端起不来、超时、输出不是 JSON）都退回
    :func:`literal_terms`，并在 ``source`` 上写明这次是退回来的——NEVER 因为
    扩展失败就让整条命令失败。

    不点名 ``agent_type`` 时默认直接走 ``frago-core --mode chat --as-role lightagent``
    单轮模式：扩词只是问一句拿回十几个字面量，不该拉起完整的 tmux 交互会话，也不该
    在会话目录里留下一场新记录。仅当调用方显式点名 ``--agent-type`` 指向某家 CLI 时，
    才走那家 CLI 的后端（见 :func:`_run_expansion`）。
    """
    if agent_type is None:
        agent_type = "coreagent"

    env = {"FRAGO_AGENT_ROLE": "worker"}
    if model:
        env["ANTHROPIC_MODEL"] = model

    try:
        status, text = _run_expansion(
            _EXPAND_PROMPT.format(query=query),
            agent_type=agent_type,
            model=model,
            env=env,
            timeout_s=timeout_s,
        )
    except Exception as exc:  # noqa: BLE001 - 后端层任何失败都只是退路条件
        logger.debug("keyword expansion failed: %s", exc)
        return KeywordPlan(literal_terms(query), f"关键词扩展没跑成（{exc}），退回原句切词", "literal")

    if status != "ok":
        return KeywordPlan(
            literal_terms(query),
            f"关键词扩展返回 {status}，退回原句切词",
            "literal",
        )
    parsed = _parse_expansion(text or "")
    if parsed is None:
        return KeywordPlan(literal_terms(query), "关键词扩展的输出不是 JSON，退回原句切词", "literal")
    terms, note = parsed
    return KeywordPlan(terms, note, "agent")


def _run_expansion(
    prompt: str,
    *,
    agent_type: str,
    model: str | None = None,
    env: dict[str, str],
    timeout_s: float,
) -> tuple[str, str]:
    """把扩展那一轮交给实际选定的后端，返回 ``(状态, 模型的文字)``。

    两条后端各是各的形状，判据只有 ``runs_on_kernel`` 一处（与 ``frago agent`` 同源）：

    - **自带内核**（CoreAgent，默认路径）是"问一句答一句"的一次性进程，走 chat 模式并
      优先使用 ``lightagent`` 角色绑定的轻量模型——它没有 pane 可读，也不该为问一句就
      落一场会话：这里每检索一次就调它一次，落会话等于把检索的语料越搜越脏；
    - **几家 CLI**（claude / codex / opencode / agy，仅显式传 ``--agent-type`` 时走）
      是挂在 tmux 里的交互程序，起一个会话、投喂一轮、按 pane 读答案。

    后端层的失败（tmux 起不来、内核不在、超时）由这一层抛出，调用方统一折成"退回原句
    切词"那句话；这里只把两家的成败翻成同一个 ``status``。
    """
    from frago.agent_driver.driver import runs_on_kernel

    if runs_on_kernel(agent_type):
        from frago.agent_driver import kernel_backend

        turn = kernel_backend.run_chat_turn(
            prompt,
            cwd=os.getcwd(),
            role="lightagent",
            model=model,
            timeout_s=timeout_s,
            env=env,
        )
        return turn.status, turn.text

    from frago.agent_driver import SessionLauncher

    result = SessionLauncher().run(
        prompt,
        agent_type=agent_type,
        session_id=str(uuid.uuid4()),
        cwd=os.getcwd(),
        env=env,
        timeout_s=timeout_s,
    )
    return result.status, result.text


# ── 记录里的时间 ────────────────────────────────────────────────────
def _record_epoch(record: dict[str, Any]) -> float | None:
    """一条记录自己带的时刻（epoch 秒）。取不到返回 None。

    claude 转录与 codex rollout 用 ``timestamp``（ISO-8601，带 Z 或不带时区）；opencode 片段用
    ``time``，是 ``{"start": 毫秒, "end": 毫秒}``；agy 转录用 ``created_at``（同样是
    ISO-8601，秒级带 Z）。早期加工副本沿用 ``timestamp``，
    写的是不带时区的本地时间，按本地时区解释正是它的原意。

    agy 那一格按 ``step_index`` 认：那个字段是它每一行都有的，别的核没有。认它才敢把
    ``created_at`` 当 ISO 解释——别家若也有同名字段，格式未必是这一种，按错格式解会把
    一场会话的时刻算到别处去。
    """
    stamp = record.get("timestamp")
    if isinstance(stamp, str) and stamp:
        try:
            return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    if "step_index" in record:
        created = record.get("created_at")
        if isinstance(created, str) and created:
            try:
                return datetime.fromisoformat(created.replace("Z", "+00:00")).timestamp()
            except ValueError:
                return None
    moment = record.get("time")
    if isinstance(moment, dict):
        value = moment.get("end") or moment.get("start")
        if isinstance(value, (int, float)) and value:
            return value / 1000
    elif isinstance(moment, (int, float)) and moment:
        return moment / 1000
    return None


_CONVERSATIONAL_RECORD_TYPES = {
    "user",
    "assistant",
    "USER_INPUT",
    "PLANNER_RESPONSE",
    "response_item",
    "event_msg",
    "text",
    "tool",
}


def _has_conversational_record(path: Path) -> bool:
    """判断无内部时间戳的会话文件是否包含真实对话记录（排除仅含 last-prompt / permission-mode 等元数据的空壳文件）。"""
    try:
        with open(path, "rb") as fh:
            head = fh.read(TAIL_BLOCK_BYTES)
    except OSError:
        return False
    for raw_line in head.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except (ValueError, TypeError):
            continue
        if not isinstance(record, dict):
            continue
        rtype = record.get("type")
        if isinstance(rtype, str) and rtype in _CONVERSATIONAL_RECORD_TYPES:
            return True
        if isinstance(record.get("message"), dict) or record.get("role") in (
            "user",
            "assistant",
        ):
            return True
        if "content_summary" in record:
            return True
    return False


def last_activity_of(path: Path) -> float | None:
    """这个会话文件里最后一条带时间的记录是什么时候。

    从尾往回读块，每块内倒着解析。绝大多数文件退两三条记录就够，所以这比从头
    读一遍便宜几个数量级。整个文件都没有时间时返回 None——那是数据本身没有，
    NEVER 拿文件 mtime 顶替（备份的 mtime 是"什么时候备的"，不是会话时间）。
    """
    try:
        size = path.stat().st_size
    except OSError:
        return None
    if size == 0:
        return None

    buf = b""
    pos = size
    try:
        with open(path, "rb") as fh:
            while pos > 0 and (size - pos) < TAIL_MAX_BYTES:
                step = min(TAIL_BLOCK_BYTES, pos)
                pos -= step
                fh.seek(pos)
                buf = fh.read(step) + buf
                lines = buf.split(b"\n")
                # 块的第一段可能是半条记录，除非已经读到文件头。
                candidates = lines if pos == 0 else lines[1:]
                for line in reversed(candidates):
                    if not line.strip():
                        continue
                    try:
                        record = json.loads(line)
                    except (ValueError, TypeError):
                        continue
                    if not isinstance(record, dict):
                        continue
                    moment = _record_epoch(record)
                    if moment:
                        return moment
    except OSError as exc:
        logger.debug("tail read failed for %s: %s", path, exc)
    return None


# ── 记录里的可读文本 ────────────────────────────────────────────────
def _record_text(record: dict[str, Any]) -> str:
    """把一条记录里的可读文本摊平成一串，各核的格式都认。"""
    parts: list[str] = []

    # claude 转录：正文挂在 message.content 或 content 下。
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if content is None:
        content = record.get("content")
    if isinstance(content, str):
        parts.append(content)
    elif isinstance(content, list):
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                for key in ("text", "thinking"):
                    value = block.get(key)
                    if isinstance(value, str):
                        parts.append(value)
                if block.get("type") == "tool_use":
                    parts.append(f"[tool_use {block.get('name', '')}] {block.get('input')}")
                if block.get("type") == "tool_result":
                    parts.append(f"[tool_result] {block.get('content')}")

    # opencode 片段：正文在顶层 text/output/error，工具调用在 state 下。
    state = record.get("state")
    if isinstance(state, dict):
        for key in ("input", "output", "error"):
            value = state.get(key)
            if isinstance(value, str):
                parts.append(value)
            elif isinstance(value, dict):
                parts.append(json.dumps(value, ensure_ascii=False))

    # codex rollout：正文都在 payload 下——对话在 message / content，工具调用在
    # arguments / input，工具返回在 output，推理摘要在 summary。
    payload = record.get("payload")
    if isinstance(payload, dict):
        for key in ("message", "arguments", "input", "output", "last_agent_message"):
            value = payload.get(key)
            if isinstance(value, str):
                parts.append(value)
        for key in ("content", "summary"):
            blocks = payload.get(key)
            if isinstance(blocks, str):
                parts.append(blocks)
            elif isinstance(blocks, list):
                for block in blocks:
                    if isinstance(block, dict) and isinstance(block.get("text"), str):
                        parts.append(block["text"])

    # 早期加工副本用 content_summary；其余是各格式的零散文本字段。``thinking`` 是 agy
    # 那一行里模型自己的推理（顶层字符串，不在 content 块里），与 claude 那边从块里取
    # thinking 是同一件事——收了它，「模型当时想过什么」才搜得到。
    for key in (
        "content_summary",
        "summary",
        "text",
        "output",
        "error",
        "lastPrompt",
        "customTitle",
        "thinking",
    ):
        value = record.get(key)
        if isinstance(value, str):
            parts.append(value)

    return "\n".join(parts)


def _snippet_from_line(line: str, term: str) -> str | None:
    """从一条记录里取命中词周边的一段可读文本。

    先按 JSON 解析、拼出文本内容再取窗口；解析不了、或摊平后反而找不到这个词
    （命中的是结构字段而非正文），就直接在原始行上开窗——读得懂的优先，读不懂
    也 NEVER 什么都不给。
    """
    haystack = line
    try:
        record = json.loads(line)
    except (ValueError, TypeError):
        record = None
    if isinstance(record, dict):
        flattened = _record_text(record)
        if term.lower() in flattened.lower():
            haystack = flattened
    idx = haystack.lower().find(term.lower())
    if idx < 0:
        return None
    start = max(0, idx - SNIPPET_RADIUS)
    end = min(len(haystack), idx + len(term) + SNIPPET_RADIUS)
    text = haystack[start:end].replace("\n", " ").strip()
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(haystack) else ""
    return f"{prefix}{text}{suffix}"


def _collect_snippets(path: Path, term_lines: dict[str, set[int]]) -> list[Snippet]:
    """打开命中的会话文件，按行号取几段上下文。每个关键词至多一段。"""
    wanted: dict[int, str] = {}
    for term, lines in term_lines.items():
        for lineno in sorted(lines)[:1]:
            wanted.setdefault(lineno, term)
    if not wanted:
        return []
    snippets: list[Snippet] = []
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for lineno, line in enumerate(fh, start=1):
                term = wanted.get(lineno)
                if term is None:
                    continue
                text = _snippet_from_line(line, term)
                if text:
                    snippets.append(Snippet(term=term, text=text))
                if len(snippets) >= MAX_SNIPPETS_PER_SESSION:
                    break
    except OSError as exc:
        logger.debug("snippet read failed for %s: %s", path, exc)
    return snippets


# ── ripgrep ─────────────────────────────────────────────────────────
def _rg_command(
    terms: list[str],
    root: Path,
    *,
    globs: tuple[str, ...] = (RAW_FILENAME, STEPS_FILENAME),
    include_hidden: bool = False,
) -> list[str]:
    cmd = [
        "rg",
        "--null",            # 文件名后跟 NUL，路径里有冒号也不会切错
        "--only-matching",   # 只吐命中的那一小段，NEVER 吐几万字符的整行
        "--fixed-strings",   # 关键词是字面量，里面的 . ( + 不当正则解释
        "--ignore-case",
        "--no-heading",
        "--with-filename",
        "--line-number",
        "--no-messages",
        "--no-config",
        "--no-ignore",
        "--max-count",
        str(RG_MAX_LINES_PER_FILE),
    ]
    if include_hidden:
        cmd.append("--hidden")
    for pattern in globs:
        cmd += ["--glob", pattern]
    for term in terms:
        cmd += ["-e", term]
    cmd.append(str(root))
    return cmd


def _run_rg(
    terms: list[str],
    root: Path,
    *,
    globs: tuple[str, ...] = (RAW_FILENAME, STEPS_FILENAME),
    include_hidden: bool = False,
    timeout_s: float = RG_TIMEOUT_S,
) -> tuple[dict[str, dict[str, set[int]]], bool]:
    """一趟扫完整棵语料树，返回 ``{文件: {关键词: 命中行号集合}}`` 与"是否跑成了"。

    整棵树 4.5 GB 量级，ripgrep 跑一遍两三秒——不必再像从前那样把路径列表分批
    喂进去，让它自己走目录更快也更短。
    """
    per_file: dict[str, dict[str, set[int]]] = {}
    lookup = {t.lower(): t for t in terms}
    try:
        proc = subprocess.run(  # noqa: S603 - 参数全部由本模块构造
            _rg_command(terms, root, globs=globs, include_hidden=include_hidden),
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
            timeout=timeout_s,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("ripgrep invocation failed: %s", exc)
        return per_file, False
    # 0=有命中，1=无命中，都是正常结果；2 才是真出错。
    if proc.returncode not in (0, 1):
        logger.debug("ripgrep exited %s: %s", proc.returncode, proc.stderr[:400])
        return per_file, False

    for raw in proc.stdout.splitlines():
        path, sep, rest = raw.partition("\0")
        if not sep:
            continue
        lineno_text, sep2, matched = rest.partition(":")
        if not sep2 or not lineno_text.isdigit():
            continue
        term = lookup.get(matched.lower())
        if term is None:
            continue
        per_file.setdefault(path, {}).setdefault(term, set()).add(int(lineno_text))
    return per_file, True


# ── 语料 ────────────────────────────────────────────────────────────
def backup_root() -> Path:
    """检索语料的冷归档根：历史 ~/.frago/sessions/ 目录。"""
    return get_session_base_dir()


def native_coreagent_root() -> Path:
    """CoreAgent 原生只读会话目录（~/.frago/coreagent/sessions）。"""
    from frago.session import coreagent_store

    return coreagent_store.sessions_root()


def native_agy_root() -> Path:
    """agy 原生只读会话目录（~/.gemini/antigravity-cli/brain）。"""
    from frago.session import agy_store

    return agy_store.brain_root()


def _split_location(root: Path, path: Path) -> tuple[str, str] | None:
    """把备份里的文件路径拆成 ``(核, 会话 id)``。不是备份布局就返回 None。"""
    try:
        rel = path.relative_to(root)
    except ValueError:
        return None
    if len(rel.parts) != 3:
        return None
    core = _CORE_DIRS.get(rel.parts[0])
    if core is None:
        return None
    return core, rel.parts[1]


def _split_native_coreagent(root: Path, path: Path) -> tuple[str, str] | None:
    """把 CoreAgent 原生路径 ``<root>/<cwd_encoded>/<sid>.jsonl`` 拆成 ``("coreagent", sid)``。"""
    try:
        rel = path.relative_to(root)
    except ValueError:
        return None
    if len(rel.parts) != 2 or path.suffix != ".jsonl":
        return None
    return "coreagent", path.stem


def _split_native_agy(root: Path, path: Path) -> tuple[str, str] | None:
    """把 agy 原生路径 ``<root>/<conv_id>/.system_generated/logs/transcript*.jsonl`` 拆成 ``("agy", conv_id)``。"""
    try:
        rel = path.relative_to(root)
    except ValueError:
        return None
    if (
        len(rel.parts) == 4
        and rel.parts[1] == ".system_generated"
        and rel.parts[2] == "logs"
        and rel.parts[3] in AGY_TRANSCRIPT_FILENAMES
    ):
        return "agy", rel.parts[0]
    return None


def _is_native_file(path: Path) -> bool:
    return path.name not in (RAW_FILENAME, STEPS_FILENAME)


def count_sessions(
    root: Path,
    *,
    coreagent_root: Path | None = None,
    agy_root: Path | None = None,
) -> int:
    """语料里有多少场去重后的会话——报给用户看"这一趟翻了多大的堆"。"""
    seen: set[tuple[str, str]] = set()
    if root.is_dir():
        for core_dir, core_name in _CORE_DIRS.items():
            path = root / core_dir
            if not path.is_dir():
                continue
            try:
                with os.scandir(path) as entries:
                    for entry in entries:
                        if entry.is_dir():
                            seen.add((core_name, entry.name))
            except OSError as exc:
                logger.debug("session count failed for %s: %s", path, exc)

    if coreagent_root is not None and coreagent_root.is_dir():
        try:
            for proj_dir in coreagent_root.iterdir():
                if not proj_dir.is_dir():
                    continue
                for jsonl in proj_dir.glob("*.jsonl"):
                    if jsonl.is_file():
                        seen.add(("coreagent", jsonl.stem))
        except OSError as exc:
            logger.debug("native coreagent session count failed for %s: %s", coreagent_root, exc)

    if agy_root is not None and agy_root.is_dir():
        try:
            with os.scandir(agy_root) as entries:
                for entry in entries:
                    if not entry.is_dir():
                        continue
                    logs_dir = Path(entry.path) / ".system_generated" / "logs"
                    if any((logs_dir / fn).is_file() for fn in AGY_TRANSCRIPT_FILENAMES):
                        seen.add(("agy", entry.name))
        except OSError as exc:
            logger.debug("native agy session count failed for %s: %s", agy_root, exc)

    return len(seen)


# ── 命中会话的元数据 ────────────────────────────────────────────────
def _opencode_titles(session_ids: list[str]) -> dict[str, tuple[str | None, str | None]]:
    """命中的 opencode 会话叫什么、在哪个目录跑的。

    片段本身不带这两样，只有会话库的 ``session`` 表有。这里只为命中的那几场查
    一次，查不到（库不在、或这场已从库里滚掉）就留空，NEVER 因此让检索失败。
    """
    if not session_ids:
        return {}
    try:
        from frago.session.opencode_store import _connect

        conn = _connect()
    except Exception as exc:  # noqa: BLE001 - 元数据可有可无，不该拖垮检索
        logger.debug("opencode metadata lookup failed: %s", exc)
        return {}
    if conn is None:
        return {}
    try:
        placeholders = ",".join("?" * len(session_ids))
        rows = conn.execute(
            f"SELECT id, title, directory FROM session WHERE id IN ({placeholders})",  # noqa: S608
            tuple(session_ids),
        ).fetchall()
    except Exception as exc:  # noqa: BLE001
        logger.debug("opencode metadata query failed: %s", exc)
        return {}
    finally:
        conn.close()
    return {
        str(sid): (
            title if isinstance(title, str) and title else None,
            directory if isinstance(directory, str) and directory else None,
        )
        for sid, title, directory in rows
    }


def _codex_meta(path: Path) -> tuple[str | None, str | None]:
    """命中的 codex 会话叫什么、在哪个目录跑的。

    codex 不给会话存标题，会话清单上显示的是用户开口的第一句，这里取同一句，取法与
    会话清单同一套：优先 ``user_message`` 事件；整场没有这种事件（新版 codex）时退到
    ``response_item`` 里第一条不是环境说明的用户消息。工作目录在首行 ``session_meta``
    里。事件那句与目录都拿到就停；读不出来就留空，NEVER 因此让检索失败。
    """
    from frago.session.adapters.codex_records import is_injected_user_text
    from frago.session.session_index import _one_line

    title: str | None = None
    item_title: str | None = None
    cwd: str | None = None
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    record = json.loads(line)
                except (ValueError, TypeError):
                    continue
                if not isinstance(record, dict):
                    continue
                payload = record.get("payload")
                if not isinstance(payload, dict):
                    continue
                if cwd is None and record.get("type") in ("session_meta", "turn_context"):
                    value = payload.get("cwd")
                    cwd = value if isinstance(value, str) and value else None
                if (
                    title is None
                    and record.get("type") == "event_msg"
                    and payload.get("type") == "user_message"
                ):
                    title = _one_line(payload.get("message"))
                if (
                    item_title is None
                    and record.get("type") == "response_item"
                    and payload.get("type") == "message"
                    and payload.get("role") == "user"
                ):
                    text = _record_text({"payload": {"content": payload.get("content")}})
                    if text.strip() and not is_injected_user_text(text):
                        item_title = _one_line(text)
                if title is not None and cwd is not None:
                    break
    except OSError as exc:
        logger.debug("codex metadata read failed for %s: %s", path, exc)
    return title or item_title, cwd


def _backup_metadata(session_dir: Path) -> tuple[str | None, str | None]:
    """早期加工副本旁边的 ``metadata.json`` 里记的会话名与工作目录。

    只剩加工副本的会话没有原文可翻，但备份当初写下的这份元信息还在（``name`` 是会话
    名，``project_path`` 是工作目录）。``-`` 这类占位名不当标题。读不出来就留空。
    """
    try:
        data = json.loads((session_dir / "metadata.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None, None
    if not isinstance(data, dict):
        return None, None
    name = data.get("name")
    project = data.get("project_path")
    title = name.strip() if isinstance(name, str) and name.strip() not in ("", "-") else None
    cwd = project if isinstance(project, str) and project else None
    return title, cwd


def _agy_titles(session_ids: list[str]) -> dict[str, tuple[str | None, str | None]]:
    """命中的 agy 会话叫什么、在哪个目录跑的。

    agy 的转录里两样都没有——正文只有对话本身，标题与工作目录写在它自己的摘要库里，
    所以与 opencode 那一侧走同一条路：只为命中的那几场读一次库。查不到（库不在、或
    这场已从摘要库里滚掉）就留空，NEVER 因此让检索失败。
    """
    if not session_ids:
        return {}
    from frago.session import agy_store

    wanted = set(session_ids)
    out: dict[str, tuple[str | None, str | None]] = {}
    try:
        for conv in agy_store.list_conversations():
            if conv.conversation_id not in wanted:
                continue
            # 与会话清单同一个退让：模型起的名字优先，没有就用 agy 自己存的那句提要。
            out[conv.conversation_id] = (
                conv.title or conv.preview or None,
                conv.workspace or None,
            )
    except Exception:  # noqa: BLE001 — 读不到库 NEVER 让检索失败
        logger.debug("agy title lookup failed", exc_info=True)
    return out


def _resume_command(core: str, session_id: str) -> str:
    if core == "opencode":
        return f"opencode -s {session_id}"
    if core == "codex":
        return f"codex resume {session_id}"
    if core == "coreagent":
        # 内核自己认这个编号，把先前的回合重放进上下文再接着跑。
        return f"frago-core --resume {session_id}"
    if core == "agy":
        return f"agy --conversation {session_id}"
    return f"claude --resume {session_id}"


# ── 搜索 ────────────────────────────────────────────────────────────
@dataclass
class _Candidate:
    """一场会话在这轮检索里攒下的东西。两代文件的命中合并在这里。"""

    core: str
    session_id: str
    files: dict[Path, dict[str, set[int]]] = field(default_factory=dict)

    @property
    def matched_terms(self) -> list[str]:
        terms: set[str] = set()
        for term_lines in self.files.values():
            terms.update(term_lines)
        return sorted(terms)

    @property
    def hit_lines(self) -> int:
        # 同一会话若同时存在于原生目录和冷归档 raw.jsonl，不因双份副本翻倍计分；
        # 仅保留原生优先的去重集合，steps.jsonl 作为互补世代照常累加。
        native_max = 0
        raw_max = 0
        steps_total = 0
        for path, tl in self.files.items():
            line_count = len({ln for lines in tl.values() for ln in lines})
            if path.name == STEPS_FILENAME:
                steps_total += line_count
            elif path.name == RAW_FILENAME:
                raw_max = max(raw_max, line_count)
            else:
                native_max = max(native_max, line_count)
        return (native_max or raw_max) + steps_total

    @property
    def capped(self) -> bool:
        return any(
            len({ln for lines in tl.values() for ln in lines}) >= RG_MAX_LINES_PER_FILE
            for tl in self.files.values()
        )

    @property
    def primary(self) -> Path:
        """代表这场会话的文件：原生未截断转录优先，其次原生精简版、冷归档原文，最后加工副本。"""
        # agy 原生目录里优先 transcript_full.jsonl（缺失或未命中时退回 transcript.jsonl）
        for path in self.files:
            if path.name == "transcript_full.jsonl":
                return path
        for path in self.files:
            if path.name == "transcript.jsonl":
                return path
        for path in self.files:
            if _is_native_file(path):
                return path
        for path in self.files:
            if path.name == RAW_FILENAME:
                return path
        return next(iter(self.files))


def search_backup(
    terms: list[str],
    *,
    since_ts: float | None = None,
    top: int = 10,
    root: Path | None = None,
    coreagent_root: Path | None = None,
    agy_root: Path | None = None,
    include_native: bool | None = None,
) -> tuple[list[SessionHit], int, list[str]]:
    """在会话冷归档与原生只读目录里搜这批关键词（按 session_id 去重）。

    顺序是**先扫后筛**：ripgrep 扫过活跃搜索根，再只对命中的那几个文件去取时间、
    标题、上下文。当 ``root`` 未显式指定时，自动把 CoreAgent 与 agy 的原生只读目录
    纳入搜索根，同时保留历史 ``~/.frago/sessions/`` 冷归档作为兼容只读源。
    """
    warnings: list[str] = []
    corpus = root or backup_root()
    if include_native is None:
        include_native = root is None or coreagent_root is not None or agy_root is not None

    resolved_coreagent: Path | None = None
    resolved_agy: Path | None = None
    if include_native:
        resolved_coreagent = (
            coreagent_root if coreagent_root is not None else native_coreagent_root()
        )
        resolved_agy = agy_root if agy_root is not None else native_agy_root()

    active_roots = [
        p
        for p in (corpus, resolved_coreagent, resolved_agy)
        if p is not None and p.is_dir()
    ]
    if not active_roots:
        return [], 0, [f"会话备份目录不在：{corpus}"]

    # 语料规模不靠 ripgrep 数，先数出来——缺 ripgrep 时照样报真数，NEVER 报成 0 场。
    scanned = count_sessions(
        corpus,
        coreagent_root=resolved_coreagent,
        agy_root=resolved_agy,
    )
    if shutil.which("rg") is None:
        return [], scanned, [
            "ripgrep (rg) 不在 PATH 上，检索没跑。shell 里 which rg 有输出不等于真装了 "
            "ripgrep——那可能是 shell 函数或别名，frago 起的子进程看不到"
        ]

    # 同一场会话跨原生目录与历史冷归档按 session_id 去重合并（原生文件优先）。
    candidates_by_sid: dict[str, _Candidate] = {}
    any_rg_ok = False

    def _merge_matches(
        per_file: dict[str, dict[str, set[int]]],
        splitter: Any,
        base: Path,
    ) -> None:
        for path_text, term_lines in per_file.items():
            path = Path(path_text)
            split = splitter(base, path)
            if split is None:
                continue
            core, session_id = split
            candidate = candidates_by_sid.get(session_id)
            if candidate is None:
                candidate = _Candidate(core=core, session_id=session_id)
                candidates_by_sid[session_id] = candidate
            candidate.files[path] = term_lines

    if resolved_coreagent is not None and resolved_coreagent.is_dir():
        per_file, ok = _run_rg(terms, resolved_coreagent, globs=("*.jsonl",))
        if ok:
            any_rg_ok = True
            _merge_matches(per_file, _split_native_coreagent, resolved_coreagent)

    if resolved_agy is not None and resolved_agy.is_dir():
        per_file, ok = _run_rg(
            terms,
            resolved_agy,
            globs=AGY_TRANSCRIPT_FILENAMES,
            include_hidden=True,
        )
        if ok:
            any_rg_ok = True
            _merge_matches(per_file, _split_native_agy, resolved_agy)

    if corpus.is_dir():
        per_file, ok = _run_rg(terms, corpus)
        if ok:
            any_rg_ok = True
            _merge_matches(per_file, _split_location, corpus)

    if not any_rg_ok:
        return [], scanned, ["ripgrep 跑失败了，这一趟没有结果"]

    ranked = sorted(
        candidates_by_sid.values(),
        key=lambda c: (len(c.matched_terms), c.hit_lines),
        reverse=True,
    )

    # 时间只对命中的会话取，且要在 top 截断之前算——它是排序的第三优先级，
    # 也是 --days 的依据。当内部记录无时间戳时：若文件含真实对话记录则回退取文件 mtime，
    # 若只是仅含元数据记录的空壳会话则直接静默排除，不产生刷屏告警噪音。
    dated: list[tuple[_Candidate, float]] = []
    for candidate in ranked:
        moment = last_activity_of(candidate.primary)
        if since_ts is not None:
            if moment is None:
                if _has_conversational_record(candidate.primary):
                    try:
                        moment = candidate.primary.stat().st_mtime
                    except OSError:
                        moment = None
                if moment is None or moment < since_ts:
                    continue
            elif moment < since_ts:
                continue
        dated.append((candidate, moment or 0.0))

    dated.sort(key=lambda pair: (len(pair[0].matched_terms), pair[0].hit_lines, pair[1]), reverse=True)
    chosen = dated[:top]

    opencode_meta = _opencode_titles(
        [c.session_id for c, _ in chosen if c.core == "opencode"]
    )
    agy_meta = _agy_titles([c.session_id for c, _ in chosen if c.core == "agy"])

    hits: list[SessionHit] = []
    degraded_count = 0
    for candidate, moment in chosen:
        primary = candidate.primary
        degraded = primary.name == STEPS_FILENAME
        if degraded:
            degraded_count += 1

        title: str | None = None
        cwd: str | None = None
        if candidate.core == "opencode":
            title, cwd = opencode_meta.get(candidate.session_id, (None, None))
        elif candidate.core == "agy":
            title, cwd = agy_meta.get(candidate.session_id, (None, None))
        elif degraded:
            title, cwd = _backup_metadata(primary.parent)
        elif candidate.core == "codex":
            title, cwd = _codex_meta(primary)
        else:
            # 原文副本与 Claude 的转录逐字节相同，标题和工作目录就在记录里。
            data = _scan_file(primary) or {}
            title = data.get("custom_title") or data.get("ai_title") or data.get("slug")
            cwd = data.get("cwd")

        hits.append(
            SessionHit(
                source=candidate.core,
                session_id=candidate.session_id,
                title=title,
                cwd=cwd,
                last_activity=moment,
                matched_terms=candidate.matched_terms,
                hit_lines=candidate.hit_lines,
                location=str(primary),
                resume_command=_resume_command(candidate.core, candidate.session_id),
                capped=candidate.capped,
                degraded=degraded,
                snippets=_collect_snippets(primary, candidate.files[primary]),
            )
        )

    if degraded_count:
        warnings.append(
            f"{degraded_count} 场只剩早期的加工副本（原文已随 Claude 的滚动删除消失），"
            f"工具返回值等内容不在里面——在这几场里搜不到 NEVER 等于那件事没发生过"
        )

    return hits, scanned, warnings


# ── 编排 ────────────────────────────────────────────────────────────
def search_sessions(
    query: str,
    *,
    terms: list[str] | None = None,
    expand: bool = True,
    days: int | None = None,
    top: int = 10,
    agent_type: str | None = None,
    model: str | None = None,
    expand_timeout_s: float = EXPAND_TIMEOUT_S,
    root: Path | None = None,
    coreagent_root: Path | None = None,
    agy_root: Path | None = None,
    include_native: bool | None = None,
) -> SearchResult:
    """一句话 → 关键词 → 扫遍会话语料（原生只读 + 历史冷归档去重）→ 排序。

    ``terms`` 显式给出时跳过模型扩展；``expand=False`` 则直接用原句切词。
    """
    started = time.time()
    corpus = root or backup_root()

    if terms:
        plan = KeywordPlan(_clean_terms(terms), "调用方直接给的关键词", "explicit")
    elif expand:
        plan = expand_query(
            query, agent_type=agent_type, model=model, timeout_s=expand_timeout_s
        )
    else:
        plan = KeywordPlan(literal_terms(query), "未做扩展，按原句切词", "literal")

    if not plan.terms:
        return SearchResult(
            query=query,
            plan=plan,
            hits=[],
            corpus_root=str(corpus),
            scanned_sessions=0,
            duration_ms=int((time.time() - started) * 1000),
            warnings=["没有可用的关键词——原句里全是过短或过于通用的词"],
        )

    since_ts = time.time() - days * 86400 if days else None
    hits, scanned, warnings = search_backup(
        plan.terms,
        since_ts=since_ts,
        top=top,
        root=root,
        coreagent_root=coreagent_root,
        agy_root=agy_root,
        include_native=include_native,
    )

    return SearchResult(
        query=query,
        plan=plan,
        hits=hits,
        corpus_root=str(corpus),
        scanned_sessions=scanned,
        duration_ms=int((time.time() - started) * 1000),
        warnings=warnings,
    )
