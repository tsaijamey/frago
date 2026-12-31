"""PM-RELEASE-20261218-AGY-QUEUE-CIRCUIT-1 全量回归与验收单测。

覆盖：
1. 本体与运行时契约（frago.json / SESSION_BLOCK_REASONS / CIRCUIT_BREAKER_BLOCK_REASONS / QUEUE_RETRY_LEDGER_FIELDS）
2. agy 驱动分层视图偏离闸门（Agent View 分栏 0 击键拦截、全新冷启动零回归、老对话落新建屏拦截、普通单栏含中文引号正常）
3. 队列忙态免疫（连续 50 次 busy 不计故障不熔断）
4. submit_unconfirmed 指数退避（5s -> 15s -> 第 3 次熔断 queue_retry_circuit_open，且 0 次自动重建）
5. view_drifted 收窄版方案 A 受控重建（非借住且可续接含 adopted=True 仅重建 1 次；借住终端 0 重建直接熔断）
6. 防误解挂护栏（heal_stale_queue_suspension 超 3s/30s 绝不解挂；【answer】与 _post_dispatch 绝不误解挂）
7. 显式恢复闭环（remove_item / reorder_queue 清除故障队首自动解挂、DELETE 补齐控制态字段、POST /queue/resume、普通新消息入队尾不顺手解挂）
8. WebUI 直发 TmuxSendError 人话清洗
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from frago.agent_driver.drivers import agy as agy_driver
from frago.agent_driver.tmux_session import TmuxSendError
from frago.ontology import OntologyIntrospector
from frago.ontology.runtime import (
    CIRCUIT_BREAKER_BLOCK_REASONS,
    QUEUE_RETRY_LEDGER_FIELDS,
    SESSION_BLOCK_REASONS,
)
from frago.server.routes import workbench as workbench_routes
from frago.server.services import (
    session_observer,
    session_send,
    tmux_sessions_service,
    ui_session_runner,
    workbench_queue,
)
from frago.session import agy_store, record_reader
from frago.session.unified_record import UnifiedRecord

AGY_SID = "8d243245-3527-494a-be3d-e5cb58d35eb7"

REAL_AGENT_VIEW_PANE = """\
 ◆ Agent View                                                │  ◆ New conversation
 ⚠ upwork-agent-plugin_upwork needs sign-in: /mcp            │
  ● Weekly Task and Debt Collection                       2h │       ▄▀▀▄        Antigravity CLI 1.6.0
  ▾ Recent  372                                              │
