"""Tests for Windows platform startup, import chain integrity, and POSIX module isolation."""

import subprocess
import sys
import types
import unittest.mock as mock
from pathlib import Path
import pytest


def test_cli_import_without_posix_modules():
    """Verify frago CLI and server modules import cleanly when POSIX modules are absent (Windows simulation)."""
    posix_modules = ["fcntl", "termios", "tty", "pty", "pwd", "grp", "resource", "syslog"]

    with mock.patch.dict(sys.modules, {mod: None for mod in posix_modules}):
        import frago.cli.main
        import frago.cli.server_command
        import frago.calendar.store
        import frago.server.daemon
        import frago.server.runner

        assert frago.cli.main.cli is not None
        assert frago.server.daemon.start_daemon is not None
        assert frago.calendar.store._IS_WINDOWS in (True, False)


def test_calendar_store_windows_lock_avoids_fcntl():
    """Verify that when _IS_WINDOWS is True, calendar store uses msvcrt and never imports fcntl."""
    from frago.calendar import store

    fake_msvcrt = mock.MagicMock()
    mock_file = mock.MagicMock()
    mock_open_context = mock.MagicMock()
    mock_open_context.__enter__.return_value = mock_file

    with mock.patch.object(store, "_IS_WINDOWS", True), \
         mock.patch("builtins.open", return_value=mock_open_context), \
         mock.patch.dict(sys.modules, {"msvcrt": fake_msvcrt, "fcntl": None}):

        with store._month_lock("2026-11"):
            pass

        assert fake_msvcrt.locking.called


def test_windows_subprocess_kwargs():
    """Verify Windows subprocess kwargs hide console windows."""
    from frago.compat import get_windows_subprocess_kwargs
    import subprocess

    fake_startupinfo = mock.MagicMock()
    with mock.patch("platform.system", return_value="Windows"), \
         mock.patch.object(subprocess, "STARTUPINFO", return_value=fake_startupinfo, create=True), \
         mock.patch.object(subprocess, "STARTF_USESHOWWINDOW", 1, create=True), \
         mock.patch.object(subprocess, "SW_HIDE", 0, create=True):
        kwargs = get_windows_subprocess_kwargs(detach=False)
        assert "creationflags" in kwargs
        assert kwargs["creationflags"] == 0x08000000  # CREATE_NO_WINDOW
        assert "startupinfo" in kwargs

        detach_kwargs = get_windows_subprocess_kwargs(detach=True)
        assert detach_kwargs["creationflags"] == (0x08000000 | 0x00000200)
        assert not (detach_kwargs["creationflags"] & 0x00000008)  # CREATE_NO_WINDOW excludes DETACHED_PROCESS


def test_server_app_cold_import_without_posix_modules():
    """Cold-start subprocess test: frago.server.app and create_app() must load without POSIX modules."""
    script = (
        "import importlib, sys\n"
        "for mod in ('fcntl', 'termios', 'tty', 'pty', 'pwd', 'grp', 'resource', 'syslog'):\n"
        "    sys.modules[mod] = None\n"
        "for target in (\n"
        "    'frago.server.app',\n"
        "    'frago.server.daemon',\n"
        "    'frago.server.runner',\n"
        "    'frago.cli.main',\n"
        "    'frago.session.async_dispatch',\n"
        "    'frago.file_guard',\n"
        "    'frago.browser.extension.lifecycle',\n"
        "):\n"
        "    importlib.import_module(target)\n"
        "from frago.server.app import create_app\n"
        "app = create_app()\n"
        "assert len(app.routes) > 0\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Windows-simulated cold import failed:\n{proc.stderr}"


def test_async_dispatch_flock_windows_msvcrt_and_fallback(tmp_path: Path):
    """async_dispatch file locks must use msvcrt on Windows and never crash when fcntl is absent."""
    from frago.session import async_dispatch

    calls: list[tuple[int, int, int]] = []
    fake_msvcrt = types.ModuleType("msvcrt")
    fake_msvcrt.LK_LOCK = 1
    fake_msvcrt.LK_UNLCK = 0
    fake_msvcrt.locking = lambda fd, mode, nbytes: calls.append((fd, mode, nbytes))

    lock_path = tmp_path / "dispatch.lock"
    with mock.patch.object(async_dispatch, "fcntl", None), \
         mock.patch.dict(sys.modules, {"msvcrt": fake_msvcrt, "fcntl": None}):
        with async_dispatch._flock_path(lock_path):
            pass
        with async_dispatch._lightweight_flock(tmp_path / "light.lock"):
            pass

    assert len(calls) == 4
    assert [mode for _, mode, _ in calls] == [1, 0, 1, 0]

    # When neither fcntl nor msvcrt is available, degrade safely instead of raising AttributeError
    with mock.patch.object(async_dispatch, "fcntl", None), \
         mock.patch.dict(sys.modules, {"msvcrt": None, "fcntl": None}):
        with async_dispatch._flock_path(tmp_path / "nolock.lock"):
            pass


def test_file_guard_locked_file_windows_msvcrt(tmp_path: Path):
    """file_guard.locked_file must lock/unlock via msvcrt when fcntl is absent."""
    from frago import file_guard

    calls: list[int] = []
    fake_msvcrt = types.ModuleType("msvcrt")
    fake_msvcrt.LK_NBLCK = 2
    fake_msvcrt.LK_NBRLCK = 4
    fake_msvcrt.LK_UNLCK = 0
    fake_msvcrt.locking = lambda _fd, mode, _nbytes: calls.append(mode)

    target = tmp_path / "config.json"
    with mock.patch.object(file_guard, "fcntl", None), \
         mock.patch.object(file_guard, "msvcrt", fake_msvcrt):
        with file_guard.locked_file(target):
            pass

    assert calls == [2, 0]

