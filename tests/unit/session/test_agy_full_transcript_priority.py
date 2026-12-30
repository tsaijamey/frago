"""AGY 完整版转录（transcript_full.jsonl）优先读取全链路回归测试。

覆盖因误读精简版 ``transcript.jsonl`` 导致长回复、工具参数、用户输入或系统通知被截断为
``<truncated N bytes>`` 的全部链路：
1. ``agy_store`` 单一真源（``display_transcript_path`` / ``find_session_file`` / ``latest_turn`` /
   ``prefer_full_transcript_path`` / ``find_transcript_by_handle``）；
2. ``AgySessionAdapter`` 与渠道转发器 ``watcher.eval_conv_transcript`` / ``watch_poll``；
3. ``agy.py`` 驱动（``transcript_path_for`` / ``AgyTranscriptSource`` 首写窗口平滑升级不重不漏）；
4. ``agy_records.review_context`` / ``detect_employee_id``（hook 传入 ``transcript.jsonl`` 时自动升级）；
5. ``agy_sync.sync_agy_session``（优先备份完整版并自动修复既有含 ``truncated_fields`` 的旧冷备）；
6. ``search.search_backup``（优先选 ``transcript_full.jsonl`` 产出未截断片段）；
7. ``tmux_sessions_service._resolve_record_file`` 与 ``schedule_executor._count_agy_steps_and_tools``。
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from frago.agent_driver.drivers import agy as agy_driver
from frago.server.services import schedule_executor, tmux_sessions_service
from frago.server.services.primary import watcher
from frago.session import agy_store, agy_sync, search
from frago.session.adapters import agy_records
from frago.session.adapters.kernel_adapters import AgySessionAdapter

CID = "c3f617cc-21eb-4ee4-b2bc-34913c26856d"


@pytest.fixture()
def agy_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "antigravity-cli"
    (root / "brain").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(root))
    monkeypatch.setattr(agy_store, "BINDINGS_PATH", tmp_path / "agy-sessions.json")
    agy_store.clear_poll_caches()
    agy_records.clear_cache()
    return root


def _write_jsonl(path: Path, rows: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows),
        encoding="utf-8",
    )
    return path


def _user_row(step: int, content: str, *, truncated: bool = False) -> dict:
    row = {
        "step_index": step,
        "source": "USER_EXPLICIT",
        "type": "USER_INPUT",
        "status": "DONE",
        "created_at": "2026-12-30T03:20:00Z",
        "content": content,
    }
    if truncated:
        row["truncated_fields"] = ["content"]
    return row


def _planner_row(
    step: int,
    content: str,
    *,
    truncated_fields: list[str] | None = None,
    tool_calls: list[dict] | None = None,
) -> dict:
    row: dict = {
        "step_index": step,
        "source": "MODEL",
        "type": "PLANNER_RESPONSE",
        "status": "DONE",
        "created_at": "2026-12-30T03:21:00Z",
        "model": "gemini-4-neon-xhigh",
        "content": content,
    }
    if truncated_fields:
        row["truncated_fields"] = truncated_fields
    if tool_calls:
        row["tool_calls"] = tool_calls
    return row


def test_latest_turn_and_adapter_prefer_full_over_truncated(agy_env: Path) -> None:
    """复现 c3f617cc 现场：主账含 <truncated 2076 bytes>，完整版保留 6 条完整正文。"""
    full_reply = "\n\n".join(f"### APEXP-540{i}\n完整回复第 {i} 项内容" for i in range(1, 7))
    clipped_reply = "### APEXP-5401\n完整回复第 1 项内容\n<truncated 2076 bytes>\n### APEXP-5406\n完整回复第 6 项内容"

    _write_jsonl(
        agy_store.transcript_path(CID),
        [
            _user_row(0, "<USER_REQUEST>整理 6 张卡的评论稿</USER_REQUEST>"),
            _planner_row(1, clipped_reply, truncated_fields=["content"]),
        ],
    )
    _write_jsonl(
        agy_store.full_transcript_path(CID),
        [
            _user_row(0, "<USER_REQUEST>整理 6 张卡的评论稿</USER_REQUEST>"),
            _planner_row(1, full_reply),
        ],
    )

    assert agy_store.display_transcript_path(CID) == agy_store.full_transcript_path(CID)
    assert agy_store.find_session_file(CID) == agy_store.full_transcript_path(CID)

    turn = agy_store.latest_turn(CID)
    assert turn is not None
    assert turn.done is True
    assert "<truncated" not in turn.text
    for i in range(1, 7):
        assert f"APEXP-540{i}" in turn.text

    adapter = AgySessionAdapter()
    assert adapter.locate_transcript(CID) == agy_store.full_transcript_path(CID)
    verdict = adapter.probe_turn_completion(CID)
    assert verdict.done is True
    assert verdict.final_text == full_reply
    assert "<truncated" not in verdict.final_text


def test_display_and_find_fallback_when_full_missing_or_empty(agy_env: Path) -> None:
    """完整版缺失或刚创建为 0 字节时安全退回 transcript.jsonl，不阻断读写。"""
    main_path = _write_jsonl(
        agy_store.transcript_path(CID),
        [
            _user_row(0, "<USER_REQUEST>你好</USER_REQUEST>"),
            _planner_row(1, "兜底回复"),
        ],
    )

    # 1. 完整版不存在 -> 退回主账
    assert agy_store.display_transcript_path(CID) == main_path
    assert agy_store.find_session_file(CID) == main_path
    turn = agy_store.latest_turn(CID)
    assert turn is not None and turn.done is True and turn.text == "兜底回复"

    # 2. 完整版刚建空文件（0B）-> 仍退回非空主账
    full_path = agy_store.full_transcript_path(CID)
    full_path.write_text("", encoding="utf-8")
    assert agy_store.display_transcript_path(CID) == main_path
    assert agy_store.find_session_file(CID) == main_path

    # 3. 完整版写入内容后 -> 立即切换为完整版
    _write_jsonl(
        full_path,
        [
            _user_row(0, "<USER_REQUEST>你好</USER_REQUEST>"),
            _planner_row(1, "完整版新回复"),
        ],
    )
    assert agy_store.display_transcript_path(CID) == full_path
    assert agy_store.find_session_file(CID) == full_path
    turn2 = agy_store.latest_turn(CID)
    assert turn2 is not None and turn2.text == "完整版新回复"


def test_channel_watcher_delivers_untruncated_agy_reply(
    agy_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """飞书/渠道转发器 watcher.eval_conv_transcript 与 watch_poll 读取并投递完整未截断终答。"""
    full_reply = "\n".join(f"条目 {i}: 详细分析内容" for i in range(1, 7))
    clipped_reply = "条目 1: 详细分析内容\n<truncated 1024 bytes>\n条目 6: 详细分析内容"

    _write_jsonl(
        agy_store.transcript_path(CID),
        [
            _user_row(0, "<USER_REQUEST>给我 6 条</USER_REQUEST>"),
            _planner_row(1, clipped_reply, truncated_fields=["content"]),
        ],
    )
    _write_jsonl(
        agy_store.full_transcript_path(CID),
        [
            _user_row(0, "<USER_REQUEST>给我 6 条</USER_REQUEST>"),
            _planner_row(1, full_reply),
        ],
    )

    conv_key = "feishu:chat-1"
    svc = SimpleNamespace(_conv_session_meta={conv_key: {"agent_kernel": "agy", "cwd": "/tmp"}})
    monkeypatch.setattr(
        "frago.server.services.routing.channel_route_resolver.session_id_for_conv_kernel",
        lambda *_args, **_kwargs: CID,
    )

    tc = watcher.eval_conv_transcript(svc, conv_key)
    assert tc is not None
    assert tc.done is True
    assert tc.final_text == full_reply
    assert "<truncated" not in tc.final_text

    mtime, polled = watcher.watch_poll(svc, conv_key, since_mtime=None)
    assert mtime is not None
    assert polled is not None
    assert polled.done is True
    assert polled.final_text == full_reply


def test_agy_transcript_source_streams_full_and_upgrades_without_duplicates(
    agy_env: Path,
) -> None:
    """AgyTranscriptSource 优先流式读取完整版，并在首写窗口平滑升级且不重复发射旧行。"""
    session = SimpleNamespace(
        session_id=CID,
        native_session_id=True,
        cwd="/tmp",
    )

    # 模拟首写微秒窗口：仅 transcript.jsonl 落盘第 0 行
    main_path = _write_jsonl(
        agy_store.transcript_path(CID),
        [_user_row(0, "<USER_REQUEST>第一轮</USER_REQUEST>")],
    )
    src = agy_driver.AgyTranscriptSource(session)  # type: ignore[arg-type]
    src.seek_to_end()
    assert src.path == main_path
    assert src.poll_once() == []

    # 随后第 1 行在主账被截断、完整版同步落盘两行（未截断）
    clipped_reply = "开头\n<truncated 999 bytes>\n结尾"
    full_reply = "开头\n这是完整未截断的中段内容\n结尾"
    _write_jsonl(
        main_path,
        [
            _user_row(0, "<USER_REQUEST>第一轮</USER_REQUEST>"),
            _planner_row(1, clipped_reply, truncated_fields=["content"]),
        ],
    )
    full_path = _write_jsonl(
        agy_store.full_transcript_path(CID),
        [
            _user_row(0, "<USER_REQUEST>第一轮</USER_REQUEST>"),
            _planner_row(1, full_reply),
        ],
    )

    records = src.poll_once()
    assert src.path == full_path
    # 不重发已被 seek_to_end 跳过的第 0 行，只发射新增的第 1 行完整回复
    assert len(records) == 1
    assert records[0].content_text == full_reply
    assert "<truncated" not in (records[0].content_text or "")
    # 再轮询无重复
    assert src.poll_once() == []


def test_review_context_and_employee_id_upgrade_hook_transcript_path(agy_env: Path) -> None:
    """AGY hook 传入 transcript.jsonl 时，review_context 与 detect_employee_id 自动升级读完整版。"""
    main_path = _write_jsonl(
        agy_store.transcript_path(CID),
        [
            _user_row(0, "<USER_REQUEST>前文<truncated 500 bytes></USER_REQUEST>", truncated=True),
            _planner_row(1, "旧答<truncated 800 bytes>", truncated_fields=["content"]),
            _user_row(2, "<USER_REQUEST>本轮<truncated 400 bytes></USER_REQUEST>", truncated=True),
        ],
    )
    _write_jsonl(
        agy_store.full_transcript_path(CID),
        [
            _user_row(
                0,
                '<USER_REQUEST><frago-employee id="frago-developer">岗位</frago-employee>完整首问</USER_REQUEST>',
            ),
            _planner_row(1, "完整旧答"),
            _user_row(2, "<USER_REQUEST>完整本轮提问细节</USER_REQUEST>"),
        ],
    )

    assert agy_records.detect_employee_id(str(main_path), CID) == "frago-developer"
    prompt, recent, should_review = agy_records.review_context(str(main_path), CID)
    assert should_review is True
    assert prompt is not None and "完整本轮提问细节" in prompt
    assert "<truncated" not in prompt
    assert recent is not None and "完整旧答" in recent
    assert "<truncated" not in recent


def test_find_transcript_by_handle_recovers_handle_from_full(agy_env: Path) -> None:
    """主账截断长 USER_INPUT 丢失把手时，find_transcript_by_handle 通过完整版精准命中。"""
    handle = "emp-handle-99887766"
    _write_jsonl(
        agy_store.transcript_path(CID),
        [_user_row(0, "<USER_REQUEST>很长前缀<truncated 3000 bytes></USER_REQUEST>", truncated=True)],
    )
    _write_jsonl(
        agy_store.full_transcript_path(CID),
        [
            _user_row(
                0,
                f"<USER_REQUEST>前缀 /tmp/prompt-{handle}-1798601328-1.md 后缀</USER_REQUEST>",
            )
        ],
    )

    found = agy_store.find_transcript_by_handle(handle)
    assert found == CID


def test_agy_sync_backs_up_full_and_repairs_old_truncated_backup(
    agy_env: Path, mock_home: Path
) -> None:
    """agy_sync 优先备份 transcript_full.jsonl，并自动重写含 truncated_fields 的旧 raw.jsonl。"""
    conn = sqlite3.connect(agy_env / "conversation_summaries.db")
    conn.execute(
        "CREATE TABLE conversation_summaries ("
        "conversation_id text, title text, preview text, step_count integer,"
        " last_modified_time datetime, workspace_uris text, last_user_input_time datetime)"
    )
    conn.execute(
        "INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?)",
        (
            CID,
            "t",
            "p",
            2,
            "2026-12-30 03:21:00+00:00",
            json.dumps(["file:///tmp"]),
            "2026-12-30 03:20:00+00:00",
        ),
    )
    conn.commit()
    conn.close()

    clipped_rows = [
        _user_row(0, "<USER_REQUEST>问</USER_REQUEST>"),
        _planner_row(1, "前<truncated 500 bytes>后", truncated_fields=["content"]),
    ]
    full_rows = [
        _user_row(0, "<USER_REQUEST>问</USER_REQUEST>"),
        _planner_row(1, "前完整中段后"),
    ]
    _write_jsonl(agy_store.transcript_path(CID), clipped_rows)

    # 先模拟历史版本从截断版同步出 raw.jsonl
    res1 = agy_sync.sync_agy_sessions()
    assert res1.synced == 1
    backup = agy_sync.raw_backup_path(CID)
    assert "truncated_fields" in backup.read_text(encoding="utf-8")

    # 现在完整版存在：同总行数下检测到旧冷备含 truncated_fields，自动整份修复重写
    _write_jsonl(agy_store.full_transcript_path(CID), full_rows)
    res2 = agy_sync.sync_agy_sessions(since_mtime_cache={})
    assert res2.updated == 1
    repaired_text = backup.read_text(encoding="utf-8")
    assert "前完整中段后" in repaired_text
    assert "<truncated" not in repaired_text
    assert "truncated_fields" not in repaired_text

    # 再次同步保持幂等不重写
    res3 = agy_sync.sync_agy_sessions(since_mtime_cache={})
    assert (res3.synced, res3.updated, res3.skipped) == (0, 0, 1)


def test_search_and_service_helpers_prefer_full_transcript(
    agy_env: Path, tmp_path: Path
) -> None:
    """全文检索优先选中 transcript_full.jsonl；服务探测与步数统计同步读完整版。"""
    unique_mid = "UNIQUE_FULL_MIDDLE_TOKEN_20261230"
    _write_jsonl(
        agy_store.transcript_path(CID),
        [
            _user_row(0, "<USER_REQUEST>检索测试</USER_REQUEST>"),
            _planner_row(1, "共用锚词 <truncated 999 bytes>", truncated_fields=["content"]),
        ],
    )
    full_path = _write_jsonl(
        agy_store.full_transcript_path(CID),
        [
            _user_row(0, "<USER_REQUEST>检索测试</USER_REQUEST>"),
            _planner_row(1, f"共用锚词 {unique_mid} 尾部"),
        ],
    )

    assert tmux_sessions_service._resolve_record_file(CID) == full_path
    assert schedule_executor._count_agy_steps_and_tools(CID) == (1, 0)

    # 两份文件都命中共用锚词时，primary 优先返回 transcript_full.jsonl 且片段无截断
    empty_backup = tmp_path / "empty-backup"
    empty_backup.mkdir()
    hits, _scanned, _warnings = search.search_backup(
        ["共用锚词"],
        root=empty_backup,
        agy_root=agy_store.brain_root(),
        include_native=True,
    )
    assert len(hits) == 1
    assert hits[0].location == str(full_path)
    assert any(unique_mid in s.text for s in hits[0].snippets)
    assert all("<truncated" not in s.text for s in hits[0].snippets)
