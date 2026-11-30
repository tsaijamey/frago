"""服务端会话热数据生命周期治理单元测试。

覆盖范围：
1. HotCacheRegistry 的注册、注销、异常隔离、evict_all_expired() 与 hot_cache_stats()；
2. session_index._SUMMARY_OBJ_CACHE 的容量上限 LRU 淘汰、TTL 过期回收及磁盘文件删除后自动清理；
3. session_files._CACHE 的 TTL 过期失效、命中续期与 evict_expired() 回收；
4. ui_session_lifecycle._scan_once() 巡检一轮时触发热缓存过期回收及 adapters.record_cache 软联动。
"""

from __future__ import annotations

import asyncio
import json
import sys
import types
from pathlib import Path

import pytest

from frago.session import hot_cache, record_reader, session_files, session_index
from frago.session.hot_cache import HotCacheRegistry
from frago.session.unified_record import UnifiedRecord


def _write_claude_jsonl(path: Path, sid: str, user_text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        {
            "type": "user",
            "sessionId": sid,
            "cwd": "/tmp/demo",
            "timestamp": "2026-11-30T10:00:00Z",
            "message": {"role": "user", "content": user_text},
        },
        {
            "type": "assistant",
            "sessionId": sid,
            "timestamp": "2026-11-30T10:00:05Z",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": f"reply for {sid}"}],
            },
        },
    ]
    path.write_text(
        "\n".join(json.dumps(item, ensure_ascii=False) for item in lines) + "\n",
        encoding="utf-8",
    )


class TestHotCacheRegistry:
    def test_register_evict_and_stats(self) -> None:
        reg = HotCacheRegistry()
        state = {"entries": 3, "hits": 10, "evictions": 0}

        def evict_a() -> int:
            removed = 2
            state["entries"] -= removed
            state["evictions"] += removed
            return removed

        reg.register("cache_a", evict_a, lambda: dict(state))
        reg.register("cache_b", lambda: 0)

        assert reg.registered_names() == ["cache_a", "cache_b"]
        evicted = reg.evict_all_expired()
        assert evicted == {"cache_a": 2, "cache_b": 0}

        stats = reg.stats()
        assert stats["cache_a"] == {"entries": 1, "hits": 10, "evictions": 2}
        assert stats["cache_b"] == {}

        assert reg.unregister("cache_b") is True
        assert reg.unregister("cache_b") is False
        assert reg.registered_names() == ["cache_a"]

    def test_exception_isolation(self) -> None:
        reg = HotCacheRegistry()

        def broken_evict() -> int:
            raise RuntimeError("boom evict")

        def broken_stats() -> dict[str, int]:
            raise RuntimeError("boom stats")

        reg.register("broken", broken_evict, broken_stats)
        reg.register("healthy", lambda: 5, lambda: {"entries": 2, "hits": 7})

        evicted = reg.evict_all_expired()
        assert evicted == {"broken": 0, "healthy": 5}

        stats = reg.stats()
        assert stats["broken"] == {}
        assert stats["healthy"] == {"entries": 2, "hits": 7}

    def test_empty_name_rejected(self) -> None:
        reg = HotCacheRegistry()
        with pytest.raises(ValueError):
            reg.register("   ", lambda: 0)

    def test_global_registry_has_builtin_caches(self) -> None:
        names = hot_cache.get_registry().registered_names()
        assert "session_index.summary_obj" in names
        assert "session_files" in names
        stats = hot_cache.hot_cache_stats()
        assert "entries" in stats["session_index.summary_obj"]
        assert "entries" in stats["session_files"]


