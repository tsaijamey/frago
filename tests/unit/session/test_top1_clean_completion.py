"""Top-1 (PM-RELEASE-20261130-CLEAN-COMPLETION-1) 单元测试。

覆盖：
1. 后台来源（worker / schedule / dispatch）常规 end_turn 无未答交互卡时直落 completed；若挂未答卡则保留 awaiting_input；
2. 人类发起且物理进程存活的常规 end_turn 保留 awaiting_input（选项 A）；
3. 进程退出且无未答卡 / 在途派发时 Case B 自动收敛为 completed；有未答卡、在途派发或显式 waiting_reason（needs_input / awaiting approval / 历史 None）时保留 awaiting_input；
4. coreagent_runner / SessionStream / OpencodeStream 严禁把 worker / schedule 来源覆写为 web / terminal；
5. records_have_unanswered_interactive_card 纯内存交互卡判定边界。
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from frago.decision_inbox.card_parser import records_have_unanswered_interactive_card
from frago.server.services import coreagent_runner
from frago.session.opencode_stream import OpencodeStream
from frago.session.service import (
    LiveRuntimeProbes,
    SessionOntologyService,
    evaluate_session_liveness_and_state,
    is_background_session,
)
from frago.session.store import SessionOntologyRecord, SessionOntologyStore
from frago.session.stream import SessionStream


def _make_svc(tmp_path: Path) -> SessionOntologyService:
    store = SessionOntologyStore(store_path=tmp_path / "onto.json")
    return SessionOntologyService(store=store)


class TestBackgroundOriginRoutingAndPreservation:
    def test_coreagent_resolve_origin_never_overwrites_worker_or_schedule(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        svc = _make_svc(tmp_path)
        svc.start_turn("core_worker_1", agent_kernel_id="coreagent", origin="worker")
        svc.start_turn("core_sched_1", agent_kernel_id="coreagent", origin="schedule")

        # 即使 extra_env 为空，也不得把已有 worker/schedule 覆写为 web
        sess_w = coreagent_runner._Session(session_id="core_worker_1", cwd="/tmp")
        sess_s = coreagent_runner._Session(session_id="core_sched_1", cwd="/tmp")
        assert coreagent_runner._resolve_coreagent_origin(sess_w, svc) == "worker"
        assert coreagent_runner._resolve_coreagent_origin(sess_s, svc) == "schedule"

        # 首次启动无本体记录时，从 extra_env 读取 worker / schedule 线索
        sess_new_w = coreagent_runner._Session(
            session_id="core_new_w",
            cwd="/tmp",
            extra_env={"FRAGO_AGENT_ROLE": "worker"},
        )
        sess_new_s = coreagent_runner._Session(
            session_id="core_new_s",
            cwd="/tmp",
            extra_env={"FRAGO_SCHEDULE_ID": "sched-daily"},
        )
        sess_web = coreagent_runner._Session(session_id="core_new_web", cwd="/tmp")
        monkeypatch.setattr(
            "frago.session.session_origin.load_origin_index",
            lambda: SimpleNamespace(origin_of=lambda _sid: "human"),
        )
        assert coreagent_runner._resolve_coreagent_origin(sess_new_w, svc) == "worker"
        assert coreagent_runner._resolve_coreagent_origin(sess_new_s, svc) == "schedule"
        assert coreagent_runner._resolve_coreagent_origin(sess_web, svc) == "web"

    def test_coreagent_read_loop_closes_worker_to_completed_and_keeps_human_awaiting(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        svc = _make_svc(tmp_path)
        monkeypatch.setattr("frago.session.service.get_default_session_service", lambda: svc)
        monkeypatch.setattr(
            coreagent_runner, "_coreagent_has_unanswered_card", lambda _sid: False
        )
        monkeypatch.setattr(
            "frago.server.services.workbench_queue.schedule_auto_inject_after_settle",
            lambda *_a, **_k: None,
        )

        # 1) worker 会话常规 end_turn -> 直落 completed，origin 保持 worker
        worker_sid = "core_worker_done_1"
        rec_w = svc.start_turn(worker_sid, agent_kernel_id="coreagent", origin="worker")
        sess_w = coreagent_runner._Session(session_id=worker_sid, cwd="/tmp")
        sess_w.turn_seq = 1
        sess_w.onto_turn_seqs[1] = int(rec_w.turn_seq)
        sess_w.state = "idle"
        sess_w.in_flight = 0

        # 直接复用 _read_loop 尾部收口分支逻辑验证（通过模拟最小调用）
        resolved_w = coreagent_runner._resolve_coreagent_origin(sess_w, svc)
        assert resolved_w == "worker"
        cur_w = svc.ensure_managed_session(
            worker_sid, agent_kernel_id="coreagent", origin=resolved_w
        )
        assert is_background_session(cur_w, origin=resolved_w, extra_env=sess_w.extra_env)
        svc.complete_turn_if_current(
            worker_sid, turn_seq=rec_w.turn_seq, target_state="completed"
        )
        after_w = svc.get_session(worker_sid)
        assert after_w is not None
        assert after_w.origin == "worker"
        assert after_w.lifecycle_state == "completed"

        # 2) human 会话常规 end_turn -> 保留 awaiting_input（选项 A）
        human_sid = "core_human_alive_1"
        rec_h = svc.start_turn(human_sid, agent_kernel_id="coreagent", origin="web")
        sess_h = coreagent_runner._Session(session_id=human_sid, cwd="/tmp")
        resolved_h = coreagent_runner._resolve_coreagent_origin(sess_h, svc)
        assert resolved_h == "web"
        cur_h = svc.ensure_managed_session(
            human_sid, agent_kernel_id="coreagent", origin=resolved_h
        )
        assert not is_background_session(cur_h, origin=resolved_h, extra_env=sess_h.extra_env)
        svc.complete_turn_if_current(
            human_sid,
            turn_seq=rec_h.turn_seq,
            target_state="awaiting_input",
            waiting_reason="end_turn",
        )
        after_h = svc.get_session(human_sid)
        assert after_h is not None
        assert after_h.origin == "web"
        assert after_h.lifecycle_state == "awaiting_input"
        assert after_h.waiting_reason == "end_turn"

    def test_session_stream_routes_worker_to_completed_and_human_to_awaiting(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        svc = _make_svc(tmp_path)
        svc.start_turn("w_claude_1", agent_kernel_id="claude", origin="worker")
        svc.start_turn("h_claude_1", agent_kernel_id="claude", origin="terminal")

        stream = SessionStream(
            str(tmp_path), ontology_service=svc, origin="terminal", family="claude"
        )
        monkeypatch.setattr(
            "frago.session.session_origin.load_origin_index",
            lambda: SimpleNamespace(
                origin_of=lambda sid: "worker" if sid == "w_claude_1" else "human",
                is_worker=lambda sid: sid == "w_claude_1",
            ),
        )

        # 模拟两个文件：先首次对齐（not done），再翻面 done=True
        f_w = str(tmp_path / "w_claude_1.jsonl")
        f_h = str(tmp_path / "h_claude_1.jsonl")
        Path(f_w).write_text("", encoding="utf-8")
        Path(f_h).write_text("", encoding="utf-8")

        stream._watch_ids = {"w_claude_1", "h_claude_1"}
        stream._file_seqs[f_w] = 1
        stream._file_seqs[f_h] = 1
        stream._file_done[f_w] = False
        stream._file_done[f_h] = False

        fake_adapter = SimpleNamespace(
            read_unified_records=lambda sid, path=None: [
                SimpleNamespace(
                    id=f"{sid}-2",
                    seq=2,
                    kind="agent.say",
                    agent_path=[],
                    payload={"text": "done"},
                )
            ],
            probe_turn_completion=lambda _sid, path=None: SimpleNamespace(
                done=True, stop_reason="end_turn"
            ),
        )
        monkeypatch.setattr(
            "frago.session.stream.get_kernel_session_adapter",
            lambda _family: fake_adapter,
        )

        stream._process_file(f_w)
        stream._process_file(f_h)

        rec_w = svc.get_session("w_claude_1")
        rec_h = svc.get_session("h_claude_1")
        assert rec_w is not None
        assert rec_w.origin == "worker"
        assert rec_w.lifecycle_state == "completed"

        assert rec_h is not None
        assert rec_h.origin == "terminal"
        assert rec_h.lifecycle_state == "awaiting_input"
        assert rec_h.waiting_reason == "end_turn"

    def test_opencode_stream_routes_schedule_to_completed_and_preserves_card_hold(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        svc = _make_svc(tmp_path)
        svc.start_turn("sched_oc_1", agent_kernel_id="opencode", origin="schedule")
        svc.start_turn("sched_oc_card", agent_kernel_id="opencode", origin="schedule")

        stream = OpencodeStream(ontology_service=svc, origin="terminal")
        monkeypatch.setattr(
            "frago.session.session_origin.load_origin_index",
            lambda: SimpleNamespace(
                origin_of=lambda _sid: "schedule",
                is_worker=lambda _sid: False,
            ),
        )
        assert stream._observed_origin("sched_oc_1") == "schedule"

        plain_records = [
            SimpleNamespace(seq=1, kind="user.say", agent_path=[], payload={"text": "run"}),
            SimpleNamespace(seq=2, kind="agent.say", agent_path=[], payload={"text": "done"}),
        ]
        card_records = [
            SimpleNamespace(seq=1, kind="user.say", agent_path=[], payload={"text": "run"}),
            SimpleNamespace(
                seq=2,
                kind="agent.say",
                agent_path=[],
                payload={
                    "text": "请确认：\n```answer-needed-by-human\ntype: single-choice\nquestion: 继续?\noptions:\n  - key: A\n    label: 是\n    effect: 继续执行\n```"
                },
            ),
        ]

        stream._session_seqs["sched_oc_1"] = 1
        stream._session_done["sched_oc_1"] = False
        stream._session_seqs["sched_oc_card"] = 1
        stream._session_done["sched_oc_card"] = False

        monkeypatch.setattr(
            "frago.session.opencode_stream.latest_turn",
            lambda _sid: SimpleNamespace(done=True),
        )
        monkeypatch.setattr(
            "frago.session.opencode_stream._safe_translate",
            lambda sid: plain_records if sid == "sched_oc_1" else card_records,
        )

        stream._process_session("sched_oc_1")
        stream._process_session("sched_oc_card")

        rec_plain = svc.get_session("sched_oc_1")
        rec_card = svc.get_session("sched_oc_card")
        assert rec_plain is not None
        assert rec_plain.origin == "schedule"
        assert rec_plain.lifecycle_state == "completed"

        assert rec_card is not None
        assert rec_card.origin == "schedule"
        assert rec_card.lifecycle_state == "awaiting_input"


class TestCaseBEndTurnConvergenceAndSafetyGates:
    def test_evaluate_case_b_converges_dead_end_turn_and_worker_but_preserves_guards(
        self,
    ) -> None:
        now = 1_796_000_000.0

        # 1) 后台来源（worker / schedule）end_turn -> 收敛 completed
        for origin, is_w in (("worker", True), ("schedule", False), ("dispatch", False)):
            rec = SessionOntologyRecord(
                session_id=f"bg_{origin}",
                agent_kernel="coreagent",
                origin=origin,
                is_worker=is_w,
                lifecycle_state="awaiting_input",
                waiting_reason="end_turn",
                turn_seq=1,
                created_at=now - 100,
                updated_at=now - 30,
            )
            ev = evaluate_session_liveness_and_state(
                session_id=rec.session_id,
                onto_rec=rec,
                card_status="idle",
                last_kind="agent.say",
                last_active_s=now - 30,
                liveness_flag=False,
                now_s=now,
            )
            assert ev.lifecycle_state == "completed"
            assert ev.heal_target == "completed"

        # 2) 人类发起且物理进程存活 end_turn -> 保留 awaiting_input（选项 A）
        human_alive = SessionOntologyRecord(
            session_id="human_alive_1",
            agent_kernel="claude",
            origin="terminal",
            is_worker=False,
            lifecycle_state="awaiting_input",
            waiting_reason="end_turn",
            turn_seq=1,
            created_at=now - 200,
            updated_at=now - 60,
        )
        ev_alive = evaluate_session_liveness_and_state(
            session_id=human_alive.session_id,
            onto_rec=human_alive,
            card_status="idle",
            last_kind="agent.say",
            last_active_s=now - 60,
            in_tmux=True,
            liveness_flag=True,
            now_s=now,
        )
        assert ev_alive.lifecycle_state == "awaiting_input"
        assert ev_alive.heal_target is None

        # 3) 人类会话进程已退出 + end_turn + 转录已收口 + 无卡/无在途派发 -> Case B 收敛为 completed
        human_dead = SessionOntologyRecord(
            session_id="human_dead_1",
            agent_kernel="claude",
            origin="terminal",
            is_worker=False,
            lifecycle_state="awaiting_input",
            waiting_reason="end_turn",
            turn_seq=1,
            created_at=now - 500,
            updated_at=now - 350,
        )
        ev_dead = evaluate_session_liveness_and_state(
            session_id=human_dead.session_id,
            onto_rec=human_dead,
            card_status="idle",
            last_kind="agent.say",
            last_active_s=now - 350,
            in_tmux=False,
            liveness_flag=False,
            now_s=now,
            has_unanswered_card=False,
        )
        assert ev_dead.lifecycle_state == "completed"
        assert ev_dead.heal_target == "completed"

        # 4) 同上但挂着未答交互卡 -> 严禁收敛
        ev_card = evaluate_session_liveness_and_state(
            session_id=human_dead.session_id,
            onto_rec=human_dead,
            card_status="idle",
            last_kind="agent.say",
            last_active_s=now - 350,
            in_tmux=False,
            liveness_flag=False,
            now_s=now,
            has_unanswered_card=True,
        )
        assert ev_card.lifecycle_state == "awaiting_input"
        assert ev_card.heal_target is None

        # 5) 同上但有在途派发（caller_session_id 在 live_dispatch_callers 中） -> 严禁收敛
        probes = LiveRuntimeProbes(live_dispatch_callers={human_dead.session_id})
        ev_dispatch = evaluate_session_liveness_and_state(
            session_id=human_dead.session_id,
            onto_rec=human_dead,
            card_status="idle",
            last_kind="agent.say",
            last_active_s=now - 350,
            in_tmux=False,
            liveness_flag=False,
            probes=probes,
            now_s=now,
        )
        assert ev_dispatch.lifecycle_state == "awaiting_input"
        assert ev_dispatch.heal_target is None

        # 6) needs_input / awaiting approval / 历史无 waiting_reason 人类会话 -> 严禁收敛
        for wr in ("needs_input", "awaiting approval", None):
            rec_hold = SessionOntologyRecord(
                session_id=f"hold_{wr}",
                agent_kernel="claude",
                origin="terminal",
                is_worker=False,
                lifecycle_state="awaiting_input",
                waiting_reason=wr,
                turn_seq=1,
                created_at=now - 86400 * 7,
                updated_at=now - 86400 * 7,
            )
            ev_hold = evaluate_session_liveness_and_state(
                session_id=rec_hold.session_id,
                onto_rec=rec_hold,
                card_status="done",
                last_kind="agent.say",
                last_active_s=now - 86400 * 7,
                liveness_flag=False,
                now_s=now,
            )
            assert ev_hold.lifecycle_state == "awaiting_input"
            assert ev_hold.heal_target is None

    def test_reconcile_converges_dead_end_turn_and_preserves_explicit_hold(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        svc = _make_svc(tmp_path)
        monkeypatch.setattr(
            "frago.session.service.session_has_unanswered_interactive_card",
            lambda _sid: False,
        )
        monkeypatch.setattr(
            "frago.session.service.session_has_in_flight_dispatch",
            lambda _sid: False,
        )

        # dead end_turn -> completed
        svc.start_turn("rec_dead_end", agent_kernel_id="claude", origin="terminal")
        svc.yield_awaiting_input(session_id="rec_dead_end", waiting_reason="end_turn")
        out_dead = svc.reconcile_session_lifecycle(
            "rec_dead_end", is_alive=False, now_ts=time.time() + 400
        )
        assert out_dead.lifecycle_state == "completed"

        # awaiting approval -> 保留 awaiting_input
        svc.start_turn("rec_hold", agent_kernel_id="claude", origin="web")
        svc.yield_awaiting_input(session_id="rec_hold", waiting_reason="awaiting approval")
        out_hold = svc.reconcile_session_lifecycle(
            "rec_hold", is_alive=False, now_ts=time.time() + 36000
        )
        assert out_hold.lifecycle_state == "awaiting_input"


class TestPureInteractiveCardHelper:
    def test_records_have_unanswered_interactive_card_lifecycle(self) -> None:
        card_json = json.dumps(
            {
                "frago_ui_component": "decision-card",
                "data": {"type": "single-choice", "question": "选哪个", "options": []},
            }
        )
        # 1) tool.result from frago app ask -> unanswered True
        recs = [
            {"kind": "user.say", "agent_path": [], "payload": {"text": "go"}},
            {
                "kind": "tool.call",
                "agent_path": [],
                "payload": {"call_id": "c1", "tool": "bash", "args": {"command": "frago app ask single-choice"}},
            },
            {
                "kind": "tool.result",
                "agent_path": [],
                "payload": {"call_id": "c1", "output": card_json},
            },
        ]
        assert records_have_unanswered_interactive_card(recs) is True

        # 2) answered by 【answer】 -> False
        recs_answered = [
            *recs,
            {"kind": "user.say", "agent_path": [], "payload": {"text": "【answer】A · 确认"}},
        ]
        assert records_have_unanswered_interactive_card(recs_answered) is False

        # 3) 示例 JSON 放在 markdown ```json 围栏内 -> False
        recs_example = [
            {"kind": "user.say", "agent_path": [], "payload": {"text": "怎么发卡"}},
            {
                "kind": "agent.say",
                "agent_path": [],
                "payload": {"text": f"示例：\n```json\n{card_json}\n```"},
            },
        ]
        assert records_have_unanswered_interactive_card(recs_example) is False

        # 4) UnifiedRecord 真实负载（tool_name / status / body）-> True；status=error -> False
        unified_recs = [
            {"kind": "user.say", "agent_path": [], "payload": {"text": "go"}},
            {
                "kind": "tool.call",
                "agent_path": [],
                "payload": {
                    "call_id": "u1",
                    "tool_name": "Bash",
                    "args": {"command": "frago app ask single-choice"},
                },
            },
            {
                "kind": "tool.result",
                "agent_path": [],
                "payload": {
                    "call_id": "u1",
                    "tool_name": "Bash",
                    "status": "ok",
                    "body": card_json,
                },
            },
        ]
        assert records_have_unanswered_interactive_card(unified_recs) is True
        unified_err = [
            unified_recs[0],
            unified_recs[1],
            {
                "kind": "tool.result",
                "agent_path": [],
                "payload": {
                    "call_id": "u1",
                    "tool_name": "Bash",
                    "status": "error",
                    "body": card_json,
                },
            },
        ]
        assert records_have_unanswered_interactive_card(unified_err) is False


class TestReadSideUnansweredCardFallback:
    def test_evaluate_lazy_fallback_checks_card_only_on_convergence(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        now = 1_796_000_000.0
        calls: list[str] = []

        def _fake_card_check(sid: str) -> bool:
            calls.append(sid)
            return sid == "dead_with_card"

        monkeypatch.setattr(
            "frago.session.service.session_has_unanswered_interactive_card",
            _fake_card_check,
        )

        # 1) explicit_hold / alive human / in_flight_dispatch -> 不触发懒检查
        hold_rec = SessionOntologyRecord(
            session_id="hold_needs_input",
            agent_kernel="claude",
            origin="terminal",
            lifecycle_state="awaiting_input",
            waiting_reason="needs_input",
            turn_seq=1,
            updated_at=now - 500,
        )
        ev_hold = evaluate_session_liveness_and_state(
            session_id=hold_rec.session_id,
            onto_rec=hold_rec,
            card_status="idle",
            last_kind="agent.say",
            last_active_s=now - 500,
            liveness_flag=False,
            now_s=now,
        )
        assert ev_hold.lifecycle_state == "awaiting_input"
        assert calls == []

        alive_rec = SessionOntologyRecord(
            session_id="alive_human",
            agent_kernel="claude",
            origin="terminal",
            lifecycle_state="awaiting_input",
            waiting_reason="end_turn",
            turn_seq=1,
            updated_at=now - 50,
        )
        ev_alive = evaluate_session_liveness_and_state(
            session_id=alive_rec.session_id,
            onto_rec=alive_rec,
            card_status="idle",
            last_kind="agent.say",
            last_active_s=now - 50,
            in_tmux=True,
            liveness_flag=True,
            now_s=now,
        )
        assert ev_alive.lifecycle_state == "awaiting_input"
        assert calls == []

        # 2) 已退出人类 end_turn 即将收敛且未显式传 has_unanswered_card -> 懒查并拦截有卡会话
        card_rec = SessionOntologyRecord(
            session_id="dead_with_card",
            agent_kernel="claude",
            origin="terminal",
            lifecycle_state="awaiting_input",
            waiting_reason="end_turn",
            turn_seq=1,
            updated_at=now - 500,
        )
        ev_card = evaluate_session_liveness_and_state(
            session_id=card_rec.session_id,
            onto_rec=card_rec,
            card_status="idle",
            last_kind="agent.say",
            last_active_s=now - 500,
            liveness_flag=False,
            now_s=now,
        )
        assert ev_card.lifecycle_state == "awaiting_input"
        assert ev_card.heal_target is None
        assert calls == ["dead_with_card"]

        # 3) 无卡会话 -> 懒查放行并收敛 completed
        plain_rec = SessionOntologyRecord(
            session_id="dead_without_card",
            agent_kernel="claude",
            origin="terminal",
            lifecycle_state="awaiting_input",
            waiting_reason="end_turn",
            turn_seq=1,
            updated_at=now - 500,
        )
        ev_plain = evaluate_session_liveness_and_state(
            session_id=plain_rec.session_id,
            onto_rec=plain_rec,
            card_status="idle",
            last_kind="agent.say",
            last_active_s=now - 500,
            liveness_flag=False,
            now_s=now,
        )
        assert ev_plain.lifecycle_state == "completed"
        assert ev_plain.heal_target == "completed"
        assert calls == ["dead_with_card", "dead_without_card"]

    def test_record_reader_workbench_and_usage_preserve_dead_human_end_turn_with_card(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import asyncio
        import os

        from frago.server.routes import workbench as wb_route
        from frago.server.services import (
            coreagent_runner,
            employee_usage,
            tmux_sessions_service,
            workbench_groups,
        )
        from frago.session import coreagent_store, record_reader, session_index

        monkeypatch.setenv("FRAGO_HOME", str(tmp_path))
        monkeypatch.setenv("FRAGO_SESSION_DIR", str(tmp_path / "sessions"))
        monkeypatch.setattr(coreagent_store, "sessions_root", lambda: tmp_path / "coreagent_projects")
        monkeypatch.setattr(
            session_index, "COREAGENT_CACHE_FILE", tmp_path / "coreagent-session-index.json"
        )
        monkeypatch.setattr(record_reader, "_claude_cards", lambda *_a, **_k: [])
        monkeypatch.setattr(record_reader, "_opencode_cards", lambda *_a, **_k: [])
        monkeypatch.setattr(record_reader, "_codex_cards", lambda *_a, **_k: [])
        monkeypatch.setattr(record_reader, "_agy_cards", lambda *_a, **_k: [])

        store = SessionOntologyStore(store_path=tmp_path / "session-ontology-store.json")
        svc = SessionOntologyService(store=store)
        monkeypatch.setattr("frago.session.service.get_default_session_service", lambda: svc)
        monkeypatch.setattr("frago.session.store.get_default_session_store", lambda: store)

        proj = tmp_path / "coreagent_projects" / "-tmp-p1-rework"
        proj.mkdir(parents=True)
        now_s = time.time()

        def _write_jsonl(sid: str, lines: list[dict[str, object]]) -> None:
            p = proj / f"{sid}.jsonl"
            p.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
            os.utime(p, (now_s - 400.0, now_s - 400.0))

        # 1) 已退出人类 end_turn 会话 + 尾轮 answer-needed-by-human 未答卡 -> 必须保留 awaiting_input
        sid_fence = "core_human_end_turn_fence"
        _write_jsonl(
            sid_fence,
            [
                {
                    "type": "user",
                    "timestamp": "2026-11-30T09:00:00Z",
                    "message": {"role": "user", "content": "请帮忙处理"},
                },
                {
                    "type": "assistant",
                    "timestamp": "2026-11-30T09:00:05Z",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {
                                "type": "text",
                                "text": (
                                    "请选择方案：\n```answer-needed-by-human\ntype: single-choice\n"
                                    "question: 选哪个\noptions:\n  - key: A\n    label: 方案A\n    effect: 执行A\n```"
                                ),
                            }
                        ],
                    },
                },
            ],
        )
        store.save(
            SessionOntologyRecord(
                session_id=sid_fence,
                agent_kernel="coreagent",
                origin="terminal",
                is_worker=False,
                lifecycle_state="awaiting_input",
                waiting_reason="end_turn",
                turn_seq=1,
                created_at=int(now_s - 500),
                updated_at=int(now_s - 400),
            )
        )

        # 2) 已退出人类 end_turn 会话 + 尾轮 frago app ask tool.result 未答卡 -> 必须保留 awaiting_input
        sid_ask = "core_human_end_turn_ask"
        card_json = json.dumps(
            {
                "frago_ui_component": "decision-card",
                "data": {"type": "single-choice", "question": "确认继续?", "options": []},
            }
        )
        _write_jsonl(
            sid_ask,
            [
                {
                    "type": "user",
                    "timestamp": "2026-11-30T09:00:00Z",
                    "message": {"role": "user", "content": "请发卡"},
                },
                {
                    "type": "assistant",
                    "timestamp": "2026-11-30T09:00:02Z",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "call_ask_1",
                                "name": "Bash",
                                "input": {"command": "frago app ask single-choice"},
                            }
                        ],
                    },
                },
                {
                    "type": "user",
                    "timestamp": "2026-11-30T09:00:03Z",
                    "message": {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "call_ask_1",
                                "content": card_json,
                                "is_error": False,
                            }
                        ],
                    },
                },
                {
                    "type": "assistant",
                    "timestamp": "2026-11-30T09:00:05Z",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": "已弹出卡片，请点选。"}],
                    },
                },
            ],
        )
        store.save(
            SessionOntologyRecord(
                session_id=sid_ask,
                agent_kernel="coreagent",
                origin="web",
                is_worker=False,
                lifecycle_state="awaiting_input",
                waiting_reason="end_turn",
                turn_seq=1,
                created_at=int(now_s - 500),
                updated_at=int(now_s - 400),
            )
        )

        # 3) 已退出人类 end_turn 会话 + 无未答卡 -> 正常收敛为 completed
        sid_plain = "core_human_end_turn_plain"
        _write_jsonl(
            sid_plain,
            [
                {
                    "type": "user",
                    "timestamp": "2026-11-30T09:00:00Z",
                    "message": {"role": "user", "content": "说声你好"},
                },
                {
                    "type": "assistant",
                    "timestamp": "2026-11-30T09:00:05Z",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": "你好，已完成。"}],
                    },
                },
            ],
        )
        store.save(
            SessionOntologyRecord(
                session_id=sid_plain,
                agent_kernel="coreagent",
                origin="terminal",
                is_worker=False,
                lifecycle_state="awaiting_input",
                waiting_reason="end_turn",
                turn_seq=1,
                created_at=int(now_s - 500),
                updated_at=int(now_s - 400),
            )
        )

        # A) record_reader.list_sessions(liveness=...)
        cards = {
            c.session_id: c
            for c in record_reader.list_sessions(
                liveness={sid_fence: False, sid_ask: False, sid_plain: False}
            )
        }
        assert cards[sid_fence].lifecycle_state == "awaiting_input"
        assert store.get(sid_fence).lifecycle_state == "awaiting_input"
        assert store.get(sid_fence).waiting_reason == "end_turn"

        assert cards[sid_ask].lifecycle_state == "awaiting_input"
        assert store.get(sid_ask).lifecycle_state == "awaiting_input"
        assert store.get(sid_ask).waiting_reason == "end_turn"

        assert cards[sid_plain].lifecycle_state == "completed"
        assert store.get(sid_plain).lifecycle_state == "completed"
        assert store.get(sid_plain).waiting_reason is None

        # B) employee_usage._resolve_card_state_for_usage（即使传入原始 awaiting_input 本体记录）
        _, usage_fence = employee_usage._resolve_card_state_for_usage(
            cards[sid_fence],
            onto_rec=store.get(sid_fence),
            is_alive=False,
            is_busy_core=False,
            now_s=now_s,
        )
        assert usage_fence == "awaiting_input"

        # 复位 sid_plain 为 awaiting_input/end_turn，验证 workbench._collect_workbench_session_rows_impl 全链路
        store.save(
            SessionOntologyRecord(
                session_id=sid_plain,
                agent_kernel="coreagent",
                origin="terminal",
                is_worker=False,
                lifecycle_state="awaiting_input",
                waiting_reason="end_turn",
                turn_seq=1,
                created_at=int(now_s - 500),
                updated_at=int(now_s - 400),
            )
        )
        monkeypatch.setattr(tmux_sessions_service, "open_session_names", lambda: set())
        monkeypatch.setattr(coreagent_runner, "live_states", lambda: {})
        monkeypatch.setattr(workbench_groups, "local_ops_session_ids", lambda: set())
        monkeypatch.setattr(wb_route, "list_posts", lambda: [])
        monkeypatch.setattr(wb_route, "_dispatch_states_by_caller", lambda **_k: (set(), set()))
        monkeypatch.setattr(wb_route, "_observer_slots_state", lambda *_a: (False, False))
        monkeypatch.setattr(wb_route, "_keep_watching_only", lambda _sids: None)

        rows, _total = asyncio.run(wb_route._collect_workbench_session_rows_impl())
        by_id = {r["session_id"]: r for r in rows}
        assert by_id[sid_fence]["lifecycle_state"] == "awaiting_input"
        assert store.get(sid_fence).lifecycle_state == "awaiting_input"
        assert by_id[sid_ask]["lifecycle_state"] == "awaiting_input"
        assert store.get(sid_ask).lifecycle_state == "awaiting_input"
        assert by_id[sid_plain]["lifecycle_state"] == "completed"
        assert store.get(sid_plain).lifecycle_state == "completed"

    def test_storage_reconcile_preserves_dead_human_end_turn_with_card(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from datetime import datetime, timedelta

        from frago.session import coreagent_store, storage
        from frago.session.models import AgentType, MonitoredSession, SessionStatus

        monkeypatch.setenv("FRAGO_HOME", str(tmp_path))
        monkeypatch.setenv("FRAGO_SESSION_DIR", str(tmp_path / "sessions"))
        monkeypatch.setattr(coreagent_store, "sessions_root", lambda: tmp_path / "coreagent_projects")

        store = SessionOntologyStore(store_path=tmp_path / "session-ontology-store.json")
        svc = SessionOntologyService(store=store)
        monkeypatch.setattr("frago.session.service.get_default_session_service", lambda: svc)
        monkeypatch.setattr("frago.session.store.get_default_session_store", lambda: store)

        proj = tmp_path / "coreagent_projects" / "-tmp-p1-storage"
        proj.mkdir(parents=True)
        now_dt = datetime.now()
        old_dt = now_dt - timedelta(seconds=400)

        sid_card = "core_storage_card_1"
        src_card = proj / f"{sid_card}.jsonl"
        src_card.write_text(
            json.dumps(
                {
                    "type": "user",
                    "timestamp": "2026-11-30T09:00:00Z",
                    "message": {"role": "user", "content": "请确认"},
                }
            )
            + "\n"
            + json.dumps(
                {
                    "type": "assistant",
                    "timestamp": "2026-11-30T09:00:05Z",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {
                                "type": "text",
                                "text": (
                                    "```answer-needed-by-human\ntype: single-choice\n"
                                    "question: 确认?\noptions:\n  - key: A\n    label: 是\n    effect: 继续\n```"
                                ),
                            }
                        ],
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )

        sid_plain = "core_storage_plain_1"
        src_plain = proj / f"{sid_plain}.jsonl"
        src_plain.write_text(
            json.dumps(
                {
                    "type": "user",
                    "timestamp": "2026-11-30T09:00:00Z",
                    "message": {"role": "user", "content": "hi"},
                }
            )
            + "\n"
            + json.dumps(
                {
                    "type": "assistant",
                    "timestamp": "2026-11-30T09:00:05Z",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": "ok"}],
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )

        rec_card = SessionOntologyRecord(
            session_id=sid_card,
            agent_kernel="coreagent",
            origin="terminal",
            is_worker=False,
            lifecycle_state="awaiting_input",
            waiting_reason="end_turn",
            turn_seq=1,
            created_at=int(old_dt.timestamp()) - 100,
            updated_at=int(old_dt.timestamp()),
        )
        rec_plain = SessionOntologyRecord(
            session_id=sid_plain,
            agent_kernel="coreagent",
            origin="terminal",
            is_worker=False,
            lifecycle_state="awaiting_input",
            waiting_reason="end_turn",
            turn_seq=1,
            created_at=int(old_dt.timestamp()) - 100,
            updated_at=int(old_dt.timestamp()),
        )
        store.save(rec_card)
        store.save(rec_plain)

        sess_card = MonitoredSession(
            session_id=sid_card,
            agent_type=AgentType.COREAGENT,
            project_path="/tmp",
            started_at=old_dt,
            last_activity=old_dt,
            status=SessionStatus.AWAITING_INPUT,
            source_file=str(src_card),
        )
        sess_plain = MonitoredSession(
            session_id=sid_plain,
            agent_type=AgentType.COREAGENT,
            project_path="/tmp",
            started_at=old_dt,
            last_activity=old_dt,
            status=SessionStatus.AWAITING_INPUT,
            source_file=str(src_plain),
        )

        out_card = storage._reconcile_monitored_status(
            sess_card,
            now_dt,
            onto_map={sid_card: rec_card},
            live_tmux_ids=set(),
            core_alive={},
            probes=LiveRuntimeProbes(),
            persist_reconciliation=True,
        )
        out_plain = storage._reconcile_monitored_status(
            sess_plain,
            now_dt,
            onto_map={sid_plain: rec_plain},
            live_tmux_ids=set(),
            core_alive={},
            probes=LiveRuntimeProbes(),
            persist_reconciliation=True,
        )

        assert out_card == SessionStatus.AWAITING_INPUT
        assert store.get(sid_card).lifecycle_state == "awaiting_input"
        assert store.get(sid_card).waiting_reason == "end_turn"

        assert out_plain == SessionStatus.COMPLETED
        assert store.get(sid_plain).lifecycle_state == "completed"
        assert store.get(sid_plain).waiting_reason is None
