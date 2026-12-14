"""会话详情里「这一场改过哪些文件」这一组接口的边界。

三个门：列清单、取某一份文件的内容、在文件管理器里打开。后两个都收路径，**服务端不校验
就是口子**，所以这里钉的都是「什么被放行、什么被拒」。

放行面是两处，缺一不可地分清：取内容只认**清单里的文件本身**（文件内容比目录名敏感），
打开目录认**会话自己的工作目录之下的任何东西**再加**清单里那些文件**。
"""

from __future__ import annotations

import pytest
from fastapi import HTTPException

from frago.server.routes import workbench as workbench_routes
from frago.session.record_reader import UnknownSessionFamily
from frago.session.session_files import SessionFile


@pytest.fixture(autouse=True)
def reset_edit_baselines():
    """每条用例前后清空会话编辑前快照，防止跨用例残留。"""
    workbench_routes.file_history.clear_edit_baselines()
    yield
    workbench_routes.file_history.clear_edit_baselines()


@pytest.fixture
def session_dir(tmp_path, monkeypatch):
    """一场会话，工作目录就是 tmp_path。"""
    monkeypatch.setattr(
        workbench_routes.record_reader,
        "get_session_directory",
        lambda sid: str(tmp_path) if sid == "sid-1" else None,
    )
    return tmp_path


@pytest.fixture
def session_dirless(monkeypatch):
    """一场没留下工作目录的会话（记录里那一格是空的）。"""
    monkeypatch.setattr(
        workbench_routes.record_reader,
        "get_session_directory",
        lambda _sid: None,
    )


@pytest.fixture
def touched(monkeypatch):
    """这场会话改过的文件。默认一个都没有；测试里按需塞。"""

    def _set(files: list[SessionFile]):
        monkeypatch.setattr(workbench_routes.session_files, "session_files", lambda sid: files)

    _set([])
    return _set


@pytest.fixture
def unknown_session(monkeypatch):
    """认不出这场会话：记录层抛，服务层该回 404。"""

    def _boom(sid):
        raise UnknownSessionFamily(f"不认识的会话编号：{sid}")

    monkeypatch.setattr(workbench_routes.session_files, "session_files", _boom)


@pytest.fixture
def opened(monkeypatch):
    """记下系统层被叫去干了什么，不真开任何窗口。"""
    calls: list[tuple] = []
    monkeypatch.setattr(
        workbench_routes.SystemService,
        "reveal_or_open",
        staticmethod(lambda path, reveal: calls.append(("reveal", path, reveal))),
    )
    monkeypatch.setattr(
        workbench_routes.SystemService,
        "open_directory",
        staticmethod(lambda path: calls.append(("dir", path))),
    )
    return calls


def _file(path: str, action: str = "modified", count: int = 1, seq: int = 0) -> SessionFile:
    return SessionFile(path=path, action=action, count=count, first_seq=seq)


# ---------- 列清单 ----------


@pytest.mark.asyncio
async def test_the_list_carries_path_action_and_count(session_dir, touched):
    touched(
        [
            _file("/w/new.py", "created", 1, 0),
            _file("/w/old.py", "modified", 3, 4),
            _file("/w/gone.py", "deleted", 1, 6),
        ]
    )

    rows = await workbench_routes.read_session_files("sid-1")

    assert rows == [
        {"path": "/w/new.py", "action": "created", "count": 1, "first_seq": 0},
        {"path": "/w/old.py", "action": "modified", "count": 3, "first_seq": 4},
        {"path": "/w/gone.py", "action": "deleted", "count": 1, "first_seq": 6},
    ]


@pytest.mark.asyncio
async def test_a_session_that_changed_nothing_lists_empty(session_dir, touched):
    assert await workbench_routes.read_session_files("sid-1") == []


@pytest.mark.asyncio
async def test_an_unknown_session_is_a_404(session_dir, unknown_session):
    with pytest.raises(HTTPException) as err:
        await workbench_routes.read_session_files("nope")

    assert err.value.status_code == 404


# ---------- 取某一份文件的内容 ----------


@pytest.mark.asyncio
async def test_a_listed_file_comes_back_as_text(session_dir, touched):
    target = session_dir / "a.py"
    target.write_text("x = 1\n", encoding="utf-8")
    touched([_file(str(target))])

    body = await workbench_routes.read_session_file("sid-1", str(target))

    assert body["text"] == "x = 1\n"
    assert body["reason"] is None


@pytest.mark.asyncio
async def test_the_content_door_only_opens_for_files_on_the_list(session_dir, touched):
    """工作目录底下的别的文件也读不到——内容这一门的白名单按文件列，不按目录放。"""
    secret = session_dir / "secret.py"
    secret.write_text("token = 'x'\n", encoding="utf-8")
    touched([])

    with pytest.raises(HTTPException) as err:
        await workbench_routes.read_session_file("sid-1", str(secret))

    assert err.value.status_code == 403


@pytest.mark.asyncio
async def test_a_listed_file_that_vanished_is_a_404(session_dir, touched):
    gone = session_dir / "gone.py"
    touched([_file(str(gone))])

    with pytest.raises(HTTPException) as err:
        await workbench_routes.read_session_file("sid-1", str(gone))

    assert err.value.status_code == 404


@pytest.mark.asyncio
async def test_a_too_large_file_says_so_instead_of_dribbling_half(
    session_dir, touched, monkeypatch
):
    big = session_dir / "big.py"
    big.write_text("x" * 64, encoding="utf-8")
    touched([_file(str(big))])
    monkeypatch.setattr(workbench_routes, "_PREVIEW_MAX_BYTES", 8)

    body = await workbench_routes.read_session_file("sid-1", str(big))

    assert body["text"] is None
    assert body["reason"] == "too-large"
    assert body["size"] == 64


