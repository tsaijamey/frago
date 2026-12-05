"""Phase 1 单测：UiSessionRunner 透传纠偏 + 配置缺省自愈。

spec 20260625-webui-session-lifecycle-mediator / Phase 1。验证：
- 同一 session_id 第二次 send 复用常驻会话（未重建）。
- 冷会话触发 pool resume 重建（acquire 重新建会话）。
- UI runner 的 pool 与 PA PaTmuxRunner 的 pool 实例隔离。
- config.json 缺 webui_sessions 段时由 load_config 缺省自愈补 10/1800 并回写。
"""

from __future__ import annotations

import json
from types import SimpleNamespace

from frago.agent_driver.tmux_session import TurnResult
from frago.server.services.pa_tmux_runner import PaTmuxRunner
from frago.server.services.ui_session_runner import UiSessionRunner


class FakePool:
    """WarmSessionPool 替身：记录 run/resume，跟踪活会话 key。"""

    def __init__(self) -> None:
        self.live: set[str] = set()
        self.runs: list[tuple[str, str]] = []  # (session_id, prompt)
        self.builds: list[str] = []  # 触发冷启动重建的 session_id
        self.native_flags: list[bool] = []  # 每轮 run 收到的 native_session_id
        self.origins: list[str | None] = []  # 每轮 run 收到的会话出身
        # session_id → 会话替身。只需带一个 adopted 标志：runner 据此分辨"接管"与
        # "冷启动"，两者都是零等待与十几秒等待的差别。
        self.sessions: dict[str, SimpleNamespace] = {}
        self.reply_text = "ok"

    def has(self, session_id: str) -> bool:
        return session_id in self.live

    def peek(self, session_id: str):
        """与 WarmSessionPool 同名同义：取常驻会话对象，无则 None。

        runner 靠它问"这一场是接管来的还是冷启动来的"，好把激活态报准。替身缺这个
        方法的话，测出来的是替身的形状，不是真 pool 的行为。
        """
        return self.sessions.get(session_id)

    def run(
        self,
        prompt,
        *,
        agent_type,
        session_id,
        cwd,
        native_session_id=False,
        timeout_s=120.0,
        resume_hook=None,
        origin=None,
    ):  # noqa: ARG002
        if session_id not in self.live:
            # 冷会话：pool 会 resume 重建。
            self.builds.append(session_id)
            self.live.add(session_id)
            self.sessions[session_id] = SimpleNamespace(adopted=False)
        self.runs.append((session_id, prompt))
        self.native_flags.append(native_session_id)
        self.origins.append(origin)
        return TurnResult(text=self.reply_text, raw_delta="", status="ok", duration_ms=1)

    def evict(self, session_id: str) -> bool:
        existed = session_id in self.live
        self.live.discard(session_id)
        self.sessions.pop(session_id, None)
        return existed

    def shutdown(self) -> None:
        self.live.clear()
        self.sessions.clear()


def test_second_send_reuses_resident_session_without_rebuild():
    pool = FakePool()
    runner = UiSessionRunner(pool=pool, cwd="/tmp")

    a1 = runner.send("sess-A", "msg-1")
    a2 = runner.send("sess-A", "msg-2")

    # 两轮都打到同一 session_id；只在首轮触发一次冷启动重建。
    assert [sid for sid, _ in pool.runs] == ["sess-A", "sess-A"]
    assert pool.builds == ["sess-A"]
    # 首轮冷启动 → activating；次轮命中常驻 → ready。
    assert a1.status == "activating"
    assert a2.status == "ready"
    assert a2.text == "ok"


def test_send_passes_native_session_id_true():
    """UI 列的是真实 claude jsonl 会话 id，必须以 native 透传给 pool，
    冷启动才会用真实 id 续上原会话、而非另起新会话写进别的 jsonl。"""
    pool = FakePool()
    runner = UiSessionRunner(pool=pool, cwd="/tmp")

    runner.send("real-claude-sid", "hi")

    assert pool.native_flags == [True]
    assert pool.origins == ["human"]


