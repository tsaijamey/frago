"""会话详情页标题别名与 CoreAgent 自动生成标题单测。"""

from __future__ import annotations

import json
import subprocess

import pytest
from fastapi.testclient import TestClient

from frago.init import hook_binary
from frago.server.services import session_observer, workbench_titles
from frago.session import record_reader
from frago.session.record_reader import SessionCard
from frago.session.unified_record import UnifiedRecord

SID = "00a02979-7eb4-5c70-94ae-867c8281e3f6"
CWD = "/tmp/repo"


def _rec(seq: int, kind: str, payload: dict) -> UnifiedRecord:
    return UnifiedRecord(
        id=f"r{seq}",
        session_id=SID,
        group_id=None,
        seq=seq,
        ts=seq,
        kind=kind,  # type: ignore[arg-type]
        agent_path=[],
        payload=payload,
    )


RECORDS = [
    _rec(0, "user.say", {"text": "为webUI的session detail的title增加一个editable功能"}),
    _rec(1, "agent.say", {"text": "已实现内联标题编辑和星号按钮调用 CoreAgent 生成标题。"}),
]


@pytest.fixture
def sessions_root(tmp_path, monkeypatch):
    """重定向 TITLES_FILE 到临时目录，使 _sessions_base_dir() 落在 tmp_path/sessions。"""
    titles_file = tmp_path / "workbench_titles.json"
    monkeypatch.setattr(workbench_titles, "TITLES_FILE", titles_file)
    return tmp_path / "sessions"


@pytest.fixture
def client(sessions_root, monkeypatch):
    from frago.server.app import create_app

    monkeypatch.setattr(
        record_reader,
        "list_sessions",
        lambda: [
            SessionCard(
                session_id=SID,
                family="claude-code",
                title="原始卡片标题",
                directory=CWD,
                created_at=0,
                last_active_at=0,
            )
        ],
    )
    monkeypatch.setattr(
        "frago.server.services.tmux_sessions_service.open_session_names", lambda: set()
    )
    return TestClient(create_app(), base_url="http://127.0.0.1:8093", client=("127.0.0.1", 50000))


