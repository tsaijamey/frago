"""Uvicorn server runner for Frago Web Service.

Provides functions to start and manage the Uvicorn server
for hosting the Frago GUI web application.

Can be run as a module for daemon mode:
    python -m frago.server.runner --daemon
"""

import contextlib
import logging
import logging.config
import os
import signal
import sys
import threading
import webbrowser
from datetime import datetime
from typing import Any

import uvicorn

from frago.server.utils import (
    SERVER_HOST,
    SERVER_PORT,
    find_available_port,
    get_server_url,
    is_port_available,
    set_server_state,
)

logger = logging.getLogger(__name__)

DEFAULT_NOFILE_SOFT_LIMIT = 16384


def ensure_nofile_rlimit(target: int = DEFAULT_NOFILE_SOFT_LIMIT) -> tuple[int, int] | None:
    """Raise POSIX ``RLIMIT_NOFILE`` soft limit at server startup when below *target*.

    macOS LaunchAgents inherit a default soft limit of 256 file descriptors,
    which leaves zero-prior installations vulnerable to ``EMFILE`` under normal
    concurrent WebUI / SQLite / WebSocket load. This helper raises the soft
    limit safely without ever failing startup on Windows or restricted containers.
    """
    try:
        import resource
    except ImportError:
        return None

    try:
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    except (OSError, ValueError):
        return None

    desired = max(256, int(target))
    if soft >= desired:
        return (soft, hard)

    unlimited = getattr(resource, "RLIM_INFINITY", -1)
    effective_hard = desired if hard in (unlimited, -1) else min(desired, hard)
    if effective_hard <= soft:
        return (soft, hard)

    candidates: list[int] = [effective_hard]
    for fallback in (8192, 4096, 2048, 1024):
        if soft < fallback < effective_hard:
            candidates.append(fallback)

    for candidate in candidates:
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (candidate, hard))
            new_soft, new_hard = resource.getrlimit(resource.RLIMIT_NOFILE)
            logger.info(
                "Raised RLIMIT_NOFILE soft limit from %d to %d (hard=%d)",
                soft,
                new_soft,
                new_hard,
            )
            return (new_soft, new_hard)
        except (OSError, ValueError):
            continue

    logger.debug(
        "Unable to raise RLIMIT_NOFILE soft limit from %d (hard=%d, target=%d)",
        soft,
        hard,
        desired,
    )
    return (soft, hard)


def open_browser(url: str, delay: float = 0.5) -> None:
    """Open the browser after a short delay.

    Args:
        url: URL to open
        delay: Delay in seconds before opening
    """
    import time

    def _open():
        time.sleep(delay)
        try:
            webbrowser.open(url)
            logger.info(f"Opened browser at {url}")
        except Exception as e:
            logger.warning(f"Failed to open browser: {e}")
            print(f"\nOpen your browser at: {url}")

    thread = threading.Thread(target=_open, daemon=True)
    thread.start()


