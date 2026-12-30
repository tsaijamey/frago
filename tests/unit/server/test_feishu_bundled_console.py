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
    assert keys_after["app_id"]["masked_value"] == "cli_****"
    assert keys_after["app_secret"]["has_value"] is True
    assert keys_after["app_secret"]["masked_value"] is None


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


def test_feishu_recipes_no_config_json_and_require_console_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    """验证 feishu_stream_messages 与 feishu_send_message 不再读取 config.json，缺凭证时明确要求走 feishu_console。"""
    import sys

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

    from frago_recipe import RecipeFailed

    stream_src = (bundled_root / "feishu_stream_messages" / "recipe.py").read_text(encoding="utf-8")
    send_src = (bundled_root / "feishu_send_message" / "recipe.py").read_text(encoding="utf-8")
    assert "FRAGO_CONFIG_PATH" not in stream_src
    assert "config.json" not in stream_src or "不再读取 config.json" in stream_src
    assert "_load_whitelist" not in stream_src
    assert "FRAGO_CONFIG_PATH" not in send_src

    monkeypatch.delenv("FRAGO_SECRETS", raising=False)

    # 校验 feishu_stream_messages 缺凭证报错指向 feishu_console，且群/私聊门禁仅走 console 策略
    stream_ns: dict[str, Any] = {"__name__": "feishu_stream_auth_test"}
    exec(compile(stream_src.replace("\nFeishuStreamMessages.main()\n", "\n"), "stream.py", "exec"), stream_ns)
    stream_obj = object.__new__(stream_ns["FeishuStreamMessages"])
    stream_obj.name = "feishu_stream_messages"
    stream_obj.params = {}
    stream_obj._p2p_policy = {"enabled": True, "require_keyword": False, "whitelist_mode": "whitelist_only", "whitelist_open_ids": ["ou_ok"]}
    stream_obj._chat_bindings = {"oc_blocked": {"whitelisted": False}, "oc_open": {"whitelisted": True}}

    with pytest.raises(RecipeFailed, match="feishu_console"):
        stream_obj._load_credentials()
    assert stream_obj._group_allowed("oc_blocked") is False
    assert stream_obj._group_allowed("oc_open") is True
    assert stream_obj._group_allowed("oc_unknown") is True
    assert stream_obj._p2p_allowed("oc_p2p", "ou_ok") is True
    assert stream_obj._p2p_allowed("oc_p2p", "ou_denied") is False

    # 校验 feishu_send_message 缺凭证报错指向 feishu_console
    send_ns: dict[str, Any] = {"__name__": "feishu_send_auth_test"}
    exec(compile(send_src.replace("\nFeishuSendMessage.main()\n", "\n"), "send.py", "exec"), send_ns)
    send_obj = object.__new__(send_ns["FeishuSendMessage"])
    send_obj.name = "feishu_send_message"
    with pytest.raises(RecipeFailed, match="feishu_console"):
        send_obj._client()


