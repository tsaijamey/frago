"""
Dependency checking module

Provides parallel checking of Node.js and Claude Code installation status.
"""

import platform
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Optional

from frago.compat import get_windows_subprocess_kwargs, prepare_command_for_windows as _prepare_command_for_windows
from frago.init.models import DependencyCheckResult


def _get_subprocess_kwargs() -> Dict[str, Any]:
    """Get subprocess kwargs with Windows hidden window support.

    Returns:
        Dictionary of kwargs for subprocess.run to prevent cmd.exe flash on Windows.
    """
    return {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "timeout": 5,
        **get_windows_subprocess_kwargs(),
    }


# Default version requirements
DEFAULT_NODE_MIN_VERSION = "20.0.0"
DEFAULT_CLAUDE_CODE_MIN_VERSION = "1.0.0"
DEFAULT_FRAGO_CORE_MIN_VERSION = "0.1.0"
DEFAULT_TMUX_MIN_VERSION = "1.0.0"


def compare_versions(current: str, required: str) -> int:
    """
    Compare version numbers

    Args:
        current: Current version (e.g., "20.10.0" or "v20.10.0")
        required: Required version (e.g., "20.0.0")

    Returns:
        > 0 if current > required
        = 0 if current == required
        < 0 if current < required
    """
    # Remove 'v' prefix
    current = current.lstrip("v")
    required = required.lstrip("v")

    # Split version numbers
    current_parts = [int(x) for x in current.split(".")]
    required_parts = [int(x) for x in required.split(".")]

    # Pad to same length
    max_len = max(len(current_parts), len(required_parts))
    current_parts.extend([0] * (max_len - len(current_parts)))
    required_parts.extend([0] * (max_len - len(required_parts)))

    # Compare each part
    for c, r in zip(current_parts, required_parts):
        if c > r:
            return 1
        elif c < r:
            return -1
    return 0


def check_node(min_version: str = DEFAULT_NODE_MIN_VERSION) -> DependencyCheckResult:
    """
    Check Node.js installation status

    Args:
        min_version: Minimum version requirement (default 20.0.0)

    Returns:
        DependencyCheckResult containing check results
    """
    result = DependencyCheckResult(
        name="node",
        required_version=min_version,
        # Optional: only the npm install route for the agent CLIs needs it, and
        # that route is no longer how any of them is normally installed. See the
        # note on DependencyCheckResult.optional.
        optional=True,
    )

    # Check if node command exists
    node_path = shutil.which("node")
    if not node_path:
        result.installed = False
        # Worded as what becomes unavailable, not as something missing. Absent
        # Node blocks nothing frago does; it only closes the npm route for
        # installing an agent CLI.
        if platform.system() == "Windows":
            result.error = (
                "Node.js not found — frago does not require it. "
                "It is only needed to install an agent CLI through npm.\n\n"
                "If you want that route:\n"
                "  winget install OpenJS.NodeJS.LTS\n"
                "  or visit: https://nodejs.org/"
            )
        else:
            result.error = (
                "Node.js not found — frago does not require it. "
                "It is only needed to install an agent CLI through npm."
            )
        return result

    result.path = node_path

    try:
        # Get version
        version_output = subprocess.run(
            _prepare_command_for_windows(["node", "--version"]),
            **_get_subprocess_kwargs(),
        )

        if version_output.returncode == 0:
            version = version_output.stdout.strip().lstrip("v")
            result.installed = True
            result.version = version
            result.version_sufficient = compare_versions(version, min_version) >= 0
        else:
            result.installed = False
            result.error = f"Version detection failed: {version_output.stderr}"

    except subprocess.TimeoutExpired:
        result.installed = False
        result.error = "Detection timeout"
    except Exception as e:
        result.installed = False
        result.error = str(e)

    return result


def check_claude_code(
    min_version: str = DEFAULT_CLAUDE_CODE_MIN_VERSION,
) -> DependencyCheckResult:
    """
    Check Claude Code installation status (optional external CLI kernel).

    Args:
        min_version: Minimum version requirement (default 1.0.0)

    Returns:
        DependencyCheckResult containing check results
    """
    from frago.ontology.runtime import is_kernel_disabled

    result = DependencyCheckResult(
        name="claude-code",
        required_version=min_version,
        # Optional: frago ships with built-in CoreAgent (frago-core), so
        # external Claude Code CLI is an on-demand optional kernel.
        optional=True,
    )

    if is_kernel_disabled("claude"):
        result.installed = False
        result.error = "Claude Code 当前已临时禁用，无需安装或检测。"
        return result

    # Check if claude command exists
    claude_path = shutil.which("claude")
    if not claude_path:
        result.installed = False
        result.error = (
            "Claude Code not found — optional external kernel. "
            "Frago runs out of the box with built-in frago-core."
        )
        return result

    result.path = claude_path

    try:
        # Get version
        version_output = subprocess.run(
            _prepare_command_for_windows(["claude", "--version"]),
            **_get_subprocess_kwargs(),
        )

        if version_output.returncode == 0:
            # Claude Code version output format: "2.0.53 (Claude Code)" or "1.0.0"
            output = version_output.stdout.strip()
            # Extract version number (take the part before first space, remove 'v' prefix)
            version = output.split()[0].lstrip("v") if output else ""

            result.installed = True
            result.version = version
            result.version_sufficient = compare_versions(version, min_version) >= 0
        else:
            result.installed = False
            result.error = f"Version detection failed: {version_output.stderr}"

    except subprocess.TimeoutExpired:
        result.installed = False
        result.error = "Detection timeout"
    except FileNotFoundError:
        result.installed = False
        result.error = "Claude Code command does not exist"
    except Exception as e:
        result.installed = False
        result.error = str(e)

    return result


