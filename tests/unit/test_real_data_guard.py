"""真人数据防护自身的回归测试（20260725 事故的护栏）。

事故经过见 tests/conftest.py 顶部。这里只钉两件事：
1. 模块级路径常量真的被改指到了临时目录，不再指向真人的家目录；
2. 万一有常量漏网，写真人数据位置会当场炸，而不是静默写成功。

第 2 条用 conftest 里的判定函数直接验，不真去碰 ~/.frago —— 测试自己
NEVER 拿真人数据当靶子。
"""

from pathlib import Path

import pytest

from tests.conftest import _PROTECTED_PATHS, _REAL_HOME, _is_protected


class TestPathsRedirected:
    """事故那条路：模块级常量在 import 期算死，打桩 Path.home() 对它无效。"""

    def test_main_config_no_longer_points_at_real_home(self):
        from frago.init import config_manager

        assert _REAL_HOME not in config_manager.CONFIG_PATH.parents
        assert "_fake_home" in str(config_manager.CONFIG_PATH)

    def test_save_then_load_cannot_touch_real_config(self):
        """事故当晚那句「存一份配置再读回来」，现在落在临时目录。"""
        from frago.init import config_manager
        from frago.init.models import Config

        config_manager.CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        config_manager.save_config(Config(init_completed=True))

        assert config_manager.load_config().init_completed is True
        assert not _is_protected(config_manager.CONFIG_PATH)

    @pytest.mark.parametrize(
        "module_name,attr",
        [
            ("frago.init.config_manager", "CONFIG_PATH"),
            ("frago.init.profile_manager", "PROFILES_PATH"),
            ("frago.init.configurator", "CLAUDE_SETTINGS_PATH"),
            ("frago.init.configurator", "CLAUDE_JSON_PATH"),
            ("frago.cli.hook_rules_commands", "RULES_PATH"),
            ("frago.def_.registry", "BOOKS_DIR"),
            ("frago.session.title_manager", "SESSIONS_JSON_PATH"),
            ("frago.recipes.usage_tracker", "USAGE_FILE"),
            # 会话存储的根：`storage.py` 里两个模块级常量都在 import 期算死，
            # 靠 `FRAGO_SESSION_DIR` 环境变量是罩不住的（那是给显式覆写用的）。
            # 用例一旦没打桩就建目录、写 metadata，落点就是真人的 ~/.frago/sessions。
            ("frago.session.storage", "DEFAULT_SESSION_DIR"),
            ("frago.session.storage", "DEFAULT_PROJECTS_DIR"),
        ],
    )
    def test_known_real_data_constants_are_redirected(self, module_name, attr):
        """挑几个真人数据里最值钱的：API 密钥、认证、规则库、知识库。"""
        import importlib

        module = importlib.import_module(module_name)
        assert not _is_protected(getattr(module, attr)), (
            f"{module_name}.{attr} 仍指向真人数据位置"
        )


class TestWriteGuard:
    """漏网兜底：判定函数必须认得出真人数据位置。"""

    @pytest.mark.parametrize("target", _PROTECTED_PATHS)
    def test_protected_roots_are_recognised(self, target):
        assert _is_protected(target)

    @pytest.mark.parametrize(
        "target",
        [
            _REAL_HOME / ".frago" / "config.json",
            _REAL_HOME / ".frago" / "profiles.json",
            _REAL_HOME / ".frago" / "books" / "registry.json",
            _REAL_HOME / ".claude" / "settings.json",
            _REAL_HOME / ".claude.json",
        ],
    )
    def test_files_under_protected_roots_are_recognised(self, target):
        assert _is_protected(target)

    @pytest.mark.parametrize(
        "target",
        [
            Path("/tmp/whatever.json"),
            _REAL_HOME / "Repos" / "frago" / "pyproject.toml",
            _REAL_HOME / "Documents" / "note.txt",
        ],
    )
    def test_unrelated_paths_are_not_flagged(self, target):
        """仓库自身在 ~/Repos 下，NEVER 因为在家目录内就被误拦。"""
        assert not _is_protected(target)

    def test_writing_real_config_raises(self):
        """守门人真的拦得住 —— 直接对着真人配置发起写入，必须炸。"""
        with pytest.raises(RuntimeError, match="20260725"):
            (_REAL_HOME / ".frago" / "config.json").write_text("{}")

    def test_opening_real_config_for_write_raises(self):
        # 故意不套 with：守门人必须在 open 返回之前就炸掉，
        # 真拿到句柄就说明防护已经失守。
        with pytest.raises(RuntimeError, match="真人数据"):
            open(_REAL_HOME / ".frago" / "config.json", "w")  # noqa: SIM115

    def test_deleting_real_config_raises(self):
        with pytest.raises(RuntimeError, match="真人数据"):
            (_REAL_HOME / ".frago" / "config.json").unlink()

    def test_reading_is_still_allowed(self):
        """只拦写与删。读不毁数据，且少数用例确实要读真实布局。"""
        target = _REAL_HOME / ".frago"
        assert _is_protected(target)
        target.exists()  # 不抛