class TestPerSessionTitleStorage:
    def test_写入同目录workbench_title文件并优先于原始标题(self, client, sessions_root):
        # 未修改时使用原始卡片标题
        rows = client.get("/api/workbench/sessions").json()
        assert rows[0]["title"] == "原始卡片标题"

        # 人类修改标题后写入 ~/.frago/sessions/<family>/<sid>/workbench-title.json
        resp = client.put(
            f"/api/workbench/sessions/{SID}/title",
            json={"title": "  自定义会话别名  "},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body == {"session_id": SID, "title": "自定义会话别名"}

        title_file = sessions_root / "claude" / SID / workbench_titles.TITLE_FILENAME
        assert title_file.is_file()
        saved = json.loads(title_file.read_text(encoding="utf-8"))
        assert saved == {"title": "自定义会话别名"}

        # WebUI 列表接口优先返回修改后的标题
        rows_after = client.get("/api/workbench/sessions").json()
        assert rows_after[0]["title"] == "自定义会话别名"

    def test_空标题返回400(self, client):
        resp = client.put(f"/api/workbench/sessions/{SID}/title", json={"title": "   "})
        assert resp.status_code == 400

    def test_未知会话返回404(self, client, monkeypatch):
        monkeypatch.setattr(record_reader, "list_sessions", lambda: [])
        resp = client.put(
            "/api/workbench/sessions/not-a-valid-sid/title",
            json={"title": "新标题"},
        )
        assert resp.status_code == 404


class TestGenerateTitleWithCoreAgent:
    def test_星号按钮调用coreagent生成并持久化到会话目录(
        self, client, sessions_root, monkeypatch
    ):
        monkeypatch.setattr(
            record_reader,
            "detect_family",
            lambda sid: "claude-code",
        )
        monkeypatch.setattr(
            session_observer,
            "load_slots",
            lambda directory, sid, family: {
                **session_observer.empty_slots(sid, family),
                "anchor": {"seq": 0, "text": "为 session detail 增加可编辑标题"},
            },
        )
        monkeypatch.setattr(
            record_reader,
            "read_records",
            lambda sid, after=0, limit=200, tail=False: list(RECORDS),
        )

        captured_prompts: list[str] = []

        def fake_ask(prompt: str) -> str:
            captured_prompts.append(prompt)
            return json.dumps({"title": "「会话详情页可编辑标题与AI生成」"}, ensure_ascii=False)

        monkeypatch.setattr(workbench_titles, "_ask_coreagent", fake_ask)

        resp = client.post(f"/api/workbench/sessions/{SID}/title/generate")
        assert resp.status_code == 200
        body = resp.json()
        assert body == {
            "session_id": SID,
            "title": "会话详情页可编辑标题与AI生成",
        }
        assert len(captured_prompts) == 1
        assert "为webUI的session detail的title增加一个editable功能" in captured_prompts[0]

        title_file = sessions_root / "claude" / SID / workbench_titles.TITLE_FILENAME
        assert title_file.is_file()
        assert json.loads(title_file.read_text(encoding="utf-8"))["title"] == (
            "会话详情页可编辑标题与AI生成"
        )

    def test_coreagent单轮命令行参数符合规范(self, tmp_path, monkeypatch):
        called: dict = {}
        fake_bin = tmp_path / "frago-core"
        fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")

        def fake_run(cmd, **kwargs):
            called["cmd"] = cmd
            called["input"] = kwargs.get("input")
            called["env"] = kwargs.get("env")
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps(
                    {
                        "type": "final",
                        "ok": True,
                        "text": json.dumps({"title": "单轮生成标题"}, ensure_ascii=False),
                    },
                    ensure_ascii=False,
                ),
                stderr="",
            )

        for key in (
            "FRAGO_KERNEL_MODEL",
            "FRAGO_KERNEL_ENDPOINT",
            "FRAGO_KERNEL_API_KEY",
            "FRAGO_KERNEL_WIRE",
            "FRAGO_COREAGENT_CWD_FILE",
        ):
            monkeypatch.setenv(key, f"polluted-{key}")
        monkeypatch.setattr(hook_binary, "get_hook_binary_path", lambda: str(fake_bin))
        monkeypatch.setattr(subprocess, "run", fake_run)

        out = workbench_titles._ask_coreagent("测试提示词")
        cmd = called["cmd"]
        assert cmd[:5] == [
            str(fake_bin),
            "--mode",
            "chat",
            "--as-role",
            "lightagent",
        ]
        assert "--instructions" in cmd
        idx = cmd.index("--instructions")
        assert cmd[idx + 1] == "session-title.md"
        assert "/" not in cmd[idx + 1]
        assert "-p" in cmd and "-" in cmd
        assert called["input"] == "测试提示词"
        for key in (
            "FRAGO_KERNEL_MODEL",
            "FRAGO_KERNEL_ENDPOINT",
            "FRAGO_KERNEL_API_KEY",
            "FRAGO_KERNEL_WIRE",
            "FRAGO_COREAGENT_CWD_FILE",
        ):
            assert key not in called["env"]
        assert workbench_titles._parse_generated_title(out) == "单轮生成标题"

    def test_上游HTTP400原始错误解析为可读提示(self, tmp_path, monkeypatch):
        fake_bin = tmp_path / "frago-core"
        fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")

        def fake_run(cmd, **kwargs):
            return subprocess.CompletedProcess(
                cmd,
                1,
                stdout=json.dumps(
                    {
                        "type": "final",
                        "ok": False,
                        "text": "",
                        "role": "lightagent",
                        "model": "minimax/minimax-m3.1-flash:free",
                        "error_kind": "llm",
                        "error": (
                            '没问到：HTTP 400 {"type":"error","error":{"type":'
                            '"invalid_request_error","message":"Reasoning is mandatory '
                            'for this endpoint and cannot be disabled."}}'
                        ),
                    },
                    ensure_ascii=False,
                ),
                stderr="",
            )

        monkeypatch.setattr(hook_binary, "get_hook_binary_path", lambda: str(fake_bin))
        monkeypatch.setattr(subprocess, "run", fake_run)

        with pytest.raises(workbench_titles.TitleGenerationFailed) as exc_info:
            workbench_titles._ask_coreagent("测试提示词")

        msg = str(exc_info.value)
        assert "HTTP 400" in msg
        assert "minimax/minimax-m3.1-flash:free" in msg
        assert "Reasoning is mandatory for this endpoint and cannot be disabled." in msg
        assert '{"type":"error"' not in msg

    def test_无对话记录返回409(self, client, monkeypatch):
        monkeypatch.setattr(
            record_reader,
            "detect_family",
            lambda sid: "claude-code",
        )
        monkeypatch.setattr(
            session_observer,
            "load_slots",
            lambda directory, sid, family: session_observer.empty_slots(sid, family),
        )
        monkeypatch.setattr(
            record_reader,
            "read_records",
            lambda sid, after=0, limit=200, tail=False: [],
        )
        resp = client.post(f"/api/workbench/sessions/{SID}/title/generate")
        assert resp.status_code == 409


