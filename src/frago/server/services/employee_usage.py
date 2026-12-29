"""Compute each employee post's real-time activity summary, counts, and MRU timestamps.

Truth source hierarchy (no fragile sidecar state; strictly in-process memory SWR cache):
1. Ontology single source of truth: ``EmployeeWorkSourceState`` & ``EmployeeActivityState``
   from ``src/frago/ontology/frago.json`` via :mod:`frago.ontology.runtime`.
2. Real session cards from :func:`frago.session.record_reader.list_sessions` merged with
   ``SessionOntologyStore``, async dispatch ledger (cross-employee & clone jobs),
   ``workbench_groups`` local-ops set, and ``workbench_titles`` custom titles.
3. In-process recent-launch marks recorded when workbench creates/branches/handoffs an employee
   session, bridging the short window before claimed-ID engines flush session transcripts to disk.
"""

from __future__ import annotations

import contextlib
import inspect
import os
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from typing import Any

from frago.employee import EmployeePostRecord
from frago.ontology.runtime import (
    EMPLOYEE_WORK_SOURCES,
    classify_employee_work_source,
    format_employee_work_source_label,
    resolve_channel_display_label,
    resolve_employee_activity_state,
)
from frago.session import record_reader

_CACHE_TTL_S = 15.0
_lock = threading.Lock()
_cached_at: float = 0.0
_cached_env_key: tuple[str, str, str] | None = None
_cached_records_sig: tuple[tuple[str, tuple[str, ...]], ...] | None = None
_cached_ms_by_emp: dict[str, int] = {}
_cached_counts_by_emp: dict[str, dict[str, int]] = {}
_cached_active_sids_by_emp: dict[str, list[str]] = {}
_cached_work_summaries_by_emp: dict[str, dict[str, Any]] = {}
_last_known_ms_by_env: dict[tuple[str, str, str], dict[str, int]] = {}
_recent_selection_ms: dict[tuple[str, str, str], dict[str, int]] = {}

_SnapshotTuple = tuple[
    dict[str, int],
    dict[str, dict[str, int]],
    dict[str, list[str]],
    dict[str, dict[str, Any]],
]

# In-process Singleflight state (strictly memory-only, never persisted to disk)
_inflight_key: tuple[tuple[str, str, str], tuple[tuple[str, tuple[str, ...]], ...]] | None = None
_inflight_event: threading.Event | None = None
_inflight_result: _SnapshotTuple | None = None
_inflight_error: BaseException | None = None
_bg_refresh_keys: set[tuple[tuple[str, str, str], tuple[tuple[str, tuple[str, ...]], ...]]] = set()
_bg_refresh_executor: ThreadPoolExecutor | None = None


def shutdown_background_executor(*, wait: bool = False) -> None:
    """Shut down the shared single-worker SWR refresh executor on server teardown."""
    global _bg_refresh_executor
    with _lock:
        executor = _bg_refresh_executor
        _bg_refresh_executor = None
    if executor is not None:
        with contextlib.suppress(Exception):
            executor.shutdown(wait=wait, cancel_futures=True)


def _env_key() -> tuple[str, str, str]:
    return (
        os.environ.get("HOME", ""),
        os.environ.get("FRAGO_HOME", ""),
        os.environ.get("FRAGO_EMPLOYEES_DIR", ""),
    )


def _records_signature(
    records: Sequence[EmployeePostRecord],
) -> tuple[tuple[str, tuple[str, ...]], ...]:
    return tuple((r.member_post_id, tuple(r.active_session_ids)) for r in records)


def _empty_source_counts() -> dict[str, int]:
    return dict.fromkeys(EMPLOYEE_WORK_SOURCES, 0)


def _empty_work_summary(total: int = 0) -> dict[str, Any]:
    return {
        "activity_state": resolve_employee_activity_state(
            active_task_count=0,
            pending_decision_count=0,
            total_session_count=total,
        ),
        "active_task_count": 0,
        "pending_decision_count": 0,
        "total_session_count": total,
        "running_worker_count": 0,
        "running_collab_count": 0,
        "active_source_counts": _empty_source_counts(),
        "active_tasks": [],
    }


def _clone_work_summary(raw: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "activity_state": str(raw.get("activity_state") or "idle"),
        "active_task_count": int(raw.get("active_task_count") or 0),
        "pending_decision_count": int(raw.get("pending_decision_count") or 0),
        "total_session_count": int(raw.get("total_session_count") or 0),
        "running_worker_count": int(raw.get("running_worker_count") or 0),
        "running_collab_count": int(raw.get("running_collab_count") or 0),
        "active_source_counts": {
            src: int((raw.get("active_source_counts") or {}).get(src, 0))
            for src in EMPLOYEE_WORK_SOURCES
        },
        "active_tasks": [dict(item) for item in (raw.get("active_tasks") or ())],
    }


def build_employees_global_summary(
    records: Sequence[EmployeePostRecord],
    work_summaries_by_emp: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    """构建 `/api/employees` 顶层全局实时脉搏，与每张员工卡的 `work_summary` 严格单口径恒等。"""
    state_counts = {
        "awaiting_decision": 0,
        "running": 0,
        "recent_active": 0,
        "idle": 0,
    }
    total_active_tasks = 0
    total_pending_decisions = 0
    source_totals = _empty_source_counts()

    for post in records:
        ws = work_summaries_by_emp.get(post.member_post_id) or _empty_work_summary()
        st = str(ws.get("activity_state") or "idle")
        if st not in state_counts:
            st = "idle"
        state_counts[st] += 1
        total_active_tasks += int(ws.get("active_task_count") or 0)
        total_pending_decisions += int(ws.get("pending_decision_count") or 0)
        emp_src = ws.get("active_source_counts") or {}
        for src in EMPLOYEE_WORK_SOURCES:
            source_totals[src] += int(emp_src.get(src, 0) or 0)

    return {
        "total_employees": len(records),
        "awaiting_decision_employees": state_counts["awaiting_decision"],
        "running_employees": state_counts["running"],
        "recent_active_employees": state_counts["recent_active"],
        "idle_employees": state_counts["idle"],
        "active_task_count": total_active_tasks,
        "pending_decision_count": total_pending_decisions,
        "active_source_counts": source_totals,
    }


def epoch_ms_to_iso(ts_ms: int | None) -> str | None:
    """Convert epoch milliseconds to a millisecond-precision UTC ISO-8601 string."""
    if ts_ms is None or ts_ms <= 0:
        return None
    dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=UTC)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def invalidate_employee_usage_cache(member_post_id: str | None = None) -> None:
    """Clear the usage cache and optionally record an immediate launch timestamp for `member_post_id`.

    When `member_post_id` is provided (session launch/branch/handoff event), preserve
    `_last_known_ms_by_env` so `?view=picker` retains MRU ordering for all other posts while
    immediately promoting `member_post_id`. When `member_post_id` is None, perform a full reset.
    """
    global _cached_at, _cached_env_key, _cached_records_sig
    global _cached_ms_by_emp, _cached_counts_by_emp
    global _cached_active_sids_by_emp, _cached_work_summaries_by_emp
    env = _env_key()
    now_ms = int(time.time() * 1000)
    with _lock:
        _cached_at = 0.0
        _cached_env_key = None
        _cached_records_sig = None
        _cached_ms_by_emp = {}
        _cached_counts_by_emp = {}
        _cached_active_sids_by_emp = {}
        _cached_work_summaries_by_emp = {}
        if member_post_id and member_post_id.strip():
            bucket = _recent_selection_ms.setdefault(env, {})
            pid = member_post_id.strip()
            bucket[pid] = max(bucket.get(pid, 0), now_ms)
        else:
            _last_known_ms_by_env.pop(env, None)
            _recent_selection_ms.pop(env, None)


