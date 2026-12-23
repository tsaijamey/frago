"""Tests for frago.compat module.

Tests cross-platform compatibility utilities.
"""
import platform
from unittest.mock import MagicMock, patch

import pytest

from frago.compat import (
    file_uri_to_path,
    get_windows_subprocess_kwargs,
    prepare_command_for_windows,
    strip_windows_drive_leading_slash,
)


class TestPrepareCommandForWindows:
    """Test prepare_command_for_windows() function."""

    def test_non_windows_returns_unchanged(self):
        """On non-Windows platforms, command should be returned unchanged."""
        with patch("platform.system", return_value="Linux"):
            cmd = ["claude", "-p", "test prompt"]
            result = prepare_command_for_windows(cmd)
            assert result == cmd

    def test_non_windows_darwin(self):
        """On macOS, command should be returned unchanged."""
        with patch("platform.system", return_value="Darwin"):
            cmd = ["frago", "recipe", "run", "test"]
            result = prepare_command_for_windows(cmd)
            assert result == cmd

    def test_empty_command_returns_empty(self):
        """Empty command list should return empty."""
        with patch("platform.system", return_value="Windows"):
            assert prepare_command_for_windows([]) == []

    def test_windows_resolves_path(self):
        """On Windows, command should be resolved to full path."""
        with (
            patch("platform.system", return_value="Windows"),
            patch("shutil.which", return_value="C:\\Users\\test\\AppData\\npm\\claude.CMD"),
        ):
            cmd = ["claude", "-p", "test"]
            result = prepare_command_for_windows(cmd)
            assert result == ["C:\\Users\\test\\AppData\\npm\\claude.CMD", "-p", "test"]

    def test_windows_command_not_found(self):
        """On Windows, if command not found, return unchanged."""
        with (
            patch("platform.system", return_value="Windows"),
            patch("shutil.which", return_value=None),
        ):
            cmd = ["nonexistent", "arg1"]
            result = prepare_command_for_windows(cmd)
            assert result == cmd


class TestGetWindowsSubprocessKwargs:
    """Test get_windows_subprocess_kwargs() function."""

    def test_non_windows_returns_empty(self):
        """On non-Windows platforms, should return empty dict."""
        with patch("platform.system", return_value="Linux"):
            result = get_windows_subprocess_kwargs()
            assert result == {}

    def test_non_windows_darwin_returns_empty(self):
        """On macOS, should return empty dict."""
        with patch("platform.system", return_value="Darwin"):
            result = get_windows_subprocess_kwargs(detach=True)
            assert result == {}

    @pytest.mark.skipif(
        platform.system() != "Windows",
        reason="Windows-specific test",
    )
    def test_windows_returns_kwargs(self):
        """On Windows, should return creationflags and startupinfo."""
        result = get_windows_subprocess_kwargs()
        assert "creationflags" in result
        assert "startupinfo" in result

    @pytest.mark.skipif(
        platform.system() != "Windows",
        reason="Windows-specific test",
    )
    def test_windows_detach_adds_flag(self):
        """On Windows with detach=True, should include DETACHED_PROCESS flag."""
        result_normal = get_windows_subprocess_kwargs(detach=False)
        result_detach = get_windows_subprocess_kwargs(detach=True)

        # Detach should have different (larger) creationflags
        assert result_detach["creationflags"] != result_normal["creationflags"]

    def test_windows_mocked_returns_kwargs(self):
        """Test Windows behavior with mocked platform."""
        # Create mock STARTUPINFO class
        mock_startupinfo_class = MagicMock()
        mock_startupinfo_instance = MagicMock()
        mock_startupinfo_instance.dwFlags = 0
        mock_startupinfo_class.return_value = mock_startupinfo_instance

        mock_subprocess = MagicMock()
        mock_subprocess.STARTUPINFO = mock_startupinfo_class
        mock_subprocess.STARTF_USESHOWWINDOW = 0x00000001
        mock_subprocess.SW_HIDE = 0

        with (
            patch("platform.system", return_value="Windows"),
            patch.dict("sys.modules", {"subprocess": mock_subprocess}),
        ):
            # Need to reimport to get fresh module with mocked subprocess
            import importlib

            import frago.compat

            importlib.reload(frago.compat)

            result = frago.compat.get_windows_subprocess_kwargs()

            # Should have creationflags with CREATE_NO_WINDOW
            assert "creationflags" in result
            assert result["creationflags"] == 0x08000000  # CREATE_NO_WINDOW

            detach_result = frago.compat.get_windows_subprocess_kwargs(detach=True)
            assert detach_result["creationflags"] == (0x08000000 | 0x00000200)
            assert not (detach_result["creationflags"] & 0x00000008)

            # Restore original module
            with patch("platform.system", return_value="Linux"):
                importlib.reload(frago.compat)


class TestStripWindowsDriveLeadingSlash:
    """Test strip_windows_drive_leading_slash() across Windows/UNC/MSYS/POSIX paths."""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("/C:/Users/11744", "C:/Users/11744"),
            ("/c:/Users/11744", "c:/Users/11744"),
            (r"/C:\Users\11744", r"C:\Users\11744"),
            ("/D:", "D:"),
            # Already valid Windows / UNC / MSYS / POSIX paths stay unchanged
            (r"C:\Users\11744", r"C:\Users\11744"),
            ("C:/Users/11744", "C:/Users/11744"),
            (r"\\host\share\dir", r"\\host\share\dir"),
            ("//host/share/dir", "//host/share/dir"),
            ("/c/Users/11744", "/c/Users/11744"),
            ("/Users/frago/repos/frago", "/Users/frago/repos/frago"),
            ("/tmp/c:foo", "/tmp/c:foo"),
            ("", ""),
        ],
    )
    def test_strip_cases(self, raw: str, expected: str):
        assert strip_windows_drive_leading_slash(raw) == expected


