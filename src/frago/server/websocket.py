"""WebSocket connection manager for real-time updates.

Provides WebSocket broadcast capability for:
- Task status updates
- Session sync events
- Log streaming
"""

import asyncio
import json
import threading
import time
import uuid
from datetime import datetime
from typing import Any

from fastapi import WebSocket

# 服务端进程级启动实例 ID：每次重启刷新，供前端精准识别 8093 重启并触发全量重对账。
SERVER_BOOT_ID: str = uuid.uuid4().hex[:16]


def get_server_boot_id() -> str:
    """返回当前服务进程实例标识（单进程生命周期内恒定，重启后变更）。"""
    return SERVER_BOOT_ID


class ConnectionManager:
    """Manages WebSocket connections and message broadcasting."""

    def __init__(self):
        self.active_connections: set[WebSocket] = set()
        self._lock = asyncio.Lock()

    async def connect(self, websocket: WebSocket) -> None:
        """Accept a new WebSocket connection.

        Args:
            websocket: The WebSocket connection to accept
        """
        await websocket.accept()
        async with self._lock:
            self.active_connections.add(websocket)

    async def disconnect(self, websocket: WebSocket) -> None:
        """Remove a WebSocket connection.

        Args:
            websocket: The WebSocket connection to remove
        """
        async with self._lock:
            self.active_connections.discard(websocket)

    async def broadcast(self, message: dict[str, Any]) -> None:
        """Send a message to all connected clients concurrently without holding the lock.

        Args:
            message: Message dict to broadcast
        """
        async with self._lock:
            if not self.active_connections:
                return
            snapshot = tuple(self.active_connections)

        message_json = json.dumps(message, default=str)

        async def _send_one(connection: WebSocket) -> WebSocket | None:
            try:
                await asyncio.wait_for(connection.send_text(message_json), timeout=2.0)
                return None
            except Exception:
                return connection

        results = await asyncio.gather(
            *(_send_one(conn) for conn in snapshot),
            return_exceptions=True,
        )
        dead_connections = [
            conn
            for conn, outcome in zip(snapshot, results, strict=False)
            if outcome is not None
        ]

        if dead_connections:
            async with self._lock:
                for conn in dead_connections:
                    self.active_connections.discard(conn)

    async def send_personal(
        self, websocket: WebSocket, message: dict[str, Any]
    ) -> None:
        """Send a message to a specific client.

        Args:
            websocket: Target WebSocket connection
            message: Message dict to send
        """
        try:
            await websocket.send_text(json.dumps(message, default=str))
        except Exception:
            await self.disconnect(websocket)

    @property
    def connection_count(self) -> int:
        """Get the number of active connections."""
        return len(self.active_connections)


# Global connection manager instance
manager = ConnectionManager()


# Message type constants
class MessageType:
    """WebSocket message types."""

    # Connection events
    CONNECTED = "connected"
    PING = "ping"
    PONG = "pong"

    # Task events
    TASK_STARTED = "task_started"
    TASK_UPDATED = "task_updated"
    TASK_COMPLETED = "task_completed"
    TASK_ERROR = "task_error"

    # Session events
    SESSION_CREATED = "session_created"
    SESSION_UPDATED = "session_updated"

    # Workbench session streaming (replaces 5s record polling)
    SESSION_RECORDS_APPEND = "session_records_append"
    SESSION_TURN_DONE = "session_turn_done"
    SESSION_QUEUE_UPDATE = "session_queue_update"
    # 新建会话准备期阶段进展播报（launching / submitting / claiming / liveness_guard）
    SESSION_LAUNCH_STAGE = "session_launch_stage"
    # 新建会话把手认领到真编号或启动失败：毫秒级推送给前端，消除轮询空等
    SESSION_LAUNCH_RESOLVED = "session_launch_resolved"
    # 会话页右栏：旁路 AI 改完了一场会话的槽位
    SESSION_OBSERVER_UPDATE = "session_observer_update"
    # 统一决策收件箱变更推送
    DECISION_INBOX_UPDATE = "decision_inbox_update"
    # 结对页右栏：中继那侧说对面动了，这一栏该重取一次（data.code 是哪个 team）
    TEAM_PEER_ACTIVITY = "team_peer_activity"

    # Recipe events
    RECIPE_STARTED = "recipe_started"
    RECIPE_COMPLETED = "recipe_completed"
    # 请开着的界面在右侧打开某个配方的页面（见 routes/recipes.py show_recipe_app）
    RECIPE_APP_OPEN = "recipe_app_open"
    # 配方经总线发布或非只读模式执行完结后推送状态变更，驱动会话浮层原地同步
    RECIPE_STATE_CHANGED = "recipe_state_changed"
    # 同源配方页面轻量 DOM 自动化动作桥（复用 aos 动词：cursor / click / scroll / type / overlay / abort）
    RECIPE_UI_ACTION = "recipe_ui_action"

    # Agent session events (unified streaming)
    AGENT_TEXT_DELTA = "agent_text_delta"
    AGENT_TOOL_EXECUTING = "agent_tool_executing"
    AGENT_TOOL_RESULT = "agent_tool_result"
    AGENT_SESSION_STATUS = "agent_session_status"
    AGENT_SESSION_RESOLVED = "agent_session_resolved"
    AGENT_USER_MESSAGE = "agent_user_message"

    # Init events
    INIT_PROGRESS = "init_progress"
    INIT_STEP_COMPLETE = "init_step_complete"
    INIT_ERROR = "init_error"

    # Data push events (for cache updates)
    DATA_INITIAL = "data_initial"       # Full data on connect
    DATA_RECIPES = "data_recipes"       # Recipes updated
    DATA_SKILLS = "data_skills"         # Skills updated
    DATA_COMMUNITY_RECIPES = "data_community_recipes"  # Community recipes updated
    DATA_VERSION = "data_version"       # Version info updated
    DATA_UPDATE_STATUS = "data_update_status"  # Self-update status
    DATA_MODEL_RANKING_UPDATED = "data_model_ranking_updated"
    DATA_HARNESS_SUBSCRIPTIONS_UPDATED = "data_harness_subscriptions_updated"
    DATA_SESSION_INDEX_HEALTH_UPDATED = "data_session_index_health_updated"
    DATA_PROXY_ADVISORY_UPDATED = "data_proxy_advisory_updated"

    # PA event stream (real-time PA decision visibility for Timeline)
    PA_INGESTION = "pa_ingestion"
    PA_DECISION = "pa_decision"
    PA_AGENT_LAUNCHED = "pa_agent_launched"
    PA_AGENT_EXITED = "pa_agent_exited"
    PA_REPLY = "pa_reply"

    # Timeline aggregated event (humanized, ready for frontend rendering)
    TIMELINE_EVENT = "timeline_event"


