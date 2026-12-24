"""PA transcript 持续转发器（Phase 4 抽出）。

接 svc 首参的自由函数；fallback 常量由门面传入，跨方法调用走 svc.<method>。行为与原
PrimaryAgentService._eval_conv_transcript / _watch_poll / _seed_marker /
_transcript_watch_loop / _watch_tick 逐字一致（self → svc）。
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

logger = logging.getLogger(__name__)


def _resolve_conv_transcript_target(svc: Any, conv_key: str) -> tuple[str, str]:
    """解析该 conv 当前应读取的 ``(agent_kernel, cwd)``。

    优先读取已记录的常驻会话元数据；若尚未运行，则仅当 ``ChannelRouteResolver``
    命中显式绑定或渠道默认配置（或该 conv 已在路由缓存且非默认 claude 回退）时采纳解析结果，
    否则回退为 ``("claude", str(Path.home()))`` 以兼容既有单测桩行为。
    """
    from frago.ontology.runtime import is_kernel_disabled

    default_kernel = "coreagent" if is_kernel_disabled("claude") else "claude"
    meta = getattr(svc, "_conv_session_meta", {}).get(conv_key)
    if meta:
        return str(meta.get("agent_kernel") or default_kernel), str(
            meta.get("cwd") or str(Path.home())
        )
    runner = getattr(svc, "_pa_tmux_runner", None)
    if runner is not None and hasattr(runner, "session_meta"):
        rmeta = runner.session_meta(conv_key)
        if rmeta:
            return str(rmeta.get("agent_kernel") or default_kernel), str(
                rmeta.get("cwd") or str(Path.home())
            )
    try:
        from frago.server.services.routing.channel_route_resolver import (
            get_channel_route_resolver,
        )
        from frago.server.services.routing.conv_key import channel_from_conv_key

        route_cache = getattr(svc, "_conv_route_cache", {}).get(conv_key) or {}
        channel = str(route_cache.get("channel") or "").strip() or channel_from_conv_key(conv_key)
        reply_ctx = route_cache.get("reply_context") or {}
        resolved = get_channel_route_resolver().resolve(
            channel, conv_key, reply_ctx if isinstance(reply_ctx, dict) else {}
        )
        if resolved.matched_by != "fallback" or (
            conv_key in getattr(svc, "_conv_route_cache", {})
            and resolved.agent_kernel != default_kernel
        ):
            return resolved.agent_kernel, resolved.cwd or str(Path.home())
    except Exception:  # noqa: BLE001
        logger.debug("Resolve conv transcript target failed for %s", conv_key, exc_info=True)
    return default_kernel, str(Path.home())


def _verdict_to_turn_completion(
    kernel: str, native_sid: str, verdict: Any, *, explicit_marker: str | None = None
) -> SimpleNamespace:
    text = getattr(verdict, "final_text", "") or ""
    done = bool(getattr(verdict, "done", False))
    marker = explicit_marker
    if not marker and done:
        digest = hashlib.sha256(f"{kernel}:{native_sid}:{text}".encode()).hexdigest()[:16]
        marker = f"{kernel}:{digest}"
    return SimpleNamespace(
        done=done,
        final_text=text,
        last_uuid=marker,
        tool_decision_cards=[],
    )


def _active_slot_key_for_conv(svc: Any, conv_key: str) -> str:
    """解析逻辑 ``conv_key`` 当前活跃的 ``slot_key``（G1 等于 ``conv_key``，G2+ 为 ``conv_key#g<N>``）。"""
    meta = (getattr(svc, "_conv_session_meta", None) or {}).get(conv_key)
    if isinstance(meta, dict) and meta.get("slot_key"):
        return str(meta["slot_key"]).strip()
    runner = getattr(svc, "_pa_tmux_runner", None)
    if runner is not None and hasattr(runner, "active_slot_key"):
        slot = str(runner.active_slot_key(conv_key) or "").strip()
        if slot:
            return slot
    try:
        from frago.server.services.routing.channel_route_resolver import (
            resolve_active_slot_for_conv,
        )

        slot, _gen, _sid = resolve_active_slot_for_conv(conv_key)
        if slot:
            return slot
    except Exception:  # noqa: BLE001
        pass
    return conv_key


