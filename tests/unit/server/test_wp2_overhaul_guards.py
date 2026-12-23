"""WP-2 专项验收与架构回归守卫单测。

覆盖 M3 / M6 / M7 门禁核心要求：
1. AST 校验本包路由 0 个阻塞型 0-await async def；
2. /api/status 脱离 storage.list_sessions() 且 P50 < 50 ms；
3. WebSocket 广播锁外并发 + 2s 单连接超时，慢客户端不阻塞健康连接；
4. CLI LazyGroup 冷启动与高频子命令 < 150 ms，且不提前拉入 FastAPI/agent_driver/session；
5. recipes.local.json 0o600 原子锁写与 config.json 原子锁写；
6. session/search.py 原生 coreagent + agy + 冷归档双源去重召回与 rg timeout；
7. 大 JSONL (>2 MB) 尾部逆向读取性能与正确性（claude_sessions / transcript_completion）；
8. SchedulerService._load() stat 缓存跳过未变解析；
9. 动态端口 resolve_server_port() 与 6 处运行期消费点 + restarter /api/info；
10. 零先验隐私路径零命中、8 个死模块清退与 3 个禁删模块保护守卫。
"""

from __future__ import annotations

import ast
import asyncio
import json
import os
import shutil
import stat
import statistics
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SRC_DIR = REPO_ROOT / "src" / "frago"


# --------------------------------------------------------------------------- #
# 1. AST 校验：本包所有路由 0 个阻塞型 0-await async def
# --------------------------------------------------------------------------- #
def test_no_blocking_zero_await_async_routes_in_wp2_scope() -> None:
    fenced = {"workbench.py", "decisions.py", "employees.py"}
    # 允许仅作纯内存 asyncio.create_task 派发的 async 路由（无磁盘/子进程阻塞）
    allowed_pure_task_routes = {("settings.py", "refresh_model_rankings_endpoint")}
    routes_dir = SRC_DIR / "server" / "routes"
    offenders: list[str] = []

    for path in sorted(routes_dir.glob("*.py")):
        if path.name == "__init__.py" or path.name in fenced:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.AsyncFunctionDef):
                continue
            is_route = any(
                isinstance(d, ast.Call)
                and isinstance(d.func, ast.Attribute)
                and isinstance(d.func.value, ast.Name)
                and d.func.value.id == "router"
                and d.func.attr
                in {"get", "post", "put", "delete", "patch", "head", "options", "api_route"}
                for d in node.decorator_list
            )
            if not is_route:
                continue
            has_await = any(
                isinstance(n, (ast.Await, ast.AsyncFor, ast.AsyncWith))
                for n in ast.walk(node)
            )
            if not has_await and (path.name, node.name) not in allowed_pure_task_routes:
                offenders.append(f"{path.name}:{node.lineno} async def {node.name}")

    assert not offenders, "发现阻塞型 0-await async def 路由：\n" + "\n".join(offenders)


# --------------------------------------------------------------------------- #
# 2. /api/status 脱钩 storage.list_sessions() & P50 < 50 ms
# --------------------------------------------------------------------------- #
def test_api_status_decoupled_and_under_50ms() -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from frago.server.routes.system import router as system_router
    from frago.server.services import system_service

    system_service._reset_browser_status_cache()
    mock_svc = MagicMock()
    mock_svc.list_sessions.return_value = [
        MagicMock(session_id="s-run-1", lifecycle_state="running"),
        MagicMock(session_id="s-done-1", lifecycle_state="completed"),
    ]
    fake_launcher = MagicMock()
    fake_launcher.chrome_path = "/usr/bin/chrome"
    fake_launcher.get_status.return_value = {"running": False}

    app = FastAPI()
    app.include_router(system_router, prefix="/api")
    client = TestClient(app)

    with (
        patch("frago.session.service.get_default_session_service", return_value=mock_svc),
        patch("frago.server.services.coreagent_runner.live_states", return_value={}),
        patch("frago.browser.cdp.launcher.ChromeLauncher", return_value=fake_launcher) as launcher_cls,
        patch(
            "frago.session.storage.list_sessions",
            side_effect=AssertionError("GET /api/status must NEVER call storage.list_sessions"),
        ),
    ):
        # Warm up once (populates 5s browser status TTL cache)
        first = client.get("/api/status")
        assert first.status_code == 200
        assert first.json()["tasks_running"] == 1

        latencies_ms: list[float] = []
        for _ in range(7):
            t0 = time.perf_counter()
            resp = client.get("/api/status")
            latencies_ms.append((time.perf_counter() - t0) * 1000)
            assert resp.status_code == 200
            assert resp.json()["tasks_running"] == 1

        # 5s TTL cache ensures ChromeLauncher is probed only once across rapid polls
        assert launcher_cls.call_count == 1
        assert statistics.median(latencies_ms) < 50.0, f"/api/status P50 too slow: {latencies_ms}"


