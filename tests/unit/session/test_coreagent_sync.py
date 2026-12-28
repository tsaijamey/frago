"""CoreAgent 会话镜像进会话存储这一件事的单测。

镜像为 ``frago session search`` 提供检索语料；``frago session list`` 在镜像缺失时
读取 CoreAgent 自己的根。因此需要检查镜像的落点与增量语义，以及清单在同步前后均可读。
"""

import json
import os
import time
from datetime import UTC, datetime, timedelta

from click.testing import CliRunner

from frago.cli.session_commands import list_cmd
from frago.session import coreagent_store, coreagent_sync, search, storage
from frago.session.models import AgentType, SessionStatus

_SID = "core_e2edemo0001"
_WORKDIR = "-private-tmp-work"


def _write_source(home, lines, session_id=_SID, workdir=_WORKDIR):
    """照 frago-core 的落点摆一份：``<根>/<工作目录编码>/<会话编号>.jsonl``。"""
    directory = coreagent_store.sessions_root() / workdir
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{session_id}.jsonl"
    path.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
    return path


def _mirror(session_id=_SID):
    return coreagent_sync.raw_backup_path(session_id)


def _lines(path):
    return path.read_text(encoding="utf-8").splitlines()


def test_镜像落在会话目录下与另外三家同构(mock_home):
    """落点是 ``~/.frago/sessions/coreagent/<编号>/raw.jsonl``，内容逐字节照抄。"""
    _write_source(mock_home, ["第一行", "第二行"])

    result = coreagent_sync.sync_coreagent_sessions()

    assert (result.synced, result.updated, result.skipped, result.errors) == (1, 0, 0, [])
    mirror = _mirror()
    assert mirror.parent.parent.name == AgentType.COREAGENT.value
    assert _lines(mirror) == ["第一行", "第二行"]


def test_副本的时刻跟着源走(mock_home):
    """清单对只有副本的会话，拿文件的修改时刻当它的最后活动。

    副本要是记着「写盘那一刻」，一次全量备份会让每一场都读成"刚刚还在跑"，还会把清单
    前几名整个占满——实测 164 场一起备进来就是这个样子。
    """
    source = _write_source(mock_home, ["第一行"])
    long_ago = time.time() - 40 * 24 * 3600
    os.utime(source, (long_ago, long_ago))

    coreagent_sync.sync_coreagent_sessions()

    assert abs(_mirror().stat().st_mtime - long_ago) < 2


def test_再跑一趟不重复备份(mock_home):
    """幂等：没动过的会话第二次直接跳过，文件不会长出一份重复内容。"""
    _write_source(mock_home, ["第一行", "第二行"])
    coreagent_sync.sync_coreagent_sessions()

    result = coreagent_sync.sync_coreagent_sessions()

    assert (result.synced, result.updated, result.skipped) == (0, 0, 1)
    assert _lines(_mirror()) == ["第一行", "第二行"]


def test_新增的记录只追加(mock_home):
    """记录只被追加，所以行数就是游标——第二次只补后面那几行。"""
    source = _write_source(mock_home, ["第一行", "第二行"])
    coreagent_sync.sync_coreagent_sessions()

    source.write_text("第一行\n第二行\n第三行\n", encoding="utf-8")
    result = coreagent_sync.sync_coreagent_sessions()

    assert (result.synced, result.updated) == (0, 1)
    assert _lines(_mirror()) == ["第一行", "第二行", "第三行"]


def test_源被重写时手上那份跟着重写(mock_home):
    """源比手上这份还短，说明这个会话被重写过，手上那份是一个已经不存在的版本。"""
    source = _write_source(mock_home, ["第一行", "第二行", "第三行"])
    coreagent_sync.sync_coreagent_sessions()

    source.write_text("只剩这一行\n", encoding="utf-8")
    result = coreagent_sync.sync_coreagent_sessions()

    assert (result.synced, result.updated) == (0, 1)
    assert _lines(_mirror()) == ["只剩这一行"]


