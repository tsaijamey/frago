"""Unit tests for `/api/whisper/*` HTTP routes (`PM-RELEASE-20261227-WHISPER-UI-1`).

Covers:
- All 17 HTTP endpoints via real `FastAPI` + `AccessZoneMiddleware` + `http_exception_handler`
- Credential gate, `github_pat_` rejection, invalid token rollback, zero path/token leakage
- Locked mode (`--peer`) hijack alert + real peer auto-activation
- Open mode 6-digit SAS confirm & reject flows
- Encrypted messaging, ETag 304, ephemeral cloud overwrite sweep, unread counters, policy validation
- Complete zero-secret-leakage audit across all response & error payloads
- Structured `trouble` error mapping for every `WhisperError` subclass
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from starlette.exceptions import HTTPException as StarletteHTTPException

from frago.ontology.projectors import SERVERLESS_CHANNEL_FORBIDDEN_FIELDS
from frago.server.routes import whisper as whisper_routes
from frago.server.security import AccessZoneMiddleware, is_owner_request
from frago.whisper import auth as whisper_auth
from frago.whisper import state as whisper_state
from frago.whisper.exceptions import (
    WhisperAuthError,
    WhisperAuthRequiredError,
    WhisperCryptoError,
    WhisperGistNotFoundError,
    WhisperNetworkError,
    WhisperPermissionError,
    WhisperRateLimitError,
    WhisperRefusedError,
)


def _build_test_app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(AccessZoneMiddleware)

    @app.exception_handler(StarletteHTTPException)
    async def _http_exc(request: Request, exc: StarletteHTTPException):
        if not is_owner_request(request) and 400 <= exc.status_code < 500:
            return JSONResponse(status_code=404, content={"detail": "Not found"})
        payload = getattr(exc, "payload", None)
        if isinstance(payload, dict):
            return JSONResponse(status_code=exc.status_code, content=payload)
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})

    app.include_router(whisper_routes.router, prefix="/api", tags=["whisper"])
    return app


def _assert_no_secrets(
    payload: Any,
    *,
    allow_invite_token: bool = False,
    secret_values: tuple[str, ...] = (
        "ghp_alice_classic",
        "ghp_bob_classic",
        "ghp_mallory_classic",
        "github_pat_alice_fg",
    ),
) -> None:
    forbidden_keys = set(SERVERLESS_CHANNEL_FORBIDDEN_FIELDS)
    if allow_invite_token:
        forbidden_keys.discard("invite_token")

    def _walk(obj: Any, path: str = "$") -> None:
        if isinstance(obj, dict):
            for k, v in obj.items():
                assert k not in forbidden_keys, f"Forbidden secret key {k!r} leaked at {path}"
                _walk(v, f"{path}.{k}")
        elif isinstance(obj, list):
            for idx, item in enumerate(obj):
                _walk(item, f"{path}[{idx}]")

    _walk(payload)
    serialized = json.dumps(payload, ensure_ascii=False)
    for sec in secret_values:
        assert sec not in serialized, f"Raw token value leaked in payload: {sec!r}"


@pytest.fixture()
def api_client(whisper_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> TestClient:
    # Isolate from host `gh` CLI so auth gate tests are 100% deterministic
    monkeypatch.setattr(whisper_auth, "_read_gh_cli_token", lambda: None)
    app = _build_test_app()
    return TestClient(app, base_url="http://127.0.0.1:8093", client=("127.0.0.1", 41234))


def test_access_zone_blocks_external_anonymous_caller(api_client: TestClient) -> None:
    """AC-UI-11 / Section 4.1: `/api/whisper/*` stays in `token` zone, never anonymous."""
    resp_forwarded = api_client.get(
        "/api/whisper/state",
        headers={"X-Forwarded-For": "203.0.113.9"},
    )
    assert resp_forwarded.status_code in (401, 403)

    external_client = TestClient(_build_test_app(), client=("93.184.216.34", 41234))
    resp_remote = external_client.get("/api/whisper/state")
    assert resp_remote.status_code in (401, 403)


def test_auth_gate_token_validation_rollback_and_clear(
    api_client: TestClient,
    whisper_env: dict[str, Any],
) -> None:
    """AC-UI-02 & AC-UI-03: Fine-grained PAT blocked, invalid token rolled back, valid token saved & cleared."""
    whisper_env["use_actor"]("alice", set_token=False)

    # 1. Offline status when unconfigured
    r_status = api_client.get("/api/whisper/auth/status")
    assert r_status.status_code == 200
    body = r_status.json()
    assert body["configured"] is False
    assert body["guidance"]
    _assert_no_secrets(body)

    # 2. Online check when unconfigured -> 401 auth_required
    r_check_unauth = api_client.get("/api/whisper/auth/check")
    assert r_check_unauth.status_code == 401
    assert r_check_unauth.json()["trouble"] == "auth_required"

    # 3. Empty token -> 400 refused
    r_empty = api_client.post("/api/whisper/auth/token", json={"token": "   "})
    assert r_empty.status_code == 400
    assert r_empty.json()["trouble"] == "refused"

    # 4. Fine-grained PAT -> 400 fine_grained_pat, nothing written on disk
    r_fg = api_client.post("/api/whisper/auth/token", json={"token": "github_pat_alice_fg"})
    assert r_fg.status_code == 400
    assert r_fg.json()["trouble"] == "fine_grained_pat"
    assert not whisper_auth.resolve_token_path().exists()
    _assert_no_secrets(r_fg.json())

    # 5. Invalid Classic PAT -> 401 auth_invalid + automatic rollback (no dirty file)
    r_bad = api_client.post("/api/whisper/auth/token", json={"token": "ghp_invalid_401"})
    assert r_bad.status_code == 401
    assert r_bad.json()["trouble"] == "auth_invalid"
    assert not whisper_auth.resolve_token_path().exists()

    # 6. Valid Classic PAT -> 200 saved + verified, zero token echo
    r_ok = api_client.post("/api/whisper/auth/token", json={"token": "ghp_alice_classic"})
    assert r_ok.status_code == 200
    ok_body = r_ok.json()
    assert ok_body["saved"] is True
    assert ok_body["check"]["ok"] is True
    assert ok_body["check"]["login"] == "alice"
    assert ok_body["check"]["has_gist_scope"] is True
    assert ok_body["status"]["configured"] is True
    assert ok_body["status"]["has_file"] is True
    _assert_no_secrets(ok_body)

    # 7. Submitting a bad token while valid prior token exists restores prior valid token
    r_bad2 = api_client.post("/api/whisper/auth/token", json={"token": "ghp_invalid_401"})
    assert r_bad2.status_code == 401
    assert whisper_auth.resolve_token_path().read_text(encoding="utf-8").strip() == "ghp_alice_classic"

    # 8. DELETE token clears local file and never leaks filesystem path
    r_del = api_client.delete("/api/whisper/auth/token")
    assert r_del.status_code == 200
    del_body = r_del.json()
    assert del_body["cleared_local_file"] is True
    assert "token_path" not in del_body
    assert del_body["status"]["configured"] is False
    assert not whisper_auth.resolve_token_path().exists()
    _assert_no_secrets(del_body)


def test_locked_mode_hijack_alert_and_real_peer_activation(
    api_client: TestClient,
    whisper_env: dict[str, Any],
) -> None:
    """AC-UI-04 & AC-UI-05: `@peer` stripped, Mallory hijack surfaces alert banner, Bob auto-activates."""
    whisper_env["use_actor"]("alice", set_token=True)

    # Open locked to "@bob"
    r_open = api_client.post(
        "/api/whisper/channels/open",
        json={"session_id": "", "expected_peer": " @bob ", "ttl_seconds": 3600},
    )
    assert r_open.status_code == 200
    open_body = r_open.json()
    channel_id = open_body["channel"]["channel_id"]
    invite_token = open_body["invite_token"]
    assert invite_token.startswith("fgw1_")
    assert open_body["channel"]["expected_peer"] == "bob"
    assert open_body["channel"]["state"] == "awaiting_handshake"
    _assert_no_secrets(open_body, allow_invite_token=True)

    # Mallory hijacks by posting a fake comment directly to Alice's secret Gist
    alice_gist_id = open_body["channel"]["own_gist_id"]
    whisper_env["store"].gists[alice_gist_id]["comments"].append(
        {
            "id": 999,
            "body": "fgw-hs-v1:invalid-mallory-attempt",
            "user": {"login": "mallory", "id": 103},
        }
    )

    # Alice syncs via HTTP -> hijack rejected & recorded in security_alerts
    r_sync_hijack = api_client.post(f"/api/whisper/channels/{channel_id}/sync")
    assert r_sync_hijack.status_code == 200
    assert r_sync_hijack.json()["outcome"]["rejected_unauthorized"] == 1
    assert r_sync_hijack.json()["channel"]["state"] == "awaiting_handshake"
    assert r_sync_hijack.json()["channel"]["rejected_unauthorized_count"] == 1
    _assert_no_secrets(r_sync_hijack.json())

    # Channel detail exposes sanitized security_alerts for red UI banner
    r_detail = api_client.get(f"/api/whisper/channels/{channel_id}")
    assert r_detail.status_code == 200
    alerts = r_detail.json()["security_alerts"]
    assert len(alerts) == 1
    assert alerts[0]["event_type"] == "handshake_rejected_unauthorized"
    assert alerts[0]["comment_author"] == "mallory"
    _assert_no_secrets(r_detail.json())

    # Offline state snapshot also reports rejected_unauthorized_count
    r_state = api_client.get("/api/whisper/state")
    assert r_state.status_code == 200
    ch_map = {c["channel_id"]: c for c in r_state.json()["channels"]}
    assert ch_map[channel_id]["rejected_unauthorized_count"] == 1
    _assert_no_secrets(r_state.json())

    # Real Bob joins via HTTP
    whisper_env["use_actor"]("bob", set_token=True)
    r_join = api_client.post(
        "/api/whisper/channels/join",
        json={"invite_token": f"  {invite_token}\n", "session_id": ""},
    )
    assert r_join.status_code == 200
    join_body = r_join.json()
    assert join_body["channel"]["local_state"] == "pending_activation"
    assert len(join_body["sas_code"]) == 6
    _assert_no_secrets(join_body)

    # Alice syncs -> locked mode auto-activates
    whisper_env["use_actor"]("alice", set_token=True)
    r_sync_act = api_client.post(f"/api/whisper/channels/{channel_id}/sync")
    assert r_sync_act.status_code == 200
    assert r_sync_act.json()["outcome"]["activated"] is True
    assert r_sync_act.json()["channel"]["state"] == "active"

    # Bob syncs via global POST /api/whisper/sync -> Bob activates too
    whisper_env["use_actor"]("bob", set_token=True)
    r_sync_all = api_client.post("/api/whisper/sync")
    assert r_sync_all.status_code == 200
    assert any(
        o["channel_id"] == channel_id and o["activated"]
        for o in r_sync_all.json()["outcomes"]
    )
    _assert_no_secrets(r_sync_all.json())


def test_open_mode_sas_reject_confirm_messaging_sweep_policy_and_close(
    api_client: TestClient,
    whisper_env: dict[str, Any],
) -> None:
    """AC-UI-06 ~ AC-UI-11: Open-mode reject & confirm, send/check/sweep, ETag 304, policy & close."""
    # --- Part A: Open mode reject ---
    whisper_env["use_actor"]("alice", set_token=True)
    r_open_rej = api_client.post("/api/whisper/channels/open", json={})
    assert r_open_rej.status_code == 200
    ch_rej = r_open_rej.json()["channel"]["channel_id"]
    tok_rej = r_open_rej.json()["invite_token"]

    whisper_env["use_actor"]("bob", set_token=True)
    r_join_rej = api_client.post("/api/whisper/channels/join", json={"invite_token": tok_rej})
    assert r_join_rej.status_code == 200

    whisper_env["use_actor"]("alice", set_token=True)
    r_sync_rej = api_client.post(f"/api/whisper/channels/{ch_rej}/sync")
    assert r_sync_rej.status_code == 200
    assert r_sync_rej.json()["channel"]["local_state"] == "awaiting_confirmation"
    assert r_sync_rej.json()["channel"]["sas_code"] == r_join_rej.json()["sas_code"]

    r_reject = api_client.post(f"/api/whisper/channels/{ch_rej}/reject")
    assert r_reject.status_code == 200
    assert r_reject.json()["channel"]["state"] == "revoked"
    _assert_no_secrets(r_reject.json())

    # --- Part B: Open mode confirm + bidirectional messaging + ephemeral sweep ---
    r_open = api_client.post("/api/whisper/channels/open", json={})
    assert r_open.status_code == 200
    ch_id = r_open.json()["channel"]["channel_id"]
    tok = r_open.json()["invite_token"]
    alice_gist_id = r_open.json()["channel"]["own_gist_id"]

    whisper_env["use_actor"]("bob", set_token=True)
    r_join = api_client.post("/api/whisper/channels/join", json={"invite_token": tok})
    assert r_join.status_code == 200
    bob_sas = r_join.json()["sas_code"]

    whisper_env["use_actor"]("alice", set_token=True)
    r_s1 = api_client.post(f"/api/whisper/channels/{ch_id}/sync")
    assert r_s1.json()["channel"]["sas_code"] == bob_sas

    r_conf = api_client.post(f"/api/whisper/channels/{ch_id}/confirm")
    assert r_conf.status_code == 200
    assert r_conf.json()["channel"]["state"] == "active"

    whisper_env["use_actor"]("bob", set_token=True)
    r_bob_act = api_client.post(f"/api/whisper/channels/{ch_id}/sync")
    assert r_bob_act.json()["channel"]["state"] == "active"

    # Alice sends message
    whisper_env["use_actor"]("alice", set_token=True)
    r_send = api_client.post(
        f"/api/whisper/channels/{ch_id}/send",
        json={"text": "你好，这是从网页发出的加密消息\n第二行", "sender_role": "human"},
    )
    assert r_send.status_code == 200
    assert r_send.json()["seq"] == 1
    # Contains seq=0 (HANDSHAKE_ACK, not yet observed as acked by Alice) + seq=1
    assert r_send.json()["channel"]["unacked_cloud_frames"] == 2
    _assert_no_secrets(r_send.json())

    # Bob checks with mark_read=false -> unread count == 1, then GET messages with mark_read=true clears it
    whisper_env["use_actor"]("bob", set_token=True)
    r_bob_chk = api_client.post(f"/api/whisper/channels/{ch_id}/check?mark_read=false")
    assert r_bob_chk.status_code == 200
    chk_body = r_bob_chk.json()
    assert chk_body["report"]["received"] == 1
    assert len(chk_body["report"]["unread_messages"]) == 1
    assert chk_body["channel"]["unread_inbound_count"] == 1
    _assert_no_secrets(chk_body)

    r_bob_msgs = api_client.get(f"/api/whisper/channels/{ch_id}/messages?mark_read=true")
    assert r_bob_msgs.status_code == 200
    assert r_bob_msgs.json()["unread_inbound_count"] == 0
    assert len(r_bob_msgs.json()["messages"]) == 1
    assert "第二行" in r_bob_msgs.json()["messages"][0]["text"]
    _assert_no_secrets(r_bob_msgs.json())

    # Alice checks -> sweeps acked cloud frames (seq=0 and seq=1) and updates peer_acked_own_seq
    whisper_env["use_actor"]("alice", set_token=True)
    r_alice_chk = api_client.post(f"/api/whisper/channels/{ch_id}/check")
    assert r_alice_chk.status_code == 200
    assert r_alice_chk.json()["report"]["swept_acked_frames"] == 2
    assert r_alice_chk.json()["channel"]["peer_acked_own_seq"] == 1
    assert r_alice_chk.json()["channel"]["unacked_cloud_frames"] == 0
    assert whisper_env["store"].gists[alice_gist_id]["files"]["frames.jsonl"].strip() == "# fgw-v1"

    # Second check hits ETag 304
    r_alice_304 = api_client.post(f"/api/whisper/channels/{ch_id}/check")
    assert r_alice_304.status_code == 200
    assert r_alice_304.json()["report"]["not_modified"] is True

    # Sequence gap warning surfaced via channel detail & state
    ch_obj = whisper_state.require_channel(ch_id)
    ch_obj.append_event("sequence_gap_detected", expected_seq=2, observed_seq=5)
    whisper_state.save_channel(ch_obj)
    r_gap = api_client.get(f"/api/whisper/channels/{ch_id}")
    assert r_gap.status_code == 200
    assert r_gap.json()["channel"]["has_gap_warning"] is True
    assert any(a["event_type"] == "sequence_gap_detected" for a in r_gap.json()["security_alerts"])

    # --- Part C: Policy strict validation (AC-UI-09) ---
    r_pol_ok = api_client.put("/api/whisper/policy", json={"read": "ask", "change": "deny"})
    assert r_pol_ok.status_code == 200
    assert r_pol_ok.json()["policy"] == {"read": "ask", "change": "deny"}

    r_pol_bad = api_client.put("/api/whisper/policy", json={"read": "bogus", "change": "allow"})
    assert r_pol_bad.status_code == 400
    assert r_pol_bad.json()["trouble"] == "refused"
    # Verify prior valid policy was NOT overwritten
    assert api_client.get("/api/whisper/state").json()["policy"] == {"read": "ask", "change": "deny"}

    # --- Part D: Close & destroy channel (AC-UI-10) ---
    r_close = api_client.post(f"/api/whisper/channels/{ch_id}/close")
    assert r_close.status_code == 200
    assert r_close.json()["channel"]["state"] == "closed"
    assert alice_gist_id in whisper_env["store"].deleted_gists
    _assert_no_secrets(r_close.json())

    # Closed channel rejects further send
    r_send_closed = api_client.post(
        f"/api/whisper/channels/{ch_id}/send",
        json={"text": "should fail"},
    )
    assert r_send_closed.status_code == 400
    assert r_send_closed.json()["trouble"] == "refused"


def test_error_mapping_covers_all_structured_trouble_codes() -> None:
    """Section 4.3: Verify deterministic HTTP status & `trouble` enum mapping."""
    cases = [
        (WhisperAuthRequiredError("need auth"), 401, "auth_required", None),
        (WhisperAuthError("bad token"), 401, "auth_invalid", None),
        (WhisperPermissionError("no gist scope"), 403, "permission_denied", None),
        (WhisperRateLimitError("rate limited"), 429, "rate_limited", None),
        (WhisperGistNotFoundError("missing gist"), 404, "gist_not_found", None),
        (WhisperNetworkError("timeout"), 503, "network_error", None),
        (
            WhisperCryptoError("expired", error_code="invite_expired"),
            400,
            "crypto_error",
            "invite_expired",
        ),
        (WhisperRefusedError("refused"), 400, "refused", None),
    ]
    for err, status, trouble, code in cases:
        exc = whisper_routes._to_http_error(err)
        assert exc.status_code == status
        assert exc.payload["trouble"] == trouble
        assert exc.payload["detail"] == str(err)
        if code:
            assert exc.payload["error_code"] == code
        else:
            assert "error_code" not in exc.payload
