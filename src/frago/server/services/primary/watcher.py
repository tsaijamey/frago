"""PA transcript 持续转发器（Phase 4 抽出）。

接 svc 首参的自由函数；fallback 常量由门面传入，跨方法调用走 svc.<method>。行为与原
PrimaryAgentService._eval_conv_transcript / _watch_poll / _seed_marker /
_transcript_watch_loop / _watch_tick 逐字一致（self → svc）。
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

logger = logging.getLogger(__name__)

_DEFAULT_STARTUP_WATCH_WINDOW_SECONDS = 7 * 86400
_DEFAULT_STORE_SYNC_INTERVAL_SECONDS = 3.0
_ACTIVE_WATCH_STATES: frozenset[str] = frozenset(
    {"active", "rollover_pending", "rolling_over"}
)


def _resolve_conv_transcript_target(svc: Any, conv_key: str) -> tuple[str, str]:
    """解析该 conv 当前应读取的 ``(agent_kernel, cwd)``。

    优先读取已记录的常驻会话元数据；若尚未运行，则仅当 ``ChannelRouteResolver``
    命中显式绑定或渠道默认配置（或该 conv 已在路由缓存且非默认 claude 回退）时采纳解析结果，
    否则回退为 ``("claude", str(Path.home()))`` 以兼容既有单测桩行为。
    """
    from frago.ontology.runtime import is_kernel_disabled

    default_kernel = "coreagent" if is_kernel_disabled("claude") else "claude"
    meta = getattr(svc, "_conv_session_meta", {}).get(conv_key)
    if meta and meta.get("agent_kernel"):
        return str(meta.get("agent_kernel") or default_kernel), str(
            meta.get("cwd") or str(Path.home())
        )
    runner = getattr(svc, "_pa_tmux_runner", None)
    if runner is not None and hasattr(runner, "session_meta"):
        rmeta = runner.session_meta(conv_key)
        if rmeta and rmeta.get("agent_kernel"):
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
        session_id=native_sid or None,
        tool_decision_cards=list(getattr(verdict, "tool_decision_cards", ()) or ()),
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
        tc = evaluate_file(path)
        if tc is not None and not getattr(tc, "session_id", None):
            tc.session_id = sid
        return tc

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
        tc = evaluate_file(path)
        if tc is not None and not getattr(tc, "session_id", None):
            tc.session_id = core_sid
        return tc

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
                session_id=native_sid or None,
                tool_decision_cards=list(getattr(turn, "tool_decision_cards", ()) or ()),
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
        tc = evaluate_file(path)
        if tc is not None and not getattr(tc, "session_id", None):
            tc.session_id = sid
        return mtime, tc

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
        tc = evaluate_file(path)
        if tc is not None and not getattr(tc, "session_id", None):
            tc.session_id = core_sid
        return mtime, tc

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
                session_id=native_sid or None,
                tool_decision_cards=list(getattr(turn, "tool_decision_cards", ()) or ()),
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


def _watched_convs_set(svc: Any) -> set[str]:
    watched = getattr(svc, "_watched_channel_convs", None)
    if not isinstance(watched, set):
        watched = set()
        svc._watched_channel_convs = watched
    return watched


def _apply_hydrated_route_to_caches(
    svc: Any,
    conv_key: str,
    route: dict[str, Any],
    row: dict[str, Any] | None = None,
    *,
    session_svc: Any | None = None,
) -> dict[str, Any]:
    """将持久化出站路由回灌进内存路由缓存（不覆盖进程内已有的更新路由）。"""
    route_cache = getattr(svc, "_conv_route_cache", None)
    if not isinstance(route_cache, dict):
        route_cache = {}
        svc._conv_route_cache = route_cache
    existing = route_cache.get(conv_key)
    if not isinstance(existing, dict) or not existing:
        route_cache[conv_key] = dict(route)
        effective_route = dict(route)
    else:
        effective_route = dict(existing)
        if not effective_route.get("reply_context") and route.get("reply_context"):
            effective_route["reply_context"] = dict(route["reply_context"])
        if not effective_route.get("session_id") and route.get("session_id"):
            effective_route["session_id"] = route["session_id"]
        if not effective_route.get("employee_id") and route.get("employee_id"):
            effective_route["employee_id"] = route["employee_id"]
        route_cache[conv_key] = effective_route

    rc_cache = getattr(svc, "_reply_context_cache", None)
    if isinstance(rc_cache, dict):
        reply_ctx = effective_route.get("reply_context")
        ch = str(effective_route.get("channel") or "").strip()
        if isinstance(reply_ctx, dict) and reply_ctx:
            rc_cache.setdefault(f"conv:{conv_key}", dict(reply_ctx))
            if ch:
                rc_cache.setdefault(f"channel:{ch}", dict(reply_ctx))

    if isinstance(row, dict):
        meta_map = getattr(svc, "_conv_session_meta", None)
        if isinstance(meta_map, dict):
            cur_meta = meta_map.get(conv_key)
            if not isinstance(cur_meta, dict):
                cur_meta = {}
                meta_map[conv_key] = cur_meta
            cur_meta.setdefault("conv_key", conv_key)
            slot_key = str(row.get("slot_key") or "").strip()
            if slot_key:
                cur_meta["slot_key"] = slot_key
            active_sid = str(row.get("active_session_id") or "").strip()
            if active_sid:
                cur_meta["session_id"] = active_sid
                if session_svc is not None and not cur_meta.get("agent_kernel"):
                    try:
                        rec = session_svc.store.get(active_sid)
                        if rec is not None:
                            if getattr(rec, "agent_kernel", None):
                                cur_meta["agent_kernel"] = str(rec.agent_kernel)
                            if getattr(rec, "cwd", None) and not cur_meta.get("cwd"):
                                cur_meta["cwd"] = str(rec.cwd)
                            if getattr(rec, "employee_id", None) and not cur_meta.get("employee_id"):
                                cur_meta["employee_id"] = str(rec.employee_id)
                    except Exception:  # noqa: BLE001
                        logger.debug(
                            "Lookup session kernel during route hydration failed (sid=%s)",
                            active_sid,
                            exc_info=True,
                        )
            emp = str(row.get("outbound_employee_id") or "").strip()
            if emp and not cur_meta.get("employee_id"):
                cur_meta["employee_id"] = emp
            gen = row.get("active_generation")
            if gen is not None:
                cur_meta["generation"] = int(gen)
    return effective_route


def hydrate_conv_route_from_store(svc: Any, conv_key: str) -> dict[str, Any] | None:
    """按需从 SQLite ``channel_conversations`` 懒加载并缓存单条外部渠道出站路由。"""
    clean_conv = str(conv_key or "").strip()
    if not clean_conv or clean_conv == "__fallback__":
        return None
    try:
        from frago.session.service import (
            SessionOntologyService,
            can_write_ontology_store,
            resolve_persisted_outbound_route,
        )

        session_svc = SessionOntologyService()
        if not can_write_ontology_store(session_svc):
            return None
        row = session_svc.get_channel_conversation(clean_conv)
        if not isinstance(row, dict):
            return None
        route = resolve_persisted_outbound_route(row)
        if not route:
            return None
        return _apply_hydrated_route_to_caches(
            svc, clean_conv, route, row, session_svc=session_svc
        )
    except Exception:  # noqa: BLE001
        logger.debug("Hydrate persisted route failed for conv=%s", clean_conv, exc_info=True)
        return None


def hydrate_channel_routes_on_startup(
    svc: Any,
    *,
    active_window_seconds: int = _DEFAULT_STARTUP_WATCH_WINDOW_SECONDS,
) -> int:
    """服务启动时从 SQLite ``channel_conversations`` 回灌出站路由与近期活跃受监看集。

    防惊群契约：
    - 存在 ``last_delivered_turn_marker``：按持久化游标锚定，重启窗口内新产出的终答会立即补投；
    - 切代新代尚无本代游标（``last_delivered_session_id != active_session_id``）：保留 ``None``，不吞新代首答；
    - 升级前老行 ``last_delivered_turn_marker IS NULL``：启动回灌时锚定到当前 transcript 尾部，
      防止升级/重启后把历史旧消息惊群重发给用户，仅投递此后新产出的回复。
    """
    try:
        from frago.session.service import (
            SessionOntologyService,
            can_write_ontology_store,
            resolve_persisted_outbound_route,
        )

        session_svc = SessionOntologyService()
        if not can_write_ontology_store(session_svc):
            return 0
        rows = session_svc.list_channel_conversations()
    except Exception:  # noqa: BLE001
        logger.debug("Startup hydrate channel routes failed", exc_info=True)
        return 0

    now_ts = int(time.time())
    cutoff_ts = now_ts - max(0, int(active_window_seconds))
    max_updated = int(getattr(svc, "_channel_watch_sync_ts", 0) or 0)
    watched = _watched_convs_set(svc)
    hydrated_count = 0

    for row in rows:
        if not isinstance(row, dict):
            continue
        row_updated = int(row.get("updated_at") or 0)
        if row_updated > max_updated:
            max_updated = row_updated
        state = str(row.get("state") or "").strip()
        if state not in _ACTIVE_WATCH_STATES:
            continue
        conv_key = str(row.get("conv_key") or "").strip()
        if not conv_key or conv_key == "__fallback__":
            continue
        route = resolve_persisted_outbound_route(row)
        if not route:
            continue
        _apply_hydrated_route_to_caches(svc, conv_key, route, row, session_svc=session_svc)
        hydrated_count += 1

        active_sid = str(row.get("active_session_id") or "").strip()
        if not active_sid:
            continue
        if active_window_seconds > 0 and row_updated < cutoff_ts:
            continue

        watched.add(conv_key)
        persisted_marker = str(row.get("last_delivered_turn_marker") or "").strip()
        persisted_sid = str(row.get("last_delivered_session_id") or "").strip()
        marker_key = (conv_key, active_sid)
        if marker_key in svc._last_delivered_marker:
            continue
        if persisted_marker:
            if not persisted_sid or persisted_sid == active_sid:
                svc._last_delivered_marker[marker_key] = persisted_marker
            else:
                svc._last_delivered_marker[marker_key] = None
        else:
            # 老对话升级无持久化游标：启动锚定当前尾部防历史消息惊群重发。
            try:
                tc = svc._eval_conv_transcript(conv_key)
            except Exception:  # noqa: BLE001
                tc = None
            svc._last_delivered_marker[marker_key] = tc.last_uuid if tc else None

    svc._channel_watch_sync_ts = max_updated
    svc._channel_watch_last_poll_mono = time.monotonic()
    return hydrated_count


def ensure_conv_watched(
    svc: Any,
    conv_key: str,
    *,
    session_id: str | None = None,
    clear_mtime: bool = True,
) -> bool:
    """将指定外部渠道对话纳入转发器监看集合，并按需回灌路由与清 mtime 缓存。"""
    clean_conv = str(conv_key or "").strip()
    if not clean_conv or clean_conv == "__fallback__":
        return False
    watched = _watched_convs_set(svc)
    watched.add(clean_conv)
    route = (getattr(svc, "_conv_route_cache", None) or {}).get(clean_conv)
    if not isinstance(route, dict) or not route:
        route = hydrate_conv_route_from_store(svc, clean_conv)
    clean_sid = str(session_id or "").strip()
    if clean_sid:
        meta_map = getattr(svc, "_conv_session_meta", None)
        if isinstance(meta_map, dict):
            entry = meta_map.setdefault(clean_conv, {})
            entry["session_id"] = clean_sid
        if isinstance(route, dict):
            svc._conv_route_cache.setdefault(clean_conv, dict(route))["session_id"] = clean_sid
    if clear_mtime and isinstance(getattr(svc, "_watch_mtime", None), dict):
        svc._watch_mtime.pop(clean_conv, None)
    return bool(route)


def sync_watched_convs_from_store(
    svc: Any,
    *,
    min_interval_s: float = _DEFAULT_STORE_SYNC_INTERVAL_SECONDS,
) -> int:
    """轻量索引轮询跨进程变更（如独立进程触发的 CallbackInbox 唤醒超过 7 天窗口的老对话）。"""
    if not getattr(svc, "_store_watch_sync_enabled", False):
        return 0
    now_mono = time.monotonic()
    last_mono = float(getattr(svc, "_channel_watch_last_poll_mono", 0.0) or 0.0)
    if min_interval_s > 0.0 and (now_mono - last_mono) < min_interval_s:
        return 0
    svc._channel_watch_last_poll_mono = now_mono

    try:
        from frago.session.service import (
            SessionOntologyService,
            can_write_ontology_store,
            resolve_persisted_outbound_route,
        )

        session_svc = SessionOntologyService()
        if not can_write_ontology_store(session_svc):
            return 0
        since_ts = int(getattr(svc, "_channel_watch_sync_ts", 0) or 0)
        rows = session_svc.list_channel_conversations_updated_since(since_ts)
    except Exception:  # noqa: BLE001
        logger.debug("Incremental channel watch sync failed", exc_info=True)
        return 0

    added = 0
    max_ts = int(getattr(svc, "_channel_watch_sync_ts", 0) or 0)
    watched = _watched_convs_set(svc)
    for row in rows:
        if not isinstance(row, dict):
            continue
        row_updated = int(row.get("updated_at") or 0)
        if row_updated > max_ts:
            max_ts = row_updated
        state = str(row.get("state") or "").strip()
        if state not in _ACTIVE_WATCH_STATES:
            continue
        conv_key = str(row.get("conv_key") or "").strip()
        active_sid = str(row.get("active_session_id") or "").strip()
        if not conv_key or conv_key == "__fallback__" or not active_sid:
            continue
        route = resolve_persisted_outbound_route(row)
        if not route:
            continue
        _apply_hydrated_route_to_caches(svc, conv_key, route, row, session_svc=session_svc)
        if conv_key not in watched:
            added += 1
        watched.add(conv_key)
        if isinstance(getattr(svc, "_watch_mtime", None), dict):
            svc._watch_mtime.pop(conv_key, None)
    svc._channel_watch_sync_ts = max_ts
    return added


def seed_marker(
    svc: Any,
    conv_key: str | None,
    *,
    session_id: str | None = None,
    force_anchor_tail: bool = False,
) -> None:
    """把该 ``(conv_key, session_id)`` 的 last_delivered_marker 锚定到权威基线。

    契约（PM-RELEASE-20261228-CHANNEL-RESTART-DELIVERY-1）：
    - 默认（``force_anchor_tail=False``，用于重启预热与冷接管）：优先读取 SQLite
      ``channel_conversations.last_delivered_turn_marker``；若已存在持久化投递游标且与当前
      ``session_id`` 匹配（或未绑 ``last_delivered_session_id``），锚定为该持久化游标，
      严禁用当前 transcript 尾部覆写，防止吞掉重启窗口内刚完成的未投终答；
      若切代至新 ``session_id``（``last_delivered_session_id != session_id``），
      保持 ``None`` 以确保新代首轮终答不被旧代游标误吞；
    - 仅当数据库无持久化游标（老对话首次接管或纯新建首跑）或显式 ``force_anchor_tail=True``
      （如 ``/compact`` 压缩收尾）时，才锚定为当前 transcript 尾部防历史消息惊群重发。
    """
    if not conv_key:
        return
    tc = svc._eval_conv_transcript(conv_key)
    tc_sid = str(getattr(tc, "session_id", "") or "").strip() if tc is not None else ""
    sid = (session_id or "").strip() or tc_sid or resolve_conv_session_id(svc, conv_key)

    if not force_anchor_tail:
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
                    if persisted_marker:
                        if not persisted_sid or not sid or persisted_sid == sid:
                            svc._last_delivered_marker[(conv_key, sid)] = persisted_marker
                            return
                        # 切代后新代尚未投递：绝不以当前尾部覆盖，也不混用旧代游标
                        svc._last_delivered_marker.setdefault((conv_key, sid), None)
                        return
        except Exception:  # noqa: BLE001
            logger.debug("Read persisted marker in seed_marker failed for conv=%s", conv_key, exc_info=True)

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
            route = hydrate_conv_route_from_store(svc, conv_key)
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

        tc_sid = str(getattr(tc, "session_id", "") or "").strip()
        session_id = (
            tc_sid
            or str(route.get("session_id") or "").strip()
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
        has_pending_attachments = False
        if not text and not tool_cards:
            from frago.server.services import pa_outbox

            has_pending_attachments = pa_outbox.has_pending(
                conv_key,
                session_id=session_id,
                active_session_id=session_id,
            )
        if not text and not tool_cards and not has_pending_attachments:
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

        # 后端本体统一「人类输出（HumanOutput）」外渠接入（PM-RELEASE-20270102-ONTOLOGY-HUMAN-OUTPUT-1）：
        # 先剥离并保全决策卡围栏，仅把纯正文送转译；同步等待上限 10s，超时即刻放行原稿不二次刷屏。
        outbound_text = text
        if text and session_id:
            try:
                from frago.decision_inbox.card_parser import split_text_and_decision_card
                from frago.server.services.human_output_service import get_human_output_service
                from frago.session import record_reader

                _clean_before_ho, parsed_card_before_ho = split_text_and_decision_card(text)
                if (
                    isinstance(parsed_card_before_ho, dict)
                    and not isinstance(route_payload.get("decision_card"), dict)
                ):
                    route_payload["decision_card"] = parsed_card_before_ho

                ho_family: str | None = None
                try:
                    ho_family = record_reader.detect_family(session_id)
                except Exception:  # noqa: BLE001
                    ho_family = str(route_payload.get("agent_kernel") or "").strip() or None

                if ho_family:
                    ho_svc = get_human_output_service()
                    with contextlib.suppress(RuntimeError):
                        ho_svc.set_loop(asyncio.get_running_loop())
                    ho_audience = str(route_payload.get("audience") or "human_direct").strip() or "human_direct"
                    ho_origin = str(route_payload.get("origin") or "channel").strip() or "channel"
                    ho_res = await ho_svc.resolve_for_outbound(
                        session_id=session_id,
                        family=ho_family,
                        turn_marker=marker,
                        raw_text=text,
                        audience=ho_audience,
                        origin=ho_origin,
                    )
                    if ho_res.get("use_human"):
                        outbound_text = str(ho_res.get("outbound_text") or text)
                        if (
                            isinstance(ho_res.get("decision_card"), dict)
                            and not isinstance(route_payload.get("decision_card"), dict)
                        ):
                            route_payload["decision_card"] = ho_res["decision_card"]
            except Exception:  # noqa: BLE001
                logger.warning(
                    "HumanOutput outbound synthesis fallback to raw (conv=%s sid=%s)",
                    conv_key,
                    session_id,
                    exc_info=True,
                )

        try:
            deliver_res = await svc.deliver(outbound_text, route_payload)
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
    """转发器一拍：遍历内存池活会话与持久化外部受监看对话并集，经单对话投递锁刷清每条新终答。"""
    sync_watched_convs_from_store(svc)

    ordered_keys: list[str] = []
    seen: set[str] = set()
    runner = svc._pa_tmux_runner
    if runner is not None:
        for key in runner.active_session_keys():
            if key and key != fallback_key and key not in seen:
                ordered_keys.append(key)
                seen.add(key)
    watched = getattr(svc, "_watched_channel_convs", None)
    if isinstance(watched, set) and watched:
        for key in sorted(watched):
            if key and key != fallback_key and key not in seen:
                ordered_keys.append(key)
                seen.add(key)

    if not ordered_keys:
        return

    # 多会话并发调度（带并发上限，保留单会话 _delivery_lock_for 防重入），
    # 解除单会话 HumanOutput 10s 等待对同拍其他会话出站的串行阻塞。
    sem = asyncio.Semaphore(4)

    async def _flush_one(conv_key: str) -> None:
        async with sem:
            await flush_conv_delivery(
                svc,
                conv_key,
                fallback_key=fallback_key,
                bypass_mtime_cache=False,
            )

    results = await asyncio.gather(*(_flush_one(k) for k in ordered_keys), return_exceptions=True)
    for conv_key, outcome in zip(ordered_keys, results, strict=False):
        if isinstance(outcome, Exception):
            logger.exception("Transcript watcher: flush_conv_delivery failed for conv=%s", conv_key, exc_info=outcome)
