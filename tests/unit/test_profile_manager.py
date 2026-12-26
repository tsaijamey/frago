"""Tests for frago.init.profile_manager module.

Tests CRUD operations, activation/deactivation, and edge cases.
"""

import json
from unittest.mock import MagicMock, patch

import pytest

from frago.init.profile_manager import (
    OFFICIAL_ID,
    APIProfile,
    ProfileStore,
    activate_profile,
    add_profile,
    create_profile_from_current,
    deactivate_profile,
    delete_profile,
    get_profile,
    load_profiles,
    save_profiles,
    update_profile,
)


@pytest.fixture
def tmp_profiles_path(tmp_path):
    """Patch PROFILES_PATH to use a temp directory."""
    profiles_path = tmp_path / "profiles.json"
    with patch("frago.init.profile_manager.PROFILES_PATH", profiles_path):
        yield profiles_path


@pytest.fixture
def sample_profile():
    """Create a sample APIProfile for testing."""
    return APIProfile(
        id="test1234",
        name="Test DeepSeek",
        endpoint_type="deepseek",
        api_key="sk-test-key-1234567890",
    )


@pytest.fixture
def sample_store(sample_profile):
    """Create a ProfileStore with one profile."""
    return ProfileStore(profiles=[sample_profile])


class TestLoadSaveProfiles:
    """Test load_profiles and save_profiles."""

    def test_load_empty_when_no_file(self, tmp_profiles_path):
        """Returns empty ProfileStore when file doesn't exist."""
        store = load_profiles()
        assert store.profiles == []
        assert store.active_profile_id is None

    def test_save_and_load(self, tmp_profiles_path, sample_store):
        """Save and load preserves data."""
        save_profiles(sample_store)
        loaded = load_profiles()
        assert len(loaded.profiles) == 1
        assert loaded.profiles[0].id == "test1234"
        assert loaded.profiles[0].name == "Test DeepSeek"
        assert loaded.profiles[0].api_key == "sk-test-key-1234567890"

    def test_load_corrupted_file(self, tmp_profiles_path):
        """Returns empty store on corrupted JSON."""
        tmp_profiles_path.write_text("not json", encoding="utf-8")
        store = load_profiles()
        assert store.profiles == []

    def test_save_creates_parent_dir(self, tmp_path):
        """save_profiles creates parent directory."""
        nested_path = tmp_path / "subdir" / "profiles.json"
        with patch("frago.init.profile_manager.PROFILES_PATH", nested_path):
            save_profiles(ProfileStore())
        assert nested_path.exists()


class TestAddProfile:
    """Test add_profile."""

    def test_add_to_empty(self, tmp_profiles_path, sample_profile):
        """Add profile to empty store."""
        store = add_profile(sample_profile)
        assert len(store.profiles) == 1
        assert store.profiles[0].name == "Test DeepSeek"

    def test_add_multiple(self, tmp_profiles_path, sample_profile):
        """Add multiple profiles."""
        add_profile(sample_profile)
        second = APIProfile(
            id="test5678",
            name="Test Kimi",
            endpoint_type="kimi",
            api_key="sk-kimi-key",
        )
        store = add_profile(second)
        assert len(store.profiles) == 2


class TestUpdateProfile:
    """Test update_profile."""

    def test_update_name(self, tmp_profiles_path, sample_profile):
        """Update profile name."""
        add_profile(sample_profile)
        store = update_profile("test1234", {"name": "Updated Name"})
        assert store.profiles[0].name == "Updated Name"

    def test_update_preserves_api_key_on_empty(self, tmp_profiles_path, sample_profile):
        """Empty api_key in updates preserves existing key."""
        add_profile(sample_profile)
        store = update_profile("test1234", {"name": "New", "api_key": ""})
        assert store.profiles[0].api_key == "sk-test-key-1234567890"

    def test_update_nonexistent_raises(self, tmp_profiles_path):
        """Raises ValueError for nonexistent profile."""
        with pytest.raises(ValueError, match="Profile not found"):
            update_profile("nonexistent", {"name": "Test"})

    def test_update_ignores_id(self, tmp_profiles_path, sample_profile):
        """Cannot update profile ID."""
        add_profile(sample_profile)
        store = update_profile("test1234", {"id": "hacked"})
        assert store.profiles[0].id == "test1234"


class TestDeleteProfile:
    """Test delete_profile."""

    def test_delete_existing(self, tmp_profiles_path, sample_profile):
        """Delete existing profile."""
        add_profile(sample_profile)
        store = delete_profile("test1234")
        assert len(store.profiles) == 0

    def test_delete_nonexistent_raises(self, tmp_profiles_path):
        """Raises ValueError for nonexistent profile."""
        with pytest.raises(ValueError, match="Profile not found"):
            delete_profile("nonexistent")

    def test_delete_active_clears_active_id(self, tmp_profiles_path, sample_profile):
        """Deleting active profile sets active_profile_id to None."""
        add_profile(sample_profile)
        store = load_profiles()
        store.active_profile_id = "test1234"
        save_profiles(store)

        store = delete_profile("test1234")
        assert store.active_profile_id is None


