"""Background daemon process management for Frago Web Service.

Provides cross-platform background process spawning, PID file management,
and server lifecycle control (start/stop/status).
"""

import contextlib
import http.client
import json
import os
import platform
import signal
import socket
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psutil

from frago.compat import get_windows_subprocess_kwargs

_SYSTEMD_SERVICE_NAME = "frago-server.service"


def _is_systemd_managed() -> bool:
    """Check if frago-server.service is enabled and systemd is available.

    When True, start/stop/restart should delegate to systemctl
    instead of managing processes directly via PID files.
    """
    if platform.system() != "Linux":
        return False
    try:
        result = subprocess.run(
            ["systemctl", "--user", "is-enabled", _SYSTEMD_SERVICE_NAME],
            capture_output=True,
            text=True,
            timeout=15,
        )
        return result.returncode == 0
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False


def _systemctl(*args: str) -> subprocess.CompletedProcess:
    """Run systemctl --user with given arguments."""
    return subprocess.run(
        ["systemctl", "--user", *args, _SYSTEMD_SERVICE_NAME],
        capture_output=True,
        text=True,
        timeout=30,
    )


def _prepare_systemd_service() -> None:
    """Reconcile the user systemd unit and clear any start-limit-hit state.

    A unit generated before launch_guard or from a repo venv lacks the Gate 1
    spawn token or points ExecStart at ``.venv/bin/python3`` (rejected by
    Gate 2). Reconciling before start/restart updates the unit in-place and
    reloads systemd; ``reset-failed`` clears any burst-limit lock left by
    prior crash loops so an explicit CLI start/restart is not turned away with
    'Start request repeated too quickly'.
    """
    with contextlib.suppress(Exception):
        from frago.autostart.linux import LinuxAutostartManager

        if LinuxAutostartManager().reconcile_service_unit():
            print("[systemd] Reconciled frago-server.service unit with system install")
    with contextlib.suppress(Exception):
        _systemctl("reset-failed")



def _wait_for_healthy(
    timeout: int = 30,
    proc: "subprocess.Popen[bytes] | None" = None,
    port: int | None = None,
) -> tuple[bool, str]:
    """Poll /api/status until the server answers, or timeout.

    Pass ``proc`` when the caller spawned the daemon: a child that exits before
    answering ends the wait at once. There is nothing left that could become
    healthy, and spending the full timeout on a process already gone only delays
    a report the caller could have had immediately.

    A 401 counts as healthy. The question here is "did the process come up and
    start serving HTTP", and on a deployment that sets ``FRAGO_BEHIND_PROXY=1``
    this poll — arriving from loopback with no token — is supposed to be turned
    away. Insisting on 200 would report a perfectly good server as unhealthy on
    exactly the configuration the deployment guide asks for, and `frago server
    restart` would fail on a server that had in fact restarted fine.

    Returns (success, detail_message).
    """
    from frago.server.daemon import get_server_port

    target_port = port if port is not None else get_server_port()
    deadline = time.time() + timeout
    attempt = 0
    last_error = ""
    while time.time() < deadline:
        attempt += 1
        try:
            conn = http.client.HTTPConnection("127.0.0.1", target_port, timeout=3)
            conn.request("GET", "/api/status")
            resp = conn.getresponse()
            if resp.status == 200:
                return True, f"port={target_port}, attempts={attempt}"
            if resp.status == 401:
                # The access gate answered, which means the app is up and its
                # middleware is installed — stronger evidence than a 200 from a
                # server with no gate at all.
                return True, f"port={target_port}, attempts={attempt}, gated"
            last_error = f"HTTP {resp.status}"
            conn.close()
        except (ConnectionRefusedError, OSError, http.client.HTTPException) as e:
            last_error = str(e)
        if proc is not None and (exit_code := proc.poll()) is not None:
            return False, f"process exited with code {exit_code} ({last_error})"
        time.sleep(1)
    return False, f"timeout after {timeout}s ({last_error})"


# Default server configuration
DEFAULT_SERVER_PORT = 8093
DEFAULT_SERVER_HOST = "0.0.0.0"


def get_server_port() -> int:
    """Get the server port from environment or default.

    Priority: FRAGO_SERVER_PORT env var > default (8093)
    """
    port_str = os.environ.get("FRAGO_SERVER_PORT")
    if port_str:
        try:
            port = int(port_str)
            if 1 <= port <= 65535:
                return port
        except ValueError:
            pass
    return DEFAULT_SERVER_PORT


