"""会话工作台的接口：四个只读 + 一个发送（spec 20260729-session-workbench-webui）。

只读那四个只做取用与序列化：把 :mod:`frago.session.record_reader` 给的数据类拍成
JSON，把它抛的异常翻成状态码。记录归类、字段推导、家族判定这些全在核心数据层做完了，
本模块 NEVER 重做一遍——重做两份判据迟早会各走各的。

发送那一个（``POST /workbench/sessions/{sid}/send``）从 ``/api/claude-sessions`` 那边
搬了过来，同时补上了另外两家。搬家的理由是名字得说真话：那条路的名字写着 claude，
而工作台的清单里躺着三家的会话，人对着 codex 的一行说话，请求却发去一个叫
claude-sessions 的地方，谁读都会以为发错了。判家族、查工作目录、挑 driver 都在
``services.session_send`` 里做完，本模块只做解码图片与翻状态码。

分层：服务层。可以 import ``session/``，NEVER import ``cli/``。
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import os
import re
import stat
import subprocess
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import asdict, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query, Response
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

from frago.agent_driver.tmux_session import TmuxSendError, TmuxStartupError
from frago.employee import (
    EmployeeOntologyService,
    default_employee_color,
    employees_dir,
    get_post,
    list_posts,
    resolve_avatar_state,
    resolve_session_employee_id,
    save_post,
)
from frago.ontology.runtime import (
    DECISION_SESSION_WINDOW_MS,
    DECISION_TAIL_SCAN_LIMIT,
)
from frago.server.path_policy import (
    frago_data_root as _frago_data_root,
)
from frago.server.path_policy import (
    frago_home_root as _frago_home_root,
)
from frago.server.path_policy import (
    is_internal_frago_non_data_path as _is_internal_frago_non_data_path,
)
from frago.server.path_policy import (
    is_sensitive_credential_path as _is_sensitive_cited_path,
)
from frago.server.services import (
    callback_inbox_dispatcher,
    coreagent_runner,
    file_history,
    session_send,
    workbench_agents,
    workbench_branch,
    workbench_groups,
    workbench_handoff,
    workbench_new_session,
    workbench_pins,
    workbench_queue,
    workbench_titles,
    workbench_today,
    workbench_views,
)
from frago.server.services.system_service import SystemService, UnsupportedPlatformError
from frago.server.services.webui_uploads import (
    ImageUploadError,
    build_prompt_with_attachments,
    resolve_uploaded_image,
    save_uploaded_documents,
    save_uploaded_images,
)
from frago.session import record_reader, session_files
from frago.session import search as session_search
from frago.session.engine_cli import EngineCliFailed, EngineCliMissing
from frago.session.record_reader import DEFAULT_LIMIT, UnknownSessionFamily
from frago.skills.skill_prompt import UnknownSkill, embed_skills, load_skills

router = APIRouter()

_DEFAULT_RECORD_READER_LIST_SESSIONS = record_reader.list_sessions
_DEFAULT_RECORD_READER_READ_RECORDS = record_reader.read_records
_DEFAULT_WORKBENCH_TITLES_LOAD = workbench_titles.load

MAX_ROUTE_CACHE_ENTRIES = 2048
_ROUTE_CACHE_LOCK = threading.Lock()
_OBSERVER_DECISION_CACHE: OrderedDict[str, tuple[tuple[int, int], tuple[bool, bool]]] = OrderedDict()
_TRAILING_CARD_CACHE: OrderedDict[str, tuple[int, bool]] = OrderedDict()
# sid -> ((abs_path, mtime_ns, size), record_max_seq)
_RECONCILE_SEQ_CACHE: OrderedDict[str, tuple[tuple[str, int, int], int]] = OrderedDict()
# sid -> (server_boot_id, session_stopped, blocked_by_card, running, need_decision, has_running_worker)
_RECONCILE_RUNTIME_FP_CACHE: OrderedDict[str, tuple[str, bool, bool, bool, bool, bool]] = (
    OrderedDict()
)
_RECONCILE_CONTRACT_LOCK = threading.RLock()
_RECONCILE_CONTRACT_SINGLETON: Any = None
_RECONCILE_ACTION_SINGLETON: Any = None
_RAW_PATH_RE = re.compile(r"(?:/Users/|/home/|/private/var/|/tmp/|C:\\\\)[^\s'\",;:）)\]]+")
_RAW_PY_EXC_RE = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]*(?:Error|Exception):\s*")
_RAW_OS_ERR_RE = re.compile(
    r"(?:\(os error \d+\)|No such file or directory|Permission denied|Errno \d+|Connection refused|Broken pipe)",
    re.IGNORECASE,
)
_HAS_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_ENSURE_WATCHING_INFLIGHT: set[str] = set()
_ENSURE_WATCHING_TASKS: set[asyncio.Task[None]] = set()
_SESSION_ROWS_INFLIGHT: dict[
    tuple[Any, ...], asyncio.Task[tuple[list[dict[str, Any]], int]]
] = {}
_SESSION_ROWS_CACHE: OrderedDict[tuple[Any, ...], tuple[float, list[dict[str, Any]], int]] = (
    OrderedDict()
)
_SESSION_ROWS_CACHE_MAX = 16
_SESSION_ROWS_FRESH_TTL_S = 10.0
_SESSION_ROWS_STALE_TTL_S = 3600.0
_SESSION_ROWS_WARM_INTERVAL_S = 20.0
_SESSION_ROWS_WARMER_TASK: asyncio.Task[None] | None = None
_ALLOW_SESSION_ROWS_CACHE_IN_TESTS = False
_SESSION_TITLE_PATCH_GEN = 0
_SESSION_TITLE_PATCHES: dict[str, tuple[int, str]] = {}
_SESSION_TITLE_PATCHES_MAX = 256
_SESSION_RUNTIME_PATCH_GEN = 0
_SESSION_RUNTIME_PATCHES: dict[str, tuple[int, dict[str, Any]]] = {}
_SESSION_RUNTIME_PATCHES_MAX = 256
_DISPATCH_JOBS_CACHE: (
    dict[tuple[str, bool, bool], tuple[float, int, tuple[int, int, int], tuple[Any, ...]]] | None
) = None
_DISPATCH_JOBS_CACHE_TTL_S = 5.0
_DISPATCH_REFRESH_LOCK = threading.Lock()
_RECENT_DECISION_WINDOW_MS = DECISION_SESSION_WINDOW_MS
_DISPATCH_STARTUP_GRACE_MS = 60_000
_DISPATCH_REPLY_OVERTAKEN_GRACE_MS = 5_000


def _invalidate_session_rows_cache(
    loop: asyncio.AbstractEventLoop | None = None,
) -> None:
    """在置顶、今日捡回、发信答复等工作台状态变更后将快照标旧并异步触发后台重算，避免下次刷新被迫同步冷算。

    支持在后台工作线程（如 ``WorkbenchStreamBridge`` 监听线程或 ``asyncio.to_thread`` 线程）
    经 ``call_soon_threadsafe`` 线程安全调度到主事件循环，避免 ``asyncio.get_running_loop()``
    静默失败导致后台刷新从未启动。
    """
    with _ROUTE_CACHE_LOCK:
        for key, (_ts, rows, total_count) in list(_SESSION_ROWS_CACHE.items()):
            _SESSION_ROWS_CACHE[key] = (0.0, rows, total_count)
    if not _session_rows_cache_enabled():
        return

    def _schedule_bg_refresh() -> None:
        base_key = (None, 24.0, frozenset())
        bg_task = _start_session_rows_task(
            base_key,
            filter_employee_id=None,
            window_hours=24.0,
            include_ids=None,
        )
        bg_task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        target_loop = loop
        if target_loop is None:
            with contextlib.suppress(Exception):
                from frago.server.services.workbench_stream_bridge import (
                    WorkbenchStreamBridge,
                )

                bridge_inst = WorkbenchStreamBridge._instance
                if bridge_inst is not None:
                    target_loop = bridge_inst._loop
        if target_loop is not None and not target_loop.is_closed():
            with contextlib.suppress(RuntimeError):
                target_loop.call_soon_threadsafe(_schedule_bg_refresh)
        return
    _schedule_bg_refresh()


def _resolve_session_employee_id_for_cache(sid: str) -> str | None:
    """轻量解析会话归属员工 ID（用于发信与答复后失效对应员工看板缓存）。"""
    clean_sid = str(sid or "").strip()
    if not clean_sid:
        return None
    employee_id: str | None = None
    with contextlib.suppress(Exception):
        employee_id = resolve_session_employee_id(clean_sid)
    if not employee_id:
        with contextlib.suppress(Exception), workbench_new_session._lock:
            for launch in workbench_new_session._launches.values():
                if launch.employee_id and (
                    launch.session_id == clean_sid or launch.handle == clean_sid
                ):
                    employee_id = launch.employee_id
                    break
    return employee_id.strip() if isinstance(employee_id, str) and employee_id.strip() else None


def _resolve_session_conv_key_for_decisions(sid: str) -> str | None:
    """只读反查会话关联的外部渠道 conv_key，供原会话作答时同步作废渠道旧卡。"""
    clean_sid = str(sid or "").strip()
    if not clean_sid:
        return None
    with contextlib.suppress(Exception):
        from frago.session.service import get_default_session_service

        onto_svc = get_default_session_service()
        rec = onto_svc.get_session(clean_sid)
        if rec is not None:
            extra = getattr(rec, "extra", None)
            if isinstance(extra, dict):
                ck = str(extra.get("conv_key") or "").strip()
                if ck:
                    return ck
        list_gens = getattr(onto_svc, "list_channel_generation_rows_by_session", None)
        if callable(list_gens):
            gens = list_gens()
            if isinstance(gens, Mapping) and clean_sid in gens:
                ck = str(gens[clean_sid].get("conv_key") or "").strip()
                if ck:
                    return ck
    return None


def _supersede_session_decisions_sync(
    session_ids: Sequence[str],
    *,
    reason: str,
) -> list[dict[str, Any]]:
    """同步将指定会话关联的活跃渠道卡与搁置影子记录经本体契约跃迁为 superseded。"""
    from frago.decision_inbox import get_decision_inbox_service

    svc = get_decision_inbox_service()
    superseded: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for raw_sid in session_ids:
        sid = str(raw_sid or "").strip()
        if not sid:
            continue
        conv_key = _resolve_session_conv_key_for_decisions(sid)
        items = svc.supersede_pending_for_conv(
            conv_key=conv_key,
            session_id=sid,
            reason=reason,
            actor="system",
        )
        for item in items:
            pid = str(item.get("proposal_id") or "")
            if pid and pid not in seen_ids:
                seen_ids.add(pid)
                superseded.append(item)
    return superseded


async def _invalidate_caches_after_send(
    session_ids: Sequence[str],
    *,
    is_card_answer: bool = False,
    decision_action: str = "session_reply",
    supersede_reason: str = "原会话已提交回复，同会话待决卡与搁置记录自动失效",
    runtime_patch: Mapping[str, Any] | None = None,
    broadcast_session_updated: bool = False,
    session_updated_reason: str | None = None,
    reply_text: str | None = None,
    is_decision_answer: bool = False,
) -> None:
    """发信或答复决策卡成功落盘/派发后，主动失效三层短缓存、原地覆写列表运行态、同步外部渠道卡并实时广播状态更新。"""
    clean_sids: list[str] = []
    for raw_sid in session_ids:
        s = str(raw_sid or "").strip()
        if s and s not in clean_sids:
            clean_sids.append(s)

    cached_card_flags: list[bool | None] = [
        peek_trailing_card_cache(s) for s in clean_sids
    ]
    if clean_sids:
        with _ROUTE_CACHE_LOCK:
            for s in clean_sids:
                _TRAILING_CARD_CACHE.pop(s, None)
        if runtime_patch:
            for s in clean_sids:
                patch_session_runtime_in_cache(
                    s,
                    need_decision=runtime_patch.get("need_decision"),
                    status=runtime_patch.get("status"),
                    running=runtime_patch.get("running"),
                )
    _invalidate_session_rows_cache()

    emp_id: str | None = None
    for s in clean_sids:
        emp_id = await asyncio.to_thread(_resolve_session_employee_id_for_cache, s)
        if emp_id:
            break
    if emp_id:
        from frago.server.services.employee_usage import invalidate_employee_usage_cache

        invalidate_employee_usage_cache(emp_id)

    if clean_sids and reply_text is not None and (is_decision_answer or is_card_answer):
        from frago.server.services.channel_card_coordinator import (
            sync_external_cards_after_session_reply,
        )

        for s in clean_sids:
            try:
                await sync_external_cards_after_session_reply(
                    s,
                    text=reply_text,
                    is_decision_answer=True,
                    actor="webui",
                )
            except Exception:  # noqa: BLE001 — 非致命同步，绝不阻塞主发信返回
                logger.warning(
                    "sync_external_cards_after_session_reply failed for sid=%s",
                    s,
                    exc_info=True,
                )

    superseded_cards: list[dict[str, Any]] = []
    if clean_sids:
        try:
            superseded_cards = await asyncio.to_thread(
                _supersede_session_decisions_sync,
                clean_sids,
                reason=supersede_reason,
            )
        except Exception:  # noqa: BLE001
            logger.debug(
                "Supersede pending decisions after send failed (sids=%s)",
                clean_sids,
                exc_info=True,
            )

    if superseded_cards:
        with contextlib.suppress(Exception):
            from frago.server.services.channel_card_coordinator import (
                trigger_patch_card_for_items,
            )

            trigger_patch_card_for_items(
                superseded_cards,
                status="superseded",
                summary_text="已在原会话中回复，旧决策卡已失效",
            )

    should_broadcast = bool(
        is_card_answer
        or is_decision_answer
        or superseded_cards
        or any(flag is not False for flag in cached_card_flags)
    )
    if should_broadcast and clean_sids:
        primary_sid = clean_sids[-1]
        with contextlib.suppress(Exception):
            from frago.server.websocket import broadcast_decision_inbox_update

            await broadcast_decision_inbox_update(
                None,
                action=decision_action,
                proposal_id=f"session:{primary_sid}",
                session_id=primary_sid,
            )

    if broadcast_session_updated and clean_sids:
        primary_sid = clean_sids[-1]
        patch_map = dict(runtime_patch) if runtime_patch else {}
        eff_running = bool(
            patch_map["running"]
            if "running" in patch_map and patch_map["running"] is not None
            else (patch_map.get("status") == "running")
        )
        eff_status = str(
            patch_map.get("status") or ("running" if eff_running else "done")
        )
        eff_need_decision = (
            False
            if (eff_running or eff_status == "running")
            else bool(patch_map.get("need_decision", False))
        )
        eff_reason = str(session_updated_reason or decision_action or "session_reply")
        with contextlib.suppress(Exception):
            from frago.server.websocket import (
                broadcast_session_updated as ws_broadcast_session_updated,
            )

            await ws_broadcast_session_updated(
                primary_sid,
                need_decision=eff_need_decision,
                running=eff_running,
                status=eff_status,
                reason=eff_reason,
            )


def start_session_rows_warmer() -> None:
    """启动 24 小时会话清单快照的后台预热与定时保鲜循环。"""
    global _SESSION_ROWS_WARMER_TASK
    if not _session_rows_cache_enabled():
        return
    if _SESSION_ROWS_WARMER_TASK is not None and not _SESSION_ROWS_WARMER_TASK.done():
        return

    async def _warmer_loop() -> None:
        base_key = (None, 24.0, frozenset())
        # 启动后让出事件循环片刻，立刻预热第一份 24h 快照
        await asyncio.sleep(0.5)
        while True:
            try:
                cached = _session_rows_cache_get(base_key)
                age_s = (time.monotonic() - cached[0]) if cached is not None else float("inf")
                if age_s >= _SESSION_ROWS_FRESH_TTL_S:
                    task = _start_session_rows_task(
                        base_key,
                        filter_employee_id=None,
                        window_hours=24.0,
                        include_ids=None,
                    )
                    await asyncio.shield(task)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug("Session rows warmer refresh failed", exc_info=True)
            await asyncio.sleep(_SESSION_ROWS_WARM_INTERVAL_S)

    _SESSION_ROWS_WARMER_TASK = asyncio.create_task(_warmer_loop(), name="workbench-session-warmer")


async def stop_session_rows_warmer() -> None:
    """优雅停止后台保鲜循环。"""
    global _SESSION_ROWS_WARMER_TASK
    task = _SESSION_ROWS_WARMER_TASK
    _SESSION_ROWS_WARMER_TASK = None
    if task is not None and not task.done():
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


def _dispatch_dir_freshness_stamp(root: Path, revs_dir: Path | None = None) -> tuple[int, int, int]:
    """只读计算派发账本目录与 ``callback_inbox_revs`` 的复合时间戳，确保跨进程新写盘或递增水标立即令缓存失效。"""
    main_mtime = 0
    revs_mtime = 0
    revs_max_file_mtime = 0
    with contextlib.suppress(OSError):
        if root.is_dir():
            main_mtime = root.stat().st_mtime_ns
    target_revs = revs_dir if revs_dir is not None else (root.parent / "callback_inbox_revs")
    with contextlib.suppress(OSError):
        if target_revs.is_dir():
            revs_mtime = target_revs.stat().st_mtime_ns
            with os.scandir(target_revs) as it:
                for entry in it:
                    with contextlib.suppress(OSError):
                        st = entry.stat()
                        if st.st_mtime_ns > revs_max_file_mtime:
                            revs_max_file_mtime = st.st_mtime_ns
    return (main_mtime, revs_mtime, revs_max_file_mtime)


def _list_dispatch_jobs_cached(
    *,
    force_refresh: bool = False,
    reconcile_superseded: bool = True,
    active_only: bool = False,
    readonly: bool = False,
) -> list[Any]:
    """带真实目录 mtime 与 ``callback_inbox_revs`` 复合印记的异步派发单缓存（支持只读与单飞合并，杜绝跨进程新水标配旧缓存撕裂）。"""
    global _DISPATCH_JOBS_CACHE
    from frago.session import async_dispatch

    list_fn = async_dispatch.list_dispatch_jobs
    fn_id = id(list_fn)
    root = async_dispatch.dispatch_store_dir_readonly()
    revs_dir = async_dispatch.inbox_revs_dir_readonly()
    if not root.is_dir() and not os.environ.get("PYTEST_CURRENT_TEST"):
        return []

    cache_key = (os.path.abspath(root), bool(reconcile_superseded), bool(active_only))

    def _invoke_list() -> list[Any]:
        extra_kw: dict[str, Any] = {}
        if readonly:
            with contextlib.suppress(TypeError, ValueError):
                sig = inspect.signature(list_fn)
                if "readonly" in sig.parameters or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD
                    for p in sig.parameters.values()
                ):
                    extra_kw["readonly"] = True
        if reconcile_superseded:
            return list_fn(active_only=active_only, **extra_kw)
        return list_fn(active_only=active_only, _reconcile=False, **extra_kw)

    if os.environ.get("PYTEST_CURRENT_TEST") and not _ALLOW_SESSION_ROWS_CACHE_IN_TESTS:
        return list(_invoke_list())

    if not force_refresh:
        dir_stamp = _dispatch_dir_freshness_stamp(root, revs_dir)
        now_mono = time.monotonic()
        with _ROUTE_CACHE_LOCK:
            cache_map = _DISPATCH_JOBS_CACHE
            cached = cache_map.get(cache_key) if isinstance(cache_map, dict) else None
            if (
                cached is not None
                and cached[1] == fn_id
                and cached[2] == dir_stamp
                and (now_mono - cached[0]) < _DISPATCH_JOBS_CACHE_TTL_S
            ):
                return list(cached[3])

    with _DISPATCH_REFRESH_LOCK:
        if not force_refresh:
            dir_stamp = _dispatch_dir_freshness_stamp(root, revs_dir)
            now_mono = time.monotonic()
            with _ROUTE_CACHE_LOCK:
                cache_map = _DISPATCH_JOBS_CACHE
                cached = cache_map.get(cache_key) if isinstance(cache_map, dict) else None
                if (
                    cached is not None
                    and cached[1] == fn_id
                    and cached[2] == dir_stamp
                    and (now_mono - cached[0]) < _DISPATCH_JOBS_CACHE_TTL_S
                ):
                    return list(cached[3])

        stamp_before = _dispatch_dir_freshness_stamp(root, revs_dir)
        jobs = tuple(_invoke_list())
        stamp_after = _dispatch_dir_freshness_stamp(root, revs_dir)
        if stamp_before == stamp_after:
            refreshed_mono = time.monotonic()
            with _ROUTE_CACHE_LOCK:
                if not isinstance(_DISPATCH_JOBS_CACHE, dict):
                    _DISPATCH_JOBS_CACHE = {}
                _DISPATCH_JOBS_CACHE[cache_key] = (refreshed_mono, fn_id, stamp_after, jobs)
        return list(jobs)


def _lru_cache_get(cache: OrderedDict[str, Any], key: str) -> Any:
    with _ROUTE_CACHE_LOCK:
        value = cache.get(key)
        if value is not None:
            cache.move_to_end(key)
        return value


def _lru_cache_set(
    cache: OrderedDict[str, Any],
    key: str,
    value: Any,
    *,
    max_entries: int | None = None,
) -> None:
    limit = max(1, max_entries if max_entries is not None else MAX_ROUTE_CACHE_ENTRIES)
    with _ROUTE_CACHE_LOCK:
        cache[key] = value
        cache.move_to_end(key)
        while len(cache) > limit:
            cache.popitem(last=False)


def peek_trailing_card_cache(session_id: str) -> bool | None:
    """只读查看某会话最近一次缓存的尾卡判定结果（未命中返回 None）。"""
    cached = _lru_cache_get(_TRAILING_CARD_CACHE, str(session_id or "").strip())
    if cached is None:
        return None
    return bool(cached[1])


def invalidate_trailing_card_cache(
    session_ids: Sequence[str],
    *,
    loop: asyncio.AbstractEventLoop | None = None,
) -> None:
    """失效指定会话的尾卡短缓存并标旧会话列表快照（支持跨线程安全调度刷新）。"""
    clean_sids = [str(s or "").strip() for s in session_ids if str(s or "").strip()]
    if clean_sids:
        with _ROUTE_CACHE_LOCK:
            for s in clean_sids:
                _TRAILING_CARD_CACHE.pop(s, None)
    _invalidate_session_rows_cache(loop=loop)


def _iso_to_epoch_ms(raw: str | None) -> int | None:
    if not raw or not isinstance(raw, str):
        return None
    try:
        return int(datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError:
        return None


logger = logging.getLogger(__name__)


def _safe_error_detail(
    exc: BaseException,
    *,
    fallback: str,
    prefix: str = "",
    log_context: str = "",
    log_exc: bool = False,
) -> str:
    """将后端异常统一收口为经 ``sanitize_user_facing_error`` 净化的大白话提示，杜绝裸出堆栈与本机路径。"""
    raw = str(exc or "").strip()
    if log_context:
        if log_exc:
            logger.exception("workbench %s failed: %s", log_context, raw)
        else:
            logger.warning("workbench %s error: %s", log_context, raw)
    if not raw or "Traceback (most recent call last)" in raw or '\n  File "' in raw:
        return f"{prefix}{fallback}" if (prefix and not fallback.startswith(prefix)) else fallback
    sanitized = session_send.sanitize_user_facing_error(raw)
    if not sanitized:
        return f"{prefix}{fallback}" if (prefix and not fallback.startswith(prefix)) else fallback
    has_raw_leak = bool(
        _RAW_PATH_RE.search(sanitized)
        or _RAW_PY_EXC_RE.search(sanitized)
        or _RAW_OS_ERR_RE.search(sanitized)
    )
    if has_raw_leak:
        if not _HAS_CJK_RE.search(sanitized):
            return f"{prefix}{fallback}" if (prefix and not fallback.startswith(prefix)) else fallback
        sanitized = _RAW_PATH_RE.sub("<路径>", sanitized)
        sanitized = _RAW_PY_EXC_RE.sub("", sanitized)
        sanitized = _RAW_OS_ERR_RE.sub("", sanitized).strip(" ：:")
        if not sanitized:
            return f"{prefix}{fallback}" if (prefix and not fallback.startswith(prefix)) else fallback
    if prefix and not sanitized.startswith(prefix):
        return f"{prefix}{sanitized}"
    return sanitized


def _get_reconcile_contract() -> Any:
    """模块级懒单例：缓存 ``reconcile_session_projections`` 契约，避免每次对账重读 ``frago.json``。"""
    global _RECONCILE_CONTRACT_SINGLETON
    if _RECONCILE_CONTRACT_SINGLETON is None:
        with _RECONCILE_CONTRACT_LOCK:
            if _RECONCILE_CONTRACT_SINGLETON is None:
                from frago.ontology import build_reconcile_session_projections_contract

                _RECONCILE_CONTRACT_SINGLETON = build_reconcile_session_projections_contract()
    return _RECONCILE_CONTRACT_SINGLETON


def _callback_inbox_summaries_by_caller(
    *,
    jobs: Sequence[Any] | None = None,
    force_refresh: bool = False,
    readonly: bool = False,
) -> dict[str, dict[str, Any]]:
    """构建每个存在待消化异步回执的发起方会话 ``CallbackInbox`` 只读摘要映射。"""
    try:
        if jobs is None:
            jobs = _list_dispatch_jobs_cached(
                force_refresh=force_refresh,
                reconcile_superseded=not readonly,
                active_only=True,
                readonly=readonly,
            )
        grouped: dict[str, list[Any]] = {}
        for job in jobs:
            if (job.status or "").strip().lower() != "delivering":
                continue
            ds = (getattr(job, "delivery_state", "queued") or "queued").strip().lower()
            if ds not in ("queued", "delivering"):
                continue
            cid = (job.caller_session_id or "").strip()
            if cid:
                grouped.setdefault(cid, []).append(job)

        summaries: dict[str, dict[str, Any]] = {}
        for cid, items in grouped.items():
            items.sort(
                key=lambda j: (
                    getattr(j, "worker_finished_at", None) or j.updated_at or j.created_at,
                    j.created_at,
                    j.job_id,
                )
            )
            blocked_reason = None
            with contextlib.suppress(Exception):
                blocked_reason = callback_inbox_dispatcher.callback_inbox_blocked_reason(
                    cid, readonly=readonly
                )
            inbox_rev = 0
            with contextlib.suppress(Exception):
                from frago.session import async_dispatch as _ad

                inbox_rev = _ad.get_caller_inbox_rev(cid)
            summaries[cid] = {
                "count": len(items),
                "blocked_reason": blocked_reason,
                "inbox_rev": inbox_rev,
                "items": [
                    {
                        "job_id": j.job_id,
                        "kind": j.kind,
                        "mode": j.mode,
                        "target_session_id": j.target_session_id,
                        "target_name": j.target_name,
                        "employee_id": j.employee_id,
                        "clone_depth": max(0, int(getattr(j, "clone_depth", 0) or 0)),
                        "clone_label": getattr(j, "clone_label", None),
                        "cwd": getattr(j, "cwd", None),
                        "report_file": getattr(j, "report_file", None),
                        "task_summary": j.task_summary,
                        "exit_code": j.exit_code,
                        "delivery_state": (getattr(j, "delivery_state", "queued") or "queued"),
                        "wait_disposition": getattr(j, "wait_disposition", None),
                        "first_eligible_at": getattr(j, "first_eligible_at", None),
                        "worker_finished_at": getattr(j, "worker_finished_at", None),
                        "updated_at": j.updated_at,
                    }
                    for j in items
                ],
            }
        return summaries
    except Exception:  # noqa: BLE001
        logger.debug("构建 CallbackInbox 只读摘要失败", exc_info=True)
        return {}


def _is_dispatch_job_live_running(
    job: Any,
    *,
    live_targets: set[str],
    cur_ms: int,
) -> bool:
    """判断单条 pending/running 派发单是否仍在物理执行或处于启动宽限期内。"""
    tid = (getattr(job, "target_session_id", None) or "").strip()
    if tid and tid in live_targets:
        return True
    wpid = getattr(job, "watcher_pid", None)
    if isinstance(wpid, int) and wpid > 0:
        from frago.session.service import _pid_is_alive

        if _pid_is_alive(wpid):
            return True
    created_ms = _iso_to_epoch_ms(getattr(job, "created_at", None))
    return created_ms is not None and (cur_ms - created_ms) <= _DISPATCH_STARTUP_GRACE_MS


def _dispatch_states_by_caller(
    active_target_ids: set[str] | None = None,
    caller_last_reply_ms: dict[str, int] | None = None,
    now_ms: int | None = None,
    *,
    jobs: Sequence[Any] | None = None,
) -> tuple[set[str], set[str]]:
    """一次扫描异步派发单并校验真实活性与时序，返回 (有运行中子任务的主会话集合, 有排队/送达中回调的主会话集合)。"""
    try:
        if jobs is None:
            jobs = _list_dispatch_jobs_cached()
        if not jobs:
            return set(), set()

        live_targets = active_target_ids or set()
        reply_map = caller_last_reply_ms or {}
        cur_ms = now_ms if now_ms is not None else int(time.time() * 1000)

        # 1. 识别真正活跃的 pending/running 任务，并沿两级嵌套派发链向上传递活性
        running_callers: set[str] = set()
        for job in jobs:
            st = (job.status or "").strip().lower()
            cid = (job.caller_session_id or "").strip()
            if cid and st in ("pending", "running") and _is_dispatch_job_live_running(
                job, live_targets=live_targets, cur_ms=cur_ms
            ):
                running_callers.add(cid)

        changed = True
        while changed:
            changed = False
            for job in jobs:
                st = (job.status or "").strip().lower()
                if st not in ("pending", "running"):
                    continue
                cid = (job.caller_session_id or "").strip()
                tid = (job.target_session_id or "").strip()
                if cid and tid in running_callers and cid not in running_callers:
                    running_callers.add(cid)
                    changed = True

        # 2. 识别真正待投递的 callback（严格排除 superseded/failed/cancelled、僵尸 delivering 与已被主会话新回复超越的单据）
        callback_callers: set[str] = set()
        for job in jobs:
            st = (job.status or "").strip().lower()
            if st in ("superseded", "failed", "cancelled"):
                continue
            cid = (job.caller_session_id or "").strip()
            if not cid:
                continue
            ds = (getattr(job, "delivery_state", None) or "").strip().lower()
            is_cb = st == "delivering" or (st == "completed" and ds in ("queued", "delivering"))
            if not is_cb:
                continue

            completed_ms = _iso_to_epoch_ms(getattr(job, "completed_at", None))
            updated_ms = _iso_to_epoch_ms(getattr(job, "updated_at", None))

            job_ts_ms = completed_ms or updated_ms
            last_reply = reply_map.get(cid)
            if (
                job_ts_ms is not None
                and last_reply is not None
                and last_reply > job_ts_ms + _DISPATCH_REPLY_OVERTAKEN_GRACE_MS
            ):
                continue

            callback_callers.add(cid)
        return running_callers, callback_callers
    except Exception as exc:  # noqa: BLE001 — 读取派发账本异常不阻断工作台清单
        logger.warning("读取派发账本计算工作台在跑/待回传集合失败：%s", exc)
        return set(), set()


def _scan_existing_observer_dirs() -> dict[str, set[str]]:
    """一次 scandir 列出 5 个家族目录下实际存在的会话目录，避免对不存在的数千历史会话逐个 stat。"""
    existing: dict[str, set[str]] = {}
    try:
        from frago.server.services import session_observer
        from frago.session.storage import get_session_base_dir

        base_dir = get_session_base_dir()
        for family, subdir in session_observer._FAMILY_DIR.items():
            fam_dir = base_dir / subdir
            names: set[str] = set()
            try:
                with os.scandir(fam_dir) as it:
                    for entry in it:
                        names.add(entry.name)
            except OSError:
                pass
            existing[family] = names
    except Exception as exc:  # noqa: BLE001 — 扫描异常时返回空表触发保守全量回退
        logger.warning("扫描观察者会话目录失败，回退逐场探测：%s", exc)
        return {}
    return existing


def _observer_slots_state(session_id: str, family: str) -> tuple[bool, bool]:
    """从已落盘的 observer-slots.json 返回 (need_decision, all_tasks_done)。"""
    try:
        from frago.server.services import session_observer

        if family not in session_observer._FAMILY_DIR:
            return False, False
        slots_path = (
            session_observer.session_dir(session_id, family)
            / session_observer.SLOTS_FILENAME
        )
        try:
            st = slots_path.stat()
        except OSError:
            return False, False
        if not stat.S_ISREG(st.st_mode):
            return False, False
        key = (st.st_mtime_ns, st.st_size)
        cache_key = str(slots_path)
        cached = _lru_cache_get(_OBSERVER_DECISION_CACHE, cache_key)
        if cached is not None and cached[0] == key:
            return cached[1]
        slots = session_observer.load_slots(slots_path.parent, session_id, family)
        fallback_at = (
            slots.get("updated_at") or slots.get("tail_at") or slots.get("anchor_at")
        )
        raw_tasks = slots.get("tasks")
        if isinstance(raw_tasks, list) and raw_tasks:
            tasks = [
                session_observer._normalize_task_item(t, fallback_at)
                for t in raw_tasks
                if isinstance(t, dict)
            ]
        else:
            raw_runs = slots.get("runs")
            base_runs = (
                list(raw_runs)
                if isinstance(raw_runs, list) and raw_runs
                else session_observer._fallback_runs(slots)
            )
            tasks = session_observer._synthesize_tasks(
                slots, session_observer._normalize_runs(base_runs)
            )
        doing_cnt = sum(
            1
            for t in tasks
            if isinstance(t, dict) and t.get("status") == session_observer.TASK_STATUS_DOING
        )
        waiting_cnt = sum(
            1
            for t in tasks
            if isinstance(t, dict) and t.get("status") == session_observer.TASK_STATUS_WAITING
        )
        done_cnt = sum(
            1
            for t in tasks
            if isinstance(t, dict) and t.get("status") == session_observer.TASK_STATUS_DONE
        )
        # #9 / PM-RELEASE-20261130-WAITING-DECISION-TRUTH-2:
        # 切断 observer-slots.json 越权覆写 need_decision；唯一真源收敛为主会话末尾真实未答交互卡
        need_dec = False
        all_done = bool(tasks) and doing_cnt == 0 and waiting_cnt == 0 and done_cnt > 0
        result = (need_dec, all_done)
        _lru_cache_set(_OBSERVER_DECISION_CACHE, cache_key, (key, result))
        return result
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取观察者槽位状态失败（session=%s）：%s", session_id, exc)
        return False, False


_DEFAULT_OBSERVER_SLOTS_STATE = _observer_slots_state


def _has_trailing_unanswered_card(session_id: str, last_active_at: int) -> bool:
    """检查会话末轮是否存在尚未被人类回答的交互决策卡（带 last_active_at 缓存）。"""
    cached = _lru_cache_get(_TRAILING_CARD_CACHE, session_id)
    if cached is not None and cached[0] == last_active_at:
        return cached[1]
    verdict = False
    try:
        from frago.server.services import session_observer

        recs = record_reader.read_records(
            session_id, limit=DECISION_TAIL_SCAN_LIMIT, tail=True
        )
        verdict = session_observer.records_have_trailing_unanswered_card(recs)
    except Exception as exc:  # noqa: BLE001
        logger.warning("探测会话末轮未答交互卡失败（session=%s）：%s", session_id, exc)
        verdict = False
    _lru_cache_set(_TRAILING_CARD_CACHE, session_id, (last_active_at, verdict))
    return verdict


def _session_needs_decision(
    card: Any,
    *,
    status: str,
    is_alive: bool,
    has_running_worker: bool,
    callback_queued: bool,
    now_ms: int,
    slots_need_decision: bool | None = None,
    origin: str | None = None,
    is_local_ops: bool = False,
) -> bool:
    """判定会话此刻是否真正存在等待人类拍板的未决事项。

    真源唯一收敛（对齐 ``src/frago/ontology/frago.json`` 与 ``_reconcile_sessions_core``）：
    1. Tier 1（``status == "running"`` 或在跑子任务）严格压制 Tier 2（待拍板）；
    2. 仅以主会话末尾真实未作答交互卡为准，且 Tier 2（待拍板）严格高于 Tier 3
       （异步回调排队），``callback_queued=True`` 不得压制真实未答决策卡；
    3. ``slots_need_decision`` 与 ``callback_queued`` 参数保留用于函数签名兼容。
    """
    _ = (slots_need_decision, callback_queued)
    resolved_origin = origin if origin is not None else getattr(card, "origin", "human")
    norm_status = str(status or "").strip().lower()
    if (
        norm_status in {"running", "error"}
        or has_running_worker
        or resolved_origin in {"worker", "schedule"}
        or is_local_ops
    ):
        return False
    if is_alive or (now_ms - int(getattr(card, "last_active_at", 0) or 0)) <= _RECENT_DECISION_WINDOW_MS:
        return _has_trailing_unanswered_card(
            card.session_id, int(getattr(card, "last_active_at", 0) or 0)
        )
    return False


class _WorkbenchLiveness(Mapping[str, bool]):
    """实时存活视图：tmux 在开或 CoreAgent 正忙即 True，其余明确为 False（避免落回 90 秒窗）。"""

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


def _parse_include_ids(raw: str | None) -> frozenset[str]:
    if not raw:
        return frozenset()
    ids = [part.strip() for part in raw.split(",") if part.strip()]
    return frozenset(ids[:200])


def _expand_window_family_sids(
    seed_sids: set[str],
    parent_by_sid: dict[str, str | None],
) -> set[str]:
    """把种子会话集合扩展为其所属完整父子上下文组（主会话 + 分支 + worker）。"""
    if not seed_sids:
        return set()
    kids_of: dict[str, list[str]] = {}
    for sid, parent in parent_by_sid.items():
        if not parent or parent == sid or parent not in parent_by_sid:
            continue
        kids_of.setdefault(parent, []).append(sid)

    def _find_root(sid: str) -> str:
        cur = sid
        seen = {cur}
        while True:
            nxt = parent_by_sid.get(cur)
            if not nxt or nxt not in parent_by_sid or nxt in seen:
                return cur
            seen.add(nxt)
            cur = nxt

    out: set[str] = set()
    visited_roots: set[str] = set()
    for sid in seed_sids:
        out.add(sid)
        if sid not in parent_by_sid:
            continue
        root = _find_root(sid)
        if root in visited_roots:
            continue
        visited_roots.add(root)
        stack = [root]
        while stack:
            cur = stack.pop()
            if cur in out and cur != root:
                continue
            out.add(cur)
            for child in kids_of.get(cur, ()):
                if child not in out:
                    stack.append(child)
    return out


@router.get("/workbench/sessions")
async def list_workbench_sessions(
    response: Response = None,  # type: ignore[assignment]
    window_hours: float | None = Query(default=None, gt=0, le=24 * 3650),
    include_ids: str | None = Query(default=None),
) -> list[dict[str, Any]]:
    """两家的会话合并成一份清单，按最后活动时刻倒序。

    支持可选的 ``window_hours``（例如 ``24``）与 ``include_ids``（逗号分隔会话编号）：
    传入窗口时仅对窗口内、运行中/存活、含未决异步回调或显式指定的会话及其父子家族
    执行昂贵的逐场观察者槽位检查与序列化，并在 ``X-Frago-Total-Sessions`` 响应头返回
    本机累计会话总数；不传参数时保持全量返回，兼容时间轴与既有调用方。
    """
    effective_window = window_hours if isinstance(window_hours, (int, float)) else None
    parsed_include_ids = _parse_include_ids(include_ids if isinstance(include_ids, str) else None)
    rows, total_count = await _collect_workbench_session_rows_coalesced(
        window_hours=effective_window,
        include_ids=parsed_include_ids or None,
    )
    if response is not None:
        response.headers["X-Frago-Total-Sessions"] = str(total_count)
        with contextlib.suppress(Exception):
            from frago.server.services.sync_service import SyncService

            stalled_cnt = sum(
                1 for r in rows if isinstance(r, dict) and r.get("liveness_tier") == "suspect_stalled"
            )
            health = SyncService.get_instance().get_index_health_snapshot(
                stalled_total_count=stalled_cnt
            )
            response.headers["X-Frago-Index-Health-Status"] = str(health.get("status") or "healthy")
            lag_val = health.get("lag_seconds")
            response.headers["X-Frago-Index-Lag-Sec"] = str(int(lag_val)) if lag_val is not None else "0"
    return rows


class WorkbenchIndexSyncRequest(BaseModel):
    """POST /api/workbench/index/sync 请求体（Contract 2）。"""

    mode: Literal["incremental", "full"] = "incremental"


@router.get("/workbench/index-health")
async def get_workbench_index_health() -> dict[str, Any]:
    """Contract 2 (`SessionIndexHealthProjection`) 只读索引同步健康快照。"""
    from frago.server.services.sync_service import SyncService

    return await asyncio.to_thread(SyncService.get_instance().get_index_health_snapshot)


@router.post("/workbench/index/sync")
async def trigger_workbench_index_sync(
    request: WorkbenchIndexSyncRequest | None = None,
) -> dict[str, Any]:
    """Contract 2 单飞增量/全量索引重同步，完成后广播 DATA_SESSION_INDEX_HEALTH_UPDATED。"""
    from frago.server.services.sync_service import SyncService
    from frago.server.websocket import broadcast_session_index_health_updated

    req = request or WorkbenchIndexSyncRequest()
    health = await asyncio.to_thread(
        SyncService.get_instance().trigger_sync,
        mode=req.mode,
    )
    await broadcast_session_index_health_updated(health)
    return health


async def collect_workbench_session_rows(
    *,
    filter_employee_id: str | None = None,
    window_hours: float | None = None,
    include_ids: set[str] | frozenset[str] | None = None,
) -> list[dict[str, Any]]:
    """复用工作台同源状态机与四级血缘判定，构建会话行；可选按 `employee_id` 或时间窗口裁剪。"""
    rows, _total = await _collect_workbench_session_rows_coalesced(
        filter_employee_id=filter_employee_id,
        window_hours=window_hours,
        include_ids=frozenset(include_ids) if include_ids else None,
    )
    return rows


def _session_rows_cache_enabled() -> bool:
    return not (os.environ.get("PYTEST_CURRENT_TEST") and not _ALLOW_SESSION_ROWS_CACHE_IN_TESTS)


def _session_rows_cache_get(
    key: tuple[Any, ...],
) -> tuple[float, list[dict[str, Any]], int] | None:
    with _ROUTE_CACHE_LOCK:
        entry = _SESSION_ROWS_CACHE.get(key)
        if entry is not None:
            _SESSION_ROWS_CACHE.move_to_end(key)
        return entry


def _session_rows_cache_set(
    key: tuple[Any, ...], rows: list[dict[str, Any]], total_count: int
) -> None:
    with _ROUTE_CACHE_LOCK:
        _SESSION_ROWS_CACHE[key] = (time.monotonic(), rows, total_count)
        _SESSION_ROWS_CACHE.move_to_end(key)
        while len(_SESSION_ROWS_CACHE) > _SESSION_ROWS_CACHE_MAX:
            _SESSION_ROWS_CACHE.popitem(last=False)


def _apply_session_title_patches_locked(
    rows: list[dict[str, Any]], *, min_gen: int = 0
) -> list[dict[str, Any]]:
    """在持有 ``_ROUTE_CACHE_LOCK`` 时，将代次晚于 ``min_gen`` 的标题写入补丁覆盖到快照行上。"""
    if not _SESSION_TITLE_PATCHES or not rows:
        return rows
    applicable = {
        sid: title
        for sid, (gen, title) in _SESSION_TITLE_PATCHES.items()
        if gen > min_gen
    }
    if not applicable:
        return rows
    patched: list[dict[str, Any]] | None = None
    for idx, row in enumerate(rows):
        sid = row.get("session_id") if isinstance(row, dict) else None
        new_title = applicable.get(sid) if isinstance(sid, str) else None
        if new_title is None:
            if patched is not None:
                patched.append(row)
            continue
        if row.get("title") == new_title and row.get("custom_title") == new_title:
            if patched is not None:
                patched.append(row)
            continue
        if patched is None:
            patched = list(rows[:idx])
        updated_row = dict(row)
        if not updated_row.get("raw_title") and updated_row.get("title"):
            updated_row["raw_title"] = updated_row["title"]
        updated_row["custom_title"] = new_title
        updated_row["title"] = new_title
        patched.append(updated_row)
    return patched if patched is not None else rows


def _patch_session_title_in_cache(session_id: str, title: str) -> None:
    """标题落盘后立即原地同步所有列表快照缓存，并登记递增代次阻断在途旧任务反写。"""
    global _SESSION_TITLE_PATCH_GEN
    sid = (session_id or "").strip()
    if not sid or not title:
        return
    with _ROUTE_CACHE_LOCK:
        _SESSION_TITLE_PATCH_GEN += 1
        gen = _SESSION_TITLE_PATCH_GEN
        _SESSION_TITLE_PATCHES[sid] = (gen, title)
        if len(_SESSION_TITLE_PATCHES) > _SESSION_TITLE_PATCHES_MAX:
            oldest_sid = min(_SESSION_TITLE_PATCHES, key=lambda k: _SESSION_TITLE_PATCHES[k][0])
            _SESSION_TITLE_PATCHES.pop(oldest_sid, None)
        for key, (ts, rows, total_count) in list(_SESSION_ROWS_CACHE.items()):
            patched_rows = _apply_session_title_patches_locked(rows, min_gen=gen - 1)
            if patched_rows is not rows:
                _SESSION_ROWS_CACHE[key] = (ts, patched_rows, total_count)


def _apply_session_runtime_patches_locked(
    rows: list[dict[str, Any]], *, min_gen: int = 0
) -> list[dict[str, Any]]:
    """在持有 ``_ROUTE_CACHE_LOCK`` 时，将代次晚于 ``min_gen`` 的运行态与待确认补丁覆盖到快照行上。"""
    if not _SESSION_RUNTIME_PATCHES or not rows:
        return rows
    applicable = {
        sid: patch
        for sid, (gen, patch) in _SESSION_RUNTIME_PATCHES.items()
        if gen > min_gen
    }
    if not applicable:
        return rows
    patched: list[dict[str, Any]] | None = None
    for idx, row in enumerate(rows):
        sid = row.get("session_id") if isinstance(row, dict) else None
        patch = applicable.get(sid) if isinstance(sid, str) else None
        if not patch:
            if patched is not None:
                patched.append(row)
            continue
        changed = False
        for field_name, field_val in patch.items():
            if row.get(field_name) != field_val:
                changed = True
                break
        if not changed:
            if patched is not None:
                patched.append(row)
            continue
        if patched is None:
            patched = list(rows[:idx])
        updated_row = dict(row)
        updated_row.update(patch)
        patched.append(updated_row)
    return patched if patched is not None else rows


def patch_session_runtime_in_cache(
    session_id: str,
    *,
    need_decision: bool | None = None,
    status: str | None = None,
    running: bool | None = None,
) -> dict[str, Any] | None:
    """会话发信、回复落盘或新卡产生时立即原地覆写全部列表快照缓存行，并登记递增代次阻断在途慢任务回写旧快照。"""
    global _SESSION_RUNTIME_PATCH_GEN
    sid = (session_id or "").strip()
    if not sid:
        return None
    patch: dict[str, Any] = {}
    eff_status = str(status).strip().lower() if status is not None and str(status).strip() else None
    if running is True and eff_status is None:
        eff_status = "running"
    elif running is False and eff_status is None:
        eff_status = "done"

    if eff_status is not None:
        patch["status"] = eff_status
        if eff_status == "running":
            patch["lifecycle_state"] = "running"
            patch["alive"] = True
        elif eff_status == "done":
            patch["lifecycle_state"] = "completed"
        elif eff_status == "error":
            patch["lifecycle_state"] = "error"

    # 本体 Tier-1 压制：running 态严格压制 need_decision
    if eff_status == "running" or running is True:
        patch["need_decision"] = False
    elif need_decision is not None:
        patch["need_decision"] = bool(need_decision)

    if not patch:
        return None

    with _ROUTE_CACHE_LOCK:
        _SESSION_RUNTIME_PATCH_GEN += 1
        gen = _SESSION_RUNTIME_PATCH_GEN
        prev = _SESSION_RUNTIME_PATCHES.get(sid)
        merged_patch = dict(prev[1]) if prev is not None else {}
        merged_patch.update(patch)
        if merged_patch.get("status") == "running":
            merged_patch["need_decision"] = False
        _SESSION_RUNTIME_PATCHES[sid] = (gen, merged_patch)
        if len(_SESSION_RUNTIME_PATCHES) > _SESSION_RUNTIME_PATCHES_MAX:
            oldest_sid = min(
                _SESSION_RUNTIME_PATCHES,
                key=lambda k: _SESSION_RUNTIME_PATCHES[k][0],
            )
            _SESSION_RUNTIME_PATCHES.pop(oldest_sid, None)
        for key, (ts, rows, total_count) in list(_SESSION_ROWS_CACHE.items()):
            patched_rows = _apply_session_runtime_patches_locked(rows, min_gen=gen - 1)
            if patched_rows is not rows:
                _SESSION_ROWS_CACHE[key] = (ts, patched_rows, total_count)
    return dict(merged_patch)


def reset_session_rows_patch_state() -> None:
    """测试辅助：清空会话列表标题/运行态原地补丁与快照缓存。"""
    global _SESSION_TITLE_PATCH_GEN, _SESSION_RUNTIME_PATCH_GEN
    with _ROUTE_CACHE_LOCK:
        _SESSION_TITLE_PATCH_GEN = 0
        _SESSION_TITLE_PATCHES.clear()
        _SESSION_RUNTIME_PATCH_GEN = 0
        _SESSION_RUNTIME_PATCHES.clear()
        _SESSION_ROWS_CACHE.clear()
        _TRAILING_CARD_CACHE.clear()


def _start_session_rows_task(
    key: tuple[Any, ...],
    *,
    filter_employee_id: str | None,
    window_hours: float | None,
    include_ids: frozenset[str] | None,
) -> asyncio.Task[tuple[list[dict[str, Any]], int]]:
    existing = _SESSION_ROWS_INFLIGHT.get(key)
    if existing is not None and not existing.done():
        return existing

    async def _runner() -> tuple[list[dict[str, Any]], int]:
        try:
            with _ROUTE_CACHE_LOCK:
                patch_gen_at_start = _SESSION_TITLE_PATCH_GEN
                runtime_gen_at_start = _SESSION_RUNTIME_PATCH_GEN
            rows, total_count = await _collect_workbench_session_rows_impl(
                filter_employee_id=filter_employee_id,
                window_hours=window_hours,
                include_ids=include_ids,
            )
            with _ROUTE_CACHE_LOCK:
                if patch_gen_at_start < _SESSION_TITLE_PATCH_GEN:
                    rows = _apply_session_title_patches_locked(
                        rows, min_gen=patch_gen_at_start
                    )
                if runtime_gen_at_start < _SESSION_RUNTIME_PATCH_GEN:
                    rows = _apply_session_runtime_patches_locked(
                        rows, min_gen=runtime_gen_at_start
                    )
                if _session_rows_cache_enabled():
                    _SESSION_ROWS_CACHE[key] = (time.monotonic(), rows, total_count)
                    _SESSION_ROWS_CACHE.move_to_end(key)
                    while len(_SESSION_ROWS_CACHE) > _SESSION_ROWS_CACHE_MAX:
                        _SESSION_ROWS_CACHE.popitem(last=False)
            return rows, total_count
        finally:
            if _SESSION_ROWS_INFLIGHT.get(key) is task:
                _SESSION_ROWS_INFLIGHT.pop(key, None)

    task = asyncio.create_task(_runner())
    _SESSION_ROWS_INFLIGHT[key] = task
    return task


async def _collect_workbench_session_rows_coalesced(
    *,
    filter_employee_id: str | None = None,
    window_hours: float | None = None,
    include_ids: frozenset[str] | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """永不阻塞 SWR 快照缓存 + 基础快照复用 + 并发单飞合并。

    - 带 ``include_ids`` 的窗口请求若目标编号已全部包含在基础窗口快照中，直接复用基础快照，
      避免每次打开不同会话 URL 刷新时穿透缓存触发全量冷扫；
    - 新鲜期（10s）内直接秒返；超过新鲜期但已有旧快照时，先毫秒级返回旧快照并后台异步刷新，
      不再让浏览器同步干等冷计算。
    """
    norm_include = include_ids or frozenset()
    key = (filter_employee_id, window_hours, norm_include)
    if _session_rows_cache_enabled():
        cached = _session_rows_cache_get(key)
        refresh_key = key
        refresh_include: frozenset[str] | None = norm_include or None
        if cached is None and window_hours is not None and norm_include:
            base_key = (filter_employee_id, window_hours, frozenset())
            base_cached = _session_rows_cache_get(base_key)
            if base_cached is not None:
                base_sids = {
                    row.get("session_id")
                    for row in base_cached[1]
                    if isinstance(row, dict)
                }
                if norm_include.issubset(base_sids):
                    cached = base_cached
                    refresh_key = base_key
                    refresh_include = None
        if cached is not None:
            age_s = time.monotonic() - cached[0]
            if age_s <= _SESSION_ROWS_FRESH_TTL_S:
                return cached[1], cached[2]
            if age_s <= _SESSION_ROWS_STALE_TTL_S or cached[0] == 0.0:
                bg_task = _start_session_rows_task(
                    refresh_key,
                    filter_employee_id=filter_employee_id,
                    window_hours=window_hours,
                    include_ids=refresh_include,
                )
                # 防止后台刷新任务未消费异常触发 asyncio 警告
                bg_task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
                return cached[1], cached[2]

    task = _start_session_rows_task(
        key,
        filter_employee_id=filter_employee_id,
        window_hours=window_hours,
        include_ids=include_ids,
    )
    return await asyncio.shield(task)


async def _finalize_workbench_rows(
    *,
    cards: list[Any],
    open_names: set[str],
    core_alive: Mapping[str, bool],
    liveness: _WorkbenchLiveness,
    probes: Any,
    onto_svc: Any,
    onto_by_sid: Mapping[str, Any],
    local_ops_ids: set[str],
    employee_posts: list[Any],
    filter_employee_id: str | None,
    window_hours: float | None,
    include_ids: frozenset[str] | None,
    dispatch_jobs: Sequence[Any] | None = None,
    custom_titles: Mapping[str, str] | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """与工作台共用的会话状态收敛、四级血缘归属与行序列化主流程。"""
    from frago.agent_driver.tmux_session import tmux_name_for
    from frago.session.service import (
        can_write_ontology_store,
        evaluate_session_liveness_and_state,
    )

    now_s = time.time()
    now_ms = int(now_s * 1000)
    cutoff_ms = (
        int(now_ms - window_hours * 3600.0 * 1000.0) if window_hours is not None else None
    )
    posts_by_id = {post.member_post_id: post for post in employee_posts}
    active_employee_by_sid: dict[str, str] = {
        sid: post.member_post_id
        for post in employee_posts
        for sid in post.active_session_ids
        if sid
    }
    resolved_dispatch_jobs: Sequence[Any]
    if dispatch_jobs is not None:
        resolved_dispatch_jobs = dispatch_jobs
    else:
        try:
            from frago.session.async_dispatch import list_dispatch_jobs

            resolved_dispatch_jobs = await asyncio.to_thread(
                list_dispatch_jobs, active_only=False
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("加载异步派发单列表失败，按空列表继续构建工作台清单：%s", exc)
            resolved_dispatch_jobs = ()

    emp_job_by_target: dict[str, Any] = {}
    for _j in resolved_dispatch_jobs or ():
        if getattr(_j, "kind", None) != "employee":
            continue
        _tid = (getattr(_j, "target_session_id", None) or "").strip()
        if not _tid:
            continue
        _prev = emp_job_by_target.get(_tid)
        if _prev is None or (
            str(getattr(_j, "updated_at", "") or getattr(_j, "created_at", ""))
            >= str(getattr(_prev, "updated_at", "") or getattr(_prev, "created_at", ""))
        ):
            emp_job_by_target[_tid] = _j

    def _evaluate_cards() -> tuple[
        int,
        dict[str, str],
        dict[str, str | None],
        dict[str, str],
        dict[str, str | None],
        list[tuple[Any, str, bool, str, bool, str, bool, str | None]],
        set[str],
        set[str],
        dict[str, int],
        list[tuple[Any, ...]],
        dict[str, str],
        set[str] | None,
    ]:
        direct_emp: dict[str, str] = {}
        parent_map: dict[str, str | None] = {}
        origin_map: dict[str, str] = {}
        rel_kind_map: dict[str, str | None] = {}
        dispatch_parent_heals: dict[str, str] = {}
        reply_ms: dict[str, int] = {}
        unique_cards: list[Any] = []
        seen_card_sids: set[str] = set()
        prelim_active_targets: set[str] = set()
        prelim_worker_parents: set[str] = set()

        for card in cards:
            sid = card.session_id
            if not sid or sid in seen_card_sids:
                continue
            seen_card_sids.add(sid)
            unique_cards.append(card)
            onto_rec = onto_by_sid.get(sid)
            onto_parent_sid = (
                getattr(onto_rec, "parent_session_id", None) if onto_rec is not None else None
            )
            onto_rel_kind = (
                getattr(onto_rec, "relation_kind", None) if onto_rec is not None else None
            )
            parent_map[sid] = card.parent_session_id or onto_parent_sid
            card_origin = str(getattr(card, "origin", "human") or "human")
            card_rel = getattr(card, "relation", None)
            card_rel_kind = (
                card_rel.get("kind")
                if isinstance(card_rel, dict)
                else getattr(card_rel, "kind", None)
            )
            if not card_rel_kind and onto_rec is not None:
                if onto_rel_kind:
                    card_rel_kind = onto_rel_kind
                elif int(getattr(onto_rec, "clone_depth", 0) or 0) >= 1:
                    card_rel_kind = "clone"
            if card_rel_kind == "clone" and card_origin == "worker":
                card_origin = "human"
            origin_map[sid] = card_origin
            rel_kind_map[sid] = str(card_rel_kind) if card_rel_kind else None
            if (
                card_origin == "worker"
                and card.parent_session_id
                and card_rel_kind in (None, "dispatch")
                and onto_rec is not None
                and onto_rel_kind in (None, "dispatch")
                and onto_parent_sid != card.parent_session_id
            ):
                dispatch_parent_heals[sid] = card.parent_session_id
            emp_job = emp_job_by_target.get(sid)
            dispatched_emp_id = (
                (getattr(emp_job, "employee_id", None) or "").strip() or None
                if emp_job is not None
                else None
            )
            emp_id = (
                dispatched_emp_id
                or card.employee_id
                or (onto_rec.employee_id if onto_rec is not None else None)
                or active_employee_by_sid.get(sid)
            )
            if emp_id:
                direct_emp[sid] = emp_id
            reply_ts = getattr(card, "last_reply_at", None)
            if isinstance(reply_ts, int) and reply_ts > 0:
                reply_ms[sid] = reply_ts
            if card.status == "running" or tmux_name_for(sid) in open_names or sid in core_alive:
                prelim_active_targets.add(sid)
                if getattr(card, "origin", "human") == "worker" and card.parent_session_id:
                    prelim_worker_parents.add(card.parent_session_id)

        early_keep_sids: set[str] | None = None
        if cutoff_ms is not None:
            seed_sids: set[str] = set(include_ids or ())
            with contextlib.suppress(Exception):
                seed_sids.update(workbench_pins.list_pins())
            with contextlib.suppress(Exception):
                today_snap = workbench_today.snapshot()
                today_picked = today_snap.get("picked") if isinstance(today_snap, dict) else None
                if isinstance(today_picked, list):
                    seed_sids.update(s for s in today_picked if isinstance(s, str) and s)
            prelim_running_callers, prelim_cb_callers = _dispatch_states_by_caller(
                active_target_ids=prelim_active_targets,
                caller_last_reply_ms=reply_ms,
                now_ms=now_ms,
                jobs=resolved_dispatch_jobs,
            )
            seed_sids.update(prelim_worker_parents)
            seed_sids.update(prelim_running_callers)
            seed_sids.update(prelim_cb_callers)
            for job in resolved_dispatch_jobs or ():
                if (job.status or "").strip().lower() == "delivering":
                    cid = (job.caller_session_id or "").strip()
                    if cid:
                        seed_sids.add(cid)
            for card in unique_cards:
                sid = card.session_id
                if (
                    sid in seed_sids
                    or sid in prelim_active_targets
                    or liveness[sid]
                ):
                    seed_sids.add(sid)
                    continue
                reply_ts = getattr(card, "last_reply_at", None)
                if isinstance(reply_ts, int | float) and reply_ts >= cutoff_ms:
                    seed_sids.add(sid)
                    continue
                if reply_ts is None and (getattr(card, "created_at", 0) or 0) >= cutoff_ms:
                    seed_sids.add(sid)
            early_keep_sids = _expand_window_family_sids(seed_sids, parent_map)

        states: list[tuple[Any, str, bool, str, bool, str, str | None, bool, str | None]] = []
        worker_parents: set[str] = set()
        target_ids: set[str] = set()
        heals: list[tuple[Any, ...]] = []
        for card in unique_cards:
            sid = card.session_id
            if early_keep_sids is not None and sid not in early_keep_sids:
                continue
            onto_rec = onto_by_sid.get(sid)
            name = tmux_name_for(sid)
            alive = name in open_names
            reply_ts = getattr(card, "last_reply_at", None)
            last_reply_s = (
                (reply_ts / 1000.0) if isinstance(reply_ts, int | float) and reply_ts > 0 else None
            )
            has_unanswered_card: bool | None = None
            if onto_rec is not None and (
                str(getattr(onto_rec, "lifecycle_state", "") or "").strip().lower()
                == "awaiting_input"
            ):
                onto_wr = str(getattr(onto_rec, "waiting_reason", "") or "").strip().lower()
                if onto_wr in ("", "end_turn"):
                    with contextlib.suppress(Exception):
                        from frago.server.services import workbench_queue

                        try:
                            recs = record_reader.read_records(
                                card.session_id, tail=True, limit=200
                            )
                        except TypeError:
                            recs = record_reader.read_records(card.session_id)
                        has_unanswered_card = (
                            workbench_queue.has_interactive_card_in_tail_turns(recs)
                            if recs
                            else False
                        )
            ev = evaluate_session_liveness_and_state(
                session_id=sid,
                onto_rec=onto_rec,
                card_status=card.status,
                last_kind=getattr(card, "last_kind", None),
                last_active_s=float(getattr(card, "last_active_at", 0) or 0) / 1000.0,
                last_reply_s=last_reply_s,
                digest_stuck=getattr(card, "digest_stuck", None),
                in_tmux=alive,
                liveness_flag=liveness[sid],
                core_alive=core_alive,
                probes=probes,
                now_s=now_s,
                collapse_unmanaged_dead=True,
                has_unanswered_card=has_unanswered_card,
            )
            status = ev.ui_status
            lifecycle_state = ev.lifecycle_state
            is_alive = _still_alive(sid, in_tmux=alive, core_alive=core_alive) or (
                ev.actively_running
            )
            if ev.heal_target is not None:
                heals.append(
                    (sid, ev.heal_target, ev.heal_summary, ev.heal_waiting_reason)
                )
            if status == "running" or (card.family == "coreagent" and is_alive):
                target_ids.add(sid)
            if (
                getattr(card, "origin", "human") == "worker"
                and card.parent_session_id
                and status == "running"
            ):
                worker_parents.add(card.parent_session_id)
            abort_reason = (
                ev.heal_summary
                or (getattr(onto_rec, "summary", None) if onto_rec is not None else None)
                or getattr(card, "digest_stuck", None)
            ) if lifecycle_state == "error" else None
            resolved_lc_str = str(lifecycle_state or "completed")
            if resolved_lc_str == "awaiting_input":
                raw_wr = ev.heal_waiting_reason or (
                    getattr(onto_rec, "waiting_reason", None) if onto_rec is not None else None
                )
                waiting_reason = str(raw_wr).strip() or None if raw_wr else None
            else:
                waiting_reason = None
            states.append(
                (
                    card,
                    name,
                    alive,
                    status,
                    is_alive,
                    resolved_lc_str,
                    waiting_reason,
                    bool(ev.tool_aborted),
                    str(abort_reason).strip() or None if abort_reason else None,
                )
            )
        return (
            len(unique_cards),
            direct_emp,
            parent_map,
            origin_map,
            rel_kind_map,
            states,
            worker_parents,
            target_ids,
            reply_ms,
            heals,
            dispatch_parent_heals,
            early_keep_sids,
        )

    (
        total_count,
        direct_employee_by_sid,
        parent_by_sid,
        card_origin_by_sid,
        card_rel_kind_by_sid,
        computed_states,
        running_worker_parents,
        active_target_ids,
        caller_last_reply_ms,
        pending_onto_heals,
        pending_dispatch_parent_heals,
        early_keep_sids,
    ) = await asyncio.to_thread(_evaluate_cards)
    if pending_onto_heals and can_write_ontology_store(onto_svc):
        try:
            await asyncio.to_thread(onto_svc.store.batch_reconcile_states, pending_onto_heals)
        except Exception as exc:  # noqa: BLE001
            logger.warning("批量收敛会话本体状态失败（count=%d）：%s", len(pending_onto_heals), exc)
    if pending_dispatch_parent_heals and can_write_ontology_store(onto_svc):
        try:
            await asyncio.to_thread(
                onto_svc.store.reconcile_dispatch_parents, pending_dispatch_parent_heals
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "批量回写派发父子关系失败（count=%d）：%s",
                len(pending_dispatch_parent_heals),
                exc,
            )

    def _resolve_host_session_id(card: Any) -> str | None:
        """沿父子链向上穿透平铺 worker，返回该会话的权威非平铺宿主会话 ID。

        供前端在中间平铺 worker 滑出 24h 时间窗或尚未入列时，仍能把多跳子 worker 挂回
        真实主干/分支/交接/定时宿主，避免误落孤儿分组。
        """
        cur = getattr(card, "parent_session_id", None)
        visited: set[str] = {card.session_id}
        for _ in range(32):
            if not cur or cur in visited:
                return None
            visited.add(cur)
            if cur in card_origin_by_sid:
                origin = card_origin_by_sid.get(cur, "human")
                rel_kind = card_rel_kind_by_sid.get(cur)
                next_parent = parent_by_sid.get(cur)
            else:
                onto_parent = onto_by_sid.get(cur)
                if onto_parent is None:
                    return None
                origin = (
                    "worker"
                    if getattr(onto_parent, "is_worker", False)
                    else str(getattr(onto_parent, "origin", None) or "human")
                )
                rel_kind = getattr(onto_parent, "relation_kind", None)
                next_parent = getattr(onto_parent, "parent_session_id", None)
            is_flat_worker = origin == "worker" and rel_kind not in ("branch", "handoff", "clone")
            if not is_flat_worker:
                return cur
            cur = next_parent
        return None

    def _resolve_employee_id(card: Any) -> str | None:
        sid = card.session_id
        direct = direct_employee_by_sid.get(sid)
        if direct:
            return direct
        onto_rec = onto_by_sid.get(sid)
        is_clone = (
            card_rel_kind_by_sid.get(sid) == "clone"
            or (
                onto_rec is not None
                and (
                    getattr(onto_rec, "relation_kind", None) == "clone"
                    or int(getattr(onto_rec, "clone_depth", 0) or 0) >= 1
                )
            )
        )
        if getattr(card, "origin", "human") == "worker" and not is_clone:
            return None
        cur = (
            getattr(card, "parent_session_id", None)
            or parent_by_sid.get(sid)
            or (getattr(onto_rec, "parent_session_id", None) if onto_rec is not None else None)
        )
        visited: set[str] = {sid}
        for _ in range(8):
            if not cur or cur in visited:
                break
            visited.add(cur)
            found = direct_employee_by_sid.get(cur)
            if found:
                return found
            onto_parent = onto_by_sid.get(cur)
            if onto_parent is not None and getattr(onto_parent, "employee_id", None):
                return onto_parent.employee_id
            cur = parent_by_sid.get(cur) or (
                getattr(onto_parent, "parent_session_id", None) if onto_parent is not None else None
            )
        return None

    def _build_rows() -> list[dict[str, Any]]:
        from frago.ontology.projectors import project_channel_session_workbench_fields
        from frago.ontology.runtime import (
            classify_employee_work_source,
            format_employee_work_source_label,
            resolve_channel_display_label,
        )

        # Single batch read of channel conversation & generation tables (zero N+1, read-only).
        chan_gen_by_sid: dict[str, dict[str, Any]] = {}
        chan_conv_by_active_sid: dict[str, dict[str, Any]] = {}
        list_gens_fn = getattr(onto_svc, "list_channel_generation_rows_by_session", None)
        if callable(list_gens_fn):
            with contextlib.suppress(Exception):
                raw_gens = list_gens_fn()
                if isinstance(raw_gens, Mapping):
                    chan_gen_by_sid = dict(raw_gens)
        list_convs_fn = getattr(onto_svc, "list_channel_conversations", None)
        if callable(list_convs_fn):
            with contextlib.suppress(Exception):
                for conv_item in list_convs_fn() or ():
                    if not isinstance(conv_item, Mapping):
                        continue
                    asid = str(conv_item.get("active_session_id") or "").strip()
                    if asid and asid not in chan_conv_by_active_sid:
                        chan_conv_by_active_sid[asid] = dict(conv_item)

        shared_jobs = resolved_dispatch_jobs
        running_callers, callback_callers = _dispatch_states_by_caller(
            active_target_ids=active_target_ids,
            caller_last_reply_ms=caller_last_reply_ms,
            now_ms=now_ms,
            jobs=shared_jobs,
        )
        callback_inbox_map = _callback_inbox_summaries_by_caller(jobs=shared_jobs)
        from frago.session import async_dispatch as _ad_rows

        # running_dispatch_count 严格只统计仍在执行的活跃派发（pending / running 且经活性校验），
        # 严禁将已完工等待回调投递的 delivering / completed 单据计入，避免压制 Tier 2 待拍板与 Tier 3 回调排队。
        running_dispatches_by_caller: dict[str, int] = {}
        for j in shared_jobs or ():
            st = (getattr(j, "status", None) or "").strip().lower()
            if st not in ("pending", "running"):
                continue
            cid = (getattr(j, "caller_session_id", None) or "").strip()
            if not cid or cid not in running_callers:
                continue
            tid = (getattr(j, "target_session_id", None) or "").strip()
            if _is_dispatch_job_live_running(
                j, live_targets=active_target_ids, cur_ms=now_ms
            ) or (tid and tid in running_callers):
                running_dispatches_by_caller[cid] = running_dispatches_by_caller.get(cid, 0) + 1
        clone_job_by_target: dict[str, Any] = {}
        for j in shared_jobs or ():
            if getattr(j, "kind", None) == "clone":
                tid = (getattr(j, "target_session_id", None) or "").strip()
                if tid:
                    clone_job_by_target[tid] = j

        resolved_emp_by_sid: dict[str, str | None] = {
            card.session_id: _resolve_employee_id(card)
            for card, *_rest in computed_states
        }

        def _find_attributed_ancestor(sid: str) -> tuple[str | None, str | None]:
            """沿 parent_session_id 向上回溯最多 8 跳，寻找最近的归属员工祖先 `(emp_id, parent_sid)`。"""
            cur = parent_by_sid.get(sid)
            visited: set[str] = {sid}
            for _ in range(8):
                if not cur or cur in visited:
                    break
                visited.add(cur)
                anc_emp = resolved_emp_by_sid.get(cur) or direct_employee_by_sid.get(cur)
                if anc_emp:
                    return anc_emp, cur
                onto_parent = onto_by_sid.get(cur)
                if onto_parent is not None and getattr(onto_parent, "employee_id", None):
                    return str(onto_parent.employee_id).strip() or None, cur
                cur = parent_by_sid.get(cur) or (
                    getattr(onto_parent, "parent_session_id", None)
                    if onto_parent is not None
                    else None
                )
            return None, None

        running_plain_workers_by_parent: dict[str, set[str]] = {}
        running_collabs_by_parent: dict[str, set[str]] = {}
        attributed_worker_parents: set[str] = set()

        for (
            card,
            _name,
            _alive,
            st,
            _is_alive,
            lc_state,
            _waiting_reason,
            _tool_aborted,
            _abort_reason,
        ) in computed_states:
            if not (st == "running" or lc_state in ("running", "queued")):
                continue
            sid = card.session_id
            onto_rec_c = onto_by_sid.get(sid)
            rel_c = card_rel_kind_by_sid.get(sid)
            is_clone_c = (
                rel_c == "clone"
                or sid in clone_job_by_target
                or (
                    onto_rec_c is not None
                    and (
                        getattr(onto_rec_c, "relation_kind", None) == "clone"
                        or int(getattr(onto_rec_c, "clone_depth", 0) or 0) >= 1
                    )
                )
            )
            if is_clone_c:
                continue
            origin_c = str(getattr(card, "origin", "human") or "human")
            emp_c = resolved_emp_by_sid.get(sid)
            emp_job_c = emp_job_by_target.get(sid)
            direct_parent_c = parent_by_sid.get(sid) or (
                (getattr(emp_job_c, "caller_session_id", None) or "").strip() or None
                if emp_job_c is not None
                else None
            )
            if origin_c == "worker" and not emp_c:
                if direct_parent_c:
                    attributed_worker_parents.add(direct_parent_c)
                _anc_emp, anc_sid = _find_attributed_ancestor(sid)
                target_parent = anc_sid or direct_parent_c
                if target_parent:
                    attributed_worker_parents.add(target_parent)
                    running_plain_workers_by_parent.setdefault(target_parent, set()).add(sid)
            elif (origin_c == "worker" or emp_job_c is not None) and emp_c and direct_parent_c and direct_parent_c != sid:
                attributed_worker_parents.add(direct_parent_c)
                running_collabs_by_parent.setdefault(direct_parent_c, set()).add(sid)

        for job in shared_jobs or ():
            j_st = str(getattr(job, "status", "") or "").strip().lower()
            if j_st not in ("pending", "running"):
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
                _anc_emp, anc_sid = _find_attributed_ancestor(tid)
                running_plain_workers_by_parent.setdefault(anc_sid or cid, set()).add(tid)

        effective_running_parents = running_worker_parents | running_callers | attributed_worker_parents
        existing_observer_dirs = (
            _scan_existing_observer_dirs()
            if _observer_slots_state is _DEFAULT_OBSERVER_SLOTS_STATE and len(computed_states) > 20
            else None
        )

        keep_sids = early_keep_sids

        avatar_cache: dict[str, Any] = {}
        emp_base_dir = employees_dir()
        built: list[dict[str, Any]] = []
        for (
            card,
            name,
            alive,
            status,
            is_alive,
            lifecycle_state,
            waiting_reason,
            tool_aborted,
            abort_reason,
        ) in computed_states:
            if keep_sids is not None and card.session_id not in keep_sids:
                continue
            employee_id = resolved_emp_by_sid.get(card.session_id)
            if filter_employee_id is not None and employee_id != filter_employee_id:
                continue
            plain_workers = set(running_plain_workers_by_parent.get(card.session_id, ()))
            collab_workers = set(running_collabs_by_parent.get(card.session_id, ()))
            has_running_worker = (
                (card.session_id in effective_running_parents)
                or bool(plain_workers)
                or bool(collab_workers)
            )
            callback_queued = card.session_id in callback_callers
            onto_rec = onto_by_sid.get(card.session_id)
            clone_job = clone_job_by_target.get(card.session_id)
            is_local_ops = card.session_id in local_ops_ids
            effective_origin = getattr(card, "origin", "human")
            rel_kind = card_rel_kind_by_sid.get(card.session_id)
            onto_clone_depth = int(getattr(onto_rec, "clone_depth", 0) or 0) if onto_rec is not None else 0
            job_clone_depth = int(getattr(clone_job, "clone_depth", 0) or 0) if clone_job is not None else 0
            is_clone = (
                rel_kind == "clone"
                or onto_clone_depth >= 1
                or (onto_rec is not None and getattr(onto_rec, "relation_kind", None) == "clone")
                or clone_job is not None
            )
            effective_clone_depth = (
                max(1, onto_clone_depth, job_clone_depth) if is_clone else 0
            )
            onto_extra = getattr(onto_rec, "extra", None) if onto_rec is not None else None
            clone_label = (
                (str(onto_extra.get("label")).strip() if isinstance(onto_extra, dict) and onto_extra.get("label") else None)
                or (
                    str(getattr(clone_job, "clone_label", "") or "").strip() or None
                    if clone_job is not None
                    else None
                )
            )
            if is_clone and effective_origin == "worker":
                effective_origin = "human"
            onto_origin = (
                str(getattr(onto_rec, "origin", "") or "").strip().lower()
                if onto_rec is not None
                else ""
            )
            if onto_origin == "channel":
                effective_origin = "channel"
            elif effective_origin != "worker" and (
                onto_origin == "schedule"
                or (is_local_ops and effective_origin in {"human", "terminal", "web"})
            ):
                effective_origin = "schedule"
            elif effective_origin == "human" and onto_origin in {"web", "terminal"}:
                effective_origin = onto_origin

            # 无损活跃集剪枝：仅当 all_tasks_done 或 slots_need_decision 可能影响结果时才读盘校验；
            # 任何存在未决决策或活跃回调可能性的会话（含已停主进程）均完整保留读盘判定。
            needs_all_done_check = (has_running_worker or callback_queued) and status != "running"
            eligible_for_decision = (
                effective_origin not in {"worker", "schedule"}
                and not is_local_ops
                and status not in {"running", "error"}
                and (not has_running_worker or needs_all_done_check)
            )
            missing_observer_dir = (
                bool(existing_observer_dirs)
                and card.family in existing_observer_dirs
                and card.session_id not in existing_observer_dirs[card.family]
            )
            if not (needs_all_done_check or eligible_for_decision) or missing_observer_dir:
                slots_need_decision, all_tasks_done = False, False
            else:
                slots_need_decision, all_tasks_done = _observer_slots_state(
                    card.session_id, card.family
                )

            # 与右侧 Observer 进展账本强一致收敛：若总控表全为已办结且会话当前未在跑，强制清零残留的在跑/待回传状态
            if all_tasks_done and status != "running":
                has_running_worker = False
                callback_queued = False
                plain_workers.clear()
                collab_workers.clear()
            need_decision = _session_needs_decision(
                card,
                status=status,
                is_alive=is_alive,
                has_running_worker=has_running_worker,
                callback_queued=callback_queued,
                now_ms=now_ms,
                slots_need_decision=slots_need_decision,
                origin=effective_origin,
                is_local_ops=is_local_ops,
            )
            card_data = asdict(card)
            last_kind_val = card_data.pop("last_kind", None)
            matched_post = posts_by_id.get(employee_id) if employee_id else None
            employee_title = (
                matched_post.title if matched_post is not None else employee_id
            )
            employee_color = (
                matched_post.color
                if matched_post is not None
                else (default_employee_color(employee_id) if employee_id else None)
            )
            if employee_id:
                if employee_id not in avatar_cache:
                    avatar_cache[employee_id] = resolve_avatar_state(
                        employee_id,
                        matched_post.avatar if matched_post is not None else None,
                        employees_base_dir=emp_base_dir,
                    )
                employee_avatar = avatar_cache[employee_id]
            else:
                employee_avatar = None
            custom_title = (
                custom_titles.get(card.session_id)
                if custom_titles is not None
                else workbench_titles.get_title(card.session_id, family=card.family)
            )
            if is_clone:
                if not card_data.get("relation"):
                    card_data["relation"] = {
                        "kind": "clone",
                        "closed": bool(getattr(onto_rec, "relation_closed_at", None))
                        if onto_rec is not None
                        else False,
                    }
                if not card_data.get("parent_session_id"):
                    card_data["parent_session_id"] = (
                        parent_by_sid.get(card.session_id)
                        or (onto_rec.parent_session_id if onto_rec is not None else None)
                        or (getattr(clone_job, "caller_session_id", None) if clone_job is not None else None)
                    )
            emp_job = emp_job_by_target.get(card.session_id)
            extra_dict = onto_extra if isinstance(onto_extra, dict) else {}
            caller_employee_id: str | None = None
            caller_employee_title: str | None = None
            if not is_clone:
                if emp_job is not None:
                    caller_employee_id = (
                        (getattr(emp_job, "caller_employee_id", None) or "").strip() or None
                    )
                if not caller_employee_id and extra_dict.get("caller_employee_id"):
                    caller_employee_id = str(extra_dict.get("caller_employee_id")).strip() or None
                if not caller_employee_id and (
                    emp_job is not None
                    or (effective_origin == "worker" and employee_id is not None)
                ):
                    caller_sid = (
                        (getattr(emp_job, "caller_session_id", None) or "").strip()
                        if emp_job is not None
                        else ""
                    ) or (parent_by_sid.get(card.session_id) or "")
                    if caller_sid:
                        caller_onto = onto_by_sid.get(caller_sid)
                        caller_employee_id = (
                            resolved_emp_by_sid.get(caller_sid)
                            or direct_employee_by_sid.get(caller_sid)
                            or (caller_onto.employee_id if caller_onto is not None else None)
                            or active_employee_by_sid.get(caller_sid)
                        )
                if caller_employee_id:
                    caller_post = posts_by_id.get(caller_employee_id)
                    caller_employee_title = (
                        caller_post.title if caller_post is not None else caller_employee_id
                    )

            attributed_employee_id: str | None = None
            attributed_parent_session_id: str | None = None
            if effective_origin == "worker" and not employee_id and not is_clone:
                attributed_employee_id, attributed_parent_session_id = _find_attributed_ancestor(
                    card.session_id
                )

            work_source = classify_employee_work_source(
                origin=effective_origin,
                relation_kind=rel_kind,
                is_clone=is_clone,
                is_local_ops=is_local_ops,
                employee_id=employee_id,
                caller_employee_id=caller_employee_id,
                is_employee_dispatch=(emp_job is not None and not is_clone),
            )
            effective_row_title = custom_title if custom_title is not None else card.title
            channel_proj = project_channel_session_workbench_fields(
                is_channel_session=(work_source == "channel"),
                gen_row=chan_gen_by_sid.get(card.session_id),
                conv_row=chan_conv_by_active_sid.get(card.session_id),
                session_extra=extra_dict,
                relation_kind=rel_kind,
                relation_note=(
                    str(extra_dict.get("note"))
                    if extra_dict.get("note") is not None
                    else None
                ),
            )
            channel_label: str | None = (
                resolve_channel_display_label(
                    conv_key=extra_dict.get("conv_key"),
                    channel=extra_dict.get("channel"),
                    title=effective_row_title,
                )
                if work_source == "channel"
                else None
            )
            work_source_label = format_employee_work_source_label(
                work_source,
                caller_employee_title=caller_employee_title,
                caller_employee_id=caller_employee_id,
                channel_label=channel_label,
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

            from frago.ontology.projectors import project_session_liveness
            from frago.ontology.runtime import REASON_KERNEL_DISABLED, is_kernel_disabled

            is_readonly_family = is_kernel_disabled(card.family)
            resolved_lc_val = lifecycle_state or (
                "error"
                if status == "error"
                else ("running" if status == "running" else "completed")
            )
            liveness_proj = project_session_liveness(
                session_id=card.session_id,
                status=status,
                lifecycle_state=resolved_lc_val,
                is_alive=is_alive,
                need_decision=need_decision,
                has_running_worker=has_running_worker,
                last_active_ms=card.last_active_at,
                now_ms=now_ms,
                extra=extra_dict,
                step_count=int(getattr(onto_rec, "step_count", 0) or 0) if onto_rec is not None else 0,
                has_transcript=True,
            )
            row = {
                **card_data,
                "readonly": is_readonly_family,
                "readonly_reason": REASON_KERNEL_DISABLED if is_readonly_family else None,
                "read_only": is_readonly_family,
                "read_only_reason_code": "kernel_disabled" if is_readonly_family else None,
                "origin": effective_origin,
                "work_source": work_source,
                "work_source_label": work_source_label,
                "channel_label": channel_label,
                "channel_conv_key": channel_proj.channel_conv_key,
                "channel_generation": channel_proj.channel_generation,
                "channel_rollover_kind": channel_proj.channel_rollover_kind,
                "channel_rollover_reason": channel_proj.channel_rollover_reason,
                "schedule_id": schedule_id,
                "schedule_name": schedule_name,
                "clone_depth": effective_clone_depth,
                "clone_label": clone_label,
                "host_session_id": _resolve_host_session_id(card),
                "status": status,
                "digest_stuck": card.digest_stuck if status == "error" else None,
                "lifecycle_state": resolved_lc_val,
                **liveness_proj,
                "waiting_reason": waiting_reason,
                "last_kind": last_kind_val,
                "tool_aborted": tool_aborted,
                "abort_reason": abort_reason,
                "employee_id": employee_id,
                "employee_title": employee_title,
                "employee_color": employee_color,
                "employee_avatar": employee_avatar,
                "attributed_employee_id": attributed_employee_id,
                "attributed_parent_session_id": attributed_parent_session_id,
                "caller_employee_id": caller_employee_id,
                "caller_employee_title": caller_employee_title,
                "raw_title": card.title,
                "custom_title": custom_title,
                "in_tmux": alive,
                "tmux_name": name if alive else None,
                "alive": is_alive,
                "local_ops": is_local_ops,
                "has_running_worker": has_running_worker,
                "running_worker_count": len(plain_workers),
                "running_collab_count": len(collab_workers),
                "dispatch_rev": _ad_rows.get_caller_dispatch_rev(card.session_id),
                "running_dispatch_count": (
                    0
                    if (all_tasks_done and status != "running")
                    else running_dispatches_by_caller.get(card.session_id, 0)
                ),
                "callback_queued": callback_queued,
                "callback_inbox": callback_inbox_map.get(card.session_id)
                or {"count": 0, "blocked_reason": None, "items": []},
                "need_decision": need_decision,
            }
            if custom_title is not None:
                row["title"] = custom_title
            built.append(row)
        return built

    rows = await asyncio.to_thread(_build_rows)
    if filter_employee_id is None:
        # 这一场还活着的才盯它的文件（主人 09-30 定的省法：不开着的、点开那一刻取一次最新内容
        # 就够）。清单本来就每 15 秒取一次、手上正好有 tmux 此刻的样子，顺带收一道。
        still_alive = {row["session_id"] for row in rows if row["alive"]}
        await asyncio.to_thread(_keep_watching_only, still_alive)
    return rows, total_count


async def _collect_employee_session_rows_fast(
    filter_employee_id: str,
) -> tuple[list[dict[str, Any]], int] | None:
    """按员工归属 + 8 跳血缘候选集下推并异步加载；缓存未预热时返回 None 回退全量。"""
    from frago.agent_driver.tmux_session import tmux_name_for
    from frago.server.services import tmux_sessions_service as tsvc
    from frago.session import session_index, session_origin
    from frago.session.async_dispatch import list_dispatch_jobs
    from frago.session.service import (
        collect_live_runtime_probes,
        get_default_session_service,
    )

    onto_svc = get_default_session_service()
    (
        open_names,
        core_alive,
        onto_records,
        local_ops_ids,
        employee_posts,
        hints,
        origins,
        dispatch_jobs,
    ) = await asyncio.gather(
        asyncio.to_thread(tsvc.open_session_names),
        asyncio.to_thread(coreagent_runner.live_states),
        asyncio.to_thread(onto_svc.list_sessions),
        asyncio.to_thread(workbench_groups.local_ops_session_ids),
        asyncio.to_thread(list_posts),
        asyncio.to_thread(session_index.cached_employee_hints),
        asyncio.to_thread(session_origin.load_origin_index),
        asyncio.to_thread(list_dispatch_jobs, active_only=False),
    )
    if not hints.caches_populated:
        return None

    now_s = time.time()
    live_tmux_ids = {
        n[len("frago-agent-") :] for n in open_names if n.startswith("frago-agent-")
    }
    probes = await asyncio.to_thread(
        collect_live_runtime_probes,
        live_tmux_ids=live_tmux_ids,
        core_alive=core_alive,
        now_s=now_s,
        dispatch_jobs=dispatch_jobs,
    )
    liveness = _WorkbenchLiveness(open_names, core_alive, tmux_name_for)
    onto_by_sid = {rec.session_id: rec for rec in onto_records if rec.session_id}

    def _prepare_cards() -> list[Any]:
        active_employee_by_sid: dict[str, str] = {
            sid: post.member_post_id
            for post in employee_posts
            for sid in post.active_session_ids
            if sid
        }
        emp_job_by_target_fast: dict[str, str] = {}
        for _j in dispatch_jobs or ():
            if getattr(_j, "kind", None) != "employee":
                continue
            _tid = (getattr(_j, "target_session_id", None) or "").strip()
            _eid = (getattr(_j, "employee_id", None) or "").strip()
            if _tid and _eid:
                emp_job_by_target_fast[_tid] = _eid

        direct_emp_prelim: dict[str, str] = {}
        for sid in (
            emp_job_by_target_fast.keys()
            | hints.emp_by_sid.keys()
            | onto_by_sid.keys()
            | active_employee_by_sid.keys()
        ):
            onto_rec = onto_by_sid.get(sid)
            emp = (
                emp_job_by_target_fast.get(sid)
                or hints.emp_by_sid.get(sid)
                or (onto_rec.employee_id if onto_rec is not None else None)
                or active_employee_by_sid.get(sid)
            )
            if emp:
                direct_emp_prelim[sid] = emp

        children_by_parent: dict[str, list[str]] = {}
        for child_sid, parent_sid in origins.parents.items():
            if parent_sid and child_sid and child_sid != parent_sid:
                children_by_parent.setdefault(parent_sid, []).append(child_sid)
        for child_sid, rec in onto_by_sid.items():
            parent_sid = getattr(rec, "parent_session_id", None)
            if parent_sid and child_sid and child_sid != parent_sid:
                bucket = children_by_parent.setdefault(parent_sid, [])
                if child_sid not in bucket:
                    bucket.append(child_sid)

        roots = {
            sid for sid, emp in direct_emp_prelim.items() if emp == filter_employee_id
        }
        visited: set[str] = set(roots)
        lineage_all: set[str] = set(roots)
        eval_sids: set[str] = set(roots)
        bfs_parent: dict[str, str] = {}
        frontier: set[str] = set(roots)

        for _ in range(8):
            if not frontier:
                break
            next_frontier: set[str] = set()
            for parent_sid in frontier:
                for child_sid in children_by_parent.get(parent_sid, ()):
                    if child_sid in visited:
                        continue
                    child_emp = direct_emp_prelim.get(child_sid)
                    if child_emp and child_emp != filter_employee_id:
                        continue
                    visited.add(child_sid)
                    bfs_parent[child_sid] = parent_sid
                    lineage_all.add(child_sid)
                    onto_child = onto_by_sid.get(child_sid)
                    child_is_clone = onto_child is not None and (
                        getattr(onto_child, "relation_kind", None) == "clone"
                        or int(getattr(onto_child, "clone_depth", 0) or 0) >= 1
                    )
                    if (
                        origins.origin_of(child_sid) != "worker"
                        or child_emp == filter_employee_id
                        or child_is_clone
                    ):
                        eval_sids.add(child_sid)
                    next_frontier.add(child_sid)
            frontier = next_frontier

        # Ensure intermediate worker ancestors on paths to included non-worker descendants
        # are present in parent_by_sid so _resolve_employee_id can traverse the full chain.
        for sid in list(eval_sids):
            cur = bfs_parent.get(sid)
            while cur and cur not in eval_sids:
                eval_sids.add(cur)
                cur = bfs_parent.get(cur)

        live_probe_ids = (
            live_tmux_ids
            | {sid for sid, busy in core_alive.items() if busy}
            | set(probes.live_drive_pids)
            | set(probes.live_drive_tmux)
            | set(probes.live_core_markers)
            | set(probes.live_dispatch_targets)
        )
        eval_sids.update(live_probe_ids)

        for sid in lineage_all:
            if sid in eval_sids:
                continue
            onto_rec = onto_by_sid.get(sid)
            lc_state = getattr(onto_rec, "lifecycle_state", None) if onto_rec is not None else None
            last_active_s = hints.last_active_s_by_sid.get(sid, 0.0)
            if lc_state in ("running", "queued") or last_active_s >= (now_s - 300.0):
                eval_sids.add(sid)

        dispatch_frontier = set(eval_sids)
        while dispatch_frontier:
            next_dispatch: set[str] = set()
            for job in dispatch_jobs:
                st = (getattr(job, "status", None) or "").strip().lower()
                if st not in ("pending", "running"):
                    continue
                cid = (getattr(job, "caller_session_id", None) or "").strip()
                tid = (getattr(job, "target_session_id", None) or "").strip()
                if cid in dispatch_frontier and tid and tid not in eval_sids:
                    eval_sids.add(tid)
                    next_dispatch.add(tid)
            dispatch_frontier = next_dispatch

        return record_reader.list_sessions_for_ids(
            eval_sids,
            liveness=liveness,
            probes=probes,
            hints=hints,
            origins=origins,
            onto_by_sid=onto_by_sid,
        )

    cards = await asyncio.to_thread(_prepare_cards)
    return await _finalize_workbench_rows(
        cards=cards,
        open_names=open_names,
        core_alive=core_alive,
        liveness=liveness,
        probes=probes,
        onto_svc=onto_svc,
        onto_by_sid=onto_by_sid,
        local_ops_ids=local_ops_ids,
        employee_posts=employee_posts,
        filter_employee_id=filter_employee_id,
        window_hours=None,
        include_ids=None,
        dispatch_jobs=dispatch_jobs,
        custom_titles=None,
    )


async def _collect_workbench_session_rows_impl(
    *,
    filter_employee_id: str | None = None,
    window_hours: float | None = None,
    include_ids: frozenset[str] | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """复用工作台同源状态机与四级血缘判定，构建会话行并返回 `(rows, total_count)`。"""
    if (
        filter_employee_id is not None
        and window_hours is None
        and include_ids is None
        and record_reader.list_sessions is _DEFAULT_RECORD_READER_LIST_SESSIONS
        and workbench_titles.load is _DEFAULT_WORKBENCH_TITLES_LOAD
    ):
        fast_result = await _collect_employee_session_rows_fast(filter_employee_id)
        if fast_result is not None:
            return fast_result

    from frago.agent_driver.tmux_session import tmux_name_for
    from frago.server.services import tmux_sessions_service as tsvc
    from frago.session.service import (
        collect_live_runtime_probes,
        get_default_session_service,
    )

    # 一次问清存活态、本体全表与轻量元数据，并把 onto_by_sid 透传给 record_reader.list_sessions，
    # 彻底消除原先连续调用 2 遍全表 8,955 行 onto_svc.list_sessions() 的重复扫库。
    onto_svc = get_default_session_service()
    (
        open_names,
        core_alive,
        onto_records,
        titles,
        local_ops_ids,
        employee_posts,
        dispatch_jobs,
    ) = await asyncio.gather(
        asyncio.to_thread(tsvc.open_session_names),
        asyncio.to_thread(coreagent_runner.live_states),
        asyncio.to_thread(onto_svc.list_sessions),
        asyncio.to_thread(workbench_titles.load),
        asyncio.to_thread(workbench_groups.local_ops_session_ids),
        asyncio.to_thread(list_posts),
        asyncio.to_thread(_list_dispatch_jobs_cached, active_only=False),
    )
    onto_by_sid = {rec.session_id: rec for rec in onto_records if rec.session_id}
    now_s = time.time()
    live_tmux_ids = {
        n[len("frago-agent-") :] for n in open_names if n.startswith("frago-agent-")
    }
    probes = await asyncio.to_thread(
        collect_live_runtime_probes,
        live_tmux_ids=live_tmux_ids,
        core_alive=core_alive,
        now_s=now_s,
        dispatch_jobs=dispatch_jobs,
    )
    liveness = _WorkbenchLiveness(open_names, core_alive, tmux_name_for)
    sig = inspect.signature(record_reader.list_sessions)
    has_var_kw = any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    )
    list_kwargs: dict[str, Any] = {}
    if "liveness" in sig.parameters or has_var_kw:
        list_kwargs["liveness"] = liveness
    if "probes" in sig.parameters or has_var_kw:
        list_kwargs["probes"] = probes
    if "onto_by_sid" in sig.parameters or has_var_kw:
        list_kwargs["onto_by_sid"] = onto_by_sid
    cards = await asyncio.to_thread(record_reader.list_sessions, **list_kwargs)
    return await _finalize_workbench_rows(
        cards=cards,
        open_names=open_names,
        core_alive=core_alive,
        liveness=liveness,
        probes=probes,
        onto_svc=onto_svc,
        onto_by_sid=onto_by_sid,
        local_ops_ids=local_ops_ids,
        employee_posts=employee_posts,
        filter_employee_id=filter_employee_id,
        window_hours=window_hours,
        include_ids=include_ids,
        dispatch_jobs=dispatch_jobs,
        custom_titles=titles,
    )


@router.get("/workbench/agents")
@router.get("/workbench/agent-clients")
async def list_workbench_agents(refresh: bool = False) -> dict[str, Any]:
    """新建会话时能挑哪几家 CLI，各是什么状况。

    **挑不了的也回。** 藏起来等于告诉人"frago 不支持 codex"，而真相往往只是没装；
    每一行都带着挑不了的理由，界面原样转述。判据全在
    :mod:`~frago.server.services.workbench_agents`，本模块一个字都不推导——
    前端再写一张 agent 名单，接新家的人改完 driver 会发现界面上它根本不出现。

    单次请求内共享一份探测结果（消除 4 次重复扫描），并复用服务端短 TTL 缓存；
    配置文件变更或显式传 ``?refresh=1`` 时立即重新探测。
    """
    return await asyncio.to_thread(
        workbench_agents.get_workbench_agents_payload,
        force_refresh=refresh,
    )


class Document(BaseModel):
    """一份随这条消息附上的文档。

    ``name`` 是用户那边的原文件名，只用来给落盘文件起个有意义的名字——agent 在提示词
    里看到的是路径，路径上带着原名它才知道自己要打开的是什么。

    新建会话与发送共用这一份形状：两条路收的是同一种东西，各写一份迟早各走各的。
    """

    name: str = ""
    data: str = ""


class CreateSessionRequest(BaseModel):
    """``POST /workbench/sessions`` 的请求体。

    ``agent`` 是挑中的那一家（``/workbench/agents`` 里的 ``agent_type``）；
    ``cwd`` 是会话的起始目录；``text`` 是第一句话。

    ``employee`` 是点哪张员工卡片起的这一场。给了编号，服务端就把该员工的业务语境块
    拼在第一句话最前面（见 :func:`_with_employee_context`），人不必每开一场都重述
    「我是谁、我手上有哪些数据」。默认空串，老的调用方一个字都不用改。

    ``images`` 与 ``documents`` 走的是与发送那条接口完全相同的一条路：内容以 base64
    传上来，服务端落盘成真实文件，绝对路径拼进投给 agent 的第一句话。第一句话最需要
    附件——人往往一上来就要交代"照着这张图改"，而从前这里只收文字，那张图只能等会话
    起来之后再补发一次。允许文字为空但带附件。
    """

    agent: str = ""
    cwd: str
    text: str = ""
    images: list[str] = []
    documents: list[Document] = []
    skills: list[str] = []
    employee: str = ""
    profile: str = ""


def _with_employee_context(prompt: str, employee_id: str) -> str:
    """点员工卡片起会话：把该员工的业务语境块拼在这句话最前面。

    排在 skill 块之前，顺序是「员工语境 → skill 正文 → 人的原话」：员工块讲的是这一场
    归谁管、手上有什么，是最外层的框；skill 是这一场具体要用的做法；人的原话收尾。

    编号对不上任何员工就回 400，NEVER 当成没写照样发——人以为这一场带着员工画像起来的，
    实际它什么都没带，等到 agent 答偏了才发现，那时已经查不回原因。
    """
    cleaned = employee_id.strip()
    if not cleaned:
        return prompt
    try:
        block = EmployeeOntologyService().build_business_context_block(cleaned)
    except KeyError as e:
        raise HTTPException(
            status_code=400,
            detail=_safe_error_detail(
                e,
                fallback=f"员工编号 '{cleaned}' 不存在。",
                prefix=f"员工编号 '{cleaned}' 不存在：",
                log_context=f"employee_context missing id={cleaned}",
            ),
        ) from e
    except ValueError as e:
        raise HTTPException(
            status_code=400,
            detail=_safe_error_detail(e, fallback="员工编号格式不正确。"),
        ) from e
    return f"{block}\n\n{prompt}"


def _with_skills(prompt: str, skills: list[str], user_text: str) -> str:
    """人在输入框里挑了 skill：把每个 skill 的文档路径与全文嵌到这句话前面。

    不走任何一家 agent 的原生点名写法：那些写法四家各不相同，codex 还会把 ``/名字``
    当成它自己的斜杠命令拦下，那句话根本进不了会话。嵌正文四家都认。
    挑中的 skill 在集中副本里找不到就回 400，NEVER 悄悄丢掉它照发——人以为 agent
    在照那个 skill 做，其实它根本没见过。
    """
    if not skills:
        return prompt
    try:
        loaded = load_skills(skills)
    except UnknownSkill as e:
        raise HTTPException(
            status_code=400,
            detail=_safe_error_detail(e, fallback="所选技能不存在，请刷新技能列表后重试。"),
        ) from e
    return embed_skills(prompt, loaded, user_text=user_text)


@router.post("/workbench/sessions", status_code=201)
async def create_workbench_session(request: CreateSessionRequest) -> dict[str, Any]:
    """起一场新会话并投进第一句话，**不等它答完**。

    回的东西有两种形状，因为三家的会话编号来路本来就是两种：

    - ``session_id`` 有值（claude）——编号是页面这边定的，界面直接跳进那一场；
    - ``session_id`` 为 null（codex / opencode）——编号由 agent 自己分配，frago 要等会话
      起来后认领，界面拿 ``handle`` 去 ``/workbench/sessions/pending/{handle}`` 问。

    那段空窗 MUST 如实呈现。假装编号已经有了，界面会跳进一场并不存在的会话，看到的是
    一片空记录流，而人以为自己刚开的会话丢了。

    挑不了的那一家回 400（带上为什么），NEVER 起了再说：人要等上一分钟才看得出这一场
    根本不会出现在左栏。
    """
    if (
        not request.text.strip()
        and not request.images
        and not request.documents
        and not request.skills
    ):
        raise HTTPException(status_code=400, detail="第一句话和附件不能都是空的")

    # 员工自己配了起始目录、而这一场又没另指定，就用员工那一栏：点卡片起会话的场景里
    # 人往往不填目录，期望的是"到那个员工的领地里去"。请求里显式给了目录则以请求为准——
    # 人手上写下的路径比岗位的默认值更贴近这一场要做的事。
    #
    # 这一段排在上面那条「目录不能为空」之前：员工配了目录的场合，请求里那一栏本来就该
    # 允许空着。顺序反了的话，人点卡片起会话会先撞上一个 400，而那个 400 说的正是
    # 岗位已经替他填好的那一栏。
    #
    # 岗位也没配目录时，落到 ``~/.frago``：员工本来就是 frago 自己的一支人马，它的领地
    # 就是 frago 家目录。从前这一档回 400「起始目录不能是空的」，人点卡片起会话、什么都没
    # 填，看到的是一句要他先去填一栏的话——而这一栏本来就该有默认值。
    session_cwd = request.cwd
    employee_record = None
    if request.employee.strip():
        try:
            employee_record = await asyncio.to_thread(get_post, request.employee.strip())
        except ValueError as e:
            raise HTTPException(
                status_code=400,
                detail=_safe_error_detail(e, fallback="员工编号格式不正确。"),
            ) from e
        if employee_record is None:
            raise HTTPException(
                status_code=400, detail=f"员工编号 '{request.employee.strip()}' 不存在"
            )
        if not session_cwd.strip() and employee_record.cwd:
            session_cwd = employee_record.cwd
        if not session_cwd.strip():
            fallback = Path.home() / ".frago"
            # 先建出来再用：这一栏空着就往下传的话，起会话那一步会拿着一个不存在的目录
            # 去挂 TUI，而失败的样子是"会话没起来"，与这一栏的关系谁都看不出来。
            await asyncio.to_thread(fallback.mkdir, parents=True, exist_ok=True)
            session_cwd = str(fallback)

    if not session_cwd.strip():
        raise HTTPException(status_code=400, detail="起始目录不能是空的")

    # ``~`` 是给人写的，起会话那一步认的是绝对路径。展开放在这一栏的最后一步：前面几处
    # 判空、回退、拼接都按人写下的原样比，展开只做一次，谁都别再各展开一遍。
    session_cwd = str(Path(session_cwd.strip()).expanduser())

    # 这一栏的目录必须在起会话之前真的在盘上。``tmux new-session -c <目录>`` 碰到不存在的
    # 目录不报错，而是静默退回 ``$HOME`` 起会话（见 ``agent_driver/tmux_session.py``）。对
    # 认领型内核（codex / opencode / agy）来说，会话把工作区记成了 ``$HOME``，而认领器一直
    # 拿原来那个目录去比对，两边永远对不上，人看到的只是等 30 秒后一句「会话没起来」，与
    # 这一栏的关系谁都看不出来。
    #
    # frago 家目录下与家目录外分两档处置。家目录下的（``~/.frago``、员工领地
    # ``~/.frago/data/<员工>``、数据槽位）是随用随建的：人点卡片起会话时这些目录多半还
    # 没建过，而这本来就是 frago 自己的地盘。家目录外的一律不替人做主，不存在就当场回
    # 400——把「目录写错了」这句话留在它该出现的地方，而不是让它变形为一次认领超时。
    cwd_path = Path(session_cwd)
    frago_root = (Path.home() / ".frago").resolve()
    resolved_cwd = cwd_path.resolve()
    under_frago = resolved_cwd == frago_root or frago_root in resolved_cwd.parents
    if under_frago:
        if cwd_path.exists() and not cwd_path.is_dir():
            raise HTTPException(status_code=400, detail=f"起始目录不是文件夹：{session_cwd}")
        await asyncio.to_thread(cwd_path.mkdir, parents=True, exist_ok=True)
    else:
        if not cwd_path.exists():
            raise HTTPException(status_code=400, detail=f"起始目录不存在：{session_cwd}")
        if not cwd_path.is_dir():
            raise HTTPException(status_code=400, detail=f"起始目录不是文件夹：{session_cwd}")

    from frago.init.agent_core import (
        AgentKernelUnavailable,
        enforce_role_kernel,
        role_kernel_decision,
    )
    from frago.ontology.runtime import ROLE_MAIN
    from frago.server.services.profile_launch import (
        ProfileLaunchError,
        resolve_kernel_profile_launch,
    )
    from frago.server.services.ui_session_runner import _accepts_kw

    effective_agent = (request.agent or "").strip()
    if not effective_agent:
        try:
            decision = await asyncio.to_thread(
                role_kernel_decision,
                ROLE_MAIN,
                employee_kernel=employee_record.agent_kernel if employee_record is not None else None,
                employee_kernel_mode=employee_record.kernel_mode if employee_record is not None else None,
            )
            effective_agent = enforce_role_kernel(decision)
        except AgentKernelUnavailable as e:
            raise HTTPException(
                status_code=400,
                detail=_safe_error_detail(e, fallback="当前选择的 Agent 内核暂不可用，请检查配置。"),
            ) from e

    if request.profile.strip():
        try:
            await asyncio.to_thread(workbench_agents.require_selectable, effective_agent)
            await asyncio.to_thread(
                resolve_kernel_profile_launch, effective_agent, request.profile
            )
        except (workbench_agents.AgentUnavailable, ProfileLaunchError) as e:
            raise HTTPException(
                status_code=400,
                detail=_safe_error_detail(e, fallback="所选模型配置或 Agent 内核暂不可用。"),
            ) from e

    # 附件要落盘，落盘要有个目录名，而目录名该是这场会话自己的编号——事后回头看
    # ``~/.frago/webui_uploads/`` 时，一眼就知道这几张图是哪一场的。编号在这里先 mint
    # 出来：编号由页面定的那一家（claude）拿它当真编号，由 agent 自己分配编号的那两家
    # （codex / opencode）用不上它，附件目录仍归在这个名字下。
    launch_id = str(uuid.uuid4())
    effective_skills: list[str] = []
    for sk in (*(employee_record.skills if employee_record is not None else ()), *request.skills):
        cleaned_sk = str(sk).strip()
        if cleaned_sk and cleaned_sk not in effective_skills:
            effective_skills.append(cleaned_sk)

    doc_payloads = [d.model_dump() for d in request.documents]

    def _prepare_prompt_sync() -> str:
        try:
            image_paths = save_uploaded_images(request.images, launch_id)
            doc_paths = save_uploaded_documents(doc_payloads, launch_id)
        except ImageUploadError as e:
            raise HTTPException(
                status_code=400,
                detail=_safe_error_detail(
                    e, fallback="请检查附件格式与大小后重试。", prefix="附件没收下："
                ),
            ) from e
        return _with_skills(
            _with_employee_context(
                build_prompt_with_attachments(request.text.strip(), image_paths, doc_paths),
                request.employee,
            ),
            effective_skills,
            request.text,
        )

    prompt = await asyncio.to_thread(_prepare_prompt_sync)

    try:
        start_kwargs: dict[str, Any] = {"session_id": launch_id}
        if _accepts_kw(workbench_new_session.start_with_id, "profile"):
            start_kwargs["profile"] = request.profile
        if employee_record is not None and _accepts_kw(
            workbench_new_session.start_with_id, "employee_id"
        ):
            start_kwargs["employee_id"] = employee_record.member_post_id
        launch = await asyncio.to_thread(
            workbench_new_session.start_with_id,
            effective_agent,
            session_cwd,
            prompt,
            **start_kwargs,
        )
    except (workbench_agents.AgentUnavailable, ProfileLaunchError) as e:
        raise HTTPException(
            status_code=400,
            detail=_safe_error_detail(e, fallback="启动新会话失败，所选 Agent 或配置暂不可用。"),
        ) from e

    if employee_record is not None:
        await asyncio.to_thread(
            workbench_new_session.bind_employee,
            launch.handle,
            employee_record.member_post_id,
        )
        if (
            launch.session_id
            and launch.session_id not in employee_record.active_session_ids
        ):
            employee_record.active_session_ids.append(launch.session_id)
            await asyncio.to_thread(save_post, employee_record)
        from frago.server.services.employee_usage import invalidate_employee_usage_cache

        invalidate_employee_usage_cache(employee_record.member_post_id)

    return _launch_payload(launch)


def _resolve_parent_employee_record(sid: str):
    """解析父会话 `sid` 归属的员工岗位记录（用于从 Employee 会话起分支或交接时保持员工语境幂等）。"""
    clean_sid = str(sid or "").strip()
    if not clean_sid:
        return None
    employee_id = resolve_session_employee_id(clean_sid)
    if not employee_id:
        with workbench_new_session._lock:
            for launch in workbench_new_session._launches.values():
                if launch.employee_id and (
                    launch.session_id == clean_sid or launch.handle == clean_sid
                ):
                    employee_id = launch.employee_id
                    break
    if not employee_id:
        return None
    try:
        return get_post(employee_id)
    except ValueError:
        return None


@router.post("/workbench/sessions/{sid}/handoff", status_code=201)
async def handoff_workbench_session(sid: str) -> dict[str, Any]:
    """把这场会话交接给一场新会话：同一家、同一目录，第一句话由服务端拼好。

    拼法见 :mod:`~frago.server.services.workbench_handoff`。起会话走的是与新建会话完全
    相同的一条路，回的形状也相同——页面接过去就是一次普通的「正在启动」。原会话不动。

    拒绝的几档与发送那条接口同义：编号不认 404；记录没了、问不出目录、接不上话、还没有
    任何记录或同一会话此刻正在交接中 409；那一家此刻挑不了 400。

    **两场各起一个带序号的名字**（原会话「甲 #1」、新会话「甲 #2」），不然左栏并排两场
    说同一件事的会话，人分不清。起名只写 frago 自己那份名字表，原会话的档案一个字不动。
    编号要等认领的那两家（codex / opencode），新会话的名字等认到编号再起。
    """
    try:
        workbench_handoff.acquire_handoff(sid)
    except workbench_handoff.HandoffInProgress as e:
        raise HTTPException(
            status_code=409,
            detail=_safe_error_detail(e, fallback="该会话正在交接中，请稍候再试。"),
        ) from e

    try:
        try:
            handoff = await asyncio.to_thread(workbench_handoff.compose, sid)
        except UnknownSessionFamily as e:
            raise HTTPException(
                status_code=404,
                detail=_safe_error_detail(e, fallback="未找到对应会话。"),
            ) from e
        except (
            session_send.SessionGone,
            session_send.SessionNotResumable,
            workbench_handoff.HandoffUnavailable,
        ) as e:
            raise HTTPException(
                status_code=409,
                detail=_safe_error_detail(e, fallback="当前会话暂时无法交接，请稍后再试。"),
            ) from e

        employee_record = await asyncio.to_thread(_resolve_parent_employee_record, sid)
        if employee_record is not None:
            effective_skills = [
                str(sk).strip() for sk in employee_record.skills if str(sk).strip()
            ]
            wrapped_text = await asyncio.to_thread(
                lambda: _with_skills(
                    _with_employee_context(handoff.text, employee_record.member_post_id),
                    effective_skills,
                    "",
                )
            )
            if wrapped_text != handoff.text:
                handoff = replace(handoff, text=wrapped_text)

        try:
            launch = await asyncio.to_thread(
                workbench_new_session.start_with_id,
                handoff.agent_type,
                handoff.cwd,
                handoff.text,
                session_id=str(uuid.uuid4()),
            )
        except workbench_agents.AgentUnavailable as e:
            raise HTTPException(
                status_code=400,
                detail=_safe_error_detail(e, fallback="交接目标 Agent 内核当前不可用。"),
            ) from e

        if employee_record is not None:
            await asyncio.to_thread(
                workbench_new_session.bind_employee,
                launch.handle,
                employee_record.member_post_id,
            )
            if (
                launch.session_id
                and launch.session_id not in employee_record.active_session_ids
            ):
                employee_record.active_session_ids.append(launch.session_id)
                await asyncio.to_thread(save_post, employee_record)
            from frago.server.services.employee_usage import invalidate_employee_usage_cache

            invalidate_employee_usage_cache(employee_record.member_post_id)

        old_title, new_title = await asyncio.to_thread(
            workbench_handoff.name_pair, sid, launch, handoff=handoff
        )
        _patch_session_title_in_cache(sid, old_title)
        if launch.session_id:
            _patch_session_title_in_cache(launch.session_id, new_title)
        return {
            **_launch_payload(launch),
            "text": handoff.text,
            "old_title": old_title,
            "new_title": new_title,
        }
    finally:
        workbench_handoff.release_handoff(sid)


class UpdateTitleRequest(BaseModel):
    """``PUT /workbench/sessions/{sid}/title`` 的请求体：人改过的标题。"""

    title: str


@router.put("/workbench/sessions/{sid}/title")
async def update_workbench_session_title(sid: str, request: UpdateTitleRequest) -> dict[str, Any]:
    """把人改过的会话标题写进该会话在 ``~/.frago/sessions`` 下的同目录数据文件里。

    编号不属于任何一家回 404；空标题回 400。
    """
    try:
        family = await asyncio.to_thread(record_reader.detect_family, sid)
    except UnknownSessionFamily as e:
        raise HTTPException(
            status_code=404,
            detail=_safe_error_detail(e, fallback="未找到对应会话。"),
        ) from e
    try:
        saved = await asyncio.to_thread(
            workbench_titles.set_title, sid, request.title, family=family
        )
    except ValueError as e:
        raise HTTPException(
            status_code=400,
            detail=_safe_error_detail(e, fallback="标题内容无效，请重新输入。"),
        ) from e
    _patch_session_title_in_cache(sid, saved)
    return {"session_id": sid, "title": saved}


@router.post("/workbench/sessions/{sid}/title/generate")
async def generate_workbench_session_title(sid: str) -> dict[str, Any]:
    """点星号按钮：用 CoreAgent 单轮对话生成这场会话的标题，落盘到会话备份目录并返回。

    编号不认回 404；这场会话还没有对话内容回 409；CoreAgent 调用失败回 503。
    """
    try:
        saved = await asyncio.to_thread(workbench_titles.generate_title, sid)
    except UnknownSessionFamily as e:
        raise HTTPException(
            status_code=404,
            detail=_safe_error_detail(e, fallback="未找到对应会话。"),
        ) from e
    except workbench_titles.TitleGenerationUnavailable as e:
        raise HTTPException(
            status_code=409,
            detail=_safe_error_detail(e, fallback="当前会话暂时无法自动生成标题。"),
        ) from e
    except workbench_titles.TitleGenerationFailed as e:
        raise HTTPException(
            status_code=503,
            detail=_safe_error_detail(
                e,
                fallback="标题生成服务暂不可用，请稍后重试。",
                log_context=f"title/generate sid={sid}",
            ),
        ) from e
    _patch_session_title_in_cache(sid, saved)
    return {"session_id": sid, "title": saved}



class BranchRequest(BaseModel):
    """``POST /workbench/sessions/{sid}/branch`` 的请求体：从主线哪段原文分出去、人写的那句话。

    ``record_id`` / ``text`` / ``occurrence`` 与标注同一套（见 ``workbench_marks``）；
    ``images`` / ``documents`` / ``skills`` / ``employee`` 与新建会话及发送接口同一套。
    """

    record_id: str
    text: str
    occurrence: int = 0
    note: str = ""
    images: list[str] = []
    documents: list[Document] = []
    skills: list[str] = []
    employee: str = ""


@router.post("/workbench/sessions/{sid}/branch", status_code=201)
async def branch_workbench_session(sid: str, request: BranchRequest) -> dict[str, Any]:
    """从这场会话圈的一段原文起一场分支会话：同一家、同一目录，第一句话由服务端拼好。

    拼法与记账见 :mod:`~frago.server.services.workbench_branch`。起会话走的是与新建会话、
    交接完全相同的一条路，回的形状也相同，外加几项：

    - ``title``：原地提示里这场分支叫什么（新会话还没有常规标题，先用人写的那句话开头）；
    - ``recorded``：关系账记上没有。编号要等认领的那两家起的时候还不知道，为 null；
    - ``mark_saved``：主线的分支标注存下没有（CoreAgent 那一家存不了，为假）。

    **原会话不改名，页面也不跳**——这是与交接的分别。拒绝的几档与交接同义：编号不认 404；
    记录没了、问不出目录、接不上话、还没有任何记录 409；没写那句话、那一家此刻挑不了 400。
    """
    try:
        anchor, note = workbench_branch.validate(
            request.record_id,
            request.text,
            request.occurrence,
            request.note,
            skills=request.skills,
            employee=request.employee,
            has_attachments=bool(request.images or request.documents),
        )
    except workbench_branch.BranchRequestInvalid as e:
        raise HTTPException(
            status_code=400,
            detail=_safe_error_detail(e, fallback="分支请求参数不完整，请检查后重试。"),
        ) from e

    try:
        branch = await asyncio.to_thread(workbench_branch.compose, sid, anchor, note)
    except UnknownSessionFamily as e:
        raise HTTPException(
            status_code=404,
            detail=_safe_error_detail(e, fallback="未找到对应会话。"),
        ) from e
    except (
        session_send.SessionGone,
        session_send.SessionNotResumable,
        workbench_branch.BranchUnavailable,
    ) as e:
        raise HTTPException(
            status_code=409,
            detail=_safe_error_detail(e, fallback="当前会话暂时无法创建分支，请稍后重试。"),
        ) from e

    launch_id = str(uuid.uuid4())
    try:
        image_paths = save_uploaded_images(request.images, launch_id)
        doc_paths = save_uploaded_documents([d.model_dump() for d in request.documents], launch_id)
    except ImageUploadError as e:
        raise HTTPException(
            status_code=400,
            detail=_safe_error_detail(
                e, fallback="请检查附件格式与大小后重试。", prefix="附件没收下："
            ),
        ) from e

    base_note = request.note.strip() or note
    prompt_note = build_prompt_with_attachments(base_note, image_paths, doc_paths)
    rendered = workbench_branch.render(sid, anchor.text, prompt_note)

    explicit_employee = request.employee.strip()
    if explicit_employee:
        try:
            employee_record = await asyncio.to_thread(get_post, explicit_employee)
        except ValueError as e:
            raise HTTPException(
                status_code=400,
                detail=_safe_error_detail(e, fallback="员工编号格式不正确。"),
            ) from e
        if employee_record is None:
            raise HTTPException(
                status_code=400, detail=f"员工编号 '{explicit_employee}' 不存在"
            )
        # 员工入口的 P2 > P3：岗位显式专配固定（pinned）时用它的内核，跟随档
        # （follow_main，含历史无 kernel_mode 的文件）落到全局默认主 Agent。
        # 判据出自本体那一份投影，本模块不另写次序。
        from frago.init.agent_core import role_kernel_decision

        employee_decision = await asyncio.to_thread(
            role_kernel_decision,
            "main",
            employee_kernel=employee_record.agent_kernel,
            employee_kernel_mode=employee_record.kernel_mode,
        )
        if employee_decision.resolved_kernel != branch.agent_type:
            branch = replace(branch, agent_type=employee_decision.resolved_kernel)
    else:
        employee_record = await asyncio.to_thread(_resolve_parent_employee_record, sid)

    effective_skills: list[str] = []
    for sk in (*(employee_record.skills if employee_record is not None else ()), *request.skills):
        cleaned_sk = str(sk).strip()
        if cleaned_sk and cleaned_sk not in effective_skills:
            effective_skills.append(cleaned_sk)

    prompt = _with_skills(
        _with_employee_context(
            rendered,
            employee_record.member_post_id if employee_record is not None else "",
        ),
        effective_skills,
        request.note,
    )
    if prompt != branch.text:
        branch = replace(branch, text=prompt)

    try:
        launch = await asyncio.to_thread(
            workbench_new_session.start_with_id,
            branch.agent_type,
            branch.cwd,
            branch.text,
            session_id=launch_id,
        )
    except workbench_agents.AgentUnavailable as e:
        raise HTTPException(
            status_code=400,
            detail=_safe_error_detail(e, fallback="分支目标 Agent 内核当前不可用。"),
        ) from e

    if employee_record is not None:
        await asyncio.to_thread(
            workbench_new_session.bind_employee,
            launch.handle,
            employee_record.member_post_id,
        )
        if (
            launch.session_id
            and launch.session_id not in employee_record.active_session_ids
        ):
            employee_record.active_session_ids.append(launch.session_id)
            await asyncio.to_thread(save_post, employee_record)
        from frago.server.services.employee_usage import invalidate_employee_usage_cache

        invalidate_employee_usage_cache(employee_record.member_post_id)

    recorded: bool | None = None
    mark_saved: bool | None = None
    mark_id: str | None = None
    if launch.session_id:
        result = await asyncio.to_thread(workbench_branch.record, branch, launch.session_id)
        recorded, mark_saved, mark_id = result.relation, result.mark_saved, result.mark_id
    else:
        workbench_branch.record_when_claimed(branch, launch.handle)

    return {
        **_launch_payload(launch),
        "text": branch.text,
        "title": workbench_branch.title_for(note),
        "recorded": recorded,
        "mark_saved": mark_saved,
        "mark_id": mark_id,
    }


class CloseBranchRequest(BaseModel):
    """``by``：``bring-back``（分支里带回主线后发出）或 ``manual``（主线上手动标记）。"""

    by: str


@router.post("/workbench/sessions/{sid}/branches/{child}/close")
async def close_workbench_branch(sid: str, child: str, request: CloseBranchRequest) -> dict:
    """把 ``sid`` 分到 ``child`` 的那条分支记为已收口。关系账与主线标注在这一次请求里一起改。

    关系账上没有这条分支 404；来路不认得 400；关系账写不进去 500。标注改没改上看
    ``mark_updated``——那一家存不了标注时为假，不算失败。
    """
    try:
        return await asyncio.to_thread(workbench_branch.close, sid, child, request.by)
    except workbench_branch.BranchRequestInvalid as e:
        raise HTTPException(
            status_code=400,
            detail=_safe_error_detail(e, fallback="分支收口方式不受支持。"),
        ) from e
    except workbench_branch.BranchNotFound as e:
        raise HTTPException(
            status_code=404,
            detail=_safe_error_detail(e, fallback="未找到该分支记录。"),
        ) from e
    except OSError as e:
        raise HTTPException(
            status_code=500,
            detail=_safe_error_detail(
                e,
                fallback="请稍后重试。",
                prefix="没记上收口：",
                log_context=f"close_branch sid={sid} child={child}",
                log_exc=True,
            ),
        ) from e


@router.get("/workbench/sessions/pending/{handle}")
async def read_pending_session(handle: str) -> dict[str, Any]:
    """这次新建到哪一步了：认到会话编号没有、还是已经起失败了。

    把手过期或压根没有过这么一次时回 404——界面据此停下来说"这次新建跟丢了"，
    比无限轮询一个永远不会有答案的把手强。
    """
    launch = await asyncio.to_thread(workbench_new_session.status, handle)
    if launch is None:
        raise HTTPException(status_code=404, detail=f"没有编号为 {handle} 的新建记录")
    return _launch_payload(launch)


def _launch_payload(launch: workbench_new_session.PendingLaunch) -> dict[str, Any]:
    """一次新建的对外形状（严格对齐唯一本体 SessionLaunchStage.projection_fields）。"""
    to_projection = getattr(launch, "to_projection", None)
    if callable(to_projection):
        return to_projection()
    return {
        "handle": launch.handle,
        "agent": launch.agent_type,
        "display_name": launch.display_name,
        "cwd": launch.cwd,
        "session_id": launch.session_id,
        "error": launch.error,
        "finished": launch.finished,
    }


@router.get("/workbench/sessions/{sid}/records")
async def read_workbench_records(
    sid: str,
    after: int = Query(0, description="本批第一条的 seq，闭区间起点"),
    limit: int = Query(
        DEFAULT_LIMIT,
        description=f"本批最多几条。默认 {DEFAULT_LIMIT}，超过 {record_reader.MAX_LIMIT} 一律截到上限",
    ),
    tail: bool = Query(False, description="为真时忽略 after，取整场最后 limit 条"),
) -> list[dict[str, Any]]:
    """取这场会话从 ``after`` 起的统一记录；``tail`` 为真时取整场最后 ``limit`` 条。

    ``limit`` 越界不报错，直接截到 :data:`~frago.session.record_reader.MAX_LIMIT`——
    界面传大了是它自己的事，服务端不该因此把这一屏内容整个扣下。截断本身由核心数据层
    执行，这里一个数字都不算，NEVER 在两处各写一遍上限。

    会话编号两家的形状都不像时回 404，NEVER 猜一家试试。
    """
    try:
        records = await asyncio.to_thread(record_reader.read_records, sid, after, limit, tail)
    except UnknownSessionFamily as e:
        raise HTTPException(
            status_code=404,
            detail=_safe_error_detail(e, fallback="未找到对应会话。"),
        ) from e

    # 开在 tmux 里的才登记监听，此后文件一动就经 WebSocket 推增量；不开在 tmux 里的只有
    # 这一次取回的内容，不盯它的文件（主人 09-30 定）。后台异步调度以免探活拖慢接口响应。
    _schedule_ensure_watching(sid)

    return _attach_human_output_projections(sid, [asdict(record) for record in records])


def _attach_human_output_projections(
    sid: str,
    items: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """只读读取会话旁挂 ``human-outputs.jsonl`` 并按 ``record_id`` 附带 9 字段 ``human_output``。"""
    if not items:
        return items
    try:
        from frago.session.human_output import read_human_output_snapshot, to_public_projection

        family = record_reader.detect_family(sid)
        _rev, _by_marker, by_record_id = read_human_output_snapshot(sid, family)
        if not by_record_id:
            return items
        for item in items:
            rid = str(item.get("id") or "")
            if rid and rid in by_record_id:
                item["human_output"] = to_public_projection(by_record_id[rid])
    except Exception:  # noqa: BLE001
        logger.debug("Attach human_output projections skipped for session=%s", sid, exc_info=True)
    return items


class HumanOutputRegenerateRequest(BaseModel):
    """手动重生成指定轮次人话投影的请求体（JSON 传参避免 ``turn_marker`` 含 ``:``/``#`` 路径冲突）。"""

    turn_marker: str | None = None
    record_id: str | None = None
    force: bool = True


