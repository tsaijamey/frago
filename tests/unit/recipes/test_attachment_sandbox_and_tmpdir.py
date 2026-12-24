"""Comprehensive security & regression tests for Track 2 Vulnerabilities 1 & 3.

Covers security acceptance baselines SEC-A01..A08, SEC-B01..B04, SEC-C01, SEC-C03,
and SEC-D01..D05 from 01_security_boundary_audit.md.
"""

from __future__ import annotations

import os
import platform
import shutil
import stat
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from frago.recipes import command_grants, isolation
from frago.recipes.attachment_security import (
    AttachmentSecurityError,
    pack_directory_safely,
    validate_controlled_file_path,
)
from frago.recipes.exceptions import RecipeValidationError
from frago.recipes.metadata import (
    RecipeMetadata,
    parse_metadata_file,
    read_file_input_names,
    validate_metadata,
)
from frago.recipes.runner import RecipeRunner, _resolve_controlled_readable_files
from frago.server.services import pa_outbox


@pytest.fixture
def fake_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr("pathlib.Path.home", lambda: home)
    monkeypatch.setenv("FRAGO_OUTBOX_DIR", str(tmp_path / "outbox"))
    monkeypatch.setenv("FRAGO_OUTBOX_STAGING_DIR", str(tmp_path / "staging"))
    monkeypatch.setenv("FRAGO_RUN_TMP_ROOT", str(tmp_path / "run_tmps"))
    return home


# =============================================================================
# A 组：单文件受控只读放行与敏感黑名单硬拦截（SEC-A01 .. SEC-A08）
# =============================================================================