class TestGetProfile:
    """Test get_profile."""

    def test_get_existing(self, tmp_profiles_path, sample_profile):
        """Get existing profile by ID."""
        add_profile(sample_profile)
        profile = get_profile("test1234")
        assert profile is not None
        assert profile.name == "Test DeepSeek"

    def test_get_nonexistent(self, tmp_profiles_path):
        """Returns None for nonexistent profile."""
        profile = get_profile("nonexistent")
        assert profile is None


class TestActivateProfile:
    """Test activate_profile."""

    def test_activate_writes_settings(self, tmp_profiles_path, sample_profile):
        """无目标参数激活默认落到 coreagent，不再隐式写入已临时禁用的 Claude Code 配置。"""
        add_profile(sample_profile)

        with (
            patch("frago.init.configurator.build_claude_env_config") as mock_build,
            patch("frago.init.configurator.save_claude_settings") as mock_save_settings,
            patch("frago.init.configurator.ensure_claude_json_for_custom_auth") as mock_ensure,
            patch("frago.init.config_manager.load_config") as mock_load_config,
            patch("frago.init.config_manager.save_config") as mock_save_config,
        ):
            mock_load_config.return_value = MagicMock()

            activated = activate_profile("test1234")

            assert activated == ["coreagent"]
            mock_build.assert_not_called()
            mock_ensure.assert_not_called()
            mock_save_settings.assert_not_called()
            mock_save_config.assert_not_called()

        # Verify active_profile_id and coreagent binding are set
        store = load_profiles()
        assert store.active_profile_id == "test1234"
        assert store.active_targets == ["coreagent"]
        assert store.coreagent_profile_id == "test1234"
        assert store.harness_profiles["coreagent"] == "test1234"

    def test_activate_nonexistent_raises(self, tmp_profiles_path):
        """Raises ValueError for nonexistent profile."""
        with pytest.raises(ValueError, match="Profile not found"):
            activate_profile("nonexistent")

    def test_activate_custom_type_passes_url(self, tmp_profiles_path):
        """Custom endpoint type preserves its URL and activates on default coreagent target."""
        profile = APIProfile(
            id="custom01",
            name="Custom",
            endpoint_type="custom",
            api_key="sk-custom",
            url="https://api.example.com/anthropic",
        )
        add_profile(profile)

        with (
            patch("frago.init.configurator.build_claude_env_config") as mock_build,
            patch("frago.init.configurator.save_claude_settings") as mock_save_settings,
            patch("frago.init.configurator.ensure_claude_json_for_custom_auth"),
            patch("frago.init.config_manager.load_config", return_value=MagicMock()),
            patch("frago.init.config_manager.save_config"),
        ):
            activated = activate_profile("custom01")

            assert activated == ["coreagent"]
            mock_build.assert_not_called()
            mock_save_settings.assert_not_called()

        store = load_profiles()
        assert store.active_profile_id == "custom01"
        assert store.coreagent_profile_id == "custom01"
        assert get_profile("custom01").url == "https://api.example.com/anthropic"

    def test_activate_passes_the_context_window_to_the_claude_config(
        self, tmp_profiles_path
    ):
        """窗口值挂在 profile 上，默认激活将其绑定到内置 coreagent，不再触碰已禁用的 Claude 配置。"""
        add_profile(
            APIProfile(
                id="window01",
                name="Wide",
                endpoint_type="deepseek",
                api_key="sk-window",
                context_window=1_000_000,
            )
        )

        with (
            patch("frago.init.configurator.build_claude_env_config") as mock_build,
            patch("frago.init.configurator.save_claude_settings"),
            patch("frago.init.configurator.ensure_claude_json_for_custom_auth"),
            patch("frago.init.config_manager.load_config", return_value=MagicMock()),
            patch("frago.init.config_manager.save_config"),
        ):
            activated = activate_profile("window01")

            assert activated == ["coreagent"]
            mock_build.assert_not_called()

        store = load_profiles()
        assert store.coreagent_profile_id == "window01"
        assert get_profile("window01").context_window == 1_000_000