class TestFileUriToPath:
    """Test file_uri_to_path() for RFC 8089 Windows, UNC, MSYS, and POSIX URIs."""

    @pytest.mark.parametrize(
        ("uri", "expected"),
        [
            ("file:///C:/Users/11744", "C:/Users/11744"),
            ("FILE:///C:/Users/11744", "C:/Users/11744"),
            ("file:///C%3A/Users/11744", "C:/Users/11744"),
            ("file://localhost/C:/Users/11744", "C:/Users/11744"),
            ("file://C:/Users/11744", "C:/Users/11744"),
            ("file:///C:/Users/My%20Docs/%E4%B8%AD%E6%96%87", "C:/Users/My Docs/中文"),
            ("file://server/share/dir", "//server/share/dir"),
            ("file:///Users/frago/repos/frago", "/Users/frago/repos/frago"),
            ("file:///c/Users/11744", "/c/Users/11744"),
            # Non-file URIs returned verbatim
            (r"C:\Users\11744", r"C:\Users\11744"),
            ("/Users/frago", "/Users/frago"),
            ("", ""),
        ],
    )
    def test_uri_conversion(self, uri: str, expected: str):
        assert file_uri_to_path(uri) == expected


class TestCrossPlatformPathConsumers:
    """Verify every integrated consumer handles Windows drive paths without leading slash."""

    def test_agy_workspace_of(self):
        import json

        from frago.session.agy_store import _workspace_of

        assert _workspace_of(json.dumps(["file:///C:/Users/11744"])) == "C:/Users/11744"
        assert (
            _workspace_of(json.dumps(["file:///C%3A/Users/My%20Docs"]))
            == "C:/Users/My Docs"
        )
        assert _workspace_of(json.dumps(["file://host/share/proj"])) == "//host/share/proj"
        assert _workspace_of(json.dumps(["/C:/Users/11744"])) == "C:/Users/11744"
        assert _workspace_of(json.dumps(["file:///Users/frago"])) == "/Users/frago"
        assert _workspace_of(json.dumps(["file:///c/Users/11744"])) == "/c/Users/11744"

    def test_agy_bound_directory_heals_legacy_leading_slash(self, monkeypatch):
        from frago.session import agy_store

        monkeypatch.setattr(
            agy_store,
            "_load_bindings",
            lambda: {
                "h1": {
                    "agy_conversation_id": "conv-win",
                    "directory": "/C:/Users/11744",
                }
            },
        )
        assert agy_store.bound_directory("conv-win") == "C:/Users/11744"

    def test_store_normalize_directory_strips_leading_slash(self, monkeypatch):
        from frago.session import agy_store, codex_store, opencode_store

        seen: list[str] = []

        def fake_realpath(p: str) -> str:
            seen.append(p)
            return p

        monkeypatch.setattr("os.path.realpath", fake_realpath)
        for mod in (agy_store, codex_store, opencode_store):
            assert mod.normalize_directory("/C:/Users/11744") == "C:/Users/11744"
            assert mod.normalize_directory("/Users/frago") == "/Users/frago"
            assert mod.normalize_directory("/c/Users/11744") == "/c/Users/11744"
        assert "/C:/Users/11744" not in seen

    def test_session_send_fallback_cwd(self):
        from frago.server.services.session_send import _fallback_cwd

        assert _fallback_cwd("/C:/Users/11744") == "C:/Users/11744"
        assert _fallback_cwd(None, r"C:\Users\11744") == r"C:\Users\11744"
        assert _fallback_cwd("/Users/frago") == "/Users/frago"

    def test_tmux_session_windows_cd_strips_leading_slash(self, monkeypatch):
        from frago.agent_driver import tmux_session as ts
        from frago.agent_driver.driver import AgentDriver, PaneMatcher

        launched: list[list[str]] = []

        driver = AgentDriver(
            agent_type="agy",
            launch_command=lambda ctx: "agy --conversation test-id",
            ready_signal=PaneMatcher("ready", r"READY"),
            submit=lambda sess, text: None,
            done_signal=PaneMatcher("done", r"DONE"),
            extract=lambda before, after, prompt: after,
        )

        def fake_runner(argv: list[str]) -> str:
            if argv[:2] == ["tmux", "-V"]:
                return "tmux 3.4"
            if argv[:2] == ["tmux", "new-session"]:
                launched.append(argv)
            if argv[:2] == ["tmux", "capture-pane"]:
                return "READY"
            return ""

        monkeypatch.setattr(ts, "_WINDOWS", True)
        monkeypatch.setattr(ts, "_windows_posix_shell", lambda: None)
        sess = ts.TmuxAgentSession(
            session_id="test-win",
            driver=driver,
            cwd="/C:/Users/11744",
            runner=fake_runner,
        )
        assert sess.cwd == "C:/Users/11744"
        sess.open(ready_timeout_s=1.0)
        assert launched, "expected tmux new-session invocation"
        new_sess = launched[0]
        assert new_sess[-3:-1] == ["/bin/sh", "-c"]
        launch_body = new_sess[-1]
        assert "cd C:/Users/11744 &&" in launch_body
        assert "/C:/Users/11744" not in launch_body

    def test_image_commands_file_uri_windows_drive(self):
        from frago.cli.agent_friendly import BusinessError
        from frago.cli.image_commands import _resolve_image_source

        with pytest.raises(BusinessError) as exc_info:
            _resolve_image_source("file:///C:/Users/11744/nonexistent.png", 1)
        msg = str(exc_info.value)
        # Ensure parsed path was stripped to 'C:/Users/...' (not root '/C:/Users/...')
        assert "（解析路径：/C:/" not in msg
        assert "C:/Users/11744/nonexistent.png" in msg