class TestSessionIndexSummaryCache:
    def test_lru_capacity_eviction(self, monkeypatch: pytest.MonkeyPatch) -> None:
        session_index._SUMMARY_OBJ_CACHE.clear()
        monkeypatch.setattr(session_index, "MAX_SUMMARY_OBJ_CACHE", 2)
        monkeypatch.setattr(session_index, "SUMMARY_OBJ_CACHE_TTL_SECONDS", 3600.0)

        s1 = session_index.SessionSummary("s1", None, None, None, "u1", "/p", 1.0, 1.0)
        s2 = session_index.SessionSummary("s2", None, None, None, "u2", "/p", 2.0, 2.0)
        s3 = session_index.SessionSummary("s3", None, None, None, "u3", "/p", 3.0, 3.0)

        session_index._put_summary_obj_cache("/a/s1.jsonl", 10, 100, s1, now=10.0)
        session_index._put_summary_obj_cache("/a/s2.jsonl", 20, 200, s2, now=11.0)
        # 访问 s1 使其成为最近使用，s2 变为最久未使用
        assert session_index._get_summary_obj_cache("/a/s1.jsonl", 10, 100, now=12.0) is s1

        session_index._put_summary_obj_cache("/a/s3.jsonl", 30, 300, s3, now=13.0)
        assert len(session_index._SUMMARY_OBJ_CACHE) == 2
        assert "/a/s1.jsonl" in session_index._SUMMARY_OBJ_CACHE
        assert "/a/s3.jsonl" in session_index._SUMMARY_OBJ_CACHE
        assert "/a/s2.jsonl" not in session_index._SUMMARY_OBJ_CACHE

    def test_ttl_expiration_on_read_and_evict(self, monkeypatch: pytest.MonkeyPatch) -> None:
        session_index._SUMMARY_OBJ_CACHE.clear()
        monkeypatch.setattr(session_index, "MAX_SUMMARY_OBJ_CACHE", 16)
        monkeypatch.setattr(session_index, "SUMMARY_OBJ_CACHE_TTL_SECONDS", 60.0)

        now = [1000.0]
        monkeypatch.setattr(session_index.time, "monotonic", lambda: now[0])

        s1 = session_index.SessionSummary("s1", None, None, None, "u1", "/p", 1.0, 1.0)
        s2 = session_index.SessionSummary("s2", None, None, None, "u2", "/p", 2.0, 2.0)
        session_index._put_summary_obj_cache("/ttl/s1.jsonl", 10, 100, s1)
        session_index._put_summary_obj_cache("/ttl/s2.jsonl", 20, 200, s2)

        # 50 秒时续期 s1
        now[0] = 1050.0
        assert session_index._get_summary_obj_cache("/ttl/s1.jsonl", 10, 100) is s1

        # 1070 秒时 s2 超期（距 1000 已 70s > 60s），s1 未超期（距 1050 仅 20s）
        now[0] = 1070.0
        removed = session_index.evict_expired_summary_cache()
        assert removed == 1
        assert "/ttl/s2.jsonl" not in session_index._SUMMARY_OBJ_CACHE
        assert "/ttl/s1.jsonl" in session_index._SUMMARY_OBJ_CACHE

        # 再推进到 1120 秒，读取 s1 时直接判定超期 miss 并清理
        now[0] = 1120.0
        assert session_index._get_summary_obj_cache("/ttl/s1.jsonl", 10, 100) is None
        assert "/ttl/s1.jsonl" not in session_index._SUMMARY_OBJ_CACHE

    def test_deleted_file_pruned_from_summary_cache(self, tmp_path: Path) -> None:
        session_index._MEM_INDEX_CACHE.clear()
        session_index._SUMMARY_OBJ_CACHE.clear()

        proj_root = tmp_path / "projects"
        other_root = tmp_path / "other_projects"
        cache_file = tmp_path / "index.json"
        other_cache_file = tmp_path / "other_index.json"

        f1 = proj_root / "p1" / "sess-1.jsonl"
        f2 = proj_root / "p1" / "sess-2.jsonl"
        f_other = other_root / "p2" / "sess-other.jsonl"
        _write_claude_jsonl(f1, "sess-1", "first session")
        _write_claude_jsonl(f2, "sess-2", "second session")
        _write_claude_jsonl(f_other, "sess-other", "other root session")

        res = session_index.list_session_summaries(proj_root, cache_file)
        assert {s.sid for s in res} == {"sess-1", "sess-2"}
        session_index.list_session_summaries(other_root, other_cache_file)

        assert str(f1) in session_index._SUMMARY_OBJ_CACHE
        assert str(f2) in session_index._SUMMARY_OBJ_CACHE
        assert str(f_other) in session_index._SUMMARY_OBJ_CACHE

        # 删除 f2 后再次扫描 proj_root：f2 应从对象缓存中被清理，但 other_root 下的 f_other 不受影响
        f2.unlink()
        res2 = session_index.list_session_summaries(proj_root, cache_file)
        assert {s.sid for s in res2} == {"sess-1"}
        assert str(f1) in session_index._SUMMARY_OBJ_CACHE
        assert str(f2) not in session_index._SUMMARY_OBJ_CACHE
        assert str(f_other) in session_index._SUMMARY_OBJ_CACHE