@router.post("/workbench/sessions/{sid}/human-output/regenerate", status_code=202)
async def regenerate_workbench_human_output(
    sid: str,
    req: HumanOutputRegenerateRequest | None = None,
) -> dict[str, Any]:
    """异步重生成指定会话轮次的人话投影（返回 202 Accepted，并发单飞合并，经 WS 推终态）。"""
    from frago.server.services.human_output_service import get_human_output_service
    from frago.session.human_output import (
        compute_raw_sha256,
        read_human_output_snapshot,
        resolve_turn_anchor_records,
    )

    body = req or HumanOutputRegenerateRequest()
    try:
        family = record_reader.detect_family(sid)
    except UnknownSessionFamily as e:
        raise HTTPException(
            status_code=404,
            detail=_safe_error_detail(e, fallback="未找到对应会话。"),
        ) from e

    records = await asyncio.to_thread(record_reader.read_records, sid, 0, 300, True)
    if not records:
        raise HTTPException(status_code=404, detail="该会话暂无可转译的记录。")

    target_marker = (body.turn_marker or "").strip() or None
    target_record_id = (body.record_id or "").strip() or None
    covered_ids: list[str] = []

    if target_marker and not target_record_id:
        _rev, by_marker, _by_rid = read_human_output_snapshot(sid, family)
        existing = by_marker.get(target_marker)
        if existing:
            target_record_id = existing.get("record_id")
            covered_ids = list(existing.get("covered_record_ids") or [])

    if target_record_id:
        rec_by_id = {str(r.id): r for r in records}
        if target_record_id not in rec_by_id:
            raise HTTPException(status_code=404, detail="未找到对应的消息记录。")
        if not covered_ids:
            # 若存在历史旁挂覆盖集合则复用，否则以该条记录自身作为单气泡覆盖集
            _rev, _by_marker, by_rid = read_human_output_snapshot(sid, family)
            existing_by_rid = by_rid.get(target_record_id)
            if existing_by_rid and existing_by_rid.get("covered_record_ids"):
                covered_ids = list(existing_by_rid["covered_record_ids"])
                if not target_marker and existing_by_rid.get("turn_marker"):
                    target_marker = str(existing_by_rid["turn_marker"])
            else:
                covered_ids = [target_record_id]
        id_set = set(covered_ids)
        parts = [
            str((r.payload or {}).get("text") or "").strip()
            for r in records
            if str(r.id) in id_set and str((r.payload or {}).get("text") or "").strip()
        ]
        raw_text = "\n\n".join(parts).strip()
    else:
        target_record_id, covered_ids = resolve_turn_anchor_records(sid, records=records)
        if not target_record_id or not covered_ids:
            raise HTTPException(status_code=400, detail="当前会话末尾没有可转译的代理回复。")
        id_set = set(covered_ids)
        parts = [
            str((r.payload or {}).get("text") or "").strip()
            for r in records
            if str(r.id) in id_set and str((r.payload or {}).get("text") or "").strip()
        ]
        raw_text = "\n\n".join(parts).strip()

    if not raw_text:
        raise HTTPException(status_code=400, detail="目标轮次正文为空，无法转译。")

    if not target_marker:
        target_marker = f"{family}:{target_record_id}:{compute_raw_sha256(raw_text)[:12]}"

    ho_svc = get_human_output_service()
    with contextlib.suppress(RuntimeError):
        ho_svc.set_loop(asyncio.get_running_loop())

    _fut, pending_rev = ho_svc.submit_synthesis(
        session_id=sid,
        family=family,
        turn_marker=target_marker,
        raw_text=raw_text,
        audience="human_direct",
        origin="web",
        record_id=target_record_id,
        covered_record_ids=covered_ids,
        force=bool(body.force),
        records=records,
    )
    return {
        "accepted": True,
        "session_id": sid,
        "turn_marker": target_marker,
        "record_id": target_record_id,
        "covered_record_ids": covered_ids,
        "status": "pending",
        "human_output_rev": pending_rev,
    }


