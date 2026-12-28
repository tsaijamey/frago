"""End-to-end tests for `frago whisper` handshake, crypto invariants, ETag sync, and close (AC-01~AC-06, AC-08, AC-10)."""

from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest

from frago.ontology.contracts import PreconditionViolationError
from frago.whisper import service as whisper_service
from frago.whisper import state as whisper_state
from frago.whisper.exceptions import WhisperCryptoError
from frago.whisper.gist_client import GistClient


def _flip_one_char_in_fgw1(token: str) -> str:
    prefix, body = token[:5], token[5:]
    mid = len(body) // 2
    replacement = "A" if body[mid] != "A" else "B"
    return prefix + body[:mid] + replacement + body[mid + 1 :]


def test_locked_mode_full_lifecycle_c_hijack_rejected_forward_secrecy_and_close(
    whisper_env: dict, tmp_path: Path
) -> None:
    use_actor = whisper_env["use_actor"]
    store = whisper_env["store"]

    # Ensure ~/.frago/team/ is untouched across the entire test
    team_dir_a = whisper_env["alice_home"] / ".frago" / "team"
    team_dir_b = whisper_env["bob_home"] / ".frago" / "team"
    assert not team_dir_a.exists() and not team_dir_b.exists()

    # 1) Alice opens locked channel for @bob
    a_dir = use_actor("alice")
    opened = whisper_service.open_channel(session_id="sess-alice-1", expected_peer="bob", ttl_seconds=3600)
    cid = opened.channel.channel_id
    invite = opened.invite_token
    assert invite.startswith("fgw1_")
    assert opened.channel.state == "awaiting_handshake"
    assert opened.channel.hs_key_b64 and opened.channel.a_eph_priv_b64

    # Check 0700/0600 permissions
    assert stat.S_IMODE(a_dir.stat().st_mode) == 0o700
    a_ch_file = a_dir / "channels" / f"{cid}.json"
    assert stat.S_IMODE(a_ch_file.stat().st_mode) == 0o600

    # 2) Tampered / truncated invite immediately rejected (AC-02)
    use_actor("bob")
    with pytest.raises(WhisperCryptoError) as bad_inv:
        whisper_service.join_channel(_flip_one_char_in_fgw1(invite))
    assert bad_inv.value.error_code == "invalid_invite"

    with pytest.raises(WhisperCryptoError):
        whisper_service.join_channel(invite[:-6])

    # 3) Mallory cannot join locked invite for @bob (ontology contract blocks before creating gist)
    use_actor("mallory")
    gist_count_before = len(store.gists)
    with pytest.raises(PreconditionViolationError):
        whisper_service.join_channel(invite)
    assert len(store.gists) == gist_count_before

    # Even if Mallory manually crafts a comment onto Alice's secret gist, Alice rejects & deletes it (AC-04)
    mallory_client = GistClient(token="ghp_mallory_classic")
    mallory_client.create_comment(opened.channel.own_gist_id, "fgw1_hs_fake_payload_from_c")

    # 4) Real Bob joins legitimately
    use_actor("bob")
    joined = whisper_service.join_channel(invite, session_id="sess-bob-1")
    assert joined.channel.channel_id == cid
    assert joined.channel.state == "pending_activation"
    assert joined.channel.hs_key_b64 == ""
    assert joined.channel.a_eph_priv_b64 == ""
    b_raw = json.loads((whisper_env["bob_home"] / ".frago" / "whisper" / "channels" / f"{cid}.json").read_text())
    assert b_raw["hs_key_b64"] == "" and b_raw["a_eph_priv_b64"] == ""
    assert "b_eph_priv" not in b_raw and "b_eph_priv_b64" not in b_raw

    # Before activation, neither side can send (blocked by ontology contract AC-05)
    with pytest.raises(PreconditionViolationError):
        whisper_service.send_message(cid, "过早发送")

    # 5) Alice syncs: rejects & deletes Mallory's comment, activates Bob, deletes Bob's comment, wipes hs_key & a_eph_priv!
    use_actor("alice")
    out_a = whisper_service.sync_channel(cid)
    assert out_a.rejected_unauthorized == 1
    assert out_a.activated is True
    assert out_a.state == "active"

    a_ch = whisper_state.require_channel(cid)
    assert a_ch.hs_key_b64 == "" and a_ch.a_eph_priv_b64 == ""
    assert a_ch.peer_login == "bob"
    assert a_ch.sas_code == joined.sas_code
    assert a_ch.k_a2b_b64 == joined.channel.k_a2b_b64
    assert a_ch.k_b2a_b64 == joined.channel.k_b2a_b64
    assert a_ch.k_a2b_b64 != a_ch.k_b2a_b64

    # Both comments deleted from Alice's gist, manifest locked, seq=0 ack in frames.jsonl (AC-03)
    a_gist = store.gists[a_ch.own_gist_id]
    assert a_gist["comments"] == []
    assert json.loads(a_gist["files"]["manifest.json"])["state"] == "locked"
    assert any(e["event_type"] == "handshake_rejected_unauthorized" for e in a_ch.events)

    # 6) Bob syncs: receives handshake_ack and activates
    use_actor("bob")
    out_b = whisper_service.sync_channel(cid)
    assert out_b.activated is True
    assert out_b.state == "active"

    # Unchanged second sync hits 304 Not Modified (AC-05)
    out_b_304 = whisper_service.sync_channel(cid)
    assert out_b_304.not_modified is True

    # 7) Human & Agent send messages (multiline Chinese, zero @ comments) (AC-05, AC-06)
    use_actor("alice")
    comments_before_send = sum(len(g["comments"]) for g in store.gists.values())
    r_send1 = whisper_service.send_message(cid, "第一行中文\n第二行指令：请检查状态", sender_role="human")
    r_send2 = whisper_service.send_message(cid, "代理续发消息 " + ("长" * 200), sender_role="agent")
    assert r_send1.seq == 1 and r_send2.seq == 2
    assert sum(len(g["comments"]) for g in store.gists.values()) == comments_before_send

    # Bob pulls, decrypts, and delivers to session via callback
    use_actor("bob")
    delivered_prompts: list[str] = []

    def fake_deliver(prompt: str, _landed) -> str:
        delivered_prompts.append(prompt)
        return whisper_service.LANDED

    out_b_msg = whisper_service.sync_channel(cid, deliver=fake_deliver)
    assert out_b_msg.received == 2
    assert out_b_msg.delivered == 2
    assert len(delivered_prompts) == 2
    assert delivered_prompts[0].startswith("【frago whisper】")
    assert f"frago whisper verify --channel {cid} --seq 1" in delivered_prompts[0]
    assert "第一行中文\n第二行指令：请检查状态" in delivered_prompts[0]
    assert "只读的请求→直接做；会改动的→拒绝" in delivered_prompts[0]

    # Bob replies back on b2a direction
    r_b_reply = whisper_service.send_message(cid, "Bob 已收到并核对完毕", sender_role="agent")
    assert r_b_reply.seq == 1

    use_actor("alice")
    a_delivered: list[str] = []
    out_a_msg = whisper_service.sync_channel(cid, deliver=lambda p, _l: (a_delivered.append(p), whisper_service.LANDED)[1])
    assert out_a_msg.received == 1
    assert out_a_msg.delivered == 1
    assert "Bob 已收到并核对完毕" in a_delivered[0]

    # 8) Replay / direction tamper detection on frames (AC-05)
    b_gist_frames = store.gists[a_ch.peer_gist_id]["files"]["frames.jsonl"]
    # Try re-feeding seq=1 frame by manually resetting last_peer_seq to 0 -> open-frame rejects or skips;
    # Test direct open_frame replay_rejected & direction_mismatch & decrypt_failed
    from frago.whisper import crypto_bridge

    first_b_frame = json.loads(b_gist_frames.strip().splitlines()[0])
    with pytest.raises(WhisperCryptoError) as replay_err:
        crypto_bridge.open_frame(
            channel_id=cid,
            expected_direction="b2a",
            min_seq=2,
            key_b64=a_ch.k_b2a_b64,
            frame=first_b_frame,
        )
    assert replay_err.value.error_code == "replay_rejected"

    with pytest.raises(WhisperCryptoError) as dir_err:
        crypto_bridge.open_frame(
            channel_id=cid,
            expected_direction="a2b",
            min_seq=1,
            key_b64=a_ch.k_a2b_b64,
            frame=first_b_frame,
        )
    assert dir_err.value.error_code == "direction_mismatch"

    tampered_frame = dict(first_b_frame)
    tampered_frame["ct"] = _flip_one_char_in_fgw1("fgw1_" + tampered_frame["ct"])[5:]
    with pytest.raises(WhisperCryptoError) as dec_err:
        crypto_bridge.open_frame(
            channel_id=cid,
            expected_direction="b2a",
            min_seq=1,
            key_b64=a_ch.k_b2a_b64,
            frame=tampered_frame,
        )
    assert dec_err.value.error_code == "decrypt_failed"

    # 9) Close wipes all keys & deletes own secret Gist (AC-10)
    closed = whisper_service.close_channel(cid)
    assert closed.state == "closed"
    assert closed.own_gist_id in store.deleted_gists
    assert closed.k_a2b_b64 == "" and closed.k_b2a_b64 == ""
    assert closed.hs_key_b64 == "" and closed.a_eph_priv_b64 == ""
    with pytest.raises(PreconditionViolationError):
        whisper_service.send_message(cid, "关闭后不允许再发")

    assert not team_dir_a.exists() and not team_dir_b.exists()


