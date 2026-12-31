"""Frago 原生非阻塞派发与跨内核会话流回投（async_dispatch）端到端单测。

覆盖四大支柱：
1. 跨 5 套 CLI Agent（claude / codex / opencode / agy / coreagent）及 WebUI 认领把手（FRAGO_LAUNCH_HANDLE）的调用方会话自识别；
2. `frago employee invoke` / `frago employee ask` 默认秒级非阻塞返回 `[dispatched]` 并在后台完成后自动回投 `<frago-async-callback>` 至父会话流；
3. Employee 会话内 `frago agent`（新建 Worker 与 `--resume` 续接已有 Worker）默认非阻塞返回 `[dispatched]` 并回投结果至 Employee 会话流（同时保证 Recipe 同步上下文隔离）；
4. 多跳级联屏障（Employee A -> 同侪 Employee B -> 下属 Worker W -> Employee B 汇总 -> 回投 Employee A）。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

import frago.cli.agent_command as agent_cli
import frago.cli.employee_commands as emp_cli
from frago.employee import EmployeeOntologyService, get_post, save_post
from frago.server.services import workbench_queue
from frago.session import async_dispatch, session_origin
from tests.conftest import clean_frago_env


@pytest.fixture()
def isolated_frago_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """隔离 FRAGO_HOME、员工目录、派发账本、会话关系账本与 CoreAgent 窗格留底目录。"""
    clean_frago_env(monkeypatch)
    monkeypatch.setenv("FRAGO_HOME", str(tmp_path))
    monkeypatch.setenv("FRAGO_EMPLOYEES_DIR", str(tmp_path / "employees"))
    monkeypatch.setenv("FRAGO_TEST_ALLOW_ASYNC_DISPATCH", "1")
    # CoreAgent 的窗格留底目录（`...<session>.log` / `.active_run`）是按 `Path.home()` 现算的，
    # 不是 import 期常量——`_redirect_protected_paths` 那类打桩罩不住它，得走它自己的
    # `FRAGO_COREAGENT_PANES_DIR` 覆写口。少了这一句，任何一次「拉起会话终端」的动作都会
    # 撞上真人数据守门人。
    monkeypatch.setenv("FRAGO_COREAGENT_PANES_DIR", str(tmp_path / "coreagent" / "panes"))

    monkeypatch.setattr(
        session_origin,
        "LAUNCH_LEDGER",
        tmp_path / "sessions" / "launches.jsonl",
    )
    monkeypatch.setattr(
        session_origin,
        "PARENT_SCAN_CACHE",
        tmp_path / "sessions" / "parent-scan.json",
    )
    session_origin.clear_cache()
    # 阻断 EmployeeOntologyService.hire -> sync_employee_ledger -> _live_tmux_session_ids
    # 访问宿主机真实 tmux server（硬总闸已验证会拦截该路径）。
    from frago.session import storage as session_storage

    monkeypatch.setattr(session_storage, "_live_tmux_session_ids", lambda: set())
    for sub in ("data", "recipes", "books", "sessions", "employees"):
        (tmp_path / sub).mkdir(parents=True, exist_ok=True)
    return tmp_path


def test_resolve_caller_session_id_across_all_five_cli_agents_and_launch_handles(
    isolated_frago_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """支柱 1：5 套 CLI Agent 环境变量与 WebUI 启动把手绑定均能准确解析出 caller_session_id。"""
    from frago.session import agy_store, codex_store, opencode_store

    env_cases = [
        ("CLAUDE_CODE_SESSION_ID", "claude-sess-101"),
        ("ANTIGRAVITY_CONVERSATION_ID", "agy-conv-202"),
        ("CODEX_THREAD_ID", "codex-thread-303"),
        ("OPENCODE_SESSION_ID", "ses_opencode_404"),
        ("FRAGO_SESSION_ID", "core_kernel_505"),
    ]
    for env_key, expected_sid in env_cases:
        for k, _ in env_cases:
            monkeypatch.delenv(k, raising=False)
        monkeypatch.setenv(env_key, expected_sid)
        assert async_dispatch.resolve_caller_session_id() == expected_sid

    for k, _ in env_cases:
        monkeypatch.delenv(k, raising=False)

    # WebUI 启动时 codex / opencode / agy 先注入 FRAGO_LAUNCH_HANDLE=webui-xxx，认领后通过 store 绑定还原真实会话 ID
    monkeypatch.setattr(
        codex_store,
        "get_binding",
        lambda h: "codex-claimed-999" if h == "webui-codex-handle" else None,
    )
    monkeypatch.setattr(
        opencode_store,
        "get_binding",
        lambda h: "ses_opencode_claimed_888" if h == "webui-opencode-handle" else None,
    )
    monkeypatch.setattr(
        agy_store,
        "get_binding",
        lambda h: "agy-claimed-777" if h == "webui-agy-handle" else None,
    )

    monkeypatch.setenv("FRAGO_LAUNCH_HANDLE", "webui-codex-handle")
    assert async_dispatch.resolve_caller_session_id() == "codex-claimed-999"

    monkeypatch.setenv("FRAGO_LAUNCH_HANDLE", "webui-opencode-handle")
    assert async_dispatch.resolve_caller_session_id() == "ses_opencode_claimed_888"

    monkeypatch.setenv("FRAGO_LAUNCH_HANDLE", "webui-agy-handle")
    assert async_dispatch.resolve_caller_session_id() == "agy-claimed-777"


def test_employee_invoke_and_ask_default_nonblocking_with_session_stream_callback(
    isolated_frago_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """支柱 2：`frago employee invoke` 与 `frago employee ask` 在会话中默认非阻塞返回 `[dispatched]`，
    后台完成后通过 `workbench_queue` + `session_send` 将 `<frago-async-callback>` 自动注入调用方员工会话流。
    """
    onto_svc = _setup_isolated_ontology(isolated_frago_env, monkeypatch)
    svc = EmployeeOntologyService()
    risk_rec, _ = svc.hire(
        "risk-observer",
        title="风险观察员",
        agent_kernel="agy",
        description="负责代理风险与脱敏巡检",
        work_scope="审查代理出口与仓库敏感信息",
    )
    dev_rec, _ = svc.hire(
        "frago-developer",
        title="frago开发专家",
        agent_kernel="agy",
        description="负责维护和开发 frago 核心代码",
        work_scope="管理 frago 架构重构、性能优化与测试验收",
    )
    caller_sid = "11111111-2222-3333-4444-555555555555"
    (isolated_frago_env / "sessions" / "claude-code" / caller_sid).mkdir(parents=True, exist_ok=True)
    workbench_queue.reset_runtime_state()
    risk_rec.active_session_ids.append(caller_sid)
    save_post(risk_rec)

    # 模拟当前处于风险观察员的 Claude Code 会话中
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", caller_sid)

    spawned_jobs: list[Path] = []
    monkeypatch.setattr(
        async_dispatch,
        "_async_spawner_override",
        lambda job_path: spawned_jobs.append(job_path),
    )

    delivered_callbacks: list[tuple[str, str]] = []

    def fake_sender(session_id: str, text: str, cwd_hint: str | None = None):
        # 投喂点在生产里是 `workbench_queue._send_prompt` 的显式注入口 `_sender_override`：
        # 它取代了从前那条「探测 session_send.send 有没有被 mock 过」的运行时自省分支。
        # 打桩旧的 `session_send.send` 现在一点作用没有——真函数照跑，会把会话终端拉起来。
        delivered_callbacks.append((session_id, text))
        return True

    monkeypatch.setattr(workbench_queue, "_sender_override", fake_sender)
    monkeypatch.setattr(workbench_queue, "is_session_busy", lambda sid: False)
    monkeypatch.setattr(
        workbench_queue,
        "detect_stop_turn_id",
        lambda sid: f"turn-stop-{len(delivered_callbacks) + 1}",
    )

    def fake_emp_turn(
        agent_kernel: str,
        prompt: str,
        *,
        cwd: str,
        timeout_s: float = 0.0,
        session_id: str | None = None,
    ) -> tuple[str, str, str]:
        return (
            session_id or "sess-dev-peer-801",
            "ok",
            "已完成派发链路非阻塞改造，168 项单测全部通过。",
        )

    monkeypatch.setattr(emp_cli, "_run_agent_turn_for_employee", fake_emp_turn)

    runner = CliRunner()
    # 1. 不带 --wait 调用 frago employee invoke -> 立即秒级返回 [dispatched]，且此时尚未阻塞执行子回合
    res = runner.invoke(
        emp_cli.employee_group,
        ["invoke", "frago-developer", "请优化会话派发链路为默认非阻塞回调"],
    )
    assert res.exit_code == 0, res.output
    assert "[dispatched]" in res.output
    assert "mode=employee_invoke" in res.output
    assert "employee_id=frago-developer" in res.output
    assert f"caller_session_id={caller_sid}" in res.output
    assert len(spawned_jobs) == 1
    assert delivered_callbacks == []  # 命令返回那一刻后台尚未回投，证明主命令零阻塞

    # 2. 推进后台 watcher 执行该任务单 -> 自动通过 workbench_queue + session_send 投递回 caller_sid
    completed_job = async_dispatch.execute_dispatch_job(spawned_jobs[0])
    assert completed_job is not None
    assert completed_job.status == "completed"
    assert len(delivered_callbacks) == 1
    cb_sid, cb_text = delivered_callbacks[0]
    assert cb_sid == caller_sid
    assert '<frago-async-callback kind="employee" mode="invoke"' in cb_text
    assert "frago-developer" in cb_text
    assert "已完成派发链路非阻塞改造，168 项单测全部通过。" in cb_text

    # 终态自动摘除活跃句柄（PM-RELEASE-20261220-OS2-EMP-CARDS-A1 消除假绿点），
    # 同时本体真源与父子派发账本完整保留历史归属
    dev_after = get_post("frago-developer")
    assert dev_after is not None
    assert completed_job.target_session_id not in dev_after.active_session_ids
    onto_rec = onto_svc.get_session(completed_job.target_session_id)
    assert onto_rec is not None
    assert onto_rec.employee_id == "frago-developer"
    assert onto_rec.lifecycle_state == "completed"
    session_origin.clear_cache()
    assert (
        session_origin.load_origin_index().parents.get(completed_job.target_session_id)
        == caller_sid
    )

    # 3. 同样验证 frago employee ask 默认非阻塞 + 回投
    ask_res = runner.invoke(
        emp_cli.employee_group,
        ["ask", "frago-developer", "当前重构影响了哪些模块？"],
    )
    assert ask_res.exit_code == 0, ask_res.output
    assert "[dispatched]" in ask_res.output
    assert "mode=employee_ask" in ask_res.output
    assert len(spawned_jobs) == 2

    async_dispatch.execute_dispatch_job(spawned_jobs[1])
    assert len(delivered_callbacks) == 2
    assert '<frago-async-callback kind="employee" mode="ask"' in delivered_callbacks[1][1]


def test_employee_worker_dispatch_new_and_resume_nonblocking_with_callback(
    isolated_frago_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """支柱 3：Employee 会话中执行 `frago agent --prompt-file` 与 `frago agent --resume` 默认秒级返回 `[dispatched]`，
    后台完成后将 Worker 产出封装为 `<frago-async-callback kind="worker">` 投递回 Employee 会话流；
    而在 Recipe 同步上下文（`FRAGO_CURRENT_RUN`）中则保持同步执行。
    """
    svc = EmployeeOntologyService()
    emp_rec, _ = svc.hire(
        "frago-developer",
        title="frago开发专家",
        agent_kernel="agy",
        description="负责 frago 核心研发",
        work_scope="管理 frago 源码与测试",
    )
    emp_sid = "sess-emp-dev-main-001"
    emp_rec.active_session_ids.append(emp_sid)
    save_post(emp_rec)

    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", emp_sid)

    spawned_jobs: list[Path] = []
    monkeypatch.setattr(
        async_dispatch,
        "_async_spawner_override",
        lambda job_path: spawned_jobs.append(job_path),
    )

    delivered_callbacks: list[tuple[str, str]] = []
    monkeypatch.setattr(
        async_dispatch,
        "_callback_sender_override",
        lambda sid, prompt, cwd: (delivered_callbacks.append((sid, prompt)) or True),
    )

    def fake_worker_sync(
        prompt_text: str,
        *,
        agent_type: str,
        session_id: str | None,
        native_session_id: bool,
        cwd: str,
        timeout: int,
        model: str | None = None,
        env_list: list[str] | None = None,
    ) -> tuple[str, str, str]:
        mode_tag = "RESUMED" if native_session_id else "NEW"
        return (
            session_id or "worker-sid-001",
            "ok",
            f"[{mode_tag}] 任务书已执行完毕，核查报告已写入 notebook.md。",
        )

    monkeypatch.setattr(agent_cli, "_run_worker_turn_sync", fake_worker_sync)
    monkeypatch.setattr(agent_cli, "should_use_ccr", lambda cfg, force=False: (False, None))

    task_md = isolated_frago_env / "task-brief.md"
    task_md.write_text("# 任务书\n请扫描 session 子系统并生成审计摘要", encoding="utf-8")

    runner = CliRunner()
    # 1. 新开 Worker：默认非阻塞返回 [dispatched]
    res_new = runner.invoke(
        agent_cli.agent,
        ["--prompt-file", str(task_md), "--agent-type", "codex"],
    )
    assert res_new.exit_code == 0, res_new.output
    assert "[dispatched]" in res_new.output
    assert "mode=worker_new" in res_new.output
    assert f"caller_session_id={emp_sid}" in res_new.output
    assert len(spawned_jobs) == 1

    job_new = async_dispatch.execute_dispatch_job(spawned_jobs[0])
    assert job_new is not None
    assert job_new.status == "completed"
    assert len(delivered_callbacks) == 1
    assert delivered_callbacks[0][0] == emp_sid
    assert '<frago-async-callback kind="worker" mode="new"' in delivered_callbacks[0][1]
    assert "[NEW] 任务书已执行完毕" in delivered_callbacks[0][1]

    # 2. 续接已有 Worker（--resume）：默认非阻塞返回 [dispatched]
    existing_worker_sid = job_new.target_session_id
    res_resume = runner.invoke(
        agent_cli.agent,
        ["--resume", existing_worker_sid, "--prompt-file", str(task_md), "--agent-type", "codex"],
    )
    assert res_resume.exit_code == 0, res_resume.output
    assert "[dispatched]" in res_resume.output
    assert "mode=worker_resume" in res_resume.output
    assert f"worker_session_id={existing_worker_sid}" in res_resume.output
    assert len(spawned_jobs) == 2

    job_resume = async_dispatch.execute_dispatch_job(spawned_jobs[1])
    assert job_resume is not None
    assert len(delivered_callbacks) == 2
    assert '<frago-async-callback kind="worker" mode="resume"' in delivered_callbacks[1][1]
    assert "[RESUMED] 任务书已执行完毕" in delivered_callbacks[1][1]

    # 3. Recipe 同步隔离：当 FRAGO_CURRENT_RUN 存在时，should_dispatch_worker_async 为 False
    monkeypatch.setenv("FRAGO_CURRENT_RUN", "recipe-run-001")
    assert (
        async_dispatch.should_dispatch_worker_async(
            emp_sid,
            wait_for_answer=False,
            force_async=False,
            dry_run=False,
        )
        is False
    )


def test_multihop_cascade_barrier_waits_for_child_worker_before_employee_callback(
    isolated_frago_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """支柱 4：多跳级联屏障（Employee A -> Peer Employee B -> Worker W -> Employee B -> Employee A）。
    当同侪员工 B 在其首轮中异步派发了下属 Worker W 时，盯梢员工 B 的 watcher 会等待 Worker W 完成并汇总后，
    才将最终结论回投给发起方员工 A，绝不会把员工 B 中间的 `[dispatched]` 过渡消息误当成最终结论回传给 A。
    """
    svc = EmployeeOntologyService()
    svc.hire("emp-a", title="员工A", agent_kernel="agy")
    svc.hire("emp-b", title="员工B", agent_kernel="agy")

    sid_a = "sess-emp-a-100"
    sid_b = "sess-emp-b-200"
    sid_w = "sess-worker-w-300"

    # 模拟员工 A 已向员工 B 发起了一次异步 invoke
    job_ab = async_dispatch.AsyncDispatchJob(
        job_id="disp-ab-001",
        kind="employee",
        mode="invoke",
        caller_session_id=sid_a,
        caller_employee_id="emp-a",
        caller_cwd=str(isolated_frago_env),
        target_session_id=sid_b,
        target_name="emp-b",
        employee_id="emp-b",
        agent="agy",
        cwd=str(isolated_frago_env),
        prompt="请核查并修复架构问题",
        task_summary="请核查并修复架构问题",
        status="running",
    )
    job_ab_path = async_dispatch.save_dispatch_job(job_ab)

    # 模拟员工 B 在首轮执行时，没有直接干活，而是向自己的下属 Worker W 发起了一张子异步任务单，
    # 然后员工 B 的首轮立即返回了 "[dispatched] 已派发给 Worker W"
    def fake_emp_b_turn(
        agent_kernel: str,
        prompt: str,
        *,
        cwd: str,
        timeout_s: float = 0.0,
        session_id: str | None = None,
    ) -> tuple[str, str, str]:
        child_job = async_dispatch.AsyncDispatchJob(
            job_id="disp-bw-002",
            kind="worker",
            mode="new",
            caller_session_id=sid_b,
            caller_employee_id="emp-b",
            caller_cwd=cwd,
            target_session_id=sid_w,
            target_name=sid_w,
            employee_id=None,
            agent="claude",
            cwd=cwd,
            prompt="执行具体代码修复",
            task_summary="执行具体代码修复",
            status="completed",
            exit_code=0,
            output="【员工B复核后的最终结论】Worker W 已完成全部 3 处模块重构并通过回归测试。",
        )
        async_dispatch.save_dispatch_job(child_job)
        # 同时写入员工 B 会话在收到 Worker 回传后的最终 assistant 结论记录
        b_dir = isolated_frago_env / "sessions" / "agy" / sid_b
        b_dir.mkdir(parents=True, exist_ok=True)
        (b_dir / "raw.jsonl").write_text(
            json.dumps(
                {
                    "step_index": 0,
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-11-06T15:00:00Z",
                    "content": "[dispatched] 已派发 Worker W 执行",
                },
                ensure_ascii=False,
            )
            + "\n"
            + json.dumps(
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-11-06T15:02:00Z",
                    "content": "【员工B复核后的最终结论】Worker W 已完成全部 3 处模块重构并通过回归测试。",
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        return sid_b, "ok", "[dispatched] 已派发 Worker W 执行"

    monkeypatch.setattr(emp_cli, "_run_agent_turn_for_employee", fake_emp_b_turn)

    # 让 wait_for_pending_child_dispatches 能感知到子任务并提取最终结论
    orig_has_pending = async_dispatch.has_pending_async_work
    check_calls = {"n": 0}

    def fake_has_pending(session_id: str) -> bool:
        if session_id == sid_b:
            check_calls["n"] += 1
            # 第一次检查时模拟子任务刚收口，触发级联提取
            return check_calls["n"] == 1
        return orig_has_pending(session_id)

    monkeypatch.setattr(async_dispatch, "has_pending_async_work", fake_has_pending)
    monkeypatch.setattr(workbench_queue, "is_session_busy", lambda sid: False)

    delivered_to_a: list[tuple[str, str]] = []
    monkeypatch.setattr(
        async_dispatch,
        "_callback_sender_override",
        lambda sid, prompt, cwd: (delivered_to_a.append((sid, prompt)) or True),
    )

    finished = async_dispatch.execute_dispatch_job(job_ab_path)
    assert finished is not None
    assert finished.status == "completed"
    assert len(delivered_to_a) == 1
    assert delivered_to_a[0][0] == sid_a
    assert "【员工B复核后的最终结论】Worker W 已完成全部 3 处模块重构并通过回归测试。" in delivered_to_a[0][1]


def test_worker_resume_supersedes_running_job_and_suppresses_bogus_failed_callback(
    isolated_frago_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """回归（disp-0c1150941a47 / disp-580a86cdc45c）：当首轮 Worker 派发仍在运行时，
    员工因人类追加指令对同一 worker_session_id 发起 --resume 追派，前序派发单必须被标记为
    superseded，且前序 watcher 被抢占退出后严禁向父会话发送虚假的 status="failed" 回传报文。
    """
    caller_sid = "98dae23a-483c-45a1-b335-5464cb994225"
    worker_sid = "core_167b99d9aafc4e2f9a7401c02f69c989"

    spawned_jobs: list[Path] = []
    monkeypatch.setattr(
        async_dispatch,
        "_async_spawner_override",
        lambda job_path: spawned_jobs.append(job_path),
    )

    delivered_callbacks: list[tuple[str, str]] = []
    monkeypatch.setattr(
        async_dispatch,
        "_callback_sender_override",
        lambda sid, prompt, cwd: (delivered_callbacks.append((sid, prompt)) or True),
    )

    # 1. 首轮派发（mode="new"），此时处于 running 状态尚未完成
    job1 = async_dispatch.dispatch_worker_turn_async(
        mode="new",
        caller_session_id=caller_sid,
        caller_cwd=str(isolated_frago_env),
        target_session_id=worker_sid,
        agent="coreagent",
        cwd=str(isolated_frago_env),
        prompt="# 任务书：排查 3D 桌宠语音识别",
        task_summary="# 任务书：排查 3D 桌宠语音识别",
    )
    assert job1.status == "running"

    # 2. 首轮执行期间，对同一 worker_sid 发起追派（mode="resume"）
    job2 = async_dispatch.dispatch_worker_turn_async(
        mode="resume",
        caller_session_id=caller_sid,
        caller_cwd=str(isolated_frago_env),
        target_session_id=worker_sid,
        agent="coreagent",
        cwd=str(isolated_frago_env),
        prompt="【用户紧急追加红线指令】修完别直接装机重启",
        task_summary="【用户紧急追加红线指令】修完别直接装机重启",
        resume=worker_sid,
    )

    # 追派单落盘时，前序仍在 running 的 job1 已被标记为 superseded
    reloaded_job1 = async_dispatch.load_dispatch_job(job1.job_id)
    assert reloaded_job1 is not None
    assert reloaded_job1.status == "superseded"
    assert reloaded_job1.superseded_by == job2.job_id

    # 模拟 job1 的后台 watcher 在运行中被抢占（即便底层返回 error，也必须在收尾时识别 superseded 并静默退出）
    def fake_worker_sync(
        prompt_text: str,
        *,
        agent_type: str,
        session_id: str | None,
        native_session_id: bool,
        cwd: str,
        timeout: int,
        model: str | None = None,
        env_list: list[str] | None = None,
    ) -> tuple[str, str, str]:
        if not native_session_id:
            return worker_sid, "error", "frago-core: 会话记录 .../core_167b99d9.jsonl"
        return worker_sid, "ok", "已完成 Whisper 防噪修复并通过 24 项单元测试。"

    monkeypatch.setattr(agent_cli, "_run_worker_turn_sync", fake_worker_sync)

    res1 = async_dispatch.execute_dispatch_job(spawned_jobs[0])
    assert res1 is not None
    assert res1.status == "superseded"
    assert delivered_callbacks == []

    res2 = async_dispatch.execute_dispatch_job(spawned_jobs[1])
    assert res2 is not None
    assert res2.status == "completed"
    assert len(delivered_callbacks) == 1
    assert f'job_id="{job2.job_id}"' in delivered_callbacks[0][1]
    assert 'status="completed"' in delivered_callbacks[0][1]


def test_tmux_core_process_marks_previous_run_superseded_without_killing_new_pane(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 TmuxCoreProcess 启动同名新轮次时，会向旧 run_dir 写入 superseded 标记并更新 .active_run，
    使旧实例 is_alive() 立即变为 False，且旧实例 wait() 退出时不会误杀新轮次的 tmux 窗格。
    """
    from frago.agent_driver import coreagent_pane_host as pane_host

    monkeypatch.setenv("FRAGO_COREAGENT_PANES_DIR", str(tmp_path / "panes"))
    killed_targets: list[str] = []

    def fake_subprocess_run(argv: list[str], **_kwargs: Any):
        if len(argv) >= 3 and argv[0] == "tmux" and argv[1] == "kill-session":
            killed_targets.append(argv[-1])

        class _Res:
            returncode = 0
            stdout = "12345\n"
            stderr = ""

        return _Res()

    monkeypatch.setattr(pane_host, "assert_tmux_allowed", lambda *_a, **_k: None)
    monkeypatch.setattr(pane_host, "detect_tmux_version", lambda *_a, **_k: (3, 4))
    monkeypatch.setattr(pane_host.subprocess, "run", fake_subprocess_run)

    sid = "core_167b99d9aafc4e2f9a7401c02f69c989"
    proc1 = pane_host.TmuxCoreProcess(
        session_id=sid,
        cmd=["frago-core"],
        cwd=str(tmp_path),
        env={},
        mode="oneshot",
        prompt_text="turn 1",
    )
    assert proc1.is_superseded() is False
    assert proc1.is_alive() is True

    # 同一 session_id 启动第二轮 TmuxCoreProcess，抢占同名窗格
    proc2 = pane_host.TmuxCoreProcess(
        session_id=sid,
        cmd=["frago-core"],
        cwd=str(tmp_path),
        env={},
        mode="oneshot",
        prompt_text="turn 2",
    )
    assert proc1.is_superseded() is True
    assert proc1.is_alive() is False
    assert proc1.returncode == 130
    assert proc2.is_superseded() is False
    assert proc2.is_alive() is True

    kills_before_wait = len(killed_targets)
    rc1 = proc1.wait(timeout=0.5)
    assert rc1 == 130
    # proc1 已被抢占取代，wait() 退出时绝不可调用 _kill_tmux_quietly 误杀 proc2 的窗格
    assert len(killed_targets) == kills_before_wait

    proc1.cleanup_runtime_dir()
    # proc1 清理自身目录时，不能删掉指向 proc2 的 .active_run 登记文件
    assert pane_host.active_run_marker_path(sid).is_file()
    proc2.cleanup_runtime_dir()
    assert not pane_host.active_run_marker_path(sid).is_file()


