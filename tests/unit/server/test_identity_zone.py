"""第四区能到哪，不能到哪——这张白名单是个闭集。

`Risk` 表把「身份区被误开成弱化的主人」这个 high 风险，整个托付给了
「可达路径用白名单而非黑名单」这一条机制。白名单只有被逐行断言过，
才算真的是白名单；否则它只是一份写在注释里的意图。

新增端点默认落私有区。要进这张表必须先改 spec，然后这里加一行——
如果有人加了端点却没动这个文件，`test_the_list_has_not_quietly_grown`
会把它拦下来。
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from frago.server import identity as ident
from frago.server import security

VISITOR = ("93.184.216.34", 41234)
OWNER = ("127.0.0.1", 41234)
GOOD_PASSWORD = "correct-horse-battery-staple"

# spec「四区：各自的 slot 从哪来、能看多少」那张表的机器可读版本。
IDENTITY_MAY_REACH = {
    ("POST", "/api/auth/login"),
    ("POST", "/api/auth/logout"),
    ("POST", "/api/auth/password"),
    ("GET", "/api/auth/me"),
    # 20260818-recipe-serving-runtime Phase 4：按名单开放之后，门口目录必须按人算，
    # 否则要么列出这个人点不开的卡片，要么把「有哪些页面、谁在名单上」讲给每个登录用户听。
    # 只读，且只回这位调用者自己进得去的那些。
    ("GET", "/api/auth/pages"),
}

# 身份区绝不能碰的，每一条都等价于在这台机器上执行代码。
AMOUNTS_TO_CODE_EXECUTION = [
    ("GET", "/api/file?path=/etc/passwd"),
    ("POST", "/api/file?path=/tmp/x"),
    ("POST", "/api/agent"),
    ("POST", "/api/agent/attached"),
    ("POST", "/api/recipes/anything/run"),
    ("POST", "/api/recipes/anything/run-async"),
    ("POST", "/api/pa/chat"),
]


@pytest.fixture
def app(tmp_path, monkeypatch):
    from frago.server.app import create_app

    monkeypatch.setattr(ident, "USERS_PATH", tmp_path / "users.json")
    monkeypatch.setattr(ident, "SESSIONS_DIR", tmp_path / "login-sessions")
    monkeypatch.setattr(ident, "USER_STATE_DIR", tmp_path / "app-state-users")
    monkeypatch.setattr(security, "TOKEN_PATH", tmp_path / "server-token")
    monkeypatch.delenv("FRAGO_SIGNUP_GATE", raising=False)
    monkeypatch.delenv("FRAGO_BEHIND_PROXY", raising=False)
    security.ensure_token()
    ident.reset_rate_limits()
    yield create_app()
    ident.reset_rate_limits()


@pytest.fixture
def visitor(app):
    client = TestClient(app, client=VISITOR)
    client.post("/api/auth/login", json={"email": "a@x.com", "password": GOOD_PASSWORD})
    return client


class TestTheClosedList:
    def test_the_list_has_not_quietly_grown(self):
        """加端点很容易，加进匿名区或身份区应该很难。

        这条不测行为，测的是「有没有人在没改 spec 的情况下动了这张表」。
        改动是合法的，但必须是被看见的改动。
        """
        assert security._IDENTITY_ENDPOINTS >= IDENTITY_MAY_REACH
        extra = {
            (method, path)
            for method, path in security._IDENTITY_ENDPOINTS
            if (method, path) not in IDENTITY_MAY_REACH and method != "HEAD"
        }
        assert not extra, f"身份区白名单多了没在 spec 里的条目：{extra}"

    def test_the_reset_list_is_a_narrowing_of_the_identity_list(self):
        """重置过的账号能到的地方，必须是身份区的子集。它是一次收窄，
        不是第二张各写各的名单——多出一条就是在身份区之外开了个口。"""
        assert security._MUST_CHANGE_ENDPOINTS < security._IDENTITY_ENDPOINTS
        assert not any(path.endswith("/pages") for _, path in security._MUST_CHANGE_ENDPOINTS)

    def test_the_anonymous_list_holds_only_the_doors_that_were_argued_for(self):
        """攻击面按「匿名能触发的动作」数。多一个就要重新论证一次。

        三扇，各自的理由写在 `_ANON_POST` 上：登录是唯一的入口；vibe teaming 那扇
        收的是连接码，而两台个人机器手里只有连接码——没有这台机器的 token，也没有
        这台机器上的账号，所以它不可能走登录那扇；官网首屏观众指令那扇同理，看直播
        的观众两样都没有，而它只放行到 `frago_home` 自己的页面路径。

        第三条曾经写作 `("POST", "/api/submit_request")`——那是 nginx 改写**之前**
        的名字，本机没有对应路由（实测 404），已在收口时删除。真正到达 frago 的是
        改写之后的 `/app/frago_home/api/submit_request`，也就是这里留下的这条。

        这条断言是一张闸门，不是一个计数:再加一扇就要先在那里写清为什么,然后才
        改这里。"""
        assert set(security._ANON_POST) == {
            ("POST", "/api/auth/login"),
            ("POST", "/api/teaming"),
            ("POST", "/app/frago_home/api/submit_request"),
        }

    def test_the_anonymous_list_does_not_contain_a_preflight(self):
        assert not any(method == "OPTIONS" for method, _ in security._ANON_POST)


class TestAnonymousPostRate:
    """The anonymous POST door is the only write an unauthenticated caller has.

    Its protection used to be entirely the recipe's own business logic — is the
    field empty, is the queue full — and a check that runs after the request has
    been accepted is a counter, not a limit. `_ANON_POST`'s own comment asks for
    a limiter before the judgement; nothing was calling one.
    """

    @pytest.fixture
    def anon_app(self, tmp_path, monkeypatch):
        from fastapi import FastAPI

        from frago.server.security import AccessZoneMiddleware

        monkeypatch.setattr(security, "TOKEN_PATH", tmp_path / "server-token")
        security.ensure_token()
        security.reset_anon_post_limit()

        application = FastAPI()

        @application.post("/app/{name}/api/{mode}")
        async def anon_door(name: str, mode: str):
            return {"reached": True}

        application.add_middleware(AccessZoneMiddleware)
        yield application
        security.reset_anon_post_limit()

    def test_a_flood_from_one_address_is_eventually_429(self, anon_app, monkeypatch):
        monkeypatch.setattr(
            security, "ANON_POST_LIMIT", ident.RateLimiter(3, 60), raising=False)
        client = TestClient(anon_app, client=VISITOR)
        codes = [
            client.post("/app/frago_home/api/submit_request", json={"content": "hi"}).status_code
            for _ in range(8)
        ]
        assert codes[0] == 200, "the burst must go through before the wall"
        assert 429 in codes, codes

    def test_a_different_address_keeps_its_own_bucket(self, anon_app, monkeypatch):
        monkeypatch.setattr(
            security, "ANON_POST_LIMIT", ident.RateLimiter(2, 60), raising=False)
        noisy = TestClient(anon_app, client=VISITOR)
        for _ in range(6):
            noisy.post("/app/frago_home/api/submit_request", json={"content": "hi"})
        assert noisy.post(
            "/app/frago_home/api/submit_request", json={"content": "hi"}
        ).status_code == 429

        quiet = TestClient(anon_app, client=("93.184.216.35", 55555))
        assert quiet.post(
            "/app/frago_home/api/submit_request", json={"content": "hi"}
        ).status_code == 200

    def test_the_owner_is_never_counted(self, anon_app, monkeypatch):
        # Loopback with no proxy header is the local zone, which never reaches
        # the anonymous branch at all — a bucket of one would wall off a visitor
        # on its first request, and the owner must be untouched by it.
        monkeypatch.setattr(
            security, "ANON_POST_LIMIT", ident.RateLimiter(1, 60), raising=False)
        owner = TestClient(anon_app, base_url="http://127.0.0.1:8093", client=OWNER)
        codes = [
            owner.post("/app/frago_home/api/submit_request", json={"content": "hi"}).status_code
            for _ in range(5)
        ]
        assert 429 not in codes, codes

    def test_a_path_outside_the_anonymous_list_is_refused_not_counted(
            self, anon_app, monkeypatch):
        """The limiter only ever sees a request the list already admitted.

        Anything else is a 401 from the gate — the limit must not turn an
        unauthorised path into a 429, which would say "this endpoint exists and
        you are being throttled on it".
        """
        monkeypatch.setattr(
            security, "ANON_POST_LIMIT", ident.RateLimiter(1, 60), raising=False)
        client = TestClient(anon_app, client=VISITOR)
        codes = [
            client.post("/app/some_other_recipe/api/write", json={}).status_code
            for _ in range(4)
        ]
        assert set(codes) == {401}, codes


class TestASignedInVisitorIsNotAWeakenedOwner:
    @pytest.mark.parametrize(("method", "path"), AMOUNTS_TO_CODE_EXECUTION)
    def test_code_execution_stays_behind_the_token(self, visitor, method, path):
        assert visitor.request(method, path).status_code == 401

    @pytest.mark.parametrize(
        "path", ["/api/status", "/api/recipes", "/api/settings", "/viewer/", "/browser/", "/"]
    )
    def test_the_rest_of_the_server_is_not_thrown_in(self, visitor, path):
        assert visitor.get(path).status_code == 401

    def test_the_websocket_is_not_part_of_the_bargain(self, visitor):
        from starlette.websockets import WebSocketDisconnect

        with pytest.raises(WebSocketDisconnect), visitor.websocket_connect("/ws"):
            pass


class TestWhatTheZoneDoesGive:
    def test_the_endpoints_on_the_list_answer(self, visitor):
        assert visitor.get("/api/auth/me").status_code == 200

    def test_signing_out_is_reachable_while_signed_in(self, visitor):
        assert visitor.post("/api/auth/logout", json={}).status_code == 200


class TestTheOwnerIsUnaffected:
    def test_loopback_still_reaches_everything(self, app):
        owner = TestClient(app, base_url="http://127.0.0.1:8093", client=OWNER)
        assert owner.get("/api/status").status_code == 200


class TestPerAccountRequestRate:
    """The limit nginx cannot express: one signed-in account, however many
    addresses it comes from, is held to a request rate of its own.

    The bucket is sized for production (a burst of hundreds, refilling every
    minute); here it is swapped for a tiny one so the wall is a few requests
    away rather than a few hundred.
    """

    def test_a_flood_from_one_account_is_eventually_429(self, app, monkeypatch):
        monkeypatch.setattr(ident, "VISITOR_REQUEST_LIMIT", ident.RateLimiter(5, 60))
        client = TestClient(app, client=VISITOR)
        client.post("/api/auth/login", json={"email": "a@x.com", "password": GOOD_PASSWORD})
        codes = [client.get("/api/auth/me").status_code for _ in range(12)]
        assert codes[0] == 200, "the burst must go through before the wall"
        assert 429 in codes, codes

    def test_the_owner_is_never_counted(self, app, monkeypatch):
        # A bucket of one: a single visitor request would exhaust it. The owner
        # (loopback, no proxy header) is the local zone, carries no account id,
        # and never touches this bucket.
        monkeypatch.setattr(ident, "VISITOR_REQUEST_LIMIT", ident.RateLimiter(1, 60))
        owner = TestClient(app, base_url="http://127.0.0.1:8093", client=OWNER)
        codes = [owner.get("/api/status").status_code for _ in range(5)]
        assert 429 not in codes, codes

    def test_a_different_account_is_not_touched_by_the_flood(self, app, monkeypatch):
        monkeypatch.setattr(ident, "VISITOR_REQUEST_LIMIT", ident.RateLimiter(3, 60))
        a = TestClient(app, client=VISITOR)
        a.post("/api/auth/login", json={"email": "a@x.com", "password": GOOD_PASSWORD})
        for _ in range(6):
            a.get("/api/auth/me")
        assert a.get("/api/auth/me").status_code == 429, "account A should be walled off by now"

        b = TestClient(app, client=("93.184.216.35", 55555))
        b.post("/api/auth/login", json={"email": "b@x.com", "password": GOOD_PASSWORD})
        assert b.get("/api/auth/me").status_code == 200, "B's stream is its own"
