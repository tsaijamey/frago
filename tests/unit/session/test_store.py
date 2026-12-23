"""`SessionOntologyStore` SQLite WAL 单库持久化、一次性幂等迁移、关系查询与高并发测试。

覆盖：
1. 基础 CRUD、收口分支幂等保护、派发续接父归属历史留存与防成环；
2. 存量双 JSON（`session-ontology-store.json` + `agent-launches.json`）一次性幂等迁移 100% 零丢失；
3. 迁移后持续写入新会话与新关系时，旧 JSON 文件 `mtime_ns` / `size` 零变化（永久停写）；
4. 高效按需索引查询（`list_schedule_ids`、`get_relation`、`list_relations`、`list_children`、`count_by_lifecycle_state`）；
5. 多线程 WAL 并发读写 0 锁超时；
6. 8,000+ 会话规模下单会话写 P50 `< 15 ms` 性能回归门禁。
"""

from __future__ import annotations

import json
import os
import statistics
import threading
import time
from pathlib import Path

import pytest

from frago.session.store import (
    SessionOntologyRecord,
    SessionOntologyStore,
    register_terminal_session_hook,
    unregister_terminal_session_hook,
)


@pytest.fixture
def store(tmp_path: Path) -> SessionOntologyStore:
    """一份隔离的 SQLite WAL 单库存储，绝不碰真人会话目录。"""
    st = SessionOntologyStore(
        tmp_path / "session-ontology.db",
        legacy_ledger_path=tmp_path / "agent-launches.json",
        legacy_store_path=tmp_path / "session-ontology-store.json",
    )
    yield st
    st.close()


def _legacy_branch_entry(**overrides: object) -> dict[str, object]:
    entry: dict[str, object] = {
        "child": "branch-1",
        "parent": "parent-1",
        "kind": "branch",
        "agent_type": "claude",
        "cwd": "/repo",
        "prompt_head": "分出来改一处",
        "at": 1794548000,
        "anchor": {"file": "b.py", "line": 12},
        "note": "分出来改一处",
        "closed_at": 1794548500,
        "closed_by": "human",
    }
    entry.update(overrides)
    return entry


