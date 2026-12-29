"""员工编制（`frago employee`）的读写接口。

一个员工就是 `~/.frago/employees/<编号>.json` 一个文件，领域层已经把读写、领地校验、
业务语境拼装全做完了（:mod:`frago.employee`）。这一层只做三件事：把请求体翻成领域层
的入参、把领域层的异常翻成状态码、把结果原样序列化出去。

装机自带员工由 :func:`~frago.employee.seed_builtin_employees` 经本体服务幂等播种，并受
``~/.frago/employees/.builtin-seeded.json`` 防复活标记约束：全新装机开箱即见默认岗位，
用户删空后列表保持为空，不再强行复活或补落旧保底岗位。

员工编号不存在一律回 404，不新造一个：人以为自己在改某个岗位的领地，实际改的是一个
刚被凭空建出来的同名岗位，两边的期望当场分岔。
"""

from __future__ import annotations

import base64
import binascii
import logging
import os
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from frago.employee import (
    DEFAULT_STOCK_EMPLOYEE_SPEC,
    MAX_AVATAR_UPLOAD_BYTES,
    EmployeeOntologyService,
    EmployeePostRecord,
    employees_dir,
    get_post,
    ledger_summary,
    list_available_resources,
    list_posts,
    load_ledger,
    resolve_avatar_state,
    scan_data_slot_entries,
    seed_builtin_employees,
)
from frago.ontology import ContractViolationError, ProjectionValidationError
from frago.server.services.employee_usage import (
    build_employees_global_summary,
    epoch_ms_to_iso,
    get_employee_last_used_ms_snapshot,
    get_employee_usage_and_work_summary,
)

logger = logging.getLogger(__name__)
router = APIRouter()


class EmployeeUpsertRequest(BaseModel):
    """建或改一个员工编制时交上来的那一份。

    字段与 `EmployeePostRecord` 对齐；``work_scope`` 与 ``cwd`` 给 ``None`` 表示「这一栏
    不动」，沿用磁盘上已有的值——改一条领地绑定不该顺手把岗位的工作范畴抹掉。

    ``member_post_id`` 只在新建那一条路上用得到（改的那条路编号在地址里），所以是可选的。
    """

    member_post_id: str = ""
    title: str
    agent_kernel: str = "claude"
    #: 岗位绑定方式：``follow_main``（随设置页的「默认主 Agent」联动）或 ``pinned``
    #: （长期固定用 agent_kernel）。``None`` = 这一栏不动，沿用磁盘上已有的值。
    kernel_mode: str | None = None
    #: 岗位刚性职能类型：``management`` | ``execution``；``None`` = 这一栏不动，沿用磁盘已有值。
    role_type: str | None = None
    #: 岗位汇报语言档案（引用本体 10 簇之一）；``None`` = 这一栏不动（防旧版前端保存清空）。
    reporting_profile: dict[str, Any] | None = None
    clear_reporting_profile: bool = False
    description: str = ""
    work_scope: str | None = None
    cwd: str | None = None
    knowledge_domains: list[str] = []
    recipes: list[str] = []
    data_slots: list[str] = []
    schedule_ids: list[str] = []
    allowed_commands: list[str] | None = None
    skills: list[str] | None = None
    color: str | None = None


class DataEntryRequest(BaseModel):
    """在某个员工领地里新建/登记一个归档目录。"""

    folder_name: str
    summary: str = ""
    slot_path: str | None = None


class EmployeeAvatarUpdateRequest(BaseModel):
    """保存员工内置头像选定配置（支持第一套 DiceBear Micah 与内置多套风格预设图）。"""

    kind: Literal["micah", "preset"] = "micah"
    seed: str | None = None
    bg_color: str | None = None
    palette_id: str | None = None
    pack_id: str | None = None
    avatar_id: str | None = None


