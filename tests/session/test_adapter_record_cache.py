"""全引擎会话记录热缓存与路径/家族查找缓存单测。"""

from __future__ import annotations

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from frago.session import agy_store, record_reader
from frago.session.adapters import (
    agy_records,
    claude_code_records,
    codex_records,
    opencode_records,
)
from frago.session.adapters.record_cache import (
    RecordListCache,
    clear_all_record_caches,
    evict_all_expired,
)


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


# ── RecordListCache 单元测试 ──────────────────────────────────────────
class TestRecordListCache:
    def test_hit_miss_and_fingerprint_invalidation(self) -> None:
        clock = _FakeClock()
        cache: RecordListCache[str] = RecordListCache(
            max_entries=4, ttl_seconds=60.0, register=False, clock=clock
        )

        assert cache.get("s1", ("fp", 1)) is None
        assert cache.stats()["misses"] == 1
        assert cache.stats()["hits"] == 0

        cache.put("s1", ("fp", 1), ["r1", "r2"])
        assert cache.get("s1", ("fp", 1)) == ["r1", "r2"]
        assert cache.stats() == {"entries": 1, "hits": 1, "misses": 1, "max_entries": 4}

        # 指纹变化后立即失效
        assert cache.get("s1", ("fp", 2)) is None
        assert cache.stats()["entries"] == 0
        assert cache.stats()["misses"] == 2

    def test_none_fingerprint_never_cached(self) -> None:
        cache: RecordListCache[str] = RecordListCache(max_entries=4, register=False)
        cache.put("s1", None, ["r1"])
        assert len(cache) == 0
        assert cache.get("s1", None) is None
        assert cache.stats()["entries"] == 0
        assert cache.stats()["hits"] == 0

    def test_lru_eviction(self) -> None:
        clock = _FakeClock()
        cache: RecordListCache[str] = RecordListCache(
            max_entries=2, ttl_seconds=60.0, register=False, clock=clock
        )

        cache.put("a", 1, ["ra"])
        cache.put("b", 1, ["rb"])
        # 访问 a 使其成为最近使用，b 变为最旧
        assert cache.get("a", 1) == ["ra"]

        cache.put("c", 1, ["rc"])
        assert len(cache) == 2
        assert cache.get("b", 1) is None
        assert cache.get("a", 1) == ["ra"]
        assert cache.get("c", 1) == ["rc"]

    def test_ttl_expiry_refresh_and_evict_expired(self) -> None:
        clock = _FakeClock()
        cache: RecordListCache[str] = RecordListCache(
            max_entries=4, ttl_seconds=10.0, register=False, clock=clock
        )

        cache.put("a", 1, ["ra"])
        cache.put("b", 1, ["rb"])

        # 6 秒后只访问 a，刷新 a 的访问时间
        clock.advance(6.0)
        assert cache.get("a", 1) == ["ra"]

        # 再过 5 秒：a 距上次命中仅 5 秒未过期，b 距写入 11 秒已过期
        clock.advance(5.0)
        assert cache.evict_expired() == 1
        assert len(cache) == 1
        assert cache.get("b", 1) is None
        assert cache.get("a", 1) == ["ra"]

        # 再过 10 秒：a 在 get 时自然过期并淘汰
        clock.advance(10.0)
        assert cache.get("a", 1) is None
        assert len(cache) == 0

    def test_module_level_clear_and_evict_all(self) -> None:
        clock = _FakeClock()
        c1: RecordListCache[str] = RecordListCache(
            max_entries=4, ttl_seconds=5.0, name="t1", clock=clock
        )
        c2: RecordListCache[str] = RecordListCache(
            max_entries=4, ttl_seconds=5.0, name="t2", clock=clock
        )
        c1.put("k1", 1, ["v1"])
        c2.put("k2", 1, ["v2"])

        clock.advance(6.0)
        evicted = evict_all_expired()
        assert evicted >= 2
        assert len(c1) == 0
        assert len(c2) == 0

        c1.put("k1", 2, ["v1"])
        c2.put("k2", 2, ["v2"])
        clear_all_record_caches()
        assert len(c1) == 0
        assert len(c2) == 0

    def test_thread_safety_under_concurrent_access(self) -> None:
        cache: RecordListCache[int] = RecordListCache(
            max_entries=16, ttl_seconds=60.0, register=False
        )

        def _worker(tid: int) -> None:
            for i in range(100):
                key = f"s-{(tid + i) % 24}"
                fp = i // 5
                cache.put(key, fp, [tid, i])
                val = cache.get(key, fp)
                if val is not None:
                    assert isinstance(val, list)
                    assert len(val) == 2
                if i % 25 == 0:
                    cache.evict_expired()

        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = [pool.submit(_worker, tid) for tid in range(8)]
            for fut in futures:
                fut.result()

        assert len(cache) <= 16


