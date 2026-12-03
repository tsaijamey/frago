"""Tests for unattended / schedule env propagation across employee & worker turns."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from frago.cli import agent_command, employee_commands
from frago.session import service as session_service_mod
from frago.session import store as session_store_mod
from frago.session.service import SessionOntologyService
from frago.session.store import SessionOntologyStore


def test_employee_turn_propagates_schedule_unattended_env_across_kernel_and_launcher(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SessionOntologyStore(
        tmp_path / "session-ontology-store.json",
        legacy_ledger_path=tmp_path / "agent-launches.json",
    )
    svc = SessionOntologyService(store)
    monkeypatch.setattr(session_store_mod, "_DEFAULT_SESSION_STORE", store)
    monkeypatch.setattr(session_service_mod, "_DEFAULT_SESSION_SERVICE", svc)
    monkeypatch.setattr(session_service_mod, "get_default_session_service", lambda: svc)

    monkeypatch.setenv("FRAGO_SESSION_ORIGIN", "schedule")
    monkeypatch.setenv("FRAGO_UNATTENDED", "1")
    monkeypatch.setenv("FRAGO_STOP_CHECK", "off")
    monkeypatch.setenv("FRAGO_REVIEW", "off")

    # 1) kernel_backend 分支（如 coreagent）
    captured_kernel_env: dict[str, str] = {}
    from frago.agent_driver import driver as driver_mod
    from frago.agent_driver import kernel_backend as kb_mod

    monkeypatch.setattr(driver_mod, "runs_on_kernel", lambda k: k == "coreagent")
    monkeypatch.setattr(kb_mod, "new_session_id", lambda: "core_emp_sched_001")

    def fake_run_turn(prompt, **kwargs):
        captured_kernel_env.update(kwargs.get("env") or {})
        return SimpleNamespace(status="completed", text="ok")

    monkeypatch.setattr(kb_mod, "run_turn", fake_run_turn)

    sid, status, text = employee_commands._run_agent_turn_for_employee(
        "coreagent",
        "整理日志",
        cwd=str(tmp_path),
        timeout_s=60,
        employee_id="ops",
    )
    assert sid == "core_emp_sched_001"
    assert status == "completed"
    assert text == "ok"
    assert captured_kernel_env["FRAGO_AGENT_ROLE"] == "employee"
    assert captured_kernel_env["FRAGO_SESSION_ORIGIN"] == "schedule"
    assert captured_kernel_env["FRAGO_UNATTENDED"] == "1"
    assert captured_kernel_env["FRAGO_STOP_CHECK"] == "off"
    assert captured_kernel_env["FRAGO_REVIEW"] == "off"
    rec = store.get("core_emp_sched_001")
    assert rec is not None
    assert rec.origin == "schedule"
    assert rec.is_worker is False

    # 2) SessionLauncher 分支（如 claude）
    captured_launcher_env: dict[str, str] = {}

    class FakeLauncher:
        def run(self, prompt, **kwargs):
            captured_launcher_env.update(kwargs.get("env") or {})
            return SimpleNamespace(status="ok", text="done", session_id=kwargs.get("session_id"))

    import frago.agent_driver as agent_driver_mod
    import frago.agent_driver.transcript as transcript_mod

    monkeypatch.setattr(agent_driver_mod, "SessionLauncher", FakeLauncher)
    monkeypatch.setattr(transcript_mod, "write_turn", lambda *_a, **_kw: None)
    monkeypatch.setattr(driver_mod, "listed_session_id", lambda _k, s, **_kw: s)

    sid2, status2, text2 = employee_commands._run_agent_turn_for_employee(
        "claude",
        "检查仓位",
        cwd=str(tmp_path),
        timeout_s=60,
        session_id="11111111-1111-4111-8111-111111111111",
        employee_id="stock",
    )
    assert sid2 == "11111111-1111-4111-8111-111111111111"
    assert status2 == "ok"
    assert text2 == "done"
    assert captured_launcher_env["FRAGO_AGENT_ROLE"] == "employee"
    assert captured_launcher_env["FRAGO_SESSION_ORIGIN"] == "schedule"
    assert captured_launcher_env["FRAGO_UNATTENDED"] == "1"
    assert captured_launcher_env["FRAGO_STOP_CHECK"] == "off"
    assert captured_launcher_env["FRAGO_REVIEW"] == "off"
    rec2 = store.get("11111111-1111-4111-8111-111111111111")
    assert rec2 is not None
    assert rec2.origin == "schedule"


def test_employee_claude_schedule_origin_registered_before_timeout_kill(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """定时任务同步调用 claude 员工遇 429 超时强杀时，本体账本仍须保留 schedule 出身。"""
    store = SessionOntologyStore(
        tmp_path / "session-ontology-store.json",
        legacy_ledger_path=tmp_path / "agent-launches.json",
    )
    svc = SessionOntologyService(store)
    monkeypatch.setattr(session_store_mod, "_DEFAULT_SESSION_STORE", store)
    monkeypatch.setattr(session_service_mod, "_DEFAULT_SESSION_SERVICE", svc)
    monkeypatch.setattr(session_service_mod, "get_default_session_service", lambda: svc)

    monkeypatch.setenv("FRAGO_SESSION_ORIGIN", "schedule")
    monkeypatch.setenv("FRAGO_UNATTENDED", "1")

    from frago.agent_driver import driver as driver_mod
    import frago.agent_driver as agent_driver_mod

    monkeypatch.setattr(driver_mod, "runs_on_kernel", lambda _k: False)
    seen_sids: list[str] = []

    class TimeoutLauncher:
        def run(self, prompt, **kwargs):  # noqa: ARG002
            seen_sids.append(kwargs["session_id"])
            raise TimeoutError("killed after 180s on 429")

    monkeypatch.setattr(agent_driver_mod, "SessionLauncher", TimeoutLauncher)

    with pytest.raises(TimeoutError):
        employee_commands._run_agent_turn_for_employee(
            "claude",
            "盘中扫描",
            cwd=str(tmp_path),
            timeout_s=180,
            employee_id="stock",
        )

    assert len(seen_sids) == 1
    canonical = driver_mod.resolve_canonical_session_id(
        "claude", seen_sids[0], native_session_id=False
    )
    rec = store.get(canonical)
    assert rec is not None
    assert rec.origin == "schedule"
    assert rec.is_worker is False


def test_worker_sync_turn_retains_schedule_unattended_env(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FRAGO_SESSION_ORIGIN", "schedule")
    monkeypatch.setenv("FRAGO_UNATTENDED", "1")
    monkeypatch.setenv("FRAGO_STOP_CHECK", "off")
    monkeypatch.setenv("FRAGO_REVIEW", "off")

    captured_env: dict[str, str] = {}
    from frago.agent_driver import driver as driver_mod
    from frago.agent_driver import kernel_backend as kb_mod

    monkeypatch.setattr(driver_mod, "runs_on_kernel", lambda k: k == "coreagent")
    monkeypatch.setattr(kb_mod, "new_session_id", lambda: "core_worker_sched_001")

    def fake_run_turn(prompt, **kwargs):
        captured_env.update(kwargs.get("env") or {})
        return SimpleNamespace(status="completed", text="worker done")

    monkeypatch.setattr(kb_mod, "run_turn", fake_run_turn)

    sid, status, text = agent_command._run_worker_turn_sync(
        "执行子任务",
        agent_type="coreagent",
        session_id=None,
        native_session_id=False,
        cwd=str(tmp_path),
        timeout=60,
    )
    assert sid == "core_worker_sched_001"
    assert status == "completed"
    assert text == "worker done"
    assert captured_env["FRAGO_AGENT_ROLE"] == "worker"
    assert captured_env["FRAGO_SESSION_ORIGIN"] == "schedule"
    assert captured_env["FRAGO_UNATTENDED"] == "1"
    assert captured_env["FRAGO_STOP_CHECK"] == "off"
    assert captured_env["FRAGO_REVIEW"] == "off"


def test_employee_commands_and_worker_sync_converge_to_launcher_single_exit(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-2：employee_commands 与 agent_command._run_worker_turn_sync 统一走 SessionLauncher 单出口且返回规范编号。"""
    import uuid as uuid_mod

    from frago.agent_driver import SessionLauncher, TurnResult
    from frago.agent_driver.drivers.claude import session_id_for
    from frago.agent_driver.transcript import persist_turn_result
    from frago.session import storage as session_storage

    sessions_dir = tmp_path / "sessions"
    monkeypatch.setattr(session_storage, "get_session_base_dir", lambda: sessions_dir)
    monkeypatch.setenv("FRAGO_SESSION_ORIGIN", "schedule")

    raw_sid = "62d0beb0-d029-4820-8a79-c7727b7dd7cb"
    expected_canonical = session_id_for(raw_sid, native=False)
    monkeypatch.setattr(uuid_mod, "uuid4", lambda: uuid_mod.UUID(raw_sid))

    seen_calls: list[dict] = []

    def fake_run(self, prompt, **kwargs):
        seen_calls.append(kwargs)
        res = TurnResult(
            text="done",
            raw_delta="",
            status="ok",
            duration_ms=2000,
            canonical_session_id=expected_canonical,
        )
        if kwargs.get("persist_turn"):
            persist_turn_result(
                session_id=kwargs["session_id"],
                agent_type=kwargs["agent_type"],
                project_path=kwargs["cwd"],
                user_prompt=prompt,
                result=res,
                native_session_id=kwargs.get("native_session_id", False),
                source=kwargs.get("source", "terminal"),
            )
        return res

    monkeypatch.setattr(SessionLauncher, "run", fake_run)
    monkeypatch.setattr(
        employee_commands, "_register_schedule_origin_if_needed", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(
        "frago.cli.drive_command.register_transient_worker", lambda **_kw: None
    )
    monkeypatch.setattr(
        "frago.cli.drive_command.deregister_transient_worker", lambda *_a, **_kw: None
    )

    emp_sid, emp_status, emp_text = employee_commands._run_agent_turn_for_employee(
        "claude",
        "巡检任务",
        cwd=str(tmp_path),
        timeout_s=30,
        employee_id="demo-emp",
    )
    assert emp_sid == expected_canonical
    assert emp_status == "ok"
    assert emp_text == "done"
    assert seen_calls[-1]["persist_turn"] is True
    assert seen_calls[-1]["source"] == "schedule-employee"
    assert not (sessions_dir / "claude" / raw_sid).exists()

    worker_sid, worker_status, worker_text = agent_command._run_worker_turn_sync(
        "子任务",
        agent_type="claude",
        session_id=None,
        native_session_id=False,
        cwd=str(tmp_path),
        timeout=30,
    )
    assert worker_sid == expected_canonical
    assert worker_status == "ok"
    assert worker_text == "done"
    assert seen_calls[-1]["persist_turn"] is True
    assert seen_calls[-1]["source"] == "schedule"
    assert not (sessions_dir / "claude" / raw_sid).exists()


def test_static_no_outer_write_turn_calls_outside_transcript_module() -> None:
    """AC-2 架构护栏：除 agent_driver/transcript.py 外，源码不得再直接调用 write_turn(raw_sid, ...)。"""
    from pathlib import Path

    src_root = Path(__file__).resolve().parents[3] / "src" / "frago"
    offenders: list[str] = []
    for py_file in src_root.rglob("*.py"):
        rel = py_file.relative_to(src_root).as_posix()
        if rel == "agent_driver/transcript.py":
            continue
        text = py_file.read_text(encoding="utf-8")
        if "write_turn(" in text:
            offenders.append(rel)
    assert offenders == [], f"发现绕过统一出口直接调用 write_turn 的外层模块: {offenders}"


def test_ut05_ut06_employee_sync_turn_maps_error_honestly_and_retracts_unclaimed_agy_handle(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """UT-05 / UT-06：同步员工调用将 error/timeout 显式映射为 status='error'（绝不折叠为 ok），
    且 EmployeeOntologyService.invoke 在 agy 未认领会话启动失败时撤回临时占位句柄。
    """
    from frago.employee import EmployeeOntologyService, get_post

    emp_dir = tmp_path / "employees"
    monkeypatch.setenv("FRAGO_EMPLOYEES_DIR", str(emp_dir))
    monkeypatch.setenv("FRAGO_HOME", str(tmp_path))
    monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(tmp_path / "agy_app"))

    svc = EmployeeOntologyService()
    svc.hire("frago-developer", title="Frago 研发", agent_kernel="agy")
    rec = get_post("frago-developer")
    assert rec is not None

    # 1) _execute_employee_sync_turn 对 error / timeout / needs_input / ok 的映射诚实性
    unclaimed_sid = "296d9339-231d-4349-8457-c7f4b94c0521"
    for turn_st, expected_st in (
        ("error", "error"),
        ("timeout", "error"),
        ("needs_input", "needs_input"),
        ("ok", "ok"),
    ):
        monkeypatch.setattr(
            employee_commands,
            "_run_agent_turn_for_employee",
            lambda *_a, _st=turn_st, **_kw: (unclaimed_sid, _st, "" if _st != "ok" else "done"),
        )
        out = employee_commands._execute_employee_sync_turn(rec, "执行检查")
        assert out["status"] == expected_st
        if expected_st == "error":
            assert out["error"] is not None and turn_st in out["error"]
            assert out["is_completed"] is False
            assert out["notice"] == out["error"]
        elif expected_st == "needs_input":
            assert out["error"] is None
            assert out["is_completed"] is False
        else:
            assert out["error"] is None
            assert out["is_completed"] is True

    # 2) EmployeeOntologyService.invoke: 未认领的 agy 启动空退不写入 active_session_ids（并撤回旧占位）
    svc.register_session("frago-developer", unclaimed_sid)
    monkeypatch.setattr(
        employee_commands,
        "_run_agent_turn_for_employee",
        lambda *_a, **_kw: (unclaimed_sid, "error", ""),
    )
    res_err = svc.invoke(
        "frago-developer",
        "执行检查",
        session_launcher=lambda r, q: employee_commands._execute_employee_sync_turn(r, q),
    )
    assert res_err["status"] == "error"
    post_after_err = get_post("frago-developer")
    assert post_after_err is not None
    assert unclaimed_sid not in post_after_err.active_session_ids

    # 3) 若已经认领原生转录（agy_store 存在对话记录），即使本轮失败也保留真实会话关联
    claimed_sid = "be7b91b2-bdf5-48c4-8681-262de3d3812c"
    t_dir = tmp_path / "agy_app" / "brain" / claimed_sid / ".system_generated" / "logs"
    t_dir.mkdir(parents=True, exist_ok=True)
    (t_dir / "transcript.jsonl").write_text(
        '{"step_index": 0, "type": "USER_INPUT", "content": "hi"}\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(
        employee_commands,
        "_run_agent_turn_for_employee",
        lambda *_a, **_kw: (claimed_sid, "error", "step 12 interrupted"),
    )
    svc.invoke(
        "frago-developer",
        "继续检查",
        session_launcher=lambda r, q: employee_commands._execute_employee_sync_turn(r, q),
    )
    post_after_claimed = get_post("frago-developer")
    assert post_after_claimed is not None
    assert claimed_sid in post_after_claimed.active_session_ids