def get_server_host() -> str:
    """Get the server host from environment or default.

    Priority: FRAGO_SERVER_HOST env var > default (0.0.0.0; LAN callers need the
    server token unless FRAGO_TRUST_LAN=1)
    """
    return os.environ.get("FRAGO_SERVER_HOST", DEFAULT_SERVER_HOST)


def get_ssl_certfile() -> str | None:
    """Optional SSL cert file path from FRAGO_SSL_CERTFILE env var.

    When both certfile and keyfile are set and both files exist, the server
    starts as HTTPS; otherwise plain HTTP (default, backward compatible).
    """
    p = os.environ.get("FRAGO_SSL_CERTFILE")
    return p if p and os.path.isfile(os.path.expanduser(p)) else None


def get_ssl_keyfile() -> str | None:
    """Optional SSL key file path from FRAGO_SSL_KEYFILE env var."""
    p = os.environ.get("FRAGO_SSL_KEYFILE")
    return p if p and os.path.isfile(os.path.expanduser(p)) else None


def is_https() -> bool:
    """True iff SSL cert+key are both configured and readable."""
    return bool(get_ssl_certfile() and get_ssl_keyfile())


def get_scheme() -> str:
    """Return 'https' or 'http' based on SSL configuration."""
    return "https" if is_https() else "http"


# Runtime server configuration (for backward compatibility)
SERVER_PORT = get_server_port()
SERVER_HOST = get_server_host()


def _is_private_ipv4(ip: str) -> bool:
    """Check if an IPv4 address is in RFC1918 private ranges."""
    try:
        parts = [int(p) for p in ip.split(".")]
    except ValueError:
        return False
    if len(parts) != 4:
        return False
    a, b = parts[0], parts[1]
    return a == 10 or (a == 172 and 16 <= b <= 31) or (a == 192 and b == 168)


def get_lan_ipv4s() -> list[str]:
    """Return private-range IPv4 addresses bound to local interfaces."""
    ips: list[str] = []
    try:
        for addrs in psutil.net_if_addrs().values():
            for addr in addrs:
                if addr.family == socket.AF_INET and _is_private_ipv4(addr.address):
                    ips.append(addr.address)
    except Exception:
        pass
    return ips


def get_accessible_urls(host: str = SERVER_HOST, port: int = SERVER_PORT) -> list[str]:
    """Return human-readable URLs for reaching the server.

    When bound to 0.0.0.0, expands to localhost plus LAN interfaces.
    Otherwise returns a single URL for the configured host.
    """
    # Primary HTTP URLs (always present, the canonical contract).
    if host in ("0.0.0.0", "::", ""):
        urls = [f"http://127.0.0.1:{port}"]
        urls.extend(f"http://{ip}:{port}" for ip in get_lan_ipv4s())
    else:
        urls = [f"http://{host}:{port}"]

    # HTTPS sidecar URLs (additive — only when both cert+key are configured).
    if is_https():
        ssl_port = int(os.environ.get("FRAGO_SSL_PORT", "8443"))
        if host in ("0.0.0.0", "::", ""):
            urls.append(f"https://127.0.0.1:{ssl_port}")
            urls.extend(f"https://{ip}:{ssl_port}" for ip in get_lan_ipv4s())
        else:
            urls.append(f"https://{host}:{ssl_port}")

    return urls

# PID, log, and runtime discovery file paths
FRAGO_DIR = Path.home() / ".frago"
PID_FILE = FRAGO_DIR / "server.pid"
LOG_FILE = FRAGO_DIR / "server.log"
SERVER_DISCOVERY_FILENAME = "server.json"
_INITIAL_FRAGO_DIR = FRAGO_DIR
_INITIAL_PID_FILE = PID_FILE


def get_pid_file() -> Path:
    """Return the PID file path without creating parent directories (read-only)."""
    if PID_FILE != _INITIAL_PID_FILE:
        return PID_FILE
    if FRAGO_DIR != _INITIAL_FRAGO_DIR:
        return FRAGO_DIR / "server.pid"
    return Path.home() / ".frago" / "server.pid"


def get_log_file() -> Path:
    """Get the log file path, ensuring parent directory exists."""
    FRAGO_DIR.mkdir(parents=True, exist_ok=True)
    return LOG_FILE


def get_server_discovery_file(*, create_dir: bool = True) -> Path:
    """Return ``~/.frago/run/server.json`` (derived from ``get_pid_file().parent``)."""
    run_dir = get_pid_file().parent / "run"
    if create_dir:
        run_dir.mkdir(parents=True, exist_ok=True)
    return run_dir / SERVER_DISCOVERY_FILENAME


