"""WP-C regression & concurrency gate tests (G5):
- Shared bounded I/O ThreadPoolExecutor (`frago-io_*`, zero incrementing `ThreadPoolExecutor-N`)
- Batched `tmux capture-pane` reducing 19 sessions to <= 3 invocations with missing-pane fallback
- `build_tmux_argv()` cached absolute path resolution & zero-prior fallback
- FD_CLOEXEC audit for SQLite/socket/pipe FDs + verified macOS `os.posix_spawn` read-only path
- Singleflight + 2.5s TTL short cache coalescing concurrent `list_waiting()` / `list_sessions()`
"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from frago.agent_driver import tmux_cmd
from frago.server.services import environment_service, io_pool
from frago.server.services import harness_lifecycle_coordinator as hlc
from frago.server.services import tmux_sessions_service as tsvc
from frago.session.store import SessionOntologyRecord, SessionOntologyStore


class TestWPCTmuxCmdAndPosixSpawn:
    """Absolute path resolution, FD_CLOEXEC guard, and macOS posix_spawn verification."""

    def test_build_tmux_argv_resolves_cached_absolute_path_and_falls_back(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        tmux_cmd.clear_tmux_cmd_caches()
        monkeypatch.setattr(tmux_cmd.shutil, "which", lambda name: "/opt/homebrew/bin/tmux" if name == "tmux" else None)
        monkeypatch.setenv("FRAGO_TMUX_SOCKET", "iso-sock")
        assert tmux_cmd.build_tmux_argv("list-sessions") == [
            "/opt/homebrew/bin/tmux",
            "-L",
            "iso-sock",
            "list-sessions",
        ]
        assert tmux_cmd.build_tmux_argv("-V") == ["/opt/homebrew/bin/tmux", "-V"]

        # Zero-prior fallback when tmux is absent
        monkeypatch.setattr(tmux_cmd.shutil, "which", lambda _name: None)
        assert tmux_cmd.build_tmux_argv("list-sessions") == ["tmux", "-L", "iso-sock", "list-sessions"]
        tmux_cmd.clear_tmux_cmd_caches()

    def test_readonly_classification_and_macos_posix_spawn_guard(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert tmux_cmd.is_readonly_tmux_args(["list-sessions", "-F", "#{session_name}"]) is True
        assert tmux_cmd.is_readonly_tmux_args(
            ["display-message", "-p", "SEP", ";", "capture-pane", "-p", "-e", "-t", "s1"]
        ) is True
        assert tmux_cmd.is_readonly_tmux_args(["new-session", "-d", "-s", "x"]) is False
        assert tmux_cmd.is_readonly_tmux_args(
            ["display-message", "-p", "SEP", ";", "kill-session", "-t", "x"]
        ) is False

        monkeypatch.setattr(tmux_cmd.sys, "platform", "darwin")
        monkeypatch.setattr(tmux_cmd.subprocess, "_USE_POSIX_SPAWN", True, raising=False)
        monkeypatch.setattr(tmux_cmd.subprocess, "_HAVE_POSIX_SPAWN_CLOSEFROM", False, raising=False)

        assert tmux_cmd.should_use_macos_posix_spawn(["/usr/bin/tmux", "list-sessions"], readonly=True) is True
        assert tmux_cmd.should_use_macos_posix_spawn(["tmux", "list-sessions"], readonly=True) is False
        assert tmux_cmd.should_use_macos_posix_spawn(["/usr/bin/tmux", "new-session"], readonly=False) is False

    @pytest.mark.skipif(os.name == "nt", reason="POSIX FD_CLOEXEC only")
    def test_sqlite_socket_pipe_fds_all_carry_fd_cloexec(self, tmp_path: Path) -> None:
        import fcntl

        db_path = tmp_path / "cloexec-audit.db"
        store = SessionOntologyStore(db_path)
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        r_fd, w_fd = os.pipe()
        try:
            store.save(
                SessionOntologyRecord(
                    session_id="cloexec-1",
                    agent_kernel="agy",
                    origin="web",
                )
            )
            # Every Python-created socket and pipe must have FD_CLOEXEC set (PEP 446).
            for fd in (sock.fileno(), r_fd, w_fd):
                assert fcntl.fcntl(fd, fcntl.F_GETFD) & fcntl.FD_CLOEXEC, f"fd={fd} missing FD_CLOEXEC"

            # Every SQLite DB/WAL/SHM FD held by the process must also have FD_CLOEXEC set.
            if shutil.which("lsof"):
                proc = subprocess.run(
                    ["lsof", "-n", "-P", "-F", "fn", "-p", str(os.getpid())],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )
                cur_fd: int | None = None
                checked_db_fds = 0
                needle = str(db_path.resolve())
                for line in proc.stdout.splitlines():
                    if line.startswith("f"):
                        val = line[1:]
                        cur_fd = int(val) if val.isdigit() else None
                    elif line.startswith("n") and cur_fd is not None and needle in line[1:]:
                        flags = fcntl.fcntl(cur_fd, fcntl.F_GETFD)
                        assert flags & fcntl.FD_CLOEXEC, (
                            f"SQLite FD {cur_fd} ({line[1:]}) missing FD_CLOEXEC"
                        )
                        checked_db_fds += 1
                assert checked_db_fds >= 1
        finally:
            os.close(r_fd)
            os.close(w_fd)
            sock.close()
            store.close()

    @pytest.mark.skipif(sys.platform != "darwin", reason="macOS posix_spawn path test")
    def test_macos_run_tmux_readonly_hits_posix_spawn_not_fork(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Use /bin/echo as the resolved executable so conftest's tmux spawn guard is
        # never tripped while exercising the real CPython subprocess._posix_spawn path.
        echo_bin = shutil.which("echo") or "/bin/echo"
        if not Path(echo_bin).is_file():
            pytest.skip("echo binary unavailable")

        posix_spawn_calls: list[list[str]] = []
        orig_posix_spawn = subprocess.Popen._posix_spawn

        def _spy_posix_spawn(self, args, executable, *rest, **kwargs):
            posix_spawn_calls.append(list(args))
            return orig_posix_spawn(self, args, executable, *rest, **kwargs)

        monkeypatch.setattr(tmux_cmd, "resolve_tmux_executable", lambda: echo_bin)
        monkeypatch.setattr(subprocess.Popen, "_posix_spawn", _spy_posix_spawn)
        proc = tmux_cmd.run_tmux_readonly("-V", native_client=False)
        assert proc.returncode == 0
        assert "-V" in proc.stdout
        assert len(posix_spawn_calls) == 1, "Expected macOS read-only tmux to use _posix_spawn"


class TestWPCBachedCaptureAndFallback:
    """Batching 19 sessions into <= 3 invocations + resilient fallback on mid-flight session exit."""

    def test_capture_panes_batch_19_sessions_in_3_invocations(self) -> None:
        names = [f"frago-agent-s{i:02d}" for i in range(19)]
        invocations: list[list[str]] = []

        def _fake_runner(argv: list[str]) -> tuple[int, str]:
            invocations.append(argv)
            # Simulate tmux executing chained display-message and capture-pane commands
            out_parts: list[str] = []
            i = 1
            while i < len(argv):
                tok = argv[i]
                if tok == "-L":
                    i += 2
                    continue
                if tok == ";":
                    i += 1
                    continue
                if tok == "display-message" and i + 2 < len(argv) and argv[i + 1] == "-p":
                    out_parts.append(argv[i + 2] + "\n")
                    i += 3
                elif tok == "capture-pane" and i + 4 < len(argv):
                    target = argv[i + 4]
                    out_parts.append(f"\x1b[32mpane-{target}\x1b[0m\nline2-{target}\n")
                    i += 5
                else:
                    i += 1
            return 0, "".join(out_parts)

        panes = tmux_cmd.capture_panes_batch(names, batch_size=8, runner=_fake_runner)
        assert len(invocations) == 3  # ceil(19 / 8) == 3 instead of 19!
        assert set(panes.keys()) == set(names)
        for n in names:
            assert panes[n] == f"\x1b[32mpane-{n}\x1b[0m\nline2-{n}\n"

    def test_capture_panes_batch_recovers_when_middle_session_exits_mid_flight(self) -> None:
        names = ["frago-agent-a", "frago-agent-gone", "frago-agent-c"]
        invocations: list[list[str]] = []

        def _fake_runner(argv: list[str]) -> tuple[int, str]:
            invocations.append(argv)
            out_parts: list[str] = []
            i = 1
            while i < len(argv):
                tok = argv[i]
                if tok == "-L":
                    i += 2
                    continue
                if tok == ";":
                    i += 1
                    continue
                if tok == "display-message" and i + 2 < len(argv) and argv[i + 1] == "-p":
                    out_parts.append(argv[i + 2] + "\n")
                    i += 3
                elif tok == "capture-pane" and i + 4 < len(argv):
                    target = argv[i + 4]
                    if target == "frago-agent-gone":
                        # Mirror real tmux: abort remainder of `;`-chained command list with rc=1.
                        return 1, "".join(out_parts)
                    out_parts.append(f"ok:{target}\n")
                    i += 5
                else:
                    i += 1
            return 0, "".join(out_parts)

        panes = tmux_cmd.capture_panes_batch(names, batch_size=8, runner=_fake_runner)
        assert panes["frago-agent-a"] == "ok:frago-agent-a\n"
        assert panes["frago-agent-gone"] == ""
        assert panes["frago-agent-c"] == "ok:frago-agent-c\n"
        # 1 batch call + 2 targeted fallback calls for 'gone' and 'c' (not 'a' which succeeded!)
        assert len(invocations) == 3

    @pytest.mark.real_agent
    @pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux binary not installed")
    def test_capture_panes_batch_real_isolated_tmux_socket(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sock = f"frago-wpc-ut-{os.getpid()}-{int(time.time() * 1000) % 100000}"
        monkeypatch.setenv("FRAGO_TEST_REAL_STAGE", "1")
        tmux_bin = tmux_cmd.resolve_tmux_executable()
        try:
            for sname, body in (("s1", "ALPHA_PANE_1"), ("s2", "BETA_PANE_2"), ("s3", "GAMMA_PANE_3")):
                subprocess.run(
                    [tmux_bin, "-L", sock, "new-session", "-d", "-s", sname, f"printf '{body}'; sleep 15"],
                    capture_output=True,
                    timeout=5,
                    check=True,
                )
            time.sleep(0.2)
            panes = tmux_cmd.capture_panes_batch(
                ["s1", "s2", "s3"],
                batch_size=8,
                socket_name=sock,
                native_client=False,
            )
            assert "ALPHA_PANE_1" in panes["s1"]
            assert "BETA_PANE_2" in panes["s2"]
            assert "GAMMA_PANE_3" in panes["s3"]

            # Also verify graceful recovery with a nonexistent session mixed in the middle
            mixed = tmux_cmd.capture_panes_batch(
                ["s1", "does-not-exist-xyz", "s3"],
                batch_size=8,
                socket_name=sock,
                native_client=False,
            )
            assert "ALPHA_PANE_1" in mixed["s1"]
            assert mixed["does-not-exist-xyz"] == ""
            assert "GAMMA_PANE_3" in mixed["s3"]
        finally:
            subprocess.run(
                [tmux_bin, "-L", sock, "kill-server"],
                capture_output=True,
                timeout=5,
                check=False,
            )


class TestWPCSingleflightAndSharedIOPoolG5:
    """G5: Singleflight short cache coalesces concurrent callers & zero ephemeral ThreadPoolExecutor-N."""

    def test_singleflight_ttl_cache_coalesces_8_concurrent_callers(self) -> None:
        cache = tsvc._SingleflightTTLCache(ttl_s=2.5)
        compute_calls = 0
        lock = threading.Lock()
        barrier = threading.Barrier(8)

        def _slow_compute() -> list[str]:
            nonlocal compute_calls
            with lock:
                compute_calls += 1
            time.sleep(0.08)
            return ["item-a", "item-b"]

        def _caller(_idx: int) -> list[str]:
            barrier.wait(timeout=5.0)
            return cache.get_or_compute("k1", _slow_compute)

        with ThreadPoolExecutor(max_workers=8) as test_pool:
            results = list(test_pool.map(_caller, range(8)))

        assert compute_calls == 1
        assert all(r == ["item-a", "item-b"] for r in results)

        # Follow-up within TTL returns immediately without recomputing.
        again = cache.get_or_compute("k1", _slow_compute)
        assert again == ["item-a", "item-b"]
        assert compute_calls == 1

    def test_zero_incrementing_threadpoolexecutor_threads_across_repeated_probes(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        io_pool.shutdown_shared_io_executor(wait=True)
        before_tpe_names = {
            t.name for t in threading.enumerate() if t.name.startswith("ThreadPoolExecutor-")
        }

        # 1. Repeated tmux_sessions_service._capture_panes with overridden _tmux uses shared frago-io pool
        monkeypatch.setattr(tsvc, "_tmux", lambda *args: f"pane:{args[-1]}")
        for _ in range(5):
            res = tsvc._capture_panes(["frago-agent-1", "frago-agent-2", "frago-agent-3"])
            assert len(res) == 3

        # 2. Repeated harness_lifecycle_coordinator.discover_harnesses with override uses shared frago-io pool
        def _fake_hlc_tmux(*args: str) -> str:
            if args[0] == "list-sessions":
                return "frago-agent-a\t1000\t0\tsid-a\nfrago-agent-b\t1000\t0\tsid-b\n"
            if args[0] == "list-panes":
                return "frago-agent-a\tcodex\t101\nfrago-agent-b\tcodex\t102\n"
            return "› \n"

        monkeypatch.setattr(hlc, "_tmux_executor_override", _fake_hlc_tmux)
        coord = hlc.AgentHarnessLifecycleCoordinator()
        for _ in range(5):
            found = coord.discover_harnesses()
            assert len(found) == 2

        # 3. Repeated environment_service._collect_local uses shared frago-io pool
        monkeypatch.setattr(environment_service, "probe_local", lambda _id: "1.0.0")
        env_svc = environment_service.EnvironmentService()
        items = environment_service.catalog()[:4]
        for _ in range(5):
            versions = env_svc._collect_local(items, refresh=True)
            assert len(versions) == len(items)

        after_threads = list(threading.enumerate())
        new_tpe_names = {
            t.name for t in after_threads if t.name.startswith("ThreadPoolExecutor-")
        } - before_tpe_names
        frago_io_threads = [t for t in after_threads if t.name.startswith("frago-io")]

        assert not new_tpe_names, f"Unexpected ephemeral ThreadPoolExecutor threads created: {new_tpe_names}"
        assert 1 <= len(frago_io_threads) <= io_pool.DEFAULT_SHARED_IO_WORKERS
        io_pool.shutdown_shared_io_executor(wait=True)
