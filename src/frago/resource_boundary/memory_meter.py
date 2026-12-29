"""Cross-platform Frago self-memory meter with process-lineage external-tool truncation.

Accounting rules (PM-RELEASE-20261229-RESOURCE-BOUNDARY-P1P2-1):
- macOS: kernel true physical footprint `ri_phys_footprint` via `libSystem` `proc_pid_rusage(RUSAGE_INFO_V4)`.
- Linux: PSS + Private Swap via `/proc/<pid>/smaps_rollup` (fallback `psutil.memory_full_info`).
- Windows: Private Working Set (`uss` / `private`) via `psutil.memory_full_info`.
- Soft limit defaults to 60% of host physical RAM (`max(3, floor(total_gib / 4))` L0 concurrency cap).
- Included in Frago self-memory:
  1. `server_daemon`: `frago.server.runner` / `frago server`
  2. `extension_daemon`: `frago extension daemon` / `native-host`
  3. `short_cli_hook`: `frago-hook` / `frago.cli.agy_hook` / short-lived `frago` CLI
  4. `async_dispatch_watcher`: legacy `frago.session.async_dispatch` watcher subprocesses
  5. `channel_daemon`: Feishu / external channel stream subprocesses (e.g. `feishu_stream_messages`)
  6. `managed_agent_harness`: `frago-agent-*` tmux pane kernels (`claude`/`codex`/`opencode`/`agy`/`frago-core`)
     and their direct runtime processes, STRICTLY truncating external tool subtrees
  7. `managed_cft_browser`: `Chrome for Testing` launched against Frago's dedicated CfT profile
     (`~/.frago/profiles/cft/...`), STRICTLY excluding user daily browsers (Chrome/Edge/Brave/Safari/etc.)
- Excluded (tracked separately as `external_driven` for diagnostics):
  compilers (`cargo`/`rustc`/`tsc`/`vite`/`clang`/`gcc`), containers (`docker`/`orbstack`),
  media/3D tools (`ffmpeg`/`blender`), local LLM engines (`ollama`), user daily browsers & office apps.
"""

from __future__ import annotations

import contextlib
import ctypes
import logging
import os
import subprocess
import sys
import time
from collections import deque
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from frago.ontology.runtime import (
    HOST_RESOURCE_BOUNDARY_POLICY_DEFAULTS,
    compute_l0_concurrency_limit,
)

logger = logging.getLogger(__name__)

# macOS libproc rusage_info_v4 struct (exact ABI layout matching <sys/resource.h>)
_RUSAGE_INFO_V4 = 4


class _RUsageInfoV4(ctypes.Structure):
    _fields_ = [
        ("ri_uuid", ctypes.c_uint8 * 16),
        ("ri_user_time", ctypes.c_uint64),
        ("ri_system_time", ctypes.c_uint64),
        ("ri_pkg_idle_wkups", ctypes.c_uint64),
        ("ri_interrupt_wkups", ctypes.c_uint64),
        ("ri_pageins", ctypes.c_uint64),
        ("ri_wired_size", ctypes.c_uint64),
        ("ri_resident_size", ctypes.c_uint64),
        ("ri_phys_footprint", ctypes.c_uint64),
        ("ri_proc_start_abstime", ctypes.c_uint64),
        ("ri_proc_exit_abstime", ctypes.c_uint64),
        ("ri_child_user_time", ctypes.c_uint64),
        ("ri_child_system_time", ctypes.c_uint64),
        ("ri_child_pkg_idle_wkups", ctypes.c_uint64),
        ("ri_child_interrupt_wkups", ctypes.c_uint64),
        ("ri_child_pageins", ctypes.c_uint64),
        ("ri_child_elapsed_abstime", ctypes.c_uint64),
        ("ri_diskio_bytesread", ctypes.c_uint64),
        ("ri_diskio_byteswritten", ctypes.c_uint64),
        ("ri_cpu_time_qos_default", ctypes.c_uint64),
        ("ri_cpu_time_qos_maintenance", ctypes.c_uint64),
        ("ri_cpu_time_qos_background", ctypes.c_uint64),
        ("ri_cpu_time_qos_utility", ctypes.c_uint64),
        ("ri_cpu_time_qos_legacy", ctypes.c_uint64),
        ("ri_cpu_time_qos_user_initiated", ctypes.c_uint64),
        ("ri_cpu_time_qos_user_interactive", ctypes.c_uint64),
        ("ri_billed_system_time", ctypes.c_uint64),
        ("ri_serviced_system_time", ctypes.c_uint64),
        ("ri_logical_writes", ctypes.c_uint64),
        ("ri_lifetime_max_phys_footprint", ctypes.c_uint64),
        ("ri_instructions", ctypes.c_uint64),
        ("ri_cycles", ctypes.c_uint64),
        ("ri_billed_energy", ctypes.c_uint64),
        ("ri_serviced_energy", ctypes.c_uint64),
        ("ri_interval_max_phys_footprint", ctypes.c_uint64),
        ("ri_runnable_time", ctypes.c_uint64),
    ]


