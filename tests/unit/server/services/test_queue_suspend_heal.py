"""Regression tests for interrupt-and-send queue_suspended deadlock (PM-RELEASE-20261204-QUEUE-SUSPEND-HEAL-1)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from frago.server.services import workbench_queue as wq


def test_clear_wedged_inject_state_clears_queue_suspended(tmp_path: Path, monkeypatch) -> None:
    """Watchdog unlock (clear_wedged_inject_state) must also clear stale queue_suspended."""
    monkeypatch.setattr(wq, "queue_dir", lambda sid: tmp_path / sid)
    sid = "sess-wedged-1"
    wq.suspend_queue(sid, block_reason="queue_suspended")
    assert wq.get_queue_control_state(sid)["queue_suspended"] is True

    with patch.object(wq, "_sync_ontology_interrupt_resumed") as mock_sync:
        wq.clear_wedged_inject_state(sid)

    ctrl = wq.get_queue_control_state(sid)
    assert ctrl["queue_suspended"] is False
    assert ctrl["block_reason"] is None
    mock_sync.assert_called_once()


def test_heal_stale_queue_suspension_respects_in_progress_interrupt_and_heals_when_idle(
    tmp_path: Path, monkeypatch
) -> None:
    """Never resume while an interrupt is in progress; auto-heal once idle and past grace."""
    monkeypatch.setattr(wq, "queue_dir", lambda sid: tmp_path / sid)
    sid = "sess-heal-1"
    wq.suspend_queue(sid, block_reason="queue_suspended")

    # While interrupt is actively in progress -> MUST NOT resume
    wq.mark_interrupt_in_progress(sid, True)
    try:
        with patch.object(wq, "is_session_busy", return_value=False):
            assert wq.heal_stale_queue_suspension(sid, grace_s=0.0) is False
            assert wq.get_queue_control_state(sid)["queue_suspended"] is True
    finally:
        wq.mark_interrupt_in_progress(sid, False)

    # While session is still busy -> MUST NOT resume
    with patch.object(wq, "is_session_busy", return_value=True):
        assert wq.heal_stale_queue_suspension(sid, grace_s=0.0) is False
        assert wq.get_queue_control_state(sid)["queue_suspended"] is True

    # Once interrupt finished and session is idle past grace -> auto-heal clears suspension
    with (
        patch.object(wq, "is_session_busy", return_value=False),
        patch.object(wq, "_sync_ontology_interrupt_resumed") as mock_sync,
    ):
        assert wq.heal_stale_queue_suspension(sid, grace_s=0.0) is True
        assert wq.get_queue_control_state(sid)["queue_suspended"] is False
        mock_sync.assert_called_once()