@pytest.mark.asyncio
async def test_something_that_is_not_text_says_so(session_dir, touched):
    binary = session_dir / "logo.png"
    binary.write_bytes(b"\x89PNG\r\n\x1a\n\xff\xfe")
    touched([_file(str(binary))])

    body = await workbench_routes.read_session_file("sid-1", str(binary))

    assert body["text"] is None
    assert body["reason"] == "not-text"


@pytest.mark.asyncio
async def test_an_unknown_session_cannot_read_content(session_dir, unknown_session):
    with pytest.raises(HTTPException) as err:
        await workbench_routes.read_session_file("nope", "/etc/hosts")

    assert err.value.status_code == 404


# ---------- 清单里的相对路径：基准是这场会话自己的工作目录 ----------
#
# 记录里写成相对路径的那一下，是站在会话工作目录里写的；按服务进程的目录解析就会偏到
# 另一个文件上——人点开看到的是别处的东西。这两条钉的就是「偏不了」。


@pytest.mark.asyncio
async def test_a_relative_entry_is_read_from_the_sessions_own_directory(
    session_dir, touched, tmp_path_factory, monkeypatch
):
    """相对路径按会话自己的工作目录拼，不按服务进程当前的目录拼。"""
    mine = session_dir / "note.md"
    mine.write_text("会话工作目录里这一份\n", encoding="utf-8")
    elsewhere = tmp_path_factory.mktemp("server-cwd")
    (elsewhere / "note.md").write_text("服务进程目录里的另一个\n", encoding="utf-8")
    monkeypatch.chdir(elsewhere)
    touched([_file("note.md")])

    body = await workbench_routes.read_session_file("sid-1", "note.md")

    assert body["text"] == "会话工作目录里这一份\n"


@pytest.mark.asyncio
async def test_a_relative_entry_climbing_out_of_the_directory_is_refused(session_dir, touched):
    """爬出工作目录的相对路径解释不了，一个字都不给读——哪怕那个文件真在。"""
    outside = session_dir.parent / "secret.txt"
    outside.write_text("token = 'x'\n", encoding="utf-8")
    touched([_file("../secret.txt")])

    with pytest.raises(HTTPException) as err:
        await workbench_routes.read_session_file("sid-1", "../secret.txt")

    assert err.value.status_code == 403


@pytest.mark.asyncio
async def test_a_relative_entry_without_a_working_directory_is_refused(session_dirless, touched):
    """这一场没留下工作目录：相对路径没有基准，NEVER 拿服务进程的目录顶替。"""
    touched([_file("note.md")])

    with pytest.raises(HTTPException) as err:
        await workbench_routes.read_session_file("sid-1", "note.md")

    assert err.value.status_code == 403


# ---------- 改动前后两边的对照 ----------


@pytest.fixture
def head(monkeypatch):
    """捏住「git HEAD 里那一版」这一侧：真去跑 git 是 `test_file_history` 那一层的事。"""

    def _set(before):
        monkeypatch.setattr(
            workbench_routes.file_history, "before_at_head", lambda path, max_bytes: before
        )

    return _set


def _with_before(text):
    from frago.server.services.file_history import GIT_SOURCE, Before

    return Before(text=text, reason=None, source=GIT_SOURCE)


@pytest.mark.asyncio
async def test_the_left_side_comes_from_the_resolved_file(session_dir, touched, monkeypatch):
    """左边那一侧照解析好的绝对路径去取，不拿请求里那个相对的原样去取——原样去取，
    git 会按服务进程的目录算，摆出来的是另一个文件的历史。"""
    target = session_dir / "note.md"
    target.write_text("x = 2\n", encoding="utf-8")
    touched([_file("note.md")])
    seen: list[str] = []

    def before_at_head(path, max_bytes):
        seen.append(str(path))
        return _with_before("x = 1\n")

    monkeypatch.setattr(workbench_routes.file_history, "before_at_head", before_at_head)

    body = await workbench_routes.read_session_file_diff("sid-1", "note.md")

    assert seen == [str(target.resolve())]
    assert body["reason"] is None


@pytest.mark.asyncio
async def test_the_diff_puts_a_changed_line_on_one_row(session_dir, touched, head):
    target = session_dir / "a.py"
    target.write_text("x = 2\n", encoding="utf-8")
    touched([_file(str(target))])
    head(_with_before("x = 1\n"))

    body = await workbench_routes.read_session_file_diff("sid-1", str(target))

    assert body["reason"] is None
    assert body["source"] == "git HEAD"
    assert body["before"] is None
    [row] = body["rows"]
    assert row[0]["sign"] == "-" and row[0]["text"] == "x = 1"
    assert row[1]["sign"] == "+" and row[1]["text"] == "x = 2"


@pytest.mark.asyncio
async def test_a_file_the_repo_never_saw_is_all_additions(session_dir, touched, head):
    from frago.server.services.file_history import NO_BEFORE_NEW

    target = session_dir / "fresh.py"
    target.write_text("one\ntwo\n", encoding="utf-8")
    touched([_file(str(target), "created")])
    head(_with_before(None))
    # `before_at_head` 在新文件那一档给的是「没有正文 + 缘由」。
    import frago.server.services.file_history as fh

    head(fh.Before(text=None, reason=NO_BEFORE_NEW, source=None))

    body = await workbench_routes.read_session_file_diff("sid-1", str(target))

    assert body["before"] == NO_BEFORE_NEW
    assert body["source"] is None
    # 左边整列空着：这一场新建的，没有上一版可摆。
    assert [row[0] for row in body["rows"]] == [None, None]
    assert [row[1]["sign"] for row in body["rows"]] == ["+", "+"]