@router.get("/workbench/sessions/{sid}/children")
async def read_workbench_session_children(sid: str) -> dict[str, Any]:
    """探测这场会话的启动来源、派生子会话与运行中子进程。

    同时汇聚 ``session_origin`` 关系账、``async_dispatch`` 异步派发单，以及本机
    tmux 窗格 / ``ps`` 进程树（含外部终端 ``claude --resume <sid>``）三路实况，
    避免详情页看着安静而后台仍有派生任务在运行。
    """
    from frago.server.services import session_children

    try:
        return await asyncio.to_thread(session_children.probe_session_children, sid)
    except UnknownSessionFamily as e:
        raise HTTPException(
            status_code=404,
            detail=_safe_error_detail(e, fallback="未找到对应会话。"),
        ) from e


class RevealPathRequest(BaseModel):
    """要打开的路径。界面一律传绝对路径。"""

    path: str


def _session_directory(sid: str) -> str | None:
    """这场会话自己的工作目录。认不出这场、或它没留下工作目录，都返回 None——
    NEVER 退回当前进程的目录顶替，那等于给任意路径开了口子。

    走 O(1) 单场定位接口（优先读取本体唯一真源 cwd），不触发 ``list_sessions()`` 全量扫描。"""
    return record_reader.get_session_directory(sid)