class _UsageLiveness(Mapping[str, bool]):
    """实时存活视图：tmux 在开或 CoreAgent 在运行即 True，与工作台口径一致。"""

    def __init__(
        self, open_names: set[str], core_alive: Mapping[str, bool], tmux_name_fn: Any
    ) -> None:
        self._open_names = open_names
        self._core_alive = core_alive
        self._tmux_name_fn = tmux_name_fn

    def __getitem__(self, session_id: str) -> bool:
        return (self._tmux_name_fn(session_id) in self._open_names) or (
            self._core_alive.get(session_id) is True
        )

    def __iter__(self) -> Iterator[str]:
        seen: set[str] = set()
        for name in self._open_names:
            if name.startswith("frago-agent-"):
                sid = name[len("frago-agent-") :]
                if sid and sid not in seen:
                    seen.add(sid)
                    yield sid
        for sid, busy in self._core_alive.items():
            if busy and sid not in seen:
                seen.add(sid)
                yield sid

    def __len__(self) -> int:
        return sum(1 for _ in self)


def _resolve_card_state_for_usage(
    card: Any,
    *,
    onto_rec: Any | None,
    is_alive: bool,
    is_busy_core: bool,
    now_s: float,
    core_alive: Mapping[str, bool] | None = None,
    probes: Any | None = None,
    has_unanswered_card: bool | None = None,
) -> tuple[str, str]:
    """复刻工作台同源状态机收敛，产出 ``(status, lifecycle_state)``。"""
    from frago.session.service import evaluate_session_liveness_and_state

    reply_ts = getattr(card, "last_reply_at", None)
    last_reply_s = (
        (float(reply_ts) / 1000.0)
        if isinstance(reply_ts, int | float) and reply_ts > 0
        else None
    )
    eff_core_alive = (
        core_alive
        if core_alive is not None
        else ({card.session_id: True} if is_busy_core else {})
    )
    ev = evaluate_session_liveness_and_state(
        session_id=str(getattr(card, "session_id", "") or ""),
        onto_rec=onto_rec,
        card_status=str(getattr(card, "status", "done") or "done"),
        last_kind=getattr(card, "last_kind", None),
        last_active_s=float(getattr(card, "last_active_at", 0) or 0) / 1000.0,
        last_reply_s=last_reply_s,
        digest_stuck=getattr(card, "digest_stuck", None),
        in_tmux=bool(is_alive and not is_busy_core),
        liveness_flag=is_alive,
        core_alive=eff_core_alive,
        probes=probes,
        now_s=now_s,
        collapse_unmanaged_dead=True,
        has_unanswered_card=has_unanswered_card,
    )
    return ev.ui_status, ev.lifecycle_state


def _extract_relation_kind(card: Any, onto_rec: Any | None) -> str | None:
    card_rel = getattr(card, "relation", None)
    rel_kind = (
        card_rel.get("kind")
        if isinstance(card_rel, dict)
        else (
            card_rel
            if isinstance(card_rel, str)
            else getattr(card_rel, "kind", None)
        )
    )
    if not rel_kind and onto_rec is not None:
        if getattr(onto_rec, "relation_kind", None):
            rel_kind = onto_rec.relation_kind
        elif int(getattr(onto_rec, "clone_depth", 0) or 0) >= 1:
            rel_kind = "clone"
    return str(rel_kind).strip() or None if rel_kind else None


