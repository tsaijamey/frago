"""WP-4 专项回归单测：tmux 单飞并发安全、跨进程写锁、零先验隔离、高频减负、探针收敛与凭据清理。"""

from __future__ import annotations

import dataclasses
import os
import shutil
import stat
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from frago.agent_driver import pane_lock, tmux_cmd
from frago.agent_driver.driver import (
    AgentDriver,
    PaneMatcher,
    load_driver,
)
from frago.agent_driver.drivers import agy as agy_driver
from frago.agent_driver.drivers import codex as codex_driver
from frago.agent_driver.drivers import opencode as opencode_driver
from frago.agent_driver.pool import WarmSessionPool
from frago.agent_driver.tmux_session import (
    TmuxAgentSession,
    TmuxUnavailableError,
    _default_runner,
)
from frago.agent_driver.transcript_source import JsonlTranscriptSource
from frago.session.adapters.kernel_adapters import (
    AgySessionAdapter,
    ClaudeCodeSessionAdapter,
    TurnCompletionVerdict,
)
from tests.agent_driver.test_tmux_session import FakeTmux, _no_sleep


def _echo_driver(**overrides) -> AgentDriver:
    base = AgentDriver(
        agent_type="echo",
        launch_command=lambda _ctx: "echo-agent",
        ready_signal=PaneMatcher("ready", r"READY"),
        submit=lambda s, p: (s.send_text(p), s.send_keys("Enter"), None)[-1],
        done_signal=PaneMatcher("done", r"^DONE$"),
        extract=lambda d: d.replace("DONE", "").strip(),
    )
    return dataclasses.replace(base, **overrides) if overrides else base


# ── 1. WarmSessionPool per-key 单飞并发安全 ──────────────────────────────────


class _ThreadSafeFakeTmux:
    """线程安全的可脚本化 tmux 替身，用于多线程并发冷启动单飞竞态验证。"""

    def __init__(self, *, open_delay_s: float = 0.05) -> None:
        self._lock = threading.Lock()
        self.open_delay_s = open_delay_s
        self.new_session_calls: list[str] = []
        self.alive: set[str] = set()
        self.live_cmd: dict[str, str] = {}
        self.on_new_session = None

    def __call__(self, argv: list[str]) -> str:
        verb = argv[1] if len(argv) > 1 else ""
        if verb == "new-session":
            name = argv[argv.index("-s") + 1]
            if callable(self.on_new_session):
                self.on_new_session(name)
            if self.open_delay_s > 0:
                time.sleep(self.open_delay_s)
            with self._lock:
                if name in self.alive:
                    raise subprocess.CalledProcessError(1, argv, stderr="duplicate session")
                self.new_session_calls.append(name)
                self.alive.add(name)
                self.live_cmd[name] = "opencode"
            return ""
        if verb == "has-session":
            name = argv[argv.index("-t") + 1]
            with self._lock:
                if name not in self.alive:
                    raise subprocess.CalledProcessError(1, argv)
            return ""
        if verb == "list-panes":
            return "0\n"
        if verb == "display-message":
            name = argv[argv.index("-t") + 1]
            with self._lock:
                return self.live_cmd.get(name, "opencode") + "\n"
        if verb == "capture-pane":
            return "Ask anything\n▣ Build · m · 1.0s\n"
        if verb == "kill-session":
            name = argv[argv.index("-t") + 1]
            with self._lock:
                self.alive.discard(name)
                self.live_cmd.pop(name, None)
            return ""
        return ""


def test_warm_pool_concurrent_cold_start_single_flight_same_session() -> None:
    """8 线程并发 acquire 同一冷会话：仅执行 1 次 new-session，全部拿到同一句柄，零撞名零覆盖。"""
    fake = _ThreadSafeFakeTmux(open_delay_s=0.04)
    pool = WarmSessionPool(max_size=8, runner=fake, async_evict=False)
    n_threads = 8
    barrier = threading.Barrier(n_threads)
    results: list[TmuxAgentSession] = []
    errors: list[BaseException] = []
    res_lock = threading.Lock()

    def _worker() -> None:
        try:
            barrier.wait(timeout=5.0)
            sess = pool.acquire("opencode", "shared-cold-sid", "/tmp")
            with res_lock:
                results.append(sess)
        except BaseException as exc:  # noqa: BLE001
            with res_lock:
                errors.append(exc)

    threads = [threading.Thread(target=_worker) for _ in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)

    assert errors == []
    assert len(results) == n_threads
    assert len({id(s) for s in results}) == 1
    assert fake.new_session_calls == ["frago-agent-shared-cold-sid"]
    assert len(pool) == 1


def test_warm_pool_concurrent_cold_start_different_sessions_run_in_parallel() -> None:
    """不同 session_id 冷启动必须可完全并行（在 open 内部通过 2 线程 Barrier 证明互不阻塞）。"""
    fake = _ThreadSafeFakeTmux(open_delay_s=0.0)
    both_in_open = threading.Barrier(2)
    fake.on_new_session = lambda _name: both_in_open.wait(timeout=3.0)

    pool = WarmSessionPool(max_size=8, runner=fake, async_evict=False)
    errors: list[BaseException] = []
    out: dict[str, TmuxAgentSession] = {}

    def _worker(sid: str) -> None:
        try:
            out[sid] = pool.acquire("opencode", sid, "/tmp")
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    t1 = threading.Thread(target=_worker, args=("parallel-a",))
    t2 = threading.Thread(target=_worker, args=("parallel-b",))
    t1.start()
    t2.start()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)

    assert errors == []
    assert set(out.keys()) == {"parallel-a", "parallel-b"}
    assert out["parallel-a"] is not out["parallel-b"]


