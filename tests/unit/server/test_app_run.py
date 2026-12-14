"""The one thing a signed-in visitor may make this server do.

Everything else the identity zone reaches only reads files. This route starts a
process, so the tests are mostly about the four ways it refuses to — and about
the response saying as little as possible when it does.
"""

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from frago.recipes import app_state
from frago.recipes import publish as pub
from frago.recipes.exceptions import RecipeNotFoundError
from frago.server import identity as ident
from frago.server import security
from frago.server.routes import app_run

PAGE = "ledger"
PASSWORD = "correct-horse-battery"
VISITOR = ("93.184.216.34", 41234)


DECLARED = {
    "mode": {"type": "string", "required": False},
    "note": {"type": "string", "required": False, "max_length": 20},
    "amount": {"type": "number", "required": False, "min": 0, "max": 100},
}

#: What this recipe opened to its own page. The exposure entry no longer has an
#: opinion about it — see `frago.recipes.contract`.
ACTION = "save"


def _source(actions) -> str:
    """A recipe whose page may press exactly these modes.

    Written to disk rather than faked on a metadata object, because that is
    where the answer now comes from: the access level is a mark on the method,
    and the platform reads it out of the file. A fixture that stubbed it
    somewhere else would pass while the real path was broken.
    """
    body = "".join(
        f"\n    {'@action' if mode in actions else ''}\n"
        f"    def mode_{mode}(self):\n        return {{}}\n"
        for mode in ("save", "view")
    )
    return (
        "# frago-recipe/1\n"
        "from frago_recipe import Recipe, action\n\n\n"
        f'class Ledger(Recipe):\n    name = "{PAGE}"\n{body}\n\nLedger.main()\n'
    )


class _Meta:
    ui_from = None

    def __init__(self, inputs):
        self.name = PAGE
        self.inputs = inputs


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("FRAGO_BEHIND_PROXY", "1")
    monkeypatch.setenv("FRAGO_TRUST_LAN", "0")
    monkeypatch.setattr(pub, "PUBLISHED_PATH", tmp_path / "published.json")
    monkeypatch.setattr(pub, "_cache", None, raising=False)
    monkeypatch.setattr(security, "TOKEN_PATH", tmp_path / "server-token")
    monkeypatch.setattr(app_state, "APP_STATE_DIR", tmp_path / "app-state")
    monkeypatch.setattr(ident, "USERS_PATH", tmp_path / "users.json")
    monkeypatch.setattr(ident, "SESSIONS_DIR", tmp_path / "login-sessions")
    monkeypatch.setenv("FRAGO_USER_STATE_DIR", str(tmp_path / "users"))
    for leak in ("FRAGO_USERS_FILE", "FRAGO_SESSIONS_DIR", "FRAGO_SIGNUP_GATE"):
        monkeypatch.delenv(leak, raising=False)
    security.ensure_token()
    ident.reset_rate_limits()
    app_run._running.clear()

    assets = tmp_path / "recipes" / PAGE / "assets"
    assets.mkdir(parents=True)
    (assets / "index.html").write_text("<h1>ledger</h1>", encoding="utf-8")

    # What the recipe declares on disk, and the singleton registry that only
    # learns about it when something scans. The real one behaves exactly this
    # way — scanned once per process, refreshed only where a caller asks
    # whether it is still current — and the difference matters here because a
    # visitor's parameters are checked strictly against whichever it is.
    script = tmp_path / "recipes" / PAGE / "recipe.py"
    script.write_text(_source([ACTION]), encoding="utf-8")

    disk = {"inputs": dict(DECLARED)}
    singleton = []

    def _open_to_page(actions):
        """Rewrite the recipe so its page may press exactly these modes."""
        script.write_text(_source(actions), encoding="utf-8")

    class _Recipe:
        base_dir = tmp_path / "recipes" / PAGE
        script_path = script

        def __init__(self, inputs):
            self.metadata = _Meta(inputs)

    class _Registry:
        def __init__(self):
            self.scanned = dict(disk["inputs"])

        def needs_rescan(self):
            return self.scanned != disk["inputs"]

        def find(self, name, source=None):
            if name != PAGE:
                raise RecipeNotFoundError(name, [])
            return _Recipe(self.scanned)

    def _get_registry():
        if not singleton:
            singleton.append(_Registry())
        return singleton[0]

    monkeypatch.setattr("frago.recipes.registry.get_registry", _get_registry)
    monkeypatch.setattr("frago.recipes.registry.invalidate_registry", singleton.clear)

    people = {}
    for who, email in (("zhang", "zhang@example.com"), ("li", "li@example.com")):
        user = ident.create_user(email, PASSWORD)
        people[who] = {"id": user.id, "cookie": ident.create_session(user.id)}

    pub.publish(PAGE, mode=pub.MODE_IDENTITY, allow=[people["zhang"]["id"]])

    yield {"people": people, "root": tmp_path, "disk": disk,
           "registry": _get_registry, "open_to_page": _open_to_page}
    ident.reset_rate_limits()
    app_run._running.clear()


