"""Comprehensive backend tests for Track 1:
- Ontology v1.3.0 four admission gates
- 5-harness clean-env official subscription probing (all 7 states & edge cases)
- Daily model ranking engine, streaming probes, LKG recovery, concurrency lock, 05:30 schedule
- Settings REST API & WebSocket broadcasts
- Employee <=550-token context injection & clone routing guards / session-scoped isolation
- `frago model-ranking` CLI commands
"""

from __future__ import annotations

import asyncio
import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner
from fastapi import FastAPI
from fastapi.testclient import TestClient

from frago.init import profile_manager as pm
from frago.init import subscription_probe as sp
from frago.init.profile_manager import (
    KIND_ENDPOINT,
    KIND_WORKBUDDY,
    OFFICIAL_ID,
    APIProfile,
    ProfileChannel,
    ProfileStore,
)
from frago.ontology import (
    AGENT_CAPABILITY_MATRIX,
    AGENT_ORTHOGONAL_FACETS,
    ActionContractError,
    FivePillarShadowProjector,
    OntologyIntrospector,
    ProjectionValidationError,
    build_dispatch_employee_clone_with_routing_contract,
    build_probe_harness_subscription_contract,
    build_refresh_model_ranking_snapshot_contract,
    derive_harness_binding_mode,
    ontological_action,
)
from frago.ranking import (
    MODEL_RANKING_CRON,
    MODEL_RANKING_SCHEDULE_NAME,
    RefreshAlreadyRunningError,
    compute_cost_score,
    ensure_model_ranking_schedule,
    load_latest_snapshot,
    refresh_model_ranking,
)
from frago.ranking.store import (
    latest_snapshot_path,
    reset_in_memory_revisions_for_test,
    save_snapshot,
    try_acquire_refresh_lock,
)


@pytest.fixture(autouse=True)
def _isolate_frago_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("FRAGO_HOME", str(tmp_path))
    monkeypatch.setenv("FRAGO_EMPLOYEES_DIR", str(tmp_path / "employees"))
    monkeypatch.delenv("FRAGO_EMPLOYEE_ID", raising=False)
    monkeypatch.delenv("FRAGO_CLONE_DEPTH", raising=False)
    monkeypatch.setattr(pm, "PROFILES_PATH", tmp_path / "profiles.json")
    reset_in_memory_revisions_for_test()
    return tmp_path


# ============================================================================
# 1. Ontology v1.3.0 Four Admission Gates
# ============================================================================


class TestOntologyV130FourGates:
    def test_gate1_schema_version_and_integrity(self) -> None:
        insp = OntologyIntrospector()
        assert insp.schema["ontology_version"] == "1.3.1"
        assert insp.validate_schema_integrity() == []
        assert "subscription_probe" in AGENT_ORTHOGONAL_FACETS
        for kernel in ("claude", "agy", "codex", "opencode", "coreagent"):
            assert "subscription_probe" in AGENT_CAPABILITY_MATRIX[kernel]
        assert AGENT_CAPABILITY_MATRIX["coreagent"]["subscription_probe"] == "unsupported"
        for cid in (
            "HarnessSubscriptionState",
            "HarnessQuotaStatus",
            "RuntimeQuotaSignal",
            "ModelRoutingModeState",
            "ModelCandidateEvaluation",
            "ModelRankingRefreshProcess",
            "ModelRankingSnapshot",
        ):
            assert insp.get_domain_class(cid) is not None

    def test_gate2_zero_intrusion_shadow_projection_and_invariants(self) -> None:
        proj = FivePillarShadowProjector()
        sub_proj = proj.project_harness_subscription(
            {
                "agent_type": "claude",
                "subscription_status": "subscribed",
                "has_official_subscription": True,
            }
        )
        assert sub_proj.state.value == "subscribed"

        # coreagent cannot be subscribed
        with pytest.raises(ProjectionValidationError):
            proj.project_harness_subscription(
                {
                    "agent_type": "coreagent",
                    "subscription_status": "subscribed",
                    "has_official_subscription": True,
                }
            )

        # Non-subscribed official model MUST NOT enter active items[]
        with pytest.raises(ProjectionValidationError, match="Non-subscribed official harness"):
            proj.project_model_ranking_snapshot(
                {
                    "snapshot_date": "2026-12-19",
                    "status": "completed",
                    "harness_subscriptions": [
                        {
                            "agent_type": "codex",
                            "subscription_status": "api_key_only",
                            "has_official_subscription": False,
                        }
                    ],
                    "items": [
                        {
                            "source_kind": "official_subscription",
                            "primary_harness": "codex",
                            "model_id": "gpt-5-codex",
                            "health_status": "verified",
                        }
                    ],
                    "unavailable_items": [],
                }
            )

        # Orthogonal binding mode decision tree
        assert derive_harness_binding_mode("subscribed", "official") == "official_subscription"
        assert derive_harness_binding_mode("api_key_only", "official") == "official_unverified_or_missing"
        assert derive_harness_binding_mode("probe_timeout", "official") == "official_unverified_or_missing"
        assert derive_harness_binding_mode("subscribed", "prof-1") == "profile_api"

    def test_gate3_kinetic_action_contracts_block_violations(self) -> None:
        probe_contract = build_probe_harness_subscription_contract()

        @ontological_action(probe_contract)
        def _fake_probe(
            agent_kernel_id: str,
            probe_command: str,
            clean_env_verified: bool,
            timeout_ms: int,
            exit_code: int | None,
            parsed_state: str,
            probed_at: str,
        ) -> dict[str, Any]:
            return {
                "subscription_status": parsed_state,
                "has_official_subscription": parsed_state == "subscribed",
            }

        # Non-zero exit code CANNOT produce subscribed
        with pytest.raises(ActionContractError):
            _fake_probe("claude", "claude auth status --json", True, 5000, 1, "subscribed", "2026-12-19T05:30:00+08:00")

        # Dirty env rejected
        with pytest.raises(ActionContractError):
            _fake_probe("claude", "claude auth status --json", False, 5000, 0, "subscribed", "2026-12-19T05:30:00+08:00")

        # Refresh contract blocks budget > 64 and active_run_exists=True
        refresh_contract = build_refresh_model_ranking_snapshot_contract()

        @ontological_action(refresh_contract)
        def _fake_refresh(
            run_id: str,
            trigger_source: str,
            include_endpoint_probe: bool,
            probe_budget_max_tokens: int,
            active_run_exists: bool,
        ) -> dict[str, Any]:
            return {"snapshot_date": "2026-12-19", "items": [], "unavailable_items": []}

        with pytest.raises(ActionContractError):
            _fake_refresh("r1", "schedule", True, 128, False)
        with pytest.raises(ActionContractError):
            _fake_refresh("r1", "schedule", True, 32, True)

        # Clone routing contract blocks coreagent+official and depth>=1
        clone_contract = build_dispatch_employee_clone_with_routing_contract()

        @ontological_action(clone_contract)
        def _fake_clone(
            caller_session_id: str,
            employee_id: str,
            caller_role_type: str,
            caller_clone_depth: int,
            target_harness: str,
            target_profile_id: str | None,
            target_model: str | None,
            harness_subscription_state: str | None,
            profile_channel_compatible: bool,
        ) -> dict[str, Any]:
            return {"routing_validated": True}

        with pytest.raises(ActionContractError):
            _fake_clone("s1", "frago-developer", "execution", 0, "coreagent", "official", None, "probe_unsupported", True)
        with pytest.raises(ActionContractError):
            _fake_clone("s1", "frago-developer", "execution", 1, "claude", "official", None, "subscribed", True)


# ============================================================================
# 2. 5-Harness Clean-Env Official Subscription Probe
# ============================================================================