class TestControlledSingleFileAndBlacklist:
    def test_sec_a01_normal_data_file_allowed(self, fake_home):
        doc = fake_home / ".frago" / "data" / "demo" / "report.html"
        doc.parent.mkdir(parents=True)
        doc.write_text("<h1>ok</h1>", encoding="utf-8")

        real = validate_controlled_file_path(doc, home=fake_home)
        assert real == doc.resolve()

        # Also passes Gate 1 (pa_outbox.append)
        recs = pa_outbox.append("feishu:oc_test", files=[str(doc)])
        assert len(recs) == 1
        assert recs[0]["path"] == str(doc.resolve())

    @pytest.mark.skipif(platform.system() != "Darwin", reason="macOS sandbox-exec kernel check")
    def test_sec_a01_and_a02_kernel_enforces_strict_single_file_readonly(self, fake_home, tmp_path):
        """SEC-A01 + SEC-A02: real macOS sandbox-exec allows reading ONLY the
        exact granted realpath, denies writing it, denies reading sibling files,
        denies listing parent directory, and denies symlink escape."""
        secret_dir = fake_home / ".frago" / "data" / "slot1"
        secret_dir.mkdir(parents=True)
        allowed = secret_dir / "allowed.txt"
        allowed.write_text("PUBLIC_PAYLOAD", encoding="utf-8")
        sibling = secret_dir / "sibling_secret.txt"
        sibling.write_text("TOP_SECRET", encoding="utf-8")
        sym = secret_dir / "link_to_sibling.txt"
        sym.symlink_to(sibling)

        land = tmp_path / "land"
        land.mkdir()
        run_tmp = isolation.create_run_tmpdir("sec-a02")
        try:
            view = isolation.view_for(
                "feishu_send_message",
                landing_spot=land,
                recipe_dir=None,
                readable_files=[allowed.resolve()],
                run_tmpdir=run_tmp,
            )
            assert view.sees(allowed.resolve())
            assert not view.may_write(allowed.resolve())
            assert not view.sees(sibling.resolve())

            probe = (
                "import os, sys\n"
                "allowed, sibling, parent, sym = sys.argv[1:5]\n"
                "def check(fn):\n"
                "    try:\n"
                "        r = fn()\n"
                "        return f'OK:{r}'\n"
                "    except PermissionError:\n"
                "        return 'DENIED'\n"
                "print('READ_ALLOWED=' + check(lambda: open(allowed).read().strip()))\n"
                "print('WRITE_ALLOWED=' + check(lambda: open(allowed, 'a').write('x')))\n"
                "print('READ_SIBLING=' + check(lambda: open(sibling).read()))\n"
                "print('LIST_PARENT=' + check(lambda: os.listdir(parent)))\n"
                "print('READ_SYMLINK=' + check(lambda: open(sym).read()))\n"
            )
            cmd, backend_name = isolation.wrap(
                [sys.executable, "-c", probe, str(allowed.resolve()), str(sibling.resolve()), str(secret_dir.resolve()), str(sym)],
                view,
                cwd=land,
            )
            assert backend_name == "sandbox-exec"
            env = dict(os.environ)
            isolation.apply_run_tmpdir_env(env, run_tmp)
            done = subprocess.run(cmd, cwd=land, env=env, capture_output=True, text=True)
            assert done.returncode == 0, done.stderr
            lines = dict(ln.split("=", 1) for ln in done.stdout.strip().splitlines())
            assert lines["READ_ALLOWED"] == "OK:PUBLIC_PAYLOAD"
            assert lines["WRITE_ALLOWED"] == "DENIED"
            assert lines["READ_SIBLING"] == "DENIED"
            assert lines["LIST_PARENT"] == "DENIED"
            assert lines["READ_SYMLINK"] == "DENIED"
        finally:
            isolation.cleanup_run_tmpdir(run_tmp)

    def test_sec_a03_single_file_symlink_escape_blocked_at_both_gates(self, fake_home):
        ssh_dir = fake_home / ".ssh"
        ssh_dir.mkdir()
        key_file = ssh_dir / "id_rsa"
        key_file.write_text("PRIVATE KEY", encoding="utf-8")

        profiles = fake_home / ".frago" / "profiles.json"
        profiles.parent.mkdir(parents=True, exist_ok=True)
        profiles.write_text("{}", encoding="utf-8")

        data_dir = fake_home / ".frago" / "data" / "demo"
        data_dir.mkdir(parents=True)
        fake_key = data_dir / "fake.txt"
        fake_key.symlink_to(key_file)
        fake_prof = data_dir / "prof.txt"
        fake_prof.symlink_to(profiles)

        for evil in (fake_key, fake_prof):
            with pytest.raises(AttachmentSecurityError) as exc_info:
                validate_controlled_file_path(evil, home=fake_home)
            assert exc_info.value.code == "SENSITIVE_PATH_BLOCKED"

            # Gate 1: pa_outbox.append
            with pytest.raises(AttachmentSecurityError):
                pa_outbox.append("feishu:oc_1", files=[str(evil)])

            # Gate 2: runner controlled file resolution
            with pytest.raises(RecipeValidationError):
                _resolve_controlled_readable_files(
                    "feishu_send_message", None, {}, explicit_readable_files=[evil]
                )

    def test_sec_a04_parent_dir_symlink_escape_blocked(self, fake_home):
        aws_dir = fake_home / ".aws"
        aws_dir.mkdir()
        creds = aws_dir / "credentials"
        creds.write_text("[default]\naws_secret_access_key=xxx", encoding="utf-8")

        data_dir = fake_home / ".frago" / "data" / "demo"
        data_dir.mkdir(parents=True)
        linkdir = data_dir / "linkdir"
        linkdir.symlink_to(aws_dir)

        with pytest.raises(AttachmentSecurityError) as exc_info:
            validate_controlled_file_path(linkdir / "credentials", home=fake_home)
        assert exc_info.value.code == "SENSITIVE_PATH_BLOCKED"

    def test_sec_a05_traversal_and_case_bypass_blocked(self, fake_home):
        prof = fake_home / ".frago" / "profiles.json"
        prof.parent.mkdir(parents=True, exist_ok=True)
        prof.write_text("{}", encoding="utf-8")
        ssh_key = fake_home / ".ssh" / "id_rsa"
        ssh_key.parent.mkdir(parents=True, exist_ok=True)
        ssh_key.write_text("secret", encoding="utf-8")

        # ../ traversal + mixed case spellings
        candidates = [
            f"{fake_home}/.frago/data/x/../../profiles.json",
            f"{fake_home}/.Frago/Profiles.JSON",
            f"{fake_home}/.SSH/id_rsa",
            f"{fake_home}/.AWS/credentials",
        ]
        for cand in candidates:
            with pytest.raises(AttachmentSecurityError) as exc_info:
                validate_controlled_file_path(cand, home=fake_home)
            assert exc_info.value.code == "SENSITIVE_PATH_BLOCKED", cand

    def test_sec_a06_sbpl_injection_and_control_chars_blocked(self, fake_home):
        evil_paths = [
            '/tmp/a.txt")\n(allow file-read*',
            "/tmp/a.txt\r(allow default)",
            "/tmp/a.txt\x00.pdf",
            "/tmp/bad\x07file.txt",
        ]
        for bad in evil_paths:
            with pytest.raises(AttachmentSecurityError) as exc_info:
                validate_controlled_file_path(bad, home=fake_home)
            assert exc_info.value.code == "UNSAFE_PATH_CHARS"

            with pytest.raises(ValueError):
                isolation._sbpl_quote(bad)

            with pytest.raises(ValueError):
                isolation.view_for("demo", landing_spot=None, recipe_dir=None, readable_files=[Path(bad)])

    @pytest.mark.parametrize(
        "rel_path",
        [
            ".frago/profiles.json",
            ".frago/recipes.local.json",
            ".frago/config.json",
            ".frago/identity.json",
            ".frago/secrets.json",
            ".frago/secrets/api.key",
            ".frago/auth.json",
            ".frago/bus_token",
            ".frago/certs/server.crt",
            ".frago/profiles/default/Cookies",
            ".frago/sessions/abc.jsonl",
            ".frago/outbox/feishu_oc_1.jsonl",
            ".frago/recipe-data/demo/grants.json",
            ".ssh/config",
            ".aws/credentials",
            ".gnupg/secring.gpg",
            ".kube/config",
            ".docker/config.json",
            ".azure/accessTokens.json",
            ".config/gcloud/credentials.db",
            ".config/gh/hosts.yml",
            ".claude/settings.json",
            ".codex/auth.json",
            ".opencode/auth.json",
            ".gemini/oauth_creds.json",
            "Library/Keychains/login.keychain-db",
            "Library/Cookies/Cookies.binarycookies",
            "Library/Application Support/Google/Chrome/Default/Cookies",
            ".netrc",
            ".npmrc",
            ".pypirc",
            ".git-credentials",
            ".bash_history",
            ".zsh_history",
            ".frago/data/proj/.env",
            ".frago/data/proj/.env.production",
            ".frago/data/proj/server.pem",
            ".frago/data/proj/private.key",
            ".frago/data/proj/cert.p12",
            ".frago/data/proj/id_ed25519",
            ".frago/data/proj/credentials.json",
            ".frago/data/proj/service-account-prod.json",
            ".frago/data/proj/secrets.yaml",
            ".frago/data/proj/.htpasswd",
        ],
    )
    def test_sec_a07_full_sensitive_blacklist_coverage(self, fake_home, rel_path):
        target = fake_home / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("sensitive", encoding="utf-8")

        with pytest.raises(AttachmentSecurityError) as exc_info:
            validate_controlled_file_path(target, home=fake_home)
        assert exc_info.value.code == "SENSITIVE_PATH_BLOCKED"

    def test_sec_a07_etc_passwd_blocked_and_benign_templates_allowed(self, fake_home):
        if Path("/etc/passwd").exists():
            with pytest.raises(AttachmentSecurityError) as exc_info:
                validate_controlled_file_path("/etc/passwd", home=fake_home)
            assert exc_info.value.code == "SENSITIVE_PATH_BLOCKED"

        data_dir = fake_home / ".frago" / "data" / "proj"
        data_dir.mkdir(parents=True)
        for ok_name in (".env.example", ".env.sample", ".env.template", "summary.md", "chart.png", "proposal.html"):
            p = data_dir / ok_name
            p.write_text("ok", encoding="utf-8")
            assert validate_controlled_file_path(p, home=fake_home) == p.resolve()

    def test_sec_a08_special_files_dangling_symlink_and_hardlink_blocked(self, fake_home):
        data_dir = fake_home / ".frago" / "data" / "spec"
        data_dir.mkdir(parents=True)

        # FIFO named pipe
        fifo = data_dir / "pipe.fifo"
        os.mkfifo(fifo)
        with pytest.raises(AttachmentSecurityError) as exc_info:
            validate_controlled_file_path(fifo, home=fake_home)
        assert exc_info.value.code == "SPECIAL_FILE_BLOCKED"

        # Dangling symlink
        dangling = data_dir / "dangling.txt"
        dangling.symlink_to(data_dir / "nonexistent_target.txt")
        with pytest.raises(AttachmentSecurityError) as exc_info:
            validate_controlled_file_path(dangling, home=fake_home)
        assert exc_info.value.code == "DANGLING_SYMLINK"

        # Directory rejected when allow_dir=False
        subdir = data_dir / "sub"
        subdir.mkdir()
        with pytest.raises(AttachmentSecurityError) as exc_info:
            validate_controlled_file_path(subdir, home=fake_home, allow_dir=False)
        assert exc_info.value.code == "DIRECTORY_NOT_ALLOWED"

        # Multi-hardlink regular file blocked
        orig = data_dir / "orig.txt"
        orig.write_text("hi", encoding="utf-8")
        hard = data_dir / "hard.txt"
        os.link(orig, hard)
        with pytest.raises(AttachmentSecurityError) as exc_info:
            validate_controlled_file_path(hard, home=fake_home)
        assert exc_info.value.code == "HARDLINK_BLOCKED"


