"""用量账本的单元测试。

全部走 ``tmp_path``：账本路径显式传入，NEVER 碰真实的 ``~/.frago/usage/``。
时间戳一律取本地时间字符串，避免在 UTC/本地时区之间制造跨日歧义。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from frago.session import usage_ledger as ledger
from frago.session.usage_tick import breakdown_from_claude_usage, row_from_breakdown


def _row(row_id: str, ts: str, kernel: str = "claude", **extra) -> dict:
    breakdown = {"input": 10, "output": 20, "cache_creation": 0, "cache_read": 30}
    return row_from_breakdown(
        breakdown,
        kernel=kernel,
        role="agent",
        session_id=extra.pop("session_id", "s1"),
        ts=ts,
        row_id=row_id,
        **extra,
    )


class TestAppendOnly:
    def test_append_keeps_existing_lines(self, tmp_path):
        path = tmp_path / "ingest.jsonl"
        assert ledger.append([_row("a", "2026-12-02T10:00:00+08:00")], path) == 1
        assert ledger.append([_row("b", "2026-12-02T11:00:00+08:00")], path) == 1
        lines = path.read_text(encoding="utf-8").splitlines()
        assert len(lines) == 2
        assert [json.loads(line)["id"] for line in lines] == ["a", "b"]

    def test_rows_without_id_are_not_written(self, tmp_path):
        path = tmp_path / "ingest.jsonl"
        assert ledger.append([{"ts": "2026-12-02T10:00:00+08:00"}], path) == 0
        assert not path.exists()

    def test_disabled_switch_stops_writes(self, tmp_path, monkeypatch):
        monkeypatch.setenv("FRAGO_USAGE_LEDGER", "off")
        path = tmp_path / "ingest.jsonl"
        assert ledger.disabled() is True
        assert ledger.append([_row("a", "2026-12-02T10:00:00+08:00")], path) == 0
        assert not path.exists()

    def test_reads_still_work_when_writes_disabled(self, tmp_path, monkeypatch):
        path = tmp_path / "ingest.jsonl"
        ledger.append([_row("a", "2026-12-02T10:00:00+08:00")], path)
        monkeypatch.setenv("FRAGO_USAGE_LEDGER", "0")
        assert [row["id"] for row in ledger.iter_rows(paths=[path])] == ["a"]


class TestReadAndDedup:
    def test_iter_rows_filters_by_day_and_since(self, tmp_path):
        path = tmp_path / "ingest.jsonl"
        ledger.append(
            [
                _row("a", "2026-12-01T23:00:00+08:00"),
                _row("b", "2026-12-02T10:00:00+08:00"),
                _row("c", "2026-12-03T01:00:00+08:00"),
            ],
            path,
        )
        assert [r["id"] for r in ledger.iter_rows(day="2026-12-02", paths=[path])] == ["b"]
        assert [r["id"] for r in ledger.iter_rows(since="2026-12-02", paths=[path])] == ["b", "c"]

    def test_dedup_keeps_first_occurrence(self):
        rows = [_row("dup", "2026-12-02T10:00:00+08:00"), _row("dup", "2026-12-02T10:00:00+08:00")]
        assert len(ledger.dedup(rows)) == 1

    def test_rows_without_id_survive_dedup(self):
        rows = [{"total": 1}, {"total": 2}]
        assert len(ledger.dedup(rows)) == 2

    def test_bad_lines_are_skipped(self, tmp_path):
        path = tmp_path / "ingest.jsonl"
        path.write_text('{"id":"a","ts":"2026-12-02T10:00:00+08:00"}\nnot json\n', encoding="utf-8")
        assert [row["id"] for row in ledger.iter_rows(paths=[path])] == ["a"]

    def test_known_ids(self, tmp_path):
        path = tmp_path / "ingest.jsonl"
        ledger.append([_row("a", "2026-12-02T10:00:00+08:00")], path)
        assert ledger.known_ids([path]) == {"a"}


class TestAggregate:
    def test_by_day_sums_four_fields_and_calls(self):
        rows = [
            _row("a", "2026-12-02T10:00:00+08:00"),
            _row("b", "2026-12-02T11:00:00+08:00"),
        ]
        buckets = ledger.aggregate(rows, by="day")
        bucket = buckets["2026-12-02"]
        assert bucket["calls"] == 2
        assert bucket["total"] == 120
        assert bucket["tokens"] == {"input": 20, "output": 40, "cache_creation": 0, "cache_read": 60}
        assert bucket["sessions"] == 1

    def test_by_source_carries_kernel_model_provider(self):
        rows = [
            _row("a", "2026-12-02T10:00:00+08:00", kernel="agy", model="gemini", provider="google"),
            _row("b", "2026-12-02T10:00:00+08:00", kernel="agy", model="gemini", provider="google"),
        ]
        buckets = ledger.aggregate(rows, by="source")
        assert len(buckets) == 1
        bucket = next(iter(buckets.values()))
        assert (bucket["kernel"], bucket["model"], bucket["provider"]) == ("agy", "gemini", "google")
        assert bucket["calls"] == 2

    def test_missing_employee_stays_null_not_guessed(self):
        rows = [_row("a", "2026-12-02T10:00:00+08:00")]
        buckets = ledger.aggregate(rows, by="employee")
        assert next(iter(buckets.values()))["employee"] is None

    def test_order_is_stable_and_sorted_by_total(self):
        big = row_from_breakdown(
            {"input": 100, "output": 0, "cache_creation": 0, "cache_read": 0},
            kernel="agy",
            role="agent",
            session_id="s2",
            ts="2026-12-02T10:00:00+08:00",
            row_id="big",
        )
        small = _row("small", "2026-12-02T10:00:00+08:00")
        assert [b["total"] for b in ledger.aggregate([small, big], by="source").values()] == [
            100,
            60,
        ]

    def test_unknown_view_raises(self):
        with pytest.raises(ValueError):
            ledger.aggregate([], by="nope")


class TestRowAssembly:
    def test_total_and_context_tokens_use_existing_convention(self):
        breakdown = breakdown_from_claude_usage(
            {
                "input_tokens": 457,
                "output_tokens": 1120,
                "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": 46208,
            }
        )
        row = row_from_breakdown(
            breakdown,
            kernel="agy",
            role="agent",
            session_id="conv-1",
            ts="2026-12-02T15:12:41.823+08:00",
            model="gemini-4-argon-medium",
        )
        assert row["total"] == 47785
        # context 只数提示词那一侧：input + cache_creation + cache_read，输出不算。
        assert row["context_tokens"] == 46665
        assert row["day"] == "2026-12-02"
        assert set(row["tokens"]) == {"input", "output", "cache_creation", "cache_read"}

    def test_fallback_id_is_stable_across_reads(self):
        breakdown = {"input": 1, "output": 2, "cache_creation": 0, "cache_read": 3}
        kwargs = {
            "kernel": "coreagent",
            "role": "agent",
            "session_id": "core_1",
            "ts": "2026-12-02T10:00:00+08:00",
            "source_ref": "raw.jsonl#line=7",
        }
        assert row_from_breakdown(breakdown, **kwargs)["id"] == row_from_breakdown(
            breakdown, **kwargs
        )["id"]

    def test_explicit_row_id_wins(self):
        row = _row("explicit", "2026-12-02T10:00:00+08:00")
        assert row["id"] == "explicit"


def test_make_id_is_sha1_of_colon_joined_parts():
    import hashlib

    expected = hashlib.sha1(b"claude:s1:msg_1").hexdigest()
    assert ledger.make_id("claude", "s1", "msg_1") == expected


def test_log_day_uses_local_timezone():
    from datetime import datetime

    expected = (
        datetime.fromisoformat("2026-12-02T17:00:00+00:00")
        .astimezone()
        .strftime("%Y-%m-%d")
    )
    assert ledger.local_day("2026-12-02T17:00:00+00:00") == expected
    assert ledger.local_day("not-a-time") is None


def test_ledger_paths_only_lists_existing(monkeypatch, tmp_path):
    ingest = tmp_path / "ingest.jsonl"
    kernel = tmp_path / "kernel.jsonl"
    ingest.write_text("", encoding="utf-8")
    monkeypatch.setattr(ledger, "INGEST_LEDGER_PATH", ingest)
    monkeypatch.setattr(ledger, "KERNEL_LEDGER_PATH", kernel)
    assert ledger.ledger_paths() == (ingest,)


def test_aggregate_counts_distinct_sessions():
    rows = [
        _row("a", "2026-12-02T10:00:00+08:00", session_id="s1"),
        _row("b", "2026-12-02T10:00:00+08:00", session_id="s1"),
        _row("c", "2026-12-02T10:00:00+08:00", session_id="s2"),
    ]
    assert ledger.aggregate(rows, by="day")["2026-12-02"]["sessions"] == 2


def test_append_to_nested_path_creates_dirs(tmp_path: Path):
    path = tmp_path / "a" / "b" / "ingest.jsonl"
    ledger.append([_row("a", "2026-12-02T10:00:00+08:00")], path)
    assert path.is_file()
