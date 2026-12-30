"""Settings API endpoints.

Provides endpoints for main config, environment variables, and GitHub integration.
"""

import asyncio
import logging
import os
import subprocess
from typing import TYPE_CHECKING, Any, Literal

from fastapi import APIRouter, Body, HTTPException, Response
from pydantic import BaseModel, Field

from frago.init import agent_core as _agent_core_mod
from frago.init.agent_core import core_installed
from frago.server.services.gh_install_service import GhInstallService, detect_install_plan
from frago.server.services.github_service import GitHubService
from frago.server.services.main_config_service import MainConfigService
from frago.server.services.recipe_secrets_service import RecipeSecretsService
from frago.server.services.system_service import SystemService
from frago.server.services.update_service import UpdateService
from frago.server.services.version_service import VersionCheckService
from frago.server.state import StateManager

if TYPE_CHECKING:
    from frago.init.profile_manager import APIProfile

logger = logging.getLogger(__name__)
router = APIRouter()


# ============================================================
# Request/Response Models
# ============================================================


class GhRateLimitResponse(BaseModel):
    """How much of GitHub's hourly request budget is left."""
    limit: int
    remaining: int
    used: int
    reset_in_seconds: int
    authenticated: bool


class GhCliStatusResponse(BaseModel):
    """GitHub CLI status response"""
    installed: bool
    authenticated: bool
    version: str | None = None
    username: str | None = None
    # Whether GitHub confirmed the credential just now. False with
    # authenticated=True means a token is stored but github.com could not be
    # reached to check it — a network problem, not a logged-out user.
    verified: bool = False
    verify_error: str | None = None
    # Filled in only when nobody is logged in — that is when the number
    # matters, and it is the one case where 60 requests an hour runs out.
    rate_limit: GhRateLimitResponse | None = None


class GhInstallPlanResponse(BaseModel):
    """How this machine would install gh, decided before anything runs."""
    method: str  # brew | winget | binary
    command: str
    needs_path_hint: bool
    manual_url: str


class GhInstallStartResponse(BaseModel):
    """Acknowledgement that a background install is under way."""
    status: str
    already_running: bool
    method: str | None = None


class GhInstallStatusResponse(BaseModel):
    """Progress of the running (or last) gh install."""
    status: str  # idle | running | success | error
    method: str | None = None
    message: str = ""
    error: str | None = None
    log: list[str] = []
    # Set only for the archive install, whose target sits outside the shell
    # PATH; it is the line the user adds so their own terminal finds gh too.
    path_hint: str | None = None


class GhDeviceLoginResponse(BaseModel):
    """The one-time code GitHub wants typed into github.com/login/device."""
    status: str
    code: str | None = None
    url: str | None = None
    error: str | None = None


class GhDeviceLoginStatusResponse(BaseModel):
    """Whether the device login finished, and who it logged in as."""
    status: str
    completed: bool
    authenticated: bool
    username: str | None = None
    error: str | None = None


class APIEndpointResponse(BaseModel):
    """API endpoint configuration response"""
    type: str
    url: str | None = None
    api_key: str
    default_model: str | None = None
    sonnet_model: str | None = None
    haiku_model: str | None = None


class MainConfigResponse(BaseModel):
    """Main configuration response"""
    working_directory: str
    auth_method: str
    api_endpoint: APIEndpointResponse | None = None
    resources_installed: bool = True
    resources_version: str | None = None
    init_completed: bool = True


class MainConfigUpdateRequest(BaseModel):
    """Main configuration update request"""
    working_directory: str | None = None
    auth_method: str | None = None


class APIEndpointRequest(BaseModel):
    """API endpoint configuration"""
    type: str  # deepseek, aliyun, kimi, minimax, custom
    api_key: str | None = None  # Optional - if not provided, existing key is preserved
    url: str | None = None  # Only for custom type
    default_model: str | None = None  # Override for ANTHROPIC_MODEL
    sonnet_model: str | None = None   # Override for ANTHROPIC_DEFAULT_SONNET_MODEL
    haiku_model: str | None = None    # Override for ANTHROPIC_DEFAULT_HAIKU_MODEL


class AuthUpdateRequest(BaseModel):
    """Authentication update request"""
    auth_method: str  # official or custom
    api_endpoint: APIEndpointRequest | None = None


class ApiResponse(BaseModel):
    """Generic API response"""
    status: str
    message: str | None = None
    error: str | None = None


class RecipeSecretsFieldResponse(BaseModel):
    """Single secret field info"""
    key: str
    type: str
    required: bool = False
    description: str = ""
    has_value: bool = False
    masked_value: str | None = None
    default: Any | None = None


class RecipeSecretsResponse(BaseModel):
    """Recipe secrets response"""
    recipe_name: str
    fields: list[RecipeSecretsFieldResponse]
    is_ref: bool = False
    ref_target: str | None = None


class RecipeSecretsUpdateRequest(BaseModel):
    """Recipe secrets update request"""
    updates: dict[str, Any]


class VSCodeStatusResponse(BaseModel):
    """VSCode installation status response"""
    available: bool  # True only if VSCode installed AND settings.json exists
    vscode_installed: bool = False
    configs: dict[str, dict[str, Any]] = {}


class OpenInVSCodeRequest(BaseModel):
    """Request to open a specific harness configuration file in VSCode."""
    agent_type: str = ""


class VersionInfoResponse(BaseModel):
    """Version information response"""
    current_version: str
    latest_version: str | None = None
    update_available: bool = False
    auto_update_eligible: bool = False
    eligibility_reason: str | None = None
    checked_at: str | None = None
    error: str | None = None


class UpdateStatusResponse(BaseModel):
    """Self-update status response"""
    status: str  # idle, checking, downloading, installing, ready_to_restart, restarting, error
    progress: int = 0
    message: str = ""
    error: str | None = None
    current_version: str | None = None
    target_version: str | None = None
    installed_version: str | None = None
    installed_at: str | None = None
    downloaded_bytes: int = 0
    total_bytes: int = 0
    auto_update_eligible: bool = False
    eligibility_reason: str | None = None
    retry_count: int = 0
    next_retry_at: str | None = None
    silent_failure: bool = False


# ============================================================
# GitHub CLI Endpoints
# ============================================================


@router.get("/settings/gh-cli", response_model=GhCliStatusResponse)
async def check_gh_cli(force: bool = False) -> GhCliStatusResponse:
    """Check GitHub CLI installation and authentication status.

    Refreshes status (with short TTL cache unless ``force=true``).
    """
    import asyncio

    state_manager = StateManager.get_instance()
    await state_manager.refresh_gh_status(broadcast=False, force=force)
    status = state_manager.get_gh_status()

    # Nobody logged in means every GitHub call frago makes runs on the
    # anonymous 60-per-hour budget, shared across this whole IP. Tell the
    # caller how much of it is left instead of leaving them to guess why
    # community recipes went quiet. Off the event loop: it is a network call.
    rate_limit = None
    if not status.get("authenticated", False):
        rate_limit = await asyncio.get_running_loop().run_in_executor(
            None, GitHubService.get_rate_limit
        )

    return GhCliStatusResponse(
        installed=status.get("installed", False),
        authenticated=status.get("authenticated", False),
        version=status.get("version"),
        username=status.get("username"),
        verified=status.get("verified", False),
        verify_error=status.get("verify_error"),
        rate_limit=GhRateLimitResponse(**rate_limit) if rate_limit else None,
    )


@router.post("/settings/gh-cli/login", response_model=ApiResponse)
def gh_auth_login() -> ApiResponse:
    """Initiate GitHub CLI authentication."""
    result = GitHubService.auth_login()

    if result.get("status") == "ok":
        return ApiResponse(status="ok", message=result.get("message", "Authentication initiated"))
    return ApiResponse(status="error", error=result.get("error", "Authentication failed"))


@router.get("/settings/gh-cli/install-plan", response_model=GhInstallPlanResponse)
async def gh_install_plan() -> GhInstallPlanResponse:
    """Report how this machine would install gh, without installing anything.

    The web UI shows the user what is about to happen — which package manager,
    or that frago will download the official release itself — before they
    commit to it.
    """
    import asyncio

    plan = await asyncio.get_running_loop().run_in_executor(None, detect_install_plan)
    return GhInstallPlanResponse(**plan)


@router.post("/settings/gh-cli/install", response_model=GhInstallStartResponse)
def gh_install_start() -> GhInstallStartResponse:
    """Start installing gh in the background.

    Installs run for minutes; holding the request open that long would time
    out in every browser. The caller polls /settings/gh-cli/install/status.
    """
    result = GhInstallService.start()
    return GhInstallStartResponse(
        status=result.get("status", "ok"),
        already_running=result.get("already_running", False),
        method=result.get("method"),
    )


@router.get("/settings/gh-cli/install/status", response_model=GhInstallStatusResponse)
def gh_install_status() -> GhInstallStatusResponse:
    """How the running (or last) gh install is going."""
    return GhInstallStatusResponse(**GhInstallService.get_status())


@router.post("/settings/gh-cli/login/web", response_model=GhDeviceLoginResponse)
async def gh_auth_login_web() -> GhDeviceLoginResponse:
    """Start GitHub's device-code login and hand the code back to the browser.

    Unlike the terminal flow, nothing about this requires the user to be
    sitting at the machine running frago — they read an eight-character code
    off the page and type it into github.com. That matters because the 8093
    page is routinely open on a different device than the server.

    Reading gh's first lines of output can take a few seconds, so it runs off
    the event loop.
    """
    import asyncio

    result = await asyncio.get_running_loop().run_in_executor(
        None, GitHubService.auth_login_web
    )
    return GhDeviceLoginResponse(
        status=result.get("status", "error"),
        code=result.get("code"),
        url=result.get("url"),
        error=result.get("error"),
    )


@router.get("/settings/gh-cli/login/web/status", response_model=GhDeviceLoginStatusResponse)
def gh_auth_login_web_status() -> GhDeviceLoginStatusResponse:
    """Has the user finished the device login yet?"""
    result = GitHubService.check_auth_login_complete()
    return GhDeviceLoginStatusResponse(
        status=result.get("status", "ok"),
        completed=result.get("completed", False),
        authenticated=result.get("authenticated", False),
        username=result.get("username"),
        error=result.get("error"),
    )


@router.post("/settings/gh-cli/login/web/cancel", response_model=ApiResponse)
def gh_auth_login_web_cancel() -> ApiResponse:
    """Abandon a device login the user walked away from.

    Left alone, `gh auth login --web` polls GitHub until the code expires and
    holds a subprocess the whole time.
    """
    GitHubService.cancel_auth_login()
    return ApiResponse(status="ok", message="Login cancelled")


# ============================================================
# Main Config Endpoints
# ============================================================


@router.get("/settings/main-config", response_model=MainConfigResponse)
def get_main_config() -> MainConfigResponse:
    """Get main configuration.

    Other config is read from ~/.frago/config.json via cache.
    Does not touch ~/.claude/settings.json while Claude Code is disabled.
    """
    from frago.ontology.runtime import is_kernel_disabled

    state_manager = StateManager.get_instance()
    config = state_manager.get_config()

    if is_kernel_disabled("claude"):
        return MainConfigResponse(
            working_directory=config.get("working_directory_display", "~/.frago"),
            auth_method=config.get("auth_method", "official"),
            api_endpoint=None,
            resources_installed=config.get("resources_installed", True),
            resources_version=config.get("resources_version"),
            init_completed=config.get("init_completed", True),
        )

    from frago.init.configurator import (
        PRESET_ENDPOINTS,
        get_auth_method_from_settings,
        parse_api_config_from_claude_settings,
    )

    # Get actual auth_method from settings.json (source of truth)
    actual_auth_method = get_auth_method_from_settings()

    # Build api_endpoint response from settings.json
    api_endpoint = None
    api_config = parse_api_config_from_claude_settings()
    if api_config:
        ep_type = api_config.get("type", "custom")

        # Get preset defaults if available
        preset = PRESET_ENDPOINTS.get(ep_type, {})
        default_model = api_config.get("default_model") or preset.get("ANTHROPIC_MODEL")
        sonnet_model = api_config.get("sonnet_model") or preset.get("ANTHROPIC_DEFAULT_SONNET_MODEL")
        haiku_model = api_config.get("haiku_model") or preset.get("ANTHROPIC_DEFAULT_HAIKU_MODEL")

        api_endpoint = APIEndpointResponse(
            type=ep_type,
            url=api_config.get("url"),
            api_key=api_config.get("api_key", ""),  # Already masked
            default_model=default_model,
            sonnet_model=sonnet_model,
            haiku_model=haiku_model,
        )

    return MainConfigResponse(
        working_directory=config.get("working_directory_display", "~/.frago"),
        auth_method=actual_auth_method,
        api_endpoint=api_endpoint,
        resources_installed=config.get("resources_installed", True),
        resources_version=config.get("resources_version"),
        init_completed=config.get("init_completed", True),
    )