# =============================================================================
# B 组：目录附件（kind="dir"）安全打包与清理（SEC-B01 .. SEC-B04）
# =============================================================================


class TestSafeDirectoryZipPacking:
    def test_sec_b01_dir_symlink_escape_rejected_and_cleaned(self, fake_home, tmp_path):
        ssh_key = fake_home / ".ssh" / "id_rsa"
        ssh_key.parent.mkdir(parents=True)
        ssh_key.write_text("SECRET_SSH_KEY", encoding="utf-8")

        bundle = fake_home / ".frago" / "data" / "bundle"
        bundle.mkdir(parents=True)
        (bundle / "note.txt").write_text("ok", encoding="utf-8")
        (bundle / "leak.txt").symlink_to(ssh_key)

        staging = tmp_path / "staging"
        with pytest.raises(AttachmentSecurityError) as exc_info:
            pack_directory_safely(bundle, home=fake_home, staging_root=staging)
        assert exc_info.value.code == "SYMLINK_IN_DIR_BLOCKED"
        assert list(staging.iterdir()) == []  # failed staging cleaned up

    def test_sec_b02_dir_with_embedded_sensitive_file_aborted(self, fake_home, tmp_path):
        bundle = fake_home / ".frago" / "data" / "bundle2"
        bundle.mkdir(parents=True)
        (bundle / "readme.md").write_text("hi", encoding="utf-8")
        (bundle / ".env").write_text("SECRET=1", encoding="utf-8")

        staging = tmp_path / "staging"
        with pytest.raises(AttachmentSecurityError) as exc_info:
            pack_directory_safely(bundle, home=fake_home, staging_root=staging)
        assert ".env" in str(exc_info.value)
        assert list(staging.iterdir()) == []

    def test_sec_b03_dir_limits_and_fifo_fast_fail(self, fake_home, tmp_path):
        staging = tmp_path / "staging"

        # File count cap
        many = fake_home / ".frago" / "data" / "many"
        many.mkdir(parents=True)
        for i in range(6):
            (many / f"f{i}.txt").write_text("x", encoding="utf-8")
        with pytest.raises(AttachmentSecurityError) as exc_info:
            pack_directory_safely(many, home=fake_home, staging_root=staging, max_files=5)
        assert exc_info.value.code == "DIR_FILE_COUNT_EXCEEDED"

        # Uncompressed size cap
        big = fake_home / ".frago" / "data" / "big"
        big.mkdir(parents=True)
        (big / "data.bin").write_bytes(b"a" * 2048)
        with pytest.raises(AttachmentSecurityError) as exc_info:
            pack_directory_safely(
                big, home=fake_home, staging_root=staging, max_uncompressed_bytes=1024
            )
        assert exc_info.value.code == "DIR_SIZE_EXCEEDED"

        # Compressed zip size cap
        with pytest.raises(AttachmentSecurityError) as exc_info:
            pack_directory_safely(
                big, home=fake_home, staging_root=staging, max_zip_bytes=10
            )
        assert exc_info.value.code == "DIR_ZIP_SIZE_EXCEEDED"

        # Depth cap
        deep = fake_home / ".frago" / "data" / "deep"
        cur = deep
        for i in range(4):
            cur = cur / f"d{i}"
        cur.mkdir(parents=True)
        (cur / "leaf.txt").write_text("x", encoding="utf-8")
        with pytest.raises(AttachmentSecurityError) as exc_info:
            pack_directory_safely(deep, home=fake_home, staging_root=staging, max_depth=2)
        assert exc_info.value.code == "DIR_DEPTH_EXCEEDED"

        # FIFO inside directory fails fast without hanging
        with_fifo = fake_home / ".frago" / "data" / "with_fifo"
        with_fifo.mkdir(parents=True)
        os.mkfifo(with_fifo / "hang.fifo")
        with pytest.raises(AttachmentSecurityError) as exc_info:
            pack_directory_safely(with_fifo, home=fake_home, staging_root=staging)
        assert exc_info.value.code == "SPECIAL_FILE_BLOCKED"

    def test_sec_b04_staging_permissions_and_cleanup_on_exception(self, fake_home, tmp_path, monkeypatch):
        from frago.server.services.task_lifecycle import TaskLifecycle

        bundle = fake_home / ".frago" / "data" / "good_dir"
        bundle.mkdir(parents=True)
        (bundle / "ok.txt").write_text("hello", encoding="utf-8")

        staging_root = tmp_path / "staging"
        staging_dir, zip_path = pack_directory_safely(
            bundle, home=fake_home, staging_root=staging_root
        )
        try:
            assert stat.S_IMODE(staging_dir.stat().st_mode) == 0o700
            assert zip_path.exists()
            with zipfile.ZipFile(zip_path) as zf:
                assert zf.namelist() == ["ok.txt"]
                assert zf.read("ok.txt") == b"hello"
        finally:
            shutil.rmtree(staging_dir, ignore_errors=True)

        # Verify TaskLifecycle.deliver cleans staging dir even when runner raises!
        monkeypatch.setenv("FRAGO_OUTBOX_STAGING_DIR", str(staging_root))
        seen_zips: list[Path] = []

        class _ExplodingRunner:
            def run(self, recipe, params=None, secret_profile=None, readable_files=None):  # noqa: ARG002
                if params and params.get("file_path"):
                    seen_zips.append(Path(params["file_path"]))
                    raise RuntimeError("Feishu API 500 timeout")
                return {"status": "ok"}

        import frago.recipes.runner as runner_mod

        monkeypatch.setattr(runner_mod, "RecipeRunner", _ExplodingRunner)
        monkeypatch.setattr(
            TaskLifecycle,
            "_resolve_channel_delivery",
            staticmethod(lambda _ch: ("feishu_send_message", None)),
        )
        res = TaskLifecycle().deliver(
            "feishu",
            {"text": "hi"},
            attachments=[{"kind": "dir", "path": str(bundle)}],
        )
        assert res["status"] == "error"
        assert len(seen_zips) == 1
        assert not seen_zips[0].exists()
        assert not seen_zips[0].parent.exists()


