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


def test_refresh_bucket_clear_mid_scan_does_not_clobber_new_bucket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """HIGH-2 路径 A 回归验证：扫描中途发生 clear_dispatch_cache + 新写入时，旧扫描不得覆写新桶或复活已删条目。"""
    monkeypatch.setenv("FRAGO_HOME", str(tmp_path))
    async_dispatch.clear_dispatch_cache()
    old_path = async_dispatch.save_dispatch_job(_make_job("job-old"))

    scan_entered = threading.Event()
    resume_scan = threading.Event()
    real_read = async_dispatch._read_dispatch_job_file

    def _paused_read(path: Path):
        if path.name == "job-old.json" and not scan_entered.is_set():
            scan_entered.set()
            resume_scan.wait(timeout=3.0)
        return real_read(path)

    # 先清缓存，让下一次 _refresh_dispatch_bucket 必然触发 _read_dispatch_job_file("job-old.json")
    async_dispatch.clear_dispatch_cache()
    monkeypatch.setattr(async_dispatch, "_read_dispatch_job_file", _paused_read)

    def _stale_scanner() -> None:
        async_dispatch.list_dispatch_jobs(active_only=False)

    t = threading.Thread(target=_stale_scanner)
    t.start()
    assert scan_entered.wait(timeout=3.0)

    # 扫描暂停期间：清桶、删旧文件、写通新任务单
    async_dispatch.clear_dispatch_cache()
    old_path.unlink()
    async_dispatch.save_dispatch_job(_make_job("job-new"))
    resume_scan.set()
    t.join(timeout=3.0)

    ids = [j.job_id for j in async_dispatch.list_dispatch_jobs(active_only=False)]
    assert ids == ["job-new"], f"旧扫描不得覆盖新桶或复活已删条目，实得：{ids}"


def test_load_dispatch_job_delete_gen_prevents_resurrection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """HIGH-2 路径 C 回归验证：load_dispatch_job 删除缺失文件后记录 deleted_gen，并发旧扫描不得复活已删条目。"""
    monkeypatch.setenv("FRAGO_HOME", str(tmp_path))
    async_dispatch.clear_dispatch_cache()
    path_a = async_dispatch.save_dispatch_job(_make_job("job-a"))
    async_dispatch.save_dispatch_job(_make_job("job-b"))

    # 先清缓存使扫描重读文件，在读 job-b 时停住，期间删除 job-a 并经 load_dispatch_job 触发 pop + deleted_gen
    async_dispatch.clear_dispatch_cache()
    scan_entered = threading.Event()
    resume_scan = threading.Event()
    real_read = async_dispatch._read_dispatch_job_file

    def _paused_read(path: Path):
        if path.name == "job-b.json" and not scan_entered.is_set():
            scan_entered.set()
            resume_scan.wait(timeout=3.0)
        return real_read(path)

    monkeypatch.setattr(async_dispatch, "_read_dispatch_job_file", _paused_read)
    t = threading.Thread(target=lambda: async_dispatch.list_dispatch_jobs(active_only=False))
    t.start()
    assert scan_entered.wait(timeout=3.0)

    path_a.unlink()
    assert async_dispatch.load_dispatch_job("job-a") is None
    resume_scan.set()
    t.join(timeout=3.0)

    # 检查桶内缓存已被 deleted_gen 清理，不含复活的 job-a
    root_key = str(async_dispatch.dispatch_store_dir().resolve())
    bucket = async_dispatch._DISPATCH_INDEX_BUCKETS.get(root_key)
    assert bucket is not None
    assert "job-a.json" not in bucket.entries
    assert "job-b.json" in bucket.entries
