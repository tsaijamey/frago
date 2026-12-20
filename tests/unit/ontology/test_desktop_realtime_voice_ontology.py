"""Unit tests for Desktop Realtime Voice ontology schema evolution and action contracts."""

from __future__ import annotations

import pytest

from frago.ontology import (
    DESKTOP_VOICE_CAPABILITY_TIERS,
    DESKTOP_VOICE_CHANNEL_STATES,
    ActionContractError,
    DesktopStageLifecycleRuntime,
    DomainClassRegistry,
    MutabilityViolationError,
    OntologyIntrospector,
    build_interrupt_desktop_execution_contract,
    ontological_action,
)


def test_desktop_realtime_voice_schema_integrity_and_classes() -> None:
    insp = OntologyIntrospector()
    problems = insp.validate_schema_integrity()
    assert problems == []

    reg = DomainClassRegistry()
    for cid in (
        "DesktopVoiceCapability",
        "DesktopVoiceChannelState",
        "DesktopVoiceTurnProcess",
        "DesktopBatchExecutionProcess",
    ):
        assert cid in reg.classes

    cap = reg.create(
        "DesktopVoiceCapability",
        bearer_id="desktop:default#abc",
        context_id="voice:front",
    )
    assert cap.dependent_type == "DesktopVoiceCapability"
    assert set(DESKTOP_VOICE_CAPABILITY_TIERS) == {
        "tier0_local_or_browser",
        "tier1_profile_asr_tts",
        "tier2_realtime_duplex",
    }

    for st in DESKTOP_VOICE_CHANNEL_STATES:
        entity = reg.create(
            "DesktopVoiceChannelState",
            bearer_id="desktop:default#abc",
            context_id="voice:channel",
            value=st,
        )
        assert entity.value == st

    with pytest.raises(MutabilityViolationError):
        reg.create(
            "DesktopVoiceChannelState",
            bearer_id="desktop:default#abc",
            context_id="voice:channel",
            value="invalid_voice_state",
        )

    turn = reg.create(
        "DesktopVoiceTurnProcess",
        process_uid="vturn:001",
        state="listening",
    )
    turn2 = turn.transition_to("transcribing").transition_to("routing").transition_to("aborted")
    assert turn2.state == "aborted"

    batch = reg.create(
        "DesktopBatchExecutionProcess",
        process_uid="batch:001",
        state="running",
    )
    batch2 = batch.transition_to("cancelling").transition_to("aborted")
    assert batch2.state == "aborted"


def test_interrupt_desktop_execution_contract_enforcement() -> None:
    rt = DesktopStageLifecycleRuntime()
    snap = rt.register_stage("default")
    human = DomainClassRegistry().create("HumanPrincipal", uid="human:owner")
    contract = build_interrupt_desktop_execution_contract()

    @ontological_action(contract)
    def _do_interrupt(
        initiator,
        target,
        instance_id: str,
        reason: str,
        abort_batch: bool,
        stop_speech: bool,
        interrupt_session: bool,
        is_borrowed_harness: bool,
    ) -> dict:
        return {
            "ok": True,
            "instance_id": instance_id,
            "reason": reason,
            "abort_batch": abort_batch,
            "stop_speech": stop_speech,
            "interrupt_session": interrupt_session,
            "is_borrowed_harness": is_borrowed_harness,
        }

    res = _do_interrupt(
        human,
        snap.stage,
        instance_id="default",
        reason="voice_barge_in",
        abort_batch=True,
        stop_speech=True,
        interrupt_session=False,
        is_borrowed_harness=False,
    )
    assert res["ok"] is True

    # Precondition: at least one abort/stop/interrupt flag must be True
    with pytest.raises(ActionContractError):
        _do_interrupt(
            human,
            snap.stage,
            instance_id="default",
            reason="noop",
            abort_batch=False,
            stop_speech=False,
            interrupt_session=False,
            is_borrowed_harness=False,
        )


def test_desktop_stage_voice_channel_state_transition() -> None:
    rt = DesktopStageLifecycleRuntime()
    snap = rt.register_stage("default")
    st = rt.set_voice_channel_state(snap.stage, "listening_continuous")
    assert st.value == "listening_continuous"
    st2 = rt.set_voice_channel_state(snap.stage, "speaking")
    assert st2.value == "speaking"
    linked_states = rt.graph.query_targets(snap.stage.ontological_id(), "exhibits_state")
    by_type = {getattr(s, "dependent_type", ""): getattr(s, "value", "") for s in linked_states}
    assert by_type["DesktopInstanceRuntimeState"] == "running"
    assert by_type["DesktopVoiceChannelState"] == "speaking"
