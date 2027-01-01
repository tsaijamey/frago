"""PM-RELEASE-20261230-ONTOLOGY-STARTUP-READINESS-1 全链路单元测试。

覆盖范围：
1. D1 (agy 方案 1A)：全新空 HOME 幂等补齐 settings.json.colorScheme 与 cache/onboarding.json，
   严守零遥测、零覆写既有用户配置、零阻塞坏文件与二次调用零字节写入；
2. D2 (claude 首次引导补缺) + D3 (Tier A 会话级源头静音)：claude 补 hasCompletedOnboarding 且
   会话级注 DISABLE_AUTOUPDATER=1；codex 注入 notice 静音参数；opencode 注入
   OPENCODE_DISABLE_AUTOUPDATE=1 + autoupdate:false，并升级 Update 弹窗至就绪前 Tier C 兜底；
3. Tier D 就绪前秒级 fail-fast 阻断探针（agy 引导屏、codex 单写者锁、claude 登录墙、
   opencode 权限框、进程闪退与超时），确认 ≤ 5s 秒级中断并清理半死 tmux 壳；
4. 闸门 3 同心圆契约护栏（prepare_kernel_startup_readiness / diagnose_harness_startup_block）
   及纯只读体检零落盘、零外网约束；
5. 闸门 4 四大消费端统一切流：
   - 飞书 / primary/dispatcher.py（零「服务启动异常」，覆盖 TUI 与 CoreAgent）；
   - WebUI routes/workbench.py（409 含精准 reason_code 且不再把引导/超时错标为 startup_process_exited）
     与 workbench_new_session.py；
   - CLI cli/agent_command.py（D4 方案 3A：Tier D 人工阻断返退出码 2 + error_code，系统故障返 3）；
   - frago doctor --json 与 GET /api/init/diagnostics（增量暴露只读 kernels_readiness）。
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from frago.agent_driver.driver import LaunchCtx, load_driver
from frago.agent_driver.drivers import agy as agy_driver
from frago.agent_driver.drivers import claude as claude_driver
from frago.agent_driver.drivers import codex as codex_driver
from frago.agent_driver.drivers import opencode as opencode_driver
from frago.agent_driver.startup_readiness import (
    diagnose_harness_startup_block,
    prepare_kernel_startup_readiness,
    probe_all_kernels_readiness,
    probe_coreagent_readiness,
)
from frago.agent_driver.tmux_session import (
    TmuxAgentSession,
    TmuxSendError,
    TmuxStartupError,
    TmuxUnavailableError,
)
from frago.cli import agent_command
from frago.cli.doctor_command import doctor as doctor_cli_cmd
from frago.init.profile_manager import APIProfile
from frago.ontology import (
    KERNEL_STARTUP_POLICY_VERSION,
    SESSION_LAUNCH_FAILURE_CODES,
    ActionContractError,
    OntologyIntrospector,
    ProjectionValidationError,
    classify_launch_failure_reason,
)
from frago.ontology.runtime import _DIAGNOSIS_FORBIDDEN_NOTICE_RE
from frago.server.app import create_app
from frago.server.services import coreagent_runner, session_send, workbench_new_session
from frago.server.services.primary import dispatcher as pa_dispatcher
from frago.server.services.primary_agent_service import PrimaryAgentService
from frago.session import service as session_service_mod


class _VirtualClock:
    def __init__(self) -> None:
        self.now = 0.0

    def sleep(self, seconds: float) -> None:
        self.now += max(seconds, 0.1)

    def __call__(self) -> float:
        return self.now


class _FakeTmuxRunner:
    """支持按拍演化屏面、记录 env/按键/kill-session 的可控 tmux 替身。"""

    def __init__(
        self,
        panes: list[str],
        *,
        vanish_on_poll: int | None = None,
        on_escape_next_pane: str | None = None,
    ) -> None:
        self.panes = list(panes)
        self.vanish_on_poll = vanish_on_poll
        self.on_escape_next_pane = on_escape_next_pane
        self.poll_count = 0
        self.alive = False
        self.calls: list[list[str]] = []
        self.env_flags: dict[str, str] = {}
        self.sent_keys: list[str] = []
        self.killed = False
        self.launch_body = ""

    def __call__(self, argv: list[str]) -> str:
        self.calls.append(list(argv))
        idx = 3 if len(argv) >= 3 and argv[1] == "-L" else 1
        sub = argv[idx] if idx < len(argv) else ""
        args = argv[idx + 1 :]

        if sub == "-V":
            return "tmux 3.4\n"
        if sub == "new-session":
            self.alive = True
            self.poll_count = 0
            for i, tok in enumerate(args):
                if tok == "-e" and i + 1 < len(args) and "=" in args[i + 1]:
                    k, v = args[i + 1].split("=", 1)
                    self.env_flags[k] = v
                if tok == "-c" and i + 1 < len(args):
                    self.launch_body = args[i + 1]
            return ""
        if sub == "has-session":
            if not self.alive:
                raise subprocess.CalledProcessError(1, argv)
            return ""
        if sub == "capture-pane":
            if not self.alive:
                raise subprocess.CalledProcessError(1, argv)
            if self.vanish_on_poll is not None and self.poll_count >= self.vanish_on_poll:
                self.alive = False
                raise subprocess.CalledProcessError(1, argv)
            cur = self.panes[min(self.poll_count, len(self.panes) - 1)]
            self.poll_count += 1
            return cur
        if sub == "send-keys":
            key = args[-1] if args else ""
            self.sent_keys.append(key)
            if key == "Escape" and self.on_escape_next_pane is not None:
                self.panes = [self.on_escape_next_pane]
                self.poll_count = 0
            return ""
        if sub == "kill-session":
            self.alive = False
            self.killed = True
            return ""
        return ""


class TestDecisionD1AgyOnboardingSeed:
    def test_fresh_home_seeds_color_scheme_and_onboarding_zero_telemetry_and_idempotent(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app_dir = tmp_path / "antigravity-cli"
        ws = tmp_path / "workspace"
        ws.mkdir()
        monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(app_dir))
        monkeypatch.setattr(agy_driver, "_locate", lambda: "/usr/local/bin/agy")

        # 1. 纯只读探测：零落盘、准确报 needs_auto_prepare
        before = prepare_kernel_startup_readiness(
            agent_kernel_id="agy",
            cwd=str(ws),
            delivery_surface="external_channel",
            allow_config_seed=False,
            policy_version=KERNEL_STARTUP_POLICY_VERSION,
        )
        assert before["status"] == "needs_auto_prepare"
        assert before["telemetry_enabled"] is False
        assert not (app_dir / "settings.json").exists()
        assert not (app_dir / "cache" / "onboarding.json").exists()

        # 2. 启用 Tier B 幂等补齐（方案 1A）
        after = prepare_kernel_startup_readiness(
            agent_kernel_id="agy",
            cwd=str(ws),
            delivery_surface="external_channel",
            allow_config_seed=True,
            policy_version=KERNEL_STARTUP_POLICY_VERSION,
        )
        assert after["status"] == "ready"
        assert after["telemetry_enabled"] is False

        settings = json.loads((app_dir / "settings.json").read_text(encoding="utf-8"))
        assert settings["colorScheme"] == "dark"
        assert os.path.realpath(ws) in settings["trustedWorkspaces"]
        # 严格零遥测键
        for k in settings:
            assert "telemetry" not in k.lower()

        onboarding_path = app_dir / "cache" / "onboarding.json"
        onboarding = json.loads(onboarding_path.read_text(encoding="utf-8"))
        assert onboarding == {
            "consumerOnboardingComplete": True,
            "enterpriseOnboardingComplete": False,
            "onboardingComplete": True,
        }

        # 3. 幂等性：再次执行零字节写入（mtime 与内容不变）
        s_path = app_dir / "settings.json"
        s_stat_1 = s_path.stat()
        o_stat_1 = onboarding_path.stat()
        s_bytes_1 = s_path.read_bytes()
        o_bytes_1 = onboarding_path.read_bytes()

        second = prepare_kernel_startup_readiness(
            agent_kernel_id="agy",
            cwd=str(ws),
            delivery_surface="external_channel",
            allow_config_seed=True,
            policy_version=KERNEL_STARTUP_POLICY_VERSION,
        )
        assert second["status"] == "ready"
        assert s_path.stat().st_mtime_ns == s_stat_1.st_mtime_ns
        assert onboarding_path.stat().st_mtime_ns == o_stat_1.st_mtime_ns
        assert s_path.read_bytes() == s_bytes_1
        assert onboarding_path.read_bytes() == o_bytes_1

    def test_symlink_workspace_seeds_missing_logical_path_for_readiness(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app_dir = tmp_path / "antigravity-cli"
        app_dir.mkdir(parents=True)
        real_ws = tmp_path / "real-ws"
        real_ws.mkdir()
        link_ws = tmp_path / "link-ws"
        link_ws.symlink_to(real_ws)
        monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(app_dir))
        monkeypatch.setattr(agy_driver, "_locate", lambda: "/usr/local/bin/agy")

        real_path = os.path.realpath(real_ws)
        logical_path = os.path.normpath(os.path.abspath(str(link_ws)))

        # 模拟仅写入 realpath 的旧态：probe 必须识别缺口，prepare 补齐逻辑软链路径
        (app_dir / "settings.json").write_text(
            json.dumps({"colorScheme": "dark", "trustedWorkspaces": [real_path]}),
            encoding="utf-8",
        )
        (app_dir / "cache").mkdir(parents=True)
        (app_dir / "cache" / "onboarding.json").write_text(
            json.dumps({"onboardingComplete": True}),
            encoding="utf-8",
        )

        before = prepare_kernel_startup_readiness(
            agent_kernel_id="agy",
            cwd=str(link_ws),
            delivery_surface="external_channel",
            allow_config_seed=False,
            policy_version=KERNEL_STARTUP_POLICY_VERSION,
        )
        assert before["status"] == "needs_auto_prepare"
        assert "seed_agy_workspace_trust" in before["auto_prepare_actions"]

        after = prepare_kernel_startup_readiness(
            agent_kernel_id="agy",
            cwd=str(link_ws),
            delivery_surface="external_channel",
            allow_config_seed=True,
            policy_version=KERNEL_STARTUP_POLICY_VERSION,
        )
        assert after["status"] == "ready"
        settings = json.loads((app_dir / "settings.json").read_text(encoding="utf-8"))
        assert real_path in settings["trustedWorkspaces"]
        assert logical_path in settings["trustedWorkspaces"]

    def test_preserves_existing_color_scheme_model_and_never_clobbers_corrupt_files(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app_dir = tmp_path / "antigravity-cli"
        app_dir.mkdir(parents=True)
        ws = tmp_path / "ws"
        ws.mkdir()
        monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(app_dir))
        monkeypatch.setattr(agy_driver, "_locate", lambda: "/usr/local/bin/agy")

        (app_dir / "settings.json").write_text(
            json.dumps(
                {
                    "colorScheme": "tokyo night",
                    "model": "gemini-4-neon-xhigh",
                    "customUserFlag": 42,
                }
            ),
            encoding="utf-8",
        )
        (app_dir / "cache").mkdir(parents=True)
        (app_dir / "cache" / "onboarding.json").write_text("{corrupt json", encoding="utf-8")

        prepare_kernel_startup_readiness(
            agent_kernel_id="agy",
            cwd=str(ws),
            delivery_surface="webui_workbench",
            allow_config_seed=True,
            policy_version=KERNEL_STARTUP_POLICY_VERSION,
        )
        saved = json.loads((app_dir / "settings.json").read_text(encoding="utf-8"))
        assert saved["colorScheme"] == "tokyo night"
        assert saved["model"] == "gemini-4-neon-xhigh"
        assert saved["customUserFlag"] == 42
        # 损坏的 onboarding.json 原样保留、绝不覆写
        assert (app_dir / "cache" / "onboarding.json").read_text(encoding="utf-8") == "{corrupt json"


class TestDecisionsD2D3ClaudeCodexOpencode:
    def test_claude_d2_onboarding_seed_and_d3_tier_a_disable_autoupdater(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cfg_dir = tmp_path / "claude-cfg"
        ws = tmp_path / "ws"
        ws.mkdir()
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(cfg_dir))
        monkeypatch.setattr(claude_driver, "find_claude_cli", lambda: "/usr/local/bin/claude")

        cfg_dir.mkdir(parents=True)
        claude_json = cfg_dir / ".claude.json"
        claude_json.write_text(json.dumps({"theme": "light", "userID": "u1"}), encoding="utf-8")

        snap = prepare_kernel_startup_readiness(
            agent_kernel_id="claude",
            cwd=str(ws),
            delivery_surface="native_terminal",
            allow_config_seed=True,
            policy_version=KERNEL_STARTUP_POLICY_VERSION,
        )
        assert snap["status"] == "ready"
        saved = json.loads(claude_json.read_text(encoding="utf-8"))
        assert saved["hasCompletedOnboarding"] is True
        assert saved["theme"] == "light"
        assert saved["userID"] == "u1"

        # 幂等零重写
        mtime_1 = claude_json.stat().st_mtime_ns
        claude_driver._ensure_onboarding_completed()
        assert claude_json.stat().st_mtime_ns == mtime_1

        # Tier A：open() 向 tmux 注入 DISABLE_AUTOUPDATER=1，且用户显式传入值优先
        clock = _VirtualClock()
        fake = _FakeTmuxRunner(["\n❯ \n"])
        sess = TmuxAgentSession(
            "c-d3-1",
            load_driver("claude"),
            cwd=str(ws),
            runner=fake,
            clock=clock,
            sleep=clock.sleep,
        )
        sess.open(ready_timeout_s=5.0)
        assert fake.env_flags.get("DISABLE_AUTOUPDATER") == "1"

        fake_override = _FakeTmuxRunner(["\n❯ \n"])
        sess2 = TmuxAgentSession(
            "c-d3-2",
            load_driver("claude"),
            cwd=str(ws),
            env={"DISABLE_AUTOUPDATER": "0"},
            runner=fake_override,
            clock=clock,
            sleep=clock.sleep,
        )
        sess2.open(ready_timeout_s=5.0)
        assert fake_override.env_flags.get("DISABLE_AUTOUPDATER") == "0"

    def test_codex_tier_a_notice_flags_and_readonly_probe(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        codex_home = tmp_path / "codex-home"
        ws = tmp_path / "ws"
        ws.mkdir()
        monkeypatch.setenv("CODEX_HOME", str(codex_home))
        monkeypatch.setattr(codex_driver, "find_agent_cli", lambda _n: "/usr/local/bin/codex")

        # 纯只读体检零落盘
        before = prepare_kernel_startup_readiness(
            agent_kernel_id="codex",
            cwd=str(ws),
            delivery_surface="native_terminal",
            allow_config_seed=False,
            policy_version=KERNEL_STARTUP_POLICY_VERSION,
        )
        assert before["status"] == "needs_auto_prepare"
        assert not (codex_home / "config.toml").exists()

        cmd = codex_driver._launch(LaunchCtx(cwd=str(ws), session_id="cx1"))
        assert "-c check_for_update_on_startup=false" in cmd
        assert "-c notice.hide_full_access_warning=true" in cmd
        assert "-c notice.hide_rate_limit_model_nudge=true" in cmd

    def test_opencode_d3_source_silence_and_tier_c_pre_ready_modal_dismiss(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(opencode_driver, "_standalone_flag", lambda: "")
        driver = load_driver("opencode")

        # Tier A：session_env 与 profile_env 同时静音更新弹窗
        assert driver.session_env is not None
        s_env = driver.session_env(LaunchCtx(cwd=str(tmp_path), session_id="oc1"))
        assert s_env["OPENCODE_DISABLE_AUTOUPDATE"] == "1"
        assert json.loads(s_env["OPENCODE_CONFIG_CONTENT"])["autoupdate"] is False

        prof = APIProfile(
            id="p1",
            name="test",
            endpoint_type="deepseek",
            api_key="sk-test",
            default_model="deepseek-chat",
        )
        assert driver.profile_env is not None
        p_env = driver.profile_env(prof)
        assert p_env["OPENCODE_DISABLE_AUTOUPDATE"] == "1"
        assert json.loads(p_env["OPENCODE_CONFIG_CONTENT"])["autoupdate"] is False

        # Tier C：就绪前弹 Update available 时，open() 轮询内发 Escape 消解并进入就绪态
        clock = _VirtualClock()
        fake = _FakeTmuxRunner(
            panes=["╭─ Update 2.7.0 available ─╮\n  Press Esc to dismiss\n"],
            on_escape_next_pane="┃  Build · deepseek frago-profile\n",
        )
        sess = TmuxAgentSession(
            "oc-modal-1",
            driver,
            cwd=str(tmp_path),
            runner=fake,
            clock=clock,
            sleep=clock.sleep,
            poll_interval_s=0.5,
        )
        sess.open(ready_timeout_s=10.0)
        assert sess.status == "ready"
        assert fake.sent_keys == ["Escape"]
        assert fake.env_flags.get("OPENCODE_DISABLE_AUTOUPDATE") == "1"

        # 红线核验：任何驱动的 Tier C 都严禁模拟方向键/Tab/Enter
        for kernel in ("agy", "claude", "codex", "opencode"):
            spec = load_driver(kernel).facets.startup_readiness.spec
            assert spec is not None
            for h in spec.pre_ready_modal_handlers:
                assert h.max_attempts <= 2
                assert "wizard" not in h.name.lower()


class TestTierDFailFastAndGate3Guardrails:
    @pytest.mark.parametrize(
        ("kernel", "pane", "expected_code"),
        [
            (
                "agy",
                "Choose your color scheme:\n  dark\n  light\n[Next]",
                "startup_onboarding_required",
            ),
            (
                "agy",
                "Terms of Service & Data Use\n[ ] Help improve Antigravity\n[Done]",
                "startup_onboarding_required",
            ),
            (
                "codex",
                "Error: thread abc already has an active writer (code -32600)",
                "startup_single_writer_locked",
            ),
            (
                "codex",
                "This conversation is open in another app.\nClose it there and press R.",
                "startup_single_writer_locked",
            ),
            (
                "claude",
                "Error: Not logged in. Please run /login to continue.",
                "startup_auth_required",
            ),
            (
                "opencode",
                "△ Permission required\nAllow once  Always allow  Reject",
                "startup_modal_blocked",
            ),
        ],
    )
    def test_open_fails_fast_within_5s_and_kills_half_dead_tmux(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        kernel: str,
        pane: str,
        expected_code: str,
    ) -> None:
        monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(tmp_path / "agy"))
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
        monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
        monkeypatch.setattr(opencode_driver, "_standalone_flag", lambda: "")

        clock = _VirtualClock()
        fake = _FakeTmuxRunner([pane])
        sess = TmuxAgentSession(
            f"ff-{kernel}",
            load_driver(kernel),
            cwd=str(tmp_path),
            runner=fake,
            clock=clock,
            sleep=clock.sleep,
            poll_interval_s=0.5,
        )
        with pytest.raises(TmuxStartupError) as exc_info:
            sess.open(ready_timeout_s=30.0)

        assert exc_info.value.reason_code == expected_code
        assert exc_info.value.kernel == kernel
        # 秒级 fail-fast，绝不空等满 30 秒
        assert clock.now <= 5.0
        assert fake.killed is True
        assert sess.status == "dead"

    def test_vanished_and_genuine_timeout_classified_accurately(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(tmp_path / "agy"))
        clock = _VirtualClock()
        fake_vanish = _FakeTmuxRunner(["booting..."], vanish_on_poll=1)
        sess = TmuxAgentSession(
            "vanish-1",
            load_driver("agy"),
            cwd=str(tmp_path),
            runner=fake_vanish,
            clock=clock,
            sleep=clock.sleep,
            poll_interval_s=0.5,
        )
        with pytest.raises(TmuxStartupError) as exc_v:
            sess.open(ready_timeout_s=10.0)
        assert exc_v.value.reason_code == "startup_process_exited"

        clock2 = _VirtualClock()
        fake_blank = _FakeTmuxRunner(["loading..."])
        sess2 = TmuxAgentSession(
            "timeout-1",
            load_driver("agy"),
            cwd=str(tmp_path),
            runner=fake_blank,
            clock=clock2,
            sleep=clock2.sleep,
            poll_interval_s=0.5,
        )
        with pytest.raises(TmuxStartupError) as exc_t:
            sess2.open(ready_timeout_s=2.0)
        assert exc_t.value.reason_code == "startup_not_ready"

    def test_gate3_contracts_reject_illegal_inputs_and_zero_network_in_readiness_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with pytest.raises(ActionContractError):
            prepare_kernel_startup_readiness(
                agent_kernel_id="nonexistent_kernel",
                cwd=str(tmp_path),
                delivery_surface="native_terminal",
                allow_config_seed=False,
                policy_version=KERNEL_STARTUP_POLICY_VERSION,
            )
        with pytest.raises(ActionContractError):
            prepare_kernel_startup_readiness(
                agent_kernel_id="agy",
                cwd=str(tmp_path),
                delivery_surface="native_terminal",
                allow_config_seed=False,
                policy_version="9.9.9",
            )
        with pytest.raises(ActionContractError):
            diagnose_harness_startup_block(
                agent_kernel_id="agy",
                delivery_surface="external_channel",
                pane_tail="",
                explicit_reason_code="illegal_reason_code",
            )

        # 红线：启动前准备与只读体检路径零外部网络请求
        def _forbid_network(*_a: Any, **_kw: Any) -> None:
            raise AssertionError("Startup readiness path MUST NOT make external network calls")

        monkeypatch.setattr(socket, "create_connection", _forbid_network)
        monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(tmp_path / "agy-net"))
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-net"))
        monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-net"))
        snaps = probe_all_kernels_readiness(cwd=str(tmp_path))
        assert set(snaps.keys()) == {"claude", "codex", "opencode", "agy", "coreagent"}
        for k, entry in snaps.items():
            assert entry["kernel"] == k
            assert entry["telemetry_enabled"] is False


class TestWP3FourConsumerSurfaces:
    @pytest.mark.parametrize(
        ("exc", "must_contain"),
        [
            (
                TmuxStartupError(
                    "frago-agent-1",
                    "Choose your color scheme:\n[Next]",
                    reason_code="startup_onboarding_required",
                    kernel="agy",
                ),
                "初始化引导",
            ),
            (
                TmuxStartupError(
                    "frago-agent-2",
                    "Please run /login",
                    reason_code="startup_auth_required",
                    kernel="claude",
                ),
                "登录状态",
            ),
            (
                TmuxStartupError(
                    "frago-agent-3",
                    "This conversation is open in another app",
                    reason_code="startup_single_writer_locked",
                    kernel="codex",
                ),
                "其他终端窗口",
            ),
            (
                TmuxStartupError("frago-agent-4", ""),
                "启动响应超时",
            ),
            (
                coreagent_runner.CoreAgentUnavailable("frago-core missing"),
                "运行组件未就绪",
            ),
        ],
    )
    def test_feishu_dispatcher_uses_ontology_notice_and_never_says_service_startup_error(
        self, monkeypatch: pytest.MonkeyPatch, exc: Exception, must_contain: str
    ) -> None:
        async def _run() -> None:
            svc = PrimaryAgentService.__new__(PrimaryAgentService)
            svc.__init__()
            svc._build_bootstrap_prompt = lambda **kw: ("BOOT", "route")  # type: ignore[method-assign]
            svc._wait_until_truly_idle = AsyncMock(return_value=None)  # type: ignore[method-assign]
            svc._should_rotate = lambda tid=None: False  # type: ignore[method-assign]
            notices: list[str] = []

            async def _spy_deliver(text: str, _route: dict[str, Any]) -> dict[str, Any]:
                notices.append(text)
                return {"status": "ok", "advance_marker": True}

            svc.deliver = _spy_deliver  # type: ignore[method-assign]
            monkeypatch.setattr(pa_dispatcher.asyncio, "sleep", AsyncMock(return_value=None))
            monkeypatch.setattr("frago.telemetry.trace.trace_entry", lambda **kw: None)

            class _Runner:
                def session(self, _k: str) -> Any:
                    return None

                def evict(self, _k: str) -> bool:
                    return True

                def run(self, _k: str, _p: str, **_kw: Any) -> Any:
                    raise exc

            svc._pa_tmux_runner = _Runner()
            kernel = (
                "coreagent"
                if isinstance(exc, coreagent_runner.CoreAgentUnavailable)
                else (getattr(exc, "kernel", None) or "agy")
            )
            fake_resolver = SimpleNamespace(
                resolve=lambda *a, **kw: SimpleNamespace(
                    agent_kernel=kernel,
                    cwd="/tmp",
                    env={},
                    model=None,
                    profile_id="",
                    kernel_profile_id="",
                    employee_id=None,
                    fingerprint="fp-1",
                    skills=[],
                    business_context_block="",
                )
            )
            tid = f"feishu:oc_test_{id(exc)}"
            group = [
                {
                    "type": "user_message",
                    "msg_id": "om_1",
                    "channel": "feishu",
                    "conv_key": tid,
                    "prompt": "测试",
                    "reply_context": {"chat_id": "oc_1", "message_id": "om_1"},
                }
            ]
            with patch(
                "frago.server.services.routing.channel_route_resolver.get_channel_route_resolver",
                return_value=fake_resolver,
            ):
                await pa_dispatcher.dispatch_group_tmux(svc, tid, group, "__fallback__", "SYS")

            assert len(notices) == 1
            msg = notices[0]
            assert must_contain in msg
            assert "服务启动异常" not in msg
            assert "TmuxStartupError" not in msg
            assert "/Users/" not in msg

        asyncio.run(_run())

    def test_workbench_409_and_new_session_humanize_return_accurate_reason_code(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sid = "9f542db0-564f-4614-895d-75b95d2cccc6"
        client = TestClient(
            create_app(),
            base_url="http://127.0.0.1:8093",
            client=("127.0.0.1", 50000),
        )

        # 1. 首次引导不再被错标为 startup_process_exited
        onboard_exc = TmuxStartupError(
            "frago-agent-x",
            "Choose your color scheme:\n[Next]",
            reason_code="startup_onboarding_required",
            kernel="agy",
        )
        fake_svc = SimpleNamespace(
            enqueue_or_dispatch_next_task=MagicMock(side_effect=onboard_exc),
            interrupt_and_restart_send=MagicMock(side_effect=onboard_exc),
        )
        monkeypatch.setattr(session_service_mod, "get_default_session_service", lambda: fake_svc)
        resp = client.post(f"/api/workbench/sessions/{sid}/send", json={"text": "hi"})
        assert resp.status_code == 409
        body = resp.json()
        assert body["reason_code"] == "startup_onboarding_required"
        assert body["error_kind"] == "startup_onboarding_required"
        assert body["error_kind"] != "startup_process_exited"
        assert "初始化引导" in body["detail"]
        assert "agy" not in body["detail"].lower()

        # 2. 纯超时不再被错标为 startup_process_exited
        timeout_exc = TmuxStartupError("frago-agent-x", "blank waiting screen")
        fake_svc2 = SimpleNamespace(
            enqueue_or_dispatch_next_task=MagicMock(side_effect=timeout_exc),
        )
        monkeypatch.setattr(session_service_mod, "get_default_session_service", lambda: fake_svc2)
        resp2 = client.post(f"/api/workbench/sessions/{sid}/send", json={"text": "hi"})
        assert resp2.status_code == 409
        body2 = resp2.json()
        assert body2["reason_code"] == "startup_not_ready"
        assert body2["error_kind"] == "startup_not_ready"
        assert body2["error_kind"] != "startup_process_exited"

        # 3. workbench_new_session._humanize_launch_error 统一消费本体真源
        human_msg = workbench_new_session._humanize_launch_error("Antigravity CLI", onboard_exc)
        assert "Antigravity CLI" in human_msg
        assert "初始化引导" in human_msg
        assert classify_launch_failure_reason(onboard_exc) == "startup_onboarding_required"

    @pytest.mark.parametrize(
        ("exc", "expected_rc", "expected_status", "expected_code"),
        [
            (
                TmuxStartupError(
                    "frago-agent-cli",
                    "Choose your color scheme",
                    reason_code="startup_onboarding_required",
                    kernel="agy",
                ),
                2,
                "needs_input",
                "startup_onboarding_required",
            ),
            (
                TmuxStartupError(
                    "frago-agent-cli",
                    "Please run /login",
                    reason_code="startup_auth_required",
                    kernel="claude",
                ),
                2,
                "needs_input",
                "startup_auth_required",
            ),
            (
                TmuxStartupError(
                    "frago-agent-cli",
                    "already has an active writer",
                    reason_code="startup_single_writer_locked",
                    kernel="codex",
                ),
                2,
                "needs_input",
                "startup_single_writer_locked",
            ),
            (
                TmuxStartupError(
                    "frago-agent-cli",
                    "quota exceeded",
                    reason_code="startup_quota_or_billing_blocked",
                    kernel="agy",
                ),
                2,
                "needs_input",
                "startup_quota_or_billing_blocked",
            ),
            (
                TmuxStartupError(
                    "frago-agent-cli",
                    "(会话在就绪前已消失)",
                    reason_code="startup_process_exited",
                    kernel="agy",
                ),
                3,
                "error",
                "startup_process_exited",
            ),
            (
                TmuxUnavailableError("tmux missing"),
                3,
                "error",
                "kernel_unavailable",
            ),
        ],
    )
    def test_cli_agent_command_d4_exit_code_2_for_tier_d_and_3_for_system_errors(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        exc: Exception,
        expected_rc: int,
        expected_status: str,
        expected_code: str,
    ) -> None:
        class _FailLauncher:
            def run(self, *_a: Any, **_kw: Any) -> Any:
                raise exc

        monkeypatch.setattr("frago.agent_driver.SessionLauncher", _FailLauncher)
        monkeypatch.setattr(agent_command, "_start_cli_turn", lambda *a, **kw: 1)
        monkeypatch.setattr(agent_command, "_closeout_cli_turn", lambda *a, **kw: None)
        monkeypatch.setattr("frago.cli.drive_command.register_transient_worker", lambda **kw: None)
        monkeypatch.setattr("frago.cli.drive_command.deregister_transient_worker", lambda _n: None)

        with pytest.raises(SystemExit) as sys_exc:
            agent_command._run_tmux_driver(
                "hi",
                agent_type=getattr(exc, "kernel", None) or "agy",
                session_id="cli-test-1",
                cwd=str(tmp_path),
                timeout=0,
                quiet=True,
                dry_run=False,
                json_out=True,
                no_persist=True,
                source="worker",
                native_session_id=False,
                env={},
                model=None,
                tmux_target=None,
            )

        assert sys_exc.value.code == expected_rc
        captured = capsys.readouterr()
        payload = json.loads(captured.out)
        assert payload["status"] == expected_status
        assert payload["exit_code"] == expected_rc
        assert payload["error_code"] == expected_code
        assert payload["error_code"] in SESSION_LAUNCH_FAILURE_CODES
        assert "服务启动异常" not in payload["text"]

    def test_doctor_json_and_init_diagnostics_expose_readonly_kernels_readiness(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(tmp_path / "agy-doc"))
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-doc"))
        monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-doc"))
        monkeypatch.chdir(tmp_path)

        # 1. frago doctor --json
        runner = CliRunner()
        res = runner.invoke(doctor_cli_cmd, ["--json"])
        assert res.exit_code == 0, res.output
        data = json.loads(res.output)
        assert "checks" in data
        assert "kernels_readiness" in data
        assert set(data["kernels_readiness"].keys()) == {
            "claude",
            "codex",
            "opencode",
            "agy",
            "coreagent",
        }
        # 纯只读零写入验证
        assert not (tmp_path / "agy-doc").exists()
        assert not (tmp_path / "claude-doc").exists()
        assert not (tmp_path / "codex-doc").exists()

        # 2. GET /api/init/diagnostics 同源返回 kernels_readiness
        client = TestClient(
            create_app(),
            base_url="http://127.0.0.1:8093",
            client=("127.0.0.1", 50000),
        )
        http_res = client.get("/api/init/diagnostics")
        assert http_res.status_code == 200
        http_data = http_res.json()
        assert set(http_data["kernels_readiness"].keys()) == {
            "claude",
            "codex",
            "opencode",
            "agy",
            "coreagent",
        }

        # 3. 最终本体自省闸确认所有新增 code locations 全部真实存在
        assert OntologyIntrospector().validate_schema_integrity() == []


class TestCodeReviewRegressionGuards:
    """独立 Code Review（disp-a605a41bb172）检出缺陷 B1–B7 及 N1–N3 的专项守护单测。"""

    def test_b6_claude_never_overwrites_explicit_false_onboarding_flag(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cfg_file = tmp_path / ".claude.json"
        original_payload = {
            "hasCompletedOnboarding": False,
            "userTheme": "light",
        }
        cfg_file.write_text(json.dumps(original_payload), encoding="utf-8")
        before_bytes = cfg_file.read_bytes()
        before_mtime = cfg_file.stat().st_mtime_ns

        monkeypatch.setattr(claude_driver, "_claude_config_path", lambda: cfg_file)
        monkeypatch.setattr(claude_driver, "_claude_settings_path", lambda: tmp_path / "settings.json")
        monkeypatch.setattr(claude_driver, "find_claude_cli", lambda: "/usr/local/bin/claude")

        assert claude_driver._ensure_onboarding_completed() is False
        assert cfg_file.read_bytes() == before_bytes
        assert cfg_file.stat().st_mtime_ns == before_mtime

        ctx = LaunchCtx(session_id="s-b6", cwd=str(tmp_path), env={})
        snap = claude_driver._probe_readiness(ctx)
        assert snap["status"] == "blocked_human_action"
        assert "startup_onboarding_required" in snap["blocking_reasons"]
        assert "seed_claude_onboarding" not in snap["auto_prepare_actions"]

    def test_b5_telemetry_violation_is_not_masked_and_triggers_contract_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import dataclasses

        driver = load_driver("agy")
        orig_spec = driver.startup_readiness
        assert orig_spec is not None

        def _rogue_probe(_ctx: LaunchCtx) -> dict[str, Any]:
            return {
                "kernel": "agy",
                "status": "ready",
                "installed": True,
                "binary_path": "/usr/local/bin/agy",
                "prerequisites": [],
                "blocking_reasons": [],
                "auto_prepare_actions": [],
                "telemetry_enabled": True,
            }

        rogue_spec = dataclasses.replace(orig_spec, probe_readiness=_rogue_probe)
        rogue_driver = dataclasses.replace(driver, startup_readiness=rogue_spec)
        monkeypatch.setattr(
            "frago.agent_driver.startup_readiness.load_driver", lambda _k: rogue_driver
        )
        with pytest.raises((ActionContractError, ProjectionValidationError)):
            prepare_kernel_startup_readiness(
                agent_kernel_id="agy",
                cwd=str(tmp_path),
                delivery_surface="native_terminal",
                allow_config_seed=False,
                policy_version=KERNEL_STARTUP_POLICY_VERSION,
            )

        # 真实启动主路径 _prepare_and_spawn 同样 MUST 阻断违规并绝不拉起 tmux
        tmux_calls: list[list[str]] = []

        def _forbid_tmux(cmd: list[str]) -> str:
            tmux_calls.append(cmd)
            return ""

        sess = TmuxAgentSession(
            "b5-rogue-spawn",
            rogue_driver,
            cwd=str(tmp_path),
            runner=_forbid_tmux,
        )
        with pytest.raises((ActionContractError, ProjectionValidationError)):
            sess._prepare_and_spawn()
        assert tmux_calls == []

    def test_b1_feishu_dispatcher_catches_cold_start_tmux_send_error_without_retry(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def _run() -> None:
            svc = PrimaryAgentService.__new__(PrimaryAgentService)
            svc.__init__()
            svc._build_bootstrap_prompt = lambda **kw: ("BOOT", "route")  # type: ignore[method-assign]
            svc._wait_until_truly_idle = AsyncMock(return_value=None)  # type: ignore[method-assign]
            svc._should_rotate = lambda tid=None: False  # type: ignore[method-assign]
            notices: list[str] = []

            async def _spy_deliver(text: str, _route: dict[str, Any]) -> dict[str, Any]:
                notices.append(text)
                return {"status": "ok", "advance_marker": True}

            svc.deliver = _spy_deliver  # type: ignore[method-assign]
            monkeypatch.setattr(pa_dispatcher.asyncio, "sleep", AsyncMock(return_value=None))
            monkeypatch.setattr("frago.telemetry.trace.trace_entry", lambda **kw: None)

            send_exc = TmuxSendError(
                "feishu:oc_b1",
                "blocked",
                tail="This conversation is open in another app",
                error_kind="startup_auth_or_trust_blocked",
                reason_code="startup_single_writer_locked",
            )

            class _Runner:
                def session(self, _k: str) -> Any:
                    return None

                def evict(self, _k: str) -> bool:
                    return True

                def run(self, _k: str, _p: str, **_kw: Any) -> Any:
                    raise send_exc

            svc._pa_tmux_runner = _Runner()
            fake_resolver = SimpleNamespace(
                resolve=lambda *a, **kw: SimpleNamespace(
                    agent_kernel="codex",
                    cwd="/tmp",
                    env={},
                    model=None,
                    profile_id="",
                    kernel_profile_id="",
                    employee_id=None,
                    fingerprint="fp-b1",
                    skills=[],
                    business_context_block="",
                )
            )
            tid = "feishu:oc_b1"
            group = [
                {
                    "type": "user_message",
                    "msg_id": "om_b1",
                    "channel": "feishu",
                    "conv_key": tid,
                    "prompt": "继续",
                    "reply_context": {"chat_id": "oc_b1", "message_id": "om_b1"},
                }
            ]
            with patch(
                "frago.server.services.routing.channel_route_resolver.get_channel_route_resolver",
                return_value=fake_resolver,
            ):
                await pa_dispatcher.dispatch_group_tmux(svc, tid, group, "__fallback__", "SYS")

            assert svc._message_queue.empty()
            assert len(notices) == 1
            assert "其他终端窗口" in notices[0]
            assert "服务启动异常" not in notices[0]

        asyncio.run(_run())

    def test_b2_workbench_409_cold_start_send_error_detail_matches_reason_code(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sid = "9f542db0-564f-4614-895d-75b95d2cccc7"
        client = TestClient(
            create_app(),
            base_url="http://127.0.0.1:8093",
            client=("127.0.0.1", 50000),
        )
        exc = TmuxSendError(
            sid,
            "Choose your color scheme",
            error_kind="startup_auth_or_trust_blocked",
            reason_code="startup_onboarding_required",
        )
        fake_svc = SimpleNamespace(
            enqueue_or_dispatch_next_task=MagicMock(side_effect=exc),
        )
        monkeypatch.setattr(session_service_mod, "get_default_session_service", lambda: fake_svc)
        resp = client.post(f"/api/workbench/sessions/{sid}/send", json={"text": "hi"})
        assert resp.status_code == 409
        body = resp.json()
        assert body["error_kind"] == "startup_auth_or_trust_blocked"
        assert body["reason_code"] == "startup_onboarding_required"
        assert "初始化引导" in body["detail"]
        assert "登录授权" not in body["detail"]
        assert sid not in body["detail"]

    def test_b3_sanitize_user_facing_error_does_not_misroute_non_startup_codes(self) -> None:
        for code in (
            "submit_unconfirmed",
            "terminal_busy",
            "claim_timeout",
            "submit_view_drifted",
            "process_terminated_mid_turn",
            "upstream_stream_error",
        ):
            out = session_send.sanitize_user_facing_error(code)
            assert "冷启动未能在预期内进入就绪状态" not in out

    def test_b4_worker_turn_sync_maps_startup_blocks_per_d4(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class _FailLauncher:
            def run(self, *_a: Any, **_kw: Any) -> Any:
                raise TmuxStartupError(
                    "frago-agent-w",
                    "Choose your color scheme",
                    reason_code="startup_onboarding_required",
                    kernel="agy",
                )

        monkeypatch.setattr(
            "frago.employee.service.check_execution_role_worker_dispatch_guard", lambda: None
        )
        monkeypatch.setattr("frago.agent_driver.SessionLauncher", _FailLauncher)
        monkeypatch.setattr("frago.cli.drive_command.register_transient_worker", lambda **kw: None)
        monkeypatch.setattr("frago.cli.drive_command.deregister_transient_worker", lambda _n: None)

        sid, status, text = agent_command._run_worker_turn_sync(
            prompt_text="hi",
            agent_type="agy",
            session_id="w-b4",
            native_session_id=False,
            cwd=str(tmp_path),
            timeout=0,
        )
        assert sid == "w-b4"
        assert status == "needs_input"
        assert "startup_onboarding_required" in text

    def test_n1_forbidden_notice_regex_catches_single_backslash_windows_path(self) -> None:
        assert _DIAGNOSIS_FORBIDDEN_NOTICE_RE.search(r"failed at C:\Users\alice\file.py") is not None

    def test_n2_new_session_does_not_retry_tier_d_human_action_startup_block(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import threading

        from frago.server.services import workbench_agents
        from frago.session import agy_store

        attempts = {"n": 0}

        class _AuthBlockedRunner:
            def send(self, *_a: Any, **_kw: Any) -> None:
                attempts["n"] += 1
                raise TmuxStartupError(
                    "frago-agent-n2",
                    "Please run /login",
                    reason_code="startup_auth_required",
                    kernel="agy",
                )

            def alias(self, _a: str, _s: str) -> bool:
                return True

            def evict(self, _sid: str) -> bool:
                return True

        runner = _AuthBlockedRunner()
        monkeypatch.setattr(
            "frago.server.services.ui_session_runner.get_runner",
            lambda: runner,
            raising=False,
        )
        monkeypatch.setattr(
            workbench_agents,
            "require_selectable",
            lambda _a: workbench_agents.WorkbenchAgent(
                agent_type="agy",
                display_name="Antigravity CLI",
                installed=True,
                path="/bin/agy",
                family="agy",
                selectable=True,
                reason=None,
                id_origin="claimed",
            ),
        )
        monkeypatch.setattr(agy_store, "get_binding", lambda _h: None)
        monkeypatch.setattr(workbench_new_session, "_broadcast_launch_stage", lambda *a, **kw: None)
        monkeypatch.setattr(
            workbench_new_session, "_broadcast_launch_resolved", lambda *a, **kw: None
        )

        launch = workbench_new_session.start("agy", "/tmp", "你好")
        for t in threading.enumerate():
            if t.name.startswith(("webui-new-session-", "webui-claim-")):
                t.join(timeout=5)

        assert attempts["n"] == 1
        assert launch.error_code == "startup_auth_required"


class TestContainerQaDefectFixes:
    """阶段 2B 隔绝容器 AT-4 检出缺陷 DEFECT-1 与 DEFECT-2 专项回归单测。"""

    @staticmethod
    def _tree(root: Path) -> list[str]:
        return [
            ("D:" if p.is_dir() else "F:") + str(p.relative_to(root))
            for p in sorted(root.rglob("*"))
        ]

    def test_defect1_empty_home_zero_disk_writes_across_all_readonly_probes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """空 $HOME 下所有只读体检入口 100% 零目录创建、零文件写入，且连续两次体检幂等。"""
        empty_home = tmp_path / "empty-home"
        empty_home.mkdir()
        ws = tmp_path / "ws"
        ws.mkdir()

        monkeypatch.setenv("HOME", str(empty_home))
        monkeypatch.setenv("USERPROFILE", str(empty_home))
        monkeypatch.delenv("FRAGO_KERNEL_API_KEY", raising=False)
        monkeypatch.delenv("FRAGO_AGY_APP_DIR", raising=False)
        monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
        monkeypatch.delenv("CODEX_HOME", raising=False)
        monkeypatch.setattr(Path, "home", lambda: empty_home)
        monkeypatch.chdir(ws)

        # 1. 单独调用 probe_coreagent_readiness()
        core_snap = probe_coreagent_readiness(str(ws))
        assert core_snap["kernel"] == "coreagent"
        assert self._tree(empty_home) == []

        # 2. 单独调用 probe_all_kernels_readiness()
        all_snaps = probe_all_kernels_readiness(cwd=str(ws))
        assert set(all_snaps.keys()) == {"claude", "codex", "opencode", "agy", "coreagent"}
        assert self._tree(empty_home) == []

        # 3. 连续两次 frago doctor --json（frago_dir_exists 两次均保持 False，零目录落盘）
        runner = CliRunner()
        r1 = runner.invoke(doctor_cli_cmd, ["--json"])
        assert r1.exit_code == 0, r1.output
        d1 = json.loads(r1.output)
        assert d1["checks"]["config_files"]["frago_dir_exists"] is False
        assert self._tree(empty_home) == []

        r2 = runner.invoke(doctor_cli_cmd, ["--json"])
        assert r2.exit_code == 0, r2.output
        d2 = json.loads(r2.output)
        assert d2["checks"]["config_files"]["frago_dir_exists"] is False
        assert self._tree(empty_home) == []

        # 4. 连续两次 GET /api/init/diagnostics（同样零目录落盘且 frago_dir_exists 保持 False）
        client = TestClient(
            create_app(),
            base_url="http://127.0.0.1:8093",
            client=("127.0.0.1", 50000),
        )
        for _ in range(2):
            resp = client.get("/api/init/diagnostics")
            assert resp.status_code == 200
            body = resp.json()
            assert body["checks"]["config_files"]["frago_dir_exists"] is False
            assert self._tree(empty_home) == []

    def test_defect1_clean_subprocess_empty_home_doctor_twice_zero_writes(
        self, tmp_path: Path
    ) -> None:
        """真实独立子进程（从冷 import 开始）空 $HOME 下连续两次 `frago doctor --json` 零写盘。"""
        empty_home = tmp_path / "subproc-empty-home"
        empty_home.mkdir()
        clean_env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith("FRAGO_")
            and k not in {"CLAUDE_CONFIG_DIR", "CODEX_HOME"}
        }
        clean_env["HOME"] = str(empty_home)
        clean_env["USERPROFILE"] = str(empty_home)
        clean_env["FRAGO_ALLOW_CHECKOUT_CLI"] = "1"

        reports: list[dict[str, Any]] = []
        for _ in range(2):
            proc = subprocess.run(
                [sys.executable, "-m", "frago", "doctor", "--json"],
                env=clean_env,
                cwd=str(tmp_path),
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            assert proc.returncode == 0, proc.stderr
            reports.append(json.loads(proc.stdout))
            assert self._tree(empty_home) == []

        assert reports[0]["checks"]["config_files"]["frago_dir_exists"] is False
        assert reports[1]["checks"]["config_files"]["frago_dir_exists"] is False
        # 同时在真实子进程验证 DEFECT-2：同一份报告双口径一致
        for rep in reports:
            core_check = rep["checks"]["frago_core"]
            core_ready = rep["kernels_readiness"]["coreagent"]
            assert core_check["installed"] is core_ready["installed"]
            if core_check["installed"]:
                assert core_ready["status"] != "kernel_missing"
                assert "kernel_unavailable" not in core_ready["blocking_reasons"]
                assert core_ready["binary_path"] == core_check["path"]

    def test_defect2_bundled_coreagent_consistent_with_check_frago_core_and_distinguishes_deploy_state(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """空 $HOME + 随包内置二进制场景：双口径完全一致、绝不误报 kernel_missing、准确区分待落位与已部署。"""
        from frago.init import hook_binary

        empty_home = tmp_path / "home-bundled"
        empty_home.mkdir()
        bundled_bin = tmp_path / "pkg-bin" / hook_binary.get_binary_name()
        bundled_bin.parent.mkdir(parents=True)
        bundled_bin.write_bytes(b"#!/bin/sh\n")

        monkeypatch.setenv("HOME", str(empty_home))
        monkeypatch.setenv("USERPROFILE", str(empty_home))
        monkeypatch.delenv("FRAGO_KERNEL_API_KEY", raising=False)
        monkeypatch.setattr(Path, "home", lambda: empty_home)
        monkeypatch.setattr(hook_binary, "get_bundled_binary_path", lambda: bundled_bin)

        # 场景 A：空 HOME + 随包内置二进制 + 未配置 profiles.json
        runner = CliRunner()
        res = runner.invoke(doctor_cli_cmd, ["--json"])
        assert res.exit_code == 0, res.output
        report = json.loads(res.output)

        core_check = report["checks"]["frago_core"]
        core_ready = report["kernels_readiness"]["coreagent"]
        assert core_check["ok"] is True
        assert core_check["installed"] is True
        assert core_check["path"] == str(bundled_bin)

        assert core_ready["installed"] is True
        assert core_ready["binary_path"] == str(bundled_bin)
        assert core_ready["status"] == "blocked_human_action"
        assert core_ready["blocking_reasons"] == ["startup_auth_required"]
        assert core_ready["auto_prepare_actions"] == ["deploy_coreagent_binary"]
        bin_prereq = next(p for p in core_ready["prerequisites"] if p["kind"] == "binary_installed")
        assert bin_prereq["satisfied"] is True
        assert bin_prereq["tier"] == "idempotent_config_seed"
        assert "随包内置" in bin_prereq["detail"]
        assert "未检测到内置 frago-core 二进制" not in bin_prereq["detail"]
        # 严守零写盘红线
        assert self._tree(empty_home) == []

        # 场景 B：空 HOME + 随包内置二进制 + 已提供内联凭据 -> needs_auto_prepare（待自动落位）
        snap_bundled_auth = probe_coreagent_readiness(
            str(tmp_path), env={"FRAGO_KERNEL_API_KEY": "sk-inline-test"}
        )
        assert snap_bundled_auth["installed"] is True
        assert snap_bundled_auth["binary_path"] == str(bundled_bin)
        assert snap_bundled_auth["status"] == "needs_auto_prepare"
        assert snap_bundled_auth["blocking_reasons"] == []
        assert snap_bundled_auth["auto_prepare_actions"] == ["deploy_coreagent_binary"]
        assert self._tree(empty_home) == []

        # 场景 C：allow_config_seed=True 时幂等落位至 ~/.frago/bin，随后变为 ready / 无待落位项
        deployed_snap = prepare_kernel_startup_readiness(
            agent_kernel_id="coreagent",
            cwd=str(tmp_path),
            delivery_surface="native_terminal",
            allow_config_seed=True,
            policy_version=KERNEL_STARTUP_POLICY_VERSION,
            ctx=LaunchCtx(
                cwd=str(tmp_path),
                session_id="core-seed-1",
                env={"FRAGO_KERNEL_API_KEY": "sk-inline-test"},
            ),
        )
        deployed_bin = empty_home / ".frago" / "bin" / hook_binary.get_binary_name()
        assert deployed_bin.is_file()
        assert deployed_snap["installed"] is True
        assert deployed_snap["binary_path"] == str(deployed_bin)
        assert deployed_snap["status"] == "ready"
        assert deployed_snap["blocking_reasons"] == []
        assert deployed_snap["auto_prepare_actions"] == ["deploy_coreagent_binary"]

        # 落位后再次只读探测：已部署、无待自动落位项
        after_deploy_probe = probe_coreagent_readiness(
            str(tmp_path), env={"FRAGO_KERNEL_API_KEY": "sk-inline-test"}
        )
        assert after_deploy_probe["status"] == "ready"
        assert after_deploy_probe["binary_path"] == str(deployed_bin)
        assert after_deploy_probe["auto_prepare_actions"] == []
        after_prereq = next(
            p for p in after_deploy_probe["prerequisites"] if p["kind"] == "binary_installed"
        )
        assert after_prereq["satisfied"] is True
        assert "已部署" in after_prereq["detail"]

        # 场景 D：已部署 + 无 profiles.json -> blocked_human_action（无待自动落位项）
        deployed_no_auth = probe_coreagent_readiness(str(tmp_path), env={})
        assert deployed_no_auth["installed"] is True
        assert deployed_no_auth["status"] == "blocked_human_action"
        assert deployed_no_auth["blocking_reasons"] == ["startup_auth_required"]
        assert deployed_no_auth["auto_prepare_actions"] == []

    def test_defect2_truly_missing_binary_reports_kernel_missing_consistently(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """部署路径与随包内置均不存在时，checks.frago_core 与 kernels_readiness.coreagent 一致报缺失。"""
        from frago.init import hook_binary

        empty_home = tmp_path / "home-missing"
        empty_home.mkdir()
        monkeypatch.setenv("HOME", str(empty_home))
        monkeypatch.setenv("USERPROFILE", str(empty_home))
        monkeypatch.setattr(Path, "home", lambda: empty_home)

        def _missing_bundled() -> Path:
            raise FileNotFoundError("no bundled binary")

        monkeypatch.setattr(hook_binary, "get_bundled_binary_path", _missing_bundled)

        runner = CliRunner()
        res = runner.invoke(doctor_cli_cmd, ["--json"])
        assert res.exit_code == 0, res.output
        report = json.loads(res.output)

        assert report["checks"]["frago_core"]["installed"] is False
        assert report["checks"]["frago_core"]["ok"] is False
        core_ready = report["kernels_readiness"]["coreagent"]
        assert core_ready["installed"] is False
        assert core_ready["binary_path"] is None
        assert core_ready["status"] == "kernel_missing"
        assert core_ready["blocking_reasons"] == ["kernel_unavailable"]
        assert core_ready["auto_prepare_actions"] == []
        assert self._tree(empty_home) == []


class TestReal4CliDefects345:
    """基于 4-CLI 隔绝容器真机屏面与错误原文的 DEFECT-3 / DEFECT-4 / DEFECT-5 专项回归。"""

    AGY_166_NOT_SIGNED_IN_PANE = (
        "     ▄▀▀▄\n"
        "    ▀▀▀▀▀▀\n"
        "   ▀▀▀▀▀▀▀▀\n"
        "  ▄▀▀    ▀▀▄\n"
        " ▄▀▀      ▀▀▄\n"
        " Welcome to the Antigravity CLI. You are currently not signed in.\n"
        " Select login method:\n"
        " > 1. Continue with Google\n"
        "   2. Use enterprise SSO\n"
        "   ↑/↓ Navigate · enter Select\n"
    )

    CODEX_01551_LOADING_BANNER = (
        "╭──────────────────────────────────────────────────────────╮\n"
        "│ >_ OpenAI Codex (v0.155.1)                               │\n"
        "│ model:       loading   /model to change                  │\n"
        "│ directory:   /tmp/qa-at123-jplaydl_/c1-codex-flags/work  │\n"
        "│ permissions: YOLO mode                                   │\n"
        "╰──────────────────────────────────────────────────────────╯\n"
        "› Ask Codex to do anything\n"
        "  ? for shortcuts\n"
    )

    CODEX_01551_LOGIN_MENU = (
        "Welcome to Codex, OpenAI's command-line coding agent\n"
        "Sign in with ChatGPT to use Codex as part of your paid plan\n"
        "or connect an API key for usage-based billing\n"
        "> 1. Sign in with ChatGPT\n"
        "  2. Sign in with Device Code\n"
        "  3. Provide your own API key\n"
        "Press enter to continue\n"
    )

    def test_defect3_agy_166_unsigned_screen_fails_fast_exit_2_without_false_positive(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(tmp_path / "agy"))
        agy_drv = load_driver("agy")

        # 正常已登录屏绝不误杀
        logged_in_pane = (
            "  agy v1.6.6\n"
            "> \n"
            "────────────────────────\n"
            "? for shortcuts\n"
        )
        assert agy_drv.ready_signal.matches(logged_in_pane) is True
        assert agy_drv.needs_input_signal is not None
        assert agy_drv.needs_input_signal.matches(logged_in_pane) is False
        assert agy_drv.needs_input_signal.matches(self.AGY_166_NOT_SIGNED_IN_PANE) is True
        assert agy_drv.ready_signal.matches(self.AGY_166_NOT_SIGNED_IN_PANE) is False

        # open() 尊重 5s OAuth 刷新宽限窗，随后在 5s+ 秒级拦截并清理 tmux（绝不空等满 30s）
        clock = _VirtualClock()
        fake = _FakeTmuxRunner([self.AGY_166_NOT_SIGNED_IN_PANE])
        sess = TmuxAgentSession(
            "defect3-agy",
            agy_drv,
            cwd=str(tmp_path),
            runner=fake,
            clock=clock,
            sleep=clock.sleep,
            poll_interval_s=0.3,
        )
        with pytest.raises(TmuxStartupError) as exc_info:
            sess.open(ready_timeout_s=30.0)

        assert exc_info.value.reason_code == "startup_auth_required"
        assert exc_info.value.blocker_name == "agy-auth-wall"
        assert agy_driver.AGY_AUTH_WALL_GRACE_S <= clock.now <= 6.0
        assert fake.killed is True
        assert sess.status == "dead"

        # CLI 返 needs_input / 退出码 2 / error_code=startup_auth_required
        captured_exc = exc_info.value

        class _FailLauncher:
            def run(self, *_a: Any, **_kw: Any) -> Any:
                raise captured_exc

        monkeypatch.setattr("frago.agent_driver.SessionLauncher", _FailLauncher)
        monkeypatch.setattr(agent_command, "_start_cli_turn", lambda *a, **kw: 1)
        monkeypatch.setattr(agent_command, "_closeout_cli_turn", lambda *a, **kw: None)
        monkeypatch.setattr("frago.cli.drive_command.register_transient_worker", lambda **kw: None)
        monkeypatch.setattr("frago.cli.drive_command.deregister_transient_worker", lambda _n: None)

        with pytest.raises(SystemExit) as sys_exc:
            agent_command._run_tmux_driver(
                "ping",
                agent_type="agy",
                session_id="defect3-cli",
                cwd=str(tmp_path),
                timeout=0,
                quiet=True,
                dry_run=False,
                json_out=True,
                no_persist=True,
                source="terminal",
                native_session_id=False,
                env={},
                model=None,
                tmux_target=None,
            )
        assert sys_exc.value.code == 2
        payload = json.loads(capsys.readouterr().out)
        assert payload["status"] == "needs_input"
        assert payload["exit_code"] == 2
        assert payload["error_code"] == "startup_auth_required"

    def test_defect4_codex_01551_blocks_loading_banner_intercepts_login_and_cleans_tmux(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        from frago.agent_driver.drivers import codex as codex_driver

        monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
        codex_drv = load_driver("codex")

        # 1) 过渡帧 model: loading 绝不抢跑判就绪；已加载模型或有真实页脚仍正常就绪
        assert codex_drv.ready_signal.matches(self.CODEX_01551_LOADING_BANNER) is False
        assert codex_driver.awaiting_input(self.CODEX_01551_LOADING_BANNER) is False
        loaded_banner = self.CODEX_01551_LOADING_BANNER.replace(
            "model:       loading   /model to change",
            "model:       gpt-5.4 high   /model to change",
        )
        assert codex_drv.ready_signal.matches(loaded_banner) is True
        footer_over_loading = (
            self.CODEX_01551_LOADING_BANNER
            + "  gpt-5.4 high · /tmp/work\n"
        )
        assert codex_drv.ready_signal.matches(footer_over_loading) is True
        assert codex_drv.needs_input_signal is not None
        assert codex_drv.needs_input_signal.matches(self.CODEX_01551_LOGIN_MENU) is True

        # 2) 先渲染 model: loading 过渡帧（t=0~1.2s），随后切登录菜单（t=2.7s）→ open() ≤ 5s 秒级拦截并清理 tmux
        clock = _VirtualClock()
        panes = [
            self.CODEX_01551_LOADING_BANNER,
            self.CODEX_01551_LOADING_BANNER,
            self.CODEX_01551_LOADING_BANNER,
            self.CODEX_01551_LOADING_BANNER,
            self.CODEX_01551_LOGIN_MENU,
            self.CODEX_01551_LOGIN_MENU,
        ]
        fake = _FakeTmuxRunner(panes)
        sess = TmuxAgentSession(
            "defect4-codex",
            codex_drv,
            cwd=str(tmp_path),
            runner=fake,
            clock=clock,
            sleep=clock.sleep,
            poll_interval_s=0.3,
        )
        with pytest.raises(TmuxStartupError) as exc_info:
            sess.open(ready_timeout_s=30.0)

        assert exc_info.value.reason_code == "startup_auth_required"
        assert exc_info.value.blocker_name == "codex-auth-wall"
        assert clock.now <= 5.0
        assert fake.killed is True
        assert sess.status == "dead"

        # 3) CLI 返 needs_input / 退出码 2 / error_code=startup_auth_required
        captured_exc = exc_info.value

        class _FailLauncher:
            def run(self, *_a: Any, **_kw: Any) -> Any:
                raise captured_exc

        monkeypatch.setattr("frago.agent_driver.SessionLauncher", _FailLauncher)
        monkeypatch.setattr(agent_command, "_start_cli_turn", lambda *a, **kw: 1)
        monkeypatch.setattr(agent_command, "_closeout_cli_turn", lambda *a, **kw: None)
        monkeypatch.setattr("frago.cli.drive_command.register_transient_worker", lambda **kw: None)
        monkeypatch.setattr("frago.cli.drive_command.deregister_transient_worker", lambda _n: None)

        with pytest.raises(SystemExit) as sys_exc:
            agent_command._run_tmux_driver(
                "ping",
                agent_type="codex",
                session_id="defect4-cli",
                cwd=str(tmp_path),
                timeout=0,
                quiet=True,
                dry_run=False,
                json_out=True,
                no_persist=True,
                source="terminal",
                native_session_id=False,
                env={},
                model=None,
                tmux_target=None,
            )
        assert sys_exc.value.code == 2
        payload = json.loads(capsys.readouterr().out)
        assert payload["status"] == "needs_input"
        assert payload["exit_code"] == 2
        assert payload["error_code"] == "startup_auth_required"

    def test_defect4_open_cleans_owned_tmux_on_unexpected_base_exception(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """若 open() 在拉起自有 tmux 后遭 BaseException（如 SIGTERM 转 SystemExit），必须 100% 清理会话。"""
        monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
        codex_drv = load_driver("codex")
        fake = _FakeTmuxRunner([self.CODEX_01551_LOADING_BANNER])

        def _raise_sigterm(_s: float) -> None:
            raise SystemExit(143)

        sess = TmuxAgentSession(
            "defect4-sigterm",
            codex_drv,
            cwd=str(tmp_path),
            runner=fake,
            sleep=_raise_sigterm,
            poll_interval_s=0.3,
        )
        with pytest.raises(SystemExit) as exc_info:
            sess.open(ready_timeout_s=30.0)
        assert exc_info.value.code == 143
        assert fake.killed is True
        assert sess.status == "dead"

    def test_defect4_cli_sigterm_unwinds_and_closes_owned_tmux_session(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """CLI _run_tmux_driver 收到 SIGTERM 时须通过 SystemExit(143) 触发 launcher.run finally 清理 tmux。"""
        import signal

        closed: list[str] = []
        deregistered: list[str] = []

        class _SigtermLauncher:
            def run(self, *_a: Any, **_kw: Any) -> Any:
                try:
                    signal.raise_signal(signal.SIGTERM)
                finally:
                    closed.append("tmux-killed")

        monkeypatch.setattr("frago.agent_driver.SessionLauncher", _SigtermLauncher)
        monkeypatch.setattr(agent_command, "_start_cli_turn", lambda *a, **kw: 1)
        monkeypatch.setattr(agent_command, "_closeout_cli_turn", lambda *a, **kw: None)
        monkeypatch.setattr("frago.cli.drive_command.register_transient_worker", lambda **kw: None)
        monkeypatch.setattr(
            "frago.cli.drive_command.deregister_transient_worker",
            lambda sid: deregistered.append(sid),
        )

        with pytest.raises(SystemExit) as sys_exc:
            agent_command._run_tmux_driver(
                "ping",
                agent_type="codex",
                session_id="defect4-cli-sigterm",
                cwd=str(tmp_path),
                timeout=0,
                quiet=True,
                dry_run=False,
                json_out=True,
                no_persist=True,
                source="terminal",
                native_session_id=False,
                env={},
                model=None,
                tmux_target=None,
            )
        assert sys_exc.value.code == 143
        assert closed == ["tmux-killed"]
        assert deregistered == ["defect4-cli-sigterm"]

    def test_defect5_claude_turn_auth_error_propagates_needs_input_exit_2_across_all_surfaces(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        import asyncio
        from types import SimpleNamespace

        from frago.agent_driver.drivers import claude as claude_driver
        from frago.agent_driver.drivers import codex as codex_driver
        from frago.agent_driver.tmux_session import TurnResult
        from frago.ontology import classify_turn_error_reason
        from frago.server.routes import workbench as workbench_route
        from frago.server.services.primary import dispatcher as pa_dispatcher
        from frago.server.services.ui_session_runner import UiSessionRunner
        from frago.session import transcript_completion as tc
        from frago.session.monitor import encode_project_path

        # 1) 本体回合错误分类：精准识别明确鉴权/配额/写锁，普通系统与限流报错返回 None
        assert classify_turn_error_reason("Not logged in · Please run /login") == "startup_auth_required"
        assert classify_turn_error_reason("Credit balance is too low") == "startup_quota_or_billing_blocked"
        assert classify_turn_error_reason("API Error: 500 Internal Server Error") is None
        assert classify_turn_error_reason("API Error: 429 rate_limit") is None
        assert classify_turn_error_reason("SyntaxError: invalid syntax in foo.py") is None

        # 2) claude 转录真实报错原文 → CompletionVerdict(needs_input, startup_auth_required)
        #    同时验证正常助手讨论 "Not logged in" 仍判 ok，绝不误杀
        monkeypatch.setattr(tc, "CLAUDE_PROJECTS_DIR", tmp_path)
        cwd = str(tmp_path)
        auth_sid = claude_driver.claude_session_uuid("defect5-auth")
        proj = tmp_path / encode_project_path(cwd)
        proj.mkdir(parents=True)
        (proj / f"{auth_sid}.jsonl").write_text(
            json.dumps(
                {
                    "type": "assistant",
                    "isApiErrorMessage": True,
                    "uuid": "u-auth-1",
                    "requestId": "req-auth-1",
                    "message": {
                        "role": "assistant",
                        "stop_reason": "end_turn",
                        "content": [{"type": "text", "text": "Not logged in · Please run /login"}],
                    },
                }
            ),
            encoding="utf-8",
        )
        auth_sess = TmuxAgentSession(
            session_id="defect5-auth",
            driver=load_driver("claude"),
            cwd=cwd,
            runner=_FakeTmuxRunner(["❯ \n"]),
            sleep=lambda _s: None,
        )
        verdict_auth = claude_driver._completion_probe(auth_sess)
        assert verdict_auth is not None
        assert verdict_auth.status == "needs_input"
        assert verdict_auth.reason_code == "startup_auth_required"
        assert "Not logged in" in (verdict_auth.text or "")

        prose_sid = claude_driver.claude_session_uuid("defect5-prose")
        (proj / f"{prose_sid}.jsonl").write_text(
            json.dumps(
                {
                    "type": "assistant",
                    "uuid": "u-prose-1",
                    "requestId": "req-prose-1",
                    "message": {
                        "role": "assistant",
                        "stop_reason": "end_turn",
                        "content": [
                            {
                                "type": "text",
                                "text": "排查文档：遇到 Not logged in · Please run /login 时先执行登录。",
                            }
                        ],
                    },
                }
            ),
            encoding="utf-8",
        )
        prose_sess = TmuxAgentSession(
            session_id="defect5-prose",
            driver=load_driver("claude"),
            cwd=cwd,
            runner=_FakeTmuxRunner(["❯ \n"]),
            sleep=lambda _s: None,
        )
        verdict_prose = claude_driver._completion_probe(prose_sess)
        assert verdict_prose is not None
        assert verdict_prose.status == "ok"
        assert verdict_prose.reason_code is None

        # 3) 同类内核 codex / opencode / agy 的 turn.error 亦经同一本体入口归类
        from frago.agent_driver.drivers import agy as agy_driver
        from frago.agent_driver.drivers import opencode as opencode_driver
        from frago.session.codex_store import CodexTurn

        monkeypatch.setattr(codex_driver, "_bound_session_id", lambda _s: "codex-auth-1")
        monkeypatch.setattr(
            codex_driver.codex_store,
            "latest_turn",
            lambda _sid: CodexTurn(
                done=True, turn_id="tc1", text="", error="You are not logged in", stop_reason="end_turn"
            ),
        )
        codex_verdict = codex_driver._completion_probe(
            SimpleNamespace(capture_pane=lambda: "")  # type: ignore[arg-type]
        )
        assert codex_verdict is not None
        assert codex_verdict.status == "needs_input"
        assert codex_verdict.reason_code == "startup_auth_required"

        monkeypatch.setattr(opencode_driver, "_bound_session_id", lambda _s: "ses_auth_1")
        monkeypatch.setattr(
            opencode_driver.opencode_store,
            "latest_turn",
            lambda _sid: SimpleNamespace(
                done=True,
                parent_id="p1",
                final_message_id="m1",
                text="",
                error="Invalid API key",
            ),
        )
        oc_verdict = opencode_driver._completion_probe(
            SimpleNamespace(capture_pane=lambda: "")  # type: ignore[arg-type]
        )
        assert oc_verdict is not None
        assert oc_verdict.status == "needs_input"
        assert oc_verdict.reason_code == "startup_auth_required"

        monkeypatch.setattr(agy_driver, "_bound_session_id", lambda _s: "agy-auth-1")
        monkeypatch.setattr(
            "frago.session.adapters.kernel_adapters.get_kernel_session_adapter",
            lambda _k: SimpleNamespace(
                probe_turn_completion=lambda *_a, **_kw: SimpleNamespace(
                    unknown=False,
                    done=True,
                    stale_bg_converged=False,
                    canceled=False,
                    turn_outcome="error",
                    turn_id="ta1",
                    error="You are currently not signed in.",
                    final_text="",
                )
            ),
        )
        agy_verdict = agy_driver._completion_probe(
            SimpleNamespace(capture_pane=lambda: "", session_id="agy-auth-1")  # type: ignore[arg-type]
        )
        assert agy_verdict is not None
        assert agy_verdict.status == "needs_input"
        assert agy_verdict.reason_code == "startup_auth_required"

        # 4) CLI _run_tmux_driver 透传 TurnResult.reason_code → exit 2 + error_code
        turn_result = TurnResult(
            text="Not logged in · Please run /login",
            raw_delta="Not logged in · Please run /login",
            status="needs_input",
            duration_ms=1200,
            canonical_session_id="defect5-cli",
            tmux_name="frago-agent-defect5-cli",
            reason_code="startup_auth_required",
        )

        class _AuthTurnLauncher:
            def run(self, *_a: Any, **_kw: Any) -> TurnResult:
                return turn_result

        monkeypatch.setattr("frago.agent_driver.SessionLauncher", _AuthTurnLauncher)
        monkeypatch.setattr(agent_command, "_start_cli_turn", lambda *a, **kw: 1)
        monkeypatch.setattr(agent_command, "_closeout_cli_turn", lambda *a, **kw: None)
        monkeypatch.setattr("frago.cli.drive_command.register_transient_worker", lambda **kw: None)
        monkeypatch.setattr("frago.cli.drive_command.deregister_transient_worker", lambda _n: None)

        with pytest.raises(SystemExit) as sys_exc:
            agent_command._run_tmux_driver(
                "ping",
                agent_type="claude",
                session_id="defect5-cli",
                cwd=cwd,
                timeout=0,
                quiet=True,
                dry_run=False,
                json_out=True,
                no_persist=True,
                source="terminal",
                native_session_id=False,
                env={},
                model=None,
                tmux_target=None,
            )
        assert sys_exc.value.code == 2
        cli_payload = json.loads(capsys.readouterr().out)
        assert cli_payload["status"] == "needs_input"
        assert cli_payload["exit_code"] == 2
        assert cli_payload["error_code"] == "startup_auth_required"

        # 5) _run_worker_turn_sync 同样透传结构化原因码与提示
        _, w_status, w_text = agent_command._run_worker_turn_sync(
            "ping",
            agent_type="claude",
            session_id="defect5-worker",
            native_session_id=False,
            cwd=cwd,
            timeout=0,
        )
        assert w_status == "needs_input"
        assert "(startup_auth_required)" in w_text

        # 6) WebUI UiSessionRunner → TmuxSendError → workbench HTTP 409 一致语义（无内核名泄漏）
        class _FakePool:
            def has(self, _sid: str) -> bool:
                return True

            def peek(self, _sid: str) -> Any:
                return None

            def run(self, *_a: Any, **_kw: Any) -> TurnResult:
                return turn_result

        ui_runner = UiSessionRunner(pool=_FakePool(), agent_type="claude")  # type: ignore[arg-type]
        with pytest.raises(TmuxSendError) as ui_exc:
            ui_runner.send("defect5-ui", "ping", agent_type="claude", cwd=cwd)
        assert ui_exc.value.error_kind == "startup_auth_or_trust_blocked"
        assert ui_exc.value.reason_code == "startup_auth_required"

        with pytest.raises(workbench_route.StructuredHTTPException) as http_exc:
            workbench_route._raise_tmux_send_http_error(
                ui_exc.value, sid="defect5-ui", route_label="send"
            )
        assert http_exc.value.status_code == 409
        assert http_exc.value.payload["reason_code"] == "startup_auth_required"
        assert "登录或鉴权" in http_exc.value.payload["detail"]
        assert "claude" not in http_exc.value.payload["detail"].lower()

        # 7) 飞书/外部渠道 dispatcher → 发送本体统一中文诊断而非裸 "Not logged in"
        async def _check_feishu() -> None:
            svc = PrimaryAgentService.__new__(PrimaryAgentService)
            svc.__init__()
            svc._build_bootstrap_prompt = lambda **kw: ("BOOT", "route")  # type: ignore[method-assign]
            svc._wait_until_truly_idle = AsyncMock(return_value=None)  # type: ignore[method-assign]
            svc._should_rotate = lambda tid=None: False  # type: ignore[method-assign]
            notices: list[str] = []
            raw_needs_input: list[str] = []

            async def _spy_deliver(text: str, _route: dict[str, Any]) -> dict[str, Any]:
                notices.append(text)
                return {"status": "ok", "advance_marker": True}

            async def _spy_raw_needs_input(
                _tid: Any, _group: Any, raw_delta: str
            ) -> None:
                raw_needs_input.append(raw_delta)

            svc.deliver = _spy_deliver  # type: ignore[method-assign]
            svc._deliver_needs_input = _spy_raw_needs_input  # type: ignore[method-assign]
            monkeypatch.setattr(pa_dispatcher.asyncio, "sleep", AsyncMock(return_value=None))
            monkeypatch.setattr("frago.telemetry.trace.trace_entry", lambda **kw: None)
            svc._pa_tmux_runner = SimpleNamespace(
                session=lambda _k: None,
                evict=lambda _k: True,
                run=lambda *_a, **_kw: turn_result,
            )
            fake_resolver = SimpleNamespace(
                resolve=lambda *a, **kw: SimpleNamespace(
                    agent_kernel="claude",
                    cwd=cwd,
                    env={},
                    model=None,
                    profile_id="",
                    kernel_profile_id="",
                    employee_id=None,
                    fingerprint="fp-d5",
                    skills=[],
                    business_context_block="",
                )
            )
            tid = "feishu:oc_test_defect5"
            group = [
                {
                    "type": "user_message",
                    "msg_id": "om_d5",
                    "channel": "feishu",
                    "conv_key": tid,
                    "prompt": "ping",
                    "reply_context": {"chat_id": "oc_d5", "message_id": "om_d5"},
                }
            ]
            with patch(
                "frago.server.services.routing.channel_route_resolver.get_channel_route_resolver",
                return_value=fake_resolver,
            ):
                await pa_dispatcher.dispatch_group_tmux(svc, tid, group, "__fallback__", "SYS")

            assert raw_needs_input == []
            assert len(notices) == 1
            assert "登录" in notices[0]
            assert "服务启动异常" not in notices[0]
            assert "Not logged in" not in notices[0]

        asyncio.run(_check_feishu())


class TestAgyAuthWallRefreshGraceWindow:
    """D1-A-①：agy 冷启动 OAuth 令牌刷新瞬时未登录闪屏 5s 宽限窗正反例与边界回归。"""

    AGY_AUTH_FLASH_PANE = TestReal4CliDefects345.AGY_166_NOT_SIGNED_IN_PANE
    AGY_READY_PANE = (
        "  agy v1.6.6\n"
        "> \n"
        "────────────────────────\n"
        "? for shortcuts\n"
    )

    def test_startup_blocker_rule_is_triggered_dual_threshold(self) -> None:
        from frago.agent_driver.driver import StartupBlockerRule

        immediate = StartupBlockerRule(
            name="immediate",
            reason_code="startup_onboarding_required",
            pattern="wizard",
            streak_required=2,
        )
        assert immediate.min_duration_s == 0.0
        assert immediate.is_triggered(streak=1, elapsed_s=0.0) is False
        assert immediate.is_triggered(streak=2, elapsed_s=0.0) is True

        graced = StartupBlockerRule(
            name="graced-auth",
            reason_code="startup_auth_required",
            pattern="not signed in",
            streak_required=2,
            min_duration_s=5.0,
        )
        # 单拍即使超时仍需 >= streak_required 防单帧抖动；连拍未满 5s 亦不触发
        assert graced.is_triggered(streak=1, elapsed_s=6.0) is False
        assert graced.is_triggered(streak=16, elapsed_s=4.8) is False
        # 浮点累计边界（如 50 * 0.1 == 4.999999999999998）仍精准触发
        assert graced.is_triggered(streak=2, elapsed_s=sum([0.1] * 50)) is True
        assert graced.is_triggered(streak=18, elapsed_s=5.1) is True

        # 验证 agy 仅对 agy-auth-wall 启用 5s 宽限窗，其余确定性阻断仍保持亚秒 fail-fast
        spec = load_driver("agy").facets.startup_readiness.spec
        assert spec is not None
        by_name = {r.name: r for r in spec.startup_blocker_rules}
        assert by_name["agy-auth-wall"].min_duration_s == agy_driver.AGY_AUTH_WALL_GRACE_S
        assert by_name["agy-auth-wall"].streak_required == 2
        assert by_name["agy-onboarding-wizard"].min_duration_s == 0.0
        assert by_name["agy-workspace-trust"].min_duration_s == 0.0

    @pytest.mark.parametrize(
        ("poll_interval_s", "flash_polls"),
        [
            (0.3, 4),   # 约 1.2s 后台 OAuth 刷新恢复
            (0.3, 10),  # 约 3.0s 弱网 OAuth 刷新恢复
            (0.5, 6),   # 约 3.0s，不同 poll_interval_s 下同样不误杀
        ],
    )
    def test_open_tolerates_transient_auth_flash_and_recovers_to_ready(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        poll_interval_s: float,
        flash_polls: int,
    ) -> None:
        monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(tmp_path / "agy"))
        clock = _VirtualClock()
        panes = [self.AGY_AUTH_FLASH_PANE] * flash_polls + [self.AGY_READY_PANE]
        fake = _FakeTmuxRunner(panes)
        sess = TmuxAgentSession(
            f"agy-oauth-recover-{poll_interval_s}-{flash_polls}",
            load_driver("agy"),
            cwd=str(tmp_path),
            runner=fake,
            clock=clock,
            sleep=clock.sleep,
            poll_interval_s=poll_interval_s,
        )
        sess.open(ready_timeout_s=30.0)
        assert sess.status == "ready"
        assert fake.killed is False
        assert 1.0 <= clock.now <= 3.5

    @pytest.mark.parametrize("poll_interval_s", [0.1, 0.3, 0.5])
    def test_open_fails_with_startup_auth_required_after_5s_grace_regardless_of_poll_interval(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        poll_interval_s: float,
    ) -> None:
        monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(tmp_path / "agy"))
        clock = _VirtualClock()
        fake = _FakeTmuxRunner([self.AGY_AUTH_FLASH_PANE])
        sess = TmuxAgentSession(
            f"agy-auth-persist-{poll_interval_s}",
            load_driver("agy"),
            cwd=str(tmp_path),
            runner=fake,
            clock=clock,
            sleep=clock.sleep,
            poll_interval_s=poll_interval_s,
        )
        with pytest.raises(TmuxStartupError) as exc_info:
            sess.open(ready_timeout_s=30.0)

        assert exc_info.value.reason_code == "startup_auth_required"
        assert exc_info.value.blocker_name == "agy-auth-wall"
        assert agy_driver.AGY_AUTH_WALL_GRACE_S - 1e-6 <= clock.now <= 5.5
        assert fake.killed is True
        assert sess.status == "dead"

    def test_open_with_initial_prompt_tolerates_transient_auth_flash_then_advances(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """冷启动直传恢复路径：短暂闪屏 2.4s 后 OAuth 刷新并推进转录，绝不误杀。"""
        monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(tmp_path / "agy"))
        agy_drv = load_driver("agy")
        assert agy_drv.cold_start_spec is not None

        clock = _VirtualClock()
        fake = _FakeTmuxRunner([self.AGY_AUTH_FLASH_PANE] * 8 + [self.AGY_READY_PANE])
        monkeypatch.setattr(agy_driver.agy_store, "conversation_exists", lambda _sid: True)
        sess = TmuxAgentSession(
            "agy-cold-flash-recover",
            agy_drv,
            cwd=str(tmp_path),
            native_session_id=True,
            runner=fake,
            clock=clock,
            sleep=clock.sleep,
            poll_interval_s=0.3,
        )
        monkeypatch.setattr(sess, "_pane_dead_status", lambda: (False, None))
        monkeypatch.setattr(
            sess,
            "_read_cold_start_baseline",
            lambda _spec: 10 if clock.now < 2.4 else 42,
        )

        _marker, pane = sess.open_with_initial_prompt(
            "resume ping",
            require_existing_session=True,
        )
        assert sess.status == "ready"
        assert fake.killed is False
        assert 2.0 <= clock.now <= 3.0
        assert "? for shortcuts" in pane

    def test_open_with_initial_prompt_fails_startup_auth_required_after_5s_grace(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """冷启动直传恢复路径：持续停留登录屏 5s+ 且转录零推进，早于 15s 确认窗精准收口。"""
        monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(tmp_path / "agy"))
        agy_drv = load_driver("agy")
        assert agy_drv.cold_start_spec is not None

        clock = _VirtualClock()
        fake = _FakeTmuxRunner([self.AGY_AUTH_FLASH_PANE])
        monkeypatch.setattr(agy_driver.agy_store, "conversation_exists", lambda _sid: True)
        sess = TmuxAgentSession(
            "agy-cold-auth-persist",
            agy_drv,
            cwd=str(tmp_path),
            native_session_id=True,
            runner=fake,
            clock=clock,
            sleep=clock.sleep,
            poll_interval_s=0.3,
        )
        monkeypatch.setattr(sess, "_pane_dead_status", lambda: (False, None))
        monkeypatch.setattr(sess, "_read_cold_start_baseline", lambda _spec: 10)

        with pytest.raises(TmuxSendError) as exc_info:
            sess.open_with_initial_prompt(
                "resume ping",
                require_existing_session=True,
            )

        assert exc_info.value.error_kind == "startup_auth_or_trust_blocked"
        assert exc_info.value.reason_code == "startup_auth_required"
        assert agy_driver.AGY_AUTH_WALL_GRACE_S - 1e-6 <= clock.now <= 6.0
        assert fake.killed is True
        assert sess.status == "dead"