def _compute_usage_counts_and_work_summary(
    records: Sequence[EmployeePostRecord],
) -> _SnapshotTuple:
    posts_by_id: dict[str, EmployeePostRecord] = {
        post.member_post_id: post for post in records
    }
    active_employee_by_sid: dict[str, str] = {
        sid: post.member_post_id
        for post in records
        for sid in post.active_session_ids
        if sid
    }

    try:
        from frago.agent_driver.tmux_session import tmux_name_for
        from frago.server.services import coreagent_runner
        from frago.server.services import tmux_sessions_service as tsvc

        open_names = tsvc.open_session_names()
        core_alive = coreagent_runner.live_states()
    except Exception:  # noqa: BLE001 — 探测失败时降级为空集合，不阻断员工清单
        tmux_name_for = lambda sid: f"frago-agent-{sid}"  # noqa: E731
        open_names = set()
        core_alive = {}

    onto_by_sid: dict[str, Any] | None = None

    def _get_onto_by_sid() -> dict[str, Any]:
        nonlocal onto_by_sid
        if onto_by_sid is None:
            try:
                from frago.session.service import get_default_session_service

                onto_by_sid = {
                    rec.session_id: rec
                    for rec in get_default_session_service().list_sessions()
                    if getattr(rec, "session_id", None)
                }
            except Exception:  # noqa: BLE001
                onto_by_sid = {}
        return onto_by_sid

    liveness = _UsageLiveness(open_names, core_alive, tmux_name_for)
    try:
        sig = inspect.signature(record_reader.list_sessions)
        has_var_kw = any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
        list_kwargs: dict[str, Any] = {}
        if "liveness" in sig.parameters or has_var_kw:
            list_kwargs["liveness"] = liveness
        if "onto_by_sid" in sig.parameters or has_var_kw:
            list_kwargs["onto_by_sid"] = _get_onto_by_sid()
        cards = record_reader.list_sessions(**list_kwargs)
    except Exception:  # noqa: BLE001 — 会话目录不可读时降级，不阻断员工清单
        cards = []

    try:
        from frago.server.routes.workbench import (
            _dispatch_states_by_caller,
            _list_dispatch_jobs_cached,
            _observer_slots_state,
            _session_needs_decision,
            _still_alive,
        )
    except Exception:  # noqa: BLE001
        _dispatch_states_by_caller = None
        _list_dispatch_jobs_cached = None
        _observer_slots_state = None
        _session_needs_decision = None
        _still_alive = None

    # 只读加载外部元数据（派发账本、本地管理组、自定义标题、本体会话记录）；严禁任何写盘副作用。
    dispatch_jobs: list[Any] = []
    if _list_dispatch_jobs_cached is not None:
        try:
            dispatch_jobs = list(
                _list_dispatch_jobs_cached(
                    reconcile_superseded=False,
                    active_only=False,
                )
            )
        except Exception:  # noqa: BLE001
            dispatch_jobs = []
    emp_job_by_target: dict[str, Any] = {}
    clone_job_by_target: dict[str, Any] = {}
    for job in dispatch_jobs:
        j_kind = getattr(job, "kind", None)
        tid = (getattr(job, "target_session_id", None) or "").strip()
        if not tid:
            continue
        if j_kind == "employee":
            prev = emp_job_by_target.get(tid)
            if prev is None or (
                str(getattr(job, "updated_at", "") or getattr(job, "created_at", ""))
                >= str(getattr(prev, "updated_at", "") or getattr(prev, "created_at", ""))
            ):
                emp_job_by_target[tid] = job
        elif j_kind == "clone":
            clone_job_by_target[tid] = job

    local_ops_ids: set[str] = set()
    try:
        from frago.server.services import workbench_groups

        local_ops_ids = set(workbench_groups.local_ops_session_ids())
    except Exception:  # noqa: BLE001
        local_ops_ids = set()

    custom_titles: dict[str, str] = {}
    try:
        from frago.server.services import workbench_titles

        custom_titles = dict(workbench_titles.load())
    except Exception:  # noqa: BLE001
        custom_titles = {}

    now_s = time.time()
    now_ms = int(now_s * 1000)

    probes: Any | None = None
    probes_loaded = False

    def _get_probes() -> Any | None:
        nonlocal probes, probes_loaded
        if not probes_loaded:
            probes_loaded = True
            try:
                from frago.session.service import collect_live_runtime_probes

                live_tmux_ids = {
                    n[len("frago-agent-") :]
                    for n in open_names
                    if n.startswith("frago-agent-")
                }
                probes = collect_live_runtime_probes(
                    live_tmux_ids=live_tmux_ids,
                    core_alive=core_alive,
                    now_s=now_s,
                    dispatch_jobs=dispatch_jobs,
                )
            except Exception:  # noqa: BLE001
                probes = None
        return probes

    # 存在卡片或未落盘句柄时按需加载本体索引一次（纯只读），用于精确识别 channel/schedule/clone/employee_id
    loaded_onto: dict[str, Any] = _get_onto_by_sid() if (cards or active_employee_by_sid) else {}

    direct_employee_by_sid: dict[str, str] = {}
    parent_by_sid: dict[str, str | None] = {}
    seen_sids: set[str] = set()
    computed_cards: list[tuple[Any, str, str, bool]] = []
    active_target_ids: set[str] = set()
    caller_last_reply_ms: dict[str, int] = {}

    for card in cards:
        sid = getattr(card, "session_id", "")
        if not sid or sid in seen_sids:
            continue
        seen_sids.add(sid)
        onto_rec = loaded_onto.get(sid)
        parent_by_sid[sid] = (
            getattr(card, "parent_session_id", None)
            or (getattr(onto_rec, "parent_session_id", None) if onto_rec is not None else None)
        )

        emp_job = emp_job_by_target.get(sid)
        dispatched_emp = (
            (getattr(emp_job, "employee_id", None) or "").strip() or None
            if emp_job is not None
            else None
        )
        emp_id = (
            dispatched_emp
            or getattr(card, "employee_id", None)
            or (getattr(onto_rec, "employee_id", None) if onto_rec is not None else None)
            or active_employee_by_sid.get(sid)
        )
        if emp_id:
            direct_employee_by_sid[sid] = emp_id

        in_tmux = tmux_name_for(sid) in open_names
        if _still_alive is not None:
            is_alive = _still_alive(sid, in_tmux=in_tmux, core_alive=core_alive)
        else:
            is_alive = in_tmux or bool(core_alive.get(sid, False))
        is_busy_core = core_alive.get(sid) is True

        # 优先复用 record_reader.list_sessions(liveness=...) 已收敛的 status 与 lifecycle_state，
        # 避免对 5,000+ 已完成历史会话重复执行第二遍本体状态机与实时进程探针。
        card_status = str(getattr(card, "status", "done") or "done")
        card_lifecycle = getattr(card, "lifecycle_state", None)
        if card_lifecycle:
            resolved_status = card_status
            resolved_lifecycle = str(card_lifecycle)
        elif card_status == "running":
            resolved_status, resolved_lifecycle = _resolve_card_state_for_usage(
                card,
                onto_rec=None,
                is_alive=is_alive,
                is_busy_core=is_busy_core,
                now_s=now_s,
                core_alive=core_alive,
                probes=None,
            )
        else:
            resolved_status = card_status
            resolved_lifecycle = "error" if card_status == "error" else "completed"

        if resolved_status == "running" or (
            getattr(card, "family", None) == "coreagent" and is_alive
        ):
            active_target_ids.add(sid)
        reply_ts = getattr(card, "last_reply_at", None)
        if isinstance(reply_ts, int) and reply_ts > 0:
            caller_last_reply_ms[sid] = reply_ts

        computed_cards.append((card, resolved_status, resolved_lifecycle, is_alive))

    if _dispatch_states_by_caller is not None:
        try:
            sig_disp = inspect.signature(_dispatch_states_by_caller)
            disp_kwargs: dict[str, Any] = {
                "active_target_ids": active_target_ids,
                "caller_last_reply_ms": caller_last_reply_ms,
                "now_ms": now_ms,
            }
            if "jobs" in sig_disp.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig_disp.parameters.values()
            ):
                disp_kwargs["jobs"] = dispatch_jobs
            running_callers, callback_callers = _dispatch_states_by_caller(**disp_kwargs)
        except Exception:  # noqa: BLE001
            running_callers, callback_callers = set(), set()
    else:
        running_callers, callback_callers = set(), set()

    def _is_clone_card(card: Any, onto_rec: Any | None) -> bool:
        sid = card.session_id
        rel_kind = _extract_relation_kind(card, onto_rec)
        return (
            rel_kind == "clone"
            or (
                onto_rec is not None
                and (
                    getattr(onto_rec, "relation_kind", None) == "clone"
                    or int(getattr(onto_rec, "clone_depth", 0) or 0) >= 1
                )
            )
            or sid in clone_job_by_target
        )

    def _resolve_employee_id(card: Any) -> str | None:
        sid = card.session_id
        direct = direct_employee_by_sid.get(sid)
        if direct:
            return direct
        onto_rec = loaded_onto.get(sid)
        if getattr(card, "origin", "human") == "worker" and not _is_clone_card(card, onto_rec):
            return None
        cur = parent_by_sid.get(sid)
        visited: set[str] = {sid}
        for _ in range(8):
            if not cur or cur in visited:
                break
            visited.add(cur)
            found = direct_employee_by_sid.get(cur)
            if found:
                return found
            onto_parent = loaded_onto.get(cur)
            if onto_parent is not None and getattr(onto_parent, "employee_id", None):
                return str(onto_parent.employee_id).strip() or None
            cur = parent_by_sid.get(cur) or (
                getattr(onto_parent, "parent_session_id", None)
                if onto_parent is not None
                else None
            )
        return None

    # 预先解析每张卡的员工归属，供后台无岗位子 Worker 向上归因与跨岗协同联动精确计数
    resolved_emp_by_sid: dict[str, str | None] = {}
    for card, _st, _lc, _alive in computed_cards:
        resolved_emp_by_sid[card.session_id] = _resolve_employee_id(card)

    def _find_attributed_parent_session(sid: str) -> str | None:
        """沿 parent_session_id 向上回溯最多 8 跳，定位最近的归属某员工的祖先会话。"""
        cur = parent_by_sid.get(sid)
        visited: set[str] = {sid}
        for _ in range(8):
            if not cur or cur in visited:
                break
            visited.add(cur)
            if resolved_emp_by_sid.get(cur) or direct_employee_by_sid.get(cur):
                return cur
            onto_parent = loaded_onto.get(cur)
            if onto_parent is not None and getattr(onto_parent, "employee_id", None):
                return cur
            cur = parent_by_sid.get(cur) or (
                getattr(onto_parent, "parent_session_id", None)
                if onto_parent is not None
                else None
            )
        return None

    running_worker_parents: set[str] = set()
    running_plain_workers_by_parent: dict[str, set[str]] = {}
    running_collabs_by_parent: dict[str, set[str]] = {}

    for card, resolved_status, resolved_lifecycle, _alive in computed_cards:
        sid = card.session_id
        is_card_running = resolved_status == "running" or resolved_lifecycle in ("running", "queued")
        if not is_card_running:
            continue
        onto_rec = loaded_onto.get(sid)
        is_clone = _is_clone_card(card, onto_rec)
        if is_clone:
            continue
        card_origin = str(getattr(card, "origin", "human") or "human")
        emp_job = emp_job_by_target.get(sid)
        card_emp = resolved_emp_by_sid.get(sid)
        direct_parent = parent_by_sid.get(sid) or (
            (getattr(emp_job, "caller_session_id", None) or "").strip() or None
            if emp_job is not None
            else None
        )

        if card_origin == "worker" and not card_emp:
            # 员工派出的无岗位后台子 Worker：直接父会话与最近归属员工祖先均标记联动
            if direct_parent:
                running_worker_parents.add(direct_parent)
            attributed_parent = _find_attributed_parent_session(sid) or direct_parent
            if attributed_parent:
                running_worker_parents.add(attributed_parent)
                running_plain_workers_by_parent.setdefault(attributed_parent, set()).add(sid)
        elif (card_origin == "worker" or emp_job is not None) and card_emp and direct_parent and direct_parent != sid:
            # 跨岗协同子会话：对调用方父会话累计协同子任务数
            running_worker_parents.add(direct_parent)
            running_collabs_by_parent.setdefault(direct_parent, set()).add(sid)

    # 补充尚未出现在 record_reader 卡片中的活跃异步派发单（区分跨岗协同 vs 后台子 Worker）
    for job in dispatch_jobs:
        st = str(getattr(job, "status", "") or "").strip().lower()
        if st not in ("pending", "running"):
            continue
        cid = (getattr(job, "caller_session_id", None) or "").strip()
        tid = (getattr(job, "target_session_id", None) or "").strip() or (
            getattr(job, "job_id", "") or ""
        )
        if not cid or not tid or cid == tid:
            continue
        if cid not in running_callers and tid not in active_target_ids:
            continue
        j_kind = getattr(job, "kind", None)
        if j_kind == "employee":
            running_collabs_by_parent.setdefault(cid, set()).add(tid)
        elif j_kind == "worker":
            target_parent = _find_attributed_parent_session(tid) or cid
            running_plain_workers_by_parent.setdefault(target_parent, set()).add(tid)

    effective_running_parents = running_worker_parents | running_callers

    usage: dict[str, int] = {}
    counts: dict[str, dict[str, int]] = {
        post.member_post_id: {"active": 0, "total": 0} for post in records
    }
    active_sids_by_emp: dict[str, list[str]] = {
        post.member_post_id: [] for post in records
    }
    active_tasks_by_emp: dict[str, list[dict[str, Any]]] = {
        post.member_post_id: [] for post in records
    }
    pending_decisions_by_emp: dict[str, int] = {
        post.member_post_id: 0 for post in records
    }
    emp_running_workers_set: dict[str, set[str]] = {
        post.member_post_id: set() for post in records
    }
    emp_running_collabs_set: dict[str, set[str]] = {
        post.member_post_id: set() for post in records
    }

    for card, resolved_status, resolved_lifecycle, is_alive in computed_cards:
        sid = card.session_id
        emp_id = resolved_emp_by_sid.get(sid)
        if not emp_id:
            continue
        ts_ms = max(
            int(getattr(card, "last_active_at", 0) or 0),
            int(getattr(card, "created_at", 0) or 0),
            int(getattr(card, "last_reply_at", 0) or 0),
        )
        if ts_ms > usage.get(emp_id, 0):
            usage[emp_id] = ts_ms
        bucket = counts.setdefault(emp_id, {"active": 0, "total": 0})
        bucket["total"] += 1

        onto_rec = loaded_onto.get(sid)
        onto_extra = getattr(onto_rec, "extra", None) if onto_rec is not None else None
        extra_dict = onto_extra if isinstance(onto_extra, dict) else {}
        emp_job = emp_job_by_target.get(sid)
        clone_job = clone_job_by_target.get(sid)
        is_clone = _is_clone_card(card, onto_rec)
        rel_kind = _extract_relation_kind(card, onto_rec)
        is_local_ops = sid in local_ops_ids

        effective_origin = str(getattr(card, "origin", "human") or "human")
        if is_clone and effective_origin == "worker":
            effective_origin = "human"
        if onto_rec is not None and getattr(onto_rec, "origin", None) == "channel":
            effective_origin = "channel"
        elif effective_origin != "worker" and (
            (onto_rec is not None and getattr(onto_rec, "origin", None) == "schedule")
            or (is_local_ops and effective_origin == "human")
        ):
            effective_origin = "schedule"

        plain_workers = set(running_plain_workers_by_parent.get(sid, ()))
        collab_workers = set(running_collabs_by_parent.get(sid, ()))
        has_running_worker = (
            (sid in effective_running_parents)
            or bool(plain_workers)
            or bool(collab_workers)
        )
        callback_queued = sid in callback_callers

        # 剪枝：仅在挂有运行中子工且主会话未运行，或会话本身处于 awaiting_input 待拍板态时，
        # 才读取观察槽位，确保普通 completed/running 会话零额外磁盘 I/O。
        slots_need_decision = False
        all_tasks_done = False
        needs_all_done_check = (has_running_worker or callback_queued) and resolved_status != "running"
        needs_decision_check = (
            resolved_lifecycle == "awaiting_input"
            and effective_origin not in {"worker", "schedule"}
            and not is_local_ops
            and resolved_status != "error"
        )
        if (needs_all_done_check or needs_decision_check) and _observer_slots_state is not None:
            try:
                slots_need_decision, all_tasks_done = _observer_slots_state(
                    sid, getattr(card, "family", "")
                )
            except Exception:  # noqa: BLE001
                slots_need_decision, all_tasks_done = False, False

        if all_tasks_done and resolved_status != "running":
            has_running_worker = False
            callback_queued = False
            plain_workers.clear()
            collab_workers.clear()

        need_decision = False
        if (
            needs_decision_check
            and _session_needs_decision is not None
        ):
            try:
                need_decision = bool(
                    _session_needs_decision(
                        card,
                        status=resolved_status,
                        is_alive=is_alive,
                        has_running_worker=has_running_worker,
                        callback_queued=callback_queued,
                        now_ms=now_ms,
                        slots_need_decision=slots_need_decision,
                        origin=effective_origin,
                        is_local_ops=is_local_ops,
                    )
                )
            except Exception:  # noqa: BLE001
                need_decision = False

        from frago.ontology.projectors import project_session_liveness

        liveness_fields = project_session_liveness(
            session_id=sid,
            status=resolved_status,
            lifecycle_state=resolved_lifecycle,
            is_alive=is_alive,
            need_decision=need_decision,
            has_running_worker=has_running_worker,
            last_active_ms=ts_ms,
            now_ms=now_ms,
            extra=extra_dict,
            step_count=int(getattr(onto_rec, "step_count", 0) or 0) if onto_rec is not None else 0,
            has_transcript=True,
        )
        is_stalled_or_placeholder = (
            liveness_fields["liveness_tier"] == "suspect_stalled"
            or bool(liveness_fields["is_placeholder_handle"])
        )
        is_active = (not is_stalled_or_placeholder) and (
            liveness_fields["liveness_tier"] == "active_running"
            or resolved_status == "running"
            or resolved_lifecycle in ("running", "queued")
            or has_running_worker
        )
        if is_active:
            bucket["active"] += 1
            active_sids_by_emp.setdefault(emp_id, []).append(sid)
            emp_running_workers_set.setdefault(emp_id, set()).update(plain_workers)
            emp_running_collabs_set.setdefault(emp_id, set()).update(collab_workers)
        if need_decision and not is_stalled_or_placeholder:
            pending_decisions_by_emp[emp_id] = pending_decisions_by_emp.get(emp_id, 0) + 1

        if (is_active or (need_decision and not is_stalled_or_placeholder)):
            caller_employee_id: str | None = None
            caller_employee_title: str | None = None
            if not is_clone:
                if emp_job is not None:
                    caller_employee_id = (
                        (getattr(emp_job, "caller_employee_id", None) or "").strip() or None
                    )
                if not caller_employee_id:
                    raw_extra_caller = extra_dict.get("caller_employee_id")
                    if raw_extra_caller:
                        caller_employee_id = str(raw_extra_caller).strip() or None
                if not caller_employee_id:
                    caller_sid = (
                        (getattr(emp_job, "caller_session_id", None) or "").strip()
                        if emp_job is not None
                        else ""
                    ) or (parent_by_sid.get(sid) or "")
                    if caller_sid:
                        caller_onto = loaded_onto.get(caller_sid)
                        caller_employee_id = (
                            resolved_emp_by_sid.get(caller_sid)
                            or direct_employee_by_sid.get(caller_sid)
                            or (
                                getattr(caller_onto, "employee_id", None)
                                if caller_onto is not None
                                else None
                            )
                            or active_employee_by_sid.get(caller_sid)
                        )
                if caller_employee_id:
                    caller_post = posts_by_id.get(caller_employee_id)
                    caller_employee_title = (
                        caller_post.title if caller_post is not None else caller_employee_id
                    )

            work_source = classify_employee_work_source(
                origin=effective_origin,
                relation_kind=rel_kind,
                is_clone=is_clone,
                is_local_ops=is_local_ops,
                employee_id=emp_id,
                caller_employee_id=caller_employee_id,
                is_employee_dispatch=(emp_job is not None and not is_clone),
            )
            effective_title = (
                custom_titles.get(sid)
                or str(getattr(card, "title", "") or "").strip()
                or sid
            )
            channel_label: str | None = None
            if work_source == "channel":
                channel_label = resolve_channel_display_label(
                    conv_key=extra_dict.get("conv_key"),
                    channel=extra_dict.get("channel"),
                    title=effective_title,
                )
            work_source_label = format_employee_work_source_label(
                work_source,
                caller_employee_title=caller_employee_title,
                caller_employee_id=caller_employee_id,
                channel_label=channel_label,
            )
            clone_label = (
                (str(extra_dict.get("label")).strip() if extra_dict.get("label") else None)
                or (
                    str(getattr(clone_job, "clone_label", "") or "").strip() or None
                    if clone_job is not None
                    else None
                )
            )
            schedule_id = (
                str(extra_dict.get("schedule_id")).strip() or None
                if extra_dict.get("schedule_id")
                else None
            )
            schedule_name = (
                str(extra_dict.get("schedule_name")).strip() or None
                if extra_dict.get("schedule_name")
                else None
            )

            raw_waiting_reason = (
                getattr(onto_rec, "waiting_reason", None)
                if onto_rec is not None and resolved_lifecycle == "awaiting_input"
                else None
            )
            waiting_reason = (
                str(raw_waiting_reason).strip() or None if raw_waiting_reason else None
            )
            active_tasks_by_emp.setdefault(emp_id, []).append(
                {
                    "session_id": sid,
                    "title": effective_title,
                    "status": resolved_status,
                    "lifecycle_state": resolved_lifecycle,
                    "waiting_reason": waiting_reason,
                    "need_decision": need_decision,
                    "work_source": work_source,
                    "work_source_label": work_source_label,
                    "origin": effective_origin,
                    "caller_employee_id": caller_employee_id,
                    "caller_employee_title": caller_employee_title,
                    "channel_label": channel_label,
                    "clone_label": clone_label,
                    "schedule_id": schedule_id,
                    "schedule_name": schedule_name,
                    "has_running_worker": has_running_worker,
                    "running_worker_count": len(plain_workers),
                    "running_collab_count": len(collab_workers),
                    "last_active_at": ts_ms,
                    **liveness_fields,
                }
            )

    # 尚在创建落盘窗口、尚未出现在 record_reader 中的 active_session_ids 也计入在办数、总数与工位槽
    has_unflushed = any(
        sid and sid not in seen_sids for post in records for sid in post.active_session_ids
    )
    if has_unflushed:
        from frago.session.service import _parse_iso_epoch

        env_recent = _recent_selection_ms.get(_env_key(), {})
        loaded_onto = _get_onto_by_sid()
        loaded_probes = _get_probes()
        for post in records:
            emp_id = post.member_post_id
            bucket = counts.setdefault(emp_id, {"active": 0, "total": 0})
            recent_ts = env_recent.get(emp_id, 0)
            post_updated_s = _parse_iso_epoch(getattr(post, "updated_at", None))
            within_flush_window = (
                (recent_ts > 0 and (now_ms - recent_ts) <= 60_000)
                or (post_updated_s is not None and (now_s - post_updated_s) <= 60.0)
            )
            for sid in post.active_session_ids:
                if sid and sid not in seen_sids:
                    seen_sids.add(sid)
                    onto_rec = loaded_onto.get(sid)
                    if onto_rec is not None:
                        is_unflushed_active = getattr(onto_rec, "lifecycle_state", None) in (
                            "running",
                            "queued",
                        )
                    else:
                        probe_alive = (
                            loaded_probes is not None
                            and (
                                sid in loaded_probes.live_drive_pids
                                or sid in loaded_probes.live_core_markers
                                or sid in loaded_probes.live_dispatch_targets
                            )
                        )
                        is_unflushed_active = bool(
                            probe_alive
                            or core_alive.get(sid) is True
                            or (
                                _still_alive is not None
                                and _still_alive(
                                    sid,
                                    in_tmux=tmux_name_for(sid) in open_names,
                                    core_alive=core_alive,
                                )
                            )
                            or within_flush_window
                        )
                    if is_unflushed_active:
                        bucket["active"] += 1
                        bucket["total"] += 1
                        active_sids_by_emp.setdefault(emp_id, []).append(sid)
                        unflushed_extra = (
                            onto_rec.extra
                            if onto_rec is not None and isinstance(onto_rec.extra, dict)
                            else {}
                        )
                        emp_job = emp_job_by_target.get(sid)
                        unflushed_origin = (
                            getattr(onto_rec, "origin", None)
                            if onto_rec is not None
                            else ("worker" if emp_job is not None else "human")
                        )
                        caller_emp_id = (
                            (getattr(emp_job, "caller_employee_id", None) or "").strip() or None
                            if emp_job is not None
                            else None
                        ) or (str(unflushed_extra.get("caller_employee_id") or "").strip() or None)
                        caller_emp_title = (
                            posts_by_id[caller_emp_id].title
                            if caller_emp_id and caller_emp_id in posts_by_id
                            else caller_emp_id
                        )
                        w_source = classify_employee_work_source(
                            origin=unflushed_origin,
                            relation_kind=getattr(onto_rec, "relation_kind", None) if onto_rec else None,
                            is_clone=bool(
                                onto_rec is not None and getattr(onto_rec, "relation_kind", None) == "clone"
                            ),
                            is_local_ops=sid in local_ops_ids,
                            employee_id=emp_id,
                            caller_employee_id=caller_emp_id,
                            is_employee_dispatch=emp_job is not None,
                        )
                        u_title = (
                            custom_titles.get(sid)
                            or (
                                str(getattr(onto_rec, "prompt_head", "") or "").strip()[:60]
                                if onto_rec is not None
                                else ""
                            )
                            or (
                                str(getattr(emp_job, "task_summary", "") or "").strip()[:60]
                                if emp_job is not None
                                else ""
                            )
                            or "启动中任务"
                        )
                        u_ch_label = (
                            resolve_channel_display_label(
                                conv_key=unflushed_extra.get("conv_key"),
                                channel=unflushed_extra.get("channel"),
                                title=u_title,
                            )
                            if w_source == "channel"
                            else None
                        )
                        unflushed_lc = (
                            str(getattr(onto_rec, "lifecycle_state", "running"))
                            if onto_rec is not None
                            else "running"
                        )
                        unflushed_raw_wr = (
                            getattr(onto_rec, "waiting_reason", None)
                            if onto_rec is not None and unflushed_lc == "awaiting_input"
                            else None
                        )
                        unflushed_waiting_reason = (
                            str(unflushed_raw_wr).strip() or None if unflushed_raw_wr else None
                        )
                        from frago.ontology.projectors import project_session_liveness

                        u_liveness = project_session_liveness(
                            session_id=sid,
                            status="running",
                            lifecycle_state=unflushed_lc,
                            is_alive=True,
                            need_decision=False,
                            has_running_worker=False,
                            last_active_ms=now_ms,
                            now_ms=now_ms,
                            extra=unflushed_extra,
                            step_count=int(getattr(onto_rec, "step_count", 0) or 0) if onto_rec is not None else 0,
                            has_transcript=False,
                        )
                        if u_liveness["is_placeholder_handle"] or u_liveness["liveness_tier"] == "suspect_stalled":
                            bucket["active"] = max(0, bucket["active"] - 1)
                            continue
                        active_tasks_by_emp.setdefault(emp_id, []).append(
                            {
                                "session_id": sid,
                                "title": u_title,
                                "status": "running",
                                "lifecycle_state": unflushed_lc,
                                "waiting_reason": unflushed_waiting_reason,
                                "need_decision": False,
                                "work_source": w_source,
                                "work_source_label": format_employee_work_source_label(
                                    w_source,
                                    caller_employee_title=caller_emp_title,
                                    caller_employee_id=caller_emp_id,
                                    channel_label=u_ch_label,
                                ),
                                "origin": str(unflushed_origin or "human"),
                                "caller_employee_id": caller_emp_id,
                                "caller_employee_title": caller_emp_title,
                                "channel_label": u_ch_label,
                                "clone_label": str(unflushed_extra.get("label") or "").strip() or None,
                                "schedule_id": str(unflushed_extra.get("schedule_id") or "").strip() or None,
                                "schedule_name": str(unflushed_extra.get("schedule_name") or "").strip() or None,
                                "has_running_worker": False,
                                "running_worker_count": 0,
                                "running_collab_count": 0,
                                "last_active_at": now_ms,
                                **u_liveness,
                            }
                        )

    work_summaries: dict[str, dict[str, Any]] = {}
    for post in records:
        emp_id = post.member_post_id
        cnt = counts.setdefault(emp_id, {"active": 0, "total": 0})
        tasks = active_tasks_by_emp.get(emp_id, [])
        tasks.sort(
            key=lambda t: (
                0 if t.get("need_decision") else 1,
                0
                if (
                    t.get("status") == "running"
                    or t.get("lifecycle_state") in ("running", "queued")
                )
                else 1,
                -int(t.get("last_active_at") or 0),
                str(t.get("session_id") or ""),
            )
        )
        src_counts = _empty_source_counts()
        for t in tasks:
            ws_key = str(t.get("work_source") or "human")
            if ws_key in src_counts:
                src_counts[ws_key] += 1
        pending_cnt = int(pending_decisions_by_emp.get(emp_id, 0))
        work_summaries[emp_id] = {
            "activity_state": resolve_employee_activity_state(
                active_task_count=cnt["active"],
                pending_decision_count=pending_cnt,
                total_session_count=cnt["total"],
            ),
            "active_task_count": cnt["active"],
            "pending_decision_count": pending_cnt,
            "total_session_count": cnt["total"],
            "running_worker_count": len(emp_running_workers_set.get(emp_id, ())),
            "running_collab_count": len(emp_running_collabs_set.get(emp_id, ())),
            "active_source_counts": src_counts,
            "active_tasks": tasks,
        }

    return usage, counts, active_sids_by_emp, work_summaries


