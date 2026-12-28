"""Comprehensive unit tests for PM-RELEASE-20261228-SOCIAL-ASSIST-1 relay bugfixes (Bug-R1 ~ Bug-R7)
and Remote Assist (`/api/assist/*`, `frago assist`, `assist_role`, `relay_health`).
"""

from __future__ import annotations

import concurrent.futures
import importlib.util
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import requests
import websocket
from click.testing import CliRunner
from fastapi import FastAPI
from fastapi.testclient import TestClient

from frago.cli.team_commands import assist_group, team_group
from frago.server.routes import team as team_routes
from frago.server.routes import teaming as teaming_routes
from frago.team import live as team_live
from frago.team import relay as team_relay
from frago.team import state as team_state
from frago.team import sync as team_sync


def _load_relay_recipe_module():
    import sys
    import types

    candidates = [
        Path.home() / ".frago" / "recipes" / "atomic" / "system" / "vibe_teaming_relay" / "recipe.py",
        Path("/Users/frago/.frago/recipes/atomic/system/vibe_teaming_relay/recipe.py"),
    ]
    recipe_path = next((p for p in candidates if p.exists()), None)
    if recipe_path is None:
        pytest.skip("Local vibe_teaming_relay recipe not installed")

    added_shim = False
    if "frago_recipe" not in sys.modules:
        shim = types.ModuleType("frago_recipe")
        shim.Recipe = type("Recipe", (), {})
        shim.action = lambda fn: fn
        shim.export = lambda fn: fn
        sys.modules["frago_recipe"] = shim
        added_shim = True
    try:
        spec = importlib.util.spec_from_file_location("vibe_teaming_relay_under_test", recipe_path)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        src = recipe_path.read_text(encoding="utf-8")
        trimmed = src.replace("\nVibeTeamingRelay.main()", "\n")
        exec(compile(trimmed, str(recipe_path), "exec"), mod.__dict__)
        return mod
    finally:
        if added_shim:
            sys.modules.pop("frago_recipe", None)


