"""Ingestion scheduler — polls channels, ingests messages into TaskBoard.

Channels are config declarations (a pair of poll + notify recipes), not code components.
Adding a new channel requires zero code changes — just config + recipes.

The scheduler's job is:
1. Poll channels via recipes
2. Classify each new message into a thread (L1/L2 via thread_classifier)
3. Ingest into TaskBoard via ``Ingestor.ingest_external`` (single source of truth)
4. Enqueue the message to the PA message queue for immediate processing

Dedup is TaskBoard's responsibility: ``board.append_msg`` of the same msg_id
writes a ``duplicate_msg_ingest`` timeline entry instead of creating a second
Msg. Spec 20260512 v1.2 freeze: TaskStore + ingested_tasks.json are gone;
board.timeline.jsonl is the only persistence layer.
"""

import asyncio
import contextlib
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

logger = logging.getLogger(__name__)


@dataclass
class ChannelConfig:
    """A channel declaration from config.json."""

    name: str
    poll_recipe: str
    notify_recipe: str
    poll_interval_seconds: int = 120
    poll_timeout_seconds: int = 20
    # "poll" → periodic recipe invocation returning a message batch (default).
    # "stream" → spawn poll_recipe as a long-lived subprocess; each stdout line
    # is one `{"type": "message", ...}` event fed straight into ingest_message.
    mode: str = "poll"
    # False → skip this channel at startup (no poll loop). Lets a channel stay
    # documented in config.json without spamming the log when its secrets /
    # recipe aren't configured (e.g. email needing email/password).
    enabled: bool = True
    default_employee_id: str | None = None
    default_agent_kernel: str | None = None
    default_profile_id: str | None = None
    secret_profile: str | None = None
    tenant_trust_tier: str = "unclassified"
    tenant_label: str | None = None
    reply_style: str | None = None
    bindings: list[Any] = field(default_factory=list)


