"""Unified read-only bare-machine diagnostics (single source of truth).

Used by both ``frago doctor --json`` and ``GET /api/init/diagnostics`` so
neither the Tauri desktop shell nor the WebUI has to duplicate platform
probing logic.
"""

from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from frago import __version__
from frago.autostart import get_autostart_manager
from frago.compat import get_windows_subprocess_kwargs, prepare_command_for_windows
from frago.config.config_service import CONFIG_FILE as GUI_CONFIG_PATH
from frago.init.app_control import (
    SAC_ENFORCING,
    SAC_EVALUATION,
    SAC_OFF,
    smart_app_control_state,
    smart_app_control_warning,
)
from frago.init.checker import check_frago_core, check_tmux
from frago.init.config_manager import CONFIG_PATH
from frago.init.profile_manager import PROFILES_PATH
from frago.server.daemon import (
    check_port_available,
    get_server_port,
    is_server_running,
    read_server_discovery,
)

MIN_PYTHON_VERSION = (3, 13)
_INITIAL_CONFIG_PATH = CONFIG_PATH
_INITIAL_PROFILES_PATH = PROFILES_PATH
_INITIAL_GUI_CONFIG_PATH = GUI_CONFIG_PATH


def _current_frago_file(configured: Path, initial: Path, filename: str) -> Path:
    """Resolve a ~/.frago file path read-only, respecting both HOME changes and test patches."""
    if configured != initial:
        return configured
    return Path.home() / ".frago" / filename