@router.put("/settings/main-config", response_model=MainConfigResponse)
async def update_main_config(request: MainConfigUpdateRequest) -> MainConfigResponse:
    """Update main configuration."""
    updates = {}
    if request.working_directory is not None:
        updates["working_directory"] = request.working_directory
    if request.auth_method is not None:
        updates["auth_method"] = request.auth_method

    result = MainConfigService.update_config(updates)

    if result.get("error"):
        raise HTTPException(status_code=400, detail=result["error"])

    # Refresh cache after update
    state_manager = StateManager.get_instance()
    await state_manager.refresh_config(broadcast=True)

    # Get the config field from the result
    config = result.get("config", result)

    return MainConfigResponse(
        working_directory=config.get("working_directory_display", "~/.frago"),
        auth_method=config.get("auth_method", "official"),
    )


@router.post("/settings/update-auth", response_model=ApiResponse)
async def update_auth(request: AuthUpdateRequest) -> ApiResponse:
    """Update authentication method and API endpoint."""
    from frago.ontology.runtime import is_kernel_disabled

    if is_kernel_disabled("claude"):
        return ApiResponse(
            status="error",
            error="Claude Code 当前已临时禁用，请通过「连接与模型」管理活跃底座的连接配置。",
        )
    from frago.init.configurator import load_claude_settings

    try:
        if request.auth_method == "custom":
            if not request.api_endpoint:
                return ApiResponse(status="error", error="API endpoint required for custom auth")

            endpoint = request.api_endpoint

            # Get API key: use provided one, or preserve existing from settings.json
            api_key = endpoint.api_key
            if not api_key:
                existing_settings = load_claude_settings()
                existing_api_key = existing_settings.get("env", {}).get("ANTHROPIC_API_KEY")
                if existing_api_key:
                    api_key = existing_api_key
                else:
                    return ApiResponse(status="error", error="API key required for new custom auth configuration")

            await MainConfigService.apply_custom_auth(
                endpoint_type=endpoint.type,
                api_key=api_key,
                url=endpoint.url,
                default_model=endpoint.default_model,
                sonnet_model=endpoint.sonnet_model,
                haiku_model=endpoint.haiku_model,
            )
        else:  # official
            await MainConfigService.apply_official_auth()

        return ApiResponse(status="ok", message="Authentication updated")

    except Exception as e:
        return ApiResponse(status="error", error=str(e))


# ============================================================
# Recipe Secrets Endpoints
# ============================================================


@router.get("/settings/recipe-secrets/{recipe_name}", response_model=RecipeSecretsResponse)
def get_recipe_secrets(recipe_name: str, profile: str | None = None) -> RecipeSecretsResponse:
    """Get secrets schema and configured status for a recipe (or a multi-bot profile slot).

    Merges recipe.md secrets schema with recipes.local.json values.
    Values are masked — only has_value is returned.
    """
    result = RecipeSecretsService.get_recipe_secrets(recipe_name, profile=profile)

    return RecipeSecretsResponse(
        recipe_name=result["recipe_name"],
        fields=[RecipeSecretsFieldResponse(**f) for f in result["fields"]],
        is_ref=result["is_ref"],
        ref_target=result.get("ref_target"),
    )


@router.put("/settings/recipe-secrets/{recipe_name}", response_model=ApiResponse)
async def update_recipe_secrets(
    recipe_name: str, request: RecipeSecretsUpdateRequest, profile: str | None = None
) -> ApiResponse:
    """Update secrets for a recipe (or profile slot) in recipes.local.json and hot-restart matching stream channels."""
    result = RecipeSecretsService.update_recipe_secrets(
        recipe_name, request.updates, profile=profile
    )

    if result.get("status") == "error":
        raise HTTPException(status_code=400, detail=result.get("error"))

    restarted: list[str] = []
    try:
        from frago.server.services.ingestion.scheduler import get_ingestion_scheduler

        scheduler = get_ingestion_scheduler()
        if scheduler is not None:
            if profile is not None:
                restarted = await scheduler.restart_recipe_streams(
                    recipe_name, secret_profile=profile
                )
            else:
                restarted = await scheduler.restart_recipe_streams(recipe_name)
    except Exception:
        logger.warning("Hot-restart stream channels after secret update failed", exc_info=True)

    msg = "Recipe secrets updated"
    if restarted:
        msg = f"Recipe secrets updated; restarted stream channel(s): {', '.join(restarted)}"
    return ApiResponse(status="ok", message=msg)


@router.delete("/settings/recipe-secrets/{recipe_name}", response_model=ApiResponse)
def delete_recipe_secrets(recipe_name: str, profile: str) -> ApiResponse:
    """Delete a profiled secret slot (e.g. when removing an extra Feishu bot)."""
    result = RecipeSecretsService.delete_recipe_secrets(recipe_name, profile=profile)
    if result.get("status") == "error":
        raise HTTPException(status_code=400, detail=result.get("error"))
    return ApiResponse(status="ok", message="Recipe secret profile deleted")


# ============================================================
# Working Directory Endpoints
# ============================================================


class OpenPathRequest(BaseModel):
    """Request for opening a path"""
    path: str
    reveal: bool = False


@router.post("/settings/open-path", response_model=ApiResponse)
def open_path(request: OpenPathRequest) -> ApiResponse:
    """Open a file or directory in system file manager.

    If reveal=True, opens the parent directory and selects the file.
    """
    try:
        path = os.path.expanduser(request.path)

        if not os.path.exists(path):
            return ApiResponse(status="error", error=f"Path does not exist: {path}")

        SystemService.reveal_or_open(path, request.reveal)

        return ApiResponse(status="ok", message="Path opened")
    except subprocess.CalledProcessError as e:
        return ApiResponse(status="error", error=f"Failed to open path: {e}")
    except Exception as e:
        return ApiResponse(status="error", error=str(e))


# ============================================================
# VSCode Integration Endpoints
# ============================================================


@router.get("/settings/vscode-status", response_model=VSCodeStatusResponse)
def check_vscode() -> VSCodeStatusResponse:
    """Check if VSCode is installed and inspect each active harness CLI's config file."""
    from frago.init.profile_targets import HARNESS_CONFIG_PATHS
    from frago.ontology.runtime import is_kernel_disabled

    vscode_path = SystemService.find_vscode()
    configs: dict[str, dict[str, Any]] = {}
    for agent_type, raw_path in HARNESS_CONFIG_PATHS.items():
        if is_kernel_disabled(agent_type):
            continue
        expanded = os.path.expanduser(raw_path)
        configs[agent_type] = {
            "path": raw_path,
            "exists": os.path.exists(expanded),
        }
    any_exists = any(cfg.get("exists") for cfg in configs.values())

    return VSCodeStatusResponse(
        available=vscode_path is not None and bool(any_exists),
        vscode_installed=vscode_path is not None,
        configs=configs,
    )


@router.post("/settings/open-in-vscode", response_model=ApiResponse)
def open_in_vscode(
    request: OpenInVSCodeRequest | None = Body(default=None),
) -> ApiResponse:
    """Open an active harness CLI's native configuration file in VSCode."""
    from frago.init.profile_targets import HARNESS_CONFIG_PATHS
    from frago.ontology.runtime import is_kernel_disabled

    try:
        agent_type = (request.agent_type if request and request.agent_type else "").strip()
        if not agent_type:
            return ApiResponse(status="error", error="请指定要打开配置的活跃底座（agent_type）")
        if is_kernel_disabled(agent_type):
            return ApiResponse(status="error", error=f"{agent_type} 当前已临时禁用")
        raw_path = HARNESS_CONFIG_PATHS.get(agent_type)
        if not raw_path:
            return ApiResponse(status="error", error=f"Unknown harness: {agent_type}")

        settings_path = os.path.expanduser(raw_path)

        if not os.path.exists(settings_path):
            return ApiResponse(
                status="error",
                error=f"Settings file not found: {raw_path}",
            )

        vscode_path = SystemService.find_vscode()
        if not vscode_path:
            return ApiResponse(status="error", error="VSCode not found")

        # Use Popen to avoid blocking the server
        SystemService.open_in_vscode(vscode_path, settings_path)

        return ApiResponse(status="ok", message=f"Opened {raw_path} in VSCode")
    except Exception as e:
        return ApiResponse(status="error", error=str(e))


# ============================================================
# Official Resource Sync Endpoints
# ============================================================


class OfficialSyncStatusResponse(BaseModel):
    """Official resource sync status response"""
    enabled: bool
    last_sync: str | None = None
    last_commit: str | None = None
    repo: str
    branch: str


class OfficialSyncResultResponse(BaseModel):
    """Official resource sync result response"""
    status: str  # "ok", "running", "idle", "error", "partial"
    started_at: str | None = None
    completed_at: str | None = None
    commit: str | None = None
    commands: dict | None = None
    skills: dict | None = None
    error: str | None = None
    message: str | None = None


class OfficialSyncEnableRequest(BaseModel):
    """Request to enable/disable official resource sync"""
    enabled: bool


@router.get("/settings/official-resource-sync/status", response_model=OfficialSyncStatusResponse)
def get_official_sync_status() -> OfficialSyncStatusResponse:
    """Get official resource sync configuration and status."""
    from frago.server.services.official_resource_sync_service import OfficialResourceSyncService

    status = OfficialResourceSyncService.get_sync_status()

    return OfficialSyncStatusResponse(
        enabled=status.get("enabled", False),
        last_sync=status.get("last_sync"),
        last_commit=status.get("last_commit"),
        repo=status.get("repo", ""),
        branch=status.get("branch", "main"),
    )


@router.post("/settings/official-resource-sync/run", response_model=OfficialSyncResultResponse)
def run_official_sync() -> OfficialSyncResultResponse:
    """Start official resource sync from GitHub.

    Initiates sync in background and returns immediately.
    Use GET /settings/official-resource-sync/result to poll for completion.
    """
    from frago.server.services.official_resource_sync_service import OfficialResourceSyncService

    result = OfficialResourceSyncService.start_sync()

    return OfficialSyncResultResponse(
        status=result.get("status", "error"),
        message=result.get("message"),
        error=result.get("error"),
    )


@router.get("/settings/official-resource-sync/result", response_model=OfficialSyncResultResponse)
async def get_official_sync_result() -> OfficialSyncResultResponse:
    """Get the result of the current or last official sync operation.

    Returns "running" if sync is in progress, or the final result.
    """
    from frago.server.services.official_resource_sync_service import OfficialResourceSyncService

    result = OfficialResourceSyncService.get_sync_result()

    # Refresh cache after successful sync
    if result.get("status") == "ok":
        state_manager = StateManager.get_instance()
        await state_manager.refresh_skills(broadcast=True)

    return OfficialSyncResultResponse(
        status=result.get("status", "idle"),
        started_at=result.get("started_at"),
        completed_at=result.get("completed_at"),
        commit=result.get("commit"),
        commands=result.get("commands"),
        skills=result.get("skills"),
        error=result.get("error"),
    )


@router.put("/settings/official-resource-sync/enable", response_model=ApiResponse)
def set_official_sync_enabled(request: OfficialSyncEnableRequest) -> ApiResponse:
    """Enable or disable auto-sync on startup."""
    from frago.server.services.official_resource_sync_service import OfficialResourceSyncService

    result = OfficialResourceSyncService.set_sync_enabled(request.enabled)

    if result.get("status") == "ok":
        return ApiResponse(
            status="ok",
            message=f"Official resource sync {'enabled' if request.enabled else 'disabled'}",
        )
    return ApiResponse(status="error", error=result.get("error", "Failed to update setting"))


# ============================================================
# Prompting Capability Endpoints (static rules + LightAgent)
# ============================================================


class StaticRulesResponse(BaseModel):
    """Static routing rules layer status.

    ``count`` is None when the rule set could not be counted; the UI then says
    "in effect" without a number rather than showing a fabricated one.
    """
    available: bool = True
    count: int | None = None


class LightAgentResponse(BaseModel):
    """LightAgent layer status.

    ``status`` is one of ``enabled`` / ``disabled`` / ``not_configured`` /
    ``no_key`` — see HookReviewService for how the four are told apart.
    """
    status: str
    profile_name: str | None = None
    model: str | None = None
    detail: str | None = None


class HookReviewStatusResponse(BaseModel):
    """Both prompting layers, plus the LightAgent switch."""
    enabled: bool
    env_off: bool = False
    static_rules: StaticRulesResponse
    lightagent: LightAgentResponse


