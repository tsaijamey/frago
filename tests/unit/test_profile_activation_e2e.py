"""激活一条 profile，两个活跃外部 agent cli（opencode + codex）的配置文件真的变了；取消后真的变回来。

上面几个测试各自打了桩：profile_manager 的测试把 driver 换成 mock，driver 的测试
把 profile_manager 撇在一边。两边都绿而接线错了是完全可能的——所以这里一根桩都不
打 driver，走真实注册表，落到真实文件上（HOME 指向临时目录），验的是端到端。
"""

from __future__ import annotations

import json
import tomllib

import pytest

from frago.init.profile_manager import (
    APIProfile,
    activate_profile,
    add_profile,
    deactivate_profile,
    load_profiles,
)


@pytest.fixture
def home(tmp_path, monkeypatch):
    """把各 CLI 配置文件与 frago 自己的账本全指到临时目录。"""
    claude_settings = tmp_path / ".claude" / "settings.json"
    claude_settings.parent.mkdir(parents=True)
    opencode_dir = tmp_path / ".config" / "opencode"
    opencode_dir.mkdir(parents=True)
    codex_dir = tmp_path / ".codex"
    codex_dir.mkdir(parents=True)

    monkeypatch.setattr(
        "frago.init.configurator.CLAUDE_SETTINGS_PATH", claude_settings
    )
    monkeypatch.setattr(
        "frago.init.configurator.CLAUDE_JSON_PATH", tmp_path / ".claude.json"
    )
    monkeypatch.setattr(
        "frago.init.opencode_plugin.get_opencode_config_dir", lambda: opencode_dir
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_dir))
    monkeypatch.setattr(
        "frago.init.profile_manager.PROFILES_PATH", tmp_path / "profiles.json"
    )
    monkeypatch.setattr(
        "frago.init.profile_target_backup.BACKUP_PATH", tmp_path / "backup.json"
    )
    # frago 自己的 config.json 不是本测试的对象，但激活会写它。
    monkeypatch.setattr(
        "frago.init.config_manager.CONFIG_PATH", tmp_path / "config.json"
    )
    # 本机装没装 opencode / codex 与这条链路无关，统一当作装了。
    monkeypatch.setattr(
        "frago.init.profile_targets._installed_path",
        lambda agent: f"/bin/{agent}",
    )

    return type(
        "Home",
        (),
        {
            "claude_settings": claude_settings,
            "opencode_config": opencode_dir / "opencode.json",
            "codex_config": codex_dir / "config.toml",
        },
    )


@pytest.fixture
def saved(home):
    add_profile(
        APIProfile(
            id="e2e00001",
            name="Volcengine Plan",
            endpoint_type="volcengine_plan",
            api_key="sk-e2e-key",
            default_model="ark-code-latest",
            haiku_model="ark-code-mini",
        )
    )
    return "e2e00001"