class TestEnvScrubAndSpawnGuard:
    """2026-12-23 单测穿透事故回归防线：白名单式环境净化 + 真实进程硬总闸。"""

    def test_scrub_removes_host_identity_and_cli_agent_flags(self, monkeypatch):
        """模拟宿主注入 FRAGO_CLI_AGENT=agy 等变量，clean_frago_env 必须全部清除。"""
        import os

        from frago.session import async_dispatch
        from tests.conftest import clean_frago_env

        dirty = {
            "FRAGO_CLI_AGENT": "agy",
            "CLAUDECODE": "1",
            "CODEX_SANDBOX": "1",
            "FRAGO_EMPLOYEE_ID": "lenovo",
            "FRAGO_CLONE_DEPTH": "2",
            "FRAGO_SESSION_ID": "dirty-parent",
            "FRAGO_TEST_ALLOW_ASYNC_DISPATCH": "1",
        }
        for k, v in dirty.items():
            monkeypatch.setenv(k, v)

        clean_frago_env(monkeypatch)
        for k in dirty:
            assert k not in os.environ, f"{k} 未被 clean_frago_env 清理"

        # 即使开启 FRAGO_TEST_ALLOW_ASYNC_DISPATCH=1，也只能看到用例显式注入的值
        monkeypatch.setenv("FRAGO_TEST_ALLOW_ASYNC_DISPATCH", "1")
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "test-claude-only")
        assert async_dispatch.resolve_caller_session_id() == "test-claude-only"

    def test_autouse_scrub_isolates_outer_frago_cli_agent(self):
        """若外层进程注入了 FRAGO_CLI_AGENT/CLAUDECODE/FRAGO_SESSION_ID，本用例启动时已为空。"""
        import os

        for k in (
            "FRAGO_CLI_AGENT",
            "CLAUDECODE",
            "CODEX_SANDBOX",
            "FRAGO_CLONE_DEPTH",
            "FRAGO_SESSION_ID",
            "FRAGO_EMPLOYEE_ID",
        ):
            assert k not in os.environ, f"宿主残留 {k}={os.environ.get(k)!r} 穿透了 autouse 净化"

    @pytest.mark.parametrize(
        "cmd",
        [
            ["tmux", "list-sessions"],
            ["/usr/bin/tmux", "ls"],
            ["codex", "exec", "hi"],
            ["claude", "-p", "hi"],
            ["agy", "chat"],
            ["antigravity-cli", "--version"],
            ["opencode", "run"],
            ["frago-core", "--version"],
            ["sh", "-c", "tmux ls"],
            ["bash", "-c", "FRAGO_FOO=1 codex exec hi"],
            ["env", "FOO=1", "tmux", "ls"],
        ],
    )
    def test_spawn_guard_blocks_real_tmux_and_agents_run(self, cmd):
        """漏 mock 时试图真实启动 tmux 或外部 CLI Agent 必须立即抛出 RuntimeError。"""
        import subprocess

        with pytest.raises(RuntimeError, match="2026-12-23"):
            subprocess.run(cmd, check=False)

    def test_spawn_guard_blocks_popen_codex(self):
        import subprocess

        with pytest.raises(RuntimeError, match="codex"):
            subprocess.Popen(["codex", "--version"])

    def test_spawn_guard_allows_benign_readonly_commands(self):
        """常规无害只读命令（如 git、ps）绝不被硬总闸误拦（兼容 _get_process_start_time）。"""
        import os
        import subprocess

        res_git = subprocess.run(["git", "--version"], capture_output=True, text=True, check=False)
        assert res_git.returncode == 0
        res_ps = subprocess.run(
            ["ps", "-o", "pid=", "-p", str(os.getpid())],
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_ps.returncode == 0
        assert str(os.getpid()) in res_ps.stdout