class TestTitleCacheAndRaceGuard:
    """回归：开启列表快照缓存后，改名与星标生成必须同步更新缓存且不被在途旧任务反写。"""

    def test_开启列表快照缓存后手动改名与星标生成立刻生效不滑回(self, client, monkeypatch):
        from frago.server.routes import workbench as wb

        monkeypatch.setattr(wb, "_ALLOW_SESSION_ROWS_CACHE_IN_TESTS", True)
        with wb._ROUTE_CACHE_LOCK:
            wb._SESSION_ROWS_CACHE.clear()
            wb._SESSION_TITLE_PATCHES.clear()

        monkeypatch.setattr(record_reader, "detect_family", lambda sid: "claude-code")
        monkeypatch.setattr(
            session_observer,
            "load_slots",
            lambda directory, sid, family: session_observer.empty_slots(sid, family),
        )
        monkeypatch.setattr(
            record_reader,
            "read_records",
            lambda sid, after=0, limit=200, tail=False: list(RECORDS),
        )
        monkeypatch.setattr(
            workbench_titles,
            "_ask_coreagent",
            lambda prompt: '{"title": "星标生成新标题"}',
        )

        # 1. 先预热服务端列表快照缓存（此时为原始卡片标题）
        r0 = client.get("/api/workbench/sessions")
        assert r0.status_code == 200
        assert r0.json()[0]["title"] == "原始卡片标题"

        # 2. 手动改名后立刻再次拉取列表（命中新鲜缓存），不应滑回旧标题
        r_put = client.put(
            f"/api/workbench/sessions/{SID}/title",
            json={"title": "手动新标题"},
        )
        assert r_put.status_code == 200
        r1 = client.get("/api/workbench/sessions")
        assert r1.status_code == 200
        assert r1.json()[0]["title"] == "手动新标题"
        assert r1.json()[0]["custom_title"] == "手动新标题"

        # 3. 星标生成后立刻再次拉取列表（仍命中新鲜缓存），不应滑回手动标题或原标题
        r_gen = client.post(f"/api/workbench/sessions/{SID}/title/generate")
        assert r_gen.status_code == 200
        assert r_gen.json()["title"] == "星标生成新标题"
        r2 = client.get("/api/workbench/sessions")
        assert r2.status_code == 200
        assert r2.json()[0]["title"] == "星标生成新标题"
        assert r2.json()[0]["custom_title"] == "星标生成新标题"

    def test_在途列表重算任务晚于改名完成时不会将旧标题写回缓存(self, monkeypatch):
        import asyncio

        from frago.server.routes import workbench as wb

        monkeypatch.setattr(wb, "_ALLOW_SESSION_ROWS_CACHE_IN_TESTS", True)
        with wb._ROUTE_CACHE_LOCK:
            wb._SESSION_ROWS_CACHE.clear()
            wb._SESSION_TITLE_PATCHES.clear()

        async def _run() -> None:
            started = asyncio.Event()
            release = asyncio.Event()

            async def _fake_impl(**_kwargs):
                started.set()
                await release.wait()
                return (
                    [
                        {
                            "session_id": SID,
                            "title": "旧快照标题",
                            "raw_title": "旧快照标题",
                            "custom_title": None,
                        }
                    ],
                    1,
                )

            monkeypatch.setattr(wb, "_collect_workbench_session_rows_impl", _fake_impl)
            key = (None, 24.0, frozenset())
            task = wb._start_session_rows_task(
                key,
                filter_employee_id=None,
                window_hours=24.0,
                include_ids=None,
            )
            await started.wait()
            # 在途任务执行期间，用户改名落盘并登记标题补丁
            wb._patch_session_title_in_cache(SID, "并发改名后的新标题")
            release.set()
            rows, _total = await task
            assert rows[0]["title"] == "并发改名后的新标题"
            assert rows[0]["custom_title"] == "并发改名后的新标题"
            cached = wb._session_rows_cache_get(key)
            assert cached is not None
            assert cached[1][0]["title"] == "并发改名后的新标题"

        asyncio.run(_run())