# ── 四家适配器分页缓存与指纹失效测试 ──────────────────────────────────
def test_agy_adapter_caches_across_pages_and_invalidates_on_file_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app_dir = tmp_path / "agy-app"
    app_dir.mkdir()
    monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(app_dir))
    agy_records.clear_cache()

    sid = "481b5141-cdf9-4a3a-aeea-535dfa1c0df0"
    main_path = agy_store.transcript_path(sid)
    main_path.parent.mkdir(parents=True, exist_ok=True)
    rows = [
        {
            "step_index": 0,
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "status": "DONE",
            "created_at": "2026-10-13T11:42:52Z",
            "content": "<USER_REQUEST>第一句</USER_REQUEST>",
        },
        {
            "step_index": 1,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "2026-10-13T11:42:55Z",
            "content": "第一条回复",
        },
    ]
    main_path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    calls = 0
    orig_walk = agy_records._walk

    def _counting_walk(session_id: str):
        nonlocal calls
        calls += 1
        return orig_walk(session_id)

    monkeypatch.setattr(agy_records, "_walk", _counting_walk)

    adapter = agy_records.AgyRecordAdapter()
    page_tail = adapter.to_unified(sid, after=0, limit=1, tail=True)
    page_head = adapter.to_unified(sid, after=0, limit=1, tail=False)
    page_next = adapter.to_unified(sid, after=1, limit=5, tail=False)

    assert len(page_tail) == 1
    assert len(page_head) == 1
    assert len(page_next) == 1
    assert calls == 1

    # 追加 transcript_full.jsonl（任一文件变化即失效）
    full_path = agy_store.full_transcript_path(sid)
    rows.append(
        {
            "step_index": 2,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "2026-10-13T11:42:59Z",
            "content": "第二条回复",
        }
    )
    full_path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    updated = adapter.to_unified(sid, after=0, limit=10, tail=False)
    assert len(updated) == 3
    assert calls == 2


def test_codex_adapter_caches_across_pages_and_invalidates_on_file_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    codex_home = tmp_path / "codex-home"
    day_dir = codex_home / "sessions" / "2026" / "11" / "30"
    day_dir.mkdir(parents=True)
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    codex_records.clear_cache()

    sid = "01a01a8f-df1f-72d2-8074-97a6a8fec9e0"
    rollout = day_dir / f"rollout-2026-11-30T10-00-00-{sid}.jsonl"
    rows = [
        {
            "timestamp": "2026-11-30T10:00:00.000Z",
            "type": "session_meta",
            "payload": {"session_id": sid, "id": sid, "cwd": "/repo"},
        },
        {
            "timestamp": "2026-11-30T10:00:01.000Z",
            "type": "event_msg",
            "payload": {"type": "user_message", "message": "你好"},
        },
        {
            "timestamp": "2026-11-30T10:00:02.000Z",
            "type": "response_item",
            "payload": {
                "type": "message",
                "id": "m1",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "收到"}],
            },
        },
    ]
    rollout.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    calls = 0
    orig_raw_lines = codex_records._raw_lines

    def _counting_raw_lines(session_id: str) -> list[str]:
        nonlocal calls
        calls += 1
        return orig_raw_lines(session_id)

    monkeypatch.setattr(codex_records, "_raw_lines", _counting_raw_lines)

    adapter = codex_records.CodexRecordAdapter()
    p1 = adapter.to_unified(sid, after=0, limit=2, tail=True)
    p2 = adapter.to_unified(sid, after=0, limit=2, tail=False)
    p3 = adapter.to_unified(sid, after=2, limit=5, tail=False)

    assert len(p1) == 2
    assert len(p2) == 2
    assert len(p3) == 1
    assert calls == 1

    # 追加一条新记录后重新解析
    rows.append(
        {
            "timestamp": "2026-11-30T10:00:05.000Z",
            "type": "response_item",
            "payload": {
                "type": "message",
                "id": "m2",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "第二条"}],
            },
        }
    )
    rollout.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    updated = adapter.to_unified(sid, after=0, limit=10, tail=False)
    assert len(updated) == 4
    assert calls == 2