def test_cold_session_triggers_resume_rebuild():
    pool = FakePool()
    runner = UiSessionRunner(pool=pool, cwd="/tmp")

    activation = runner.send("cold-X", "hello")

    assert pool.builds == ["cold-X"]  # 冷会话经 pool resume 重建
    assert activation.status == "activating"


def test_send_raises_on_synchronous_timeout_or_error_turn_result():
    """回归（12792dfe 契约后置条件）：同步等待（timeout_s > 0）下 TurnResult.status 为 timeout 或 error 时，
    必须抛出异常，禁止包装为成功的 SessionActivation 返回 200 OK 吞掉用户草稿；
    而 timeout_s == 0.0（首轮异步起跑/后台队列）允许 timeout 状态正常返回。
    """
    import pytest

    class _StatusPool(FakePool):
        def __init__(self, status: str, text: str = "") -> None:
            super().__init__()
            self._status = status
            self.reply_text = text

        def run(self, prompt, **kwargs):
            super().run(prompt, **kwargs)
            return TurnResult(text=self.reply_text, raw_delta="", status=self._status, duration_ms=100)

    timeout_runner = UiSessionRunner(pool=_StatusPool("timeout"), cwd="/tmp")
    with pytest.raises(TimeoutError, match="等待会话响应超时"):
        timeout_runner.send("sess-timeout", "msg", timeout_s=180.0)

    # timeout_s=0.0 为 fire-and-forget 异步起跑，不抛 TimeoutError
    async_act = timeout_runner.send("sess-async", "msg", timeout_s=0.0)
    assert async_act.session_id == "sess-async"

    error_runner = UiSessionRunner(pool=_StatusPool("error", text="UNAUTHENTICATED"), cwd="/tmp")
    with pytest.raises(RuntimeError, match="UNAUTHENTICATED"):
        error_runner.send("sess-err", "msg", timeout_s=180.0)


def test_ui_runner_pool_isolated_from_pa_pool():
    ui = UiSessionRunner(max_size=10)
    pa = PaTmuxRunner()

    # 各持独立 WarmSessionPool 实例，UI 驾驶不会驱逐/串扰 PA 的常驻会话。
    assert ui._pool is not pa._pool
    assert ui._pool._max_size == 10


