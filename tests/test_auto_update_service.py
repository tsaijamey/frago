"""Tests for PyPI auto-update state machine, eligibility guard, and restart impact probe."""

from __future__ import annotations

import asyncio
import builtins
import hashlib
import tomllib
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from frago.server.daemon import check_active_tasks, get_restart_impact
from frago.server.services import environment_service
from frago.server.services.update_service import UpdateService, UpdateStatus
from frago.server.services.version_service import (
    VersionCheckService,
    _select_latest_stable_release,
)


@pytest.fixture(autouse=True)
def reset_singletons():
    """Reset UpdateService and VersionCheckService singletons between tests."""
    UpdateService._instance = None
    VersionCheckService._instance = None
    environment_service._uv_tool_managed_cache = None
    yield
    if UpdateService._instance is not None:
        UpdateService._instance.reset()
    UpdateService._instance = None
    VersionCheckService._instance = None
    environment_service._uv_tool_managed_cache = None


class TestAutoUpdateEligibility:
    def test_local_version_is_silently_blocked(self):
        with patch.object(environment_service, "_local_frago", return_value="1.5.123+local.gabc123"):
            assert environment_service.frago_install_source() == "local"
            eligible, reason = environment_service.is_auto_update_eligible("1.5.123+local.gabc123")
            assert eligible is False
            assert reason == "local_build"

        vs = VersionCheckService()
        assert vs._compare_versions("1.5.123+local.gabc123", "9.9.9") is False

    def test_non_uv_tool_install_is_blocked(self):
        with (
            patch.object(environment_service, "frago_install_source", return_value="index"),
            patch.object(environment_service, "is_uv_tool_managed", return_value=False),
        ):
            eligible, reason = environment_service.is_auto_update_eligible("1.5.123")
            assert eligible is False
            assert reason == "non_uv_tool"

    def test_standard_pypi_uv_tool_is_eligible(self):
        with (
            patch.object(environment_service, "frago_install_source", return_value="index"),
            patch.object(environment_service, "is_uv_tool_managed", return_value=True),
        ):
            eligible, reason = environment_service.is_auto_update_eligible("1.5.123")
            assert eligible is True
            assert reason == "eligible"


class TestVersionSelection:
    def test_excludes_prereleases_and_extracts_wheel(self):
        payload = {
            "info": {"version": "1.6.0rc1"},
            "releases": {
                "1.5.124": [
                    {
                        "packagetype": "bdist_wheel",
                        "url": "https://files.pythonhosted.org/frago_cli-1.5.124-py3-none-any.whl",
                        "size": 1000,
                        "digests": {"sha256": "aaa"},
                        "filename": "frago_cli-1.5.124-py3-none-any.whl",
                    }
                ],
                "1.5.125": [
                    {
                        "packagetype": "bdist_wheel",
                        "url": "https://files.pythonhosted.org/frago_cli-1.5.125-py3-none-any.whl",
                        "size": 2048,
                        "digests": {"sha256": "bbb"},
                        "filename": "frago_cli-1.5.125-py3-none-any.whl",
                    }
                ],
                "1.6.0rc1": [
                    {
                        "packagetype": "bdist_wheel",
                        "url": "https://files.pythonhosted.org/frago_cli-1.6.0rc1-py3-none-any.whl",
                        "size": 3000,
                        "digests": {"sha256": "ccc"},
                        "filename": "frago_cli-1.6.0rc1-py3-none-any.whl",
                    }
                ],
            },
        }
        ver, wheel = _select_latest_stable_release(payload)
        assert ver == "1.5.125"
        assert wheel is not None
        assert wheel["filename"] == "frago_cli-1.5.125-py3-none-any.whl"
        assert wheel["size"] == 2048
        assert wheel["sha256"] == "bbb"

    def test_pyproject_declares_packaging_dependency(self):
        """Issue #143: packaging must be declared in runtime dependencies."""
        pyproject_path = Path(__file__).resolve().parents[1] / "pyproject.toml"
        data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
        deps = data["project"]["dependencies"]
        assert any(d.lower().startswith("packaging") for d in deps), (
            f"packaging missing from pyproject.toml dependencies: {deps}"
        )

    def test_select_latest_stable_release_fallback_without_packaging(self, monkeypatch):
        """Issue #143: version selection and comparison still work if packaging is absent."""
        real_import = builtins.__import__

        def _blocked_import(name, *args, **kwargs):
            if name == "packaging" or name.startswith("packaging."):
                raise ModuleNotFoundError("No module named 'packaging'")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", _blocked_import)

        payload = {
            "releases": {
                "1.5.9": [
                    {
                        "packagetype": "bdist_wheel",
                        "url": "https://files.pythonhosted.org/frago_cli-1.5.9-py3-none-any.whl",
                        "filename": "frago_cli-1.5.9-py3-none-any.whl",
                    }
                ],
                "1.5.147": [
                    {
                        "packagetype": "bdist_wheel",
                        "url": "https://files.pythonhosted.org/frago_cli-1.5.147-py3-none-any.whl",
                        "size": 12345,
                        "digests": {"sha256": "abc123"},
                        "filename": "frago_cli-1.5.147-py3-none-any.whl",
                    }
                ],
                "1.5.148": [
                    {
                        "packagetype": "bdist_wheel",
                        "url": "https://files.pythonhosted.org/frago_cli-1.5.148-py3-none-any.whl",
                        "yanked": True,
                    }
                ],
                "1.6.0a1": [
                    {"packagetype": "bdist_wheel", "url": "https://files.pythonhosted.org/a1.whl"}
                ],
                "1.6.0rc1": [
                    {"packagetype": "bdist_wheel", "url": "https://files.pythonhosted.org/rc1.whl"}
                ],
                "1.6.0.dev1": [
                    {"packagetype": "bdist_wheel", "url": "https://files.pythonhosted.org/dev1.whl"}
                ],
                "not-a-version": [
                    {"packagetype": "bdist_wheel", "url": "https://files.pythonhosted.org/bad.whl"}
                ],
            }
        }
        ver, wheel = _select_latest_stable_release(payload)
        assert ver == "1.5.147"
        assert wheel is not None
        assert wheel["filename"] == "frago_cli-1.5.147-py3-none-any.whl"

        svc = VersionCheckService()
        with patch(
            "frago.server.services.environment_service.frago_install_source",
            return_value="pypi",
        ):
            assert svc._compare_versions("1.5.9", "1.5.10") is True
            assert svc._compare_versions("1.5.10", "1.5.9") is False
            assert svc._compare_versions("1.5.147", "1.6.0rc1") is False