class TestDeactivateProfile:
    """Test deactivate_profile."""

    def test_deactivate_clears_settings(self, tmp_profiles_path, sample_profile):
        """默认取消激活归还 coreagent 绑定，不再触碰已临时禁用的 Claude Code 设置文件。"""
        add_profile(sample_profile)
        activate_profile("test1234")

        with (
            patch("frago.init.configurator.clear_api_env_from_settings") as mock_clear,
            patch("frago.init.config_manager.load_config") as mock_load_config,
            patch("frago.init.config_manager.save_config") as mock_save_config,
        ):
            mock_load_config.return_value = MagicMock()

            handed_back = deactivate_profile()

            assert handed_back == ["coreagent"]
            mock_clear.assert_not_called()
            mock_save_config.assert_not_called()

        store = load_profiles()
        assert store.active_profile_id is None
        assert store.active_targets == []
        assert store.coreagent_profile_id is None
        assert store.harness_profiles["coreagent"] == OFFICIAL_ID


class TestActivationTargets:
    """激活时点了哪几个 cli-agent，就只影响那几个——且改主意时旧的那个要清干净。

    这一层守的是编排：谁被写、谁被还原、frago 自己的 auth_method 什么时候跟着动。
    每个 agent 各自"怎么写"由 driver 的测试守。
    """

    @staticmethod
    @pytest.fixture
    def drivers():
        """把三个活跃外部 driver 换成 mock，并当作本机全都装了。

        codex 照真实属性只吃 Responses 通道，opencode 吃 Anthropic，agy 吃 Gemini/端点。
        """
        fakes = {}
        for agent_type, protocol in (
            ("opencode", "anthropic"),
            ("codex", "responses"),
            ("agy", "gemini"),
        ):
            fake = MagicMock()
            fake.profile_apply = MagicMock()
            fake.profile_revert = MagicMock()
            fake.profile_protocol = protocol
            fakes[agent_type] = fake

        with (
            patch("frago.init.profile_targets._driver", side_effect=fakes.__getitem__),
            patch(
                "frago.init.profile_targets._installed_path",
                side_effect=lambda agent: f"/bin/{agent}",
            ),
            patch("frago.init.config_manager.load_config", return_value=MagicMock()),
            patch("frago.init.config_manager.save_config"),
        ):
            yield fakes

    def test_activating_on_two_agents_writes_both(
        self, tmp_profiles_path, sample_profile, drivers
    ):
        add_profile(sample_profile)

        activated = activate_profile("test1234", ["opencode", "agy"])

        assert activated == ["opencode", "agy"]
        drivers["opencode"].profile_apply.assert_called_once()
        drivers["agy"].profile_apply.assert_called_once()
        assert load_profiles().active_targets == ["opencode", "agy"]

    def test_activating_on_opencode_alone_leaves_claude_untouched(
        self, tmp_profiles_path, sample_profile, drivers
    ):
        add_profile(sample_profile)

        activate_profile("test1234", ["opencode"])

        drivers["agy"].profile_apply.assert_not_called()
        drivers["codex"].profile_apply.assert_not_called()
        drivers["opencode"].profile_apply.assert_called_once()

    def test_dropping_a_target_hands_it_back(
        self, tmp_profiles_path, sample_profile, drivers
    ):
        """取消勾选 opencode 后它必须被还原，否则界面说关了、它还在跑旧 profile。"""
        add_profile(sample_profile)
        activate_profile("test1234", ["opencode", "agy"])

        activate_profile("test1234", ["agy"])

        drivers["opencode"].profile_revert.assert_called_once()
        drivers["agy"].profile_revert.assert_not_called()
        assert load_profiles().active_targets == ["agy"]

    def test_switching_profiles_keeps_shared_targets_applied(
        self, tmp_profiles_path, sample_profile, drivers
    ):
        add_profile(sample_profile)
        add_profile(
            APIProfile(id="test5678", name="Other", endpoint_type="kimi", api_key="sk-k")
        )
        activate_profile("test1234", ["opencode", "agy"])

        activate_profile("test5678", ["opencode", "agy"])

        assert drivers["opencode"].profile_apply.call_count == 2
        assert drivers["agy"].profile_apply.call_count == 2
        drivers["opencode"].profile_revert.assert_not_called()
        drivers["agy"].profile_revert.assert_not_called()

    def test_unsupported_target_is_refused_before_anything_is_written(
        self, tmp_profiles_path, sample_profile, drivers
    ):
        """半个激活比一次拒绝糟：界面上没有任何地方会说哪半个成了。"""
        add_profile(sample_profile)
        drivers["codex"].profile_apply = None
        drivers["codex"].profile_unsupported_reason = "wire protocol mismatch"

        with pytest.raises(ValueError, match="cannot use frago profiles"):
            activate_profile("test1234", ["opencode", "codex"])

        drivers["opencode"].profile_apply.assert_not_called()

    def test_profile_without_the_channel_a_target_needs_is_refused_first(
        self, tmp_profiles_path, drivers
    ):
        """只有 Anthropic 地址的 profile 勾 codex：一个字都不写，说清缺哪条通道。"""
        add_profile(
            APIProfile(
                id="anth0001",
                name="Anthropic only",
                endpoint_type="custom",
                api_key="k",
                url="https://x.example.com",
            )
        )

        with pytest.raises(ValueError, match="OpenAI Responses"):
            activate_profile("anth0001", ["opencode", "codex"])

        drivers["opencode"].profile_apply.assert_not_called()
        drivers["codex"].profile_apply.assert_not_called()

    def test_profile_with_a_responses_channel_reaches_codex(
        self, tmp_profiles_path, drivers
    ):
        add_profile(APIProfile(id="ark00001", name="Ark", endpoint_type="volcengine_plan", api_key="k"))

        assert activate_profile("ark00001", ["opencode", "codex"]) == ["opencode", "codex"]
        drivers["opencode"].profile_apply.assert_called_once()
        drivers["codex"].profile_apply.assert_called_once()

    def test_disabled_claude_target_is_refused_before_writing(
        self, tmp_profiles_path, sample_profile, drivers, monkeypatch
    ):
        """当单一总闸将 claude 设为临时禁用时，任何包含 claude 的激活请求必须在落盘前直接拒绝。"""
        import frago.ontology.runtime as ont_runtime

        monkeypatch.setattr(ont_runtime, "DISABLED_AGENT_KERNELS", frozenset({"claude"}))
        add_profile(sample_profile)

        with pytest.raises(ValueError, match="临时禁用"):
            activate_profile("test1234", ["claude", "opencode"])

        drivers["opencode"].profile_apply.assert_not_called()

    def test_auth_method_follows_claude_only(
        self, tmp_profiles_path, sample_profile, drivers
    ):
        """auth_method 描述的是 Claude Code；只激活到 opencode 时它不该动。"""
        add_profile(sample_profile)

        with patch("frago.init.config_manager.save_config") as mock_save_config:
            activate_profile("test1234", ["opencode"])
            mock_save_config.assert_not_called()

    def test_deactivating_hands_back_every_active_target(
        self, tmp_profiles_path, sample_profile, drivers
    ):
        add_profile(sample_profile)
        activate_profile("test1234", ["opencode", "agy"])

        deactivate_profile()

        drivers["opencode"].profile_revert.assert_called_once()
        drivers["agy"].profile_revert.assert_called_once()
        store = load_profiles()
        assert store.active_profile_id is None
        assert store.active_targets == []

    def test_editing_the_active_profile_reaches_all_its_targets(
        self, tmp_profiles_path, sample_profile, drivers
    ):
        """编辑激活中的 profile 不该把一次多目标激活悄悄收窄。"""
        add_profile(sample_profile)
        activate_profile("test1234", ["opencode", "agy"])

        update_profile("test1234", {"default_model": "deepseek-v4-flash-vision-exp"})

        assert drivers["opencode"].profile_apply.call_count == 2
        assert drivers["agy"].profile_apply.call_count == 2
        assert load_profiles().active_targets == ["opencode", "agy"]

    def test_deleting_the_active_profile_clears_its_targets(
        self, tmp_profiles_path, sample_profile, drivers
    ):
        add_profile(sample_profile)
        activate_profile("test1234", ["opencode"])

        store = delete_profile("test1234")

        assert store.active_targets == []