def run_server(
    host: str = SERVER_HOST,
    port: int = SERVER_PORT,
    auto_open: bool = True,
    auto_port: bool = True,
    log_level: str = "info",
    reload: bool = True,
    log_config: dict[str, Any] | None = None,
) -> None:
    """Start the Uvicorn server.

    Args:
        host: Host to bind to (default: 127.0.0.1 for security)
        port: Port to listen on (default: 8093)
        auto_open: Whether to auto-open browser
        auto_port: Whether to find available port if specified is in use
        log_level: Uvicorn log level
        reload: Enable auto-reload on code changes (dev mode only)

    Raises:
        RuntimeError: If no available port found
    """
    # Configure Python logging for non-daemon mode (debug)
    # Daemon mode has its own file-based logging setup in start_daemon()
    if not logging.root.handlers:
        level = getattr(logging, log_level.upper(), logging.INFO)
        logging.basicConfig(
            level=level,
            format="[%(asctime)s] %(levelname)s %(name)s: %(message)s",
            stream=sys.stderr,
        )

    # Raise low POSIX soft FD limits (e.g., macOS LaunchAgent default 256) early.
    ensure_nofile_rlimit()

    # Port availability check
    if not is_port_available(port, host):
        if auto_port:
            logger.info(f"Port {port} is in use, finding available port...")
            port = find_available_port(port)
            logger.info(f"Using port {port}")
        else:
            # Fixed port mode (daemon): exit immediately before any expensive
            # initialization (PA session, ingestion, etc.) to avoid wasting
            # resources on every failed restart attempt.
            logger.error("Port %d is already in use, exiting immediately", port)
            sys.exit(1)

    # Claude Code integration — hook registration, binary deploy and the
    # retirement sweep — all happen in the app's lifespan (server/app.py).
    # Nothing to materialise before uvicorn starts.

    # Update global server state
    started_at = datetime.now().isoformat()
    set_server_state(host, port, started_at)

    # Get server URL
    url = get_server_url(host, port)

    # Print startup message
    print("\n  Frago Web Service")
    print("  ---------------------------------")
    print(f"  Local:   {url}")
    print(f"  API:     {url}/api/docs")
    if reload:
        print("  Reload:  enabled")
    print("\n  Press Ctrl+C to stop\n")

    # Open browser if requested
    if auto_open:
        open_browser(url)

    # Configure Uvicorn
    # Note: reload requires app as import string, not instance
    config_kwargs: dict[str, Any] = {
        "host": host,
        "port": port,
        "log_level": log_level,
        "access_log": log_level == "debug",
        **_resolve_uvicorn_proxy_kwargs(),
    }
    # Pass log_config only when caller supplied one (daemon mode injects a
    # RotatingFileHandler-based dict). Omitting the kwarg lets uvicorn fall back
    # to its built-in stderr default — correct for foreground/dev mode.
    if log_config is not None:
        config_kwargs["log_config"] = log_config

    if reload:
        config = uvicorn.Config(
            app="frago.server.app:create_app",
            factory=True,
            reload=True,
            reload_dirs=["src/frago"],
            **config_kwargs,
        )
        primary_app = None  # reload forks workers; sidecar would orphan
    else:
        from frago.server.app import create_app
        primary_app = create_app()
        config = uvicorn.Config(app=primary_app, **config_kwargs)

    # Optional HTTPS sidecar (env-driven, additive — does NOT replace HTTP).
    # When FRAGO_SSL_CERTFILE + FRAGO_SSL_KEYFILE are both set to readable files,
    # we start a SECOND uvicorn.Server in a daemon thread sharing the SAME
    # FastAPI app, listening on FRAGO_SSL_PORT (default 8443). The primary
    # HTTP server on `port` stays exactly as-is — all existing recipes / scripts /
    # browser tabs that hit http://127.0.0.1:8093 keep working unchanged.
    # Only LAN / PWA / WSS consumers point at the new HTTPS port.
    #
    # Sidecar requires the primary app instance (sharing singletons / state).
    # Incompatible with reload mode → silently skipped if reload=True.
    if primary_app is not None:
        from frago.server.daemon import get_ssl_certfile, get_ssl_keyfile
        ssl_cert = get_ssl_certfile()
        ssl_key = get_ssl_keyfile()
        if ssl_cert and ssl_key:
            ssl_port = int(os.environ.get("FRAGO_SSL_PORT", "8443"))
            _start_https_sidecar(
                primary_app, host, ssl_port, ssl_cert, ssl_key, log_level, log_config,
            )

    server = uvicorn.Server(config)

    # Handle graceful shutdown with child process cleanup
    def signal_handler(_signum, _frame):
        logger.info("Shutting down server...")
        server.should_exit = True

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    try:
        server.run()
    except KeyboardInterrupt:
        logger.info("Server stopped by user")
    finally:
        # Shut down background recipe executor (don't wait for running recipes)
        try:
            from frago.recipes.background import shutdown_executor
            shutdown_executor(wait=False)
        except Exception:
            pass
        # Clean up child processes (important for reload mode)
        _cleanup_child_processes()
        logger.info("Server shutdown complete")


def _resolve_uvicorn_proxy_kwargs() -> dict[str, Any]:
    """Derive uvicorn proxy-header kwargs from ``FRAGO_TRUSTED_PROXIES``.

    Shared by both the primary HTTP server and the optional HTTPS sidecar so
    uvicorn and ``frago.server.identity`` always agree on which reverse-proxy
    peers may rewrite client IP / ``X-Forwarded-Proto``.

    Security invariants:
    - When ``FRAGO_TRUSTED_PROXIES`` is unset or empty, return ``{}`` so uvicorn
      keeps its safe loopback-only default (NEVER degrades to ``"*"``).
    - Never changes ``FRAGO_BEHIND_PROXY`` default semantics.
    - Rejects malformed entries with a warning instead of trusting arbitrary text.
    """
    import ipaddress

    from frago.server.identity import trusted_proxies

    raw_entries = trusted_proxies()
    if not raw_entries:
        return {}

    valid: list[str] = []
    invalid: list[str] = []
    for entry in raw_entries:
        if any(ch.isspace() for ch in entry):
            invalid.append(entry)
            continue
        if entry == "*":
            valid.append(entry)
            continue
        try:
            ipaddress.ip_network(entry, strict=False)
            valid.append(entry)
        except ValueError:
            invalid.append(entry)

    if invalid:
        logger.warning(
            "SECURITY: ignoring invalid FRAGO_TRUSTED_PROXIES entries: %s",
            ", ".join(invalid),
        )
    if not valid:
        return {}

    env_forwarded = (os.environ.get("FORWARDED_ALLOW_IPS") or "").strip()
    if env_forwarded:
        env_parts = [p.strip() for p in env_forwarded.split(",") if p.strip()]
        if env_parts != valid:
            logger.warning(
                "SECURITY: FORWARDED_ALLOW_IPS (%s) conflicts with FRAGO_TRUSTED_PROXIES (%s); "
                "using FRAGO_TRUSTED_PROXIES as authoritative source",
                env_forwarded,
                ",".join(valid),
            )

    return {
        "proxy_headers": True,
        "forwarded_allow_ips": valid,
    }


