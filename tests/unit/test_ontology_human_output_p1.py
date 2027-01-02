"""Phase 1 unit & contract tests for PM-RELEASE-20270102-ONTOLOGY-HUMAN-OUTPUT-1 (Ontology v1.11.0)."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from frago.ontology import (
    HUMAN_OUTPUT_POLICY_DEFAULTS,
    HUMAN_OUTPUT_REASON_CODES,
    HUMAN_OUTPUT_STATUSES,
    ActionContractError,
    OntologyIntrospector,
    PreconditionViolationError,
    build_synthesize_human_output_contract,
)
from frago.server.services.human_output_service import (
    WS_SESSION_HUMAN_OUTPUT_UPDATED,
    HumanOutputService,
)
from frago.session.human_output import (
    enforce_output_guardrails,
    evaluate_policy_skip,
    extract_artifact_refs,
    extract_recent_turns_summary,
    get_human_output_rev,
    has_technical_noise,
    load_observer_progress_context,
    read_human_outputs_delta,
    resolve_turn_anchor_records,
    strip_and_preserve_protocol_blocks,
    synthesize_human_output,
    to_public_projection,
)
from frago.session.unified_record import UnifiedRecord


def _rec(rid: str, seq: int, kind: str, text: str = "", *, agent_path: tuple[str, ...] = ()) -> UnifiedRecord:
    payload = {"text": text} if kind in ("user.say", "agent.say") else {"name": text}
    return UnifiedRecord(
        id=rid,
        session_id="sess-test-001",
        group_id=None,
        seq=seq,
        ts=1700000000000 + seq * 1000,
        kind=kind,
        agent_path=agent_path,
        payload=payload,
        raw_available=True,
    )


class TestOntologyV1110GatesAndContracts:
    """Gate 1/2/3 verification for v1.11.0 HumanOutput ontology."""

    def test_v1110_schema_classes_enums_and_contract(self) -> None:
        insp = OntologyIntrospector()
        assert insp.schema["ontology_version"] == "1.11.0"
        assert insp.validate_schema_integrity() == []

        art = insp.get_domain_class("HumanOutputArtifact")
        assert art is not None and art["rigidity"] == "+R"
        assert art["storage_filename"] == "human-outputs.jsonl"

        state = insp.get_domain_class("TurnHumanOutputState")
        assert state is not None and state["rigidity"] == "~R"
        assert tuple(state["allowed_values"]) == HUMAN_OUTPUT_STATUSES
        assert tuple(state["controlled_reason_codes"]) == HUMAN_OUTPUT_REASON_CODES

        pol = insp.get_domain_class("HumanOutputPolicy")
        assert pol is not None and pol["rigidity"] == "+R"
        assert pol["eligible_audiences"] == ["human_direct"]
        assert pol["excluded_origins"] == ["worker", "schedule"]
        assert pol["min_raw_chars_threshold"] == 140
        assert pol["outbound_wait_timeout_seconds"] == 10

        contract = build_synthesize_human_output_contract(insp)
        assert contract.side_effects.mutates_targets == ("HumanOutputArtifact",)
        assert contract.side_effects.produces_artifacts == ("TurnHumanOutputState",)

    def test_contract_rejects_raw_transcript_mutation_or_fake_audience(self, tmp_path: Path) -> None:
        with pytest.raises(PreconditionViolationError):
            synthesize_human_output(
                session_id="sess-1",
                family="agy",
                turn_marker="m1",
                raw_text="hello",
                audience="employee_to_employee",
                origin="channel",
                mutate_transcript_requested=False,
                base_dir=tmp_path,
            )

        with pytest.raises(ActionContractError):
            synthesize_human_output(
                session_id="sess-1",
                family="agy",
                turn_marker="m1",
                raw_text="hello",
                audience="human_direct",
                origin="channel",
                mutate_transcript_requested=True,
                base_dir=tmp_path,
            )


class TestProtocolStrippingAndGuardrails:
    """Tests for P0 payload preservation, <at> full-set guard, artifact_refs, and 140-char noise rule."""

    def test_strip_preserves_decision_card_ui_component_and_artifact_refs(self) -> None:
        raw = (
            '<at user_id="ou_111">蔡佳</at> <at user_id="ou_222">运维</at> 已完成核查，详情见 '
            "[report.md](file:///home/agy/.frago/data/frago-dev/demo/report.md#L10-L20)。\n\n"
            '```json\n{"frago_ui_component": "image-grid", "images": [{"src": "/tmp/a.png"}]}\n```\n\n'
            "```answer-needed-by-human\n"
            '{"type": "single-choice", "question": "是否重启？", "options": [{"key": "A", "label": "重启", "effect": "立即生效"}]}\n'
            "```"
        )
        stripped = strip_and_preserve_protocol_blocks(raw)
        assert stripped.decision_card is not None
        assert stripped.decision_card.get("action_type") == "single-choice"
        assert len(stripped.ui_component_blocks) == 1
        assert "frago_ui_component" not in stripped.pure_prose
        assert "answer-needed-by-human" not in stripped.pure_prose
        assert len(stripped.artifact_refs) == 1
        assert stripped.artifact_refs[0] == {
            "label": "report.md",
            "path": "/home/agy/.frago/data/frago-dev/demo/report.md",
            "line": 10,
        }
        assert len(stripped.feishu_at_tags) == 2

    def test_full_at_set_preservation_restores_all_missing_mentions(self) -> None:
        raw = '<at user_id="ou_111">蔡佳</at> 请通知 <at user_id="ou_222">运维机器人</at> 处理升级。'
        ok, guarded, rc = enforce_output_guardrails(raw, "升级已经准备就绪，可以安排切换。")
        assert ok is True and rc is None
        assert '<at user_id="ou_111">蔡佳</at>' in guarded
        assert '<at user_id="ou_222">运维机器人</at>' in guarded

    def test_short_reply_140_threshold_and_technical_noise_exception(self) -> None:
        # <=140 natural prose -> skip
        skip, rc = evaluate_policy_skip(
            '<at user_id="ou_111">蔡佳</at> 好的，已经处理完了，明天再核对一次。',
            audience="human_direct",
            origin="channel",
        )
        assert skip is True and rc == "short_reply"

        # <=140 but with traceback -> DO NOT skip
        noise_text = 'Traceback (most recent call last):\n  File "/workspace/frago/app.py", line 42\nValueError: bad'
        assert len(noise_text) <= 140
        assert has_technical_noise(noise_text) is True
        skip2, rc2 = evaluate_policy_skip(noise_text, audience="human_direct", origin="channel")
        assert skip2 is False and rc2 is None

        # worker / schedule excluded by origin; internal_collab excluded by audience
        assert evaluate_policy_skip("x" * 200, audience="human_direct", origin="worker") == (True, "origin_excluded")
        assert evaluate_policy_skip("x" * 200, audience="human_direct", origin="schedule") == (True, "origin_excluded")
        assert evaluate_policy_skip("x" * 200, audience="internal_collab", origin="channel") == (True, "audience_excluded")

    def test_observer_slots_tail_dict_reading_and_recent_turns_by_turn(self, tmp_path: Path) -> None:
        sdir = tmp_path / "agy" / "sess-ctx"
        sdir.mkdir(parents=True)
        (sdir / "observer-slots.json").write_text(
            json.dumps(
                {
                    "version": 2,
                    "phase_goal": "升级飞书出站人话能力",
                    "tail": {"kind": "output", "text": "已完成本体设计"},
                    "decision": "是否启动第一阶段",
                    "tasks": [{"title": "本体升级", "status": "doing", "conclusion": "已写完"}],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        ctx = load_observer_progress_context("sess-ctx", "agy", base_dir=tmp_path)
        assert ctx["phase_goal"] == "升级飞书出站人话能力"
        assert ctx["tail"] == {"kind": "output", "text": "已完成本体设计"}

        recs = [
            _rec("u1", 1, "user.say", "帮我查状态"),
            _rec("t1", 2, "tool.call", "run_command"),
            _rec("a1", 3, "agent.say", "第一轮已完成"),
            _rec("u2", 4, "user.say", "接着改配置"),
            _rec("t2", 5, "tool.call", "edit_file"),
            _rec("a2#0", 6, "agent.say", "前半段总结"),
            _rec("a2#1", 7, "agent.say", "后半段结论"),
        ]
        turns = extract_recent_turns_summary("sess-test-001", max_turns=5, records=recs)
        assert len(turns) == 2
        anchor_id, covered = resolve_turn_anchor_records("sess-test-001", records=recs)
        assert anchor_id == "a2#1"
        assert covered == ["a2#0", "a2#1"]


class TestHumanOutputServiceAndOutboundIntegration:
    """Tests for sidecar watermark, single-flight, 10s outbound timeout fallback, and parallel watch_tick."""

    def test_sidecar_rev_monotonic_delta_and_cache_hit(self, tmp_path: Path) -> None:
        calls: list[str] = []

        def fake_ask(prompt: str) -> dict[str, object]:
            calls.append(prompt)
            return {"ok": True, "text": "第一阶段已经完成并验证通过，现有接口可直接联调。", "model": "mock-flash"}

        long_raw = "经过排查 `src/frago/server/services/primary/watcher.py` 等 5 个文件后，修复了并发串行问题并跑通全部 200 项单元测试。" * 3
        recs = [
            _rec("u1", 1, "user.say", "修一下出站"),
            _rec("a1#0", 2, "agent.say", long_raw[:100]),
            _rec("a1#1", 3, "agent.say", long_raw[100:]),
        ]

        res1 = synthesize_human_output(
            session_id="sess-rev",
            family="agy",
            turn_marker="agy:turn-1",
            raw_text=long_raw,
            audience="human_direct",
            origin="channel",
            mutate_transcript_requested=False,
            base_dir=tmp_path,
            records=recs,
            ask_fn=fake_ask,
        )
        assert res1["status"] == "ready"
        assert res1["human_output_rev"] == 1
        assert res1["record_id"] == "a1#1"
        assert res1["covered_record_ids"] == ["a1#0", "a1#1"]
        assert len(calls) == 1

        # L1 cache hit avoids second model call
        res2 = synthesize_human_output(
            session_id="sess-rev",
            family="agy",
            turn_marker="agy:turn-1",
            raw_text=long_raw,
            audience="human_direct",
            origin="channel",
            mutate_transcript_requested=False,
            base_dir=tmp_path,
            records=recs,
            ask_fn=fake_ask,
        )
        assert res2.get("cached") is True
        assert len(calls) == 1

        assert get_human_output_rev("sess-rev", "agy", base_dir=tmp_path) == 1
        latest, delta = read_human_outputs_delta("sess-rev", "agy", after_rev=0, base_dir=tmp_path)
        assert latest == 1 and len(delta) == 1
        proj = to_public_projection(delta[0])
        assert set(proj.keys()) == {
            "status",
            "text",
            "reason_code",
            "turn_marker",
            "record_id",
            "covered_record_ids",
            "artifact_refs",
            "model_role",
            "generated_at",
        }

    def test_outbound_timeout_falls_back_raw_while_background_finishes_and_pushes_ws(self, tmp_path: Path) -> None:
        ws_events: list[dict[str, object]] = []
        release_ev = threading.Event()

        def slow_ask(_prompt: str) -> dict[str, object]:
            release_ev.wait(timeout=2.0)
            return {"ok": True, "text": "后台已整理完最终结论，所有检查均已通过。"}

        svc = HumanOutputService(
            base_dir=tmp_path,
            ask_fn=slow_ask,
            bound_fn=lambda: True,
            broadcast_fn=ws_events.append,
        )
        try:
            long_raw = "这是一段很长的工程排查输出，包含多个模块修改与验证细节。" * 8
            out = asyncio.run(
                svc.resolve_for_outbound(
                    session_id="sess-timeout",
                    family="agy",
                    turn_marker="agy:slow-1",
                    raw_text=long_raw,
                    wait_timeout_s=0.1,
                )
            )
            assert out["use_human"] is False
            assert out["outbound_text"] == long_raw
            assert out["projection"]["reason_code"] == "timeout"

            # Unblock background task and ensure it finishes + emits ready WS event
            release_ev.set()
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                if any(e["human_output"]["status"] == "ready" for e in ws_events):
                    break
                time.sleep(0.02)

            statuses = [e["human_output"]["status"] for e in ws_events]
            assert "pending" in statuses
            assert "ready" in statuses
            assert get_human_output_rev("sess-timeout", "agy", base_dir=tmp_path) >= 2
        finally:
            svc.close()

    def test_watch_tick_runs_multiple_conversations_concurrently(self) -> None:
        from frago.server.services.primary import watcher

        active = 0
        max_active = 0

        async def fake_flush(_svc, conv_key: str, **_kw) -> bool:
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            await asyncio.sleep(0.08)
            active -= 1
            return True

        fake_svc = SimpleNamespace(
            _pa_tmux_runner=SimpleNamespace(active_session_keys=lambda: ["c1", "c2", "c3"]),
            _watched_channel_convs=set(),
        )
        with (
            patch.object(watcher, "sync_watched_convs_from_store", lambda _s: None),
            patch.object(watcher, "flush_conv_delivery", fake_flush),
        ):
            t0 = time.monotonic()
            asyncio.run(watcher.watch_tick(fake_svc, fallback_key="__fallback__"))
            elapsed = time.monotonic() - t0

        assert max_active >= 2
        assert elapsed < 0.22

    def test_cli_session_humanize_signature_and_json_output(self, tmp_path: Path) -> None:
        from frago.cli.session_commands import session_group

        runner = CliRunner()
        long_draft = "详细排查了 12 个后端路由和 4 个状态机，全部单测已通过。" * 5
        fake_res = {
            "status": "ready",
            "text": "后端路由和状态机都已修复并通过测试。",
            "reason_code": None,
            "turn_marker": "agy:cli:1234",
            "record_id": "a1",
            "covered_record_ids": ["a1"],
            "artifact_refs": [],
            "model_role": "observer",
            "generated_at": 1700000000000,
            "human_output_rev": 1,
        }

        with (
            patch("frago.session.record_reader.detect_family", return_value="agy"),
            patch("frago.session.record_reader.read_records", return_value=[]),
            patch("frago.session.human_output.synthesize_human_output", return_value=fake_res),
        ):
            result = runner.invoke(
                session_group,
                ["humanize", "sess-cli-1", "--turns", "5", "--text", long_draft, "--json"],
            )
            assert result.exit_code == 0, result.output
            parsed = json.loads(result.output)
            assert parsed["session_id"] == "sess-cli-1"
            assert parsed["human_output"]["status"] == "ready"
            assert parsed["human_output"]["text"] == "后端路由和状态机都已修复并通过测试。"

    def test_workbench_records_reconcile_and_regenerate_api_contract(self, tmp_path: Path) -> None:
        from frago.server.routes import workbench as wb
        from frago.server.websocket import get_server_boot_id
        from frago.session.human_output import append_human_output_entry

        sid = "sess-wb-reconcile"
        fake_session_file = tmp_path / "raw.jsonl"
        fake_session_file.write_text('{"type":"assistant"}\n', encoding="utf-8")
        recs = [
            _rec("u1", 1, "user.say", "请帮我查一下今天的日志"),
            _rec("a1#0", 2, "agent.say", "详细排查了 10 个模块并修改了 4 个配置文件。" * 6),
        ]

        saved = append_human_output_entry(
            sid,
            "agy",
            {
                "status": "ready",
                "text": "今天的日志排查完了，4 处配置问题已经修好。",
                "reason_code": None,
                "turn_marker": "agy:turn-wb-1",
                "record_id": "a1#0",
                "covered_record_ids": ["a1#0"],
                "artifact_refs": [{"label": "report.md", "path": "/tmp/report.md"}],
                "model_role": "observer",
                "generated_at": 1700000005000,
                "raw_sha256": "deadbeef",
            },
            base_dir=tmp_path,
        )
        assert saved["human_output_rev"] == 1

        orig_get_base = None
        with (
            patch("frago.session.storage.get_session_base_dir", return_value=tmp_path),
            patch.object(wb.record_reader, "detect_family", return_value="agy"),
            patch.object(wb.record_reader, "locate_session_file", return_value=fake_session_file),
            patch.object(wb.record_reader, "read_records", return_value=recs),
        ):
            # 1) /records attaches frozen 9-field human_output
            attached = wb._attach_human_output_projections(sid, [{"id": r.id, "seq": r.seq} for r in recs])
            assert "human_output" not in attached[0]
            assert attached[1]["human_output"]["status"] == "ready"
            assert attached[1]["human_output"]["record_id"] == "a1#0"
            assert attached[1]["human_output"]["artifact_refs"] == [{"label": "report.md", "path": "/tmp/report.md"}]

            # 2) POST /reconcile with lagging human_output_rev=0 MUST NOT return unchanged=True
            rec_out = wb._reconcile_sessions_core(
                client_boot_id=get_server_boot_id(),
                watermarks=[
                    {
                        "session_id": sid,
                        "record_max_seq": 2,
                        "queue_rev": 0,
                        "inbox_rev": 0,
                        "dispatch_rev": 0,
                        "human_output_rev": 0,
                        "turn_seq": 0,
                        "abort_epoch": 0,
                    }
                ],
            )
            entry = rec_out["results"][sid]
            assert entry.get("unchanged") is not True
            assert entry["watermark"]["human_output_rev"] == 1
            assert len(entry["human_outputs_delta"]) == 1
            assert entry["human_outputs_delta"][0]["text"] == "今天的日志排查完了，4 处配置问题已经修好。"

            # 3) POST /reconcile with synced human_output_rev=1 returns unchanged=True
            rec_out2 = wb._reconcile_sessions_core(
                client_boot_id=get_server_boot_id(),
                watermarks=[
                    {
                        "session_id": sid,
                        "record_max_seq": 2,
                        "queue_rev": 0,
                        "inbox_rev": 0,
                        "dispatch_rev": 0,
                        "human_output_rev": 1,
                        "turn_seq": 0,
                        "abort_epoch": 0,
                    }
                ],
            )
            assert rec_out2["results"][sid] == {"unchanged": True}

            # 4) POST /human-output/regenerate returns 202 payload
            ws_events: list[dict[str, object]] = []
            mock_ho_svc = HumanOutputService(
                base_dir=tmp_path,
                ask_fn=lambda _p: {"ok": True, "text": "重新整理后的人话总结。"},
                bound_fn=lambda: True,
                broadcast_fn=ws_events.append,
            )
            try:
                with patch("frago.server.services.human_output_service.get_human_output_service", return_value=mock_ho_svc):
                    regen = asyncio.run(
                        wb.regenerate_workbench_human_output(
                            sid,
                            wb.HumanOutputRegenerateRequest(record_id="a1#0", force=True),
                        )
                    )
                assert regen["accepted"] is True
                assert regen["record_id"] == "a1#0"
                assert regen["status"] == "pending"
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    if any(e["human_output"]["status"] == "ready" for e in ws_events):
                        break
                    time.sleep(0.02)
                assert any(
                    e["human_output"]["text"] == "重新整理后的人话总结。"
                    for e in ws_events
                    if e["human_output"]["status"] == "ready"
                )
            finally:
                mock_ho_svc.close()

    def test_watcher_flush_preserves_decision_card_when_humanized(self, tmp_path: Path) -> None:
        from frago.server.services.primary import watcher

        raw_with_card = (
            '<at user_id="ou_111">蔡佳</at> 排查了后端 8 个文件与 14 个配置项，确认必须重启网关才能生效，详情略。' * 5
            + "\n\n```answer-needed-by-human\n"
            + '{"type": "single-choice", "question": "是否现在重启？", "options": [{"key": "A", "label": "现在重启", "effect": "立即生效"}]}\n'
            + "```"
        )
        delivered: list[tuple[str, dict[str, object]]] = []

        async def fake_deliver(text: str, route: dict[str, object]) -> dict[str, object]:
            delivered.append((text, route))
            return {"status": "sent", "advance_marker": True}

        mock_ho_svc = HumanOutputService(
            base_dir=tmp_path,
            ask_fn=lambda _p: {"ok": True, "text": '<at user_id="ou_111">蔡佳</at> 问题已查清，需要重启网关生效。'},
            bound_fn=lambda: True,
        )
        fake_tc = SimpleNamespace(
            done=True,
            final_text=raw_with_card,
            last_uuid="agy:turn-card-1",
            session_id="sess-card-1",
            tool_decision_cards=[],
        )
        fake_svc = SimpleNamespace(
            _bootstrapping_convs=set(),
            _compacting_convs=set(),
            _inflight_turn_routes={},
            _conv_route_cache={"feishu:cli_x:oc_1": {"channel": "feishu:cli_x", "chat_id": "oc_1"}},
            _conv_session_meta={"feishu:cli_x:oc_1": {"session_id": "sess-card-1", "slot_key": "feishu:cli_x:oc_1"}},
            _last_delivered_marker={},
            _last_polled_mtime={},
            _watch_mtime={},
            _conv_mtime_cache={},
            _conv_delivery_locks={},
            _watch_poll=lambda _k, _s: (123.0, fake_tc),
            deliver=fake_deliver,
        )
        try:
            with (
                patch("frago.session.record_reader.detect_family", return_value="agy"),
                patch("frago.session.record_reader.read_records", return_value=[]),
                patch("frago.server.services.human_output_service.get_human_output_service", return_value=mock_ho_svc),
            ):
                ok = asyncio.run(watcher.flush_conv_delivery(fake_svc, "feishu:cli_x:oc_1", fallback_key="__fallback__"))
            assert ok is True
            assert len(delivered) == 1
            sent_text, sent_route = delivered[0]
            assert "问题已查清，需要重启网关生效" in sent_text
            assert '<at user_id="ou_111">蔡佳</at>' in sent_text
            assert isinstance(sent_route.get("decision_card"), dict)
            assert sent_route["decision_card"]["action_type"] == "single-choice"
        finally:
            mock_ho_svc.close()
