"""虚拟桌面舞台的单测。原件是配方目录里的 test_agent_os.py（自造 harness），
搬进本体时改成 pytest；验的事情一条没减，基类那几条换成了搬家之后的对应物。

⚠ **这台机器上舞台是常驻的**：broker 在 8770、tmux 会话叫 frago-stage、
9222 上还住着演员浏览器。测试碰它们就等于在人干活的时候把画面掐了。所以
subprocess / urllib / time / shutil **全部换成模块全局上的假货**——
换名字而不是 patch 深层函数：漏了哪条路会当场 AttributeError，
不会静默走到真端口、真进程上去。落点一律临时目录。

    真进程：0 个（数 FakeSubprocess.popen）
    真请求：0 条（FakeNet 记下每一条 URL，一条都没出去）
    真注册表：不碰（registry 用的是真语义，落点被顶成临时目录）

验的是看输出看不出来的事：

  · 端口上已经活着就复用，一次子进程都不起
  · broker 用 frago 自己的解释器按模块起，不再是 `uv run broker.py`
  · 桌面页地址只由 health.expected_desktop_url 算
  · 算出来的地址随 cfg 交给 broker——录制机位打开的就是它
  · uiVersion 是资产内容的函数（wheel 里 mtime 会被归一化，从前那个口径失效）
  · 不传 open 时要核对 content_id，别人那块荧幕不算数
  · 自检恒不抛异常：查不了就 unavailable，up 照常成功
"""

from __future__ import annotations

import asyncio
import json
import types
from pathlib import Path

import pytest

from frago.desktop import broker, health, refs, registry, stage

CONTENT_ID = registry.content_id_for("default")
DESKTOP_URL = health.expected_desktop_url(CONTENT_ID)

UP_FIELDS = {
    "success", "id", "url", "instance", "runtime", "control", "status",
    "content_id", "tmux_session", "browser_opened", "screen_reused",
    "health", "hint",
}

LIVE_BROKER = {
    "pid": 68848, "content_id": CONTENT_ID, "clients_count": 1,
    "clients": [{"primary": True, "contentId": CONTENT_ID, "instanceId": "default"}],
    "layout_reported": True, "ui_ready": True, "frame_age_sec": 0.4,
    "actor_viewport": {"w": 1280, "h": 800}, "focus": "browser",
    "windows_open": ["term", "browser"], "foreign_clients": [],
    "duplicate_clients": [], "stale_clients": [],
    "cdp_ports": {"stage": 9222, "record": 9223},
    "recorder": {"recording": False},
}

NOBODY = {**LIVE_BROKER, "clients_count": 0, "clients": []}


# ── 桩点：换掉模块全局，别去 patch 深层函数 ──────────────────────────────

class FakeClock:
    """顶掉 time：sleep 不真等，只记账。

    time() 跟着 sleep 的次数走（一次算 1 秒），所以 `deadline = time() + 90`
    这种写法在假时钟下照样收敛——90 次 sleep 之后就到点，实测零等待。
    """

    def __init__(self):
        self.sleeps: list[float] = []

    def sleep(self, seconds):
        self.sleeps.append(seconds)

    def monotonic(self):
        return float(len(self.sleeps))

    def time(self):
        return 1756270000.0 + len(self.sleeps)

    def strftime(self, *a, **k):
        import time as _t
        return _t.strftime(*a, **k)


class FakeProc:
    def __init__(self, pid=4242):
        self.pid = pid


class FakeSubprocess:
    """顶掉 subprocess：一个真进程都不起。

    stage 只用 Popen（起 broker）。哪天有人在这儿加了 subprocess.run，
    下面那句 AssertionError 会当场把它喊出来——而不是让测试安静地去跑真命令。
    """

    def __init__(self):
        self.popen: list[dict] = []

    def Popen(self, argv, **kw):  # noqa: N802 顶的就是 subprocess.Popen 这个名字
        self.popen.append({"argv": list(argv), "kw": kw})
        return FakeProc()

    def run(self, *a, **k):
        raise AssertionError("stage 走到了 subprocess.run —— 测试里不许起真进程")


class FakeShutil:
    """顶掉 shutil：stage 只用 which("tmux") 探本机有没有终端。"""

    def __init__(self, tmux=True):
        self.tmux = tmux
        self.calls: list[str] = []

    def which(self, name):
        self.calls.append(name)
        return "/opt/homebrew/bin/tmux" if self.tmux else None


class FakeResponse:
    def __init__(self, payload):
        self._raw = json.dumps(payload, ensure_ascii=False).encode()

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _fake_request(urlopen, **kwargs):
    def build_opener(proxy_handler):
        assert proxy_handler == {}
        return types.SimpleNamespace(open=urlopen)

    return types.SimpleNamespace(urlopen=urlopen, ProxyHandler=lambda proxies: proxies,
                                 build_opener=build_opener, **kwargs)


class FakeNet:
    """顶掉 urllib：一条真请求都出不去。

    8770 上住着人正在用的那台 broker，测试打过去就是在碰真舞台；
    registry 自己也有一份 urllib（探活用），一并换掉。
    """

    def __init__(self):
        self.request = _fake_request(self._urlopen)
        self.error = types.SimpleNamespace(URLError=OSError, HTTPError=OSError)
        self.calls: list[str] = []
        self._fixed = None
        self._queue = None

    def serve(self, status):
        self._fixed, self._queue = status, None

    def serve_sequence(self, items):
        self._fixed, self._queue = None, list(items)

    def _next(self):
        if self._queue:
            item = self._queue.pop(0)
            if not self._queue:
                self._fixed = item
            return item
        return self._fixed

    def _urlopen(self, url, timeout=None):
        self.calls.append(str(url))
        status = self._next()
        if status is None:
            raise OSError(f"connection refused: {url}")
        return FakeResponse(status)


class FakeCompleted:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class FakeHealthSubprocess:
    """顶掉 health 里的 subprocess：自检那一项要 `tmux capture-pane`。

    真跑它会去抓人正在用的那个 frago-stage 会话——读是无害的，但既然规矩是
    「不碰真舞台」，就一条都不碰。
    """

    def __init__(self, returncode=0, boom=None):
        self.returncode = returncode
        self.boom = boom
        self.calls: list[list[str]] = []

    def run(self, argv, **kw):
        self.calls.append(list(argv))
        if self.boom is not None:
            raise self.boom
        return FakeCompleted(self.returncode, stdout="frago@stage ~ %\n")


class FakeAppState:
    """顶掉 app_state：页面状态记下来，不落盘。

    真 publish 会写 ~/.frago/app-state/agent_os/default.json —— 那是人手里
    那张桌面页正在读的文件。
    """

    def __init__(self):
        self.published: list[tuple[str, dict, str]] = []

    def publish(self, name, state, slot="default"):
        self.published.append((name, state, slot))
        return Path("/dev/null")


class Stage:
    """一台全是假货的舞台。属性就是各路通话记录。"""

    def __init__(self, data: Path):
        self.data = data
        self.shutil = FakeShutil()
        self.subprocess = FakeSubprocess()
        self.clock = FakeClock()
        self.net = FakeNet()
        self.app_state = FakeAppState()
        self.opened: list[str] = []
        self.open_ok = True

    @property
    def published(self):
        return self.app_state.published


@pytest.fixture
def st(tmp_path, monkeypatch):
    """摆好一台全是假货的舞台，落点是本用例专属的临时目录。

    每个用例一个新目录：共用一个目录时，前一个用例写下的注册表记录会让后一个
    用例「碰巧通过」，而且是那种改了顺序才暴露的通过。
    """
    data = tmp_path / "landing"
    data.mkdir()
    fake = Stage(data)

    # 落点：顶掉 registry 自己求落点那一步。真的求出来会指向人正在用的台账。
    monkeypatch.setattr(registry, "_instances_dir", lambda: data)

    monkeypatch.setattr(stage, "shutil", fake.shutil)
    monkeypatch.setattr(stage, "subprocess", fake.subprocess)
    monkeypatch.setattr(stage, "time", fake.clock)
    monkeypatch.setattr(stage, "urllib", fake.net)
    monkeypatch.setattr(stage, "app_state", fake.app_state)
    # 注册表探活也走 urllib，一并换掉：真打到 8770 上就是在碰真 broker。
    monkeypatch.setattr(registry, "urllib", fake.net)
    monkeypatch.setattr(health, "subprocess", FakeHealthSubprocess())
    # 自检会扫 ~/.frago/profiles/ 底下的品牌目录找孤儿 profile。把那个根换到落点
    # 底下，免得测试结果被这台机器上真实的 profile 目录左右。
    monkeypatch.setattr(
        "frago.browser.cdp.launcher.NEW_PROFILE_ROOT", data / "profiles")

    def _open(url):
        fake.opened.append(url)
        return fake.open_ok

    monkeypatch.setattr("frago.viewer.browser.open_url", _open)
    return fake


def item(report, name):
    return next((c for c in report["checks"] if c["item"] == name), None)


def looks_like_path(value, where=""):
    """挑出所有看起来像路径的字符串。判据抄自配方基类的 _refuse_paths。"""
    import re
    pattern = re.compile(r"^(/|~/|\.{1,2}/|[A-Za-z]:[\\/])")
    out = []
    if isinstance(value, dict):
        for k, v in value.items():
            out += looks_like_path(v, f"{where}.{k}" if where else str(k))
    elif isinstance(value, list):
        for i, v in enumerate(value):
            out += looks_like_path(v, f"{where}[{i}]")
    elif isinstance(value, str) and pattern.match(value.strip()):
        out.append((where, value[:60]))
    return out


# ── 对外承诺：改了就收不回来 ──────────────────────────────────────────────

def test_content_id_is_stable():
    """桌面页的门牌号。它一变，人手里那个标签页就永远等不到画面。"""
    assert CONTENT_ID == "bc98c2f8114b"
    assert DESKTOP_URL == "http://127.0.0.1:8093/app/agent_os"


def test_landing_spot_name_unchanged():
    """落点名字不能换：369 个片子和台账都挂在 agent_os 这个名字上。"""
    assert registry.DATA_NAME == "agent_os"
    assert stage.APP_NAME == "agent_os"


def test_instances_dir_no_longer_reads_env(monkeypatch):
    """落点自己求，不再等谁用环境变量交代——那份口头约定烂过 4005 次。"""
    monkeypatch.delenv("FRAGO_RECIPE_DATA_DIR", raising=False)
    monkeypatch.setattr(
        "frago.recipes.context.default_identity", lambda **kw: "someone")
    assert registry._instances_dir().name == "agent_os"
    assert registry._instances_dir().parent.name == "recipe-data"


# ── 致命，且零副作用 ──────────────────────────────────────────────────────

def assert_no_side_effects(st: Stage):
    """致命的时候，一件事都不许发生过。"""
    assert st.published == []
    assert st.subprocess.popen == []
    assert st.opened == []
    assert list(st.data.iterdir()) == []


def test_no_tmux_is_fatal_before_anything_else(st):
    st.shutil.tmux = False
    st.net.serve(None)
    with pytest.raises(stage.StageFailed, match="tmux"):
        stage.up()
    assert_no_side_effects(st)


def test_only_default_id_accepted(st):
    st.net.serve(None)
    with pytest.raises(stage.StageFailed, match="stage2"):
        stage.up({"id": "stage2"})
    assert_no_side_effects(st)


def test_actor_mode_has_exactly_two_settings(st):
    st.net.serve(None)
    with pytest.raises(stage.StageFailed) as err:
        stage.up({"actor_mode": "offscreen"})
    msg = str(err.value)
    assert "headless" in msg and "head" in msg
    # offscreen 是撤掉的那一档，MUST 点名，NEVER 悄悄当默认值处理。
    assert "offscreen" in msg
    assert_no_side_effects(st)


# ── 拉 broker ─────────────────────────────────────────────────────────────

def test_live_port_is_reused_without_starting_a_process(st, caplog):
    st.net.serve(LIVE_BROKER)
    with caplog.at_level("INFO", logger="frago.desktop.stage"):
        out = stage.up()
    assert out["success"] is True
    # 两个 broker 抢同一个 tmux 会话会互相 kill。
    assert st.subprocess.popen == []
    assert any("复用" in r.getMessage() for r in caplog.records)
    assert all(u.startswith("http://127.0.0.1:8770/status") for u in st.net.calls)


def test_up_receipt_fields_are_verbatim(st):
    st.net.serve(LIVE_BROKER)
    out = stage.up()
    assert set(out) == UP_FIELDS
    # 地址算式只有一处。localhost 那个串一旦混进来，自检从此每次都报「地址变了」。
    assert out["url"] == DESKTOP_URL
    assert "localhost" not in json.dumps(out, ensure_ascii=False)
    assert out["control"] == "http://127.0.0.1:8770/control"
    assert out["status"] == "http://127.0.0.1:8770/status"
    assert out["content_id"] == CONTENT_ID
    assert out["tmux_session"] == "frago-stage"
    assert set(out["instance"]) == set(registry.IDENTITY_FIELDS)
    assert set(out["runtime"]) == set(registry.RUNTIME_FIELDS)
    assert out["instance"]["desktop_url"] == DESKTOP_URL
    assert (st.data / "default.json").is_file()
    assert out["screen_reused"] is True and out["browser_opened"] is False
    assert st.opened == []


def test_published_state_is_five_render_fields_and_no_path(st):
    st.net.serve(LIVE_BROKER)
    stage.up()
    assert len(st.published) == 1
    name, state, slot = st.published[0]
    assert name == "agent_os"
    assert set(state) == {"brokerWs", "desktop", "uiVersion", "contentId", "instanceId"}
    assert state["brokerWs"] == "ws://127.0.0.1:8770/stream"
    assert state["desktop"] == {"w": 1920, "h": 1080}
    # contentId 是荧幕归属的依据，instanceId 是人读得懂的名字。两个都写，缺一不可。
    assert state["contentId"] == CONTENT_ID
    assert state["instanceId"] == "default"
    assert slot == "default"
    # 页面是前端、模块是后端，前端不碰后端的文件系统。
    assert looks_like_path(state) == []


def test_broker_starts_with_fragos_own_interpreter(st):
    # 第一次探（起之前）没人应答，起完之后第二次探还没就绪，第三次活了。
    st.net.serve_sequence([None, None, LIVE_BROKER])
    out = stage.up()
    assert len(st.subprocess.popen) == 1, "恰好起了一次 broker，不是每秒起一次"
    popen = st.subprocess.popen[0]
    # 从前是 `uv run broker.py`，靠文件头的 PEP 723 块现装依赖。那个块随搬家
    # 去掉了，改由 frago 自己的解释器按模块起。
    assert popen["argv"][0].endswith(("python", "python3", "python3.13"))
    assert popen["argv"][1:3] == ["-m", "frago.desktop.broker"]
    assert popen["kw"]["cwd"] == str(Path(stage.__file__).resolve().parent)
    # broker 不跟着调用方进程一起走。
    assert popen["kw"].get("start_new_session") is True
    assert "env" not in popen["kw"]
    assert popen["kw"].get("stdout") is popen["kw"].get("stderr")
    assert (st.data / "broker.log").is_file()

    cfg = json.loads(popen["argv"][3])
    # 录制机位打开的就是它。不交代的话机位拍的不是舞台，而 record.stop 照常报成功。
    assert cfg["desktop_url"] == DESKTOP_URL
    assert Path(cfg["clips_dir"]).is_relative_to(st.data)
    assert cfg["content_id"] == CONTENT_ID
    assert cfg["ui_version"] == stage.ui_version()
    assert (cfg["port"], cfg["stage_port"], cfg["record_port"]) == (8770, 9222, 9223)
    assert cfg["actor_headless"] is True
    assert out["success"] is True