def test_put_task_ingestion_isolates_historical_broken_channel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """历史失效通道（如缺失配方的 voice）不阻断正常通道（feishu）及总开关启用，但新增/显式启用失效通道仍被 400 拒绝。"""
    from fastapi import HTTPException

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    cfg_path = tmp_path / ".frago" / "config.json"
    monkeypatch.setattr(config_manager, "CONFIG_PATH", cfg_path)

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
                ),
                TaskIngestionChannel(
                    name="voice",
                    poll_recipe="voice_input_stream",
                    notify_recipe="voice_reply_tts",
                    poll_interval_seconds=120,
                    poll_timeout_seconds=20,
                    mode="poll",
                    enabled=False,
                ),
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
            reloaded_calls.append({"enabled": enabled, "channels": [c.name for c in channels]})
            return {"running": enabled, "active_channels": [c.name for c in channels]}

    set_ingestion_scheduler(_FakeScheduler())  # type: ignore[arg-type]
    try:
        # 1. 点击全局「启用」：携带存量失效通道 voice，不阻断 feishu 启用与热重载，且调度器跳过 voice
        payload_enable = TaskIngestionConfigDTO(
            enabled=True,
            channels=[
                TaskIngestionChannelDTO(
                    name="feishu",
                    poll_recipe="feishu_stream_messages",
                    notify_recipe="feishu_send_message",
                    poll_interval_seconds=10,
                    poll_timeout_seconds=20,
                ),
                TaskIngestionChannelDTO(
                    name="voice",
                    poll_recipe="voice_input_stream",
                    notify_recipe="voice_reply_tts",
                    poll_interval_seconds=120,
                    poll_timeout_seconds=20,
                ),
            ],
        )
        resp = asyncio.run(put_task_ingestion(payload_enable))
        assert resp.status == "ok"
        assert resp.requires_restart is False
        assert "voice" in resp.message
        assert reloaded_calls == [{"enabled": True, "channels": ["feishu"]}]

        # 2. 显式启用失效通道 voice（enabled: False -> True）仍应被 400 拒绝
        payload_enable_broken = TaskIngestionConfigDTO(
            enabled=True,
            channels=[
                TaskIngestionChannelDTO(
                    name="feishu",
                    poll_recipe="feishu_stream_messages",
                    notify_recipe="feishu_send_message",
                    poll_interval_seconds=10,
                    poll_timeout_seconds=20,
                ),
                TaskIngestionChannelDTO(
                    name="voice",
                    poll_recipe="voice_input_stream",
                    notify_recipe="voice_reply_tts",
                    poll_interval_seconds=120,
                    poll_timeout_seconds=20,
                    enabled=True,
                ),
            ],
        )
        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(put_task_ingestion(payload_enable_broken))
        assert exc_info.value.status_code == 400
        assert "voice_input_stream" in str(exc_info.value.detail)

        # 3. 新增一个配方不存在的新通道仍应被 400 拒绝
        payload_add_broken = TaskIngestionConfigDTO(
            enabled=True,
            channels=[
                TaskIngestionChannelDTO(
                    name="feishu",
                    poll_recipe="feishu_stream_messages",
                    notify_recipe="feishu_send_message",
                    poll_interval_seconds=10,
                    poll_timeout_seconds=20,
                ),
                TaskIngestionChannelDTO(
                    name="new_bad",
                    poll_recipe="nonexistent_recipe_xyz",
                    notify_recipe="feishu_send_message",
                    poll_interval_seconds=30,
                    poll_timeout_seconds=20,
                ),
            ],
        )
        with pytest.raises(HTTPException) as exc_info2:
            asyncio.run(put_task_ingestion(payload_add_broken))
        assert exc_info2.value.status_code == 400
        assert "nonexistent_recipe_xyz" in str(exc_info2.value.detail)
    finally:
        set_ingestion_scheduler(None)