def eval_conv_transcript(svc: Any, conv_key: str) -> Any | None:
    """按 conv 当前活跃代（``slot_key``）绑定的实际内核读取会话转录/状态，返回 TurnCompletion-like（无则 None）。"""
    kernel, cwd = _resolve_conv_transcript_target(svc, conv_key)
    slot_key = _active_slot_key_for_conv(svc, conv_key)

    if kernel == "claude":
        from frago.agent_driver.drivers.claude import claude_session_uuid
        from frago.session.transcript_completion import (
            evaluate_file,
            locate_transcript,
        )

        sid = claude_session_uuid(slot_key)
        path = locate_transcript(sid, cwd=cwd)
        if path is None:
            return None
        return evaluate_file(path)

    if kernel == "coreagent":
        from frago.server.services.routing.channel_route_resolver import (
            core_session_id_for_conv,
        )
        from frago.session import coreagent_store
        from frago.session.transcript_completion import evaluate_file

        core_sid = core_session_id_for_conv(slot_key)
        path = coreagent_store.find_session_file(core_sid)
        if path is None:
            return None
        return evaluate_file(path)

    from frago.server.services.routing.channel_route_resolver import (
        session_id_for_conv_kernel,
    )
    from frago.session.adapters.kernel_adapters import get_kernel_session_adapter

    native_sid = (
        session_id_for_conv_kernel(conv_key, kernel, slot_key=slot_key)
        if slot_key and slot_key != conv_key
        else session_id_for_conv_kernel(conv_key, kernel)
    )
    adapter = get_kernel_session_adapter(kernel)

    if kernel == "opencode":
        from frago.session import opencode_store

        turn = opencode_store.latest_turn(native_sid)
        if turn is not None:
            marker = turn.final_message_id or f"opencode:{turn.parent_id}:{turn.completed_at}"
            return SimpleNamespace(
                done=bool(turn.done),
                final_text=turn.text or "",
                last_uuid=marker if turn.done else None,
                tool_decision_cards=[],
            )
        verdict = adapter.probe_turn_completion(native_sid)
        if getattr(verdict, "unknown", False):
            return None
        return _verdict_to_turn_completion(kernel, native_sid, verdict)

    path = adapter.locate_transcript(native_sid)
    if path is None:
        return None
    verdict = adapter.probe_turn_completion(native_sid, path=path)
    if getattr(verdict, "unknown", False):
        return None
    explicit_marker: str | None = None
    if kernel == "codex":
        from frago.session import codex_store

        turn = codex_store.latest_turn(native_sid) or codex_store.latest_turn_from_path(path)
        if turn is not None and turn.turn_id:
            explicit_marker = f"codex:{turn.turn_id}"
    elif kernel == "agy":
        verdict_turn_id = getattr(verdict, "turn_id", None)
        if verdict_turn_id:
            explicit_marker = f"agy:{verdict_turn_id}"
    return _verdict_to_turn_completion(kernel, native_sid, verdict, explicit_marker=explicit_marker)