def test_broker_never_ready_is_fatal_and_names_the_log(st):
    st.net.serve_sequence([None])          # 端口一直没人应答
    with pytest.raises(stage.StageFailed) as err:
        stage.up()
    assert str(st.data / "broker.log") in str(err.value)
    assert len(st.subprocess.popen) == 1, "只起了一次进程，没有反复重起"
    # 等了 90 次，一秒一次，且一秒都没真等。
    assert len(st.clock.sleeps) == 90
    assert set(st.clock.sleeps) == {1}


# ── uiVersion ─────────────────────────────────────────────────────────────

def test_ui_version_is_a_function_of_asset_content(tmp_path, monkeypatch):
    """口径必须是内容，不能是 mtime。

    wheel 里每个条目的时间戳被归一化成固定值，装完之后 mtime 至多是安装时刻——
    两个内容不同的 frago 版本完全可能算出同一个数，而 broker 拿它做**相等**比对，
    一样就当成同一版资产，旧标签的几何照收，画面变形而没有一处报错。
    """
    fake_assets = tmp_path / "assets"
    fake_assets.mkdir()
    (fake_assets / "index.html").write_text("<html>")
    (fake_assets / "app.js").write_text("let a=1")
    monkeypatch.setattr(stage, "ASSETS_DIR", fake_assets)

    first = stage.ui_version()
    # 只碰 mtime，不碰内容：版本号 MUST 不动。
    import os as _os
    _os.utime(fake_assets / "app.js", (1_700_000_000, 1_700_000_000))
    assert stage.ui_version() == first

    # 内容改了：版本号 MUST 动。
    (fake_assets / "app.js").write_text("let a=2")
    assert stage.ui_version() != first

    # 文件名也进哈希：少一个文件、改一个名字，都是资产变了。
    (fake_assets / "app.js").rename(fake_assets / "app2.js")
    assert stage.ui_version() != first


def test_ui_version_survives_a_javascript_round_trip():
    """桌面页把这个数原样带回来比对，超过 2^53 就不再是精确整数。"""
    version = stage.ui_version()
    assert isinstance(version, int)
    assert 0 < version < 2 ** 53


def test_missing_assets_are_fatal(tmp_path, monkeypatch):
    monkeypatch.setattr(stage, "ASSETS_DIR", tmp_path / "nope")
    with pytest.raises(stage.StageFailed, match="assets 目录不存在"):
        stage.ui_version()
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setattr(stage, "ASSETS_DIR", empty)
    with pytest.raises(stage.StageFailed, match="一个常规文件都没有"):
        stage.ui_version()


# ── 开不开桌面页 ──────────────────────────────────────────────────────────

def test_probe_must_check_content_id(st):
    """探到的是**别人**那台 broker（primary 是别人的荧幕）→ 不算复用。"""
    st.net.serve({**LIVE_BROKER, "content_id": "ffffffffffff",
                  "clients": [{"primary": True, "contentId": "ffffffffffff",
                               "instanceId": "someone-else"}]})
    out = stage.up()
    assert out["screen_reused"] is False
    assert out["browser_opened"] is True
    assert st.opened == [DESKTOP_URL]


def test_no_screen_attached_opens_a_tab(st):
    st.net.serve(NOBODY)
    out = stage.up()
    assert out["screen_reused"] is False and out["browser_opened"] is True


def test_failing_to_open_is_not_fatal(st, caplog):
    st.net.serve(NOBODY)
    st.open_ok = False
    with caplog.at_level("WARNING", logger="frago.desktop.stage"):
        out = stage.up()
    assert out["success"] is True and out["browser_opened"] is False
    assert any(DESKTOP_URL in r.getMessage() for r in caplog.records)


def test_explicit_open_wins(st):
    st.net.serve(NOBODY)
    out = stage.up({"open": False})
    assert out["browser_opened"] is False and out["screen_reused"] is False
    assert st.opened == [], "open=false 连探都不探"


def test_explicit_open_true_always_opens_a_new_tab(st):
    st.net.serve(LIVE_BROKER)
    out = stage.up({"open": True})
    assert out["browser_opened"] is True and out["screen_reused"] is False
    assert st.opened == [DESKTOP_URL]


# ── 自检 ──────────────────────────────────────────────────────────────────

def test_health_never_raises(st, monkeypatch):
    """某一项自己出错，up 照样成功，那一项标 unavailable，NEVER 当 pass。"""
    monkeypatch.setattr(health, "subprocess",
                        FakeHealthSubprocess(boom=RuntimeError("tmux 炸了")))
    st.net.serve(LIVE_BROKER)
    out = stage.up()
    assert out["success"] is True
    assert item(out["health"], "tmux_session")["level"] == "unavailable"
    assert len(out["health"]["checks"]) == 8
    assert out["health"]["unavailable_count"] >= 1


def test_health_guard_covers_every_check(st, monkeypatch):
    """换一项抛异常，结论一样——_guard 这道网不是只包住了 tmux 那一条。"""
    def boom():
        raise OSError("目录读不了")

    monkeypatch.setattr(health, "check_orphan_profiles", boom)
    st.net.serve(LIVE_BROKER)
    out = stage.up()
    assert out["success"] is True
    assert item(out["health"], "orphan_profiles")["level"] == "unavailable"


def test_health_reads_this_runs_clips_dir_not_the_ledgers(st, monkeypatch):
    """旧登记文件残留的死路径 clips_dir 不得出现在回执里，自检必须用运行时落点。"""
    import os

    from frago.desktop import aos

    st.net.serve(LIVE_BROKER)
    monkeypatch.setattr(aos, "urllib", st.net)
    legacy_record = {
        "id": "default",
        "content_id": CONTENT_ID,
        "desktop_url": DESKTOP_URL,
        "clips_dir": "/nowhere/agent-os/clips",
        "tmux_session": "frago-stage",
        "created_at": "2026-07-22T13:20:47+0800",
        "pid": os.getpid(),
        "port": 8770,
        "status": "running",
        "started_at": "2026-07-22T13:20:47+0800",
        "heartbeat_at": "2026-07-22T13:20:47+0800",
        "desired": "running",
    }
    (st.data / "default.json").write_text(json.dumps(legacy_record, ensure_ascii=False))
    (st.data / "clips").mkdir()
    (st.data / "clips" / "demo.mp4").write_bytes(b"x" * 10)

    for receipt in (
        stage.status(),
        aos.cmd_status(registry.read_instance("default")),
        stage.up(),
    ):
        assert "clips_dir" not in receipt["instance"]
        assert set(receipt["instance"]) == set(registry.IDENTITY_FIELDS)
        assert "/nowhere/agent-os/clips" not in json.dumps(receipt, ensure_ascii=False)
        assert receipt["instance"]["created_at"] == "2026-07-22T13:20:47+0800"
        assert receipt["instance"]["content_id"] == CONTENT_ID
        assert receipt["instance"]["desktop_url"] == DESKTOP_URL
        clips = item(receipt["health"], "clips")
        assert clips["path"] == str(st.data / "clips")
        assert clips["files"] == 1, "数到的是真片子，不是对着空气报「还没录过」"


def test_legacy_registry_file_status_is_read_only_and_up_strips_stale_clips_dir(st):
    """status 只读不改旧台账文件；up 剥离残留 clips_dir 且保留原有门牌号。"""
    st.net.serve(LIVE_BROKER)
    legacy_raw = json.dumps({
        "id": "default",
        "content_id": CONTENT_ID,
        "desktop_url": DESKTOP_URL,
        "clips_dir": "/nowhere/agent-os/clips",
        "tmux_session": "frago-stage",
        "created_at": "2026-07-22T13:20:47+0800",
        "pid": None,
        "port": 8770,
        "status": "stopped",
        "started_at": None,
        "heartbeat_at": None,
        "desired": "stopped",
    }, ensure_ascii=False)
    (st.data / "default.json").write_text(legacy_raw)

    status_out = stage.status()
    assert (st.data / "default.json").read_text() == legacy_raw
    assert "clips_dir" not in status_out["instance"]
    assert "clips_dir" not in (registry.read_instance("default") or {})

    up_out = stage.up()
    assert "clips_dir" not in up_out["instance"]
    assert up_out["instance"]["created_at"] == "2026-07-22T13:20:47+0800"
    persisted = json.loads((st.data / "default.json").read_text())
    assert "clips_dir" not in persisted
    assert persisted["created_at"] == "2026-07-22T13:20:47+0800"


def test_new_registry_identity_excludes_clips_dir(st):
    """clips_dir 已移出 IDENTITY_FIELDS，新建实例不再写入该字段。"""
    assert "clips_dir" not in registry.IDENTITY_FIELDS
    rec = registry.ensure_identity(
        "default",
        desktop_url=DESKTOP_URL,
        tmux_session="frago-stage",
        clips_dir="/should/be/ignored",
    )
    assert "clips_dir" not in rec
    persisted = json.loads((st.data / "default.json").read_text())
    assert "clips_dir" not in persisted


def test_no_desktop_page_is_warned_but_not_fatal(st, caplog):
    st.net.serve({**NOBODY, "ui_ready": False, "layout_reported": False})
    with caplog.at_level("WARNING", logger="frago.desktop.stage"):
        out = stage.up({"open": False})
    assert out["success"] is True
    assert item(out["health"], "ui_ready")["level"] == "warn"
    assert out["health"]["warn_count"] >= 1
    assert out["health"].get("agent_must_respond")
    assert any("桌面页" in r.getMessage() for r in caplog.records)


# ── 自检：白名单外端口留下的 profile ──────────────────────────────────────

@pytest.fixture
def profile_root(tmp_path, monkeypatch):
    """profile 目录的根换到落点底下。

    真去扫人这台机器上的 profiles/ 的话，测试结果就随本机装过哪些浏览器变，
    而那正是这条检查要报告的东西，不是它该依赖的东西。
    """
    root = tmp_path / "profiles"
    monkeypatch.setattr("frago.browser.cdp.launcher.NEW_PROFILE_ROOT", root)
    return root


def test_orphan_profiles_ignores_the_whitelisted_ports(profile_root):
    """9222 是演员、9223 是机位，两台自己的目录都在白名单里。"""
    for brand in ("cft", "edge"):
        (profile_root / brand / "9222").mkdir(parents=True)
        (profile_root / brand / "9223").mkdir(parents=True)
    out = health.check_orphan_profiles()
    assert out["level"] == "ok"
    assert out["orphans"] == []


def test_orphan_profiles_ignores_non_port_directories(profile_root, monkeypatch):
    """<浏览器>/extension 是扩展后端的落点，不是端口。

    按「白名单外一律算孤儿」来判，这个目录每次自检都会被报出来，而修法写着
    「直接删除 <路径>」——照着做删掉的是扩展后端自己的 profile。
    同一个根里另放一个真越界的端口：它在名单上，extension 不在，一次比出两件事。
    """
    monkeypatch.setattr(health, "_port_listening", lambda port: False)
    (profile_root / "cft" / "extension").mkdir(parents=True)
    (profile_root / "cft" / "9225").mkdir(parents=True)
    out = health.check_orphan_profiles()
    assert out["level"] == "warn"
    assert out["orphans"] == ["cft/9225"], "extension 不是端口，不该进这个名单"


def test_orphan_profiles_reports_a_stray_port_in_any_brand(profile_root,
                                                           monkeypatch):
    """品牌换过一次（Edge → cft）。

    写死品牌的那版只看得见它自己那个品牌底下的东西，别的品牌里留着什么都报不
    出来，而它照旧回一句「只有白名单内的端口」。
    """
    monkeypatch.setattr(health, "_port_listening", lambda port: False)
    (profile_root / "cft" / "9222").mkdir(parents=True)      # 白名单内，跳过
    (profile_root / "chromium" / "9300").mkdir(parents=True)
    (profile_root / "edge" / "9225").mkdir(parents=True)
    out = health.check_orphan_profiles()
    assert out["level"] == "warn"
    assert out["orphans"] == ["chromium/9300", "edge/9225"]
    assert out["alive"] == []
    assert str(profile_root / "edge" / "9225") in out["how_to_fix"]
    assert str(profile_root / "chromium" / "9300") in out["how_to_fix"]


def test_orphan_profiles_alive_stray_says_to_stop_it_first(profile_root,
                                                           monkeypatch):
    """端口还在听，说明那台残留还活着——修法必须先停进程再删目录。

    顺序反了就是跟一个正写着自己 profile 的浏览器抢文件。
    """
    (profile_root / "cft" / "9225").mkdir(parents=True)
    monkeypatch.setattr(health, "_port_listening", lambda port: port == 9225)
    out = health.check_orphan_profiles()
    assert out["alive"] == ["cft/9225"]
    assert "9225" in out["how_to_fix"]
    assert "先" in out["how_to_fix"]


def test_orphan_profiles_without_a_root_is_ok(tmp_path, monkeypatch):
    """还没起过浏览器。这不是异常状态，不该报。"""
    monkeypatch.setattr("frago.browser.cdp.launcher.NEW_PROFILE_ROOT",
                        tmp_path / "profiles")
    out = health.check_orphan_profiles()
    assert out["level"] == "ok"
    assert out["orphans"] == []


# ── status ────────────────────────────────────────────────────────────────

def test_status_when_broker_is_unreachable(st):
    st.net.serve(None)                       # 端口上没人
    out = stage.status()
    assert out["broker"]["reachable"] is False
    # 不可达时其余字段一律 null，NEVER 拿 0 或 false 顶上去——「没有客户端连着」
    # 和「问不到」是两件事，补救动作也不同。
    assert all(out["broker"][k] is None for k in (
        "clients", "clients_count", "layout_reported", "ui_ready",
        "frame_age_sec", "actor_viewport", "focus", "windows_open",
        "cdp_ports", "pid", "recording"))
    assert [item(out["health"], n)["level"] for n in
            ("ui_ready", "screen_ownership", "screen_duplicates")] \
        == ["unavailable"] * 3
    assert st.subprocess.popen == []
    # 没有实例记录时 instance / runtime 如实为空，不编。
    assert set(out["instance"]) == set(registry.IDENTITY_FIELDS)
    assert all(v is None for v in out["instance"].values())
    assert out["control"] is None


