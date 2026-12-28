"""Unit tests for PM-RELEASE-20261228-SOCIAL-ASSIST-1 Friends (`frago friends` / `/api/friends/*`)
realignment: low-privilege defaults, expert profile, friend metadata, guidance card, adopt & snippet.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from click.testing import CliRunner
from fastapi import FastAPI
from fastapi.testclient import TestClient

from frago.cli.whisper_commands import friends_group, whisper_group
from frago.ontology.projectors import (
    SERVERLESS_CHANNEL_FORBIDDEN_FIELDS,
    project_serverless_channel,
)
from frago.server.routes import whisper as whisper_routes
from frago.whisper import service as whisper_service
from frago.whisper import state as whisper_state


def _isolated_whisper_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "whisper_home"
    monkeypatch.setattr(whisper_state, "STATE_PATH", root / "state.json")
    monkeypatch.setattr(whisper_state, "CHANNELS_DIR", root / "channels")
    return root


def test_friends_low_privilege_policy_and_legacy_unsafe_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-05: Friends defaults to change='deny'; WebUI rejects change='allow'; legacy allow flagged."""
    _isolated_whisper_env(tmp_path, monkeypatch)

    st = whisper_state.load_state()
    assert st.security_policy.read == "allow"
    assert st.security_policy.change == "deny"
    assert st.security_policy.legacy_unsafe_change is False

    app = FastAPI()
    app.include_router(whisper_routes.router, prefix="/api")
    client = TestClient(app)

    r_state = client.get("/api/friends/state")
    assert r_state.status_code == 200
    body = r_state.json()
    assert body["policy"] == {"read": "allow", "change": "deny"}
    assert body["legacy_unsafe_change"] is False
    assert body["ui_allowed_change"] == ["deny", "ask"]

    # Attempting to set change='allow' via HTTP API is rejected (400) pointing to Remote Assist
    r_bad = client.put("/api/friends/policy", json={"read": "allow", "change": "allow"})
    assert r_bad.status_code == 400
    assert "远程协助" in str(r_bad.json())

    # Simulate legacy state.json containing change='allow' -> flagged & one-click fixable to deny
    st_legacy = whisper_state.load_state()
    st_legacy.security_policy.change = "allow"
    whisper_state.save_state(st_legacy)

    r_leg = client.get("/api/friends/state")
    assert r_leg.json()["legacy_unsafe_change"] is True
    assert r_leg.json()["policy"]["change"] == "allow"

    r_fix = client.put("/api/friends/policy", json={"change": "deny"})
    assert r_fix.status_code == 200
    assert r_fix.json()["legacy_unsafe_change"] is False
    assert r_fix.json()["policy"]["change"] == "deny"