@pytest.mark.asyncio
async def test_a_file_outside_a_repo_says_so_instead_of_new(session_dir, touched, head):
    """不在仓库里的：缘由照实说，不许装成新建的。"""
    import frago.server.services.file_history as fh

    target = session_dir / "out.md"
    target.write_text("# hi\n", encoding="utf-8")
    touched([_file(str(target))])
    head(fh.Before(text=None, reason=fh.NO_BEFORE_NOT_GIT, source=None))

    body = await workbench_routes.read_session_file_diff("sid-1", str(target))

    assert body["before"] == fh.NO_BEFORE_NOT_GIT


@pytest.mark.asyncio
async def test_a_file_that_cannot_be_read_has_no_rows(session_dir, touched, head):
    """现在这一份就读不出来：没有可对照的东西，缘由与 `/file` 那套同一句话。"""
    binary = session_dir / "logo.png"
    binary.write_bytes(b"\x89PNG\r\n\x1a\n")
    touched([_file(str(binary))])

    body = await workbench_routes.read_session_file_diff("sid-1", str(binary))

    assert body["reason"] == "not-text"
    assert body["rows"] is None


@pytest.mark.asyncio
async def test_a_file_with_too_many_lines_is_not_diffed(session_dir, touched, head, monkeypatch):
    """行数超过上限：不做对照，照实说，也不把几万行塞给浏览器。"""
    target = session_dir / "big.py"
    target.write_text("x\n" * 40, encoding="utf-8")
    touched([_file(str(target))])
    monkeypatch.setattr(workbench_routes, "_DIFF_MAX_LINES", 5)

    body = await workbench_routes.read_session_file_diff("sid-1", str(target))

    assert body["reason"] == "too-many-lines"
    assert body["rows"] is None


@pytest.mark.asyncio
async def test_the_diff_door_rejects_outside_sandbox_and_sensitive_files(
    session_dir, touched, tmp_path_factory, monkeypatch
):
    """对照这一门按方案 A 放行可写沙箱内文件，沙箱外与敏感文件一律 403。"""
    frago_home = tmp_path_factory.mktemp("frago-home")
    monkeypatch.setenv("FRAGO_HOME", str(frago_home))
    outside = tmp_path_factory.mktemp("outside") / "outside.py"
    outside.write_text("token = 'x'\n", encoding="utf-8")
    touched([])

    with pytest.raises(HTTPException) as err:
        await workbench_routes.read_session_file_diff("sid-1", str(outside))

    assert err.value.status_code == 403

    env_file = session_dir / ".env"
    env_file.write_text("SECRET=1\n", encoding="utf-8")
    with pytest.raises(HTTPException) as err_env:
        await workbench_routes.read_session_file_diff("sid-1", str(env_file))

    assert err_env.value.status_code == 403


@pytest.mark.asyncio
async def test_a_listed_file_that_vanished_has_no_diff(session_dir, touched):
    gone = session_dir / "gone.py"
    touched([_file(str(gone))])

    with pytest.raises(HTTPException) as err:
        await workbench_routes.read_session_file_diff("sid-1", str(gone))

    assert err.value.status_code == 404


# ---------- 在文件管理器里打开 ----------


@pytest.mark.asyncio
async def test_a_file_inside_the_session_gets_revealed(session_dir, touched, opened):
    target = session_dir / "src" / "a.py"
    target.parent.mkdir()
    target.write_text("x = 1\n", encoding="utf-8")

    result = await workbench_routes.reveal_session_path(
        "sid-1", workbench_routes.RevealPathRequest(path=str(target))
    )

    assert result["status"] == "ok"
    assert opened == [("reveal", str(target.resolve()), True)]


@pytest.mark.asyncio
async def test_a_file_the_session_changed_outside_its_own_directory_opens(
    session_dir, touched, opened, tmp_path_factory
):
    """产物常常写在会话工作目录之外（例如 ~/.frago/data 下），那些也得开得了。"""
    outside = tmp_path_factory.mktemp("products") / "report.md"
    outside.write_text("# r\n", encoding="utf-8")
    touched([_file(str(outside))])

    await workbench_routes.reveal_session_path(
        "sid-1", workbench_routes.RevealPathRequest(path=str(outside))
    )

    assert opened == [("reveal", str(outside.resolve()), True)]


@pytest.mark.asyncio
async def test_a_file_under_frago_data_opens_even_when_created_by_script(
    session_dir, touched, opened, tmp_path_factory, monkeypatch
):
    """~/.frago/data 下的脚本/截图产物不在 Write/Edit 清单里，点「打开所在目录」也必须放行。"""
    fake_home = tmp_path_factory.mktemp("fake-home")
    monkeypatch.setattr(workbench_routes.Path, "home", classmethod(lambda cls: fake_home))
    artifact = (
        fake_home
        / ".frago"
        / "data"
        / "frago-promotion"
        / "20261031-upwork-profile-v2"
        / "portfolio"
        / "portfolio-1-quant-dashboard.png"
    )
    artifact.parent.mkdir(parents=True)
    artifact.write_bytes(b"\x89PNG\r\n\x1a\n")
    touched([])

    await workbench_routes.reveal_session_path(
        "sid-1", workbench_routes.RevealPathRequest(path=str(artifact))
    )

    assert opened == [("reveal", str(artifact.resolve()), True)]