class TestTwoStageUpdateStateMachine:
    @pytest.mark.asyncio
    async def test_download_install_stops_at_ready_to_restart_without_killing_process(self):
        wheel_bytes = b"fake-wheel-payload-content-for-frago" * 100
        expected_sha = hashlib.sha256(wheel_bytes).hexdigest()

        class FakeResponse:
            headers = {"Content-Length": str(len(wheel_bytes))}

            def raise_for_status(self) -> None:
                return None

            def iter_content(self, chunk_size: int = 65536):
                mid = len(wheel_bytes) // 2
                yield wheel_bytes[:mid]
                yield wheel_bytes[mid:]

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        captured_cmd: list[str] = []

        def fake_subprocess_run(cmd, **kwargs):
            captured_cmd.extend(cmd)
            res = MagicMock()
            res.returncode = 0
            res.stdout = "Installed frago-cli==1.5.125"
            res.stderr = ""
            return res

        svc = UpdateService.get_instance()
        broadcasted: list[dict[str, Any]] = []

        async def record_broadcast():
            broadcasted.append(svc.get_status())

        with (
            patch.object(svc, "_get_eligibility", return_value=(True, "eligible")),
            patch.object(svc, "_get_current_version", return_value="1.5.123"),
            patch.object(svc, "_broadcast_status", side_effect=record_broadcast),
            patch("frago.server.services.update_service.requests.get", return_value=FakeResponse()),
            patch("frago.server.services.update_service.subprocess.run", side_effect=fake_subprocess_run),
            patch("os._exit", side_effect=AssertionError("MUST NOT call os._exit automatically")),
        ):
            res = await svc.maybe_auto_update(
                target_version="1.5.125",
                wheel_info={
                    "url": "https://files.pythonhosted.org/frago_cli-1.5.125-py3-none-any.whl",
                    "size": len(wheel_bytes),
                    "sha256": expected_sha,
                    "filename": "frago_cli-1.5.125-py3-none-any.whl",
                },
            )
            assert res["status"] == "ok"
            assert svc._update_task is not None
            await svc._update_task

        # Must stop at ready_to_restart with progress=100 and never auto-restart
        final_status = svc.get_status()
        assert final_status["status"] == UpdateStatus.READY_TO_RESTART
        assert final_status["progress"] == 100
        assert final_status["installed_version"] == "1.5.125"
        assert final_status["installed_at"] is not None
        assert final_status["error"] is None

        # Must use --find-links <tmp_dir> frago-cli==1.5.125 (never direct file path)
        assert "--find-links" in captured_cmd
        assert "frago-cli==1.5.125" in captured_cmd
        assert not any(arg.endswith(".whl") for arg in captured_cmd)

        # Verify state progression included downloading -> installing -> ready_to_restart
        statuses = [item["status"] for item in broadcasted]
        assert UpdateStatus.DOWNLOADING in statuses
        assert UpdateStatus.INSTALLING in statuses
        assert statuses[-1] == UpdateStatus.READY_TO_RESTART

    @pytest.mark.asyncio
    async def test_consecutive_release_upgrades_while_ready_to_restart(self):
        svc = UpdateService.get_instance()
        svc._status = UpdateStatus.READY_TO_RESTART
        svc._installed_version = "1.5.125"
        svc._target_version = "1.5.125"

        with (
            patch.object(svc, "_get_eligibility", return_value=(True, "eligible")),
            patch.object(svc, "_get_current_version", return_value="1.5.123"),
            patch.object(svc, "_broadcast_status", return_value=None),
            patch.object(svc, "_run_upgrade_command", return_value=(True, "ok")),
        ):
            # Same version is skipped
            same = await svc.maybe_auto_update(target_version="1.5.125")
            assert same["status"] == "skipped"
            assert same["reason"] == "already_ready"

            # Newer version triggers silent upgrade and updates installed_version
            newer = await svc.maybe_auto_update(target_version="1.5.126")
            assert newer["status"] == "ok"
            assert svc._update_task is not None
            await svc._update_task

        assert svc.get_status()["status"] == UpdateStatus.READY_TO_RESTART
        assert svc.get_status()["installed_version"] == "1.5.126"

    @pytest.mark.asyncio
    async def test_failure_uses_silent_exponential_backoff(self):
        svc = UpdateService.get_instance()
        svc._retry_backoff_seconds = (10, 30, 60)

        with (
            patch.object(svc, "_get_eligibility", return_value=(True, "eligible")),
            patch.object(svc, "_get_current_version", return_value="1.5.123"),
            patch.object(svc, "_broadcast_status", return_value=None),
            patch.object(svc, "_run_upgrade_command", return_value=(False, "network timeout")),
        ):
            res = await svc.maybe_auto_update(target_version="1.5.125")
            assert res["status"] == "ok"
            assert svc._update_task is not None
            await svc._update_task

        st = svc.get_status()
        assert st["status"] == UpdateStatus.ERROR
        assert st["silent_failure"] is True
        assert st["retry_count"] == 1
        assert st["next_retry_at"] is not None
        assert svc._retry_task is not None
        svc.reset()