def test_opencode_adapter_caches_across_pages_and_invalidates_on_db_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "opencode.db"
    monkeypatch.setenv("FRAGO_OPENCODE_DB", str(db_path))
    opencode_records.clear_cache()

    sid = "ses_cachetest000000000000001"
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE session (
                id text PRIMARY KEY, directory text NOT NULL,
                title text NOT NULL DEFAULT '', parent_id text,
                time_created integer NOT NULL, time_updated integer NOT NULL DEFAULT 0
            );
            CREATE TABLE message (
                id text PRIMARY KEY, session_id text NOT NULL,
                time_created integer NOT NULL, data text NOT NULL
            );
            CREATE TABLE part (
                id text PRIMARY KEY, message_id text NOT NULL, session_id text NOT NULL,
                time_created integer NOT NULL, time_updated integer NOT NULL DEFAULT 0,
                data text NOT NULL
            );
            CREATE TABLE session_message (
                id text PRIMARY KEY, session_id text NOT NULL, type text NOT NULL,
                seq integer NOT NULL, time_created integer NOT NULL, data text NOT NULL
            );
            """
        )
        conn.execute(
            "INSERT INTO session VALUES (?, '/repo', 'T', NULL, 1000, 1000)",
            (sid,),
        )
        conn.execute(
            "INSERT INTO message VALUES ('msg_1', ?, 1001, ?)",
            (sid, json.dumps({"role": "user", "time": {"created": 1001}})),
        )
        conn.execute(
            "INSERT INTO part VALUES ('prt_1', 'msg_1', ?, 1001, 1001, ?)",
            (sid, json.dumps({"type": "text", "text": "hello"})),
        )
        conn.execute(
            "INSERT INTO message VALUES ('msg_2', ?, 1002, ?)",
            (sid, json.dumps({"role": "assistant", "time": {"created": 1002}})),
        )
        conn.execute(
            "INSERT INTO part VALUES ('prt_2', 'msg_2', ?, 1002, 1002, ?)",
            (sid, json.dumps({"type": "text", "text": "world"})),
        )
        conn.commit()
    finally:
        conn.close()

    calls = 0
    orig_read_envelopes = opencode_records._read_envelopes

    def _counting_envelopes(session_id: str):
        nonlocal calls
        calls += 1
        return orig_read_envelopes(session_id)

    monkeypatch.setattr(opencode_records, "_read_envelopes", _counting_envelopes)

    adapter = opencode_records.OpencodeRecordAdapter()
    p1 = adapter.to_unified(sid, after=0, limit=1, tail=True)
    p2 = adapter.to_unified(sid, after=0, limit=1, tail=False)
    p3 = adapter.to_unified(sid, after=1, limit=5, tail=False)

    assert len(p1) == 1
    assert len(p2) == 1
    assert len(p3) == 1
    assert calls == 1

    # DB 新增一条 part 后指纹变化，缓存失效重算
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO part VALUES ('prt_3', 'msg_2', ?, 1003, 1003, ?)",
            (sid, json.dumps({"type": "text", "text": "more"})),
        )
        conn.commit()
    finally:
        conn.close()

    updated = adapter.to_unified(sid, after=0, limit=10, tail=False)
    assert len(updated) == 3
    assert calls == 2


def test_claude_code_adapter_caches_across_pages_and_invalidates_on_file_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claude_code_records.clear_cache()
    root = tmp_path / "projects"
    proj = root / "-repo"
    proj.mkdir(parents=True)

    sid = "11111111-1111-1111-1111-111111111111"
    jsonl = proj / f"{sid}.jsonl"
    rows = [
        {
            "type": "user",
            "uuid": "u1",
            "timestamp": "2026-11-30T10:00:00Z",
            "message": {"role": "user", "content": "问题一"},
        },
        {
            "type": "assistant",
            "uuid": "a1",
            "timestamp": "2026-11-30T10:00:01Z",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "回答一"}],
            },
        },
    ]
    jsonl.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    calls = 0
    orig_read_rows = claude_code_records._read_rows

    def _counting_read_rows(path: Path):
        nonlocal calls
        calls += 1
        return orig_read_rows(path)

    monkeypatch.setattr(claude_code_records, "_read_rows", _counting_read_rows)

    adapter = claude_code_records.ClaudeCodeRecordAdapter(root=root)
    p1 = adapter.to_unified(sid, after=0, limit=1, tail=True)
    p2 = adapter.to_unified(sid, after=0, limit=1, tail=False)
    p3 = adapter.to_unified(sid, after=1, limit=5, tail=False)

    assert len(p1) == 1
    assert len(p2) == 1
    assert len(p3) == 1
    assert calls == 1

    # 追加一行后重新解析
    rows.append(
        {
            "type": "assistant",
            "uuid": "a2",
            "timestamp": "2026-11-30T10:00:02Z",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "回答二"}],
            },
        }
    )
    jsonl.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    updated = adapter.to_unified(sid, after=0, limit=10, tail=False)
    assert len(updated) == 3
    assert calls == 2


# ── find_session_file 路径缓存测试 ────────────────────────────────────
def test_find_session_file_caches_hit_invalidates_on_delete_and_never_caches_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claude_code_records.clear_cache()
    root = tmp_path / "projects"
    proj_a = root / "-proj-a"
    proj_b = root / "-proj-b"
    proj_a.mkdir(parents=True)
    proj_b.mkdir(parents=True)

    sid = "22222222-2222-2222-2222-222222222222"

    glob_calls = 0
    orig_glob = Path.glob

    def _counting_glob(self: Path, pattern: str):
        nonlocal glob_calls
        if self == root:
            glob_calls += 1
        return orig_glob(self, pattern)

    monkeypatch.setattr(Path, "glob", _counting_glob)

    # 1. 文件不存在时不负缓存
    assert claude_code_records.find_session_file(sid, root=root) is None
    assert glob_calls == 1

    # 刚落盘立即可找到
    file_a = proj_a / f"{sid}.jsonl"
    file_a.write_text("{}\n", encoding="utf-8")
    assert claude_code_records.find_session_file(sid, root=root) == file_a
    assert glob_calls == 2

    # 2. 命中路径缓存，不再触发 glob
    assert claude_code_records.find_session_file(sid, root=root) == file_a
    assert claude_code_records.find_session_file(sid, root=root) == file_a
    assert glob_calls == 2

    # 3. 文件删除后缓存自动失效并重扫
    file_a.unlink()
    assert claude_code_records.find_session_file(sid, root=root) is None
    assert glob_calls == 3

    # 落盘到另一个项目目录时可重新发现并缓存
    file_b = proj_b / f"{sid}.jsonl"
    file_b.write_text("{}\n", encoding="utf-8")
    assert claude_code_records.find_session_file(sid, root=root) == file_b
    assert glob_calls == 4
    assert claude_code_records.find_session_file(sid, root=root) == file_b
    assert glob_calls == 4

    # 4. clear_cache 一并清理路径缓存
    claude_code_records.clear_cache()
    assert claude_code_records.find_session_file(sid, root=root) == file_b
    assert glob_calls == 5


# ── detect_family 家族缓存测试 ────────────────────────────────────────
def test_detect_family_caches_explicit_and_does_not_negatively_cache_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record_reader.clear_family_cache()

    codex_sid = "33333333-3333-3333-3333-333333333333"
    new_agy_sid = "44444444-4444-4444-4444-444444444444"
    agy_exists = False

    codex_probes = 0
    core_probes = 0
    agy_probes = 0

    def _is_codex(sid: str) -> bool:
        nonlocal codex_probes
        codex_probes += 1
        return sid == codex_sid

    def _is_core(_sid: str) -> bool:
        nonlocal core_probes
        core_probes += 1
        return False

    def _is_agy(sid: str) -> bool:
        nonlocal agy_probes
        agy_probes += 1
        return agy_exists and sid == new_agy_sid

    monkeypatch.setattr(record_reader, "_is_codex_session", _is_codex)
    monkeypatch.setattr(record_reader, "_is_coreagent_session", _is_core)
    monkeypatch.setattr(record_reader, "_is_agy_session", _is_agy)

    # 明确查到的 codex 会话命中缓存，不再探盘
    assert record_reader.detect_family(codex_sid) == "codex"
    assert record_reader.detect_family(codex_sid) == "codex"
    assert codex_probes == 1

    # 未落盘时退回 claude-code，不做负缓存
    assert record_reader.detect_family(new_agy_sid) == "claude-code"
    assert codex_probes == 2
    assert core_probes == 1
    assert agy_probes == 1

    # agy 会话随后落盘，立刻可识别并缓存
    agy_exists = True
    assert record_reader.detect_family(new_agy_sid) == "agy"
    assert agy_probes == 2
    assert record_reader.detect_family(new_agy_sid) == "agy"
    assert agy_probes == 2

    # clear_family_cache 清空后再次探盘
    record_reader.clear_family_cache()
    assert record_reader.detect_family(codex_sid) == "codex"
    assert codex_probes == 4