@pytest.fixture
def ran(monkeypatch):
    """Capture what the runner would have been asked to do, without doing it."""
    seen = {}

    class _Runner:
        def run(self, name, params=None, **kwargs):
            seen["name"] = name
            seen["params"] = params
            seen["ctx"] = kwargs.get("ctx")
            return {"success": True}

    monkeypatch.setattr("frago.recipes.runner.RecipeRunner", _Runner)
    return seen


def _client(cookie=None):
    from frago.server.app import create_app

    client = TestClient(create_app(), follow_redirects=False, client=VISITOR)
    if cookie:
        client.cookies.set(ident.COOKIE_NAME, cookie)
    return client


def _post(cookie, params=None):
    """A page pressing one of the buttons the recipe opened to it.

    The mode is filled in when a test does not care which one: naming the action
    is how a page-triggered run says what it wants, and every path through this
    route now asks for it.
    """
    body = dict(params or {})
    body.setdefault("mode", ACTION)
    return _client(cookie).post(f"/app/{PAGE}/run", json={"params": body})


class TestWhoMayStartOne:
    def test_anonymous_may_not(self, world):
        r = _client().post(f"/app/{PAGE}/run", json={"params": {}})
        assert r.status_code == 401

    def test_signed_in_but_off_the_list_may_not(self, world, ran):
        r = _post(world["people"]["li"]["cookie"])
        assert r.status_code == 401
        assert ran == {}

    def test_someone_on_the_list_may(self, world, ran):
        r = _post(world["people"]["zhang"]["cookie"])
        assert r.status_code == 202
        assert r.json() == {"accepted": True}

    def test_a_recipe_that_opened_nothing_to_its_page_refuses(self, world, ran):
        """Capability comes from the recipe, not from the exposure entry. The
        same person, on the same page they are allowed to open, gets nothing to
        press once the declaration goes away."""
        world["open_to_page"]([])
        r = _post(world["people"]["zhang"]["cookie"])
        assert r.status_code == 404
        assert ran == {}

    def test_a_body_with_no_mode_is_refused_and_says_what_to_write(self, world, ran):
        """The platform cannot resolve the recipe's default — that lives in the
        class, not the metadata this route can see — so "resolve it" would mean
        "guess it", and a wrong guess authorises one mode and runs another.

        Kept separate from the wrong-mode refusal because it is the failure the
        author never sees: the owner's path skips this check entirely, so a page
        missing its `mode` works on the machine it was written on and 403s
        everywhere else."""
        r = _client(world["people"]["zhang"]["cookie"]).post(
            f"/app/{PAGE}/run", json={"params": {"note": "rent"}})
        assert r.status_code == 403
        assert "没写 mode" in r.text
        assert ACTION in r.text, "the refusal must name what the recipe did open"
        assert ran == {}

    def test_a_mode_the_recipe_did_not_open_is_refused(self, world, ran):
        """And the refusal names what was on offer: this caller may certainly be
        here, they asked for something the recipe never opened, and a page author
        cannot fix a bare 404."""
        r = _post(world["people"]["zhang"]["cookie"], {"mode": "wipe"})
        assert r.status_code == 403
        assert ACTION in r.text
        assert ran == {}

    def test_a_shared_reading_accepts_no_runs(self, world, ran):
        """Everyone on the list reads the recipe's own slot, so there is no
        directory of this person's for a run to write into."""
        pub.publish(PAGE, mode=pub.MODE_IDENTITY,
                    allow=[world["people"]["zhang"]["id"]], reads=pub.READS_RECIPE)
        r = _post(world["people"]["zhang"]["cookie"])
        assert r.status_code == 404
        assert ran == {}

    def test_an_unpublished_page_refuses_the_same_way(self, world, ran):
        pub.unpublish(PAGE)
        r = _post(world["people"]["zhang"]["cookie"])
        assert r.status_code in (401, 404)
        assert ran == {}


