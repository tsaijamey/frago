"""Unified data models for server state management.

These dataclasses represent the internal state of the server.
They can be converted to/from Pydantic API models as needed.
"""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional


# ============================================================
# Task Models
# ============================================================


@dataclass
class TaskStep:
    """A single step in a task execution."""

    timestamp: datetime
    type: str  # user, assistant, tool_call, tool_result, system
    content: str
    tool_name: Optional[str] = None
    tool_call_id: Optional[str] = None
    tool_result: Optional[str] = None


@dataclass
class ToolUsageStat:
    """Tool usage statistics."""

    name: str
    count: int


@dataclass
class TaskSummary:
    """Summary of a completed task."""

    total_duration_ms: int = 0
    user_message_count: int = 0
    assistant_message_count: int = 0
    tool_call_count: int = 0
    tool_success_count: int = 0
    tool_error_count: int = 0
    most_used_tools: List[ToolUsageStat] = field(default_factory=list)


# ============================================================
# Recipe Models
# ============================================================


@dataclass
class Recipe:
    """Recipe item."""

    name: str
    description: Optional[str] = None
    #: 给人看的中英标题 {"zh-CN": ..., "en": ...}；空着表示这张配方还没起过名，
    #: 界面回落到 name。
    title: dict[str, str] = field(default_factory=dict)
    category: str = "atomic"  # atomic, workflow
    icon: Optional[str] = None
    tags: List[str] = field(default_factory=list)
    path: Optional[str] = None
    source: Optional[str] = None
    runtime: Optional[str] = None
    has_page: bool = False


@dataclass
class CommunityRecipe:
    """Community recipe item."""

    name: str
    url: str
    description: Optional[str] = None
    version: Optional[str] = None
    type: str = "atomic"
    runtime: Optional[str] = None
    tags: List[str] = field(default_factory=list)
    installed: bool = False
    installed_version: Optional[str] = None
    has_update: bool = False


# ============================================================
# Skill Models
# ============================================================


@dataclass
class Skill:
    """Skill item."""

    name: str
    description: Optional[str] = None
    file_path: Optional[str] = None
    source_path: Optional[str] = None
    agents: List[str] = field(default_factory=list)


# ============================================================
# Project Models
# ============================================================


@dataclass
class Project:
    """Project item."""

    path: str
    name: str
    last_accessed: Optional[datetime] = None


# ============================================================
# Config Models
# ============================================================


@dataclass
class UserConfig:
    """User configuration."""

    theme: str = "dark"
    language: str = "en"
    font_size: int = 14
    max_history_items: int = 100
    shortcuts: Dict[str, str] = field(default_factory=dict)
    ai_title_enabled: bool = False


# ============================================================
# Unified Server State
# ============================================================


@dataclass
class ServerState:
    """Unified server state containing all data models.

    This is the single source of truth for all server data.
    WebUI reads from this state, and all modifications go through StateManager.
    """

    # Recipe data
    recipes: List[Recipe] = field(default_factory=list)
    community_recipes: List[CommunityRecipe] = field(default_factory=list)

    # Skill data
    skills: List[Skill] = field(default_factory=list)

    # Project data
    projects: List[Project] = field(default_factory=list)

    # Config data
    config: UserConfig = field(default_factory=UserConfig)

    # GitHub status
    gh_status: Dict[str, Any] = field(default_factory=dict)

    # Metadata
    version: int = 0
    last_updated: Optional[datetime] = None
