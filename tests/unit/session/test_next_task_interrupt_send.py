"""PM-RELEASE-20261130-NEXT-TASK-INTERRUPT-SEND-1 后端全门禁验收单测。

覆盖 Gate 1–4 全部核心约束：
1. 本体契约与完整性校验（frago.json / runtime.py / projectors.py）。
2. opencode 忙态探针齐平（is_terminal_busy 与 probe_harness_idle 识别 esc interrupt）。
3. 四大守卫：排他锁、queue_suspended + abort_epoch 防抢跑栅栏、Guard 2 借住终端保护（严禁 tmux kill-session）、
   五内核同会话原地续接与无 binding 显式拒绝 + 失败原子回滚。
4. 0 vs N 队列完整保留 + system 审计落盘 + coreagent_runner.stop() 不再丢消息 + WebUI 路由单源收敛。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from frago.agent_driver.driver import load_driver
from frago.ontology import ActionContractError, OntologyIntrospector
from frago.ontology.projectors import (
    AGENT_CAPABILITY_MATRIX,
    CAPABILITY_FALLBACK,
)
from frago.ontology.runtime import SESSION_BLOCK_REASONS
from frago.server.services import coreagent_runner, session_observer, session_send, workbench_queue
from frago.session import record_reader
from frago.session.adapters.kernel_adapters import OpencodeSessionAdapter
from frago.session.service import SessionOntologyService
from frago.session.store import SessionOntologyStore

CC_SID = "00a02979-7eb4-5c70-94ae-867c8281e3f6"
CODEX_SID = "01a01a98-82e9-7013-b24e-e5e91b03995a"
OC_SID = "ses_058288655ffeYMxYC1AZKCcv56"
AGY_SID = "f965e2f9-b392-45cd-af06-d2d389d79e82"
CORE_SID = "core_0e85b8c598db4a7ebc35903990c61c35"


@pytest.fixture(autouse=True)
def _stub_tmux_for_unit_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("frago.server.services.tmux_sessions_service._tmux", lambda *_a, **_k: "")


@pytest.fixture
def onto_service(tmp_path: Path) -> SessionOntologyService:
    store = SessionOntologyStore(
        store_path=tmp_path / "onto-sessions.json",
        legacy_ledger_path=tmp_path / "agent-launches.json",
    )
    return SessionOntologyService(store=store)


class TestGate1And2OntologyAndProbes:
    def test_schema_integrity_and_session_block_reasons_registered(self):
        errs = OntologyIntrospector().validate_schema_integrity()
        assert errs == []

        schema_path = (
            Path(__file__).resolve().parents[3] / "src" / "frago" / "ontology" / "frago.json"
        )
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        lifecycle_spec = next(
            cls
            for cls in schema["domain_classes"]["Continuant.DependentContinuant.QualityState"]
            if cls["class_id"] == "SessionLifecycleState"
        )
        expected_reasons = lifecycle_spec["block_reason_codes"]
        assert "session_cancelled" in SESSION_BLOCK_REASONS
        assert "single_writer_locked" in SESSION_BLOCK_REASONS
        assert "submit_view_drifted" in SESSION_BLOCK_REASONS
        assert "queue_retry_circuit_open" in SESSION_BLOCK_REASONS
        assert set(SESSION_BLOCK_REASONS) == set(expected_reasons)

    def test_capability_matrix_covers_five_kernels_and_upgrades_opencode_probe(self):
        assert AGENT_CAPABILITY_MATRIX["opencode"]["busy_probe"] != CAPABILITY_FALLBACK
        for kernel in ("claude", "codex", "opencode", "agy", "coreagent"):
            assert kernel in AGENT_CAPABILITY_MATRIX
            assert "lifecycle_action" in AGENT_CAPABILITY_MATRIX[kernel]

    def test_opencode_terminal_busy_and_adapter_probe_align_on_esc_interrupt(self, monkeypatch):
        driver = load_driver("opencode")
        assert callable(driver.is_busy)
        assert driver.is_busy("⠋ Thinking · esc interrupt") is True
        assert driver.is_busy("Press Esc to interrupt") is True
        assert driver.is_busy("Ask anything...\n> ") is False

        adapter = OpencodeSessionAdapter()
        monkeypatch.setattr(
            adapter,
            "probe_turn_completion",
            lambda _sid: type("Completion", (), {"unknown": True, "done": False})(),
        )
        v_busy = adapter.probe_harness_idle(OC_SID, pane_text="running tool\nesc interrupt")
        assert v_busy.is_busy is True
        assert v_busy.is_terminal_idle is False
        v_idle = adapter.probe_harness_idle(OC_SID, pane_text="Ask anything...")
        assert v_idle.is_busy is False
        assert v_idle.is_terminal_idle is True


class TestGate3GuardsAndFiveKernels:
    def test_rejects_worker_role_and_async_callback_from_human_queue(self, onto_service):
        with pytest.raises(ActionContractError, match="SubtaskWorkerRole"):
            onto_service.enqueue_or_dispatch_next_task(
                session_id=CC_SID,
                message="不允许 worker 代发",
                caller_is_worker=True,
            )

        with pytest.raises(ActionContractError, match="CallbackInbox"):
            onto_service.enqueue_or_dispatch_next_task(
                session_id=CC_SID,
                message="<frago-async-callback>internal</frago-async-callback>",
                is_async_callback=True,
            )

    @pytest.mark.parametrize("kernel", ["claude", "codex", "opencode", "agy", "coreagent"])
    def test_interrupt_and_restart_preserves_queue_across_five_kernels(self, onto_service, kernel):
        calls: list[str] = []

        def _suspend(sid: str, *, abort_epoch: int, block_reason: str):
            calls.append(f"suspend:{abort_epoch}:{block_reason}")

        def _reinject(**kwargs):
            calls.append(f"reinject:{kwargs['abort_epoch']}:{kwargs['preserved_queue_count']}")
            return {"landed": True, "tier": "same_session_rebuild", "used_tmux_kill_session": False}

        def _audit(**kwargs):
            calls.append(f"audit:{kwargs['preserved_queue_count']}:{kwargs['kernel']}")

        def _resume(sid: str, *, abort_epoch: int, block_reason: str | None):
            calls.append(f"resume:{abort_epoch}:{block_reason}")

        res = onto_service.interrupt_and_restart_send(
            session_id=CC_SID,
            message="立即改做任务 X",
            source="web",
            agent_kernel_id=kernel,
            preserved_queue_count=2,
            runtime_ops={
                "probe_interrupt_state": lambda _sid: {
                    "is_busy": True,
                    "is_borrowed": False,
                    "can_resume": True,
                    "queue_count": 2,
                    "kernel": kernel,
                    "current_abort_epoch": 0,
                },
                "suspend_queue": _suspend,
                "interrupt_and_reinject": _reinject,
                "write_audit_record": _audit,
                "resume_queue": _resume,
            },
        )
        assert res["status"] == "ok"
        assert res["interrupted"] is True
        assert res["abort_epoch"] == 1
        assert res["preserved_queue_count"] == 2
        assert res["queue_suspended"] is False
        assert calls == [
            "suspend:1:queue_suspended",
            "reinject:1:2",
            f"audit:2:{kernel}",
            "resume:1:None",
        ]
        rec = onto_service.get_session(CC_SID)
        assert rec is not None
        assert rec.abort_epoch == 1
        assert rec.queue_suspended is False

    def test_interrupt_on_idle_session_dispatches_without_restart(self, onto_service):
        res = onto_service.interrupt_and_restart_send(
            session_id=CC_SID,
            message="空闲直接发送",
            source="cli",
            runtime_ops={
                "probe_interrupt_state": lambda _sid: {
                    "is_busy": False,
                    "queue_count": 0,
                    "kernel": "claude",
                },
                "dispatch_idle": lambda **kw: {"status": "activating", "text": ""},
            },
        )
        assert res["interrupted"] is False
        assert res["mode"] == "dispatched"
        assert res["used_tmux_kill_session"] is False

    def test_pre_disturbance_failure_class_a_rolls_back_suspend_and_lifecycle(self, onto_service):
        onto_service.ensure_managed_session(
            CC_SID,
            agent_kernel_id="codex",
            origin="web",
            initial_state="running",
        )
        events: list[str] = []
        with pytest.raises(ActionContractError, match="未触动旧进程"):
            onto_service.interrupt_and_restart_send(
                session_id=CC_SID,
                message="打断消息",
                preserved_queue_count=3,
                runtime_ops={
                    "probe_interrupt_state": lambda _sid: {
                        "is_busy": True,
                        "is_borrowed": False,
                        "can_resume": True,
                        "queue_count": 3,
                        "kernel": "codex",
                    },
                    "suspend_queue": lambda sid, **kw: events.append("suspend"),
                    "interrupt_and_reinject": lambda **kw: {
                        "landed": False,
                        "process_disturbed": False,
                        "error": "前置校验拦截（未触动旧进程）",
                    },
                    "resume_queue": lambda sid, **kw: events.append("rollback_resume"),
                },
            )
        assert events == ["suspend", "rollback_resume"]
        rec = onto_service.get_session(CC_SID)
        assert rec is not None
        assert rec.queue_suspended is False
        assert rec.lifecycle_state == "running"
        assert rec.block_reason is None

    def test_post_disturbance_landed_false_class_b_keeps_suspended_and_preserves_queue(
        self, onto_service
    ):
        onto_service.ensure_managed_session(
            CC_SID,
            agent_kernel_id="codex",
            origin="web",
            initial_state="running",
        )
        events: list[str] = []
        with pytest.raises(ActionContractError, match="未能落地"):
            onto_service.interrupt_and_restart_send(
                session_id=CC_SID,
                message="打断消息",
                preserved_queue_count=3,
                runtime_ops={
                    "probe_interrupt_state": lambda _sid: {
                        "is_busy": True,
                        "is_borrowed": False,
                        "can_resume": True,
                        "queue_count": 3,
                        "kernel": "codex",
                    },
                    "suspend_queue": lambda sid, **kw: events.append(
                        f"suspend:{kw['abort_epoch']}:{kw['block_reason']}"
                    ),
                    "interrupt_and_reinject": lambda **kw: {
                        "landed": False,
                        "process_disturbed": True,
                        "error": "旧轮次已停机但新消息未能落地",
                    },
                    "resume_queue": lambda sid, **kw: events.append("unexpected_resume"),
                },
            )
        assert events == ["suspend:1:queue_suspended"]
        rec = onto_service.get_session(CC_SID)
        assert rec is not None
        assert rec.queue_suspended is True
        assert rec.abort_epoch == 1
        assert rec.block_reason == "queue_suspended"
        assert rec.lifecycle_state == "cancelled"

        # 用户后续空闲重试落地后，应恢复 queue_suspended=False
        retry_res = onto_service.interrupt_and_restart_send(
            session_id=CC_SID,
            message="重试新消息",
            preserved_queue_count=3,
            runtime_ops={
                "probe_interrupt_state": lambda _sid: {
                    "is_busy": False,
                    "queue_count": 3,
                    "kernel": "codex",
                    "current_abort_epoch": 1,
                },
                "dispatch_idle": lambda **kw: {"status": "activating", "text": ""},
                "resume_queue": lambda sid, **kw: events.append("retry_resume"),
            },
        )
        assert retry_res["queue_suspended"] is False
        rec_after = onto_service.get_session(CC_SID)
        assert rec_after is not None
        assert rec_after.queue_suspended is False
        assert rec_after.lifecycle_state == "running"
        assert "retry_resume" in events

    def test_no_binding_for_codex_opencode_agy_rejects_without_new_session(self, onto_service):
        reinject_called = False

        def _reinject(**_kw):
            nonlocal reinject_called
            reinject_called = True
            return {"landed": True}

        with pytest.raises(ActionContractError, match="same-session continuity"):
            onto_service.interrupt_and_restart_send(
                session_id=CODEX_SID,
                message="不要另起空白会话",
                can_resume_same_session=False,
                runtime_ops={
                    "probe_interrupt_state": lambda _sid: {
                        "is_busy": True,
                        "can_resume": False,
                        "kernel": "codex",
                    },
                    "interrupt_and_reinject": _reinject,
                },
            )
        with pytest.raises(ActionContractError, match="历史记录"):
            onto_service.interrupt_and_restart_send(
                session_id=CODEX_SID,
                message="探针无 binding 也必须拒绝",
                can_resume_same_session=True,
                runtime_ops={
                    "probe_interrupt_state": lambda _sid: {
                        "is_busy": True,
                        "can_resume": False,
                        "kernel": "opencode",
                    },
                    "interrupt_and_reinject": _reinject,
                },
            )
        assert reinject_called is False


class TestQueueFenceGuard2AndRoutes:
    @pytest.fixture(autouse=True)
    def isolated_env(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        workbench_queue.reset_runtime_state()
        monkeypatch.setattr(workbench_queue, "_sender_override", None)
        monkeypatch.setattr(
            workbench_queue, "queue_dir", lambda sid: tmp_path / "queues" / sid
        )
        monkeypatch.setattr(
            session_observer,
            "session_dir",
            lambda sid, family: tmp_path / "sessions" / family / sid,
        )
        monkeypatch.setattr(record_reader, "detect_family", lambda _sid: "claude-code")
        yield tmp_path
        workbench_queue.reset_runtime_state()

    def test_queue_suspended_and_abort_epoch_fence_block_auto_drain(self, monkeypatch):
        from frago.session.unified_record import UnifiedRecord

        injected: list[str] = []
        monkeypatch.setattr(workbench_queue, "is_session_busy", lambda _sid: False)
        monkeypatch.setattr(
            workbench_queue,
            "_sender_override",
            lambda _sid, prompt, _cwd: injected.append(prompt) or {"status": "activating"},
        )
        records = [
            UnifiedRecord(
                id="r-1",
                session_id=CC_SID,
                group_id=None,
                seq=1,
                ts=1_700_000_001_000,
                kind="user.say",
                agent_path=[],
                payload={"text": "上一轮问题"},
            ),
            UnifiedRecord(
                id="r-2",
                session_id=CC_SID,
                group_id="g-1",
                seq=2,
                ts=1_700_000_002_000,
                kind="agent.say",
                agent_path=[],
                payload={"text": "上一轮回答"},
            ),
        ]

        workbench_queue.enqueue(CC_SID, text="旧排队任务 1", prompt="旧排队任务 1", auto_schedule=False)
        workbench_queue.enqueue(CC_SID, text="旧排队任务 2", prompt="旧排队任务 2", auto_schedule=False)
        workbench_queue.suspend_queue(CC_SID, abort_epoch=2, block_reason="queue_suspended")

        # 1. 挂起态期间，try_auto_inject 严禁出队
        blocked_res = workbench_queue.try_auto_inject(
            CC_SID, records=records, sync=True, expected_abort_epoch=2
        )
        assert blocked_res["injected"] is False
        assert blocked_res["reason"] == "queue_suspended"
        assert injected == []
        assert len(workbench_queue.list_queue(CC_SID)) == 2

        # 2. 解除挂起后，过期 epoch=1 仍被栅栏拒绝，仅当前 epoch=2 允许注入
        workbench_queue.resume_queue(CC_SID, abort_epoch=2)
        stale_res = workbench_queue.try_auto_inject(
            CC_SID, records=records, sync=True, expected_abort_epoch=1
        )
        assert stale_res["injected"] is False
        assert stale_res["reason"] == "stale_abort_epoch"
        assert injected == []

        res = workbench_queue.try_auto_inject(
            CC_SID, records=records, sync=True, expected_abort_epoch=2
        )
        assert res["injected"] is True
        assert injected == ["旧排队任务 1"]
        assert [it["text"] for it in workbench_queue.list_queue(CC_SID)] == ["旧排队任务 2"]

    def test_borrowed_terminal_guard2_never_calls_tmux_kill_session(self, monkeypatch):
        from frago.server.services import tmux_sessions_service, ui_session_runner

        kill_calls: list[list[str]] = []
        monkeypatch.setattr(
            tmux_sessions_service,
            "close_sessions",
            lambda names: kill_calls.append(list(names)) or [{"ok": True, "via": "tmux"}],
        )
        monkeypatch.setattr(
            tmux_sessions_service,
            "find_for_session",
            lambda _sid: type("Link", (), {"name": "user-iterm-tab"})(),
        )

        class _BorrowedPool:
            def peek(self, _sid: str):
                return type("Pooled", (), {"tmux_name": "user-iterm-tab", "tmux_target": "user-iterm-tab:0.0"})()

        class _StubRunner:
            _pool = _BorrowedPool()

            def evict(self, _sid: str) -> None:
                pass

        monkeypatch.setattr(ui_session_runner, "get_runner", lambda: _StubRunner())
        monkeypatch.setattr(workbench_queue, "is_session_busy", lambda _sid: True)
        monkeypatch.setattr(session_send, "_send_soft_interrupt_keys", lambda *a, **kw: None)
        monkeypatch.setattr(
            session_send,
            "resolve_target",
            lambda sid, cwd_hint=None: session_send.SendTarget(
                session_id=sid,
                family="claude-code",
                agent_type="claude",
                cwd="/repos/test",
                is_new=False,
            ),
        )

        class _FakeClock:
            t = 0.0

            def __call__(self) -> float:
                self.t += 1.0
                return self.t

        with pytest.raises(session_send.HarnessReclaimForbiddenError):
            session_send._interrupt_and_reinject_impl(
                session_id=CC_SID,
                prompt_text="打断借住终端",
                cwd_hint="/repos/test",
                source="web",
                abort_epoch=1,
                is_borrowed_harness=True,
                preserved_queue_count=1,
                sleep_fn=lambda _s: None,
                clock_fn=_FakeClock(),
            )
        assert kill_calls == []

    def test_coreagent_stop_does_not_drain_or_drop_pending_messages(self, monkeypatch):
        sess = coreagent_runner._Session(session_id=CORE_SID, cwd="/repos/core")
        sess.pending.put_nowait("排队中的重要消息")
        monkeypatch.setattr(coreagent_runner, "_sessions", {CORE_SID: sess})

        res = coreagent_runner.stop(CORE_SID, by="网页用户")
        assert res["dropped"] == 0
        assert [it["text"] for it in workbench_queue.list_queue(CORE_SID)] == ["排队中的重要消息"]

    def test_workbench_interrupt_send_route_and_audit_record(self, tmp_path, monkeypatch):
        from frago.server.app import create_app

        transcript = tmp_path / f"{CC_SID}.jsonl"
        transcript.write_text('{"type":"user","cwd":"/repos/cc"}\n', encoding="utf-8")
        monkeypatch.setattr(
            "frago.session.transcript_completion.locate_transcript",
            lambda sid: transcript if sid == CC_SID else None,
        )
        monkeypatch.setattr(workbench_queue, "is_session_busy", lambda _sid: True)
        monkeypatch.setattr(
            "frago.server.services.tmux_sessions_service.find_for_session",
            lambda _sid: None,
        )
        monkeypatch.setattr(
            session_send,
            "resolve_target",
            lambda sid, cwd_hint=None: session_send.SendTarget(
                session_id=sid,
                family="claude-code",
                agent_type="claude",
                cwd="/repos/cc",
                is_new=False,
            ),
        )
        monkeypatch.setattr(
            session_send,
            "_interrupt_and_reinject_impl",
            lambda **kw: {
                "landed": True,
                "tier": "same_session_rebuild",
                "used_tmux_kill_session": False,
            },
        )

        # 预置 2 条排队任务
        workbench_queue.enqueue(CC_SID, text="旧任务 1", prompt="旧任务 1", auto_schedule=False)
        workbench_queue.enqueue(CC_SID, text="旧任务 2", prompt="旧任务 2", auto_schedule=False)

        client = TestClient(create_app(), base_url="http://127.0.0.1:8093", client=("127.0.0.1", 50000))
        resp = client.post(
            f"/api/workbench/sessions/{CC_SID}/interrupt-send",
            json={"text": "立即切换方向"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["interrupted"] is True
        assert body["preserved_queue_count"] == 2
        assert body["queue_suspended"] is False
        assert body["abort_epoch"] >= 1

        # 排队任务完整保留
        assert [it["text"] for it in workbench_queue.list_queue(CC_SID)] == ["旧任务 1", "旧任务 2"]

        # 审计记录已落盘
        audit_file = workbench_queue.queue_dir(CC_SID) / "workbench-audit.jsonl"
        assert audit_file.is_file()
        audit_row = json.loads(audit_file.read_text(encoding="utf-8").splitlines()[-1])
        assert audit_row["type"] == "system"
        assert audit_row["preserved_queue_count"] == 2
        assert "原有 2 条待发任务已完整保留" in audit_row["content"]

        # /queue 也返回结构化状态字段
        q_resp = client.get(f"/api/workbench/sessions/{CC_SID}/queue")
        assert q_resp.status_code == 200
        q_body = q_resp.json()
        assert q_body["queue_suspended"] is False
        assert q_body["abort_epoch"] >= 1

    def test_post_disturbance_unlanded_interrupt_blocks_auto_drain_and_preserves_queue(
        self, tmp_path, monkeypatch
    ):
        """[P1-2] 旧轮次已重建但新消息 landed=False 时，queue_suspended 保持 True 且 try_auto_inject 严禁抢跑。"""
        from frago.server.services import tmux_sessions_service, ui_session_runner
        from frago.session.service import SessionOntologyService
        from frago.session.store import SessionOntologyStore
        from frago.session.unified_record import UnifiedRecord

        store = SessionOntologyStore(
            store_path=tmp_path / "onto-sessions.json",
            legacy_ledger_path=tmp_path / "agent-launches.json",
        )
        svc = SessionOntologyService(store=store)
        svc.ensure_managed_session(
            CC_SID,
            agent_kernel_id="claude",
            origin="web",
            initial_state="running",
        )

        transcript = tmp_path / f"{CC_SID}.jsonl"
        transcript.write_text('{"type":"user","cwd":"/repos/cc"}\n', encoding="utf-8")
        monkeypatch.setattr(
            "frago.session.transcript_completion.locate_transcript",
            lambda sid: transcript if sid == CC_SID else None,
        )
        monkeypatch.setattr(
            session_send,
            "resolve_target",
            lambda sid, cwd_hint=None: session_send.SendTarget(
                session_id=sid,
                family="claude-code",
                agent_type="claude",
                cwd="/repos/cc",
                is_new=False,
            ),
        )
        monkeypatch.setattr(workbench_queue, "is_session_busy", lambda _sid: True)
        monkeypatch.setattr(session_send, "_send_soft_interrupt_keys", lambda *a, **kw: None)
        monkeypatch.setattr(
            tmux_sessions_service,
            "find_for_session",
            lambda _sid: type("Link", (), {"name": "frago-agent-cc-1"})(),
        )
        closed_sessions: list[list[str]] = []
        monkeypatch.setattr(
            tmux_sessions_service,
            "close_sessions",
            lambda names: closed_sessions.append(list(names)) or [{"ok": True, "via": "tmux"}],
        )

        class _StubRunner:
            class _Pool:
                def peek(self, _sid: str):
                    return None

            _pool = _Pool()

            def evict(self, _sid: str) -> None:
                pass

        monkeypatch.setattr(ui_session_runner, "get_runner", lambda: _StubRunner())
        monkeypatch.setattr(session_send, "send_when_idle", lambda *a, **kw: "not_now")

        class _FakeClock:
            t = 0.0

            def __call__(self) -> float:
                self.t += 1.0
                return self.t

        workbench_queue.enqueue(CC_SID, text="排队任务 A", prompt="排队任务 A", auto_schedule=False)
        workbench_queue.enqueue(CC_SID, text="排队任务 B", prompt="排队任务 B", auto_schedule=False)

        hooks = session_send.build_session_send_runtime_hooks(cwd_hint="/repos/cc", wait=True)
        # 使用真实 _interrupt_and_reinject_impl 并通过 fast clock 覆盖超时重建路径
        hooks["interrupt_and_reinject"] = lambda **kw: session_send._interrupt_and_reinject_impl(
            session_id=kw["session_id"],
            prompt_text=kw["message"],
            cwd_hint="/repos/cc",
            source=kw["source"],
            abort_epoch=kw["abort_epoch"],
            is_borrowed_harness=kw["is_borrowed_harness"],
            preserved_queue_count=kw["preserved_queue_count"],
            sleep_fn=lambda _s: None,
            clock_fn=_FakeClock(),
        )

        with pytest.raises(ActionContractError, match="未能确认新消息送达"):
            svc.interrupt_and_restart_send(
                session_id=CC_SID,
                message="新打断指令",
                source="web",
                runtime_ops=hooks,
            )

        assert closed_sessions == [["frago-agent-cc-1"]]
        rec = svc.get_session(CC_SID)
        assert rec is not None
        assert rec.queue_suspended is True
        assert rec.abort_epoch == 1
        assert rec.block_reason == "queue_suspended"

        # 旧进程已关闭（会话变非忙），但 queue_suspended 必须阻止 try_auto_inject 抢跑出队
        monkeypatch.setattr(workbench_queue, "is_session_busy", lambda _sid: False)
        injected: list[str] = []
        monkeypatch.setattr(
            workbench_queue,
            "_sender_override",
            lambda _sid, prompt, _cwd: injected.append(prompt) or {"status": "activating"},
        )
        records = [
            UnifiedRecord(
                id="r-1",
                session_id=CC_SID,
                group_id=None,
                seq=1,
                ts=1_700_000_001_000,
                kind="user.say",
                agent_path=[],
                payload={"text": "上一轮"},
            ),
            UnifiedRecord(
                id="r-2",
                session_id=CC_SID,
                group_id="g-1",
                seq=2,
                ts=1_700_000_002_000,
                kind="agent.say",
                agent_path=[],
                payload={"text": "旧回复"},
            ),
        ]
        q_state = workbench_queue.evaluate_queue_state(CC_SID, records=records)
        assert q_state["queue_suspended"] is True
        assert q_state["can_inject"] is False
        assert q_state["block_reason"] == "queue_suspended"

        auto_res = workbench_queue.try_auto_inject(
            CC_SID, records=records, sync=True, expected_abort_epoch=1
        )
        assert auto_res["injected"] is False
        assert auto_res["reason"] == "queue_suspended"
        assert injected == []
        assert [it["text"] for it in workbench_queue.list_queue(CC_SID)] == ["排队任务 A", "排队任务 B"]

    def test_dual_lock_order_and_inject_lock_blocks_concurrent_dispatch_and_interrupt(
        self, tmp_path, monkeypatch
    ):
        """[P1-1] 验证组合锁先 _lock_for 再 cross_process_inject_guard，且外部持 inject 锁时拒绝并发注入。"""
        import contextlib

        from frago.session.service import SessionOntologyService
        from frago.session.store import SessionOntologyStore

        store = SessionOntologyStore(
            store_path=tmp_path / "onto-sessions.json",
            legacy_ledger_path=tmp_path / "agent-launches.json",
        )
        svc = SessionOntologyService(store=store)
        transcript = tmp_path / f"{CC_SID}.jsonl"
        transcript.write_text('{"type":"user","cwd":"/repos/cc"}\n', encoding="utf-8")
        monkeypatch.setattr(
            "frago.session.transcript_completion.locate_transcript",
            lambda sid: transcript if sid == CC_SID else None,
        )
        monkeypatch.setattr(
            session_send,
            "resolve_target",
            lambda sid, cwd_hint=None: session_send.SendTarget(
                session_id=sid,
                family="claude-code",
                agent_type="claude",
                cwd="/repos/cc",
                is_new=False,
            ),
        )
        monkeypatch.setattr(workbench_queue, "is_session_busy", lambda _sid: False)
        monkeypatch.setattr(
            session_send,
            "send",
            lambda sid, prompt, **_kw: type("Act", (), {"status": "activating", "text": ""})(),
        )

        # 1. 验证锁序：先 enter _lock_for，再 enter cross_process_inject_guard
        order_log: list[str] = []
        orig_lock_for = workbench_queue._lock_for
        orig_inject_guard = workbench_queue.cross_process_inject_guard

        @contextlib.contextmanager
        def _traced_lock_for(sid: str):
            order_log.append("enter_queue_lock")
            with orig_lock_for(sid):
                yield
            order_log.append("exit_queue_lock")

        @contextlib.contextmanager
        def _traced_inject_guard(sid: str):
            order_log.append("enter_inject_guard")
            with orig_inject_guard(sid) as acquired:
                yield acquired
            order_log.append("exit_inject_guard")

        monkeypatch.setattr(workbench_queue, "_lock_for", _traced_lock_for)
        monkeypatch.setattr(workbench_queue, "cross_process_inject_guard", _traced_inject_guard)

        hooks = session_send.build_session_send_runtime_hooks(cwd_hint="/repos/cc", wait=True)
        assert hooks["session_lock"] is workbench_queue.session_inject_lock

        svc.enqueue_or_dispatch_next_task(
            session_id=CC_SID,
            message="闲态直发",
            source="web",
            runtime_ops=hooks,
        )
        # 两阶段锁分离（PM-RELEASE-20261205-NEXT-TASK-LOCK-UI-1）：
        # 先 enter_queue_lock，在其内抢占 enter_inject_guard 后立即 exit_queue_lock；
        # 派发结束后先 exit_inject_guard，再在锁外执行 post_dispatch 队列收尾（无反向套锁）。
        assert order_log[0] == "enter_queue_lock"
        first_inject_enter = order_log.index("enter_inject_guard")
        first_inject_exit = order_log.index("exit_inject_guard")
        assert first_inject_enter < first_inject_exit
        # 队列锁必须在退出 inject_guard 之前已经释放（决策段结束即放锁）
        assert "exit_queue_lock" in order_log[first_inject_enter:first_inject_exit]
        # 派发尾部的队列收尾在 exit_inject_guard 之后发生
        assert order_log[first_inject_exit + 1] == "enter_queue_lock"
        assert order_log[-1] == "exit_queue_lock"

        order_log.clear()
        monkeypatch.setattr(workbench_queue, "is_session_busy", lambda _sid: True)
        monkeypatch.setattr(
            "frago.server.services.tmux_sessions_service.find_for_session",
            lambda _sid: None,
        )
        hooks["interrupt_and_reinject"] = lambda **_kw: {"landed": True}
        svc.interrupt_and_restart_send(
            session_id=CC_SID,
            message="忙态打断",
            source="web",
            runtime_ops=hooks,
        )
        assert order_log[:2] == ["enter_queue_lock", "enter_inject_guard"]
        assert order_log[-2:] == ["exit_inject_guard", "exit_queue_lock"]

        # 2. 外部进程/链路已占用 workbench-inject.lock 时：
        #    - enqueue_or_dispatch_next_task 必须平滑转入 Next Task 队列（不向用户抛 InjectLockedError 打回）；
        #    - interrupt_and_restart_send 仍必须拒绝并发打断并抛出 InjectLockedError。
        monkeypatch.setattr(workbench_queue, "_lock_for", orig_lock_for)
        monkeypatch.setattr(workbench_queue, "cross_process_inject_guard", orig_inject_guard)
        monkeypatch.setattr(workbench_queue, "is_session_busy", lambda _sid: False)

        # 通过短超时与零睡眠快速验证非阻塞竞争，并在同一进程内用 _try_acquire_inject_lock 模拟外部持锁
        lock_fd = workbench_queue._try_acquire_inject_lock(CC_SID)
        assert lock_fd is not None
        try:
            dispatch_calls: list[str] = []
            reinject_calls: list[str] = []
            short_hooks = session_send.build_session_send_runtime_hooks(cwd_hint="/repos/cc", wait=True)
            short_hooks["session_lock"] = lambda sid: workbench_queue.session_inject_lock(
                sid, wait_timeout_s=0.05, retry_interval_s=0.01, sleep_fn=lambda _s: None
            )
            short_hooks["dispatch"] = lambda **kw: dispatch_calls.append(kw["message"]) or {"status": "ok"}
            short_hooks["interrupt_and_reinject"] = lambda **kw: reinject_calls.append(kw["message"]) or {
                "landed": True
            }

            queued_res = svc.enqueue_or_dispatch_next_task(
                session_id=CC_SID,
                message="并发偷发",
                source="web",
                runtime_ops=short_hooks,
            )
            assert queued_res["mode"] == "queued"
            assert queued_res["status"] == "queued"
            assert any(it["text"] == "并发偷发" for it in queued_res["items"])

            with pytest.raises(workbench_queue.InjectLockedError):
                svc.interrupt_and_restart_send(
                    session_id=CC_SID,
                    message="并发打断",
                    source="web",
                    runtime_ops=short_hooks,
                )
            assert dispatch_calls == []
            assert reinject_calls == []
        finally:
            workbench_queue._release_inject_lock(lock_fd)

        # 3. 无死锁验证：后台线程持 inject 锁后在释放前再申请 _lock_for（模拟 try_auto_inject finally），
        #    主线程调用 session_inject_lock 等待时不占用 _lock_for，待对方释放后顺利接管。
        import threading

        bg_holding = threading.Event()
        bg_errors: list[BaseException] = []

        def _bg_injector():
            try:
                with workbench_queue.cross_process_inject_guard(CC_SID) as ok:
                    assert ok is True
                    bg_holding.set()
                    import time as _t

                    _t.sleep(0.08)
                    with workbench_queue._lock_for(CC_SID):
                        pass
            except BaseException as exc:  # noqa: BLE001
                bg_errors.append(exc)

        t = threading.Thread(target=_bg_injector, daemon=True)
        t.start()
        assert bg_holding.wait(timeout=2.0)
        with workbench_queue.session_inject_lock(CC_SID, wait_timeout_s=1.5, retry_interval_s=0.02):
            pass
        t.join(timeout=2.0)
        assert not t.is_alive()
        assert bg_errors == []

    def test_two_phase_lock_does_not_block_next_task_enqueue_during_slow_dispatch(
        self, tmp_path, monkeypatch
    ):
        """[PM-RELEASE-20261205-NEXT-TASK-LOCK-UI-1] 慢派发等待期间：
        1. 并发 workbench_queue.enqueue / list_queue 毫秒级完成不被阻塞；
        2. 并发第二条 enqueue_or_dispatch_next_task 平滑转入队且不报错、不死锁；
        3. post_dispatch 队列收尾在释放注入锁之后才执行。
        """
        import threading
        import time

        store = SessionOntologyStore(
            store_path=tmp_path / "onto-sessions.json",
            legacy_ledger_path=tmp_path / "agent-launches.json",
        )
        svc = SessionOntologyService(store=store)
        transcript = tmp_path / f"{CC_SID}.jsonl"
        transcript.write_text('{"type":"user","cwd":"/repos/cc"}\n', encoding="utf-8")
        monkeypatch.setattr(
            "frago.session.transcript_completion.locate_transcript",
            lambda sid: transcript if sid == CC_SID else None,
        )
        monkeypatch.setattr(
            session_send,
            "resolve_target",
            lambda sid, cwd_hint=None: session_send.SendTarget(
                session_id=sid,
                family="claude-code",
                agent_type="claude",
                cwd="/repos/cc",
                is_new=False,
            ),
        )
        monkeypatch.setattr(workbench_queue, "is_session_busy", lambda _sid: False)

        dispatch_entered = threading.Event()
        release_dispatch = threading.Event()
        post_dispatch_inject_held: list[bool] = []

        def _slow_send(sid: str, prompt: str, **_kw):
            dispatch_entered.set()
            assert release_dispatch.wait(timeout=3.0)
            return type("Act", (), {"status": "activating", "text": ""})()

        monkeypatch.setattr(session_send, "send", _slow_send)

        hooks = session_send.build_session_send_runtime_hooks(cwd_hint="/repos/cc", wait=True)
        orig_post_dispatch = hooks["post_dispatch"]

        def _checked_post_dispatch(*, session_id: str, dispatch_result=None):
            # 此时注入锁必须已经彻底释放（非阻塞尝试获取应成功）
            with workbench_queue.cross_process_inject_guard(session_id) as acquired:
                post_dispatch_inject_held.append(not acquired)
            return orig_post_dispatch(session_id=session_id, dispatch_result=dispatch_result)

        hooks["post_dispatch"] = _checked_post_dispatch

        first_result: dict[str, Any] = {}
        first_errors: list[BaseException] = []

        def _run_first():
            try:
                first_result.update(
                    svc.enqueue_or_dispatch_next_task(
                        session_id=CC_SID,
                        message="前一个长耗时提示词",
                        source="web",
                        runtime_ops=hooks,
                    )
                )
            except BaseException as exc:  # noqa: BLE001
                first_errors.append(exc)

        t1 = threading.Thread(target=_run_first, daemon=True)
        t1.start()
        assert dispatch_entered.wait(timeout=2.0)

        # 1. 前一个提示词正在派发等待期间，POST /queue（workbench_queue.enqueue）必须毫秒级落盘
        t0 = time.monotonic()
        enqueued = workbench_queue.enqueue(
            CC_SID,
            text="紧随其后的 Next Task",
            prompt="紧随其后的 Next Task",
            auto_schedule=False,
        )
        listed = workbench_queue.list_queue(CC_SID)
        elapsed = time.monotonic() - t0
        assert elapsed < 0.5, f"enqueue/list_queue blocked for {elapsed:.3f}s"
        assert enqueued["text"] == "紧随其后的 Next Task"
        assert any(it["text"] == "紧随其后的 Next Task" for it in listed)

        # 2. 并发第二条 enqueue_or_dispatch_next_task 平滑转入队列，不报 InjectLockedError
        second_hooks = session_send.build_session_send_runtime_hooks(cwd_hint="/repos/cc", wait=True)
        second_res = svc.enqueue_or_dispatch_next_task(
            session_id=CC_SID,
            message="并发第二条直发",
            source="web",
            runtime_ops=second_hooks,
        )
        assert second_res["mode"] == "queued"
        assert second_res["status"] == "queued"
        assert [it["text"] for it in second_res["items"]] == [
            "紧随其后的 Next Task",
            "并发第二条直发",
        ]

        release_dispatch.set()
        t1.join(timeout=3.0)
        assert not t1.is_alive()
        assert first_errors == []
        assert first_result["mode"] == "dispatched"
        # 3. post_dispatch 执行时注入锁已释放（无反向套锁）
        assert post_dispatch_inject_held == [False]
        assert len(first_result["items"]) == 2

    def test_borrowed_tmux_target_rejects_blank_string_and_mock_object(self, monkeypatch):
        """[P2-2] 空字符串或 MagicMock 的 tmux_target 不得误判为宿主机借住终端。"""
        from unittest.mock import MagicMock

        from frago.server.services import tmux_sessions_service, ui_session_runner

        assert session_send._has_borrowed_tmux_target(None) is False
        assert session_send._has_borrowed_tmux_target(type("P", (), {"tmux_target": ""})()) is False
        assert session_send._has_borrowed_tmux_target(type("P", (), {"tmux_target": "   "})()) is False
        assert session_send._has_borrowed_tmux_target(type("P", (), {"tmux_target": MagicMock()})()) is False
        assert session_send._has_borrowed_tmux_target(type("P", (), {"tmux_target": "user-tab:0.0"})()) is True

        class _MockPool:
            def peek(self, _sid: str):
                return MagicMock(tmux_name="frago-agent-cc-1", tmux_target=MagicMock())

        class _StubRunner:
            _pool = _MockPool()

        monkeypatch.setattr(ui_session_runner, "get_runner", lambda: _StubRunner())
        monkeypatch.setattr(
            tmux_sessions_service,
            "find_for_session",
            lambda _sid: type("Link", (), {"name": "frago-agent-cc-1"})(),
        )
        monkeypatch.setattr(workbench_queue, "is_session_busy", lambda _sid: True)
        monkeypatch.setattr(
            session_send,
            "resolve_target",
            lambda sid, cwd_hint=None: session_send.SendTarget(
                session_id=sid,
                family="claude-code",
                agent_type="claude",
                cwd="/repos/cc",
                is_new=False,
            ),
        )
        monkeypatch.setattr(session_send, "_can_resume_same_session", lambda _sid, _fam: (True, None))
        hooks = session_send.build_session_send_runtime_hooks(cwd_hint="/repos/cc")
        probed = hooks["probe_interrupt_state"](CC_SID)
        assert probed["is_borrowed"] is False

    def test_webui_interrupt_send_409_sanitizes_internal_jargon(self, monkeypatch):
        """[P2-3] WebUI /interrupt-send 409 返回的 detail 不得泄漏 Guard 2 / tmux / abort_epoch 等黑话。"""
        from frago.server.app import create_app

        class _JargonFailingService:
            def interrupt_and_restart_send(self, **_kw):
                raise session_send.HarnessReclaimForbiddenError(
                    "Guard 2 violation: borrowed terminal MUST NOT execute tmux kill-session; abort_epoch=3, binding=none, transcript=missing.jsonl"
                )

        monkeypatch.setattr(
            "frago.session.service.get_default_session_service",
            lambda: _JargonFailingService(),
        )
        client = TestClient(create_app(), base_url="http://127.0.0.1:8093", client=("127.0.0.1", 50000))
        resp = client.post(
            f"/api/workbench/sessions/{CC_SID}/interrupt-send",
            json={"text": "立即切换"},
        )
        assert resp.status_code == 409
        detail = resp.json()["detail"]
        for bad in ("Guard 2", "tmux", "abort_epoch", "binding", "claim", "transcript", "jsonl", "worker", "end_turn"):
            assert bad not in detail

    def test_send_when_idle_forwards_confirm_s_to_submit_when_idle(self, monkeypatch):
        """[P2-4] send_when_idle 必须将 confirm_s 透传给 runner.submit_when_idle。"""
        from frago.server.services import ui_session_runner

        captured: list[dict[str, Any]] = []

        class _Runner:
            def submit_when_idle(
                self,
                session_id: str,
                prompt: str,
                *,
                landed=None,
                agent_type: str = "claude",
                cwd: str | None = None,
                confirm_s: float = 30.0,
            ) -> str:
                captured.append(
                    {
                        "session_id": session_id,
                        "prompt": prompt,
                        "agent_type": agent_type,
                        "cwd": cwd,
                        "confirm_s": confirm_s,
                    }
                )
                return "landed"

        monkeypatch.setattr(ui_session_runner, "get_runner", lambda: _Runner())
        monkeypatch.setattr(
            session_send,
            "resolve_target",
            lambda sid, cwd_hint=None: session_send.SendTarget(
                session_id=sid,
                family="claude-code",
                agent_type="claude",
                cwd="/repos/cc",
                is_new=False,
            ),
        )
        monkeypatch.setattr(session_send, "_mark_ontology_turn_started", lambda *_a, **_kw: None)

        res = session_send.send_when_idle(
            CC_SID,
            "测试 confirm_s",
            landed=lambda: True,
            confirm_s=12.5,
        )
        assert res == "landed"
        assert len(captured) == 1
        assert captured[0]["confirm_s"] == 12.5


def test_decision_card_answer_bypasses_pending_decision_card_deadlock_with_queued_callback(
    tmp_path, monkeypatch
) -> None:
    """空闲会话存在待拍板卡且队列已有异步回执时，【answer】卡片作答必须直发不得被 pending_decision_card 死锁拦入队列。"""
    from frago.session.service import SessionOntologyService
    from frago.session.store import SessionOntologyStore

    sid = "602a5c69-a687-4ec6-abd4-0e7f5c699f7d"
    store = SessionOntologyStore(
        store_path=tmp_path / "onto-sessions.json",
        legacy_ledger_path=tmp_path / "agent-launches.json",
    )
    svc = SessionOntologyService(store=store)

    monkeypatch.setattr(
        session_send,
        "resolve_target",
        lambda s, cwd_hint=None: session_send.SendTarget(
            session_id=s,
            family="agy",
            agent_type="agy",
            cwd="/tmp",
            is_new=False,
        ),
    )
    monkeypatch.setattr(workbench_queue, "is_session_busy", lambda _s: False)
    monkeypatch.setattr(
        workbench_queue,
        "list_raw_queue",
        lambda _s: [{"id": "cb-1", "text": "<frago-async-callback>ok</frago-async-callback>"}],
    )
    monkeypatch.setattr(
        workbench_queue,
        "evaluate_queue_state",
        lambda _s: {
            "session_stopped": True,
            "stop_turn_id": "ag1:say",
            "blocked_by_card": True,
            "can_inject": False,
            "injecting": False,
            "queue_suspended": False,
            "abort_epoch": 0,
            "block_reason": "pending_decision_card",
        },
    )

    dispatched: list[str] = []
    enqueued: list[str] = []

    def _fake_hooks(msg: str):
        hooks = session_send.build_session_send_runtime_hooks(raw_text=msg, cwd_hint="/tmp", wait=True)
        hooks["dispatch"] = lambda **kw: (dispatched.append(kw["message"]) or {"status": "ok"})
        hooks["enqueue"] = lambda **kw: (enqueued.append(kw["message"]) or {"status": "queued", "items": []})
        return hooks

    ans_msg = "【answer】A · 双端双保险（推荐）"
    res_ans = svc.enqueue_or_dispatch_next_task(
        session_id=sid,
        message=ans_msg,
        source="web",
        runtime_ops=_fake_hooks(ans_msg),
    )
    assert res_ans["mode"] == "dispatched"
    assert dispatched == [ans_msg]
    assert enqueued == []

    normal_msg = "派查：帮我看一下下载按钮"
    res_norm = svc.enqueue_or_dispatch_next_task(
        session_id=sid,
        message=normal_msg,
        source="web",
        runtime_ops=_fake_hooks(normal_msg),
    )
    assert res_norm["mode"] == "queued"
    assert res_norm["block_reason"] == "pending_decision_card"
    assert enqueued == [normal_msg]
