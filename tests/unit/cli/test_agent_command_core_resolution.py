"""`frago agent` 派活时内核怎么定：W1 显式 > W2 Worker 默认 > W3 跟随主默认。

**默认那一家本机跑不起来时当场失败（退出码 3），绝不静默换核。**

这条口径替换掉了从前那套「统一降级回自带内核并在 stderr 亮一句换核说明」：
后台派活没有人当场看见警示条，悄悄换一家等于让人以为自己在用 `agy` 跑批、
实际跑在完全不同的模型与工具链上。换不换是人的决定，不是这条命令替他做的。
"""

from __future__ import annotations

import inspect

import pytest
from click.testing import CliRunner

from frago.cli import agent_command
from frago.init import agent_core, config_manager
from frago.init.models import Config
from frago.init.profile_manager import KIND_ENDPOINT, KIND_VENDOR_CLI, APIProfile

_EXIT_ERROR = 3


@pytest.fixture(autouse=True)
def isolated_config(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """把 config.json 指向临时目录：这些用例会写默认槽位，不能碰真人的 ~/.frago。

    同时把「自带内核有没有配连接」钉成「配了」：那条判据读的是本机真实的
    profiles.json，不钉住的话这几条用例的结果取决于跑测试的机器上配过什么。
    要验缺连接那条路，用例自己再打一次桩。
    """
    path = tmp_path / "frago-home" / "config.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config_manager, "CONFIG_PATH", path)
    monkeypatch.setattr(agent_core, "coreagent_connection_missing", lambda: False)
    return path


def _agy_bound_profile() -> APIProfile:
    return APIProfile(
        id="agy-cli",
        name="Antigravity",
        kind=KIND_VENDOR_CLI,
        endpoint_type="custom",
        agent_type="agy",
    )


class TestResolveWorkerAgentCore:
    def test_docstring_names_the_no_silent_switch_contract(self) -> None:
        doc = inspect.getdoc(agent_command._resolve_worker_agent_core)
        assert doc is not None
        # 文档必须点出「谁说了算」与「不许换核」两件事，别处改口径时这里会先红。
        assert "project_role_kernel_decision" in doc
        assert "静默换核" in doc
        assert "W1" in doc and "W2" in doc and "W3" in doc

    def test_uses_bound_connection_core_when_worker_slot_is_unset(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(agent_core, "core_installed", lambda t: t == "agy")
        config_manager.save_config(Config(main_agent_kernel="coreagent"))
        bound = _agy_bound_profile()
        monkeypatch.setattr(agent_command, "_worker_bound_connection", lambda _a=None: bound)

        core, conn, note = agent_command._resolve_worker_agent_core(None, bound)
        assert core == "agy"
        assert conn == bound
        assert note is None

    def test_worker_slot_wins_over_the_bound_connection(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 设置页明确指定了「默认 Worker」，它压过连接自带的内核。
        monkeypatch.setattr(agent_core, "core_installed", lambda _t: True)
        config_manager.save_config(
            Config(main_agent_kernel="claude", worker_agent_kernel="opencode")
        )
        bound = _agy_bound_profile()
        monkeypatch.setattr(
            agent_command,
            "_worker_bound_connection",
            lambda agent_type=None: bound if agent_type == "agy" else None,
        )

        core, _conn, note = agent_command._resolve_worker_agent_core(None, bound)
        assert core == "opencode"
        assert note is None

    def test_explicit_agent_type_wins_and_is_not_availability_checked(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(agent_core, "core_installed", lambda _t: False)
        config_manager.save_config(Config(main_agent_kernel="claude"))

        core, _conn, note = agent_command._resolve_worker_agent_core("agy", None)
        assert core == "agy"
        assert note is None

    def test_worker_default_not_installed_errors_instead_of_switching(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(agent_core, "core_installed", lambda t: t == "coreagent")
        config_manager.save_config(
            Config(main_agent_kernel="coreagent", worker_agent_kernel="opencode")
        )

        with pytest.raises(agent_core.AgentKernelUnavailable) as excinfo:
            agent_command._resolve_worker_agent_core(None, None)
        assert excinfo.value.kernel == "opencode"
        assert excinfo.value.role == "worker"

    def test_bound_connection_core_not_installed_errors_instead_of_switching(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(agent_core, "core_installed", lambda t: t == "coreagent")
        config_manager.save_config(Config(main_agent_kernel="coreagent"))
        bound = _agy_bound_profile()

        with pytest.raises(agent_core.AgentKernelUnavailable) as excinfo:
            agent_command._resolve_worker_agent_core(None, bound)
        # 选中仍是那个不可用的内核 —— 拦下的意思就是「不许换」。
        assert excinfo.value.kernel == "agy"

    def test_following_an_uninstalled_main_default_also_errors(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(agent_core, "core_installed", lambda t: t == "coreagent")
        config_manager.save_config(Config(main_agent_kernel="claude"))

        with pytest.raises(agent_core.AgentKernelUnavailable) as excinfo:
            agent_command._resolve_worker_agent_core(None, None)
        assert excinfo.value.kernel == "claude"

    def test_rebinds_the_connection_to_the_kernel_that_actually_runs(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(agent_core, "core_installed", lambda _t: True)
        config_manager.save_config(
            Config(main_agent_kernel="coreagent", worker_agent_kernel="coreagent")
        )
        core_conn = APIProfile(
            id="ds-core",
            name="DeepSeek Core",
            kind=KIND_ENDPOINT,
            endpoint_type="deepseek",
            api_key="sk-test",
        )
        monkeypatch.setattr(
            agent_command,
            "_worker_bound_connection",
            lambda agent_type=None: core_conn if agent_type == "coreagent" else None,
        )

        core, conn, _note = agent_command._resolve_worker_agent_core(None, None)
        assert core == "coreagent"
        assert conn is core_conn


class TestCliAgentRunFailsLoudly:
    """CLI 这一层：默认内核不可用时退出码 3，报错里带得走修复路径。"""

    @pytest.fixture(autouse=True)
    def no_bound_connection(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """把 worker 绑定连接摘掉：这几条要验的是默认槽位，不是本机 profiles.json。"""
        monkeypatch.setattr(agent_command, "_worker_bound_connection", lambda _a=None: None)

    def test_exits_3_when_the_default_core_is_not_installed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config_manager.save_config(Config(main_agent_kernel="claude"))

        def _not_driver(*_args, **_kwargs):
            raise AssertionError("默认内核不可用时不该走到驱动层")

        monkeypatch.setattr(agent_command, "_run_tmux_driver", _not_driver)
        monkeypatch.setattr(agent_command, "_run_kernel", _not_driver)
        monkeypatch.setattr(agent_core, "core_installed", lambda _t: False)

        res = CliRunner().invoke(agent_command.agent_run, ["hello"])

        assert res.exit_code == _EXIT_ERROR
        assert "claude" in res.stderr
        assert "--agent-type" in res.stderr

    def test_runs_the_configured_worker_slot_when_it_is_installed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config_manager.save_config(
            Config(main_agent_kernel="claude", worker_agent_kernel="coreagent")
        )
        monkeypatch.setattr(agent_core, "core_installed", lambda _t: True)
        seen: dict[str, object] = {}

        def _kernel(_prompt_text, *, agent_type, **_kwargs):
            seen["agent_type"] = agent_type

        monkeypatch.setattr(agent_command, "_run_kernel", _kernel)
        res = CliRunner().invoke(agent_command.agent_run, ["hello"])

        assert res.exit_code == 0, res.stderr
        assert seen["agent_type"] == "coreagent"