# ── 2. 统一物理窗格跨进程 + 跨池写锁 ────────────────────────────────────────


def test_pane_lock_normalization_and_same_thread_reentrancy() -> None:
    """session_id 与 tmux_name 归一化为同一锁键；同线程可重入不死锁。"""
    assert pane_lock.normalize_pane_lock_key(
        session_id="sid-1"
    ) == pane_lock.normalize_pane_lock_key(tmux_name="frago-agent-sid-1")
    with (
        pane_lock.pane_write_lock(session_id="sid-1") as p1,
        pane_lock.pane_write_lock(tmux_name="frago-agent-sid-1") as p2,
    ):
        assert p1 == p2


def test_pane_lock_serializes_two_separate_warm_pools_targeting_same_tmux_name() -> None:
    """PA 与 WebUI 两个独立 WarmSessionPool 实例指向同一 tmux_name 时，共享物理窗格写锁互不交错。"""
    order: list[str] = []
    order_lock = threading.Lock()
    entered_first = threading.Event()
    allow_first_finish = threading.Event()

    def slow_submit(sess: TmuxAgentSession, prompt: str) -> None:
        with order_lock:
            order.append(f"begin:{prompt}")
        if prompt == "from-pa":
            entered_first.set()
            allow_first_finish.wait(timeout=3.0)
        sess.send_text(prompt)
        sess.send_keys("Enter")
        with order_lock:
            order.append(f"end:{prompt}")

    drv = _echo_driver(submit=slow_submit)
    # 两个独立会话句柄模拟 PA 池与 WebUI 池各自构造的 TmuxAgentSession
    sess_pa = TmuxAgentSession("same-pane", drv, cwd="/tmp", runner=FakeTmux(["> ", "ok\nDONE", "ok\nDONE"]), sleep=_no_sleep)
    sess_ui = TmuxAgentSession("same-pane", drv, cwd="/tmp", runner=FakeTmux(["> ", "ok\nDONE", "ok\nDONE"]), sleep=_no_sleep)
    assert sess_pa.tmux_name == sess_ui.tmux_name

    t_pa = threading.Thread(target=lambda: sess_pa.send("from-pa", timeout_s=5))
    t_pa.start()
    assert entered_first.wait(timeout=3.0)

    t_ui = threading.Thread(target=lambda: sess_ui.send("from-ui", timeout_s=5))
    t_ui.start()
    time.sleep(0.05)
    # WebUI 线程必须阻塞在物理窗格锁外，尚未进入 begin:from-ui
    with order_lock:
        assert order == ["begin:from-pa"]

    allow_first_finish.set()
    t_pa.join(timeout=5.0)
    t_ui.join(timeout=5.0)

    assert order == ["begin:from-pa", "end:from-pa", "begin:from-ui", "end:from-ui"]


def test_pane_lock_cross_process_mutual_exclusion(tmp_path: Path, monkeypatch) -> None:
    """跨进程互斥：子进程持有物理窗格写锁期间，父进程尝试获取必须超时；释放后立刻成功。"""
    monkeypatch.setenv("FRAGO_HOME", str(tmp_path))
    ready_file = tmp_path / "child_locked"
    release_file = tmp_path / "child_release"
    child_code = (
        "import pathlib, time\n"
        "from frago.agent_driver.pane_lock import pane_write_lock\n"
        f"ready = pathlib.Path({str(ready_file)!r})\n"
        f"release = pathlib.Path({str(release_file)!r})\n"
        "with pane_write_lock(session_id='xproc-1', timeout_s=5.0):\n"
        "    ready.write_text('locked')\n"
        "    deadline = time.monotonic() + 5.0\n"
        "    while not release.exists() and time.monotonic() < deadline:\n"
        "        time.sleep(0.02)\n"
    )
    env = {**os.environ, "FRAGO_HOME": str(tmp_path)}
    proc = subprocess.Popen([sys.executable, "-c", child_code], env=env)
    try:
        deadline = time.monotonic() + 5.0
        while not ready_file.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ready_file.exists()

        with (
            pytest.raises(pane_lock.PaneLockTimeoutError),
            pane_lock.pane_write_lock(tmux_name="frago-agent-xproc-1", timeout_s=0.12),
        ):
            pass

        release_file.write_text("go")
        proc.wait(timeout=5.0)
        assert proc.returncode == 0

        with pane_lock.pane_write_lock(session_id="xproc-1", timeout_s=1.0):
            pass
    finally:
        release_file.write_text("go")
        proc.wait(timeout=5.0)


def test_pane_lock_atomic_lockfile_fallback_without_fcntl_or_msvcrt(
    tmp_path: Path, monkeypatch
) -> None:
    """无 fcntl 且无 msvcrt 时退回 O_CREAT|O_EXCL 原子锁文件，仍保证互斥与死 PID 回收。"""
    monkeypatch.setenv("FRAGO_HOME", str(tmp_path))
    monkeypatch.setattr(pane_lock, "fcntl", None)
    monkeypatch.setattr(pane_lock, "msvcrt", None)

    # 预埋一个死 PID 锁文件应被自动回收
    atomic_path = pane_lock.pane_lock_path(session_id="fallback-1").with_suffix(".atomic.lock")
    atomic_path.parent.mkdir(parents=True, exist_ok=True)
    atomic_path.write_text("999999999\n", encoding="utf-8")

    with pane_lock.pane_write_lock(session_id="fallback-1", timeout_s=1.0):
        assert atomic_path.exists()
    assert not atomic_path.exists()


