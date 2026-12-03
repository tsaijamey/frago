"""Employee and Session Ontology integration unit tests."""

from pathlib import Path

import pytest

from frago.employee.ledger import _inspect_session_dir
from frago.ontology import AgentSessionProcess, SessionLifecycleState, SessionOriginState
from frago.session.service import SessionOntologyService
from frago.session.store import SessionOntologyStore


def test_employee_ledger_inspects_session_with_ontology_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_file = tmp_path / "sessions.json"
    store = SessionOntologyStore(store_file)
    monkeypatch.setattr("frago.session.store._DEFAULT_SESSION_STORE", store)
    service = SessionOntologyService(store=store)

    session_id = "sess-emp-ont-001"
    session_dir = tmp_path / session_id
    session_dir.mkdir(parents=True)
    metadata_file = session_dir / "metadata.json"
    metadata_file.write_text('{"id": "sess-emp-ont-001", "driver": "claude"}', encoding="utf-8")

    # Launch ontology session
    proj = service.launch_agent_session(
        session_id=session_id,
        agent_kernel="claude",
        origin="terminal",
        cwd=str(session_dir),
    )
    assert proj.lifecycle_state is not None
    assert proj.lifecycle_state.value == SessionLifecycleState.RUNNING.value
    assert proj.origin_state is not None
    assert proj.origin_state.value == SessionOriginState.TERMINAL.value

    # Inspect session directory using employee ledger inspect logic
    inspected = _inspect_session_dir(session_dir, session_id)
    assert inspected is not None
    assert inspected["session_id"] == session_id
    assert inspected["lifecycle_state"] == SessionLifecycleState.RUNNING.value
    assert inspected["origin"] == SessionOriginState.TERMINAL.value
    assert inspected.get("is_worker", False) is False

    # Verify AgentSessionProcess instance projection
    process = store.get(session_id)
    assert process is not None
    assert process.session_id == session_id
    session_process = service.get_session_process(session_id)
    assert isinstance(session_process, AgentSessionProcess)


