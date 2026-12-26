"""WP-3 自动化单测：全体 Employee 首屏极简行动抬头与随包 `model-routing-guide` 自动补种。

覆盖 04a 4.4 节全部核心断言：
1. `execution` / `management` / `unset` / `slim` / `depth=1` 五类首屏渲染全部 `<= 550 tokens`；
2. 首屏抬头包含主底座、路由状态灯、指挥到位四要素浓缩（「单目标/全坐标/死红线/明验收」）与 `frago book model-routing-guide` 指针；
3. `_context_block_fingerprint` 正确监测 `~/.frago/model-ranking/latest.json` 与 `quota-signals.json` 变动；
4. 纯 CLI 首次 `ensure_book_dir()` 在目录已存在但版本更新或缺少新增随包手册时自动补种 `model-routing-guide.md`。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from frago.employee.service import (
    EMPLOYEE_RANKING_CONTEXT_MAX_TOKENS,
    _context_block_fingerprint,
    estimate_ranking_context_tokens,
    render_model_ranking_context_block,
)
from frago.init import user_resource_seed
from frago.ranking import save_snapshot


def _seed_ranking_snapshot(tmp_path: Path) -> None:
    snap: dict[str, Any] = {
        "schema_version": "1.0",
        "snapshot_date": "2026-12-21",
        "generated_at": "2026-12-21T08:30:00+08:00",
        "status": "completed",
        "probe_rev": 1,
        "ranking_rev": 1,
        "harness_subscriptions": [
            {
                "agent_type": "agy",
                "installed": True,
                "subscription_status": "subscribed",
                "quota_groups": [
                    {
                        "group_name": "Gemini Models",
                        "weekly_remaining_pct": 99,
                        "short_window_remaining_pct": 95,
                    },
                    {
                        "group_name": "Claude and GPT models",
                        "weekly_remaining_pct": 60,
                        "short_window_remaining_pct": 100,
                    },
                ],
            },
            {
                "agent_type": "codex",
                "installed": True,
                "subscription_status": "api_key_only",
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
        "items": [
            {
                "candidate_key": "agy:official:gemini-4-neon-xhigh",
                "primary_harness": "agy",
                "compatible_harnesses": ["agy"],
                "source_kind": "official_subscription",
                "profile_id": "official",
                "model_id": "gemini-4-neon-xhigh",
                "efficiency_score": 87.0,
                "health_status": "verified",
                "supports_vision": True,
                "scene_ranks": {"efficiency": 2, "fast": 3, "reasoning": 1, "long_context": 1},
                "rank": 2,
            },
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
        ],
        "unavailable_items": [],
        "recommendations": {
            "best_efficiency": "agy:official:gemini-4-hydrogen-xhigh",
            "fastest_lookup": "agy:official:gemini-4-hydrogen-xhigh",
            "strongest_reasoning": "agy:official:gemini-4-neon-xhigh",
            "long_context": "agy:official:gemini-4-neon-xhigh",
        },
    }
    save_snapshot(snap, write_history=False)


class TestEmployeeRankingGuidanceHeader:
    @pytest.mark.parametrize(
        "role_type,slim,expected_cmd_token",
        [
            ("execution", False, "frago employee clone"),
            ("management", False, "frago employee invoke"),
            (None, False, "frago employee invoke/ask"),
            ("execution", True, "frago book model-routing-guide"),
        ],
    )
    def test_header_token_budget_and_required_elements_across_modes(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        role_type: str | None,
        slim: bool,
        expected_cmd_token: str,
    ) -> None:
        monkeypatch.setenv("FRAGO_HOME", str(tmp_path))
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        _seed_ranking_snapshot(tmp_path)

        text = render_model_ranking_context_block(
            slim_context=slim,
            role_type=role_type,
            max_tokens=EMPLOYEE_RANKING_CONTEXT_MAX_TOKENS,
        )
        assert text
        assert estimate_ranking_context_tokens(text) <= EMPLOYEE_RANKING_CONTEXT_MAX_TOKENS
        assert "主底座" in text
        assert "策略:" in text
        assert "frago book model-routing-guide" in text
        assert expected_cmd_token in text
        if not slim:
            assert "`claude`:" in text
            assert "单目标/全坐标/死红线/明验收" in text
            assert "`agy`:订阅(余99%)→" in text
            assert "(余60%)" not in text

    def test_clone_depth_one_context_block_stays_within_budget(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from frago.employee import EmployeeOntologyService

        emp_dir = tmp_path / "employees"
        monkeypatch.setenv("FRAGO_EMPLOYEES_DIR", str(emp_dir))
        monkeypatch.setenv("FRAGO_HOME", str(tmp_path))
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        _seed_ranking_snapshot(tmp_path)

        svc = EmployeeOntologyService(base_dir=emp_dir)
        svc.hire(
            "dev-exec",
            title="研发执行岗",
            agent_kernel="agy",
            role_type="execution",
            description="负责后端系统迭代",
        )
        # 模拟 depth=1 同岗分身使用 slim_context 渲染
        slim_block = render_model_ranking_context_block(
            slim_context=True,
            role_type="execution",
            max_tokens=EMPLOYEE_RANKING_CONTEXT_MAX_TOKENS,
        )
        assert estimate_ranking_context_tokens(slim_block) <= EMPLOYEE_RANKING_CONTEXT_MAX_TOKENS
        assert "frago book model-routing-guide" in slim_block

        full_ctx = svc.build_business_context_block("dev-exec", auto_sync=False)
        assert "【用模路由与当日模型效能比】" in full_ctx
        assert "frago book model-routing-guide" in full_ctx

    def test_context_fingerprint_tracks_model_ranking_dir_changes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("FRAGO_HOME", str(tmp_path))
        monkeypatch.setattr(Path, "home", lambda: tmp_path)

        from frago.employee.store import EmployeePostRecord

        emp_dir = tmp_path / "employees"
        emp_dir.mkdir(parents=True)
        post_path = emp_dir / "dev.json"
        post_path.write_text("{}", encoding="utf-8")
        record = EmployeePostRecord(member_post_id="dev", title="研发", agent_kernel="agy")

        fp1 = _context_block_fingerprint(emp_dir, "dev", record, slim_context=False)
        ranking_dir = tmp_path / "model-ranking"
        ranking_dir.mkdir(parents=True)
        (ranking_dir / "latest.json").write_text('{"ranking_rev": 1}\n', encoding="utf-8")
        fp2 = _context_block_fingerprint(emp_dir, "dev", record, slim_context=False)
        assert fp1 != fp2

        (ranking_dir / "quota-signals.json").write_text('{"signals": []}\n', encoding="utf-8")
        fp3 = _context_block_fingerprint(emp_dir, "dev", record, slim_context=False)
        assert fp2 != fp3


class TestBundledBookAutoBackfill:
    def test_ensure_book_dir_backfills_missing_model_routing_guide_on_existing_dir(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        book_dir = tmp_path / "book"
        book_dir.mkdir(parents=True)
        # 模拟已存在旧版 book 目录与同版本 manifest，但缺新增的 model-routing-guide.md
        manifest_path = tmp_path / user_resource_seed.MANIFEST_NAME
        manifest_path.write_text(
            json.dumps({"version": user_resource_seed._package_version(), "seeded": {}}, indent=2),
            encoding="utf-8",
        )
        assert not (book_dir / "model-routing-guide.md").exists()

        resolved = user_resource_seed.ensure_book_dir(home=tmp_path)
        assert resolved == book_dir
        guide_file = book_dir / "model-routing-guide.md"
        assert guide_file.is_file()
        content = guide_file.read_text(encoding="utf-8")
        assert "单目标" in content
        assert "clear-cooldown" in content
        assert "model-routing-guide" in (book_dir / "_index.yaml").read_text(encoding="utf-8")