def _data_summary(data_slots: list[str]) -> dict[str, Any]:
    """员工领地的一行总览：几个槽位、每个槽位下有几项、合计几项。

    只数一层，不递归：槽位下那一层就是一件件工作，再往下是每件工作的内部结构，
    对「这个人手上有多厚」这个问题没有增量。
    """
    slots: list[dict[str, Any]] = []
    total = 0
    for slot in data_slots:
        scan = scan_data_slot_entries(slot, limit=0)
        slots.append(
            {
                "slot_path": slot,
                "exists": scan["exists"],
                "entry_count": scan["total_count"],
            }
        )
        total += scan["total_count"]
    return {"slot_count": len(data_slots), "entry_count": total, "slots": slots}


def _data_summary_from_managed(managed_slots: list[dict[str, Any]]) -> dict[str, Any]:
    """由 `inspect_managed_data` 已扫结果直接推导 `data_summary`，避免重复扫盘。"""
    slots: list[dict[str, Any]] = []
    total = 0
    for scan in managed_slots:
        count = int(scan.get("total_count", 0) or 0)
        slots.append(
            {
                "slot_path": scan["slot_path"],
                "exists": bool(scan.get("exists", False)),
                "entry_count": count,
            }
        )
        total += count
    return {"slot_count": len(slots), "entry_count": total, "slots": slots}


def _load_posts() -> list[EmployeePostRecord]:
    """读取全部员工编制；仅在目录为空时按播种标记体系幂等触发装机自带员工播种。"""
    records = list_posts()
    if not records:
        report = seed_builtin_employees()
        if report.seeded:
            records = list_posts()
    return records


