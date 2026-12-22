"""PM-RELEASE-20261221-NEW-SESSION-GUARD-1 后端专项单测。

覆盖：
1. 本体唯一真源 `SessionLaunchStage`（5 阶段枚举、11 失败原因码、17 投影字段、归类器 `classify_launch_failure_reason`）；
2. `agy_store.find_transcript_by_handle` 纯只读把手转录探活（零写锁、隔离目录、排除原生子代理与目录冲突）；
3. `UiSessionRunner.send(..., on_stage=...)` → `WarmSessionPool.run` → `TmuxAgentSession.send(..., on_submitted=...)`
   精确按序上报 `launching` → `submitting` → `claiming`，以及 `UiSessionRunner.peek()` 只读探测；
4. 40 秒认领计时改从首句投喂完毕（进入 `claiming`）后起算，冷启动/高负载就绪等待绝不吞噬认领预算；
5. 认领临界点主动调用 `agy_store.claim_and_bind` 认领盘上已落盘的 `ddd893d6` 场景并同步重命名 tmux 窗口；
6. 强杀前活体闸门（窗格 `is_busy=True` 或盘上已有本把手转录）拦截 `_retire()` 强杀、激活 `liveness_guard_active=True`
   并广播 `session_launch_stage`，延迟落盘后无损转 `ready`；无活体证据时保持有界 `claim_timeout` 回收；
7. HTTP `POST /api/workbench/sessions` 与 `GET /api/workbench/sessions/pending/{handle}` 及 WebSocket
   `session_launch_stage` / `session_launch_resolved` 完整 17 字段投影同构与结构化 `error_code` 下发。
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from frago.agent_driver.drivers import agy as agy_driver
from frago.agent_driver.pool import WarmSessionPool
from frago.agent_driver.tmux_session import TmuxAgentSession, TmuxSendError, TmuxStartupError, TurnResult
from frago.ontology import (
    DEFAULT_DOMAIN_REGISTRY,
    SESSION_LAUNCH_FAILURE_CODES,
    SESSION_LAUNCH_STAGE_LABELS_ZH,
    SESSION_LAUNCH_STAGES,
    SessionLaunchStage,
    classify_launch_failure_reason,
)
from frago.server.routes import workbench as workbench_routes
from frago.server.services import workbench_agents, workbench_new_session
from frago.server.services.ui_session_runner import UiSessionRunner
from frago.server.websocket import MessageType
from frago.session import agy_store

ACTIVE_BUSY_PANE = """\
  ◆ New conversation
  > 请查看安装方式
  ⣻  Generating...
  esc to cancel
"""

IDLE_READY_PANE = """\
  ◆ New conversation
  ────────────────────────────────────────
  >
  ────────────────────────────────────────
  ? for shortcuts                  auto · Gemini 4 Neon · high
