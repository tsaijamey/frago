"""codex 会话记录 → 统一记录的翻译层。

数据源是 codex 的 rollout JSONL（见 :mod:`frago.session.codex_store`）。它是
append-only 的一行一条，所以 ``seq`` 直接取**文件物理行序**——与 Claude Code 那侧
同一个口径，NEVER 按时间戳排（并行工具调用落盘时调用与结果本来就会交错）。

## 同一句话在 rollout 里出现两遍，取哪一遍

codex 把一次对话同时记两份：``response_item`` 是发给模型的那份，``event_msg`` 是
给界面看的那份。两份内容并不等价，所以逐类挑，NEVER 两份都收（会话详情里每句话
都出现两次）也 NEVER 随手挑一份：

- **用户发言取 ``event_msg``**。``response_item`` 那份的正文里裹着 codex 自己拼进去
  的 ``<environment_context>``，收它会让每条用户消息都顶着一段环境说明，真正的提问
  被淹没。那一份改归「注入内容」，人想看仍然看得到。
- **整场没有 ``event_msg`` 用户发言时，用户发言改取 ``response_item``**。本机 0.147
  起的一部分会话（0.149 / 0.153 / 0.155 全是）不再写 ``user_message`` 事件，用户原话
  只在 ``response_item`` 里；环境说明在那里是单独一条、以 ``<environment_context>``
  开头。不退到这里取，这类会话在详情里一句用户发言都没有、清单上也没有标题。判据按
  **整场**定而不是逐条定：有事件的会话里两份并存，逐条收会让每句话出现两次。
- **agent 正文取 ``response_item``**。它是模型确实产出过的那条记录；``event_msg``
  的 ``agent_message`` 是界面回显，一轮里可能只在最终相位出现。取前者才不会因为
  某种流程里没有回显而把答案整段丢掉——丢掉的记录在界面上等于没发生过。
- **工具调用与结果只有 ``response_item`` 一种表示**，直接取。

## frago 自己的注入去哪了

frago 经钩子注入的上下文在 rollout 里是 ``role: developer`` 的消息。这里把它翻成
「注入内容」而不是丢掉：会话工作台的价值之一就是让人看见 agent 当时到底被喂了什么。
（归档备份那条路走的是 ``codex_store.record_payloads``，那边不收 developer 消息，
因为那条路服务的是"这场对话说了什么"。两条路目的不同，各取各的。）

分层：核心数据层，NEVER import ``server/`` 或 ``cli/``。
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any

from frago.session import codex_store
from frago.session.adapters.record_cache import RecordListCache
from frago.session.unified_record import RecordKind, ToolFamily, UnifiedRecord
from frago.session.usage_tick import breakdown_from_codex_usage, build_tick

logger = logging.getLogger(__name__)

# codex 的工具名 → 渲染大类。工具名不是封闭集合（MCP 与用户自定义会往里加），
# 所以按大类分支、认不出的一律 ``other``，NEVER 穷举。
_TOOL_FAMILIES: dict[str, ToolFamily] = {
    "bash": "shell",
    "shell": "shell",
    "exec_command": "shell",
    "unified_exec": "shell",
    "write_stdin": "shell",
    "local_shell": "shell",
    "apply_patch": "file-write",
    "read_file": "file-read",
    "view_image": "file-read",
    "update_plan": "todo",
    "web_search": "web",
    "spawn_agent": "agent",
    "request_user_input": "ask",
}

# 纯记账类记录：codex 自己的状态快照与用量统计。它们不是任何人说的话，也不是
# 任何动作，翻进时间线只会把真正的内容挤走。这份名单是**明确列举**的，名单之外
# 认不出的类型仍旧归「未识别的注入内容」而不是静默丢弃。
#
# ``token_count`` 从这份名单里撤了出去（2026-09-16）：它不是"记账噪音"，它正是每一次
# 请求返回后引擎报的那份用量，翻成用量刻度插进流里。
_BOOKKEEPING_EVENTS = frozenset(
    {"agent_message", "turn_diff", "stream_error", "notification"}
)
_BOOKKEEPING_TYPES = frozenset({"world_state", "turn_context", "compacted"})


def tool_family_of(tool_name: str) -> ToolFamily:
    """工具名 → 渲染大类。认不出的一律 ``other``，NEVER 因为没见过的工具名炸。"""
    name = (tool_name or "").strip().lower()
    if name.startswith("mcp__") or name.startswith("mcp."):
        return "mcp"
    return _TOOL_FAMILIES.get(name, "other")


@dataclass
class _Draft:
    """一条待编号的记录。``seq`` 在整场翻完之后统一按物理序补。"""

    id: str
    ts: int
    kind: RecordKind
    group_id: str | None
    payload: dict[str, Any] = field(default_factory=dict)
    raw_available: bool = True
    line: int = 0
    """产出它的那一行在文件里的行号，取原文时按它回查。"""


def _ms(raw: Any) -> int:
    """ISO 时间戳 → 毫秒整数。解不出来时给 0，NEVER 抛。"""
    parsed = codex_store._parse_timestamp(raw)
    if parsed is None:
        return 0
    return int(parsed.timestamp() * 1000)


def _text_of(payload: dict[str, Any]) -> str:
    content = payload.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts = [
        block.get("text")
        for block in content
        if isinstance(block, dict) and isinstance(block.get("text"), str)
    ]
    return "".join(parts)


def _turn_id(payload: dict[str, Any], current: str | None) -> str | None:
    """这条记录属于哪一轮。记录自带的优先，否则沿用当前轮。"""
    passthrough = payload.get("internal_chat_message_metadata_passthrough")
    if isinstance(passthrough, dict):
        turn = passthrough.get("turn_id")
        if isinstance(turn, str) and turn:
            return turn
    turn = payload.get("turn_id")
    if isinstance(turn, str) and turn:
        return turn
    return current


def _str_or_none(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


# codex 拼进 ``response_item`` 用户消息里的非用户内容，都以这几种开头。
_INJECTED_USER_PREFIXES = ("<environment_context>", "<user_instructions>", "# AGENTS.md instructions")


def is_injected_user_text(text: str) -> bool:
    """``response_item`` 里这条用户消息是不是 codex 自己拼进去的环境说明 / 指令。"""
    return text.lstrip().startswith(_INJECTED_USER_PREFIXES)


def has_user_events(lines: list[str]) -> bool:
    """整场会话里有没有 ``event_msg`` 的 ``user_message``。

    有：用户发言取事件那份；没有：退到 ``response_item`` 那份取（见模块说明）。
    """
    for raw in lines:
        if '"user_message"' not in raw:
            continue
        try:
            record = json.loads(raw)
        except (ValueError, TypeError):
            continue
        if not isinstance(record, dict) or record.get("type") != "event_msg":
            continue
        payload = record.get("payload")
        if isinstance(payload, dict) and payload.get("type") == "user_message":
            return True
    return False


def _drafts_for(
    record: dict[str, Any],
    line: int,
    current_turn: str | None,
    *,
    user_from_items: bool = False,
) -> tuple[list[_Draft], str | None]:
    """一条 rollout 记录 → 0~2 条待编号记录，以及翻完之后的当前轮次。

    ``user_from_items`` 为真时，``response_item`` 里不是环境说明的用户消息翻成用户发言
    （整场没有 ``user_message`` 事件时才这样取）。
    """
    outer = record.get("type")
    payload = record.get("payload")
    payload = payload if isinstance(payload, dict) else {}
    inner = payload.get("type")
    ts = _ms(record.get("timestamp"))
    turn = _turn_id(payload, current_turn)
    rid = _str_or_none(payload.get("id")) or f"cx{line}"

    def draft(kind: RecordKind, body: dict[str, Any], **kw: Any) -> list[_Draft]:
        return [
            _Draft(
                id=kw.pop("rid", rid),
                ts=ts,
                kind=kind,
                group_id=kw.pop("group_id", turn),
                payload=body,
                line=line,
                **kw,
            )
        ]

    if outer == "session_meta":
        return (
            draft(
                "session.state",
                {
                    "field": "session",
                    "from": None,
                    "to": _str_or_none(payload.get("session_id")),
                    "source": "codex",
                    "event_type": "session_meta",
                    "cwd": _str_or_none(payload.get("cwd")),
                },
                group_id=None,
            ),
            turn,
        )

    if outer == "event_msg":
        if inner == "task_started":
            turn = _turn_id(payload, None) or current_turn
            return (
                draft(
                    "call.envelope",
                    {"phase": "start", "turn_id": turn, "source": "codex"},
                    rid=f"cx{line}",
                    group_id=turn,
                ),
                turn,
            )
        if inner == "task_complete":
            drafts = draft(
                "call.envelope",
                {
                    "phase": "finish",
                    "turn_id": turn,
                    "source": "codex",
                    "final_message": _str_or_none(payload.get("last_agent_message")),
                },
                rid=f"cx{line}",
            )
            error = payload.get("error")
            if error:
                message = (
                    error.get("message")
                    if isinstance(error, dict)
                    else str(error)
                )
                drafts.append(
                    _Draft(
                        # 同一行拆两条记录，编号必须分开，否则按编号去重会吃掉一条。
                        id=f"cx{line}:error",
                        ts=ts,
                        kind="error",
                        group_id=turn,
                        # 报错只留三个字段，原文入口恒不可用。
                        payload={
                            "scope": "api",
                            "code": "task_complete",
                            "message": message
                            if isinstance(message, str)
                            else json.dumps(error, ensure_ascii=False),
                        },
                        raw_available=False,
                        line=line,
                    )
                )
            return drafts, turn
        if inner == "user_message":
            text = payload.get("message")
            if not isinstance(text, str) or not text.strip():
                return [], turn
            return (
                draft(
                    "user.say",
                    {
                        "text": text,
                        # codex 不记输入来源。留空，NEVER 默认成「人手打的」——那会把
                        # 机器发起的当成人发起的，是错误信息而不是信息缺失。
                        "input_mode": None,
                        "agent": None,
                    },
                    rid=f"cx{line}",
                    # 用户输入类不设分组键。
                    group_id=None,
                ),
                turn,
            )
        if inner == "error":
            return (
                [
                    _Draft(
                        id=f"cx{line}",
                        ts=ts,
                        kind="error",
                        group_id=turn,
                        payload={
                            "scope": "engine",
                            "code": "event_error",
                            "message": str(payload.get("message") or ""),
                        },
                        raw_available=False,
                        line=line,
                    )
                ],
                turn,
            )
        if inner == "token_count":
            tick = _usage_payload(payload)
            if tick is None:
                return [], turn
            return draft("usage.tick", tick, rid=f"cx{line}", group_id=None), turn
        if inner in _BOOKKEEPING_EVENTS:
            return [], turn
        return _unrecognized(record, payload, line, ts, turn), turn

    if outer in _BOOKKEEPING_TYPES:
        return [], turn

    if outer != "response_item":
        return _unrecognized(record, payload, line, ts, turn), turn

    if inner == "message":
        role = payload.get("role")
        text = _text_of(payload)
        if role == "assistant":
            if not text.strip():
                return [], turn
            return draft("agent.say", {"text": text, "model": None, "provider": None}), turn
        if role == "developer":
            return (
                draft(
                    "context.inject",
                    {
                        "channel": "developer",
                        "label": "developer 消息（含 frago 钩子注入）",
                        "body": text,
                        "source": "codex",
                        "unrecognized": False,
                    },
                ),
                turn,
            )
        if user_from_items and text.strip() and not is_injected_user_text(text):
            return (
                draft(
                    "user.say",
                    {"text": text, "input_mode": None, "agent": None},
                    rid=f"cx{line}",
                    group_id=None,
                ),
                turn,
            )
        # role == "user"：模型侧那份，裹着 environment_context。归注入内容。
        return (
            draft(
                "context.inject",
                {
                    "channel": "environment",
                    "label": "发给模型的用户消息（含环境说明）",
                    "body": text,
                    "source": "codex",
                    "unrecognized": False,
                },
            ),
            turn,
        )

    if inner == "reasoning":
        content = payload.get("content")
        parts = [
            block.get("text")
            for block in (content if isinstance(content, list) else [])
            if isinstance(block, dict) and isinstance(block.get("text"), str)
        ]
        text = "".join(parts)
        if not text.strip():
            return [], turn
        return draft("agent.think", {"text": text, "model": None, "provider": None}), turn

    if inner == "function_call":
        name = str(payload.get("name") or "")
        call_id = _str_or_none(payload.get("call_id")) or rid
        return (
            draft(
                "tool.call",
                {
                    "call_id": call_id,
                    "tool_name": name,
                    "tool_family": tool_family_of(name),
                    "args": codex_store._decode_arguments(payload.get("arguments")),
                    "title": None,
                },
            ),
            turn,
        )

    if inner == "custom_tool_call":
        # 新版 codex 把「改文件」记成这一类：工具名在 `name` 上，正文（那一份补丁）在
        # `input` 上。它与下面的 function_call 是同一件事的两种记法，只是带的字段不同。
        #
        # **认不出它，codex 的每一次文件改动在流里都会退化成一条空的「未识别注入」**
        # （2026-10-10 修）：中间那一栏看不见它改了什么，右边「文件」那一档也是空的。
        name = str(payload.get("name") or "")
        call_id = _str_or_none(payload.get("call_id")) or rid
        patch = payload.get("input")
        return (
            draft(
                "tool.call",
                {
                    "call_id": call_id,
                    "tool_name": name,
                    "tool_family": tool_family_of(name),
                    # 补丁是一整段文本，不是一个字段一个值的参数字典。原样装在 `input`
                    # 上（与引擎自己的字段同名），读它的那一层照 `*** … File:` 那几行取路径。
                    "args": {"input": patch} if isinstance(patch, str) else {},
                    "title": None,
                },
            ),
            turn,
        )

    if inner == "custom_tool_call_output":
        call_id = _str_or_none(payload.get("call_id")) or rid
        output = codex_store.extract_tool_output_text(payload.get("output"))
        return (
            draft(
                "tool.result",
                {
                    "call_id": call_id,
                    "tool_name": None,
                    "tool_family": "other",
                    "status": _custom_output_status(output, payload),
                    "body": output,
                    "truncation": "none",
                    "truncation_ref": None,
                },
            ),
            turn,
        )

    if inner == "function_call_output":
        call_id = _str_or_none(payload.get("call_id")) or rid
        output = codex_store.extract_tool_output_text(payload.get("output"))
        return (
            draft(
                "tool.result",
                {
                    "call_id": call_id,
                    "tool_name": None,
                    "tool_family": "other",
                    "status": "error" if codex_store.is_tool_output_error(payload, output) else "ok",
                    "body": output,
                    "truncation": "none",
                    "truncation_ref": None,
                },
            ),
            turn,
        )

    return _unrecognized(record, payload, line, ts, turn), turn


def _custom_output_status(output: Any, payload: dict[str, Any] | None = None) -> str:
    """这一类回执的成败（与 ``codex_store.is_tool_output_error`` 共用同一口径）。

    显式失败信号（``success=False``、非零 ``Exit code``、``apply_patch verification failed``、
    ``aborted by user`` 等）判 ``"error"``；避免把新版 Codex ``exec`` 正常输出或空输出一律标错。
    """
    text = output if isinstance(output, str) else codex_store.extract_tool_output_text(output)
    return "error" if codex_store.is_tool_output_error(payload, text) else "ok"


def _usage_payload(payload: dict[str, Any]) -> dict[str, Any] | None:
    """codex 的 ``token_count`` → 用量刻度的载荷。报不出数时返回 None。

    **两个数都照抄引擎自己报的**：``last_token_usage`` 是这一次请求烧的，
    ``total_token_usage`` 是这场会话到此为止的累计，codex 已经替我们加好了。同一份原始
    记录里一个照抄一个另算，对不上的时候没人解释得清。

    上下文水位取 ``last_token_usage.input_tokens``——那是这一次真正送进模型的提示词大小
    （codex 的 ``cached_input_tokens`` 是它的一部分，不另加）。窗口上限引擎也报，一并
    带上，界面因此能把水位说成百分比。
    """
    info = payload.get("info")
    if not isinstance(info, dict):
        return None
    last = info.get("last_token_usage")
    total = info.get("total_token_usage")
    if not isinstance(last, dict) or not isinstance(total, dict):
        return None

    def n(source: dict[str, Any], key: str) -> int:
        value = source.get(key)
        return int(value) if isinstance(value, int | float) else 0

    # 分项摆的是**这一次**的明细，它要解释的是本轮那个数，不是累计。换算走
    # :func:`frago.session.usage_tick.breakdown_from_codex_usage`，与用量月历同一套。
    breakdown = breakdown_from_codex_usage(last)
    window = info.get("model_context_window")
    model = info.get("model") or payload.get("model")
    return build_tick(
        breakdown,
        turn_tokens=n(last, "total_tokens"),
        total_tokens=n(total, "total_tokens"),
        context_tokens=n(last, "input_tokens"),
        context_window=int(window) if isinstance(window, int | float) and window else None,
        model=str(model) if isinstance(model, str) and model.strip() else None,
    )


def _unrecognized(
    record: dict[str, Any],
    payload: dict[str, Any],
    line: int,
    ts: int,
    turn: str | None,
) -> list[_Draft]:
    """认不出的记录类型：归注入内容并标记未识别。

    NEVER 静默丢弃——丢掉的记录在界面上等于没发生过，人会以为这段时间什么都没发生。
    """
    return [
        _Draft(
            id=f"cx{line}",
            ts=ts,
            kind="context.inject",
            group_id=turn,
            payload={
                "channel": "unknown",
                "label": str(record.get("type") or ""),
                "body": "",
                "record_type": record.get("type"),
                "payload_type": payload.get("type"),
                "payload_keys": sorted(str(k) for k in payload),
                "unrecognized": True,
            },
            line=line,
        )
    ]


def _raw_lines(session_id: str) -> list[str]:
    """整场会话的原始行。定位不到 / 读不动时空列表，NEVER 抛。"""
    path = codex_store.find_rollout(session_id)
    if path is None:
        return []
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        logger.debug("codex rollout read failed for %s: %s", session_id, exc)
        return []


_record_cache: RecordListCache[UnifiedRecord] = RecordListCache(name="codex_records")


def clear_cache() -> None:
    """清空 codex 会话记录热缓存。"""
    _record_cache.clear()


def _session_fingerprint(session_id: str) -> tuple[str, int, int] | None:
    """取 codex rollout 文件的 ``(path, st_size, st_mtime_ns)`` 指纹；找不到时返回 ``None``。"""
    try:
        path = codex_store.find_rollout(session_id)
    except Exception:
        return None
    if path is None:
        return None
    try:
        st = path.stat()
    except OSError:
        return None
    return (str(path), st.st_size, st.st_mtime_ns)


def translate_session(session_id: str) -> list[UnifiedRecord]:
    """整场会话翻成统一记录，``seq`` 按物理行序从 0 递增。"""
    fp = _session_fingerprint(session_id)
    if fp is not None:
        cached = _record_cache.get(session_id, fp)
        if cached is not None:
            return cached
    drafts: list[_Draft] = []
    turn: str | None = None
    last_total: Any = None
    lines = _raw_lines(session_id)
    user_from_items = not has_user_events(lines)
    for line, raw in enumerate(lines):
        raw = raw.strip()
        if not raw:
            continue
        try:
            record = json.loads(raw)
        except (ValueError, TypeError):
            continue
        if not isinstance(record, dict):
            continue
        produced, turn = _drafts_for(record, line, turn, user_from_items=user_from_items)
        for produced_draft in produced:
            # 累计一个字没动的用量刻度不插。codex 在一轮里会把同一份统计重报几次（限流
            # 信息变了也重报），照单全收会在流里连着摆几道一模一样的刻度，人会以为那几
            # 次调用各烧了一份钱。
            if produced_draft.kind == "usage.tick":
                total = produced_draft.payload.get("total_tokens")
                if total == last_total:
                    continue
                last_total = total
            drafts.append(produced_draft)
    records = [
        UnifiedRecord(
            id=draft.id,
            session_id=session_id,
            group_id=draft.group_id,
            seq=index,
            ts=draft.ts,
            kind=draft.kind,
            agent_path=[],
            payload=draft.payload,
            raw_available=draft.raw_available,
        )
        for index, draft in enumerate(drafts)
    ]
    if fp is not None:
        _record_cache.put(session_id, fp, records)
    return records


class CodexRecordAdapter:
    """codex 那一家的记录翻译层（``adapters`` 注册表按家族取它）。"""

    def to_unified(
        self, session_id: str, after: int, limit: int, tail: bool = False
    ) -> list[UnifiedRecord]:
        records = translate_session(session_id)
        if tail:
            return records[-limit:] if limit < len(records) else records
        start = max(after, 0)
        return records[start : start + limit]

    def read_raw(self, session_id: str, record_id: str) -> dict[str, Any] | None:
        """取单条记录的原文。取不到返回 None，NEVER 抛。

        报错类记录恒不给原文（``raw_available`` 为 False，服务层也会再拦一道）。
        """
        lines = _raw_lines(session_id)
        user_from_items = not has_user_events(lines)
        turn: str | None = None
        for line, raw in enumerate(lines):
            raw = raw.strip()
            if not raw:
                continue
            try:
                record = json.loads(raw)
            except (ValueError, TypeError):
                continue
            if not isinstance(record, dict):
                continue
            produced, turn = _drafts_for(record, line, turn, user_from_items=user_from_items)
            for draft in produced:
                if draft.id != record_id:
                    continue
                if not draft.raw_available:
                    return None
                return record
        return None