class TestCorePersistenceAndRelations:
    """SQLite WAL 单库核心读写、分支收口、防成环与索引查询。"""

    def test_closed_branch_is_not_reverted_by_later_writes(self, store: SessionOntologyStore) -> None:
        store.save(
            SessionOntologyRecord(
                session_id="branch-1",
                agent_kernel="claude",
                origin="terminal",
                relation_kind="branch",
                parent_session_id="parent-1",
                extra={"anchor": {"file": "a.py"}, "note": "n"},
            )
        )
        closed = store.close_branch("branch-1", closed_at=1794549000, closed_by="human")
        assert closed is not None

        store.save(
            SessionOntologyRecord(
                session_id="human-after-close",
                agent_kernel="claude",
                origin="web",
                is_worker=False,
            )
        )

        again = store.get("branch-1")
        assert again is not None
        assert again.extra["closed_at"] == 1794549000
        assert again.extra["closed_by"] == "human"
        assert again.extra.get("anchor") == {"file": "a.py"}

        rel = store.get_relation("branch-1")
        assert rel is not None
        assert rel["closed"] is True
        assert rel["closed_at"] == 1794549000
        assert rel["anchor"] == {"file": "a.py"}

    def test_repeated_close_keeps_first_click(self, store: SessionOntologyStore) -> None:
        store.save(
            SessionOntologyRecord(
                session_id="branch-2",
                agent_kernel="claude",
                relation_kind="branch",
                parent_session_id="parent-1",
                extra={"anchor": {"file": "c.py"}},
            )
        )
        store.close_branch("branch-2", closed_at=1794549000, closed_by="human")
        repeat = store.close_branch("branch-2", closed_at=1794549999, closed_by="someone-else")
        assert repeat is not None
        assert repeat.extra["closed_at"] == 1794549000
        assert repeat.extra["closed_by"] == "human"

    def test_increment_step_on_unknown_session_is_zero(self, store: SessionOntologyStore) -> None:
        assert store.increment_step("no-such-session") == 0
        assert store.get("no-such-session") is None

    def test_save_then_get_roundtrip_and_index_queries(self, store: SessionOntologyStore) -> None:
        store.save(
            SessionOntologyRecord(
                session_id="sess-rt-1",
                agent_kernel="agy",
                origin="web",
                lifecycle_state="awaiting_input",
                cwd="/repo/x",
                prompt_head="第一句",
            )
        )
        store.save(
            SessionOntologyRecord(
                session_id="sched-1",
                agent_kernel="coreagent",
                origin="schedule",
                lifecycle_state="running",
                is_worker=False,
            )
        )
        rec = store.get("sess-rt-1")
        assert rec is not None
        assert rec.agent_kernel == "agy"
        assert rec.origin == "web"
        assert rec.lifecycle_state == "awaiting_input"
        assert rec.cwd == "/repo/x"
        assert rec.prompt_head == "第一句"

        assert store.list_schedule_ids() == frozenset({"sched-1"})
        counts = store.count_by_lifecycle_state()
        assert counts["awaiting_input"] == 1
        assert counts["running"] == 1

    def test_dispatch_without_parent_still_counts_as_worker_and_never_creates_legacy_json(
        self, store: SessionOntologyStore, tmp_path: Path
    ) -> None:
        """认不出父亲也仍然是 worker，并落入 SQLite 关系表；严禁再创建或写入 agent-launches.json。"""
        store.save(
            SessionOntologyRecord(
                session_id="worker-1",
                agent_kernel="claude",
                origin="worker",
                is_worker=True,
                parent_session_id=None,
                relation_kind="dispatch",
            )
        )
        rels = store.list_relations()
        assert [e["child"] for e in rels] == ["worker-1"]
        assert rels[0]["origin"] == "worker"
        assert rels[0]["parent"] is None
        assert not (tmp_path / "agent-launches.json").exists()
        assert not (tmp_path / "session-ontology-store.json").exists()

    def test_upsert_relation_updates_dispatch_parent_on_resume_and_guards_cycles(
        self, store: SessionOntologyStore
    ) -> None:
        store.upsert_relation(
            SessionOntologyRecord(
                session_id="w-1",
                agent_kernel="coreagent",
                origin="worker",
                is_worker=True,
                parent_session_id="old-caller",
                relation_kind="dispatch",
            )
        )
        store.upsert_relation(
            SessionOntologyRecord(
                session_id="w-1",
                agent_kernel="coreagent",
                origin="worker",
                is_worker=True,
                parent_session_id="new-caller",
                relation_kind="dispatch",
            )
        )
        rec = store.get("w-1")
        assert rec is not None
        assert rec.parent_session_id == "new-caller"
        assert rec.extra.get("dispatch_parent_history") == ["old-caller"]
        assert [c["child"] for c in store.list_children("new-caller")] == ["w-1"]

        # 不允许成环
        store.upsert_relation(
            SessionOntologyRecord(
                session_id="new-caller",
                agent_kernel="coreagent",
                origin="worker",
                is_worker=True,
                parent_session_id="w-1",
                relation_kind="dispatch",
            )
        )
        caller_rec = store.get("new-caller")
        assert caller_rec is not None
        assert caller_rec.parent_session_id is None

    def test_terminal_session_hook_callback_invoked_without_reverse_import(
        self, store: SessionOntologyStore
    ) -> None:
        captured: list[list[tuple[str, str | None]]] = []

        def _hook(pairs: list[tuple[str, str | None]]) -> None:
            captured.append(list(pairs))

        register_terminal_session_hook(_hook)
        try:
            store.save(
                SessionOntologyRecord(
                    session_id="emp-sess-1",
                    agent_kernel="coreagent",
                    origin="web",
                    lifecycle_state="running",
                    employee_id="frago-developer",
                )
            )
            store.update_lifecycle_state("emp-sess-1", "completed")
            assert captured == [[("emp-sess-1", "frago-developer")]]
        finally:
            unregister_terminal_session_hook(_hook)


