"""Rev.2 的两个默认槽位：设置接口、员工 kernel_mode、历史文件零改写。

盯的是四件人真会撞上的事：

1. **两个槽位各自独立**。主会话默认与后台派活默认是两件事，改一个不动另一个。
2. **写不进去的默认当场拒绝**。选一家本机没装 / 没配连接的内核当默认，故障会推迟到
   下一次开会话才以驱动层的面目出现，人看不出根因是"你设了一个不存在的东西"。
3. **历史员工文件不被批量改写**。本机 26 份文件都没有 ``kernel_mode``，读出来一律是
   跟随档；只有人真的编辑那个岗位时，那份文件才被重写。
4. **旧接口一字不变**。``/settings/agent-core`` 还回同一个形状、同一个含义，只是写入
   改走了与设置页同一道闸。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from frago.init import agent_core, config_manager
from frago.init.models import Config
from frago.server.routes import settings as settings_routes


@pytest.fixture(autouse=True)
def isolated_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "frago-home" / "config.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config_manager, "CONFIG_PATH", path)
    return path


@pytest.fixture(autouse=True)
def kernel_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    """把「装没装 / 有没有连接」钉死，免得用例的答案取决于跑用例这台机器。"""
    monkeypatch.setattr(agent_core, "core_installed", lambda _t: True)
    monkeypatch.setattr(agent_core, "coreagent_connection_missing", lambda: False)


@pytest.fixture
def client() -> TestClient:
    app = FastAPI()
    app.include_router(settings_routes.router, prefix="/api")
    return TestClient(app)


# ============================================================
# 1. /settings/agent-defaults
# ============================================================


class TestAgentDefaultsEndpoint:
    def test_defaults_read_back_as_following_the_main_agent(self, client: TestClient) -> None:
        body = client.get("/api/settings/agent-defaults").json()

        assert body["main"]["agent_kernel"] == "coreagent"
        assert body["main"]["follows_main"] is False
        assert body["worker"]["follows_main"] is True
        assert body["worker"]["effective_kernel"] == "coreagent"
        assert body["follow_main_value"] == "follow_main"
        assert set(body["availability"]) == {"claude", "codex", "opencode", "agy", "coreagent"}

    def test_two_slots_are_independent(self, client: TestClient) -> None:
        client.put("/api/settings/agent-defaults", json={"role": "main", "agent_kernel": "agy"})
        body = client.put(
            "/api/settings/agent-defaults", json={"role": "worker", "agent_kernel": "codex"}
        ).json()

        assert body["main"]["agent_kernel"] == "agy"
        assert body["worker"]["agent_kernel"] == "codex"
        assert body["worker"]["follows_main"] is False

    def test_worker_can_go_back_to_following(self, client: TestClient) -> None:
        client.put("/api/settings/agent-defaults", json={"role": "main", "agent_kernel": "agy"})
        client.put("/api/settings/agent-defaults", json={"role": "worker", "agent_kernel": "codex"})
        body = client.put(
            "/api/settings/agent-defaults",
            json={"role": "worker", "agent_kernel": "follow_main"},
        ).json()

        assert body["worker"]["agent_kernel"] is None
        assert body["worker"]["follows_main"] is True
        assert body["worker"]["effective_kernel"] == "agy"

    def test_main_cannot_follow_itself(self, client: TestClient) -> None:
        resp = client.put(
            "/api/settings/agent-defaults",
            json={"role": "main", "agent_kernel": "follow_main"},
        )
        assert resp.status_code == 400
        assert config_manager.get_main_agent_kernel() == "coreagent"

    def test_unknown_role_is_refused(self, client: TestClient) -> None:
        resp = client.put(
            "/api/settings/agent-defaults", json={"role": "boss", "agent_kernel": "claude"}
        )
        assert resp.status_code == 422

    def test_unknown_kernel_is_refused(self, client: TestClient) -> None:
        resp = client.put(
            "/api/settings/agent-defaults", json={"role": "main", "agent_kernel": "ghost"}
        )
        assert resp.status_code == 400
        assert config_manager.get_main_agent_kernel() == "coreagent"

    def test_a_default_that_cannot_start_is_refused_at_write_time(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(agent_core, "core_installed", lambda t: t != "agy")

        resp = client.put(
            "/api/settings/agent-defaults", json={"role": "main", "agent_kernel": "agy"}
        )

        assert resp.status_code == 400
        assert config_manager.get_main_agent_kernel() == "coreagent"

    def test_a_kernel_without_a_connection_is_refused_at_write_time(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(agent_core, "coreagent_connection_missing", lambda: True)

        resp = client.put(
            "/api/settings/agent-defaults", json={"role": "main", "agent_kernel": "coreagent"}
        )

        assert resp.status_code == 400

    def test_a_stale_default_is_reported_not_swapped(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """配好的那家后来被卸载：如实回显失效态，绝不悄悄换一家顶上。"""
        config_manager.save_config(Config(main_agent_kernel="agy"))
        monkeypatch.setattr(agent_core, "core_installed", lambda t: t != "agy")

        body = client.get("/api/settings/agent-defaults").json()

        assert body["main"]["agent_kernel"] == "agy"
        assert body["main"]["effective_kernel"] == "agy"
        assert body["main"]["blocked"] is True
        assert body["main"]["block_reason"] == "agent.defaultNotInstalled"
        assert body["main"]["fallback_from"] is None
        assert body["availability"]["agy"] == "not_installed"

    def test_legacy_disabled_claude_default_exposes_fallback_from(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """当总闸将 claude 设为临时禁用时，存量 claude 配置透传 fallback_from 供设置页展示提示条。"""
        import frago.ontology.runtime as ont_runtime

        monkeypatch.setattr(ont_runtime, "DISABLED_AGENT_KERNELS", frozenset({"claude"}))
        config_manager.save_config(Config(main_agent_kernel="claude"))

        body = client.get("/api/settings/agent-defaults").json()

        assert body["main"]["agent_kernel"] == "claude"
        assert body["main"]["effective_kernel"] == "agy"
        assert body["main"]["blocked"] is False
        assert body["main"]["fallback_from"] == "claude"
        assert body["worker"]["follows_main"] is True
        assert body["worker"]["effective_kernel"] == "agy"
        assert body["worker"]["fallback_from"] == "claude"

        # 改选活跃内核后 PUT 响应与后续 GET 均归 None
        put_body = client.put(
            "/api/settings/agent-defaults", json={"role": "main", "agent_kernel": "agy"}
        ).json()
        assert put_body["main"]["fallback_from"] is None
        assert put_body["worker"]["fallback_from"] is None


# ============================================================
# 2. 旧接口向后兼容
# ============================================================


class TestLegacyAgentCoreEndpoint:
    def test_put_still_works_and_keeps_the_alias_in_sync(self, client: TestClient) -> None:
        resp = client.put("/api/settings/agent-core", json={"agent_core": "opencode"})

        assert resp.status_code == 200
        assert resp.json()["agent_core"] == "opencode"
        config = config_manager.load_config()
        assert config.agent_core == "opencode"
        assert config.main_agent_kernel == "opencode"

    def test_get_reports_the_main_slot(self, client: TestClient) -> None:
        client.put("/api/settings/agent-defaults", json={"role": "main", "agent_kernel": "codex"})

        body = client.get("/api/settings/agent-core").json()

        assert body["agent_core"] == "codex"

    def test_a_legacy_config_file_without_the_new_field_reads_through(
        self, isolated_config: Path
    ) -> None:
        isolated_config.write_text(
            json.dumps({"schema_version": "1.0", "agent_core": "claude"}), encoding="utf-8"
        )

        assert config_manager.get_main_agent_kernel() == "claude"
        assert config_manager.get_worker_agent_kernel() is None
        assert config_manager.resolve_worker_agent_kernel() == "claude"


# ============================================================
# 3. 员工 kernel_mode
# ============================================================


class TestEmployeeKernelMode:
    def test_a_post_without_the_field_reads_as_following_main(self) -> None:
        from frago.employee.store import EmployeePostRecord

        record = EmployeePostRecord.from_dict(
            {"member_post_id": "legacy-post", "title": "老岗位", "agent_kernel": "agy"}
        )

        assert record.kernel_mode == "follow_main"

    def test_the_field_round_trips(self) -> None:
        from frago.employee.store import EmployeePostRecord

        record = EmployeePostRecord.from_dict(
            {
                "member_post_id": "pinned-post",
                "title": "专配岗位",
                "agent_kernel": "claude",
                "kernel_mode": "pinned",
            }
        )

        assert record.kernel_mode == "pinned"
        assert record.to_dict()["kernel_mode"] == "pinned"
        assert record.to_projection_dict()["kernel_mode"] == "pinned"

    def test_an_unknown_mode_is_refused(self) -> None:
        from frago.employee.store import EmployeePostRecord

        with pytest.raises(ValueError):
            EmployeePostRecord.from_dict(
                {
                    "member_post_id": "bad-post",
                    "title": "坏岗位",
                    "agent_kernel": "claude",
                    "kernel_mode": "sometimes",
                }
            )

    def test_reading_26_legacy_files_rewrites_none_of_them(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """读一遍全部历史员工，磁盘上一个字节都不许变。

        这是「不批量改写存量文件」那句话的可执行版本：26 份文件里那些当年随手填的
        ``agent_kernel``，只有在人真的编辑那个岗位时才该被写回。
        """
        from frago.employee import store

        employees_dir = tmp_path / "employees"
        employees_dir.mkdir(parents=True)
        monkeypatch.setattr(store, "employees_dir", lambda base_dir=None: employees_dir)

        for index in range(26):
            (employees_dir / f"post-{index:02d}.json").write_text(
                json.dumps(
                    {
                        "member_post_id": f"post-{index:02d}",
                        "title": f"岗位 {index}",
                        "agent_kernel": "agy" if index % 3 else "claude",
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
        before = {
            path.name: path.read_bytes() for path in sorted(employees_dir.glob("*.json"))
        }

        records = store.list_posts()
        assert len(records) == 26
        assert {record.kernel_mode for record in records} == {"follow_main"}

        after = {
            path.name: path.read_bytes() for path in sorted(employees_dir.glob("*.json"))
        }
        assert after == before

    def test_a_legacy_post_follows_the_main_default_at_launch(self) -> None:
        decision = agent_core.role_kernel_decision(
            "main",
            main_agent_kernel="codex",
            employee_kernel="agy",
            employee_kernel_mode=None,
        )

        assert decision.resolved_kernel == "codex"
        assert decision.resolution_source == "main_default"

    def test_a_pinned_post_keeps_its_own_kernel(self) -> None:
        decision = agent_core.role_kernel_decision(
            "main",
            main_agent_kernel="codex",
            employee_kernel="agy",
            employee_kernel_mode="pinned",
        )

        assert decision.resolved_kernel == "agy"
        assert decision.resolution_source == "employee_pinned"