def test_feishu_stream_directory_live_sync_backup_prune_and_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证 mode_directory 实时拉取当前应用群列表、备份清理旧组织残留，以及拉取失败时降级保底。"""
    import sys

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

    stream_src = (bundled_root / "feishu_stream_messages" / "recipe.py").read_text(encoding="utf-8")
    stream_ns: dict[str, Any] = {"__name__": "feishu_stream_dir_live_test"}
    exec(compile(stream_src.replace("\nFeishuStreamMessages.main()\n", "\n"), "stream.py", "exec"), stream_ns)
    StreamCls = stream_ns["FeishuStreamMessages"]

    class _MemStore:
        def __init__(self) -> None:
            self.files: dict[str, Any] = {}

        def read_json(self, name: str, default: Any = None) -> Any:
            return self.files.get(name, default)

        def write_json(self, data: Any, name: str) -> None:
            self.files[name] = data

    mem = _MemStore()
    # 旧组织残留账本（无 app_id 标记）
    mem.files["directory.json"] = {
        "chats": [
            {"chat_id": "oc_old_org_1", "name": "BOSS直聘", "chat_type": "group"},
            {"chat_id": "oc_old_org_2", "name": "LORD", "chat_type": "group"},
        ],
        "senders": [{"sender_id": "ou_old_user", "chat_ids": ["oc_old_org_1"], "last_seen": "2026-11-01"}],
    }

    _TestStream = type("_TestStream", (StreamCls,), {"store": property(lambda self: mem)})
    obj = object.__new__(_TestStream)
    obj.name = "feishu_stream_messages"
    obj.params = {}
    obj.warnings = []

    monkeypatch.setenv("FRAGO_RECIPE_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("FRAGO_SECRETS", json.dumps({"app_id": "cli_new_org", "app_secret": "sec_new"}))
    obj._fetch_live_chats = lambda aid, sec: [
        {"chat_id": "oc_new_1", "name": "蔡佳", "chat_type": "group"},
        {"chat_id": "oc_new_2", "name": "研发新群", "chat_type": "group"},
    ]

    res = obj.mode_directory()
    assert res["source"] == "live"
    assert res["app_id"] == "cli_new_org"
    assert res["pruned_legacy_count"] == 2
    assert res["backup_file"].startswith("directory.legacy.")
    assert res["backup_file"] in mem.files
    assert [c["chat_id"] for c in res["chats"]] == ["oc_new_2", "oc_new_1"] or {
        c["chat_id"] for c in res["chats"]
    } == {"oc_new_1", "oc_new_2"}
    assert "oc_old_org_1" not in {c["chat_id"] for c in res["chats"]}
    assert mem.files["directory.json"]["app_id"] == "cli_new_org"

    # 同一 app_id 下保留已有 1v1 p2p 会话
    mem.files["directory.json"]["chats"].append(
        {"chat_id": "oc_p2p_1", "name": "私聊:abc", "chat_type": "p2p", "open_id": "ou_me"}
    )
    res2 = obj.mode_directory()
    assert "oc_p2p_1" in {c["chat_id"] for c in res2["chats"]}

    # 飞书 API 异常时降级读本地账本，不清空数据
    def _boom(aid: str, sec: str) -> list[dict]:
        raise RuntimeError("network down")

    obj._fetch_live_chats = _boom
    res3 = obj.mode_directory()
    assert res3["source"] == "cache_fallback"
    assert {c["chat_id"] for c in res3["chats"]} == {"oc_new_1", "oc_new_2", "oc_p2p_1"}


def test_multi_bot_secret_profile_isolation_and_console_crud(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证多鉴权密钥槽位隔离（runner + RecipeSecretsService + TaskLifecycle + 调度器定向重启）。"""
    from frago.recipes.runner import RecipeRunner
    from frago.server.services.task_lifecycle import TaskLifecycle

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    secrets_file = tmp_path / ".frago" / "recipes.local.json"
    monkeypatch.setattr(RecipeSecretsService, "SECRETS_PATH", secrets_file)
    cfg_path = tmp_path / ".frago" / "config.json"
    monkeypatch.setattr(config_manager, "CONFIG_PATH", cfg_path)
    monkeypatch.setattr("frago.server.services.task_lifecycle.CONFIG_FILE", cfg_path)

    reg = RecipeRegistry()
    reg.scan()
    monkeypatch.setattr("frago.recipes.registry.get_registry", lambda: reg)

    # 1. 写入默认槽位与独立槽位 pm_bot，验证零串信与脱敏
    assert RecipeSecretsService.update_recipe_secrets(
        "feishu_stream_messages", {"app_id": "cli_default", "app_secret": "sec_default"}
    )["status"] == "ok"
    assert RecipeSecretsService.update_recipe_secrets(
        "feishu_stream_messages",
        {"app_id": "cli_pm", "app_secret": "sec_pm"},
        profile="pm_bot",
    )["status"] == "ok"
    assert RecipeSecretsService.update_recipe_secrets(
        "feishu_send_message",
        {"app_id": "cli_pm", "app_secret": "sec_pm"},
        profile="pm_bot",
    )["status"] == "ok"

    # Runner 解析两个槽位互不串信
    runner = RecipeRunner()
    schema = {"app_id": {"required": True}, "app_secret": {"required": True}}
    assert runner._resolve_secrets("feishu_stream_messages", schema) == {
        "app_id": "cli_default",
        "app_secret": "sec_default",
    }
    assert runner._resolve_secrets("feishu_stream_messages", schema, secret_profile="pm_bot") == {
        "app_id": "cli_pm",
        "app_secret": "sec_pm",
    }

    # 2. TaskLifecycle 出站按通道名解析出各自的 (notify_recipe, secret_profile)
    cfg = Config(
        task_ingestion=TaskIngestionConfig(
            enabled=True,
            channels=[
                TaskIngestionChannel(
                    name="feishu",
                    poll_recipe="feishu_stream_messages",
                    notify_recipe="feishu_send_message",
                    mode="stream",
                    enabled=True,
                    default_employee_id="personal-assistant",
                ),
                TaskIngestionChannel(
                    name="feishu:pm_bot",
                    poll_recipe="feishu_stream_messages",
                    notify_recipe="feishu_send_message",
                    mode="stream",
                    enabled=True,
                    secret_profile="pm_bot",
                    default_employee_id="frago-pm",
                ),
            ],
        )
    )
    config_manager.save_config(cfg)
    assert TaskLifecycle._resolve_channel_delivery("feishu") == ("feishu_send_message", None)
    assert TaskLifecycle._resolve_channel_delivery("feishu:pm_bot") == ("feishu_send_message", "pm_bot")

    # 3. 调度器定向重启：仅重启匹配 secret_profile 的流通道
    async def _check_sched() -> None:
        started: list[str] = []

        class _TestSched(IngestionScheduler):
            async def _stream_loop(self, ch: ChannelConfig) -> None:
                started.append(ch.name)
                await self._stop_event.wait()

        sched = _TestSched(channels=[])
        chs = [ChannelConfig(**c.model_dump()) for c in cfg.task_ingestion.channels]
        await sched.reload(enabled=True, channels=chs)
        await asyncio.sleep(0.02)
        assert sorted(started) == ["feishu", "feishu:pm_bot"]

        restarted = await sched.restart_recipe_streams("feishu_stream_messages", secret_profile="pm_bot")
        await asyncio.sleep(0.02)
        assert restarted == ["feishu:pm_bot"]
        await sched.reload(enabled=False, channels=chs)

    asyncio.run(_check_sched())

    # 4. 删除 pm_bot 密钥槽位不影响默认槽位
    del_res = RecipeSecretsService.delete_recipe_secrets("feishu_stream_messages", profile="pm_bot")
    assert del_res["status"] == "ok" and del_res["removed"] is True
    assert RecipeSecretsService.get_recipe_secrets("feishu_stream_messages", profile="pm_bot")["fields"][0]["has_value"] is False
    assert RecipeSecretsService.get_recipe_secrets("feishu_stream_messages")["fields"][0]["has_value"] is True


