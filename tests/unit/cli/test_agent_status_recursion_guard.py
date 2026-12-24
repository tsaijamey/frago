"""Regression tests for PM-RELEASE-20261224-AGENT-STATUS-RECURSION-1 (G1, G3, G4, G5)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from frago.cli.agent_command import agent
from frago.cli.employee_commands import employee_group
from frago.cli.session_commands import session_group
from frago.employee import (
    WORKER_RECURSION_FORBIDDEN_CODE,
    WorkerRecursionForbiddenError,
    check_worker_recursion_guard,
    format_worker_recursion_forbidden_message,
)
from frago.ontology import OntologyIntrospector

REPO_ROOT = Path(__file__).resolve().parents[3]

# G1: Forbidden phantom read-only commands that do NOT exist in Frago CLI
FORBIDDEN_PHANTOM_COMMANDS: tuple[str, ...] = (
    "frago agent status",
    "frago todo status",
    "frago schedule status",
    "frago todo/schedule/agent status",
    "frago agent list",
    "frago session status",
)


# ---------------------------------------------------------------------------
# G1: Static anti-regression scan across shipped resources & employee/service.py
# ---------------------------------------------------------------------------


def _iter_shipped_text_files() -> list[Path]:
    res_root = REPO_ROOT / "src" / "frago" / "resources"
    files: list[Path] = []
    for sub in ("hook", "book", "coreagent"):
        sub_dir = res_root / sub
        if sub_dir.is_dir():
            for p in sorted(sub_dir.rglob("*")):
                if p.is_file() and p.suffix in {".md", ".json", ".txt", ".yaml", ".yml"}:
                    files.append(p)
    for single in ("constitution.md", "agent-disciplines.md"):
        p = res_root / single
        if p.is_file():
            files.append(p)
    files.append(REPO_ROOT / "src" / "frago" / "employee" / "service.py")
    return files


def test_g1_no_phantom_readonly_commands_in_shipped_resources_and_employee_service() -> None:
    hits: list[str] = []
    for path in _iter_shipped_text_files():
        text = path.read_text(encoding="utf-8")
        rel = path.relative_to(REPO_ROOT)
        for bad in FORBIDDEN_PHANTOM_COMMANDS:
            if bad in text:
                hits.append(f"{rel}: contains forbidden phantom command {bad!r}")
    assert not hits, "Found forbidden phantom CLI references:\n" + "\n".join(hits)


def test_g1_unified_real_readonly_commands_present_in_all_four_truth_files() -> None:
    rules_text = (REPO_ROOT / "src" / "frago" / "resources" / "hook" / "builtin-rules.json").read_text(
        encoding="utf-8"
    )
    prompt_text = (REPO_ROOT / "src" / "frago" / "resources" / "hook" / "prompt.md").read_text(
        encoding="utf-8"
    )
    book_text = (
        REPO_ROOT / "src" / "frago" / "resources" / "book" / "prompt-form-protocol.md"
    ).read_text(encoding="utf-8")
    emp_svc_text = (REPO_ROOT / "src" / "frago" / "employee" / "service.py").read_text(
        encoding="utf-8"
    )

    for label, content in (
        ("builtin-rules.json", rules_text),
        ("hook/prompt.md", prompt_text),
        ("book/prompt-form-protocol.md", book_text),
        ("employee/service.py", emp_svc_text),
    ):
        assert "frago todo list" in content, f"{label} missing frago todo list"
        assert "frago schedule list" in content, f"{label} missing frago schedule list"
        assert "frago agent ls" in content, f"{label} missing frago agent ls"
        assert "frago session list" in content, f"{label} missing frago session list"
        assert "show" in content, f"{label} missing frago session show"


# ---------------------------------------------------------------------------
# G3: SubtaskWorkerRole (FRAGO_AGENT_ROLE=worker) hard recursion guard
# ---------------------------------------------------------------------------


def test_g3_worker_guard_exports_and_error_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    assert WORKER_RECURSION_FORBIDDEN_CODE == "WORKER_RECURSION_FORBIDDEN"
    assert "SubtaskWorkerRole" in format_worker_recursion_forbidden_message("frago agent")

    monkeypatch.setenv("FRAGO_AGENT_ROLE", "  WORKER ")
    with pytest.raises(WorkerRecursionForbiddenError) as exc_info:
        check_worker_recursion_guard(action="frago agent")
    exc = exc_info.value
    payload = exc.to_json_payload()
    assert payload["status"] == "error"
    assert payload["error_code"] == "WORKER_RECURSION_FORBIDDEN"
    assert payload["agent_role"] == "worker"
    assert payload["action"] == "frago agent"


@pytest.mark.parametrize(
    "argv",
    [
        ["do some nested work"],
        ["do some nested work", "--wait"],
        ["do some nested work", "--async"],
        ["--resume", "core_f8024740f18d4820acfa033331d73c05", "continue"],
        ["do some nested work", "--json"],
    ],
)
def test_g3_frago_agent_run_blocks_worker_role_with_exit_3(
    argv: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FRAGO_AGENT_ROLE", "worker")
    monkeypatch.delenv("FRAGO_EMPLOYEE_ID", raising=False)
    monkeypatch.delenv("FRAGO_CLONE_DEPTH", raising=False)

    runner = CliRunner()
    result = runner.invoke(agent, argv)
    assert result.exit_code == 3
    assert "Traceback" not in result.output
    if "--json" in argv:
        data = json.loads(result.output)
        assert data["status"] == "error"
        assert data["error_code"] == "WORKER_RECURSION_FORBIDDEN"
    else:
        assert "SubtaskWorkerRole" in result.output


def test_g3_frago_agent_start_and_send_block_worker_role_with_exit_3(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FRAGO_AGENT_ROLE", "worker")
    monkeypatch.delenv("FRAGO_EMPLOYEE_ID", raising=False)
    monkeypatch.delenv("FRAGO_CLONE_DEPTH", raising=False)

    runner = CliRunner()
    res_start = runner.invoke(agent, ["start", "agy"])
    assert res_start.exit_code == 3
    assert "Traceback" not in res_start.output
    assert "SubtaskWorkerRole" in res_start.output

    res_send = runner.invoke(agent, ["send", "some-session", "hello"])
    assert res_send.exit_code == 3
    assert "Traceback" not in res_send.output
    assert "SubtaskWorkerRole" in res_send.output


@pytest.mark.parametrize(
    "argv",
    [
        ["invoke", "frago-pm", "please check"],
        ["invoke", "frago-pm", "please check", "--json"],
        ["ask", "frago-pm", "please check"],
        ["ask", "frago-pm", "please check", "--json"],
        ["clone", "subtask payload"],
        ["clone", "subtask payload", "--json"],
    ],
)
def test_g3_frago_employee_dispatch_commands_block_worker_role_with_exit_3(
    argv: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FRAGO_AGENT_ROLE", "worker")
    monkeypatch.delenv("FRAGO_EMPLOYEE_ID", raising=False)
    monkeypatch.delenv("FRAGO_CLONE_DEPTH", raising=False)

    runner = CliRunner()
    result = runner.invoke(employee_group, argv)
    assert result.exit_code == 3
    assert "Traceback" not in result.output
    if "--json" in argv:
        data = json.loads(result.output)
        assert data["status"] == "error"
        assert data["error_code"] == "WORKER_RECURSION_FORBIDDEN"
    else:
        assert "SubtaskWorkerRole" in result.output


@pytest.mark.parametrize("role", ["worker", "employee_clone"])
@pytest.mark.parametrize("extra_args", [[], ["--interrupt"]])
def test_g3_frago_session_send_forwards_role_and_blocks_worker_and_clone(
    role: str,
    extra_args: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FRAGO_AGENT_ROLE", role)
    monkeypatch.setattr(
        "frago.cli.session_commands._resolve_send_session_id",
        lambda sid: sid,
    )
    monkeypatch.setattr(
        "frago.server.services.session_send.build_session_send_runtime_hooks",
        lambda **kwargs: {},
    )

    runner = CliRunner()
    result = runner.invoke(
        session_group,
        ["send", "7e56a77b-555c-4c0b-bf0c-c3081c62cd8e", "follow up", *extra_args],
    )
    assert result.exit_code != 0
    assert "Traceback" not in result.output
    if role == "worker":
        assert "子任务执行角色无权" in result.output or "SubtaskWorkerRole" in result.output
    else:
        assert "employee_clone" in result.output or "无权" in result.output


# ---------------------------------------------------------------------------
# G4: Zero false-positives & background watcher closed-loop
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "argv",
    [
        ["ls"],
        ["list-types"],
        ["self", "--help"],
        ["peek", "--help"],
        ["attach", "--help"],
        ["stop", "--help"],
    ],
)
def test_g4_worker_can_still_run_readonly_and_non_dispatch_agent_subcommands(
    argv: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FRAGO_AGENT_ROLE", "worker")
    runner = CliRunner()
    result = runner.invoke(agent, argv)
    assert "WORKER_RECURSION_FORBIDDEN" not in result.output
    assert "SubtaskWorkerRole" not in result.output


def test_g4_background_watcher_run_worker_turn_sync_not_falsely_blocked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Watcher sets FRAGO_SESSION_ID=<worker_sid> (origin=worker in store) after sanitize_child_env
    strips parent FRAGO_AGENT_ROLE; `_run_worker_turn_sync` must pass guard and launch target worker.
    """
    from frago.cli import agent_command
    from frago.session.async_dispatch import sanitize_child_env

    # Simulate parent employee spawning watcher for a worker job
    watcher_env = sanitize_child_env(
        {"PATH": os.environ.get("PATH", ""), "FRAGO_AGENT_ROLE": "employee", "FRAGO_EMPLOYEE_ID": "lenovo-task-manager"},
        target_session_id="core_f8024740f18d4820acfa033331d73c05",
        target_employee_id=None,
        clone_depth=0,
    )
    assert "FRAGO_AGENT_ROLE" not in watcher_env
    assert watcher_env["FRAGO_SESSION_ID"] == "core_f8024740f18d4820acfa033331d73c05"

    monkeypatch.delenv("FRAGO_AGENT_ROLE", raising=False)
    monkeypatch.delenv("FRAGO_EMPLOYEE_ID", raising=False)
    monkeypatch.delenv("FRAGO_CLONE_DEPTH", raising=False)
    monkeypatch.setenv("FRAGO_SESSION_ID", watcher_env["FRAGO_SESSION_ID"])

    captured: dict[str, Any] = {}

    class _DummyTurn:
        status = "ok"
        text = "worker finished cleanly"

    def _fake_run_turn(prompt_text: str, **kwargs: Any) -> _DummyTurn:
        captured["prompt_text"] = prompt_text
        captured.update(kwargs)
        return _DummyTurn()

    monkeypatch.setattr("frago.agent_driver.driver.runs_on_kernel", lambda _a: True)
    monkeypatch.setattr("frago.agent_driver.kernel_backend.run_turn", _fake_run_turn)
    monkeypatch.setattr("frago.cli.drive_command.register_transient_worker", lambda **_kw: None)
    monkeypatch.setattr("frago.cli.drive_command.deregister_transient_worker", lambda *_a, **_kw: None)

    sid, status, text = agent_command._run_worker_turn_sync(
        "collect morning delta",
        agent_type="coreagent",
        session_id="core_f8024740f18d4820acfa033331d73c05",
        native_session_id=False,
        cwd="/Users/frago",
        timeout=60,
    )
    assert sid == "core_f8024740f18d4820acfa033331d73c05"
    assert status == "ok"
    assert text == "worker finished cleanly"
    assert captured["env"]["FRAGO_AGENT_ROLE"] == "worker"