_LIBSYSTEM: Any | None = None
_LIBSYSTEM_INIT = False


def _get_darwin_libsystem() -> Any | None:
    global _LIBSYSTEM, _LIBSYSTEM_INIT
    if _LIBSYSTEM_INIT:
        return _LIBSYSTEM
    _LIBSYSTEM_INIT = True
    if sys.platform != "darwin":
        return None
    try:
        lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        lib.proc_pid_rusage.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
        lib.proc_pid_rusage.restype = ctypes.c_int
        lib.sysctlbyname.argtypes = [
            ctypes.c_char_p,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_size_t),
            ctypes.c_void_p,
            ctypes.c_size_t,
        ]
        lib.sysctlbyname.restype = ctypes.c_int
        _LIBSYSTEM = lib
    except OSError:
        _LIBSYSTEM = None
    return _LIBSYSTEM


def get_darwin_phys_footprint(pid: int) -> int | None:
    """Query macOS kernel true physical footprint (`ri_phys_footprint`) in bytes."""
    if pid <= 0 or sys.platform != "darwin":
        return None
    lib = _get_darwin_libsystem()
    if lib is None:
        return None
    info = _RUsageInfoV4()
    try:
        rc = int(lib.proc_pid_rusage(int(pid), _RUSAGE_INFO_V4, ctypes.byref(info)))
    except Exception:
        return None
    if rc != 0:
        return None
    return int(info.ri_phys_footprint)


def get_darwin_vm_pressure_level() -> int:
    """Read macOS `kern.memorystatus_vm_pressure_level` (1=normal, 2=warn, 4=critical)."""
    if sys.platform != "darwin":
        return 1
    lib = _get_darwin_libsystem()
    if lib is not None:
        val = ctypes.c_int(1)
        size = ctypes.c_size_t(ctypes.sizeof(val))
        with contextlib.suppress(Exception):
            rc = int(
                lib.sysctlbyname(
                    b"kern.memorystatus_vm_pressure_level",
                    ctypes.byref(val),
                    ctypes.byref(size),
                    None,
                    0,
                )
            )
            if rc == 0:
                return int(val.value)
    with contextlib.suppress(Exception):
        out = subprocess.check_output(
            ["sysctl", "-n", "kern.memorystatus_vm_pressure_level"],
            text=True,
            timeout=2.0,
        ).strip()
        return int(out)
    return 1