class TestTheParametersAreNotTakenOnTrust:
    def test_an_undeclared_parameter_is_refused(self, world, ran):
        """Eleven installed recipes read `params["data_dir"]` and use it as a
        path. An undeclared key from a stranger is not a harmless extra."""
        r = _post(world["people"]["zhang"]["cookie"], {"data_dir": "/etc"})
        assert r.status_code == 400
        assert ran == {}

    def test_a_value_past_its_declared_limit_is_refused(self, world, ran):
        r = _post(world["people"]["zhang"]["cookie"], {"note": "x" * 100})
        assert r.status_code == 400
        assert ran == {}

    def test_a_number_out_of_range_is_refused(self, world, ran):
        assert _post(world["people"]["zhang"]["cookie"], {"amount": 999}).status_code == 400
        assert _post(world["people"]["zhang"]["cookie"], {"amount": -1}).status_code == 400
        assert ran == {}

    def test_a_declared_parameter_within_its_limits_goes_through(self, world, ran):
        r = _post(world["people"]["zhang"]["cookie"], {"note": "rent", "amount": 12})
        assert r.status_code == 202
        assert ran["params"] == {"mode": ACTION, "note": "rent", "amount": 12}

    def test_a_body_that_is_not_json_is_refused(self, world, ran):
        r = _client(world["people"]["zhang"]["cookie"]).post(
            f"/app/{PAGE}/run", content=b"not json",
            headers={"Content-Type": "application/json"},
        )
        assert r.status_code == 400
        assert ran == {}


class TestAParameterAddedAfterTheServerStarted:
    """A recipe edited while the server runs, and the page shipped with it.

    Strict validation reads the registry's snapshot, and the registry is
    scanned once per process. Left alone, the owner never sees this — loose
    validation lets an undeclared key through — while every visitor is told
    their new parameter "is not declared by this recipe" although the recipe
    on disk declares it, until some unrelated route happens to rescan.
    """

    def test_it_is_accepted(self, world, ran):
        world["disk"]["inputs"]["force"] = {"type": "boolean", "required": False}
        r = _post(world["people"]["zhang"]["cookie"], {"note": "rent", "force": True})
        assert r.status_code == 202
        assert ran["params"] == {"mode": ACTION, "note": "rent", "force": True}

    def test_a_parameter_removed_after_the_scan_is_refused(self, world, ran):
        """The same freshness in the other direction: what the recipe no longer
        declares must stop being accepted, not linger until a restart."""
        world["disk"]["inputs"].pop("note")
        assert _post(world["people"]["zhang"]["cookie"], {"note": "rent"}).status_code == 400
        assert ran == {}

    def test_an_unchanged_recipe_is_not_rescanned(self, world, ran):
        before = world["registry"]()
        assert _post(world["people"]["zhang"]["cookie"], {"note": "rent"}).status_code == 202
        assert world["registry"]() is before

    def test_a_freshness_check_that_fails_does_not_fail_the_run(self, world, ran):
        """The snapshot in hand is still a usable answer; refusing over a failed
        stat would turn a transient filesystem error into a broken page."""
        def _boom():
            raise OSError("no")

        world["registry"]().needs_rescan = _boom
        assert _post(world["people"]["zhang"]["cookie"], {"note": "rent"}).status_code == 202


