"""会话详情页的「派生子会话与运行中子进程」只读探测服务。

解决用户在会话详情页看不到「谁起的、派生了哪些子会话/子进程、现在是否还在跑」的盲区：
1. ``session_origin``（关系账 + 历史扫描缓存）：覆盖 ``dispatch``（worker）、``branch``（分支）、
   ``handoff``（交接）父子关系，同时给出本会话自身「由谁启动」（``launched_by``）。
2. ``async_dispatch``（异步派发任务单）：覆盖正在排队/运行/回传中的 worker 与员工调用，
   即使目标会话尚未落盘首条记录也能立即看到。
3. 进程树探测（``tmux list-panes`` + ``ps`` + ``coreagent_runner``）：覆盖 ``claude --resume``、
   ``agy``、``codex``、``opencode``、``frago-core`` 等在会话运行期间直接拉起的后台命令、
   subshell 与 CLI 子进程（包括在外部终端直接执行 ``claude --resume <sid>`` 启动的场景）。

分层：服务层。可 import ``session/`` 与同级 ``services/``，NEVER import ``cli/``。
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import subprocess
import sys
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from frago.agent_driver.tmux_session import _SHELL_COMMANDS, tmux_name_for
from frago.server.services import (
    coreagent_runner,
    tmux_sessions_service,
    workbench_groups,
    workbench_titles,
)
from frago.server.services.ui_session_runner import _accepts_kw
from frago.session import record_reader, session_origin
from frago.session.session_index import IN_PROGRESS_KINDS

logger = logging.getLogger(__name__)

_DISPATCH_STARTUP_GRACE_MS = 60_000
_DISPATCH_REPLY_OVERTAKEN_GRACE_MS = 5_000
_MAX_DESCENDANT_DEPTH = 8
_PROBE_ENV_TTL_S = 4.0

_AGENT_COMM_HINTS = ("claude", "codex", "opencode", "agy", "frago-core")
_WRAPPER_COMMS = {"python", "python3", "python3.11", "python3.12", "python3.13", "python3.14", "uv"}
_PROBE_COMMS = {"ps", "tmux"}
_LINKED_SID_RE = re.compile(
    r"(?:--session-id|--resume|--conversation)(?:=|\s+)([A-Za-z0-9_-]{8,128})"
)
_CLI_SID_EXTRACT_RE = re.compile(
    r"(?:--resume|--session-id|--conversation)(?:=|\s+)([^\s]+)"
    r"|(?:^|\s)(?:claude|codex|opencode|agy)\b[^\n]*?\s-r\s+([^\s]+)",
    re.IGNORECASE,
)
_CLI_SID_PATTERN_TMPL = (
    r"(?:--resume|--session-id|--conversation)(?:=|\s+){sid}(?:\s|$)"
    r"|(?:^|\s)(?:claude|codex|opencode|agy)\b[^\n]*\s-r\s+{sid}(?:\s|$)"
)
_DEFAULT_FIND_FOR_SESSION = tmux_sessions_service.find_for_session
_CANONICAL_TMUX_SID_RE = re.compile(
    r"^(?:[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}|core_[0-9a-fA-F]+|ses_[A-Za-z0-9_-]+)$"
)


@dataclass(frozen=True)
class _ProcInfo:
    pid: int
    ppid: int
    state: str
    etime: str
    comm: str
    args: str


@dataclass(frozen=True)
class _PaneInfo:
    session_name: str
    pane_pid: int
    pane_command: str


def _iso_to_epoch_ms(raw: str | None) -> int | None:
    if not raw or not isinstance(raw, str):
        return None
    try:
        return int(datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError:
        return None


def _short_comm(raw_comm: str, args: str) -> str:
    cleaned = (raw_comm or "").strip()
    if cleaned:
        name = Path(cleaned).name
        if name:
            return name
    first = (args or "").strip().split(" ", 1)[0]
    return Path(first).name if first else "process"


def _is_shell_comm(comm: str) -> bool:
    base = Path(comm).name.lstrip("-").lower()
    return base in _SHELL_COMMANDS or f"-{base}" in _SHELL_COMMANDS


def _is_zombie(state: str) -> bool:
    return (state or "").strip().upper().startswith("Z")


def _snapshot_processes() -> tuple[dict[int, _ProcInfo], dict[int, list[int]]]:
    """一次 ``ps`` 抓取进程表与父子 PID 映射。异常时返回空表，绝不阻断接口。"""
    comm_col = "ucomm=" if sys.platform == "darwin" else "comm="
    try:
        proc = subprocess.run(
            ["ps", "-eo", f"pid=,ppid=,state=,etime=,{comm_col},args="],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode != 0:
            return {}, {}
    except (OSError, subprocess.SubprocessError):
        return {}, {}

    procs: dict[int, _ProcInfo] = {}
    children_by_pid: dict[int, list[int]] = {}
    for line in (proc.stdout or "").splitlines():
        parts = line.split(None, 5)
        if len(parts) < 5:
            continue
        try:
            pid = int(parts[0])
            ppid = int(parts[1])
        except ValueError:
            continue
        state = parts[2].strip()
        etime = parts[3].strip()
        raw_comm = parts[4].strip()
        args = parts[5].strip() if len(parts) > 5 else raw_comm
        comm = _short_comm(raw_comm, args)
        procs[pid] = _ProcInfo(
            pid=pid,
            ppid=ppid,
            state=state,
            etime=etime,
            comm=comm,
            args=args,
        )
        children_by_pid.setdefault(ppid, []).append(pid)
    return procs, children_by_pid


def _tmux_panes() -> dict[str, list[_PaneInfo]]:
    """通过 tmux_sessions_service._tmux 抓取全部活跃窗格及根 PID。"""
    out: dict[str, list[_PaneInfo]] = {}
    try:
        raw = tmux_sessions_service._tmux(
            "list-panes",
            "-a",
            "-F",
            "#{session_name}\t#{pane_pid}\t#{pane_current_command}",
        )
    except Exception:  # noqa: BLE001
        return {}
    for line in (raw or "").splitlines():
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        sname = parts[0].strip()
        try:
            pane_pid = int(parts[1].strip())
        except ValueError:
            continue
        pane_cmd = parts[2].strip() if len(parts) > 2 else ""
        if sname:
            out.setdefault(sname, []).append(
                _PaneInfo(session_name=sname, pane_pid=pane_pid, pane_command=pane_cmd)
            )
    return out


def _matches_session_cli(args: str, sid: str) -> bool:
    if not args or not sid or sid not in args:
        return False
    pattern = re.compile(_CLI_SID_PATTERN_TMPL.format(sid=re.escape(sid)), re.IGNORECASE)
    return pattern.search(args) is not None


def _is_agent_process(proc: _ProcInfo) -> bool:
    low_comm = proc.comm.lower()
    low_args = proc.args.lower()
    if any(hint in low_comm for hint in _AGENT_COMM_HINTS):
        return True
    if any(
        token in low_args
        for token in (
            "frago-core",
            "@anthropic-ai/claude-code",
            "/claude ",
            "claude --resume",
            "claude --session-id",
            "agy --",
            "codex ",
            "opencode ",
        )
    ):
        return True
    # Claude Code 在 macOS 上常把 argv[0] 设为版本号（如 2.1.281）
    return bool(re.match(r"^\d+\.\d+\.\d+$", low_comm))


def _is_coreagent_pane_host(proc: _ProcInfo) -> bool:
    return "frago.agent_driver.coreagent_pane_host" in proc.args


def _extract_linked_sid(args: str, self_sid: str) -> str | None:
    for m in _LINKED_SID_RE.finditer(args or ""):
        cand = m.group(1).strip()
        if cand and cand != self_sid:
            return cand
    return None


def _classify_process_kind(proc: _ProcInfo) -> str:
    low_args = proc.args.lower()
    if (
        "frago agent" in low_args
        or "frago employee" in low_args
        or _is_agent_process(proc)
    ):
        return "agent_cli"
    if _is_shell_comm(proc.comm):
        return "subshell"
    return "command"


def _clip_title(title: str, limit: int = 36) -> str:
    collapsed = " ".join((title or "").split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: limit - 1].rstrip() + "…"


def _relation_label(
    relation_kind: str | None,
    *,
    is_direct: bool,
    launcher_title: str,
    dispatch_kind: str | None = None,
) -> str:
    prefix = "由当前会话" if is_direct else f"由子会话「{_clip_title(launcher_title)}」"
    if relation_kind == "branch":
        return f"{prefix}分出分支"
    if relation_kind == "handoff":
        return f"{prefix}交接"
    if relation_kind == "clone" or dispatch_kind == "clone":
        return f"{prefix}启动同岗分身"
    if dispatch_kind == "employee":
        return f"{prefix}调用员工"
    return f"{prefix}派发"


@dataclass
class _ProbeEnvSnapshot:
    """短 TTL 单飞共享的全局探测快照：合并并发/高频 ``/children`` 轮询的 ``ps`` / ``tmux`` / 卡片 / 派发扫描。"""

    captured_mono: float
    cache_key: tuple[Any, ...]
    cards: list[Any]
    cards_by_sid: dict[str, Any]
    titles: dict[str, str]
    open_names: set[str]
    core_alive: dict[str, bool]
    core_snaps: dict[str, coreagent_runner.LiveSessionSnapshot]
    local_ops_ids: set[str]
    origin_idx: Any
    relation_entries_by_child: dict[str, dict[str, Any]]
    procs: dict[int, _ProcInfo]
    children_by_pid: dict[int, list[int]]
    cli_pids_by_sid: dict[str, list[int]]
    panes_by_name: dict[str, list[_PaneInfo]]
    tmux_by_pid: dict[int, str]
    dispatch_jobs_by_caller: dict[str, list[Any]]
    dispatch_jobs_by_target: dict[str, list[Any]]
    resolved_tmux_cache: dict[str, str | None] = field(default_factory=dict)
    resolved_tmux_lock: threading.Lock = field(default_factory=threading.Lock)


_PROBE_ENV_CACHE_LOCK = threading.Lock()
_PROBE_ENV_REFRESH_LOCK = threading.Lock()
_PROBE_ENV_CACHE: _ProbeEnvSnapshot | None = None


def clear_probe_cache() -> None:
    """清空 ``probe_session_children`` 共享短 TTL 快照缓存（供单测隔离与按需强制刷新使用）。"""
    global _PROBE_ENV_CACHE
    with _PROBE_ENV_CACHE_LOCK:
        _PROBE_ENV_CACHE = None


def _index_cli_pids_by_sid(procs: dict[int, _ProcInfo]) -> dict[str, list[int]]:
    """一次线性扫描预索引全机进程命令行中的会话编号，将逐子会话 O(children * procs) 压至 O(1)。"""
    by_sid: dict[str, list[int]] = {}
    for pid, proc in procs.items():
        if _is_zombie(proc.state) or not proc.args:
            continue
        seen_for_pid: set[str] = set()
        for m in _CLI_SID_EXTRACT_RE.finditer(proc.args):
            cand = (m.group(1) or m.group(2) or "").strip()
            if not cand or cand in seen_for_pid:
                continue
            seen_for_pid.add(cand)
            by_sid.setdefault(cand, []).append(pid)
    return by_sid


def _index_tmux_by_pid(
    panes_by_name: dict[str, list[_PaneInfo]],
    children_by_pid: dict[int, list[int]],
) -> dict[int, str]:
    """将全部 tmux 窗格根进程及其子树 PID 反向映射到所属 tmux 会话名，支持 O(1) 反查。"""
    tmux_by_pid: dict[int, str] = {}
    for tname, panes in panes_by_name.items():
        for pane in panes:
            stack = [pane.pane_pid]
            while stack:
                cur = stack.pop()
                if cur in tmux_by_pid:
                    continue
                tmux_by_pid[cur] = tname
                stack.extend(children_by_pid.get(cur, ()))
    return tmux_by_pid


def _load_public_relation_entries() -> dict[str, dict[str, Any]]:
    """通过公开关系查询接口读取关系条目（预留 WP-1 SQLite ``list_ledger_relations`` 无缝合流，不碰私有 ``_ledger_entries``）。"""
    out: dict[str, dict[str, Any]] = {}
    list_relations = getattr(session_origin, "list_ledger_relations", None)
    if callable(list_relations):
        try:
            for item in list_relations():
                if not isinstance(item, Mapping):
                    continue
                child = str(item.get("child") or item.get("child_session_id") or "").strip()
                if not child:
                    continue
                normalized = dict(item)
                normalized.setdefault("child", child)
                if "parent" not in normalized and item.get("parent_session_id"):
                    normalized["parent"] = str(item["parent_session_id"]).strip()
                out[child] = normalized
        except Exception as exc:  # noqa: BLE001
            logger.warning("调用 session_origin.list_ledger_relations 失败：%s", exc)
    return out


def _probe_env_cache_key() -> tuple[Any, ...]:
    from frago.session import async_dispatch

    return (
        os.environ.get("PYTEST_CURRENT_TEST"),
        id(record_reader.list_sessions),
        id(workbench_titles.load),
        id(tmux_sessions_service.open_session_names),
        id(tmux_sessions_service.find_for_session),
        id(coreagent_runner.live_states),
        id(coreagent_runner.live_snapshot),
        id(workbench_groups.local_ops_session_ids),
        id(session_origin.load_origin_index),
        id(getattr(session_origin, "list_ledger_relations", None)),
        id(_snapshot_processes),
        id(_tmux_panes),
        id(async_dispatch.list_dispatch_jobs),
    )


def _get_or_refresh_probe_env(*, ttl_s: float = _PROBE_ENV_TTL_S) -> _ProbeEnvSnapshot:
    """短 TTL 单飞共享环境快照：同一窗口内并发或高频轮询共享 1 次 ``ps`` / ``tmux`` / 卡片 / 派发采集。"""
    global _PROBE_ENV_CACHE
    cache_key = _probe_env_cache_key()
    now_mono = time.monotonic()
    with _PROBE_ENV_CACHE_LOCK:
        cached = _PROBE_ENV_CACHE
        if (
            cached is not None
            and cached.cache_key == cache_key
            and (now_mono - cached.captured_mono) < max(0.0, float(ttl_s))
        ):
            return cached

    with _PROBE_ENV_REFRESH_LOCK:
        now_mono = time.monotonic()
        with _PROBE_ENV_CACHE_LOCK:
            cached = _PROBE_ENV_CACHE
            if (
                cached is not None
                and cached.cache_key == cache_key
                and (now_mono - cached.captured_mono) < max(0.0, float(ttl_s))
            ):
                return cached

        cards = list(record_reader.list_sessions())
        cards_by_sid = {c.session_id: c for c in cards}
        titles = dict(workbench_titles.load() or {})
        open_names = set(tmux_sessions_service.open_session_names() or ())
        core_alive = dict(coreagent_runner.live_states() or {})
        core_snaps = {s.session_id: s for s in (coreagent_runner.live_snapshot() or ())}
        local_ops_ids = set(workbench_groups.local_ops_session_ids() or ())
        origin_idx = session_origin.load_origin_index()
        relation_entries_by_child = _load_public_relation_entries()
        procs, children_by_pid = _snapshot_processes()
        cli_pids_by_sid = _index_cli_pids_by_sid(procs)
        panes_by_name = _tmux_panes()
        tmux_by_pid = _index_tmux_by_pid(panes_by_name, children_by_pid)

        dispatch_jobs: list[Any] = []
        try:
            from frago.session import async_dispatch

            list_fn = async_dispatch.list_dispatch_jobs
            if _accepts_kw(list_fn, "_reconcile"):
                dispatch_jobs = list(list_fn(active_only=False, _reconcile=False))
            else:
                dispatch_jobs = list(list_fn(active_only=False))
        except Exception as exc:  # noqa: BLE001
            logger.warning("探测子会话读取派发单失败，按空表继续：%s", exc)
            dispatch_jobs = []

        dispatch_jobs_by_caller: dict[str, list[Any]] = {}
        dispatch_jobs_by_target: dict[str, list[Any]] = {}
        for job in dispatch_jobs:
            cid = (getattr(job, "caller_session_id", None) or "").strip()
            tid = (getattr(job, "target_session_id", None) or "").strip()
            if cid:
                dispatch_jobs_by_caller.setdefault(cid, []).append(job)
            if tid:
                dispatch_jobs_by_target.setdefault(tid, []).append(job)

        snap = _ProbeEnvSnapshot(
            captured_mono=time.monotonic(),
            cache_key=cache_key,
            cards=cards,
            cards_by_sid=cards_by_sid,
            titles=titles,
            open_names=open_names,
            core_alive=core_alive,
            core_snaps=core_snaps,
            local_ops_ids=local_ops_ids,
            origin_idx=origin_idx,
            relation_entries_by_child=relation_entries_by_child,
            procs=procs,
            children_by_pid=children_by_pid,
            cli_pids_by_sid=cli_pids_by_sid,
            panes_by_name=panes_by_name,
            tmux_by_pid=tmux_by_pid,
            dispatch_jobs_by_caller=dispatch_jobs_by_caller,
            dispatch_jobs_by_target=dispatch_jobs_by_target,
        )
        with _PROBE_ENV_CACHE_LOCK:
            _PROBE_ENV_CACHE = snap
        return snap


def _resolve_tmux_name_fast(clean_sid: str, env: _ProbeEnvSnapshot) -> str | None:
    """零子进程优先解析 ``clean_sid`` 对应的非标准 tmux 名称，按需缓存回退结果，避免逐个 ``capture-pane`` 拖慢接口。"""
    expected = tmux_name_for(clean_sid)
    if expected in env.panes_by_name or not env.panes_by_name:
        return None
    with env.resolved_tmux_lock:
        if clean_sid in env.resolved_tmux_cache:
            return env.resolved_tmux_cache[clean_sid]

    resolved: str | None = None
    # 1. O(1) 从预索引命令行进程树反查所属 tmux 会话
    for pid in env.cli_pids_by_sid.get(clean_sid, ()):
        tname = env.tmux_by_pid.get(pid)
        if tname and tname in env.panes_by_name:
            resolved = tname
            break

    # 2. 检查三家认领型内核的启动把手绑定表（纯内存/文件查表，不 fork tmux）
    if resolved is None:
        frago_panes = [name for name in env.panes_by_name if name.startswith("frago-agent-")]
        if frago_panes:
            with contextlib.suppress(Exception):
                from frago.session import agy_store, codex_store, opencode_store

                for pname in frago_panes:
                    handle = pname[len("frago-agent-") :]
                    if not handle:
                        continue
                    if (
                        codex_store.get_binding(handle) == clean_sid
                        or opencode_store.get_binding(handle) == clean_sid
                        or agy_store.get_binding(handle) == clean_sid
                    ):
                        resolved = pname
                        break

    # 3. 仅当存在非规范业务把手名（或单测显式打桩 find_for_session）时才回退 tmux_sessions_service.find_for_session
    if resolved is None:
        find_fn = tmux_sessions_service.find_for_session
        has_custom_handle = any(
            name.startswith("frago-agent-")
            and not _CANONICAL_TMUX_SID_RE.match(name[len("frago-agent-") :])
            for name in env.panes_by_name
        )
        if find_fn is not _DEFAULT_FIND_FOR_SESSION or has_custom_handle:
            with contextlib.suppress(Exception):
                link = find_fn(clean_sid)
                if link is not None:
                    resolved = link.name

    with env.resolved_tmux_lock:
        env.resolved_tmux_cache[clean_sid] = resolved
    return resolved


def _collect_session_processes(
    target_sid: str,
    *,
    host_title: str,
    is_main_session: bool,
    procs: dict[int, _ProcInfo],
    children_by_pid: dict[int, list[int]],
    panes_by_name: dict[str, list[_PaneInfo]],
    core_snaps: dict[str, coreagent_runner.LiveSessionSnapshot],
    resolved_tmux_name: str | None = None,
    cli_pids_by_sid: dict[str, list[int]] | None = None,
) -> tuple[bool, str, bool, list[dict[str, Any]], set[str]]:
    """探测某场会话此刻活着的宿主进程及其全部派生子进程。

    返回 ``(host_alive, host_mode, external_host_alive, child_processes, linked_session_ids_found_in_args)``。
    其中 ``host_mode`` 区分平台托管与外部独立接入：
    ``'none' | 'managed_tmux' | 'managed_coreagent' | 'external_cli'``；
    ``external_host_alive`` 仅当探测到脱离平台托管的外部 CLI 进程时为 ``True``。
    """
    if not procs:
        return False, "none", False, [], set()

    self_pid = os.getpid()
    host_alive = False
    managed_tmux_alive = False
    managed_coreagent_alive = False
    external_host_alive = False
    agent_root_pids: list[int] = []
    extra_child_seeds: list[tuple[int, int, str]] = []  # (pid, launcher_pid, launcher_comm)
    seen_roots: set[int] = set()
    managed_host_pids: set[int] = set()

    def _mark_managed_subtree(root_pid: int) -> None:
        stack = [root_pid]
        while stack:
            cur = stack.pop()
            if cur in managed_host_pids:
                continue
            managed_host_pids.add(cur)
            stack.extend(children_by_pid.get(cur, []))

    # 1. Tmux 窗格：frago-agent-<sid> 或屏幕反查命中的 tmux 会话（平台自家托管）
    tmux_names: list[str] = []
    expected_tmux = tmux_name_for(target_sid)
    if expected_tmux in panes_by_name:
        tmux_names.append(expected_tmux)
    if resolved_tmux_name and resolved_tmux_name in panes_by_name and resolved_tmux_name not in tmux_names:
        tmux_names.append(resolved_tmux_name)

    for tname in tmux_names:
        for pane in panes_by_name.get(tname, []):
            ppid = pane.pane_pid
            pane_proc = procs.get(ppid)
            if pane_proc is None or _is_zombie(pane_proc.state):
                continue
            _mark_managed_subtree(ppid)

            if _is_coreagent_pane_host(pane_proc):
                for cid in children_by_pid.get(ppid, []):
                    cproc = procs.get(cid)
                    if cproc is None or _is_zombie(cproc.state):
                        continue
                    if _is_agent_process(cproc):
                        host_alive = True
                        managed_tmux_alive = True
                        if cid not in seen_roots:
                            seen_roots.add(cid)
                            agent_root_pids.append(cid)
                    elif cproc.comm not in _PROBE_COMMS:
                        extra_child_seeds.append((cid, ppid, pane_proc.comm))
            elif _is_shell_comm(pane_proc.comm):
                direct_kids = [
                    cid
                    for cid in children_by_pid.get(ppid, [])
                    if cid in procs and not _is_zombie(procs[cid].state)
                ]
                main_agent_cid: int | None = None
                for cid in direct_kids:
                    cproc = procs[cid]
                    if _is_agent_process(cproc) or (
                        not _is_shell_comm(cproc.comm)
                        and cproc.comm not in _PROBE_COMMS
                        and cproc.comm == pane.pane_command
                    ):
                        main_agent_cid = cid
                        break
                if main_agent_cid is not None:
                    host_alive = True
                    managed_tmux_alive = True
                    if main_agent_cid not in seen_roots:
                        seen_roots.add(main_agent_cid)
                        agent_root_pids.append(main_agent_cid)
                for cid in direct_kids:
                    if cid == main_agent_cid:
                        continue
                    cproc = procs[cid]
                    if cproc.comm in _PROBE_COMMS:
                        continue
                    extra_child_seeds.append((cid, ppid, pane_proc.comm))
            elif _is_agent_process(pane_proc):
                host_alive = True
                managed_tmux_alive = True
                if ppid not in seen_roots:
                    seen_roots.add(ppid)
                    agent_root_pids.append(ppid)

    # 2. CoreAgent 进程内常驻 runner PID（平台自家托管）
    snap = core_snaps.get(target_sid)
    if snap is not None and snap.pid and snap.pid in procs and not _is_zombie(procs[snap.pid].state):
        _mark_managed_subtree(snap.pid)
        host_alive = True
        managed_coreagent_alive = True
        if snap.pid not in seen_roots:
            seen_roots.add(snap.pid)
            agent_root_pids.append(snap.pid)

    # 3. 命令行直连（脱离平台托管的外部终端直连，如 `claude --resume <sid>` / `agy --conversation <sid>`）
    if cli_pids_by_sid is not None:
        cli_matched_pids = [
            pid
            for pid in cli_pids_by_sid.get(target_sid, ())
            if pid in procs and not _is_zombie(procs[pid].state)
        ]
    else:
        cli_matched_pids = []
        for pid, proc in procs.items():
            if _is_zombie(proc.state):
                continue
            if _matches_session_cli(proc.args, target_sid):
                cli_matched_pids.append(pid)
    cli_matched_set = set(cli_matched_pids)
    for pid in cli_matched_pids:
        if pid in seen_roots or pid in managed_host_pids:
            continue
        proc = procs[pid]
        # 若同 sid 下已有更内层的真实 agent 子进程匹配，则跳过外层 wrapper shell / python / uv
        if (_is_shell_comm(proc.comm) or proc.comm in _WRAPPER_COMMS) and any(
            cid in cli_matched_set for cid in children_by_pid.get(pid, [])
        ):
            continue
        parent = procs.get(proc.ppid)
        if parent is not None and parent.pid in cli_matched_set and not (
            _is_shell_comm(parent.comm) or parent.comm in _WRAPPER_COMMS
        ):
            continue
        host_alive = True
        external_host_alive = True
        seen_roots.add(pid)
        agent_root_pids.append(pid)

    # 4. 沿进程树按「顶层命令」收口归并：每条由会话拉起的独立命令记为 1 项，
    # 其衍生的管道段、并行 worker（如 vitest/esbuild）等孙子进程折叠收入 subprocesses 明细。
    collected: list[dict[str, Any]] = []
    visited_child_pids: set[int] = set(seen_roots)
    linked_sids: set[str] = set()
    tmux_label = tmux_names[0] if tmux_names else None
    source = "tmux_pane" if tmux_names else ("coreagent_runner" if snap is not None else "process_tree")

    def _collect_descendants(
        parent_pid: int,
        out_subprocesses: list[dict[str, Any]],
        out_linked: list[str],
    ) -> None:
        for child_pid in children_by_pid.get(parent_pid, []):
            if child_pid in visited_child_pids or child_pid == self_pid:
                continue
            child_proc = procs.get(child_pid)
            if child_proc is None or _is_zombie(child_proc.state):
                continue
            if child_proc.comm in _PROBE_COMMS and (
                "pid=,ppid=" in child_proc.args or "list-panes" in child_proc.args
            ):
                continue
            visited_child_pids.add(child_pid)

            sub_linked_sid = _extract_linked_sid(child_proc.args, target_sid)
            if sub_linked_sid:
                linked_sids.add(sub_linked_sid)
                out_linked.append(sub_linked_sid)

            out_subprocesses.append(
                {
                    "pid": child_proc.pid,
                    "ppid": child_proc.ppid,
                    "comm": child_proc.comm,
                    "command": child_proc.args,
                    "elapsed": child_proc.etime,
                    "state": child_proc.state,
                    "kind": _classify_process_kind(child_proc),
                    "linked_session_id": sub_linked_sid,
                }
            )
            _collect_descendants(child_pid, out_subprocesses, out_linked)

    def _collect_top_command(
        pid: int,
        direct_parent_pid: int,
        root_comm: str,
    ) -> None:
        if pid in visited_child_pids or pid == self_pid:
            return
        proc = procs.get(pid)
        if proc is None or _is_zombie(proc.state):
            return
        # 跳过探针自身与无意义的 `ps` 命令
        if proc.comm in _PROBE_COMMS and ("pid=,ppid=" in proc.args or "list-panes" in proc.args):
            return
        visited_child_pids.add(pid)

        parent_proc = procs.get(direct_parent_pid)
        parent_comm = parent_proc.comm if parent_proc else root_comm
        clipped_host = _clip_title(host_title)
        if is_main_session:
            launched_by_label = f"由当前会话主进程 ({parent_comm} · PID {direct_parent_pid}) 启动"
        else:
            launched_by_label = (
                f"由子会话「{clipped_host}」主进程 ({parent_comm} · PID {direct_parent_pid}) 启动"
            )

        subprocesses: list[dict[str, Any]] = []
        descendant_linked: list[str] = []
        _collect_descendants(pid, subprocesses, descendant_linked)

        linked_sid = _extract_linked_sid(proc.args, target_sid)
        if linked_sid:
            linked_sids.add(linked_sid)
        elif descendant_linked:
            linked_sid = descendant_linked[0]

        kind = _classify_process_kind(proc)
        if kind == "subshell" and any(sp["kind"] == "agent_cli" for sp in subprocesses):
            kind = "agent_cli"

        collected.append(
            {
                "pid": proc.pid,
                "ppid": proc.ppid,
                "comm": proc.comm,
                "command": proc.args,
                "elapsed": proc.etime,
                "state": proc.state,
                "is_running": True,
                "kind": kind,
                "source": source,
                "tmux_name": tmux_label,
                "host_session_id": target_sid,
                "launched_by_pid": direct_parent_pid,
                "launched_by_comm": parent_comm,
                "launched_by_session_id": target_sid,
                "launched_by_label": launched_by_label,
                "linked_session_id": linked_sid,
                "subprocess_count": len(subprocesses),
                "subprocesses": subprocesses,
            }
        )

    for root_pid in agent_root_pids:
        root_proc = procs.get(root_pid)
        root_comm = root_proc.comm if root_proc else "agent"
        for cid in children_by_pid.get(root_pid, []):
            _collect_top_command(cid, root_pid, root_comm)

    for cid, lpid, lcomm in extra_child_seeds:
        _collect_top_command(cid, lpid, lcomm)

    if external_host_alive:
        host_mode = "external_cli"
    elif managed_tmux_alive:
        host_mode = "managed_tmux"
    elif managed_coreagent_alive:
        host_mode = "managed_coreagent"
    else:
        host_mode = "none"

    return host_alive, host_mode, external_host_alive, collected, linked_sids


def probe_session_children(sid: str) -> dict[str, Any]:
    """探测会话 ``sid`` 的启动来源、派生子会话与运行中子进程。

    会话编号不属于任何已知家族时抛出 :class:`UnknownSessionFamily`。
    """
    clean_sid = (sid or "").strip()
    record_reader.detect_family(clean_sid)

    env = _get_or_refresh_probe_env()
    cards = env.cards
    cards_by_sid = env.cards_by_sid
    titles = env.titles
    open_names = env.open_names
    core_alive = env.core_alive
    core_snaps = env.core_snaps
    local_ops_ids = env.local_ops_ids
    origin_idx = env.origin_idx
    procs = env.procs
    children_by_pid = env.children_by_pid
    cli_pids_by_sid = env.cli_pids_by_sid
    panes_by_name = env.panes_by_name
    relation_entries_by_child = env.relation_entries_by_child
    dispatch_jobs_by_caller = env.dispatch_jobs_by_caller
    dispatch_jobs_by_target = env.dispatch_jobs_by_target

    def _title_of(target: str) -> str:
        if target in titles:
            return titles[target]
        card = cards_by_sid.get(target)
        if card is not None and card.title:
            return card.title
        return target

    # 1. 从公开关系索引 + SessionCard 归并全部父子边（严禁直读 session_origin._ledger_entries）
    children_by_parent: dict[str, list[str]] = {}
    parent_of: dict[str, str] = {}
    relation_of: dict[str, str] = {}

    def _register_edge(parent_id: str | None, child_id: str | None, rel_kind: str | None) -> None:
        p = (parent_id or "").strip()
        c = (child_id or "").strip()
        if not p or not c or p == c:
            return
        parent_of[c] = p
        if rel_kind:
            relation_of[c] = rel_kind
        bucket = children_by_parent.setdefault(p, [])
        if c not in bucket:
            bucket.append(c)

    for c in cards:
        rel_kind = c.relation.kind if c.relation is not None else (
            "dispatch" if c.origin == "worker" else None
        )
        _register_edge(c.parent_session_id, c.session_id, rel_kind)

    for child_id, p_id in origin_idx.parents.items():
        rel = origin_idx.relation_of(child_id)
        _register_edge(p_id, child_id, rel.kind if rel is not None else "dispatch")

    for child_id, entry in relation_entries_by_child.items():
        _register_edge(entry.get("parent"), child_id, entry.get("kind"))

    # 2. 解析当前会话自身的「由谁启动」(launched_by)
    own_card = cards_by_sid.get(clean_sid)
    own_parent = parent_of.get(clean_sid) or (own_card.parent_session_id if own_card else None)
    own_rel_kind = relation_of.get(clean_sid) or (
        own_card.relation.kind if own_card and own_card.relation else None
    )
    own_origin = (
        "schedule"
        if clean_sid in local_ops_ids
        else (own_card.origin if own_card else origin_idx.origin_of(clean_sid))
    )
    inbound_jobs = dispatch_jobs_by_target.get(clean_sid) or ()
    inbound_job = inbound_jobs[-1] if inbound_jobs else None
    launched_by: dict[str, Any] | None = None
    if own_parent:
        parent_title = _title_of(own_parent)
        clipped_parent = _clip_title(parent_title)
        parent_card = cards_by_sid.get(own_parent)
        if own_rel_kind == "branch":
            lb_label = f"从「{clipped_parent}」分出分支"
        elif own_rel_kind == "handoff":
            lb_label = f"从「{clipped_parent}」交接延续"
        elif own_rel_kind == "clone" or (inbound_job is not None and inbound_job.kind == "clone"):
            lb_label = f"由「{clipped_parent}」启动同岗分身"
        elif inbound_job is not None and inbound_job.kind == "employee":
            lb_label = f"由「{clipped_parent}」调用员工启动"
        else:
            lb_label = f"由「{clipped_parent}」派发启动"
        launched_by = {
            "session_id": own_parent,
            "title": parent_title,
            "family": parent_card.family if parent_card else None,
            "relation_kind": own_rel_kind or "dispatch",
            "origin": own_origin,
            "source": "session_origin" if clean_sid in parent_of else "async_dispatch",
            "label": lb_label,
        }
    elif inbound_job is not None and (inbound_job.caller_session_id or "").strip():
        caller_id = inbound_job.caller_session_id.strip()
        caller_title = _title_of(caller_id)
        clipped_caller = _clip_title(caller_title)
        caller_card = cards_by_sid.get(caller_id)
        launched_by = {
            "session_id": caller_id,
            "title": caller_title,
            "family": caller_card.family if caller_card else None,
            "relation_kind": "clone" if inbound_job.kind == "clone" else "dispatch",
            "origin": own_origin,
            "source": "async_dispatch",
            "label": (
                f"由「{clipped_caller}」启动同岗分身"
                if inbound_job.kind == "clone"
                else (
                    f"由「{clipped_caller}」调用员工启动"
                    if inbound_job.kind == "employee"
                    else f"由「{clipped_caller}」派发启动"
                )
            ),
        }
    elif clean_sid in local_ops_ids:
        launched_by = {
            "session_id": None,
            "title": None,
            "family": None,
            "relation_kind": None,
            "origin": "schedule",
            "source": "local_ops",
            "label": "由本机定时任务 / 自动管理触发",
        }
    elif own_origin == "worker":
        launched_by = {
            "session_id": None,
            "title": None,
            "family": None,
            "relation_kind": "dispatch",
            "origin": "worker",
            "source": "session_origin",
            "label": "由 frago agent 派发启动（未记录上游会话）",
        }

    # 3. 向下收集全部派生子会话（支持多层嵌套派发）
    descendant_edges: list[tuple[str, str]] = []  # (parent_sid, child_sid)
    seen_descendants: set[str] = {clean_sid}
    depth_by_sid: dict[str, int] = {clean_sid: 0}
    queue: list[tuple[str, int]] = [(clean_sid, 0)]
    while queue:
        cur_sid, depth = queue.pop(0)
        if depth >= _MAX_DESCENDANT_DEPTH:
            continue
        for kid_sid in children_by_parent.get(cur_sid, []):
            if kid_sid in seen_descendants:
                continue
            seen_descendants.add(kid_sid)
            depth_by_sid[kid_sid] = depth + 1
            descendant_edges.append((cur_sid, kid_sid))
            queue.append((kid_sid, depth + 1))

    # 同时纳入以 clean_sid 或其后代为 caller 的 async_dispatch 任务（O(descendants) 查预索引表）
    now_ms = int(time.time() * 1000)
    jobs_by_target: dict[str, list[Any]] = {}
    bfs_callers = list(seen_descendants)
    bfs_idx = 0
    while bfs_idx < len(bfs_callers):
        cid = bfs_callers[bfs_idx]
        bfs_idx += 1
        caller_depth = depth_by_sid.get(cid, 0)
        for job in dispatch_jobs_by_caller.get(cid, ()):
            tid = (getattr(job, "target_session_id", None) or "").strip()
            if not tid or tid == clean_sid:
                continue
            jobs_by_target.setdefault(tid, []).append(job)
            if tid not in seen_descendants and caller_depth < _MAX_DESCENDANT_DEPTH:
                seen_descendants.add(tid)
                depth_by_sid[tid] = caller_depth + 1
                descendant_edges.append((cid, tid))
                bfs_callers.append(tid)

    # 4. 探测主会话自身的宿主与子进程树
    resolved_own_tmux = _resolve_tmux_name_fast(clean_sid, env)

    host_alive, host_mode, external_host_alive, main_procs, _ = _collect_session_processes(
        clean_sid,
        host_title=_title_of(clean_sid),
        is_main_session=True,
        procs=procs,
        children_by_pid=children_by_pid,
        panes_by_name=panes_by_name,
        core_snaps=core_snaps,
        resolved_tmux_name=resolved_own_tmux,
        cli_pids_by_sid=cli_pids_by_sid,
    )
    # 常驻 CoreAgent 进程答完一轮后会进入 20 分钟 idle 等待（core_alive[sid] is False），
    # 若此时无任何活跃子进程且无外部终端接入，不应把常驻缓存误报为宿主存活。
    if core_alive.get(clean_sid) is False and not main_procs and not external_host_alive:
        host_alive = False
        if host_mode == "managed_coreagent":
            host_mode = "none"

    # 5. 组装 child_sessions 并探测活跃子会话的进程树
    child_sessions: list[dict[str, Any]] = []
    all_processes: list[dict[str, Any]] = list(main_procs)
    seen_proc_pids: set[int] = set()
    for p in all_processes:
        seen_proc_pids.add(p["pid"])
        for sp in p.get("subprocesses") or ():
            seen_proc_pids.add(sp["pid"])

    def _job_rank(job: Any) -> tuple[int, int]:
        st = (getattr(job, "status", None) or "").strip().lower()
        ds = (getattr(job, "delivery_state", None) or "").strip().lower()
        active_score = 3 if st in ("pending", "running") else (2 if st == "delivering" or ds in ("queued", "delivering") else 1)
        ts = _iso_to_epoch_ms(getattr(job, "updated_at", None)) or _iso_to_epoch_ms(getattr(job, "created_at", None)) or 0
        return (active_score, ts)

    for parent_sid, child_sid in descendant_edges:
        card = cards_by_sid.get(child_sid)
        ledger = relation_entries_by_child.get(child_sid)
        rel_jobs = jobs_by_target.get(child_sid, [])
        latest_job = max(rel_jobs, key=_job_rank) if rel_jobs else None

        tname = tmux_name_for(child_sid)
        in_tmux = tname in open_names
        snap = core_snaps.get(child_sid)
        core_busy = core_alive.get(child_sid)
        child_host_alive, _, _, child_procs, _ = _collect_session_processes(
            child_sid,
            host_title=_title_of(child_sid),
            is_main_session=False,
            procs=procs,
            children_by_pid=children_by_pid,
            panes_by_name=panes_by_name,
            core_snaps=core_snaps,
            cli_pids_by_sid=cli_pids_by_sid,
        )
        for cp in child_procs:
            if cp["pid"] not in seen_proc_pids:
                seen_proc_pids.add(cp["pid"])
                for sp in cp.get("subprocesses") or ():
                    seen_proc_pids.add(sp["pid"])
                all_processes.append(cp)

        alive = bool(
            in_tmux
            or child_sid in core_alive
            or snap is not None
            or child_host_alive
        )

        # 判子会话真实运行态：结合卡片、本体五态、进程、tmux、async_dispatch 五方实况
        card_status = card.status if card is not None else "idle"
        card_lifecycle = (
            (getattr(card, "lifecycle_state", None) or "").strip().lower()
            if card is not None
            else ""
        )
        if card_lifecycle == "error":
            card_status = "error"
        if card is not None and card_status != "error":
            if alive and card.last_kind in IN_PROGRESS_KINDS:
                card_status = "running"
            elif not alive and card_status == "running":
                card_status = "done" if card.last_kind == "agent.say" else "idle"

        job_status = (getattr(latest_job, "status", None) or "").strip().lower()
        job_delivery = (getattr(latest_job, "delivery_state", None) or "").strip().lower()
        job_created_ms = _iso_to_epoch_ms(getattr(latest_job, "created_at", None))
        job_completed_ms = _iso_to_epoch_ms(getattr(latest_job, "completed_at", None))
        job_updated_ms = _iso_to_epoch_ms(getattr(latest_job, "updated_at", None))

        job_live_running = False
        job_delivering = False
        if latest_job is not None:
            if job_status in ("pending", "running"):
                if alive or (
                    job_created_ms is not None and (now_ms - job_created_ms) <= _DISPATCH_STARTUP_GRACE_MS
                ):
                    job_live_running = True
            elif job_status == "delivering" or (
                job_status == "completed" and job_delivery in ("queued", "delivering")
            ):
                parent_reply = cards_by_sid.get(parent_sid)
                parent_reply_ms = getattr(parent_reply, "last_reply_at", None)
                job_ts_ms = job_completed_ms or job_updated_ms
                overtaken = (
                    job_ts_ms is not None
                    and isinstance(parent_reply_ms, int)
                    and parent_reply_ms > job_ts_ms + _DISPATCH_REPLY_OVERTAKEN_GRACE_MS
                )
                if not overtaken:
                    job_delivering = True

        rel_kind = relation_of.get(child_sid) or (
            card.relation.kind if card and card.relation else "dispatch"
        )
        # error 态优先保留，绝不折为 done 或因残余宿主句柄误判 running（除非有新派发单/活跃子进程）
        is_explicit_error = card_status == "error" or card_lifecycle == "error"
        # 对一次性 worker（dispatch），只要承载进程或任务单还在跑就算运行中（排除已闲置的常驻 CoreAgent）；
        # 对 branch / handoff，则以实际回合忙碌或进程活跃为准
        is_running = bool(
            core_busy is True
            or job_live_running
            or (card_status == "running" and not is_explicit_error)
            or bool(child_procs)
            or (
                rel_kind == "dispatch"
                and child_host_alive
                and core_busy is not False
                and not is_explicit_error
            )
        )
        if is_running:
            effective_status = "running"
        elif job_delivering:
            effective_status = "delivering"
        elif is_explicit_error or job_status == "failed":
            effective_status = "error"
        elif card_lifecycle == "awaiting_input":
            effective_status = "awaiting_input"
        elif (
            card_lifecycle in ("completed", "cancelled")
            or card_status == "done"
            or job_status == "completed"
        ):
            effective_status = "done"
        else:
            effective_status = "idle"

        prompt_head = (
            (getattr(latest_job, "task_summary", None) or "").strip()
            or ((ledger or {}).get("prompt_head") or "").strip()
        )
        resolved_title = _title_of(child_sid)
        if resolved_title == child_sid and prompt_head:
            resolved_title = prompt_head[:80]

        launcher_title = _title_of(parent_sid)
        dispatch_kind = getattr(latest_job, "kind", None) if latest_job else None
        source = (
            "both"
            if (card is not None or ledger is not None) and latest_job is not None
            else ("async_dispatch" if latest_job is not None else "session_origin")
        )
        started_at = (
            card.created_at
            if card is not None
            else (
                job_created_ms
                or (int(ledger["at"]) * 1000 if ledger and ledger.get("at") else None)
            )
        )

        child_sessions.append(
            {
                "session_id": child_sid,
                "title": resolved_title,
                "family": (
                    card.family
                    if card is not None
                    else (
                        getattr(latest_job, "agent", None)
                        or (ledger or {}).get("agent_type")
                        or "unknown"
                    )
                ),
                "relation_kind": rel_kind,
                "clone_depth": (
                    max(
                        1,
                        int(getattr(latest_job, "clone_depth", 0) or 0) if latest_job else 0,
                        int((ledger or {}).get("clone_depth") or 0),
                    )
                    if rel_kind == "clone" or dispatch_kind == "clone"
                    else 0
                ),
                "clone_label": (
                    (getattr(latest_job, "clone_label", None) if latest_job else None)
                    or ((ledger or {}).get("label") if rel_kind == "clone" else None)
                ),
                "origin": (
                    card.origin
                    if card is not None
                    else ("human" if rel_kind in ("branch", "clone") else "worker")
                ),
                "status": effective_status,
                "lifecycle_state": card_lifecycle or None,
                "depth": depth_by_sid.get(child_sid, 1),
                "is_running": is_running,
                "alive": alive,
                "in_tmux": in_tmux,
                "tmux_name": tname if in_tmux else None,
                "launched_by_session_id": parent_sid,
                "launched_by_title": launcher_title,
                "launched_by_label": _relation_label(
                    rel_kind,
                    is_direct=(parent_sid == clean_sid),
                    launcher_title=launcher_title,
                    dispatch_kind=dispatch_kind,
                ),
                "source": source,
                "job_id": getattr(latest_job, "job_id", None) if latest_job else None,
                "delivery_state": getattr(latest_job, "delivery_state", None) if latest_job else None,
                "employee_id": (
                    (card.employee_id if card else None)
                    or (getattr(latest_job, "employee_id", None) if latest_job else None)
                ),
                "prompt_head": prompt_head,
                "started_at": started_at,
                "last_active_at": card.last_active_at if card is not None else job_updated_ms,
            }
        )

    # 运行中 / 待回传 / 待拍板排在最前，其余按最近活动或开始时刻倒序
    _status_order = {
        "running": 0,
        "delivering": 1,
        "awaiting_input": 2,
        "error": 3,
        "idle": 4,
        "done": 5,
    }
    child_sessions.sort(
        key=lambda item: (
            _status_order.get(item["status"], 9),
            -(item.get("last_active_at") or item.get("started_at") or 0),
        )
    )

    running_children = sum(1 for c in child_sessions if c["is_running"])
    delivering_children = sum(1 for c in child_sessions if c["status"] == "delivering")
    running_processes = sum(1 for p in all_processes if p["is_running"])

    return {
        "session_id": clean_sid,
        "launched_by": launched_by,
        "summary": {
            "total_children": len(child_sessions),
            "running_children": running_children,
            "delivering_children": delivering_children,
            "total_processes": len(all_processes),
            "running_processes": running_processes,
            "has_running": bool(running_children > 0 or delivering_children > 0 or running_processes > 0),
            # host_alive 保留向下兼容（含平台托管宿主存活）；外部独立接入请认 external_host_alive / host_mode
            "host_alive": host_alive,
            "host_mode": host_mode,
            "external_host_alive": external_host_alive,
        },
        "child_sessions": child_sessions,
        "child_processes": all_processes,
    }


__all__ = ["clear_probe_cache", "probe_session_children"]
