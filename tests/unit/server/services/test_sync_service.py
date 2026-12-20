"""Tests for frago.server.services.sync_service module.

Tests background session synchronization service.
"""
import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from frago.server.services.sync_service import SyncService


class TestSyncServiceSingleton:
    """Test SyncService singleton pattern."""

    def test_get_instance_returns_same_instance(self):
        """Multiple calls should return same instance."""
        instance1 = SyncService.get_instance()
        instance2 = SyncService.get_instance()

        assert instance1 is instance2

    def test_fresh_instance_has_no_task(self):
        """Fresh instance should have no running task."""
        instance = SyncService.get_instance()

        assert instance._task is None


class TestSyncServiceStart:
    """Test SyncService.start() async method."""

    @pytest.mark.asyncio
    async def test_start_creates_task(self):
        """start() should create background task."""
        service = SyncService.get_instance()

        with patch.object(service, "_sync_loop", new_callable=AsyncMock):
            await service.start()

            assert service._task is not None

            # Cleanup
            await service.stop()

    @pytest.mark.asyncio
    async def test_start_skips_if_already_running(self):
        """start() should skip if already running."""
        service = SyncService.get_instance()

        # Create a fake running task
        service._task = asyncio.create_task(asyncio.sleep(10))

        # Should not raise
        await service.start()

        # Cleanup
        service._task.cancel()
        try:
            await service._task
        except asyncio.CancelledError:
            pass
        service._task = None


class TestSyncServiceStop:
    """Test SyncService.stop() async method."""

    @pytest.mark.asyncio
    async def test_stop_cancels_task(self):
        """stop() should cancel running task."""
        service = SyncService.get_instance()

        with patch.object(service, "_sync_loop", new_callable=AsyncMock):
            await service.start()
            await service.stop()

        assert service._task is None or service._task.done()

    @pytest.mark.asyncio
    async def test_stop_noop_if_not_running(self):
        """stop() should be safe when no task running."""
        service = SyncService.get_instance()
        service._task = None

        # Should not raise
        await service.stop()


class TestSyncServiceGetLastResult:
    """Test SyncService.get_last_result() method."""

    def test_returns_none_initially(self):
        """Should return None when no sync has occurred."""
        service = SyncService.get_instance()
        service._last_result = None

        result = service.get_last_result()

        assert result is None

    def test_returns_stored_result(self):
        """Should return last sync result."""
        service = SyncService.get_instance()
        service._last_result = {"synced": 5, "errors": []}

        result = service.get_last_result()

        assert result == {"synced": 5, "errors": []}


class TestSyncServiceConcurrency:
    """HIGH-1 回归验证：SyncService 后台定时与延迟触发通过互斥锁严格串行，杜绝并发双写归档文件。"""

    def test_sync_incremental_serializes_concurrent_calls(self):
        import threading
        import time
        from types import SimpleNamespace

        service = SyncService()
        active = 0
        peak_active = 0
        state_lock = threading.Lock()
        barrier = threading.Barrier(4)
        empty = SimpleNamespace(synced=0, updated=0, skipped=0, errors=[])

        def _slow_sync(*_args, **_kwargs):
            nonlocal active, peak_active
            with state_lock:
                active += 1
                peak_active = max(peak_active, active)
            time.sleep(0.03)
            with state_lock:
                active -= 1
            return empty

        with (
            patch("frago.session.sync.sync_all_projects", side_effect=_slow_sync),
            patch.object(service, "_sync_opencode", return_value=empty),
            patch.object(service, "_sync_codex", return_value=empty),
            patch.object(service, "_sync_coreagent", return_value=empty),
            patch.object(service, "_sync_agy", return_value=empty),
        ):
            errors: list[BaseException] = []

            def _worker():
                try:
                    barrier.wait(timeout=3.0)
                    service.sync_incremental()
                except BaseException as exc:  # noqa: BLE001
                    errors.append(exc)

            threads = [threading.Thread(target=_worker) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5.0)

        assert errors == []
        assert peak_active == 1, f"并发 sync_incremental 必须严格串行，实测并发峰值：{peak_active}"