class TestRestartImpactProbe:
    def test_aggregates_recipes_schedules_upgrades_daemons_and_exempt_tmux(self):
        fake_scheduler = MagicMock()
        fake_scheduler._active_schedule_ids = {"sched-1"}
        fake_scheduler.list_schedules.return_value = [
            {"id": "sched-1", "name": "每日盘后复盘汇总"}
        ]

        fake_upgrade = MagicMock()
        fake_upgrade.is_running.return_value = True
        fake_upgrade.status.return_value = {
            "running": True,
            "order": ["codex"],
            "items": {"codex": {"state": "running"}},
        }

        fake_daemon_svc = MagicMock()
        fake_daemon_svc.status.return_value = [
            {"name": "飞书机器人消息流", "recipe": "feishu_bot", "pid": 9999, "alive": True},
            {"name": "stopped_listener", "recipe": "x", "pid": None, "alive": False},
        ]

        with (
            patch("frago.server.services.recipe_service.RecipeService.list_executions", return_value=[
                {"id": "exec-1", "recipe_name": "a_stock_dma_signal_engine", "started_at": "2026-12-03T14:00:00"}
            ]),
            patch("frago.server.services.scheduler_service.SchedulerService.get_instance", return_value=fake_scheduler),
            patch("frago.server.services.environment_upgrade_service.EnvironmentUpgradeService.get_instance", return_value=fake_upgrade),
            patch("frago.server.services.daemon_service.DaemonService.get_instance", return_value=fake_daemon_svc),
            patch("frago.server.daemon.is_server_running", return_value=(True, 12345)),
            patch("frago.server.daemon._count_active_tmux_sessions", return_value=3),
        ):
            impact = get_restart_impact()
            assert impact["can_restart"] is True
            assert impact["has_blocking_tasks"] is True
            assert impact["blocking_count"] == 3
            assert len(impact["running_recipes"]) == 1
            assert impact["running_recipes"][0]["name"] == "a_stock_dma_signal_engine"
            assert len(impact["active_schedules"]) == 1
            assert impact["active_schedules"][0]["name"] == "每日盘后复盘汇总"
            assert len(impact["active_upgrades"]) == 1
            assert impact["active_upgrades"][0]["name"] == "codex"
            assert len(impact["running_daemons"]) == 1
            assert impact["running_daemons"][0]["name"] == "飞书机器人消息流"
            assert impact["tmux_sessions_count"] == 3

            active = check_active_tasks()
            assert active["has_active"] is True
            assert len(active["executing_tasks"]) == 3