def test_g4_employee_role_is_not_blocked_by_worker_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FRAGO_AGENT_ROLE", "employee")
    check_worker_recursion_guard(action="frago agent")

    received: dict[str, Any] = {}

    class _DummySvc:
        def enqueue_or_dispatch_next_task(self, **kwargs: Any) -> dict[str, Any]:
            received.update(kwargs)
            return {"session_id": kwargs["session_id"], "status": "ok", "mode": "dispatched"}

    monkeypatch.setattr("frago.cli.session_commands._resolve_send_session_id", lambda sid: sid)
    monkeypatch.setattr("frago.session.service.get_default_session_service", lambda: _DummySvc())
    monkeypatch.setattr(
        "frago.server.services.session_send.build_session_send_runtime_hooks",
        lambda **kwargs: {},
    )

    runner = CliRunner()
    res = runner.invoke(
        session_group,
        ["send", "7e56a77b-555c-4c0b-bf0c-c3081c62cd8e", "continue"],
    )
    assert res.exit_code == 0
    assert received["caller_role"] == "employee"


# ---------------------------------------------------------------------------
# G5: Ontology schema integrity & SubtaskWorkerRole code locations
# ---------------------------------------------------------------------------


def test_g5_ontology_schema_integrity_and_subtask_worker_role_locations() -> None:
    introspector = OntologyIntrospector()
    assert introspector.validate_schema_integrity() == []

    role_cls = introspector.get_domain_class("SubtaskWorkerRole")
    assert role_cls is not None
    locs = role_cls["current_code_locations"]
    assert "src/frago/cli/agent_command.py" in locs
    assert "src/frago/cli/session_commands.py" in locs
    assert "src/frago/employee/service.py" in locs
    for rel in locs:
        assert (REPO_ROOT / rel).is_file(), f"Missing code location: {rel}"
