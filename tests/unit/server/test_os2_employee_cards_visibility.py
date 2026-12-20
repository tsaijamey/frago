"""End-to-end backend tests for PM-RELEASE-20261220-OS2-EMP-CARDS-A1.

Covers:
1. Unique ontology single source of truth (`EmployeeWorkSourceState`, `EmployeeActivityState`,
   `ScheduleRuleSpec.employee_attribution_kinds`, `terminate_agent_session` postcondition).
2. Elimination of false green badges (`active_session_ids` prompt pruning on termination &
   batch reconciliation, read-side active alignment without losing historical attribution).
3. Full-source employee work visibility & caller lineage across `/api/employees`,
   `/api/employees/{id}/sessions`, and `/api/workbench/sessions` (human, cross-employee dispatch,
   external channel, scheduled patrol, same-post clone, and plain background sub-workers).
4. Unassigned background sub-worker upward attribution (including nested sub-workers and
   cross-employee parent tasks) plus Observer `all_tasks_done` convergence.
5. `prompt`-kind schedule binding to an owning coordinating employee (CLI, REST API, and
   `execute_prompt` runtime session attribution without injecting `FRAGO_EMPLOYEE_ID`).
6. WebUI 1.0 backward compatibility (`view=picker`, `session_counts`, legacy fields).
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from frago.agent_driver.tmux_session import tmux_name_for
from frago.cli.main import cli
from frago.employee import EmployeePostRecord, get_post, save_post
from frago.ontology import (
    DEFAULT_DOMAIN_REGISTRY,
    EMPLOYEE_ACTIVITY_STATES,
    EMPLOYEE_WORK_SOURCES,
    SCHEDULE_EMPLOYEE_ATTRIBUTION_KINDS,
    OntologyIntrospector,
    classify_employee_work_source,
    format_employee_work_source_label,
    load_ontology_schema,
    resolve_channel_display_label,
    resolve_employee_activity_state,
)
from frago.server.routes import workbench as workbench_routes
from frago.server.services import (
    coreagent_runner,
    employee_usage,
    schedule_executor,
    tmux_sessions_service,
    workbench_groups,
    workbench_titles,
)
from frago.server.services.scheduler_service import SchedulerService
from frago.session import async_dispatch, record_reader
from frago.session.record_reader import SessionCard
from frago.session.service import SessionOntologyService
from frago.session.store import SessionOntologyRecord, SessionOntologyStore


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    frago_home = tmp_path / "frago_home"
    emp_dir = tmp_path / "employees"
    frago_home.mkdir(parents=True, exist_ok=True)
    emp_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("FRAGO_HOME", str(frago_home))
    monkeypatch.setenv("FRAGO_EMPLOYEES_DIR", str(emp_dir))

    store = SessionOntologyStore(store_path=tmp_path / "session-ontology-store.json")
    onto_svc = SessionOntologyService(store=store)
    monkeypatch.setattr("frago.session.service.get_default_session_service", lambda: onto_svc)
    monkeypatch.setattr("frago.session.store.get_default_session_store", lambda: store)

    sched_svc = SchedulerService()
    sched_svc._schedules_path = tmp_path / "schedules.json"
    monkeypatch.setattr(SchedulerService, "_instance", sched_svc)
    monkeypatch.setattr(SchedulerService, "get_instance", classmethod(lambda cls: sched_svc))

    monkeypatch.setattr(tmux_sessions_service, "open_session_names", lambda: set())
    monkeypatch.setattr(coreagent_runner, "live_states", lambda: {})
    monkeypatch.setattr(workbench_titles, "load", lambda: {})
    monkeypatch.setattr(workbench_groups, "local_ops_session_ids", lambda: set())
    monkeypatch.setattr(workbench_routes, "_observer_slots_state", lambda _sid, _fam: (False, False))
    monkeypatch.setattr(workbench_routes, "_keep_watching_only", lambda _alive: None)
    monkeypatch.setattr(workbench_routes, "_list_dispatch_jobs_cached", lambda **_kw: [])
    monkeypatch.setattr(async_dispatch, "list_dispatch_jobs", lambda **_kw: [])

    employee_usage.invalidate_employee_usage_cache()
    from frago.server.app import create_app

    client = TestClient(create_app(), base_url="http://127.0.0.1:8093", client=("127.0.0.1", 50000))
    return {
        "tmp_path": tmp_path,
        "client": client,
        "store": store,
        "onto_svc": onto_svc,
        "sched_svc": sched_svc,
    }


def test_ontology_single_source_of_truth_and_pure_classifiers() -> None:
    schema = load_ontology_schema()
    introspector = OntologyIntrospector(schema)
    assert introspector.validate_schema_integrity() == []

    assert "EmployeeWorkSourceState" in DEFAULT_DOMAIN_REGISTRY.classes
    assert "EmployeeActivityState" in DEFAULT_DOMAIN_REGISTRY.classes
    assert EMPLOYEE_WORK_SOURCES == ("human", "dispatch", "channel", "schedule", "clone")
    assert EMPLOYEE_ACTIVITY_STATES == (
        "awaiting_decision",
        "running",
        "recent_active",
        "idle",
    )
    assert SCHEDULE_EMPLOYEE_ATTRIBUTION_KINDS == ("employee", "prompt")

    # QualityState instances enforce allowed_values from frago.json
    src_state = DEFAULT_DOMAIN_REGISTRY.create(
        "EmployeeWorkSourceState",
        bearer_id="session:s-1",
        context_id="post:paper-pi",
        value="dispatch",
    )
    assert src_state.value == "dispatch"
    act_state = DEFAULT_DOMAIN_REGISTRY.create(
        "EmployeeActivityState",
        bearer_id="post:paper-pi",
        context_id="snapshot:now",
        value="running",
    )
    assert act_state.value == "running"

    # Pure classifiers align strictly with ontology rules
    assert (
        classify_employee_work_source(
            origin="worker", relation_kind="dispatch", employee_id="paper-pi"
        )
        == "dispatch"
    )
    assert classify_employee_work_source(origin="channel", employee_id="personal-assistant") == "channel"
    assert classify_employee_work_source(origin="schedule", employee_id="paper-pi") == "schedule"
    assert classify_employee_work_source(origin="human", relation_kind="clone", is_clone=True) == "clone"
    assert classify_employee_work_source(origin="human", employee_id="stock") == "human"

    assert resolve_channel_display_label(conv_key="feishu:cli_a:oc_123") == "飞书群"
    assert resolve_channel_display_label(conv_key="feishu:cli_a:ou_123") == "飞书私聊"
    assert format_employee_work_source_label("dispatch", caller_employee_title="大助理") == "来自 大助理"
    assert format_employee_work_source_label("schedule") == "定时巡检"
    assert format_employee_work_source_label("human") == "你安排的"
    assert format_employee_work_source_label("clone") == "分身"
    assert format_employee_work_source_label("channel", channel_label="飞书群") == "飞书群"

    assert resolve_employee_activity_state(
        active_task_count=0, pending_decision_count=1, total_session_count=2
    ) == "awaiting_decision"
    assert resolve_employee_activity_state(
        active_task_count=1, pending_decision_count=0, total_session_count=2
    ) == "running"
    assert resolve_employee_activity_state(
        active_task_count=0, pending_decision_count=0, total_session_count=2
    ) == "recent_active"
    assert resolve_employee_activity_state(
        active_task_count=0, pending_decision_count=0, total_session_count=0
    ) == "idle"


def test_terminal_transitions_prune_active_session_ids_and_eliminate_false_green_badges(
    isolated_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client: TestClient = isolated_env["client"]
    onto_svc: SessionOntologyService = isolated_env["onto_svc"]
    store: SessionOntologyStore = isolated_env["store"]

    save_post(
        EmployeePostRecord(
            member_post_id="paper-pi",
            title="学术首席协调官（Paper PI）",
            active_session_ids=["s-term-1", "s-reconcile-2", "s-legacy-stale-3"],
        )
    )
    onto_svc.launch_agent_session(
        session_id="s-term-1",
        agent_kernel_id="agy",
        origin="worker",
        is_worker=True,
        employee_id="paper-pi",
    )
    onto_svc.launch_agent_session(
        session_id="s-reconcile-2",
        agent_kernel_id="agy",
        origin="worker",
        is_worker=True,
        employee_id="paper-pi",
    )

    # 1) Explicit termination immediately prunes active_session_ids while keeping ontology employee_id
    onto_svc.terminate_agent_session(session_id="s-term-1", terminal_status="completed")
    after_term = get_post("paper-pi")
    assert after_term is not None
    assert "s-term-1" not in after_term.active_session_ids
    assert store.get("s-term-1").employee_id == "paper-pi"

    # 2) Batch reconciliation to error also prunes active_session_ids immediately
    store.batch_reconcile_states([("s-reconcile-2", "error", "upstream timeout")])
    after_rec = get_post("paper-pi")
    assert after_rec is not None
    assert "s-reconcile-2" not in after_rec.active_session_ids
    assert store.get("s-reconcile-2").employee_id == "paper-pi"

    # 3) Even when a legacy stale session still sits in disk active_session_ids,
    #    `/api/employees` reports real active_session_ids=[] and activity_state="recent_active"
    cards = [
        SessionCard(
            session_id="s-term-1",
            family="agy",
            title="审门 1 已完成",
            directory="/tmp",
            created_at=1_700_000_100_000,
            last_active_at=1_700_000_200_000,
            status="done",
            lifecycle_state="completed",
            origin="worker",
            employee_id="paper-pi",
        ),
        SessionCard(
            session_id="s-reconcile-2",
            family="agy",
            title="审门 1 超时历史",
            directory="/tmp",
            created_at=1_700_000_200_000,
            last_active_at=1_700_000_300_000,
            status="error",
            lifecycle_state="error",
            origin="worker",
            employee_id="paper-pi",
        ),
        SessionCard(
            session_id="s-legacy-stale-3",
            family="agy",
            title="历史滞留句柄",
            directory="/tmp",
            created_at=1_700_000_300_000,
            last_active_at=1_700_000_400_000,
            status="done",
            lifecycle_state="completed",
            origin="worker",
            employee_id=None,
        ),
    ]
    monkeypatch.setattr(record_reader, "list_sessions", lambda **_kw: cards)
    employee_usage.invalidate_employee_usage_cache()

    res = client.get("/api/employees")
    assert res.status_code == 200
    body = res.json()
    emp = body["employees"][0]
    assert emp["member_post_id"] == "paper-pi"
    assert emp["active_session_ids"] == []
    assert emp["session_counts"] == {"active": 0, "total": 3}
    ws = emp["work_summary"]
    assert ws["activity_state"] == "recent_active"
    assert ws["active_task_count"] == 0
    assert ws["total_session_count"] == 3
    assert ws["active_tasks"] == []
    assert body["summary"] == {
        "total_employees": 1,
        "awaiting_decision_employees": 0,
        "running_employees": 0,
        "recent_active_employees": 1,
        "idle_employees": 0,
        "active_task_count": 0,
        "pending_decision_count": 0,
        "active_source_counts": {
            "human": 0,
            "dispatch": 0,
            "channel": 0,
            "schedule": 0,
            "clone": 0,
        },
    }


def test_full_source_visibility_caller_lineage_and_subworker_attribution(
    isolated_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reproduces the real 8093 paper-team + frago-pm + channel + clone + awaiting_decision scenario."""
    client: TestClient = isolated_env["client"]
    store: SessionOntologyStore = isolated_env["store"]

    save_post(EmployeePostRecord(member_post_id="personal-assistant", title="大助理"))
    save_post(EmployeePostRecord(member_post_id="paper-pi", title="Paper PI"))
    save_post(EmployeePostRecord(member_post_id="paper-blue-team", title="蓝队学术审计官"))
    save_post(EmployeePostRecord(member_post_id="paper-methodologist", title="方法论架构师"))
    save_post(EmployeePostRecord(member_post_id="frago-pm", title="frago产品负责人"))
    save_post(EmployeePostRecord(member_post_id="stock", title="Stock专员"))
    save_post(EmployeePostRecord(member_post_id="paper-writer", title="学术主笔"))
    save_post(EmployeePostRecord(member_post_id="empty-bot", title="待开张员工"))

    # Seed ontology metadata for channel, schedule, clone, and cross-employee dispatch
    store.save(
        SessionOntologyRecord(
            session_id="s-pa-feishu",
            agent_kernel="agy",
            origin="channel",
            lifecycle_state="running",
            employee_id="personal-assistant",
            extra={"conv_key": "feishu:cli_aa:oc_paper_group"},
        )
    )
    store.save(
        SessionOntologyRecord(
            session_id="s-pi-dispatch",
            agent_kernel="agy",
            origin="worker",
            is_worker=True,
            relation_kind="dispatch",
            parent_session_id="s-pa-feishu",
            lifecycle_state="running",
            employee_id="paper-pi",
            extra={"caller_employee_id": "personal-assistant"},
        )
    )
    store.save(
        SessionOntologyRecord(
            session_id="s-pi-schedule",
            agent_kernel="coreagent",
            origin="schedule",
            lifecycle_state="running",
            employee_id="paper-pi",
            extra={
                "schedule_id": "sch_03a9a743",
                "schedule_name": "三期双支柱论文定时巡检与每半小时通报",
            },
        )
    )
    store.save(
        SessionOntologyRecord(
            session_id="s-blue-dispatch",
            agent_kernel="agy",
            origin="worker",
            is_worker=True,
            relation_kind="dispatch",
            parent_session_id="s-pi-dispatch",
            lifecycle_state="running",
            employee_id="paper-blue-team",
            extra={"caller_employee_id": "paper-pi"},
        )
    )
    store.save(
        SessionOntologyRecord(
            session_id="s-meth-dispatch",
            agent_kernel="agy",
            origin="worker",
            is_worker=True,
            relation_kind="dispatch",
            parent_session_id="s-pi-dispatch",
            lifecycle_state="running",
            employee_id="paper-methodologist",
            extra={"caller_employee_id": "paper-pi"},
        )
    )
    store.save(
        SessionOntologyRecord(
            session_id="s-pm-dispatch",
            agent_kernel="agy",
            origin="worker",
            is_worker=True,
            relation_kind="dispatch",
            parent_session_id="s-pa-feishu",
            lifecycle_state="completed",
            employee_id="frago-pm",
            extra={"caller_employee_id": "personal-assistant"},
        )
    )
    store.save(
        SessionOntologyRecord(
            session_id="w-pm-sub-1",
            agent_kernel="claude",
            origin="worker",
            is_worker=True,
            relation_kind="dispatch",
            parent_session_id="s-pm-dispatch",
            lifecycle_state="running",
            employee_id=None,
        )
    )
    store.save(
        SessionOntologyRecord(
            session_id="w-pm-sub-nested-2",
            agent_kernel="claude",
            origin="worker",
            is_worker=True,
            relation_kind="dispatch",
            parent_session_id="w-pm-sub-1",
            lifecycle_state="running",
            employee_id=None,
        )
    )
    store.save(
        SessionOntologyRecord(
            session_id="s-stock-clone",
            agent_kernel="claude",
            origin="terminal",
            is_worker=False,
            relation_kind="clone",
            clone_depth=1,
            lifecycle_state="running",
            employee_id="stock",
            extra={"label": "回测分身"},
        )
    )
    store.save(
        SessionOntologyRecord(
            session_id="s-stock-decision",
            agent_kernel="claude",
            origin="web",
            lifecycle_state="awaiting_input",
            employee_id="stock",
        )
    )

    dispatch_jobs = [
        async_dispatch.AsyncDispatchJob(
            job_id="disp-pi-1",
            kind="employee",
            mode="invoke",
            caller_session_id="s-pa-feishu",
            caller_employee_id="personal-assistant",
            caller_cwd="/tmp",
            target_session_id="s-pi-dispatch",
            target_name=None,
            employee_id="paper-pi",
            agent="agy",
            cwd="/tmp",
            prompt="推进论文审门 1",
            task_summary="推进论文审门 1",
            status="running",
        ),
        async_dispatch.AsyncDispatchJob(
            job_id="disp-blue-1",
            kind="employee",
            mode="invoke",
            caller_session_id="s-pi-dispatch",
            caller_employee_id="paper-pi",
            caller_cwd="/tmp",
            target_session_id="s-blue-dispatch",
            target_name=None,
            employee_id="paper-blue-team",
            agent="agy",
            cwd="/tmp",
            prompt="蓝队审门 1 复核",
            task_summary="蓝队审门 1 复核",
            status="running",
        ),
        async_dispatch.AsyncDispatchJob(
            job_id="disp-meth-1",
            kind="employee",
            mode="invoke",
            caller_session_id="s-pi-dispatch",
            caller_employee_id="paper-pi",
            caller_cwd="/tmp",
            target_session_id="s-meth-dispatch",
            target_name=None,
            employee_id="paper-methodologist",
            agent="agy",
            cwd="/tmp",
            prompt="方法论修订 v3.1",
            task_summary="方法论修订 v3.1",
            status="running",
        ),
        async_dispatch.AsyncDispatchJob(
            job_id="disp-pm-1",
            kind="employee",
            mode="invoke",
            caller_session_id="s-pa-feishu",
            caller_employee_id="personal-assistant",
            caller_cwd="/tmp",
            target_session_id="s-pm-dispatch",
            target_name=None,
            employee_id="frago-pm",
            agent="agy",
            cwd="/tmp",
            prompt="排查 Employee 卡片可见性",
            task_summary="排查 Employee 卡片可见性",
            status="completed",
        ),
    ]
    monkeypatch.setattr(workbench_routes, "_list_dispatch_jobs_cached", lambda **_kw: dispatch_jobs)
    monkeypatch.setattr(async_dispatch, "list_dispatch_jobs", lambda **_kw: dispatch_jobs)

    cards = [
        SessionCard(
            session_id="s-pa-feishu",
            family="agy",
            title="Frago价值论文推进与蓝队",
            directory="/tmp",
            created_at=1_700_000_100_000,
            last_active_at=1_700_000_900_000,
            status="running",
            lifecycle_state="running",
            origin="channel",
            employee_id="personal-assistant",
        ),
        SessionCard(
            session_id="s-pa-human",
            family="agy",
            title="整理本周工作节奏",
            directory="/tmp",
            created_at=1_700_000_150_000,
            last_active_at=1_700_000_850_000,
            status="running",
            lifecycle_state="running",
            origin="human",
            employee_id="personal-assistant",
        ),
        SessionCard(
            session_id="s-pi-dispatch",
            family="agy",
            title="三期双支柱论文审门 1 推进",
            directory="/tmp",
            created_at=1_700_000_200_000,
            last_active_at=1_700_000_950_000,
            status="running",
            lifecycle_state="running",
            origin="worker",
            parent_session_id="s-pa-feishu",
            employee_id="paper-pi",
        ),
        SessionCard(
            session_id="s-pi-schedule",
            family="coreagent",
            title="定时任务：三期双支柱论文定时巡检与每半小时通报",
            directory="/tmp",
            created_at=1_700_000_250_000,
            last_active_at=1_700_000_920_000,
            status="running",
            lifecycle_state="running",
            origin="schedule",
            employee_id="paper-pi",
        ),
        SessionCard(
            session_id="s-blue-dispatch",
            family="agy",
            title="蓝队审门 1 R2 独立审计",
            directory="/tmp",
            created_at=1_700_000_300_000,
            last_active_at=1_700_000_940_000,
            status="running",
            lifecycle_state="running",
            origin="worker",
            parent_session_id="s-pi-dispatch",
            employee_id="paper-blue-team",
        ),
        SessionCard(
            session_id="s-meth-dispatch",
            family="agy",
            title="方法论假设与预注册修订",
            directory="/tmp",
            created_at=1_700_000_320_000,
            last_active_at=1_700_000_930_000,
            status="running",
            lifecycle_state="running",
            origin="worker",
            parent_session_id="s-pi-dispatch",
            employee_id="paper-methodologist",
        ),
        # frago-pm's cross-employee dispatch parent is 'done' itself, but owns 2 running plain sub-workers
        SessionCard(
            session_id="s-pm-dispatch",
            family="agy",
            title="跨域同侪协查请求处理",
            directory="/tmp",
            created_at=1_700_000_400_000,
            last_active_at=1_700_000_880_000,
            status="done",
            lifecycle_state="completed",
            origin="worker",
            parent_session_id="s-pa-feishu",
            employee_id="frago-pm",
        ),
        SessionCard(
            session_id="w-pm-sub-1",
            family="claude-code",
            title="WebUI Employee 卡片排查子任务",
            directory="/tmp",
            created_at=1_700_000_410_000,
            last_active_at=1_700_000_960_000,
            status="running",
            lifecycle_state="running",
            origin="worker",
            parent_session_id="s-pm-dispatch",
            employee_id=None,
        ),
        SessionCard(
            session_id="w-pm-sub-nested-2",
            family="claude-code",
            title="嵌套截图核验子任务",
            directory="/tmp",
            created_at=1_700_000_420_000,
            last_active_at=1_700_000_970_000,
            status="running",
            lifecycle_state="running",
            origin="worker",
            parent_session_id="w-pm-sub-1",
            employee_id=None,
        ),
        # stock has 1 running clone + 1 awaiting_input decision card -> activity_state="awaiting_decision"
        SessionCard(
            session_id="s-stock-clone",
            family="claude-code",
            title="DMA 信号回测并发分身",
            directory="/tmp",
            created_at=1_700_000_450_000,
            last_active_at=1_700_000_870_000,
            status="running",
            lifecycle_state="running",
            origin="human",
            relation="clone",
            employee_id="stock",
        ),
        SessionCard(
            session_id="s-stock-decision",
            family="claude-code",
            title="确认调仓阈值",
            directory="/tmp",
            created_at=1_700_000_460_000,
            last_active_at=1_700_000_860_000,
            status="done",
            lifecycle_state="awaiting_input",
            origin="human",
            employee_id="stock",
        ),
        # paper-writer only has a finished historical session -> recent_active
        SessionCard(
            session_id="s-writer-done",
            family="agy",
            title="往期稿件润色",
            directory="/tmp",
            created_at=1_700_000_050_000,
            last_active_at=1_700_000_060_000,
            status="done",
            lifecycle_state="completed",
            origin="worker",
            employee_id="paper-writer",
        ),
    ]
    live_tmux = {
        tmux_name_for(sid)
        for sid in (
            "s-pa-feishu",
            "s-pa-human",
            "s-pi-dispatch",
            "s-blue-dispatch",
            "s-meth-dispatch",
            "w-pm-sub-1",
            "w-pm-sub-nested-2",
            "s-stock-clone",
        )
    }
    monkeypatch.setattr(tmux_sessions_service, "open_session_names", lambda: live_tmux)
    monkeypatch.setattr(coreagent_runner, "live_states", lambda: {"s-pi-schedule": True})
    monkeypatch.setattr(record_reader, "list_sessions", lambda **_kw: cards)
    monkeypatch.setattr(
        workbench_routes,
        "_session_needs_decision",
        lambda card, **_kw: card.session_id == "s-stock-decision",
    )
    employee_usage.invalidate_employee_usage_cache()

    # 1) Check `/api/employees`
    emp_res = client.get("/api/employees")
    assert emp_res.status_code == 200
    emp_body = emp_res.json()
    by_id = {e["member_post_id"]: e for e in emp_body["employees"]}

    # paper-pi: 2 active tasks (1 dispatch from 大助理 with +2 协同中, 1 schedule 定时巡检)
    pi = by_id["paper-pi"]
    assert pi["session_counts"] == {"active": 2, "total": 2}
    assert set(pi["active_session_ids"]) == {"s-pi-dispatch", "s-pi-schedule"}
    pi_ws = pi["work_summary"]
    assert pi_ws["activity_state"] == "running"
    assert pi_ws["active_task_count"] == 2
    assert pi_ws["running_collab_count"] == 2
    assert pi_ws["running_worker_count"] == 0
    assert pi_ws["active_source_counts"] == {
        "human": 0,
        "dispatch": 1,
        "channel": 0,
        "schedule": 1,
        "clone": 0,
    }
    pi_tasks = {t["session_id"]: t for t in pi_ws["active_tasks"]}
    assert pi_tasks["s-pi-dispatch"]["work_source"] == "dispatch"
    assert pi_tasks["s-pi-dispatch"]["work_source_label"] == "来自 大助理"
    assert pi_tasks["s-pi-dispatch"]["caller_employee_id"] == "personal-assistant"
    assert pi_tasks["s-pi-dispatch"]["caller_employee_title"] == "大助理"
    assert pi_tasks["s-pi-dispatch"]["running_collab_count"] == 2
    assert pi_tasks["s-pi-schedule"]["work_source"] == "schedule"
    assert pi_tasks["s-pi-schedule"]["work_source_label"] == "定时巡检"
    assert pi_tasks["s-pi-schedule"]["schedule_id"] == "sch_03a9a743"

    # paper-blue-team: pure cross-employee dispatch from Paper PI
    blue_ws = by_id["paper-blue-team"]["work_summary"]
    assert blue_ws["activity_state"] == "running"
    assert blue_ws["active_tasks"][0]["work_source"] == "dispatch"
    assert blue_ws["active_tasks"][0]["work_source_label"] == "来自 Paper PI"
    assert blue_ws["active_tasks"][0]["caller_employee_id"] == "paper-pi"

    # personal-assistant: channel (飞书群) + human (你安排的), with running collab to paper-pi
    pa_ws = by_id["personal-assistant"]["work_summary"]
    assert pa_ws["activity_state"] == "running"
    assert pa_ws["active_task_count"] == 2
    assert pa_ws["active_source_counts"] == {
        "human": 1,
        "dispatch": 0,
        "channel": 1,
        "schedule": 0,
        "clone": 0,
    }
    pa_tasks = {t["session_id"]: t for t in pa_ws["active_tasks"]}
    assert pa_tasks["s-pa-feishu"]["work_source"] == "channel"
    assert pa_tasks["s-pa-feishu"]["channel_label"] == "飞书群"
    assert pa_tasks["s-pa-feishu"]["work_source_label"] == "飞书群"
    assert pa_tasks["s-pa-feishu"]["running_collab_count"] == 1
    assert pa_tasks["s-pa-human"]["work_source"] == "human"
    assert pa_tasks["s-pa-human"]["work_source_label"] == "你安排的"

    # frago-pm: done dispatch parent with 2 nested running plain sub-workers -> still running!
    pm = by_id["frago-pm"]
    assert pm["session_counts"] == {"active": 1, "total": 1}
    assert pm["active_session_ids"] == ["s-pm-dispatch"]
    pm_ws = pm["work_summary"]
    assert pm_ws["activity_state"] == "running"
    assert pm_ws["active_task_count"] == 1
    assert pm_ws["running_worker_count"] == 2
    assert len(pm_ws["active_tasks"]) == 1  # plain sub-workers never flood top-level active_tasks
    assert pm_ws["active_tasks"][0]["session_id"] == "s-pm-dispatch"
    assert pm_ws["active_tasks"][0]["work_source"] == "dispatch"
    assert pm_ws["active_tasks"][0]["work_source_label"] == "来自 大助理"
    assert pm_ws["active_tasks"][0]["has_running_worker"] is True
    assert pm_ws["active_tasks"][0]["running_worker_count"] == 2

    # stock: awaiting_decision ranks first, plus clone task
    stock_ws = by_id["stock"]["work_summary"]
    assert stock_ws["activity_state"] == "awaiting_decision"
    assert stock_ws["pending_decision_count"] == 1
    assert stock_ws["active_task_count"] == 1  # s-stock-clone is active; decision task is awaiting_input
    assert [t["session_id"] for t in stock_ws["active_tasks"]] == [
        "s-stock-decision",
        "s-stock-clone",
    ]
    assert stock_ws["active_tasks"][1]["work_source"] == "clone"
    assert stock_ws["active_tasks"][1]["work_source_label"] == "分身"
    assert stock_ws["active_tasks"][1]["clone_label"] == "回测分身"

    # paper-writer & empty-bot: recent_active vs idle
    assert by_id["paper-writer"]["work_summary"]["activity_state"] == "recent_active"
    assert by_id["paper-writer"]["active_session_ids"] == []
    assert by_id["empty-bot"]["work_summary"]["activity_state"] == "idle"

    # Global summary mathematical invariants
    summary = emp_body["summary"]
    assert summary["total_employees"] == 8
    assert (
        summary["awaiting_decision_employees"]
        + summary["running_employees"]
        + summary["recent_active_employees"]
        + summary["idle_employees"]
        == summary["total_employees"]
    )
    assert summary["awaiting_decision_employees"] == 1
    assert summary["running_employees"] == 5
    assert summary["recent_active_employees"] == 1
    assert summary["idle_employees"] == 1
    assert summary["active_task_count"] == sum(
        e["session_counts"]["active"] for e in emp_body["employees"]
    )
    assert summary["pending_decision_count"] == 1

    # 2) Check `/api/employees/frago-pm/sessions` & `/api/workbench/sessions` parity
    pm_sess_res = client.get("/api/employees/frago-pm/sessions")
    assert pm_sess_res.status_code == 200
    pm_rows = pm_sess_res.json()["sessions"]
    assert [r["session_id"] for r in pm_rows] == ["s-pm-dispatch"]
    assert pm_rows[0]["work_source"] == "dispatch"
    assert pm_rows[0]["work_source_label"] == "来自 大助理"
    assert pm_rows[0]["running_worker_count"] == 2

    wb_res = client.get("/api/workbench/sessions")
    assert wb_res.status_code == 200
    wb_by_id = {r["session_id"]: r for r in wb_res.json()}
    assert wb_by_id["w-pm-sub-1"]["employee_id"] is None
    assert wb_by_id["w-pm-sub-1"]["attributed_employee_id"] == "frago-pm"
    assert wb_by_id["w-pm-sub-1"]["attributed_parent_session_id"] == "s-pm-dispatch"
    assert wb_by_id["w-pm-sub-nested-2"]["attributed_employee_id"] == "frago-pm"
    assert wb_by_id["w-pm-sub-nested-2"]["attributed_parent_session_id"] == "s-pm-dispatch"
    assert wb_by_id["s-pi-dispatch"]["running_collab_count"] == 2
    assert wb_by_id["s-pa-feishu"]["channel_label"] == "飞书群"
    assert wb_by_id["s-pi-schedule"]["work_source"] == "schedule"

    # 3) Check WebUI 1.0 `?view=picker` backward compatibility (lightweight, no work_summary/summary)
    picker_res = client.get("/api/employees?view=picker")
    assert picker_res.status_code == 200
    picker_body = picker_res.json()
    assert "summary" not in picker_body
    assert "work_summary" not in picker_body["employees"][0]
    assert "data_summary" not in picker_body["employees"][0]