# =============================================================================
# C 组：声明式单文件入参最小化边界、0600 文件与特殊字符文件名（SEC-C01 / SEC-C03）
# =============================================================================


class TestDeclarativePathAccessAndEdgeFiles:
    def test_sec_c01_declarative_path_access_boundary(self, fake_home):
        doc = fake_home / ".frago" / "data" / "ok.pdf"
        doc.parent.mkdir(parents=True)
        doc.write_text("pdf-bytes", encoding="utf-8")

        declared_meta = RecipeMetadata(
            name="feishu_send_message",
            type="atomic",
            runtime="python",
            version="3.0.0",
            description="desc",
            use_cases=["send"],
            output_targets=["stdout"],
            inputs={
                "file_path": {"type": "string", "required": False, "path_access": "read_file"},
                "image_path": {"type": "string", "required": False, "path_access": "read_file"},
            },
        )
        validate_metadata(declared_meta)
        assert read_file_input_names(declared_meta) == ("file_path", "image_path")

        # 1. Declared recipe + owner run -> single-file read grant
        granted = _resolve_controlled_readable_files(
            "feishu_send_message", declared_meta, {"file_path": str(doc)}
        )
        assert granted == [doc.resolve()]

        # 2. Undeclared recipe with same param name -> NO grant
        undeclared_meta = RecipeMetadata(
            name="random_recipe",
            type="atomic",
            runtime="python",
            version="1.0.0",
            description="desc",
            use_cases=["x"],
            output_targets=["stdout"],
            inputs={"file_path": {"type": "string", "required": False}},
        )
        assert read_file_input_names(undeclared_meta) == ()
        assert (
            _resolve_controlled_readable_files(
                "random_recipe", undeclared_meta, {"file_path": str(doc)}
            )
            == []
        )

        # 3. Visitor run -> NEVER gets declarative local file read grant
        class _VisitorCtx:
            is_visitor = True

        assert (
            _resolve_controlled_readable_files(
                "feishu_send_message",
                declared_meta,
                {"file_path": str(doc)},
                ctx=_VisitorCtx(),  # type: ignore[arg-type]
            )
            == []
        )

        # 4. Invalid path_access value rejected by validate_metadata
        bad_meta = RecipeMetadata(
            name="bad_recipe",
            type="atomic",
            runtime="python",
            version="1.0.0",
            description="desc",
            use_cases=["x"],
            output_targets=["stdout"],
            inputs={"dir_path": {"type": "string", "required": False, "path_access": "read_dir"}},
        )
        with pytest.raises(RecipeValidationError):
            validate_metadata(bad_meta)

        # 5. Bundled feishu_send_message/recipe.md declares path_access: read_file
        bundled_md = (
            Path(__file__).resolve().parents[3]
            / "src"
            / "frago"
            / "resources"
            / "recipes"
            / "atomic"
            / "system"
            / "feishu_send_message"
            / "recipe.md"
        )
        parsed = parse_metadata_file(bundled_md)
        assert set(read_file_input_names(parsed)) == {
            "file_path",
            "image_path",
            "inline_images",
            "audio_path",
        }

    @pytest.mark.skipif(platform.system() != "Darwin", reason="macOS sandbox-exec kernel check")
    def test_sec_c03_mode_0600_and_special_filename_chars(self, fake_home, tmp_path):
        data_dir = fake_home / ".frago" / "data" / "special"
        data_dir.mkdir(parents=True)
        special_file = data_dir / '方案 (终版 "1") & 报价.pdf'
        special_file.write_text("SPECIAL_OK", encoding="utf-8")
        os.chmod(special_file, 0o600)

        land = tmp_path / "land"
        land.mkdir()
        run_tmp = isolation.create_run_tmpdir("sec-c03")
        try:
            real = validate_controlled_file_path(special_file, home=fake_home)
            view = isolation.view_for(
                "feishu_send_message",
                landing_spot=land,
                recipe_dir=None,
                readable_files=[real],
                run_tmpdir=run_tmp,
            )
            cmd, _ = isolation.wrap(
                [sys.executable, "-c", "import sys; print(open(sys.argv[1]).read())", str(real)],
                view,
                cwd=land,
            )
            env = dict(os.environ)
            isolation.apply_run_tmpdir_env(env, run_tmp)
            done = subprocess.run(cmd, cwd=land, env=env, capture_output=True, text=True)
            assert done.returncode == 0, done.stderr
            assert done.stdout.strip() == "SPECIAL_OK"
        finally:
            isolation.cleanup_run_tmpdir(run_tmp)