def watch_poll(
    svc: Any, conv_key: str, since_mtime: float | None
) -> tuple[float | None, Any | None]:
    """转发器专用：stat transcript，mtime 没变就跳过全量解析（省每拍重读几 MB）。"""
    import os as _os

    kernel, cwd = _resolve_conv_transcript_target(svc, conv_key)
    slot_key = _active_slot_key_for_conv(svc, conv_key)

    if kernel == "claude":
        from frago.agent_driver.drivers.claude import claude_session_uuid
        from frago.session.transcript_completion import (
            evaluate_file,
            locate_transcript,
        )

        sid = claude_session_uuid(slot_key)
        path = locate_transcript(sid, cwd=cwd)
        if path is None:
            return None, None
        try:
            mtime = _os.path.getmtime(path)
        except OSError:
            return None, None
        if since_mtime is not None and mtime <= since_mtime:
            return mtime, None  # 未变，跳过全量解析
        return mtime, evaluate_file(path)

    if kernel == "coreagent":
        from frago.server.services.routing.channel_route_resolver import (
            core_session_id_for_conv,
        )
        from frago.session import coreagent_store
        from frago.session.transcript_completion import evaluate_file

        core_sid = core_session_id_for_conv(slot_key)
        path = coreagent_store.find_session_file(core_sid)
        if path is None:
            return None, None
        try:
            mtime = _os.path.getmtime(path)
        except OSError:
            return None, None
        if since_mtime is not None and mtime <= since_mtime:
            return mtime, None
        return mtime, evaluate_file(path)

    if kernel == "opencode":
        from frago.server.services.routing.channel_route_resolver import (
            session_id_for_conv_kernel,
        )
        from frago.session import opencode_store
        from frago.session.adapters.kernel_adapters import get_kernel_session_adapter

        native_sid = (
            session_id_for_conv_kernel(conv_key, "opencode", slot_key=slot_key)
            if slot_key and slot_key != conv_key
            else session_id_for_conv_kernel(conv_key, "opencode")
        )
        turn = opencode_store.latest_turn(native_sid)
        if turn is not None:
            pseudo_mtime = (
                float(turn.completed_at) / 1000.0
                if turn.completed_at is not None
                else None
            )
            if (
                since_mtime is not None
                and pseudo_mtime is not None
                and pseudo_mtime <= since_mtime
            ):
                return pseudo_mtime, None
            marker = (
                (turn.final_message_id or f"opencode:{turn.parent_id}:{turn.completed_at}")
                if turn.done
                else None
            )
            return pseudo_mtime, SimpleNamespace(
                done=bool(turn.done),
                final_text=turn.text or "",
                last_uuid=marker,
                tool_decision_cards=[],
            )
        verdict = get_kernel_session_adapter("opencode").probe_turn_completion(native_sid)
        if getattr(verdict, "unknown", False):
            return None, None
        return None, _verdict_to_turn_completion("opencode", native_sid, verdict)

    from frago.server.services.routing.channel_route_resolver import (
        session_id_for_conv_kernel,
    )
    from frago.session.adapters.kernel_adapters import get_kernel_session_adapter

    native_sid = (
        session_id_for_conv_kernel(conv_key, kernel, slot_key=slot_key)
        if slot_key and slot_key != conv_key
        else session_id_for_conv_kernel(conv_key, kernel)
    )
    adapter = get_kernel_session_adapter(kernel)
    path = adapter.locate_transcript(native_sid)
    if path is None:
        return None, None
    try:
        mtime = _os.path.getmtime(path)
    except OSError:
        return None, None
    if since_mtime is not None and mtime <= since_mtime:
        return mtime, None
    verdict = adapter.probe_turn_completion(native_sid, path=path)
    if getattr(verdict, "unknown", False):
        return mtime, None
    explicit_marker = None
    if kernel == "codex":
        from frago.session import codex_store

        turn = codex_store.latest_turn(native_sid) or codex_store.latest_turn_from_path(path)
        if turn is not None and turn.turn_id:
            explicit_marker = f"codex:{turn.turn_id}"
    elif kernel == "agy":
        verdict_turn_id = getattr(verdict, "turn_id", None)
        if verdict_turn_id:
            explicit_marker = f"agy:{verdict_turn_id}"
    return mtime, _verdict_to_turn_completion(
        kernel, native_sid, verdict, explicit_marker=explicit_marker
    )


def _delivery_lock_for(svc: Any, conv_key: str) -> asyncio.Lock:
    """返回指定对话的单协程投递互斥锁，防 watch_tick 与 flush_conv_delivery 重入双投。"""
    locks = getattr(svc, "_conv_delivery_locks", None)
    if not isinstance(locks, dict):
        locks = {}
        svc._conv_delivery_locks = locks
    lock = locks.get(conv_key)
    if lock is None:
        lock = asyncio.Lock()
        locks[conv_key] = lock
    return lock


def resolve_conv_session_id(svc: Any, conv_key: str) -> str:
    """解析 ``conv_key`` 当前绑定的实际会话 ID（未知则返回空串）。"""
    meta = (getattr(svc, "_conv_session_meta", None) or {}).get(conv_key)
    if isinstance(meta, dict):
        sid = str(meta.get("session_id") or meta.get("core_sid") or "").strip()
        if sid:
            return sid
    runner = getattr(svc, "_pa_tmux_runner", None)
    if runner is not None:
        if hasattr(runner, "session_meta"):
            rmeta = runner.session_meta(conv_key)
            if isinstance(rmeta, dict):
                sid = str(rmeta.get("session_id") or rmeta.get("core_sid") or "").strip()
                if sid:
                    return sid
        if hasattr(runner, "session"):
            sess = runner.session(conv_key)
            if sess is not None:
                native = str(getattr(sess, "native_session_id", "") or "").strip()
                if native:
                    return native
    route_cache = (getattr(svc, "_conv_route_cache", None) or {}).get(conv_key)
    if isinstance(route_cache, dict):
        cached_sid = str(route_cache.get("session_id") or "").strip()
        if cached_sid:
            return cached_sid
    kernel = str((meta or {}).get("agent_kernel") or "").strip()
    if not kernel and runner is not None and hasattr(runner, "session_meta"):
        rmeta = runner.session_meta(conv_key)
        if isinstance(rmeta, dict):
            kernel = str(rmeta.get("agent_kernel") or "").strip()
    if kernel:
        try:
            from frago.server.services.routing.channel_route_resolver import (
                session_id_for_conv_kernel,
            )

            slot_key = _active_slot_key_for_conv(svc, conv_key)
            resolved = str(
                (
                    session_id_for_conv_kernel(conv_key, kernel, slot_key=slot_key)
                    if slot_key and slot_key != conv_key
                    else session_id_for_conv_kernel(conv_key, kernel)
                )
                or ""
            ).strip()
            if resolved and resolved != conv_key:
                return resolved
        except Exception:  # noqa: BLE001
            logger.debug("Resolve session_id failed for conv=%s", conv_key, exc_info=True)
    return ""


