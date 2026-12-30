"""独立 ``CallbackInbox`` 空闲合并投递调度器（Option A 路径 1）。

与人类 ``Next Task`` 队列（``workbench_queue.py``）严格物理分轨：
- 唯一权威状态真源为 ``AsyncDispatchJob`` / ``CallbackDeliveryProcess``；
- 严格遵守三类优先级硬闸：
  ``Tier 1（人类主动输入 / Next Task） > Tier 2（待拍板交互决策卡） > Tier 3（子会话异步回执）``；
- 对满足闲态条件的发起方会话执行防抖合并（默认 400ms）、跨进程锁原子认领（``queued -> delivering``）、
  历史幂等去重、批量信封（``<frago-async-callbacks>``）投递，以及失败回退（``delivering -> queued``）。
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections.abc import Sequence
from typing import Any

from frago.server.services import workbench_queue
from frago.server.services.timer_wheel import TimerHandle, get_default_timer_scheduler
from frago.session import async_dispatch, record_reader

logger = logging.getLogger(__name__)

_DEBOUNCE_TIMERS_LOCK = threading.Lock()
_DEBOUNCE_TIMERS: dict[str, TimerHandle] = {}


def _record_field(rec: Any, key: str) -> Any:
    if isinstance(rec, dict):
        return rec.get(key)
    return getattr(rec, key, None)


def _record_text(rec: Any) -> str:
    payload = _record_field(rec, "payload")
    if isinstance(payload, dict):
        text = payload.get("text")
        if isinstance(text, str):
            return text
        content = payload.get("content")
        if isinstance(content, str):
            return content
    return ""


def _is_callback_already_in_history(
    session_id: str,
    job_id: str,
    *,
    records: Sequence[Any] | None = None,
) -> bool:
    """检查发起方会话历史里是否已真实收到过同 ``job_id`` 的回执（严格只看 user.say / context.inject）。"""
    jid = (job_id or "").strip()
    if not jid:
        return False
    if records is None:
        try:
            records = record_reader.read_records(session_id, limit=500)
        except Exception as exc:  # noqa: BLE001
            logger.warning("查重读取发起方会话历史失败（session=%s, job=%s）：%s", session_id, jid, exc)
            return False

    single_pat = re.compile(rf'<frago-async-callback\b[^>]*\bjob_id="{re.escape(jid)}"')
    batch_id_pat = re.compile(
        rf'\bjob_id=(?:"{re.escape(jid)}"|{re.escape(jid)}(?![A-Za-z0-9_.-]))'
    )
    for rec in records:
        kind = str(_record_field(rec, "kind") or "")
        if kind not in ("user.say", "context.inject"):
            continue
        text = _record_text(rec)
        if not text:
            continue
        if single_pat.search(text):
            return True
        if "<frago-async-callbacks" in text and batch_id_pat.search(text):
            return True
    return False


def callback_inbox_blocked_reason(
    session_id: str,
    *,
    records: Sequence[Any] | None = None,
    check_inject_lock: bool = True,
    readonly: bool = False,
) -> str | None:
    """评估此刻 ``CallbackInbox`` 是否被高优先级门禁阻塞。

    返回 ``None`` 表示安全空闲可投递；否则返回具体阻塞原因码：
    ``blocked_by_card`` / ``human_queue_pending`` / ``injecting`` / ``session_busy`` / ``not_stopped``。
    """
    sid = (session_id or "").strip()
    if not sid:
        return "invalid_session"

    if records is None:
        try:
            records = record_reader.read_records(sid, tail=True, limit=200)
        except Exception as exc:  # noqa: BLE001
            logger.warning("评估 CallbackInbox 阻塞门控读取会话记录失败（session=%s）：%s", sid, exc)
            records = []

    if workbench_queue.has_interactive_card_in_tail_turns(
        records, window=workbench_queue.TAIL_TURN_WINDOW
    ):
        return "blocked_by_card"

    q_items = (
        workbench_queue.list_queue_readonly(sid) if readonly else workbench_queue.list_queue(sid)
    )
    if len(
        async_dispatch.filter_human_next_task_items(
            sid,
            q_items,
            strip_disk=not readonly,
        )
    ) > 0:
        return "human_queue_pending"

    if check_inject_lock:
        directory = workbench_queue.queue_dir(sid)
        persisted_state = workbench_queue._read_queue_state(directory)
        if workbench_queue._is_cross_process_injecting(sid, persisted_state):
            return "injecting"

    if workbench_queue.is_session_busy(sid):
        return "session_busy"

    if (
        records
        and workbench_queue.detect_stop_turn_id(records) is None
        and workbench_queue._get_ontology_error_settled_ts(sid, records=records) is None
    ):
        return "not_stopped"

    return None


def try_deliver_callback_inbox(
    caller_session_id: str,
    *,
    debounce_ms: int = async_dispatch.CALLBACK_INBOX_DEBOUNCE_MS,
    records: Sequence[Any] | None = None,
) -> dict[str, Any]:
    """尝试在安全空闲窗口内原子认领并合并投递 ``caller_session_id`` 的 ``CallbackInbox``。"""
    sid = (caller_session_id or "").strip()
    if not sid:
        return {"delivered": False, "reason": "invalid_session", "delivered_job_ids": [], "count": 0}

    # WP-2: 沿 superseded_by 链重定向回调至当前活跃代，并持久化 redirected_from。
    redir = async_dispatch.resolve_effective_callback_target(sid)
    if redir.get("pending_claim"):
        return {"delivered": False, "reason": "pending_claim", "delivered_job_ids": [], "count": 0}
    if redir.get("redirected_from") and redir.get("target_session_id"):
        new_sid = str(redir["target_session_id"]).strip()
        if new_sid and new_sid != sid:
            orig_sid = sid
            for pending_job in async_dispatch.list_callback_inbox_jobs(orig_sid, states=("queued", "delivering")):
                jp = async_dispatch.dispatch_store_dir() / f"{pending_job.job_id}.json"
                with async_dispatch.locked_file(jp):
                    disk_job = async_dispatch.load_dispatch_job(jp)
                    if disk_job is not None and disk_job.caller_session_id == orig_sid:
                        disk_job.redirected_from = disk_job.redirected_from or orig_sid
                        if not disk_job.caller_conv_key and redir.get("conv_key"):
                            disk_job.caller_conv_key = str(redir["conv_key"])
                        disk_job.caller_session_id = new_sid
                        disk_job.wait_disposition = None
                        disk_job.unreachable_since = None
                        disk_job.unreachable_scan_count = 0
                        async_dispatch.save_dispatch_job(disk_job)
            async_dispatch.register_active_callback_caller(new_sid)
            async_dispatch.unregister_active_callback_caller(orig_sid)
            sid = new_sid

    with workbench_queue.cross_process_inject_guard(sid) as acquired:
        if not acquired:
            return {"delivered": False, "reason": "injecting", "delivered_job_ids": [], "count": 0}

        if records is None:
            try:
                records = record_reader.read_records(sid, tail=True, limit=500)
            except Exception as exc:  # noqa: BLE001
                logger.warning("尝试投递 CallbackInbox 读取会话记录失败（session=%s）：%s", sid, exc)
                records = []

        reason = callback_inbox_blocked_reason(
            sid,
            records=records,
            check_inject_lock=False,
        )
        if reason is not None:
            mapped_disp = "session_busy" if reason == "injecting" else reason
            if mapped_disp in async_dispatch.CALLBACK_WAIT_DISPOSITIONS:
                try:
                    async_dispatch.refresh_caller_jobs_wait_disposition(
                        sid,
                        disposition=mapped_disp,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "刷新 CallbackInbox 等待态失败（session=%s, disposition=%s）：%s",
                        sid,
                        mapped_disp,
                        exc,
                    )
            return {"delivered": False, "reason": reason, "delivered_job_ids": [], "count": 0}

        # 先尝试自愈超时卡在 delivering 的遗留项，并打上首次 eligible 观察时间戳
        async_dispatch.recover_stale_delivering_callbacks(sid)
        try:
            async_dispatch.refresh_caller_jobs_wait_disposition(
                sid,
                disposition="eligible",
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("刷新 CallbackInbox eligible 等待态失败（session=%s）：%s", sid, exc)
        claimed = async_dispatch.claim_ready_callbacks_for_session(
            sid,
            delivery_channel="idle_batch",
            has_human_next_task=False,
            blocked_by_card=False,
            is_session_busy=False,
            debounce_ms=debounce_ms,
        )
        if not claimed:
            pending_queued = async_dispatch.list_callback_inbox_jobs(sid, states=("queued",))
            if pending_queued and debounce_ms > 0:
                now_ms = int(time.time() * 1000)
                newest_ms = max(
                    (
                        async_dispatch._iso_to_epoch_ms(j.worker_finished_at)
                        or async_dispatch._iso_to_epoch_ms(j.updated_at)
                        or async_dispatch._iso_to_epoch_ms(j.created_at)
                        or now_ms
                    )
                    for j in pending_queued
                )
                remaining_ms = max(1, debounce_ms - max(0, now_ms - newest_ms))
                return {
                    "delivered": False,
                    "reason": "debouncing",
                    "remaining_debounce_ms": remaining_ms,
                    "delivered_job_ids": [],
                    "count": 0,
                }
            return {
                "delivered": False,
                "reason": "debouncing" if pending_queued else "empty",
                "delivered_job_ids": [],
                "count": 0,
            }

        already_delivered: list[async_dispatch.AsyncDispatchJob] = []
        to_send: list[async_dispatch.AsyncDispatchJob] = []
        for job in claimed:
            if _is_callback_already_in_history(sid, job.job_id, records=records):
                already_delivered.append(job)
            else:
                to_send.append(job)

        if already_delivered:
            async_dispatch.finalize_claimed_callbacks(sid, already_delivered, success=True)

        if not to_send:
            return {
                "delivered": True,
                "deduped": True,
                "reason": "deduped_already_present",
                "delivered_job_ids": [j.job_id for j in already_delivered],
                "count": 0,
            }

        # 发送前再次确认没有在窗口期间突发写入人类 Next Task 或交互卡
        if len(
            async_dispatch.filter_human_next_task_items(
                sid,
                workbench_queue.list_queue(sid),
                strip_disk=True,
            )
        ) > 0:
            async_dispatch.finalize_claimed_callbacks(
                sid, to_send, success=False, reason="Deferred: human Next Task arrived before send"
            )
            try:
                async_dispatch.refresh_caller_jobs_wait_disposition(
                    sid,
                    disposition="human_queue_pending",
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "刷新 CallbackInbox human_queue_pending 等待态失败（session=%s）：%s",
                    sid,
                    exc,
                )
            return {
                "delivered": False,
                "reason": "human_queue_pending",
                "delivered_job_ids": [j.job_id for j in already_delivered],
                "count": 0,
            }

        batch_prompt = async_dispatch.format_callback_batch_prompt(
            to_send,
            delivery="idle-batch",
        )
        cwd_hint = next((j.caller_cwd for j in to_send if j.caller_cwd), None)
        sent = False
        send_err: str | None = None
        try:
            sent = bool(workbench_queue._send_prompt(sid, batch_prompt, cwd_hint))
        except Exception as exc:  # noqa: BLE001
            sent = False
            send_err = str(exc)
            logger.warning(
                "CallbackInbox 合并投递失败，回退 queued（session=%s, count=%d, err=%s）",
                sid,
                len(to_send),
                send_err,
            )

        if sent:
            cancel_debounced_callback_drain(sid)
            async_dispatch.finalize_claimed_callbacks(sid, to_send, success=True)
            _notify_channel_callback_wakeup(sid)
            broadcast_kind = "delivered"
            broadcast_reason = "callback_inbox_delivered"
            broadcast_job_id = to_send[-1].job_id if to_send else None
            outcome = {
                "delivered": True,
                "reason": "delivered",
                "delivered_job_ids": [j.job_id for j in claimed],
                "count": len(to_send),
            }
        else:
            async_dispatch.finalize_claimed_callbacks(
                sid,
                to_send,
                success=False,
                reason=send_err or "Target session did not accept callback batch",
            )
            broadcast_kind = "retry"
            broadcast_reason = "callback_inbox_retry"
            broadcast_job_id = None
            outcome = {
                "delivered": False,
                "reason": "send_failed",
                "error": send_err or "not_accepted",
                "delivered_job_ids": [j.job_id for j in already_delivered],
                "count": 0,
            }

    # 广播放在释放 cross_process_inject_guard 之后，缩短临界区持锁时间
    broadcast_callback_inbox_updated(sid, reason=broadcast_reason)
    if broadcast_kind == "delivered":
        broadcast_dispatch_updated(sid, job_id=broadcast_job_id)
    return outcome


def _notify_channel_callback_wakeup(caller_session_id: str) -> str | None:
    """跨进程安全通知外部渠道转发器：异步回传已唤醒归属某外部渠道的会话。

    1. 优先在 SQLite ``channel_conversations`` 单调推进 ``updated_at``（跨进程可见，
       兼容独立监听进程或子进程触发投递时 ``PrimaryAgentService._instance is None``）。
    2. 若当前进程内存在活跃 ``PrimaryAgentService`` 单例，立刻将该 ``conv_key`` 纳入受监看集
       并清除 ``_watch_mtime`` 缓存，消除重启/空闲回收/超 7 天窗口后的异步漏投递。
    """
    sid = (caller_session_id or "").strip()
    if not sid:
        return None
    conv_key: str | None = None
    try:
        from frago.session.service import (
            SessionOntologyService,
            can_write_ontology_store,
        )

        session_svc = SessionOntologyService()
        if can_write_ontology_store(session_svc):
            conv_key = session_svc.touch_channel_callback_wakeup(sid)
    except Exception:  # noqa: BLE001
        logger.debug("刷新外部渠道回调唤醒时间戳失败（session=%s）", sid, exc_info=True)

    if conv_key:
        try:
            from frago.server.services.primary_agent_service import PrimaryAgentService

            pa = PrimaryAgentService._instance
            if pa is not None and hasattr(pa, "ensure_conv_watched"):
                pa.ensure_conv_watched(conv_key, session_id=sid, clear_mtime=True)
        except Exception:  # noqa: BLE001
            logger.debug(
                "进程内注册外部渠道回调监看失败（conv=%s, session=%s）",
                conv_key,
                sid,
                exc_info=True,
            )
    return conv_key


def _build_callback_inbox_ws_message(
    caller_session_id: str,
    *,
    reason: str = "callback_inbox",
    inbox_rev: int | None = None,
) -> dict[str, Any]:
    from frago.server.websocket import MessageType, create_message, get_server_boot_id

    sid = (caller_session_id or "").strip()
    resolved_rev = (
        int(inbox_rev)
        if inbox_rev is not None
        else int(async_dispatch.get_caller_inbox_rev(sid))
    )
    return create_message(
        MessageType.SESSION_UPDATED,
        {
            "session_id": sid,
            "reason": reason,
            "inbox_rev": resolved_rev,
            "server_boot_id": get_server_boot_id(),
        },
    )


async def broadcast_callback_inbox_updated_async(
    caller_session_id: str,
    *,
    reason: str = "callback_inbox",
    inbox_rev: int | None = None,
) -> None:
    """在异步协程上下文中广播发起方 ``CallbackInbox`` 变更（供前端 ``useCallbackInbox`` 即时刷新）。"""
    sid = (caller_session_id or "").strip()
    if not sid:
        return
    try:
        from frago.server.websocket import manager

        msg = _build_callback_inbox_ws_message(sid, reason=reason, inbox_rev=inbox_rev)
        await manager.broadcast(msg)
    except Exception:  # noqa: BLE001
        logger.debug("广播 CallbackInbox 变更失败（session=%s）", sid, exc_info=True)


def broadcast_callback_inbox_updated(
    caller_session_id: str,
    *,
    reason: str = "callback_inbox",
    inbox_rev: int | None = None,
) -> None:
    """跨线程安全广播发起方 ``CallbackInbox`` 变更，无活跃事件循环时静默跳过。"""
    sid = (caller_session_id or "").strip()
    if not sid:
        return
    try:
        import asyncio

        from frago.server.services.workbench_stream_bridge import WorkbenchStreamBridge
        from frago.server.websocket import manager

        bridge = WorkbenchStreamBridge.get_instance()
        loop = bridge._loop
        if loop is None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return
        if loop.is_closed():
            return
        msg = _build_callback_inbox_ws_message(sid, reason=reason, inbox_rev=inbox_rev)
        asyncio.run_coroutine_threadsafe(manager.broadcast(msg), loop)
    except Exception:  # noqa: BLE001
        logger.debug("跨线程广播 CallbackInbox 变更失败（session=%s）", sid, exc_info=True)


def _build_dispatch_ws_message(
    caller_session_id: str,
    *,
    job_id: str | None = None,
    dispatch_rev: int | None = None,
) -> dict[str, Any]:
    from frago.server.websocket import MessageType, create_message, get_server_boot_id

    sid = (caller_session_id or "").strip()
    resolved_rev = (
        int(dispatch_rev)
        if dispatch_rev is not None
        else int(async_dispatch.get_caller_dispatch_rev(sid))
    )
    return create_message(
        MessageType.SESSION_UPDATED,
        {
            "session_id": sid,
            "reason": "dispatch_updated",
            "job_id": (job_id or "").strip() or None,
            "dispatch_rev": resolved_rev,
            "server_boot_id": get_server_boot_id(),
        },
    )


async def broadcast_dispatch_updated_async(
    caller_session_id: str,
    *,
    job_id: str | None = None,
    dispatch_rev: int | None = None,
) -> None:
    """在异步协程上下文中广播父会话派遣过程变更（``reason=dispatch_updated``）。"""
    sid = (caller_session_id or "").strip()
    if not sid:
        return
    try:
        from frago.server.websocket import manager

        msg = _build_dispatch_ws_message(sid, job_id=job_id, dispatch_rev=dispatch_rev)
        await manager.broadcast(msg)
    except Exception:  # noqa: BLE001
        logger.debug("广播派遣变更失败（session=%s）", sid, exc_info=True)


def broadcast_dispatch_updated(
    caller_session_id: str,
    *,
    job_id: str | None = None,
    dispatch_rev: int | None = None,
) -> None:
    """跨线程安全广播父会话派遣过程变更（``reason=dispatch_updated``），无活跃事件循环时静默跳过。"""
    sid = (caller_session_id or "").strip()
    if not sid:
        return
    try:
        import asyncio

        from frago.server.services.workbench_stream_bridge import WorkbenchStreamBridge
        from frago.server.websocket import manager

        bridge = WorkbenchStreamBridge.get_instance()
        loop = bridge._loop
        if loop is None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return
        if loop.is_closed():
            return
        msg = _build_dispatch_ws_message(sid, job_id=job_id, dispatch_rev=dispatch_rev)
        asyncio.run_coroutine_threadsafe(manager.broadcast(msg), loop)
    except Exception:  # noqa: BLE001
        logger.debug("跨线程广播派遣变更失败（session=%s）", sid, exc_info=True)


def cancel_debounced_callback_drain(caller_session_id: str) -> None:
    """取消指定发起方会话尚未触发的防抖延迟合并投递定时器。"""
    sid = (caller_session_id or "").strip()
    if not sid:
        return
    with _DEBOUNCE_TIMERS_LOCK:
        timer = _DEBOUNCE_TIMERS.pop(sid, None)
    if timer is not None:
        timer.cancel()


def schedule_debounced_callback_drain(
    caller_session_id: str,
    *,
    delay_ms: int = async_dispatch.CALLBACK_INBOX_DEBOUNCE_MS,
    debounce_ms: int = async_dispatch.CALLBACK_INBOX_DEBOUNCE_MS,
) -> int:
    """为发起方会话调度单次防抖合并投递；窗口内新回执到达时重置计时器以自然合批。"""
    sid = (caller_session_id or "").strip()
    if not sid:
        return 0
    wait_ms = max(20, int(delay_ms) + 20)

    handle_box: list[TimerHandle | None] = [None]

    def _fire() -> None:
        with _DEBOUNCE_TIMERS_LOCK:
            if _DEBOUNCE_TIMERS.get(sid) is handle_box[0]:
                _DEBOUNCE_TIMERS.pop(sid, None)
        try:
            outcome = try_deliver_callback_inbox(sid, debounce_ms=debounce_ms)
            if outcome.get("reason") == "debouncing":
                remaining = int(outcome.get("remaining_debounce_ms") or debounce_ms)
                schedule_debounced_callback_drain(
                    sid,
                    delay_ms=remaining,
                    debounce_ms=debounce_ms,
                )
        except Exception:  # noqa: BLE001
            logger.warning("防抖合并投递异常（session=%s）", sid, exc_info=True)

    with _DEBOUNCE_TIMERS_LOCK:
        old = _DEBOUNCE_TIMERS.pop(sid, None)
        timer = get_default_timer_scheduler().schedule(wait_ms / 1000.0, _fire)
        handle_box[0] = timer
        _DEBOUNCE_TIMERS[sid] = timer
    if old is not None:
        old.cancel()
    return wait_ms


def patrol_callback_inboxes(
    *,
    debounce_ms: int = async_dispatch.CALLBACK_INBOX_DEBOUNCE_MS,
) -> list[str]:
    """巡检所有存在待投递回执的发起方会话，安全空闲时合并投递。"""
    try:
        async_dispatch.ensure_active_dispatch_index_initialized()
    except Exception as exc:  # noqa: BLE001
        logger.warning("后台巡检冷建活跃派发索引失败：%s", exc)
    try:
        async_dispatch._maybe_cleanup_stale_callback_claim_locks()
    except Exception as exc:  # noqa: BLE001
        logger.warning("后台巡检清理陈旧回调认领锁失败：%s", exc)
    delivered_sids: list[str] = []
    callers = sorted(async_dispatch.list_active_callback_callers())
    for sid in callers:
        try:
            async_dispatch.recover_stale_delivering_callbacks(sid)
            pending = async_dispatch.list_callback_inbox_jobs(sid, states=("queued", "delivering"))
            if not pending:
                async_dispatch.unregister_active_callback_caller(sid)
                continue
            outcome = try_deliver_callback_inbox(
                sid,
                debounce_ms=debounce_ms,
            )
            if outcome.get("delivered"):
                delivered_sids.append(sid)
        except Exception:  # noqa: BLE001
            logger.warning("巡检 CallbackInbox 异常（session=%s）", sid, exc_info=True)
    return delivered_sids
