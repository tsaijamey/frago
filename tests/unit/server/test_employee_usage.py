"""Verify `/api/employees` MRU sorting backed by real session history and launch invalidation."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from frago.agent_driver.tmux_session import tmux_name_for
from frago.employee import EmployeePostRecord, save_post
from frago.server.routes import workbench as workbench_routes
from frago.server.services import (
    coreagent_runner,
    employee_usage,
    tmux_sessions_service,
    workbench_new_session,
)
from frago.session import record_reader
from frago.session.record_reader import SessionCard


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    emp_dir = tmp_path / "employees"
    emp_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FRAGO_EMPLOYEES_DIR", str(emp_dir))
    employee_usage.invalidate_employee_usage_cache()
    from frago.server.app import create_app

    return TestClient(create_app(), base_url="http://127.0.0.1:8093", client=("127.0.0.1", 50000))


def test_list_employees_orders_by_session_last_used_at_desc(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    save_post(EmployeePostRecord(member_post_id="alpha-bot", title="Alpha"))
    save_post(EmployeePostRecord(member_post_id="beta-bot", title="Beta"))
    save_post(EmployeePostRecord(member_post_id="gamma-bot", title="Gamma"))
    save_post(EmployeePostRecord(member_post_id="delta-bot", title="Delta"))

    cards = [
        SessionCard(
            session_id="s-beta",
            family="claude-code",
            title="Beta task",
            directory="/tmp",
            created_at=1_700_000_100_000,
            last_active_at=1_700_000_200_000,
            employee_id="beta-bot",
        ),
        SessionCard(
            session_id="s-gamma",
            family="codex",
            title="Gamma task",
            directory="/tmp",
            created_at=1_700_000_300_000,
            last_active_at=1_700_000_500_000,
            employee_id="gamma-bot",
        ),
        # Worker card should not propagate employee via parent fallback
        SessionCard(
            session_id="w-alpha",
            family="claude-code",
            title="Worker",
            directory="/tmp",
            created_at=1_700_000_900_000,
            last_active_at=1_700_000_999_000,
            origin="worker",
            parent_session_id="s-beta",
            employee_id=None,
        ),
    ]
    monkeypatch.setattr(record_reader, "list_sessions", lambda: cards)

    res = client.get("/api/employees")
    assert res.status_code == 200
    items = res.json()["employees"]
    assert [e["member_post_id"] for e in items] == [
        "gamma-bot",
        "beta-bot",
        "alpha-bot",
        "delta-bot",
    ]
    assert items[0]["last_used_at"] is not None
    assert items[1]["last_used_at"] is not None
    assert items[2]["last_used_at"] is None
    assert items[3]["last_used_at"] is None


def test_create_employee_session_promotes_employee_immediately(
    client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    save_post(EmployeePostRecord(member_post_id="alpha-bot", title="Alpha", cwd=str(tmp_path)))
    save_post(EmployeePostRecord(member_post_id="zeta-bot", title="Zeta", cwd=str(tmp_path)))
    monkeypatch.setattr(record_reader, "list_sessions", lambda: [])

    # Before launch: alphabetical fallback puts alpha-bot first
    before = client.get("/api/employees").json()["employees"]
    assert [e["member_post_id"] for e in before] == ["alpha-bot", "zeta-bot"]

    # Mock session start & context block
    class _FakeService:
        def build_business_context_block(self, _post_id: str) -> str:
            return "<frago-employee>ctx</frago-employee>"

    monkeypatch.setattr("frago.server.routes.workbench.EmployeeOntologyService", _FakeService)
    monkeypatch.setattr(
        workbench_new_session,
        "start_with_id",
        lambda agent_type, cwd, prompt, *, session_id: workbench_new_session.PendingLaunch(
            handle=session_id,
            agent_type=agent_type,
            display_name="Claude Code",
            cwd=cwd,
            session_id=session_id,
        ),
    )

    resp = client.post(
        "/api/workbench/sessions",
        json={"agent": "claude", "cwd": str(tmp_path), "text": "hi", "employee": "zeta-bot"},
    )
    assert resp.status_code == 201

    after = client.get("/api/employees").json()["employees"]
    assert [e["member_post_id"] for e in after] == ["zeta-bot", "alpha-bot"]
    assert after[0]["last_used_at"] is not None


def test_list_employees_returns_session_counts_with_lineage_and_dedup(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    save_post(
        EmployeePostRecord(
            member_post_id="alpha-bot",
            title="Alpha",
            active_session_ids=["s-unflushed"],
        )
    )
    save_post(
        EmployeePostRecord(
            member_post_id="beta-bot",
            title="Beta",
            active_session_ids=["s-active-slot"],
        )
    )
    save_post(EmployeePostRecord(member_post_id="idle-bot", title="Idle"))

    cards = [
        SessionCard(
            session_id="s-beta-run",
            family="claude-code",
            title="Beta running",
            directory="/tmp",
            created_at=1_700_000_100_000,
            last_active_at=1_700_000_200_000,
            status="running",
            employee_id="beta-bot",
        ),
        # 重复 session_id 应去重，不能重复计数
        SessionCard(
            session_id="s-beta-run",
            family="opencode",
            title="Beta running dup",
            directory="/tmp",
            created_at=1_700_000_100_000,
            last_active_at=1_700_000_200_000,
            status="running",
            employee_id="beta-bot",
        ),
        # branch 继承归属 beta-bot，且已结束
        SessionCard(
            session_id="s-beta-branch",
            family="claude-code",
            title="Beta branch",
            directory="/tmp",
            created_at=1_700_000_120_000,
            last_active_at=1_700_000_220_000,
            status="done",
            origin="human",
            relation="branch",
            parent_session_id="s-beta-run",
            employee_id=None,
        ),
        # 来自 active_session_ids 且已完结：total +1, active +0
        SessionCard(
            session_id="s-active-slot",
            family="codex",
            title="Slot finished",
            directory="/tmp",
            created_at=1_700_000_130_000,
            last_active_at=1_700_000_230_000,
            status="done",
            employee_id=None,
        ),
        # 普通 worker 不应继承 beta-bot 计数
        SessionCard(
            session_id="w-beta",
            family="claude-code",
            title="Worker",
            directory="/tmp",
            created_at=1_700_000_900_000,
            last_active_at=1_700_000_999_000,
            status="running",
            origin="worker",
            parent_session_id="s-beta-run",
            employee_id=None,
        ),
    ]
    monkeypatch.setattr(
        tmux_sessions_service,
        "open_session_names",
        lambda: {tmux_name_for("s-beta-run")},
    )
    monkeypatch.setattr(coreagent_runner, "live_states", lambda: {})
    monkeypatch.setattr(record_reader, "list_sessions", lambda: cards)

    res = client.get("/api/employees")
    assert res.status_code == 200
    by_id = {item["member_post_id"]: item for item in res.json()["employees"]}

    assert by_id["beta-bot"]["session_counts"] == {"active": 1, "total": 3}
    # alpha-bot 含一条尚未落盘到 record_reader 的 active_session_ids
    assert by_id["alpha-bot"]["session_counts"] == {"active": 1, "total": 1}
    assert by_id["idle-bot"]["session_counts"] == {"active": 0, "total": 0}


def test_list_employees_counts_apply_liveness_closing_and_need_decision(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    save_post(EmployeePostRecord(member_post_id="beta-bot", title="Beta"))

    captured_liveness: list[Mapping[str, bool] | None] = []
    cards = [
        # 1. 真实存活在 tmux：active +1
        SessionCard(
            session_id="s-live",
            family="claude-code",
            title="Live tmux",
            directory="/tmp",
            created_at=1_700_000_100_000,
            last_active_at=1_700_000_200_000,
            status="running",
            employee_id="beta-bot",
        ),
        # 2. transcript 遗留 running，但既不在 tmux 也不在 coreagent 实时态 -> 收口为非活跃
        SessionCard(
            session_id="s-stale",
            family="claude-code",
            title="Stale running",
            directory="/tmp",
            created_at=1_700_000_110_000,
            last_active_at=1_700_000_210_000,
            status="running",
            employee_id="beta-bot",
        ),
        # 3. status=done 且 observer 处于 need_decision -> 待拍板不混算进运行中 active
        SessionCard(
            session_id="s-need-decision",
            family="codex",
            title="Waiting decision",
            directory="/tmp",
            created_at=1_700_000_120_000,
            last_active_at=1_700_000_220_000,
            status="done",
            employee_id="beta-bot",
        ),
    ]

    def _fake_list_sessions(*, liveness=None):
        captured_liveness.append(liveness)
        return cards

    monkeypatch.setattr(
        tmux_sessions_service,
        "open_session_names",
        lambda: {tmux_name_for("s-live")},
    )
    monkeypatch.setattr(coreagent_runner, "live_states", lambda: {})
    monkeypatch.setattr(
        workbench_routes,
        "_observer_slots_state",
        lambda _sid, _family: (False, False),
    )
    monkeypatch.setattr(
        workbench_routes,
        "_session_needs_decision",
        lambda card, **_kwargs: card.session_id == "s-need-decision",
    )
    monkeypatch.setattr(record_reader, "list_sessions", _fake_list_sessions)

    res = client.get("/api/employees")
    assert res.status_code == 200
    assert len(captured_liveness) == 1
    live_map = captured_liveness[0]
    assert isinstance(live_map, Mapping)
    assert live_map["s-live"] is True
    assert live_map["s-stale"] is False
    assert list(live_map) == ["s-live"]

    by_id = {item["member_post_id"]: item for item in res.json()["employees"]}
    assert by_id["beta-bot"]["session_counts"] == {"active": 1, "total": 3}


def test_list_employees_counts_match_sessions_route_for_schedule_and_done_tasks(
    client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`/api/employees` 的牌面 active/total 口径与 `/api/employees/{id}/sessions` 对齐。"""
    monkeypatch.setenv("FRAGO_HOME", str(tmp_path / "frago_home"))
    save_post(EmployeePostRecord(member_post_id="ops-bot", title="Ops"))

    cards = [
        # local_ops / schedule 来源即使未显式置 origin=schedule 也不应触发 need_decision
        SessionCard(
            session_id="s-local-ops",
            family="claude-code",
            title="Local ops",
            directory="/tmp",
            created_at=1_700_000_100_000,
            last_active_at=1_700_000_200_000,
            last_reply_at=1_700_000_200_000,
            status="done",
            last_kind="agent.say",
            origin="human",
            employee_id="ops-bot",
        ),
        # 全任务已办结 + 未在跑，不应误判为活跃
        SessionCard(
            session_id="s-all-done",
            family="codex",
            title="All done",
            directory="/tmp",
            created_at=1_700_000_300_000,
            last_active_at=1_700_000_400_000,
            last_reply_at=1_700_000_400_000,
            status="done",
            last_kind="agent.say",
            origin="human",
            employee_id="ops-bot",
        ),
    ]
    monkeypatch.setattr(tmux_sessions_service, "open_session_names", lambda: set())
    monkeypatch.setattr(coreagent_runner, "live_states", lambda: {})
    monkeypatch.setattr(record_reader, "list_sessions", lambda **_kw: cards)
    monkeypatch.setattr(
        "frago.server.routes.workbench.workbench_groups.local_ops_session_ids",
        lambda: {"s-local-ops"},
    )
    monkeypatch.setattr(
        workbench_routes,
        "_observer_slots_state",
        lambda sid, _fam: (False, sid == "s-all-done"),
    )
    monkeypatch.setattr(workbench_routes, "_keep_watching_only", lambda _alive: None)

    emp_res = client.get("/api/employees")
    assert emp_res.status_code == 200
    ops_emp = next(e for e in emp_res.json()["employees"] if e["member_post_id"] == "ops-bot")

    sess_res = client.get("/api/employees/ops-bot/sessions")
    assert sess_res.status_code == 200
    sess_body = sess_res.json()

    assert ops_emp["session_counts"] == {
        "active": sess_body["active_count"],
        "total": sess_body["total"],
    }
    assert ops_emp["session_counts"] == {"active": 0, "total": 2}


