"""Initialization service for web-based frago init functionality.

Provides API methods for:
- Dependency checking (Node.js, Claude Code)
- Dependency installation
- Resource installation (commands, skills, recipes)
- Initialization status tracking
"""

import logging
import platform
from typing import Any

from frago import __version__
from frago.config.config_service import CONFIG_FILE as GUI_CONFIG_PATH
from frago.init.checker import (
    DEFAULT_CLAUDE_CODE_MIN_VERSION,
    DEFAULT_FRAGO_CORE_MIN_VERSION,
    DEFAULT_NODE_MIN_VERSION,
    DEFAULT_TMUX_MIN_VERSION,
    parallel_dependency_check,
)
from frago.init.config_manager import CONFIG_PATH, load_config, update_config
from frago.init.profile_manager import PROFILES_PATH
from frago.init.installer import (
    get_platform_node_install_guide,
    install_claude_code,
    install_node,
)
from frago.init.models import DependencyCheckResult
from frago.init.resources import get_resources_status, install_all_resources

logger = logging.getLogger(__name__)


def _get_claude_code_install_guide() -> str:
    """Get Claude Code installation guide.

    The native installer leads, and npm is named as the fallback it now is.
    Claude Code ships as a native binary; recommending npm first was telling
    people to install Node.js for a route they did not have to take.
    """
    return (
        "Recommended: the official installer — a native binary, no Node.js needed.\n"
        "  https://docs.anthropic.com/en/docs/claude-code\n\n"
        "Alternative, if you already run Node.js 20+:\n"
        "  npm install -g @anthropic-ai/claude-code"
    )


def _dependency_to_dict(result: DependencyCheckResult) -> dict[str, Any]:
    """Convert DependencyCheckResult to API response dictionary."""
    # Get installation guide based on dependency type
    if result.name == "node":
        install_guide = get_platform_node_install_guide()
    elif result.name == "claude-code":
        install_guide = _get_claude_code_install_guide()
    elif result.name == "frago-core":
        install_guide = "Bundled with frago-cli. Reinstall with: uv tool install --python 3.13 --force frago-cli"
    elif result.name == "tmux":
        install_guide = "Optional: install tmux only if you plan to use external CLI kernels or virtual desktop stage."
    else:
        install_guide = ""

    return {
        "name": result.name,
        "installed": result.installed,
        "version": result.version,
        "path": result.path,
        "version_sufficient": result.version_sufficient,
        "required_version": result.required_version,
        "error": result.error,
        "install_guide": install_guide,
        # Carried through so the UI can show an absent optional dependency as a
        # note rather than as a problem to fix.
        "optional": result.optional,
    }


def _has_configured_profile() -> bool:
    """Read-only check whether ~/.frago/profiles.json has at least one configured profile."""
    if not PROFILES_PATH.exists():
        return False
    try:
        import json

        data = json.loads(PROFILES_PATH.read_text(encoding="utf-8"))
        profiles = data.get("profiles") if isinstance(data, dict) else None
        return isinstance(profiles, list) and len(profiles) > 0
    except Exception:
        return False


def _has_valid_profile_for_autoheal() -> bool:
    """Strict read-only check for init_completed auto-heal (G1).

    Returns True only when profiles.json exists and contains at least one
    usable connection (either a non-endpoint profile with a name, or an
    endpoint profile with a non-empty name and api_key).
    """
    if not PROFILES_PATH.exists():
        return False
    try:
        import json

        data = json.loads(PROFILES_PATH.read_text(encoding="utf-8"))
        profiles = data.get("profiles") if isinstance(data, dict) else None
        if not isinstance(profiles, list) or len(profiles) == 0:
            return False
        for item in profiles:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            if not name:
                continue
            kind = str(item.get("kind") or "endpoint")
            if kind != "endpoint":
                return True
            if str(item.get("api_key") or "").strip():
                return True
        return False
    except Exception:
        return False


