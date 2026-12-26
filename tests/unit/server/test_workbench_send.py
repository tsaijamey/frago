"""发送这条通道：四家的会话都发得出去，且各回各家。

这份用例盯的是一件事——**发给谁**。从前这条路背后写死了一个 claude，codex 与
opencode 的会话编号发过去不报错，claude 拿它当没见过的 ``--session-id`` 当场开一场
空白会话，原来那场一个字没动。所以这里的核心断言不是"返回 200"，而是"这一轮交给
哪个 driver、在哪个目录起"。

第四家 CoreAgent 走的是另一条投喂路：它没有挂在 tmux 里的交互界面，一轮就是一个进程，
靠把那一场的记录读回来接上前文。所以它的断言是"这句话交给了内核那条路、带着记录里那个
目录，且一个字都没落到会话池上"。

不碰真 tmux、不起真进程：会话池与内核那条路都换成替身，只记下每轮收到了什么。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from frago.server.services import session_send
from frago.session import agy_store, codex_store, opencode_store
from frago.session import transcript_completion as tc

CC_SID = "00a02979-7eb4-5c70-94ae-867c8281e3f6"
CODEX_SID = "01a01a98-82e9-7013-b24e-e5e91b03995a"
OC_SID = "ses_058288655ffeYMxYC1AZKCcv56"
AGY_SID = "f965e2f9-b392-45cd-af06-d2d389d79e82"
CORE_SID = "core_0e85b8c598db4a7ebc35903990c61c35"


class StubRunner:
    """UiSessionRunner 替身：只记账，不起 tmux。"""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def send(self, session_id, text, *, agent_type=None, cwd=None, timeout_s=180.0):
        from frago.server.services.ui_session_runner import SessionActivation

        self.calls.append({"sid": session_id, "text": text, "agent_type": agent_type, "cwd": cwd})
        return SessionActivation(session_id=session_id, status="activating", text="收到")


@pytest.fixture
def runner(monkeypatch):
    stub = StubRunner()
    monkeypatch.setattr("frago.server.services.ui_session_runner.get_runner", lambda: stub)
    return stub


@pytest.fixture
def three_families(monkeypatch, tmp_path):
    """把三家的档案换成可控的替身，家族判定仍走真实的 ``detect_family``。"""
    # codex：只有 CODEX_SID 那一场在 rollout 目录里，家族判定据此把它与 claude 分开。
    from frago.server.services import workbench_queue

    monkeypatch.setattr(workbench_queue, "queue_dir", lambda sid: tmp_path / "queues" / sid)
    sessions_root = tmp_path / "codex-sessions"
    sessions_root.mkdir()
    rollout = tmp_path / f"rollout-2026-{CODEX_SID}.jsonl"
    rollout.write_text(
        json.dumps(
            {
                "type": "event_msg",
                "payload": {"type": "task_complete", "last_agent_message": "ok"},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(codex_store, "sessions_root", lambda: sessions_root)
    monkeypatch.setattr(
        codex_store, "find_rollout", lambda sid: rollout if sid == CODEX_SID else None
    )
    monkeypatch.setattr(
        codex_store,
        "session_meta",
        lambda sid: codex_store.RolloutMeta(
            session_id=sid,
            path=rollout,
            cwd="/repos/codex-repo",
            started_at=None,
            mtime=0.0,
        )
        if sid == CODEX_SID
        else None,
    )
    # opencode：库里有这一场，跑在这个目录。
    monkeypatch.setattr(opencode_store, "session_exists", lambda sid: sid == OC_SID)
    monkeypatch.setattr(
        opencode_store,
        "session_directory",
        lambda sid: "/repos/opencode-repo" if sid == OC_SID else None,
    )
    # agy：转录在 brain 目录下（家族判定据此认它），目录记在摘要库里。
    #
    # `has_conversation` 第一道判据先看 agy 的应用数据目录在不在（`get_app_data_dir()`，
    # 缺省是 `~/.gemini/antigravity-cli`），整个目录不在就一律回 False。不打这一格，
    # 这一组断言靠的是跑测试的机器上真装了 agy —— 换一台没装的机器、或者家目录被指到
    # 临时目录时，`resolve_target` 会把这个裸 UUID 判成 coreagent，断言当场失败。
    # `FRAGO_AGY_APP_DIR` 是它自己的覆写口（见 `agy_store.get_app_data_dir`）。
    agy_app = tmp_path / "agy-app"
    agy_app.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(agy_app))
    brain = tmp_path / "agy-brain"
    (brain / AGY_SID).mkdir(parents=True)
    (brain / AGY_SID / "transcript.jsonl").write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(agy_store, "brain_root", lambda: brain)
    monkeypatch.setattr(agy_store, "transcript_path", lambda sid: brain / sid / "transcript.jsonl")
    monkeypatch.setattr(agy_store, "conversation_exists", lambda sid: sid == AGY_SID)
    monkeypatch.setattr(
        agy_store,
        "session_directory",
        lambda sid: "/repos/agy-repo" if sid == AGY_SID else None,
    )
    # claude：CC_SID 的 jsonl 在，首条记录里记着 cwd。
    transcript = tmp_path / f"{CC_SID}.jsonl"
    transcript.write_text('{"cwd": "/repos/claude-repo"}\n', encoding="utf-8")
    monkeypatch.setattr(
        tc, "locate_transcript", lambda sid, **_: transcript if sid == CC_SID else None
    )
    return tmp_path


@pytest.fixture
def coreagent_record(monkeypatch, tmp_path):
    """CoreAgent 那一场的记录：形状与 claude 的一样，只是躺在它自己的根目录下。

    第一行是启动时贴的名牌（不带 ``cwd``），目录得从后面那些行里读——这正是实际记录的
    样子，读法要跳过它。
    """
    from frago.session import coreagent_store

    path = tmp_path / f"{CORE_SID}.jsonl"
    rows = [
        {"type": "ai-title", "aiTitle": "定时任务：事务分类", "sessionId": CORE_SID},
        {
            "type": "user",
            "cwd": "/repos/core-repo",
            "message": {"role": "user", "content": [{"type": "text", "text": "给事务分类"}]},
        },
        {
            "type": "assistant",
            "cwd": "/repos/core-repo",
            "message": {
                "role": "assistant",
                "stop_reason": "end_turn",
                "content": [{"type": "text", "text": "已整理好分类"}],
            },
        },
    ]
    path.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8"
    )
    monkeypatch.setattr(
        coreagent_store, "find_session_file", lambda sid: path if sid == CORE_SID else None
    )
    return path


class StubCoreAgent:
    """coreagent_runner 替身：只记账，不起进程。"""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def send(self, session_id, prompt, *, cwd, title=None, wait_s=180.0):
        from frago.server.services.ui_session_runner import SessionActivation

        self.calls.append({"sid": session_id, "text": prompt, "cwd": cwd})
        return SessionActivation(session_id=session_id, status="activating", text="接着办")


@pytest.fixture
def core_runner(monkeypatch):
    from frago.server.services import coreagent_runner

    stub = StubCoreAgent()
    monkeypatch.setattr(coreagent_runner, "send", stub.send)
    return stub


@pytest.fixture
def client():
    from frago.server.app import create_app

    return TestClient(create_app(), base_url="http://127.0.0.1:8093", client=("127.0.0.1", 50000))


class TestResolveTarget:
    """判家族与查目录：一处判完，谁都不再猜第二遍。"""

    def test_claude_session_keeps_the_cwd_from_its_transcript(self, three_families):
        target = session_send.resolve_target(CC_SID)
        assert (target.family, target.agent_type) == ("claude-code", "claude")
        assert target.cwd == "/repos/claude-repo"
        assert target.is_new is False

    def test_codex_session_goes_to_the_codex_driver(self, three_families):
        target = session_send.resolve_target(CODEX_SID)
        assert (target.family, target.agent_type) == ("codex", "codex")
        assert target.cwd == "/repos/codex-repo"

    def test_opencode_session_goes_to_the_opencode_driver(self, three_families):
        target = session_send.resolve_target(OC_SID)
        assert (target.family, target.agent_type) == ("opencode", "opencode")
        assert target.cwd == "/repos/opencode-repo"

    def test_agy_session_goes_to_the_agy_driver(self, three_families):
        """agy 会话接下一句：交给 agy 的 driver、在它原来那个目录里续。"""
        target = session_send.resolve_target(AGY_SID)
        assert (target.family, target.agent_type) == ("agy", "agy")
        assert target.cwd == "/repos/agy-repo"

    def test_deleted_agy_session_is_refused(self, three_families, monkeypatch):
        monkeypatch.setattr(agy_store, "conversation_exists", lambda _sid: False)
        with pytest.raises(session_send.SessionGone):
            session_send.resolve_target(AGY_SID)

    def test_agy_directory_unknown_falls_back_to_binding_or_hint_or_home(
        self, three_families, monkeypatch, tmp_path
    ):
        """agy 摘要库 workspace_uris 被清空时，依次回退认领账本 → cwd_hint → Path.home()。"""
        monkeypatch.setattr(agy_store, "list_conversations", lambda limit=None: [])
        bindings_file = tmp_path / "agy-sessions.json"
        bindings_file.write_text(
            json.dumps(
                {
                    "webui-1": {
                        "frago_session_id": "webui-1",
                        "agy_conversation_id": AGY_SID,
                        "directory": "/repos/agy-bound",
                    }
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr(agy_store, "BINDINGS_PATH", bindings_file)
        monkeypatch.setattr(agy_store, "session_directory", agy_store.session_directory)
        # 需用未被 fixture 替换的原函数验证认领账本回退
        assert agy_store.bound_directory(AGY_SID) == "/repos/agy-bound"

        monkeypatch.setattr(agy_store, "session_directory", lambda _sid: None)
        target_hint = session_send.resolve_target(AGY_SID, cwd_hint="/repos/hint-dir")
        assert target_hint.cwd == "/repos/hint-dir"
        assert target_hint.is_new is False

        target_home = session_send.resolve_target(AGY_SID)
        assert target_home.cwd == str(Path.home())
        assert target_home.is_new is False

    def test_brand_new_uuid_falls_back_to_coreagent_and_takes_the_directory_hint(self, three_families):
        """档案里还没有记录的裸 UUID：交给保底内置的 CoreAgent 新建，目录由调用方给。"""
        fresh = "11111111-2222-4333-8444-555555555555"
        target = session_send.resolve_target(fresh, cwd_hint="/repos/new-one")
        assert (target.family, target.agent_type) == ("coreagent", "coreagent")
        assert target.is_new is True
        assert target.cwd == "/repos/new-one"

    def test_a_page_supplied_directory_never_overrides_the_recorded_one(self, three_families):
        """同一场会话换个目录续接，等于把 agent 挪进另一个仓库。档案里的目录说了算。"""
        target = session_send.resolve_target(CODEX_SID, cwd_hint="/somewhere/else")
        assert target.cwd == "/repos/codex-repo"

    def test_deleted_codex_session_is_refused_not_silently_restarted(
        self, three_families, monkeypatch
    ):
        """记录没了就明说续不上。驱动层遇到续不上的目标会自愈成裸起一场新的——
        那正是页面上最不该发生的事：人以为在跟原来那场说话。"""
        monkeypatch.setattr(codex_store, "session_meta", lambda _sid: None)
        with pytest.raises(session_send.SessionGone):
            session_send.resolve_target(CODEX_SID)

    def test_deleted_opencode_session_is_refused(self, three_families, monkeypatch):
        monkeypatch.setattr(opencode_store, "session_exists", lambda _sid: False)
        with pytest.raises(session_send.SessionGone):
            session_send.resolve_target(OC_SID)

    def test_unknown_directory_falls_back_across_all_five_families(
        self, three_families, coreagent_record, monkeypatch, tmp_path
    ):
        """五家读不到原记录目录时，全部按链兜底回退（认领账本 → cwd_hint → Path.home()），不再抛错拦截。"""
        # 1. opencode
        monkeypatch.setattr(opencode_store, "session_directory", lambda _sid: None)
        assert session_send.resolve_target(OC_SID, cwd_hint="/repos/oc-hint").cwd == "/repos/oc-hint"
        assert session_send.resolve_target(OC_SID).cwd == str(Path.home())

        # 2. codex（先回退 bound_directory，再回退 cwd_hint / Path.home()）
        rollout = tmp_path / f"rollout-2026-{CODEX_SID}.jsonl"
        monkeypatch.setattr(
            codex_store,
            "session_meta",
            lambda sid: codex_store.RolloutMeta(
                session_id=sid, path=rollout, cwd="", started_at=None, mtime=0.0
            ),
        )
        monkeypatch.setattr(codex_store, "bound_directory", lambda _sid: "/repos/codex-bound")
        assert session_send.resolve_target(CODEX_SID).cwd == "/repos/codex-bound"
        monkeypatch.setattr(codex_store, "bound_directory", lambda _sid: None)
        assert session_send.resolve_target(CODEX_SID, cwd_hint="/repos/codex-hint").cwd == "/repos/codex-hint"
        assert session_send.resolve_target(CODEX_SID).cwd == str(Path.home())

        # 3. claude-code（转录文件存在但无 cwd 字段时按链兜底回退 cwd_hint → Path.home()）
        no_cwd_transcript = tmp_path / f"{CC_SID}.jsonl"
        no_cwd_transcript.write_text('{"type": "user"}\n', encoding="utf-8")
        monkeypatch.setattr(
            tc, "locate_transcript", lambda sid, **_: no_cwd_transcript if sid == CC_SID else None
        )
        assert session_send.resolve_target(CC_SID, cwd_hint="/repos/cc-hint").cwd == "/repos/cc-hint"
        assert session_send.resolve_target(CC_SID).cwd == str(Path.home())

        # 4. coreagent（会话文件存在但无 cwd 字段）
        coreagent_record.write_text(
            json.dumps({"type": "ai-title", "aiTitle": "无目录", "sessionId": CORE_SID}) + "\n",
            encoding="utf-8",
        )
        core_target = session_send.resolve_target(CORE_SID, cwd_hint="/repos/core-hint")
        assert core_target.is_new is False
        assert core_target.cwd == "/repos/core-hint"
        assert session_send.resolve_target(CORE_SID).cwd == str(Path.home())

    def test_挂在tmux里的每一家都有驱动(self):
        """少一家就等于那一家的会话在页面上发不出去。

        CoreAgent 不在这张表里：这张表说的是"哪一家 CLI 挂在 tmux 里等着被 send-keys"，
        而它没有可以挂着的交互界面，续接走的是另一条路（起一个新进程、把记录读回来）。
        """
        assert set(session_send.AGENT_TYPE_BY_FAMILY) == {
            "claude-code",
            "opencode",
            "codex",
            "agy",
        }

    def test_coreagent会话落回它当初跑的那个目录(self, coreagent_record):
        """它没有 driver，但同样要有目录——猜一个等于把它挪到另一个仓库里接着干。"""
        target = session_send.resolve_target(CORE_SID)
        assert (target.family, target.agent_type) == ("coreagent", "coreagent")
        assert target.cwd == "/repos/core-repo"
        assert target.is_new is False

    def test_记录不在的coreagent或短编号兜底新建coreagent会话(self, coreagent_record, monkeypatch):
        """盘上还没有记录的 core_ 或短编号（如 session=1）交由 CoreAgent 新建接管。"""
        from frago.session import coreagent_store

        monkeypatch.setattr(coreagent_store, "find_session_file", lambda _sid: None)
        target = session_send.resolve_target(CORE_SID, cwd_hint="/repos/core-new")
        assert (target.family, target.agent_type) == ("coreagent", "coreagent")
        assert target.is_new is True
        assert target.cwd == "/repos/core-new"

        short = session_send.resolve_target("1", cwd_hint="/repos/short")
        assert (short.family, short.agent_type) == ("coreagent", "coreagent")
        assert short.is_new is True
        assert short.cwd == "/repos/short"


class TestSendRoute:
    def _send(self, client, sid, **body):
        return client.post(f"/api/workbench/sessions/{sid}/send", json={"text": "接着干", **body})

    def test_claude_session_is_driven_by_claude(self, client, runner, three_families):
        assert self._send(client, CC_SID).status_code == 200
        assert runner.calls[0]["agent_type"] == "claude"
        assert runner.calls[0]["cwd"] == "/repos/claude-repo"

    def test_codex_session_is_driven_by_codex(self, client, runner, three_families):
        assert self._send(client, CODEX_SID).status_code == 200
        assert runner.calls[0]["agent_type"] == "codex"
        assert runner.calls[0]["cwd"] == "/repos/codex-repo"

    def test_opencode_session_is_driven_by_opencode(self, client, runner, three_families):
        assert self._send(client, OC_SID).status_code == 200
        assert runner.calls[0]["agent_type"] == "opencode"
        assert runner.calls[0]["cwd"] == "/repos/opencode-repo"

    def test_coreagent会话交给内核不经过tmux(
        self, client, runner, core_runner, three_families, coreagent_record
    ):
        """这一家没有挂在 tmux 里的 TUI：这句话该交给内核那条路，一个字都不该落到会话池上。"""
        assert self._send(client, CORE_SID).status_code == 200
        assert core_runner.calls[0]["cwd"] == "/repos/core-repo"
        assert core_runner.calls[0]["text"] == "接着干"
        assert runner.calls == [], "CoreAgent 的话 NEVER 落到 tmux 会话池上"

    def test_那一场正忙时只排队不等_并把排队这个状态如实回给页面(
        self, client, runner, three_families, coreagent_record, tmp_path, monkeypatch
    ):
        """话要等当前这一步结束才被读到，页面上就得如实说排队中。

        Gate 4 统一由 SessionOntologyService.enqueue_or_dispatch_next_task 转入
        workbench_queue 持久化排队，不再直调 coreagent_runner.send_queued 走分叉通道。
        """
        from frago.server.services import coreagent_runner, workbench_queue

        monkeypatch.setattr(coreagent_runner, "busy", lambda sid: sid == CORE_SID)
        monkeypatch.setattr(workbench_queue, "is_session_busy", lambda sid: sid == CORE_SID)
        monkeypatch.setattr(workbench_queue, "queue_dir", lambda sid: tmp_path / sid)

        def never(*_a, **_k):  # 忙时绝不走阻塞直发
            raise AssertionError("正忙时不该走等整轮那条路")

        monkeypatch.setattr(coreagent_runner, "send", never)

        res = self._send(client, CORE_SID)

        assert res.status_code == 200
        body = res.json()
        assert body["status"] == "queued", "页面据此把这句话标成排队中"
        assert body["queue_position"] == 1
        assert body["block_reason"] == "running"
        assert body["queue_suspended"] is False
        assert len(body["items"]) == 1
        assert body["items"][0]["text"] == "接着干"
        assert runner.calls == [], "CoreAgent 的话 NEVER 落到 tmux 会话池上"

    def test_闲着的时候照旧等它这一轮跑完(
        self, client, runner, core_runner, three_families, coreagent_record, monkeypatch
    ):
        """没人占着的时候不等白不等：这一条回的是「在跑」，页面不必摆排队的字样。"""
        from frago.server.services import coreagent_runner

        monkeypatch.setattr(coreagent_runner, "busy", lambda sid: False)
        body = self._send(client, CORE_SID).json()
        assert body["status"] == "activating"

    def test_队列满了仍然当场拒绝_不管忙不忙(
        self, client, runner, three_families, coreagent_record, monkeypatch
    ):
        """排队那一路照样有下限：收不下就得当场说，NEVER 收下再在后台丢掉。"""
        from frago.server.services import workbench_queue

        monkeypatch.setattr(workbench_queue, "is_session_busy", lambda _sid: True)

        def full(*_a, **_k):
            raise workbench_queue.QueueError("这一场排了 32 条，收不下了")

        monkeypatch.setattr(workbench_queue, "enqueue", full)

        res = self._send(client, CORE_SID)

        assert res.status_code == 409
        assert "收不下" in res.json()["detail"]

    def test_那一场还在跑时回409而不是搅掉它的记录(
        self, client, runner, three_families, coreagent_record, monkeypatch
    ):
        """两个进程对着同一场写记录，会把两轮搅成一场，而页面上看不出异样。"""
        from frago.server.services import coreagent_runner

        def busy(*_a, **_k):
            raise coreagent_runner.CoreAgentBusy("这一场 CoreAgent 还在跑（已经 3 秒）")

        monkeypatch.setattr(coreagent_runner, "send", busy)
        res = self._send(client, CORE_SID)
        assert res.status_code == 409
        assert "还在跑" in res.json()["detail"]

    def test_内核起不来时把原因带到页面上(
        self, client, runner, three_families, coreagent_record, monkeypatch
    ):
        """这一轮在会话记录里一行都没留下，理由只能从这条响应带出去。"""
        from frago.server.services import coreagent_runner

        def unavailable(*_a, **_k):
            raise coreagent_runner.CoreAgentUnavailable("CoreAgent 还没配连接")

        monkeypatch.setattr(coreagent_runner, "send", unavailable)
        res = self._send(client, CORE_SID)
        assert res.status_code == 503
        assert "还没配连接" in res.json()["detail"]

    def test_activation_state_comes_back(self, client, runner, three_families):
        body = self._send(client, OC_SID).json()
        assert body["sid"] == OC_SID
        assert body["status"] == "activating"

    @pytest.fixture
    def skill_store(self, tmp_path, monkeypatch):
        """集中副本换到临时目录，里面放一个 git-push。"""
        from frago.skills import agent_skills

        root = tmp_path / "skill-store"
        pkg = root / "git-push"
        pkg.mkdir(parents=True)
        (pkg / "SKILL.md").write_text("---\nname: git-push\n---\n按功能分组提交", encoding="utf-8")
        (root / ".index.json").write_text(
            json.dumps(
                {
                    "skills": {
                        "git-push": {
                            "name": "git-push",
                            "description": "提交",
                            "dir_name": "git-push",
                            "source_dir": "/src/git-push",
                            "agents": ["claude-code"],
                            "signature": "s",
                            "synced_at": 0.0,
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr(agent_skills, "default_store_root", lambda: root)
        return root

    def test_挑中的skill正文嵌在那句话前面_codex收到的不以斜杠开头(
        self, client, runner, three_families, skill_store
    ):
        """codex 把 /名字 当自己的斜杠命令拦下，那句话进不了会话；嵌正文就没有这回事。"""
        res = self._send(client, CODEX_SID, skills=["git-push"])
        assert res.status_code == 200
        prompt = runner.calls[0]["text"]
        assert prompt.startswith('<must-use-skill name="git-push"')
        assert "按功能分组提交" in prompt
        assert prompt.endswith("接着干")

    def test_只挑skill不写字也发得出去(self, client, runner, three_families, skill_store):
        res = self._send(client, CODEX_SID, text="", skills=["git-push"])
        assert res.status_code == 200
        assert runner.calls[0]["text"].endswith("</must-use-skill>")

    def test_挑了不存在的skill回400而不是悄悄照发(
        self, client, runner, three_families, skill_store
    ):
        res = self._send(client, CC_SID, skills=["nope"])
        assert res.status_code == 400
        assert "nope" in res.json()["detail"]
        assert runner.calls == []

    def test_images_reach_the_prompt_as_paths(self, client, runner, three_families):
        """tmux 注入端粘不了剪贴板图像，图片以落盘路径进提示词。"""
        one_px = (
            "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAA"
            "C0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
        )
        response = client.post(
            f"/api/workbench/sessions/{OC_SID}/send",
            json={"text": "看这张", "images": [one_px]},
        )
        assert response.status_code == 200
        prompt = runner.calls[0]["text"]
        assert "看这张" in prompt
        path = prompt.strip().splitlines()[-1]
        assert Path(path).is_file()
        Path(path).unlink()

    def test_a_new_unrecorded_uuid_is_handed_to_coreagent_not_claude(
        self, client, runner, core_runner, three_families
    ):
        """查不到记录的裸 UUID 兜底走 CoreAgent，绝不强起可能未安装的 claude。"""
        fresh = "11111111-2222-4333-8444-555555555555"
        response = client.post(
            f"/api/workbench/sessions/{fresh}/send",
            json={"text": "开工", "cwd": "/repos/new-one"},
        )
        assert response.status_code == 200
        assert core_runner.calls[0]["sid"] == fresh
        assert core_runner.calls[0]["cwd"] == "/repos/new-one"
        assert runner.calls == []

    def test_nothing_to_say_is_refused(self, client, runner, three_families):
        response = client.post(f"/api/workbench/sessions/{OC_SID}/send", json={"text": "  "})
        assert response.status_code == 400
        assert runner.calls == []

    def test_short_or_custom_session_id_is_handed_to_coreagent(
        self, client, runner, core_runner, three_families
    ):
        """随手填的短编号（如 session=1）同样兜底交给内置 CoreAgent 新建，不再 404 拒单。"""
        response = self._send(client, "1")
        assert response.status_code == 200
        assert core_runner.calls[0]["sid"] == "1"
        assert runner.calls == []

    def test_blank_id_is_not_found(self, client, runner, three_families):
        response = self._send(client, "   ")
        assert response.status_code == 404
        assert runner.calls == []

    def test_a_session_whose_records_are_gone_is_a_conflict(
        self, client, runner, three_families, monkeypatch
    ):
        """409 而不是 500：这不是通道坏了，是那场会话已经不在了。"""
        monkeypatch.setattr(opencode_store, "session_exists", lambda _sid: False)
        response = self._send(client, OC_SID)
        assert response.status_code == 409
        assert runner.calls == []

    def test_drive_failure_says_so(self, client, runner, three_families, monkeypatch):
        def boom(*_a, **_k):
            raise RuntimeError("tmux 没起来")

        monkeypatch.setattr(runner, "send", boom)
        response = self._send(client, OC_SID)
        assert response.status_code == 500
        detail = response.json()["detail"]
        assert detail.startswith("没发出去：")
        assert "终端窗口" in detail
        assert "tmux" not in detail.lower()

    def test_codex_unlanded_tmux_send_error_surfaces_to_page(
        self, client, runner, three_families, monkeypatch
    ):
        """回归：codex 投喂确认未落地时抛出的 TmuxSendError 必须立即回传页面，不再假装已发送。"""
        from frago.agent_driver.tmux_session import TmuxSendError

        def unlanded(*_a, **_k):
            raise TmuxSendError(
                CODEX_SID,
                "codex 消息投喂未落地：已尝试 5 次回车，会话记录仍未增长（baseline=128），消息未送达",
                attempts=5,
            )

        monkeypatch.setattr(runner, "send", unlanded)
        response = self._send(client, CODEX_SID)
        assert response.status_code == 500
        detail = response.json()["detail"]
        assert "没发出去" in detail
        assert "未确认进入当前对话记录" in detail


class TestSendCacheInvalidation:
    """PM-RELEASE-20261221-ANSWERED-CARD-STATUS-1：发信/答复决策卡后主动失效三层短缓存。"""

    def test_send_decision_answer_invalidates_trailing_card_rows_and_employee_usage_caches(
        self, client, runner, three_families, monkeypatch
    ):
        """POST /send 成功后必须清理尾卡缓存、标旧会话列表缓存并失效归属员工看板缓存。"""
        import time

        from frago.server.routes import workbench as wb_route
        from frago.server.services import decision_send_guard, employee_usage

        cache_key = (None, 24.0, frozenset())
        invalidated_emps: list[str | None] = []
        monkeypatch.setattr(
            decision_send_guard,
            "validate_and_claim_decision_answer",
            lambda *_a, **_k: None,
        )
        monkeypatch.setattr(wb_route, "resolve_session_employee_id", lambda sid: "frago-pm" if sid == OC_SID else None)
        monkeypatch.setattr(
            employee_usage,
            "invalidate_employee_usage_cache",
            lambda emp_id=None: invalidated_emps.append(emp_id),
        )

        with wb_route._ROUTE_CACHE_LOCK:
            wb_route._TRAILING_CARD_CACHE[OC_SID] = (1_700_000_000_000, True)
            wb_route._SESSION_ROWS_CACHE[cache_key] = (
                time.monotonic(),
                [{"session_id": OC_SID, "need_decision": True}],
                1,
            )

        try:
            res = client.post(
                f"/api/workbench/sessions/{OC_SID}/send",
                json={"text": "【answer】A · 确认按 A 方案推进"},
            )
            assert res.status_code == 200
            with wb_route._ROUTE_CACHE_LOCK:
                assert OC_SID not in wb_route._TRAILING_CARD_CACHE
                entry = wb_route._SESSION_ROWS_CACHE.get(cache_key)
                assert entry is not None and entry[0] == 0.0
            assert invalidated_emps == ["frago-pm"]
        finally:
            with wb_route._ROUTE_CACHE_LOCK:
                wb_route._TRAILING_CARD_CACHE.pop(OC_SID, None)
                wb_route._SESSION_ROWS_CACHE.pop(cache_key, None)

    def test_interrupt_send_invalidates_three_layer_caches(
        self, client, three_families, monkeypatch
    ):
        """POST /interrupt-send 成功后同样必须失效三层短缓存。"""
        import time

        from frago.server.routes import workbench as wb_route
        from frago.server.services import decision_send_guard, employee_usage, workbench_queue
        from frago.session import service as session_service_mod

        class _FakeOntoSvc:
            def interrupt_and_restart_send(self, **kwargs):
                return {
                    "session_id": kwargs["session_id"],
                    "mode": "interrupted_and_dispatched",
                    "interrupted": True,
                    "abort_epoch": 2,
                    "preserved_queue_count": 0,
                    "queue_suspended": False,
                    "block_reason": None,
                }

        cache_key = (None, 24.0, frozenset())
        invalidated_emps: list[str | None] = []
        monkeypatch.setattr(
            decision_send_guard,
            "validate_and_claim_decision_answer",
            lambda *_a, **_k: None,
        )
        monkeypatch.setattr(session_service_mod, "get_default_session_service", lambda: _FakeOntoSvc())
        monkeypatch.setattr(workbench_queue, "list_queue", lambda _sid: [])
        monkeypatch.setattr(wb_route, "resolve_session_employee_id", lambda sid: "frago-pm" if sid == CC_SID else None)
        monkeypatch.setattr(
            employee_usage,
            "invalidate_employee_usage_cache",
            lambda emp_id=None: invalidated_emps.append(emp_id),
        )

        with wb_route._ROUTE_CACHE_LOCK:
            wb_route._TRAILING_CARD_CACHE[CC_SID] = (1_700_000_000_000, True)
            wb_route._SESSION_ROWS_CACHE[cache_key] = (
                time.monotonic(),
                [{"session_id": CC_SID, "need_decision": True}],
                1,
            )

        try:
            res = client.post(
                f"/api/workbench/sessions/{CC_SID}/interrupt-send",
                json={"text": "【answer】A · 立即打断并按新指令执行"},
            )
            assert res.status_code == 200
            with wb_route._ROUTE_CACHE_LOCK:
                assert CC_SID not in wb_route._TRAILING_CARD_CACHE
                entry = wb_route._SESSION_ROWS_CACHE.get(cache_key)
                assert entry is not None and entry[0] == 0.0
            assert invalidated_emps == ["frago-pm"]
        finally:
            with wb_route._ROUTE_CACHE_LOCK:
                wb_route._TRAILING_CARD_CACHE.pop(CC_SID, None)
                wb_route._SESSION_ROWS_CACHE.pop(cache_key, None)

    def test_failed_send_does_not_invalidate_caches(
        self, client, runner, three_families, monkeypatch
    ):
        """发送失败（驱动异常）时不得误清三层缓存。"""
        import time

        from frago.server.routes import workbench as wb_route
        from frago.server.services import employee_usage

        def boom(*_a, **_k):
            raise RuntimeError("tmux 注入失败")

        cache_key = (None, 24.0, frozenset())
        now_ts = time.monotonic()
        invalidated_emps: list[str | None] = []
        monkeypatch.setattr(runner, "send", boom)
        monkeypatch.setattr(wb_route, "resolve_session_employee_id", lambda _sid: "frago-pm")
        monkeypatch.setattr(
            employee_usage,
            "invalidate_employee_usage_cache",
            lambda emp_id=None: invalidated_emps.append(emp_id),
        )

        with wb_route._ROUTE_CACHE_LOCK:
            wb_route._TRAILING_CARD_CACHE[OC_SID] = (1_700_000_000_000, True)
            wb_route._SESSION_ROWS_CACHE[cache_key] = (
                now_ts,
                [{"session_id": OC_SID, "need_decision": True}],
                1,
            )

        try:
            res = client.post(f"/api/workbench/sessions/{OC_SID}/send", json={"text": "接着做"})
            assert res.status_code == 500
            with wb_route._ROUTE_CACHE_LOCK:
                assert OC_SID in wb_route._TRAILING_CARD_CACHE
                entry = wb_route._SESSION_ROWS_CACHE.get(cache_key)
                assert entry is not None and entry[0] == now_ts
            assert invalidated_emps == []
        finally:
            with wb_route._ROUTE_CACHE_LOCK:
                wb_route._TRAILING_CARD_CACHE.pop(OC_SID, None)
                wb_route._SESSION_ROWS_CACHE.pop(cache_key, None)