@pytest.mark.asyncio
async def test_a_directory_inside_opens_as_a_directory(session_dir, touched, opened):
    target = session_dir / "docs"
    target.mkdir()

    await workbench_routes.reveal_session_path(
        "sid-1", workbench_routes.RevealPathRequest(path=str(target))
    )

    assert opened == [("dir", str(target.resolve()))]


@pytest.mark.asyncio
async def test_the_session_directory_itself_opens(session_dir, touched, opened):
    await workbench_routes.reveal_session_path(
        "sid-1", workbench_routes.RevealPathRequest(path=str(session_dir))
    )

    assert opened == [("dir", str(session_dir.resolve()))]


@pytest.mark.asyncio
async def test_a_relative_path_opens_against_the_sessions_own_directory(
    session_dir, touched, opened, monkeypatch, tmp_path_factory
):
    """这边与取内容那条门同一个基准：相对路径按会话自己的工作目录拼。"""
    target = session_dir / "note.md"
    target.write_text("# hi\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path_factory.mktemp("server-cwd"))

    await workbench_routes.reveal_session_path(
        "sid-1", workbench_routes.RevealPathRequest(path="note.md")
    )

    assert opened == [("reveal", str(target.resolve()), True)]


@pytest.mark.asyncio
async def test_a_relative_path_climbing_out_is_refused(
    session_dir, touched, opened, monkeypatch, tmp_path_factory
):
    """清单里这一条爬出了工作目录：解释不了，不开；哪怕别处真有一个同名文件等着被开。"""
    (session_dir.parent / "secret.txt").write_text("token = 'x'\n", encoding="utf-8")
    elsewhere = tmp_path_factory.mktemp("server-cwd")
    (elsewhere.parent / "secret.txt").write_text("别处的同名文件\n", encoding="utf-8")
    monkeypatch.chdir(elsewhere)
    touched([_file("../secret.txt")])

    with pytest.raises(HTTPException) as err:
        await workbench_routes.reveal_session_path(
            "sid-1", workbench_routes.RevealPathRequest(path="../secret.txt")
        )

    assert err.value.status_code == 403
    assert opened == []


@pytest.mark.asyncio
async def test_a_path_outside_is_refused(session_dir, touched, opened):
    outside = session_dir.parent / "somewhere-else"
    outside.mkdir()

    with pytest.raises(HTTPException) as err:
        await workbench_routes.reveal_session_path(
            "sid-1", workbench_routes.RevealPathRequest(path=str(outside))
        )

    assert err.value.status_code == 403
    assert opened == []


@pytest.mark.asyncio
async def test_a_neighbour_sharing_the_name_prefix_is_refused(session_dir, touched, opened):
    """名字只差一个后缀的邻居不算在里面：按路径段判，不按字符串前缀判。"""
    neighbour = session_dir.parent / (session_dir.name + "-evil")
    neighbour.mkdir()

    with pytest.raises(HTTPException) as err:
        await workbench_routes.reveal_session_path(
            "sid-1", workbench_routes.RevealPathRequest(path=str(neighbour))
        )

    assert err.value.status_code == 403
    assert opened == []


@pytest.mark.asyncio
async def test_an_unknown_session_cannot_open_anything(session_dir, unknown_session, opened):
    with pytest.raises(HTTPException) as err:
        await workbench_routes.reveal_session_path(
            "nope", workbench_routes.RevealPathRequest(path=str(session_dir))
        )

    assert err.value.status_code == 404
    assert opened == []


@pytest.mark.asyncio
async def test_a_missing_path_inside_is_a_404(session_dir, touched, opened):
    with pytest.raises(HTTPException) as err:
        await workbench_routes.reveal_session_path(
            "sid-1", workbench_routes.RevealPathRequest(path=str(session_dir / "gone.py"))
        )

    assert err.value.status_code == 404


# ---------- Edit 模式写回文本文件并同步刷新版本比较 ----------


@pytest.mark.asyncio
async def test_write_session_file_updates_disk_and_returns_latest_diff_for_git_file(
    session_dir, touched, head
):
    target = session_dir / "poster.md"
    target.write_text("# 合作方案\n交易方式探讨记录\n", encoding="utf-8")
    touched([_file(str(target))])
    head(_with_before("# 合作方案\n交易方式探讨记录\n"))

    result = await workbench_routes.write_session_file(
        "sid-1",
        workbench_routes.WriteSessionFileRequest(
            path=str(target),
            text="# 关于当前交易情况与委托方案的建议\n",
        ),
    )

    assert target.read_text(encoding="utf-8") == "# 关于当前交易情况与委托方案的建议\n"
    assert result["text"] == "# 关于当前交易情况与委托方案的建议\n"
    assert result["diff"]["source"] == "git HEAD"
    assert result["diff"]["rows"][0][0]["sign"] == "-"
    assert result["diff"]["rows"][0][0]["text"] == "# 合作方案"
    assert result["diff"]["rows"][0][1]["sign"] == "+"
    assert result["diff"]["rows"][0][1]["text"] == "# 关于当前交易情况与委托方案的建议"


@pytest.mark.asyncio
async def test_write_session_file_records_baseline_for_non_git_file_so_changes_shows_latest_diff(
    session_dir, touched, head
):
    import frago.server.services.file_history as fh

    target = session_dir / "poster.md"
    target.write_text("# 合作方案\n第二行保持不变\n", encoding="utf-8")
    touched([_file(str(target), "created")])
    head(fh.Before(text=None, reason=fh.NO_BEFORE_NOT_GIT, source=None))

    await workbench_routes.write_session_file(
        "sid-1",
        workbench_routes.WriteSessionFileRequest(
            path=str(target),
            text="# 关于当前交易情况与委托方案的建议\n第二行保持不变\n",
        ),
    )

    diff_body = await workbench_routes.read_session_file_diff("sid-1", str(target))

    assert diff_body["before"] is None
    assert diff_body["source"] == fh.EDIT_BASELINE_SOURCE
    assert diff_body["rows"][0][0]["sign"] == "-"
    assert diff_body["rows"][0][0]["text"] == "# 合作方案"
    assert diff_body["rows"][0][1]["sign"] == "+"
    assert diff_body["rows"][0][1]["text"] == "# 关于当前交易情况与委托方案的建议"
    assert diff_body["rows"][1][0]["sign"] == " "
    assert diff_body["rows"][1][1]["sign"] == " "


@pytest.mark.asyncio
async def test_write_session_file_refuses_outside_sandbox_path(
    session_dir, touched, tmp_path_factory, monkeypatch
):
    frago_home = tmp_path_factory.mktemp("frago-home")
    monkeypatch.setenv("FRAGO_HOME", str(frago_home))
    outside = tmp_path_factory.mktemp("outside") / "secret.md"
    outside.write_text("old\n", encoding="utf-8")
    touched([])

    with pytest.raises(HTTPException) as err:
        await workbench_routes.write_session_file(
            "sid-1",
            workbench_routes.WriteSessionFileRequest(path=str(outside), text="new\n"),
        )

    assert err.value.status_code == 403
    assert outside.read_text(encoding="utf-8") == "old\n"



# ---------- 整条链：会话记录 → 清单 → 接口 ----------
#
# 上面那些钉的是「门」本身，清单是直接塞进去的。这一条从头走一遍：会话记录里写了一个相对
# 路径，清单照实列出来，页面拿着这一条去取内容。2026-10-11 在真界面上撞见的偏法就在这里：
# 请求与清单两边用同一个按服务进程目录解析的算法，一起偏到另一个文件上。


def test_the_whole_chain_keeps_a_relative_entry_on_the_session(tmp_path, monkeypatch):
    import os

    from fastapi.testclient import TestClient

    from frago.server.app import create_app
    from frago.session import record_reader
    from frago.session.unified_record import UnifiedRecord

    sid = "ses_relchain0000000000000000"
    session_dir = tmp_path / "client" / "proj"
    session_dir.mkdir(parents=True)
    (session_dir / "note.md").write_text("会话工作目录里的 note.md\n", encoding="utf-8")
    server_cwd = tmp_path / "srv" / "a" / "b"
    server_cwd.mkdir(parents=True)
    (server_cwd / "note.md").write_text("服务进程目录里的另一个\n", encoding="utf-8")
    # 从服务进程的目录一路爬出去，指向一个真实存在的、谁都不该在这里读到的东西。
    escape = os.path.relpath("/etc/passwd", server_cwd)

    def call(seq: int, file_path: str) -> UnifiedRecord:
        return UnifiedRecord(
            id=f"r{seq}",
            session_id=sid,
            group_id=None,
            seq=seq,
            ts=1_700_000_000_000 + seq,
            kind="tool.call",
            payload={
                "call_id": f"c{seq}",
                "tool_name": "Write",
                "args": {"file_path": file_path, "content": "x"},
            },
        )

    monkeypatch.setattr(
        record_reader, "read_records", lambda *a, **k: [call(0, "note.md"), call(1, escape)]
    )
    monkeypatch.setattr(
        record_reader,
        "get_session_directory",
        lambda s: str(session_dir) if s == sid else None,
    )
    monkeypatch.setattr(
        record_reader,
        "list_sessions",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("list_sessions should not be called")),
    )
    monkeypatch.chdir(server_cwd)

    client = TestClient(create_app(), base_url="http://127.0.0.1:8093", client=("127.0.0.1", 50000))

    listed = client.get(f"/api/workbench/sessions/{sid}/files").json()
    # 清单照实列出记录里写了什么，相对路径也是原样——这是它的承诺（下界，不美化）。
    assert [(row["path"], row["action"]) for row in listed] == [
        ("note.md", "created"),
        (escape, "created"),
    ]

    # 这一条按会话自己的工作目录读——不是服务进程目录里那个同名的。
    body = client.get(f"/api/workbench/sessions/{sid}/file", params={"path": "note.md"}).json()
    assert body["text"] == "会话工作目录里的 note.md\n"

    # 爬出工作目录的那一条：解释不了，拒掉。
    refused = client.get(f"/api/workbench/sessions/{sid}/file", params={"path": escape})
    assert refused.status_code == 403