def write_server_discovery(
    port: int,
    pid: int,
    *,
    host: str | None = None,
    started_at: str | None = None,
    version: str | None = None,
) -> Path:
    """Atomically write ``~/.frago/run/server.json`` as the single discovery source of truth."""
    from frago import __version__

    target = get_server_discovery_file(create_dir=True)
    bind_host = host or get_server_host()
    local_host = "127.0.0.1" if bind_host in ("0.0.0.0", "::", "") else bind_host
    payload = {
        "port": int(port),
        "pid": int(pid),
        "host": bind_host,
        "version": version or __version__,
        "url": f"{get_scheme()}://{local_host}:{int(port)}",
        "started_at": started_at or datetime.now(UTC).isoformat(),
    }

    fd, tmp_name = tempfile.mkstemp(
        prefix=".server.", suffix=".json.tmp", dir=str(target.parent)
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        if os.name != "nt":
            with contextlib.suppress(OSError):
                tmp_path.chmod(0o600)
        os.replace(tmp_path, target)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise
    return target


def read_server_discovery() -> dict[str, Any] | None:
    """Read ``~/.frago/run/server.json`` if present and valid."""
    target = get_server_discovery_file(create_dir=False)
    if not target.exists():
        return None
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        if not isinstance(data.get("port"), int) or not isinstance(data.get("pid"), int):
            return None
        return data
    except (OSError, ValueError, TypeError):
        return None


def clear_server_discovery() -> None:
    """Remove ``~/.frago/run/server.json`` if it exists."""
    target = get_server_discovery_file(create_dir=False)
    with contextlib.suppress(OSError):
        target.unlink(missing_ok=True)


def read_pid() -> int | None:
    """Read PID from the PID file.

    Returns:
        PID if file exists and is valid, None otherwise
    """
    pid_file = get_pid_file()
    if not pid_file.exists():
        return None

    try:
        pid_str = pid_file.read_text().strip()
        return int(pid_str)
    except (ValueError, OSError):
        return None


def write_pid(pid: int) -> None:
    """Write PID to the PID file.

    Args:
        pid: Process ID to write
    """
    pid_file = get_pid_file()
    pid_file.parent.mkdir(parents=True, exist_ok=True)
    pid_file.write_text(str(pid))


def clear_pid() -> None:
    """Remove the PID file."""
    pid_file = get_pid_file()
    pid_file.unlink(missing_ok=True)


def cleanup_stale_pid() -> bool:
    """Proactively clean stale PID file on startup.

    Checks if the PID file points to a valid frago process.
    If not (process died, wrong process, etc.), removes the stale file.

    Returns:
        True if a stale PID was cleaned up, False otherwise
    """
    pid = read_pid()
    if pid is None:
        return False

    try:
        proc = psutil.Process(pid)
        if proc.is_running() and is_frago_process(proc):
            return False  # Process is valid, nothing to clean
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
        pass

    # Stale PID - clean up
    clear_pid()
    clear_server_discovery()
    return True


def is_frago_process(proc: psutil.Process) -> bool:
    """Check if a process is a Frago server process.

    Args:
        proc: psutil.Process to check

    Returns:
        True if process appears to be a Frago server
    """
    try:
        cmdline = proc.cmdline()
        cmdline_str = " ".join(cmdline).lower()
        # Check for frago server runner in command line
        return "frago" in cmdline_str and ("server" in cmdline_str or "runner" in cmdline_str)
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
        return False


def find_frago_process_on_port() -> int | None:
    """Find a Frago server process listening on the server port.

    Checks network connections for a process on SERVER_PORT that
    matches frago command line patterns.

    Returns:
        PID if found, None otherwise
    """
    try:
        for conn in psutil.net_connections(kind="inet"):
            if (
                hasattr(conn, "laddr")
                and conn.laddr
                and conn.laddr.port == SERVER_PORT
                and conn.status == "LISTEN"
                and conn.pid
            ):
                try:
                    proc = psutil.Process(conn.pid)
                    if is_frago_process(proc):
                        return conn.pid
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
    except psutil.AccessDenied:
        # macOS requires root for psutil.net_connections(); fall back to lsof
        return _find_frago_pid_via_lsof()
    return None


def _find_frago_pid_via_lsof() -> int | None:
    """Fallback: use lsof to find a frago process on SERVER_PORT (macOS)."""
    try:
        result = subprocess.run(
            ["lsof", "-i", f":{SERVER_PORT}", "-t", "-sTCP:LISTEN"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode != 0:
            return None
        for line in result.stdout.strip().splitlines():
            pid = int(line.strip())
            try:
                proc = psutil.Process(pid)
                if is_frago_process(proc):
                    return pid
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
    except (FileNotFoundError, subprocess.TimeoutExpired, ValueError):
        pass
    return None


def is_server_running() -> tuple[bool, int | None]:
    """Check if the Frago server is currently running.

    Uses PID file first, then falls back to port scanning for processes
    started via systemd or other external methods.

    Returns:
        Tuple of (is_running, pid). pid is None if not running.
    """
    # First, check PID file
    pid = read_pid()
    if pid is not None:
        try:
            proc = psutil.Process(pid)
            if proc.is_running() and is_frago_process(proc):
                return True, pid
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            pass
        # Stale PID file - clean up
        clear_pid()

    # Fallback: check for frago process on the port (e.g., systemd-started)
    port_pid = find_frago_process_on_port()
    if port_pid is not None:
        return True, port_pid

    return False, None


def get_server_uptime() -> float | None:
    """Get the server uptime in seconds.

    Returns:
        Uptime in seconds if server is running, None otherwise
    """
    running, pid = is_server_running()
    if not running or pid is None:
        return None

    try:
        proc = psutil.Process(pid)
        create_time = proc.create_time()
        return datetime.now().timestamp() - create_time
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return None


def format_uptime(seconds: float) -> str:
    """Format uptime seconds into human-readable string.

    Args:
        seconds: Uptime in seconds

    Returns:
        Formatted string like "2h 30m" or "5m 20s"
    """
    if seconds < 60:
        return f"{int(seconds)}s"
    elif seconds < 3600:
        mins = int(seconds // 60)
        secs = int(seconds % 60)
        return f"{mins}m {secs}s"
    else:
        hours = int(seconds // 3600)
        mins = int((seconds % 3600) // 60)
        return f"{hours}h {mins}m"


def check_port_available(
    port: int | None = None,
    host: str | None = None,
) -> tuple[bool, str | None]:
    """Check if the target port (default 8093) is available.

    Uses SO_REUSEADDR to allow binding even if port is in TIME_WAIT state.
    This matches Uvicorn's behavior which also sets SO_REUSEADDR.

    Returns:
        Tuple of (is_available, conflicting_process_info).
        conflicting_process_info is None if available.
    """
    target_port = port if port is not None else get_server_port()
    target_host = host if host is not None else get_server_host()

    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.settimeout(1)
        sock.bind((target_host, target_port))
        sock.close()
        return True, None
    except OSError:
        # Port is in use, try to identify the process
        # Note: psutil.net_connections() requires elevated permissions on macOS
        try:
            for conn in psutil.net_connections():
                if hasattr(conn, 'laddr') and conn.laddr and conn.laddr.port == target_port:
                    try:
                        proc = psutil.Process(conn.pid)
                        return False, f"{proc.name()} (PID: {conn.pid})"
                    except (psutil.NoSuchProcess, psutil.AccessDenied):
                        return False, f"Unknown process (PID: {conn.pid})"
        except psutil.AccessDenied:
            # macOS: fall back to lsof for process identification
            pid = _find_frago_pid_via_lsof()
            if pid:
                try:
                    proc = psutil.Process(pid)
                    return False, f"{proc.name()} (PID: {pid})"
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    return False, f"Unknown process (PID: {pid})"
        return False, "another process"


def find_available_daemon_port(
    start_port: int,
    host: str | None = None,
    max_attempts: int = 20,
) -> int | None:
    """Find the first free TCP port starting at ``start_port`` (incremental drift)."""
    bind_host = host if host is not None else get_server_host()
    for offset in range(max_attempts):
        candidate = start_port + offset
        if candidate > 65535:
            break
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.settimeout(1)
                sock.bind((bind_host, candidate))
                return candidate
        except OSError:
            continue
    return None


def start_daemon() -> tuple[bool, str]:
    """Start the Frago server as a background daemon.

    When systemd user service is enabled, delegates to systemctl.
    Otherwise uses platform-specific subprocess flags for daemonization.

    Returns:
        Tuple of (success, message)
    """
    from frago.server.launch_guard import assert_system_install, sanctioned_spawn_env

    # Gate 2: the daemon spawner must be the system install, never the repo venv.
    assert_system_install()

    if _is_systemd_managed():
        _prepare_systemd_service()
        result = _systemctl("start")
        if result.returncode == 0:
            urls = ", ".join(get_accessible_urls())
            return True, f"Server started via systemd on {urls}"
        return False, f"systemctl start failed: {result.stderr.strip()}"

    # Proactively clean up stale PID file from crashed processes
    cleanup_stale_pid()

    # Check if already running
    running, existing_pid = is_server_running()
    if running:
        return False, f"Frago server is already running (PID: {existing_pid})"

    # Check port availability; auto-drift upward if a non-Frago process holds the port
    base_port = get_server_port()
    bind_host = get_server_host()
    chosen_port = base_port
    drifted = False
    port_available, conflict_info = check_port_available()
    if not port_available:
        fallback_port = find_available_daemon_port(base_port + 1, host=bind_host)
        if fallback_port is None:
            return False, (
                f"Port {base_port} is in use by {conflict_info}, "
                "and no fallback port is available"
            )
        chosen_port = fallback_port
        drifted = True

    # Ensure ~/.frago exists so the daemon child can open server.log there.
    get_log_file()

    try:
        spawn_env = sanctioned_spawn_env()
        if drifted:
            spawn_env["FRAGO_SERVER_PORT"] = str(chosen_port)

        # Platform-specific subprocess creation
        if platform.system() == "Windows":
            # Deliberately keep python.exe (NOT pythonw) and spawn with
            # CREATE_NO_WINDOW only (no DETACHED_PROCESS): the daemon then
            # holds one hidden console that every descendant inherits. A
            # console-less daemon (pythonw + DETACHED) forces each console
            # subprocess it launches to allocate a fresh console, which
            # Windows 11 renders as a visible terminal window when Windows
            # Terminal is the default host — the "flashing cmd windows".
            cmd = [sys.executable, "-m", "frago.server.runner", "--daemon"]

            # stdout/stderr → DEVNULL: the daemon process configures its own
            # RotatingFileHandler against server.log. Inheriting an open log_file
            # fd here would (a) hold the file open across the daemon's lifetime,
            # blocking RotatingFileHandler's rename-on-rotate on Windows, and
            # (b) bypass rotation entirely for any byte written via the fd
            # (uvicorn StreamHandler, raw print, child stdout).
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,  # Critical: close stdin to avoid console
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=spawn_env,  # Gate 1 token for the daemon child
                **get_windows_subprocess_kwargs(),
            )
        else:
            # Unix: use start_new_session to detach from terminal
            cmd = [sys.executable, "-m", "frago.server.runner", "--daemon"]
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=spawn_env,  # Gate 1 token for the daemon child
                start_new_session=True,
            )

        # Write PID file
        write_pid(proc.pid)

        # Popen returning a pid proves only that the launcher started. The
        # daemon can still die before it serves anything — a blocked
        # interpreter, an import error, a port lost to a race — and reporting
        # "started (PID: n)" for a process that no longer exists sends the
        # reader hunting for a server that was never there, with a stale PID
        # file backing up the lie.
        if drifted:
            healthy, detail = _wait_for_healthy(proc=proc, port=chosen_port)
        else:
            healthy, detail = _wait_for_healthy(proc=proc)
        if not healthy:
            clear_pid()
            clear_server_discovery()
            return False, (
                f"Server process was spawned but never answered on port "
                f"{chosen_port}: {detail}. See {get_log_file()}."
            )

        write_server_discovery(port=chosen_port, pid=proc.pid, host=bind_host)

        if drifted:
            urls = ", ".join(get_accessible_urls(host=bind_host, port=chosen_port))
            return True, (
                f"Port {base_port} was in use by {conflict_info}; "
                f"Frago server started on {urls} (PID: {proc.pid})"
            )
        urls = ", ".join(get_accessible_urls())
        return True, f"Frago server started on {urls} (PID: {proc.pid})"

    except Exception as e:
        return False, f"Failed to start server: {e}"


def _get_self_and_ancestors() -> set:
    """Get PIDs of the current process and all its ancestors.

    Used to avoid killing the process that's calling stop_daemon()
    (e.g., an agent task running 'frago server restart').
    """
    protected = set()
    try:
        current = psutil.Process(os.getpid())
        protected.add(current.pid)
        for ancestor in current.parents():
            protected.add(ancestor.pid)
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        pass
    return protected


def _is_desktop_broker_process(proc: Any) -> bool:
    """Check whether a process is the virtual desktop broker (frago.desktop.broker).

    The virtual desktop broker (port 8770) and its actor browser children (9222/9223)
    must survive `frago server stop/restart` so that desktop windows, browser tabs,
    and stage state are not reset when the 8093 web server restarts.
    """
    try:
        cmdline = proc.cmdline()
        if isinstance(cmdline, (list, tuple)):
            cmdline_str = " ".join(str(x) for x in cmdline)
        else:
            cmdline_str = str(cmdline or "")
        lowered = cmdline_str.lower().replace("\\", "/")
        return "frago.desktop.broker" in lowered or "desktop/broker.py" in lowered
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, Exception):
        return False


def _collect_stoppable_children(
    parent: Any,
    protected_pids: set[int] | None = None,
) -> list[Any]:
    """Collect child processes to terminate on server stop, exempting virtual desktop broker and its descendants."""
    exempt_pids: set[int] = set(protected_pids or ())
    try:
        all_children = list(parent.children(recursive=True))
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, Exception):
        return []

    for child in all_children:
        if _is_desktop_broker_process(child):
            exempt_pids.add(child.pid)
            with contextlib.suppress(Exception):
                for desc in child.children(recursive=True):
                    exempt_pids.add(desc.pid)

    changed = True
    while changed:
        changed = False
        for child in all_children:
            if child.pid in exempt_pids:
                continue
            with contextlib.suppress(Exception):
                ppid_attr = getattr(child, "ppid", None)
                parent_pid = ppid_attr() if callable(ppid_attr) else ppid_attr
                if isinstance(parent_pid, int) and parent_pid in exempt_pids:
                    exempt_pids.add(child.pid)
                    changed = True

    return [c for c in all_children if c.pid not in exempt_pids]


def stop_daemon() -> tuple[bool, str]:
    """Stop the running Frago server daemon.

    When systemd user service is enabled, delegates to systemctl.
    Otherwise terminates the main process and all child processes.

    Returns:
        Tuple of (success, message)
    """
    if _is_systemd_managed():
        result = _systemctl("stop")
        if result.returncode == 0:
            clear_pid()
            clear_server_discovery()
            return True, "Server stopped via systemd"
        return False, f"systemctl stop failed: {result.stderr.strip()}"

    running, pid = is_server_running()
    if not running or pid is None:
        return False, "Frago server is not running"

    try:
        proc = psutil.Process(pid)

        # Get all child processes before terminating parent,
        # excluding the current process, its ancestors, and the virtual desktop broker tree
        protected_pids = _get_self_and_ancestors()
        children = _collect_stoppable_children(proc, protected_pids)

        # Send SIGTERM for graceful shutdown
        if platform.system() == "Windows":
            proc.terminate()
        else:
            os.kill(pid, signal.SIGTERM)

        # Wait for main process to terminate (max 3 seconds)
        try:
            proc.wait(timeout=3)
        except psutil.TimeoutExpired:
            # Force kill if graceful shutdown fails
            proc.kill()
            proc.wait(timeout=2)

        # Terminate any remaining child processes
        for child in children:
            try:
                if child.is_running():
                    child.terminate()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass

        # Wait a moment then force kill any stubborn children
        gone, alive = psutil.wait_procs(children, timeout=2)
        for child in alive:
            with contextlib.suppress(psutil.NoSuchProcess, psutil.AccessDenied):
                child.kill()

        # Clean up PID and runtime discovery files
        clear_pid()
        clear_server_discovery()

        return True, f"Frago server stopped (PID: {pid})"

    except psutil.NoSuchProcess:
        clear_pid()
        clear_server_discovery()
        return True, f"Frago server stopped (PID: {pid})"
    except Exception as e:
        return False, f"Failed to stop server: {e}"


def _spawn_restarter_daemonized(server_pid: int) -> None:
    """Spawn restarter.py fully detached from the process tree via double fork.

    On Unix, uses double fork so the restarter is reparented to init/systemd,
    making it invisible to psutil.children(recursive=True). This is critical
    because the server's _cleanup_child_processes() kills all descendants on
    shutdown — a simple start_new_session=True Popen does NOT change the PPID.

    On Windows, uses DETACHED_PROCESS + CREATE_NO_WINDOW flags (no fork needed).
    """
    restarter_script = str(Path(__file__).parent / "restarter.py")

    if platform.system() == "Windows":
        # stdout/stderr → DEVNULL: restarter is short-lived but inherits the fd
        # to whichever file we point at; sharing server.log defeats rotation.
        # Restarter status is observable via the new daemon's own log lines.
        subprocess.Popen(
            [sys.executable, restarter_script, str(server_pid)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **get_windows_subprocess_kwargs(detach=True),
        )
        return

    # Unix: double fork to fully detach from process tree
    first_child = os.fork()
    if first_child > 0:
        # Parent: wait for first child to exit (it exits immediately)
        os.waitpid(first_child, 0)
        return

    # First child: create new session and fork again
    os.setsid()
    second_child = os.fork()
    if second_child > 0:
        # First child exits immediately, second child is reparented to init
        os._exit(0)

    # Second child (grandchild): this is the actual restarter process,
    # now fully detached (PPID = 1/init, new session)
    try:
        # All three streams → /dev/null. server.log is owned exclusively by
        # the daemon process (managed via Python RotatingFileHandler); having
        # the restarter inherit a write fd here would defeat rotation.
        devnull = os.open(os.devnull, os.O_RDWR)
        os.dup2(devnull, 0)
        os.dup2(devnull, 1)
        os.dup2(devnull, 2)
        os.close(devnull)

        os.execvp(sys.executable, [sys.executable, restarter_script, str(server_pid)])
    except Exception:
        os._exit(1)


def restart_daemon(force: bool = False) -> tuple[bool, str]:
    """Restart the Frago server daemon.

    When systemd user service is enabled, delegates to systemctl restart.
    Otherwise spawns restarter.py via double fork then stops the server.

    Args:
        force: Force restart even if graceful shutdown fails

    Returns:
        Tuple of (success, message)
    """
    if _is_systemd_managed():
        _prepare_systemd_service()
        print("[restart] Sending restart to systemd...")
        result = _systemctl("restart")
        if result.returncode != 0:
            return False, f"systemctl restart failed: {result.stderr.strip()}"
        print("[restart] systemd accepted restart, waiting for server...")
        ok, detail = _wait_for_healthy(timeout=60)
        if ok:
            print(f"[restart] Server is healthy ({detail})")
            for url in get_accessible_urls():
                print(f"[restart]   {url}")
            return True, f"Server restarted via systemd ({detail})"
        print(f"[restart] Server failed health check: {detail}")
        return False, f"systemd restart issued but server unhealthy: {detail}"

    running, pid = is_server_running()

    if not running:
        # Server not running, just start it
        success, start_msg = start_daemon()
        return success, f"Server was not running. {start_msg}"

    # Spawn restarter fully detached from the process tree
    try:
        _spawn_restarter_daemonized(pid)
    except Exception as e:
        return False, f"Failed to launch restarter: {e}"

    # Now stop the server — the restarter will handle starting a new one
    success, stop_msg = stop_daemon()
    if not success and not force:
        return False, f"Failed to stop server: {stop_msg}"

    return True, f"Server restart initiated (old PID: {pid}). Restarter will start new instance."


def _is_pid_alive(pid: int | None) -> bool:
    """Check if a process with the given PID is still running."""
    if not pid:
        return False
    try:
        os.kill(pid, 0)
        return True
    except (ProcessLookupError, PermissionError, OSError):
        return False


def _count_active_tmux_sessions() -> int:
    """Count live independent tmux sessions (unaffected by server restart)."""
    try:
        from frago.agent_driver.tmux_cmd import build_tmux_argv

        result = subprocess.run(
            build_tmux_argv("list-sessions", "-F", "#{session_name}"),
            capture_output=True,
            text=True,
            timeout=2,
        )
        if result.returncode != 0:
            return 0
        return len([ln for ln in (result.stdout or "").splitlines() if ln.strip()])
    except Exception:
        return 0


def get_restart_impact() -> dict[str, Any]:
    """Aggregate real runtime impact of restarting the Frago server.

    Separates server-hosted workloads (recipes, active schedule triggers,
    in-flight environment upgrades, managed daemons) from exempt workloads
    (independent tmux agent sessions and virtual desktop broker).
    """
    running_recipes: list[dict[str, Any]] = []
    active_schedules: list[dict[str, Any]] = []
    active_upgrades: list[dict[str, Any]] = []
    running_daemons: list[dict[str, Any]] = []

    # 1. Running recipes
    try:
        from frago.server.services.recipe_service import RecipeService

        now_ts = time.time()
        for ex in RecipeService.list_executions(limit=50, status="running"):
            started_raw = ex.get("started_at")
            elapsed_seconds: int | None = None
            if isinstance(started_raw, str) and started_raw:
                try:
                    dt = datetime.fromisoformat(started_raw.replace("Z", "+00:00"))
                    elapsed_seconds = max(0, int(now_ts - dt.timestamp()))
                except Exception:
                    elapsed_seconds = None
            running_recipes.append(
                {
                    "id": ex.get("id") or ex.get("execution_id") or "",
                    "name": ex.get("recipe_name") or ex.get("name") or "recipe",
                    "started_at": started_raw,
                    "elapsed_seconds": elapsed_seconds,
                }
            )
    except Exception:
        pass

    # 2. Active schedule triggers currently executing
    try:
        from frago.server.services.scheduler_service import SchedulerService

        scheduler = SchedulerService.get_instance()
        active_ids = set(getattr(scheduler, "_active_schedule_ids", set()) or set())
        if active_ids:
            names_by_id: dict[str, str] = {}
            try:
                for item in scheduler.list_schedules():
                    sid = item.get("id")
                    if sid:
                        names_by_id[str(sid)] = str(item.get("name") or item.get("title") or sid)
            except Exception:
                pass
            for sid in sorted(active_ids):
                active_schedules.append(
                    {
                        "id": str(sid),
                        "name": names_by_id.get(str(sid), str(sid)),
                    }
                )
    except Exception:
        pass

    # 3. Environment tool upgrades in progress
    try:
        from frago.server.services.environment_upgrade_service import (
            EnvironmentUpgradeService,
        )

        upgrade_svc = EnvironmentUpgradeService.get_instance()
        if upgrade_svc.is_running():
            st = upgrade_svc.status()
            items_map = st.get("items") or {}
            for item_id in st.get("order") or []:
                info = items_map.get(item_id) or {}
                if info.get("state") in ("pending", "running"):
                    active_upgrades.append(
                        {
                            "id": str(item_id),
                            "name": str(item_id),
                            "state": str(info.get("state") or "running"),
                        }
                    )
    except Exception:
        pass

    # 4. Managed long-lived daemons (brief disconnect + auto-reconnect)
    try:
        from frago.server.services.daemon_service import DaemonService

        for d in DaemonService.get_instance().status():
            if d.get("alive"):
                running_daemons.append(
                    {
                        "name": str(d.get("name") or d.get("recipe") or "daemon"),
                        "recipe": str(d.get("recipe") or ""),
                        "pid": d.get("pid"),
                    }
                )
    except Exception:
        pass

    can_restart, _ = is_server_running()
    blocking_count = len(running_recipes) + len(active_schedules) + len(active_upgrades)
    tmux_sessions_count = _count_active_tmux_sessions()

    return {
        "can_restart": bool(can_restart),
        "has_blocking_tasks": blocking_count > 0,
        "blocking_count": blocking_count,
        "running_recipes": running_recipes,
        "active_schedules": active_schedules,
        "active_upgrades": active_upgrades,
        "running_daemons": running_daemons,
        "tmux_sessions_count": tmux_sessions_count,
    }


def check_active_tasks() -> dict[str, Any]:
    """Check if there are active server-hosted tasks that would be interrupted by restart."""
    impact = get_restart_impact()
    executing: list[dict[str, Any]] = []
    for r in impact["running_recipes"]:
        executing.append({"kind": "recipe", "id": r["id"], "name": r["name"]})
    for s in impact["active_schedules"]:
        executing.append({"kind": "schedule", "id": s["id"], "name": s["name"]})
    for u in impact["active_upgrades"]:
        executing.append({"kind": "upgrade", "id": u["id"], "name": u["name"]})

    has_active = len(executing) > 0
    message = (
        f"{len(executing)} active server task(s) would be interrupted by restart."
        if has_active
        else ""
    )
    return {
        "has_active": has_active,
        "executing_tasks": executing,
        "message": message,
        "impact": impact,
    }


def force_cleanup_active_tasks(report: dict[str, Any]) -> None:  # noqa: ARG001 — kept for caller signature
    """No-op (Phase 3 去账本): 无 board task 状态机要清理。"""
    return


def get_server_status() -> dict:
    """Get detailed server status information.

    Returns:
        Dictionary with status, pid, url, uptime, etc.
    """
    running, pid = is_server_running()

    if not running:
        return {
            "status": "stopped",
            "running": False,
            "pid": None,
            "url": None,
            "uptime": None,
            "uptime_formatted": None,
        }

    uptime = get_server_uptime()
    discovery = read_server_discovery()
    active_port = get_server_port()
    active_host = get_server_host()
    if discovery and discovery.get("pid") == pid:
        active_port = int(discovery["port"])
        active_host = str(discovery.get("host") or active_host)

    return {
        "status": "running",
        "running": True,
        "pid": pid,
        "port": active_port,
        "url": f"http://{active_host}:{active_port}",
        "uptime": uptime,
        "uptime_formatted": format_uptime(uptime) if uptime else None,
    }