# ── 3. 统一 tmux_cmd 与零先验环境加固 ───────────────────────────────────────


def test_tmux_cmd_builder_and_timeout_env(monkeypatch) -> None:
    """build_tmux_argv 解析缓存绝对路径并尊重 FRAGO_TMUX_SOCKET；_default_runner 带硬超时且可配置。"""
    monkeypatch.setenv("FRAGO_TMUX_SOCKET", "my-iso-sock")
    exe = tmux_cmd.resolve_tmux_executable()
    assert Path(exe).name == "tmux"
    assert tmux_cmd.build_tmux_argv("list-sessions") == [exe, "-L", "my-iso-sock", "list-sessions"]
    assert tmux_cmd.build_tmux_argv("-V") == [exe, "-V"]

    monkeypatch.setenv("FRAGO_TMUX_TIMEOUT_S", "4.5")
    captured: dict[str, object] = {}

    def fake_run(argv, **kwargs):
        captured["argv"] = argv
        captured["timeout"] = kwargs.get("timeout")
        return SimpleNamespace(stdout="ok\n", returncode=0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert _default_runner(["tmux", "list-sessions"]) == "ok\n"
    assert captured["timeout"] == 4.5


def test_open_missing_tmux_raises_chinese_guidance_not_file_not_found(monkeypatch) -> None:
    """本机未安装 tmux 时，open() 抛出清晰中文安装提示 TmuxUnavailableError，禁抛裸 FileNotFoundError。"""
    from frago.agent_driver import tmux_session as ts

    monkeypatch.setattr(ts.shutil, "which", lambda _name: None)
    sess = TmuxAgentSession("no-tmux", _echo_driver(), cwd="/tmp", sleep=_no_sleep)
    with pytest.raises(TmuxUnavailableError) as exc_info:
        sess.open()
    assert not isinstance(exc_info.value, FileNotFoundError)
    assert "未检测到 tmux" in str(exc_info.value)


def test_open_downgrades_env_injection_for_tmux_below_3_0(monkeypatch) -> None:
    """tmux < 3.0 不支持 new-session -e：自动降级走命令行 env K=V 前缀。"""
    from frago.agent_driver import tmux_session as ts

    monkeypatch.setattr(ts, "_WINDOWS", False)
    fake = FakeTmux(["READY"])
    sess = TmuxAgentSession(
        "old-tmux",
        _echo_driver(),
        cwd="/tmp",
        env={"CUSTOM_FLAG": "hello world"},
        runner=fake,
        sleep=_no_sleep,
    )
    sess._tmux_version_override = (2, 9)
    sess.open(ready_timeout_s=5)
    new_sess = [c for c in fake.commands if c[1:2] == ["new-session"]][0]
    assert "-e" not in new_sess
    assert new_sess[-3:-1] == ["/bin/sh", "-c"]
    assert "env " in new_sess[-1]
    assert "CUSTOM_FLAG='hello world'" in new_sess[-1]


def test_is_alive_checks_pane_dead_and_non_posix_shells_in_shell_lists() -> None:
    """pane_dead == 1 时 is_alive() 必须返回 False；nu/xonsh/pwsh 均纳入空壳判定名单。"""
    from frago.server.services import harness_lifecycle_coordinator as coord_mod
    from frago.server.services import ui_session_lifecycle as life_mod

    class _DeadPaneTmux:
        def __call__(self, argv: list[str]) -> str:
            verb = argv[1] if len(argv) > 1 else ""
            if verb == "has-session":
                return ""  # remain-on-exit on 时 has-session 仍返回 0
            if verb == "list-panes":
                return "1\n"
            return ""

    sess = TmuxAgentSession("dead-1", _echo_driver(), cwd="/tmp", runner=_DeadPaneTmux(), sleep=_no_sleep)
    assert sess.is_alive() is False

    for sh in ("nu", "xonsh", "pwsh"):
        assert sh in coord_mod._SHELL_NAMES
        assert sh in life_mod._SHELL_NAMES
        shell_sess = TmuxAgentSession(
            "sh-1",
            _echo_driver(),
            cwd="/tmp",
            runner=lambda argv, _sh=sh: f"{_sh}\n" if argv[1:2] == ["display-message"] else "",
            sleep=_no_sleep,
        )
        assert shell_sess.has_live_agent() is False


def test_dynamic_escape_time_for_soft_interrupt_and_opencode_modal(monkeypatch) -> None:
    """软中断与 opencode 关闭更新浮层动态读取 escape-time，读不到默认 0.6s，绝不改全局配置。"""
    from frago.server.services import session_send

    tmux_cmd.clear_tmux_cmd_caches()

    # 1) escape-time=500ms -> 等待 0.6s
    assert tmux_cmd.soft_interrupt_escape_delay_s(runner=lambda _argv: "500\n") == pytest.approx(0.6)
    # 2) escape-time=10ms -> 至少 0.25s
    assert tmux_cmd.soft_interrupt_escape_delay_s(runner=lambda _argv: "10\n") == pytest.approx(0.25)
    # 3) 读取失败 -> 保守回退 0.6s
    assert tmux_cmd.soft_interrupt_escape_delay_s(runner=lambda _argv: "") == pytest.approx(0.6)

    sleeps: list[float] = []
    sent: list[str] = []
    pooled = SimpleNamespace(
        _native_client=False,
        _run=lambda argv: "500\n" if "escape-time" in argv else "",
        send_keys=lambda k: sent.append(k),
    )
    session_send._send_soft_interrupt_keys("frago-agent-esc", pooled, sleep_fn=sleeps.append)
    assert sent == ["Escape", "C-c"]
    assert sleeps == [pytest.approx(0.6)]

    # opencode 关闭更新模态也遵循动态 escape-time
    modal_sleeps: list[float] = []
    modal_fake = FakeTmux(["READY"])
    oc_sess = TmuxAgentSession(
        "oc-esc",
        load_driver("opencode"),
        cwd="/tmp",
        runner=modal_fake,
        sleep=modal_sleeps.append,
    )
    opencode_driver._dismiss_update_modal(oc_sess)
    assert any(c[-1] == "Escape" for c in modal_fake.sent_keys())
    assert modal_sleeps == [pytest.approx(0.6)]


@pytest.mark.real_agent
@pytest.mark.skipif(shutil.which("tmux") is None, reason="需要本机安装 tmux")
def test_real_isolated_tmux_remain_on_exit_and_frago_sid(monkeypatch, tmp_path: Path) -> None:
    """独立隔离 tmux server 实测：全局 remain-on-exit on 下，新建会话强制会话级 off + 写 @frago_sid，绝不篡改全局。"""
    sock = f"frago-test-wp4-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    monkeypatch.setenv("FRAGO_TEST_REAL_STAGE", "1")
    monkeypatch.setenv("FRAGO_TMUX_SOCKET", sock)
    try:
        # 起隔离 server 并模拟用户在 ~/.tmux.conf 打开了全局 remain-on-exit on
        subprocess.run(
            ["tmux", "-L", sock, "-f", "/dev/null", "new-session", "-d", "-s", "anchor", "/bin/sh", "-c", "sleep 30"],
            check=True,
            capture_output=True,
            timeout=5,
        )
        subprocess.run(
            ["tmux", "-L", sock, "set-option", "-g", "remain-on-exit", "on"],
            check=True,
            capture_output=True,
            timeout=5,
        )

        drv = _echo_driver(
            launch_command=lambda _ctx: f"{sys.executable} -c \"import time; print('READY', flush=True); time.sleep(30)\"",
        )
        sess = TmuxAgentSession("real-iso-sid", drv, cwd=str(tmp_path))
        sess.open(ready_timeout_s=5.0)
        assert sess.is_alive() is True

        # 验证全局 remain-on-exit 仍保持用户设置的 on（绝不篡改全局）
        global_roe = subprocess.run(
            ["tmux", "-L", sock, "show-option", "-gv", "remain-on-exit"],
            capture_output=True,
            text=True,
            check=True,
            timeout=5,
        ).stdout.strip()
        assert global_roe == "on"

        # 验证本会话为会话级 remain-on-exit off 且 @frago_sid 已落位
        sess_roe = subprocess.run(
            ["tmux", "-L", sock, "show-option", "-t", sess.tmux_name, "-v", "remain-on-exit"],
            capture_output=True,
            text=True,
            check=True,
            timeout=5,
        ).stdout.strip()
        assert sess_roe == "off"

        sess_sid = subprocess.run(
            ["tmux", "-L", sock, "show-option", "-t", sess.tmux_name, "-v", "@frago_sid"],
            capture_output=True,
            text=True,
            check=True,
            timeout=5,
        ).stdout.strip()
        assert sess_sid == "real-iso-sid"

        # 单独验证 remain-on-exit on 的死窗格被 is_alive() 正确判为 False
        subprocess.run(
            ["tmux", "-L", sock, "new-session", "-d", "-s", "frago-agent-dead-check", "/bin/sh", "-c", "true"],
            check=True,
            capture_output=True,
            timeout=5,
        )
        time.sleep(0.3)
        dead_sess = TmuxAgentSession("dead-check", drv, cwd=str(tmp_path))
        assert dead_sess.is_alive() is False

        sess.close()
    finally:
        subprocess.run(["tmux", "-L", sock, "kill-server"], capture_output=True, timeout=5, check=False)


# ── 4. 高频子进程减负 ───────────────────────────────────────────────────────


def test_agy_polling_reuses_tick_pane_and_throttles_live_agent_to_1x_spawn(
    tmp_path: Path, monkeypatch
) -> None:
    """agy 活跃轮询拍仅触发 1 次 capture-pane（零重复 capture-pane、零每拍 display-message）。"""
    monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(tmp_path))
    monkeypatch.setattr(agy_driver, "_claim_once", lambda _s: "conv-1x")
    monkeypatch.setattr(agy_driver, "_bound_session_id", lambda _s: "conv-1x")

    tick_calls = [0]

    def fake_probe_turn(sid, pane_text=None):
        tick_calls[0] += 1
        if tick_calls[0] == 1:
            return TurnCompletionVerdict(
                done=True,
                stop_reason="end_turn",
                final_text="prev answer",
                unknown=False,
                turn_id="turn-0",
            )
        if tick_calls[0] >= 6:
            return TurnCompletionVerdict(
                done=True,
                stop_reason="end_turn",
                final_text="done answer",
                unknown=False,
                turn_id="turn-1",
            )
        return TurnCompletionVerdict(
            done=False,
            stop_reason=None,
            final_text="",
            unknown=False,
            turn_id="turn-1",
        )

    monkeypatch.setattr(AgySessionAdapter, "probe_turn_completion", staticmethod(fake_probe_turn))

    busy_pane = "⣯  Working...\nesc to cancel\n"
    ready_pane = ">\n? for shortcuts\n"
    fake = FakeTmux([ready_pane, ready_pane, busy_pane, busy_pane, busy_pane, busy_pane, ready_pane])
    drv = dataclasses.replace(load_driver("agy"), submit=lambda _s, _p: None)
    sess = TmuxAgentSession("conv-1x", drv, cwd=str(tmp_path), runner=fake, sleep=_no_sleep)
    res = sess.send("go", timeout_s=10)
    assert res.status == "ok"
    assert res.text == "done answer"

    # pre-snapshot (1) + pre-submit baseline probe (1) + 5 拍轮询各 1 次 = 7 次 capture-pane；
    # 过去 5 拍轮询会触发 5*2=10 次 capture-pane + 5 次 display-message！
    captures = [c for c in fake.commands if c[1:2] == ["capture-pane"]]
    displays = [c for c in fake.commands if c[1:2] == ["display-message"]]
    assert len(captures) <= 7
    assert len(displays) == 0