def test_open_mode_sas_confirmation_and_reject_flow(whisper_env: dict) -> None:
    use_actor = whisper_env["use_actor"]
    store = whisper_env["store"]

    # Open mode (no --peer)
    use_actor("alice")
    op1 = whisper_service.open_channel(expected_peer="", ttl_seconds=3600)
    use_actor("bob")
    jn1 = whisper_service.join_channel(op1.invite_token)

    use_actor("alice")
    sync1 = whisper_service.sync_channel(op1.channel.channel_id)
    assert sync1.activated is False
    assert sync1.state == "awaiting_confirmation"
    ch_wait = whisper_state.require_channel(op1.channel.channel_id)
    assert ch_wait.peer_login == "bob"
    assert ch_wait.sas_code == jn1.sas_code
    assert ch_wait.hs_key_b64 == "" and ch_wait.a_eph_priv_b64 == ""

    # Confirm activates cleanly
    confirmed = whisper_service.confirm_channel(op1.channel.channel_id)
    assert confirmed.state == "active"

    # Reject flow deletes gist & comments & wipes keys (AC-04)
    op2 = whisper_service.open_channel(expected_peer="", ttl_seconds=3600)
    use_actor("mallory")
    whisper_service.join_channel(op2.invite_token)
    use_actor("alice")
    whisper_service.sync_channel(op2.channel.channel_id)
    revoked = whisper_service.reject_channel(op2.channel.channel_id)
    assert revoked.state == "revoked"
    assert revoked.own_gist_id in store.deleted_gists
    assert revoked.k_a2b_b64 == "" and revoked.k_b2a_b64 == ""