def test_load_config_self_heals_missing_webui_sessions(monkeypatch, tmp_path):
    from frago.init import config_manager

    cfg_path = tmp_path / "config.json"
    # 写一个不含 webui_sessions 段的旧 config.json。
    cfg_path.write_text(
        json.dumps({"schema_version": "1.0", "auth_method": "official"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(config_manager, "CONFIG_PATH", cfg_path)
    # 屏蔽 api_endpoint 迁移副作用（标志文件路径）。
    monkeypatch.setattr(config_manager, "_MIGRATION_PERFORMED_FLAG", tmp_path / ".migrated")

    config = config_manager.load_config()

    assert config.webui_sessions.max_resident == 10
    assert config.webui_sessions.idle_timeout_secs == 1800
    # 缺省自愈：补默认后回写，磁盘上现在带有 webui_sessions 段。
    persisted = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert persisted["webui_sessions"]["max_resident"] == 10
    assert persisted["webui_sessions"]["idle_timeout_secs"] == 1800


# ── 替别人投话：空闲才送、送完看记录 ────────────────────────────────────
#
# 2026-09-29：队友消息在对方 agent 干活时被打进输入框，回车被吞，字在输入框里停了
# 四十分钟，最后跟主人自己打的一句拼成一条发言交了出去。


class _AcquirePool:
    """只会 acquire 的 pool 替身：交出同一个会话替身。"""

    def __init__(self, session) -> None:
        self.session = session

    def acquire(
        self, agent_type, session_id, cwd, *, native_session_id=False, origin=None
    ):  # noqa: ARG002
        return self.session


def _fake_session(*, finished: bool, clear=True):
    import threading

    typed: list[str] = []
    cleared: list[bool] = []

    def submit(_session, text):
        typed.append(text)

    def clear_input(_session):
        cleared.append(True)
        return True

    driver = SimpleNamespace(
        agent_type="claude",
        submit=submit,
        clear_input=clear_input if clear else None,
    )
    session = SimpleNamespace(
        status="idle", driver=driver, _submit_lock=threading.Lock(), last_active_at=None
    )
    return session, typed, cleared


def _runner_for(monkeypatch, session, *, finished: bool):
    monkeypatch.setattr(
        "frago.server.services.ui_session_runner._turn_finished", lambda _s: finished
    )
    return UiSessionRunner(pool=_AcquirePool(session), cwd="/tmp")


def test_会话在忙一个字都不打(monkeypatch):
    session, typed, _ = _fake_session(finished=False)
    runner = _runner_for(monkeypatch, session, finished=False)

    got = runner.submit_when_idle("s", "队友的话", landed=lambda: True, sleep=lambda _s: None)

    assert got == "not_now"
    assert typed == [], "会话在忙时打进去的字，回车会被吞，留在输入框里等着跟别人的话拼起来"


def test_本进程正驱动着一轮也算忙(monkeypatch):
    session, typed, _ = _fake_session(finished=True)
    session.status = "busy"
    runner = _runner_for(monkeypatch, session, finished=True)

    assert runner.submit_when_idle("s", "x", landed=lambda: True) == "not_now"
    assert typed == []


def test_空闲时送进去且记录里看到了才算到(monkeypatch):
    session, typed, cleared = _fake_session(finished=True)
    runner = _runner_for(monkeypatch, session, finished=True)
    seen = iter([False, False, True])

    got = runner.submit_when_idle("s", "队友的话", landed=lambda: next(seen), sleep=lambda _s: None)

    assert got == "landed"
    assert typed == ["队友的话"]
    assert cleared == []


def test_等不到就把自己打的字清掉(monkeypatch):
    session, typed, cleared = _fake_session(finished=True)
    runner = _runner_for(monkeypatch, session, finished=True)
    now = [0.0]

    def tick(seconds):
        now[0] += seconds

    got = runner.submit_when_idle(
        "s",
        "队友的话",
        landed=lambda: False,
        confirm_s=5,
        poll_s=1,
        sleep=tick,
        clock=lambda: now[0],
    )

    assert got == "not_now"
    assert typed == ["队友的话"]
    assert cleared == [True], "留在输入框里，下一个按回车的人会把它连同自己的话一起交出去"


def test_agy的会话收尾了才算空闲(monkeypatch):
    """agy 那一档：先把手把换成真编号（认领映射），再问转录里最新一轮收没收尾。

    手把（``webui-…`` / 命令行的 ``--name``）直接拿去问转录是问不到的——真编号要等
    认领之后才写进映射。少了这一步，agy 会话永远判不出空闲、永远不回收。
    """
    from frago.server.services import ui_session_runner as usr

    monkeypatch.setattr(
        usr.agy_store, "get_binding", lambda sid: "conv-1" if sid == "webui-x" else None
    )
    monkeypatch.setattr(
        usr.agy_store, "latest_turn", lambda cid: SimpleNamespace(done=(cid == "conv-1"))
    )

    claimed = SimpleNamespace(driver=SimpleNamespace(agent_type="agy"), session_id="webui-x")
    assert usr._turn_finished(claimed) is True

    unknown = SimpleNamespace(driver=SimpleNamespace(agent_type="agy"), session_id="webui-y")
    assert usr._turn_finished(unknown) is False


def test_codex的会话收尾也要先把手把换成真编号(monkeypatch):
    """codex 那一档：与 agy 对称，取 sid 时必须先问绑定表把手把换成真编号。

    手把（``webui-…``）直接拿去问转录是问不到的，绑定表里才有真编号。
    少了这一跳，codex 会话永远判不出空闲、消息永远投不进去。
    """
    from frago.server.services import ui_session_runner as usr
    from frago.session import codex_store

    seen: list[str] = []

    class _Adapter:
        def probe_turn_completion(self, sid):
            seen.append(sid)
            return SimpleNamespace(done=True)

        def probe_harness_idle(self, sid, pane):
            return SimpleNamespace(is_terminal_idle=True, has_running_subshells=False)

    monkeypatch.setattr(
        "frago.session.adapters.kernel_adapters.get_kernel_session_adapter",
        lambda family: _Adapter(),
    )
    monkeypatch.setattr(
        codex_store, "get_binding", lambda sid: "real-codex-1" if sid == "webui-x" else None
    )

    claimed = SimpleNamespace(driver=SimpleNamespace(agent_type="codex"), session_id="webui-x")
    assert usr._turn_finished(claimed) is True
    assert seen == ["real-codex-1"], "必须把 sid 解析成真编号再问转录，而不是拿手把去问"


def test_opencode的会话收尾也要先把手把换成真编号(monkeypatch):
    """opencode 那一档：与 agy 对称，取 sid 时必须先问绑定表把手把换成真编号。"""
    from frago.server.services import ui_session_runner as usr
    from frago.session import opencode_store

    seen: list[str] = []

    class _Adapter:
        def probe_turn_completion(self, sid):
            seen.append(sid)
            return SimpleNamespace(done=True)

        def probe_harness_idle(self, sid, pane):
            return SimpleNamespace(is_terminal_idle=True, has_running_subshells=False)

    monkeypatch.setattr(
        "frago.session.adapters.kernel_adapters.get_kernel_session_adapter",
        lambda family: _Adapter(),
    )
    monkeypatch.setattr(
        opencode_store,
        "get_binding",
        lambda sid: "ses_real_opencode" if sid == "webui-y" else None,
    )

    claimed = SimpleNamespace(driver=SimpleNamespace(agent_type="opencode"), session_id="webui-y")
    assert usr._turn_finished(claimed) is True
    assert seen == ["ses_real_opencode"]


def test_绑定表里查不到时退回手把原值(monkeypatch):
    """绑定表里没有这一场时，退回原手把（不抛异常），保持与 agy 同样的「取不到就退回原值」语义。"""
    from frago.server.services import ui_session_runner as usr
    from frago.session import codex_store

    seen: list[str] = []

    class _Adapter:
        def probe_turn_completion(self, sid):
            seen.append(sid)
            return SimpleNamespace(done=True)

        def probe_harness_idle(self, sid, pane):
            return SimpleNamespace(is_terminal_idle=True, has_running_subshells=False)

    monkeypatch.setattr(
        "frago.session.adapters.kernel_adapters.get_kernel_session_adapter",
        lambda family: _Adapter(),
    )
    monkeypatch.setattr(codex_store, "get_binding", lambda sid: None)

    claimed = SimpleNamespace(driver=SimpleNamespace(agent_type="codex"), session_id="webui-z")
    assert usr._turn_finished(claimed) is True
    assert seen == ["webui-z"]


def test_ui_session_runner_injects_webui_surface_env():
    """WebUI 会话启动与续接链路必须注入 FRAGO_SURFACE=webui。"""
    runner = UiSessionRunner(cwd="/tmp")
    assert getattr(runner._pool, "_default_env", None) == {"FRAGO_SURFACE": "webui"}

    envs: list[dict[str, str] | None] = []

    class EnvAwarePool(FakePool):
        def run(
            self,
            prompt,
            *,
            agent_type,
            session_id,
            cwd,
            native_session_id=False,
            timeout_s=120.0,
            resume_hook=None,
            origin=None,
            env=None,
        ):
            envs.append(env)
            return super().run(
                prompt,
                agent_type=agent_type,
                session_id=session_id,
                cwd=cwd,
                native_session_id=native_session_id,
                timeout_s=timeout_s,
                resume_hook=resume_hook,
                origin=origin,
            )

    aware_pool = EnvAwarePool()
    aware_runner = UiSessionRunner(pool=aware_pool, cwd="/tmp")
    aware_runner.send("sid-env", "hello", agent_type="codex")
    assert envs[-1] == {"FRAGO_SURFACE": "webui"}


def test_send_and_submit_when_idle_propagate_tmux_send_error(monkeypatch):
    """回归：driver 确认未落地抛出 TmuxSendError 时，UiSessionRunner 显式向上传递（且 submit_when_idle 清空输入框残留）。"""
    import threading

    import pytest

    from frago.agent_driver.tmux_session import TmuxSendError

    class _SendErrorPool(FakePool):
        def run(self, prompt, **kwargs):
            super().run(prompt, **kwargs)
            raise TmuxSendError("codex-1", "codex 消息投喂未落地：已尝试 5 次回车", attempts=5)

    runner = UiSessionRunner(pool=_SendErrorPool(), cwd="/tmp")
    with pytest.raises(TmuxSendError, match="未落地"):
        runner.send("codex-1", "喂一句", agent_type="codex", timeout_s=180.0)

    cleared: list[bool] = []
    driver = SimpleNamespace(
        agent_type="codex",
        submit=lambda _s, _t: (_ for _ in ()).throw(
            TmuxSendError("codex-1", "codex 消息投喂未落地", attempts=5)
        ),
        clear_input=lambda _s: cleared.append(True) or True,
    )
    session = SimpleNamespace(
        status="idle", driver=driver, _submit_lock=threading.Lock(), last_active_at=None
    )
    monkeypatch.setattr(
        "frago.server.services.ui_session_runner._turn_finished", lambda _s: True
    )
    idle_runner = UiSessionRunner(pool=_AcquirePool(session), cwd="/tmp")
    with pytest.raises(TmuxSendError, match="未落地"):
        idle_runner.submit_when_idle("codex-1", "补发一句", landed=lambda: False)
    assert cleared == [True], "submit 抛 TmuxSendError 时也必须清掉输入框残留文本"


def test_timed_out_session_is_treated_as_busy_by_submit_when_idle_and_idle_age(monkeypatch):
    """Phase 2: status='timed_out' 的会话绝不被盲投新消息或被当作空闲驱逐。"""
    import threading
    from datetime import UTC, datetime

    from frago.server.services import ui_session_runner as usr

    session = SimpleNamespace(
        status="timed_out",
        driver=SimpleNamespace(agent_type="claude"),
        _submit_lock=threading.Lock(),
        last_active_at=datetime.fromtimestamp(1000.0, tz=UTC),
    )
    runner = UiSessionRunner(pool=_AcquirePool(session), cwd="/tmp")
    assert runner.submit_when_idle("s-timed-out", "别误投", landed=lambda: False) == "not_now"
    assert usr._idle_age(session, now=5000.0) is None


def test_turn_finished_releases_ontology_settled_error_only_on_ready_idle_pane(monkeypatch):
    """P0-1：选项 A 将死锁轮次收口为本体 error 后，仅当新继承会话窗格已就绪且空闲时放行。"""
    from frago.agent_driver.driver import load_driver
    from frago.server.services import ui_session_runner as usr

    claude_driver = load_driver("claude")

    class _Adapter:
        def probe_turn_completion(self, _sid):
            return SimpleNamespace(done=False, unknown=False)

        def probe_harness_idle(self, _sid, pane):
            ready = "❯ " in pane and "wedged" not in pane.lower()
            return SimpleNamespace(
                is_terminal_idle=ready,
                is_busy=not ready,
                has_running_subshells=False,
            )

    monkeypatch.setattr(
        "frago.session.adapters.kernel_adapters.get_kernel_session_adapter",
        lambda _family: _Adapter(),
    )

    # 1) 未进入本体 error 收口时：即便窗格就绪也不放行
    monkeypatch.setattr(
        "frago.server.services.workbench_queue._get_ontology_error_settled_ts",
        lambda _sid: None,
    )
    ready_session = SimpleNamespace(
        driver=claude_driver,
        session_id="sid-1",
        capture_pane=lambda: "────────────────\n❯ \n────────────────\n",
    )
    assert usr._turn_finished(ready_session) is False

    # 2) 已进入本体 error 收口，但仍停留在旧死锁窗格（无 ready_signal）：绝不放行
    monkeypatch.setattr(
        "frago.server.services.workbench_queue._get_ontology_error_settled_ts",
        lambda _sid: 1800000000.0,
    )
    wedged_session = SimpleNamespace(
        driver=claude_driver,
        session_id="sid-1",
        capture_pane=lambda: "Claude wedged mid-stream...",
    )
    assert usr._turn_finished(wedged_session) is False

    # 3) 已进入本体 error 收口且处于忙碌窗格（esc to interrupt）：绝不放行
    busy_session = SimpleNamespace(
        driver=claude_driver,
        session_id="sid-1",
        capture_pane=lambda: "❯ \nesc to interrupt",
    )
    assert usr._turn_finished(busy_session) is False

    # 4) 已进入本体 error 收口且新 --resume 会话已就绪空闲：允许放行
    assert usr._turn_finished(ready_session) is True


def test_stale_busy_and_timed_out_self_heal_when_probe_confirms_idle(monkeypatch):
    """回归（23889305）：同步 send 超时退出后（_in_flight=False）滞留的 busy/timed_out，
    经权威探针证实已停妥时自动自愈回 idle，放行队列注入与空闲计时。"""
    from datetime import UTC, datetime

    from frago.server.services import ui_session_runner as usr

    for stale_status in ("busy", "timed_out"):
        session, typed, _ = _fake_session(finished=True)
        session.status = stale_status
        session._in_flight = False
        session.session_id = f"sid-{stale_status}"
        session.last_active_at = datetime.fromtimestamp(1000.0, tz=UTC)

        runner = _runner_for(monkeypatch, session, finished=True)
        got = runner.submit_when_idle(
            session.session_id,
            "排队里的下一条任务",
            landed=lambda: True,
            sleep=lambda _s: None,
        )
        assert got == "landed"
        assert typed == ["排队里的下一条任务"]
        assert session.status == "idle"

        # _idle_age 同样能对滞留态自愈并恢复空闲计时
        session.status = stale_status
        session.last_active_at = datetime.fromtimestamp(1000.0, tz=UTC)
        age = usr._idle_age(session, now=2500.0)
        assert age == 1500.0
        assert session.status == "idle"


def test_stale_busy_and_timed_out_stay_blocked_while_still_running(monkeypatch):
    """超时退出后（_in_flight=False）若权威探针仍判定未完成，继续拦截投喂与回收且不改写状态。"""
    from datetime import UTC, datetime

    from frago.server.services import ui_session_runner as usr

    for stale_status in ("busy", "timed_out"):
        session, typed, _ = _fake_session(finished=False)
        session.status = stale_status
        session._in_flight = False
        session.session_id = f"sid-still-{stale_status}"
        session.last_active_at = datetime.fromtimestamp(1000.0, tz=UTC)

        runner = _runner_for(monkeypatch, session, finished=False)
        assert (
            runner.submit_when_idle(
                session.session_id, "别误投", landed=lambda: True, sleep=lambda _s: None
            )
            == "not_now"
        )
        assert typed == []
        assert session.status == stale_status
        assert usr._idle_age(session, now=5000.0) is None
        assert session.status == stale_status


def test_in_flight_session_is_strictly_protected_even_if_turn_finished(monkeypatch):
    """当本进程确有活跃线程正在 send() 中（_in_flight=True）时，绝不被并发投喂或空闲回收。"""
    from datetime import UTC, datetime

    from frago.server.services import ui_session_runner as usr

    session, typed, _ = _fake_session(finished=True)
    session.status = "busy"
    session._in_flight = True
    session.session_id = "sid-in-flight"
    session.last_active_at = datetime.fromtimestamp(1000.0, tz=UTC)

    runner = _runner_for(monkeypatch, session, finished=True)
    assert (
        runner.submit_when_idle("sid-in-flight", "别插话", landed=lambda: True)
        == "not_now"
    )
    assert typed == []
    assert session.status == "busy"
    assert usr._idle_age(session, now=5000.0) is None
    assert session.status == "busy"


def test_workbench_queue_is_session_busy_reconciles_stale_pooled_status_and_delivers(
    monkeypatch, tmp_path
):
    """回归（35a09fcb）：上一轮 180s 超时后热池滞留 busy/timed_out（_in_flight=False），
    但真实转录与终端已停妥时，workbench_queue.is_session_busy() 必须经权威探针自愈回 idle，
    放行队列巡检并将排队任务实际投递出去。"""
    from frago.server.services import ui_session_runner as usr
    from frago.server.services import workbench_queue as wq
    from frago.session import agy_store, record_reader
    from frago.session.unified_record import UnifiedRecord

    sid = "35a09fcb-stale-busy-test"
    qdir = tmp_path / "agy" / sid
    qdir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(wq, "queue_dir", lambda _sid: qdir)
    monkeypatch.setattr(wq, "sessions_root", lambda: tmp_path)
    monkeypatch.setattr(record_reader, "detect_family", lambda _sid: "agy")
    monkeypatch.setattr(
        agy_store,
        "latest_turn",
        lambda _sid: SimpleNamespace(done=True),
    )
    monkeypatch.setattr(
        "frago.server.services.tmux_sessions_service.find_for_session",
        lambda _sid: None,
    )
    monkeypatch.setattr(wq, "_get_ontology_error_settled_ts", lambda _sid, records=None: None)
    monkeypatch.setattr(wq, "_broadcast_queue_update", lambda _sid, _items: None)

    for stale_status in ("busy", "timed_out"):
        session, _, _ = _fake_session(finished=True)
        session.status = stale_status
        session._in_flight = False
        session.session_id = sid
        fake_pool = FakePool()
        fake_pool.sessions[sid] = session
        fake_runner = UiSessionRunner(pool=fake_pool, cwd=str(tmp_path))

        monkeypatch.setattr(usr, "get_runner", lambda _r=fake_runner: _r)
        monkeypatch.setattr(usr, "_turn_finished", lambda _s: True)

        assert wq.is_session_busy(sid) is False
        assert session.status == "idle"

    # 端到端验证：带滞留 busy 态入队后，try_auto_inject 能自愈并真正投递任务
    session, _, _ = _fake_session(finished=True)
    session.status = "busy"
    session._in_flight = False
    session.session_id = sid
    fake_pool = FakePool()
    fake_pool.sessions[sid] = session
    fake_runner = UiSessionRunner(pool=fake_pool, cwd=str(tmp_path))
    monkeypatch.setattr(usr, "get_runner", lambda: fake_runner)
    monkeypatch.setattr(usr, "_turn_finished", lambda _s: True)

    delivered: list[str] = []
    monkeypatch.setattr(wq, "_sender_override", lambda _sid, prompt, _cwd: delivered.append(prompt) or True)

    stop_rec = UnifiedRecord(
        id="ag783:say",
        session_id=sid,
        group_id="g1",
        seq=1,
        kind="agent.say",
        ts=1796450000000,
        payload={"text": "上一轮已完整答完"},
    )
    monkeypatch.setattr(record_reader, "read_records", lambda _sid, **_kw: [stop_rec])

    wq.enqueue(sid, text="排队里的下一条任务", prompt="排队里的下一条任务", cwd=str(tmp_path))
    res = wq.try_auto_inject(sid, sync=True)

    assert res["injected"] is True
    assert delivered == ["排队里的下一条任务"]
    assert session.status == "idle"
    assert wq.list_queue(sid) == []


def test_workbench_queue_is_session_busy_keeps_blocking_when_active_or_running(monkeypatch):
    """_in_flight=True、真实未完成、或无 _in_flight 标记的旧替身，队列忙闲检查必须继续拦截。"""
    from frago.server.services import ui_session_runner as usr
    from frago.server.services import workbench_queue as wq
    from frago.session import record_reader

    sid = "sid-still-busy"
    monkeypatch.setattr(record_reader, "detect_family", lambda _sid: "agy")

    # 1) _in_flight=True：即使探针返回 True 也必须判定忙
    s_inflight, _, _ = _fake_session(finished=True)
    s_inflight.status = "busy"
    s_inflight._in_flight = True
    pool1 = FakePool()
    pool1.sessions[sid] = s_inflight
    monkeypatch.setattr(usr, "get_runner", lambda: UiSessionRunner(pool=pool1, cwd="/tmp"))
    monkeypatch.setattr(usr, "_turn_finished", lambda _s: True)
    assert wq.is_session_busy(sid) is True
    assert s_inflight.status == "busy"

    # 2) _in_flight=False 但权威探针证实仍在跑：必须判定忙且不改状态
    s_running, _, _ = _fake_session(finished=False)
    s_running.status = "busy"
    s_running._in_flight = False
    pool2 = FakePool()
    pool2.sessions[sid] = s_running
    monkeypatch.setattr(usr, "get_runner", lambda: UiSessionRunner(pool=pool2, cwd="/tmp"))
    monkeypatch.setattr(usr, "_turn_finished", lambda _s: False)
    assert wq.is_session_busy(sid) is True
    assert s_running.status == "busy"

    # 3) 兼容无 _in_flight 属性的轻量替身
    s_legacy = SimpleNamespace(status="busy")
    pool3 = FakePool()
    pool3.sessions[sid] = s_legacy
    monkeypatch.setattr(usr, "get_runner", lambda: UiSessionRunner(pool=pool3, cwd="/tmp"))
    assert wq.is_session_busy(sid) is True


def test_warm_pool_evict_if_needed_reconciles_stale_busy_sessions(monkeypatch):
    """热池容量驱逐遇到超时滞留 busy/timed_out 时，经 reconcile_idle 自愈后允许淘汰，仍在跑的绝不淘汰。"""
    from frago.agent_driver.pool import WarmSessionPool
    from frago.server.services import ui_session_runner as usr

    closed: list[str] = []

    def _make_pooled(sid: str, *, status: str, in_flight: bool) -> SimpleNamespace:
        return SimpleNamespace(
            session_id=sid,
            status=status,
            _in_flight=in_flight,
            last_active_at=None,
            close=lambda: closed.append(sid),
        )

    pool = WarmSessionPool(max_size=1, reconcile_idle=usr.reconcile_pooled_session_idle)
    stale = _make_pooled("sid-stale", status="busy", in_flight=False)
    fresh = _make_pooled("sid-fresh", status="idle", in_flight=False)
    pool._sessions["sid-stale"] = stale
    pool._sessions["sid-fresh"] = fresh

    # 探针证实仍在跑 → 宁可暂时超编也不驱逐
    monkeypatch.setattr(usr, "_turn_finished", lambda _s: False)
    pool._evict_if_needed(protect="sid-fresh")
    assert "sid-stale" in pool._sessions
    assert closed == []

    # 探针证实已停妥 → 自愈回 idle 并完成 LRU 驱逐
    monkeypatch.setattr(usr, "_turn_finished", lambda _s: True)
    pool._evict_if_needed(protect="sid-fresh")
    assert "sid-stale" not in pool._sessions
    assert stale.status == "idle"
    assert closed == ["sid-stale"]



