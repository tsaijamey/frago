"""Phase 1 unit tests for Route A: execution-role depth=1 same-post clone (`frago employee clone`).

Covers:
1. Ontology schema (`frago.json`), `SessionOntologyRecord`, `session_origin` dual-ledger round-trip (`relation_kind="clone"`, `clone_depth=1`, `is_worker=False`, `employee_id` preserved, `origin != "worker"`).
2. Three anti-nesting hard gates (all exit code 3):
   - Gate 1: depth=1 clone recursion forbidden (env + ontology fallback) across `clone`, `agent`, `agent send`, `invoke`, `ask`.
   - Gate 2: management role forbidden from launching clones.
   - Gate 3: execution role forbidden from launching raw worker with upgraded `frago employee clone` guidance.
3. Child env sanitization (`FRAGO_AGENT_ROLE=employee_clone`, `FRAGO_CLONE_DEPTH=1`), streamlined `<frago-employee-clone>` context block (zero auto_sync), execution first-turn guidance.
4. Main ledger zero-pollution isolation (`sync_employee_ledger` skips clone ontology records and `<frago-employee-clone>` transcripts).
5. `frago employee clone` CLI end-to-end (`--prompt-file`, `--label`, `--cwd`, `--resume` ownership check, async receipt & `--wait` sync path).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """完全隔离宿主环境变量、员工目录、双账本与派发存储，避免污染本机状态。"""
    for env_key in (
        "FRAGO_AGENT_ROLE",
        "FRAGO_EMPLOYEE_ID",
        "FRAGO_EMPLOYEE_ROLE_TYPE",
        "FRAGO_CLONE_DEPTH",
        "FRAGO_SESSION_ORIGIN",
        "FRAGO_UNATTENDED",
        "FRAGO_ALLOW_INTERACTIVE_ASK",
        "FRAGO_ASYNC_DISPATCH_CHILD",
        "FRAGO_CALLBACK_SESSION_ID",
        "FRAGO_HOOK_PROMPT",
        "FRAGO_TEST_ALLOW_ROLE_TYPE_HOOK",
        "FRAGO_TEST_ALLOW_ROLE_TYPE_GUARD",
        "CLAUDE_CODE_SESSION_ID",
        "ANTIGRAVITY_CONVERSATION_ID",
        "CODEX_THREAD_ID",
        "OPENCODE_SESSION_ID",
        "FRAGO_SESSION_ID",
        "FRAGO_LAUNCH_HANDLE",
    ):
        monkeypatch.delenv(env_key, raising=False)

    monkeypatch.setenv("FRAGO_HOME", str(tmp_path))
    monkeypatch.setenv("FRAGO_EMPLOYEES_DIR", str(tmp_path / "employees"))
    monkeypatch.setenv(
        "FRAGO_SESSION_STORE_PATH",
        str(tmp_path / "workbench" / "session-ontology-store.json"),
    )
    monkeypatch.setenv(
        "FRAGO_LAUNCH_LEDGER_PATH",
        str(tmp_path / "workbench" / "agent-launches.json"),
    )
    from frago.session import session_origin
    from frago.session.store import SessionOntologyStore

    monkeypatch.setattr(
        session_origin,
        "LAUNCH_LEDGER",
        tmp_path / "workbench" / "agent-launches.json",
    )
    monkeypatch.setattr(
        session_origin,
        "PARENT_SCAN_CACHE",
        tmp_path / "workbench" / "agent-parent-scan.json",
    )
    store = SessionOntologyStore(
        store_path=tmp_path / "workbench" / "session-ontology-store.json",
        legacy_ledger_path=tmp_path / "workbench" / "agent-launches.json",
    )
    monkeypatch.setattr("frago.session.store.get_default_session_store", lambda: store)
    monkeypatch.setattr("frago.session.session_origin.get_default_session_store", lambda: store)
    session_origin.clear_cache()


def _hire_sample_posts() -> None:
    from frago.employee import EmployeeOntologyService

    svc = EmployeeOntologyService()
    svc.hire(
        "dev-exec",
        title="研发执行专员",
        agent_kernel="claude",
        role_type="execution",
        description="负责后端与本体研发任务。",
        work_scope="严守本体红线，按单执行并回读验证。",
        knowledge_domains=["frago-dev"],
        recipes=["frago_access_console"],
        data_slots=["~/.frago/data/frago-dev"],
    )
    svc.hire(
        "pm-mgr",
        title="产品管理负责人",
        agent_kernel="claude",
        role_type="management",
        description="负责产品统筹与方案把关。",
        work_scope="只路由分工与验货，不亲自下场改代码。",
    )


class TestOntologyAndDualLedger:
    """本体真源与双账本字段扩展。"""

    def test_frago_json_schema_integrity_and_clone_declaration(self) -> None:
        from frago.ontology import OntologyIntrospector

        introspector = OntologyIntrospector()
        assert introspector.validate_schema_integrity() == []

        session_cls = next(
            cls_def
            for grp in introspector.schema["domain_classes"].values()
            for cls_def in grp
            if cls_def.get("class_id") == "AgentSessionProcess"
        )
        assert "clone" in session_cls["allowed_relation_kinds"]
        assert session_cls["max_clone_depth"] == 1
        assert "clone_depth" in session_cls["audit_fields"]

    def test_session_ontology_record_clone_invariants_and_roundtrip(self) -> None:
        from frago.session.store import SessionOntologyRecord

        # 即使误传 origin="worker" 或 is_worker=True，clone 关系必须强制非 worker 且 depth>=1
        rec = SessionOntologyRecord(
            session_id="clone-sid-001",
            agent_kernel="claude",
            origin="worker",
            is_worker=True,
            parent_session_id="parent-sid-001",
            relation_kind="clone",
            clone_depth=0,
            employee_id="dev-exec",
            extra={"label": "APEXP-5143"},
        )
        assert rec.is_worker is False
        assert rec.origin == "terminal"
        assert rec.clone_depth == 1
        assert rec.employee_id == "dev-exec"
        assert rec.has_legacy_relation() is True

        legacy = rec.to_legacy_entry()
        assert legacy["kind"] == "clone"
        assert legacy["origin"] == "terminal"
        assert legacy["is_worker"] is False
        assert legacy["clone_depth"] == 1
        assert legacy["employee_id"] == "dev-exec"
        assert legacy["label"] == "APEXP-5143"

        rebuilt = SessionOntologyRecord.from_dict(legacy)
        assert rebuilt.relation_kind == "clone"
        assert rebuilt.is_worker is False
        assert rebuilt.origin == "terminal"
        assert rebuilt.clone_depth == 1
        assert rebuilt.employee_id == "dev-exec"
        assert rebuilt.extra.get("label") == "APEXP-5143"

    def test_record_relation_clone_dual_ledger_not_worker(self) -> None:
        from frago.session import session_origin
        from frago.session.store import get_default_session_store

        ok = session_origin.record_relation(
            kind="clone",
            child_session_id="clone-dual-001",
            parent_session_id="parent-dual-001",
            agent_type="claude",
            cwd="/tmp",
            prompt_head="APEXP-5143",
            employee_id="dev-exec",
            clone_depth=1,
            label="APEXP-5143",
        )
        assert ok is True

        stored = get_default_session_store().get("clone-dual-001")
        assert stored is not None
        assert stored.relation_kind == "clone"
        assert stored.is_worker is False
        assert stored.origin != "worker"
        assert stored.clone_depth == 1
        assert stored.employee_id == "dev-exec"
        assert stored.parent_session_id == "parent-dual-001"

        idx = session_origin.load_origin_index()
        assert idx.origin_of("clone-dual-001") != "worker"
        rel = idx.relation_of("clone-dual-001")
        assert rel is not None and rel.kind == "clone"
        assert idx.parent_of("clone-dual-001") == "parent-dual-001"


class TestThreeAntiNestingHardGates:
    """三道防套娃硬闸（全部退出码 3）。"""

    def test_gate1_clone_recursion_blocked_via_env_on_all_entrypoints(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from frago.cli.agent_command import agent as agent_command
        from frago.cli.employee_commands import employee_group

        _hire_sample_posts()
        monkeypatch.setenv("FRAGO_EMPLOYEE_ID", "dev-exec")
        monkeypatch.setenv("FRAGO_EMPLOYEE_ROLE_TYPE", "execution")
        monkeypatch.setenv("FRAGO_AGENT_ROLE", "employee_clone")
        monkeypatch.setenv("FRAGO_CLONE_DEPTH", "1")
        monkeypatch.setenv("FRAGO_SESSION_ID", "clone-child-sid-1")

        runner = CliRunner()

        # 1a. 禁再起分身
        r_clone = runner.invoke(employee_group, ["clone", "--json", "尝试递归再起分身"])
        assert r_clone.exit_code == 3
        p_clone = json.loads(r_clone.output)
        assert p_clone["error_code"] == "CLONE_RECURSION_FORBIDDEN"
        assert "1 层同岗分身" in p_clone["message"]

        # 1b. 禁派裸 Worker
        r_agent = runner.invoke(agent_command, ["--json", "尝试在分身内派裸 Worker"])
        assert r_agent.exit_code == 3
        p_agent = json.loads(r_agent.output)
        assert p_agent["error_code"] == "CLONE_RECURSION_FORBIDDEN"

        # 1c. 禁跨岗 invoke
        r_invoke = runner.invoke(employee_group, ["invoke", "--json", "pm-mgr", "尝试跨岗移交"])
        assert r_invoke.exit_code == 3
        p_invoke = json.loads(r_invoke.output)
        assert p_invoke["error_code"] == "CLONE_RECURSION_FORBIDDEN"

        # 1d. 禁跨岗 ask
        r_ask = runner.invoke(employee_group, ["ask", "--json", "pm-mgr", "尝试跨岗提问"])
        assert r_ask.exit_code == 3
        p_ask = json.loads(r_ask.output)
        assert p_ask["error_code"] == "CLONE_RECURSION_FORBIDDEN"

    def test_gate1_clone_recursion_blocked_via_ontology_fallback(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from frago.cli.employee_commands import employee_group
        from frago.session import session_origin

        _hire_sample_posts()
        # 故意不设 FRAGO_CLONE_DEPTH / FRAGO_AGENT_ROLE，仅通过本体库记录反查
        session_origin.record_relation(
            kind="clone",
            child_session_id="clone-onto-sid-9",
            parent_session_id="parent-exec-sid-9",
            agent_type="claude",
            cwd="/tmp",
            employee_id="dev-exec",
            clone_depth=1,
        )
        monkeypatch.setenv("FRAGO_EMPLOYEE_ID", "dev-exec")
        monkeypatch.setenv("FRAGO_SESSION_ID", "clone-onto-sid-9")

        runner = CliRunner()
        res = runner.invoke(
            employee_group,
            ["clone", "--callback-session", "clone-onto-sid-9", "尝试绕过环境变量再起分身"],
        )
        assert res.exit_code == 3
        assert "1 层同岗分身禁止再派发" in res.output

    def test_gate2_management_role_blocked_from_clone(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from frago.cli.employee_commands import employee_group

        _hire_sample_posts()
        monkeypatch.setenv("FRAGO_EMPLOYEE_ID", "pm-mgr")
        monkeypatch.setenv("FRAGO_EMPLOYEE_ROLE_TYPE", "management")
        monkeypatch.setenv("FRAGO_AGENT_ROLE", "employee")
        monkeypatch.setenv("FRAGO_SESSION_ID", "pm-mgr-session-1")

        runner = CliRunner()
        res = runner.invoke(employee_group, ["clone", "--json", "管理岗尝试起分身"])
        assert res.exit_code == 3
        payload = json.loads(res.output)
        assert payload["error_code"] == "MANAGEMENT_ROLE_CLONE_FORBIDDEN"
        assert "防止管理套娃" in payload["message"]
        assert "frago employee invoke" in payload["message"]
        assert "frago agent" in payload["message"]

    def test_gate3_execution_role_worker_blocked_with_upgraded_clone_guidance(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from frago.cli.agent_command import agent as agent_command

        _hire_sample_posts()
        monkeypatch.setenv("FRAGO_EMPLOYEE_ID", "dev-exec")
        monkeypatch.setenv("FRAGO_EMPLOYEE_ROLE_TYPE", "execution")
        monkeypatch.setenv("FRAGO_AGENT_ROLE", "employee")
        monkeypatch.setenv("FRAGO_SESSION_ID", "dev-exec-session-1")

        runner = CliRunner()
        res = runner.invoke(agent_command, ["--json", "执行岗尝试起裸 Worker"])
        assert res.exit_code == 3
        payload = json.loads(res.output)
        assert payload["error_code"] == "EXECUTION_ROLE_DISPATCH_FORBIDDEN"
        assert "【已拒绝：当前岗位为「执行职能」，禁止派发 Worker】" in payload["message"]
        assert "frago employee clone" in payload["message"]


class TestContextIsolationAndLedgerProtection:
    """环境清洗、精简分身语境、执行岗首屏引导与主账本零污染隔离。"""

    def test_sanitize_child_env_preserves_clone_identity(self) -> None:
        from frago.session.async_dispatch import sanitize_child_env

        _hire_sample_posts()
        env = sanitize_child_env(
            {"PATH": "/usr/bin", "FRAGO_SESSION_ID": "parent-sid"},
            target_session_id="clone-sid-88",
            target_employee_id="dev-exec",
            clone_depth=1,
        )
        assert env["FRAGO_SESSION_ID"] == "clone-sid-88"
        assert env["FRAGO_EMPLOYEE_ID"] == "dev-exec"
        assert env["FRAGO_AGENT_ROLE"] == "employee_clone"
        assert env["FRAGO_CLONE_DEPTH"] == "1"
        assert env["FRAGO_EMPLOYEE_ROLE_TYPE"] == "execution"
        assert env["FRAGO_ASYNC_DISPATCH_CHILD"] == "1"

    def test_build_clone_context_streamlined_and_no_auto_sync(self, tmp_path: Path) -> None:
        from frago.employee import EmployeeOntologyService, employee_ledger_path

        _hire_sample_posts()
        svc = EmployeeOntologyService()
        ledger_file = employee_ledger_path("dev-exec")
        if ledger_file.exists():
            ledger_file.unlink()
        assert not ledger_file.exists()

        block = svc.build_clone_context_block(
            "dev-exec",
            parent_session_id="parent-exec-001",
            label="APEXP-5143",
        )
        # 绝不触发主账本 auto_sync
        assert not ledger_file.exists()
        assert '<frago-employee-clone id="dev-exec" parent_session="parent-exec-001" depth="1" role_type="execution" label="APEXP-5143">' in block
        assert "</frago-employee-clone>" in block
        assert "frago-dev" in block
        assert "frago_access_console" in block
        assert "depth=1" in block
        # 裁剪项确认不存在
        assert "【职能定位：管理职能】" not in block
        assert "【本机同侪员工花名册与跨域协查协议】" not in block
        assert "【本岗位生命延续：近期会话脉络与按需续接】" not in block

        # 执行岗主会话首屏应含同岗分身并发引导
        main_block = svc.build_business_context_block("dev-exec", auto_sync=False)
        assert "frago employee clone" in main_block
        assert "同岗分身" in main_block

    def test_main_ledger_zero_pollution_from_clones(self, tmp_path: Path) -> None:
        from frago.employee import get_post, load_ledger, save_post, sync_employee_ledger
        from frago.session import session_origin

        _hire_sample_posts()
        rec = get_post("dev-exec")
        assert rec is not None
        parent_sid = "exec-parent-001"
        clone_sid = "exec-clone-001"
        rec.active_session_ids = [parent_sid]
        save_post(rec)

        # 写入父主会话目录
        p_dir = tmp_path / "sessions" / "claude" / parent_sid
        p_dir.mkdir(parents=True)
        (p_dir / "metadata.json").write_text(
            json.dumps({"session_id": parent_sid, "started_at": "2026-12-09T04:00:00Z"}),
            encoding="utf-8",
        )
        (p_dir / "raw.jsonl").write_text(
            json.dumps(
                {
                    "type": "user",
                    "message": {
                        "content": '<frago-employee id="dev-exec" title="研发执行专员" kernel="claude" role_type="execution">body</frago-employee>\n主会话任务'
                    },
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )

        # 写入同岗分身目录（带 <frago-employee-clone> 首句 + 本体记录 relation_kind="clone"）
        c_dir = tmp_path / "sessions" / "claude" / clone_sid
        c_dir.mkdir(parents=True)
        (c_dir / "metadata.json").write_text(
            json.dumps({"session_id": clone_sid, "started_at": "2026-12-09T04:05:00Z"}),
            encoding="utf-8",
        )
        (c_dir / "raw.jsonl").write_text(
            json.dumps(
                {
                    "type": "user",
                    "message": {
                        "content": '<frago-employee-clone id="dev-exec" parent_session="exec-parent-001" depth="1" role_type="execution">body</frago-employee-clone>\n分身子任务'
                    },
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        session_origin.record_relation(
            kind="clone",
            child_session_id=clone_sid,
            parent_session_id=parent_sid,
            agent_type="claude",
            cwd=str(tmp_path),
            employee_id="dev-exec",
            clone_depth=1,
            label="subtask-1",
        )

        sync_employee_ledger("dev-exec")
        ledger = load_ledger("dev-exec")
        assert ledger is not None
        matched_ids = {
            item["session_id"]
            for item in (ledger.claimed_resources.get("matched_sessions") or [])
            if isinstance(item, dict)
        }
        assert parent_sid in matched_ids
        assert clone_sid not in matched_ids


class TestEmployeeCloneEndToEnd:
    """`frago employee clone` 端到端异步派发、回传格式与 `--resume` 归属校验。"""

    def test_clone_async_dispatch_and_callback_format(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from frago.cli.employee_commands import employee_group
        from frago.session import async_dispatch
        from frago.session.store import get_default_session_store

        _hire_sample_posts()
        monkeypatch.setenv("FRAGO_EMPLOYEE_ID", "dev-exec")
        monkeypatch.setenv("FRAGO_EMPLOYEE_ROLE_TYPE", "execution")
        monkeypatch.setenv("FRAGO_AGENT_ROLE", "employee")
        monkeypatch.setenv("FRAGO_SESSION_ID", "parent-e2e-001")

        spawned_jobs: list[Path] = []
        monkeypatch.setattr(async_dispatch, "_async_spawner_override", spawned_jobs.append)
        monkeypatch.setattr(
            "frago.cli.employee_commands._employee_record_with_resolved_kernel",
            lambda rec, _agent: rec,
        )
        monkeypatch.setattr(
            "frago.init.profile_manager.resolve_harness_effective_model",
            lambda *_args, **_kwargs: None,
        )

        brief_file = tmp_path / "brief.md"
        brief_file.write_text("核查单据 APEXP-5143 并输出诊断结论。", encoding="utf-8")
        worktree_dir = tmp_path / "wt-a"
        worktree_dir.mkdir()

        runner = CliRunner()
        res = runner.invoke(
            employee_group,
            [
                "clone",
                "--label",
                "APEXP-5143",
                "--cwd",
                str(worktree_dir),
                "--prompt-file",
                str(brief_file),
                "--callback-session",
                "parent-e2e-001",
            ],
        )
        assert res.exit_code == 0, res.output
        assert "[dispatched]" in res.output
        assert "mode=employee_clone" in res.output
        assert "employee_id=dev-exec" in res.output
        assert "depth=1" in res.output
        assert len(spawned_jobs) == 1

        job = async_dispatch.load_dispatch_job(spawned_jobs[0])
        assert job is not None
        assert job.kind == "clone"
        assert job.mode == "clone"
        assert job.employee_id == "dev-exec"
        assert job.clone_depth == 1
        assert job.clone_label == "APEXP-5143"
        assert job.cwd == str(worktree_dir.resolve())
        assert '<frago-employee-clone id="dev-exec"' in job.prompt

        # 验证本体库记录
        onto_rec = get_default_session_store().get(job.target_session_id)
        assert onto_rec is not None
        assert onto_rec.relation_kind == "clone"
        assert onto_rec.is_worker is False
        assert onto_rec.origin != "worker"
        assert onto_rec.clone_depth == 1
        assert onto_rec.employee_id == "dev-exec"
        assert onto_rec.parent_session_id == "parent-e2e-001"

        # 验证回传报文格式
        job.exit_code = 0
        job.status = "completed"
        job.output = "APEXP-5143 诊断完毕，根因已定位。"
        cb_text = async_dispatch.format_callback_prompt(job)
        assert '<frago-async-callback kind="clone" mode="clone"' in cb_text
        assert "【同岗分身异步回传】" in cb_text
        assert f"frago employee clone --resume {job.target_session_id}" in cb_text

        # 验证 --resume 越权校验（非分身会话应返回退出码 3）
        res_bad_resume = runner.invoke(
            employee_group,
            [
                "clone",
                "--resume",
                "not-a-clone-session",
                "--callback-session",
                "parent-e2e-001",
                "尝试续跑非分身会话",
            ],
        )
        assert res_bad_resume.exit_code == 3
        assert "不是同岗分身" in res_bad_resume.output

        # 验证 --resume 合法分身会话放行
        res_ok_resume = runner.invoke(
            employee_group,
            [
                "clone",
                "--resume",
                job.target_session_id,
                "--callback-session",
                "parent-e2e-001",
                "补充核查日志",
            ],
        )
        assert res_ok_resume.exit_code == 0, res_ok_resume.output
        assert "mode=employee_clone_resume" in res_ok_resume.output


class TestPhase2bWorkbenchAlignment:
    """路线 A Phase 2b：工作台会话树岗位归属解析、员工筛选可见性与回传数据序列化断言。"""

    def test_workbench_rows_clone_attribution_and_employee_filter(self, tmp_path: Path) -> None:
        import asyncio
        import time

        from frago.employee import list_posts
        from frago.server.routes import workbench
        from frago.session import async_dispatch, record_reader, session_origin
        from frago.session.service import LiveRuntimeProbes, get_default_session_service
        from frago.session.store import SessionOntologyRecord

        _hire_sample_posts()
        now_ms = int(time.time() * 1000)
        parent_sid = "parent-wb-001"
        clone_sid = "clone-wb-001"
        worker_sid = "worker-wb-001"

        # 构造父会话、同岗分身（故意把 card.origin 置 worker 且 card.employee_id=None 验证兜底）、以及普通裸 Worker
        cards = [
            record_reader.SessionCard(
                session_id=parent_sid,
                family="claude-code",
                title="Lenovo 日常跟进",
                directory=str(tmp_path),
                created_at=now_ms - 60_000,
                last_active_at=now_ms - 5_000,
                last_reply_at=now_ms - 5_000,
                status="idle",
                origin="human",
                employee_id="dev-exec",
            ),
            record_reader.SessionCard(
                session_id=clone_sid,
                family="claude-code",
                title="APEXP-5143 · 账号指标核验",
                directory=str(tmp_path / "wt-5143"),
                created_at=now_ms - 30_000,
                last_active_at=now_ms - 2_000,
                last_reply_at=now_ms - 2_000,
                status="running",
                origin="worker",  # 模拟历史/未刷新缓存时的异常 origin，应被 clone 逻辑修正
                parent_session_id=parent_sid,
                relation=session_origin.SessionRelation(kind="clone", closed=False),
                employee_id=None,  # 验证沿父链与本体双重找回 employee_id
            ),
            record_reader.SessionCard(
                session_id=worker_sid,
                family="claude-code",
                title="通用后台杂活",
                directory=str(tmp_path),
                created_at=now_ms - 20_000,
                last_active_at=now_ms - 1_000,
                last_reply_at=now_ms - 1_000,
                status="done",
                origin="worker",
                parent_session_id=parent_sid,
                relation=session_origin.SessionRelation(kind="dispatch", closed=False),
                employee_id=None,
            ),
        ]

        onto_by_sid = {
            parent_sid: SessionOntologyRecord(
                session_id=parent_sid,
                agent_kernel="claude",
                cwd=str(tmp_path),
                employee_id="dev-exec",
            ),
            clone_sid: SessionOntologyRecord(
                session_id=clone_sid,
                agent_kernel="claude",
                cwd=str(tmp_path / "wt-5143"),
                parent_session_id=parent_sid,
                relation_kind="clone",
                clone_depth=1,
                employee_id="dev-exec",
                extra={"label": "APEXP-5143 · 账号指标核验"},
            ),
            worker_sid: SessionOntologyRecord(
                session_id=worker_sid,
                agent_kernel="claude",
                cwd=str(tmp_path),
                parent_session_id=parent_sid,
                relation_kind="dispatch",
                is_worker=True,
                origin="worker",
            ),
        }

        clone_job = async_dispatch.AsyncDispatchJob(
            job_id="disp-clone-2b-01",
            kind="clone",
            mode="clone",
            caller_session_id=parent_sid,
            caller_employee_id="dev-exec",
            caller_cwd=str(tmp_path),
            target_session_id=clone_sid,
            target_name="APEXP-5143",
            employee_id="dev-exec",
            agent="claude",
            cwd=str(tmp_path / "wt-5143"),
            prompt="核查 APEXP-5143",
            task_summary="核查单据 APEXP-5143 交互比 SQL",
            status="delivering",
            delivery_state="queued",
            exit_code=0,
            clone_depth=1,
            clone_label="APEXP-5143 · 账号指标核验",
            report_file=str(tmp_path / "report-5143.md"),
        )

        onto_svc = get_default_session_service()
        posts = list_posts()
        liveness = workbench._WorkbenchLiveness(set(), {}, lambda s: f"frago-agent-{s}")
        probes = LiveRuntimeProbes()

        # 1. 全量视角：clone 透出 relation_kind="clone"、clone_depth=1、clone_label、employee_id="dev-exec" 且 origin != "worker"
        all_rows, _ = asyncio.run(
            workbench._finalize_workbench_rows(
                cards=cards,
                open_names=set(),
                core_alive={},
                liveness=liveness,
                probes=probes,
                onto_svc=onto_svc,
                onto_by_sid=onto_by_sid,
                local_ops_ids=set(),
                employee_posts=posts,
                filter_employee_id=None,
                window_hours=None,
                include_ids=None,
                dispatch_jobs=[clone_job],
                custom_titles={},
            )
        )
        by_sid = {r["session_id"]: r for r in all_rows}
        assert by_sid[clone_sid]["employee_id"] == "dev-exec"
        assert by_sid[clone_sid]["origin"] != "worker"
        assert by_sid[clone_sid]["relation"]["kind"] == "clone"
        assert by_sid[clone_sid]["clone_depth"] == 1
        assert by_sid[clone_sid]["clone_label"] == "APEXP-5143 · 账号指标核验"
        assert by_sid[worker_sid]["employee_id"] is None

        # 验证父会话 callback_inbox 透出 kind="clone" 与扩展元数据
        cb_items = by_sid[parent_sid]["callback_inbox"]["items"]
        assert len(cb_items) == 1
        assert cb_items[0]["kind"] == "clone"
        assert cb_items[0]["clone_depth"] == 1
        assert cb_items[0]["clone_label"] == "APEXP-5143 · 账号指标核验"
        assert cb_items[0]["cwd"] == str(tmp_path / "wt-5143")
        assert cb_items[0]["report_file"] == str(tmp_path / "report-5143.md")

        # 2. 按员工筛选视角：父员工会话 + 同岗分身均可见，裸 Worker 不混入
        filtered_rows, _ = asyncio.run(
            workbench._finalize_workbench_rows(
                cards=cards,
                open_names=set(),
                core_alive={},
                liveness=liveness,
                probes=probes,
                onto_svc=onto_svc,
                onto_by_sid=onto_by_sid,
                local_ops_ids=set(),
                employee_posts=posts,
                filter_employee_id="dev-exec",
                window_hours=None,
                include_ids=None,
                dispatch_jobs=[clone_job],
                custom_titles={},
            )
        )
        filtered_sids = {r["session_id"] for r in filtered_rows}
        assert parent_sid in filtered_sids
        assert clone_sid in filtered_sids
        assert worker_sid not in filtered_sids

        # 3. 异步回传报文属性透出 clone_label / cwd / report_file
        clone_job.status = "completed"
        clone_job.output = "已完成诊断。"
        cb_prompt = async_dispatch.format_callback_prompt(clone_job)
        assert 'kind="clone"' in cb_prompt
        assert 'clone_depth="1"' in cb_prompt
        assert 'clone_label="APEXP-5143 · 账号指标核验"' in cb_prompt
        assert f'cwd="{tmp_path / "wt-5143"}"' in cb_prompt
        assert f'report_file="{tmp_path / "report-5143.md"}"' in cb_prompt