def _get_linux_pss_plus_swap(pid: int) -> int | None:
    smaps = Path(f"/proc/{pid}/smaps_rollup")
    try:
        text = smaps.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    pss_kb = 0
    swap_pss_kb = 0
    swap_kb = 0
    found = False
    for line in text.splitlines():
        if line.startswith("Pss:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                pss_kb = int(parts[1])
                found = True
        elif line.startswith("SwapPss:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                swap_pss_kb = int(parts[1])
                found = True
        elif line.startswith("Swap:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                swap_kb = int(parts[1])
                found = True
    if not found:
        return None
    return (pss_kb + (swap_pss_kb if swap_pss_kb > 0 else swap_kb)) * 1024


def get_process_memory_bytes(pid: int, *, platform_name: str | None = None) -> int | None:
    """Return platform-authoritative process physical memory footprint in bytes."""
    plat = platform_name or sys.platform
    if pid <= 0:
        return None
    if plat == "darwin":
        return get_darwin_phys_footprint(pid)
    if plat.startswith("linux"):
        val = _get_linux_pss_plus_swap(pid)
        if val is not None:
            return val
    try:
        import psutil

        proc = psutil.Process(pid)
        mfull = proc.memory_full_info()
        if plat.startswith("linux"):
            pss = getattr(mfull, "pss", None)
            swap = getattr(mfull, "swap", 0) or 0
            if pss is not None:
                return int(pss) + int(swap)
            return int(getattr(mfull, "uss", mfull.rss))
        if plat == "win32":
            priv = getattr(mfull, "private", None)
            uss = getattr(mfull, "uss", None)
            return int(uss if uss is not None else (priv if priv is not None else mfull.rss))
        return int(getattr(mfull, "uss", mfull.rss))
    except Exception:
        return None


# ============================================================================
# Process-lineage attribution & external tool subtree truncation
# ============================================================================

SELF_MEMORY_CATEGORIES: tuple[str, ...] = (
    "server_daemon",
    "extension_daemon",
    "short_cli_hook",
    "async_dispatch_watcher",
    "channel_daemon",
    "managed_agent_harness",
    "managed_cft_browser",
)

SHELL_NAMES: frozenset[str] = frozenset(
    {
        "zsh",
        "bash",
        "sh",
        "fish",
        "dash",
        "ksh",
        "tcsh",
        "csh",
        "login",
        "nu",
        "xonsh",
        "pwsh",
    }
)

AGENT_KERNEL_NAMES: frozenset[str] = frozenset(
    {
        "claude",
        "codex",
        "opencode",
        "agy",
        "frago-core",
        "node",
        "bun",
        "language_server_macos_arm",
        "language_server_macos_x64",
        "language_server_linux_x64",
        "language_server_linux_arm64",
    }
)

#: External build/container/media/model tools whose subtrees MUST be truncated from Frago self-memory.
EXTERNAL_TOOL_EXACT_NAMES: frozenset[str] = frozenset(
    {
        "cargo",
        "rustc",
        "rust-analyzer",
        "clippy-driver",
        "cc",
        "clang",
        "clang++",
        "gcc",
        "g++",
        "ld",
        "lld",
        "ld64.lld",
        "make",
        "gmake",
        "cmake",
        "ninja",
        "bazel",
        "gradle",
        "mvn",
        "go",
        "gofmt",
        "tsc",
        "esbuild",
        "swc",
        "webpack",
        "vite",
        "rollup",
        "turbo",
        "next",
        "pytest",
        "jest",
        "vitest",
        "playwright",
        "npm",
        "pnpm",
        "yarn",
        "docker",
        "dockerd",
        "containerd",
        "orbstack",
        "orb",
        "orbstack helper",
        "qemu-system-aarch64",
        "qemu-system-x86_64",
        "limactl",
        "vzlinux",
        "ffmpeg",
        "ffprobe",
        "blender",
        "ollama",
        "llama-server",
        "llama-cli",
        "xcodebuild",
        "swiftc",
        "swift",
        "javac",
        "java",
    }
)

EXTERNAL_TOOL_PREFIXES: tuple[str, ...] = (
    "com.docker.",
    "orbstack",
    "qemu-",
    "cargo-",
    "rustc",
    "mlx",
)

EXTERNAL_CMDLINE_SUBSTRINGS: tuple[str, ...] = (
    "/orbstack.app/",
    "/docker.app/",
    "/blender.app/",
    "/ollama.app/",
    "vite/bin/vite",
    "typescript/bin/tsc",
    "esbuild",
    "webpack",
    "rollup",
    "vitest",
    "pytest",
    "playwright",
)

USER_DAILY_BROWSER_PROFILE_MARKERS: tuple[str, ...] = (
    "/library/application support/google/chrome",
    "/library/application support/microsoft edge",
    "/library/application support/bravesoftware",
    "/library/application support/vivaldi",
    "/library/application support/arc",
    "/.config/google-chrome",
    "/.config/microsoft-edge",
    "/.config/bravesoftware",
    "/.config/chromium",
    "\\google\\chrome\\user data",
    "\\microsoft\\edge\\user data",
)


@dataclass(frozen=True)
class ProcessRecord:
    """Single OS process snapshot for lineage attribution."""

    pid: int
    ppid: int
    name: str
    cmdline: tuple[str, ...] = ()
    exe: str = ""
    memory_bytes: int = 0


@dataclass(frozen=True)
class MemoryCategoryBreakdown:
    """Aggregated memory and process count for one attribution category."""

    bytes_used: int = 0
    process_count: int = 0
    pids: tuple[int, ...] = ()

    @property
    def mib(self) -> float:
        return self.bytes_used / (1024.0 * 1024.0)

    @property
    def gib(self) -> float:
        return self.bytes_used / float(1024**3)

    def to_dict(self) -> dict[str, Any]:
        return {
            "bytes": self.bytes_used,
            "mib": round(self.mib, 2),
            "gib": round(self.gib, 3),
            "process_count": self.process_count,
            "pids": list(self.pids),
        }


@dataclass(frozen=True)
class HostMemorySnapshot:
    """Authoritative point-in-time memory & pressure snapshot."""

    sampled_at: float
    platform_name: str
    memory_metric: str
    total_memory_bytes: int
    soft_limit_ratio: float
    frago_self_bytes: int
    external_driven_bytes: int
    host_available_bytes: int
    host_swap_total_bytes: int
    host_swap_used_bytes: int
    macos_pressure_level: int = 1
    frago_breakdown: Mapping[str, MemoryCategoryBreakdown] = field(default_factory=dict)
    external_breakdown: Mapping[str, MemoryCategoryBreakdown] = field(default_factory=dict)
    cft_browser_pids: tuple[int, ...] = ()
    cft_browser_bytes: int = 0

    @property
    def total_memory_gib(self) -> float:
        return self.total_memory_bytes / float(1024**3) if self.total_memory_bytes > 0 else 0.0

    @property
    def soft_limit_bytes(self) -> int:
        return int(self.total_memory_bytes * self.soft_limit_ratio)

    @property
    def soft_limit_gib(self) -> float:
        return self.soft_limit_bytes / float(1024**3)

    @property
    def frago_self_ratio(self) -> float:
        if self.total_memory_bytes <= 0:
            return 0.0
        return self.frago_self_bytes / float(self.total_memory_bytes)

    @property
    def frago_self_gib(self) -> float:
        return self.frago_self_bytes / float(1024**3)

    @property
    def external_driven_gib(self) -> float:
        return self.external_driven_bytes / float(1024**3)

    @property
    def host_free_ratio(self) -> float:
        if self.total_memory_bytes <= 0:
            return 1.0
        return max(0.0, min(1.0, self.host_available_bytes / float(self.total_memory_bytes)))

    @property
    def host_swap_used_ratio(self) -> float:
        if self.host_swap_total_bytes <= 0:
            return 0.0
        return max(0.0, min(1.0, self.host_swap_used_bytes / float(self.host_swap_total_bytes)))

    @property
    def l0_concurrency_limit(self) -> int:
        return compute_l0_concurrency_limit(self.total_memory_gib)

    @property
    def host_pressure_warning(self) -> bool:
        swap_warn = float(HOST_RESOURCE_BOUNDARY_POLICY_DEFAULTS.get("host_swap_warning_ratio", 0.80))
        free_warn = float(HOST_RESOURCE_BOUNDARY_POLICY_DEFAULTS.get("host_free_warning_ratio", 0.20))
        return (
            self.host_swap_used_ratio >= swap_warn
            or self.host_free_ratio <= free_warn
            or self.macos_pressure_level >= 2
        )

    @property
    def host_pressure_critical(self) -> bool:
        swap_crit = float(HOST_RESOURCE_BOUNDARY_POLICY_DEFAULTS.get("host_swap_critical_ratio", 0.90))
        free_crit = float(HOST_RESOURCE_BOUNDARY_POLICY_DEFAULTS.get("host_free_critical_ratio", 0.10))
        return self.macos_pressure_level >= 4 or (
            self.host_swap_used_ratio >= swap_crit and self.host_free_ratio <= free_crit
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "sampled_at": self.sampled_at,
            "platform": self.platform_name,
            "memory_metric": self.memory_metric,
            "total_memory_bytes": self.total_memory_bytes,
            "total_memory_gib": round(self.total_memory_gib, 3),
            "soft_limit_ratio": self.soft_limit_ratio,
            "soft_limit_bytes": self.soft_limit_bytes,
            "soft_limit_gib": round(self.soft_limit_gib, 3),
            "l0_concurrency_limit": self.l0_concurrency_limit,
            "frago_self_bytes": self.frago_self_bytes,
            "frago_self_gib": round(self.frago_self_gib, 3),
            "frago_self_ratio": round(self.frago_self_ratio, 4),
            "frago_self_pct": round(self.frago_self_ratio * 100.0, 2),
            "external_driven_bytes": self.external_driven_bytes,
            "external_driven_gib": round(self.external_driven_gib, 3),
            "host_available_bytes": self.host_available_bytes,
            "host_free_ratio": round(self.host_free_ratio, 4),
            "host_swap_total_bytes": self.host_swap_total_bytes,
            "host_swap_used_bytes": self.host_swap_used_bytes,
            "host_swap_used_ratio": round(self.host_swap_used_ratio, 4),
            "macos_pressure_level": self.macos_pressure_level,
            "host_pressure_warning": self.host_pressure_warning,
            "host_pressure_critical": self.host_pressure_critical,
            "cft_browser_pids": list(self.cft_browser_pids),
            "cft_browser_bytes": self.cft_browser_bytes,
            "frago_breakdown": {k: v.to_dict() for k, v in self.frago_breakdown.items()},
            "external_breakdown": {k: v.to_dict() for k, v in self.external_breakdown.items()},
        }


def _norm_comm(name: str) -> str:
    return os.path.basename(str(name or "").strip()).lstrip("-").lower()


def _cmd_str(proc: ProcessRecord) -> str:
    if proc.cmdline:
        return " ".join(proc.cmdline)
    return proc.exe or proc.name


def _extract_user_data_dir(cmdline: Sequence[str]) -> str | None:
    for idx, arg in enumerate(cmdline):
        if arg.startswith("--user-data-dir="):
            return arg.split("=", 1)[1].strip()
        if arg == "--user-data-dir" and idx + 1 < len(cmdline):
            return cmdline[idx + 1].strip()
    return None


def _is_under_path(candidate: str, root: str) -> bool:
    if not candidate or not root:
        return False
    c_norm = os.path.normpath(os.path.expanduser(candidate)).lower()
    r_norm = os.path.normpath(os.path.expanduser(root)).lower()
    return c_norm == r_norm or c_norm.startswith(r_norm + os.sep)


def _is_user_daily_browser_profile(udd: str | None) -> bool:
    if not udd:
        return False
    low = os.path.expanduser(udd).lower().replace("\\", "/")
    return any(marker.replace("\\", "/") in low for marker in USER_DAILY_BROWSER_PROFILE_MARKERS)


def is_managed_cft_process(
    proc: ProcessRecord,
    *,
    managed_cft_profile_dir: Path | str | None = None,
    cft_tools_root: Path | str | None = None,
) -> bool:
    """Return True iff `proc` is a Frago-managed Chrome for Testing process (NEVER user daily Chrome)."""
    cft_profile = str(
        managed_cft_profile_dir
        if managed_cft_profile_dir is not None
        else (Path.home() / ".frago" / "profiles" / "cft")
    )
    cft_tools = str(
        cft_tools_root
        if cft_tools_root is not None
        else (Path.home() / ".frago" / "tools" / "chrome-for-testing")
    )
    udd = _extract_user_data_dir(proc.cmdline)
    if _is_user_daily_browser_profile(udd):
        return False
    if udd and _is_under_path(udd, cft_profile):
        return True

    # Secondary check: binary lives inside ~/.frago/tools/chrome-for-testing/ and not bound to user profile
    exe_or_cmd0 = proc.exe or (proc.cmdline[0] if proc.cmdline else "")
    if exe_or_cmd0 and _is_under_path(exe_or_cmd0, cft_tools):
        return True
    cmd_low = _cmd_str(proc).lower()
    if "chrome-for-testing" in cmd_low and ".frago" in cmd_low:
        return True
    return False


def _classify_frago_control_plane(proc: ProcessRecord) -> str | None:
    """Classify Frago control-plane / infrastructure processes directly from argv."""
    cmd = _cmd_str(proc)
    low = cmd.lower()
    comm = _norm_comm(proc.name)

    if "frago.server.runner" in low or "frago.server.app" in low or (
        "frago.cli.main" in low and " server" in low
    ):
        return "server_daemon"
    if "frago.session.async_dispatch" in low:
        return "async_dispatch_watcher"
    if "frago.cli.main" in low and (" extension daemon" in low or " extension native-host" in low):
        return "extension_daemon"
    if "native_host_launcher" in low:
        return "extension_daemon"
    if "feishu_stream_messages" in low and "recipe.py" in low:
        return "channel_daemon"
    if comm == "frago-hook" or "frago.cli.agy_hook" in low or (
        "frago-core" in low and "--mode hook" in low
    ):
        return "short_cli_hook"
    if "frago.cli.main" in low or (comm == "frago" and "frago" in low):
        return "short_cli_hook"
    return None


def _external_tool_category(proc: ProcessRecord) -> str | None:
    """Identify external tools (compilers, containers, media/3D, local LLMs) to exclude."""
    comm = _norm_comm(proc.name)
    low = _cmd_str(proc).lower()

    # Never misclassify Frago's own control-plane commands as external tools
    if _classify_frago_control_plane(proc) is not None:
        return None
    if comm == "frago-core" and "--mode agent" in low:
        return None

    if comm in EXTERNAL_TOOL_EXACT_NAMES or any(comm.startswith(p) for p in EXTERNAL_TOOL_PREFIXES):
        if comm in {"docker", "dockerd", "containerd", "orbstack", "orb", "orbstack helper", "limactl", "vzlinux"} or comm.startswith(("com.docker.", "orbstack", "qemu-")):
            return "container_vm"
        if comm in {"ffmpeg", "ffprobe", "blender"}:
            return "media_3d"
        if comm in {"ollama", "llama-server", "llama-cli"} or comm.startswith("mlx"):
            return "local_llm"
        return "build_toolchain"

    if any(marker in low for marker in EXTERNAL_CMDLINE_SUBSTRINGS):
        if "/orbstack.app/" in low or "/docker.app/" in low:
            return "container_vm"
        if "/blender.app/" in low:
            return "media_3d"
        if "/ollama.app/" in low:
            return "local_llm"
        return "build_toolchain"

    return None


def _is_agent_spawned_command_shell(proc: ProcessRecord) -> bool:
    """Detect non-interactive command shells (`zsh -c ...` / `bash -c ...` / `sh -c ...`) spawned by an agent."""
    comm = _norm_comm(proc.name)
    if comm not in SHELL_NAMES:
        return False
    args = list(proc.cmdline[1:]) if len(proc.cmdline) > 1 else []
    for a in args:
        if a in ("-c", "-lc", "-cl", "-ec", "-ce"):
            return True
        if a.startswith("-") and "c" in a[1:] and not a.startswith("--"):
            return True
    return False


def _is_coreagent_managed_process(proc: ProcessRecord) -> bool:
    low = _cmd_str(proc).lower()
    comm = _norm_comm(proc.name)
    return comm == "frago-core" and "--mode agent" in low


def _is_agent_kernel_runtime(proc: ProcessRecord) -> bool:
    comm = _norm_comm(proc.name)
    if comm in AGENT_KERNEL_NAMES:
        return True
    low = _cmd_str(proc).lower()
    if any(tok in low for tok in ("antigravity", "claude-code", "@anthropic-ai/claude", "codex", "opencode")):
        return True
    return False


def _mark_subtree_external(
    root_pid: int,
    *,
    by_pid: Mapping[int, ProcessRecord],
    children_map: Mapping[int, list[int]],
    external_cat: str,
    assigned_self: Mapping[int, str],
    assigned_external: dict[int, str],
) -> None:
    """Attribute `root_pid` and all its descendants (except Frago control plane) to external tools."""
    queue: deque[int] = deque([root_pid])
    while queue:
        pid = queue.popleft()
        if pid in assigned_self or pid in assigned_external:
            continue
        proc = by_pid.get(pid)
        if proc is None:
            continue
        # If a command shell invokes a short-lived `frago` CLI, keep the CLI in Frago self-memory
        if _classify_frago_control_plane(proc) is not None:
            continue
        assigned_external[pid] = external_cat
        for child_pid in children_map.get(pid, ()):
            queue.append(child_pid)


def classify_process_snapshot(
    processes: Iterable[ProcessRecord],
    *,
    total_memory_bytes: int,
    host_available_bytes: int,
    host_swap_total_bytes: int = 0,
    host_swap_used_bytes: int = 0,
    macos_pressure_level: int = 1,
    tmux_harness_pids: Iterable[int] = (),
    managed_cft_profile_dir: Path | str | None = None,
    cft_tools_root: Path | str | None = None,
    soft_limit_ratio: float | None = None,
    platform_name: str | None = None,
    sampled_at: float | None = None,
) -> HostMemorySnapshot:
    """Pure process-tree attribution engine (fully unit-testable with synthetic process tables)."""
    plat = platform_name or sys.platform
    metric = (
        str(HOST_RESOURCE_BOUNDARY_POLICY_DEFAULTS.get("macos_memory_metric", "phys_footprint"))
        if plat == "darwin"
        else (
            str(HOST_RESOURCE_BOUNDARY_POLICY_DEFAULTS.get("linux_memory_metric", "pss_plus_private_swap"))
            if plat.startswith("linux")
            else str(HOST_RESOURCE_BOUNDARY_POLICY_DEFAULTS.get("windows_memory_metric", "private_working_set"))
        )
    )
    eff_soft = float(
        soft_limit_ratio
        if soft_limit_ratio is not None
        else HOST_RESOURCE_BOUNDARY_POLICY_DEFAULTS.get("soft_memory_ratio", 0.60)
    )

    by_pid: dict[int, ProcessRecord] = {}
    children_map: dict[int, list[int]] = {}
    for p in processes:
        by_pid[p.pid] = p
        children_map.setdefault(p.ppid, []).append(p.pid)

    assigned_self: dict[int, str] = {}
    assigned_external: dict[int, str] = {}

    # Pass 1: Direct Frago control-plane / infrastructure roots
    for pid, proc in by_pid.items():
        cat = _classify_frago_control_plane(proc)
        if cat is not None:
            assigned_self[pid] = cat
            # Legacy Feishu stream subprocesses are wrapped by `uv run`; attribute the wrapper parent too
            if cat == "channel_daemon" and proc.ppid in by_pid:
                parent = by_pid[proc.ppid]
                p_comm = _norm_comm(parent.name)
                if p_comm == "uv" and "feishu_stream_messages" in _cmd_str(parent).lower():
                    assigned_self.setdefault(parent.pid, "channel_daemon")

    # Pass 2: Frago-managed Chrome for Testing (dedicated CfT profile only; NEVER user daily Chrome)
    cft_roots: list[int] = []
    for pid, proc in by_pid.items():
        if pid in assigned_self:
            continue
        if is_managed_cft_process(
            proc,
            managed_cft_profile_dir=managed_cft_profile_dir,
            cft_tools_root=cft_tools_root,
        ):
            cft_roots.append(pid)

    cft_queue: deque[int] = deque(cft_roots)
    while cft_queue:
        pid = cft_queue.popleft()
        if pid in assigned_self:
            continue
        proc = by_pid.get(pid)
        if proc is None:
            continue
        # Double-guard: if a descendant somehow targets a user daily profile, never count it
        if _is_user_daily_browser_profile(_extract_user_data_dir(proc.cmdline)):
            continue
        assigned_self[pid] = "managed_cft_browser"
        for child_pid in children_map.get(pid, ()):
            cft_queue.append(child_pid)

    # Pass 3: Managed agent harnesses (tmux `frago-agent-*` panes + resident `frago-core --mode agent`)
    harness_roots: set[int] = {int(p) for p in tmux_harness_pids if int(p) in by_pid}
    for pid, proc in by_pid.items():
        if _is_coreagent_managed_process(proc):
            harness_roots.add(pid)

    # BFS through each harness root with strict external-tool & command-subshell truncation
    for root_pid in sorted(harness_roots):
        # tuple: (pid, inside_kernel_process)
        q: deque[tuple[int, bool]] = deque([(root_pid, False)])
        visited: set[int] = set()
        while q:
            pid, under_kernel = q.popleft()
            if pid in visited or pid in assigned_external:
                continue
            visited.add(pid)
            proc = by_pid.get(pid)
            if proc is None:
                continue
            if pid in assigned_self:
                # Still allow traversing down if already tagged managed_agent_harness
                if assigned_self[pid] != "managed_agent_harness":
                    continue
            else:
                ext_cat = _external_tool_category(proc)
                if ext_cat is not None:
                    _mark_subtree_external(
                        pid,
                        by_pid=by_pid,
                        children_map=children_map,
                        external_cat=ext_cat,
                        assigned_self=assigned_self,
                        assigned_external=assigned_external,
                    )
                    continue

                # Non-interactive command shell spawned by an agent kernel (`zsh -c "cargo build"` etc.)
                # -> truncate the entire driven command subtree as external task occupancy
                if under_kernel and _is_agent_spawned_command_shell(proc):
                    _mark_subtree_external(
                        pid,
                        by_pid=by_pid,
                        children_map=children_map,
                        external_cat="agent_driven_command",
                        assigned_self=assigned_self,
                        assigned_external=assigned_external,
                    )
                    continue

                # Non-kernel arbitrary subprocess spawned directly by an agent kernel (e.g. direct exec of python/java)
                if under_kernel and not _is_agent_kernel_runtime(proc) and _norm_comm(proc.name) not in SHELL_NAMES:
                    _mark_subtree_external(
                        pid,
                        by_pid=by_pid,
                        children_map=children_map,
                        external_cat="agent_driven_command",
                        assigned_self=assigned_self,
                        assigned_external=assigned_external,
                    )
                    continue

                assigned_self[pid] = "managed_agent_harness"

            now_under_kernel = under_kernel or _is_agent_kernel_runtime(proc)
            for child_pid in children_map.get(pid, ()):
                q.append((child_pid, now_under_kernel))

    # Pass 4: Standalone host-wide external tools (for diagnostic comparison only; excluded from self-memory)
    for pid, proc in by_pid.items():
        if pid in assigned_self or pid in assigned_external:
            continue
        ext_cat = _external_tool_category(proc)
        if ext_cat is not None:
            _mark_subtree_external(
                pid,
                by_pid=by_pid,
                children_map=children_map,
                external_cat=ext_cat,
                assigned_self=assigned_self,
                assigned_external=assigned_external,
            )

    # Aggregate breakdowns
    self_buckets: dict[str, list[ProcessRecord]] = {k: [] for k in SELF_MEMORY_CATEGORIES}
    for pid, cat in assigned_self.items():
        proc = by_pid.get(pid)
        if proc is not None:
            self_buckets.setdefault(cat, []).append(proc)

    ext_buckets: dict[str, list[ProcessRecord]] = {}
    for pid, cat in assigned_external.items():
        proc = by_pid.get(pid)
        if proc is not None:
            ext_buckets.setdefault(cat, []).append(proc)

    frago_breakdown = {
        cat: MemoryCategoryBreakdown(
            bytes_used=sum(max(0, p.memory_bytes) for p in items),
            process_count=len(items),
            pids=tuple(sorted(p.pid for p in items)),
        )
        for cat, items in self_buckets.items()
    }
    external_breakdown = {
        cat: MemoryCategoryBreakdown(
            bytes_used=sum(max(0, p.memory_bytes) for p in items),
            process_count=len(items),
            pids=tuple(sorted(p.pid for p in items)),
        )
        for cat, items in sorted(ext_buckets.items())
    }

    frago_self_bytes = sum(b.bytes_used for b in frago_breakdown.values())
    external_driven_bytes = sum(b.bytes_used for b in external_breakdown.values())
    cft_b = frago_breakdown.get("managed_cft_browser", MemoryCategoryBreakdown())

    return HostMemorySnapshot(
        sampled_at=float(sampled_at) if sampled_at is not None else time.time(),
        platform_name=plat,
        memory_metric=metric,
        total_memory_bytes=max(0, int(total_memory_bytes)),
        soft_limit_ratio=eff_soft,
        frago_self_bytes=frago_self_bytes,
        external_driven_bytes=external_driven_bytes,
        host_available_bytes=max(0, int(host_available_bytes)),
        host_swap_total_bytes=max(0, int(host_swap_total_bytes)),
        host_swap_used_bytes=max(0, int(host_swap_used_bytes)),
        macos_pressure_level=int(macos_pressure_level),
        frago_breakdown=frago_breakdown,
        external_breakdown=external_breakdown,
        cft_browser_pids=cft_b.pids,
        cft_browser_bytes=cft_b.bytes_used,
    )


def _discover_frago_tmux_pane_pids() -> list[int]:
    """Enumerate pane PIDs of all live `frago-agent-*` tmux sessions (respects `FRAGO_TMUX_SOCKET`)."""
    try:
        from frago.agent_driver.tmux_cmd import build_tmux_argv

        argv = build_tmux_argv("list-panes", "-a", "-F", "#{session_name}\t#{pane_pid}")
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )
        if proc.returncode != 0:
            return []
        pids: list[int] = []
        for line in proc.stdout.splitlines():
            parts = line.strip().split("\t")
            if len(parts) < 2:
                continue
            if not parts[0].startswith("frago-agent-"):
                continue
            with contextlib.suppress(ValueError):
                pid = int(parts[1])
                if pid > 0:
                    pids.append(pid)
        return pids
    except Exception:
        return []


def sample_host_memory(
    *,
    managed_cft_profile_dir: Path | str | None = None,
    cft_tools_root: Path | str | None = None,
    soft_limit_ratio: float | None = None,
    include_tmux_discovery: bool = True,
) -> HostMemorySnapshot:
    """Live-sample current host RAM, swap, macOS VM pressure, and Frago self-memory tree."""
    import psutil

    vm = psutil.virtual_memory()
    sw = psutil.swap_memory()
    pressure_level = get_darwin_vm_pressure_level() if sys.platform == "darwin" else 1
    tmux_pids = _discover_frago_tmux_pane_pids() if include_tmux_discovery else []

    records: list[ProcessRecord] = []
    for proc in psutil.process_iter(["pid", "ppid", "name", "cmdline", "exe"]):
        try:
            info = proc.info
            pid = int(info["pid"])
            ppid = int(info.get("ppid") or 0)
            name = str(info.get("name") or "")
            raw_cmd = info.get("cmdline")
            cmdline = tuple(str(x) for x in raw_cmd) if isinstance(raw_cmd, (list, tuple)) else ()
            exe = str(info.get("exe") or "")
            mem = get_process_memory_bytes(pid)
            records.append(
                ProcessRecord(
                    pid=pid,
                    ppid=ppid,
                    name=name,
                    cmdline=cmdline,
                    exe=exe,
                    memory_bytes=int(mem) if mem is not None else 0,
                )
            )
        except (psutil.Error, KeyError, TypeError, ValueError):
            continue

    return classify_process_snapshot(
        records,
        total_memory_bytes=int(vm.total),
        host_available_bytes=int(vm.available),
        host_swap_total_bytes=int(sw.total),
        host_swap_used_bytes=int(sw.used),
        macos_pressure_level=pressure_level,
        tmux_harness_pids=tmux_pids,
        managed_cft_profile_dir=managed_cft_profile_dir,
        cft_tools_root=cft_tools_root,
        soft_limit_ratio=soft_limit_ratio,
    )
