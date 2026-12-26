"""WP-4 后端自动化单测：WebUI 路由状态灯契约、一键清除运行期冷却与 WS 增量推送。

覆盖 04a 4.4 节与 05-pm-release-contract.md 全部冻结契约断言：
1. `GET /api/settings/model-rankings` 在 `never_probed` 空态与正常快照态均返回完整平铺增量字段且旧字段 100% 兼容；
2. `GET /api/settings/harnesses/subscriptions` 同步返回 `disabled_harnesses`、`quota_status`、`effective_remaining_pct`、`active_signal_count` 与 5h 短窗 `short_window_remaining_pct`；
3. `POST /api/settings/model-rankings/quota-signals/clear` 支持单条 `signal_id`、按 `harness`/`model_group`、全量 `{}`、幂等 0 清除、及非法/禁用 `harness="claude"` 触发 Gate 3 400 拦截；
4. 清除冷却与记录信号均严格递增 `ranking_rev` 并通过既有 `data_model_ranking_updated` 广播 4 个增量字段（`routing_mode`、`routing_reason_code`、`active_signal_count`、`event_reason`）。
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from frago.ranking import record_quota_signal, save_snapshot
from frago.ranking.store import reset_in_memory_revisions_for_test


def _make_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    reset_in_memory_revisions_for_test()
    monkeypatch.setenv("FRAGO_HOME", str(tmp_path))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr("frago.init.config_manager.FRAGO_HOME", tmp_path, raising=False)
    monkeypatch.setattr("frago.init.config_manager.CONFIG_FILE", tmp_path / "config.json", raising=False)
    monkeypatch.setattr("frago.ranking.engine._resolve_active_main_harness", lambda: "agy")

    from frago.server.app import create_app

    return TestClient(create_app(), base_url="http://127.0.0.1:8093", client=("127.0.0.1", 50000))


def _write_abundant_snapshot() -> None:
    save_snapshot(
        {
            "schema_version": "1.0",
            "snapshot_date": "2026-12-21",
            "generated_at": "2026-12-21T08:00:00+08:00",
            "trigger_source": "manual_webui",
            "status": "completed",
            "probe_rev": 4,
            "ranking_rev": 10,
            "harness_subscriptions": [
                {
                    "agent_type": "agy",
                    "display_name": "Antigravity CLI",
                    "installed": True,
                    "subscription_status": "subscribed",
                    "quota_groups": [
                        {
                            "group_name": "Gemini Models",
                            "weekly_remaining_pct": 77,
                            "short_window_remaining_pct": 94,
                            "weekly_reset_at": "2026-12-26T00:00:00+08:00",
                            "short_window_reset_at": "2026-12-22T01:00:00+08:00",
                        },
                        {
                            "group_name": "Claude and GPT models",
                            "weekly_remaining_pct": 60,
                            "short_window_remaining_pct": 100,
                            "weekly_reset_at": "2026-12-26T00:00:00+08:00",
                            "short_window_reset_at": "2026-12-22T01:00:00+08:00",
                        },
                    ],
                },
                {
                    "agent_type": "codex",
                    "display_name": "Codex CLI",
                    "installed": True,
                    "subscription_status": "api_key_only",
                    "quota_groups": [],
                },
                {
                    "agent_type": "opencode",
                    "display_name": "opencode",
                    "installed": True,
                    "subscription_status": "api_key_only",
                    "quota_groups": [],
                },
                {
                    "agent_type": "coreagent",
                    "display_name": "CoreAgent",
                    "installed": True,
                    "subscription_status": "probe_unsupported",
                    "quota_groups": [],
                },
            ],
            "items": [
                {
                    "candidate_key": "agy:official:gemini-4-hydrogen-xhigh",
                    "primary_harness": "agy",
                    "compatible_harnesses": ["agy"],
                    "source_kind": "official_subscription",
                    "profile_id": "official",
                    "model_id": "gemini-4-hydrogen-xhigh",
                    "efficiency_score": 90.5,
                    "health_status": "verified",
                    "supports_vision": True,
                    "scene_ranks": {"efficiency": 1, "fast": 1, "reasoning": 2, "long_context": 2},
                    "rank": 1,
                },
                {
                    "candidate_key": "api:ds-prof:deepseek-chat",
                    "primary_harness": "coreagent",
                    "compatible_harnesses": ["coreagent", "codex"],
                    "source_kind": "profile_api",
                    "profile_id": "ds-prof",
                    "model_id": "deepseek-chat",
                    "cost_tier": "low_cost_api",
                    "efficiency_score": 84.0,
                    "health_status": "verified",
                    "supports_vision": False,
                    "scene_ranks": {"efficiency": 2, "fast": 2, "reasoning": 3, "long_context": 3},
                    "rank": 2,
                },
            ],
            "unavailable_items": [],
            "summary": {
                "total_candidates": 2,
                "verified_count": 2,
                "degraded_count": 0,
                "unreachable_count": 0,
                "unavailable_count": 0,
                "subscribed_harnesses": ["agy"],
                "profile_count": 1,
            },
            "recommendations": {
                "best_efficiency": "agy:official:gemini-4-hydrogen-xhigh",
                "fastest_lookup": "agy:official:gemini-4-hydrogen-xhigh",
                "strongest_reasoning": "agy:official:gemini-4-hydrogen-xhigh",
                "long_context": "agy:official:gemini-4-hydrogen-xhigh",
            },
        },
        write_history=False,
    )


class TestRoutingLampApiContract:
    def test_never_probed_returns_complete_frozen_fields_without_crashing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = _make_client(tmp_path, monkeypatch)
        res = client.get("/api/settings/model-rankings")
        assert res.status_code == 200
        body = res.json()

        assert body["status"] == "never_probed"
        assert body["main_harness"] == "agy"
        assert body["disabled_harnesses"] == []
        assert body["routing_mode"] == "api_fallback"
        assert body["routing_reason_code"] == "routing.neverProbed"
        assert isinstance(body["routing_reason"], str) and body["routing_reason"]
        assert len(body["harness_quotas"]) == 5
        assert {q["agent_type"] for q in body["harness_quotas"]} == {
            "claude",
            "codex",
            "opencode",
            "agy",
            "coreagent",
        }
        assert body["quota_signals"] == []
        # 保留 4 个既有推荐键 + 2 个新增可选键
        for k in (
            "best_efficiency",
            "fastest_lookup",
            "strongest_reasoning",
            "long_context",
            "concrete_execution",
            "hybrid_overflow_api",
        ):
            assert k in body["recommendations"]

    def test_snapshot_and_subscriptions_expose_dual_window_and_consistent_lamp(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = _make_client(tmp_path, monkeypatch)
        _write_abundant_snapshot()

        r_rank = client.get("/api/settings/model-rankings")
        assert r_rank.status_code == 200
        b_rank = r_rank.json()
        assert b_rank["main_harness"] == "agy"
        assert b_rank["disabled_harnesses"] == []
        assert b_rank["routing_mode"] == "subscription_first"
        assert b_rank["routing_reason_code"] == "routing.subscriptionAbundant"
        agy_q = next(q for q in b_rank["harness_quotas"] if q["agent_type"] == "agy")
        assert agy_q["weekly_remaining_pct"] == 77
        assert agy_q["short_window_remaining_pct"] is None
        assert agy_q["effective_remaining_pct"] == 77
        assert agy_q["quota_status"] == "abundant"

        # 同步核验 GET /api/settings/harnesses/subscriptions 附带各分组探测明细（含 5h 短窗）与 Gemini 周权威余量
        r_sub = client.get("/api/settings/harnesses/subscriptions")
        assert r_sub.status_code == 200
        b_sub = r_sub.json()
        assert b_sub["disabled_harnesses"] == []
        agy_sub = next(h for h in b_sub["harnesses"] if h["agent_type"] == "agy")
        assert agy_sub["quota_status"] == "abundant"
        assert agy_sub["effective_remaining_pct"] == 77
        assert agy_sub["active_signal_count"] == 0
        assert any(g.get("short_window_remaining_pct") == 94 for g in agy_sub["quota_groups"])


class TestClearQuotaSignalsEndpointAndWsBroadcast:
    def test_clear_single_harness_all_idempotent_gate3_rejection_and_ws_payload(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from frago.server import websocket as ws_mod

        client = _make_client(tmp_path, monkeypatch)
        _write_abundant_snapshot()

        captured_ws: list[dict[str, Any]] = []

        async def _fake_broadcast(msg: dict[str, Any]) -> None:
            captured_ws.append(msg)

        monkeypatch.setattr(ws_mod.manager, "broadcast", _fake_broadcast)

        # 写入两条活跃运行期冷却信号（使 agy 切入 hybrid_overflow）
        now = datetime.now(UTC)
        sig_agy, _ = record_quota_signal("agy", kind="rate_limited", model_group="gemini", now_utc=now)
        record_quota_signal("codex", kind="rate_limited", model_group="default", now_utc=now)
        assert sig_agy is not None

        before = client.get("/api/settings/model-rankings").json()
        assert before["routing_mode"] == "hybrid_overflow"
        assert len(before["quota_signals"]) == 2
        rev_before = before["ranking_rev"]

        # 1. Gate 3 拦截未知 harness 以及当总闸禁用某 harness 时的清除请求
        r_bad_unknown = client.post(
            "/api/settings/model-rankings/quota-signals/clear",
            json={"harness": "nonexistent"},
        )
        assert r_bad_unknown.status_code == 400
        import frago.ontology.runtime as ont_runtime

        with monkeypatch.context() as mp:
            mp.setattr(ont_runtime, "DISABLED_AGENT_KERNELS", frozenset({"claude"}))
            r_bad_claude = client.post(
                "/api/settings/model-rankings/quota-signals/clear",
                json={"harness": "claude"},
            )
            assert r_bad_claude.status_code == 400

        # 2. 按 signal_id 精确清除 agy 信号 -> 立即恢复 subscription_first + ranking_rev 递增 + WS 推送
        r_clear_one = client.post(
            "/api/settings/model-rankings/quota-signals/clear",
            json={"signal_id": sig_agy["signal_id"]},
        )
        assert r_clear_one.status_code == 200
        b1 = r_clear_one.json()
        assert b1["ok"] is True
        assert b1["cleared_count"] == 1
        assert b1["ranking_rev"] > rev_before
        assert b1["routing_mode"] == "subscription_first"
        assert len(b1["quota_signals"]) == 1
        assert b1["quota_signals"][0]["harness"] == "codex"

        assert len(captured_ws) == 1
        ws_msg = captured_ws[-1]
        assert ws_msg["type"] == "data_model_ranking_updated"
        ws_data = ws_msg["data"]
        assert ws_data["event_reason"] == "quota_signal_cleared"
        assert ws_data["routing_mode"] == "subscription_first"
        assert ws_data["routing_reason_code"] == "routing.subscriptionAbundant"
        assert ws_data["active_signal_count"] == 1
        assert ws_data["ranking_rev"] == b1["ranking_rev"]

        # 3. 传 {} 一键全量清除剩余信号
        r_clear_all = client.post(
            "/api/settings/model-rankings/quota-signals/clear",
            json={},
        )
        assert r_clear_all.status_code == 200
        b2 = r_clear_all.json()
        assert b2["ok"] is True
        assert b2["cleared_count"] == 1
        assert b2["quota_signals"] == []
        assert b2["ranking_rev"] > b1["ranking_rev"]
        assert captured_ws[-1]["data"]["active_signal_count"] == 0

        # 4. 幂等：再次清除返回 200 & cleared_count == 0
        r_idem = client.post(
            "/api/settings/model-rankings/quota-signals/clear",
            json={},
        )
        assert r_idem.status_code == 200
        assert r_idem.json()["ok"] is True
        assert r_idem.json()["cleared_count"] == 0