def test_status_is_read_only(st):
    st.net.serve(LIVE_BROKER)
    registry.ensure_identity("default", desktop_url=DESKTOP_URL,
                             clips_dir=str(st.data / "clips"),
                             tmux_session="frago-stage")
    import os
    registry.mark_running("default", pid=os.getpid(), port=8770)
    before = (st.data / "default.json").read_text()

    out = stage.status()
    assert out["broker"]["reachable"] is True
    assert out["broker"]["clients"] == LIVE_BROKER["clients"]
    assert (out["broker"]["clients_count"], out["broker"]["layout_reported"],
            out["broker"]["ui_ready"]) == (1, True, True)
    assert out["broker"]["recording"] is False
    assert out["broker"]["cdp_ports"] == {"stage": 9222, "record": 9223}
    assert out["control"] == "http://127.0.0.1:8770/control"
    assert st.subprocess.popen == []
    assert st.published == []
    assert st.opened == []

    stage.status()
    assert (st.data / "default.json").read_text() == before


# ══════════════════════════════════════════════════════════════════════
# 以下两节验的是 broker.py，不是 stage.py。
#
# build_app(cfg) 只造对象、挂路由，lifespan 归 uvicorn 跑，所以这里依旧是
# 零进程、零请求。为保险仍把 broker 的 subprocess / urllib 换成会当场炸的
# 假货——哪天有人在 build 期加了一条真调用，测试会喊出来，而不是安静地去碰
# 人正在用的那台舞台。
# ══════════════════════════════════════════════════════════════════════

class ExplodingSubprocess:
    def run(self, *a, **k):
        raise AssertionError(f"broker 在 build 期调了 subprocess.run: {a[:1]}")

    def Popen(self, *a, **k):  # noqa: N802
        raise AssertionError(f"broker 在 build 期调了 subprocess.Popen: {a[:1]}")


class ExplodingNet:
    def _boom(self, url, **k):
        raise AssertionError(f"broker 在 build 期打了真请求: {url}")

    def __init__(self):
        self.request = _fake_request(self._boom)
        self.error = types.SimpleNamespace(URLError=OSError, HTTPError=OSError)


@pytest.fixture
def sealed_broker(tmp_path, monkeypatch):
    monkeypatch.setattr(broker, "subprocess", ExplodingSubprocess())
    monkeypatch.setattr(broker, "urllib", ExplodingNet())
    clips = tmp_path / "broker-clips"
    clips.mkdir()
    return {
        "id": "default", "port": 18770,
        "desktop": {"w": 1920, "h": 1080},
        "browser": {"w": 1280, "h": 800},
        "term": {"cols": 100, "rows": 30},
        "start_url": "about:blank",
        "desktop_url": "http://127.0.0.1:8093/app/agent_os",
        "tmux_session": "test-not-a-real-session",
        "clips_dir": str(clips),
        "stage_port": 19222, "record_port": 19223, "fps": 30,
        "content_id": "test-content", "ui_version": 1,
        "actor_headless": True,
    }


def post_control(cfg, body: dict) -> tuple[int, dict]:
    """拿到 /control 那个 handler 并调它。build_app 不跑 lifespan，世界一动不动。"""
    app = broker.build_app(dict(cfg))
    route = next(r for r in app.routes if getattr(r, "path", None) == "/control")
    resp = asyncio.run(route.endpoint(body))
    return resp.status_code, json.loads(resp.body)


class FakePage:
    """顶掉 broker.page_query / selector_is_valid：记下每一跳问了什么。

    验的正是判型——同一个字符串先被当成什么、不成再当成什么——所以要看的是
    调用序列，不是 JS 长什么样。
    """

    def __init__(self, table=None, valid=None):
        self.table = table or {}
        self.valid = valid or {}
        self.calls: list[dict] = []

    async def query(self, _evaluate, text=None, selector=None, *,
                    frame=False, expand_to=None):
        how = "text" if text is not None else "selector"
        needle = text if text is not None else selector
        self.calls.append({"how": how, "needle": needle, "frame": frame})
        return list(self.table.get((how, needle), []))

    async def valid_selector(self, _evaluate, selector):
        self.calls.append({"how": "valid?", "needle": selector})
        return self.valid.get(selector, True)


@pytest.fixture
def fake_page(monkeypatch):
    def install(table=None, valid=None):
        page = FakePage(table, valid)
        monkeypatch.setattr(broker, "page_query", page.query)
        monkeypatch.setattr(broker, "selector_is_valid", page.valid_selector)
        return page
    return install


HIT = [{"x": 10, "y": 20, "w": 30, "h": 40, "tag": "h1", "text": "Example Domain",
        "reachable": True, "covered_by": None}]


def test_page_ref_forms():
    """判型靠内容，不靠引号——引号在命令行上活不到这一步。"""
    forms = {a: refs.parse_page_ref(a)["form"] for a in
             ('"Example Domain"', "text:Example Domain", "css:.tray-done",
              "Example Domain", "")}
    assert forms == {'"Example Domain"': "quoted", "text:Example Domain": "text",
                     "css:.tray-done": "css", "Example Domain": "bare",
                     "": "empty"}


def test_bare_string_falls_back_to_text(fake_page):
    """命令行 `--ref page:"文字"` 里的双引号被 shell 吃掉，送到这里是裸串。

    旧判据据此判成 CSS 选择器，找不到就报「ref 未命中」——照字面读等于
    「页面上没这个元素」，排查方向从第一步就偏。
    """
    page = fake_page(table={("text", "Example Domain"): HIT})
    found = asyncio.run(broker.page_locate(None, "Example Domain"))
    assert found["matched_by"] == "text" and len(found["hits"]) == 1
    assert [c["how"] for c in page.calls if c["how"] != "valid?"] \
        == ["selector", "text"]
    assert "可见文字" in (found["note"] or "")


def test_selector_hit_never_falls_back(fake_page):
    page = fake_page(table={("selector", "h1"): HIT})
    found = asyncio.run(broker.page_locate(None, "h1"))
    assert found["matched_by"] == "selector"
    assert [c["how"] for c in page.calls] == ["selector"]
    assert found["note"] is None


def test_quoted_form_only_tries_text(fake_page):
    """既有脚本全都在用引号写法，不受影响。"""
    page = fake_page(table={("text", "Example Domain"): HIT})
    found = asyncio.run(broker.page_locate(None, '"Example Domain"'))
    assert found["matched_by"] == "text"
    assert [c["how"] for c in page.calls] == ["text"]


def test_css_prefix_never_falls_back(fake_page):
    """人明说了按选择器找，悄悄按文字命中一个别的元素比直接报错更难查。"""
    page = fake_page(valid={".tray-done": True})
    found = asyncio.run(broker.page_locate(None, "css:.tray-done"))
    assert found["matched_by"] is None
    assert [c["how"] for c in page.calls] == ["selector", "valid?"]


def test_miss_message_separates_the_two_causes(fake_page):
    fake_page(valid={"确认": False})
    found = asyncio.run(broker.page_locate(None, "确认"))
    msg = refs.miss_message("page:确认", found["tried"])
    assert "不是合法选择器" in msg
    assert "shell" in msg and "page:text:" in msg


def test_empty_page_ref_says_so(fake_page):
    fake_page()
    found = asyncio.run(broker.page_locate(None, ""))
    assert "空的" in refs.miss_message("page:", found["tried"])


def test_pointing_and_framing_share_one_judgement(sealed_broker, fake_page):
    """resolve_ref（鼠标/点击）与 camera_target（取景）必须问同样的问题。

    它们曾各抄一份判据，漂移的表现是 mouse to 找得到而 camera focus 找不到。
    """
    page = fake_page()
    post_control(sealed_broker, {"steps": [{"op": "cursor", "ref": "page:确认"}]})
    mouse = [(c["how"], c["needle"]) for c in page.calls if c["how"] != "valid?"]
    page.calls.clear()
    post_control(sealed_broker, {"steps": [{"op": "camera.focus",
                                            "refs": ["page:确认"],
                                            "zoom": 1.8, "ms": 0}]})
    cam = [(c["how"], c["needle"]) for c in page.calls if c["how"] != "valid?"]
    assert mouse == cam == [("selector", "确认"), ("text", "确认")]


OK_STEP = {"op": "say", "text": "。", "ms": 0}
BAD_STEP = {"op": "win", "win": "不存在的窗口", "action": "open"}


def test_batch_all_ok(sealed_broker):
    code, out = post_control(sealed_broker, {"steps": [OK_STEP, OK_STEP]})
    assert code == 200 and out["ok"] is True
    assert [(r["index"], r["status"]) for r in out["results"]] \
        == [(0, "ok"), (1, "ok")]
    assert out["steps"] == {"total": 2, "executed": 2, "failed": 0,
                            "not_reached": 0, "failed_at": None,
                            "on_error": "stop"}


def test_batch_failure_keeps_the_whole_ledger(sealed_broker):
    """原来的 results 到失败那条就断了，看不出是「没轮到」还是「跑了但没记」。"""
    code, out = post_control(sealed_broker,
                             {"steps": [OK_STEP, BAD_STEP, OK_STEP, OK_STEP]})
    assert len(out["results"]) == 4
    assert [r["status"] for r in out["results"]] \
        == ["ok", "failed", "not_reached", "not_reached"]
    assert out["steps"] == {"total": 4, "executed": 1, "failed": 1,
                            "not_reached": 2, "failed_at": 1, "on_error": "stop"}
    assert all("不再执行" in r["why"] for r in out["results"]
               if r["status"] == "not_reached")
    assert code == 500 and out["ok"] is False
    assert out["error"] == out["results"][1]["error"]


def test_closing_step_still_runs(sealed_broker):
    """开录—动线—停录是一个必须闭合的组，漏掉停录留下的是帧目录不回收。"""
    _, out = post_control(sealed_broker,
                          {"steps": [BAD_STEP, OK_STEP, {"op": "record.stop"}]})
    tail = out["results"][-1]
    assert tail["op"] == "record.stop" and tail["status"] != "not_reached"
    assert out["results"][1]["status"] == "not_reached"


def test_on_error_continue(sealed_broker):
    _, out = post_control(sealed_broker,
                          {"steps": [OK_STEP, BAD_STEP, OK_STEP],
                           "on_error": "continue"})
    assert [r["status"] for r in out["results"]] == ["ok", "failed", "ok"]
    assert out["steps"]["on_error"] == "continue"


def test_on_error_only_takes_two_values(sealed_broker):
    code, out = post_control(sealed_broker,
                             {"steps": [OK_STEP], "on_error": "随便写的"})
    assert code == 400 and out["ok"] is False


def test_unknown_op_stops_the_whole_batch(sealed_broker):
    """动词先全查一遍：有一个不认识就整批一步都不执行。"""
    code, out = post_control(sealed_broker,
                             {"steps": [OK_STEP, {"op": "根本没有这个动词"}, OK_STEP]})
    assert code == 400 and out["executed"] == 0 and out["results"] == []
    assert out["unknown_ops"][0]["index"] == 1


# ── frago desktop up：这条路不再绕平台 ────────────────────────────────────
#
# 从前 `up` 是 `frago recipe run agent_os` 起一个子进程。搬进本体之后包里就有
# stage.up()，但这一跳在 Phase 1 里没跟着改——留着的话，旧配方一退役这条路就断，
# 而断的表现是一句「配方没能把舞台拉起来」，指向一个根本不存在的原因。
#
# 这几条验的是接线，不是舞台：stage.up 被顶掉，一个进程都不起。

def test_up_calls_the_stage_in_this_process(monkeypatch):
    """不再有子进程，也不再有 `frago recipe run` 这一跳。"""
    from frago.desktop import aos

    seen = {}

    def fake_up(params=None):
        seen["params"] = params
        return {"success": True, "id": "default", "url": "http://127.0.0.1:8093/app/agent_os"}

    monkeypatch.setattr(stage, "up", fake_up)
    monkeypatch.setattr(aos.subprocess, "run", _refuse_subprocess)

    out = aos.cmd_up({})
    assert out["ok"] is True and out["success"] is True
    assert seen["params"] == {}


def test_up_passes_the_two_flags_through(monkeypatch):
    from frago.desktop import aos

    seen = {}
    monkeypatch.setattr(stage, "up", lambda params=None: seen.setdefault("p", params) or {"success": True})
    monkeypatch.setattr(aos.subprocess, "run", _refuse_subprocess)

    aos.cmd_up({"start-url": "https://example.com", "actor-mode": "head"})
    assert seen["p"] == {"start_url": "https://example.com", "actor_mode": "head"}


def test_a_stage_failure_keeps_its_own_wording(monkeypatch):
    """致命从前经基类信封变成 ok:false，现在由 cmd_up 绑定。措辞一字不改。"""
    from frago.desktop import aos

    def boom(params=None):
        raise stage.StageFailed("本机没有 tmux，舞台终端无法启动")

    monkeypatch.setattr(stage, "up", boom)
    with pytest.raises(aos.Fail) as caught:
        aos.cmd_up({})
    assert caught.value.payload == {
        "ok": False, "error": "本机没有 tmux，舞台终端无法启动",
    }


def test_an_unexpected_crash_is_still_one_line_of_json(capsys, monkeypatch):
    """aos 与 CLI 现在同一个进程，漏网的异常会变成堆栈而不是回执。

    调用方多半拿 json.loads 读 stdout，它看到的会是"命令没有输出"。
    """
    from frago.desktop import aos

    monkeypatch.setattr(aos, "run", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("裂开了")))
    code = aos.main(["status"])
    printed = capsys.readouterr().out
    assert code == 1
    assert len(printed.strip().splitlines()) == 1
    payload = json.loads(printed)
    assert payload["ok"] is False and payload["unexpected"] is True
    assert "裂开了" in payload["error"] and "RuntimeError" in payload["traceback"]


def _refuse_subprocess(*args, **kwargs):
    raise AssertionError(f"up 不该再起任何子进程，却要起: {args!r}")


# ── 停录的读超时：回执不能变成一段堆栈 ────────────────────────────────────
#
# 缺陷的形态：post() 把 180 秒交给 urlopen，读超时抛的是 TimeoutError，而它
# **不是** urllib.error.URLError 的子类，那个 except 分支盖不住。于是长镜头
# 停录时这一层"恒为单行 JSON"的承诺破了：人拿不到片子路径、拿不到自检指标，
# 等这个信号的脚本会一直等下去（2026-09-02 就挂死过一个监听进程）。

class TimingOutNet:
    """顶掉 aos 里的 urllib：/status 照常答，/control 一律读超时。

    只让 /control 超时而 /status 不超时，是因为要验的正是"超时之前先问出
    片名"这一步——两个都超时就分不出回执里的片名是从哪来的。
    """

    def __init__(self, status_payload=None):
        import urllib.request as _real
        self.request = _fake_request(self._urlopen, Request=_real.Request)
        self.error = types.SimpleNamespace(URLError=OSError,
                                           HTTPError=_NeverHTTPError)
        self.status_payload = status_payload
        self.timeouts: list[float] = []

    def _urlopen(self, req, timeout=None):
        url = req if isinstance(req, str) else req.full_url
        if url.endswith("/status"):
            if self.status_payload is None:
                raise OSError("status 也答不上来")
            return FakeResponse(self.status_payload)
        self.timeouts.append(timeout)
        raise TimeoutError("timed out")


