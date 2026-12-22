"""Phase 3: tmux completion-probe integration + claude transcript probe.

Verifies the pluggable authoritative completion strategy:
  - a driver with completion_probe lets the JSONL verdict drive done + text,
  - marker advancement past a pre-submit baseline prevents a resident session
    from mistaking the previous turn's end_turn for the current turn,
  - probe returning None falls back per-frame to the pane done_signal,
  - drivers without a probe (opencode/codex) are unchanged,
  - the claude driver probe locates and reads a real transcript file.
"""

from __future__ import annotations

import json
import uuid

from frago.agent_driver.driver import AgentDriver, CompletionVerdict, PaneMatcher
from frago.agent_driver.tmux_session import TmuxAgentSession


class FakeTmux:
    """Scripted tmux stand-in: capture-pane returns queued panes (last sticks)."""

    def __init__(self, panes: list[str]) -> None:
        self._panes = list(panes)
        self.commands: list[list[str]] = []

    def __call__(self, argv: list[str]) -> str:
        self.commands.append(argv)
        if argv[1:2] == ["capture-pane"]:
            return self._panes.pop(0) if len(self._panes) > 1 else self._panes[0]
        return ""


def _no_sleep(_: float) -> None:
    return None


def _driver(*, probe=None, done_pattern=r"DONE", read_answer=None) -> AgentDriver:
    return AgentDriver(
        agent_type="fake",
        launch_command=lambda _ctx: "fake",
        ready_signal=PaneMatcher(name="ready", pattern=r"READY"),
        submit=lambda _session, _prompt: None,
        done_signal=PaneMatcher(name="done", pattern=done_pattern),
        extract=lambda delta: delta.strip(),
        read_answer=read_answer,
        completion_probe=probe,
    )


def _session(driver: AgentDriver, panes: list[str]) -> TmuxAgentSession:
    return TmuxAgentSession(
        session_id="s1",
        driver=driver,
        cwd="/tmp/x",
        runner=FakeTmux(panes),
        poll_interval_s=0.0,
        sleep=_no_sleep,
    )


# ── probe drives done + text ───────────────────────────────────────────────


def test_probe_verdict_supplies_done_and_text():
    # pane never shows DONE; only the probe says done -> authoritative. Pre-submit
    # baseline has no completed turn (None); the new turn's marker then advances.
    seq = [None, CompletionVerdict(done=True, text="AUTHORITATIVE ANSWER", marker="m1")]
    calls = {"i": 0}

    def probe(_s):
        v = seq[min(calls["i"], len(seq) - 1)]
        calls["i"] += 1
        return v

    sess = _session(_driver(probe=probe), panes=["busy pane no done"])
    res = sess.send("hi", timeout_s=1.0)
    assert res.status == "ok"
    assert res.text == "AUTHORITATIVE ANSWER"


def test_probe_marker_must_advance_past_baseline():
    # Resident multi-turn: tail already done at submit (baseline marker == m0).
    # The probe keeps returning the *same* stale verdict -> never counts as this
    # turn's completion, so the run times out rather than采上一轮.
    stale = CompletionVerdict(done=True, text="OLD TURN", marker="m0")
    sess = _session(_driver(probe=lambda _s: stale), panes=["pane"])
    res = sess.send("hi", timeout_s=0.05)
    assert res.status == "timeout"
    assert res.text != "OLD TURN"


def test_probe_fires_when_new_marker_appears():
    # First poll returns the stale (baseline) verdict; subsequent polls return a
    # new-turn verdict whose marker advanced -> done with the new text.
    seq = [
        CompletionVerdict(done=True, text="OLD", marker="m0"),  # baseline (pre-submit)
        CompletionVerdict(done=True, text="OLD", marker="m0"),  # still old turn
        CompletionVerdict(done=True, text="NEW ANSWER", marker="m1"),  # new turn done
    ]
    calls = {"i": 0}

    def probe(_s):
        i = min(calls["i"], len(seq) - 1)
        calls["i"] += 1
        return seq[i]

    sess = _session(_driver(probe=probe), panes=["pane"])
    res = sess.send("hi", timeout_s=1.0)
    assert res.status == "ok"
    assert res.text == "NEW ANSWER"


# ── graceful fallback to pane ──────────────────────────────────────────────