def create_message(
    msg_type: str,
    data: dict[str, Any] | None = None,
    task_id: str | None = None,
) -> dict[str, Any]:
    """Create a WebSocket message.

    Args:
        msg_type: Message type from MessageType constants
        data: Optional message payload
        task_id: Optional associated task ID

    Returns:
        Formatted message dict
    """
    message = {
        "type": msg_type,
        "timestamp": datetime.now().isoformat(),
    }

    if task_id:
        message["task_id"] = task_id

    if data:
        message["data"] = data

    return message


async def broadcast_task_update(
    task_id: str,
    status: str,
    data: dict[str, Any] | None = None,
) -> None:
    """Broadcast a task status update.

    Args:
        task_id: Task identifier
        status: Task status (running, completed, error)
        data: Optional additional data
    """
    msg_type = {
        "running": MessageType.TASK_STARTED,
        "completed": MessageType.TASK_COMPLETED,
        "error": MessageType.TASK_ERROR,
    }.get(status, MessageType.TASK_UPDATED)

    message = create_message(msg_type, data, task_id)
    message["status"] = status
    await manager.broadcast(message)


async def broadcast_decision_inbox_update(
    counts: dict[str, int] | None = None,
    *,
    action: str = "refresh",
    proposal_id: str | None = None,
    session_id: str | None = None,
) -> None:
    """广播统一决策收件箱状态变更事件。"""
    payload: dict[str, Any] = {"action": action}
    if counts is not None:
        payload["counts"] = counts
    if proposal_id:
        payload["proposal_id"] = proposal_id
    if session_id:
        payload["session_id"] = session_id
    message = create_message(MessageType.DECISION_INBOX_UPDATE, payload)
    await manager.broadcast(message)


