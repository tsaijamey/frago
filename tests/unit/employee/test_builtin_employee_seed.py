"""装机自带员工播种机制单元测试（PM-RELEASE-20261204-BUILTIN-EMPLOYEES-1）。

所有测试均在 ``tmp_path`` 隔离目录内执行，严禁触碰本机 ``~/.frago/employees/``。
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from frago.employee import (
    BUILTIN_SEED_MARKER_FILENAME,
    BUILTIN_STARTER_EMPLOYEE_SPECS,
    SEED_STATUS_ADOPTED_EXISTING,
    SEED_STATUS_SEEDED,
    EmployeeOntologyService,
    builtin_seed_marker_path,
    delete_post,
    get_post,
    list_posts,
    seed_builtin_employees,
)
from frago.server.routes.employees import router as employees_router

EXPECTED_HR_SPEC: dict[str, Any] = {
    "member_post_id": "hr",
    "title": "雇员招募者",
    "role_type": "execution",
    "kernel_mode": "follow_main",
    "description": "根据你的工作与生活需求，协助规划并创建新的数字员工岗位。",
    "work_scope": (
        "围绕你的目标拆解新岗位的职责边界与职能定位（管理或执行），"
        "结合本机已有工作环境撰写清晰、克制的初始岗位设定；仅负责建岗与梳理基础职责，"
        "不替新员工预置未发生的业务细节，新员工上岗后的具体资料与流程由其自身逐步沉淀。"
    ),
}

EXPECTED_PA_SPEC: dict[str, Any] = {
    "member_post_id": "personal-assistant",
    "title": "个人助理",
    "role_type": "management",
    "kernel_mode": "follow_main",
    "description": (
        "统筹处理个人生活、日常事务、人际关系与家庭相关的各类事项，"
        "需要专业协助时协调其他数字员工分工配合。"
    ),
    "work_scope": (
        "覆盖个人日常安排、生活与家庭事务、人际往来、健康与财务规划等私人领域事项；"
        "负责帮你理清优先级、跟进进度并在关键节点汇总请示；遇到跨领域专业事项时，"
        "原样转交对口专业员工处理并对照你的原意把关验收，不擅自替专业岗位改写细节。"
    ),
}


def _isolate_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    emp_dir = tmp_path / "employees"
    monkeypatch.setenv("FRAGO_HOME", str(tmp_path))
    monkeypatch.setenv("FRAGO_EMPLOYEES_DIR", str(emp_dir))
    return emp_dir


def _make_client() -> TestClient:
    app = FastAPI()
    app.include_router(employees_router, prefix="/api")
    return TestClient(app)


def test_fresh_install_seeds_hr_and_personal_assistant_via_ontology(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """1. 全新空目录首次播种：经本体服务落盘、文案逐字一致、四类资源绑定为空。"""
    emp_dir = _isolate_env(tmp_path, monkeypatch)

    hire_calls: list[str] = []
    orig_hire = EmployeeOntologyService.hire

    def _spy_hire(self: EmployeeOntologyService, member_post_id: str, **kwargs: Any):
        hire_calls.append(member_post_id)
        return orig_hire(self, member_post_id, **kwargs)

    monkeypatch.setattr(EmployeeOntologyService, "hire", _spy_hire)

    report = seed_builtin_employees()

    assert report.seeded == ("hr", "personal-assistant")
    assert report.adopted_existing == ()
    assert report.skipped == ()
    assert hire_calls == ["hr", "personal-assistant"]

    # 验证本体图谱可正常投影两个岗位
    svc = EmployeeOntologyService()
    _, projections = svc.build_runtime_graph()
    assert set(projections.keys()) == {"hr", "personal-assistant"}

    for expected in (EXPECTED_HR_SPEC, EXPECTED_PA_SPEC):
        record = get_post(expected["member_post_id"])
        assert record is not None
        assert record.title == expected["title"]
        assert record.role_type == expected["role_type"]
        assert record.kernel_mode == "follow_main"
        assert record.description == expected["description"]
        assert record.work_scope == expected["work_scope"]
        assert record.cwd == ""
        assert record.knowledge_domains == []
        assert record.recipes == []
        assert record.data_slots == []
        assert record.schedule_ids == []
        assert record.allowed_commands == []
        assert record.skills == []

    # 校验标记文件内容
    marker_path = builtin_seed_marker_path()
    assert marker_path == emp_dir / BUILTIN_SEED_MARKER_FILENAME
    marker = json.loads(marker_path.read_text(encoding="utf-8"))
    assert marker["seeded_ids"]["hr"]["status"] == SEED_STATUS_SEEDED
    assert marker["seeded_ids"]["personal-assistant"]["status"] == SEED_STATUS_SEEDED


def test_existing_user_files_are_never_overwritten(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """2. 老用户零覆盖：磁盘已有同名文件时字节级不变，并写入 adopted_existing 标记。"""
    emp_dir = _isolate_env(tmp_path, monkeypatch)
    emp_dir.mkdir(parents=True, exist_ok=True)

    custom_hr_raw = json.dumps(
        {
            "member_post_id": "hr",
            "title": "我的自定义招聘官",
            "agent_kernel": "claude",
            "kernel_mode": "pinned",
            "role_type": "execution",
            "description": "用户手写描述",
            "work_scope": "用户自定义范畴",
            "cwd": "/custom/work",
            "knowledge_domains": ["custom-domain"],
            "recipes": [],
            "data_slots": ["~/.frago/data/custom"],
            "schedule_ids": [],
            "active_session_ids": [],
            "allowed_commands": [],
            "skills": [],
            "color": "ocean",
            "created_at": "2026-01-01T00:00:00+00:00",
            "updated_at": "2026-01-01T00:00:00+00:00",
        },
        ensure_ascii=False,
        indent=2,
    )
    custom_pa_raw = json.dumps(
        {
            "member_post_id": "personal-assistant",
            "title": "我的大管家",
            "agent_kernel": "agy",
            "kernel_mode": "follow_main",
            "role_type": "management",
            "description": "私人定制助理",
            "work_scope": "私人定制工作范畴",
            "cwd": "",
            "knowledge_domains": [],
            "recipes": [],
            "data_slots": [],
            "schedule_ids": [],
            "active_session_ids": [],
            "allowed_commands": [],
            "skills": [],
            "color": "violet",
            "created_at": "2026-01-02T00:00:00+00:00",
            "updated_at": "2026-01-02T00:00:00+00:00",
        },
        ensure_ascii=False,
        indent=2,
    )

    hr_path = emp_dir / "hr.json"
    pa_path = emp_dir / "personal-assistant.json"
    hr_path.write_bytes(custom_hr_raw.encode("utf-8"))
    pa_path.write_bytes(custom_pa_raw.encode("utf-8"))

    report = seed_builtin_employees()

    assert report.seeded == ()
    assert report.adopted_existing == ("hr", "personal-assistant")
    assert report.skipped == ()
    assert hr_path.read_bytes() == custom_hr_raw.encode("utf-8")
    assert pa_path.read_bytes() == custom_pa_raw.encode("utf-8")

    marker = json.loads(builtin_seed_marker_path().read_text(encoding="utf-8"))
    assert marker["seeded_ids"]["hr"]["status"] == SEED_STATUS_ADOPTED_EXISTING
    assert marker["seeded_ids"]["personal-assistant"]["status"] == SEED_STATUS_ADOPTED_EXISTING


def test_deleted_builtin_employee_never_resurrects_and_no_stock_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """3. 删除不复活 + 收敛旧空列表补落 stock 回退逻辑。"""
    emp_dir = _isolate_env(tmp_path, monkeypatch)

    first = seed_builtin_employees()
    assert first.seeded == ("hr", "personal-assistant")

    # 删除 hr 后重跑播种，绝不重建 hr
    assert delete_post("hr") is True
    second = seed_builtin_employees()
    assert second.seeded == ()
    assert second.skipped == ("hr", "personal-assistant")
    assert get_post("hr") is None
    assert not (emp_dir / "hr.json").exists()
    assert get_post("personal-assistant") is not None

    # 再删除 personal-assistant 使目录为空，调用列表接口不再复活也不补落 stock
    assert delete_post("personal-assistant") is True
    assert list_posts() == []

    client = _make_client()
    full_res = client.get("/api/employees")
    assert full_res.status_code == 200
    assert full_res.json()["employees"] == []
    assert full_res.json()["total"] == 0

    picker_res = client.get("/api/employees?view=picker")
    assert picker_res.status_code == 200
    assert picker_res.json()["employees"] == []
    assert picker_res.json()["total"] == 0

    assert get_post("stock") is None
    assert get_post("hr") is None
    assert get_post("personal-assistant") is None


def test_incremental_new_builtin_id_seeds_without_touching_previous_ids(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """4. 版本增量新增自带 ID：仅播种新增 ID，已删/已改旧 ID 均不受影响。"""
    emp_dir = _isolate_env(tmp_path, monkeypatch)

    seed_builtin_employees()
    assert delete_post("hr") is True

    # 修改 personal-assistant 内容以验证不被覆盖
    pa_path = emp_dir / "personal-assistant.json"
    pa_data = json.loads(pa_path.read_text(encoding="utf-8"))
    pa_data["title"] = "用户改名后的助理"
    edited_bytes = (json.dumps(pa_data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    pa_path.write_bytes(edited_bytes)

    extended_specs = (
        *BUILTIN_STARTER_EMPLOYEE_SPECS,
        {
            "member_post_id": "writing-coach",
            "title": "写作教练",
            "role_type": "execution",
            "kernel_mode": "follow_main",
            "description": "协助打磨日常文档与写作表达。",
            "work_scope": "负责文章结构梳理、润色与可读性优化。",
            "cwd": "",
            "knowledge_domains": [],
            "recipes": [],
            "data_slots": [],
            "schedule_ids": [],
            "allowed_commands": [],
            "skills": [],
        },
    )

    report = seed_builtin_employees(specs=extended_specs)
    assert report.seeded == ("writing-coach",)
    assert report.skipped == ("hr", "personal-assistant")
    assert report.adopted_existing == ()

    assert get_post("hr") is None
    assert pa_path.read_bytes() == edited_bytes
    coach = get_post("writing-coach")
    assert coach is not None
    assert coach.title == "写作教练"


def test_marker_file_is_isolated_from_list_posts_and_api(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """5. 列表隔离：list_posts() 与 GET /api/employees 不把 .builtin-seeded.json 当作员工。"""
    _isolate_env(tmp_path, monkeypatch)

    seed_builtin_employees()
    assert builtin_seed_marker_path().is_file()

    posts = list_posts()
    assert [p.member_post_id for p in posts] == ["hr", "personal-assistant"]

    client = _make_client()
    for url in ("/api/employees", "/api/employees?view=picker"):
        res = client.get(url)
        assert res.status_code == 200
        body = res.json()
        ids = {item["member_post_id"] for item in body["employees"]}
        assert ids == {"hr", "personal-assistant"}
        assert body["total"] == 2
        assert ".builtin-seeded" not in ids
        assert BUILTIN_SEED_MARKER_FILENAME not in ids


def test_builtin_specs_copy_hygiene_no_machine_specific_terms_or_paths() -> None:
    """6. 文案净度防回归：严禁含不区分大小写的 lenovo / frago / APEXP / tiantongyuan 及本机绝对路径。"""
    forbidden_tokens = ("lenovo", "frago", "apexp", "tiantongyuan")
    abs_path_pattern = re.compile(
        r"(?:/Users/|/home/|/var/|/opt/|/etc/|~/\.[A-Za-z0-9_.-]+|[A-Za-z]:\\)"
    )

    assert len(BUILTIN_STARTER_EMPLOYEE_SPECS) == 2

    for spec in BUILTIN_STARTER_EMPLOYEE_SPECS:
        serialized = json.dumps(spec, ensure_ascii=False)
        lowered = serialized.lower()
        for token in forbidden_tokens:
            assert token not in lowered, (
                f"Builtin spec '{spec.get('member_post_id')}' contains forbidden token '{token}'"
            )
        assert abs_path_pattern.search(serialized) is None, (
            f"Builtin spec '{spec.get('member_post_id')}' contains machine-specific path"
        )