class HookReviewEnableRequest(BaseModel):
    """Flip the LightAgent switch."""
    enabled: bool


@router.get("/settings/hook-review", response_model=HookReviewStatusResponse)
def get_hook_review_status() -> HookReviewStatusResponse:
    """Status of frago's two prompting layers.

    Read-only. The switch itself lives in ~/.frago/config.json -> hook_review.
    """
    from frago.server.services.hook_review_service import HookReviewService

    return HookReviewStatusResponse(**HookReviewService.get_status())


@router.put("/settings/hook-review", response_model=HookReviewStatusResponse)
async def set_hook_review_enabled(
    request: HookReviewEnableRequest,
) -> HookReviewStatusResponse:
    """Turn the LightAgent layer on or off.

    Persists to ~/.frago/config.json so the engine picks it up on the next hook
    event — no environment variable, no restart. Returns the recomputed status
    so the caller never has to guess what the flip resolved to.
    """
    from frago.server.services.hook_review_service import HookReviewService

    try:
        status = HookReviewService.set_enabled(request.enabled)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e)) from e

    # config.json changed under the server's cache; refresh so every other
    # reader sees the same file the engine will read.
    state_manager = StateManager.get_instance()
    await state_manager.refresh_config(broadcast=True)

    return HookReviewStatusResponse(**status)


# ============================================================
# Decision Model Configuration Endpoints
# ============================================================


class DecisionModelSettingsResponse(BaseModel):
    """Persisted decision model settings with masked API key."""
    configured: bool
    enabled: bool
    wire: str
    url: str | None = None
    model: str
    has_api_key: bool = False
    api_key_masked: str = ""
    temperature: float | None = None


class DecisionModelUpdateRequest(BaseModel):
    """Update decision model configuration."""
    enabled: bool = True
    wire: str = "decisions"
    url: str | None = None
    model: str = ""
    api_key: str | None = None
    clear_api_key: bool = False
    temperature: float | None = None


@router.get("/settings/decision-model", response_model=DecisionModelSettingsResponse)
def get_decision_model_settings() -> DecisionModelSettingsResponse:
    """Get decision model settings and quick presets."""
    from frago.server.services.decision_model_service import DecisionModelService

    return DecisionModelSettingsResponse(**DecisionModelService.get_settings())


@router.put("/settings/decision-model", response_model=DecisionModelSettingsResponse)
async def update_decision_model_settings(
    request: DecisionModelUpdateRequest,
) -> DecisionModelSettingsResponse:
    """Update decision model settings in ~/.frago/config.json."""
    from frago.server.services.decision_model_service import DecisionModelService

    try:
        data = DecisionModelService.update_settings(
            enabled=request.enabled,
            wire=request.wire,
            url=request.url,
            model=request.model,
            api_key=request.api_key,
            clear_api_key=request.clear_api_key,
            temperature=request.temperature,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e)) from e

    state_manager = StateManager.get_instance()
    await state_manager.refresh_config(broadcast=True)

    return DecisionModelSettingsResponse(**data)


@router.delete("/settings/decision-model", response_model=DecisionModelSettingsResponse)
async def reset_decision_model_settings() -> DecisionModelSettingsResponse:
    """Clear decision model configuration."""
    from frago.server.services.decision_model_service import DecisionModelService

    try:
        data = DecisionModelService.reset_settings()
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e)) from e

    state_manager = StateManager.get_instance()
    await state_manager.refresh_config(broadcast=True)

    return DecisionModelSettingsResponse(**data)


# ============================================================
# Version Check Endpoints
# ============================================================


@router.get("/settings/version", response_model=VersionInfoResponse)
async def get_version_info() -> VersionInfoResponse:
    """Get current and latest version information.

    Returns cached version data from VersionCheckService.
    The service checks PyPI every hour in background.
    """
    service = VersionCheckService.get_instance()
    info = await service.get_version_info()

    return VersionInfoResponse(
        current_version=info.get("current_version", "0.0.0"),
        latest_version=info.get("latest_version"),
        update_available=info.get("update_available", False),
        auto_update_eligible=info.get("auto_update_eligible", False),
        eligibility_reason=info.get("eligibility_reason"),
        checked_at=info.get("checked_at"),
        error=info.get("error"),
    )


# ============================================================
# Self-Update Endpoints
# ============================================================


@router.post("/settings/self-update", response_model=UpdateStatusResponse)
async def start_self_update() -> UpdateStatusResponse:
    """Start self-update process.

    Downloads wheel with real progress and installs via uv, stopping at
    ``ready_to_restart`` for explicit user confirmation.
    Progress is broadcast via WebSocket (data_update_status).
    """
    service = UpdateService.get_instance()
    result = await service.start_update(auto=False)

    if result.get("status") == "error":
        raise HTTPException(status_code=400, detail=result.get("error"))

    return UpdateStatusResponse(**service.get_status())


@router.get("/settings/self-update/status", response_model=UpdateStatusResponse)
def get_update_status() -> UpdateStatusResponse:
    """Get current self-update status.

    Returns the current status of any ongoing or completed update operation.
    """
    service = UpdateService.get_instance()
    return UpdateStatusResponse(**service.get_status())


# ============================================================
# API Profile Management Endpoints
# ============================================================


class EndpointPresetResponse(BaseModel):
    """One built-in endpoint the UI can offer, with the models it defaults to."""
    id: str
    display_name: str
    base_url: str
    default_model: str
    sonnet_model: str
    haiku_model: str
    # The vendor's OpenAI Responses door (for codex), when frago knows one.
    responses_url: str | None = None
    # Empty means the same model names as the Anthropic door.
    responses_models: list[str] = []


class EndpointPresetListResponse(BaseModel):
    """All built-in endpoints. 'custom' is not in here — it is not a preset."""
    presets: list[EndpointPresetResponse]


@router.get("/settings/endpoint-presets", response_model=EndpointPresetListResponse)
def get_endpoint_presets() -> EndpointPresetListResponse:
    """The built-in endpoint table that profile forms are built from.

    Read-only, and the reason the UI no longer carries its own copy.
    """
    from frago.init.configurator import list_endpoint_presets

    return EndpointPresetListResponse(
        presets=[EndpointPresetResponse(**preset) for preset in list_endpoint_presets()]
    )


class ChannelResponse(BaseModel):
    """One protocol door of a connection, as it will actually be used."""
    protocol: str
    url: str | None = None
    models: list[str] = []
    # "profile" — saved on this connection; "preset" — filled in from the vendor
    # table because nothing is saved. The form shows a preset one as a default,
    # not as something the person typed.
    source: str = "profile"


class ChannelRequest(BaseModel):
    """A door other than Anthropic, as the form sends it."""
    protocol: str
    url: str | None = None
    models: list[str] = []


class ProfileResponse(BaseModel):
    """Single connection (API key is always masked)"""
    id: str
    name: str
    # endpoint / official / vendor_cli — what supplies the credential. The form
    # and the card both branch on it: a vendor CLI has no endpoint or key to
    # show, and printing blank ones reads as a half-filled profile.
    kind: str = "endpoint"
    endpoint_type: str
    api_key_masked: str
    url: str | None = None
    # vendor_cli only: which core this connection runs.
    agent_type: str | None = None
    default_model: str | None = None
    sonnet_model: str | None = None
    haiku_model: str | None = None
    # The model's context window in tokens; None means "let each CLI decide".
    context_window: int | None = None
    # Antigravity CLI (agy 1.4.12) fixed context window tier ("256K" / "512K" / "900K").
    agy_context_window: str | None = None
    # Every door this connection opens, Anthropic first. Empty for the kinds
    # that carry no endpoint.
    channels: list[ChannelResponse] = []
    is_active: bool = False
    created_at: str
    updated_at: str


class ProfileListResponse(BaseModel):
    """Profile list response"""
    profiles: list[ProfileResponse]
    active_profile_id: str | None = None
    # The agent CLIs the active profile was written into. Empty when nothing is
    # active — the card that shows "active" needs to be able to say where.
    active_targets: list[str] = []
    # What the worker role is bound to. None means the plain subscription.
    worker_profile_id: str | None = None
    # What the desktop speech recognition (ASR) role is explicitly bound to.
    asr_profile_id: str | None = None


class ActivationTargetResponse(BaseModel):
    """One agent CLI's standing as a place to activate a profile."""
    agent_type: str
    display_name: str
    supported: bool
    installed: bool
    selectable: bool
    path: str | None = None
    # Why this CLI can never take a frago profile. Shown next to the disabled
    # checkbox: a missing option reads as a bug, an explained one does not.
    unsupported_reason: str | None = None
    # Which of a profile's channels this CLI uses ("anthropic" / "responses").
    # A profile without that channel cannot be activated here.
    protocol: str = "anthropic"


class ActivationTargetListResponse(BaseModel):
    """Every known agent CLI, offerable or not, in display order."""
    targets: list[ActivationTargetResponse]
    # What gets used when the caller names no targets.
    default_targets: list[str] = []


class ActivateProfileRequest(BaseModel):
    """Which agent CLIs to activate this profile on.

    Omitted entirely means the historical behavior — Claude Code only — so an
    older client that posts no body keeps working unchanged.
    """
    targets: list[str] | None = None


class TestProfileRequest(BaseModel):
    """Read-only probe request for testing an AI provider before saving."""
    endpoint_type: str = "deepseek"
    api_key: str = ""
    url: str | None = None
    default_model: str | None = None
    auth: str | None = None


class TestProfileResponse(BaseModel):
    """Structured diagnostic result of a read-only model connectivity probe."""
    ok: bool
    error_code: str | None = None
    message_zh: str = ""
    message_en: str = ""
    detail: str | None = None
    latency_ms: int | None = None
    resolved_url: str | None = None
    resolved_model: str | None = None


class CreateProfileRequest(BaseModel):
    """Create profile request"""
    name: str
    # Defaulted so that a client written before kinds existed still creates the
    # endpoint profiles it always did.
    kind: str = "endpoint"
    endpoint_type: str
    # Empty for a vendor CLI connection: its credential is that CLI's own login.
    api_key: str = ""
    url: str | None = None
    agent_type: str | None = None
    default_model: str | None = None
    sonnet_model: str | None = None
    haiku_model: str | None = None
    # The model's context window in tokens; omitted or null means "let each
    # CLI decide", which is what every profile saved before this field gets.
    context_window: int | None = None
    # Antigravity CLI (agy 1.4.12) fixed context window tier ("256K" / "512K" / "900K").
    agy_context_window: str | None = None
    channels: list[ChannelRequest] = []


class UpdateProfileRequest(BaseModel):
    """Update profile request"""
    name: str | None = None
    kind: str | None = None
    endpoint_type: str | None = None
    api_key: str | None = None  # None = keep existing
    url: str | None = None
    agent_type: str | None = None
    default_model: str | None = None
    sonnet_model: str | None = None
    haiku_model: str | None = None
    # Sent as null to clear the window; omitted keeps what is saved.
    context_window: int | None = None
    agy_context_window: str | None = None
    # Omitted = keep the saved channels; [] = drop them all.
    channels: list[ChannelRequest] | None = None


def _channels_from_request(channels: list[ChannelRequest]) -> list[dict]:
    """Blank addresses to None and blank model names out, the way the other fields are."""
    return [
        {
            "protocol": c.protocol,
            "url": _blank_to_none(c.url),
            "models": [m.strip() for m in c.models if m and m.strip()],
        }
        for c in channels
    ]


class SaveCurrentAsProfileRequest(BaseModel):
    """Save current config as profile request"""
    name: str


def _blank_to_none(value: str | None) -> str | None:
    """Treat a whitespace-only field as absent.

    Optional profile fields are either a real value or nothing; a form that
    submits "" for an untouched input should not create a model override named
    the empty string.
    """
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def _profile_to_response(
    profile: "APIProfile", active_id: str | None
) -> ProfileResponse:
    """Convert APIProfile to ProfileResponse with masked API key."""
    from frago.init.configurator import _mask_api_key
    from frago.init.profile_manager import profile_channels

    saved = {c.protocol for c in profile.channels}
    channels = [
        ChannelResponse(
            protocol=c.protocol,
            url=c.url,
            models=list(c.models),
            source="profile" if c.protocol == "anthropic" or c.protocol in saved else "preset",
        )
        for c in profile_channels(profile)
    ]
    return ProfileResponse(
        id=profile.id,
        name=profile.name,
        kind=profile.kind,
        endpoint_type=profile.endpoint_type,
        agent_type=profile.agent_type,
        api_key_masked=_mask_api_key(profile.api_key),
        url=profile.url,
        default_model=profile.default_model,
        sonnet_model=profile.sonnet_model,
        haiku_model=profile.haiku_model,
        context_window=profile.context_window,
        agy_context_window=profile.agy_context_window,
        channels=channels,
        is_active=profile.id == active_id,
        created_at=profile.created_at.isoformat() if hasattr(profile.created_at, 'isoformat') else str(profile.created_at),
        updated_at=profile.updated_at.isoformat() if hasattr(profile.updated_at, 'isoformat') else str(profile.updated_at),
    )