class TestTheRunIsForThatPersonOnly:
    def test_the_context_names_the_caller(self, world, ran):
        _post(world["people"]["zhang"]["cookie"])
        ctx = ran["ctx"]
        assert ctx.is_visitor
        assert ctx.slot == world["people"]["zhang"]["id"]

    def test_the_directory_is_inside_that_account_s_tree(self, world, ran):
        _post(world["people"]["zhang"]["cookie"])
        account = world["root"] / "users" / world["people"]["zhang"]["id"]
        assert Path(ran["ctx"].data_dir).is_relative_to(account)

    def test_the_directory_is_made_before_the_recipe_starts(self, world, ran):
        """The page polls `data/run.json` from the moment it presses the button,
        so the directory and a terminal state have to be there first — otherwise
        the very first press reads a directory that does not exist yet."""
        _post(world["people"]["zhang"]["cookie"])
        data_dir = Path(ran["ctx"].data_dir)
        assert data_dir.is_dir()
        assert (data_dir / "run.json").is_file()


class TestTheRunDoesNotEmptyThePageOnItsWayIn:
    """Starting a run must not cost the visitor what they were already reading.

    The write that used to happen before the recipe started existed only to put
    a data directory into the slot, because that is where the page route read
    one from. Publishing just that directory replaced the slot wholesale, so the
    page went blank the moment a run began — and a run that fails never writes
    anything back, leaving the visitor with nothing and no explanation. Seen on
    the live server 2026-08-23: a visitor's run failed at 21:23 and the page
    stayed empty until the state was restored by hand a minute later.

    The fix then was to carry the old values forward around the injection. The
    route works its own directory out from who is asking now, so there is
    nothing to inject and nothing to carry: starting a run does not touch the
    slot at all, and the failure has no way left to happen.
    """

    def _already_showing(self, world):
        app_state.publish(
            PAGE,
            {"public": {"tradeCount": 45, "generatedAt": "2026-08-23T21:24:43"}},
            slot=world["people"]["zhang"]["id"],
            identity=True,
        )

    def _slot_now(self, world):
        return app_state.read(
            PAGE, world["people"]["zhang"]["id"], identity=True
        )

    def test_what_the_page_was_showing_survives_the_start(self, world, ran):
        self._already_showing(world)
        _post(world["people"]["zhang"]["cookie"])
        assert self._slot_now(world)["public"] == {
            "tradeCount": 45,
            "generatedAt": "2026-08-23T21:24:43",
        }

    def test_starting_a_run_writes_nothing_into_the_slot(self, world, ran):
        """The slot is what the page renders. A run touching it on the way in is
        how a press emptied the page; not touching it is why that cannot recur."""
        self._already_showing(world)
        before = self._slot_now(world)
        _post(world["people"]["zhang"]["cookie"])
        assert self._slot_now(world) == before

    def test_a_first_ever_run_needs_no_slot_at_all(self, world, ran):
        """Nothing to carry forward is the ordinary case on someone's first
        press. The page reads its progress out of `data/run.json`, which the run
        writes, so an unwritten slot costs it nothing."""
        _post(world["people"]["zhang"]["cookie"])
        assert self._slot_now(world) == {}
        assert (Path(ran["ctx"].data_dir) / "run.json").is_file()


class TestTheResponseSaysAlmostNothing:
    def test_it_carries_no_recipe_return_value(self, world, ran):
        assert _post(world["people"]["zhang"]["cookie"]).json() == {"accepted": True}

    def test_no_refusal_quotes_a_server_path(self, world, ran):
        """Everything that is not the owner goes through the scrubber now, so a
        signed-in stranger cannot read this machine's layout off an error."""
        for body in ({"data_dir": "/etc"}, {"note": "x" * 100}):
            text = _post(world["people"]["zhang"]["cookie"], body).text
            assert str(world["root"]) not in text
            assert "/Users/" not in text


class TestOneAtATimePerPerson:
    def test_a_second_run_while_one_is_going_is_refused(self, world, ran):
        key = (PAGE, world["people"]["zhang"]["id"])
        assert app_run._claim(key, None) is True
        r = _post(world["people"]["zhang"]["cookie"])
        assert r.status_code == 409

    def test_two_different_people_do_not_block_each_other(self, world, ran):
        pub.publish(PAGE, mode=pub.MODE_IDENTITY)
        assert app_run._claim((PAGE, world["people"]["zhang"]["id"]), None) is True
        assert _post(world["people"]["li"]["cookie"]).status_code == 202

    def test_a_claim_nobody_released_expires(self, world, ran, monkeypatch):
        """A `finally` runs almost always, and "almost" here would mean an
        account that can never run this page again."""
        key = (PAGE, world["people"]["zhang"]["id"])
        app_run._claim(key, None)
        app_run._running[key] = 0.0  # a deadline already in the past
        assert _post(world["people"]["zhang"]["cookie"]).status_code == 202

    def test_the_claim_is_released_when_the_run_finishes(self, world, ran):
        assert _post(world["people"]["zhang"]["cookie"]).status_code == 202
        _wait_for_state(world, "zhang", "done")
        assert _post(world["people"]["zhang"]["cookie"]).status_code == 202


