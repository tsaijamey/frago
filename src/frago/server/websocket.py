"""WebSocket connection manager for real-time updates.

Provides WebSocket broadcast capability for:
- Task status updates
- Session sync events
- Log streaming
"""

import asyncio
import json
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
        """Send a message to all connected clients.

        Args:
            message: Message dict to broadcast
        """
        if not self.active_connections:
            return

        message_json = json.dumps(message, default=str)
        dead_connections: list[WebSocket] = []

        async with self._lock:
            for connection in self.active_connections:
                try:
                    await connection.send_text(message_json)
                except Exception:
                    dead_connections.append(connection)

        # Clean up dead connections
        for conn in dead_connections:
            await self.disconnect(conn)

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
    SESSION_SYNC = "session_sync"
    SESSION_CREATED = "session_created"
    SESSION_UPDATED = "session_updated"

    # Workbench session streaming (replaces 5s record polling)
    SESSION_RECORDS_APPEND = "session_records_append"
    SESSION_TURN_DONE = "session_turn_done"
    SESSION_QUEUE_UPDATE = "session_queue_update"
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
    DATA_TASKS = "data_tasks"           # Tasks list updated
    DATA_DASHBOARD = "data_dashboard"   # Dashboard updated
    DATA_RECIPES = "data_recipes"       # Recipes updated
    DATA_SKILLS = "data_skills"         # Skills updated
    DATA_COMMUNITY_RECIPES = "data_community_recipes"  # Community recipes updated
    DATA_VERSION = "data_version"       # Version info updated
    DATA_UPDATE_STATUS = "data_update_status"  # Self-update status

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


async def broadcast_session_sync(sessions: list[dict[str, Any]]) -> None:
    """Broadcast session sync update.

    Args:
        sessions: List of session data
    """
    message = create_message(MessageType.SESSION_SYNC, {"sessions": sessions})
    await manager.broadcast(message)


async def broadcast_decision_inbox_update(
    counts: dict[str, int] | None = None,
    *,
    action: str = "refresh",
    proposal_id: str | None = None,
) -> None:
    """广播统一决策收件箱状态变更事件。"""
    payload: dict[str, Any] = {"action": action}
    if counts is not None:
        payload["counts"] = counts
    if proposal_id:
        payload["proposal_id"] = proposal_id
    message = create_message(MessageType.DECISION_INBOX_UPDATE, payload)
    await manager.broadcast(message)