class _NeverHTTPError(Exception):
    """占位：本用例里不会有 HTTPError，但 post() 要拿它做 except。"""


RECORDING_STATUS = {"recorder": {"recording": True, "clip": "long-take",
                                 "clips_dir": "/tmp/clips-for-test"}}


def _rec(port=8770):
    return {"id": "default", "port": port, "status": "running"}


def test_stop_gets_its_own_generous_timeout(monkeypatch):
    """停录与其余动词不是同一档。

    编码加自检的耗时跟片长走（一条 10 分半的片子实测约 4 分钟），180 秒这个
    定数对停录恒为假。其余动词是毫秒到秒级，照旧走 180。
    """
    from frago.desktop import aos

    net = TimingOutNet(RECORDING_STATUS)
    monkeypatch.setattr(aos, "urllib", net)

    with pytest.raises(aos.Fail):
        aos.post(_rec(), [{"op": "record.stop"}])
    with pytest.raises(aos.Fail):
        aos.post(_rec(), [{"op": "say", "text": "x"}])
    assert net.timeouts == [aos.RECORD_STOP_TIMEOUT, aos.DEFAULT_POST_TIMEOUT]
    # 不许改成无限等：broker 真卡死时那会把调用方一起挂住。
    import math
    assert math.isfinite(aos.RECORD_STOP_TIMEOUT)


def test_stop_timeout_becomes_a_receipt_not_a_traceback(monkeypatch):
    """超时之后人要拿得到：片子叫什么、会落在哪、接下来去哪儿看。"""
    from frago.desktop import aos

    monkeypatch.setattr(aos, "urllib", TimingOutNet(RECORDING_STATUS))
    with pytest.raises(aos.Fail) as caught:
        aos.post(_rec(), [{"op": "record.stop"}])
    p = caught.value.payload
    assert p["ok"] is False and p["timed_out"] is True
    # "还没完"而不是"没成"：帧已经收完了，超时的是等回执这件事。
    assert p["still_encoding"] is True
    assert p["clip"] == "long-take"
    assert p["output"] == "/tmp/clips-for-test/long-take.mp4"
    assert p["contact_sheet"] == "/tmp/clips-for-test/long-take-contact.png"
    assert p["broker_log"] == "/tmp/broker.log"
    assert "轮询" in p["hint"]


def test_stop_timeout_survives_a_broker_that_wont_say_the_clip_name(monkeypatch):
    """问不到片名就留白，NEVER 编一个路径出来——编出来的比没有更坏。"""
    from frago.desktop import aos

    monkeypatch.setattr(aos, "urllib", TimingOutNet(None))
    with pytest.raises(aos.Fail) as caught:
        aos.post(_rec(), [{"op": "record.stop"}])
    p = caught.value.payload
    assert p["timed_out"] is True and p["still_encoding"] is True
    assert "clip" not in p and "output" not in p
    assert "问不到正在录的片名" in p["hint"]


def test_a_plain_read_timeout_is_also_a_receipt(monkeypatch):
    """非停录的读超时同样不许漏成堆栈。"""
    from frago.desktop import aos

    monkeypatch.setattr(aos, "urllib", TimingOutNet(RECORDING_STATUS))
    with pytest.raises(aos.Fail) as caught:
        aos.post(_rec(), [{"op": "sleep", "ms": 1}])
    p = caught.value.payload
    assert p["timed_out"] is True and "still_encoding" not in p
    assert "读超时" in p["error"]


# ── camera down：先核对再报 ───────────────────────────────────────────────
#
# 原来是 close() 之后无条件 return {"ok": True, "closed": True}，而 close()
# 自己把那条 `frago browser -b cdp stop` 整段包在 suppress(Exception) 里。
# 两下一凑，机位还活着这件事三层都不报错，自检里那条"重复荧幕"永远消不掉。

@pytest.fixture
def camera_probe(monkeypatch):
    """把"端口上还剩什么"变成可编排的剧本，一个真进程、一条真请求都不出去。"""
    state = {"procs": [0], "cdp": [False], "closed": 0}

    async def fake_close(_self):
        state["closed"] += 1

    def procs(_port):
        return state["procs"][min(len(state["procs"]) - 1,
                                  state["closed"])]

    def cdp(_port):
        return state["cdp"][min(len(state["cdp"]) - 1, state["closed"])]

    async def gone(_port, _timeout):
        return procs(_port) == 0

    monkeypatch.setattr(broker.StageRecorder, "close", fake_close)
    monkeypatch.setattr(broker, "_actor_processes", procs)
    monkeypatch.setattr(broker, "_cdp_answering", cdp)
    monkeypatch.setattr(broker, "_wait_browser_gone", gone)
    return state


def test_camera_down_admits_it_killed_nothing(sealed_broker, camera_probe):
    """机位早就不在了：端口干净是真的，"这一次杀掉了东西"是假的，两件事分开报。"""
    camera_probe["procs"] = [0]
    camera_probe["cdp"] = [False]
    code, out = post_control(sealed_broker, {"steps": [{"op": "camera.down"}]})
    r = out["results"][0]
    assert code == 200 and r["status"] == "ok"
    assert r["closed"] is True
    assert r["killed"] is False, "什么都没杀就不许说杀了"
    assert "本来就没有机位" in r["note"]


def test_camera_down_reports_a_real_kill(sealed_broker, camera_probe):
    """真收掉了：before 有、after 没有。"""
    camera_probe["procs"] = [1, 0]
    camera_probe["cdp"] = [True, False]
    _, out = post_control(sealed_broker, {"steps": [{"op": "camera.down"}]})
    r = out["results"][0]
    assert r["closed"] is True and r["killed"] is True
    assert r["browser_processes"] == {"before": 1, "after": 0}
    assert r["cdp_answering"] == {"before": True, "after": False}


def test_camera_down_refuses_to_call_a_failure_a_success(sealed_broker,
                                                         camera_probe):
    """杀不掉的时候 MUST 报失败。这正是这条缺陷的本体。"""
    camera_probe["procs"] = [1, 1]
    camera_probe["cdp"] = [True, True]
    code, out = post_control(sealed_broker, {"steps": [{"op": "camera.down"}]})
    assert code == 500 and out["ok"] is False
    r = out["results"][0]
    assert r["status"] == "failed"
    assert "机位没收掉" in r["error"]
    # 只说"不行"是没法自救的：核对结果与下一步动作一并带回去。
    assert r["camera"]["browser_processes"] == {"before": 1, "after": 1}
    assert r["camera"]["cdp_answering"]["after"] is True
    assert "cdp stop" in r["camera"]["how_to_fix"]


# ══════════════════════════════════════════════════════════════════════
# 三样新东西：全屏 HTML 展示层、视频播放器、贴纸栏
#
# 验的都是看输出看不出来的事：
#
#   · 全屏层盖着桌面时，"对着窗口比划"的指令被拒绝——这一类是回执全绿、
#     画面是错的，只有回看成片才发现
#   · /slide 只发那份 HTML 所在目录里的东西，根目录之外一律 403
#   · 播放器是第四个程序，走 window open|close 那一条路，不另起一套
#   · 播放位置记在 broker 手上——录制机位是后连的客户端，不记它就从片头放
#   · 贴纸栏不给 ms 就一直挂着（它不是字幕），且四种样式之外一律拒绝
# ══════════════════════════════════════════════════════════════════════

def only(out):
    """单步批次的那一条结果。"""
    assert len(out["results"]) == 1, out["results"]
    return out["results"][0]


