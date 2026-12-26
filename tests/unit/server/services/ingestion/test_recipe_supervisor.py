"""Tests for RecipeSupervisor — the generic recipe daemon supervision core.

These exercise the spawn / backoff-restart / teardown loop and the
restart_policy semantics without a real recipe, by stubbing the spawn to return
a controllable fake subprocess.
"""

import asyncio
import time

import pytest

from frago.server.services.recipe_supervisor import (
    LogSink,
    RecipeSupervisor,
    SupervisedRecipe,
)


class _FakeStream:
    """Minimal asyncio StreamReader stand-in: yields queued lines then EOF."""

    def __init__(self, lines: list[bytes]) -> None:
        self._lines = list(lines)

    async def readline(self) -> bytes:
        if self._lines:
            return self._lines.pop(0)
        return b""  # EOF


class _FakeProc:
    """Controllable subprocess stand-in for RecipeSupervisor._spawn."""

    def __init__(self, returncode: int = 0, stdout_lines: list[bytes] | None = None) -> None:
        self.returncode = returncode
        self.pid = 4242
        self.stdout = _FakeStream(stdout_lines or [])
        self.stderr = _FakeStream([])
        self.terminated = False
        self.killed = False

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = self.returncode if self.returncode is not None else -15

    def kill(self) -> None:
        self.killed = True

    async def wait(self) -> int:
        return self.returncode


def _supervisor(spec: SupervisedRecipe, procs: list[_FakeProc], stop_event=None):
    """Build a supervisor whose _spawn pops from a scripted list of fake procs."""
    sup = RecipeSupervisor(spec, LogSink(spec.label), runner=object(), stop_event=stop_event)
    spawn_calls: list[int] = []

    async def fake_spawn():
        spawn_calls.append(1)
        if not procs:
            # Out of scripted procs: hand back a clean exiter so the loop keeps
            # turning until stop_event ends it (used by the "always" case).
            return _FakeProc(returncode=0)
        return procs.pop(0)

    sup._spawn = fake_spawn  # type: ignore[method-assign]
    sup._spawn_calls = spawn_calls  # type: ignore[attr-defined]
    return sup


@pytest.mark.asyncio
async def test_on_failure_restarts_after_nonzero_exit():
    """on-failure: a crash (returncode != 0) triggers a backoff restart."""
    spec = SupervisedRecipe(
        recipe="x", restart_policy="on-failure",
        initial_backoff=0, max_backoff=0, startup_delay=0,
    )
    procs = [_FakeProc(returncode=1), _FakeProc(returncode=0)]
    sup = _supervisor(spec, procs)

    await asyncio.wait_for(sup.run(), timeout=2)
    # First proc crashed → restart; second exited cleanly → stop. 2 spawns.
    assert len(sup._spawn_calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reset_code,reset_duration,policy",
    [(1, 8, "on-failure"), (0, 1, "always"), (-15, 1, "always"), (-2, 1, "always")],
)
async def test_crash_backoff_grows_until_a_stable_or_clean_run(
    monkeypatch, reset_code, reset_duration, policy
):
    from types import SimpleNamespace

    from frago.server.services import recipe_supervisor

    spec = SupervisedRecipe(
        recipe="x", restart_policy=policy,
        initial_backoff=2, max_backoff=8, startup_delay=0,
    )
    procs = [_FakeProc(1) for _ in range(4)]
    procs.extend([_FakeProc(reset_code), _FakeProc(1), _FakeProc(0)])
    sup = _supervisor(spec, procs)
    durations = iter([1, 1, 1, 1, reset_duration, 1, 0])
    delays = []
    clock = 0.0

    async def fake_pump(proc):
        nonlocal clock
        clock += next(durations)
        if policy == "always" and len(sup._spawn_calls) == 7:
            sup._stop_event.set()

    async def expire(awaitable, timeout):
        awaitable.close()
        delays.append(timeout)
        raise TimeoutError

    monkeypatch.setattr(sup, "_pump", fake_pump)
    monkeypatch.setattr(recipe_supervisor, "time", SimpleNamespace(monotonic=lambda: clock))
    monkeypatch.setattr(recipe_supervisor.asyncio, "wait_for", expire)

    await sup.run()

    # Four short crashes grow to the cap; a stable or clean run resets it.
    assert delays == [2, 4, 8, 8, 2, 4]
    assert len(sup._spawn_calls) == 7


@pytest.mark.asyncio
async def test_on_failure_stops_after_clean_exit():
    """on-failure: a clean exit (0) on the first run means no restart."""
    spec = SupervisedRecipe(
        recipe="x", restart_policy="on-failure",
        initial_backoff=0, max_backoff=0, startup_delay=0,
    )
    procs = [_FakeProc(returncode=0), _FakeProc(returncode=0)]
    sup = _supervisor(spec, procs)

    await asyncio.wait_for(sup.run(), timeout=2)
    assert len(sup._spawn_calls) == 1


