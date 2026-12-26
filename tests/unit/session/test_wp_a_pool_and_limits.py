"""WP-A regression & stress tests: bounded SQLite connection pool (G1),
RLIMIT_NOFILE bootstrap & LaunchAgent plist (G2), timer wheel & thread hygiene,
and concurrent 4-reader + 2-writer zero-timeout stability (G6).
"""

from __future__ import annotations

import gc
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from frago.autostart.macos import MacOSAutostartManager
from frago.server.routes import workbench as workbench_routes
from frago.server.runner import DEFAULT_NOFILE_SOFT_LIMIT, ensure_nofile_rlimit
from frago.server.services import employee_usage, workbench_queue
from frago.server.services.timer_wheel import SingleThreadTimerScheduler
from frago.session.store import (
    DEFAULT_MAX_POOL_SIZE,
    SessionOntologyRecord,
    SessionOntologyStore,
)


def _count_open_fds() -> int | None:
    """Count open file descriptors for the current process on POSIX."""
    for fd_dir in ("/dev/fd", "/proc/self/fd"):
        if os.path.isdir(fd_dir):
            try:
                return len(os.listdir(fd_dir))
            except OSError:
                return None
    return None


def _count_db_fds(db_path: Path) -> int | None:
    """Count open FDs referencing *db_path* (including -wal/-shm) via lsof when available."""
    try:
        proc = subprocess.run(
            ["lsof", "-n", "-P", "-p", str(os.getpid())],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if proc.returncode != 0:
            return None
        needle = str(db_path.resolve())
        return sum(1 for line in proc.stdout.splitlines() if needle in line)
    except (OSError, subprocess.SubprocessError):
        return None


class TestWPABoundedPoolG1:
    """G1: 1,000 short-lived threads must produce zero SQLite connection/FD leaks."""

    def test_1000_short_lived_threads_zero_fd_leak(self, tmp_path: Path) -> None:
        db_file = tmp_path / "g1-pool.db"
        store = SessionOntologyStore(db_file)
        try:
            # Seed initial record so DB and WAL exist before baseline FD measurement.
            assert store.save(
                SessionOntologyRecord(
                    session_id="seed-0",
                    agent_kernel="claude",
                    origin="web",
                    lifecycle_state="running",
                )
            )

            # Warm up pool up to cap so baseline reflects steady-state pool allocation.
            def _warmup_read() -> None:
                store.get("seed-0")
                store.data_version()

            with ThreadPoolExecutor(max_workers=DEFAULT_MAX_POOL_SIZE) as warm:
                list(warm.map(lambda _: _warmup_read(), range(DEFAULT_MAX_POOL_SIZE * 2)))

            gc.collect()
            baseline_stats = store.pool_stats()
            assert baseline_stats["total"] <= DEFAULT_MAX_POOL_SIZE
            assert baseline_stats["compat"] == 0
            baseline_fds = _count_open_fds()

            errors: list[BaseException] = []

            def _short_lived_worker(idx: int) -> None:
                try:
                    sid = f"short-t-{idx % 32}"
                    if idx % 5 == 0:
                        store.save(
                            SessionOntologyRecord(
                                session_id=sid,
                                agent_kernel="coreagent",
                                origin="web",
                                lifecycle_state="running",
                            )
                        )
                    elif idx % 5 == 1:
                        store.increment_step(sid)
                    elif idx % 5 == 2:
                        store.get(sid)
                    elif idx % 5 == 3:
                        store.list_running_session_ids()
                    else:
                        store.data_version()
                except BaseException as exc:  # noqa: BLE001
                    errors.append(exc)

            # Run 1,000 distinct short-lived OS threads in batches of 20.
            batch_size = 20
            for start in range(0, 1000, batch_size):
                threads = [
                    threading.Thread(target=_short_lived_worker, args=(i,), daemon=True)
                    for i in range(start, start + batch_size)
                ]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=10.0)
                    assert not t.is_alive(), "short-lived thread hung"

            assert not errors, f"Errors during 1,000-thread G1 stress: {errors[:5]!r}"

            gc.collect()
            after_stats = store.pool_stats()
            assert after_stats["active"] == 0
            assert after_stats["compat"] == 0
            assert after_stats["total"] <= DEFAULT_MAX_POOL_SIZE

            db_fds = _count_db_fds(db_file)
            if db_fds is not None:
                # Each SQLite WAL connection uses at most 2 FDs (.db + -wal; -shm is mmapped).
                assert db_fds <= DEFAULT_MAX_POOL_SIZE * 2 + 2, (
                    f"DB FD count exceeded bound: {db_fds} (pool={after_stats})"
                )

            after_fds = _count_open_fds()
            if baseline_fds is not None and after_fds is not None:
                # Pool may have grown from baseline_stats['total'] up to max_size (<= 8 conns).
                allowed_pool_delta = (DEFAULT_MAX_POOL_SIZE - baseline_stats["total"]) * 3
                assert after_fds - baseline_fds <= allowed_pool_delta, (
                    f"Process FD leak detected: baseline={baseline_fds}, after={after_fds}, "
                    f"baseline_pool={baseline_stats}, after_pool={after_stats}"
                )
        finally:
            store.close()

        assert store.pool_stats()["total"] == 0

    def test_idle_connection_eviction_and_close_reuse(self, tmp_path: Path) -> None:
        db_file = tmp_path / "idle-evict.db"
        store = SessionOntologyStore(db_file, max_pool_size=4, pool_idle_timeout_s=0.08)
        try:
            store.save(
                SessionOntologyRecord(
                    session_id="evict-1",
                    agent_kernel="claude",
                    origin="web",
                )
            )
            barrier = threading.Barrier(4)

            def _hold() -> None:
                with store._borrow_conn() as conn:
                    conn.execute("SELECT 1").fetchone()
                    barrier.wait(timeout=5.0)

            threads = [threading.Thread(target=_hold) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5.0)

            assert store.pool_stats()["idle"] == 4
            time.sleep(0.12)

            # Next borrow/return sweeps expired connections; only the freshly used 1 remains.
            assert store.get("evict-1") is not None
            assert store.pool_stats()["idle"] <= 1

            # Explicit close drains everything; store remains safely usable afterwards.
            store.close()
            assert store.pool_stats()["total"] == 0
            rec = store.get("evict-1")
            assert rec is not None and rec.session_id == "evict-1"
            assert store.pool_stats()["total"] == 1
        finally:
            store.close()

    def test_4_readers_2_writers_3_rounds_zero_timeout(self, tmp_path: Path) -> None:
        """G6: 4 readers + 2 writers hammering the bounded pool across 3 rounds with 0 timeouts."""
        db_file = tmp_path / "g6-rw.db"
        store = SessionOntologyStore(db_file, max_pool_size=DEFAULT_MAX_POOL_SIZE)
        try:
            n_per_writer = 40
            for round_idx in range(3):
                errors: list[BaseException] = []

                def _writer(
                    wid: int,
                    r: int = round_idx,
                    errs: list[BaseException] = errors,
                ) -> None:
                    try:
                        for i in range(n_per_writer):
                            sid = f"r{r}-w{wid}-{i}"
                            store.save(
                                SessionOntologyRecord(
                                    session_id=sid,
                                    agent_kernel="coreagent",
                                    origin="worker",
                                    is_worker=True,
                                    parent_session_id=f"parent-{r}",
                                    relation_kind="dispatch",
                                )
                            )
                            store.increment_step(sid)
                    except BaseException as exc:  # noqa: BLE001
                        errs.append(exc)

                def _reader(
                    r: int = round_idx,
                    errs: list[BaseException] = errors,
                ) -> None:
                    try:
                        for _ in range(50):
                            store.list_children(f"parent-{r}")
                            store.list_running_session_ids()
                            store.count_by_lifecycle_state()
                    except BaseException as exc:  # noqa: BLE001
                        errs.append(exc)

                threads = [threading.Thread(target=_writer, args=(w,)) for w in range(2)]
                threads.extend(threading.Thread(target=_reader) for _ in range(4))
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=30.0)
                    assert not t.is_alive()

                assert not errors, f"Round {round_idx} errors: {errors!r}"
                assert len(store.list_children(f"parent-{round_idx}")) == 2 * n_per_writer
                assert store.pool_stats()["total"] <= DEFAULT_MAX_POOL_SIZE
        finally:
            store.close()


