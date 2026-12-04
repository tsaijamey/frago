"""回归测试：PM-RELEASE-20261204-FEISHU-BUNDLED-CONSOLE-1（4 项 P0 + 4 项 P1）。"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import re
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from frago.init import config_manager
from frago.init.models import ChannelSessionBinding, Config, TaskIngestionChannel, TaskIngestionConfig
from frago.recipes.registry import RecipeRegistry
from frago.server.routes.settings import (
    RecipeSecretsUpdateRequest,
    TaskIngestionChannelDTO,
    TaskIngestionConfigDTO,
    put_task_ingestion,
    update_recipe_secrets,
)
from frago.server.services.ingestion.scheduler import (
    ChannelConfig,
    IngestionScheduler,
    set_ingestion_scheduler,
)
from frago.server.services.recipe_secrets_service import RecipeSecretsService


# ── P1-1 & P1-2: 随包内置配方发现、优先级与隐私卫生 ──────────────────────────


def test_bundled_recipes_discovered_in_clean_home_and_priority(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """干净 HOME 下可零配置发现飞书三件套（Official），且 User 同名配方优先级更高。"""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    reg = RecipeRegistry()
    reg.scan()

    for name in ("feishu_console", "feishu_stream_messages", "feishu_send_message"):
        rec = reg.find(name)
        assert rec is not None, f"bundled recipe {name} not found in clean HOME"
        assert rec.source == "Official"

    # 在 User 目录放置同名覆盖配方，验证 User > Official
    user_dir = tmp_path / ".frago" / "recipes" / "atomic" / "system" / "feishu_console"
    user_dir.mkdir(parents=True)
    (user_dir / "recipe.md").write_text(
        "---\n"
        "name: feishu_console\n"
        "type: atomic\n"
        "runtime: python\n"
        "version: 9.9.9\n"
        "description: user override test\n"
        "use_cases:\n"
        "  - override test\n"
        "tags:\n"
        "  - feishu\n"
        "output_targets:\n"
        "  - stdout\n"
        "---\n# override\n",
        encoding="utf-8",
    )
    (user_dir / "recipe.py").write_text("#!/usr/bin/env python3\n", encoding="utf-8")

    reg2 = RecipeRegistry()
    reg2.scan()
    override = reg2.find("feishu_console")
    assert override is not None
    assert override.source == "User"
    assert override.metadata.version == "9.9.9"


def test_bundled_recipes_privacy_and_hygiene() -> None:
    """入包三件套不含 __pycache__、本机绝对路径或疑似真实 open_id/chat_id。"""
    bundled_root = (
        Path(__file__).resolve().parents[3]
        / "src"
        / "frago"
        / "resources"
        / "recipes"
        / "atomic"
        / "system"
    )
    leak_re = re.compile(r"(ou_[a-f0-9]{16,}|oc_[a-f0-9]{16,}|/Users/frago|cli_[a-f0-9]{10,})")
    for name in ("feishu_console", "feishu_stream_messages", "feishu_send_message"):
        rdir = bundled_root / name
        assert rdir.is_dir()
        for p in rdir.rglob("*"):
            assert "__pycache__" not in p.parts
            assert p.suffix != ".pyc"
            if p.is_file():
                text = p.read_text(encoding="utf-8", errors="ignore")
                assert not leak_re.search(text), f"privacy leak found in {p}"


# ── P0-2: RecipeSecretsService 元数据读取与脱敏 ───────────────────────────────


def test_recipe_secrets_service_returns_schema_without_plaintext(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GET 正确返回 app_id / app_secret 字段与 has_value，且绝不暴露明文。"""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    secrets_file = tmp_path / ".frago" / "recipes.local.json"
    monkeypatch.setattr(RecipeSecretsService, "SECRETS_PATH", secrets_file)

    reg = RecipeRegistry()
    reg.scan()
    monkeypatch.setattr("frago.recipes.registry.get_registry", lambda: reg)

    for rname in ("feishu_stream_messages", "feishu_send_message"):
        before = RecipeSecretsService.get_recipe_secrets(rname)
        keys = {f["key"]: f for f in before["fields"]}
        assert "app_id" in keys and "app_secret" in keys
        assert keys["app_id"]["has_value"] is False
        assert keys["app_secret"]["has_value"] is False

    # 写入后复查：has_value 为 True，且返回体不包含明文值
    res = RecipeSecretsService.update_recipe_secrets(
        "feishu_stream_messages",
        {"app_id": "cli_test_app", "app_secret": "sec_super_secret_value"},
    )
    assert res["status"] == "ok"
    after = RecipeSecretsService.get_recipe_secrets("feishu_stream_messages")
    dumped = json.dumps(after)
    assert "sec_super_secret_value" not in dumped
    keys_after = {f["key"]: f for f in after["fields"]}
    assert keys_after["app_id"]["has_value"] is True
    assert keys_after["app_secret"]["has_value"] is True