# --------------------------------------------------------------------------- #
# 3. WS 慢客户端隔离、死常量清理与 TIMELINE_EVENT 载荷双字段兼容
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_ws_broadcast_isolates_slow_client_and_drops_dead_constants() -> None:
    from frago.server import websocket as ws_mod

    assert not hasattr(ws_mod.MessageType, "DATA_TASKS")
    assert not hasattr(ws_mod.MessageType, "DATA_DASHBOARD")
    assert not hasattr(ws_mod.MessageType, "SESSION_SYNC")
    assert not hasattr(ws_mod, "broadcast_session_sync")

    cm = ws_mod.ConnectionManager()
    fast_received: list[str] = []
    fast_received_at: list[float] = []

    class FastWS:
        async def accept(self) -> None:
            pass

        async def send_text(self, text: str) -> None:
            fast_received.append(text)
            fast_received_at.append(time.monotonic())

    class HungWS:
        async def accept(self) -> None:
            pass

        async def send_text(self, _text: str) -> None:
            await asyncio.sleep(10.0)

    fast = FastWS()
    hung = HungWS()
    await cm.connect(fast)  # type: ignore[arg-type]
    await cm.connect(hung)  # type: ignore[arg-type]

    # Patch wait_for timeout briefly via monkeypatch? Use real 2s timeout to assert real contract,
    # and assert healthy client receives immediately (< 0.2s) AND new connect isn't blocked by lock!
    t0 = time.monotonic()
    bcast_task = asyncio.create_task(cm.broadcast({"type": "ping", "data": {"ok": True}}))

    await asyncio.sleep(0.05)
    # Healthy client already received while hung client is still pending
    assert len(fast_received) == 1
    assert (fast_received_at[0] - t0) < 0.2

    # Lock is NOT held during broadcast: a third client can connect immediately
    third = FastWS()
    await asyncio.wait_for(cm.connect(third), timeout=0.2)  # type: ignore[arg-type]

    await bcast_task
    # Hung client timed out (~2s) and was evicted; fast + third remain connected
    assert hung not in cm.active_connections
    assert fast in cm.active_connections
    assert third in cm.active_connections


@pytest.mark.asyncio
async def test_timeline_broadcast_carries_both_data_and_event() -> None:
    from frago.server import app as app_mod
    from frago.server import websocket as ws_mod

    hooks = []
    sent: list[dict] = []

    async def _fake_broadcast(msg: dict) -> None:
        sent.append(msg)

    with patch.object(ws_mod.manager, "broadcast", side_effect=_fake_broadcast):
        app_mod._wire_timeline_broadcast(hooks.append)
        assert len(hooks) == 1
        hooks[0](
            {
                "id": "e1",
                "ts": "2026-12-23T12:00:00Z",
                "data_type": "os_event",
                "event": "desktop_ready",
                "data": {"title": "Desktop Ready"},
            }
        )
        await asyncio.sleep(0.05)

    assert len(sent) == 1
    msg = sent[0]
    assert msg["type"] == ws_mod.MessageType.TIMELINE_EVENT
    assert msg["data"]["id"] == "e1"
    assert msg["event"] == msg["data"]