def test_probe_none_falls_back_to_pane_done_signal():
    # Probe unavailable (returns None) -> pane DONE drives completion, and the
    # normal read_answer/delta path supplies the text.
    sess = _session(
        _driver(probe=lambda _s: None, read_answer=lambda _pane, _prompt: "FROM PANE"),
        panes=["... DONE ..."],
    )
    res = sess.send("hi", timeout_s=1.0)
    assert res.status == "ok"
    assert res.text == "FROM PANE"


def test_probe_raising_falls_back_to_pane():
    def boom(_s):
        raise RuntimeError("transcript unreadable")

    sess = _session(
        _driver(probe=boom, read_answer=lambda _pane, _prompt: "PANE TEXT"),
        panes=["DONE here"],
    )
    res = sess.send("hi", timeout_s=1.0)
    assert res.status == "ok"
    assert res.text == "PANE TEXT"


def test_no_probe_driver_unchanged():
    # opencode/codex shape: no completion_probe -> pure pane + delta path.
    sess = _session(_driver(probe=None), panes=["READY", "answer text\nDONE"])
    res = sess.send("hi", timeout_s=1.0)
    assert res.status == "ok"


# ── claude driver probe (real transcript file) ─────────────────────────────


def _assistant(stop_reason, text, *, uuid_="u1"):
    return {
        "type": "assistant",
        "uuid": uuid_,
        "requestId": "req1",
        "sessionId": "sess",
        "isSidechain": False,
        "message": {
            "role": "assistant",
            "stop_reason": stop_reason,
            "content": [{"type": "text", "text": text}],
        },
    }


def test_claude_probe_reads_transcript(tmp_path, monkeypatch):
    from frago.agent_driver.drivers import claude as claude_driver
    from frago.session import transcript_completion as tc

    monkeypatch.setattr(tc, "CLAUDE_PROJECTS_DIR", tmp_path)

    cwd = "/Users/frago/Repos/frago"
    sid = claude_driver.claude_session_uuid("frago-sess-1")
    # transcript lives at <projects_root>/<encode(cwd)>/<sid>.jsonl
    from frago.session.monitor import encode_project_path

    proj = tmp_path / encode_project_path(cwd)
    proj.mkdir(parents=True)
    (proj / f"{sid}.jsonl").write_text(
        json.dumps(_assistant("end_turn", "claude final answer")), encoding="utf-8"
    )

    session = TmuxAgentSession(
        session_id="frago-sess-1",
        driver=load_claude_driver(),
        cwd=cwd,
        runner=FakeTmux(["pane"]),
        sleep=_no_sleep,
    )
    verdict = claude_driver._completion_probe(session)
    assert verdict is not None
    assert verdict.done is True
    assert verdict.text == "claude final answer"
    assert verdict.marker == "u1"


def test_claude_probe_missing_file_returns_none(tmp_path, monkeypatch):
    from frago.agent_driver.drivers import claude as claude_driver
    from frago.session import transcript_completion as tc

    monkeypatch.setattr(tc, "CLAUDE_PROJECTS_DIR", tmp_path)
    session = TmuxAgentSession(
        session_id="no-such-session",
        driver=load_claude_driver(),
        cwd="/Users/frago/Repos/frago",
        runner=FakeTmux(["pane"]),
        sleep=_no_sleep,
    )
    assert claude_driver._completion_probe(session) is None


def test_claude_launch_injects_session_id(tmp_path, monkeypatch):
    from frago.agent_driver.driver import LaunchCtx
    from frago.agent_driver.drivers import claude as claude_driver

    # _launch 起会话前会把 cwd 写进 claude 的信任登记；把配置目录指到 tmp，
    # 免得单测污染开发者真实的 ~/.claude.json。
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))

    cmd = claude_driver._launch(LaunchCtx(cwd="/tmp", session_id="abc"))
    sid = claude_driver.claude_session_uuid("abc")
    assert "--dangerously-skip-permissions" in cmd
    assert f"--session-id {sid}" in cmd
    # deterministic + valid uuid
    uuid.UUID(sid)


def _project_key(cwd: str) -> str:
    """产品侧的 projects 登记键：解析软链后的真实路径，Windows 上用正斜杠形态。"""
    import os

    key = os.path.realpath(cwd)
    return key.replace(os.sep, "/") if os.sep == "\\" else key


