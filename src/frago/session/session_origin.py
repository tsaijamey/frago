"""会话的出身：这场是人自己开的，还是 frago 派出去干活的 worker，以及谁派的。

判据有三条，从确定到推断：

1. **会话本体单库中的一等关系表**（``SessionOntologyStore`` / ``session-ontology.db`` 的
   ``session_relations`` 表）。``frago agent``、分支、交接与同岗分身均直接写入 SQLite WAL 单库；
   历史 ``agent-launches.json`` 仅作首次空库初始化时的只读一次性迁移源，迁移后永久停写。

2. **旧会话记录里派活留下的痕迹**（``PARENT_SCAN_CACHE``）。主 agent 是在自己的会话里敲的
   ``frago agent``，那几条命令与它们的回显原样躺在主会话的记录文件里。这一趟按天缓存并
   做增量补扫，只服务历史遗留会话。

3. **会话编号的形状**。frago 派生的 Claude Code worker 编号为第 5 版 UUID；人开的为第 4 版。
   认不出来一律当人开的，避免把人类主会话误折进 worker 堆。
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import shutil
import subprocess
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from frago.ontology.runtime import normalize_session_origin
from frago.session import coreagent_store
from frago.session import store as _store_mod
from frago.session.claude_sessions import CLAUDE_PROJECTS_DIR
from frago.session.store import (
    SessionOntologyRecord,
    SessionOntologyStore,
    get_default_session_store,
)

logger = logging.getLogger(__name__)

__all__ = [
    "LAUNCH_LEDGER",
    "PARENT_SCAN_CACHE",
    "OriginIndex",
    "RelationKind",
    "SessionOrigin",
    "SessionRelation",
    "clear_cache",
    "close_relation",
    "find_relation",
    "is_worker_shape",
    "list_ledger_relations",
    "load_origin_index",
    "parent_from_env",
    "record_attributed_dispatch",
    "record_dispatch",
    "record_launch",
    "record_relation",
]

# 升级兼容本体六值 `SessionOriginState`（terminal/web/worker/schedule/channel/unknown）
# 与历史三值别名 `human`（读面兼容旧调用方判据，本体存储层统一归一至六值闭集）。
SessionOrigin = Literal["human", "terminal", "web", "worker", "schedule", "channel", "unknown"]

# 子会话是怎么从父会话里出来的。
RelationKind = Literal["dispatch", "branch", "handoff", "clone"]
RELATION_KINDS: tuple[str, ...] = ("dispatch", "branch", "handoff", "clone")

# 收口的两种来路：分支会话里「带回主线」，或主线那段原文上手动标记。
CloseBy = Literal["bring-back", "manual"]
CLOSE_BY: tuple[str, ...] = ("bring-back", "manual")

CACHE_DIR = Path.home() / ".frago" / "workbench"

# 历史老账本路径常量：现已永久停写，仅作只读一次性迁移源参考与路径隔离标识。
LAUNCH_LEDGER = CACHE_DIR / "agent-launches.json"
_DEFAULT_LAUNCH_LEDGER = LAUNCH_LEDGER

# 从旧会话记录里捞回来的父子关系缓存。
PARENT_SCAN_CACHE = CACHE_DIR / "agent-parent-scan.json"

# 历史截断常量保留以兼容外部引用，SQLite 单库不再截断关系记录。
LEDGER_LIMIT = 4000

SCAN_MAX_AGE_S = 24 * 3600
SCAN_REFRESH_S = 180
INCREMENTAL_FILE_CAP = 300
INCREMENTAL_OVERLAP_S = 60
MEMO_TTL_S = 30

_WORKER_UUID_VERSION = 5

_LAUNCH_ECHO = re.compile(r"tmux driver: agent=([a-zA-Z0-9_-]+) session=([0-9a-fA-F-]{36})")
_KERNEL_ECHO = re.compile(r"kernel driver: session=(core_[0-9a-fA-F]{32})")
_SCAN_PATTERNS = (_LAUNCH_ECHO.pattern, _KERNEL_ECHO.pattern)

_ORIG_GET_DEFAULT_STORE = get_default_session_store


def _now() -> float:
    return time.time()


def _read_json(path: Path) -> object | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return None


def _write_json(path: Path, payload: object) -> bool:
    """原子写（仅用于 `PARENT_SCAN_CACHE` 派生扫描缓存，绝不用于关系账本）。"""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        logger.debug("could not write %s", path, exc_info=True)
        return False
    return True


def _get_store() -> SessionOntologyStore:
    """Resolve the authoritative `SessionOntologyStore` (honoring monkeypatches on either module)."""
    if get_default_session_store is not _ORIG_GET_DEFAULT_STORE:
        st = get_default_session_store()
    else:
        st = _store_mod.get_default_session_store()
    # If a caller/test redirected LAUNCH_LEDGER to a pre-seeded legacy JSON file
    # outside store.legacy_ledger_path, import it once strictly read-only.
    ledger_path = Path(LAUNCH_LEDGER)
    if (
        ledger_path != _DEFAULT_LAUNCH_LEDGER
        and ledger_path != st.legacy_ledger_path
        and ledger_path.is_file()
    ):
        with contextlib.suppress(Exception):
            st.import_legacy_ledger_once(ledger_path)
    return st


# ── 判据三：编号形状 ────────────────────────────────────────────────────────


def is_worker_shape(session_id: str) -> bool:
    """这个编号是不是 frago 派生出来的（第 5 版 UUID）。"""
    try:
        return uuid.UUID(session_id).version == _WORKER_UUID_VERSION
    except (ValueError, AttributeError, TypeError):
        return False


# ── 判据一：SQLite WAL 单库一等公民关系 ────────────────────────────────────


def list_ledger_relations(
    *,
    parent_id: str | None = None,
    relation_kind: str | None = None,
    include_closed: bool = True,
) -> list[dict[str, Any]]:
    """Public query returning standardized first-class session relations from SQLite single-database."""
    try:
        return _get_store().list_relations(
            parent_id=parent_id,
            relation_kind=relation_kind,
            include_closed=include_closed,
        )
    except Exception:  # noqa: BLE001
        logger.debug("could not list session relations from ontology store", exc_info=True)
        return []


def _ledger_entries() -> list[Any]:
    """Compatibility alias delegating to SQLite `list_ledger_relations()` (zero legacy JSON reads)."""
    return list_ledger_relations()


def record_relation(
    *,
    kind: RelationKind,
    child_session_id: str,
    parent_session_id: str | None,
    agent_type: str,
    cwd: str,
    prompt_head: str = "",
    anchor: dict[str, Any] | None = None,
    note: str | None = None,
    employee_id: str | None = None,
    clone_depth: int | None = None,
    label: str | None = None,
) -> bool:
    """往会话本体 SQLite 单库记一条关系，返回记上没有（永久不再写 `agent-launches.json`）。"""
    global _memo
    if kind not in RELATION_KINDS:
        return False
    if parent_session_id and child_session_id == parent_session_id:
        logger.warning(
            "Refusing self-referential relation (%s): child==parent==%s",
            kind,
            child_session_id,
        )
        return False

    norm_origin = normalize_session_origin("worker" if kind == "dispatch" else "terminal")
    entry: dict[str, Any] = {
        "child": child_session_id,
        "parent": parent_session_id or None,
        "kind": kind,
        "origin": norm_origin,
        "agent_type": agent_type,
        "cwd": cwd,
        "prompt_head": (prompt_head or "").strip()[:120],
        "at": int(_now()),
    }
    if kind == "branch":
        entry.update({"anchor": anchor, "note": note or "", "closed_at": None, "closed_by": None})
    elif kind == "clone":
        entry["is_worker"] = False
        entry["clone_depth"] = max(1, int(clone_depth or 1))
        if employee_id and str(employee_id).strip():
            entry["employee_id"] = str(employee_id).strip()
        if label and str(label).strip():
            entry["label"] = str(label).strip()
    elif employee_id and str(employee_id).strip():
        entry["employee_id"] = str(employee_id).strip()

    try:
        store = _get_store()
        written = store.upsert_relation(SessionOntologyRecord.from_dict(entry))
    except Exception:  # noqa: BLE001 — 记账失败最多让左栏认不出这层关系
        logger.debug("could not record relation for %s", child_session_id, exc_info=True)
        return False
    _memo = None
    return written


def record_launch(
    *,
    child_session_id: str,
    parent_session_id: str | None,
    agent_type: str,
    cwd: str,
    prompt_head: str = "",
) -> None:
    """记一笔「这场会话是谁派出去的」（种类为派活），父会话编号由调用方给出。"""
    record_relation(
        kind="dispatch",
        child_session_id=child_session_id,
        parent_session_id=parent_session_id,
        agent_type=agent_type,
        cwd=cwd,
        prompt_head=prompt_head,
    )


def parent_from_env() -> str | None:
    """派这次活的是哪一场会话。认不出来返回 None。"""
    with contextlib.suppress(Exception):
        from frago.session.self_id import resolve_self

        me = resolve_self()
        if me is not None and me.certain:
            return me.session_id
    return None


def record_dispatch(
    child_session_id: str,
    *,
    agent_type: str,
    cwd: str,
    prompt_head: str = "",
) -> bool:
    """记一笔派活：这场会话是 frago 派出去的；谁派的从环境里认。"""
    return record_relation(
        kind="dispatch",
        child_session_id=child_session_id,
        parent_session_id=parent_from_env(),
        agent_type=agent_type,
        cwd=cwd,
        prompt_head=prompt_head,
    )


def _load_handle_bindings() -> dict[str, str]:
    """一次性读取三家认领型内核的『启动把手 → 真实会话编号』映射表。"""
    mapping: dict[str, str] = {}
    with contextlib.suppress(Exception):
        from frago.session import agy_store, codex_store, opencode_store

        for store, field_name in (
            (agy_store, "agy_conversation_id"),
            (codex_store, "codex_session_id"),
            (opencode_store, "opencode_session_id"),
        ):
            with contextlib.suppress(Exception):
                for raw_handle, entry in store._load_bindings().items():
                    if not isinstance(entry, dict):
                        continue
                    bound = entry.get(field_name)
                    if (
                        isinstance(bound, str)
                        and bound.strip()
                        and bound.strip() != raw_handle
                    ):
                        mapping[raw_handle] = bound.strip()
    return mapping


def session_read_candidates(raw_id: str) -> Iterator[str]:
    """先按原 ID 或前缀读取，查无结果才按已认领的启动把手重试。禁止用于写操作。"""
    yield raw_id
    needle = raw_id.strip()
    if not needle:
        return
    bindings = _load_handle_bindings()
    if needle not in bindings:
        root = _async_dispatch_root()
        _, claimed = _dispatch_pairs(root, _async_dispatch_stamp(root))
        bindings = claimed | bindings
    target = bindings.get(needle)
    if not target:
        matches = [sid for handle, sid in bindings.items() if handle.startswith(needle)]
        if len(matches) != 1:
            return
        target = matches[0]
    if target and target != needle and target not in (".", "..") and Path(target).name == target:
        yield target


def _bound_session_id_for_handle(
    handle: str,
    *,
    bindings_cache: dict[str, str] | None = None,
) -> str | None:
    """若 handle 是三家认领型内核已绑定的临时启动把手，返回其绑定的真实会话编号。"""
    cleaned = (handle or "").strip()
    if not cleaned:
        return None
    if bindings_cache is not None and cleaned in bindings_cache:
        return bindings_cache[cleaned]
    with contextlib.suppress(Exception):
        from frago.session.self_id import _resolve_bound_session_id

        bound, bound_agent = _resolve_bound_session_id(cleaned)
        if bound and bound_agent is not None and bound != cleaned:
            return bound
    return None


def record_attributed_dispatch(
    child_session_id: str,
    *,
    agent_type: str,
    cwd: str,
    prompt_head: str = "",
    handle: str | None = None,
    origin: SessionOrigin | None = None,
) -> bool:
    """记一笔派活——只在非网页/人类会话、且认得出派它的那场会话时。"""
    if origin in ("human", "web", "terminal") or (handle or "").startswith("webui-"):
        return False
    clean_handle = (handle or "").strip()
    parent: str | None = None
    has_prerecorded_dispatch = False
    if clean_handle and clean_handle != child_session_id:
        pre = find_relation(clean_handle)
        if pre is not None and pre.get("kind") == "dispatch":
            pre_parent = pre.get("parent")
            if pre_parent and str(pre_parent) == child_session_id:
                logger.warning(
                    "Refusing attributed dispatch: claimed child %s equals prerecorded parent of handle %s",
                    child_session_id,
                    clean_handle,
                )
                return False
            has_prerecorded_dispatch = True
            if pre_parent and pre_parent not in (child_session_id, clean_handle):
                parent = str(pre_parent)
            if not prompt_head and pre.get("prompt_head"):
                prompt_head = str(pre["prompt_head"])

    if parent is None:
        env_parent = parent_from_env()
        if env_parent and env_parent not in (child_session_id, clean_handle):
            if _bound_session_id_for_handle(env_parent) == child_session_id:
                env_pre = find_relation(env_parent)
                if env_pre is not None and env_pre.get("kind") == "dispatch":
                    env_pre_parent = env_pre.get("parent")
                    if env_pre_parent and str(env_pre_parent) == child_session_id:
                        logger.warning(
                            "Refusing attributed dispatch: claimed child %s equals prerecorded parent of env handle %s",
                            child_session_id,
                            env_parent,
                        )
                        return False
                    has_prerecorded_dispatch = True
                    if env_pre_parent and env_pre_parent not in (child_session_id, env_parent):
                        parent = str(env_pre_parent)
                    if not prompt_head and env_pre.get("prompt_head"):
                        prompt_head = str(env_pre["prompt_head"])
            else:
                parent = env_parent

    if parent is None and not has_prerecorded_dispatch:
        return False

    existing = find_relation(child_session_id)
    trimmed_head = (prompt_head or "").strip()[:120]
    if (
        existing is not None
        and existing.get("kind") == "dispatch"
        and existing.get("parent") == parent
        and (bool(existing.get("prompt_head")) or not trimmed_head)
    ):
        return True

    return record_relation(
        kind="dispatch",
        child_session_id=child_session_id,
        parent_session_id=parent,
        agent_type=agent_type,
        cwd=cwd,
        prompt_head=prompt_head,
    )


def _parse_entry(item: Any) -> dict[str, Any] | None:
    """一条关系记录读成统一的样子；读不懂返回 None，由调用方跳过。"""
    if not isinstance(item, dict):
        return None
    child = item.get("child")
    if not isinstance(child, str) or not child.strip():
        return None
    kind = item.get("kind", "dispatch")
    if kind is None:
        kind = "dispatch"
    if kind not in RELATION_KINDS:
        return None
    parent = item.get("parent")
    if parent is not None and not isinstance(parent, str):
        return None
    closed_at = item.get("closed_at")
    return {
        **item,
        "child": child.strip(),
        "parent": (parent or "").strip() or None,
        "kind": kind,
        "closed_at": closed_at if isinstance(closed_at, int) else None,
    }


@dataclass(frozen=True)
class SessionRelation:
    """一场会话作为子会话的那层关系：种类与收口没有。会话清单原样带给页面。"""

    kind: RelationKind
    closed: bool = False


def _entry_parent_ts(entry: dict[str, Any]) -> float:
    """提取一条关系记录中父归属字段的有效写入时刻（Unix 秒）。"""
    for key in ("parent_updated_at", "at"):
        raw = entry.get(key)
        if isinstance(raw, int | float) and raw > 0:
            return float(raw)
    return 0.0


def _creates_parent_cycle(
    parents: dict[str, str],
    child: str,
    candidate_parent: str,
) -> bool:
    """检查将 ``child`` 挂到 ``candidate_parent`` 下是否会构成父子环。"""
    if not child or not candidate_parent:
        return False
    if candidate_parent == child:
        return True
    cur: str | None = candidate_parent
    visited: set[str] = {child}
    for _ in range(64):
        if not cur:
            return False
        if cur in visited:
            return True
        visited.add(cur)
        cur = parents.get(cur)
    return True


def _ledger_pairs() -> tuple[
    dict[str, str],
    set[str],
    dict[str, SessionRelation],
    dict[str, float],
    dict[str, str],
]:
    """从 SQLite 单库读取全部关系，构建 (parents, workers, relations, parent_ts, handle_bindings)。"""
    parents: dict[str, str] = {}
    workers: set[str] = set()
    relations: dict[str, SessionRelation] = {}
    parent_ts: dict[str, float] = {}
    handle_bindings = _load_handle_bindings()
    for item in list_ledger_relations():
        entry = _parse_entry(item)
        if entry is None:
            continue
        child = entry["child"]
        kind = entry["kind"]
        rel = SessionRelation(kind=kind, closed=entry["closed_at"] is not None)
        relations[child] = rel
        if kind == "dispatch":
            workers.add(child)
        bound_child = handle_bindings.get(child)
        if bound_child and bound_child != child:
            relations.setdefault(bound_child, rel)
            if kind == "dispatch":
                workers.add(bound_child)
        if kind not in ("dispatch", "branch", "handoff", "clone"):
            continue
        parent = entry["parent"]
        if parent and handle_bindings.get(parent) == child:
            parent = parents.get(parent)
        if parent and parent != child and not _creates_parent_cycle(parents, child, parent):
            ts = _entry_parent_ts(entry)
            parents[child] = parent
            if ts > 0:
                parent_ts[child] = max(parent_ts.get(child, 0.0), ts)
            if (
                bound_child
                and parent != bound_child
                and bound_child not in parents
                and not _creates_parent_cycle(parents, bound_child, parent)
            ):
                parents[bound_child] = parent
                if ts > 0:
                    parent_ts.setdefault(bound_child, ts)
    return parents, workers, relations, parent_ts, handle_bindings


def find_relation(child_session_id: str) -> dict[str, Any] | None:
    """在 SQLite 单库按主键 O(1) 查询该子会话的关系记录。没有返回 None。"""
    clean_id = str(child_session_id or "").strip()
    if not clean_id:
        return None
    try:
        raw = _get_store().get_relation(clean_id)
        return _parse_entry(raw) if raw is not None else None
    except Exception:  # noqa: BLE001
        logger.debug("could not find relation for %s", clean_id, exc_info=True)
        return None


def close_relation(
    *, child_session_id: str, parent_session_id: str, closed_by: CloseBy
) -> dict[str, Any] | None:
    """在 SQLite 单库原子地将一条分支记为已收口（幂等，首次收口为准，绝不写老 JSON）。"""
    global _memo
    store = _get_store()
    try:
        closed_rec = store.close_branch(
            child_session_id,
            closed_at=int(_now()),
            closed_by=closed_by,
            parent_session_id=parent_session_id,
        )
    except Exception as exc:
        raise OSError(f"分支收口写入 SQLite 单库失败：{store.db_path}") from exc
    if closed_rec is None:
        return None
    _memo = None
    raw = store.get_relation(child_session_id)
    return _parse_entry(raw) if raw is not None else _parse_entry(closed_rec.to_legacy_entry())


# ── 判据二：从旧会话记录里捞父子关系 ────────────────────────────────────────


def _run_rg(args: list[str]) -> str | None:
    if shutil.which("rg") is None:
        return None
    try:
        proc = subprocess.run(  # noqa: S603
            ["rg", *args],
            capture_output=True,
            text=True,
            timeout=120,
        )
    except (OSError, subprocess.SubprocessError):
        logger.debug("ripgrep invocation failed", exc_info=True)
        return None
    if proc.returncode not in (0, 1):
        logger.debug("ripgrep exited %s: %s", proc.returncode, proc.stderr[:400])
        return None
    return proc.stdout


def _derive_claude_session_id(frago_session_id: str) -> str | None:
    try:
        from frago.agent_driver.drivers.claude import claude_session_uuid

        return claude_session_uuid(frago_session_id)
    except Exception:  # noqa: BLE001
        logger.debug("could not derive claude session id", exc_info=True)
        return None


def _could_have_dispatched(
    parent: str, child: str, mtimes: dict[str, float], births: dict[str, float]
) -> bool:
    born = births.get(parent)
    last_write = mtimes.get(child)
    if not born or last_write is None:
        return True
    return last_write >= born


def _scan_launch_echoes(roots: list[Path], *, only: list[Path] | None = None) -> dict[str, str]:
    roots = [r for r in roots if r.is_dir()]
    if not roots:
        return {}
    if only is not None and not only:
        return {}
    args = ["-o", "--no-heading", "--with-filename"]
    for pattern in _SCAN_PATTERNS:
        args += ["-e", pattern]
    if only is None:
        args += ["--glob", "*.jsonl", *[str(r) for r in roots]]
    else:
        args += [str(p) for p in only]
    out = _run_rg(args)
    if not out:
        return {}

    mtimes: dict[str, float] = {}
    births: dict[str, float] = {}
    for root in roots:
        for path in root.glob("*/*.jsonl"):
            try:
                stat = path.stat()
            except OSError:
                continue
            mtimes[path.stem] = stat.st_mtime
            born = getattr(stat, "st_birthtime", 0.0)
            if born:
                births[path.stem] = born

    candidates: dict[str, set[str]] = {}
    for line in out.splitlines():
        head, sep, rest = line.partition(".jsonl:")
        if not sep:
            continue
        parent = head.rsplit("/", 1)[-1]
        echo = _LAUNCH_ECHO.search(rest)
        kernel = _KERNEL_ECHO.search(rest)
        if echo is not None:
            child = _derive_claude_session_id(echo.group(2))
        elif kernel is not None:
            child = kernel.group(1)
        else:
            continue
        if child is None or child == parent:
            continue
        if not _could_have_dispatched(parent, child, mtimes, births):
            continue
        candidates.setdefault(child, set()).add(parent)

    pairs: dict[str, str] = {}
    for child, parents in candidates.items():
        if len(parents) == 1:
            pairs[child] = next(iter(parents))
            continue
        child_at = mtimes.get(child)
        if child_at is None:
            pairs[child] = max(parents, key=lambda p: mtimes.get(p, 0.0))
            continue
        pairs[child] = min(parents, key=lambda p: abs(mtimes.get(p, 0.0) - child_at))
    return pairs


def _coreagent_scan_root() -> Path | None:
    try:
        return coreagent_store.sessions_root()
    except Exception:  # noqa: BLE001
        logger.debug("could not resolve coreagent sessions root", exc_info=True)
        return None


def _scan_roots(claude_root: Path) -> list[Path]:
    roots = [claude_root]
    core = _coreagent_scan_root()
    if core is not None and core != claude_root:
        roots.append(core)
    return roots


def _changed_since(roots: list[Path], since: float) -> list[Path] | None:
    changed: list[Path] = []
    for root in roots:
        for path in root.glob("*/*.jsonl"):
            try:
                if path.stat().st_mtime >= since:
                    changed.append(path)
            except OSError:
                continue
            if len(changed) > INCREMENTAL_FILE_CAP:
                return None
    return changed


def _scanned_pairs(projects_root: Path, *, now: float) -> dict[str, str]:
    roots = _scan_roots(projects_root)
    raw = _read_json(PARENT_SCAN_CACHE)
    cached: dict[str, str] = {}
    at: float | None = None
    if isinstance(raw, dict):
        pairs = raw.get("pairs")
        stamp = raw.get("at")
        if isinstance(stamp, int | float) and isinstance(pairs, dict):
            at = float(stamp)
            cached = {str(k): str(v) for k, v in pairs.items()}

    if at is not None and now - at < SCAN_REFRESH_S:
        return cached

    if at is not None and now - at < SCAN_MAX_AGE_S:
        changed = _changed_since(roots, at - INCREMENTAL_OVERLAP_S)
        if changed is not None:
            fresh = _scan_launch_echoes(roots, only=changed) if changed else {}
            merged = {**fresh, **cached}
            _write_json(PARENT_SCAN_CACHE, {"at": int(now), "pairs": merged})
            return merged

    pairs = _scan_launch_echoes(roots)
    _write_json(PARENT_SCAN_CACHE, {"at": int(now), "pairs": pairs})
    return pairs


# ── 合并成一份索引 ──────────────────────────────────────────────────────────


@dataclass(frozen=True)
class OriginIndex:
    """一份判完的出身索引。清单每取一次用同一份，免得同一批卡片按两份数据判。"""

    parents: dict[str, str]
    workers: frozenset[str]
    relations: dict[str, SessionRelation] = field(default_factory=dict)
    schedules: frozenset[str] = field(default_factory=frozenset)
    handle_bindings: dict[str, str] = field(default_factory=dict)

    def parent_of(self, session_id: str) -> str | None:
        return self.parents.get(session_id)

    def relation_of(self, session_id: str) -> SessionRelation | None:
        return self.relations.get(session_id)

    def origin_of(self, session_id: str) -> SessionOrigin:
        """这场会话是谁开的。"""
        if session_id in self.workers:
            return "worker"
        if session_id in self.schedules:
            return "schedule"
        relation = self.relations.get(session_id)
        if relation is not None and relation.kind in ("branch", "handoff", "clone"):
            return "human"
        if session_id in self.parents:
            return "worker"
        return "worker" if is_worker_shape(session_id) else "human"

    def is_worker(self, session_id: str) -> bool:
        """这场会话是否判定为 worker。"""
        return self.origin_of(session_id) == "worker"


def _store_schedule_ids() -> frozenset[str]:
    """从 SQLite 会话本体单库经索引直查 `origin='schedule'` 的会话集合（零 `list_all()` 拷贝）。"""
    with contextlib.suppress(Exception):
        return _get_store().list_schedule_ids()
    return frozenset()


def _async_dispatch_root() -> Path | None:
    """异步派发权威账本目录（``<FRAGO_HOME>/sessions/async_dispatches``）。"""
    with contextlib.suppress(Exception):
        from frago.session import async_dispatch

        dispatch_dir = async_dispatch.frago_home() / "sessions" / "async_dispatches"
        default_dispatch_dir = Path.home() / ".frago" / "sessions" / "async_dispatches"
        if (
            os.environ.get("PYTEST_CURRENT_TEST")
            and Path(LAUNCH_LEDGER) != _DEFAULT_LAUNCH_LEDGER
            and dispatch_dir == default_dispatch_dir
        ):
            return None
        return dispatch_dir if dispatch_dir.is_dir() else None
    return None


def _async_dispatch_stamp(dispatch_dir: Path | None) -> tuple[int, int, int] | None:
    """O(1) 目录 stat 指纹，彻底消除 4,261 文件 `glob("*.json")` 热耗。

    ``async_dispatch`` 写作业文件一律走 ``atomic_write_text``（临时文件 + ``os.replace``），
    每次新增或更新派发记录都会刷新父目录的 ``st_mtime_ns`` / ``st_ctime_ns``。
    """
    if dispatch_dir is None:
        return None
    try:
        st = dispatch_dir.stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_ctime_ns, st.st_ino)


_DispatchOrigins = tuple[dict[str, tuple[str, int]], dict[str, str]]
_dispatch_memo: tuple[Path, tuple[int, int, int] | None, _DispatchOrigins] | None = None


def _dispatch_pairs(
    dispatch_dir: Path | None,
    dispatch_stamp: tuple[int, int, int] | None,
) -> _DispatchOrigins:
    global _dispatch_memo
    if dispatch_dir is None or dispatch_stamp is None:
        return {}, {}
    if (
        _dispatch_memo is not None
        and _dispatch_memo[0] == dispatch_dir
        and _dispatch_memo[1] == dispatch_stamp
    ):
        return _dispatch_memo[2]
    with contextlib.suppress(Exception):
        from frago.session import async_dispatch

        claimed: dict[str, str] = {}
        pairs = async_dispatch.latest_dispatch_parents_by_target(dispatch_dir, handle_bindings=claimed)
        _dispatch_memo = (dispatch_dir, dispatch_stamp, (pairs, claimed))
        return pairs, claimed
    return {}, {}


def _bindings_stamp() -> tuple[tuple[int, int] | None, ...]:
    """三家认领型内核启动把手绑定表的文件指纹。"""
    stamps: list[tuple[int, int] | None] = []
    with contextlib.suppress(Exception):
        from frago.session import agy_store, codex_store, opencode_store

        for path_fn in (
            getattr(agy_store, "_bindings_path", None),
            getattr(codex_store, "_bindings_path", None),
            getattr(opencode_store, "_bindings_path", None),
        ):
            sig: tuple[int, int] | None = None
            if callable(path_fn):
                with contextlib.suppress(OSError):
                    st = Path(path_fn()).stat()
                    sig = (st.st_mtime_ns, st.st_size)
            stamps.append(sig)
    return tuple(stamps)


def _index_stamp(
    dispatch_dir: Path | None = None,
    dispatch_stamp: tuple[int, int, int] | None = None,
) -> tuple[
    str | None,
    tuple[int | None, int] | None,
    tuple[int, int, int] | None,
    tuple[tuple[int, int] | None, ...],
]:
    """合并 SQLite 单库 `store_meta['relations_version']` 刚性血缘水印、异步派发目录指纹与认领绑定表指纹。

    遵循 OntoClean ``+R`` / ``~R`` 刚性分层：高频 ``session_state`` 步数与生命周期状态写入
    不递增 ``relations_version``，杜绝日志流写入击穿出身索引缓存。
    """
    db_key: str | None = None
    rel_ver: tuple[int | None, int] | None = None
    with contextlib.suppress(Exception):
        store = _get_store()
        db_key = str(store.db_path)
        rel_ver = store.relations_version()
    if dispatch_stamp is None and dispatch_dir is not None:
        dispatch_stamp = _async_dispatch_stamp(dispatch_dir)
    return (db_key, rel_ver, dispatch_stamp, _bindings_stamp())


_memo: tuple[
    float,
    OriginIndex,
    tuple[
        str | None,
        tuple[int | None, int] | None,
        tuple[int, int, int] | None,
        tuple[tuple[int, int] | None, ...],
    ],
] | None = None


def load_origin_index(
    *,
    projects_root: Path | None = None,
    now: float | None = None,
    use_memo: bool = True,
) -> OriginIndex:
    """取出身索引。基于 SQLite WAL 索引查询与 ``relations_version`` 刚性水印缓存失效。"""
    global _memo
    clock = _now() if now is None else now
    dispatch_dir = _async_dispatch_root()
    dispatch_stamp = _async_dispatch_stamp(dispatch_dir)
    stamp = _index_stamp(dispatch_dir, dispatch_stamp)
    if (
        use_memo
        and _memo is not None
        and clock - _memo[0] < MEMO_TTL_S
        and _memo[2] == stamp
    ):
        return _memo[1]

    parents, workers, relations, parent_ts, handle_bindings = _ledger_pairs()
    schedules = _store_schedule_ids()
    scanned = _scanned_pairs(projects_root or CLAUDE_PROJECTS_DIR, now=clock)
    merged = dict(scanned)
    merged.update(parents)
    merged_relations = {child: SessionRelation(kind="dispatch") for child in scanned}
    merged_relations.update(relations)
    merged_workers = set(workers)

    dispatch_pairs, claimed = _dispatch_pairs(dispatch_dir, dispatch_stamp)
    handle_bindings = claimed | handle_bindings
    for raw_child, (raw_caller, dispatch_ts) in dispatch_pairs.items():
        caller = raw_caller
        if handle_bindings.get(caller) == raw_child:
            caller = merged.get(caller) or ""
        if not caller:
            continue
        targets = [raw_child]
        bound_child = handle_bindings.get(raw_child)
        if bound_child and bound_child != raw_child:
            targets.append(bound_child)
        for target in targets:
            existing_rel = merged_relations.get(target)
            if existing_rel is not None and existing_rel.kind in ("branch", "handoff"):
                continue
            merged_workers.add(target)
            if existing_rel is None:
                merged_relations[target] = SessionRelation(kind="dispatch")
            if caller == target:
                continue
            current_parent = merged.get(target)
            if current_parent == caller:
                continue
            should_adopt = current_parent is None or (
                dispatch_ts >= parent_ts.get(target, 0.0)
            )
            if should_adopt and not _creates_parent_cycle(merged, target, caller):
                merged[target] = caller

    index = OriginIndex(
        parents=merged,
        workers=frozenset(merged_workers),
        relations=merged_relations,
        schedules=schedules,
        handle_bindings=handle_bindings,
    )
    if use_memo:
        _memo = (clock, index, stamp)
    return index


def clear_cache() -> None:
    """把扫描缓存与进程内那份都丢掉（不影响 SQLite 权威持久化库）。"""
    global _memo, _dispatch_memo
    _memo = None
    _dispatch_memo = None
    with contextlib.suppress(OSError):
        PARENT_SCAN_CACHE.unlink()
