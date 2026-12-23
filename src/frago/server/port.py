"""Unified Frago server port resolution (FRAGO_SERVER_PORT -> config.json -> 8093).

Zero heavy dependencies so CLI commands, desktop health checks, viewer, recipes,
and restarter can resolve the active server port without importing FastAPI.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

DEFAULT_SERVER_PORT = 8093


def resolve_server_port(default: int = DEFAULT_SERVER_PORT) -> int:
    """Resolve the active Frago web server port.

    Priority:
    1. ``FRAGO_SERVER_PORT`` environment variable (1..65535)
    2. ``~/.frago/config.json`` -> ``server.port`` (or top-level ``server_port``)
    3. ``default`` (8093)
    """
    raw_env = (os.environ.get("FRAGO_SERVER_PORT") or "").strip()
    if raw_env:
        try:
            val = int(raw_env)
            if 1 <= val <= 65535:
                return val
        except ValueError:
            pass

    try:
        config_path = Path.home() / ".frago" / "config.json"
        if config_path.is_file():
            data = json.loads(config_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                server_cfg = data.get("server")
                raw_port = (
                    server_cfg.get("port")
                    if isinstance(server_cfg, dict) and server_cfg.get("port") is not None
                    else data.get("server_port")
                )
                if raw_port is not None:
                    val = int(raw_port)
                    if 1 <= val <= 65535:
                        return val
    except (OSError, ValueError, TypeError):
        pass

    return default