# ---------- 语义精准拆分与跨平台路径边界（Top-5 · 方案 5A） ----------


@pytest.mark.asyncio
async def test_unreadable_file_reports_unreadable_not_not_text(session_dir, touched, monkeypatch):
    """PermissionError / OSError 必须返回 reason='unreadable'，不混成 not-text 或 404。"""
    target = session_dir / "locked.py"
    target.write_text("secret = 1\n", encoding="utf-8")
    touched([_file(str(target))])

    orig_read_text = workbench_routes.Path.read_text

    def _boom_read_text(self, *args, **kwargs):
        if self == target.resolve():
            raise PermissionError("Operation not permitted")
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(workbench_routes.Path, "read_text", _boom_read_text)

    body = await workbench_routes.read_session_file("sid-1", str(target))
    assert body["text"] is None
    assert body["reason"] == "unreadable"

    diff_body = await workbench_routes.read_session_file_diff("sid-1", str(target))
    assert diff_body["reason"] == "unreadable"
    assert diff_body["rows"] is None


@pytest.mark.asyncio
async def test_stat_oserror_reports_unreadable(session_dir, touched, monkeypatch):
    """非 FileNotFoundError 的 stat OSError（如 EACCES）返回 reason='unreadable'。"""
    target = session_dir / "blocked.py"
    target.write_text("x = 1\n", encoding="utf-8")
    touched([_file(str(target))])

    orig_stat = workbench_routes.Path.stat

    def _boom_stat(self, *args, **kwargs):
        if self == target.resolve():
            raise PermissionError("stat permission denied")
        return orig_stat(self, *args, **kwargs)

    monkeypatch.setattr(workbench_routes.Path, "stat", _boom_stat)

    body = await workbench_routes.read_session_file("sid-1", str(target))
    assert body == {
        "path": str(target),
        "size": 0,
        "text": None,
        "reason": "unreadable",
        "writable": False,
    }


