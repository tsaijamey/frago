"""Unit tests for PM-RELEASE-20261204-P0P1-RELIABILITY-1 [P0-2]:
Explicit three-state separation for agy turns:
1. Mid-thinking canceled (PLANNER_RESPONSE status=CANCELED/INTERRUPTED/HALTED) -> error (never needs_input)
2. Clean completion (PLANNER_RESPONSE status=DONE with reply, no unanswered card) -> completed / ok
3. Genuine needs_input (running turn with permission/auth gate and no terminal CANCELED/DONE) -> needs_input
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from frago.agent_driver.drivers import agy as agy_driver
from frago.session import agy_store


def _write_transcript(tmp_path: Path, conv_id: str, records: list[dict[str, Any]]) -> Path:
    path = tmp_path / "brain" / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps(rec, ensure_ascii=False) for rec in records) + "\n",
        encoding="utf-8",
    )
    return path


class _FakeSession:
    def __init__(self, conv_id: str, pane: str = "", live: bool = True) -> None:
        self.session_id = conv_id
        self._pane = pane
        self._live = live

    def capture_pane(self) -> str:
        return self._pane

    def has_live_agent(self) -> bool:
        return self._live


class TestP02AgyCancelTristate:
    def test_mid_thinking_canceled_samples_3eeb3d77_and_7633d1f7_return_canceled_error(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(tmp_path))

        # Desensitized fixture mirroring 3eeb3d77 (tool DONE -> PLANNER_RESPONSE CANCELED thinking-only)
        _write_transcript(
            tmp_path,
            "fixture-3eeb3d77",
            [
                {"step_index": 0, "type": "USER_INPUT", "content": "请检查轮询逻辑"},
                {"step_index": 32, "source": "MODEL", "type": "GENERIC", "status": "DONE", "content": "Command exited with code 0"},
                {
                    "step_index": 33,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "status": "CANCELED",
                    "thinking": "Trace analysis reveals...",
                },
            ],
        )

        # Desensitized fixture mirroring 7633d1f7 (bg task started + DONE -> PLANNER_RESPONSE CANCELED)
        _write_transcript(
            tmp_path,
            "fixture-7633d1f7",
            [
                {"step_index": 0, "type": "USER_INPUT", "content": "请核查会话历史"},
                {
                    "step_index": 16,
                    "source": "MODEL",
                    "type": "GENERIC",
                    "status": "RUNNING",
                    "content": "Tool is running as a background task with task id: fixture-7633d1f7/task-16",
                },
                {"step_index": 17, "source": "MODEL", "type": "GENERIC", "status": "DONE", "content": "Command exited with code 0"},
                {
                    "step_index": 18,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "status": "CANCELED",
                    "thinking": "Planner response interrupted...",
                },
            ],
        )

        for conv_id in ("fixture-3eeb3d77", "fixture-7633d1f7"):
            turn = agy_store.latest_turn(conv_id)
            assert turn is not None
            assert turn.done is True
            assert turn.canceled is True
            assert turn.turn_outcome == "canceled"
            assert turn.text == ""
            assert "思考中途被取消" in (turn.error or "")

            # Even if terminal pane contains misleading text matching _NEEDS_INPUT,
            # _completion_probe MUST return status="error" (never "needs_input")
            noisy_pane = "Do you want to proceed? [y/N]\n> "
            sess = _FakeSession(conv_id, pane=noisy_pane, live=True)
            monkeypatch.setattr(agy_driver, "_claim_once", lambda _s, cid=conv_id: cid)
            verdict = agy_driver._completion_probe(sess)  # type: ignore[arg-type]
            assert verdict is not None
            assert verdict.done is True
            assert verdict.status == "error"
            assert "思考中途被取消" in (verdict.text or "")

    def test_clean_completion_sample_returns_ok_not_needs_input(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(tmp_path))
        conv_id = "fixture-1c02f22d-clean"
        _write_transcript(
            tmp_path,
            conv_id,
            [
                {"step_index": 0, "type": "USER_INPUT", "content": "请完成部署核验"},
                {
                    "step_index": 5,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "content": "已完成 5 项终态核验并挂载 01-deploy-receipt.md。",
                },
            ],
        )

        turn = agy_store.latest_turn(conv_id)
        assert turn is not None
        assert turn.done is True
        assert turn.canceled is False
        assert turn.turn_outcome == "completed"
        assert "01-deploy-receipt.md" in turn.text

        sess = _FakeSession(conv_id, pane="> ", live=True)
        monkeypatch.setattr(agy_driver, "_claim_once", lambda _s: conv_id)
        verdict = agy_driver._completion_probe(sess)  # type: ignore[arg-type]
        assert verdict is not None
        assert verdict.done is True
        assert verdict.status == "ok"
        assert "01-deploy-receipt.md" in (verdict.text or "")

    def test_genuine_needs_input_during_running_turn_is_preserved(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(tmp_path))
        conv_id = "fixture-genuine-needs-input"
        _write_transcript(
            tmp_path,
            conv_id,
            [
                {"step_index": 0, "type": "USER_INPUT", "content": "请登录授权"},
            ],
        )

        turn = agy_store.latest_turn(conv_id)
        assert turn is not None
        assert turn.done is False
        assert turn.canceled is False
        assert turn.turn_outcome == "running"

        # When agent is still alive and pane shows a real auth/permission gate,
        # _completion_probe returns done=False so tmux_session's needs_input_signal catches it.
        # When agent exited at an auth prompt, _completion_probe returns status="needs_input".
        auth_pane = "Please login to continue\nEnter verification code:"
        sess_dead = _FakeSession(conv_id, pane=auth_pane, live=False)
        monkeypatch.setattr(agy_driver, "_claim_once", lambda _s: conv_id)
        verdict = agy_driver._completion_probe(sess_dead)  # type: ignore[arg-type]
        assert verdict is not None
        assert verdict.done is True
        assert verdict.status == "needs_input"

    def test_subsequent_done_after_canceled_clears_canceled_state(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(tmp_path))
        conv_id = "fixture-recovered-after-cancel"
        _write_transcript(
            tmp_path,
            conv_id,
            [
                {"step_index": 0, "type": "USER_INPUT", "content": "重试"},
                {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "CANCELED", "thinking": "aborted"},
                {"step_index": 2, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "content": "已恢复并完成回复。"},
            ],
        )
        turn = agy_store.latest_turn(conv_id)
        assert turn is not None
        assert turn.done is True
        assert turn.canceled is False
        assert turn.turn_outcome == "completed"
        assert turn.text == "已恢复并完成回复。"