def _session_root(sid: str) -> str | None:
    """这场会话自己的工作目录，对齐成可比的样子（``~`` 展开、软链与 ``..`` 消掉）。

    认不出这场、或它没留下工作目录，都返回 None——这正是 :func:`_session_directory` 记下
    的那条规矩：相对路径少了一个基准时，NEVER 拿当前进程的目录顶替。"""
    directory = _session_directory(sid)
    if not directory:
        return None
    try:
        return str(Path(os.path.expanduser(directory)).resolve())
    except OSError:
        return None


def _resolve_path(
    path: str, base: str | None
) -> tuple[str | None, Literal["missing-cwd", "path-escaped"] | None]:
    """把路径对齐成可比的样子，并显式区分「缺少会话工作目录」与「越界逃逸」。

    - 绝对路径：展开 ``~`` 后对称 ``resolve()``（兼顾 macOS ``/var`` <-> ``/private/var`` 等软链）。
    - 相对路径：缺失 ``base`` 时返回 ``(None, "missing-cwd")``；拼出并解析软链后不在
      ``base`` 底下时返回 ``(None, "path-escaped")``。
    """
    expanded = os.path.expanduser(path)
    if os.path.isabs(expanded):
        try:
            return str(Path(expanded).resolve()), None
        except OSError:
            return None, "path-escaped"
    if not base:
        return None, "missing-cwd"
    try:
        base_path = Path(base).resolve()
        inside = (base_path / expanded).resolve()
    except OSError:
        return None, "path-escaped"
    if not inside.is_relative_to(base_path):
        return None, "path-escaped"
    return str(inside), None


def _norm(path: str, base: str | None) -> str | None:
    """把路径对齐成可比的样子：``~`` 展开、软链与 ``..`` 消掉。对不上返回 None。"""
    resolved, _ = _resolve_path(path, base)
    return resolved


def _path_rejection_error(path: str, reason: Literal["missing-cwd", "path-escaped"] | None) -> HTTPException:
    if reason == "missing-cwd":
        return HTTPException(
            status_code=403,
            detail=(
                f"Refused: {path} is relative and this session has no working "
                "directory (missing-cwd)"
            ),
        )
    return HTTPException(
        status_code=403,
        detail=(
            f"Refused: {path} resolves outside this session's working "
            "directory (path-escaped)"
        ),
    )


async def _touched(sid: str) -> list[session_files.SessionFile]:
    """这场会话改过的文件。认不出这场会话时翻成 404，别的异常照原样抛。"""
    try:
        return await asyncio.to_thread(session_files.session_files, sid)
    except UnknownSessionFamily as e:
        raise HTTPException(
            status_code=404,
            detail=_safe_error_detail(e, fallback="未找到对应会话。"),
        ) from e


@router.get("/workbench/sessions/{sid}/path")
async def probe_session_path(
    sid: str,
    path: str = Query(..., description="选区里那一段，问它是不是一份真文件"),
) -> dict[str, Any]:
    """这条路径在这台机器上是不是一份真文件：只回答在不在，**不读内容**。

    人在记录流里圈中一段文字，界面先粗筛一遍「这看着像不像一条路径」（纯文本规则，在
    界面那一侧），再拿这里问一句「真有这么一份吗」。判定只有一条：存在且是文件。不看
    内容、不猜扩展名能不能渲染——渲染不了的自然会在打开时按打不开说。

    **相对路径按这场会话自己的工作目录解**（见 :func:`_norm`），与这场会话的文件清单同一
    把尺子：同一个字符串在界面那一侧和清单那一侧永远指到同一份文件。基准缺了、或拼出来
    爬出了工作目录，都算「没有这条路径」，NEVER 退回当前进程的目录顶替。
    """
    base = await asyncio.to_thread(_session_root, sid)
    resolved = await asyncio.to_thread(_norm, path, base)
    if resolved is None:
        return {
            "path": path,
            "resolved": None,
            "exists": False,
            "is_file": False,
            "is_dir": False,
            "size": None,
        }

    target = Path(resolved)
    size: int | None = None
    is_dir = False
    try:
        is_file = target.is_file()
        is_dir = target.is_dir()
        # 字节数一并带上：界面那一侧拿它挡住过大的文件，省得为了一份读不完的东西
        # 先把内容拉下来。
        if is_file:
            size = target.stat().st_size
    except OSError:
        is_file = False
        is_dir = False
    return {
        "path": path,
        "resolved": resolved,
        "exists": target.exists(),
        "is_file": is_file,
        "is_dir": is_dir,
        "size": size,
    }


