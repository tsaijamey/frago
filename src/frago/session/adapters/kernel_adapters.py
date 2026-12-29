"""五内核统一会话适配器契约与注册表。

收口各内核在会话文件定位（locate_transcript）、统一记录解析（read_unified_records）
与轮次完工探针（probe_turn_completion）三大正交切面的能力，杜绝业务调用方出现
末端 if/else 特判。

涵盖内核：
- claude-code / claude
- coreagent
- agy
- codex
- opencode (显式声明非文件流，基于 SQLite 存储)
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import sqlite3
import time
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from frago.session.unified_record import UnifiedRecord
from frago.session.usage_tick import infer_context_window

logger = logging.getLogger(__name__)

__all__ = [
    "KERNEL_SESSION_REGISTRY",
    "AgySessionAdapter",
    "ClaudeCodeSessionAdapter",
    "CodexSessionAdapter",
    "ContextWatermarkSnapshot",
    "CoreAgentSessionAdapter",
    "HarnessIdleVerdict",
    "KernelSessionAdapter",
    "KernelSessionAdapterNotRegistered",
    "OpencodeSessionAdapter",
    "TurnCompletionVerdict",
    "get_kernel_session_adapter",
    "list_kernel_session_adapters",
    "probe_context_watermark",
    "register_kernel_session_adapter",
]


class KernelSessionAdapterNotRegistered(LookupError):
    """请求的内核家族尚未注册对应会话适配器。"""


@dataclass(frozen=True)
class HarnessIdleVerdict:
    """物理承载空闲探针裁决结果。"""

    is_busy: bool
    is_terminal_idle: bool
    awaiting_input: bool = False
    has_running_subshells: bool = False
    detail: str = ""


@dataclass(frozen=True)
class TurnCompletionVerdict:
    """轮次完工判定裁决结果。

    - ``done=True, unknown=False``：转录明确记录最新轮次已收尾；
    - ``done=False, unknown=False``：转录明确记录最新轮次仍在进行中；
    - ``done=False, unknown=True``：转录文件缺失、为空或未包含可定位的用户输入记录，无法仅凭转录裁决。
    """

    done: bool
    stop_reason: str | None = None
    final_text: str = ""
    unknown: bool = False
    turn_id: str | None = None
    error: str | None = None
    pending_bg_tasks: bool = False
    canceled: bool = False
    turn_outcome: str = "running"
    stale_bg_converged: bool = False
    tool_decision_cards: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class ContextWatermarkSnapshot:
    """五内核统一只读上下文水位快照（严格复用 ``frago.session.usage_tick`` 唯一换算口径）。

    - 未知模型且无显式窗口、或转录缺失用量时：``context_window=None, context_ratio=None, degraded=True``；
    - 严禁除零，严禁使用硬编码假窗口伪造比例。
    """

    user_turns: int = 0
    assistant_steps: int = 0
    tool_calls: int = 0
    context_tokens: int = 0
    context_window: int | None = None
    context_ratio: float | None = None
    transcript_bytes: int = 0
    model: str | None = None
    degraded: bool = False


def _empty_degraded_watermark(transcript_bytes: int = 0) -> ContextWatermarkSnapshot:
    return ContextWatermarkSnapshot(
        user_turns=0,
        assistant_steps=0,
        tool_calls=0,
        context_tokens=0,
        context_window=None,
        context_ratio=None,
        transcript_bytes=max(0, int(transcript_bytes)),
        model=None,
        degraded=True,
    )


def _snapshot_from_unified_records(
    records: Sequence[UnifiedRecord],
    *,
    transcript_bytes: int = 0,
    assistant_steps_override: int | None = None,
    fallback_model: str | None = None,
) -> ContextWatermarkSnapshot:
    """Aggregate a unified record stream into `ContextWatermarkSnapshot` using `usage_tick` rules."""
    user_turns = 0
    tool_calls = 0
    usage_ticks: list[dict[str, Any]] = []
    finish_envelopes = 0
    distinct_step_keys: set[str] = set()
    detected_model: str | None = None

    for rec in records:
        kind = rec.kind
        if kind == "user.say":
            user_turns += 1
        elif kind == "tool.call":
            tool_calls += 1
        elif kind == "usage.tick":
            usage_ticks.append(rec.payload)
        elif kind == "call.envelope" and rec.payload.get("phase") == "finish":
            finish_envelopes += 1
        if kind in ("agent.say", "agent.think", "tool.call"):
            step_key = rec.id.split(":", 1)[0] if rec.id else (rec.group_id or "")
            if step_key:
                distinct_step_keys.add(step_key)
        raw_m = rec.payload.get("model")
        if isinstance(raw_m, str) and raw_m.strip():
            detected_model = raw_m.strip()
        elif kind == "session.state" and rec.payload.get("field") == "model":
            to_m = rec.payload.get("to")
            if isinstance(to_m, str) and to_m.strip():
                detected_model = to_m.strip()

    if assistant_steps_override is not None:
        assistant_steps = max(0, int(assistant_steps_override))
    elif finish_envelopes > 0:
        assistant_steps = finish_envelopes
    elif usage_ticks:
        assistant_steps = len(usage_ticks)
    else:
        assistant_steps = len(distinct_step_keys)

    if not usage_ticks:
        return ContextWatermarkSnapshot(
            user_turns=user_turns,
            assistant_steps=assistant_steps,
            tool_calls=tool_calls,
            context_tokens=0,
            context_window=None,
            context_ratio=None,
            transcript_bytes=max(0, int(transcript_bytes)),
            model=detected_model or fallback_model,
            degraded=True,
        )

    last_tick = usage_ticks[-1]
    raw_tick_model = last_tick.get("model")
    tick_model = (
        raw_tick_model.strip()
        if isinstance(raw_tick_model, str) and raw_tick_model.strip()
        else None
    )
    model = tick_model or detected_model or fallback_model

    raw_ctx = last_tick.get("context_tokens")
    if isinstance(raw_ctx, int | float) and not isinstance(raw_ctx, bool) and raw_ctx >= 0:
        context_tokens = int(raw_ctx)
    else:
        context_tokens = 0

    raw_win = last_tick.get("context_window")
    explicit_win = (
        raw_win
        if isinstance(raw_win, int | float) and not isinstance(raw_win, bool) and raw_win > 0
        else None
    )
    context_window = infer_context_window(model, explicit_win)
    if context_window is not None and context_window > 0:
        context_ratio: float | None = context_tokens / context_window
        degraded = False
    else:
        context_window = None
        context_ratio = None
        degraded = True

    return ContextWatermarkSnapshot(
        user_turns=user_turns,
        assistant_steps=assistant_steps,
        tool_calls=tool_calls,
        context_tokens=context_tokens,
        context_window=context_window,
        context_ratio=context_ratio,
        transcript_bytes=max(0, int(transcript_bytes)),
        model=model,
        degraded=degraded,
    )


def _file_size_safe(path: Path) -> int:
    try:
        return max(0, int(path.stat().st_size))
    except OSError:
        return 0


def _probe_claude_like_watermark(target: Path | None) -> ContextWatermarkSnapshot:
    if target is None or not target.is_file():
        return _empty_degraded_watermark()
    from frago.session.adapters.claude_code_records import to_unified

    tx_bytes = _file_size_safe(target)
    records = to_unified(target)
    seen_assistant_ids: set[str] = set()
    fallback_assistant_lines = 0
    with contextlib.suppress(OSError), target.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except (ValueError, TypeError):
                continue
            if not isinstance(row, dict) or row.get("type") != "assistant":
                continue
            msg = row.get("message")
            dedup = (
                (msg.get("id") if isinstance(msg, dict) else None)
                or row.get("requestId")
                or row.get("uuid")
            )
            if dedup:
                seen_assistant_ids.add(str(dedup))
            else:
                fallback_assistant_lines += 1
    assistant_steps = len(seen_assistant_ids) + fallback_assistant_lines
    return _snapshot_from_unified_records(
        records,
        transcript_bytes=tx_bytes,
        assistant_steps_override=assistant_steps if assistant_steps > 0 else None,
    )


def _probe_agy_watermark(
    session_id: str,
    target: Path | None,
    *,
    allow_session_model_lookup: bool,
) -> ContextWatermarkSnapshot:
    if target is None or not target.is_file():
        return _empty_degraded_watermark()
    from frago.session import agy_store
    from frago.session.adapters import agy_records

    tx_bytes = _file_size_safe(target)
    pending: dict[str, list[str]] = {}
    usage = agy_records._Usage()
    turn: str | None = None
    drafts: list[Any] = []
    planner_steps = 0
    fallback_model: str | None = None
    fallback_loaded = not allow_session_model_lookup

    try:
        raw_lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return _empty_degraded_watermark(tx_bytes)

    for line_no, raw in enumerate(raw_lines):
        raw = raw.strip()
        if not raw:
            continue
        try:
            record = json.loads(raw)
        except (ValueError, TypeError):
            continue
        if not isinstance(record, dict):
            continue
        if record.get("type") == agy_store.RECORD_PLANNER:
            planner_steps += 1
            raw_model = record.get("model")
            if not (isinstance(raw_model, str) and raw_model.strip()) and not fallback_loaded:
                fallback_model = agy_store.session_model(session_id)
                fallback_loaded = True
        produced, turn = agy_records._drafts_for(
            record, line_no, turn, pending, usage, fallback_model
        )
        drafts.extend(produced)

    records = [
        UnifiedRecord(
            id=d.id,
            session_id=session_id,
            group_id=d.group_id,
            seq=idx,
            ts=d.ts,
            kind=d.kind,
            agent_path=[],
            payload=d.payload,
            raw_available=d.raw_available,
        )
        for idx, d in enumerate(drafts)
    ]
    return _snapshot_from_unified_records(
        records,
        transcript_bytes=tx_bytes,
        assistant_steps_override=planner_steps,
        fallback_model=fallback_model,
    )


def _probe_codex_watermark(session_id: str, target: Path | None) -> ContextWatermarkSnapshot:
    if target is None or not target.is_file():
        return _empty_degraded_watermark()
    from frago.session.adapters import codex_records

    tx_bytes = _file_size_safe(target)
    try:
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return _empty_degraded_watermark(tx_bytes)

    user_from_items = not codex_records.has_user_events(lines)
    drafts: list[Any] = []
    turn: str | None = None
    last_total: Any = None
    fallback_model: str | None = None
    token_count_steps = 0

    for line_no, raw in enumerate(lines):
        raw = raw.strip()
        if not raw:
            continue
        try:
            record = json.loads(raw)
        except (ValueError, TypeError):
            continue
        if not isinstance(record, dict):
            continue
        outer = record.get("type")
        payload = record.get("payload")
        if outer == "turn_context" and isinstance(payload, dict):
            raw_m = payload.get("model")
            if isinstance(raw_m, str) and raw_m.strip():
                fallback_model = raw_m.strip()
        produced, turn = codex_records._drafts_for(
            record, line_no, turn, user_from_items=user_from_items
        )
        for d in produced:
            if d.kind == "usage.tick":
                total = d.payload.get("total_tokens")
                if total == last_total:
                    continue
                last_total = total
                token_count_steps += 1
            drafts.append(d)

    records = [
        UnifiedRecord(
            id=d.id,
            session_id=session_id,
            group_id=d.group_id,
            seq=idx,
            ts=d.ts,
            kind=d.kind,
            agent_path=[],
            payload=d.payload,
            raw_available=d.raw_available,
        )
        for idx, d in enumerate(drafts)
    ]
    return _snapshot_from_unified_records(
        records,
        transcript_bytes=tx_bytes,
        assistant_steps_override=token_count_steps if token_count_steps > 0 else None,
        fallback_model=fallback_model,
    )


def _probe_opencode_watermark_from_db(
    session_id: str,
    db_file: Path,
) -> ContextWatermarkSnapshot:
    if not db_file.is_file():
        return _empty_degraded_watermark()
    from frago.session.adapters import opencode_records

    conn: sqlite3.Connection | None = None
    tx_bytes = 0
    envelopes: list[Any] = []
    parts_by_message: dict[str, list[dict[str, Any]]] = defaultdict(list)
    step_finishes = 0
    try:
        conn = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True)
        msg_rows = conn.execute(
            "SELECT id, time_created, data FROM message "
            "WHERE session_id = ? ORDER BY time_created ASC, id ASC",
            (session_id,),
        ).fetchall()
        msg_roles: dict[str, str] = {}
        for msg_id, time_created, raw_data in msg_rows:
            if isinstance(raw_data, str):
                tx_bytes += len(raw_data.encode("utf-8"))
                try:
                    data = json.loads(raw_data)
                except (ValueError, TypeError):
                    data = {}
            elif isinstance(raw_data, dict):
                data = raw_data
            else:
                data = {}
            if not isinstance(data, dict):
                data = {}
            role = str(data.get("role") or "assistant")
            msg_roles[str(msg_id)] = role
            time_block = data.get("time") if isinstance(data.get("time"), dict) else {}
            envelopes.append(
                opencode_records._Envelope(
                    message_id=str(msg_id),
                    role=role,
                    time_created=int(time_created or 0),
                    time_completed=(
                        int(time_block["completed"])
                        if isinstance(time_block.get("completed"), int | float)
                        else None
                    ),
                    error=data.get("error") if isinstance(data.get("error"), dict) else None,
                    model_id=(
                        str(data["modelID"]).strip()
                        if isinstance(data.get("modelID"), str) and data["modelID"].strip()
                        else None
                    ),
                    provider_id=(
                        str(data["providerID"]).strip()
                        if isinstance(data.get("providerID"), str) and data["providerID"].strip()
                        else None
                    ),
                    agent=(
                        str(data["agent"]).strip()
                        if isinstance(data.get("agent"), str) and data["agent"].strip()
                        else None
                    ),
                    synthetic=False,
                )
            )
        part_rows = conn.execute(
            "SELECT id, message_id, time_created, time_updated, data FROM part "
            "WHERE session_id = ? ORDER BY time_created ASC, id ASC",
            (session_id,),
        ).fetchall()
        for part_id, msg_id, created, updated, raw_part in part_rows:
            if isinstance(raw_part, str):
                tx_bytes += len(raw_part.encode("utf-8"))
                try:
                    part = json.loads(raw_part)
                except (ValueError, TypeError):
                    continue
            elif isinstance(raw_part, dict):
                part = raw_part
            else:
                continue
            if not isinstance(part, dict):
                continue
            if part.get("type") == "step-finish":
                step_finishes += 1
            created_int = int(created) if isinstance(created, int | float) else 0
            updated_int = int(updated) if isinstance(updated, int | float) else created_int
            parts_by_message[str(msg_id)].append(
                {
                    "part": part,
                    "role": msg_roles.get(str(msg_id), "assistant"),
                    "message_id": str(msg_id),
                    "time_created": created_int,
                    "time_updated": updated_int,
                    "part_id": str(part_id),
                }
            )
    except sqlite3.Error:
        return _empty_degraded_watermark()
    finally:
        if conn is not None:
            conn.close()

    if not envelopes and not parts_by_message:
        return _empty_degraded_watermark(tx_bytes)

    drafts: list[Any] = []
    for env in envelopes:
        parts = parts_by_message.get(env.message_id, [])
        counts = opencode_records._step_counts(parts)
        for item in parts:
            drafts.extend(opencode_records._part_drafts(item, env, counts))
        err_draft = opencode_records._envelope_error_draft(env, parts)
        if err_draft is not None:
            drafts.append(err_draft)
    model_by_msg = {e.message_id: e.model_id for e in envelopes if e.model_id}
    drafts = opencode_records._with_usage_ticks(drafts, model_by_msg=model_by_msg)
    records = [
        UnifiedRecord(
            id=d.id,
            session_id=session_id,
            group_id=d.group_id,
            seq=idx,
            ts=d.ts,
            kind=d.kind,
            agent_path=[],
            payload=d.payload,
            raw_available=d.raw_available,
        )
        for idx, d in enumerate(drafts)
    ]
    return _snapshot_from_unified_records(
        records,
        transcript_bytes=tx_bytes,
        assistant_steps_override=step_finishes if step_finishes > 0 else None,
        fallback_model=next((e.model_id for e in reversed(envelopes) if e.model_id), None),
    )


def _opencode_session_bytes(session_id: str) -> int:
    from frago.session import opencode_store

    total = 0
    conn = None
    with contextlib.suppress(Exception):
        conn = opencode_store._connect()
        if conn is None:
            return 0
        for tbl in ("message", "part"):
            row = conn.execute(
                f"SELECT COALESCE(SUM(LENGTH(CAST(data AS BLOB))), 0) FROM {tbl} WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if row is not None and row[0]:
                total += int(row[0])
    if conn is not None:
        with contextlib.suppress(Exception):
            conn.close()
    return max(0, total)


@runtime_checkable
class KernelSessionAdapter(Protocol):
    """五内核统一会话适配器协议契约。"""

    @property
    def family(self) -> str:
        """适配器所属内核家族标识。"""
        ...

    @property
    def supports_file_stream(self) -> bool:
        """是否支持单文件转录流监听（True 支持文件流，False 如 opencode SQLite 存储）。"""
        ...

    def locate_transcript(self, session_id: str) -> Path | None:
        """定位会话原始转录文件路径。若无单文件转录或不存在则返回 None，NEVER 抛异常。"""
        ...

    def read_unified_records(
        self, session_id: str, path: Path | None = None
    ) -> list[UnifiedRecord]:
        """将原始记录转换为统一记录列表。"""
        ...

    def probe_turn_completion(
        self, session_id: str, path: Path | None = None
    ) -> TurnCompletionVerdict:
        """探针检测最新轮次是否已完成（交还给人）及结束原因。"""
        ...

    def probe_context_watermark(
        self, session_id: str, path: Path | None = None
    ) -> ContextWatermarkSnapshot:
        """探针读取会话真实上下文水位与有效执行步数（复用 `frago.session.usage_tick`）。"""
        ...

    def probe_harness_idle(
        self, session_id: str, pane_text: str = "", pane_ansi: str = ""
    ) -> HarnessIdleVerdict:
        """探针检测物理承载窗格/进程是否空闲或忙碌。"""
        ...

    def safe_terminate_command(
        self, session_id: str, is_borrowed: bool = False
    ) -> list[str] | None:
        """返回安全终止该承载的命令/按键序列。borrowed 模式只退出回 shell，owned 模式返回 None 由底层销毁。"""
        ...


_CLAUDE_PROMPT_BOX_RULE_RE = re.compile(r"^\s*─{5,}\s*$")
_CLAUDE_PROMPT_LINE_RE = re.compile(r"^\s*│?\s*[>❯](?:\s|$)")
_CLAUDE_DONE_SUMMARY_RE = re.compile(
    r"^\s*[✻✽✶✢✳✺✷✸✹]\s+.*\bfor\s+\d+(?:\.\d+)?[ms]?\b"
)


def _claude_control_tail(target_text: str) -> str:
    """截取 Claude Code 终端窗格底部的活跃控制区（规避历史回复/工具输出中的关键字误判）。"""
    lines = [ln for ln in target_text.splitlines() if ln.strip()]
    if not lines:
        return ""

    search_floor = max(0, len(lines) - 10)
    border_idx: int | None = None
    for idx in range(len(lines) - 1, search_floor - 1, -1):
        if _CLAUDE_PROMPT_LINE_RE.match(lines[idx]):
            for up in range(idx - 1, max(-1, idx - 3), -1):
                if _CLAUDE_PROMPT_BOX_RULE_RE.match(lines[up]):
                    border_idx = up
                    break
            break

    if border_idx is not None:
        if (
            border_idx > 0
            and _CLAUDE_DONE_SUMMARY_RE.match(lines[border_idx - 1])
            and "…" not in lines[border_idx - 1]
            and "(" not in lines[border_idx - 1]
        ):
            return "\n".join(lines[border_idx:])
        return "\n".join(lines[max(0, border_idx - 2) :])

    return "\n".join(lines[-8:])


class ClaudeCodeSessionAdapter:
    """Claude Code 内核会话适配器。"""

    family: str = "claude-code"
    supports_file_stream: bool = True

    def locate_transcript(self, session_id: str) -> Path | None:
        import contextlib

        from frago.session import transcript_completion

        if hasattr(transcript_completion, "locate_transcript"):
            with contextlib.suppress(Exception):
                p = transcript_completion.locate_transcript(session_id)
                if p is not None:
                    return Path(p)

        from frago.session.adapters import claude_code_records

        return claude_code_records.find_session_file(session_id)

    def read_unified_records(
        self, session_id: str, path: Path | None = None
    ) -> list[UnifiedRecord]:
        target = path or self.locate_transcript(session_id)
        if target is None or not target.exists():
            return []
        from frago.session.adapters.claude_code_records import to_unified

        return to_unified(target)

    def probe_turn_completion(
        self, session_id: str, path: Path | None = None
    ) -> TurnCompletionVerdict:
        target = path or self.locate_transcript(session_id)
        if target is None or not target.exists():
            return TurnCompletionVerdict(done=False, stop_reason=None, unknown=True)
        from frago.session.transcript_completion import evaluate_file

        verdict = evaluate_file(target)
        if verdict is None:
            return TurnCompletionVerdict(done=False, stop_reason=None, unknown=True)
        return TurnCompletionVerdict(
            done=bool(verdict.done),
            stop_reason=verdict.stop_reason,
            final_text=verdict.final_text or "",
            unknown=False,
            tool_decision_cards=tuple(getattr(verdict, "tool_decision_cards", ()) or ()),
        )

    def probe_context_watermark(
        self, session_id: str, path: Path | None = None
    ) -> ContextWatermarkSnapshot:
        target = path or self.locate_transcript(session_id)
        return _probe_claude_like_watermark(target)

    def probe_harness_idle(
        self, session_id: str, pane_text: str = "", pane_ansi: str = ""  # noqa: ARG002
    ) -> HarnessIdleVerdict:
        target_text = pane_text or pane_ansi
        plain_text = _ANSI_ESCAPE_RE.sub("", target_text) if target_text else ""
        if not plain_text.strip():
            # 空屏保守判非空闲（遵守「判不出忙宁可当忙」，严禁空屏假空闲）
            return HarnessIdleVerdict(
                is_busy=False,
                is_terminal_idle=False,
                awaiting_input=False,
                detail="Claude pane empty (conservative non-idle)",
            )

        control_tail = _claude_control_tail(plain_text)

        # 1. 严格检查底部控制区是否有后台子外壳仍在运行（shells still running）
        if "shells still running" in control_tail or "shell still running" in control_tail:
            return HarnessIdleVerdict(
                is_busy=True,
                is_terminal_idle=False,
                awaiting_input=False,
                has_running_subshells=True,
                detail="Background shells still running",
            )

        # 2. 检查底部控制区前台 busy 信号（生成中、转轮、括号耗时）
        from frago.agent_driver.drivers import claude as claude_driver

        is_busy = False
        try:
            if claude_driver._BUSY.search(control_tail):
                is_busy = True
        except Exception:
            pass

        if is_busy:
            return HarnessIdleVerdict(
                is_busy=True,
                is_terminal_idle=False,
                awaiting_input=False,
                detail="Claude is busy generating or running tool",
            )

        return HarnessIdleVerdict(
            is_busy=False,
            is_terminal_idle=True,
            awaiting_input=True,
            detail="Claude is terminal idle",
        )

    def safe_terminate_command(
        self, session_id: str, is_borrowed: bool = False  # noqa: ARG002
    ) -> list[str] | None:
        if is_borrowed:
            return ["/exit", "C-c", "C-d"]
        return None


_ANSI_ESCAPE_RE = re.compile(
    r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[()][A-Za-z0-9]"
)
_CORE_TURN_ACTIVE_RE = re.compile(r"^(?:❯\s+\S|\[init\]\s+session=|⚙\s+\S|⏺\s+\S)")
_CORE_TURN_DONE_RE = re.compile(
    r"^(?:✓ Turn complete \(|✗ Turn failed \(|✓ Final \(|✗ Error \(|Failed to spawn frago-core:)"
)
_CORE_SPINNER_RE = re.compile(r"(?m)^\s*[✻✽✶✢✳✺✷✸✹✦·*∗•◦⠋⠙⠹⠸⠼⠴⠦⠧][^\n]*…")
_BARE_SHELL_LINE_RE = re.compile(
    r"^(?:\([^)]+\)\s*)?(?:[\w.-]+@[\w.-]+[:\s~][^\n]*|(?:ba)?sh-[\d.]+|zsh)\s*[$%#]\s*$"
)


def _looks_like_bare_shell_prompt(plain_text: str) -> bool:
    """判断窗格末尾是否已退回裸交互式 shell 提示符（而非运行中的 CoreAgent 宿主）。"""
    if not plain_text:
        return False
    non_empty = [ln.rstrip() for ln in plain_text.splitlines() if ln.strip()]
    if not non_empty:
        return False
    last = non_empty[-1].strip()
    if last in ("$", "%", "#", "❯"):
        return True
    return bool(_BARE_SHELL_LINE_RE.match(last))


def _coreagent_pane_is_generating(plain_text: str) -> bool:
    """判断 CoreAgent 窗格是否正处于未闭合生成或工具执行中（严防历史已完成工具行误报）。"""
    if not plain_text or _looks_like_bare_shell_prompt(plain_text):
        return False

    if "━━━ CoreAgent (" in plain_text:
        in_active_turn = False
        for raw_ln in plain_text.splitlines():
            ln = raw_ln.strip()
            if not ln:
                continue
            if _CORE_TURN_DONE_RE.match(ln):
                in_active_turn = False
            elif _CORE_TURN_ACTIVE_RE.match(ln):
                in_active_turn = True
        return in_active_turn

    lines = [ln for ln in plain_text.splitlines() if ln.strip()]
    tail = "\n".join(lines[-8:]) if lines else ""
    return bool(
        "Thinking..." in tail
        or "Generating" in tail
        or _CORE_SPINNER_RE.search(tail)
    )


class CoreAgentSessionAdapter:
    """CoreAgent 内核会话适配器。"""

    family: str = "coreagent"
    supports_file_stream: bool = True

    def locate_transcript(self, session_id: str) -> Path | None:
        from frago.session import coreagent_store

        return coreagent_store.find_session_file(session_id)

    def read_unified_records(
        self, session_id: str, path: Path | None = None
    ) -> list[UnifiedRecord]:
        target = path or self.locate_transcript(session_id)
        if target is None or not target.exists():
            return []
        from frago.session.adapters.claude_code_records import to_unified

        return to_unified(target)

    def probe_turn_completion(
        self, session_id: str, path: Path | None = None
    ) -> TurnCompletionVerdict:
        target = path or self.locate_transcript(session_id)
        if target is None or not target.exists():
            return TurnCompletionVerdict(done=False, stop_reason=None, unknown=True)
        from frago.session.transcript_completion import evaluate_file

        verdict = evaluate_file(target)
        if verdict is None:
            return TurnCompletionVerdict(done=False, stop_reason=None, unknown=True)
        return TurnCompletionVerdict(
            done=bool(verdict.done),
            stop_reason=verdict.stop_reason,
            final_text=verdict.final_text or "",
            unknown=False,
            tool_decision_cards=tuple(getattr(verdict, "tool_decision_cards", ()) or ()),
        )

    def probe_context_watermark(
        self, session_id: str, path: Path | None = None
    ) -> ContextWatermarkSnapshot:
        target = path or self.locate_transcript(session_id)
        return _probe_claude_like_watermark(target)

    def probe_harness_idle(
        self, session_id: str, pane_text: str = "", pane_ansi: str = ""
    ) -> HarnessIdleVerdict:
        target_text = pane_text or pane_ansi
        plain_text = _ANSI_ESCAPE_RE.sub("", target_text) if target_text else ""
        bare_shell = _looks_like_bare_shell_prompt(plain_text)
        is_generating = (not bare_shell) and _coreagent_pane_is_generating(plain_text)

        transcript_path = self.locate_transcript(session_id)
        if transcript_path is not None and transcript_path.exists():
            completion = self.probe_turn_completion(session_id)
            if not completion.done and not bare_shell:
                return HarnessIdleVerdict(
                    is_busy=True,
                    is_terminal_idle=False,
                    awaiting_input=False,
                    detail="CoreAgent turn in progress",
                )
            if is_generating:
                return HarnessIdleVerdict(
                    is_busy=True,
                    is_terminal_idle=False,
                    awaiting_input=False,
                    detail="CoreAgent is processing turn",
                )
            return HarnessIdleVerdict(
                is_busy=False,
                is_terminal_idle=True,
                awaiting_input=True,
                detail="CoreAgent is idle",
            )

        # transcript_path 为 None（如虚拟 ID "__check_busy__" 或首条记录落盘前）：
        # 仅当明确处于生成/运行中窗格态才返回忙，绝不因缺少转录文件而假阳报忙。
        if is_generating:
            return HarnessIdleVerdict(
                is_busy=True,
                is_terminal_idle=False,
                awaiting_input=False,
                detail="CoreAgent is processing turn",
            )

        return HarnessIdleVerdict(
            is_busy=False,
            is_terminal_idle=True,
            awaiting_input=True,
            detail="CoreAgent is idle",
        )

    def safe_terminate_command(
        self, session_id: str, is_borrowed: bool = False  # noqa: ARG002
    ) -> list[str] | None:
        return None


class AgySessionAdapter:
    """Antigravity (agy) 内核会话适配器。"""

    family: str = "agy"
    supports_file_stream: bool = True

    def locate_transcript(self, session_id: str) -> Path | None:
        from frago.session import agy_store

        return agy_store.find_session_file(session_id)

    def read_unified_records(
        self, session_id: str, path: Path | None = None  # noqa: ARG002
    ) -> list[UnifiedRecord]:
        from frago.session.adapters.agy_records import translate_session

        return translate_session(session_id)

    @staticmethod
    def _is_pane_idle_ready(pane_text: str) -> bool:
        """校验实时 agy TUI 窗格是否已回到空闲就绪提示符且无活跃忙碌信号（单一事实源委托 agy 驱动）。"""
        if not pane_text:
            return False
        plain = _ANSI_ESCAPE_RE.sub("", pane_text)
        if not plain.strip():
            return False
        from frago.agent_driver.drivers import agy as agy_driver

        return bool(
            agy_driver._READY.matches(plain) and not agy_driver.is_terminal_busy(plain)
        )

    @staticmethod
    def _has_live_or_recently_completed_child_lineage(
        session_id: str,
        *,
        now_s: float | None = None,
        grace_s: float = 15.0,
    ) -> bool:
        """Top-5 Defense 2: check ontology children & dispatch ledger for live or just-finished (<15s) children.

        Blocks premature ``stale_bg_abandoned_complete`` while child agents/employees are still
        running OR within 15s after a child finishes (covering the 0.7s 7ff2a277 race window).
        """
        if os.environ.get("FRAGO_AGY_COLLAB_WAIT_GUARD", "1").strip().lower() in {
            "0",
            "false",
            "no",
            "off",
        }:
            return False
        clean_sid = str(session_id or "").strip()
        if not clean_sid:
            return False
        now = float(now_s) if now_s is not None else time.time()
        eff_grace = max(0.0, float(grace_s))

        # 1. Check SessionOntologyService child lineage (running/queued OR updated within grace_s)
        with contextlib.suppress(Exception):
            from frago.session.service import get_default_session_service

            svc = get_default_session_service()
            children = svc.store.list_children(clean_sid)
            for rel in children:
                child_id = str(rel.get("child_session_id") or rel.get("child") or "").strip()
                if not child_id:
                    continue
                child_rec = svc.store.get(child_id)
                if child_rec is None:
                    continue
                lc = str(getattr(child_rec, "lifecycle_state", "") or "").strip().lower()
                if lc in {"running", "queued"}:
                    return True
                upd = getattr(child_rec, "updated_at", None)
                if isinstance(upd, int | float) and upd > 0 and (now - float(upd)) < eff_grace:
                    return True

        # 2. Check AsyncDispatchJob ledger for this caller (active OR finished within grace_s)
        with contextlib.suppress(Exception):
            from frago.session import async_dispatch

            jobs = async_dispatch.list_dispatch_jobs(
                caller_session_id=clean_sid,
                active_only=False,
                _reconcile=False,
            )
            for job in jobs:
                st = str(getattr(job, "status", "") or "").strip().lower()
                if st in {"pending", "running", "delivering"}:
                    return True
                fin_raw = (
                    getattr(job, "worker_finished_at", None)
                    or getattr(job, "execution_completed_at", None)
                    or getattr(job, "completed_at", None)
                    or getattr(job, "updated_at", None)
                )
                fin_ts = async_dispatch._parse_utc_ts(fin_raw) if fin_raw else None
                if fin_ts is not None and 0.0 <= (now - fin_ts) < eff_grace:
                    return True

        return False

    def probe_turn_completion(
        self,
        session_id: str,
        path: Path | None = None,
        *,
        pane_text: str | None = None,
    ) -> TurnCompletionVerdict:
        """统一 agy 轮次完工真源（PM-RELEASE-20261217-AGY-QUEUE-STUCK-1 + Top-5 三道防线）。

        - 高频只读调用不传 ``pane_text``：仅按「主转录 + 未销账任务日志」双静默判定，严禁偷偷拉起 tmux 子进程；
        - 拥有实时窗格的调用方传入 ``pane_text``：在双静默基础上额外校验窗格实测空闲就绪；
        - 形态 A（普通命令 + 后续已推进非只读内务工具 + 实质终答 + 非协作等待/无子血缘活体与 15s 缓冲 + 无活跃底栏任务 + 无未到期 Timer）：双静默 >= 60s 收敛；
        - 形态 B（纯过渡播报等待 / 子代理与协作等待 / 无回复）：保守双静默 >= 600s 收敛。
        """
        from frago.session import agy_store

        turn = agy_store.latest_turn(session_id)
        if turn is None:
            return TurnCompletionVerdict(
                done=False,
                stop_reason=None,
                final_text="",
                unknown=True,
            )
        turn_id = getattr(turn, "turn_id", None)
        turn_error = getattr(turn, "error", None)
        turn_canceled = bool(getattr(turn, "canceled", False))
        turn_outcome = str(getattr(turn, "turn_outcome", None) or ("completed" if turn.done else "running"))
        final_text = getattr(turn, "text", "") or getattr(turn, "summary", "") or ""
        pending_bg = bool(getattr(turn, "pending_bg_tasks", False))
        turn_cards = tuple(getattr(turn, "tool_decision_cards", ()) or ())

        if turn.done:
            stop_reason = "canceled" if turn_canceled else "end_turn"
            return TurnCompletionVerdict(
                done=True,
                stop_reason=stop_reason,
                final_text=final_text,
                unknown=False,
                turn_id=turn_id,
                error=turn_error,
                pending_bg_tasks=False,
                canceled=turn_canceled,
                turn_outcome=turn_outcome,
                stale_bg_converged=False,
                tool_decision_cards=turn_cards,
            )

        if pending_bg and not turn_error:
            pane_ok = True if pane_text is None else self._is_pane_idle_ready(pane_text)
            if pane_ok:
                task_ids = tuple(getattr(turn, "pending_bg_task_ids", ()) or ())
                has_collab = bool(getattr(turn, "pending_bg_has_collab", False))
                has_timers = bool(getattr(turn, "has_pending_timers", False))
                post_bg_tools = bool(getattr(turn, "post_bg_tool_calls", False))
                quiet_s = agy_store.pending_bg_dual_quiet_seconds(
                    session_id,
                    task_ids,
                    transcript_file=path,
                )
                if quiet_s is not None:
                    # Top-5 Defense 3: standalone active bg footer probe (NOT in is_terminal_busy)
                    footer_bg_active = False
                    if pane_text:
                        from frago.agent_driver.drivers import agy as agy_driver

                        footer_bg_active = bool(agy_driver.has_active_bg_footer(pane_text))
                    # Top-5 Defense 2: ontology + dispatch child lineage guard (incl. 15s post-finish buffer)
                    has_live_child = (
                        self._has_live_or_recently_completed_child_lineage(session_id)
                        if (not has_collab and not footer_bg_active and post_bg_tools)
                        else False
                    )
                    # 形态 A：仅普通 run_command + 后续实质非只读工具推进 + 实质终答 + 无协作/子血缘/底栏活跃 + 双静默 >= 60s
                    if (
                        not has_collab
                        and not has_timers
                        and not footer_bg_active
                        and not has_live_child
                        and post_bg_tools
                        and bool(final_text.strip())
                        and quiet_s >= agy_store.abandoned_bg_idle_timeout_s()
                    ):
                        return TurnCompletionVerdict(
                            done=True,
                            stop_reason="stale_bg_abandoned_complete",
                            final_text=final_text,
                            unknown=False,
                            turn_id=turn_id,
                            error=None,
                            pending_bg_tasks=False,
                            canceled=False,
                            turn_outcome="completed",
                            stale_bg_converged=True,
                            tool_decision_cards=turn_cards,
                        )
                    # 形态 B：纯过渡播报 / 子代理与工作流等待 / 无回复 -> 保守双静默 >= 600s
                    if quiet_s >= agy_store.pending_bg_idle_timeout_s():
                        if final_text.strip():
                            return TurnCompletionVerdict(
                                done=True,
                                stop_reason="stale_bg_idle_complete",
                                final_text=final_text,
                                unknown=False,
                                turn_id=turn_id,
                                error=None,
                                pending_bg_tasks=False,
                                canceled=False,
                                turn_outcome="completed",
                                stale_bg_converged=True,
                                tool_decision_cards=turn_cards,
                            )
                        return TurnCompletionVerdict(
                            done=True,
                            stop_reason="stale_bg_idle_timeout",
                            final_text="",
                            unknown=False,
                            turn_id=turn_id,
                            error=agy_store.PENDING_BG_IDLE_TIMEOUT_NOTE,
                            pending_bg_tasks=False,
                            canceled=False,
                            turn_outcome="error",
                            stale_bg_converged=True,
                        )

        return TurnCompletionVerdict(
            done=False,
            stop_reason=None,
            final_text=final_text,
            unknown=False,
            turn_id=turn_id,
            error=turn_error,
            pending_bg_tasks=pending_bg,
            canceled=False,
            turn_outcome=turn_outcome,
            stale_bg_converged=False,
        )

    def probe_context_watermark(
        self, session_id: str, path: Path | None = None
    ) -> ContextWatermarkSnapshot:
        target = path if path is not None else self.locate_transcript(session_id)
        return _probe_agy_watermark(
            session_id,
            target,
            allow_session_model_lookup=(path is None),
        )

    def probe_harness_idle(
        self, session_id: str, pane_text: str = "", pane_ansi: str = ""
    ) -> HarnessIdleVerdict:
        from frago.agent_driver.drivers import agy as agy_driver

        target_text = pane_text or pane_ansi
        plain_text = _ANSI_ESCAPE_RE.sub("", target_text) if target_text else ""
        if not plain_text.strip():
            # 空屏保守判非空闲，杜绝空屏假空闲误回收或误注入
            return HarnessIdleVerdict(
                is_busy=False,
                is_terminal_idle=False,
                awaiting_input=False,
                detail="Agy pane empty (conservative non-idle)",
            )

        # 单一事实源：直接委托 agy 驱动的权威忙态探针（涵盖空框 > / Auto 模式 / 补全浮层豁免与 1.6.x 盲文转轮）
        has_busy_signal = bool(agy_driver.is_terminal_busy(plain_text))

        # 核心防坑：当业务轮次已完成（含双静默收敛），即使停留在评分卡或待输入态，也裁决为空闲
        completion = self.probe_turn_completion(session_id, pane_text=plain_text)
        if completion.done:
            return HarnessIdleVerdict(
                is_busy=False,
                is_terminal_idle=True,
                awaiting_input=True,
                detail="Agy turn completed, pane is idle or awaiting feedback",
            )

        if has_busy_signal:
            return HarnessIdleVerdict(
                is_busy=True,
                is_terminal_idle=False,
                awaiting_input=False,
                detail="Agy is busy generating or running tool",
            )

        ready_idle = bool(agy_driver._READY.matches(plain_text))
        return HarnessIdleVerdict(
            is_busy=False,
            is_terminal_idle=True,
            awaiting_input=True,
            detail="Agy ready idle" if ready_idle else "Agy control tail is idle",
        )

    def safe_terminate_command(
        self, session_id: str, is_borrowed: bool = False  # noqa: ARG002
    ) -> list[str] | None:
        if is_borrowed:
            return ["C-c", "C-c", "exit", "C-d"]
        return None


class CodexSessionAdapter:
    """Codex 内核会话适配器。"""

    family: str = "codex"
    supports_file_stream: bool = True

    def locate_transcript(self, session_id: str) -> Path | None:
        from frago.session import codex_store

        return codex_store.find_rollout(session_id)

    def read_unified_records(
        self, session_id: str, path: Path | None = None  # noqa: ARG002
    ) -> list[UnifiedRecord]:
        from frago.session.adapters.codex_records import translate_session

        return translate_session(session_id)

    def probe_turn_completion(
        self, session_id: str, path: Path | None = None
    ) -> TurnCompletionVerdict:
        from frago.session import codex_store

        turn = codex_store.latest_turn(session_id)
        if turn is None and path is not None and path.exists():
            turn = codex_store.latest_turn_from_path(path)
        if turn is not None and (turn.turn_id is not None or turn.done):
            done = bool(turn.done)
            stop_reason = (
                getattr(turn, "stop_reason", None) or "end_turn"
                if done
                else None
            )
            return TurnCompletionVerdict(
                done=done,
                stop_reason=stop_reason,
                final_text=getattr(turn, "text", "") or "",
                unknown=False,
                tool_decision_cards=tuple(getattr(turn, "tool_decision_cards", ()) or ()),
            )

        target = path or self.locate_transcript(session_id)
        if target is None or not target.exists():
            return TurnCompletionVerdict(done=False, stop_reason=None, unknown=True)

        from frago.session.adapters.codex_records import translate_session

        records = translate_session(session_id)
        if not records:
            return TurnCompletionVerdict(done=False, stop_reason=None, unknown=True)
        last = records[-1]
        if last.kind in ("agent.think", "agent.say"):
            return TurnCompletionVerdict(
                done=True,
                stop_reason="end_turn",
                final_text=str(last.payload.get("text") or ""),
                unknown=False,
            )
        if last.kind == "session.state":
            return TurnCompletionVerdict(done=False, stop_reason=None, unknown=True)
        return TurnCompletionVerdict(done=False, stop_reason=None, unknown=False)

    def probe_context_watermark(
        self, session_id: str, path: Path | None = None
    ) -> ContextWatermarkSnapshot:
        target = path if path is not None else self.locate_transcript(session_id)
        return _probe_codex_watermark(session_id, target)

    def probe_harness_idle(
        self, session_id: str, pane_text: str = "", pane_ansi: str = ""
    ) -> HarnessIdleVerdict:
        from frago.agent_driver.drivers import codex as codex_driver

        target_text = pane_text or pane_ansi
        plain_text = _ANSI_ESCAPE_RE.sub("", target_text) if target_text else ""
        bare_shell = _looks_like_bare_shell_prompt(plain_text)
        is_busy = False
        if plain_text and not bare_shell:
            is_busy = codex_driver.is_terminal_busy(plain_text)

        completion = self.probe_turn_completion(session_id)
        if not completion.unknown:
            if completion.done:
                is_busy = False
            elif not bare_shell:
                is_busy = True

        fatal_or_blocked = bool(
            plain_text
            and (
                codex_driver._FATAL_STARTUP.search(plain_text) is not None
                or codex_driver._NEEDS_INPUT.matches(plain_text)
            )
        )
        awaiting = (not is_busy) and (not fatal_or_blocked)
        return HarnessIdleVerdict(
            is_busy=is_busy,
            is_terminal_idle=not is_busy,
            awaiting_input=awaiting,
            detail="Codex busy" if is_busy else "Codex idle",
        )

    def safe_terminate_command(
        self, session_id: str, is_borrowed: bool = False  # noqa: ARG002
    ) -> list[str] | None:
        if is_borrowed:
            return ["C-c", "C-d"]
        return None


class OpencodeSessionAdapter:
    """Opencode 内核会话适配器（显式声明 SQLite 存储，非单文件流）。"""

    family: str = "opencode"
    supports_file_stream: bool = False

    def locate_transcript(self, session_id: str) -> Path | None:  # noqa: ARG002
        # opencode 记录在 SQLite 库，非单文件 transcript，显式返回 None
        return None

    def read_unified_records(
        self, session_id: str, path: Path | None = None  # noqa: ARG002
    ) -> list[UnifiedRecord]:
        from frago.session.adapters.opencode_records import to_unified

        return to_unified(session_id)

    def probe_turn_completion(
        self, session_id: str, path: Path | None = None  # noqa: ARG002
    ) -> TurnCompletionVerdict:
        from frago.session import opencode_store

        turn = opencode_store.latest_turn(session_id)
        if turn is not None:
            done = bool(turn.done)
            return TurnCompletionVerdict(
                done=done,
                stop_reason="end_turn" if done else None,
                final_text=getattr(turn, "text", "") or "",
                unknown=False,
                tool_decision_cards=tuple(getattr(turn, "tool_decision_cards", ()) or ()),
            )
        return TurnCompletionVerdict(done=False, stop_reason=None, unknown=True)

    def probe_context_watermark(
        self, session_id: str, path: Path | None = None
    ) -> ContextWatermarkSnapshot:
        if path is not None:
            return _probe_opencode_watermark_from_db(session_id, path)
        records = self.read_unified_records(session_id)
        if not records:
            return _empty_degraded_watermark()
        return _snapshot_from_unified_records(
            records,
            transcript_bytes=_opencode_session_bytes(session_id),
        )

    def probe_harness_idle(
        self, session_id: str, pane_text: str = "", pane_ansi: str = ""
    ) -> HarnessIdleVerdict:
        target_text = pane_text or pane_ansi
        plain_text = _ANSI_ESCAPE_RE.sub("", target_text) if target_text else ""
        lines = [ln for ln in plain_text.splitlines() if ln.strip()]
        tail = "\n".join(lines[-8:]) if lines else ""
        is_busy = False
        if tail and (
            bool(re.search(r"(?i:\besc\s+(?:to\s+)?(?:interrupt|cancel)\b)", tail))
            or bool(re.search(r"(?m)^\s*[✻✽✶✢✳✺✷✸✹✦·*∗•◦⠋⠙⠹⠸⠼⠴⠦⠧][^\n]*…", tail))
        ):
            is_busy = True

        completion = self.probe_turn_completion(session_id)
        if not completion.unknown and completion.done:
            is_busy = False

        return HarnessIdleVerdict(
            is_busy=is_busy,
            is_terminal_idle=not is_busy,
            awaiting_input=not is_busy,
            detail="Opencode busy" if is_busy else "Opencode idle",
        )

    def safe_terminate_command(
        self, session_id: str, is_borrowed: bool = False  # noqa: ARG002
    ) -> list[str] | None:
        if is_borrowed:
            return ["C-c", "C-d"]
        return None


_KERNEL_SESSION_REGISTRY: dict[str, KernelSessionAdapter] = {}
KERNEL_SESSION_REGISTRY = _KERNEL_SESSION_REGISTRY
_KERNEL_BUILTINS_LOADED = False


def _load_kernel_builtins() -> None:
    global _KERNEL_BUILTINS_LOADED
    if _KERNEL_BUILTINS_LOADED:
        return

    claude_adapter = ClaudeCodeSessionAdapter()
    coreagent_adapter = CoreAgentSessionAdapter()
    agy_adapter = AgySessionAdapter()
    codex_adapter = CodexSessionAdapter()
    opencode_adapter = OpencodeSessionAdapter()

    defaults: dict[str, KernelSessionAdapter] = {
        "claude-code": claude_adapter,
        "claude": claude_adapter,
        "coreagent": coreagent_adapter,
        "agy": agy_adapter,
        "codex": codex_adapter,
        "opencode": opencode_adapter,
    }
    for family, adapter in defaults.items():
        if family not in _KERNEL_SESSION_REGISTRY:
            _KERNEL_SESSION_REGISTRY[family] = adapter
    _KERNEL_BUILTINS_LOADED = True


def register_kernel_session_adapter(
    family: str, adapter: KernelSessionAdapter
) -> None:
    """登记内核会话适配器。支持测试打桩覆盖。"""
    _KERNEL_SESSION_REGISTRY[family] = adapter


def get_kernel_session_adapter(family: str) -> KernelSessionAdapter:
    """获取指定内核家族的会话适配器。未注册时抛出 KernelSessionAdapterNotRegistered。"""
    _load_kernel_builtins()
    adapter = _KERNEL_SESSION_REGISTRY.get(family)
    if adapter is None:
        raise KernelSessionAdapterNotRegistered(f"内核家族 {family!r} 尚未注册会话适配器")
    return adapter


def list_kernel_session_adapters() -> dict[str, KernelSessionAdapter]:
    """返回当前已注册适配器副本。"""
    _load_kernel_builtins()
    return dict(_KERNEL_SESSION_REGISTRY)


def probe_context_watermark(
    family: str,
    session_id: str,
    path: Path | None = None,
) -> ContextWatermarkSnapshot:
    """五内核统一上下文水位只读探针入口（供 `ContextWatermarkFacet` 与上层编排共用）。"""
    adapter = get_kernel_session_adapter(family)
    return adapter.probe_context_watermark(session_id, path=path)


_load_kernel_builtins()