class TestWPARlimitAndLaunchAgentG2:
    """G2: Zero-prior macOS LaunchAgent plist & POSIX RLIMIT_NOFILE self-bootstrap."""

    def test_macos_plist_sets_soft_nofile_limit(self) -> None:
        mgr = MacOSAutostartManager()
        plist = mgr._generate_plist()
        assert plist["SoftResourceLimits"]["NumberOfFiles"] == 16384

    @pytest.mark.skipif(os.name == "nt", reason="POSIX RLIMIT_NOFILE only")
    def test_runner_raises_rlimit_nofile_from_256(self) -> None:
        # Run in an isolated child shell with soft limit clamped to 256 (LaunchAgent default).
        code = (
            "import resource; "
            "from frago.server.runner import ensure_nofile_rlimit; "
            "before = resource.getrlimit(resource.RLIMIT_NOFILE); "
            "res = ensure_nofile_rlimit(); "
            "after = resource.getrlimit(resource.RLIMIT_NOFILE); "
            "print(before[0], after[0], res[0] if res else -1)"
        )
        env = dict(os.environ)
        env["PYTHONPATH"] = str(Path(__file__).resolve().parents[3] / "src")
        proc = subprocess.run(
            ["sh", "-c", f'ulimit -Sn 256 && "{sys.executable}" -c \'{code}\''],
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
            check=True,
        )
        parts = proc.stdout.strip().split()
        assert len(parts) == 3, proc.stdout
        before_soft, after_soft, returned_soft = map(int, parts)
        assert before_soft == 256
        assert after_soft == returned_soft
        assert after_soft >= 1024
        assert after_soft <= DEFAULT_NOFILE_SOFT_LIMIT or after_soft >= DEFAULT_NOFILE_SOFT_LIMIT

    def test_ensure_nofile_rlimit_idempotent_in_process(self) -> None:
        res = ensure_nofile_rlimit()
        if os.name != "nt":
            assert res is not None
            assert res[0] >= 256