# --------------------------------------------------------------------------- #
# 4. CLI LazyGroup 冷启动 < 150 ms & 不提前拉入重型子系统
# --------------------------------------------------------------------------- #
def test_cli_lazy_startup_under_150ms_and_skips_heavy_imports() -> None:
    env = {**os.environ, "FRAGO_ALLOW_CHECKOUT_CLI": "1"}
    python_exe = sys.executable

    # Confirm importing frago.cli.main does NOT pull in fastapi / agent_driver / session
    check = subprocess.run(
        [
            python_exe,
            "-c",
            (
                "import sys, frago.cli.main; "
                "heavy = [m for m in ('fastapi', 'frago.agent_driver', 'frago.session') if m in sys.modules]; "
                "assert not heavy, f'Unexpected eager imports: {heavy}'; "
                "ctx = __import__('click').Context(frago.cli.main.cli); "
                "assert 'session' in frago.cli.main.cli.lazy_subcommands; "
                "assert frago.cli.main.cli.get_command(ctx, 'sessions') is not None"
            ),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert check.returncode == 0, check.stderr

    # Measure P50 across 5 warm runs for import + high-frequency --help commands
    for label, argv in (
        ("import frago.cli.main", [python_exe, "-c", "import frago.cli.main"]),
        ("frago --help", [python_exe, "-m", "frago.cli.entry", "--help"]),
        ("frago todo --help", [python_exe, "-m", "frago.cli.entry", "todo", "--help"]),
        ("frago def --help", [python_exe, "-m", "frago.cli.entry", "def", "--help"]),
    ):
        samples: list[float] = []
        for _ in range(5):
            t0 = time.perf_counter()
            proc = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=15)
            samples.append((time.perf_counter() - t0) * 1000)
            assert proc.returncode == 0, f"{label} failed: {proc.stderr}"
        p50 = statistics.median(samples)
        assert p50 < 150.0, f"{label} P50={p50:.1f}ms >= 150ms (runs={samples})"


# --------------------------------------------------------------------------- #
# 5. recipes.local.json 0o600 原子锁写 & config.json warm_convs 原子锁写
# --------------------------------------------------------------------------- #
def test_recipe_secrets_atomic_locked_write_with_0600(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from frago.server.services.recipe_secrets_service import RecipeSecretsService

    secrets_file = tmp_path / "recipes.local.json"
    monkeypatch.setattr(RecipeSecretsService, "SECRETS_PATH", secrets_file)

    res = RecipeSecretsService.update_recipe_secrets("demo_recipe", {"api_key": "sk-secret-123"})
    assert res == {"status": "ok"}
    assert secrets_file.is_file()
    loaded = json.loads(secrets_file.read_text(encoding="utf-8"))
    assert loaded["demo_recipe"]["api_key"] == "sk-secret-123"
    if os.name != "nt":
        mode = stat.S_IMODE(secrets_file.stat().st_mode)
        assert mode == 0o600, f"Expected 0o600, got {oct(mode)}"
    # Lock sidecar created by file_guard.locked_file
    assert (tmp_path / ".recipes.local.json.lock").exists()


def test_primary_lifecycle_warm_convs_uses_atomic_lock(tmp_path: Path) -> None:
    from frago.server.services.primary.lifecycle import record_warm_conv

    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"server": {"port": 9001}}), encoding="utf-8")
    record_warm_conv("feishu:oc_test_1", cfg, max_convs=8, fallback_key="default")

    saved = json.loads(cfg.read_text(encoding="utf-8"))
    assert saved["server"]["port"] == 9001
    assert saved["primary_agent"]["warm_convs"] == ["feishu:oc_test_1"]
    assert (tmp_path / ".config.json.lock").exists()


