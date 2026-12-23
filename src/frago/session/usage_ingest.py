"""外部内核转录 → 用量账本（回填与跟随）。

三个源，各读自己家的原生路径（备份副本 ``~/.frago/sessions/<家>/<id>/raw.jsonl`` 会被
整份重写，只作兜底，不作首选）：

1. **agy**：``~/.gemini/antigravity-cli/brain/<conv>/.system_generated/logs/transcript.jsonl``
   里每次 ``PLANNER_RESPONSE`` 的三个数**平铺在行顶层**（``input_tokens`` /
   ``cache_read_tokens`` / ``output_tokens``）——这一家**没有** ``usage`` 对象，按 ``"usage"``
   去找必然是 0。
2. **claude**：``~/.claude/projects/*/*.jsonl`` 的 ``assistant.message.usage``。
3. **coreagent**：``~/.frago/coreagent/sessions/*/*.jsonl``，同 claude 的形态，另有
   ``session-profile`` 行带 ``profileId``（用来推服务商、也是"谁付的钱"）。

四个分项的换算一律走 :func:`frago.session.usage_tick.breakdown_from_*`，本模块只负责
"从哪读、怎么去重、游标停在哪"，一行账由
:func:`frago.session.usage_tick.row_from_breakdown` 装配。

**只追加**：写进 ``~/.frago/usage/ingest.jsonl`` 的行永不被改、被压、被删。重跑靠 ``id``
去重做到幂等（同一条记录第二次读到的键一模一样）。

**coreagent 的账补不全**：转录被内核压缩掉的那部分调用，转录里已经没有，回填补不回来。
:func:`sources` 如实报出"已知被压缩的会话数"，缺失量标为不可知，**不假装是 0**。

游标落 ``~/.frago/usage/ingest-state.json``：每个源文件记 ``size`` / ``mtime`` / 已入账行数 /
最后一条的 ``id`` 与 ``ts``，另存 coreagent 那份的 ``profile_id``。文件变短（被重写）时游标
归零重读一遍——重复的行由 ``id`` 挡住，账本不会算两遍。
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

from frago.session import agy_store, coreagent_store
from frago.session.claude_sessions import CLAUDE_PROJECTS_DIR as _DEFAULT_CLAUDE_PROJECTS_DIR
from frago.session.usage_ledger import (
    INGEST_LEDGER_PATH,
    LEDGER_DIR,
    append,
    disabled,
    known_ids,
    make_id,
)
from frago.session.usage_tick import (
    breakdown_from_agy_record,
    breakdown_from_claude_usage,
    row_from_breakdown,
)

__all__ = [
    "DEFAULT_STATE_PATH",
    "SOURCE_ROOT_ATTRS",
    "SOURCES",
    "compacted_sessions",
    "employee_index",
    "infer_provider",
    "run",
    "sources",
]

#: 本次接好的源。codex / opencode 本机未用到（方案 §2.4：先接解析函数但不跑）。
SOURCES: tuple[str, ...] = ("agy", "claude", "coreagent")

DEFAULT_STATE_PATH = LEDGER_DIR / "ingest-state.json"

STATE_VERSION = 1

#: 每个源在模块里可被 monkeypatch 的根（测试注入用；生产走原生路径）。
SOURCE_ROOT_ATTRS: dict[str, str] = {
    "agy": "AGY_BRAIN_DIR",
    "claude": "CLAUDE_PROJECTS_DIR",
    "coreagent": "COREAGENT_SESSIONS_DIR",
}

#: 原生根被 monkeypatch 后，测试不该漏到真实家目录——与 token_calendar 同一套判断。
CLAUDE_PROJECTS_DIR = _DEFAULT_CLAUDE_PROJECTS_DIR
COREAGENT_SESSIONS_DIR: Path | None = None
AGY_BRAIN_DIR: Path | None = None

_EMPLOYEES_DIR = Path.home() / ".frago" / "employees"

#: 模型名 → 服务商。命中即止，顺序即优先级（``claude-...`` 先于 ``gpt`` 之类）。
_MODEL_PROVIDER_HINTS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("claude", "opus", "sonnet", "haiku"), "anthropic"),
    (("gemini", "gemma"), "google"),
    (("deepseek",), "deepseek"),
    (("mimo",), "mimo"),
    (("qwen", "qwq"), "aliyun"),
    (("kimi", "moonshot"), "kimi"),
    (("minimax",), "minimax"),
    (("glm",), "zhipu"),
    (("gpt", "o1", "o3", "o4"), "openai"),
)

#: profile 的 ``endpoint_type`` 不是真服务商的那几个取值。
_NOT_A_PROVIDER = frozenset({"", "custom", "official", "vendor_cli"})

_COMPACT_MARKER = b"compact_boundary"


# --------------------------------------------------------------------------- #
# 归属与来源推断
# --------------------------------------------------------------------------- #
def employee_index(root: Path | None = None) -> dict[str, str]:
    """``session_id → 员工`` 反查表，由 ``employees/*.json`` 的 ``active_session_ids`` 拼。

    查不到就是查不到：调用方拿到 ``None`` 就往账里写 ``null``，NEVER 按内核、目录或时间猜
    一个员工上去——猜出来的归属比没有归属更坏，因为看着像真的。
    """
    base = root or _EMPLOYEES_DIR
    index: dict[str, str] = {}
    if not base.is_dir():
        return index
    for path in sorted(base.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, json.JSONDecodeError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        employee = data.get("member_post_id")
        employee = employee if isinstance(employee, str) and employee.strip() else path.stem
        session_ids = data.get("active_session_ids")
        if not isinstance(session_ids, list):
            continue
        for session_id in session_ids:
            if isinstance(session_id, str) and session_id.strip():
                index.setdefault(session_id.strip(), employee)
    return index


def _profile_providers() -> dict[str, str]:
    """``profile_id → 服务商``，取自 ``~/.frago/profiles.json`` 的 ``endpoint_type``。"""
    try:
        from frago.init.profile_manager import load_profiles
    except Exception:  # pragma: no cover - profile 模块不可用时账照记，只是服务商为 null
        return {}
    try:
        store = load_profiles()
    except Exception:  # pragma: no cover - 同上
        return {}
    out: dict[str, str] = {}
    for profile in getattr(store, "profiles", []) or []:
        endpoint_type = getattr(profile, "endpoint_type", None)
        profile_id = getattr(profile, "id", None)
        if (
            isinstance(endpoint_type, str)
            and endpoint_type not in _NOT_A_PROVIDER
            and isinstance(profile_id, str)
            and profile_id
        ):
            out[profile_id] = endpoint_type
    return out


def infer_provider(
    model: str | None,
    profile_id: str | None = None,
    profile_providers: dict[str, str] | None = None,
) -> str | None:
    """推服务商（谁收的钱）：先看 profile 的端点类型，再按模型名认。

    两个都认不出就返回 ``None``——账本里 ``provider`` 为 ``null`` 是允许的，瞎填不是。
    """
    if profile_id:
        providers = _profile_providers() if profile_providers is None else profile_providers
        found = providers.get(profile_id)
        if found:
            return found
    if not isinstance(model, str) or not model.strip():
        return None
    name = model.strip().lower()
    for tokens, provider in _MODEL_PROVIDER_HINTS:
        if any(token in name for token in tokens):
            return provider
    return None


# --------------------------------------------------------------------------- #
# 源发现
# --------------------------------------------------------------------------- #
def _resolve_roots(roots: dict[str, Path | None] | None = None) -> dict[str, Path | None]:
    """解析三个源的原生根。

    显式传 ``roots``（或测试 monkeypatch 了模块变量）时只扫被指定的源——单元测试绝不能
    读到真实家目录里的转录。
    """
    if roots is not None:
        return {source: roots.get(source) for source in SOURCES}
    claude_root = CLAUDE_PROJECTS_DIR
    monkeypatched = {
        "claude": None if claude_root == _DEFAULT_CLAUDE_PROJECTS_DIR else claude_root,
        "coreagent": COREAGENT_SESSIONS_DIR,
        "agy": AGY_BRAIN_DIR,
    }
    if any(value is not None for value in monkeypatched.values()):
        return {source: monkeypatched.get(source) for source in SOURCES}
    return {
        "agy": agy_store.brain_root(),
        "claude": CLAUDE_PROJECTS_DIR,
        "coreagent": coreagent_store.sessions_root(),
    }


def _backup_root_for(source: str) -> Path | None:
    """指定内核的历史冷归档目录（``~/.frago/sessions/<source>``），不存在返回 ``None``。"""
    try:
        from frago.session.storage import get_session_base_dir
    except Exception:  # pragma: no cover - 备份不可用时只少一层兜底，账照记
        return None
    root = get_session_base_dir() / source
    return root if root.is_dir() else None


def _agy_backup_root() -> Path | None:
    """agy 备份副本的根（``~/.frago/sessions/agy``），不存在返回 ``None``。"""
    return _backup_root_for("agy")


def _iter_source_files(
    source: str, root: Path | None, backup_root: Path | None = None
) -> Iterator[tuple[Path, str]]:
    """产出 ``(文件, 归属会话编号)``。原生目录优先，冷归档仅作历史兜底。

    原生转录优先读取；仅当会话在原生目录已不存在时，才回退读取冷归档
    ``~/.frago/sessions/<source>/<id>/raw.jsonl``（不覆盖原生，不重复入账）。
    """
    native_ids: set[str] = set()
    if root is not None and root.is_dir():
        if source == "agy":
            for conv_dir in sorted(root.iterdir()):
                if not conv_dir.is_dir():
                    continue
                logs_dir = conv_dir / ".system_generated" / "logs"
                transcript = logs_dir / "transcript.jsonl"
                if not transcript.is_file():
                    transcript = logs_dir / "transcript_full.jsonl"
                if transcript.is_file():
                    native_ids.add(conv_dir.name)
                    yield transcript, conv_dir.name
        else:
            for proj_dir in sorted(root.iterdir()):
                if not proj_dir.is_dir():
                    continue
                for path in sorted(proj_dir.glob("*.jsonl")):
                    if path.is_file():
                        native_ids.add(path.stem)
                        yield path, path.stem

    if backup_root is not None and backup_root.is_dir():
        for backup_dir in sorted(backup_root.iterdir()):
            if not backup_dir.is_dir() or backup_dir.name in native_ids:
                continue
            raw = backup_dir / "raw.jsonl"
            if raw.is_file():
                yield raw, backup_dir.name


def _iter_records(path: Path, offset: int) -> Iterator[tuple[dict[str, Any] | None, int]]:
    """从 ``offset`` 字节起逐行读 JSON，产出 ``(记录, 读到这里为止的字节位置)``。

    末尾没有换行的半行**不消费**（这是内核正在写的最后一行）：游标停在它前面，下一轮
    再读，否则那一次调用的账会永久缺一块。读不出 JSON 的行产出 ``(None, 位置)`` ——
    跳过的同时游标照样前移，否则一条坏行会让整个文件永远读不过去。
    """
    try:
        with open(path, "rb") as fh:
            fh.seek(max(offset, 0))
            while True:
                raw = fh.readline()
                if not raw or not raw.endswith(b"\n"):
                    return
                text = raw.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    record = json.loads(text)
                except (json.JSONDecodeError, ValueError):
                    yield None, fh.tell()
                    continue
                yield (record if isinstance(record, dict) else None), fh.tell()
    except OSError:
        return


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return int(value)
    return None


# --------------------------------------------------------------------------- #
# 各源 → 账本行
# --------------------------------------------------------------------------- #
def _collect_rows(
    source: str,
    path: Path,
    session_id: str,
    *,
    offset: int,
    employees: dict[str, str],
    providers: dict[str, str],
    state_profile_id: str | None = None,
) -> tuple[list[dict[str, Any]], int, str | None]:
    """读完一个源文件，返回 ``(账本行, 新游标, 这份记录的 profile_id)``。"""
    if source == "agy":
        rows, cursor = _rows_from_agy(
            path, session_id, offset, employees=employees, providers=providers
        )
        return rows, cursor, None
    return _rows_from_message_usage(
        path,
        session_id,
        offset,
        kernel=source,
        employees=employees,
        providers=providers,
        state_profile_id=state_profile_id,
    )


def _rows_from_agy(
    path: Path,
    session_id: str,
    offset: int,
    *,
    employees: dict[str, str],
    providers: dict[str, str],
) -> tuple[list[dict[str, Any]], int]:
    """agy：每次带 token 的 ``PLANNER_RESPONSE`` 出一行，按 ``step_index`` 去重。"""
    rows: list[dict[str, Any]] = []
    cursor = offset
    seen_steps: set[str] = set()
    for record, next_cursor in _iter_records(path, offset):
        cursor = next_cursor
        if not record:
            continue
        breakdown = breakdown_from_agy_record(record)
        if breakdown is None or not any(breakdown.values()):
            # 四个分项全 0 的记录不是一次调用（claude 侧的 <synthetic> 就是这种），
            # 落账会在日报里生出"0 token 的调用"，比不落更误导。
            continue
        step = record.get("step_index")
        if step is not None:
            step_key = str(step)
            if step_key in seen_steps:
                continue
            seen_steps.add(step_key)
        model = record.get("model") if isinstance(record.get("model"), str) else None
        created_at = record.get("created_at")
        if not isinstance(created_at, str) or not created_at:
            continue
        row_id = (
            make_id("agy", session_id, step)
            if step is not None
            else make_id("agy", session_id, created_at, model, sum(breakdown.values()))
        )
        rows.append(
            row_from_breakdown(
                breakdown,
                kernel="agy",
                role="agent",
                session_id=session_id,
                ts=created_at,
                employee=employees.get(session_id),
                provider=infer_provider(model, None, providers),
                model=model,
                source_ref=(
                    f"{path.name}#step_index={step}" if step is not None else path.name
                ),
                row_id=row_id,
            )
        )
    return rows, cursor


def _rows_from_message_usage(
    path: Path,
    session_id: str,
    offset: int,
    *,
    kernel: str,
    employees: dict[str, str],
    providers: dict[str, str],
    state_profile_id: str | None = None,
) -> tuple[list[dict[str, Any]], int, str | None]:
    """claude / coreagent：``assistant.message.usage`` 一行一次调用。

    ``id`` 首选消息自带的 ``message.id``——同一次回复在转录里会重复落成多行，按它去重才
    不会把一次调用算成三次。没有 ``message.id`` 时退到 ``(会话, 时间戳, 该轮内序号)`` 的
    稳定哈希（方案 §2.2 的退路）。
    """
    rows: list[dict[str, Any]] = []
    profile_id = state_profile_id
    cursor = offset
    line_no = 0
    for record, next_cursor in _iter_records(path, offset):
        cursor = next_cursor
        if not record:
            continue
        line_no += 1
        if record.get("type") == "session-profile":
            value = record.get("profileId")
            if isinstance(value, str) and value.strip():
                profile_id = value.strip()
            continue
        if record.get("type") != "assistant":
            continue
        message = record.get("message")
        if not isinstance(message, dict):
            continue
        usage = message.get("usage")
        if not isinstance(usage, dict) or not usage:
            continue
        ts = record.get("timestamp")
        if not isinstance(ts, str) or not ts:
            continue
        record_session = record.get("sessionId")
        sid = record_session if isinstance(record_session, str) and record_session else session_id
        message_id = message.get("id")
        if isinstance(message_id, str) and message_id:
            row_id = make_id(kernel, sid, message_id)
            ref = f"{path.name}#message_id={message_id}"
        else:
            fallback = record.get("uuid") or record.get("requestId") or line_no
            row_id = make_id(kernel, sid, ts, fallback)
            ref = f"{path.name}#line={line_no}"
        model = message.get("model") if isinstance(message.get("model"), str) else None
        cwd = record.get("cwd") if isinstance(record.get("cwd"), str) else None
        breakdown = breakdown_from_claude_usage(usage)
        if not any(breakdown.values()):
            # 全 0 的记录不是一次调用（<synthetic> 占位、被中断的回复），不落账。
            continue
        rows.append(
            row_from_breakdown(
                breakdown,
                kernel=kernel,
                role="agent",
                session_id=sid,
                ts=ts,
                employee=employees.get(sid),
                cwd=cwd,
                profile_id=profile_id,
                provider=infer_provider(model, profile_id, providers),
                model=model,
                wire=None,
                duration_ms=_as_int(record.get("durationMs")),
                source_ref=ref,
                row_id=row_id,
            )
        )
    return rows, cursor, profile_id


# --------------------------------------------------------------------------- #
# 游标
# --------------------------------------------------------------------------- #
def _load_state(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return {"version": STATE_VERSION, "files": {}}
    if not isinstance(data, dict) or data.get("version") != STATE_VERSION:
        return {"version": STATE_VERSION, "files": {}}
    if not isinstance(data.get("files"), dict):
        data["files"] = {}
    return data


def _save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _stat(path: Path) -> tuple[float, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return st.st_mtime, st.st_size


# --------------------------------------------------------------------------- #
# 入口
# --------------------------------------------------------------------------- #
def run(
    *,
    full: bool = False,
    dry_run: bool = False,
    ledger_path: Path | None = None,
    state_path: Path | None = None,
    roots: dict[str, Path | None] | None = None,
    employees_root: Path | None = None,
) -> dict[str, Any]:
    """把三个源的转录增量写进账本，返回一份摘要。

    ``full=True`` 忽略游标从头读（``frago usage backfill`` 就是它）：重复的行由 ``id`` 挡住，
    所以跑两遍的账本行数与合计一字不差。``dry_run`` 只算不写——先看清会写多少行，再决定。

    ``ledger_path`` / ``state_path`` / ``roots`` 是给单元测试注入的：真机路径只走默认值。
    """
    target = ledger_path or INGEST_LEDGER_PATH
    state_file = state_path or DEFAULT_STATE_PATH
    summary: dict[str, Any] = {
        "disabled": disabled(),
        "dry_run": dry_run,
        "full": full,
        "ledger": str(target),
        "state": str(state_file),
        "files_scanned": 0,
        "rows_read": 0,
        "rows_appended": 0,
        "rows_skipped": 0,
        "per_source": {},
        "errors": [],
    }
    if summary["disabled"]:
        return summary

    employees = employee_index(employees_root)
    providers = _profile_providers()
    existing = known_ids([target])
    state = _load_state(state_file)
    files_state: dict[str, Any] = state["files"]
    resolved = _resolve_roots(roots)
    # 冷归档兜底只在未显式注入测试根时开启（避免单测触及真实家目录）。
    backup_roots: dict[str, Path | None] = {}
    if roots is None:
        if AGY_BRAIN_DIR is None:
            backup_roots["agy"] = _agy_backup_root()
        if COREAGENT_SESSIONS_DIR is None:
            backup_roots["coreagent"] = _backup_root_for("coreagent")
        if CLAUDE_PROJECTS_DIR == _DEFAULT_CLAUDE_PROJECTS_DIR:
            backup_roots["claude"] = _backup_root_for("claude")

    batch: list[dict[str, Any]] = []
    pending_state: dict[str, Any] = {}

    for source in SOURCES:
        per = {"files": 0, "rows_read": 0, "rows_appended": 0, "rows_skipped": 0}
        for path, session_id in _iter_source_files(
            source, resolved.get(source), backup_roots.get(source)
        ):
            sig = _stat(path)
            if sig is None:
                continue
            mtime, size = sig
            per["files"] += 1
            summary["files_scanned"] += 1
            key = str(path)
            entry = files_state.get(key) if isinstance(files_state.get(key), dict) else {}
            profile_id = entry.get("profile_id")
            offset = 0
            if not full:
                # 上次读到哪就从哪续：优先用真实游标（末尾半行没消费时它比文件长度小），
                # 老游标没有这个字段时退回文件长度。
                stored_cursor = entry.get("cursor")
                if not isinstance(stored_cursor, int):
                    stored_cursor = entry.get("size")
                if isinstance(stored_cursor, int) and 0 <= stored_cursor <= size:
                    offset = stored_cursor
            all_rows, cursor, profile_id = _collect_rows(
                source,
                path,
                session_id,
                offset=offset,
                employees=employees,
                providers=providers,
                state_profile_id=profile_id,
            )
            new_rows: list[dict[str, Any]] = []
            for row in all_rows:
                per["rows_read"] += 1
                row_id = row.get("id")
                if isinstance(row_id, str) and row_id:
                    if row_id in existing:
                        per["rows_skipped"] += 1
                        continue
                    existing.add(row_id)
                new_rows.append(row)
            per["rows_appended"] += len(new_rows)
            batch.extend(new_rows)
            pending_state[key] = {
                "source": source,
                "mtime": mtime,
                "size": size,
                "cursor": cursor,
                "rows": len(new_rows) + (0 if full else int(entry.get("rows") or 0)),
                "last_id": new_rows[-1]["id"] if new_rows else entry.get("last_id"),
                "last_ts": new_rows[-1]["ts"] if new_rows else entry.get("last_ts"),
                "profile_id": profile_id,
                "scanned_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            }
        summary["per_source"][source] = per
        summary["rows_read"] += per["rows_read"]
        summary["rows_appended"] += per["rows_appended"]
        summary["rows_skipped"] += per["rows_skipped"]

    if dry_run:
        return summary

    summary["rows_appended"] = append(batch, target)

    # 文件被删掉后，它的游标也该消失——留着的坏处是同一路径将来重新出现时被当成"已读到"。
    alive = set(pending_state)
    for key in list(files_state):
        if key not in alive:
            del files_state[key]
    files_state.update(pending_state)
    _save_state(state_file, state)
    return summary


def compacted_sessions(root: Path | None) -> list[str]:
    """被内核压缩过的会话（转录里带 ``compact_boundary`` 的那些）。

    这些会话的历史调用已经被收成摘要，回填补不回来——缺多少不可知，只能报"哪些会话缺"。
    """
    found: list[str] = []
    if root is None or not root.is_dir():
        return found
    for proj_dir in sorted(root.iterdir()):
        if not proj_dir.is_dir():
            continue
        for path in sorted(proj_dir.glob("*.jsonl")):
            try:
                with open(path, "rb") as fh:
                    if _COMPACT_MARKER in fh.read():
                        found.append(path.stem)
                        break
            except OSError:
                continue
    return found


def sources(
    *,
    ledger_path: Path | None = None,
    state_path: Path | None = None,
    roots: dict[str, Path | None] | None = None,
) -> list[dict[str, Any]]:
    """每个源覆盖到什么程度（``frago usage sources`` 的数据）。

    返回每个源的文件数、已入账行数与合计、首末调用时刻；coreagent / claude 另报
    ``compacted_sessions``（已知被压缩的会话数）与 ``backfill_gap`` 说明——**缺失量不可知
    就写不可知**，写成 0 是把一笔账悄悄抹掉。
    """
    from frago.session.usage_ledger import aggregate, iter_rows

    target = ledger_path or INGEST_LEDGER_PATH
    state_file = state_path or DEFAULT_STATE_PATH
    resolved = _resolve_roots(roots)
    backup_roots: dict[str, Path | None] = {}
    if roots is None:
        if AGY_BRAIN_DIR is None:
            backup_roots["agy"] = _agy_backup_root()
        if COREAGENT_SESSIONS_DIR is None:
            backup_roots["coreagent"] = _backup_root_for("coreagent")
        if CLAUDE_PROJECTS_DIR == _DEFAULT_CLAUDE_PROJECTS_DIR:
            backup_roots["claude"] = _backup_root_for("claude")
    state = _load_state(state_file)
    files_state = state.get("files", {})

    per_kernel = aggregate(iter_rows(paths=[target]), by="kernel")

    report: list[dict[str, Any]] = []
    for source in SOURCES:
        files = list(_iter_source_files(source, resolved.get(source), backup_roots.get(source)))
        bucket = per_kernel.get(source, {})
        entry: dict[str, Any] = {
            "source": source,
            "root": str(resolved.get(source)) if resolved.get(source) else None,
            "files": len(files),
            "ledger_rows": bucket.get("calls", 0),
            "ledger_tokens": bucket.get("total", 0),
            "ledger_sessions": bucket.get("sessions", 0),
            "first_ts": bucket.get("first_ts"),
            "last_ts": bucket.get("last_ts"),
            "tracked_files": sum(
                1 for key, value in files_state.items()
                if isinstance(value, dict) and value.get("source") == source
            ),
        }
        if source in ("coreagent", "claude"):
            compacted = compacted_sessions(resolved.get(source))
            entry["compacted_sessions"] = len(compacted)
            entry["backfill_gap"] = (
                f"{len(compacted)} 场会话曾被内核压缩，被压缩掉的调用转录里已无记录；"
                "缺失量不可知（不是 0）"
                if compacted
                else "未见压缩标记"
            )
        report.append(entry)
    return report
