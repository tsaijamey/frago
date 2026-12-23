"""PA 队列路由 / 按 conv 并发派发（Phase 4 抽出）。

接 svc 首参的自由函数，跨方法调用走 svc.<method>。行为与原 PrimaryAgentService.
_queue_consumer_loop / _ensure_conv_worker / _conv_worker_loop 逐字一致（self → svc）。
核心 _dispatch_group_tmux 仍在门面（经 svc 调用）。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re as _re
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# Bounded retry / backoff / eviction guard for PA resident tmux dispatch (#149).
MAX_DISPATCH_RETRIES = 3
DISPATCH_RETRY_BASE_BACKOFF_S = 2.0
DISPATCH_RETRY_MAX_BACKOFF_S = 30.0
EVICT_AFTER_CONSECUTIVE_SEND_FAILURES = 2
_DISPATCH_RETRY_KEY = "_dispatch_retry_count"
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

        core_sid = (meta or {}).get("core_sid") or core_session_id_for_conv(session_key)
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

    native_sid = session_id_for_conv_kernel(session_key, driver_type)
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
    bootstrap, _ = svc._build_bootstrap_prompt(
        thread_id=tid, create_reason="message_dispatch"
    )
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
    )

    route_info = svc._route_for_group(group)
    channel = str(route_info.get("channel") or "")
    reply_ctx = route_info.get("reply_context") or {}
    resolved = get_channel_route_resolver().resolve(
        channel, tid or "", reply_ctx if isinstance(reply_ctx, dict) else {}
    )

    session_meta_map = getattr(svc, "_conv_session_meta", None)
    if isinstance(session_meta_map, dict):
        prev_meta = session_meta_map.get(session_key)
        if prev_meta is not None and prev_meta.get("fingerprint") != resolved.fingerprint:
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
                svc._last_delivered_marker.pop(tid, None)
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
        }
        if resolved.agent_kernel == "coreagent":
            meta_entry["core_sid"] = core_session_id_for_conv(session_key)
        session_meta_map[session_key] = meta_entry

    from frago.server.services.pa_prompts import (
        PA_FALLBACK_BOUNDARY_NOTE,
        PA_SYSTEM_PROMPT,
        build_pa_system_prompt,
    )

    effective_system_prompt = (
        build_pa_system_prompt(channel)
        if system_prompt == PA_SYSTEM_PROMPT
        else system_prompt
    )
    parts = [effective_system_prompt]
    if session_key == fallback_key:
        parts.append(PA_FALLBACK_BOUNDARY_NOTE)
    if resolved.business_context_block:
        parts.append(resolved.business_context_block)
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

    input_len = len(merged)
    logger.info(
        "Queue consumer [tmux]: sending %d merged messages to PA (thread=%s, kernel=%s, employee=%s, %d chars)",
        len(group), tid, resolved.agent_kernel, resolved.employee_id or "-", len(merged),
    )

    from frago.agent_driver.tmux_session import TmuxSendError, TmuxStartupError, TurnResult

    # on_ready：bootstrap 注入后、真实 prompt 提交前锚定转发器 baseline。期间把
    # conv 标记 bootstrapping，转发器跳过该 conv，规避「bootstrap 回复被当新终答
    # 抢先投出」的竞态；seed 完成即清标记，转发器恢复盯本轮终答。
    def _on_ready(_key: str) -> None:
        nonlocal live_session
        current = runner.session(session_key) if hasattr(runner, "session") else None
        # Only a new/resumed session needs a baseline. Re-anchoring an
        # already watched live session can hide a callback's pending reply.
        if not (
            tid in svc._last_delivered_marker
            and current is not None
            and current is live_session
            and current.is_alive()
            and current.has_live_agent() is not False
        ):
            svc._seed_marker(tid)
        live_session = current
        if tid:
            svc._bootstrapping_convs.discard(tid)

    run_kwargs: dict[str, Any] = {
        "bootstrap": full_bootstrap,
        "on_ready": _on_ready,
    }
    if _accepts_kwarg(runner.run, "agent_type"):
        run_kwargs.update(
            agent_type=resolved.agent_kernel,
            cwd=resolved.cwd,
            env=resolved.env,
            model=resolved.model,
            profile_id=resolved.kernel_profile_id or resolved.profile_id,
            employee_id=resolved.employee_id,
            binding_fingerprint=resolved.fingerprint,
        )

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
    failures_map = _consecutive_failures_map(svc)

    async def _run_pending_group() -> TurnResult:
        nonlocal spool_before
        # A busy rejection happens before submission. Keep this group in
        # its conv worker so later messages cannot overtake it, and use the
        # feeding-gate budget rather than the hard-failure retry budget.
        loop = asyncio.get_running_loop()
        busy_deadline: float | None = None
        while True:
            if tid:
                svc._bootstrapping_convs.add(tid)
            try:
                return await asyncio.to_thread(runner.run, session_key, merged, **run_kwargs)
            except TmuxSendError as exc:
                if exc.error_kind != "busy":
                    raise
                if tid:
                    svc._bootstrapping_convs.discard(tid)
                if busy_deadline is None:
                    busy_deadline = loop.time() + float(svc._watch_config["feeding_gate_max_seconds"])
                    logger.info("PA pane busy; waiting to feed pending group (thread=%s)", tid)
                poll = float(svc._watch_config["idle_poll_seconds"])
                while True:
                    remaining = busy_deadline - loop.time()
                    if remaining <= 0:
                        raise
                    await asyncio.sleep(min(poll, remaining))
                    if loop.time() >= busy_deadline:
                        raise
                    try:
                        idle = await asyncio.to_thread(svc._is_truly_idle, session_key)
                    except Exception:
                        logger.debug("PA busy idle probe unavailable (thread=%s)", tid, exc_info=True)
                        continue
                    if loop.time() >= busy_deadline:
                        raise
                    if idle:
                        # Callback work may have created spool files while we
                        # waited; only a subsequent attempt's new files belong
                        # to that attempt's failure cleanup.
                        if resolved.agent_kernel == "agy":
                            session = runner.session(session_key) if hasattr(runner, "session") else None
                            sid = getattr(session, "session_id", None)
                            if isinstance(sid, str) and sid:
                                spool_sids.add(sid)
                            spool_before = _spool_candidates_for_session(spool_sids)
                        break

    try:
        result = await _run_pending_group()
    except TmuxStartupError:
        logger.exception(
            "PA tmux session failed to start (thread=%s); dropping this round "
            "to avoid infinite re-enqueue", tid,
        )
        if tid:
            svc._bootstrapping_convs.discard(tid)
        if resolved.agent_kernel == "agy":
            _cleanup_new_agy_spool_files(spool_sids, spool_before)
        failures_map.pop(session_key, None)
        _writeback_schedules_for(svc, group, status="failed")
        return
    except Exception as exc:
        if tid:
            svc._bootstrapping_convs.discard(tid)
        if isinstance(exc, TmuxSendError) and exc.error_kind == "busy":
            logger.warning("PA pane still busy after feeding-gate timeout (thread=%s); group not submitted", tid)
            _writeback_schedules_for(svc, group, status="failed")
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
                svc._last_delivered_marker.pop(tid, None)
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

        # The kernel owns the terminal outcome. Do not record successful dispatch or
        # requeue a group that the kernel may already have partially processed.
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
                svc._last_delivered_marker.pop(tid, None)
                svc._watch_mtime.pop(tid, None)

        _writeback_schedules_for(svc, group, status="failed")
        return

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
        logger.info(
            "Queue consumer [tmux]: PA needs_input at blocking gate (thread=%s)", tid
        )
        svc._suspended_convs.add(tid)
        await svc._deliver_needs_input(tid, group, result.raw_delta)
        return

    svc._suspended_convs.discard(tid)

    # Phase 6: ok 分支 NEVER 自己 deliver——投递已交给 transcript 持续转发器。
    runner_text_logged = len(text)
    logger.info(
        "Queue consumer [tmux]: turn fed; delivery deferred to watcher "
        "(first-end_turn %d chars, thread=%s)", runner_text_logged, tid,
    )
    _writeback_schedules_for(svc, group, status="dispatched")

    # 等到真空闲再收尾：确保本轮（含异步续干）全部落定、转发器已投，再考虑轮换。
    await svc._wait_until_truly_idle(session_key)

    # Rotation is token-driven; Phase 7: 就地驱动 /compact 真压上下文、会话保活。
    if svc._should_rotate(tid):
        await svc._compact_tmux_session(tid)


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
