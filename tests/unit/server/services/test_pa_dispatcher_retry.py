"""Unit tests for PA dispatcher bounded retry, backoff, eviction, and spool cleanup (#149)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from frago.agent_driver.tmux_session import TmuxSendError, TmuxStartupError, TurnResult
from frago.server.services.primary import dispatcher as pa_dispatcher
from frago.server.services.primary_agent_service import PrimaryAgentService


def _fresh_pa() -> PrimaryAgentService:
    svc = PrimaryAgentService.__new__(PrimaryAgentService)
    svc.__init__()
    svc._build_bootstrap_prompt = lambda **kw: ("BOOT", "route")  # type: ignore[method-assign]
    svc._wait_until_truly_idle = AsyncMock(return_value=None)  # type: ignore[method-assign]
    svc._should_rotate = lambda tid=None: False  # type: ignore[method-assign]
    return svc


def _fake_resolved(kernel: str = "agy"):
    return SimpleNamespace(
        agent_kernel=kernel,
        cwd="/tmp",
        env={},
        model=None,
        profile_id="",
        kernel_profile_id="",
        employee_id=None,
        fingerprint="fp-1",
        skills=[],
        business_context_block="",
    )


class _StubRunner:
    def __init__(self, side_effects: list[object]) -> None:
        self._side_effects = list(side_effects)
        self.calls: int = 0
        self.evicted: list[str] = []

    def session(self, _key: str):
        return None

    def evict(self, key: str) -> None:
        self.evicted.append(key)

    def run(self, session_key: str, prompt: str, **kwargs):  # noqa: ARG002
        self.calls += 1
        effect = self._side_effects.pop(0)
        if callable(effect):
            effect(session_key)
        if isinstance(effect, BaseException):
            raise effect
        return effect


class TestDispatchGroupTmuxBoundedRetry:
    @pytest.mark.asyncio
    async def test_tmux_send_error_uses_exponential_backoff_evicts_and_circuit_breaks(
        self, monkeypatch
    ):
        svc = _fresh_pa()
        tid = "channel-a:room-a"
        svc._last_delivered_marker[tid] = "old-marker"
        svc._watch_mtime[tid] = 123.0

        runner = _StubRunner([
            TmuxSendError(tid, "submit unconfirmed #1"),
            TmuxSendError(tid, "submit unconfirmed #2"),
            TmuxSendError(tid, "submit unconfirmed #3"),
            TmuxSendError(tid, "submit unconfirmed #4"),
        ])
        svc._pa_tmux_runner = runner

        sleeps: list[float] = []

        async def fake_sleep(delay: float) -> None:
            sleeps.append(delay)

        monkeypatch.setattr(pa_dispatcher.asyncio, "sleep", fake_sleep)

        fake_resolver = SimpleNamespace(resolve=lambda *a, **kw: _fake_resolved("agy"))
        group = [{"type": "user_message", "msg_id": "m1", "channel": "feishu", "prompt": "hello"}]

        with patch(
            "frago.server.services.routing.channel_route_resolver.get_channel_route_resolver",
            return_value=fake_resolver,
        ):
            # Attempt 1 -> retry 1/3, backoff 2.0s, no evict yet
            await pa_dispatcher.dispatch_group_tmux(svc, tid, group, "__fallback__", "SYS")
            assert svc._message_queue.qsize() == 1
            assert runner.evicted == []
            assert sleeps == [2.0]
            group = [await svc._message_queue.get()]
            assert group[0]["_dispatch_retry_count"] == 1

            # Attempt 2 -> consecutive=2 triggers evict + marker reset, retry 2/3, backoff 4.0s
            await pa_dispatcher.dispatch_group_tmux(svc, tid, group, "__fallback__", "SYS")
            assert svc._message_queue.qsize() == 1
            assert runner.evicted == [tid]
            assert tid not in svc._last_delivered_marker
            assert tid not in svc._watch_mtime
            assert sleeps == [2.0, 4.0]
            group = [await svc._message_queue.get()]
            assert group[0]["_dispatch_retry_count"] == 2

            # Attempt 3 -> retry 3/3, backoff 8.0s
            await pa_dispatcher.dispatch_group_tmux(svc, tid, group, "__fallback__", "SYS")
            assert svc._message_queue.qsize() == 1
            assert sleeps == [2.0, 4.0, 8.0]
            group = [await svc._message_queue.get()]
            assert group[0]["_dispatch_retry_count"] == 3

            # Attempt 4 -> exceeds MAX_DISPATCH_RETRIES (3) -> circuit-break, NOT re-enqueued
            await pa_dispatcher.dispatch_group_tmux(svc, tid, group, "__fallback__", "SYS")
            assert svc._message_queue.empty()
            assert sleeps == [2.0, 4.0, 8.0]
            assert tid not in getattr(svc, "_dispatch_consecutive_failures", {})

    @pytest.mark.asyncio
    async def test_preflight_rejection_evicts_immediately_and_recovers_on_next_attempt(
        self, monkeypatch
    ):
        svc = _fresh_pa()
        tid = "channel-a:room-b"
        runner = _StubRunner([
            TmuxSendError(tid, "submit unconfirmed", tail="Eligibility check failed (EOF)"),
            TurnResult(text="恢复成功", raw_delta="", status="ok", duration_ms=10),
        ])
        svc._pa_tmux_runner = runner
        monkeypatch.setattr(pa_dispatcher.asyncio, "sleep", AsyncMock(return_value=None))

        fake_resolver = SimpleNamespace(resolve=lambda *a, **kw: _fake_resolved("agy"))
        group = [{"type": "user_message", "msg_id": "m2", "channel": "feishu", "prompt": "hi"}]

        with patch(
            "frago.server.services.routing.channel_route_resolver.get_channel_route_resolver",
            return_value=fake_resolver,
        ):
            # Preflight rejection triggers immediate evict on first failure
            await pa_dispatcher.dispatch_group_tmux(svc, tid, group, "__fallback__", "SYS")
            assert runner.evicted == [tid]
            assert svc._message_queue.qsize() == 1

            retried_group = [await svc._message_queue.get()]
            await pa_dispatcher.dispatch_group_tmux(svc, tid, retried_group, "__fallback__", "SYS")
            assert svc._message_queue.empty()
            assert "_dispatch_retry_count" not in retried_group[0]
            assert tid not in getattr(svc, "_dispatch_consecutive_failures", {})

    @pytest.mark.asyncio
    async def test_failed_dispatch_cleans_new_agy_spool_files_without_touching_others(
        self, monkeypatch, tmp_path
    ):
        monkeypatch.setenv("FRAGO_AGY_PROMPT_SPOOL_DIR", str(tmp_path))
        monkeypatch.setattr(pa_dispatcher.asyncio, "sleep", AsyncMock(return_value=None))

        svc = _fresh_pa()
        tid = "channel-a:room-c"
        safe_sid = pa_dispatcher._safe_agy_sid(tid)

        preexisting = tmp_path / f"prompt-{safe_sid}-1000-1.md"
        preexisting.write_text("old prompt", encoding="utf-8")
        other_session = tmp_path / "prompt-other_room-1000-2.md"
        other_session.write_text("other session", encoding="utf-8")

        created_files: list = []

        def _fail_with_spool(key: str):
            spooled = tmp_path / f"prompt-{pa_dispatcher._safe_agy_sid(key)}-2000-3.md"
            spooled.write_text("failed prompt", encoding="utf-8")
            created_files.append(spooled)
            raise TmuxSendError(key, "submit unconfirmed")

        def _startup_fail_with_spool(key: str):
            spooled = tmp_path / f"employee-{pa_dispatcher._safe_agy_sid(key)}-3000-4.md"
            spooled.write_text("failed startup", encoding="utf-8")
            created_files.append(spooled)
            raise TmuxStartupError(key, "startup failed")

        runner = _StubRunner([_fail_with_spool, _startup_fail_with_spool])
        svc._pa_tmux_runner = runner
        fake_resolver = SimpleNamespace(resolve=lambda *a, **kw: _fake_resolved("agy"))
        group = [{"type": "user_message", "msg_id": "m3", "channel": "feishu", "prompt": "long"}]

        with patch(
            "frago.server.services.routing.channel_route_resolver.get_channel_route_resolver",
            return_value=fake_resolver,
        ):
            await pa_dispatcher.dispatch_group_tmux(svc, tid, group, "__fallback__", "SYS")
            assert len(created_files) == 1
            assert not created_files[0].exists()
            assert preexisting.exists()
            assert other_session.exists()

            retried_group = [await svc._message_queue.get()]
            await pa_dispatcher.dispatch_group_tmux(svc, tid, retried_group, "__fallback__", "SYS")
            assert len(created_files) == 2
            assert not created_files[1].exists()
            assert preexisting.exists()
            assert other_session.exists()
            assert svc._message_queue.empty()


class TestDispatchGroupBusy:
    class _WarmPool:
        """Keep the real runner's on_ready and reuse semantics in the test."""

        def __init__(self, tid: str, outcomes):
            self.tid = tid
            self.live = SimpleNamespace(session_id=tid, is_alive=lambda: True, has_live_agent=lambda: True)
            self.outcomes = list(outcomes)
            self.prompts = []
            self.evicted = []

        def has(self, key):
            return key == self.tid and self.live is not None

        def peek(self, key):
            return self.live if self.has(key) else None

        def run(self, prompt, **_kwargs):
            self.prompts.append(prompt)
            outcome = self.outcomes.pop(0)
            if callable(outcome):
                outcome = outcome()
            if isinstance(outcome, BaseException):
                raise outcome
            if self.live is None:
                self.live = SimpleNamespace(session_id=self.tid, is_alive=lambda: True, has_live_agent=lambda: True)
            return outcome

        def evict(self, key):
            self.evicted.append(key)
            return True

    @staticmethod
    def _busy(tid):
        return TmuxSendError(tid, "pane is generating", error_kind="busy")

    def _prepare(self, monkeypatch, outcomes):
        from frago.server.services.pa_tmux_runner import PaTmuxRunner

        svc = _fresh_pa()
        tid = "channel-a:busy-room"
        svc._last_delivered_marker[tid] = "delivered-before-callback"
        svc._watch_mtime[tid] = 123.0
        pool = self._WarmPool(tid, outcomes(tid))
        runner = PaTmuxRunner(pool=pool, cwd="/tmp", agent_type="agy")
        monkeypatch.setattr(runner, "_register_channel_session", lambda *a, **kw: None)
        svc._pa_tmux_runner = runner
        monkeypatch.setattr(svc, "_seed_marker",
                            lambda key: svc._last_delivered_marker.__setitem__(key, "unforwarded-callback"))
        monkeypatch.setattr(svc, "_is_truly_idle", lambda key: True)
        monkeypatch.setattr(pa_dispatcher.asyncio, "sleep", AsyncMock())
        resolver = SimpleNamespace(resolve=lambda *a, **kw: _fake_resolved("agy"))
        monkeypatch.setattr(
            "frago.server.services.routing.channel_route_resolver.get_channel_route_resolver",
            lambda: resolver,
        )
        group = [{"type": "user_message", "msg_id": "busy-msg", "channel": "feishu", "prompt": "new message"}]
        return svc, tid, group, pool

    @pytest.mark.asyncio
    async def test_busy_waits_in_order_beyond_hard_retry_limit_without_eviction(self, monkeypatch):
        svc, tid, group, pool = self._prepare(
            monkeypatch, lambda key: [self._busy(key) for _ in range(4)] + [
                TurnResult(text="ok", raw_delta="", status="ok", duration_ms=10)
            ],
        )
        pa_dispatcher._consecutive_failures_map(svc)[tid] = 1
        await pa_dispatcher.dispatch_group_tmux(svc, tid, group, "__fallback__", "SYS")
        assert len(pool.prompts) == 5
        assert len(set(pool.prompts)) == 1
        assert pool.evicted == []
        assert svc._message_queue.empty()
        assert "_dispatch_retry_count" not in group[0]
        assert tid not in pa_dispatcher._consecutive_failures_map(svc)
        assert svc._last_delivered_marker[tid] == "delivered-before-callback"
        assert svc._watch_mtime[tid] == 123.0
        assert tid not in svc._bootstrapping_convs

    @pytest.mark.asyncio
    async def test_busy_timeout_does_not_evict_or_count_as_hard_failure(self, monkeypatch):
        svc, tid, group, pool = self._prepare(monkeypatch, lambda key: [self._busy(key)])
        svc._watch_config = {**svc._watch_config, "feeding_gate_max_seconds": 0.0}
        pa_dispatcher._consecutive_failures_map(svc)[tid] = 1
        writeback = Mock()
        monkeypatch.setattr(pa_dispatcher, "_writeback_schedules_for", writeback)
        await pa_dispatcher.dispatch_group_tmux(svc, tid, group, "__fallback__", "SYS")
        assert pool.evicted == []
        assert len(pool.prompts) == 1
        assert svc._message_queue.empty()
        assert pa_dispatcher._consecutive_failures_map(svc)[tid] == 1
        assert svc._last_delivered_marker[tid] == "delivered-before-callback"
        assert svc._watch_mtime[tid] == 123.0
        writeback.assert_called_once_with(svc, group, status="failed")
        assert tid not in svc._bootstrapping_convs

    @pytest.mark.asyncio
    async def test_hard_failure_after_busy_counts_only_as_first_hard_retry(self, monkeypatch):
        svc, tid, group, pool = self._prepare(
            monkeypatch, lambda key: [self._busy(key), TmuxSendError(key, "submit unconfirmed")],
        )
        await pa_dispatcher.dispatch_group_tmux(svc, tid, group, "__fallback__", "SYS")
        assert len(pool.prompts) == 2
        assert pool.evicted == []
        assert pa_dispatcher._consecutive_failures_map(svc)[tid] == 1
        assert svc._message_queue.qsize() == 1
        assert group[0]["_dispatch_retry_count"] == 1


    @pytest.mark.asyncio
    async def test_wait_preserves_watcher_progress_and_only_retries_once_idle(self, monkeypatch):
        svc, tid, group, pool = self._prepare(
            monkeypatch, lambda key: [self._busy(key),
                TurnResult(text="ok", raw_delta="", status="ok", duration_ms=10)],
        )
        idle_checks = iter([False, False, True])
        monkeypatch.setattr(svc, "_is_truly_idle", lambda _key: next(idle_checks))

        async def during_wait(_delay):
            assert len(pool.prompts) == 1
            assert tid not in svc._bootstrapping_convs
            # The independent watcher delivers the callback before our retry.
            svc._last_delivered_marker[tid] = "callback-delivered"
            svc._watch_mtime[tid] = 124.0

        monkeypatch.setattr(pa_dispatcher.asyncio, "sleep", AsyncMock(side_effect=during_wait))
        await pa_dispatcher.dispatch_group_tmux(svc, tid, group, "__fallback__", "SYS")
        assert len(pool.prompts) == 2
        assert pool.evicted == []
        assert svc._last_delivered_marker[tid] == "callback-delivered"
        assert svc._watch_mtime[tid] == 124.0

    @pytest.mark.asyncio
    async def test_cold_bootstrap_still_seeds_new_session(self, monkeypatch):
        svc, tid, group, pool = self._prepare(
            monkeypatch, lambda _key: [
                TurnResult(text="bootstrap", raw_delta="", status="ok", duration_ms=10),
                TurnResult(text="ok", raw_delta="", status="ok", duration_ms=10),
            ],
        )
        pool.live = None
        await pa_dispatcher.dispatch_group_tmux(svc, tid, group, "__fallback__", "SYS")
        assert len(pool.prompts) == 2
        assert pool.evicted == []
        assert svc._last_delivered_marker[tid] == "unforwarded-callback"
        assert tid not in svc._bootstrapping_convs


    @pytest.mark.asyncio
    async def test_callback_spool_created_while_busy_is_not_cleaned_after_hard_failure(
        self, monkeypatch, tmp_path
    ):
        monkeypatch.setenv("FRAGO_AGY_PROMPT_SPOOL_DIR", str(tmp_path))
        tid = "channel-a:busy-room"
        safe_sid = pa_dispatcher._safe_agy_sid(tid)
        callback_spool = tmp_path / f"prompt-{safe_sid}-1000-1.md"
        failed_spool = tmp_path / f"prompt-{safe_sid}-2000-2.md"

        def hard_failure():
            failed_spool.write_text("failed retry", encoding="utf-8")
            return TmuxSendError(tid, "submit unconfirmed")

        svc, tid, group, pool = self._prepare(
            monkeypatch, lambda key: [self._busy(key), hard_failure],
        )

        async def during_wait(_delay):
            if len(pool.prompts) == 1:
                callback_spool.write_text("callback prompt", encoding="utf-8")

        monkeypatch.setattr(pa_dispatcher.asyncio, "sleep", AsyncMock(side_effect=during_wait))
        await pa_dispatcher.dispatch_group_tmux(svc, tid, group, "__fallback__", "SYS")
        assert len(pool.prompts) == 2
        assert callback_spool.read_text(encoding="utf-8") == "callback prompt"
        assert not failed_spool.exists()
        assert svc._message_queue.qsize() == 1

    @pytest.mark.asyncio
    async def test_busy_probe_error_does_not_trigger_hard_failure(self, monkeypatch):
        svc, tid, group, pool = self._prepare(
            monkeypatch, lambda key: [self._busy(key),
                TurnResult(text="ok", raw_delta="", status="ok", duration_ms=10)],
        )
        probe = Mock(side_effect=[OSError("temporary probe failure"), True])
        monkeypatch.setattr(svc, "_is_truly_idle", probe)
        await pa_dispatcher.dispatch_group_tmux(svc, tid, group, "__fallback__", "SYS")
        assert len(pool.prompts) == 2
        assert pool.evicted == []
        assert svc._message_queue.empty()
        assert probe.call_count == 2


    @pytest.mark.asyncio
    async def test_cached_session_without_live_agent_still_seeds_baseline(self, monkeypatch):
        svc, tid, group, pool = self._prepare(
            monkeypatch, lambda _key: [
                TurnResult(text="ok", raw_delta="", status="ok", duration_ms=10),
            ],
        )
        pool.live.has_live_agent = lambda: False
        await pa_dispatcher.dispatch_group_tmux(svc, tid, group, "__fallback__", "SYS")
        assert len(pool.prompts) == 1
        assert svc._last_delivered_marker[tid] == "unforwarded-callback"