@pytest.fixture
def slide_file(tmp_path):
    root = tmp_path / "deck"
    root.mkdir()
    page = root / "act1.html"
    page.write_text("<html><body>动画</body></html>", encoding="utf-8")
    (root / "logo.svg").write_text("<svg/>", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("不该被发出去", encoding="utf-8")
    return page


# ── 全屏 HTML 展示层 ──────────────────────────────────────────────────

def test_slide_open_covers_the_desktop(sealed_broker, slide_file):
    code, out = post_control(sealed_broker, {"steps": [
        {"op": "slide.open", "path": str(slide_file), "ms": 0}]})
    r = only(out)
    assert code == 200 and r["status"] == "ok"
    assert r["slide"] == "act1.html"
    # 根目录是那份 HTML 所在的目录，不是文件本身：幻灯页往往带着同目录的
    # 图片与字体，只发单个文件的话那些相对路径全断，而画面上只是"少了几张图"。
    assert r["root"] == str(slide_file.parent.resolve())
    assert "?v=" in r["url"], "地址不带版本号的话，换一版之后浏览器读缓存"
    # 字幕与贴纸栏压在它上面是设计，不是遗漏——满屏动画配一条说明字条
    # 正是这层东西存在的理由。
    assert "字幕" in r["on_top"] and "贴纸栏" in r["on_top"]


def test_slide_only_takes_html(sealed_broker, tmp_path):
    png = tmp_path / "shot.png"
    png.write_bytes(b"x")
    _, out = post_control(sealed_broker, {"steps": [
        {"op": "slide.open", "path": str(png)}]})
    r = only(out)
    assert r["status"] == "failed"
    # 指错路而不是只说"不行"：图片有图片的落点，片子有片子的落点。
    assert "image open" in r["error"] and "video open" in r["error"]


def test_slide_close_on_nothing_is_a_noop_not_a_lie(sealed_broker):
    _, out = post_control(sealed_broker, {"steps": [
        {"op": "slide.close", "ms": 0}]})
    r = only(out)
    assert r["status"] == "ok" and r["noop"] is True
    assert r["effect"]["changed"] is False


@pytest.mark.parametrize("step", [
    {"op": "cursor", "ref": "dock:term"},
    {"op": "click"},
    {"op": "camera.focus", "refs": ["win:term"], "zoom": 1.5, "ms": 0},
])
def test_pointing_is_refused_while_a_slide_covers_the_desktop(
        sealed_broker, slide_file, step):
    """全屏层盖着时，对着窗口比划一律拒绝。

    照常执行的话，回执里 ok / target_in_frame / clamped 每个字段都正确，
    而画面上鼠标在一片动画上空划过、镜头推近了一块看不见的窗口——
    只有回看成片才发现，那时现场早没了。
    """
    code, out = post_control(sealed_broker, {"steps": [
        {"op": "slide.open", "path": str(slide_file), "ms": 0}, step]})
    assert code == 500 and out["ok"] is False
    bad = out["results"][1]
    assert bad["status"] == "failed"
    # 只说"不行"是没法自救的：把补救那一句一并带回去。
    assert "slide close" in bad["error"]
    assert bad["available"]["slide"]["name"] == "act1.html"


def test_pure_coordinate_drift_still_works_under_a_slide(sealed_broker,
                                                         slide_file):
    """闲晃不拦：鼠标画在最上层，它本来就看得见。"""
    code, out = post_control(sealed_broker, {"steps": [
        {"op": "slide.open", "path": str(slide_file), "ms": 0},
        {"op": "cursor", "x": 900, "y": 500, "ms": 0}]})
    assert code == 200 and out["results"][1]["status"] == "ok"


def test_slide_route_refuses_to_leave_its_root(sealed_broker, slide_file):
    app = broker.build_app(dict(sealed_broker))
    route = next(r for r in app.routes
                 if getattr(r, "path", None) == "/slide/{rel:path}")
    ctrl = next(r for r in app.routes if getattr(r, "path", None) == "/control")

    # 还没开过 slide：没有根目录可发。
    assert asyncio.run(route.endpoint(rel="act1.html")).status_code == 404

    asyncio.run(ctrl.endpoint({"steps": [
        {"op": "slide.open", "path": str(slide_file), "ms": 0}]}))
    ok = asyncio.run(route.endpoint(rel="act1.html"))
    assert ok.status_code == 200 and "动画".encode() in ok.body
    assert ok.headers["cache-control"] == "no-store"
    # 同目录的相对资源发得出来——幻灯页要的正是这个。
    assert asyncio.run(route.endpoint(rel="logo.svg")).status_code == 200
    # 根目录之外一个字节都不给。校验用 resolve 之后的前缀比对，
    # 所以 `..` 绕不过去。
    out = asyncio.run(route.endpoint(rel="../secret.txt"))
    assert out.status_code == 403


# ── 视频播放器 ────────────────────────────────────────────────────────

FAKE_PROBE = json.dumps({"streams": [{"width": 1920, "height": 1080}],
                         "format": {"duration": "42.5"}})


@pytest.fixture
def clip_file(tmp_path, monkeypatch):
    mp4 = tmp_path / "take.mp4"
    mp4.write_bytes(b"\0" * 2048)
    monkeypatch.setattr(broker, "_run",
                        lambda *a, **k: FakeCompleted(0, stdout=FAKE_PROBE))
    return mp4


def test_video_is_the_fourth_program(sealed_broker, clip_file):
    """播放器与另外三个程序走同一条开关路，不另起一套语义。"""
    _, out = post_control(sealed_broker, {"steps": [
        {"op": "video.open", "path": str(clip_file)}]})
    r = only(out)
    assert r["status"] == "ok" and r["win"] == "video"
    assert r["duration_sec"] == 42.5
    assert r["video_size"] == {"w": 1920, "h": 1080}
    assert r["launched"] == "video", "装载一份文件顺带把程序拉起来"
    # 窗口框就是内容区：这扇窗没有标题栏，简洁边框是它的设计。
    geo = r["geometry"]
    assert geo["header_h"] == 0
    assert geo["frame"] == geo["content"]
    assert abs(geo["aspect_ratio"] - 16 / 9) < 0.01
    # 装载即暂停在第一帧——分镜要的是「到这一拍才开始放」。
    assert r["playing"] is False


def test_video_window_closes_like_the_others(sealed_broker, clip_file):
    _, out = post_control(sealed_broker, {"steps": [
        {"op": "video.open", "path": str(clip_file)},
        {"op": "win", "win": "video", "action": "close", "ms": 0}]})
    closed = out["results"][1]
    assert closed["status"] == "ok" and closed["open"] is False
    # 关掉不动载体：回执要说清楚，免得下一个人去查一个根本没发生的事。
    assert "片子留着" in closed["carrier_kept"]
    assert set(closed["windows_open"]) == {"term", "browser", "image", "video"}


def test_video_acts_need_a_loaded_clip(sealed_broker):
    _, out = post_control(sealed_broker, {"steps": [{"op": "video.act",
                                                     "action": "play"}]})
    r = only(out)
    assert r["status"] == "failed" and "video open" in r["error"]


def test_video_position_is_remembered_by_the_broker(sealed_broker, clip_file):
    """播放位置记在 broker 手上，不靠荧幕。

    录制机位是每次 rec start 现开的一页，它拿到的是补发的快照。位置不记在
    这边，机位就从片头开始放，而人那块荧幕上片子早过半——成片和当时看到的
    不是同一个东西，而三层回执一路正常。
    """
    _, out = post_control(sealed_broker, {"steps": [
        {"op": "video.open", "path": str(clip_file)},
        {"op": "video.act", "action": "seek", "sec": 18.5},
        {"op": "video.act", "action": "play"}]})
    assert [r["status"] for r in out["results"]] == ["ok"] * 3
    assert out["results"][1]["sec"] == 18.5
    assert out["results"][2]["action"] == "play"


def test_video_open_admits_it_could_not_measure_the_clip(sealed_broker,
                                                         tmp_path):
    """探不到真实尺寸时说出来，NEVER 拿 16:9 假装量过。

    不说的话，一部 4:3 的片子被摆进 16:9 的窗口，左右两条黑边看起来像是
    片子自带的。
    """
    mp4 = tmp_path / "unknown.mp4"
    mp4.write_bytes(b"\0" * 16)
    _, out = post_control(sealed_broker, {"steps": [
        {"op": "video.open", "path": str(mp4)}]})
    r = only(out)
    assert r["status"] == "ok"
    assert r["video_size"] == {"w": None, "h": None}
    assert "16:9" in r["size_note"]


def test_video_rejects_formats_it_cannot_play(sealed_broker, tmp_path):
    bad = tmp_path / "clip.avi"
    bad.write_bytes(b"x")
    _, out = post_control(sealed_broker, {"steps": [
        {"op": "video.open", "path": str(bad)}]})
    assert only(out)["status"] == "failed"


# ── 贴纸栏 ────────────────────────────────────────────────────────────

def test_strap_stays_up_until_told_otherwise(sealed_broker):
    """不给 ms 就一直挂着。它答的是「这一段在讲什么」，不是字幕。"""
    _, out = post_control(sealed_broker, {"steps": [
        {"op": "strap.show", "text": "产能利用率 78%", "title": "数据"}]})
    r = only(out)
    assert r["status"] == "ok" and r["persists"] is True
    assert r["style"] == "news" and r["at"] == "bottom"
    assert "strap hide" in r["note"]


def test_strap_styles_are_a_closed_set(sealed_broker):
    """样式四选一，不开放自由 CSS——开放的结果是每一镜长得不一样。"""
    _, out = post_control(sealed_broker, {"steps": [
        {"op": "strap.show", "text": "x", "style": "随便写的"}]})
    r = only(out)
    assert r["status"] == "failed"
    for style in ("news", "bar", "ghost", "chip"):
        assert style in r["error"], "报错里要把四档都摆出来，别让人去猜"


def test_strap_refuses_a_paragraph(sealed_broker):
    """超长正文硬拒绝，不截断：截断之后画面上是一句没说完的话，
    而回执一切正常。"""
    _, out = post_control(sealed_broker, {"steps": [
        {"op": "strap.show", "text": "字" * 200}]})
    r = only(out)
    assert r["status"] == "failed"
    assert "say" in r["error"] and "card" in r["error"]


def test_strap_hide_on_nothing_says_so(sealed_broker):
    _, out = post_control(sealed_broker, {"steps": [{"op": "strap.hide"}]})
    r = only(out)
    assert r["status"] == "ok" and r["noop"] is True


def test_strap_replacement_is_reported(sealed_broker):
    _, out = post_control(sealed_broker, {"steps": [
        {"op": "strap.show", "text": "第一条"},
        {"op": "strap.show", "text": "第二条"}]})
    assert out["results"][1]["replaced"] == "第一条"


def test_video_position_extrapolates_while_playing(sealed_broker, clip_file,
                                                   monkeypatch):
    """播着的时候位置按流逝时间走，不停在荧幕上一次报告那一秒。

    layout 只在 play / pause / seeked / ended 时重报（不挂 timeupdate——那一秒
    四次会把 layout 淹掉），所以荧幕报的 currentTime 是**上一次事件那一刻**的
    读数。拿它当"现在"的话，一部放了十分钟的片子补发给录制机位仍是第 7 秒，
    而机位就从那儿开始录。
    """
    app = broker.build_app(dict(sealed_broker))
    ctrl = next(r for r in app.routes if getattr(r, "path", None) == "/control")
    status = next(r for r in app.routes if getattr(r, "path", None) == "/status")
    asyncio.run(ctrl.endpoint({"steps": [
        {"op": "video.open", "path": str(clip_file)},
        {"op": "video.act", "action": "seek", "sec": 7.5},
        {"op": "video.act", "action": "play"}]}))

    # 荧幕在 play 那一刻报了一次，此后一直不再报
    st = asyncio.run(status.endpoint())
    started = st["video"]["intent"]["position_sec"]

    # 时间往前走 40 秒：位置要跟着走，且被片长（42.5 秒）封住
    real = broker.time.time
    monkeypatch.setattr(broker.time, "time", lambda: real() + 40)
    st = asyncio.run(status.endpoint())
    moved = st["video"]["intent"]["position_sec"]
    assert moved > started + 30, f"位置停在了 {moved}，没跟着时间走"
    assert moved <= 42.5, "外推不许越过片长"


# ── 演员/机位浏览器按候选顺序起 ───────────────────────────────────────────


def _stub_cdp_start(monkeypatch, ok_brands):
    """把起浏览器那条命令换成假的：只有 ok_brands 里的品牌起得来。"""
    calls = []

    def _run(cmd, **_kw):
        brand = cmd[cmd.index("--browser") + 1]
        calls.append(brand)
        ok = brand in ok_brands
        return types.SimpleNamespace(
            returncode=0 if ok else 1, stdout="",
            stderr="" if ok else f"Error: {brand.title()} browser not found")

    monkeypatch.setattr(broker, "_cdp_answering", lambda _port: False)
    monkeypatch.setattr(broker, "_frago_bin", lambda: "frago")
    monkeypatch.setattr(broker.subprocess, "run", _run)

    async def _up(_port, _timeout):
        return True

    monkeypatch.setattr(broker, "_wait_cdp_up", _up)

    async def _no_human_cft():
        return None

    monkeypatch.setattr(broker, "_ensure_human_cft", _no_human_cft)
    monkeypatch.setattr(broker, "_ensure_stage_cft", _no_human_cft)
    return calls


def test_stage_browser_uses_only_cft(monkeypatch):
    calls = _stub_cdp_start(monkeypatch, {"edge", "cft", "chrome"})
    asyncio.run(broker._ensure_cdp_instance(9222, "演员"))
    assert calls == ["cft"]


def test_broker_process_probes_cross_platform_via_psutil(monkeypatch):
    """_human_cft_running, _running_headful, and _actor_processes work via psutil on POSIX & Windows."""
    import psutil

    win_bin = r"C:\Users\Test\.frago\tools\chrome-for-testing\chrome-win64\chrome.exe"
    fake_procs = [
        # Human CfT on Windows (mixed slashes/case, no --type=, no --headless, no CDP port)
        types.SimpleNamespace(info={
            "cmdline": [
                "c:/users/test/.frago/tools/chrome-for-testing/chrome-win64/chrome.exe",
                "--user-data-dir=C:\\profile\\extension",
            ]
        }),
        # Headless actor on port 9222
        types.SimpleNamespace(info={
            "cmdline": [
                win_bin,
                "--remote-debugging-port=9222",
                "--headless=new",
            ]
        }),
        # Renderer child on port 9222 (must not be counted)
        types.SimpleNamespace(info={
            "cmdline": [
                win_bin,
                "--type=renderer",
                "--remote-debugging-port=9222",
            ]
        }),
        # Headful camera on port 9223
        types.SimpleNamespace(info={
            "cmdline": [
                win_bin,
                "--remote-debugging-port=9223",
            ]
        }),
    ]

    monkeypatch.setattr(broker.sys, "platform", "win32")
    monkeypatch.setattr(psutil, "process_iter", lambda _attrs=None: iter(fake_procs))

    assert broker._human_cft_running(win_bin) is True
    assert broker._actor_processes(9222) == 1
    assert broker._running_headful(9222) is False
    assert broker._running_headful(9223) is True

    # POSIX wrapper (.bin) match when only headless/CDP processes exist vs human .bin process
    posix_bin = "/Users/test/.frago/tools/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing"
    posix_procs = [
        types.SimpleNamespace(info={
            "cmdline": [
                f"{posix_bin}.bin",
                "--remote-debugging-port=9222",
                "--headless=new",
            ]
        }),
    ]
    monkeypatch.setattr(broker.sys, "platform", "darwin")
    monkeypatch.setattr(psutil, "process_iter", lambda _attrs=None: iter(posix_procs))
    assert broker._human_cft_running(posix_bin) is False

    posix_procs.append(types.SimpleNamespace(info={"cmdline": [f"{posix_bin}.bin", "--user-data-dir=/p"]}))
    monkeypatch.setattr(psutil, "process_iter", lambda _attrs=None: iter(posix_procs))
    assert broker._human_cft_running(posix_bin) is True


def test_stage_browser_never_falls_back_to_daily_browsers(monkeypatch):
    calls = _stub_cdp_start(monkeypatch, {"edge", "chrome"})
    with pytest.raises(RuntimeError) as exc:
        asyncio.run(broker._ensure_cdp_instance(9222, "演员"))
    assert calls == ["cft"]
    assert "Cft browser not found" in str(exc.value)


def test_stage_cft_fetched_when_missing(monkeypatch):
    import frago.browser.cft_fetch as cf

    fetched = []
    monkeypatch.setattr(cf, "installed_binary", lambda root=None: None)
    monkeypatch.setattr(cf, "ensure_cft", lambda **kw: fetched.append(kw) or Path("/x"))
    asyncio.run(broker._ensure_stage_cft())
    assert len(fetched) == 1


def test_stage_refuses_to_start_when_cft_cannot_be_fetched(monkeypatch):
    import frago.browser.cft_fetch as cf

    def _fail(**_kw):
        raise cf.CftFetchError("network", "下载 CfT 失败，直连：timed out")

    monkeypatch.setattr(cf, "installed_binary", lambda root=None: None)
    monkeypatch.setattr(cf, "ensure_cft", _fail)
    with pytest.raises(RuntimeError) as exc:
        asyncio.run(broker._ensure_stage_cft())
    assert "network" in str(exc.value) and "timed out" in str(exc.value)


# ── 起舞台浏览器之前先让人那个有头 CfT 在跑 ─────────────────────────────


CFT = "/x/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing"


def _stub_human_cft(monkeypatch, tmp_path, ps_lines):
    """Mock psutil 进程表为 ps_lines；记下 broker 发出的每条 frago 命令。"""
    import psutil

    import frago.browser.backends.extension as ext_mod

    monkeypatch.setattr(ext_mod, "cft_binary", lambda: Path(CFT))
    monkeypatch.setattr(broker, "_frago_bin", lambda: "frago")
    started = []

    fake_procs = []
    for line in ps_lines:
        if line.startswith(CFT):
            tail = line[len(CFT):].strip().split()
            args = [CFT, *tail]
        else:
            args = line.split()
        fake_procs.append(types.SimpleNamespace(info={"cmdline": args}))

    monkeypatch.setattr(psutil, "process_iter", lambda _attrs=None: iter(fake_procs))

    def _run(cmd, **_kw):
        started.append(cmd)
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(broker.subprocess, "run", _run)
    return started


def test_human_cft_started_as_app_window_when_missing(monkeypatch, tmp_path):
    started = _stub_human_cft(monkeypatch, tmp_path, [
        f"{CFT} --user-data-dir=/p/cft/9222 --remote-debugging-port=9222 --headless",
    ])
    asyncio.run(broker._ensure_human_cft())
    assert len(started) == 1
    cmd = started[0]
    assert cmd[1:5] == ["browser", "-b", "extension", "start"]
    assert cmd[cmd.index("--app-url") + 1].endswith("/#/sessions")
    assert "--app" in cmd


def test_human_cft_left_alone_when_already_running(monkeypatch, tmp_path):
    started = _stub_human_cft(monkeypatch, tmp_path, [
        f"{CFT} --user-data-dir=/p/cft/extension --load-extension=/b",
    ])
    asyncio.run(broker._ensure_human_cft())
    assert started == []


def test_human_cft_ignores_helper_processes(monkeypatch, tmp_path):
    started = _stub_human_cft(monkeypatch, tmp_path, [
        f"{CFT} --type=renderer --user-data-dir=/p/cft/extension",
    ])
    asyncio.run(broker._ensure_human_cft())
    assert len(started) == 1


def test_human_cft_skipped_without_cft(monkeypatch, tmp_path):
    started = _stub_human_cft(monkeypatch, tmp_path, [])
    import frago.browser.backends.extension as ext_mod
    monkeypatch.setattr(ext_mod, "cft_binary", lambda: None)
    asyncio.run(broker._ensure_human_cft())
    assert started == []


# ── 注意力即置顶 & MRU 窗口层级栈 ─────────────────────────────────────────


def test_mru_z_order_restores_previous_window_on_close_or_min(sealed_broker, clip_file):
    """多扇窗按 MRU 顺序维护层级栈：关掉或收起当前前台窗口时，焦点还给上一扇看过的窗，
    而不是写死退回 term。"""
    app = broker.build_app(dict(sealed_broker))
    ctrl = next(r for r in app.routes if getattr(r, "path", None) == "/control")
    status = next(r for r in app.routes if getattr(r, "path", None) == "/status")

    # 依次把焦点切到 browser -> video（video.open 自动置顶）
    asyncio.run(ctrl.endpoint({"steps": [
        {"op": "focus", "win": "browser", "ms": 0},
        {"op": "video.open", "path": str(clip_file)},
    ]}))
    st = asyncio.run(status.endpoint())
    assert st["focus"] == "video"
    assert st["z_order"][:3] == ["video", "browser", "term"]

    # 关掉当前置顶的 video 窗口：焦点应退回刚刚看过的 browser，而不是写死的 term
    res = asyncio.run(ctrl.endpoint({"steps": [
        {"op": "win", "win": "video", "action": "close", "ms": 0},
    ]}))
    closed = json.loads(res.body)["results"][0]
    assert closed["focus"] == "browser"
    assert closed["effect"]["focus"] == {"before": "video", "after": "browser"}

    # 再把 browser 最小化收进 dock：焦点继续顺着 MRU 栈退回 term
    res_min = asyncio.run(ctrl.endpoint({"steps": [
        {"op": "win", "win": "browser", "action": "min", "ms": 0},
    ]}))
    minimized = json.loads(res_min.body)["results"][0]
    assert minimized["effect"]["focus"] == {"before": "browser", "after": "term"}
    assert minimized["effect"]["focus_changed"] is True


def test_window_at_respects_mru_z_order():
    """坐标命中顺序必须与视觉上的 MRU 层级栈一致：第二层窗口压在第三层窗口上面。"""
    s = broker.Stage(desktop={"w": 1920, "h": 1080})
    s.open = {"term": True, "browser": True, "image": True, "video": False}
    s.browser_rect = {"x": 100, "y": 100, "w": 800, "h": 600}
    s.layout = {
        "windows": {
            "term": {"content": {"x": 100, "y": 100, "w": 800, "h": 600}},
            "image": {"content": {"x": 500, "y": 100, "w": 400, "h": 400}},
        }
    }
    # 先看 term，再看 image：此时在 (200, 200) 处（image 未覆盖，term 与 browser 重叠），
    # term 作为刚看过的第二层窗口，应当压在 browser 上面。
    s.focus = "image"
    s.z_order = ["image", "term", "browser", "video"]
    assert s.window_at(200, 200) == "term"

    # 若顺序是 browser 在 term 之上，则 (200, 200) 命中 browser
    s.z_order = ["image", "browser", "term", "video"]
    assert s.window_at(200, 200) == "browser"


def test_term_fontsize_and_window_ops_auto_focus_target_window(sealed_broker):
    """改终端字号、移动或缩放窗口都属于对目标窗口的动作，必须自动把目标窗口提到最前。"""
    _, out = post_control(sealed_broker, {"steps": [
        {"op": "focus", "win": "browser", "ms": 0},
        {"op": "term.fontsize", "px": 24},
        {"op": "win", "win": "browser", "action": "max", "ms": 0},
        {"op": "win", "win": "term", "x": 80, "y": 80, "w": 900, "h": 600, "ms": 0},
    ]})
    results = out["results"]
    assert results[1]["effect"]["focus"] == {"before": "browser", "after": "term"}
    assert results[1]["effect"]["focus_changed"] is True
    assert results[2]["effect"]["focus"] == {"before": "term", "after": "browser"}
    assert results[2]["effect"]["focus_changed"] is True
    assert results[3]["effect"]["focus"] == {"before": "browser", "after": "term"}
    assert results[3]["effect"]["focus_changed"] is True


def test_cmd_term_read_focuses_terminal_window(monkeypatch):
    """导演或 Agent 调 `frago desktop term read` 读终端时，顺手通知 broker 把终端置顶。"""
    from frago.desktop import aos

    posted = []

    def fake_post(rec, steps, timeout=None):
        posted.append((rec["id"], steps, timeout))
        return {"ok": True, "results": [{
            "status": "ok",
            "effect": {
                "observed": True,
                "focus": {"before": "browser", "after": "term"},
                "focus_changed": True,
            },
        }]}

    monkeypatch.setattr(aos, "post", fake_post)
    monkeypatch.setattr(
        aos.subprocess, "run",
        lambda *a, **k: FakeCompleted(0, stdout="line-1\nline-2\n"),
    )
    out = aos.cmd_term_read({"id": "default", "tmux_session": "frago-stage"}, lines=20)
    assert out["ok"] is True and out["win"] == "term"
    assert out["text"] == ["line-1", "line-2"]
    assert posted == [("default", [{"op": "focus", "win": "term"}], 5.0)]
    assert out["effect"]["focus"] == {"before": "browser", "after": "term"}
    assert out["effect"]["focus_changed"] is True


def test_term_read_observe_is_silent(monkeypatch):
    """`term read --observe` 是静默读屏：只取缓冲区内容，绝不向 broker 发 focus，
    桌面焦点一个字节都不动——留给「主持人」这类驻场角色轮询终端用，避免把主操作员
    正在展示的窗口盖住。不带 --observe 时保持原行为（发 focus 置顶）。"""
    from frago.desktop import aos

    posted = []

    def fake_post(rec, steps, timeout=None):
        posted.append((rec["id"], steps, timeout))
        return {"ok": True, "results": [{
            "effect": {"observed": True,
                       "focus": {"before": "browser", "after": "term"},
                       "focus_changed": True},
        }]}

    monkeypatch.setattr(aos, "post", fake_post)
    monkeypatch.setattr(
        aos.subprocess, "run",
        lambda *a, **k: FakeCompleted(0, stdout="line-1\nline-2\n"),
    )

    # parse 必须把 --observe 摘成无值开关，并把 observe 传进 cmd_term_read。
    kind, fn = aos.parse(["term", "read", "--lines", "30", "--observe"])
    assert kind == "local"
    out = fn({"id": "default", "tmux_session": "frago-stage"})
    assert out["ok"] is True
    assert out["text"] == ["line-1", "line-2"]
    assert out["observed"] is True
    # 静默：一条 focus 都没发。
    assert posted == []
    assert "effect" not in out

    # 直接调 cmd_term_read(observe=True) 同样不发 focus。
    posted.clear()
    out2 = aos.cmd_term_read({"id": "default", "tmux_session": "frago-stage"},
                             lines=20, observe=True)
    assert out2["observed"] is True
    assert posted == []

    # observe=False（默认）照旧发 focus 并带上 effect。
    posted.clear()
    out3 = aos.cmd_term_read({"id": "default", "tmux_session": "frago-stage"},
                             lines=20)
    assert "observed" not in out3
    assert posted == [("default", [{"op": "focus", "win": "term"}], 5.0)]
    assert out3["effect"]["focus_changed"] is True


def test_browser_read_observe_sets_the_flag():
    """`browser read --observe` 产出的 exec step 必须带 observe:True，
    broker 的 op_exec 据此不调用 ensure_active("browser")，不把浏览器窗口顶到最前。
    不带 --observe 时保持老形状（无 observe 键，broker 会顶窗）。"""
    from frago.desktop import aos

    kind, steps = aos.parse(["browser", "read", "--observe"])
    assert kind == "steps"
    assert len(steps) == 1
    assert steps[0]["op"] == "exec"
    assert steps[0]["observe"] is True

    # 带 selector 的形态同样支持。
    kind2, steps2 = aos.parse(["browser", "read", "--selector", "h1", "--observe"])
    assert kind2 == "steps"
    assert steps2[0]["op"] == "exec"
    assert steps2[0]["observe"] is True
    assert "h1" in steps2[0]["js"]

    # 不带 --observe：step 上没有 observe 键。
    kind3, steps3 = aos.parse(["browser", "read"])
    assert kind3 == "steps"
    assert "observe" not in steps3[0]


# ── P0-1 / P0-2 / P0-3 / P1-4 / P1-5 桌面主操作员录制与探索工具链机制单测 ──


def test_p0_1_play_expands_cli_and_dict_steps_with_record_wrapper(monkeypatch):
    """[P0-1] frago desktop play 与 rec take 能将多步剧本展平为连贯执行步骤。"""
    from frago.desktop import aos

    posted: list[list[dict]] = []

    def fake_post(rec, steps, timeout=None):
        posted.append(steps)
        return {"ok": True, "results": [{"status": "ok"} for _ in steps]}

    monkeypatch.setattr(aos, "pick_instance", lambda _id=None: {"id": "default", "port": 8770, "status": "running"})
    monkeypatch.setattr(aos, "post", fake_post)

    script = json.dumps([
        "browser click --text 'AI Providers' --index 1",
        {"cmd": "camera focus", "ref": "page:text:API Key", "zoom": 1.6, "ms": 400},
        "strap show 'Step 1' --title 'Demo'",
        "wait --ms 500",
    ])
    out = aos.run([["rec", "take", "--name", "demo-clip", "--steps", script]], None)
    assert out["ok"] is True
    assert len(posted) == 1
    ops = [s["op"] for s in posted[0]]
    assert ops == [
        "record.start",
        "cursor",
        "click",
        "camera.focus",
        "strap.show",
        "sleep",
        "record.stop",
    ]
    assert posted[0][0]["name"] == "demo-clip"
    assert posted[0][1]["ref"] == 'page:nth:1:"AI Providers"'


def test_p0_1_desktop_operator_prompt_contains_generalized_tools_and_methodology():
    """[P0-1] desktop-operator 提示词与 SKILL.md 必须采用泛化的「可用工具｜方法论」，禁止写死单次场景词并保留 409 门禁说明。"""
    from frago.employee import service as emp_service

    text = emp_service._DESKTOP_OPERATOR_WORK_SCOPE
    assert "elements --in browser" in text
    assert "--index <N>" in text
    assert "frago desktop play" in text
    assert "先探明、后连贯执行" in text
    for forbidden in ("Save Provider", "Cancel", "点击保存/关闭弹窗", "点击底部保存/关闭弹窗", "两阶段脚本化录制铁律"):
        assert forbidden not in text

    # 检查 service.py 组装提示词片段与默认 spec 中不含场景特化硬编码
    service_src = Path(emp_service.__file__).read_text(encoding="utf-8")
    for forbidden in ("Save Provider", "点击底部保存/关闭弹窗", "两阶段脚本化录制铁律", "5. **两阶段"):
        assert forbidden not in service_src

    # 检查 SKILL.md：保留 409 门禁说明且无场景特化硬编码
    skill_path = (
        Path(emp_service.__file__).resolve().parents[1]
        / "resources"
        / "skills"
        / "how-frago-agent-runs-an-agent-os"
        / "SKILL.md"
    )
    skill_text = skill_path.read_text(encoding="utf-8")
    assert "409 门禁拒绝" in skill_text
    assert "不要在有人开着桌面页时单独 `camera up`" in skill_text
    assert "frago desktop play" in skill_text
    assert "elements --in browser" in skill_text
    assert "Save Provider" not in skill_text


def test_p0_2_out_of_viewport_auto_scrolls_and_fixes_covered_by_none_message(
    sealed_broker, monkeypatch
):
    """[P0-2] 视口外元素点击时先自动 scrollIntoView 重取坐标；不可点时严禁报「被 none 盖住」。"""
    calls = {"locate": 0, "scrolled": 0}

    async def fake_locate(_eval, arg, *, frame=False, expand_to=None):
        calls["locate"] += 1
        if calls["locate"] == 1:
            return {
                "hits": [{
                    "x": 640, "y": 1297, "w": 120, "h": 36,
                    "tag": "button", "text": "Save Provider",
                    "reachable": False, "out_of_viewport": True, "covered_by": None,
                }],
                "matched_by": "text", "needle": "Save Provider",
                "form": "text", "tried": [{"how": "text", "needle": "Save Provider", "hits": 1}],
                "index": None, "note": None,
            }
        return {
            "hits": [{
                "x": 640, "y": 720, "w": 120, "h": 36,
                "tag": "button", "text": "Save Provider",
                "reachable": True, "out_of_viewport": False, "covered_by": None,
            }],
            "matched_by": "text", "needle": "Save Provider",
            "form": "text", "tried": [{"how": "text", "needle": "Save Provider", "hits": 1}],
            "index": None, "note": None,
        }

    async def fake_scroll(_eval, matched_by, needle, index=0):
        calls["scrolled"] += 1
        return True

    monkeypatch.setattr(broker, "page_locate", fake_locate)
    monkeypatch.setattr(broker, "_scroll_target_into_view", fake_scroll)

    code, out = post_control(sealed_broker, {
        "steps": [{"op": "cursor", "ref": "page:text:Save Provider", "ms": 0}]
    })
    assert code == 200 and out["ok"] is True
    assert calls["scrolled"] == 1
    assert out["results"][0]["auto_scrolled"] is True

    # 当滚入后依然位于视口外且无遮挡元素时，报错必须明确指出位于当前视口范围外，严禁出现「被 none 盖住」
    async def always_out(_eval, arg, *, frame=False, expand_to=None):
        return {
            "hits": [{
                "x": 640, "y": 1400, "w": 120, "h": 36,
                "tag": "button", "text": "Save Provider",
                "reachable": False, "out_of_viewport": True, "covered_by": None,
            }],
            "matched_by": "text", "needle": "Save Provider",
            "form": "text", "tried": [{"how": "text", "needle": "Save Provider", "hits": 1}],
            "index": None, "note": None,
        }

    monkeypatch.setattr(broker, "page_locate", always_out)
    code2, out2 = post_control(sealed_broker, {
        "steps": [{"op": "cursor", "ref": "page:text:Save Provider", "ms": 0}]
    })
    assert code2 == 500 and out2["ok"] is False
    assert "位于当前视口范围外" in out2["error"]
    assert "被 none 盖住" not in out2["error"]
    assert "被 None 盖住" not in out2["error"]


def test_p0_3_elements_returns_rich_attributes_and_supports_index(
    sealed_broker, monkeypatch
):
    """[P0-3] elements 返回 id/name/type/title/aria_label/value/selected_text 并支持 --index 與 page:nth:<N>:。"""
    sample_hits = [
        {
            "x": 200, "y": 120, "w": 180, "h": 32,
            "tag": "select", "id": "profile-kind", "name": "kind",
            "type": "select-one", "title": "Connection Kind",
            "aria_label": "Connection Kind",
            "value": "endpoint", "selected_text": "API Endpoint",
            "text": "API Endpoint",
            "reachable": True, "out_of_viewport": False, "covered_by": None,
        },
        {
            "x": 200, "y": 180, "w": 180, "h": 32,
            "tag": "select", "id": "profile-endpoint-type", "name": "endpoint_type",
            "type": "select-one", "title": "Endpoint Type",
            "aria_label": "Endpoint Type",
            "value": "custom", "selected_text": "Custom Endpoint",
            "text": "Custom Endpoint",
            "reachable": True, "out_of_viewport": False, "covered_by": None,
        },
    ]

    async def fake_query(_eval, text=None, selector=None, *, frame=False, expand_to=None):
        return list(sample_hits)

    monkeypatch.setattr(broker, "page_query", fake_query)

    code, out = post_control(sealed_broker, {
        "steps": [{"op": "elements", "in": "browser", "selector": "select", "index": 1}]
    })
    assert code == 200 and out["ok"] is True
    res = out["results"][0]
    assert res["count"] == 1
    m = res["matches"][0]
    assert m["index"] == 1
    assert m["id"] == "profile-endpoint-type"
    assert m["value"] == "custom"
    assert m["selected_text"] == "Custom Endpoint"
    assert m["ref"] == "page:nth:1:select"

    # 通过 page:nth:1:select 点击第 2 个匹配项
    code_cur, out_cur = post_control(sealed_broker, {
        "steps": [{"op": "cursor", "ref": "page:nth:1:select", "ms": 0}]
    })
    assert code_cur == 200 and out_cur["ok"] is True
    assert out_cur["results"][0]["index"] == 1
    assert out_cur["results"][0]["text"] == "Custom Endpoint"


def test_p1_4_camera_focus_clamped_auto_downgrades_zoom_without_error(
    sealed_broker, fake_page
):
    """[P1-4] camera focus 遇到桌面边界夹紧导致目标出框时自动平滑下调 zoom 并返回 ok:true。"""
    # 构造一个紧贴顶部且高度较大的元素，在 zoom=2.2 下必然因 top 夹紧而超出取景框
    fake_page(table={
        ("selector", "#tall-modal"): [{
            "x": 100, "y": 5, "w": 600, "h": 560,
            "tag": "div", "id": "tall-modal", "expanded": False,
            "text": "Edit AI Provider", "text_len": 16,
        }]
    })
    code, out = post_control(sealed_broker, {
        "steps": [{"op": "camera.focus", "refs": ["page:#tall-modal"], "zoom": 2.2, "ms": 0}]
    })
    assert code == 200 and out["ok"] is True
    r = out["results"][0]
    assert r["status"] == "ok"
    assert "adjusted_zoom" in r
    assert r["adjusted_zoom"] < 2.2
    assert r["adjusted_zoom"] >= 1.0
    assert r["clamped"]


def test_p1_4_stage_recorder_filters_pre_record_voice(tmp_path):
    """[P1-4] StageRecorder.add_voice 自动过滤开录时间 _t0 之前排队的探路语音。"""
    rec = broker.StageRecorder(
        url="http://127.0.0.1:8093/app/agent_os",
        width=1920,
        height=1080,
        port=19223,
        fps=30,
        out_dir=tmp_path,
    )
    rec.recording = True
    rec.name = "test-clip"
    rec._t0 = 1000.0
    wav = tmp_path / "sample.mp3"
    wav.write_bytes(b"RIFF")

    # 探路期排队的旧语音（queued_at < _t0）不计入音轨
    rec.add_voice(
        {"id": "s1", "audio": str(wav), "duration_ms": 1500, "text": "探路期旧语音", "queued_at": 990.0},
        started_at=1000.5,
    )
    assert len(rec.voice_lines) == 0

    # 正式开录后排队的语音（queued_at >= _t0）正常计入音轨
    rec.add_voice(
        {"id": "s2", "audio": str(wav), "duration_ms": 1500, "text": "正式录制旁白", "queued_at": 1001.5},
        started_at=1002.0,
    )
    assert len(rec.voice_lines) == 1
    assert rec.voice_lines[0]["channel"] == "narration"

    # 任何 channel="ambient" 的伴随语音即便时间戳在录制期内，也绝不进入 StageRecorder.voice_lines
    rejected = rec.add_voice(
        {
            "id": "s3",
            "audio": str(wav),
            "duration_ms": 1500,
            "text": "现在开始录制",
            "queued_at": 1002.5,
            "channel": "ambient",
        },
        started_at=1003.0,
    )
    assert rejected is None
    assert len(rec.voice_lines) == 1


def test_two_layer_voice_play_auto_waits_speech_and_docs_updated(monkeypatch):
    """验证：
    1. frago desktop play 录制剧本含 say --speak 时，在最后的 record.stop 前自动补齐 speech.wait(target='all')；
    2. service.py、SKILL.md 与 desktop-usage.md 已同步更新为「双层语音体系（ambient vs narration）」。
    """
    from frago.desktop import aos
    from frago.employee import service as emp_service

    posted: list[list[dict]] = []

    def fake_post(rec, steps, timeout=None):
        posted.append(steps)
        return {"ok": True, "results": [{"status": "ok"} for _ in steps]}

    monkeypatch.setattr(
        aos,
        "pick_instance",
        lambda _id=None: {"id": "default", "port": 8770, "status": "running"},
    )
    monkeypatch.setattr(aos, "post", fake_post)

    script = json.dumps([
        'say "Step one: open the AI Providers tab." --speak --async',
        'browser click --text "AI Providers" --index 1',
        "pause --ms 800",
    ])
    out = aos.run([["play", "--name", "narration-demo", "--steps", script]], None)
    assert out["ok"] is True
    ops = [s["op"] for s in posted[0]]
    assert ops == [
        "record.start",
        "say",
        "cursor",
        "click",
        "sleep",
        "speech.wait",
        "record.stop",
    ]
    assert posted[0][-2] == {"op": "speech.wait", "target": "all"}

    # 验证 service.py、SKILL.md、desktop-usage.md 均已更新为双层语音体系规范
    service_src = Path(emp_service.__file__).read_text(encoding="utf-8")
    assert "双层语音体系" in service_src
    assert "ambient" in service_src and "narration" in service_src
    assert "严禁直接语音播报" not in service_src

    skill_path = (
        Path(emp_service.__file__).resolve().parents[1]
        / "resources"
        / "skills"
        / "how-frago-agent-runs-an-agent-os"
        / "SKILL.md"
    )
    skill_text = skill_path.read_text(encoding="utf-8")
    assert "双层语音体系" in skill_text
    assert "ambient" in skill_text and "narration" in skill_text

    book_path = (
        Path(emp_service.__file__).resolve().parents[1]
        / "resources"
        / "book"
        / "desktop-usage.md"
    )
    book_text = book_path.read_text(encoding="utf-8")
    assert "双层语音体系" in book_text
    assert "--channel narration" in book_text and "ambient" in book_text


def test_p1_5_subcommand_help_returns_specific_documentation(capsys):
    """[P1-5] frago desktop <subcommand> --help 返回针对性子命令参数说明且退出码为 0。"""
    from frago.desktop import aos

    for argv, expected_key in [
        (["browser", "click", "--help"], "browser click"),
        (["browser", "scroll", "--help"], "browser scroll"),
        (["elements", "--help"], "elements"),
        (["play", "--help"], "play"),
        (["camera", "--help"], "camera"),
        (["rec", "--help"], "rec"),
    ]:
        code = aos.main(argv)
        out = json.loads(capsys.readouterr().out.strip())
        assert code == 0
        assert out["ok"] is True
        assert out["help"] == expected_key
        assert ("usage" in out or "verbs" in out) and "examples" in out



def test_elements_observe_sets_the_flag():
    """`elements --in browser --observe` 产出的 step 必须带 observe:True，
    broker 的 op_elements 据此不调用 ensure_active("browser")，不顶窗。"""
    from frago.desktop import aos

    kind, steps = aos.parse(["elements", "--in", "browser", "--text", "Submit",
                             "--observe"])
    assert kind == "steps"
    assert len(steps) == 1
    assert steps[0]["op"] == "elements"
    assert steps[0]["in"] == "browser"
    assert steps[0]["text"] == "Submit"
    assert steps[0]["observe"] is True

    # 不带 --observe：step 上没有 observe 键。
    kind2, steps2 = aos.parse(["elements", "--in", "browser", "--text", "Submit"])
    assert kind2 == "steps"
    assert "observe" not in steps2[0]


def test_stale_ui_version_only_triggers_reload_once_across_connections(sealed_broker):
    """桌面页刷新重连是一条新 WebSocket 连接：若重连后上报的 uiVersion 仍与 broker 不符，
    决不能对同一个 uiVersion 再发第二次 reload，否则页面会陷入每秒一次的无限刷新循环。"""
    app = broker.build_app(dict(sealed_broker))
    stream_route = next(r for r in app.routes if getattr(r, "path", None) == "/stream")

    class FakeWS:
        def __init__(self, incoming):
            self.incoming = list(incoming)
            self.sent = []

        async def accept(self):
            pass

        async def send_text(self, text):
            self.sent.append(json.loads(text))

        async def receive_text(self):
            if not self.incoming:
                raise broker.WebSocketDisconnect()
            return json.dumps(self.incoming.pop(0))

    bad_layout = {
        "t": "layout",
        "contentId": "test-content",
        "instanceId": "default",
        "uiVersion": 999,
        "elements": {},
    }
    ws1 = FakeWS([bad_layout])
    asyncio.run(stream_route.endpoint(ws1))
    reloads_1 = [m for m in ws1.sent if m.get("t") == "reload"]
    assert len(reloads_1) == 1
    assert reloads_1[0]["want"] == 1 and reloads_1[0]["got"] == 999

    # 刷新后建立第二条连接，仍报同一个 uiVersion=999：不许再发 reload
    ws2 = FakeWS([bad_layout])
    asyncio.run(stream_route.endpoint(ws2))
    reloads_2 = [m for m in ws2.sent if m.get("t") == "reload"]
    assert reloads_2 == []



# ── 人类接管虚拟浏览器 + 弹出真窗过检（双档协同） ─────────────────────────


def test_aos_browser_mode_parses_head_and_headless():
    from frago.desktop import aos

    kind, steps = aos.parse(["browser", "mode", "--to", "head"])
    assert kind == "steps" and steps == [{"op": "browser.mode", "to": "head"}]

    kind2, steps2 = aos.parse(["browser", "mode", "--to", "headless"])
    assert kind2 == "steps" and steps2 == [{"op": "browser.mode", "to": "headless"}]

    kind3, steps3 = aos.parse(["browser", "mode", "--to", "takeover"])
    assert kind3 == "steps" and steps3 == [{"op": "browser.mode", "to": "takeover"}]

    kind4, steps4 = aos.parse(["browser", "mode", "--to", "release"])
    assert kind4 == "steps" and steps4 == [{"op": "browser.mode", "to": "release"}]

    with pytest.raises(aos.Fail) as err:
        aos.parse(["browser", "mode", "--to", "offscreen"])
    assert err.value.payload["allowed"] == ["headless", "head", "takeover", "release"]


def test_stage_browser_mouse_wheel_and_extended_keys():
    sb = broker.StageBrowser(19222, 1280, 800, "https://example.com")
    sent = []

    async def fake_send(method, params=None, *, timeout=10.0):
        sent.append((method, params))
        return {}

    sb.send = fake_send
    asyncio.run(sb.mouse("mouseWheel", 120.0, 240.0, delta_x=0.0, delta_y=80.0))
    assert sent[-1] == (
        "Input.dispatchMouseEvent",
        {"type": "mouseWheel", "x": 120.0, "y": 240.0, "deltaX": 0.0, "deltaY": 80.0},
    )

    asyncio.run(sb.key("Delete"))
    assert sent[-2][0] == "Input.dispatchKeyEvent"
    assert sent[-2][1]["key"] == "Delete" and sent[-2][1]["windowsVirtualKeyCode"] == 46

    asyncio.run(sb.key(" "))
    assert sent[-2][1]["text"] == " " and sent[-2][1]["windowsVirtualKeyCode"] == 32


def test_stage_browser_switch_mode_and_auto_return_on_window_close(monkeypatch):
    sb = broker.StageBrowser(19222, 1280, 800, "https://example.com/login", headless=True)
    sb.alive = True
    sb.target_id = "tab-1"
    events = []
    ensured = []

    async def fake_on_mode(headless, switching, error):
        events.append((headless, switching, error))

    sb.on_mode_change = fake_on_mode

    async def fake_eval(expr):
        if expr == "location.href":
            return "https://example.com/verify"
        return {"w": 1280, "h": 800}

    async def fake_ensure(port, role, *, headless=True):
        ensured.append((port, role, headless))

    async def fake_open_actor_tab():
        return {"id": "tab-2", "webSocketDebuggerUrl": "ws://127.0.0.1:19222/devtools/page/tab-2"}

    async def fake_attach(target):
        sb.target_id = target["id"]
        sb.alive = True

    async def fake_nav(url, wait=True, timeout=20.0):
        sb.current_url = url

    async def fake_refresh(reason=""):
        return {"w": 1280, "h": 800}

    async def fake_stream(fps=30):
        return None

    async def fake_nudge():
        return None

    pages_state = [{"id": "tab-1", "url": "https://example.com/verify"}]

    async def fake_list_pages(_port):
        return list(pages_state)

    monkeypatch.setattr(broker, "_ensure_cdp_instance", fake_ensure)
    monkeypatch.setattr(broker, "_list_pages", fake_list_pages)
    sb.evaluate = fake_eval
    sb._open_actor_tab = fake_open_actor_tab
    sb._attach = fake_attach
    sb.navigate = fake_nav
    sb.refresh_viewport = fake_refresh
    sb.start_stream = fake_stream
    sb.nudge_repaint = fake_nudge

    out = asyncio.run(sb.switch_mode(False, reason="弹出真窗过检"))
    assert out["headless"] is False and out["mode"] == "head"
    assert out["url"] == "https://example.com/verify"
    assert ensured[-1] == (19222, "演员", False)
    assert events == [(False, True, None), (False, False, None)]

    # 模拟人类在真实窗口完成 Cloudflare 验证后直接关闭了窗口（pages 变空），
    # verify_actor 自动切回无头虚拟窗格并恢复最新地址，同时自动释放人工接管标志。
    sb.takeover = True
    pages_state.clear()
    sb._last_verify_at = 0.0
    asyncio.run(sb.verify_actor())
    assert sb.headless is True
    assert sb.takeover is False
    assert ensured[-1] == (19222, "演员", True)
    assert sb.current_url == "https://example.com/verify"


def test_aos_wait_release_parses_and_polls_until_human_releases(monkeypatch):
    from frago.desktop import aos

    kind, fn = aos.parse(["wait", "--release"])
    assert kind == "local" and callable(fn)

    kind2, fn2 = aos.parse(["wait", "--release", "--timeout", "120"])
    assert kind2 == "local" and callable(fn2)

    with pytest.raises(aos.Fail) as err:
        aos.parse(["wait", "--release", "--url", "https://mail.qq.com"])
    assert "--release" in err.value.payload["error"]

    clock = FakeClock()
    monkeypatch.setattr(aos, "time", clock)

    statuses = [
        {"actor_takeover": True, "actor_mode": "headless", "actor_headless": True, "actor_switching": False},
        {"actor_takeover": True, "actor_mode": "headless", "actor_headless": True, "actor_switching": False},
        {"actor_takeover": False, "actor_mode": "headless", "actor_headless": True, "actor_switching": False},
    ]
    monkeypatch.setattr(aos, "get_status", lambda _rec, timeout=5.0: statuses.pop(0) if len(statuses) > 1 else statuses[0])
    monkeypatch.setattr(
        aos,
        "post",
        lambda _rec, _steps, timeout=5.0: {
            "results": [{"value": {"url": "https://wx.mail.qq.com/home/index", "title": "QQ邮箱 - 收件箱"}}]
        },
    )

    out = fn({"id": "default", "port": 18770})
    assert out["ok"] is True
    assert out["mode"] == "release" and out["matched"] == "release"
    assert out["takeover"] is False
    assert out["attempts"] == 3
    assert out["url"] == "https://wx.mail.qq.com/home/index"
    assert out["title"] == "QQ邮箱 - 收件箱"


def test_desktop_ui_assets_contain_takeover_and_headful_controls():
    assets = Path(stage.__file__).resolve().parent / "assets"
    html = (assets / "index.html").read_text(encoding="utf-8")
    js = (assets / "app.js").read_text(encoding="utf-8")
    assert 'id="browser-takeover-btn"' in html
    assert 'id="browser-headful-btn"' in html
    assert 'id="browser-ime-input"' in html
    assert "human.mouse" in js and "human.browser_mode" in js


def test_desktop_director_chat_supports_zh_and_en_i18n():
    """右下角透明输入区域与小花朵（#human-input）的所有文案必须同时提供 zh / en 双语字典，
    并随 WebUI 的 localStorage('language') 与 storage 事件实时切换。"""
    assets = Path(stage.__file__).resolve().parent / "assets"
    js = (assets / "app.js").read_text(encoding="utf-8")
    assert "HI_I18N" in js and "resolveUiLang" in js and "applyHumanInputLang" in js
    assert 'localStorage.getItem("language")' in js
    assert 'window.addEventListener("storage"' in js
    for required_en in (
        "Say something… (Enter to send, Shift+Enter for newline)",
        "Sent — continuing with your update",
        "Desktop reset · ready",
        "Reset",
        "Send",
    ):
        assert required_en in js


def test_desktop_director_chat_cmd_ctrl_enter_ime_and_term_source_guard():
    """验证透明输入条：
    1. 支持 Enter 发送（Shift+Enter 换行）；
    2. 具备中文输入法 compositionstart / compositionend 与 keyCode===229 组合输入保护；
    3. 空输入时禁用发送按钮，仅在存在文本时高亮发送按钮；
    4. aos term run 拦截直接原地修改源码文件的命令并引导交由 CLI Agent / 领域员工。
    """
    from frago.desktop import aos

    assets = Path(stage.__file__).resolve().parent / "assets"
    js = (assets / "app.js").read_text(encoding="utf-8")
    css = (assets / "style.css").read_text(encoding="utf-8")

    assert 'text.addEventListener("compositionstart"' in js
    assert 'text.addEventListener("compositionend"' in js
    assert "isComposing || e.isComposing || e.keyCode === 229" in js
    assert 'e.key === "Enter" && !e.shiftKey && !e.altKey' in js
    assert "function syncSendBtnState()" in js
    assert "#human-input .hi-foot:focus-within .hi-send" not in css
    assert "#human-input.has-text .hi-send:not(:disabled)" in css

    # 允许正常终端命令与通过 CLI Agent / 员工委派研发任务
    kind, steps = aos.parse(["term", "run", 'frago employee invoke frago-developer "修复 app.js 发送快捷键"'])
    assert kind == "steps" and steps[0]["op"] == "shell"

    # 拦截主操作员在 win:term 直接原地修改源码文件
    for forbidden_cmd in (
        "sed -i '' 's/foo/bar/g' src/frago/desktop/assets/app.js",
        "cat <<'EOF' > src/frago/server/main.py\nprint(1)\nEOF",
    ):
        with pytest.raises(aos.Fail) as exc_info:
            aos.parse(["term", "run", forbidden_cmd])
        assert "严禁在 win:term 中直接修改项目源码文件" in exc_info.value.payload["error"]
        assert "CLI Agent" in exc_info.value.payload["hint"]


def test_desktop_director_chat_auto_grow_scrollbar_and_fab_collapse():
    """右下角透明输入条与小花朵必须支持：
    1. 输入框随打字行数自增长（autoGrowInput + input 事件）且发送后回缩；
    2. 折叠态仅露出右下角小花朵（data-mode="collapsed" 隐藏 .hi-transparent-bar）；
    3. 活跃会话绑定时小花朵呈现呼吸光晕（data-session-active="true" .petal-aura）。
    """
    assets = Path(stage.__file__).resolve().parent / "assets"
    js = (assets / "app.js").read_text(encoding="utf-8")
    css = (assets / "style.css").read_text(encoding="utf-8")
    assert "function autoGrowInput()" in js
    assert 'text.addEventListener("input", autoGrowInput)' in js
    assert "function setExpanded(open, focusInput)" in js
    assert '#human-input[data-mode="collapsed"] .hi-transparent-bar' in css
    assert '#human-input[data-session-active="true"] .petal-aura' in css


def test_recorder_pump_error_cleans_frames_dir_and_closes_camera(tmp_path, monkeypatch):
    """录制抓帧循环若因写盘报错（如 Errno 28）或连接中断异常退出，
    必须自动复位 recording、清理临时帧目录与语音副本目录，并调用 close() 收走 9223 机位。"""
    import base64

    closed_ports: list[int] = []

    async def fake_close(self):
        self.alive = False
        self.ws = None
        closed_ports.append(self.port)

    monkeypatch.setattr(broker.StageRecorder, "close", fake_close)
    monkeypatch.setattr(
        broker,
        "_write_frame",
        lambda *_a, **_kw: (_ for _ in ()).throw(OSError(28, "No space left on device")),
    )

    class FakeWS:
        def __init__(self, messages):
            self._messages = list(messages)
            self.sent: list[str] = []

        async def send(self, payload: str):
            self.sent.append(payload)

        def __aiter__(self):
            return self

        async def __anext__(self):
            if not self._messages:
                raise StopAsyncIteration
            return self._messages.pop(0)

    rec = broker.StageRecorder(
        url="http://127.0.0.1:8093/app/agent_os",
        width=1920,
        height=1080,
        port=19223,
        fps=30,
        out_dir=tmp_path / "clips",
    )
    frame_msg = json.dumps({
        "method": "Page.screencastFrame",
        "params": {
            "sessionId": 1,
            "data": base64.b64encode(b"fake-jpeg").decode(),
        },
    })
    rec.ws = FakeWS([frame_msg])
    rec.alive = True

    asyncio.run(rec.start("disk-full-take"))
    frames_dir = rec.frames_dir
    assert frames_dir is not None and frames_dir.exists()
    voice_dir = rec.out_dir / "disk-full-take-voice"
    voice_dir.mkdir(parents=True, exist_ok=True)
    (voice_dir / "001.mp3").write_bytes(b"mp3")

    asyncio.run(rec._pump())

    assert rec.recording is False
    assert rec.alive is False
    assert rec.frames_dir is None
    assert not frames_dir.exists(), "异常退出后临时帧目录必须被自动删除"
    assert not voice_dir.exists(), "异常退出后未成片的语音副本目录必须被清理"
    assert closed_ports == [19223], "异常退出后必须关闭 9223 机位"
    assert rec.last_abort_reason and "No space left on device" in rec.last_abort_reason

    with pytest.raises(RuntimeError) as exc_info:
        asyncio.run(rec.stop())
    assert "上次录制已异常中止" in str(exc_info.value)


def test_recorder_duration_and_disk_limits_abort_and_cleanup(tmp_path, monkeypatch):
    """单次录制超过时长上限或临时盘剩余空间低于阈值时，自动中止录制并回收临时目录与机位。"""
    closed: list[int] = []

    async def fake_close(self):
        self.alive = False
        self.ws = None
        closed.append(self.port)

    monkeypatch.setattr(broker.StageRecorder, "close", fake_close)

    class DummyWS:
        async def send(self, _payload: str):
            return None

    rec = broker.StageRecorder(
        url="http://127.0.0.1:8093/app/agent_os",
        width=1920,
        height=1080,
        port=19223,
        fps=30,
        out_dir=tmp_path / "clips",
        max_duration_sec=60.0,
        min_free_bytes=1024,
    )
    rec.ws = DummyWS()
    rec.alive = True
    asyncio.run(rec.start("overtime-take"))
    frames_dir = rec.frames_dir
    assert frames_dir is not None and frames_dir.exists()

    # 模拟已录制超过 60s 上限，且画面静止由心跳 watchdog 触发巡检
    rec._t0 -= 65.0
    aborted = asyncio.run(rec.check_watchdog())
    assert aborted is True
    assert rec.recording is False
    assert not frames_dir.exists()
    assert closed == [19223]
    assert rec.last_abort_reason and "超过时长上限" in rec.last_abort_reason


def test_recorder_stop_encode_failure_still_cleans_frames_and_closes_camera(tmp_path, monkeypatch):
    """stop() 期间即便 ffmpeg 编码失败，也必须在 finally 中删除临时帧目录、清理半截 mp4 并收走机位。"""
    closed: list[int] = []

    async def fake_close(self):
        self.alive = False
        self.ws = None
        closed.append(self.port)

    async def fast_sleep(_sec):
        return None

    def failing_encode(_frames_dir, _stamps, out: Path, _fps: int):
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"partial-corrupt-mp4")
        raise RuntimeError("ffmpeg 失败: signal 15")

    monkeypatch.setattr(broker.StageRecorder, "close", fake_close)
    monkeypatch.setattr(broker.asyncio, "sleep", fast_sleep)
    monkeypatch.setattr(broker, "_encode", failing_encode)

    class DummyWS:
        async def send(self, _payload: str):
            return None

    rec = broker.StageRecorder(
        url="http://127.0.0.1:8093/app/agent_os",
        width=1920,
        height=1080,
        port=19223,
        fps=30,
        out_dir=tmp_path / "clips",
    )
    rec.ws = DummyWS()
    rec.alive = True
    asyncio.run(rec.start("encode-fail-take"))
    frames_dir = rec.frames_dir
    assert frames_dir is not None
    (frames_dir / "f000000.jpg").write_bytes(b"jpg")
    rec.stamps.append(0.03)

    with pytest.raises(RuntimeError, match="ffmpeg 失败"):
        asyncio.run(rec.stop())

    assert rec.recording is False
    assert not frames_dir.exists(), "编码失败后临时帧目录仍须清理"
    assert not (rec.out_dir / "encode-fail-take.mp4").exists(), "半截损坏的 mp4 必须清理"
    assert closed == [19223], "编码失败后仍须收走 9223 机位"