def _read(path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _read_toml(path) -> dict:
    return tomllib.loads(path.read_text(encoding="utf-8"))


def test_activating_on_both_writes_both_configs(home, saved) -> None:
    activate_profile(saved, ["opencode", "codex"])

    opencode = _read(home.opencode_config)
    assert opencode["model"] == "frago-profile/ark-code-latest"
    assert (
        opencode["provider"]["frago-profile"]["options"]["apiKey"] == "sk-e2e-key"
    )

    codex = _read_toml(home.codex_config)
    assert codex["model"] == "ark-code-latest"
    assert codex["model_provider"] == "frago-profile"
    assert codex["model_providers"]["frago-profile"]["experimental_bearer_token"] == "sk-e2e-key"


def test_activating_on_claude_alone_leaves_opencode_untouched(home, saved) -> None:
    """只激活到单个活跃目标（codex）时不触碰未勾选的 opencode；已禁用的 claude 直接拒绝。"""
    with pytest.raises(ValueError, match="临时禁用"):
        activate_profile(saved, ["claude"])
    assert not home.claude_settings.exists()

    activate_profile(saved, ["codex"])

    assert home.codex_config.exists()
    assert not home.opencode_config.exists()


def test_deactivating_restores_both(home, saved) -> None:
    home.opencode_config.write_text(
        json.dumps({"model": "deepseek/deepseek-v4-flash", "lsp": True}),
        encoding="utf-8",
    )
    home.codex_config.write_text(
        'model = "gpt-5.4"\nmodel_provider = "openai"\n',
        encoding="utf-8",
    )

    activate_profile(saved, ["opencode", "codex"])
    deactivate_profile()

    opencode = _read(home.opencode_config)
    assert opencode["model"] == "deepseek/deepseek-v4-flash"
    assert "provider" not in opencode

    codex = _read_toml(home.codex_config)
    assert codex["model"] == "gpt-5.4"
    assert codex["model_provider"] == "openai"
    assert "frago-profile" not in codex.get("model_providers", {})

    store = load_profiles()
    assert store.active_profile_id is None
    assert store.active_targets == []


def test_unchecking_opencode_hands_it_back_immediately(home, saved) -> None:
    """改激活范围时，被去掉的那个必须当场还原——不是等到取消激活。"""
    home.opencode_config.write_text(
        json.dumps({"model": "deepseek/deepseek-v4-flash"}), encoding="utf-8"
    )
    activate_profile(saved, ["opencode", "codex"])

    activate_profile(saved, ["codex"])

    opencode = _read(home.opencode_config)
    assert opencode["model"] == "deepseek/deepseek-v4-flash"
    assert "provider" not in opencode
    # codex 那边不受影响，仍在这条 profile 上。
    assert _read_toml(home.codex_config)["model"] == "ark-code-latest"


def test_switching_from_bearer_profile_clears_the_stale_token(home) -> None:
    """从授权头档切到密钥档，上一条的 ANTHROPIC_AUTH_TOKEN 必须被清掉（并同步验证 opencode）。

    env 是合并写（只增不减）。不先删 frago 掌管的键，火山这类授权头 profile 写下的
    token 会滞留在 settings.json 里；Claude Code 两点并存时认 AUTH_TOKEN 优先，切回
    密钥档后旧 token 仍被拿去当 Bearer 发给新端点，回 401。
    """
    from frago.init.configurator import build_claude_env_config, save_claude_settings

    bearer_env = build_claude_env_config(
        endpoint_type="volcengine_plan",
        api_key="ark-bearer-key",
        default_model="glm-5.3-flash",
    )
    save_claude_settings({"env": bearer_env})
    env = _read(home.claude_settings)["env"]
    assert env["ANTHROPIC_AUTH_TOKEN"] == "ark-bearer-key"

    key_env = build_claude_env_config(
        endpoint_type="deepseek",
        api_key="sk-key",
        default_model="deepseek-v4-flash",
    )
    save_claude_settings({"env": key_env})
    env = _read(home.claude_settings)["env"]
    assert env.get("ANTHROPIC_AUTH_TOKEN", "") == ""
    assert env["ANTHROPIC_API_KEY"] == "sk-key"

    # 同步端到端验证活跃目标 opencode 从授权头档切到密钥档时清掉旧 Bearer headers。
    add_profile(
        APIProfile(
            id="e2e00002",
            name="火山-GLM5.3",
            endpoint_type="volcengine_plan",
            api_key="ark-bearer-key",
            default_model="glm-5.3-flash",
        )
    )
    add_profile(
        APIProfile(
            id="e2e00003",
            name="DeepSeek",
            endpoint_type="deepseek",
            api_key="sk-key",
            default_model="deepseek-v4-flash",
        )
    )
    activate_profile("e2e00002", ["opencode"])
    oc_opts = _read(home.opencode_config)["provider"]["frago-profile"]["options"]
    assert oc_opts["headers"]["Authorization"] == "Bearer ark-bearer-key"

    activate_profile("e2e00003", ["opencode"])
    oc_opts = _read(home.opencode_config)["provider"]["frago-profile"]["options"]
    assert "headers" not in oc_opts
    assert oc_opts["apiKey"] == "sk-key"


def test_save_keeps_user_added_env_keys(home) -> None:
    """先删只删 frago 掌管的键，用户自己写进 env 的变量原样留下。"""
    from frago.init.configurator import save_claude_settings

    home.claude_settings.write_text(
        json.dumps({"env": {"MY_OWN_VAR": "keep-me", "ANTHROPIC_AUTH_TOKEN": "stale"}}),
        encoding="utf-8",
    )

    save_claude_settings({"env": {"ANTHROPIC_API_KEY": "sk-new"}})

    env = _read(home.claude_settings)["env"]
    assert env["MY_OWN_VAR"] == "keep-me"
    assert "ANTHROPIC_AUTH_TOKEN" not in env
    assert env["ANTHROPIC_API_KEY"] == "sk-new"


def test_editing_the_active_profile_reaches_both(home, saved) -> None:
    from frago.init.profile_manager import update_profile

    activate_profile(saved, ["opencode", "codex"])
    update_profile(saved, {"default_model": "ark-code-v2"})

    assert _read(home.opencode_config)["model"] == "frago-profile/ark-code-v2"
    assert _read_toml(home.codex_config)["model"] == "ark-code-v2"