def _start_https_sidecar(
    app,  # FastAPI app instance — MUST share with primary, not create a second one
    host: str,
    port: int,
    ssl_cert: str,
    ssl_key: str,
    log_level: str,
    log_config: dict[str, Any] | None,
) -> None:
    """Start a second uvicorn.Server for HTTPS, sharing the primary FastAPI app.

    Critical: the sidecar reuses the SAME app instance the primary uvicorn
    runs. Creating a second app via create_app() causes double initialization
    of singletons (state manager, sessions watcher, etc.) and dead-locks.
    """
    if not is_port_available(port, host):
        logger.warning(
            "FRAGO_SSL_PORT=%d is already in use; HTTPS sidecar not started", port
        )
        return

    cfg: dict[str, Any] = {
        "host": host,
        "port": port,
        "log_level": log_level,
        "access_log": log_level == "debug",
        "ssl_certfile": ssl_cert,
        "ssl_keyfile": ssl_key,
        # Critical: skip lifespan events. The primary uvicorn already ran
        # FastAPI's startup hooks (state manager init, sessions watcher, etc).
        # Running them again from this sidecar would double-init singletons
        # and dead-lock. The app's already-initialized state is fully shared.
        "lifespan": "off",
        **_resolve_uvicorn_proxy_kwargs(),
    }
    if log_config is not None:
        cfg["log_config"] = log_config

    def _run() -> None:
        try:
            srv = uvicorn.Server(uvicorn.Config(app=app, **cfg))
            logger.info(
                "HTTPS sidecar starting on https://%s:%d (cert=%s)",
                host, port, ssl_cert,
            )
            srv.run()
        except Exception as e:  # noqa: BLE001
            logger.error("HTTPS sidecar crashed: %s", e, exc_info=True)

    t = threading.Thread(target=_run, name="frago-https-sidecar", daemon=True)
    t.start()


def _cleanup_child_processes() -> None:
    """Terminate all child processes to release ports (exempting virtual desktop broker)."""
    import os

    import psutil

    from frago.server.daemon import _collect_stoppable_children, _get_self_and_ancestors

    try:
        current = psutil.Process(os.getpid())
        children = _collect_stoppable_children(current, _get_self_and_ancestors())

        # Terminate children
        for child in children:
            try:
                if child.is_running():
                    child.terminate()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass

        # Wait and force kill if needed
        gone, alive = psutil.wait_procs(children, timeout=2)
        for child in alive:
            with contextlib.suppress(psutil.NoSuchProcess, psutil.AccessDenied):
                child.kill()

        if children:
            logger.info(f"Cleaned up {len(children)} child process(es)")
    except Exception as e:
        logger.warning(f"Error cleaning up child processes: {e}")


def _build_daemon_log_config(log_file: str) -> dict[str, Any]:
    """Construct a uvicorn-compatible logging dictConfig backed by a single
    RotatingFileHandler.

    Why a single shared handler: two RotatingFileHandler instances pointing at
    the same file would race on rotation rename. Sharing one handler between
    root and the uvicorn loggers also keeps the file as the *only* writer to
    server.log, which is what makes rotation reliable on Windows (where
    rename-on-open fails if any other fd holds the file).
    """
    return {
        "version": 1,
        "disable_existing_loggers": False,
        "formatters": {
            "default": {
                "format": "[%(asctime)s] %(levelname)s %(name)s: %(message)s",
            },
        },
        "handlers": {
            "rotating_file": {
                "class": "logging.handlers.RotatingFileHandler",
                "filename": log_file,
                "mode": "a",
                "maxBytes": 5 * 1024 * 1024,
                "backupCount": 3,
                "encoding": "utf-8",
                "formatter": "default",
            },
        },
        "loggers": {
            # Uvicorn's default config attaches its own StreamHandler with
            # propagate=False; that path bypasses RotatingFileHandler entirely.
            # Re-route both loggers to the shared rotating handler.
            "uvicorn": {
                "handlers": ["rotating_file"],
                "level": "INFO",
                "propagate": False,
            },
            "uvicorn.access": {
                "handlers": ["rotating_file"],
                "level": "INFO",
                "propagate": False,
            },
        },
        "root": {
            "level": "INFO",
            "handlers": ["rotating_file"],
        },
    }