@router.get("/settings/profiles", response_model=ProfileListResponse)
def get_profiles() -> ProfileListResponse:
    """Get all saved API profiles with masked API keys."""
    from frago.init.profile_manager import load_profiles

    store = load_profiles()
    profiles = [
        _profile_to_response(p, store.active_profile_id)
        for p in store.profiles
    ]

    return ProfileListResponse(
        profiles=profiles,
        active_profile_id=store.active_profile_id,
        active_targets=list(store.active_targets),
        worker_profile_id=store.worker_profile_id,
        asr_profile_id=store.asr_profile_id,
    )


@router.post("/settings/profiles/test", response_model=TestProfileResponse)
async def test_profile_endpoint(request: TestProfileRequest) -> TestProfileResponse:
    """Strictly read-only connectivity probe for a candidate AI provider configuration.

    Never writes profiles.json, gui_config.json, or config.json.
    """
    from frago.server.services.profile_test_service import test_profile_connection

    result = await test_profile_connection(
        endpoint_type=request.endpoint_type,
        api_key=request.api_key,
        url=_blank_to_none(request.url),
        default_model=_blank_to_none(request.default_model),
        auth=_blank_to_none(request.auth),
    )
    return TestProfileResponse(**result)


@router.post("/settings/profiles", response_model=ApiResponse)
def create_profile(request: CreateProfileRequest) -> ApiResponse:
    """Create a new API profile."""
    from frago.init.profile_manager import APIProfile, add_profile

    try:
        raw_agy_window = _blank_to_none(request.agy_context_window)
        profile = APIProfile(
            name=request.name,
            kind=request.kind,
            endpoint_type=request.endpoint_type,
            api_key=request.api_key,
            agent_type=_blank_to_none(request.agent_type),
            url=_blank_to_none(request.url),
            default_model=_blank_to_none(request.default_model),
            sonnet_model=_blank_to_none(request.sonnet_model),
            haiku_model=_blank_to_none(request.haiku_model),
            context_window=request.context_window,
            agy_context_window=raw_agy_window.upper() if raw_agy_window else None,
            channels=_channels_from_request(request.channels),
        )
        add_profile(profile)
        return ApiResponse(status="ok", message=f"Profile '{request.name}' created")
    except Exception as e:
        return ApiResponse(status="error", error=str(e))


@router.put("/settings/profiles/{profile_id}", response_model=ApiResponse)
def update_profile_endpoint(profile_id: str, request: UpdateProfileRequest) -> ApiResponse:
    """Update an existing API profile.

    Only the fields the caller actually sent are touched, and an empty string
    means "clear this one". The previous rule — drop everything that is None —
    made emptying a field impossible: a user who deleted the model override in
    the form saw it saved and reappear, because the blank never reached here
    and the stale value was never overwritten. The one field that keeps its
    "empty means unchanged" meaning is api_key, which the form never prefills.
    """
    from frago.init.profile_manager import update_profile

    try:
        sent = request.model_dump(exclude_unset=True)
        channels = sent.pop("channels", None)
        updates = {
            # api_key keeps "blank means unchanged"; context_window is an
            # integer and needs no string trimming, and null is a real value
            # here — it clears the window.
            key: value
            if key in ("api_key", "context_window")
            else (
                (_blank_to_none(value) or "").upper() or None
                if key == "agy_context_window"
                else _blank_to_none(value)
            )
            for key, value in sent.items()
        }
        if channels is not None:
            updates["channels"] = _channels_from_request(request.channels or [])
        update_profile(profile_id, updates)
        return ApiResponse(status="ok", message="Profile updated")
    except ValueError as e:
        if "not found" in str(e).lower():
            raise HTTPException(status_code=404, detail=str(e)) from e
        return ApiResponse(status="error", error=str(e))
    except Exception as e:
        return ApiResponse(status="error", error=str(e))


@router.delete("/settings/profiles/{profile_id}", response_model=ApiResponse)
def delete_profile_endpoint(profile_id: str) -> ApiResponse:
    """Delete an API profile. If active, configuration is preserved."""
    from frago.init.profile_manager import delete_profile

    try:
        delete_profile(profile_id)
        from frago.server.services.workbench_agents import invalidate_agents_cache

        invalidate_agents_cache()
        return ApiResponse(status="ok", message="Profile deleted")
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except Exception as e:
        return ApiResponse(status="error", error=str(e))


@router.get(
    "/settings/profiles/targets", response_model=ActivationTargetListResponse
)
def get_activation_targets() -> ActivationTargetListResponse:
    """The agent CLIs a profile can be activated on, and why the others can't."""
    from frago.init.profile_targets import DEFAULT_TARGETS, list_targets

    return ActivationTargetListResponse(
        targets=[
            ActivationTargetResponse(
                agent_type=status.agent_type,
                display_name=status.display_name,
                supported=status.supported,
                installed=status.installed,
                selectable=status.selectable,
                path=status.path,
                unsupported_reason=status.unsupported_reason,
                protocol=status.protocol,
            )
            for status in list_targets()
        ],
        default_targets=list(DEFAULT_TARGETS),
    )


@router.post("/settings/profiles/{profile_id}/activate", response_model=ApiResponse)
async def activate_profile_endpoint(
    profile_id: str, request: ActivateProfileRequest | None = None
) -> ApiResponse:
    """Activate a profile on the chosen agent CLIs (Claude Code if none named)."""
    from frago.init.profile_manager import activate_profile

    try:
        activated = activate_profile(profile_id, request.targets if request else None)

        # Refresh cache after activation
        state_manager = StateManager.get_instance()
        await state_manager.refresh_config(broadcast=True)

        return ApiResponse(
            status="ok", message=f"Profile activated on: {', '.join(activated)}"
        )
    except ValueError as e:
        # "Profile not found" is the only 404 here; a refused target is the
        # request being wrong about this machine, not a missing resource, and
        # its message is written to be shown to the person as-is.
        if "not found" in str(e).lower():
            raise HTTPException(status_code=404, detail=str(e)) from e
        return ApiResponse(status="error", error=str(e))
    except Exception as e:
        return ApiResponse(status="error", error=str(e))


@router.post("/settings/profiles/deactivate", response_model=ApiResponse)
async def deactivate_profile_endpoint() -> ApiResponse:
    """Deactivate current profile: switch back to official auth."""
    from frago.init.profile_manager import deactivate_profile

    try:
        deactivate_profile()

        # Refresh cache after deactivation
        state_manager = StateManager.get_instance()
        await state_manager.refresh_config(broadcast=True)

        return ApiResponse(status="ok", message="Switched to official authentication")
    except Exception as e:
        return ApiResponse(status="error", error=str(e))


# ============================================================
# Role bindings — which connection main and worker each run on
# ============================================================


class VendorCoreResponse(BaseModel):
    """An agent CLI that runs on its own account rather than on a frago key.

    These are the cores a vendor_cli connection can name. They are exactly the
    ones frago cannot hand a key to, which is why they show up here instead of
    in the activation target list.
    """
    agent_type: str
    display_name: str
    installed: bool
    path: str | None = None
    # Model names this CLI's own service offers. Candidates for the form, not a
    # whitelist — a name typed by hand is passed through unchanged.
    known_models: list[str] = []
    # Why it takes no frago profile, in the driver's own words.
    reason: str | None = None


class RoleBindingResponse(BaseModel):
    """One role and the connection it currently runs on."""
    role: str
    # None means nothing is bound: the plain subscription for main and worker,
    # the fallback for the light agent, not running for the observer.
    profile_id: str | None = None
    # None only for an unbound observer — there is nothing it runs on.
    connection: ProfileResponse | None = None
    # main only: the agent CLIs this connection was written into.
    targets: list[str] = []


class HarnessBindingResponse(BaseModel):
    """Per-harness daily-session (main) and background worker binding state."""
    agent_type: str
    display_name: str
    protocol: str
    protocol_label: str
    config_path: str
    installed: bool
    main_profile_id: str = "official"
    worker_profile_id: str = "follow"
    supports_native_login: bool = False
    main_native_model: str | None = None
    worker_native_model: str | None = None
    detected_native_model: str | None = None
    # The window the kernel will actually read for this harness's daily sessions,
    # resolved the same way the kernel resolves its connection — bound, else the
    # fallback the row's label names. None means that connection declares no
    # window, which for the built-in kernel means it falls back to the model name
    # and compacts at a line a real session may never reach. That is the fact the
    # person needs on this page, and it was not visible anywhere before.
    context_window: int | None = None
    # Lightweight read-only subscription summary projected from disk snapshot (<20ms, zero subprocesses).
    subscription: dict[str, Any] | None = None


class HarnessNativeModelOption(BaseModel):
    """Single model candidate available under a harness's native login."""
    id: str
    label: str


class HarnessModelsResponse(BaseModel):
    """Available native-login models for one harness CLI."""
    agent_type: str
    models: list[HarnessNativeModelOption] = []
    source: Literal["live", "cache", "fallback"] = "fallback"


class ConnectionsResponse(BaseModel):
    """Everything the two role pickers need, in one round trip."""
    connections: list[ProfileResponse]
    bindings: list[RoleBindingResponse]
    vendor_cores: list[VendorCoreResponse]
    harnesses: list[HarnessBindingResponse] = []
    disabled_harnesses: list[str] = []
    proxy_advisory: dict[str, Any] | None = None


class BindRoleRequest(BaseModel):
    """Point a role at a connection. ``official`` is the built-in subscription."""
    profile_id: str
    # main only: which agent CLIs to write it into. Omitted keeps frago's
    # historical default (Claude Code).
    targets: list[str] | None = None


class BindHarnessRequest(BaseModel):
    """Point one harness CLI's ``main`` or ``worker`` slot at a connection."""
    role: Literal["main", "worker"]
    profile_id: str
    native_model: str | None = None
    update_native_model: bool = False


def _vendor_cores() -> list[VendorCoreResponse]:
    """The cores that come with their own account.

    Derived from the driver registry rather than a list kept here: a CLI that
    takes no frago profile is exactly a CLI whose credential is its own, and
    that fact already lives next to its other quirks. A second list here would
    fall behind the first time someone adds a driver.
    """
    from frago.agent_driver.driver import registered_drivers

    cores: list[VendorCoreResponse] = []
    for agent_type, driver in sorted(registered_drivers().items()):
        if getattr(driver, "supports_profile_apply", driver.profile_apply is not None):
            continue
        path = driver.locate() if driver.locate else None
        cores.append(
            VendorCoreResponse(
                agent_type=agent_type,
                display_name=driver.display_name or agent_type,
                installed=path is not None,
                path=path,
                known_models=list(driver.known_models),
                reason=driver.profile_unsupported_reason,
            )
        )
    return cores


