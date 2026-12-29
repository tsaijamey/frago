"""Session synchronization service & index health projection (PM-RELEASE-20261229-TOP1-INDEX-LIVENESS-1).

Provides:
- Persisted incremental mtime watermarks (`~/.frago/workbench/sync-watermarks.json` via
  `locked_file` + `atomic_write_text`, zero-prior auto-init for new users).
- Bounded deduplicated `SingleSessionArchiveQueue` hooked from
  `SessionOntologyService.terminate_agent_session()` for O(1) single-session archiving.
- Incremental background sync at 300s cadence (`mtime > watermark` only, zero full-disk storm).
- Single-flight `trigger_sync(mode="incremental" | "full")` and Contract 2
  `SessionIndexHealthProjection` snapshot (`get_index_health_snapshot`).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from frago.file_guard import atomic_write_text, locked_file
from frago.ontology.projectors import project_session_index_health

logger = logging.getLogger(__name__)

# Incremental background poll cadence (300s, persisted watermarks avoid restart storms)
SYNC_INTERVAL_SECONDS = 300
SINGLE_SESSION_ARCHIVE_QUEUE_MAX = 512
WATERMARK_FILENAME = "sync-watermarks.json"


def default_watermarks_path() -> Path:
    return Path.home() / ".frago" / "workbench" / WATERMARK_FILENAME


class SingleSessionArchiveQueue:
    """Bounded deduplicated FIFO queue for O(1) event-driven archiving on session termination."""

    def __init__(self, maxlen: int = SINGLE_SESSION_ARCHIVE_QUEUE_MAX) -> None:
        self._maxlen = max(1, int(maxlen))
        self._lock = threading.Lock()
        self._queue: deque[tuple[str, str]] = deque()
        self._pending_ids: set[str] = set()

    def enqueue(self, session_id: str, agent_kernel: str = "") -> bool:
        sid = str(session_id or "").strip()
        if not sid:
            return False
        with self._lock:
            if sid in self._pending_ids:
                return False
            while len(self._queue) >= self._maxlen:
                dropped_sid, _ = self._queue.popleft()
                self._pending_ids.discard(dropped_sid)
            self._queue.append((sid, str(agent_kernel or "").strip().lower()))
            self._pending_ids.add(sid)
            return True

    def drain(self, limit: int = 64) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        with self._lock:
            while self._queue and len(out) < max(1, int(limit)):
                item = self._queue.popleft()
                self._pending_ids.discard(item[0])
                out.append(item)
        return out

    def pending_count(self) -> int:
        with self._lock:
            return len(self._queue)


class SyncService:
    """Background session sync service with persisted watermarks & Contract 2 health projection."""

    _instance: Optional["SyncService"] = None
    _lock = threading.Lock()

    def __init__(self, *, watermarks_path: Path | None = None) -> None:
        self._task: asyncio.Task | None = None
        self._stop_event = asyncio.Event()
        self._last_result: dict[str, Any] | None = None
        self._sync_lock = threading.Lock()
        self._syncing = False
        self._last_poll_error: str | None = None
        self._watermarks_path = watermarks_path
        self._sync_rev = 0
        self._last_indexed_at: str | None = None
        self._last_indexed_epoch: float | None = None
        self._archive_queue = SingleSessionArchiveQueue()

        self._session_mtimes: dict[str, float] = {}
        self._opencode_updated: dict[str, int] = {}
        self._codex_mtimes: dict[str, float] = {}
        self._coreagent_mtimes: dict[str, float] = {}
        self._agy_mtimes: dict[str, float] = {}

        self._load_watermarks()
        with contextlib.suppress(Exception):
            from frago.session.service import register_termination_archive_hook

            register_termination_archive_hook(self.enqueue_terminated_session)

    @classmethod
    def get_instance(cls) -> "SyncService":
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = cls()
        return cls._instance

    @classmethod
    def reset_instance(cls) -> None:
        with cls._lock:
            cls._instance = None

    @property
    def archive_queue(self) -> SingleSessionArchiveQueue:
        return self._archive_queue

    def enqueue_terminated_session(self, session_id: str, agent_kernel: str = "") -> bool:
        return self._archive_queue.enqueue(session_id, agent_kernel)

    def _effective_watermarks_path(self) -> Path:
        return self._watermarks_path if self._watermarks_path is not None else default_watermarks_path()

    def _load_watermarks(self) -> None:
        path = self._effective_watermarks_path()
        if not path.is_file():
            return
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(raw, dict):
            return
        for attr, key in (
            ("_session_mtimes", "claude"),
            ("_codex_mtimes", "codex"),
            ("_coreagent_mtimes", "coreagent"),
            ("_agy_mtimes", "agy"),
        ):
            mapping = raw.get(key)
            if isinstance(mapping, dict):
                setattr(
                    self,
                    attr,
                    {str(k): float(v) for k, v in mapping.items() if isinstance(v, (int, float))},
                )
        oc = raw.get("opencode")
        if isinstance(oc, dict):
            self._opencode_updated = {
                str(k): int(v) for k, v in oc.items() if isinstance(v, (int, float))
            }
        if isinstance(raw.get("sync_rev"), int):
            self._sync_rev = max(self._sync_rev, int(raw["sync_rev"]))
        if isinstance(raw.get("last_indexed_at"), str) and raw["last_indexed_at"]:
            self._last_indexed_at = raw["last_indexed_at"]
        if isinstance(raw.get("last_indexed_epoch"), (int, float)):
            self._last_indexed_epoch = float(raw["last_indexed_epoch"])

    def _save_watermarks(self) -> None:
        path = self._effective_watermarks_path()
        payload = {
            "version": 1,
            "sync_rev": self._sync_rev,
            "last_indexed_at": self._last_indexed_at,
            "last_indexed_epoch": self._last_indexed_epoch,
            "claude": self._session_mtimes,
            "opencode": self._opencode_updated,
            "codex": self._codex_mtimes,
            "coreagent": self._coreagent_mtimes,
            "agy": self._agy_mtimes,
        }
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with locked_file(path, timeout_s=3.0):
                atomic_write_text(path, json.dumps(payload, ensure_ascii=False))
        except Exception:
            logger.debug("SyncService: failed to persist watermarks", exc_info=True)

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            logger.warning("Sync service already running")
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._sync_loop())
        logger.info("Session sync started (interval: %ss)", SYNC_INTERVAL_SECONDS)

    async def stop(self) -> None:
        if self._task is None or self._task.done():
            return
        self._stop_event.set()
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._task
        self._task = None
        logger.info("Session sync stopped")

    async def _sync_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                result = await asyncio.get_event_loop().run_in_executor(None, self._do_sync)
                self._last_result = result
                has_changes = result.get("synced", 0) > 0 or result.get("updated", 0) > 0
                if has_changes:
                    logger.info(
                        "Session sync: synced=%s, updated=%s",
                        result.get("synced", 0),
                        result.get("updated", 0),
                    )
            except Exception as e:
                self._last_poll_error = str(e)
                logger.warning("Session sync failed: %s", e)

            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=SYNC_INTERVAL_SECONDS)
                break
            except TimeoutError:
                continue

    def sync_incremental(self, *, include_native_retained: bool = False) -> dict[str, Any]:
        return self._do_sync(include_native_retained=include_native_retained)

    def trigger_sync(self, *, mode: str = "incremental") -> dict[str, Any]:
        """Single-flight manual/API sync trigger returning Contract 2 health projection."""
        clean_mode = str(mode or "incremental").strip().lower()
        if clean_mode not in {"incremental", "full"}:
            raise ValueError(f"Unsupported sync mode: {mode!r}")
        if clean_mode == "full":
            with self._sync_lock:
                self._session_mtimes.clear()
                self._opencode_updated.clear()
                self._codex_mtimes.clear()
                self._coreagent_mtimes.clear()
                self._agy_mtimes.clear()
        result = self._do_sync(include_native_retained=True)
        self._last_result = result
        return self.get_index_health_snapshot()

    def _do_sync(self, *, include_native_retained: bool = False) -> dict[str, Any]:
        from frago.ontology.runtime import is_kernel_disabled
        from frago.session.sync import sync_all_projects

        with self._sync_lock:
            self._syncing = True
            self._last_poll_error = None
            totals: dict[str, Any] = {"synced": 0, "updated": 0, "skipped": 0, "errors": []}
            try:
                queued_items = self._archive_queue.drain(limit=64)
                run_native = include_native_retained or any(
                    k in {"agy", "coreagent"} for _, k in queued_items
                )
                sync_jobs = [
                    ("opencode", self._sync_opencode),
                    ("codex", self._sync_codex),
                ]
                if run_native:
                    sync_jobs.extend(
                        [
                            ("coreagent", self._sync_coreagent),
                            ("agy", self._sync_agy),
                        ]
                    )
                if not is_kernel_disabled("claude"):
                    sync_jobs.insert(
                        0,
                        ("claude", lambda: sync_all_projects(mtime_cache=self._session_mtimes)),
                    )

                for label, run in sync_jobs:
                    try:
                        result = run()
                    except Exception as e:
                        logger.warning("%s session sync failed: %s", label, e)
                        totals["errors"].append(f"{label}: {e}")
                        continue
                    totals["synced"] += result.synced
                    totals["updated"] += result.updated
                    totals["skipped"] += result.skipped
                    totals["errors"].extend(result.errors)

                self._sync_rev += 1
                now_dt = datetime.now().astimezone()
                self._last_indexed_at = now_dt.isoformat(timespec="seconds")
                self._last_indexed_epoch = time.time()
                if totals["errors"] and totals["synced"] == 0 and totals["updated"] == 0:
                    self._last_poll_error = "; ".join(totals["errors"][:3])
                self._save_watermarks()
                return totals
            finally:
                self._syncing = False

    def get_index_health_snapshot(
        self,
        *,
        stalled_total_count: int | None = None,
        native_latest_epoch: float | None = None,
        missing_session_estimate: int | None = None,
        ledger_cursor_lagging: bool | None = None,
        ledger_unclaimed_ratio_pct: float | None = None,
    ) -> dict[str, Any]:
        """Compute Contract 2 (`SessionIndexHealthProjection`) with monotonic `(server_boot_id, sync_rev)`."""
        from frago.server.websocket import get_server_boot_id

        now_s = time.time()
        lag_s: int | None = None
        if self._last_indexed_epoch is not None:
            ref_latest = native_latest_epoch if native_latest_epoch is not None else now_s
            lag_s = max(0, int(ref_latest - self._last_indexed_epoch))
        elif native_latest_epoch is not None:
            lag_s = max(0, int(now_s - native_latest_epoch))
        else:
            lag_s = 0

        stalled_cnt = stalled_total_count
        if stalled_cnt is None:
            stalled_cnt = 0
            with contextlib.suppress(Exception):
                from frago.session.service import get_default_session_service

                svc = get_default_session_service()
                res = svc.reconcile_zombies(apply=False, now_s=now_s)
                stalled_cnt = int(res.get("total_candidates") or 0)

        sync_disabled = os.environ.get("FRAGO_DISABLE_SESSION_SYNC", "").strip() == "1"
        return project_session_index_health(
            server_boot_id=get_server_boot_id(),
            sync_rev=self._sync_rev,
            last_indexed_at=self._last_indexed_at,
            lag_seconds=lag_s,
            missing_session_estimate=int(missing_session_estimate or 0),
            ledger_cursor_lagging=bool(ledger_cursor_lagging or False),
            ledger_unclaimed_ratio_pct=float(ledger_unclaimed_ratio_pct or 0.0),
            stalled_total_count=int(stalled_cnt or 0),
            syncing=self._syncing,
            sync_disabled=sync_disabled,
            poll_error=bool(self._last_poll_error),
        )

    def _sync_opencode(self) -> Any:
        from frago.session.opencode_sync import sync_opencode_sessions

        return sync_opencode_sessions(since_updated_cache=self._opencode_updated)

    def _sync_codex(self) -> Any:
        from frago.session.codex_sync import sync_codex_sessions

        return sync_codex_sessions(since_mtime_cache=self._codex_mtimes)

    def _sync_coreagent(self) -> Any:
        from frago.session.coreagent_sync import sync_coreagent_sessions

        return sync_coreagent_sessions(since_mtime_cache=self._coreagent_mtimes)

    def _sync_agy(self) -> Any:
        from frago.session.agy_sync import sync_agy_sessions

        return sync_agy_sessions(since_mtime_cache=self._agy_mtimes)

    def get_last_result(self) -> dict[str, Any] | None:
        return self._last_result

    @staticmethod
    def sync_now() -> dict[str, Any]:
        from frago.ontology.runtime import is_kernel_disabled
        from frago.session.agy_sync import sync_agy_sessions
        from frago.session.codex_sync import sync_codex_sessions
        from frago.session.coreagent_sync import sync_coreagent_sessions
        from frago.session.opencode_sync import sync_opencode_sessions
        from frago.session.sync import sync_all_projects

        totals: dict[str, Any] = {
            "success": False,
            "synced": 0,
            "updated": 0,
            "skipped": 0,
            "errors": [],
        }
        succeeded = False

        sync_jobs = [
            ("opencode", sync_opencode_sessions),
            ("codex", sync_codex_sessions),
            ("coreagent", sync_coreagent_sessions),
            ("agy", sync_agy_sessions),
        ]
        if not is_kernel_disabled("claude"):
            sync_jobs.insert(0, ("claude", sync_all_projects))

        for label, run in sync_jobs:
            try:
                result = run()
            except Exception as e:
                logger.error("%s sync failed: %s", label, e)
                totals["errors"].append(f"{label}: {e}")
                continue
            succeeded = True
            totals["synced"] += result.synced
            totals["updated"] += result.updated
            totals["skipped"] += result.skipped
            totals["errors"].extend(result.errors)

        totals["success"] = succeeded
        if not succeeded:
            totals["error"] = "; ".join(totals["errors"])
        return totals