›   LV                                                    3m │
    Show more (362) · enter to expand                        │ ──────────────────────────────────────
                                                             │ >
    1830 older · ↓/enter to load more · / to search          │ ──────────────────────────────────────
 ? all keys · alt+[ list                                     │ ? for shortcuts   auto · Gemini 4 Neon
"""

FRESH_NEW_CONVERSATION_PANE = """\
  ◆ New conversation
       ▄▀▀▄        Antigravity CLI 1.6.0
      ▀▀▀▀▀▀       user@example.com
  ────────────────────────────────────────
  >
  ────────────────────────────────────────
  ? for shortcuts                  auto · Gemini 4 Neon · high
"""

NORMAL_SINGLE_PANE = """\
  ● 已提取截图信息并移交核查。
  ────────────────────────────────────────
  >
  ────────────────────────────────────────
  ? for shortcuts                  auto · Gemini 4 Neon · high
"""


def _stopped_records() -> list[UnifiedRecord]:
    return [
        UnifiedRecord(
            session_id=AGY_SID,
            id="u1",
            kind="user.say",
            ts="2026-12-18T09:18:52Z",
            seq=1,
            payload={"text": "原始提问"},
            group_id="g1",
        ),
        UnifiedRecord(
            session_id=AGY_SID,
            id="a1",
            kind="agent.say",
            ts="2026-12-18T09:20:12Z",
            seq=2,
            payload={"text": "已处理完成"},
            group_id="g1",
        ),
    ]


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path, monkeypatch):
    workbench_queue.reset_runtime_state()
    monkeypatch.setattr(workbench_queue, "_sender_override", None)
    monkeypatch.setattr(
        session_observer,
        "session_dir",
        lambda sid, family: tmp_path / "sessions" / family / sid,
    )
    monkeypatch.setattr(record_reader, "detect_family", lambda _sid: "agy")
    monkeypatch.setattr(workbench_queue, "is_session_busy", lambda _sid: False)
    monkeypatch.setattr(
        record_reader, "read_records", lambda *_a, **_k: _stopped_records()
    )
    yield tmp_path
    workbench_queue.reset_runtime_state()


class TestOntologyContracts:
    def test_frago_json_registers_circuit_breaker_codes_and_retry_ledger_fields(self):
        assert OntologyIntrospector().validate_schema_integrity() == []
        schema_path = (
            Path(__file__).resolve().parents[3] / "src" / "frago" / "ontology" / "frago.json"
        )
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        lifecycle = next(
            cls
            for cls in schema["domain_classes"]["Continuant.DependentContinuant.QualityState"]
            if cls["class_id"] == "SessionLifecycleState"
        )
        assert "submit_view_drifted" in lifecycle["block_reason_codes"]
        assert "queue_retry_circuit_open" in lifecycle["block_reason_codes"]
        assert set(SESSION_BLOCK_REASONS) == set(lifecycle["block_reason_codes"])
        assert set(CIRCUIT_BREAKER_BLOCK_REASONS) == set(lifecycle["circuit_breaker_block_reasons"])
        assert tuple(lifecycle["queue_retry_ledger_fields"]) == QUEUE_RETRY_LEDGER_FIELDS


class TestAgyViewDriftGate:
    def test_ready_rejects_agent_view_split_but_allows_fresh_new_conversation(self):
        assert agy_driver._READY.matches(REAL_AGENT_VIEW_PANE) is False
        assert agy_driver._READY.matches(FRESH_NEW_CONVERSATION_PANE) is True
        assert agy_driver._READY.matches(NORMAL_SINGLE_PANE) is True

    def test_submit_blocks_agent_view_with_zero_keystrokes(self, monkeypatch):
        sess = MagicMock()
        sess.session_id = AGY_SID
        sess.tmux_name = f"frago-agent-{AGY_SID}"
        sess.capture_pane.return_value = REAL_AGENT_VIEW_PANE

        with pytest.raises(TmuxSendError) as exc_info:
            agy_driver._submit(sess, "“CB 的contact也受到了影响”")

        assert exc_info.value.error_kind == "view_drifted"
        sess.send_text.assert_not_called()
        sess.send_keys.assert_not_called()

    def test_submit_allows_fresh_cold_start_new_conversation(self, monkeypatch):
        sess = MagicMock()
        sess.session_id = "fresh-new-session"
        sess.tmux_name = "frago-agent-fresh"
        sess.capture_pane.return_value = FRESH_NEW_CONVERSATION_PANE
        sess._poll_interval_s = 0.0
        sess._sleep = lambda _s: None

        sizes = [None, 128]
        monkeypatch.setattr(agy_driver, "_claim_once", lambda _s: None)
        monkeypatch.setattr(agy_driver, "_transcript_size", lambda _s: sizes.pop(0) if sizes else 128)
        monkeypatch.setattr(agy_driver, "_prepare_agy_prompt", lambda p, **_k: p)

        agy_driver._submit(sess, "首轮冷启动提问")
        sess.send_text.assert_called_once()
        sess.send_keys.assert_called_once_with("Enter")

    def test_submit_blocks_existing_session_drifted_to_new_conversation_with_zero_keystrokes(
        self, monkeypatch
    ):
        sess = MagicMock()
        sess.session_id = AGY_SID
        sess.tmux_name = f"frago-agent-{AGY_SID}"
        sess.capture_pane.return_value = FRESH_NEW_CONVERSATION_PANE
        sess._sleep = lambda _s: None

        monkeypatch.setattr(agy_driver, "_claim_once", lambda _s: None)
        monkeypatch.setattr(agy_driver, "_transcript_size", lambda _s: 26642)

        with pytest.raises(TmuxSendError) as exc_info:
            agy_driver._submit(sess, "老对话追问")

        assert exc_info.value.error_kind == "view_drifted"
        sess.send_text.assert_not_called()
        sess.send_keys.assert_not_called()

    def test_submit_normal_single_pane_with_chinese_quotes_succeeds(self, monkeypatch):
        sess = MagicMock()
        sess.session_id = AGY_SID
        sess.tmux_name = f"frago-agent-{AGY_SID}"
        sess.capture_pane.return_value = NORMAL_SINGLE_PANE
        sess._poll_interval_s = 0.0
        sess._sleep = lambda _s: None

        sizes = [26642, 31888]
        monkeypatch.setattr(agy_driver, "_claim_once", lambda _s: None)
        monkeypatch.setattr(agy_driver, "_transcript_size", lambda _s: sizes.pop(0) if sizes else 31888)
        monkeypatch.setattr(agy_driver, "_prepare_agy_prompt", lambda p, **_k: p)

        agy_driver._submit(
            sess,
            "“CB 的contact也受到了影响  ，颜色和role的缩写 对不上了， Jia Jia2 Cai  Heng Heng2 Lv”",
        )
        sess.send_text.assert_called_once()
        sess.send_keys.assert_called_once_with("Enter")


class TestQueueCircuitBreakerAndRebuild:
    def test_patrol_and_drain_share_busy_backoff_for_the_same_head(self, monkeypatch):
        now = 1000.0
        monkeypatch.setattr(workbench_queue.time, "monotonic", lambda: now)
        send = MagicMock(side_effect=["not_now", "not_now", "landed"])
        monkeypatch.setattr(session_send, "send_when_idle", send)
        workbench_queue.enqueue(AGY_SID, text="排队消息", prompt="排队消息", auto_schedule=False)

        assert workbench_queue.patrol_active_queues(sync=True) == []
        assert send.call_count == 1
        rev = workbench_queue.get_queue_control_state(AGY_SID)["queue_rev"]
        now += 0.5
        skipped, items, snapshot = workbench_queue.drain_queue_atomic(AGY_SID)
        assert skipped["reason"] == "busy_backoff"
        assert skipped["retry_after_s"] == 1.5
        assert snapshot["queue_rev"] == rev
        assert [item["text"] for item in items] == ["排队消息"]
        assert send.call_count == 1

        now += 1.5
        failed, _, snapshot = workbench_queue.drain_queue_atomic(AGY_SID)
        assert failed["reason"] == "send_failed"
        assert send.call_count == 2
        now += 2.0
        assert workbench_queue.patrol_active_queues(sync=True) == []
        assert send.call_count == 2
        assert workbench_queue.get_queue_control_state(AGY_SID)["queue_rev"] == snapshot["queue_rev"]

        now += 2.0
        assert workbench_queue.patrol_active_queues(sync=True) == [AGY_SID]
        assert send.call_count == 3
        assert workbench_queue.list_queue(AGY_SID) == []

    def test_fifty_consecutive_busy_never_trips_circuit(self, monkeypatch):
        workbench_queue.enqueue(
            AGY_SID, text="正常排队消息", prompt="正常排队消息", auto_schedule=False
        )
        busy_calls = {"n": 0}

        def fake_busy_send(*_a, **_k):
            busy_calls["n"] += 1
            return False

        monkeypatch.setattr(workbench_queue, "_send_prompt", fake_busy_send)

        now = 1000.0
        monkeypatch.setattr(workbench_queue.time, "monotonic", lambda: now)
        for _ in range(50):
            res = workbench_queue.try_auto_inject(AGY_SID, sync=True)
            assert res["reason"] == "send_failed"
            now += 15.0

        assert busy_calls["n"] == 50
        ctrl = workbench_queue.get_queue_control_state(AGY_SID)
        assert ctrl["queue_suspended"] is False
        assert ctrl["block_reason"] is None
        st = workbench_queue._read_queue_state(workbench_queue.queue_dir(AGY_SID))
        assert st.get("consecutive_hard_failures") is None
        assert len(workbench_queue.list_queue(AGY_SID)) == 1

    def test_submit_unconfirmed_backoff_5s_15s_then_trips_on_3rd_with_zero_rebuilds(
        self, monkeypatch
    ):
        now = {"t": 1_700_000_000.0}
        monkeypatch.setattr(workbench_queue.time, "time", lambda: now["t"])
        rebuild_calls: list[str] = []
        monkeypatch.setattr(
            session_send,
            "try_rebuild_drifted_harness",
            lambda sid, **_k: (rebuild_calls.append(sid) or True, "rebuilt"),
        )

        def fail_unconfirmed(*_a, **_k):
            raise TmuxSendError(
                AGY_SID,
                "agy 消息投喂未落地：已尝试 3 次回车",
                error_kind="submit_unconfirmed",
            )

        monkeypatch.setattr(workbench_queue, "_send_prompt", fail_unconfirmed)
        item = workbench_queue.enqueue(AGY_SID, text="会失败的消息", prompt="会失败的消息")

        # 1st hard failure -> 5s backoff
        res1 = workbench_queue.try_auto_inject(AGY_SID, sync=True)
        assert res1["injected"] is False
        st1 = workbench_queue._read_queue_state(workbench_queue.queue_dir(AGY_SID))
        assert st1["retry_item_id"] == item["id"]
        assert st1["consecutive_hard_failures"] == 1
        assert st1["next_retry_after_ms"] == int((now["t"] + 5.0) * 1000)
        assert workbench_queue.get_queue_control_state(AGY_SID)["queue_suspended"] is False

        # Within 5s backoff -> skipped with retry_backoff
        now["t"] += 2.0
        res_skip = workbench_queue.try_auto_inject(AGY_SID, sync=True)
        assert res_skip["reason"] == "retry_backoff"

        # 2nd hard failure after 5s -> 15s backoff
        now["t"] += 4.0
        res2 = workbench_queue.try_auto_inject(AGY_SID, sync=True)
        assert res2["injected"] is False
        st2 = workbench_queue._read_queue_state(workbench_queue.queue_dir(AGY_SID))
        assert st2["consecutive_hard_failures"] == 2
        assert st2["next_retry_after_ms"] == int((now["t"] + 15.0) * 1000)
        assert workbench_queue.get_queue_control_state(AGY_SID)["queue_suspended"] is False

        # 3rd hard failure after 15s -> trips queue_retry_circuit_open
        now["t"] += 16.0
        res3 = workbench_queue.try_auto_inject(AGY_SID, sync=True)
        assert res3["injected"] is False
        ctrl = workbench_queue.get_queue_control_state(AGY_SID)
        assert ctrl["queue_suspended"] is True
        assert ctrl["block_reason"] == "queue_retry_circuit_open"
        assert rebuild_calls == []

    def test_view_drifted_non_borrowed_adopted_rebuilds_once_and_trips_if_still_drifted(
        self, monkeypatch
    ):
        evicted: list[str] = []
        closed: list[list[str]] = []
        fake_pooled = SimpleNamespace(
            tmux_name=f"frago-agent-{AGY_SID}",
            tmux_target=None,
            adopted=True,
        )
        fake_runner = SimpleNamespace(
            _pool=SimpleNamespace(peek=lambda _sid: fake_pooled),
            evict=lambda sid: evicted.append(sid),
        )
        monkeypatch.setattr(ui_session_runner, "get_runner", lambda: fake_runner)
        monkeypatch.setattr(
            tmux_sessions_service,
            "find_for_session",
            lambda _sid: SimpleNamespace(name=f"frago-agent-{AGY_SID}"),
        )
        monkeypatch.setattr(
            tmux_sessions_service,
            "close_sessions",
            lambda names: closed.append(list(names)) or [{"ok": True, "via": "tmux"}],
        )
        monkeypatch.setattr(
            session_send,
            "resolve_target",
            lambda sid, cwd_hint=None: SimpleNamespace(
                family="agy", agent_type="agy", cwd=cwd_hint or "/tmp", is_new=False
            ),
        )
        monkeypatch.setattr(agy_store, "conversation_exists", lambda _sid: True)

        send_calls = {"n": 0}

        def always_drifted(*_a, **_k):
            send_calls["n"] += 1
            raise TmuxSendError(
                AGY_SID,
                "agy 会话终端已切入代理分栏视图（Agent View）",
                error_kind="view_drifted",
            )

        monkeypatch.setattr(workbench_queue, "_send_prompt", always_drifted)
        workbench_queue.enqueue(AGY_SID, text="偏离测试", prompt="偏离测试")

        res = workbench_queue.try_auto_inject(AGY_SID, sync=True)
        assert res["injected"] is False
        # Rebuilt once and retried once, then tripped circuit breaker
        assert evicted == [AGY_SID]
        assert closed == [[f"frago-agent-{AGY_SID}"]]
        assert send_calls["n"] == 2
        ctrl = workbench_queue.get_queue_control_state(AGY_SID)
        assert ctrl["queue_suspended"] is True
        assert ctrl["block_reason"] == "submit_view_drifted"
        st = workbench_queue._read_queue_state(workbench_queue.queue_dir(AGY_SID))
        assert st["auto_rebuild_attempts"] == 1

    def test_view_drifted_borrowed_terminal_zero_rebuilds_and_immediate_circuit_open(
        self, monkeypatch
    ):
        evicted: list[str] = []
        closed: list[list[str]] = []
        fake_pooled = SimpleNamespace(
            tmux_name="frago-stage",
            tmux_target="frago-stage",
            adopted=False,
        )
        fake_runner = SimpleNamespace(
            _pool=SimpleNamespace(peek=lambda _sid: fake_pooled),
            evict=lambda sid: evicted.append(sid),
        )
        monkeypatch.setattr(ui_session_runner, "get_runner", lambda: fake_runner)
        monkeypatch.setattr(
            tmux_sessions_service,
            "find_for_session",
            lambda _sid: SimpleNamespace(name="frago-stage"),
        )
        monkeypatch.setattr(
            tmux_sessions_service,
            "close_sessions",
            lambda names: closed.append(list(names)) or [{"ok": True, "via": "tmux"}],
        )
        monkeypatch.setattr(
            session_send,
            "resolve_target",
            lambda sid, cwd_hint=None: SimpleNamespace(
                family="agy", agent_type="agy", cwd=cwd_hint or "/tmp", is_new=False
            ),
        )
        monkeypatch.setattr(agy_store, "conversation_exists", lambda _sid: True)

        def drifted(*_a, **_k):
            raise TmuxSendError(AGY_SID, "Agent View", error_kind="view_drifted")

        monkeypatch.setattr(workbench_queue, "_send_prompt", drifted)
        workbench_queue.enqueue(AGY_SID, text="借住终端测试", prompt="借住终端测试")

        workbench_queue.try_auto_inject(AGY_SID, sync=True)
        assert evicted == []
        assert closed == []
        ctrl = workbench_queue.get_queue_control_state(AGY_SID)
        assert ctrl["queue_suspended"] is True
        assert ctrl["block_reason"] == "submit_view_drifted"

    def test_heal_stale_suspension_and_card_answer_never_auto_resume_circuit_breaker(
        self, monkeypatch
    ):
        workbench_queue.enqueue(AGY_SID, text="故障队首", prompt="故障队首")
        workbench_queue.suspend_queue(AGY_SID, block_reason="queue_retry_circuit_open")

        # Backdate suspended_at_ms by 60s (far beyond 3.0s grace)
        d = workbench_queue.queue_dir(AGY_SID)
        st = workbench_queue._read_queue_state(d)
        st["suspended_at_ms"] = int((time.time() - 60.0) * 1000)
        workbench_queue._write_queue_state(d, st)

        assert workbench_queue.heal_stale_queue_suspension(AGY_SID, grace_s=3.0) is False
        assert workbench_queue.get_queue_control_state(AGY_SID)["queue_suspended"] is True

        # 【answer】 card reply must NOT auto-resume circuit-broken queue
        monkeypatch.setattr(
            session_send,
            "resolve_target",
            lambda sid, cwd_hint=None: SimpleNamespace(
                family="agy", agent_type="agy", cwd=cwd_hint or "/tmp", is_new=False
            ),
        )
        hooks = session_send.build_session_send_runtime_hooks(
            raw_text="【answer】A",
            prompt_override="【answer】A",
            cwd_hint="/tmp",
        )
        enq = hooks["enqueue"](
            session_id=AGY_SID,
            message="【answer】A",
            block_reason="queue_retry_circuit_open",
            queue_suspended=True,
        )
        assert enq["queue_suspended"] is True
        assert workbench_queue.get_queue_control_state(AGY_SID)["queue_suspended"] is True
        assert (
            workbench_queue.get_queue_control_state(AGY_SID)["block_reason"]
            == "queue_retry_circuit_open"
        )

        # Normal new message enqueued appends to tail and does NOT un-suspend
        hooks_normal = session_send.build_session_send_runtime_hooks(
            raw_text="普通追问",
            prompt_override="普通追问",
            cwd_hint="/tmp",
        )
        enq2 = hooks_normal["enqueue"](
            session_id=AGY_SID,
            message="普通追问",
            block_reason="queue_retry_circuit_open",
            queue_suspended=True,
        )
        assert enq2["queue_suspended"] is True
        assert workbench_queue.get_queue_control_state(AGY_SID)["queue_suspended"] is True
        assert workbench_queue.list_queue(AGY_SID)[-1]["text"] == "普通追问"

    def test_delete_fault_head_and_post_resume_endpoints_close_recovery_loop(self, monkeypatch):
        app = FastAPI()
        app.include_router(workbench_routes.router, prefix="/api")
        client = TestClient(app)

        scheduled: list[str] = []
        monkeypatch.setattr(
            workbench_queue,
            "schedule_auto_inject_after_settle",
            lambda sid, **_k: scheduled.append(sid),
        )

        it1 = workbench_queue.enqueue(AGY_SID, text="故障队首", prompt="故障队首")
        it2 = workbench_queue.enqueue(AGY_SID, text="正常第二条", prompt="正常第二条")
        d = workbench_queue.queue_dir(AGY_SID)
        st = workbench_queue._read_queue_state(d)
        st["retry_item_id"] = it1["id"]
        st["consecutive_hard_failures"] = 3
        workbench_queue._write_queue_state(d, st)
        workbench_queue.suspend_queue(AGY_SID, block_reason="queue_retry_circuit_open")

        # DELETE fault head -> auto-resumes & returns queue_suspended/block_reason
        resp = client.delete(f"/api/workbench/sessions/{AGY_SID}/queue/{it1['id']}")
        assert resp.status_code == 200
        body = resp.json()
        assert body["queue_suspended"] is False
        assert body["block_reason"] is None
        assert [x["id"] for x in body["items"]] == [it2["id"]]
        assert AGY_SID in scheduled

        # Trip again and test explicit POST /queue/resume
        scheduled.clear()
        workbench_queue.suspend_queue(AGY_SID, block_reason="submit_view_drifted")
        st2 = workbench_queue._read_queue_state(d)
        st2["retry_item_id"] = it2["id"]
        st2["auto_rebuild_attempts"] = 1
        workbench_queue._write_queue_state(d, st2)

        resp_resume = client.post(f"/api/workbench/sessions/{AGY_SID}/queue/resume")
        assert resp_resume.status_code == 200
        body_r = resp_resume.json()
        assert body_r["queue_suspended"] is False
        assert body_r["block_reason"] is None
        assert AGY_SID in scheduled
        st_after = workbench_queue._read_queue_state(d)
        for field in QUEUE_RETRY_LEDGER_FIELDS:
            assert field not in st_after

    def test_reorder_moving_fault_head_off_index_zero_auto_resumes_circuit(self, monkeypatch):
        app = FastAPI()
        app.include_router(workbench_routes.router, prefix="/api")
        client = TestClient(app)

        scheduled: list[str] = []
        monkeypatch.setattr(
            workbench_queue,
            "schedule_auto_inject_after_settle",
            lambda sid, **_k: scheduled.append(sid),
        )
        it1 = workbench_queue.enqueue(AGY_SID, text="故障队首", prompt="故障队首")
        it2 = workbench_queue.enqueue(AGY_SID, text="正常第二条", prompt="正常第二条")
        d = workbench_queue.queue_dir(AGY_SID)
        st = workbench_queue._read_queue_state(d)
        st["retry_item_id"] = it1["id"]
        st["consecutive_hard_failures"] = 3
        workbench_queue._write_queue_state(d, st)
        workbench_queue.suspend_queue(AGY_SID, block_reason="queue_retry_circuit_open")

        resp = client.put(
            f"/api/workbench/sessions/{AGY_SID}/queue",
            json={"item_ids": [it2["id"], it1["id"]]},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["queue_suspended"] is False
        assert body["block_reason"] is None
        assert [x["id"] for x in body["items"]] == [it2["id"], it1["id"]]
        assert AGY_SID in scheduled

    def test_view_drifted_controlled_rebuild_succeeds_and_clears_ledger(self, monkeypatch):
        evicted: list[str] = []
        closed: list[list[str]] = []
        fake_pooled = SimpleNamespace(
            tmux_name=f"frago-agent-{AGY_SID}",
            tmux_target=None,
            adopted=False,
        )
        fake_runner = SimpleNamespace(
            _pool=SimpleNamespace(peek=lambda _sid: fake_pooled),
            evict=lambda sid: evicted.append(sid),
        )
        monkeypatch.setattr(ui_session_runner, "get_runner", lambda: fake_runner)
        monkeypatch.setattr(
            tmux_sessions_service,
            "find_for_session",
            lambda _sid: SimpleNamespace(name=f"frago-agent-{AGY_SID}"),
        )
        monkeypatch.setattr(
            tmux_sessions_service,
            "close_sessions",
            lambda names: closed.append(list(names)) or [{"ok": True, "via": "tmux"}],
        )
        monkeypatch.setattr(
            session_send,
            "resolve_target",
            lambda sid, cwd_hint=None: SimpleNamespace(
                family="agy", agent_type="agy", cwd=cwd_hint or "/tmp", is_new=False
            ),
        )
        monkeypatch.setattr(agy_store, "conversation_exists", lambda _sid: True)

        attempts = {"n": 0}

        def drift_then_ok(*_a, **_k):
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise TmuxSendError(AGY_SID, "Agent View", error_kind="view_drifted")
            return True

        monkeypatch.setattr(workbench_queue, "_send_prompt", drift_then_ok)
        workbench_queue.enqueue(AGY_SID, text="自愈恢复消息", prompt="自愈恢复消息")

        res = workbench_queue.try_auto_inject(AGY_SID, sync=True)
        assert res["injected"] is True
        assert res["delivered"] is True
        assert evicted == [AGY_SID]
        assert closed == [[f"frago-agent-{AGY_SID}"]]
        assert workbench_queue.list_queue(AGY_SID) == []
        assert workbench_queue.get_queue_control_state(AGY_SID)["queue_suspended"] is False
        st_after = workbench_queue._read_queue_state(workbench_queue.queue_dir(AGY_SID))
        for field in QUEUE_RETRY_LEDGER_FIELDS:
            assert field not in st_after

    def test_sanitize_user_facing_error_cleans_view_drifted_and_submit_unconfirmed(self):
        msg1 = session_send.sanitize_user_facing_error(
            "agy 会话终端已切入代理分栏视图（Agent View），已拦截投喂"
        )
        assert "切离原对话" in msg1
        msg2 = session_send.sanitize_user_facing_error(
            "agy 消息投喂未落地：已尝试 3 次回车，会话记录仍未增长（baseline=26642）"
        )
        assert "未确认进入当前对话记录" in msg2


class TestAgy161PopupFalseBusyAndProseViewDrift:
    """回归（2026-12-19 9f542db0 / c0cadcee 实机排障）：
    1. agy 1.6.1 Auto 模式空闲窗格挂着残留自动补全浮层（No matches + ↑/↓ Navigate + esc to cancel）
       不误判为忙，且 _submit 自动发送 Escape 收起浮层后再正常投递；
    2. agy 1.6.1 真实执行中的盲文转轮（Working... / 5/6 steps · Running command...）即使被
       多行清单顶在距底 10+ 行处，仍必须严格判忙并 0 击键拦截；
    3. 助手回复正文引用「◆ Agent View │ ◆ New conversation」绝不误触发 view_drifted；
    4. 后台巡检（sync=False）遇瞬时 busy 执行纯内存指数退避（2s->4s->8s->15s），不每秒空转刷 queue_rev。
    """

    def test_idle_pane_with_stale_autocomplete_popup_not_busy_and_auto_dismissed_on_submit(
        self, monkeypatch
    ):
        popup_pane = (
            "  • 投递结果：已成功发出并回读确认（2026-12-19 16:18）。\n\n"
            "────────────────────────────────────────\n"
            "> Auto mode: edits & safe commands auto-approved (shift+tab to cycle)\n"
            "────────────────────────────────────────\n"
            "   No matches\n\n"
            "  ↑/↓ Navigate · enter Select · tab Complete\n"
            "esc to cancel                                 auto · Gemini Neon · high\n"
        )
        clean_idle_pane = (
            "  • 投递结果：已成功发出并回读确认（2026-12-19 16:18）。\n\n"
            "────────────────────────────────────────\n"
            "> Auto mode: edits & safe commands auto-approved (shift+tab to cycle)\n"
            "────────────────────────────────────────\n"
            "? for shortcuts                               auto · Gemini Neon · high\n"
        )

        assert agy_driver._has_autocomplete_popup(popup_pane) is True
        assert agy_driver.is_terminal_busy(popup_pane) is False
        assert agy_driver._READY.matches(popup_pane) is False

        panes = [popup_pane, clean_idle_pane]
        sess = MagicMock()
        sess.session_id = AGY_SID
        sess.tmux_name = f"frago-agent-{AGY_SID}"
        sess.capture_pane.side_effect = lambda: panes.pop(0) if panes else clean_idle_pane
        sess._poll_interval_s = 0.0
        sess._sleep = lambda _s: None

        sizes = [2416065, 2416500]
        monkeypatch.setattr(agy_driver, "_claim_once", lambda _s: None)
        monkeypatch.setattr(
            agy_driver, "_transcript_size", lambda _s: sizes.pop(0) if sizes else 2416500
        )
        monkeypatch.setattr(agy_driver, "_prepare_agy_prompt", lambda p, **_k: p)

        agy_driver._submit(sess, "config配置好像也在表格里")

        assert sess.send_keys.call_args_list[0].args == ("Escape",)
        assert sess.send_keys.call_args_list[1].args == ("Enter",)
        sess.send_text.assert_called_once_with("config配置好像也在表格里")

    def test_active_braille_spinner_with_checklist_and_auto_mode_is_still_busy(self):
        checklist_busy_pane = (
            "● Running (uv run pytest -q ...)\n"
            "⢿  5/6 steps · Running command... 3s\n"
            "  ⎿  ✓ 核对仓库基线与相关源码链路\n"
            "     ✓ 排查并设计 R1 agy冷启动闭环与认领超时\n"
            "     ✓ 排查并设计 R2 常驻池异步驱逐\n"
            "     ✓ 排查并剖析 R3 路由异步缓存、CPU热点与钩子耗时\n"
            "     ✓ 落地后端修改与本体登记\n"
            "     ● 编写并跑通新增及全量回归单测与性能实测\n"
            "────────────────────────────────────────\n"
            "> Auto mode: edits & safe commands auto-approved (shift+tab to cycle)\n"
            "────────────────────────────────────────\n"
            "esc to cancel                                 auto · Gemini Neon · high\n"
        )
        working_busy_pane = (
            "> config配置好像也在表格里\n"
            "⣯  Working...\n"
            "────────────────────────────────────────\n"
            ">\n"
            "────────────────────────────────────────\n"
            "esc to cancel                                 auto · Gemini Neon · high\n"
        )
        steps_done_working_pane = (
            "⣯  ✓ 6/6 steps · Working...\n"
            "────────────────────────────────────────\n"
            "> Auto mode: edits & safe commands auto-approved (shift+tab to cycle)\n"
            "────────────────────────────────────────\n"
            "esc to cancel                                 auto · Gemini Neon · high\n"
        )

        for busy_pane in (checklist_busy_pane, working_busy_pane, steps_done_working_pane):
            assert agy_driver.is_terminal_busy(busy_pane) is True
            assert agy_driver._READY.matches(busy_pane) is False
            sess = MagicMock()
            sess.session_id = AGY_SID
            sess.tmux_name = f"frago-agent-{AGY_SID}"
            sess.capture_pane.return_value = busy_pane
            with pytest.raises(TmuxSendError) as exc_info:
                agy_driver._submit(sess, "忙碌时不应打字")
            assert exc_info.value.error_kind == "busy"
            sess.send_text.assert_not_called()
            sess.send_keys.assert_not_called()

    def test_auto_mode_cron_idle_pane_with_shortcuts_footer_not_busy(self):
        cron_auto_pane = (
            "● 已设好定时巡检。\n"
            "────────────────────────────────────────\n"
            "> Auto mode: edits & safe commands auto-approved (shift+tab to cycle)\n"
            "────────────────────────────────────────\n"
            "esc to cancel · 1 cron active · ? for shortcuts\n"
        )
        assert agy_driver.is_terminal_busy(cron_auto_pane) is False
        assert agy_driver._READY.matches(cron_auto_pane) is True

    def test_assistant_prose_quoting_agent_view_and_new_conversation_never_triggers_view_drift(
        self, monkeypatch
    ):
        prose_pane = (
            "  实测证据与数据明细\n\n"
            "  • 真实失败活现场：2026-12-19 15:24:55 用户新建的会话至今仍以孤儿终端"
            "僵死在 ◆ Agent View │ ◆ New conversation 分栏界面。\n"
            "  • 其余验收均已通过。\n"
            "────────────────────────────────────────\n"
            "> Auto mode: edits & safe commands auto-approved (shift+tab to cycle)\n"
            "────────────────────────────────────────\n"
            "? for shortcuts                               auto · Gemini Neon · high\n"
        )
        scrolled_top_prose_pane = (
            "  • 真实失败活现场：僵死在 ◆ Agent View │ ◆ New conversation 分栏界面。\n"
            "────────────────────────────────────────\n"
            "> Auto mode: edits & safe commands auto-approved (shift+tab to cycle)\n"
            "────────────────────────────────────────\n"
            "? for shortcuts                               auto · Gemini Neon · high\n"
        )
        for pane in (prose_pane, scrolled_top_prose_pane):
            assert agy_driver.is_agent_view_split(pane) is False
            assert agy_driver.is_view_drifted(pane, had_baseline=True) is False
            assert agy_driver._READY.matches(pane) is True

        sess = MagicMock()
        sess.session_id = AGY_SID
        sess.tmux_name = f"frago-agent-{AGY_SID}"
        sess.capture_pane.return_value = prose_pane
        sess._poll_interval_s = 0.0
        sess._sleep = lambda _s: None
        sizes = [541443, 542000]
        monkeypatch.setattr(agy_driver, "_claim_once", lambda _s: None)
        monkeypatch.setattr(
            agy_driver, "_transcript_size", lambda _s: sizes.pop(0) if sizes else 542000
        )
        monkeypatch.setattr(agy_driver, "_prepare_agy_prompt", lambda p, **_k: p)

        agy_driver._submit(sess, "继续推进下一步")
        sess.send_text.assert_called_once_with("继续推进下一步")
        sess.send_keys.assert_called_once_with("Enter")

    def test_background_patrol_busy_backoff_prevents_one_second_spin_loop_without_tripping_circuit(
        self, monkeypatch
    ):
        mono = {"t": 1000.0}
        monkeypatch.setattr(workbench_queue.time, "monotonic", lambda: mono["t"])

        # Intercept Thread so sync=False runs deterministically inline without race
        class _InlineThread:
            def __init__(self, target, **_kwargs):
                self._target = target

            def start(self):
                self._target()

        monkeypatch.setattr(workbench_queue.threading, "Thread", _InlineThread)

        busy_calls = {"n": 0}

        def fake_busy_then_ok(*_a, **_k):
            busy_calls["n"] += 1
            return busy_calls["n"] >= 3

        monkeypatch.setattr(workbench_queue, "_send_prompt", fake_busy_then_ok)
        workbench_queue.enqueue(
            AGY_SID, text="排队消息", prompt="排队消息", auto_schedule=False
        )
        rev_after_enqueue = workbench_queue.get_queue_control_state(AGY_SID)["queue_rev"]

        # 1st attempt fails with busy -> sets 2.0s in-memory backoff
        r1 = workbench_queue.try_auto_inject(AGY_SID, sync=False)
        assert r1["reason"] == "delivering"
        assert busy_calls["n"] == 1
        rev_after_first = workbench_queue.get_queue_control_state(AGY_SID)["queue_rev"]
        assert rev_after_first > rev_after_enqueue

        # 1s later -> skipped by busy_backoff with ZERO pop / ZERO queue_rev bump
        mono["t"] += 1.0
        r_skip = workbench_queue.try_auto_inject(AGY_SID, sync=False)
        assert r_skip["injected"] is False
        assert r_skip["reason"] == "busy_backoff"
        assert busy_calls["n"] == 1
        assert workbench_queue.get_queue_control_state(AGY_SID)["queue_rev"] == rev_after_first

        # After 2s -> 2nd attempt fails with busy -> sets 4.0s backoff
        mono["t"] += 1.1
        workbench_queue.try_auto_inject(AGY_SID, sync=False)
        assert busy_calls["n"] == 2
        mono["t"] += 3.0
        r_skip2 = workbench_queue.try_auto_inject(AGY_SID, sync=False)
        assert r_skip2["reason"] == "busy_backoff"
        assert busy_calls["n"] == 2

        # Never trips circuit breaker and never pollutes persisted retry ledger
        ctrl = workbench_queue.get_queue_control_state(AGY_SID)
        assert ctrl["queue_suspended"] is False
        assert ctrl["block_reason"] is None
        st = workbench_queue._read_queue_state(workbench_queue.queue_dir(AGY_SID))
        assert st.get("consecutive_hard_failures") is None

        # After 4s -> 3rd attempt succeeds and clears busy retry state
        mono["t"] += 1.5
        workbench_queue.try_auto_inject(AGY_SID, sync=False)
        assert busy_calls["n"] == 3
        assert workbench_queue.list_queue(AGY_SID) == []
        assert AGY_SID not in workbench_queue._busy_retry_state