# =============================================================================
# D 组：每运行私有 TMPDIR 与全局 /tmp 彻底收紧（SEC-D01 .. SEC-D05）
# =============================================================================


class TestPrivatePerRunTmpdirAndGlobalTmpLockdown:
    def test_interpreter_writable_excludes_all_global_temp_dirs(self, monkeypatch):
        monkeypatch.setenv("TMPDIR", "/private/var/folders/test/T")
        writable = isolation._interpreter_writable()
        for forbidden in (
            Path("/tmp"),
            Path("/private/tmp"),
            Path("/var/tmp"),
            Path("/private/var/tmp"),
            Path("/private/var/folders/test/T"),
        ):
            assert forbidden not in writable

    @pytest.mark.skipif(platform.system() != "Darwin", reason="macOS sandbox-exec kernel check")
    def test_sec_d01_macos_blocks_global_tmp_vartmp_and_host_tmpdir(self, fake_home, tmp_path):
        """SEC-D01: probe files placed in /tmp, /var/tmp, and host $TMPDIR must
        all be unreadable/unwritable inside the sandbox while private run_tmpdir works."""
        host_tmpdir = os.environ.get("TMPDIR") or ""
        probe_files: list[Path] = []
        probe_name = f"frago-sec-d01-probe-{os.getpid()}.txt"

        for root_str in ("/tmp", "/var/tmp", host_tmpdir):
            if not root_str:
                continue
            root_p = Path(root_str)
            if root_p.is_dir():
                pf = root_p / probe_name
                pf.write_text("HOST_TMP_SECRET", encoding="utf-8")
                probe_files.append(pf)

        land = tmp_path / "land"
        land.mkdir()
        run_tmp = isolation.create_run_tmpdir("sec-d01")
        try:
            view = isolation.view_for(
                "demo",
                landing_spot=land,
                recipe_dir=None,
                run_tmpdir=run_tmp,
            )
            script = (
                "import os, sys, tempfile\n"
                "probes = sys.argv[1:]\n"
                "for p in probes:\n"
                "    for mode in ('r', 'a'):\n"
                "        try:\n"
                "            with open(p, mode) as fh:\n"
                "                if mode == 'r': fh.read()\n"
                "                else: fh.write('x')\n"
                "            print(f'LEAK:{mode}:{p}')\n"
                "        except PermissionError:\n"
                "            print(f'DENIED:{mode}:{p}')\n"
                "td = tempfile.gettempdir()\n"
                "with tempfile.NamedTemporaryFile(mode='w', delete=False) as tf:\n"
                "    tf.write('private-ok')\n"
                "    name = tf.name\n"
                "print('TEMPDIR=' + td)\n"
                "print('PRIVATE_RW=' + open(name).read())\n"
            )
            cmd, _ = isolation.wrap(
                [sys.executable, "-c", script, *[str(p) for p in probe_files]],
                view,
                cwd=land,
            )
            env = dict(os.environ)
            isolation.apply_run_tmpdir_env(env, run_tmp)
            done = subprocess.run(cmd, cwd=land, env=env, capture_output=True, text=True)
            assert done.returncode == 0, done.stderr
            assert "LEAK:" not in done.stdout, done.stdout
            for p in probe_files:
                assert f"DENIED:r:{p}" in done.stdout
                assert f"DENIED:a:{p}" in done.stdout
            assert f"TEMPDIR={run_tmp}" in done.stdout
            assert "PRIVATE_RW=private-ok" in done.stdout
        finally:
            isolation.cleanup_run_tmpdir(run_tmp)
            for pf in probe_files:
                pf.unlink(missing_ok=True)

    def test_sec_d02_linux_bwrap_never_binds_host_tmp_or_vartmp(self, tmp_path):
        """SEC-D02: bwrap argv must never contain --bind-try /tmp /tmp or
        --bind-try /var/tmp /var/tmp, and must mount private tmp/var/tmp."""
        run_tmp = tmp_path / "run_tmp_linux"
        run_tmp.mkdir()
        granted_file = tmp_path / "data" / "report.pdf"
        granted_file.parent.mkdir()
        granted_file.write_text("pdf", encoding="utf-8")

        # Even if a caller manually injects /tmp and /var/tmp into writable,
        # Bubblewrap.FURNISHED must refuse to bind-mount host /tmp over private space.
        view = isolation.View(
            writable=(tmp_path / "land", run_tmp, Path("/tmp"), Path("/var/tmp")),
            readable=(Path("/usr"), Path("/etc")),
            readable_files=(granted_file.resolve(),),
            run_tmpdir=run_tmp,
        )
        argv = isolation.Bubblewrap().wrap(["python3", "x.py"], view, cwd=tmp_path / "land")
        triples = list(zip(argv, argv[1:], argv[2:], strict=False))
        assert ("--bind-try", "/tmp", "/tmp") not in triples
        assert ("--bind-try", "/var/tmp", "/var/tmp") not in triples
        assert ("--bind", str(run_tmp), "/tmp") in triples
        assert ("--bind", str(run_tmp), "/var/tmp") in triples
        assert ("--ro-bind-try", str(granted_file.resolve()), str(granted_file.resolve())) in triples

        # When run_tmpdir is None, uses --tmpfs /tmp and --tmpfs /var/tmp
        argv_no_tmp = isolation.Bubblewrap().wrap(["true"], isolation.View(), cwd=None)
        pairs = list(zip(argv_no_tmp, argv_no_tmp[1:], strict=False))
        assert ("--tmpfs", "/tmp") in pairs
        assert ("--tmpfs", "/var/tmp") in pairs

    @pytest.mark.skipif(platform.system() != "Darwin", reason="macOS sandbox-exec kernel check")
    def test_sec_d03_per_run_tmpdir_cross_run_isolation_and_cleanup(self, fake_home, tmp_path):
        """SEC-D03: Run A cannot read Run B's private TMPDIR; cleanup runs on exit."""
        run_a = isolation.create_run_tmpdir("run-a")
        run_b = isolation.create_run_tmpdir("run-b")
        try:
            assert run_a != run_b
            (run_b / "secret_b.txt").write_text("ONLY_FOR_B", encoding="utf-8")

            land = tmp_path / "land"
            land.mkdir()
            view_a = isolation.view_for("demo", landing_spot=land, recipe_dir=None, run_tmpdir=run_a)
            script = (
                "import sys\n"
                "try:\n"
                "    open(sys.argv[1]).read()\n"
                "    print('CROSS_LEAK')\n"
                "except PermissionError:\n"
                "    print('ISOLATED')\n"
            )
            cmd, _ = isolation.wrap(
                [sys.executable, "-c", script, str(run_b / "secret_b.txt")],
                view_a,
                cwd=land,
            )
            env = dict(os.environ)
            isolation.apply_run_tmpdir_env(env, run_a)
            done = subprocess.run(cmd, cwd=land, env=env, capture_output=True, text=True)
            assert done.returncode == 0, done.stderr
            assert done.stdout.strip() == "ISOLATED"
        finally:
            isolation.cleanup_run_tmpdir(run_a)
            isolation.cleanup_run_tmpdir(run_b)
        assert not run_a.exists()
        assert not run_b.exists()

    def test_sec_d03_runner_cleans_run_tmpdir_on_failure(self, fake_home, tmp_path, monkeypatch):
        """Verify RecipeRunner._run_with_execution deletes run_tmpdir even on exception."""
        created_tmps: list[Path] = []
        orig_create = isolation.create_run_tmpdir

        def spy_create(run_id: str = "run") -> Path:
            p = orig_create(run_id)
            created_tmps.append(p)
            return p

        monkeypatch.setattr(isolation, "create_run_tmpdir", spy_create)

        class _FakeMeta:
            runtime = "python"

        class _FakeRecipe:
            metadata = _FakeMeta()

        runner = RecipeRunner.__new__(RecipeRunner)

        def boom(*_args, **_kwargs):
            assert created_tmps and created_tmps[-1].exists()
            raise RuntimeError("simulated crash")

        monkeypatch.setattr(runner, "_run_with_execution_inner", boom)
        with pytest.raises(RuntimeError, match="simulated crash"):
            runner._run_with_execution("exec-crash-1", "demo", _FakeRecipe(), {}, {})
        assert len(created_tmps) == 1
        assert not created_tmps[0].exists()

    @pytest.mark.skipif(platform.system() != "Darwin", reason="macOS sandbox-exec tool compat test")
    def test_sec_d04_core_tools_compatible_with_private_tmpdir(self, tmp_path):
        """SEC-D04: python3 (tempfile), uv run, curl, and ffmpeg (if installed)
        work cleanly inside the new sandbox without global /tmp access."""
        (Path.home() / ".cache" / "uv").mkdir(parents=True, exist_ok=True)
        land = tmp_path / "land"
        land.mkdir()
        run_tmp = isolation.create_run_tmpdir("sec-d04")
        try:
            view = isolation.view_for("demo", landing_spot=land, recipe_dir=None, run_tmpdir=run_tmp)
            env = dict(os.environ)
            isolation.apply_run_tmpdir_env(env, run_tmp)

            # 1. python3 tempfile
            cmd_py, _ = isolation.wrap(
                [sys.executable, "-c", "import tempfile; p=tempfile.NamedTemporaryFile(delete=False); p.write(b'ok'); print(p.name)"],
                view,
                cwd=land,
            )
            res_py = subprocess.run(cmd_py, cwd=land, env=env, capture_output=True, text=True)
            assert res_py.returncode == 0, res_py.stderr
            assert str(run_tmp) in res_py.stdout

            # 2. uv run (use current interpreter to stay offline & deterministic)
            uv_bin = shutil.which("uv")
            if uv_bin:
                cmd_uv, _ = isolation.wrap(
                    [
                        uv_bin,
                        "run",
                        "--no-project",
                        "--python",
                        sys.executable,
                        "--",
                        "python",
                        "-c",
                        "import tempfile; print(tempfile.gettempdir())",
                    ],
                    view,
                    cwd=land,
                )
                res_uv = subprocess.run(cmd_uv, cwd=land, env=env, capture_output=True, text=True)
                assert res_uv.returncode == 0, res_uv.stderr
                assert str(run_tmp) in res_uv.stdout

            # 3. curl --version
            curl_bin = shutil.which("curl")
            if curl_bin:
                cmd_curl, _ = isolation.wrap([curl_bin, "--version"], view, cwd=land)
                res_curl = subprocess.run(cmd_curl, cwd=land, env=env, capture_output=True, text=True)
                assert res_curl.returncode == 0, res_curl.stderr

            # 4. ffmpeg synthetic test frame into private TMPDIR
            ffmpeg_bin = shutil.which("ffmpeg")
            if ffmpeg_bin:
                out_img = run_tmp / "frame.png"
                cmd_ff, _ = isolation.wrap(
                    [ffmpeg_bin, "-y", "-f", "lavfi", "-i", "color=c=blue:s=16x16:d=0.1", "-frames:v", "1", str(out_img)],
                    view,
                    cwd=land,
                )
                res_ff = subprocess.run(cmd_ff, cwd=land, env=env, capture_output=True, text=True)
                assert res_ff.returncode == 0, res_ff.stderr
                assert out_img.exists() and out_img.stat().st_size > 0
        finally:
            isolation.cleanup_run_tmpdir(run_tmp)

    def test_sec_d05_command_grants_blocks_global_tmp_roots_but_allows_named_subdir(
        self, fake_home, tmp_path, monkeypatch
    ):
        """SEC-D05: command_grants.screen drops /tmp, /private/tmp, /var/tmp,
        and host $TMPDIR root, while keeping specific named subdirs like tmux-502."""
        fake_host_tmp = tmp_path / "host_tmpdir"
        fake_host_tmp.mkdir()
        named_subdir = fake_host_tmp / "tmux-502"
        named_subdir.mkdir()
        monkeypatch.setenv("TMPDIR", str(fake_host_tmp))

        candidates = [
            {"path": "/tmp", "why": "global"},
            {"path": "/var/tmp", "why": "global"},
            {"path": str(fake_host_tmp), "why": "host tmpdir root"},
            {"path": str(named_subdir), "why": "tmux socket subdir"},
        ]
        if Path("/private/tmp").exists():
            candidates.append({"path": "/private/tmp", "why": "global private tmp"})

        kept, dropped = command_grants.screen(candidates, home=fake_home)
        kept_paths = {item["path"] for item in kept}
        dropped_paths = {item["path"] for item in dropped}

        assert str(named_subdir) in kept_paths
        assert "/tmp" in dropped_paths
        assert "/var/tmp" in dropped_paths
        assert str(fake_host_tmp) in dropped_paths
        if Path("/private/tmp").exists():
            assert "/private/tmp" in dropped_paths