def test_记录目录里按扩展名认会话(mock_home):
    """记录根下每场会话就是一个 ``<编号>.jsonl``，别的东西不认成会话。"""
    _write_source(mock_home, ["第一行"])
    directory = coreagent_store.sessions_root() / _WORKDIR
    (directory / "notes.txt").write_text("x", encoding="utf-8")

    found = coreagent_store.iter_session_files()

    assert [p.stem for p in found] == [_SID]


def test_观察者槽位不会被当成一场会话(mock_home):
    """观察者槽位与记录共用 ``~/.frago/sessions/coreagent/``，但槽位只有几个 json。

    清单的判据是「目录里有原文副本或 metadata」，只装槽位的目录不该进清单——本机真有的
    46 个槽位目录正是这个样子。
    """
    slots = storage.get_session_base_dir() / AgentType.COREAGENT.value / "core_只有槽位"
    slots.mkdir(parents=True, exist_ok=True)
    (slots / "observer-slots.json").write_text("{}", encoding="utf-8")
    (slots / "observer-runs.jsonl").write_text("{}\n", encoding="utf-8")

    assert "core_只有槽位" not in [s.session_id for s in storage.list_sessions(limit=100)]


def test_镜像不碰同一会话目录里的观察者文件(mock_home):
    """观察者先在这个会话目录里写了槽位，镜像只添一个 ``raw.jsonl``，别人的文件一个字不动。"""
    slots = storage.get_session_base_dir() / AgentType.COREAGENT.value / _SID
    slots.mkdir(parents=True, exist_ok=True)
    (slots / "observer-slots.json").write_text('{"槽位": 1}', encoding="utf-8")
    _write_source(mock_home, ["第一行"])

    coreagent_sync.sync_coreagent_sessions()

    assert (slots / "observer-slots.json").read_text(encoding="utf-8") == '{"槽位": 1}'
    assert _lines(slots / "raw.jsonl") == ["第一行"]


def test_CoreAgent_没跑过时不报错(mock_home):
    """这一家还没落过盘时是一份空结果，NEVER 抛。"""
    result = coreagent_sync.sync_coreagent_sessions()

    assert (result.synced, result.updated, result.skipped, result.errors) == (0, 0, 0, [])


def test_命令行清单里认得这一家(mock_home):
    """这是本条要解决的问题本身：镜像落下去之后，清单里要能看见它。"""
    _write_source(mock_home, ["第一行"])
    coreagent_sync.sync_coreagent_sessions()

    sessions = storage.list_sessions(limit=100)

    hit = next(s for s in sessions if s.session_id == _SID)
    assert hit.agent_type is AgentType.COREAGENT


def test_检索语料把这一家算进去(mock_home):
    """语料目录表要与备份的写入侧对齐，否则命中了也会在归属那一步被丢掉。"""
    _write_source(mock_home, ["第一行"])
    coreagent_sync.sync_coreagent_sessions()

    root = storage.get_session_base_dir()

    assert search._CORE_DIRS["coreagent"] == "coreagent"
    assert search.count_sessions(root) >= 1
    assert search._split_location(root, _mirror()) == ("coreagent", _SID)


def test_命中后给的续接命令是内核自己那条():
    """内核认这个编号：``--resume`` 把先前的回合重放进上下文再接着跑。

    落到 Claude Code 那条默认分支上会给出 ``claude --resume core_xxx``——照做必然失败。
    """
    assert search._resume_command("coreagent", _SID) == f"frago-core --resume {_SID}"


