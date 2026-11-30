"""#9 陈旧误报 ``observer-slots.json`` 幂等清洗与原子备份/还原服务。

本模块严格只做读/写 ``observer-slots.json`` 的幂等数据纠偏与独立校验还原：
- 默认 ``dry_run=True``（零磁盘写入），显式 ``apply=True`` 才原子落盘；
- 调用与后端 ``workbench._has_trailing_unanswered_card`` 同源的
  ``session_observer.records_have_trailing_unanswered_card`` 判定末尾未作答交互卡，
  凡存在真实未作答交互卡者无条件跳过（0 误伤）；
- 写盘前逐文件原子备份至 ``<backup_root>/files/<family>/<session_id>/observer-slots.json``，
  并生成带前后 SHA-256 的 ``manifest.json``；
- 独立还原入口在还原前逐文件校验 ``sha256 == sha256_before``，还原后二次回读校验
  ``restored_count == manifest.affected_count`` 与 ``sha256_restored == sha256_before``。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from frago.server.services import session_observer
from frago.session import adapters
from frago.session.storage import get_session_base_dir
from frago.session.unified_record import UnifiedRecord

SCRIPT_VERSION = "1.0.0"

FAMILY_DIRS: tuple[str, ...] = ("claude", "opencode", "codex", "coreagent", "agy")
_DIR_TO_FAMILY: dict[str, str] = {
    "claude": "claude-code",
    "opencode": "opencode",
    "codex": "codex",
    "coreagent": "coreagent",
    "agy": "agy",
}


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.tmp.{os.getpid()}")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, target)
    except Exception:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


@contextlib.contextmanager
def _scoped_session_dir(session_base_dir: Path) -> Iterator[None]:
    prev = os.environ.get("FRAGO_SESSION_DIR")
    os.environ["FRAGO_SESSION_DIR"] = str(session_base_dir)
    try:
        yield
    finally:
        if prev is None:
            os.environ.pop("FRAGO_SESSION_DIR", None)
        else:
            os.environ["FRAGO_SESSION_DIR"] = prev


def _has_trailing_unanswered_card_for_session(
    session_base_dir: Path,
    family_dir: str,
    session_id: str,
) -> bool:
    """调用与后端同源的 ``records_have_trailing_unanswered_card`` 检查末轮是否存在未答交互卡。"""
    family = _DIR_TO_FAMILY[family_dir]
    recs: list[UnifiedRecord] = []
    with _scoped_session_dir(session_base_dir):
        try:
            adapter = adapters.get_adapter(family)
            recs = list(adapter.to_unified(session_id, 0, 50, tail=True))
        except Exception:  # noqa: BLE001
            recs = []
    if not recs:
        raw_path = session_base_dir / family_dir / session_id / "raw.jsonl"
        if raw_path.is_file():
            try:
                lines = raw_path.read_text(encoding="utf-8", errors="replace").splitlines()[-50:]
                parsed: list[UnifiedRecord] = []
                for idx, line in enumerate(lines):
                    if not line.strip():
                        continue
                    obj = json.loads(line)
                    if isinstance(obj, dict) and "kind" in obj and isinstance(obj.get("payload"), dict):
                        parsed.append(
                            UnifiedRecord(
                                id=str(obj.get("id") or f"raw:{idx}"),
                                session_id=session_id,
                                group_id=obj.get("group_id"),
                                seq=int(obj.get("seq", idx)),
                                ts=int(obj.get("ts", 0)),
                                kind=obj["kind"],
                                agent_path=list(obj.get("agent_path") or []),
                                payload=obj["payload"],
                                raw_available=bool(obj.get("raw_available", False)),
                            )
                        )
                recs = parsed
            except Exception:  # noqa: BLE001
                recs = []
    if not recs:
        return False
    return session_observer.records_have_trailing_unanswered_card(recs)


def _clean_slots_payload(raw_data: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """计算需要写入的清洗后对象；若已干净无需修改则返回 ``(None, meta)``。"""
    version_before = raw_data.get("version")
    if version_before == 1:
        working = session_observer._from_v1(raw_data)
    elif version_before == session_observer.SLOTS_VERSION:
        working = json.loads(json.dumps(raw_data, ensure_ascii=False))
    else:
        return None, {"version_before": version_before, "reason": "unsupported_version"}

    transitioned_waiting_tasks = 0
    tasks = working.get("tasks")
    if isinstance(tasks, list):
        new_tasks: list[Any] = []
        for task in tasks:
            if isinstance(task, dict) and task.get("status") == session_observer.TASK_STATUS_WAITING:
                updated = dict(task)
                updated["status"] = session_observer.TASK_STATUS_DONE
                new_tasks.append(updated)
                transitioned_waiting_tasks += 1
            else:
                new_tasks.append(task)
        if transitioned_waiting_tasks:
            working["tasks"] = new_tasks

    raw_decision = working.get("decision")
    cleaned_decision = session_observer._clean_decision_value(raw_decision)
    had_decision = bool(cleaned_decision)
    had_decision_at = working.get("decision_at") is not None
    cleared_decision = False
    if had_decision or (
        transitioned_waiting_tasks > 0
        and (had_decision_at or (isinstance(raw_decision, str) and raw_decision != ""))
    ):
        working["decision"] = ""
        working["decision_at"] = None
        cleared_decision = had_decision

    if transitioned_waiting_tasks == 0 and not had_decision:
        return None, {"version_before": version_before, "reason": "already_clean"}

    return working, {
        "version_before": version_before,
        "transitioned_waiting_tasks": transitioned_waiting_tasks,
        "cleared_decision": cleared_decision,
        "previous_decision": raw_decision if had_decision else "",
    }


def default_backup_dir(now: datetime | None = None) -> Path:
    ts = (now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%SZ")
    return Path.home() / ".frago" / "backups" / f"observer-slots-cleanup-{ts}-{os.getpid()}"


def run_cleanup(
    *,
    session_base_dir: Path | None = None,
    apply: bool = False,
    backup_dir: Path | None = None,
) -> dict[str, Any]:
    """扫描并清洗陈旧误报 ``observer-slots.json``（默认 ``apply=False`` 只读演练）。"""
    base_dir = (session_base_dir or get_session_base_dir()).expanduser().resolve()
    resolved_backup: Path | None = (
        (backup_dir.expanduser().resolve() if backup_dir is not None else default_backup_dir())
        if apply
        else None
    )

    scanned_count = 0
    already_clean_count = 0
    skipped_trailing_card: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    affected_items: list[dict[str, Any]] = []

    for family_dir in FAMILY_DIRS:
        fam_root = base_dir / family_dir
        if not fam_root.is_dir():
            continue
        for sess_dir in sorted(fam_root.iterdir()):
            if not sess_dir.is_dir():
                continue
            slots_path = sess_dir / session_observer.SLOTS_FILENAME
            if not slots_path.is_file():
                continue
            scanned_count += 1
            session_id = sess_dir.name
            try:
                raw_bytes = slots_path.read_bytes()
                raw_data = json.loads(raw_bytes.decode("utf-8"))
            except Exception as exc:  # noqa: BLE001
                errors.append(
                    {
                        "session_id": session_id,
                        "family": family_dir,
                        "src_path": str(slots_path),
                        "error": f"parse_failed: {exc}",
                    }
                )
                continue

            if not isinstance(raw_data, dict):
                errors.append(
                    {
                        "session_id": session_id,
                        "family": family_dir,
                        "src_path": str(slots_path),
                        "error": "invalid_json_root",
                    }
                )
                continue

            cleaned, meta = _clean_slots_payload(raw_data)
            if cleaned is None:
                already_clean_count += 1
                continue

            if _has_trailing_unanswered_card_for_session(base_dir, family_dir, session_id):
                skipped_trailing_card.append(
                    {
                        "session_id": session_id,
                        "family": family_dir,
                        "src_path": str(slots_path),
                    }
                )
                continue

            after_bytes = json.dumps(cleaned, ensure_ascii=False, indent=2).encode("utf-8")
            sha_before = _sha256_bytes(raw_bytes)
            sha_after = _sha256_bytes(after_bytes)
            backup_path_str = ""

            if apply and resolved_backup is not None:
                bpath = resolved_backup / "files" / family_dir / session_id / session_observer.SLOTS_FILENAME
                _atomic_write_bytes(bpath, raw_bytes)
                _atomic_write_bytes(slots_path, after_bytes)
                backup_path_str = str(bpath)

            affected_items.append(
                {
                    "session_id": session_id,
                    "family": family_dir,
                    "src_path": str(slots_path),
                    "backup_path": backup_path_str,
                    "sha256_before": sha_before,
                    "sha256_after": sha_after,
                    "version_before": meta["version_before"],
                    "transitioned_waiting_tasks": meta["transitioned_waiting_tasks"],
                    "cleared_decision": meta["cleared_decision"],
                }
            )

    if apply and resolved_backup is not None:
        manifest = {
            "created_at": datetime.now(UTC).isoformat(),
            "script_version": SCRIPT_VERSION,
            "session_base_dir": str(base_dir),
            "affected_count": len(affected_items),
            "items": [
                {
                    "session_id": item["session_id"],
                    "family": item["family"],
                    "src_path": item["src_path"],
                    "backup_path": item["backup_path"],
                    "sha256_before": item["sha256_before"],
                    "sha256_after": item["sha256_after"],
                }
                for item in affected_items
            ],
        }
        manifest_bytes = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
        _atomic_write_bytes(resolved_backup / "manifest.json", manifest_bytes)

    return {
        "mode": "apply" if apply else "dry-run",
        "script_version": SCRIPT_VERSION,
        "session_base_dir": str(base_dir),
        "backup_dir": str(resolved_backup) if resolved_backup is not None else None,
        "scanned_count": scanned_count,
        "affected_count": len(affected_items),
        "skipped_trailing_card_count": len(skipped_trailing_card),
        "already_clean_count": already_clean_count,
        "error_count": len(errors),
        "items": affected_items,
        "skipped_trailing_card_sessions": skipped_trailing_card,
        "errors": errors,
    }


def run_restore(*, backup_dir: Path, apply: bool = False) -> dict[str, Any]:
    """根据 ``manifest.json`` 与单文件备份执行完整性前置校验与独立还原。"""
    resolved_backup = backup_dir.expanduser().resolve()
    manifest_path = resolved_backup / "manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"backup manifest not found: {manifest_path}")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or not isinstance(manifest.get("items"), list):
        raise ValueError(f"invalid backup manifest format: {manifest_path}")

    expected_count = int(manifest.get("affected_count", -1))
    raw_items: list[dict[str, Any]] = manifest["items"]
    if expected_count != len(raw_items):
        raise ValueError(
            f"manifest affected_count mismatch: {expected_count} != {len(raw_items)}"
        )

    # 还原前严格校验：所有备份文件必须存在且 sha256 == sha256_before，任一失败立即中止
    verified_payloads: list[tuple[dict[str, Any], Path, Path, bytes]] = []
    for item in raw_items:
        bpath = Path(str(item["backup_path"]))
        spath = Path(str(item["src_path"]))
        expected_sha = str(item["sha256_before"])
        if not bpath.is_file():
            raise FileNotFoundError(f"backup file missing: {bpath}")
        payload = bpath.read_bytes()
        actual_sha = _sha256_bytes(payload)
        if actual_sha != expected_sha:
            raise ValueError(
                f"backup integrity check failed for {bpath}: {actual_sha} != {expected_sha}"
            )
        verified_payloads.append((item, spath, bpath, payload))

    restored_items: list[dict[str, Any]] = []
    if apply:
        for item, spath, bpath, payload in verified_payloads:
            _atomic_write_bytes(spath, payload)
            readback_sha = _sha256_bytes(spath.read_bytes())
            if readback_sha != str(item["sha256_before"]):
                raise RuntimeError(
                    f"post-restore sha256 mismatch for {spath}: {readback_sha} != {item['sha256_before']}"
                )
            restored_items.append(
                {
                    "session_id": item["session_id"],
                    "family": item["family"],
                    "src_path": str(spath),
                    "backup_path": str(bpath),
                    "sha256_before": item["sha256_before"],
                    "sha256_restored": readback_sha,
                }
            )
        if len(restored_items) != expected_count:
            raise RuntimeError(
                f"restored_count mismatch: {len(restored_items)} != {expected_count}"
            )
    else:
        for item, spath, bpath, _ in verified_payloads:
            restored_items.append(
                {
                    "session_id": item["session_id"],
                    "family": item["family"],
                    "src_path": str(spath),
                    "backup_path": str(bpath),
                    "sha256_before": item["sha256_before"],
                }
            )

    return {
        "mode": "restore-apply" if apply else "restore-dry-run",
        "backup_dir": str(resolved_backup),
        "expected_count": expected_count,
        "verified_count": len(verified_payloads),
        "restored_count": len(restored_items) if apply else 0,
        "items": restored_items,
    }