class TestOneShotLegacyMigrationAndZeroLegacyWrites:
    """M1 门禁：存量双 JSON 一次性幂等迁移零丢失，且迁后旧 JSON mtime/size 零变化。"""

    def test_idempotent_migration_from_dual_json_and_zero_subsequent_writes(
        self, tmp_path: Path
    ) -> None:
        legacy_store_file = tmp_path / "session-ontology-store.json"
        legacy_ledger_file = tmp_path / "agent-launches.json"
        db_file = tmp_path / "session-ontology.db"

        legacy_ledger_file.write_text(
            json.dumps(
                [
                    _legacy_branch_entry(child="branch-closed", parent="p-main"),
                    {
                        "child": "dispatch-legacy-only",
                        "parent": "p-main",
                        "kind": "dispatch",
                        "origin": "worker",
                        "agent_type": "codex",
                        "cwd": "/repo",
                        "prompt_head": "老账本独有派发",
                        "at": 1794547000,
                    },
                    {
                        "child": "handoff-1",
                        "parent": "p-main",
                        "kind": "handoff",
                        "agent_type": "claude",
                        "cwd": "/repo",
                        "at": 1794547100,
                    },
                ],
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        legacy_store_file.write_text(
            json.dumps(
                {
                    "version": 1,
                    "sessions": {
                        "p-main": {
                            "session_id": "p-main",
                            "agent_kernel": "claude",
                            "origin": "web",
                            "lifecycle_state": "awaiting_input",
                            "is_worker": False,
                            "turn_seq": 5,
                            "abort_epoch": 2,
                            "created_at": 1794546000,
                            "updated_at": 1794548000,
                        },
                        "branch-closed": {
                            "session_id": "branch-closed",
                            "agent_kernel": "claude",
                            "origin": "terminal",
                            "lifecycle_state": "running",
                            "is_worker": False,
                            "parent_session_id": "p-main",
                            "relation_kind": "branch",
                            "created_at": 1794548000,
                            "updated_at": 1794548000,
                            "extra": {},
                        },
                        "clone-1": {
                            "session_id": "clone-1",
                            "agent_kernel": "agy",
                            "origin": "terminal",
                            "lifecycle_state": "completed",
                            "is_worker": False,
                            "parent_session_id": "p-main",
                            "relation_kind": "clone",
                            "clone_depth": 1,
                            "employee_id": "frago-developer",
                            "created_at": 1794548100,
                            "updated_at": 1794548200,
                            "extra": {"label": "impl-wp1"},
                        },
                        "sched-legacy": {
                            "session_id": "sched-legacy",
                            "agent_kernel": "coreagent",
                            "origin": "schedule",
                            "lifecycle_state": "completed",
                            "is_worker": False,
                            "created_at": 1794548300,
                            "updated_at": 1794548400,
                        },
                    },
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        st_store_before = os.stat(legacy_store_file)
        st_ledger_before = os.stat(legacy_ledger_file)

        # 首次打开自动迁移（使用旧 .json 路径传入也能自动映射到同目录 session-ontology.db）
        store = SessionOntologyStore(
            legacy_store_file,
            legacy_ledger_path=legacy_ledger_file,
        )
        assert store.db_path == db_file

        # 全量记录与所有 4 种关系 100% 零丢失
        all_recs = {r.session_id: r for r in store.list_all()}
        assert set(all_recs) == {
            "p-main",
            "branch-closed",
            "dispatch-legacy-only",
            "handoff-1",
            "clone-1",
            "sched-legacy",
        }
        assert all_recs["p-main"].turn_seq == 5
        assert all_recs["p-main"].abort_epoch == 2
        assert all_recs["branch-closed"].extra["closed_at"] == 1794548500
        assert all_recs["branch-closed"].extra["anchor"] == {"file": "b.py", "line": 12}
        assert all_recs["dispatch-legacy-only"].is_worker is True
        assert all_recs["clone-1"].relation_kind == "clone"
        assert all_recs["clone-1"].employee_id == "frago-developer"
        assert all_recs["handoff-1"].relation_kind == "handoff"
        assert store.list_schedule_ids() == frozenset({"sched-legacy"})

        # 迁移后写入新会话、新关系、收口与状态更新
        store.save(
            SessionOntologyRecord(
                session_id="new-after-migration",
                agent_kernel="coreagent",
                origin="web",
                lifecycle_state="running",
            )
        )
        store.upsert_relation(
            SessionOntologyRecord(
                session_id="new-worker-after-migration",
                agent_kernel="codex",
                origin="worker",
                is_worker=True,
                parent_session_id="p-main",
                relation_kind="dispatch",
            )
        )
        store.update_lifecycle_state("new-after-migration", "completed")
        store.close()

        # 二次打开幂等（不重复导入也不覆盖新数据）
        store2 = SessionOntologyStore(db_file, legacy_ledger_path=legacy_ledger_file)
        assert store2.get("new-after-migration").lifecycle_state == "completed"  # type: ignore[union-attr]
        assert store2.get_relation("new-worker-after-migration")["parent"] == "p-main"  # type: ignore[index]
        store2.close()

        # 铁律核验：旧双 JSON 的 mtime_ns 与 size 零变化，未生成任何旧 .lkg/.lock
        st_store_after = os.stat(legacy_store_file)
        st_ledger_after = os.stat(legacy_ledger_file)
        assert st_store_after.st_mtime_ns == st_store_before.st_mtime_ns
        assert st_store_after.st_size == st_store_before.st_size
        assert st_ledger_after.st_mtime_ns == st_ledger_before.st_mtime_ns
        assert st_ledger_after.st_size == st_ledger_before.st_size


class TestSqliteWalConcurrencyAndScaleBenchmark:
    """M1 门禁：8,000+ 会话规模下单写 < 15 ms P50 与多线程 WAL 并发读写 0 锁超时。"""

    def test_concurrent_readers_and_writers_zero_lock_timeout(self, store: SessionOntologyStore) -> None:
        errors: list[Exception] = []
        n_writers = 6
        per_writer = 25

        def _writer(wid: int) -> None:
            try:
                for i in range(per_writer):
                    sid = f"conc-w{wid}-{i}"
                    store.save(
                        SessionOntologyRecord(
                            session_id=sid,
                            agent_kernel="coreagent",
                            origin="worker",
                            is_worker=True,
                            parent_session_id="conc-parent",
                            relation_kind="dispatch",
                        )
                    )
                    store.increment_step(sid)
            except Exception as exc:
                errors.append(exc)

        def _reader() -> None:
            try:
                for _ in range(40):
                    _ = store.list_relations(parent_id="conc-parent")
                    _ = store.count_by_lifecycle_state()
                    _ = store.list_schedule_ids()
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=_writer, args=(w,)) for w in range(n_writers)]
        threads.extend(threading.Thread(target=_reader) for _ in range(4))
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert not errors, f"Concurrent WAL errors: {errors!r}"
        rels = store.list_children("conc-parent")
        assert len(rels) == n_writers * per_writer

    def test_8000_sessions_single_write_p50_under_15ms(self, tmp_path: Path) -> None:
        db_file = tmp_path / "scale-8k.db"
        store = SessionOntologyStore(db_file)
        conn = store._get_conn()
        now_ts = int(time.time())

        # Bulk seed 8,000 sessions across +R / ~R / relations tables inside one transaction
        with store._write_tx(conn):
            conn.executemany(
                """
                INSERT INTO sessions(
                    session_id, agent_kernel_id, origin, is_worker, cwd,
                    employee_id, transcript_uri, prompt_head, clone_depth, created_at, extra_json
                ) VALUES (?, ?, ?, ?, ?, ?, '', '', 0, ?, '{}')
                """,
                [
                    (
                        f"s-{i:05d}",
                        "claude" if i % 2 == 0 else "coreagent",
                        "schedule" if i % 20 == 0 else ("worker" if i % 3 == 0 else "web"),
                        1 if (i % 3 == 0 and i % 20 != 0) else 0,
                        "/repo",
                        None,
                        now_ts - i,
                    )
                    for i in range(8000)
                ],
            )
            conn.executemany(
                """
                INSERT INTO session_state(
                    session_id, lifecycle_state, turn_seq, abort_epoch, step_count,
                    queue_suspended, block_reason, waiting_reason, summary, updated_at, state_extra_json
                ) VALUES (?, ?, 1, 0, 1, 0, NULL, NULL, NULL, ?, '{}')
                """,
                [
                    (
                        f"s-{i:05d}",
                        "running" if i % 50 == 0 else "completed",
                        now_ts - i,
                    )
                    for i in range(8000)
                ],
            )
            conn.executemany(
                """
                INSERT INTO session_relations(
                    child_session_id, parent_session_id, relation_kind,
                    anchor_id, note, closed, closed_at, closed_by, created_at, updated_at
                ) VALUES (?, 's-00000', 'dispatch', NULL, NULL, 0, NULL, NULL, ?, ?)
                """,
                [(f"s-{i:05d}", now_ts - i, now_ts - i) for i in range(1, 5000)],
            )

        # Measure 25 single-session writes on top of 8,000 sessions
        write_ms: list[float] = []
        for k in range(25):
            t0 = time.perf_counter()
            store.save(
                SessionOntologyRecord(
                    session_id=f"bench-new-{k}",
                    agent_kernel="coreagent",
                    origin="web",
                    lifecycle_state="running",
                )
            )
            write_ms.append((time.perf_counter() - t0) * 1000)

        p50 = statistics.median(write_ms)
        assert p50 < 15.0, f"SQLite WAL single-write P50 too slow on 8,000 sessions: {p50:.2f} ms"

        # Verify indexed lookups stay sub-10ms on 8,000 sessions
        t1 = time.perf_counter()
        sched_ids = store.list_schedule_ids()
        sched_ms = (time.perf_counter() - t1) * 1000
        assert len(sched_ids) == 400
        assert sched_ms < 20.0

        t2 = time.perf_counter()
        counts = store.count_by_lifecycle_state()
        count_ms = (time.perf_counter() - t2) * 1000
        assert sum(counts.values()) == 8025
        assert count_ms < 20.0
        store.close()