class TestOneRunPerAccountAcrossPages:
    """The pool has a fixed number of slots shared by every visitor. If one
    account could hold a slot on each distinct page it reaches, it would fill
    the pool by itself and every other visitor's run would come back 503. So the
    cap is per account, not per page."""

    def test_one_account_cannot_hold_two_pages_at_once(self, world):
        who = world["people"]["zhang"]["id"]
        assert app_run._claim(("page_a", who), None) is True
        # A different page, same account — refused, because the account is
        # already using its one slot.
        assert app_run._claim(("page_b", who), None) is False

    def test_a_second_page_over_http_is_refused_409(self, world, ran):
        # Their one slot is spent on some other page; the run they POST here is
        # turned away rather than taking a second slot.
        app_run._claim(("other_page", world["people"]["zhang"]["id"]), None)
        assert _post(world["people"]["zhang"]["cookie"]).status_code == 409
        assert ran == {}

    def test_two_accounts_each_hold_one(self, world):
        zhang, li = world["people"]["zhang"]["id"], world["people"]["li"]["id"]
        assert app_run._claim(("page_a", zhang), None) is True
        # A different account is exactly what the pool's slots are for.
        assert app_run._claim(("page_a", li), None) is True

    def test_releasing_one_page_frees_the_account_for_another(self, world):
        who = world["people"]["zhang"]["id"]
        assert app_run._claim(("page_a", who), None) is True
        app_run._release(("page_a", who))
        assert app_run._claim(("page_b", who), None) is True

    def test_an_abandoned_claim_does_not_lock_the_account_out(self, world):
        """An expired claim on one page must not bar the account from every
        other page forever — the deadline is what makes a lost release recover."""
        who = world["people"]["zhang"]["id"]
        app_run._claim(("page_a", who), None)
        app_run._running[("page_a", who)] = 0.0  # a deadline already in the past
        assert app_run._claim(("page_b", who), None) is True