def _read_trust(config_dir, cwd) -> object:
    import json

    data = json.loads((config_dir / ".claude.json").read_text(encoding="utf-8"))
    return data["projects"][_project_key(cwd)]["hasTrustDialogAccepted"]


def test_launch_pretrusts_cwd(tmp_path, monkeypatch):
    """起会话前，cwd 被写进 claude 的 per-project 信任登记（免弹信任菜单）。"""
    from frago.agent_driver.driver import LaunchCtx
    from frago.agent_driver.drivers import claude as claude_driver

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    claude_driver._launch(LaunchCtx(cwd="/work/project", session_id="s1"))
    assert _read_trust(tmp_path, "/work/project") is True


def test_ensure_trusted_preserves_existing_config(tmp_path, monkeypatch):
    """写信任只补 projects 一枝，claude 已有的其他配置与其他项目原样保留。"""
    import json

    from frago.agent_driver.drivers import claude as claude_driver

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    cfg = tmp_path / ".claude.json"
    cfg.write_text(
        json.dumps(
            {
                "userID": "keep-me",
                "projects": {"/other": {"hasTrustDialogAccepted": True, "note": "x"}},
            }
        ),
        encoding="utf-8",
    )

    claude_driver._ensure_workspace_trusted("/new/dir")

    data = json.loads(cfg.read_text(encoding="utf-8"))
    assert data["userID"] == "keep-me"                       # 顶层其他键不丢
    assert data["projects"]["/other"] == {"hasTrustDialogAccepted": True, "note": "x"}
    assert data["projects"][_project_key("/new/dir")]["hasTrustDialogAccepted"] is True


def test_ensure_trusted_idempotent_skips_write(tmp_path, monkeypatch):
    """已信任的目录不再重写文件——不与运行中的 claude 抢盘。"""
    import json

    from frago.agent_driver.drivers import claude as claude_driver

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    cfg = tmp_path / ".claude.json"
    cfg.write_text(
        json.dumps({"projects": {_project_key("/abs/x"): {"hasTrustDialogAccepted": True}}}),
        encoding="utf-8",
    )
    before = cfg.stat().st_mtime_ns
    claude_driver._ensure_workspace_trusted("/abs/x")
    assert cfg.stat().st_mtime_ns == before                  # 没写


def test_ensure_trusted_tolerates_corrupt_config(tmp_path, monkeypatch):
    """配置文件损坏时不炸：从空表重建，仍把信任写进去。"""
    import json

    from frago.agent_driver.drivers import claude as claude_driver

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    cfg = tmp_path / ".claude.json"
    cfg.write_text("{not json", encoding="utf-8")

    claude_driver._ensure_workspace_trusted("/abs/y")

    data = json.loads(cfg.read_text(encoding="utf-8"))
    assert data["projects"][_project_key("/abs/y")]["hasTrustDialogAccepted"] is True


def test_ensure_trusted_never_raises(tmp_path, monkeypatch):
    """写不动配置时是尽力而为——只告警、不抛异常，NEVER 把 launch 打死。"""
    from frago.agent_driver.drivers import claude as claude_driver

    # 配置目录指向一个"已被文件占位"的路径，parent.mkdir 会失败。
    blocker = tmp_path / "blocker"
    blocker.write_text("i am a file, not a dir", encoding="utf-8")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(blocker / "nested"))

    # 不抛即通过。
    claude_driver._ensure_workspace_trusted("/abs/z")


def load_claude_driver() -> AgentDriver:
    from frago.agent_driver.drivers.claude import CLAUDE_DRIVER

    return CLAUDE_DRIVER