def test_employee_role_env_isolation_and_builtin_worker_rule(
    isolated_frago_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """修复 1（问题 1 · P0）：数字员工会话必须注入 FRAGO_AGENT_ROLE=employee 与 FRAGO_EMPLOYEE_ID，
    且 builtin-session-start-worker-role 仅匹配 FRAGO_AGENT_ROLE == 'worker' 且无 FRAGO_EMPLOYEE_ID。
    """
    # 1. sanitize_child_env 针对 employee 与 worker 的角色变量隔离
    emp_env = async_dispatch.sanitize_child_env(
        {"FRAGO_AGENT_ROLE": "worker", "PATH": "/usr/bin"},
        target_session_id="sess-emp-1",
        target_employee_id="lenovo",
    )
    assert emp_env["FRAGO_AGENT_ROLE"] == "employee"
    assert emp_env["FRAGO_EMPLOYEE_ID"] == "lenovo"
    assert emp_env["FRAGO_SESSION_ID"] == "sess-emp-1"

    worker_env = async_dispatch.sanitize_child_env(
        {"FRAGO_AGENT_ROLE": "employee", "FRAGO_EMPLOYEE_ID": "lenovo", "PATH": "/usr/bin"},
        target_session_id="sess-worker-1",
        target_employee_id=None,
    )
    assert "FRAGO_EMPLOYEE_ID" not in worker_env
    assert worker_env.get("FRAGO_AGENT_ROLE") != "employee"

    # 2. _run_agent_turn_for_employee 向 SessionLauncher 传递 FRAGO_AGENT_ROLE=employee 与 FRAGO_EMPLOYEE_ID
    captured_env: dict[str, str] = {}

    class _FakeLauncher:
        def run(self, prompt: str, **kwargs: Any):
            captured_env.update(kwargs.get("env") or {})

            class _Res:
                status = "ok"
                text = "done"

            return _Res()

    import frago.agent_driver as ad_mod

    monkeypatch.setattr(ad_mod, "SessionLauncher", _FakeLauncher)
    emp_cli._run_agent_turn_for_employee(
        "agy",
        "check apexp",
        cwd=str(isolated_frago_env),
        session_id="pre-handle-1",
        employee_id="lenovo",
    )
    assert captured_env.get("FRAGO_AGENT_ROLE") == "employee"
    assert captured_env.get("FRAGO_EMPLOYEE_ID") == "lenovo"

    # 3. builtin-rules.json 中的 builtin-session-start-worker-role 仅匹配 worker 且排除 FRAGO_EMPLOYEE_ID
    rules_path = (
        Path(__file__).resolve().parents[3]
        / "src"
        / "frago"
        / "resources"
        / "hook"
        / "builtin-rules.json"
    )
    rules_data = json.loads(rules_path.read_text(encoding="utf-8"))
    worker_rule = next(
        r for r in rules_data["rules"] if r["id"] == "builtin-session-start-worker-role"
    )
    assert worker_rule["match"]["type"] == "all_of"
    clauses = worker_rule["match"]["clauses"]
    assert any(
        c.get("type") == "not"
        and c.get("clause", {}).get("type") == "env_ne"
        and c.get("clause", {}).get("name") == "FRAGO_AGENT_ROLE"
        and c.get("clause", {}).get("value") == "worker"
        for c in clauses
    )
    assert any(
        c.get("type") == "not"
        and c.get("clause", {}).get("type") == "env_exists"
        and c.get("clause", {}).get("name") == "FRAGO_EMPLOYEE_ID"
        for c in clauses
    )


def test_agy_claimed_session_id_dynamically_updates_dispatch_job_and_error_message_fails_fast(
    isolated_frago_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """修复 2（问题 2 · P0）：当 agy 认领绑定原生 conversation_id 时，立即动态回写 AsyncDispatchJob.target_session_id；
    当子会话遭遇 SYSTEM ERROR_MESSAGE 异常终止时，派发单收口为 status='failed' 并回投 status='failed' 报文。
    """
    from frago.session import agy_store

    monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(isolated_frago_env / "agy_app"))
    svc = EmployeeOntologyService()
    svc.hire("lenovo", title="Lenovo专员", agent_kernel="agy")

    caller_sid = "c8ba0e28-c613-4839-8513-77a88bd17952"
    pre_handle = "c3c907bf-abfa-43ad-a5c2-7136bcf51d81"
    claimed_cid = "3c6325da-af04-4597-bbbc-a6b15538423e"

    job = async_dispatch.AsyncDispatchJob(
        job_id="disp-d11ea754712f",
        kind="employee",
        mode="invoke",
        caller_session_id=caller_sid,
        caller_employee_id="personal-assistant",
        caller_cwd=str(isolated_frago_env),
        target_session_id=pre_handle,
        target_name="lenovo",
        employee_id="lenovo",
        agent="agy",
        cwd=str(isolated_frago_env),
        prompt="推进三张 Jira 卡",
        task_summary="推进三张 Jira 卡",
        status="running",
    )
    job_path = async_dispatch.save_dispatch_job(job)

    # 模拟在回合运行期间 agy_store.put_binding 认领了真实会话 ID，断言磁盘上的派发单立即同步更新
    def fake_emp_turn_with_claim_and_error(
        agent_kernel: str,
        prompt: str,
        *,
        cwd: str,
        timeout_s: float = 0.0,
        session_id: str | None = None,
        employee_id: str | None = None,
    ) -> tuple[str, str, str]:
        assert session_id == pre_handle
        assert employee_id == "lenovo"
        agy_store.put_binding(pre_handle, claimed_cid, cwd)
        mid_disk = async_dispatch.load_dispatch_job(job_path)
        assert mid_disk is not None
        assert mid_disk.target_session_id == claimed_cid
        return (
            claimed_cid,
            "error",
            "UNAUTHENTICATED (code 401): Request had invalid authentication credentials.",
        )

    monkeypatch.setattr(emp_cli, "_run_agent_turn_for_employee", fake_emp_turn_with_claim_and_error)

    delivered_callbacks: list[tuple[str, str]] = []
    monkeypatch.setattr(
        async_dispatch,
        "_callback_sender_override",
        lambda sid, prompt, cwd: (delivered_callbacks.append((sid, prompt)) or True),
    )

    finished = async_dispatch.execute_dispatch_job(job_path)
    assert finished is not None
    assert finished.target_session_id == claimed_cid
    assert finished.exit_code == 1
    assert finished.status == "failed"
    assert "UNAUTHENTICATED (code 401)" in finished.error

    assert len(delivered_callbacks) == 1
    cb_sid, cb_text = delivered_callbacks[0]
    assert cb_sid == caller_sid
    assert f'session_id="{claimed_cid}"' in cb_text
    assert 'status="failed"' in cb_text
    assert "UNAUTHENTICATED (code 401)" in cb_text


def _make_worker_job(*, output: str, target_session_id: str = "worker-sid-900") -> Any:
    return async_dispatch.AsyncDispatchJob(
        job_id="disp-summary-001",
        kind="worker",
        mode="new",
        caller_session_id="sess-caller-001",
        caller_employee_id=None,
        caller_cwd="/tmp",
        target_session_id=target_session_id,
        target_name=target_session_id,
        employee_id=None,
        agent="claude",
        cwd="/tmp",
        prompt="# 任务书",
        task_summary="# 任务书：回传报文摘要化",
        status="completed",
        exit_code=0,
        output=output,
    )


def test_summarize_callback_body_keeps_short_output_verbatim() -> None:
    """改动 3：短输出（<= 600 字符）原样保留，不丢信息、不追加省略提示。"""
    short_body = "已完成验证，**48 项测试全部通过**，无需补充。"
    assert len(short_body) <= 600
    assert (
        async_dispatch.summarize_callback_body(short_body, "worker-sid-900") == short_body
    )

    # 恰好等于阈值时同样不截断（边界取闭区间）
    boundary_body = "字" * 600
    assert (
        async_dispatch.summarize_callback_body(boundary_body, "worker-sid-900")
        == boundary_body
    )


def test_summarize_callback_body_truncates_long_output_with_lookup_guide() -> None:
    """改动 3：超长输出保留前段核心内容，明确省略字数，并指引回目标会话取全文。"""
    head_marker = "【核心结论】三处模块重构完成并通过回归测试。"
    long_body = head_marker + "铺陈" * 900
    assert len(long_body) > 600

    summarized = async_dispatch.summarize_callback_body(long_body, "worker-sid-900")

    # 保留前段核心内容
    assert summarized.startswith(head_marker)
    # 明确省略字数，且与真实省略量一致
    omitted = len(long_body) - len(summarized.split("\n\n")[0])
    assert f"此处省略 {omitted} 字" in summarized
    # 指引两条查全路径：回目标会话问，或读落盘报告
    assert "frago session ask worker-sid-900" in summarized
    assert "落盘的交付报告" in summarized
    # 截断后总量显著小于原文，不再把长报告整篇灌进父会话
    assert len(summarized) < len(long_body)


def test_summarize_callback_body_closes_dangling_code_fence() -> None:
    """改动 3：截断点落在 ``` 代码围栏内时补一个闭合围栏，防止省略提示与查全指引被 Markdown
    当成代码块内容吞掉，父会话看不到「去哪里取全文」。
    """
    long_body = "【结论】\n```bash\n" + "echo 逐行输出\n" * 60
    assert len(long_body) > 600

    summarized = async_dispatch.summarize_callback_body(long_body, "worker-sid-900")

    assert summarized.count("```") % 2 == 0
    assert "此处省略" in summarized
    assert "frago session ask worker-sid-900" in summarized


def test_format_callback_prompt_truncates_long_body_and_keeps_parse_contract() -> None:
    """改动 3：超长回传报文正文被摘要化，但属性行、小节标题与尾部引导语前缀全部保持不变，
    确保前端 `asyncCallbackBlocks.ts` 的解析器（属性对、`### 小节`、`---` 后的固定前缀）继续可用。
    """
    long_body = "【Worker 结论】链路已修通。" + "细节" * 800
    job = _make_worker_job(output=long_body)

    prompt = async_dispatch.format_callback_prompt(job)

    # 属性行前缀与小节标题不变（前端 `asyncCallbackBlocks.ts` 按正则解析属性对，不依赖末尾属性顺序）
    assert (
        '<frago-async-callback kind="worker" mode="new" '
        'job_id="disp-summary-001" worker_session_id="worker-sid-900" status="completed" '
        in prompt
    )
    assert 'caller_audience="human_direct">' in prompt
    assert "### Worker 交付结果" in prompt
    assert "\n---\n" in prompt
    assert prompt.rstrip().endswith("</frago-async-callback>")
    # 正文已摘要化并附查全指引
    assert "此处省略" in prompt
    assert "frago session ask worker-sid-900" in prompt
    # 尾部引导语前缀保持前端正则依赖的原句
    assert "请作为管理者（Employee）结合领域知识与执行准则审核上述 Worker 产出：" in prompt
    assert "仅需一句话确认收口，严禁全文复述" in prompt


def test_format_callback_prompt_keeps_short_body_intact_for_employee_kind() -> None:
    """改动 3：短回传（员工协查）正文完整保留，且尾部引导语收紧为防重复铺陈表达。"""
    short_body = "定位到原因：缺少前端独立卡片解析。"
    job = async_dispatch.AsyncDispatchJob(
        job_id="disp-summary-002",
        kind="employee",
        mode="ask",
        caller_session_id="sess-caller-001",
        caller_employee_id="frago-developer",
        caller_cwd="/tmp",
        target_session_id="sess-peer-700",
        target_name="frago-developer",
        employee_id="frago-developer",
        agent="agy",
        cwd="/tmp",
        prompt="请排查",
        task_summary="请排查 async_dispatch 投喂链路",
        status="completed",
        exit_code=0,
        output=short_body,
    )

    prompt = async_dispatch.format_callback_prompt(job)

    assert short_body in prompt
    assert "此处省略" not in prompt
    assert "### 同侪员工返回结论" in prompt
    assert "请基于上述同侪员工回传结论，结合你掌握的领域背景与事务围栏进行复核：" in prompt
    assert "仅需一句话确认收口，严禁全文复述" in prompt


def test_coreagent_async_dispatch_and_resume_preserve_non_default_profile_id(
    isolated_frago_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """回归：非默认 coreagent 连接（如 a2ef38c1 WorkBuddy Hy4 Pro）经异步派发与 resume 时，
    必须完整透传 profile_id 到 AsyncDispatchJob → _run_worker_turn_sync → kernel_backend.run_turn，
    不得丢弃 profile_id 导致 frago-core 回落读取 coreagent_profile_id（8080）。
    """
    import frago.cli.agent_command as agent_cli
    from frago.agent_driver import kernel_backend
    from frago.init.profile_manager import APIProfile, add_profile, bind_harness

    svc = EmployeeOntologyService()
    svc.hire("lenovo", title="Lenovo专员", agent_kernel="agy")
    emp_sid = "11111111-2222-4333-8444-555555555555"
    monkeypatch.setenv("FRAGO_SESSION_ID", emp_sid)
    monkeypatch.setenv("FRAGO_EMPLOYEE_ID", "lenovo")

    default_agy = APIProfile(
        id="3558ddb3",
        name="AGY Gemini 4 Argon",
        endpoint_type="custom",
        api_key="sk-agy-test",
        url="http://127.0.0.1:8080",
        default_model="gemini-4-argon-high",
    )
    wb_hy4 = APIProfile(
        id="a2ef38c1",
        name="WorkBuddy Hy4 Pro",
        endpoint_type="custom",
        api_key="sk-wb-test",
        url="http://127.0.0.1:8787/workbuddy",
        default_model="hy4std",
    )
    add_profile(default_agy)
    add_profile(wb_hy4)
    bind_harness("coreagent", "main", default_agy.id)
    bind_harness("coreagent", "worker", default_agy.id)

    spawned_jobs: list[Path] = []
    monkeypatch.setattr(
        async_dispatch,
        "_spawn_detached_watcher",
        lambda job_path, **_kw: spawned_jobs.append(job_path) or 54321,
    )
    monkeypatch.setattr(
        async_dispatch,
        "_callback_sender_override",
        lambda _sid, _prompt, _cwd: True,
    )
    monkeypatch.setattr(agent_cli, "should_use_ccr", lambda cfg, force=False: (False, None))

    run_calls: list[dict[str, Any]] = []

    def fake_kernel_run_turn(prompt_text: str, **kwargs: Any):
        run_calls.append({"prompt": prompt_text, **kwargs})
        return kernel_backend.KernelTurn(text="OK", status="ok", duration_ms=12)

    monkeypatch.setattr(kernel_backend, "run_turn", fake_kernel_run_turn)

    task_md = isolated_frago_env / "hy4-task.md"
    task_md.write_text("Reply OK", encoding="utf-8")

    runner = CliRunner()
    res_new = runner.invoke(
        agent_cli.agent,
        [
            "--agent-type",
            "coreagent",
            "--use-profile",
            "WorkBuddy Hy4 Pro",
            "--prompt-file",
            str(task_md),
        ],
    )
    assert res_new.exit_code == 0, res_new.output
    assert "[dispatched]" in res_new.output
    assert len(spawned_jobs) == 1

    saved_job = async_dispatch.load_dispatch_job(spawned_jobs[0])
    assert saved_job is not None
    assert saved_job.profile_id == "a2ef38c1"
    assert saved_job.profile_name == "WorkBuddy Hy4 Pro"
    assert saved_job.model == "hy4std"
    assert saved_job.model_source == "profile_default"

    finished_new = async_dispatch.execute_dispatch_job(spawned_jobs[0])
    assert finished_new is not None
    assert finished_new.status == "completed"
    assert len(run_calls) == 1
    assert run_calls[0]["profile_id"] == "a2ef38c1"
    assert run_calls[0]["model"] == "hy4std"
    assert "FRAGO_KERNEL_MODEL" not in (run_calls[0].get("env") or {})

    # 场景 B：worker 槽位绑定为 a2ef38c1（不传 --use-profile），AsyncDispatchJob 必须同时保留 profile_id=a2ef38c1 与 model=hy4std
    bind_harness("coreagent", "worker", wb_hy4.id)
    res_bound = runner.invoke(
        agent_cli.agent,
        ["--agent-type", "coreagent", "--prompt-file", str(task_md)],
    )
    assert res_bound.exit_code == 0, res_bound.output
    assert len(spawned_jobs) == 2

    bound_job = async_dispatch.load_dispatch_job(spawned_jobs[1])
    assert bound_job is not None
    assert bound_job.profile_id == "a2ef38c1"
    assert bound_job.model == "hy4std"

    finished_bound = async_dispatch.execute_dispatch_job(spawned_jobs[1])
    assert finished_bound is not None
    assert finished_bound.status == "completed"
    assert len(run_calls) == 2
    assert run_calls[1]["profile_id"] == "a2ef38c1"
    assert run_calls[1]["model"] == "hy4std"

    # 把 worker 槽位切回 3558ddb3 后再续跑原先跑在 a2ef38c1 上的会话（不传 --use-profile），仍必须保留 a2ef38c1
    bind_harness("coreagent", "worker", default_agy.id)
    worker_sid = finished_new.target_session_id
    sess_dir = isolated_frago_env / "coreagent" / "sessions" / "-tmp"
    sess_dir.mkdir(parents=True, exist_ok=True)
    (sess_dir / f"{worker_sid}.jsonl").write_text(
        json.dumps({"type": "session-profile", "profileId": "a2ef38c1", "sessionId": worker_sid})
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "frago.session.coreagent_store.sessions_root",
        lambda: isolated_frago_env / "coreagent" / "sessions",
    )

    res_resume = runner.invoke(
        agent_cli.agent,
        ["--resume", worker_sid, "--prompt-file", str(task_md)],
    )
    assert res_resume.exit_code == 0, res_resume.output
    assert len(spawned_jobs) == 3

    resumed_job = async_dispatch.load_dispatch_job(spawned_jobs[2])
    assert resumed_job is not None
    assert resumed_job.profile_id == "a2ef38c1"
    assert resumed_job.model == "hy4std"

    finished_resume = async_dispatch.execute_dispatch_job(spawned_jobs[2])
    assert finished_resume is not None
    assert finished_resume.status == "completed"
    assert len(run_calls) == 3
    assert run_calls[2]["profile_id"] == "a2ef38c1"
    assert run_calls[2]["model"] == "hy4std"


def test_supersede_converges_delivery_state_via_ontology_across_all_write_sites(
    isolated_frago_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """5 处 superseded 写点全部走公共收口 helper，并经本体契约把 delivery_state 收敛为 failed。"""

    def _make_job(job_id: str, *, delivery_state: str = "queued") -> async_dispatch.AsyncDispatchJob:
        j = async_dispatch.AsyncDispatchJob(
            job_id=job_id,
            kind="worker",
            mode="new",
            caller_session_id="caller-1",
            caller_employee_id=None,
            caller_cwd="/tmp",
            target_session_id="target-1",
            target_name="target-1",
            employee_id=None,
            agent="claude",
            cwd="/tmp",
            prompt="hello",
            task_summary="hello",
            status="running",
            turn_seq=1,
            delivery_state=delivery_state,
        )
        async_dispatch.save_dispatch_job(j)
        return j

    # 1) 写点 1：supersede_active_jobs_for_target（覆盖 queued 与 delivering 两种起点）
    _make_job("disp-old-q", delivery_state="queued")
    _make_job("disp-old-d", delivery_state="delivering")
    sup_ids = async_dispatch.supersede_active_jobs_for_target(
        "target-1",
        new_job_id="disp-new-1",
        caller_session_id="caller-1",
    )
    assert set(sup_ids) == {"disp-old-q", "disp-old-d"}
    for old_id in sup_ids:
        loaded = async_dispatch.load_dispatch_job(old_id)
        assert loaded is not None
        assert loaded.status == "superseded"
        assert loaded.delivery_state == "failed"
        assert loaded.superseded_by == "disp-new-1"
        assert loaded.error == "Superseded by disp-new-1"
        assert loaded.delivery_error == "Superseded by disp-new-1"

    # 清理前序单据，依次验证 execute_dispatch_job 中 4 处 superseded 检查点
    for p in async_dispatch.dispatch_store_dir().glob("*.json"):
        p.unlink()

    # 2) 写点 2：execute_dispatch_job 入口即被顶替
    j2 = _make_job("disp-exec-pre")
    p2 = async_dispatch.save_dispatch_job(j2)
    monkeypatch.setattr(async_dispatch, "is_job_superseded", lambda _j: (True, "disp-win-2"))
    res2 = async_dispatch.execute_dispatch_job(p2)
    assert res2 is not None and res2.status == "superseded" and res2.delivery_state == "failed"
    assert res2.error == "Superseded by disp-win-2"

    # 3) 写点 3：_execute_worker_job 返回后被顶替
    j3 = _make_job("disp-exec-post")
    p3 = async_dispatch.save_dispatch_job(j3)
    calls3 = {"n": 0}

    def _sup_after_run(_j: async_dispatch.AsyncDispatchJob) -> tuple[bool, str | None]:
        calls3["n"] += 1
        return (False, None) if calls3["n"] == 1 else (True, "disp-win-3")

    monkeypatch.setattr(async_dispatch, "is_job_superseded", _sup_after_run)
    monkeypatch.setattr(async_dispatch, "_execute_worker_job", lambda _j: (0, "ok", ""))
    res3 = async_dispatch.execute_dispatch_job(p3)
    assert res3 is not None and res3.status == "superseded" and res3.delivery_state == "failed"
    assert res3.error == "Superseded by disp-win-3"

    # 4) 写点 4：_execute_worker_job 抛异常时被顶替
    j4 = _make_job("disp-exec-exc")
    p4 = async_dispatch.save_dispatch_job(j4)
    calls4 = {"n": 0}

    def _sup_in_exc(_j: async_dispatch.AsyncDispatchJob) -> tuple[bool, str | None]:
        calls4["n"] += 1
        return (False, None) if calls4["n"] == 1 else (True, "disp-win-4")

    monkeypatch.setattr(async_dispatch, "is_job_superseded", _sup_in_exc)
    monkeypatch.setattr(
        async_dispatch,
        "_execute_worker_job",
        lambda _j: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    res4 = async_dispatch.execute_dispatch_job(p4)
    assert res4 is not None and res4.status == "superseded" and res4.delivery_state == "failed"
    assert res4.error == "Superseded by disp-win-4"

    # 5) 写点 5：wait_for_pending_child_dispatches 之后、回投之前被顶替
    j5 = _make_job("disp-exec-cascade")
    p5 = async_dispatch.save_dispatch_job(j5)
    calls5 = {"n": 0}

    def _sup_post_cascade(_j: async_dispatch.AsyncDispatchJob) -> tuple[bool, str | None]:
        calls5["n"] += 1
        return (False, None) if calls5["n"] <= 2 else (True, "disp-win-5")

    monkeypatch.setattr(async_dispatch, "is_job_superseded", _sup_post_cascade)
    monkeypatch.setattr(async_dispatch, "_execute_worker_job", lambda _j: (0, "ok", ""))
    monkeypatch.setattr(async_dispatch, "wait_for_pending_child_dispatches", lambda *_a, **_kw: "")
    res5 = async_dispatch.execute_dispatch_job(p5)
    assert res5 is not None and res5.status == "superseded" and res5.delivery_state == "failed"
    assert res5.error == "Superseded by disp-win-5"


def test_reconcile_superseded_dispatch_jobs_is_idempotent(isolated_frago_env: Path) -> None:
    """存量 superseded + queued/delivering 残留单据在巡检/读取时自动幂等收敛为 failed。"""
    legacy_q = async_dispatch.AsyncDispatchJob(
        job_id="disp-legacy-q",
        kind="worker",
        mode="new",
        caller_session_id="c-1",
        caller_employee_id=None,
        caller_cwd="/tmp",
        target_session_id="t-1",
        target_name="t-1",
        employee_id=None,
        agent="claude",
        cwd="/tmp",
        prompt="p",
        task_summary="p",
        status="superseded",
        superseded_by="disp-newer",
        delivery_state="queued",
    )
    legacy_d = async_dispatch.AsyncDispatchJob(
        job_id="disp-legacy-d",
        kind="worker",
        mode="new",
        caller_session_id="c-1",
        caller_employee_id=None,
        caller_cwd="/tmp",
        target_session_id="t-2",
        target_name="t-2",
        employee_id=None,
        agent="claude",
        cwd="/tmp",
        prompt="p",
        task_summary="p",
        status="superseded",
        superseded_by="disp-newer-2",
        delivery_state="delivering",
    )
    async_dispatch.save_dispatch_job(legacy_q)
    async_dispatch.save_dispatch_job(legacy_d)

    first = async_dispatch.reconcile_superseded_dispatch_jobs()
    assert set(first) == {"disp-legacy-q", "disp-legacy-d"}
    assert async_dispatch.load_dispatch_job("disp-legacy-q").delivery_state == "failed"  # type: ignore[union-attr]
    assert async_dispatch.load_dispatch_job("disp-legacy-d").delivery_state == "failed"  # type: ignore[union-attr]

    # 二次运行幂等，无重复跃迁
    second = async_dispatch.reconcile_superseded_dispatch_jobs()
    assert second == []


def test_superseded_agy_session_terminates_only_when_latest_turn_done(
    isolated_frago_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """被顶替旧 agy 会话仅在最新回合已完结且非忙态时经本体服务收口；仍在工具调用中绝不误杀。"""
    from frago.session import agy_store
    from frago.session import service as session_service_mod
    from frago.session.agy_store import AgyTurn
    from frago.session.service import SessionOntologyService
    from frago.session.store import SessionOntologyStore

    launches_file = isolated_frago_env / "agent-launches.json"
    launches_file.write_text("[]\n", encoding="utf-8")
    store = SessionOntologyStore(
        isolated_frago_env / "session-ontology-store.json",
        legacy_ledger_path=launches_file,
    )
    svc = SessionOntologyService(store=store)
    monkeypatch.setattr(session_service_mod, "get_default_session_service", lambda: svc)

    terminate_calls: list[dict[str, Any]] = []
    orig_terminate = svc.terminate_agent_session

    def _spy_terminate(*, session_id: str, terminal_status: str = "completed", summary: str | None = None):
        terminate_calls.append(
            {"session_id": session_id, "terminal_status": terminal_status, "summary": summary}
        )
        return orig_terminate(session_id=session_id, terminal_status=terminal_status, summary=summary)

    monkeypatch.setattr(svc, "terminate_agent_session", _spy_terminate)

    sid_busy = "agy-busy-1111"
    sid_done = "agy-done-2222"
    svc.ensure_managed_session(sid_busy, agent_kernel_id="agy", origin="worker", initial_state="running")
    svc.ensure_managed_session(sid_done, agent_kernel_id="agy", origin="worker", initial_state="running")

    launches_before = launches_file.read_text(encoding="utf-8")

    monkeypatch.setattr(workbench_queue, "is_session_busy", lambda _sid: False)

    def _fake_latest_turn(sid: str) -> AgyTurn | None:
        if sid == sid_busy:
            return AgyTurn(
                turn_id="1",
                done=False,
                text="",
                error=None,
            )
        if sid == sid_done:
            return AgyTurn(
                turn_id="2",
                done=True,
                text="finished",
                error=None,
            )
        return None

    monkeypatch.setattr(agy_store, "latest_turn", _fake_latest_turn)

    job_busy = async_dispatch.AsyncDispatchJob(
        job_id="disp-agy-busy",
        kind="worker",
        mode="new",
        caller_session_id="c-1",
        caller_employee_id=None,
        caller_cwd="/tmp",
        target_session_id=sid_busy,
        target_name=sid_busy,
        employee_id=None,
        agent="agy",
        cwd="/tmp",
        prompt="p",
        task_summary="p",
        status="running",
        delivery_state="queued",
    )
    job_done = async_dispatch.AsyncDispatchJob(
        job_id="disp-agy-done",
        kind="worker",
        mode="new",
        caller_session_id="c-1",
        caller_employee_id=None,
        caller_cwd="/tmp",
        target_session_id=sid_done,
        target_name=sid_done,
        employee_id=None,
        agent="agy",
        cwd="/tmp",
        prompt="p",
        task_summary="p",
        status="running",
        delivery_state="queued",
    )
    async_dispatch.save_dispatch_job(job_busy)
    async_dispatch.save_dispatch_job(job_done)

    # 1) 仍在活跃工具调用中：不收口本体（仍为 running）
    async_dispatch._mark_job_superseded(job_busy, superseded_by="disp-new-busy")
    rec_busy = svc.get_session(sid_busy)
    assert rec_busy is not None and rec_busy.lifecycle_state == "running"
    assert terminate_calls == []

    # 2) 最新回合已完结且非忙态：经 SessionOntologyService.terminate_agent_session 收口为 completed
    async_dispatch._mark_job_superseded(job_done, superseded_by="disp-new-done")
    rec_done = svc.get_session(sid_done)
    assert rec_done is not None and rec_done.lifecycle_state == "completed"
    assert [c["session_id"] for c in terminate_calls] == [sid_done]
    assert terminate_calls[0]["terminal_status"] == "completed"
    # 严禁篡改或追加写入 agent-launches.json（无关系会话不得落入老账本）
    assert launches_file.read_text(encoding="utf-8") == launches_before


def test_v1_dispatch_and_relation_closeout_fidelity(
    isolated_frago_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """V1: worker/employee 单轮完成后写侧立即收口至 completed/error/awaiting_input，且 upsert_relation 不刷回 running。"""
    from frago.session import service as session_service_mod
    from frago.session.service import SessionOntologyService
    from frago.session.store import SessionOntologyRecord, SessionOntologyStore

    store = SessionOntologyStore(
        isolated_frago_env / "session-ontology-store.json",
        legacy_ledger_path=isolated_frago_env / "agent-launches.json",
    )
    svc = SessionOntologyService(store=store)
    monkeypatch.setattr(session_service_mod, "get_default_session_service", lambda: svc)

    # 避免真实投递回调到父会话，同时断言「回调排队投递前」Worker 本体已即时收口
    state_at_callback: list[str] = []
    monkeypatch.setattr(async_dispatch, "wait_for_pending_child_dispatches", lambda *_a, **_kw: "")

    def _spy_deliver(caller_sid: str, _prompt: str, **_kw) -> bool:
        # 此时尚未完成回调送达，Worker 自身必须已收口
        _ = caller_sid
        state_at_callback.append("called")
        return True

    monkeypatch.setattr(async_dispatch, "deliver_callback_to_session", _spy_deliver)

    outcomes = [
        ("worker", "core_v1_ok", (0, "done", ""), "completed", None),
        ("worker", "core_v1_err", (1, "", "boom"), "error", None),
        ("worker", "core_v1_need", (2, "need auth", "needs_input"), "awaiting_input", "needs_input"),
        ("employee", "emp_v1_ok", (0, "emp done", ""), "completed", None),
    ]
    for idx, (kind, sid, result_tuple, expected_state, expected_reason) in enumerate(outcomes, start=1):
        rec = svc.start_turn(sid, agent_kernel_id="coreagent", origin="worker")
        job = async_dispatch.AsyncDispatchJob(
            job_id=f"disp-v1-{idx}",
            kind=kind,
            mode="new",
            caller_session_id="caller-v1",
            caller_employee_id=None,
            caller_cwd="/tmp",
            target_session_id=sid,
            target_name=sid,
            employee_id="dev-bot" if kind == "employee" else None,
            agent="coreagent",
            cwd="/tmp",
            prompt="do work",
            task_summary="do work",
            status="running",
            turn_seq=rec.turn_seq,
        )
        p = async_dispatch.save_dispatch_job(job)

        def _fake_exec(j: async_dispatch.AsyncDispatchJob, *, _rt=result_tuple):
            rc, out, err = _rt
            turn_st = "needs_input" if rc == 2 else ("error" if rc != 0 else "ok")
            async_dispatch._closeout_dispatch_target(
                j, turn_status=turn_st, answer_text=out, error_text=err
            )
            return rc, out, err

        def _spy_deliver_for_sid(_caller: str, _prompt: str, *, _sid=sid, _exp=expected_state, **_kw) -> bool:
            pre_cb = svc.get_session(_sid)
            assert pre_cb is not None and pre_cb.lifecycle_state == _exp
            state_at_callback.append(_sid)
            return True

        monkeypatch.setattr(async_dispatch, "deliver_callback_to_session", _spy_deliver_for_sid)
        monkeypatch.setattr(async_dispatch, "_execute_worker_job", _fake_exec)
        monkeypatch.setattr(async_dispatch, "_execute_employee_job", _fake_exec)
        async_dispatch.execute_dispatch_job(p)

        got = svc.get_session(sid)
        assert got is not None
        assert got.lifecycle_state == expected_state
        assert got.waiting_reason == expected_reason

        # 迟到的关系记账不得把已收口状态刷回 running
        store.upsert_relation(
            SessionOntologyRecord(
                session_id=sid,
                agent_kernel="coreagent",
                parent_session_id="caller-v1",
                relation_kind="dispatch",
                is_worker=True,
                origin="worker",
                lifecycle_state="running",
            )
        )
        after_rel = svc.get_session(sid)
        assert after_rel is not None
        assert after_rel.lifecycle_state == expected_state
        assert after_rel.parent_session_id == "caller-v1"


def test_v3_worker_resume_reopens_and_drops_stale_turn_seq(
    isolated_frago_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """V3: completed/error Worker 经 start_turn 合法续跑并清空旧 error，过期 turn_seq 迟到收尾被丢弃。"""
    from frago.session import service as session_service_mod
    from frago.session.service import SessionOntologyService
    from frago.session.store import SessionOntologyStore

    store = SessionOntologyStore(
        isolated_frago_env / "session-ontology-store.json",
        legacy_ledger_path=isolated_frago_env / "agent-launches.json",
    )
    svc = SessionOntologyService(store=store)
    monkeypatch.setattr(session_service_mod, "get_default_session_service", lambda: svc)

    sid = "core_v3_resume"
    r1 = svc.start_turn(sid, agent_kernel_id="coreagent", origin="worker")
    assert r1.turn_seq == 1
    svc.complete_turn_if_current(sid, turn_seq=1, target_state="error", summary="old_failure")
    err_rec = svc.get_session(sid)
    assert err_rec is not None and err_rec.lifecycle_state == "error"

    # 续跑开启第 2 轮：合法回到 running，turn_seq=2，旧 error 摘要清空
    seq2 = async_dispatch._next_turn_seq_for_target(sid, agent_kernel="coreagent", origin="worker")
    assert seq2 == 2
    r2 = svc.get_session(sid)
    assert r2 is not None
    assert r2.lifecycle_state == "running"
    assert r2.turn_seq == 2
    assert r2.summary == ""

    # 模拟第 1 轮迟到收尾携带 turn_seq=1：必须被单调栅栏丢弃，不踩踏第 2 轮
    stale_job = async_dispatch.AsyncDispatchJob(
        job_id="disp-v3-stale",
        kind="worker",
        mode="new",
        caller_session_id="caller-v3",
        caller_employee_id=None,
        caller_cwd="/tmp",
        target_session_id=sid,
        target_name=sid,
        employee_id=None,
        agent="coreagent",
        cwd="/tmp",
        prompt="t1",
        task_summary="t1",
        status="running",
        turn_seq=1,
    )
    async_dispatch._closeout_dispatch_target(stale_job, turn_status="ok", answer_text="late t1")
    still_running = svc.get_session(sid)
    assert still_running is not None
    assert still_running.lifecycle_state == "running"
    assert still_running.turn_seq == 2

    # 第 2 轮正常收尾后回落为 completed
    cur_job = async_dispatch.AsyncDispatchJob(
        job_id="disp-v3-cur",
        kind="worker",
        mode="resume",
        caller_session_id="caller-v3",
        caller_employee_id=None,
        caller_cwd="/tmp",
        target_session_id=sid,
        target_name=sid,
        employee_id=None,
        agent="coreagent",
        cwd="/tmp",
        prompt="t2",
        task_summary="t2",
        status="running",
        turn_seq=2,
    )
    async_dispatch._closeout_dispatch_target(cur_job, turn_status="ok", answer_text="ok t2")
    done_rec = svc.get_session(sid)
    assert done_rec is not None
    assert done_rec.lifecycle_state == "completed"
    assert done_rec.turn_seq == 2


def test_five_kernels_error_timeout_and_needs_input_never_marked_completed_or_delivered_success(
    isolated_frago_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PM-RELEASE-20261125-DISPATCH-SPLIT-1A: 5 内核 error/timeout/needs_input 严格分离，绝不误记 completed。"""
    from types import SimpleNamespace

    from frago.session import service as session_service_mod
    from frago.session.service import SessionOntologyService
    from frago.session.store import SessionOntologyStore

    store = SessionOntologyStore(
        isolated_frago_env / "session-ontology-store.json",
        legacy_ledger_path=isolated_frago_env / "agent-launches.json",
    )
    svc = SessionOntologyService(store=store)
    monkeypatch.setattr(session_service_mod, "get_default_session_service", lambda: svc)
    monkeypatch.setattr(async_dispatch, "wait_for_pending_child_dispatches", lambda *_a, **_kw: "")
    monkeypatch.setattr(async_dispatch, "deliver_callback_to_session", lambda *_a, **_kw: True)

    def _make_job(idx: int, kind: str, kernel: str) -> async_dispatch.AsyncDispatchJob:
        sid = f"{kernel}-sid-{idx}"
        rec = svc.start_turn(sid, agent_kernel_id=kernel, origin="worker")
        return async_dispatch.AsyncDispatchJob(
            job_id=f"disp-split-{idx}",
            kind=kind,
            mode="new",
            caller_session_id="caller-split",
            caller_employee_id=None,
            caller_cwd="/tmp",
            target_session_id=sid,
            target_name=sid,
            employee_id="emp-1" if kind == "employee" else None,
            agent=kernel,
            cwd="/tmp",
            prompt="do work",
            task_summary="do work",
            status="running",
            turn_seq=rec.turn_seq,
        )

    # A) 5 个内核在 _execute_worker_job 中的非 ok 状态映射（经 _run_worker_turn_sync）
    for idx, (kernel, turn_status, expected_rc, expected_ont_state) in enumerate(
        [
            ("claude", "error", 1, "error"),
            ("codex", "timeout", 1, "error"),
            ("opencode", "needs_input", 2, "awaiting_input"),
            ("agy", "error", 1, "error"),
            ("coreagent", "needs_input", 2, "awaiting_input"),
        ],
        start=1,
    ):
        job = _make_job(idx, "worker", kernel)

        def _fake_worker_turn(_prompt, *, _st=turn_status, _sid=job.target_session_id, **_kw):
            return _sid, _st, f"{_st}-msg"

        monkeypatch.setattr(agent_cli, "_run_worker_turn_sync", _fake_worker_turn)
        rc, _out, err = async_dispatch._execute_worker_job(job)

        assert rc == expected_rc, f"{kernel} {turn_status} rc mismatch"
        assert turn_status in err
        rec = svc.get_session(job.target_session_id)
        assert rec is not None and rec.lifecycle_state == expected_ont_state

    # B) drive_send 与 employee 同样拒绝把 needs_input 归为 rc=0
    import frago.cli.drive_command as drive_cli

    drive_job = _make_job(90, "drive_send", "codex")
    monkeypatch.setattr(
        drive_cli,
        "_resolve_or_die",
        lambda _n: SimpleNamespace(agent_type="codex", session_id=drive_job.target_session_id),
    )
    monkeypatch.setattr(drive_cli, "make_runner", lambda: lambda _argv: "")
    monkeypatch.setattr(drive_cli, "_refresh_tmux_name", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        drive_cli,
        "_bind_session",
        lambda _e, _d, _r: SimpleNamespace(
            capture_pane=lambda: "› ",
            send=lambda *_a, **_kw: SimpleNamespace(status="needs_input", text="请确认"),
        ),
    )
    monkeypatch.setattr(
        "frago.agent_driver.driver.load_driver",
        lambda _k: SimpleNamespace(ready_signal=SimpleNamespace(matches=lambda _p: True)),
    )
    rc_d, _out_d, err_d = async_dispatch._execute_drive_send_job(drive_job)
    assert rc_d == 2 and "needs_input" in err_d

    emp_job = _make_job(91, "employee", "claude")
    monkeypatch.setattr(
        emp_cli,
        "_run_agent_turn_for_employee",
        lambda *_a, **_kw: (emp_job.target_session_id, "needs_input", "请确认授权"),
    )
    rc_e, _out_e, err_e = async_dispatch._execute_employee_job(emp_job)
    assert rc_e == 2 and "needs_input" in err_e

    # C) execute_dispatch_job 在 rc=1 (error/timeout) 与 rc=2 (needs_input) 时，job.status 必为 failed 且回调为 failed
    for idx, rc_val in enumerate((1, 2), start=100):
        j = _make_job(idx, "worker", "claude")
        p = async_dispatch.save_dispatch_job(j)
        monkeypatch.setattr(
            async_dispatch,
            "_execute_worker_job",
            lambda _j, _r=rc_val: (_r, "detail", "needs_input" if _r == 2 else "error"),
        )
        final_job = async_dispatch.execute_dispatch_job(p)
        assert final_job.status == "failed"
        assert final_job.delivery_state == "delivered"
        assert final_job.exit_code == rc_val
        cb_xml = async_dispatch.format_callback_prompt(final_job)
        assert 'status="failed"' in cb_xml
        assert 'status="completed"' not in cb_xml

    # D) 仅当 rc=0 且 status!="failed" 时才写成 completed
    ok_job = _make_job(200, "worker", "claude")
    p_ok = async_dispatch.save_dispatch_job(ok_job)
    monkeypatch.setattr(async_dispatch, "_execute_worker_job", lambda _j: (0, "all good", ""))
    done_job = async_dispatch.execute_dispatch_job(p_ok)
    assert done_job.status == "completed"
    assert done_job.delivery_state == "delivered"
    assert 'status="completed"' in async_dispatch.format_callback_prompt(done_job)


def test_wave_b1_concurrent_dispatches_and_turn_seq_bump_do_not_falsely_supersede(
    isolated_frago_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Wave B1 子问题 A：同目标会话并行派发与全局 turn_seq 正常推进，绝不得误标 superseded。"""
    from frago.session import service as session_service_mod
    from frago.session.service import SessionOntologyService
    from frago.session.store import SessionOntologyStore

    store = SessionOntologyStore(
        isolated_frago_env / "session-ontology-store.json",
        legacy_ledger_path=isolated_frago_env / "agent-launches.json",
    )
    svc = SessionOntologyService(store=store)
    monkeypatch.setattr(session_service_mod, "get_default_session_service", lambda: svc)

    spawned: list[Path] = []
    monkeypatch.setattr(
        async_dispatch,
        "_spawn_detached_watcher",
        lambda job_path, **_kw: spawned.append(job_path),
    )

    target_sid = "peer-emp-concurrent-01"
    job_a = async_dispatch.dispatch_employee_turn_async(
        mode="ask",
        caller_session_id="caller-main",
        caller_cwd=str(isolated_frago_env),
        employee_id="lenovo",
        target_session_id=target_sid,
        agent="coreagent",
        cwd=str(isolated_frago_env),
        prompt="任务 A",
        task_summary="任务 A",
        resume=None,
        model=None,
    )
    job_b = async_dispatch.dispatch_employee_turn_async(
        mode="ask",
        caller_session_id="caller-main",
        caller_cwd=str(isolated_frago_env),
        employee_id="lenovo",
        target_session_id=target_sid,
        agent="coreagent",
        cwd=str(isolated_frago_env),
        prompt="任务 B",
        task_summary="任务 B",
        resume=None,
        model=None,
    )

    # 并行派发彼此共存，均未被误标 superseded
    assert len(spawned) == 2
    disk_a = async_dispatch.load_dispatch_job(job_a.job_id)
    disk_b = async_dispatch.load_dispatch_job(job_b.job_id)
    assert disk_a is not None and disk_a.status == "running"
    assert disk_b is not None and disk_b.status == "running"
    assert job_b.turn_seq > job_a.turn_seq

    # 目标会话正常推进多轮 turn_seq（模拟常规对话或其他派发），仍不得触发 superseded
    svc.start_turn(target_sid, agent_kernel_id="coreagent", origin="worker")
    svc.start_turn(target_sid, agent_kernel_id="coreagent", origin="worker")
    sup_a, reason_a = async_dispatch.is_job_superseded(disk_a)
    sup_b, reason_b = async_dispatch.is_job_superseded(disk_b)
    assert (sup_a, reason_a) == (False, None)
    assert (sup_b, reason_b) == (False, None)

    # 两条任务依次执行完结并成功回投，绝不丢结论
    delivered_ids: list[str] = []
    monkeypatch.setattr(async_dispatch, "wait_for_pending_child_dispatches", lambda *_a, **_kw: "")
    monkeypatch.setattr(
        async_dispatch,
        "_execute_employee_job",
        lambda j: (0, f"output for {j.job_id}", ""),
    )
    monkeypatch.setattr(
        async_dispatch,
        "deliver_callback_to_session",
        lambda _sid, _prompt, **kw: delivered_ids.append(str(kw.get("job_id"))) or True,
    )

    res_a = async_dispatch.execute_dispatch_job(spawned[0])
    res_b = async_dispatch.execute_dispatch_job(spawned[1])
    assert res_a is not None and res_a.status == "completed" and res_a.delivery_state == "delivered"
    assert res_b is not None and res_b.status == "completed" and res_b.delivery_state == "delivered"
    assert delivered_ids == [job_a.job_id, job_b.job_id]


def test_wave_b1_explicit_supersede_key_replace_active_and_resume_supersede(
    isolated_frago_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Wave B1 子问题 A：仅显式同 supersede_key、replace_active=True 或 worker mode=resume 才会顶替同目标活跃单。"""
    from frago.session import service as session_service_mod
    from frago.session.service import SessionOntologyService
    from frago.session.store import SessionOntologyStore

    store = SessionOntologyStore(
        isolated_frago_env / "session-ontology-store.json",
        legacy_ledger_path=isolated_frago_env / "agent-launches.json",
    )
    svc = SessionOntologyService(store=store)
    monkeypatch.setattr(session_service_mod, "get_default_session_service", lambda: svc)
    monkeypatch.setattr(async_dispatch, "_spawn_detached_watcher", lambda *_a, **_kw: None)

    target_sid = "worker-explicit-key-01"
    j_unkeyed = async_dispatch.dispatch_worker_turn_async(
        mode="new",
        caller_session_id="caller-1",
        caller_cwd=str(isolated_frago_env),
        target_session_id=target_sid,
        agent="claude",
        cwd=str(isolated_frago_env),
        prompt="unkeyed",
        task_summary="unkeyed",
    )
    j_key_a1 = async_dispatch.dispatch_worker_turn_async(
        mode="new",
        caller_session_id="caller-1",
        caller_cwd=str(isolated_frago_env),
        target_session_id=target_sid,
        agent="claude",
        cwd=str(isolated_frago_env),
        prompt="key-a-1",
        task_summary="key-a-1",
        supersede_key="sync-report",
    )
    j_key_b = async_dispatch.dispatch_worker_turn_async(
        mode="new",
        caller_session_id="caller-1",
        caller_cwd=str(isolated_frago_env),
        target_session_id=target_sid,
        agent="claude",
        cwd=str(isolated_frago_env),
        prompt="key-b",
        task_summary="key-b",
        supersede_key="other-key",
    )
    # 同 supersede_key="sync-report" 的新派发只顶替 j_key_a1，不波及无 key 与不同 key 任务
    j_key_a2 = async_dispatch.dispatch_worker_turn_async(
        mode="new",
        caller_session_id="caller-1",
        caller_cwd=str(isolated_frago_env),
        target_session_id=target_sid,
        agent="claude",
        cwd=str(isolated_frago_env),
        prompt="key-a-2",
        task_summary="key-a-2",
        supersede_key="sync-report",
    )

    assert async_dispatch.load_dispatch_job(j_key_a1.job_id).status == "superseded"  # type: ignore[union-attr]
    assert async_dispatch.load_dispatch_job(j_key_a1.job_id).superseded_by == j_key_a2.job_id  # type: ignore[union-attr]
    assert async_dispatch.load_dispatch_job(j_unkeyed.job_id).status == "running"  # type: ignore[union-attr]
    assert async_dispatch.load_dispatch_job(j_key_b.job_id).status == "running"  # type: ignore[union-attr]
    assert async_dispatch.load_dispatch_job(j_key_a2.job_id).status == "running"  # type: ignore[union-attr]

    # 显式 mode="resume" 续跑同一目标会话，顶替该目标下其余活跃任务
    j_resume = async_dispatch.dispatch_worker_turn_async(
        mode="resume",
        caller_session_id="caller-1",
        caller_cwd=str(isolated_frago_env),
        target_session_id=target_sid,
        agent="claude",
        cwd=str(isolated_frago_env),
        prompt="resume-now",
        task_summary="resume-now",
        resume=target_sid,
    )
    assert async_dispatch.load_dispatch_job(j_unkeyed.job_id).status == "superseded"  # type: ignore[union-attr]
    assert async_dispatch.load_dispatch_job(j_key_b.job_id).status == "superseded"  # type: ignore[union-attr]
    assert async_dispatch.load_dispatch_job(j_key_a2.job_id).status == "superseded"  # type: ignore[union-attr]
    assert async_dispatch.load_dispatch_job(j_resume.job_id).status == "running"  # type: ignore[union-attr]

    # 显式 replace_active=True 也会顶替当前活跃任务
    j_replace = async_dispatch.dispatch_employee_turn_async(
        mode="invoke",
        caller_session_id="caller-1",
        caller_cwd=str(isolated_frago_env),
        employee_id="lenovo",
        target_session_id=target_sid,
        agent="claude",
        cwd=str(isolated_frago_env),
        prompt="replace-all",
        task_summary="replace-all",
        resume=None,
        model=None,
        replace_active=True,
    )
    assert async_dispatch.load_dispatch_job(j_resume.job_id).status == "superseded"  # type: ignore[union-attr]
    assert async_dispatch.load_dispatch_job(j_replace.job_id).status == "running"  # type: ignore[union-attr]


def test_wave_b1_abort_epoch_stop_supersedes_inflight_and_post_output_protection_holds(
    isolated_frago_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Wave B1 子问题 A：人类显式 stop / cancelled 推进 abort_epoch 才废止执行中单据；
    一旦 execution_completed_at 已落盘，迟到的 abort_epoch 或 supersede 绝不得吞掉已产出结论。
    """
    from frago.session import service as session_service_mod
    from frago.session.service import SessionOntologyService
    from frago.session.store import SessionOntologyStore

    store = SessionOntologyStore(
        isolated_frago_env / "session-ontology-store.json",
        legacy_ledger_path=isolated_frago_env / "agent-launches.json",
    )
    svc = SessionOntologyService(store=store)
    monkeypatch.setattr(session_service_mod, "get_default_session_service", lambda: svc)

    sid = "sess-abort-guard-01"
    svc.start_turn(sid, agent_kernel_id="coreagent", origin="worker")

    inflight = async_dispatch.AsyncDispatchJob(
        job_id="disp-inflight-abort",
        kind="worker",
        mode="new",
        caller_session_id="caller-1",
        caller_employee_id=None,
        caller_cwd=str(isolated_frago_env),
        target_session_id=sid,
        target_name=sid,
        employee_id=None,
        agent="coreagent",
        cwd=str(isolated_frago_env),
        prompt="still running",
        task_summary="still running",
        status="running",
        turn_seq=1,
        abort_epoch=0,
    )
    finished_output = async_dispatch.AsyncDispatchJob(
        job_id="disp-finished-protected",
        kind="worker",
        mode="new",
        caller_session_id="caller-1",
        caller_employee_id=None,
        caller_cwd=str(isolated_frago_env),
        target_session_id=sid,
        target_name=sid,
        employee_id=None,
        agent="coreagent",
        cwd=str(isolated_frago_env),
        prompt="already produced output",
        task_summary="already produced output",
        status="running",
        turn_seq=1,
        abort_epoch=0,
        output="precious final conclusion",
        execution_completed_at=async_dispatch._utc_now(),
    )
    async_dispatch.save_dispatch_job(inflight)
    async_dispatch.save_dispatch_job(finished_output)

    # 1) 生命周期切至 cancelled 自动推进 abort_epoch
    svc.transition_state(sid, "cancelled", reason="user clicked stop")
    rec_after_cancel = svc.get_session(sid)
    assert rec_after_cancel is not None and rec_after_cancel.abort_epoch == 1

    # 执行中的单据被合法判定为 superseded（含 abort_epoch 原因）
    sup_in, reason_in = async_dispatch.is_job_superseded(inflight)
    assert sup_in is True
    assert reason_in is not None and "abort_epoch" in reason_in

    # 2) 已产出结论（execution_completed_at 非空）的单据受保护，绝不因迟到的 abort_epoch 被吞
    sup_fin, reason_fin = async_dispatch.is_job_superseded(finished_output)
    assert (sup_fin, reason_fin) == (False, None)

    # 3) 即使显式调用 supersede_active_jobs_for_target，也会跳过已有 execution_completed_at 的单据
    sup_ids = async_dispatch.supersede_active_jobs_for_target(
        sid,
        new_job_id="disp-brand-new",
        caller_session_id="caller-1",
    )
    assert "disp-inflight-abort" in sup_ids
    assert "disp-finished-protected" not in sup_ids
    still_protected = async_dispatch.load_dispatch_job("disp-finished-protected")
    assert still_protected is not None and still_protected.status == "running"

    # 4) abort_epoch 在 store.save 中保持单调不倒退
    svc.bump_abort_epoch(sid)
    rec_bumped = svc.get_session(sid)
    assert rec_bumped is not None and rec_bumped.abort_epoch == 2
    rec_bumped.abort_epoch = 0
    store.save(rec_bumped)
    assert store.get(sid).abort_epoch == 2  # type: ignore[union-attr]


# ── UT-01 / UT-02 / UT-04 / UT-05 / UT-06：agy 启动空退治理闭环 ────────
def _setup_isolated_ontology(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from frago.session import service as session_service_mod
    from frago.session.service import SessionOntologyService
    from frago.session.store import SessionOntologyStore

    store = SessionOntologyStore(
        tmp_path / "sessions" / "session-ontology-store.json",
        legacy_ledger_path=tmp_path / "agent-launches.json",
    )
    svc = SessionOntologyService(store=store)
    monkeypatch.setattr(session_service_mod, "get_default_session_service", lambda: svc)
    return svc


def test_ut01_agy_normal_dispatch_claims_native_id_without_tmux_shell(
    isolated_frago_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """UT-01：agy 正常启动、认领原生 ID 并完成问答，active_session_ids 仅含原生 ID 且无 tmux://agy 目录。"""
    from frago.agent_driver.tmux_session import TurnResult
    from frago.agent_driver.transcript import persist_turn_result
    from frago.session import agy_store

    monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(isolated_frago_env / "agy_app"))
    svc = _setup_isolated_ontology(isolated_frago_env, monkeypatch)
    emp_svc = EmployeeOntologyService()
    emp_svc.hire("frago-developer", title="Frago 研发", agent_kernel="agy")

    pre_handle = "11111111-1111-4111-8111-111111111111"
    native_cid = "be7b91b2-bdf5-48c4-8681-262de3d3812c"
    svc.start_turn(pre_handle, agent_kernel_id="agy", origin="schedule")
    emp_svc.register_session("frago-developer", pre_handle)

    job = async_dispatch.AsyncDispatchJob(
        job_id="disp-ut01-normal",
        kind="employee",
        mode="invoke",
        caller_session_id="caller-ut01",
        caller_employee_id="personal-assistant",
        caller_cwd=str(isolated_frago_env),
        target_session_id=pre_handle,
        target_name="frago-developer",
        employee_id="frago-developer",
        agent="agy",
        cwd=str(isolated_frago_env),
        prompt="检查状态",
        task_summary="检查状态",
        status="running",
        turn_seq=1,
    )
    job_path = async_dispatch.save_dispatch_job(job)

    def fake_turn(
        agent_kernel: str,
        prompt: str,
        *,
        cwd: str,
        timeout_s: float = 0.0,
        session_id: str | None = None,
        employee_id: str | None = None,
    ) -> tuple[str, str, str]:
        assert agent_kernel == "agy"
        agy_store.put_binding(pre_handle, native_cid, cwd)
        # 同时验证统一落盘出口不会写出 sessions/agy 合成目录
        persist_turn_result(
            session_id=native_cid,
            agent_type="agy",
            project_path=cwd,
            user_prompt=prompt,
            result=TurnResult(text="已完成全部检查。", raw_delta="", status="ok", duration_ms=50),
            native_session_id=True,
            source="schedule-employee",
        )
        return native_cid, "ok", "已完成全部检查。"

    monkeypatch.setattr(emp_cli, "_run_agent_turn_for_employee", fake_turn)
    callbacks: list[tuple[str, str]] = []
    monkeypatch.setattr(
        async_dispatch,
        "_callback_sender_override",
        lambda sid, body, _cwd: (callbacks.append((sid, body)) or True),
    )

    finished = async_dispatch.execute_dispatch_job(job_path)
    assert finished is not None
    assert finished.status == "completed"
    assert finished.exit_code == 0
    assert finished.target_session_id == native_cid
    assert not (isolated_frago_env / "sessions" / "agy").exists()

    post = get_post("frago-developer")
    assert post is not None
    assert pre_handle not in post.active_session_ids
    # 终态 completed 自动从 active_session_ids 摘除（消除假绿点），历史归属完整保留于本体真源
    assert native_cid not in post.active_session_ids
    onto_native = svc.get_session(native_cid)
    assert onto_native is not None
    assert onto_native.employee_id == "frago-developer"
    assert onto_native.lifecycle_state == "completed"
    assert len(callbacks) == 1 and 'status="completed"' in callbacks[0][1]


def test_ut02_agy_real_needs_input_converges_without_retry(
    isolated_frago_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """UT-02：真实 needs_input（如信任目录/鉴权提示）收口为 awaiting_input(waiting_reason='needs_input') 且不触发重试。"""
    monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(isolated_frago_env / "agy_app"))
    svc = _setup_isolated_ontology(isolated_frago_env, monkeypatch)
    emp_svc = EmployeeOntologyService()
    emp_svc.hire("frago-developer", title="Frago 研发", agent_kernel="agy")

    sid = "22222222-2222-4222-8222-222222222222"
    svc.start_turn(sid, agent_kernel_id="agy", origin="schedule")
    job = async_dispatch.AsyncDispatchJob(
        job_id="disp-ut02-needs-input",
        kind="employee",
        mode="invoke",
        caller_session_id="caller-ut02",
        caller_employee_id="personal-assistant",
        caller_cwd=str(isolated_frago_env),
        target_session_id=sid,
        target_name="frago-developer",
        employee_id="frago-developer",
        agent="agy",
        cwd=str(isolated_frago_env),
        prompt="执行",
        task_summary="执行",
        status="running",
        turn_seq=1,
    )
    job_path = async_dispatch.save_dispatch_job(job)

    calls = 0

    def fake_needs_input(*_a, **_kw):
        nonlocal calls
        calls += 1
        return sid, "needs_input", "Do you trust the contents of this project?"

    monkeypatch.setattr(emp_cli, "_run_agent_turn_for_employee", fake_needs_input)
    monkeypatch.setattr(async_dispatch, "_callback_sender_override", lambda *_a: True)

    finished = async_dispatch.execute_dispatch_job(job_path)
    assert calls == 1  # 严禁触发重试
    assert finished is not None
    assert finished.exit_code == 2
    assert finished.status == "failed"
    rec = svc.get_session(sid)
    assert rec is not None
    assert rec.lifecycle_state == "awaiting_input"
    assert rec.waiting_reason == "needs_input"


def test_ut04_agy_startup_empty_exit_retries_once_then_succeeds(
    isolated_frago_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """UT-04：agy 启动期空退（非 needs_input、零助手文本）触发恰好 1 次受控重试；第 2 次成功则正常完成。"""
    monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(isolated_frago_env / "agy_app"))
    svc = _setup_isolated_ontology(isolated_frago_env, monkeypatch)
    emp_svc = EmployeeOntologyService()
    emp_svc.hire("frago-developer", title="Frago 研发", agent_kernel="agy")

    # A) Employee dispatch 单次重试成功
    pre_handle = "33333333-3333-4333-8333-333333333333"
    svc.start_turn(pre_handle, agent_kernel_id="agy", origin="schedule")
    emp_job = async_dispatch.AsyncDispatchJob(
        job_id="disp-ut04-emp-retry",
        kind="employee",
        mode="invoke",
        caller_session_id="caller-ut04",
        caller_employee_id="personal-assistant",
        caller_cwd=str(isolated_frago_env),
        target_session_id=pre_handle,
        target_name="frago-developer",
        employee_id="frago-developer",
        agent="agy",
        cwd=str(isolated_frago_env),
        prompt="梳理进度",
        task_summary="梳理进度",
        status="running",
        turn_seq=1,
    )
    emp_job_path = async_dispatch.save_dispatch_job(emp_job)

    attempt_sids: list[str] = []

    def fake_emp_retry(*_a, session_id: str | None = None, **_kw):
        attempt_sids.append(str(session_id))
        if len(attempt_sids) == 1:
            return str(session_id), "error", "agy 未产出任何有效文本回复（可能启动异常、未认领会话或空答退回就绪屏）。"
        return "44444444-4444-4444-8444-444444444444", "ok", "重试后成功产出答复。"

    monkeypatch.setattr(emp_cli, "_run_agent_turn_for_employee", fake_emp_retry)
    monkeypatch.setattr(async_dispatch, "_callback_sender_override", lambda *_a: True)

    finished_emp = async_dispatch.execute_dispatch_job(emp_job_path)
    assert len(attempt_sids) == 2
    assert attempt_sids[0] == pre_handle
    assert attempt_sids[1] != pre_handle  # invoke 重试分配新临时句柄避免脏绑定串联
    assert finished_emp is not None
    assert finished_emp.status == "completed"
    assert finished_emp.exit_code == 0
    assert "重试后成功产出答复" in finished_emp.output

    # B) Worker dispatch 启动空退异常亦恰好重试 1 次后成功
    w_sid = "55555555-5555-4555-8555-555555555555"
    svc.start_turn(w_sid, agent_kernel_id="agy", origin="worker")
    w_job = async_dispatch.AsyncDispatchJob(
        job_id="disp-ut04-worker-retry",
        kind="worker",
        mode="new",
        caller_session_id="caller-ut04-w",
        caller_employee_id="frago-developer",
        caller_cwd=str(isolated_frago_env),
        target_session_id=w_sid,
        target_name=w_sid,
        employee_id=None,
        agent="agy",
        cwd=str(isolated_frago_env),
        prompt="执行检查",
        task_summary="执行检查",
        status="running",
        turn_seq=1,
    )
    w_calls = 0

    def fake_worker_retry(_prompt: str, **_kw):
        nonlocal w_calls
        w_calls += 1
        if w_calls == 1:
            raise RuntimeError("startup exited silently")
        return w_sid, "ok", "worker retry ok"

    monkeypatch.setattr(agent_cli, "_run_worker_turn_sync", fake_worker_retry)
    rc_w, out_w, err_w = async_dispatch._execute_worker_job(w_job)
    assert w_calls == 2
    assert rc_w == 0 and out_w == "worker retry ok" and err_w == ""


def test_ut05_ut06_agy_startup_empty_exit_exhausts_retry_retracts_handle_and_errors(
    isolated_frago_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """UT-05 / UT-06：受控重试 1 次后仍为空回时终止为 error，返回清晰中文失败回执（无 needs_input 误报），
    且未认领原生编号的临时占位句柄必须从员工 active_session_ids 撤回、本体状态收敛为 error。
    """
    monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(isolated_frago_env / "agy_app"))
    svc = _setup_isolated_ontology(isolated_frago_env, monkeypatch)
    emp_svc = EmployeeOntologyService()
    emp_svc.hire("frago-developer", title="Frago 研发", agent_kernel="agy")

    pre_handle = "66666666-6666-4666-8666-666666666666"
    svc.start_turn(pre_handle, agent_kernel_id="agy", origin="schedule")
    emp_svc.register_session("frago-developer", pre_handle)

    job = async_dispatch.AsyncDispatchJob(
        job_id="disp-ut05-exhausted",
        kind="employee",
        mode="invoke",
        caller_session_id="caller-ut05",
        caller_employee_id="personal-assistant",
        caller_cwd=str(isolated_frago_env),
        target_session_id=pre_handle,
        target_name="frago-developer",
        employee_id="frago-developer",
        agent="agy",
        cwd=str(isolated_frago_env),
        prompt="排查故障",
        task_summary="排查故障",
        status="running",
        turn_seq=1,
    )
    job_path = async_dispatch.save_dispatch_job(job)

    calls = 0

    def fake_always_empty(*_a, session_id: str | None = None, **_kw):
        nonlocal calls
        calls += 1
        return str(session_id), "error", ""

    monkeypatch.setattr(emp_cli, "_run_agent_turn_for_employee", fake_always_empty)
    callbacks: list[tuple[str, str]] = []
    monkeypatch.setattr(
        async_dispatch,
        "_callback_sender_override",
        lambda sid, body, _cwd: (callbacks.append((sid, body)) or True),
    )

    finished = async_dispatch.execute_dispatch_job(job_path)
    assert calls == 2  # 最多重试 1 次（共 2 次调用）
    assert finished is not None
    assert finished.status == "failed"
    assert finished.exit_code == 1
    assert "无声退出" in finished.error
    assert "needs_input" not in finished.error

    # 临时占位句柄已从员工 active_session_ids 撤回，本体状态收敛为 error（绝不留 awaiting_input 空壳）
    post = get_post("frago-developer")
    assert post is not None
    assert pre_handle not in post.active_session_ids
    assert finished.target_session_id not in post.active_session_ids

    rec = svc.get_session(pre_handle)
    assert rec is not None
    assert rec.lifecycle_state == "error"
    assert rec.lifecycle_state != "awaiting_input"
    assert len(callbacks) == 1
    assert 'status="failed"' in callbacks[0][1]
    assert "needs_input" not in callbacks[0][1]


def test_ut06_agy_retry_hard_guards_block_retry_on_abort_and_substantive_error(
    isolated_frago_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """UT-06 / 重试硬约束：显式取消（abort_epoch 递增）与已有实质文本后半途失败均严禁触发自动重试。"""
    monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(isolated_frago_env / "agy_app"))
    svc = _setup_isolated_ontology(isolated_frago_env, monkeypatch)
    emp_svc = EmployeeOntologyService()
    emp_svc.hire("frago-developer", title="Frago 研发", agent_kernel="agy")

    # 1) abort_epoch 递增后 -> 绝不重试
    sid_abort = "77777777-7777-4777-8777-777777777777"
    svc.start_turn(sid_abort, agent_kernel_id="agy", origin="schedule")
    job_abort = async_dispatch.AsyncDispatchJob(
        job_id="disp-ut06-abort",
        kind="employee",
        mode="invoke",
        caller_session_id="caller-ut06",
        caller_employee_id="personal-assistant",
        caller_cwd=str(isolated_frago_env),
        target_session_id=sid_abort,
        target_name="frago-developer",
        employee_id="frago-developer",
        agent="agy",
        cwd=str(isolated_frago_env),
        prompt="取消任务",
        task_summary="取消任务",
        status="running",
        turn_seq=1,
        abort_epoch=0,
    )
    abort_calls = 0

    def fake_abort_midturn(*_a, session_id: str | None = None, **_kw):
        nonlocal abort_calls
        abort_calls += 1
        svc.bump_abort_epoch(sid_abort)
        return str(session_id), "error", ""

    monkeypatch.setattr(emp_cli, "_run_agent_turn_for_employee", fake_abort_midturn)
    rc_a, _out_a, _err_a = async_dispatch._execute_employee_job(job_abort)
    assert abort_calls == 1 and rc_a == 1

    # 2) 已有实质文本/非空错误诊断 -> 绝不重试
    sid_sub = "88888888-8888-4888-8888-888888888888"
    svc.start_turn(sid_sub, agent_kernel_id="agy", origin="schedule")
    job_sub = async_dispatch.AsyncDispatchJob(
        job_id="disp-ut06-substantive",
        kind="employee",
        mode="invoke",
        caller_session_id="caller-ut06",
        caller_employee_id="personal-assistant",
        caller_cwd=str(isolated_frago_env),
        target_session_id=sid_sub,
        target_name="frago-developer",
        employee_id="frago-developer",
        agent="agy",
        cwd=str(isolated_frago_env),
        prompt="半途报错",
        task_summary="半途报错",
        status="running",
        turn_seq=1,
    )
    sub_calls = 0

    def fake_substantive_err(*_a, session_id: str | None = None, **_kw):
        nonlocal sub_calls
        sub_calls += 1
        return str(session_id), "error", "step 12 failed: permission denied on /etc/shadow"

    monkeypatch.setattr(emp_cli, "_run_agent_turn_for_employee", fake_substantive_err)
    rc_s, _out_s, err_s = async_dispatch._execute_employee_job(job_sub)
    assert sub_calls == 1 and rc_s == 1
    assert "permission denied" in err_s










@pytest.mark.parametrize("kind,mode", [
    ("employee", "resume"), ("clone", "clone_resume"), ("worker", "resume"),
])
@pytest.mark.parametrize("scenario", ["startup", "advanced", "interrupted", "unknown_boundary"])
def test_agy_resume_retries_only_if_transcript_did_not_advance(
    isolated_frago_env, monkeypatch, kind, mode, scenario,
):
    """A no-text error is not evidence that a submitted prompt did no work."""
    sid = "22222222-2222-4222-8222-222222222222"
    job = async_dispatch.AsyncDispatchJob(
        job_id="disp-agy-interrupted", kind=kind, mode=mode,
        caller_session_id="caller", caller_employee_id="emp-mgr",
        caller_cwd=str(isolated_frago_env), target_session_id=sid, target_name=sid,
        employee_id=None, agent="agy", cwd=str(isolated_frago_env),
        prompt="non-idempotent task", task_summary="non-idempotent task",
        resume=sid, status="running", turn_seq=2,
    )
    calls = []

    def run(*args, session_id=None, **kwargs):
        calls.append(session_id)
        if len(calls) == 1:
            if scenario == "interrupted":
                return sid, "error", "agy 本轮执行中途退出 (turn=209)：connection lost"
            return sid, "error", "agy 启动期/早期无声退出且未产出任何有效文本回复"
        return sid, "ok", "retried"

    def seq(_sid):
        if scenario == "unknown_boundary":
            return None
        return 13 if scenario == "advanced" and calls else 10

    monkeypatch.setattr(agent_cli, "_run_worker_turn_sync", run)
    monkeypatch.setattr(emp_cli, "_run_agent_turn_for_employee", run)
    monkeypatch.setattr(async_dispatch, "current_next_seq", seq)
    monkeypatch.setattr(async_dispatch, "_has_substantive_turn_reply", lambda *a, **kw: False)
    monkeypatch.setattr(async_dispatch, "_resolve_bound_session_id", lambda *a: (None, None))
    monkeypatch.setattr(async_dispatch, "is_job_superseded", lambda *a: (False, None))
    monkeypatch.setattr(async_dispatch, "_closeout_dispatch_target", lambda *a, **kw: None)
    monkeypatch.setattr(async_dispatch, "_is_unclaimed_agy_placeholder", lambda *a, **kw: False)
    monkeypatch.setattr(session_origin, "record_relation", lambda *a, **kw: None)

    execute = getattr(async_dispatch, f"_execute_{kind}_job")
    rc, out, err = execute(job)
    if scenario != "startup":
        assert calls == [sid]
        assert rc == 1
        assert "未自动重试" in err
        if scenario == "interrupted":
            assert "turn=209" in err and "connection lost" in err
    else:
        assert calls == [sid, sid]
        assert rc == 0 and out == "retried" and not err


# ---------------------------------------------------------------------------
# Issue #183（落盘零明文）与 #186 缺陷 2（is_agy 遇 PermissionError 零重试快败）
# ---------------------------------------------------------------------------


def test_save_dispatch_job_redacts_env_list_and_error_but_keeps_memory_plaintext(
    isolated_frago_env: Path,
) -> None:
    """#183：env_list 与失败详情落盘前 100% 脱敏，内存里的真值保持不动。"""
    secret_env = [
        "OPENAI_API_KEY=sk-proj-abcdefghijklmnopqrstuvwx1234567890",
        "FEISHU_APP_SECRET=abc123def456ghi789jkl012mno345",
        "ANTHROPIC_AUTH_TOKEN=sk-ant-api03-ZZZZZZZZZZZZZZZZZZZZZZZZZZZZZZ",
        "FRAGO_AGENT_ROLE=worker",
    ]
    job = async_dispatch.AsyncDispatchJob(
        job_id="disp-redact-001",
        kind="worker",
        mode="new",
        caller_session_id="caller-redact",
        caller_employee_id=None,
        caller_cwd="/tmp",
        target_session_id="worker-redact-sid",
        target_name="worker-redact-sid",
        employee_id=None,
        agent="agy",
        cwd="/tmp",
        prompt="做点事",
        task_summary="做点事",
        status="failed",
        env_list=list(secret_env),
        error="启动失败：ANTHROPIC_API_KEY=sk-ant-api03-YYYYYYYYYYYYYYYYYYYYYYYYYYYY",
    )

    path = async_dispatch.save_dispatch_job(job)
    raw = path.read_text(encoding="utf-8")

    for secret in (
        "sk-proj-abcdefghijklmnopqrstuvwx1234567890",
        "abc123def456ghi789jkl012mno345",
        "sk-ant-api03-ZZZZZZZZZZZZZZZZZZZZZZZZZZZZZZ",
        "sk-ant-api03-YYYYYYYYYYYYYYYYYYYYYYYYYYYY",
    ):
        assert secret not in raw, f"落盘 JSON 出现明文凭据：{secret[:16]}…"
    assert "OPENAI_API_KEY=[REDACTED:" in raw
    assert "FEISHU_APP_SECRET=[REDACTED:" in raw
    assert "ANTHROPIC_API_KEY=[REDACTED:" in raw
    # 普通变量不受牵连
    assert "FRAGO_AGENT_ROLE=worker" in raw
    # 内存里的任务单不被清洗：同机执行仍拿得到真值
    assert job.env_list == secret_env


def test_env_handoff_restores_redacted_secret_and_never_fabricates_missing(
    isolated_frago_env: Path,
) -> None:
    """#183：落盘占位靠内存交接还原真值；交接缺失时保持占位原样，绝不伪造凭据。"""
    job = async_dispatch.AsyncDispatchJob(
        job_id="disp-handoff-001",
        kind="worker",
        mode="new",
        caller_session_id="caller-handoff",
        caller_employee_id=None,
        caller_cwd="/tmp",
        target_session_id="worker-handoff-sid",
        target_name="worker-handoff-sid",
        employee_id=None,
        agent="agy",
        cwd="/tmp",
        prompt="do",
        task_summary="do",
        env_list=[
            "OPENAI_API_KEY=[REDACTED:secret_assignment]",
            "FRAGO_AGENT_ROLE=worker",
        ],
    )
    async_dispatch.register_dispatch_env_handoff(
        job.job_id,
        ["OPENAI_API_KEY=sk-proj-realsecretvalue1234567890", "FRAGO_AGENT_ROLE=worker"],
    )
    assert async_dispatch.hydrate_dispatch_job_env(job) == 1
    assert job.env_list == [
        "OPENAI_API_KEY=sk-proj-realsecretvalue1234567890",
        "FRAGO_AGENT_ROLE=worker",
    ]
    # 交接槽是一次性的：再还原一次已经没有可用的真值
    assert async_dispatch.hydrate_dispatch_job_env(job) == 0

    orphan = async_dispatch.AsyncDispatchJob(
        job_id="disp-handoff-orphan",
        kind="worker",
        mode="new",
        caller_session_id="caller-handoff",
        caller_employee_id=None,
        caller_cwd="/tmp",
        target_session_id="worker-handoff-sid-2",
        target_name="worker-handoff-sid-2",
        employee_id=None,
        agent="agy",
        cwd="/tmp",
        prompt="do",
        task_summary="do",
        env_list=["OPENAI_API_KEY=[REDACTED:secret_assignment]"],
    )
    assert async_dispatch.hydrate_dispatch_job_env(orphan) == 0
    assert orphan.env_list == ["OPENAI_API_KEY=[REDACTED:secret_assignment]"]


def test_detached_watcher_log_stream_never_writes_plaintext_credentials() -> None:
    """#183：离线 watcher 日志流对高置信凭据零明文。"""
    import io

    buf = io.StringIO()
    stream = async_dispatch._RedactingLogStream(buf)
    stream.write(
        "Traceback (most recent call last): ANTHROPIC_API_KEY=sk-ant-api03-WWWWWWWWWWWWWWWWWWWWWWWWWW\n"
    )
    stream.write("FEISHU_APP_SECRET=qwertyuiopasdfghjklzxcvbnm123456\n")

    logged = buf.getvalue()
    assert "sk-ant-api03-WWWWWWWWWWWWWWWWWWWWWWWWWW" not in logged
    assert "qwertyuiopasdfghjklzxcvbnm123456" not in logged
    assert "[REDACTED:" in logged


@pytest.mark.parametrize("kind", ["worker", "employee", "clone"])
def test_is_agy_permission_error_fails_fast_without_retry(
    kind: str,
    isolated_frago_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#186 缺陷 2：is_agy=True 遇确定性 PermissionError 必须零重试并原样透传。"""
    from frago.session import service as session_service_mod
    from frago.session.service import SessionOntologyService
    from frago.session.store import SessionOntologyStore

    store = SessionOntologyStore(
        isolated_frago_env / "session-ontology-store.json",
        legacy_ledger_path=isolated_frago_env / "agent-launches.json",
    )
    svc = SessionOntologyService(store=store)
    monkeypatch.setattr(session_service_mod, "get_default_session_service", lambda: svc)
    monkeypatch.setattr(async_dispatch, "current_next_seq", lambda *_a, **_kw: 0)
    monkeypatch.setattr(session_origin, "record_relation", lambda *_a, **_kw: None)

    sid = f"{kind}-perm-sid"
    svc.start_turn(sid, agent_kernel_id="agy", origin="worker")
    job = async_dispatch.AsyncDispatchJob(
        job_id=f"disp-perm-{kind}",
        kind=kind,
        mode="new",
        caller_session_id="caller-perm",
        caller_employee_id=None,
        caller_cwd="/tmp",
        target_session_id=sid,
        target_name=sid,
        employee_id="frago-developer",
        agent="agy",
        cwd="/tmp",
        prompt="do work",
        task_summary="do work",
        status="running",
    )

    calls: list[int] = []

    def _deny(*_a: Any, **_kw: Any) -> Any:
        calls.append(1)
        raise PermissionError("会话归属锁定：拒绝续接员工会话")

    if kind == "worker":
        monkeypatch.setattr(agent_cli, "_run_worker_turn_sync", _deny)
        executor = async_dispatch._execute_worker_job
    else:
        monkeypatch.setattr(emp_cli, "_run_agent_turn_for_employee", _deny)
        executor = (
            async_dispatch._execute_clone_job
            if kind == "clone"
            else async_dispatch._execute_employee_job
        )

    with pytest.raises(PermissionError):
        executor(job)
    assert len(calls) == 1, f"{kind} 路径遇 PermissionError 必须零重试"
