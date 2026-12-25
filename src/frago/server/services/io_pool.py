"""Shared bounded I/O ThreadPoolExecutor for server background probes.

Eliminates ad-hoc per-call ``with ThreadPoolExecutor(max_workers=8) as pool:``
creation (which spawned thousands of incrementing ``ThreadPoolExecutor-N`` pools
and drove concurrent ``__fork`` lock contention on macOS) by providing one
process-scoped bounded executor (``max_workers=4``, ``frago-io``) with a clean
lifespan shutdown hook.
"""

from __future__ import annotations

import contextlib
import threading
from concurrent.futures import ThreadPoolExecutor

DEFAULT_SHARED_IO_WORKERS = 4

_LOCK = threading.Lock()
_EXECUTOR: ThreadPoolExecutor | None = None


def get_shared_io_executor() -> ThreadPoolExecutor:
    """Return the lazy process-wide bounded I/O executor (``max_workers=4``)."""
    global _EXECUTOR
    with _LOCK:
        if _EXECUTOR is None:
            _EXECUTOR = ThreadPoolExecutor(
                max_workers=DEFAULT_SHARED_IO_WORKERS,
                thread_name_prefix="frago-io",
            )
        return _EXECUTOR


def shutdown_shared_io_executor(*, wait: bool = False) -> None:
    """Shut down the shared I/O executor on server teardown (safely re-creatable)."""
    global _EXECUTOR
    with _LOCK:
        executor = _EXECUTOR
        _EXECUTOR = None
    if executor is not None:
        with contextlib.suppress(Exception):
            executor.shutdown(wait=wait, cancel_futures=True)