# --------------------------------------------------------------------------- #
# 6. session/search.py 原生 coreagent + agy + 冷归档双源去重召回
# --------------------------------------------------------------------------- #
@pytest.mark.skipif(shutil.which("rg") is None, reason="ripgrep not on PATH")
def test_search_backup_deduplicates_native_and_cold_archive(tmp_path: Path) -> None:
    from frago.session.search import search_backup

    cold_root = tmp_path / "sessions"
    coreagent_root = tmp_path / "coreagent_sessions"
    agy_root = tmp_path / "agy_brain"

    # 1. Session present in BOTH native coreagent AND cold archive -> must deduplicate to 1 hit preferring native
    shared_sid = "core_shared_001"
    native_core = coreagent_root / "-proj-a" / f"{shared_sid}.jsonl"
    native_core.parent.mkdir(parents=True)
    native_core.write_text(
        json.dumps(
            {
                "type": "user",
                "timestamp": "2026-12-23T10:00:00Z",
                "cwd": "/proj/a",
                "message": {"content": "unique_wp2_quantum_marker native"},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    cold_core = cold_root / "coreagent" / shared_sid / "raw.jsonl"
    cold_core.parent.mkdir(parents=True)
    cold_core.write_text(
        json.dumps(
            {
                "type": "user",
                "timestamp": "2026-12-23T09:00:00Z",
                "cwd": "/proj/a",
                "message": {"content": "unique_wp2_quantum_marker archive"},
            }
        )
        + "\n",
        encoding="utf-8",
    )

    # 2. Native-only agy session (inside hidden .system_generated/logs/transcript.jsonl)
    agy_sid = "agy-native-002"
    native_agy = agy_root / agy_sid / ".system_generated" / "logs" / "transcript.jsonl"
    native_agy.parent.mkdir(parents=True)
    native_agy.write_text(
        json.dumps(
            {
                "step_index": 1,
                "type": "USER_INPUT",
                "created_at": "2026-12-23T11:00:00Z",
                "content": "unique_wp2_quantum_marker agy native",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    # 3. Cold-archive-only historical claude session -> must still be recalled
    old_sid = "claude-cold-003"
    cold_claude = cold_root / "claude" / old_sid / "raw.jsonl"
    cold_claude.parent.mkdir(parents=True)
    cold_claude.write_text(
        json.dumps(
            {
                "type": "user",
                "timestamp": "2026-06-01T08:00:00Z",
                "cwd": "/old/proj",
                "message": {"content": "unique_wp2_quantum_marker historical"},
            }
        )
        + "\n",
        encoding="utf-8",
    )

    hits, scanned, warnings = search_backup(
        ["unique_wp2_quantum_marker"],
        root=cold_root,
        coreagent_root=coreagent_root,
        agy_root=agy_root,
        include_native=True,
    )
    assert warnings == []
    # Deduplicated count: 3 unique sessions (shared_sid counted once!)
    assert scanned == 3
    by_sid = {h.session_id: h for h in hits}
    assert set(by_sid) == {shared_sid, agy_sid, old_sid}
    assert len(hits) == 3
    # Native path wins over cold archive for shared_sid
    assert by_sid[shared_sid].location == str(native_core)
    assert by_sid[shared_sid].degraded is False
    assert by_sid[agy_sid].source == "agy"
    assert by_sid[agy_sid].location == str(native_agy)
    assert by_sid[old_sid].source == "claude"


# --------------------------------------------------------------------------- #
# 7. 大 JSONL (> 2 MB) 尾部逆向读取性能与正确性
# --------------------------------------------------------------------------- #
def test_large_jsonl_tail_read_fast_and_accurate(tmp_path: Path) -> None:
    from frago.session import claude_sessions as cs
    from frago.session import transcript_completion as tc

    proj = tmp_path / "proj"
    proj.mkdir()
    sid = "huge-session"
    jsonl = proj / f"{sid}.jsonl"

    # Build a >2.5 MB JSONL with 500 bulky old records + 2 fresh tail records
    filler_payload = "X" * 5200
    old_line = json.dumps(
        {
            "type": "user",
            "timestamp": "2026-12-01T00:00:00Z",
            "message": {"role": "user", "content": filler_payload},
        }
    )
    tail_user = json.dumps(
        {
            "type": "user",
            "timestamp": "2026-12-23T12:00:00Z",
            "message": {"role": "user", "content": "final user question"},
        }
    )
    tail_assistant = json.dumps(
        {
            "type": "assistant",
            "uuid": "uuid-tail-final",
            "requestId": "req-tail-final",
            "timestamp": "2026-12-23T12:00:05Z",
            "message": {
                "role": "assistant",
                "stop_reason": "end_turn",
                "content": [{"type": "text", "text": "final tail answer"}],
            },
        }
    )
    with open(jsonl, "w", encoding="utf-8") as fh:
        for _ in range(520):
            fh.write(old_line + "\n")
        fh.write(tail_user + "\n")
        fh.write(tail_assistant + "\n")

    assert jsonl.stat().st_size > 2 * 1024 * 1024

    t0 = time.perf_counter()
    msgs = cs.read_session_messages(sid, limit=10, projects_root=tmp_path)
    verdict = tc.evaluate_file(jsonl)
    elapsed_ms = (time.perf_counter() - t0) * 1000

    assert msgs is not None
    assert msgs["truncated"] is True
    assert msgs["returned_messages"] == 10
    assert msgs["messages"][-1]["text"] == "final tail answer"
    assert verdict.done is True
    assert verdict.final_text == "final tail answer"
    assert verdict.last_uuid == "uuid-tail-final"
    assert elapsed_ms < 250.0, f"Tail read unexpectedly slow: {elapsed_ms:.1f}ms"


# --------------------------------------------------------------------------- #
# 8. SchedulerService._load() stat 缓存跳过未变解析
# --------------------------------------------------------------------------- #
def test_scheduler_load_skips_reparse_when_unchanged(tmp_path: Path) -> None:
    from frago.server.services.scheduler_service import SchedulerService

    svc = SchedulerService()
    svc._schedules_path = tmp_path / "schedules.json"
    svc._schedules_path.write_text(json.dumps({"schedules": []}), encoding="utf-8")

    with patch("frago.server.services.scheduler_service.json.loads", wraps=json.loads) as spy_loads:
        svc._load()
        assert spy_loads.call_count == 1
        svc._load()
        assert spy_loads.call_count == 1, "Unchanged schedules.json should hit stat cache"


# --------------------------------------------------------------------------- #
# 9. 动态端口 resolve_server_port() 与消费点联动
# --------------------------------------------------------------------------- #
def test_resolve_server_port_and_consumers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from frago.browser.cdp.landing import landing_page_url
    from frago.desktop.health import expected_desktop_url
    from frago.recipes.app_state import page_url
    from frago.recipes.runner import _bus_url
    from frago.server.port import resolve_server_port

    monkeypatch.delenv("FRAGO_SERVER_PORT", raising=False)
    cfg = tmp_path / ".frago" / "config.json"
    cfg.parent.mkdir(parents=True)
    cfg.write_text(json.dumps({"server": {"port": 9123}}), encoding="utf-8")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    assert resolve_server_port() == 9123
    assert ":9123/app/agent_os" in expected_desktop_url("bc98c2f8114b")
    assert landing_page_url() == "http://127.0.0.1:9123/browser/dashboard"
    assert page_url("demo") == "http://localhost:9123/app/demo"
    assert _bus_url() == "http://127.0.0.1:9123"

    # Env var overrides config.json
    monkeypatch.setenv("FRAGO_SERVER_PORT", "9456")
    assert resolve_server_port() == 9456
    assert landing_page_url() == "http://127.0.0.1:9456/browser/dashboard"
    assert page_url("demo") == "http://localhost:9456/app/demo"


def test_restarter_probes_api_info_on_resolved_port(monkeypatch: pytest.MonkeyPatch) -> None:
    from frago.server import restarter

    monkeypatch.setenv("FRAGO_SERVER_PORT", "9777")
    requested: list[tuple[str, int, str]] = []

    class FakeResp:
        status = 200

    class FakeConn:
        def __init__(self, host: str, port: int, timeout: int = 3):
            self.host = host
            self.port = port

        def request(self, method: str, path: str) -> None:
            requested.append((self.host, self.port, f"{method} {path}"))

        def getresponse(self) -> FakeResp:
            return FakeResp()

        def close(self) -> None:
            pass

    monkeypatch.setattr(restarter.http.client, "HTTPConnection", FakeConn)
    ok, detail = restarter._wait_for_healthy(timeout=5)
    assert ok is True
    assert "port=9777" in detail
    assert requested == [("127.0.0.1", 9777, "GET /api/info")]


# --------------------------------------------------------------------------- #
# 10. 隐私路径零命中、死模块清退与保底模块存续守卫
# --------------------------------------------------------------------------- #
def test_zero_developer_privacy_paths_in_wp2_backend_and_books() -> None:
    # 围栏外文件（employee/service.py、ontology/**、client/**）由其他工作包负责
    excluded_prefixes = (
        "src/frago/client/",
        "src/frago/server/assets/",
        "src/frago/ontology/",
        "src/frago/employee/",
    )
    forbidden = ("/Users/frago", "/home/yammi", "claudebinary-")
    hits: list[str] = []

    for path in sorted(SRC_DIR.rglob("*")):
        if not path.is_file() or path.suffix not in {".py", ".md", ".yaml", ".yml", ".json", ".sh"}:
            continue
        rel = path.relative_to(REPO_ROOT).as_posix()
        if rel.startswith(excluded_prefixes):
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        for token in forbidden:
            if token in text:
                hits.append(f"{rel} contains {token!r}")

    assert not hits, "发现未净化的开发机隐私路径：\n" + "\n".join(hits)
    assert not (SRC_DIR / "_resources" / "extension_bundle" / "coscli_output").exists()


def test_dead_modules_removed_and_protected_modules_kept() -> None:
    removed = (
        "src/frago/session/title_manager.py",
        "src/frago/server/services/observer_slots_cleanup.py",
        "src/frago/server/services/resume_inbox.py",
        "src/frago/server/services/base_service.py",
        "src/frago/browser/cdp/retry.py",
        "src/frago/init/formatter.py",
        "src/frago/init/recovery.py",
        "src/frago/run/discovery.py",
    )
    for rel in removed:
        assert not (REPO_ROOT / rel).exists(), f"死模块未删除: {rel}"

    kept = (
        "src/frago/recipes/runtime/frago_recipe.py",
        "src/frago/server/restarter.py",
        "src/frago/cli/entry.py",
    )
    for rel in kept:
        assert (REPO_ROOT / rel).is_file(), f"禁止误删的模块缺失: {rel}"


def test_settings_contract_error_sanitization_and_lazy_cache() -> None:
    from frago.ontology import ActionContractError
    from frago.server.routes import settings as settings_routes

    sanitized = settings_routes._sanitize_contract_error(
        ActionContractError("ActionContract 'foo' precondition 'bar' failed"),
        fallback="无法保存设置，请检查参数。",
    )
    assert sanitized == "无法保存设置，请检查参数。"
    assert "ActionContract" not in sanitized
    assert "precondition" not in sanitized

    c1 = settings_routes._get_clear_quota_contract()
    c2 = settings_routes._get_clear_quota_contract()
    assert c1 is c2


def test_api_status_uses_indexed_running_query_under_50ms_at_8550_scale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0 #1 回归守卫：8,550+ 条存量会话下 SystemService.get_status() 必须走 idx_state_lifecycle 索引且 P50 < 50 ms。"""
    import statistics

    from frago.server.services import coreagent_runner, system_service
    from frago.session.service import SessionOntologyService
    from frago.session.store import SessionOntologyStore

    db_path = tmp_path / "session-ontology.db"
    store = SessionOntologyStore(db_path)
    conn = store._get_conn()
    now = int(time.time())
    sessions_rows = []
    state_rows = []
    for i in range(8550):
        sid = f"ses-scale-{i:05d}"
        lc = "running" if i < 3 else "completed"
        sessions_rows.append(
            (sid, "coreagent", "human", 0, "/tmp", None, "", "", 0, now - 100, "{}")
        )
        state_rows.append(
            (sid, lc, 1, 0, 1, 0, None, None, "", now - 10, "{}")
        )
    with conn:
        conn.executemany(
            "INSERT INTO sessions(session_id, agent_kernel_id, origin, is_worker, "
            "cwd, employee_id, transcript_uri, prompt_head, clone_depth, created_at, extra_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            sessions_rows,
        )
        conn.executemany(
            "INSERT INTO session_state(session_id, lifecycle_state, turn_seq, abort_epoch, "
            "step_count, queue_suspended, block_reason, waiting_reason, summary, updated_at, state_extra_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            state_rows,
        )

    assert store.list_running_session_ids() == frozenset(
        {"ses-scale-00000", "ses-scale-00001", "ses-scale-00002"}
    )

    svc = SessionOntologyService(store=store)
    monkeypatch.setattr(
        svc,
        "list_sessions",
        lambda: (_ for _ in ()).throw(AssertionError("get_status() 不得退回全表 list_sessions()")),
    )
    monkeypatch.setattr("frago.session.service.get_default_session_service", lambda: svc)
    monkeypatch.setattr(coreagent_runner, "live_states", lambda: {})
    monkeypatch.setattr(system_service, "_get_browser_status_cached", lambda: (False, False))
    monkeypatch.setattr(system_service, "_BROWSER_STATUS_CACHE", None)

    timings_ms: list[float] = []
    last_status: dict[str, object] = {}
    for _ in range(10):
        t0 = time.perf_counter()
        last_status = system_service.SystemService.get_status()
        timings_ms.append((time.perf_counter() - t0) * 1000.0)

    assert last_status["tasks_running"] == 3
    p50 = statistics.median(timings_ms)
    assert p50 < 50.0, f"8,550 行规模 get_status() P50={p50:.2f}ms 超过 50ms 硬门禁: {timings_ms}"