@pytest.mark.parametrize(
    ("days", "expected_days", "via_console"),
    [(None, None, False), ("max", None, False), ("all", None, False),
     ("0", None, False), (0, None, False), ("7", 7, False),
     (7, 7, False), (7, 7, True)],
)
def test_feishu_read_group_messages_max_window_and_per_chat_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, days: int | str | None, expected_days: int | None, via_console: bool
) -> None:
    """验证 read_group_messages 按飞书最大时间窗拉取全部已在群消息、单群权限报错不阻断其他群并落盘快照。"""
    import sys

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

    stream_src = (bundled_root / "feishu_stream_messages" / "recipe.py").read_text(encoding="utf-8")
    stream_ns: dict[str, Any] = {"__name__": "feishu_read_group_msgs_test"}
    exec(compile(stream_src.replace("\nFeishuStreamMessages.main()\n", "\n"), "stream.py", "exec"), stream_ns)
    StreamCls = stream_ns["FeishuStreamMessages"]

    class _MemStore:
        def __init__(self, root: Path) -> None:
            self._root = root
            self.files: dict[str, Any] = {}

        def path(self, name: str) -> Path:
            return self._root / name

        def write_json(self, data: Any, name: str) -> None:
            self.files[name] = data

    mem = _MemStore(tmp_path)
    _TestStream = type("_TestStream", (StreamCls,), {"store": property(lambda self: mem)})
    obj = object.__new__(_TestStream)
    obj.name = "feishu_stream_messages"
    from frago.recipes.metadata import parse_metadata_file, validate_params

    params: dict[str, Any] = {"mode": "read_group_messages"}
    if days is not None:
        params["days"] = days
    metadata = parse_metadata_file(bundled_root / "feishu_stream_messages" / "recipe.md")
    obj.params = params
    obj.warnings = []

    monkeypatch.setenv("FRAGO_SECRETS", json.dumps({"app_id": "cli_test", "app_secret": "sec_test"}))
    obj._fetch_tenant_token = lambda aid, sec: "t-token"
    obj._fetch_live_chats = lambda aid, sec, token="": [
        {"chat_id": "oc_ok", "name": "研发群", "chat_type": "group"},
        {"chat_id": "oc_denied", "name": "无权限群", "chat_type": "group"},
    ]

    def _fake_fetch(**kw: Any) -> tuple[list[dict[str, Any]], bool]:
        if kw["chat_id"] == "oc_denied":
            raise RuntimeError("code=99991672 missing im:message.group_msg")
        if expected_days is None:
            assert kw["start_time"] == ""
        else:
            assert int(kw["end_time"]) - int(kw["start_time"]) == expected_days * 86400
        return (
            [
                {
                    "message_id": "om_1",
                    "create_time": "1796440000000",
                    "create_time_iso": "2026-12-05T03:06:40+00:00",
                    "sender_id": "ou_u1",
                    "sender_type": "user",
                    "msg_type": "text",
                    "text": "hello group",
                    "parent_id": "",
                    "root_id": "",
                }
            ],
            False,
        )

    obj._fetch_chat_messages = _fake_fetch
    if via_console:
        console_path = bundled_root / "feishu_console" / "recipe.py"
        console_ns: dict[str, Any] = {"__name__": "feishu_console_history_test"}
        source = console_path.read_text(encoding="utf-8").replace("\nFeishuConsole.main()\n", "\n")
        exec(compile(source, str(console_path), "exec"), console_ns)
        console = object.__new__(console_ns["FeishuConsole"])
        console.params = params

        def _ask(recipe, mode, params, timeout):
            assert (recipe, mode) == ("feishu_stream_messages", "read_group_messages")
            obj.params = {"mode": mode, **params}
            validate_params(metadata, obj.params)
            return obj.mode_read_group_messages()

        console.ask = _ask
        res = console.mode_read_group_messages()
    else:
        validate_params(metadata, params)
        res = obj.mode_read_group_messages()
    assert res["source"] == "live"
    assert res["window"] == (f"last_{expected_days}_days" if expected_days else "feishu_max")
    assert res["group_count"] == 2
    assert res["total_messages"] == 1
    assert res["error_count"] == 1
    assert "group_messages_latest.json" in mem.files
    assert res["groups"][0]["messages"][0]["text"] == "hello group"
    assert "im:message.group_msg" in res["groups"][1]["error"]