class TestActivatingTheBuiltInKernel:
    """内置内核是激活目标里的一个落点，但它没有自己的配置文件。

    它的配置就是 profiles.json 本身——内核按角色读 coreagent_profile_id。所以
    "激活到 CoreAgent"落成一个绑定，不落成一次写盘。这一组守的就是这个落点，
    以及它和设置页矩阵那条绑定路径不互相拆台。
    """

    @staticmethod
    @pytest.fixture
    def drivers():
        fakes = {}
        for agent_type, protocol in (
            ("opencode", "anthropic"),
            ("agy", "gemini"),
        ):
            fake = MagicMock()
            fake.profile_apply = MagicMock()
            fake.profile_revert = MagicMock()
            fake.profile_protocol = protocol
            fakes[agent_type] = fake

        with (
            patch("frago.init.profile_targets._driver", side_effect=fakes.__getitem__),
            patch(
                "frago.init.profile_targets._installed_path",
                side_effect=lambda agent: f"/bin/{agent}",
            ),
            patch("frago.init.config_manager.load_config", return_value=MagicMock()),
            patch("frago.init.config_manager.save_config"),
        ):
            yield fakes

    def test_activating_on_coreagent_binds_the_role_field(
        self, tmp_profiles_path, sample_profile, drivers
    ):
        """内核读的是角色字段，激活必须把它写上——这是窗口声明值到达内核的唯一路径。"""
        add_profile(sample_profile)

        activated = activate_profile("test1234", ["opencode", "coreagent"])

        assert activated == ["opencode", "coreagent"]
        store = load_profiles()
        assert store.coreagent_profile_id == "test1234"
        assert store.harness_profiles["coreagent"] == "test1234"
        # 没有驱动、没有外部文件：只绑字段，外部 CLI 走各自 driver。
        drivers["opencode"].profile_apply.assert_called_once()

    def test_activating_without_coreagent_leaves_its_binding_alone(
        self, tmp_profiles_path, sample_profile, drivers
    ):
        """没勾它就不该动它：设置页矩阵那条绑定是独立的选择。"""
        add_profile(sample_profile)
        store = load_profiles()
        store.coreagent_profile_id = "kept0000"
        save_profiles(store)

        activate_profile("test1234", ["opencode"])

        assert load_profiles().coreagent_profile_id == "kept0000"

    def test_deactivating_hands_coreagent_back(
        self, tmp_profiles_path, sample_profile, drivers
    ):
        add_profile(sample_profile)
        activate_profile("test1234", ["opencode", "coreagent"])

        handed_back = deactivate_profile()

        assert "coreagent" in handed_back
        assert "opencode" in handed_back
        drivers["opencode"].profile_revert.assert_called_once()
        store = load_profiles()
        assert store.coreagent_profile_id is None
        assert store.harness_profiles["coreagent"] == OFFICIAL_ID

    def test_the_window_on_the_bound_connection_is_what_the_kernel_reads(
        self, tmp_profiles_path, sample_profile, drivers
    ):
        """内核按角色解析出这条连接，再读它自己的 context_window。

        这里守的是那一跳的数据可达：激活后，内核会读到的那条连接就是声明了窗口的这条。
        """
        add_profile(sample_profile.model_copy(update={"context_window": 600_000}))

        activate_profile("test1234", ["coreagent"])

        store = load_profiles()
        bound = next(p for p in store.profiles if p.id == store.coreagent_profile_id)
        assert bound.context_window == 600_000