@pytest.mark.asyncio
async def test_never_does_not_restart():
    """never: even a crash does not restart."""
    spec = SupervisedRecipe(
        recipe="x", restart_policy="never",
        initial_backoff=0, max_backoff=0, startup_delay=0,
    )
    procs = [_FakeProc(returncode=1), _FakeProc(returncode=0)]
    sup = _supervisor(spec, procs)

    await asyncio.wait_for(sup.run(), timeout=2)
    assert len(sup._spawn_calls) == 1


@pytest.mark.asyncio
async def test_always_restarts_even_on_clean_exit():
    """always: a clean exit still triggers a restart; stop_event ends the loop."""
    spec = SupervisedRecipe(
        recipe="x", restart_policy="always",
        initial_backoff=0, max_backoff=0, startup_delay=0,
    )
    stop_event = asyncio.Event()
    procs = [_FakeProc(returncode=0), _FakeProc(returncode=0)]
    sup = _supervisor(spec, procs, stop_event=stop_event)

    async def stopper():
        # Let two clean exits restart, then end the loop.
        while len(sup._spawn_calls) < 2:
            await asyncio.sleep(0.01)
        stop_event.set()

    await asyncio.gather(
        asyncio.wait_for(sup.run(), timeout=2),
        stopper(),
    )
    assert len(sup._spawn_calls) >= 2


@pytest.mark.asyncio
async def test_stdout_lines_routed_to_sink():
    """Each stdout line is handed to the sink while the process is alive."""
    spec = SupervisedRecipe(
        recipe="x", restart_policy="never",
        initial_backoff=0, max_backoff=0, startup_delay=0,
    )
    received: list[bytes] = []

    class _CaptureSink:
        async def on_stdout_line(self, line: bytes) -> None:
            received.append(line)

        async def on_stderr_line(self, line: bytes) -> None:
            pass

    sup = RecipeSupervisor(spec, _CaptureSink(), runner=object(), stop_event=asyncio.Event())
    proc = _FakeProc(returncode=0, stdout_lines=[b'{"type":"message"}\n', b"plain\n"])

    async def fake_spawn():
        return proc

    sup._spawn = fake_spawn  # type: ignore[method-assign]
    await asyncio.wait_for(sup.run(), timeout=2)
    assert received == [b'{"type":"message"}\n', b"plain\n"]


@pytest.mark.asyncio
async def test_stop_event_terminates_running_proc():
    """stop_event set during pump → loop exits and the live proc is terminated."""
    spec = SupervisedRecipe(
        recipe="x", restart_policy="always",
        initial_backoff=0, max_backoff=0, startup_delay=0,
    )
    stop_event = asyncio.Event()

    # A proc that never yields stdout (readline blocks) so pump waits on stop_event.
    class _BlockingStream:
        async def readline(self) -> bytes:
            await asyncio.sleep(3600)
            return b""

    proc = _FakeProc(returncode=None)
    proc.stdout = _BlockingStream()
    proc.stderr = _FakeStream([])

    sup = RecipeSupervisor(spec, LogSink("x"), runner=object(), stop_event=stop_event)

    async def fake_spawn():
        return proc

    sup._spawn = fake_spawn  # type: ignore[method-assign]

    async def stopper():
        await asyncio.sleep(0.05)
        stop_event.set()

    await asyncio.gather(asyncio.wait_for(sup.run(), timeout=2), stopper())
    assert proc.terminated is True


@pytest.mark.asyncio
async def test_a_daemon_that_died_logs_what_isolation_refused(monkeypatch, caplog):
    """A crashed daemon's refusals go to the server log — the only place a
    person reading about a daemon looks."""
    from frago.recipes import isolation

    seen: list[tuple[str, float]] = []

    def fake_explain(marker, since):
        seen.append((marker, since))
        return "隔离拦下了这次运行的 1 处文件访问"

    monkeypatch.setattr(isolation, "explain_refusals", fake_explain)
    sup = RecipeSupervisor(SupervisedRecipe(recipe="x"), LogSink("x"),
                           runner=object(), stop_event=asyncio.Event())
    sup._marker = "frago-run-daemon-x-1"
    sup._spawned_at = time.time()
    with caplog.at_level("WARNING"):
        await sup._report_refusals(_FakeProc(returncode=1))
        await sup._report_refusals(_FakeProc(returncode=0))
    assert [one[0] for one in seen] == ["frago-run-daemon-x-1"]   # 干净退出不查
    assert "隔离拦下了" in caplog.text


@pytest.mark.asyncio
async def test_a_restart_does_not_wait_for_the_refusal_report(monkeypatch):
    """读系统日志要几秒；一个死掉的常驻配方得立刻回来。实测过一次 48 秒的重启，
    等的就是这份诊断。"""
    from frago.recipes import isolation

    started = asyncio.Event()

    async def never_finishes(*_a, **_kw):
        started.set()
        await asyncio.sleep(3600)

    monkeypatch.setattr(asyncio, "to_thread", never_finishes)
    monkeypatch.setattr(isolation, "explain_refusals", lambda *_: "")
    spec = SupervisedRecipe(recipe="x", restart_policy="on-failure",
                            initial_backoff=0, max_backoff=0, startup_delay=0)
    sup = _supervisor(spec, [_FakeProc(returncode=1), _FakeProc(returncode=0)])
    sup._marker = "frago-run-daemon-x-1"
    sup._spawned_at = time.time()

    await asyncio.wait_for(sup.run(), timeout=2)
    assert len(sup._spawn_calls) == 2        # 崩了之后照常重起，没等诊断
    assert started.is_set()                  # 诊断确实起了，只是在一边跑
    for task in list(sup._reports):
        task.cancel()


