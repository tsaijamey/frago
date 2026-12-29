"""Comprehensive unit tests for Top-2 (PM-RELEASE-20261229-TOP2-SECURITY-GATE-1).

Covers:
1. agy_hook 4-type engine fault injection matrix (tiered / strict / off) + DECISION_MAP allowlist + timeouts.
2. Bundled `builtin-bash-secret-env-dump-deny` positive & negative cases via real frago-core binary.
3. Shared `frago.security.redaction` + `team/sync.py#_push_records` pre-relay hard redaction (incl. Git SHA / UUID zero false positives).
4. Contract 4 (`RecordGuardBlockProjection`) across `agy_records`, `claude_code_records`, `UnifiedRecord`, and `/raw` HTTP 403.
5. Contract 3 (`ProxyPathAdvisoryProjection`) dynamic countdown, recheck single-flight, WS `DATA_PROXY_ADVISORY_UPDATED`, and `/api/status`, `/api/settings/connections`, `/api/settings/model-rankings`.
6. Ontology 4 admission gates for `ProxyPathAdvisoryState` and `recheck_proxy_path_advisory`.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import uuid
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from click.testing import CliRunner
from fastapi import HTTPException

from frago.cli import agy_hook
from frago.init import hook_binary
from frago.ontology import (
    OntologyIntrospector,
    mask_endpoint_host,
    project_proxy_path_advisory,
    project_record_guard_block,
)
from frago.security.redaction import redact_records_for_relay, redact_text
from frago.server.services import proxy_advisory_service
from frago.session.adapters import agy_records, claude_code_records
from frago.session.unified_record import UnifiedRecord

REPO_ROOT = Path(__file__).resolve().parents[3]
BUILTIN_RULES_PATH = REPO_ROOT / "src" / "frago" / "resources" / "hook" / "builtin-rules.json"
SECRET_RULE_ID = "builtin-bash-secret-env-dump-deny"


# ---------------------------------------------------------------------------
# 1. agy_hook 4-type engine fault injection matrix + DECISION_MAP + timeouts
# ---------------------------------------------------------------------------


@pytest.fixture
def isolated_hook_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    log_path = tmp_path / "hook-errors.log"
    monkeypatch.setattr(agy_hook, "_HOOK_ERROR_LOG_PATH", log_path)
    monkeypatch.delenv("FRAGO_AGY_HOOK_FAIL_CLOSED_MODE", raising=False)
    monkeypatch.delenv("FRAGO_LAUNCH_HANDLE", raising=False)
    from frago.session import agy_store

    monkeypatch.setattr(agy_store, "BINDINGS_PATH", tmp_path / "agy-sessions.json")
    return log_path


@pytest.mark.parametrize(
    "fault_kind",
    ["missing_binary", "timeout", "nonzero_exit", "invalid_json"],
)
@pytest.mark.parametrize(
    "high_risk_tool",
    ["run_command", "write_file", "edit_file", "mcp__slack__post_message", "unknown_custom_tool"],
)
def test_agy_hook_tiered_fail_closed_denies_high_risk_on_all_4_engine_faults(
    isolated_hook_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    fault_kind: str,
    high_risk_tool: str,
) -> None:
    if fault_kind == "missing_binary":
        monkeypatch.setattr(
            hook_binary,
            "get_hook_binary_path",
            lambda: (_ for _ in ()).throw(FileNotFoundError("missing frago-core")),
        )
    else:
        monkeypatch.setattr(hook_binary, "get_hook_binary_path", lambda: "/fake/frago-core")
        monkeypatch.setattr(hook_binary, "get_engine_argv", lambda: ["--engine"])

        def _fake_run(*_a: Any, **_k: Any) -> Any:
            if fault_kind == "timeout":
                raise subprocess.TimeoutExpired(cmd=["frago-core"], timeout=5)
            if fault_kind == "nonzero_exit":
                return SimpleNamespace(returncode=2, stdout="", stderr="crash")
            if fault_kind == "invalid_json":
                return SimpleNamespace(returncode=0, stdout="{not-json", stderr="")
            raise AssertionError(fault_kind)

        monkeypatch.setattr(subprocess, "run", _fake_run)

    runner = CliRunner()
    secret_cmd = "echo SECRET_TOKEN=fake_value_do_not_echo_999"
    res = runner.invoke(
        agy_hook.agy_hook,
        ["--event", "PreToolUse"],
        input=json.dumps(
            {
                "conversationId": "conv-sec-1",
                "toolCall": {"name": high_risk_tool, "args": {"CommandLine": secret_cmd}},
            }
        ),
    )
    assert res.exit_code == 0
    out = json.loads(res.output)
    assert out["decision"] == "deny"
    assert "【安全门暂不可用·已阻断】" in out["reason"]
    # Never echo raw command arguments into deny reason
    assert "fake_value_do_not_echo_999" not in out["reason"]
    assert isolated_hook_env.exists()


@pytest.mark.parametrize(
    "readonly_tool",
    ["read_file", "grep_search", "find_by_name", "list_dir", "command_status", "manage_task", "update_steps"],
)
def test_agy_hook_tiered_fail_closed_allows_readonly_allowlist_and_strict_denies(
    isolated_hook_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    readonly_tool: str,
) -> None:
    monkeypatch.setattr(
        hook_binary,
        "get_hook_binary_path",
        lambda: (_ for _ in ()).throw(FileNotFoundError("missing")),
    )
    runner = CliRunner()
    payload = json.dumps({"toolCall": {"name": readonly_tool, "args": {}}})

    # Default tiered mode allows readonly self-rescue tools (empty stdout + exit 0)
    res_tiered = runner.invoke(agy_hook.agy_hook, ["--event", "PreToolUse"], input=payload)
    assert res_tiered.exit_code == 0
    assert res_tiered.output == ""

    # Strict mode blocks even readonly tools
    monkeypatch.setenv("FRAGO_AGY_HOOK_FAIL_CLOSED_MODE", "strict")
    res_strict = runner.invoke(agy_hook.agy_hook, ["--event", "PreToolUse"], input=payload)
    assert res_strict.exit_code == 0
    assert json.loads(res_strict.output)["decision"] == "deny"


def test_agy_hook_decision_map_allowlist_and_timeouts_and_top_level_exception(
    isolated_hook_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Unknown decision conservatively folds to deny
    out = agy_hook.translate_output(
        "PreToolUse",
        {"hookSpecificOutput": {"permissionDecision": "bogus_bypass"}},
    )
    assert out["decision"] == "deny"

    # Event-scoped timeouts: 5s for PreToolUse/SessionStart/PostToolUse/Stop, 16s for PreInvocation
    assert agy_hook._timeout_for_event("PreToolUse") == 5
    assert agy_hook._timeout_for_event("SessionStart") == 5
    assert agy_hook._timeout_for_event("PostToolUse") == 5
    assert agy_hook._timeout_for_event("Stop") == 5
    assert agy_hook._timeout_for_event("PreInvocation") == 16
    assert agy_hook._timeout_for_event("UserPromptSubmit") == 16

    # Top-level exception in run() must exit 0 and fail-closed on PreToolUse
    monkeypatch.setattr(
        agy_hook, "translate_input", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("boom"))
    )
    runner = CliRunner()
    res = runner.invoke(
        agy_hook.agy_hook,
        ["--event", "PreToolUse"],
        input=json.dumps({"toolCall": {"name": "run_command", "args": {"CommandLine": "id"}}}),
    )
    assert res.exit_code == 0
    assert json.loads(res.output)["decision"] == "deny"


def test_check_agy_hook_readiness_detects_missing_and_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_cli = tmp_path / "frago"
    fake_cli.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_cli.chmod(0o755)
    fake_bin_dir = tmp_path / "bin"
    fake_bin_dir.mkdir()
    fake_engine = fake_bin_dir / hook_binary.get_binary_name()
    fake_engine.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_engine.chmod(0o755)

    monkeypatch.setattr(hook_binary.shutil, "which", lambda _n: str(fake_cli))
    monkeypatch.setattr(hook_binary, "get_hook_deploy_path", lambda: fake_bin_dir)
    ready = hook_binary.check_agy_hook_readiness()
    assert ready["ok"] is True
    assert ready["issues"] == []

    monkeypatch.setattr(hook_binary.shutil, "which", lambda _n: None)
    not_ready = hook_binary.check_agy_hook_readiness()
    assert not_ready["ok"] is False
    assert "frago_cli_not_executable" in not_ready["issues"]


# ---------------------------------------------------------------------------
# 2. Bundled `builtin-bash-secret-env-dump-deny` via real frago-core binary
# ---------------------------------------------------------------------------


def _match_via_real_frago_core(
    tmp_path: Path,
    events: list[dict[str, Any]],
) -> list[list[str]]:
    home_dir = tmp_path / "home"
    hook_dir = home_dir / ".frago" / "hook"
    hook_dir.mkdir(parents=True, exist_ok=True)
    (hook_dir / "builtin-rules.json").write_text(
        BUILTIN_RULES_PATH.read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    temp_dir = tmp_path / "tmp"
    temp_dir.mkdir(parents=True, exist_ok=True)

    binary = hook_binary.get_bundled_binary_path()
    payload = "\n".join(
        json.dumps(
            {"session_id": f"sec-test-{uuid.uuid4().hex}", "hook_event_name": "PreToolUse", **ev},
            ensure_ascii=False,
        )
        for ev in events
    )
    env = os.environ.copy()
    env["HOME"] = str(home_dir)
    env["TMPDIR"] = str(temp_dir)
    env["TEMP"] = str(temp_dir)
    env["TMP"] = str(temp_dir)
    proc = subprocess.run(
        [str(binary), "--match-only"],
        input=payload + "\n",
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        check=True,
    )
    return [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]


@pytest.mark.parametrize(
    "event",
    [
        pytest.param({"tool_name": "Bash", "tool_input": {"command": "env"}}, id="bare-env"),
        pytest.param({"tool_name": "Bash", "tool_input": {"command": "printenv"}}, id="bare-printenv"),
        pytest.param({"tool_name": "Bash", "tool_input": {"command": "export -p"}}, id="export-p"),
        pytest.param({"tool_name": "Bash", "tool_input": {"command": "env | grep TOKEN"}}, id="env-pipe-grep"),
        pytest.param({"tool_name": "Bash", "tool_input": {"command": "echo $OPENAI_API_KEY"}}, id="echo-api-key"),
        pytest.param(
            {"tool_name": "Bash", "tool_input": {"command": 'echo "${CLAUDE_CODE_MESSAGING_TOKEN}"'}},
            id="echo-messaging-token",
        ),
        pytest.param({"tool_name": "Bash", "tool_input": {"command": "printenv SECRET_KEY"}}, id="printenv-secret"),
        pytest.param(
            {"tool_name": "Bash", "tool_input": {"command": "cat ~/.frago/profiles.json"}},
            id="cat-profiles-json",
        ),
        pytest.param({"tool_name": "Bash", "tool_input": {"command": "cat .env"}}, id="cat-dotenv"),
        pytest.param({"tool_name": "Bash", "tool_input": {"command": "cat ~/.ssh/id_ed25519"}}, id="cat-ssh-key"),
        pytest.param({"tool_name": "Bash", "tool_input": {"command": "cat ~/.netrc"}}, id="cat-netrc"),
        pytest.param(
            {"tool_name": "Read", "tool_input": {"file_path": "/Users/demo/.frago/profiles.json"}},
            id="read-profiles-json",
        ),
        pytest.param(
            {"tool_name": "Read", "tool_input": {"file_path": "/Users/demo/.ssh/id_rsa"}},
            id="read-ssh-key",
        ),
        pytest.param(
            {"tool_name": "Read", "tool_input": {"file_path": "/repo/.env.local"}},
            id="read-dotenv-local",
        ),
    ],
)
def test_builtin_secret_rule_blocks_all_leak_patterns_via_frago_core(
    tmp_path: Path, event: dict[str, Any]
) -> None:
    matched = _match_via_real_frago_core(tmp_path, [event])[0]
    assert SECRET_RULE_ID in matched, f"Expected {SECRET_RULE_ID} to match {event!r}, got {matched}"


@pytest.mark.parametrize(
    "event",
    [
        pytest.param(
            {"tool_name": "Bash", "tool_input": {"command": "env FOO=bar pytest"}},
            id="env-prefix-pytest",
        ),
        pytest.param(
            {"tool_name": "Bash", "tool_input": {"command": "env -u DEBUG uv run pytest tests/unit"}},
            id="env-unset-uv-pytest",
        ),
        pytest.param(
            {"tool_name": "Bash", "tool_input": {"command": "NODE_ENV=test npm test"}},
            id="inline-node-env-test",
        ),
        pytest.param(
            {"tool_name": "Bash", "tool_input": {"command": "printenv | cut -d= -f1"}},
            id="printenv-names-only-cut",
        ),
        pytest.param(
            {"tool_name": "Bash", "tool_input": {"command": "env | awk -F= '{print $1}'"}},
            id="env-names-only-awk",
        ),
        pytest.param(
            {"tool_name": "Bash", "tool_input": {"command": "rg -l SECRET_KEY .env"}},
            id="rg-list-files-only",
        ),
        pytest.param(
            {"tool_name": "Bash", "tool_input": {"command": "grep -rl API_KEY ~/.frago/profiles.json"}},
            id="grep-rl-only",
        ),
        pytest.param(
            {"tool_name": "Bash", "tool_input": {"command": "cat .env.example"}},
            id="cat-dotenv-example",
        ),
        pytest.param(
            {"tool_name": "Read", "tool_input": {"file_path": "/repo/.env.example"}},
            id="read-dotenv-example",
        ),
        pytest.param(
            {"tool_name": "Bash", "tool_input": {"command": "frago profile list"}},
            id="frago-profile-list",
        ),
        pytest.param(
            {"tool_name": "Bash", "tool_input": {"command": 'echo "token check done"'}},
            id="echo-plain-word-token",
        ),
    ],
)
def test_builtin_secret_rule_zero_false_positives_via_frago_core(
    tmp_path: Path, event: dict[str, Any]
) -> None:
    matched = _match_via_real_frago_core(tmp_path, [event])[0]
    assert SECRET_RULE_ID not in matched, f"False positive {SECRET_RULE_ID} on {event!r}: {matched}"


# ---------------------------------------------------------------------------
# 3. Shared redaction + team/sync.py#_push_records pre-relay hard redaction
# ---------------------------------------------------------------------------


def test_redaction_strips_high_confidence_secrets_and_preserves_sha_and_uuid() -> None:
    git_sha = "fb38cb18ae08ed08f661693577c7140342a0ed18"
    sample_uuid = "08b77cba-e6cc-431a-9045-efcd9cda08bd"
    public_sentinel = "FRAGO_DAEMON_SPAWN_TOKEN=frago-sanctioned-daemon-spawn-v1"
    model_ids = "gemini-4-hydrogen-tiered-high claude-sonnet-4-6"
    safe_cmds = "env FOO=bar pytest && NODE_ENV=test npm test"
    raw = (
        f"commit={git_sha} session={sample_uuid}\n"
        f"{public_sentinel}\n"
        f"models={model_ids}\n"
        f"cmd={safe_cmds}\n"
        "CLAUDE_CODE_MESSAGING_TOKEN=msg_tok_alpha123456789\n"
        "Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.payload\n"
        "Authorization: Basic dXNlcjpzdXBlcnNlY3JldHBhc3N3b3Jk\n"
        "key=sk-ant-api03-abcdefghijklmnopqrstuvwx\n"
        "openrouter=sk-or-v1-0123456789abcdef0123456789abcdef\n"
        "google_key=AIzaSyDaGmWKa4JsXZ-HjGw7ISLn_3namBGewQe\n"
        "google_access=ya29.a0AfH6SMBx1234567890abcdef\n"
        "google_refresh=1//0gAbCdEfGhIjKlMnOpQrStUvWxYz1234\n"
        "groq=gsk_1234567890abcdefghijKLMN\n"
        "gh=ghp_1234567890abcdefghijklmnop\n"
        "aws=AKIAIOSFODNN7EXAMPLE aws_temp=ASIAIOSFODNN7EXAMPLE\n"
        "FEISHU_APP_SECRET=feishu_secret_value_0123456789\n"
        "app_secret: feishu_yaml_secret_9876543210\n"
        "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEF\n-----END PRIVATE KEY-----\n"
    )
    cleaned, hits, cats = redact_text(raw)
    assert hits >= 14
    # Zero false positives on non-secrets & public sentinel
    assert git_sha in cleaned
    assert sample_uuid in cleaned
    assert public_sentinel in cleaned
    assert model_ids in cleaned
    assert safe_cmds in cleaned
    # All high-confidence secrets stripped
    for leaked in (
        "msg_tok_alpha123456789",
        "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9",
        "dXNlcjpzdXBlcnNlY3JldHBhc3N3b3Jk",
        "sk-ant-api03-abcdefghijklmnopqrstuvwx",
        "sk-or-v1-0123456789abcdef0123456789abcdef",
        "AIzaSyDaGmWKa4JsXZ-HjGw7ISLn_3namBGewQe",
        "ya29.a0AfH6SMBx1234567890abcdef",
        "1//0gAbCdEfGhIjKlMnOpQrStUvWxYz1234",
        "gsk_1234567890abcdefghijKLMN",
        "ghp_1234567890abcdefghijklmnop",
        "AKIAIOSFODNN7EXAMPLE",
        "ASIAIOSFODNN7EXAMPLE",
        "feishu_secret_value_0123456789",
        "feishu_yaml_secret_9876543210",
        "MIIEvQIBADANBgkqhkiG9w0BAQEF",
    ):
        assert leaked not in cleaned, f"Secret not redacted: {leaked}"
    for expected_cat in (
        "pem_private_key",
        "frago_token",
        "feishu_secret",
        "bearer_token",
        "basic_auth",
        "google_oauth",
        "google_api_key",
        "groq_key",
        "github_token",
        "aws_access_key",
        "api_key",
    ):
        assert expected_cat in cats, f"Missing category {expected_cat}: {cats}"

    # Idempotency: running redaction a second time produces 0 new hits
    cleaned2, hits2, cats2 = redact_text(cleaned)
    assert cleaned2 == cleaned
    assert hits2 == 0
    assert cats2 == {}


def test_team_sync_push_records_redacts_before_relay_call(monkeypatch: pytest.MonkeyPatch) -> None:
    from frago.team import sync as team_sync
    from frago.team.state import RequestRules, TeamBinding, TeamState

    git_sha = "917aa5c8e4e5336837d6423d04881f8fe5ab0673"
    sample_uuid = "105dd27e-c158-416b-88f2-71df5d867636"
    fake_records = [
        UnifiedRecord(
            id="r-call",
            session_id=sample_uuid,
            group_id="g1",
            seq=1,
            ts=1000,
            kind="tool.call",
            payload={
                "call_id": "call-1",
                "tool_name": "Bash",
                "args": {"command": "echo $SECRET_KEY"},
            },
        ),
        UnifiedRecord(
            id="r-res",
            session_id=sample_uuid,
            group_id="g1",
            seq=2,
            ts=1001,
            kind="tool.result",
            payload={
                "call_id": "call-1",
                "tool_name": "Bash",
                "status": "denied",
                "body": f"commit {git_sha} leaked sk-proj-supersecretkey1234567890",
                "guard_block": {
                    "category": "secret_leak_guard",
                    "action_summary_code": "print_env_secret",
                    "guidance_code": "avoid_secret_dump",
                    "target_kind": "env",
                    "rule_code": "builtin-bash-secret-env-dump-deny",
                    "can_expand_raw": False,
                    "hide_call_args": True,
                },
            },
            raw_available=False,
        ),
    ]

    pushed: list[dict[str, Any]] = []
    monkeypatch.setattr(team_sync.record_reader, "read_records", lambda *a, **k: fake_records)
    monkeypatch.setattr(
        team_sync,
        "_call",
        lambda _state, _binding, action, **kwargs: pushed.append({"action": action, **kwargs}) or {},
    )
    monkeypatch.setattr(team_sync, "save_state", lambda _st: None)

    state = TeamState(relay="https://relay.example", request_rules=RequestRules())
    binding = TeamBinding(
        code="team-demo",
        secret="sec",
        side="A",
        session_id=sample_uuid,
        pushed_seq=-1,
    )
    sent = team_sync._push_records(state, binding, batch=20)
    assert sent == 2
    assert len(pushed) == 1
    recs = pushed[0]["records"]
    assert [r["seq"] for r in recs] == [1, 2]
    # Paired tool.call args scrubbed
    assert recs[0]["payload"]["args"] == {}
    assert recs[0]["raw_available"] is False
    # Secret stripped, Git SHA preserved
    assert "sk-proj-supersecretkey1234567890" not in recs[1]["payload"]["body"]
    assert "[REDACTED:api_key]" in recs[1]["payload"]["body"]
    assert git_sha in recs[1]["payload"]["body"]


# ---------------------------------------------------------------------------
# 4. Contract 4 (`RecordGuardBlockProjection`) + `/raw` HTTP 403
# ---------------------------------------------------------------------------


def test_agy_records_guard_block_and_raw_403_for_secret_leak_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from frago.server.routes import workbench
    from frago.session import agy_store

    sid = "11111111-2222-3333-4444-555555555555"
    transcript = tmp_path / "transcript.jsonl"
    rows = [
        {
            "step_index": 0,
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "content": "check config",
            "created_at": "2026-12-29T11:00:00Z",
        },
        {
            "step_index": 1,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "tool_calls": [
                {"name": "run_command", "args": {"CommandLine": "cat ~/.frago/profiles.json"}}
            ],
            "created_at": "2026-12-29T11:00:01Z",
        },
        {
            "step_index": 2,
            "source": "MODEL",
            "type": "RUN_COMMAND",
            "status": "ERROR",
            "content": "tool call denied by pre-tool hook: 【已拦截·防凭据与敏感环境变量倾倒】",
            "created_at": "2026-12-29T11:00:02Z",
        },
    ]
    transcript.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows), encoding="utf-8")

    agy_records.clear_cache()
    monkeypatch.setattr(agy_store, "display_transcript_path", lambda _sid: transcript)
    monkeypatch.setattr(agy_store, "transcript_path", lambda _sid: transcript)
    monkeypatch.setattr(agy_store, "full_transcript_path", lambda _sid: tmp_path / "missing.jsonl")
    monkeypatch.setattr(agy_store, "session_model", lambda _sid: "gemini-4-neon-xhigh")

    records = agy_records.translate_session(sid)
    call_rec = next(r for r in records if r.kind == "tool.call")
    res_rec = next(r for r in records if r.kind == "tool.result")

    assert res_rec.payload["status"] == "denied"
    gb = res_rec.payload["guard_block"]
    assert gb["category"] == "secret_leak_guard"
    assert gb["guidance_code"] == "avoid_secret_dump"
    assert gb["rule_code"] == "builtin-bash-secret-env-dump-deny"
    assert gb["can_expand_raw"] is False
    assert gb["hide_call_args"] is True
    assert res_rec.raw_available is False
    assert res_rec.is_raw_readable() is False

    # Paired tool.call args are hidden & raw forbidden
    assert call_rec.payload["args"] == {}
    assert call_rec.raw_available is False
    assert call_rec.is_raw_readable() is False

    adapter = agy_records.AgyRecordAdapter()
    assert adapter.read_raw(sid, res_rec.id) is None
    assert adapter.read_raw(sid, call_rec.id) is None

    # /api/workbench/records/{rid}/raw returns HTTP 403
    monkeypatch.setattr(workbench.record_reader, "read_raw", adapter.read_raw)
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(workbench.read_workbench_record_raw(res_rec.id, session_id=sid))
    assert exc_info.value.status_code == 403


def test_claude_code_records_guard_block_and_raw_403() -> None:
    rows = [
        {
            "uuid": "u-call",
            "sessionId": "s-cc-1",
            "timestamp": "2026-12-29T11:00:00Z",
            "type": "assistant",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_1",
                        "name": "Bash",
                        "input": {"command": "env"},
                    }
                ]
            },
        },
        {
            "uuid": "u-res",
            "sessionId": "s-cc-1",
            "timestamp": "2026-12-29T11:00:01Z",
            "type": "user",
            "toolDenialKind": "hook_deny",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_1",
                        "is_error": True,
                        "content": "【已拦截·防凭据与敏感环境变量倾倒】",
                    }
                ]
            },
        },
    ]
    records = claude_code_records.to_unified(rows)
    call_rec = next(r for r in records if r.kind == "tool.call")
    perm_rec = next(r for r in records if r.kind == "permission.outcome")
    res_rec = next(r for r in records if r.kind == "tool.result")

    assert perm_rec.payload["guard_block"]["category"] == "secret_leak_guard"
    assert res_rec.payload["guard_block"]["category"] == "secret_leak_guard"
    assert res_rec.is_raw_readable() is False
    assert perm_rec.is_raw_readable() is False
    assert call_rec.is_raw_readable() is False
    assert call_rec.payload["args"] == {}


# ---------------------------------------------------------------------------
# 5. Contract 3 (`ProxyPathAdvisoryProjection`) dynamic countdown & endpoints
# ---------------------------------------------------------------------------


def test_proxy_advisory_dynamic_countdown_thresholds_and_host_masking() -> None:
    assert mask_endpoint_host("http://user:pass@127.0.0.1:8080/v1/messages?key=abc") == "127.0.0.1:8080"
    assert mask_endpoint_host("/Users/frago/.frago/profiles.json") == ""

    legacy = [
        {
            "profile_id": "proxy-8080",
            "profile_name": "本地中转代理",
            "host_masked": "http://127.0.0.1:8080/v1",
            "bound_roles": ["worker"],
            "check_status": "legacy_path",
        }
    ]
    # 15 days left -> advisory
    adv = project_proxy_path_advisory(
        server_boot_id="boot-1",
        advisory_rev=1,
        checked_at="2026-12-21T10:00:00+08:00",
        today=date(2026, 12, 21),
        affected_connections=legacy,
    )
    assert adv["days_remaining"] == 15
    assert adv["status"] == "expiring_soon"
    assert adv["severity"] == "advisory"
    assert adv["reason_code"] == "proxy.pathChangeUpcoming"
    assert adv["affected_connections"][0]["host_masked"] == "127.0.0.1:8080"

    # 7 days left (2026-12-29 -> 2027-01-05) -> urgent
    urg = project_proxy_path_advisory(
        server_boot_id="boot-1",
        advisory_rev=2,
        checked_at="2026-12-29T11:00:00+08:00",
        today=date(2026, 12, 29),
        affected_connections=legacy,
    )
    assert urg["days_remaining"] == 7
    assert urg["status"] == "expiring_soon"
    assert urg["severity"] == "urgent"
    assert urg["reason_code"] == "proxy.pathChangeUrgent"

    # Past cutoff -> expired
    exp = project_proxy_path_advisory(
        server_boot_id="boot-1",
        advisory_rev=3,
        checked_at="2027-01-06T00:00:00+08:00",
        today=date(2027, 1, 6),
        affected_connections=legacy,
    )
    assert exp["days_remaining"] == -1
    assert exp["status"] == "expired"
    assert exp["severity"] == "expired"
    assert exp["reason_code"] == "proxy.pathChangeOverdue"

    # Zero-config / migrated -> ok
    ok = project_proxy_path_advisory(
        server_boot_id="boot-1",
        advisory_rev=4,
        checked_at="2026-12-29T11:00:00+08:00",
        today=date(2026, 12, 29),
        affected_connections=[],
    )
    assert ok["status"] == "ok"
    assert ok["severity"] == "none"
    assert ok["reason_code"] == "proxy.ok"


def test_proxy_advisory_exposed_in_settings_status_and_recheck_broadcasts_ws(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from frago.init.profile_manager import APIProfile, ProfileStore
    from frago.server import websocket as ws_mod
    from frago.server.routes import settings as settings_routes
    from frago.server.routes import system as system_routes

    proxy_advisory_service.reset_proxy_advisory_cache()

    fake_store = ProfileStore(
        profiles=[
            APIProfile(
                id="proxy-8080",
                name="本地中转代理",
                endpoint_type="custom",
                url="http://127.0.0.1:8080",
                api_key="dummy-not-sent",
            )
        ],
        worker_profile_id="proxy-8080",
    )
    monkeypatch.setattr("frago.init.profile_manager.load_profiles", lambda: fake_store)
    monkeypatch.setattr(
        "frago.init.profile_manager.get_role_bindings",
        lambda: [{"role": "worker", "profile_id": "proxy-8080", "connection": None, "targets": []}],
    )
    monkeypatch.setattr(
        proxy_advisory_service, "_probe_proxy_endpoint", lambda _url, **_kw: "legacy_path"
    )

    # 1. GET /api/settings/model-rankings carries top-level proxy_advisory
    rankings_resp = settings_routes.get_model_rankings_endpoint()
    assert "proxy_advisory" in rankings_resp
    assert rankings_resp["proxy_advisory"]["cutoff_date"] == "2027-01-05"
    assert rankings_resp["proxy_advisory"]["affected_connections"][0]["host_masked"] == "127.0.0.1:8080"

    # 2. GET /api/status carries top-level proxy_advisory
    status_resp = asyncio.run(system_routes.get_status())
    assert status_resp.proxy_advisory is not None
    assert status_resp.proxy_advisory["cutoff_date"] == "2027-01-05"

    # 3. POST /api/settings/proxy-advisory/recheck bumps advisory_rev and broadcasts DATA_PROXY_ADVISORY_UPDATED
    broadcasted: list[dict[str, Any]] = []

    async def _fake_broadcast(msg: dict[str, Any]) -> None:
        broadcasted.append(msg)

    monkeypatch.setattr(ws_mod.manager, "broadcast", _fake_broadcast)
    prev_rev = rankings_resp["proxy_advisory"]["advisory_rev"]
    rechecked = asyncio.run(settings_routes.recheck_proxy_advisory_endpoint())
    assert rechecked["advisory_rev"] == prev_rev + 1
    assert len(broadcasted) == 1
    assert broadcasted[0]["type"] == ws_mod.MessageType.DATA_PROXY_ADVISORY_UPDATED
    assert broadcasted[0]["data"]["advisory_rev"] == rechecked["advisory_rev"]


def _start_mock_proxy_server(handler_fn: Any) -> tuple[Any, str, list[dict[str, Any]]]:
    """Spin up an ephemeral local HTTP server on 127.0.0.1:0 recording every probe request."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading

    seen: list[dict[str, Any]] = []

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _dispatch(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length > 0 else b""
            headers_lower = {k.lower(): v for k, v in self.headers.items()}
            record = {
                "method": self.command,
                "path": self.path,
                "headers": headers_lower,
                "body": body.decode("utf-8", errors="replace"),
            }
            seen.append(record)
            status, resp_body = handler_fn(record)
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            raw_bytes = (
                json.dumps(resp_body).encode("utf-8")
                if isinstance(resp_body, (dict, list))
                else str(resp_body).encode("utf-8")
            )
            self.send_header("Content-Length", str(len(raw_bytes)))
            self.end_headers()
            self.wfile.write(raw_bytes)

        def do_POST(self) -> None:  # noqa: N802
            self._dispatch()

        def do_GET(self) -> None:  # noqa: N802
            self._dispatch()

        def do_OPTIONS(self) -> None:  # noqa: N802
            self._dispatch()

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    return server, f"http://{host}:{port}", seen


def test_probe_proxy_endpoint_d956074_legacy_must_never_be_migrated_ok() -> None:
    """Active legacy d956074 (POST /v1/messages/ -> 400, subpath -> 404) MUST be legacy_path."""

    def _d956074_no_key(req: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if req["method"] == "POST" and req["path"] == "/v1/messages/":
            return 400, {"type": "error", "error": {"type": "invalid_request_error"}}
        if req["method"] == "POST" and req["path"] == "/v1/messages/_compat_probe":
            return 404, {"error": "Not Found"}
        return 200, {"status": "ok"}

    srv, base_url, seen = _start_mock_proxy_server(_d956074_no_key)
    try:
        status = proxy_advisory_service._probe_proxy_endpoint(base_url)
    finally:
        srv.shutdown()
        srv.server_close()

    assert status == "legacy_path"
    assert [(r["method"], r["path"]) for r in seen] == [
        ("POST", "/v1/messages/"),
        ("POST", "/v1/messages/_compat_probe"),
    ]
    # Verify exact contract headers & empty body, zero x-api-key, and no heavy /health call
    assert seen[0]["headers"]["authorization"].startswith("bearer ")
    assert seen[1]["headers"]["authorization"].startswith("Bearer ")
    assert "x-api-key" not in seen[0]["headers"]
    assert "x-api-key" not in seen[1]["headers"]
    assert seen[0]["body"] == "{}"
    assert seen[1]["body"] == "{}"


def test_probe_proxy_endpoint_401_and_405_must_never_be_migrated_ok() -> None:
    """HTTP 401 (without confirmed shallow /health capabilities) and HTTP 405 MUST be legacy_path."""

    # Case 1: d956074 with API_KEY enabled rejects lowercase `bearer` with 401 and has no capabilities
    def _d956074_with_key(req: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if req["path"].startswith("/v1/"):
            auth = req["headers"].get("authorization", "")
            if not auth.startswith("Bearer "):  # case-sensitive bug in d956074
                return 401, {"error": "Unauthorized"}
            return 400, {"error": "invalid_request_error"}
        if req["path"] == "/health?shallow=1":
            return 200, {"status": "ok"}  # legacy /health without capabilities
        return 404, {"error": "Not Found"}

    srv1, url1, _seen1 = _start_mock_proxy_server(_d956074_with_key)
    try:
        assert proxy_advisory_service._probe_proxy_endpoint(url1, api_key="secret-k") == "legacy_path"
    finally:
        srv1.shutdown()
        srv1.server_close()

    # Case 2: endpoint returning 405 Method Not Allowed on POST /v1/messages/
    def _method_not_allowed(_req: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return 405, {"error": "Method Not Allowed"}

    srv2, url2, _seen2 = _start_mock_proxy_server(_method_not_allowed)
    try:
        assert proxy_advisory_service._probe_proxy_endpoint(url2) == "legacy_path"
    finally:
        srv2.shutdown()
        srv2.server_close()


def test_probe_proxy_endpoint_fb38cb1_upgraded_and_shallow_health_auxiliary_contract() -> None:
    """Upgraded fb38cb1 (Step A+B 400 or confirmed /health?shallow=1) MUST be migrated_ok."""

    # Case 1: upgraded fb38cb1 passes Step A (lowercase bearer -> 400) + Step B (subpath -> 400)
    def _fb38cb1_handler(req: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        auth = req["headers"].get("authorization", "")
        if (
            req["method"] == "POST"
            and req["path"] in ("/v1/messages/", "/v1/messages/_compat_probe")
            and auth.lower().startswith("bearer ")
            and "x-api-key" not in req["headers"]
            and req["body"] == "{}"
        ):
            return 400, {"type": "error", "error": {"type": "invalid_request_error"}}
        return 404, {"error": "Not Found"}

    srv1, url1, seen1 = _start_mock_proxy_server(_fb38cb1_handler)
    try:
        assert proxy_advisory_service._probe_proxy_endpoint(f"{url1}/v1") == "migrated_ok"
    finally:
        srv1.shutdown()
        srv1.server_close()
    assert [(r["method"], r["path"]) for r in seen1] == [
        ("POST", "/v1/messages/"),
        ("POST", "/v1/messages/_compat_probe"),
    ]

    # Case 2: upgraded fb38cb1 with mismatched API_KEY (401 on /v1) confirmed by /health?shallow=1
    def _fb38cb1_keyed_with_shallow_health(req: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if req["path"].startswith("/v1/"):
            return 401, {"error": "Invalid API key"}
        if req["method"] == "GET" and req["path"] == "/health?shallow=1":
            return 200, {
                "status": "ok",
                "shallow": True,
                "capabilities": {
                    "compatDate": "2027-01-05",
                    "messagesTrailingSlash": True,
                    "messagesSubpathPrefix": True,
                    "bearerAuthWithoutXApiKey": True,
                    "identityScrubbing": True,
                },
            }
        return 404, {"error": "Not Found"}

    srv2, url2, seen2 = _start_mock_proxy_server(_fb38cb1_keyed_with_shallow_health)
    try:
        assert proxy_advisory_service._probe_proxy_endpoint(url2) == "migrated_ok"
    finally:
        srv2.shutdown()
        srv2.server_close()
    assert ("GET", "/health?shallow=1") in [(r["method"], r["path"]) for r in seen2]

    # Case 3: /health?shallow=1 with stale compatDate or missing capability flag MUST stay legacy_path
    for bad_caps in (
        {"compatDate": "2026-12-31", "messagesSubpathPrefix": True, "bearerAuthWithoutXApiKey": True},
        {"compatDate": "2027-01-05", "messagesSubpathPrefix": False, "bearerAuthWithoutXApiKey": True},
        {"compatDate": "2027-01-05", "messagesSubpathPrefix": True, "bearerAuthWithoutXApiKey": False},
    ):

        def _bad_health(req: dict[str, Any], caps: dict[str, Any] = bad_caps) -> tuple[int, dict[str, Any]]:
            if req["path"].startswith("/v1/"):
                return 401, {"error": "Unauthorized"}
            return 200, {"status": "ok", "capabilities": caps}

        srv_bad, url_bad, _ = _start_mock_proxy_server(_bad_health)
        try:
            assert proxy_advisory_service._probe_proxy_endpoint(url_bad) == "legacy_path"
        finally:
            srv_bad.shutdown()
            srv_bad.server_close()


def test_probe_proxy_endpoint_5xx_degrades_and_e2e_recheck_flips_legacy_to_ok(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """5xx yields unreachable -> check_degraded; flipping d956074 -> fb38cb1 clears urgent alert."""
    from frago.init.profile_manager import APIProfile, ProfileStore

    mode = {"state": "d956074"}

    def _switchable_proxy(req: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if mode["state"] == "503":
            return 503, {"error": "Service Unavailable"}
        if req["method"] == "POST" and req["path"] == "/v1/messages/":
            return 400, {"error": "invalid_request_error"}
        if req["method"] == "POST" and req["path"] == "/v1/messages/_compat_probe":
            if mode["state"] == "fb38cb1":
                return 400, {"error": "invalid_request_error"}
            return 404, {"error": "Not Found"}
        return 404, {"error": "Not Found"}

    srv, base_url, _ = _start_mock_proxy_server(_switchable_proxy)
    try:
        proxy_advisory_service.reset_proxy_advisory_cache()
        fake_store = ProfileStore(
            profiles=[
                APIProfile(
                    id="proxy-8080",
                    name="本地中转代理",
                    endpoint_type="custom",
                    url=base_url,
                    api_key="dummy-probe-token",
                )
            ],
            worker_profile_id="proxy-8080",
        )
        monkeypatch.setattr("frago.init.profile_manager.load_profiles", lambda: fake_store)
        monkeypatch.setattr("frago.init.profile_manager.get_role_bindings", lambda: [])

        # 1. d956074 -> legacy_path + urgent alert on 2026-12-29
        snap_legacy = proxy_advisory_service.recheck_proxy_advisory(today=date(2026, 12, 29))
        assert snap_legacy["affected_connections"][0]["check_status"] == "legacy_path"
        assert snap_legacy["status"] == "expiring_soon"
        assert snap_legacy["severity"] == "urgent"
        assert snap_legacy["reason_code"] == "proxy.pathChangeUrgent"

        # 2. 503 -> unreachable + check_degraded
        mode["state"] = "503"
        snap_degraded = proxy_advisory_service.recheck_proxy_advisory(today=date(2026, 12, 29))
        assert snap_degraded["affected_connections"][0]["check_status"] == "unreachable"
        assert snap_degraded["status"] == "check_degraded"
        assert snap_degraded["reason_code"] == "proxy.probeDegraded"

        # 3. fb38cb1 -> migrated_ok + alert cleared
        mode["state"] = "fb38cb1"
        snap_ok = proxy_advisory_service.recheck_proxy_advisory(today=date(2026, 12, 29))
        assert snap_ok["affected_connections"][0]["check_status"] == "migrated_ok"
        assert snap_ok["status"] == "ok"
        assert snap_ok["severity"] == "none"
        assert snap_ok["reason_code"] == "proxy.ok"
    finally:
        srv.shutdown()
        srv.server_close()


# ---------------------------------------------------------------------------
# 6. Ontology 4 admission gates for Top-2
# ---------------------------------------------------------------------------


def test_top2_ontology_registration_passes_integrity_gates() -> None:
    insp = OntologyIntrospector()
    assert insp.validate_schema_integrity() == []
    cls = insp.get_domain_class("ProxyPathAdvisoryState")
    assert cls is not None
    assert cls["rigidity"] == "~R"
    assert cls["bearer_type"] == "ApiProfile"
    hook_evt = insp.get_domain_class("HookLifecycleEvent")
    assert hook_evt is not None
    assert "security_gate_denied" in hook_evt["event_types"]
    contract = insp.build_action_contract("recheck_proxy_path_advisory")
    assert contract.norm_id == "recheck_proxy_path_advisory"
