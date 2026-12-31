"""PM-RELEASE-20261219-NEW-SESSION-RELIABILITY-1 后端 Track-BE 专项验收单测。

覆盖：
- R1 (P0): agy 冷启动防抢跑、had_baseline=False 投喂未落地/分栏偏离显式报错、
  纯冷启动 0 副作用单次干净重建自愈、独立有界认领超时+孤儿回收+人话清洗+WS 广播、
  已认领长任务不受认领超时误杀、以及与 3d5a8d4a（禁拦 ◆ New conversation）的兼容红线；
- R2 (P0): WarmSessionPool 异步后台单飞驱逐，彻底解耦 acquire() 中 open()->submit() 关键路径，
  保护在途新会话绝不被误杀；
- R3 (P1): POST /api/workbench/sessions 异步化不阻塞事件循环、员工账本 CSafeLoader + mtime
  缓存与只读员工上下文 mtime 失效感知缓存（改后即时生效零脏读）、agy_store.put_binding
  免冷导入服务端路由与免扫描 webui- 派发单、以及 frago.cli.entry agy-hook 极速快路径。
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi import FastAPI

from frago.agent_driver.drivers import agy as agy_driver
from frago.agent_driver.pool import WarmSessionPool
from frago.agent_driver.tmux_session import TmuxSendError, TmuxStartupError
from frago.employee import (
    EmployeeLedger,
    EmployeeOntologyService,
    clear_business_context_cache,
    clear_ledger_cache,
    load_ledger,
    save_ledger,
    save_post,
)
from frago.server.routes import workbench as workbench_routes
from frago.server.services import workbench_agents, workbench_new_session
from frago.session import agy_store

AGENT_VIEW_PANE = """\
 ◆ Agent View                                                │  ◆ New conversation
  ● Previous Task                                         2h │       ▄▀▀▄        Antigravity CLI 1.6.1
 ? all keys · alt+[ list                                     │ ? for shortcuts   auto · Gemini 4 Neon
"""

FRESH_NEW_CONVERSATION_PANE = """\
  ◆ New conversation
       ▄▀▀▄        Antigravity CLI 1.6.1
  ────────────────────────────────────────
  >
  ────────────────────────────────────────
  ? for shortcuts                  auto · Gemini 4 Neon · high
"""

ACTIVE_BUSY_PANE = """\
  ◆ New conversation
  > 你好
  ⣻  Generating...
  esc to cancel
"""


# ── R1 (P0): agy 冷启动首轮投喂闭环与有界认领超时 ────────────────────────


class TestR1AgyColdStartSubmitAndClaimTimeout:
    def test_ready_allows_fresh_new_conversation_and_rejects_agent_view(self) -> None:
        assert agy_driver._READY.matches(FRESH_NEW_CONVERSATION_PANE) is True
        assert agy_driver._READY.matches(AGENT_VIEW_PANE) is False
        assert agy_driver._DONE.matches(FRESH_NEW_CONVERSATION_PANE) is True
        assert agy_driver._DONE.matches(AGENT_VIEW_PANE) is False

    def test_cold_start_settle_blocks_early_agent_view_drift_zero_keystrokes(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        panes = iter([FRESH_NEW_CONVERSATION_PANE, AGENT_VIEW_PANE])
        sess = MagicMock()
        sess.session_id = "webui-cold-settle"
        sess.tmux_name = "frago-agent-webui-cold-settle"
        sess.native_session_id = False
        sess.is_cold_start_pending_first_turn.return_value = True
        sess.capture_pane.side_effect = lambda: next(panes, AGENT_VIEW_PANE)
        sess._sleep = lambda _s: None

        monkeypatch.setattr(agy_driver, "_claim_once", lambda _s: None)
        monkeypatch.setattr(agy_driver, "_transcript_size", lambda _s: None)

        with pytest.raises(TmuxSendError) as exc_info:
            agy_driver._submit(sess, "冷启动首句")

        assert exc_info.value.error_kind == "view_drifted"
        sess.send_text.assert_not_called()
        sess.send_keys.assert_not_called()

    def test_cold_start_submit_drifts_to_agent_view_mid_retry_raises_immediately(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 入口为正常新建屏，但第一次 Enter 后切入了 Agent View 分栏；
        # 必须在补发第二次 Enter 前即刻拦截抛 view_drifted，严禁继续盲按 Enter 或静默放行。
        panes = iter([FRESH_NEW_CONVERSATION_PANE, AGENT_VIEW_PANE])
        keys_sent: list[str] = []

        class _DriftingColdSession:
            session_id = "webui-drift-mid"
            tmux_name = "frago-agent-webui-drift-mid"
            cwd = "/tmp"
            native_session_id = False
            _poll_interval_s = 0.0

            def is_cold_start_pending_first_turn(self) -> bool:
                return False

            def capture_pane(self) -> str:
                return next(panes, AGENT_VIEW_PANE)

            def has_live_agent(self) -> bool:
                return True

            def send_text(self, _text: str) -> None:
                pass

            def send_keys(self, key: str) -> None:
                keys_sent.append(key)

            def _sleep(self, _s: float) -> None:
                pass

        monkeypatch.setattr(agy_driver, "_claim_once", lambda _s: None)
        monkeypatch.setattr(agy_driver, "_transcript_size", lambda _s: None)
        monkeypatch.setattr(agy_driver, "_prepare_agy_prompt", lambda p, **_k: p)

        with pytest.raises(TmuxSendError) as exc_info:
            agy_driver._submit(_DriftingColdSession(), "你好")

        assert exc_info.value.error_kind == "view_drifted"
        assert keys_sent == ["Enter"]

    def test_cold_start_submit_unconfirmed_not_busy_clears_and_raises(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 彻底修复 had_baseline=False 3 次回车未落地却静默滑入 timeout_s=0.0 无限轮询的 P0 漏洞
        keys_sent: list[str] = []

        class _SilentDropColdSession:
            session_id = "webui-silent-drop"
            tmux_name = "frago-agent-webui-silent-drop"
            cwd = "/tmp"
            native_session_id = False
            _poll_interval_s = 0.0

            def is_cold_start_pending_first_turn(self) -> bool:
                return False

            def capture_pane(self) -> str:
                return FRESH_NEW_CONVERSATION_PANE

            def has_live_agent(self) -> bool:
                return True

            def send_text(self, _text: str) -> None:
                pass

            def send_keys(self, key: str) -> None:
                keys_sent.append(key)

            def _sleep(self, _s: float) -> None:
                pass

        monkeypatch.setattr(agy_driver, "_claim_once", lambda _s: None)
        monkeypatch.setattr(agy_driver, "_transcript_size", lambda _s: None)
        monkeypatch.setattr(agy_driver, "_prepare_agy_prompt", lambda p, **_k: p)

        with pytest.raises(TmuxSendError) as exc_info:
            agy_driver._submit(_SilentDropColdSession(), "首句被吞测试")

        assert exc_info.value.error_kind == "submit_unconfirmed"
        assert keys_sent.count("Enter") == 1 + agy_driver._ENTER_RETRIES == 3
        assert "C-u" in keys_sent

    def test_cold_start_submit_allows_fallthrough_when_pane_actively_busy(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 窗格已切入 Generating... 真忙态时，不再重发 Enter，允许交由完成轮询与上层有界认领超时兜底
        panes = iter([FRESH_NEW_CONVERSATION_PANE, ACTIVE_BUSY_PANE, ACTIVE_BUSY_PANE])
        keys_sent: list[str] = []

        class _BusyColdSession:
            session_id = "webui-busy-cold"
            tmux_name = "frago-agent-webui-busy-cold"
            cwd = "/tmp"
            native_session_id = False
            _poll_interval_s = 0.0

            def is_cold_start_pending_first_turn(self) -> bool:
                return False

            def capture_pane(self) -> str:
                return next(panes, ACTIVE_BUSY_PANE)

            def has_live_agent(self) -> bool:
                return True

            def send_text(self, _text: str) -> None:
                pass

            def send_keys(self, key: str) -> None:
                keys_sent.append(key)

            def _sleep(self, _s: float) -> None:
                pass

        monkeypatch.setattr(agy_driver, "_claim_once", lambda _s: None)
        monkeypatch.setattr(agy_driver, "_transcript_size", lambda _s: None)
        monkeypatch.setattr(agy_driver, "_prepare_agy_prompt", lambda p, **_k: p)

        agy_driver._submit(_BusyColdSession(), "忙态放行测试")
        assert keys_sent == ["Enter"]

    def test_cold_start_zero_transcript_retries_once_and_recovers(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        bindings: dict[str, str] = {}
        evicted: list[str] = []
        attempts = {"n": 0}
        real_sid = "11111111-2222-3333-4444-555555555555"

        class _RetryRunner:
            def send(self, session_id, text, *, agent_type, cwd, timeout_s, native_session_id):
                attempts["n"] += 1
                if attempts["n"] == 1:
                    raise TmuxSendError(
                        session_id,
                        "agy 切入 Agent View",
                        error_kind="view_drifted",
                    )
                bindings[session_id] = real_sid
                return None

            def alias(self, _alias_id, _session_id):
                return True

            def evict(self, session_id):
                evicted.append(session_id)
                return True

        runner = _RetryRunner()
        monkeypatch.setattr(
            "frago.server.services.ui_session_runner.get_runner", lambda: runner, raising=False
        )
        monkeypatch.setattr(
            workbench_agents,
            "require_selectable",
            lambda _a: workbench_agents.WorkbenchAgent(
                agent_type="agy",
                display_name="Antigravity CLI",
                installed=True,
                path="/bin/agy",
                family="agy",
                selectable=True,
                reason=None,
                id_origin="claimed",
            ),
        )
        monkeypatch.setattr(agy_store, "get_binding", lambda h: bindings.get(h))
        monkeypatch.setattr(workbench_new_session, "_broadcast_launch_resolved", lambda _l: None)

        launch = workbench_new_session.start("agy", "/tmp", "你好")
        for t in threading.enumerate():
            if t.name.startswith(("webui-new-session-", "webui-claim-")):
                t.join(timeout=5)

        assert attempts["n"] == 2
        assert evicted == [launch.handle]
        assert launch.session_id == real_sid
        assert launch.error is None

    def test_cold_start_double_failure_fast_fails_with_humanized_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        evicted: list[str] = []
        broadcasts: list[dict] = []
        attempts = {"n": 0}

        class _AlwaysFailRunner:
            def send(self, session_id, text, *, agent_type, cwd, timeout_s, native_session_id):
                attempts["n"] += 1
                raise TmuxStartupError(
                    f"frago-agent-{session_id}",
                    "Traceback (most recent call last):\nRuntimeError: never reached ready signal",
                )

            def alias(self, _a, _s):
                return True

            def evict(self, session_id):
                evicted.append(session_id)
                return True

        runner = _AlwaysFailRunner()
        monkeypatch.setattr(
            "frago.server.services.ui_session_runner.get_runner", lambda: runner, raising=False
        )
        monkeypatch.setattr(
            workbench_agents,
            "require_selectable",
            lambda _a: workbench_agents.WorkbenchAgent(
                agent_type="agy",
                display_name="Antigravity CLI",
                installed=True,
                path="/bin/agy",
                family="agy",
                selectable=True,
                reason=None,
                id_origin="claimed",
            ),
        )
        monkeypatch.setattr(agy_store, "get_binding", lambda _h: None)
        monkeypatch.setattr(
            workbench_new_session,
            "_broadcast_launch_resolved",
            lambda launch_obj: broadcasts.append(
                {
                    "handle": launch_obj.handle,
                    "error": launch_obj.error,
                    "sid": launch_obj.session_id,
                }
            ),
        )

        launch = workbench_new_session.start("agy", "/tmp", "你好")
        for t in threading.enumerate():
            if t.name.startswith(("webui-new-session-", "webui-claim-")):
                t.join(timeout=5)

        assert attempts["n"] == 2
        assert launch.finished is True
        assert launch.session_id is None
        assert launch.error is not None
        assert "Traceback" not in launch.error
        assert "TmuxStartupError" not in launch.error
        assert "never reached ready signal" not in launch.error
        assert "冷启动未能在预期内进入就绪状态" in launch.error
        assert launch.handle in evicted
        assert len(broadcasts) == 1 and broadcasts[0]["error"] == launch.error

    def test_bounded_claim_timeout_retires_orphan_and_broadcasts(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("FRAGO_NEW_SESSION_CLAIM_TIMEOUT_S", "0.2")
        monkeypatch.setattr(workbench_new_session, "_CLAIM_POLL_INTERVAL_S", 0.05)

        evicted: list[str] = []
        broadcasts: list[dict] = []
        unblock = threading.Event()

        class _HangingRunner:
            def send(self, session_id, text, *, agent_type, cwd, timeout_s, native_session_id):
                # 模拟冷启动卡死永不返回，直到 _retire() 回收孤儿 tmux 后才退出
                unblock.wait(timeout=5.0)
                return None

            def alias(self, _a, _s):
                return True

            def evict(self, session_id):
                evicted.append(session_id)
                unblock.set()
                return True

        runner = _HangingRunner()
        monkeypatch.setattr(
            "frago.server.services.ui_session_runner.get_runner", lambda: runner, raising=False
        )
        monkeypatch.setattr(
            workbench_agents,
            "require_selectable",
            lambda _a: workbench_agents.WorkbenchAgent(
                agent_type="agy",
                display_name="Antigravity CLI",
                installed=True,
                path="/bin/agy",
                family="agy",
                selectable=True,
                reason=None,
                id_origin="claimed",
            ),
        )
        monkeypatch.setattr(agy_store, "get_binding", lambda _h: None)
        monkeypatch.setattr(
            workbench_new_session,
            "_broadcast_launch_resolved",
            lambda launch_obj: broadcasts.append(
                {
                    "handle": launch_obj.handle,
                    "error": launch_obj.error,
                    "finished": launch_obj.finished,
                }
            ),
        )

        t0 = time.monotonic()
        launch = workbench_new_session.start("agy", "/tmp", "测试有界认领超时")
        assert unblock.wait(timeout=3.0), "超过认领超时后必须立即 _retire 回收孤儿 tmux"
        elapsed = time.monotonic() - t0
        for t in threading.enumerate():
            if t.name.startswith(("webui-new-session-", "webui-claim-")):
                t.join(timeout=5)

        assert elapsed < 2.0
        assert launch.claim_timed_out is True
        assert launch.finished is True
        assert launch.session_id is None
        assert launch.error and "启动超时" in launch.error
        assert launch.handle in evicted
        assert len(broadcasts) == 1 and broadcasts[0]["error"] == launch.error

    def test_claimed_long_turn_is_never_killed_by_claim_timeout(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 红线验证：认领超时仅约束「未认领前」；一旦成功认领出真编号，
        # 长任务整轮继续保持 _FIRST_TURN_TIMEOUT_S = 0.0，绝不被认领超时误杀。
        monkeypatch.setenv("FRAGO_NEW_SESSION_CLAIM_TIMEOUT_S", "0.2")
        monkeypatch.setattr(workbench_new_session, "_CLAIM_POLL_INTERVAL_S", 0.05)

        real_sid = "22222222-3333-4444-5555-666666666666"
        bindings: dict[str, str] = {}
        evicted: list[str] = []
        turn_release = threading.Event()
        seen_timeout: list[float] = []

        class _LongTurnRunner:
            def send(self, session_id, text, *, agent_type, cwd, timeout_s, native_session_id):
                seen_timeout.append(timeout_s)
                bindings[session_id] = real_sid
                # 模拟长任务持续运行远超 0.2s 的认领超时
                turn_release.wait(timeout=5.0)
                return None

            def alias(self, _a, _s):
                return True

            def evict(self, session_id):
                evicted.append(session_id)
                return True

        runner = _LongTurnRunner()
        monkeypatch.setattr(
            "frago.server.services.ui_session_runner.get_runner", lambda: runner, raising=False
        )
        monkeypatch.setattr(
            workbench_agents,
            "require_selectable",
            lambda _a: workbench_agents.WorkbenchAgent(
                agent_type="agy",
                display_name="Antigravity CLI",
                installed=True,
                path="/bin/agy",
                family="agy",
                selectable=True,
                reason=None,
                id_origin="claimed",
            ),
        )
        monkeypatch.setattr(agy_store, "get_binding", lambda h: bindings.get(h))
        monkeypatch.setattr(workbench_new_session, "_broadcast_launch_resolved", lambda _l: None)

        launch = workbench_new_session.start("agy", "/tmp", "超长任务")
        # 等待超过 claim_timeout_s（0.2s）的两倍时间，确认长任务仍在安全运行
        time.sleep(0.45)
        assert launch.session_id == real_sid
        assert launch.claim_timed_out is False
        assert launch.error is None
        assert evicted == []

        turn_release.set()
        for t in threading.enumerate():
            if t.name.startswith(("webui-new-session-", "webui-claim-")):
                t.join(timeout=5)

        assert seen_timeout == [0.0]
        assert launch.error is None
        assert evicted == []


# ── R2 (P0): WarmSessionPool 异步后台单飞驱逐 ──────────────────────────


class TestR2WarmPoolAsyncEviction:
    def test_async_evict_decouples_slow_probe_from_acquire_and_protects_new_sessions(
        self,
    ) -> None:
        from tests.agent_driver.test_pool import _tracking_runner

        runner = _tracking_runner()
        probe_calls: list[str] = []

        def slow_reconcile_idle(sess) -> bool:
            probe_calls.append(sess.session_id)
            time.sleep(0.25)
            sess.status = "idle"
            return True

        pool = WarmSessionPool(
            max_size=2,
            runner=runner,
            reconcile_idle=slow_reconcile_idle,
            async_evict=True,
            protect_grace_s=0.05,
        )
        s1 = pool.acquire("opencode", "old-1", "/tmp")
        s2 = pool.acquire("opencode", "old-2", "/tmp")
        s1.status = "busy"
        s2.status = "busy"
        # 等旧会话过期保护窗，模拟已常驻一段时间的存量池满态
        time.sleep(0.08)

        # 并发 2 路新建会话：acquire() 必须毫秒级返回，绝不被 0.25s * 2 的全池探测拖死
        pool._protect_grace_s = 60.0
        timings: list[float] = []
        errors: list[BaseException] = []

        def _worker(sid: str) -> None:
            try:
                t0 = time.monotonic()
                pool.acquire("opencode", sid, "/tmp")
                timings.append(time.monotonic() - t0)
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        t_a = threading.Thread(target=_worker, args=("new-a",))
        t_b = threading.Thread(target=_worker, args=("new-b",))
        t_a.start()
        t_b.start()
        t_a.join(timeout=3.0)
        t_b.join(timeout=3.0)

        assert errors == []
        assert len(timings) == 2
        assert max(timings) < 0.15, f"acquire() 不应被慢探测阻塞，实测：{timings}"

        # 等待后台单飞异步驱逐完成：旧会话被回收，两个受保护的新会话完好存活
        assert pool.drain_eviction(timeout_s=5.0) is True
        assert pool.has("new-a") is True
        assert pool.has("new-b") is True
        assert not pool.has("old-1")
        assert not pool.has("old-2")
        assert "frago-agent-old-1" in runner.fake.killed
        assert "frago-agent-old-2" in runner.fake.killed
        assert len(probe_calls) >= 2


# ── R3 (P1): 路由异步化、缓存失效、agy_store 与 agy-hook 极速快路径 ──────


class TestR3AsyncRouteCachingAndHookFastPath:
    def test_post_sessions_does_not_block_event_loop_when_employee_context_slow(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        emp_dir = tmp_path / "employees"
        monkeypatch.setenv("FRAGO_EMPLOYEES_DIR", str(emp_dir))
        monkeypatch.setenv("FRAGO_HOME", str(tmp_path))
        clear_business_context_cache()
        clear_ledger_cache()

        svc = EmployeeOntologyService(base_dir=emp_dir)
        svc.hire(
            "qa-emp",
            title="测试员工",
            agent_kernel="agy",
            role_type="execution",
            description="测试异步创建",
            work_scope="测试异步创建",
            cwd=str(tmp_path),
        )

        def slow_ctx(prompt: str, employee_id: str) -> str:
            time.sleep(0.25)
            return f"<frago-employee id='{employee_id}'>ctx</frago-employee>\n\n{prompt}"

        monkeypatch.setattr(workbench_routes, "_with_employee_context", slow_ctx)
        monkeypatch.setattr(
            workbench_new_session,
            "start_with_id",
            lambda agent, cwd, prompt, **kw: workbench_new_session.PendingLaunch(
                handle="webui-async-test",
                agent_type=agent,
                display_name="Antigravity CLI",
                cwd=cwd,
                session_id=None,
                employee_id=kw.get("employee_id", ""),
            ),
        )
        monkeypatch.setattr(workbench_new_session, "bind_employee", lambda _h, _e: None)

        app = FastAPI()
        app.include_router(workbench_routes.router, prefix="/api")

        async def _run() -> tuple[list[int], int]:
            ticks = 0
            stop = asyncio.Event()

            async def _ticker() -> None:
                nonlocal ticks
                while not stop.is_set():
                    ticks += 1
                    await asyncio.sleep(0.02)

            ticker_task = asyncio.create_task(_ticker())
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                r1, r2 = await asyncio.gather(
                    client.post(
                        "/api/workbench/sessions",
                        json={"agent": "agy", "cwd": str(tmp_path), "text": "hi1", "employee": "qa-emp"},
                    ),
                    client.post(
                        "/api/workbench/sessions",
                        json={"agent": "agy", "cwd": str(tmp_path), "text": "hi2", "employee": "qa-emp"},
                    ),
                )
            stop.set()
            await ticker_task
            return [r1.status_code, r2.status_code], ticks

        codes, ticks = asyncio.run(_run())
        assert codes == [201, 201]
        # 250ms 期间若事件循环未被同步阻塞，20ms 滴答协程至少运行 >= 5 次
        assert ticks >= 5, f"事件循环疑似被同步阻塞，ticks={ticks}"

    def test_employee_context_and_ledger_cache_invalidate_immediately_on_change(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        emp_dir = tmp_path / "employees"
        slot_dir = tmp_path / "data" / "alpha"
        slot_dir.mkdir(parents=True)
        monkeypatch.setenv("FRAGO_EMPLOYEES_DIR", str(emp_dir))
        monkeypatch.setenv("FRAGO_HOME", str(tmp_path))
        clear_business_context_cache()
        clear_ledger_cache()

        svc = EmployeeOntologyService(base_dir=emp_dir)
        rec, _ = svc.hire(
            "alpha-emp",
            title="阿尔法专员",
            agent_kernel="agy",
            role_type="execution",
            description="初版职责描述",
            work_scope="初版工作范畴",
            data_slots=[str(slot_dir)],
        )
        ledger = EmployeeLedger(
            member_post_id="alpha-emp",
            glossary=[{"term": "旧术语", "meaning": "旧含义"}],
        )
        save_ledger(ledger, base_dir=emp_dir)

        block1 = svc.build_business_context_block("alpha-emp", auto_sync=False)
        assert "初版职责描述" in block1
        assert "旧术语" in block1

        # 第二次命中缓存返回一致结果
        block1_cached = svc.build_business_context_block("alpha-emp", auto_sync=False)
        assert block1_cached == block1

        # 修改账本文件 → load_ledger 与 build_business_context_block 必须立即失效无脏读
        ledger.glossary = [{"term": "新术语", "meaning": "新含义"}]
        save_ledger(ledger, base_dir=emp_dir)
        reloaded = load_ledger("alpha-emp", base_dir=emp_dir)
        assert reloaded is not None and reloaded.glossary[0]["term"] == "新术语"

        block2 = svc.build_business_context_block("alpha-emp", auto_sync=False)
        assert "新术语" in block2
        assert "旧术语" not in block2

        # 修改岗位描述 → 同样立即失效
        rec.description = "更新后职责描述"
        save_post(rec, base_dir=emp_dir)
        block3 = svc.build_business_context_block("alpha-emp", auto_sync=False)
        assert "更新后职责描述" in block3

    def test_agy_put_binding_webui_handle_skips_dispatch_scan_and_workbench_import(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(tmp_path))
        monkeypatch.setattr(agy_store, "BINDINGS_PATH", tmp_path / "agy-sessions.json")
        monkeypatch.setattr(
            "frago.session.async_dispatch.list_dispatch_jobs",
            lambda **_k: (_ for _ in ()).throw(AssertionError("webui- 把手不应全盘扫描 async_dispatch")),
        )
        monkeypatch.setattr(
            "frago.session.async_dispatch.sync_claimed_target_session_id",
            lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("webui- 把手不应调用 sync_claimed")),
        )

        ok = agy_store.put_binding(
            "webui-12345678-1234-1234-1234-1234567890ab",
            "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
            str(tmp_path),
        )
        assert ok is True
        assert (
            agy_store.get_binding("webui-12345678-1234-1234-1234-1234567890ab")
            == "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        )

    def test_cli_entry_agy_hook_fast_path_skips_importing_cli_main(self) -> None:
        # 子进程隔离实测：通过 frago.cli.entry.cli_entry 执行 agy-hook --event Stop 时，
        # frago.cli.main 绝不应被导入（跳过 45+ 子命令模块冷启动开销）。
        script = (
            "import sys, io\n"
            "sys.argv = ['frago', 'agy-hook', '--event', 'Stop']\n"
            "sys.stdin = io.StringIO('{}')\n"
            "from frago.cli.entry import cli_entry\n"
            "try:\n"
            "    cli_entry()\n"
            "except SystemExit as e:\n"
            "    assert e.code == 0, f'unexpected exit {e.code}'\n"
            "assert 'frago.cli.main' not in sys.modules, 'frago.cli.main should not be imported on agy-hook fast path'\n"
            "print('FAST_PATH_OK')\n"
        )
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("FRAGO_SESSION_ID", "FRAGO_EMPLOYEE_ID", "FRAGO_LAUNCH_HANDLE")
        }
        proc = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
        )
        assert proc.returncode == 0, f"stderr={proc.stderr!r}, stdout={proc.stdout!r}"
        assert "FAST_PATH_OK" in proc.stdout