def test_feishu_history_fractional_days_are_not_truncated(monkeypatch: pytest.MonkeyPatch) -> None:
    from frago.recipes.metadata import parse_metadata_file, validate_params

    src = Path(__file__).resolve().parents[3] / "src" / "frago"
    recipe = src / "resources" / "recipes" / "atomic" / "system" / "feishu_stream_messages"
    monkeypatch.syspath_prepend(str(src / "recipes" / "runtime"))
    from frago_recipe import RecipeFailed

    namespace: dict[str, Any] = {"__name__": "feishu_history_fraction_test"}
    source = (recipe / "recipe.py").read_text(encoding="utf-8").replace("\nFeishuStreamMessages.main()\n", "\n")
    exec(compile(source, str(recipe / "recipe.py"), "exec"), namespace)
    obj = object.__new__(namespace["FeishuStreamMessages"])
    obj.name = "feishu_stream_messages"
    obj.params = {"mode": "read_group_messages", "days": 1.5}
    obj._load_credentials = lambda: ("synthetic", "synthetic")
    obj._fetch_tenant_token = lambda *_: pytest.fail("invalid days must not start a request")
    validate_params(parse_metadata_file(recipe / "recipe.md"), obj.params)
    with pytest.raises(RecipeFailed, match="days"):
        obj.mode_read_group_messages()