def _probe_command_version(cmd: list[str]) -> tuple[bool, str | None, str | None]:
    """Return (found, path, version_line) without mutating system state."""
    exe = shutil.which(cmd[0])
    if not exe:
        return False, None, None
    try:
        proc = subprocess.run(
            prepare_command_for_windows(cmd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=5,
            **get_windows_subprocess_kwargs(),
        )
        if proc.returncode == 0:
            line = (proc.stdout or proc.stderr or "").strip().splitlines()
            return True, exe, (line[0].strip() if line else None)
    except Exception:
        pass
    return True, exe, None


def _check_uv() -> dict[str, Any]:
    found, path, raw_ver = _probe_command_version(["uv", "--version"])
    version = None
    if raw_ver:
        parts = raw_ver.split()
        version = parts[1] if len(parts) >= 2 and parts[0].lower() == "uv" else raw_ver
    return {
        "ok": found,
        "required": True,
        "installed": found,
        "path": path,
        "version": version,
    }


def _check_python() -> dict[str, Any]:
    vi = sys.version_info
    version_str = f"{vi.major}.{vi.minor}.{vi.micro}"
    sufficient = (vi.major, vi.minor) >= MIN_PYTHON_VERSION
    return {
        "ok": sufficient,
        "required": True,
        "version": version_str,
        "required_version": f">={MIN_PYTHON_VERSION[0]}.{MIN_PYTHON_VERSION[1]}",
        "executable": sys.executable,
    }


def _check_frago_core_section() -> dict[str, Any]:
    res = check_frago_core()
    return {
        "ok": bool(res.installed and res.version_sufficient),
        "required": True,
        "installed": res.installed,
        "version": res.version,
        "path": res.path,
        "error": res.error,
    }


def _check_profiles() -> dict[str, Any]:
    profiles_path = _current_frago_file(PROFILES_PATH, _INITIAL_PROFILES_PATH, "profiles.json")
    exists = profiles_path.exists()
    count = 0
    error = None
    if exists:
        try:
            data = json.loads(profiles_path.read_text(encoding="utf-8"))
            profiles = data.get("profiles") if isinstance(data, dict) else None
            if isinstance(profiles, list):
                count = len(profiles)
            else:
                error = "profiles.json is missing a valid 'profiles' list"
        except Exception as exc:
            error = f"Failed to parse profiles.json: {exc}"
    return {
        "ok": exists and count > 0 and error is None,
        "required": True,
        "exists": exists,
        "configured_count": count,
        "path": str(profiles_path),
        "error": error,
    }


def _check_config_files() -> dict[str, Any]:
    config_path = _current_frago_file(CONFIG_PATH, _INITIAL_CONFIG_PATH, "config.json")
    profiles_path = _current_frago_file(PROFILES_PATH, _INITIAL_PROFILES_PATH, "profiles.json")
    gui_config_path = _current_frago_file(
        GUI_CONFIG_PATH, _INITIAL_GUI_CONFIG_PATH, "gui_config.json"
    )
    frago_dir = config_path.parent
    return {
        "frago_dir": str(frago_dir),
        "frago_dir_exists": frago_dir.exists(),
        "config_exists": config_path.exists(),
        "profiles_exists": profiles_path.exists(),
        "gui_config_exists": gui_config_path.exists(),
    }


def _check_server(port: int | None = None) -> dict[str, Any]:
    target_port = port if port is not None else get_server_port()
    running, pid = is_server_running()
    discovery = read_server_discovery()
    port_free, conflict_info = check_port_available(port=target_port)

    active_port = target_port
    active_url = f"http://127.0.0.1:{target_port}"
    if discovery and (not running or discovery.get("pid") == pid):
        active_port = int(discovery["port"])
        active_url = str(discovery.get("url") or f"http://127.0.0.1:{active_port}")

    return {
        "ok": running or port_free,
        "running": running,
        "pid": pid,
        "default_port": target_port,
        "active_port": active_port if running else None,
        "url": active_url if running else None,
        "port_available": port_free,
        "port_conflict": None if (running or port_free) else conflict_info,
        "discovery": discovery,
    }


def _check_autostart() -> dict[str, Any]:
    try:
        mgr = get_autostart_manager()
        st = mgr.get_status()
        return {
            "supported": True,
            "enabled": st.enabled,
            "platform": st.platform,
            "config_path": str(st.config_path) if st.config_path else None,
            "error": st.error,
        }
    except NotImplementedError as exc:
        return {
            "supported": False,
            "enabled": False,
            "platform": platform.system(),
            "config_path": None,
            "error": str(exc),
        }
    except Exception as exc:
        return {
            "supported": False,
            "enabled": False,
            "platform": platform.system(),
            "config_path": None,
            "error": str(exc),
        }


def _check_proxy() -> dict[str, Any]:
    keys = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY")
    active: dict[str, str] = {}
    for key in keys:
        val = os.environ.get(key) or os.environ.get(key.lower())
        if val:
            active[key] = val
    return {
        "configured": bool(active),
        "env": active,
    }


def _check_cft() -> dict[str, Any]:
    cft_root = Path.home() / ".frago" / "tools" / "chrome-for-testing"
    installed = False
    binary_path: str | None = None
    try:
        from frago.browser.cft_fetch import find_installed_cft

        found = find_installed_cft()
        if found:
            installed = True
            binary_path = str(found)
    except Exception:
        if cft_root.exists():
            installed = any(cft_root.iterdir())
    return {
        "ok": True,  # Optional on-demand browser helper
        "required": False,
        "installed": installed,
        "path": binary_path,
        "root": str(cft_root),
    }


def _check_smart_app_control() -> dict[str, Any]:
    state = smart_app_control_state()
    warning = smart_app_control_warning()
    state_label = {
        None: "not_applicable",
        SAC_OFF: "off",
        SAC_ENFORCING: "enforcing",
        SAC_EVALUATION: "evaluation",
    }.get(state, f"unknown({state})")
    return {
        "ok": state != SAC_ENFORCING,
        "state": state_label,
        "raw_state": state,
        "warning": warning,
    }


def _check_apparmor_userns() -> dict[str, Any]:
    if platform.system() != "Linux":
        return {
            "ok": True,
            "applicable": False,
            "restricted": False,
            "detail": "not_applicable",
        }
    sysctl_path = Path("/proc/sys/kernel/apparmor_restrict_unprivileged_userns")
    if not sysctl_path.exists():
        return {
            "ok": True,
            "applicable": True,
            "restricted": False,
            "detail": "sysctl_absent",
        }
    try:
        val = sysctl_path.read_text(encoding="utf-8").strip()
        restricted = val == "1"
        return {
            "ok": not restricted,
            "applicable": True,
            "restricted": restricted,
            "detail": f"value={val}",
        }
    except OSError as exc:
        return {
            "ok": True,
            "applicable": True,
            "restricted": False,
            "detail": f"unreadable: {exc}",
        }


def _check_optional_tools() -> dict[str, Any]:
    from frago.ontology.runtime import is_kernel_disabled

    tmux_res = check_tmux()
    git_found, git_path, git_ver = _probe_command_version(["git", "--version"])
    node_found, node_path, node_ver = _probe_command_version(["node", "--version"])
    if is_kernel_disabled("claude"):
        claude_entry: dict[str, Any] = {
            "required": False,
            "installed": False,
            "disabled": True,
            "path": None,
            "version": None,
        }
    else:
        claude_found, claude_path, claude_ver = _probe_command_version(["claude", "--version"])
        claude_entry = {
            "required": False,
            "installed": claude_found,
            "path": claude_path,
            "version": claude_ver,
        }
    return {
        "git": {"required": False, "installed": git_found, "path": git_path, "version": git_ver},
        "tmux": {
            "required": False,
            "installed": tmux_res.installed,
            "path": tmux_res.path,
            "version": tmux_res.version,
        },
        "node": {"required": False, "installed": node_found, "path": node_path, "version": node_ver},
        "claude_code": claude_entry,
    }


def _check_kernels_readiness(cwd: str | None = None) -> dict[str, dict[str, Any]]:
    """纯只读探测全部活跃受管内核的启动前置就绪态（零磁盘写入、零外部网络请求）。"""
    from frago.agent_driver.startup_readiness import probe_all_kernels_readiness

    return probe_all_kernels_readiness(
        cwd=cwd or os.getcwd(),
        delivery_surface="native_terminal",
    )


def run_diagnostics(port: int | None = None) -> dict[str, Any]:
    """Run unified read-only bare-machine diagnostics and return JSON-ready snapshot."""
    uv_info = _check_uv()
    python_info = _check_python()
    core_info = _check_frago_core_section()
    profiles_info = _check_profiles()
    config_files_info = _check_config_files()
    server_info = _check_server(port=port)
    autostart_info = _check_autostart()
    proxy_info = _check_proxy()
    cft_info = _check_cft()
    sac_info = _check_smart_app_control()
    apparmor_info = _check_apparmor_userns()
    optional_tools = _check_optional_tools()
    kernels_readiness = _check_kernels_readiness()

    issues: list[dict[str, Any]] = []

    if not uv_info["ok"]:
        issues.append({
            "code": "UV_MISSING",
            "severity": "error",
            "summary": "未检测到 uv 工具，无法自动托管 Python 3.13 与 frago-cli 升级。",
            "remediation": "请重新运行 Frago 桌面端自举引导，或访问 https://docs.astral.sh/uv/ 安装 uv。",
        })
    if not python_info["ok"]:
        issues.append({
            "code": "PYTHON_VERSION_TOO_OLD",
            "severity": "error",
            "summary": f"当前 Python 版本为 {python_info['version']}，低于最低要求 3.13。",
            "remediation": "运行 `uv python install 3.13` 并使用 Python 3.13 重装 `frago-cli`。",
        })
    if not core_info["ok"]:
        issues.append({
            "code": "FRAGO_CORE_MISSING",
            "severity": "error",
            "summary": "未找到内置 frago-core 核心运行时二进制。",
            "remediation": "重新安装当前平台对应的 frago-cli 包：uv tool install --python 3.13 --force frago-cli。",
        })
    if not sac_info["ok"]:
        issues.append({
            "code": "WINDOWS_SMART_APP_CONTROL",
            "severity": "warning",
            "summary": "Windows Smart App Control 处于强制拦截模式，可能静默阻止未签名启动器。",
            "remediation": "桌面端将优先通过 pythonw.exe 模块入口拉起服务；如 CLI 仍受阻，请检查 Windows 安全中心 > 应用和浏览器控制 > 智能应用控制。",
        })
    if apparmor_info["applicable"] and apparmor_info["restricted"]:
        issues.append({
            "code": "LINUX_APPARMOR_USERNS",
            "severity": "warning",
            "summary": "Ubuntu/Linux AppArmor 限制了非特权 userns，可能影响内嵌浏览器（Chrome for Testing）沙箱。",
            "remediation": "仅当使用浏览器自动化能力遇到沙箱报错时，按官方文档为 Chrome for Testing 配置 AppArmor profile。",
        })
    if not server_info["running"] and not server_info["port_available"]:
        issues.append({
            "code": "DEFAULT_PORT_OCCUPIED",
            "severity": "warning",
            "summary": f"默认端口 {server_info['default_port']} 被 {server_info['port_conflict']} 占用。",
            "remediation": "运行 `frago server start` 时会自动漂移到相邻空闲端口并写入 ~/.frago/run/server.json，无需手动强杀。",
        })
    if not profiles_info["ok"]:
        issues.append({
            "code": "PROFILES_NOT_CONFIGURED",
            "severity": "info",
            "summary": "尚未配置模型通道（profiles.json 未就绪），需完成首次引导。",
            "remediation": "打开 Frago 驾驶舱，按首启引导填入一个可用模型 API Key 并实测连通即可开始使用。",
        })

    has_error = any(i["severity"] == "error" for i in issues)
    has_warning = any(i["severity"] == "warning" for i in issues)
    ready_for_first_run = bool(python_info["ok"] and core_info["ok"])

    if has_error:
        overall_status = "error"
    elif not profiles_info["ok"]:
        overall_status = "needs_setup"
    elif has_warning:
        overall_status = "degraded"
    else:
        overall_status = "healthy"

    return {
        "schema_version": 1,
        "checked_at": datetime.now(UTC).isoformat(),
        "platform": {
            "system": platform.system(),
            "release": platform.release(),
            "machine": platform.machine(),
        },
        "frago_version": __version__,
        "overall_status": overall_status,
        "ready_for_first_run": ready_for_first_run,
        "checks": {
            "uv": uv_info,
            "python": python_info,
            "frago_core": core_info,
            "profiles": profiles_info,
            "config_files": config_files_info,
            "server": server_info,
            "autostart": autostart_info,
            "proxy": proxy_info,
            "cft": cft_info,
            "smart_app_control": sac_info,
            "apparmor_userns": apparmor_info,
            "optional_tools": optional_tools,
        },
        "kernels_readiness": kernels_readiness,
        "issues": issues,
    }
