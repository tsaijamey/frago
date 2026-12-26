"""codex driver 的单测。

重点守两件事：

1. **就绪信号绝不命中启动命令的回显**。首版占位实现的就绪式子是
   ``(?i)codex|>\\s``，tmux 敲进 shell 的那行 ``codex …`` 自己就命中了，于是提示词
   被投进 shell、永远到不了 codex，本轮无答案无报错地空等到超时。这是本 driver
   历史上最贵的一个 bug，回归测试钉在这里。
2. **写目录信任 NEVER 把用户的 config.toml 弄坏**。表已存在时再追加一个同名表头
   会让整份 TOML 非法（重复键），codex 会直接拒绝加载配置并退出——那等于用一次
   "帮你省事"把用户的 codex 彻底弄坏。
"""

import tomllib
from pathlib import Path

import pytest

from frago.agent_driver.drivers import codex as codex_driver
from frago.agent_driver.tmux_session import TmuxAgentSession, TmuxSendError

BANNER_PANE = """
╭──────────────────────────────────────────────────────╮
│ >_ OpenAI Codex (v0.147.0)                           │
│ model:     deepseek-v4-flash high   /model to change │
╰──────────────────────────────────────────────────────╯
"""
FOOTER_PANE = "  deepseek-v4-flash high · /Users/x/Repos/frago\n"
SHELL_ECHO_PANE = (
    " ~/Repos/frago  main !1 ····················· 23:14:42 ─╮\n"
    "❯ codex -c check_for_update_on_startup=false "
    "--dangerously-bypass-hook-trust --dangerously-bypass-approvals-and-sandbox\n"
)
# 20260902 本机实测：同一场 codex 会话已经有一个活着的写者时，第二次 resume 的末屏。
# 原样抄下来，一个字都没改——判据是照着真实终端写的，改一个字这条回归就不算数了。
RESUME_WRITER_LOCK_PANE = (
    "╭───────────────────────────────────────────────────────╮\n"
    "│ >_ OpenAI Codex (v0.149.0)                            │\n"
    "│                                                       │\n"
    "│ model:     loading   /model to change                 │\n"
    "│ directory: /private/tmp/claude-502/…/scratchpad/smoke │\n"
    "╰───────────────────────────────────────────────────────╯\n"
    "  Resuming session…\n"
    "\n"
    "› Error: Failed to resume session from /Users/frago/.codex/sessions/2026/09/02/"
    "rollout-2026-09-02T11-18-49-01a06020-618c-7cf3-ab26-359977260ba7.jsonl: "
    "thread/resume failed during TUI bootstrap: thread\n"
    "/resume failed: thread 01a06020-618c-7cf3-ab26-359977260ba7 already has an "
    "active writer (code -32600)\n"
    "\n"
    " /private/tm/cl/-Users-frago-Repos-f/53/scratchpad/smoke ······· 17s  11:32:33 ─╮\n"
    "❯                                                                             ─╯\n"
)
# 20261009 本机实测：同一场会话被两个入口同时打开时，codex 现在报的是人话，不再是
# 0.149 那句 ``already has an active writer``。原样抄自 pane，一个字都没改。
RESUME_OPEN_IN_ANOTHER_APP_PANE = (
    "  Worked for 1m 59s · done 2:05 PM\n"
    "\n"
    "\n"
    "  🔒  This conversation is open in another app"
    "                                        R to Retry\n"
    "      Close it there and press R to continue here.\n"
    "\n"
    "   r retry   esc/ctrl+c/q exit   ctrl+t transcript\n"
)


# ── 就绪 / 完成 / 阻断 ──────────────────────────────────────────────
@pytest.mark.parametrize("pane", [BANNER_PANE, FOOTER_PANE])
def test_ready_matches_a_live_tui(pane):
    assert codex_driver._READY.matches(pane) is True


def test_ready_never_matches_the_launch_command_echo():
    """回归：命中这一屏就等于在 TUI 起来之前投喂，本轮必定静默挂死。"""
    assert codex_driver._READY.matches(SHELL_ECHO_PANE) is False


