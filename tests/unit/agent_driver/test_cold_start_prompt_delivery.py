"""PM-RELEASE-20261225-COLD-START-RESUME-2 波次 1 后端核心定向单测。

覆盖范围：
1. 权威本体与能力矩阵：DISABLED_AGENT_KERNELS 置空、五家 cold_start_prompt_delivery=native、
   drive_agent_turn 双轨前置条件、HarnessProbeCapability 补充、SessionLaunchStage 5 阶段/11 失败码
   与 SessionLifecycleState.block_reason_codes 零污染；
2. 通用短载体落盘压缩：长文本/多行/特殊字符/图片路径统一落盘单行指令、agy 标签壳兼容；
3. 四家外部内核冷启动直传命令构建与存在性硬校验：
   - agy（15s，--resume <ID> -i，防静默裸起）
   - Claude Code（25s，强制 `--`，realpath 信任预写，防误转 --session-id）
   - OpenCode（20s，末尾追加 <session.directory>，防静默裸起）
   - Codex（10s 暂锁，rollout 原目录 realpath 同目录锁定，_ensure_workspace_trusted 对齐 realpath，四选一模态入 needs_input）；
4. 全回滚区 `-S -` 三条件静默回退闸门、进程内降级缓存、确认窗阻断分流与超时零重发、
   新建复用立即发射 on_stage("claiming") 及豁免边界（借住终端/热会话/无首句预热）；
5. OpenCode 四条件唯一单键 Enter 状态机（native_auto vs single_enter_kick，全局至多 1 次）与
   opencode_store.latest_turn() 适配 2.6.3 session_part 表读出非空回复正文；
6. /send 与 /interrupt-send 双入口三档受控 HTTP 409 契约、detail 清洗零泄漏与 decisions.py 直调冒泡保护。
"""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from frago.agent_driver.driver import (
    AgentDriver,
    ColdStartSpec,
    CompletionVerdict,
    LaunchCtx,
    PaneMatcher,
    load_driver,
)
from frago.agent_driver.drivers import agy as agy_driver
from frago.agent_driver.drivers import claude as claude_driver
from frago.agent_driver.drivers import codex as codex_driver
from frago.agent_driver.drivers import opencode as opencode_driver
from frago.agent_driver.pool import WarmSessionPool
from frago.agent_driver.prompt_carrier import (
    needs_cold_start_carrier,
    prepare_cold_start_prompt,
)
from frago.agent_driver.tmux_session import (
    TmuxAgentSession,
    TmuxSendError,
    TmuxStartupError,
    clear_cold_start_downgrade_cache,
    is_cold_start_downgraded,
)
from frago.ontology import (
    AGENT_CAPABILITY_MATRIX,
    AGENT_KERNEL_METADATA,
    AGENT_ORTHOGONAL_FACETS,
    CAPABILITY_NATIVE,
    DISABLED_AGENT_KERNELS,
    SESSION_LAUNCH_FAILURE_CODES,
    SESSION_LAUNCH_STAGES,
    OntologyIntrospector,
    active_agent_kernels,
    get_agent_capability_level,
    list_agent_kernels,
)
from frago.server.app import create_app
from frago.server.routes import workbench as workbench_routes
from frago.server.services import session_send
from frago.session import agy_store, codex_store, opencode_store
from frago.session import service as session_service_mod
from frago.session import transcript_completion as tc_mod


class _VirtualClock:
    def __init__(self) -> None:
        self.now = 0.0

    def sleep(self, seconds: float) -> None:
        self.now += max(seconds, 0.1)

    def __call__(self) -> float:
        return self.now


