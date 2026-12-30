"""PA 队列路由 / 按 conv 并发派发（Phase 4 抽出）。

接 svc 首参的自由函数，跨方法调用走 svc.<method>。行为与原 PrimaryAgentService.
_queue_consumer_loop / _ensure_conv_worker / _conv_worker_loop 逐字一致（self → svc）。
核心 _dispatch_group_tmux 仍在门面（经 svc 调用）。
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import logging
import os
import re as _re
import time
from dataclasses import dataclass, replace
from pathlib import Path
from types import MappingProxyType
from typing import Any

from frago.server.services.primary import rotation as pa_rotation
from frago.server.services.primary import watcher as pa_watcher
from frago.server.services.primary.helpers import NON_DELIVERABLE_CHANNELS

logger = logging.getLogger(__name__)

# Bounded retry / backoff / eviction guard for PA resident tmux dispatch (#149).
MAX_DISPATCH_RETRIES = 3
DISPATCH_RETRY_BASE_BACKOFF_S = 2.0
DISPATCH_RETRY_MAX_BACKOFF_S = 30.0
EVICT_AFTER_CONSECUTIVE_SEND_FAILURES = 2
# In-place FIFO busy-wait guard (PM-RELEASE-20261224-CHANNEL-ROLLOVER-1).
BUSY_WAIT_POLL_S = 0.2
BUSY_WAIT_MAX_S = 8.0
MAX_BUSY_INPLACE_RETRIES = 6
BUSY_RETRY_BASE_BACKOFF_S = 0.5
BUSY_RETRY_MAX_BACKOFF_S = 4.0
_INTERNAL_WAKEUP_TYPES = frozenset({
    "worker_done",
    "agent_completed",
    "agent_failed",
    "scheduled_task",
    "schedule_notice",
    "recovered_failed_task",
    "reply_failed",
})
_DISPATCH_RETRY_KEY = "_dispatch_retry_count"


@dataclass(frozen=True)
class TurnRouteSnapshot:
    """单轮派发启动时冻结的不可变路由快照，杜绝跨轮错引与附件串轮。"""

    channel: str
    conv_key: str
    session_id: str | None
    inbound_msg_id: str
    reply_context: Any
    employee_id: str | None
    started_at: float
    task_id: str = ""
    reply_failed_depth: int = 0

    @classmethod
    def freeze(
        cls,
        *,
        channel: str,
        conv_key: str,
        session_id: str | None,
        inbound_msg_id: str,
        reply_context: dict[str, Any] | None,
        employee_id: str | None,
        started_at: float | None = None,
        task_id: str = "",
        reply_failed_depth: int = 0,
    ) -> TurnRouteSnapshot:
        copied_ctx = copy.deepcopy(reply_context) if isinstance(reply_context, dict) else {}
        return cls(
            channel=str(channel or "").strip(),
            conv_key=str(conv_key or "").strip(),
            session_id=(str(session_id or "").strip() or None),
            inbound_msg_id=str(inbound_msg_id or "").strip(),
            reply_context=MappingProxyType(copied_ctx),
            employee_id=(str(employee_id or "").strip() or None),
            started_at=float(time.time() if started_at is None else started_at),
            task_id=str(task_id or ""),
            reply_failed_depth=int(reply_failed_depth or 0),
        )

    def to_route_dict(self) -> dict[str, Any]:
        return {
            "channel": self.channel,
            "conv_key": self.conv_key,
            "session_id": self.session_id,
            "msg_id": self.inbound_msg_id,
            "inbound_msg_id": self.inbound_msg_id,
            "reply_context": copy.deepcopy(dict(self.reply_context)),
            "employee_id": self.employee_id,
            "started_at": self.started_at,
            "task_id": self.task_id,
            "reply_failed_depth": self.reply_failed_depth,
        }


def _inflight_routes_map(svc: Any) -> dict[str, TurnRouteSnapshot]:
    routes = getattr(svc, "_inflight_turn_routes", None)
    if not isinstance(routes, dict):
        routes = {}
        svc._inflight_turn_routes = routes
    return routes


def _is_cold_start_session(runner: Any, session_key: str, agent_kernel: str) -> bool:
    """判定当前派发是否属于真正冷启动（常规已存在热轮严禁触发 _seed_marker）。"""
    has_live_fn = getattr(runner, "has_live_session", None)
    if callable(has_live_fn):
        return not bool(has_live_fn(session_key))

    unsubmitted = getattr(runner, "_unsubmitted_bootstrap_keys", None)
    if isinstance(unsubmitted, (set, frozenset)) and session_key in unsubmitted:
        return True

    if agent_kernel == "coreagent":
        core_keys = getattr(runner, "_coreagent_keys", None)
        if isinstance(core_keys, (set, frozenset)):
            return session_key not in core_keys
        try:
            from frago.server.services import coreagent_runner
            from frago.server.services.routing.channel_route_resolver import (
                core_session_id_for_conv,
            )

            return not bool(coreagent_runner.running(core_session_id_for_conv(session_key)))
        except Exception:  # noqa: BLE001
            return True

    pool = getattr(runner, "_pool", None)
    if pool is not None and hasattr(pool, "has"):
        if not bool(pool.has(session_key)):
            return True
        if hasattr(pool, "peek"):
            session = pool.peek(session_key)
            if session is not None and hasattr(session, "is_alive") and not session.is_alive():
                return True
        return False

    if hasattr(runner, "session"):
        session = runner.session(session_key)
        if session is not None:
            return bool(hasattr(session, "is_alive") and not session.is_alive())
    return True


def _resolve_snapshot_session_id(
    runner: Any,
    session_key: str,
    agent_kernel: str,
    fallback_sid: str | None = None,
) -> str | None:
    if agent_kernel == "coreagent":
        try:
            from frago.server.services.routing.channel_route_resolver import (
                core_session_id_for_conv,
            )

            return core_session_id_for_conv(session_key)
        except Exception:  # noqa: BLE001
            pass
    if runner is not None and hasattr(runner, "session_meta"):
        rmeta = runner.session_meta(session_key)
        if isinstance(rmeta, dict):
            sid = str(rmeta.get("session_id") or rmeta.get("core_sid") or "").strip()
            if sid:
                return sid
    if runner is not None and hasattr(runner, "session"):
        sess = runner.session(session_key)
        if sess is not None:
            native = str(getattr(sess, "native_session_id", "") or "").strip()
            if native:
                return native
    try:
        from frago.server.services.routing.channel_route_resolver import (
            session_id_for_conv_kernel,
        )

        resolved = str(session_id_for_conv_kernel(session_key, agent_kernel) or "").strip()
        if resolved and resolved != session_key:
            return resolved
    except Exception:  # noqa: BLE001
        pass
    return (fallback_sid or "").strip() or None


def _is_pane_terminal_busy(runner: Any, session_key: str) -> bool:
    """直调驱动终端忙态探针（不经由会在 transcript done 时短路的 probe_harness_idle）。"""
    if runner is None or not hasattr(runner, "session"):
        return False
    session = runner.session(session_key)
    if session is None:
        return False
    capture = getattr(session, "capture_pane", None)
    if not callable(capture):
        return False
    driver = getattr(session, "driver", None)
    is_busy_fn = getattr(driver, "is_busy", None)
    if not callable(is_busy_fn):
        return False
    try:
        pane = capture() or ""
    except Exception:  # noqa: BLE001
        return False
    return bool(is_busy_fn(pane))


async def _settle_terminal_pane_if_busy(
    svc: Any,
    session_key: str,
    *,
    poll_s: float = BUSY_WAIT_POLL_S,
    max_wait_s: float = BUSY_WAIT_MAX_S,
) -> bool:
    """转录判完后若窗格仍显示忙态，执行有界短稳态等待（默认 0.2s 步长、上限 8s）。"""
    runner = getattr(svc, "_pa_tmux_runner", None)
    if runner is None or not hasattr(runner, "session"):
        return True
    session = runner.session(session_key)
    if session is None:
        return True
    driver = getattr(session, "driver", None)
    if not callable(getattr(driver, "is_busy", None)) or not callable(
        getattr(session, "capture_pane", None)
    ):
        return True

    step = max(0.01, float(poll_s))
    cap = max(0.0, float(max_wait_s))
    if getattr(driver, "agent_type", None) == "agy":
        with contextlib.suppress(Exception):
            from frago.agent_driver.drivers import agy as agy_driver

            step = max(0.01, float(agy_driver.AGY_IDLE_SETTLE_POLL_S))
            cap = max(0.0, float(agy_driver.AGY_IDLE_SETTLE_MAX_S))

    loop = asyncio.get_running_loop()
    deadline = loop.time() + cap
    while True:
        busy = await asyncio.to_thread(_is_pane_terminal_busy, runner, session_key)
        if not busy:
            return True
        remaining = deadline - loop.time()
        if remaining <= 0:
            logger.warning(
                "terminal settle wait reached %.1fs cap while pane still busy (conv=%s)",
                cap,
                session_key,
            )
            return False
        await asyncio.sleep(min(step, remaining))


async def _flush_conv_delivery_for(
    svc: Any,
    session_key: str,
    *,
    fallback_key: str,
    turn_route: dict[str, Any] | None,
) -> bool:
    fn = getattr(svc, "_flush_conv_delivery", None)
    if callable(fn):
        try:
            return bool(
                await fn(session_key, turn_route=turn_route, bypass_mtime_cache=True)
            )
        except TypeError:
            return bool(await fn(session_key))
    return await pa_watcher.flush_conv_delivery(
        svc,
        session_key,
        fallback_key=fallback_key,
        turn_route=turn_route,
        bypass_mtime_cache=True,
    )


def _sync_route_cache_metadata(
    svc: Any,
    tid: str,
    *,
    session_id: str | None,
    employee_id: str | None,
) -> None:
    """回填已解析的 session_id/employee_id 至 _conv_route_cache，严禁改写渠道或回复上下文。"""
    cache = getattr(svc, "_conv_route_cache", None)
    if not isinstance(cache, dict):
        return
    entry = cache.get(tid)
    if not isinstance(entry, dict):
        return
    if session_id:
        entry["session_id"] = session_id
    if employee_id:
        entry["employee_id"] = employee_id


# 熔断与异常可见回执文案（严格遵守防泄黑话与零路径清单；启动期失败已统一切流至本体
# `SessionLaunchStage.startup_failure_notices` 唯一真源，彻底废止易误导为服务崩溃的「服务启动异常」）。
_FAILURE_NOTICE_TEXTS: dict[str, str] = {
    "circuit_broken": "这条消息连续尝试后仍未送达处理，未产生新的变更。请稍后重发，若仍无回应再联系管理员查看。",
    "busy_exhausted": "当前对话仍在忙线未能及时接手这条消息，未产生新的变更。请稍等片刻后重发。",
    "turn_failed": "这轮处理意外中断，未能给出完整答复。请核对是否已有部分变更后重发需求。",
}


async def _send_failure_notice_once(
    svc: Any,
    tid: str | None,
    group: list[dict],
    *,
    turn_snapshot: TurnRouteSnapshot,
    reason: str,
    notice_text: str | None = None,
) -> bool:
    """向源外部对话发送 1 条且仅 1 条克制提示（受 MAX_REPLY_FAILED_DEPTH=1 约束）。"""
    from frago.ontology import SESSION_LAUNCH_FAILURE_CODES, render_startup_failure_notice
    from frago.server.services.primary.delivery import MAX_REPLY_FAILED_DEPTH

    channel = (turn_snapshot.channel or "").strip()
    if (
        not channel
        or channel.lower() == "cli"
        or channel in NON_DELIVERABLE_CHANNELS
    ):
        return False
    if any(
        isinstance(m, dict)
        and (
            m.get("type") == "reply_failed"
            or int(m.get("reply_failed_depth") or 0) >= MAX_REPLY_FAILED_DEPTH
        )
        for m in group
    ):
        return False

    reply_ctx = dict(turn_snapshot.reply_context)
    if not reply_ctx:
        rc_cache = getattr(svc, "_reply_context_cache", None) or {}
        cached = (rc_cache.get(f"conv:{tid}") if tid else None) or rc_cache.get(
            f"channel:{channel}"
        )
        if isinstance(cached, dict) and cached:
            reply_ctx = dict(cached)
    if not reply_ctx:
        # 无可用源对话上下文时严禁盲发（避免投向未知目标或误触单测宿主配置）。
        return False

    depth_map = getattr(svc, "_reply_failed_depth", None)
    if not isinstance(depth_map, dict):
        depth_map = {}
        svc._reply_failed_depth = depth_map
    depth_key = str(tid) if tid else f"channel:{channel}"
    cur_depth = max(turn_snapshot.reply_failed_depth, int(depth_map.get(depth_key, 0)))
    if cur_depth >= MAX_REPLY_FAILED_DEPTH:
        return False

    depth_map[depth_key] = MAX_REPLY_FAILED_DEPTH
    if notice_text and notice_text.strip():
        resolved_notice = notice_text.strip()
    elif reason in SESSION_LAUNCH_FAILURE_CODES:
        resolved_notice = render_startup_failure_notice(reason, surface="external_channel")
    elif reason == "startup_failed":
        resolved_notice = render_startup_failure_notice(
            "startup_not_ready", surface="external_channel"
        )
    else:
        resolved_notice = _FAILURE_NOTICE_TEXTS.get(reason, _FAILURE_NOTICE_TEXTS["turn_failed"])
    notice_route = turn_snapshot.to_route_dict()
    notice_route["reply_context"] = reply_ctx
    notice_route["reply_failed_depth"] = MAX_REPLY_FAILED_DEPTH
    notice_route["skip_outbox"] = True
    try:
        await svc.deliver(resolved_notice, notice_route)
        return True
    except Exception:
        logger.warning(
            "Failed to deliver restrained failure notice (conv=%s, reason=%s)",
            tid,
            reason,
            exc_info=True,
        )
        return False
_AGY_SPOOL_PREFIXES = ("prompt-", "employee-", "skill-")
_PREFLIGHT_REJECTION_RE = _re.compile(
    r"eligibility\s+check\s+failed|not\s+authenticated|authentication\s+failed|session\s+expired|quota\s+exceeded",
    _re.IGNORECASE,
)


def _agy_spool_dir() -> Path:
    """Resolve agy prompt spool directory matching drivers/agy.py without modifying agy.py."""
    try:
        from frago.agent_driver.drivers.agy import _agy_prompt_spool_dir

        return _agy_prompt_spool_dir()
    except Exception:
        override = os.environ.get("FRAGO_AGY_PROMPT_SPOOL_DIR")
        if override:
            return Path(override)
        app_override = os.environ.get("FRAGO_AGY_APP_DIR")
        if app_override:
            return Path(app_override) / "frago-prompts"
        return Path.home() / ".frago" / "prompts" / "agy"


def _safe_agy_sid(session_id: str) -> str:
    return "".join(c if (c.isalnum() or c in "_-") else "_" for c in (session_id or "agy"))


def _spool_candidates_for_session(session_ids: set[str]) -> set[Path]:
    """List current agy prompt spool files belonging to the given session id(s)."""
    spool = _agy_spool_dir()
    if not spool.is_dir():
        return set()
    prefixes = tuple(
        f"{p}{_safe_agy_sid(sid)}-"
        for sid in session_ids
        if sid
        for p in _AGY_SPOOL_PREFIXES
    )
    if not prefixes:
        return set()
    found: set[Path] = set()
    with contextlib.suppress(OSError):
        for child in spool.iterdir():
            name = child.name
            if name.endswith(".md") and name.startswith(prefixes):
                found.add(child)
    return found


def _cleanup_new_agy_spool_files(session_ids: set[str], before: set[Path]) -> int:
    """Delete prompt-*.md spool files created for this session during a failed dispatch."""
    after = _spool_candidates_for_session(session_ids)
    removed = 0
    for path in after - before:
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)
            removed += 1
    return removed


def _is_preflight_rejection(exc: BaseException) -> bool:
    """Detect fatal preflight/auth rejections in exception text or captured tmux tail."""
    tail = str(getattr(exc, "tail", "") or "")
    text = f"{exc}\n{tail}"
    return bool(_PREFLIGHT_REJECTION_RE.search(text))


def _consecutive_failures_map(svc: Any) -> dict[str, int]:
    failures = getattr(svc, "_dispatch_consecutive_failures", None)
    if not isinstance(failures, dict):
        failures = {}
        svc._dispatch_consecutive_failures = failures
    return failures


async def queue_consumer_loop(svc: Any) -> None:
    """Router loop: drain queue, derive conv_key, fan out to per-conv workers.

    Phase 4 (删 claude-p): the resident tmux session IS the PA.去喂料门后这里
    从「串行派发」改成「路由分发」：把每条消息按 conv_key 路由到各自的子队列，
    每个 conv 一条独立 worker 协程串行处理（保序）但跨 conv 并发——一个 conv 跑
    长回合（含「先回稍等、后台 worker 续干」）不再阻塞其他 conv 的派发与回复。
    投递仍由 transcript 持续转发器逐 conv 独立完成，与本路由解耦。
    """
    logger.info("PA queue router started (per-conv concurrent dispatch)")
    while True:
        try:
            first = await svc._message_queue.get()
            await asyncio.sleep(0.1)

            messages = [first]
            while not svc._message_queue.empty():
                try:
                    messages.append(svc._message_queue.get_nowait())
                except asyncio.QueueEmpty:
                    break

            # Resolve conv_key for each message, group by conv_key.
            from collections import defaultdict
            grouped: dict[str | None, list[dict]] = defaultdict(list)
            for m in messages:
                tid = svc._resolve_thread_id(m)
                svc._set_msg_thread_id(m, tid)
                grouped[tid].append(m)

            # 路由到各 conv 的子队列，并确保该 conv 有 worker 在跑。
            for tid, group in grouped.items():
                q = svc._conv_queues.get(tid)
                if q is None:
                    q = asyncio.Queue()
                    svc._conv_queues[tid] = q
                q.put_nowait(group)
                svc._ensure_conv_worker(tid)

        except asyncio.CancelledError:
            logger.info("PA queue router cancelled")
            raise
        except Exception:
            logger.exception("Queue router error")
            await asyncio.sleep(1)


def ensure_conv_worker(svc: Any, tid: str | None) -> None:
    """确保该 conv 有一条活 worker 协程；已死/不存在则（重）建。"""
    t = svc._conv_workers.get(tid)
    if t is None or t.done():
        svc._conv_workers[tid] = asyncio.create_task(svc._conv_worker_loop(tid))


async def conv_worker_loop(svc: Any, tid: str | None) -> None:
    """单个 conv 的 worker：串行消费本 conv 子队列，逐组 ``_dispatch_group_tmux``。

    闲置超阈值自行退出回收 worker，子队列保留供下条消息复用（NEVER 删队列，
    避免与 router 的 put 竞态丢消息）；退出后下条路由到该 conv 时由
    ``_ensure_conv_worker`` 的 done 分支重建。
    """
    q = svc._conv_queues[tid]
    idle_exit_s = 300.0
    while True:
        try:
            try:
                group = await asyncio.wait_for(q.get(), timeout=idle_exit_s)
            except TimeoutError:
                if q.empty():
                    svc._conv_workers.pop(tid, None)
                    return
                continue
            await svc._dispatch_group_tmux(tid, group)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("conv worker error (thread=%s)", tid)
            await asyncio.sleep(1)


# ── 真空闲判定（喂料门 + 回收共用）+ runner 懒构造 ──────────────────────────


def is_truly_idle(svc: Any, session_key: str) -> bool:
    """该 key 的常驻会话当前是否真空闲（按实际绑定内核驱动探测）。无活会话视为空闲。"""
    runner = svc._pa_tmux_runner
    if runner is None:
        return True

    meta = getattr(svc, "_conv_session_meta", {}).get(session_key)
    if meta is None and hasattr(runner, "session_meta"):
        meta = runner.session_meta(session_key)

    if (meta or {}).get("agent_kernel") == "coreagent":
        from frago.server.services import coreagent_runner
        from frago.server.services.routing.channel_route_resolver import (
            core_session_id_for_conv,
        )

        slot_key = str((meta or {}).get("slot_key") or session_key).strip()
        core_sid = (meta or {}).get("core_sid") or core_session_id_for_conv(slot_key)
        return not coreagent_runner.busy(core_sid)

    session = runner.session(session_key)
    if session is None:
        return True

    driver_type = (
        getattr(getattr(session, "driver", None), "agent_type", None)
        or (meta or {}).get("agent_kernel")
        or "claude"
    )
    if driver_type == "claude":
        from frago.agent_driver.drivers.claude import is_truly_idle as _is_idle

        return _is_idle(
            session, silence_s=float(svc._watch_config["idle_silence_seconds"])
        )

    if hasattr(session, "is_alive") and not session.is_alive():
        return True

    from frago.server.services.routing.channel_route_resolver import (
        session_id_for_conv_kernel,
    )
    from frago.session.adapters.kernel_adapters import get_kernel_session_adapter

    slot_key = str((meta or {}).get("slot_key") or session_key).strip()
    native_sid = session_id_for_conv_kernel(session_key, driver_type, slot_key=slot_key)
    adapter = get_kernel_session_adapter(driver_type)
    pane_text = session.capture_pane() if hasattr(session, "capture_pane") else None
    verdict = adapter.probe_harness_idle(native_sid, pane_text=pane_text)
    return bool(verdict.is_terminal_idle)


async def wait_until_truly_idle(svc: Any, session_key: str) -> None:
    """等到该会话真空闲再返回（喂料门 / 回合收尾用）。

    给足够大的上限 + 超时日志，别死等一个永远不空闲的会话。无活会话立即返回。
    """
    runner = svc._pa_tmux_runner
    if runner is None:
        return
    meta = getattr(svc, "_conv_session_meta", {}).get(session_key)
    if meta is None and hasattr(runner, "session_meta"):
        meta = runner.session_meta(session_key)
    is_coreagent = (meta or {}).get("agent_kernel") == "coreagent"
    if not is_coreagent and runner.session(session_key) is None:
        return
    max_wait = float(svc._watch_config["feeding_gate_max_seconds"])
    poll = float(svc._watch_config["idle_poll_seconds"])
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max_wait
    while True:
        if await asyncio.to_thread(svc._is_truly_idle, session_key):
            # transcript 判完但窗格可能仍在重绘收尾，补做有界短稳态等待（0.2s 步长、上限 8s）。
            await _settle_terminal_pane_if_busy(svc, session_key)
            return
        if loop.time() >= deadline:
            logger.warning(
                "feeding gate: waited %.0fs for conv=%s to go truly idle, "
                "proceeding anyway", max_wait, session_key,
            )
            return
        await asyncio.sleep(poll)


async def dispatch_group_tmux(
    svc: Any,
    tid: str | None,
    group: list[dict],
    fallback_key: str,
    system_prompt: str,
) -> None:
    """Feed a message group to PA's resident session; delivery is decoupled (Phase 6).

    喂 prompt + 等到真空闲再 return——本方法不再负责投递。投递的唯一来源是
    transcript 持续转发器；ok 分支 NEVER 自己 deliver（否则与转发器双投）。
    """
    from frago.telemetry.trace import trace_entry

    for _m in group:
        if not isinstance(_m, dict):
            continue
        _mtype = _m.get("type", "")
        _channel = _m.get("channel", "") or _mtype
        trace_entry(
            origin="internal",
            subkind="pa",
            data_type="message",
            thread_id=_m.get("thread_id"),
            parent_id=None,
            task_id=_m.get("task_id"),
            data={"queue_msg_type": _mtype, "channel": _m.get("channel")},
            msg_id=_m.get("msg_id"),
            role="pa",
            event=f"收到消息队列: {_channel}",
        )

    merged = svc._format_queue_messages(group)
    session_key = tid or fallback_key

    # 真实 conv_key（非 None / 非 __fallback__）这条路径：把它提到 warm_convs 最前、
    # 去重、截断到上限并持久化，供 server 重启后预热——消首句冷启动。
    if tid:
        svc._record_warm_conv(tid)

    runner = svc._get_pa_tmux_runner()

    from frago.server.services.pa_tmux_runner import _accepts_kwarg
    from frago.server.services.routing.channel_route_resolver import (
        core_session_id_for_conv,
        get_channel_route_resolver,
        resolve_active_slot_for_conv,
        slot_key_for_generation,
    )

    route_info = svc._route_for_group(group)
    channel = str(route_info.get("channel") or "")
    reply_ctx = route_info.get("reply_context") or {}
    resolved = get_channel_route_resolver().resolve(
        channel, tid or "", reply_ctx if isinstance(reply_ctx, dict) else {}
    )

    if _accepts_kwarg(svc._build_bootstrap_prompt, "model_id"):
        bootstrap, _ = svc._build_bootstrap_prompt(
            thread_id=tid, create_reason="message_dispatch", model_id=resolved.model
        )
    else:
        bootstrap, _ = svc._build_bootstrap_prompt(
            thread_id=tid, create_reason="message_dispatch"
        )

    # WP-2: 解析显式人类逃生舱指令 /new 与 /handoff（严格词边界 + 群聊触发门禁）。
    manual_cmd = pa_rotation.parse_explicit_rollover_command(group) if tid else None
    if manual_cmd is not None and manual_cmd.body:
        body_group = [
            {**m, "prompt": manual_cmd.body}
            if isinstance(m, dict) and m.get("type") == "user_message"
            else m
            for m in group
        ]
        merged = svc._format_queue_messages(body_group)

    session_meta_map = getattr(svc, "_conv_session_meta", None)
    active_slot_key, active_gen, db_active_sid = (
        resolve_active_slot_for_conv(tid) if tid else (session_key, 1, None)
    )
    if not active_slot_key:
        active_slot_key = slot_key_for_generation(session_key, active_gen)
    current_sid_before_rollover = (
        db_active_sid
        or _resolve_snapshot_session_id(
            runner, active_slot_key, resolved.agent_kernel
        )
    )

    inbound_msg_id = str(
        route_info.get("inbound_msg_id")
        or route_info.get("msg_id")
        or route_info.get("channel_message_id")
        or ""
    ).strip()
    max_reply_failed_depth = max(
        (int(m.get("reply_failed_depth") or 0) for m in group if isinstance(m, dict)),
        default=0,
    )

    # WP-2 Phase B：延迟切代检查（rollover_pending / rolling_over 故障恢复 / 长静默边界 / /new & /handoff）。
    prepared_rollover = (
        pa_rotation.prepare_pending_rollover_if_needed(
            svc,
            tid,
            current_session_id=current_sid_before_rollover,
            agent_kernel=resolved.agent_kernel,
            channel=channel,
            reply_context=reply_ctx if isinstance(reply_ctx, dict) else {},
            employee_id=resolved.employee_id,
            manual_command=manual_cmd,
        )
        if tid
        else None
    )

    if prepared_rollover is not None and tid:
        pre_flush_snapshot = TurnRouteSnapshot.freeze(
            channel=channel,
            conv_key=session_key,
            session_id=current_sid_before_rollover,
            inbound_msg_id=inbound_msg_id,
            reply_context=reply_ctx if isinstance(reply_ctx, dict) else {},
            employee_id=resolved.employee_id,
            task_id=str(route_info.get("task_id") or ""),
            reply_failed_depth=max_reply_failed_depth,
        )
        # 切代前同步 flush 旧代未投终答，确保零漏答且不串到新代。
        await _flush_conv_delivery_for(
            svc,
            session_key,
            fallback_key=fallback_key,
            turn_route=pre_flush_snapshot.to_route_dict(),
        )
        if hasattr(runner, "evict"):
            with contextlib.suppress(Exception):
                await asyncio.to_thread(runner.evict, session_key)
        pa_watcher.pop_conv_markers(svc, tid)
        svc._watch_mtime.pop(tid, None)
        svc._total_turns.pop(tid, None)
        svc._accumulated_tokens.pop(tid, None)

        target_slot_key = prepared_rollover.new_slot_key
        target_gen = prepared_rollover.to_generation

        # 裸发 /new 或 /handoff：不空跑 LLM，原子切代后直接回标准纯文本。
        if manual_cmd is not None and not manual_cmd.body:
            pa_rotation.commit_prepared_rollover(
                prepared_rollover,
                actual_to_session_id=prepared_rollover.to_session_id,
                agent_kernel=resolved.agent_kernel,
                channel=channel,
                reply_context=reply_ctx if isinstance(reply_ctx, dict) else {},
                employee_id=resolved.employee_id,
                cwd=resolved.cwd,
                binding_fingerprint=resolved.fingerprint,
            )
            if isinstance(session_meta_map, dict):
                bare_meta: dict[str, Any] = {
                    "agent_kernel": resolved.agent_kernel,
                    "cwd": resolved.cwd,
                    "employee_id": resolved.employee_id,
                    "profile_id": resolved.kernel_profile_id or resolved.profile_id,
                    "fingerprint": resolved.fingerprint,
                    "skills": list(resolved.skills),
                    "conv_key": tid,
                    "slot_key": target_slot_key,
                    "generation": target_gen,
                }
                if prepared_rollover.to_session_id:
                    bare_meta["session_id"] = prepared_rollover.to_session_id
                    if resolved.agent_kernel == "coreagent":
                        bare_meta["core_sid"] = prepared_rollover.to_session_id
                session_meta_map[session_key] = bare_meta
            reply_text = pa_rotation.format_manual_rollover_reply(
                manual_cmd,
                has_active_dispatches=prepared_rollover.has_active_dispatches,
            )
            bare_route = pre_flush_snapshot.to_route_dict()
            bare_route["session_id"] = prepared_rollover.to_session_id or current_sid_before_rollover
            bare_route["skip_outbox"] = True
            await svc.deliver(reply_text, bare_route)
            return
    else:
        target_slot_key = active_slot_key
        target_gen = active_gen

    if isinstance(session_meta_map, dict):
        prev_meta = session_meta_map.get(session_key)
        if (
            prepared_rollover is None
            and prev_meta is not None
            and prev_meta.get("fingerprint") != resolved.fingerprint
        ):
            logger.info(
                "Binding fingerprint changed for conv=%s (%s -> %s); evicting old session",
                session_key,
                prev_meta.get("fingerprint"),
                resolved.fingerprint,
            )
            await svc._wait_until_truly_idle(session_key)
            if hasattr(runner, "evict"):
                await asyncio.to_thread(runner.evict, session_key)
            if tid:
                pa_watcher.pop_conv_markers(svc, tid)
                svc._watch_mtime.pop(tid, None)
                svc._total_turns.pop(tid, None)
                svc._accumulated_tokens.pop(tid, None)
        meta_entry: dict[str, Any] = {
            "agent_kernel": resolved.agent_kernel,
            "cwd": resolved.cwd,
            "employee_id": resolved.employee_id,
            "profile_id": resolved.profile_id,
            "fingerprint": resolved.fingerprint,
            "skills": list(resolved.skills),
            "conv_key": tid or session_key,
            "slot_key": target_slot_key,
            "generation": target_gen,
        }
        if resolved.agent_kernel == "coreagent":
            core_sid = core_session_id_for_conv(target_slot_key)
            meta_entry["core_sid"] = core_sid
            meta_entry["session_id"] = core_sid
        elif prepared_rollover is not None:
            if prepared_rollover.to_session_id:
                meta_entry["session_id"] = prepared_rollover.to_session_id
        else:
            existing_sid = _resolve_snapshot_session_id(
                runner,
                target_slot_key,
                resolved.agent_kernel,
                fallback_sid=str((prev_meta or {}).get("session_id") or "") or None,
            )
            if existing_sid:
                meta_entry["session_id"] = existing_sid
        session_meta_map[session_key] = meta_entry

    from frago.server.services.pa_prompts import (
        PA_FALLBACK_BOUNDARY_NOTE,
        PA_SYSTEM_PROMPT,
        build_pa_system_prompt,
    )

    effective_system_prompt = (
        build_pa_system_prompt(channel, reply_style=resolved.reply_style)
        if system_prompt == PA_SYSTEM_PROMPT
        else system_prompt
    )
    parts = [effective_system_prompt]
    if session_key == fallback_key:
        parts.append(PA_FALLBACK_BOUNDARY_NOTE)
    if resolved.business_context_block:
        parts.append(resolved.business_context_block)
    if prepared_rollover is not None and prepared_rollover.carry_context:
        handoff_content = str(prepared_rollover.artifact.get("content") or "").strip()
        if handoff_content:
            parts.append(handoff_content)
    parts.append(bootstrap)
    full_bootstrap = "\n\n".join(parts)
    if resolved.skills:
        try:
            from frago.skills.skill_prompt import embed_skills, load_skills

            loaded_skills = load_skills(resolved.skills)
            if loaded_skills:
                full_bootstrap = embed_skills(
                    full_bootstrap, loaded_skills, user_text=bootstrap
                )
        except Exception:
            logger.debug("Dispatch embed_skills failed for conv=%s", session_key, exc_info=True)

    # 冻结本轮不可变路由快照：flush_conv_delivery 与双键 outbox 严格绑定本轮上下文。
    initial_sid = (
        prepared_rollover.to_session_id
        if prepared_rollover is not None
        else _resolve_snapshot_session_id(runner, target_slot_key, resolved.agent_kernel)
    )
    turn_snapshot = TurnRouteSnapshot.freeze(
        channel=channel,
        conv_key=session_key,
        session_id=initial_sid,
        inbound_msg_id=inbound_msg_id,
        reply_context=reply_ctx if isinstance(reply_ctx, dict) else {},
        employee_id=resolved.employee_id,
        task_id=str(route_info.get("task_id") or ""),
        reply_failed_depth=max_reply_failed_depth,
    )
    inflight_map = _inflight_routes_map(svc)
    active_snapshot = turn_snapshot
    if tid:
        inflight_map[tid] = active_snapshot
        _sync_route_cache_metadata(
            svc,
            tid,
            session_id=initial_sid,
            employee_id=resolved.employee_id,
        )
        if (
            channel
            and channel.lower() != "cli"
            and channel not in NON_DELIVERABLE_CHANNELS
        ):
            pa_watcher._watched_convs_set(svc).add(tid)
            try:
                from frago.session.service import (
                    SessionOntologyService,
                    can_write_ontology_store,
                )

                session_svc = SessionOntologyService()
                if can_write_ontology_store(session_svc):
                    session_svc.upsert_channel_outbound_route(
                        tid,
                        channel=channel,
                        reply_context=reply_ctx if isinstance(reply_ctx, dict) else None,
                        session_id=initial_sid,
                        employee_id=resolved.employee_id,
                        agent_kernel=resolved.agent_kernel,
                    )
            except Exception:  # noqa: BLE001
                logger.debug(
                    "Persist outbound channel route failed on dispatch (conv=%s)",
                    tid,
                    exc_info=True,
                )

    input_len = len(merged)
    logger.info(
        "Queue consumer [tmux]: sending %d merged messages to PA (thread=%s, slot=%s, gen=%d, kernel=%s, employee=%s, %d chars)",
        len(group), tid, target_slot_key, target_gen, resolved.agent_kernel, resolved.employee_id or "-", len(merged),
    )

    from frago.agent_driver.tmux_session import TmuxSendError, TmuxStartupError

    # 禁常规热轮调用 _seed_marker / 置位 _bootstrapping_convs：
    # 仅真正冷启动（或显式换代启动）才锚定 baseline。
    is_cold_start = (
        prepared_rollover is not None
        or _is_cold_start_session(runner, target_slot_key, resolved.agent_kernel)
    )

    def _on_ready(_key: str) -> None:
        svc._seed_marker(tid)
        if tid:
            svc._bootstrapping_convs.discard(tid)

    base_run_kwargs: dict[str, Any] = {}
    if _accepts_kwarg(runner.run, "agent_type"):
        base_run_kwargs.update(
            agent_type=resolved.agent_kernel,
            cwd=resolved.cwd,
            env=resolved.env,
            model=resolved.model,
            profile_id=resolved.kernel_profile_id or resolved.profile_id,
            employee_id=resolved.employee_id,
            binding_fingerprint=resolved.fingerprint,
        )
    if _accepts_kwarg(runner.run, "slot_key"):
        base_run_kwargs["slot_key"] = target_slot_key
    if _accepts_kwarg(runner.run, "generation"):
        base_run_kwargs["generation"] = target_gen

    failures_map = _consecutive_failures_map(svc)
    busy_retries = 0

    try:
        while True:
            step_cold_start = is_cold_start or _is_cold_start_session(
                runner, session_key, resolved.agent_kernel
            )
            run_kwargs: dict[str, Any] = dict(base_run_kwargs)
            if step_cold_start:
                run_kwargs["bootstrap"] = full_bootstrap
                run_kwargs["on_ready"] = _on_ready
                if tid:
                    svc._bootstrapping_convs.add(tid)
            else:
                run_kwargs["bootstrap"] = None
                if tid:
                    svc._bootstrapping_convs.discard(tid)

            spool_sids: set[str] = {session_key}
            live_session = runner.session(session_key) if hasattr(runner, "session") else None
            live_sid = getattr(live_session, "session_id", None) if live_session is not None else None
            if isinstance(live_sid, str) and live_sid:
                spool_sids.add(live_sid)
            spool_before = (
                _spool_candidates_for_session(spool_sids)
                if resolved.agent_kernel == "agy"
                else set()
            )

            try:
                result = await asyncio.to_thread(
                    runner.run, session_key, merged, **run_kwargs,
                )
                if step_cold_start and tid:
                    svc._bootstrapping_convs.discard(tid)
                break
            except TmuxStartupError as startup_exc:
                from frago.agent_driver.startup_readiness import diagnose_harness_startup_block
                from frago.ontology import (
                    classify_launch_failure_reason,
                    render_startup_failure_notice,
                )

                diag_reason = classify_launch_failure_reason(startup_exc)
                diag_notice = render_startup_failure_notice(
                    diag_reason, surface="external_channel"
                )
                with contextlib.suppress(Exception):
                    diag = diagnose_harness_startup_block(
                        agent_kernel_id=resolved.agent_kernel,
                        delivery_surface="external_channel",
                        pane_tail=str(getattr(startup_exc, "tail", "") or ""),
                        explicit_reason_code=getattr(startup_exc, "reason_code", None),
                        exc=startup_exc,
                    )
                    diag_reason = str(diag.get("reason_code") or diag_reason)
                    diag_notice = str(diag.get("notice") or diag_notice)
                logger.exception(
                    "PA tmux session failed to start (thread=%s, reason_code=%s); dropping this round "
                    "to avoid infinite re-enqueue",
                    tid,
                    diag_reason,
                )
                if tid:
                    svc._bootstrapping_convs.discard(tid)
                if resolved.agent_kernel == "agy":
                    _cleanup_new_agy_spool_files(spool_sids, spool_before)
                failures_map.pop(session_key, None)
                _writeback_schedules_for(svc, group, status="failed")
                await _send_failure_notice_once(
                    svc,
                    tid,
                    group,
                    turn_snapshot=active_snapshot,
                    reason=diag_reason,
                    notice_text=diag_notice,
                )
                return
            except Exception as exc:
                if tid:
                    svc._bootstrapping_convs.discard(tid)
                from frago.ontology import STARTUP_FAILURE_NOTICES

                is_startup_send_block = isinstance(exc, TmuxSendError) and (
                    getattr(exc, "error_kind", None)
                    in {
                        "startup_auth_or_trust_blocked",
                        "session_record_missing",
                        "startup_process_exited",
                    }
                    or getattr(exc, "reason_code", None) in STARTUP_FAILURE_NOTICES
                )
                if (
                    type(exc).__name__ in {"CoreAgentUnavailable", "AuthWallError"}
                    or is_startup_send_block
                ):
                    from frago.agent_driver.startup_readiness import diagnose_harness_startup_block
                    from frago.ontology import (
                        classify_launch_failure_reason,
                        render_startup_failure_notice,
                    )

                    diag_reason = classify_launch_failure_reason(exc)
                    diag_notice = render_startup_failure_notice(
                        diag_reason, surface="external_channel"
                    )
                    pane_tail = str(getattr(exc, "tail", "") or str(exc))
                    explicit_rc = getattr(exc, "reason_code", None) or diag_reason
                    with contextlib.suppress(Exception):
                        diag = diagnose_harness_startup_block(
                            agent_kernel_id=resolved.agent_kernel,
                            delivery_surface="external_channel",
                            pane_tail=pane_tail,
                            explicit_reason_code=explicit_rc,
                            exc=exc,
                        )
                        diag_reason = str(diag.get("reason_code") or diag_reason)
                        diag_notice = str(diag.get("notice") or diag_notice)
                    logger.warning(
                        "PA kernel startup unavailable/blocked (thread=%s, kernel=%s, reason_code=%s): %s",
                        tid,
                        resolved.agent_kernel,
                        diag_reason,
                        exc,
                    )
                    if resolved.agent_kernel == "agy":
                        _cleanup_new_agy_spool_files(spool_sids, spool_before)
                    failures_map.pop(session_key, None)
                    _writeback_schedules_for(svc, group, status="failed")
                    await _send_failure_notice_once(
                        svc,
                        tid,
                        group,
                        turn_snapshot=active_snapshot,
                        reason=diag_reason,
                        notice_text=diag_notice,
                    )
                    return
                if resolved.agent_kernel == "agy":
                    post_session = runner.session(session_key) if hasattr(runner, "session") else None
                    post_sid = getattr(post_session, "session_id", None) if post_session is not None else None
                    if isinstance(post_sid, str) and post_sid:
                        spool_sids.add(post_sid)
                    removed = _cleanup_new_agy_spool_files(spool_sids, spool_before)
                    if removed:
                        logger.debug(
                            "Cleaned %d failed agy prompt spool file(s) (thread=%s)",
                            removed, tid,
                        )

                # busy 原位保序退避：严禁 put 回全局 _message_queue 队尾破坏同 conv FIFO。
                if isinstance(exc, TmuxSendError) and getattr(exc, "error_kind", None) == "busy":
                    busy_retries += 1
                    if busy_retries > MAX_BUSY_INPLACE_RETRIES:
                        logger.error(
                            "PA tmux pane stayed busy after %d in-place retries "
                            "(thread=%s, session_key=%s); circuit-breaking group without re-queue",
                            MAX_BUSY_INPLACE_RETRIES,
                            tid,
                            session_key,
                        )
                        trace_entry(
                            origin="internal",
                            subkind="pa",
                            data_type="error",
                            thread_id=tid,
                            parent_id=None,
                            task_id=None,
                            data={
                                "session_key": session_key,
                                "error_type": type(exc).__name__,
                                "error_kind": "busy",
                                "busy_retries": MAX_BUSY_INPLACE_RETRIES,
                            },
                            msg_id=inbound_msg_id or None,
                            role="pa",
                            event="PA 窗格持续忙线已原地熔断",
                        )
                        _writeback_schedules_for(svc, group, status="failed")
                        await _send_failure_notice_once(
                            svc,
                            tid,
                            group,
                            turn_snapshot=active_snapshot,
                            reason="busy_exhausted",
                        )
                        return

                    busy_backoff = min(
                        BUSY_RETRY_BASE_BACKOFF_S * (2 ** min(busy_retries - 1, 4)),
                        BUSY_RETRY_MAX_BACKOFF_S,
                    )
                    logger.warning(
                        "PA tmux pane busy (thread=%s, inplace_retry=%d/%d, backoff=%.1fs); "
                        "waiting in-place to preserve FIFO order: %s",
                        tid,
                        busy_retries,
                        MAX_BUSY_INPLACE_RETRIES,
                        busy_backoff,
                        exc,
                    )
                    await _settle_terminal_pane_if_busy(
                        svc,
                        session_key,
                        poll_s=BUSY_WAIT_POLL_S,
                        max_wait_s=BUSY_WAIT_MAX_S,
                    )
                    await asyncio.sleep(busy_backoff)
                    continue

                prev_retries = max(
                    (int(m.get(_DISPATCH_RETRY_KEY, 0)) for m in group if isinstance(m, dict)),
                    default=0,
                )
                next_retry = prev_retries + 1
                consec = failures_map.get(session_key, 0) + 1
                failures_map[session_key] = consec

                is_send_err = isinstance(exc, TmuxSendError)
                preflight_rejected = _is_preflight_rejection(exc)
                should_evict = preflight_rejected or consec >= EVICT_AFTER_CONSECUTIVE_SEND_FAILURES

                if should_evict and hasattr(runner, "evict"):
                    logger.warning(
                        "PA tmux dispatch evicting unhealthy session (thread=%s, session_key=%s, "
                        "consecutive_failures=%d, preflight_rejected=%s, error_type=%s): %s",
                        tid, session_key, consec, preflight_rejected, type(exc).__name__, exc,
                    )
                    with contextlib.suppress(Exception):
                        await asyncio.to_thread(runner.evict, session_key)
                    if tid:
                        pa_watcher.pop_conv_markers(svc, tid)
                        svc._watch_mtime.pop(tid, None)

                if next_retry > MAX_DISPATCH_RETRIES:
                    failures_map.pop(session_key, None)
                    msg_ids = [
                        str(m.get("msg_id") or m.get("task_id") or "")
                        for m in group
                        if isinstance(m, dict)
                    ]
                    logger.error(
                        "PA tmux run failed after %d retries (thread=%s, session_key=%s, "
                        "error_type=%s, msg_ids=%s); circuit-breaking group to prevent infinite loop: %s",
                        MAX_DISPATCH_RETRIES,
                        tid,
                        session_key,
                        type(exc).__name__,
                        msg_ids,
                        exc,
                    )
                    trace_entry(
                        origin="internal",
                        subkind="pa",
                        data_type="error",
                        thread_id=tid,
                        parent_id=None,
                        task_id=None,
                        data={
                            "session_key": session_key,
                            "error_type": type(exc).__name__,
                            "error": str(exc)[:300],
                            "retries": MAX_DISPATCH_RETRIES,
                            "msg_ids": msg_ids,
                        },
                        msg_id=msg_ids[0] if msg_ids else None,
                        role="pa",
                        event="PA 投喂失败达到上限已熔断",
                    )
                    _writeback_schedules_for(svc, group, status="failed")
                    await _send_failure_notice_once(
                        svc,
                        tid,
                        group,
                        turn_snapshot=active_snapshot,
                        reason="circuit_broken",
                    )
                    return

                backoff = min(
                    DISPATCH_RETRY_BASE_BACKOFF_S * (2 ** (next_retry - 1)),
                    DISPATCH_RETRY_MAX_BACKOFF_S,
                )
                log_fn = logger.warning if is_send_err else logger.exception
                log_fn(
                    "PA tmux run failed (thread=%s, error_type=%s, retry=%d/%d, backoff=%.1fs); "
                    "re-enqueueing group: %s",
                    tid,
                    type(exc).__name__,
                    next_retry,
                    MAX_DISPATCH_RETRIES,
                    backoff,
                    exc,
                )
                await asyncio.sleep(backoff)
                for m in group:
                    if isinstance(m, dict):
                        m[_DISPATCH_RETRY_KEY] = next_retry
                    await svc._message_queue.put(m)
                return

        # 若本轮冷启动期间才完成原生 session_id 认领，只补齐冻结快照的 session_id。
        resolved_post_sid = _resolve_snapshot_session_id(
            runner, target_slot_key, resolved.agent_kernel, fallback_sid=active_snapshot.session_id
        )
        if resolved_post_sid and active_snapshot.session_id != resolved_post_sid:
            active_snapshot = replace(active_snapshot, session_id=resolved_post_sid)
            if tid:
                inflight_map[tid] = active_snapshot
            if isinstance(session_meta_map, dict) and session_key in session_meta_map:
                session_meta_map[session_key]["session_id"] = resolved_post_sid
            if tid:
                _sync_route_cache_metadata(
                    svc,
                    tid,
                    session_id=resolved_post_sid,
                    employee_id=resolved.employee_id,
                )
                if (
                    channel
                    and channel.lower() != "cli"
                    and channel not in NON_DELIVERABLE_CHANNELS
                ):
                    try:
                        from frago.session.service import (
                            SessionOntologyService,
                            can_write_ontology_store,
                        )

                        session_svc = SessionOntologyService()
                        if can_write_ontology_store(session_svc):
                            session_svc.upsert_channel_outbound_route(
                                tid,
                                channel=channel,
                                reply_context=reply_ctx if isinstance(reply_ctx, dict) else None,
                                session_id=resolved_post_sid,
                                employee_id=resolved.employee_id,
                                agent_kernel=resolved.agent_kernel,
                            )
                    except Exception:  # noqa: BLE001
                        logger.debug(
                            "Update outbound route post-claim failed (conv=%s)",
                            tid,
                            exc_info=True,
                        )

        if result.status not in {"ok", "needs_input"}:
            if tid:
                svc._bootstrapping_convs.discard(tid)
            for m in group:
                if isinstance(m, dict):
                    m.pop(_DISPATCH_RETRY_KEY, None)

            consec = failures_map.get(session_key, 0) + 1
            failures_map[session_key] = consec

            from frago.session.ask import redact_secrets

            raw_detail = (result.text or result.raw_delta or "").strip()
            redacted_detail = redact_secrets(raw_detail)[:200] if raw_detail else ""
            msg_ids = [
                str(m.get("msg_id") or m.get("task_id") or "")
                for m in group
                if isinstance(m, dict)
            ]

            logger.warning(
                "Queue consumer [tmux]: PA turn did not finish "
                "(thread=%s, status=%s, consecutive_failures=%d, detail=%s)",
                tid,
                result.status,
                consec,
                redacted_detail or "<empty>",
            )
            trace_entry(
                origin="internal",
                subkind="pa",
                data_type="error",
                thread_id=tid,
                parent_id=None,
                task_id=None,
                data={
                    "session_key": session_key,
                    "status": result.status,
                    "consecutive_failures": consec,
                    "detail": redacted_detail,
                    "msg_ids": msg_ids,
                },
                msg_id=msg_ids[0] if msg_ids else None,
                role="pa",
                event="PA 回合未正常完成",
            )

            if consec >= EVICT_AFTER_CONSECUTIVE_SEND_FAILURES and hasattr(runner, "evict"):
                logger.warning(
                    "PA tmux dispatch evicting unhealthy session after %d non-ok turn(s) "
                    "(thread=%s, session_key=%s, status=%s)",
                    consec,
                    tid,
                    session_key,
                    result.status,
                )
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(runner.evict, session_key)
                failures_map.pop(session_key, None)
                if tid:
                    pa_watcher.pop_conv_markers(svc, tid)
                    svc._watch_mtime.pop(tid, None)

            _writeback_schedules_for(svc, group, status="failed")
            await _send_failure_notice_once(
                svc,
                tid,
                group,
                turn_snapshot=active_snapshot,
                reason="turn_failed",
            )
            return

        # WP-2 Phase B commit: 新代首轮正常完成（ok / needs_input）后才经 Ring 3 契约提交切代；
        # 失败时保留 rolling_over 状态与持久化 SessionHandoffArtifact 供下次幂等续切。
        if prepared_rollover is not None and tid:
            commit_sid = (
                resolved_post_sid
                if resolved_post_sid and resolved_post_sid not in (tid, target_slot_key)
                else prepared_rollover.to_session_id
            )
            pa_rotation.commit_prepared_rollover(
                prepared_rollover,
                actual_to_session_id=commit_sid,
                agent_kernel=resolved.agent_kernel,
                channel=channel,
                reply_context=reply_ctx if isinstance(reply_ctx, dict) else {},
                employee_id=resolved.employee_id,
                cwd=resolved.cwd,
                binding_fingerprint=resolved.fingerprint,
            )

        failures_map.pop(session_key, None)
        for m in group:
            if isinstance(m, dict):
                m.pop(_DISPATCH_RETRY_KEY, None)

        text = result.text or ""

        # Token accounting drives rotation (rough char/4 estimate).
        estimated_tokens = (input_len + len(text)) // 4
        if tid:
            svc._total_turns[tid] = svc._total_turns.get(tid, 0) + 1
            svc._accumulated_tokens[tid] = svc._accumulated_tokens.get(tid, 0) + estimated_tokens
        else:
            svc._fallback_total_turns += 1
            svc._fallback_accumulated_tokens += estimated_tokens

        # Phase 1: 撞上阻断门（认证墙 / agent 自抛的选择菜单）。
        if result.status == "needs_input":
            turn_reason = getattr(result, "reason_code", None)
            if turn_reason:
                from frago.agent_driver.startup_readiness import diagnose_harness_startup_block
                from frago.ontology import (
                    is_human_action_startup_failure,
                    render_startup_failure_notice,
                )

                if is_human_action_startup_failure(turn_reason):
                    diag_reason = str(turn_reason)
                    diag_notice = render_startup_failure_notice(
                        diag_reason, surface="external_channel"
                    )
                    with contextlib.suppress(Exception):
                        diag = diagnose_harness_startup_block(
                            agent_kernel_id=resolved.agent_kernel,
                            delivery_surface="external_channel",
                            pane_tail=str(result.text or result.raw_delta or ""),
                            explicit_reason_code=diag_reason,
                        )
                        diag_reason = str(diag.get("reason_code") or diag_reason)
                        diag_notice = str(diag.get("notice") or diag_notice)
                    logger.warning(
                        "PA turn blocked by human-action diagnostic "
                        "(thread=%s, kernel=%s, reason_code=%s)",
                        tid,
                        resolved.agent_kernel,
                        diag_reason,
                    )
                    failures_map.pop(session_key, None)
                    _writeback_schedules_for(svc, group, status="failed")
                    await _send_failure_notice_once(
                        svc,
                        tid,
                        group,
                        turn_snapshot=active_snapshot,
                        reason=diag_reason,
                        notice_text=diag_notice,
                    )
                    return
            logger.info(
                "Queue consumer [tmux]: PA needs_input at blocking gate (thread=%s)", tid
            )
            svc._suspended_convs.add(tid)
            await svc._deliver_needs_input(tid, group, result.raw_delta)
            return

        svc._suspended_convs.discard(tid)

        runner_text_logged = len(text)
        logger.info(
            "Queue consumer [tmux]: turn fed; draining delivery before next turn "
            "(first-end_turn %d chars, thread=%s)", runner_text_logged, tid,
        )
        _writeback_schedules_for(svc, group, status="dispatched")

        # Drain-Before-Next-Turn：等到真空闲后、离开单 conv 串行协程前同步刷清本轮终答，
        # 严格绑定本轮冻结快照投递，根治 0.6s 覆盖竞态。
        await svc._wait_until_truly_idle(session_key)
        await _flush_conv_delivery_for(
            svc,
            session_key,
            fallback_key=fallback_key,
            turn_route=active_snapshot.to_route_dict(),
        )

        # WP-2 Phase A：回合收尾同步真实水位并按三轴默认策略评估（仅持久化 rollover_pending，零提前拉起、零盲敲 /compact）。
        if tid:
            pa_rotation.evaluate_post_turn_rollover(
                svc,
                tid,
                session_id=active_snapshot.session_id,
                slot_key=target_slot_key,
                agent_kernel=resolved.agent_kernel,
                channel=channel,
                reply_context=reply_ctx if isinstance(reply_ctx, dict) else {},
                employee_id=resolved.employee_id,
            )
    finally:
        if tid and inflight_map.get(tid) is active_snapshot:
            inflight_map.pop(tid, None)


# ── conv_key 路由 + scheduled 回写 + needs_input 阻断门（Phase 4） ────────────

# Phase 1: 阻断门可见 pane → "需要你选/确认"回复文本。raw_delta 在 needs_input
# 分支下是整屏可见 pane（含 TUI 边框/页脚 chrome），抠掉纯装饰行只留菜单/问题。
_GATE_CHROME = _re.compile(
    r"^\s*(?:[╭╮╯╰│─┌┐└┘├┤┬┴┼]+\s*$|[╭╮╯╰┌┐└┘├┤┬┴┼].*"
    r"|—\s*for shortcuts|esc to interrupt|⏵|\?\s+for shortcuts)",
)


def resolve_thread_id(msg: dict) -> str | None:
    """Resolve which resident session a queue message routes to (Phase 3: conv_key).

    去账本后路由退化成纯 conv_key：入站消息在 ingestion 时已派生 ``conv_key``
    并随消息携带；这里直接读它。无 conv_key（scheduled / internal / reflection
    等无会话单元的消息）返回 None → 路由到 fallback 常驻会话。
    """
    conv_key = msg.get("conv_key")
    if conv_key:
        return str(conv_key)
    # 兼容旧字段名 thread_id（worker_done / 内部消息可能仍带）。
    tid = msg.get("thread_id")
    return str(tid) if tid else None


def set_msg_thread_id(msg: dict, thread_id: str | None) -> None:
    """Backfill thread_id on msg dict for downstream tracing."""
    if thread_id is not None:
        msg["thread_id"] = thread_id


def _writeback_schedules_for(
    svc: Any, group: list[dict], *, status: str = "dispatched"
) -> None:
    """Invoke svc._writeback_schedules uniformly while staying compatible with 1-arg mocks."""
    fn = getattr(svc, "_writeback_schedules", None)
    if callable(fn):
        if status == "dispatched":
            fn(group)
            return
        try:
            fn(group, status=status)
            return
        except TypeError:
            pass
    writeback_schedules(svc, group, status=status)


def writeback_schedules(svc: Any, group: list[dict], *, status: str = "dispatched") -> None:
    """Record the outcome for each scheduled task in this group.

    Phase 2: with the JSON decision protocol gone, schedule status no longer
    keys off run/reply actions. A delivered turn that consumed a scheduled_task
    marks that schedule ``dispatched`` (or ``failed`` when the turn did not
    finish) so the scheduler doesn't see it as stuck.
    """
    if not svc._scheduler_service:
        return
    for m in group:
        if not isinstance(m, dict):
            continue
        sid = svc._schedule_msg_map.pop(m.get("msg_id", ""), None)
        if sid:
            svc._scheduler_service.update_schedule_result(sid, status)


def format_needs_input_prompt(raw_delta: str) -> str:
    lines = [
        ln.strip(" │").rstrip()
        for ln in (raw_delta or "").splitlines()
        if ln.strip() and not _GATE_CHROME.match(ln)
    ]
    menu = "\n".join(ln for ln in lines if ln).strip()
    if not menu:
        return "需要你确认才能继续，请回复你的选择。"
    return f"需要你选择 / 确认才能继续：\n\n{menu}"


async def deliver_needs_input(
    svc: Any, tid: str | None, group: list[dict], raw_delta: str
) -> None:
    """把阻断门提示作为一条普通回复投递回触发该轮的渠道。"""
    text = svc._format_needs_input_prompt(raw_delta)
    route = svc._route_for_group(group)
    channel = route.get("channel", "") or route.get("type", "")
    if not channel:
        logger.warning(
            "needs_input gate hit but no channel to reply (thread=%s); dropping prompt", tid
        )
        return
    await svc.deliver(text, route)