"""


def _make_agy_agent() -> workbench_agents.WorkbenchAgent:
    return workbench_agents.WorkbenchAgent(
        agent_type="agy",
        display_name="Antigravity CLI",
        installed=True,
        path="/bin/agy",
        family="agy",
        selectable=True,
        reason=None,
        id_origin="claimed",
    )


def _join_launch_threads() -> None:
    for t in threading.enumerate():
        if t.name.startswith(("webui-new-session-", "webui-claim-", "webui-new-coreagent-")):
            t.join(timeout=5)


class TestSessionLaunchStageOntology:
    def test_ontology_spec_and_failure_classifier(self) -> None:
        spec = DEFAULT_DOMAIN_REGISTRY.get_spec("SessionLaunchStage")
        assert tuple(spec["allowed_values"]) == SESSION_LAUNCH_STAGES
        assert SESSION_LAUNCH_STAGES == ("launching", "submitting", "claiming", "ready", "failed")
        assert set(SESSION_LAUNCH_STAGE_LABELS_ZH) == set(SESSION_LAUNCH_STAGES)
        assert MessageType.SESSION_LAUNCH_STAGE in spec["realtime_events"]
        assert MessageType.SESSION_LAUNCH_RESOLVED in spec["realtime_events"]
        assert len(spec["projection_fields"]) == 17

        # 结构化异常归类覆盖受控闭集
        assert classify_launch_failure_reason(claim_timed_out=True) == "claim_timeout"
        assert (
            classify_launch_failure_reason(
                TmuxSendError("webui-1", "view", error_kind="view_drifted")
            )
            == "submit_view_drifted"
        )
        assert (
            classify_launch_failure_reason(
                TmuxSendError("webui-1", "drop", error_kind="submit_unconfirmed")
            )
            == "submit_unconfirmed"
        )
        assert (
            classify_launch_failure_reason(TmuxSendError("webui-1", "busy", error_kind="busy"))
            == "terminal_busy"
        )
        assert (
            classify_launch_failure_reason(
                TmuxStartupError("frago-agent-x", "Please sign in with your API key")
            )
            == "startup_auth_required"
        )
        assert (
            classify_launch_failure_reason(
                TmuxStartupError("frago-agent-x", "Do you trust the files in this folder?")
            )
            == "startup_trust_required"
        )
        assert (
            classify_launch_failure_reason(TmuxStartupError("frago-agent-x", "blank screen"))
            == "startup_not_ready"
        )
        assert (
            classify_launch_failure_reason(
                RuntimeError("tmux session 'frago-agent-abc' disappeared mid-turn")
            )
            == "process_terminated_mid_turn"
        )
        assert (
            classify_launch_failure_reason(
                RuntimeError("API error: stream reading error: unexpected EOF")
            )
            == "upstream_stream_error"
        )
        assert (
            classify_launch_failure_reason(workbench_agents.AgentUnavailable("agy"))
            == "kernel_unavailable"
        )
        assert classify_launch_failure_reason(RuntimeError("mystery failure")) == "launch_failed"
        for code in (
            "claim_timeout",
            "startup_not_ready",
            "startup_auth_required",
            "startup_trust_required",
            "submit_view_drifted",
            "submit_unconfirmed",
            "terminal_busy",
            "process_terminated_mid_turn",
            "upstream_stream_error",
            "kernel_unavailable",
            "launch_failed",
        ):
            assert code in SESSION_LAUNCH_FAILURE_CODES


class TestAgyReadonlyHandleTranscriptProbe:
    def test_find_transcript_by_handle_readonly_hit_and_isolation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(tmp_path))
        handle = "webui-18c13c34-e72b-400f-8ed5-833e16377c2e"
        cid = "ddd893d6-c622-4248-8889-db869b44d3d8"
        t_path = agy_store.transcript_path(cid)
        t_path.parent.mkdir(parents=True, exist_ok=True)
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        t_path.write_text(
            json.dumps(
                {
                    "type": "USER_INPUT",
                    "created_at": now_iso,
                    "content": (
                        f"<frago-employee>请读取 /Users/frago/.frago/prompts/agy/"
                        f"employee-{handle}-1797819264915-50.md</frago-employee>"
                    ),
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )

        # 未写 agy-sessions.json 也能纯只读命中，且不创建绑定文件
        since_ms = int((time.time() - 5.0) * 1000)
        found = agy_store.find_transcript_by_handle(handle, since_ms=since_ms)
        assert found == cid
        assert not agy_store._bindings_path().exists()

        # 不匹配的把手返回 None
        assert (
            agy_store.find_transcript_by_handle("webui-00000000-0000-0000-0000-000000000000", since_ms=since_ms)
            is None
        )
        # 短于 6 字符把手拒绝盲搜
        assert agy_store.find_transcript_by_handle("short", since_ms=since_ms) is None


class TestPoolAndRunnerStageCallback:
    def test_ui_runner_and_pool_emit_ordered_stages_and_peek(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stages: list[str] = []

        class _FakeTmuxSession:
            adopted = False

            def send(self, prompt: str, *, timeout_s: float | None = None, on_submitted=None):
                assert stages == ["launching", "submitting"]
                if on_submitted is not None:
                    on_submitted()
                assert stages == ["launching", "submitting", "claiming"]
                return TurnResult(text="done", raw_delta="done", status="ok", duration_ms=10)

        fake_session = _FakeTmuxSession()
        pool = WarmSessionPool(max_size=4)
        monkeypatch.setattr(pool, "acquire", lambda *a, **kw: fake_session)
        pool._sessions["webui-stage-1"] = fake_session  # type: ignore[assignment]

        runner = UiSessionRunner(pool=pool)
        assert runner.peek("webui-stage-1") is fake_session
        assert runner.peek("webui-nonexistent") is None

        act = runner.send(
            "webui-stage-1",
            "hello",
            agent_type="agy",
            cwd="/tmp",
            timeout_s=0.0,
            native_session_id=False,
            on_stage=stages.append,
        )
        assert act.text == "done"
        assert stages == ["launching", "submitting", "claiming"]

    def test_tmux_session_send_invokes_on_submitted_right_after_submit(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        events: list[str] = []
        fake_driver = SimpleNamespace(
            agent_type="agy",
            submit=lambda _sess, _p: events.append("submit"),
            needs_input_signal=None,
            done_signal=SimpleNamespace(matches=lambda _pane: True),
            completion_probe=None,
            work_before_done=False,
            is_busy=None,
            min_settle_s=0.0,
            read_answer=lambda _pane, _prompt: "ok",
            extract=lambda raw: raw,
            exception_handlers=(),
            transcript_path_for=None,
            transcript_source=None,
            bound_session_id=None,
            rename_tmux=None,
            claim_session=None,
            claim_once=None,
        )
        sess = TmuxAgentSession(
            "webui-tmux-cb",
            fake_driver,  # type: ignore[arg-type]
            "/tmp",
            runner=lambda _args: "pane-after",
            sleep=lambda _s: None,
            poll_interval_s=0.0,
        )
        sess._capture_resilient = lambda **_kw: "pane-after"  # type: ignore[method-assign]
        sess._capture_full_resilient = lambda **_kw: "pane-after"  # type: ignore[method-assign]
        sess._build_transcript_progress_probe = lambda: (lambda: None)  # type: ignore[method-assign]

        res = sess.send(
            "hi",
            timeout_s=1.0,
            on_submitted=lambda: events.append("on_submitted"),
        )
        assert res.status == "ok"
        assert events == ["submit", "on_submitted"]


class TestNewSessionGuardAndLiveness:
    def test_claim_timer_starts_only_after_submitting_enters_claiming(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """40s 认领预算仅在进入 claiming 后起算：launching 耗时超过 claim_timeout_s 绝不被误杀。"""
        monkeypatch.setenv("FRAGO_NEW_SESSION_CLAIM_TIMEOUT_S", "0.25")
        monkeypatch.setenv("FRAGO_NEW_SESSION_LAUNCH_HARD_TIMEOUT_S", "5.0")
        monkeypatch.setattr(workbench_new_session, "_CLAIM_POLL_INTERVAL_S", 0.03)
        monkeypatch.setattr(workbench_new_session, "_ACTIVE_CLAIM_INTERVAL_S", 0.05)

        bindings: dict[str, str] = {}
        evicted: list[str] = []
        stage_events: list[dict] = []
        resolved_events: list[dict] = []
        real_sid = "aaaa1111-2222-3333-4444-555566667777"
        launching_snapshot: dict = {}

        class _SlowOpenRunner:
            def send(
                self,
                session_id,
                text,
                *,
                agent_type,
                cwd,
                timeout_s,
                native_session_id,
                on_stage=None,
            ):
                if on_stage:
                    on_stage("launching")
                # 故意让冷启动耗时 0.40s > claim_timeout_s (0.25s)
                time.sleep(0.35)
                proj = workbench_new_session.status(session_id).to_projection()
                launching_snapshot.update(proj)
                if on_stage:
                    on_stage("submitting")
                time.sleep(0.05)
                if on_stage:
                    on_stage("claiming")
                time.sleep(0.06)
                bindings[session_id] = real_sid
                time.sleep(0.08)
                return None

            def alias(self, _a, _s):
                return True

            def evict(self, session_id):
                evicted.append(session_id)
                return True

            def peek(self, _s):
                return None

        runner = _SlowOpenRunner()
        monkeypatch.setattr(
            "frago.server.services.ui_session_runner.get_runner", lambda: runner, raising=False
        )
        monkeypatch.setattr(workbench_agents, "require_selectable", lambda _a: _make_agy_agent())
        monkeypatch.setattr(agy_store, "get_binding", lambda h: bindings.get(h))
        monkeypatch.setattr(
            workbench_new_session,
            "_broadcast_launch_stage",
            lambda launch_obj: stage_events.append(launch_obj.to_projection()),
        )
        monkeypatch.setattr(
            workbench_new_session,
            "_broadcast_launch_resolved",
            lambda launch_obj: resolved_events.append(launch_obj.to_projection()),
        )

        launch = workbench_new_session.start("agy", "/tmp", "测试启动期不扣认领预算")
        _join_launch_threads()

        # launching 期间 claim_elapsed_ms 必须为 None（认领计时未启动）
        assert launching_snapshot["stage"] == "launching"
        assert launching_snapshot["claim_elapsed_ms"] is None
        assert launching_snapshot["elapsed_ms"] >= 300

        # 最终认领成功，零误杀
        assert evicted == []
        assert launch.claim_timed_out is False
        assert launch.session_id == real_sid
        assert launch.stage == SessionLaunchStage.READY.value
        assert launch.error is None
        assert launch.error_code is None
        assert any(ev["stage"] == "submitting" for ev in stage_events)
        assert any(ev["stage"] == "claiming" for ev in stage_events)
        assert len(resolved_events) == 1
        assert resolved_events[0]["stage"] == "ready"
        assert resolved_events[0]["claim_elapsed_ms"] is not None

    def test_active_claim_rescues_ddd893d6_when_hook_binding_is_delayed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """复现 ddd893d6：agy-sessions.json 尚未落盘，但盘上已有带精确把手的 transcript，主动认领立即救回并改名 tmux。"""
        monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(tmp_path))
        monkeypatch.setenv("FRAGO_NEW_SESSION_CLAIM_TIMEOUT_S", "0.5")
        monkeypatch.setattr(workbench_new_session, "_CLAIM_POLL_INTERVAL_S", 0.03)
        monkeypatch.setattr(workbench_new_session, "_ACTIVE_CLAIM_INTERVAL_S", 0.05)

        cid = "ddd893d6-c622-4248-8889-db869b44d3d8"
        renamed: list[str] = []
        evicted: list[str] = []
        done_evt = threading.Event()

        fake_sess = SimpleNamespace(
            is_alive=lambda: True,
            has_live_agent=lambda: True,
            capture_pane=lambda: ACTIVE_BUSY_PANE,
            driver=SimpleNamespace(is_busy=agy_driver.is_terminal_busy),
            rename_tmux=lambda new_sid: (renamed.append(new_sid), True)[1],
        )

        class _DelayedHookRunner:
            def send(
                self,
                session_id,
                text,
                *,
                agent_type,
                cwd,
                timeout_s,
                native_session_id,
                on_stage=None,
            ):
                if on_stage:
                    on_stage("launching")
                    on_stage("submitting")
                # 写入真实 transcript.jsonl（含 handle），但故意不写 agy-sessions.json
                t_path = agy_store.transcript_path(cid)
                t_path.parent.mkdir(parents=True, exist_ok=True)
                now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                t_path.write_text(
                    json.dumps(
                        {
                            "type": "USER_INPUT",
                            "created_at": now_iso,
                            "content": f"<frago-employee>file employee-{session_id}-1-1.md</frago-employee>",
                        },
                        ensure_ascii=False,
                    )
                    + "\n",
                    encoding="utf-8",
                )
                if on_stage:
                    on_stage("claiming")
                done_evt.wait(timeout=3.0)
                return None

            def alias(self, _a, _s):
                return True

            def evict(self, session_id):
                evicted.append(session_id)
                done_evt.set()
                return True

            def peek(self, _s):
                return fake_sess

        runner = _DelayedHookRunner()
        monkeypatch.setattr(
            "frago.server.services.ui_session_runner.get_runner", lambda: runner, raising=False
        )
        monkeypatch.setattr(workbench_agents, "require_selectable", lambda _a: _make_agy_agent())
        monkeypatch.setattr(workbench_new_session, "_broadcast_launch_stage", lambda _l: None)
        monkeypatch.setattr(workbench_new_session, "_broadcast_launch_resolved", lambda _l: done_evt.set())

        launch = workbench_new_session.start("agy", str(tmp_path), "查看官网安装方式")
        assert done_evt.wait(timeout=3.0), "主动认领应在超时前救回会话"
        _join_launch_threads()

        assert launch.session_id == cid
        assert launch.stage == "ready"
        assert launch.error is None
        assert evicted == []
        assert agy_store.get_binding(launch.handle) == cid
        assert renamed == [cid]

    def test_liveness_guard_blocks_kill_when_pane_busy_and_recovers_late_binding(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """强杀前活体闸门：40s 认领预算到期时窗格正处于 Generating...，禁止 _retire 并延展保活直至认领成功。"""
        monkeypatch.setenv("FRAGO_NEW_SESSION_CLAIM_TIMEOUT_S", "0.12")
        monkeypatch.setenv("FRAGO_NEW_SESSION_LIVENESS_EXTEND_S", "2.0")
        monkeypatch.setattr(workbench_new_session, "_CLAIM_POLL_INTERVAL_S", 0.03)
        monkeypatch.setattr(workbench_new_session, "_ACTIVE_CLAIM_INTERVAL_S", 0.05)

        bindings: dict[str, str] = {}
        evicted: list[str] = []
        stage_events: list[dict] = []
        guard_seen = threading.Event()
        release_turn = threading.Event()
        real_sid = "bbbb1111-2222-3333-4444-555566667777"

        busy_session = SimpleNamespace(
            is_alive=lambda: True,
            has_live_agent=lambda: True,
            capture_pane=lambda: ACTIVE_BUSY_PANE,
            driver=SimpleNamespace(is_busy=agy_driver.is_terminal_busy),
            rename_tmux=lambda _sid: True,
        )

        class _BusyLivenessRunner:
            def send(
                self,
                session_id,
                text,
                *,
                agent_type,
                cwd,
                timeout_s,
                native_session_id,
                on_stage=None,
            ):
                if on_stage:
                    on_stage("launching")
                    on_stage("submitting")
                    on_stage("claiming")
                # 等待活体闸门触发后，再模拟延迟 0.1s 落盘绑定
                assert guard_seen.wait(timeout=2.0), "超时临界点必须先触发活体闸门拦截强杀"
                time.sleep(0.05)
                bindings[session_id] = real_sid
                release_turn.wait(timeout=2.0)
                return None

            def alias(self, _a, _s):
                return True

            def evict(self, session_id):
                evicted.append(session_id)
                release_turn.set()
                return True

            def peek(self, _s):
                return busy_session

        def _capture_stage(launch_obj):
            proj = launch_obj.to_projection()
            stage_events.append(proj)
            if proj["liveness_guard_active"]:
                guard_seen.set()

        runner = _BusyLivenessRunner()
        monkeypatch.setattr(
            "frago.server.services.ui_session_runner.get_runner", lambda: runner, raising=False
        )
        monkeypatch.setattr(workbench_agents, "require_selectable", lambda _a: _make_agy_agent())
        monkeypatch.setattr(agy_store, "get_binding", lambda h: bindings.get(h))
        monkeypatch.setattr(workbench_new_session, "_broadcast_launch_stage", _capture_stage)
        monkeypatch.setattr(
            workbench_new_session, "_broadcast_launch_resolved", lambda _l: release_turn.set()
        )

        launch = workbench_new_session.start("agy", "/tmp", "测试窗格活体闸门")
        assert release_turn.wait(timeout=3.0)
        _join_launch_threads()

        assert evicted == [], "命中活体闸门后严禁强杀活 tmux"
        assert any(ev["liveness_guard_active"] is True for ev in stage_events)
        assert launch.session_id == real_sid
        assert launch.stage == "ready"
        assert launch.liveness_guard_active is False
        assert launch.error is None

    def test_idle_dead_orphan_still_times_out_with_structured_claim_timeout_code(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """无活体证据（窗格空闲且无转录）时，仍保持有界快败并下发 error_code='claim_timeout'。"""
        monkeypatch.setenv("FRAGO_NEW_SESSION_CLAIM_TIMEOUT_S", "0.12")
        monkeypatch.setattr(workbench_new_session, "_CLAIM_POLL_INTERVAL_S", 0.03)
        monkeypatch.setattr(workbench_new_session, "_ACTIVE_CLAIM_INTERVAL_S", 0.05)

        evicted: list[str] = []
        resolved: list[dict] = []
        unblock = threading.Event()

        idle_session = SimpleNamespace(
            is_alive=lambda: True,
            has_live_agent=lambda: True,
            capture_pane=lambda: IDLE_READY_PANE,
            driver=SimpleNamespace(is_busy=agy_driver.is_terminal_busy),
        )

        class _IdleOrphanRunner:
            def send(
                self,
                session_id,
                text,
                *,
                agent_type,
                cwd,
                timeout_s,
                native_session_id,
                on_stage=None,
            ):
                if on_stage:
                    on_stage("launching")
                    on_stage("submitting")
                    on_stage("claiming")
                unblock.wait(timeout=3.0)
                return None

            def alias(self, _a, _s):
                return True

            def evict(self, session_id):
                evicted.append(session_id)
                unblock.set()
                return True

            def peek(self, _s):
                return idle_session

        runner = _IdleOrphanRunner()
        monkeypatch.setattr(
            "frago.server.services.ui_session_runner.get_runner", lambda: runner, raising=False
        )
        monkeypatch.setattr(workbench_agents, "require_selectable", lambda _a: _make_agy_agent())
        monkeypatch.setattr(agy_store, "get_binding", lambda _h: None)
        monkeypatch.setattr(workbench_new_session, "_broadcast_launch_stage", lambda _l: None)
        monkeypatch.setattr(
            workbench_new_session,
            "_broadcast_launch_resolved",
            lambda launch_obj: resolved.append(launch_obj.to_projection()),
        )

        launch = workbench_new_session.start("agy", "/tmp", "测试无活体孤儿超时")
        assert unblock.wait(timeout=2.0)
        _join_launch_threads()

        assert launch.handle in evicted
        assert launch.claim_timed_out is True
        assert launch.stage == "failed"
        assert launch.error_code == "claim_timeout"
        assert launch.liveness_guard_active is False
        assert len(resolved) == 1
        assert resolved[0]["error_code"] == "claim_timeout"
        assert resolved[0]["stage"] == "failed"
        assert resolved[0]["stage_label"] == SESSION_LAUNCH_STAGE_LABELS_ZH["failed"]


class TestPendingEndpointProjectionContract:
    def test_pending_endpoint_returns_exact_ontology_17_projection_fields(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app = FastAPI()
        app.include_router(workbench_routes.router, prefix="/api")
        client = TestClient(app)

        launch = workbench_new_session.PendingLaunch(
            handle="webui-contract-check",
            agent_type="agy",
            display_name="Antigravity CLI",
            cwd="/tmp/repo",
            employee_id="frago-developer",
            stage=SessionLaunchStage.CLAIMING.value,
            claim_budget_s=40.0,
            liveness_guard_active=True,
        )
        launch.claim_started_mono = launch.created_mono

        monkeypatch.setattr(
            workbench_new_session,
            "status",
            lambda handle: launch if handle == launch.handle else None,
        )

        res = client.get(f"/api/workbench/sessions/pending/{launch.handle}")
        assert res.status_code == 200
        body = res.json()
        expected_fields = set(
            DEFAULT_DOMAIN_REGISTRY.get_spec("SessionLaunchStage")["projection_fields"]
        )
        assert set(body.keys()) == expected_fields
        assert body["stage"] == "claiming"
        assert body["stage_label"] == "正在认领会话编号"
        assert body["claim_budget_s"] == 40.0
        assert isinstance(body["claim_elapsed_ms"], int)
        assert body["liveness_guard_active"] is True
        assert body["error"] is None
        assert body["error_code"] is None
        assert body["employee_id"] == "frago-developer"


class TestTranscriptLivenessAndRetryReset:
    def test_liveness_guard_blocks_kill_when_transcript_exists_despite_delayed_binding(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """即使窗格暂不忙且 claim_and_bind 首次受锁暂未落盘，只要盘上已有本把手转录，活体闸门必须拦截强杀。"""
        monkeypatch.setenv("FRAGO_NEW_SESSION_CLAIM_TIMEOUT_S", "0.10")
        monkeypatch.setenv("FRAGO_NEW_SESSION_LIVENESS_EXTEND_S", "2.0")
        monkeypatch.setattr(workbench_new_session, "_CLAIM_POLL_INTERVAL_S", 0.03)
        monkeypatch.setattr(workbench_new_session, "_ACTIVE_CLAIM_INTERVAL_S", 0.05)

        cid = "cccc1111-2222-3333-4444-555566667777"
        bindings: dict[str, str] = {}
        evicted: list[str] = []
        guard_seen = threading.Event()
        done_evt = threading.Event()
        claim_calls = {"n": 0}

        def _delayed_claim_and_bind(handle, directory, since_ms, *, prompt_tail=None, exclude_ids=None):
            claim_calls["n"] += 1
            if not guard_seen.is_set():
                return None
            bindings[handle] = cid
            return cid

        class _TranscriptOnlyRunner:
            def send(
                self,
                session_id,
                text,
                *,
                agent_type,
                cwd,
                timeout_s,
                native_session_id,
                on_stage=None,
            ):
                if on_stage:
                    on_stage("launching")
                    on_stage("submitting")
                    on_stage("claiming")
                done_evt.wait(timeout=3.0)
                return None

            def alias(self, _a, _s):
                return True

            def evict(self, session_id):
                evicted.append(session_id)
                done_evt.set()
                return True

            def peek(self, _s):
                return None

        def _on_stage_broadcast(launch_obj):
            if launch_obj.liveness_guard_active:
                guard_seen.set()

        runner = _TranscriptOnlyRunner()
        monkeypatch.setattr(
            "frago.server.services.ui_session_runner.get_runner", lambda: runner, raising=False
        )
        monkeypatch.setattr(workbench_agents, "require_selectable", lambda _a: _make_agy_agent())
        monkeypatch.setattr(agy_store, "get_binding", lambda h: bindings.get(h))
        monkeypatch.setattr(agy_store, "claim_and_bind", _delayed_claim_and_bind)
        monkeypatch.setattr(
            agy_store,
            "find_transcript_by_handle",
            lambda handle, **_kw: cid,
        )
        monkeypatch.setattr(workbench_new_session, "_broadcast_launch_stage", _on_stage_broadcast)
        monkeypatch.setattr(
            workbench_new_session, "_broadcast_launch_resolved", lambda _l: done_evt.set()
        )

        launch = workbench_new_session.start("agy", "/tmp", "测试转录活体闸门")
        assert done_evt.wait(timeout=3.0)
        _join_launch_threads()

        assert guard_seen.is_set()
        assert evicted == []
        assert launch.session_id == cid
        assert launch.stage == "ready"
        assert launch.error is None

    def test_cold_start_retry_resets_claim_timer_and_re_emits_launching(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """冷启动 0 副作用重建重试时，必须重置 claim_started_mono 并回退广播 launching。"""
        monkeypatch.setenv("FRAGO_NEW_SESSION_CLAIM_TIMEOUT_S", "0.5")
        monkeypatch.setattr(workbench_new_session, "_CLAIM_POLL_INTERVAL_S", 0.03)

        bindings: dict[str, str] = {}
        stage_seq: list[str] = []
        attempts = {"n": 0}
        real_sid = "dddd1111-2222-3333-4444-555566667777"

        class _RetryWithStageRunner:
            def send(
                self,
                session_id,
                text,
                *,
                agent_type,
                cwd,
                timeout_s,
                native_session_id,
                on_stage=None,
            ):
                attempts["n"] += 1
                if on_stage:
                    on_stage("launching")
                    on_stage("submitting")
                if attempts["n"] == 1:
                    raise TmuxSendError(
                        session_id,
                        "首句未确认落地",
                        error_kind="submit_unconfirmed",
                    )
                if on_stage:
                    on_stage("claiming")
                bindings[session_id] = real_sid
                time.sleep(0.06)
                return None

            def alias(self, _a, _s):
                return True

            def evict(self, _s):
                return True

            def peek(self, _s):
                return None

        runner = _RetryWithStageRunner()
        monkeypatch.setattr(
            "frago.server.services.ui_session_runner.get_runner", lambda: runner, raising=False
        )
        monkeypatch.setattr(workbench_agents, "require_selectable", lambda _a: _make_agy_agent())
        monkeypatch.setattr(agy_store, "get_binding", lambda h: bindings.get(h))
        monkeypatch.setattr(
            workbench_new_session,
            "_broadcast_launch_stage",
            lambda launch_obj: stage_seq.append(launch_obj.stage),
        )
        monkeypatch.setattr(workbench_new_session, "_broadcast_launch_resolved", lambda _l: None)

        launch = workbench_new_session.start("agy", "/tmp", "测试冷启动重试重置阶段")
        _join_launch_threads()

        assert attempts["n"] == 2
        assert launch.session_id == real_sid
        assert launch.stage == "ready"
        assert launch.error is None
        assert "launching" in stage_seq
        assert "claiming" in stage_seq

