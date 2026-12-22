"""WP-2 自动化单测：双轨额度信号采集、5h 短窗归并与两阶段订阅优先分流引擎。

覆盖 04a 4.4 节全部核心断言：
1. `agy` 周余量 70% 但 5h 短窗 10% 时准确触发 `tight` + `hybrid_overflow`（`routing.primaryQuotaTight`），且 `_parse_agy_usage` 准确解析双窗；
2. 运行期 429 信号写入/去重/15 分钟内连续 2 次升级 `quota_exhausted`/过期自愈/脱敏/零正文误触发；
3. 三类零先验用户画像：纯订阅无 API、订阅紧张 + 低价健康 API、纯 API 无订阅；
4. 常态订阅严格压过免费通道与按量 API，紧张态 T3 攻坚/读图留订阅、T1/T2 纯文本具体活分流低价健康外部 API。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from frago.init.subscription_probe import _parse_agy_usage
from frago.ranking import (
    build_routing_overview,
    clear_quota_signals,
    load_quota_signals,
    observe_runtime_quota_text,
    recommend_for_tier,
    record_quota_signal,
)


def _sample_snapshot(
    *,
    agy_weekly: int | None = 75,
    agy_short: int | None = 90,
    agy_sub_status: str = "subscribed",
    include_api: bool = True,
    include_free: bool = True,
    codex_sub_status: str = "api_key_only",
) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    if agy_sub_status == "subscribed":
        items.extend(
            [
                {
                    "candidate_key": "agy:official:gemini-4-neon-xhigh",
                    "primary_harness": "agy",
                    "compatible_harnesses": ["agy"],
                    "source_kind": "official_subscription",
                    "profile_id": "official",
                    "model_id": "gemini-4-neon-xhigh",
                    "model_family": "gemini",
                    "cost_tier": "subscription_included",
                    "efficiency_score": 88.0,
                    "health_status": "verified",
                    "supports_vision": True,
                    "scene_ranks": {"efficiency": 2, "fast": 4, "reasoning": 1, "long_context": 1},
                    "rank": 2,
                },
                {
                    "candidate_key": "agy:official:gemini-4-hydrogen-xhigh",
                    "primary_harness": "agy",
                    "compatible_harnesses": ["agy"],
                    "source_kind": "official_subscription",
                    "profile_id": "official",
                    "model_id": "gemini-4-hydrogen-xhigh",
                    "model_family": "gemini",
                    "cost_tier": "subscription_included",
                    "efficiency_score": 91.5,
                    "health_status": "verified",
                    "supports_vision": True,
                    "scene_ranks": {"efficiency": 1, "fast": 2, "reasoning": 2, "long_context": 2},
                    "rank": 1,
                },
            ]
        )
    if codex_sub_status == "subscribed":
        items.append(
            {
                "candidate_key": "codex:official:gpt-5.4",
                "primary_harness": "codex",
                "compatible_harnesses": ["codex"],
                "source_kind": "official_subscription",
                "profile_id": "official",
                "model_id": "gpt-5.4",
                "model_family": "gpt",
                "cost_tier": "subscription_included",
                "efficiency_score": 89.0,
                "health_status": "verified",
                "supports_vision": True,
                "scene_ranks": {"efficiency": 3, "fast": 5, "reasoning": 3, "long_context": 3},
                "rank": 3,
            }
        )
    if include_api:
        items.append(
            {
                "candidate_key": "api:ds-prof:deepseek-chat",
                "primary_harness": "coreagent",
                "compatible_harnesses": ["coreagent", "codex", "opencode"],
                "source_kind": "profile_api",
                "profile_id": "ds-prof",
                "model_id": "deepseek-chat",
                "model_family": "deepseek",
                "cost_tier": "low_cost_api",
                "efficiency_score": 85.0,
                "health_status": "verified",
                "supports_vision": False,
                "scene_ranks": {"efficiency": 4, "fast": 1, "reasoning": 5, "long_context": 4},
                "rank": 4,
            }
        )
    if include_free:
        items.append(
            {
                "candidate_key": "opencode:official:free-fast-model",
                "primary_harness": "opencode",
                "compatible_harnesses": ["opencode"],
                "source_kind": "official_free",
                "profile_id": "official",
                "model_id": "free-fast-model",
                "model_family": "free",
                "cost_tier": "free",
                "efficiency_score": 92.0,
                "health_status": "verified",
                "supports_vision": False,
                "scene_ranks": {"efficiency": 1, "fast": 1, "reasoning": 6, "long_context": 6},
                "rank": 1,
            }
        )

    agy_groups = (
        [
            {
                "group_name": "Gemini Models",
                "weekly_remaining_pct": agy_weekly,
                "short_window_remaining_pct": agy_short,
                "weekly_reset_at": "2026-12-26T00:00:00+08:00",
                "short_window_reset_at": "2026-12-22T01:00:00+08:00",
            }
        ]
        if agy_sub_status == "subscribed"
        else []
    )
    return {
        "schema_version": "1.0",
        "snapshot_date": "2026-12-21",
        "generated_at": "2026-12-21T08:00:00+08:00",
        "status": "completed",
        "probe_rev": 2,
        "ranking_rev": 2,
        "harness_subscriptions": [
            {
                "agent_type": "agy",
                "installed": True,
                "subscription_status": agy_sub_status,
                "quota_groups": agy_groups,
            },
            {
                "agent_type": "codex",
                "installed": True,
                "subscription_status": codex_sub_status,
                "quota_groups": [],
            },
            {
                "agent_type": "opencode",
                "installed": True,
                "subscription_status": "api_key_only",
                "quota_groups": [],
            },
            {
                "agent_type": "coreagent",
                "installed": True,
                "subscription_status": "probe_unsupported",
                "quota_groups": [],
            },
        ],
        "items": items,
        "unavailable_items": [],
        "recommendations": {
            "best_efficiency": items[0]["candidate_key"] if items else None,
            "fastest_lookup": items[-1]["candidate_key"] if items else None,
            "strongest_reasoning": items[0]["candidate_key"] if items else None,
            "long_context": items[0]["candidate_key"] if items else None,
        },
    }


class TestDualWindowQuotaParsingAndTightTrigger:
    def test_parse_agy_usage_extracts_both_weekly_and_5h_short_window(self) -> None:
        payload = json.dumps(
            {
                "status": "SUCCESS",
                "command": {
                    "data": {
                        "groups": [
                            {
                                "name": "Gemini Models",
                                "buckets": [
                                    {
                                        "id": "weekly",
                                        "remaining_fraction": 0.70,
                                        "reset_time": "2026-12-26T00:00:00Z",
                                    },
                                    {
                                        "id": "rolling_5h",
                                        "remaining_fraction": 0.10,
                                        "reset_time": "2026-12-21T23:00:00Z",
                                    },
                                ],
                            }
                        ]
                    }
                },
            }
        )
        status, _summary, groups, note = _parse_agy_usage(0, payload, "")
        assert status == "subscribed"
        assert note is None
        assert len(groups) == 1
        assert groups[0]["weekly_remaining_pct"] == 70
        assert groups[0]["short_window_remaining_pct"] == 10
        assert groups[0]["short_window_reset_at"] == "2026-12-21T23:00:00Z"

    def test_agy_weekly_70_short_10_triggers_tight_and_hybrid_overflow(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("FRAGO_HOME", str(tmp_path))
        snap = _sample_snapshot(agy_weekly=70, agy_short=10, include_api=True)
        overview = build_routing_overview(snap, main_harness="agy", quota_signals=[])

        agy_q = next(q for q in overview["harness_quotas"] if q["agent_type"] == "agy")
        assert agy_q["weekly_remaining_pct"] == 70
        assert agy_q["short_window_remaining_pct"] == 10
        assert agy_q["effective_remaining_pct"] == 10
        assert agy_q["quota_status"] == "tight"
        assert overview["routing_mode"] == "hybrid_overflow"
        assert overview["routing_reason_code"] == "routing.primaryQuotaTight"
        assert overview["recommendations"]["hybrid_overflow_api"] == "api:ds-prof:deepseek-chat"
        assert overview["recommendations"]["concrete_execution"] == "api:ds-prof:deepseek-chat"


class TestRuntimeQuotaSignalLifecycle:
    def test_record_dedupe_escalate_expire_clear_and_sanitize(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("FRAGO_HOME", str(tmp_path))
        t0 = datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC)

        # 1. 首次 429 软限流（并验证脱敏）
        rec1, should_bcast1 = record_quota_signal(
            "agy",
            kind="rate_limited",
            model_group="gemini",
            summary="429 from sk-ant-secret12345678901234567890 user@example.com",
            now_utc=t0,
        )
        assert rec1 is not None
        assert should_bcast1 is True
        assert rec1["kind"] == "rate_limited"
        assert rec1["hit_count"] == 1
        assert "sk-ant-secret" not in rec1["summary"]
        assert "user@example.com" not in rec1["summary"]

        # 2. 15 分钟内第二次 429 自动升级为 quota_exhausted
        t1 = t0 + timedelta(minutes=5)
        rec2, should_bcast2 = record_quota_signal(
            "agy",
            kind="rate_limited",
            model_group="gemini",
            now_utc=t1,
        )
        assert rec2 is not None
        assert should_bcast2 is True
        assert rec2["kind"] == "quota_exhausted"
        assert rec2["hit_count"] == 2
        assert len(load_quota_signals(now_utc=t1)) == 1

        # 3. 过期后自动自愈清理
        t_after = t1 + timedelta(hours=3)
        assert load_quota_signals(now_utc=t_after) == []

        # 4. 清除语义：单条 / 按底座 / 幂等
        record_quota_signal("agy", kind="rate_limited", model_group="gemini", now_utc=t0)
        record_quota_signal("codex", kind="rate_limited", model_group="default", now_utc=t0)
        cleared_one, rem_one = clear_quota_signals(harness="agy", now_utc=t0)
        assert cleared_one == 1
        assert len(rem_one) == 1 and rem_one[0]["harness"] == "codex"
        cleared_again, _ = clear_quota_signals(harness="agy", now_utc=t0)
        assert cleared_again == 0  # 幂等

        # 5. 已禁用底座 claude 不得写入运行期信号
        rec_claude, bcast_claude = record_quota_signal("claude", kind="rate_limited", now_utc=t0)
        assert rec_claude is None
        assert bcast_claude is False

    def test_observe_runtime_quota_text_ignores_normal_prose(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("FRAGO_HOME", str(tmp_path))

        # 正常回复文本不应误触发
        assert observe_runtime_quota_text("agy", "任务已完成，全部 42 个测试通过。", trigger_agy_refresh=False) is None
        assert load_quota_signals() == []

        # 隔离控制区真实限流文本准确捕获
        hit = observe_runtime_quota_text(
            "codex",
            "Error: HTTP 429 Too Many Requests - rate_limit_exceeded",
            source="codex_control_pane",
            trigger_agy_refresh=False,
        )
        assert hit is not None
        assert hit["harness"] == "codex"
        assert hit["kind"] == "rate_limited"


class TestTwoStageRoutingAndZeroPriorPersonas:
    def test_abundant_subscription_beats_free_and_api_across_tiers(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("FRAGO_HOME", str(tmp_path))
        snap = _sample_snapshot(agy_weekly=80, agy_short=95, include_api=True, include_free=True)
        overview = build_routing_overview(snap, main_harness="agy", quota_signals=[])

        assert overview["routing_mode"] == "subscription_first"
        assert overview["routing_reason_code"] == "routing.subscriptionAbundant"
        assert overview["recommendations"]["hybrid_overflow_api"] is None
        assert overview["recommendations"]["concrete_execution"].startswith("agy:official:")

        # 常态订阅优先：即便免费通道/API efficiency_score 更高，T1/T2 仍严格把官方订阅排在前面
        t2_recs = recommend_for_tier(snap, tier="T2", routing_overview=overview)
        assert t2_recs[0]["source_kind"] == "official_subscription"
        assert t2_recs[0]["primary_harness"] == "agy"

        t1_recs = recommend_for_tier(snap, tier="T1", routing_overview=overview)
        assert t1_recs[0]["source_kind"] == "official_subscription"

    def test_hybrid_overflow_preserves_subscription_for_t3_and_vision_while_routing_t1_t2_to_low_cost_api(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("FRAGO_HOME", str(tmp_path))
        snap = _sample_snapshot(
            agy_weekly=15,
            agy_short=50,
            include_api=True,
            codex_sub_status="subscribed",
        )
        overview = build_routing_overview(snap, main_harness="agy", quota_signals=[])
        assert overview["routing_mode"] == "hybrid_overflow"

        # T1 / T2 纯文本具体活优先分流低价健康外部 API（deepseek），优先于跨去其他订阅
        t2_recs = recommend_for_tier(snap, tier="T2", routing_overview=overview)
        assert t2_recs[0]["candidate_key"] == "api:ds-prof:deepseek-chat"
        t1_recs = recommend_for_tier(snap, tier="T1", routing_overview=overview)
        assert t1_recs[0]["candidate_key"] == "api:ds-prof:deepseek-chat"

        # T3 攻坚与 --vision 读图任务严格保留给官方订阅
        t3_recs = recommend_for_tier(snap, tier="T3", routing_overview=overview)
        assert t3_recs[0]["source_kind"] == "official_subscription"
        assert t3_recs[0]["primary_harness"] == "agy"

        vis_recs = recommend_for_tier(snap, tier="T2", vision_only=True, routing_overview=overview)
        assert vis_recs[0]["source_kind"] == "official_subscription"
        assert vis_recs[0]["supports_vision"] is True

    def test_persona_pure_subscription_without_api(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("FRAGO_HOME", str(tmp_path))
        snap = _sample_snapshot(agy_weekly=12, agy_short=20, include_api=False, include_free=False)
        overview = build_routing_overview(snap, main_harness="agy", quota_signals=[])
        assert overview["routing_mode"] == "hybrid_overflow"
        assert overview["recommendations"]["hybrid_overflow_api"] is None
        assert overview["recommendations"]["concrete_execution"].startswith("agy:official:")

    def test_persona_pure_api_without_subscription(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("FRAGO_HOME", str(tmp_path))
        snap = _sample_snapshot(agy_sub_status="unsubscribed", include_api=True, include_free=True)
        overview = build_routing_overview(snap, main_harness="coreagent", quota_signals=[])
        assert overview["routing_mode"] == "api_fallback"
        assert overview["routing_reason_code"] == "routing.noActiveSubscription"
        assert overview["recommendations"]["concrete_execution"] == "api:ds-prof:deepseek-chat"

        t2_recs = recommend_for_tier(snap, tier="T2", routing_overview=overview)
        assert t2_recs[0]["candidate_key"] == "api:ds-prof:deepseek-chat"
