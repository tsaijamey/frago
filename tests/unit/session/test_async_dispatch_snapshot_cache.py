"""Verify in-memory incremental snapshot cache in ``frago.session.async_dispatch``."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path

import pytest

from frago.session import async_dispatch


@pytest.fixture(autouse=True)
def _clean_dispatch_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("FRAGO_HOME", str(tmp_path / "frago_home"))
    async_dispatch.clear_dispatch_cache()
    yield
    async_dispatch.clear_dispatch_cache()


def _make_job(job_id: str, *, status: str = "running", caller: str = "s-caller") -> async_dispatch.AsyncDispatchJob:
    return async_dispatch.AsyncDispatchJob(
        job_id=job_id,
        kind="worker",
        mode="new",
        caller_session_id=caller,
        caller_employee_id="frago-developer",
        caller_cwd="/tmp/repo",
        target_session_id=f"target-{job_id}",
        target_name=None,
        employee_id=None,
        agent="claude",
        cwd="/tmp/repo",
        prompt="hello",
        task_summary="summary",
        status=status,
        env_list=["FOO=1"],
    )


def test_write_through_hit_and_zero_sidecar_files(monkeypatch: pytest.MonkeyPatch) -> None:
    j1 = _make_job("job-1", status="running")
    j2 = _make_job("job-2", status="completed")
    path1 = async_dispatch.save_dispatch_job(j1)
    async_dispatch.save_dispatch_job(j2)

    # Zero sidecar files allowed (Ontology redline)
    files = sorted(p.name for p in async_dispatch.dispatch_store_dir().iterdir())
    assert files == ["job-1.json", "job-2.json"]

    # Mutating caller's objects must not poison cached snapshot
    j1.status = "failed"
    j1.env_list.append("POISON=1")

    def _forbid_disk_read(_path: Path) -> async_dispatch.AsyncDispatchJob | None:
        raise AssertionError("Should hit in-memory write-through snapshot without reading disk")

    monkeypatch.setattr(async_dispatch, "_read_dispatch_job_file", _forbid_disk_read)

    loaded = async_dispatch.load_dispatch_job("job-1")
    assert loaded is not None
    assert loaded.status == "running"
    assert loaded.env_list == ["FOO=1"]

    listed = async_dispatch.list_dispatch_jobs(active_only=False)
    assert [j.job_id for j in listed] == ["job-1", "job-2"]
    assert async_dispatch.list_dispatch_jobs(active_only=True)[0].job_id == "job-1"
    assert path1.is_file()


def test_external_modify_and_delete_incremental_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    p1 = async_dispatch.save_dispatch_job(_make_job("job-a", status="running"))
    p2 = async_dispatch.save_dispatch_job(_make_job("job-b", status="running"))
    async_dispatch.clear_dispatch_cache()

    # Cold scan reads both files
    read_calls: list[str] = []
    orig_read = async_dispatch._read_dispatch_job_file

    def _spy_read(path: Path) -> async_dispatch.AsyncDispatchJob | None:
        read_calls.append(path.name)
        return orig_read(path)

    monkeypatch.setattr(async_dispatch, "_read_dispatch_job_file", _spy_read)

    first = async_dispatch.list_dispatch_jobs(active_only=False)
    assert len(first) == 2
    assert sorted(read_calls) == ["job-a.json", "job-b.json"]

    # Repeat scan with no changes: zero disk JSON reads
    read_calls.clear()
    second = async_dispatch.list_dispatch_jobs(active_only=False)
    assert len(second) == 2
    assert read_calls == []

    # External edit to job-b only: only job-b.json is re-read
    data = json.loads(p2.read_text(encoding="utf-8"))
    data["status"] = "completed"
    p2.write_text(json.dumps(data), encoding="utf-8")
    st = p2.stat()
    os.utime(p2, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))

    read_calls.clear()
    third = {j.job_id: j for j in async_dispatch.list_dispatch_jobs(active_only=False)}
    assert read_calls == ["job-b.json"]
    assert third["job-b"].status == "completed"
    assert third["job-a"].status == "running"

    # External delete of job-a: disappears from list & load
    p1.unlink()
    read_calls.clear()
    fourth = async_dispatch.list_dispatch_jobs(active_only=False)
    assert [j.job_id for j in fourth] == ["job-b"]
    assert async_dispatch.load_dispatch_job("job-a") is None
    assert read_calls == []


def test_lru_bucket_eviction_and_thread_safety(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Verify LRU cap
    for idx in range(async_dispatch._DISPATCH_INDEX_MAX_BUCKETS + 4):
        d = tmp_path / f"home-{idx}"
        monkeypatch.setenv("FRAGO_HOME", str(d))
        async_dispatch.save_dispatch_job(_make_job(f"job-{idx}"))
    stats = async_dispatch.dispatch_cache_stats()
    assert stats["buckets"] <= async_dispatch._DISPATCH_INDEX_MAX_BUCKETS
    assert stats["evictions"] >= 4

    # Concurrent read/write safety on single bucket
    monkeypatch.setenv("FRAGO_HOME", str(tmp_path / "concurrent"))
    async_dispatch.clear_dispatch_cache()
    errors: list[BaseException] = []

    def _writer(tid: int) -> None:
        try:
            for i in range(10):
                async_dispatch.save_dispatch_job(_make_job(f"t{tid}-{i}"))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    def _reader() -> None:
        try:
            for _ in range(15):
                async_dispatch.list_dispatch_jobs(active_only=False)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=_writer, args=(i,)) for i in range(3)] + [
        threading.Thread(target=_reader) for _ in range(3)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    assert len(async_dispatch.list_dispatch_jobs(active_only=False)) == 30
