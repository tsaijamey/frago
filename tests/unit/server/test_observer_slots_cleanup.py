"""#9 陈旧误报 observer-slots.json 幂等清洗与独立还原单元测试。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from frago.server.services import observer_slots_cleanup as cleanup_svc
from frago.server.services import session_observer


def _write_json(path: Path, obj: dict[str, Any]) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8")
    path.write_bytes(raw)
    return raw


def _write_agy_raw(session_dir: Path, records: list[dict[str, Any]]) -> None:
    session_dir.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(r, ensure_ascii=False) for r in records]
    (session_dir / "raw.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class TestObserverSlotsCleanupAndRestore:
    def test_dry_run_makes_zero_disk_changes(self, tmp_path: Path) -> None:
        base = tmp_path / "sessions"
        stale_dir = base / "agy" / "agy-20261130-000001-stale001"
        slots_path = stale_dir / "observer-slots.json"
        orig_bytes = _write_json(
            slots_path,
            {
                "version": 2,
                "session_id": "agy-20261130-000001-stale001",
                "family": "agy",
                "decision": "等待确认过期问题",
                "decision_at": 123456,
                "tasks": [
                    {"id": "T1", "title": "任务", "status": "waiting", "actor": "主会话", "conclusion": ""}
                ],
                "custom_keep": "keep-me",
            },
        )
        _write_agy_raw(
            stale_dir,
            [
                {"kind": "user.say", "seq": 0, "ts": 1000, "payload": {"text": "总结一下"}},
                {"kind": "agent.say", "seq": 1, "ts": 2000, "payload": {"text": "全部完成。"}},
            ],
        )

        report = cleanup_svc.run_cleanup(session_base_dir=base, apply=False)
        assert report["mode"] == "dry-run"
        assert report["scanned_count"] == 1
        assert report["affected_count"] == 1
        assert report["backup_dir"] is None
        assert slots_path.read_bytes() == orig_bytes

    def test_apply_idempotency_v1_and_trailing_card_zero_false_clean_and_restore(
        self, tmp_path: Path
    ) -> None:
        base = tmp_path / "sessions"
        backup_root = tmp_path / "backups" / "run-1"

        # 1) v2 陈旧 waiting + decision（普通陈述结尾 -> 应清洗）
        s1_dir = base / "agy" / "agy-20261130-000001-stalev2"
        s1_path = s1_dir / "observer-slots.json"
        s1_before = _write_json(
            s1_path,
            {
                "version": 2,
                "session_id": "agy-20261130-000001-stalev2",
                "family": "agy",
                "anchor": {"seq": 0, "text": "做完件事"},
                "decision": "旧等待问题",
                "decision_at": 9999,
                "tasks": [
                    {"id": "T1", "title": "步骤1", "status": "waiting", "actor": "主会话", "conclusion": "旧"},
                    {"id": "T2", "title": "步骤2", "status": "done", "actor": "主会话", "conclusion": "好"},
                ],
                "happened": ["做了1", "做了2"],
            },
        )
        _write_agy_raw(
            s1_dir,
            [
                {"kind": "user.say", "seq": 0, "ts": 1000, "payload": {"text": "做完"}},
                {"kind": "agent.say", "seq": 1, "ts": 2000, "payload": {"text": "已经做完了。"}},
            ],
        )

        # 2) v1 陈旧 slots（经 _from_v1 兼容，decision 非空 -> 应清洗）
        s2_dir = base / "claude" / "11111111-1111-1111-1111-111111111111"
        s2_path = s2_dir / "observer-slots.json"
        s2_before = _write_json(
            s2_path,
            {
                "version": 1,
                "session_id": "11111111-1111-1111-1111-111111111111",
                "family": "claude-code",
                "output": "已输出报告",
                "output_at": 5000,
                "decision": "v1 过期决策",
                "decision_at": 4000,
                "tasks": [{"id": "T1", "title": "v1任务", "status": "waiting", "actor": "主会话", "conclusion": ""}],
                "happened": ["v1历史"],
            },
        )

        # 3) 真实末尾未作答交互卡（必须 0 误伤跳过）
        s3_dir = base / "agy" / "agy-20261130-000002-realcard"
        s3_path = s3_dir / "observer-slots.json"
        s3_before = _write_json(
            s3_path,
            {
                "version": 2,
                "session_id": "agy-20261130-000002-realcard",
                "family": "agy",
                "decision": "采用方案 A 还是 B？",
                "decision_at": 7777,
                "tasks": [{"id": "T1", "title": "选型", "status": "waiting", "actor": "主会话", "conclusion": ""}],
            },
        )
        card_body = json.dumps(
            {
                "frago_ui_component": "decision-card",
                "data": {
                    "type": "single-choice",
                    "question": "采用方案 A 还是 B？",
                    "options": [{"key": "A", "label": "方案A"}, {"key": "B", "label": "方案B"}],
                },
            },
            ensure_ascii=False,
        )
        _write_agy_raw(
            s3_dir,
            [
                {"kind": "user.say", "seq": 0, "ts": 1000, "payload": {"text": "帮我选型"}},
                {"kind": "tool.result", "seq": 1, "ts": 2000, "payload": {"status": "ok", "body": card_body}},
            ],
        )

        # 4) 已经干净的会话（跳过）
        s4_dir = base / "coreagent" / "core_clean000000000000000000000001"
        s4_path = s4_dir / "observer-slots.json"
        s4_before = _write_json(
            s4_path,
            {
                "version": 2,
                "session_id": "core_clean000000000000000000000001",
                "family": "coreagent",
                "decision": "",
                "decision_at": None,
                "tasks": [{"id": "T1", "title": "已完成", "status": "done", "actor": "主会话", "conclusion": "好"}],
            },
        )

        # 第一次 --apply
        res1 = cleanup_svc.run_cleanup(session_base_dir=base, apply=True, backup_dir=backup_root)
        assert res1["mode"] == "apply"
        assert res1["scanned_count"] == 4
        assert res1["affected_count"] == 2
        assert res1["skipped_trailing_card_count"] == 1
        assert res1["already_clean_count"] == 1
        assert res1["error_count"] == 0

        # 验证清洗结果与保留字段
        s1_after = json.loads(s1_path.read_text(encoding="utf-8"))
        assert s1_after["decision"] == ""
        assert s1_after["decision_at"] is None
        assert [t["status"] for t in s1_after["tasks"]] == ["done", "done"]
        assert s1_after["happened"] == ["做了1", "做了2"]

        s2_after = json.loads(s2_path.read_text(encoding="utf-8"))
        assert s2_after["version"] == session_observer.SLOTS_VERSION
        assert s2_after["decision"] == ""
        assert s2_after["decision_at"] is None
        assert s2_after["tasks"][0]["status"] == "done"
        assert s2_after["tail"] == {"kind": "output", "text": "已输出报告"}

        # 真实卡会话 0 误伤，一字节未改
        assert s3_path.read_bytes() == s3_before
        assert s4_path.read_bytes() == s4_before

        # 验证原子备份目录布局与 manifest.json
        manifest_path = backup_root / "manifest.json"
        assert manifest_path.is_file()
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        assert manifest["affected_count"] == 2
        assert manifest["session_base_dir"] == str(base.resolve())
        for item in manifest["items"]:
            bpath = Path(item["backup_path"])
            spath = Path(item["src_path"])
            assert bpath.is_file()
            assert bpath == backup_root / "files" / item["family"] / item["session_id"] / "observer-slots.json"
            assert _sha256(bpath) == item["sha256_before"]
            assert _sha256(spath) == item["sha256_after"]

        # 严格幂等：第二次 --apply 改动数必须为 0
        res2 = cleanup_svc.run_cleanup(
            session_base_dir=base,
            apply=True,
            backup_dir=tmp_path / "backups" / "run-2",
        )
        assert res2["affected_count"] == 0
        assert res2["skipped_trailing_card_count"] == 1
        assert res2["already_clean_count"] == 3

        # 独立还原演练：先 --dry-run 再 --apply
        rest_dry = cleanup_svc.run_restore(backup_dir=backup_root, apply=False)
        assert rest_dry["mode"] == "restore-dry-run"
        assert rest_dry["verified_count"] == 2
        assert rest_dry["restored_count"] == 0

        rest_apply = cleanup_svc.run_restore(backup_dir=backup_root, apply=True)
        assert rest_apply["mode"] == "restore-apply"
        assert rest_apply["restored_count"] == 2
        assert s1_path.read_bytes() == s1_before
        assert s2_path.read_bytes() == s2_before

    def test_restore_aborts_when_backup_sha256_corrupted(self, tmp_path: Path) -> None:
        base = tmp_path / "sessions"
        backup_root = tmp_path / "backups" / "corrupt"
        s_dir = base / "agy" / "agy-20261130-000003-corrupt"
        s_path = s_dir / "observer-slots.json"
        _write_json(
            s_path,
            {
                "version": 2,
                "session_id": "agy-20261130-000003-corrupt",
                "family": "agy",
                "decision": "待清空",
                "tasks": [{"id": "T1", "title": "旧", "status": "waiting", "actor": "主会话", "conclusion": ""}],
            },
        )
        res = cleanup_svc.run_cleanup(session_base_dir=base, apply=True, backup_dir=backup_root)
        assert res["affected_count"] == 1
        bpath = Path(res["items"][0]["backup_path"])
        bpath.write_text("{tampered}", encoding="utf-8")

        with pytest.raises(ValueError, match="backup integrity check failed"):
            cleanup_svc.run_restore(backup_dir=backup_root, apply=True)

    def test_placeholder_decision_values_are_not_counted_as_stale(self, tmp_path: Path) -> None:
        base = tmp_path / "sessions"
        for idx, placeholder in enumerate(("暂无", "null", "none", "None")):
            s_dir = base / "agy" / f"agy-20261130-00000{idx}-ph"
            _write_json(
                s_dir / "observer-slots.json",
                {
                    "version": 2,
                    "session_id": f"agy-20261130-00000{idx}-ph",
                    "family": "agy",
                    "decision": placeholder,
                    "tasks": [
                        {"id": "T1", "title": "已完成", "status": "done", "actor": "主会话", "conclusion": "ok"}
                    ],
                },
            )
        report = cleanup_svc.run_cleanup(session_base_dir=base, apply=False)
        assert report["scanned_count"] == 4
        assert report["affected_count"] == 0
        assert report["already_clean_count"] == 4