# ── P0-3 & P0-4: task-ingestion 防覆写与调度器热重载 ─────────────────────────


def test_put_task_ingestion_preserves_stream_mode_and_bindings_and_hot_reloads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """切开关时保留已有 mode='stream' 与路由绑定，并触发调度器热重载（requires_restart=False）。"""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    cfg_path = tmp_path / ".frago" / "config.json"
    monkeypatch.setattr(config_manager, "CONFIG_PATH", cfg_path)

    initial_binding = ChannelSessionBinding(
        match_chat_id="oc_demo_group",
        employee_id="frago-developer",
        agent_kernel="claude",
    )
    initial_cfg = Config(
        task_ingestion=TaskIngestionConfig(
            enabled=False,
            channels=[
                TaskIngestionChannel(
                    name="feishu",
                    poll_recipe="feishu_stream_messages",
                    notify_recipe="feishu_send_message",
                    poll_interval_seconds=10,
                    poll_timeout_seconds=20,
                    mode="stream",
                    enabled=True,
                    default_employee_id="personal-assistant",
                    default_agent_kernel="claude",
                    bindings=[initial_binding],
                )
            ],
        )
    )
    config_manager.save_config(initial_cfg)

    reg = RecipeRegistry()
    reg.scan()
    monkeypatch.setattr("frago.recipes.registry.get_registry", lambda: reg)

    reloaded_calls: list[dict[str, Any]] = []

    class _FakeScheduler:
        async def reload(self, *, enabled: bool, channels: list[ChannelConfig]) -> dict[str, Any]:
            reloaded_calls.append({"enabled": enabled, "channels": channels})
            return {"running": enabled, "active_channels": [c.name for c in channels]}

    set_ingestion_scheduler(_FakeScheduler())  # type: ignore[arg-type]
    try:
        # 模拟老客户端仅传基础 5 字段（省略 mode / bindings / default_employee_id）
        payload = TaskIngestionConfigDTO(
            enabled=True,
            channels=[
                TaskIngestionChannelDTO(
                    name="feishu",
                    poll_recipe="feishu_stream_messages",
                    notify_recipe="feishu_send_message",
                    poll_interval_seconds=10,
                    poll_timeout_seconds=20,
                )
            ],
        )
        resp = asyncio.run(put_task_ingestion(payload))
    finally:
        set_ingestion_scheduler(None)

    assert resp.status == "ok"
    assert resp.requires_restart is False
    assert len(reloaded_calls) == 1
    assert reloaded_calls[0]["enabled"] is True

    saved = config_manager.load_config()
    assert saved.task_ingestion.enabled is True
    ch = saved.task_ingestion.channels[0]
    assert ch.mode == "stream"
    assert ch.default_employee_id == "personal-assistant"
    assert len(ch.bindings) == 1
    assert ch.bindings[0].match_chat_id == "oc_demo_group"


def test_ingestion_scheduler_reload_and_restart_recipe_streams() -> None:
    """调度器 reload 可热启/热停，update_recipe_secrets 后精准重启匹配的流式通道。"""

    async def _run() -> None:
        started_runs: list[str] = []

        class _TestScheduler(IngestionScheduler):
            async def _stream_loop(self, ch: ChannelConfig) -> None:
                started_runs.append(ch.name)
                try:
                    await self._stop_event.wait()
                except asyncio.CancelledError:
                    raise

        sched = _TestScheduler(channels=[])
        ch = ChannelConfig(
            name="feishu",
            poll_recipe="feishu_stream_messages",
            notify_recipe="feishu_send_message",
            mode="stream",
            enabled=True,
        )

        # 热启
        r1 = await sched.reload(enabled=True, channels=[ch])
        await asyncio.sleep(0.02)
        assert r1["running"] is True
        assert sched.is_running is True
        assert started_runs == ["feishu"]

        # 凭证变更精准重启流通道
        restarted = await sched.restart_recipe_streams("feishu_stream_messages")
        await asyncio.sleep(0.02)
        assert restarted == ["feishu"]
        assert started_runs == ["feishu", "feishu"]

        # 无关配方不重启
        assert await sched.restart_recipe_streams("other_recipe") == []

        # 热停
        r2 = await sched.reload(enabled=False, channels=[ch])
        assert r2["running"] is False
        assert sched.is_running is False

    asyncio.run(_run())