def test_desktop_director_session_persistence_and_active_session_restore_in_app_js():
    """验证 app.js 包含 frago_desktop_director_sid localStorage 持久化与 /api/workbench/desktop-voice/active-session 恢复逻辑。"""
    assets = Path(stage.__file__).resolve().parent / "assets"
    js = (assets / "app.js").read_text(encoding="utf-8")

    assert 'var DIRECTOR_SID_STORAGE_KEY = "frago_desktop_director_sid";' in js
    assert "localStorage.getItem(DIRECTOR_SID_STORAGE_KEY)" in js
    assert "localStorage.setItem(DIRECTOR_SID_STORAGE_KEY, clean)" in js
    assert "function persistDirectorSessionId(nextSid)" in js
    assert 'fetch("/api/workbench/desktop-voice/active-session")' in js
    assert 'fetch("/api/workbench/desktop-voice/active-session?agent="' in js
    assert "res && res.restored && res.session_id" in js
    assert "if (!userSentThisLoad)" in js


def test_daemon_stop_exempts_desktop_broker_and_descendants():
    """验证 daemon.py 停机清理子进程时豁免 frago.desktop.broker 及其后代进程（如 9222 浏览器）。"""
    from frago.server import daemon

    class FakeChildProc:
        def __init__(self, pid: int, cmd: list[str], *, ppid_val: int = 1000, descendants=None):
            self.pid = pid
            self._cmd = cmd
            self._ppid = ppid_val
            self._descendants = list(descendants or [])

        def cmdline(self) -> list[str]:
            return list(self._cmd)

        def ppid(self) -> int:
            return self._ppid

        def children(self, recursive: bool = True):
            return list(self._descendants)

    actor_browser = FakeChildProc(
        2002,
        ["/Applications/Chrome.app/Contents/MacOS/Chrome", "--remote-debugging-port=9222", "--headless"],
        ppid_val=2001,
    )
    broker_proc = FakeChildProc(
        2001,
        ["/usr/bin/python3", "-m", "frago.desktop.broker", '{"port": 8770}'],
        ppid_val=1000,
        descendants=[actor_browser],
    )
    normal_worker = FakeChildProc(
        2003,
        ["/usr/bin/python3", "-m", "frago.recipes.runner"],
        ppid_val=1000,
    )

    class FakeServerProc:
        pid = 1000

        def children(self, recursive: bool = True):
            return [broker_proc, actor_browser, normal_worker]

    assert daemon._is_desktop_broker_process(broker_proc) is True
    assert daemon._is_desktop_broker_process(actor_browser) is False
    assert daemon._is_desktop_broker_process(normal_worker) is False

    stoppable = daemon._collect_stoppable_children(FakeServerProc(), protected_pids={9999})
    assert [p.pid for p in stoppable] == [2003]