def _post_payload(
    record: EmployeePostRecord,
    *,
    with_data_summary: bool = True,
    last_used_at: str | None = None,
    session_counts: dict[str, int] | None = None,
    active_session_ids_override: list[str] | None = None,
    work_summary: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = record.to_dict()
    if active_session_ids_override is not None:
        payload["active_session_ids"] = list(active_session_ids_override)
    payload["avatar_resolved"] = resolve_avatar_state(
        record.member_post_id,
        record.avatar,
        employees_base_dir=employees_dir(),
    )
    payload["last_used_at"] = last_used_at
    if session_counts is not None:
        payload["session_counts"] = session_counts
    if work_summary is not None:
        payload["work_summary"] = work_summary
    if with_data_summary:
        payload["data_summary"] = _data_summary(list(record.data_slots))
    return payload


@router.get("/employees")
async def list_employees(
    view: Literal["full", "picker"] | None = Query(None),
) -> dict[str, Any]:
    """所有员工，默认全量视图（带领地数据总览、会话计数与最近使用时间）；`view=picker` 返回轻视图。

    - `view=picker`：仅读员工编制元数据并合并进程内内存用量快照，绝不同步扫描会话与领地目录，
      保持 `O(员工数)` 常数耗时，专供「新建会话」选择器毫秒级拉取。
    - 默认 / `view=full`：保持 100% 向后兼容；全量计算与 `_data_summary` 全部在线程池内完成。
    """
    if view == "picker":

        def _build_picker() -> dict[str, Any]:
            records = _load_posts()
            last_used_ms = get_employee_last_used_ms_snapshot(records)
            ordered = sorted(
                records,
                key=lambda r: (-(last_used_ms.get(r.member_post_id) or -1), r.member_post_id),
            )
            return {
                "employees": [
                    _post_payload(
                        r,
                        with_data_summary=False,
                        last_used_at=epoch_ms_to_iso(last_used_ms.get(r.member_post_id)),
                    )
                    for r in ordered
                ],
                "total": len(ordered),
            }

        return await run_in_threadpool(_build_picker)

    def _build_full() -> dict[str, Any]:
        records = _load_posts()
        (
            last_used_ms,
            session_counts,
            active_session_ids_by_emp,
            work_summaries,
        ) = get_employee_usage_and_work_summary(records)
        ordered = sorted(
            records,
            key=lambda r: (-(last_used_ms.get(r.member_post_id) or -1), r.member_post_id),
        )
        return {
            "employees": [
                _post_payload(
                    r,
                    with_data_summary=True,
                    last_used_at=epoch_ms_to_iso(last_used_ms.get(r.member_post_id)),
                    session_counts=session_counts.get(
                        r.member_post_id, {"active": 0, "total": 0}
                    ),
                    active_session_ids_override=active_session_ids_by_emp.get(
                        r.member_post_id, []
                    ),
                    work_summary=work_summaries.get(r.member_post_id),
                )
                for r in ordered
            ],
            "total": len(ordered),
            "summary": build_employees_global_summary(ordered, work_summaries),
        }

    return await run_in_threadpool(_build_full)


def _is_session_active(row: dict[str, Any]) -> bool:
    # Contract 1 (Top-1): 严禁将 suspect_stalled 与占位句柄计入活跃数
    if row.get("liveness_tier") == "suspect_stalled" or bool(row.get("is_placeholder_handle")):
        return False
    if row.get("liveness_tier") == "active_running":
        return True
    return (
        row.get("status") == "running"
        or row.get("lifecycle_state") in ("running", "queued")
        or bool(row.get("has_running_worker"))
    )


def _session_activity_ts(row: dict[str, Any]) -> int:
    for key in ("last_reply_at", "last_active_at", "created_at"):
        val = row.get(key)
        if isinstance(val, int | float) and val > 0:
            return int(val)
    return 0


@router.get("/employees/{member_post_id}/sessions")
async def list_employee_sessions(
    member_post_id: str,
    status: Literal["all", "active", "completed"] = Query("all"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> dict[str, Any]:
    """返回指定员工名下的全部历史与运行中会话（复用工作台同源四级血缘判定）。"""
    clean_id = member_post_id.strip()
    record = next(
        (r for r in await run_in_threadpool(list_posts) if r.member_post_id == clean_id),
        None,
    )
    if record is None:
        raise HTTPException(
            status_code=404,
            detail=f"Employee post '{member_post_id}' does not exist.",
        )

    from frago.server.routes.workbench import collect_workbench_session_rows

    raw_rows = await collect_workbench_session_rows(filter_employee_id=clean_id)
    deduped: list[dict[str, Any]] = []
    seen_sids: set[str] = set()
    for row in raw_rows:
        sid = row.get("session_id")
        if not sid or sid in seen_sids:
            continue
        seen_sids.add(sid)
        deduped.append(row)

    ordered = sorted(
        deduped,
        key=lambda r: (
            0 if _is_session_active(r) else (1 if r.get("need_decision") else 2),
            -_session_activity_ts(r),
        ),
    )
    active_rows = [r for r in ordered if _is_session_active(r)]
    completed_rows = [r for r in ordered if not _is_session_active(r)]
    if status == "active":
        filtered = active_rows
    elif status == "completed":
        filtered = completed_rows
    else:
        filtered = ordered

    total = len(filtered)
    sliced = filtered[offset : offset + limit]
    return {
        "employee_id": clean_id,
        "sessions": sliced,
        "total": total,
        "active_count": len(active_rows),
        "completed_count": len(completed_rows),
        "has_more": (offset + len(sliced)) < total,
    }


@router.get("/employees/{member_post_id}")
async def get_employee(
    member_post_id: str,
    include_available: bool = Query(True),
) -> dict[str, Any]:
    """一个员工的详情：编制本身 + 领地数据索引 + 账本摘要 + 新对话会自动带入的那段语境。

    ``business_context_block`` 就是点卡片起会话时拼在第一句话最前面的原文，原样给出来，
    人可以在页面上一眼看清楚「这一场会带着什么起来」，而不用真的开一场去试。

    ``ledger`` 是该员工账本的摘要（同步到哪个时刻、四栏各有几条）。没有账本时为 null，
    这不是错误：岗位刚建好、巡检还没跑过的那个瞬间就是没有。

    ``available_resources`` 是本机此刻能绑给员工的全部资源，**不做职责词筛选**。巡检认领
    的那份给不出「还有哪些没绑上」，而详情弹窗要的正是「他认领到的」与「本机还有的」并排
    摆出来，人才能补绑、改判、撤销上次剔除。传入 ``include_available=false`` 时可按需跳过，
    默认 ``true`` 保持 100% 向后兼容。
    """
    service = EmployeeOntologyService()
    clean_id = member_post_id.strip()

    def _load() -> dict[str, Any]:
        record = next(
            (r for r in list_posts() if r.member_post_id == clean_id),
            None,
        )
        if record is None:
            raise KeyError(f"Employee post '{member_post_id}' does not exist.")
        managed_data = service.inspect_managed_data(clean_id)
        try:
            loaded_ledger = load_ledger(clean_id)
        except ValueError:
            loaded_ledger = None
        ledger_payload = ledger_summary(loaded_ledger) if loaded_ledger is not None else None
        context_block = service.build_business_context_block(
            clean_id,
            record=record,
            ledger=loaded_ledger,
        )
        emp_payload = _post_payload(record, with_data_summary=False)
        emp_payload["data_summary"] = _data_summary_from_managed(managed_data["data_slots"])
        result: dict[str, Any] = {
            "employee": emp_payload,
            "managed_data": managed_data,
            "ledger": ledger_payload,
            "business_context_block": context_block,
        }
        if include_available:
            result["available_resources"] = list_available_resources()
        return result

    try:
        return await run_in_threadpool(_load)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e


async def _upsert(member_post_id: str, request: EmployeeUpsertRequest) -> dict[str, Any]:
    service = EmployeeOntologyService()
    try:
        record, projection = await run_in_threadpool(
            service.hire,
            member_post_id,
            title=request.title,
            agent_kernel=request.agent_kernel,
            kernel_mode=request.kernel_mode,
            role_type=request.role_type,
            reporting_profile=request.reporting_profile,
            clear_reporting_profile=request.clear_reporting_profile,
            description=request.description,
            work_scope=request.work_scope,
            cwd=request.cwd,
            knowledge_domains=request.knowledge_domains,
            recipes=request.recipes,
            data_slots=request.data_slots,
            schedule_ids=request.schedule_ids,
            allowed_commands=request.allowed_commands,
            skills=request.skills,
            color=request.color,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except ContractViolationError as e:
        logger.warning("Employee upsert contract rejected for '%s': %s", member_post_id, e)
        raise HTTPException(
            status_code=400,
            detail="员工编制配置不符合系统校验规则，请检查岗位名称、内核或领地参数后重试。",
        ) from e

    if not os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("FRAGO_EMPLOYEE_AUTO_SCHEDULE") == "1":
        def _auto_schedule() -> EmployeePostRecord:
            try:
                from frago.server.services.scheduler_service import SchedulerService

                scheduler = SchedulerService.get_instance()
                service.ensure_ledger_schedule(
                    member_post_id,
                    add_schedule=scheduler.add_schedule,
                    list_schedules=scheduler.list_schedules,
                )
            except Exception:  # noqa: BLE001 - 排程接不上不阻断岗位保存
                pass
            return get_post(member_post_id) or record

        record = await run_in_threadpool(_auto_schedule)

    payload = _post_payload(record)
    payload["post_ontological_id"] = projection.post.ontological_id()
    payload["role_ontological_id"] = projection.employee_role.ontological_id()
    return payload


@router.post("/employees", status_code=201)
async def create_employee(request: EmployeeUpsertRequest) -> dict[str, Any]:
    """新立一个员工编制。编号由调用方定，与 `frago employee hire` 同一条路。"""
    member_post_id = request.member_post_id.strip()
    if not member_post_id:
        raise HTTPException(
            status_code=400,
            detail="创建员工需要 member_post_id：这条路的地址里没有它，请在请求体里给出。",
        )
    return await _upsert(member_post_id, request)


@router.put("/employees/{member_post_id}")
async def update_employee(
    member_post_id: str,
    request: EmployeeUpsertRequest,
) -> dict[str, Any]:
    """改一个已有员工编制。编号不存在回 404，NEVER 顺手新建一个同名的。"""
    if not await run_in_threadpool(
        lambda: any(r.member_post_id == member_post_id.strip() for r in list_posts())
    ):
        raise HTTPException(
            status_code=404,
            detail=f"Employee post '{member_post_id}' does not exist.",
        )
    return await _upsert(member_post_id, request)


@router.post("/employees/{member_post_id}/data", status_code=201)
async def register_employee_data(
    member_post_id: str,
    request: DataEntryRequest,
) -> dict[str, Any]:
    """在员工领地里新建一个归档目录，并写一份 `notebook.md`。

    写入走领域层的领地校验（`data_slot` + `refresh_data` 契约），越界当场拒绝：
    员工只能写进自己纳管的槽位，这是契约管的事，不在这里另判一遍。
    """
    service = EmployeeOntologyService()
    try:
        return await run_in_threadpool(
            service.register_data_entry,
            member_post_id,
            request.folder_name,
            summary=request.summary,
            slot_path=request.slot_path,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except ContractViolationError as e:
        logger.warning(
            "Employee data registration contract rejected for '%s': %s",
            member_post_id,
            e,
        )
        raise HTTPException(
            status_code=403,
            detail="当前操作超出该员工的授权领地范围，已被拒绝。",
        ) from e


@router.post("/employees/{member_post_id}/sync-ledger")
async def sync_employee_ledger_route(
    member_post_id: str,
    full: bool = False,
) -> dict[str, Any]:
    """手动触发一次该员工的增量巡检记账。

    ``full=true`` 丢掉游标重扫一遍，用于改过岗位职责、想重新认领的场合。默认走增量：
    指纹没变的资源直接跳过，所以第二次点通常是「新增 0」——这不是没干活，是没活可干。

    排程顺手注册（已存在则原样返回），巡检要每天自己跑一次才有意义。
    """
    service = EmployeeOntologyService()

    def _run() -> dict[str, Any]:
        result = service.sync_ledger(member_post_id, full_rescan=full)
        from frago.server.services.scheduler_service import SchedulerService

        scheduler = SchedulerService.get_instance()
        result["schedule"] = service.ensure_ledger_schedule(
            member_post_id,
            add_schedule=scheduler.add_schedule,
            list_schedules=scheduler.list_schedules,
        )
        return result

    try:
        return await run_in_threadpool(_run)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@router.put("/employees/{member_post_id}/avatar")
async def update_employee_avatar_micah(
    member_post_id: str,
    request: EmployeeAvatarUpdateRequest,
) -> dict[str, Any]:
    """保存员工的内置头像配置（DiceBear Micah 选定或内置风格套预设图）。"""
    service = EmployeeOntologyService()
    try:
        if request.kind == "preset":
            if not request.pack_id or not request.avatar_id:
                raise ValueError("内置风格套头像需要同时提供 'pack_id' 与 'avatar_id'。")
            record, _ = await run_in_threadpool(
                service.set_avatar_preset,
                member_post_id,
                pack_id=request.pack_id,
                avatar_id=request.avatar_id,
            )
        else:
            if not request.seed or not request.seed.strip():
                raise ValueError("内置 Micah 头像需要非空的 'seed'。")
            record, _ = await run_in_threadpool(
                service.set_avatar_micah,
                member_post_id,
                seed=request.seed,
                bg_color=request.bg_color,
                palette_id=request.palette_id,
            )
        return _post_payload(record)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except ProjectionValidationError as e:
        logger.warning("Employee avatar update projection rejected for '%s': %s", member_post_id, e)
        raise HTTPException(
            status_code=400,
            detail="头像配置校验未通过，请重新选择头像后重试。",
        ) from e


def _decode_avatar_json_upload(
    body: dict[str, Any],
) -> tuple[bytes, str | None, str | None]:
    """Decode JSON base64 / data-URL upload payload into `(raw_bytes, content_type, filename)`."""
    filename = str(body.get("filename") or "").strip() or None
    declared_ct = str(body.get("content_type") or "").strip() or None
    raw_input = str(body.get("data_url") or body.get("data_base64") or "").strip()
    if not raw_input:
        raise ValueError("缺少图片数据（需要 data_url 或 data_base64 字段）。")

    if raw_input.startswith("data:"):
        if "," not in raw_input:
            raise ValueError("无效的 data URL 格式。")
        header, b64_part = raw_input.split(",", 1)
        meta = header[5:]
        if ";base64" not in meta.lower():
            raise ValueError("仅支持 base64 编码的 data URL 图片上传。")
        mime_from_url = meta.split(";", 1)[0].strip()
        if mime_from_url and not declared_ct:
            declared_ct = mime_from_url
    else:
        b64_part = raw_input

    # Guard against oversized base64 payloads before decoding (~1.4x overhead over 2 MiB)
    if len(b64_part) > int(MAX_AVATAR_UPLOAD_BYTES * 1.45) + 1024:
        raise OverflowError("上传的头像图片超过 2 MB 上限，请压缩后重试。")
    try:
        decoded = base64.b64decode(b64_part, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError(f"图片 base64 解码失败：{exc}") from exc
    return decoded, declared_ct, filename


@router.post("/employees/{member_post_id}/avatar/upload")
async def upload_employee_avatar(
    member_post_id: str,
    request: Request,
) -> dict[str, Any]:
    """安全上传并替换员工自定义栅格头像（严格 MIME + 魔数校验，仅放行 PNG/JPEG/WebP，上限 2 MB）。

    支持两种零额外依赖传输格式：
    - ``application/json``: ``{"data_url": "data:image/png;base64,...", "filename": "a.png"}``
      （与工作台/PA 图片上传一致）
    - 原始二进制体（如 ``Content-Type: image/png`` + 可选 ``X-Avatar-Filename`` 头）
    """
    req_ct = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    content_type: str | None = None
    filename: str | None = None
    try:
        if req_ct == "application/json":
            parsed = await request.json()
            if not isinstance(parsed, dict):
                raise ValueError("上传请求体必须为 JSON 对象。")
            data, content_type, filename = _decode_avatar_json_upload(parsed)
        else:
            raw_body = await request.body()
            data = raw_body
            content_type = req_ct or None
            filename = (request.headers.get("x-avatar-filename") or "").strip() or None
    except OverflowError as e:
        raise HTTPException(status_code=413, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    if len(data) > MAX_AVATAR_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail="上传的头像图片超过 2 MB 上限，请压缩后重试。",
        )
    service = EmployeeOntologyService()
    try:
        record, _ = await run_in_threadpool(
            service.upload_avatar,
            member_post_id,
            data=data,
            content_type=content_type,
            filename=filename,
        )
        return _post_payload(record)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except ProjectionValidationError as e:
        logger.warning("Employee avatar upload projection rejected for '%s': %s", member_post_id, e)
        raise HTTPException(
            status_code=400,
            detail="上传的头像校验未通过，请确认图片格式与大小后重试。",
        ) from e


@router.delete("/employees/{member_post_id}/avatar")
async def reset_employee_avatar(member_post_id: str) -> dict[str, Any]:
    """一键恢复员工默认确定性 Micah 头像并清理不再引用的旧上传文件。"""
    service = EmployeeOntologyService()
    try:
        record, _ = await run_in_threadpool(service.reset_avatar, member_post_id)
        return _post_payload(record)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except ProjectionValidationError as e:
        logger.warning("Employee avatar reset projection rejected for '%s': %s", member_post_id, e)
        raise HTTPException(
            status_code=400,
            detail="重置头像失败，请稍后重试。",
        ) from e


@router.get("/employees/{member_post_id}/avatar/file")
async def get_employee_avatar_file(member_post_id: str) -> Response:
    """读取已校验的本地上传头像图片；缺失或损坏时返回 404 由前端平稳回退默认 Micah，永不返回 500。"""
    service = EmployeeOntologyService()
    try:
        result = await run_in_threadpool(service.get_avatar_file, member_post_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    if result is None:
        raise HTTPException(status_code=404, detail="Avatar image file not available.")
    data, mime_type, etag = result
    return Response(
        content=data,
        media_type=mime_type,
        headers={
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, max-age=3600",
            "ETag": f'"{etag}"',
        },
    )


__all__ = ["DEFAULT_STOCK_EMPLOYEE_SPEC", "router"]
