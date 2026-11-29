"""API route handlers for Frago Web Service.

This package contains FastAPI routers for different API domains:
- system: Server status and info endpoints
- dashboard: Dashboard overview data
- recipes: Recipe listing and execution
- tasks: Task/session management
- config: User configuration
- data_repo: ~/.frago backup status and agent-driven sync
- agent: Agent task execution
- skills: Claude Code skills
- settings: Main config, env vars, GitHub integration
- github_star: Star/unstar the frago repository
- init: Web-based initialization (dependency check, resource install)
- viewer: Content preview file serving
- app_pages: Recipe UIs at /app/<recipe-name>, served from the recipe's own assets/
- guide: Tutorial and FAQ content
- employees: Employee posts (~/.frago/employees/) and the business context a new
  conversation starts with
"""

from frago.server.routes.agent import router as agent_router
from frago.server.routes.app_pages import router as app_pages_router
from frago.server.routes.browser_dashboard import router as browser_dashboard_router
from frago.server.routes.channels import router as channels_router
from frago.server.routes.claude_sessions import router as claude_sessions_router
from frago.server.routes.config import router as config_router
from frago.server.routes.data_repo import router as data_repo_router
from frago.server.routes.decisions import router as decisions_router
from frago.server.routes.employees import router as employees_router
from frago.server.routes.files import router as files_router
from frago.server.routes.github_star import router as github_star_router
from frago.server.routes.guide import router as guide_router
from frago.server.routes.init import router as init_router
from frago.server.routes.pa import router as pa_router
from frago.server.routes.recipes import router as recipes_router
from frago.server.routes.settings import router as settings_router
from frago.server.routes.skills import router as skills_router
from frago.server.routes.system import router as system_router
from frago.server.routes.viewer import router as viewer_router
from frago.server.routes.workbench import router as workbench_router
from frago.server.routes.workspace import router as workspace_router

__all__ = [
    "system_router",
    "recipes_router",
    "agent_router",
    "config_router",
    "data_repo_router",
    "employees_router",
    "skills_router",
    "settings_router",
    "github_star_router",
    "init_router",
    "viewer_router",
    "app_pages_router",
    "files_router",
    "workspace_router",
    "guide_router",
    "pa_router",
    "browser_dashboard_router",
    "channels_router",
    "claude_sessions_router",
    "workbench_router",
    "decisions_router",
]