@router.get("/settings/connections", response_model=ConnectionsResponse)
def get_connections() -> ConnectionsResponse:
    """Every connection a role can be bound to, plus what each role is on now.

    The subscription leads the list and is not a saved row — see
    ``profile_manager.official_connection`` for why it is built each time.
    """
    from frago.init.profile_manager import (
        MAIN_ROLE,
        WORKER_ROLE,
        get_harness_main_binding,
        get_harness_native_model,
        get_harness_worker_binding,
        get_role_bindings,
        list_connections,
        load_profiles,
    )
    from frago.init.profile_targets import (
        DISPLAY_NAMES,
        HARNESS_CONFIG_PATHS,
        HARNESS_PROTOCOLS,
        active_harness_targets,
        read_native_model,
        target_status,
    )
    from frago.ontology.projectors import supports_native_login

    store = load_profiles()
    connections = [
        _profile_to_response(c, store.active_profile_id) for c in list_connections()
    ]

    bindings = [
        RoleBindingResponse(
            role=entry["role"],
            profile_id=entry["profile_id"],
            connection=(
                _profile_to_response(view, store.active_profile_id)
                if (view := entry["connection"]) is not None
                else None
            ),
            targets=entry["targets"],
        )
        for entry in get_role_bindings()
    ]

    from frago.init.agent_core import kernel_installed
    from frago.ranking import get_harness_subscription_status_map, load_latest_snapshot

    ranking_snap = load_latest_snapshot()
    sub_by_agent = get_harness_subscription_status_map(ranking_snap)

    harnesses: list[HarnessBindingResponse] = []
    by_id = {p.id: p for p in store.profiles}
    for agent_type in active_harness_targets():
        proto, proto_label = HARNESS_PROTOCOLS.get(agent_type, ("anthropic", "Anthropic"))
        try:
            if agent_type == "coreagent":
                installed = kernel_installed()
            else:
                installed = target_status(agent_type).installed
        except Exception:
            installed = False
        main_binding = get_harness_main_binding(store, agent_type)
        native_supported = supports_native_login(agent_type)
        sub_raw = sub_by_agent.get(agent_type)
        sub_summary: dict[str, Any] | None = None
        if sub_raw is not None:
            sub_summary = {
                "subscription_status": sub_raw.get("subscription_status"),
                "has_official_subscription": bool(sub_raw.get("has_official_subscription")),
                "binding_mode": sub_raw.get("binding_mode"),
                "probed_at": sub_raw.get("probed_at"),
                "official_models_count": int(sub_raw.get("official_models_count") or 0),
                "free_tier_models_count": int(sub_raw.get("free_tier_models_count") or 0),
                "account_summary": sub_raw.get("account_summary"),
                "quota_groups": sub_raw.get("quota_groups") or [],
                "diagnostic_note": sub_raw.get("diagnostic_note"),
            }
        harnesses.append(
            HarnessBindingResponse(
                agent_type=agent_type,
                display_name=DISPLAY_NAMES.get(agent_type, agent_type),
                protocol=proto,
                protocol_label=proto_label,
                config_path=HARNESS_CONFIG_PATHS.get(agent_type, ""),
                installed=installed,
                main_profile_id=main_binding,
                worker_profile_id=get_harness_worker_binding(store, agent_type),
                supports_native_login=native_supported,
                main_native_model=(
                    get_harness_native_model(store, agent_type, MAIN_ROLE)
                    if native_supported
                    else None
                ),
                worker_native_model=(
                    get_harness_native_model(store, agent_type, WORKER_ROLE)
                    if native_supported
                    else None
                ),
                detected_native_model=(
                    read_native_model(agent_type) if native_supported else None
                ),
                # Read straight off the connection the row already names, so the
                # page cannot say one thing while the kernel reads another.
                context_window=(
                    by_id[main_binding].context_window if main_binding in by_id else None
                ),
                subscription=sub_summary,
            )
        )

    from frago.ontology.runtime import DISABLED_AGENT_KERNELS
    from frago.server.services.proxy_advisory_service import get_proxy_advisory

    return ConnectionsResponse(
        connections=connections,
        bindings=bindings,
        vendor_cores=_vendor_cores(),
        harnesses=harnesses,
        disabled_harnesses=sorted(DISABLED_AGENT_KERNELS),
        proxy_advisory=get_proxy_advisory(),
    )


@router.get(
    "/settings/connections/harnesses/{agent_type}/models",
    response_model=HarnessModelsResponse,
)
async def get_harness_models_endpoint(
    agent_type: str, refresh: bool = False
) -> HarnessModelsResponse:
    """List available native-login models for a harness CLI (offloaded via to_thread)."""
    import asyncio

    from frago.init.profile_targets import active_harness_targets, list_native_models_with_source
    from frago.ontology.runtime import is_kernel_disabled

    active_targets = active_harness_targets()
    if is_kernel_disabled(agent_type) or agent_type not in active_targets:
        raise HTTPException(
            status_code=404,
            detail=f"Unknown or disabled harness '{agent_type}' (expected one of: {', '.join(active_targets)})",
        )
    items, source = await asyncio.to_thread(
        list_native_models_with_source, agent_type, force_refresh=refresh
    )
    return HarnessModelsResponse(
        agent_type=agent_type,
        models=[
            HarnessNativeModelOption(id=it["id"], label=it["label"])
            for it in items
            if it.get("id")
        ],
        source=source if source in ("live", "cache", "fallback") else "fallback",
    )


@router.put("/settings/connections/harnesses/{agent_type}", response_model=ApiResponse)
async def bind_harness_endpoint(
    agent_type: str, request: BindHarnessRequest
) -> ApiResponse:
    """Bind a specific harness CLI's daily session (main) or worker slot independently."""
    from frago.init.profile_manager import MAIN_ROLE, bind_harness

    try:
        if request.update_native_model:
            bound = bind_harness(
                agent_type,
                request.role,
                request.profile_id,
                native_model=request.native_model,
            )
        else:
            bound = bind_harness(agent_type, request.role, request.profile_id)
    except ValueError as e:
        if "not found" in str(e).lower():
            raise HTTPException(status_code=404, detail=str(e)) from e
        return ApiResponse(status="error", error=str(e))
    except Exception as e:
        return ApiResponse(status="error", error=str(e))

    if request.role == MAIN_ROLE:
        state_manager = StateManager.get_instance()
        await state_manager.refresh_config(broadcast=True)

    target_label = bound.name if bound is not None else request.profile_id
    if request.update_native_model and request.native_model:
        target_label = f"{target_label} ({request.native_model.strip()})"
    return ApiResponse(
        status="ok",
        message=f"{agent_type}.{request.role} → {target_label}",
    )


@router.put("/settings/connections/bindings/{role}", response_model=ApiResponse)
async def bind_role_endpoint(role: str, request: BindRoleRequest) -> ApiResponse:
    """Point one role at one connection.

    Binding main writes the connection into the agent CLIs' own configuration
    and so has to refresh the cached config the status card reads; binding
    worker writes nothing anywhere and changes nothing about the running
    process, so there is nothing to refresh.
    """
    from frago.init.profile_manager import MAIN_ROLE, bind_role

    try:
        bound = bind_role(role, request.profile_id, request.targets)
    except ValueError as e:
        if "not found" in str(e).lower():
            raise HTTPException(status_code=404, detail=str(e)) from e
        # A refused binding (a vendor CLI on main, an unknown role) is the
        # request being wrong, and its message is written to be shown as-is.
        return ApiResponse(status="error", error=str(e))
    except Exception as e:
        return ApiResponse(status="error", error=str(e))

    if role == MAIN_ROLE:
        state_manager = StateManager.get_instance()
        await state_manager.refresh_config(broadcast=True)

    return ApiResponse(status="ok", message=f"{role} → {bound.name if bound else 'unbound'}")


@router.post("/settings/profiles/from-current", response_model=ApiResponse)
@router.post("/settings/profiles/import-current", response_model=ApiResponse)
def save_current_as_profile(request: SaveCurrentAsProfileRequest) -> ApiResponse:
    """Save current ~/.claude/settings.json configuration as a new profile."""
    from frago.ontology.runtime import is_kernel_disabled

    if is_kernel_disabled("claude"):
        raise HTTPException(
            status_code=410,
            detail="Claude Code 当前已临时禁用，暂不支持从 Claude Code 导入配置。",
        )
    from frago.init.profile_manager import create_profile_from_current

    try:
        profile = create_profile_from_current(request.name)
        if not profile:
            return ApiResponse(
                status="error",
                error="No custom API configuration found in current settings",
            )
        return ApiResponse(status="ok", message=f"Profile '{request.name}' saved")
    except Exception as e:
        return ApiResponse(status="error", error=str(e))


# ============================================================
# Task Ingestion Channel Configuration
# (spec 20260422-channel-config-ui)
# ============================================================


class TaskIngestionChannelDTO(BaseModel):
    """Channel payload for GET/PUT /api/settings/task-ingestion."""
    name: str
    poll_recipe: str
    notify_recipe: str
    poll_interval_seconds: int = 120
    poll_timeout_seconds: int = 20
    mode: str = "poll"
    enabled: bool = True
    default_employee_id: str | None = None
    default_agent_kernel: str | None = None
    default_profile_id: str | None = None
    secret_profile: str | None = None
    tenant_trust_tier: str = "unclassified"
    tenant_label: str | None = None
    reply_style: str | None = None
    effective_reply_style: str | None = None
    bindings: list[dict[str, Any]] = Field(default_factory=list)


class TaskIngestionConfigDTO(BaseModel):
    """Top-level task-ingestion config payload."""
    enabled: bool = False
    channels: list[TaskIngestionChannelDTO] = []


class TaskIngestionGetResponse(BaseModel):
    enabled: bool
    channels: list[TaskIngestionChannelDTO]
    available_recipes: list[str]
    restart_supported: bool


class TaskIngestionPutResponse(BaseModel):
    status: str
    requires_restart: bool
    message: str | None = None


@router.get(
    "/settings/task-ingestion",
    response_model=TaskIngestionGetResponse,
)
def get_task_ingestion() -> TaskIngestionGetResponse:
    """Return current task ingestion configuration plus supporting data for the UI.

    `available_recipes` powers the poll/notify dropdowns so the client doesn't
    have to know how recipes are discovered.
    """
    from frago.channel_outbound_guard import resolve_employee_audience
    from frago.init.config_manager import load_config
    from frago.ontology.runtime import resolve_effective_reply_style
    from frago.recipes.lookup import list_recipe_names
    from frago.server.daemon import is_server_running

    config = load_config()
    ti = config.task_ingestion

    running, _ = is_server_running()

    channel_dtos: list[TaskIngestionChannelDTO] = []
    for c in ti.channels:
        data = c.model_dump()
        emp_aud = resolve_employee_audience(c.default_employee_id)
        data["effective_reply_style"] = resolve_effective_reply_style(
            c.reply_style,
            tenant_trust_tier=c.tenant_trust_tier,
            employee_audience=emp_aud,
        )
        channel_dtos.append(TaskIngestionChannelDTO(**data))

    return TaskIngestionGetResponse(
        enabled=ti.enabled,
        channels=channel_dtos,
        available_recipes=list_recipe_names(),
        restart_supported=running,
    )


@router.put(
    "/settings/task-ingestion",
    response_model=TaskIngestionPutResponse,
)
async def put_task_ingestion(
    payload: TaskIngestionConfigDTO,
) -> TaskIngestionPutResponse:
    """Validate, persist, and hot-reload task ingestion configuration.

    Preserves existing `mode`, `enabled`, `default_*`, and `bindings` on
    already-registered channels when older callers omit those optional fields.
    """
    from frago.init.config_manager import load_config, save_config
    from frago.init.models import TaskIngestionChannel, TaskIngestionConfig
    from frago.recipes.lookup import validate_recipe_exists
    from frago.server.services.ingestion.scheduler import (
        ChannelConfig,
        get_ingestion_scheduler,
    )

    config = load_config()
    existing_by_name = {c.name: c for c in config.task_ingestion.channels}
    _PRESERVE_IF_OMITTED = (
        "mode",
        "enabled",
        "default_employee_id",
        "default_agent_kernel",
        "default_profile_id",
        "secret_profile",
        "tenant_trust_tier",
        "tenant_label",
        "reply_style",
        "bindings",
    )

    merged_channels: list[TaskIngestionChannel] = []
    skipped_invalid_channels: list[str] = []
    try:
        for ch in payload.channels:
            data = ch.model_dump()
            # Computed read-only response field; never persisted into config.json.
            data.pop("effective_reply_style", None)
            prev = existing_by_name.get(ch.name)
            if prev is not None:
                prev_data = prev.model_dump()
                for field_name in _PRESERVE_IF_OMITTED:
                    if field_name not in ch.model_fields_set:
                        data[field_name] = prev_data.get(field_name)
            merged_ch = TaskIngestionChannel(**data)

            # 仅对本次新增、修改了配方名，或显式从停用切为启用的通道执行强校验；
            # 历史存量失效通道或停用通道不阻断其他正常通道及总开关的保存。
            is_new = prev is None
            recipes_changed = prev is not None and (
                merged_ch.poll_recipe != prev.poll_recipe
                or merged_ch.notify_recipe != prev.notify_recipe
            )
            explicitly_enabled_now = (
                "enabled" in ch.model_fields_set
                and bool(ch.enabled)
                and (prev is None or not prev.enabled)
            )
            strict_validate = is_new or recipes_changed or explicitly_enabled_now

            try:
                await asyncio.to_thread(validate_recipe_exists, merged_ch.poll_recipe)
                await asyncio.to_thread(validate_recipe_exists, merged_ch.notify_recipe)
            except ValueError as e:
                if strict_validate:
                    raise HTTPException(status_code=400, detail=str(e)) from e
                skipped_invalid_channels.append(merged_ch.name)
                logger.warning(
                    "Skipping missing recipe validation for unchanged/disabled historical channel '%s': %s",
                    merged_ch.name,
                    e,
                )

            merged_channels.append(merged_ch)

        new_ti = TaskIngestionConfig(
            enabled=payload.enabled,
            channels=merged_channels,
        )
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    config.task_ingestion = new_ti
    save_config(config)

    try:
        from frago.server.services.routing.channel_route_resolver import (
            get_channel_route_resolver,
        )

        get_channel_route_resolver().reload(config)
    except Exception:
        logger.debug("ChannelRouteResolver reload skipped", exc_info=True)

    scheduler = get_ingestion_scheduler()
    requires_restart = True
    if scheduler is not None:
        try:
            invalid_set = set(skipped_invalid_channels)
            runnable_channels = [
                ChannelConfig(**c.model_dump())
                for c in new_ti.channels
                if c.name not in invalid_set
            ]
            await scheduler.reload(
                enabled=new_ti.enabled,
                channels=runnable_channels,
            )
            requires_restart = False
        except Exception:
            logger.warning("Hot-reload of IngestionScheduler failed", exc_info=True)

    msg = f"Saved {len(new_ti.channels)} channel(s)"
    if skipped_invalid_channels:
        msg += f" (skipped missing-recipe channel(s): {', '.join(skipped_invalid_channels)})"

    return TaskIngestionPutResponse(
        status="ok",
        requires_restart=requires_restart,
        message=msg,
    )