class TestSessionFilesTtlCache:
    def test_ttl_expiry_refresh_and_evict_expired(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        session_files.clear_cache()
        monkeypatch.setattr(session_files, "CACHE_TTL_SECONDS", 100.0)
        now = [500.0]
        monkeypatch.setattr(session_files.time, "monotonic", lambda: now[0])

        calls: dict[str, int] = {"s1": 0, "s2": 0}

        def fake_fp(sid: str) -> tuple[str, int]:
            return (sid, 1)

        def fake_read(sid: str, after: int, limit: int) -> list[UnifiedRecord]:
            if after > 0:
                return []
            calls[sid] += 1
            return [
                UnifiedRecord(
                    id=f"rec-{sid}-1",
                    group_id=f"grp-{sid}-1",
                    seq=1,
                    ts=1000,
                    kind="tool.call",
                    payload={
                        "tool_name": "Write",
                        "args": {"file_path": f"/workspace/{sid}.py"},
                    },
                    session_id=sid,
                )
            ]

        monkeypatch.setattr(record_reader, "transcript_fingerprint", fake_fp)
        monkeypatch.setattr(record_reader, "read_records", fake_read)

        # 初次写入 s1、s2
        files1 = session_files.session_files("s1")
        assert len(files1) == 1 and files1[0].path == "/workspace/s1.py"
        assert calls["s1"] == 1

        session_files.session_files("s2")
        assert calls["s2"] == 1

        # 60 秒后命中 s1，刷新时间戳至 560，不触发底层重读
        now[0] = 560.0
        session_files.session_files("s1")
        assert calls["s1"] == 1

        # 610 秒时 s2 超期（距 500 已 110s > 100s），s1 未超期（距 560 仅 50s）
        now[0] = 610.0
        removed = session_files.evict_expired()
        assert removed == 1
        assert "s2" not in session_files._CACHE
        assert "s1" in session_files._CACHE

        # 再到 670 秒，s1 超期（距 560 已 110s > 100s），再次查询视作 miss 重读
        now[0] = 670.0
        session_files.session_files("s1")
        assert calls["s1"] == 2
        stats = session_files.cache_stats()
        assert stats["entries"] == 1
        assert stats["evictions"] >= 2


class TestUiSessionLifecycleHotCacheSweep:
    def test_scan_once_triggers_hot_cache_eviction(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from frago.init import config_manager
        from frago.server.services import ui_session_lifecycle, ui_session_runner

        session_index._SUMMARY_OBJ_CACHE.clear()
        session_files.clear_cache()

        # 预置一条已超期的 session_index 缓存与一条已超期的 session_files 缓存
        monkeypatch.setattr(session_index, "SUMMARY_OBJ_CACHE_TTL_SECONDS", 10.0)
        monkeypatch.setattr(session_files, "CACHE_TTL_SECONDS", 10.0)
        now = [100.0]
        monkeypatch.setattr(session_index.time, "monotonic", lambda: now[0])
        monkeypatch.setattr(session_files.time, "monotonic", lambda: now[0])

        s_old = session_index.SessionSummary("old", None, None, None, "hi", "/p", 1.0, 1.0)
        session_index._put_summary_obj_cache("/stale/old.jsonl", 1, 1, s_old)
        with session_files._CACHE_LOCK:
            session_files._CACHE["old-sid"] = (("old-sid", 1), [], now[0])

        # 推进时间超过 TTL
        now[0] = 200.0

        class _FakeWebUiCfg:
            global_reclaim_enabled = False
            idle_timeout_secs = 1800

        class _FakeCfg:
            webui_sessions = _FakeWebUiCfg()

        class _FakeRunner:
            def evict_idle(self, timeout_s: float) -> list[str]:
                return []

        monkeypatch.setattr(config_manager, "load_config", lambda: _FakeCfg())
        monkeypatch.setattr(ui_session_runner, "get_runner", lambda: _FakeRunner())

        svc = ui_session_lifecycle.UiSessionLifecycleService(scan_interval_s=60.0)
        asyncio.run(svc._scan_once())

        assert "/stale/old.jsonl" not in session_index._SUMMARY_OBJ_CACHE
        assert "old-sid" not in session_files._CACHE

    def test_scan_once_soft_links_optional_record_cache(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from frago.server.services.ui_session_lifecycle import UiSessionLifecycleService

        called = {"count": 0}
        fake_mod = types.ModuleType("frago.session.adapters.record_cache")

        def _fake_evict() -> dict[str, int]:
            called["count"] += 1
            return {"record_cache": 3}

        fake_mod.evict_all_expired = _fake_evict  # type: ignore[attr-defined]
        import frago.session.adapters as adapters_pkg

        monkeypatch.setitem(sys.modules, "frago.session.adapters.record_cache", fake_mod)
        monkeypatch.setattr(adapters_pkg, "record_cache", fake_mod, raising=False)

        evicted = UiSessionLifecycleService._evict_expired_hot_caches()
        assert called["count"] == 1
        assert evicted.get("record_cache") == 3