class TestTheOwnerComesThroughTheSameDoor:
    """A page must have one write path, not two.

    The route was identity-only at first, which meant a button that worked for a
    signed-in stranger and 401'd on the machine that authored the page. The
    front end's only way out was to keep calling ``/api/recipes/<name>/run``
    beside this one and branch — two paths through one button, and the owner's
    pointing at the control plane a page must never learn to call.
    """

    @pytest.fixture
    def local(self, world, monkeypatch):
        """The same world, reached from this machine instead of the internet."""
        monkeypatch.delenv("FRAGO_BEHIND_PROXY", raising=False)
        from frago.server.app import create_app

        return TestClient(create_app(), follow_redirects=False, base_url="http://127.0.0.1:8093", client=("127.0.0.1", 5555))

    @pytest.fixture
    def answered(self, monkeypatch):
        """A recipe that returns something, so the answer can be looked at."""
        seen = {}

        class _Runner:
            def run(self, name, params=None, **kwargs):
                seen["name"] = name
                seen["params"] = params
                seen["ctx"] = kwargs.get("ctx")
                seen["show_page"] = kwargs.get("show_page", True)
                return {"success": True, "data": {"ok": True, "shot": "m01", "remaining": 3}}

        monkeypatch.setattr("frago.recipes.runner.RecipeRunner", _Runner)
        return seen

    def test_the_owner_may_run_it(self, local, answered):
        r = local.post(f"/app/{PAGE}/run", json={"params": {"note": "rent"}})
        assert r.status_code == 200
        assert answered["params"] == {"note": "rent"}

    def test_the_owner_gets_the_recipe_s_answer(self, local, answered):
        """The whole reason the owner is let through here rather than left on
        the old door: a synchronous answer is what lets a page know what it just
        wrote without going back to ask."""
        body = local.post(f"/app/{PAGE}/run", json={"params": {}}).json()
        assert body == {"ok": True, "data": {"ok": True, "shot": "m01", "remaining": 3}}

    def test_a_run_from_the_page_does_not_reopen_the_page(self, local, answered):
        """The person pressing is already on this page. A result carrying the
        page's address must not be obeyed from here, whatever the page sent —
        otherwise the page reloads itself and the WebUI pins one row per run."""
        local.post(f"/app/{PAGE}/run", json={"params": {}})
        assert answered["show_page"] is False

    def test_a_page_the_owner_never_published_still_runs(self, local, answered):
        """`config.json` tells the owner `runnable: true` for anything they can
        open. This must agree with it, or the button lies."""
        pub.unpublish(PAGE)
        assert local.post(f"/app/{PAGE}/run", json={"params": {}}).status_code == 200

    def test_a_refusal_by_the_recipe_is_reported_as_one(self, local, monkeypatch):
        """Not as a success with an empty payload — that is how a page ends up
        reporting every write as fine while nothing was written."""

        class _Says_no:
            def run(self, *a, **k):
                from frago.recipes.exceptions import RecipeExecutionError

                raise RecipeExecutionError(
                    recipe_name=PAGE, runtime="python", exit_code=1,
                    stderr="review_shot 需要 payload.by",
                )

        monkeypatch.setattr("frago.recipes.runner.RecipeRunner", _Says_no)
        body = local.post(f"/app/{PAGE}/run", json={"params": {}}).json()
        assert body["ok"] is False
        assert body["error"]["code"] == "recipe-failed"

    def test_the_parameters_are_held_to_the_same_declaration(self, local, answered):
        """Strict for the owner too: this door belongs to a page, and a page is
        the least trusted thing in the system whoever is looking at it."""
        r = local.post(f"/app/{PAGE}/run", json={"params": {"data_dir": "/etc"}})
        assert r.status_code == 400
        assert answered == {}

    def test_the_owner_does_not_spend_a_visitor_s_run_slot(self, local, answered, world):
        """The visitor gate is one run per account. Applying it to the owner
        would make a second studio tab refuse to save."""
        local.post(f"/app/{PAGE}/run", json={"params": {}})
        assert app_run._running == {}

    def test_the_owner_s_slot_is_not_stamped_with_a_data_directory(self, local, answered, world):
        """The owner's slot is the one the recipe itself publishes, per project.
        Writing a `dataDir` over it here would replace the page's own state."""
        app_state.publish(PAGE, {"project": "20260827-a", "dataDir": "/somewhere"})
        local.post(f"/app/{PAGE}/run", json={"params": {}})
        assert app_state.read(PAGE) == {"project": "20260827-a", "dataDir": "/somewhere"}


def _wait_for_state(world, who, wanted, tries=100):
    import time

    account = world["root"] / "users" / world["people"][who]["id"]
    path = account / "data" / PAGE / app_run.RUN_STATE_FILE
    for _ in range(tries):
        if path.is_file():
            state = json.loads(path.read_text("utf-8"))
            if state.get("state") == wanted:
                return state
        time.sleep(0.02)
    raise AssertionError(f"run.json never reached {wanted}")


class TestTheTerminalStateIsAlwaysRecorded:
    def test_a_finished_run_says_done(self, world, ran):
        _post(world["people"]["zhang"]["cookie"])
        assert _wait_for_state(world, "zhang", "done")["error"] is None

    def test_a_crashed_run_says_failed(self, world, monkeypatch):
        class _Boom:
            def run(self, *a, **k):
                raise RuntimeError("/Users/owner/secret/path blew up")

        monkeypatch.setattr("frago.recipes.runner.RecipeRunner", _Boom)
        _post(world["people"]["zhang"]["cookie"])
        state = _wait_for_state(world, "zhang", "failed")
        assert "/Users/" not in state["error"], "a failure must not quote server paths"

    def test_the_page_can_read_its_own_run_state(self, world, ran):
        _post(world["people"]["zhang"]["cookie"])
        _wait_for_state(world, "zhang", "done")
        r = _client(world["people"]["zhang"]["cookie"]).get(
            f"/app/{PAGE}/data/{app_run.RUN_STATE_FILE}"
        )
        assert r.status_code == 200
        assert r.json()["state"] == "done"