@pytest.mark.asyncio
async def test_missing_cwd_vs_path_escaped_403_semantics(tmp_path, monkeypatch, touched, opened):
    """403 明确区分 missing-cwd 与 path-escaped 语义。"""
    # 1. missing-cwd
    monkeypatch.setattr(workbench_routes.record_reader, "get_session_directory", lambda _sid: None)
    touched([_file("note.md")])

    with pytest.raises(HTTPException) as err_missing:
        await workbench_routes.read_session_file("sid-1", "note.md")
    assert err_missing.value.status_code == 403
    assert "missing-cwd" in err_missing.value.detail

    with pytest.raises(HTTPException) as err_reveal_missing:
        await workbench_routes.reveal_session_path(
            "sid-1", workbench_routes.RevealPathRequest(path="note.md")
        )
    assert err_reveal_missing.value.status_code == 403
    assert "missing-cwd" in err_reveal_missing.value.detail

    # 2. path-escaped
    proj = tmp_path / "proj"
    proj.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("x\n", encoding="utf-8")
    monkeypatch.setattr(
        workbench_routes.record_reader,
        "get_session_directory",
        lambda sid: str(proj) if sid == "sid-1" else None,
    )
    touched([_file("../outside.txt")])

    with pytest.raises(HTTPException) as err_escaped:
        await workbench_routes.read_session_file("sid-1", "../outside.txt")
    assert err_escaped.value.status_code == 403
    assert "path-escaped" in err_escaped.value.detail

    with pytest.raises(HTTPException) as err_reveal_escaped:
        await workbench_routes.reveal_session_path(
            "sid-1", workbench_routes.RevealPathRequest(path="../outside.txt")
        )
    assert err_reveal_escaped.value.status_code == 403
    assert "path-escaped" in err_reveal_escaped.value.detail
    assert opened == []


@pytest.mark.asyncio
async def test_symlink_session_dir_and_escaping_symlink(tmp_path, monkeypatch, touched, opened):
    """工作目录自身经过 symlink（如 macOS /var <-> /private/var）应两侧对称放行；工作目录内指向外部的 symlink 必须判 path-escaped 拒掉。"""
    real_dir = tmp_path / "private_var" / "proj"
    real_dir.mkdir(parents=True)
    alias_dir = tmp_path / "var_proj"
    alias_dir.symlink_to(real_dir)

    inside = real_dir / "ok.py"
    inside.write_text("ok = True\n", encoding="utf-8")

    outside = tmp_path / "secret.txt"
    outside.write_text("secret\n", encoding="utf-8")
    escape_link = real_dir / "escape.txt"
    escape_link.symlink_to(outside)

    # 会话工作目录记的是未解链的 alias_dir，清单里记的是真实路径 real_dir/ok.py
    monkeypatch.setattr(
        workbench_routes.record_reader,
        "get_session_directory",
        lambda sid: str(alias_dir) if sid == "sid-1" else None,
    )
    touched([_file(str(inside)), _file("escape.txt")])

    # 用 alias 绝对路径与相对路径读 ok.py 都能对称匹配到 real_dir/ok.py
    body_alias = await workbench_routes.read_session_file("sid-1", str(alias_dir / "ok.py"))
    assert body_alias["text"] == "ok = True\n"
    body_rel = await workbench_routes.read_session_file("sid-1", "ok.py")
    assert body_rel["text"] == "ok = True\n"

    # 指向工作目录外的 symlink 必须以 path-escaped 403 拦截
    with pytest.raises(HTTPException) as err_sym:
        await workbench_routes.read_session_file("sid-1", "escape.txt")
    assert err_sym.value.status_code == 403
    assert "path-escaped" in err_sym.value.detail

    with pytest.raises(HTTPException) as err_reveal_sym:
        await workbench_routes.reveal_session_path(
            "sid-1", workbench_routes.RevealPathRequest(path="escape.txt")
        )
    assert err_reveal_sym.value.status_code == 403
    assert "path-escaped" in err_reveal_sym.value.detail
    assert opened == []