class _ColdStartFakeTmux:
    """支持 remain-on-exit、pane_dead_status、全回滚区 `-S -` 与按步演进的 tmux 替身。"""

    def __init__(
        self,
        *,
        visible_panes: list[str] | None = None,
        full_scrollback: str | None = None,
        dead_after_polls: int | None = None,
        dead_status: int | None = None,
        on_poll: Any = None,
    ) -> None:
        self.calls: list[list[str]] = []
        self.launch_cmds: list[str] = []
        self.sent_keys_list: list[list[str]] = []
        self.alive = False
        self.visible_panes = list(visible_panes or [""])
        self.full_scrollback = full_scrollback
        self.dead_after_polls = dead_after_polls
        self.dead_status = dead_status
        self.on_poll = on_poll
        self.poll_count = 0
        self.full_capture_calls = 0

    def __call__(self, argv: list[str]) -> str:
        self.calls.append(list(argv))
        # strip leading tmux [-L sock]
        idx = 1
        if len(argv) >= 3 and argv[1] == "-L":
            idx = 3
        sub = argv[idx] if idx < len(argv) else ""
        args = argv[idx + 1 :]

        if sub == "new-session":
            self.alive = True
            self.poll_count = 0
            # capture shell -c body
            if "-c" in args:
                # last -c is /bin/sh -c <body>
                for i in range(len(args) - 1, -1, -1):
                    if args[i] == "-c" and i + 1 < len(args):
                        self.launch_cmds.append(args[i + 1])
                        break
            return ""
        if sub == "has-session":
            if not self.alive:
                import subprocess

                raise subprocess.CalledProcessError(1, argv)
            return ""
        if sub == "list-panes":
            if self.dead_after_polls is not None and self.poll_count >= self.dead_after_polls:
                if self.dead_status is not None:
                    return f"1 {self.dead_status}\n"
                return "1\n"
            return "0\n"
        if sub == "capture-pane":
            is_full = "-S" in args
            if is_full:
                self.full_capture_calls += 1
                if self.full_scrollback is not None:
                    return self.full_scrollback
            cur_idx = min(self.poll_count, len(self.visible_panes) - 1)
            pane = self.visible_panes[cur_idx]
            if not is_full:
                self.poll_count += 1
                if callable(self.on_poll):
                    self.on_poll(self.poll_count)
            return pane
        if sub == "send-keys":
            self.sent_keys_list.append(list(args))
            return ""
        if sub == "kill-session":
            self.alive = False
            return ""
        if sub == "display-message":
            return ""
        return ""


@pytest.fixture(autouse=True)
def _clean_downgrade_cache() -> None:
    clear_cold_start_downgrade_cache()
    yield
    clear_cold_start_downgrade_cache()


class TestColdStartOntologyAlignment:
    def test_five_kernels_active_and_cold_start_native(self) -> None:
        assert DISABLED_AGENT_KERNELS == frozenset()
        expected = {"claude", "codex", "opencode", "agy", "coreagent"}
        assert set(active_agent_kernels()) == expected
        assert set(list_agent_kernels()) == expected

        introspector = OntologyIntrospector()
        assert introspector.validate_schema_integrity() == []

        agent_spec = introspector.get_domain_class("AgentKernel")
        assert agent_spec is not None
        assert agent_spec["disabled_values"] == []
        assert set(agent_spec["active_values"]) == expected
        assert "cold_start_prompt_delivery" in agent_spec["orthogonal_facets"]
        assert "cold_start_prompt_delivery" in AGENT_ORTHOGONAL_FACETS

        for kernel in expected:
            assert agent_spec["cold_start_prompt_delivery"][kernel] == CAPABILITY_NATIVE
            assert AGENT_CAPABILITY_MATRIX[kernel]["cold_start_prompt_delivery"] == CAPABILITY_NATIVE
            assert get_agent_capability_level(kernel, "cold_start_prompt_delivery") == CAPABILITY_NATIVE

        assert "stream-json" in AGENT_KERNEL_METADATA["coreagent"]["cold_start_prompt_delivery_note"]
        assert "Enter" in AGENT_KERNEL_METADATA["opencode"]["cold_start_prompt_delivery_note"]
        assert "<session.directory>" in AGENT_KERNEL_METADATA["opencode"]["cold_start_prompt_delivery_note"]

    def test_drive_agent_turn_and_probe_and_closed_sets_preserved(self) -> None:
        introspector = OntologyIntrospector()
        action = next(
            (
                a
                for a in introspector.schema.get("kinetic_action_contracts", [])
                if a.get("action_id") == "drive_agent_turn"
            ),
            None,
        )
        assert action is not None
        pre2 = action["contract"]["preconditions"][1]
        assert "ready_signal" in pre2
        assert "cold_start_prompt_delivery" in pre2

        probe = introspector.get_domain_class("HarnessProbeCapability")
        assert probe is not None
        assert "cold_start_scrollback_error_probe" in probe["probes"]
        assert "transcript_baseline_advancement_probe" in probe["probes"]

        # 阶段闭集 5 项守恒；失败码原 11 项全量保留 + v1.9.0 新增 6 项启动诊断码共 17 项
        assert len(SESSION_LAUNCH_STAGES) == 5
        assert "submitting" in SESSION_LAUNCH_STAGES
        assert len(SESSION_LAUNCH_FAILURE_CODES) == 17

        lifecycle = introspector.get_domain_class("SessionLifecycleState")
        assert lifecycle is not None
        for transient in (
            "session_record_missing",
            "startup_auth_or_trust_blocked",
            "startup_process_exited",
        ):
            assert transient not in lifecycle["block_reason_codes"]
            assert transient not in lifecycle["circuit_breaker_block_reasons"]

    def test_four_external_drivers_lock_exact_confirm_windows(self) -> None:
        assert load_driver("agy").cold_start_spec.confirm_window_s == 15.0
        assert load_driver("claude").cold_start_spec.confirm_window_s == 25.0
        assert load_driver("opencode").cold_start_spec.confirm_window_s == 20.0
        assert load_driver("codex").cold_start_spec.confirm_window_s == 10.0