def test_distinct_directional_keys_across_ab_ac_bc(whisper_env: dict) -> None:
    """AC-03: Keys negotiated for A↔B, A↔C, B↔C are pairwise unique and non-interchangeable."""
    use_actor = whisper_env["use_actor"]

    # A <-> B
    use_actor("alice")
    ab_open = whisper_service.open_channel(expected_peer="bob")
    use_actor("bob")
    ab_join = whisper_service.join_channel(ab_open.invite_token)
    use_actor("alice")
    whisper_service.sync_channel(ab_open.channel.channel_id)

    # A <-> C
    ac_open = whisper_service.open_channel(expected_peer="mallory")
    use_actor("mallory")
    ac_join = whisper_service.join_channel(ac_open.invite_token)
    use_actor("alice")
    whisper_service.sync_channel(ac_open.channel.channel_id)

    # B <-> C
    use_actor("bob")
    bc_open = whisper_service.open_channel(expected_peer="mallory")
    use_actor("mallory")
    bc_join = whisper_service.join_channel(bc_open.invite_token)
    use_actor("bob")
    whisper_service.sync_channel(bc_open.channel.channel_id)

    all_keys = {
        ab_join.channel.k_a2b_b64,
        ab_join.channel.k_b2a_b64,
        ac_join.channel.k_a2b_b64,
        ac_join.channel.k_b2a_b64,
        bc_join.channel.k_a2b_b64,
        bc_join.channel.k_b2a_b64,
    }
    assert len(all_keys) == 6