@pytest.mark.asyncio
async def test_endpoints_never_call_list_sessions(session_dir, touched, opened, head, monkeypatch):
    """/file、/file/diff、/path、PUT /file、/reveal 全流程均不得触发 list_sessions() 全量扫盘。"""
    target = session_dir / "a.py"
    target.write_text("x = 1\n", encoding="utf-8")
    touched([_file("a.py")])
    head(_with_before("x = 0\n"))

    def _forbid_scan(*_a, **_kw):
        raise AssertionError("record_reader.list_sessions() must never be called")

    monkeypatch.setattr(workbench_routes.record_reader, "list_sessions", _forbid_scan)

    assert (await workbench_routes.probe_session_path("sid-1", "a.py"))["is_file"] is True
    assert (await workbench_routes.read_session_file("sid-1", "a.py"))["text"] == "x = 1\n"
    assert (await workbench_routes.read_session_file_diff("sid-1", "a.py"))["reason"] is None
    assert (
        await workbench_routes.write_session_file(
            "sid-1", workbench_routes.WriteSessionFileRequest(path="a.py", text="x = 2\n")
        )
    )["text"] == "x = 2\n"
    assert (
        await workbench_routes.reveal_session_path(
            "sid-1", workbench_routes.RevealPathRequest(path="a.py")
        )
    )["status"] == "ok"


# ---------- scope=cited 引用溯源沙箱预览 ----------


@pytest.mark.asyncio
async def test_cited_scope_allows_session_cwd_and_frago_home_but_keeps_touched_default(
    session_dir, touched, tmp_path_factory, monkeypatch
):
    """默认 scope='touched' 仍拒未改文件；scope='cited' 放行会话工作目录与 FRAGO_HOME 下的可读文件。"""
    unmodified = session_dir / "README.md"
    unmodified.write_text("# Doc\nline 2\n", encoding="utf-8")
    touched([])

    # Default scope="touched" remains 403
    with pytest.raises(HTTPException) as err_default:
        await workbench_routes.read_session_file("sid-1", str(unmodified))
    assert err_default.value.status_code == 403

    # scope="cited" reads unmodified file inside session_dir
    body = await workbench_routes.read_session_file("sid-1", str(unmodified), scope="cited")
    assert body["text"] == "# Doc\nline 2\n"
    assert body["reason"] is None

    # scope="cited" also reads files inside FRAGO_HOME (e.g. ~/.frago/data/...)
    frago_home = tmp_path_factory.mktemp("frago-home")
    monkeypatch.setenv("FRAGO_HOME", str(frago_home))
    artifact = frago_home / "data" / "report.md"
    artifact.parent.mkdir(parents=True)
    artifact.write_text("report line 1\n", encoding="utf-8")

    art_body = await workbench_routes.read_session_file("sid-1", str(artifact), scope="cited")
    assert art_body["text"] == "report line 1\n"
    assert art_body["reason"] is None


@pytest.mark.asyncio
async def test_cited_scope_blocks_outside_sandbox_and_sensitive_files(
    session_dir, touched, tmp_path_factory, monkeypatch
):
    """scope=cited 必须拒绝沙箱外文件与敏感凭证文件（.env、.ssh、*.pem/*.key、secrets）。"""
    frago_home = tmp_path_factory.mktemp("frago-home")
    monkeypatch.setenv("FRAGO_HOME", str(frago_home))

    outside = tmp_path_factory.mktemp("outside") / "etc.txt"
    outside.write_text("outside\n", encoding="utf-8")
    touched([])

    with pytest.raises(HTTPException) as err_out:
        await workbench_routes.read_session_file("sid-1", str(outside), scope="cited")
    assert err_out.value.status_code == 403

    # Sensitive files even inside session_dir or FRAGO_HOME must be 403
    for rel in (".env", ".env.local", ".ssh/id_rsa", "certs/server.pem", "certs/priv.key"):
        target = session_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("SECRET=1\n", encoding="utf-8")
        with pytest.raises(HTTPException) as err_sec:
            await workbench_routes.read_session_file("sid-1", str(target), scope="cited")
        assert err_sec.value.status_code == 403, f"Expected 403 for sensitive {rel}"

    frago_secret = frago_home / "secrets" / "token.json"
    frago_secret.parent.mkdir(parents=True)
    frago_secret.write_text('{"token":"x"}\n', encoding="utf-8")
    with pytest.raises(HTTPException) as err_fsec:
        await workbench_routes.read_session_file("sid-1", str(frago_secret), scope="cited")
    assert err_fsec.value.status_code == 403


@pytest.mark.asyncio
async def test_cited_scope_handles_404_too_large_and_not_text(
    session_dir, touched, monkeypatch
):
    """scope=cited 缺文件返回 404，超大或二进制返回 reason 字段而非 500。"""
    touched([])
    with pytest.raises(HTTPException) as err_missing:
        await workbench_routes.read_session_file(
            "sid-1", str(session_dir / "missing.md"), scope="cited"
        )
    assert err_missing.value.status_code == 404

    binary = session_dir / "img.bin"
    binary.write_bytes(b"\x89PNG\r\n\x1a\n\xff\xfe")
    bin_body = await workbench_routes.read_session_file("sid-1", str(binary), scope="cited")
    assert bin_body == {
        "path": str(binary),
        "size": 10,
        "text": None,
        "reason": "not-text",
        "writable": False,
    }

    big = session_dir / "big.txt"
    big.write_text("x" * 32, encoding="utf-8")
    monkeypatch.setattr(workbench_routes, "_PREVIEW_MAX_BYTES", 8)
    big_body = await workbench_routes.read_session_file("sid-1", str(big), scope="cited")
    assert big_body == {
        "path": str(big),
        "size": 32,
        "text": None,
        "reason": "too-large",
        "writable": False,
    }


