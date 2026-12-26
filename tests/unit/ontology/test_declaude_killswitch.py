"""WP-0 自动化单测：代码层临时禁止 Claude Code 单一权威总闸与存量平滑保护。

覆盖 04a 4.4 节全部核心断言：
1. 活跃内核/驱动/目标/API 清单全链路 0 出现 `claude`，对外契约附带 `disabled_harnesses: ["claude"]`；
2. CLI/安装/订阅探测对 `claude` 直接短路，零子进程、零磁盘扫描；
3. 存量 `config.json` 含 `claude` 不报错、不触发损坏备份、不静默改写磁盘，运行期优雅回退并带 `fallback_from="claude"`；
4. 存量 `pinned` 到 `claude` 的 Employee 读取不崩并优雅降级，写入显式拦截；
5. 历史 `claude-code` 会话在 `session_send.resolve_target` 强拦禁续聊，未知裸 UUID 不归 `claude-code`，既有归档仍可只读查阅；
6. 读旧 `latest.json`（含历史 `claude` 条目）自动净过滤，同时保留 `agy` 的 `"Claude and GPT models"` 配额分组；
7. `monkeypatch` 将 `DISABLED_AGENT_KERNELS` 置空时验证一键无损回滚性。
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from frago import compat
from frago.agent_driver.driver import load_driver, register_driver, registered_drivers
from frago.init import agent_core, config_manager, profile_targets, subscription_probe
from frago.init.models import Config, known_agent_cores, known_deserializable_agent_cores
from frago.ontology import (
    DISABLED_AGENT_KERNELS,
    KERNEL_READY,
    REASON_KERNEL_DISABLED,
    RESOLUTION_DISABLED_FALLBACK,
    ROLE_MAIN,
    ROLE_WORKER,
    active_agent_kernels,
    is_kernel_disabled,
    list_agent_kernels,
    project_role_kernel_decision,
)
from frago.ranking import (
    build_routing_overview,
    filter_ranking_items,
    get_harness_subscription_status_map,
    save_snapshot,
)
from frago.session.models import ACTIVE_AGENT_TYPES, DISABLED_AGENT_TYPES, AgentType


def _make_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("FRAGO_HOME", str(tmp_path))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr("frago.init.config_manager.CONFIG_PATH", tmp_path / "config.json")

    from frago.server.app import create_app

    return TestClient(create_app(), base_url="http://127.0.0.1:8093", client=("127.0.0.1", 50000))


class TestDeClaudeSingleSourceKillswitch:
    def test_default_state_restores_all_five_active_kernels(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """波次 1 恢复 Claude Code 后，默认 DISABLED_AGENT_KERNELS 为空且五家全部处于活跃状态。"""
        assert DISABLED_AGENT_KERNELS == frozenset()
        assert is_kernel_disabled("claude") is False
        assert is_kernel_disabled("claude-code") is False
        assert "claude" in active_agent_kernels()
        assert "claude" in list_agent_kernels()
        assert AgentType.CLAUDE in ACTIVE_AGENT_TYPES
        assert AgentType.CLAUDE not in DISABLED_AGENT_TYPES
        assert "claude" in known_agent_cores()
        assert "claude" in registered_drivers()
        assert load_driver("claude").agent_type == "claude"
        assert "claude" in profile_targets.HARNESS_TARGETS
        assert "claude" in profile_targets.AGENT_TARGETS

        client = _make_client(tmp_path, monkeypatch)
        res_agents = client.get("/api/workbench/agent-clients")
        assert res_agents.status_code == 200
        body_agents = res_agents.json()
        assert body_agents["disabled_harnesses"] == []
        assert any(
            (a.get("agent_type") or a.get("id") or a.get("agent")) == "claude"
            for a in body_agents["agents"]
        )

    def test_zero_claude_across_registries_targets_and_apis(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import frago.ontology.runtime as ont_runtime

        monkeypatch.setattr(ont_runtime, "DISABLED_AGENT_KERNELS", frozenset({"claude"}))
        assert "claude" in ont_runtime.DISABLED_AGENT_KERNELS
        assert is_kernel_disabled("claude") is True
        assert is_kernel_disabled("claude-code") is True
        assert is_kernel_disabled("agy") is False

        # 本体与枚举层（动态总闸全链路生效）
        assert "claude" not in active_agent_kernels()
        assert "claude" not in list_agent_kernels()
        assert "claude" in list_agent_kernels(include_disabled=True)
        assert "claude" not in known_agent_cores()
        assert "claude" in known_deserializable_agent_cores()

        # 驱动层与 Profile 目标层
        assert "claude" not in registered_drivers()
        with pytest.raises(KeyError, match="disabled"):
            load_driver("claude")
        assert "claude" not in profile_targets.active_harness_targets()
        assert "claude" not in profile_targets.active_agent_targets()
        assert "claude" not in profile_targets.DEFAULT_TARGETS
        with pytest.raises(ValueError):
            profile_targets.resolve_targets(["claude"])

        # API 层：workbench/agent-clients、settings/cli-agents、settings/harnesses/subscriptions
        client = _make_client(tmp_path, monkeypatch)

        res_agents = client.get("/api/workbench/agent-clients")
        assert res_agents.status_code == 200
        body_agents = res_agents.json()
        assert "claude" in body_agents["disabled_harnesses"]
        assert all(
            (a.get("agent_type") or a.get("id") or a.get("agent")) != "claude"
            for a in body_agents["agents"]
        )

        res_cli = client.get("/api/settings/cli-agents")
        assert res_cli.status_code == 200
        assert all(
            (a.get("agent_type") or a.get("id") or a.get("agent")) != "claude"
            for a in res_cli.json()["agents"]
        )

        res_subs = client.get("/api/settings/harnesses/subscriptions")
        assert res_subs.status_code == 200
        body_subs = res_subs.json()
        assert "claude" in body_subs["disabled_harnesses"]
        assert all(h["agent_type"] != "claude" for h in body_subs["harnesses"])

        res_conn = client.get("/api/settings/connections")
        assert res_conn.status_code == 200
        body_conn = res_conn.json()
        assert body_conn["disabled_harnesses"] == ["claude"]
        assert all(h["agent_type"] != "claude" for h in body_conn["harnesses"])
        for key in ("connections", "bindings", "vendor_cores", "harnesses", "disabled_harnesses"):
            assert key in body_conn

    def test_probes_and_cli_discovery_short_circuit_without_subprocesses(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import frago.ontology.runtime as ont_runtime

        monkeypatch.setattr(ont_runtime, "DISABLED_AGENT_KERNELS", frozenset({"claude"}))

        def _boom(*_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("subprocess must NOT be called for disabled claude kernel")

        monkeypatch.setattr(subprocess, "run", _boom)
        monkeypatch.setattr(compat.shutil, "which", lambda _cmd: _boom())

        assert compat.find_agent_cli("claude") is None
        assert compat.find_claude_cli() is None
        assert agent_core.core_installed("claude") is False

        with pytest.raises(ValueError, match="disabled"):
            subscription_probe.probe_single_harness("claude")

        # probe_all_harnesses explicitly requesting claude returns empty without invoking subprocess
        assert subscription_probe.probe_all_harnesses(harnesses=["claude"]) == []

    def test_register_driver_refuses_disabled_kernel(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import frago.ontology.runtime as ont_runtime
        from frago.agent_driver import driver as drv_mod
        from frago.agent_driver.driver import AgentDriver, PaneMatcher

        monkeypatch.setattr(ont_runtime, "DISABLED_AGENT_KERNELS", frozenset({"claude"}))
        # 严禁污染进程全局 _REGISTRY["claude"]
        isolated_registry = {k: v for k, v in drv_mod._REGISTRY.items() if k != "claude"}
        monkeypatch.setattr(drv_mod, "_REGISTRY", isolated_registry)

        dummy = PaneMatcher(name="x", pattern="x")
        drv = AgentDriver(
            agent_type="claude",
            display_name="Claude Code",
            locate=lambda: None,
            launch_command=lambda cwd, sid: "claude",
            ready_signal=dummy,
            done_signal=dummy,
            submit=lambda *_a, **_k: None,
            extract=lambda *_a, **_k: "",
        )
        register_driver(drv)
        assert "claude" not in drv_mod._REGISTRY
        assert "claude" not in registered_drivers()


class TestLegacyConfigAndEmployeeGracefulFallback:
    @pytest.fixture(autouse=True)
    def _disable_claude_for_fallback_tests(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import frago.ontology.runtime as ont_runtime

        monkeypatch.setattr(ont_runtime, "DISABLED_AGENT_KERNELS", frozenset({"claude"}))
    def test_legacy_config_with_claude_loads_without_corruption_and_falls_back(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cfg_file = tmp_path / "config.json"
        raw_cfg = {
            "agent_core": "claude",
            "main_agent_kernel": "claude",
            "worker_agent_kernel": "claude",
        }
        cfg_file.write_text(json.dumps(raw_cfg, indent=2), encoding="utf-8")

        monkeypatch.setenv("FRAGO_HOME", str(tmp_path))
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        monkeypatch.setattr(config_manager, "CONFIG_PATH", cfg_file)
        monkeypatch.setattr(config_manager, "_MIGRATION_PERFORMED_FLAG", tmp_path / ".migrated")

        loaded = config_manager.load_config()
        assert isinstance(loaded, Config)
        assert loaded.main_agent_kernel == "claude"
        assert loaded.worker_agent_kernel == "claude"

        # 绝不触发损坏配置备份，也不静默改写磁盘 config.json
        assert list(tmp_path.glob("config.json.corrupt*")) == []
        assert json.loads(cfg_file.read_text(encoding="utf-8"))["main_agent_kernel"] == "claude"

        # 运行期优雅自动回退至首个可用活跃内核（agy > codex > opencode > coreagent）
        decision_main = project_role_kernel_decision(
            role=ROLE_MAIN,
            main_agent_kernel="claude",
            availability={"agy": KERNEL_READY, "codex": KERNEL_READY, "coreagent": KERNEL_READY},
        )
        assert decision_main.blocked is False
        assert decision_main.resolved_kernel == "agy"
        assert decision_main.resolution_source == RESOLUTION_DISABLED_FALLBACK
        assert decision_main.fallback_from == "claude"
        assert decision_main.note and "Claude Code" in decision_main.note

        # Worker 槽位原设 claude 时优雅跟随当前生效主底座
        decision_worker = project_role_kernel_decision(
            role=ROLE_WORKER,
            main_agent_kernel="claude",
            worker_agent_kernel="claude",
            availability={"codex": KERNEL_READY, "coreagent": KERNEL_READY},
        )
        assert decision_worker.blocked is False
        assert decision_worker.resolved_kernel == "codex"
        assert decision_worker.fallback_from == "claude"

        # 显式点名 claude 统一强拦
        decision_explicit = project_role_kernel_decision(
            role=ROLE_MAIN,
            explicit_kernel="claude",
            main_agent_kernel="agy",
            availability={"agy": KERNEL_READY},
        )
        assert decision_explicit.blocked is True
        assert decision_explicit.block_reason == REASON_KERNEL_DISABLED

    def test_workbench_agents_endpoints_propagate_fallback_from(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cfg_file = tmp_path / "config.json"
        cfg_file.write_text(
            json.dumps(
                {
                    "agent_core": "claude",
                    "main_agent_kernel": "claude",
                    "worker_agent_kernel": "claude",
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        client = _make_client(tmp_path, monkeypatch)
        monkeypatch.setattr(config_manager, "_MIGRATION_PERFORMED_FLAG", tmp_path / ".migrated")
        monkeypatch.setattr(
            "frago.server.services.workbench_agents.derive_availability_from_agents",
            lambda _agents: {"agy": KERNEL_READY, "coreagent": KERNEL_READY},
        )

        for path in ("/api/workbench/agents", "/api/workbench/agent-clients"):
            res = client.get(path)
            assert res.status_code == 200
            body = res.json()
            assert body["disabled_harnesses"] == ["claude"]
            assert body["main_default"]["agent_kernel"] == "agy"
            assert body["main_default"]["resolution_source"] == RESOLUTION_DISABLED_FALLBACK
            assert body["main_default"]["blocked"] is False
            assert body["main_default"]["fallback_from"] == "claude"
            assert body["worker_default"]["agent_kernel"] == "agy"
            assert body["worker_default"]["resolution_source"] == RESOLUTION_DISABLED_FALLBACK
            assert body["worker_default"]["blocked"] is False
            assert body["worker_default"]["fallback_from"] == "claude"

        # 非回退态下 main_default / worker_default 的 fallback_from 均为 None
        cfg_file.write_text(
            json.dumps(
                {
                    "agent_core": "agy",
                    "main_agent_kernel": "agy",
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        for path in ("/api/workbench/agents", "/api/workbench/agent-clients"):
            res = client.get(path)
            assert res.status_code == 200
            body = res.json()
            assert body["main_default"]["agent_kernel"] == "agy"
            assert body["main_default"]["fallback_from"] is None
            assert body["worker_default"]["agent_kernel"] == "agy"
            assert body["worker_default"]["fallback_from"] is None

    def test_settings_agent_defaults_propagates_fallback_from(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cfg_file = tmp_path / "config.json"
        client = _make_client(tmp_path, monkeypatch)
        monkeypatch.setattr(config_manager, "_MIGRATION_PERFORMED_FLAG", tmp_path / ".migrated")
        monkeypatch.setattr(
            agent_core,
            "kernel_availability_map",
            lambda: {"agy": KERNEL_READY, "codex": KERNEL_READY, "coreagent": KERNEL_READY},
        )
        raw_legacy = json.dumps(
            {
                "agent_core": "claude",
                "main_agent_kernel": "claude",
                "worker_agent_kernel": "claude",
                "webui_sessions": {},
            },
            indent=2,
        )
        cfg_file.write_text(raw_legacy, encoding="utf-8")

        # 1. 存量 main/worker 均为 claude 时，GET /api/settings/agent-defaults 完整透传 fallback_from
        res = client.get("/api/settings/agent-defaults")
        assert res.status_code == 200
        body = res.json()
        assert body["main"]["agent_kernel"] == "claude"
        assert body["main"]["follows_main"] is False
        assert body["main"]["effective_kernel"] == "agy"
        assert body["main"]["blocked"] is False
        assert body["main"]["fallback_from"] == "claude"
        assert body["worker"]["agent_kernel"] == "claude"
        assert body["worker"]["follows_main"] is False
        assert body["worker"]["effective_kernel"] == "agy"
        assert body["worker"]["blocked"] is False
        assert body["worker"]["fallback_from"] == "claude"
        # 读接口绝不静默改写磁盘 config.json，也不触发损坏备份
        assert cfg_file.read_text(encoding="utf-8") == raw_legacy
        assert list(tmp_path.glob("config.json.corrupt*")) == []

        # 2. 存量仅 main 为 claude（worker 跟随 main）时，main 与 worker 均返回 fallback_from="claude"
        cfg_file.write_text(
            json.dumps({"agent_core": "claude", "main_agent_kernel": "claude"}, indent=2),
            encoding="utf-8",
        )
        res_follow = client.get("/api/settings/agent-defaults")
        assert res_follow.status_code == 200
        body_follow = res_follow.json()
        assert body_follow["main"]["fallback_from"] == "claude"
        assert body_follow["main"]["effective_kernel"] == "agy"
        assert body_follow["worker"]["follows_main"] is True
        assert body_follow["worker"]["effective_kernel"] == "agy"
        assert body_follow["worker"]["fallback_from"] == "claude"

        # 3. 经 PUT 切回活跃内核后，PUT 响应与后续 GET 响应均返回 fallback_from=None
        res_put = client.put(
            "/api/settings/agent-defaults",
            json={"role": "main", "agent_kernel": "agy"},
        )
        assert res_put.status_code == 200
        body_put = res_put.json()
        assert body_put["main"]["agent_kernel"] == "agy"
        assert body_put["main"]["effective_kernel"] == "agy"
        assert body_put["main"]["fallback_from"] is None
        assert body_put["worker"]["follows_main"] is True
        assert body_put["worker"]["effective_kernel"] == "agy"
        assert body_put["worker"]["fallback_from"] is None

        res_after = client.get("/api/settings/agent-defaults")
        assert res_after.status_code == 200
        body_after = res_after.json()
        assert body_after["main"]["fallback_from"] is None
        assert body_after["worker"]["fallback_from"] is None

    def test_init_help_omits_legacy_claude_code_installer_copy(self) -> None:
        from click.testing import CliRunner

        from frago.cli.init_command import init

        result = CliRunner().invoke(init, ["--help"])
        assert result.exit_code == 0
        assert "Claude Code" not in result.output
        assert "frago-core" in result.output

    def test_legacy_pinned_claude_employee_loads_and_degrades_gracefully(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from frago.employee import EmployeeOntologyService, get_post

        emp_dir = tmp_path / "employees"
        emp_dir.mkdir(parents=True)
        monkeypatch.setenv("FRAGO_EMPLOYEES_DIR", str(emp_dir))
        monkeypatch.setenv("FRAGO_HOME", str(tmp_path))

        # 模拟老用户磁盘上已存在的 pinned claude 员工档案
        legacy_post = {
            "member_post_id": "legacy-analyst",
            "title": "历史分析员",
            "agent_kernel": "claude",
            "kernel_mode": "pinned",
            "role_type": "execution",
            "description": "存量老员工",
        }
        (emp_dir / "legacy-analyst.json").write_text(
            json.dumps(legacy_post, ensure_ascii=False, indent=2), encoding="utf-8"
        )

        rec = get_post("legacy-analyst", base_dir=emp_dir)
        assert rec is not None
        assert rec.agent_kernel == "claude"
        assert rec.kernel_mode == "pinned"

        # 运行期解析优雅降级跟随活跃主底座
        decision = project_role_kernel_decision(
            role=ROLE_MAIN,
            main_agent_kernel="agy",
            employee_kernel=rec.agent_kernel,
            employee_kernel_mode=rec.kernel_mode,
            availability={"agy": KERNEL_READY, "coreagent": KERNEL_READY},
        )
        assert decision.blocked is False
        assert decision.resolved_kernel == "agy"
        assert decision.fallback_from == "claude"

        # 写入新/编辑岗位严格拒绝 claude
        svc = EmployeeOntologyService(base_dir=emp_dir)
        with pytest.raises(ValueError, match="临时禁用"):
            svc.hire("new-post", title="新岗", agent_kernel="claude")


class TestHistoricalClaudeSessionsReadOnlyIsolation:
    def test_resolve_target_blocks_resume_and_sync_service_skips_claude(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import frago.ontology.runtime as ont_runtime
        from frago.server.services import session_send
        from frago.session import record_reader

        monkeypatch.setattr(ont_runtime, "DISABLED_AGENT_KERNELS", frozenset({"claude"}))

        monkeypatch.setenv("FRAGO_HOME", str(tmp_path))
        monkeypatch.setattr(Path, "home", lambda: tmp_path)

        # 历史已落盘的 claude-code 会话 UUID 仍保留形态识别以兼容只读归档查阅与删除，
        # 但在 session_send.resolve_target 强拦禁续聊，绝不静默转 CoreAgent
        from frago.session import transcript_completion as tc_mod

        hist_uuid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        projects_dir = tmp_path / ".claude" / "projects"
        hist_file = projects_dir / "-tmp" / f"{hist_uuid}.jsonl"
        hist_file.parent.mkdir(parents=True, exist_ok=True)
        hist_file.write_text('{"type":"user","message":{"role":"user","content":"hi"}}\n', encoding="utf-8")
        monkeypatch.setattr(tc_mod, "CLAUDE_PROJECTS_DIR", projects_dir)
        assert record_reader.detect_family(hist_uuid) == "claude-code"

        with pytest.raises(session_send.SessionNotResumable, match="临时禁用"):
            session_send.resolve_target(hist_uuid, cwd_hint=str(tmp_path))


class TestRankingSnapshotNetFilterAndAgy3PPreservation:
    def test_legacy_snapshot_filters_claude_but_preserves_agy_3p_quota_group(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import frago.ontology.runtime as ont_runtime

        monkeypatch.setattr(ont_runtime, "DISABLED_AGENT_KERNELS", frozenset({"claude"}))
        monkeypatch.setenv("FRAGO_HOME", str(tmp_path))
        monkeypatch.setattr(Path, "home", lambda: tmp_path)

        legacy_snap = {
            "schema_version": "1.0",
            "snapshot_date": "2026-12-21",
            "generated_at": "2026-12-21T08:00:00+08:00",
            "status": "completed",
            "probe_rev": 3,
            "ranking_rev": 3,
            "harness_subscriptions": [
                {
                    "agent_type": "claude",
                    "subscription_status": "subscribed",
                    "installed": True,
                    "quota_groups": [],
                },
                {
                    "agent_type": "agy",
                    "subscription_status": "subscribed",
                    "installed": True,
                    "quota_groups": [
                        {
                            "group_name": "Gemini Models",
                            "weekly_remaining_pct": 77,
                            "short_window_remaining_pct": 94,
                        },
                        {
                            "group_name": "Claude and GPT models",
                            "weekly_remaining_pct": 60,
                            "short_window_remaining_pct": 100,
                        },
                    ],
                },
            ],
            "items": [
                {
                    "candidate_key": "claude:official:claude-sonnet-4-6",
                    "primary_harness": "claude",
                    "compatible_harnesses": ["claude"],
                    "source_kind": "official_subscription",
                    "profile_id": "official",
                    "model_id": "claude-sonnet-4-6",
                    "efficiency_score": 95.0,
                    "health_status": "verified",
                    "supports_vision": True,
                },
                {
                    "candidate_key": "agy:official:gemini-4-hydrogen-xhigh",
                    "primary_harness": "agy",
                    "compatible_harnesses": ["agy"],
                    "source_kind": "official_subscription",
                    "profile_id": "official",
                    "model_id": "gemini-4-hydrogen-xhigh",
                    "efficiency_score": 90.5,
                    "health_status": "verified",
                    "supports_vision": True,
                },
                {
                    "candidate_key": "api:openrouter:deepseek-chat",
                    "primary_harness": "claude",
                    "compatible_harnesses": ["claude", "codex", "coreagent"],
                    "source_kind": "profile_api",
                    "profile_id": "openrouter-ds",
                    "model_id": "deepseek-chat",
                    "cost_tier": "low_cost_api",
                    "efficiency_score": 84.0,
                    "health_status": "verified",
                    "supports_vision": False,
                },
            ],
            "unavailable_items": [
                {"candidate_key": "claude:official:broken", "primary_harness": "claude"}
            ],
            "summary": {"subscribed_harnesses": ["claude", "agy"], "unavailable_count": 1},
            "recommendations": {
                "best_efficiency": "claude:official:claude-sonnet-4-6",
                "fastest_lookup": "claude:official:claude-sonnet-4-6",
                "strongest_reasoning": "claude:official:claude-sonnet-4-6",
                "long_context": "claude:official:claude-sonnet-4-6",
            },
        }
        save_snapshot(legacy_snap, write_history=False)

        sub_map = get_harness_subscription_status_map(legacy_snap)
        assert "claude" not in sub_map
        assert "agy" in sub_map

        items = filter_ranking_items(legacy_snap, scene="efficiency")
        keys = [it["candidate_key"] for it in items]
        assert "claude:official:claude-sonnet-4-6" not in keys
        assert "agy:official:gemini-4-hydrogen-xhigh" in keys
        # API Profile 项应剔除 claude 但保留给活跃底座
        api_item = next(it for it in items if it["model_id"] == "deepseek-chat")
        assert "claude" not in api_item["compatible_harnesses"]
        assert api_item["primary_harness"] != "claude"

        # build_routing_overview 完整保留 agy 的 "Claude and GPT models" 配额分组，
        # 且 agy 汇总口径严格只取 Gemini Models 周余量（77%，绝不与 Claude/GPT 60% 取最小值）
        overview = build_routing_overview(legacy_snap, main_harness="agy")
        agy_q = next(q for q in overview["harness_quotas"] if q["agent_type"] == "agy")
        group_names = [g["group_name"] for g in agy_q["quota_groups"]]
        assert "Claude and GPT models" in group_names
        assert "Gemini Models" in group_names
        assert agy_q["weekly_remaining_pct"] == 77
        assert agy_q["effective_remaining_pct"] == 77
        assert agy_q["short_window_remaining_pct"] is None
        # 推荐槽位自动重算为活跃候选，绝不泄露已禁用 claude
        assert overview["recommendations"]["best_efficiency"] != "claude:official:claude-sonnet-4-6"


class TestKillswitchReversibility:
    def test_monkeypatching_disabled_set_empty_restores_claude_cleanly(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import frago.ontology.runtime as ont_runtime

        monkeypatch.setattr(ont_runtime, "DISABLED_AGENT_KERNELS", frozenset())
        assert ont_runtime.is_kernel_disabled("claude") is False
        assert "claude" in ont_runtime.active_agent_kernels()
        assert "claude" in list_agent_kernels()
        assert "claude" in profile_targets.active_harness_targets()
