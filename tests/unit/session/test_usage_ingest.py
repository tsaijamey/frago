"""回填 ingest 的单元测试。

三个源都在 ``tmp_path`` 里造假数据：NEVER 读真实 ``~/.claude/projects``、
``~/.frago/coreagent``、``~/.gemini/antigravity-cli``。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from frago.session import usage_ingest as ingest
from frago.session.usage_ledger import append, iter_rows


@pytest.fixture
def paths(tmp_path):
    return {
        "ledger": tmp_path / "usage" / "ingest.jsonl",
        "state": tmp_path / "usage" / "state.json",
        "agy": tmp_path / "brain",
        "claude": tmp_path / "claude",
        "coreagent": tmp_path / "coreagent",
        "employees": tmp_path / "employees",
    }


def _roots(paths):
    return {
        "agy": paths["agy"],
        "claude": paths["claude"],
        "coreagent": paths["coreagent"],
    }


def _write_jsonl(path: Path, records: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")


def _agy_record(step: int, ts: str, input_tokens: int = 100, cache_read: int = 0) -> dict:
    return {
        "step_index": step,
        "source": "MODEL",
        "type": "PLANNER_RESPONSE",
        "status": "DONE",
        "created_at": ts,
        "model": "gemini-4-neon-high",
        "input_tokens": input_tokens,
        "cache_read_tokens": cache_read,
        "output_tokens": 10,
    }


def _assistant(ts: str, message_id: str | None, **usage) -> dict:
    message: dict = {
        "usage": {
            "input_tokens": usage.get("input", 1),
            "output_tokens": usage.get("output", 2),
            "cache_creation_input_tokens": usage.get("cache_creation", 0),
            "cache_read_input_tokens": usage.get("cache_read", 3),
        },
        "model": usage.get("model", "deepseek-flash"),
    }
    if message_id:
        message["id"] = message_id
    return {
        "type": "assistant",
        "timestamp": ts,
        "sessionId": usage.get("session_id", "sess-1"),
        "cwd": "/tmp/proj",
        "message": message,
    }


def _run(paths, **kwargs):
    return ingest.run(
        ledger_path=paths["ledger"],
        state_path=paths["state"],
        roots=_roots(paths),
        employees_root=paths["employees"],
        **kwargs,
    )


class TestAgySource:
    def test_flat_token_fields_are_read_without_usage_object(self, paths):
        _write_jsonl(
            paths["agy"] / "conv-a" / ".system_generated" / "logs" / "transcript.jsonl",
            [
                _agy_record(1, "2026-12-02T10:00:00Z", input_tokens=457, cache_read=46208),
                _agy_record(2, "2026-12-02T10:01:00Z", input_tokens=100),
                {"step_index": 3, "type": "USER_MESSAGE", "created_at": "2026-12-02T10:02:00Z"},
            ],
        )
        summary = _run(paths)
        assert summary["per_source"]["agy"]["rows_appended"] == 2
        rows = list(iter_rows(paths=[paths["ledger"]]))
        first = rows[0]
        assert first["kernel"] == "agy"
        assert first["provider"] == "google"
        assert first["model"] == "gemini-4-neon-high"
        assert first["tokens"] == {
            "input": 457,
            "output": 10,
            "cache_creation": 0,
            "cache_read": 46208,
        }
        assert first["source_ref"] == "transcript.jsonl#step_index=1"

    def test_same_step_index_counted_once(self, paths):
        _write_jsonl(
            paths["agy"] / "conv-a" / ".system_generated" / "logs" / "transcript.jsonl",
            [
                _agy_record(7, "2026-12-02T10:00:00Z"),
                _agy_record(7, "2026-12-02T10:00:00Z"),
            ],
        )
        assert _run(paths)["per_source"]["agy"]["rows_appended"] == 1

    def test_falls_back_to_transcript_full(self, paths):
        _write_jsonl(
            paths["agy"] / "conv-b" / ".system_generated" / "logs" / "transcript_full.jsonl",
            [_agy_record(1, "2026-12-02T10:00:00Z")],
        )
        assert _run(paths)["per_source"]["agy"]["rows_appended"] == 1


class TestMessageUsageSources:
    def test_duplicate_message_id_is_one_call(self, paths):
        """同一次回复会重复落多行——按 message.id 去重，这是最容易踩的坑。"""
        _write_jsonl(
            paths["claude"] / "proj" / "s1.jsonl",
            [
                _assistant("2026-12-02T10:00:00Z", "msg_1"),
                _assistant("2026-12-02T10:00:00Z", "msg_1"),
                _assistant("2026-12-02T10:00:00Z", "msg_1"),
            ],
        )
        summary = _run(paths)
        assert summary["per_source"]["claude"]["rows_read"] == 3
        assert summary["per_source"]["claude"]["rows_appended"] == 1
        assert summary["per_source"]["claude"]["rows_skipped"] == 2

    def test_missing_message_id_uses_stable_fallback(self, paths):
        _write_jsonl(
            paths["coreagent"] / "proj" / "core_1.jsonl",
            [_assistant("2026-12-02T10:00:00Z", None, session_id="core_1")],
        )
        first = _run(paths)
        second = _run(paths)
        assert first["per_source"]["coreagent"]["rows_appended"] == 1
        assert second["per_source"]["coreagent"]["rows_appended"] == 0

    def test_zero_token_rows_are_not_calls(self, paths):
        _write_jsonl(
            paths["claude"] / "proj" / "s1.jsonl",
            [
                _assistant(
                    "2026-12-02T10:00:00Z",
                    "msg_zero",
                    input=0,
                    output=0,
                    cache_creation=0,
                    cache_read=0,
                    model="<synthetic>",
                )
            ],
        )
        assert _run(paths)["per_source"]["claude"]["rows_appended"] == 0

    def test_session_profile_line_supplies_profile_id(self, paths):
        _write_jsonl(
            paths["coreagent"] / "proj" / "core_9.jsonl",
            [
                {"type": "session-profile", "profileId": "p-deepseek"},
                _assistant("2026-12-02T10:00:00Z", "msg_9", session_id="core_9"),
            ],
        )
        _run(paths)
        row = next(iter(iter_rows(paths=[paths["ledger"]])))
        assert row["profile_id"] == "p-deepseek"
        assert row["kernel"] == "coreagent"


class TestEmployeeAttribution:
    def test_known_session_maps_to_employee(self, paths):
        paths["employees"].mkdir(parents=True, exist_ok=True)
        (paths["employees"] / "frago-ops.json").write_text(
            json.dumps({"member_post_id": "frago-ops", "active_session_ids": ["sess-1"]}),
            encoding="utf-8",
        )
        _write_jsonl(
            paths["claude"] / "proj" / "s1.jsonl",
            [_assistant("2026-12-02T10:00:00Z", "msg_1")],
        )
        _run(paths)
        assert next(iter(iter_rows(paths=[paths["ledger"]])))["employee"] == "frago-ops"

    def test_unknown_session_stays_null(self, paths):
        _write_jsonl(
            paths["claude"] / "proj" / "s1.jsonl",
            [_assistant("2026-12-02T10:00:00Z", "msg_1", session_id="stranger")],
        )
        _run(paths)
        assert next(iter(iter_rows(paths=[paths["ledger"]])))["employee"] is None


class TestProviderInference:
    @pytest.mark.parametrize(
        ("model", "expected"),
        [
            ("claude-opus-5-5", "anthropic"),
            ("gemini-4-neon-high", "google"),
            ("deepseek-flash", "deepseek"),
            ("qwen3-max", "aliyun"),
            ("mystery-model", None),
            (None, None),
        ],
    )
    def test_infer_from_model_name(self, model, expected):
        assert ingest.infer_provider(model) == expected

    def test_profile_endpoint_type_wins(self):
        providers = {"p1": "deepseek"}
        assert ingest.infer_provider("claude-opus-5-5", "p1", providers) == "deepseek"

    def test_official_profile_is_not_a_provider(self, monkeypatch):
        monkeypatch.setattr(
            ingest, "_profile_providers", lambda: {}, raising=True
        )
        assert ingest.infer_provider("gemini-4", "p-official", {}) == "google"


class TestIdempotency:
    def test_two_runs_produce_the_same_ledger(self, paths):
        _write_jsonl(
            paths["agy"] / "conv-a" / ".system_generated" / "logs" / "transcript.jsonl",
            [_agy_record(1, "2026-12-02T10:00:00Z"), _agy_record(2, "2026-12-02T10:01:00Z")],
        )
        _write_jsonl(
            paths["claude"] / "proj" / "s1.jsonl",
            [_assistant("2026-12-02T10:00:00Z", "msg_1")],
        )
        first = _run(paths)
        lines_first = paths["ledger"].read_text(encoding="utf-8").splitlines()
        second = _run(paths)
        lines_second = paths["ledger"].read_text(encoding="utf-8").splitlines()
        assert first["rows_appended"] == 3
        assert second["rows_appended"] == 0
        assert lines_first == lines_second

    def test_incremental_run_only_reads_new_lines(self, paths):
        transcript = paths["agy"] / "conv-a" / ".system_generated" / "logs" / "transcript.jsonl"
        _write_jsonl(transcript, [_agy_record(1, "2026-12-02T10:00:00Z")])
        _run(paths)
        _write_jsonl(
            transcript,
            [_agy_record(1, "2026-12-02T10:00:00Z"), _agy_record(2, "2026-12-02T10:05:00Z")],
        )
        summary = _run(paths)
        assert summary["per_source"]["agy"]["rows_read"] == 1
        assert summary["per_source"]["agy"]["rows_appended"] == 1

    def test_partial_trailing_line_is_not_consumed(self, paths):
        logs = paths["agy"] / "conv-a" / ".system_generated" / "logs"
        logs.mkdir(parents=True)
        transcript = logs / "transcript.jsonl"
        complete = json.dumps(_agy_record(1, "2026-12-02T10:00:00Z"))
        transcript.write_text(complete + "\n" + '{"step_index": 2, "type": "PLANNER', encoding="utf-8")
        assert _run(paths)["per_source"]["agy"]["rows_appended"] == 1
        # 半行补齐之后，下一位读者能读到最后那一次调用。
        transcript.write_text(
            complete + "\n" + json.dumps(_agy_record(2, "2026-12-02T10:05:00Z")) + "\n",
            encoding="utf-8",
        )
        assert _run(paths)["per_source"]["agy"]["rows_appended"] == 1

    def test_dry_run_writes_nothing(self, paths):
        _write_jsonl(
            paths["claude"] / "proj" / "s1.jsonl",
            [_assistant("2026-12-02T10:00:00Z", "msg_1")],
        )
        summary = _run(paths, dry_run=True)
        assert summary["rows_appended"] == 1
        assert not paths["ledger"].exists()
        assert not paths["state"].exists()

    def test_disabled_switch_writes_nothing(self, paths, monkeypatch):
        monkeypatch.setenv("FRAGO_USAGE_LEDGER", "off")
        _write_jsonl(
            paths["claude"] / "proj" / "s1.jsonl",
            [_assistant("2026-12-02T10:00:00Z", "msg_1")],
        )
        summary = _run(paths)
        assert summary["disabled"] is True
        assert not paths["ledger"].exists()


class TestExistingIdsAreRespected:
    def test_hand_appended_row_is_not_duplicated(self, paths):
        row = {
            "id": "already-there",
            "ts": "2026-12-02T10:00:00Z",
            "day": "2026-12-02",
            "kernel": "claude",
            "tokens": {"input": 1, "output": 1, "cache_creation": 0, "cache_read": 1},
            "total": 3,
        }
        append([row], paths["ledger"])
        _write_jsonl(
            paths["claude"] / "proj" / "s1.jsonl",
            [_assistant("2026-12-02T10:00:00Z", "msg_1")],
        )
        summary = _run(paths)
        assert summary["rows_appended"] == 1
        assert len(paths["ledger"].read_text(encoding="utf-8").splitlines()) == 2


class TestSourcesReport:
    def test_reports_files_and_compaction_gap(self, paths):
        _write_jsonl(
            paths["claude"] / "proj" / "s1.jsonl",
            [
                _assistant("2026-12-02T10:00:00Z", "msg_1"),
                {"type": "system", "subtype": "compact_boundary"},
            ],
        )
        _run(paths)
        report = ingest.sources(
            ledger_path=paths["ledger"],
            state_path=paths["state"],
            roots=_roots(paths),
        )
        by_source = {entry["source"]: entry for entry in report}
        assert by_source["claude"]["files"] == 1
        assert by_source["claude"]["ledger_rows"] == 1
        assert by_source["claude"]["compacted_sessions"] == 1
        assert "不可知" in by_source["claude"]["backfill_gap"]
        assert by_source["agy"]["ledger_rows"] == 0


class TestBackupFallback:
    def test_backup_used_only_when_native_missing(self, tmp_path):
        brain = tmp_path / "brain"
        _write_jsonl(
            brain / "conv-native" / ".system_generated" / "logs" / "transcript.jsonl",
            [_agy_record(1, "2026-12-02T10:00:00Z")],
        )
        backup = tmp_path / "sessions" / "agy"
        _write_jsonl(backup / "conv-gone" / "raw.jsonl", [_agy_record(1, "2026-12-02T10:00:00Z")])
        _write_jsonl(backup / "conv-native" / "raw.jsonl", [_agy_record(1, "2026-12-02T10:00:00Z")])
        files = list(ingest._iter_source_files("agy", brain, backup))
        ids = sorted(session_id for _path, session_id in files)
        assert ids == ["conv-gone", "conv-native"]
