"""装机自带员工播种器（`BUILTIN_STARTER_EMPLOYEE_SPECS` + `seed_builtin_employees`）。

严格经由本体服务 :class:`~frago.employee.service.EmployeeOntologyService` 的 ``hire()``
完成影子投影校验与原子落盘，并通过 ``~/.frago/employees/.builtin-seeded.json``
维护按 ``member_post_id`` 粒度的幂等播种账：

- 全新装机首次启动/初始化：开箱即见 ``hr`` 与 ``personal-assistant``；
- 老用户磁盘已有同名文件：仅补记 ``adopted_existing``，字节级零覆盖原文件；
- 用户删除自带员工后：标记仍保留，后续重启/升级绝不强行复活；
- 未来版本增量新增自带员工 ID：不在标记中的新 ID 自动平滑播种。
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from frago.employee.service import EmployeeOntologyService
from frago.employee.store import (
    KERNEL_MODE_FOLLOW_MAIN,
    ROLE_TYPE_EXECUTION,
    ROLE_TYPE_MANAGEMENT,
    employees_dir,
)
from frago.file_guard import atomic_write_text, locked_file

_logger = logging.getLogger(__name__)

BUILTIN_SEED_MARKER_FILENAME: str = ".builtin-seeded.json"
BUILTIN_SEED_SCHEMA_VERSION: int = 1

SEED_STATUS_SEEDED: str = "seeded"
SEED_STATUS_ADOPTED_EXISTING: str = "adopted_existing"

BUILTIN_STARTER_EMPLOYEE_SPECS: tuple[dict[str, Any], ...] = (
    {
        "member_post_id": "hr",
        "title": "雇员招募者",
        "role_type": ROLE_TYPE_EXECUTION,
        "kernel_mode": KERNEL_MODE_FOLLOW_MAIN,
        "description": "根据你的工作与生活需求，协助规划并创建新的数字员工岗位。",
        "work_scope": (
            "围绕你的目标拆解新岗位的职责边界与职能定位（管理或执行），"
            "结合本机已有工作环境撰写清晰、克制的初始岗位设定；仅负责建岗与梳理基础职责，"
            "不替新员工预置未发生的业务细节，新员工上岗后的具体资料与流程由其自身逐步沉淀。"
        ),
        "cwd": "",
        "knowledge_domains": [],
        "recipes": [],
        "data_slots": [],
        "schedule_ids": [],
        "allowed_commands": [],
        "skills": [],
        "reporting_profile": {
            "archetype": "operations_and_org",
            "audience": "owner",
        },
    },
    {
        "member_post_id": "personal-assistant",
        "title": "个人助理",
        "role_type": ROLE_TYPE_MANAGEMENT,
        "kernel_mode": KERNEL_MODE_FOLLOW_MAIN,
        "description": (
            "统筹处理个人生活、日常事务、人际关系与家庭相关的各类事项，"
            "需要专业协助时协调其他数字员工分工配合。"
        ),
        "work_scope": (
            "覆盖个人日常安排、生活与家庭事务、人际往来、健康与财务规划等私人领域事项；"
            "负责帮你理清优先级、跟进进度并在关键节点汇总请示；遇到跨领域专业事项时，"
            "原样转交对口专业员工处理并对照你的原意把关验收，不擅自替专业岗位改写细节。"
        ),
        "cwd": "",
        "knowledge_domains": [],
        "recipes": [],
        "data_slots": [],
        "schedule_ids": [],
        "allowed_commands": [],
        "skills": [],
        "reporting_profile": {
            "archetype": "executive_coordination",
            "audience": "owner",
            "custom_note": "六列标准表与五档状态硬分流；无人值守定时简报禁发交互决策卡。",
        },
    },
)


@dataclass(frozen=True)
class BuiltinEmployeeSeedReport:
    """一次装机自带员工播种执行结果摘要。"""

    seeded: tuple[str, ...] = ()
    adopted_existing: tuple[str, ...] = ()
    skipped: tuple[str, ...] = ()

    def summary(self) -> str:
        parts: list[str] = []
        if self.seeded:
            parts.append(f"seeded={list(self.seeded)}")
        if self.adopted_existing:
            parts.append(f"adopted_existing={list(self.adopted_existing)}")
        if self.skipped:
            parts.append(f"skipped={list(self.skipped)}")
        return ", ".join(parts) if parts else "noop"


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def builtin_seed_marker_path(base_dir: Path | None = None) -> Path:
    """返回装机自带员工播种标记文件路径（`<employees_dir>/.builtin-seeded.json`）。"""
    return employees_dir(base_dir) / BUILTIN_SEED_MARKER_FILENAME


def _read_seed_marker(marker_path: Path) -> dict[str, dict[str, Any]]:
    """读取已播种标记；文件不存在或损坏时安全回退为空字典。"""
    if not marker_path.is_file():
        return {}
    try:
        raw = json.loads(marker_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return {}
        seeded_ids = raw.get("seeded_ids")
        if not isinstance(seeded_ids, dict):
            return {}
        result: dict[str, dict[str, Any]] = {}
        for key, value in seeded_ids.items():
            if isinstance(key, str) and key.strip():
                result[key] = value if isinstance(value, dict) else {"status": str(value)}
        return result
    except Exception as exc:
        _logger.warning("Failed to read builtin employee seed marker %s: %s", marker_path, exc)
        return {}


def _write_seed_marker(marker_path: Path, seeded_ids: Mapping[str, Mapping[str, Any]]) -> None:
    payload = {
        "schema_version": BUILTIN_SEED_SCHEMA_VERSION,
        "seeded_ids": dict(seeded_ids),
    }
    content = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    atomic_write_text(marker_path, content)


def seed_builtin_employees(
    base_dir: Path | None = None,
    *,
    specs: Sequence[Mapping[str, Any]] | None = None,
) -> BuiltinEmployeeSeedReport:
    """幂等播种装机自带员工，确保老用户零覆盖、删除不复活、增量可扩展。"""
    active_specs = tuple(specs) if specs is not None else BUILTIN_STARTER_EMPLOYEE_SPECS
    if not active_specs:
        return BuiltinEmployeeSeedReport()

    target_dir = employees_dir(base_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    marker_path = target_dir / BUILTIN_SEED_MARKER_FILENAME

    seeded: list[str] = []
    adopted_existing: list[str] = []
    skipped: list[str] = []

    with locked_file(marker_path):
        seeded_ids = _read_seed_marker(marker_path)
        marker_dirty = False
        service: EmployeeOntologyService | None = None

        for spec in active_specs:
            post_id = str(spec["member_post_id"])
            if post_id in seeded_ids:
                skipped.append(post_id)
                continue

            post_file = target_dir / f"{post_id}.json"
            if post_file.is_file():
                seeded_ids[post_id] = {
                    "status": SEED_STATUS_ADOPTED_EXISTING,
                    "updated_at": _now_iso(),
                }
                adopted_existing.append(post_id)
                marker_dirty = True
                continue

            if service is None:
                service = EmployeeOntologyService(base_dir=base_dir)

            service.hire(
                post_id,
                title=str(spec["title"]),
                kernel_mode=str(spec.get("kernel_mode", KERNEL_MODE_FOLLOW_MAIN)),
                role_type=spec.get("role_type"),
                description=str(spec.get("description", "")),
                work_scope=str(spec.get("work_scope", "")),
                cwd=str(spec.get("cwd", "")),
                knowledge_domains=list(spec.get("knowledge_domains", ())),
                recipes=list(spec.get("recipes", ())),
                data_slots=list(spec.get("data_slots", ())),
                schedule_ids=list(spec.get("schedule_ids", ())),
                allowed_commands=list(spec.get("allowed_commands", ())),
                skills=list(spec.get("skills", ())),
                reporting_profile=spec.get("reporting_profile"),
            )
            seeded_ids[post_id] = {
                "status": SEED_STATUS_SEEDED,
                "updated_at": _now_iso(),
            }
            seeded.append(post_id)
            marker_dirty = True

        if marker_dirty:
            _write_seed_marker(marker_path, seeded_ids)

    return BuiltinEmployeeSeedReport(
        seeded=tuple(seeded),
        adopted_existing=tuple(adopted_existing),
        skipped=tuple(skipped),
    )


__all__ = [
    "BUILTIN_SEED_MARKER_FILENAME",
    "BUILTIN_SEED_SCHEMA_VERSION",
    "BUILTIN_STARTER_EMPLOYEE_SPECS",
    "SEED_STATUS_ADOPTED_EXISTING",
    "SEED_STATUS_SEEDED",
    "BuiltinEmployeeSeedReport",
    "builtin_seed_marker_path",
    "seed_builtin_employees",
]