def test_harness_coordinator_scans_process_table_once_per_round_and_batches_discover(
    monkeypatch,
) -> None:
    """协调器单轮 _scan_and_reclaim_sync 仅扫描 1 次进程表；discover_harnesses 单次 list-panes -a。"""
    from frago.server.services import harness_lifecycle_coordinator as coord_mod

    coord = coord_mod.AgentHarnessLifecycleCoordinator()
    proc_table_calls = [0]

    def fake_proc_table():
        proc_table_calls[0] += 1
        return {101: (1, "claude", False), 102: (1, "codex", False), 103: (1, "agy", False)}

    monkeypatch.setattr(coord_mod, "_collect_process_table", fake_proc_table)
    monkeypatch.setattr(coord_mod, "_tmux_executor_override", lambda *_a: "")

    harnesses = [
        coord_mod.TmuxHarnessMeta(
            name=f"frago-agent-h{i}",
            session_id=f"h{i}",
            kernel="codex",
            created_epoch_secs=time.time() - 10,
            attached_clients=0,
            pane_command="codex",
            pane_pid=100 + i,
            pane_text="› \n",
        )
        for i in (1, 2, 3)
    ]
    cfg = SimpleNamespace(
        idle_timeout_secs=1800,
        worker_idle_timeout_secs=300,
        observed_cooling_grace_secs=120,
        wedged_forensic_ttl_secs=86400,
        global_reclaim_enabled=True,
    )
    with (
        patch.object(coord, "discover_harnesses", return_value=harnesses),
        patch.object(coord, "_is_async_dispatch_active", return_value=False),
        patch.object(coord, "_has_pending_workbench_queue", return_value=False),
        patch.object(coord, "_find_pooled_session", return_value=None),
    ):
        coord._scan_and_reclaim_sync(cfg)

    assert proc_table_calls[0] == 1

    # discover_harnesses：3 个会话仅触发 1 次 list-sessions + 1 次 list-panes -a（非 3 次 list-panes）
    tmux_calls: list[tuple[str, ...]] = []

    def fake_tmux(*args: str) -> str:
        tmux_calls.append(args)
        if args[0] == "list-sessions":
            return (
                "frago-agent-a\t1000\t0\tsid-a\n"
                "frago-agent-b\t1000\t0\tsid-b\n"
                "frago-agent-c\t1000\t0\tsid-c\n"
            )
        if args[0] == "list-panes":
            return (
                "frago-agent-a\tcodex\t201\n"
                "frago-agent-b\tcodex\t202\n"
                "frago-agent-c\tcodex\t203\n"
            )
        if args[0] == "capture-pane":
            return "› \n"
        return ""

    monkeypatch.setattr(coord_mod, "_tmux_executor_override", fake_tmux)
    found = coord.discover_harnesses()
    assert len(found) == 3
    assert [h.session_id for h in found] == ["sid-a", "sid-b", "sid-c"]
    assert sum(1 for c in tmux_calls if c[0] == "list-panes") == 1