class InitService:
    """Service for initialization operations in web context."""

    @staticmethod
    def get_init_status() -> dict[str, Any]:
        """Get comprehensive initialization status.

        Returns:
            Dictionary containing:
            - init_completed: bool
            - node: DependencyStatus dict
            - claude_code: DependencyStatus dict
            - resources_installed: bool
            - resources_version: str or None
            - resources_update_available: bool
            - auth_configured: bool
            - auth_method: str or None
        """
        # Load current config
        config = load_config()

        # Auto-heal init_completed ONLY when config.json has never been written yet
        # AND profiles.json already contains at least one valid configured connection.
        # Never auto-heal solely because gui_config.json exists (switching language
        # on the first-run wizard must never skip onboarding).
        if not CONFIG_PATH.exists() and _has_valid_profile_for_autoheal():
            config = update_config({
                "init_completed": True,
                "auth_method": config.auth_method or "official",
            })

        # Check dependencies
        dep_results = parallel_dependency_check()
        node_status = _dependency_to_dict(dep_results.get("node", DependencyCheckResult(
            name="node",
            required_version=DEFAULT_NODE_MIN_VERSION,
            optional=True,
        )))
        claude_code_status = _dependency_to_dict(dep_results.get("claude-code", DependencyCheckResult(
            name="claude-code",
            required_version=DEFAULT_CLAUDE_CODE_MIN_VERSION,
            optional=True,
        )))

        # Get resource status
        resources_info = get_resources_status()

        # Check if resources need update (compare versions)
        current_version = __version__
        installed_version = config.resources_version
        resources_update_available = False
        if installed_version and current_version != installed_version:
            resources_update_available = True

        # Check auth configuration
        auth_configured = config.auth_method is not None
        if config.auth_method == "custom" and config.api_endpoint is None:
            auth_configured = False

        return {
            "init_completed": config.init_completed,
            "node": node_status,
            "claude_code": claude_code_status,
            "resources_installed": config.resources_installed,
            "resources_version": config.resources_version,
            "resources_update_available": resources_update_available,
            "current_frago_version": current_version,
            "auth_configured": auth_configured,
            "auth_method": config.auth_method,
            "resources_info": resources_info,
        }

    @staticmethod
    def check_dependencies() -> dict[str, Any]:
        """Run fresh dependency check.

        Bare-machine first-run truth source:
        - Required runtime: built-in ``frago-core``.
        - Optional external capabilities: ``node``, ``claude-code``, ``tmux``.

        Returns:
            Dictionary containing dependency statuses and ``all_satisfied``.
        """
        dep_results = parallel_dependency_check()

        node_result = dep_results.get("node")
        claude_code_result = dep_results.get("claude-code")
        frago_core_result = dep_results.get("frago-core")
        tmux_result = dep_results.get("tmux")

        node_status = _dependency_to_dict(node_result) if node_result else {
            "name": "node",
            "installed": False,
            "version": None,
            "path": None,
            "version_sufficient": False,
            "required_version": DEFAULT_NODE_MIN_VERSION,
            "error": "Check failed",
            "install_guide": get_platform_node_install_guide(),
            "optional": True,
        }

        claude_code_status = _dependency_to_dict(claude_code_result) if claude_code_result else {
            "name": "claude-code",
            "installed": False,
            "version": None,
            "path": None,
            "version_sufficient": False,
            "required_version": DEFAULT_CLAUDE_CODE_MIN_VERSION,
            "error": "Check failed",
            "install_guide": _get_claude_code_install_guide(),
            "optional": True,
        }

        frago_core_status = _dependency_to_dict(frago_core_result) if frago_core_result else {
            "name": "frago-core",
            "installed": False,
            "version": None,
            "path": None,
            "version_sufficient": False,
            "required_version": DEFAULT_FRAGO_CORE_MIN_VERSION,
            "error": "Check failed",
            "install_guide": "Bundled with frago-cli.",
            "optional": False,
        }

        tmux_status = _dependency_to_dict(tmux_result) if tmux_result else {
            "name": "tmux",
            "installed": False,
            "version": None,
            "path": None,
            "version_sufficient": False,
            "required_version": DEFAULT_TMUX_MIN_VERSION,
            "error": "Check failed",
            "install_guide": "Optional: install tmux only for external CLI kernels.",
            "optional": True,
        }

        # Bare-machine first-run only requires built-in frago-core; Node.js,
        # Claude Code, and tmux are optional external capabilities.
        all_satisfied = bool(
            frago_core_status.get("installed", False)
            and frago_core_status.get("version_sufficient", False)
        )

        return {
            "node": node_status,
            "claude_code": claude_code_status,
            "frago_core": frago_core_status,
            "tmux": tmux_status,
            "profiles_configured": _has_configured_profile(),
            "all_satisfied": all_satisfied,
        }

    @staticmethod
    def install_dependency(name: str) -> dict[str, Any]:
        """Install a specific dependency.

        Args:
            name: Dependency name ("node" or "claude-code")

        Returns:
            Dictionary containing:
            - status: "ok" or "error"
            - message: Success or error message
            - requires_restart: bool (terminal restart needed)
            - warning: Optional warning message
        """
        from frago.init.exceptions import CommandError
        from frago.ontology.runtime import is_kernel_disabled

        if name == "claude-code" and is_kernel_disabled("claude"):
            return {
                "status": "error",
                "message": "Claude Code 当前已临时禁用，暂不支持安装。",
                "requires_restart": False,
                "error_code": "KERNEL_DISABLED",
            }

        # Validate dependency name
        if name not in ("node", "claude-code"):
            return {
                "status": "error",
                "message": f"Unknown dependency: {name}",
                "requires_restart": False,
            }

        # Windows does not support automatic Node.js installation
        if name == "node" and platform.system() == "Windows":
            return {
                "status": "error",
                "message": "Automatic Node.js installation is not supported on Windows",
                "requires_restart": False,
                "install_guide": get_platform_node_install_guide(),
            }

        try:
            if name == "node":
                success, requires_restart = install_node()
                return {
                    "status": "ok" if success else "error",
                    "message": "Node.js installed successfully" if success else "Installation failed",
                    "requires_restart": requires_restart,
                }
            else:  # claude-code
                # Try with nvm fallback for non-Windows
                use_nvm = platform.system() != "Windows"
                success, warning = install_claude_code(use_nvm_fallback=use_nvm)
                return {
                    "status": "ok" if success else "error",
                    "message": "Claude Code installed successfully" if success else "Installation failed",
                    "requires_restart": False,
                    "warning": warning,
                }
        except CommandError as e:
            return {
                "status": "error",
                "message": str(e.message),
                "requires_restart": False,
                "error_code": e.code.name if e.code else None,
                "details": e.details,
            }
        except Exception as e:
            logger.exception("Unexpected error during dependency installation")
            return {
                "status": "error",
                "message": f"Installation failed: {str(e)}",
                "requires_restart": False,
            }

    @staticmethod
    def install_resources(force_update: bool = False) -> dict[str, Any]:
        """Install or update resources (commands, skills, recipes).

        Args:
            force_update: Whether to force update existing resources

        Returns:
            Dictionary containing:
            - status: "ok", "partial", or "error"
            - commands: InstallResultSummary
            - skills: InstallResultSummary
            - recipes: InstallResultSummary
            - total_installed: int
            - total_skipped: int
            - errors: list of error messages
        """
        try:
            result = install_all_resources(force_update=force_update)

            # Build summary
            commands_summary = {
                "installed": len(result.commands.installed) if result.commands else 0,
                "skipped": len(result.commands.skipped) if result.commands else 0,
                "errors": result.commands.errors if result.commands else [],
            }
            skills_summary = {
                "installed": len(result.skills.installed) if result.skills else 0,
                "skipped": len(result.skills.skipped) if result.skills else 0,
                "errors": result.skills.errors if result.skills else [],
            }
            recipes_summary = {
                "installed": len(result.recipes.installed) if result.recipes else 0,
                "skipped": len(result.recipes.skipped) if result.recipes else 0,
                "errors": result.recipes.errors if result.recipes else [],
            }

            total_installed = (
                commands_summary["installed"] +
                skills_summary["installed"] +
                recipes_summary["installed"]
            )
            total_skipped = (
                commands_summary["skipped"] +
                skills_summary["skipped"] +
                recipes_summary["skipped"]
            )

            all_errors = (
                commands_summary["errors"] +
                skills_summary["errors"] +
                recipes_summary["errors"]
            )

            # Determine overall status
            if all_errors and total_installed == 0:
                status = "error"
            elif all_errors:
                status = "partial"
            else:
                status = "ok"

            # Update config to mark resources as installed
            if status in ("ok", "partial"):
                update_config({
                    "resources_installed": True,
                    "resources_version": __version__,
                })

            return {
                "status": status,
                "commands": commands_summary,
                "skills": skills_summary,
                "recipes": recipes_summary,
                "total_installed": total_installed,
                "total_skipped": total_skipped,
                "errors": all_errors,
                "frago_version": result.frago_version,
            }
        except Exception as e:
            logger.exception("Failed to install resources")
            return {
                "status": "error",
                "message": str(e),
                "commands": {"installed": 0, "skipped": 0, "errors": []},
                "skills": {"installed": 0, "skipped": 0, "errors": []},
                "recipes": {"installed": 0, "skipped": 0, "errors": []},
                "total_installed": 0,
                "total_skipped": 0,
                "errors": [str(e)],
            }

    @staticmethod
    def mark_init_complete() -> dict[str, Any]:
        """Mark initialization as complete in config.

        Returns:
            Dictionary containing:
            - status: "ok" or "error"
            - message: Success or error message
        """
        try:
            current = load_config()
            updates: dict[str, Any] = {"init_completed": True}
            if not current.auth_method:
                updates["auth_method"] = "official"
            config = update_config(updates)
            return {
                "status": "ok",
                "message": "Initialization marked as complete",
                "init_completed": config.init_completed,
            }
        except Exception as e:
            logger.exception("Failed to mark init complete")
            return {
                "status": "error",
                "message": str(e),
            }

    @staticmethod
    def reset_init_status() -> dict[str, Any]:
        """Reset initialization status (for re-running wizard).

        Returns:
            Dictionary containing:
            - status: "ok" or "error"
            - message: Success or error message
        """
        try:
            update_config({"init_completed": False})
            return {
                "status": "ok",
                "message": "Initialization status reset",
            }
        except Exception as e:
            logger.exception("Failed to reset init status")
            return {
                "status": "error",
                "message": str(e),
            }
