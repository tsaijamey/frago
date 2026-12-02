"""Comprehensive unit tests for PM-RELEASE-20261202-EMPLOYEE-ROLE-TYPE-1.

Covers all 4 implementation scopes:
1. Ontology (+R `EmployeePostResource.role_type`), Gate 1/2/4 validation, legacy None compatibility, builtin defaults.
2. Execution-role technical rejection of `frago agent` (all 5 entrypoints + dual-track caller lookup) and peer invoke/ask pass-through.
3. First-turn business context 3-state split (`execution` / `management` / `None`), peer badges, LightAgent prompt, and `agent-drive-workers-nudge` env isolation.
4. Missing-field migration hook (`check-role-type --for-hook` 9 skip guards + trigger + `bind --role-type` lossless update + immediate enforcement) and `frago app ask` async-child guard.
"""

from __future__ import annotations

import json
import os
import subprocess
import uuid
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner


@pytest.fixture(autouse=True)
def _clean_host_session_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """剥离宿主运行环境的会话/角色变量，避免外层 Worker/AGY 环境污染隔离单测。"""
    for env_key in (
        "FRAGO_AGENT_ROLE",
        "FRAGO_EMPLOYEE_ID",
        "FRAGO_EMPLOYEE_ROLE_TYPE",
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


class TestRoleTypeOntologyAndStore:
    """Scope 1: 本体 schema、投影闸门、存储兼容性与内置员工初始值。"""

    def test_gate1_schema_integrity_and_allowed_role_types(self) -> None:
        from frago.ontology import OntologyIntrospector

        introspector = OntologyIntrospector()
        assert introspector.validate_schema_integrity() == []

        post_spec = next(
            cls_def
            for grp in introspector.schema["domain_classes"].values()
            for cls_def in grp
            if cls_def.get("class_id") == "EmployeePostResource"
        )
        assert post_spec["rigidity"] == "+R"
        assert post_spec["allowed_role_types"] == ["management", "execution"]

    def test_gate2_projector_validation_and_none_passthrough(self) -> None:
        from frago.ontology import ProjectionValidationError, project_employee_post_dict

        base = {
            "member_post_id": "test-post",
            "agent_kernel": "claude",
            "knowledge_domains": [],
            "recipes": [],
            "data_slots": [],
            "schedule_ids": [],
            "active_session_ids": [],
        }

        # 缺失与 None 均直接放行且绝不静默赋默认值
        proj_missing = project_employee_post_dict(dict(base))
        assert proj_missing.role_type is None

        proj_none = project_employee_post_dict({**base, "role_type": None})
        assert proj_none.role_type is None

        # 合法枚举（含大小写与空白归一化）
        proj_exec = project_employee_post_dict({**base, "role_type": " EXECUTION "})
        assert proj_exec.role_type == "execution"

        proj_mgmt = project_employee_post_dict({**base, "role_type": "management"})
        assert proj_mgmt.role_type == "management"

        # 非法值与非字符串一律抛出 ProjectionValidationError
        for bad in ("admin", "worker", "", "   ", 123, ["execution"]):
            with pytest.raises(ProjectionValidationError):
                project_employee_post_dict({**base, "role_type": bad})

    def test_gate4_record_from_dict_legacy_compat_and_invalid_values(self) -> None:
        from frago.employee.store import EMPLOYEE_POST_SCHEMA, EmployeePostRecord

        # Schema 声明存在
        rt_field = next(f for f in EMPLOYEE_POST_SCHEMA["fields"] if f["name"] == "role_type")
        assert rt_field["enum"] == ["management", "execution"]
        assert rt_field["default"] is None
        assert rt_field["rigidity"] == "+R"

        # 历史 JSON 缺字段 / None / 空串 均保持 None，绝不静默填默认，且绝不转成 "None"
        for raw in (
            {"member_post_id": "old-a", "title": "老岗A"},
            {"member_post_id": "old-b", "title": "老岗B", "role_type": None},
            {"member_post_id": "old-c", "title": "老岗C", "role_type": ""},
            {"member_post_id": "old-d", "title": "老岗D", "role_type": "   "},
        ):
            rec = EmployeePostRecord.from_dict(raw)
            assert rec.role_type is None
            assert rec.to_projection_dict()["role_type"] is None
            assert rec.to_dict()["role_type"] is None

        # 合法值归一化
        rec_exec = EmployeePostRecord.from_dict(
            {"member_post_id": "exec-a", "title": "执行岗", "role_type": " Execution "}
        )
        assert rec_exec.role_type == "execution"
        assert rec_exec.to_projection_dict()["role_type"] == "execution"

        # 非法字符串与非字符串均报错
        for bad in ("invalid", "owner", 123, True, ["execution"]):
            with pytest.raises(ValueError, match="Invalid role_type"):
                EmployeePostRecord.from_dict(
                    {"member_post_id": "bad-a", "title": "坏岗", "role_type": bad}
                )

    def test_service_preserves_role_type_on_partial_update_and_builtin_defaults(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from frago.employee import (
            EmployeeOntologyService,
            ensure_builtin_desktop_operator_employee,
            ensure_builtin_stock_employee,
            get_post,
        )

        monkeypatch.setenv("FRAGO_EMPLOYEES_DIR", str(tmp_path / "employees"))
        monkeypatch.setenv("FRAGO_HOME", str(tmp_path))

        # 内置员工均为 execution
        stock = ensure_builtin_stock_employee()
        desktop = ensure_builtin_desktop_operator_employee()
        assert stock.role_type == "execution"
        assert desktop.role_type == "execution"

        # 更新已有岗位其他栏位且未传 role_type 时，必须保留既有值
        svc = EmployeeOntologyService()
        rec, _ = svc.hire(
            "pm-post",
            title="产品经理",
            agent_kernel="claude",
            role_type="management",
            description="统筹产品方向",
        )
        assert rec.role_type == "management"

        updated, _ = svc.hire(
            "pm-post",
            title="产品负责人",
            agent_kernel="claude",
            description="统筹产品与验收",
        )
        assert updated.role_type == "management"
        assert updated.title == "产品负责人"

        bound, _ = svc.bind_territory("pm-post", knowledge_domains=["product-notes"])
        assert bound.role_type == "management"
        assert get_post("pm-post") is not None
        assert get_post("pm-post").role_type == "management"  # type: ignore[union-attr]


class TestExecutionRoleDispatchGuard:
    """Scope 2: 执行职能技术性否决 frago agent（5 处入口 + 双轨反查）与同侪协查放行。"""

    @staticmethod
    def _setup_posts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from frago.employee import EmployeeOntologyService, save_post

        monkeypatch.setenv("FRAGO_EMPLOYEES_DIR", str(tmp_path / "employees"))
        monkeypatch.setenv("FRAGO_HOME", str(tmp_path))

        svc = EmployeeOntologyService()
        exec_rec, _ = svc.hire(
            "frago-developer",
            title="frago Developer",
            agent_kernel="claude",
            role_type="execution",
            description="系统研发执行岗",
        )
        exec_rec.active_session_ids.append("sess-exec-bound-001")
        save_post(exec_rec)

        svc.hire(
            "frago-pm",
            title="frago 产品负责人",
            agent_kernel="claude",
            role_type="management",
            description="产品统筹管理岗",
        )
        svc.hire(
            "legacy-post",
            title="历史未配置岗",
            agent_kernel="claude",
            description="缺 role_type 的老员工",
        )

    def test_agent_cli_and_drive_subcommands_rejected_for_execution_role(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from frago.cli.agent_command import agent_run
        from frago.cli.drive_command import drive_send, drive_start

        self._setup_posts(tmp_path, monkeypatch)
        monkeypatch.setenv("FRAGO_EMPLOYEE_ID", "frago-developer")

        runner = CliRunner()

        # 1. frago agent "test" -> 退出码 3 + 放行单规范文案
        res_text = runner.invoke(agent_run, ["do some work"])
        assert res_text.exit_code == 3
        assert "【已拒绝：当前岗位为「执行职能」，禁止派发 Worker】" in res_text.output
        assert "frago-developer" in res_text.output
        assert "frago employee ask" in res_text.output
        assert "frago employee invoke" in res_text.output

        # 2. frago agent --json "test" -> 退出码 3 + 结构化 JSON
        res_json = runner.invoke(agent_run, ["--json", "do some work"])
        assert res_json.exit_code == 3
        payload = json.loads(res_json.output)
        assert payload["status"] == "error"
        assert payload["error_code"] == "EXECUTION_ROLE_DISPATCH_FORBIDDEN"
        assert payload["employee_id"] == "frago-developer"
        assert payload["role_type"] == "execution"
        assert "【已拒绝：当前岗位为「执行职能」，禁止派发 Worker】" in payload["message"]

        # 3. --resume 与 --wait 均拦截
        res_resume = runner.invoke(agent_run, ["--resume", "old-worker-sid", "continue work"])
        assert res_resume.exit_code == 3
        assert "禁止派发 Worker" in res_resume.output

        res_wait = runner.invoke(agent_run, ["--wait", "sync work"])
        assert res_wait.exit_code == 3
        assert "禁止派发 Worker" in res_wait.output

        # 4. frago agent start 与 frago agent send 均拦截
        res_start = runner.invoke(drive_start, ["claude"])
        assert res_start.exit_code == 3
        assert "禁止派发 Worker" in res_start.output

        res_send = runner.invoke(drive_send, ["worker-1", "next step"])
        assert res_send.exit_code == 3
        assert "禁止派发 Worker" in res_send.output

    def test_dual_track_lookup_blocks_even_when_employee_id_env_unset(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from frago.cli.agent_command import _run_worker_turn_sync, agent_run
        from frago.employee import ExecutionRoleDispatchForbiddenError
        from frago.session.async_dispatch import (
            dispatch_drive_send_async,
            dispatch_worker_turn_async,
        )

        self._setup_posts(tmp_path, monkeypatch)
        # 故意清空 FRAGO_EMPLOYEE_ID，仅保留绑定了执行岗的 FRAGO_SESSION_ID
        monkeypatch.delenv("FRAGO_EMPLOYEE_ID", raising=False)
        monkeypatch.setenv("FRAGO_SESSION_ID", "sess-exec-bound-001")

        runner = CliRunner()
        res = runner.invoke(agent_run, ["--json", "try bypass without env"])
        assert res.exit_code == 3
        data = json.loads(res.output)
        assert data["error_code"] == "EXECUTION_ROLE_DISPATCH_FORBIDDEN"
        assert data["employee_id"] == "frago-developer"

        # 底层同步与异步纵深兜底同样直接拦截
        with pytest.raises(ExecutionRoleDispatchForbiddenError) as exc_async:
            dispatch_worker_turn_async(
                mode="new",
                caller_session_id="sess-exec-bound-001",
                caller_cwd=str(tmp_path),
                target_session_id="worker-target-001",
                agent="claude",
                cwd=str(tmp_path),
                prompt="hello",
                task_summary="hello",
            )
        assert exc_async.value.employee_id == "frago-developer"

        with pytest.raises(ExecutionRoleDispatchForbiddenError):
            dispatch_drive_send_async(
                caller_session_id="sess-exec-bound-001",
                caller_cwd=str(tmp_path),
                target_session_id="worker-target-002",
                target_name="worker-target-002",
                agent="claude",
                cwd=str(tmp_path),
                prompt="hello",
            )

        with pytest.raises(ExecutionRoleDispatchForbiddenError):
            _run_worker_turn_sync(
                "hello",
                agent_type="claude",
                session_id=None,
                native_session_id=False,
                cwd=str(tmp_path),
                timeout=30,
            )

    def test_management_unset_non_employee_allowed_and_peer_invoke_isolated(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import frago.cli.employee_commands as emp_cli
        from frago.employee import check_execution_role_worker_dispatch_guard

        self._setup_posts(tmp_path, monkeypatch)

        # 管理职能放行
        monkeypatch.setenv("FRAGO_EMPLOYEE_ID", "frago-pm")
        check_execution_role_worker_dispatch_guard()

        # 缺字段过渡态放行
        monkeypatch.setenv("FRAGO_EMPLOYEE_ID", "legacy-post")
        check_execution_role_worker_dispatch_guard()

        # 非员工会话放行
        monkeypatch.delenv("FRAGO_EMPLOYEE_ID", raising=False)
        monkeypatch.delenv("FRAGO_SESSION_ID", raising=False)
        check_execution_role_worker_dispatch_guard()

        # 物理隔离：执行职能调用 frago employee ask / invoke 100% 放行
        monkeypatch.setenv("FRAGO_EMPLOYEE_ID", "frago-developer")
        monkeypatch.setattr(
            emp_cli,
            "_run_agent_turn_for_employee",
            lambda _k, _p, **_kw: ("peer-sid-001", "ok", "已收到同侪协查并完成评估。"),
        )
        runner = CliRunner()
        res_ask = runner.invoke(
            emp_cli.employee_group,
            ["ask", "frago-pm", "请确认此需求边界", "--json"],
        )
        assert res_ask.exit_code == 0, res_ask.output
        assert json.loads(res_ask.output)["status"] == "ok"

        res_invoke = runner.invoke(
            emp_cli.employee_group,
            ["invoke", "frago-pm", "请审核产品口径", "--wait", "--json"],
        )
        assert res_invoke.exit_code == 0, res_invoke.output
        assert json.loads(res_invoke.output)["status"] == "ok"

    def test_env_propagation_and_child_sanitization(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from frago.employee import employee_role_env_vars
        from frago.session.async_dispatch import sanitize_child_env
        from frago.session.self_id import SESSION_IDENTITY_ENV

        self._setup_posts(tmp_path, monkeypatch)

        assert "FRAGO_EMPLOYEE_ROLE_TYPE" in SESSION_IDENTITY_ENV
        assert employee_role_env_vars("frago-developer") == {
            "FRAGO_EMPLOYEE_ID": "frago-developer",
            "FRAGO_AGENT_ROLE": "employee",
            "FRAGO_EMPLOYEE_ROLE_TYPE": "execution",
        }
        assert employee_role_env_vars("frago-pm")["FRAGO_EMPLOYEE_ROLE_TYPE"] == "management"
        assert "FRAGO_EMPLOYEE_ROLE_TYPE" not in employee_role_env_vars("legacy-post")

        # 派 worker 子进程时剥离父会话 FRAGO_EMPLOYEE_ROLE_TYPE
        worker_env = sanitize_child_env(
            {"FRAGO_EMPLOYEE_ID": "frago-pm", "FRAGO_EMPLOYEE_ROLE_TYPE": "management"},
            target_session_id="w-001",
            target_employee_id=None,
        )
        assert "FRAGO_EMPLOYEE_ROLE_TYPE" not in worker_env
        assert "FRAGO_EMPLOYEE_ID" not in worker_env
        assert worker_env["FRAGO_ASYNC_DISPATCH_CHILD"] == "1"

        # 派同侪员工时注入目标员工的 FRAGO_EMPLOYEE_ROLE_TYPE
        peer_env = sanitize_child_env(
            {"FRAGO_EMPLOYEE_ID": "frago-pm", "FRAGO_EMPLOYEE_ROLE_TYPE": "management"},
            target_session_id="emp-dev-001",
            target_employee_id="frago-developer",
        )
        assert peer_env["FRAGO_EMPLOYEE_ID"] == "frago-developer"
        assert peer_env["FRAGO_EMPLOYEE_ROLE_TYPE"] == "execution"
        assert peer_env["FRAGO_ASYNC_DISPATCH_CHILD"] == "1"


class TestContextBlockAndNudgeIsolation:
    """Scope 3: 首屏三态分流、同侪标注、跳过 Worker 池查询与 agent-drive-workers-nudge 隔离。"""

    def test_three_state_context_split_and_peer_badges(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import frago.employee.ledger as emp_ledger
        from frago.employee import EmployeeOntologyService

        monkeypatch.setenv("FRAGO_EMPLOYEES_DIR", str(tmp_path / "employees"))
        monkeypatch.setenv("FRAGO_HOME", str(tmp_path))

        svc = EmployeeOntologyService()
        svc.hire(
            "dev-exec",
            title="研发执行岗",
            agent_kernel="claude",
            role_type="execution",
            description="亲自编码与验证",
            knowledge_domains=["frago-dev"],
            recipes=["dev_check"],
        )
        svc.hire(
            "pm-mgmt",
            title="产品管理岗",
            agent_kernel="claude",
            role_type="management",
            description="统筹产品需求与验收",
            knowledge_domains=["product-rules"],
            recipes=["pm_brief"],
        )
        svc.hire(
            "old-unset",
            title="历史过渡岗",
            agent_kernel="claude",
            description="尚未设置职能",
            knowledge_domains=["legacy-kb"],
        )

        # 验证执行岗会跳过 resolve_employee_worker_sessions 查询
        worker_queries: list[str] = []
        orig_resolve_workers = emp_ledger.resolve_employee_worker_sessions

        def spy_resolve_workers(rec: Any, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
            worker_queries.append(rec.member_post_id)
            return orig_resolve_workers(rec, *args, **kwargs)

        monkeypatch.setattr(emp_ledger, "resolve_employee_worker_sessions", spy_resolve_workers)

        exec_block = svc.build_business_context_block("dev-exec", auto_sync=False)
        mgmt_block = svc.build_business_context_block("pm-mgmt", auto_sync=False)
        unset_block = svc.build_business_context_block("old-unset", auto_sync=False)

        assert "dev-exec" not in worker_queries
        assert "pm-mgmt" in worker_queries

        # 执行岗首屏做减法，字符数明显少于管理岗
        assert len(exec_block) < len(mgmt_block)
        assert 'role_type="execution"' in exec_block
        assert "领域主理人" not in exec_block
        assert "严禁充当具体执行者" not in exec_block
        assert "本岗在管 Worker 会话池" not in exec_block
        assert "专属 Worker 会话池" not in exec_block
        assert "交 Worker 执行" not in exec_block
        assert "在当前会话直接执行 `frago <domain> find`" in exec_block
        assert "在当前会话直接执行 `frago recipe info <name>`" in exec_block

        # 管理岗含三条红线 + 同侪 [执行] 标注 + 未配置同侪不标
        assert 'role_type="management"' in mgmt_block
        assert "【职能定位：管理职能】" in mgmt_block
        assert "原样透传，不改写专业细节" in mgmt_block
        assert "尊重专业分工，不绕开同侪" in mgmt_block
        assert "只验货打回，不下手改成品" in mgmt_block
        assert "`dev-exec`（研发执行岗） [执行]" in mgmt_block
        assert "`old-unset`（历史过渡岗）：" in mgmt_block
        assert "`pm-mgmt`（产品管理岗） [管理]" in exec_block

        # 缺字段过渡态为中性提示
        assert 'role_type="unset"' in unset_block
        assert "【职能定位：待确认" in unset_block
        assert "严禁充当具体执行者" not in unset_block
        assert "【职能定位：管理职能】" not in unset_block

    def test_nudge_rule_env_isolation_via_frago_core(self, tmp_path: Path) -> None:
        """用临时 hook-rules.json 通过真实 frago-core 验证 FRAGO_EMPLOYEE_ROLE_TYPE=execution 不命中催派规则。"""
        from frago.init.hook_binary import get_bundled_binary_path

        binary = get_bundled_binary_path()
        if not binary.exists():
            pytest.skip(f"bundled frago-core binary not found: {binary}")

        home_dir = tmp_path / "home"
        frago_dir = home_dir / ".frago"
        (frago_dir / "hook").mkdir(parents=True, exist_ok=True)
        (frago_dir / "hook" / "builtin-rules.json").write_text(
            json.dumps({"version": 1, "rules": []}), encoding="utf-8"
        )
        # 放行单推荐隔离写法：同时排除 worker 与 execution 职能员工
        isolated_rule = {
            "version": 1,
            "rules": [
                {
                    "id": "agent-drive-workers-nudge",
                    "event": "UserPromptSubmit",
                    "match": {
                        "type": "all_of",
                        "clauses": [
                            {"type": "env_ne", "name": "FRAGO_AGENT_ROLE", "value": "worker"},
                            {
                                "type": "env_ne",
                                "name": "FRAGO_EMPLOYEE_ROLE_TYPE",
                                "value": "execution",
                            },
                        ],
                    },
                    "action": {
                        "type": "inject_literal",
                        "text": "[主控提醒] 优先派 worker",
                    },
                    "dedup_scope": "always",
                    "priority": 55,
                    "source": "userdir",
                }
            ],
        }
        (frago_dir / "hook-rules.json").write_text(
            json.dumps(isolated_rule, ensure_ascii=False, indent=2), encoding="utf-8"
        )

        def _run_match(extra_env: dict[str, str]) -> list[str]:
            env = os.environ.copy()
            env["HOME"] = str(home_dir)
            env["TMPDIR"] = str(tmp_path)
            for k in (
                "FRAGO_AGENT_ROLE",
                "FRAGO_EMPLOYEE_ID",
                "FRAGO_EMPLOYEE_ROLE_TYPE",
                "FRAGO_PA",
                "FRAGO_CONV_KEY",
            ):
                env.pop(k, None)
            env.update(extra_env)
            payload = json.dumps(
                {
                    "session_id": f"nudge-test-{uuid.uuid4().hex}",
                    "hook_event_name": "UserPromptSubmit",
                    "prompt": "帮我排查个问题",
                },
                ensure_ascii=False,
            )
            proc = subprocess.run(
                [str(binary), "--match-only"],
                input=payload + "\n",
                capture_output=True,
                text=True,
                encoding="utf-8",
                env=env,
                timeout=15,
                check=True,
            )
            parsed = json.loads(proc.stdout.strip())
            if isinstance(parsed, dict):
                return list(parsed.get("matched_rules", []))
            return list(parsed)

        # 执行职能 -> 绝不命中
        assert "agent-drive-workers-nudge" not in _run_match(
            {"FRAGO_AGENT_ROLE": "employee", "FRAGO_EMPLOYEE_ROLE_TYPE": "execution"}
        )
        # Worker -> 绝不命中
        assert "agent-drive-workers-nudge" not in _run_match({"FRAGO_AGENT_ROLE": "worker"})
        # 管理职能 -> 正常命中
        assert "agent-drive-workers-nudge" in _run_match(
            {"FRAGO_AGENT_ROLE": "employee", "FRAGO_EMPLOYEE_ROLE_TYPE": "management"}
        )
        # 普通主会话 -> 正常命中
        assert "agent-drive-workers-nudge" in _run_match({})


class TestMissingRoleTypeMigrationAndAskGuard:
    """Scope 4: 缺字段自更新迁移闭环（9 类跳过条件 + 正常触发 + bind 无损落盘 + 异步协查硬闸）。"""

    def test_builtin_rules_contains_role_type_migration_hook(self) -> None:
        rules_path = (
            Path(__file__).resolve().parents[3]
            / "src"
            / "frago"
            / "resources"
            / "hook"
            / "builtin-rules.json"
        )
        data = json.loads(rules_path.read_text(encoding="utf-8"))
        matches = [
            r
            for r in data.get("rules", [])
            if r.get("id") == "builtin-prompt-employee-role-type-migration"
        ]
        assert len(matches) == 1
        rule = matches[0]
        assert rule["event"] == "UserPromptSubmit"
        assert rule["action"] == {
            "type": "run_command_and_inject_stdout",
            "command": ["employee", "check-role-type", "--for-hook"],
            "execute_on_user_prompt": True,
        }

    def test_check_role_type_hook_trigger_all_nine_skip_conditions_and_closure(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from frago.cli.agent_command import agent_run
        from frago.cli.employee_commands import employee_group
        from frago.employee import EmployeeOntologyService, get_post, save_post

        monkeypatch.setenv("FRAGO_EMPLOYEES_DIR", str(tmp_path / "employees"))
        monkeypatch.setenv("FRAGO_HOME", str(tmp_path))

        svc = EmployeeOntologyService()
        rec, _ = svc.hire(
            "legacy-dev",
            title="老研发岗",
            agent_kernel="claude",
            description="历史研发岗位",
            work_scope="负责后端模块与单测",
            cwd=str(tmp_path),
            knowledge_domains=["dev-kb"],
            recipes=["dev-recipe"],
            data_slots=[str(tmp_path / "data" / "dev")],
            schedule_ids=["sched-1"],
            allowed_commands=["frago.todo.list"],
            skills=["git-push"],
            color="violet",
        )
        rec.active_session_ids.append("sess-legacy-001")
        save_post(rec)
        before_snapshot = get_post("legacy-dev").to_dict()  # type: ignore[union-attr]
        assert before_snapshot["role_type"] is None

        runner = CliRunner()

        # 跳过条件 9：PYTEST_CURRENT_TEST 下未开显式开关默认静默
        monkeypatch.setenv("FRAGO_EMPLOYEE_ID", "legacy-dev")
        monkeypatch.delenv("FRAGO_TEST_ALLOW_ROLE_TYPE_HOOK", raising=False)
        res_pytest_skip = runner.invoke(
            employee_group,
            ["check-role-type", "--for-hook"],
            input=json.dumps({"prompt": "帮我看看代码"}),
        )
        assert res_pytest_skip.exit_code == 0
        assert res_pytest_skip.output == ""

        # 开启测试放行开关后，人类直连交互式缺字段员工 -> 正常触发完整迁移指引
        monkeypatch.setenv("FRAGO_TEST_ALLOW_ROLE_TYPE_HOOK", "1")
        res_hit = runner.invoke(
            employee_group,
            ["check-role-type", "--for-hook"],
            input=json.dumps({"prompt": "帮我看看代码"}),
        )
        assert res_hit.exit_code == 0
        assert "【岗位初始化提醒：缺少职能类型】" in res_hit.output
        assert "frago app ask single-choice" in res_hit.output
        assert "--recommended A" in res_hit.output
        assert "A|执行职能|" in res_hit.output
        assert "B|管理职能|" in res_hit.output
        assert "frago employee bind legacy-dev --role-type" in res_hit.output
        assert "不要再弹卡片" in res_hit.output

        # 清空 FRAGO_EMPLOYEE_ID，通过 stdin JSON session_id 双轨反查同样正常触发
        monkeypatch.delenv("FRAGO_EMPLOYEE_ID", raising=False)
        res_dual = runner.invoke(
            employee_group,
            ["check-role-type", "--for-hook"],
            input=json.dumps({"session_id": "sess-legacy-001", "prompt": "帮我查一下"}),
        )
        assert res_dual.exit_code == 0
        assert "【岗位初始化提醒：缺少职能类型】" in res_dual.output

        # 容错非 JSON stdin 不报错
        monkeypatch.setenv("FRAGO_EMPLOYEE_ID", "legacy-dev")
        res_non_json = runner.invoke(
            employee_group,
            ["check-role-type", "--for-hook"],
            input="not-json-at-all",
        )
        assert res_non_json.exit_code == 0
        assert "【岗位初始化提醒：缺少职能类型】" in res_non_json.output

        # 跳过条件 1：非员工会话
        monkeypatch.delenv("FRAGO_EMPLOYEE_ID", raising=False)
        monkeypatch.delenv("FRAGO_SESSION_ID", raising=False)
        res_non_emp = runner.invoke(
            employee_group,
            ["check-role-type", "--for-hook"],
            input=json.dumps({"session_id": "non-employee-sid", "prompt": "普通会话"}),
        )
        assert res_non_emp.exit_code == 0 and res_non_emp.output == ""

        # 恢复员工身份，逐条核验跳过条件 3~8
        monkeypatch.setenv("FRAGO_EMPLOYEE_ID", "legacy-dev")

        # 跳过条件 3：定时任务 schedule（无 FRAGO_ALLOW_INTERACTIVE_ASK=1）
        monkeypatch.setenv("FRAGO_SESSION_ORIGIN", "schedule")
        assert runner.invoke(employee_group, ["check-role-type", "--for-hook"], input="{}").output == ""
        monkeypatch.delenv("FRAGO_SESSION_ORIGIN")

        # 跳过条件 4：无人值守 FRAGO_UNATTENDED=1
        monkeypatch.setenv("FRAGO_UNATTENDED", "1")
        assert runner.invoke(employee_group, ["check-role-type", "--for-hook"], input="{}").output == ""
        monkeypatch.delenv("FRAGO_UNATTENDED")

        # 跳过条件 5：后台 Worker
        monkeypatch.setenv("FRAGO_AGENT_ROLE", "worker")
        assert runner.invoke(employee_group, ["check-role-type", "--for-hook"], input="{}").output == ""
        monkeypatch.delenv("FRAGO_AGENT_ROLE")

        # 跳过条件 6：异步同侪协查子会话
        monkeypatch.setenv("FRAGO_ASYNC_DISPATCH_CHILD", "1")
        assert runner.invoke(employee_group, ["check-role-type", "--for-hook"], input="{}").output == ""
        monkeypatch.delenv("FRAGO_ASYNC_DISPATCH_CHILD")

        # 跳过条件 7：同步同侪协查请求前缀
        res_sync_peer = runner.invoke(
            employee_group,
            ["check-role-type", "--for-hook"],
            input=json.dumps({"prompt": "【跨域同侪协查请求 | 发起方：frago-pm】请帮我核查"}),
        )
        assert res_sync_peer.exit_code == 0 and res_sync_peer.output == ""

        # 跳过条件 8：【answer】 回传轮次（含前导空白）
        res_answer = runner.invoke(
            employee_group,
            ["check-role-type", "--for-hook"],
            input=json.dumps({"prompt": "  \n【answer】A · 执行职能 —— 本岗位亲自完成"}),
        )
        assert res_answer.exit_code == 0 and res_answer.output == ""

        # 自更新落盘：frago employee bind legacy-dev --role-type execution
        res_bind = runner.invoke(
            employee_group,
            ["bind", "legacy-dev", "--role-type", "execution"],
        )
        assert res_bind.exit_code == 0, res_bind.output
        assert "已生效职能准则" in res_bind.output
        assert "执行职能（execution）" in res_bind.output

        # 局部落盘前后对比：除 role_type 与 updated_at 外，全部原有字段零丢失
        after_snapshot = get_post("legacy-dev").to_dict()  # type: ignore[union-attr]
        assert after_snapshot["role_type"] == "execution"
        for field_name in (
            "member_post_id",
            "title",
            "agent_kernel",
            "kernel_mode",
            "description",
            "work_scope",
            "cwd",
            "knowledge_domains",
            "recipes",
            "data_slots",
            "schedule_ids",
            "active_session_ids",
            "allowed_commands",
            "skills",
            "color",
            "avatar",
            "created_at",
        ):
            assert after_snapshot[field_name] == before_snapshot[field_name], field_name

        # 跳过条件 2：落盘后下一轮 Hook 自动静默零输出
        res_after = runner.invoke(
            employee_group,
            ["check-role-type", "--for-hook"],
            input=json.dumps({"prompt": "现在继续处理原业务请求"}),
        )
        assert res_after.exit_code == 0 and res_after.output == ""

        # 落盘后同一会话立即调用 frago agent -> 实时读盘即刻生效拦截（exit_code=3）
        res_agent = runner.invoke(agent_run, ["now try spawning worker"])
        assert res_agent.exit_code == 3
        assert "【已拒绝：当前岗位为「执行职能」，禁止派发 Worker】" in res_agent.output

    def test_ask_guard_blocks_async_dispatch_child(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from frago.cli.agent_friendly import BusinessError
        from frago.cli.ask_commands import _check_unattended_ask_guard, ask_group

        for key in (
            "FRAGO_ALLOW_INTERACTIVE_ASK",
            "FRAGO_SESSION_ORIGIN",
            "FRAGO_UNATTENDED",
            "FRAGO_AGENT_ROLE",
            "FRAGO_ASYNC_DISPATCH_CHILD",
        ):
            monkeypatch.delenv(key, raising=False)

        # 未设拦截变量时放行
        _check_unattended_ask_guard()

        # 设置 FRAGO_ASYNC_DISPATCH_CHILD=1 时物理阻断
        monkeypatch.setenv("FRAGO_ASYNC_DISPATCH_CHILD", "1")
        with pytest.raises(BusinessError) as exc_info:
            _check_unattended_ask_guard()
        assert "FRAGO_ASYNC_DISPATCH_CHILD=1" in str(exc_info.value)

        runner = CliRunner()
        res = runner.invoke(
            ask_group,
            [
                "single-choice",
                "-q",
                "请选择",
                "-o",
                "A|选项A|效果A",
                "-o",
                "B|选项B|效果B",
            ],
        )
        assert res.exit_code != 0
        assert "FRAGO_ASYNC_DISPATCH_CHILD=1" in res.output

        # FRAGO_ALLOW_INTERACTIVE_ASK=1 时显式放行
        monkeypatch.setenv("FRAGO_ALLOW_INTERACTIVE_ASK", "1")
        _check_unattended_ask_guard()