@router.get("/workbench/sessions/{sid}/files")
async def read_session_files(sid: str) -> list[dict[str, Any]]:
    """这场会话写或改过的文件：路径、新建还是改、动过几次。

    清单从这场会话自己的记录里读出来（见 :mod:`frago.session.session_files`）：经 shell
    命令改的文件哪一家都不留结构化字段，所以它是**下界**不是全集；会话工具自己的临时区
    不算，那些回答不了「它在我项目里改了什么」。
    """
    return [asdict(f) for f in await _touched(sid)]


_PREVIEW_MAX_BYTES = 512 * 1024


async def _listed_target(sid: str, path: str) -> Path:
    """这份文件在磁盘上的位置。「看内容」与「做对照」两条路共用的一套门。

    **只认清单里的路径**：请求的路径与这场会话改过的某一条指向同一份文件才给读，别的一律
    403。这条比「在工作目录底下」更紧——目录名读不到东西，文件内容读得到，所以白名单按
    文件一个个列，不按目录放。

    清单里那些**相对**路径按这场会话自己的工作目录解释（见 :func:`_norm`）：两边同一个
    基准，请求与清单才不会各偏各的。基准缺了、或相对路径爬出了工作目录，都当成「这一条
    解释不了」拒掉，NEVER 退回当前进程的目录。
    """
    base = await asyncio.to_thread(_session_root, sid)
    allowed = {n for f in await _touched(sid) if (n := _resolve_path(f.path, base)[0]) is not None}
    resolved, err_reason = _resolve_path(path, base)
    if resolved is None:
        raise _path_rejection_error(path, err_reason)
    if resolved not in allowed:
        raise HTTPException(
            status_code=403,
            detail=f"Refused: {path} is not a file this session changed",
        )
    return Path(resolved)


def _read_body(target: Path, path: str) -> dict[str, Any]:
    """把这一份读成给界面的那几格。

    过大的（``too-large``）、编码不是文本的（``not-text``）、无权限/不可读的（``unreadable``）
    都不返回内容，而是返回一个准确原因，界面照实写出来，NEVER 悄悄给半份或混为一谈。
    """
    try:
        st = target.stat()
    except (FileNotFoundError, NotADirectoryError) as exc:
        raise HTTPException(status_code=404, detail=f"File is gone: {target}") from exc
    except OSError:
        return {"path": path, "size": 0, "text": None, "reason": "unreadable"}

    if not stat.S_ISREG(st.st_mode):
        raise HTTPException(status_code=404, detail=f"File is gone: {target}")

    size = st.st_size
    if size > _PREVIEW_MAX_BYTES:
        return {"path": path, "size": size, "text": None, "reason": "too-large"}
    try:
        text = target.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return {"path": path, "size": size, "text": None, "reason": "not-text"}
    except OSError:
        return {"path": path, "size": size, "text": None, "reason": "unreadable"}
    return {"path": path, "size": size, "text": text, "reason": None}


async def _read_text(sid: str, path: str) -> dict[str, Any]:
    """取这份文件的正文。门的规矩见 :func:`_listed_target`。"""
    return _read_body(await _listed_target(sid, path), path)


def _descendant_session_ids(sid: str, *, max_depth: int = 8) -> list[str]:
    """通过既有会话血缘真源（session_origin + async_dispatch）解析当前会话的派生后代会话。

    严禁调用 ``record_reader.list_sessions()`` 全量扫盘。
    """
    clean_sid = (sid or "").strip()
    if not clean_sid:
        return []

    children_by_parent: dict[str, list[str]] = {}

    def _add_edge(parent_id: str | None, child_id: str | None) -> None:
        p = (parent_id or "").strip()
        c = (child_id or "").strip()
        if not p or not c or p == c:
            return
        bucket = children_by_parent.setdefault(p, [])
        if c not in bucket:
            bucket.append(c)

    try:
        from frago.session import session_origin

        origin_idx = session_origin.load_origin_index()
        for child_id, parent_id in origin_idx.parents.items():
            _add_edge(parent_id, child_id)
        list_relations = getattr(session_origin, "list_ledger_relations", None)
        if callable(list_relations):
            for rel_item in list_relations():
                if isinstance(rel_item, Mapping):
                    _add_edge(
                        rel_item.get("parent") or rel_item.get("parent_session_id"),
                        rel_item.get("child") or rel_item.get("child_session_id"),
                    )
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取会话关系索引解析派生子会话失败（session=%s）：%s", clean_sid, exc)

    try:
        from frago.session.async_dispatch import list_dispatch_jobs

        for job in list_dispatch_jobs(active_only=False, _reconcile=False):
            _add_edge(getattr(job, "caller_session_id", None), getattr(job, "target_session_id", None))
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取派发单解析派生子会话失败（session=%s）：%s", clean_sid, exc)

    descendants: list[str] = []
    seen: set[str] = {clean_sid}
    queue: list[tuple[str, int]] = [(clean_sid, 0)]
    while queue:
        cur, depth = queue.pop(0)
        if depth >= max_depth:
            continue
        for child in children_by_parent.get(cur, ()):
            if child in seen:
                continue
            seen.add(child)
            descendants.append(child)
            queue.append((child, depth + 1))
    return descendants


def _descendant_touched_paths(sid: str) -> set[str]:
    """收集当前会话所有派生子会话/跨岗会话改动过的已规范化文件路径。"""
    allowed: set[str] = set()
    for child_sid in _descendant_session_ids(sid):
        try:
            child_files = session_files.session_files(child_sid)
        except Exception:  # noqa: BLE001
            continue
        if not child_files:
            continue
        child_base = _session_root(child_sid)
        for item in child_files:
            resolved, _ = _resolve_path(item.path, child_base)
            if resolved is not None:
                allowed.add(resolved)
    return allowed


async def _cited_target(sid: str, path: str) -> Path:
    """Sandboxed read-only target resolution for ``scope=cited`` file/citation previews.

    Allowed only if the resolved file:
    - is NOT a sensitive secret/credential file; AND
    - belongs to one of: session touched files, session working directory, or ``FRAGO_HOME`` (``~/.frago``).
    """
    base = await asyncio.to_thread(_session_root, sid)
    touched_files = await _touched(sid)
    resolved, err_reason = _resolve_path(path, base)
    if resolved is None:
        raise _path_rejection_error(path, err_reason)

    target = Path(resolved)
    if _is_sensitive_cited_path(target, path):
        raise HTTPException(
            status_code=403,
            detail=f"Refused: {path} is a sensitive file (sandbox-denied)",
        )

    allowed_touched = {
        n for f in touched_files if (n := _resolve_path(f.path, base)[0]) is not None
    }
    in_touched = resolved in allowed_touched
    in_session_root = base is not None and (
        resolved == base or target.is_relative_to(Path(base))
    )
    try:
        frago_home = _frago_home_root()
        in_frago_home = target == frago_home or target.is_relative_to(frago_home)
    except OSError:
        in_frago_home = False

    if not (in_touched or in_session_root or in_frago_home):
        in_dispatch_prompt_file = await asyncio.to_thread(
            _is_dispatch_prompt_file_allowed, sid, resolved
        )
        if not (in_dispatch_prompt_file and target.is_file()):
            raise HTTPException(
                status_code=403,
                detail=(
                    f"Refused: {path} resolves outside the session sandbox "
                    "(not touched, outside session cwd and FRAGO_HOME)"
                ),
            )
    return target


def _is_dispatch_prompt_file_allowed(sid: str, resolved_path: str) -> bool:
    """受控白名单：精确命中当前父会话任意关联派遣单的规范化 ``prompt_file`` 路径时放行只读预览。"""
    from frago.session import async_dispatch

    clean_sid = (sid or "").strip()
    if not clean_sid or not resolved_path:
        return False
    for job in async_dispatch.list_dispatch_jobs(
        caller_session_id=clean_sid,
        active_only=False,
        _reconcile=False,
    ):
        pf = getattr(job, "prompt_file", None)
        if not isinstance(pf, str) or not pf.strip():
            continue
        try:
            norm_pf = str(Path(os.path.expanduser(pf.strip())).resolve())
        except OSError:
            continue
        if norm_pf == resolved_path:
            return True
    return False


async def _writable_target(sid: str, path: str) -> Path:
    """统一可写目标判定（PM-RELEASE-20261210-SESSION-FILE-EDIT-GATE-1 · 方案 A）。

    硬拦截（永不可写）：
    - 敏感凭据/密钥文件（``_is_sensitive_cited_path``）；
    - ``FRAGO_HOME`` 下除 ``data/`` 外的内部系统配置、账本、规则与会话原始目录。

    放行范围（满足其一且非硬拦截路径即可写）：
    1. 本会话自身改过的文件；
    2. 本会话派生子会话/同岗分身/跨岗会话改过的文件（经会话血缘真源解析）；
    3. 本会话工作目录（``cwd``）内的常规文本文件；
    4. ``FRAGO_HOME/data/`` 业务产出目录内的常规文本文件。
    """
    base = await asyncio.to_thread(_session_root, sid)
    touched_files = await _touched(sid)
    resolved, err_reason = _resolve_path(path, base)
    if resolved is None:
        raise _path_rejection_error(path, err_reason)

    target = Path(resolved)
    if _is_sensitive_cited_path(target, path):
        raise HTTPException(
            status_code=403,
            detail=f"Refused: {path} is a sensitive file (sandbox-denied)",
        )
    if _is_internal_frago_non_data_path(target):
        raise HTTPException(
            status_code=403,
            detail=f"Refused: {path} is inside internal FRAGO_HOME outside data/ (sandbox-denied)",
        )

    allowed_touched = {
        n for f in touched_files if (n := _resolve_path(f.path, base)[0]) is not None
    }
    in_touched = resolved in allowed_touched
    in_session_root = base is not None and (
        resolved == base or target.is_relative_to(Path(base))
    )
    try:
        data_root = _frago_data_root()
        in_frago_data = target == data_root or target.is_relative_to(data_root)
    except OSError:
        in_frago_data = False

    if in_touched or in_session_root or in_frago_data:
        return target

    descendant_allowed = await asyncio.to_thread(_descendant_touched_paths, sid)
    if resolved in descendant_allowed:
        return target

    raise HTTPException(
        status_code=403,
        detail=(
            f"Refused: {path} is outside writable session sandbox "
            "(not touched by session/descendants, outside session cwd and FRAGO_HOME/data)"
        ),
    )


async def _is_path_writable(sid: str, path: str) -> bool:
    """复用 ``_writable_target`` 唯一真源判定当前会话是否可写该路径。"""
    try:
        await _writable_target(sid, path)
        return True
    except HTTPException:
        return False


class WriteSessionFileRequest(BaseModel):
    """``PUT /workbench/sessions/{sid}/file`` 的请求体：要改的那份文件路径与新正文。"""

    path: str
    text: str


@router.get("/workbench/sessions/{sid}/file")
async def read_session_file(
    sid: str,
    path: str = Query(..., description="要取内容的那一份文件"),
    scope: Literal["touched", "cited"] = Query(
        "touched",
        description="touched=仅本会话改过的文件（默认）；cited=引用溯源/本地链接沙箱只读预览",
    ),
) -> dict[str, Any]:
    """取文件正文，给浮窗/侧栏预览用。默认走 ``touched`` 严格白名单，``scope=cited`` 走沙箱预览，并统一返回 ``writable`` 权威标记。"""
    effective_scope = scope if isinstance(scope, str) else "touched"
    if effective_scope == "cited":
        target = await _cited_target(sid, path)
        body = await asyncio.to_thread(_read_body, target, path)
    else:
        body = await _read_text(sid, path)
    body["writable"] = body.get("text") is not None and await _is_path_writable(sid, path)
    return body


# 对照最多摆这么多行。两列并排，行数再往上没人会一行行看了；而算对齐要两边都在手上，
# 这个数也顺带挡住了把一份几万行的文件塞进浏览器的那种请求。
_DIFF_MAX_LINES = 3000


async def _compute_file_diff(
    sid: str, listed: Path, current: dict[str, Any]
) -> dict[str, Any]:
    """根据当前文件内容与上一版（git HEAD 或会话内编辑前快照）计算对齐后的左右对照行。

    人类给的那个相对路径不再单独收一个形参：``current`` 里已经带着它，收两份迟早会分叉。
    """
    body: dict[str, Any] = {
        "path": current["path"],
        "size": current["size"],
        "reason": current["reason"],
        "before": None,
        "source": None,
        "rows": None,
    }
    if current["text"] is None:
        # 现在这一份就读不出来（太大、不是文本）：没有可对照的东西，界面照 `/file` 那套说。
        return body
    after = current["text"]
    if after.count("\n") + 1 > _DIFF_MAX_LINES:
        body["reason"] = "too-many-lines"
        return body

    before = await asyncio.to_thread(
        file_history.before_at_head, str(listed), max_bytes=_PREVIEW_MAX_BYTES
    )
    body["before"] = before.reason
    body["source"] = before.source
    if before.text is None:
        # 若 git HEAD 没有上一版（如不在 git 仓库里或本会话新建未提交），但人类在本会话中
        # 通过 Edit 保存过该文件，则拿首次编辑前的快照作为左边基线，展示最新修改对比。
        edit_baseline = file_history.get_edit_baseline(sid, str(listed))
        if edit_baseline is not None:
            if edit_baseline.count("\n") + 1 > _DIFF_MAX_LINES:
                body["reason"] = "too-many-lines"
                return body
            body["before"] = None
            body["source"] = file_history.EDIT_BASELINE_SOURCE
            body["rows"] = await asyncio.to_thread(file_history.diff_rows, edit_baseline, after)
            return body
        # 没有左边：整份当新增摆，左边整列空着。为什么没有写在 `before` 那一格上。
        body["rows"] = file_history.added_rows(after)
        return body
    if before.text.count("\n") + 1 > _DIFF_MAX_LINES:
        body["reason"] = "too-many-lines"
        return body
    body["rows"] = await asyncio.to_thread(file_history.diff_rows, before.text, after)
    return body


@router.put("/workbench/sessions/{sid}/file")
async def write_session_file(sid: str, request: WriteSessionFileRequest) -> dict[str, Any]:
    """保存人类在 FileViewer Edit 模式中修改的文本文件，并返回最新内容与最新版本比较结果。"""
    listed = await _writable_target(sid, request.path)
    encoded = request.text.encode("utf-8")
    if len(encoded) > _PREVIEW_MAX_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"File content exceeds {_PREVIEW_MAX_BYTES} bytes",
        )

    def _save_and_read() -> dict[str, Any]:
        if listed.is_file():
            try:
                old_text = listed.read_text(encoding="utf-8")
                file_history.record_edit_baseline(sid, str(listed), old_text)
            except (UnicodeDecodeError, OSError):
                pass
        listed.parent.mkdir(parents=True, exist_ok=True)
        listed.write_text(request.text, encoding="utf-8")
        return _read_body(listed, request.path)

    current = await asyncio.to_thread(_save_and_read)
    current["writable"] = current.get("text") is not None
    diff = await _compute_file_diff(sid, listed, current)
    return {
        **current,
        "diff": diff,
    }


@router.get("/workbench/sessions/{sid}/file/diff")
async def read_session_file_diff(
    sid: str,
    path: str = Query(..., description="要看改动的那一份文件（本会话改动或安全可写沙箱内文件）"),
) -> dict[str, Any]:
    """这份文件「改动之前」与「现在」对齐好的两列，给浮窗的 Changes 那一档用。

    左边那一侧取自 **git 的 HEAD**（为什么是它、它不是什么，都写在
    :mod:`frago.server.services.file_history` 的模块说明里）。取不到左边时 `before` 说出
    缘由（`new` 是这一场新建的、`not-git` 是它不在仓库里），界面照实写，NEVER 把「不知道」
    装成「新建的」。

    对齐在服务端算：左边那一侧本来就只有这里有。`rows` 每一行是一对格子，左边空着表示那一行
    这一侧没有东西（整行删掉、或整份都是新增）。

    门与 `/file` 写入保持一致（先认本会话改动清单，否则走 :func:`_writable_target`）；拿到的是
    **解析好的绝对路径**，左边那一侧也照它去 git 里取——拿请求里那个相对的原样去取，git 会按
    服务进程的目录算，摆出来的又是另一个文件的历史。
    """
    try:
        listed = await _listed_target(sid, path)
    except HTTPException as exc:
        if exc.status_code != 403:
            raise
        listed = await _writable_target(sid, path)
    current = await asyncio.to_thread(_read_body, listed, path)
    return await _compute_file_diff(sid, listed, current)


def _inside_frago_data(target: str) -> bool:
    """产物目录（``FRAGO_HOME/data``）下的真实路径。

    宪法要求运行时数据与产出物落入 ``~/.frago/data/<project>/``，而图片、PDF、脚本产物等
    往往经由命令或脚本生成、不在 Write/Edit 的结构化工具记录里；在会话详情里点「打开所在目录」
    应当允许直接定位这些产物。
    """
    try:
        data_root = _frago_data_root()
        return target == str(data_root) or Path(target).is_relative_to(data_root)
    except OSError:
        return False


@router.post("/workbench/sessions/{sid}/reveal")
async def reveal_session_path(sid: str, request: RevealPathRequest) -> dict[str, Any]:
    """在系统文件管理器里打开这个路径：是文件就选中它，是目录就打开它。

    **只认三处**：这场会话自己的工作目录底下的东西、``~/.frago/data`` 下的产物，以及它改过
    的那些文件。路径由页面给过来，服务端不校验就成了一个「随便开哪个目录」的口子；会话详情里
    这个按钮挨着本会话改过的文件与产出物，够不着那之外的地方。

    跨平台怎么开在 :meth:`~frago.server.services.system_service.SystemService.reveal_or_open`
    里，本模块不重复一遍平台判断。
    """
    base = await asyncio.to_thread(_session_root, sid)
    target, err_reason = _resolve_path(request.path, base)
    if target is None:
        raise _path_rejection_error(request.path, err_reason)
    inside_root = base is not None and (target == base or Path(target).is_relative_to(base))
    inside_data = _inside_frago_data(target)
    if (
        not inside_root
        and not inside_data
        and target not in {n for f in await _touched(sid) if (n := _resolve_path(f.path, base)[0]) is not None}
    ):
        raise HTTPException(
            status_code=403,
            detail=f"Refused: {target} is neither in this session's working directory nor a file it changed",
        )
    if not Path(target).exists():
        raise HTTPException(status_code=404, detail=f"Path does not exist: {target}")

    try:
        if Path(target).is_dir():
            await asyncio.to_thread(SystemService.open_directory, target)
        else:
            await asyncio.to_thread(SystemService.reveal_or_open, target, True)
    except UnsupportedPlatformError as e:
        raise HTTPException(
            status_code=501,
            detail=_safe_error_detail(e, fallback="当前操作系统暂不支持直接打开文件管理器。"),
        ) from e
    except (subprocess.CalledProcessError, OSError) as e:
        logger.warning("workbench reveal failed (sid=%s, target=%s): %s", sid, target, e, exc_info=True)
        raise HTTPException(
            status_code=500,
            detail="无法在文件管理器中打开该路径，请确认目录权限后重试。",
        ) from e

    return {"status": "ok", "opened": target}


@router.get("/workbench/search")
async def search_workbench_sessions(
    q: str = Query(..., min_length=1, description="要找的一句话，照人话写，不必是关键词"),
    top: int = Query(20, ge=1, le=50, description="最多报几场"),
) -> dict[str, Any]:
    """搜会话，与 ``frago session search`` 是同一条路：模型先把这句话摊成一组关键词，再扫遍
    ``~/.frago/sessions`` 的会话备份，按命中的不同关键词数排序。

    界面与命令行必须搜出同一批结果——人在终端里搜到过的那一场，在网页上换个入口就该还在，
    所以这里不另写检索，只把 :func:`frago.session.search.search_sessions` 的结果原样交出去。

    一趟里模型扩展要十几秒，界面据此只在人按下回车时才发，不边敲边搜。

    ``warnings`` 里是这一趟没做全的地方（扩展失败退回原句切词、有几场只剩加工副本）。
    **NEVER 把它当可选字段丢掉**——做不全却不说，等于谎报覆盖面。
    """
    result = await asyncio.to_thread(session_search.search_sessions, q, top=top)
    return asdict(result)


@router.get("/workbench/pins")
async def list_workbench_pins() -> dict[str, list[str]]:
    """当前置顶了哪几场，最近置顶的在最前。

    只回编号，不回会话本身：清单那一条接口已经把每场的标题、状态、摘要都取齐了，这里
    再回一份等于同一份数据摆两处，迟早各说各的。界面拿编号去清单里对号入座。

    名单里的编号**不与清单核对**。会话档案随时可能被删或被滚删，核对过的名单会因为
    一次滚删悄悄变短，而人根本不知道自己的置顶被清了。
    """
    return {"pinned": await asyncio.to_thread(workbench_pins.list_pins)}


@router.put("/workbench/pins/{sid}")
async def pin_workbench_session(sid: str) -> dict[str, list[str]]:
    """把这场会话置顶，回置顶后的完整名单。

    回整份名单而不是"成功"：置顶会改次序（已经在名单里的会被挪到最前），只说一句成功
    的话，界面得自己猜新次序长什么样，猜错就是两边不一致。

    **不设数量上限。** 上限是替人做决定，而左栏本来就是窗口化渲染，多几行不额外花什么。

    编号三家的形状都不像时回 404：置顶一个不存在的编号，名单里会永远躺着一行谁都对不
    上的记录。
    """
    try:
        record_reader.detect_family(sid)
    except UnknownSessionFamily as e:
        raise HTTPException(
            status_code=404,
            detail=_safe_error_detail(e, fallback="未找到对应会话。"),
        ) from e
    try:
        pinned = await asyncio.to_thread(workbench_pins.pin, sid)
    except ValueError as e:
        raise HTTPException(
            status_code=400,
            detail=_safe_error_detail(e, fallback="置顶参数无效。"),
        ) from e
    _invalidate_session_rows_cache()
    return {"pinned": pinned}


@router.delete("/workbench/pins/{sid}")
async def unpin_workbench_session(sid: str) -> dict[str, list[str]]:
    """取消置顶，回剩下的名单。

    本来就不在名单里也回 200：这条接口承诺的是"结束时它不在名单里"，那个结果已经成立。
    为此回 404 只会让界面在连点两下时弹一句没有意义的报错。同理，这里**不校验编号属于
    哪一家**——不管什么形状，把它从名单里去掉都是对的。
    """
    pinned = await asyncio.to_thread(workbench_pins.unpin, sid)
    _invalidate_session_rows_cache()
    return {"pinned": pinned}


class FilePinBody(BaseModel):
    path: str
    is_dir: bool = False


class FilePinMergeBody(BaseModel):
    pins: list[FilePinBody]


class RecipeAppPinBody(BaseModel):
    id: str


class RecipeAppPinMergeBody(BaseModel):
    pins: list[str]


@router.get("/workbench/file-pins")
async def list_workbench_file_pins() -> dict[str, list[dict[str, Any]]]:
    """Files 菜单下固定的目录与文件清单（后端 ~/.frago/workbench_pins.json 真源）。"""
    return {"pins": await asyncio.to_thread(workbench_pins.list_file_pins)}


@router.put("/workbench/file-pins")
async def put_workbench_file_pin(body: FilePinBody) -> dict[str, list[dict[str, Any]]]:
    """将绝对路径固定到 Files 菜单下（幂等），返回完整清单。"""
    try:
        pins = await asyncio.to_thread(workbench_pins.pin_file, body.path, body.is_dir)
    except ValueError as e:
        raise HTTPException(
            status_code=400,
            detail=_safe_error_detail(e, fallback="固定文件路径参数无效。"),
        ) from e
    return {"pins": pins}


@router.delete("/workbench/file-pins")
async def delete_workbench_file_pin(path: str = Query(...)) -> dict[str, list[dict[str, Any]]]:
    """取消 Files 菜单下的某项固定（幂等），返回剩下的完整清单。"""
    return {"pins": await asyncio.to_thread(workbench_pins.unpin_file, path)}


@router.post("/workbench/file-pins/merge")
async def merge_workbench_file_pins(body: FilePinMergeBody) -> dict[str, list[dict[str, Any]]]:
    """首次迁移或合并本地缓存中的固定文件/目录，忽略非绝对路径并返回合并后清单。"""
    items = [{"path": item.path, "is_dir": item.is_dir} for item in body.pins]
    pins = await asyncio.to_thread(workbench_pins.merge_file_pins, items)
    return {"pins": pins}


@router.get("/workbench/recipe-app-pins")
async def list_workbench_recipe_app_pins() -> dict[str, list[str]]:
    """Recipes 菜单下已打开的配方 UI 清单（后端 ~/.frago/workbench_pins.json 真源）。"""
    return {"pins": await asyncio.to_thread(workbench_pins.list_recipe_app_pins)}


@router.put("/workbench/recipe-app-pins")
async def put_workbench_recipe_app_pin(body: RecipeAppPinBody) -> dict[str, Any]:
    """固定某个配方 UI：同配方已存在时返回既有条目（kept），不新增或覆写槽位。"""
    try:
        kept, pins = await asyncio.to_thread(workbench_pins.pin_recipe_app, body.id)
    except ValueError as e:
        raise HTTPException(
            status_code=400,
            detail=_safe_error_detail(e, fallback="配方应用编号无效。"),
        ) from e
    return {"kept": kept, "pins": pins}


@router.delete("/workbench/recipe-app-pins")
async def delete_workbench_recipe_app_pin(id: str = Query(...)) -> dict[str, list[str]]:
    """摘掉 Recipes 菜单下的已打开配方 UI（幂等），返回剩下的完整清单。"""
    return {"pins": await asyncio.to_thread(workbench_pins.unpin_recipe_app, id)}


@router.post("/workbench/recipe-app-pins/merge")
async def merge_workbench_recipe_app_pins(body: RecipeAppPinMergeBody) -> dict[str, list[str]]:
    """首次迁移或合并本地缓存中的已打开配方 UI，返回合并后完整清单。"""
    pins = await asyncio.to_thread(workbench_pins.merge_recipe_app_pins, body.pins)
    return {"pins": pins}


@router.get("/workbench/views")
async def list_workbench_views() -> dict[str, dict[str, int]]:
    """每场会话你上次点开它的毫秒时刻。没点开过的不在里面。

    左栏拿它与清单里「最后一句回复的时刻」相比，判这一场有没有你还没看过的新回复。
    """
    return {"viewed": await asyncio.to_thread(workbench_views.list_views)}


@router.put("/workbench/views/{sid}")
async def mark_workbench_viewed(sid: str) -> dict[str, Any]:
    """记下此刻点开了这场会话。

    时刻由服务端取而不收页面给的：它要和会话记录里的时刻比大小，两边必须出自同一个钟。

    编号三家的形状都不像时回 404：记录里躺一行谁都对不上的编号，从此没人清得掉。
    """
    try:
        record_reader.detect_family(sid)
    except UnknownSessionFamily as e:
        raise HTTPException(
            status_code=404,
            detail=_safe_error_detail(e, fallback="未找到对应会话。"),
        ) from e
    try:
        return await asyncio.to_thread(workbench_views.mark_viewed, sid)
    except ValueError as e:
        raise HTTPException(
            status_code=400,
            detail=_safe_error_detail(e, fallback="记录查看状态失败，参数无效。"),
        ) from e


@router.get("/workbench/today")
async def list_workbench_today() -> dict[str, object]:
    """今天从 timeline 捡回来用的会话编号，外加今天是哪一天。

    左栏的口径是「今天有过真正回复的会话」，这份名单是那之外的唯一例外：人今天还要接着
    用的旧会话，从 timeline 里捡回来，当天留在左栏。

    回 ``today`` 而不只是编号，是因为**过期判定以服务端为准**：页面那边的钟快一天慢一天
    时，界面至少能从这一格看出服务端认为今天是哪天。

    名单里的编号**不与清单核对**——与置顶同一个理由，一次滚删不该悄悄撤销人捡它的动作。
    """
    return await asyncio.to_thread(workbench_today.snapshot)


@router.put("/workbench/today/{sid}")
async def pick_workbench_today(sid: str) -> dict[str, object]:
    """把这场旧会话捡到今天，回今天的完整名单。

    编号三家的形状都不像时回 404：捡一场不存在的会话，名单里会躺一条谁都对不上的记录。
    有效期只有今天——第二天它若没有真的动静，自然就不在名单里了。
    """
    try:
        record_reader.detect_family(sid)
    except UnknownSessionFamily as e:
        raise HTTPException(
            status_code=404,
            detail=_safe_error_detail(e, fallback="未找到对应会话。"),
        ) from e
    try:
        await asyncio.to_thread(workbench_today.pick, sid)
    except ValueError as e:
        raise HTTPException(
            status_code=400,
            detail=_safe_error_detail(e, fallback="会话编号无效，无法加入今日列表。"),
        ) from e
    _invalidate_session_rows_cache()
    return await asyncio.to_thread(workbench_today.snapshot)


@router.delete("/workbench/today/{sid}")
async def unpick_workbench_today(sid: str) -> dict[str, object]:
    """把这场会话从今天的名单里去掉，回剩下的。

    本来就不在名单里也回 200：这条接口承诺的是"结束时它不在今天的名单里"。这里不校验
    编号属于哪一家——不管什么形状，把它从名单里去掉都是对的。
    """
    await asyncio.to_thread(workbench_today.unpick, sid)
    _invalidate_session_rows_cache()
    return await asyncio.to_thread(workbench_today.snapshot)


def _groups_payload(state: dict[str, Any], job: dict[str, Any] | None = None) -> dict[str, Any]:
    """分组的对外形状：整份分组，外加 AI 分组那一趟走到哪了。每条接口都回这一份。"""
    return {**state, "ai_job": job if job is not None else workbench_groups.job_state()}


@router.get("/workbench/groups")
async def list_workbench_groups() -> dict[str, Any]:
    """有哪些标签、每个标签下挂哪些会话编号，外加 AI 分组的进度。

    与置顶一样只回编号：会话本身由清单那条接口给，界面拿编号去对号入座。编号**不与清单
    核对**——Claude Code 清理掉原文件的会话备份里还在，一核对就会被悄悄踢出分组。
    """
    return _groups_payload(await asyncio.to_thread(workbench_groups.load))


class CreateTagRequest(BaseModel):
    name: str


@router.post("/workbench/groups/tags")
async def create_workbench_tag(request: CreateTagRequest) -> dict[str, Any]:
    """人建一个标签。重名回 409：两个同名分区，人分不清该往哪个里放。"""
    try:
        state = await asyncio.to_thread(workbench_groups.create_tag, request.name)
    except FileExistsError as e:
        raise HTTPException(
            status_code=409,
            detail=_safe_error_detail(e, fallback="同名分组标签已存在。"),
        ) from e
    except ValueError as e:
        raise HTTPException(
            status_code=400,
            detail=_safe_error_detail(e, fallback="分组标签名称无效。"),
        ) from e
    return _groups_payload(state)


@router.delete("/workbench/groups/tags/{tag_id}")
async def delete_workbench_tag(tag_id: str) -> dict[str, Any]:
    """删一个标签，里面的会话回到未分组。本来就没有也回 200。"""
    return _groups_payload(await asyncio.to_thread(workbench_groups.delete_tag, tag_id))


class AssignRequest(BaseModel):
    """``tag_id`` 为 null 就是移出分组。"""

    tag_id: str | None = None


@router.put("/workbench/groups/sessions/{sid}")
async def assign_workbench_session(sid: str, request: AssignRequest) -> dict[str, Any]:
    """把这场会话放进某个组（从原来那组搬走），或移出分组。

    编号三家的形状都不像时回 404，标签不存在也回 404：分组里躺一行谁都对不上的记录，
    从此没人清得掉。
    """
    try:
        record_reader.detect_family(sid)
    except UnknownSessionFamily as e:
        raise HTTPException(
            status_code=404,
            detail=_safe_error_detail(e, fallback="未找到对应会话。"),
        ) from e
    try:
        state = await asyncio.to_thread(workbench_groups.assign, sid, request.tag_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=f"没有这个标签：{request.tag_id}") from e
    except ValueError as e:
        raise HTTPException(
            status_code=400,
            detail=_safe_error_detail(e, fallback="分组归属参数无效。"),
        ) from e
    return _groups_payload(state)


@router.post("/workbench/groups/ai")
async def start_workbench_ai_grouping() -> dict[str, Any]:
    """让 AI 把还没分组的主会话归进标签。在后台跑，立刻回进度，页面轮询取分组看它走到哪。

    已经在跑就不再起第二趟，照样回当前进度。
    """
    cards = await asyncio.to_thread(record_reader.list_sessions)
    job = workbench_groups.start_ai_grouping(cards)
    return _groups_payload(await asyncio.to_thread(workbench_groups.load), job)