def _compute_usage_and_counts_from_sessions(
    records: Sequence[EmployeePostRecord],
) -> tuple[dict[str, int], dict[str, dict[str, int]]]:
    usage, counts, _active_sids, _work_summaries = _compute_usage_counts_and_work_summary(records)
    return usage, counts


def _compute_usage_from_sessions(records: Sequence[EmployeePostRecord]) -> dict[str, int]:
    usage, _ = _compute_usage_and_counts_from_sessions(records)
    return usage


def _merge_full_snapshot(
    env: tuple[str, str, str],
    records: Sequence[EmployeePostRecord],
    base_ms: Mapping[str, int],
    base_counts: Mapping[str, Mapping[str, int]],
    base_active_sids: Mapping[str, Sequence[str]],
    base_work_summaries: Mapping[str, Mapping[str, Any]],
) -> _SnapshotTuple:
    merged_ms = dict(base_ms)
    for pid, ts_ms in _recent_selection_ms.get(env, {}).items():
        if ts_ms > merged_ms.get(pid, 0):
            merged_ms[pid] = ts_ms
    merged_counts = {pid: dict(cnt) for pid, cnt in base_counts.items()}
    merged_active_sids = {pid: list(sids) for pid, sids in base_active_sids.items()}
    merged_work = {pid: _clone_work_summary(ws) for pid, ws in base_work_summaries.items()}
    for post in records:
        pid = post.member_post_id
        cnt = merged_counts.setdefault(pid, {"active": 0, "total": 0})
        merged_active_sids.setdefault(pid, [])
        merged_work.setdefault(pid, _empty_work_summary(total=cnt["total"]))
    return merged_ms, merged_counts, merged_active_sids, merged_work