def test_tmux_sessions_service_o1_frago_sid_and_2_spawn_terminal_capture(monkeypatch) -> None:
    """find_for_session 优先经 @frago_sid O(1) 反查；capture_session_terminal 仅 2 次 tmux spawn、0 次 ps。"""
    from frago.server.services import tmux_sessions_service as tsvc

    calls: list[tuple[str, ...]] = []

    def fake_tmux(*args: str) -> str:
        calls.append(args)
        if args[0] == "list-sessions":
            return (
                "frago-agent-feishu_oc_other1\tother-sid-1\n"
                "frago-agent-feishu_oc_other2\tother-sid-2\n"
                "frago-agent-feishu_oc_target\treal-target-sid\n"
            )
        if args[0] == "list-panes":
            if "#{@frago_sid}" in args[-1]:
                return (
                    "frago-agent-feishu_oc_other1\tother-sid-1\tagy\t0\n"
                    "frago-agent-feishu_oc_target\treal-target-sid\tagy\t0\n"
                )
            return "frago-agent-feishu_oc_target\tagy\t555\t0\n"
        if args[0] == "capture-pane":
            return "hello terminal\n>\n? for shortcuts\n"
        return ""

    monkeypatch.setattr(tsvc, "_tmux", fake_tmux)
    ps_called = [0]
    monkeypatch.setattr(tsvc, "_memory_mb", lambda: (ps_called.__setitem__(0, ps_called[0] + 1), {})[1])

    # 1) find_for_session O(1)：只抓命中的那 1 个窗格，不扫 other1 / other2
    link = tsvc.find_for_session("real-target-sid")
    assert link is not None
    assert link.name == "frago-agent-feishu_oc_target"
    capture_targets = [c[-1] for c in calls if c[0] == "capture-pane"]
    assert capture_targets == ["frago-agent-feishu_oc_target"]

    # 2) capture_session_terminal：严格 2 次 tmux spawn（list-panes -a + capture-pane），0 次 ps
    calls.clear()
    ps_called[0] = 0
    snap = tsvc.capture_session_terminal("real-target-sid", lines=200)
    assert snap["alive"] is True
    assert snap["tmux_name"] == "frago-agent-feishu_oc_target"
    assert len(calls) == 2
    assert calls[0][0] == "list-panes"
    assert calls[1][0] == "capture-pane"
    assert ps_called[0] == 0

    # 3) Level 3 降级闭环：未知内核在 TmuxWaitingInfo 与 busy_probe 显式携带 capability_level 与 unsupported_reason
    busy_res = tsvc.probe_session_terminal_busy("idle text", kernel="nonexistent-kernel")
    assert busy_res.capability_level == "unsupported"
    assert busy_res.unsupported_reason == "busy_probe_unsupported:nonexistent-kernel"