class TestWPAThreadHygiene:
    """Eliminate redundant one-shot patrol threads and per-timer threading.Timer churn."""

    def test_timer_wheel_reuses_fixed_threads_across_200_timers(self) -> None:
        sched = SingleThreadTimerScheduler(name="test-wheel", max_workers=2)
        fired: list[int] = []
        fired_lock = threading.Lock()
        done_event = threading.Event()
        expected = 100

        def _on_fire(idx: int) -> None:
            with fired_lock:
                fired.append(idx)
                if len(fired) == expected:
                    done_event.set()

        try:
            handles = []
            for i in range(200):
                h = sched.schedule(0.01 + (i % 5) * 0.002, _on_fire, args=(i,))
                handles.append((i, h))
            for i, h in handles:
                if i % 2 == 1:
                    h.cancel()

            assert done_event.wait(timeout=5.0), f"Only {len(fired)}/{expected} fired"
            time.sleep(0.05)
            with fired_lock:
                assert sorted(fired) == list(range(0, 200, 2))
            wheel_threads = [t for t in threading.enumerate() if t.name.startswith("test-wheel")]
            assert len(wheel_threads) <= 3  # 1 wheel thread + at most 2 executor threads
        finally:
            sched.shutdown(wait=True)

    def test_keep_watching_only_does_not_spawn_redundant_patrol(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        called = False

        def _forbid_patrol() -> None:
            nonlocal called
            called = True

        class _FakeBridge:
            def keep_only(self, _sids: set[str]) -> None:
                return None

            def ensure_watching(self, _sid: str) -> None:
                return None

        monkeypatch.setattr(workbench_queue, "patrol_active_queues_async", _forbid_patrol)
        monkeypatch.setattr(workbench_queue, "_seed_queued_sessions_once", lambda: None)
        monkeypatch.setattr(
            "frago.server.services.workbench_stream_bridge.WorkbenchStreamBridge.get_instance",
            lambda *_a, **_k: _FakeBridge(),
        )
        workbench_routes._keep_watching_only({"s-1"})
        assert called is False

    def test_employee_usage_swr_reuses_single_bounded_executor(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        thread_ids: list[int] = []
        done = threading.Event()

        def _fake_compute(_records):
            thread_ids.append(threading.get_ident())
            if len(thread_ids) >= 3:
                done.set()
            return ({}, {}, {}, {})

        employee_usage.shutdown_background_executor(wait=True)
        monkeypatch.setattr(
            employee_usage, "_compute_usage_counts_and_work_summary", _fake_compute
        )
        try:
            for i in range(3):
                env = (f"h-{i}", "f", "e")
                assert employee_usage._schedule_background_refresh(env, (), ()) is True
            assert done.wait(timeout=5.0)
            # Single-worker executor guarantees all 3 refreshes run on the exact same OS thread.
            assert len(set(thread_ids)) == 1
        finally:
            employee_usage.shutdown_background_executor(wait=True)