# ============================================================
# Agent Core Preference
# (spec 20260725-opencode-core-support Phase 5)
# ============================================================


class AgentCoreResponse(BaseModel):
    """当前内核偏好 + 各内核在本机是否可用，供向导据实置灰卡片。"""
    agent_core: str
    available: dict[str, bool]


class AgentCoreUpdateRequest(BaseModel):
    agent_core: str


_DEFAULT_CORE_INSTALLED = core_installed


def _is_core_installed(agent_type: str) -> bool:
    """统一读取唯一安装判据 `core_installed`。

    同时兼容测试对 `frago.server.routes.settings.core_installed`
    与 `frago.init.agent_core.core_installed` 两处的 monkeypatch 打桩。
    """
    if core_installed is not _DEFAULT_CORE_INSTALLED:
        return bool(core_installed(agent_type))
    return bool(_agent_core_mod.core_installed(agent_type))


def _agent_core_availability() -> dict[str, bool]:
    """本机装了哪些内核。唯一判据来自 `core_installed`，覆盖全部活跃内核。"""
    from frago.init.models import known_agent_cores

    return {core: _is_core_installed(core) for core in sorted(known_agent_cores())}


_CLEAR_QUOTA_CONTRACT: Any | None = None


def _get_clear_quota_contract() -> Any:
    """Lazily build and cache the clear_runtime_quota_signals Gate 3 contract."""
    global _CLEAR_QUOTA_CONTRACT
    if _CLEAR_QUOTA_CONTRACT is None:
        from frago.ontology.runtime import build_clear_runtime_quota_signals_contract

        _CLEAR_QUOTA_CONTRACT = build_clear_runtime_quota_signals_contract()
    return _CLEAR_QUOTA_CONTRACT


def _sanitize_contract_error(exc: Exception, *, fallback: str) -> str:
    """Log raw ActionContractError internals and return a plain Chinese message."""
    logger.warning("Settings ontology contract rejected request: %s", exc)
    raw = str(exc or "").strip()
    if raw and not any(
        token in raw
        for token in (
            "ActionContract",
            "precondition",
            "postcondition",
            "invariant",
            "Traceback",
            "AssertionError",
        )
    ):
        return raw
    return fallback


@router.get("/settings/agent-core", response_model=AgentCoreResponse)
def get_agent_core_setting() -> AgentCoreResponse:
    """Read the global cli-agent core preference."""
    from frago.init.config_manager import get_agent_core

    return AgentCoreResponse(
        agent_core=get_agent_core(),
        available=_agent_core_availability(),
    )


@router.put("/settings/agent-core", response_model=AgentCoreResponse)
def put_agent_core_setting(payload: AgentCoreUpdateRequest) -> AgentCoreResponse:
    """Persist the global cli-agent core preference.

    Rejects unknown values, and rejects picking a core that is not installed
    on this machine — silently accepting it would leave every later
    `frago agent` run failing at launch with no clue why.

    这是「默认主 Agent」的旧入口。写入不再直改字段，而是走
    :func:`frago.init.config_manager.set_role_agent_kernel` 的受控契约——
    合法性与可用性的判据只该有一份，两个入口各写一遍迟早各拒各的。
    """
    from frago.init.config_manager import get_main_agent_kernel, set_role_agent_kernel
    from frago.init.models import known_agent_cores
    from frago.ontology import ActionContractError

    # 取值合法性走与 AgentType 对齐的那一份白名单（唯一判定处）。
    allowed = known_agent_cores()
    if payload.agent_core not in allowed:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Unknown agent core {payload.agent_core!r}; "
                f"expected one of {sorted(allowed)}"
            ),
        )

    available = _agent_core_availability()
    if not available.get(payload.agent_core, False):
        raise HTTPException(
            status_code=400,
            detail=(
                f"{payload.agent_core} is not installed on this machine; "
                "install it before making it the default core"
            ),
        )

    try:
        set_role_agent_kernel("main", payload.agent_core)
    except ActionContractError as e:
        raise HTTPException(
            status_code=400,
            detail=_sanitize_contract_error(
                e, fallback="无法保存默认核心设置，请确认目标核心已安装且可用。"
            ),
        ) from e

    return AgentCoreResponse(agent_core=get_main_agent_kernel(), available=available)


# ============================================================
# Role default kernels (main Agent / background Worker)
# ============================================================


class RoleKernelDefaultView(BaseModel):
    """设置页一个槽位的实况：配的是谁、这一档是不是「跟随」、现在能不能用。"""

    role: str
    #: 这个槽位**自己存**的那一家；跟随默认主 Agent 时为 None（不是主槽位值的副本）。
    agent_kernel: str | None
    #: 跟随档时为 True。界面的下拉首项据此选中。
    follows_main: bool
    #: 这一档实际会落到哪一家（跟随已解析）。
    effective_kernel: str
    #: ``ready`` / ``not_installed`` / ``no_connection`` / ``unknown``。
    availability: str
    #: 命中历史失效默认。True 时界面回显该失效值并亮警示条，而不是把它藏起来。
    blocked: bool
    #: 失效原因代号（``agent.defaultNotInstalled`` / ``agent.defaultNoConnection``）。
    block_reason: str | None
    #: 存量原设内核因代码层临时禁用自动回退时，记录原内核名（如 ``"claude"``）；非回退态为 None。
    fallback_from: str | None = None


class AgentDefaultsResponse(BaseModel):
    """「默认主 Agent」与「默认 Worker」两个槽位的完整实况。"""

    main: RoleKernelDefaultView
    worker: RoleKernelDefaultView
    #: 每一家活跃内核的可用性，供下拉把用不了的项置灰。
    availability: dict[str, str]
    #: worker 下拉的首项取值（「跟随默认主 Agent」）。
    follow_main_value: str


class AgentDefaultsUpdateRequest(BaseModel):
    """改一个槽位。``agent_kernel`` 传 ``follow_main`` 只对 worker 合法。"""

    role: Literal["main", "worker"]
    agent_kernel: str


def _role_kernel_view(role: str) -> RoleKernelDefaultView:
    """按角色算出槽位实况。判据全部来自本体那份投影，这里不另写次序。"""
    from frago.init import agent_core as agent_core_mod
    from frago.init.config_manager import get_main_agent_kernel, get_worker_agent_kernel

    decision = agent_core_mod.role_kernel_decision(role)
    stored = (
        get_worker_agent_kernel() if role == "worker" else get_main_agent_kernel()
    )
    return RoleKernelDefaultView(
        role=role,
        agent_kernel=stored,
        follows_main=stored is None,
        effective_kernel=decision.resolved_kernel,
        availability=decision.availability,
        blocked=decision.blocked,
        block_reason=decision.block_reason,
        fallback_from=decision.fallback_from,
    )


@router.get("/settings/agent-defaults", response_model=AgentDefaultsResponse)
def get_agent_defaults() -> AgentDefaultsResponse:
    """读两个默认槽位：主 Agent 与后台 Worker 各自默认启动哪一家。

    界面据此渲染下拉的选中项，以及「本机装了哪几家」（用不了的置灰不可选）。
    """
    from frago.init.agent_core import kernel_availability_map
    from frago.ontology.runtime import FOLLOW_MAIN_SENTINEL

    return AgentDefaultsResponse(
        main=_role_kernel_view("main"),
        worker=_role_kernel_view("worker"),
        availability=kernel_availability_map(),
        follow_main_value=FOLLOW_MAIN_SENTINEL,
    )


@router.put("/settings/agent-defaults", response_model=AgentDefaultsResponse)
def put_agent_defaults(
    payload: AgentDefaultsUpdateRequest,
) -> AgentDefaultsResponse:
    """改一个默认槽位，经本体受控契约写入。

    拒绝三种情况，且都当场拒：角色不认识、内核不属于 AgentKernel 闭集、
    目标内核本机跑不起来。**绝不静默换一家**——写进去一个跑不起来的默认，
    故障会推迟到下一次开会话时才以驱动层的面目出现，人看不出根因。
    """
    from frago.init.agent_core import kernel_availability_map
    from frago.init.config_manager import set_role_agent_kernel
    from frago.ontology import ActionContractError
    from frago.ontology.runtime import FOLLOW_MAIN_SENTINEL
    from frago.server.services.workbench_agents import invalidate_agents_cache

    avail = kernel_availability_map()
    try:
        set_role_agent_kernel(
            payload.role, payload.agent_kernel, available=avail
        )
    except ActionContractError as e:
        raise HTTPException(
            status_code=400,
            detail=_sanitize_contract_error(
                e, fallback="无法保存默认核心配置，请确认角色与目标核心有效且已就绪。"
            ),
        ) from e

    invalidate_agents_cache()
    return AgentDefaultsResponse(
        main=_role_kernel_view("main"),
        worker=_role_kernel_view("worker"),
        availability=avail,
        follow_main_value=FOLLOW_MAIN_SENTINEL,
    )


# ============================================================
# CLI Agent Clients & OpenCode Background Service
# ============================================================

_CLI_AGENT_ORDER: tuple[str, ...] = ("codex", "opencode", "agy")


class OpencodeServiceStatus(BaseModel):
    """OpenCode 2.0 后台常驻服务（opencode serve --service）的开关状态。"""

    supported: bool
    disabled: bool
    config_path: str = "~/.config/opencode/service.json"


class CliAgentClientStatus(BaseModel):
    """本机单个 CLI Agent 客户端的探测结果与专属设置。"""

    agent_type: str
    display_name: str
    family: str | None = None
    installed: bool
    path: str | None = None
    opencode_service: OpencodeServiceStatus | None = None


class CliAgentsStatusResponse(BaseModel):
    """设置页「CLI 客户端」分区的完整状态。"""

    agents: list[CliAgentClientStatus]


class OpencodeServiceUpdateRequest(BaseModel):
    disabled: bool


def _opencode_service_config_path():
    from pathlib import Path

    from frago.init.opencode_plugin import get_opencode_config_dir

    env_dir = os.environ.get("OPENCODE_CONFIG_DIR", "").strip()
    base = Path(env_dir) if env_dir else get_opencode_config_dir()
    return base / "service.json"


def _read_opencode_service_disabled() -> bool:
    """只读布尔开关 ``disabled``，NEVER 读取或透出文件里的 ``password`` 等字段。"""
    import json

    path = _opencode_service_config_path()
    try:
        if not path.is_file():
            return False
        data = json.loads(path.read_text(encoding="utf-8"))
        return isinstance(data, dict) and data.get("disabled") is True
    except Exception:  # noqa: BLE001 — 文件损坏或不可读时当作未禁用
        return False


def _opencode_supports_service_toggle() -> bool:
    """本机这份 opencode 是否有 2.0 常驻服务端（与 ``--standalone`` 同源判据）。"""
    from frago.session import opencode_store

    return opencode_store._standalone_flag() == "--standalone"