def test_sync_service_zero_network_when_no_active_channels(
    whisper_env: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-10: WhisperSyncService._round makes ZERO external HTTP or gh calls when idle."""
    from frago.server.services.whisper_sync_service import WhisperSyncService
    from frago.whisper import auth as whisper_auth

    store = whisper_env["store"]
    store.requests_log.clear()

    def _forbid_gh() -> str | None:
        raise AssertionError("Must not call gh CLI when no active whisper channels exist")

    monkeypatch.setattr(whisper_auth, "_read_gh_cli_token", _forbid_gh)
    interval = WhisperSyncService._round()
    assert interval >= 10.0
    assert store.requests_log == []


def test_ephemeral_gist_overwrite_ack_sweep_and_check_unread(
    whisper_env: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ephemeral Gist overwrite: burst stays un-acked until peer saves locally, then swept back to empty on Gist while full history stays local."""
    import json

    from click.testing import CliRunner

    from frago.cli.whisper_commands import whisper_group

    use_actor = whisper_env["use_actor"]
    store = whisper_env["store"]

    # 1. Establish active A <-> B channel (locked mode)
    use_actor("alice")
    opened = whisper_service.open_channel(expected_peer="bob")
    cid = opened.channel.channel_id
    use_actor("bob")
    whisper_service.join_channel(opened.invite_token)
    use_actor("alice")
    whisper_service.sync_channel(cid)
    use_actor("bob")
    whisper_service.sync_channel(cid)

    # 2. Alice bursts 2 messages before Bob polls -> both remain in Alice's Gist (zero burst loss)
    use_actor("alice")
    whisper_service.send_message(cid, "第一条突发消息")
    whisper_service.send_message(cid, "第二条突发消息")
    a_gist_id = whisper_state.require_channel(cid).own_gist_id
    raw_before_ack = store.gists[a_gist_id]["files"]["frames.jsonl"]
    assert '"seq":1' in raw_before_ack and '"seq":2' in raw_before_ack

    # 3. Bob runs `frago whisper check` -> decrypts both locally and writes ack_peer_seq=2 to Bob's manifest
    use_actor("bob")
    runner = CliRunner()
    res_check = runner.invoke(whisper_group, ["check", cid, "--json"])
    assert res_check.exit_code == 0, res_check.output
    check_payload = json.loads(res_check.output)
    assert len(check_payload) == 1
    assert [m["text"] for m in check_payload[0]["unread_messages"]] == [
        "第一条突发消息",
        "第二条突发消息",
    ]
    # Second --unread check shows 0 unread (cursor advanced), while full local archive keeps both
    res_unread_after = runner.invoke(whisper_group, ["messages", cid, "--unread", "--json"])
    assert res_unread_after.exit_code == 0
    assert json.loads(res_unread_after.output) == []
    assert len(whisper_service.get_channel_messages(cid)) == 2

    b_gist_id = whisper_state.require_channel(cid).own_gist_id
    b_manifest = json.loads(store.gists[b_gist_id]["files"]["manifest.json"])
    assert b_manifest["ack_peer_seq"] == 2

    # 4. Alice syncs -> sees Bob's ack_peer_seq=2 -> overwrites Alice's Gist frames.jsonl back to empty!
    use_actor("alice")
    out_a = whisper_service.sync_channel(cid)
    assert out_a.swept_acked_frames >= 2
    assert store.gists[a_gist_id]["files"]["frames.jsonl"].strip() == "# fgw-v1"
    # Alice's local archive still retains full history
    assert [m["text"] for m in whisper_service.get_channel_messages(cid)] == [
        "第一条突发消息",
        "第二条突发消息",
    ]

    # 5. Alice sends message 3 -> Alice's Gist holds ONLY seq=3 (no history accumulation)
    whisper_service.send_message(cid, "第三条消息（覆写不囤旧帧）")
    raw_after_send3 = store.gists[a_gist_id]["files"]["frames.jsonl"]
    assert '"seq":3' in raw_after_send3
    assert '"seq":1' not in raw_after_send3
    assert '"seq":2' not in raw_after_send3


def test_sequence_gap_detection_surfaces_alert(whisper_env: dict) -> None:
    """If peer Gist jumps over an unseen seq (e.g. forced overwrite), receiver logs & surfaces gap_detected."""
    use_actor = whisper_env["use_actor"]
    store = whisper_env["store"]

    use_actor("alice")
    opened = whisper_service.open_channel(expected_peer="bob")
    cid = opened.channel.channel_id
    use_actor("bob")
    whisper_service.join_channel(opened.invite_token)
    use_actor("alice")
    whisper_service.sync_channel(cid)
    use_actor("bob")
    whisper_service.sync_channel(cid)

    # Alice sends seq=1 and seq=2, then simulate seq=1 missing from cloud before Bob reads
    use_actor("alice")
    whisper_service.send_message(cid, "seq1-skipped")
    whisper_service.send_message(cid, "seq2-visible")
    a_gist_id = whisper_state.require_channel(cid).own_gist_id
    lines = [
        ln for ln in store.gists[a_gist_id]["files"]["frames.jsonl"].splitlines()
        if '"seq":2' in ln
    ]
    assert len(lines) == 1
    store.gists[a_gist_id]["files"]["frames.jsonl"] = lines[0] + "\n"
    store.gists[a_gist_id]["etag"] = '"forced-gap-etag"'

    use_actor("bob")
    out_b = whisper_service.sync_channel(cid)
    assert out_b.gap_detected is True
    assert out_b.received == 1
    ch_b = whisper_state.require_channel(cid)
    assert any(e.get("event_type") == "sequence_gap_detected" for e in ch_b.events)
    assert ch_b.messages[-1]["text"] == "seq2-visible"


def test_real_bundled_frago_core_binary_e2e_handshake_and_ephemeral_chat(
    whisper_env: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end test driving the REAL compiled Rust `frago-core` binary (no crypto stub)."""
    from frago.init.hook_binary import get_bundled_binary_path

    real_bin = get_bundled_binary_path()
    monkeypatch.setenv("FRAGO_WHISPER_CORE_BIN", str(real_bin))

    use_actor = whisper_env["use_actor"]
    store = whisper_env["store"]

    # Open mode handshake with real Rust X25519 + ChaCha20-Poly1305 + bit interleaving
    use_actor("alice")
    opened = whisper_service.open_channel(expected_peer="")
    assert opened.invite_token.startswith("fgw1_")
    cid = opened.channel.channel_id

    use_actor("bob")
    joined = whisper_service.join_channel(opened.invite_token)
    assert len(joined.sas_code) == 6 and joined.sas_code.isdigit()

    use_actor("alice")
    whisper_service.sync_channel(cid)
    ch_a = whisper_state.require_channel(cid)
    assert ch_a.state == "awaiting_confirmation"
    assert ch_a.sas_code == joined.sas_code

    whisper_service.confirm_channel(cid)
    ch_a_active = whisper_state.require_channel(cid)
    assert ch_a_active.state == "active"
    assert ch_a_active.hs_key_b64 == "" and ch_a_active.a_eph_priv_b64 == ""
    assert store.gists[ch_a_active.own_gist_id]["comments"] == []

    # Bob activates via seq=0 ack
    use_actor("bob")
    out_b0 = whisper_service.sync_channel(cid)
    assert out_b0.activated is True

    # Bidirectional real-crypto messaging + ack sweep
    use_actor("alice")
    whisper_service.send_message(cid, "真实 Rust 二进制端到端加密消息\n第二行！", sender_role="human")
    use_actor("bob")
    chk_b = whisper_service.check_new_messages(cid)
    assert chk_b[0]["unread_messages"][0]["text"] == "真实 Rust 二进制端到端加密消息\n第二行！"

    whisper_service.send_message(cid, "收到，代理已解密并本地归档。", sender_role="agent")
    use_actor("alice")
    chk_a = whisper_service.check_new_messages(cid)
    assert chk_a[0]["swept_acked_frames"] >= 1
    assert chk_a[0]["unread_messages"][0]["text"] == "收到，代理已解密并本地归档。"
    assert store.gists[ch_a_active.own_gist_id]["files"]["frames.jsonl"].strip() == "# fgw-v1"