class IngestionScheduler:

    def __init__(
        self,
        channels: list[ChannelConfig],
        *,
        use_feishu_pool: bool = True,
    ) -> None:
        self._channels = channels
        self._channel_tasks: dict[str, asyncio.Task[None]] = {}
        self._stop_event = asyncio.Event()
        self._lock = asyncio.Lock()
        self._use_feishu_pool = bool(use_feishu_pool)
        self._feishu_pool: Any = None
        # Phase 3 (去账本) + #175 (CommunicationChannel 实例隔离):
        # 按通道实例名 channel_name 维护独立 FIFO 有界去重桶，既防单通道 lark WS /
        # email 重投，又避免同群多机器人跨通道互相误吞及高流量通道挤出低流量通道历史。
        self._seen_msg_ids_by_channel: dict[str, dict[str, None]] = {}
        self._seen_cap = 5000
        # Set by PrimaryAgentService after initialization
        self._pa_enqueue: asyncio.coroutines | None = None
        # Shared runner — avoids recreating RecipeRegistry + ExecutionStore per poll
        from frago.recipes.runner import RecipeRunner
        self._runner = RecipeRunner()

    def _uses_feishu_pool(self, ch: ChannelConfig) -> bool:
        """Route Feishu stream channels into the single-process async pool (Phase 2)."""
        return (
            self._use_feishu_pool
            and ch.mode == "stream"
            and ch.poll_recipe == "feishu_stream_messages"
            and type(self)._stream_loop is IngestionScheduler._stream_loop
        )

    def _ensure_feishu_pool(self):
        if self._feishu_pool is None:
            from frago.server.services.ingestion.feishu_pool import (
                FeishuMultiStreamManager,
            )

            async def _dispatch_card(payload: dict[str, Any]) -> dict[str, Any]:
                from frago.server.services.channel_card_coordinator import (
                    handle_card_action,
                )

                result = await handle_card_action(payload)
                if (
                    isinstance(result, tuple)
                    and len(result) == 2
                    and isinstance(result[0], int)
                    and not isinstance(result[0], bool)
                ):
                    _status_code, body = result
                    return body
                return result

            self._feishu_pool = FeishuMultiStreamManager(
                on_message=self.ingest_message,
                on_card_action=_dispatch_card,
            )
        return self._feishu_pool

    def get_feishu_pool_status(self) -> dict[str, Any]:
        """Return runtime status and ignored-event metrics of the single-process Feishu pool."""
        if self._feishu_pool is None:
            return {
                "process_count": 1,
                "spawned_subprocess_count": 0,
                "channel_count": 0,
                "connected_count": 0,
                "ignored_events_total": 0,
                "ignored_events_by_type": {},
                "channels": [],
            }
        return self._feishu_pool.get_status()

    def set_pa_enqueue(self, enqueue_fn: object) -> None:
        """Register the PA message queue enqueue function.

        Called by PrimaryAgentService during server startup so the scheduler
        can deliver messages to the PA queue without a circular import.
        """
        self._pa_enqueue = enqueue_fn

    async def start(self) -> None:
        if self.is_running:
            logger.warning("IngestionScheduler already running")
            return
        self._stop_event.clear()
        feishu_chs = [ch for ch in self._channels if self._uses_feishu_pool(ch)]
        other_chs = [ch for ch in self._channels if not self._uses_feishu_pool(ch)]
        if feishu_chs:
            await self._ensure_feishu_pool().start(feishu_chs)
        for ch in other_chs:
            if ch.mode == "stream":
                task = asyncio.create_task(
                    self._stream_loop(ch),
                    name=f"ingestion-stream-{ch.name}",
                )
            else:
                task = asyncio.create_task(
                    self._channel_loop(ch),
                    name=f"ingestion-{ch.name}",
                )
            self._channel_tasks[ch.name] = task
        logger.info(
            "IngestionScheduler started (channels=%s, feishu_pooled=%d)",
            [c.name for c in self._channels],
            len(feishu_chs),
        )

    async def stop(self) -> None:
        if not self.is_running:
            return
        self._stop_event.set()
        if self._feishu_pool is not None:
            await self._feishu_pool.stop()
        tasks_to_cancel = list(self._channel_tasks.values())
        for task in tasks_to_cancel:
            task.cancel()
        if tasks_to_cancel:
            await asyncio.gather(*tasks_to_cancel, return_exceptions=True)
        self._channel_tasks.clear()
        logger.info("IngestionScheduler stopped")

    @property
    def is_running(self) -> bool:
        pool_running = self._feishu_pool is not None and self._feishu_pool.is_running
        return bool(self._channel_tasks) or pool_running

    @property
    def active_channel_names(self) -> list[str]:
        names = list(self._channel_tasks.keys())
        if self._feishu_pool is not None:
            for ch_name in self._feishu_pool.active_channel_names:
                if ch_name not in names:
                    names.append(ch_name)
        return names

    def _prune_seen_buckets(self, active_channels: list[ChannelConfig]) -> None:
        """清理 reload 后已移除或停用通道的残留去重桶，保留仍在用通道的幂等历史。"""
        active_names = {(c.name or "").strip() for c in active_channels}
        for stale_name in [
            name for name in self._seen_msg_ids_by_channel if name not in active_names
        ]:
            self._seen_msg_ids_by_channel.pop(stale_name, None)

    async def reload(
        self,
        *,
        enabled: bool,
        channels: list[ChannelConfig],
    ) -> dict[str, Any]:
        """热重载任务摄入调度器：按最新配置停止旧循环并按需拉起启用通道。

        飞书流式通道通过 FeishuMultiStreamManager 差异热重载：未变更的通道保持长连接不中断。
        """
        async with self._lock:
            active = [c for c in channels if c.enabled]
            self._channels = active
            self._prune_seen_buckets(active if enabled else [])

            if not enabled or not active:
                await self.stop()
                return {
                    "running": False,
                    "active_channels": [],
                }

            self._stop_event.clear()
            feishu_chs = [ch for ch in active if self._uses_feishu_pool(ch)]
            other_chs = [ch for ch in active if not self._uses_feishu_pool(ch)]

            # Diff-based reload for pooled Feishu channels (keeps unchanged WS connections warm)
            if feishu_chs:
                await self._ensure_feishu_pool().reload(feishu_chs)
            elif self._feishu_pool is not None:
                await self._feishu_pool.stop()

            # Restart non-pooled channels cleanly
            old_tasks = list(self._channel_tasks.values())
            for task in old_tasks:
                task.cancel()
            if old_tasks:
                await asyncio.gather(*old_tasks, return_exceptions=True)
            self._channel_tasks.clear()

            for ch in other_chs:
                if ch.mode == "stream":
                    task = asyncio.create_task(
                        self._stream_loop(ch),
                        name=f"ingestion-stream-{ch.name}",
                    )
                else:
                    task = asyncio.create_task(
                        self._channel_loop(ch),
                        name=f"ingestion-{ch.name}",
                    )
                self._channel_tasks[ch.name] = task

            return {
                "running": self.is_running,
                "active_channels": [c.name for c in active],
            }

    async def restart_recipe_streams(
        self, recipe_name: str, secret_profile: str | None = None
    ) -> list[str]:
        """更新运行中流配方密钥后，仅重启引用该配方（且匹配密钥槽位）的流式长连接通道。"""
        target = (recipe_name or "").strip()
        target_profile = (secret_profile or "").strip() if secret_profile is not None else None
        if not target:
            return []
        async with self._lock:
            if not self.is_running:
                return []
            restarted: list[str] = []
            for ch in self._channels:
                if ch.mode != "stream":
                    continue
                if ch.poll_recipe != target and ch.notify_recipe != target:
                    continue
                from frago.channel_outbound_guard import resolve_channel_secret_profile

                resolved_ch_profile, _ = resolve_channel_secret_profile(
                    ch.name, explicit_secret_profile=ch.secret_profile
                )
                ch_profile = resolved_ch_profile or ""
                if target_profile is not None and ch_profile != target_profile:
                    continue
                if self._uses_feishu_pool(ch) and self._feishu_pool is not None:
                    if await self._feishu_pool.restart_channel(ch.name, ch):
                        restarted.append(ch.name)
                    continue
                old_task = self._channel_tasks.pop(ch.name, None)
                if old_task is None:
                    continue
                old_task.cancel()
                await asyncio.gather(old_task, return_exceptions=True)
                if not self._stop_event.is_set():
                    new_task = asyncio.create_task(
                        self._stream_loop(ch),
                        name=f"ingestion-stream-{ch.name}",
                    )
                    self._channel_tasks[ch.name] = new_task
                    restarted.append(ch.name)
            if restarted:
                logger.info(
                    "IngestionScheduler restarted stream channels for recipe %s: %s",
                    target,
                    restarted,
                )
            return restarted

    async def _channel_loop(self, ch: ChannelConfig) -> None:
        """Per-channel polling loop with its own interval."""
        await asyncio.sleep(5)  # Startup delay
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(
                    self._poll_channel(ch),
                    timeout=ch.poll_timeout_seconds,
                )
            except TimeoutError:
                logger.error(
                    "Poll channel %s timed out after %ds",
                    ch.name, ch.poll_timeout_seconds,
                )
            except Exception:
                logger.exception("Failed to poll channel: %s", ch.name)
            # Each channel sleeps its own interval
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(), timeout=ch.poll_interval_seconds
                )
                break  # stop_event was set
            except TimeoutError:
                continue

    @staticmethod
    def _channel_recipe_params(ch: ChannelConfig) -> tuple[dict[str, Any], str | None]:
        """Build recipe params and normalized secret_profile for a channel instance."""
        from frago.channel_outbound_guard import resolve_channel_secret_profile

        params: dict[str, Any] = {"notify_recipe": ch.notify_recipe}
        profile, _allow_default = resolve_channel_secret_profile(
            ch.name, explicit_secret_profile=ch.secret_profile
        )
        if profile:
            params["secret_profile"] = profile
        return params, profile

    async def _poll_channel(self, ch: ChannelConfig) -> None:
        """Call poll_recipe, parse return value, ingest each message, deliver to PA."""
        poll_params, profile = self._channel_recipe_params(ch)
        result = await asyncio.to_thread(
            self._runner.run, ch.poll_recipe,
            params=poll_params,
            secret_profile=profile,
        )
        if not result.get("success"):
            logger.warning(
                "Poll recipe %s returned failure: %s",
                ch.poll_recipe,
                result.get("error", "unknown"),
            )
            return

        messages = result.get("data", {}).get("messages", [])
        if not messages:
            logger.info("Poll %s: no new messages", ch.poll_recipe)
            return
        logger.info("Poll %s: %d message(s) received", ch.poll_recipe, len(messages))

        new_count = 0
        for msg in messages:
            if await self.ingest_message(ch, msg):
                new_count += 1

        if new_count:
            logger.info("Poll %s: %d new message(s) ingested into TaskBoard", ch.poll_recipe, new_count)

    def _seen(self, channel_name: str, msg_id: str) -> bool:
        """Record (channel_name, msg_id); return True if already seen in this channel (FIFO-capped)."""
        ch_key = (channel_name or "").strip()
        bucket = self._seen_msg_ids_by_channel.setdefault(ch_key, {})
        if msg_id in bucket:
            return True
        bucket[msg_id] = None
        while len(bucket) > self._seen_cap:
            # drop oldest within this channel's bucket (insertion-ordered dict)
            oldest = next(iter(bucket))
            bucket.pop(oldest, None)
        return False

    async def ingest_message(self, ch: ChannelConfig, msg: dict[str, Any]) -> bool:
        """Classify + enqueue a single message to the PA queue (Phase 3: 去账本).

        Shared by poll mode (_poll_channel) and stream mode (_stream_loop).
        瘦成 classify → conv_key → enqueue(QueueMessage with reply_context)；不再写
        board / Ingestor / 账本 trace。Returns True if newly enqueued, False if
        skipped (malformed payload or in-memory seen-set dedup hit).
        """
        msg_id = str(msg.get("id", ""))
        if not msg_id or "prompt" not in msg:
            logger.warning("Channel %s: message missing required fields, skipping", ch.name)
            return False

        # Channel redelivery defense (per CommunicationChannel instance): lark WS /
        # email re-poll can deliver the same msg_id twice within one channel, while
        # distinct channel instances (e.g. multi-bot in one group) must stay isolated.
        channel_name = (ch.name or "").strip()
        if self._seen(channel_name, msg_id):
            logger.info(
                "Channel %s: duplicate msg %s (seen-set hit) — skip PA enqueue",
                channel_name or ch.name, msg_id,
            )
            return False

        from frago.server.services.routing.thread_classifier import (
            classify as thread_classify,
        )

        from frago.channel_outbound_guard import resolve_channel_secret_profile

        reply_ctx = dict(msg.get("reply_context") or {})
        eff_profile, _ = resolve_channel_secret_profile(
            ch.name, explicit_secret_profile=getattr(ch, "secret_profile", None)
        )
        if eff_profile and not reply_ctx.get("secret_profile"):
            reply_ctx["secret_profile"] = eff_profile
        sender = reply_ctx.get("sender_id") or reply_ctx.get("sender") or ""
        classify_result = thread_classify(
            channel=ch.name,
            sender=sender,
            content=msg["prompt"],
            reply_context=reply_ctx,
        )

        if self._pa_enqueue:
            try:
                await self._pa_enqueue({
                    "type": "user_message",
                    "msg_id": msg_id,
                    "channel": ch.name,
                    "channel_message_id": msg_id,
                    "prompt": msg["prompt"],
                    "reply_context": reply_ctx,
                    "conv_key": classify_result.conv_key,
                    "received_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                })
                logger.info(
                    "Message %s enqueued to PA (conv_key=%s, layer=%s)",
                    msg_id, classify_result.conv_key, classify_result.layer,
                )
            except Exception:
                logger.exception("Failed to enqueue message %s to PA", msg_id)

        # 依据本体 ChannelRenderingCapability.decision_card_auto_supersede_on_new_message 决定
        # 新文本消息是否自动作废旧决策卡：飞书等外部异步消息渠道恒为 False（群聊与私聊交互卡
        # 跨新发言保持待决可点，不被打断洗成失效）；仅线性单人面（如 webui）自动替代旧卡。
        if classify_result.conv_key:
            try:
                from frago.server.services.channel_policy import get_channel_policy

                auto_supersede = (
                    get_channel_policy(ch.name)
                    .capability.decision_card_auto_supersede_on_new_message
                )
            except Exception:
                logger.debug(
                    "Failed to resolve channel policy for %s; default to keeping cards pending",
                    ch.name,
                    exc_info=True,
                )
                auto_supersede = False

            if auto_supersede:
                try:
                    from frago.decision_inbox import get_decision_inbox_service
                    from frago.server.services.channel_card_coordinator import (
                        trigger_patch_card_for_items,
                    )

                    svc = get_decision_inbox_service()
                    superseded_cards = svc.supersede_pending_for_conv(
                        conv_key=classify_result.conv_key,
                        reason="同会话收到新文本消息，旧决策卡自动失效",
                        actor="system",
                    )
                    if superseded_cards:
                        trigger_patch_card_for_items(
                            superseded_cards,
                            status="superseded",
                            summary_text="同会话收到新文本消息，旧卡已失效",
                        )
                        with contextlib.suppress(Exception):
                            from frago.server.websocket import broadcast_decision_inbox_update

                            first_sid = next(
                                (
                                    str(c.get("session_id") or "").strip()
                                    for c in superseded_cards
                                    if str(c.get("session_id") or "").strip()
                                ),
                                None,
                            )
                            await broadcast_decision_inbox_update(
                                None,
                                action="channel_reply_superseded",
                                proposal_id=str(superseded_cards[0].get("proposal_id") or "") or None,
                                session_id=first_sid,
                            )
                except Exception:
                    logger.warning(
                        "Failed to supersede pending cards for conv_key=%s",
                        classify_result.conv_key,
                        exc_info=True,
                    )

        return True

    # -- stream mode (long-connection recipes) --

    async def _stream_loop(self, ch: ChannelConfig) -> None:
        """Keep `poll_recipe` alive as a streaming subprocess.

        Each stdout line from the recipe must be a JSON object
        `{"type": "message", "id", "prompt", "reply_context"}`; lines with
        other `type` values are ignored (reserved for future control events).

        The recipe subprocess is expected to never exit voluntarily; if it does
        (crash, network error, flag day) it is restarted with exponential
        backoff. The spawn + backoff + teardown loop lives in the generic
        ``RecipeSupervisor``; this method only wires a channel-ingestion sink
        into it (``restart_policy="always"`` to match the original
        "restart on any exit" stream behaviour).
        """
        from frago.server.services.recipe_supervisor import (
            RecipeSupervisor,
            SupervisedRecipe,
        )

        stream_params, profile = self._channel_recipe_params(ch)
        spec = SupervisedRecipe(
            recipe=ch.poll_recipe,
            params=stream_params,
            restart_policy="always",
            max_backoff=60,
            initial_backoff=2,
            startup_delay=5.0,
            name=ch.name,
            secret_profile=profile,
        )
        supervisor = RecipeSupervisor(
            spec,
            _ChannelIngestSink(self, ch),
            runner=self._runner,
            stop_event=self._stop_event,
        )
        await supervisor.run()


class _ChannelIngestSink:
    """RecipeSupervisor sink that turns each stdout line into an ingested msg.

    Preserves the original ``_read_stream`` semantics: parse the line as JSON,
    ignore non-``message`` event types, feed ``message`` events into
    ``ingest_message``; stderr lines are logged with the ``[stream:<name>]``
    prefix.
    """

    def __init__(self, scheduler: IngestionScheduler, ch: ChannelConfig) -> None:
        self._scheduler = scheduler
        self._ch = ch

    async def on_stdout_line(self, line: bytes) -> None:
        ch = self._ch
        try:
            msg = json.loads(line.decode("utf-8", errors="replace"))
        except json.JSONDecodeError:
            logger.warning(
                "Stream %s: non-JSON stdout line: %s",
                ch.name, line[:200],
            )
            return
        evt_type = msg.get("type")
        if evt_type == "card_action":
            try:
                from frago.server.services.channel_card_coordinator import (
                    handle_card_action,
                )

                payload = dict(msg)
                payload.setdefault("channel", ch.name)
                await handle_card_action(payload)
            except Exception:
                logger.exception(
                    "Stream %s: handle_card_action failed for %s",
                    ch.name,
                    msg.get("correlation_id") or msg.get("proposal_id"),
                )
            return
        if evt_type != "message":
            logger.debug(
                "Stream %s: ignoring non-message event type=%s",
                ch.name, evt_type,
            )
            return
        try:
            await self._scheduler.ingest_message(ch, msg)
        except Exception:
            logger.exception(
                "Stream %s: ingest_message failed for %s",
                ch.name, msg.get("id"),
            )

    async def on_stderr_line(self, line: bytes) -> None:
        logger.info(
            "[stream:%s] %s",
            self._ch.name,
            line.decode(errors="replace").rstrip(),
        )


_scheduler_instance: IngestionScheduler | None = None


def get_ingestion_scheduler() -> IngestionScheduler | None:
    """Return the active server IngestionScheduler instance, if initialized."""
    return _scheduler_instance


def set_ingestion_scheduler(scheduler: IngestionScheduler | None) -> None:
    """Register or clear the server-level IngestionScheduler instance."""
    global _scheduler_instance
    _scheduler_instance = scheduler