def _cli_agents_status() -> CliAgentsStatusResponse:
    """从 driver 注册表汇总本机全部 CLI Agent 客户端状态（已检测到的排在前面）。

    安装判据统一对齐到 ``core_installed``（``_is_core_installed``），
    二进制路径仍通过 ``driver.locate()`` 探测以供展示。
    """
    from frago.agent_driver.driver import registered_drivers
    from frago.ontology.runtime import is_kernel_disabled
    from frago.server.services.workbench_agents import FAMILY_BY_AGENT_TYPE

    items: list[CliAgentClientStatus] = []
    for agent_type, driver in registered_drivers().items():
        if is_kernel_disabled(agent_type):
            continue
        path: str | None = None
        if driver.locate is not None:
            try:
                path = driver.locate()
            except Exception:  # noqa: BLE001 — 单个客户端探测出错不影响其余客户端展示
                path = None
        installed = _is_core_installed(agent_type)
        opencode_service: OpencodeServiceStatus | None = None
        if agent_type == "opencode" and installed and path is not None:
            opencode_service = OpencodeServiceStatus(
                supported=_opencode_supports_service_toggle(),
                disabled=_read_opencode_service_disabled(),
            )
        items.append(
            CliAgentClientStatus(
                agent_type=agent_type,
                display_name=driver.display_name or agent_type,
                family=FAMILY_BY_AGENT_TYPE.get(agent_type),
                installed=installed,
                path=path,
                opencode_service=opencode_service,
            )
        )

    def _sort_key(item: CliAgentClientStatus) -> tuple[bool, int, str]:
        idx = (
            _CLI_AGENT_ORDER.index(item.agent_type)
            if item.agent_type in _CLI_AGENT_ORDER
            else len(_CLI_AGENT_ORDER)
        )
        return (not item.installed, idx, item.agent_type)

    items.sort(key=_sort_key)
    return CliAgentsStatusResponse(agents=items)


@router.get("/settings/cli-agents", response_model=CliAgentsStatusResponse)
async def get_cli_agents_status() -> CliAgentsStatusResponse:
    """Return detected CLI agent clients and client-specific settings."""
    import asyncio

    return await asyncio.to_thread(_cli_agents_status)


@router.put("/settings/cli-agents/opencode/service", response_model=CliAgentsStatusResponse)
async def put_opencode_service_setting(
    payload: OpencodeServiceUpdateRequest,
) -> CliAgentsStatusResponse:
    """Toggle OpenCode 2.0 background service via ``opencode service set/unset disabled``."""
    import asyncio

    from frago.session.engine_cli import EngineCliFailed, EngineCliMissing, run_engine_command

    argv = (
        ["service", "set", "disabled", "true"]
        if payload.disabled
        else ["service", "unset", "disabled"]
    )

    def _apply() -> CliAgentsStatusResponse:
        run_engine_command("opencode", argv)
        return _cli_agents_status()

    try:
        return await asyncio.to_thread(_apply)
    except (EngineCliMissing, EngineCliFailed) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


class DesktopSettingsResponse(BaseModel):
    narration_mode: Literal["broadcast", "mute_audio", "silent"]
    continuous_listening: bool
    resolution: Literal["1920×1080", "1440×900", "1280×720"]
    fps: Literal[15, 30, 60]
    operator_agent: str | None = None


class DesktopSettingsUpdateRequest(BaseModel):
    narration_mode: str | None = None
    continuous_listening: bool | None = None
    resolution: str | None = None
    fps: int | str | None = None
    operator_agent: str | None = None


@router.get("/settings/desktop", response_model=DesktopSettingsResponse)
def get_desktop_settings_route() -> DesktopSettingsResponse:
    """Read persisted virtual desktop preferences (sound mode, listening, display, operator)."""
    from frago.init.config_manager import get_desktop_settings

    cfg = get_desktop_settings()
    return DesktopSettingsResponse(
        narration_mode=cfg.narration_mode,
        continuous_listening=cfg.continuous_listening,
        resolution=cfg.resolution,
        fps=cfg.fps,
        operator_agent=cfg.operator_agent,
    )