def test_feishu_channel_session_registered_as_channel_origin_not_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """外部渠道（飞书）常驻会话登记为 origin='channel'（非 worker）并绑定数字员工，真 worker 仍保持隐藏。"""
    from frago.server.services.pa_tmux_runner import PaTmuxRunner
    from frago.session.service import SessionOntologyService
    from frago.session.store import SessionOntologyStore

    store = SessionOntologyStore(
        store_path=tmp_path / "sessions.json",
        legacy_ledger_path=tmp_path / "launches.json",
    )
    svc = SessionOntologyService(store=store)
    monkeypatch.setattr("frago.session.service.SessionOntologyService", lambda *a, **kw: svc)

    # 1. 飞书通道会话登记：应写入 origin='channel'、is_worker=False 与归属 employee_id
    sid = PaTmuxRunner._register_channel_session(
        "feishu:oc_test_group_001",
        agent_kernel="claude",
        cwd=str(tmp_path),
        employee_id="personal-assistant",
    )
    assert sid is not None
    rec = store.get(sid)
    assert rec is not None
    assert rec.origin == "channel"
    assert rec.is_worker is False
    assert rec.employee_id == "personal-assistant"

    # 2. 若旧记录曾被误标成 worker，重复登记也能纠正回 channel 并绑定新员工
    rec.origin = "worker"
    rec.is_worker = True
    store.save(rec)
    PaTmuxRunner._register_channel_session(
        "feishu:oc_test_group_001",
        agent_kernel="claude",
        cwd=str(tmp_path),
        employee_id="client-custom-assistant",
    )
    healed = store.get(sid)
    assert healed is not None
    assert healed.origin == "channel"
    assert healed.is_worker is False
    assert healed.employee_id == "client-custom-assistant"

    # 3. 真正的后台子任务 worker 仍保持 origin='worker' 与 is_worker=True
    svc.launch_agent_session(
        session_id="worker-sid-001",
        agent_kernel="claude",
        origin="worker",
        is_worker=True,
        parent_session_id=sid,
        cwd=str(tmp_path),
    )
    worker_rec = store.get("worker-sid-001")
    assert worker_rec is not None
    assert worker_rec.origin == "worker"
    assert worker_rec.is_worker is True