def _store_cache_locked(
    env: tuple[str, str, str],
    sig: tuple[tuple[str, tuple[str, ...]], ...],
    computed: _SnapshotTuple,
) -> None:
    global _cached_at, _cached_env_key, _cached_records_sig
    global _cached_ms_by_emp, _cached_counts_by_emp
    global _cached_active_sids_by_emp, _cached_work_summaries_by_emp
    computed_ms, computed_counts, computed_active_sids, computed_work = computed
    _cached_env_key = env
    _cached_records_sig = sig
    _cached_at = time.monotonic()
    _cached_ms_by_emp = dict(computed_ms)
    _cached_counts_by_emp = {pid: dict(cnt) for pid, cnt in computed_counts.items()}
    _cached_active_sids_by_emp = {pid: list(sids) for pid, sids in computed_active_sids.items()}
    _cached_work_summaries_by_emp = {
        pid: _clone_work_summary(ws) for pid, ws in computed_work.items()
    }
    _last_known_ms_by_env[env] = dict(computed_ms)


def _schedule_background_refresh(
    env: tuple[str, str, str],
    sig: tuple[tuple[str, tuple[str, ...]], ...],
    records: tuple[EmployeePostRecord, ...],
) -> bool:
    """Singleflight 后台异步刷新进程内内存快照；复用常驻单线程执行器避免短命线程抖动。"""
    global _bg_refresh_executor
    key = (env, sig)
    with _lock:
        if key in _bg_refresh_keys or _inflight_key == key:
            return False
        _bg_refresh_keys.add(key)
        if _bg_refresh_executor is None:
            _bg_refresh_executor = ThreadPoolExecutor(
                max_workers=1,
                thread_name_prefix="frago-employee-usage-swr",
            )
        executor = _bg_refresh_executor

    def _worker() -> None:
        try:
            computed = _compute_usage_counts_and_work_summary(records)
            with _lock:
                # 仅当当前运行环境仍匹配（未在测试中被切环境）时落回内存快照
                if _env_key() == env:
                    _store_cache_locked(env, sig, computed)
        except Exception:  # noqa: BLE001 — 后台刷新异常不向上冒泡，保留旧内存快照
            pass
        finally:
            with _lock:
                _bg_refresh_keys.discard(key)

    try:
        executor.submit(_worker)
    except RuntimeError:
        with _lock:
            _bg_refresh_keys.discard(key)
        return False
    return True