def test_ready_never_matches_a_resume_that_failed_on_the_writer_lock():
    """回归：横幅在，不等于会话活着。

    codex 0.149 给每场会话上了单写者锁，同一场第二次 ``codex resume`` 会在 TUI
    bootstrap 阶段失败。**这一屏上启动横幅是在的**——codex 先画横幅、再回放会话、才
    失败——所以只看结构信号会当场判就绪，接着 codex 自己退出、pane 落回 shell 提示符，
    而用户那句话被打进了 shell 当命令执行，完成信号永不出现，本轮空等到超时。

    下面这一屏是 20260902 本机实测抓下来的原样，一个字都没改。
    """
    assert codex_driver._READY.matches(RESUME_WRITER_LOCK_PANE) is False


def test_ready_still_matches_a_healthy_resume():
    """守另一边：正常 resume 回放完的那一屏 MUST 仍然算就绪。

    只钉住"起不来那一屏不算就绪"，很容易顺手把判据收紧到连正常会话都起不来——那时
    每一场 codex 会话都会以启动超时收场，比原来的 bug 影响面还大。
    """
    assert codex_driver._READY.matches(BANNER_PANE) is True


def test_done_requires_the_absence_of_the_interrupt_hint():
    assert codex_driver._DONE.matches(FOOTER_PANE) is True
    assert codex_driver._DONE.matches(FOOTER_PANE + "  Esc to interrupt\n") is False


def test_needs_input_only_fires_on_explicit_failures():
    assert codex_driver._NEEDS_INPUT.matches("Error: unauthorized") is True
    assert codex_driver._NEEDS_INPUT.matches("invalid API key") is True
    # 启动横幅与普通正文里的良性字眼 MUST 不命中，否则本轮刚提交就误判返回。
    assert codex_driver._NEEDS_INPUT.matches(BANNER_PANE) is False
    assert codex_driver._NEEDS_INPUT.matches("请先 login 到网站看看") is False


# ── 目录信任写入 ────────────────────────────────────────────────────
def test_appends_the_table_when_the_directory_is_unknown():
    text = 'model = "gpt-5"\n'
    updated = codex_driver._write_trust(text, "/repo")
    parsed = tomllib.loads(updated)
    assert parsed["model"] == "gpt-5"
    assert parsed["projects"]["/repo"]["trust_level"] == "trusted"


def test_updates_in_place_when_the_table_already_exists():
    """表已存在时 MUST 就地改，追加同名表头会让整份 TOML 变成非法。"""
    text = '[projects."/repo"]\ntrust_level = "untrusted"\n'
    updated = codex_driver._write_trust(text, "/repo")
    parsed = tomllib.loads(updated)  # 非法 TOML 会在这里炸
    assert parsed["projects"]["/repo"]["trust_level"] == "trusted"


def test_inserts_the_key_when_the_table_exists_without_it():
    text = '[projects."/repo"]\nsomething_else = 1\n\n[tui]\ntheme = "dark"\n'
    updated = codex_driver._write_trust(text, "/repo")
    parsed = tomllib.loads(updated)
    assert parsed["projects"]["/repo"]["trust_level"] == "trusted"
    assert parsed["projects"]["/repo"]["something_else"] == 1
    assert parsed["tui"]["theme"] == "dark"


def test_preserves_comments_and_neighbouring_tables():
    """配置是用户手写手维护的：注释、键序、空行都得原样留着。"""
    text = (
        "# my codex config\n"
        'model = "gpt-5"\n'
        "\n"
        "[model_providers.deepseek]\n"
        '# 别动这行\n'
        'base_url = "https://api.deepseek.com/"\n'
    )
    updated = codex_driver._write_trust(text, "/repo")
    assert "# my codex config" in updated
    assert "# 别动这行" in updated
    parsed = tomllib.loads(updated)
    assert parsed["model_providers"]["deepseek"]["base_url"] == (
        "https://api.deepseek.com/"
    )
    assert parsed["projects"]["/repo"]["trust_level"] == "trusted"


def test_recognises_an_already_trusted_directory():
    text = '[projects."/repo"]\ntrust_level = "trusted"\n'
    assert codex_driver._already_trusted(text, "/repo") is True
    assert codex_driver._already_trusted(text, "/other") is False
    assert codex_driver._already_trusted("", "/repo") is False