def test_bug_r1_r2_r3_relay_recipe_rules_lock_and_bad_code(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Bug-R1 (change='do' preserved), Bug-R2 (concurrent lock backoff), Bug-R3 (bad code -> refused not fail)."""
    mod = _load_relay_recipe_module()
    monkeypatch.setattr(mod, "TREE", tmp_path / "relay_tree")

    # Bug-R1: RULE_CHOICES includes 'do' for change
    assert "do" in mod.RULE_CHOICES["change"]
    assert mod._clean_rules({"read": "do", "change": "do"}) == {"read": "do", "change": "do"}

    def run_mode(mode: str, params: dict[str, Any]) -> dict[str, Any]:
        inst = mod.VibeTeamingRelay.__new__(mod.VibeTeamingRelay)
        inst.params = dict(params)
        inst.warnings = []
        inst.logs = []
        inst.warn = lambda msg: inst.warnings.append(msg)
        inst.log = lambda msg: inst.logs.append(msg)
        inst.fail = lambda msg: RuntimeError(msg)
        inst.store = SimpleNamespace(append_jsonl=lambda *a, **kw: None)
        return getattr(inst, f"mode_{mode}")()

    # Bug-R3: invalid code format returns refused dict instead of raising RuntimeError
    bad_status = run_mode("status", {"code": "0000000000"})
    assert "refused" in bad_status
    bad_join = run_mode("join", {"code": "INVALID000", "fingerprint": "fp-b"})
    assert "refused" in bad_join

    # Open + join + push default change='do' -> peer sees peer_rules={'read': 'do', 'change': 'do'}
    opened = run_mode("open", {"fingerprint": "fp-a"})
    code = opened["code"]
    sec_a = opened["secret"]
    joined = run_mode("join", {"code": code, "fingerprint": "fp-b"})
    sec_b = joined["secret"]

    run_mode(
        "push",
        {
            "code": code,
            "fingerprint": "fp-a",
            "secret": sec_a,
            "records": [{"seq": 1, "kind": "user.say", "payload": {"text": "hi"}}],
            "rules": {"read": "do", "change": "do"},
        },
    )
    st_b = run_mode("status", {"code": code, "fingerprint": "fp-b", "secret": sec_b})
    assert st_b["peer_rules"] == {"read": "do", "change": "do"}

    # Bug-R2: concurrent pushes/pulls on the same code succeed via backoff lock retry (zero fail)
    def worker(i: int) -> dict[str, Any]:
        if i % 2 == 0:
            return run_mode(
                "push",
                {
                    "code": code,
                    "fingerprint": "fp-a",
                    "secret": sec_a,
                    "records": [{"seq": i + 10, "kind": "user.say", "payload": {"text": f"m{i}"}}],
                    "rules": {"read": "do", "change": "do"},
                },
            )
        return run_mode("pull", {"code": code, "fingerprint": "fp-b", "secret": sec_b})

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(worker, range(12)))
    assert len(results) == 12
    assert all("refused" not in r for r in results)


def test_bug_r3_teaming_route_rejects_bad_code_with_404_before_recipe() -> None:
    """Bug-R3: POST /api/teaming returns uniform 404 (never 502) on malformed code without spawning recipe."""
    app = FastAPI()
    app.include_router(teaming_routes.router, prefix="/api")
    client = TestClient(app)

    for bad_code in ("", "SHORT", "../etc/pwd", "INVALID-10"):
        resp = client.post("/api/teaming", json={"action": "status", "code": bad_code})
        assert resp.status_code == 404
        assert resp.json()["error"] == "no_such_team"
        assert "sandbox" not in resp.text.lower()
        assert "No such file" not in resp.text


def test_bug_r4_relay_client_retries_ssl_and_502_and_classifies_transient(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bug-R4: RelayClient reuses session, retries SSLError & HTTP 502/503/504, and raises RelayUnreachable."""
    monkeypatch.setattr(team_relay.time, "sleep", lambda _: None)
    team_relay.close_shared_sessions()

    # 1) SSLEOFError on first attempt, HTTP 502 on second, 200 OK on third -> succeeds!
    calls = {"n": 0}

    class FakeResp:
        def __init__(self, status_code: int, payload: Any = None) -> None:
            self.status_code = status_code
            self._payload = payload

        def json(self) -> Any:
            if isinstance(self._payload, Exception):
                raise self._payload
            return self._payload

    class FakeSession:
        def __init__(self) -> None:
            self.closed = False
            self.headers: dict[str, str] = {}

        def mount(self, *_a: Any, **_kw: Any) -> None:
            pass

        def close(self) -> None:
            self.closed = True

        def post(self, *_a: Any, **_kw: Any) -> FakeResp:
            calls["n"] += 1
            if calls["n"] == 1:
                raise requests.exceptions.SSLError("EOF occurred in violation of protocol")
            if calls["n"] == 2:
                return FakeResp(502, ValueError("html 502"))
            return FakeResp(200, {"stored": 0, "side": "A"})

    monkeypatch.setattr(team_relay, "_build_session", FakeSession)

    rc = team_relay.RelayClient(team_state.Relay(url="https://relay.example.test"))
    got = rc.call("push", code="23GRRTD7EX")
    assert got["stored"] == 0
    assert calls["n"] == 3

    # 2) Persistent HTTP 502 after all retries -> raises RelayUnreachable (transient!), NOT permanent RelayError
    class Always502Session(FakeSession):
        def post(self, *_a: Any, **_kw: Any) -> FakeResp:
            return FakeResp(502, ValueError("cloudflare 502"))

    team_relay.close_shared_sessions()
    monkeypatch.setattr(team_relay, "_build_session", Always502Session)
    rc2 = team_relay.RelayClient(team_state.Relay(url="https://relay502.example.test"))
    with pytest.raises(team_relay.RelayUnreachable):
        rc2.call("push", code="23GRRTD7EX")

    # 3) HTTP 404 -> raises RelayNotFound (subclass of RelayError)
    class Always404Session(FakeSession):
        def post(self, *_a: Any, **_kw: Any) -> FakeResp:
            return FakeResp(404, {"error": "no_such_team"})

    team_relay.close_shared_sessions()
    monkeypatch.setattr(team_relay, "_build_session", Always404Session)
    rc3 = team_relay.RelayClient(team_state.Relay(url="https://relay404.example.test"))
    with pytest.raises(team_relay.RelayNotFound):
        rc3.call("status", code="23GRRTD7EX")
    team_relay.close_shared_sessions()


def test_bug_r5_sync_once_drains_pending_on_pull_error_and_backs_off_404(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bug-R5: pull failure never starves local pending _drain(); 404 sets expired_or_invalid + exponential backoff."""
    monkeypatch.setattr(team_state, "STATE_PATH", tmp_path / "team" / "state.json")
    monkeypatch.setattr(team_sync, "message_landed", lambda _sid, _mid: False)

    binding = team_state.TeamBinding(
        code="23GRRTD7EX",
        session_id="sess-1",
        side="A",
        secret="sec-a",
        pending=[{"id": "msg-pending-1", "text": "已有待送消息", "handed": False}],
    )
    st = team_state.TeamState(member="fp-a", teams={"23GRRTD7EX": binding})
    team_state.save_state(st)

    delivered_prompts: list[str] = []

    def fake_deliver(prompt: str, _landed: Any) -> str:
        delivered_prompts.append(prompt)
        return team_sync.LANDED

    # Push raises RelayNotFound (404) -> binding becomes expired_or_invalid, backoff set, AND pending still drains!
    calls = {"relay": 0}

    def fake_call(_state: Any, _binding: Any, action: str, **_params: Any) -> dict[str, Any]:
        calls["relay"] += 1
        raise team_relay.RelayNotFound("这个连接码在中继上不可用")

    monkeypatch.setattr(team_sync, "_call", fake_call)
    monkeypatch.setattr(team_sync.record_reader, "read_records", lambda *a, **kw: [])

    out1 = team_sync.sync_once(st, binding, fake_deliver, now=1000.0)
    assert out1.delivered == 1
    assert len(delivered_prompts) == 1
    assert binding.relay_health == "expired_or_invalid"
    assert binding.consecutive_not_found == 1
    assert binding.next_sync_after == 1030.0
    assert calls["relay"] == 1

    # Second round inside backoff window (now=1010.0) -> ZERO relay calls!
    out2 = team_sync.sync_once(st, binding, fake_deliver, now=1010.0)
    assert calls["relay"] == 1
    assert out2.waiting == 0


def test_bug_r6_routes_assist_dual_mount_and_sync_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bug-R6: /api/assist/* dual-mounted with assist_role & relay_health, serialized via TeamSyncService._sync_lock."""
    monkeypatch.setattr(team_state, "STATE_PATH", tmp_path / "team" / "state.json")
    st = team_state.TeamState(
        member="fp-local",
        teams={
            "ABCDEFGHJK": team_state.TeamBinding(
                code="ABCDEFGHJK",
                session_id="sess-a",
                side="A",
                secret="sec",
                assist_role="requester",
                relay_health="connected",
            )
        },
    )
    team_state.save_state(st)

    app = FastAPI()
    app.include_router(team_routes.router, prefix="/api")
    client = TestClient(app)

    r_assist = client.get("/api/assist")
    r_pair = client.get("/api/pair")
    assert r_assist.status_code == 200
    assert r_pair.status_code == 200
    body = r_assist.json()
    assert body["assists"][0]["assist_role"] == "requester"
    assert body["assists"][0]["relay_health"] == "connected"

    # Rule update & leave both work cleanly on /api/assist/*
    r_rules = client.put("/api/assist/request-rules", json={"read": "do", "change": "ask"})
    assert r_rules.status_code == 200
    assert r_rules.json()["request_rules"] == {"read": "do", "change": "ask"}

    monkeypatch.setattr(team_sync, "_call", lambda *a, **kw: (_ for _ in ()).throw(team_relay.RelayUnreachable("offline")))
    r_leave = client.post("/api/assist/ABCDEFGHJK/leave")
    assert r_leave.status_code == 200
    assert r_leave.json()["reach"] == "local-only"
    assert team_state.load_state().teams["ABCDEFGHJK"].active is False
    assert team_state.load_state().teams["ABCDEFGHJK"].relay_health == "disconnected"


def test_bug_r7_live_link_proxy_parsing_and_permanent_reject(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bug-R7: TeamLiveLink parses https_proxy/no_proxy and halts reconnect loop on HTTP 403/404."""
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:7890")
    monkeypatch.setenv("no_proxy", "localhost,127.0.0.1")

    kw_ext = team_live._proxy_kwargs_for_url("wss://www.frago.ai/api/teaming/ws?code=ABCDEFGHJK")
    assert kw_ext["http_proxy_host"] == "127.0.0.1"
    assert kw_ext["http_proxy_port"] == 7890
    assert kw_ext["proxy_type"] == "http"

    kw_local = team_live._proxy_kwargs_for_url("ws://127.0.0.1:8093/api/teaming/ws?code=ABCDEFGHJK")
    assert kw_local == {}

    # Permanent 403 rejection stops reconnect immediately after 1 attempt
    attempts = {"n": 0}
    rejected_events: list[tuple[str, int]] = []

    def fake_create(*_a: Any, **_kw: Any) -> Any:
        attempts["n"] += 1
        raise websocket.WebSocketBadStatusException("Handshake status 403 Forbidden", 403)

    monkeypatch.setattr(team_live.websocket, "create_connection", fake_create)
    done = threading.Event()

    def on_reject(code: str, status: int) -> None:
        rejected_events.append((code, status))
        done.set()

    link = team_live.TeamLiveLink(
        "https://www.frago.ai",
        "ABCDEFGHJK",
        "fp-1",
        "sec-1",
        lambda _a: None,
        on_permanent_reject=on_reject,
    )
    link.start()
    assert done.wait(timeout=3.0)
    assert attempts["n"] == 1
    assert link.permanently_rejected is True
    assert rejected_events == [("ABCDEFGHJK", 403)]


def test_cli_assist_group_mirrors_team_group() -> None:
    """AC-02: `frago assist` provides full parity with `frago team`."""
    runner = CliRunner()
    res_assist = runner.invoke(assist_group, ["--help"])
    res_team = runner.invoke(team_group, ["--help"])
    assert res_assist.exit_code == 0
    assert res_team.exit_code == 0
    assert set(assist_group.commands.keys()) == set(team_group.commands.keys())


def test_team_sync_service_wake_now_breaks_idle_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    """OBS-01: wake_now() interrupts 30s idle sleep immediately after open/join/save_request_rules."""
    import asyncio
    import time

    from frago.server.services.team_sync_service import TeamSyncService

    rounds = {"count": 0}
    second_round = asyncio.Event()

    async def _run() -> float:
        svc = TeamSyncService()

        async def fake_refresh() -> None:
            return None

        def fake_round() -> int:
            rounds["count"] += 1
            if rounds["count"] >= 2:
                svc._event_loop.call_soon_threadsafe(second_round.set)  # type: ignore[union-attr]
            return 30

        monkeypatch.setattr(svc, "_refresh_links", fake_refresh)
        monkeypatch.setattr(svc, "_round", fake_round)

        await svc.start()
        try:
            await asyncio.sleep(0.05)
            assert rounds["count"] == 1
            t0 = time.monotonic()
            svc.wake_now("ABCDEFGHJK")
            await asyncio.wait_for(second_round.wait(), timeout=2.0)
            return time.monotonic() - t0
        finally:
            await svc.stop()

    elapsed = asyncio.run(_run())
    assert rounds["count"] >= 2
    assert elapsed < 1.5


def test_def05_zero_pingpong_on_ws_wakeup_and_relay_empty_push(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DEF-05: Dual-layer defense prevents 0.15s empty-push WS ping-pong storms."""
    import asyncio

    from frago.server.services.team_presence import TeamPresence

    # 1. Relay recipe returns rules_changed accurately
    mod = _load_relay_recipe_module()
    monkeypatch.setattr(mod, "TREE", tmp_path / "relay_tree")

    def run_mode(mode: str, params: dict[str, Any]) -> dict[str, Any]:
        inst = mod.VibeTeamingRelay.__new__(mod.VibeTeamingRelay)
        inst.params = dict(params)
        inst.warnings = []
        inst.logs = []
        inst.warn = lambda msg: inst.warnings.append(msg)
        inst.log = lambda msg: inst.logs.append(msg)
        inst.fail = lambda msg: RuntimeError(msg)
        inst.store = SimpleNamespace(append_jsonl=lambda *a, **kw: None)
        return getattr(inst, f"mode_{mode}")()

    opened = run_mode("open", {"fingerprint": "fp-a"})
    code = opened["code"]
    sec_a = opened["secret"]

    p1 = run_mode(
        "push",
        {
            "code": code,
            "fingerprint": "fp-a",
            "secret": sec_a,
            "records": [],
            "rules": {"read": "do", "change": "do"},
        },
    )
    assert p1["stored"] == 0
    assert p1["rules_changed"] is True

    # Identical empty heartbeat push has rules_changed == False
    p2 = run_mode(
        "push",
        {
            "code": code,
            "fingerprint": "fp-a",
            "secret": sec_a,
            "records": [],
            "rules": {"read": "do", "change": "do"},
        },
    )
    assert p2["stored"] == 0
    assert p2["rules_changed"] is False

    # Changing rules flips rules_changed back to True
    p3 = run_mode(
        "push",
        {
            "code": code,
            "fingerprint": "fp-a",
            "secret": sec_a,
            "records": [],
            "rules": {"read": "do", "change": "ask"},
        },
    )
    assert p3["stored"] == 0
    assert p3["rules_changed"] is True

    # 2. Relay route _nudge_peer suppresses WS nudge on empty unchanged push
    TeamPresence.reset_instance()
    nudged: list[tuple[str, str, dict[str, Any]]] = []

    async def fake_notify(c: str, target: str, payload: dict[str, Any]) -> None:
        nudged.append((c, target, payload))

    monkeypatch.setattr(TeamPresence.get_instance(), "notify", fake_notify)

    asyncio.run(
        teaming_routes._nudge_peer(
            code,
            "push",
            {"side": "A", "stored": 0, "rules_changed": False},
        )
    )
    assert nudged == []

    asyncio.run(
        teaming_routes._nudge_peer(
            code,
            "push",
            {"side": "A", "stored": 0, "rules_changed": True},
        )
    )
    assert len(nudged) == 1 and nudged[0][1] == "B"

    asyncio.run(
        teaming_routes._nudge_peer(
            code,
            "push",
            {"side": "A", "stored": 2, "rules_changed": False},
        )
    )
    assert len(nudged) == 2

    # 3. Client-side gate: WS wakeup (push_heartbeat=False) skips empty push when rules unchanged
    monkeypatch.setattr(team_sync, "save_state", lambda _s: None)
    monkeypatch.setattr(team_sync.record_reader, "read_records", lambda *a, **kw: [])
    actions: list[str] = []

    def fake_call(_state: Any, _binding: Any, action: str, **_kw: Any) -> dict[str, Any]:
        actions.append(action)
        if action == "push":
            return {"stored": 0, "total": 0, "side": "A"}
        return {"messages": [], "peer_present": True}

    monkeypatch.setattr(team_sync, "_call", fake_call)
    state = team_state.TeamState(
        member="fp-a",
        relay=team_state.Relay(url="https://relay.example"),
        request_rules=team_state.RequestRules(read="do", change="do"),
    )
    binding = team_state.TeamBinding(
        code="PINGPONG23",
        session_id="sess-idle",
        side="A",
        secret="sec-unique-def05",
    )
    state.teams[binding.code] = binding

    # First periodic sync sends initial push + pull
    team_sync.sync_once(state, binding, lambda _p, _l: team_sync.LANDED, push_heartbeat=True)
    assert actions == ["push", "pull"]

    # Repeated WS wakeups with no new records and unchanged rules NEVER send empty push
    actions.clear()
    for _ in range(5):
        team_sync.sync_once(state, binding, lambda _p, _l: team_sync.LANDED, push_heartbeat=False)
    assert actions == ["pull", "pull", "pull", "pull", "pull"]

    # Changing rules triggers exactly ONE push even on push_heartbeat=False, then stops
    actions.clear()
    state.request_rules = team_state.RequestRules(read="do", change="ask")
    team_sync.sync_once(state, binding, lambda _p, _l: team_sync.LANDED, push_heartbeat=False)
    team_sync.sync_once(state, binding, lambda _p, _l: team_sync.LANDED, push_heartbeat=False)
    assert actions == ["push", "pull", "pull"]
