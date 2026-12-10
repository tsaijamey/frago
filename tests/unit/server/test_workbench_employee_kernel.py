"""点员工卡片起会话时，这一场到底跑哪一家内核。

三件事，一件一条用例族：

1. **默认对齐**：请求里不写内核时，按点中的那张员工卡片的岗位配置补齐。岗位配置本来就是
   「这个岗位平时跑哪一家」的答案，界面上默认选中它、调用方不写这一栏，两处必须落到同一家。
2. **可手动改且留记录**：显式选了与岗位配置不同的一家，照常起；但要在
   ``~/.frago/workbench/kernel-overrides.jsonl`` 里留一条，含员工、岗位配置值、实际选择、
   时刻与会话编号。一致时不写——一致是常态，常态不该刷屏。
3. **身份说明写实际内核**：会话开头那段 ``<frago-employee …>`` 的 ``kernel=`` 取这一场
   真要跑的那一家；与岗位配置不同时，把岗位配置值一并注明。

全程打桩：不起真实 tmux，不碰真人员工编制，记录写到临时家目录。
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from frago.employee import EmployeeOntologyService, EmployeePostRecord
from frago.server.services import workbench_kernel_audit, workbench_new_session

POST_ID = "hr"
CONFIGURED = "agy"


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    """把家目录、员工编制目录与记录落点一起指到临时目录。

    打的是 ``HOME`` 而不是 ``Path.home``：回退目录、``expanduser``、记录落点三处都读这个
    环境变量，只换其中一处的话，用例会悄悄写到真人家目录里去。
    """
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("FRAGO_HOME", str(home / ".frago"))
    monkeypatch.setenv("FRAGO_EMPLOYEES_DIR", str(home / ".frago" / "employees"))
    EmployeeOntologyService().hire(POST_ID, title="HR", agent_kernel=CONFIGURED)
    return home


@pytest.fixture
def launches(monkeypatch):
    """记下起会话那一步拿到的内核与第一句话，不真起。"""
    calls: list[tuple[str, str]] = []

    def fake_start(agent_type, cwd, prompt, *, session_id):
        calls.append((agent_type, prompt))
        return workbench_new_session.PendingLaunch(
            handle=session_id,
            agent_type=agent_type,
            display_name=agent_type,
            cwd=cwd,
            session_id=session_id,
        )

    monkeypatch.setattr(workbench_new_session, "start_with_id", fake_start)
    return calls


@pytest.fixture
def client():
    from frago.server.app import create_app

    return TestClient(create_app(), client=("127.0.0.1", 50000))


def _records(home) -> list[dict]:
    return workbench_kernel_audit.read_kernel_overrides(path=_overrides_file(home))


def _overrides_file(home):
    return home / ".frago" / "workbench" / "kernel-overrides.jsonl"


class TestDefaultAlignment:
    def test_不写内核时按岗位配置起(self, client, sandbox, launches):
        """岗位配的是 agy，人只说"起一场 hr 的会话"——那就是 agy。"""
        res = client.post(
            "/api/workbench/sessions",
            json={"cwd": "", "text": "看板数据核对", "employee": POST_ID},
        )

        assert res.status_code == 201
        assert res.json()["agent"] == CONFIGURED
        assert [agent for agent, _ in launches] == [CONFIGURED]

    def test_补齐的内核写进身份说明(self, client, sandbox, launches):
        client.post(
            "/api/workbench/sessions",
            json={"cwd": "", "text": "看板数据核对", "employee": POST_ID},
        )

        _, prompt = launches[0]
        assert f'kernel="{CONFIGURED}"' in prompt
        # 与岗位配置一致：不多说一句，否则每场会话都要为一件正常的事付费
        assert "岗位配置写的是" not in prompt

    def test_不给内核又不是员工会话时回400(self, client, sandbox, launches):
        """没有哪一家是「不问就该跑」的：猜一家等于让账按另一家算，而账单上看不出这是猜的。"""
        res = client.post(
            "/api/workbench/sessions",
            json={"cwd": str(sandbox), "text": "干活"},
        )

        assert res.status_code == 400
        assert "没说要起哪一家 agent" in res.json()["detail"]
        assert launches == []


class TestManualOverride:
    def test_显式选别家照常起(self, client, sandbox, launches):
        res = client.post(
            "/api/workbench/sessions",
            json={"agent": "claude", "cwd": "", "text": "难活", "employee": POST_ID},
        )

        assert res.status_code == 201
        assert [agent for agent, _ in launches] == ["claude"]

    def test_身份说明写实际内核并注明岗位配置(self, client, sandbox, launches):
        client.post(
            "/api/workbench/sessions",
            json={"agent": "claude", "cwd": "", "text": "难活", "employee": POST_ID},
        )

        _, prompt = launches[0]
        assert 'kernel="claude"' in prompt
        assert f'kernel="{CONFIGURED}"' not in prompt
        assert f"内核：本场实际在跑 claude（岗位配置写的是 {CONFIGURED}）" in prompt

    def test_换过内核留一条记录(self, client, sandbox, launches):
        res = client.post(
            "/api/workbench/sessions",
            json={"agent": "claude", "cwd": "", "text": "难活", "employee": POST_ID},
        )
        sid = res.json()["session_id"]

        entries = _records(sandbox)
        assert len(entries) == 1
        entry = entries[0]
        assert entry["employee"] == POST_ID
        assert entry["configured_kernel"] == CONFIGURED
        assert entry["actual_kernel"] == "claude"
        assert entry["session_id"] == sid
        assert entry["source"] == "webui"
        assert isinstance(entry["at"], int) and entry["at"] > 0
        assert entry["at_text"]

    def test_与岗位配置一致时不留记录(self, client, sandbox, launches):
        """一致是常态。为常态每开一场写一行，这份账就被正常操作淹掉了。"""
        client.post(
            "/api/workbench/sessions",
            json={"agent": CONFIGURED, "cwd": "", "text": "常规活", "employee": POST_ID},
        )

        assert _records(sandbox) == []

    def test_记录落在一份只追加的文件里且人可以直接查(self, client, sandbox, launches):
        """不给命令行也能查：一条一行 JSON，``cat`` / ``jq`` 都行。"""
        for text in ("第一场", "第二场"):
            client.post(
                "/api/workbench/sessions",
                json={"agent": "claude", "cwd": "", "text": text, "employee": POST_ID},
            )

        raw = _overrides_file(sandbox).read_text(encoding="utf-8").splitlines()
        assert len(raw) == 2
        assert [json.loads(line)["actual_kernel"] for line in raw] == ["claude", "claude"]


class TestIdentityBlock:
    def test_不给实际内核时与从前一致(self, sandbox):
        """老调用方（CLI 派活、员工页预览）不传这个参数，拼出来的块一个字都不该变。"""
        block = EmployeeOntologyService().build_business_context_block(
            POST_ID, auto_sync=False
        )

        assert f'kernel="{CONFIGURED}"' in block
        assert "岗位配置写的是" not in block

    def test_给了不同的内核就写它并注明配置值(self, sandbox):
        block = EmployeeOntologyService().build_business_context_block(
            POST_ID, auto_sync=False, kernel="claude"
        )

        assert 'kernel="claude"' in block
        assert f"内核：本场实际在跑 claude（岗位配置写的是 {CONFIGURED}）" in block

    def test_给了同一个内核时不多说一句(self, sandbox):
        block = EmployeeOntologyService().build_business_context_block(
            POST_ID, auto_sync=False, kernel=CONFIGURED
        )

        assert f'kernel="{CONFIGURED}"' in block
        assert "岗位配置写的是" not in block


class TestAuditFile:
    def test_读回时跳过写了一半的那一行(self, tmp_path):
        """只追加的账里混进半行不该让整份读不出来。"""
        path = tmp_path / "kernel-overrides.jsonl"
        path.write_text(
            '{"employee": "hr", "actual_kernel": "claude"}\n'
            '{"employee": "hr", "actual_ker\n'
            '{"employee": "hr", "actual_kernel": "codex"}\n',
            encoding="utf-8",
        )

        entries = workbench_kernel_audit.read_kernel_overrides(path=path)

        assert [e["actual_kernel"] for e in entries] == ["claude", "codex"]

    def test_只取最近若干条(self, tmp_path):
        path = tmp_path / "kernel-overrides.jsonl"
        for i in range(5):
            workbench_kernel_audit.record_kernel_override(
                employee_id=POST_ID,
                configured_kernel=CONFIGURED,
                actual_kernel="claude",
                session_id=f"sid-{i}",
                path=path,
            )

        recent = workbench_kernel_audit.read_kernel_overrides(path=path, limit=2)

        assert [e["session_id"] for e in recent] == ["sid-3", "sid-4"]

    def test_写不动时不抛异常(self, tmp_path):
        """记不上账最多让一次事后核对少一行，起会话本身不该因此起不来。

        落点写在一块普通文件「下面」（``文件/x.jsonl``）：目录建不出来，写就必然失败。
        """
        blocker = tmp_path / "not-a-dir"
        blocker.write_text("我是一个文件，不是目录", encoding="utf-8")

        assert (
            workbench_kernel_audit.record_kernel_override(
                employee_id=POST_ID,
                configured_kernel=CONFIGURED,
                actual_kernel="claude",
                path=blocker / "x.jsonl",
            )
            is None
        )


class TestEmployeeRecordShape:
    def test_岗位记录默认内核为空时走请求那一栏(self, sandbox):
        """岗位没配内核就走显式那一栏：两条都在，只有一条能说话。"""
        record = EmployeePostRecord(member_post_id="plain", title="无内核岗位")
        from frago.server.routes.workbench import _resolve_session_kernel

        assert _resolve_session_kernel("codex", record) == "codex"