class StructuredHTTPException(HTTPException):
    """携带顶层结构化字段（如 ``block_reason`` / ``error_kind``）的受控 HTTP 异常。

    由 ``app.py`` 的统一 ``StarletteHTTPException`` 处理器解包为顶层 JSON 响应；
    保持异常冒泡语义，确保内部直调方（如 ``routes/decisions.py``）绝不会把 409 响应误判为发送成功。
    """

    def __init__(
        self,
        *,
        status_code: int,
        detail: str,
        payload: dict[str, Any],
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(status_code=status_code, detail=detail, headers=headers)
        self.payload = payload


_COLD_START_409_KINDS: frozenset[str] = frozenset(
    {
        "session_record_missing",
        "startup_auth_or_trust_blocked",
        "startup_process_exited",
    }
)
# 本体 reason_code → HTTP 409 error_kind 向后兼容映射（拆除本地三套手写正则，统一消费本体单一真源）
_REASON_CODE_TO_409_ERROR_KIND: dict[str, str] = {
    "startup_session_missing": "session_record_missing",
    "startup_auth_required": "startup_auth_or_trust_blocked",
    "startup_trust_required": "startup_auth_or_trust_blocked",
    "startup_process_exited": "startup_process_exited",
    "startup_onboarding_required": "startup_onboarding_required",
    "startup_modal_blocked": "startup_modal_blocked",
    "startup_single_writer_locked": "startup_single_writer_locked",
    "startup_quota_or_billing_blocked": "startup_quota_or_billing_blocked",
    "kernel_unavailable": "kernel_unavailable",
    "startup_not_ready": "startup_not_ready",
}


def _raise_structured_409(
    *,
    error_kind: str,
    raw_detail: str,
    block_reason: str | None = None,
    reason_code: str | None = None,
    detail_override: str | None = None,
    cause: BaseException | None = None,
) -> Any:
    """统一构造受控 HTTP 409 + {detail, block_reason, error_kind[, reason_code]}，保留 HTTPException 冒泡链路。"""
    friendly = (
        detail_override.strip()
        if isinstance(detail_override, str) and detail_override.strip()
        else session_send.sanitize_user_facing_error(raw_detail)
    )
    payload: dict[str, Any] = {
        "detail": friendly,
        "block_reason": block_reason,
        "error_kind": error_kind,
    }
    if reason_code:
        payload["reason_code"] = reason_code
    exc = StructuredHTTPException(
        status_code=409,
        detail=friendly,
        payload=payload,
    )
    if cause is not None:
        raise exc from cause
    raise exc


def _raise_tmux_startup_http_error(
    exc: TmuxStartupError,
    *,
    sid: str,
    route_label: str,
) -> Any:
    """统一经本体诊断入口将冷启动期 TmuxStartupError 映射为受控 HTTP 409（含精准 reason_code）。"""
    from frago.ontology import classify_launch_failure_reason, render_startup_failure_notice

    reason_code = classify_launch_failure_reason(exc)
    error_kind = _REASON_CODE_TO_409_ERROR_KIND.get(reason_code, "startup_not_ready")
    # 传入 kernel_display_name=None 保持中立「代理」措辞，严禁向 409 响应泄露底层内核名或 session UUID
    notice = render_startup_failure_notice(
        reason_code,
        surface="webui_workbench",
        kernel_display_name=None,
    )
    logger.warning(
        "workbench %s TmuxStartupError (sid=%s, reason_code=%s, error_kind=%s): %s",
        route_label,
        sid,
        reason_code,
        error_kind,
        exc,
    )
    _raise_structured_409(
        error_kind=error_kind,
        raw_detail=error_kind,
        block_reason=None,
        reason_code=reason_code,
        detail_override=notice,
        cause=exc,
    )


def _raise_tmux_send_http_error(
    exc: TmuxSendError,
    *,
    sid: str,
    route_label: str,
) -> Any:
    """按放行单将驱动拒发与冷启动失败映射为结构化 HTTP 409 异常（保留 HTTPException 冒泡并补充 reason_code）。"""
    from frago.ontology import classify_launch_failure_reason

    err_kind = str(getattr(exc, "error_kind", "other") or "other").strip().lower()
    reason_code = classify_launch_failure_reason(exc)
    friendly = session_send.sanitize_user_facing_error(str(exc))
    logger.warning(
        "workbench %s TmuxSendError (sid=%s, kind=%s, reason_code=%s): %s",
        route_label,
        sid,
        err_kind,
        reason_code,
        exc,
    )
    if err_kind == "busy":
        raise StructuredHTTPException(
            status_code=409,
            detail=friendly,
            payload={
                "detail": friendly,
                "block_reason": "running",
                "error_kind": "busy",
                "reason_code": reason_code,
            },
        ) from exc
    if err_kind == "view_drifted":
        raise StructuredHTTPException(
            status_code=409,
            detail=friendly,
            payload={
                "detail": friendly,
                "block_reason": "submit_view_drifted",
                "error_kind": "view_drifted",
                "reason_code": reason_code,
            },
        ) from exc
    if err_kind == "submit_unconfirmed":
        raise StructuredHTTPException(
            status_code=409,
            detail=friendly,
            payload={
                "detail": friendly,
                "block_reason": None,
                "error_kind": "submit_unconfirmed",
                "reason_code": reason_code,
            },
        ) from exc
    if err_kind in _COLD_START_409_KINDS:
        from frago.ontology import STARTUP_FAILURE_NOTICES, render_startup_failure_notice

        # 当冷启动命中细粒度本体原因码（如首启引导/单写者锁/配额）时按 reason_code 精准渲染，
        # 保持 detail 与 reason_code 完全一致，且绝不泄露内核标识或 session UUID。
        if (
            err_kind == "startup_auth_or_trust_blocked"
            and reason_code in STARTUP_FAILURE_NOTICES
        ):
            canonical_detail = render_startup_failure_notice(
                reason_code,
                surface="webui_workbench",
                kernel_display_name=None,
            )
        else:
            canonical_detail = session_send.sanitize_user_facing_error(err_kind)
        raise StructuredHTTPException(
            status_code=409,
            detail=canonical_detail,
            payload={
                "detail": canonical_detail,
                "block_reason": None,
                "error_kind": err_kind,
                "reason_code": reason_code,
            },
        ) from exc
    raise HTTPException(status_code=500, detail=f"没发出去：{friendly}") from exc


class SendRequest(BaseModel):
    """``POST /workbench/sessions/{sid}/send`` 的请求体。

    ``images`` 与 ``documents`` 都是可选附件，内容以 base64 传上来，落盘后其绝对路径
    被拼进投给 agent 的提示词。浏览器读不到本机文件的真实路径（那是浏览器的安全边界，
    拖拽也拿不到），所以只能走这条"内容上传、路径下发"的路——agent 拿到的是一条它
    真的打得开的服务端路径。允许 text 为空但带附件。

    ``skills`` 是人在输入框里敲 ``/`` 挑中的 skill 名（``/api/skills`` 里的 ``name``），
    服务端把它们的文档全文嵌进这句话前面（见 ``_with_skills``）。只挑 skill、不写字也能发。

    ``cwd`` 只在页面**新建**一场会话时给：那个编号是页面自己 mint 的，还没有任何
    记录，所以读不出目录。已经有记录的会话一律以档案里记着的目录为准。

    ``wait`` 为假时只排队不等答：判完落点就回 ``status: "queued"``。虚拟桌面上的人类
    输入行走这条路——人追加的那句话要排进主 agent 的队列，而主 agent 那一轮可能还要
    跑几十分钟。
    """

    text: str = ""
    images: list[str] = []
    documents: list[Document] = []
    skills: list[str] = []
    employees: list[str] = []
    cwd: str | None = None
    wait: bool = True
    card_record_id: str | None = None
    card_session_id: str | None = None
    client_intent_id: str | None = None


def _apply_employees_and_skills(
    base_prompt: str,
    user_text: str,
    skills: list[str],
    employees: list[str],
) -> tuple[str, list[str]]:
    """把 `@` 挑中的员工语境块、岗位自带技能与 `/` 挑中的技能依次合并进提示词。"""
    effective_skills: list[str] = []
    cleaned_employees: list[str] = []
    for emp_id in employees or []:
        cid = str(emp_id or "").strip()
        if cid and cid not in cleaned_employees:
            cleaned_employees.append(cid)
            try:
                rec = get_post(cid)
            except ValueError as e:
                raise HTTPException(
                    status_code=400,
                    detail=_safe_error_detail(e, fallback="员工编号格式不正确。"),
                ) from e
            if rec is None:
                raise HTTPException(status_code=400, detail=f"员工编号 '{cid}' 不存在")
            for sk in rec.skills:
                csk = str(sk).strip()
                if csk and csk not in effective_skills:
                    effective_skills.append(csk)
    for sk in skills or []:
        csk = str(sk).strip()
        if csk and csk not in effective_skills:
            effective_skills.append(csk)
    prompt = base_prompt
    for cid in reversed(cleaned_employees):
        prompt = _with_employee_context(prompt, cid)
    prompt = _with_skills(prompt, effective_skills, user_text)
    return prompt, effective_skills


def _rec_attr(rec: Any, key: str, default: Any = None) -> Any:
    if isinstance(rec, Mapping):
        return rec.get(key, default)
    return getattr(rec, key, default)


def _snapshot_send_tail_baseline(session_id: str) -> dict[str, Any]:
    """发信前轻量采样会话尾部基线，供超时/异常时核验消息是否已真实落盘及区分发信前后的新卡片。"""
    baseline: dict[str, Any] = {
        "max_seq": 0,
        "last_id": None,
        "record_ids": set(),
        "card_ids": set(),
        "had_unanswered_card": False,
        "human_reply_count": 0,
    }
    with contextlib.suppress(Exception):
        recs = list(record_reader.read_records(session_id, tail=True, limit=24) or ())
        if not recs:
            return baseline
        baseline["max_seq"] = max((int(_rec_attr(r, "seq", 0) or 0) for r in recs), default=0)
        last_id = str(_rec_attr(recs[-1], "id", "") or "").strip()
        baseline["last_id"] = last_id or None
        baseline["record_ids"] = {
            str(_rec_attr(r, "id", "") or "").strip()
            for r in recs
            if str(_rec_attr(r, "id", "") or "").strip()
        }
        trailing = workbench_queue.extract_trailing_unanswered_cards(recs)
        baseline["had_unanswered_card"] = bool(trailing)
        baseline["card_ids"] = {
            str(_rec_attr(c, "id", "") or "").strip()
            for c in trailing
            if str(_rec_attr(c, "id", "") or "").strip()
        }
        baseline["human_reply_count"] = sum(
            1 for r in recs if workbench_queue.is_human_reply_record(r)
        )
    return baseline


def _records_after_baseline(
    recs: Sequence[Any], baseline: Mapping[str, Any]
) -> list[Any]:
    base_max_seq = int(baseline.get("max_seq") or 0)
    base_last_id = baseline.get("last_id")
    base_ids: set[str] = set(baseline.get("record_ids") or ())
    if base_last_id:
        for idx in range(len(recs) - 1, -1, -1):
            if str(_rec_attr(recs[idx], "id", "") or "").strip() == base_last_id:
                return list(recs[idx + 1 :])
    newer: list[Any] = []
    for r in recs:
        r_seq = int(_rec_attr(r, "seq", 0) or 0)
        r_id = str(_rec_attr(r, "id", "") or "").strip()
        if (base_max_seq > 0 and r_seq > base_max_seq) or (r_id and r_id not in base_ids):
            newer.append(r)
    return newer


def _extract_human_reply_text(rec: Any) -> str:
    payload = _rec_attr(rec, "payload") or {}
    if not isinstance(payload, Mapping):
        return ""
    kind = str(_rec_attr(rec, "kind") or "")
    if kind == "user.say":
        val = payload.get("text")
        return val if isinstance(val, str) else ""
    if kind == "context.inject":
        val = payload.get("body")
        return val if isinstance(val, str) else ""
    return ""


def _verify_message_landed_after_error(
    session_id: str,
    baseline: Mapping[str, Any],
    sent_text: str,
    *,
    is_card_answer: bool,
    submitted_confirmed: bool,
) -> bool:
    """发信等待期发生超时或异常后，双源核验本条消息是否已真实落盘。"""
    if submitted_confirmed:
        return True
    try:
        recs = list(record_reader.read_records(session_id, tail=True, limit=24) or ())
    except Exception:  # noqa: BLE001
        return False
    if not recs:
        return False
    delta = _records_after_baseline(recs, baseline)
    if not delta:
        return False
    human_replies = [r for r in delta if workbench_queue.is_human_reply_record(r)]
    if not human_replies:
        return False
    if is_card_answer:
        if any(workbench_queue.is_card_answer_record(r) for r in human_replies):
            return True
        if baseline.get("had_unanswered_card") and not workbench_queue.extract_trailing_unanswered_cards(
            recs
        ):
            return True
    needle = " ".join((sent_text or "").strip().split())
    if not needle:
        return True
    snippet = needle[:48]
    for r in human_replies:
        body = " ".join(_extract_human_reply_text(r).strip().split())
        if snippet in body or (body and body in needle):
            return True
    return False


def _probe_post_send_runtime_state(
    session_id: str,
    baseline: Mapping[str, Any],
    *,
    is_timeout: bool = False,
    is_interrupt: bool = False,
) -> dict[str, Any]:
    """发信落盘或整轮返回后，结合实时忙态与基线后增量记录推导权威轻量状态切片。"""
    if is_interrupt or is_timeout:
        return {"need_decision": False, "running": True, "status": "running"}

    is_busy = False
    with contextlib.suppress(Exception):
        is_busy = bool(workbench_queue.is_session_busy(session_id))
    if is_busy:
        return {"need_decision": False, "running": True, "status": "running"}

    has_new_card = False
    has_new_agent_reply = False
    with contextlib.suppress(Exception):
        recs = list(
            record_reader.read_records(
                session_id, tail=True, limit=DECISION_TAIL_SCAN_LIMIT
            )
            or ()
        )
        delta = _records_after_baseline(recs, baseline)
        if delta:
            has_new_agent_reply = any(
                str(_rec_attr(r, "kind") or "") == "agent.say"
                and not _rec_attr(r, "agent_path")
                for r in delta
            )
            trailing_after = workbench_queue.extract_trailing_unanswered_cards(recs)
            base_card_ids: set[str] = set(baseline.get("card_ids") or ())
            base_max_seq = int(baseline.get("max_seq") or 0)
            for card_rec in trailing_after:
                cid = str(_rec_attr(card_rec, "id", "") or "").strip()
                cseq = int(_rec_attr(card_rec, "seq", 0) or 0)
                if (cid and cid not in base_card_ids) or (
                    base_max_seq > 0 and cseq > base_max_seq
                ):
                    has_new_card = True
                    break

    if has_new_card:
        return {"need_decision": True, "running": False, "status": "done"}
    if has_new_agent_reply:
        return {"need_decision": False, "running": False, "status": "done"}
    return {"need_decision": False, "running": True, "status": "running"}


@router.post("/workbench/sessions/{sid}/send")
async def send_to_session(sid: str, request: SendRequest) -> dict:
    """把这段话投进那场会话（Claude Code / opencode / codex / CoreAgent 都走这里）。

    前三家：会话已经常驻就直接投喂（上下文原样保留），冷的那些由会话池按各家自己的续接
    命令重建之后再投。CoreAgent 每一轮新起一个进程，靠把那一场的记录读回来接上前文。
    返回激活态，页面据此在冷启动那一轮显示进度条。

    五类拒绝各有各的意思，NEVER 合并成一个 500：

    - 编号三家的形状都不像 → 404，这不是一场会话；
    - 记录已经不在了（用户删了那场会话）→ 409。**这一档最要紧**：驱动层遇到续不上的
      目标会自愈成裸起一场新的，那正是页面上最不该发生的事——人以为在跟原来那场说话；
    - CoreAgent 那一场还在跑 → 409，等它答完就能发；
    - 内核不在或者 CoreAgent 没配连接 → 503，这一轮连记录都没留下，理由只能从这里带出去；
    - 一个字没有也没有附件 → 400，空轮次投进去只会白占一次冷启动。

    ``status: "queued"`` 是两种情形共用的答复：人点名只排队（``wait`` 为假），或者
    CoreAgent 那一场此刻正在干活——后者要等当前这一步结束才被读到，页面据此把这句话
    标成排队中。
    """
    if not sid or not sid.strip():
        raise HTTPException(status_code=404, detail=f"会话编号 {sid!r} 不属于已知的任何一家")
    if (
        not request.text.strip()
        and not request.images
        and not request.documents
        and not request.skills
        and not request.employees
    ):
        raise HTTPException(status_code=400, detail="要发的话和附件不能都是空的")

    from frago.server.services import decision_send_guard

    decision_claim: decision_send_guard.DecisionClaimToken | None = None
    try:
        decision_claim = await asyncio.to_thread(
            decision_send_guard.validate_and_claim_decision_answer,
            sid,
            request.text,
            card_record_id=request.card_record_id,
            card_session_id=request.card_session_id,
            client_intent_id=request.client_intent_id,
        )
    except decision_send_guard.DecisionCardSendRejected as e:
        logger.warning(
            "workbench send rejected decision answer (sid=%s, reason=%s, card_sid=%s, card_rid=%s): %s",
            sid,
            e.block_reason,
            request.card_session_id,
            request.card_record_id,
            e.detail,
        )
        return JSONResponse(
            status_code=409,
            content={"detail": e.detail, "block_reason": e.block_reason},
        )

    try:
        image_paths = save_uploaded_images(request.images, sid)
        doc_paths = save_uploaded_documents([d.model_dump() for d in request.documents], sid)
    except ImageUploadError as e:
        decision_send_guard.release_claim(decision_claim)
        raise HTTPException(
            status_code=400,
            detail=_safe_error_detail(
                e, fallback="请检查附件格式与大小后重试。", prefix="附件没收下："
            ),
        ) from e
    try:
        prompt, effective_skills = _apply_employees_and_skills(
            build_prompt_with_attachments(request.text, image_paths, doc_paths),
            request.text,
            request.skills,
            request.employees,
        )
    except Exception:
        decision_send_guard.release_claim(decision_claim)
        raise
    attachments_payload = [
        {"kind": "image", "path": p} for p in image_paths
    ] + [
        {"kind": "doc", "path": p} for p in doc_paths
    ]

    from frago.ontology import ActionContractError
    from frago.session.service import get_default_session_service

    tail_baseline = await asyncio.to_thread(_snapshot_send_tail_baseline, sid)
    event_loop = asyncio.get_running_loop()
    submitted_state: dict[str, bool] = {"confirmed": False}
    submitted_notify_lock = threading.Lock()
    submitted_notified = False
    submitted_bg_tasks: set[asyncio.Task[Any]] = set()

    def _on_send_submitted() -> None:
        nonlocal submitted_notified
        with submitted_notify_lock:
            submitted_state["confirmed"] = True
            if submitted_notified:
                return
            submitted_notified = True
        with contextlib.suppress(Exception):
            patch_session_runtime_in_cache(
                sid,
                need_decision=False,
                running=True,
                status="running",
            )
        with contextlib.suppress(Exception):
            invalidate_trailing_card_cache((sid,), loop=event_loop)
        if not event_loop.is_closed():
            def _schedule_submitted_broadcast() -> None:
                task = asyncio.create_task(
                    _invalidate_caches_after_send(
                        (sid,),
                        is_card_answer=(decision_claim is not None),
                        decision_action="session_reply",
                        runtime_patch={
                            "need_decision": False,
                            "running": True,
                            "status": "running",
                        },
                        broadcast_session_updated=True,
                        session_updated_reason="session_reply",
                    )
                )
                submitted_bg_tasks.add(task)
                task.add_done_callback(
                    lambda t: (
                        submitted_bg_tasks.discard(t),
                        t.exception() if not t.cancelled() else None,
                    )
                )

            with contextlib.suppress(RuntimeError):
                event_loop.call_soon_threadsafe(_schedule_submitted_broadcast)

    try:
        if not request.wait and (
            "how-frago-agent-runs-an-agent-os" in (request.skills or [])
            or coreagent_runner._is_desktop_operator_session(sid, "")
        ):
            from frago.server.services import stage_orchestrator

            dispatch_res = await asyncio.to_thread(
                stage_orchestrator.dispatch_desktop_voice_command,
                request.text,
                session_id=sid,
                cwd=request.cwd,
            )
            _ensure_watching(dispatch_res["session_id"])
            await _invalidate_caches_after_send(
                (sid, dispatch_res["session_id"]),
                is_card_answer=(decision_claim is not None),
                decision_action="session_reply",
                runtime_patch={
                    "need_decision": False,
                    "running": True,
                    "status": "running",
                },
                broadcast_session_updated=True,
                session_updated_reason="session_reply",
                reply_text=request.text,
                is_decision_answer=(
                    decision_claim is not None
                    or request.text.lstrip().startswith("【answer】")
                ),
            )
            return {
                "sid": dispatch_res["session_id"],
                "status": "queued",
                "text": "",
                "block_reason": "running",
                "queue_suspended": False,
            }

        onto_svc = get_default_session_service()
        hooks = session_send.build_session_send_runtime_hooks(
            prompt_override=prompt,
            raw_text=request.text,
            cwd_hint=request.cwd,
            wait=request.wait,
            on_submitted=_on_send_submitted,
        )
        res = await asyncio.to_thread(
            onto_svc.enqueue_or_dispatch_next_task,
            session_id=sid,
            message=request.text,
            source="web",
            is_session_busy=(not request.wait),
            block_reason=("running" if not request.wait else None),
            attachments=attachments_payload,
            skills=effective_skills,
            employees=request.employees,
            runtime_ops=hooks,
        )
    except UnknownSessionFamily as e:
        decision_send_guard.release_claim(decision_claim)
        raise HTTPException(
            status_code=404,
            detail=_safe_error_detail(e, fallback="未找到对应会话。"),
        ) from e
    except session_send.SessionGone as e:
        decision_send_guard.release_claim(decision_claim)
        _raise_structured_409(
            error_kind="session_record_missing",
            raw_detail=str(e) or "session_record_missing",
            block_reason=None,
            reason_code="startup_session_missing",
            cause=e,
        )
    except (
        # 这一家的会话接不上话。照实说，NEVER 让它落进下面那个 500——那在页面上只剩
        # 一句"没发出去"，人会以为是出了故障。
        session_send.SessionNotResumable,
        # CoreAgent 那一场还在跑：等它答完就能发，跟"发失败"不是一回事。
        coreagent_runner.CoreAgentBusy,
        workbench_queue.QueueError,
        ActionContractError,
    ) as e:
        decision_send_guard.release_claim(decision_claim)
        raise HTTPException(
            status_code=409,
            detail=_safe_error_detail(
                e,
                fallback="当前会话暂时无法接收新消息，请稍后重试。",
                log_context=f"send conflict sid={sid}",
            ),
        ) from e
    except coreagent_runner.CoreAgentUnavailable as e:
        # 内核不在、或者 CoreAgent 还没配连接：这一轮在会话记录里一行都没留下，
        # 页面上除了这句话没有别的线索，所以理由必须原样带出去。
        decision_send_guard.release_claim(decision_claim)
        raise HTTPException(
            status_code=503,
            detail=_safe_error_detail(
                e,
                fallback="CoreAgent 当前不可用，请检查连接配置后重试。",
                log_context=f"send unavailable sid={sid}",
            ),
        ) from e
    except TmuxSendError as e:
        # 驱动层确认忙态、视图偏离、投喂未落地及三档冷启动失败：
        # 以受控异常返回语义准确的 409 + 顶层结构化字段（保留异常冒泡以保护 decisions.py 直调）。
        landed = await asyncio.to_thread(
            _verify_message_landed_after_error,
            sid,
            tail_baseline,
            request.text,
            is_card_answer=(decision_claim is not None),
            submitted_confirmed=submitted_state["confirmed"],
        )
        if landed:
            err_patch = await asyncio.to_thread(
                _probe_post_send_runtime_state,
                sid,
                tail_baseline,
                is_timeout=False,
            )
            await _invalidate_caches_after_send(
                (sid,),
                is_card_answer=(decision_claim is not None),
                decision_action="session_reply",
                runtime_patch=err_patch,
                broadcast_session_updated=True,
                session_updated_reason="session_reply",
            )
        else:
            decision_send_guard.release_claim(decision_claim)
        _raise_tmux_send_http_error(e, sid=sid, route_label="send")
    except TmuxStartupError as e:
        decision_send_guard.release_claim(decision_claim)
        _raise_tmux_startup_http_error(e, sid=sid, route_label="send")
    except Exception as e:  # noqa: BLE001 — 驱动失败照实交代，NEVER 吞成"发出去了"
        landed = await asyncio.to_thread(
            _verify_message_landed_after_error,
            sid,
            tail_baseline,
            request.text,
            is_card_answer=(decision_claim is not None),
            submitted_confirmed=submitted_state["confirmed"],
        )
        if landed:
            is_timeout = isinstance(e, TimeoutError)
            if is_timeout:
                with contextlib.suppress(Exception):
                    target = await asyncio.to_thread(
                        session_send.resolve_target, sid, cwd_hint=request.cwd
                    )
                    await asyncio.to_thread(
                        session_send._mark_ontology_turn_started,
                        sid,
                        target.family,
                        origin="web",
                    )
            err_patch = await asyncio.to_thread(
                _probe_post_send_runtime_state,
                sid,
                tail_baseline,
                is_timeout=is_timeout,
            )
            await _invalidate_caches_after_send(
                (sid,),
                is_card_answer=(decision_claim is not None),
                decision_action="session_reply",
                runtime_patch=err_patch,
                broadcast_session_updated=True,
                session_updated_reason="session_reply",
            )
        else:
            decision_send_guard.release_claim(decision_claim)
        if type(e).__name__ == "AuthWallError":
            _raise_structured_409(
                error_kind="startup_auth_or_trust_blocked",
                raw_detail="startup_auth_or_trust_blocked",
                block_reason=None,
                reason_code="startup_auth_required",
                cause=e,
            )
        logger.warning("workbench send failed (sid=%s): %s", sid, e, exc_info=True)
        raise HTTPException(
            status_code=500,
            detail=_safe_error_detail(e, fallback="请稍后重试。", prefix="没发出去："),
        ) from e

    resolved_sid = res.get("session_id", sid)
    if res.get("mode") == "queued" or res.get("status") == "queued":
        await _invalidate_caches_after_send(
            (sid, resolved_sid),
            is_card_answer=(decision_claim is not None),
            decision_action="session_reply",
            reply_text=request.text,
            is_decision_answer=(
                decision_claim is not None
                or request.text.lstrip().startswith("【answer】")
            ),
        )
        return {
            "sid": sid,
            "status": "queued",
            "text": "",
            "queue_position": res.get("queue_position", 0),
            "items": res.get("items", []),
            "queue_rev": int(res.get("queue_rev") or 0),
            "abort_epoch": int(res.get("abort_epoch") or 0),
            "block_reason": res.get("block_reason"),
            "queue_suspended": bool(res.get("queue_suspended", False)),
        }
    post_patch = await asyncio.to_thread(
        _probe_post_send_runtime_state,
        resolved_sid,
        tail_baseline,
    )
    await _invalidate_caches_after_send(
        (sid, resolved_sid),
        is_card_answer=(decision_claim is not None),
        decision_action="session_reply",
        reply_text=request.text,
        is_decision_answer=(
            decision_claim is not None
            or request.text.lstrip().startswith("【answer】")
        ),
        runtime_patch=post_patch,
        broadcast_session_updated=True,
        session_updated_reason=(
            "session_card_created" if post_patch.get("need_decision") else "session_reply"
        ),
    )
    return {
        "sid": resolved_sid,
        "status": res.get("status", "activating"),
        "text": res.get("text", ""),
        "items": res.get("items", []),
        "queue_rev": int(res.get("queue_rev") or 0),
        "block_reason": res.get("block_reason"),
        "queue_suspended": bool(res.get("queue_suspended", False)),
    }


@router.post("/workbench/sessions/{sid}/interrupt-send")
async def interrupt_and_send_to_session(sid: str, request: SendRequest) -> dict[str, Any]:
    """显式「打断并发送」：保留并挂起旧队列、安全打断当前轮、同会话原地续接注入并写审计。"""
    if not sid or not sid.strip():
        raise HTTPException(status_code=404, detail=f"会话编号 {sid!r} 不属于已知的任何一家")
    if (
        not request.text.strip()
        and not request.images
        and not request.documents
        and not request.skills
        and not request.employees
    ):
        raise HTTPException(status_code=400, detail="要发的话和附件不能都是空的")

    from frago.server.services import decision_send_guard

    decision_claim: decision_send_guard.DecisionClaimToken | None = None
    try:
        decision_claim = await asyncio.to_thread(
            decision_send_guard.validate_and_claim_decision_answer,
            sid,
            request.text,
            card_record_id=request.card_record_id,
            card_session_id=request.card_session_id,
            client_intent_id=request.client_intent_id,
        )
    except decision_send_guard.DecisionCardSendRejected as e:
        logger.warning(
            "workbench interrupt-send rejected decision answer (sid=%s, reason=%s): %s",
            sid,
            e.block_reason,
            e.detail,
        )
        return JSONResponse(
            status_code=409,
            content={"detail": e.detail, "block_reason": e.block_reason},
        )

    try:
        image_paths = save_uploaded_images(request.images, sid)
        doc_paths = save_uploaded_documents([d.model_dump() for d in request.documents], sid)
    except ImageUploadError as e:
        decision_send_guard.release_claim(decision_claim)
        raise HTTPException(
            status_code=400,
            detail=_safe_error_detail(
                e, fallback="请检查附件格式与大小后重试。", prefix="附件没收下："
            ),
        ) from e

    try:
        prompt, effective_skills = _apply_employees_and_skills(
            build_prompt_with_attachments(request.text, image_paths, doc_paths),
            request.text,
            request.skills,
            request.employees,
        )
    except Exception:
        decision_send_guard.release_claim(decision_claim)
        raise
    attachments_payload = [
        {"kind": "image", "path": p} for p in image_paths
    ] + [
        {"kind": "doc", "path": p} for p in doc_paths
    ]

    from frago.ontology import ActionContractError
    from frago.session.service import get_default_session_service

    tail_baseline = await asyncio.to_thread(_snapshot_send_tail_baseline, sid)
    try:
        onto_svc = get_default_session_service()
        hooks = session_send.build_session_send_runtime_hooks(
            prompt_override=prompt,
            raw_text=request.text,
            cwd_hint=request.cwd,
            wait=True,
        )
        res = await asyncio.to_thread(
            onto_svc.interrupt_and_restart_send,
            session_id=sid,
            message=request.text,
            source="web",
            attachments=attachments_payload,
            skills=effective_skills,
            employees=request.employees,
            runtime_ops=hooks,
        )
        q_snap = await asyncio.to_thread(
            workbench_queue.get_queue_atomic_snapshot, sid, evaluate_state=False
        )
    except UnknownSessionFamily as e:
        decision_send_guard.release_claim(decision_claim)
        raise HTTPException(
            status_code=404,
            detail=_safe_error_detail(e, fallback="未找到对应会话，请刷新后重试。"),
        ) from e
    except session_send.SessionGone as e:
        decision_send_guard.release_claim(decision_claim)
        _raise_structured_409(
            error_kind="session_record_missing",
            raw_detail=str(e) or "session_record_missing",
            block_reason=None,
            reason_code="startup_session_missing",
            cause=e,
        )
    except (
        session_send.SessionNotResumable,
        session_send.HarnessReclaimForbiddenError,
        coreagent_runner.CoreAgentBusy,
        workbench_queue.QueueError,
        ActionContractError,
    ) as e:
        decision_send_guard.release_claim(decision_claim)
        raise HTTPException(
            status_code=409,
            detail=_safe_error_detail(
                e,
                fallback="当前会话暂时无法打断续发，请稍后重试。",
                log_context=f"interrupt-send conflict sid={sid}",
            ),
        ) from e
    except coreagent_runner.CoreAgentUnavailable as e:
        decision_send_guard.release_claim(decision_claim)
        raise HTTPException(
            status_code=503,
            detail=_safe_error_detail(
                e,
                fallback="CoreAgent 当前不可用，请检查连接配置后重试。",
                log_context=f"interrupt-send unavailable sid={sid}",
            ),
        ) from e
    except TmuxSendError as e:
        decision_send_guard.release_claim(decision_claim)
        _raise_tmux_send_http_error(e, sid=sid, route_label="interrupt-send")
    except TmuxStartupError as e:
        decision_send_guard.release_claim(decision_claim)
        _raise_tmux_startup_http_error(e, sid=sid, route_label="interrupt-send")
    except Exception as e:  # noqa: BLE001
        landed = await asyncio.to_thread(
            _verify_message_landed_after_error,
            sid,
            tail_baseline,
            request.text,
            is_card_answer=(decision_claim is not None),
            submitted_confirmed=False,
        )
        if landed:
            await _invalidate_caches_after_send(
                (sid,),
                is_card_answer=(decision_claim is not None),
                decision_action="session_interrupt_reply",
                supersede_reason="原会话已打断并发送新回复，同会话待决卡与搁置记录自动失效",
                runtime_patch={
                    "need_decision": False,
                    "running": True,
                    "status": "running",
                },
                broadcast_session_updated=True,
                session_updated_reason="session_interrupt_reply",
            )
        else:
            decision_send_guard.release_claim(decision_claim)
        if type(e).__name__ == "AuthWallError":
            _raise_structured_409(
                error_kind="startup_auth_or_trust_blocked",
                raw_detail="startup_auth_or_trust_blocked",
                block_reason=None,
                reason_code="startup_auth_required",
                cause=e,
            )
        logger.warning("workbench interrupt-send failed (sid=%s): %s", sid, e, exc_info=True)
        raise HTTPException(
            status_code=500,
            detail=_safe_error_detail(e, fallback="请稍后重试。", prefix="没发出去："),
        ) from e

    await _invalidate_caches_after_send(
        (sid, res.get("session_id", sid)),
        is_card_answer=(decision_claim is not None),
        decision_action="session_interrupt_reply",
        supersede_reason="原会话已打断并发送新回复，同会话待决卡与搁置记录自动失效",
        runtime_patch={
            "need_decision": False,
            "running": True,
            "status": "running",
        },
        broadcast_session_updated=True,
        session_updated_reason="session_interrupt_reply",
        reply_text=request.text,
        is_decision_answer=(
            decision_claim is not None
            or request.text.lstrip().startswith("【answer】")
        ),
    )
    return {
        "sid": sid,
        "status": "ok",
        "mode": res.get("mode", "interrupted_and_dispatched"),
        "interrupted": bool(res.get("interrupted", False)),
        "abort_epoch": int(res.get("abort_epoch", 0) or q_snap.get("abort_epoch") or 0),
        "preserved_queue_count": int(res.get("preserved_queue_count", 0) or 0),
        "queue_suspended": bool(res.get("queue_suspended", q_snap.get("queue_suspended", False))),
        "block_reason": (
            res.get("block_reason") if "block_reason" in res else q_snap.get("block_reason")
        ),
        "queue_rev": int(q_snap.get("queue_rev") or 0),
        "items": q_snap["items"],
    }


class QueueReorderRequest(BaseModel):
    """``PUT /workbench/sessions/{sid}/queue`` 的请求体：按给定顺序重排队列项编号。"""

    item_ids: list[str] = []


@router.get("/workbench/sessions/{sid}/queue")
async def get_workbench_session_queue(sid: str) -> dict[str, Any]:
    """读取会话自有的消息队列与当前自动注入门控状态（单次锁内原子快照）。"""
    try:
        snap = await asyncio.to_thread(workbench_queue.get_queue_atomic_snapshot, sid)
    except UnknownSessionFamily as e:
        raise HTTPException(
            status_code=404,
            detail=_safe_error_detail(e, fallback="未找到对应会话。"),
        ) from e
    snap.pop("busy", None)
    return {
        "sid": sid,
        **snap,
    }


@router.post("/workbench/sessions/{sid}/queue")
async def enqueue_workbench_session_message(sid: str, request: SendRequest) -> dict[str, Any]:
    """把一条消息（支持文本、图片、文档、skills）加入会话自有的消息队列。

    与直接发送不同，入队不会在 agent 执行过程中向其原生运行队列插话打断流程，而是持久化在
    会话自有队列中；若入队时会话恰好已处于 stop 状态且末尾 ``[end, end-5]`` 轮无交互卡，
    也会按规则自动触发队首注入。
    """
    if (
        not request.text.strip()
        and not request.images
        and not request.documents
        and not request.skills
        and not request.employees
    ):
        raise HTTPException(status_code=400, detail="要入队的话和附件不能都是空的")

    try:
        await asyncio.to_thread(record_reader.detect_family, sid)
    except UnknownSessionFamily as e:
        raise HTTPException(
            status_code=404,
            detail=_safe_error_detail(e, fallback="未找到对应会话。"),
        ) from e

    from frago.server.services import decision_send_guard

    decision_claim: decision_send_guard.DecisionClaimToken | None = None
    try:
        decision_claim = await asyncio.to_thread(
            decision_send_guard.validate_and_claim_decision_answer,
            sid,
            request.text,
            card_record_id=request.card_record_id,
            card_session_id=request.card_session_id,
            client_intent_id=request.client_intent_id,
        )
    except decision_send_guard.DecisionCardSendRejected as e:
        logger.warning(
            "workbench queue rejected decision answer (sid=%s, reason=%s): %s",
            sid,
            e.block_reason,
            e.detail,
        )
        return JSONResponse(
            status_code=409,
            content={"detail": e.detail, "block_reason": e.block_reason},
        )

    try:
        image_paths = save_uploaded_images(request.images, sid)
        doc_paths = save_uploaded_documents([d.model_dump() for d in request.documents], sid)
    except ImageUploadError as e:
        decision_send_guard.release_claim(decision_claim)
        raise HTTPException(
            status_code=400,
            detail=_safe_error_detail(e, fallback="请检查附件格式与大小后重试。", prefix="附件没收下："),
        ) from e

    try:
        prompt, effective_skills = _apply_employees_and_skills(
            build_prompt_with_attachments(request.text, image_paths, doc_paths),
            request.text,
            request.skills,
            request.employees,
        )
    except Exception:
        decision_send_guard.release_claim(decision_claim)
        raise

    try:
        item, items, ctrl = await asyncio.to_thread(
            workbench_queue.enqueue_atomic,
            sid,
            text=request.text,
            prompt=prompt,
            skills=effective_skills,
            image_paths=image_paths,
            doc_paths=doc_paths,
            cwd=request.cwd,
        )
    except workbench_queue.QueueError as e:
        decision_send_guard.release_claim(decision_claim)
        raise HTTPException(
            status_code=400,
            detail=_safe_error_detail(e, fallback="入队失败，请检查队列内容后重试。"),
        ) from e

    return {
        "sid": sid,
        "item": item,
        "items": items,
        "queue_rev": int(ctrl.get("queue_rev") or 0),
        "abort_epoch": int(ctrl.get("abort_epoch") or 0),
        "queue_suspended": bool(ctrl.get("queue_suspended", False)),
        "block_reason": ctrl.get("block_reason"),
        "effective_blocked_by_card": bool(ctrl.get("effective_blocked_by_card", False)),
        "head_is_card_answer": bool(ctrl.get("head_is_card_answer", False)),
        "stop_turn_id": ctrl.get("stop_turn_id"),
    }


@router.delete("/workbench/sessions/{sid}/queue/{item_id}")
async def delete_workbench_session_queue_item(sid: str, item_id: str) -> dict[str, Any]:
    """从会话自有消息队列中删除指定的一条消息；若清除了故障熔断队首则自动解挂（单次锁内原子快照）。"""
    try:
        items, ctrl = await asyncio.to_thread(workbench_queue.remove_item_atomic, sid, item_id)
    except UnknownSessionFamily as e:
        raise HTTPException(
            status_code=404,
            detail=_safe_error_detail(e, fallback="未找到对应会话。"),
        ) from e
    return {
        "sid": sid,
        "items": items,
        "queue_rev": int(ctrl.get("queue_rev") or 0),
        "abort_epoch": int(ctrl.get("abort_epoch") or 0),
        "queue_suspended": bool(ctrl.get("queue_suspended", False)),
        "block_reason": ctrl.get("block_reason"),
        "effective_blocked_by_card": bool(ctrl.get("effective_blocked_by_card", False)),
        "head_is_card_answer": bool(ctrl.get("head_is_card_answer", False)),
        "stop_turn_id": ctrl.get("stop_turn_id"),
    }


@router.put("/workbench/sessions/{sid}/queue")
async def reorder_workbench_session_queue(
    sid: str, request: QueueReorderRequest
) -> dict[str, Any]:
    """重排或批量更新会话自有消息队列中的条目顺序；若故障队首被调离首位则自动解挂（单次锁内原子快照）。"""
    try:
        items, ctrl = await asyncio.to_thread(
            workbench_queue.reorder_queue_atomic, sid, request.item_ids
        )
    except UnknownSessionFamily as e:
        raise HTTPException(
            status_code=404,
            detail=_safe_error_detail(e, fallback="未找到对应会话。"),
        ) from e
    return {
        "sid": sid,
        "items": items,
        "queue_rev": int(ctrl.get("queue_rev") or 0),
        "abort_epoch": int(ctrl.get("abort_epoch") or 0),
        "queue_suspended": bool(ctrl.get("queue_suspended", False)),
        "block_reason": ctrl.get("block_reason"),
        "effective_blocked_by_card": bool(ctrl.get("effective_blocked_by_card", False)),
        "head_is_card_answer": bool(ctrl.get("head_is_card_answer", False)),
        "stop_turn_id": ctrl.get("stop_turn_id"),
    }


@router.post("/workbench/sessions/{sid}/queue/resume")
async def resume_workbench_session_queue(sid: str) -> dict[str, Any]:
    """显式解除会话队列的挂起/故障熔断态，清零队首故障计数并恢复下一拍自动投递（单次锁内原子快照）。"""
    try:
        items, ctrl = await asyncio.to_thread(
            workbench_queue.resume_queue_atomic, sid, schedule_if_nonempty=True
        )
    except UnknownSessionFamily as e:
        raise HTTPException(
            status_code=404,
            detail=_safe_error_detail(e, fallback="未找到对应会话。"),
        ) from e
    return {
        "sid": sid,
        "items": items,
        "queue_rev": int(ctrl.get("queue_rev") or 0),
        "abort_epoch": int(ctrl.get("abort_epoch") or 0),
        "queue_suspended": bool(ctrl.get("queue_suspended", False)),
        "block_reason": ctrl.get("block_reason"),
        "effective_blocked_by_card": bool(ctrl.get("effective_blocked_by_card", False)),
        "head_is_card_answer": bool(ctrl.get("head_is_card_answer", False)),
        "stop_turn_id": ctrl.get("stop_turn_id"),
    }


@router.post("/workbench/sessions/{sid}/queue/drain")
async def drain_workbench_session_queue(sid: str) -> dict[str, Any]:
    """检查会话是否满足「已 stop 且 [end, end-5] 轮无交互卡」，满足则自动弹出最早一条并注入（单次原子快照）。"""
    try:
        outcome, items, ctrl = await asyncio.to_thread(workbench_queue.drain_queue_atomic, sid)
    except UnknownSessionFamily as e:
        raise HTTPException(
            status_code=404,
            detail=_safe_error_detail(e, fallback="未找到对应会话。"),
        ) from e
    return {
        "sid": sid,
        "items": items,
        **outcome,
        "queue_rev": int(ctrl.get("queue_rev") or 0),
        "abort_epoch": int(ctrl.get("abort_epoch") or 0),
    }


@router.get("/workbench/sessions/{sid}/callback-inbox")
async def get_workbench_session_callback_inbox(sid: str) -> dict[str, Any]:
    """只读返回会话当前 ``CallbackInbox`` 待消化回执摘要与门控阻塞状态。"""
    from frago.session import async_dispatch

    try:
        await asyncio.to_thread(record_reader.detect_family, sid)
    except UnknownSessionFamily as e:
        raise HTTPException(
            status_code=404,
            detail=_safe_error_detail(e, fallback="未找到对应会话。"),
        ) from e
    summary = await asyncio.to_thread(
        lambda: _callback_inbox_summaries_by_caller(force_refresh=False, readonly=True).get(sid)
    )
    inbox_rev = await asyncio.to_thread(async_dispatch.get_caller_inbox_rev, sid)
    payload = summary or {"count": 0, "blocked_reason": None, "items": [], "inbox_rev": inbox_rev}
    payload.setdefault("inbox_rev", inbox_rev)
    return {"sid": sid, **payload}


_CALLBACK_DRAIN_IMMEDIATE_LOCK_WAIT_S = 0.5
_CALLBACK_DRAIN_IMMEDIATE_LOCK_POLL_S = 0.05


@router.post("/workbench/sessions/{sid}/callback-inbox/drain")
async def drain_workbench_session_callback_inbox(
    sid: str,
    immediate: bool = False,
) -> dict[str, Any]:
    """在安全空闲窗口内原子认领并合并投递 ``CallbackInbox`` 中的待消化回执。

    - ``immediate=False``（默认，供后台子任务完成唤醒）：遵守 ``CALLBACK_INBOX_DEBOUNCE_MS``（400ms）
      空闲防抖窗口；窗口未满时在服务端挂单次可重置延迟定时器，令并发完成的多个子任务合批投递。
    - ``immediate=True``（供人工显式触发）：跳过防抖等待（``debounce_ms=0``）；若恰逢后台
      防抖收尾短暂持有注入互斥锁，按 ``session_inject_lock`` 同款有界窗口短暂退避重试。
    """
    from frago.session import async_dispatch

    effective_debounce_ms = 0 if immediate else async_dispatch.CALLBACK_INBOX_DEBOUNCE_MS
    try:
        outcome = await asyncio.to_thread(
            callback_inbox_dispatcher.try_deliver_callback_inbox,
            sid,
            debounce_ms=effective_debounce_ms,
        )
        if immediate and outcome.get("reason") == "injecting":
            deadline = time.monotonic() + max(0.0, _CALLBACK_DRAIN_IMMEDIATE_LOCK_WAIT_S)
            poll_s = max(0.01, _CALLBACK_DRAIN_IMMEDIATE_LOCK_POLL_S)
            while outcome.get("reason") == "injecting" and time.monotonic() < deadline:
                await asyncio.sleep(poll_s)
                outcome = await asyncio.to_thread(
                    callback_inbox_dispatcher.try_deliver_callback_inbox,
                    sid,
                    debounce_ms=effective_debounce_ms,
                )
    except UnknownSessionFamily as e:
        raise HTTPException(
            status_code=404,
            detail=_safe_error_detail(e, fallback="未找到对应会话。"),
        ) from e
    if not immediate and outcome.get("reason") == "debouncing":
        remaining = int(outcome.get("remaining_debounce_ms") or effective_debounce_ms)
        scheduled_ms = callback_inbox_dispatcher.schedule_debounced_callback_drain(
            sid,
            delay_ms=remaining,
            debounce_ms=effective_debounce_ms,
        )
        outcome = {**outcome, "scheduled_retry_ms": scheduled_ms}
    summary = await asyncio.to_thread(
        lambda: _callback_inbox_summaries_by_caller(force_refresh=True).get(sid)
    )
    inbox_rev = await asyncio.to_thread(async_dispatch.get_caller_inbox_rev, sid)
    payload = summary or {"count": 0, "blocked_reason": None, "items": [], "inbox_rev": inbox_rev}
    payload.setdefault("inbox_rev", inbox_rev)
    await callback_inbox_dispatcher.broadcast_callback_inbox_updated_async(
        sid,
        reason="callback_inbox",
        inbox_rev=inbox_rev,
    )
    return {
        "sid": sid,
        **payload,
        **outcome,
    }


def _build_session_dispatches_payload(
    sid: str,
    *,
    readonly: bool = True,
) -> dict[str, Any]:
    """只读投影指定父会话的全部派遣过程（``DispatchRunProjection``）与活跃统计。"""
    from frago.ontology import project_dispatch_run_dict
    from frago.server.websocket import get_server_boot_id
    from frago.session import async_dispatch

    clean_sid = (sid or "").strip()
    boot_id = get_server_boot_id()
    dispatch_rev = async_dispatch.get_caller_dispatch_rev(clean_sid)
    jobs = async_dispatch.list_dispatch_jobs(
        caller_session_id=clean_sid,
        active_only=False,
        _reconcile=not readonly,
    )
    jobs.sort(key=lambda j: (j.created_at or "", j.job_id))

    emp_titles: dict[str, str] = {}
    if any(getattr(j, "employee_id", None) for j in jobs):
        with contextlib.suppress(Exception):
            from frago.employee import list_posts

            for post in list_posts():
                emp_titles[post.member_post_id] = post.title

    onto_by_sid: dict[str, Any] = {}
    active_targets = {
        (j.target_session_id or "").strip()
        for j in jobs
        if (j.status or "").strip().lower() in ("pending", "running")
        and (j.target_session_id or "").strip()
    }
    if active_targets:
        with contextlib.suppress(Exception):
            from frago.session.service import get_default_session_service

            onto_svc = get_default_session_service()
            for tid in active_targets:
                rec = onto_svc.get_session(tid)
                if rec is not None:
                    onto_by_sid[tid] = rec

    now_s = time.time()
    items: list[dict[str, Any]] = []
    active_count = 0
    awaiting_decision_count = 0
    stalled_count = 0
    awaiting_delivery_count = 0

    for job in jobs:
        tid = (job.target_session_id or "").strip()
        onto_rec = onto_by_sid.get(tid)
        child_awaiting_decision = bool(
            onto_rec is not None
            and getattr(onto_rec, "lifecycle_state", None) == "awaiting_input"
            and getattr(onto_rec, "waiting_reason", None) == "pending_decision_card"
        )
        is_stalled = False
        st_lower = (job.status or "").strip().lower()
        if st_lower in ("pending", "running") and not getattr(job, "execution_completed_at", None):
            wpid = getattr(job, "watcher_pid", None)
            if isinstance(wpid, int) and wpid > 0 and not async_dispatch._is_pid_alive(wpid):
                updated_ts = async_dispatch._parse_dispatch_ts(
                    getattr(job, "updated_at", None) or getattr(job, "created_at", None)
                )
                if updated_ts > 0 and (now_s - updated_ts) >= 30.0:
                    is_stalled = True
        elif st_lower == "delivering" and getattr(job, "wait_disposition", None) == "caller_unreachable":
            is_stalled = True

        emp_id = getattr(job, "employee_id", None)
        proj = project_dispatch_run_dict(
            job.to_dict(),
            employee_title=emp_titles.get(emp_id) if emp_id else None,
            is_stalled=is_stalled,
            child_awaiting_decision=child_awaiting_decision,
        )
        pub = proj.to_public_dict()
        items.append(pub)
        if pub["awaiting_callback"]:
            active_count += 1
            if pub["state"] == "awaiting_child_decision":
                awaiting_decision_count += 1
            elif pub["state"] == "stalled":
                stalled_count += 1
            elif pub["state"] == "awaiting_callback_delivery":
                awaiting_delivery_count += 1

    return {
        "session_id": clean_sid,
        "server_boot_id": boot_id,
        "dispatch_rev": dispatch_rev,
        "active_count": active_count,
        "awaiting_decision_count": awaiting_decision_count,
        "stalled_count": stalled_count,
        "awaiting_delivery_count": awaiting_delivery_count,
        "items": items,
    }


@router.get("/workbench/sessions/{sid}/dispatches")
async def get_workbench_session_dispatches(sid: str) -> dict[str, Any]:
    """只读返回父会话的全部派遣过程投影与运行中（尚未回传）统计。"""
    try:
        await asyncio.to_thread(record_reader.detect_family, sid)
    except UnknownSessionFamily as e:
        raise HTTPException(
            status_code=404,
            detail=_safe_error_detail(e, fallback="未找到对应会话。"),
        ) from e
    return await asyncio.to_thread(_build_session_dispatches_payload, sid, readonly=True)


class DispatchNotifyRequest(BaseModel):
    job_id: str | None = None
    dispatch_rev: int | None = None
    run_in_server_loop: bool = False
    # 落盘已脱敏的真凭据 env 条目，由发起进程经本机回环内存交一次（#183，绝不落盘）。
    env_handoff: list[str] | None = None


@router.post("/workbench/sessions/{sid}/dispatches/notify")
async def notify_workbench_session_dispatches(
    sid: str,
    body: DispatchNotifyRequest | None = None,
) -> dict[str, Any]:
    """供 CLI / 后台 watcher 轻量唤醒服务端广播 WS ``dispatch_updated``，并在二期托管至事件循环。"""
    from frago.server.services.dispatch_runtime_service import AsyncDispatchRuntimeService
    from frago.session import async_dispatch

    rev = (
        body.dispatch_rev
        if (body is not None and body.dispatch_rev is not None)
        else await asyncio.to_thread(async_dispatch.get_caller_dispatch_rev, sid)
    )
    job_id = body.job_id if body is not None else None
    hosted_in_server_loop = False
    if body is not None and job_id and body.env_handoff:
        async_dispatch.register_dispatch_env_handoff(job_id, body.env_handoff)
    if (
        body is not None
        and body.run_in_server_loop
        and job_id
        and AsyncDispatchRuntimeService.is_active_runtime()
    ):
        hosted_in_server_loop = AsyncDispatchRuntimeService.get_instance().submit_job(job_id)

    await callback_inbox_dispatcher.broadcast_dispatch_updated_async(
        sid,
        job_id=job_id,
        dispatch_rev=rev,
    )
    return {
        "ok": True,
        "session_id": sid,
        "job_id": job_id,
        "dispatch_rev": rev,
        "hosted_in_server_loop": hosted_in_server_loop,
    }


class SessionWatermarkItem(BaseModel):
    """前端单场会话同步水标（用于 ``POST /workbench/sessions/reconcile`` 只读对账）。"""

    session_id: str
    record_max_seq: int = 0
    queue_rev: int = 0
    inbox_rev: int = 0
    dispatch_rev: int | None = None
    human_output_rev: int | None = None
    turn_seq: int = 0
    abort_epoch: int = 0
    session_stopped: bool | None = None
    blocked_by_card: bool | None = None
    running: bool | None = None


class SessionReconcileRequest(BaseModel):
    """批量增量对账 & Contract 1 停滞会话单飞核实归档请求体。"""

    client_boot_id: str | None = None
    sessions: list[SessionWatermarkItem] = []
    action: Literal["watermarks", "close_stalled"] | None = None
    session_ids: list[str] | None = None
    all_stalled: bool = False


_RECONCILE_STALLED_SINGLEFLIGHT_LOCK = threading.Lock()


def _reconcile_sessions_core(
    *,
    client_boot_id: str | None,
    watermarks: list[dict[str, Any]],
) -> dict[str, Any]:
    from frago.agent_driver.tmux_session import tmux_name_for
    from frago.server.services import session_observer
    from frago.server.services import tmux_sessions_service as tsvc
    from frago.server.websocket import get_server_boot_id
    from frago.session import async_dispatch

    boot_id = get_server_boot_id()
    same_boot = bool(client_boot_id and client_boot_id == boot_id)
    now_ms = int(time.time() * 1000)

    active_dispatch_jobs = _list_dispatch_jobs_cached(
        force_refresh=False,
        reconcile_superseded=False,
        active_only=True,
        readonly=True,
    )
    inbox_map = _callback_inbox_summaries_by_caller(
        jobs=active_dispatch_jobs,
        force_refresh=False,
        readonly=True,
    )

    open_tmux_names: set[str] | None = None
    if watermarks:
        with contextlib.suppress(Exception):
            open_tmux_names = tsvc.open_session_names()

    core_live: dict[str, bool] = {}
    with contextlib.suppress(Exception):
        core_live = dict(coreagent_runner.live_states() or {})

    active_target_ids: set[str] = set()
    if open_tmux_names:
        for name in open_tmux_names:
            if name.startswith("frago-agent-"):
                tid = name[len("frago-agent-") :].strip()
                if tid:
                    active_target_ids.add(tid)
    for csid, busy_flag in core_live.items():
        if busy_flag:
            active_target_ids.add(csid)

    running_worker_callers, _cb_callers = _dispatch_states_by_caller(
        active_target_ids=active_target_ids,
        caller_last_reply_ms={},
        now_ms=now_ms,
        jobs=active_dispatch_jobs,
    )

    local_ops_ids: set[str] = set()
    with contextlib.suppress(Exception):
        local_ops_ids = workbench_groups.local_ops_session_ids()

    onto_svc = None
    with contextlib.suppress(Exception):
        from frago.session.service import get_default_session_service

        onto_svc = get_default_session_service()

    use_seq_cache = (
        record_reader.read_records is _DEFAULT_RECORD_READER_READ_RECORDS
        and not os.environ.get("PYTEST_CURRENT_TEST")
    )
    results: dict[str, dict[str, Any]] = {}

    for wm in watermarks:
        sid = str(wm["session_id"]).strip()
        try:
            sid_family = record_reader.detect_family(sid)
        except UnknownSessionFamily:
            results[sid] = {"missing": True}
            continue

        cur_human_output_rev = 0
        with contextlib.suppress(Exception):
            from frago.session.human_output import get_human_output_rev

            cur_human_output_rev = get_human_output_rev(sid, sid_family)

        session_file = record_reader.locate_session_file(sid)
        has_session_file = session_file is not None
        q_head = workbench_queue.get_queue_atomic_snapshot(
            sid, readonly=True, evaluate_state=False
        )
        inbox_rev = async_dispatch.get_caller_inbox_rev(sid)
        dispatch_rev = async_dispatch.get_caller_dispatch_rev(sid)
        cur_queue_rev_probe = int(q_head.get("queue_rev") or 0)
        inbox_raw = inbox_map.get(sid)
        inbox_payload = (
            {
                "count": int(inbox_raw.get("count", 0)),
                "blocked_reason": inbox_raw.get("blocked_reason"),
                "items": list(inbox_raw.get("items") or []),
                "inbox_rev": inbox_rev,
            }
            if inbox_raw is not None
            else {
                "count": 0,
                "blocked_reason": None,
                "items": [],
                "inbox_rev": inbox_rev,
            }
        )

        # 先行判定不存在会话，严格零写盘直接返回 missing
        if (
            not has_session_file
            and not q_head["items"]
            and inbox_payload["count"] == 0
            and cur_queue_rev_probe == 0
            and inbox_rev == 0
            and dispatch_rev == 0
        ):
            results[sid] = {"missing": True}
            continue

        req_record_max_seq = int(wm.get("record_max_seq") or 0)
        req_queue_rev = int(wm.get("queue_rev") or 0)
        req_inbox_rev = int(wm.get("inbox_rev") or 0)
        raw_req_dispatch_rev = wm.get("dispatch_rev")
        req_dispatch_rev = int(raw_req_dispatch_rev) if raw_req_dispatch_rev is not None else None
        dispatch_lags = (not same_boot) or (
            req_dispatch_rev is not None and dispatch_rev != req_dispatch_rev
        )
        raw_req_ho_rev = wm.get("human_output_rev")
        req_human_output_rev = int(raw_req_ho_rev) if raw_req_ho_rev is not None else None
        human_output_lags = (
            (not same_boot and cur_human_output_rev > 0)
            or (req_human_output_rev is not None and cur_human_output_rev != req_human_output_rev)
            or (req_human_output_rev is None and cur_human_output_rev > 0)
        )
        req_turn_seq = int(wm.get("turn_seq") or 0)
        req_abort_epoch = int(wm.get("abort_epoch") or 0)
        req_session_stopped = wm.get("session_stopped")
        req_blocked_by_card = wm.get("blocked_by_card")
        req_running = wm.get("running")
        has_client_runtime_hints = (
            req_session_stopped is not None
            or req_blocked_by_card is not None
            or req_running is not None
        )

        file_sig: tuple[str, int, int] | None = None
        if use_seq_cache and session_file is not None:
            with contextlib.suppress(OSError):
                st = session_file.stat()
                file_sig = (os.path.abspath(session_file), st.st_mtime_ns, st.st_size)

        cur_has_running_worker = sid in running_worker_callers
        prev_fp = _lru_cache_get(_RECONCILE_RUNTIME_FP_CACHE, sid)

        # 极速不变路径：同次启动 + 文件签名与最大序号未变 + 队列/收件箱/派遣/轮次/中断纪元未变
        # + 当前不在活 tmux/coreagent 内 + 无在跑 worker 变更 + 客户端未传不同运行态提示。
        if (
            same_boot
            and not has_client_runtime_hints
            and file_sig is not None
            and req_record_max_seq > 0
            and inbox_rev == req_inbox_rev
            and not dispatch_lags
            and not human_output_lags
            and cur_queue_rev_probe == req_queue_rev
            and open_tmux_names is not None
            and tmux_name_for(sid) not in open_tmux_names
            and not coreagent_runner.busy(sid)
            and not cur_has_running_worker
            and (prev_fp is None or (prev_fp[0] == boot_id and not prev_fp[3] and not prev_fp[5]))
        ):
            cached_seq = _lru_cache_get(_RECONCILE_SEQ_CACHE, sid)
            if cached_seq is not None and cached_seq[0] == file_sig and cached_seq[1] == req_record_max_seq:
                cur_turn_seq_fast = workbench_queue.current_turn_seq(sid)
                cur_abort_epoch_fast = int(q_head.get("abort_epoch") or 0)
                if cur_turn_seq_fast == req_turn_seq and cur_abort_epoch_fast == req_abort_epoch:
                    results[sid] = {"unchanged": True}
                    continue

        try:
            records = record_reader.read_records(sid, tail=True, limit=200)
        except Exception as exc:  # noqa: BLE001
            logger.warning("对账读取会话记录失败（session=%s）：%s", sid, exc)
            records = []

        if (
            not has_session_file
            and not records
            and not q_head["items"]
            and inbox_payload["count"] == 0
            and cur_queue_rev_probe == 0
            and dispatch_rev == 0
        ):
            results[sid] = {"missing": True}
            continue

        # 单次锁内原子快照：同一把锁下产出 items + queue_rev + 门控状态，彻底消灭两段读盘 TOCTOU
        q_snap = workbench_queue.get_queue_atomic_snapshot(
            sid,
            records=records,
            readonly=True,
            open_tmux_names=open_tmux_names,
            evaluate_state=True,
        )
        q_items = q_snap["items"]

        cur_record_max_seq = max((int(r.seq) for r in records), default=0)
        if file_sig is not None and cur_record_max_seq > 0:
            _lru_cache_set(_RECONCILE_SEQ_CACHE, sid, (file_sig, cur_record_max_seq))
        cur_tail_id = records[-1].id if records else None
        cur_queue_rev = int(q_snap.get("queue_rev") or 0)
        cur_abort_epoch = int(q_snap.get("abort_epoch") or 0)
        cur_turn_seq = workbench_queue.current_turn_seq(sid)

        onto_rec = None
        if onto_svc is not None:
            with contextlib.suppress(Exception):
                onto_rec = onto_svc.get_session(sid)
        onto_lc = str(getattr(onto_rec, "lifecycle_state", "") or "").strip().lower()
        onto_origin = str(getattr(onto_rec, "origin", "") or "").strip().lower()
        is_local_ops = sid in local_ops_ids

        cur_session_stopped = bool(q_snap.get("session_stopped"))
        cur_blocked_by_card = bool(q_snap.get("blocked_by_card"))
        cur_running = bool(
            q_snap.get("busy")
            or q_snap.get("injecting")
            or cur_has_running_worker
            or (onto_lc in ("running", "queued") and not cur_session_stopped and onto_lc != "error")
        )
        cur_need_decision = bool(
            (not cur_running)
            and (not cur_has_running_worker)
            and onto_origin not in {"worker", "schedule"}
            and not is_local_ops
            and onto_lc != "error"
            and (
                cur_blocked_by_card
                or (bool(records) and session_observer.records_have_trailing_unanswered_card(records))
            )
        )

        cur_fp = (
            boot_id,
            cur_session_stopped,
            cur_blocked_by_card,
            cur_running,
            cur_need_decision,
            cur_has_running_worker,
        )
        runtime_changed = (
            (req_session_stopped is not None and bool(req_session_stopped) != cur_session_stopped)
            or (req_blocked_by_card is not None and bool(req_blocked_by_card) != cur_blocked_by_card)
            or (req_running is not None and bool(req_running) != cur_running)
            or (prev_fp is not None and prev_fp[0] == boot_id and prev_fp != cur_fp)
        )
        _lru_cache_set(_RECONCILE_RUNTIME_FP_CACHE, sid, cur_fp)

        if (
            same_boot
            and not runtime_changed
            and cur_record_max_seq == req_record_max_seq
            and cur_queue_rev == req_queue_rev
            and inbox_rev == req_inbox_rev
            and not dispatch_lags
            and not human_output_lags
            and cur_turn_seq == req_turn_seq
            and cur_abort_epoch == req_abort_epoch
        ):
            results[sid] = {"unchanged": True}
            continue

        entry: dict[str, Any] = {
            "watermark": {
                "server_boot_id": boot_id,
                "turn_seq": cur_turn_seq,
                "abort_epoch": cur_abort_epoch,
                "record_max_seq": cur_record_max_seq,
                "record_tail_id": cur_tail_id,
                "queue_rev": cur_queue_rev,
                "inbox_rev": inbox_rev,
                "dispatch_rev": dispatch_rev,
                "human_output_rev": cur_human_output_rev,
            },
            "runtime": {
                "session_id": sid,
                "running": cur_running,
                "need_decision": cur_need_decision,
                "has_running_worker": cur_has_running_worker,
                "session_stopped": cur_session_stopped,
                "stop_turn_id": q_snap.get("stop_turn_id"),
                "blocked_by_card": cur_blocked_by_card,
                "effective_blocked_by_card": bool(q_snap.get("effective_blocked_by_card")),
                "queue_suspended": bool(q_snap.get("queue_suspended")),
                "block_reason": q_snap.get("block_reason"),
                "turn_seq": cur_turn_seq,
                "abort_epoch": cur_abort_epoch,
            },
        }

        if (
            (not same_boot)
            or runtime_changed
            or (cur_queue_rev != req_queue_rev)
            or (cur_abort_epoch != req_abort_epoch)
        ):
            entry["queue"] = {
                "items": q_items,
                "queue_rev": cur_queue_rev,
                "abort_epoch": cur_abort_epoch,
                "queue_suspended": bool(q_snap.get("queue_suspended")),
                "block_reason": q_snap.get("block_reason"),
                "blocked_by_card": cur_blocked_by_card,
                "effective_blocked_by_card": bool(q_snap.get("effective_blocked_by_card")),
                "head_is_card_answer": bool(q_snap.get("head_is_card_answer")),
                "can_inject": bool(q_snap.get("can_inject")),
                "session_stopped": cur_session_stopped,
                "stop_turn_id": q_snap.get("stop_turn_id"),
            }

        if (not same_boot) or (inbox_rev != req_inbox_rev):
            entry["inbox"] = inbox_payload

        if dispatch_lags:
            entry["dispatches"] = _build_session_dispatches_payload(sid, readonly=True)

        if (not same_boot) or (cur_record_max_seq != req_record_max_seq):
            if req_record_max_seq > cur_record_max_seq or (not same_boot and req_record_max_seq == 0):
                entry["records_reset"] = True
                entry["records_delta"] = _attach_human_output_projections(
                    sid, [asdict(r) for r in records]
                )
            else:
                entry["records_delta"] = _attach_human_output_projections(
                    sid, [asdict(r) for r in records if int(r.seq) > req_record_max_seq]
                )

        if human_output_lags:
            with contextlib.suppress(Exception):
                from frago.session.human_output import read_human_outputs_delta

                after_rev = 0 if (not same_boot or req_human_output_rev is None) else req_human_output_rev
                _latest_ho_rev, ho_delta = read_human_outputs_delta(
                    sid, sid_family, after_rev=after_rev
                )
                entry["human_outputs_delta"] = ho_delta

        results[sid] = entry

    return {
        "server_boot_id": boot_id,
        "server_time_ms": now_ms,
        "results": results,
    }


def _reconcile_sessions_sync(
    *,
    client_boot_id: str | None,
    watermarks: list[dict[str, Any]],
) -> dict[str, Any]:
    """严格只读的批量增量对账实现，经模块级懒单例本体契约 ``reconcile_session_projections`` 护栏调用。"""
    global _RECONCILE_ACTION_SINGLETON
    if _RECONCILE_ACTION_SINGLETON is None:
        with _RECONCILE_CONTRACT_LOCK:
            if _RECONCILE_ACTION_SINGLETON is None:
                from frago.ontology import ontological_action

                _RECONCILE_ACTION_SINGLETON = ontological_action(_get_reconcile_contract())(
                    _reconcile_sessions_core
                )
    return _RECONCILE_ACTION_SINGLETON(client_boot_id=client_boot_id, watermarks=watermarks)


def _reconcile_stalled_sessions_sync(
    *,
    session_ids: list[str] | None,
    all_stalled: bool,
) -> dict[str, Any]:
    """Contract 1 单条/批量核实归档：服务端二次活体核验 + 单飞锁（严禁误关物理存活进程）。"""
    from frago.server.services.sync_service import SyncService
    from frago.server.websocket import get_server_boot_id
    from frago.session.service import (
        collect_live_runtime_probes,
        get_default_session_service,
    )

    with _RECONCILE_STALLED_SINGLEFLIGHT_LOCK:
        svc = get_default_session_service()
        core_live: dict[str, bool] = {}
        with contextlib.suppress(Exception):
            core_live = {str(k): bool(v) for k, v in (coreagent_runner.live_states() or {}).items()}
        probes = collect_live_runtime_probes(core_alive=core_live)
        target_ids = None if all_stalled else list(session_ids or [])
        res = svc.reconcile_zombies(
            apply=True,
            session_ids=target_ids,
            live_tmux_ids=set(probes.live_tmux_ids) | set(probes.live_drive_pids),
            core_alive={
                **core_live,
                **{sid: True for sid in probes.live_core_markers},
            },
            active_dispatch_targets=set(probes.live_dispatch_targets),
        )
        health = SyncService.get_instance().get_index_health_snapshot()
        return {
            "server_boot_id": get_server_boot_id(),
            "action": "close_stalled",
            "reconciled_ids": res["reconciled_ids"],
            "reconciled_count": res["reconciled_count"],
            "still_live_ids": res["skipped_live_ids"],
            "skipped_fresh_ids": res["skipped_fresh_ids"],
            "backup_path": res["backup_path"],
            "tiers": res["tiers"],
            "session_index_sync": health,
        }


@router.post("/workbench/sessions/reconcile")
async def reconcile_workbench_sessions(request: SessionReconcileRequest) -> dict[str, Any]:
    """只读批量增量对账接口 + Contract 1 停滞会话服务端二次活体核验单飞归档接口。"""
    from frago.ontology import ActionContractError

    is_close_stalled = (
        request.action == "close_stalled"
        or request.all_stalled
        or (request.session_ids is not None)
    )
    if is_close_stalled:
        try:
            result = await asyncio.to_thread(
                _reconcile_stalled_sessions_sync,
                session_ids=request.session_ids,
                all_stalled=request.all_stalled,
            )
            _invalidate_session_rows_cache()
            return result
        except ActionContractError as e:
            raise HTTPException(
                status_code=400,
                detail=_safe_error_detail(
                    e,
                    fallback="核实归档请求不符合协议约束，请刷新后重试。",
                    log_context="reconcile_stalled contract rejected",
                ),
            ) from e

    watermarks = [item.model_dump() for item in request.sessions]
    try:
        resp = await asyncio.to_thread(
            _reconcile_sessions_sync,
            client_boot_id=request.client_boot_id,
            watermarks=watermarks,
        )
        with contextlib.suppress(Exception):
            from frago.server.services.sync_service import SyncService

            resp["session_index_sync"] = SyncService.get_instance().get_index_health_snapshot()
        return resp
    except ActionContractError as e:
        raise HTTPException(
            status_code=400,
            detail=_safe_error_detail(
                e,
                fallback="对账请求参数不符合协议约束，请刷新后重试。",
                log_context="reconcile contract rejected",
            ),
        ) from e


@router.get("/workbench/uploads/{folder}/{name}")
def read_uploaded_image(folder: str, name: str) -> FileResponse:
    """取回人随某句话发过的一张图，会话页据此把「附带图片」那几行路径摆成缩略图。

    只认 ``~/.frago/webui_uploads/`` 里的图片；文档、目录外的路径、形状不对的名字一律 404，
    与「文件已经不在了」同一个答复——页面照样只需知道「这张取不到」。
    """
    path = resolve_uploaded_image(folder, name)
    if path is None:
        raise HTTPException(status_code=404, detail="这张图已经不在了")
    return FileResponse(path)


class StopRunRequest(BaseModel):
    """``POST /workbench/sessions/{sid}/stop`` 的请求体。

    ``force`` 是人第二次按下去时才带的：第一次按下若发现屏上还在干活，服务端不动它，
    把「还在干活」如实回给页面，由人自己决定要不要打断。
    ``stage_reset`` 为真时，表示由虚拟桌面「重置」按钮触发，一并销毁所有驻场主持人守护线程与旧舞台会话进程。
    """

    force: bool = False
    stage_reset: bool = False


@router.post("/workbench/sessions/{sid}/stop")
async def stop_session_run(sid: str, request: StopRunRequest) -> dict[str, Any]:
    """结束这一场会话此刻在 tmux 里的运行。

    **按下去才去找那具 tmux，页面不预先探测。** 打开一场会话是个高频动作，为了让按钮
    亮或灭而每次都去问一趟 tmux，代价摊在每一次点击上；而这个按钮一天按不了几次。
    代价是按钮恒亮，按下去才知道有没有关到——那句话由返回值如实说出来。

    **NEVER 拿会话卡片上那个「在跑」当判据。** 那一档是从记录文件推的，与 tmux 里
    有没有一具活着的会话是两回事：一场昨天的会话记录停在昨天而 tmux 早没了，反过来
    也有 tmux 活着、记录看着已终结的。

    关闭本身一个字都不新写，走的是清点浮窗那条既有的路：池子管着的交给池子驱逐
    （池的内存状态得跟着变，否则页面下次投喂会拿着一个死掉的把手去 send），池外的
    才落到单场 ``kill-session``。**NEVER kill-server。**

    三种结局，页面各说各的话：

    - ``alive`` 为假——这一场此刻没有在跑的进程/tmux 会话；若其下仍存在未完结的
      异步派发单，仍会原子关单为 ``cancelled``、递增 ``dispatch_rev`` 与
      ``abort_epoch`` 并广播 ``dispatch_updated``，通过 ``cancelled_dispatches``
      如实回报清理条数（已产出结果待并入的回执严格保留）；
    - ``alive`` 为真而 ``stopped`` 为假且 ``busy`` 为真——屏上还在干活，没动它，
      等人带 ``force`` 再按一次；
    - ``stopped`` 为真——关掉了，``via`` 说明走的是池的驱逐还是 tmux。
    """
    from frago.server.services import stage_orchestrator
    from frago.server.services import tmux_sessions_service as svc

    def _bump_abort_epoch_only_safe(target_sid: str) -> None:
        with contextlib.suppress(Exception):
            from frago.session.service import get_default_session_service

            get_default_session_service().bump_abort_epoch(target_sid)

    def _cancel_active_dispatches_safe(target_sid: str) -> int:
        with contextlib.suppress(Exception):
            from frago.session import async_dispatch

            cancelled = async_dispatch.cancel_active_dispatches_for_target(
                target_sid,
                reason="Stopped by user",
            )
            return len(cancelled)
        return 0

    def _bump_abort_epoch_safe(target_sid: str) -> int:
        _bump_abort_epoch_only_safe(target_sid)
        return _cancel_active_dispatches_safe(target_sid)

    def _stop() -> dict[str, Any]:
        if request.stage_reset or sid == "__stage_reset__":
            target_sid = None if sid == "__stage_reset__" else sid
            stage_info = stage_orchestrator.reset_stage_sessions(target_sid)
            stopped_any = bool(
                stage_info["stopped_presenters"] or stage_info["stopped_sessions"]
            )
            cancelled_dispatches = 0
            if stopped_any and target_sid:
                cancelled_dispatches = _bump_abort_epoch_safe(target_sid)
            return {
                "sid": sid,
                "alive": stopped_any,
                "busy": False,
                "stopped": stopped_any,
                "dropped": 0,
                "cancelled_dispatches": cancelled_dispatches,
                "name": None,
                "via": "stage_reset" if stopped_any else None,
                "stage_reset": stage_info,
                "error": None,
            }

        stage_orchestrator.cleanup_presenter(sid)
        stage_orchestrator.cleanup_speech_summarizer(sid)

        # CoreAgent 有两类运行承载：① frago 服务进程内由 coreagent_runner 托管的实例；
        # ② CLI（如 frago agent 派发的 Worker）经 TmuxCoreProcess 拉起跑在独立
        # frago-agent-core_<sid> tmux 会话里的池外实例。因此先查进程内 coreagent_runner：
        # 若进程内确有活跃运行（running=True）直接就地停机返回；否则保留排队作废计数
        # core_dropped，继续向下回退查找并关闭同名 tmux 会话。
        is_core = False
        try:
            is_core = record_reader.detect_family(sid) == "coreagent"
        except UnknownSessionFamily:
            is_core = sid.startswith("core_")
        core_dropped = 0
        if is_core or coreagent_runner.live_cwd(sid) is not None:
            outcome = coreagent_runner.stop(sid, by="页面上的人")
            core_dropped = int(outcome.get("dropped", 0))
            if outcome.get("running"):
                cancelled_dispatches = 0
                if outcome.get("stopped"):
                    cancelled_dispatches = _bump_abort_epoch_safe(sid)
                return {
                    "sid": sid,
                    # `alive` 与另外几家同义：**按下去之前**有没有活着的运行，不是「现在还在不在」。
                    # 它与 `stopped` 一起读——两个都真，说的是「本来在跑，这一按停掉了」。
                    "alive": True,
                    "busy": bool(outcome["busy"]),
                    "stopped": bool(outcome["stopped"]),
                    # 排队里还没轮到、被这一按连带作废的条数。人刚发出去的话不见了，得有个数：
                    # 从前它悄没声地丢了，返回值里一个字都没有（这一场的记录里补了那一行）。
                    "dropped": core_dropped,
                    "cancelled_dispatches": cancelled_dispatches,
                    "name": None,
                    "via": "coreagent" if outcome["stopped"] else None,
                    "error": None,
                }

        link = svc.find_for_session(sid)
        if link is None:
            # 底层已无存活 tmux 或进程内运行实例时，仍须收口目标子会话名下未完结的
            # 异步派发单（保留已产出结果待并入的回执），并按需递增 abort_epoch。
            cancelled_dispatches = _cancel_active_dispatches_safe(sid)
            if cancelled_dispatches > 0:
                _bump_abort_epoch_only_safe(sid)
            return {
                "sid": sid,
                "alive": False,
                "busy": False,
                "stopped": False,
                "dropped": core_dropped,
                "cancelled_dispatches": cancelled_dispatches,
                "name": None,
                "via": None,
                "error": None,
            }
        if link.busy and not request.force:
            return {
                "sid": sid,
                "alive": True,
                "busy": True,
                "stopped": False,
                "dropped": core_dropped,
                "cancelled_dispatches": 0,
                "name": link.name,
                "via": None,
                "error": None,
            }
        result = svc.close_sessions([link.name])[0]
        cancelled_dispatches = 0
        if result["ok"]:
            cancelled_dispatches = _bump_abort_epoch_safe(sid)
        ctrl = workbench_queue.get_queue_control_state(sid)
        return {
            "sid": sid,
            "alive": True,
            "busy": link.busy,
            "stopped": bool(result["ok"]),
            "dropped": core_dropped,
            "cancelled_dispatches": cancelled_dispatches,
            "name": link.name,
            "via": result["via"],
            "error": result["error"],
            "queue_suspended": ctrl["queue_suspended"],
            "block_reason": ctrl["block_reason"],
        }

    # 找会话要跑 tmux、读屏，关闭要跑 ps 与 kill，整趟都是阻塞 IO。
    return await asyncio.to_thread(_stop)


@router.get("/workbench/sessions/{sid}/terminal")
async def get_workbench_session_terminal(
    sid: str,
    lines: int = Query(500, ge=50, le=5000, description="抓取的最大行数"),
) -> dict[str, Any]:
    """抓取指定会话此刻的 tmux 终端屏幕（或已结束 CoreAgent 会话的留底终端输出）。"""
    from frago.server.services import tmux_sessions_service as svc

    return await asyncio.to_thread(svc.capture_session_terminal, sid, lines=lines)


@router.delete("/workbench/sessions/{sid}")
async def delete_workbench_session(sid: str) -> dict[str, Any]:
    """把一场会话从本机删掉，让它不再出现在会话清单里。

    三家都删，删法两家不同（详见 :func:`frago.session.record_reader.delete_session`）：
    Claude Code 的记录就是一个 JSONL 加一个同名目录，直接删干净；opencode 与 codex
    借引擎自己的删除命令。删完这一场从左栏消失，记录流也打不开。frago 在
    ``~/.frago/sessions/`` 下另存的副本不跟着动，命令行检索仍找得到它。

    **正在跑的会话不删，回 409。** 判据是 tmux 里此刻有没有一具活着的会话，与「结束运行」
    那个按钮问的是同一件事：那具壳还活着的话，它接着往新写出来的同名文件里落记录，人会
    以为删除没生效。NEVER 拿卡片上那个从记录文件推出来的「在跑」当判据——那条路和 tmux
    的真实情况对不上，一场昨天的会话记录还热着，tmux 早就没了。

    四种拒绝各有各的意思，NEVER 合并成一个 500：

    - 编号不属于任何一家 → 404；
    - 本机已经没有这场会话 → 404，要的结果已经成立，把人引到"失败"上是错的；
    - 这一场还在跑 → 409；
    - 引擎拒绝动手（没装那个命令、命令超时、它自己报错）→ 500，把它的话原样带出去。

    还有一条正常走不到的 400（``SessionDeleteUnsupported``）：将来 ``detect_family``
    多加一家而删除这条路还没跟上时，让它明着说不支持，好过落进别家的删法里。

    删掉之后再摘分组、置顶里那个编号，以及 frago 这边指着它的身份映射（后一件在
    ``delete_session`` 里做）。这些失败**不回滚删除也不报成失败**——会话已经不在盘上了，
    那句实话进 ``warnings`` 带回去，比假装整件事没做成有用。
    """
    try:
        record_reader.detect_family(sid)
    except UnknownSessionFamily as e:
        raise HTTPException(
            status_code=404,
            detail=_safe_error_detail(e, fallback="未找到对应会话。"),
        ) from e

    from frago.server.services import coreagent_runner
    from frago.server.services import tmux_sessions_service as tsvc

    # 读屏是阻塞 IO，且这条问路与「结束运行」共用同一份判据，两处 MUST 给出同一个答案。
    link = await asyncio.to_thread(tsvc.find_for_session, sid)
    if link is not None:
        raise HTTPException(
            status_code=409,
            detail=f"这一场还在跑（{link.name}），先结束运行再删",
        )
    if await asyncio.to_thread(coreagent_runner.running, sid):
        raise HTTPException(
            status_code=409,
            detail=f"这一场还在跑（coreagent: {sid}），先结束运行再删",
        )

    try:
        removed = await asyncio.to_thread(record_reader.delete_session, sid)
    except record_reader.SessionDeleteUnsupported as e:
        raise HTTPException(
            status_code=400,
            detail=_safe_error_detail(e, fallback="当前会话类型暂不支持删除。"),
        ) from e
    except record_reader.SessionFilesMissing as e:
        raise HTTPException(
            status_code=404,
            detail=_safe_error_detail(e, fallback="该会话记录文件已不存在。"),
        ) from e
    except (EngineCliMissing, EngineCliFailed) as e:
        raise HTTPException(
            status_code=500,
            detail=_safe_error_detail(
                e,
                fallback="调用底层命令行删除会话失败，请稍后重试。",
                log_context=f"delete_session cli failed sid={sid}",
            ),
        ) from e
    except OSError as e:
        raise HTTPException(
            status_code=500,
            detail=_safe_error_detail(
                e,
                fallback="请稍后重试。",
                prefix="没删掉：",
                log_context=f"delete_session os error sid={sid}",
                log_exc=True,
            ),
        ) from e

    warnings = list(removed.problems)
    try:
        await asyncio.to_thread(workbench_groups.remove_session, sid)
    except Exception as e:  # noqa: BLE001 — 收尾没做干净要说出来，NEVER 吞掉
        warnings.append(
            _safe_error_detail(
                e,
                fallback="请稍后手动清理。",
                prefix="分组里那个编号没摘掉：",
                log_context=f"delete_session remove_group sid={sid}",
            )
        )
    try:
        await asyncio.to_thread(workbench_pins.unpin, sid)
    except Exception as e:  # noqa: BLE001
        warnings.append(
            _safe_error_detail(
                e,
                fallback="请稍后手动清理。",
                prefix="置顶名单里那个编号没摘掉：",
                log_context=f"delete_session unpin sid={sid}",
            )
        )

    return {
        "sid": removed.session_id,
        "family": removed.family,
        "removed": removed.removed,
        "warnings": warnings,
    }


@router.get("/workbench/records/{rid}/raw")
async def read_workbench_record_raw(
    rid: str,
    session_id: str = Query(..., description="这条记录属于哪一场会话"),
) -> dict[str, Any]:
    """取单条记录的原文。

    **报错类恒 403。** 那条原文的响应头里带着 Cloudflare 的登录凭据，服务端直接拒，
    NEVER 靠前端自觉不去点。上游对报错类返回空，这里把空翻成 403 而不是 200 加空值——
    200 加空值会让界面以为「这条没原文」而照常展开，判断权就又回到了前端手上。

    取不到的记录同样回 403 而不是 404：只有拿到原文才算放行，其余一律不放行。
    """
    try:
        raw = await asyncio.to_thread(record_reader.read_raw, session_id, rid)
    except UnknownSessionFamily as e:
        raise HTTPException(
            status_code=404,
            detail=_safe_error_detail(e, fallback="未找到对应会话。"),
        ) from e
    if raw is None:
        raise HTTPException(status_code=403, detail=f"记录 {rid} 的原文不予提供")
    return raw


# ── internal helpers ─────────────────────────────────────────────────


def _still_alive(
    session_id: str, *, in_tmux: bool, core_alive: dict[str, bool] | None = None
) -> bool:
    """这一场此刻还活着吗——两种活法，任一成立即算活着。

    * **开在 tmux 里**：另外三家（claude / codex / opencode）由 WebUI 或 ``frago agent``
      起在 tmux 里，终端开着就是活着。
    * **它是 CoreAgent 那一场、常驻进程还在**：CoreAgent **NEVER 开在 tmux 里**，它是
      frago 服务自己的子进程，拿 tmux 判它永远判成死的。

    为什么这一条必须有：会话详情页的两条取数通道共用这个判据——服务端照它决定盯不盯记录
    文件（实时推送），页面照它决定要不要持续取增量（兜底轮询）。CoreAgent 落在"死的"那一
    侧时，实时推送一次都不会建立、轮询又会在静默 15 分钟后自己关掉，于是那一轮明明在跑、
    结果也写进了记录，页面却永久停在发出那句话的那一刻，人只能刷新或切走再切回来才看得见
    （2026-10-08 实测：当前这一轮服务里 CoreAgent 目录的监听启动记录 0 条，同日志里 claude
    目录 21 条）。

    判据取 ``coreagent_runner.live_states()`` 而不是 ``busy()``：**跑完等人打字的那些也还
    开着**，人下一秒还要往里说话，此刻正是页面最该跟住的时候。空闲回收掉了、真正关了的
    那一场 ``state == "absent"``，自然回落成不盯——省资源的本意不变。

    ``core_alive`` 可以整批传进来（清单那一趟上百张卡片共用一次查询），不传就现问一场。
    """
    if in_tmux:
        return True
    if core_alive is not None:
        return core_alive.get(session_id, False)
    try:
        return coreagent_runner.running(session_id)
    except Exception:  # noqa: BLE001 — 判活着 NEVER 因为一次查询失败而炸，宁可不盯
        import logging

        logging.getLogger(__name__).warning(
            "Failed to check coreagent liveness for %s", session_id, exc_info=True
        )
        return False


def _schedule_ensure_watching(session_id: str) -> asyncio.Task[None] | None:
    """后台非阻塞调度 ``_ensure_watching``，同一会话在途时去重。"""
    if session_id in _ENSURE_WATCHING_INFLIGHT:
        return None
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        _ensure_watching(session_id)
        return None

    _ENSURE_WATCHING_INFLIGHT.add(session_id)

    async def _runner() -> None:
        try:
            await asyncio.to_thread(_ensure_watching, session_id)
        except Exception:  # noqa: BLE001
            logger.warning(
                "Background _ensure_watching failed for %s",
                session_id,
                exc_info=True,
            )
        finally:
            _ENSURE_WATCHING_INFLIGHT.discard(session_id)

    task = loop.create_task(_runner())
    _ENSURE_WATCHING_TASKS.add(task)
    task.add_done_callback(_ENSURE_WATCHING_TASKS.discard)
    return task


def _ensure_watching(session_id: str) -> None:
    """这一场还活着就登记它的记录文件监听，否则撤掉可能留着的登记。

    Claude Code sessions (UUID-shaped) start a ``SessionStream`` per project;
    opencode sessions (``ses_`` prefix) start a shared ``OpencodeStream``.

    判据见 :func:`_still_alive`——**不止"开在 tmux 里"**，CoreAgent 那一场没有终端，要按它
    自己的常驻进程判。一条 ``list-sessions`` 加一次 ``live_states``，发话后一秒一趟的快
    节拍下也扛得住。不活着的照样补一次旁路观察的「打开」——右栏要靠它把早就答完的会话读
    一遍。
    """
    try:
        from frago.agent_driver.tmux_session import tmux_name_for
        from frago.server.services import tmux_sessions_service as tsvc
        from frago.server.services.workbench_stream_bridge import (
            WorkbenchStreamBridge,
        )

        bridge = WorkbenchStreamBridge.get_instance()
        in_tmux = tmux_name_for(session_id) in tsvc.open_session_names()
        if _still_alive(session_id, in_tmux=in_tmux):
            bridge.ensure_watching(session_id)
        else:
            bridge.release(session_id)
            bridge.note_opened(session_id)
    except Exception:
        import logging

        logging.getLogger(__name__).warning(
            "Failed to start workbench watching for %s", session_id, exc_info=True
        )


def _keep_watching_only(session_ids: set[str]) -> None:
    """只留这几场的监听，其余撤掉，并确保活跃待发队列会话保持监听。

    注：不再在此重复派生一次性 ``workbench-queue-patrol`` 线程——常驻的
    :class:`WorkbenchQueuePatrolService` 已在服务端每 2 秒统一巡检活跃队列。
    """
    try:
        from frago.server.services.workbench_stream_bridge import (
            WorkbenchStreamBridge,
        )

        bridge = WorkbenchStreamBridge.get_instance()
        bridge.keep_only(session_ids)
        workbench_queue._seed_queued_sessions_once()
        with workbench_queue._locks_guard:
            queued_alive = [
                sid for sid in workbench_queue._queued_sessions if sid in session_ids
            ]
        for sid in queued_alive:
            bridge.ensure_watching(sid)
    except Exception:
        import logging

        logging.getLogger(__name__).warning("Failed to prune workbench watching", exc_info=True)


class DesktopVoiceTranscribeRequest(BaseModel):
    """桌面语音前厅提交的语音转写与投喂请求（支持 Tier 1 云端 / Tier 0 本地离线 / 浏览器降级）。"""

    audio_base64: str
    mime_type: str = "audio/webm"
    filename: str = "speech.webm"
    language: str | None = None
    session_id: str | None = None
    auto_send: bool = True
    cwd: str | None = None
    agent: str | None = None
    intent_mode: Literal["auto", "queue", "interrupt", "abort"] = "auto"


class DesktopVoiceDispatchRequest(BaseModel):
    """直接将文本指令投喂给 desktop-operator 员工并开启旁路语音总结。"""

    text: str
    session_id: str | None = None
    cwd: str | None = None
    agent: str | None = None
    intent_mode: Literal["auto", "queue", "interrupt", "abort"] = "auto"
    check_echo: bool = True


class DesktopVoiceInterruptRequest(BaseModel):
    """虚拟桌面亚秒级急停与四守卫打断请求（绝不销毁终端与浏览器现场）。"""

    session_id: str | None = None
    reason: str = "voice_emergency_stop"
    abort_batch: bool = True
    stop_speech: bool = True
    interrupt_session: bool = True
    follow_up_text: str | None = None
    cwd: str | None = None


class DesktopVoiceSummarizeRequest(BaseModel):
    """触发指定 desktop-operator 会话的 LightAgent 增量语音总结。"""

    session_id: str
    previous_summary: str = ""
    human_asr: str = ""
    max_turns: int = 3
    speak: bool = True


class DesktopNarrationModeRequest(BaseModel):
    """设置虚拟桌面（Agent OS）旁路播报三态模式（broadcast / mute_audio / silent）。"""

    narration_mode: Literal["broadcast", "mute_audio", "silent"]


class DesktopNarrationModeResponse(BaseModel):
    """虚拟桌面（Agent OS）旁路播报三态模式响应。"""

    narration_mode: Literal["broadcast", "mute_audio", "silent"]


@router.get("/workbench/desktop-voice/capabilities")
async def get_desktop_voice_capabilities() -> dict[str, Any]:
    """查询虚拟桌面三档自适应语音前厅能力（Tier 0 零密钥离线/浏览器 + Tier 1 连接档 + TTS 冗余状态）。"""
    from frago.server.services import stage_orchestrator

    return await asyncio.to_thread(stage_orchestrator.probe_desktop_voice_capabilities)


@router.post("/workbench/desktop-voice/interrupt")
async def interrupt_desktop_voice_execution(
    request: DesktopVoiceInterruptRequest,
) -> dict[str, Any]:
    """亚秒级桌面急停与四守卫打断：并行掐停 broker 批次、静音语音队列并温和停轮，保留终端与浏览器现场。"""
    from frago.server.services import stage_orchestrator

    res = await asyncio.to_thread(
        stage_orchestrator.interrupt_desktop_execution_now,
        request.session_id,
        reason=request.reason,
        abort_batch=request.abort_batch,
        stop_speech=request.stop_speech,
        interrupt_session=request.interrupt_session,
        follow_up_text=request.follow_up_text,
        cwd=request.cwd,
    )
    sid = res.get("session_id")
    if isinstance(sid, str) and sid.strip():
        _ensure_watching(sid.strip())
    return res


@router.post("/workbench/desktop-voice/transcribe")
async def transcribe_desktop_voice(request: DesktopVoiceTranscribeRequest) -> dict[str, Any]:
    """接收桌面语音音频，按 Tier 1 → Tier 0 本地离线 → 浏览器流式听写自适应转写，并执行回声过滤与意图分流。"""
    import base64

    from frago.server.services import stage_orchestrator

    raw_b64 = (request.audio_base64 or "").strip()
    if "," in raw_b64 and raw_b64.startswith("data:"):
        raw_b64 = raw_b64.split(",", 1)[1].strip()
    if not raw_b64:
        raise HTTPException(status_code=400, detail="未收到有效的录音数据。")

    try:
        audio_bytes = base64.b64decode(raw_b64)
    except Exception as e:
        logger.warning("desktop-voice audio base64 decode failed: %s", e)
        raise HTTPException(status_code=400, detail="音频数据格式无效，请重新录音后再试。") from e

    if len(audio_bytes) < 64:
        return {
            "text": "",
            "dispatched": False,
            "session_id": request.session_id,
            "reason": "audio_too_short",
        }

    try:
        asr_res = await asyncio.to_thread(
            stage_orchestrator.transcribe_desktop_audio,
            audio_bytes,
            filename=request.filename,
            mime_type=request.mime_type,
            language=request.language,
        )
    except ValueError as e:
        raise HTTPException(
            status_code=400,
            detail=_safe_error_detail(e, fallback="语音音频参数不合法，请重新录音后再试。"),
        ) from e
    except Exception as e:
        raise HTTPException(
            status_code=502,
            detail=_safe_error_detail(
                e,
                fallback="语音转写服务暂不可用，请稍后重试。",
                log_context="desktop-voice transcribe",
                log_exc=True,
            ),
        ) from e

    if asr_res.get("fallback_to_browser_stt"):
        return {
            "text": "",
            "language": asr_res.get("language"),
            "model": asr_res.get("model"),
            "tier": asr_res.get("tier"),
            "stt_backend": asr_res.get("stt_backend"),
            "fallback_to_browser_stt": True,
            "install_hint": asr_res.get("install_hint"),
            "dispatched": False,
            "session_id": request.session_id,
            "reason": asr_res.get("reason") or "no_server_stt_use_browser_speech",
        }

    raw_text = str(asr_res.get("text") or "").strip()
    text = stage_orchestrator.clean_whisper_transcription(raw_text)
    if not text or not request.auto_send:
        resp_payload: dict[str, Any] = {
            "text": text,
            "language": asr_res.get("language"),
            "model": asr_res.get("model"),
            "tier": asr_res.get("tier"),
            "stt_backend": asr_res.get("stt_backend"),
            "dispatched": False,
            "session_id": request.session_id,
        }
        if (raw_text and not text) or asr_res.get("hallucination_filtered"):
            resp_payload["reason"] = "hallucination_filtered"
        return resp_payload

    from frago.server.services import workbench_agents

    try:
        dispatch_kwargs: dict[str, Any] = {
            "session_id": request.session_id,
            "cwd": request.cwd,
            "agent": request.agent,
        }
        if request.intent_mode != "auto":
            dispatch_kwargs["intent_mode"] = request.intent_mode
        dispatch_res = await asyncio.to_thread(
            stage_orchestrator.dispatch_desktop_voice_command,
            text,
            **dispatch_kwargs,
        )
    except workbench_agents.AgentUnavailable as e:
        raise HTTPException(
            status_code=400,
            detail=_safe_error_detail(e, fallback="桌面操作员所用的 Agent 内核当前不可用。"),
        ) from e
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=_safe_error_detail(
                e,
                fallback="语音指令未能送达桌面操作员，请稍后重试。",
                prefix="投喂桌面操作员失败：",
                log_context="desktop-voice transcribe dispatch",
                log_exc=True,
            ),
        ) from e

    if dispatch_res.get("status") == "echo_filtered":
        return {
            "text": "",
            "raw_text": text,
            "language": asr_res.get("language"),
            "model": asr_res.get("model"),
            "tier": asr_res.get("tier"),
            "stt_backend": asr_res.get("stt_backend"),
            "dispatched": False,
            "session_id": request.session_id,
            "reason": "echo_filtered",
        }

    if dispatch_res.get("session_id"):
        _ensure_watching(dispatch_res["session_id"])
    return {
        "text": dispatch_res.get("text", text),
        "language": asr_res.get("language"),
        "model": asr_res.get("model"),
        "tier": asr_res.get("tier"),
        "stt_backend": asr_res.get("stt_backend"),
        "dispatched": True,
        "session_id": dispatch_res.get("session_id"),
        "handle": dispatch_res.get("handle"),
        "agent": dispatch_res.get("agent"),
        "employee": dispatch_res["employee"],
        "status": dispatch_res["status"],
        **({"interrupt": dispatch_res["interrupt"]} if "interrupt" in dispatch_res else {}),
    }