class TestLegacyStoreWithoutTargets:
    """升级前存下的 profiles.json 没有 active_targets 这个键。"""

    def test_an_active_profile_is_read_as_active_on_claude(self, tmp_profiles_path):
        """缺少 active_targets 的旧文件读取时回落到安全活跃默认目标 coreagent，绝不隐式指向已禁用的 claude。"""
        tmp_profiles_path.write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "active_profile_id": "old1234",
                    "profiles": [
                        {
                            "id": "old1234",
                            "name": "Legacy",
                            "endpoint_type": "deepseek",
                            "api_key": "sk-legacy",
                            "created_at": "2026-01-01T00:00:00",
                            "updated_at": "2026-01-01T00:00:00",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )

        assert load_profiles().active_targets == ["coreagent"]

    def test_nothing_active_stays_nothing_active(self, tmp_profiles_path):
        tmp_profiles_path.write_text(
            json.dumps({"schema_version": "1.0", "profiles": []}), encoding="utf-8"
        )
        assert load_profiles().active_targets == []


class TestCreateProfileFromCurrent:
    """Test create_profile_from_current."""

    def test_creates_from_settings(self, tmp_profiles_path):
        """Creates profile from current ~/.claude/settings.json."""
        mock_settings = {
            "env": {
                "ANTHROPIC_API_KEY": "sk-from-settings",
                "ANTHROPIC_BASE_URL": "https://api.deepseek.com/anthropic",
                "ANTHROPIC_MODEL": "deepseek-reason",
                "ANTHROPIC_DEFAULT_SONNET_MODEL": "deepseek-reason",
                "ANTHROPIC_DEFAULT_HAIKU_MODEL": "deepseek-chat",
            }
        }

        with patch("frago.init.configurator.load_claude_settings", return_value=mock_settings):
            profile = create_profile_from_current("My Config")

        assert profile is not None
        assert profile.name == "My Config"
        assert profile.endpoint_type == "deepseek"
        assert profile.api_key == "sk-from-settings"

        # Should be marked as active
        store = load_profiles()
        assert store.active_profile_id == profile.id

    def test_returns_none_when_no_config(self, tmp_profiles_path):
        """Returns None when no custom API config exists."""
        with patch("frago.init.configurator.load_claude_settings", return_value={}):
            profile = create_profile_from_current("Empty")
        assert profile is None


class TestProfileValidation:
    """A profile that cannot work should be refused while the user is still
    looking at the form, not at the first request days later."""

    def test_save_fills_preset_anthropic_url(self, tmp_profiles_path):
        """Preset connections carry their Anthropic door's address on the record.

        frago-core reads profiles.json without knowing the preset table, so a
        blank url on a preset type used to leave the kernel nowhere to send —
        volcengine_plan failed at its first turn exactly like that."""
        from frago.init.configurator import PRESET_ENDPOINTS

        add_profile(
            APIProfile(
                id="volc1",
                name="Volcengine Plan",
                endpoint_type="volcengine_plan",
                api_key="sk-volc",
            )
        )
        saved = get_profile("volc1")
        assert saved.url == PRESET_ENDPOINTS["volcengine_plan"]["ANTHROPIC_BASE_URL"]

    def test_save_keeps_custom_url_untouched(self, tmp_profiles_path):
        """Custom profiles already carry their own url; save must not rewrite it."""
        add_profile(
            APIProfile(
                id="cust1",
                name="Custom",
                endpoint_type="custom",
                api_key="sk-c",
                url="https://llm.example.com/base",
            )
        )
        assert get_profile("cust1").url == "https://llm.example.com/base"

    def test_add_rejects_unknown_endpoint(self, tmp_profiles_path):
        """A typo'd endpoint type used to be saved and silently treated as custom."""
        with pytest.raises(ValueError, match="Unknown endpoint type"):
            add_profile(
                APIProfile(name="Typo", endpoint_type="deepsek", api_key="sk-x")
            )

    def test_add_rejects_custom_without_url(self, tmp_profiles_path):
        """Custom endpoints have nowhere to send requests without a URL."""
        with pytest.raises(ValueError, match="custom endpoint needs an API URL"):
            add_profile(
                APIProfile(name="Nowhere", endpoint_type="custom", api_key="sk-x")
            )

    def test_add_rejects_blank_name(self, tmp_profiles_path):
        """A blank name is unpickable in any list."""
        with pytest.raises(ValueError, match="name cannot be empty"):
            add_profile(APIProfile(name="   ", endpoint_type="deepseek", api_key="sk-x"))

    def test_update_to_blank_name_leaves_store_readable(
        self, tmp_profiles_path, sample_profile
    ):
        """Blanking a name would write a null the store cannot parse back,
        taking every other saved profile down with it."""
        add_profile(sample_profile)
        with pytest.raises(ValueError, match="name cannot be empty"):
            update_profile("test1234", {"name": ""})
        assert load_profiles().profiles[0].name == "Test DeepSeek"

    def test_update_rejects_switch_to_custom_without_url(
        self, tmp_profiles_path, sample_profile
    ):
        # A record written by an older frago: preset type, url still blank —
        # saves backfill it now, so only such a legacy record can be blank.
        tmp_profiles_path.write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "profiles": [
                        {
                            "id": "test1234",
                            "name": "Test DeepSeek",
                            "kind": "endpoint",
                            "endpoint_type": "deepseek",
                            "api_key": "sk-test-key-1234567890",
                            "url": None,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="custom endpoint needs an API URL"):
            update_profile("test1234", {"endpoint_type": "custom"})


class TestUpdateReachesTheLiveConfig:
    """Editing the profile that is currently in force has to change what runs."""

    @staticmethod
    def _patched_activation():
        return (
            patch("frago.init.configurator.build_claude_env_config", return_value={}),
            patch("frago.init.configurator.save_claude_settings"),
            patch("frago.init.configurator.ensure_claude_json_for_custom_auth"),
            patch("frago.init.config_manager.load_config", return_value=MagicMock()),
            patch("frago.init.config_manager.save_config"),
        )

    def test_editing_the_active_profile_rewrites_claude_settings(
        self, tmp_profiles_path, sample_profile
    ):
        """编辑默认激活态的 profile 更新 coreagent 绑定且绝不触碰已禁用的 Claude settings。"""
        add_profile(sample_profile)
        store = load_profiles()
        store.active_profile_id = "test1234"
        save_profiles(store)

        build, save_settings, ensure, load_cfg, save_cfg = self._patched_activation()
        with build as mock_build, save_settings as mock_save, ensure, load_cfg, save_cfg:
            update_profile("test1234", {"default_model": "deepseek-v4-flash-vision-exp"})

            mock_save.assert_not_called()
            mock_build.assert_not_called()

        updated = load_profiles()
        assert updated.active_targets == ["coreagent"]
        assert updated.coreagent_profile_id == "test1234"
        assert get_profile("test1234").default_model == "deepseek-v4-flash-vision-exp"

    def test_editing_an_inactive_profile_leaves_the_live_config_alone(
        self, tmp_profiles_path, sample_profile
    ):
        add_profile(sample_profile)  # nothing is active

        build, save_settings, ensure, load_cfg, save_cfg = self._patched_activation()
        with build, save_settings as mock_save, ensure, load_cfg, save_cfg:
            update_profile("test1234", {"default_model": "some-other-model"})
            mock_save.assert_not_called()


class TestClearingOptionalFields:
    """Emptying a model override has to stick, or the form lies about saving."""

    def test_none_clears_a_model_override(self, tmp_profiles_path):
        add_profile(
            APIProfile(
                id="clear001",
                name="Has override",
                endpoint_type="deepseek",
                api_key="sk-x",
                default_model="deepseek-v4-flash",
            )
        )
        store = update_profile("clear001", {"default_model": None})
        assert store.profiles[0].default_model is None


class TestCreateFromCurrentWithBearerAuth:
    """Bearer-style endpoints keep the credential in a different variable."""

    def test_picks_up_an_auth_token_endpoint(self, tmp_profiles_path):
        mock_settings = {
            "env": {
                "ANTHROPIC_API_KEY": "",
                "ANTHROPIC_AUTH_TOKEN": "sk-bearer-token",
                "ANTHROPIC_BASE_URL": "https://tokenhub.tencentmaas.com",
                "ANTHROPIC_MODEL": "Hy3-dev0630",
            }
        }
        with patch("frago.init.configurator.load_claude_settings", return_value=mock_settings):
            profile = create_profile_from_current("Tencent")

        assert profile is not None
        assert profile.api_key == "sk-bearer-token"
        assert profile.endpoint_type == "tencent_maas"


class TestProfileChannels:
    """A profile opens one vendor through several protocol doors on the same key."""

    def test_legacy_custom_profile_reads_as_anthropic_only(self):
        from frago.init.profile_manager import profile_channels

        profile = APIProfile(
            name="Old custom",
            endpoint_type="custom",
            api_key="k",
            url="https://ark.cn-beijing.volces.com/api/plan",
            default_model="m1",
            sonnet_model="m1",
            haiku_model="m2",
        )
        channels = profile_channels(profile)
        assert [c.protocol for c in channels] == ["anthropic"]
        assert channels[0].url == "https://ark.cn-beijing.volces.com/api/plan"
        assert channels[0].models == ["m1", "m2"]

    def test_preset_fills_both_doors_without_anything_stored(self):
        from frago.init.profile_manager import profile_channel, profile_channels

        profile = APIProfile(name="Ark", endpoint_type="volcengine_plan", api_key="k")
        assert [c.protocol for c in profile_channels(profile)] == ["anthropic", "responses"]
        assert profile_channel(profile, "anthropic").url == "https://ark.cn-beijing.volces.com/api/plan"
        responses = profile_channel(profile, "responses")
        assert responses.url == "https://ark.cn-beijing.volces.com/api/plan/v3"
        assert responses.models == []

    def test_deepseek_responses_door_only_serves_flash(self):
        from frago.init.profile_manager import profile_channel

        profile = APIProfile(name="DS", endpoint_type="deepseek", api_key="k")
        assert profile_channel(profile, "responses").models == ["deepseek-v4-flash"]

    def test_preset_without_known_responses_door_has_none(self):
        from frago.init.profile_manager import profile_channel

        profile = APIProfile(name="Kimi", endpoint_type="kimi", api_key="k")
        assert profile_channel(profile, "responses") is None

    def test_non_endpoint_kinds_have_no_channels(self):
        from frago.init.profile_manager import official_connection, profile_channels

        assert profile_channels(official_connection()) == []

    def test_stored_channel_overrides_preset_and_keeps_preset_url_when_blank(self):
        from frago.init.profile_manager import ProfileChannel, profile_channel

        profile = APIProfile(
            name="Ark",
            endpoint_type="volcengine_plan",
            api_key="k",
            channels=[ProfileChannel(protocol="responses", models=["kimi-k2.7-code"])],
        )
        responses = profile_channel(profile, "responses")
        assert responses.url == "https://ark.cn-beijing.volces.com/api/plan/v3"
        assert responses.models == ["kimi-k2.7-code"]

    def test_round_trip_through_disk(self, tmp_profiles_path):
        from frago.init.profile_manager import ProfileChannel, profile_channel

        add_profile(
            APIProfile(
                id="ark00001",
                name="Custom Ark",
                endpoint_type="custom",
                api_key="k",
                url="https://ark.cn-beijing.volces.com/api/plan",
                default_model="ark-code-latest",
                channels=[
                    ProfileChannel(
                        protocol="responses",
                        url="https://ark.cn-beijing.volces.com/api/plan/v3",
                    )
                ],
            )
        )
        raw = json.loads(tmp_profiles_path.read_text(encoding="utf-8"))
        assert raw["profiles"][0]["channels"] == [
            {
                "protocol": "responses",
                "url": "https://ark.cn-beijing.volces.com/api/plan/v3",
                "models": [],
            }
        ]
        # The Anthropic door stays at the top level, where frago-core reads it.
        assert raw["profiles"][0]["url"] == "https://ark.cn-beijing.volces.com/api/plan"

        loaded = get_profile("ark00001")
        assert profile_channel(loaded, "responses").url.endswith("/api/plan/v3")

    def test_profile_saved_before_channels_loads(self, tmp_profiles_path):
        tmp_profiles_path.write_text(
            json.dumps(
                {"profiles": [{"id": "old1", "name": "Old", "endpoint_type": "deepseek", "api_key": "k"}]}
            ),
            encoding="utf-8",
        )
        assert get_profile("old1").channels == []

    def test_update_accepts_channels_as_plain_dicts(self, tmp_profiles_path):
        add_profile(
            APIProfile(
                id="c1",
                name="Custom",
                endpoint_type="custom",
                api_key="k",
                url="https://example.com/anthropic",
            )
        )
        update_profile(
            "c1", {"channels": [{"protocol": "responses", "url": "https://example.com/v1"}]}
        )
        assert get_profile("c1").channels[0].url == "https://example.com/v1"
        # Leaving channels out of an update leaves them alone.
        update_profile("c1", {"name": "Renamed"})
        assert get_profile("c1").channels[0].protocol == "responses"

    @pytest.mark.parametrize(
        "channels, message",
        [
            ([{"protocol": "anthropic", "url": "https://x.example.com"}], "not listed again"),
            ([{"protocol": "grpc", "url": "https://x.example.com"}], "Unknown channel protocol"),
            (
                [
                    {"protocol": "responses", "url": "https://a.example.com"},
                    {"protocol": "responses", "url": "https://b.example.com"},
                ],
                "listed twice",
            ),
            ([{"protocol": "responses"}], "needs an API URL"),
            ([{"protocol": "responses", "url": "ftp://x"}], "needs an API URL"),
            ([{"protocol": "responses", "url": "https://x.example.com", "models": [" "]}], "blank model"),
        ],
    )
    def test_rejects_doors_that_do_not_open(self, tmp_profiles_path, channels, message):
        add_profile(
            APIProfile(
                id="c1",
                name="Custom",
                endpoint_type="custom",
                api_key="k",
                url="https://example.com/anthropic",
            )
        )
        with pytest.raises(ValueError, match=message):
            update_profile("c1", {"channels": channels})

    def test_preset_responses_channel_may_omit_url(self, tmp_profiles_path):
        from frago.init.profile_manager import ProfileChannel

        add_profile(
            APIProfile(
                name="Ark",
                endpoint_type="volcengine_plan",
                api_key="k",
                channels=[ProfileChannel(protocol="responses", models=["ark-code-latest"])],
            )
        )

    def test_only_endpoint_profiles_carry_channels(self):
        from frago.init.profile_manager import ProfileChannel, _validate_profile

        with pytest.raises(ValueError, match="Only an endpoint connection"):
            _validate_profile(
                "VC",
                "vendor_cli",
                None,
                kind="vendor_cli",
                agent_type="agy",
                channels=[ProfileChannel(protocol="responses", url="https://x.example.com")],
            )


class TestAgyContextWindow:
    """agy 1.4.12 only accepts 256K / 512K / 900K tiers for contextWindow."""

    def test_rejects_invalid_agy_context_window_tier(self):
        from frago.init.profile_manager import _validate_profile

        with pytest.raises(ValueError, match="Antigravity context window must be one of"):
            _validate_profile(
                "Antigravity",
                "custom",
                "http://127.0.0.1:8080",
                agy_context_window="300K",
            )

    def test_saving_and_updating_agy_context_window_syncs_agy_settings(
        self, tmp_profiles_path, tmp_path
    ):
        agy_settings = tmp_path / "settings.json"
        agy_settings.write_text(
            json.dumps({"model": "Gemini 4 Argon (High)", "vimMode": True}),
            encoding="utf-8",
        )
        with patch("frago.agent_driver.drivers.agy._settings_path", return_value=agy_settings):
            add_profile(
                APIProfile(
                    id="agy00001",
                    name="Antigravity Gemini 4 Argon",
                    endpoint_type="custom",
                    api_key="sk-test",
                    url="http://127.0.0.1:8080",
                    default_model="gemini-4-argon-high",
                    agy_context_window="512K",
                )
            )
            saved_agy = json.loads(agy_settings.read_text(encoding="utf-8"))
            assert saved_agy["contextWindow"] == "512K"
            assert saved_agy["model"] == "Gemini 4 Argon (High)"

            update_profile("agy00001", {"agy_context_window": "900K"})
            assert get_profile("agy00001").agy_context_window == "900K"
            saved_agy = json.loads(agy_settings.read_text(encoding="utf-8"))
            assert saved_agy["contextWindow"] == "900K"

            update_profile("agy00001", {"agy_context_window": None})
            assert get_profile("agy00001").agy_context_window is None
            saved_agy = json.loads(agy_settings.read_text(encoding="utf-8"))
            assert "contextWindow" not in saved_agy