def get_employee_last_used_ms_snapshot(
    records: Sequence[EmployeePostRecord],
    *,
    trigger_bg_refresh: bool | None = None,
) -> dict[str, int]:
    """只读进程内内存快照（O(员工数)），绝不同步扫描会话，专供 `?view=picker` 轻视图使用。

    若服务刚冷启动且内存快照尚未就绪，返回 `{}`（叠加 `_recent_selection_ms`）并可按需在后台
    非阻塞触发单飞预热；调用方直接返回 `last_used_at: null`，绝不阻塞新建会话弹窗。
    """
    env = _env_key()
    sig = _records_signature(records)
    now_mono = time.monotonic()

    needs_refresh = False
    with _lock:
        if _cached_env_key == env:
            base_ms = dict(_cached_ms_by_emp)
            needs_refresh = (now_mono - _cached_at) >= _CACHE_TTL_S or _cached_records_sig != sig
        else:
            base_ms = dict(_last_known_ms_by_env.get(env, {}))
            needs_refresh = True
        merged_ms = dict(base_ms)
        for pid, ts_ms in _recent_selection_ms.get(env, {}).items():
            if ts_ms > merged_ms.get(pid, 0):
                merged_ms[pid] = ts_ms

    should_bg = (
        trigger_bg_refresh
        if trigger_bg_refresh is not None
        else not bool(os.environ.get("PYTEST_CURRENT_TEST"))
    )
    if should_bg and needs_refresh and records:
        _schedule_background_refresh(env, sig, tuple(records))
    return merged_ms