async def broadcast_session_updated(
    session_id: str,
    *,
    need_decision: bool,
    running: bool,
    status: str,
    reason: str,
    updated_at: float | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """广播会话轻量权威状态变更事件（沿用 session_updated，向后兼容既有监听者）。"""
    sid = str(session_id or "").strip()
    if not sid:
        return {}
    payload: dict[str, Any] = {
        "session_id": sid,
        "need_decision": bool(need_decision),
        "running": bool(running),
        "status": str(status),
        "reason": str(reason),
        "updated_at": float(updated_at if updated_at is not None else time.time()),
        "server_boot_id": get_server_boot_id(),
    }
    if extra:
        for k, v in extra.items():
            if k not in payload and v is not None:
                payload[k] = v
    message = create_message(MessageType.SESSION_UPDATED, payload)
    await manager.broadcast(message)
    return payload


_recipe_rev_lock = threading.Lock()
_recipe_revs: dict[tuple[str, str], int] = {}


def next_recipe_rev(recipe: str, slot: str = "default") -> int:
    """按 (recipe, slot) 分配单调递增的配方状态版本号（同进程生命周期内严禁回退）。"""
    key = ((recipe or "").strip(), (slot or "default").strip() or "default")
    with _recipe_rev_lock:
        rev = _recipe_revs.get(key, 0) + 1
        _recipe_revs[key] = rev
        return rev


def reset_recipe_revs() -> None:
    """测试辅助：清空内存中的配方版本水标表。"""
    with _recipe_rev_lock:
        _recipe_revs.clear()


async def broadcast_recipe_state_changed(
    recipe: str,
    *,
    slot: str = "default",
    mode: str | None = None,
    execution_id: str | None = None,
    source_session_id: str | None = None,
    resource_id: str | None = None,
    updated_at: str | None = None,
) -> dict[str, Any]:
    """广播带单调 recipe_rev 与 server_boot_id 的配方状态变更事件。"""
    norm_slot = (slot or "default").strip() or "default"
    rev = next_recipe_rev(recipe, norm_slot)
    payload: dict[str, Any] = {
        "recipe": recipe,
        "slot": norm_slot,
        "recipe_rev": rev,
        "server_boot_id": get_server_boot_id(),
        "updated_at": updated_at or datetime.now().isoformat(),
    }
    if mode:
        payload["mode"] = mode
    if execution_id:
        payload["execution_id"] = execution_id
    if source_session_id:
        payload["source_session_id"] = source_session_id
    if resource_id:
        payload["resource_id"] = resource_id
    message = create_message(MessageType.RECIPE_STATE_CHANGED, payload)
    await manager.broadcast(message)
    return payload


async def broadcast_recipe_ui_action(
    recipe: str,
    actions: list[dict[str, Any]],
    *,
    slot: str = "default",
    session_id: str | None = None,
    batch_id: str | None = None,
) -> dict[str, Any]:
    """广播同源配方轻量自动化动作批次，由前端 L2 SessionSyncEngine 单口分发至对应会话浮层。"""
    norm_slot = (slot or "default").strip() or "default"
    bid = (batch_id or "").strip() or uuid.uuid4().hex[:12]
    payload: dict[str, Any] = {
        "recipe": recipe,
        "slot": norm_slot,
        "batch_id": bid,
        "actions": actions,
        "server_boot_id": get_server_boot_id(),
    }
    if session_id:
        payload["session_id"] = session_id
    message = create_message(MessageType.RECIPE_UI_ACTION, payload)
    await manager.broadcast(message)
    return payload


async def broadcast_model_ranking_updated(
    snapshot: dict[str, Any] | None = None,
    *,
    event_reason: str = "ranking_refresh",
    routing_overview: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """广播每日模型能力排名快照与路由状态灯更新事件（含单调 ranking_rev 与 server_boot_id）。"""
    snap = snapshot or {}
    overview = routing_overview
    if overview is None:
        try:
            from frago.ranking import build_routing_overview

            overview = build_routing_overview(snap if snap else None)
        except Exception:
            overview = {}
    payload: dict[str, Any] = {
        "server_boot_id": get_server_boot_id(),
        "ranking_rev": int(snap.get("ranking_rev") or 0),
        "probe_rev": int(snap.get("probe_rev") or 0),
        "snapshot_date": snap.get("snapshot_date"),
        "generated_at": snap.get("generated_at"),
        "status": snap.get("status") or "completed",
        "routing_mode": overview.get("routing_mode", "api_fallback"),
        "routing_reason_code": overview.get("routing_reason_code", "routing.neverProbed"),
        "active_signal_count": len(overview.get("quota_signals") or ()),
        "event_reason": event_reason,
    }
    message = create_message(MessageType.DATA_MODEL_RANKING_UPDATED, payload)
    await manager.broadcast(message)
    return payload


async def broadcast_harness_subscriptions_updated(
    snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """广播本机 Harness 官方订阅探测更新事件（含单调 probe_rev 与 server_boot_id）。"""
    snap = snapshot or {}
    payload: dict[str, Any] = {
        "server_boot_id": get_server_boot_id(),
        "probe_rev": int(snap.get("probe_rev") or 0),
        "snapshot_at": snap.get("snapshot_at") or snap.get("generated_at"),
        "status": snap.get("status") or "completed",
    }
    message = create_message(MessageType.DATA_HARNESS_SUBSCRIPTIONS_UPDATED, payload)
    await manager.broadcast(message)
    return payload


async def broadcast_session_index_health_updated(
    health: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """广播会话索引健康投影更新事件（Contract 2，含单调 sync_rev 与 server_boot_id）。"""
    snap = dict(health or {})
    snap.setdefault("server_boot_id", get_server_boot_id())
    message = create_message(MessageType.DATA_SESSION_INDEX_HEALTH_UPDATED, snap)
    await manager.broadcast(message)
    return snap


async def broadcast_proxy_advisory_updated(
    advisory: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """广播本地代理路径临期预警复检更新事件（含单调 advisory_rev 与 server_boot_id）。"""
    snap = dict(advisory or {})
    snap.setdefault("server_boot_id", get_server_boot_id())
    message = create_message(MessageType.DATA_PROXY_ADVISORY_UPDATED, snap)
    await manager.broadcast(message)
    return snap