# ── 5. 跨层状态探针单一事实源 + facets 缓存 + 认领锚点 + #150 + 凭据安全 ─────


def test_agy_and_claude_adapters_converged_probes_and_empty_pane_conservative() -> None:
    """AgySessionAdapter 与 ClaudeCodeSessionAdapter 消除老正则分叉、先剥 ANSI 且空屏保守判非空闲。"""
    agy_adapter = AgySessionAdapter()
    claude_adapter = ClaudeCodeSessionAdapter()

    # 空屏一律保守判非空闲
    assert agy_adapter.probe_harness_idle("agy-1", pane_text="").is_terminal_idle is False
    assert agy_adapter._is_pane_idle_ready("") is False
    assert claude_adapter.probe_harness_idle("cl-1", pane_text="   \n").is_terminal_idle is False

    # agy 后台 cron 常驻 esc to cancel + 空输入框 > + ? for shortcuts：委托 agy 驱动豁免，不再被老正则误拦！
    cron_idle_pane = (
        "Background task running\n"
        ">\n"
        "? for shortcuts   esc to cancel   Gemini 4 Neon\n"
    )
    assert agy_adapter._is_pane_idle_ready(cron_idle_pane) is True
    with patch.object(
        agy_adapter,
        "probe_turn_completion",
        return_value=TurnCompletionVerdict(done=False, unknown=False),
    ):
        v_cron = agy_adapter.probe_harness_idle("agy-cron", pane_text=cron_idle_pane)
        assert v_cron.is_busy is False
        assert v_cron.is_terminal_idle is True

    # agy 1.6.x 盲文活跃转轮位于距底 14 行（超过旧 6 行窗口）：委托 agy 驱动准确判忙！
    braille_busy_pane = (
        "⣯  5/6 steps · Running command... 3s\n"
        + "\n".join(f"  step detail line {i}" for i in range(12))
        + "\nstatus footer\n"
    )
    with patch.object(
        agy_adapter,
        "probe_turn_completion",
        return_value=TurnCompletionVerdict(done=False, unknown=False),
    ):
        v_braille = agy_adapter.probe_harness_idle("agy-braille", pane_text=braille_busy_pane)
        assert v_braille.is_busy is True
        assert v_braille.is_terminal_idle is False

    # Claude ANSI SGR 转义落在 shells still running 内部：先剥 ANSI 准确识别后台子外壳！
    ansi_subshell_pane = (
        "Working...\n"
        "────────────────────\n"
        "❯ \n"
        "(\x1b[33m2\x1b[0m \x1b[1mshells\x1b[0m still running)\n"
    )
    v_ansi = claude_adapter.probe_harness_idle("cl-ansi", pane_ansi=ansi_subshell_pane)
    assert v_ansi.is_busy is True
    assert v_ansi.has_running_subshells is True


def test_driver_facets_cached_property_and_subscription_probe() -> None:
    """AgentDriver.facets 为 cached_property 且包含 subscription_probe 切面。"""
    drv = load_driver("agy")
    f1 = drv.facets
    f2 = drv.facets
    assert f1 is f2
    assert "subscription_probe" in f1.as_dict()
    assert f1.subscription_probe.capability_level == "native"