class TestPrototypeGuardrailContextInjection:
    """Verify first-screen canonical prototype & reverse-prohibition guardrails."""

    def test_frago_pm_and_ui_designer_inject_guardrail_when_canonical_exists(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from frago.employee import EmployeeOntologyService

        emp_dir = tmp_path / "employees"
        monkeypatch.setenv("FRAGO_EMPLOYEES_DIR", str(emp_dir))
        monkeypatch.setenv("FRAGO_HOME", str(tmp_path))

        proto_path = (
            tmp_path
            / "data"
            / "frago-webui"
            / "20260924-page-polish"
            / "prototype"
            / "index.html"
        )
        proto_path.parent.mkdir(parents=True, exist_ok=True)
        proto_path.write_text("<html><body>canonical</body></html>", encoding="utf-8")

        handbook_path = (
            tmp_path
            / "data"
            / "frago"
            / "20261119-frago-pm-product-training-handbook"
            / "notebook.md"
        )
        handbook_path.parent.mkdir(parents=True, exist_ok=True)
        handbook_path.write_text("# 培训手册\n", encoding="utf-8")

        svc = EmployeeOntologyService()
        svc.hire(
            "frago-pm",
            title="产品负责人",
            agent_kernel="agy",
            description="统筹人机协同驾驶舱演进。",
        )
        svc.hire(
            "ui-designer",
            title="前端 UI 视觉主审",
            agent_kernel="agy",
            description="专注前端 UI/UX 视觉重构。",
        )

        pm_block = svc.build_business_context_block("frago-pm", auto_sync=False)
        assert "【Frago WebUI 唯一权威主原型与防孤例铁律】" in pm_block
        assert str(proto_path) in pm_block
        assert "改前留快照" in pm_block and "原地增量演进" in pm_block
        assert "严禁新建孤例 HTML" in pm_block
        assert "ui-designer" in pm_block and "一律拒接并告警退回" in pm_block
        assert str(handbook_path) in pm_block

        ui_block = svc.build_business_context_block("ui-designer", auto_sync=False)
        assert "【Frago WebUI 唯一权威主原型与防孤例铁律】" in ui_block
        assert str(proto_path) in ui_block
        assert "改前留快照" in ui_block and "原地增量演进" in ui_block
        assert "严禁新建孤例 HTML" in ui_block
        assert "视觉岗对上游反向禁改指令一律拒接" in ui_block
        assert "必须一律拒接并立即告警退回" in ui_block

    def test_clean_user_machine_without_canonical_prototype_has_zero_side_effects(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from frago.employee import EmployeeOntologyService

        emp_dir = tmp_path / "employees"
        monkeypatch.setenv("FRAGO_EMPLOYEES_DIR", str(emp_dir))
        monkeypatch.setenv("FRAGO_HOME", str(tmp_path))

        svc = EmployeeOntologyService()
        svc.hire(
            "frago-pm",
            title="产品负责人",
            agent_kernel="claude",
            data_slots=["~/.frago/data/frago-webui"],
        )
        svc.hire(
            "ui-designer",
            title="前端 UI 视觉主审",
            agent_kernel="claude",
            data_slots=["~/.frago/data/frago-webui"],
        )

        for post_id in ("frago-pm", "ui-designer"):
            block = svc.build_business_context_block(post_id, auto_sync=False)
            assert "【Frago WebUI 唯一权威主原型与防孤例铁律】" not in block
            assert "20260924-page-polish" not in block
            assert "/Users/frago/" not in block

    def test_unrelated_posts_not_polluted_when_canonical_exists(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from frago.employee import EmployeeOntologyService

        emp_dir = tmp_path / "employees"
        monkeypatch.setenv("FRAGO_EMPLOYEES_DIR", str(emp_dir))
        monkeypatch.setenv("FRAGO_HOME", str(tmp_path))

        proto_path = (
            tmp_path
            / "data"
            / "frago-webui"
            / "20260924-page-polish"
            / "prototype"
            / "index.html"
        )
        proto_path.parent.mkdir(parents=True, exist_ok=True)
        proto_path.write_text("<html><body>canonical</body></html>", encoding="utf-8")

        svc = EmployeeOntologyService()
        svc.hire(
            "personal-assistant",
            title="个人助理",
            agent_kernel="claude",
            knowledge_domains=["web-ui"],
        )
        svc.hire(
            "frago-developer",
            title="frago 研发",
            agent_kernel="agy",
            knowledge_domains=["frago-dev"],
        )

        for post_id in ("personal-assistant", "frago-developer"):
            block = svc.build_business_context_block(post_id, auto_sync=False)
            assert "【Frago WebUI 唯一权威主原型与防孤例铁律】" not in block
            assert "20260924-page-polish" not in block

    def test_guardrail_survives_latest_10_slot_and_ledger_truncation(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from frago.employee import EmployeeOntologyService
        from frago.employee.store import EmployeeLedger, save_ledger

        emp_dir = tmp_path / "employees"
        monkeypatch.setenv("FRAGO_EMPLOYEES_DIR", str(emp_dir))
        monkeypatch.setenv("FRAGO_HOME", str(tmp_path))

        webui_slot = tmp_path / "data" / "frago-webui"
        proto_path = webui_slot / "20260924-page-polish" / "prototype" / "index.html"
        proto_path.parent.mkdir(parents=True, exist_ok=True)
        proto_path.write_text("<html><body>canonical</body></html>", encoding="utf-8")

        # Create 12 newer dated directories so 20260924-page-polish is pushed past top-10 truncation
        for idx in range(1, 13):
            newer_dir = webui_slot / f"202611{idx + 10:02d}-newer-topic-{idx:02d}"
            newer_dir.mkdir(parents=True, exist_ok=True)
            (newer_dir / "notebook.md").write_text(f"# 较新专题 {idx}\n", encoding="utf-8")

        svc = EmployeeOntologyService()
        svc.hire(
            "frago-pm",
            title="产品负责人",
            agent_kernel="agy",
            data_slots=[str(webui_slot)],
        )
        svc.hire(
            "ui-designer",
            title="前端 UI 视觉主审",
            agent_kernel="agy",
            data_slots=[str(webui_slot)],
        )

        for post_id in ("frago-pm", "ui-designer"):
            save_ledger(
                EmployeeLedger(
                    member_post_id=post_id,
                    active_topics=[
                        {"title": f"议题-{i}", "status": "进行中", "latest_conclusion": f"结论-{i}"}
                        for i in range(40)
                    ],
                )
            )

        pm_block = svc.build_business_context_block("frago-pm", limit_per_slot=10, auto_sync=False)
        ui_block = svc.build_business_context_block("ui-designer", limit_per_slot=10, auto_sync=False)

        for block in (pm_block, ui_block):
            slot_section = block.split("【自动挂载的 ~/.frago/data 业务数据底账】", 1)[1].split(
                "【Frago WebUI 唯一权威主原型与防孤例铁律】", 1
            )[0]
            assert "共 13 项" in slot_section
            assert "20260924-page-polish" not in slot_section
            assert "【Frago WebUI 唯一权威主原型与防孤例铁律】" in block
            assert str(proto_path) in block
            assert "严禁新建孤例 HTML" in block

        assert "必须一律拒接并立即告警退回" in ui_block
        assert "一律拒接并告警退回" in pm_block


class TestDirectAnswerVsWorkerAndTerminalDelivery:
    """Verify C-1..C-8 & DEV-01..DEV-05 contracts across service, ledger, and hook prompt."""

    def test_build_business_context_block_direct_answer_and_terminal_delivery_rules(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from frago.employee import EmployeeOntologyService
        from frago.employee.store import EmployeeLedger, save_ledger

        emp_dir = tmp_path / "employees"
        monkeypatch.setenv("FRAGO_EMPLOYEES_DIR", str(emp_dir))
        monkeypatch.setenv("FRAGO_HOME", str(tmp_path))

        svc = EmployeeOntologyService()
        svc.hire(
            "general-specialist",
            title="通用业务专员",
            agent_kernel="claude",
            role_type="management",
            description="处理通用分析与业务协同。",
            knowledge_domains=["ops-notes"],
            recipes=["daily_summary"],
        )
        save_ledger(
            EmployeeLedger(
                member_post_id="general-specialist",
                intent_playbooks=[
                    {
                        "intent": "看现状 / 复盘 / 拆解当前情况",
                        "trigger_phrases": ["进展"],
                        "default_action": "上下文能答则直答，否则写清终态派 Worker。",
                    }
                ],
                claimed_resources={
                    "matched_sessions": [
                        {
                            "session_id": "sess-prev-001",
                            "title": "前序核查",
                            "latest_conclusion": "已完成初步排查",
                            "bound_to_post": True,
                        }
                    ]
                },
            )
        )

        block = svc.build_business_context_block(
            "general-specialist",
            auto_sync=False,
        )

        # C-1: 严禁出现「多份」数量灰区
        assert "多份" not in block

        # 管理职能新版统一简洁三条红线 + 水位与回投要点
        assert 'role_type="management"' in block
        assert "【职能定位：管理职能】" in block
        assert "原样透传，不改写专业细节" in block
        assert "尊重专业分工，不绕开同侪" in block
        assert "只验货打回，不下手改成品" in block
        assert "frago app ask" in block
        assert "定时/子任务禁发卡" in block
        assert "【本岗在管 Worker 会话池与在办任务台账" in block
        assert ">= 500k" in block
        assert "上下文可无猜直答则直答" in block
        assert "非我职责绝对不由我来处理" in block
        assert "直接动手，不要先反问再找" not in block

        # 执行职能首屏做减法：无旧管理铁律与 Worker 会话池
        svc.hire(
            "exec-specialist",
            title="执行专员",
            agent_kernel="claude",
            role_type="execution",
            description="亲自完成本领域调研与交付。",
            knowledge_domains=["ops-notes"],
            recipes=["daily_summary"],
        )
        exec_block = svc.build_business_context_block("exec-specialist", auto_sync=False)
        assert 'role_type="execution"' in exec_block
        assert "【职能定位：管理职能】" not in exec_block
        assert "领域主理人" not in exec_block
        assert "严禁充当具体执行者" not in exec_block
        assert "本岗在管 Worker 会话池" not in exec_block
        assert "专属 Worker 会话池" not in exec_block

        # 缺字段过渡态：中性提示，无冲突强铁律
        svc.hire(
            "legacy-specialist",
            title="历史专员",
            agent_kernel="claude",
            description="历史存量岗位。",
        )
        legacy_block = svc.build_business_context_block("legacy-specialist", auto_sync=False)
        assert 'role_type="unset"' in legacy_block
        assert "【职能定位：待确认" in legacy_block
        assert "严禁充当具体执行者" not in legacy_block

        # desktop-operator 分支仍保持独立范式优先
        svc.hire(
            "desktop-operator",
            title="桌面操作员",
            agent_kernel="agy",
            role_type="execution",
            description="操作 agent_os 虚拟桌面。",
        )
        desktop_block = svc.build_business_context_block("desktop-operator", auto_sync=False)
        assert "【桌面主操作员核心范式" in desktop_block
        assert "【职能定位：管理职能】" not in desktop_block

    def test_derive_intent_playbooks_direct_answer_terminal_and_neutrality(self) -> None:
        import json

        from frago.employee.ledger import _derive_intent_playbooks
        from frago.employee.store import EmployeePostRecord

        rec = EmployeePostRecord(
            member_post_id="office-clerk",
            title="办公专员",
            description="处理日常文档与配方调度。",
        )
        playbooks = _derive_intent_playbooks(
            rec,
            claimed_recipes=[{"name": "office_doc_archive", "description": "归档文档"}],
            claimed_slots=[{"path": "~/.frago/data/office-clerk"}],
            claimed_domains=[{"name": "office-rules"}],
        )
        by_intent = {pb["intent"]: pb for pb in playbooks}
        assert "看现状 / 复盘 / 拆解当前情况" in by_intent
        assert "调度本岗位配方与自动化工具" in by_intent
        assert "调取本岗位既有结论与领域准则" in by_intent

        status_action = by_intent["看现状 / 复盘 / 拆解当前情况"]["default_action"]
        assert "无猜地回答人类" in status_action
        assert "终态定义与回读核验步骤" in status_action

        recipe_action = by_intent["调度本岗位配方与自动化工具"]["default_action"]
        assert "终态定义与回读核验步骤" in recipe_action
        assert "不可逆外部副作用" in recipe_action

        domain_action = by_intent["调取本岗位既有结论与领域准则"]["default_action"]
        assert "当场直答" in domain_action
        assert "回读核验" in domain_action

        # recipe-builder 专属剧本同样含终态与回读核验
        rb_rec = EmployeePostRecord(
            member_post_id="recipe-builder",
            title="配方构建师",
            knowledge_domains=["frago-recipe-ops"],
        )
        rb_playbooks = _derive_intent_playbooks(
            rb_rec,
            claimed_recipes=[],
            claimed_slots=[],
            claimed_domains=[{"name": "frago-recipe-ops"}],
        )
        rb_authoring = next(
            pb for pb in rb_playbooks if "新建或迭代本机配方" in pb["intent"]
        )
        assert "终态定义及实际页面/运行态回读核验步骤" in rb_authoring["default_action"]

        all_text = json.dumps(playbooks + rb_playbooks, ensure_ascii=False)
        assert "多份" not in all_text
        for leaked in ("投研框架", "回测", "算信号"):
            assert leaked not in all_text

    def test_lightagent_hook_prompt_employee_direct_answer_and_terminal_rules(self) -> None:
        prompt_path = (
            Path(__file__).resolve().parents[3]
            / "src"
            / "frago"
            / "resources"
            / "hook"
            / "prompt.md"
        )
        text = prompt_path.read_text(encoding="utf-8")
        assert "多份" not in text

        emp_start = text.index("**员工岗位会话")
        emp_end = text.index("\n固定输出五段", emp_start)
        emp_section = text[emp_start:emp_end]
        assert 'role_type="execution"' in emp_section
        assert "严禁催派或建议调用 `frago agent`" in emp_section
        assert 'role_type="management"' in emp_section
        assert "原样透传" in emp_section
        assert "尊重专业分工" in emp_section
        assert "只验货打回" in emp_section
        assert "frago employee invoke" in emp_section
        assert "<500k" in emp_section
        assert "终态回读证据" in emp_section
        assert 'role_type="unset"' in emp_section
        assert "frago app ask single-choice" in emp_section
        assert "frago employee bind" in emp_section


def test_ut07_employee_ledger_prunes_synthetic_empty_agy_shell_and_preserves_normal_sessions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """UT-07：员工账本聚合自动跳过并清理历史遗留的合成 tmux://agy 空白外壳（如 296d9339 样本：
    step_count <= 1、零助手回复、处于 awaiting_input），同时保留正常多步会话不被误伤。
    """
    import json

    from frago.employee import EmployeeOntologyService, get_post
    from frago.employee.ledger import (
        load_ledger,
        resolve_employee_recent_sessions,
        sync_employee_ledger,
    )
    from frago.session import service as session_service_mod
    from frago.session.service import SessionOntologyService
    from frago.session.store import SessionOntologyStore

    monkeypatch.setenv("FRAGO_HOME", str(tmp_path))
    monkeypatch.setenv("FRAGO_EMPLOYEES_DIR", str(tmp_path / "employees"))
    monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(tmp_path / "agy_app"))

    store = SessionOntologyStore(
        tmp_path / "sessions" / "session-ontology-store.json",
        legacy_ledger_path=tmp_path / "agent-launches.json",
    )
    onto_svc = SessionOntologyService(store=store)
    monkeypatch.setattr(session_service_mod, "get_default_session_service", lambda: onto_svc)

    emp_svc = EmployeeOntologyService()
    emp_svc.hire("frago-developer", title="Frago 研发", agent_kernel="agy")

    dirty_sid = "296d9339-231d-4349-8457-c7f4b94c0521"
    normal_sid = "be7b91b2-bdf5-48c4-8681-262de3d3812c"

    # 1) 造一个 296d9339 形态的合成 tmux://agy 空白外壳（step_count=1, 仅 user_message, 无助手回复）
    dirty_dir = tmp_path / "sessions" / "agy" / dirty_sid
    dirty_dir.mkdir(parents=True, exist_ok=True)
    (dirty_dir / "metadata.json").write_text(
        json.dumps(
            {
                "id": dirty_sid,
                "driver": "agy",
                "agent_type": "agy",
                "employee_id": "frago-developer",
                "source_file": f"tmux://agy/{dirty_sid}",
                "step_count": 1,
                "status": "awaiting_input",
                "started_at": "2026-11-28T14:19:56",
                "last_activity": "2026-11-28T14:19:56",
            }
        ),
        encoding="utf-8",
    )
    (dirty_dir / "steps.jsonl").write_text(
        json.dumps({"type": "user_message", "role": "user", "content": "排查问题"}) + "\n",
        encoding="utf-8",
    )
    onto_svc.launch_agent_session(
        session_id=dirty_sid,
        agent_kernel="agy",
        origin="schedule",
        employee_id="frago-developer",
    )
    onto_svc.transition_state(dirty_sid, "awaiting_input", reason="needs_input")
    emp_svc.register_session("frago-developer", dirty_sid)

    # 2) 造一个正常多步会话（非空助手回复，step_count=2）
    normal_dir = tmp_path / "sessions" / "claude" / normal_sid
    normal_dir.mkdir(parents=True, exist_ok=True)
    (normal_dir / "metadata.json").write_text(
        json.dumps(
            {
                "id": normal_sid,
                "driver": "claude",
                "agent_type": "claude",
                "employee_id": "frago-developer",
                "source_file": f"tmux://claude/{normal_sid}",
                "step_count": 2,
                "status": "awaiting_input",
                "started_at": "2026-11-28T14:25:00",
                "last_activity": "2026-11-28T14:26:00",
            }
        ),
        encoding="utf-8",
    )
    (normal_dir / "steps.jsonl").write_text(
        "\n".join(
            [
                json.dumps({"type": "user_message", "role": "user", "content": "正常任务"}),
                json.dumps({"type": "assistant_message", "role": "assistant", "content": "请确认是否继续"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    onto_svc.launch_agent_session(
        session_id=normal_sid,
        agent_kernel="claude",
        origin="schedule",
        employee_id="frago-developer",
    )
    onto_svc.transition_state(normal_sid, "awaiting_input", reason="needs_input")
    emp_svc.register_session("frago-developer", normal_sid)

    # 验证 resolve_employee_recent_sessions 跳过脏外壳、保留正常会话
    rec = get_post("frago-developer")
    assert rec is not None
    recent = resolve_employee_recent_sessions(rec, limit=10)
    recent_ids = [item["session_id"] for item in recent]
    assert dirty_sid not in recent_ids
    assert normal_sid in recent_ids

    # 验证 sync_employee_ledger 排除脏外壳、从 active_session_ids 淘汰并收敛其本体状态为 error，且保留正常会话
    sync_employee_ledger("frago-developer", full_rescan=True)
    post_after = get_post("frago-developer")
    assert post_after is not None
    assert dirty_sid not in post_after.active_session_ids
    assert normal_sid in post_after.active_session_ids

    ledger = load_ledger("frago-developer")
    assert ledger is not None
    matched_ids = [
        str(m.get("session_id") or "")
        for m in (ledger.claimed_resources.get("matched_sessions") or [])
    ]
    topic_keys = [str(t.get("topic_key") or "") for t in (ledger.active_topics or [])]
    assert dirty_sid not in matched_ids
    assert normal_sid in matched_ids
    assert f"session:{dirty_sid}" not in topic_keys
    assert f"session:{normal_sid}" in topic_keys

    dirty_onto = onto_svc.get_session(dirty_sid)
    assert dirty_onto is not None
    assert dirty_onto.lifecycle_state == "error"
    normal_onto = onto_svc.get_session(normal_sid)
    assert normal_onto is not None
    assert normal_onto.lifecycle_state == "awaiting_input"