def test_unparseable_config_is_treated_as_not_trusted():
    """解析不了就当没有：宁可多走一次写入路径，也不能当作已信任而放过那道菜单。"""
    assert codex_driver._already_trusted("{ not toml", "/repo") is False


def test_ensure_trusted_is_idempotent_and_writes_the_real_file(tmp_path, monkeypatch):
    home = tmp_path / ".codex"
    home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(home))
    (home / "config.toml").write_text('model = "gpt-5"\n', encoding="utf-8")

    codex_driver._ensure_workspace_trusted(str(tmp_path))
    first = (home / "config.toml").read_text(encoding="utf-8")
    codex_driver._ensure_workspace_trusted(str(tmp_path))
    assert (home / "config.toml").read_text(encoding="utf-8") == first

    parsed = tomllib.loads(first)
    assert parsed["projects"][str(tmp_path)]["trust_level"] == "trusted"


def test_ensure_trusted_never_raises_when_the_config_cannot_be_written(
    tmp_path, monkeypatch
):
    """信任写入尽力而为：最坏是菜单照常弹，NEVER 让它把 launch 打死。"""
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "nope"))
    monkeypatch.setattr(
        codex_driver.os, "replace", lambda *a, **k: (_ for _ in ()).throw(OSError("ro"))
    )
    codex_driver._ensure_workspace_trusted(str(tmp_path))  # 不抛即通过


# ── 启动命令 ────────────────────────────────────────────────────────
def _ctx(tmp_path, session_id="frago-1", native=False):
    return codex_driver.LaunchCtx(
        cwd=str(tmp_path), session_id=session_id, native_session_id=native
    )