def get_employee_usage_and_work_summary(
    records: Sequence[EmployeePostRecord],
) -> _SnapshotTuple:
    """Return `(last_used_ms, session_counts, active_session_ids, work_summaries)`.

    Uses in-process memory SWR + Singleflight:
    - Fresh cache hit: immediate return.
    - Stale cache hit (TTL expired for same env/sig): return stale snapshot immediately and kick
      off one background Singleflight refresh thread.
    - Cold cache / invalidated / signature changed: Singleflight coalescing so concurrent callers
      share a single scan instead of triggering duplicate full scans.
    """
    global _inflight_key, _inflight_event, _inflight_result, _inflight_error
    env = _env_key()
    sig = _records_signature(records)
    key = (env, sig)
    now_mono = time.monotonic()

    wait_event: threading.Event | None = None
    is_leader = False
    stale_result: _SnapshotTuple | None = None

    with _lock:
        if _cached_env_key == env and _cached_records_sig == sig:
            if (now_mono - _cached_at) < _CACHE_TTL_S:
                return _merge_full_snapshot(
                    env,
                    records,
                    _cached_ms_by_emp,
                    _cached_counts_by_emp,
                    _cached_active_sids_by_emp,
                    _cached_work_summaries_by_emp,
                )
            if _cached_at > 0.0:
                stale_result = _merge_full_snapshot(
                    env,
                    records,
                    _cached_ms_by_emp,
                    _cached_counts_by_emp,
                    _cached_active_sids_by_emp,
                    _cached_work_summaries_by_emp,
                )
                needs_bg = key not in _bg_refresh_keys and _inflight_key != key
                if not needs_bg:
                    return stale_result
                _start_bg = True
            else:
                _start_bg = False
        else:
            _start_bg = False

        if not _start_bg:
            if _inflight_key == key and _inflight_event is not None:
                wait_event = _inflight_event
            else:
                _inflight_key = key
                _inflight_event = threading.Event()
                _inflight_result = None
                _inflight_error = None
                wait_event = _inflight_event
                is_leader = True

    if _start_bg and stale_result is not None:
        _schedule_background_refresh(env, sig, tuple(records))
        return stale_result

    if is_leader:
        try:
            computed = _compute_usage_counts_and_work_summary(records)
        except BaseException as exc:  # noqa: BLE001
            with _lock:
                _inflight_error = exc
                if _inflight_event is wait_event:
                    _inflight_key = None
                    _inflight_event = None
                if wait_event is not None:
                    wait_event.set()
            raise
        with _lock:
            _store_cache_locked(env, sig, computed)
            _inflight_result = (
                dict(computed[0]),
                {pid: dict(c) for pid, c in computed[1].items()},
                {pid: list(s) for pid, s in computed[2].items()},
                {pid: _clone_work_summary(w) for pid, w in computed[3].items()},
            )
            if _inflight_event is wait_event:
                _inflight_key = None
                _inflight_event = None
            if wait_event is not None:
                wait_event.set()
            return _merge_full_snapshot(env, records, *computed)

    # Follower: wait for the in-flight Singleflight leader to finish
    if wait_event is not None:
        wait_event.wait()
    with _lock:
        if _cached_env_key == env and _cached_records_sig == sig and _cached_at > 0.0:
            return _merge_full_snapshot(
                env,
                records,
                _cached_ms_by_emp,
                _cached_counts_by_emp,
                _cached_active_sids_by_emp,
                _cached_work_summaries_by_emp,
            )
        if _inflight_result is not None:
            return _merge_full_snapshot(env, records, *_inflight_result)
        if _inflight_error is not None:
            raise _inflight_error

    # Fallback if cache was invalidated concurrently during wait
    computed = _compute_usage_counts_and_work_summary(records)
    with _lock:
        _store_cache_locked(env, sig, computed)
        return _merge_full_snapshot(env, records, *computed)


def get_employee_usage_summary(
    records: Sequence[EmployeePostRecord],
) -> tuple[dict[str, int], dict[str, dict[str, int]]]:
    """Return `({member_post_id: last_used_ms}, {member_post_id: {'active': n, 'total': m}})`."""
    merged_ms, merged_counts, _active_sids, _work_summaries = get_employee_usage_and_work_summary(
        records
    )
    return merged_ms, merged_counts


def get_employee_last_used_ms(records: Sequence[EmployeePostRecord]) -> dict[str, int]:
    """Return `{member_post_id: last_used_ms}` merged from real sessions and recent launches."""
    merged_ms, _ = get_employee_usage_summary(records)
    return merged_ms
