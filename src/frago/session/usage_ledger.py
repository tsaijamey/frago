"""用量账本：一行一次模型调用，只追加、永不重写。

**为什么要有这个文件**：用量现在只活在会话转录里，而转录是可重写的文件。内核压缩到窗口
85% 时会把历史收成摘要（落一条 ``compact_boundary``），续接与重放会再写一遍，备份镜像在
源文件变短时还会整份覆盖。账记在里面，历史上那天花了多少就会跟着往回缩——本机 12-02
实测过，同一口径两次聚合差 25,694,434 token。账必须写到转录**外面**。

两个文件，各写各的，读者按 ``id`` 去重合并：

- ``kernel.jsonl`` —— 由 frago-core（Rust）追加：coreagent / chat / ask / 判读 / observer。
- ``ingest.jsonl`` —— 由 :mod:`frago.session.usage_ingest` 追加：agy / claude / codex /
  opencode 四个外部内核转录的回填与跟随。

分两个文件而不是一个，是因为写入方是两个语言、两个进程：跨语言文件锁是新的失败面，而
只追加 + ``id`` 去重不需要锁。**两个文件任何情况下都不重写、不压缩、不删行。**

四个分项（``input`` / ``output`` / ``cache_creation`` / ``cache_read``）的口径唯一来源是
:mod:`frago.session.usage_tick`，本模块只管存取与聚合，不另算一套。

总开关 ``FRAGO_USAGE_LEDGER=off``（或 ``0`` / ``false`` / ``no``）：写账全关、读账照常——
关掉不该让已经记下来的账跟着看不见。

分层：核心数据层，NEVER import ``server/`` 或 ``cli/``。
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Iterable, Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

from frago.session.usage_tick import USAGE_FIELDS

__all__ = [
    "AGGREGATE_KEYS",
    "INGEST_LEDGER_PATH",
    "KERNEL_LEDGER_PATH",
    "LEDGER_DIR",
    "ROW_FIELDS",
    "aggregate",
    "append",
    "dedup",
    "disabled",
    "iter_rows",
    "known_ids",
    "ledger_paths",
    "local_day",
    "make_id",
]

#: 账本目录。``kernel.jsonl`` 由 frago-core 写，``ingest.jsonl`` 由本仓库的回填写。
LEDGER_DIR = Path.home() / ".frago" / "usage"

#: 回填与跟随写的那一份。
INGEST_LEDGER_PATH = LEDGER_DIR / "ingest.jsonl"

#: frago-core 实时写的那一份（本次授权不含 Rust 侧，文件可能不存在）。
KERNEL_LEDGER_PATH = LEDGER_DIR / "kernel.jsonl"

#: 一行账的字段与顺序。界面与导出照这个摆，两处不许各排各的。
ROW_FIELDS: tuple[str, ...] = (
    "id",
    "ts",
    "day",
    "origin",
    "kernel",
    "role",
    "session_id",
    "employee",
    "cwd",
    "profile_id",
    "provider",
    "model",
    "wire",
    "tokens",
    "total",
    "context_tokens",
    "duration_ms",
    "status",
    "source_ref",
)

#: 聚合视图的键：一个视图一组字段，别在 CLI 里另拼。
AGGREGATE_KEYS: dict[str, tuple[str, ...]] = {
    "day": ("day",),
    "source": ("kernel", "model", "provider"),
    "employee": ("employee",),
    "provider": ("provider",),
    "kernel": ("kernel",),
    "role": ("role",),
}

_OFF_VALUES = frozenset({"off", "0", "false", "no", "disabled"})


def disabled() -> bool:
    """账本写入是否被关掉（``FRAGO_USAGE_LEDGER=off``）。读账不受影响。"""
    raw = os.environ.get("FRAGO_USAGE_LEDGER", "")
    return raw.strip().lower() in _OFF_VALUES


def ledger_paths() -> tuple[Path, ...]:
    """两份账本里当前存在的那些。"""
    return tuple(p for p in (KERNEL_LEDGER_PATH, INGEST_LEDGER_PATH) if p.is_file())


def local_day(ts: str | None) -> str | None:
    """带时区的 ISO 时刻 → 本地日期（``YYYY-MM-DD``）。解析不了返回 ``None``。

    归日按**调用自己那一刻**的本地日期切，不按文件归属：一场跨午夜的会话，前半夜的调用
    算前一天，后半夜的算后一天。
    """
    if not isinstance(ts, str) or not ts.strip():
        return None
    try:
        moment = datetime.fromisoformat(ts.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment.astimezone().strftime("%Y-%m-%d")


def make_id(*parts: Any) -> str:
    """拼一个去重键：各段用 ``:`` 连起来取 sha1。

    各源的拼法（照方案 §2.2）：``("claude", session_id, message.id)`` /
    ``("agy", 会话编号, step_index)`` / ``("coreagent", session_id, message.id)``。
    同一段调用重复落多行时，这个键必须一样——去重全靠它。
    """
    raw = ":".join("" if part is None else str(part) for part in parts)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def append(rows: Iterable[dict[str, Any]], path: Path | None = None) -> int:
    """把若干行追加进账本，返回真正写了几行。

    只追加：文件末尾写一行一个 JSON 对象，不读回、不排序、不去重（去重是读者的事，
    也是回填时按 ``known_ids`` 先行过滤的事）。写失败不吞成静默——调用方要么记账要么
    报错，不许以为自己记上了。
    """
    if disabled():
        return 0
    target = path or INGEST_LEDGER_PATH
    payload: list[str] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        if not row.get("id"):
            continue
        payload.append(json.dumps(row, ensure_ascii=False))
    if not payload:
        return 0
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target, "a", encoding="utf-8") as fh:
        for line in payload:
            fh.write(line + "\n")
    return len(payload)


def _iter_file(path: Path) -> Iterator[dict[str, Any]]:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except (json.JSONDecodeError, ValueError):
                    continue
                if isinstance(row, dict):
                    yield row
    except OSError:
        return


def iter_rows(
    day: str | None = None,
    since: str | None = None,
    *,
    paths: Iterable[Path] | None = None,
) -> Iterator[dict[str, Any]]:
    """逐行吐账本，可按本地日过滤。

    ``day`` 只留那一天；``since`` 只留该日及以后（``YYYY-MM-DD`` 之间按字符串比大小即可，
    这个格式本身就是有序的）。两者都没给就是全历史。**未去重**——要合两份账本先过
    :func:`dedup`。
    """
    for path in paths if paths is not None else (KERNEL_LEDGER_PATH, INGEST_LEDGER_PATH):
        if not Path(path).is_file():
            continue
        for row in _iter_file(Path(path)):
            row_day = row.get("day")
            if not isinstance(row_day, str):
                row_day = local_day(row.get("ts"))
                if row_day is None:
                    continue
                row["day"] = row_day
            if day is not None and row_day != day:
                continue
            if since is not None and row_day < since:
                continue
            yield row


def dedup(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """按 ``id`` 去重，保留先出现的那一行。

    同一行在 ``kernel.jsonl`` 与 ``ingest.jsonl`` 各有一份时只算一次；同一次回复在转录里
    重复落成多行时（claude 最常见的坑）在回填阶段就已经同键，这里再兜一层。没有 ``id``
    的行无法判重，原样留下——宁可多算一行，也不许把一笔记不清的账悄悄扔掉。
    """
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for row in rows:
        key = row.get("id")
        if isinstance(key, str) and key:
            if key in seen:
                continue
            seen.add(key)
        out.append(row)
    return out


def known_ids(paths: Iterable[Path] | None = None) -> set[str]:
    """账本里已经有的 ``id`` 集合。回填靠它做到重跑幂等。"""
    ids: set[str] = set()
    for path in paths if paths is not None else (KERNEL_LEDGER_PATH, INGEST_LEDGER_PATH):
        if not Path(path).is_file():
            continue
        for row in _iter_file(Path(path)):
            key = row.get("id")
            if isinstance(key, str) and key:
                ids.add(key)
    return ids


def aggregate(
    rows: Iterable[dict[str, Any]],
    by: str = "day",
) -> dict[str, dict[str, Any]]:
    """按 ``by`` 分组求和，返回 ``{分组键: {字段…, tokens, total, calls, sessions}}``。

    结果按 total 从大到小排，同额按分组键排——**顺序稳定**是给人看的表能不能对上的前提：
    两次跑出来的行序不一样，人会以为数字变了。

    ``by`` 可取 :data:`AGGREGATE_KEYS` 里的任一视图。``day`` 之外的分组键里带 ``None``
    （未归属员工、推不出的服务商）是常态，不猜、不丢，由调用方决定怎么显示。
    """
    if by not in AGGREGATE_KEYS:
        raise ValueError(f"unknown aggregate view '{by}' (expected one of {sorted(AGGREGATE_KEYS)})")
    key_fields = AGGREGATE_KEYS[by]
    buckets: dict[str, dict[str, Any]] = {}

    for row in rows:
        key = "\x1f".join(
            "" if row.get(name) is None else str(row.get(name)) for name in key_fields
        )
        bucket = buckets.get(key)
        if bucket is None:
            bucket = {
                "fields": {name: row.get(name) for name in key_fields},
                "tokens": dict.fromkeys(USAGE_FIELDS, 0),
                "total": 0,
                "calls": 0,
                "sessions": set(),
                "first_ts": None,
                "last_ts": None,
            }
            buckets[key] = bucket
        tokens = row.get("tokens")
        tokens = tokens if isinstance(tokens, dict) else {}
        for field in USAGE_FIELDS:
            value = tokens.get(field)
            value = int(value) if isinstance(value, int | float) else 0
            bucket["tokens"][field] += value
            bucket["total"] += value
        bucket["calls"] += 1
        session_id = row.get("session_id")
        if isinstance(session_id, str) and session_id:
            bucket["sessions"].add(session_id)
        ts = row.get("ts")
        if isinstance(ts, str) and ts:
            if bucket["first_ts"] is None or ts < bucket["first_ts"]:
                bucket["first_ts"] = ts
            if bucket["last_ts"] is None or ts > bucket["last_ts"]:
                bucket["last_ts"] = ts

    out: dict[str, dict[str, Any]] = {}
    for key, bucket in buckets.items():
        out[key] = {
            **bucket["fields"],
            "tokens": bucket["tokens"],
            "total": bucket["total"],
            "calls": bucket["calls"],
            "sessions": len(bucket["sessions"]),
            "first_ts": bucket["first_ts"],
            "last_ts": bucket["last_ts"],
        }
    return dict(sorted(out.items(), key=lambda item: (-item[1]["total"], item[0])))
