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
        digest = hashlib.sha256(f"{kernel}:{native_sid}:{text}".encode("utf-8")).hexdigest()[:16]
        marker = f"{kernel}:{digest}"
    return SimpleNamespace(
        done=done,
        final_text=text,
        last_uuid=marker,
        tool_decision_cards=[],
    )


def eval_conv_transcript(svc: Any, conv_key: str) -> Any | None:
    """按 conv 绑定的实际内核读取会话转录/状态，返回 TurnCompletion-like（无则 None）。"""
    kernel, cwd = _resolve_conv_transcript_target(svc, conv_key)

    if kernel == "claude":
        from frago.agent_driver.drivers.claude import claude_session_uuid
        from frago.session.transcript_completion import (
            evaluate_file,
            locate_transcript,
        )

        sid = claude_session_uuid(conv_key)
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

        core_sid = core_session_id_for_conv(conv_key)
        path = coreagent_store.find_session_file(core_sid)
        if path is None:
            return None
        return evaluate_file(path)

    from frago.server.services.routing.channel_route_resolver import (
        session_id_for_conv_kernel,
    )
    from frago.session.adapters.kernel_adapters import get_kernel_session_adapter

    native_sid = session_id_for_conv_kernel(conv_key, kernel)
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

    if kernel == "claude":
        from frago.agent_driver.drivers.claude import claude_session_uuid
        from frago.session.transcript_completion import (
            evaluate_file,
            locate_transcript,
        )

        sid = claude_session_uuid(conv_key)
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

        core_sid = core_session_id_for_conv(conv_key)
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

        native_sid = session_id_for_conv_kernel(conv_key, "opencode")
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

    native_sid = session_id_for_conv_kernel(conv_key, kernel)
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


def seed_marker(svc: Any, conv_key: str | None) -> None:
    """把该 conv 的 last_delivered_marker 锚到 transcript 当前 tail（baseline）。

    喂真实 prompt 之前调用：bootstrap 那一轮（及 --resume 载回的历史）的终结
    marker 都落在 baseline 之内，转发器只投 baseline 之后新增的终答。
    """
    if not conv_key:
        return
    tc = svc._eval_conv_transcript(conv_key)
    svc._last_delivered_marker[conv_key] = tc.last_uuid if tc else None


async def transcript_watch_loop(svc: Any) -> None:
    """每个常驻 PA 会话的 transcript 持续转发器（单任务轮询全部活会话）。

    把「投递」从「喂的那一轮」解耦：PA 常「先回一句稍等、再用自己的 harness 异步
    续干」，真正完整结果在第一个 end_turn 之后才写进同一 transcript。本循环持续
    盯每个活会话的 transcript，每出现一条新的、答完的 assistant 终答就投递、推进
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


async def watch_tick(svc: Any, fallback_key: str) -> None:
    """转发器一拍：遍历活会话，投递每条新终答。"""
    runner = svc._pa_tmux_runner
    if runner is None:
        return
    for key in runner.active_session_keys():
        if key == fallback_key:
            continue  # fallback 无 conv 归属，无处投递
        conv_key = key
        if conv_key in svc._bootstrapping_convs or conv_key in svc._compacting_convs:
            continue  # baseline 未锚定 / 正在 /compact，跳过本拍避免误投该轮产出
        route = svc._conv_route_cache.get(conv_key)
        if not route:
            continue
        since = svc._watch_mtime.get(conv_key)
        mtime, tc = await asyncio.to_thread(svc._watch_poll, conv_key, since)
        if mtime is not None:
            svc._watch_mtime[conv_key] = mtime
        if tc is None or not tc.done:
            continue  # 文件没变（stat 短路，未解析）/ 解析了但本轮未答完
        marker = tc.last_uuid
        if not marker or svc._last_delivered_marker.get(conv_key) == marker:
            continue  # 无新终答 / 已投过该 marker
        # 推进 marker 后再投：投递失败不回退 marker，避免失败重投把同一终答刷屏。
        svc._last_delivered_marker[conv_key] = marker
        text = (tc.final_text or "").strip()
        tool_cards = list(getattr(tc, "tool_decision_cards", None) or [])
        if text or tool_cards:
            logger.info(
                "Transcript watcher: delivering new终答 (%d chars, %d tool cards, conv=%s)",
                len(text), len(tool_cards), conv_key,
            )
            route_payload = dict(route)
            route_payload["turn_marker"] = marker
            if tool_cards:
                route_payload["tool_decision_cards"] = tool_cards
            await svc.deliver(text, route_payload)