class TestHarnessSubscriptionProbe:
    def test_clean_env_strips_third_party_overrides_and_preserves_proxy(self) -> None:
        dirty = {
            "PATH": "/usr/bin",
            "HOME": "/Users/test",
            "HTTPS_PROXY": "http://127.0.0.1:7890",
            "ANTHROPIC_BASE_URL": "http://127.0.0.1:8080",
            "ANTHROPIC_API_KEY": "sk-ant-secret123456789012345",
            "OPENAI_API_KEY": "sk-proj-secret123456789012345",
            "OPENCODE_CONFIG_CONTENT": '{"provider":{}}',
            "GEMINI_API_KEY": "AIzaSyDummyKeyValue12345678901234567890",
            "FRAGO_PROFILE_ID": "abc123",
            "FRAGO_PROFILE_NAME": "custom",
        }
        cleaned = sp.build_clean_probe_env(dirty)
        assert sp.is_clean_probe_env(cleaned) is True
        assert cleaned["PATH"] == "/usr/bin"
        assert cleaned["HTTPS_PROXY"] == "http://127.0.0.1:7890"
        for stripped in (
            "ANTHROPIC_BASE_URL",
            "ANTHROPIC_API_KEY",
            "OPENAI_API_KEY",
            "OPENCODE_CONFIG_CONTENT",
            "GEMINI_API_KEY",
            "FRAGO_PROFILE_ID",
            "FRAGO_PROFILE_NAME",
        ):
            assert stripped not in cleaned

    def test_claude_all_states_oauth_expired_apikey_unlogged_garbage_timeout(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from frago.ontology import runtime as onto_runtime

        # Default WP-0 killswitch blocks probing claude outright without spawning subprocess
        with pytest.raises(ValueError, match="temporarily disabled"):
            sp.probe_single_harness("claude")

        # When rollback disables the killswitch, all 6 claude parser states remain intact
        monkeypatch.setattr(onto_runtime, "DISABLED_AGENT_KERNELS", frozenset())
        monkeypatch.setattr(sp, "_locate_harness", lambda h: "/usr/local/bin/claude")

        # 1. Valid OAuth firstParty -> subscribed
        monkeypatch.setattr(
            sp,
            "_run_probe_subprocess",
            lambda cmd, env, timeout_ms: (
                0,
                json.dumps({"loggedIn": True, "authMethod": "oauth_token", "apiProvider": "firstParty", "loginExpiresAt": None}),
                "",
                140,
                False,
            ),
        )
        res = sp.probe_single_harness("claude")
        assert res["subscription_status"] == "subscribed"
        assert res["has_official_subscription"] is True
        assert res["official_models_count"] > 0

        # 2. Expired OAuth token -> unsubscribed
        past = (datetime.now(UTC) - timedelta(hours=2)).isoformat()
        monkeypatch.setattr(
            sp,
            "_run_probe_subprocess",
            lambda cmd, env, timeout_ms: (
                0,
                json.dumps({"loggedIn": True, "authMethod": "oauth_token", "apiProvider": "firstParty", "loginExpiresAt": past}),
                "",
                120,
                False,
            ),
        )
        res_exp = sp.probe_single_harness("claude")
        assert res_exp["subscription_status"] == "unsubscribed"
        assert res_exp["has_official_subscription"] is False

        # 3. API Key only -> api_key_only
        monkeypatch.setattr(
            sp,
            "_run_probe_subprocess",
            lambda cmd, env, timeout_ms: (
                0,
                json.dumps({"loggedIn": True, "authMethod": "api_key", "apiProvider": "firstParty"}),
                "",
                110,
                False,
            ),
        )
        res_key = sp.probe_single_harness("claude")
        assert res_key["subscription_status"] == "api_key_only"
        assert res_key["has_official_subscription"] is False

        # 4. Non-JSON garbage -> probe_error (never subscribed)
        monkeypatch.setattr(
            sp,
            "_run_probe_subprocess",
            lambda cmd, env, timeout_ms: (0, "<<<corrupted binary garbage>>>", "", 95, False),
        )
        res_bad = sp.probe_single_harness("claude")
        assert res_bad["subscription_status"] == "probe_error"
        assert res_bad["has_official_subscription"] is False

        # 5. Timeout -> probe_timeout + preserves last_verified_state
        monkeypatch.setattr(
            sp,
            "_run_probe_subprocess",
            lambda cmd, env, timeout_ms: (None, "", "", 5000, True),
        )
        res_to = sp.probe_single_harness(
            "claude",
            previous_record={"subscription_status": "subscribed", "probed_at": "2026-12-18T05:30:00+08:00"},
        )
        assert res_to["subscription_status"] == "probe_timeout"
        assert res_to["has_official_subscription"] is False
        assert res_to["last_verified_state"] == "subscribed"

        # 6. Not installed -> not_installed
        monkeypatch.setattr(sp, "_locate_harness", lambda h: None)
        res_ni = sp.probe_single_harness("claude")
        assert res_ni["subscription_status"] == "not_installed"
        assert res_ni["installed"] is False

    def test_agy_timeout_20s_and_usage_quota_plus_models(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert sp.HARNESS_PROBE_TIMEOUT_MS["agy"] == 20_000
        monkeypatch.setattr(sp, "_locate_harness", lambda h: "/Users/test/.local/bin/agy")

        seen_timeouts: list[int] = []
        usage_payload = {
            "status": "SUCCESS",
            "command": {
                "name": "usage",
                "data": {
                    "groups": [
                        {
                            "name": "Gemini Models",
                            "buckets": [
                                {"id": "gemini-weekly", "remaining_fraction": 0.15, "reset_time": "2026-12-20T01:00:00Z"},
                                {"id": "gemini-5h", "remaining_fraction": 0.90},
                            ],
                        },
                        {
                            "name": "Claude and GPT models",
                            "buckets": [{"id": "3p-weekly", "remaining_fraction": 0.95}],
                        },
                    ]
                },
            },
        }
        models_tsv = "gemini-4-neon-high\tGemini Neon (High)\nclaude-opus-5-5-high\tClaude Opus 5.5 (High)\n"

        def _fake_run(cmd, env, timeout_ms):
            seen_timeouts.append(timeout_ms)
            assert sp.is_clean_probe_env(env)
            if "usage" in cmd:
                return 0, json.dumps(usage_payload), "", 9200, False
            return 0, models_tsv, "", 8400, False

        monkeypatch.setattr(sp, "_run_probe_subprocess", _fake_run)
        res = sp.probe_single_harness("agy")
        assert seen_timeouts == [20_000, 20_000]
        assert res["subscription_status"] == "subscribed"
        assert res["has_official_subscription"] is True
        assert res["official_models_count"] == 2
        assert len(res["quota_groups"]) == 2
        assert res["quota_groups"][0]["weekly_remaining_pct"] == 15

        # Verify agy.py _list_native_models uses timeout=20 (fixed from 5s)
        from frago.agent_driver.drivers import agy as agy_driver

        captured_timeout: dict[str, Any] = {}

        def _fake_subprocess_run(cmd, **kwargs):
            captured_timeout["timeout"] = kwargs.get("timeout")
            return subprocess.CompletedProcess(cmd, 0, stdout=models_tsv, stderr="")

        monkeypatch.setattr(agy_driver, "_locate", lambda: "/usr/local/bin/agy")
        monkeypatch.setattr(agy_driver.subprocess, "run", _fake_subprocess_run)
        parsed_models = agy_driver._list_native_models()
        assert captured_timeout["timeout"] == 20
        assert len(parsed_models) == 2

    def test_codex_reads_stderr_and_separates_api_key_from_chatgpt(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sp, "_locate_harness", lambda h: "/opt/homebrew/bin/codex")

        # 1. API Key printed to STDERR -> api_key_only (NOT subscribed)
        monkeypatch.setattr(
            sp,
            "_run_probe_subprocess",
            lambda cmd, env, timeout_ms: (0, "", "Logged in using an API key - sk-****1234\n", 130, False),
        )
        res_key = sp.probe_single_harness("codex")
        assert res_key["subscription_status"] == "api_key_only"
        assert res_key["has_official_subscription"] is False
        assert res_key["official_models_count"] == 0

        # 2. ChatGPT official subscription on STDERR -> subscribed
        monkeypatch.setattr(
            sp,
            "_run_probe_subprocess",
            lambda cmd, env, timeout_ms: (0, "", "Logged in using ChatGPT\n", 125, False),
        )
        monkeypatch.setattr(
            sp, "_get_codex_official_models", lambda: [{"id": "gpt-5-codex", "label": "GPT-5 Codex"}]
        )
        res_sub = sp.probe_single_harness("codex")
        assert res_sub["subscription_status"] == "subscribed"
        assert res_sub["has_official_subscription"] is True
        assert res_sub["official_models_count"] == 1

    def test_opencode_api_key_only_with_free_tier_and_coreagent_unsupported(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sp, "_locate_harness", lambda h: f"/usr/local/bin/{h}")

        auth_table = (
            "Provider         AuthType  Status\n"
            "DeepSeek         API key   stored\n"
            "OpenRouter       API key   stored\n"
        )
        models_out = "opencode/qwen-free\nopencode/glm-free\nfrago-profile/custom\n"

        def _fake_oc(cmd, env, timeout_ms):
            if "auth" in cmd:
                return 0, auth_table, "", 1100, False
            return 0, models_out, "", 550, False

        monkeypatch.setattr(sp, "_run_probe_subprocess", _fake_oc)
        oc = sp.probe_single_harness("opencode")
        assert oc["subscription_status"] == "api_key_only"
        assert oc["has_official_subscription"] is False
        assert oc["free_tier_models_count"] == 2

        ca = sp.probe_single_harness("coreagent")
        assert ca["subscription_status"] == "probe_unsupported"
        assert ca["has_official_subscription"] is False


# ============================================================================
# 3. Daily Model Ranking Engine, Probes, LKG, Concurrency Lock, Schedule
# ============================================================================


def _make_fake_subs(
    *,
    agy_subscribed: bool = True,
    agy_gemini_pct: int = 15,
    claude_subscribed: bool = False,
) -> list[dict[str, Any]]:
    now = "2026-12-19T05:30:00+08:00"
    return [
        {
            "agent_type": "coreagent",
            "display_name": "CoreAgent",
            "installed": True,
            "supports_native_login": False,
            "subscription_capability": "unsupported",
            "subscription_status": "probe_unsupported",
            "has_official_subscription": False,
            "binding_mode": "profile_api",
            "bound_profile_id": "p-fast",
            "bound_profile_name": "Fast DeepSeek",
            "probe_command": "frago-core --version",
            "probe_exit_code": 0,
            "probe_latency_ms": 5,
            "probed_at": now,
            "account_summary": "内置内核",
            "quota_groups": [],
            "official_models_count": 0,
            "official_models": [],
            "official_models_sample": [],
            "free_tier_models_count": 0,
            "free_tier_models": [],
            "diagnostic_note": None,
        },
        {
            "agent_type": "claude",
            "display_name": "Claude Code",
            "installed": True,
            "supports_native_login": True,
            "subscription_capability": "native",
            "subscription_status": "subscribed" if claude_subscribed else "unsubscribed",
            "has_official_subscription": claude_subscribed,
            "binding_mode": "official_subscription" if claude_subscribed else "official_unverified_or_missing",
            "bound_profile_id": "official",
            "bound_profile_name": "Official subscription",
            "probe_command": "claude auth status --json",
            "probe_exit_code": 0 if claude_subscribed else 1,
            "probe_latency_ms": 150,
            "probed_at": now,
            "account_summary": "官方 OAuth" if claude_subscribed else "未登录",
            "quota_groups": [],
            "official_models_count": 1 if claude_subscribed else 0,
            "official_models": [{"id": "claude-opus-4-6", "label": "Claude Opus 4.6"}] if claude_subscribed else [],
            "official_models_sample": [{"id": "claude-opus-4-6", "label": "Claude Opus 4.6"}] if claude_subscribed else [],
            "free_tier_models_count": 0,
            "free_tier_models": [],
            "diagnostic_note": None,
        },
        {
            "agent_type": "codex",
            "display_name": "Codex CLI",
            "installed": True,
            "supports_native_login": True,
            "subscription_capability": "adapted",
            "subscription_status": "api_key_only",
            "has_official_subscription": False,
            "binding_mode": "official_unverified_or_missing",
            "bound_profile_id": "official",
            "bound_profile_name": "Official subscription",
            "probe_command": "codex login status",
            "probe_exit_code": 0,
            "probe_latency_ms": 130,
            "probed_at": now,
            "account_summary": "仅 API Key",
            "quota_groups": [],
            "official_models_count": 0,
            "official_models": [],
            "official_models_sample": [],
            "free_tier_models_count": 0,
            "free_tier_models": [],
            "diagnostic_note": "api_key_only",
        },
        {
            "agent_type": "opencode",
            "display_name": "opencode",
            "installed": True,
            "supports_native_login": True,
            "subscription_capability": "adapted",
            "subscription_status": "api_key_only",
            "has_official_subscription": False,
            "binding_mode": "profile_api",
            "bound_profile_id": "p-fast",
            "bound_profile_name": "Fast DeepSeek",
            "probe_command": "opencode auth list",
            "probe_exit_code": 0,
            "probe_latency_ms": 900,
            "probed_at": now,
            "account_summary": "仅 API Key",
            "quota_groups": [],
            "official_models_count": 0,
            "official_models": [],
            "official_models_sample": [],
            "free_tier_models_count": 0,
            "free_tier_models": [],
            "diagnostic_note": None,
        },
        {
            "agent_type": "agy",
            "display_name": "Antigravity CLI",
            "installed": True,
            "supports_native_login": True,
            "subscription_capability": "native",
            "subscription_status": "subscribed" if agy_subscribed else "probe_timeout",
            "has_official_subscription": agy_subscribed,
            "binding_mode": "official_subscription" if agy_subscribed else "official_unverified_or_missing",
            "bound_profile_id": "official",
            "bound_profile_name": "Official subscription",
            "probe_command": "agy usage --json",
            "probe_exit_code": 0 if agy_subscribed else None,
            "probe_latency_ms": 9100,
            "probed_at": now,
            "account_summary": "Antigravity 官方账号已登录" if agy_subscribed else "探测超时",
            "quota_groups": [
                {"group_name": "Gemini Models", "weekly_remaining_pct": agy_gemini_pct},
                {"group_name": "Claude and GPT models", "weekly_remaining_pct": 100},
            ] if agy_subscribed else [],
            "official_models_count": 2 if agy_subscribed else 0,
            "official_models": (
                [
                    {"id": "gemini-4-carbon-medium", "label": "Gemini Carbon (Medium)"},
                    {"id": "claude-opus-5-5-high", "label": "Claude Opus 5.5 (High)"},
                ]
                if agy_subscribed
                else []
            ),
            "official_models_sample": [],
            "free_tier_models_count": 0,
            "free_tier_models": [],
            "diagnostic_note": None,
        },
    ]


class TestDailyModelRankingEngine:
    def test_zero_config_fresh_machine_produces_valid_empty_snapshot(self) -> None:
        empty_store = ProfileStore(profiles=[])
        snap = refresh_model_ranking(
            trigger_source="schedule",
            include_endpoint_probe=False,
            store=empty_store,
            subscription_prober=lambda **kw: _make_fake_subs(agy_subscribed=False, claude_subscribed=False),
        )
        assert snap["items"] == []
        assert snap["guidance"]
        assert len(snap["unavailable_items"]) == 3  # 3 active external harnesses unavailable (claude disabled)
        assert load_latest_snapshot() is not None

    def test_exclusions_429_timeout_isolation_agy_quota_penalty_and_zero_secrets(self) -> None:
        raw_secret = "sk-ant-realSuperSecretKey1234567890ABCDEF"
        store = ProfileStore(
            asr_profile_id="p-asr",
            profiles=[
                APIProfile(
                    id="p-fast",
                    name="Fast DeepSeek",
                    kind=KIND_ENDPOINT,
                    endpoint_type="custom",
                    url="https://api.example.com",
                    api_key=raw_secret,
                    default_model="deepseek/deepseek-v4.1-flash",
                ),
                APIProfile(
                    id="p-429",
                    name="RateLimited Profile",
                    kind=KIND_ENDPOINT,
                    endpoint_type="custom",
                    url="https://rl.example.com",
                    api_key="sk-ant-rateLimitedKey1234567890ABCDEF",
                    default_model="glm-5.3-flash",
                ),
                APIProfile(
                    id="p-dead",
                    name="Timeout Profile",
                    kind=KIND_ENDPOINT,
                    endpoint_type="custom",
                    url="https://dead.example.com",
                    api_key="sk-ant-deadEndpointKey1234567890ABCDEF",
                    default_model="qwen3.8-flash",
                ),
                APIProfile(
                    id="p-nokey",
                    name="Missing Key Profile",
                    kind=KIND_ENDPOINT,
                    endpoint_type="custom",
                    url="https://nokey.example.com",
                    api_key="",
                    default_model="deepseek-chat",
                ),
                APIProfile(
                    id="p-asr",
                    name="Whisper ASR",
                    kind=KIND_ENDPOINT,
                    endpoint_type="custom",
                    url="https://asr.example.com",
                    api_key="sk-ant-asrSecretKey1234567890ABCDEF",
                    default_model="whisper-large-v3",
                ),
                APIProfile(
                    id="p-wb",
                    name="Old WorkBuddy",
                    kind=KIND_WORKBUDDY,
                    endpoint_type="custom",
                    default_model="claude-sonnet-4-6",
                ),
            ],
        )

        async def _fake_endpoint_probe(**kw):
            model = kw["default_model"]
            if "deepseek" in model:
                return {"health_status": "verified", "ttft_ms": 350, "tps": 110.0, "error_code": None, "error_message": None}
            if "glm" in model:
                return {"health_status": "degraded", "ttft_ms": 1200, "tps": None, "error_code": "rate_limited", "error_message": "HTTP 429 rate limited"}
            return {"health_status": "unreachable", "ttft_ms": None, "tps": None, "error_code": "network_error", "error_message": f"timeout with {raw_secret}"}

        snap = refresh_model_ranking(
            trigger_source="schedule",
            include_endpoint_probe=True,
            store=store,
            subscription_prober=lambda **kw: _make_fake_subs(agy_subscribed=True, agy_gemini_pct=15),
            endpoint_prober=_fake_endpoint_probe,
        )

        # 1. Zero plaintext secret anywhere on disk
        raw_disk_text = latest_snapshot_path().read_text(encoding="utf-8")
        assert raw_secret not in raw_disk_text
        assert "sk-ant-rateLimitedKey" not in raw_disk_text

        # 2. Exclusions verified: ASR, retired workbuddy, no_key, unsubscribed harnesses
        active_ids = {it["profile_id"] for it in snap["items"]}
        assert "p-asr" not in active_ids
        assert "p-wb" not in active_ids
        assert "p-nokey" not in active_ids
        unavail_codes = {u["unavailable_reason_code"] for u in snap["unavailable_items"]}
        assert {"asr_excluded", "retired", "no_key", "api_key_only"}.issubset(unavail_codes)

        # 3. Single-endpoint 429 / timeout isolated: verified models still ranked on top
        by_key = {it["candidate_key"]: it for it in snap["items"]}
        assert by_key["profile:p-fast:deepseek/deepseek-v4.1-flash"]["health_status"] == "verified"
        assert by_key["profile:p-fast:deepseek/deepseek-v4.1-flash"]["api_key_masked"] == "sk-a****CDEF"
        assert by_key["profile:p-fast:deepseek/deepseek-v4.1-flash"]["supports_vision"] is False
        assert by_key["profile:p-429:glm-5.3-flash"]["health_status"] == "degraded"
        assert by_key["profile:p-dead:qwen3.8-flash"]["health_status"] == "unreachable"
        assert by_key["profile:p-dead:qwen3.8-flash"]["efficiency_score"] == 0.0

        # 4. agy weekly quota < 20% dynamically penalized (0.65x) vs >= 20%
        gemini_item = by_key["official:agy:gemini-4-carbon-medium"]
        opus_item = by_key["official:agy:claude-opus-5-5-high"]
        assert gemini_item["quota_remaining_pct"] == 15
        assert gemini_item["cost_score"] == compute_cost_score("subscription", quota_remaining_pct=15)
        assert gemini_item["cost_score"] < opus_item["cost_score"]
        assert opus_item["supports_vision"] is True
        assert set(opus_item["capability_breakdown"].keys()) == {"coding", "reasoning", "tool_use", "long_context"}

    def test_profile_only_and_official_only_modes(self) -> None:
        # Profile only (no official subscriptions)
        prof_store = ProfileStore(
            profiles=[
                APIProfile(
                    id="p1",
                    name="Only API",
                    kind=KIND_ENDPOINT,
                    endpoint_type="custom",
                    url="https://api.example.com",
                    api_key="sk-ant-onlyApiProfileKey12345678",
                    default_model="deepseek-v4",
                )
            ]
        )
        s1 = refresh_model_ranking(
            include_endpoint_probe=False,
            store=prof_store,
            subscription_prober=lambda **kw: _make_fake_subs(agy_subscribed=False, claude_subscribed=False),
        )
        assert len(s1["items"]) == 1
        assert s1["items"][0]["source_kind"] == "profile_api"

        # Official only (no API profiles): claude excluded by WP-0, agy official 2 models active
        s2 = refresh_model_ranking(
            include_endpoint_probe=False,
            store=ProfileStore(profiles=[]),
            subscription_prober=lambda **kw: _make_fake_subs(agy_subscribed=True, claude_subscribed=True),
        )
        assert len(s2["items"]) == 2
        assert all(it["source_kind"] == "official_subscription" for it in s2["items"])

    def test_concurrency_lock_failure_preserves_lkg_and_corrupted_file_recovers_lkg(self) -> None:
        # Seed a good snapshot (writes both latest.json and latest.json.lkg)
        good = refresh_model_ranking(
            include_endpoint_probe=False,
            store=ProfileStore(profiles=[]),
            subscription_prober=lambda **kw: _make_fake_subs(agy_subscribed=True),
        )
        assert len(good["items"]) == 2

        # 1. Concurrency lock blocks overlapping refresh
        with try_acquire_refresh_lock(timeout_s=0.5) as locked:
            assert locked is True
            with pytest.raises(RefreshAlreadyRunningError):
                refresh_model_ranking(
                    include_endpoint_probe=False,
                    store=ProfileStore(profiles=[]),
                    subscription_prober=lambda **kw: _make_fake_subs(agy_subscribed=True),
                )

        # 2. Refresh failure preserves previous valid snapshot intact
        def _boom(**kw):
            raise RuntimeError("simulated probe crash")

        with pytest.raises(RuntimeError, match="simulated probe crash"):
            refresh_model_ranking(
                include_endpoint_probe=False,
                store=ProfileStore(profiles=[]),
                subscription_prober=_boom,
            )
        preserved = load_latest_snapshot()
        assert preserved is not None
        assert len(preserved["items"]) == 2

        # 3. Corrupted latest.json automatically falls back to latest.json.lkg
        # Save a second time so .lkg definitely contains the valid snapshot
        save_snapshot(preserved, write_history=False)
        latest_snapshot_path().write_text("{corrupted json!!!", encoding="utf-8")
        recovered = load_latest_snapshot()
        assert recovered is not None
        assert len(recovered["items"]) == 2

    def test_daily_0530_schedule_registration_is_idempotent_and_zero_token(self) -> None:
        schedules: list[dict[str, Any]] = []

        def _add(**kw):
            rec = {"id": f"sch_{len(schedules) + 1}", "kind": "command", **kw}
            schedules.append(rec)
            return rec

        r1 = ensure_model_ranking_schedule(add_schedule=_add, list_schedules=lambda: schedules)
        assert r1["created"] is True
        assert r1["cron"] == MODEL_RANKING_CRON == "30 5 * * *"
        assert schedules[0]["name"] == MODEL_RANKING_SCHEDULE_NAME
        assert schedules[0]["command"] == "frago model-ranking refresh --scheduled"

        # Second call is idempotent
        r2 = ensure_model_ranking_schedule(add_schedule=_add, list_schedules=lambda: schedules)
        assert r2["created"] is False
        assert len(schedules) == 1


# ============================================================================
# 4. Settings REST API & WebSocket Broadcasts
# ============================================================================


class TestSettingsModelRankingRestApi:
    def _build_client(self) -> TestClient:
        from frago.server.routes.settings import router as settings_router

        app = FastAPI()
        app.include_router(settings_router, prefix="/api")
        return TestClient(app)

    def test_connections_subscriptions_rankings_and_monotonic_rev_with_ws(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from frago.server import websocket as ws_mod

        broadcasts: list[dict[str, Any]] = []

        async def _capture_broadcast(msg: dict[str, Any]) -> None:
            broadcasts.append(msg)

        monkeypatch.setattr(ws_mod.manager, "broadcast", _capture_broadcast)

        store = ProfileStore(
            profiles=[
                APIProfile(
                    id="p-api",
                    name="OpenRouter DS",
                    kind=KIND_ENDPOINT,
                    endpoint_type="custom",
                    url="https://openrouter.ai/api",
                    api_key="sk-or-v1-secretkey1234567890abcd",
                    default_model="deepseek/deepseek-v4.1-flash",
                )
            ]
        )
        pm.save_profiles(store)
        refresh_model_ranking(
            include_endpoint_probe=False,
            store=store,
            subscription_prober=lambda **kw: _make_fake_subs(agy_subscribed=True),
        )

        client = self._build_client()

        # 1. GET /api/settings/connections has lightweight subscription without running subprocess
        with patch.object(sp, "probe_single_harness", side_effect=AssertionError("must not probe on GET")):
            r_conn = client.get("/api/settings/connections")
        assert r_conn.status_code == 200
        h_rows = r_conn.json()["harnesses"]
        agy_row = next(h for h in h_rows if h["agent_type"] == "agy")
        assert agy_row["subscription"]["subscription_status"] == "subscribed"
        assert agy_row["subscription"]["has_official_subscription"] is True

        # 2. GET /api/settings/harnesses/subscriptions
        r_sub = client.get("/api/settings/harnesses/subscriptions")
        assert r_sub.status_code == 200
        sub_body = r_sub.json()
        assert sub_body["server_boot_id"]
        assert sub_body["probe_rev"] >= 1
        assert sub_body["never_probed"] is False
        assert len(sub_body["harnesses"]) == 4
        assert all(h["agent_type"] != "claude" for h in sub_body["harnesses"])

        # 3. GET /api/settings/model-rankings aligns frozen contract fields
        r_rank = client.get("/api/settings/model-rankings")
        assert r_rank.status_code == 200
        rank_body = r_rank.json()
        assert rank_body["server_boot_id"] == sub_body["server_boot_id"]
        assert rank_body["ranking_rev"] >= 1
        assert "best_efficiency" in rank_body["recommendations"]
        assert len(rank_body["unavailable_items"]) >= 2
        api_item = next(it for it in rank_body["items"] if it["profile_id"] == "p-api")
        assert api_item["api_key_masked"] == "sk-o****abcd"
        assert "supports_vision" in api_item
        assert "capability_breakdown" in api_item
        assert "sk-or-v1-secretkey" not in r_rank.text

        # 4. POST /api/settings/harnesses/subscriptions/refresh (wait=true single-harness retry bumps rev + WS)
        monkeypatch.setattr(
            "frago.ranking.engine.probe_all_harnesses",
            lambda harnesses=None, **kw: [
                s for s in _make_fake_subs(agy_subscribed=True, claude_subscribed=False)
                if not harnesses or s["agent_type"] in harnesses
            ],
        )
        r_sub_ref = client.post(
            "/api/settings/harnesses/subscriptions/refresh",
            json={"harnesses": ["agy"], "wait": True},
        )
        assert r_sub_ref.status_code == 200
        assert r_sub_ref.json()["probe_rev"] > sub_body["probe_rev"]
        ws_types = {m["type"] for m in broadcasts}
        assert ws_mod.MessageType.DATA_MODEL_RANKING_UPDATED in ws_types
        assert ws_mod.MessageType.DATA_HARNESS_SUBSCRIPTIONS_UPDATED in ws_types

        # 5. POST /api/settings/model-rankings/refresh returns 202 + run_id and status endpoint works
        r_ref = client.post(
            "/api/settings/model-rankings/refresh",
            json={"include_endpoint_probe": False},
        )
        assert r_ref.status_code == 202
        assert r_ref.json()["run_id"]

        r_st = client.get("/api/settings/model-rankings/status")
        assert r_st.status_code == 200
        assert r_st.json()["server_boot_id"] == sub_body["server_boot_id"]


# ============================================================================
# 5. Employee Context Injection (<=550 tokens) & Clone Routing / Isolation
# ============================================================================


class TestEmployeeContextAndCloneRouting:
    def test_context_injection_within_550_tokens_and_clone_block_compact(
        self, tmp_path: Path
    ) -> None:
        from frago.employee.service import (
            EMPLOYEE_RANKING_CONTEXT_MAX_TOKENS,
            EmployeeOntologyService,
            estimate_ranking_context_tokens,
            render_model_ranking_context_block,
        )

        # Populate many profiles to stress-test token budget clamp
        many_profiles = [
            APIProfile(
                id=f"prof-{i:02d}",
                name=f"Very Long Provider Name Number {i}",
                kind=KIND_ENDPOINT,
                endpoint_type="custom",
                url=f"https://p{i}.example.com",
                api_key=f"sk-ant-verySecretKeyNumber{i:02d}1234567890",
                default_model="deepseek/deepseek-v4.1-flash",
            )
            for i in range(15)
        ]
        store = ProfileStore(profiles=many_profiles)
        pm.save_profiles(store)
        refresh_model_ranking(
            include_endpoint_probe=False,
            store=store,
            subscription_prober=lambda **kw: _make_fake_subs(agy_subscribed=True, claude_subscribed=True),
        )

        full_block = render_model_ranking_context_block(
            slim_context=False, role_type="execution"
        )
        assert full_block
        assert estimate_ranking_context_tokens(full_block) <= EMPLOYEE_RANKING_CONTEXT_MAX_TOKENS
        assert "sk-ant-verySecretKey" not in full_block

        slim_block = render_model_ranking_context_block(
            slim_context=True, role_type="execution"
        )
        assert "\n" not in slim_block
        assert estimate_ranking_context_tokens(slim_block) <= 120

        # Depth=1 clone block includes harness/profile/model tags and excludes dispatch guide
        svc = EmployeeOntologyService()
        svc.hire(
            "dev-exec",
            title="Dev Exec",
            agent_kernel="agy",
            role_type="execution",
            description="Backend engineer",
        )
        clone_block = svc.build_clone_context_block(
            "dev-exec",
            parent_session_id="parent-001",
            label="task-1",
            harness="coreagent",
            profile="prof-01",
            model="deepseek/deepseek-v4.1-flash",
        )
        assert 'harness="coreagent"' in clone_block
        assert 'profile="prof-01"' in clone_block
        assert 'model="deepseek/deepseek-v4.1-flash"' in clone_block
        assert "分身路由：" not in clone_block

    def test_clone_routing_guards_and_precedence(self) -> None:
        from frago.employee.service import (
            CloneRoutingError,
            resolve_and_validate_clone_routing,
        )

        store = ProfileStore(
            worker_harness_profiles={"opencode": "p-worker"},
            profiles=[
                APIProfile(
                    id="p-anth-only",
                    name="Anthropic Only",
                    kind=KIND_ENDPOINT,
                    endpoint_type="custom",
                    url="https://anth.example.com",
                    api_key="sk-ant-anthOnlyKey1234567890",
                    default_model="deepseek/deepseek-v4.1-flash",
                ),
                APIProfile(
                    id="p-worker",
                    name="Worker Fast",
                    kind=KIND_ENDPOINT,
                    endpoint_type="custom",
                    url="https://worker.example.com",
                    api_key="sk-ant-workerFastKey1234567890",
                    default_model="deepseek/deepseek-v4.1-flash",
                ),
                APIProfile(
                    id="p-codex-ok",
                    name="Codex Responses",
                    kind=KIND_ENDPOINT,
                    endpoint_type="custom",
                    url="https://anth.example.com",
                    api_key="sk-ant-codexOkKey1234567890",
                    default_model="gpt-5-codex",
                    channels=[ProfileChannel(protocol="responses", url="https://resp.example.com/v1")],
                ),
            ],
        )
        pm.save_profiles(store)
        snap = refresh_model_ranking(
            include_endpoint_probe=False,
            store=store,
            subscription_prober=lambda **kw: _make_fake_subs(agy_subscribed=True, claude_subscribed=False),
        )

        # 1. coreagent + official -> blocked
        with pytest.raises(CloneRoutingError) as exc1:
            resolve_and_validate_clone_routing(
                caller_session_id="s1",
                employee_id="frago-developer",
                caller_role_type="execution",
                caller_clone_depth=0,
                target_harness="coreagent",
                requested_profile="official",
                store=store,
                ranking_snapshot=snap,
            )
        assert exc1.value.error_code == "COREAGENT_OFFICIAL_FORBIDDEN"

        # 2. Unsubscribed codex + official -> blocked; disabled claude -> blocked
        with pytest.raises(CloneRoutingError) as exc2:
            resolve_and_validate_clone_routing(
                caller_session_id="s1",
                employee_id="frago-developer",
                caller_role_type="execution",
                caller_clone_depth=0,
                target_harness="codex",
                requested_profile="official",
                store=store,
                ranking_snapshot=snap,
            )
        assert exc2.value.error_code == "HARNESS_UNSUBSCRIBED"
        with pytest.raises(CloneRoutingError) as exc_dis:
            resolve_and_validate_clone_routing(
                caller_session_id="s1",
                employee_id="frago-developer",
                caller_role_type="execution",
                caller_clone_depth=0,
                target_harness="claude",
                requested_profile="official",
                store=store,
                ranking_snapshot=snap,
            )
        assert exc_dis.value.error_code == "HARNESS_DISABLED"

        # 3. Subscribed agy + official -> allowed
        ok_agy = resolve_and_validate_clone_routing(
            caller_session_id="s1",
            employee_id="frago-developer",
            caller_role_type="execution",
            caller_clone_depth=0,
            target_harness="agy",
            requested_profile="official",
            explicit_model="claude-opus-5-5-high",
            store=store,
            ranking_snapshot=snap,
        )
        assert ok_agy["profile_id"] == OFFICIAL_ID
        assert ok_agy["model"] == "claude-opus-5-5-high"

        # 4. codex + profile lacking responses channel -> blocked
        with pytest.raises(CloneRoutingError) as exc4:
            resolve_and_validate_clone_routing(
                caller_session_id="s1",
                employee_id="frago-developer",
                caller_role_type="execution",
                caller_clone_depth=0,
                target_harness="codex",
                requested_profile="p-anth-only",
                store=store,
                ranking_snapshot=snap,
            )
        assert exc4.value.error_code == "PROFILE_CHANNEL_INCOMPATIBLE"

        # 5. Pure-text model + requires_vision=True -> blocked fail-fast
        with pytest.raises(CloneRoutingError) as exc5:
            resolve_and_validate_clone_routing(
                caller_session_id="s1",
                employee_id="frago-developer",
                caller_role_type="execution",
                caller_clone_depth=0,
                target_harness="coreagent",
                requested_profile="p-anth-only",
                requires_vision=True,
                store=store,
                ranking_snapshot=snap,
            )
        assert exc5.value.error_code == "VISION_UNSUPPORTED"

        # 6. Omitting --profile uses WORKER_ROLE binding; explicit --model wins highest priority
        default_res = resolve_and_validate_clone_routing(
            caller_session_id="s1",
            employee_id="frago-developer",
            caller_role_type="execution",
            caller_clone_depth=0,
            target_harness="opencode",
            requested_profile=None,
            explicit_model="deepseek-v4.1-flash-override",
            store=store,
            ranking_snapshot=snap,
        )
        assert default_res["profile_id"] == "p-worker"
        assert default_res["model"] == "deepseek-v4.1-flash-override"

    def test_clone_profile_injection_never_mutates_profiles_or_claude_settings(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from frago.cli import employee_commands as emp_cli

        fake_claude_settings = tmp_path / ".claude" / "settings.json"
        fake_claude_settings.parent.mkdir(parents=True)
        original_claude_bytes = json.dumps({"env": {"ANTHROPIC_BASE_URL": "https://original.example"}})
        fake_claude_settings.write_text(original_claude_bytes, encoding="utf-8")

        store = ProfileStore(
            profiles=[
                APIProfile(
                    id="p-sess",
                    name="Session Profile",
                    kind=KIND_ENDPOINT,
                    endpoint_type="custom",
                    url="https://session-only.example.com",
                    api_key="sk-ant-sessionOnlyKey1234567890",
                    default_model="deepseek/deepseek-v4.1-flash",
                )
            ]
        )
        pm.save_profiles(store)
        original_profiles_bytes = pm.PROFILES_PATH.read_bytes()

        captured: dict[str, Any] = {}

        class _FakeLauncher:
            def run(self, prompt, **kwargs):
                captured.update(kwargs)
                return MagicMock(status="ok", text="done", canonical_session_id="sess-xyz")

        monkeypatch.setattr("frago.agent_driver.SessionLauncher", _FakeLauncher)
        sid, status, text = emp_cli._run_agent_turn_for_employee(
            "opencode",
            "hello",
            cwd=str(tmp_path),
            employee_id="dev-exec",
            profile_id="p-sess",
            model="explicit-override-model",
            clone_depth=1,
        )
        assert status == "ok"
        assert text == "done"
        assert captured["model"] == "explicit-override-model"
        assert "OPENCODE_CONFIG_CONTENT" in captured["env"]
        assert "https://session-only.example.com" in captured["env"]["OPENCODE_CONFIG_CONTENT"]
        # Byte-for-byte zero mutation of global profiles.json and ~/.claude/settings.json
        assert pm.PROFILES_PATH.read_bytes() == original_profiles_bytes
        assert fake_claude_settings.read_text(encoding="utf-8") == original_claude_bytes


# ============================================================================
# 6. `frago model-ranking` CLI Commands
# ============================================================================


class TestModelRankingCli:
    def test_cli_list_recommend_subscriptions_status_refresh_json(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from frago.cli.model_ranking_commands import model_ranking_group

        store = ProfileStore(
            profiles=[
                APIProfile(
                    id="p-cli",
                    name="CLI DeepSeek",
                    kind=KIND_ENDPOINT,
                    endpoint_type="custom",
                    url="https://cli.example.com",
                    api_key="sk-ant-cliSecretKey1234567890abcd",
                    default_model="deepseek/deepseek-v4.1-flash",
                )
            ]
        )
        pm.save_profiles(store)
        monkeypatch.setattr(
            "frago.ranking.engine.probe_all_harnesses",
            lambda **kw: _make_fake_subs(agy_subscribed=True),
        )

        runner = CliRunner()
        r_ref = runner.invoke(model_ranking_group, ["refresh", "--no-endpoint-probe", "--json"])
        assert r_ref.exit_code == 0, r_ref.output
        ref_data = json.loads(r_ref.output)
        assert ref_data["snapshot_date"]

        r_list = runner.invoke(model_ranking_group, ["list", "--scene", "efficiency", "--json"])
        assert r_list.exit_code == 0
        list_data = json.loads(r_list.output)
        assert len(list_data["items"]) >= 3

        r_rec = runner.invoke(model_ranking_group, ["recommend", "--tier", "T3", "--vision", "--json"])
        assert r_rec.exit_code == 0
        rec_data = json.loads(r_rec.output)
        assert rec_data["recommendations"]
        assert all(it["supports_vision"] for it in rec_data["recommendations"])

        r_sub = runner.invoke(model_ranking_group, ["subscriptions", "--json"])
        assert r_sub.exit_code == 0
        assert len(json.loads(r_sub.output)["harnesses"]) == 4

        r_st = runner.invoke(model_ranking_group, ["status", "--json"])
        assert r_st.exit_code == 0
        assert json.loads(r_st.output)["has_snapshot"] is True

    def test_employee_clone_cli_end_to_end_guards_and_async_profile_passthrough(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from frago.cli.employee_commands import employee_group
        from frago.employee.service import EmployeeOntologyService
        from frago.session import async_dispatch as ad

        svc = EmployeeOntologyService()
        svc.hire(
            "frago-dev-exec",
            title="Dev Exec",
            agent_kernel="agy",
            role_type="execution",
            description="Backend engineer",
        )
        monkeypatch.setenv("FRAGO_EMPLOYEE_ID", "frago-dev-exec")
        monkeypatch.setenv("FRAGO_SESSION_ID", "parent-sess-999")

        store = ProfileStore(
            profiles=[
                APIProfile(
                    id="p-fast-1",
                    name="Fast DeepSeek",
                    kind=KIND_ENDPOINT,
                    endpoint_type="custom",
                    url="https://fast.example.com",
                    api_key="sk-ant-fastKey1234567890abcdef",
                    default_model="deepseek/deepseek-v4.1-flash",
                )
            ]
        )
        pm.save_profiles(store)
        refresh_model_ranking(
            include_endpoint_probe=False,
            store=store,
            subscription_prober=lambda **kw: _make_fake_subs(agy_subscribed=True, claude_subscribed=False),
        )

        # Allow explicit harness resolution without requiring local binaries installed
        monkeypatch.setattr(
            "frago.init.agent_core.enforce_role_kernel",
            lambda decision: decision.resolved_kernel or "coreagent",
        )

        runner = CliRunner()

        # 1. Conflicting --agent-type and --harness -> exit code 1
        r_conflict = runner.invoke(
            employee_group,
            ["clone", "do task", "--agent-type", "claude", "--harness", "coreagent"],
        )
        assert r_conflict.exit_code == 1

        # 2. coreagent + --profile official -> exit code 3 (fail-fast)
        r_ca_off = runner.invoke(
            employee_group,
            ["clone", "do task", "--harness", "coreagent", "--profile", "official", "--json"],
        )
        assert r_ca_off.exit_code == 3
        assert json.loads(r_ca_off.output)["error_code"] == "COREAGENT_OFFICIAL_FORBIDDEN"

        # 3. Unsubscribed codex + --profile official -> exit code 3; disabled claude -> exit code 2
        r_cx_off = runner.invoke(
            employee_group,
            ["clone", "do task", "--harness", "codex", "--profile", "official", "--json"],
        )
        assert r_cx_off.exit_code == 3
        assert json.loads(r_cx_off.output)["error_code"] == "HARNESS_UNSUBSCRIBED"

        r_cl_dis = runner.invoke(
            employee_group,
            ["clone", "do task", "--harness", "claude", "--profile", "official", "--json"],
        )
        assert r_cl_dis.exit_code == 2

        # 4. Pure-text model + --vision -> exit code 3
        r_vis = runner.invoke(
            employee_group,
            [
                "clone",
                "inspect ui screenshot",
                "--harness",
                "coreagent",
                "--profile",
                "p-fast-1",
                "--vision",
                "--json",
            ],
        )
        assert r_vis.exit_code == 3
        assert json.loads(r_vis.output)["error_code"] == "VISION_UNSUPPORTED"

        # 5. Valid clone with --harness coreagent --profile p-fast-1 --model override -> passes profile_id & model
        dispatched: dict[str, Any] = {}

        def _fake_dispatch(**kwargs):
            dispatched.update(kwargs)
            return ad.AsyncDispatchJob(
                job_id="disp-test-001",
                kind="clone",
                mode="clone",
                caller_session_id=kwargs["caller_session_id"],
                caller_employee_id=kwargs["employee_id"],
                caller_cwd=kwargs["caller_cwd"],
                employee_id=kwargs["employee_id"],
                target_session_id=kwargs["target_session_id"],
                target_name="t1",
                agent=kwargs["agent"],
                cwd=kwargs["cwd"],
                prompt=kwargs["prompt"],
                task_summary=kwargs["task_summary"],
                model=kwargs["model"],
                profile_id=kwargs["profile_id"],
                clone_depth=1,
            )

        monkeypatch.setattr(ad, "dispatch_employee_clone_async", _fake_dispatch)
        r_ok = runner.invoke(
            employee_group,
            [
                "clone",
                "audit routes",
                "--label",
                "audit-routes",
                "--harness",
                "coreagent",
                "--profile",
                "Fast DeepSeek",
                "--model",
                "deepseek-v4.1-flash-custom",
                "--callback-session",
                "parent-sess-999",
                "--json",
            ],
        )
        assert r_ok.exit_code == 0, r_ok.output
        assert dispatched["agent"] == "coreagent"
        assert dispatched["profile_id"] == "p-fast-1"
        assert dispatched["model"] == "deepseek-v4.1-flash-custom"

    def test_streaming_latency_probe_handles_sse_429_and_caps_max_tokens(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import httpx

        from frago.server.services.profile_test_service import (
            ERR_RATE_LIMITED,
            probe_endpoint_streaming_latency,
        )

        captured_payloads: list[dict[str, Any]] = []

        class _FakeStreamResp:
            def __init__(self, status_code: int, lines: list[str], body: bytes = b""):
                self.status_code = status_code
                self.headers = {"content-type": "text/event-stream"}
                self._lines = lines
                self._body = body

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def aread(self) -> bytes:
                return self._body

            async def aiter_lines(self):
                for ln in self._lines:
                    yield ln

        class _FakeClient:
            def __init__(self, resp):
                self._resp = resp

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def stream(self, method, url, headers=None, json=None):
                captured_payloads.append(dict(json or {}))
                return self._resp

        sse_lines = [
            'data: {"type":"content_block_delta","delta":{"text":"1 2 3 4 5"}}',
            'data: {"type":"message_delta","usage":{"output_tokens":20}}',
            "data: [DONE]",
        ]
        monkeypatch.setattr(
            httpx,
            "AsyncClient",
            lambda **kw: _FakeClient(_FakeStreamResp(200, sse_lines)),
        )
        ok_res = asyncio.run(
            probe_endpoint_streaming_latency(
                endpoint_type="custom",
                api_key="sk-ant-validTestKey1234567890",
                url="https://probe.example.com",
                default_model="deepseek-v4.1-flash",
                max_tokens=999,  # must be capped to 32
            )
        )
        assert ok_res["health_status"] == "verified"
        assert ok_res["ttft_ms"] >= 1
        assert ok_res["tps"] > 0
        assert captured_payloads[-1]["max_tokens"] == 32

        # HTTP 429 rate limit -> degraded (not unreachable)
        monkeypatch.setattr(
            httpx,
            "AsyncClient",
            lambda **kw: _FakeClient(
                _FakeStreamResp(429, [], body=b'{"error":{"message":"rate limit exceeded"}}')
            ),
        )
        rl_res = asyncio.run(
            probe_endpoint_streaming_latency(
                endpoint_type="custom",
                api_key="sk-ant-validTestKey1234567890",
                url="https://probe.example.com",
                default_model="deepseek-v4.1-flash",
            )
        )
        assert rl_res["health_status"] == "degraded"
        assert rl_res["error_code"] == ERR_RATE_LIMITED


# ============================================================================
# 7. QA Regression Fixes (QA-P1-04 / QA-P2-03 / QA-P2-01)
# ============================================================================


class TestQaAcceptanceRegressions:
    def test_is_snapshot_stale_detects_profiles_mtime_and_respects_frago_home(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """QA-P1-04 (B7/E3): stale=True whenever profiles.json (respecting FRAGO_HOME)
        is modified after snapshot generated_at, in addition to >24h age check.
        """
        import os

        from frago.cli.model_ranking_commands import model_ranking_group
        from frago.ranking.store import is_snapshot_stale, profiles_file_path
        from frago.server.routes.settings import router as settings_router

        assert profiles_file_path() == tmp_path / "profiles.json"

        # 1. Zero-config (no profiles.json): fresh snapshot is not stale
        snap_zero = refresh_model_ranking(
            include_endpoint_probe=False,
            store=ProfileStore(profiles=[]),
            subscription_prober=lambda **kw: _make_fake_subs(agy_subscribed=True),
        )
        assert not profiles_file_path().exists()
        assert is_snapshot_stale(snap_zero) is False

        # 2. Save profiles.json BEFORE refresh -> fresh snapshot is NOT stale
        initial_store = ProfileStore(
            profiles=[
                APIProfile(
                    id="p-initial",
                    name="Initial DeepSeek",
                    kind=KIND_ENDPOINT,
                    endpoint_type="custom",
                    url="https://initial.example.com",
                    api_key="sk-ant-initialKey1234567890abcd",
                    default_model="deepseek/deepseek-v4.1-flash",
                )
            ]
        )
        pm.save_profiles(initial_store)
        snap = refresh_model_ranking(
            include_endpoint_probe=False,
            store=initial_store,
            subscription_prober=lambda **kw: _make_fake_subs(agy_subscribed=True),
        )
        assert is_snapshot_stale(snap) is False

        # Verify CLI & REST both report stale=False right after refresh
        runner = CliRunner()
        r_list_fresh = runner.invoke(model_ranking_group, ["list", "--json"])
        assert r_list_fresh.exit_code == 0
        assert json.loads(r_list_fresh.output)["stale"] is False

        app = FastAPI()
        app.include_router(settings_router, prefix="/api")
        client = TestClient(app)
        assert client.get("/api/settings/model-rankings").json()["stale"] is False

        # 3. Mutate profiles.json AFTER snapshot (simulate adding/deleting a profile)
        updated_store = ProfileStore(
            profiles=[
                *initial_store.profiles,
                APIProfile(
                    id="p-added",
                    name="Added Provider",
                    kind=KIND_ENDPOINT,
                    endpoint_type="custom",
                    url="https://added.example.com",
                    api_key="sk-ant-addedKey1234567890abcdef",
                    default_model="glm-5.3-flash",
                ),
            ]
        )
        pm.save_profiles(updated_store)
        # Ensure mtime is strictly newer than generated_at even on coarse filesystems
        gen_ts = datetime.fromisoformat(snap["generated_at"]).timestamp()
        os.utime(profiles_file_path(), (gen_ts + 5.0, gen_ts + 5.0))

        assert is_snapshot_stale(snap) is True

        r_list_stale = runner.invoke(model_ranking_group, ["list", "--json"])
        assert r_list_stale.exit_code == 0
        assert json.loads(r_list_stale.output)["stale"] is True

        r_status_stale = runner.invoke(model_ranking_group, ["status", "--json"])
        assert r_status_stale.exit_code == 0
        assert json.loads(r_status_stale.output)["stale"] is True

        assert client.get("/api/settings/model-rankings").json()["stale"] is True

        # 4. Respect FRAGO_HOME isolation: pointing FRAGO_HOME to another dir without
        # a newer profiles.json flips stale back to False for the same fresh snapshot
        alt_home = tmp_path / "other-frago-home"
        alt_home.mkdir()
        monkeypatch.setenv("FRAGO_HOME", str(alt_home))
        assert profiles_file_path() == alt_home / "profiles.json"
        assert is_snapshot_stale(snap) is False

        # 5. Age >24h still marks snapshot stale even without profiles.json
        old_snap = {
            **snap,
            "generated_at": (datetime.now(UTC) - timedelta(hours=25)).isoformat(),
        }
        assert is_snapshot_stale(old_snap) is True

    def test_endpoint_probe_45s_total_wall_clock_budget_caps_slow_targets_to_unreachable(
        self,
    ) -> None:
        """QA-P2-03: outer total wall-clock budget (default 45s) prevents hung endpoints
        from stalling full refresh, preserves fast results, and marks unfinished targets unreachable.
        """
        import time

        from frago.ranking.engine import (
            ENDPOINT_PROBE_TOTAL_BUDGET_S,
            _probe_profile_candidates,
        )

        assert ENDPOINT_PROBE_TOTAL_BUDGET_S == 45.0

        fast_prof = APIProfile(
            id="p-fast-ok",
            name="Fast OK",
            kind=KIND_ENDPOINT,
            endpoint_type="custom",
            url="https://fast.example.com",
            api_key="sk-ant-fastOkKey1234567890abcdef",
            default_model="deepseek/deepseek-v4.1-flash",
        )
        hung_prof = APIProfile(
            id="p-hung-slow",
            name="Hung Slow",
            kind=KIND_ENDPOINT,
            endpoint_type="custom",
            url="https://hung.example.com",
            api_key="sk-ant-hungSlowKey1234567890abcd",
            default_model="glm-5.3-flash",
        )

        async def _mixed_prober(**kw: Any) -> dict[str, Any]:
            if "deepseek" in str(kw.get("default_model")):
                await asyncio.sleep(0.01)
                return {
                    "health_status": "verified",
                    "ttft_ms": 260,
                    "tps": 115.0,
                    "error_code": None,
                    "error_message": None,
                }
            # Simulate a stalled endpoint exceeding total wall-clock budget
            await asyncio.sleep(5.0)
            return {
                "health_status": "verified",
                "ttft_ms": 5000,
                "tps": 10.0,
                "error_code": None,
                "error_message": None,
            }

        started = time.monotonic()
        probe_map = asyncio.run(
            _probe_profile_candidates(
                [
                    (fast_prof, "anthropic", "deepseek/deepseek-v4.1-flash"),
                    (hung_prof, "anthropic", "glm-5.3-flash"),
                ],
                max_tokens=16,
                endpoint_prober=_mixed_prober,
                total_timeout_s=0.15,
            )
        )
        elapsed = time.monotonic() - started
        assert elapsed < 1.5
        assert probe_map[("p-fast-ok", "deepseek/deepseek-v4.1-flash")]["health_status"] == "verified"
        assert probe_map[("p-fast-ok", "deepseek/deepseek-v4.1-flash")]["ttft_ms"] == 260
        assert probe_map[("p-hung-slow", "glm-5.3-flash")]["health_status"] == "unreachable"
        assert probe_map[("p-hung-slow", "glm-5.3-flash")]["error_code"] == "probe_budget_exceeded"

        # End-to-end refresh_model_ranking completes cleanly with partial status
        snap = refresh_model_ranking(
            trigger_source="schedule",
            include_endpoint_probe=True,
            store=ProfileStore(profiles=[fast_prof, hung_prof]),
            subscription_prober=lambda **kw: _make_fake_subs(agy_subscribed=False, claude_subscribed=False),
            endpoint_prober=_mixed_prober,
            endpoint_probe_total_timeout_s=0.15,
        )
        assert snap["status"] == "partial"
        by_key = {it["candidate_key"]: it for it in snap["items"]}
        assert by_key["profile:p-fast-ok:deepseek/deepseek-v4.1-flash"]["health_status"] == "verified"
        assert by_key["profile:p-fast-ok:deepseek/deepseek-v4.1-flash"]["rank"] == 1
        assert by_key["profile:p-hung-slow:glm-5.3-flash"]["health_status"] == "unreachable"
        assert by_key["profile:p-hung-slow:glm-5.3-flash"]["efficiency_score"] == 0.0
        assert by_key["profile:p-hung-slow:glm-5.3-flash"]["error_code"] == "probe_budget_exceeded"

    def test_all_builtin_benchmarks_have_complete_4dim_capability_breakdown(self) -> None:
        """QA-P2-01: verify every built-in benchmark family and resolved candidate
        emits all 4 canonical capability_breakdown keys with non-blank integer scores.
        """
        from frago.ranking.benchmarks import (
            BUILTIN_BENCHMARKS_PATH,
            load_benchmark_table,
            resolve_model_benchmark,
        )

        expected_keys = {"coding", "reasoning", "tool_use", "long_context"}
        raw = json.loads(BUILTIN_BENCHMARKS_PATH.read_text(encoding="utf-8"))
        families = raw["families"]
        assert len(families) >= 20

        table = load_benchmark_table()
        assert set(table.keys()) == set(families.keys())

        for family_name, entry in families.items():
            raw_bd = entry.get("capability_breakdown")
            assert isinstance(raw_bd, dict), f"{family_name} missing capability_breakdown"
            assert set(raw_bd.keys()) == expected_keys, f"{family_name} keys mismatch: {raw_bd.keys()}"
            for k, val in raw_bd.items():
                assert isinstance(val, (int, float)) and not isinstance(val, bool), f"{family_name}.{k} invalid"
                assert 10 <= val <= 100, f"{family_name}.{k} out of range: {val}"

            resolved = resolve_model_benchmark(family_name, benchmark_table=table)
            bd = resolved["capability_breakdown"]
            assert set(bd.keys()) == expected_keys
            for val in bd.values():
                assert isinstance(val, int) and 10 <= val <= 100

        # Also verify unknown/estimated model fallback emits the exact 4 non-blank keys
        est = resolve_model_benchmark("vendor/custom-private-model-v9", benchmark_table=table)
        assert est["capability_source"] == "estimated"
        assert set(est["capability_breakdown"].keys()) == expected_keys
        for val in est["capability_breakdown"].values():
            assert isinstance(val, int) and 10 <= val <= 100
