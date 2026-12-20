"""workbench_agents 单次探测复用、短 TTL 缓存与配置变更自动失效测试。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from frago.init import config_manager, profile_manager
from frago.server.routes import workbench as wb_routes
from frago.server.services import workbench_agents


def _fake_driver(name: str, counter: dict[str, int], path: str | None) -> SimpleNamespace:
    def _locate() -> str | None:
        counter[name] = counter.get(name, 0) + 1
        return path

    return SimpleNamespace(
        display_name=name.title(),
        locate=_locate,
        accepts_session_id=(name == "claude"),
        facets=SimpleNamespace(hook_injection=SimpleNamespace(profile_mode="file_and_env")),
    )


def test_single_pass_probe_ttl_cache_config_invalidation_and_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_path = tmp_path / "config.json"
    prof_path = tmp_path / "profiles.json"
    cfg_path.write_text('{"main_agent_kernel": "claude"}\n', encoding="utf-8")
    prof_path.write_text('{"profiles": []}\n', encoding="utf-8")

    monkeypatch.setattr(config_manager, "CONFIG_PATH", cfg_path)
    monkeypatch.setattr(profile_manager, "PROFILES_PATH", prof_path)
    monkeypatch.setattr(workbench_agents, "_ALLOW_AGENTS_CACHE_IN_TESTS", True)
    workbench_agents.invalidate_agents_cache()

    calls: dict[str, int] = {}
    drivers = {
        "claude": _fake_driver("claude", calls, "/usr/local/bin/claude"),
        "codex": _fake_driver("codex", calls, "/usr/local/bin/codex"),
        "agy": _fake_driver("agy", calls, "/usr/local/bin/agy"),
        "opencode": _fake_driver("opencode", calls, None),
    }
    monkeypatch.setattr(workbench_agents, "registered_drivers", lambda: drivers)
    monkeypatch.setattr(workbench_agents, "_kernel_binary", lambda: (True, "/tmp/frago-core"))
    monkeypatch.setattr(workbench_agents, "_kernel_connection_missing", lambda: False)
    monkeypatch.setattr(
        "frago.init.opencode_plugin.is_opencode_present", lambda: False, raising=False
    )

    app = FastAPI()
    app.include_router(wb_routes.router, prefix="/api")
    client = TestClient(app)

    # 1. 首次请求：每家驱动仅探测 1 次（彻底消除单次请求 4 次重复扫描）
    r1 = client.get("/api/workbench/agents")
    assert r1.status_code == 200
    body1 = r1.json()
    assert calls == {"claude": 1, "codex": 1, "agy": 1, "opencode": 1}
    assert body1["availability"]["claude"] == "ready"
    assert body1["availability"]["opencode"] == "not_installed"
    assert body1["availability"]["coreagent"] == "ready"

    # 2. 短 TTL 内二次请求：命中缓存，0 次额外探测
    r2 = client.get("/api/workbench/agents")
    assert r2.status_code == 200
    assert calls == {"claude": 1, "codex": 1, "agy": 1, "opencode": 1}

    # 3. 配置文件发生变更（模拟设置页或外部 CLI 修改 config.json）：缓存自动失效并重新单次探测
    cfg_path.write_text('{"main_agent_kernel": "codex", "updated": true}\n', encoding="utf-8")
    r3 = client.get("/api/workbench/agents")
    assert r3.status_code == 200
    assert calls == {"claude": 2, "codex": 2, "agy": 2, "opencode": 2}

    # 4. 显式 ?refresh=1 强制绕过缓存重探
    r4 = client.get("/api/workbench/agents?refresh=1")
    assert r4.status_code == 200
    assert calls == {"claude": 3, "codex": 3, "agy": 3, "opencode": 3}

    # 5. invalidate_agents_cache() 显式清空后下一次请求立即重探
    workbench_agents.invalidate_agents_cache()
    r5 = client.get("/api/workbench/agents")
    assert r5.status_code == 200
    assert calls == {"claude": 4, "codex": 4, "agy": 4, "opencode": 4}
    workbench_agents.invalidate_agents_cache()
