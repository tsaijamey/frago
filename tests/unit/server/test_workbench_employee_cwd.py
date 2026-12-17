"""点员工卡片起会话时，「在哪个目录里干活」这一栏怎么定。

盯的是这一栏的四档回退顺序，以及它只对员工会话生效：

1. 人写了路径 → 用他写的（手上写下的路径比岗位默认值更贴近这一场要做的事）；
2. 人没写、岗位配了 → 用岗位那一栏（"到那个员工的领地里去"）；
3. 人没写、岗位也没配 → 落到 ``~/.frago``，并且**先把目录建出来**。从前这一档回 400
   「起始目录不能是空的」，人点卡片、什么都没填，看到的是一句要他先去填一栏的话——
   而这一栏本来就该有默认值；
4. 人写的路径以 ``~`` 开头 → 展开成绝对路径再往下传。``~`` 是给人写的，起会话那一步
   认的是绝对路径，不展开的话它会被当成一个字面叫 ``~`` 的目录。

普通工作台会话（没有员工编号）不受这些回退影响：没填目录仍然回 400。那一档没有
"某个岗位的领地"可以退，退到哪儿都是凭空替人做了主。

全程打桩：不起真实 tmux，不碰真实员工编制。
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from frago.employee import EmployeePostRecord
from frago.server.services import workbench_new_session

POST_ID = "stock"


@pytest.fixture
def fake_home(tmp_path, monkeypatch):
    """这一栏的回退落在 ``Path.home() / '.frago'``，用例得把家目录指到临时目录。

    打桩的是 ``HOME`` 而不是 ``Path.home``：``Path.home()`` 与 ``expanduser`` 都读这个
    环境变量，只换 ``Path.home`` 的话回退那一档会指到临时目录、而 ``~`` 展开那一档仍
    指向真人的家目录，两条用例各验一半，谁都没被验到。
    """
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    return home


@pytest.fixture
def launches(monkeypatch):
    """记下起会话那一步拿到的目录，不真起。"""
    calls: list[str] = []

    def fake_start(agent_type, cwd, prompt, *, session_id):
        calls.append(cwd)
        return workbench_new_session.PendingLaunch(
            handle=session_id,
            agent_type=agent_type,
            display_name="Claude Code",
            cwd=cwd,
            session_id=session_id,
        )

    monkeypatch.setattr(workbench_new_session, "start_with_id", fake_start)
    return calls


@pytest.fixture
def posts(monkeypatch):
    """一份可控的员工编制。用例往里放一条，就等于"这个岗位存在"。"""

    def _register(record: EmployeePostRecord | None):
        monkeypatch.setattr(
            "frago.server.routes.workbench.get_post", lambda _post_id: record, raising=True
        )

    monkeypatch.setattr("frago.server.routes.workbench.save_post", lambda _r: None)
    return _register


@pytest.fixture
def client(monkeypatch):
    # 员工语境块是另一条路的事，这里换成一句占位，用例只盯目录。
    class _FakeService:
        def build_business_context_block(self, _post_id, **_kw):
            return "<frago-employee id='stock'>…</frago-employee>"

    monkeypatch.setattr("frago.server.routes.workbench.EmployeeOntologyService", _FakeService)

    from frago.server.app import create_app

    return TestClient(create_app(), base_url="http://127.0.0.1:8093", client=("127.0.0.1", 50000))


def _start(client, *, cwd: str, employee: str = POST_ID):
    return client.post(
        "/api/workbench/sessions",
        json={"agent": "claude", "cwd": cwd, "text": "干活", "employee": employee},
    )


class TestEmployeeSession:
    def test_岗位没配目录时落到frago家目录(self, client, posts, launches, fake_home):
        """人什么都没填也该起得来：这一栏的默认值是 frago 家目录，不是一句必填提示。"""
        posts(EmployeePostRecord(member_post_id=POST_ID, title="Stock"))

        res = _start(client, cwd="")

        assert res.status_code == 201
        assert launches == [str(fake_home / ".frago")]
        assert res.json()["cwd"] == str(fake_home / ".frago")

    def test_回退的目录先建出来再用(self, client, posts, launches, fake_home):
        """不建的话，起会话那一步拿着一个不存在的目录去挂 TUI，失败的样子是"会话没起来"，
        与这一栏的关系谁都看不出来。"""
        posts(EmployeePostRecord(member_post_id=POST_ID, title="Stock"))
        assert not (fake_home / ".frago").exists()

        _start(client, cwd="")

        assert (fake_home / ".frago").is_dir()

    def test_岗位配了目录就用岗位那一栏(self, client, posts, launches, fake_home):
        stock = fake_home / "srv" / "stock"
        stock.mkdir(parents=True, exist_ok=True)
        posts(EmployeePostRecord(member_post_id=POST_ID, title="Stock", cwd=str(stock)))

        _start(client, cwd="")

        assert launches == [str(stock)]

    def test_人写的路径盖过岗位那一栏(self, client, posts, launches, fake_home):
        stock = fake_home / "srv" / "stock"
        stock.mkdir(parents=True, exist_ok=True)
        other = fake_home / "srv" / "other"
        other.mkdir(parents=True, exist_ok=True)
        posts(EmployeePostRecord(member_post_id=POST_ID, title="Stock", cwd=str(stock)))

        _start(client, cwd=str(other))

        assert launches == [str(other)]

    def test_人写的波浪号展开成绝对路径(self, client, posts, launches, fake_home):
        """``~`` 是给人写的，起会话那一步认的是绝对路径。不展开它就去找一个字面叫
        ``~`` 的目录。"""
        posts(EmployeePostRecord(member_post_id=POST_ID, title="Stock"))

        _start(client, cwd="~/.frago/data")

        assert launches == [str(fake_home / ".frago" / "data")]

    def test_岗位配的路径带波浪号也展开(self, client, posts, launches, fake_home):
        (fake_home / "work").mkdir(parents=True, exist_ok=True)
        posts(EmployeePostRecord(member_post_id=POST_ID, title="Stock", cwd="~/work"))

        _start(client, cwd="")

        assert launches == [str(fake_home / "work")]

    def test_只有空白的人手填写当没写(self, client, posts, launches, fake_home):
        posts(EmployeePostRecord(member_post_id=POST_ID, title="Stock"))

        _start(client, cwd="   ")

        assert launches == [str(fake_home / ".frago")]

    def test_位于frago家目录下的子目录尚不存在时自动建出来(
        self, client, posts, launches, fake_home
    ):
        """员工领地目录是随用随建的：人点卡片起会话时它多半还没建过，而 ``tmux`` 碰到
        不存在的目录会静默退回 ``$HOME``，认领型内核据此记错工作区，最终只报一句
        「会话没起来」。"""
        posts(EmployeePostRecord(member_post_id=POST_ID, title="Stock"))
        target = fake_home / ".frago" / "data" / "personal"
        assert not target.exists()

        res = _start(client, cwd="~/.frago/data/personal")

        assert res.status_code == 201
        assert target.is_dir()
        assert launches == [str(target)]

    def test_外部起始目录不存在时当场回400不让tmux静默退回主目录(
        self, client, posts, launches, fake_home
    ):
        """家目录外的目录不替人做主：把「目录写错了」留在它该出现的地方，而不是让它
        变形为一次认领超时。"""
        posts(EmployeePostRecord(member_post_id=POST_ID, title="Stock"))
        missing = fake_home / "no-such-dir"
        assert not missing.exists()

        res = _start(client, cwd=str(missing))

        assert res.status_code == 400
        assert "起始目录不存在" in res.json()["detail"]
        assert launches == []

    def test_员工配了默认技能与舞台技能时自动嵌入且不再触发旧版三角色舞台劫持(
        self, client, posts, monkeypatch, fake_home
    ):
        """员工编制自带的 `skills` 在起会话时自动并入，且不再自动劫持调用旧版 `orchestrate_stage_session`。"""
        from frago.server.services import stage_orchestrator
        from frago.skills.skill_prompt import EmbeddedSkill

        posts(
            EmployeePostRecord(
                member_post_id="demo-director",
                title="视频导演",
                agent_kernel="agy",
                skills=[
                    "how-frago-agent-runs-an-agent-os",
                    "frago-agent-os-twitter-demo",
                ],
            )
        )

        loaded_names: list[str] = []

        def fake_load_skills(names):
            loaded_names.extend(names)
            return [
                EmbeddedSkill(name=n, path=fake_home / f"{n}.md", body=f"# Skill {n}")
                for n in names
            ]

        monkeypatch.setattr("frago.server.routes.workbench.load_skills", fake_load_skills)

        orchestrated_calls: list[tuple[str, str, str]] = []

        def fake_orchestrate(session_id: str, prompt: str, user_text: str) -> str:
            orchestrated_calls.append((session_id, prompt, user_text))
            return f"{prompt}\n[STAGE_ORCHESTRATED]"

        monkeypatch.setattr(
            stage_orchestrator, "orchestrate_stage_session", fake_orchestrate
        )

        captured_prompts: list[str] = []

        def fake_start(agent_type, cwd, prompt, *, session_id):
            captured_prompts.append(prompt)
            return workbench_new_session.PendingLaunch(
                handle="webui-stage-handle",
                agent_type=agent_type,
                display_name="Antigravity",
                cwd=cwd,
                session_id=None,
            )

        monkeypatch.setattr(workbench_new_session, "start_with_id", fake_start)

        res = client.post(
            "/api/workbench/sessions",
            json={
                "agent": "agy",
                "cwd": "",
                "text": "录制新功能演示视频",
                "employee": "demo-director",
            },
        )
        assert res.status_code == 201
        assert loaded_names == [
            "how-frago-agent-runs-an-agent-os",
            "frago-agent-os-twitter-demo",
        ]
        assert orchestrated_calls == []
        assert len(captured_prompts) == 1
        assert "[STAGE_ORCHESTRATED]" not in captured_prompts[0]
        assert "# Skill how-frago-agent-runs-an-agent-os" in captured_prompts[0]

    def test_认领型内核在异步认到真编号后自动写回员工活跃会话清单(
        self, tmp_path, monkeypatch
    ):
        """agy / codex / opencode 起会话那一刻 `session_id` 为 None，待 `_adopt_claimed` 认到真编号后自动写回员工编制。"""
        from frago.employee import EmployeeOntologyService, get_post

        monkeypatch.setenv("FRAGO_HOME", str(tmp_path))
        monkeypatch.setenv("FRAGO_EMPLOYEES_DIR", str(tmp_path / "employees"))

        svc = EmployeeOntologyService()
        svc.hire("demo-director", title="视频导演", agent_kernel="agy")

        handle = "webui-async-claim-001"
        launch = workbench_new_session.PendingLaunch(
            handle=handle,
            agent_type="agy",
            display_name="Antigravity",
            cwd=str(tmp_path),
            session_id=None,
        )
        with workbench_new_session._lock:
            workbench_new_session._launches[handle] = launch

        workbench_new_session.bind_employee(handle, "demo-director")
        monkeypatch.setattr(
            workbench_new_session,
            "_resolve_claimed",
            lambda _agent, _handle: "agy-claimed-session-777",
        )

        claimed = workbench_new_session._adopt_claimed(launch)
        assert claimed is True
        assert launch.session_id == "agy-claimed-session-777"

        record = get_post("demo-director")
        assert record is not None
        assert "agy-claimed-session-777" in record.active_session_ids

    def test_会话清单联表补齐员工名称与双色系颜色且分支子会话继承员工归属(
        self, client, monkeypatch
    ):
        """GET /api/workbench/sessions 将员工会话与分支子会话映射到对应 Employee 的名称与颜色配置。"""
        from frago.session.record_reader import SessionCard

        stock_post = EmployeePostRecord(
            member_post_id="stock",
            title="Stock 投研与策略专员",
            color="amber",
            active_session_ids=["sid-active-only"],
        )
        monkeypatch.setattr(
            "frago.server.routes.workbench.list_posts",
            lambda: [stock_post],
        )
        fake_cards = [
            SessionCard(
                session_id="sid-emp-root",
                family="claude-code",
                title="获取腾讯接口的所有标准板块",
                directory="/tmp/work",
                created_at=1000,
                last_active_at=2000,
                last_reply_at=2000,
                agent_paths=[],
                status="done",
                last_kind="agent.say",
                digest_done=None,
                digest_stuck=None,
                origin="human",
                parent_session_id=None,
                employee_id="stock",
            ),
            SessionCard(
                session_id="sid-emp-branch",
                family="claude-code",
                title="分支：验证板块指数",
                directory="/tmp/work",
                created_at=1500,
                last_active_at=2500,
                last_reply_at=2500,
                agent_paths=[],
                status="done",
                last_kind="agent.say",
                digest_done=None,
                digest_stuck=None,
                origin="human",
                parent_session_id="sid-emp-root",
                employee_id=None,
            ),
            SessionCard(
                session_id="sid-emp-worker",
                family="claude-code",
                title="worker 子任务",
                directory="/tmp/work",
                created_at=1600,
                last_active_at=2600,
                last_reply_at=2600,
                agent_paths=[],
                status="done",
                last_kind="agent.say",
                digest_done=None,
                digest_stuck=None,
                origin="worker",
                parent_session_id="sid-emp-root",
                employee_id=None,
            ),
            SessionCard(
                session_id="sid-active-only",
                family="agy",
                title="通过 active_session_ids 关联的会话",
                directory="/tmp/work",
                created_at=1700,
                last_active_at=2700,
                last_reply_at=2700,
                agent_paths=[],
                status="done",
                last_kind="agent.say",
                digest_done=None,
                digest_stuck=None,
                origin="human",
                parent_session_id=None,
                employee_id=None,
            ),
        ]
        monkeypatch.setattr(
            "frago.server.routes.workbench.record_reader.list_sessions",
            lambda: fake_cards,
        )

        res = client.get("/api/workbench/sessions")
        assert res.status_code == 200
        by_id = {row["session_id"]: row for row in res.json()}

        assert by_id["sid-emp-root"]["employee_id"] == "stock"
        assert by_id["sid-emp-root"]["employee_title"] == "Stock 投研与策略专员"
        assert by_id["sid-emp-root"]["employee_color"] == "amber"

        # 分支子会话（human + parent_session_id）继承父会话的员工身份
        assert by_id["sid-emp-branch"]["employee_id"] == "stock"
        assert by_id["sid-emp-branch"]["employee_title"] == "Stock 投研与策略专员"
        assert by_id["sid-emp-branch"]["employee_color"] == "amber"

        # worker 子会话不继承顶层员工色带身份
        assert by_id["sid-emp-worker"]["employee_id"] is None
        assert by_id["sid-emp-worker"]["employee_title"] is None
        assert by_id["sid-emp-worker"]["employee_color"] is None

        # active_session_ids 命中同样能补齐员工名称与颜色
        assert by_id["sid-active-only"]["employee_id"] == "stock"
        assert by_id["sid-active-only"]["employee_title"] == "Stock 投研与策略专员"
        assert by_id["sid-active-only"]["employee_color"] == "amber"

    def test_从员工会话起分支时携带背景信息与直接创建员工会话完全幂等(
        self, client, monkeypatch, fake_home
    ):
        """从 Employee 会话（或 Employee 分支会话）起分支时，注入的 <frago-employee> 语境块、岗位默认技能、舞台编排及 active_session_ids 写回，与直接创建 Employee 会话 100% 幂等。"""
        from frago.server.services import workbench_branch
        from frago.skills.skill_prompt import EmbeddedSkill

        emp_record = EmployeePostRecord(
            member_post_id="stock",
            title="Stock 投研与策略专员",
            agent_kernel="claude",
            cwd=str(fake_home),
            skills=["stock-quant-skill"],
            active_session_ids=["sid-emp-parent"],
        )
        saved_records: list[EmployeePostRecord] = []

        monkeypatch.setattr(
            "frago.server.routes.workbench.get_post",
            lambda pid: emp_record if pid == "stock" else None,
        )
        monkeypatch.setattr(
            "frago.server.routes.workbench.save_post",
            lambda r: saved_records.append(r),
        )
        monkeypatch.setattr(
            "frago.server.routes.workbench.resolve_session_employee_id",
            lambda sid: "stock" if sid in ("sid-emp-parent", "sid-emp-branch-1") else None,
        )
        monkeypatch.setattr(
            "frago.server.routes.workbench.load_skills",
            lambda names: [
                EmbeddedSkill(name=n, path=fake_home / f"{n}.md", body=f"# Skill {n}")
                for n in names
            ],
        )
        monkeypatch.setattr(
            workbench_branch,
            "compose",
            lambda sid, anchor, note: workbench_branch.Branch(
                parent_session_id=sid,
                agent_type="claude",
                cwd=str(fake_home),
                anchor=anchor,
                note=note,
                text=workbench_branch.render(sid, anchor.text, note),
            ),
        )
        monkeypatch.setattr(
            workbench_branch,
            "record",
            lambda _branch, _child_sid: workbench_branch.Recorded(
                relation=True, mark_saved=True, mark_id="mk-1"
            ),
        )

        captured_prompts: dict[str, str] = {}

        def fake_start(agent_type, cwd, prompt, *, session_id):
            captured_prompts[session_id] = prompt
            return workbench_new_session.PendingLaunch(
                handle=session_id,
                agent_type=agent_type,
                display_name="Claude Code",
                cwd=cwd,
                session_id=session_id,
            )

        monkeypatch.setattr(workbench_new_session, "start_with_id", fake_start)

        # 1. 直接创建 Employee 会话
        direct_res = client.post(
            "/api/workbench/sessions",
            json={
                "agent": "claude",
                "cwd": str(fake_home),
                "text": "验证板块动量因子",
                "employee": "stock",
            },
        )
        assert direct_res.status_code == 201
        direct_sid = direct_res.json()["session_id"]
        direct_prompt = captured_prompts[direct_sid]

        # 2. 从 Employee 会话起分支（不显式传 employee 字段）
        branch_res = client.post(
            "/api/workbench/sessions/sid-emp-parent/branch",
            json={
                "record_id": "rec-1",
                "text": "DMA 信号呈多头排列",
                "occurrence": 0,
                "note": "验证板块动量因子",
            },
        )
        assert branch_res.status_code == 201
        branch_sid = branch_res.json()["session_id"]
        branch_prompt = captured_prompts[branch_sid]

        # 幂等断言：直接创建与分支创建的会话注入的员工背景信息头（含默认技能块 + <frago-employee> 块）字节级完全一致
        assert "<frago-employee id='stock'>…</frago-employee>" in direct_prompt
        assert "<frago-employee id='stock'>…</frago-employee>" in branch_prompt
        assert "# Skill stock-quant-skill" in direct_prompt
        assert "# Skill stock-quant-skill" in branch_prompt
        direct_header = direct_prompt.split("\n\n验证板块动量因子")[0]
        branch_header = branch_prompt.split("\n\n这是从另一场会话分出来的旁支问题")[0]
        assert direct_header == branch_header

        # 分支产出的新会话编号同样记入员工编制的 active_session_ids
        assert branch_sid in emp_record.active_session_ids

    def test_从会话起分支时通过at显式指定新员工则使用新员工会话配置(
        self, client, monkeypatch, fake_home
    ):
        """起分支时若不指定 employee 则默认继承父会话；若通过 `@` 显式指定 employee，则使用新指定的 Employee 会话（注入新员工语境、技能、内核并绑定新员工 active_session_ids）。"""
        from frago.server.services import workbench_branch
        from frago.skills.skill_prompt import EmbeddedSkill

        stock_record = EmployeePostRecord(
            member_post_id="stock",
            title="Stock 投研与策略专员",
            agent_kernel="claude",
            cwd=str(fake_home),
            skills=["stock-quant-skill"],
            active_session_ids=["sid-emp-parent"],
        )
        dev_record = EmployeePostRecord(
            member_post_id="frago-developer",
            title="frago Developer",
            # 岗位专配固定：这条用例验的是「显式 @ 一个员工，就用那个员工自己的会话配置」。
            # 缺省（跟随档）会让内核随设置页的默认主 Agent 走，那样就验不到这一栏了。
            agent_kernel="codex",
            kernel_mode="pinned",
            cwd=str(fake_home),
            skills=["frago-local-deploy"],
            active_session_ids=[],
        )

        class _MultiEmpService:
            def build_business_context_block(self, post_id: str, **_kw) -> str:
                return f"<frago-employee id='{post_id}'>…</frago-employee>"

        monkeypatch.setattr(
            "frago.server.routes.workbench.EmployeeOntologyService", _MultiEmpService
        )
        monkeypatch.setattr(
            "frago.server.routes.workbench.get_post",
            lambda pid: {
                "stock": stock_record,
                "frago-developer": dev_record,
            }.get(pid),
        )
        monkeypatch.setattr("frago.server.routes.workbench.save_post", lambda _r: None)
        monkeypatch.setattr(
            "frago.server.routes.workbench.resolve_session_employee_id",
            lambda sid: "stock" if sid == "sid-emp-parent" else None,
        )
        monkeypatch.setattr(
            "frago.server.routes.workbench.load_skills",
            lambda names: [
                EmbeddedSkill(name=n, path=fake_home / f"{n}.md", body=f"# Skill {n}")
                for n in names
            ],
        )
        monkeypatch.setattr(
            workbench_branch,
            "compose",
            lambda sid, anchor, note: workbench_branch.Branch(
                parent_session_id=sid,
                agent_type="claude",
                cwd=str(fake_home),
                anchor=anchor,
                note=note,
                text=workbench_branch.render(sid, anchor.text, note),
            ),
        )
        monkeypatch.setattr(
            workbench_branch,
            "record",
            lambda _branch, _child_sid: workbench_branch.Recorded(
                relation=True, mark_saved=True, mark_id="mk-2"
            ),
        )

        captured_launches: dict[str, tuple[str, str]] = {}

        def fake_start(agent_type, cwd, prompt, *, session_id):
            captured_launches[session_id] = (agent_type, prompt)
            return workbench_new_session.PendingLaunch(
                handle=session_id,
                agent_type=agent_type,
                display_name=agent_type,
                cwd=cwd,
                session_id=session_id,
            )

        monkeypatch.setattr(workbench_new_session, "start_with_id", fake_start)

        # 显式带 employee="frago-developer" 且 note 为空（仅靠 @frago-developer 起分支）
        res = client.post(
            "/api/workbench/sessions/sid-emp-parent/branch",
            json={
                "record_id": "rec-1",
                "text": "前端构建与装机",
                "occurrence": 0,
                "note": "",
                "employee": "frago-developer",
            },
        )
        assert res.status_code == 201
        child_sid = res.json()["session_id"]
        agent_type, prompt = captured_launches[child_sid]

        assert agent_type == "codex"
        assert "<frago-employee id='frago-developer'>…</frago-employee>" in prompt
        assert "<frago-employee id='stock'>" not in prompt
        assert "# Skill frago-local-deploy" in prompt
        assert child_sid in dev_record.active_session_ids
        assert child_sid not in stock_record.active_session_ids



class TestPlainSession:
    def test_普通会话没填目录仍然回400(self, client, launches):
        """没有员工可以退：退到哪儿都是凭空替人做了主。"""
        res = client.post(
            "/api/workbench/sessions", json={"agent": "claude", "cwd": "", "text": "干活"}
        )

        assert res.status_code == 400
        assert res.json()["detail"] == "起始目录不能是空的"
        assert launches == []

    def test_普通会话填了就照填的走(self, client, launches, fake_home):
        (fake_home / "repo").mkdir(parents=True, exist_ok=True)
        res = client.post(
            "/api/workbench/sessions",
            json={"agent": "claude", "cwd": "~/repo", "text": "干活"},
        )

        assert res.status_code == 201
        assert res.json()["cwd"].endswith("/repo")
        assert not res.json()["cwd"].startswith("~")
