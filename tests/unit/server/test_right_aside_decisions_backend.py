"""PM-RELEASE-20261229-RIGHT-ASIDE-DECISIONS 阶段一后端底座全维度回归测试。

逐项覆盖：
1. 本体真源契约校验（Gates 1-4：frago.json、runtime 常量、project_decision_inbox_queue、层隔离）；
2. 卡片真实落盘发起时间（card_created_at）提取与严格最老在前升序防漂移；
3. 全站可进会话收纳范围（跨员工、同岗分身、独立会话、外部渠道会话）与排除项（snoozed、schedule、worker）；
4. 已停会话近 7 天窗口边界与 window_hours 下推（防冷扫千级历史会话）；
5. 外部渠道卡（channel_card）与在线渠道会话按会话严格去重（含按 conv_key 映射与多渠道卡合并）；
6. 单会话单轮连发多张未答卡合并（最早未答卡为锚点）+ 发卡后紧跟 >50 条工具/系统记录不漏报；
7. 排除 current 会话支撑（总 3 含 current 余 2；总 5 含 current 余 4 取前 3；仅 current 有卡为空；无排除完整列表供前端零抖动投影）；
8. 原会话作答（点卡 / 直接发文字 / 打断发送 / CLI 落盘）与新卡产生实时广播 decision_inbox_update + 渠道旧卡/搁置影子作废；
9. 旧调用方 100% 向后兼容。
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from frago.decision_inbox import get_decision_inbox_service
from frago.ontology import (
    DECISION_INBOX_SCOPES,
    DECISION_INBOX_SORT_MODES,
    DECISION_SESSION_PROJECTION_FIELDS,
    DECISION_SESSION_WINDOW_DAYS,
    DECISION_SESSION_WINDOW_HOURS,
    DECISION_SESSION_WINDOW_MS,
    DECISION_TAIL_SCAN_LIMIT,
    OntologyIntrospector,
    ProjectionValidationError,
    project_decision_inbox_queue,
)
from frago.server.routes import decisions as decisions_route
from frago.server.routes import workbench as workbench_route
from frago.server.services import (
    channel_card_coordinator,
    decision_send_guard,
    session_observer,
    workbench_queue,
    workbench_today,
)
from frago.server.services.workbench_stream_bridge import WorkbenchStreamBridge
from frago.session import agy_store, record_reader
from frago.session.unified_record import UnifiedRecord


def _card_json(question: str, *, why: str = "等待拍板", rec_key: str = "A") -> str:
    return json.dumps(
        {
            "frago_ui_component": "decision-card",
            "component_type": "single-choice",
            "data": {
                "type": "single-choice",
                "question": question,
                "why": why,
                "options": [
                    {
                        "key": "A",
                        "label": "方案 A",
                        "effect": "按方案 A 执行",
                        "recommended": rec_key == "A",
                        "reversible": True,
                    },
                    {
                        "key": "B",
                        "label": "方案 B",
                        "effect": "按方案 B 执行",
                        "recommended": rec_key == "B",
                        "reversible": False,
                    },
                ],
            },
        },
        ensure_ascii=False,
    )


def _rec(
    sid: str,
    rec_id: str,
    seq: int,
    kind: str,
    payload: dict[str, Any],
    *,
    ts_ms: int,
) -> UnifiedRecord:
    return UnifiedRecord(
        id=rec_id,
        session_id=sid,
        group_id=f"g-{seq}",
        seq=seq,
        ts=ts_ms,
        kind=kind,  # type: ignore[arg-type]
        agent_path=[],
        payload=payload,
        raw_available=True,
    )


@pytest.fixture
def isolated_inbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    inbox_dir = tmp_path / "decision-inbox"
    monkeypatch.setenv("FRAGO_DECISION_INBOX_DIR", str(inbox_dir))
    monkeypatch.setattr(workbench_today, "list_picked", lambda: {})
    workbench_route._TRAILING_CARD_CACHE.clear()
    decision_send_guard.reset_decision_send_guard_state()
    workbench_queue.reset_runtime_state()
    yield inbox_dir
    workbench_route._TRAILING_CARD_CACHE.clear()
    decision_send_guard.reset_decision_send_guard_state()
    workbench_queue.reset_runtime_state()


class TestRightAsideDecisionsOntologyGate:
    """验收点 5：真源本体 frago.json 契约与纯函数投影门禁。"""

    def test_ontology_schema_and_runtime_constants_align(self) -> None:
        insp = OntologyIntrospector()
        assert insp.validate_schema_integrity() == []

        spec = insp.get_domain_class("DecisionInboxItem")
        assert spec is not None
        assert spec["rigidity"] == "+R"
        assert spec["default_session_window_days"] == DECISION_SESSION_WINDOW_DAYS == 7
        assert spec["tail_scan_limit"] == DECISION_TAIL_SCAN_LIMIT == 200
        assert DECISION_SESSION_WINDOW_HOURS == 168.0
        assert DECISION_SESSION_WINDOW_MS == 7 * 24 * 60 * 60 * 1000
        assert tuple(spec["allowed_scopes"]) == DECISION_INBOX_SCOPES == ("all", "navigable_sessions")
        assert tuple(spec["allowed_sort_modes"]) == DECISION_INBOX_SORT_MODES == (
            "updated_desc",
            "oldest_first",
        )
        assert tuple(spec["session_decision_projection_fields"]) == DECISION_SESSION_PROJECTION_FIELDS
        assert workbench_route._RECENT_DECISION_WINDOW_MS == DECISION_SESSION_WINDOW_MS

    def test_project_decision_inbox_queue_validates_inputs_and_enforces_invariants(self) -> None:
        sample = [
            {
                "proposal_id": "session:s2",
                "source": "session",
                "status": "pending",
                "session_id": "s2",
                "is_navigable_session": True,
                "card_created_at": 200.0,
                "created_at": 200.0,
                "updated_at": 900.0,
            },
            {
                "proposal_id": "session:s1",
                "source": "session",
                "status": "pending",
                "session_id": "s1",
                "is_navigable_session": True,
                "card_created_at": 100.0,
                "created_at": 100.0,
                "updated_at": 999.0,
            },
            {
                "proposal_id": "dec_sch",
                "source": "schedule",
                "status": "pending",
                "session_id": "bg-cron",
                "is_navigable_session": False,
                "card_created_at": 50.0,
                "created_at": 50.0,
                "updated_at": 50.0,
            },
            {
                "proposal_id": "session:s3",
                "source": "session",
                "status": "snoozed",
                "session_id": "s3",
                "is_navigable_session": True,
                "card_created_at": 10.0,
                "created_at": 10.0,
                "updated_at": 10.0,
            },
        ]

        res = project_decision_inbox_queue(
            sample,
            scope="navigable_sessions",
            sort="oldest_first",
            exclude_session_id="s1",
            limit=3,
        )
        assert res["total"] == 1
        assert [i["session_id"] for i in res["items"]] == ["s2"]

        with pytest.raises(ProjectionValidationError):
            project_decision_inbox_queue(sample, scope="invalid_scope")
        with pytest.raises(ProjectionValidationError):
            project_decision_inbox_queue(sample, sort="invalid_sort")


class TestCardCreatedAtOldestSortAndMultiCard:
    """验收点 1 & 2d：卡片真实发起时间防漂移、严格最老排序、单会话多卡合并与 >50 条日志深度。"""

    def test_oldest_first_sort_resists_followup_text_and_tool_log_drift(
        self, isolated_inbox: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        now_s = time.time()
        now_ms = int(now_s * 1000)
        t_oldest_ms = now_ms - 3 * 3600 * 1000  # 3h ago
        t_middle_ms = now_ms - 2 * 3600 * 1000  # 2h ago
        t_newest_ms = now_ms - 30 * 60 * 1000   # 30m ago

        async def _fake_rows(window_hours: float | None = None) -> list[dict[str, Any]]:
            return [
                # 会话级 last_reply_at / last_active_at 最新（5 秒前），但卡片 3 小时前就发出了
                {
                    "session_id": "ses-oldest",
                    "title": "最老发卡但有补充说明",
                    "status": "idle",
                    "lifecycle_state": "idle",
                    "need_decision": True,
                    "origin": "web",
                    "last_reply_at": now_ms - 5_000,
                    "last_active_at": now_ms - 2_000,
                    "created_at": now_ms - 4 * 3600 * 1000,
                    "employee_id": "frago-pm",
                    "employee_title": "产品负责人",
                    "employee_color": "blue",
                    "employee_avatar": {"kind": "micah", "seed": "frago-pm"},
                },
                {
                    "session_id": "ses-middle",
                    "title": "两小时前发卡",
                    "status": "idle",
                    "lifecycle_state": "idle",
                    "need_decision": True,
                    "origin": "web",
                    "last_reply_at": t_middle_ms,
                    "last_active_at": t_middle_ms,
                    "created_at": t_middle_ms - 60_000,
                },
                {
                    "session_id": "ses-newest",
                    "title": "半小时前发卡",
                    "status": "idle",
                    "lifecycle_state": "idle",
                    "need_decision": True,
                    "origin": "web",
                    "last_reply_at": t_newest_ms,
                    "last_active_at": t_newest_ms,
                    "created_at": t_newest_ms - 60_000,
                },
            ]

        # ses-oldest 发卡后紧跟 80 条工具/系统记录与补充文本（超过旧 50 条截断）
        oldest_records: list[UnifiedRecord] = [
            _rec(
                "ses-oldest",
                "c-ask-1",
                1,
                "tool.call",
                {"tool_name": "run_command", "call_id": "call-1", "args": {"command": "frago app ask single-choice"}},
                ts_ms=t_oldest_ms - 1000,
            ),
            _rec(
                "ses-oldest",
                "rec-card-oldest",
                2,
                "tool.result",
                {"call_id": "call-1", "status": "ok", "body": _card_json("最老的问题？")},
                ts_ms=t_oldest_ms,
            ),
        ]
        for idx in range(80):
            oldest_records.append(
                _rec(
                    "ses-oldest",
                    f"noise-{idx}",
                    3 + idx,
                    "usage.tick" if idx % 2 == 0 else "agent.say",
                    {"text": f"补充进度日志 #{idx}"} if idx % 2 == 1 else {"tokens": 100},
                    ts_ms=now_ms - 5_000 + idx,
                )
            )

        records_map: dict[str, list[UnifiedRecord]] = {
            "ses-oldest": oldest_records,
            "ses-middle": [
                _rec(
                    "ses-middle",
                    "rec-card-middle",
                    1,
                    "tool.result",
                    {"status": "ok", "body": _card_json("中间的问题？")},
                    ts_ms=t_middle_ms,
                )
            ],
            "ses-newest": [
                _rec(
                    "ses-newest",
                    "rec-card-newest",
                    1,
                    "tool.result",
                    {"status": "ok", "body": _card_json("最新的问题？")},
                    ts_ms=t_newest_ms,
                )
            ],
        }

        seen_limits: list[int] = []

        def _fake_read(sid: str, *, limit: int = 200, tail: bool = True):
            seen_limits.append(limit)
            recs = records_map.get(sid, [])
            return recs[-limit:] if tail else recs[:limit]

        monkeypatch.setattr(decisions_route, "collect_workbench_session_rows", _fake_rows)
        monkeypatch.setattr(decisions_route.record_reader, "read_records", _fake_read)
        monkeypatch.setattr(workbench_route.record_reader, "read_records", _fake_read)

        # 验证 workbench._has_trailing_unanswered_card 与 session_observer 同样在 >50 条日志后不漏报
        assert workbench_route._has_trailing_unanswered_card("ses-oldest", now_ms) is True
        assert session_observer.records_have_trailing_unanswered_card(oldest_records) is True
        assert all(lim == DECISION_TAIL_SCAN_LIMIT for lim in seen_limits)

        app = FastAPI()
        app.include_router(decisions_route.router, prefix="/api")
        client = TestClient(app, base_url="http://127.0.0.1:8093", client=("127.0.0.1", 50000))

        resp = client.get("/api/workbench/decisions?scope=navigable_sessions&sort=oldest_first")
        assert resp.status_code == 200
        body = resp.json()
        assert body["total"] == 3
        assert [i["session_id"] for i in body["items"]] == [
            "ses-oldest",
            "ses-middle",
            "ses-newest",
        ]
        oldest_item = body["items"][0]
        assert oldest_item["card_created_at"] == pytest.approx(t_oldest_ms / 1000.0, abs=0.01)
        assert oldest_item["created_at"] == pytest.approx(t_oldest_ms / 1000.0, abs=0.01)
        assert oldest_item["card_record_id"] == "rec-card-oldest"
        assert oldest_item["employee_avatar"] == {"kind": "micah", "seed": "frago-pm"}
        assert oldest_item["is_navigable_session"] is True

    def test_single_session_multiple_unanswered_cards_merge_to_earliest(
        self, isolated_inbox: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        now_ms = int(time.time() * 1000)
        t1 = now_ms - 120_000
        t2 = now_ms - 60_000
        t3 = now_ms - 10_000

        async def _fake_rows(window_hours: float | None = None) -> list[dict[str, Any]]:
            return [
                {
                    "session_id": "ses-multi",
                    "title": "连发多卡会话",
                    "status": "idle",
                    "lifecycle_state": "idle",
                    "need_decision": True,
                    "origin": "web",
                    "last_reply_at": t3,
                    "last_active_at": t3,
                    "created_at": t1 - 10_000,
                }
            ]

        multi_records = [
            _rec("ses-multi", "r-old-q", 1, "tool.result", {"status": "ok", "body": _card_json("上一轮已答卡")}, ts_ms=t1 - 60_000),
            _rec("ses-multi", "r-old-a", 2, "user.say", {"text": "【answer】A · 方案 A"}, ts_ms=t1 - 30_000),
            _rec("ses-multi", "r-card-1", 3, "tool.result", {"status": "ok", "body": _card_json("本轮第 1 张未答卡？")}, ts_ms=t1),
            _rec("ses-multi", "r-card-2", 4, "tool.result", {"status": "ok", "body": _card_json("本轮第 2 张未答卡？")}, ts_ms=t2),
            _rec("ses-multi", "r-card-3", 5, "tool.result", {"status": "ok", "body": _card_json("本轮第 3 张未答卡？")}, ts_ms=t3),
        ]

        monkeypatch.setattr(decisions_route, "collect_workbench_session_rows", _fake_rows)
        monkeypatch.setattr(
            decisions_route.record_reader,
            "read_records",
            lambda sid, limit=200, tail=True: multi_records,
        )

        app = FastAPI()
        app.include_router(decisions_route.router, prefix="/api")
        client = TestClient(app, base_url="http://127.0.0.1:8093", client=("127.0.0.1", 50000))

        resp = client.get("/api/workbench/decisions?scope=navigable_sessions&sort=oldest_first")
        assert resp.status_code == 200
        body = resp.json()
        assert body["total"] == 1
        assert len(body["items"]) == 1
        item = body["items"][0]
        assert item["title"] == "本轮第 1 张未答卡？"
        assert item["card_created_at"] == pytest.approx(t1 / 1000.0, abs=0.01)
        assert item["card_record_id"] == "r-card-1"
        assert item["card_record_ids"] == ["r-card-1", "r-card-2", "r-card-3"]
        assert item["pending_card_count"] == 3


class TestSevenDayWindowScopeAndChannelDedup:
    """验收点 2a / 2b / 2c：7 天窗口边界、全站收纳范围与外部渠道卡按会话严格去重。"""

    def test_seven_day_window_boundary_and_window_hours_pushdown(
        self, isolated_inbox: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        now_ms = int(time.time() * 1000)
        within_7d_ms = now_ms - (6 * 24 + 23) * 3600 * 1000  # 6d23h ago
        over_7d_ms = now_ms - (7 * 24 + 1) * 3600 * 1000     # 7d1h ago
        thirty_hours_ms = now_ms - 30 * 3600 * 1000          # 30h ago

        # 1) 验证 workbench._session_needs_decision 放宽至 7 天
        monkeypatch.setattr(workbench_route, "_has_trailing_unanswered_card", lambda _sid, _ts: True)
        card_6d = SimpleNamespace(session_id="s-6d", origin="human", last_active_at=within_7d_ms)
        card_8d = SimpleNamespace(session_id="s-8d", origin="human", last_active_at=over_7d_ms)
        assert workbench_route._session_needs_decision(
            card_6d, status="idle", is_alive=False, has_running_worker=False, callback_queued=False, now_ms=now_ms
        ) is True
        assert workbench_route._session_needs_decision(
            card_8d, status="idle", is_alive=False, has_running_worker=False, callback_queued=False, now_ms=now_ms
        ) is False
        # 存活进程即使超过 7 天仍返回 True
        assert workbench_route._session_needs_decision(
            card_8d, status="idle", is_alive=True, has_running_worker=False, callback_queued=False, now_ms=now_ms
        ) is True

        # 2) 验证 decisions.py 下推 window_hours=168.0，并精准截断 7 天边界
        received_window_hours: list[float | None] = []

        async def _fake_rows(*, window_hours: float | None = None) -> list[dict[str, Any]]:
            received_window_hours.append(window_hours)
            return [
                {
                    "session_id": "ses-6d23h",
                    "title": "6天23小时前",
                    "status": "idle",
                    "lifecycle_state": "idle",
                    "need_decision": True,
                    "origin": "web",
                    "last_reply_at": within_7d_ms,
                    "last_active_at": within_7d_ms,
                    "created_at": within_7d_ms - 10_000,
                },
                {
                    "session_id": "ses-30h",
                    "title": "30小时前",
                    "status": "idle",
                    "lifecycle_state": "idle",
                    "need_decision": True,
                    "origin": "web",
                    "last_reply_at": thirty_hours_ms,
                    "last_active_at": thirty_hours_ms,
                    "created_at": thirty_hours_ms - 10_000,
                },
                {
                    "session_id": "ses-7d1h",
                    "title": "7天1小时前",
                    "status": "idle",
                    "lifecycle_state": "idle",
                    "need_decision": True,
                    "origin": "web",
                    "last_reply_at": over_7d_ms,
                    "last_active_at": over_7d_ms,
                    "created_at": over_7d_ms - 10_000,
                },
            ]

        monkeypatch.setattr(decisions_route, "collect_workbench_session_rows", _fake_rows)
        monkeypatch.setattr(
            decisions_route,
            "_extract_session_card_sync",
            lambda sid: {
                "action_type": "single-choice",
                "question": f"确认 {sid}？",
                "why": "测试",
                "options": [{"key": "A", "label": "好", "effect": "继续", "recommended": True}],
                "recommended": "A",
                "card_created_at": (within_7d_ms if sid == "ses-6d23h" else thirty_hours_ms) / 1000.0,
                "card_record_id": f"rec-{sid}",
                "pending_card_count": 1,
            },
        )

        app = FastAPI()
        app.include_router(decisions_route.router, prefix="/api")
        client = TestClient(app, base_url="http://127.0.0.1:8093", client=("127.0.0.1", 50000))

        r_7d = client.get("/api/workbench/decisions?scope=navigable_sessions&sort=oldest_first")
        assert r_7d.status_code == 200
        assert received_window_hours[-1] == pytest.approx(168.0)
        assert [i["session_id"] for i in r_7d.json()["items"]] == ["ses-6d23h", "ses-30h"]

        # 显式传 window_days=1（24h）仅保留 24h 内，30h 和 6d23h 均排除
        r_1d = client.get("/api/workbench/decisions?scope=navigable_sessions&window_days=1")
        assert r_1d.status_code == 200
        assert received_window_hours[-1] == pytest.approx(24.0)
        assert r_1d.json()["items"] == []

    def test_navigable_scope_includes_employee_clone_standalone_channel_and_dedupes_channel_cards(
        self, isolated_inbox: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        now_s = time.time()
        now_ms = int(now_s * 1000)
        svc = get_decision_inbox_service()

        # 1) 定时异步提案（应出现在默认 all，但被 navigable_sessions 排除）
        svc.propose(
            question="定时清理过期日志？",
            action_type="binary",
            source="schedule",
            schedule_id="sch_nightly",
            session_id="bg-schedule-sid",
            dedup_key="sch:nightly-clean",
            now=now_s - 7200,
        )

        # 2) 同一飞书会话连续外发两张 channel_card（其中 1 张仅带 conv_key，1 张带 session_id）
        svc.register_channel_card(
            card={"type": "single-choice", "question": "飞书首张卡？", "options": [{"key": "A", "label": "确认"}]},
            conv_key="feishu:default:oc_chat_1",
            channel="feishu",
            turn_marker="tm_1",
            session_id="ses-channel-1",
            now=now_s - 3600,
        )
        svc.register_channel_card(
            card={"type": "single-choice", "question": "飞书第二张卡？", "options": [{"key": "A", "label": "确认"}]},
            conv_key="feishu:default:oc_chat_1",
            channel="feishu",
            turn_marker="tm_2",
            session_id=None,  # 故意缺失 session_id，验证通过 channel_conv_key 依然按会话精准去重
            now=now_s - 3500,
        )

        # 3) 已被搁置的在线会话影子（应出现在 all 的 snoozed，但被 navigable_sessions 排除）
        shadow = svc.propose(
            question="被搁置会话？",
            action_type="single-choice",
            source="session",
            dedup_key="session:ses-snoozed",
            session_id="ses-snoozed",
            now=now_s - 5000,
        )
        svc.snooze(shadow["proposal_id"], now=now_s - 4900)

        async def _fake_rows(*, window_hours: float | None = None) -> list[dict[str, Any]]:
            return [
                # 跨员工会话
                {
                    "session_id": "ses-emp-1",
                    "title": "员工会话",
                    "status": "idle",
                    "lifecycle_state": "idle",
                    "need_decision": True,
                    "origin": "web",
                    "employee_id": "frago-pm",
                    "employee_title": "产品负责人",
                    "employee_color": "indigo",
                    "last_reply_at": now_ms - 1800_000,
                    "created_at": now_ms - 2000_000,
                },
                # 同岗分身（即使 origin=worker 也因 clone 放行）
                {
                    "session_id": "ses-clone-1",
                    "title": "分身会话",
                    "status": "idle",
                    "lifecycle_state": "idle",
                    "need_decision": True,
                    "origin": "worker",
                    "relation": {"kind": "clone"},
                    "clone_depth": 1,
                    "employee_id": "frago-developer",
                    "employee_title": "后端开发",
                    "last_reply_at": now_ms - 1200_000,
                    "created_at": now_ms - 1500_000,
                },
                # 独立会话（无 employee_id）
                {
                    "session_id": "ses-standalone-1",
                    "title": "独立会话",
                    "status": "idle",
                    "lifecycle_state": "idle",
                    "need_decision": True,
                    "origin": "terminal",
                    "employee_id": None,
                    "last_reply_at": now_ms - 600_000,
                    "created_at": now_ms - 900_000,
                },
                # 外部渠道会话（与 SQLite 中两张 channel_card 同属 ses-channel-1，必须严格合并为 1 条）
                {
                    "session_id": "ses-channel-1",
                    "title": "飞书会话",
                    "status": "idle",
                    "lifecycle_state": "idle",
                    "need_decision": True,
                    "origin": "channel",
                    "work_source": "channel",
                    "channel_conv_key": "feishu:default:oc_chat_1",
                    "channel_label": "飞书",
                    "employee_id": "personal-assistant",
                    "employee_title": "大助理",
                    "last_reply_at": now_ms - 3500_000,
                    "created_at": now_ms - 4000_000,
                },
                # 被搁置的会话（last_reply_at 早于 snooze 时间）
                {
                    "session_id": "ses-snoozed",
                    "title": "搁置会话",
                    "status": "idle",
                    "lifecycle_state": "idle",
                    "need_decision": True,
                    "origin": "web",
                    "last_reply_at": now_ms - 5500_000,
                    "created_at": now_ms - 6000_000,
                },
                # 普通后台 worker（非 clone，应排除）
                {
                    "session_id": "ses-plain-worker",
                    "title": "后台子任务",
                    "status": "idle",
                    "lifecycle_state": "idle",
                    "need_decision": True,
                    "origin": "worker",
                    "last_reply_at": now_ms - 300_000,
                    "created_at": now_ms - 400_000,
                },
            ]

        ts_by_sid = {
            "ses-channel-1": now_s - 3600,
            "ses-emp-1": now_s - 1800,
            "ses-clone-1": now_s - 1200,
            "ses-standalone-1": now_s - 600,
            "ses-snoozed": now_s - 5500,
        }
        monkeypatch.setattr(decisions_route, "collect_workbench_session_rows", _fake_rows)
        monkeypatch.setattr(
            decisions_route,
            "_extract_session_card_sync",
            lambda sid: {
                "action_type": "single-choice",
                "question": f"问题 {sid}",
                "why": "待确认",
                "options": [{"key": "A", "label": "确认", "effect": "执行", "recommended": True}],
                "recommended": "A",
                "card_created_at": ts_by_sid[sid],
                "card_record_id": f"rec-{sid}",
                "pending_card_count": 1,
            }
            if sid in ts_by_sid
            else None,
        )

        app = FastAPI()
        app.include_router(decisions_route.router, prefix="/api")
        client = TestClient(app, base_url="http://127.0.0.1:8093", client=("127.0.0.1", 50000))

        # 公共区口径：仅 4 条可进会话待确认卡，严格按最老升序，无 schedule / snoozed / worker / 重复渠道卡
        r_nav = client.get("/api/workbench/decisions?scope=navigable_sessions&sort=oldest_first")
        assert r_nav.status_code == 200
        nav = r_nav.json()
        assert nav["total"] == 4
        assert [i["session_id"] for i in nav["items"]] == [
            "ses-channel-1",
            "ses-emp-1",
            "ses-clone-1",
            "ses-standalone-1",
        ]
        # 飞书会话仅占 1 个坑位且记录合并计数
        ch_item = nav["items"][0]
        assert ch_item["proposal_id"] == "session:ses-channel-1"
        assert ch_item["pending_card_count"] == 2
        assert len(ch_item.get("channel_proposal_ids") or []) == 2

        # 旧默认口径：仍保留 schedule + 4 条去重后会话 + 1 条 snoozed，且顶层不破坏既有结构
        r_legacy = client.get("/api/workbench/decisions")
        assert r_legacy.status_code == 200
        legacy = r_legacy.json()
        assert set(legacy.keys()) == {"items", "counts"}
        assert legacy["counts"] == {"pending": 5, "schedule": 1, "session": 4, "snoozed": 1}
        # 严禁 channel_card 与 session:ses-channel-1 同时出现
        sids_for_ch = [i for i in legacy["items"] if i.get("session_id") == "ses-channel-1"]
        assert len(sids_for_ch) == 1


class TestExcludeCurrentSessionSupport:
    """验收点 3：排除 current 会话支撑（总 3 余 2 / 总 5 余 4 取前 3 / 仅 current 为空 / 无抖动全量）。"""

    def test_exclude_current_session_scenarios(
        self, isolated_inbox: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        now_s = time.time()
        now_ms = int(now_s * 1000)

        def _make_app(sids_with_offsets: list[tuple[str, int]]) -> TestClient:
            async def _fake_rows(*, window_hours: float | None = None) -> list[dict[str, Any]]:
                return [
                    {
                        "session_id": sid,
                        "title": f"会话 {sid}",
                        "status": "idle",
                        "lifecycle_state": "idle",
                        "need_decision": True,
                        "origin": "web",
                        "last_reply_at": now_ms - offset_s * 1000,
                        "created_at": now_ms - (offset_s + 60) * 1000,
                    }
                    for sid, offset_s in sids_with_offsets
                ]

            ts_map = {sid: now_s - offset_s for sid, offset_s in sids_with_offsets}
            monkeypatch.setattr(decisions_route, "collect_workbench_session_rows", _fake_rows)
            monkeypatch.setattr(
                decisions_route,
                "_extract_session_card_sync",
                lambda sid: {
                    "action_type": "single-choice",
                    "question": f"请确认 {sid}",
                    "why": "待决",
                    "options": [{"key": "A", "label": "确认", "effect": "继续", "recommended": True}],
                    "recommended": "A",
                    "card_created_at": ts_map[sid],
                    "card_record_id": f"rec-{sid}",
                    "pending_card_count": 1,
                },
            )
            app = FastAPI()
            app.include_router(decisions_route.router, prefix="/api")
            return TestClient(app, base_url="http://127.0.0.1:8093", client=("127.0.0.1", 50000))

        # 场景 1：总计 3 条（含 current）→ 排除 current 后仅剩 2 条
        c3 = _make_app([("s1", 300), ("s-cur", 200), ("s3", 100)])
        r3 = c3.get(
            "/api/workbench/decisions?scope=navigable_sessions&sort=oldest_first&exclude_session_id=s-cur&limit=3"
        )
        assert r3.status_code == 200
        assert r3.json()["total"] == 2
        assert [i["session_id"] for i in r3.json()["items"]] == ["s1", "s3"]

        # 同一接口不传 exclude_session_id 返回完整 3 条且每条带准确 session_id，供前端切会话零抖动投影
        r3_full = c3.get("/api/workbench/decisions?scope=navigable_sessions&sort=oldest_first")
        assert r3_full.status_code == 200
        assert r3_full.json()["total"] == 3
        assert [i["session_id"] for i in r3_full.json()["items"]] == ["s1", "s-cur", "s3"]

        # 场景 2：总计 5 条（含 current）→ 排除后其余 4 条中取最老前 3 条，total=4
        c5 = _make_app([("s1", 500), ("s-cur", 400), ("s2", 300), ("s3", 200), ("s4", 100)])
        r5 = c5.get(
            "/api/workbench/decisions?scope=navigable_sessions&sort=oldest_first&exclude_session_id=s-cur&limit=3"
        )
        assert r5.status_code == 200
        assert r5.json()["total"] == 4
        assert [i["session_id"] for i in r5.json()["items"]] == ["s1", "s2", "s3"]

        # 场景 3：仅 current 有卡 → 排除后为空列表且 total=0
        c1 = _make_app([("s-cur", 100)])
        r1 = c1.get(
            "/api/workbench/decisions?scope=navigable_sessions&sort=oldest_first&exclude_session_id=s-cur&limit=3"
        )
        assert r1.status_code == 200
        assert r1.json()["total"] == 0
        assert r1.json()["items"] == []

        # 非法参数校验
        r_bad = c1.get("/api/workbench/decisions?scope=unknown")
        assert r_bad.status_code == 400


class TestRealtimeBroadcastAndChannelCardSupersede:
    """验收点 4：原会话点卡/文字回复/打断发送/CLI 落盘实时广播消退、新卡产生实时推送与渠道旧卡作废。"""

    def test_send_plain_text_card_answer_and_interrupt_broadcast_and_supersede_channel_cards(
        self, isolated_inbox: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sid = "63bc056f-1732-41bb-8fb8-0866f6cc1103"
        conv_key = "feishu:default:oc_rt_1"

        agy_app = tmp_path / "agy-app"
        agy_app.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(agy_app))
        brain = tmp_path / "agy-brain"
        (brain / sid).mkdir(parents=True, exist_ok=True)
        (brain / sid / "transcript.jsonl").write_text("{}\n", encoding="utf-8")
        monkeypatch.setattr(agy_store, "brain_root", lambda: brain)
        monkeypatch.setattr(agy_store, "transcript_path", lambda s: brain / s / "transcript.jsonl")
        monkeypatch.setattr(agy_store, "conversation_exists", lambda s: s == sid)
        monkeypatch.setattr(agy_store, "session_directory", lambda s: str(tmp_path))
        monkeypatch.setattr(workbench_queue, "queue_dir", lambda s: tmp_path / "queues" / s)

        now_ms = int(time.time() * 1000)
        card_records = [
            _rec(
                sid,
                "r-card-1",
                1,
                "tool.result",
                {"status": "ok", "body": _card_json("是否发布版本？")},
                ts_ms=now_ms - 5_000,
            )
        ]
        monkeypatch.setattr(
            record_reader,
            "read_records",
            lambda _sid, after=0, limit=200, tail=False: list(card_records),
        )

        class _FakeOntoSvc:
            def get_session(self, s: str):
                if s == sid:
                    return SimpleNamespace(extra={"conv_key": conv_key})
                return None

            def enqueue_or_dispatch_next_task(self, **kwargs):
                return {"session_id": sid, "status": "activating", "text": "ok", "items": [], "queue_rev": 1}

            def interrupt_and_restart_send(self, **kwargs):
                return {
                    "session_id": sid,
                    "mode": "interrupted_and_dispatched",
                    "interrupted": True,
                    "abort_epoch": 2,
                }

        monkeypatch.setattr("frago.session.service.get_default_session_service", lambda: _FakeOntoSvc())
        monkeypatch.setattr(
            workbench_queue,
            "get_queue_atomic_snapshot",
            lambda _sid, evaluate_state=False: {
                "items": [],
                "queue_rev": 1,
                "abort_epoch": 2,
                "queue_suspended": False,
                "block_reason": None,
            },
        )

        broadcasts: list[dict[str, Any]] = []
        patched_cards: list[dict[str, Any]] = []

        async def _fake_broadcast(counts=None, *, action="refresh", proposal_id=None, session_id=None):
            broadcasts.append(
                {
                    "counts": counts,
                    "action": action,
                    "proposal_id": proposal_id,
                    "session_id": session_id,
                }
            )

        def _fake_patch(items, *, status: str, summary_text: str = "", **kwargs):
            for it in items:
                patched_cards.append(
                    {
                        "proposal_id": it["proposal_id"],
                        "status": status,
                        "summary_text": summary_text,
                        "source_surface": kwargs.get("source_surface"),
                    }
                )

        monkeypatch.setattr("frago.server.websocket.broadcast_decision_inbox_update", _fake_broadcast)
        monkeypatch.setattr(channel_card_coordinator, "trigger_patch_card_for_items", _fake_patch)

        app = FastAPI()
        app.include_router(workbench_route.router, prefix="/api")
        client = TestClient(app, base_url="http://127.0.0.1:8093", client=("127.0.0.1", 50000))
        svc = get_decision_inbox_service()

        # 1) 原会话点卡作答 -> 广播 decision_inbox_update + 目标飞书卡联动落盘 resolved 并回刷绿卡，
        #    允许自动替代的 webui 渠道卡与搁置影子均 superseded，其余并行飞书持久卡受 v1.5.174 保护保持 pending
        ch0_feishu = svc.register_channel_card(
            card={"type": "single-choice", "question": "另一张并行飞书卡？", "options": [{"key": "A", "label": "方案 A"}]},
            conv_key=conv_key,
            channel="feishu",
            turn_marker="tm_rt_0_fs",
            session_id=sid,
            now=time.time() - 30.0,
        )
        svc.bind_delivery_result(ch0_feishu["proposal_id"], external_message_id="om_rt_0_fs", channel="feishu", conv_key=conv_key)
        ch1 = svc.register_channel_card(
            card={"type": "single-choice", "question": "是否发布版本？", "options": [{"key": "A", "label": "方案 A"}]},
            conv_key=conv_key,
            channel="webui",
            turn_marker="tm_rt_1",
            session_id=sid,
            now=time.time() - 20.0,
        )
        svc.bind_delivery_result(ch1["proposal_id"], external_message_id="om_rt_1", channel="webui", conv_key=conv_key)
        ch1_feishu = svc.register_channel_card(
            card={"type": "single-choice", "question": "飞书持久化卡？", "options": [{"key": "A", "label": "方案 A"}]},
            conv_key=conv_key,
            channel="feishu",
            turn_marker="tm_rt_1_fs",
            session_id=sid,
            now=time.time() - 10.0,
        )
        svc.bind_delivery_result(ch1_feishu["proposal_id"], external_message_id="om_rt_1_fs", channel="feishu", conv_key=conv_key)
        shadow1 = svc.propose(
            question="是否发布版本？",
            source="session",
            dedup_key=f"session:{sid}",
            session_id=sid,
        )
        svc.snooze(shadow1["proposal_id"])

        r1 = client.post(
            f"/api/workbench/sessions/{sid}/send",
            json={"text": "【answer】A · 方案 A —— 按方案 A 执行", "card_record_id": "r-card-1", "card_session_id": sid},
        )
        assert r1.status_code == 200
        assert svc.get(ch1["proposal_id"])["status"] == "superseded"
        assert svc.get(shadow1["proposal_id"])["status"] == "superseded"
        assert svc.get(ch1_feishu["proposal_id"])["status"] == "resolved"
        assert svc.get(ch0_feishu["proposal_id"])["status"] == "pending"
        assert any(
            p["proposal_id"] == ch1_feishu["proposal_id"]
            and p["status"] == "answered"
            and p["source_surface"] == "webui"
            for p in patched_cards
        )
        assert any(p["proposal_id"] == ch1["proposal_id"] and p["status"] == "superseded" for p in patched_cards)
        assert any(b["action"] == "session_reply" and b["session_id"] == sid for b in broadcasts)

        # 2) 原会话直接发普通文字回复 -> 作废非持久化渠道旧卡并实时广播，飞书持久化卡继续保持 pending
        broadcasts.clear()
        patched_cards.clear()
        ch2 = svc.register_channel_card(
            card={"type": "single-choice", "question": "确认第二轮？", "options": [{"key": "A", "label": "好"}]},
            conv_key=conv_key,
            channel="webui",
            turn_marker="tm_rt_2",
            session_id=sid,
        )
        svc.bind_delivery_result(ch2["proposal_id"], external_message_id="om_rt_2", channel="webui", conv_key=conv_key)

        r2 = client.post(f"/api/workbench/sessions/{sid}/send", json={"text": "好的，按方案 A 继续"})
        assert r2.status_code == 200
        assert svc.get(ch2["proposal_id"])["status"] == "superseded"
        assert svc.get(ch0_feishu["proposal_id"])["status"] == "pending"
        assert any(p["proposal_id"] == ch2["proposal_id"] and p["status"] == "superseded" for p in patched_cards)
        assert any(b["action"] == "session_reply" and b["session_id"] == sid for b in broadcasts)

        # 3) 原会话打断并发送 -> 作废非持久化渠道旧卡并实时广播，飞书持久化卡继续保持 pending
        broadcasts.clear()
        patched_cards.clear()
        ch3 = svc.register_channel_card(
            card={"type": "single-choice", "question": "确认第三轮？", "options": [{"key": "A", "label": "好"}]},
            conv_key=conv_key,
            channel="webui",
            turn_marker="tm_rt_3",
            session_id=sid,
        )
        svc.bind_delivery_result(ch3["proposal_id"], external_message_id="om_rt_3", channel="webui", conv_key=conv_key)

        r3 = client.post(f"/api/workbench/sessions/{sid}/interrupt-send", json={"text": "先停一下，换方案 B"})
        assert r3.status_code == 200
        assert svc.get(ch3["proposal_id"])["status"] == "superseded"
        assert svc.get(ch0_feishu["proposal_id"])["status"] == "pending"
        assert any(p["proposal_id"] == ch3["proposal_id"] and p["status"] == "superseded" for p in patched_cards)
        assert any(b["action"] == "session_interrupt_reply" and b["session_id"] == sid for b in broadcasts)

    def test_stream_bridge_broadcasts_on_new_card_and_cli_reply_and_ignores_async_callback(
        self, isolated_inbox: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sid = "ses-stream-bridge-1"
        svc = get_decision_inbox_service()
        broadcasts: list[dict[str, Any]] = []
        patched: list[dict[str, Any]] = []

        async def _fake_broadcast(counts=None, *, action="refresh", proposal_id=None, session_id=None):
            broadcasts.append({"action": action, "proposal_id": proposal_id, "session_id": session_id})

        async def _fake_ws_broadcast(_msg):
            return None

        def _fake_patch(items, *, status: str, summary_text: str):
            for it in items:
                patched.append({"proposal_id": it["proposal_id"], "status": status})

        monkeypatch.setattr("frago.server.websocket.broadcast_decision_inbox_update", _fake_broadcast)
        monkeypatch.setattr("frago.server.services.workbench_stream_bridge.manager.broadcast", _fake_ws_broadcast)
        monkeypatch.setattr(channel_card_coordinator, "trigger_patch_card_for_items", _fake_patch)
        monkeypatch.setattr(workbench_route, "_resolve_session_conv_key_for_decisions", lambda _s: None)

        async def _run() -> None:
            loop = asyncio.get_running_loop()
            bridge = WorkbenchStreamBridge(loop=loop)
            monkeypatch.setattr(bridge, "_trigger_the_observer", lambda _s, _r: None)

            # 1) 会话中新产生未答决策卡 -> 实时广播 session_card_created
            bridge._on_new_records(
                sid,
                [
                    {
                        "id": "r-new-card",
                        "kind": "tool.result",
                        "agent_path": [],
                        "ts": int(time.time() * 1000),
                        "payload": {"status": "ok", "body": _card_json("新弹出的决策卡？")},
                    }
                ],
            )
            await asyncio.sleep(0.05)
            assert any(
                b["action"] == "session_card_created" and b["session_id"] == sid for b in broadcasts
            )

            # 2) 纯异步回调注入与队友中继消息 -> 不触发决策消退广播，也不作废渠道卡
            broadcasts.clear()
            ch = svc.register_channel_card(
                card={"type": "single-choice", "question": "新弹出的决策卡？", "options": [{"key": "A", "label": "好"}]},
                conv_key="webui:cli_1",
                channel="webui",
                turn_marker="tm_cli_1",
                session_id=sid,
            )
            svc.bind_delivery_result(ch["proposal_id"], external_message_id="om_cli_1", channel="webui")
            ch_feishu = svc.register_channel_card(
                card={"type": "single-choice", "question": "飞书持久化决策卡？", "options": [{"key": "A", "label": "好"}]},
                conv_key="feishu:default:oc_cli_1",
                channel="feishu",
                turn_marker="tm_cli_1_fs",
                session_id=sid,
            )
            svc.bind_delivery_result(ch_feishu["proposal_id"], external_message_id="om_cli_1_fs", channel="feishu")
            bridge._on_new_records(
                sid,
                [
                    {
                        "id": "r-cb-only",
                        "kind": "user.say",
                        "agent_path": [],
                        "ts": int(time.time() * 1000),
                        "payload": {"text": "<frago-async-callbacks><frago-async-callback>done</frago-async-callback></frago-async-callbacks>"},
                    },
                    {
                        "id": "r-team-relay",
                        "kind": "user.say",
                        "agent_path": [],
                        "ts": int(time.time() * 1000),
                        "payload": {"text": "【frago team】队友发来同步"},
                    },
                ],
            )
            await asyncio.sleep(0.05)
            assert broadcasts == []
            assert svc.get(ch["proposal_id"])["status"] == "pending"
            assert svc.get(ch_feishu["proposal_id"])["status"] == "pending"

            # 3) CLI 人类直接回复落盘 -> 作废非持久化渠道旧卡 + 触发 patch_card + 实时广播，飞书持久化卡受 v1.5.174 保护保持 pending
            bridge._on_new_records(
                sid,
                [
                    {
                        "id": "r-cli-human",
                        "kind": "user.say",
                        "agent_path": [],
                        "ts": int(time.time() * 1000),
                        "payload": {"text": "选方案 A，继续执行"},
                    }
                ],
            )
            await asyncio.sleep(0.05)
            assert svc.get(ch["proposal_id"])["status"] == "superseded"
            assert svc.get(ch_feishu["proposal_id"])["status"] == "pending"
            assert any(p["proposal_id"] == ch["proposal_id"] and p["status"] == "superseded" for p in patched)
            assert any(
                b["action"] == "session_reply_recorded" and b["session_id"] == sid for b in broadcasts
            )

        asyncio.run(_run())