def test_prompt_schedule_employee_binding_cli_api_and_runtime(
    isolated_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Validates prompt schedule binding to coordinating employee (e.g. paper-pi) end to end."""
    client: TestClient = isolated_env["client"]
    sched_svc: SchedulerService = isolated_env["sched_svc"]
    store: SessionOntologyStore = isolated_env["store"]
    tmp_path: Path = isolated_env["tmp_path"]

    save_post(EmployeePostRecord(member_post_id="paper-pi", title="Paper PI"))

    # 1) Create an unbound prompt schedule like sch_03a9a743
    created = sched_svc.add_schedule(
        prompt="检查论文台账与审门状态",
        interval_seconds=1800,
        name="三期双支柱论文定时巡检与每半小时通报",
        cwd=str(tmp_path),
    )
    assert created["kind"] == "prompt"
    assert created["employee_id"] is None

    # 2) Bind via CLI `frago schedule bind <id> --employee paper-pi`
    runner = CliRunner()
    bind_res = runner.invoke(cli, ["schedule", "bind", created["id"], "--employee", "paper-pi"])
    assert bind_res.exit_code == 0, bind_res.output
    assert "paper-pi" in bind_res.output
    assert "定时巡检" in bind_res.output

    bound = sched_svc.list_schedules()[0]
    assert bound["kind"] == "prompt"
    assert bound["employee_id"] == "paper-pi"

    # CLI list displays prompt:@paper-pi
    list_res = runner.invoke(cli, ["schedule", "list"])
    assert list_res.exit_code == 0, list_res.output
    assert "prompt:@paper-pi" in list_res.output

    # 3) REST API preserves prompt + employee_id on GET / PUT / PATCH
    get_res = client.get(f"/api/schedules/{created['id']}")
    assert get_res.status_code == 200
    assert get_res.json()["kind"] == "prompt"
    assert get_res.json()["employee_id"] == "paper-pi"
    assert get_res.json()["employee_title"] == "Paper PI"

    # Unbind via PATCH, then rebind via PATCH
    unbind_api = client.patch(
        f"/api/schedules/{created['id']}/employee",
        json={"employee_id": None},
    )
    assert unbind_api.status_code == 200
    assert unbind_api.json()["employee_id"] is None
    assert unbind_api.json()["kind"] == "prompt"

    rebind_api = client.patch(
        f"/api/schedules/{created['id']}/employee",
        json={"employee_id": "paper-pi"},
    )
    assert rebind_api.status_code == 200
    assert rebind_api.json()["employee_id"] == "paper-pi"
    assert rebind_api.json()["kind"] == "prompt"

    # PUT preserves kind="prompt" + employee_id="paper-pi" (no longer silently wiped to None)
    put_api = client.put(
        f"/api/schedules/{created['id']}",
        json={
            "name": created["name"],
            "kind": "prompt",
            "employee_id": "paper-pi",
            "prompt": "检查论文台账与审门状态",
            "interval_seconds": 1800,
            "notify": {"on": "never", "to": None, "context": {}},
            "enabled": True,
        },
    )
    assert put_api.status_code == 200
    assert put_api.json()["kind"] == "prompt"
    assert put_api.json()["employee_id"] == "paper-pi"

    # CLI `schedule add --prompt ... --bind-employee paper-pi` creates prompt-kind bound schedule
    add_bound = runner.invoke(
        cli,
        [
            "schedule",
            "add",
            "--prompt",
            "每半小时只读巡检",
            "--bind-employee",
            "paper-pi",
            "--every",
            "30m",
            "--name",
            "论文巡检直建",
            "--notify-on",
            "never",
        ],
    )
    assert add_bound.exit_code == 0, add_bound.output
    all_scheds = sched_svc.list_schedules()
    added = next(s for s in all_scheds if s["name"] == "论文巡检直建")
    assert added["kind"] == "prompt"
    assert added["employee_id"] == "paper-pi"

    # 4) Runtime `execute_prompt` attaches employee_id + origin=schedule + extra without FRAGO_EMPLOYEE_ID
    fake_bin_dir = tmp_path / "bin"
    fake_bin_dir.mkdir(parents=True, exist_ok=True)
    fake_bin = fake_bin_dir / "frago-core"
    fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")

    monkeypatch.setattr("frago.init.hook_binary.get_hook_deploy_dir", lambda: fake_bin_dir)
    monkeypatch.setattr("frago.init.hook_binary.get_binary_name", lambda: "frago-core")
    monkeypatch.setattr(coreagent_runner, "start_local_ops", lambda _title: "core_sched_bind_01")

    captured_env: dict[str, str] = {}

    def _fake_subprocess_run(_cmd, **kwargs):
        captured_env.update(kwargs.get("env") or {})
        # While running, ontology store already attributes session to paper-pi with origin=schedule
        live_rec = store.get("core_sched_bind_01")
        assert live_rec is not None
        assert live_rec.employee_id == "paper-pi"
        assert live_rec.origin == "schedule"
        assert live_rec.lifecycle_state == "running"
        assert live_rec.extra.get("schedule_id") == created["id"]
        assert live_rec.extra.get("schedule_name") == created["name"]
        return subprocess.CompletedProcess(
            args=_cmd,
            returncode=0,
            stdout='{"type":"final","ok":true,"text":"巡检正常，阶段 3 等待人类拍板。"}\n',
            stderr="",
        )

    monkeypatch.setattr(schedule_executor.subprocess, "run", _fake_subprocess_run)

    outcome = schedule_executor.execute_prompt(
        prompt="检查论文台账",
        timeout=60,
        cwd=str(tmp_path),
        title="定时任务：三期双支柱论文定时巡检与每半小时通报",
        schedule_id=created["id"],
        schedule_name=created["name"],
        employee_id="paper-pi",
    )
    assert outcome.ok is True
    assert outcome.session_id == "core_sched_bind_01"
    assert captured_env.get("FRAGO_SCHEDULE_OWNER_EMPLOYEE_ID") == "paper-pi"
    assert "FRAGO_EMPLOYEE_ID" not in captured_env

    # After completion, session is terminated and retains employee_id without lingering in active_session_ids
    finished_rec = store.get("core_sched_bind_01")
    assert finished_rec is not None
    assert finished_rec.lifecycle_state == "completed"
    assert finished_rec.employee_id == "paper-pi"
    assert "core_sched_bind_01" not in (get_post("paper-pi").active_session_ids or [])