# ---------- PM-RELEASE-20261210-SESSION-FILE-EDIT-GATE-1（方案 A 统一可写边界） ----------


@pytest.mark.asyncio
async def test_plan_a_allows_four_scopes_and_reports_writable(
    session_dir, tmp_path_factory, monkeypatch, head
):
    """方案 A 四类合法写范围：本会话改动、派生子会话改动、会话 cwd、FRAGO_HOME/data/。"""
    from frago.server.services import file_history as fh

    frago_home = tmp_path_factory.mktemp("frago-home")
    monkeypatch.setenv("FRAGO_HOME", str(frago_home))
    head(fh.Before(text=None, reason=fh.NO_BEFORE_NOT_GIT, source=None))

    child_only_dir = tmp_path_factory.mktemp("child-repo")
    child_doc = child_only_dir / "child-output.md"
    child_doc.write_text("child v1\n", encoding="utf-8")

    cwd_doc = session_dir / "script-generated.md"
    cwd_doc.write_text("cwd v1\n", encoding="utf-8")

    data_doc = frago_home / "data" / "wechat-article-writing" / "article-v2.md"
    data_doc.parent.mkdir(parents=True)
    data_doc.write_text("data v1\n", encoding="utf-8")

    monkeypatch.setattr(
        workbench_routes.session_files,
        "session_files",
        lambda sid: [_file(str(child_doc))] if sid == "child-1" else [],
    )
    monkeypatch.setattr(
        workbench_routes,
        "_descendant_session_ids",
        lambda sid: ["child-1"] if sid == "sid-1" else [],
    )

    # 1. cwd 下脚本生成的非 touched 文件可写
    read_cwd = await workbench_routes.read_session_file("sid-1", str(cwd_doc), scope="cited")
    assert read_cwd["writable"] is True
    saved_cwd = await workbench_routes.write_session_file(
        "sid-1", workbench_routes.WriteSessionFileRequest(path=str(cwd_doc), text="cwd v2\n")
    )
    assert saved_cwd["text"] == "cwd v2\n"
    assert saved_cwd["writable"] is True
    assert cwd_doc.read_text(encoding="utf-8") == "cwd v2\n"

    # 2. FRAGO_HOME/data/ 下业务产出文件可写，且可看 diff
    read_data = await workbench_routes.read_session_file("sid-1", str(data_doc), scope="cited")
    assert read_data["writable"] is True
    saved_data = await workbench_routes.write_session_file(
        "sid-1", workbench_routes.WriteSessionFileRequest(path=str(data_doc), text="data v2\n")
    )
    assert saved_data["text"] == "data v2\n"
    assert saved_data["diff"]["source"] == fh.EDIT_BASELINE_SOURCE
    diff_data = await workbench_routes.read_session_file_diff("sid-1", str(data_doc))
    assert diff_data["source"] == fh.EDIT_BASELINE_SOURCE

    # 3. 派生子会话改动的沙箱外目录文件可写
    saved_child = await workbench_routes.write_session_file(
        "sid-1", workbench_routes.WriteSessionFileRequest(path=str(child_doc), text="child v2\n")
    )
    assert saved_child["text"] == "child v2\n"
    assert child_doc.read_text(encoding="utf-8") == "child v2\n"


@pytest.mark.asyncio
async def test_plan_a_hard_blocks_sensitive_and_internal_frago_home_even_when_cwd_is_frago_home(
    tmp_path_factory, monkeypatch, touched
):
    """硬拦截：即使会话 cwd 就是 FRAGO_HOME，非 data/ 内部配置/账本/敏感文件也必须 403 且 writable=False。"""
    frago_home = tmp_path_factory.mktemp("frago-home")
    monkeypatch.setenv("FRAGO_HOME", str(frago_home))
    monkeypatch.setattr(
        workbench_routes.record_reader,
        "get_session_directory",
        lambda sid: str(frago_home) if sid == "sid-home" else None,
    )
    touched([])

    # config.yaml 与 sessions/raw.jsonl 在 FRAGO_HOME 内部非 data/ 下：cited 可读但 writable=False，PUT 必 403
    config_file = frago_home / "config.yaml"
    config_file.write_text("version: 1\n", encoding="utf-8")
    session_raw = frago_home / "sessions" / "agy" / "raw.jsonl"
    session_raw.parent.mkdir(parents=True)
    session_raw.write_text("{}\n", encoding="utf-8")

    for internal in (config_file, session_raw):
        read_res = await workbench_routes.read_session_file("sid-home", str(internal), scope="cited")
        assert read_res["writable"] is False
        with pytest.raises(HTTPException) as err:
            await workbench_routes.write_session_file(
                "sid-home", workbench_routes.WriteSessionFileRequest(path=str(internal), text="hacked\n")
            )
        assert err.value.status_code == 403

    # 即使在 FRAGO_HOME/data/ 下，敏感文件（.env / *.key / secrets.json）依然硬拦截 403
    for rel in (".env", ".env.prod", "secrets.json", "certs/priv.key"):
        sec = frago_home / "data" / rel
        sec.parent.mkdir(parents=True, exist_ok=True)
        sec.write_text("SECRET=1\n", encoding="utf-8")
        with pytest.raises(HTTPException) as err_sec:
            await workbench_routes.write_session_file(
                "sid-home", workbench_routes.WriteSessionFileRequest(path=str(sec), text="hacked\n")
            )
        assert err_sec.value.status_code == 403
        assert sec.read_text(encoding="utf-8") == "SECRET=1\n"