def test_ensure_trusted_keys_by_forward_slash_on_windows(tmp_path, monkeypatch):
    """Windows 上登记键用正斜杠——与 claude 手点 "Yes" 落的键一致。

    claude（2.1.263 起）在 Windows 上以 ``C:/Users/...`` 形态登记 projects 键，
    反斜杠键永远对不上、预写等于没写，新目录照样卡信任菜单。Linux/macOS 的
    abspath 天然正斜杠，不受影响。

    要断言的是 Windows 的路径语义，所以把被测模块看到的 ``os`` 换成 Windows 那一套
    （``sep`` 是反斜杠、``path`` 是 ntpath）。原来这个用例在非 Windows 上走另一条
    分支算 expected，算出来的还带着反斜杠，紧接着又断言"不许有反斜杠"，自己跟自己
    打架——只能在真 Windows 上过，任何 Linux CI 上必红。
    """
    import json
    import ntpath
    import os
    import types

    from frago.agent_driver.drivers import claude as claude_driver

    monkeypatch.setattr(
        claude_driver,
        "os",
        types.SimpleNamespace(
            sep="\\",
            path=ntpath,
            environ=os.environ,
            getpid=os.getpid,
            replace=os.replace,
        ),
    )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    claude_driver._ensure_workspace_trusted(r"C:\work\project")
    data = json.loads((tmp_path / ".claude.json").read_text(encoding="utf-8"))
    assert data["projects"]["C:/work/project"]["hasTrustDialogAccepted"] is True
    assert not any("\\" in key for key in data["projects"])


def test_ensure_trusted_resolves_symlink_to_realpath(tmp_path, monkeypatch):
    """经软链传入 cwd 时，projects 键 MUST 解析到真实路径（macOS /var、/tmp 同源）。"""
    import json
    import os

    from frago.agent_driver.drivers import claude as claude_driver

    real_ws = tmp_path / "real-workspace"
    real_ws.mkdir()
    link_ws = tmp_path / "symlink-workspace"
    link_ws.symlink_to(real_ws)

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    claude_driver._ensure_workspace_trusted(str(link_ws))

    cfg = tmp_path / ".claude.json"
    data = json.loads(cfg.read_text(encoding="utf-8"))
    expected_key = os.path.realpath(real_ws)
    if os.sep == "\\":
        expected_key = expected_key.replace(os.sep, "/")
    assert data["projects"][expected_key]["hasTrustDialogAccepted"] is True
    assert str(link_ws) not in data["projects"]

    # 幂等：再次经同一软链调用不再重写入文件
    before = cfg.stat().st_mtime_ns
    claude_driver._ensure_workspace_trusted(str(link_ws))
    assert cfg.stat().st_mtime_ns == before


def test_ensure_dangerous_mode_prompt_skipped_adds_only_that_key(tmp_path, monkeypatch):
    """预写「别问危险模式」只补那一个键，用户已有的设置一个字节都不动。

    frago 起 claude 一律带 --dangerously-skip-permissions，而没确认过危险模式的机器
    会先弹一屏要人按键的警告菜单，就绪信号永不出现、会话干等到超时（2026-09-29 原生
    Windows 实测）。这道确认由设置里的 skipDangerousModePermissionPrompt 决定。
    """
    import json

    from frago.agent_driver.drivers import claude as claude_driver

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    settings = tmp_path / "settings.json"
    settings.write_text(
        json.dumps({"model": "opus", "hooks": {"Stop": ["keep me"]}}), encoding="utf-8"
    )
    claude_driver._ensure_dangerous_mode_prompt_skipped()
    data = json.loads(settings.read_text(encoding="utf-8"))
    assert data["skipDangerousModePermissionPrompt"] is True
    assert data["model"] == "opus"
    assert data["hooks"] == {"Stop": ["keep me"]}


def test_ensure_dangerous_mode_prompt_skipped_creates_the_file_when_absent(
    tmp_path, monkeypatch
):
    """设置文件还不存在（全新机器）时建一份，里面只有这一个键。"""
    import json

    from frago.agent_driver.drivers import claude as claude_driver

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "fresh"))
    claude_driver._ensure_dangerous_mode_prompt_skipped()
    data = json.loads((tmp_path / "fresh" / "settings.json").read_text(encoding="utf-8"))
    assert data == {"skipDangerousModePermissionPrompt": True}


def test_ensure_dangerous_mode_prompt_skipped_never_replaces_unreadable_settings(
    tmp_path, monkeypatch
):
    """设置文件读不动时宁可让菜单照弹，NEVER 拿一份空表顶替用户的 hooks 与模型。"""
    from frago.agent_driver.drivers import claude as claude_driver

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    settings = tmp_path / "settings.json"
    settings.write_text("{ this is not json", encoding="utf-8")
    claude_driver._ensure_dangerous_mode_prompt_skipped()
    assert settings.read_text(encoding="utf-8") == "{ this is not json"