class TestPromptCarrier:
    def test_short_plain_prompt_stays_inline(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FRAGO_PROMPT_SPOOL_DIR", str(tmp_path / "spool"))
        prompt = "请只回复：收到"
        assert needs_cold_start_carrier(prompt) is False
        assert prepare_cold_start_prompt(prompt, agent_type="claude", session_id="s1") == prompt

    @pytest.mark.parametrize(
        "prompt",
        [
            "第一行\n第二行",
            '含双引号 "hello" 与 $HOME 与 $(echo hi) 与 `id`',
            "超长文本：" + "甲" * 260,
            "请查看图片 /Users/demo/.frago/webui_uploads/abc/img.png 并总结",
        ],
    )
    def test_complex_prompts_spool_to_single_line_carrier(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prompt: str
    ) -> None:
        monkeypatch.setenv("FRAGO_PROMPT_SPOOL_DIR", str(tmp_path / "spool"))
        assert needs_cold_start_carrier(prompt) is True
        prepared = prepare_cold_start_prompt(prompt, agent_type="opencode", session_id="ses_1")
        assert "\n" not in prepared
        assert "\r" not in prepared
        assert prepared.startswith('<frago-prompt-file path="')
        assert prepared.endswith("</frago-prompt-file>")
        # 核验落盘文件与原文 100% 字节一致
        start = prepared.index('path="') + len('path="')
        end = prepared.index('"', start)
        carrier_path = Path(prepared[start:end])
        assert carrier_path.is_file()
        assert carrier_path.read_text(encoding="utf-8") == prompt


class TestFourDriversColdStartCommandsAndHardChecks:
    def test_agy_command_and_existence_hard_check(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(agy_driver, "_ensure_workspace_trusted", lambda _c: None)
        monkeypatch.setattr(agy_store, "conversation_exists", lambda sid: sid == "agy-ok")
        cmd = agy_driver._launch(
            LaunchCtx(
                cwd=str(tmp_path),
                session_id="agy-ok",
                native_session_id=True,
                model="gemini-4-hydrogen-low",
                initial_prompt="收到即可",
            )
        )
        assert "--resume agy-ok" in cmd
        assert "-i 收到即可" in cmd or f"-i {shlex.quote('收到即可')}" in cmd
        assert "--model gemini-4-hydrogen-low" in cmd

        with pytest.raises(TmuxSendError) as exc_info:
            agy_driver._launch(
                LaunchCtx(
                    cwd=str(tmp_path),
                    session_id="agy-missing",
                    native_session_id=True,
                    initial_prompt="hello",
                )
            )
        assert exc_info.value.error_kind == "session_record_missing"

    def test_claude_command_enforces_double_dash_and_hard_check(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        trusted_paths: list[str] = []
        monkeypatch.setattr(claude_driver, "_ensure_workspace_trusted", trusted_paths.append)
        monkeypatch.setattr(claude_driver, "_ensure_dangerous_mode_prompt_skipped", lambda: None)
        monkeypatch.setattr(claude_driver, "_ensure_custom_api_key_approved", lambda _e: None)

        fake_jsonl = tmp_path / "sess.jsonl"
        fake_jsonl.write_text("{}\n", encoding="utf-8")
        monkeypatch.setattr(
            tc_mod,
            "locate_transcript",
            lambda sid, cwd=None: fake_jsonl if sid == "cl-ok" else None,
        )

        cmd = claude_driver._launch(
            LaunchCtx(
                cwd=str(tmp_path),
                session_id="cl-ok",
                native_session_id=True,
                initial_prompt="- leading dash prompt",
                require_existing_session=True,
            )
        )
        assert "--resume cl-ok -- '- leading dash prompt'" in cmd
        assert trusted_paths == [str(tmp_path)]

        # 缺失记录且要求恢复既有会话时严禁误转 --session-id 静默新建
        with pytest.raises(TmuxSendError) as exc_info:
            claude_driver._launch(
                LaunchCtx(
                    cwd=str(tmp_path),
                    session_id="cl-missing",
                    native_session_id=True,
                    initial_prompt="hi",
                    require_existing_session=True,
                )
            )
        assert exc_info.value.error_kind == "session_record_missing"

        # 全新会话（require_existing_session=False）仍正常走 --session-id
        cmd_new = claude_driver._launch(
            LaunchCtx(
                cwd=str(tmp_path),
                session_id="cl-new-uuid",
                native_session_id=True,
                require_existing_session=False,
            )
        )
        assert "--session-id cl-new-uuid" in cmd_new

    def test_opencode_command_appends_session_directory_and_hard_check(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        orig_dir = str(tmp_path / "orig-project")
        monkeypatch.setattr(opencode_driver, "_standalone_flag", lambda: "--standalone")
        monkeypatch.setattr(opencode_store, "session_exists", lambda sid: sid == "ses_ok")
        monkeypatch.setattr(
            opencode_store,
            "session_directory",
            lambda sid: orig_dir if sid == "ses_ok" else None,
        )

        cmd = opencode_driver._launch(
            LaunchCtx(
                cwd=str(tmp_path / "other-dir"),
                session_id="ses_ok",
                native_session_id=True,
                initial_prompt="短指令",
            )
        )
        assert cmd == f"opencode --standalone -s ses_ok -p {shlex.quote('短指令')} {shlex.quote(orig_dir)}"

        with pytest.raises(TmuxSendError) as exc_info:
            opencode_driver._launch(
                LaunchCtx(
                    cwd=str(tmp_path),
                    session_id="ses_missing",
                    native_session_id=True,
                    initial_prompt="短指令",
                )
            )
        assert exc_info.value.error_kind == "session_record_missing"

    def test_codex_same_dir_realpath_lock_and_modal_detection(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real_orig = tmp_path / "real-orig"
        real_orig.mkdir()
        link_orig = tmp_path / "link-orig"
        link_orig.symlink_to(real_orig)
        cross_dir = tmp_path / "cross-dir"
        cross_dir.mkdir()

        monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex_home"))
        monkeypatch.setattr(codex_store, "session_exists", lambda sid: sid == "cx-ok")
        monkeypatch.setattr(
            codex_store,
            "session_meta",
            lambda sid: SimpleNamespace(cwd=str(link_orig)) if sid == "cx-ok" else None,
        )

        ctx = LaunchCtx(
            cwd=str(cross_dir),
            session_id="cx-ok",
            native_session_id=True,
            initial_prompt="继续",
        )
        resolved = codex_driver._resolve_launch_cwd(ctx)
        assert resolved == os.path.realpath(real_orig)

        cmd = codex_driver._launch(ctx)
        assert f"resume cx-ok {shlex.quote('继续')}" in cmd
        # _ensure_workspace_trusted 须写入 realpath
        cfg_text = (tmp_path / "codex_home" / "config.toml").read_text(encoding="utf-8")
        assert os.path.realpath(real_orig) in cfg_text

        # 四选一跨目录模态命中 needs_input
        modal_pane = "Choose working directory to resume this session\n1. Use session directory\n"
        assert codex_driver._NEEDS_INPUT.matches(modal_pane) is True

        # 缺失会话严禁裸起
        with pytest.raises(TmuxSendError) as exc_info:
            codex_driver._launch(
                LaunchCtx(
                    cwd=str(cross_dir),
                    session_id="cx-missing",
                    native_session_id=True,
                    initial_prompt="继续",
                )
            )
        assert exc_info.value.error_kind == "session_record_missing"


class TestColdStartLifecycleAndFallbackGate:
    def _make_test_driver(
        self,
        *,
        confirm_window_s: float = 15.0,
        supports_new: bool = False,
        baseline_box: dict[str, int],
        verdict_text: str = "冷启动成功回答",
    ) -> AgentDriver:
        ready = PaneMatcher(name="ready", pattern=r"READY_PROMPT")
        done = PaneMatcher(name="done", pattern=r"DONE_PROMPT")
        spec = ColdStartSpec(
            confirm_window_s=confirm_window_s,
            supports_resume_delivery=True,
            supports_new_session_delivery=supports_new,
            verify_resume_target_exists=lambda _ctx: True,
            transcript_baseline=lambda _s: baseline_box["size"],
            has_transcript_advanced=lambda _s, base, cur: isinstance(cur, int)
            and isinstance(base, int)
            and cur > base,
            missing_session_patterns=(r"No conversation found with session ID:",),
            unsupported_flag_patterns=(r"flags provided but not defined:",),
            startup_block_patterns=(r"Do you trust the contents of this project",),
        )
        return AgentDriver(
            agent_type="agy",
            launch_command=lambda ctx: (
                f"agy --resume {ctx.session_id} -i {shlex.quote(ctx.initial_prompt)}"
                if ctx.initial_prompt
                else f"agy --conversation {ctx.session_id}"
            ),
            locate=lambda: "/fake/bin/agy-test",
            ready_signal=ready,
            submit=lambda s, p: s.send_text(p) or s.send_keys("Enter"),
            done_signal=done,
            extract=lambda d: d.strip(),
            completion_probe=lambda _s: (
                CompletionVerdict(done=True, text=verdict_text, marker=f"m{baseline_box['size']}")
                if baseline_box["size"] > 100
                else CompletionVerdict(done=False, text=None, marker="m1")
            ),
            cold_start_spec=spec,
        )

    def test_three_condition_full_scrollback_silent_fallback_and_cache(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        baseline_box = {"size": 100}
        drv = self._make_test_driver(baseline_box=baseline_box)
        monkeypatch.setattr("frago.agent_driver.pool.load_driver", lambda _at: drv)

        # 模拟 agy TC-4b：首行报错后跟 60 行 Usage 帮助把错误顶出末尾 20 行；只有 -S - 能捕获！
        usage_lines = "\n".join(f"  --flag-{i} help text" for i in range(60))
        full_sb = f"flags provided but not defined: -i\nUsage of agy:\n{usage_lines}\n"

        attempt = {"n": 0}
        fallback_submit_called = {"called": False}

        def _submit(sess: TmuxAgentSession, prompt: str) -> None:
            fallback_submit_called["called"] = True
            baseline_box["size"] += 100
            sess.send_text(prompt)
            sess.send_keys("Enter")

        drv = AgentDriver(
            agent_type=drv.agent_type,
            launch_command=drv.launch_command,
            locate=drv.locate,
            ready_signal=drv.ready_signal,
            submit=_submit,
            done_signal=drv.done_signal,
            extract=drv.extract,
            completion_probe=drv.completion_probe,
            cold_start_spec=drv.cold_start_spec,
        )

        class _FallbackFake(_ColdStartFakeTmux):
            def __call__(self, argv: list[str]) -> str:
                idx = 3 if len(argv) >= 3 and argv[1] == "-L" else 1
                sub = argv[idx] if idx < len(argv) else ""
                if sub == "new-session":
                    attempt["n"] += 1
                    if attempt["n"] == 1:
                        self.dead_after_polls = 0
                        self.dead_status = 2
                        self.full_scrollback = full_sb
                        self.visible_panes = ["tail usage line"]
                    else:
                        self.dead_after_polls = None
                        self.dead_status = None
                        self.visible_panes = ["READY_PROMPT", "DONE_PROMPT"]
                return super().__call__(argv)

        fake = _FallbackFake()
        pool = WarmSessionPool(runner=fake, async_evict=False)
        res = pool.run(
            "你好",
            agent_type="agy",
            session_id="s-fallback",
            cwd="/tmp",
            native_session_id=True,
            timeout_s=5.0,
        )
        assert res.status == "ok"
        assert res.text == "冷启动成功回答"
        assert attempt["n"] == 2  # 1st cold start failed with rc=2, 2nd silently downgraded
        assert fake.full_capture_calls >= 1  # verified -S - full scrollback captured
        assert fallback_submit_called["called"] is True
        assert is_cold_start_downgraded(drv) is True

        # 验证进程内降级缓存生效：下一个会话直接走三段式，不再尝试冷启动直传
        res2 = pool.run(
            "第二场",
            agent_type="agy",
            session_id="s-fallback-2",
            cwd="/tmp",
            native_session_id=True,
            timeout_s=5.0,
        )
        assert res2.status == "ok"
        assert attempt["n"] == 3  # only 1 launch (3-stage directly), NOT 2!

    def test_tc4a_missing_session_never_falls_back(self) -> None:
        baseline_box = {"size": 100}
        drv = self._make_test_driver(baseline_box=baseline_box)
        clock = _VirtualClock()
        fake = _ColdStartFakeTmux(
            visible_panes=[""],
            full_scrollback="No conversation found with session ID: dead-id\n",
            dead_after_polls=0,
            dead_status=1,
        )
        sess = TmuxAgentSession(
            "dead-id", drv, "/tmp", native_session_id=True, runner=fake, clock=clock, sleep=clock.sleep
        )
        with pytest.raises(TmuxSendError) as exc_info:
            sess.open_with_initial_prompt("hello", require_existing_session=True)
        assert exc_info.value.error_kind == "session_record_missing"
        assert is_cold_start_downgraded(drv) is False

    def test_startup_trust_modal_raises_auth_or_trust_blocked(self) -> None:
        baseline_box = {"size": 100}
        drv = self._make_test_driver(baseline_box=baseline_box)
        clock = _VirtualClock()
        fake = _ColdStartFakeTmux(
            visible_panes=[
                "Do you trust the contents of this project?\n> Yes, I trust this folder\n",
                "Do you trust the contents of this project?\n> Yes, I trust this folder\n",
            ],
        )
        sess = TmuxAgentSession(
            "s-trust", drv, "/tmp", native_session_id=True, runner=fake, clock=clock, sleep=clock.sleep
        )
        with pytest.raises(TmuxSendError) as exc_info:
            sess.open_with_initial_prompt("hello", require_existing_session=True)
        assert exc_info.value.error_kind == "startup_auth_or_trust_blocked"

    def test_confirm_window_timeout_raises_submit_unconfirmed_zero_resend(self) -> None:
        baseline_box = {"size": 100}
        drv = self._make_test_driver(confirm_window_s=1.0, baseline_box=baseline_box)
        clock = _VirtualClock()
        fake = _ColdStartFakeTmux(visible_panes=["still loading..."])
        sess = TmuxAgentSession(
            "s-timeout", drv, "/tmp", native_session_id=True, runner=fake, clock=clock, sleep=clock.sleep
        )
        with pytest.raises(TmuxSendError) as exc_info:
            sess.open_with_initial_prompt("hello", require_existing_session=True)
        assert exc_info.value.error_kind == "submit_unconfirmed"
        assert len(fake.launch_cmds) == 1
        assert fake.sent_keys_list == []

    def test_merged_new_session_emits_claiming_immediately_and_borrowed_is_exempt(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        baseline_box = {"size": 100}
        drv = self._make_test_driver(supports_new=True, baseline_box=baseline_box)
        monkeypatch.setattr("frago.agent_driver.pool.load_driver", lambda _at: drv)

        # 借住终端豁免
        borrowed = TmuxAgentSession(
            "s-borrowed", drv, "/tmp", native_session_id=True, tmux_target="frago-stage"
        )
        assert borrowed.can_use_cold_start_delivery("hi") is False
        # 无首句预热豁免
        prewarm = TmuxAgentSession("s-prewarm", drv, "/tmp", native_session_id=True)
        assert prewarm.can_use_cold_start_delivery(None) is False

        stages: list[str] = []

        def _on_poll(n: int) -> None:
            if n >= 1:
                baseline_box["size"] = 200

        fake = _ColdStartFakeTmux(visible_panes=["running..."], on_poll=_on_poll)
        pool = WarmSessionPool(runner=fake, async_evict=False)
        res = pool.run(
            "新建首句",
            agent_type="agy",
            session_id="webui-new-1",
            cwd="/tmp",
            native_session_id=False,
            on_stage=stages.append,
        )
        assert res.status == "ok"
        assert stages == ["launching", "claiming"]


class TestOpenCodeStateMachineAndStoreFix:
    def _create_v2_6_db(self, db_path: Path) -> sqlite3.Connection:
        conn = sqlite3.connect(db_path)
        conn.executescript(
            """
            CREATE TABLE session_v2 (
                id text PRIMARY KEY,
                project_id text NOT NULL,
                slug text NOT NULL,
                directory text NOT NULL,
                title text,
                version text NOT NULL,
                time_created integer NOT NULL,
                time_updated integer NOT NULL
            );
            CREATE TABLE session_message (
                id text PRIMARY KEY,
                session_id text NOT NULL,
                type text NOT NULL,
                seq integer NOT NULL,
                time_created integer NOT NULL,
                time_updated integer NOT NULL,
                data text NOT NULL
            );
            CREATE TABLE session_part (
                message_id text NOT NULL,
                session_id text NOT NULL,
                ordinal integer NOT NULL,
                type text NOT NULL,
                call_id text,
                time_created integer NOT NULL,
                time_updated integer NOT NULL,
                data text NOT NULL,
                PRIMARY KEY (message_id, ordinal)
            );
            """
        )
        conn.execute(
            "INSERT INTO session_v2 VALUES ('ses_263', 'p1', 's', '/work/dir', 't', '2.6.3', 1000, 2000)"
        )
        conn.execute(
            "INSERT INTO session_message VALUES ('m_u1', 'ses_263', 'user', 1, 1000, 1000, ?)",
            (json.dumps({"text": "请回复口令"}),),
        )
        conn.execute(
            "INSERT INTO session_message VALUES ('m_a1', 'ses_263', 'assistant', 2, 1100, 1500, ?)",
            (json.dumps({"content": [], "finish": "stop", "time": {"created": 1100, "completed": 1500}}),),
        )
        conn.execute(
            "INSERT INTO session_part VALUES ('m_a1', 'ses_263', 0, 'reasoning', NULL, 1150, 1200, ?)",
            (json.dumps({"type": "reasoning", "text": "internal thought"}),),
        )
        conn.execute(
            "INSERT INTO session_part VALUES ('m_a1', 'ses_263', 1, 'text', NULL, 1250, 1450, ?)",
            (json.dumps({"type": "text", "text": "收到 口令T1R1"}),),
        )
        conn.commit()
        return conn

    def test_opencode_store_latest_turn_reads_263_session_part(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db_file = tmp_path / "opencode.db"
        conn = self._create_v2_6_db(db_file)
        conn.close()
        monkeypatch.setenv("FRAGO_OPENCODE_DB", str(db_file))

        turn = opencode_store.latest_turn("ses_263")
        assert turn is not None
        assert turn.done is True
        assert turn.text == "收到 口令T1R1"
        assert len(turn.text) > 0
        assert opencode_store.user_message_count("ses_263") == 1

        # 同时核验 session_parts 与 latest_cursor 兼容 session_part
        parts = opencode_store.session_parts("ses_263")
        assistant_texts = [
            p["part"]["text"]
            for p in parts
            if p["role"] == "assistant" and p["part"].get("type") == "text"
        ]
        assert assistant_texts == ["收到 口令T1R1"]
        cursor = opencode_store.latest_cursor("ses_263")
        assert cursor is not None

    def test_opencode_four_condition_single_enter_kick_and_native_auto(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db_file = tmp_path / "opencode.db"
        conn = self._create_v2_6_db(db_file)
        monkeypatch.setenv("FRAGO_OPENCODE_DB", str(db_file))
        monkeypatch.setattr(opencode_driver, "_standalone_flag", lambda: "--standalone")

        # 场景 1：自定义 frago-profile 先 (unavailable) → 可用 → 静默 2.1s → 唯一单键 Enter → user_delta=1
        clock = _VirtualClock()
        pane_unavail = "┃ 短指令测试\n┃  Build · deepseek (unavailable)\nModel unavailable\n"
        pane_avail = "┃ 短指令测试\n┃  Build · deepseek frago-profile\n"
        enter_sent = {"count": 0}

        class _OpencodeSingleEnterFake(_ColdStartFakeTmux):
            def __call__(self, argv: list[str]) -> str:
                idx = 3 if len(argv) >= 3 and argv[1] == "-L" else 1
                sub = argv[idx] if idx < len(argv) else ""
                args = argv[idx + 1 :]
                if sub == "capture-pane" and "-S" not in args:
                    return pane_unavail if clock.now < 1.0 else pane_avail
                if sub == "send-keys" and args[-1] == "Enter":
                    enter_sent["count"] += 1
                    # 模拟按下 Enter 后 0.2s 原生库新增 1 条 user 消息
                    conn.execute(
                        "INSERT INTO session_message VALUES ('m_u2', 'ses_263', 'user', 3, 2000, 2000, ?)",
                        (json.dumps({"text": "短指令测试"}),),
                    )
                    conn.commit()
                    return ""
                return super().__call__(argv)

        fake = _OpencodeSingleEnterFake()
        sess = TmuxAgentSession(
            "ses_263",
            load_driver("opencode"),
            cwd="/tmp",
            native_session_id=True,
            runner=fake,
            poll_interval_s=0.5,
            clock=clock,
            sleep=clock.sleep,
        )
        sess.open_with_initial_prompt("短指令测试", require_existing_session=True)
        assert enter_sent["count"] == 1  # 全局唯一一次 Enter！
        assert clock.now >= 3.1  # 1.0s 可用 + >=2.1s 静默观察窗

        # 场景 2：native_auto 路径 — 在观察窗内原生库已自增 user_count → 0 次 Enter 补发
        clock2 = _VirtualClock()
        enter_sent_2 = {"count": 0}

        class _OpencodeNativeAutoFake(_ColdStartFakeTmux):
            def __call__(self, argv: list[str]) -> str:
                idx = 3 if len(argv) >= 3 and argv[1] == "-L" else 1
                sub = argv[idx] if idx < len(argv) else ""
                args = argv[idx + 1 :]
                if sub == "capture-pane" and "-S" not in args:
                    if clock2.now >= 1.0:
                        existing = conn.execute(
                            "SELECT 1 FROM session_message WHERE id='m_u3'"
                        ).fetchone()
                        if not existing:
                            conn.execute(
                                "INSERT INTO session_message VALUES ('m_u3', 'ses_263', 'user', 4, 3000, 3000, ?)",
                                (json.dumps({"text": "自动提交"}),),
                            )
                            conn.commit()
                    return pane_avail
                if sub == "send-keys" and args[-1] == "Enter":
                    enter_sent_2["count"] += 1
                    return ""
                return super().__call__(argv)

        fake2 = _OpencodeNativeAutoFake()
        sess2 = TmuxAgentSession(
            "ses_263",
            load_driver("opencode"),
            cwd="/tmp",
            native_session_id=True,
            runner=fake2,
            poll_interval_s=0.5,
            clock=clock2,
            sleep=clock2.sleep,
        )
        sess2.open_with_initial_prompt("自动提交", require_existing_session=True)
        assert enter_sent_2["count"] == 0
        conn.close()


class TestColdStartHttp409Contract:
    SID = "9f542db0-564f-4614-895d-75b95d2cccc6"

    def _make_client(self) -> TestClient:
        return TestClient(
            create_app(),
            base_url="http://127.0.0.1:8093",
            client=("127.0.0.1", 50000),
        )

    def _patch_onto(self, monkeypatch: pytest.MonkeyPatch, exc: Exception) -> None:
        fake_svc = SimpleNamespace(
            enqueue_or_dispatch_next_task=MagicMock(side_effect=exc),
            interrupt_and_restart_send=MagicMock(side_effect=exc),
        )
        monkeypatch.setattr(session_service_mod, "get_default_session_service", lambda: fake_svc)

    @pytest.mark.parametrize(
        "endpoint",
        [
            f"/api/workbench/sessions/{SID}/send",
            f"/api/workbench/sessions/{SID}/interrupt-send",
        ],
    )
    @pytest.mark.parametrize(
        ("exc", "expected_kind"),
        [
            (
                TmuxSendError(
                    SID,
                    f"claude 原会话记录不存在（session={SID}）",
                    error_kind="session_record_missing",
                ),
                "session_record_missing",
            ),
            (
                TmuxSendError(
                    SID,
                    f"codex Choose working directory to resume this session (session={SID})",
                    error_kind="startup_auth_or_trust_blocked",
                ),
                "startup_auth_or_trust_blocked",
            ),
            (
                TmuxSendError(
                    SID,
                    f"opencode 启动后立即退出（session={SID}）",
                    error_kind="startup_process_exited",
                ),
                "startup_process_exited",
            ),
            (
                session_send.SessionGone(f"agy 那边找不到会话 {SID} 的转录，续不上"),
                "session_record_missing",
            ),
            (
                TmuxStartupError("frago-agent-x", "Quick safety check: Is this a project you trust?"),
                "startup_auth_or_trust_blocked",
            ),
            (
                TmuxStartupError("frago-agent-x", "(会话在就绪前已消失，未留下任何屏幕内容)"),
                "startup_process_exited",
            ),
        ],
    )
    def test_both_endpoints_return_controlled_409_and_clean_detail(
        self,
        monkeypatch: pytest.MonkeyPatch,
        endpoint: str,
        exc: Exception,
        expected_kind: str,
    ) -> None:
        self._patch_onto(monkeypatch, exc)
        resp = self._make_client().post(endpoint, json={"text": "继续"})
        assert resp.status_code == 409
        body = resp.json()
        assert body["error_kind"] == expected_kind
        assert body["block_reason"] is None
        detail = body["detail"]
        assert isinstance(detail, str) and detail.strip()
        for forbidden in (
            expected_kind,
            "session=",
            self.SID,
            "agy",
            "claude",
            "codex",
            "opencode",
            "TmuxSendError",
            "TmuxStartupError",
        ):
            assert forbidden.lower() not in detail.lower()

    def test_decisions_direct_call_still_raises_http_exception(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._patch_onto(
            monkeypatch,
            TmuxSendError(self.SID, "missing", error_kind="session_record_missing"),
        )
        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(
                workbench_routes.send_to_session(
                    self.SID, workbench_routes.SendRequest(text="确认", wait=False)
                )
            )
        assert exc_info.value.status_code == 409
        payload = getattr(exc_info.value, "payload", None)
        assert payload is not None
        assert payload["error_kind"] == "session_record_missing"
        assert payload["block_reason"] is None