@router.put("/settings/desktop", response_model=DesktopSettingsResponse)
async def update_desktop_settings_route(
    payload: DesktopSettingsUpdateRequest,
) -> DesktopSettingsResponse:
    """Partially update and persist virtual desktop preferences."""
    import contextlib

    from pydantic import ValidationError

    from frago.init.config_manager import update_desktop_settings
    from frago.server.state import StateManager

    raw_updates = payload.model_dump(exclude_unset=True)
    try:
        updated = update_desktop_settings(raw_updates)
    except (ValueError, ValidationError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    with contextlib.suppress(Exception):
        await StateManager.get_instance().refresh_config(broadcast=True)

    return DesktopSettingsResponse(
        narration_mode=updated.narration_mode,
        continuous_listening=updated.continuous_listening,
        resolution=updated.resolution,
        fps=updated.fps,
        operator_agent=updated.operator_agent,
    )


class RestartImpactResponse(BaseModel):
    can_restart: bool
    has_blocking_tasks: bool
    blocking_count: int
    running_recipes: list[dict[str, Any]]
    active_schedules: list[dict[str, Any]]
    active_upgrades: list[dict[str, Any]]
    running_daemons: list[dict[str, Any]]
    tmux_sessions_count: int


@router.get("/server/restart-impact", response_model=RestartImpactResponse)
def get_server_restart_impact() -> RestartImpactResponse:
    """Probe active server-hosted workloads to display before user-confirmed restart."""
    from frago.server.daemon import get_restart_impact

    return RestartImpactResponse(**get_restart_impact())


class RestartResponse(BaseModel):
    status: str
    message: str


@router.post("/server/restart", response_model=RestartResponse)
async def restart_server() -> RestartResponse:
    """Restart the frago server (daemon mode only).

    The caller's HTTP connection will be terminated as the server exits; the
    restarter daemon then brings up a fresh instance. In non-daemon mode
    (e.g. `frago server --debug`) this returns 409 so the UI can fall back
    to a textual prompt.
    """
    from frago.server.daemon import is_server_running, restart_daemon

    running, _ = is_server_running()
    if not running:
        raise HTTPException(
            status_code=409,
            detail="Server is not running in daemon mode; restart manually.",
        )

    # Notify connected clients that a user-confirmed restart is underway
    await UpdateService.get_instance().mark_restarting()

    # Fire-and-forget: restart_daemon spawns a detached restarter and then
    # stops the current process. The HTTP response may or may not make it
    # back to the client depending on timing, which is fine.
    success, message = restart_daemon(force=False)
    return RestartResponse(
        status="ok" if success else "error",
        message=message,
    )


# ============================================================
# Harness Official Subscription Probe & Daily Model Rankings
# ============================================================


class HarnessSubscriptionRefreshRequest(BaseModel):
    harnesses: list[str] | None = None
    wait: bool = False


class ModelRankingRefreshRequest(BaseModel):
    include_endpoint_probe: bool = True
    harnesses: list[str] | None = None
    force: bool = False


class ClearQuotaSignalsRequest(BaseModel):
    """Request body for `POST /api/settings/model-rankings/quota-signals/clear`."""

    signal_id: str | None = None
    harness: str | None = None
    model_group: str | None = None


_model_ranking_active_task: asyncio.Task[Any] | None = None
_model_ranking_active_run_id: str | None = None


def _is_ranking_bg_running() -> bool:
    global _model_ranking_active_task
    return _model_ranking_active_task is not None and not _model_ranking_active_task.done()


def _build_subscriptions_response_payload() -> dict[str, Any]:
    """Read-only projection for `GET /api/settings/harnesses/subscriptions` (<20ms, zero subprocesses)."""
    from frago.init.agent_core import kernel_installed
    from frago.init.profile_manager import (
        OFFICIAL_ID,
        get_harness_main_binding,
        load_profiles,
    )
    from frago.init.profile_targets import (
        DISPLAY_NAMES,
        active_harness_targets,
        target_status,
    )
    from frago.ontology.projectors import (
        AGENT_CAPABILITY_MATRIX,
        CAPABILITY_UNSUPPORTED,
        derive_harness_binding_mode,
        supports_native_login,
    )
    from frago.ranking import (
        build_routing_overview,
        get_harness_subscription_status_map,
        load_latest_snapshot,
    )
    from frago.server.websocket import get_server_boot_id

    snap = load_latest_snapshot()
    sub_map = get_harness_subscription_status_map(snap)
    overview = build_routing_overview(snap)
    quotas_by_h = {
        str(q.get("agent_type") or "").lower(): q
        for q in (overview.get("harness_quotas") or ())
        if isinstance(q, dict)
    }
    store = load_profiles()
    by_id = {p.id: p for p in store.profiles}
    never_probed = snap is None or not sub_map

    rows: list[dict[str, Any]] = []
    for agent_type in active_harness_targets():
        main_binding = get_harness_main_binding(store, agent_type)
        bound_name = (
            "Official subscription"
            if main_binding == OFFICIAL_ID
            else (by_id[main_binding].name if main_binding in by_id else main_binding)
        )
        q_info = quotas_by_h.get(agent_type) or {}
        cached = sub_map.get(agent_type)
        if cached is not None:
            row = dict(cached)
            # Re-project live binding_mode against current profiles.json
            row["bound_profile_id"] = main_binding
            row["bound_profile_name"] = bound_name
            row["binding_mode"] = derive_harness_binding_mode(
                str(row.get("subscription_status") or "unsubscribed"),
                main_binding,
            )
            row["has_official_subscription"] = (
                row.get("subscription_status") == "subscribed"
            )
            row["quota_status"] = q_info.get("quota_status", "unsubscribed")
            row["effective_remaining_pct"] = q_info.get("effective_remaining_pct")
            row["active_signal_count"] = int(q_info.get("active_signal_count") or 0)
            if q_info.get("quota_groups"):
                row["quota_groups"] = q_info["quota_groups"]
            rows.append(row)
        else:
            try:
                installed = (
                    kernel_installed()
                    if agent_type == "coreagent"
                    else target_status(agent_type).installed
                )
            except Exception:
                installed = False
            default_status = (
                ("probe_unsupported" if installed else "not_installed")
                if agent_type == "coreagent"
                else ("not_installed" if not installed else "unsubscribed")
            )
            rows.append(
                {
                    "agent_type": agent_type,
                    "display_name": DISPLAY_NAMES.get(agent_type, agent_type),
                    "installed": installed,
                    "supports_native_login": supports_native_login(agent_type),
                    "subscription_capability": AGENT_CAPABILITY_MATRIX.get(
                        agent_type, {}
                    ).get("subscription_probe", CAPABILITY_UNSUPPORTED),
                    "subscription_status": default_status,
                    "has_official_subscription": False,
                    "binding_mode": derive_harness_binding_mode(
                        default_status, main_binding
                    ),
                    "bound_profile_id": main_binding,
                    "bound_profile_name": bound_name,
                    "probe_command": None,
                    "probe_exit_code": None,
                    "probe_latency_ms": None,
                    "probed_at": None,
                    "account_summary": (
                        "内置内核，通过 API Profile 驱动"
                        if agent_type == "coreagent"
                        else ("本机未安装该工具" if not installed else "尚未探测官方订阅")
                    ),
                    "quota_status": q_info.get("quota_status", "unsubscribed"),
                    "effective_remaining_pct": q_info.get("effective_remaining_pct"),
                    "active_signal_count": int(q_info.get("active_signal_count") or 0),
                    "quota_groups": q_info.get("quota_groups") or [],
                    "official_models_count": 0,
                    "official_models": [],
                    "official_models_sample": [],
                    "free_tier_models_count": 0,
                    "free_tier_models": [],
                    "diagnostic_note": None,
                    "last_verified_state": None,
                    "last_verified_at": None,
                }
            )

    return {
        "server_boot_id": get_server_boot_id(),
        "probe_rev": int((snap or {}).get("probe_rev") or 0),
        "probing": _is_ranking_bg_running(),
        "snapshot_at": (snap or {}).get("snapshot_at") or (snap or {}).get("generated_at"),
        "never_probed": never_probed,
        "disabled_harnesses": overview["disabled_harnesses"],
        "harnesses": rows,
    }


def _build_model_rankings_response_payload(
    *,
    scene: str = "efficiency",
    source: str = "all",
    harness: str | None = None,
    vision_only: bool = False,
) -> dict[str, Any]:
    """Read-only projection for `GET /api/settings/model-rankings` (<25ms, zero subprocesses)."""
    from frago.ontology.runtime import is_kernel_disabled
    from frago.ranking import (
        MODEL_RANKING_SCHEDULE_ID,
        SCHEMA_VERSION,
        build_routing_overview,
        compute_next_scheduled_at,
        filter_ranking_items,
        is_snapshot_stale,
        load_latest_snapshot,
    )
    from frago.ranking.store import next_revisions
    from frago.server.services.proxy_advisory_service import get_proxy_advisory
    from frago.server.websocket import get_server_boot_id

    snap = load_latest_snapshot()
    overview = build_routing_overview(snap)
    cur_probe_rev, cur_ranking_rev = next_revisions(snap, bump_probe=False, bump_ranking=False)
    proxy_advisory = get_proxy_advisory()
    items = filter_ranking_items(
        snap,
        scene=scene,
        harness=harness,
        source=source,
        vision_only=vision_only,
    )
    if not snap:
        return {
            "server_boot_id": get_server_boot_id(),
            "ranking_rev": cur_ranking_rev,
            "probe_rev": cur_probe_rev,
            "schema_version": SCHEMA_VERSION,
            "snapshot_date": None,
            "generated_at": None,
            "trigger_source": None,
            "status": "never_probed",
            "stale": True,
            "refreshing": _is_ranking_bg_running(),
            "next_scheduled_at": compute_next_scheduled_at(),
            "schedule_id": MODEL_RANKING_SCHEDULE_ID,
            "guidance": "尚未生成每日模型排名快照，点击「立即刷新」完成本机订阅与效能比评估。",
            "main_harness": overview["main_harness"],
            "disabled_harnesses": overview["disabled_harnesses"],
            "routing_mode": overview["routing_mode"],
            "routing_reason_code": overview["routing_reason_code"],
            "routing_reason": overview["routing_reason"],
            "harness_quotas": overview["harness_quotas"],
            "quota_signals": overview["quota_signals"],
            "proxy_advisory": proxy_advisory,
            "summary": {
                "total_candidates": 0,
                "verified_count": 0,
                "degraded_count": 0,
                "unreachable_count": 0,
                "unavailable_count": 0,
                "subscribed_harnesses": [],
                "profile_count": 0,
            },
            "recommendations": overview["recommendations"],
            "items": [],
            "unavailable_items": [],
        }

    # Filter out disabled harnesses from historical snapshot unavailable_items & summary
    raw_unavail = snap.get("unavailable_items") or []
    clean_unavail = [
        u
        for u in raw_unavail
        if isinstance(u, dict)
        and not is_kernel_disabled(str(u.get("primary_harness") or ""))
    ]
    raw_summary = dict(snap.get("summary") or {})
    if isinstance(raw_summary.get("subscribed_harnesses"), list):
        raw_summary["subscribed_harnesses"] = [
            h
            for h in raw_summary["subscribed_harnesses"]
            if not is_kernel_disabled(str(h))
        ]
    raw_summary["unavailable_count"] = len(clean_unavail)

    return {
        "server_boot_id": get_server_boot_id(),
        "ranking_rev": cur_ranking_rev,
        "probe_rev": cur_probe_rev,
        "schema_version": snap.get("schema_version") or SCHEMA_VERSION,
        "snapshot_date": snap.get("snapshot_date"),
        "generated_at": snap.get("generated_at"),
        "trigger_source": snap.get("trigger_source"),
        "status": snap.get("status") or "completed",
        "stale": is_snapshot_stale(snap),
        "refreshing": _is_ranking_bg_running(),
        "next_scheduled_at": snap.get("next_scheduled_at") or compute_next_scheduled_at(),
        "schedule_id": snap.get("schedule_id") or MODEL_RANKING_SCHEDULE_ID,
        "guidance": snap.get("guidance"),
        "main_harness": overview["main_harness"],
        "disabled_harnesses": overview["disabled_harnesses"],
        "routing_mode": overview["routing_mode"],
        "routing_reason_code": overview["routing_reason_code"],
        "routing_reason": overview["routing_reason"],
        "harness_quotas": overview["harness_quotas"],
        "quota_signals": overview["quota_signals"],
        "proxy_advisory": proxy_advisory,
        "summary": raw_summary,
        "recommendations": overview["recommendations"],
        "items": items,
        "unavailable_items": clean_unavail,
    }


async def _run_background_ranking_refresh(
    *,
    run_id: str,
    trigger_source: str,
    include_endpoint_probe: bool,
    harnesses: list[str] | None,
) -> None:
    import asyncio

    from frago.ranking import refresh_model_ranking
    from frago.server.websocket import (
        broadcast_harness_subscriptions_updated,
        broadcast_model_ranking_updated,
    )

    try:
        snapshot = await asyncio.to_thread(
            refresh_model_ranking,
            trigger_source=trigger_source,
            include_endpoint_probe=include_endpoint_probe,
            harnesses=harnesses,
            run_id=run_id,
        )
        await broadcast_harness_subscriptions_updated(snapshot)
        await broadcast_model_ranking_updated(
            snapshot,
            event_reason=(
                "ranking_refresh" if include_endpoint_probe else "subscription_refresh"
            ),
        )
    except Exception as exc:
        logger.warning("Background model ranking refresh (%s) failed: %s", run_id, exc)


@router.get("/settings/harnesses/subscriptions")
def get_harness_subscriptions_endpoint() -> dict[str, Any]:
    """Read-only snapshot of active harnesses' official subscription probe & quota states."""
    return _build_subscriptions_response_payload()


@router.post("/settings/harnesses/subscriptions/refresh")
async def refresh_harness_subscriptions_endpoint(
    response: Response,
    request: HarnessSubscriptionRefreshRequest | None = None,
    wait: bool = False,
) -> dict[str, Any]:
    """Trigger full or single-harness official subscription probe refresh."""
    import asyncio
    import uuid
    from datetime import datetime

    from frago.ranking import refresh_subscriptions_only
    from frago.server.websocket import (
        broadcast_harness_subscriptions_updated,
        broadcast_model_ranking_updated,
        get_server_boot_id,
    )

    global _model_ranking_active_task, _model_ranking_active_run_id

    body = request or HarnessSubscriptionRefreshRequest()
    do_wait = bool(wait or body.wait)
    target_harnesses = body.harnesses

    if do_wait:
        snapshot = await asyncio.to_thread(
            refresh_subscriptions_only, harnesses=target_harnesses
        )
        await broadcast_harness_subscriptions_updated(snapshot)
        await broadcast_model_ranking_updated(
            snapshot, event_reason="subscription_refresh"
        )
        return await asyncio.to_thread(_build_subscriptions_response_payload)

    response.status_code = 202
    if _is_ranking_bg_running():
        cur = await asyncio.to_thread(_build_subscriptions_response_payload)
        return {
            "status": "running",
            "already_running": True,
            "run_id": _model_ranking_active_run_id,
            "probing": True,
            "server_boot_id": get_server_boot_id(),
            "probe_rev": cur["probe_rev"],
            "message": "订阅探测与模型排名刷新正在进行中。",
        }

    run_id = f"sub_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
    _model_ranking_active_run_id = run_id
    _model_ranking_active_task = asyncio.create_task(
        _run_background_ranking_refresh(
            run_id=run_id,
            trigger_source="manual_webui",
            include_endpoint_probe=False,
            harnesses=target_harnesses,
        )
    )
    cur = await asyncio.to_thread(_build_subscriptions_response_payload)
    return {
        "status": "running",
        "already_running": False,
        "run_id": run_id,
        "probing": True,
        "server_boot_id": get_server_boot_id(),
        "probe_rev": cur["probe_rev"],
        "started_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "message": "已启动本机 Harness 官方订阅探测，完成后自动推送更新。",
    }


@router.get("/settings/model-rankings")
def get_model_rankings_endpoint(
    scene: str = "efficiency",
    source: str = "all",
    harness: str | None = None,
    vision_only: bool = False,
) -> dict[str, Any]:
    """Read-only daily model capability & efficiency ranking snapshot."""
    return _build_model_rankings_response_payload(
        scene=scene,
        source=source,
        harness=harness,
        vision_only=vision_only,
    )


@router.post("/settings/proxy-advisory/recheck")
async def recheck_proxy_advisory_endpoint() -> dict[str, Any]:
    """Single-flight recheck for ProxyPathAdvisoryProjection, broadcasting DATA_PROXY_ADVISORY_UPDATED."""
    import asyncio

    from frago.server.services.proxy_advisory_service import recheck_proxy_advisory
    from frago.server.websocket import broadcast_proxy_advisory_updated

    advisory = await asyncio.to_thread(recheck_proxy_advisory)
    await broadcast_proxy_advisory_updated(advisory)
    return advisory


@router.post("/settings/model-rankings/refresh", status_code=202)
async def refresh_model_rankings_endpoint(
    request: ModelRankingRefreshRequest | None = None,
) -> dict[str, Any]:
    """Trigger background model ranking refresh (returns 202 + run_id, broadcasts WS on completion)."""
    import asyncio
    import uuid
    from datetime import datetime

    from frago.server.websocket import get_server_boot_id

    global _model_ranking_active_task, _model_ranking_active_run_id

    body = request or ModelRankingRefreshRequest()
    if _is_ranking_bg_running():
        return {
            "status": "running",
            "already_running": True,
            "run_id": _model_ranking_active_run_id,
            "server_boot_id": get_server_boot_id(),
            "started_at": None,
            "message": "已有模型排名刷新任务正在运行中，完成后自动推送更新。",
        }

    run_id = f"rank_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
    started_at = datetime.now().astimezone().isoformat(timespec="seconds")
    _model_ranking_active_run_id = run_id
    _model_ranking_active_task = asyncio.create_task(
        _run_background_ranking_refresh(
            run_id=run_id,
            trigger_source="manual_webui",
            include_endpoint_probe=body.include_endpoint_probe,
            harnesses=body.harnesses,
        )
    )
    return {
        "status": "running",
        "already_running": False,
        "run_id": run_id,
        "server_boot_id": get_server_boot_id(),
        "started_at": started_at,
        "message": "已启动本机订阅探测与模型效能比刷新，完成后自动推送更新。",
    }


@router.post("/settings/model-rankings/quota-signals/clear")
async def clear_model_ranking_quota_signals_endpoint(
    request: ClearQuotaSignalsRequest | None = None,
) -> dict[str, Any]:
    """Clear active runtime 429/quota cooldown signals under Gate 3 contract (idempotent)."""
    from frago.ontology.contracts import ActionContractError, ontological_action
    from frago.ranking import (
        build_routing_overview,
        clear_quota_signals,
        load_latest_snapshot,
    )
    from frago.ranking.store import next_revisions
    from frago.server.websocket import broadcast_model_ranking_updated, get_server_boot_id

    body = request or ClearQuotaSignalsRequest()
    contract = _get_clear_quota_contract()

    @ontological_action(contract)
    def _exec(
        *,
        harness: str | None,
        model_group: str | None,
        signal_id: str | None,
    ) -> dict[str, Any]:
        cleared, remaining = clear_quota_signals(
            signal_id=signal_id,
            harness=harness,
            model_group=model_group,
        )
        snap = load_latest_snapshot()
        probe_rev, ranking_rev = next_revisions(snap, bump_probe=False, bump_ranking=True)
        overview = build_routing_overview(snap, quota_signals=remaining)
        return {
            "ok": True,
            "cleared_count": cleared,
            "server_boot_id": get_server_boot_id(),
            "ranking_rev": ranking_rev,
            "probe_rev": probe_rev,
            "main_harness": overview["main_harness"],
            "routing_mode": overview["routing_mode"],
            "routing_reason_code": overview["routing_reason_code"],
            "routing_reason": overview["routing_reason"],
            "harness_quotas": overview["harness_quotas"],
            "quota_signals": overview["quota_signals"],
            "_snap": snap,
            "_overview": overview,
        }

    try:
        result = await asyncio.to_thread(
            _exec,
            harness=body.harness,
            model_group=body.model_group,
            signal_id=body.signal_id,
        )
    except ActionContractError as exc:
        raise HTTPException(
            status_code=400,
            detail=_sanitize_contract_error(
                exc, fallback="无法清除限流冷却状态，请检查所选核心参数是否有效。"
            ),
        ) from exc

    snap = result.pop("_snap", None) or {}
    overview = result.pop("_overview", None)
    ws_snap = dict(snap)
    ws_snap["ranking_rev"] = result["ranking_rev"]
    ws_snap["probe_rev"] = result["probe_rev"]
    await broadcast_model_ranking_updated(
        ws_snap,
        event_reason="quota_signal_cleared",
        routing_overview=overview,
    )
    return result


@router.get("/settings/model-rankings/status")
def get_model_rankings_status_endpoint() -> dict[str, Any]:
    """Read-only refresh progress status and snapshot metadata."""
    from frago.ranking import build_routing_overview, get_snapshot_status_summary
    from frago.server.websocket import get_server_boot_id

    summary = get_snapshot_status_summary()
    overview = build_routing_overview()
    summary["server_boot_id"] = get_server_boot_id()
    summary["refreshing"] = _is_ranking_bg_running()
    summary["main_harness"] = overview["main_harness"]
    summary["disabled_harnesses"] = overview["disabled_harnesses"]
    summary["routing_mode"] = overview["routing_mode"]
    summary["routing_reason_code"] = overview["routing_reason_code"]
    summary["routing_reason"] = overview["routing_reason"]
    summary["quota_signals"] = overview["quota_signals"]
    return summary