@pytest.mark.asyncio
async def test_only_the_last_few_minutes_are_looked_at(monkeypatch):
    """跑了一整天的常驻配方，要的是它死前那几分钟，不是一整天的系统日志。"""
    from frago.recipes import isolation

    seen: list[float] = []
    monkeypatch.setattr(isolation, "explain_refusals",
                        lambda marker, since: seen.append(since) or "")
    sup = RecipeSupervisor(SupervisedRecipe(recipe="x"), LogSink("x"),
                           runner=object(), stop_event=asyncio.Event())
    sup._marker = "frago-run-daemon-x-1"
    sup._spawned_at = time.time() - 86400
    await sup._report_refusals(_FakeProc(returncode=1))
    assert seen and seen[0] >= time.time() - sup.REFUSAL_LOOKBACK - 5


def test_should_restart_matrix():
    """_should_restart truth table across policies and exit codes."""
    def sup(policy):
        return RecipeSupervisor(
            SupervisedRecipe(recipe="x", restart_policy=policy),
            LogSink("x"), runner=object(), stop_event=asyncio.Event(),
        )

    assert sup("always")._should_restart(0) is True
    assert sup("always")._should_restart(1) is True
    assert sup("never")._should_restart(0) is False
    assert sup("never")._should_restart(1) is False
    assert sup("on-failure")._should_restart(0) is False
    assert sup("on-failure")._should_restart(1) is True
    assert sup("on-failure")._should_restart(None) is True  # spawn failure → restart


@pytest.mark.asyncio
async def test_graceful_stop_event_logs_info_and_skips_refusal_report(monkeypatch, caplog):
    """#158: stop_event shutdown logs INFO (not WARNING) and does not call explain_refusals."""
    from frago.recipes import isolation

    called: list[tuple[str, float]] = []
    monkeypatch.setattr(
        isolation,
        "explain_refusals",
        lambda marker, since: called.append((marker, since)) or "misleading bwrap hint",
    )

    spec = SupervisedRecipe(
        recipe="feishu_stream_messages",
        restart_policy="always",
        initial_backoff=0,
        max_backoff=0,
        startup_delay=0,
    )
    stop_event = asyncio.Event()

    class _BlockingStream:
        async def readline(self) -> bytes:
            await asyncio.sleep(3600)
            return b""

    proc = _FakeProc(returncode=None)
    proc.stdout = _BlockingStream()
    proc.stderr = _FakeStream([])

    sup = RecipeSupervisor(spec, LogSink("x"), runner=object(), stop_event=stop_event)
    sup._marker = "frago-run-daemon-x-1"
    sup._spawned_at = time.time()

    async def fake_spawn():
        return proc

    sup._spawn = fake_spawn  # type: ignore[method-assign]

    async def stopper():
        await asyncio.sleep(0.05)
        stop_event.set()

    with caplog.at_level("INFO", logger="frago.server.services.recipe_supervisor"):
        await asyncio.gather(asyncio.wait_for(sup.run(), timeout=2), stopper())
        await asyncio.sleep(0)

    assert called == []
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert warnings == []
    assert any(r.levelname == "INFO" and "stopped" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_sigterm_and_sigint_exit_downgrade_log_and_skip_refusals(monkeypatch, caplog):
    """#158: SIGTERM/SIGINT exits downgrade to INFO and skip Linux sandbox refusal hints."""
    import signal

    from frago.recipes import isolation

    called: list[tuple[str, float]] = []
    monkeypatch.setattr(
        isolation,
        "explain_refusals",
        lambda marker, since: called.append((marker, since)) or "misleading bwrap hint",
    )

    for sig in (signal.SIGTERM, signal.SIGINT):
        caplog.clear()
        spec = SupervisedRecipe(
            recipe="feishu_stream_messages",
            restart_policy="never",
            initial_backoff=0,
            max_backoff=0,
            startup_delay=0,
        )
        proc = _FakeProc(returncode=-int(sig))
        sup = _supervisor(spec, [proc])
        sup._marker = "frago-run-daemon-x-2"
        sup._spawned_at = time.time()

        with caplog.at_level("INFO", logger="frago.server.services.recipe_supervisor"):
            await asyncio.wait_for(sup.run(), timeout=2)
            await sup._report_refusals(proc)

        assert called == []
        warnings = [r for r in caplog.records if r.levelname == "WARNING"]
        assert warnings == []
        assert any(
            r.levelname == "INFO" and "termination signal" in r.getMessage()
            for r in caplog.records
        )

