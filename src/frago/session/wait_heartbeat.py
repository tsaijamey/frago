"""Lightweight stderr progress heartbeat for synchronous ``--wait`` CLI executions.

When an agent (such as ``agy``) runs ``frago agent ... --wait`` or
``frago employee (ask|invoke|clone) ... --wait`` as a background shell command,
the child turn may legitimately stay quiet on stdout/stderr for >60s while
thinking or editing code. Emitting a structured heartbeat line to ``stderr``
every ``30s`` (configurable via ``FRAGO_WAIT_HEARTBEAT_S``, ``0`` disables)
refreshes the background task log mtime without polluting ``--json`` ``stdout``.
"""

from __future__ import annotations

import contextlib
import os
import sys
import threading
import time
from collections.abc import Iterator
from typing import TextIO

DEFAULT_WAIT_HEARTBEAT_S: float = 30.0


def get_wait_heartbeat_interval_s(override: float | None = None) -> float:
    """Resolve the active ``--wait`` stderr heartbeat interval in seconds (0 disables)."""
    if override is not None:
        return max(0.0, float(override))
    raw = os.environ.get("FRAGO_WAIT_HEARTBEAT_S", "").strip()
    if raw:
        try:
            return max(0.0, float(raw))
        except ValueError:
            return DEFAULT_WAIT_HEARTBEAT_S
    return DEFAULT_WAIT_HEARTBEAT_S


@contextlib.contextmanager
def wait_stderr_heartbeat(
    *,
    label: str = "wait",
    session_id: str | None = None,
    interval_s: float | None = None,
    stream: TextIO | None = None,
) -> Iterator[None]:
    """Emit periodic lightweight heartbeat lines to ``stderr`` while waiting."""
    eff_interval = get_wait_heartbeat_interval_s(interval_s)
    if eff_interval <= 0.0:
        yield
        return

    out = stream if stream is not None else sys.stderr
    stop_event = threading.Event()
    started = time.monotonic()
    clean_sid = (session_id or "").strip() or "pending"
    clean_label = (label or "wait").strip()

    def _beat() -> None:
        while not stop_event.wait(eff_interval):
            elapsed = int(round(time.monotonic() - started))
            with contextlib.suppress(Exception):
                out.write(
                    f"[frago-wait-heartbeat] elapsed={elapsed}s label={clean_label} "
                    f"session={clean_sid} status=running\n"
                )
                out.flush()

    worker = threading.Thread(
        target=_beat,
        name=f"frago-wait-heartbeat-{clean_label}",
        daemon=True,
    )
    worker.start()
    try:
        yield
    finally:
        stop_event.set()
        worker.join(timeout=1.0)