def test_broker_dynamically_refreshes_ui_version_when_assets_change(
    sealed_broker, monkeypatch
):
    """验证 broker 常驻保活期间，若磁盘上 assets/ 更新导致 stage.ui_version() 改变，broker 会动态更新 ui_version 并接受新前端 layout。"""
    current_ver = {"v": 1001}
    monkeypatch.setattr(broker, "_live_ui_version", lambda fallback=None: current_ver["v"])

    cfg = {**sealed_broker, "ui_version": 1001}
    app = broker.build_app(cfg)
    stream_route = next(r for r in app.routes if getattr(r, "path", None) == "/stream")

    class FakeWS:
        def __init__(self, incoming):
            self.incoming = list(incoming)
            self.sent = []

        async def accept(self):
            pass

        async def send_text(self, text):
            self.sent.append(json.loads(text))

        async def receive_text(self):
            if not self.incoming:
                raise broker.WebSocketDisconnect()
            return json.dumps(self.incoming.pop(0))

    # 模拟磁盘上 app.js 更新后，stage.ui_version() 变为 1002，前端刷新后携带 uiVersion=1002 连接常驻 broker
    current_ver["v"] = 1002
    new_layout = {
        "t": "layout",
        "contentId": "test-content",
        "instanceId": "default",
        "uiVersion": 1002,
        "elements": {"win:term": {"x": 10, "y": 10, "w": 800, "h": 500}},
    }
    ws = FakeWS([new_layout])
    asyncio.run(stream_route.endpoint(ws))

    reloads = [m for m in ws.sent if m.get("t") == "reload"]
    assert reloads == [], "常驻 broker 应动态感知最新磁盘 uiVersion=1002，绝不向已刷新的新前端发 reload"
    assert cfg["ui_version"] == 1002