def _resolve_conv_employee_id(svc: Any, conv_key: str) -> str | None:
    meta = (getattr(svc, "_conv_session_meta", None) or {}).get(conv_key)
    if isinstance(meta, dict) and meta.get("employee_id"):
        return str(meta["employee_id"]).strip() or None
    runner = getattr(svc, "_pa_tmux_runner", None)
    if runner is not None and hasattr(runner, "session_meta"):
        rmeta = runner.session_meta(conv_key)
        if isinstance(rmeta, dict) and rmeta.get("employee_id"):
            return str(rmeta["employee_id"]).strip() or None
    route_cache = (getattr(svc, "_conv_route_cache", None) or {}).get(conv_key)
    if isinstance(route_cache, dict) and route_cache.get("employee_id"):
        return str(route_cache["employee_id"]).strip() or None
    return None


def pop_conv_markers(svc: Any, conv_key: str) -> None:
    """清理指定对话在 ``_last_delivered_marker`` 下的全部记录（兼容旧字符串键与新双键）。"""
    markers = getattr(svc, "_last_delivered_marker", None)
    if not isinstance(markers, dict):
        return
    markers.pop(conv_key, None)
    for k in list(markers.keys()):
        if isinstance(k, tuple) and len(k) == 2 and k[0] == conv_key:
            markers.pop(k, None)


def _should_advance_marker(deliver_result: Any) -> bool:
    """判定 ``svc.deliver`` 返回值是否允许推进 marker（失败须保留以便重试，除非明确无需重试）。"""
    if deliver_result is None:
        return True
    if isinstance(deliver_result, dict):
        if isinstance(deliver_result.get("advance_marker"), bool):
            return bool(deliver_result["advance_marker"])
        status = str(deliver_result.get("status") or "").strip().lower()
        if status in {"error", "failed"}:
            return False
        return status in {"ok", "skipped", "completed"}
    return True


def seed_marker(
    svc: Any, conv_key: str | None, *, session_id: str | None = None
) -> None:
    """把该 ``(conv_key, session_id)`` 的 last_delivered_marker 锚到 transcript 当前 tail（baseline）。

    仅允许在真冷启动或显式换代/compact 初始化时调用；严禁常规热轮调用覆写未投终答。
    """
    if not conv_key:
        return
    tc = svc._eval_conv_transcript(conv_key)
    sid = (session_id or "").strip() or resolve_conv_session_id(svc, conv_key)
    svc._last_delivered_marker[(conv_key, sid)] = tc.last_uuid if tc else None


async def transcript_watch_loop(svc: Any) -> None:
    """每个常驻 PA 会话的 transcript 持续转发器（单任务轮询全部活会话）。

    把「投递」从「喂的那一轮」解耦：PA 常「先回一句稍等、再用自己的 harness 异步
    续干」，真正完整结果在第一个 end_turn 之后才写进同一 transcript。本循环持续
    盯每个活会话的 transcript，每出现一条新的、答完的 assistant 终答就投递、成功后推进
    marker，每个 marker 只投一次。NEVER 转发 user 记录 / 工具调用 / thinking /
    流式半截——只投 evaluate_file 判 done 的终答。
    """
    interval = float(svc._watch_config["watch_interval_seconds"])
    logger.info("PA transcript watcher started (interval=%.1fs)", interval)
    while True:
        try:
            await asyncio.sleep(interval)
            await svc._watch_tick()
        except asyncio.CancelledError:
            logger.info("PA transcript watcher cancelled")
            raise
        except Exception:
            logger.exception("PA transcript watcher tick error")