@router.get("/workbench/desktop-voice/active-session")
async def get_active_desktop_voice_session(agent: str | None = None) -> dict[str, Any]:
    """查询 desktop-operator 最近活跃的存量会话 ID，并自动在当前服务进程中预挂载旁路语音提炼器。"""
    from frago.server.services import stage_orchestrator

    res = await asyncio.to_thread(
        stage_orchestrator.resolve_active_desktop_operator_session,
        ensure_summarizer=True,
        preferred_agent=agent,
    )
    active_sid = res.get("session_id")
    if isinstance(active_sid, str) and active_sid.strip():
        _ensure_watching(active_sid.strip())
    return res


@router.post("/workbench/desktop-voice/dispatch")
async def dispatch_desktop_voice_text(request: DesktopVoiceDispatchRequest) -> dict[str, Any]:
    """将文本请求直接派发给 desktop-operator 员工，并确保旁路语音总结器在线（支持回声过滤与急停/打断模式）。"""
    from frago.server.services import stage_orchestrator, workbench_agents

    if not request.text.strip():
        raise HTTPException(status_code=400, detail="发送内容不能为空。")
    try:
        dispatch_kwargs: dict[str, Any] = {
            "session_id": request.session_id,
            "cwd": request.cwd,
            "agent": request.agent,
        }
        if request.intent_mode != "auto":
            dispatch_kwargs["intent_mode"] = request.intent_mode
        if request.check_echo is False:
            dispatch_kwargs["check_echo"] = False
        res = await asyncio.to_thread(
            stage_orchestrator.dispatch_desktop_voice_command,
            request.text,
            **dispatch_kwargs,
        )
    except workbench_agents.AgentUnavailable as e:
        raise HTTPException(
            status_code=400,
            detail=_safe_error_detail(e, fallback="桌面操作员所用的 Agent 内核当前不可用。"),
        ) from e
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=_safe_error_detail(
                e,
                fallback="文本指令未能送达桌面操作员，请稍后重试。",
                prefix="投喂桌面操作员失败：",
                log_context="desktop-voice text dispatch",
                log_exc=True,
            ),
        ) from e

    if res.get("session_id"):
        _ensure_watching(res["session_id"])
    return res