def check_frago_core(
    min_version: str = DEFAULT_FRAGO_CORE_MIN_VERSION,
) -> DependencyCheckResult:
    """Check built-in frago-core binary availability (required bare-machine runtime)."""
    from frago import __version__
    from frago.init.hook_binary import (
        get_binary_name,
        get_bundled_binary_path,
        get_hook_deploy_path,
    )

    result = DependencyCheckResult(
        name="frago-core",
        required_version=min_version,
        optional=False,
    )

    deployed = get_hook_deploy_path() / get_binary_name()
    if deployed.exists():
        result.installed = True
        result.path = str(deployed)
        result.version = __version__
        result.version_sufficient = True
        return result

    try:
        bundled = get_bundled_binary_path()
        result.installed = True
        result.path = str(bundled)
        result.version = __version__
        result.version_sufficient = True
        return result
    except (FileNotFoundError, RuntimeError) as exc:
        result.installed = False
        result.version_sufficient = False
        result.error = f"Built-in frago-core binary not available: {exc}"
        return result


def check_tmux(
    min_version: str = DEFAULT_TMUX_MIN_VERSION,
) -> DependencyCheckResult:
    """Check tmux installation status (optional — only needed for external CLI kernels / stage)."""
    result = DependencyCheckResult(
        name="tmux",
        required_version=min_version,
        optional=True,
    )

    tmux_path = shutil.which("tmux")
    if not tmux_path:
        result.installed = False
        result.error = (
            "tmux not found — optional. Built-in frago-core runs without tmux; "
            "tmux is only needed for external CLI kernels or virtual desktop stage."
        )
        return result

    result.path = tmux_path
    try:
        version_output = subprocess.run(
            _prepare_command_for_windows(["tmux", "-V"]),
            **_get_subprocess_kwargs(),
        )
        if version_output.returncode == 0:
            raw = version_output.stdout.strip()
            parts = raw.split()
            version = parts[-1] if parts else raw
            result.installed = True
            result.version = version
            result.version_sufficient = True
        else:
            result.installed = True
            result.version = "unknown"
            result.version_sufficient = True
    except Exception:
        result.installed = True
        result.version = "unknown"
        result.version_sufficient = True

    return result


def parallel_dependency_check() -> Dict[str, DependencyCheckResult]:
    """
    Check runtime and optional dependencies in parallel.

    Required bare-machine runtime: frago-core.
    Optional external capabilities: node, tmux (claude-code skipped while disabled).

    Returns:
        Dict[str, DependencyCheckResult]: Mapping from dependency name to check result
    """
    from frago.ontology.runtime import is_kernel_disabled

    results: Dict[str, DependencyCheckResult] = {}
    claude_disabled = is_kernel_disabled("claude")

    with ThreadPoolExecutor(max_workers=4) as executor:
        # Submit check tasks
        future_to_name = {
            executor.submit(check_frago_core): "frago-core",
            executor.submit(check_node): "node",
            executor.submit(check_tmux): "tmux",
        }
        if not claude_disabled:
            future_to_name[executor.submit(check_claude_code)] = "claude-code"
        else:
            results["claude-code"] = DependencyCheckResult(
                name="claude-code",
                installed=False,
                optional=True,
                required_version=DEFAULT_CLAUDE_CODE_MIN_VERSION,
                error="Claude Code 当前已临时禁用。",
            )

        default_versions = {
            "frago-core": (DEFAULT_FRAGO_CORE_MIN_VERSION, False),
            "node": (DEFAULT_NODE_MIN_VERSION, True),
            "claude-code": (DEFAULT_CLAUDE_CODE_MIN_VERSION, True),
            "tmux": (DEFAULT_TMUX_MIN_VERSION, True),
        }

        # Collect results
        for future in as_completed(future_to_name):
            name = future_to_name[future]
            req_ver, is_opt = default_versions[name]
            try:
                results[name] = future.result()
            except Exception as e:
                # Catch any unexpected exceptions
                results[name] = DependencyCheckResult(
                    name=name,
                    installed=False,
                    error=f"Check failed: {str(e)}",
                    required_version=req_ver,
                    optional=is_opt,
                )

    return results


def get_missing_dependencies(
    results: Dict[str, DependencyCheckResult],
) -> list[str]:
    """
    Get list of dependencies that need to be installed

    Args:
        results: Return value from parallel_dependency_check()

    Returns:
        List of dependency names that need to be installed
    """
    return [name for name, result in results.items() if result.needs_install()]


def format_check_results(results: Dict[str, DependencyCheckResult]) -> str:
    """
    Format check results for display

    Args:
        results: Return value from parallel_dependency_check()

    Returns:
        Formatted string
    """
    lines = ["Dependency check results:", ""]
    for name in ["frago-core", "node", "claude-code", "tmux"]:
        if name in results:
            lines.append(f"  {results[name].display_status()}")
    return "\n".join(lines)