def test_已结束的_CoreAgent_会话在清单里显示_completed_与真实步数(mock_home):
    """镜像同步后，已结束的 CoreAgent 会话在 storage.list_sessions 中应为 completed 并带步数与 ended_at。"""
    import json

    from frago.session.models import SessionStatus

    lines = [
        json.dumps({
            "type": "user",
            "cwd": "/tmp/proj",
            "timestamp": "2026-11-05T15:00:00.000Z",
            "message": {"role": "user", "content": [{"type": "text", "text": "巡检会话状态"}]},
        }, ensure_ascii=False),
        json.dumps({
            "type": "assistant",
            "cwd": "/tmp/proj",
            "timestamp": "2026-11-05T15:00:02.000Z",
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}},
                ],
            },
        }, ensure_ascii=False),
        json.dumps({
            "type": "user",
            "cwd": "/tmp/proj",
            "timestamp": "2026-11-05T15:00:03.000Z",
            "message": {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}],
            },
        }, ensure_ascii=False),
        json.dumps({
            "type": "assistant",
            "cwd": "/tmp/proj",
            "timestamp": "2026-11-05T15:00:05.000Z",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "巡检完成"}]},
        }, ensure_ascii=False),
        json.dumps({
            "type": "system",
            "subtype": "turn_duration",
            "cwd": "/tmp/proj",
            "timestamp": "2026-11-05T15:00:05.100Z",
            "durationMs": 5100,
            "finished": True,
        }, ensure_ascii=False),
    ]
    _write_source(mock_home, lines, session_id="core_finished01")
    coreagent_sync.sync_coreagent_sessions()

    sessions = storage.list_sessions(agent_type=AgentType.COREAGENT, limit=20)
    hit = next(s for s in sessions if s.session_id == "core_finished01")
    assert hit.status is SessionStatus.COMPLETED
    assert hit.ended_at is not None
    assert hit.step_count == 5
    assert hit.tool_call_count == 1
    assert hit.project_path == "/tmp/proj"
    assert hit.name == "巡检会话状态"

    steps = storage.read_steps("core_finished01", AgentType.COREAGENT)
    assert len(steps) == 5


def test_native_only_sessions_are_listed_without_mirroring(mock_home):
    """A disabled background sync must not hide an existing native transcript."""
    now = datetime.now(UTC)
    old = now - timedelta(days=2)

    def row(timestamp, message):
        return json.dumps({
            "type": "assistant",
            "timestamp": timestamp.isoformat(),
            "message": {"role": "assistant", "content": [{"type": "text", "text": message}]},
        })

    archived = _write_source(mock_home, [row(old, "archived")], "core_archived")
    os.utime(archived, (old.timestamp(), old.timestamp()))
    coreagent_sync.sync_coreagent_sessions()
    source = _write_source(mock_home, [row(now, "native")], "core_native")
    slots = coreagent_sync.raw_backup_path("core_native").parent
    slots.mkdir(parents=True)
    (slots / "observer-slots.json").write_text("{}", encoding="utf-8")
    _write_source(mock_home, [], "core_empty")
    original = source.read_bytes()

    result = CliRunner().invoke(list_cmd, ["--agent-type", "coreagent", "--json"])
    assert result.exit_code == 0, result.output
    assert [s["session_id"] for s in json.loads(result.output)] == ["core_native", "core_archived"]
    sessions = storage.list_sessions(agent_type=AgentType.COREAGENT, limit=10)
    assert [s.session_id for s in sessions] == ["core_native", "core_archived"]
    assert storage.list_sessions(agent_type=AgentType.COREAGENT, limit=1)[0].session_id == "core_native"
    assert storage.count_sessions(agent_type=AgentType.COREAGENT) == 2
    assert storage.list_sessions(agent_type=AgentType.CLAUDE, limit=10) == []
    assert "core_native" in [s.session_id for s in storage.list_sessions(limit=10)]
    assert "core_native" in [s.session_id for s in storage.list_sessions(
        agent_type=AgentType.COREAGENT, status=SessionStatus.COMPLETED, limit=10
    )]
    assert storage.count_sessions(agent_type=AgentType.COREAGENT, status=SessionStatus.COMPLETED) == 2
    assert not coreagent_sync.raw_backup_path("core_native").exists()
    assert source.read_bytes() == original
    assert (slots / "observer-slots.json").read_text(encoding="utf-8") == "{}"


def test_native_only_sessions_without_session_storage_root(mock_home, monkeypatch):
    monkeypatch.setenv("FRAGO_SESSION_DIR", str(mock_home / "missing-sessions"))
    source = _write_source(mock_home, ['{"type":"user","message":{"content":"hello"}}'])
    assert not storage.get_session_base_dir().exists()
    sessions = storage.list_sessions(limit=10)
    assert [s.session_id for s in sessions] == [_SID]
    assert sessions[0].source_file == str(source)
    assert storage.count_sessions() == 1
    assert not storage.get_session_base_dir().exists()
