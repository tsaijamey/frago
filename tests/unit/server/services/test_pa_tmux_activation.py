"""Phase 3 单测：PA 本体接常驻 tmux。

PaTmuxRunner 会话复用 / bootstrap 注入语义、tmux 输出走 _handle_pa_output 路由、
rotation 驱逐 resident 会话。

后端选择本身已无测点：Phase 5 起 tmux 是唯一后端，resolve_backend() 这个恒返回
常量的函数随之删除（生产侧零调用方）。
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

import frago.server.services.primary_agent_service as pa_mod
from frago.agent_driver.tmux_session import TurnResult
from frago.server.services.pa_tmux_runner import PaTmuxRunner
from frago.server.services.primary_agent_service import PrimaryAgentService

# ── Phase 3 helpers ──────────────────────────────────────────────────────────


class FakePool:
    """A WarmSessionPool stand-in recording runs and tracking live session keys."""

    def __init__(self) -> None:
        self.live: set[str] = set()
        self.runs: list[tuple[str, str]] = []   # (session_id, prompt)
        # 每一轮实际落到 pool 的墙钟上限。缺省与真实 WarmSessionPool.run 一致（None =
        # 不设上限），故 None 就是"这一轮没有被卡表"。
        self.timeouts: list[float | None] = []
        self.evicted: list[str] = []
        self.reply_text = "[]"
        self.status = "ok"
        self.raw_delta = ""

    def has(self, session_id: str) -> bool:
        return session_id in self.live

    def peek(self, session_id: str):  # noqa: ARG002
        # 喂料门 / 收尾的真空闲判定取活会话对象。这些单测聚焦投递/挂起/轮换逻辑，
        # 不模拟真实 tmux pane，统一返回 None → 真空闲门短路（无活会话=立即放行）。
        return None

    def run(self, prompt, *, agent_type, session_id, cwd, conv_key=None, timeout_s=None, resume_hook=None):  # noqa: ARG002
        self.runs.append((session_id, prompt))
        self.timeouts.append(timeout_s)
        self.live.add(session_id)
        return TurnResult(
            text=self.reply_text, raw_delta=self.raw_delta, status=self.status, duration_ms=1,
        )

    def evict(self, session_id: str) -> bool:
        self.evicted.append(session_id)
        existed = session_id in self.live
        self.live.discard(session_id)
        return existed

    def shutdown(self) -> None:
        self.live.clear()


def _fresh_pa() -> PrimaryAgentService:
    svc = PrimaryAgentService.__new__(PrimaryAgentService)
    svc.__init__()
    return svc


# ── Phase 3 tests ────────────────────────────────────────────────────────────


def test_runner_reuses_session_and_injects_bootstrap_once():
    """同一 session_key 连发两条：首轮冷启动单轮合拼 bootstrap+msg-1，次轮只发 msg-2、复用同一会话。"""
    pool = FakePool()
    runner = PaTmuxRunner(pool=pool, cwd="/tmp", agent_type="codex")

    runner.run("thread-A", "msg-1", bootstrap="BOOT")
    runner.run("thread-A", "msg-2", bootstrap="BOOT")

    assert [sid for sid, _ in pool.runs] == ["thread-A", "thread-A"]
    assert "BOOT" in pool.runs[0][1] and "msg-1" in pool.runs[0][1]
    assert pool.runs[1][1] == "msg-2"


def test_runner_fallback_key_when_no_thread():
    pool = FakePool()
    runner = PaTmuxRunner(pool=pool, cwd="/tmp", agent_type="codex")
    runner.run(None, "msg", bootstrap="BOOT")
    assert pool.runs[0][0] == PaTmuxRunner.FALLBACK_KEY


def test_runner_evict_rebuilds_with_bootstrap():
    """evict 后下一轮 run 重新单轮合拼注入 bootstrap（会话已不在）。"""
    pool = FakePool()
    runner = PaTmuxRunner(pool=pool, cwd="/tmp", agent_type="codex")
    runner.run("thread-A", "msg-1", bootstrap="BOOT")
    assert runner.evict("thread-A") is True
    runner.run("thread-A", "msg-2", bootstrap="BOOT")
    assert len(pool.runs) == 2
    assert "BOOT" in pool.runs[0][1] and "msg-1" in pool.runs[0][1]
    assert "BOOT" in pool.runs[1][1] and "msg-2" in pool.runs[1][1]
    assert pool.evicted == ["thread-A"]


def test_ok_branch_does_not_deliver_delivery_decoupled(monkeypatch):
    """Phase 6: ok 分支 NEVER 自己 deliver——投递解耦给 transcript 持续转发器。

    dispatch 只喂 prompt + 等真空闲再返回；本轮终答由 watcher 按 transcript marker
    去重投递（见 test_pa_transcript_watcher）。这里验证 dispatch 不再双投。
    """
    svc = _fresh_pa()
    pool = FakePool()
    pool.reply_text = "你好，已经查好了。"
    svc._pa_tmux_runner = PaTmuxRunner(pool=pool, cwd="/tmp", agent_type="codex")

    # bootstrap 构建走真实路径成本高且依赖 board；mock 成轻量返回。
    monkeypatch.setattr(svc, "_build_bootstrap_prompt", lambda **kw: ("BOOT", "route"))  # noqa: ARG005

    delivered: list[tuple[str, dict]] = []

    async def _deliver(text, route):
        delivered.append((text, route))

    monkeypatch.setattr(svc, "deliver", _deliver)

    group = [{"type": "user_message", "channel": "lark", "prompt": "yo", "thread_id": "thread-A"}]
    asyncio.run(svc._dispatch_group_tmux("thread-A", group))

    assert delivered == []                  # dispatch 不投递（解耦给 watcher）
    assert pool.runs[0][0] == "thread-A"     # 同一 thread 复用同一 session_key


def test_runner_returns_full_turnresult():
    """PaTmuxRunner.run 返回整个 TurnResult（含 status / raw_delta），不再只取 .text。"""
    pool = FakePool()
    pool.reply_text = "hi"
    pool.status = "needs_input"
    pool.raw_delta = "menu"
    runner = PaTmuxRunner(pool=pool, cwd="/tmp", agent_type="codex")
    res = runner.run("thread-A", "msg")
    assert isinstance(res, TurnResult)
    assert res.text == "hi"
    assert res.status == "needs_input"
    assert res.raw_delta == "menu"


# ── 一轮 PA 任务不设墙钟上限（fix/agent-idle-timeout） ────────────────────────


def test_run_sets_no_wall_clock_by_default():
    """冷启动合拼后的单轮同样不设墙钟上限。"""
    pool = FakePool()
    runner = PaTmuxRunner(pool=pool, cwd="/tmp", agent_type="codex")

    runner.run("thread-A", "msg-1", bootstrap="BOOT")

    assert len(pool.runs) == 1
    assert "BOOT" in pool.runs[0][1] and "msg-1" in pool.runs[0][1]
    assert pool.timeouts == [None]


def test_run_and_warm_inject_bootstrap_with_the_same_cap():
    """run（单轮合拼）与无历史 warm（显式 bootstrap）都不设墙钟上限。"""
    run_pool = FakePool()
    PaTmuxRunner(pool=run_pool, cwd="/tmp", agent_type="codex").run("conv-x", "msg", bootstrap="BOOT")

    warm_pool = FakePool()
    PaTmuxRunner(pool=warm_pool, cwd="/tmp", agent_type="codex").warm("conv-x", bootstrap="BOOT")

    assert "BOOT" in run_pool.runs[0][1] and "msg" in run_pool.runs[0][1]
    assert warm_pool.runs[0][1] == "BOOT"
    assert run_pool.timeouts[0] == warm_pool.timeouts[0] is None


def test_run_still_honours_an_explicit_cap():
    """显式传正数的调用方（探活之类）不受影响——opt-in 的卡表一点没少。"""
    pool = FakePool()
    runner = PaTmuxRunner(pool=pool, cwd="/tmp", agent_type="codex")

    runner.run("thread-A", "msg", timeout_s=30.0)

    assert pool.timeouts == [30.0]


def test_dispatch_does_not_impose_a_wall_clock(monkeypatch):
    """真实派发路径不传 timeout —— 落到缺省，也就是不设上限。"""
    svc = _fresh_pa()
    pool = FakePool()
    svc._pa_tmux_runner = PaTmuxRunner(pool=pool, cwd="/tmp", agent_type="codex")
    monkeypatch.setattr(svc, "_build_bootstrap_prompt", lambda **kw: ("BOOT", "route"))  # noqa: ARG005

    async def _deliver(text, route):  # noqa: ARG001
        return None

    monkeypatch.setattr(svc, "deliver", _deliver)

    group = [{"type": "user_message", "channel": "lark", "prompt": "yo", "thread_id": "thread-A"}]
    asyncio.run(svc._dispatch_group_tmux("thread-A", group))

    assert pool.timeouts == [None]


def test_needs_input_delivers_prompt_and_suspends_without_requeue(monkeypatch):
    """status==needs_input：投递"需要你选…"回 chat，挂起 conv，不重入队列、不 rotate。"""
    svc = _fresh_pa()
    pool = FakePool()
    pool.status = "needs_input"
    pool.raw_delta = "╭────────╮\n│ Do you want to proceed?\n│ ❯ 1. Yes\n│   2. No\n╰────────╯"
    svc._pa_tmux_runner = PaTmuxRunner(pool=pool, cwd="/tmp", agent_type="codex")
    monkeypatch.setattr(svc, "_build_bootstrap_prompt", lambda **kw: ("BOOT", "route"))  # noqa: ARG005

    rotated: list[str | None] = []

    async def _rot(tid=None):
        rotated.append(tid)

    monkeypatch.setattr(svc, "_rotate_tmux_session", _rot)
    # 让 token 超阈值，验证 needs_input 分支早返回、确实没触发 rotation。
    svc._accumulated_tokens["thread-A"] = pa_mod.ROTATION_TOKEN_THRESHOLD + 1

    delivered: list[tuple[str, dict]] = []

    async def _deliver(text, route):
        delivered.append((text, route))

    monkeypatch.setattr(svc, "deliver", _deliver)

    group = [{"type": "lark", "channel": "lark", "task_id": "t1", "msg_id": "m1",
              "prompt": "yo", "thread_id": "thread-A"}]
    asyncio.run(svc._dispatch_group_tmux("thread-A", group))

    assert rotated == []                        # 没 rotate
    assert "thread-A" in svc._suspended_convs   # 挂起标记
    assert len(delivered) == 1
    text, route = delivered[0]
    assert route["channel"] == "lark"
    assert route["task_id"] == "t1"
    assert "需要你选" in text
    assert "1. Yes" in text                # 菜单文本带出
    assert "╭" not in text                 # 边框 chrome 抠掉


@pytest.mark.parametrize("status", ["error", "timeout"])
def test_failed_turn_records_failed_schedule_and_redacted_diagnostics(monkeypatch, caplog, status):
    svc = _fresh_pa()
    pool = FakePool()
    pool.status = status
    secret = "pa-secret-value-123"
    long_tail = "x" * 260
    pool.reply_text = f"startup empty exit; api_key={secret}; {long_tail}"
    svc._pa_tmux_runner = PaTmuxRunner(pool=pool, cwd="/tmp", agent_type="codex")
    monkeypatch.setattr(svc, "_build_bootstrap_prompt", lambda **kw: ("", "route"))  # noqa: ARG005
    scheduler = Mock()
    svc._scheduler_service = scheduler
    svc._schedule_msg_map["msg-1"] = "schedule-1"
    svc._bootstrapping_convs.add("thread-A")
    wait_until_idle = AsyncMock()
    monkeypatch.setattr(svc, "_wait_until_truly_idle", wait_until_idle)
    delivered: list[tuple[str, dict]] = []

    async def _deliver(text, route):
        delivered.append((text, route))

    monkeypatch.setattr(svc, "deliver", _deliver)

    traces: list[dict] = []
    monkeypatch.setattr(
        "frago.telemetry.trace.trace_entry",
        lambda **kw: traces.append(kw),
    )

    group = [{
        "type": "scheduled_task",
        "channel": "lark",
        "prompt": "yo",
        "msg_id": "msg-1",
        "thread_id": "thread-A",
    }]

    with caplog.at_level("INFO"):
        asyncio.run(svc._dispatch_group_tmux("thread-A", group))

    scheduler.update_schedule_result.assert_called_once_with("schedule-1", "failed")
    assert "msg-1" not in svc._schedule_msg_map
    assert svc._total_turns.get("thread-A", 0) == 0
    assert svc._accumulated_tokens.get("thread-A", 0) == 0
    wait_until_idle.assert_not_awaited()
    assert svc._message_queue.empty()
    assert "thread-A" not in svc._bootstrapping_convs
    assert delivered == []
    assert f"status={status}" in caplog.text
    assert "startup empty exit" in caplog.text
    assert secret not in caplog.text
    assert "delivery deferred to watcher" not in caplog.text
    error_traces = [t for t in traces if t.get("data_type") == "error"]
    assert len(error_traces) == 1
    assert error_traces[0]["data"]["status"] == status
    assert secret not in error_traces[0]["data"]["detail"]
    assert len(error_traces[0]["data"]["detail"]) <= 200


def test_consecutive_error_turns_keep_failure_count_and_evict_session(monkeypatch):
    from frago.server.services.primary import dispatcher as pa_dispatcher

    svc = _fresh_pa()
    pool = FakePool()
    pool.status = "error"
    pool.reply_text = "idle-empty-exit"
    svc._pa_tmux_runner = PaTmuxRunner(pool=pool, cwd="/tmp", agent_type="codex")
    monkeypatch.setattr(svc, "_build_bootstrap_prompt", lambda **kw: ("", "route"))  # noqa: ARG005
    monkeypatch.setattr("frago.telemetry.trace.trace_entry", lambda **kw: None)  # noqa: ARG005

    for idx in range(pa_dispatcher.EVICT_AFTER_CONSECUTIVE_SEND_FAILURES):
        group = [{
            "type": "user_message",
            "channel": "lark",
            "prompt": f"yo-{idx}",
            "msg_id": f"m-{idx}",
            "thread_id": "thread-A",
        }]
        asyncio.run(svc._dispatch_group_tmux("thread-A", group))
        if idx < pa_dispatcher.EVICT_AFTER_CONSECUTIVE_SEND_FAILURES - 1:
            assert pool.evicted == []

    assert pool.evicted == ["thread-A"]
    assert svc._message_queue.empty()


def test_startup_error_and_circuit_breaker_writeback_failed_schedules(monkeypatch):
    from frago.agent_driver.tmux_session import TmuxSendError, TmuxStartupError
    from frago.server.services.primary import dispatcher as pa_dispatcher

    svc = _fresh_pa()
    pool = FakePool()
    svc._pa_tmux_runner = PaTmuxRunner(pool=pool, cwd="/tmp", agent_type="codex")
    monkeypatch.setattr(svc, "_build_bootstrap_prompt", lambda **kw: ("", "route"))  # noqa: ARG005
    monkeypatch.setattr("frago.telemetry.trace.trace_entry", lambda **kw: None)  # noqa: ARG005
    scheduler = Mock()
    svc._scheduler_service = scheduler

    # 1. TmuxStartupError drops round and releases schedule as failed
    svc._schedule_msg_map["msg-start"] = "sched-start"
    monkeypatch.setattr(
        svc._pa_tmux_runner,
        "run",
        Mock(side_effect=TmuxStartupError("boot fail", "startup tail")),
    )
    asyncio.run(svc._dispatch_group_tmux("thread-A", [{
        "type": "scheduled_task",
        "channel": "lark",
        "prompt": "yo",
        "msg_id": "msg-start",
        "thread_id": "thread-A",
    }]))
    scheduler.update_schedule_result.assert_called_with("sched-start", "failed")
    assert "msg-start" not in svc._schedule_msg_map

    # 2. Circuit breaker after MAX_DISPATCH_RETRIES also releases schedule as failed
    svc._schedule_msg_map["msg-cb"] = "sched-cb"
    monkeypatch.setattr(
        svc._pa_tmux_runner,
        "run",
        Mock(side_effect=TmuxSendError("thread-A", "send fail")),
    )
    asyncio.run(svc._dispatch_group_tmux("thread-A", [{
        "type": "scheduled_task",
        "channel": "lark",
        "prompt": "yo",
        "msg_id": "msg-cb",
        "thread_id": "thread-A",
        pa_dispatcher._DISPATCH_RETRY_KEY: pa_dispatcher.MAX_DISPATCH_RETRIES,
    }]))
    scheduler.update_schedule_result.assert_called_with("sched-cb", "failed")
    assert "msg-cb" not in svc._schedule_msg_map


def test_failed_turn_routes_through_svc_writeback_schedules(monkeypatch):
    svc = _fresh_pa()
    pool = FakePool()
    pool.status = "error"
    pool.reply_text = "failed turn"
    svc._pa_tmux_runner = PaTmuxRunner(pool=pool, cwd="/tmp", agent_type="codex")
    monkeypatch.setattr(svc, "_build_bootstrap_prompt", lambda **kw: ("", "route"))  # noqa: ARG005
    monkeypatch.setattr("frago.telemetry.trace.trace_entry", lambda **kw: None)  # noqa: ARG005
    called: list[tuple[list[dict], str]] = []
    monkeypatch.setattr(
        svc,
        "_writeback_schedules",
        lambda grp, *, status="dispatched": called.append((grp, status)),
    )

    group = [{"type": "scheduled_task", "channel": "lark", "prompt": "yo", "msg_id": "m1", "thread_id": "thread-A"}]
    asyncio.run(svc._dispatch_group_tmux("thread-A", group))

    assert len(called) == 1
    assert called[0][1] == "failed"


def test_ok_status_clears_suspended(monkeypatch):
    """status==ok：清除挂起标记（投递已解耦给 watcher，dispatch 自身不投）。"""
    svc = _fresh_pa()
    pool = FakePool()
    pool.reply_text = "好的，处理完了。"
    svc._pa_tmux_runner = PaTmuxRunner(pool=pool, cwd="/tmp", agent_type="codex")
    svc._suspended_convs.add("thread-A")
    monkeypatch.setattr(svc, "_build_bootstrap_prompt", lambda **kw: ("BOOT", "route"))  # noqa: ARG005

    delivered: list[tuple[str, dict]] = []

    async def _deliver(text, route):
        delivered.append((text, route))

    monkeypatch.setattr(svc, "deliver", _deliver)

    group = [{"type": "user_message", "channel": "lark", "prompt": "yo", "thread_id": "thread-A"}]
    asyncio.run(svc._dispatch_group_tmux("thread-A", group))

    assert "thread-A" not in svc._suspended_convs
    assert delivered == []   # dispatch 不投递


def test_rotation_evicts_resident_session_and_resets_counter():
    """token 超阈值触发 rotation → evict 该 key 并复位计数器（无 claude-p 子进程可拆）。"""
    svc = _fresh_pa()
    pool = FakePool()
    pool.live.add("thread-A")  # 假装会话已活
    svc._pa_tmux_runner = PaTmuxRunner(pool=pool, cwd="/tmp", agent_type="codex")
    svc._accumulated_tokens["thread-A"] = pa_mod.ROTATION_TOKEN_THRESHOLD + 1
    svc._rotation_count["thread-A"] = 2

    asyncio.run(svc._rotate_tmux_session("thread-A"))

    assert pool.evicted == ["thread-A"]
    assert svc._accumulated_tokens["thread-A"] == 0
    assert svc._rotation_count["thread-A"] == 3


def test_rotate_session_dispatches_to_compact_when_backend_tmux(monkeypatch, tmp_path):
    """Phase 7: rotate_session 路由到 _compact_tmux_session（就地 /compact，不再 evict）。"""
    monkeypatch.delenv("FRAGO_AGENT_DRIVER", raising=False)
    monkeypatch.setattr(pa_mod, "CONFIG_FILE", tmp_path / "config.json")  # 默认 tmux
    svc = _fresh_pa()

    called: list[str | None] = []

    async def _compact(tid=None):
        called.append(tid)

    monkeypatch.setattr(svc, "_compact_tmux_session", _compact)

    asyncio.run(svc.rotate_session(thread_id="thread-A"))
    assert called == ["thread-A"]


# ── Phase 7: token-rotation 就地 /compact ────────────────────────────────────


class _IdleSession:
    """真空闲可控的会话替身：记录 /compact 投喂，idle 标志驱动真空闲判定。"""

    def __init__(self, idle: bool = True) -> None:
        self.idle = idle
        self.sent_text: list[str] = []
        self.sent_keys: list[tuple[str, ...]] = []

    def send_text(self, text: str) -> None:
        self.sent_text.append(text)

    def send_keys(self, *keys: str) -> None:
        self.sent_keys.append(keys)


class _CompactPool(FakePool):
    """FakePool + 可注入活会话对象（peek 返回它），供 compact 路径走真分支。"""

    def __init__(self, session=None) -> None:
        super().__init__()
        self._session = session

    def peek(self, session_id: str):  # noqa: ARG002
        return self._session

    def active_ids(self) -> list[str]:
        return list(self.live)


def test_compact_idle_refuses_blind_compact_on_unsupported_kernel(monkeypatch):
    """WP-2: 对 codex/agy/opencode 等不支持内核严禁盲敲 /compact，改为复位计数并留待延迟切代。"""
    svc = _fresh_pa()
    sess = _IdleSession(idle=True)
    pool = _CompactPool(session=sess)
    pool.live.add("thread-A")
    svc._pa_tmux_runner = PaTmuxRunner(pool=pool, cwd="/tmp", agent_type="codex")
    svc._accumulated_tokens["thread-A"] = 999
    svc._total_turns["thread-A"] = 7
    svc._rotation_count["thread-A"] = 2

    monkeypatch.setattr(svc, "_is_truly_idle", lambda key: True)  # noqa: ARG005
    seeded: list[str | None] = []
    monkeypatch.setattr(svc, "_seed_marker", lambda ck: seeded.append(ck))

    asyncio.run(svc._compact_tmux_session("thread-A"))

    assert sess.sent_text == []                     # 严禁盲敲 /compact
    assert ("Enter",) not in sess.sent_keys
    assert pool.evicted == []                       # 不提前 kill
    assert svc._accumulated_tokens["thread-A"] == 0
    assert svc._total_turns["thread-A"] == 0
    assert svc._rotation_count["thread-A"] == 3
    assert seeded == []
    assert "thread-A" not in svc._compacting_convs


def test_compact_idle_claude_still_sends_slash_compact(monkeypatch):
    """claude 内核在真空闲时仍兼容 /compact，会话保活（未 evict）。"""
    svc = _fresh_pa()
    sess = _IdleSession(idle=True)
    pool = _CompactPool(session=sess)
    pool.live.add("thread-A")
    svc._pa_tmux_runner = PaTmuxRunner(pool=pool, cwd="/tmp", agent_type="claude")
    svc._accumulated_tokens["thread-A"] = 999
    svc._total_turns["thread-A"] = 7
    svc._rotation_count["thread-A"] = 2

    monkeypatch.setattr(svc, "_is_truly_idle", lambda key: True)  # noqa: ARG005
    seeded: list[str | None] = []
    monkeypatch.setattr(svc, "_seed_marker", lambda ck: seeded.append(ck))

    asyncio.run(svc._compact_tmux_session("thread-A"))

    assert sess.sent_text == ["/compact"]
    assert ("Enter",) in sess.sent_keys
    assert pool.evicted == []                      # 会话保活，NEVER kill
    assert svc._accumulated_tokens["thread-A"] == 0
    assert svc._total_turns["thread-A"] == 0
    assert svc._rotation_count["thread-A"] == 3
    assert seeded == ["thread-A"]                   # baseline 重锚
    assert "thread-A" not in svc._compacting_convs  # 完成后清标记


def test_compact_busy_skips_without_kill(monkeypatch):
    """超时仍 busy（claude）：跳过本次 compact，NEVER 发 /compact、NEVER evict、计数不动。"""
    svc = _fresh_pa()
    sess = _IdleSession(idle=False)
    pool = _CompactPool(session=sess)
    pool.live.add("thread-A")
    svc._pa_tmux_runner = PaTmuxRunner(pool=pool, cwd="/tmp", agent_type="claude")
    svc._accumulated_tokens["thread-A"] = 999
    svc._rotation_count["thread-A"] = 2

    # 喂料门立即返回（不真等），但随后真空闲检测仍为 False → 判定超时跳过。
    async def _no_wait(key):  # noqa: ARG001
        return None

    monkeypatch.setattr(svc, "_wait_until_truly_idle", _no_wait)
    monkeypatch.setattr(svc, "_is_truly_idle", lambda key: False)  # noqa: ARG005

    asyncio.run(svc._compact_tmux_session("thread-A"))

    assert sess.sent_text == []                     # 未发 /compact
    assert pool.evicted == []                       # NEVER kill
    assert svc._accumulated_tokens["thread-A"] == 999  # 计数不动
    assert svc._rotation_count["thread-A"] == 2


def test_compact_no_live_session_resets_counters_only(monkeypatch):
    """无活会话：不发 /compact、不 evict，仅复位计数（下条消息走 --resume 重建）。"""
    svc = _fresh_pa()
    pool = _CompactPool(session=None)
    svc._pa_tmux_runner = PaTmuxRunner(pool=pool, cwd="/tmp", agent_type="codex")
    svc._accumulated_tokens["thread-A"] = 999
    svc._rotation_count["thread-A"] = 5

    monkeypatch.setattr(svc, "_is_truly_idle", lambda key: True)  # noqa: ARG005

    asyncio.run(svc._compact_tmux_session("thread-A"))

    assert pool.evicted == []
    assert svc._accumulated_tokens["thread-A"] == 0
    assert svc._rotation_count["thread-A"] == 6


def test_watcher_skips_compacting_conv(monkeypatch):
    """compacting 期间转发器跳过该 conv（/compact 产出不被投递）。"""
    svc = _fresh_pa()
    pool = _CompactPool(session=_IdleSession())
    pool.live.add("thread-A")
    svc._pa_tmux_runner = PaTmuxRunner(pool=pool, cwd="/tmp", agent_type="codex")
    svc._conv_route_cache["thread-A"] = {"channel": "lark", "conv_key": "thread-A", "reply_context": {}}
    svc._compacting_convs.add("thread-A")

    polled: list[str] = []
    monkeypatch.setattr(svc, "_watch_poll", lambda ck, since: polled.append(ck) or (1.0, None))  # noqa: ARG005

    delivered: list = []
    monkeypatch.setattr(svc, "deliver", lambda *a: delivered.append(a))

    asyncio.run(svc._watch_tick())

    assert polled == []        # compacting 的 conv 根本没被 poll
    assert delivered == []