def test_update_recipe_secrets_triggers_stream_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PUT /api/settings/recipe-secrets/{name} 写盘后触发调度器重启匹配流通道。"""
    secrets_file = tmp_path / ".frago" / "recipes.local.json"
    monkeypatch.setattr(RecipeSecretsService, "SECRETS_PATH", secrets_file)

    restarted_targets: list[str] = []

    class _FakeScheduler:
        async def restart_recipe_streams(self, recipe_name: str) -> list[str]:
            restarted_targets.append(recipe_name)
            return ["feishu"]

    set_ingestion_scheduler(_FakeScheduler())  # type: ignore[arg-type]
    try:
        resp = asyncio.run(
            update_recipe_secrets(
                "feishu_stream_messages",
                RecipeSecretsUpdateRequest(updates={"app_secret": "new_secret_123"}),
            )
        )
    finally:
        set_ingestion_scheduler(None)

    assert resp.status == "ok"
    assert restarted_targets == ["feishu_stream_messages"]


# ── P1-3 & P1-4: feishu_console 凭证留空保护、零明文泄漏与自动登记顺序 ────────


def test_feishu_console_blank_protection_no_secret_leak_and_order(tmp_path: Path) -> None:
    """验证 feishu_console 双配方写入、留空不覆盖、零明文落盘及先登记通道后写绑定顺序。"""
    recipe_path = (
        Path(__file__).resolve().parents[3]
        / "src"
        / "frago"
        / "resources"
        / "recipes"
        / "atomic"
        / "system"
        / "feishu_console"
        / "recipe.py"
    )

    # 将内置 frago_recipe 运行时加入 sys.path，载入模块但不触发 FeishuConsole.main()
    import sys

    runtime_dir = str(Path(__file__).resolve().parents[3] / "src" / "frago" / "recipes" / "runtime")
    if runtime_dir not in sys.path:
        sys.path.insert(0, runtime_dir)
    source = recipe_path.read_text(encoding="utf-8").replace("\nFeishuConsole.main()\n", "\n")
    mod_ns: dict[str, Any] = {"__name__": "feishu_console_test"}
    exec(compile(source, str(recipe_path), "exec"), mod_ns)
    FeishuConsole = mod_ns["FeishuConsole"]

    class _MemStore:
        def __init__(self, root: Path) -> None:
            self._root = root

        def path(self, name: str) -> Path:
            return self._root / name

        def read_json(self, name: str, default: Any = None) -> Any:
            p = self._root / name
            return json.loads(p.read_text(encoding="utf-8")) if p.exists() else default

        def write_json(self, data: Any, name: str) -> None:
            p = self._root / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    # 模拟服务端 API 状态（新机：初始无 feishu 通道、无密钥）
    state: dict[str, Any] = {
        "secrets": {"feishu_stream_messages": {}, "feishu_send_message": {}},
        "ingestion": {"enabled": False, "channels": []},
        "bindings": None,  # 登记前调 bindings 会 404
    }
    call_log: list[tuple[str, str]] = []
    published_snapshots: list[dict[str, Any]] = []

    def fake_hub_request(
        self: Any, method: str, path: str, payload: dict[str, Any] | None = None, timeout: float = 5.0
    ) -> tuple[int, Any]:
        call_log.append((method, path))
        if path.startswith("/api/settings/recipe-secrets/"):
            rname = path.rsplit("/", 1)[-1]
            if method == "GET":
                cur = state["secrets"].setdefault(rname, {})
                return 200, {
                    "recipe_name": rname,
                    "fields": [
                        {"key": "app_id", "has_value": bool(cur.get("app_id"))},
                        {"key": "app_secret", "has_value": bool(cur.get("app_secret"))},
                    ],
                }
            if method == "PUT":
                cur = state["secrets"].setdefault(rname, {})
                for k, v in (payload or {}).get("updates", {}).items():
                    cur[k] = v
                return 200, {"status": "ok", "message": "updated"}
        if path == "/api/settings/task-ingestion":
            if method == "GET":
                return 200, state["ingestion"]
            if method == "PUT":
                state["ingestion"] = payload
                if any(c.get("name") == "feishu" for c in (payload or {}).get("channels", [])):
                    if state["bindings"] is None:
                        state["bindings"] = {
                            "channel": "feishu",
                            "default_employee_id": None,
                            "default_agent_kernel": None,
                            "default_profile_id": None,
                            "bindings": [],
                        }
                return 200, {"status": "ok", "requires_restart": False}
        if path == "/api/channels/feishu/bindings":
            if state["bindings"] is None:
                return 404, {"detail": "Channel 'feishu' not found"}
            if method == "GET":
                return 200, state["bindings"]
            if method == "PUT":
                state["bindings"] = {"channel": "feishu", **(payload or {})}
                return 200, state["bindings"]
        if path == "/api/settings/profiles":
            return 200, {"profiles": [], "active_profile_id": ""}
        return 404, None

    mem_store = _MemStore(tmp_path / "store")
    _TestConsole = type("_TestConsole", (FeishuConsole,), {"store": property(lambda self: mem_store)})
    console = object.__new__(_TestConsole)
    console.params = {
        "channel_enabled": True,
        "credentials": {"app_id": "cli_new_machine", "app_secret": "sec_top_secret"},
        "default_binding": {"member_post_id": "personal-assistant", "agent_type": "claude"},
    }
    console.warnings = []
    console._hub_request = fake_hub_request.__get__(console, FeishuConsole)
    console.publish = lambda snap: published_snapshots.append(snap) or "http://local/snap"

    res1 = console.mode_save_bindings()
    assert res1["saved"] is True
    assert res1["base_synced"] is True
    assert res1["bindings_synced"] is True
    assert res1["requires_restart"] is False
    assert res1["credentials"]["ready"] is True

    # 验证调用顺序：PUT task-ingestion 必须早于 PUT channels/feishu/bindings
    put_ing_idx = call_log.index(("PUT", "/api/settings/task-ingestion"))
    put_bind_idx = call_log.index(("PUT", "/api/channels/feishu/bindings"))
    assert put_ing_idx < put_bind_idx

    # 验证双配方写入与零明文泄漏
    assert state["secrets"]["feishu_stream_messages"]["app_secret"] == "sec_top_secret"
    assert state["secrets"]["feishu_send_message"]["app_secret"] == "sec_top_secret"
    store_text = (tmp_path / "store" / "config.json").read_text(encoding="utf-8")
    assert "sec_top_secret" not in store_text
    assert "cli_new_machine" not in store_text
    assert "sec_top_secret" not in json.dumps(published_snapshots)
    # 控制台本地存储不再存 channel_enabled / default_binding
    local_json = json.loads(store_text)
    assert "channel_enabled" not in local_json
    assert "default_binding" not in local_json

    # 验证留空不覆盖保护：清空 app_secret 仅改 app_id
    console.params = {"app_id": "cli_updated_id", "app_secret": ""}
    res2 = console.mode_save_credentials()
    assert res2["saved"] is True
    assert res2["updated_keys"] == ["app_id"]
    assert state["secrets"]["feishu_stream_messages"]["app_id"] == "cli_updated_id"
    assert state["secrets"]["feishu_stream_messages"]["app_secret"] == "sec_top_secret"
    assert state["secrets"]["feishu_send_message"]["app_secret"] == "sec_top_secret"


def test_feishu_recipes_bypass_os_system_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    """验证 feishu_send_message 与 feishu_stream_messages 清理代理并设置 NO_PROXY，绕过操作系统级代理。"""
    import os
    import sys
    import urllib.request
    import requests.utils

    bundled_root = (
        Path(__file__).resolve().parents[3]
        / "src"
        / "frago"
        / "resources"
        / "recipes"
        / "atomic"
        / "system"
    )
    runtime_dir = str(Path(__file__).resolve().parents[3] / "src" / "frago" / "recipes" / "runtime")
    if runtime_dir not in sys.path:
        sys.path.insert(0, runtime_dir)

    fake_os_proxies = {"http": "http://127.0.0.1:7890", "https": "http://127.0.0.1:7890"}
    monkeypatch.setattr(urllib.request, "getproxies", lambda: fake_os_proxies)
    monkeypatch.setattr(requests.utils, "getproxies", lambda: fake_os_proxies)

    for recipe_name, main_call in (
        ("feishu_send_message", "\nFeishuSendMessage.main()\n"),
        ("feishu_stream_messages", "\nFeishuStreamMessages.main()\n"),
    ):
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:7890")
        monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7890")
        monkeypatch.setenv("ALL_PROXY", "socks5://127.0.0.1:7890")
        monkeypatch.setenv("NO_PROXY", "internal.corp")
        monkeypatch.delenv("no_proxy", raising=False)

        recipe_path = bundled_root / recipe_name / "recipe.py"
        source = recipe_path.read_text(encoding="utf-8").replace(main_call, "\n")
        exec(compile(source, str(recipe_path), "exec"), {"__name__": f"{recipe_name}_proxy_test"})

        for leaked in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
            assert leaked not in os.environ

        assert "internal.corp" in os.environ["NO_PROXY"]
        assert "open.feishu.cn" in os.environ["NO_PROXY"]
        assert os.environ["no_proxy"] == os.environ["NO_PROXY"]
        assert requests.utils.get_environ_proxies("https://open.feishu.cn/open-apis/im/v1/messages") == {}
        assert requests.utils.get_environ_proxies("http://127.0.0.1:8093/api/health") == {}
        assert urllib.request.proxy_bypass("open.feishu.cn") is True