def test_ensure_custom_api_key_approved_reads_key_from_settings(tmp_path, monkeypatch):
    """主角色那条路把 key 写进 claude 的设置，会话环境里看不到——必须从这里认出来。

    起会话前把 key 的末尾 20 位补进 ``customApiKeyResponses.approved``，claude 才不弹
    那屏要人按键的「Detected a custom API key」确认框；无人会话没人能按，会话会干等到
    超时（2026-10-14 WebUI 新建会话实测）。只补这一枝，用户已有的配置一个字节都不动。
    """
    import json

    from frago.agent_driver.drivers import claude as claude_driver

    key = "sk-ant-api03-abcdefghijklmnop-tail1234"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    (tmp_path / "settings.json").write_text(
        json.dumps({"env": {"ANTHROPIC_API_KEY": key}}), encoding="utf-8"
    )
    cfg = tmp_path / ".claude.json"
    cfg.write_text(json.dumps({"userID": "keep-me"}), encoding="utf-8")

    claude_driver._ensure_custom_api_key_approved({})

    data = json.loads(cfg.read_text(encoding="utf-8"))
    assert data["userID"] == "keep-me"  # 顶层其他键不丢
    assert data["customApiKeyResponses"]["approved"] == [key[-20:]]


def test_ensure_custom_api_key_approved_reads_key_from_session_env(tmp_path, monkeypatch):
    """``--use-profile`` 那条路经 tmux -e 把 key 注进会话环境，从 env 里认。"""
    import json

    from frago.agent_driver.drivers import claude as claude_driver

    key = "sk-or-v1-0000000000000000000000beef"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))

    claude_driver._ensure_custom_api_key_approved({"ANTHROPIC_AUTH_TOKEN": key})

    data = json.loads((tmp_path / ".claude.json").read_text(encoding="utf-8"))
    assert data["customApiKeyResponses"]["approved"] == [key[-20:]]


def test_ensure_custom_api_key_approved_moves_key_out_of_rejected(tmp_path, monkeypatch):
    """曾被随手按回车记成「拒绝」的 key 要挪出来，否则每次启动直接报未登录。"""
    import json

    from frago.agent_driver.drivers import claude as claude_driver

    key = "local-proxy-000000000000000000"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    cfg = tmp_path / ".claude.json"
    cfg.write_text(
        json.dumps(
            {
                "customApiKeyResponses": {
                    "approved": ["keep-this-one-00000"],
                    "rejected": [key[-20:], "someone-elses-key-000"],
                }
            }
        ),
        encoding="utf-8",
    )

    claude_driver._ensure_custom_api_key_approved({"ANTHROPIC_API_KEY": key})

    responses = json.loads(cfg.read_text(encoding="utf-8"))["customApiKeyResponses"]
    assert responses["approved"] == ["keep-this-one-00000", key[-20:]]
    assert responses["rejected"] == ["someone-elses-key-000"]


def test_ensure_custom_api_key_approved_noop_without_custom_key(tmp_path, monkeypatch):
    """订阅登录走的是另一套，这只框根本不出现——没自定义密钥时一个字节都不写。"""
    from frago.agent_driver.drivers import claude as claude_driver

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    (tmp_path / "settings.json").write_text('{"env": {}}', encoding="utf-8")

    claude_driver._ensure_custom_api_key_approved({"ANTHROPIC_API_KEY": ""})

    assert not (tmp_path / ".claude.json").exists()


def test_ensure_custom_api_key_approved_idempotent_skips_write(tmp_path, monkeypatch):
    """已同意过的 key 不再重写文件——不与运行中的 claude 抢盘。"""
    import json

    from frago.agent_driver.drivers import claude as claude_driver

    key = "already-approved-key-0000000"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    cfg = tmp_path / ".claude.json"
    cfg.write_text(
        json.dumps({"customApiKeyResponses": {"approved": [key[-20:]]}}), encoding="utf-8"
    )
    before = cfg.stat().st_mtime_ns

    claude_driver._ensure_custom_api_key_approved({"ANTHROPIC_API_KEY": key})

    assert cfg.stat().st_mtime_ns == before  # 没写


def test_ensure_custom_api_key_approved_never_replaces_unreadable_config(tmp_path, monkeypatch):
    """配置读不动时宁可让确认框照弹，NEVER 拿一份空表顶替用户的项目信任与引导状态。"""
    from frago.agent_driver.drivers import claude as claude_driver

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    cfg = tmp_path / ".claude.json"
    cfg.write_text("{ this is not json", encoding="utf-8")

    claude_driver._ensure_custom_api_key_approved({"ANTHROPIC_API_KEY": "sk-x-0000000000000000000"})

    assert cfg.read_text(encoding="utf-8") == "{ this is not json"


