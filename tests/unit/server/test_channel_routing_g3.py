"""G3 入站多内核常驻会话、渠道绑定路由与热重载单测。"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from frago.agent_driver.tmux_session import TurnResult
from frago.cli.channel_commands import channel_group
from frago.employee.store import EmployeePostRecord, save_post
from frago.init import config_manager, profile_manager
from frago.init.models import ChannelSessionBinding, Config, TaskIngestionChannel
from frago.init.profile_manager import (
    KIND_ENDPOINT,
    KIND_VENDOR_CLI,
    APIProfile,
    ProfileStore,
)
from frago.server.app import create_app
from frago.server.services import coreagent_runner
from frago.server.services.ingestion.scheduler import ChannelConfig
from frago.server.services.pa_tmux_runner import PaTmuxRunner
from frago.server.services.primary import dispatcher as pa_dispatcher
from frago.server.services.primary import lifecycle as pa_lifecycle
from frago.server.services.primary import rotation as pa_rotation
from frago.server.services.primary import watcher as pa_watcher
from frago.server.services.primary_agent_service import PrimaryAgentService
from frago.server.services.routing import channel_route_resolver as resolver_mod
from frago.server.services.routing.channel_route_resolver import (
    ChannelRouteResolver,
    core_session_id_for_conv,
    get_channel_route_resolver,
)


@pytest.fixture
def isolated_g3_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    frago_home = tmp_path / "frago_home"
    frago_home.mkdir(parents=True, exist_ok=True)
    emp_dir = frago_home / "employees"
    emp_dir.mkdir(parents=True, exist_ok=True)
    token_file = tmp_path / "server-token"
    token_file.write_text("g3-test-token\n", encoding="utf-8")

    monkeypatch.setenv("FRAGO_HOME", str(frago_home))
    monkeypatch.setenv("FRAGO_EMPLOYEES_DIR", str(emp_dir))
    monkeypatch.setenv("FRAGO_TOKEN_FILE", str(token_file))
    monkeypatch.setenv("FRAGO_BUS_TOKEN", "g3-test-token")
    monkeypatch.setattr(config_manager, "CONFIG_PATH", frago_home / "config.json")
    monkeypatch.setattr(profile_manager, "PROFILES_PATH", frago_home / "profiles.json")
    monkeypatch.setattr(resolver_mod, "_default_resolver", None)

    store = ProfileStore(
        active_profile_id="p-ds",
        worker_profile_id="p-ds",
        profiles=[
            APIProfile(
                id="p-ds",
                name="DeepSeek-V3",
                kind=KIND_ENDPOINT,
                endpoint_type="deepseek",
                api_key="sk-secret-g3-123456",
                url="https://api.deepseek.com/anthropic",
                default_model="deepseek-chat",
            ),
            APIProfile(
                id="p-agy",
                name="AGY-Account",
                kind=KIND_VENDOR_CLI,
                endpoint_type="vendor_cli",
                agent_type="agy",
                default_model="gemini-3-pro",
            ),
        ],
    )
    profile_manager.save_profiles(store)

    cwd_ops = tmp_path / "work_ops"
    cwd_dev = tmp_path / "work_dev"
    cwd_ops.mkdir()
    cwd_dev.mkdir()

    save_post(
        EmployeePostRecord(
            member_post_id="ops-bot",
            title="运维专员",
            agent_kernel="coreagent",
            work_scope="处理告警巡检",
            cwd=str(cwd_ops),
            skills=["how-to-add-skill"],
        )
    )
    save_post(
        EmployeePostRecord(
            member_post_id="dev-bot",
            title="研发助手",
            agent_kernel="codex",
            work_scope="协助代码审查",
            cwd=str(cwd_dev),
            skills=[],
        )
    )

    cfg = Config()
    cfg.task_ingestion.enabled = True
    cfg.task_ingestion.channels = [
        TaskIngestionChannel(
            name="feishu",
            poll_recipe="feishu_check_messages",
            notify_recipe="feishu_reply",
        ),
    ]
    config_manager.save_config(cfg)

    return {
        "frago_home": frago_home,
        "cwd_ops": str(cwd_ops),
        "cwd_dev": str(cwd_dev),
        "token": "g3-test-token",
    }


def test_route_priority_order_and_cli_prefix(isolated_g3_env: dict[str, Any]) -> None:
    """优先级：conv_key > chat_id > sender_id > channel_default > fallback；cli 携带渠道前缀复用同绑定。"""
    resolver = get_channel_route_resolver()
    resolver.update_channel_bindings(
        "feishu",
        default_employee_id="ops-bot",
        default_agent_kernel="coreagent",
        default_profile_id="p-ds",
        bindings=[
            {
                "match_sender_id": "ou_sender_1",
                "employee_id": "dev-bot",
                "agent_kernel": "codex",
            },
            {
                "match_chat_id": "oc_chat_1",
                "employee_id": "ops-bot",
                "agent_kernel": "opencode",
                "profile_id": "p-ds",
            },
            {
                "match_conv_key": "feishu:group:oc_chat_1",
                "employee_id": "dev-bot",
                "agent_kernel": "coreagent",
                "profile_id": "p-ds",
            },
            {
                "match_conv_key": "feishu:disabled",
                "employee_id": "ops-bot",
                "agent_kernel": "agy",
                "enabled": False,
            },
        ],
    )

    # 1. conv_key 最高优先级（即使同时满足 chat_id 和 sender_id）
    r_conv = resolver.resolve(
        "feishu",
        "feishu:group:oc_chat_1",
        {"chat_id": "oc_chat_1", "sender_id": "ou_sender_1"},
    )
    assert r_conv.matched_by == "conv_key"
    assert r_conv.employee_id == "dev-bot"
    assert r_conv.agent_kernel == "coreagent"
    assert r_conv.env["FRAGO_AGENT_ROLE"] == "employee"
    assert r_conv.env["FRAGO_EMPLOYEE_ID"] == "dev-bot"
    assert r_conv.env["FRAGO_CONV_KEY"] == "feishu:group:oc_chat_1"
    assert r_conv.env["FRAGO_SESSION_ORIGIN"] == "channel"

    # WebUI PA tab (channel="cli") 发送同 conv_key 保持完全一致的员工/内核/指纹
    r_cli_pa = resolver.resolve("cli", "feishu:group:oc_chat_1", {})
    assert r_cli_pa.fingerprint == r_conv.fingerprint
    assert r_cli_pa.employee_id == "dev-bot"
    assert r_cli_pa.agent_kernel == "coreagent"

    # 2. chat_id 次优先级
    r_chat = resolver.resolve(
        "feishu",
        "feishu:group:other",
        {"chat_id": "oc_chat_1", "sender_id": "ou_sender_1"},
    )
    assert r_chat.matched_by == "chat_id"
    assert r_chat.employee_id == "ops-bot"
    assert r_chat.agent_kernel == "opencode"
    assert r_chat.model == "deepseek-chat"

    # 3. sender_id 第三优先级
    r_sender = resolver.resolve(
        "feishu",
        "feishu:p2p:ou_sender_1",
        {"chat_id": "oc_other", "sender_id": "ou_sender_1"},
    )
    assert r_sender.matched_by == "sender_id"
    assert r_sender.employee_id == "dev-bot"
    assert r_sender.agent_kernel == "codex"
    assert r_sender.cwd == isolated_g3_env["cwd_dev"]

    # 4. channel_default（包括被禁用的绑定跳过后落到 channel_default）
    r_def = resolver.resolve("feishu", "feishu:disabled", {})
    assert r_def.matched_by == "channel_default"
    assert r_def.employee_id == "ops-bot"
    assert r_def.agent_kernel == "coreagent"
    assert r_def.kernel_profile_id == "p-ds"


def test_zero_config_fallback_without_claude(
    isolated_g3_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """零配置且本机未安装 claude 时，按 resolve_agent_core 自动回退到 coreagent，不硬编码 claude。"""
    monkeypatch.setattr(
        "frago.init.agent_core.core_installed",
        lambda k: k == "coreagent",
    )
    monkeypatch.setattr(
        resolver_mod,
        "core_installed",
        lambda k: k == "coreagent",
    )
    monkeypatch.setattr(
        "frago.init.agent_core.resolve_agent_core",
        lambda pref: ("coreagent", "fallback") if pref != "coreagent" else ("coreagent", None),
    )
    monkeypatch.setattr(
        resolver_mod,
        "resolve_agent_core",
        lambda pref: ("coreagent", "fallback") if pref != "coreagent" else ("coreagent", None),
    )

    resolver = ChannelRouteResolver()
    r = resolver.resolve("feishu", "feishu:p2p:ou_new", {"open_id": "ou_new"})
    assert r.matched_by == "fallback"
    assert r.agent_kernel == "coreagent"
    assert r.employee_id is None
    assert r.env["FRAGO_AGENT_ROLE"] == "primary"
    assert r.env["FRAGO_SESSION_ORIGIN"] == "channel"


def test_bindings_api_and_cli_validation_and_hot_reload(
    isolated_g3_env: dict[str, Any],
) -> None:
    """GET/PUT /api/channels/{name}/bindings 与 CLI get/set：非法参数返回 400，合法立即热重载。"""
    app = create_app()
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {isolated_g3_env['token']}"}

    # 未鉴权（伪造公网转发头）被拒绝
    unauth = client.get("/api/channels/feishu/bindings", headers={"X-Forwarded-For": "1.2.3.4"})
    assert unauth.status_code == 401

    # 未知渠道 -> 404
    not_found = client.get("/api/channels/unknown_ch/bindings", headers=headers)
    assert not_found.status_code == 404

    # 合法 GET -> 200
    resp_get = client.get("/api/channels/feishu/bindings", headers=headers)
    assert resp_get.status_code == 200
    assert resp_get.json()["channel"] == "feishu"

    # 非法 employee_id -> 400
    bad_emp = client.put(
        "/api/channels/feishu/bindings",
        headers=headers,
        json={"default_employee_id": "no-such-emp", "bindings": []},
    )
    assert bad_emp.status_code == 400

    # 非法 agent_kernel -> 400
    bad_kernel = client.put(
        "/api/channels/feishu/bindings",
        headers=headers,
        json={"default_agent_kernel": "unknown-llm", "bindings": []},
    )
    assert bad_kernel.status_code == 400

    # 不存在或驱动不兼容的 profile_id -> 400
    bad_profile = client.put(
        "/api/channels/feishu/bindings",
        headers=headers,
        json={
            "default_agent_kernel": "codex",
            "default_profile_id": "p-agy",
            "bindings": [],
        },
    )
    assert bad_profile.status_code == 400

    # 合法 PUT -> 200 + 写盘 + reloaded=True + 立即生效
    ok_put = client.put(
        "/api/channels/feishu/bindings",
        headers=headers,
        json={
            "default_employee_id": "ops-bot",
            "default_agent_kernel": "coreagent",
            "default_profile_id": "p-ds",
            "bindings": [
                {
                    "match_chat_id": "oc_vip",
                    "employee_id": "dev-bot",
                    "agent_kernel": "codex",
                }
            ],
        },
    )
    assert ok_put.status_code == 200
    body = ok_put.json()
    assert body["reloaded"] is True
    assert body["default_employee_id"] == "ops-bot"
    assert len(body["bindings"]) == 1

    resolved = get_channel_route_resolver().resolve(
        "feishu", "feishu:group:oc_vip", {"chat_id": "oc_vip"}
    )
    assert resolved.employee_id == "dev-bot"
    assert resolved.agent_kernel == "codex"

    # CLI get/set 同样热重载与校验
    cli_runner = CliRunner()
    res_get = cli_runner.invoke(channel_group, ["bindings", "get", "feishu", "--json"])
    assert res_get.exit_code == 0, res_get.output
    assert json.loads(res_get.output)["default_employee_id"] == "ops-bot"

    res_bad = cli_runner.invoke(
        channel_group,
        ["bindings", "set", "feishu", "--default-employee", "ghost-emp"],
    )
    assert res_bad.exit_code != 0

    res_set = cli_runner.invoke(
        channel_group,
        [
            "bindings",
            "set",
            "feishu",
            "--default-employee",
            "dev-bot",
            "--default-kernel",
            "codex",
            "--default-profile",
            "",
            "--bindings-json",
            "[]",
            "--json",
        ],
    )
    assert res_set.exit_code == 0, res_set.output
    data = json.loads(res_set.output)
    assert data["default_employee_id"] == "dev-bot"
    assert data["default_agent_kernel"] == "codex"
    assert data["bindings"] == []


def test_pa_tmux_runner_multi_kernel_isolation_and_fingerprint_eviction(
    isolated_g3_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """PaTmuxRunner 支持 coreagent 与 tmux 多内核透传，并在指纹变化时驱逐重建。"""
    core_calls: list[dict[str, Any]] = []
    evicted_core: list[str] = []
    running_core: set[str] = set()

    def fake_core_send(
        session_id: str,
        prompt: str,
        *,
        cwd: str,
        profile_id: str | None = None,
        extra_env: dict[str, str] | None = None,
        wait_s: float = 300.0,
    ) -> SimpleNamespace:
        core_calls.append(
            {
                "session_id": session_id,
                "prompt": prompt,
                "cwd": cwd,
                "profile_id": profile_id,
                "extra_env": dict(extra_env or {}),
            }
        )
        running_core.add(session_id)
        return SimpleNamespace(text="coreagent ok")

    monkeypatch.setattr(coreagent_runner, "send", fake_core_send)
    monkeypatch.setattr(coreagent_runner, "running", lambda sid: sid in running_core)
    monkeypatch.setattr(
        coreagent_runner,
        "evict_session",
        lambda sid: evicted_core.append(sid) or (running_core.discard(sid) is None),
    )

    pool_calls: list[dict[str, Any]] = []
    pool_evicts: list[str] = []

    class FakeMultiPool:
        def __init__(self) -> None:
            self._sessions: dict[str, Any] = {}

        def has(self, sid: str) -> bool:
            return sid in self._sessions

        def peek(self, sid: str) -> Any | None:
            return self._sessions.get(sid)

        def active_ids(self) -> list[str]:
            return list(self._sessions.keys())

        def run(
            self,
            prompt: str,
            *,
            agent_type: str,
            session_id: str,
            cwd: str,
            conv_key: str | None = None,
            timeout_s: float | None = None,
            env: dict[str, str] | None = None,
            model: str | None = None,
        ) -> TurnResult:
            pool_calls.append(
                {
                    "prompt": prompt,
                    "agent_type": agent_type,
                    "session_id": session_id,
                    "cwd": cwd,
                    "env": dict(env or {}),
                    "model": model,
                }
            )
            self._sessions[session_id] = SimpleNamespace(
                driver=SimpleNamespace(agent_type=agent_type),
                is_alive=lambda: True,
            )
            return TurnResult(text=f"{agent_type} ok", raw_delta="", status="ok", duration_ms=5)

        def acquire(self, *args: Any, **kwargs: Any) -> Any:
            return None

        def evict(self, sid: str) -> bool:
            pool_evicts.append(sid)
            return self._sessions.pop(sid, None) is not None

        def shutdown(self) -> None:
            self._sessions.clear()

    runner = PaTmuxRunner(pool=FakeMultiPool())  # type: ignore[arg-type]

    # 1. coreagent 绑定执行
    res1 = runner.run(
        "feishu:p2p:ou_1",
        "hello",
        bootstrap="boot-ops",
        agent_type="coreagent",
        cwd=isolated_g3_env["cwd_ops"],
        env={"FRAGO_AGENT_ROLE": "employee", "FRAGO_EMPLOYEE_ID": "ops-bot"},
        profile_id="p-ds",
        employee_id="ops-bot",
        binding_fingerprint="fp-1",
    )
    assert res1.text == "coreagent ok"
    assert len(core_calls) == 1  # 冷启动单轮合拼 bootstrap + prompt
    assert "boot-ops" in core_calls[0]["prompt"] and "hello" in core_calls[0]["prompt"]
    assert core_calls[0]["profile_id"] == "p-ds"
    assert core_calls[0]["extra_env"]["FRAGO_EMPLOYEE_ID"] == "ops-bot"
    assert "feishu:p2p:ou_1" in runner.active_session_keys()

    # 2. 指纹变化 -> 自动驱逐旧 coreagent 并重建为 codex tmux 会话
    res2 = runner.run(
        "feishu:p2p:ou_1",
        "switch now",
        bootstrap="boot-dev",
        agent_type="codex",
        cwd=isolated_g3_env["cwd_dev"],
        env={"FRAGO_AGENT_ROLE": "employee", "FRAGO_EMPLOYEE_ID": "dev-bot"},
        model="gpt-5.4",
        employee_id="dev-bot",
        binding_fingerprint="fp-2",
    )
    assert res2.text == "codex ok"
    expected_core_sid = core_session_id_for_conv("feishu:p2p:ou_1")
    assert expected_core_sid in evicted_core
    assert pool_calls[0]["agent_type"] == "codex"
    assert pool_calls[0]["cwd"] == isolated_g3_env["cwd_dev"]
    assert pool_calls[0]["model"] == "gpt-5.4"
    assert runner.session_meta("feishu:p2p:ou_1")["agent_kernel"] == "codex"


def test_dispatcher_watcher_lifecycle_rotation_and_pa_routes(
    isolated_g3_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """端到端覆盖：热重载驱逐、员工上下文/技能注入、多内核 idle/watcher/evict/compact 与 /api/pa/sessions。"""
    resolver = get_channel_route_resolver()
    resolver.update_channel_bindings(
        "feishu",
        default_employee_id="ops-bot",
        default_agent_kernel="coreagent",
        default_profile_id="p-ds",
        bindings=[
            {
                "match_conv_key": "feishu:group:oc_codex",
                "employee_id": "dev-bot",
                "agent_kernel": "codex",
            }
        ],
    )

    svc = PrimaryAgentService()
    monkeypatch.setattr(PrimaryAgentService, "_instance", svc)

    runner_calls: list[dict[str, Any]] = []
    evicted_keys: list[str] = []

    class FakeRunner:
        def __init__(self) -> None:
            self._coreagent_keys: set[str] = set()
            self._meta: dict[str, dict[str, Any]] = {}
            self._pool = SimpleNamespace(evict_idle=lambda _fn, _t: [])

        def session(self, key: str | None) -> Any | None:
            return None

        def session_meta(self, key: str | None) -> dict[str, Any] | None:
            return self._meta.get(key or "__fallback__")

        def run(self, session_key: str | None, prompt: str, **kwargs: Any) -> TurnResult:
            runner_calls.append({"session_key": session_key, "prompt": prompt, **kwargs})
            if kwargs.get("agent_type") == "coreagent":
                self._coreagent_keys.add(session_key or "__fallback__")
            self._meta[session_key or "__fallback__"] = {
                "agent_kernel": kwargs.get("agent_type"),
                "cwd": kwargs.get("cwd"),
                "employee_id": kwargs.get("employee_id"),
                "profile_id": kwargs.get("profile_id"),
                "core_sid": core_session_id_for_conv(session_key or "__fallback__"),
            }
            if kwargs.get("on_ready"):
                kwargs["on_ready"](session_key)
            return TurnResult(text="dispatched", raw_delta="", status="ok", duration_ms=1)

        def evict(self, session_key: str | None) -> bool:
            k = session_key or "__fallback__"
            evicted_keys.append(k)
            self._coreagent_keys.discard(k)
            self._meta.pop(k, None)
            return True

    fake_runner = FakeRunner()
    svc._pa_tmux_runner = fake_runner
    monkeypatch.setattr(svc, "_build_bootstrap_prompt", lambda **kw: ("<bootstrap/>", "x"))
    monkeypatch.setattr(svc, "_record_warm_conv", lambda tid: None)
    monkeypatch.setattr(svc, "_seed_marker", lambda tid: None)
    monkeypatch.setattr(coreagent_runner, "busy", lambda sid: False)
    monkeypatch.setattr(coreagent_runner, "running", lambda sid: True)

    async def _run_dispatch() -> None:
        await pa_dispatcher.dispatch_group_tmux(
            svc,
            "feishu:p2p:ou_ops",
            [
                {
                    "type": "user_message",
                    "channel": "feishu",
                    "conv_key": "feishu:p2p:ou_ops",
                    "prompt": "check disk",
                    "reply_context": {"open_id": "ou_ops"},
                }
            ],
            "__fallback__",
            "SYS_PROMPT",
        )

    asyncio.run(_run_dispatch())

    assert len(runner_calls) == 1
    c0 = runner_calls[0]
    assert c0["agent_type"] == "coreagent"
    assert c0["cwd"] == isolated_g3_env["cwd_ops"]
    assert c0["employee_id"] == "ops-bot"
    assert c0["env"]["FRAGO_AGENT_ROLE"] == "employee"
    assert c0["env"]["FRAGO_EMPLOYEE_ID"] == "ops-bot"
    assert "how-to-add-skill" in c0["bootstrap"]
    assert "处理告警巡检" in c0["bootstrap"]

    # 热重载改绑 -> 指纹变化自动驱逐旧空闲会话
    old_fp = svc._conv_session_meta["feishu:p2p:ou_ops"]["fingerprint"]
    resolver.update_channel_bindings(
        "feishu",
        default_employee_id="dev-bot",
        default_agent_kernel="codex",
        bindings=[],
    )
    assert "feishu:p2p:ou_ops" not in svc._conv_session_meta
    assert "feishu:p2p:ou_ops" in evicted_keys
    assert old_fp

    # watcher 读取 coreagent transcript
    core_sid = core_session_id_for_conv("feishu:p2p:ou_core")
    svc._conv_session_meta["feishu:p2p:ou_core"] = {
        "agent_kernel": "coreagent",
        "cwd": isolated_g3_env["cwd_ops"],
        "core_sid": core_sid,
    }
    fake_jsonl = Path(isolated_g3_env["frago_home"]) / "core.jsonl"
    fake_jsonl.write_text('{"type":"assistant"}\n', encoding="utf-8")
    monkeypatch.setattr("frago.session.coreagent_store.find_session_file", lambda sid: fake_jsonl)
    monkeypatch.setattr(
        "frago.session.transcript_completion.evaluate_file",
        lambda path: SimpleNamespace(
            done=True, final_text="core reply", last_uuid="u-1", tool_decision_cards=[]
        ),
    )
    mtime, completion = pa_watcher.watch_poll(svc, "feishu:p2p:ou_core", None)
    assert mtime is not None
    assert completion.final_text == "core reply"
    mtime2, skipped = pa_watcher.watch_poll(svc, "feishu:p2p:ou_core", mtime)
    assert mtime2 == mtime and skipped is None

    # lifecycle 空闲回收 coreagent 会话
    fake_runner._coreagent_keys.add("feishu:p2p:ou_core")
    fake_runner._meta["feishu:p2p:ou_core"] = {
        "agent_kernel": "coreagent",
        "core_sid": core_sid,
    }
    monkeypatch.setattr(coreagent_runner, "last_touched_at", lambda sid: time.time() - 3600)
    svc._watch_config["idle_evict_seconds"] = 60.0
    asyncio.run(pa_lifecycle.evict_idle_sessions(svc))
    assert "feishu:p2p:ou_core" in evicted_keys
    assert "feishu:p2p:ou_core" not in svc._conv_session_meta

    # rotation 对 coreagent 走优雅 evict + 重置计数
    fake_runner._coreagent_keys.add("feishu:p2p:ou_rot")
    svc._conv_session_meta["feishu:p2p:ou_rot"] = {"agent_kernel": "coreagent"}
    svc._accumulated_tokens["feishu:p2p:ou_rot"] = 999999
    asyncio.run(pa_rotation.compact_tmux_session(svc, "feishu:p2p:ou_rot", "__fallback__"))
    assert "feishu:p2p:ou_rot" in evicted_keys
    assert svc._accumulated_tokens["feishu:p2p:ou_rot"] == 0

    # /api/pa/sessions 与 /api/pa/sessions/send 多内核透传
    config_manager.load_config()
    cfg_raw = json.loads(config_manager.CONFIG_PATH.read_text(encoding="utf-8"))
    cfg_raw["primary_agent"] = {"warm_convs": ["feishu:p2p:ou_ops"]}
    config_manager.CONFIG_PATH.write_text(json.dumps(cfg_raw), encoding="utf-8")
    monkeypatch.setattr(
        "frago.server.services.primary_agent_service.CONFIG_FILE",
        config_manager.CONFIG_PATH,
    )
    svc._queue_consumer_task = SimpleNamespace(done=lambda: False)  # type: ignore[assignment]
    client = TestClient(create_app())
    auth_headers = {"Authorization": f"Bearer {isolated_g3_env['token']}"}
    resp_list = client.get("/api/pa/sessions", headers=auth_headers)
    assert resp_list.status_code == 200
    items = resp_list.json()["sessions"]
    assert len(items) == 1
    assert items[0]["agent_kernel"] == "codex"
    assert items[0]["employee_id"] == "dev-bot"
    assert items[0]["cwd"] == isolated_g3_env["cwd_dev"]

    resp_send = client.post(
        "/api/pa/sessions/send",
        headers=auth_headers,
        json={"conv_key": "feishu:p2p:ou_ops", "text": "hi"},
    )
    assert resp_send.status_code == 200
    assert resp_send.json()["agent_kernel"] == "codex"


def test_channel_config_backward_compat_with_g3_fields() -> None:
    """scheduler.ChannelConfig 支持直接解包含 G3 新字段的字典。"""
    ch_model = TaskIngestionChannel(
        name="feishu",
        poll_recipe="feishu_check_messages",
        notify_recipe="feishu_reply",
        default_employee_id="ops-bot",
        default_agent_kernel="coreagent",
        default_profile_id="p-ds",
        bindings=[ChannelSessionBinding(match_chat_id="oc_1", employee_id="ops-bot")],
    )
    cfg = ChannelConfig(**ch_model.model_dump())
    assert cfg.default_employee_id == "ops-bot"
    assert cfg.default_agent_kernel == "coreagent"
    assert len(cfg.bindings) == 1


def test_non_claude_tmux_idle_watcher_and_eviction(
    isolated_g3_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """codex / opencode 等非 claude tmux 内核在 dispatcher.is_truly_idle、watcher 与 lifecycle 中均正常分派。"""
    svc = PrimaryAgentService()
    fake_codex_path = Path(isolated_g3_env["frago_home"]) / "codex-session.jsonl"
    fake_codex_path.write_text('{"type":"turn"}\n', encoding="utf-8")

    fake_session = SimpleNamespace(
        session_id="feishu:group:oc_codex",
        driver=SimpleNamespace(agent_type="codex"),
        is_alive=lambda: True,
        capture_pane=lambda: "› ",
        last_active_at=datetime.now(UTC) - timedelta(seconds=7200),
    )

    class FakeCodexPool:
        def peek(self, key: str) -> Any | None:
            return fake_session if key == "feishu:group:oc_codex" else None

        def evict_idle(self, idle_age_fn: Any, timeout_s: float) -> list[str]:
            age = idle_age_fn(fake_session)
            if age is not None and age >= timeout_s:
                return ["feishu:group:oc_codex"]
            return []

    svc._pa_tmux_runner = SimpleNamespace(
        _pool=FakeCodexPool(),
        _coreagent_keys=set(),
        session=lambda k: fake_session if k == "feishu:group:oc_codex" else None,
        session_meta=lambda k: {"agent_kernel": "codex"} if k == "feishu:group:oc_codex" else None,
    )
    svc._conv_session_meta["feishu:group:oc_codex"] = {"agent_kernel": "codex", "cwd": isolated_g3_env["cwd_dev"]}

    class FakeCodexAdapter:
        def probe_harness_idle(self, native_sid: str, pane_text: str | None = None) -> SimpleNamespace:
            return SimpleNamespace(is_terminal_idle=True)

        def locate_transcript(self, native_sid: str) -> Path | None:
            return fake_codex_path

        def probe_turn_completion(self, native_sid: str, path: Path | None = None) -> SimpleNamespace:
            return SimpleNamespace(unknown=False, done=True, final_text="codex finished")

    monkeypatch.setattr(
        "frago.session.adapters.kernel_adapters.get_kernel_session_adapter",
        lambda k: FakeCodexAdapter(),
    )
    monkeypatch.setattr("frago.session.codex_store.get_binding", lambda ck: "codex_sid_1")
    monkeypatch.setattr(
        "frago.session.codex_store.latest_turn",
        lambda sid: SimpleNamespace(turn_id="turn_99"),
    )

    assert pa_dispatcher.is_truly_idle(svc, "feishu:group:oc_codex") is True

    completion = pa_watcher.eval_conv_transcript(svc, "feishu:group:oc_codex")
    assert completion is not None
    assert completion.done is True
    assert completion.final_text == "codex finished"
    assert completion.last_uuid == "codex:turn_99"

    # opencode watcher 分支
    svc._conv_session_meta["feishu:group:oc_opencode"] = {"agent_kernel": "opencode", "cwd": isolated_g3_env["cwd_dev"]}
    monkeypatch.setattr("frago.session.opencode_store.get_binding", lambda ck: "oc_sid_1")
    monkeypatch.setattr(
        "frago.session.opencode_store.latest_turn",
        lambda sid: SimpleNamespace(
            done=True,
            text="opencode reply",
            final_message_id="msg_oc_1",
            parent_id="p_1",
            completed_at=1700000000000,
        ),
    )
    mtime_oc, oc_comp = pa_watcher.watch_poll(svc, "feishu:group:oc_opencode", None)
    assert mtime_oc == 1700000000.0
    assert oc_comp.final_text == "opencode reply"
    assert oc_comp.last_uuid == "msg_oc_1"

    # lifecycle 驱逐非 claude tmux 会话
    svc._watch_config["idle_evict_seconds"] = 60.0
    asyncio.run(pa_lifecycle.evict_idle_sessions(svc))
    assert "feishu:group:oc_codex" not in svc._conv_session_meta


def test_channel_route_respects_employee_kernel_mode(
    isolated_g3_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """follow_main 员工忽略遗留 agent_kernel 字段并跟随全局 main_agent_kernel；pinned 员工保持固定内核。"""
    monkeypatch.setattr(resolver_mod, "core_installed", lambda _k: True)
    monkeypatch.setattr(resolver_mod, "resolve_agent_core", lambda pref: (pref, None))

    save_post(
        EmployeePostRecord(
            member_post_id="follow-emp",
            title="跟随主默认员工",
            kernel_mode="follow_main",
            agent_kernel="coreagent",
            work_scope="跟主默认",
        )
    )
    save_post(
        EmployeePostRecord(
            member_post_id="pinned-emp",
            title="岗位专配员工",
            kernel_mode="pinned",
            agent_kernel="codex",
            work_scope="固定内核",
        )
    )

    cfg = config_manager.load_config()
    cfg.main_agent_kernel = "agy"
    cfg.agent_core = "agy"
    config_manager.save_config(cfg)

    resolver = get_channel_route_resolver()
    resolver.update_channel_bindings(
        "feishu",
        bindings=[
            {"match_conv_key": "feishu:p2p:follow", "employee_id": "follow-emp"},
            {"match_conv_key": "feishu:p2p:pinned", "employee_id": "pinned-emp"},
        ],
    )

    r_follow = resolver.resolve("feishu", "feishu:p2p:follow", {})
    assert r_follow.employee_id == "follow-emp"
    assert r_follow.agent_kernel == "agy"

    r_pinned = resolver.resolve("feishu", "feishu:p2p:pinned", {})
    assert r_pinned.employee_id == "pinned-emp"
    assert r_pinned.agent_kernel == "codex"

