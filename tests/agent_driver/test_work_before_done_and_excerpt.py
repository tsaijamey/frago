"""Regression tests for #126: work_before_done gate and kernel error excerpt."""

from __future__ import annotations

import re

from frago.agent_driver.driver import AgentDriver, PaneMatcher
from frago.agent_driver.tmux_session import (
    TmuxAgentSession,
    empty_answer_note,
    kernel_error_excerpt,
)


def test_kernel_error_excerpt_strips_ansi_and_picks_last_two_error_lines() -> None:
    pane = (
        "normal prompt line\n"
        "\x1b[31mError: Eligibility check failed: upstream EOF\x1b[0m\n"
        "User message was not sent\n"
        "Request rejected due to unauthorized token\n"
        "ready >\n"
    )
    excerpt = kernel_error_excerpt(pane)
    assert "\x1b[" not in excerpt
    assert "Eligibility check failed: upstream EOF" in excerpt
    assert "Request rejected due to unauthorized token" in excerpt


def test_empty_answer_note_preserves_plain_message_without_error_lines() -> None:
    note = empty_answer_note("agy", "ready >\n")
    assert "内核末屏报错" not in note
    assert "agy 未产出任何有效文本回复" in note


def test_work_before_done_blocks_premature_done_until_grace_expires(monkeypatch) -> None:
    monkeypatch.setenv("FRAGO_TURN_NO_WORK_GRACE_S", "5")
    ticks = iter([0.0, 1.0, 2.0, 6.0, 6.1, 6.2])
    last_t = 0.0

    def fake_clock() -> float:
        nonlocal last_t
        try:
            last_t = next(ticks)
        except StopIteration:
            last_t += 1.0
        return last_t

    panes = [
        "READY\n",  # pre_snapshot
        "READY\nError: Eligibility check failed (EOF)\n",
        "READY\nError: Eligibility check failed (EOF)\n",
        "READY\nError: Eligibility check failed (EOF)\n",
        "READY\nError: Eligibility check failed (EOF)\n",
    ]
    idx = 0

    def fake_runner(argv: list[str]) -> str:
        nonlocal idx
        if argv[1:2] == ["capture-pane"]:
            val = panes[min(idx, len(panes) - 1)]
            idx += 1
            return val
        return ""

    driver = AgentDriver(
        agent_type="agy-test",
        launch_command=lambda ctx: "agy-test",
        ready_signal=PaneMatcher("ready", r"READY"),
        submit=lambda sess, text: None,
        done_signal=PaneMatcher("done", r"READY"),
        extract=lambda delta: "",
        completion_probe=lambda sess: None,
        work_before_done=True,
        is_busy=lambda pane: "BUSY" in pane,
    )
    sess = TmuxAgentSession(
        "s1",
        driver,
        cwd="/tmp",
        runner=fake_runner,
        sleep=lambda _: None,
        clock=fake_clock,
    )
    sess.status = "ready"
    res = sess.send("hello", timeout_s=30.0)
    assert res.status == "error"
    assert "Eligibility check failed (EOF)" in res.text
    assert res.duration_ms >= 5000