def test_ensure_custom_api_key_approved_never_raises(tmp_path, monkeypatch):
    """写不动配置时是尽力而为——只告警、不抛异常，NEVER 把 launch 打死。"""
    from frago.agent_driver.drivers import claude as claude_driver

    blocker = tmp_path / "blocker"
    blocker.write_text("i am a file, not a dir", encoding="utf-8")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(blocker / "nested"))

    # 不抛即通过。
    claude_driver._ensure_custom_api_key_approved({"ANTHROPIC_API_KEY": "sk-y-0000000000000000000"})


def test_launch_wires_the_custom_api_key_pre_write(tmp_path, monkeypatch):
    """起会话这条路 MUST 真的调用预写器，且把这一场将带的环境原样交给它。

    预写器自己写对了还不够：接线断了照样弹框，而症状与没写一模一样。
    """
    from frago.agent_driver.driver import LaunchCtx, load_driver
    from frago.agent_driver.drivers import claude as claude_driver

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    seen: list[dict] = []
    monkeypatch.setattr(
        claude_driver, "_ensure_custom_api_key_approved", lambda env: seen.append(dict(env))
    )

    load_claude_driver().launch_command(
        LaunchCtx(cwd=str(tmp_path), session_id="s1", env={"ANTHROPIC_API_KEY": "sk-x"})
    )

    assert seen == [{"ANTHROPIC_API_KEY": "sk-x"}]


# ── error / needs_input / marker-fallback probe tests ──────────────────────


def test_claude_probe_marks_api_error_as_error_status(tmp_path, monkeypatch):
    from frago.agent_driver.drivers import claude as claude_driver
    from frago.session import transcript_completion as tc
    from frago.session.monitor import encode_project_path

    monkeypatch.setattr(tc, "CLAUDE_PROJECTS_DIR", tmp_path)
    cwd = "/Users/frago/Repos/frago"
    sid = claude_driver.claude_session_uuid("claude-err-1")
    proj = tmp_path / encode_project_path(cwd)
    proj.mkdir(parents=True)
    (proj / f"{sid}.jsonl").write_text(
        json.dumps(
            {
                "type": "assistant",
                "isApiErrorMessage": True,
                "apiErrorStatus": 500,
                "uuid": "u-err-500",
                "requestId": "req-500",
                "message": {
                    "role": "assistant",
                    "stop_reason": "end_turn",
                    "content": [{"type": "text", "text": "API Error: 500 Internal Server Error"}],
                },
            }
        ),
        encoding="utf-8",
    )

    session = TmuxAgentSession(
        session_id="claude-err-1",
        driver=load_claude_driver(),
        cwd=cwd,
        runner=FakeTmux(["pane"]),
        sleep=_no_sleep,
    )
    verdict = claude_driver._completion_probe(session)
    assert verdict is not None
    assert verdict.done is True
    assert verdict.status == "error"
    assert verdict.marker == "u-err-500"
    assert "500" in (verdict.text or "")


def test_claude_probe_empty_answer_separates_needs_input_and_error(tmp_path, monkeypatch):
    from frago.agent_driver.drivers import claude as claude_driver
    from frago.session import transcript_completion as tc
    from frago.session.monitor import encode_project_path

    monkeypatch.setattr(tc, "CLAUDE_PROJECTS_DIR", tmp_path)
    cwd = "/Users/frago/Repos/frago"
    sid = claude_driver.claude_session_uuid("claude-empty-1")
    proj = tmp_path / encode_project_path(cwd)
    proj.mkdir(parents=True)
    (proj / f"{sid}.jsonl").write_text(
        json.dumps(
            {
                "type": "assistant",
                "uuid": "u-empty",
                "requestId": "req-empty",
                "message": {"role": "assistant", "stop_reason": "end_turn", "content": []},
            }
        ),
        encoding="utf-8",
    )

    err_sess = TmuxAgentSession(
        session_id="claude-empty-1",
        driver=load_claude_driver(),
        cwd=cwd,
        runner=FakeTmux(["❯ \n"]),
        sleep=_no_sleep,
    )
    v_err = claude_driver._completion_probe(err_sess)
    assert v_err is not None
    assert v_err.done is True
    assert v_err.status == "error"

    auth_sess = TmuxAgentSession(
        session_id="claude-empty-1",
        driver=load_claude_driver(),
        cwd=cwd,
        runner=FakeTmux(["Invalid API key · Fix external API key"]),
        sleep=_no_sleep,
    )
    v_auth = claude_driver._completion_probe(auth_sess)
    assert v_auth is not None
    assert v_auth.done is True
    assert v_auth.status == "needs_input"


