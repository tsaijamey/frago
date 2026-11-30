"""验证 /records 非阻塞后台探活调度、并发去重及路由/桥接层有界 LRU 缓存。"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections import OrderedDict
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from frago.server.routes import workbench as wb_route
from frago.server.services import session_observer
from frago.server.services import workbench_stream_bridge as wsb
from frago.server.services.workbench_stream_bridge import WorkbenchStreamBridge
from frago.session import record_reader
from frago.session.unified_record import UnifiedRecord

SID_A = "aaaaaaaa-1111-4111-8111-111111111111"


def _make_app() -> FastAPI:
    app = FastAPI()
    app.include_router(wb_route.router, prefix="/api")
    return app


def _sample_records(sid: str) -> list[UnifiedRecord]:
    return [
        UnifiedRecord(
            id="rec-0",
            session_id=sid,
            group_id=None,
            seq=0,
            ts=1_700_000_000_000,
            kind="user.say",
            payload={"text": "hello"},
        ),
        UnifiedRecord(
            id="rec-1",
            session_id=sid,
            group_id=None,
            seq=1,
            ts=1_700_000_000_001,
            kind="agent.say",
            payload={"text": "world"},
        ),
    ]


@pytest.fixture(autouse=True)
def _reset_route_state():
    wb_route._OBSERVER_DECISION_CACHE.clear()
    wb_route._TRAILING_CARD_CACHE.clear()
    wb_route._ENSURE_WATCHING_INFLIGHT.clear()
    yield
    wb_route._OBSERVER_DECISION_CACHE.clear()
    wb_route._TRAILING_CARD_CACHE.clear()
    wb_route._ENSURE_WATCHING_INFLIGHT.clear()


def test_records_endpoint_nonblocking_when_ensure_watching_is_slow(monkeypatch):
    """_ensure_watching 阻塞 0.5 秒时，/records 依然立即返回 200 且后台最终完成调用。"""
    monkeypatch.setattr(record_reader, "read_records", lambda sid, *_a, **_k: _sample_records(sid))

    called: list[str] = []
    done = threading.Event()

    def _slow_ensure_watching(sid: str) -> None:
        time.sleep(0.5)
        called.append(sid)
        done.set()

    monkeypatch.setattr(wb_route, "_ensure_watching", _slow_ensure_watching)

    with TestClient(_make_app()) as client:
        t0 = time.perf_counter()
        resp = client.get(f"/api/workbench/sessions/{SID_A}/records?limit=10")
        elapsed = time.perf_counter() - t0

        assert resp.status_code == 200
        body = resp.json()
        assert [row["seq"] for row in body] == [0, 1]
        assert elapsed < 0.25, f"/records 不应被 0.5s 的 _ensure_watching 阻塞，实际耗时 {elapsed:.3f}s"

        assert done.wait(timeout=2.0), "后台任务最终应执行到 _ensure_watching"
        assert called == [SID_A]

        # 等待事件循环把 done_callback 和 finally 执行完
        deadline = time.perf_counter() + 1.0
        while (SID_A in wb_route._ENSURE_WATCHING_INFLIGHT or wb_route._ENSURE_WATCHING_TASKS) and (
            time.perf_counter() < deadline
        ):
            time.sleep(0.01)
        assert SID_A not in wb_route._ENSURE_WATCHING_INFLIGHT
        assert len(wb_route._ENSURE_WATCHING_TASKS) == 0


def test_records_endpoint_dedupes_concurrent_ensure_watching(monkeypatch):
    """同一 sid 在途并发多次请求 /records 时，后台 _ensure_watching 去重不风暴。"""
    monkeypatch.setattr(record_reader, "read_records", lambda sid, *_a, **_k: _sample_records(sid))

    lock = threading.Lock()
    call_count = 0
    started = threading.Event()
    allow_finish = threading.Event()
    finished = threading.Event()

    def _gated_ensure_watching(sid: str) -> None:
        nonlocal call_count
        with lock:
            call_count += 1
        started.set()
        allow_finish.wait(timeout=2.0)
        finished.set()

    monkeypatch.setattr(wb_route, "_ensure_watching", _gated_ensure_watching)

    with TestClient(_make_app()) as client:
        # 连续发起多次分页请求：第一次入 inflight，后续全部命中去重
        for after in range(5):
            resp = client.get(f"/api/workbench/sessions/{SID_A}/records?after={after}&limit=2")
            assert resp.status_code == 200

        assert started.wait(timeout=1.0)
        # 稍等片刻确保没有多余任务启动
        time.sleep(0.05)
        assert call_count == 1

        # 放行第一轮任务，等待 inflight 释放
        allow_finish.set()
        assert finished.wait(timeout=2.0)
        deadline = time.perf_counter() + 1.0
        while SID_A in wb_route._ENSURE_WATCHING_INFLIGHT and time.perf_counter() < deadline:
            time.sleep(0.01)
        assert SID_A not in wb_route._ENSURE_WATCHING_INFLIGHT

        # 第一轮结束后再次请求，应能重新触发一次
        finished.clear()
        resp = client.get(f"/api/workbench/sessions/{SID_A}/records?limit=2")
        assert resp.status_code == 200
        assert finished.wait(timeout=2.0)
        assert call_count == 2


def test_ensure_watching_background_exception_is_logged_and_cleans_inflight(monkeypatch, caplog):
    """后台 _ensure_watching 抛异常时记录 warning 且不卡死 inflight 集合。"""
    monkeypatch.setattr(record_reader, "read_records", lambda sid, *_a, **_k: _sample_records(sid))
    attempted = threading.Event()

    def _boom(_sid: str) -> None:
        attempted.set()
        raise RuntimeError("simulated tmux failure")

    monkeypatch.setattr(wb_route, "_ensure_watching", _boom)

    with (
        caplog.at_level(logging.WARNING, logger=wb_route.logger.name),
        TestClient(_make_app()) as client,
    ):
        resp = client.get(f"/api/workbench/sessions/{SID_A}/records")
        assert resp.status_code == 200
        assert attempted.wait(timeout=1.0)

        deadline = time.perf_counter() + 1.0
        while SID_A in wb_route._ENSURE_WATCHING_INFLIGHT and time.perf_counter() < deadline:
            time.sleep(0.01)

    assert SID_A not in wb_route._ENSURE_WATCHING_INFLIGHT
    assert any("Background _ensure_watching failed" in r.message for r in caplog.records)


def test_observer_decision_cache_lru_eviction(monkeypatch, tmp_path: Path):
    """_OBSERVER_DECISION_CACHE 超过上限时按 LRU 淘汰最久未命中的条目。"""
    monkeypatch.setattr(wb_route, "MAX_ROUTE_CACHE_ENTRIES", 3)
    assert isinstance(wb_route._OBSERVER_DECISION_CACHE, OrderedDict)

    def _fake_session_dir(sid: str, family: str) -> Path:
        d = tmp_path / family / sid
        d.mkdir(parents=True, exist_ok=True)
        slots_file = d / session_observer.SLOTS_FILENAME
        if not slots_file.exists():
            slots_file.write_text(json.dumps({"tasks": []}), encoding="utf-8")
        return d

    monkeypatch.setattr(session_observer, "session_dir", _fake_session_dir)

    wb_route._observer_slots_state("s1", "claude-code")
    wb_route._observer_slots_state("s2", "claude-code")
    wb_route._observer_slots_state("s3", "claude-code")
    assert len(wb_route._OBSERVER_DECISION_CACHE) == 3

    # 命中 s1，使其成为最近使用，s2 变为最旧
    wb_route._observer_slots_state("s1", "claude-code")
    wb_route._observer_slots_state("s4", "claude-code")

    assert len(wb_route._OBSERVER_DECISION_CACHE) == 3
    keys = list(wb_route._OBSERVER_DECISION_CACHE.keys())
    assert any("s1" in k for k in keys)
    assert not any("s2" in k for k in keys)
    assert any("s3" in k for k in keys)
    assert any("s4" in k for k in keys)


def test_trailing_card_cache_lru_eviction(monkeypatch):
    """_TRAILING_CARD_CACHE 超过上限时按 LRU 淘汰最久未命中的条目。"""
    monkeypatch.setattr(wb_route, "MAX_ROUTE_CACHE_ENTRIES", 3)
    assert isinstance(wb_route._TRAILING_CARD_CACHE, OrderedDict)
    monkeypatch.setattr(record_reader, "read_records", lambda _sid, limit=25: [])

    wb_route._has_trailing_unanswered_card("s1", 100)
    wb_route._has_trailing_unanswered_card("s2", 100)
    wb_route._has_trailing_unanswered_card("s3", 100)
    assert list(wb_route._TRAILING_CARD_CACHE.keys()) == ["s1", "s2", "s3"]

    # 命中 s1 刷新 LRU 顺序，再插入 s4 时应淘汰 s2
    wb_route._has_trailing_unanswered_card("s1", 100)
    wb_route._has_trailing_unanswered_card("s4", 100)
    assert list(wb_route._TRAILING_CARD_CACHE.keys()) == ["s3", "s1", "s4"]


def test_stream_bridge_opened_history_lru_and_stop_all(monkeypatch):
    """WorkbenchStreamBridge._opened 使用有界 OrderedDict 做 LRU 淘汰，且 stop_all 清空。"""
    monkeypatch.setattr(wsb, "_MAX_OPENED_HISTORY", 3)
    bridge = WorkbenchStreamBridge(loop=None)
    assert isinstance(bridge._opened, OrderedDict)

    notified: list[tuple[str, str]] = []
    monkeypatch.setattr(bridge, "_observe", lambda sid, trigger: notified.append((sid, trigger)))

    bridge.note_opened("s1")
    bridge.note_opened("s2")
    bridge.note_opened("s3")
    assert list(bridge._opened.keys()) == ["s1", "s2", "s3"]
    assert notified == [("s1", "open"), ("s2", "open"), ("s3", "open")]

    # 再次打开 s1：已在 _opened 中，不重投但刷新 LRU 顺序
    bridge.note_opened("s1")
    assert notified == [("s1", "open"), ("s2", "open"), ("s3", "open")]
    assert list(bridge._opened.keys()) == ["s2", "s3", "s1"]

    # 插入 s4：淘汰最旧的 s2
    bridge.note_opened("s4")
    assert list(bridge._opened.keys()) == ["s3", "s1", "s4"]
    assert "s2" not in bridge._opened
    assert "s1" in bridge._opened

    # s2 被淘汰后再次打开会重新投递
    bridge.note_opened("s2")
    assert notified[-1] == ("s2", "open")
    assert list(bridge._opened.keys()) == ["s1", "s4", "s2"]

    # stop_all 应清理 _opened
    bridge.stop_all()
    assert len(bridge._opened) == 0
