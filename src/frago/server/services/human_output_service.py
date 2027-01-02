"""服务端「人类输出（HumanOutput）」协调、单飞并发与 WebSocket 推送服务。

核心职责（``PM-RELEASE-20270102-ONTOLOGY-HUMAN-OUTPUT-1``）：
1. **并发单飞（Single-Flight）**：同一 ``(session_id, turn_marker)`` 并发请求自动合并复用，
   不重复消耗轻量模型调用。
2. **外渠非阻塞等待 + 后台收尾**：外部通道同步等待上限 ``10s``；超时即刻返回 ``fallback_raw``
   （``reason_code="timeout"``）放行原稿不二次刷屏，后台任务继续在 30s 上限内完成落盘并推
   ``session_human_output_updated`` 给 WebUI。
3. **同会话优先级协调**：通过进程级轻量会话屏障，优先让 ``HumanOutput`` 执行完再放行
   ``SessionObserver`` 轮次尾刷，防同刻双发撞轻量模型限流。
4. **WS 推送契约**：事件名锁定 ``session_human_output_updated``，携带
   ``session_id`` / ``server_boot_id`` / ``human_output_rev`` / ``record_id`` /
   ``covered_record_ids`` / ``turn_marker`` / ``human_output``；启动推 ``pending``，完成推终态。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from pathlib import Path
from typing import Any

from frago.ontology.runtime import (
    HumanOutputReasonCode,
    TurnHumanOutputState,
)
from frago.session.human_output import (
    HUMAN_OUTPUT_BACKGROUND_TIMEOUT_S,
    HUMAN_OUTPUT_OUTBOUND_WAIT_S,
    append_human_output_entry,
    compute_raw_sha256,
    evaluate_policy_skip,
    get_human_output_rev,
    is_observer_role_bound,
    load_human_output_policy,
    read_human_output_snapshot,
    resolve_turn_anchor_records,
    strip_and_preserve_protocol_blocks,
    synthesize_human_output,
    to_public_projection,
)

logger = logging.getLogger(__name__)

WS_SESSION_HUMAN_OUTPUT_UPDATED = "session_human_output_updated"


class HumanOutputService:
    """进程级单飞调度、同会话优先级协调与 WS 推送服务。"""

    def __init__(
        self,
        *,
        max_workers: int = 4,
        base_dir: Path | None = None,
        ask_fn: Callable[[str], dict[str, Any]] | None = None,
        bound_fn: Callable[[], bool] | None = None,
        broadcast_fn: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self._pool = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="human-output")
        self._base_dir = base_dir
        self._ask_fn = ask_fn
        self._bound_fn = bound_fn
        self._broadcast_fn = broadcast_fn
        self._lock = threading.Lock()
        self._inflight: dict[tuple[str, str], Future[dict[str, Any]]] = {}
        self._active_by_session: dict[str, int] = {}
        self._session_idle_events: dict[str, threading.Event] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._closed = False

    def set_loop(self, loop: asyncio.AbstractEventLoop | None) -> None:
        self._loop = loop

    # ── 同会话与 SessionObserver 的轻量优先级协调 ──────────────────────────

    def _enter_session_slot(self, session_id: str) -> None:
        with self._lock:
            self._active_by_session[session_id] = self._active_by_session.get(session_id, 0) + 1
            ev = self._session_idle_events.get(session_id)
            if ev is None:
                ev = threading.Event()
                self._session_idle_events[session_id] = ev
            ev.clear()

    def _leave_session_slot(self, session_id: str) -> None:
        with self._lock:
            cur = self._active_by_session.get(session_id, 0) - 1
            if cur <= 0:
                self._active_by_session.pop(session_id, None)
                ev = self._session_idle_events.get(session_id)
                if ev is not None:
                    ev.set()
            else:
                self._active_by_session[session_id] = cur

    def wait_session_priority(self, session_id: str, timeout_s: float = 12.0) -> None:
        """供 ``SessionObserver`` 在同会话轮次尾刷前礼让正在执行的 ``HumanOutput``。"""
        with self._lock:
            if self._active_by_session.get(session_id, 0) <= 0:
                return
            ev = self._session_idle_events.get(session_id)
        if ev is not None:
            ev.wait(timeout=max(0.1, float(timeout_s)))

    # ── WS 事件广播 ────────────────────────────────────────────────────────

    def _get_boot_id(self) -> str:
        try:
            from frago.server.websocket import get_server_boot_id

            return str(get_server_boot_id() or "")
        except Exception:  # noqa: BLE001
            return ""

    def _emit_ws_update(self, session_id: str, entry: dict[str, Any]) -> None:
        proj = to_public_projection(entry)
        payload = {
            "session_id": session_id,
            "server_boot_id": self._get_boot_id(),
            "human_output_rev": int(entry.get("human_output_rev") or 0),
            "record_id": proj.get("record_id"),
            "covered_record_ids": proj.get("covered_record_ids") or [],
            "turn_marker": proj.get("turn_marker") or "",
            "human_output": proj,
        }
        if self._broadcast_fn is not None:
            with contextlib.suppress(Exception):
                self._broadcast_fn(payload)
            return

        try:
            from frago.server.websocket import create_message, manager

            msg = create_message(WS_SESSION_HUMAN_OUTPUT_UPDATED, payload)
            loop = self._loop
            if loop is None:
                with contextlib.suppress(Exception):
                    from frago.server.services.workbench_stream_bridge import get_bridge

                    loop = getattr(get_bridge(), "_loop", None)
            if loop is None:
                try:
                    loop = asyncio.get_running_loop()
                except RuntimeError:
                    loop = None
            if loop is not None and loop.is_running():
                asyncio.run_coroutine_threadsafe(manager.broadcast(msg), loop)
        except Exception:  # noqa: BLE001
            logger.debug("HumanOutput WS broadcast skipped (session=%s)", session_id, exc_info=True)

    # ── 提交与单飞去重 ─────────────────────────────────────────────────────

    def submit_synthesis(
        self,
        *,
        session_id: str,
        family: str,
        turn_marker: str,
        raw_text: str,
        audience: str = "human_direct",
        origin: str = "channel",
        record_id: str | None = None,
        covered_record_ids: Sequence[str] | None = None,
        force: bool = False,
        records: Sequence[Any] | None = None,
    ) -> tuple[Future[dict[str, Any]], int]:
        """异步提交单轮转译（同键单飞合并），启动时推送 ``pending`` 状态并返回 ``(future, pending_rev)``。"""
        key = (session_id, turn_marker)
        pol = load_human_output_policy()
        raw_sha = compute_raw_sha256(raw_text)

        # 极速命中已落盘缓存（无需起线程、无需推 pending）
        if not force:
            latest_rev, by_marker, _ = read_human_output_snapshot(
                session_id, family, base_dir=self._base_dir
            )
            cached = by_marker.get(turn_marker)
            if (
                cached is not None
                and cached.get("raw_sha256") == raw_sha
                and cached.get("status")
                in (TurnHumanOutputState.READY.value, TurnHumanOutputState.SKIPPED.value)
            ):
                fut: Future[dict[str, Any]] = Future()
                stripped = strip_and_preserve_protocol_blocks(raw_text)
                out = dict(cached)
                out["cached"] = True
                out["decision_card"] = stripped.decision_card
                out["human_output_rev"] = int(cached.get("human_output_rev") or latest_rev)
                fut.set_result(out)
                return fut, out["human_output_rev"]

        # 极速判定同步跳过或未绑角色（直接落盘终态，不闪 pending）
        stripped = strip_and_preserve_protocol_blocks(raw_text)
        should_skip, skip_rc = evaluate_policy_skip(
            stripped.pure_prose, audience=audience, origin=origin, policy=pol
        )
        check_bound = self._bound_fn if self._bound_fn is not None else is_observer_role_bound
        if should_skip or (self._ask_fn is None and not check_bound()):
            res = synthesize_human_output(
                session_id=session_id,
                family=family,
                turn_marker=turn_marker,
                raw_text=raw_text,
                audience=audience,
                origin=origin,
                mutate_transcript_requested=False,
                record_id=record_id,
                covered_record_ids=covered_record_ids,
                save=True,
                force=force,
                base_dir=self._base_dir,
                records=records,
                ask_fn=self._ask_fn,
                bound_fn=self._bound_fn,
                policy=pol,
            )
            self._emit_ws_update(session_id, res)
            fut_fast: Future[dict[str, Any]] = Future()
            fut_fast.set_result(res)
            return fut_fast, int(res.get("human_output_rev") or 0)

        with self._lock:
            existing = self._inflight.get(key)
            if existing is not None and not existing.done():
                cur_rev = get_human_output_rev(session_id, family, base_dir=self._base_dir)
                return existing, cur_rev

            eff_record_id = record_id
            eff_covered = list(covered_record_ids) if covered_record_ids is not None else []
            if eff_record_id is None and not eff_covered:
                eff_record_id, eff_covered = resolve_turn_anchor_records(
                    session_id, records=records
                )
            elif eff_record_id is not None and not eff_covered:
                eff_covered = [eff_record_id]

            pending_entry = append_human_output_entry(
                session_id,
                family,
                {
                    "status": TurnHumanOutputState.PENDING.value,
                    "text": None,
                    "reason_code": None,
                    "turn_marker": turn_marker,
                    "record_id": eff_record_id,
                    "covered_record_ids": eff_covered,
                    "artifact_refs": list(stripped.artifact_refs),
                    "model_role": str(pol.get("model_role") or "observer"),
                    "generated_at": int(time.time() * 1000),
                    "raw_sha256": raw_sha,
                },
                base_dir=self._base_dir,
            )
            pending_rev = int(pending_entry.get("human_output_rev") or 0)

            def _run() -> dict[str, Any]:
                self._enter_session_slot(session_id)
                try:
                    result = synthesize_human_output(
                        session_id=session_id,
                        family=family,
                        turn_marker=turn_marker,
                        raw_text=raw_text,
                        audience=audience,
                        origin=origin,
                        mutate_transcript_requested=False,
                        record_id=eff_record_id,
                        covered_record_ids=eff_covered,
                        timeout_s=float(
                            pol.get("background_timeout_seconds", HUMAN_OUTPUT_BACKGROUND_TIMEOUT_S)
                        ),
                        save=True,
                        force=True,
                        base_dir=self._base_dir,
                        records=records,
                        ask_fn=self._ask_fn,
                        bound_fn=self._bound_fn,
                        policy=pol,
                    )
                    self._emit_ws_update(session_id, result)
                    return result
                finally:
                    self._leave_session_slot(session_id)
                    with self._lock:
                        if self._inflight.get(key) is fut_job:
                            self._inflight.pop(key, None)

            fut_job = self._pool.submit(_run)
            self._inflight[key] = fut_job

        self._emit_ws_update(session_id, pending_entry)
        return fut_job, pending_rev

    # ── 外渠统一出站等待入口（≤10s 超时降级，后台继续落盘） ─────────────────

    async def resolve_for_outbound(
        self,
        *,
        session_id: str,
        family: str,
        turn_marker: str,
        raw_text: str,
        audience: str = "human_direct",
        origin: str = "channel",
        wait_timeout_s: float | None = None,
    ) -> dict[str, Any]:
        """外部通道出站前统一获取人话投影：
        - 在 ``wait_timeout_s``（默认 10s）内就绪且 ``status == 'ready'`` → 返回 ``use_human=True``；
        - 超时 → 立即返回 ``fallback_raw``（``reason_code='timeout'``）放行原稿，**不取消后台任务**，
          允许后台在 30s 内收尾落盘并推 WS 给 WebUI。
        """
        pol = load_human_output_policy()
        timeout = float(
            wait_timeout_s
            if wait_timeout_s is not None
            else pol.get("outbound_wait_timeout_seconds", HUMAN_OUTPUT_OUTBOUND_WAIT_S)
        )
        stripped = strip_and_preserve_protocol_blocks(raw_text)

        fut, _pending_rev = self.submit_synthesis(
            session_id=session_id,
            family=family,
            turn_marker=turn_marker,
            raw_text=raw_text,
            audience=audience,
            origin=origin,
        )

        def _wait_future() -> dict[str, Any]:
            try:
                return fut.result(timeout=max(0.05, timeout))
            except FuturesTimeoutError:
                return {
                    "status": TurnHumanOutputState.FALLBACK_RAW.value,
                    "text": None,
                    "reason_code": HumanOutputReasonCode.TIMEOUT.value,
                    "turn_marker": turn_marker,
                    "decision_card": stripped.decision_card,
                    "timed_out": True,
                }
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "HumanOutput outbound synthesis failed (session=%s marker=%s): %s",
                    session_id,
                    turn_marker,
                    exc,
                )
                return {
                    "status": TurnHumanOutputState.FALLBACK_RAW.value,
                    "text": None,
                    "reason_code": HumanOutputReasonCode.MODEL_ERROR.value,
                    "turn_marker": turn_marker,
                    "decision_card": stripped.decision_card,
                }

        res = await asyncio.to_thread(_wait_future)
        use_human = (
            res.get("status") == TurnHumanOutputState.READY.value
            and isinstance(res.get("text"), str)
            and bool(res.get("text", "").strip())
        )
        return {
            "use_human": use_human,
            "outbound_text": str(res["text"]) if use_human else raw_text,
            "decision_card": res.get("decision_card") or stripped.decision_card,
            "projection": res,
        }

    def close(self) -> None:
        with self._lock:
            self._closed = True
        self._pool.shutdown(wait=False, cancel_futures=False)


_DEFAULT_SERVICE_LOCK = threading.Lock()
_DEFAULT_SERVICE: HumanOutputService | None = None


def get_human_output_service() -> HumanOutputService:
    global _DEFAULT_SERVICE
    with _DEFAULT_SERVICE_LOCK:
        if _DEFAULT_SERVICE is None:
            _DEFAULT_SERVICE = HumanOutputService()
        return _DEFAULT_SERVICE


def reset_human_output_service_for_tests() -> None:
    global _DEFAULT_SERVICE
    with _DEFAULT_SERVICE_LOCK:
        if _DEFAULT_SERVICE is not None:
            _DEFAULT_SERVICE.close()
        _DEFAULT_SERVICE = None