def test_claude_probe_cold_start_error_without_uuid_or_request_id_does_not_timeout(
    tmp_path, monkeypatch
):
    from frago.agent_driver.drivers import claude as claude_driver
    from frago.session import transcript_completion as tc
    from frago.session.monitor import encode_project_path

    monkeypatch.setattr(tc, "CLAUDE_PROJECTS_DIR", tmp_path)
    cwd = "/Users/frago/Repos/frago"
    sid = claude_driver.claude_session_uuid("claude-nomarker")
    proj = tmp_path / encode_project_path(cwd)
    proj.mkdir(parents=True)
    jsonl_path = proj / f"{sid}.jsonl"

    drv = load_claude_driver()
    # 绕过真实 tmux submit，只验证 cold-start 时探针合成的非空 marker 能推动 TmuxAgentSession.send 返回 error
    no_submit_drv = AgentDriver(
        agent_type="claude",
        launch_command=drv.launch_command,
        ready_signal=drv.ready_signal,
        submit=lambda _s, _p: None,
        done_signal=drv.done_signal,
        extract=drv.extract,
        completion_probe=drv.completion_probe,
        needs_input_signal=drv.needs_input_signal,
    )

    captures = {"n": 0}

    def _write_err_on_capture(argv):
        if argv[1:2] == ["capture-pane"]:
            captures["n"] += 1
            # 第 1 次为 submit 前取 baseline，第 2 次开始才落盘异常记录，模拟提交后上游报错
            if captures["n"] >= 2 and not jsonl_path.exists():
                jsonl_path.write_text(
                    json.dumps(
                        {
                            "type": "assistant",
                            "isApiErrorMessage": True,
                            "message": {
                                "role": "assistant",
                                "stop_reason": "end_turn",
                                "content": [{"type": "text", "text": "API Error: 429 rate_limit"}],
                            },
                        }
                    ),
                    encoding="utf-8",
                )
        return "busy pane"

    class _FakeRunner(FakeTmux):
        def __call__(self, argv):
            return _write_err_on_capture(argv)

    sess = TmuxAgentSession(
        session_id="claude-nomarker",
        driver=no_submit_drv,
        cwd=cwd,
        runner=_FakeRunner(["busy pane"]),
        poll_interval_s=0.0,
        sleep=_no_sleep,
    )
    res = sess.send("hi", timeout_s=0.2)
    assert res.status == "error"
    assert "429" in res.text


def test_claude_probe_uses_request_id_marker_when_uuid_absent(tmp_path, monkeypatch):
    from frago.agent_driver.drivers import claude as claude_driver
    from frago.session import transcript_completion as tc
    from frago.session.monitor import encode_project_path

    monkeypatch.setattr(tc, "CLAUDE_PROJECTS_DIR", tmp_path)
    cwd = "/Users/frago/Repos/frago"
    sid = claude_driver.claude_session_uuid("claude-reqid-only")
    proj = tmp_path / encode_project_path(cwd)
    proj.mkdir(parents=True)
    (proj / f"{sid}.jsonl").write_text(
        json.dumps(
            {
                "type": "assistant",
                "requestId": "req-only-1",
                "message": {
                    "role": "assistant",
                    "stop_reason": "end_turn",
                    "content": [{"type": "text", "text": "ok answer"}],
                },
            }
        ),
        encoding="utf-8",
    )
    session = TmuxAgentSession(
        session_id="claude-reqid-only",
        driver=load_claude_driver(),
        cwd=cwd,
        runner=FakeTmux(["pane"]),
        sleep=_no_sleep,
    )
    verdict = claude_driver._completion_probe(session)
    assert verdict is not None
    assert verdict.done is True
    assert verdict.status == "ok"
    assert verdict.marker == "req-only-1"