def test_friends_profile_channel_meta_and_ontology_whitelist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-03 & AC-10: my_profile & channel friend_alias/tags/note persist and pass ontology whitelist."""
    _isolated_whisper_env(tmp_path, monkeypatch)

    ch = whisper_state.WhisperChannel(
        channel_id="ch-friend-1",
        role="creator",
        state="active",
        own_login="alice",
        own_gist_id="g-a",
        peer_login="bob",
        peer_gist_id="g-b",
        k_a2b_b64="SECRET_KEY_MUST_NOT_LEAK",
    )
    whisper_state.save_channel(ch)

    app = FastAPI()
    app.include_router(whisper_routes.router, prefix="/api")
    client = TestClient(app)

    # Update my expert profile
    r_prof = client.put(
        "/api/friends/profile",
        json={
            "display_name": "Alice 架构师",
            "specialties": ["提示词工程", "Frago 员工设计", "Python 后端"],
            "bio": "擅长帮朋友设计数字员工与排障",
        },
    )
    assert r_prof.status_code == 200
    assert r_prof.json()["my_profile"]["display_name"] == "Alice 架构师"
    assert len(r_prof.json()["my_profile"]["specialties"]) == 3

    # Update per-friend alias, tags, note
    r_meta = client.patch(
        "/api/friends/channels/ch-friend-1/meta",
        json={
            "friend_alias": "Bob 量化专家",
            "friend_tags": ["量化策略", "ETF 回测"],
            "friend_note": "擅长回测框架调优",
        },
    )
    assert r_meta.status_code == 200
    ch_out = r_meta.json()["channel"]
    assert ch_out["friend_alias"] == "Bob 量化专家"
    assert ch_out["friend_tags"] == ["量化策略", "ETF 回测"]
    assert ch_out["friend_note"] == "擅长回测框架调优"
    for forbidden in SERVERLESS_CHANNEL_FORBIDDEN_FIELDS:
        assert forbidden not in ch_out

    # Direct ontology projection test
    proj = project_serverless_channel(whisper_state.require_channel("ch-friend-1").to_dict())
    pub = proj.to_public_dict()
    assert pub["friend_alias"] == "Bob 量化专家"
    assert pub["friend_tags"] == ["量化策略", "ETF 回测"]
    assert "k_a2b_b64" not in pub


def test_guidance_and_profile_envelope_roundtrip() -> None:
    """AC-04: agent_guidance & profile_card envelopes encode/decode cleanly without changing wire crypto."""
    wire_g = whisper_service.encode_message_envelope(
        "先检查重试退避窗口，再补一个单测。",
        message_kind="agent_guidance",
        guidance_topic="debug",
    )
    kind, topic, body, prof = whisper_service.decode_message_envelope(wire_g)
    assert kind == "agent_guidance"
    assert topic == "debug"
    assert body == "先检查重试退避窗口，再补一个单测。"
    assert prof is None

    my_prof = whisper_state.FriendProfile(
        display_name="Bob 导师",
        specialties=["提示词优化", "员工设计"],
        bio="帮新手从零建数字员工",
    )
    wire_p = whisper_service.encode_message_envelope(
        whisper_service.format_profile_card_text(my_prof),
        message_kind="profile_card",
    )
    kind2, topic2, body2, prof2 = whisper_service.decode_message_envelope(wire_p)
    assert kind2 == "profile_card"
    assert topic2 == ""
    assert prof2 == {
        "display_name": "Bob 导师",
        "specialties": ["提示词优化", "员工设计"],
        "bio": "帮新手从零建数字员工",
    }

    # Plain chat stays untouched
    k3, t3, b3, p3 = whisper_service.decode_message_envelope("普通打招呼")
    assert (k3, t3, b3, p3) == ("chat", "", "普通打招呼", None)


def test_friends_adopt_and_session_snippet_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-04: Adopt hands guidance to local session or Digital Employee; snippet redacts secrets & paths."""
    _isolated_whisper_env(tmp_path, monkeypatch)
    ch = whisper_state.WhisperChannel(
        channel_id="ch-adopt-1",
        role="acceptor",
        state="active",
        own_login="bob",
        own_gist_id="g-b",
        peer_login="alice",
        peer_gist_id="g-a",
        friend_alias="Alice 导师",
    )
    whisper_state.save_channel(ch)

    app = FastAPI()
    app.include_router(whisper_routes.router, prefix="/api")
    client = TestClient(app)

    sent_calls: list[tuple[str, str]] = []
    created_calls: list[dict[str, Any]] = []

    from frago.server.routes import workbench as workbench_routes

    async def fake_send(sid: str, req: Any) -> dict[str, Any]:
        sent_calls.append((sid, req.text))
        return {"status": "sent", "session_id": sid}

    async def fake_create(req: Any) -> dict[str, Any]:
        created_calls.append({"employee": req.employee, "text": req.text})
        return {"session_id": "new-emp-sess-1", "handle": None}

    monkeypatch.setattr(workbench_routes, "send_to_session", fake_send)
    monkeypatch.setattr(workbench_routes, "create_workbench_session", fake_create)

    r_sess = client.post(
        "/api/friends/channels/ch-adopt-1/adopt",
        json={
            "target_type": "session",
            "session_id": "sess-target-1",
            "text": "请把系统提示词拆成三段。",
            "note": "先只改开发分支",
        },
    )
    assert r_sess.status_code == 200
    assert r_sess.json()["session_id"] == "sess-target-1"
    assert "Alice 导师" in sent_calls[0][1]
    assert "先只改开发分支" in sent_calls[0][1]

    r_emp = client.post(
        "/api/friends/channels/ch-adopt-1/adopt",
        json={
            "target_type": "employee",
            "employee_id": "frago-pm",
            "text": "帮我按这个思路梳理产品需求。",
        },
    )
    assert r_emp.status_code == 200
    assert r_emp.json()["session_id"] == "new-emp-sess-1"
    assert created_calls[0]["employee"] == "frago-pm"

    # Session snippet redaction test
    fake_records = [
        SimpleNamespace(
            kind="user.say",
            agent_path=None,
            payload={"text": "帮我看 /Users/alice/secret.env 里的 ghp_1234567890abcdef1234567890"},
        ),
        SimpleNamespace(
            kind="agent.say",
            agent_path=None,
            payload={"text": "收到，排查到 sk-abcdef1234567890abcdef1234 异常"},
        ),
    ]
    monkeypatch.setattr(whisper_service.record_reader, "read_records", lambda *a, **kw: fake_records)

    r_snip = client.get("/api/friends/sessions/sess-target-1/snippet?turns=2")
    assert r_snip.status_code == 200
    snip_data = r_snip.json()
    assert snip_data["turns_included"] == 2
    assert snip_data["redacted_count"] >= 3
    assert snip_data["snippet_text"] == snip_data["snippet"]
    assert snip_data["title"]
    assert "ghp_123456" not in snip_data["title"]
    assert "/Users/alice" not in snip_data["title"]
    assert "ghp_123456" not in snip_data["snippet_text"]
    assert "sk-abcdef" not in snip_data["snippet_text"]
    assert "/Users/alice" not in snip_data["snippet_text"]
    assert "[已脱敏令牌]" in snip_data["snippet_text"]


def test_cli_friends_group_and_whisper_alias(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-02: `frago friends` has add/accept/profile/policy parity with `frago whisper`."""
    _isolated_whisper_env(tmp_path, monkeypatch)
    runner = CliRunner()
    res_f = runner.invoke(friends_group, ["--help"])
    res_w = runner.invoke(whisper_group, ["--help"])
    assert res_f.exit_code == 0
    assert res_w.exit_code == 0
    assert {"add", "accept", "open", "join", "profile", "policy", "send", "verify"}.issubset(
        set(friends_group.commands.keys())
    )

    r_prof = runner.invoke(
        friends_group,
        ["profile", "--name", "测试专家", "--specialties", "提示词,排障", "--bio", "欢迎交流", "--json"],
    )
    assert r_prof.exit_code == 0
    assert "测试专家" in r_prof.output
