"""Unit tests for Employee role-based reporting language & internal collab exemption (PM-RELEASE-20261223-EMP-ROLE-REPORTING)."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from unittest.mock import patch

import pytest
from click.testing import CliRunner
from fastapi import FastAPI
from fastapi.testclient import TestClient

from frago.cli.employee_commands import _build_employee_peer_prompt, employee_group
from frago.employee import (
    EMPLOYEE_POST_SCHEMA,
    REPORTING_PROFILE_MAX_CUSTOM_NOTE_CHARS,
    REPORTING_PROFILE_MAX_LIST_ITEMS,
    VALID_REPORTING_ARCHETYPES,
    EmployeeOntologyService,
    EmployeePostRecord,
    clear_business_context_cache,
    get_post,
    save_post,
    seed_builtin_employees,
)
from frago.employee.service import _CONTEXT_BLOCK_CACHE, _context_block_fingerprint
from frago.ontology import DEFAULT_DOMAIN_REGISTRY, OntologyIntrospector
from frago.ontology.projectors import ProjectionValidationError, project_employee_post_dict
from frago.ontology.runtime import (
    REPORTING_AUDIENCE_STATES,
    REPORTING_MAX_INTERNAL_NOTICE_CHARS,
    REPORTING_MAX_RENDERED_CHARS,
    REPORTING_MAX_SLIM_CHARS,
    derive_reporting_audience_state,
    normalize_reporting_profile,
    reporting_policy_signature,
    resolve_callback_receiver_audience,
)
from frago.server.routes.employees import router as employees_router
from frago.server.services.schedule_executor import _build_employee_schedule_prompt
from frago.session.async_dispatch import AsyncDispatchJob, format_callback_prompt


@pytest.fixture(autouse=True)
def _clean_reporting_env(monkeypatch: pytest.MonkeyPatch):
    from frago.session import storage as session_storage
    from tests.conftest import clean_frago_env

    clear_business_context_cache()
    clean_frago_env(monkeypatch)
    monkeypatch.setattr(session_storage, "_live_tmux_session_ids", lambda: set())
    for key in (
        "FRAGO_CHANNEL",
        "FRAGO_SURFACE",
        "FRAGO_UNATTENDED",
    ):
        monkeypatch.delenv(key, raising=False)
    yield
    clear_business_context_cache()


class TestOntologyIntegrity:
    """AC-02: Authority ontology v1.5.0 integrity and 10 orthogonal archetypes."""

    def test_schema_integrity_and_new_classes(self):
        intro = OntologyIntrospector()
        assert intro.validate_schema_integrity() == []
        assert intro.schema["ontology_version"] == "1.11.0"

        aud_spec = DEFAULT_DOMAIN_REGISTRY.get_spec("ReportingAudienceState")
        assert aud_spec["rigidity"] == "~R"
        assert aud_spec["allowed_values"] == [
            "human_direct",
            "human_brief",
            "external_client",
            "internal_collab",
        ]

        policy_spec = DEFAULT_DOMAIN_REGISTRY.get_spec("ReportingArchetypePolicy")
        assert policy_spec["rigidity"] == "+R"
        expected_10 = {
            "executive_coordination",
            "engineering_delivery",
            "qa_audit_gate",
            "research_and_evidence",
            "film_studio_craft",
            "design_content_narrative",
            "commercial_and_bidding",
            "operations_and_org",
            "fast_lookup",
            "external_client_service",
        }
        assert set(policy_spec["archetypes"].keys()) == expected_10
        assert set(VALID_REPORTING_ARCHETYPES) == expected_10

        post_spec = DEFAULT_DOMAIN_REGISTRY.get_spec("EmployeePostResource")
        assert "reporting_profile" in post_spec.get("optional_fields", [])

        cb_spec = DEFAULT_DOMAIN_REGISTRY.get_spec("CallbackDeliveryProcess")
        assert "caller_audience" in cb_spec.get("optional_fields", [])

    def test_projector_gate2_validation(self):
        raw_ok = {
            "member_post_id": "dev-demo",
            "agent_kernel": "coreagent",
            "role_type": "execution",
            "reporting_profile": {
                "archetype": "engineering_delivery",
                "audience": "owner",
                "custom_note": "附真实单测数字与独立分支路径",
                "must_include": ["真源链路", "真源链路", "实证数字"],
            },
        }
        proj = project_employee_post_dict(raw_ok)
        assert proj.reporting_profile is not None
        assert proj.reporting_profile["archetype"] == "engineering_delivery"
        assert proj.reporting_profile["must_include"] == ["真源链路", "实证数字"]

        raw_bad = copy.deepcopy(raw_ok)
        raw_bad["reporting_profile"]["archetype"] = "nonexistent_archetype"
        with pytest.raises(ProjectionValidationError):
            project_employee_post_dict(raw_bad)


class TestStoreValidationAndLegacyCompatibility:
    """AC-03: Store round-trip, validation rules, and legacy None safety."""

    def test_schema_declares_20_fields(self):
        names = [f["name"] for f in EMPLOYEE_POST_SCHEMA["fields"]]
        assert len(names) == 20
        assert "reporting_profile" in names

    def test_round_trip_and_validation(self, tmp_path: Path):
        rec = EmployeePostRecord(
            member_post_id="eng-one",
            title="工程研发",
            agent_kernel="agy",
            role_type="execution",
            reporting_profile={
                "archetype": "engineering_delivery",
                "audience": "owner",
                "lead_with": "先讲改前问题与改后行为",
                "must_include": ["真源链路", "全量对照", "真源链路"],
                "avoid": ["代码符号开头"],
                "custom_note": "一页聚焦说明",
            },
        )
        save_post(rec, base_dir=tmp_path)
        loaded = get_post("eng-one", base_dir=tmp_path)
        assert loaded is not None
        assert loaded.reporting_profile == {
            "archetype": "engineering_delivery",
            "audience": "owner",
            "lead_with": "先讲改前问题与改后行为",
            "must_include": ["真源链路", "全量对照"],
            "avoid": ["代码符号开头"],
            "custom_note": "一页聚焦说明",
        }

        with pytest.raises(ValueError, match="Invalid reporting_profile.archetype"):
            normalize_reporting_profile({"archetype": "invalid_cluster"})

        with pytest.raises(ValueError, match="custom_note exceeds max length"):
            normalize_reporting_profile(
                {
                    "archetype": "engineering_delivery",
                    "custom_note": "x" * (REPORTING_PROFILE_MAX_CUSTOM_NOTE_CHARS + 1),
                }
            )

        with pytest.raises(ValueError, match="allows at most"):
            normalize_reporting_profile(
                {
                    "archetype": "engineering_delivery",
                    "must_include": [f"item-{i}" for i in range(REPORTING_PROFILE_MAX_LIST_ITEMS + 1)],
                }
            )

    def test_legacy_json_without_reporting_profile_stays_none_and_unmodified(self, tmp_path: Path):
        legacy_path = tmp_path / "legacy-post.json"
        legacy_raw = {
            "member_post_id": "legacy-post",
            "title": "老岗位",
            "agent_kernel": "agy",
            "kernel_mode": "follow_main",
            "role_type": "execution",
            "description": "legacy",
            "work_scope": "",
            "cwd": "",
            "knowledge_domains": [],
            "recipes": [],
            "data_slots": [],
            "schedule_ids": [],
            "active_session_ids": [],
            "allowed_commands": [],
            "skills": [],
            "color": "ocean",
            "avatar": {"kind": "default"},
            "created_at": "2026-12-01T00:00:00Z",
            "updated_at": "2026-12-01T00:00:00Z",
        }
        original_text = json.dumps(legacy_raw, ensure_ascii=False, indent=2) + "\n"
        legacy_path.write_text(original_text, encoding="utf-8")

        loaded = get_post("legacy-post", base_dir=tmp_path)
        assert loaded is not None
        assert loaded.reporting_profile is None
        assert legacy_path.read_text(encoding="utf-8") == original_text

    def test_builtin_seed_includes_reporting_profile_for_fresh_install(self, tmp_path: Path):
        report = seed_builtin_employees(base_dir=tmp_path)
        assert set(report.seeded) == {"hr", "personal-assistant"}
        hr_rec = get_post("hr", base_dir=tmp_path)
        pa_rec = get_post("personal-assistant", base_dir=tmp_path)
        assert hr_rec is not None and hr_rec.reporting_profile == {
            "archetype": "operations_and_org",
            "audience": "owner",
        }
        assert pa_rec is not None and pa_rec.reporting_profile is not None
        assert pa_rec.reporting_profile["archetype"] == "executive_coordination"


class TestLegacyFrontendSavePreservation:
    """AC-04: PUT /api/employees/{id} omitting reporting_profile preserves existing profile."""

    def test_put_without_reporting_profile_preserves_existing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setenv("FRAGO_EMPLOYEES_DIR", str(tmp_path))
        svc = EmployeeOntologyService(base_dir=tmp_path)
        profile = {
            "archetype": "qa_audit_gate",
            "audience": "owner",
            "custom_note": "三次全过率基线必附",
        }
        svc.hire(
            "qa-demo",
            title="QA",
            agent_kernel="agy",
            role_type="execution",
            reporting_profile=profile,
        )

        app = FastAPI()
        app.include_router(employees_router, prefix="/api")
        client = TestClient(app)

        # Simulate legacy EmployeeDetailDialog.tsx omitting reporting_profile
        resp = client.put(
            "/api/employees/qa-demo",
            json={
                "title": "QA Updated",
                "agent_kernel": "agy",
                "role_type": "execution",
                "description": "updated desc",
            },
        )
        assert resp.status_code == 200, resp.text
        after = get_post("qa-demo", base_dir=tmp_path)
        assert after is not None
        assert after.title == "QA Updated"
        assert after.reporting_profile == profile

        # Explicit clear sets it back to None
        resp_clear = client.put(
            "/api/employees/qa-demo",
            json={
                "title": "QA Cleared",
                "agent_kernel": "agy",
                "role_type": "execution",
                "clear_reporting_profile": True,
            },
        )
        assert resp_clear.status_code == 200, resp_clear.text
        cleared = get_post("qa-demo", base_dir=tmp_path)
        assert cleared is not None
        assert cleared.reporting_profile is None


class TestAudienceDerivationAndContextRendering:
    """AC-05, AC-06, AC-07, AC-08, AC-09, AC-11."""

    def _extract_reporting_block(self, rendered: str) -> str:
        lines = rendered.splitlines()
        start = None
        for i, line in enumerate(lines):
            if line.startswith("【对人汇报语言"):
                start = i
                break
        assert start is not None, rendered
        out: list[str] = []
        for line in lines[start:]:
            if not line.strip():
                break
            out.append(line)
        return "\n".join(out)

    def test_derivation_priority(self, monkeypatch: pytest.MonkeyPatch):
        # Owner direct
        assert derive_reporting_audience_state(caller_context_id="cli:owner") == "human_direct"
        # External client post
        ext_prof = {"archetype": "external_client_service", "audience": "external_client"}
        assert derive_reporting_audience_state(reporting_profile=ext_prof) == "external_client"
        # Internal peer caller overrides external_client / human_direct
        assert (
            derive_reporting_audience_state(
                reporting_profile=ext_prof, caller_context_id="employee:frago-pm"
            )
            == "internal_collab"
        )
        # Child env overrides cli:owner
        monkeypatch.setenv("FRAGO_ASYNC_DISPATCH_CHILD", "1")
        assert derive_reporting_audience_state(caller_context_id="cli:owner") == "internal_collab"
        monkeypatch.delenv("FRAGO_ASYNC_DISPATCH_CHILD")
        # Worker & clone env
        monkeypatch.setenv("FRAGO_AGENT_ROLE", "worker")
        assert derive_reporting_audience_state() == "internal_collab"
        monkeypatch.setenv("FRAGO_AGENT_ROLE", "employee_clone")
        assert derive_reporting_audience_state() == "internal_collab"
        monkeypatch.delenv("FRAGO_AGENT_ROLE")
        # Schedule origin -> human_brief
        monkeypatch.setenv("FRAGO_SESSION_ORIGIN", "schedule")
        assert derive_reporting_audience_state() == "human_brief"
        # External client isolation never downgrades on schedule
        assert derive_reporting_audience_state(reporting_profile=ext_prof) == "external_client"
        # Explicit audience wins
        assert (
            derive_reporting_audience_state(
                reporting_profile=ext_prof, explicit_audience="internal_collab"
            )
            == "internal_collab"
        )
        assert set(REPORTING_AUDIENCE_STATES) == {
            "human_direct",
            "human_brief",
            "external_client",
            "internal_collab",
        }

    def test_four_states_context_rendering_and_budgets(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        svc = EmployeeOntologyService(base_dir=tmp_path)
        svc.hire(
            "dev-role",
            title="研发岗位",
            agent_kernel="agy",
            role_type="execution",
            description="负责后端系统研发",
            reporting_profile={
                "archetype": "engineering_delivery",
                "audience": "owner",
                "lead_with": "先讲改前现象与改后结果",
                "custom_note": "附真实单测数字",
            },
        )
        svc.hire(
            "client-role",
            title="客户助理",
            agent_kernel="agy",
            role_type="execution",
            description="外部客户交付",
            reporting_profile={
                "archetype": "external_client_service",
                "audience": "external_client",
            },
        )

        # AC-05: human_direct
        direct_ctx = svc.build_business_context_block(
            "dev-role", auto_sync=False, reporting_audience="human_direct"
        )
        assert 'audience="human_direct"' in direct_ctx
        direct_block = self._extract_reporting_block(direct_ctx)
        assert len(direct_block) <= REPORTING_MAX_RENDERED_CHARS
        assert "先讲改前现象与改后结果" in direct_block
        assert "附真实单测数字" in direct_block

        # AC-06: human_brief via env
        monkeypatch.setenv("FRAGO_SESSION_ORIGIN", "schedule")
        brief_ctx = svc.build_business_context_block("dev-role", auto_sync=False)
        monkeypatch.delenv("FRAGO_SESSION_ORIGIN")
        assert 'audience="human_brief"' in brief_ctx
        brief_block = self._extract_reporting_block(brief_ctx)
        assert len(brief_block) <= REPORTING_MAX_RENDERED_CHARS
        assert "无人值守定时简报" in brief_block
        assert "frago app ask" in brief_block

        # AC-07: external_client
        client_ctx = svc.build_business_context_block("client-role", auto_sync=False)
        assert 'audience="external_client"' in client_ctx
        client_block = self._extract_reporting_block(client_ctx)
        assert len(client_block) <= REPORTING_MAX_RENDERED_CHARS
        assert "隔离红线高于通用规范" in client_block
        assert "file://" in client_block

        # AC-08: internal_collab (via env + clone block)
        monkeypatch.setenv("FRAGO_ASYNC_DISPATCH_CHILD", "1")
        internal_ctx = svc.build_business_context_block("dev-role", auto_sync=False)
        monkeypatch.delenv("FRAGO_ASYNC_DISPATCH_CHILD")
        assert 'audience="internal_collab"' in internal_ctx
        assert "【对人汇报语言" not in internal_ctx
        internal_lines = [ln for ln in internal_ctx.splitlines() if ln.startswith("【内部协同】")]
        assert len(internal_lines) == 1
        assert len(internal_lines[0]) <= REPORTING_MAX_INTERNAL_NOTICE_CHARS

        clone_ctx = svc.build_clone_context_block(
            "dev-role", parent_session_id="sess-parent", label="subtask"
        )
        assert 'audience="internal_collab"' in clone_ctx
        assert "【对人汇报语言" not in clone_ctx
        clone_internal = [ln for ln in clone_ctx.splitlines() if ln.startswith("【内部协同】")]
        assert len(clone_internal) == 1
        assert len(clone_internal[0]) <= REPORTING_MAX_INTERNAL_NOTICE_CHARS

        # AC-11: slim_context=True
        slim_direct = svc.build_business_context_block(
            "dev-role", auto_sync=False, slim_context=True, reporting_audience="human_direct"
        )
        slim_lines = [ln for ln in slim_direct.splitlines() if ln.startswith("【汇报】")]
        assert len(slim_lines) == 1
        assert len(slim_lines[0]) <= REPORTING_MAX_SLIM_CHARS
        assert "【对人汇报语言" not in slim_direct

        slim_internal = svc.build_business_context_block(
            "dev-role", auto_sync=False, slim_context=True, reporting_audience="internal_collab"
        )
        slim_int_lines = [ln for ln in slim_internal.splitlines() if ln.startswith("【内部协同】")]
        assert len(slim_int_lines) == 1
        assert len(slim_int_lines[0]) <= REPORTING_MAX_INTERNAL_NOTICE_CHARS

    def test_5tuple_cache_key_and_policy_fingerprint(self, tmp_path: Path):
        svc = EmployeeOntologyService(base_dir=tmp_path)
        rec, _ = svc.hire(
            "cache-role",
            title="缓存测试岗",
            agent_kernel="agy",
            role_type="execution",
            reporting_profile={"archetype": "qa_audit_gate", "audience": "owner"},
        )

        # AC-09: sequential calls across 3 audiences do not collide
        b_direct = svc.build_business_context_block(
            "cache-role", auto_sync=False, reporting_audience="human_direct"
        )
        b_internal = svc.build_business_context_block(
            "cache-role", auto_sync=False, reporting_audience="internal_collab"
        )
        b_brief = svc.build_business_context_block(
            "cache-role", auto_sync=False, reporting_audience="human_brief"
        )
        assert len({b_direct, b_internal, b_brief}) == 3
        keys_for_post = [k for k in _CONTEXT_BLOCK_CACHE if k[1] == "cache-role"]
        assert len(keys_for_post) == 3
        assert all(len(k) == 5 for k in keys_for_post)
        assert {k[4] for k in keys_for_post} == {"human_direct", "internal_collab", "human_brief"}

        # Fingerprint includes policy signature
        fp1 = _context_block_fingerprint(tmp_path, "cache-role", rec, slim_context=False)
        assert len(fp1) == 7
        assert fp1[6] == reporting_policy_signature()

        with patch(
            "frago.employee.service.reporting_policy_signature",
            return_value="deadbeef00000000",
        ):
            fp2 = _context_block_fingerprint(tmp_path, "cache-role", rec, slim_context=False)
            assert fp2[6] != fp1[6]

        # Updating reporting_profile invalidates cache immediately
        svc.bind_territory(
            "cache-role",
            reporting_profile={
                "archetype": "fast_lookup",
                "audience": "owner",
                "custom_note": "首行直答",
            },
        )
        b_direct_after = svc.build_business_context_block(
            "cache-role", auto_sync=False, reporting_audience="human_direct"
        )
        assert "首行直答" in b_direct_after
        assert b_direct_after != b_direct


class TestAsyncCallbackAndCliAndSchedule:
    """AC-10 + CLI + schedule_executor integration."""

    @pytest.mark.parametrize("kind,mode", [("clone", "clone"), ("employee", "invoke"), ("worker", "new")])
    def test_callback_wording_by_audience_and_legacy_fallback(
        self, kind: str, mode: str, monkeypatch: pytest.MonkeyPatch
    ):
        base_kwargs = {
            "job_id": "disp-123456789abc",
            "kind": kind,
            "mode": mode,
            "caller_session_id": "sess-caller",
            "caller_employee_id": "frago-pm",
            "caller_cwd": "/tmp",
            "target_session_id": "sess-target",
            "target_name": "target",
            "employee_id": "frago-developer" if kind != "worker" else None,
            "agent": "agy",
            "cwd": "/tmp",
            "prompt": "p",
            "task_summary": "do task",
            "status": "completed",
            "exit_code": 0,
            "output": "done",
        }

        internal_job = AsyncDispatchJob(**base_kwargs, caller_audience="internal_collab")
        internal_msg = format_callback_prompt(internal_job)
        assert 'caller_audience="internal_collab"' in internal_msg
        assert "免强求对人汇报腔" in internal_msg
        assert "向人类给出最终结果" not in internal_msg

        direct_job = AsyncDispatchJob(**base_kwargs, caller_audience="human_direct")
        direct_msg = format_callback_prompt(direct_job)
        assert 'caller_audience="human_direct"' in direct_msg
        assert "按本岗对人汇报语言" in direct_msg

        brief_job = AsyncDispatchJob(**base_kwargs, caller_audience="human_brief")
        brief_msg = format_callback_prompt(brief_job)
        assert 'caller_audience="human_brief"' in brief_msg
        assert "frago app ask" in brief_msg

        # Legacy caller_audience=None falls back to receiver env
        legacy_job = AsyncDispatchJob(**base_kwargs, caller_audience=None)
        monkeypatch.setenv("FRAGO_ASYNC_DISPATCH_CHILD", "1")
        assert resolve_callback_receiver_audience(None) == "internal_collab"
        legacy_internal = format_callback_prompt(legacy_job)
        assert "免强求对人汇报腔" in legacy_internal

        monkeypatch.delenv("FRAGO_ASYNC_DISPATCH_CHILD")
        monkeypatch.setenv("FRAGO_SESSION_ORIGIN", "schedule")
        legacy_brief = format_callback_prompt(legacy_job)
        assert 'caller_audience="human_brief"' in legacy_brief
        assert "frago app ask" in legacy_brief

    def test_cli_hire_bind_show_context_and_peer_prompt(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setenv("FRAGO_EMPLOYEES_DIR", str(tmp_path))
        runner = CliRunner()

        res = runner.invoke(
            employee_group,
            [
                "hire",
                "cli-dev",
                "--title",
                "CLI 研发岗",
                "--kernel",
                "agy",
                "--role-type",
                "execution",
                "--no-schedule",
                "--reporting-profile",
                json.dumps({"archetype": "engineering_delivery", "custom_note": "CLI 定制注"}),
                "--json",
            ],
        )
        assert res.exit_code == 0, res.output
        hired = json.loads(res.output)
        assert hired["reporting_profile"]["archetype"] == "engineering_delivery"

        res_show = runner.invoke(employee_group, ["show", "cli-dev"])
        assert res_show.exit_code == 0
        assert "Reporting:   engineering_delivery (audience=owner)" in res_show.output

        res_ctx_direct = runner.invoke(
            employee_group, ["context", "cli-dev", "--audience", "human_direct"]
        )
        assert res_ctx_direct.exit_code == 0
        assert 'audience="human_direct"' in res_ctx_direct.output
        assert "CLI 定制注" in res_ctx_direct.output

        res_ctx_int = runner.invoke(
            employee_group, ["context", "cli-dev", "--audience", "internal_collab"]
        )
        assert res_ctx_int.exit_code == 0
        assert 'audience="internal_collab"' in res_ctx_int.output
        assert "【内部协同】" in res_ctx_int.output
        assert "【对人汇报语言" not in res_ctx_int.output

        # Peer prompt helper distinguishes owner direct vs internal peer
        rec = get_post("cli-dev", base_dir=tmp_path)
        assert rec is not None
        _, owner_prompt = _build_employee_peer_prompt(rec, "查一下状态", caller_context_id="cli:owner")
        assert 'audience="human_direct"' in owner_prompt
        _, peer_prompt = _build_employee_peer_prompt(
            rec, "协查一下", caller_context_id="employee:frago-pm"
        )
        assert 'audience="internal_collab"' in peer_prompt

        # schedule_executor passes human_brief explicitly
        sched_prompt = _build_employee_schedule_prompt(rec, "跑早间简报", schedule_id="sch-1")
        assert 'audience="human_brief"' in sched_prompt
        assert "frago app ask" in sched_prompt

        # Explicit clear via bind
        res_bind = runner.invoke(
            employee_group,
            ["bind", "cli-dev", "--clear-reporting-profile", "--json"],
        )
        assert res_bind.exit_code == 0, res_bind.output
        assert json.loads(res_bind.output)["reporting_profile"] is None


class TestAcceptancePolishFixes:
    """Polish fixes from 06-tester-acceptance-report.md (PM-RELEASE-20261223-EMP-ROLE-REPORTING)."""

    def test_external_client_avoid_has_no_triple_slash_and_signature_updates(self):
        from frago.employee.service import _render_reporting_guidance_lines
        from frago.ontology.runtime import get_reporting_archetype_policy

        policy = get_reporting_archetype_policy("external_client_service")
        assert policy is not None
        assert policy["avoid"] == [
            "本机路径、`file://`、知识域、配方名、同侪名录",
            "历史会话、凭据、内部过程痕迹",
        ]
        assert REPORTING_MAX_RENDERED_CHARS == 300
        assert reporting_policy_signature() != "36e3d45156ff8673"

        rec = EmployeePostRecord(
            member_post_id="ext-polish",
            title="客户助理",
            agent_kernel="agy",
            role_type="execution",
            reporting_profile={"archetype": "external_client_service", "audience": "external_client"},
        )
        rendered = "\n".join(
            _render_reporting_guidance_lines(
                rec, effective_audience="external_client", slim_context=False
            )
        )
        assert "file:///" not in rendered
        assert "`file://`" in rendered
        assert "忌：本机路径、`file://`、知识域、配方名、同侪名录、历史会话、凭据、内部过程痕迹" in rendered

    def test_clone_callback_linebreaks_and_deduped_closing_wording(self):
        for aud in ("human_direct", "human_brief", "external_client"):
            job = AsyncDispatchJob(
                job_id="disp-polish-001",
                kind="clone",
                mode="clone",
                caller_session_id="sess-caller",
                caller_employee_id="frago-developer",
                caller_cwd="/tmp",
                target_session_id="child-s1",
                target_name="child",
                employee_id="frago-developer",
                agent="agy",
                cwd="/tmp",
                prompt="p",
                task_summary="subtask",
                status="completed",
                exit_code=0,
                output="done",
                caller_audience=aud,
            )
            msg = format_callback_prompt(job)
            closing = msg.split("---\n", 1)[1].split("</frago-async-callback>")[0]
            lines = [ln for ln in closing.splitlines() if ln.strip()]
            assert len(lines) == 3, (aud, lines)
            assert lines[1].startswith("1. ")
            assert lines[2].startswith("2. ")
            assert lines[1].count("收口") == 1, (aud, lines[1])
            if aud == "human_brief":
                assert "无人值守定时简报" in lines[1]
                assert "frago app ask" in lines[1]
            elif aud == "external_client":
                assert "隔离红线高于通用汇报规范" in lines[1]
                assert "剥离全部内部路径、工具与同侪痕迹" in lines[1]

    @pytest.mark.parametrize("arch_id", sorted(VALID_REPORTING_ARCHETYPES))
    @pytest.mark.parametrize("note_kind", ["n0", "n35", "n160"])
    @pytest.mark.parametrize("audience", ["human_direct", "human_brief", "external_client"])
    def test_ten_archetypes_budget_matrix_preserves_core_fields_and_redlines(
        self, arch_id: str, note_kind: str, audience: str
    ):
        from frago.employee.service import _render_reporting_guidance_lines
        from frago.ontology.runtime import get_reporting_archetype_policy

        notes = {
            "n0": "",
            "n35": "附真实单测数字与独立分支路径及未改项边界说明，避免口头估算或空泛描述。"[:35],
            "n160": ("请严格围绕业务影响与可验证终态汇报，禁止空泛口号与过程流水账。" * 6)[:160],
        }
        note = notes[note_kind]
        arch = get_reporting_archetype_policy(arch_id)
        assert arch is not None

        profile: dict[str, object] = {
            "archetype": arch_id,
            "audience": "external_client" if arch_id == "external_client_service" else "owner",
        }
        if note:
            profile["custom_note"] = note

        rec = EmployeePostRecord(
            member_post_id=f"mx-{arch_id}",
            title=arch["label"],
            agent_kernel="agy",
            role_type="execution",
            reporting_profile=profile,
        )
        lines = _render_reporting_guidance_lines(
            rec, effective_audience=audience, slim_context=False
        )
        joined = "\n".join(lines)

        assert len(joined) <= REPORTING_MAX_RENDERED_CHARS
        assert f"先讲：{arch['lead_with']}" in lines
        assert f"必含：{'、'.join(arch['must_include'])}" in lines
        assert f"忌：{'、'.join(arch['avoid'])}" in lines
        assert f"证据：{arch['evidence_standard']}" in lines

        if audience == "human_brief":
            assert lines[-1] == "本轮为无人值守定时简报，禁调 `frago app ask`。"
        if audience == "external_client":
            assert "隔离红线高于通用规范，禁露 `file://`、本机路径、内部工具、知识域或同侪名录。" in lines

        if note_kind == "n0":
            assert "…" not in joined
            assert not any(ln.startswith("要点：") for ln in lines)
        elif note_kind == "n35":
            assert "…" not in joined
            assert f"要点：{note}" in lines
        else:
            note_lines = [ln for ln in lines if ln.startswith("要点：")]
            assert len(note_lines) == 1
            # Core lines precede trailing custom_note
            assert lines.index(note_lines[0]) > lines.index(f"证据：{arch['evidence_standard']}")

