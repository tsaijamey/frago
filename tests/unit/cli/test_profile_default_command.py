"""`frago profile default`：命令行这一侧的默认内核查看与设置。

盯的是三件事：

1. **不传参数只读**，不改任何东西——一条查看命令顺手改了配置，是最难查的那类事故。
2. **写的时候走与设置页同一道闸**：内核必须属于闭集、本机装得上、连得通，否则当场拒绝。
3. **worker 的「跟随」不落第二份值**：写 `follow` 之后配置文件里那个槽位是空的，
   而不是主槽位值的副本——副本会造出两个各自漂移的真源。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from frago.cli import profile_commands
from frago.init import agent_core, config_manager
from frago.init.models import Config


@pytest.fixture(autouse=True)
def isolated_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "frago-home" / "config.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config_manager, "CONFIG_PATH", path)
    monkeypatch.setattr(agent_core, "core_installed", lambda _t: True)
    monkeypatch.setattr(agent_core, "coreagent_connection_missing", lambda: False)
    return path


def _invoke(*args: str):
    return CliRunner().invoke(profile_commands.profile_group, ["default", *args])


class TestProfileDefaultCommand:
    def test_read_only_reports_both_slots(self) -> None:
        config_manager.save_config(Config(main_agent_kernel="claude"))

        res = _invoke()

        assert res.exit_code == 0
        assert "默认主 Agent" in res.output
        assert "claude" in res.output
        assert "跟随默认主 Agent" in res.output

    def test_setting_main_persists_through_the_contract(self, isolated_config: Path) -> None:
        res = _invoke("main", "codex")

        assert res.exit_code == 0
        assert config_manager.get_main_agent_kernel() == "codex"
        raw = json.loads(isolated_config.read_text(encoding="utf-8"))
        # 旧名跟着新名一起走，还没升级的读者看到的值得不变。
        assert raw["agent_core"] == "codex"
        assert raw["main_agent_kernel"] == "codex"

    def test_worker_follow_stores_nothing(self, isolated_config: Path) -> None:
        _invoke("main", "claude")
        _invoke("worker", "codex")
        assert config_manager.get_worker_agent_kernel() == "codex"

        res = _invoke("worker", "follow")

        assert res.exit_code == 0
        assert config_manager.get_worker_agent_kernel() is None
        raw = json.loads(isolated_config.read_text(encoding="utf-8"))
        assert raw["worker_agent_kernel"] is None

    def test_an_uninstalled_kernel_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(agent_core, "core_installed", lambda t: t != "agy")

        res = _invoke("main", "agy")

        assert res.exit_code != 0
        assert config_manager.get_main_agent_kernel() == "coreagent"

    def test_an_unknown_kernel_is_refused(self) -> None:
        res = _invoke("main", "ghost")

        assert res.exit_code != 0
        assert config_manager.get_main_agent_kernel() == "coreagent"

    def test_main_may_not_follow_itself(self) -> None:
        res = _invoke("main", "follow")

        assert res.exit_code != 0
        assert config_manager.get_main_agent_kernel() == "coreagent"

    def test_role_without_a_kernel_says_how_to_write_one(self) -> None:
        res = _invoke("main")

        assert res.exit_code != 0
        assert "profile default main" in res.output

    def test_kernel_defaults_are_listed_apart_from_connection_bindings(self) -> None:
        """两件事分开列：连接答「去连哪个模型」，内核默认答「启动哪一家工具」。"""
        lines = profile_commands._kernel_default_lines()

        assert len(lines) == 2
        assert lines[0].startswith("默认主 Agent")
        assert lines[1].startswith("默认 Worker")