def test_launch_carries_the_flags_that_disarm_the_startup_modals(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(codex_driver, "_ensure_workspace_trusted", lambda _c: None)
    monkeypatch.setattr(codex_driver.codex_store, "get_binding", lambda _s: None)
    command = codex_driver._launch(_ctx(tmp_path))
    assert command.startswith("codex ")
    assert "check_for_update_on_startup=false" in command
    assert "--dangerously-bypass-hook-trust" in command
    assert "resume" not in command


def test_launch_resumes_a_bound_session(tmp_path, monkeypatch):
    monkeypatch.setattr(codex_driver, "_ensure_workspace_trusted", lambda _c: None)
    monkeypatch.setattr(codex_driver.codex_store, "get_binding", lambda _s: "codex-9")
    monkeypatch.setattr(codex_driver.codex_store, "session_exists", lambda _s: True)
    assert codex_driver._launch(_ctx(tmp_path)).endswith("resume codex-9")


def test_launch_drops_a_binding_whose_records_are_gone(tmp_path, monkeypatch):
    """记录被删掉后还发 resume 就起不来，本轮等满超时，而绑定还在——下次再死一遍。"""
    dropped = []
    monkeypatch.setattr(codex_driver, "_ensure_workspace_trusted", lambda _c: None)
    monkeypatch.setattr(codex_driver.codex_store, "get_binding", lambda _s: "codex-9")
    monkeypatch.setattr(codex_driver.codex_store, "session_exists", lambda _s: False)
    monkeypatch.setattr(codex_driver.codex_store, "drop_binding", dropped.append)
    command = codex_driver._launch(_ctx(tmp_path))
    assert "resume" not in command
    assert dropped == ["frago-1"]


# ── 单写者锁：起不来那一屏 MUST 快速、如实收场，且绝不把话交给 shell ──────────
def test_needs_input_fires_on_the_writer_lock_screen():
    """回归：这道门是**轮询里**反复看的，就绪那道闸挡不住这个时序。

    实测时序是：横幅先画 → 就绪当场命中、``open()`` 返回 → 提示词打进去 → codex
    这时才失败退出。错误行在就绪判定那一刻还没上屏，所以必须由这道门在轮询中接住，
    否则本轮空等到超时（实测 600s）。
    """
    assert codex_driver._NEEDS_INPUT.matches(RESUME_WRITER_LOCK_PANE) is True


def test_needs_input_still_ignores_benign_text():
    """守另一边：把判据放宽之后，普通答案正文 MUST 仍然不命中。"""
    assert codex_driver._NEEDS_INPUT.matches(BANNER_PANE) is False
    assert codex_driver._NEEDS_INPUT.matches("我把这一版的会话恢复功能写完了") is False


def test_ready_never_matches_the_new_wording_of_the_writer_lock():
    """回归：codex 换掉了单写者锁的措辞，判据只认老措辞的话这一屏会被当成就绪。

    20261009 本机实测：锁屏报的是人话 ``This conversation is open in another app``
    （同一屏上还有 ``Close it there and press R to continue here``），屏上的横幅与页脚
    照旧在。认不出来就等于把用户那句话打进那个模态，本轮一路空等到超时——页面上只有
    「发不出去」，没有一个字的原因。
    """
    pane = BANNER_PANE + RESUME_OPEN_IN_ANOTHER_APP_PANE
    assert codex_driver._READY.matches(pane) is False
    assert codex_driver._NEEDS_INPUT.matches(pane) is True


def test_ready_still_matches_a_live_tui_that_merely_quotes_the_lock_line():
    """守另一边：正常会话的横幅 MUST 仍然算就绪。

    只钉住"锁屏不算就绪"很容易把判据收得连正常会话都起不来——那比原来的毛病影响面
    还大（每一场 codex 会话都以启动超时收场）。
    """
    assert codex_driver._READY.matches(BANNER_PANE) is True
    assert codex_driver._READY.matches(FOOTER_PANE) is True


# ── 认领之后窗口改名：池子重启后按真编号还找得到这个窗口 ────────────────────
_CLAIMED_SID = "01a11f42-0548-79f0-9723-9f1d69e33771"
_HANDLE_SID = "webui-7363edfb-ae6f-4183-9512-2bad3aa615a7"


def _claim_session_stub(*, rename_ok: bool = True):
    renamed: list[str] = []

    class _Session:
        session_id = _HANDLE_SID
        cwd = "/repo"
        native_session_id = False
        tmux_name = f"frago-agent-{_HANDLE_SID}"

        def rename_tmux(self, session_id: str) -> bool:
            renamed.append(session_id)
            return rename_ok

    return _Session(), renamed


def _stub_claim(monkeypatch) -> None:
    monkeypatch.setattr(codex_driver.codex_store, "get_binding", lambda _s: None)
    monkeypatch.setattr(codex_driver.codex_store, "claim_session", lambda *_a: _CLAIMED_SID)
    monkeypatch.setattr(codex_driver.codex_store, "put_binding", lambda *_a: None)
    monkeypatch.setattr(codex_driver, "_LAUNCH_ANCHORS", {_HANDLE_SID: 1})


def test_claim_renames_the_window_to_the_session_it_claimed(monkeypatch):
    """认到真编号 MUST 把窗口改认它。

    名字不改，常驻池一重启就按真编号找不到这个还活着的窗口，于是另起一个窗口去
    ``codex resume`` 同一场对话——撞上单写者锁，用户那句话被挡在门外（20261009）。
    """
    _stub_claim(monkeypatch)
    session, renamed = _claim_session_stub()

    assert codex_driver._claim_once(session) == _CLAIMED_SID
    assert renamed == [_CLAIMED_SID]


def test_claim_survives_a_window_that_cannot_be_renamed(monkeypatch):
    """改不动只是名字留在原处，NEVER 因此把认领本身也丢掉。"""
    _stub_claim(monkeypatch)
    session, _ = _claim_session_stub(rename_ok=False)

    assert codex_driver._claim_once(session) == _CLAIMED_SID


class _FakePane:
    """只答读屏、记下发过哪些键的假会话。"""

    def __init__(self, pane: str) -> None:
        self.pane = pane
        self.keys: list[tuple[str, ...]] = []
        self.texts: list[str] = []
        self.session_id = "sid"
        self.cwd = "/tmp"
        self.native_session_id = True
        self._poll_interval_s = 0

    def capture_pane(self, **_kw) -> str:
        return self.pane

    def send_text(self, text: str) -> None:
        self.texts.append(text)

    def send_keys(self, *keys: str) -> None:
        self.keys.append(keys)

    def _sleep(self, _s: float) -> None:
        return None


def test_submit_never_presses_enter_into_a_dead_tui(monkeypatch):
    """安全闸回归：TUI 已经起不来时 MUST 不按 Enter。

    按下去，用户在页面上打的那句话就落到 shell 上被**当成命令执行**——实测 pane 上
    留下过 ``zsh: command not found: 这句话不该被打进``。这次的内容无害，但页面上的
    一句话本就可能长得像命令，这是整条链路上后果最严重的一种错法。

    文本本身已经发出去了没关系：没有 Enter，它只停在 shell 的行缓冲里，不会执行。
    """
    monkeypatch.setattr(codex_driver, "_claim_once", lambda s: None)
    monkeypatch.setattr(codex_driver, "_rollout_size", lambda s: 0)

    session = _FakePane(RESUME_WRITER_LOCK_PANE)
    codex_driver._submit(session, "rm -rf 看起来像命令的一句话")

    assert session.keys == [], "TUI 已经不在了，一个 Enter 都不该发出去"


def test_submit_still_presses_enter_on_a_healthy_tui(monkeypatch):
    """守另一边：健康会话照常提交，NEVER 因为这道闸把正常的一轮拦下来。"""
    monkeypatch.setattr(codex_driver, "_claim_once", lambda s: None)
    sizes = iter([0, 1, 1, 1, 1])
    monkeypatch.setattr(codex_driver, "_rollout_size", lambda s: next(sizes, 1))

    session = _FakePane(BANNER_PANE + "\n› 干活\n")
    codex_driver._submit(session, "干活")

    assert ("Enter",) in session.keys


def test_submit_sends_the_prompt_exactly_once(monkeypatch):
    """回归：同一段提示词只投一遍，不会因为"读完一次屏没看到"再补一遍。

    从前这里打完立刻读屏，而读屏发生在 TUI 重绘之前，几乎必然读不到，于是每次投喂
    都把同一段字打两遍——2026-10-12 实测档案里每条用户发言的正文长度都是原文的两倍
    （88/208/40 对 44/104/20）。上屏与否该由 Enter 后的 rollout 变长去判，不看屏。
    """
    monkeypatch.setattr(codex_driver, "_claim_once", lambda s: None)
    sizes = iter([0, 1, 1, 1, 1])
    monkeypatch.setattr(codex_driver, "_rollout_size", lambda s: next(sizes, 1))

    # 这一屏上**没有**那句话——旧逻辑正是拿这一点当"没打进去"，于是补打第二遍。
    session = _FakePane(BANNER_PANE)
    codex_driver._submit(session, "干活")

    assert session.texts.count("干活") == 1


class _FakeTimeline(_FakePane):
    """在 ``_FakePane`` 上再记一笔先后顺序：文本、按键、停顿各自何时发生。"""

    def __init__(self, pane: str) -> None:
        super().__init__(pane)
        self.events: list[tuple[str, object]] = []

    def send_text(self, text: str) -> None:
        self.events.append(("text", text))
        super().send_text(text)

    def send_keys(self, *keys: str) -> None:
        self.events.append(("keys", keys))
        super().send_keys(*keys)

    def _sleep(self, seconds: float) -> None:
        self.events.append(("sleep", seconds))


def test_submit_settles_before_the_first_enter(monkeypatch):
    """回归：文本进框后先停一口气再按 Enter，不紧跟粘贴突发。

    codex 的输入框带粘贴判定，紧跟粘贴突发到达的 Enter 会被当成粘贴内容里的换行而
    非提交，长消息整段滞留框内。claude 侧为此留了 2 秒静置，codex 侧一直没有
    （2026-10-14 补上）。
    """
    monkeypatch.setattr(codex_driver, "_claim_once", lambda s: None)
    sizes = iter([0, 1])
    monkeypatch.setattr(codex_driver, "_rollout_size", lambda s: next(sizes, 1))

    session = _FakeTimeline(BANNER_PANE + "\n› 干活\n")
    codex_driver._submit(session, "干活")

    first_enter = session.events.index(("keys", ("Enter",)))
    assert session.events[first_enter - 1] == ("sleep", codex_driver._PASTE_SETTLE_S), (
        "第一次 Enter 之前紧挨着的必须是那一段静置"
    )


def test_submit_keeps_retrying_enter_up_to_the_cap(monkeypatch):
    """回归：一直核对不落地时，回车按到上限为止，随后立即显式抛 TmuxSendError。

    上限买到的是时间窗——够罩住"界面还在起"那一段。耗尽上限仍未见 rollout 变长时，
    绝不能静默落入完成轮询并假装已发送，必须立即抛错。
    """
    monkeypatch.setattr(codex_driver, "_claim_once", lambda s: None)
    monkeypatch.setattr(codex_driver, "_rollout_size", lambda s: 0)

    session = _FakePane(BANNER_PANE + "\n› 干活\n")
    with pytest.raises(TmuxSendError) as exc_info:
        codex_driver._submit(session, "干活")

    enters = sum(1 for key in session.keys if key == ("Enter",))
    assert enters == 1 + codex_driver._ENTER_RETRIES
    assert enters == 5, "上限 4 次重试 = 共 5 次回车（2026-10-14 定的）"
    assert exc_info.value.attempts == 5
    assert exc_info.value.session_id == "sid"


def test_submit_raises_and_skips_completion_polling_when_baseline_never_grows(monkeypatch):
    """回归（20261014-codex-feed-can-lose-a-message）：有 baseline 且确认未落地立即报错，不落入完成轮询。"""
    from frago.agent_driver.driver import load_driver

    monkeypatch.setattr(codex_driver, "_claim_once", lambda s: None)
    monkeypatch.setattr(codex_driver, "_rollout_size", lambda s: 128)
    monkeypatch.setattr(codex_driver, "_clear_input", lambda s: True)

    sent: list[list[str]] = []

    def fake_tmux(argv: list[str]) -> str:
        sent.append(argv)
        if Path(argv[0]).name == "tmux" and argv[1:2] == ["capture-pane"]:
            return BANNER_PANE + "\n› 干活\n"
        return ""

    session = TmuxAgentSession(
        "codex-unlanded",
        load_driver("codex"),
        cwd="/tmp",
        native_session_id=True,
        runner=fake_tmux,
        poll_interval_s=0.0,
        sleep=lambda _s: None,
    )

    wait_called = False

    def should_not_poll(*_args, **_kwargs):
        nonlocal wait_called
        wait_called = True
        return None

    monkeypatch.setattr(session, "_wait_for_any", should_not_poll)

    with pytest.raises(TmuxSendError) as exc_info:
        session.send("干活", timeout_s=30.0)

    assert wait_called is False, "确认投喂未落地后绝不可落入完成轮询"
    assert session.status == "idle", "投喂抛错收场后会话状态不能卡死在 busy"
    assert exc_info.value.session_id == "codex-unlanded"
    assert exc_info.value.attempts == 1 + codex_driver._ENTER_RETRIES
    assert "未落地" in str(exc_info.value)


def test_submit_cold_start_delayed_baseline_claim_does_not_false_alarm(monkeypatch):
    """回归：冷启动首次投喂初始 baseline is None（延迟认领）绝不误报 TmuxSendError。"""
    monkeypatch.setattr(codex_driver, "_claim_once", lambda s: None)
    monkeypatch.setattr(codex_driver, "_clear_input", lambda s: True)

    # 情形 1：全程未认领到 rollout（始终 None）→ 不抛错，交由完成轮询兜底认领
    monkeypatch.setattr(codex_driver, "_rollout_size", lambda s: None)
    s1 = _FakePane(BANNER_PANE + "\n› 冷启动首轮\n")
    codex_driver._submit(s1, "冷启动首轮")
    assert len(s1.keys) == 1 + codex_driver._ENTER_RETRIES

    # 情形 2：提交前 baseline is None，直到最后一轮回车轮询才认领到 rollout（此时 landed 仍为 False）→ 绝不误杀
    total_polls = (1 + codex_driver._ENTER_RETRIES) * codex_driver._SUBMIT_VERIFY_POLLS
    delayed_last = iter([None] * total_polls + [256])
    monkeypatch.setattr(codex_driver, "_rollout_size", lambda s: next(delayed_last, 256))
    s2 = _FakePane(BANNER_PANE + "\n› 冷启动首轮\n")
    codex_driver._submit(s2, "冷启动首轮")

    # 情形 3：提交前 baseline is None，首轮回车轮询认到基线 256 后 break，次轮回车确认增长到 400 → 正常落地退出
    delayed_then_grow = iter(
        [
            None,  # 提交前 baseline
            256,  # 第 1 次 Enter 轮询认到 rollout，赋值 baseline 并 break
            400,  # 第 2 次 Enter 轮询看到变长，确认落地
        ]
    )
    monkeypatch.setattr(codex_driver, "_rollout_size", lambda s: next(delayed_then_grow, 400))
    s3 = _FakePane(BANNER_PANE + "\n› 冷启动首轮\n")
    codex_driver._submit(s3, "冷启动首轮")
    assert s3.keys == [("Enter",), ("Enter",)]


def test_clear_input_confirms_an_empty_box_with_a_probe():
    """清残留：屏上只剩探针字符即认定缓冲区已空，再退格把探针删掉。"""
    session = _FakePane("› x")
    assert codex_driver._clear_input(session) is True
    assert ("C-u",) in session.keys, "先发清行键"
    assert ("BSpace",) in session.keys, "确认之后要把探针退掉"


def test_clear_input_gives_up_when_the_probe_never_shows():
    """探针没能独占输入框（清行键未生效 / TUI 没起来）时照实返回假，不假装清干净。"""
    session = _FakePane("› 上一句没发出去的话")
    assert codex_driver._clear_input(session) is False


class _FakeComposer:
    """会随按键变化的假输入框，按 codex 实测的按键语义记账。

    2026-10-14 实测：清行键只清得掉光标所在那一行，光标停在空行上时再按是空转；
    退格把空行并回上一行。上一句没提交成功留下的多段残留，正是卡在头一条语义上。
    """

    def __init__(self, text: str = "") -> None:
        self.lines = text.split("\n") if text else []
        self.keys: list[tuple[str, ...]] = []
        self.texts: list[str] = []
        self.session_id = "sid"
        self.cwd = "/tmp"
        self.native_session_id = True
        self._poll_interval_s = 0

    def capture_pane(self, **_kw) -> str:
        if not any(self.lines):
            return "› Ask Codex to do anything"
        return "\n".join([f"› {self.lines[0]}", *self.lines[1:]])

    def send_text(self, text: str) -> None:
        self.texts.append(text)
        if self.lines:
            self.lines[-1] += text
        else:
            self.lines = [text]

    def send_keys(self, *keys: str) -> None:
        self.keys.append(keys)
        for key in keys:
            if key == "C-u":
                if self.lines and self.lines[-1]:
                    self.lines[-1] = ""
            elif key == "BSpace" and self.lines:
                if self.lines[-1]:
                    self.lines[-1] = self.lines[-1][:-1]
                else:
                    self.lines.pop()

    def _sleep(self, _s: float) -> None:
        return None


def test_clear_input_clears_a_multi_paragraph_leftover():
    """回归：多段残留也要啃干净，不是只掉最后一段。

    只按清行键的老写法在三段残留上只掉一段——它一次只清得掉最后一行，连按是空转，
    剩下两段就顶着下一句话一起交了出去（2026-10-14 实测：记录里成了
    ``第一段。\\n\\n第二段。`` 紧接下一句话）。
    """
    session = _FakeComposer("第一段。\n第二段。\n第三段。")
    assert codex_driver._clear_input(session) is True
    assert not any(session.lines), "三段残留要全清掉，不能只掉最后一段"
    assert ("BSpace",) in session.keys, "清行键只够得着最后一行，得靠退格把它并回去"


def test_tui_is_gone_treats_an_unreadable_pane_as_still_alive(monkeypatch):
    """读不到屏不是"它死了"——单向判据，避免一次瞬时读屏失败拦下健康的一轮。"""

    class _Unreadable(_FakePane):
        def capture_pane(self, **_kw):
            raise RuntimeError("tmux 这一拍不答")

    assert codex_driver._tui_is_gone(_Unreadable("")) is False


def test_codex_awaiting_input_and_busy_probes():
    """验证 codex.awaiting_input 与 codex.is_terminal_busy 精准识别就绪、忙碌、锁屏与认证墙。"""
    from frago.agent_driver.driver import load_driver

    # 1. 横幅、页脚与空闲提示符就绪态
    assert codex_driver.awaiting_input(BANNER_PANE) is True
    assert codex_driver.awaiting_input(FOOTER_PANE) is True
    assert codex_driver.awaiting_input("› Ask Codex to do anything\n" + FOOTER_PANE) is True
    assert codex_driver.is_terminal_busy(BANNER_PANE) is False
    assert codex_driver.is_terminal_busy(FOOTER_PANE) is False

    # 2. esc to interrupt 与转轮忙态
    busy_pane = FOOTER_PANE + "  ⠋ Working on files…  esc to interrupt\n"
    assert codex_driver.is_terminal_busy(busy_pane) is True
    assert codex_driver.awaiting_input(busy_pane) is False

    # 3. 单写者锁错误与认证墙态
    assert codex_driver.awaiting_input(RESUME_WRITER_LOCK_PANE) is False
    assert codex_driver.awaiting_input(RESUME_OPEN_IN_ANOTHER_APP_PANE) is False
    assert codex_driver.awaiting_input("Error: invalid API key\n" + FOOTER_PANE) is False
    assert codex_driver.awaiting_input(SHELL_ECHO_PANE) is False

    # 4. 驱动注册表七切面挂载校验
    drv = load_driver("codex")
    assert drv.awaiting_input is codex_driver.awaiting_input
    assert drv.is_busy is codex_driver.is_terminal_busy
    assert drv.facets.awaiting_input_probe.capability_level == "adapted"
    assert drv.facets.busy_probe.capability_level == "adapted"
    assert drv.facets.hook_injection.inline_context_budget_tokens == 8000
    assert drv.facets.hook_injection.merges_tool_context_into_result is True
    assert drv.facets.hook_injection.patch_tool_names == ("apply_patch",)


def test_codex_completion_probe_separates_error_aborted_needs_input_and_ok(monkeypatch):
    """验证 codex._completion_probe 区分 error / turn_aborted(含部分文本) / request_user_input / empty / ok。"""
    from frago.session.codex_store import CodexTurn

    monkeypatch.setattr(codex_driver, "_bound_session_id", lambda _s: "codex-sid-1")

    def _probe_with(turn: CodexTurn, pane: str = FOOTER_PANE):
        monkeypatch.setattr(codex_driver.codex_store, "latest_turn", lambda _sid: turn)
        return codex_driver._completion_probe(_FakePane(pane))

    # 1. turn.error -> status="error"
    v_err = _probe_with(
        CodexTurn(done=True, turn_id="t1", text="", error="HTTP 500 upstream error", stop_reason="end_turn")
    )
    assert v_err is not None and v_err.done is True and v_err.status == "error"
    assert "500" in (v_err.text or "")

    # 2. request_user_input -> status="needs_input"
    v_need = _probe_with(
        CodexTurn(done=True, turn_id="t2", text="请选择方案", error=None, stop_reason="request_user_input")
    )
    assert v_need is not None and v_need.done is True and v_need.status == "needs_input"
    assert v_need.text == "请选择方案"

    # 3. turn_aborted 且前序有部分输出、turn.error 为空 -> 不得误判 ok，必须为 error
    v_abort = _probe_with(
        CodexTurn(done=True, turn_id="t3", text="正在检查文件...", error=None, stop_reason="interrupted")
    )
    assert v_abort is not None and v_abort.done is True and v_abort.status == "error"
    assert "interrupted" in (v_abort.text or "")

    # 4. 空文本且窗格为空闲 -> error；窗格命中 _NEEDS_INPUT -> needs_input
    v_empty_err = _probe_with(CodexTurn(done=True, turn_id="t4", text="", error=None, stop_reason="end_turn"))
    assert v_empty_err is not None and v_empty_err.done is True and v_empty_err.status == "error"

    v_empty_auth = _probe_with(
        CodexTurn(done=True, turn_id="t5", text="", error=None, stop_reason="end_turn"),
        pane="Error: invalid API key\n" + FOOTER_PANE,
    )
    assert v_empty_auth is not None and v_empty_auth.done is True and v_empty_auth.status == "needs_input"

    # 5. 正常 end_turn -> status="ok"
    v_ok = _probe_with(
        CodexTurn(done=True, turn_id="t6", text="任务完成", error=None, stop_reason="end_turn")
    )
    assert v_ok is not None and v_ok.done is True and v_ok.status == "ok" and v_ok.text == "任务完成"