def test_feishu_bare_mention_not_dropped_and_prompt_includes_group_context_hint(
    tmp_path: Path,
) -> None:
    """飞书仅 @ 无正文消息不能丢弃；且每条飞书 prompt 都必须带本群信息与按需获取最近部分上下文的方法提示。"""
    import sys
    import types

    from frago.server.services.primary.rendering import format_queue_messages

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

    stream_src = (bundled_root / "feishu_stream_messages" / "recipe.py").read_text(encoding="utf-8")
    stream_ns: dict[str, Any] = {"__name__": "feishu_bare_mention_test"}
    exec(compile(stream_src.replace("\nFeishuStreamMessages.main()\n", "\n"), "stream.py", "exec"), stream_ns)
    StreamCls = stream_ns["FeishuStreamMessages"]

    rec = object.__new__(StreamCls)
    rec.name = "feishu_stream_messages"
    rec.params = {"secret_profile": "ops_bot"}
    rec.warnings = []
    rec._bot_open_id = "ou_bot_self"
    rec._p2p_policy = dict(stream_ns["DEFAULT_P2P_POLICY"])
    rec._chat_bindings = {}
    rec._chat_name = lambda cid: "产品研发群"
    rec._record = lambda *a, **kw: None
    rec._react = lambda *a, **kw: None
    rec._quoted_text = lambda pid: "前文：请确认下周发布排期"
    rec.log = lambda *a, **kw: None

    sent_payloads: list[dict] = []
    rec._send = lambda payload: sent_payloads.append(payload)

    def _make_event(msg_id: str, text: str, *, parent_id: str | None = None):
        mention = types.SimpleNamespace(
            key="@_user_1",
            id=types.SimpleNamespace(open_id="ou_bot_self", union_id=None, user_id=None),
            name="Frago",
        )
        msg = types.SimpleNamespace(
            message_id=msg_id,
            chat_id="oc_group_alpha",
            chat_type="group",
            create_time="1733380000000",
            message_type="text",
            content=json.dumps({"text": text}),
            mentions=[mention],
            parent_id=parent_id,
        )
        sender = types.SimpleNamespace(
            sender_id=types.SimpleNamespace(open_id="ou_human_1"),
            sender_type="user",
        )
        return types.SimpleNamespace(event=types.SimpleNamespace(message=msg, sender=sender))

    # 1. 仅 @机器人，无任何正文 -> 必须放行，不能静默丢弃
    rec._handle(_make_event("om_bare_1", "@_user_1   "))
    assert len(sent_payloads) == 1
    p1 = sent_payloads[0]
    assert p1["id"] == "om_bare_1"
    assert "仅 @ 了你" in p1["prompt"]
    assert p1["reply_context"]["chat_id"] == "oc_group_alpha"
    assert p1["reply_context"]["chat_name"] == "产品研发群"
    assert p1["reply_context"]["bare_mention"] is True
    assert p1["reply_context"]["secret_profile"] == "ops_bot"

    # 2. 引用前文 + 仅 @机器人 -> 必须同时保留 <quoted_message> 与纯 @ 提示
    rec._handle(_make_event("om_bare_2", "@_user_1", parent_id="om_prev_0"))
    assert len(sent_payloads) == 2
    p2 = sent_payloads[1]
    assert "<quoted_message>前文：请确认下周发布排期</quoted_message>" in p2["prompt"]
    assert "仅 @ 了你" in p2["prompt"]

    # 3. 拼装成喂给 PA 的队列 prompt：无论纯 @ 还是常规消息，每条都必须包含「本群信息」与「按需取最近部分上下文」命令
    rendered_bare = format_queue_messages(
        types.SimpleNamespace(_schedule_msg_map={}),
        [
            {
                "type": "user_message",
                "channel": "feishu",
                "channel_message_id": p1["id"],
                "prompt": p1["prompt"],
                "reply_context": p1["reply_context"],
                "received_at": "2026-12-05 15:20:00",
            }
        ],
    )
    assert "[本群信息] 群名: 产品研发群 | chat_id: oc_group_alpha | secret_profile: ops_bot" in rendered_bare
    assert "[获取本群上下文]" in rendered_bare
    assert '"mode":"read_group_messages"' in rendered_bare
    assert '"chat_id":"oc_group_alpha"' in rendered_bare
    assert '"page_size":20' in rendered_bare
    assert '"max_pages_per_chat":1' in rendered_bare
    assert '"save_snapshot":false' in rendered_bare
    assert '"secret_profile":"ops_bot"' in rendered_bare

    rendered_normal = format_queue_messages(
        types.SimpleNamespace(_schedule_msg_map={}),
        [
            {
                "type": "user_message",
                "channel": "feishu",
                "channel_message_id": "om_norm_1",
                "prompt": "帮我总结刚才讨论的结论",
                "reply_context": {
                    "chat_id": "oc_group_alpha",
                    "chat_name": "产品研发群",
                    "chat_type": "group",
                },
                "received_at": "2026-12-05 15:21:00",
            }
        ],
    )
    assert "[本群信息] 群名: 产品研发群 | chat_id: oc_group_alpha" in rendered_normal
    assert "[获取本群上下文]" in rendered_normal
    assert '"page_size":20' in rendered_normal
    assert '"max_pages_per_chat":1' in rendered_normal