async def flush_conv_delivery(
    svc: Any,
    conv_key: str,
    *,
    fallback_key: str = "__fallback__",
    turn_route: dict[str, Any] | None = None,
    bypass_mtime_cache: bool = False,
) -> bool:
    """在单对话投递锁下同步检查并刷清当前未投终答。

    - 若 ``turn_route`` 提供（来自本轮冻结的 ``turn_route_snapshot``），优先使用之；
      否则优先读取 ``svc._inflight_turn_routes[conv_key]``，最后回退 ``_conv_route_cache``。
    - 先执行 ``svc.deliver``，仅在返回成功或明确无需重试时推进
      ``_last_delivered_marker[(conv_key, session_id)]``。
    """
    if not conv_key or conv_key == fallback_key:
        return False
    if conv_key in svc._bootstrapping_convs or conv_key in svc._compacting_convs:
        return False

    async with _delivery_lock_for(svc, conv_key):
        if conv_key in svc._bootstrapping_convs or conv_key in svc._compacting_convs:
            return False

        inflight = (getattr(svc, "_inflight_turn_routes", None) or {}).get(conv_key)
        if isinstance(turn_route, dict) and turn_route:
            route: dict[str, Any] | None = dict(turn_route)
        elif inflight is not None and hasattr(inflight, "to_route_dict"):
            route = inflight.to_route_dict()
        elif isinstance(inflight, dict) and inflight:
            route = dict(inflight)
        else:
            cached = svc._conv_route_cache.get(conv_key)
            route = dict(cached) if isinstance(cached, dict) and cached else None

        if not route:
            return False

        since = None if bypass_mtime_cache else svc._watch_mtime.get(conv_key)
        mtime, tc = await asyncio.to_thread(svc._watch_poll, conv_key, since)
        if mtime is not None:
            svc._watch_mtime[conv_key] = mtime
        if tc is None or not tc.done:
            return False
        marker = tc.last_uuid
        if not marker:
            return False

        session_id = (
            str(route.get("session_id") or "").strip()
            or resolve_conv_session_id(svc, conv_key)
        )
        employee_id = (
            str(route.get("employee_id") or "").strip()
            or _resolve_conv_employee_id(svc, conv_key)
        )
        marker_key = (conv_key, session_id)
        if marker_key not in svc._last_delivered_marker:
            # AC-5: 服务重启后内存字典清空时，从 SQLite channel_conversations 恢复持久化投递水标。
            try:
                from frago.session.service import (
                    SessionOntologyService,
                    can_write_ontology_store,
                )

                session_svc = SessionOntologyService()
                if can_write_ontology_store(session_svc):
                    row = session_svc.get_channel_conversation(conv_key)
                    if isinstance(row, dict):
                        persisted_marker = str(row.get("last_delivered_turn_marker") or "").strip()
                        persisted_sid = str(row.get("last_delivered_session_id") or "").strip()
                        if persisted_marker and (not persisted_sid or persisted_sid == session_id):
                            svc._last_delivered_marker[marker_key] = persisted_marker
            except Exception:  # noqa: BLE001
                logger.debug("Restore persisted delivery marker failed for conv=%s", conv_key, exc_info=True)
        if svc._last_delivered_marker.get(marker_key) == marker:
            return False

        text = (tc.final_text or "").strip()
        tool_cards = list(getattr(tc, "tool_decision_cards", None) or [])
        if not text and not tool_cards:
            svc._last_delivered_marker[marker_key] = marker
            return False

        logger.info(
            "Transcript watcher: delivering new终答 (%d chars, %d tool cards, conv=%s, sid=%s)",
            len(text), len(tool_cards), conv_key, session_id or "-",
        )
        route_payload = dict(route)
        route_payload["turn_marker"] = marker
        if session_id:
            route_payload["session_id"] = session_id
        if employee_id:
            route_payload["employee_id"] = employee_id
        if tool_cards:
            route_payload["tool_decision_cards"] = tool_cards

        try:
            deliver_res = await svc.deliver(text, route_payload)
        except Exception:
            logger.exception(
                "Transcript watcher: deliver raised for conv=%s marker=%s; keeping marker unadvanced",
                conv_key,
                marker,
            )
            return False

        if _should_advance_marker(deliver_res):
            svc._last_delivered_marker[marker_key] = marker
            return True
        logger.warning(
            "Transcript watcher: deliver did not succeed for conv=%s marker=%s (res=%s); "
            "marker kept for retry",
            conv_key,
            marker,
            deliver_res,
        )
        return False


async def watch_tick(svc: Any, fallback_key: str) -> None:
    """转发器一拍：遍历活会话，经单对话投递锁刷清每条新终答。"""
    runner = svc._pa_tmux_runner
    if runner is None:
        return
    for key in runner.active_session_keys():
        if key == fallback_key:
            continue  # fallback 无 conv 归属，无处投递
        await flush_conv_delivery(
            svc,
            key,
            fallback_key=fallback_key,
            bypass_mtime_cache=False,
        )
