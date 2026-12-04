"""``frago usage`` 命令组的单元测试。

账本路径全部 monkeypatch 到 ``tmp_path``：NEVER 读真实 ``~/.frago/usage/``。
"""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from frago.cli.main import cli
from frago.session import usage_ingest
from frago.session import usage_ledger as ledger
from frago.session.usage_tick import row_from_breakdown

DAY = "2026-12-02"


def _row(row_id: str, kernel: str, model: str, provider: str, total_input: int, **extra):
    breakdown = {
        "input": total_input,
        "output": 10,
        "cache_creation": 0,
        "cache_read": 5,
    }
    return row_from_breakdown(
        breakdown,
        kernel=kernel,
        role=extra.pop("role", "agent"),
        origin=extra.pop("origin", "ingest"),
        session_id=extra.pop("session_id", f"sess-{row_id}"),
        ts=f"{DAY}T10:00:00+08:00",
        model=model,
        provider=provider,
        row_id=row_id,
        **extra,
    )


@pytest.fixture
def ledger_paths(tmp_path, monkeypatch):
    ingest = tmp_path / "usage" / "ingest.jsonl"
    kernel = tmp_path / "usage" / "kernel.jsonl"
    monkeypatch.setattr(ledger, "INGEST_LEDGER_PATH", ingest)
    monkeypatch.setattr(ledger, "KERNEL_LEDGER_PATH", kernel)
    rows = [
        _row("a", "agy", "gemini-4-neon-high", "google", 100, employee="frago-ops"),
        _row("b", "claude", "claude-opus-5-5", "anthropic", 200, employee="frago-ops"),
        _row("c", "claude", "claude-opus-5-5", "anthropic", 300),
    ]
    ledger.append(rows, ingest)
    return ingest


def _invoke(args: list[str]):
    return CliRunner().invoke(cli, ["usage", *args])


class TestReport:
    def test_by_source_lists_rows_and_mimo_gap(self, ledger_paths):
        result = _invoke(["report", "--day", DAY, "--by", "source"])
        assert result.exit_code == 0, result.output
        assert "agy" in result.output
        assert "google" in result.output
        assert "本阶段无数据（需 Rust 侧）" in result.output

    def test_by_employee_groups_attribution(self, ledger_paths):
        result = _invoke(["report", "--day", DAY, "--by", "employee"])
        assert result.exit_code == 0, result.output
        assert "frago-ops" in result.output
        assert "(未归属)" in result.output

    def test_json_output_carries_mimo_note(self, ledger_paths):
        result = _invoke(["report", "--day", DAY, "--by", "source", "--json"])
        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        assert payload["scope"]["day"] == DAY
        assert payload["mimo"]["note"] == "本阶段无数据（需 Rust 侧）"
        assert {row["kernel"] for row in payload["rows"]} == {"agy", "claude"}

    def test_empty_day_says_so(self, ledger_paths):
        result = _invoke(["report", "--day", "2020-01-01", "--by", "source"])
        assert result.exit_code == 0
        assert "没有记录" in result.output

    def test_day_and_month_together_are_refused(self, ledger_paths):
        result = _invoke(["report", "--day", DAY, "--month", "2026-12"])
        assert result.exit_code != 0
        assert "只能给一个" in result.output

    def test_bad_day_format_is_refused(self, ledger_paths):
        result = _invoke(["report", "--day", "12-02"])
        assert result.exit_code != 0
        assert "YYYY-MM-DD" in result.output

    def test_month_scope_covers_all_days(self, ledger_paths):
        result = _invoke(["report", "--month", "2026-12", "--by", "day"])
        assert result.exit_code == 0, result.output
        assert DAY in result.output


class TestSourcesCommand:
    def test_prints_sources_and_gap(self, monkeypatch):
        monkeypatch.setattr(
            usage_ingest,
            "sources",
            lambda: [
                {
                    "source": "agy",
                    "root": "/tmp/brain",
                    "files": 3,
                    "ledger_rows": 9,
                    "ledger_tokens": 1234,
                    "ledger_sessions": 2,
                    "first_ts": "2026-12-02T10:00:00+08:00",
                    "last_ts": "2026-12-02T11:00:00+08:00",
                },
                {
                    "source": "coreagent",
                    "root": "/tmp/core",
                    "files": 5,
                    "ledger_rows": 11,
                    "ledger_tokens": 999,
                    "ledger_sessions": 4,
                    "first_ts": None,
                    "last_ts": None,
                    "compacted_sessions": 2,
                    "backfill_gap": "2 场会话曾被内核压缩，缺失量不可知（不是 0）",
                },
            ],
        )
        result = _invoke(["sources"])
        assert result.exit_code == 0, result.output
        assert "coreagent" in result.output
        assert "不可知" in result.output
        assert "本阶段无数据（需 Rust 侧）" in result.output


class TestBackfillCommand:
    def test_dry_run_reports_but_writes_nothing(self, monkeypatch):
        monkeypatch.setattr(
            usage_ingest,
            "run",
            lambda **kwargs: {
                "disabled": False,
                "dry_run": kwargs.get("dry_run", False),
                "files_scanned": 7,
                "rows_read": 20,
                "rows_appended": 0,
                "rows_skipped": 20,
                "ledger": "/tmp/ingest.jsonl",
                "state": "/tmp/state.json",
                "per_source": {},
            },
        )
        result = _invoke(["backfill", "--dry-run"])
        assert result.exit_code == 0, result.output
        assert "将要写入" in result.output
        assert "--dry-run" in result.output

    def test_disabled_ledger_says_nothing_was_written(self, monkeypatch):
        monkeypatch.setattr(
            usage_ingest,
            "run",
            lambda **kwargs: {
                "disabled": True,
                "dry_run": False,
                "ledger": "/tmp/ingest.jsonl",
                "state": "/tmp/state.json",
                "per_source": {},
            },
        )
        result = _invoke(["backfill"])
        assert result.exit_code == 0, result.output
        assert "什么都没写" in result.output