def run_daemon_server() -> None:
    """Run the server in daemon mode.

    This function is called when running as a module for background mode.
    It sets up rotating file logging and runs the server without interactive
    features. Stdin/stdout/stderr are expected to be DEVNULL'd by the parent
    spawner — this process owns server.log exclusively via Python logging.
    """
    from pathlib import Path

    from frago.server.launch_guard import assert_sanctioned_spawn, assert_system_install

    log_file = Path.home() / ".frago" / "server.log"
    log_file.parent.mkdir(parents=True, exist_ok=True)

    # Everything this process creates from here on is owner-only. Setting the
    # umask is what makes that hold for files nobody remembered to chmod —
    # including the ones a rotating log handler creates on every rotation,
    # which go through a plain open() and would otherwise come back at 0644.
    # Access logging is off unless the level is debug, but the day someone turns
    # debug on to chase a problem, this file starts recording request lines —
    # and a WebSocket handshake carries its token in the query string.
    import contextlib as _contextlib
    import os as _os

    _os.umask(0o077)

    if not log_file.exists():
        with _contextlib.suppress(OSError):
            _os.close(_os.open(str(log_file), _os.O_WRONLY | _os.O_CREAT, 0o600))
    with _contextlib.suppress(OSError):
        log_file.chmod(0o600)

    log_config = _build_daemon_log_config(str(log_file))
    logging.config.dictConfig(log_config)

    # Raise low POSIX soft FD limits (e.g., macOS LaunchAgent default 256) as soon
    # as daemon logging is ready, before any state migration or DB/socket open.
    ensure_nofile_rlimit()

    # Tighten what earlier versions left world-readable, and say so loudly if
    # this looks like a reverse-proxy deployment that has not disabled
    # peer-address trust.
    from frago.server.identity import migrate_user_state
    from frago.server.security import deployment_warning, harden_home

    # Before harden_home(), never after. This is the one place the daemon runs
    # its one-off repairs, and a file moved into the identity root *after* the
    # permission sweep keeps whatever mode it arrived with until the next
    # restart — which on a server is however long the server stays up.
    try:
        migrate_user_state()
    except Exception:
        logging.getLogger("frago.server").exception(
            "identity state migration failed; the server is starting anyway, but "
            "signed-in visitors may read an empty page until this is resolved"
        )

    harden_home()
    warning = deployment_warning()
    if warning:
        logging.getLogger("frago.server").warning(warning)

    # Gate 1: refuse a raw `python -m frago.server.runner --daemon`. Must run
    # after logging is configured so the rejection lands in server.log.
    assert_sanctioned_spawn()

    # Gate 2 also holds at the daemon itself: paths that skip start_daemon
    # (e.g. a systemd unit generated from a repo venv) must still never run
    # the server out of the source checkout.
    assert_system_install()

    # Route uncaught exceptions through the rotating handler instead of the
    # process's stderr (which is /dev/null in daemon mode).
    from types import TracebackType

    def _excepthook(
        exc_type: type[BaseException],
        exc_value: BaseException,
        exc_tb: TracebackType | None,
    ) -> None:
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc_value, exc_tb)
            return
        logging.getLogger("frago.daemon").critical(
            "Uncaught exception in daemon process",
            exc_info=(exc_type, exc_value, exc_tb),
        )

    sys.excepthook = _excepthook

    from frago.server.daemon import (
        clear_server_discovery,
        get_server_host,
        get_server_port,
        read_server_discovery,
        write_server_discovery,
    )

    daemon_host = get_server_host()
    daemon_port = get_server_port()
    logger.info("Starting Frago server daemon on http://%s:%s", daemon_host, daemon_port)
    with contextlib.suppress(OSError):
        write_server_discovery(port=daemon_port, pid=os.getpid(), host=daemon_host)

    try:
        run_server(
            host=daemon_host,
            port=daemon_port,
            auto_open=False,  # Don't open browser in daemon mode
            auto_port=False,  # Fixed port (drift resolved by start_daemon)
            log_level="info",
            reload=False,  # No reload in daemon mode
            log_config=log_config,
        )
    finally:
        discovery = read_server_discovery()
        if discovery is None or discovery.get("pid") == os.getpid():
            clear_server_discovery()


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Frago Web Service Runner")
    parser.add_argument("--daemon", action="store_true", help="Run in daemon mode")
    args = parser.parse_args()

    if args.daemon:
        run_daemon_server()
    else:
        # Default: run with auto-open browser
        run_server(
            host=SERVER_HOST,
            port=SERVER_PORT,
            auto_open=True,
            auto_port=False,
            log_level="info",
        )
