"""Background lightweight ETag sync service for `frago whisper` (AC-10).

Hard constraint (AC-10):
- Completely independent of `TeamSyncService` and `frago.team/`.
- When `~/.frago/whisper/` has zero active or handshake-pending channels,
  makes ZERO external network requests and NEVER invokes `gh`.

Layer: service layer (`frago.server.services`; may import `frago.whisper` and `frago.agent_driver`).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading

from frago.whisper.service import Deliver

logger = logging.getLogger(__name__)

DEFAULT_WHISPER_SYNC_INTERVAL_SECONDS = 10.0


class WhisperSyncService:
    """Periodic ETag sync loop for active and pending-handshake whisper channels."""

    _instance: WhisperSyncService | None = None
    _lock = threading.Lock()
    _sync_lock = threading.Lock()

    def __init__(self, *, interval_seconds: float | None = None) -> None:
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._interval_override = interval_seconds

    @classmethod
    def get_instance(cls) -> WhisperSyncService:
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = cls()
        return cls._instance

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._run_loop())
        logger.debug("frago whisper 后台同步循环已启动")

    async def stop(self) -> None:
        if self._task is None or self._task.done():
            return
        self._stop_event.set()
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._task
        self._task = None
        logger.debug("frago whisper 后台同步循环已停止")

    async def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            interval = DEFAULT_WHISPER_SYNC_INTERVAL_SECONDS
            try:
                interval = await asyncio.to_thread(self._round)
            except Exception as err:  # noqa: BLE001
                logger.debug("whisper 同步轮次异常：%s", err)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval)
                break
            except TimeoutError:
                continue

    @classmethod
    def _round(cls) -> float:
        """Execute one sync pass if syncable channels exist; otherwise zero-network idle."""
        from frago.whisper.service import _SYNCABLE_STATES, sync_all
        from frago.whisper.state import list_channels, load_state

        state = load_state()
        base_interval = float(state.interval_seconds or DEFAULT_WHISPER_SYNC_INTERVAL_SECONDS)
        channels = list_channels()
        syncable = [c for c in channels if c.state in _SYNCABLE_STATES]
        if not syncable:
            # AC-10: zero external HTTP calls & zero `gh` calls when idle
            return max(base_interval, 10.0)

        with cls._sync_lock:
            outcomes = sync_all(deliver_factory=deliver_to)
        for out in outcomes:
            if out.activated or out.received or out.delivered or out.rejected_unauthorized:
                logger.info(
                    "whisper %s：状态=%s 激活=%s 拦截=%d 新收=%d 已投=%d 待投=%d",
                    out.channel_id,
                    out.state,
                    out.activated,
                    out.rejected_unauthorized,
                    out.received,
                    out.delivered,
                    out.waiting,
                )
            elif out.errors:
                logger.debug("whisper %s 本轮同步告警：%s", out.channel_id, "; ".join(out.errors))
        return max(base_interval, 1.0)


def deliver_to(session_id: str) -> Deliver:
    """Safely feed decrypted whisper prompts into target session only when idle."""

    def deliver(prompt: str, landed: object) -> str:
        from frago.agent_driver.pane_lock import PaneLockTimeoutError, pane_write_lock
        from frago.server.services import session_send

        try:
            with pane_write_lock(session_id=session_id, timeout_s=15.0):
                return session_send.send_when_idle(session_id, prompt, landed=landed)  # type: ignore[arg-type]
        except PaneLockTimeoutError:
            return "not_now"

    return deliver