@router.post("/workbench/desktop-voice/summarize")
async def summarize_desktop_operator_speech(request: DesktopVoiceSummarizeRequest) -> dict[str, Any]:
    """调用 LightAgent 单轮总结提炼 desktop-operator 的最近响应，并可选择立即合成语音播报。"""
    from frago.desktop import voice
    from frago.server.services import stage_orchestrator

    sid = request.session_id.strip()
    if not sid:
        raise HTTPException(status_code=400, detail="session_id 不能为空。")

    spoken = await asyncio.to_thread(
        stage_orchestrator.summarize_operator_for_speech,
        sid,
        request.previous_summary,
        human_asr=request.human_asr,
        max_turns=request.max_turns,
    )
    chosen_voice = voice.resolve_emotional_voice(spoken) if spoken else voice.DEFAULT_VOICE
    spoke_on_desktop = False
    if spoken and request.speak:
        daemon = stage_orchestrator.ensure_speech_summarizer(sid, max_turns=request.max_turns)
        daemon.previous_summary = spoken
        spoke_on_desktop = await asyncio.to_thread(
            daemon._speak_on_desktop, spoken, chosen_voice
        )

    return {
        "session_id": sid,
        "spoken_text": spoken,
        "voice": chosen_voice,
        "spoke_on_desktop": spoke_on_desktop,
    }


@router.get(
    "/workbench/desktop-voice/narration-mode",
    response_model=DesktopNarrationModeResponse,
)
def get_desktop_voice_narration_mode() -> DesktopNarrationModeResponse:
    """读取服务端单一事实源中的虚拟桌面旁路播报模式。"""
    from frago.init.config_manager import get_desktop_narration_mode

    return DesktopNarrationModeResponse(narration_mode=get_desktop_narration_mode())


@router.put(
    "/workbench/desktop-voice/narration-mode",
    response_model=DesktopNarrationModeResponse,
)
async def update_desktop_voice_narration_mode(
    request: DesktopNarrationModeRequest,
) -> DesktopNarrationModeResponse:
    """更新并持久化虚拟桌面旁路播报模式，广播配置刷新并同步守护线程游标。"""
    from frago.init.config_manager import set_desktop_narration_mode
    from frago.server.state import StateManager

    try:
        updated = set_desktop_narration_mode(request.narration_mode)
    except ValueError as e:
        raise HTTPException(
            status_code=422,
            detail=_safe_error_detail(e, fallback="播报模式参数无效，请重新选择。"),
        ) from e

    with contextlib.suppress(Exception):
        await StateManager.get_instance().refresh_config(broadcast=True)
    return DesktopNarrationModeResponse(narration_mode=updated)