def test_agy_clear_input_registered_and_confirms_redraw() -> None:
    """agy 驱动已注册带重绘确认的 clear_input，能发 C-u + 探针 x 确认后退格。"""
    drv = load_driver("agy")
    assert drv.clear_input is not None
    panes = [
        "> residual text\n? for shortcuts\n",  # pane_before
        "> x\n? for shortcuts\n",              # probe confirmed
    ]
    fake = FakeTmux(panes)
    sess = TmuxAgentSession("agy-clear", drv, cwd="/tmp", runner=fake, sleep=_no_sleep)
    assert drv.clear_input(sess) is True
    keys = [c[-1] for c in fake.sent_keys()]
    assert "C-u" in keys
    assert "x" in keys
    assert keys[-1] == "BSpace"


def test_agy_issue_150_multi_paragraph_blank_lines_do_not_escape_while_t05_kept() -> None:
    """#150 多段助手正文空行不再重置块态导致第 2 段错误示例逃逸，同时保留对 T-05 真实末尾报错的识别。"""
    footer = ">\n\n? for shortcuts                                          Gemini 4 Neon · high\n"

    # 1) 多段正文：第 2 段先有说明句，紧接 Error: 401
    multi_para_prose = (
        "● 排查结论如下：\n"
        "\n"
        "我们在压测日志中观察到两类典型错误样例：\n"
        "Error: 401 Unauthorized\n"
        "Quota exceeded\n"
        "\n"
        + footer
    )
    assert agy_driver._NEEDS_INPUT.matches(multi_para_prose) is False

    # 2) 多段正文：第 2 段缩进引用报错
    multi_para_indented = (
        "● 排查结论如下：\n"
        "\n"
        "  Error: invalid api key provided\n"
        "  Quota exceeded for current plan\n"
        "\n"
        + footer
    )
    assert agy_driver._NEEDS_INPUT.matches(multi_para_indented) is False

    # 3) 多段正文：夹在两段中文正文之间的报错样例
    multi_para_sandwiched = (
        "● 第一段概述。\n"
        "\n"
        "Error: 401 Unauthorized\n"
        "\n"
        "上述报错已在最新提交中彻底修复。\n"
        "\n"
        + footer
    )
    assert agy_driver._NEEDS_INPUT.matches(multi_para_sandwiched) is False

    # 4) 多段正文：第 2 段以 Error: 起头但属于中文分析句
    multi_para_cjk_analysis = (
        "● 以下是鉴权测试说明：\n"
        "\n"
        "Error: 401 Unauthorized 是我们构造的预期报错样例，不代表真实登录失效。\n"
        "\n"
        + footer
    )
    assert agy_driver._NEEDS_INPUT.matches(multi_para_cjk_analysis) is False

    # 5) 多段正文：代码块内包含报错样例
    multi_para_code_fence = (
        "● 复现日志如下：\n"
        "\n"
        "```\n"
        "Error: invalid api key provided\n"
        "```\n"
        "\n"
        + footer
    )
    assert agy_driver._NEEDS_INPUT.matches(multi_para_code_fence) is False

    # 6) T-05 真实末尾系统报错仍必须准确命中！
    real_trailing_error = (
        "● 上一轮已完成。\n"
        "\n"
        "Error: invalid api key provided\n"
        "\n"
        + footer
    )
    assert agy_driver._NEEDS_INPUT.matches(real_trailing_error) is True


def test_codex_and_opencode_cross_process_claim_anchor_fallback_and_progress_token(
    tmp_path: Path, monkeypatch
) -> None:
    """codex / opencode 跨进程认领回退 session.created_at()；TranscriptSource 使用公共 progress_token。"""
    # 1) codex 跨进程锚点回退
    seen_codex: list[tuple[str, int]] = []
    monkeypatch.setattr(codex_driver.codex_store, "get_binding", lambda _sid: None)
    monkeypatch.setattr(
        codex_driver.codex_store,
        "claim_session",
        lambda cwd, since_ms: (seen_codex.append((cwd, since_ms)), "cx-claimed-1")[1],
    )
    monkeypatch.setattr(codex_driver.codex_store, "put_binding", lambda *_a: None)
    monkeypatch.setattr(
        "frago.session.session_origin.record_attributed_dispatch", lambda *_a, **_kw: None
    )

    cx_sess = TmuxAgentSession(
        "cx-xproc",
        load_driver("codex"),
        cwd=str(tmp_path),
        runner=lambda argv: "1700000123\n" if argv[1:2] == ["display-message"] else "",
        sleep=_no_sleep,
    )
    codex_driver._CLAIM_ANCHORS.pop(cx_sess, None)
    codex_driver._LAUNCH_ANCHORS.pop("cx-xproc", None)
    assert codex_driver._claim_once(cx_sess) == "cx-claimed-1"
    assert seen_codex == [(str(tmp_path), 1700000123000)]

    # 2) opencode 跨进程锚点回退（created_at + @frago_claim_tail）
    seen_oc: list[tuple[str, str, int, str]] = []
    monkeypatch.setattr(opencode_driver.opencode_store, "get_binding", lambda _sid: None)
    monkeypatch.setattr(
        opencode_driver.opencode_store,
        "claim_and_bind",
        lambda sid, cwd, since_ms, tail: (
            seen_oc.append((sid, cwd, since_ms, tail)),
            "ses_xproc_1",
        )[1],
    )

    def oc_runner(argv: list[str]) -> str:
        if argv[1:2] == ["display-message"] and "#{session_created}" in argv:
            return "1700000456\n"
        if argv[1:2] == ["show-option"] and "@frago_claim_tail" in argv:
            return "tailmarker42\n"
        return ""

    oc_sess = TmuxAgentSession(
        "oc-xproc",
        load_driver("opencode"),
        cwd=str(tmp_path),
        runner=oc_runner,
        sleep=_no_sleep,
    )
    opencode_driver._CLAIM_ANCHORS.pop(oc_sess, None)
    assert opencode_driver._claim_once(oc_sess) == "ses_xproc_1"
    assert seen_oc == [("oc-xproc", str(tmp_path), 1700000456000, "tailmarker42")]

    # 3) JsonlTranscriptSource.progress_token 公共接口（无需反射 _resolve_path）
    tfile = tmp_path / "sample.jsonl"
    tfile.write_text('{"a":1}\n', encoding="utf-8")
    resolve_calls = [0]

    def provider() -> Path:
        resolve_calls[0] += 1
        return tfile

    src = JsonlTranscriptSource("claude", provider)
    tok1 = src.progress_token()
    tok2 = src.progress_token()
    assert tok1 is not None and tok1 == tok2
    # 文件锁定后重复 progress_token 走 O(1) stat，不再重复调用 path_provider
    assert resolve_calls[0] == 1


