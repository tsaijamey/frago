"""Tests for #170: sync timeout propagation, --timeout 0 unlimited, and BaseException/SIGTERM cancellation."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from frago.cli.recipe_commands import recipe_group
from frago.recipes.execution import ExecutionStatus
from frago.recipes.runner import RecipeRunner, _terminate_process_tree


def _make_runner(tmp_path, monkeypatch) -> RecipeRunner:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setattr("pathlib.Path.home", lambda: home)
    runner = RecipeRunner(registry=MagicMock(), project_root=tmp_path)
    runner.store = MagicMock()
    return runner


def _make_recipe() -> MagicMock:
    recipe = MagicMock()
    recipe.metadata.name = "demo"
    recipe.metadata.runtime = "python"
    recipe.metadata.env = {}
    recipe.metadata.secrets = {}
    recipe.metadata.system_packages = False
    recipe.metadata.no_proxy = False
    recipe.script_path = "/fake/script.py"
    return recipe


class TestCliTimeoutPropagation:
    def test_sync_run_forwards_explicit_timeout(self):
        captured: dict = {}

        def fake_run(self, *args, **kwargs):
            captured["kwargs"] = kwargs
            return {
                "success": True,
                "data": {"ok": True},
                "stderr": "",
                "execution_time": 0.1,
                "execution_id": "exec_2",
                "recipe_name": "demo",
            }

        with patch.object(RecipeRunner, "run", fake_run):
            res = CliRunner().invoke(recipe_group, ["run", "demo", "--timeout", "42"])

        assert res.exit_code == 0, res.output
        assert captured["kwargs"]["timeout"] == 42

    def test_timeout_zero_maps_to_none_for_sync_and_async(self):
        sync_captured: dict = {}
        async_captured: dict = {}

        def fake_run(self, *args, **kwargs):
            sync_captured["kwargs"] = kwargs
            return {
                "success": True,
                "data": {"ok": True},
                "stderr": "",
                "execution_time": 0.1,
                "execution_id": "exec_3",
                "recipe_name": "demo",
            }

        def fake_run_async(self, *args, **kwargs):
            async_captured["kwargs"] = kwargs
            return "exec_async_0"

        with (
            patch.object(RecipeRunner, "run", fake_run),
            patch.object(RecipeRunner, "run_async", fake_run_async),
        ):
            r1 = CliRunner().invoke(recipe_group, ["run", "demo", "--timeout", "0"])
            r2 = CliRunner().invoke(recipe_group, ["run", "demo", "--async", "--timeout", "0"])

        assert r1.exit_code == 0, r1.output
        assert r2.exit_code == 0, r2.output
        assert sync_captured["kwargs"]["timeout"] is None
        assert async_captured["kwargs"]["timeout"] is None


class TestCancellationAndProcessGroupCleanup:
    @pytest.mark.parametrize(
        ("exc", "expected_code"),
        [
            (KeyboardInterrupt(), -2),
            (SystemExit(143), -15),
        ],
    )
    def test_base_exception_marks_execution_cancelled(self, tmp_path, monkeypatch, exc, expected_code):
        runner = _make_runner(tmp_path, monkeypatch)
        recipe = _make_recipe()
        runner.store.transition = MagicMock()
        runner.store.complete = MagicMock()

        with (
            patch.object(runner, "_run_python", side_effect=exc),
            pytest.raises(type(exc)),
        ):
            runner._run_with_execution(
                execution_id="exec_cancel",
                name="demo",
                recipe=recipe,
                params={},
                resolved_env={},
            )

        runner.store.complete.assert_called_once()
        kwargs = runner.store.complete.call_args.kwargs
        assert kwargs["status"] == ExecutionStatus.CANCELLED
        assert kwargs["exit_code"] == expected_code
        assert kwargs["error"]["code"] == "CANCELLED"

    @pytest.mark.skipif(os.name == "nt", reason="POSIX process group termination test")
    def test_run_subprocess_sigterm_kills_child_and_grandchild(self, tmp_path, monkeypatch):
        runner = _make_runner(tmp_path, monkeypatch)
        pid_file = tmp_path / "grandchild.pid"
        script = (
            "import pathlib, subprocess, sys, time\n"
            f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            f"pathlib.Path({str(pid_file)!r}).write_text(str(p.pid))\n"
            "time.sleep(60)\n"
        )

        prev = signal.getsignal(signal.SIGTERM)

        def _on_sigterm(signum, _frame):
            raise SystemExit(128 + signum)

        def _send_sigterm_when_ready():
            deadline = time.time() + 5.0
            while time.time() < deadline and not pid_file.exists():
                time.sleep(0.05)
            os.kill(os.getpid(), signal.SIGTERM)

        signal.signal(signal.SIGTERM, _on_sigterm)
        sender = threading.Thread(target=_send_sigterm_when_ready, daemon=True)
        sender.start()
        try:
            with pytest.raises(SystemExit) as exc_info:
                runner._run_subprocess(
                    execution_id="exec_pg",
                    cmd=[sys.executable, "-c", script],
                    env=os.environ.copy(),
                    timeout=30,
                )
            assert exc_info.value.code == 143
        finally:
            signal.signal(signal.SIGTERM, prev)
            sender.join(timeout=2)

        assert pid_file.exists(), "grandchild was not spawned before SIGTERM"
        grandchild_pid = int(pid_file.read_text().strip())
        # Give OS a short moment to reap the terminated grandchild
        deadline = time.time() + 3.0
        alive = True
        while time.time() < deadline:
            try:
                os.kill(grandchild_pid, 0)
            except ProcessLookupError:
                alive = False
                break
            time.sleep(0.05)
        assert not alive, f"grandchild process {grandchild_pid} survived SIGTERM cleanup"

    @pytest.mark.skipif(os.name == "nt", reason="POSIX process group timeout test")
    def test_run_subprocess_timeout_kills_process_group(self, tmp_path, monkeypatch):
        runner = _make_runner(tmp_path, monkeypatch)
        pid_file = tmp_path / "timeout_grandchild.pid"
        script = (
            "import pathlib, subprocess, sys, time\n"
            f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            f"pathlib.Path({str(pid_file)!r}).write_text(str(p.pid))\n"
            "time.sleep(60)\n"
        )

        with pytest.raises(subprocess.TimeoutExpired):
            runner._run_subprocess(
                execution_id="exec_to",
                cmd=[sys.executable, "-c", script],
                env=os.environ.copy(),
                timeout=1,
            )

        if pid_file.exists():
            grandchild_pid = int(pid_file.read_text().strip())
            deadline = time.time() + 3.0
            alive = True
            while time.time() < deadline:
                try:
                    os.kill(grandchild_pid, 0)
                except ProcessLookupError:
                    alive = False
                    break
                time.sleep(0.05)
            assert not alive, f"grandchild process {grandchild_pid} survived timeout cleanup"


class TestTerminateProcessTreeSafety:
    @pytest.mark.parametrize(
        "unsafe_pid",
        [MagicMock(), None, "12345", True, False, 0, 1, -1, -42],
    )
    def test_unsafe_pid_never_calls_killpg_on_force_kill(self, unsafe_pid):
        proc = MagicMock()
        proc.poll.return_value = None
        proc.pid = unsafe_pid

        with patch("os.killpg", create=True) as mock_killpg:
            _terminate_process_tree(proc, force=True)

        mock_killpg.assert_not_called()
        proc.kill.assert_called_once()

    @pytest.mark.parametrize(
        "unsafe_pid",
        [MagicMock(), None, "12345", True, False, 0, 1, -1, -42],
    )
    def test_unsafe_pid_never_calls_killpg_on_graceful_and_escalation(self, unsafe_pid):
        proc = MagicMock()
        proc.poll.return_value = None
        proc.pid = unsafe_pid
        proc.wait.side_effect = [subprocess.TimeoutExpired("cmd", 3), 0]

        with patch("os.killpg", create=True) as mock_killpg:
            _terminate_process_tree(proc, force=False, grace_seconds=0.1)

        mock_killpg.assert_not_called()
        proc.terminate.assert_called_once()
        proc.kill.assert_called_once()

    @pytest.mark.skipif(os.name == "nt", reason="POSIX process group signal test")
    def test_valid_int_pid_gt_1_uses_killpg_on_posix(self):
        proc_force = MagicMock()
        proc_force.poll.return_value = None
        proc_force.pid = 42424

        with patch("os.killpg") as mock_killpg:
            _terminate_process_tree(proc_force, force=True)

        mock_killpg.assert_called_once_with(42424, signal.SIGKILL)
        proc_force.kill.assert_not_called()

        proc_graceful = MagicMock()
        proc_graceful.poll.return_value = None
        proc_graceful.pid = 42425
        proc_graceful.wait.side_effect = [subprocess.TimeoutExpired("cmd", 0.1), 0]

        with patch("os.killpg") as mock_killpg:
            _terminate_process_tree(proc_graceful, force=False, grace_seconds=0.1)

        assert mock_killpg.call_args_list == [
            ((42425, signal.SIGTERM),),
            ((42425, signal.SIGKILL),),
        ]
        proc_graceful.terminate.assert_not_called()
        proc_graceful.kill.assert_not_called()

    @pytest.mark.parametrize("exit_code", [0, 1, -15])
    def test_already_exited_int_returncode_skips_signals(self, exit_code):
        proc = MagicMock()
        proc.poll.return_value = exit_code
        proc.pid = 42426

        with patch("os.killpg", create=True) as mock_killpg:
            _terminate_process_tree(proc, force=True)

        mock_killpg.assert_not_called()
        proc.kill.assert_not_called()
        proc.terminate.assert_not_called()

    def test_unconfigured_mock_poll_does_not_skip_force_kill(self):
        proc = MagicMock()
        with patch("os.killpg", create=True) as mock_killpg:
            _terminate_process_tree(proc, force=True)

        mock_killpg.assert_not_called()
        proc.kill.assert_called_once()

@pytest.mark.parametrize(
    ("daemon", "args", "expected"),
    [
        (True, [], None),
        (False, [], 300),
        (True, ["--timeout", "300"], 300),
        (True, ["--timeout", "42"], 42),
        (True, ["--timeout", "0"], None),
    ],
)
def test_sync_recipe_timeout_respects_daemon_declaration(tmp_path, monkeypatch, daemon, args, expected):
    runner = _make_runner(tmp_path, monkeypatch)
    recipe = _make_recipe()
    recipe.metadata.daemon = daemon
    runner.registry.find.return_value = recipe
    result = {
        "success": True, "data": {"ok": True}, "stderr": "",
        "execution_time": 0.1, "execution_id": "exec_daemon",
        "recipe_name": "demo", "runtime": "python",
    }
    with (
        patch("frago.cli.recipe_commands.RecipeRunner", return_value=runner),
        patch.object(runner, "_run_with_execution", return_value=result) as execute,
    ):
        res = CliRunner().invoke(recipe_group, ["run", "demo", "--source", "community", *args])
    assert res.exit_code == 0, res.output
    assert runner.store.create.call_args.kwargs["timeout_seconds"] == expected
    assert execute.call_args.kwargs["timeout"] == expected
    if daemon and not args:
        assert "--timeout" in res.output and "frago daemon" in res.output
    runner.registry.find.assert_called_with("demo", source="community")


def test_real_runner_timeout_does_not_request_sandbox_diagnostics(tmp_path, monkeypatch):
    from frago.recipes.exceptions import RecipeExecutionError

    runner = _make_runner(tmp_path, monkeypatch)
    recipe = _make_recipe()
    def expire(*args, **kwargs):
        try:
            raise subprocess.TimeoutExpired("stub", 1)
        except subprocess.TimeoutExpired as cause:
            raise RecipeExecutionError("demo", "python", -1, stderr="Execution timeout (1s)") from cause

    with (
        patch.object(runner, "_run_python", side_effect=expire),
        patch("frago.recipes.isolation.explain_refusals", return_value="Unrelated isolation hint") as explain,
        pytest.raises(RecipeExecutionError) as error,
    ):
        runner._run_with_execution(
            execution_id="exec_timeout", name="demo", recipe=recipe,
            params={}, resolved_env={}, timeout=1,
        )
    explain.assert_not_called()
    assert "Execution timeout (1s)" in str(error.value)
    assert "Unrelated isolation hint" not in str(error.value)
    assert runner.store.complete.call_args.kwargs["status"] == ExecutionStatus.TIMEOUT


def test_async_daemon_recipe_preserves_default_timeout(tmp_path, monkeypatch):
    runner = _make_runner(tmp_path, monkeypatch)
    recipe = _make_recipe()
    recipe.metadata.daemon = True
    runner.registry.find.return_value = recipe
    with (
        patch("frago.cli.recipe_commands.RecipeRunner", return_value=runner),
        patch.object(runner, "run_async", return_value="exec_async") as execute,
    ):
        res = CliRunner().invoke(recipe_group, ["run", "demo", "--async"])
    assert res.exit_code == 0, res.output
    assert execute.call_args.kwargs["timeout"] == 300
    runner.registry.find.assert_not_called()


def test_cli_explains_confirmed_timeout(tmp_path, monkeypatch):
    from frago.recipes.exceptions import RecipeExecutionError

    runner = _make_runner(tmp_path, monkeypatch)

    def expire(*args, **kwargs):
        try:
            raise subprocess.TimeoutExpired("stub", 1)
        except subprocess.TimeoutExpired as cause:
            raise RecipeExecutionError("demo", "python", -1, stderr="Execution timeout (1s)") from cause

    with (
        patch("frago.cli.recipe_commands.RecipeRunner", return_value=runner),
        patch.object(runner, "run", side_effect=expire),
    ):
        res = CliRunner().invoke(recipe_group, ["run", "demo", "--timeout", "1"])
    assert res.exit_code == 1
    assert "Execution timeout (1s)" in res.output
    assert "--timeout 0" in res.output and "frago daemon" in res.output