def test_second_feishu_bot_channel_derives_isolated_conv_key_and_resolves_channel() -> None:
    """第二个飞书机器人通道名（feishu:<profile>）必须正常派生独立 conv_key，不得落入 fallback。"""
    from frago.server.services.routing.conv_key import channel_from_conv_key
    from frago.server.services.routing.thread_classifier import classify

    res_bot1 = classify(
        channel="feishu",
        reply_context={"chat_id": "oc_shared_group"},
    )
    res_bot2 = classify(
        channel="feishu:cli_aa86cd97a4b81ccb",
        reply_context={"chat_id": "oc_shared_group"},
    )
    assert res_bot1.layer == "L0"
    assert res_bot1.conv_key == "feishu:oc_shared_group"

    assert res_bot2.layer == "L0"
    assert res_bot2.conv_key == "feishu:cli_aa86cd97a4b81ccb:oc_shared_group"
    assert res_bot2.conv_key != res_bot1.conv_key

    # L1 parent_message_id 兜底同样识别 feishu:<profile>
    res_l1 = classify(
        channel="feishu:cli_aa86cd97a4b81ccb",
        reply_context={"parent_message_id": "om_parent_001"},
    )
    assert res_l1.layer == "L1"
    assert res_l1.conv_key == "feishu:cli_aa86cd97a4b81ccb:ref:om_parent_001"

    # 从 conv_key 还原完整通道名不截断 profile
    assert (
        channel_from_conv_key("feishu:cli_aa86cd97a4b81ccb:oc_shared_group")
        == "feishu:cli_aa86cd97a4b81ccb"
    )
    assert channel_from_conv_key("feishu:oc_shared_group") == "feishu"
    assert (
        channel_from_conv_key(
            "feishu:cli_aa86cd97a4b81ccb:oc_shared_group",
            known_channels=["feishu", "feishu:cli_aa86cd97a4b81ccb"],
        )
        == "feishu:cli_aa86cd97a4b81ccb"
    )


def test_feishu_reply_guide_rendered_outside_msg_once_and_not_for_other_channels() -> None:
    """飞书消息批次在 <msg> 外层注入一次精简「飞书回复须知」，非飞书与空批次不注入。"""
    import types

    from frago.server.services.primary.rendering import format_queue_messages

    svc = types.SimpleNamespace(_schedule_msg_map={})

    # 1. 多条飞书消息合并批次：须知出现在 <msg> 之前，且整批只出现一次
    rendered_feishu = format_queue_messages(
        svc,
        [
            {
                "type": "user_message",
                "channel": "feishu:cli_aa86cd97a4b81ccb",
                "channel_message_id": "om_1",
                "prompt": "帮我整理刚才讨论的内容发个文档",
                "reply_context": {
                    "chat_id": "oc_group_1",
                    "chat_name": "项目协作群",
                    "chat_type": "group",
                    "secret_profile": "cli_aa86cd97a4b81ccb",
                },
                "received_at": "2026-12-05 19:10:00",
            },
            {
                "type": "user_message",
                "channel": "feishu:cli_aa86cd97a4b81ccb",
                "channel_message_id": "om_2",
                "prompt": "（用户仅 @ 了你，未附带新正文，请结合本群最近上下文理解前文讨论并回复）",
                "reply_context": {
                    "chat_id": "oc_group_1",
                    "chat_name": "项目协作群",
                    "chat_type": "group",
                    "secret_profile": "cli_aa86cd97a4b81ccb",
                },
                "received_at": "2026-12-05 19:10:05",
            },
        ],
    )
    assert rendered_feishu.count("[飞书回复须知]") == 1
    guide_pos = rendered_feishu.index("[飞书回复须知]")
    first_msg_pos = rendered_feishu.index("<msg ")
    assert guide_pos < first_msg_pos
    assert "frago agent attach" in rendered_feishu
    assert "frago reply" in rendered_feishu
    assert "feishu_send_message" not in rendered_feishu
    assert "Card 2.0" in rendered_feishu
    assert "feishu_group_doc" in rendered_feishu
    assert "何时查上下文" in rendered_feishu
    assert "只能发送纯文本" not in rendered_feishu
    assert "无法渲染交互卡" not in rendered_feishu

    # 2. 非飞书通道不注入飞书回复须知
    rendered_email = format_queue_messages(
        svc,
        [
            {
                "type": "user_message",
                "channel": "email",
                "channel_message_id": "em_1",
                "prompt": "查收周报",
                "reply_context": {"sender_id": "alice@example.com"},
                "received_at": "2026-12-05 19:11:00",
            }
        ],
    )
    assert "[飞书回复须知]" not in rendered_email
    assert "查收周报" in rendered_email

    # 3. 空消息列表不注入飞书回复须知
    rendered_empty = format_queue_messages(svc, [])
    assert "[飞书回复须知]" not in rendered_empty



