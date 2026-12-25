"""WP-B regression & performance gate tests (G3 & G4):
- Schema v3 indexes eliminating `USE TEMP B-TREE FOR ORDER BY` at 8,500+ scale (G3)
- `store_meta['relations_version']` OntoClean +R/~R isolation & 100% `load_origin_index`
  cache hit rate across 50 volatile `session_state` writes (G3)
- `SessionStream._observed_origin()` & `OpencodeStream._observed_origin()` O(1) PK lookup
  without `load_origin_index()` (< 1 ms) (G3)
- `async_dispatch` incremental bucket reuse for 4,000+ JSON files (< 15 ms) (G4)
- `agy_cards` single-stat propagation + cold >24h stat skip for 3,000+ sessions (< 40 ms) (G4)
- Single-pass `onto_svc.list_sessions()` in workbench row collection (2x -> 1x)
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import time
from pathlib import Path

import pytest

from frago.session import (
    agy_store,
    async_dispatch,
    record_reader,
    session_index,
    session_origin,
)
from frago.session.opencode_stream import OpencodeStream
from frago.session.service import SessionOntologyService
from frago.session.store import (
    _SELECT_RELATION_SQL,
    SessionOntologyRecord,
    SessionOntologyStore,
)
from frago.session.stream import SessionStream


class TestWPBSchemaV3AndRelationsVersionG3:
    """G3: Zero TEMP B-TREE on 8,500+ sessions & 100% cache hit across volatile ~R writes."""

    def test_v2_to_v3_upgrade_and_explain_plan_zero_temp_btree_at_8500_scale(
        self, tmp_path: Path
    ) -> None:
        db_file = tmp_path / "scale-v3.db"
        # Seed a realistic v2 DB lacking idx_rel_created_at and relations_version.
        raw_conn = sqlite3.connect(str(db_file))
        raw_conn.executescript(
            """
            CREATE TABLE store_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            INSERT INTO store_meta(key, value) VALUES ('schema_version', '2');
            INSERT INTO store_meta(key, value) VALUES ('migrated_from_json_v1', '1798000000');
            INSERT INTO store_meta(key, value) VALUES ('backfilled_channel_conversations_v2', '1798000000');
            CREATE TABLE sessions (
                session_id TEXT PRIMARY KEY,
                agent_kernel_id TEXT NOT NULL,
                origin TEXT NOT NULL DEFAULT 'terminal',
                is_worker INTEGER NOT NULL DEFAULT 0,
                cwd TEXT NOT NULL DEFAULT '',
                employee_id TEXT,
                transcript_uri TEXT NOT NULL DEFAULT '',
                prompt_head TEXT NOT NULL DEFAULT '',
                clone_depth INTEGER NOT NULL DEFAULT 0,
                created_at INTEGER NOT NULL,
                extra_json TEXT NOT NULL DEFAULT '{}'
            );
            CREATE TABLE session_state (
                session_id TEXT PRIMARY KEY REFERENCES sessions(session_id) ON DELETE CASCADE,
                lifecycle_state TEXT NOT NULL DEFAULT 'running',
                turn_seq INTEGER NOT NULL DEFAULT 0,
                abort_epoch INTEGER NOT NULL DEFAULT 0,
                step_count INTEGER NOT NULL DEFAULT 0,
                assistant_steps INTEGER NOT NULL DEFAULT 0,
                tool_calls INTEGER NOT NULL DEFAULT 0,
                context_tokens INTEGER NOT NULL DEFAULT 0,
                context_window INTEGER,
                watermark_updated_at INTEGER,
                queue_suspended INTEGER NOT NULL DEFAULT 0,
                block_reason TEXT,
                waiting_reason TEXT,
                summary TEXT,
                updated_at INTEGER NOT NULL,
                state_extra_json TEXT NOT NULL DEFAULT '{}'
            );
            CREATE TABLE session_relations (
                child_session_id TEXT PRIMARY KEY REFERENCES sessions(session_id) ON DELETE CASCADE,
                parent_session_id TEXT,
                relation_kind TEXT NOT NULL,
                anchor_id TEXT,
                note TEXT,
                closed INTEGER NOT NULL DEFAULT 0,
                closed_at INTEGER,
                closed_by TEXT,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );
            CREATE TABLE channel_conversations (
                conv_key TEXT PRIMARY KEY,
                channel_id TEXT NOT NULL,
                chat_id TEXT NOT NULL DEFAULT '',
                chat_type TEXT NOT NULL DEFAULT '',
                thread_id TEXT,
                state TEXT NOT NULL DEFAULT 'active',
                active_session_id TEXT,
                active_generation INTEGER NOT NULL DEFAULT 1,
                slot_key TEXT NOT NULL,
                rollover_reason TEXT,
                binding_fingerprint TEXT,
                last_delivered_session_id TEXT,
                last_delivered_turn_marker TEXT,
                last_user_activity_at INTEGER,
                inflight_progress_msg_id TEXT,
                inflight_progress_turn_marker TEXT,
                inflight_progress_updated_at INTEGER,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );
            CREATE TABLE channel_conversation_generations (
                conv_key TEXT NOT NULL REFERENCES channel_conversations(conv_key) ON DELETE CASCADE,
                generation INTEGER NOT NULL,
                slot_key TEXT NOT NULL,
                session_id TEXT,
                agent_kernel TEXT,
                rollover_reason TEXT,
                carry_handoff_context INTEGER NOT NULL DEFAULT 1,
                superseded_by TEXT,
                handoff_id TEXT,
                handoff_artifact_json TEXT,
                assistant_steps INTEGER NOT NULL DEFAULT 0,
                tool_calls INTEGER NOT NULL DEFAULT 0,
                context_tokens INTEGER NOT NULL DEFAULT 0,
                context_window INTEGER,
                created_at INTEGER NOT NULL,
                retired_at INTEGER,
                PRIMARY KEY (conv_key, generation)
            );
            """
        )
        now_ts = int(time.time())
        raw_conn.executemany(
            "INSERT INTO sessions VALUES (?, 'coreagent', ?, ?, '/tmp', NULL, '', '', 0, ?, '{}')",
            [
                (f"s-{i:05d}", "worker" if i < 7500 else "web", 1 if i < 7500 else 0, now_ts - i)
                for i in range(8500)
            ],
        )
        raw_conn.executemany(
            "INSERT INTO session_state VALUES (?, 'completed', 1, 0, 1, 0, 0, 0, NULL, NULL, 0, NULL, NULL, '', ?, '{}')",
            [(f"s-{i:05d}", now_ts - i) for i in range(8500)],
        )
        raw_conn.executemany(
            "INSERT INTO session_relations VALUES (?, ?, 'dispatch', NULL, NULL, 0, NULL, NULL, ?, ?)",
            [(f"s-{i:05d}", f"s-{8000 + (i % 50):05d}", now_ts - i, now_ts - i) for i in range(7500)],
        )
        raw_conn.commit()
        raw_conn.close()

        store = SessionOntologyStore(db_file)
        try:
            assert store.schema_version() == "3"
            assert store.relations_version()[1] == 0

            with store._borrow_conn() as conn:
                queries = [
                    (_SELECT_RELATION_SQL + " ORDER BY r.created_at ASC, r.rowid ASC", ()),
                    (
                        _SELECT_RELATION_SQL
                        + " WHERE r.parent_session_id = ? ORDER BY r.created_at ASC, r.rowid ASC",
                        ("s-08000",),
                    ),
                    (
                        _SELECT_RELATION_SQL
                        + " WHERE r.relation_kind = ? ORDER BY r.created_at ASC, r.rowid ASC",
                        ("dispatch",),
                    ),
                ]
                for sql, params in queries:
                    plan = [
                        str(row[3])
                        for row in conn.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()
                    ]
                    joined = " | ".join(plan)
                    assert "TEMP B-TREE" not in joined.upper(), (
                        f"Unexpected TEMP B-TREE in EXPLAIN plan: {joined}"
                    )

            # Ordering still strictly ascending by created_at.
            rels = store.list_relations()
            assert len(rels) == 7500
            ats = [r["at"] for r in rels]
            assert ats == sorted(ats)
        finally:
            store.close()

    def test_load_origin_index_100pct_cache_hit_after_50_volatile_state_writes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db_file = tmp_path / "origin-cache.db"
        empty_proj = tmp_path / "projects"
        empty_proj.mkdir()
        monkeypatch.setenv("FRAGO_HOME", str(tmp_path))
        monkeypatch.setenv("FRAGO_SESSION_DB_PATH", str(db_file))
        monkeypatch.setattr(session_origin, "LAUNCH_LEDGER", tmp_path / "agent-launches.json")
        monkeypatch.setattr(session_origin, "PARENT_SCAN_CACHE", tmp_path / "scan-cache.json")
        session_origin.clear_cache()

        store = SessionOntologyStore(db_file)
        monkeypatch.setattr(session_origin, "_get_store", lambda: store)
        svc = SessionOntologyService(store=store)
        try:
            svc.start_turn("active-human-1", agent_kernel_id="agy", origin="web")
            store.upsert_relation(
                SessionOntologyRecord(
                    session_id="child-w-1",
                    agent_kernel="agy",
                    origin="worker",
                    is_worker=True,
                    parent_session_id="active-human-1",
                    relation_kind="dispatch",
                )
            )
            rel_ver_before = store.relations_version()

            # Prime cache once.
            idx0 = session_origin.load_origin_index(projects_root=empty_proj)
            assert idx0.parent_of("child-w-1") == "active-human-1"

            list_rel_calls = 0
            real_list_rel = store.list_relations

            def _counting_list_relations(*args, **kwargs):
                nonlocal list_rel_calls
                list_rel_calls += 1
                return real_list_rel(*args, **kwargs)

            monkeypatch.setattr(store, "list_relations", _counting_list_relations)

            # Perform 50 high-frequency ~R volatile writes (record_session_step / watermark / state).
            elapsed_ms: list[float] = []
            for step_i in range(50):
                svc.record_session_step(
                    session_id="active-human-1",
                    step_type="assistant",
                    payload_dict={"n": step_i},
                )
                t0 = time.perf_counter()
                idx = session_origin.load_origin_index(projects_root=empty_proj)
                elapsed_ms.append((time.perf_counter() - t0) * 1000.0)
                assert idx is idx0

            assert store.relations_version() == rel_ver_before
            assert list_rel_calls == 0, "Volatile session_state writes must NEVER miss origin cache"
            elapsed_ms.sort()
            p50_ms = elapsed_ms[len(elapsed_ms) // 2]
            assert p50_ms < 2.0, f"Cache hit load_origin_index too slow: p50={p50_ms:.3f}ms"

            # External process/store writes a new relation -> relations_version bumps -> immediate invalidation!
            ext_store = SessionOntologyStore(db_file)
            try:
                ext_store.upsert_relation(
                    SessionOntologyRecord(
                        session_id="child-w-ext",
                        agent_kernel="coreagent",
                        origin="worker",
                        is_worker=True,
                        parent_session_id="active-human-1",
                        relation_kind="dispatch",
                    )
                )
            finally:
                ext_store.close()

            assert store.relations_version()[1] > rel_ver_before[1]
            idx_after = session_origin.load_origin_index(projects_root=empty_proj)
            assert list_rel_calls == 1
            assert idx_after.parent_of("child-w-ext") == "active-human-1"
            assert idx_after.origin_of("child-w-ext") == "worker"
        finally:
            session_origin.clear_cache()
            store.close()

    def test_stream_observed_origin_is_o1_and_never_calls_load_origin_index(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db_file = tmp_path / "stream-origin.db"
        store = SessionOntologyStore(db_file)
        svc = SessionOntologyService(store=store)
        monkeypatch.setattr(session_origin, "_get_store", lambda: store)
        monkeypatch.setattr(
            session_origin,
            "load_origin_index",
            lambda *_a, **_kw: (_ for _ in ()).throw(
                AssertionError("Stream._observed_origin MUST NOT call load_origin_index()")
            ),
        )
        try:
            store.upsert_relation(
                SessionOntologyRecord(
                    session_id="w-disp-1",
                    agent_kernel="agy",
                    origin="worker",
                    is_worker=True,
                    parent_session_id="parent-1",
                    relation_kind="dispatch",
                )
            )
            svc.start_turn("sched-1", agent_kernel_id="claude", origin="schedule")
            svc.start_turn("web-1", agent_kernel_id="agy", origin="web")

            stream = SessionStream(str(tmp_path), ontology_service=svc, origin="web", family="agy")
            oc_stream = OpencodeStream(ontology_service=svc, origin="web")

            assert stream._observed_origin("w-disp-1") == "worker"
            assert stream._observed_origin("sched-1") == "schedule"
            assert stream._observed_origin("web-1") == "web"
            assert oc_stream._observed_origin("w-disp-1") == "worker"
            assert oc_stream._observed_origin("sched-1") == "schedule"

            # Subsequent calls hit instance cache in well under 1 ms.
            t0 = time.perf_counter()
            for _ in range(100):
                assert stream._observed_origin("web-1") == "web"
            avg_ms = ((time.perf_counter() - t0) * 1000.0) / 100.0
            assert avg_ms < 1.0, f"SessionStream._observed_origin avg={avg_ms:.4f}ms"
        finally:
            store.close()


class TestWPBScanAndDeduplicationG4:
    """G4: Incremental async_dispatch (< 15 ms), agy_cards cold stat skip (< 40 ms), single onto query."""

    def test_async_dispatch_4000_jobs_incremental_refresh_under_15ms(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        frago_home = tmp_path / "frago_home"
        dispatch_dir = frago_home / "sessions" / "async_dispatches"
        dispatch_dir.mkdir(parents=True)
        monkeypatch.setenv("FRAGO_HOME", str(frago_home))
        async_dispatch.clear_dispatch_cache()

        base_payload = {
            "kind": "worker",
            "mode": "new",
            "caller_session_id": "caller-root",
            "caller_employee_id": None,
            "caller_cwd": "/tmp",
            "target_name": None,
            "employee_id": None,
            "agent": "agy",
            "cwd": "/tmp",
            "prompt": "do work",
            "task_summary": "work",
            "status": "completed",
            "delivery_state": "delivered",
            "created_at": "2026-12-20T00:00:00Z",
            "updated_at": "2026-12-20T00:01:00Z",
        }
        # Seed 4,000 terminal jobs + 2 active jobs directly on disk.
        for i in range(4000):
            jid = f"disp-hist-{i:04d}"
            payload = {
                **base_payload,
                "job_id": jid,
                "target_session_id": f"target-{i:04d}",
            }
            (dispatch_dir / f"{jid}.json").write_text(
                json.dumps(payload, separators=(",", ":")), encoding="utf-8"
            )
        for i in range(2):
            jid = f"disp-live-{i}"
            payload = {
                **base_payload,
                "job_id": jid,
                "target_session_id": f"target-live-{i}",
                "status": "running",
                "delivery_state": "queued",
            }
            (dispatch_dir / f"{jid}.json").write_text(
                json.dumps(payload, separators=(",", ":")), encoding="utf-8"
            )

        try:
            stats_before_prime = async_dispatch.dispatch_cache_stats()
            # Cold prime (reads 4,002 JSON files once).
            pairs0 = async_dispatch.latest_dispatch_parents_by_target(dispatch_dir)
            assert len(pairs0) == 4002
            stats_after_prime = async_dispatch.dispatch_cache_stats()

            # Incremental steady-state queries must NOT re-read any untouched JSONs and take < 15 ms.
            t0 = time.perf_counter()
            active_jobs = async_dispatch.list_dispatch_jobs(active_only=True, _reconcile=False)
            active_ms = (time.perf_counter() - t0) * 1000.0
            assert len(active_jobs) == 2
            assert active_ms < 15.0, f"list_dispatch_jobs(active_only=True) took {active_ms:.2f}ms"

            t1 = time.perf_counter()
            pairs1 = async_dispatch.latest_dispatch_parents_by_target(dispatch_dir)
            parents_ms = (time.perf_counter() - t1) * 1000.0
            assert len(pairs1) == 4002
            assert parents_ms < 15.0, f"latest_dispatch_parents_by_target took {parents_ms:.2f}ms"

            # Add 1 new job externally -> only that 1 new file is parsed, 0 historical files reloaded.
            new_job_path = dispatch_dir / "disp-new-9999.json"
            new_job_path.write_text(
                json.dumps(
                    {
                        **base_payload,
                        "job_id": "disp-new-9999",
                        "target_session_id": "target-new-9999",
                        "status": "running",
                        "delivery_state": "queued",
                        "created_at": "2026-12-25T10:00:00Z",
                    },
                    separators=(",", ":"),
                ),
                encoding="utf-8",
            )
            stats_before_inc = async_dispatch.dispatch_cache_stats()
            pairs2 = async_dispatch.latest_dispatch_parents_by_target(dispatch_dir)
            stats_after_inc = async_dispatch.dispatch_cache_stats()

            assert "target-new-9999" in pairs2
            assert stats_after_inc["misses"] - stats_before_inc["misses"] == 1
            assert stats_after_inc["reloads"] - stats_before_inc["reloads"] == 0
            assert stats_after_prime["misses"] - stats_before_prime["misses"] == 4002
        finally:
            async_dispatch.clear_dispatch_cache()

    def test_agy_cards_3000_sessions_single_stat_and_cold_skip_under_40ms(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        agy_dir = tmp_path / "agy_app"
        brain_dir = agy_dir / "brain"
        brain_dir.mkdir(parents=True)
        cache_file = tmp_path / "agy-session-index.json"
        monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(agy_dir))
        monkeypatch.setattr(session_index, "AGY_CACHE_FILE", cache_file)
        session_index.clear_cache(cache_file)

        now_s = time.time()
        cold_ts = now_s - 48 * 3600.0  # 48h old (> 24h cold threshold)
        recent_ts = now_s - 60.0

        convs: list[agy_store.AgyConversation] = []
        preseeded_cache: dict[str, dict[str, object]] = {}
        # Create 3,000 conversations: 2,990 cold historical + 10 recent/active.
        for i in range(3000):
            cid = f"agy-conv-{i:04d}"
            is_recent = i >= 2990
            ts = recent_ts if is_recent else cold_ts
            convs.append(
                agy_store.AgyConversation(
                    conversation_id=cid,
                    title=f"Title {i}",
                    workspace="/tmp",
                    last_modified=ts,
                    last_user_input=ts,
                    step_count=4,
                    preview=f"Preview {i}",
                )
            )
            t_mtime_ns = int(ts * 1e9)
            if is_recent:
                t_file = brain_dir / cid / ".system_generated" / "logs" / "transcript.jsonl"
                t_file.parent.mkdir(parents=True, exist_ok=True)
                t_file.write_text('{"type":"USER_INPUT","content":"hi"}\n', encoding="utf-8")
                os.utime(t_file, (ts, ts))
                st = t_file.stat()
                t_size, t_mtime_ns = st.st_size, st.st_mtime_ns
            else:
                t_size, t_mtime_ns = 0, 0
            preseeded_cache[cid] = {
                "last_modified": ts,
                "last_user_input": ts,
                "t_size": t_size,
                "t_mtime_ns": t_mtime_ns,
                "last_kind": "agent.say",
                "error_message": None,
                "digest_done": "ok",
                "last_reply_ts": ts,
                "employee_id": None,
                "created_at": int(ts * 1000),
                "title": f"Title {i}",
            }

        cache_file.write_text(
            json.dumps({"version": session_index._CACHE_VERSION, "entries": preseeded_cache}),
            encoding="utf-8",
        )

        monkeypatch.setattr(agy_store, "list_conversations", lambda: convs)
        origins = session_origin.OriginIndex(parents={}, workers=frozenset())

        # Pass 1: populates in-process cold stat memo.
        cards1 = record_reader._agy_cards(origins, liveness={"agy-conv-2999": True})
        assert len(cards1) == 3000

        # Pass 2: spy on os.stat and agy_store.transcript_path; cold sessions must skip stat
        # and _agy_moment must NOT call transcript_path().stat() at all!
        stat_calls = 0
        real_stat = os.stat

        def _counting_stat(path, *args, **kwargs):
            nonlocal stat_calls
            if "transcript.jsonl" in str(path):
                stat_calls += 1
            return real_stat(path, *args, **kwargs)

        monkeypatch.setattr(os, "stat", _counting_stat)
        monkeypatch.setattr(
            agy_store,
            "transcript_path",
            lambda _cid: (_ for _ in ()).throw(
                AssertionError("_cards_from_agy_convs must reuse entry.transcript_mtime without transcript_path()")
            ),
        )

        t0 = time.perf_counter()
        cards2 = record_reader._agy_cards(origins, liveness={"agy-conv-2999": True})
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        assert len(cards2) == 3000
        assert stat_calls <= 15, f"Expected <= 15 transcript stats (recent/active only), got {stat_calls}"
        assert elapsed_ms < 40.0, f"Warm _agy_cards(3000) took {elapsed_ms:.2f}ms (target < 40ms)"

    def test_workbench_collect_rows_calls_onto_list_sessions_once(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from frago.server.routes import workbench as wb_routes
        from frago.server.services import (
            coreagent_runner,
            tmux_sessions_service,
            workbench_groups,
            workbench_titles,
        )
        from frago.session import service as session_service_mod

        db_file = tmp_path / "wb-dedup.db"
        store = SessionOntologyStore(db_file)
        svc = SessionOntologyService(store=store)
        svc.start_turn("wb-s-1", agent_kernel_id="agy", origin="web")

        onto_list_calls = 0
        real_list = svc.list_sessions

        def _counting_list_sessions():
            nonlocal onto_list_calls
            onto_list_calls += 1
            return real_list()

        monkeypatch.setattr(svc, "list_sessions", _counting_list_sessions)
        monkeypatch.setattr(session_service_mod, "get_default_session_service", lambda: svc)
        monkeypatch.setattr(tmux_sessions_service, "open_session_names", lambda: set())
        monkeypatch.setattr(coreagent_runner, "live_states", lambda: {})
        monkeypatch.setattr(workbench_titles, "load", lambda: {})
        monkeypatch.setattr(workbench_groups, "local_ops_session_ids", lambda: set())
        monkeypatch.setattr(wb_routes, "list_posts", lambda: [])
        monkeypatch.setattr(
            session_origin,
            "load_origin_index",
            lambda *_a, **_kw: session_origin.OriginIndex(parents={}, workers=frozenset()),
        )
        monkeypatch.setattr(record_reader, "_claude_cards", lambda *_a, **_kw: [])
        monkeypatch.setattr(record_reader, "_opencode_cards", lambda *_a, **_kw: [])
        monkeypatch.setattr(record_reader, "_codex_cards", lambda *_a, **_kw: [])
        monkeypatch.setattr(record_reader, "_coreagent_cards", lambda *_a, **_kw: [])
        monkeypatch.setattr(
            record_reader,
            "_agy_cards",
            lambda *_a, **_kw: [
                record_reader.SessionCard(
                    session_id="wb-s-1",
                    family="agy",
                    title="T",
                    directory="/tmp",
                    created_at=1_700_000_000_000,
                    last_active_at=1_700_000_000_000,
                    status="done",
                )
            ],
        )
        monkeypatch.setattr(
            wb_routes,
            "_finalize_workbench_rows",
            lambda **kwargs: asyncio.sleep(0, result=([{"id": "wb-s-1"}], 1)),
        )
        # Ensure we use the real list_sessions (which forwards onto_by_sid into _apply_ontology_alignment)
        try:
            rows, total = asyncio.run(wb_routes._collect_workbench_session_rows_impl())
            assert total == 1 and len(rows) == 1
            assert onto_list_calls == 1, f"Expected onto_svc.list_sessions() once, got {onto_list_calls}"
        finally:
            store.close()