def test_picker_view_does_not_scan_sessions_or_data_slots_and_uses_memory_snapshot(
    client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`GET /api/employees?view=picker` 不扫描会话与领地目录，冷启动返回 null 且热快照即时生效。"""
    from frago.server.routes import employees as employees_routes

    save_post(
        EmployeePostRecord(
            member_post_id="alpha-bot",
            title="Alpha",
            agent_kernel="claude",
            description="Alpha desc",
            cwd=str(tmp_path),
            data_slots=["data/alpha"],
        )
    )
    save_post(
        EmployeePostRecord(
            member_post_id="beta-bot",
            title="Beta",
            agent_kernel="codex",
            description="Beta desc",
            cwd=str(tmp_path),
            data_slots=["data/beta"],
        )
    )

    def _forbid(*_args, **_kwargs):
        raise AssertionError("picker view MUST NOT scan sessions or data slots")

    monkeypatch.setattr(record_reader, "list_sessions", _forbid)
    monkeypatch.setattr(employees_routes, "scan_data_slot_entries", _forbid)

    cold_res = client.get("/api/employees?view=picker")
    assert cold_res.status_code == 200
    cold_body = cold_res.json()
    assert cold_body["total"] == 2
    assert [e["member_post_id"] for e in cold_body["employees"]] == ["alpha-bot", "beta-bot"]
    for item in cold_body["employees"]:
        assert item["last_used_at"] is None
        assert "data_summary" not in item
        assert "session_counts" not in item
        for field in (
            "member_post_id",
            "title",
            "agent_kernel",
            "description",
            "work_scope",
            "cwd",
            "knowledge_domains",
            "recipes",
            "data_slots",
            "active_session_ids",
            "allowed_commands",
        ):
            assert field in item

    # 记录一次近期启用事件：picker 视图立刻按最新内存快照置顶，仍不触碰 list_sessions
    employee_usage.invalidate_employee_usage_cache("beta-bot")
    warm_res = client.get("/api/employees?view=picker")
    assert warm_res.status_code == 200
    warm_items = warm_res.json()["employees"]
    assert [e["member_post_id"] for e in warm_items] == ["beta-bot", "alpha-bot"]
    assert warm_items[0]["last_used_at"] is not None
    assert warm_items[1]["last_used_at"] is None


def test_picker_view_empty_directory_seeds_builtin_starter_employees(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """零员工目录访问 `?view=picker` 按播种标记体系补落装机自带员工（不再补落 `stock`），且不扫描会话。"""
    monkeypatch.setattr(
        record_reader,
        "list_sessions",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("must not scan sessions")),
    )
    res = client.get("/api/employees?view=picker")
    assert res.status_code == 200
    body = res.json()
    assert body["total"] == 2
    ids = [e["member_post_id"] for e in body["employees"]]
    assert ids == ["hr", "personal-assistant"]
    assert "stock" not in ids


def test_full_view_eliminates_duplicate_list_posts_and_prunes_observer_slots(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """全量列表在非空目录仅调用一次 `list_posts`，且无活跃子工时不读 `_observer_slots_state`。"""
    from frago.server.routes import employees as employees_routes

    save_post(EmployeePostRecord(member_post_id="alpha-bot", title="Alpha"))
    real_list_posts = employees_routes.list_posts
    list_posts_calls = 0

    def _counting_list_posts():
        nonlocal list_posts_calls
        list_posts_calls += 1
        return real_list_posts()

    observer_calls = 0

    def _counting_observer(_sid: str, _fam: str) -> tuple[bool, bool]:
        nonlocal observer_calls
        observer_calls += 1
        return (False, False)

    cards = [
        SessionCard(
            session_id="s-done-1",
            family="claude-code",
            title="Done 1",
            directory="/tmp",
            created_at=1_700_000_100_000,
            last_active_at=1_700_000_200_000,
            status="done",
            lifecycle_state="completed",
            employee_id="alpha-bot",
        ),
        SessionCard(
            session_id="s-run-1",
            family="claude-code",
            title="Run 1",
            directory="/tmp",
            created_at=1_700_000_300_000,
            last_active_at=1_700_000_400_000,
            status="running",
            lifecycle_state="running",
            employee_id="alpha-bot",
        ),
    ]
    monkeypatch.setattr(employees_routes, "list_posts", _counting_list_posts)
    monkeypatch.setattr(workbench_routes, "_observer_slots_state", _counting_observer)
    monkeypatch.setattr(workbench_routes, "_dispatch_states_by_caller", lambda **_kw: (set(), set()))
    monkeypatch.setattr(tmux_sessions_service, "open_session_names", lambda: {tmux_name_for("s-run-1")})
    monkeypatch.setattr(coreagent_runner, "live_states", lambda: {})
    monkeypatch.setattr(record_reader, "list_sessions", lambda **_kw: cards)

    res = client.get("/api/employees")
    assert res.status_code == 200
    assert list_posts_calls == 1
    assert observer_calls == 0
    alpha = res.json()["employees"][0]
    assert alpha["session_counts"] == {"active": 1, "total": 2}


def test_full_view_swr_returns_stale_immediately_and_refreshes_in_background(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """缓存过期时立即返回旧内存快照（SWR），并在后台单飞线程异步刷新。"""
    import threading

    save_post(EmployeePostRecord(member_post_id="alpha-bot", title="Alpha"))
    save_post(EmployeePostRecord(member_post_id="beta-bot", title="Beta"))

    phase1_cards = [
        SessionCard(
            session_id="s-alpha",
            family="claude-code",
            title="Alpha",
            directory="/tmp",
            created_at=1_700_000_100_000,
            last_active_at=1_700_000_200_000,
            status="done",
            lifecycle_state="completed",
            employee_id="alpha-bot",
        )
    ]
    phase2_cards = [
        SessionCard(
            session_id="s-beta",
            family="claude-code",
            title="Beta",
            directory="/tmp",
            created_at=1_700_000_500_000,
            last_active_at=1_700_000_900_000,
            status="done",
            lifecycle_state="completed",
            employee_id="beta-bot",
        )
    ]

    refreshed = threading.Event()
    gate = threading.Event()
    call_count = 0

    def _fake_list_sessions(**_kw):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return phase1_cards
        gate.wait(timeout=3.0)
        refreshed.set()
        return phase2_cards

    monkeypatch.setattr(tmux_sessions_service, "open_session_names", lambda: set())
    monkeypatch.setattr(coreagent_runner, "live_states", lambda: {})
    monkeypatch.setattr(record_reader, "list_sessions", _fake_list_sessions)

    # 1. 冷启动首拉 -> alpha-bot 置顶
    first = client.get("/api/employees")
    assert first.status_code == 200
    assert [e["member_post_id"] for e in first.json()["employees"]] == ["alpha-bot", "beta-bot"]
    assert call_count == 1

    # 2. 人为过期 TTL -> 立刻返回旧快照（不阻塞在 gate 上）
    employee_usage._cached_at -= employee_usage._CACHE_TTL_S + 5.0
    stale = client.get("/api/employees")
    assert stale.status_code == 200
    assert [e["member_post_id"] for e in stale.json()["employees"]] == ["alpha-bot", "beta-bot"]

    # 3. 放行后台刷新线程并等待完成 -> 下次请求拿到新快照 beta-bot 置顶
    gate.set()
    assert refreshed.wait(timeout=3.0)
    # 留出极短时间让 worker 获取 _lock 落回内存快照
    import time

    deadline = time.monotonic() + 2.0
    latest_ids: list[str] = []
    while time.monotonic() < deadline:
        latest = client.get("/api/employees")
        latest_ids = [e["member_post_id"] for e in latest.json()["employees"]]
        if latest_ids == ["beta-bot", "alpha-bot"]:
            break
        time.sleep(0.02)
    assert latest_ids == ["beta-bot", "alpha-bot"]
    assert call_count == 2


def test_full_view_singleflight_coalesces_concurrent_cold_requests(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """并发冷请求由 Singleflight 合并，仅执行一次全量扫描。"""
    import time
    from concurrent.futures import ThreadPoolExecutor

    emp_dir = tmp_path / "employees"
    emp_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FRAGO_EMPLOYEES_DIR", str(emp_dir))
    employee_usage.invalidate_employee_usage_cache()

    rec = EmployeePostRecord(member_post_id="alpha-bot", title="Alpha")
    save_post(rec)

    scan_count = 0

    def _slow_list_sessions(**_kw):
        nonlocal scan_count
        scan_count += 1
        time.sleep(0.12)
        return [
            SessionCard(
                session_id="s-1",
                family="claude-code",
                title="One",
                directory="/tmp",
                created_at=1_700_000_100_000,
                last_active_at=1_700_000_500_000,
                status="done",
                lifecycle_state="completed",
                employee_id="alpha-bot",
            )
        ]

    monkeypatch.setattr(tmux_sessions_service, "open_session_names", lambda: set())
    monkeypatch.setattr(coreagent_runner, "live_states", lambda: {})
    monkeypatch.setattr(record_reader, "list_sessions", _slow_list_sessions)

    with ThreadPoolExecutor(max_workers=5) as pool:
        futures = [pool.submit(employee_usage.get_employee_usage_summary, [rec]) for _ in range(5)]
        results = [f.result(timeout=5.0) for f in futures]

    assert scan_count == 1
    for ms_map, cnt_map in results:
        assert ms_map["alpha-bot"] == 1_700_000_500_000
        assert cnt_map["alpha-bot"] == {"active": 0, "total": 1}


def test_usage_cache_writes_zero_sidecar_disk_files(
    client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """用量 SWR 缓存严格驻留进程内存，绝不在磁盘新建任何旁路缓存文件。"""
    frago_home = tmp_path / "frago_home"
    frago_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FRAGO_HOME", str(frago_home))
    save_post(EmployeePostRecord(member_post_id="alpha-bot", title="Alpha"))
    monkeypatch.setattr(record_reader, "list_sessions", lambda **_kw: [])
    monkeypatch.setattr(tmux_sessions_service, "open_session_names", lambda: set())
    monkeypatch.setattr(coreagent_runner, "live_states", lambda: {})

    before_files = {p.relative_to(tmp_path) for p in tmp_path.rglob("*") if p.is_file()}
    assert client.get("/api/employees?view=picker").status_code == 200
    assert client.get("/api/employees").status_code == 200
    employee_usage.invalidate_employee_usage_cache("alpha-bot")
    assert client.get("/api/employees?view=picker").status_code == 200
    after_files = {p.relative_to(tmp_path) for p in tmp_path.rglob("*") if p.is_file()}

    assert after_files == before_files


def test_get_employee_detail_reuses_loaded_ledger_and_supports_include_available_false(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`GET /api/employees/{id}` 仅解析一次 ledger YAML，并支持 `include_available=false`。"""
    from frago.employee import service as employee_service_mod
    from frago.employee.store import EmployeeLedger, save_ledger
    from frago.server.routes import employees as employees_routes

    save_post(EmployeePostRecord(member_post_id="alpha-bot", title="Alpha", description="Desc"))
    save_ledger(EmployeeLedger(member_post_id="alpha-bot"))

    real_load_ledger = employees_routes.load_ledger
    ledger_calls = 0

    def _counting_load_ledger(*args, **kwargs):
        nonlocal ledger_calls
        ledger_calls += 1
        return real_load_ledger(*args, **kwargs)

    avail_calls = 0
    real_avail = employees_routes.list_available_resources

    def _counting_avail():
        nonlocal avail_calls
        avail_calls += 1
        return real_avail()

    monkeypatch.setattr(employees_routes, "load_ledger", _counting_load_ledger)
    monkeypatch.setattr(employee_service_mod, "load_ledger", _counting_load_ledger)
    monkeypatch.setattr(employees_routes, "list_available_resources", _counting_avail)

    # 1. 默认无参（100% 向后兼容）：含 available_resources，且 ledger 仅解析一次
    res_full = client.get("/api/employees/alpha-bot")
    assert res_full.status_code == 200
    body_full = res_full.json()
    assert ledger_calls == 1
    assert avail_calls == 1
    assert "available_resources" in body_full
    assert body_full["ledger"] is not None
    assert "<frago-employee" in body_full["business_context_block"]

    # 2. 按需裁剪 include_available=false：跳过 list_available_resources，ledger 仍仅解析一次
    ledger_calls = 0
    avail_calls = 0
    res_lite = client.get("/api/employees/alpha-bot?include_available=false")
    assert res_lite.status_code == 200
    body_lite = res_lite.json()
    assert ledger_calls == 1
    assert avail_calls == 0
    assert "available_resources" not in body_lite
    assert body_lite["ledger"] is not None
    assert "<frago-employee" in body_lite["business_context_block"]


def test_employee_work_summary_active_tasks_projects_waiting_reason(
    client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PM-RELEASE-20261221-ANSWERED-CARD-STATUS-1：员工看板 active_tasks 透出 waiting_reason 且保持 need_decision 正交。"""
    from frago.session import service as session_service_mod
    from frago.session.service import SessionOntologyService
    from frago.session.store import SessionOntologyStore

    save_post(EmployeePostRecord(member_post_id="pm-bot", title="PM"))
    save_post(EmployeePostRecord(member_post_id="dev-bot", title="Dev"))

    store = SessionOntologyStore(store_path=tmp_path / "session-ontology-store.json")
    onto_svc = SessionOntologyService(store=store)

    sid_collab_parent = "emp-parent-end-turn-001"
    sid_collab_child = "emp-child-running-002"
    sid_pending_card = "emp-pending-card-003"
    sid_running = "emp-running-004"

    onto_svc.start_turn(sid_collab_parent, agent_kernel_id="agy", origin="web")
    onto_svc.yield_awaiting_input(session_id=sid_collab_parent, waiting_reason="end_turn")

    onto_svc.start_turn(sid_collab_child, agent_kernel_id="agy", origin="worker")

    onto_svc.start_turn(sid_pending_card, agent_kernel_id="agy", origin="web")
    onto_svc.yield_awaiting_input(
        session_id=sid_pending_card, waiting_reason="pending_decision_card"
    )

    onto_svc.start_turn(sid_running, agent_kernel_id="agy", origin="web")

    cards = [
        SessionCard(
            session_id=sid_collab_parent,
            family="agy",
            title="已选A并派发协同",
            directory=str(tmp_path),
            created_at=1_700_000_100_000,
            last_active_at=1_700_000_500_000,
            status="done",
            lifecycle_state="awaiting_input",
            employee_id="pm-bot",
        ),
        SessionCard(
            session_id=sid_collab_child,
            family="agy",
            title="后端协查子任务",
            directory=str(tmp_path),
            created_at=1_700_000_200_000,
            last_active_at=1_700_000_600_000,
            status="running",
            lifecycle_state="running",
            origin="worker",
            parent_session_id=sid_collab_parent,
            employee_id="dev-bot",
        ),
        SessionCard(
            session_id=sid_pending_card,
            family="agy",
            title="真实待拍板会话",
            directory=str(tmp_path),
            created_at=1_700_000_110_000,
            last_active_at=1_700_000_400_000,
            status="done",
            lifecycle_state="awaiting_input",
            employee_id="pm-bot",
        ),
        SessionCard(
            session_id=sid_running,
            family="agy",
            title="直接运行中会话",
            directory=str(tmp_path),
            created_at=1_700_000_120_000,
            last_active_at=1_700_000_700_000,
            status="running",
            lifecycle_state="running",
            employee_id="pm-bot",
        ),
    ]

    monkeypatch.setattr(session_service_mod, "get_default_session_service", lambda: onto_svc)
    monkeypatch.setattr(
        tmux_sessions_service,
        "open_session_names",
        lambda: {
            tmux_name_for(sid_collab_parent),
            tmux_name_for(sid_collab_child),
            tmux_name_for(sid_pending_card),
            tmux_name_for(sid_running),
        },
    )
    monkeypatch.setattr(coreagent_runner, "live_states", lambda: {})
    monkeypatch.setattr(record_reader, "list_sessions", lambda **_kw: cards)
    monkeypatch.setattr(
        workbench_routes,
        "_observer_slots_state",
        lambda _sid, _fam: (False, False),
    )
    monkeypatch.setattr(
        workbench_routes,
        "_session_needs_decision",
        lambda card, **kwargs: (
            card.session_id == sid_pending_card and not kwargs.get("has_running_worker")
        ),
    )

    res = client.get("/api/employees")
    assert res.status_code == 200
    by_emp = {e["member_post_id"]: e for e in res.json()["employees"]}
    pm_summary = by_emp["pm-bot"]["work_summary"]
    tasks_by_sid = {t["session_id"]: t for t in pm_summary["active_tasks"]}

    # 1. 普通回合结束但挂着 +1 collab：lifecycle_state=awaiting_input, waiting_reason=end_turn, need_decision=False
    assert tasks_by_sid[sid_collab_parent]["lifecycle_state"] == "awaiting_input"
    assert tasks_by_sid[sid_collab_parent]["waiting_reason"] == "end_turn"
    assert tasks_by_sid[sid_collab_parent]["need_decision"] is False
    assert tasks_by_sid[sid_collab_parent]["running_collab_count"] == 1

    # 2. 真实挂未答决策卡：lifecycle_state=awaiting_input, waiting_reason=pending_decision_card, need_decision=True
    assert tasks_by_sid[sid_pending_card]["lifecycle_state"] == "awaiting_input"
    assert tasks_by_sid[sid_pending_card]["waiting_reason"] == "pending_decision_card"
    assert tasks_by_sid[sid_pending_card]["need_decision"] is True

    # 3. 正在运行：waiting_reason 必须为 None
    assert tasks_by_sid[sid_running]["lifecycle_state"] == "running"
    assert tasks_by_sid[sid_running]["waiting_reason"] is None
    assert tasks_by_sid[sid_running]["need_decision"] is False



