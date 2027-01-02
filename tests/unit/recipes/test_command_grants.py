"""Outside commands a recipe declares, and what this machine lets each one see.

CoreAgent is never called here. What is tested is everything around it: when it
is asked, what is done with its answer, where the answer is kept, and what a run
gets from it. ``audit`` itself is replaced wherever a question would be asked.
"""

import json

import pytest

from frago.recipes import command_grants, isolation
from frago.recipes.app_state import GRANTS_FILE, grants_path
from frago.recipes.exceptions import RecipeValidationError
from frago.recipes.metadata import RecipeMetadata, validate_metadata


@pytest.fixture
def machine(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr("pathlib.Path.home", lambda: home)
    # The interpreter's scratch is writable for every run, and tmp_path lives
    # inside it; point it elsewhere so "not writable" means what it says.
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(isolation, "_interpreter_writable", lambda: [scratch])
    # Confined, whatever this test machine has installed.
    monkeypatch.setattr(command_grants, "_confined", lambda: True)
    # Isolate host PATH binaries so host container tools don't leak into unit assertions.
    monkeypatch.setattr(command_grants.shutil, "which", lambda _cmd: None)
    return home


@pytest.fixture
def recipe(tmp_path):
    code = tmp_path / "code"
    code.mkdir()
    (code / "recipe.py").write_text(
        'import subprocess\n'
        'GH = "gh"\n'
        'def fetch():\n'
        '    return subprocess.run([GH, "api", "graphql"])\n'
        '# a ghost is not gh-like\n'
    )
    (code / "test_recipe.py").write_text('run(["gh", "auth", "status"])\n')
    return code


def answer(paths, verdict="allow", reason="只读，只查公开数据", *, executable="", machine=None):
    def fake(recipe_name, recipe_dir, command, lines):
        return {
            "fingerprint": command_grants.fingerprint(command, recipe_dir),
            "verdict": verdict,
            "executable": executable,
            "paths": [{"path": str(p), "why": "配置"} for p in paths],
            "dropped": [],
            "reason": reason,
            "audited_at": "2026-09-18T00:00:00Z",
            "auditor": {"role": "coreagent", "profile": "x", "model": "m"},
            "machine": command_grants._current_machine() if machine is None else machine,
        }
    return fake


def never_asked(*_args, **_kwargs):
    raise AssertionError("CoreAgent was asked when the record should have answered")


class TestWhatTheRecipeSaysAboutTheCommand:
    def test_only_lines_naming_the_command_as_a_word(self, recipe):
        lines = [line for _, _, line in command_grants.mentions(recipe, "gh")]
        assert 'GH = "gh"' in lines
        assert not any("ghost" in line for line in lines)

    def test_the_recipes_own_tests_are_not_what_runs(self, recipe):
        files = {rel for rel, _, _ in command_grants.mentions(recipe, "gh")}
        assert files == {"recipe.py"}

    def test_a_call_that_does_not_spell_the_name_is_still_covered(self, recipe):
        """``github_star_watch`` starts gh as ``[self._gh_path(), "api", …]``.
        Changing what follows must be asked about again."""
        before = command_grants.fingerprint("gh", recipe)
        script = recipe / "recipe.py"
        script.write_text(script.read_text().replace('"api", "graphql"', '"repo", "delete"'))
        assert command_grants.fingerprint("gh", recipe) != before

    def test_editing_its_own_tests_does_not_send_it_back(self, recipe):
        before = command_grants.fingerprint("gh", recipe)
        (recipe / "test_recipe.py").write_text("# rewritten\n")
        assert command_grants.fingerprint("gh", recipe) == before


class TestWhereTheRecordLives:
    def test_beside_the_recipes_machine_level_data(self, machine):
        assert grants_path("demo") == machine / ".frago" / "recipe-data" / "demo" / GRANTS_FILE

    def test_an_empty_record_is_laid_down_where_the_tree_exists(self, machine):
        tree = machine / ".frago" / "recipe-data" / "demo"
        tree.mkdir(parents=True)
        command_grants.seal("demo")
        assert json.loads(grants_path("demo").read_text())["commands"] == {}

    def test_no_tree_is_created_just_to_hold_one(self, machine):
        command_grants.seal("demo")
        assert not (machine / ".frago" / "recipe-data" / "demo").exists()

    def test_an_existing_record_is_not_touched(self, machine):
        path = grants_path("demo")
        path.parent.mkdir(parents=True)
        path.write_text('{"commands": {"gh": {}}}')
        command_grants.seal("demo")
        assert json.loads(path.read_text()) == {"commands": {"gh": {}}}


class TestWhatARunGets:
    def test_nothing_declared_nothing_asked(self, machine, recipe, monkeypatch):
        monkeypatch.setattr(command_grants, "audit", never_asked)
        assert command_grants.for_run("demo", recipe, []) == ({}, "")

    def test_nothing_confined_nothing_asked(self, machine, recipe, monkeypatch):
        """Isolation off, or Windows: a command already sees everything."""
        monkeypatch.setattr(command_grants, "_confined", lambda: False)
        monkeypatch.setattr(command_grants, "audit", never_asked)
        assert command_grants.for_run("demo", recipe, ["gh"]) == ({}, "")

    def test_the_first_run_asks_and_records(self, machine, recipe, monkeypatch):
        config = machine / ".config" / "gh"
        monkeypatch.setattr(command_grants, "audit", answer([config]))
        granted, refusal = command_grants.for_run("demo", recipe, ["gh"])
        assert refusal == ""
        assert granted == {"gh": [config]}
        record = json.loads(grants_path("demo").read_text())
        assert record["commands"]["gh"]["verdict"] == "allow"

    def test_the_next_run_reads_the_record_and_asks_nothing(self, machine, recipe, monkeypatch):
        config = machine / ".config" / "gh"
        monkeypatch.setattr(command_grants, "audit", answer([config]))
        command_grants.for_run("demo", recipe, ["gh"])
        monkeypatch.setattr(command_grants, "audit", never_asked)
        granted, refusal = command_grants.for_run("demo", recipe, ["gh"])
        assert (granted, refusal) == ({"gh": [config]}, "")

    def test_changed_code_is_asked_about_again_and_the_old_answer_kept(
        self, machine, recipe, monkeypatch
    ):
        monkeypatch.setattr(command_grants, "audit", answer([machine / "a"]))
        command_grants.for_run("demo", recipe, ["gh"])
        script = recipe / "recipe.py"
        script.write_text(script.read_text().replace('"api"', '"repo", "delete"'))
        monkeypatch.setattr(command_grants, "audit", answer([machine / "b"]))
        granted, _ = command_grants.for_run("demo", recipe, ["gh"])
        assert granted == {"gh": [machine / "b"]}
        entry = json.loads(grants_path("demo").read_text())["commands"]["gh"]
        assert entry["earlier"][0]["paths"][0]["path"] == str(machine / "a")

    def test_a_command_that_was_not_allowed_refuses_the_run(self, machine, recipe, monkeypatch):
        monkeypatch.setattr(command_grants, "audit",
                            answer([], verdict="deny", reason="它会删仓库"))
        granted, refusal = command_grants.for_run("demo", recipe, ["gh"])
        assert granted == {}
        assert "它会删仓库" in refusal
        assert str(grants_path("demo")) in refusal

    def test_a_failed_audit_refuses_and_records_nothing(self, machine, recipe, monkeypatch):
        def broken(*_args):
            raise command_grants.AuditFailed("没有绑定连接")
        monkeypatch.setattr(command_grants, "audit", broken)
        granted, refusal = command_grants.for_run("demo", recipe, ["gh"])
        assert granted == {}
        assert "没有绑定连接" in refusal
        assert not grants_path("demo").exists()

    def test_the_door_that_must_not_block_does_not_ask(self, machine, recipe, monkeypatch):
        monkeypatch.setattr(command_grants, "audit", never_asked)
        granted, refusal = command_grants.for_run("demo", recipe, ["gh"], may_audit=False)
        assert granted == {}
        assert "frago recipe run demo" in refusal

    def test_deleting_an_entry_revokes_it(self, machine, recipe, monkeypatch):
        monkeypatch.setattr(command_grants, "audit", answer([machine / "a"]))
        command_grants.for_run("demo", recipe, ["gh"])
        path = grants_path("demo")
        record = json.loads(path.read_text())
        del record["commands"]["gh"]
        path.write_text(json.dumps(record))
        asked = []
        monkeypatch.setattr(command_grants, "audit",
                            lambda *a: asked.append(1) or answer([machine / "a"])(*a))
        command_grants.for_run("demo", recipe, ["gh"])
        assert asked == [1]

    @pytest.mark.parametrize("bad", ["/usr/bin/gh", "frago", "gh api"])
    def test_a_name_that_is_not_a_command_is_refused_not_audited(
        self, machine, recipe, monkeypatch, bad
    ):
        monkeypatch.setattr(command_grants, "audit", never_asked)
        granted, refusal = command_grants.for_run("demo", recipe, [bad])
        assert granted == {} and repr(bad) in refusal
        _, notes = command_grants.recorded("demo", recipe, [bad])
        assert notes == []  # validate's own error says it; no "will be audited" beside it

    def test_validate_reads_the_record_and_never_asks(self, machine, recipe, monkeypatch):
        monkeypatch.setattr(command_grants, "audit", never_asked)
        granted, notes = command_grants.recorded("demo", recipe, ["gh"])
        assert granted == {}
        assert notes and "还没审计过" in notes[0]


class TestWhatIsNeverHandedOver:
    """The model is told these rules. This is the half that holds when it did
    not follow them."""

    def test_a_commands_own_directory_is_kept(self, machine):
        config = machine / ".config" / "gh"
        config.mkdir(parents=True)
        kept, dropped = command_grants.screen([{"path": str(config), "why": "x"}], home=machine)
        assert [one["path"] for one in kept] == [str(config)] and not dropped

    @pytest.mark.parametrize("where", ["", ".frago", ".frago/users", ".ssh", ".aws"])
    def test_home_and_the_places_that_are_never_a_commands_own(self, machine, where):
        target = machine / where if where else machine
        target.mkdir(parents=True, exist_ok=True)
        kept, dropped = command_grants.screen([{"path": str(target)}], home=machine)
        assert not kept and dropped

    def test_anything_holding_frago_inside_it(self, machine):
        (machine / ".frago").mkdir()
        kept, _ = command_grants.screen([{"path": str(machine.parent)}], home=machine)
        assert not kept

    def test_a_path_that_is_not_there(self, machine):
        kept, dropped = command_grants.screen([{"path": str(machine / "nope")}], home=machine)
        assert not kept and "不存在" in dropped[0]["why"]

    def test_a_relative_path(self, machine):
        kept, dropped = command_grants.screen([{"path": ".config/gh"}], home=machine)
        assert not kept and dropped


class TestReadingTheAnswer:
    def test_a_fenced_object(self):
        text = '看过了。\n```json\n{"verdict": "allow", "paths": []}\n```'
        assert command_grants._last_json(text)["verdict"] == "allow"

    def test_a_bare_object_after_prose(self):
        text = '结论如下 {"verdict": "deny", "paths": [], "reason": "查不清"}'
        assert command_grants._last_json(text)["reason"] == "查不清"

    def test_no_object(self):
        assert command_grants._last_json("我觉得可以") is None


class TestTheDeclaration:
    def meta(self, commands):
        return RecipeMetadata(
            name="demo", type="atomic", runtime="python", version="1.0.0",
            description="d", use_cases=["u"], output_targets=["stdout"],
            uses_commands=commands,
        )

    def test_command_names_pass(self):
        validate_metadata(self.meta(["gh", "yt-dlp", "ffmpeg"]))

    @pytest.mark.parametrize("bad", ["/opt/homebrew/bin/gh", "gh api", "~/bin/x", ""])
    def test_a_path_or_a_command_line_is_refused(self, bad):
        with pytest.raises(RecipeValidationError):
            validate_metadata(self.meta([bad]))

    def test_frago_itself_points_at_its_own_declaration(self):
        with pytest.raises(RecipeValidationError) as err:
            validate_metadata(self.meta(["frago"]))
        assert "uses_frago_cli" in str(err.value)


class TestTheViewItBecomes:
    def test_granted_directories_are_readable_and_not_writable(self, machine):
        config = machine / ".config" / "gh"
        config.mkdir(parents=True)
        view = isolation.view_for("demo", landing_spot=None, recipe_dir=None,
                                  granted={"gh": [config]})
        assert view.sees(config) and not view.may_write(config)
        assert "gh" in view.because[str(config)]

    def test_the_record_is_readable_and_never_writable_by_the_recipe(self, machine):
        view = isolation.view_for("demo", landing_spot=None, recipe_dir=None)
        record = machine / ".frago" / "recipe-data" / "demo" / GRANTS_FILE
        assert view.sees(record)
        assert not view.may_write(record)
        # The tree around it stays the recipe's own.
        assert view.may_write(record.parent / "cache.json")

    def test_a_refusal_stops_the_run_at_wrap(self):
        with pytest.raises(isolation.NotGranted):
            isolation.wrap(["true"], isolation.View(refusal="不许"))


class TestWhatTheCommandWorksOn:
    """``du`` has no config; what it needs is what the recipe hands it to
    measure, and ``mv`` needs to write where it moves things. Measured
    2026-09-18: allowed with nothing handed over, neither could do its job."""

    def two_levels(self, machine):
        caches = machine / "Library" / "Caches"
        trash = machine / ".Trash"
        caches.mkdir(parents=True)
        trash.mkdir()

        def fake(recipe_name, recipe_dir, command, lines):
            entry = answer([])(recipe_name, recipe_dir, command, lines)
            entry["paths"] = [
                {"path": str(caches), "why": "统计并挪走缓存", "access": "write"},
                {"path": str(trash), "why": "挪进废纸篓", "access": "write"},
                {"path": str(machine / ".config" / "mv"), "why": "配置", "access": "read"},
            ]
            return entry
        (machine / ".config" / "mv").mkdir(parents=True)
        return caches, trash, fake

    def test_screen_keeps_the_level_and_reads_anything_else_as_read(self, machine):
        target = machine / "Library" / "Caches"
        target.mkdir(parents=True)
        kept, _ = command_grants.screen([
            {"path": str(target), "access": "write"},
            {"path": str(target), "access": "everything"},
            {"path": str(target)},
        ], home=machine)
        assert [one["access"] for one in kept] == ["write", "read", "read"]

    @pytest.mark.parametrize("where", [".frago", ".ssh", "Library/Keychains"])
    def test_writing_is_screened_like_reading(self, machine, where):
        target = machine / where
        target.mkdir(parents=True)
        kept, dropped = command_grants.screen([{"path": str(target), "access": "write"}],
                                              home=machine)
        assert not kept and dropped

    def test_a_run_reads_one_half_and_writes_the_other(self, machine, recipe, monkeypatch):
        caches, trash, fake = self.two_levels(machine)
        monkeypatch.setattr(command_grants, "audit", fake)
        granted, refusal = command_grants.for_run("demo", recipe, ["mv"])
        assert refusal == ""
        assert granted == {"mv": [machine / ".config" / "mv"]}
        assert command_grants.writable("demo", recipe, ["mv"]) == {"mv": [caches, trash]}

    def test_writing_follows_the_code_it_was_judged_on(self, machine, recipe, monkeypatch):
        _, _, fake = self.two_levels(machine)
        monkeypatch.setattr(command_grants, "audit", fake)
        command_grants.for_run("demo", recipe, ["mv"])
        script = recipe / "recipe.py"
        script.write_text(script.read_text() + "\n# changed\n")
        assert command_grants.writable("demo", recipe, ["mv"]) == {}

    def test_an_answer_recorded_before_levels_existed_reads_as_read(
        self, machine, recipe, monkeypatch
    ):
        config = machine / ".config" / "gh"
        monkeypatch.setattr(command_grants, "audit", answer([config]))
        command_grants.for_run("demo", recipe, ["gh"])
        path = grants_path("demo")
        record = json.loads(path.read_text())
        for one in record["commands"]["gh"]["paths"]:
            one.pop("access", None)
        path.write_text(json.dumps(record))
        monkeypatch.setattr(command_grants, "audit", never_asked)
        assert command_grants.for_run("demo", recipe, ["gh"]) == ({"gh": [config]}, "")
        assert command_grants.writable("demo", recipe, ["gh"]) == {}

    def test_nothing_confined_nothing_writable(self, machine, recipe, monkeypatch):
        monkeypatch.setattr(command_grants, "_confined", lambda: False)
        assert command_grants.writable("demo", recipe, ["mv"]) == {}


class TestAWritableGrantInTheView:
    def test_it_becomes_a_writable_root(self, machine):
        trash = machine / ".Trash"
        trash.mkdir()
        view = isolation.view_for("demo", landing_spot=None, recipe_dir=None,
                                  granted_writable={"mv": [trash]})
        assert view.may_write(trash / "batch" / "x")
        assert "mv" in view.because[str(trash)]

    def test_the_record_stays_unwritable_under_one(self, machine):
        tree = machine / ".frago" / "recipe-data" / "demo"
        tree.mkdir(parents=True)
        view = isolation.view_for("demo", landing_spot=None, recipe_dir=None,
                                  granted_writable={"mv": [tree]})
        assert not view.may_write(tree / GRANTS_FILE)


class TestWhatTheAuditorMayRead:
    def test_the_recipes_code_is_granted_as_an_absolute_path(self, recipe):
        """frago-core reads ``Read(/x)`` as relative to its working directory,
        the way Claude Code does; an absolute path needs ``//``."""
        rules = command_grants._allowed_tools("du", recipe)
        assert f"Read(/{recipe}/**)" in rules
        assert rules[0].startswith("Read(//")


class TestAnAnswerWithoutAVerdict:
    def test_it_is_asked_again_once(self, recipe, monkeypatch):
        calls = []

        def once(*args):
            calls.append(1)
            if len(calls) == 1:
                raise command_grants._NoVerdict("没结论")
            return {"verdict": "allow"}
        monkeypatch.setattr(command_grants, "_audit_once", once)
        assert command_grants.audit("demo", recipe, "du", [])["verdict"] == "allow"
        assert len(calls) == 2

    def test_twice_without_one_fails_with_what_it_said(self, recipe, monkeypatch):
        def never(*args):
            raise command_grants._NoVerdict("没结论，它最后说的是：…我觉得可以")
        monkeypatch.setattr(command_grants, "_audit_once", never)
        with pytest.raises(command_grants.AuditFailed) as err:
            command_grants.audit("demo", recipe, "du", [])
        assert "我觉得可以" in str(err.value)

    def test_other_failures_are_not_repeated(self, recipe, monkeypatch):
        calls = []

        def broken(*args):
            calls.append(1)
            raise command_grants.AuditFailed("没有绑定连接")
        monkeypatch.setattr(command_grants, "_audit_once", broken)
        with pytest.raises(command_grants.AuditFailed):
            command_grants.audit("demo", recipe, "du", [])
        assert calls == [1]

    def test_audit_once_passes_session_id_and_records_dispatch(self, machine, recipe, monkeypatch):
        """命令审计拉起的 CoreAgent 会话必须现发 core_ 编号并记进归属账本，否则会在左栏顶层散成独立会话。"""
        from frago.init import hook_binary
        from frago.session import session_origin

        fake_bin = machine / "frago-core"
        fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
        monkeypatch.setattr(hook_binary, "get_hook_deploy_dir", lambda: machine)
        monkeypatch.setattr(hook_binary, "get_binary_name", lambda: "frago-core")
        monkeypatch.setattr(command_grants, "_instructions_ready", lambda: True)

        ledger_file = machine / ".frago" / "workbench" / "agent-launches.json"
        monkeypatch.setattr(session_origin, "LAUNCH_LEDGER", ledger_file)
        monkeypatch.setenv("FRAGO_SESSION_ID", "b01bbaf8-01e8-45b0-a330-4b96cafdec2b")
        monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
        monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID", raising=False)

        captured_cmd: list[str] = []
        captured_env: dict[str, str] = {}

        class _Done:
            returncode = 0
            stderr = ""
            stdout = json.dumps({
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "result": json.dumps({
                    "verdict": "allow",
                    "executable": "/opt/homebrew/bin/gh",
                    "paths": [],
                    "reason": "只读",
                }),
                "role": "coreagent",
                "profile": "default",
                "model": "test-model",
            })

        def fake_run(cmd, **kwargs):
            captured_cmd.extend(cmd)
            captured_env.update(kwargs.get("env") or {})
            return _Done()

        monkeypatch.setattr(command_grants.subprocess, "run", fake_run)

        entry = command_grants._audit_once("demo", recipe, "gh", [])
        assert entry["verdict"] == "allow"
        assert "--session-id" in captured_cmd
        sid = captured_cmd[captured_cmd.index("--session-id") + 1]
        assert sid.startswith("core_")
        assert "--title" in captured_cmd
        assert captured_cmd[captured_cmd.index("--title") + 1] == "命令审计：demo · gh"
        assert captured_env.get("FRAGO_AGENT_ROLE") == "worker"
        assert captured_env.get("FRAGO_REVIEW") == "off"
        assert captured_env.get("FRAGO_STOP_CHECK") == "off"

        idx = session_origin.load_origin_index(projects_root=machine / "empty", use_memo=False)
        assert idx.origin_of(sid) == "worker"
        assert idx.parent_of(sid) == "b01bbaf8-01e8-45b0-a330-4b96cafdec2b"

    def test_transient_llm_failure_is_retried_once_while_auth_wall_is_not(
        self, machine, recipe, monkeypatch
    ):
        """上游 TLS/网络断连属于可重试的瞬时故障；凭据错误则当场终止不重跑。"""
        from frago.init import hook_binary

        fake_bin = machine / "frago-core"
        fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
        monkeypatch.setattr(hook_binary, "get_hook_deploy_dir", lambda: machine)
        monkeypatch.setattr(hook_binary, "get_binary_name", lambda: "frago-core")
        monkeypatch.setattr(command_grants, "_instructions_ready", lambda: True)

        calls = []

        class _TransientFail:
            returncode = 1
            stderr = ""
            stdout = json.dumps({
                "type": "result",
                "subtype": "error",
                "is_error": True,
                "error_kind": "llm",
                "result": "LLM call 8 failed: Connection Failed: tls connection init failed",
            })

        class _Ok:
            returncode = 0
            stderr = ""
            stdout = json.dumps({
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "result": json.dumps({
                    "verdict": "allow",
                    "executable": "/opt/homebrew/bin/gh",
                    "paths": [],
                    "reason": "只读",
                }),
            })

        def fake_run_retry(_cmd, **_kwargs):
            calls.append(1)
            return _TransientFail() if len(calls) == 1 else _Ok()

        monkeypatch.setattr(command_grants.subprocess, "run", fake_run_retry)
        assert command_grants.audit("demo", recipe, "gh", [])["verdict"] == "allow"
        assert len(calls) == 2

        auth_calls = []

        class _AuthFail:
            returncode = 1
            stderr = ""
            stdout = json.dumps({
                "type": "result",
                "subtype": "error",
                "is_error": True,
                "error_kind": "llm",
                "result": "HTTP 401 invalid api key",
            })

        def fake_run_auth(_cmd, **_kwargs):
            auth_calls.append(1)
            return _AuthFail()

        monkeypatch.setattr(command_grants.subprocess, "run", fake_run_auth)
        with pytest.raises(command_grants.AuditFailed):
            command_grants.audit("demo", recipe, "gh", [])
        assert len(auth_calls) == 1



class TestCrossMachineStalenessAndExecutableDirs:
    def test_stale_machine_invalidates_cache_and_reaudits(self, machine, recipe, monkeypatch):
        config = machine / ".config" / "gh"
        config.mkdir(parents=True)
        path = grants_path("demo")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "format": 1,
                    "recipe": "demo",
                    "commands": {
                        "gh": {
                            "fingerprint": command_grants.fingerprint("gh", recipe),
                            "verdict": "allow",
                            "executable": "/opt/homebrew/bin/gh",
                            "paths": [{"path": "/Users/old/.config/gh", "why": "old"}],
                            "dropped": [],
                            "reason": "old",
                            "audited_at": "2026-10-27T00:00:00Z",
                            "machine": "OtherOS otherarch",
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        asked = []
        monkeypatch.setattr(
            command_grants,
            "audit",
            lambda *a: asked.append(1) or answer([config])(*a),
        )
        granted, refusal = command_grants.for_run("demo", recipe, ["gh"])
        assert refusal == ""
        assert asked == [1]
        assert granted == {"gh": [config]}

    def test_missing_executable_invalidates_cache_and_reaudits(self, machine, recipe, monkeypatch):
        config = machine / ".config" / "gh"
        config.mkdir(parents=True)
        path = grants_path("demo")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "format": 1,
                    "recipe": "demo",
                    "commands": {
                        "gh": {
                            "fingerprint": command_grants.fingerprint("gh", recipe),
                            "verdict": "allow",
                            "executable": str(machine / "nonexistent-bin" / "gh"),
                            "paths": [{"path": str(config), "why": "cfg"}],
                            "dropped": [],
                            "reason": "ok",
                            "audited_at": "2026-10-27T00:00:00Z",
                            "machine": command_grants._current_machine(),
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        asked = []
        monkeypatch.setattr(
            command_grants,
            "audit",
            lambda *a: asked.append(1) or answer([config])(*a),
        )
        granted, refusal = command_grants.for_run("demo", recipe, ["gh"])
        assert refusal == ""
        assert asked == [1]
        assert granted == {"gh": [config]}

    def test_recorded_and_writable_skip_stale_cross_machine_entry(self, machine, recipe):
        target = machine / "cache"
        target.mkdir(parents=True)
        path = grants_path("demo")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "format": 1,
                    "recipe": "demo",
                    "commands": {
                        "gh": {
                            "fingerprint": command_grants.fingerprint("gh", recipe),
                            "verdict": "allow",
                            "executable": "/opt/homebrew/bin/gh",
                            "paths": [{"path": str(target), "why": "w", "access": "write"}],
                            "machine": "OtherOS otherarch",
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        granted, notes = command_grants.recorded("demo", recipe, ["gh"])
        assert granted == {}
        assert notes and "已失效" in notes[0]
        assert command_grants.writable("demo", recipe, ["gh"]) == {}

    def test_executable_read_dirs_mounts_local_bin_and_frago_tools_bin(self, machine, recipe, monkeypatch):
        import os

        tool_bin_dir = machine / ".frago" / "tools" / "gh" / "bin"
        tool_bin_dir.mkdir(parents=True)
        real_gh = tool_bin_dir / "gh"
        real_gh.write_text("#!/bin/sh\n", encoding="utf-8")

        local_bin = machine / ".local" / "bin"
        local_bin.mkdir(parents=True)
        shim_gh = local_bin / "gh"
        os.symlink(real_gh, shim_gh)

        config = machine / ".config" / "gh"
        config.mkdir(parents=True)

        monkeypatch.setattr(command_grants.shutil, "which", lambda cmd: str(shim_gh) if cmd == "gh" else None)
        monkeypatch.setattr(
            command_grants,
            "audit",
            answer([config], executable=str(shim_gh)),
        )
        granted, refusal = command_grants.for_run("demo", recipe, ["gh"])
        assert refusal == ""
        assert config in granted["gh"]
        assert local_bin in granted["gh"]
        assert tool_bin_dir in granted["gh"]

        # ~/.frago/tools/gh/bin is allowed read-only by screen, while ~/.frago/users remains blocked
        kept, dropped = command_grants.screen(
            [{"path": str(tool_bin_dir), "why": "gh bin", "access": "read"}],
            home=machine,
        )
        assert [k["path"] for k in kept] == [str(tool_bin_dir)] and not dropped
        users_dir = machine / ".frago" / "users"
        users_dir.mkdir(parents=True)
        kept2, dropped2 = command_grants.screen(
            [{"path": str(users_dir), "why": "nope", "access": "read"}],
            home=machine,
        )
        assert not kept2 and dropped2