def test_coreagent_launch_json_0600_erased_after_read_and_orphan_run_dir_cleaned(
    tmp_path: Path, monkeypatch
) -> None:
    """CoreAgent launch.json 原子写 0o600、读后擦除，启动孤儿清理同步删失效 run_dir 与超龄孤儿目录。"""
    from frago.agent_driver import coreagent_pane_host as host
    from frago.server.services import coreagent_runner
    from frago.server.services import ui_session_lifecycle as life
    from frago.session import service as session_service_mod
    from frago.session.service import LiveRuntimeProbes, SessionOntologyService
    from frago.session.store import SessionOntologyStore

    # 1) launch.json 0o600 原子写 + _run_pane_host 读后立即擦除
    run_dir = tmp_path / "frago-core-tmux-sec-1"
    run_dir.mkdir(parents=True)
    (run_dir / "stdout.jsonl").write_text("", encoding="utf-8")
    (run_dir / "stderr.log").write_text("", encoding="utf-8")
    (run_dir / "stdin.jsonl").write_text("", encoding="utf-8")
    (run_dir / "prompt.txt").write_text("hi", encoding="utf-8")

    launch_path = run_dir / "launch.json"
    host._write_secret_json_atomic(
        launch_path,
        {
            "session_id": "core_sec_1",
            "mode": "oneshot",
            "cmd": [sys.executable, "-c", "import sys; print('{\"type\":\"result\",\"is_error\":false,\"result\":\"OK\"}')"],
            "cwd": str(tmp_path),
            "env": {"ANTHROPIC_API_KEY": "sk-secret-do-not-leave"},
            "unset_env": [],
            "pane_log": str(tmp_path / "pane.log"),
        },
    )
    if os.name != "nt":
        assert stat.S_IMODE(launch_path.stat().st_mode) == 0o600

    rc = host._run_pane_host(run_dir)
    assert rc == 0
    assert not launch_path.exists()
    assert (run_dir / "session.id").read_text(encoding="utf-8").strip() == "core_sec_1"

    # 2) 启动孤儿清理：删死 marker 时同步删其 run_dir，同时清理超龄孤儿 run_dir，保留活目录
    panes_root = tmp_path / "panes"
    panes_root.mkdir()
    temp_root = tmp_path / "fake_tmp"
    temp_root.mkdir()
    monkeypatch.setattr(host, "panes_dir", lambda: panes_root)

    stale_run = temp_root / "frago-core-tmux-stale-marker"
    stale_run.mkdir()
    (stale_run / "core.pid").write_text("999999999\n", encoding="utf-8")
    (panes_root / "core_stale.active_run").write_text(f"{stale_run}\n", encoding="utf-8")

    aged_orphan = temp_root / "frago-core-tmux-aged-orphan"
    aged_orphan.mkdir()
    old_ts = time.time() - 7200.0
    os.utime(aged_orphan, (old_ts, old_ts))

    live_run = temp_root / "frago-core-tmux-live-active"
    live_run.mkdir()
    (live_run / "core.pid").write_text(f"{os.getpid()}\n", encoding="utf-8")
    (live_run / "session.id").write_text("core_live_keep\n", encoding="utf-8")
    (panes_root / "core_live_keep.active_run").write_text(f"{live_run}\n", encoding="utf-8")

    store = SessionOntologyStore(
        tmp_path / "session-ontology-store.json",
        legacy_ledger_path=tmp_path / "agent-launches.json",
    )
    onto_svc = SessionOntologyService(store=store)
    monkeypatch.setattr(session_service_mod, "get_default_session_service", lambda: onto_svc)
    monkeypatch.setattr(coreagent_runner, "live_states", lambda: {})
    monkeypatch.setattr(
        session_service_mod,
        "collect_live_runtime_probes",
        lambda **_kw: LiveRuntimeProbes(),
    )
    monkeypatch.setattr(life, "_list_coreagent_tmux_panes", lambda: [])

    summary = life.UiSessionLifecycleService().reconcile_startup_orphans(
        now_s=time.time(),
        temp_root=temp_root,
    )
    assert summary["markers_cleaned"] == 1
    assert summary["run_dirs_cleaned"] == 2
    assert not stale_run.exists()
    assert not aged_orphan.exists()
    assert live_run.exists()
    assert (panes_root / "core_live_keep.active_run").exists()