def test_stage_browser_retina_screencast_and_restrained_petal_animation():
    """验证虚拟浏览器帧流按 2x Retina 像素上限 + quality=92 采集，且花瓣监听动画收敛为等比平滑呼吸。"""
    sb = broker.StageBrowser(19222, 1280, 872, "https://example.com")
    sent = []

    async def fake_send(method, params=None, *, wait=True, timeout=10.0):
        sent.append((method, params))
        return {}

    sb.send = fake_send
    asyncio.run(sb.start_stream(30))
    screencast_call = next(
        (params for method, params in sent if method == "Page.startScreencast"),
        None,
    )
    assert screencast_call == {
        "format": "jpeg",
        "quality": 92,
        "maxWidth": 2560,
        "maxHeight": 1744,
        "everyNthFrame": 1,
    }

    assets = Path(stage.__file__).resolve().parent / "assets"
    js = (assets / "app.js").read_text(encoding="utf-8")
    css = (assets / "style.css").read_text(encoding="utf-8")

    assert 'els.ctx.imageSmoothingQuality = "high";' in js
    assert "var smoothRms = 0;" in js
    assert '"rotate(" + st.baseAngle + "deg) scale(" + s + ", " + s + ")"' in js
    assert "nextRetargetAt" not in js
    assert "transform: scale(1.08);" in css






