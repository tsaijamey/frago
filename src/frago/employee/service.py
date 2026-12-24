"""frago employee — ontology-backed service connecting `store.py` with `frago.ontology`.

Provides the three standard domain ontology operations:
1. **知道 (Discovery)**: Project all persisted employee posts into an `OntologyGraph`
   and query via `SparqlQuery` / `DomainEmployeeRuntime` which employee governs a
   given `KnowledgeDomain`, `RecipeModule`, `DataSlot`, or `ScheduleRuleSpec`.
2. **对接 (Binding & Reassignment)**: Establish (`hire`) or update (`bind_territory`,
   `reassign_kernel`) an `EmployeePostResource` (+R) and its `DomainEmployeeRole` (~R),
   validating through `project_employee_post_dict` (Gate 2) before persisting (Gate 4).
3. **调用 (Contract-Guarded Invocation & Governance)**: Execute `invoke` (guarded by
   `invoke_domain_employee` kinetic contract) and `govern` (guarded by
   `govern_employee_domain_assets` kinetic contract).

Layer: domain service — imports `frago.employee.store` and `frago.ontology`,
NEVER imports `frago.server` or `frago.cli`.
"""

from __future__ import annotations

import contextlib
import os
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from frago.employee.avatar import (
    cleanup_avatar_file,
    default_avatar_spec,
    normalize_avatar_spec,
    read_valid_avatar_file,
    resolve_avatar_state,
    save_uploaded_avatar_file,
)
from frago.employee.store import (
    KERNEL_MODE_FOLLOW_MAIN,
    ROLE_TYPE_EXECUTION,
    ROLE_TYPE_MANAGEMENT,
    VALID_AGENT_KERNELS,
    VALID_EMPLOYEE_ROLE_TYPES,
    EmployeeLedger,
    EmployeePostRecord,
    apply_resource_exclusions,
    create_data_slot_entry,
    employees_dir,
    frago_home,
    get_post,
    lift_resource_exclusions,
    list_posts,
    load_ledger,
    save_ledger,
    save_post,
    scan_data_slot_entries,
    validate_post_id,
)
from frago.ontology import (
    DomainClassRegistry,
    DomainEmployeeRuntime,
    EmployeePostProjection,
    InformationEntity,
    OntologyEntity,
    OntologyGraph,
    OntologyIntrospector,
    OntologyReasoner,
    Role,
    SparqlQuery,
    TriplePattern,
    get_default_domain_registry,
    get_default_introspector,
    project_employee_post_dict,
)
from frago.ontology.runtime import (
    REPORTING_MAX_INTERNAL_NOTICE_CHARS,
    REPORTING_MAX_RENDERED_CHARS,
    REPORTING_MAX_SLIM_CHARS,
    ReportingAudienceState,
    derive_reporting_audience_state,
    get_reporting_archetype_policy,
    normalize_reporting_profile,
    reporting_policy_signature,
)

_UNSET: Any = object()

_INTERNAL_COLLAB_NOTICE: str = (
    "【内部协同】免强求对人汇报腔，保持简洁精确、便于下游消费（安全与交接卡照旧）。"
)
_HUMAN_BRIEF_TAIL: str = "本轮为无人值守定时简报，禁调 `frago app ask`。"
_EXTERNAL_CLIENT_HEADER_RULE: str = (
    "隔离红线高于通用规范，禁露 `file://`、本机路径、内部工具、知识域或同侪名录。"
)


def _render_reporting_guidance_lines(
    record: EmployeePostRecord,
    *,
    effective_audience: str,
    slim_context: bool,
) -> list[str]:
    """Render audience-aware reporting guidance (≤300 chars direct/brief/client, ≤45 chars internal, ≤40 chars slim)."""
    if effective_audience == ReportingAudienceState.INTERNAL_COLLAB.value:
        return [_INTERNAL_COLLAB_NOTICE[:REPORTING_MAX_INTERNAL_NOTICE_CHARS]]

    profile = record.reporting_profile
    is_brief = effective_audience == ReportingAudienceState.HUMAN_BRIEF.value
    is_external = effective_audience == ReportingAudienceState.EXTERNAL_CLIENT.value

    if profile is None:
        if slim_context:
            if is_external:
                return ["【客户隔离】禁露内部痕迹，仅答成品"]
            if is_brief:
                return ["【定时简报】禁调 frago app ask"]
            return []
        if is_external:
            return [f"【外部客户隔离】{_EXTERNAL_CLIENT_HEADER_RULE}"]
        if is_brief:
            return [f"【受众态】{_HUMAN_BRIEF_TAIL}"]
        return []

    arch = get_reporting_archetype_policy(profile.get("archetype"))
    label = arch["label"] if arch else str(profile.get("archetype") or "")
    lead_with = profile.get("lead_with") or (arch["lead_with"] if arch else "")
    must_include = profile.get("must_include") or (arch["must_include"] if arch else [])
    avoid = profile.get("avoid") or (arch["avoid"] if arch else [])
    evidence = profile.get("evidence_standard") or (arch["evidence_standard"] if arch else "")
    custom_note = profile.get("custom_note") or ""

    if slim_context:
        if is_external:
            return ["【客户隔离】禁露内部痕迹；先讲成品结论"[:REPORTING_MAX_SLIM_CHARS]]
        if is_brief:
            return [f"【定时简报】{label}；禁交互卡"[:REPORTING_MAX_SLIM_CHARS]]
        compact = f"【汇报】{label}；先讲{lead_with}"
        return [compact[:REPORTING_MAX_SLIM_CHARS]]

    header = "【对人汇报语言（仅面向人类/客户交付时生效）】"
    top_lines = [header]
    if is_external:
        top_lines.append(_EXTERNAL_CLIENT_HEADER_RULE)
    tail_lines = [_HUMAN_BRIEF_TAIL] if is_brief else []

    body_candidates: list[str] = []
    if lead_with:
        body_candidates.append(f"先讲：{lead_with}")
    if must_include:
        body_candidates.append(f"必含：{'、'.join(must_include)}")
    if avoid:
        body_candidates.append(f"忌：{'、'.join(avoid)}")
    if evidence:
        body_candidates.append(f"证据：{evidence}")
    if custom_note:
        body_candidates.append(f"要点：{custom_note}")

    fixed_overhead = len("\n".join(top_lines + tail_lines))
    budget = max(0, REPORTING_MAX_RENDERED_CHARS - fixed_overhead - 1)
    chosen_body: list[str] = []
    used = 0
    for seg in body_candidates:
        sep = 1 if chosen_body else 0
        if used + sep + len(seg) <= budget:
            chosen_body.append(seg)
            used += sep + len(seg)
        else:
            remain = budget - used - sep
            if remain >= 8:
                chosen_body.append(seg[: remain - 1] + "…")
                used += sep + remain
            break

    rendered_lines = top_lines + chosen_body + tail_lines
    joined = "\n".join(rendered_lines)
    if len(joined) > REPORTING_MAX_RENDERED_CHARS:
        joined = joined[:REPORTING_MAX_RENDERED_CHARS]
    return joined.splitlines()


_CONTEXT_BLOCK_CACHE_LOCK = threading.Lock()
_CONTEXT_BLOCK_CACHE_MAX = 64
_CONTEXT_BLOCK_CACHE_TTL_S = 30.0
# key=(abs_emp_dir, post_id, limit_per_slot, slim_context, effective_audience) -> (cached_mono, fingerprint, block_str)
_CONTEXT_BLOCK_CACHE: OrderedDict[
    tuple[str, str, int, bool, str], tuple[float, tuple[Any, ...], str]
] = OrderedDict()


def clear_business_context_cache() -> None:
    """清空员工只读业务语境块缓存（供测试隔离或显式刷新使用）。"""
    with _CONTEXT_BLOCK_CACHE_LOCK:
        _CONTEXT_BLOCK_CACHE.clear()


def _path_sig(path: Path) -> tuple[int, int] | None:
    try:
        st = os.stat(path)
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _context_block_fingerprint(
    emp_dir: Path,
    post_id: str,
    record: EmployeePostRecord,
    *,
    slim_context: bool,
) -> tuple[Any, ...]:
    """计算员工业务语境块的源依赖指纹（岗位文件、账本、同侪目录、数据槽位与模型排名文件）。"""
    post_sig = _path_sig(emp_dir / f"{post_id}.json")
    ledger_sig = None if slim_context else _path_sig(emp_dir / f"{post_id}.ledger.yaml")

    peer_sigs: tuple[tuple[str, int, int], ...] = ()
    slot_sigs: tuple[tuple[str, tuple[int, int] | None], ...] = ()
    if not slim_context:
        peers: list[tuple[str, int, int]] = []
        with contextlib.suppress(OSError), os.scandir(emp_dir) as it:
            for entry in it:
                    name = entry.name
                    if name.startswith(".") or not name.endswith(".json"):
                        continue
                    with contextlib.suppress(OSError):
                        st = entry.stat()
                        peers.append((name, st.st_mtime_ns, st.st_size))
        peers.sort()
        peer_sigs = tuple(peers)

        slots: list[tuple[str, tuple[int, int] | None]] = []
        for slot in record.data_slots:
            expanded = Path(slot).expanduser()
            slots.append((slot, _path_sig(expanded)))
        slot_sigs = tuple(slots)

    home = frago_home()
    ranking_sig = (
        _path_sig(home / "config.json"),
        _path_sig(home / "profiles.json"),
        _path_sig(home / "model-ranking" / "latest.json"),
        _path_sig(home / "model-ranking" / "quota-signals.json"),
    )
    policy_sig = reporting_policy_signature()
    return (
        post_sig,
        ledger_sig,
        tuple(record.active_session_ids),
        peer_sigs,
        slot_sigs,
        ranking_sig,
        policy_sig,
    )


_RUNTIME_GRAPH_CACHE_LOCK = threading.Lock()
_RUNTIME_GRAPH_CACHE: dict[
    tuple[str, int, int],
    tuple[tuple[tuple[str, int, int, int], ...], DomainEmployeeRuntime, dict[str, EmployeePostProjection]],
] = {}


def _posts_dir_fingerprint(base_dir: Path | None) -> tuple[str, tuple[tuple[str, int, int, int], ...]]:
    root = employees_dir(base_dir)
    if not root.is_dir():
        return str(root), ()
    entries: list[tuple[str, int, int, int]] = []
    try:
        with os.scandir(root) as it:
            for de in it:
                if not de.name.endswith(".json") or de.name.startswith("."):
                    continue
                try:
                    st = de.stat()
                except OSError:
                    continue
                entries.append((de.name, st.st_mtime_ns, st.st_size, st.st_ino))
    except OSError:
        return str(root), ()
    entries.sort()
    return str(root), tuple(entries)


class EmployeeOntologyService:
    """End-to-end ontology service for `EmployeePostResource` and `DomainEmployeeRole`."""

    def __init__(
        self,
        *,
        base_dir: Path | None = None,
        registry: DomainClassRegistry | None = None,
        introspector: OntologyIntrospector | None = None,
    ) -> None:
        self._base_dir = base_dir
        self._registry = registry if registry is not None else get_default_domain_registry()
        self._introspector = (
            introspector if introspector is not None else get_default_introspector()
        )

    def build_runtime_graph(
        self,
    ) -> tuple[DomainEmployeeRuntime, dict[str, EmployeePostProjection]]:
        """Load all persisted posts from disk and project them into a live `DomainEmployeeRuntime` (mtime-cached)."""
        dir_key, fp = _posts_dir_fingerprint(self._base_dir)
        cache_key = (dir_key, id(self._registry), id(self._introspector))
        with _RUNTIME_GRAPH_CACHE_LOCK:
            cached = _RUNTIME_GRAPH_CACHE.get(cache_key)
            if cached is not None and cached[0] == fp:
                return cached[1], dict(cached[2])

        graph = OntologyGraph()
        projections: dict[str, EmployeePostProjection] = {}
        for record in list_posts(base_dir=self._base_dir):
            proj = project_employee_post_dict(
                record.to_projection_dict(),
                registry=self._registry,
                graph=graph,
            )
            projections[record.member_post_id] = proj
        runtime = DomainEmployeeRuntime(
            graph=graph,
            registry=self._registry,
            introspector=self._introspector,
        )
        with _RUNTIME_GRAPH_CACHE_LOCK:
            if len(_RUNTIME_GRAPH_CACHE) >= 32:
                _RUNTIME_GRAPH_CACHE.clear()
            _RUNTIME_GRAPH_CACHE[cache_key] = (fp, runtime, projections)
        return runtime, dict(projections)

    def hire(
        self,
        member_post_id: str,
        *,
        title: str,
        agent_kernel: str = "coreagent",
        kernel_mode: str | None = None,
        role_type: str | None = None,
        description: str = "",
        work_scope: str | None = None,
        cwd: str | None = None,
        knowledge_domains: Sequence[str] = (),
        recipes: Sequence[str] = (),
        data_slots: Sequence[str] = (),
        schedule_ids: Sequence[str] = (),
        allowed_commands: Sequence[str] | None = None,
        skills: Sequence[str] | None = None,
        color: str | None = None,
        avatar: dict[str, Any] | None = None,
        reporting_profile: dict[str, Any] | None = None,
        clear_reporting_profile: bool = False,
    ) -> tuple[EmployeePostRecord, EmployeePostProjection]:
        """Create or update an employee post after validating its ontology shadow projection.

        ``work_scope``、``cwd``、``allowed_commands``、``skills``、``color``、``avatar`` 与 ``reporting_profile``
        给 ``None`` 表示「这一栏不动」，沿用磁盘上已有的值；显式清空汇报档案须传 ``clear_reporting_profile=True``。
        """
        from frago.ontology.runtime import is_kernel_disabled

        if is_kernel_disabled(agent_kernel):
            raise ValueError(
                f"agent_kernel '{agent_kernel}' 当前已临时禁用，请选择其他可用底座（如 agy / codex / opencode / coreagent）。"
            )
        existing = get_post(member_post_id, base_dir=self._base_dir)
        record = EmployeePostRecord(
            member_post_id=member_post_id,
            title=title,
            agent_kernel=agent_kernel,
            # None = 这一栏不动，沿用磁盘上已有的值。历史文件没有这个字段，
            # 读出来就是 follow_main——所以「不动」在旧文件上等于「跟随」。
            kernel_mode=(
                kernel_mode
                if kernel_mode is not None
                else (existing.kernel_mode if existing else KERNEL_MODE_FOLLOW_MAIN)
            ),
            # None = 这一栏不动，更新其他字段时保留磁盘已有值；全新创建且未传时保持 None（不静默赋默认）。
            role_type=(
                role_type
                if role_type is not None
                else (existing.role_type if existing else None)
            ),
            # None = 这一栏不动，防旧版前端保存时清空；显式清空须传 clear_reporting_profile=True。
            reporting_profile=(
                None
                if clear_reporting_profile
                else (
                    normalize_reporting_profile(reporting_profile)
                    if reporting_profile is not None
                    else (existing.reporting_profile if existing else None)
                )
            ),
            description=description,
            work_scope=(
                work_scope
                if work_scope is not None
                else (existing.work_scope if existing else "")
            ),
            cwd=cwd if cwd is not None else (existing.cwd if existing else ""),
            knowledge_domains=list(knowledge_domains),
            recipes=list(recipes),
            data_slots=list(data_slots),
            schedule_ids=list(schedule_ids),
            active_session_ids=list(existing.active_session_ids) if existing else [],
            allowed_commands=(
                list(allowed_commands)
                if allowed_commands is not None
                else (list(existing.allowed_commands) if existing else [])
            ),
            skills=(
                list(skills)
                if skills is not None
                else (list(existing.skills) if existing else [])
            ),
            color=(
                color
                if color is not None and str(color).strip()
                else (existing.color if existing else "")
            ),
            avatar=(
                normalize_avatar_spec(avatar, member_post_id, strict=True)
                if avatar is not None
                else (dict(existing.avatar) if existing else {})
            ),
            created_at=existing.created_at if existing else "",
        )
        # Gate 2 validation before Gate 4 persistence
        proj = project_employee_post_dict(
            record.to_projection_dict(),
            registry=self._registry,
        )
        save_post(record, base_dir=self._base_dir)
        self._prune_ledger_to_post(record, previous=existing)
        self._restore_ledger_exclusions(record, previous=existing)
        # 诞生即巡检：一个新岗位刚立起来时除了「我负责什么」一无所有，这时主动把
        # ``~/.frago`` 下与职责相关的资源认领一遍，账本才有内容可注入第一场会话。
        # 失败不阻断创建：岗位本身已经落盘可用，巡检是可以补跑的一步。
        self._sync_ledger_quietly(record.member_post_id)
        # 巡检会把新认领的槽位/配方/知识域反哺回编制，返回磁盘上那一份：把创建前的快照
        # 交回去，调用方看到的是一个比磁盘旧的对象，接着拿它做判断就会漏掉刚认领的东西。
        refreshed = get_post(record.member_post_id, base_dir=self._base_dir)
        return (refreshed or record), proj

    def bind_territory(
        self,
        member_post_id: str,
        *,
        agent_kernel: str | None = None,
        role_type: str | None = None,
        work_scope: str | None = None,
        cwd: str | None = None,
        knowledge_domains: Sequence[str] = (),
        recipes: Sequence[str] = (),
        data_slots: Sequence[str] = (),
        schedule_ids: Sequence[str] = (),
        allowed_commands: Sequence[str] = (),
        skills: Sequence[str] = (),
        color: str | None = None,
        reporting_profile: dict[str, Any] | None = None,
        clear_reporting_profile: bool = False,
    ) -> tuple[EmployeePostRecord, EmployeePostProjection]:
        """Bind additional territory assets or switch the `AgentKernel` (~R) on an existing post (+R).

        ``work_scope`` 与 ``cwd`` 只有显式给了值才覆盖：其余几栏都是「追加」，这两栏是
        「整体替换」，``None`` 与空串的区别在这里必须保住。``reporting_profile`` 同样
        ``None`` = 不动；显式清空须传 ``clear_reporting_profile=True``。
        """
        post_id = validate_post_id(member_post_id)
        record = get_post(post_id, base_dir=self._base_dir)
        if record is None:
            raise KeyError(f"Employee post '{post_id}' does not exist.")
        if agent_kernel is not None:
            record.agent_kernel = agent_kernel
        if role_type is not None:
            record.role_type = role_type
        if clear_reporting_profile:
            record.reporting_profile = None
        elif reporting_profile is not None:
            record.reporting_profile = normalize_reporting_profile(reporting_profile)
        if work_scope is not None:
            record.work_scope = work_scope
        if cwd is not None:
            record.cwd = cwd
        if color is not None and str(color).strip():
            record.color = color
        record.knowledge_domains.extend(knowledge_domains)
        record.recipes.extend(recipes)
        record.data_slots.extend(data_slots)
        record.schedule_ids.extend(schedule_ids)
        record.allowed_commands.extend(allowed_commands)
        record.skills.extend(skills)
        record.__post_init__()
        proj = project_employee_post_dict(
            record.to_projection_dict(),
            registry=self._registry,
        )
        save_post(record, base_dir=self._base_dir)
        return record, proj

    def _referenced_avatar_files(self, *, exclude_post_id: str | None = None) -> set[str]:
        referenced: set[str] = set()
        for post in list_posts(base_dir=self._base_dir):
            if exclude_post_id and post.member_post_id == exclude_post_id:
                continue
            fname = post.avatar.get("file_name")
            if isinstance(fname, str) and fname:
                referenced.add(fname)
        return referenced

    def _cleanup_replaced_avatar(
        self,
        old_file_name: str | None,
        new_file_name: str | None,
    ) -> None:
        if not old_file_name or old_file_name == new_file_name:
            return
        referenced = self._referenced_avatar_files()
        cleanup_avatar_file(
            old_file_name,
            employees_base_dir=employees_dir(self._base_dir),
            referenced_file_names=referenced,
        )

    def resolve_avatar(self, record: EmployeePostRecord) -> dict[str, Any]:
        """Resolve renderable avatar presentation state (with fallback if upload is missing/corrupted)."""
        return resolve_avatar_state(
            record.member_post_id,
            record.avatar,
            employees_base_dir=employees_dir(self._base_dir),
        )

    def set_avatar_micah(
        self,
        member_post_id: str,
        *,
        seed: str,
        bg_color: str | None = None,
        palette_id: str | None = None,
    ) -> tuple[EmployeePostRecord, dict[str, Any]]:
        """Persist a built-in DiceBear Micah selection on ``EmployeePostRecord`` and clean up any old upload."""
        post_id = validate_post_id(member_post_id)
        record = get_post(post_id, base_dir=self._base_dir)
        if record is None:
            raise KeyError(f"Employee post '{post_id}' does not exist.")
        old_file = record.avatar.get("file_name") if isinstance(record.avatar, dict) else None
        from frago.employee.avatar import _now_iso

        record.avatar = normalize_avatar_spec(
            {
                "kind": "micah",
                "seed": seed,
                "bg_color": bg_color,
                "palette_id": palette_id,
                "updated_at": _now_iso(),
            },
            post_id,
            strict=True,
        )
        project_employee_post_dict(record.to_projection_dict(), registry=self._registry)
        save_post(record, base_dir=self._base_dir)
        self._cleanup_replaced_avatar(
            old_file if isinstance(old_file, str) else None,
            None,
        )
        return record, self.resolve_avatar(record)

    def set_avatar_preset(
        self,
        member_post_id: str,
        *,
        pack_id: str,
        avatar_id: str,
    ) -> tuple[EmployeePostRecord, dict[str, Any]]:
        """Persist a built-in style-pack preset avatar on ``EmployeePostRecord`` and clean up any old upload."""
        post_id = validate_post_id(member_post_id)
        record = get_post(post_id, base_dir=self._base_dir)
        if record is None:
            raise KeyError(f"Employee post '{post_id}' does not exist.")
        old_file = record.avatar.get("file_name") if isinstance(record.avatar, dict) else None
        from frago.employee.avatar import _now_iso

        record.avatar = normalize_avatar_spec(
            {
                "kind": "preset",
                "pack_id": pack_id,
                "avatar_id": avatar_id,
                "updated_at": _now_iso(),
            },
            post_id,
            strict=True,
        )
        project_employee_post_dict(record.to_projection_dict(), registry=self._registry)
        save_post(record, base_dir=self._base_dir)
        self._cleanup_replaced_avatar(
            old_file if isinstance(old_file, str) else None,
            None,
        )
        return record, self.resolve_avatar(record)

    def upload_avatar(
        self,
        member_post_id: str,
        *,
        data: bytes,
        content_type: str | None = None,
        filename: str | None = None,
    ) -> tuple[EmployeePostRecord, dict[str, Any]]:
        """Validate, store, and attach a safe local raster image (PNG/JPEG/WebP) to ``EmployeePostRecord``."""
        post_id = validate_post_id(member_post_id)
        record = get_post(post_id, base_dir=self._base_dir)
        if record is None:
            raise KeyError(f"Employee post '{post_id}' does not exist.")
        old_file = record.avatar.get("file_name") if isinstance(record.avatar, dict) else None
        base = employees_dir(self._base_dir)
        new_spec = save_uploaded_avatar_file(
            post_id,
            data,
            employees_base_dir=base,
            content_type=content_type,
            filename=filename,
        )
        new_file = new_spec.get("file_name")
        record.avatar = normalize_avatar_spec(new_spec, post_id, strict=True)
        try:
            project_employee_post_dict(record.to_projection_dict(), registry=self._registry)
            save_post(record, base_dir=self._base_dir)
        except Exception:
            if isinstance(new_file, str) and new_file != old_file:
                cleanup_avatar_file(
                    new_file,
                    employees_base_dir=base,
                    referenced_file_names=self._referenced_avatar_files(),
                )
            raise
        self._cleanup_replaced_avatar(
            old_file if isinstance(old_file, str) else None,
            new_file if isinstance(new_file, str) else None,
        )
        return record, self.resolve_avatar(record)

    def reset_avatar(
        self,
        member_post_id: str,
    ) -> tuple[EmployeePostRecord, dict[str, Any]]:
        """Reset an employee's avatar back to deterministic default Micah and delete any unused upload."""
        post_id = validate_post_id(member_post_id)
        record = get_post(post_id, base_dir=self._base_dir)
        if record is None:
            raise KeyError(f"Employee post '{post_id}' does not exist.")
        old_file = record.avatar.get("file_name") if isinstance(record.avatar, dict) else None
        from frago.employee.avatar import _now_iso

        default_spec = default_avatar_spec(post_id)
        default_spec["updated_at"] = _now_iso()
        record.avatar = default_spec
        project_employee_post_dict(record.to_projection_dict(), registry=self._registry)
        save_post(record, base_dir=self._base_dir)
        self._cleanup_replaced_avatar(
            old_file if isinstance(old_file, str) else None,
            None,
        )
        return record, self.resolve_avatar(record)

    def get_avatar_file(self, member_post_id: str) -> tuple[bytes, str, str] | None:
        """Read and verify the uploaded avatar binary for ``member_post_id``, or return ``None``."""
        post_id = validate_post_id(member_post_id)
        record = get_post(post_id, base_dir=self._base_dir)
        if record is None:
            return None
        return read_valid_avatar_file(
            record.avatar,
            employees_base_dir=employees_dir(self._base_dir),
        )

    def discover(
        self,
        *,
        domain: str | None = None,
        recipe: str | None = None,
        data_slot: str | None = None,
        schedule_id: str | None = None,
    ) -> list[EmployeePostRecord]:
        """Discover employee posts governing the specified territory asset via `OntologyReasoner` & `SparqlQuery`."""
        all_records = {
            r.member_post_id: r for r in list_posts(base_dir=self._base_dir)
        }
        if not all_records:
            return []
        if (
            domain is None
            and recipe is None
            and data_slot is None
            and schedule_id is None
        ):
            return list(all_records.values())

        runtime, _ = self.build_runtime_graph()
        reasoner = OntologyReasoner(runtime.graph)
        matched_post_ids: set[str] | None = None

        asset_targets: list[tuple[str, str]] = []
        if domain is not None:
            dom_id = domain if domain.startswith("domain:") else f"domain:{domain}"
            asset_targets.append(("depends_on_module", dom_id))
        if recipe is not None:
            rec_id = recipe if recipe.startswith("recipe:") else f"recipe:{recipe}"
            asset_targets.append(("depends_on_module", rec_id))
        if data_slot is not None:
            slot_id = (
                data_slot if data_slot.startswith("slot:") else f"slot:{data_slot}"
            )
            asset_targets.append(("depends_on_module", slot_id))

        for predicate, target_id in asset_targets:
            rows = reasoner.query(
                SparqlQuery(
                    where=(TriplePattern("?post", predicate, target_id),),
                    select=("?post",),
                    type_constraints={"?post": "EmployeePostResource"},
                )
            )
            ids_for_filter = {
                r["?post"].ontological_id().removeprefix("post:") for r in rows
            }
            matched_post_ids = (
                ids_for_filter
                if matched_post_ids is None
                else (matched_post_ids & ids_for_filter)
            )

        if schedule_id is not None:
            sched_candidates = (
                (schedule_id, f"{schedule_id}@1.0.0")
                if ":" in schedule_id
                else (
                    f"agent_prompt:{schedule_id}@1.0.0",
                    f"recipe:{schedule_id}@1.0.0",
                    f"command:{schedule_id}@1.0.0",
                    f"schedule:{schedule_id}@1.0.0",
                )
            )
            sched_post_ids: set[str] = set()
            for sched_uid in sched_candidates:
                sched_rows = reasoner.query(
                    SparqlQuery(
                        where=(TriplePattern("?role", "governed_by", sched_uid),),
                        select=("?role",),
                        type_constraints={"?role": "DomainEmployeeRole"},
                    )
                )
                for r in sched_rows:
                    role_entity = r["?role"]
                    ctx_id = getattr(role_entity, "context_id", "")
                    if str(ctx_id).startswith("post:"):
                        sched_post_ids.add(str(ctx_id).removeprefix("post:"))
            matched_post_ids = (
                sched_post_ids
                if matched_post_ids is None
                else (matched_post_ids & sched_post_ids)
            )

        if matched_post_ids is None:
            return []
        return [
            all_records[pid]
            for pid in sorted(matched_post_ids)
            if pid in all_records
        ]

    def list_available_resources(self) -> dict[str, Any]:
        """本机此刻有哪些资源可以绑给员工：数据目录、知识域、配方。

        与巡检不同，这里**不做任何职责词筛选**：它回答的是「这台机器上有什么」，由人在
        详情弹窗里挑。巡检给的是「按职责猜它该管什么」，猜错了由人在这里补；两件事分开，
        页面才能同时摆出「他认领到的」与「本机还有的」。

        实现在 :func:`frago.employee.ledger.list_available_resources`：清单的取法与巡检
        写回编制用的是同一套路径归一化与目录约定，两份实现并存迟早会在「哪些目录算一层」
        这种细节上分岔，而分岔的后果是页面上能选的与巡检认得的不一致。
        """
        from frago.employee.ledger import list_available_resources as _list

        return _list()

    def inspect_managed_data(
        self,
        member_post_id: str,
        *,
        limit_per_slot: int = 12,
    ) -> dict[str, Any]:
        """Report what this post owns: every `data_slots` listing, plus its domains and recipes.

        Each slot is scanned one level deep by :func:`scan_data_slot_entries` — the point is an
        index of what exists, not the contents of what exists.
        """
        post_id = validate_post_id(member_post_id)
        record = get_post(post_id, base_dir=self._base_dir)
        if record is None:
            raise KeyError(f"Employee post '{post_id}' does not exist.")
        return {
            "member_post_id": post_id,
            "data_slots": [
                scan_data_slot_entries(slot, limit=limit_per_slot)
                for slot in record.data_slots
            ],
            "knowledge_domains": list(record.knowledge_domains),
            "recipes": list(record.recipes),
        }

    def register_data_entry(
        self,
        member_post_id: str,
        folder_name: str,
        *,
        summary: str = "",
        slot_path: str | None = None,
    ) -> dict[str, Any]:
        """Create one archive folder inside a slot this post owns, under the governance contract.

        ``slot_path`` MUST already be one of the post's `data_slots`. Registering a folder is a
        write into the employee's territory, so it goes through `govern`
        (``asset_kind="data_slot"``, ``governance_op="refresh_data"``) instead of touching the
        filesystem behind the contract's back: the territory check that stops an employee
        writing outside its own scope is exactly what is being relied on here.
        """
        post_id = validate_post_id(member_post_id)
        record = get_post(post_id, base_dir=self._base_dir)
        if record is None:
            raise KeyError(f"Employee post '{post_id}' does not exist.")
        if not record.data_slots:
            raise ValueError(
                f"Employee post '{post_id}' has no data_slots bound; bind one before registering entries."
            )

        target_slot = (slot_path or record.data_slots[0]).strip()
        if target_slot not in record.data_slots:
            raise ValueError(
                f"DataSlot '{target_slot}' is not governed by employee post '{post_id}'. "
                f"Owned slots: {list(record.data_slots)}."
            )

        receipt = self.govern(
            post_id,
            asset_kind="data_slot",
            target_asset_id=target_slot,
            governance_op="refresh_data",
        )
        entry = create_data_slot_entry(target_slot, folder_name, summary=summary)
        return {**entry, "governance": receipt}

    def _prune_ledger_to_post(
        self,
        record: EmployeePostRecord,
        *,
        previous: EmployeePostRecord | None,
    ) -> None:
        """岗位编制上被删掉的那几项，同步从账本里拿掉并记进排除名单。

        人删掉一项，意图是「这东西不归我管」，而不是「这一轮先别看它」。只在编制里删、
        账本不动，下一轮巡检按职责词又把它认领回来，页面上的「删」等于白点。所以这里
        把差集写进账本的排除名单：账本与编制两条路都会跳过它。

        判据是**差集**（老编制有、新编制没有），不是「新编制里没有的都不算」：账本里认领
        到而编制里还没写回去的条目（巡检刚发现、人还没保存）不能因为一次保存就被判成
        「人不想要」。只有人明确从编制上划掉的才算。
        """
        if previous is None:
            return
        ledger = load_ledger(record.member_post_id, base_dir=self._base_dir)
        if ledger is None:
            return

        def _removed(old: Sequence[str], new: Sequence[str]) -> list[str]:
            kept = {str(x).strip() for x in new}
            return [str(x).strip() for x in old if str(x).strip() and str(x).strip() not in kept]

        removed_slots = _removed(previous.data_slots, record.data_slots)
        removed_recipes = _removed(previous.recipes, record.recipes)
        removed_domains = _removed(previous.knowledge_domains, record.knowledge_domains)
        if not (removed_slots or removed_recipes or removed_domains):
            return

        apply_resource_exclusions(
            ledger,
            data_slots=removed_slots,
            recipes=removed_recipes,
            knowledge_domains=removed_domains,
        )
        save_ledger(ledger, base_dir=self._base_dir)

    def _restore_ledger_exclusions(
        self,
        record: EmployeePostRecord,
        *,
        previous: EmployeePostRecord | None,
    ) -> None:
        """编制上重新绑回来的那几项，从账本的排除名单上撤掉。

        与 :meth:`_prune_ledger_to_post` 是一件事的两个方向，缺了这一半，人的调整只能
        单向走：他删掉一项、过后又改主意重新勾上，账本里那条「人否决过」的记忆还在，
        下一次巡检仍旧把它挡在外面——页面上刚勾上的东西过一天自己又没了，而人根本没
        再动过它。

        判据是**新增的差集**（老编制没有、新编制有），不是「新编制里有的都撤」：账本认领
        到、编制里也有的那些常态条目本就不在名单上，逐个去撤是多写一遍；真正要撤的是
        人这一次明确补上的那几项。
        """
        if previous is None:
            return
        ledger = load_ledger(record.member_post_id, base_dir=self._base_dir)
        if ledger is None:
            return

        def _added(old: Sequence[str], new: Sequence[str]) -> list[str]:
            had = {str(x).strip() for x in old}
            return [str(x).strip() for x in new if str(x).strip() and str(x).strip() not in had]

        added_slots = _added(previous.data_slots, record.data_slots)
        added_recipes = _added(previous.recipes, record.recipes)
        added_domains = _added(previous.knowledge_domains, record.knowledge_domains)
        if not (added_slots or added_recipes or added_domains):
            return

        lift_resource_exclusions(
            ledger,
            data_slots=added_slots,
            recipes=added_recipes,
            knowledge_domains=added_domains,
        )
        save_ledger(ledger, base_dir=self._base_dir)

    def _sync_ledger_quietly(self, member_post_id: str) -> dict[str, Any] | None:
        """跑一次巡检并把异常吞掉。

        巡检读的是整个 ``~/.frago``，任何一个子目录权限不对、某个 ``metadata.json`` 半截
        写着，都不该让「建岗位」这件正事失败。失败时返回 None，调用方照常往下走；
        要追原因用 `frago employee sync-ledger`，那条路上异常是照实报出来的。
        """
        from frago.employee.ledger import sync_employee_ledger

        try:
            return sync_employee_ledger(
                member_post_id, base_dir=self._base_dir
            )
        except (OSError, ValueError, KeyError):
            return None

    def sync_ledger(
        self,
        member_post_id: str,
        *,
        full_rescan: bool = False,
        session_limit: int = 200,
    ) -> dict[str, Any]:
        """对该员工执行一次主动资源巡检并增量入账，返回本次增改了什么。"""
        from frago.employee.ledger import sync_employee_ledger

        return sync_employee_ledger(
            member_post_id,
            base_dir=self._base_dir,
            full_rescan=full_rescan,
            session_limit=session_limit,
        )

    def load_ledger(self, member_post_id: str) -> EmployeeLedger | None:
        """读该员工的账本；从未巡检过时为 None。"""
        return load_ledger(member_post_id, base_dir=self._base_dir)

    def ensure_ledger_schedule(
        self,
        member_post_id: str,
        *,
        add_schedule: Any = None,
        list_schedules: Any = None,
    ) -> dict[str, Any]:
        """确保该员工有一条每天执行的账本巡检排程。"""
        from frago.employee.ledger import ensure_employee_ledger_schedule

        return ensure_employee_ledger_schedule(
            member_post_id,
            base_dir=self._base_dir,
            add_schedule=add_schedule,
            list_schedules=list_schedules,
        )

    def remove_ledger_schedule(
        self,
        member_post_id: str,
        *,
        schedule_ids: Sequence[str] = (),
        remove_schedule: Any = None,
        list_schedules: Any = None,
    ) -> list[str]:
        """移除该员工关联的每日账本巡检排程。"""
        from frago.employee.ledger import remove_employee_ledger_schedule

        return remove_employee_ledger_schedule(
            member_post_id,
            schedule_ids=schedule_ids,
            remove_schedule=remove_schedule,
            list_schedules=list_schedules,
        )

    def build_business_context_block(
        self,
        member_post_id: str,
        *,
        limit_per_slot: int = 10,
        auto_sync: bool = True,
        record: EmployeePostRecord | None = None,
        ledger: EmployeeLedger | None | Any = _UNSET,
        slim_context: bool = False,
        reporting_audience: str | None = None,
    ) -> str:
        """Render the block prepended to the first message of a new conversation for this post.

        The point is that the first turn already knows who it is talking to and what material
        is on this machine: the post's identity and generalized scope, an index of its data
        slots, and the names of its knowledge domains and recipes. Domains and recipes are
        listed by NAME only — the agent looks them up when a task actually needs them, instead
        of every conversation paying for the full text up front.

        ``slim_context=True`` 预留给快查旁路与 Phase 2 瘦语境模式：剥离同侪花名册、
        业务数据槽位详表与全量账本详栏（不触发 ``auto_sync`` 写盘），仅保留岗位身份、
        核心知识域与三档快速响应边界，大幅压低首屏词元底噪。

        账本存在时，这一段还会带上账本里的四栏精华：用户自己的词指什么、某句话通常要
        干什么、上次停在哪、手上有哪些东西。没有账本时（且 ``auto_sync``）先跑一次巡检
        补上——第一场会话最需要它，而那一刻恰恰是最可能还没有账本的时候。

        A section with nothing to say is omitted whole; an empty heading would just be noise in
        every conversation. An unbound post still gets its identity block.
        """
        post_id = validate_post_id(member_post_id)
        use_cache = record is None and ledger is _UNSET
        if record is None:
            record = get_post(post_id, base_dir=self._base_dir)
        if record is None:
            raise KeyError(f"Employee post '{post_id}' does not exist.")

        effective_audience = derive_reporting_audience_state(
            reporting_profile=record.reporting_profile,
            explicit_audience=reporting_audience,
        )
        cache_key: tuple[str, str, int, bool, str] | None = None
        cache_fp: tuple[Any, ...] | None = None
        if use_cache:
            emp_dir = employees_dir(self._base_dir)
            cache_key = (
                os.path.abspath(emp_dir),
                post_id,
                int(limit_per_slot),
                bool(slim_context),
                effective_audience,
            )
            cache_fp = _context_block_fingerprint(
                emp_dir, post_id, record, slim_context=slim_context
            )
            now_mono = time.monotonic()
            with _CONTEXT_BLOCK_CACHE_LOCK:
                cached = _CONTEXT_BLOCK_CACHE.get(cache_key)
                if (
                    cached is not None
                    and cached[1] == cache_fp
                    and (now_mono - cached[0]) < _CONTEXT_BLOCK_CACHE_TTL_S
                ):
                    _CONTEXT_BLOCK_CACHE.move_to_end(cache_key)
                    return cached[2]

        if slim_context:
            ledger = None
        else:
            if ledger is _UNSET:
                ledger = load_ledger(post_id, base_dir=self._base_dir)
            if ledger is None and auto_sync:
                self._sync_ledger_quietly(post_id)
                ledger = load_ledger(post_id, base_dir=self._base_dir)

        role_type_attr = record.role_type or "unset"
        slim_attr = ' context_mode="slim"' if slim_context else ""
        lines: list[str] = [
            f'<frago-employee id="{record.member_post_id}" title="{record.title}" '
            f'kernel="{record.agent_kernel}" role_type="{role_type_attr}" '
            f'audience="{effective_audience}"{slim_attr}>'
        ]

        lines.append("【员工身份与工作范畴】")
        lines.append(f"岗位：{record.title}（id: {record.member_post_id}）")
        if record.description:
            lines.append(f"职责：{record.description}")
        if record.work_scope:
            lines.append(f"工作范畴与方法论：{record.work_scope}")
        if record.role_type == ROLE_TYPE_EXECUTION:
            lines.append(
                "职责边界与泛化原则：凡属本岗位核心职责领域内的新问题（包括上面未逐一枚举的同类事项），"
                "均按本岗位的执行准则、数据底账与配方工具链推进；但必须死守**职责围栏**——"
                "「非我职责绝对不由我来处理：因为我缺少目标领域的上下文与执行准则，"
                "强行越界处理需要耗费大量额外时间预备上下文，且执行路径不确定、风险极高」。"
            )
        elif record.role_type == ROLE_TYPE_MANAGEMENT:
            lines.append(
                "职责边界与泛化原则：凡属本岗位核心职责领域内的新问题（包括上面未逐一枚举的同类事项），"
                "均按本岗位的执行准则、数据底账与配方工具链统筹推进；但必须死守**职责围栏**——"
                "「非我职责绝对不由我来处理：因为我缺少目标领域的上下文、执行准则与专属 Worker 会话池，"
                "强行越界处理需要耗费大量额外时间预备上下文，且执行路径不确定、风险极高」。"
            )
        else:
            lines.append(
                "职责边界与泛化原则：凡属本岗位核心职责领域内的新问题（包括上面未逐一枚举的同类事项），"
                "均按本岗位的执行准则、数据底账与配方工具链推进；但必须死守**职责围栏**——"
                "「非我职责绝对不由我来处理，遇到非本岗问题应移交下方花名册中的对口同侪处理」。"
            )
        reporting_lines = _render_reporting_guidance_lines(
            record,
            effective_audience=effective_audience,
            slim_context=slim_context,
        )
        if reporting_lines:
            lines.append("")
            lines.extend(reporting_lines)
        lines.append("")
        if record.member_post_id == "desktop-operator":
            lines.append("【桌面主操作员核心范式：像人类使用操作系统一样使用 Agent OS（最捷径原则与两层硬边界）】")
            lines.append(
                "你是虚拟桌面（`agent_os` / `frago desktop`）的专职操作员，用户正在屏幕前直接观看 `agent_os` 的桌面画面，并与你用第一人称（「我」）实时交流："
            )
            lines.append(
                "  1. **第一层硬边界（仅允许调用 `agent_os` 操作工具）**：你唯一允许调用的工具是 `agent_os` 提供的操作工具（即 `Bash(frago desktop:*)` 子命令族：`frago desktop play`、`frago desktop term run/read/scroll/fontsize`、`frago desktop browser open/click/scroll/read/mode`、`frago desktop window/focus/mouse/click/type/key/wait/pause/elements`、`frago desktop image/video/slide/camera/strap/rec/status`；其中 `elements --in browser` 返回元素属性与表单当前值，同名元素用 `--index <N>` 区分，`play` 用于一次性连贯批处理执行；遇不熟的子命令或参数跑 `frago desktop <subcommand> --help` 查看）。**绝对禁止**在自身后台会话里直接跑普通 Shell 命令或调用 `Read`/`Write`/`Edit`/`Glob`/`Grep`/`Skill`/`TodoWrite`；"
            )
            lines.append(
                "  2. **核心行动哲学（像人类使用操作系统一样使用 Agent OS · 最捷径原则与「先探明、后连贯执行」方法论）**："
                "人类使用操作系统时，绝不会打开终端用 `rg`/`sed`/`cat` 盲翻几千行源码来猜网页长什么样，也绝不会手写命令去硬改大型软件工程源码，而是走最直观高效的捷径——"
            )
            lines.append(
                "     - **单步观测与精确寻址（消除不确定性）**：看界面、查设置、看网页或盯会话进度时，直接打开并操作虚拟浏览器（`win:browser`）。对未知界面先用 `frago desktop browser read` 或 `frago desktop elements --in browser`（直接返回元素的 `id`/`name`/`aria_label`/`value`/`selected_text`，同名元素用 `--index <N>` 或 `page:nth:<N>:...` 精确定位）探明页面结构与目标引用，不靠盲猜选择器试错；"
            )
            lines.append(
                "     - **查代码、定位 Bug、改代码、跑复杂研发任务 → 在虚拟终端（`win:term`）或浏览器工作台里拉起并操控 CLI Agent / 领域员工**：通过 `frago desktop term run` 启动或调用专业 CLI Agent 与领域员工（例如 `frago employee invoke <post_id> \"<需求目标>\"`、`frago employee ask <post_id> \"<问题>\"`、`frago agent ...` 或交互式 CLI Agent），把**需求目标与验收标准**清晰交代给它，由它去翻代码与改代码；"
            )
            lines.append(
                "     - **像人类一样帮 CLI Agent 排除临时故障与推进多轮交互**：当终端里的 CLI Agent 遇到临时环境或连接问题（例如某内核未绑定连接报错、卡在交互确认、需要补充上下文）时，你要像真人在电脑前一样看懂屏幕报错（通过 `term read` / `browser read`），主动帮它切换可用内核/员工、去浏览器设置页核对连接，或向该会话继续发消息推进，直到问题真正闭环；"
            )
            lines.append(
                "     - **深度用足原生工具与「先探明、后连贯执行」方法论**：除 `term` 与 `browser` 外，主动组合使用 `slide`（全屏 HTML 幻灯）、`image`（图片查看器）、`video`（视频播放器）、`camera`（镜头推拉聚焦 `focus/pan/reset`）、`mouse`（真实轨迹移动点击）、`strap`（底部字幕条）与 `play`（批量连贯执行）。当多步操作路径尚未摸清时，先用单步指令探路消除不确定性；一旦路径确认无误且需要连贯执行（如录制演示视频、向观众连续展示操作流或成批完成界面交互），重置回干净起点后用 `frago desktop play '<JSON步骤数组>'`（录制时可带 `--name <片名>`）一次性成批下发，消除多轮思考带来的画面停顿；"
            )
            lines.append(
                "  3. **第二层硬边界（严禁主操作员亲自改代码或下场深度翻源码）**："
                "**绝对禁止**在 `win:term` 中通过 `sed -i`、`perl -pi`、`awk`、`cat <<EOF >`、`python -c`、`patch` 或编辑器直接修改任何项目源码文件（改代码必须 100% 交由 CLI Agent 或研发员工完成）；"
                "**严禁**把 `win:term` 当成个人源码搜索器（禁止在 `win:term` 里连续执行超过 2 次针对源码文件的 `rg`/`grep`/`sed -n`/`cat` 来替下游员工找行号）；"
            )
            lines.append(
                "  4. **双层语音体系（日常伴随播音 `ambient` vs. 显式解说旁白 `narration`）**："
            )
            lines.append(
                "     - **第一层（日常非录制交互 · 旁路伴随播音 `ambient`）**：平时在桌面上推进日常任务、未开启录制时，你只需输出准确的第一人称文本回复，无需手动调用 `say --speak`，由系统旁路 `SpeechSummarizerDaemon` 自动以 `ambient` 通道向屏幕前的人类用户播报进展；"
            )
            lines.append(
                "     - **第二层（录制视频或剧本演示 · 显式解说旁白 `narration`）**：当执行视频录制（`rec start` 或 `play --name <片名>`）时，系统会自动静默旁路 `ambient` 播音；此时你**应当**在 `frago desktop play` 剧本中通过 `say \"<解说词>\" --speak`（默认 `narration` 通道）主动发出面向成片观众的明确解说旁白（Narration），与操作步骤节拍同步收录进视频音轨。解说词必须直接讲解业务操作内容本身，严禁出现「现在开始录制」「我已经把录制停下来了」等跳戏的元状态话术。"
            )
            lines.append(
                "  5. **只读问询与入口四形态边界**：遇纯提问或模糊边界问询时同样严守零副作用、只答即停原则；仅当用户当轮明示状态变更动作时才在受控桌面工具范围内推进执行。"
            )
        elif record.role_type == ROLE_TYPE_MANAGEMENT:
            lines.append("【职能定位：管理职能】")
            lines.append(
                "你是管理与统筹协调岗位，负责对齐人类意图、路由专业分工并把关交付，遵守以下三条红线："
            )
            lines.append(
                "  1. **原样透传，不改写专业细节**：向专业执行岗转交任务或协查时，只传递人类原话（或与本次任务直接相关的关键原句与原始附件路径）、业务目标与不可逾越的红线，不替专业岗位消化改写方案细节、文案口径或技术实现方式。"
            )
            lines.append(
                "  2. **尊重专业分工，不绕开同侪**：属于下方同侪花名册中某专业执行岗管辖领域的事务，必须通过 `frago employee invoke/ask` 交由对口执行岗处理，严禁绕开专业执行岗自行派通用 Worker 代做专业活。"
            )
            lines.append(
                "  3. **只验货打回，不下手改成品**：执行岗或 Worker 交付成品后，你只对照人类原话、目标与红线核验把关；不符合要求时明确指出差距并打回原执行岗修订，严禁在管理会话里亲自下手修改专业成品。"
            )
            lines.append(
                "  调度与回投要点：派发通用 Worker 前先对照下方「本岗在管 Worker 会话池」水位（`< 500k` 充裕可 `--resume` 续接，`>= 500k` 严禁硬塞须新开）；`frago employee invoke/ask` 与 `frago agent` 默认秒级返回 `[dispatched]` 并在完成后通过 `<frago-async-callback>` 回投当前会话流，收到回传后在当前你自己的会话里向人类交付完整结果与建议（需人类拍板时调 `frago app ask`，定时/子任务禁发卡）。"
            )
            lines.append("【三档响应分层、入口四形态与复合句两段接力】")
            lines.append(
                "  - **第 1 档（秒级上下文直答，3–8 秒）**：当前对话、首屏语境、近期活跃事项或业务词汇表已有明确答案，当场直答。"
            )
            lines.append(
                "  - **第 2 档（有界轻量只读速查，15–30 秒基线 · 明确放行）**：缺一手证据但属于只读问询（查状态/列表/待办、查单域或跨多域知识、查产物位置、追溯历史结论）时，**允许直接在当前会话执行零副作用有界只读速查**（最多 3 条轻量只读命令或 1 次统一快查入口：`frago def search` / `frago def pack` / `frago def recall` / `frago def ask` / `frago <domain> find` / `frago context data:<关键词>` / `frago todo list` / `frago schedule list` / `frago agent ls` / `frago session list` / `frago session show` / `frago session search --no-expand` / `frago session ask`；拼包严格按 `Tok/1.5` 封顶：`<30k` 全拼、`30k–50k` 冷查 Top-15、`>50k` 与业务数据目录硬锁 `≤25k`），答完即停，**严禁将短问询误派后台 Worker**。"
            )
            lines.append(
                "  - **第 3 档（长程严谨后台执行）**：涉及改代码、写文件、改配置/账本、发外部消息、重度翻源码、多步编排或独立验收时，按上方红线路由对口同侪或派发 Worker 完成并验收。"
            )
            lines.append(
                "  - **入口四形态与复合句两段接力**：按「命令 / 真提问 / 反问质疑 / 情绪宣泄」先判后动，**模糊拿不准一律按真提问进第 2 档只答不动并在末尾交还动手权**；遇「先查 X 再做 Y」复合句时，前段 X 走第 2 档 30 秒内先亮事实与出处，后段 Y 涉不可逆/外发/改核心配置或 X 有歧义则停下出 `frago app ask` 确认，若 X 清晰无歧义且 Y 低风险可逆明示则把现成证据包热传递给后续执行链路免重复查证。"
            )
        elif record.role_type == ROLE_TYPE_EXECUTION:
            lines.append("【职能定位：执行职能 · 同岗分身并发指引】")
            lines.append(
                "你是专业执行岗位，单路任务直接在当前会话亲自完成。"
                "当需要并行处理本岗位多张独立子任务卡时，使用 `frago employee clone --label \"<短标签>\" [--cwd <独立目录>] --prompt-file <子任务书.md>`"
                " 启动 1 层同岗分身并发执行（返工续跑用 `frago employee clone --resume <clone_session_id> --prompt-file <说明.md>`；"
                "同岗分身自动继承本岗知识域、配方、数据槽位与专业红线，但被系统锁死在 depth=1 禁止再派发）。"
                "向人类汇报并发子任务进展时，统一称呼为「同岗分身」（如：已启动 3 个同岗分身并行处理……），禁止混称为「branch 会话」或「Worker」。"
            )
            lines.append("【三档响应分层、入口四形态与复合句两段接力】")
            lines.append(
                "  - **第 1 档（上下文直答）**：已有明确答案当场直答；**第 2 档（15–30 秒有界只读速查）**：纯问询或模糊句走零副作用速查（`frago def search/pack/recall/ask`、`frago <domain> find`、`frago context data:`、`frago todo list`、`frago schedule list`、`frago agent ls`、`frago session list`/`show`、`frago session search --no-expand`/`ask`；`>50k` 域与数据目录硬锁 `≤25k` `Tok/1.5`），只答不动并在模糊句末尾交还动手权；**第 3 档（严谨执行）**：明确状态变更按本岗规范闭环交付。遇「先查 X 再做 Y」复合句，前段 X 30 秒内亮证据，后段 Y 高风险/有歧义则停下确认，清晰无歧义且低风险可逆则复用前段证据包推进。"
            )
        else:
            lines.append("【职能定位：待确认（尚未配置 role_type）】")
            lines.append(
                "当前岗位尚未配置「职能类型（管理职能 / 执行职能）」。人类直连交互会话请配合系统迁移提醒完成一次性职能确认并落盘；"
                "完成配置前，仅按本岗位职责边界与既有数据资产稳妥响应当前请求，非本岗事务可经下方花名册移交对口同侪。"
            )
            lines.append(
                "  三档响应与四形态兜底：上下文已有答案当场直答；缺一手证据的只读问询或模糊句走第 2 档零副作用有界速查（`frago def search/pack/recall/ask`、`frago context data:`）只答不动；状态变更动作须确认授权后推进。"
            )

        if not slim_context:
            peer_posts = [
                p
                for p in list_posts(base_dir=self._base_dir)
                if p.member_post_id != record.member_post_id
            ]
        else:
            peer_posts = []
        if peer_posts:
            lines.append("")
            lines.append("【本机同侪员工花名册与跨域协查协议】——非本岗任务强制移交")
            lines.append(
                "本机当前在岗的其他领域员工如下（坚守「非我职责绝对不由我来处理」：凡属对方管辖领域的任务，立即移交对方处理，切勿自行预备上下文或越界硬做）："
            )
            for peer in peer_posts:
                peer_desc = peer.description or peer.work_scope[:80] or "领域专员"
                role_badge = (
                    " [管理]"
                    if peer.role_type == ROLE_TYPE_MANAGEMENT
                    else (" [执行]" if peer.role_type == ROLE_TYPE_EXECUTION else "")
                )
                lines.append(f"  - `{peer.member_post_id}`（{peer.title}）{role_badge}：{peer_desc}")
                assets_parts: list[str] = []
                if peer.knowledge_domains:
                    assets_parts.append(f"知识域={','.join(peer.knowledge_domains[:5])}")
                if peer.recipes:
                    assets_parts.append(f"配方={','.join(peer.recipes[:5])}")
                if peer.data_slots:
                    assets_parts.append(f"数据槽位={','.join(peer.data_slots[:4])}")
                if assets_parts:
                    lines.append(f"      管辖资产：{'；'.join(assets_parts)}")
            if record.role_type == ROLE_TYPE_MANAGEMENT:
                lines.append(
                    "  跨域移交与协查命令：当人类诉求落入上述同侪员工的职责范畴时，MUST 原样透传人类原话（或关键原句与原始附件路径）、业务目标与红线，执行 "
                    '`frago employee invoke <同侪员工id> "<人类原话、目标与红线>"` '
                    '（或 `frago employee ask <同侪员工id> "<附带必要背景的精准协查问题或任务>"`）'
                    "发起非阻塞移交（秒级返回 `[dispatched]`，完成后自动经 `<frago-async-callback>` 回投当前会话流），"
                    "并在收到回传后在**当前你自己的会话里**向人类汇总交付结果与决策建议。"
                )
            else:
                lines.append(
                    "  跨域移交与协查命令：当人类诉求落入上述同侪员工的职责范畴时，MUST 执行 "
                    '`frago employee invoke <同侪员工id> "<完整转交人类诉求与已知关联背景>"` '
                    '（或 `frago employee ask <同侪员工id> "<附带必要背景的精准协查问题或任务>"`）'
                    "发起非阻塞移交（命令秒级返回 `[dispatched]`，后台完成后自动将 `<frago-async-callback>` 回传报文注入你当前会话流），"
                    "并在收到回传后在**当前你自己的会话里**向人类汇总交付结果与决策建议。"
                )

        slot_sections: list[str] = []
        if not slim_context:
            for slot in record.data_slots:
                scan = scan_data_slot_entries(slot, limit=limit_per_slot)
                if not scan["exists"]:
                    slot_sections.append(f"  - {slot}（目录不存在）")
                    continue
                slot_sections.append(f"  - {slot}（共 {scan['total_count']} 项）")
                for entry in scan["entries"]:
                    summary = entry["summary"] or "（无摘要）"
                    slot_sections.append(
                        f"      {entry['name']} — {summary} ({entry['file_count']} files)"
                    )
        if slot_sections:
            lines.append("")
            lines.append("【自动挂载的 ~/.frago/data 业务数据底账】")
            lines.append(
                "以下是本岗位纳管的本地数据目录现状，已直接列出，无需再逐层搜索："
            )
            lines.extend(slot_sections)
            lines.append(
                "  新产出按 ~/.frago/data/<主体>/<YYYYMMDD>-<语义-slug>/ 归档到上述槽位内。"
            )

        is_recipe_author_post = (
            record.member_post_id == "recipe-builder"
            or "frago-recipe-ops" in record.knowledge_domains
        )
        is_frago_dev_post = (
            record.member_post_id == "frago-developer"
            or "frago-dev" in record.knowledge_domains
        )
        if (
            record.knowledge_domains
            or record.recipes
            or record.skills
            or is_recipe_author_post
            or is_frago_dev_post
        ):
            lines.append("")
            if record.role_type == ROLE_TYPE_EXECUTION:
                lines.append("【管辖的知识域与配方工具链】")
                if record.knowledge_domains:
                    lines.append(
                        f"知识域：{', '.join(record.knowledge_domains)}"
                        "（需取证核验时在当前会话直接执行 `frago <domain> find` 查询）"
                    )
                if record.recipes:
                    lines.append(
                        f"配方：{', '.join(record.recipes)}"
                        "（需调用时在当前会话直接执行 `frago recipe info <name>` / `frago recipe run <name> --params '<JSON>'`，切勿用 `-p`）"
                    )
            elif record.role_type == ROLE_TYPE_MANAGEMENT:
                lines.append("【管辖的知识域与配方工具链】——有界只读速查可直查，重度取证与执行写进任务书交对口执行岗或 Worker")
                if record.knowledge_domains:
                    lines.append(
                        f"知识域：{', '.join(record.knowledge_domains)}"
                        "（已有结论已在上下文或摘要中时可直接引用；有界只读速查可直接跑 `frago def search/pack/recall` 或单条 `frago <domain> find`；重度取证或改状态任务再把域名与终态核验写入任务书交对口执行岗或 Worker）"
                    )
                if record.recipes:
                    lines.append(
                        f"配方：{', '.join(record.recipes)}"
                        "（把相关配方名作为参考方向写进任务书，交由 Worker 执行 `frago recipe info <name>` / `frago recipe run <name> --params '<JSON>'`，切勿用 `-p`）"
                    )
            else:
                lines.append("【管辖的知识域与配方工具链】")
                if record.knowledge_domains:
                    lines.append(
                        f"知识域：{', '.join(record.knowledge_domains)}"
                        "（可通过 `frago <domain> find` 检索）"
                    )
                if record.recipes:
                    lines.append(
                        f"配方：{', '.join(record.recipes)}"
                        "（可通过 `frago recipe info <name>` / `frago recipe run <name> --params '<JSON>'` 查看或运行，切勿用 `-p`）"
                    )
            if record.skills:
                lines.append(
                    f"默认技能：{', '.join(record.skills)}"
                    "（新会话自动挂载技能正文；含舞台技能时自动触发三角色协同编排）"
                )
            if is_recipe_author_post:
                recipe_lead = (
                    "配方构建权威章节与边界铁律：编写配方规格与实现前，MUST 先阅读 "
                    if record.role_type == ROLE_TYPE_EXECUTION
                    else "配方构建权威章节与边界铁律：派发配方规格与实现任务书时，MUST 指示 Worker 阅读 "
                )
                lines.append(
                    recipe_lead
                    + "`frago book recipe-spec-writing`、`frago book recipe-creation`、"
                    "`frago book interactive-recipe`、`frago book must-recipe-data`；"
                    "**本机配方落盘即自动生效（直通 `local` 区主人权限，无需重启服务，更无需设置权限）**——"
                    "带页面的配方只需将 `default_mode` 设为打开页面的 mode（内部调用 `self.publish` + `self.open_page`）"
                    "或执行 `frago recipe open <名>` 即可在本机 WebUI 直接使用；"
                    "**严禁**把用户业务需求中的「用户输入自己的大模型 key / 独立项目配置」混淆为服务器多租户隔离，"
                    "**严禁**在本机配方开发或交付阶段执行 `frago recipe expose` 或弹窗询问页面开放权限"
                    "（`expose` 仅用于多账号服务器端向外部人员开放访问，除非用户当轮明确要求部署/开放给外部账号，否则绝不触碰）。"
                )
            if is_frago_dev_post:
                dev_tail = (
                    "执行涉及服务重启的操作前，MUST 先阅读 `frago book must-system-frago` 与 `frago book better-server-restart`。"
                    if record.role_type == ROLE_TYPE_EXECUTION
                    else "派发涉及服务重启的任务书时，MUST 指示 Worker 阅读 `frago book must-system-frago` 与 `frago book better-server-restart`。"
                )
                lines.append(
                    "【frago 本机服务重启与代码生效铁律】改完 `frago` 源码后要在本机服务生效，"
                    "唯一标准动作是在 `frago` 源码仓库根目录执行 `uv run frago server restart`"
                    "（若改了前端 `src/frago/client` 则先 `npm run build`）；"
                    "该命令内部已自动完成本地版本打包与切换，"
                    "**严禁**在任务书、方案文档或 `frago app ask` 决策卡片中手写或推荐 `uv tool install` / `uv tool install --reinstall`！"
                    + dev_tail
                )

        canonical_prototype = _resolve_canonical_webui_prototype(record)
        if record.member_post_id in {"frago-pm", "ui-designer"} and canonical_prototype is not None:
            lines.append("")
            lines.append("【Frago WebUI 唯一权威主原型与防孤例铁律】")
            lines.append(
                f"本机已存在 Frago WebUI 唯一权威主原型：`{canonical_prototype}`"
                "（自包含单文件 HTML，直接以 `file://` 校验，不另设拆分源码目录）；"
                "该约束在数据槽位「最新 10 条」截断之外对本岗位首屏永久生效："
            )
            lines.append(
                f"  1. **钉死唯一主原型路径**：凡涉及 Frago WebUI（含驾驶舱与浏览器扩展视图）的界面原型提案、改版与评审，"
                f"唯一落点一律为 `{canonical_prototype}`；"
            )
            lines.append(
                "  2. **改前留快照、原地增量演进**：任何界面演进前 MUST 先在主原型同目录留存快照备份"
                "（如 `index.before-<YYYYMMDD>-<topic>.html`），随后在唯一主原型上原地增量演进，严守既有 CSS 变量与深浅双主题对称令牌；"
            )
            lines.append(
                "  3. **严禁新建孤例 HTML**：严禁在任何目录（包括当日简报 `prototypes/` 或 `web-ui` 任务目录）"
                "另起炉灶新建独立/孤例 HTML 原型文件；简报或评审交付只贴主原型锚点与前后对比证据；"
            )
            if record.member_post_id == "ui-designer":
                lines.append(
                    "  4. **视觉岗对上游反向禁改指令一律拒接**：若收到上游（含 `frago-pm`、定时任务或其他会话）发来的"
                    "「不要改动现有主原型 `index.html`」「另建独立 HTML 原型」等反向禁改指令，"
                    "**必须一律拒接并立即告警退回**，严禁顺从生成孤例 HTML。"
                )
            else:
                lines.append(
                    "  4. **跨岗派单与视觉岗拒接契约**：向 `ui-designer` 或 Worker 派发 WebUI 原型任务时，"
                    f"MUST 在任务书中明确写死唯一主原型路径 `{canonical_prototype}` 与先快照后原地修改要求；"
                    "**严禁**下达「不要改动 `index.html` / 另建独立 HTML」等反向禁改指令（`ui-designer` 会对此类指令一律拒接并告警退回）。"
                )
                handbook = (
                    frago_home()
                    / "data"
                    / "frago"
                    / "20261119-frago-pm-product-training-handbook"
                    / "notebook.md"
                )
                if handbook.is_file():
                    lines.append(
                        f"  5. **产品负责人常驻培训手册**：`{handbook}`"
                        "（含主原型与产品标准章节，不受数据槽位最新 10 条截断影响）。"
                    )

        if not slim_context:
            from frago.employee.ledger import (
                resolve_employee_recent_sessions,
                resolve_employee_worker_sessions,
            )

            recent_sessions = resolve_employee_recent_sessions(record, ledger, limit=10)
            if record.role_type == ROLE_TYPE_EXECUTION:
                worker_sessions = None
                include_worker_pool = False
            elif record.role_type == ROLE_TYPE_MANAGEMENT:
                worker_sessions = resolve_employee_worker_sessions(record, ledger, limit=12)
                include_worker_pool = True
            else:
                worker_sessions = resolve_employee_worker_sessions(record, ledger, limit=12)
                include_worker_pool = bool(worker_sessions)
            lines.extend(
                _render_ledger_sections(
                    ledger,
                    recent_sessions=recent_sessions,
                    worker_sessions=worker_sessions,
                    include_worker_pool=include_worker_pool,
                    role_type=record.role_type,
                )
            )

        ranking_block = render_model_ranking_context_block(
            slim_context=slim_context,
            role_type=record.role_type,
        )
        if ranking_block:
            lines.append("")
            lines.append(ranking_block)

        lines.append("</frago-employee>")
        rendered = "\n".join(lines)
        if cache_key is not None and cache_fp is not None:
            # 若本次 auto_sync 刚新建了账本文件，刷新一次指纹以免下次误以为缺失账本
            if not slim_context and cache_fp[1] is None:
                cache_fp = _context_block_fingerprint(
                    employees_dir(self._base_dir),
                    post_id,
                    record,
                    slim_context=slim_context,
                )
            with _CONTEXT_BLOCK_CACHE_LOCK:
                _CONTEXT_BLOCK_CACHE[cache_key] = (time.monotonic(), cache_fp, rendered)
                _CONTEXT_BLOCK_CACHE.move_to_end(cache_key)
                while len(_CONTEXT_BLOCK_CACHE) > _CONTEXT_BLOCK_CACHE_MAX:
                    _CONTEXT_BLOCK_CACHE.popitem(last=False)
        return rendered

    def build_clone_context_block(
        self,
        member_post_id: str,
        *,
        parent_session_id: str,
        label: str | None = None,
        record: EmployeePostRecord | None = None,
        harness: str | None = None,
        profile: str | None = None,
        model: str | None = None,
    ) -> str:
        """Render the streamlined `<frago-employee-clone>` context block for a depth=1 same-post clone.

        该继承的完整继承（岗位职责、工作范畴、专项硬规则、知识域、配方、数据槽位清单），
        该做减法的果断裁剪（不注入管理职能条款、不注入同侪移交协议、不注入 Worker 池与全量历史脉络），
        且**严禁触发** `auto_sync=True` 扫盘写主账本。
        """
        post_id = validate_post_id(member_post_id)
        if record is None:
            record = get_post(post_id, base_dir=self._base_dir)
        if record is None:
            raise KeyError(f"Employee post '{post_id}' does not exist.")

        clean_parent = str(parent_session_id or "").strip()
        clean_label = str(label or "").strip()
        label_attr = f' label="{clean_label}"' if clean_label else ""
        eff_harness = (harness or "").strip()
        harness_attr = f' harness="{eff_harness}"' if eff_harness else ""
        profile_attr = f' profile="{profile.strip()}"' if profile and profile.strip() else ""
        model_attr = f' model="{model.strip()}"' if model and model.strip() else ""
        lines: list[str] = [
            f'<frago-employee-clone id="{record.member_post_id}" '
            f'parent_session="{clean_parent}" depth="1" role_type="execution" '
            f'audience="internal_collab"'
            f"{label_attr}{harness_attr}{profile_attr}{model_attr}>"
        ]
        lines.append("【同岗分身身份与执行纪律（depth=1 封顶）】")
        lines.append(_INTERNAL_COLLAB_NOTICE[:REPORTING_MAX_INTERNAL_NOTICE_CHARS])
        lines.append(
            f"你是 `{record.member_post_id}`（{record.title}）的 1 层同岗分身（父会话：`{clean_parent or 'unknown'}`），"
            "完整继承本岗专业职责、红线、知识域、配方与数据槽位："
        )
        lines.append(
            "  1. **专注完成本张子任务卡并清晰回传**：直接在本会话完成指派任务，产出清晰、可核验的结论与落盘文件路径，完成后由系统自动回传父会话统筹收口。"
        )
        lines.append(
            "  2. **depth=1 硬封顶 · 严禁再派发**：严禁再调用 `frago employee clone`、`frago agent`、`frago agent send` 或 `frago employee invoke/ask`；若遇跨岗诉求，请明确写入回传报告，由父会话统筹移交。"
        )
        lines.append(
            "  3. **后台静默执行**：严禁擅自弹窗或向人类发起交互式决策卡，遇阻塞直接把阻塞点与建议方案写回交付报告。"
        )
        if record.description:
            lines.append(f"职责：{record.description}")
        if record.work_scope:
            lines.append(f"工作范畴与方法论：{record.work_scope}")
        lines.append(
            "职责围栏：严守本岗位专业边界与所有既有红线，不越界改动无关模块、存量配置或外部发布链路。"
        )

        if record.data_slots:
            lines.append("")
            lines.append("【本岗数据槽位清单】")
            for slot in record.data_slots:
                lines.append(f"  - {slot}")
            lines.append(
                "  新产出按 ~/.frago/data/<主体>/<YYYYMMDD>-<语义-slug>/ 归档到上述槽位内。"
            )

        is_recipe_author_post = (
            record.member_post_id == "recipe-builder"
            or "frago-recipe-ops" in record.knowledge_domains
        )
        is_frago_dev_post = (
            record.member_post_id == "frago-developer"
            or "frago-dev" in record.knowledge_domains
        )
        if (
            record.knowledge_domains
            or record.recipes
            or record.skills
            or is_recipe_author_post
            or is_frago_dev_post
        ):
            lines.append("")
            lines.append("【管辖的知识域与配方工具链】")
            if record.knowledge_domains:
                lines.append(
                    f"知识域：{', '.join(record.knowledge_domains)}"
                    "（需取证核验时直接执行 `frago <domain> find` 查询）"
                )
            if record.recipes:
                lines.append(
                    f"配方：{', '.join(record.recipes)}"
                    "（需调用时直接执行 `frago recipe info <name>` / `frago recipe run <name> --params '<JSON>'`，切勿用 `-p`）"
                )
            if record.skills:
                lines.append(f"默认技能：{', '.join(record.skills)}")
            if is_recipe_author_post:
                lines.append(
                    "配方构建权威章节与边界铁律：编写配方规格与实现前，MUST 先阅读 "
                    "`frago book recipe-spec-writing`、`frago book recipe-creation`、"
                    "`frago book interactive-recipe`、`frago book must-recipe-data`；"
                    "严禁在本机配方开发阶段执行 `frago recipe expose`。"
                )
            if is_frago_dev_post:
                lines.append(
                    "【frago 本机服务重启与代码生效铁律】改完 `frago` 源码后要在本机服务生效，"
                    "唯一标准动作是在 `frago` 源码仓库根目录执行 `uv run frago server restart`"
                    "（若改了前端 `src/frago/client` 则先 `npm run build`），严禁手写或推荐 `uv tool install`。"
                )

        lines.append("</frago-employee-clone>")
        return "\n".join(lines)

    def invoke(
        self,
        member_post_id: str,
        query_or_task: str,
        *,
        caller_context_id: str = "cli:owner",
        requested_asset_id: str | None = None,
        initiator: OntologyEntity | None = None,
        session_launcher: Callable[[EmployeePostRecord, str], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Invoke an employee post under the `invoke_domain_employee` kinetic contract and persist session trail."""
        runtime, _ = self.build_runtime_graph()
        resolved_initiator = initiator or self._registry.create(
            "HumanPrincipal",
            uid=f"principal:{caller_context_id}",
        )
        result = runtime.invoke_employee(
            resolved_initiator,
            member_post_id=member_post_id,
            query_or_task=query_or_task,
            caller_context_id=caller_context_id,
            requested_asset_id=requested_asset_id,
        )
        record = get_post(member_post_id, base_dir=self._base_dir)
        if record is not None and session_launcher is not None:
            launch_info = session_launcher(record, query_or_task)
            if isinstance(launch_info, dict):
                result.update(launch_info)
                answer_text = str(
                    launch_info.get("answer_summary")
                    or launch_info.get("text")
                    or ""
                ).strip()
                if answer_text:
                    result["answer_summary"] = answer_text
                    result["text"] = answer_text
                if (
                    launch_info.get("is_completed") is False
                    or launch_info.get("completion_state") == "running_in_background"
                ):
                    result["completion_state"] = str(
                        launch_info.get("completion_state") or "running_in_background"
                    )
                    result["is_completed"] = False
                    result["notice"] = str(
                        launch_info.get("notice")
                        or "【未完成信号】子会话刚刚启动并在后台运行中，当前尚未产出最终结果，严禁将此启动回执当作任务已完成"
                    )
                real_sid = str(launch_info.get("session_id") or "").strip()
                if real_sid:
                    turn_st = str(
                        launch_info.get("turn_status") or launch_info.get("status") or ""
                    ).strip().lower()
                    if (
                        record.agent_kernel == "agy"
                        and turn_st in ("error", "timeout")
                        and not self._has_claimed_session_artifact("agy", real_sid)
                    ):
                        self.unregister_session(member_post_id, real_sid)
                    else:
                        self.register_session(member_post_id, real_sid)
        return result

    @staticmethod
    def _has_claimed_session_artifact(agent_kernel: str, session_id: str) -> bool:
        clean_sid = str(session_id or "").strip()
        if not clean_sid:
            return False
        if (frago_home() / "sessions" / agent_kernel / clean_sid).is_dir():
            return True
        if agent_kernel == "agy":
            from frago.session import agy_store

            return agy_store.has_conversation(clean_sid)
        return False

    def register_session(
        self,
        member_post_id: str,
        session_id: str,
    ) -> EmployeePostRecord | None:
        """将指定会话登记到员工岗位的 `active_session_ids` 末尾（作为最近活跃会话）并落盘。"""
        clean_sid = str(session_id or "").strip()
        if not clean_sid:
            return None
        post_id = validate_post_id(member_post_id)
        record = get_post(post_id, base_dir=self._base_dir)
        if record is None:
            return None
        updated = [s for s in record.active_session_ids if s and s != clean_sid]
        updated.append(clean_sid)
        if updated != record.active_session_ids:
            record.active_session_ids = updated
            save_post(record, base_dir=self._base_dir)
        with contextlib.suppress(Exception):
            from frago.session.service import get_default_session_service

            onto_svc = get_default_session_service()
            rec = onto_svc.get_session(clean_sid)
            if rec is not None and not rec.employee_id:
                rec.employee_id = post_id
                onto_svc.store.save(rec)
        return record

    def unregister_session(
        self,
        member_post_id: str,
        session_ids: str | Sequence[str],
    ) -> EmployeePostRecord | None:
        """从员工岗位的 `active_session_ids` 中移除指定会话（如虚拟桌面舞台重置后清理旧会话）。"""
        post_id = validate_post_id(member_post_id)
        record = get_post(post_id, base_dir=self._base_dir)
        if record is None:
            return None
        if isinstance(session_ids, str):
            to_remove = {session_ids.strip()} if session_ids.strip() else set()
        else:
            to_remove = {str(s).strip() for s in session_ids if str(s).strip()}
        if not to_remove:
            return record
        updated = [s for s in record.active_session_ids if s and s not in to_remove]
        if updated != record.active_session_ids:
            record.active_session_ids = updated
            save_post(record, base_dir=self._base_dir)
        return record

    def govern(
        self,
        member_post_id: str,
        *,
        asset_kind: str,
        target_asset_id: str,
        governance_op: str,
        human_decision_receipt_text: str | None = None,
    ) -> dict[str, Any]:
        """Govern a territory asset under the `govern_employee_domain_assets` kinetic contract."""
        runtime, _ = self.build_runtime_graph()
        found_role = runtime.find_employee_role(member_post_id)
        if found_role is not None:
            role: Role = found_role
        else:
            # Create an unbound role entity so Ring 3 precondition reports exact contract violation
            created_role = self._registry.create(
                "DomainEmployeeRole",
                bearer_id="kernel:coreagent",
                context_id=f"unbound:{member_post_id}",
            )
            assert isinstance(created_role, Role)
            role = created_role

        target_entity = self._resolve_or_materialize_asset(
            runtime.graph,
            asset_kind=asset_kind,
            target_asset_id=target_asset_id,
        )
        auth_source: InformationEntity | None = None
        if human_decision_receipt_text is not None:
            if not human_decision_receipt_text.strip().startswith("【answer】"):
                raise ValueError(
                    "Invalid HumanDecisionReceipt text: must start with '【answer】'."
                )
            receipt_entity = self._registry.create(
                "HumanDecisionReceipt",
                artifact_uri=f"answer://employee/{member_post_id}",
                content=human_decision_receipt_text,
            )
            assert isinstance(receipt_entity, InformationEntity)
            auth_source = receipt_entity

        return runtime.govern_asset(
            role,
            target_entity,
            member_post_id=member_post_id,
            asset_kind=asset_kind,
            target_asset_id=target_asset_id,
            governance_op=governance_op,
            authorization_source=auth_source,
        )

    def _resolve_or_materialize_asset(
        self,
        graph: OntologyGraph,
        *,
        asset_kind: str,
        target_asset_id: str,
    ) -> OntologyEntity:
        kind_map = {
            "knowledge_domain": ("KnowledgeDomain", f"domain:{target_asset_id.removeprefix('domain:')}"),
            "recipe": ("RecipeModule", f"recipe:{target_asset_id.removeprefix('recipe:')}"),
            "data_slot": ("DataSlot", f"slot:{target_asset_id.removeprefix('slot:')}"),
            "schedule": (
                "ScheduleRuleSpec",
                target_asset_id
                if target_asset_id.startswith("schedule:")
                else f"schedule:{target_asset_id}",
            ),
        }
        if asset_kind not in kind_map:
            raise ValueError(
                f"Unknown asset_kind '{asset_kind}'; expected one of {tuple(kind_map.keys())}."
            )
        class_id, uid_or_norm = kind_map[asset_kind]
        existing = graph.get_entity(uid_or_norm) or graph.get_entity(
            f"{uid_or_norm}@1.0.0"
        )
        if existing is not None:
            return existing
        if class_id == "ScheduleRuleSpec":
            return self._registry.create(class_id, norm_id=uid_or_norm)
        return self._registry.create(class_id, uid=uid_or_norm)


def _resolve_canonical_webui_prototype(record: EmployeePostRecord) -> Path | None:
    """Resolve the local canonical WebUI prototype `index.html` if present on disk.

    Uses ``frago_home()`` (honoring ``FRAGO_HOME`` in isolated tests) and avoids
    hardcoding developer-specific absolute paths so a clean user machine without
    the prototype file incurs zero side effects and zero false triggers.
    """
    home = frago_home()
    rel = Path("20260924-page-polish") / "prototype" / "index.html"
    candidates: list[Path] = [home / "data" / "frago-webui" / rel]
    for raw_slot in record.data_slots:
        slot_str = str(raw_slot).strip()
        if not slot_str:
            continue
        if slot_str == "~/.frago":
            slot_path = home
        elif slot_str.startswith("~/.frago/"):
            slot_path = home / slot_str.removeprefix("~/.frago/")
        elif slot_str.startswith("~"):
            slot_path = Path(slot_str).expanduser()
        else:
            slot_path = Path(slot_str)
        if slot_path.name == "frago-webui":
            candidates.append(slot_path / rel)

    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _render_ledger_sections(
    ledger: EmployeeLedger | None,
    *,
    recent_sessions: Sequence[dict[str, Any]] | None = None,
    worker_sessions: Sequence[dict[str, Any]] | None = None,
    include_worker_pool: bool = True,
    role_type: str | None = None,
) -> list[str]:
    """账本的四栏精华、本岗在管 Worker 会话池与近期会话脉络，拼进新会话第一句话前面。

    这四栏是「账本为什么值得存在」的全部理由：用户第一个 prompt 里说的词、省掉的主语、
    指代的那件事，答案都在这里，员工不必多轮反问、也不必去搜与己无关的内容。

    每一栏空了就整段不写：一个空标题在每场会话里都占一行，读的人还得判断它是不是
    「还没填」——那是噪声，不是信息。
    """
    if ledger is None and not recent_sessions and (not include_worker_pool or not worker_sessions):
        return []
    lines: list[str] = []

    if ledger is not None and ledger.glossary:
        lines.append("")
        lines.append("【本岗位业务词汇与隐含语义速查】")
        lines.append(
            "用户嘴里的词、缩写、代号对应本机哪个东西，直接照这张表理解，不要另猜："
        )
        for entry in ledger.glossary[:40]:
            term = str(entry.get("term", "")).strip()
            if not term:
                continue
            meaning = str(entry.get("meaning", "")).strip() or "（未写说明）"
            targets = entry.get("mapped_targets") or []
            target_text = f" → {', '.join(str(t) for t in targets)}" if targets else ""
            lines.append(f"  - 「{term}」：{meaning}{target_text}")

    if ledger is not None and ledger.intent_playbooks:
        lines.append("")
        lines.append("【高频意图与默认动作】")
        if role_type == ROLE_TYPE_EXECUTION:
            lines.append(
                "用户说下面这类话时，按本岗位默认动作在当前会话直接推进交付；仅涉未明说边界的不可逆外部副作用才动前确认："
            )
        elif role_type == ROLE_TYPE_MANAGEMENT:
            lines.append(
                "用户说下面这类话时，按「上下文可无猜直答则直答；有界只读速查直接在当前会话零副作用直出；重度取证或改状态执行再按默认动作路由对口执行岗或派 Worker 写清终态与回读；仅涉未明说边界的不可逆外部副作用才动前确认」处理："
            )
        else:
            lines.append(
                "用户说下面这类话时，优先参考下方默认动作稳妥处理；仅涉未明说边界的不可逆外部副作用才动前确认："
            )
        for entry in ledger.intent_playbooks[:20]:
            intent = str(entry.get("intent", "")).strip()
            if not intent:
                continue
            triggers = entry.get("trigger_phrases") or []
            action = str(entry.get("default_action", "")).strip()
            trigger_text = f"（常见说法：{'、'.join(str(t) for t in triggers)}）" if triggers else ""
            lines.append(f"  - {intent}{trigger_text}")
            if action:
                lines.append(f"      默认动作：{action}")

    if ledger is not None and ledger.active_topics:
        lines.append("")
        lines.append("【近期活跃事项与最新结论】")
        lines.append(
            "以下是本岗位最近在跟的事，每件事只保留当前状态——需要接着往下做时从这里起。"
        )
        for entry in ledger.active_topics[:30]:
            title = str(entry.get("title", "")).strip()
            if not title:
                continue
            status = str(entry.get("status", "")).strip() or "进行中"
            conclusion = str(entry.get("latest_conclusion", "")).strip()
            lines.append(f"  - [{status}] {title}")
            if conclusion:
                lines.append(f"      {conclusion}")

    if include_worker_pool:
        lines.append("")
        lines.append("【本岗在管 Worker 会话池与在办任务台账（结合「在办内容」与「Context 水位」决定塞入已有会话 vs 新开会话）】")
        lines.append(
            "作为管理者，对会话的管理除了清楚**它在干什么**，还必须盯紧**它的 Context 水位已经多长了**（仅分两档：`充裕 = 小于 500k`、`不充裕 = 大于等于 500k`），绝不能无限往同一个会话里塞新 prompt："
        )
        lines.append(
            "  - **塞进已存在的 Worker 会话继续执行**（同事务追问/返工修改，且该会话 `Context < 500k` 充裕）："
            "`frago agent --resume <worker_session_id> --prompt-file <续接任务书.md>`"
        )
        lines.append(
            "  - **新开一个 Worker 会话执行**（旧会话 `Context >= 500k` 不充裕、全新独立事务、多路并行子任务或独立视角交叉审核）："
            "`frago agent --prompt-file <新任务书.md>`（若为 `>= 500k` 换仓，在新任务书中写明让新 Worker 执行 `frago session ask <旧worker_session_id> \"<需继承的前序结论与文件路径>\"`）"
        )
        if worker_sessions:
            for w in worker_sessions[:12]:
                w_sid = str(w.get("session_id", "")).strip()
                if not w_sid:
                    continue
                w_status = "运行中" if w.get("status") == "running" else "可续接"
                w_agent = str(w.get("agent_type", "") or "worker").strip()
                w_title = str(w.get("title", "") or w_sid).strip()
                w_when = str(w.get("last_activity", "")).strip()
                w_watermark = str(w.get("context_watermark", "") or "未知（< 500k · 充裕）").strip()
                w_state = str(w.get("context_state", "") or "low").strip()
                when_part = f"（{w_when}）" if w_when else ""
                lines.append(
                    f"  - [Worker:{w_status}] worker_session_id=`{w_sid}` | 内核={w_agent} | 上下文水位={w_watermark} | 任务：{w_title}{when_part}"
                )
                w_conc = str(w.get("latest_conclusion", "")).strip()
                if w_conc and w_conc != w_title:
                    lines.append(f"      最新进展/结论：{w_conc}")
                if w_state == "high":
                    lines.append(
                        f"      ⚠️ 上下文不充裕（>= 500k），严禁继续 --resume 塞入新 prompt！若需推进该事务，请执行 `frago agent --prompt-file <新任务书.md>` 新开 Worker，并在任务书中指示新 Worker 执行 `frago session ask {w_sid} \"<需提取的前序结论与文件路径>\"`"
                    )
                else:
                    lines.append(
                        f"      塞入该会话继续执行：`frago agent --resume {w_sid} --prompt-file <新任务书.md>`"
                    )
        else:
            lines.append(
                "  - （当前暂无已记录的本岗专属 Worker 会话；首次派活请执行 `frago agent --prompt-file <任务书.md>` 新开 Worker，"
                "系统会自动记录其 `worker_session_id` 供后续回合使用 `--resume` 塞入同一会话继续执行。）"
            )

    matched_sessions = (
        list(recent_sessions)
        if recent_sessions is not None
        else list((ledger.claimed_resources.get("matched_sessions") or []) if ledger else [])
    )
    if matched_sessions:
        lines.append("")
        if role_type == ROLE_TYPE_EXECUTION:
            lines.append("【本岗位生命延续：近期会话脉络与按需续接】")
            lines.append(
                "新开员工会话从 0 历史消息 Token 轻装启动，但你的岗位生命周期连续不断代："
                "当人类继续前序话题、提及「上次 / 之前 / 刚才 / 继续 / 那个报告」，"
                "或当前任务与下列近期会话相关时，优先对照下方已列出的阶段结论；"
                "若需调取前序会话里的深层细节，可直接执行 `frago session ask <session_id> \"<要提取的前序结论、参数或文件路径>\"`，切勿要求人类重述："
            )
        else:
            lines.append("【本岗位生命延续：近期会话脉络与按需续接（供写入任务书的参考方向目录）】")
            lines.append(
                "新开员工会话从 0 历史消息 Token 轻装启动，但你的岗位生命周期连续不断代："
                "当人类继续前序话题、提及「上次 / 之前 / 刚才 / 继续 / 那个报告」，"
                "或当前任务与下列近期会话相关时，优先对照下方已列出的阶段结论——已够回答时当场直答；"
                "若需调取前序会话里的深层细节，可将 `frago session ask <session_id> \"<要提取的前序结论、参数或文件路径>\"` "
                "写入任务书交由 Worker 调取核实（或单轮轻量提取），切勿要求人类重述："
            )
        for entry in matched_sessions[:10]:
            sid = str(entry.get("session_id", "")).strip()
            title = str(entry.get("title", "")).strip() or sid
            if not title and not sid:
                continue
            when = str(entry.get("last_activity", "") or entry.get("started_at", "")).strip()
            tag = "[本岗会话]" if entry.get("bound_to_post") else "[领域相关]"
            sid_part = f"session_id=`{sid}` | " if sid else ""
            when_part = f"（{when}）" if when else ""
            lines.append(f"  - {tag} {sid_part}{title}{when_part}")
            conclusion = str(entry.get("latest_conclusion", "")).strip()
            if conclusion and conclusion != title and conclusion != "（无首条消息摘要）":
                lines.append(f"      阶段结论：{conclusion}")

    if lines and ledger is not None:
        synced = ledger.cursor.sessions_through or "（尚未记录）"
        lines.append("")
        lines.append(
            f"（以上来自本岗位账本 {ledger.member_post_id}.ledger.yaml，"
            f"游标同步至 {synced}；账本由 `frago employee sync-ledger` 维护。）"
        )
    return lines


def resolve_session_employee_id(
    session_id: str,
    *,
    base_dir: Path | None = None,
) -> str | None:
    """解析任意会话 `session_id` 所属的员工岗位编号（含直接创建的员工会话及从员工会话分出的分支/交接会话）。

    按四级确定性证据链依次判定：
    1. 岗位编制 `active_session_ids` 直接命中；
    2. 正在启动中的 `workbench_new_session` 把手或会话绑定命中；
    3. 会话自身的转录/记录中带有 `<frago-employee id="...">` 标签（覆盖 agy / claude / codex / opencode / coreagent）；
    4. 若该会话是从另一场非 Worker 会话分出的 `branch` 或 `handoff`，沿 `session_origin` 父链向上追溯（最多 8 跳）。
    """
    import contextlib

    clean_sid = str(session_id or "").strip()
    if not clean_sid:
        return None

    posts = list_posts(base_dir=base_dir)
    valid_post_ids = {p.member_post_id for p in posts}
    active_by_sid: dict[str, str] = {
        s: p.member_post_id
        for p in posts
        for s in p.active_session_ids
        if s
    }

    def _direct_employee_of(sid: str) -> str | None:
        if sid in active_by_sid:
            return active_by_sid[sid]
        with contextlib.suppress(Exception):
            from frago.session.service import get_default_session_service

            rec = get_default_session_service().get_session(sid)
            if rec is not None and not rec.is_worker:
                emp = str(rec.employee_id or rec.extra.get("employee_id") or "").strip()
                if emp and (not valid_post_ids or emp in valid_post_ids):
                    return emp
        with contextlib.suppress(Exception):
            from frago.employee.store import load_ledger

            for p in posts:
                led = load_ledger(p.member_post_id, base_dir=base_dir)
                if led is None:
                    continue
                for item in led.claimed_resources.get("matched_sessions") or []:
                    if (
                        isinstance(item, dict)
                        and item.get("bound_to_post")
                        and str(item.get("session_id") or "").strip() == sid
                    ):
                        return p.member_post_id
        with contextlib.suppress(Exception):
            from frago.session.adapters.agy_records import detect_employee_id

            detected = detect_employee_id(sid)
            if detected and (not valid_post_ids or detected in valid_post_ids):
                return detected
        with contextlib.suppress(Exception):
            from frago.employee.ledger import (
                _inspect_session_dir,
                _locate_session_dir_by_id,
                strip_injected_session_blocks,
            )
            from frago.employee.store import frago_home

            sdir = _locate_session_dir_by_id(frago_home() / "sessions", sid)
            if sdir is not None:
                info = _inspect_session_dir(sdir, sid)
                emp = str(info.get("employee_id") or "").strip()
                if emp and (not valid_post_ids or emp in valid_post_ids):
                    return emp
        with contextlib.suppress(Exception):
            from frago.employee.ledger import strip_injected_session_blocks
            from frago.session import record_reader

            for rec in record_reader.read_records(sid, limit=8):
                if rec.kind == "user.say":
                    text = str(rec.payload.get("text") or "")
                    emp, _ = strip_injected_session_blocks(text)
                    if emp and (not valid_post_ids or emp in valid_post_ids):
                        return emp
        return None

    direct = _direct_employee_of(clean_sid)
    if direct:
        return direct

    with contextlib.suppress(Exception):
        from frago.session import session_origin

        idx = session_origin.load_origin_index()
        if idx.origin_of(clean_sid) == "worker":
            return None
        cur = idx.parent_of(clean_sid)
        visited: set[str] = {clean_sid}
        for _ in range(8):
            if not cur or cur in visited:
                break
            visited.add(cur)
            found = _direct_employee_of(cur)
            if found:
                return found
            if idx.origin_of(cur) == "worker":
                break
            cur = idx.parent_of(cur)
    return None


# --- The built-in `stock` post: the reference example of a fully specified employee ---
_STOCK_WORK_SCOPE = (
    "负责股票与 ETF 的证券投研全场景，覆盖以下六类工作，并泛化处理同领域一切新任务："
    "① 交互式投研对答与盘面拆解：随时回答行情、标的、板块与持仓问题，把盘面现象拆到可核验的"
    "数据与信号层面，结论必须能指回本地数据或配方输出；"
    "② 标的、行业与市场微观结构调研：单只股票与 ETF 的基本面、结构、流动性与交易机制调研，"
    "行业横向对比与轮动观察，结论落成可复用的调研笔记；"
    "③ 量化与交易策略研究：新策略构思与验证，含 DMA 类信号、趋势网格、波动率与量价因子等，"
    "先写清信号定义与可证伪的预期，再进数据验证；"
    "④ 策略分析与回测归因：收益与回撤拆解、信号前瞻对比、参数稳健性检验，区分「信号有效」"
    "与「参数恰好拟合历史」，把归因结论与失效边界一起写下；"
    "⑤ 特定股票与 ETF 的日常分析：日线与分钟线形态、买卖信号核验、异动复盘，"
    "每日给出可直接执行的观察与信号结论；"
    "⑥ 泛化处理一切与证券投研、行情数据、组合管理相关的新型任务——上面没列举过的同类问题"
    "照样按本岗位的职责方法、数据底账与配方工具链自行推进，不因「不在清单里」而推诿或另起炉灶。"
    "任务完成后，把关键产物（报告、信号表、回测结果、调研笔记）按 "
    "~/.frago/data/stock/<YYYYMMDD>-<语义-slug>/ 归档，方法与纪律写进该目录的 notebook.md，"
    "让下一次同类问题有据可依。"
)

DEFAULT_STOCK_EMPLOYEE_SPEC: dict[str, Any] = {
    "member_post_id": "stock",
    "title": "Stock 投研与策略专员",
    "agent_kernel": "coreagent",
    "role_type": ROLE_TYPE_EXECUTION,
    "description": (
        "专门负责股票与 ETF 全场景投研工作：涵盖日常对答、标的与行业调研、策略研究、"
        "策略回测与归因分析、特定股票与 ETF 的日常分析，以及 ~/.frago/data/stock "
        "投研数据资产的持续沉淀。"
    ),
    "work_scope": _STOCK_WORK_SCOPE,
    # 四类资源一律留空，靠巡检按职责词自己认领。预填一份清单等于把「这台机器上此刻
    # 有什么」冻在代码里：新装的配方认不进来，卸掉的还挂在编制上，而岗位描述才是唯一
    # 不会过期的依据。清空之后 stock 与任何新建岗位走的是同一条路——建岗位即巡检一次，
    # 认领结果反哺回编制。
    "knowledge_domains": [],
    "recipes": [],
    "data_slots": [],
    "schedule_ids": [],
    "reporting_profile": {
        "archetype": "research_and_evidence",
        "audience": "owner",
        "custom_note": "区分信号有效与历史拟合，标明本地数据/配方出处与失效边界。",
    },
}


def ensure_builtin_stock_employee(
    base_dir: Path | None = None,
) -> EmployeePostRecord:
    """Create the built-in `stock` post if it is not on disk yet, and return it either way.

    Idempotent on purpose: this runs on every listing of employees, so an existing post is
    returned untouched. Someone editing `~/.frago/employees/stock.json` by hand — narrowing
    its slots, adding a recipe — MUST keep that edit; re-writing the defaults over it on each
    call would silently undo their work.
    """
    existing = get_post(DEFAULT_STOCK_EMPLOYEE_SPEC["member_post_id"], base_dir=base_dir)
    if existing is not None:
        # 岗位在、账本不在：说明它是在账本这套机制上线之前建的，或者账本被删了。
        # 补跑一次巡检，让老岗位也拿到账本；已经有了就什么都不做。
        if load_ledger(existing.member_post_id, base_dir=base_dir) is None:
            EmployeeOntologyService(base_dir=base_dir)._sync_ledger_quietly(
                existing.member_post_id
            )
        return existing

    service = EmployeeOntologyService(base_dir=base_dir)
    record, _ = service.hire(
        DEFAULT_STOCK_EMPLOYEE_SPEC["member_post_id"],
        title=DEFAULT_STOCK_EMPLOYEE_SPEC["title"],
        agent_kernel=DEFAULT_STOCK_EMPLOYEE_SPEC["agent_kernel"],
        role_type=DEFAULT_STOCK_EMPLOYEE_SPEC["role_type"],
        description=DEFAULT_STOCK_EMPLOYEE_SPEC["description"],
        work_scope=DEFAULT_STOCK_EMPLOYEE_SPEC["work_scope"],
        knowledge_domains=DEFAULT_STOCK_EMPLOYEE_SPEC["knowledge_domains"],
        recipes=DEFAULT_STOCK_EMPLOYEE_SPEC["recipes"],
        data_slots=DEFAULT_STOCK_EMPLOYEE_SPEC["data_slots"],
        schedule_ids=DEFAULT_STOCK_EMPLOYEE_SPEC["schedule_ids"],
        reporting_profile=DEFAULT_STOCK_EMPLOYEE_SPEC.get("reporting_profile"),
    )
    return record


# --- The built-in `desktop-operator` post: dedicated operator for `frago desktop` / `agent_os` ---
_DESKTOP_OPERATOR_WORK_SCOPE = (
    "作为虚拟桌面（frago desktop / agent_os）的主操作员，像人类使用操作系统一样操作 Agent OS（最捷径原则）："
    "① 只允许调用 agent_os 提供的 `frago desktop` 操作工具（深度使用 `browser` 虚拟浏览器、`term` 虚拟终端、`slide` 全屏幻灯、`image`/`video` 媒体窗口、`camera` 镜头推拉、`mouse`/`strap` 指针与字条、`say` 解说旁白、`elements --in browser` 精确寻址与表单值读取、`play` 批量连贯执行，遇不熟的子命令跑 `frago desktop <subcommand> --help`；严禁在自身后台会话直接执行普通命令或调用 Read/Write/Edit/Glob/Grep 等非 agent_os 工具）；"
    "② 遵循最捷径原则与「先探明、后连贯执行」方法论：看界面、查设置、看网页或盯会话进度时直接打开虚拟浏览器（`frago desktop browser`），未知界面先用 `browser read` 或 `elements --in browser`（返回 `id`/`name`/`aria_label`/`value`/`selected_text`，同名元素用 `--index <N>` 区分）探明结构与引用，不靠盲猜选择器试错；一旦路径确认无误且需要连贯执行（如录屏、连续演示或成批交互），重置回干净起点后用 `frago desktop play '<JSON步骤数组>'`（录制时可带 `--name <片名>`）一次性成批下发，消除多轮思考导致的停顿；查代码、定位 Bug 或修改代码时在虚拟终端（`win:term`）或浏览器工作台里拉起并操控 CLI Agent / 领域员工（如 `frago employee invoke/ask`、`frago agent`）去完成，并像人类一样根据屏幕报错帮 CLI Agent 排除临时故障（如切换可用内核、检查连接或继续对话推进）；"
    "③ 严禁亲自改代码或深度翻源码：绝对禁止在 `win:term` 中直接修改项目源码文件，禁止连续执行超过 2 次 `rg`/`grep`/`sed`/`cat` 替下游员工翻源码行号；"
    "④ 遵循「双层语音体系（日常伴随播音 `ambient` vs. 显式解说旁白 `narration`）」：日常非录制交互时只需输出第一人称文本回答，无需手动调用 `say --speak`（由系统旁路 `SpeechSummarizerDaemon` 以 `ambient` 通道自动播报）；当执行视频录制（`rec start` 或 `play --name <片名>`）时，系统自动静默旁路 `ambient` 播音，此时应当在 `frago desktop play` 剧本中通过 `say \"<解说词>\" --speak`（默认 `narration` 通道）主动发出面向成片观众的明确解说旁白，直接讲解业务操作内容本身，严禁出现「现在开始录制」「我已经把录制停下来了」等元状态话术。"
)

DEFAULT_DESKTOP_OPERATOR_EMPLOYEE_SPEC: dict[str, Any] = {
    "member_post_id": "desktop-operator",
    "title": "桌面主操作员",
    "agent_kernel": "coreagent",
    "role_type": ROLE_TYPE_EXECUTION,
    "description": (
        "虚拟桌面（frago desktop / agent_os）主操作员，像人类使用操作系统一样通过浏览器、CLI Agent 与桌面视觉工具高效完成任务；"
        "仅调用 agent_os 工具，严禁亲自直接修改项目源码；采用双层语音体系（日常交互由旁路 ambient 播报，录制视频时通过 say --speak 发出显式 narration 解说旁白）。"
    ),
    "work_scope": _DESKTOP_OPERATOR_WORK_SCOPE,
    # 仅配置创建员工时必须的字段，四类资源留空由岗位通过 sync-ledger 自行整理认领
    "knowledge_domains": [],
    "recipes": [],
    "data_slots": [],
    "schedule_ids": [],
    "reporting_profile": {
        "archetype": "operations_and_org",
        "audience": "owner",
        "custom_note": "汇报桌面实际所见与终态，遵循 ambient/narration 双层语音规范。",
    },
}


def ensure_builtin_desktop_operator_employee(
    base_dir: Path | None = None,
) -> EmployeePostRecord:
    """Create the built-in `desktop-operator` post if it is not on disk yet, and return it either way."""
    existing = get_post(DEFAULT_DESKTOP_OPERATOR_EMPLOYEE_SPEC["member_post_id"], base_dir=base_dir)
    if existing is not None:
        if load_ledger(existing.member_post_id, base_dir=base_dir) is None:
            EmployeeOntologyService(base_dir=base_dir)._sync_ledger_quietly(
                existing.member_post_id
            )
        return existing

    resolved_kernel = DEFAULT_DESKTOP_OPERATOR_EMPLOYEE_SPEC["agent_kernel"]
    try:
        from frago.agent_driver.driver import registered_drivers

        drivers = registered_drivers()
        for candidate in ("coreagent", "codex", "agy", "opencode"):
            drv = drivers.get(candidate)
            if (
                drv is not None
                and drv.locate is not None
                and drv.locate()
                and candidate in VALID_AGENT_KERNELS
            ):
                resolved_kernel = candidate
                break
    except Exception:
        pass

    service = EmployeeOntologyService(base_dir=base_dir)
    record, _ = service.hire(
        DEFAULT_DESKTOP_OPERATOR_EMPLOYEE_SPEC["member_post_id"],
        title=DEFAULT_DESKTOP_OPERATOR_EMPLOYEE_SPEC["title"],
        agent_kernel=resolved_kernel,
        role_type=DEFAULT_DESKTOP_OPERATOR_EMPLOYEE_SPEC["role_type"],
        description=DEFAULT_DESKTOP_OPERATOR_EMPLOYEE_SPEC["description"],
        reporting_profile=DEFAULT_DESKTOP_OPERATOR_EMPLOYEE_SPEC.get("reporting_profile"),
        work_scope=DEFAULT_DESKTOP_OPERATOR_EMPLOYEE_SPEC["work_scope"],
        knowledge_domains=DEFAULT_DESKTOP_OPERATOR_EMPLOYEE_SPEC["knowledge_domains"],
        recipes=DEFAULT_DESKTOP_OPERATOR_EMPLOYEE_SPEC["recipes"],
        data_slots=DEFAULT_DESKTOP_OPERATOR_EMPLOYEE_SPEC["data_slots"],
        schedule_ids=DEFAULT_DESKTOP_OPERATOR_EMPLOYEE_SPEC["schedule_ids"],
    )
    return record


EXECUTION_ROLE_DISPATCH_FORBIDDEN_CODE: str = "EXECUTION_ROLE_DISPATCH_FORBIDDEN"
CLONE_RECURSION_FORBIDDEN_CODE: str = "CLONE_RECURSION_FORBIDDEN"
WORKER_RECURSION_FORBIDDEN_CODE: str = "WORKER_RECURSION_FORBIDDEN"
MANAGEMENT_ROLE_CLONE_FORBIDDEN_CODE: str = "MANAGEMENT_ROLE_CLONE_FORBIDDEN"
CLONE_CALLER_NOT_EXECUTION_CODE: str = "CLONE_CALLER_NOT_EXECUTION"


def format_worker_recursion_forbidden_message(action: str = "dispatch") -> str:
    """硬闸 0（SubtaskWorkerRole 本体契约）：FRAGO_AGENT_ROLE=worker 禁止再派发或驱动下级会话。"""
    return (
        f"【已拒绝：子任务执行角色（SubtaskWorkerRole）禁止再派发下级会话】"
        f"当前会话带有 `FRAGO_AGENT_ROLE=worker`，本次动作（{action}）已被系统硬闸拦截。"
        f"按本体契约，后台 Worker 仅负责在当前会话内直接完成有界子任务并交回产物，"
        f"严禁再调用 `frago agent`、`frago agent start/send`、`frago employee invoke/ask/clone` 或 `frago session send` 派生或驱动其他会话。"
        f"若需只读查询状态，请改用 `frago session list`、`frago session show <id>`、`frago agent ls` 或 `frago agent peek <name>`。"
    )


def format_execution_role_dispatch_forbidden_message(member_post_id: str) -> str:
    """硬闸 3：执行职能岗位禁止派发裸 Worker，引导并发任务改用 `frago employee clone`。"""
    return (
        f"【已拒绝：当前岗位为「执行职能」，禁止派发 Worker】"
        f"当前岗位（{member_post_id}）的职能类型为「执行职能」，不允许调用 `frago agent` 启动后台 Worker 子会话。"
        f"单路任务请直接在当前会话亲自完成；并发处理本岗独立子任务请改用 `frago employee clone` 启动 1 层同岗分身；"
        f"跨岗专业协查或移交请使用 `frago employee ask` 或 `frago employee invoke`。"
    )


def format_clone_recursion_forbidden_message(
    employee_id: str | None = None,
    *,
    clone_depth: int = 1,
    action: str = "dispatch",
) -> str:
    """硬闸 1：depth=1 同岗分身禁止一切再派发（禁递归起分身、禁派裸 Worker、禁跨岗异步移交）。"""
    post_hint = f"（所属岗位：{employee_id}）" if employee_id else ""
    return (
        f"【已拒绝：1 层同岗分身禁止再派发（depth={max(1, int(clone_depth))} 封顶）】"
        f"你当前是 1 层同岗分身{post_hint}，本次动作（{action}）已被系统硬闸拦截。"
        f"同岗分身只负责专注完成本张任务卡并回传结果，严禁再起分身（`frago employee clone`）、"
        f"严禁派发裸 Worker（`frago agent`）、严禁发起跨岗异步移交（`frago employee invoke/ask`）。"
        f"若遇跨岗诉求或需进一步拆分，请直接写入回传报告，由父会话统筹调度。"
    )


def format_management_role_clone_forbidden_message(member_post_id: str) -> str:
    """硬闸 2：管理职能岗位禁止启动同岗分身（防止管理套娃）。"""
    return (
        f"【已拒绝：当前岗位为「管理职能」，禁止启动同岗分身】"
        f"管理职能岗位（{member_post_id}）禁止调用 `frago employee clone` 启动同岗分身（防止管理套娃）。"
        f"专业事务请使用 `frago employee invoke` 或 `frago employee ask` 移交对口同侪；"
        f"确认花名册中无对口岗位的通用杂活请使用 `frago agent`。"
    )


class ExecutionRoleDispatchForbiddenError(PermissionError):
    """执行职能岗位尝试派发后台 Worker 时抛出的技术性否决异常（硬闸 3）。"""

    def __init__(self, employee_id: str, *, title: str = "") -> None:
        self.employee_id = employee_id
        self.title = title or employee_id
        self.role_type = ROLE_TYPE_EXECUTION
        self.error_code = EXECUTION_ROLE_DISPATCH_FORBIDDEN_CODE
        self.message = format_execution_role_dispatch_forbidden_message(employee_id)
        super().__init__(self.message)

    def to_json_payload(self) -> dict[str, Any]:
        return {
            "status": "error",
            "error_code": self.error_code,
            "employee_id": self.employee_id,
            "role_type": self.role_type,
            "message": self.message,
        }


class WorkerRecursionForbiddenError(PermissionError):
    """SubtaskWorkerRole（FRAGO_AGENT_ROLE=worker）尝试再次派发或驱动下级会话时抛出的技术性否决异常（硬闸 0）。"""

    def __init__(self, *, action: str = "dispatch") -> None:
        self.agent_role = "worker"
        self.action = action
        self.error_code = WORKER_RECURSION_FORBIDDEN_CODE
        self.message = format_worker_recursion_forbidden_message(action=action)
        super().__init__(self.message)

    def to_json_payload(self) -> dict[str, Any]:
        return {
            "status": "error",
            "error_code": self.error_code,
            "agent_role": self.agent_role,
            "action": self.action,
            "message": self.message,
        }


class CloneRecursionForbiddenError(PermissionError):
    """1 层同岗分身尝试再次派发子会话时抛出的技术性否决异常（硬闸 1）。"""

    def __init__(
        self,
        employee_id: str | None = None,
        *,
        clone_depth: int = 1,
        action: str = "dispatch",
    ) -> None:
        self.employee_id = employee_id or ""
        self.clone_depth = max(1, int(clone_depth or 1))
        self.action = action
        self.error_code = CLONE_RECURSION_FORBIDDEN_CODE
        self.message = format_clone_recursion_forbidden_message(
            employee_id,
            clone_depth=self.clone_depth,
            action=action,
        )
        super().__init__(self.message)

    def to_json_payload(self) -> dict[str, Any]:
        return {
            "status": "error",
            "error_code": self.error_code,
            "employee_id": self.employee_id or None,
            "clone_depth": self.clone_depth,
            "action": self.action,
            "message": self.message,
        }


class ManagementRoleCloneForbiddenError(PermissionError):
    """管理职能岗位尝试启动同岗分身时抛出的技术性否决异常（硬闸 2）。"""

    def __init__(self, employee_id: str, *, title: str = "") -> None:
        self.employee_id = employee_id
        self.title = title or employee_id
        self.role_type = ROLE_TYPE_MANAGEMENT
        self.error_code = MANAGEMENT_ROLE_CLONE_FORBIDDEN_CODE
        self.message = format_management_role_clone_forbidden_message(employee_id)
        super().__init__(self.message)

    def to_json_payload(self) -> dict[str, Any]:
        return {
            "status": "error",
            "error_code": self.error_code,
            "employee_id": self.employee_id,
            "role_type": self.role_type,
            "message": self.message,
        }


class CloneCallerNotExecutionError(PermissionError):
    """非执行职能员工会话尝试启动同岗分身时抛出的技术性否决异常。"""

    def __init__(self, message: str, *, employee_id: str | None = None, role_type: str | None = None) -> None:
        self.employee_id = employee_id or ""
        self.role_type = role_type
        self.error_code = CLONE_CALLER_NOT_EXECUTION_CODE
        self.message = message
        super().__init__(self.message)

    def to_json_payload(self) -> dict[str, Any]:
        return {
            "status": "error",
            "error_code": self.error_code,
            "employee_id": self.employee_id or None,
            "role_type": self.role_type,
            "message": self.message,
        }


def resolve_employee_role_type(
    employee_id: str | None,
    *,
    base_dir: Path | None = None,
) -> str | None:
    """实时读盘返回员工岗位的 `role_type`（`management` | `execution` | `None`）。"""
    clean_emp = str(employee_id or "").strip()
    if not clean_emp:
        return None
    with contextlib.suppress(Exception):
        record = get_post(clean_emp, base_dir=base_dir)
        if record is not None and record.role_type in VALID_EMPLOYEE_ROLE_TYPES:
            return record.role_type
    return None


def employee_role_env_vars(
    employee_id: str | None,
    *,
    base_dir: Path | None = None,
) -> dict[str, str]:
    """构建应注入员工会话的环境变量（含 `FRAGO_EMPLOYEE_ID`、`FRAGO_AGENT_ROLE` 及已设时的 `FRAGO_EMPLOYEE_ROLE_TYPE`）。"""
    clean_emp = str(employee_id or "").strip()
    if not clean_emp:
        return {}
    env: dict[str, str] = {
        "FRAGO_EMPLOYEE_ID": clean_emp,
        "FRAGO_AGENT_ROLE": "employee",
    }
    role_type = resolve_employee_role_type(clean_emp, base_dir=base_dir)
    if role_type:
        env["FRAGO_EMPLOYEE_ROLE_TYPE"] = role_type
    return env


def resolve_caller_employee_id_for_guard(
    callback_session_id: str | None = None,
    *,
    base_dir: Path | None = None,
) -> str | None:
    """双轨解析当前调用方归属的员工岗位 ID（不单依赖 `FRAGO_EMPLOYEE_ID`）。

    路径 1：直接环境变量 `FRAGO_EMPLOYEE_ID`；
    路径 2：`resolve_caller_session_id(callback_session_id)` -> `is_employee_caller_session` /
            `resolve_session_employee_id` 四级证据链反查。
    """
    env_emp = os.environ.get("FRAGO_EMPLOYEE_ID", "").strip()
    if env_emp:
        return env_emp

    from frago.session.async_dispatch import (
        is_employee_caller_session,
        resolve_caller_session_id,
    )

    caller_sid = resolve_caller_session_id(callback_session_id)
    if (
        not caller_sid
        and os.environ.get("PYTEST_CURRENT_TEST")
        and (
            base_dir is not None
            or os.environ.get("FRAGO_EMPLOYEES_DIR", "").strip()
            or os.environ.get("FRAGO_TEST_ALLOW_ROLE_TYPE_GUARD") == "1"
        )
    ):
        from frago.session.self_id import ENV_KEYS

        for env_key in ENV_KEYS:
            candidate = os.environ.get(env_key, "").strip()
            if candidate:
                caller_sid = candidate
                break

    if not caller_sid:
        return None

    if base_dir is not None:
        return resolve_session_employee_id(caller_sid, base_dir=base_dir)

    is_emp, emp_id = is_employee_caller_session(caller_sid)
    return emp_id if is_emp and emp_id else None


def resolve_caller_clone_depth(
    callback_session_id: str | None = None,
) -> int:
    """双轨解析当前调用方所处的同岗分身深度（>= 1 即表明当前会话本身已是分身）。

    路径 1：环境变量 `FRAGO_CLONE_DEPTH` 或 `FRAGO_AGENT_ROLE == "employee_clone"`；
    路径 2：本体存储 `SessionOntologyStore` 与关系账 `session_origin.find_relation` 反查。
    """
    raw_depth = os.environ.get("FRAGO_CLONE_DEPTH", "").strip()
    if raw_depth:
        with contextlib.suppress(ValueError):
            parsed = int(raw_depth)
            if parsed >= 1:
                return parsed
    if os.environ.get("FRAGO_AGENT_ROLE", "").strip().lower() == "employee_clone":
        return 1

    from frago.session.async_dispatch import resolve_caller_session_id

    caller_sid = resolve_caller_session_id(callback_session_id)
    if not caller_sid:
        from frago.session.self_id import ENV_KEYS

        for env_key in ENV_KEYS:
            candidate = os.environ.get(env_key, "").strip()
            if candidate:
                caller_sid = candidate
                break
    if not caller_sid:
        return 0

    with contextlib.suppress(Exception):
        from frago.session.store import get_default_session_store

        rec = get_default_session_store().get(caller_sid)
        if rec is not None and (
            rec.relation_kind == "clone" or int(getattr(rec, "clone_depth", 0) or 0) >= 1
        ):
            return max(1, int(getattr(rec, "clone_depth", 0) or 1))

    with contextlib.suppress(Exception):
        from frago.session.session_origin import find_relation

        rel = find_relation(caller_sid)
        if rel is not None and (
            rel.get("kind") == "clone" or int(rel.get("clone_depth") or 0) >= 1
        ):
            return max(1, int(rel.get("clone_depth") or 1))

    return 0


def check_worker_recursion_guard(
    *,
    action: str = "dispatch",
) -> None:
    """硬闸 0：落实 `SubtaskWorkerRole` 本体契约，禁止 `FRAGO_AGENT_ROLE=worker` 再派生下级会话。

    判定真源严格保持为当前进程环境变量 `FRAGO_AGENT_ROLE == "worker"`，
    严禁仅凭 `FRAGO_SESSION_ID` 在存储中 `origin=="worker"` 反查，以免误伤后台 watcher
    在剥离父角色后调用 `_run_worker_turn_sync()` 启动目标 Worker。
    """
    if os.environ.get("FRAGO_AGENT_ROLE", "").strip().lower() == "worker":
        raise WorkerRecursionForbiddenError(action=action)


def check_clone_recursion_guard(
    callback_session_id: str | None = None,
    *,
    action: str = "dispatch",
    base_dir: Path | None = None,
) -> None:
    """硬闸 0 + 硬闸 1：拒绝 `SubtaskWorkerRole`（worker）及 1 层同岗分身（depth >= 1）的一切再派发。"""
    check_worker_recursion_guard(action=action)
    depth = resolve_caller_clone_depth(callback_session_id)
    if depth >= 1:
        emp_id = resolve_caller_employee_id_for_guard(
            callback_session_id,
            base_dir=base_dir,
        )
        raise CloneRecursionForbiddenError(
            emp_id,
            clone_depth=depth,
            action=action,
        )


def check_employee_clone_dispatch_guard(
    callback_session_id: str | None = None,
    *,
    base_dir: Path | None = None,
) -> EmployeePostRecord:
    """同岗分身启动守卫（硬闸 1 + 硬闸 2 + 仅限执行职能员工）：通过后返回调用方岗位记录。"""
    check_clone_recursion_guard(
        callback_session_id,
        action="frago employee clone",
        base_dir=base_dir,
    )
    emp_id = resolve_caller_employee_id_for_guard(
        callback_session_id,
        base_dir=base_dir,
    )
    if not emp_id:
        raise CloneCallerNotExecutionError(
            "【已拒绝：未识别到当前员工岗位】`frago employee clone` 仅限在「执行职能」员工会话内调用，"
            "系统将自动识别当前岗位并派生同岗分身。若需在通用终端运行后台任务，请使用 `frago agent`。"
        )
    record = get_post(emp_id, base_dir=base_dir)
    if record is None:
        raise CloneCallerNotExecutionError(
            f"【已拒绝：岗位 `{emp_id}` 不存在】无法为其派生同岗分身。",
            employee_id=emp_id,
        )
    if record.role_type == ROLE_TYPE_MANAGEMENT:
        raise ManagementRoleCloneForbiddenError(
            record.member_post_id,
            title=record.title,
        )
    if record.role_type != ROLE_TYPE_EXECUTION:
        raise CloneCallerNotExecutionError(
            f"【已拒绝：岗位 `{record.member_post_id}` 尚未配置为「执行职能」】"
            f"当前岗位职能类型为 `{record.role_type or 'unset'}`，仅 `role_type=execution` 岗位允许启动同岗分身。",
            employee_id=record.member_post_id,
            role_type=record.role_type,
        )
    return record


def check_execution_role_worker_dispatch_guard(
    callback_session_id: str | None = None,
    *,
    action: str = "frago agent",
    base_dir: Path | None = None,
) -> None:
    """技术性否决守卫：依次执行硬闸 0（Worker 禁递归）、硬闸 1（分身禁递归）与硬闸 3（执行职能禁止派发裸 Worker）。

    - 当前会话为 `FRAGO_AGENT_ROLE=worker` -> 立即抛出 `WorkerRecursionForbiddenError`；
    - 当前会话为同岗分身（depth >= 1）-> 立即抛出 `CloneRecursionForbiddenError`；
    - `role_type == "execution"` -> 立即抛出 `ExecutionRoleDispatchForbiddenError`；
    - `role_type == "management"`、`role_type is None`（缺字段过渡态）、非员工会话 -> 放行。
    """
    check_clone_recursion_guard(
        callback_session_id,
        action=action,
        base_dir=base_dir,
    )
    emp_id = resolve_caller_employee_id_for_guard(
        callback_session_id,
        base_dir=base_dir,
    )
    if not emp_id:
        return
    record = get_post(emp_id, base_dir=base_dir)
    if record is not None and record.role_type == ROLE_TYPE_EXECUTION:
        raise ExecutionRoleDispatchForbiddenError(
            record.member_post_id,
            title=record.title,
        )


# ============================================================================
# Employee 首屏 Harness/模型效能比速览注入（<= 550 tokens 硬预算）与分身路由守卫
# ============================================================================

EMPLOYEE_RANKING_CONTEXT_MAX_TOKENS = 550


def estimate_ranking_context_tokens(text: str) -> int:
    """Conservative token estimator (ceil(chars / 1.5), aligned with Tok/1.5 discipline)."""
    import math

    if not text:
        return 0
    return math.ceil(len(text) / 1.5)


def render_model_ranking_context_block(
    *,
    slim_context: bool = False,
    role_type: str | None = None,
    max_tokens: int = EMPLOYEE_RANKING_CONTEXT_MAX_TOKENS,
) -> str:
    """Render a compact, zero-secret, disk-only Harness & daily model ranking action header
    strictly bounded within ``max_tokens`` (default 550 tokens).

    Consumes Gate 4 authoritative ``build_routing_overview()`` so Employee runtime context,
    WebUI routing lamp, WS broadcast, and CLI stay 100% consistent.
    NEVER spawns subprocesses or makes network requests.
    """
    try:
        from frago.init.profile_manager import (
            OFFICIAL_ID,
            get_harness_main_binding,
            load_profiles,
        )
        from frago.init.profile_targets import active_harness_targets
        from frago.ranking import (
            build_routing_overview,
            filter_ranking_items,
            load_latest_snapshot,
        )
    except Exception:
        return ""

    try:
        snap = load_latest_snapshot()
    except Exception:
        snap = None

    try:
        overview = build_routing_overview(snap)
    except Exception:
        overview = {
            "main_harness": "coreagent",
            "routing_mode": "api_fallback",
            "routing_reason_code": "routing.neverProbed",
            "harness_quotas": [],
            "quota_signals": [],
            "recommendations": {},
        }

    mode = str(overview.get("routing_mode") or "api_fallback")
    main_h = str(overview.get("main_harness") or "coreagent")
    mode_zh = {
        "subscription_first": "订阅优先(充裕)",
        "hybrid_overflow": "额度紧张·混合分流",
        "api_fallback": "外部接口兜底",
    }.get(mode, mode)
    recs = overview.get("recommendations") or {}
    active_items = filter_ranking_items(snap, scene="efficiency") if snap else []
    by_key = {
        str(it.get("candidate_key") or ""): it
        for it in active_items
        if isinstance(it, Mapping)
    }

    if slim_context:
        if not snap:
            return (
                f"【用模路由】主底座 `{main_h}`｜策略:{mode_zh}｜暂无日榜（`frago model-ranking refresh`；细则 `frago book model-routing-guide`）。"
            )
        best = by_key.get(str(recs.get("concrete_execution") or recs.get("best_efficiency") or ""))
        best_desc = (
            f"{best.get('primary_harness')}+{best.get('profile_id')}/{best.get('model_id')}"
            if best
            else "待刷新"
        )
        text = (
            f"【用模路由】主底座 `{main_h}`｜策略:{mode_zh}｜首选 `{best_desc}`"
            "（`frago book model-routing-guide`）。"
        )
        max_chars = int(max_tokens * 1.5)
        return text if len(text) <= max_chars else text[: max_chars - 1].rstrip() + "…"

    try:
        store = load_profiles()
    except Exception:
        store = None
    by_profile_id = {p.id: p.name for p in store.profiles} if store is not None else {}
    quotas_by_h = {
        str(q.get("agent_type") or "").lower(): q
        for q in (overview.get("harness_quotas") or ())
        if isinstance(q, Mapping)
    }

    snap_label = (
        f"{snap.get('snapshot_date')} {str(snap.get('generated_at') or '')[11:16]}"
        if snap and snap.get("snapshot_date")
        else "未生成"
    ).strip()
    lines: list[str] = [
        f"【用模路由与当日模型效能比】（快照：{snap_label}，脱敏只读）"
    ]

    # Line 1: Main harness + routing mode lamp + active harness summary
    status_zh = {
        "subscribed": "订阅",
        "unsubscribed": "未订",
        "api_key_only": "API",
        "not_installed": "未装",
        "probe_timeout": "超时",
        "probe_unsupported": "内置",
        "probe_error": "异常",
    }
    h_parts: list[str] = []
    for h in active_harness_targets():
        q = quotas_by_h.get(h) or {}
        st_code = str(q.get("subscription_status") or ("probe_unsupported" if h == "coreagent" else "unsubscribed"))
        st_lbl = status_zh.get(st_code, st_code)
        bound_id = get_harness_main_binding(store, h) if store is not None else OFFICIAL_ID
        bound_lbl = "official" if bound_id == OFFICIAL_ID else (by_profile_id.get(bound_id) or bound_id)[:12]
        eff_pct = q.get("effective_remaining_pct")
        sig_cnt = int(q.get("active_signal_count") or 0)
        q_hint = ""
        if eff_pct is not None:
            q_hint = f"(余{eff_pct}%)"
        elif sig_cnt > 0:
            q_hint = "(冷却)"
        h_parts.append(f"`{h}`:{st_lbl}{q_hint}→{bound_lbl}")
    lines.append(f"1. 主底座:`{main_h}`｜策略:{mode_zh}｜" + "；".join(h_parts))

    # Line 2: Tiered actionable recommendations (deduplicated)
    if by_key:
        slot_specs: list[tuple[str, str]] = [
            ("strongest_reasoning", "攻坚"),
            ("concrete_execution", "具体活"),
        ]
        if mode in ("hybrid_overflow", "api_fallback"):
            slot_specs.append(("hybrid_overflow_api", "混用分流"))
        elif recs.get("fastest_lookup"):
            slot_specs.append(("fastest_lookup", "极速"))

        pick_bits: list[str] = []
        seen_picks: set[str] = set()
        for slot_key, slot_zh in slot_specs:
            ck = str(recs.get(slot_key) or "")
            it = by_key.get(ck)
            if not it or ck in seen_picks:
                continue
            seen_picks.add(ck)
            h_name = it.get("primary_harness") or "coreagent"
            p_id = it.get("profile_id") or OFFICIAL_ID
            m_id = it.get("model_id") or ""
            eff = it.get("efficiency_score")
            vis = "图" if it.get("supports_vision") else "文"
            pick_bits.append(f"[{slot_zh}]`{h_name}`+`{p_id}`/`{m_id}`(效{eff},{vis})")
        if pick_bits:
            lines.append("2. 推荐：" + "；".join(pick_bits))
        else:
            lines.append("2. 推荐：暂无可用候选（请运行 `frago model-ranking refresh`）。")
    else:
        lines.append("2. 推荐：暂无日榜快照（可跑 `frago model-ranking refresh`）。")

    # Line 3: Four rules + commander discipline
    lines.append(
        "3. 准则：默认守主底座，主理人点名最高优先，读图避纯文本；订阅充裕优先用满订阅，紧张时具体纯文本活分流低价外部API；派具体活前须写清「单目标/全坐标/死红线/明验收」。"
    )

    # Line 4: Role-specific command template + book pointer
    if role_type == ROLE_TYPE_EXECUTION:
        lines.append(
            "4. 派活：`frago employee clone --label <签> [--harness <h> --profile <official|id> --model <m> --vision] --prompt-file <单>`｜细则 `frago book model-routing-guide`｜查榜 `frago model-ranking recommend`"
        )
    else:
        lines.append(
            "4. 派活：`frago employee invoke/ask` 或 `frago agent [--harness <h> --profile <official|id> --model <m> --vision]`｜细则 `frago book model-routing-guide`｜查榜 `frago model-ranking recommend`"
        )

    # Hard token budget clamp (<= max_tokens under conservative Tok/1.5)
    max_chars = int(max_tokens * 1.5)
    rendered = "\n".join(lines)
    if len(rendered) > max_chars:
        rendered = rendered[: max_chars - 1].rstrip() + "…"
    return rendered


class CloneRoutingError(ValueError):
    """Raised when `frago employee clone` routing violates subscription, channel, or vision guards."""

    def __init__(self, message: str, *, error_code: str = "CLONE_ROUTING_INVALID") -> None:
        super().__init__(message)
        self.message = message
        self.error_code = error_code

    def to_json_payload(self) -> dict[str, Any]:
        return {
            "status": "error",
            "error_code": self.error_code,
            "message": self.message,
        }


_DISPATCH_CLONE_ROUTING_CONTRACT = None


def _get_dispatch_clone_routing_contract():
    global _DISPATCH_CLONE_ROUTING_CONTRACT
    if _DISPATCH_CLONE_ROUTING_CONTRACT is None:
        from frago.ontology.runtime import (
            build_dispatch_employee_clone_with_routing_contract,
        )

        _DISPATCH_CLONE_ROUTING_CONTRACT = (
            build_dispatch_employee_clone_with_routing_contract()
        )
    return _DISPATCH_CLONE_ROUTING_CONTRACT


def _validate_clone_routing_via_contract(
    *,
    caller_session_id: str,
    employee_id: str,
    caller_role_type: str,
    caller_clone_depth: int,
    target_harness: str,
    target_profile_id: str | None,
    target_model: str | None,
    harness_subscription_state: str | None,
    profile_channel_compatible: bool,
) -> dict[str, Any]:
    from frago.ontology.contracts import ontological_action

    @ontological_action(_get_dispatch_clone_routing_contract())
    def _exec(
        *,
        caller_session_id: str,  # noqa: ARG001
        employee_id: str,  # noqa: ARG001
        caller_role_type: str,  # noqa: ARG001
        caller_clone_depth: int,  # noqa: ARG001
        target_harness: str,
        target_profile_id: str | None,
        target_model: str | None,
        harness_subscription_state: str | None,  # noqa: ARG001
        profile_channel_compatible: bool,  # noqa: ARG001
    ) -> dict[str, Any]:
        return {
            "routing_validated": True,
            "target_harness": target_harness,
            "target_profile_id": target_profile_id,
            "target_model": target_model,
        }

    return _exec(
        caller_session_id=caller_session_id,
        employee_id=employee_id,
        caller_role_type=caller_role_type,
        caller_clone_depth=caller_clone_depth,
        target_harness=target_harness,
        target_profile_id=target_profile_id,
        target_model=target_model,
        harness_subscription_state=harness_subscription_state,
        profile_channel_compatible=profile_channel_compatible,
    )


def resolve_and_validate_session_routing(
    *,
    target_harness: str,
    requested_profile: str | None = None,
    explicit_model: str | None = None,
    requires_vision: bool = False,
    default_role: str | None = None,
    store: Any | None = None,
    ranking_snapshot: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """公共会话级路由解析与防呆校验（供 `clone` / `invoke` / `ask` / `agent` / `agent start` 共用）。

    Rules enforced:
    0. Disabled harness (e.g. ``claude``) -> Fail-Fast rejected.
    1. ``coreagent`` + ``--profile official`` -> rejected (no official subscription).
    2. ``--profile official`` on any harness whose verified subscription state != ``subscribed`` -> rejected.
    3. ``--profile <id|name>`` matches by ID or case-insensitive name; rejects missing, retired ``workbuddy``, or incompatible protocol channel.
    4. When ``requires_vision=True`` and resolved model has ``supports_vision == False`` -> rejected with vision-capable alternatives.
    5. When ``requested_profile`` is None -> defaults to ``default_role`` binding (``WORKER_ROLE`` for clone/worker, ``MAIN_ROLE`` for invoke/ask).
    6. ``explicit_model`` ALWAYS takes highest priority (respects explicit human/caller model choice).
    """
    from frago.init.profile_manager import (
        KIND_WORKBUDDY,
        MAIN_ROLE,
        OFFICIAL_ID,
        WORKER_ROLE,
        get_harness_main_binding,
        load_profiles,
        resolve_harness_effective_model,
        resolve_worker_profile,
    )
    from frago.init.profile_targets import DISPLAY_NAMES, can_apply_to, missing_channel_reason
    from frago.ontology.runtime import is_kernel_disabled, normalize_kernel_id
    from frago.ranking import (
        get_harness_subscription_status_map,
        load_latest_snapshot,
        recommend_for_tier,
        resolve_model_benchmark,
    )

    norm_harness = normalize_kernel_id(target_harness)
    if is_kernel_disabled(norm_harness):
        display = DISPLAY_NAMES.get(norm_harness, target_harness)
        raise CloneRoutingError(
            f"【已拒绝：{display} 当前已临时禁用】请选择其他活跃底座（如 agy / codex / opencode / coreagent）。",
            error_code="HARNESS_DISABLED",
        )

    eff_role = default_role or WORKER_ROLE
    prof_store = store if store is not None else load_profiles()
    snap = ranking_snapshot if ranking_snapshot is not None else load_latest_snapshot()
    sub_map = get_harness_subscription_status_map(snap)
    sub_rec = sub_map.get(norm_harness) or {}
    sub_state = str(sub_rec.get("subscription_status") or "").strip().lower() or None

    resolved_profile_id: str | None = None
    resolved_profile_obj = None
    channel_compatible = True

    raw_prof = (requested_profile or "").strip()
    if raw_prof:
        if raw_prof.lower() == OFFICIAL_ID:
            if norm_harness == "coreagent":
                raise CloneRoutingError(
                    "【已拒绝：coreagent 无官方订阅】CoreAgent 为内置内核，不支持 `--profile official`，请指定具体的 API Profile。",
                    error_code="COREAGENT_OFFICIAL_FORBIDDEN",
                )
            if sub_state != "subscribed":
                actual = sub_state or "未探测"
                raise CloneRoutingError(
                    f"【已拒绝：`{norm_harness}` 未查得官方订阅（当前状态：{actual}）】"
                    f"严禁在未确认官方订阅时走 `--profile official`；请先完成 CLI 登录并运行 `frago model-ranking refresh`，或改用 `--profile <API Profile>`。",
                    error_code="HARNESS_UNSUBSCRIBED",
                )
            resolved_profile_id = OFFICIAL_ID
        else:
            # Match by profile id or case-insensitive name
            for p in prof_store.profiles:
                if p.id == raw_prof or p.name.strip().lower() == raw_prof.lower():
                    resolved_profile_obj = p
                    break
            if resolved_profile_obj is None:
                raise CloneRoutingError(
                    f"【已拒绝：找不到 Profile `{raw_prof}`】请检查 ID 或名称（运行 `frago profile list` 查看可用连接）。",
                    error_code="PROFILE_NOT_FOUND",
                )
            if resolved_profile_obj.kind == KIND_WORKBUDDY:
                raise CloneRoutingError(
                    f"【已拒绝：Profile `{resolved_profile_obj.name}` 属于已退役的 workbuddy 连接】请换用其他可用 API Profile。",
                    error_code="PROFILE_RETIRED",
                )
            if not can_apply_to(resolved_profile_obj, norm_harness):
                reason = missing_channel_reason(resolved_profile_obj, norm_harness) or (
                    f"Profile '{resolved_profile_obj.name}' 与 {norm_harness} 协议不兼容"
                )
                raise CloneRoutingError(
                    f"【已拒绝：协议通道不兼容】{reason}",
                    error_code="PROFILE_CHANNEL_INCOMPATIBLE",
                )
            resolved_profile_id = resolved_profile_obj.id
    else:
        if eff_role == WORKER_ROLE:
            worker_conn = resolve_worker_profile(norm_harness)
            if (
                worker_conn is not None
                and worker_conn.kind != OFFICIAL_ID
                and worker_conn.id != OFFICIAL_ID
            ):
                resolved_profile_obj = worker_conn
                resolved_profile_id = worker_conn.id
                channel_compatible = can_apply_to(worker_conn, norm_harness)
        elif eff_role == MAIN_ROLE:
            main_bid = get_harness_main_binding(prof_store, norm_harness)
            if main_bid and main_bid != OFFICIAL_ID:
                for p in prof_store.profiles:
                    if p.id == main_bid:
                        resolved_profile_obj = p
                        break

    # Resolve effective model: explicit_model ALWAYS wins (human/caller sovereignty)
    clean_explicit_model = (explicit_model or "").strip() or None
    if clean_explicit_model is not None:
        resolved_model = clean_explicit_model
    elif resolved_profile_obj is not None:
        resolved_model = (resolved_profile_obj.default_model or "").strip() or None
    else:
        resolved_model = resolve_harness_effective_model(
            norm_harness, role=eff_role, explicit_model=None
        )

    # Vision capability guard: refuse pure-text models for explicit vision tasks
    if requires_vision and resolved_model:
        bm = resolve_model_benchmark(
            resolved_model,
            source_kind=(
                "official_subscription"
                if resolved_profile_id == OFFICIAL_ID
                else "profile_api"
            ),
        )
        if not bm.get("supports_vision"):
            vision_picks = recommend_for_tier(snap, tier="T2", vision_only=True, top=2)
            alt_hint = ""
            if vision_picks:
                alts = ", ".join(
                    f"{p.get('primary_harness')}+{p.get('profile_id')}/{p.get('model_id')}"
                    for p in vision_picks
                )
                alt_hint = f" 可改派支持读图的模型：{alts}。"
            raise CloneRoutingError(
                f"【已拒绝：纯文本模型防呆拦截】目标模型 `{resolved_model}` 不支持读图（supports_vision=false），"
                f"禁止派发含读图要求的任务。{alt_hint}",
                error_code="VISION_UNSUPPORTED",
            )

    return {
        "harness": norm_harness,
        "profile_id": resolved_profile_id,
        "profile_obj": resolved_profile_obj,
        "model": resolved_model,
        "subscription_state": sub_state,
        "channel_compatible": channel_compatible,
    }


def resolve_and_validate_clone_routing(
    *,
    caller_session_id: str,
    employee_id: str,
    caller_role_type: str,
    caller_clone_depth: int,
    target_harness: str,
    requested_profile: str | None = None,
    explicit_model: str | None = None,
    requires_vision: bool = False,
    store: Any | None = None,
    ranking_snapshot: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Resolve and Fail-Fast validate session-scoped routing for `frago employee clone`."""
    from frago.init.profile_manager import WORKER_ROLE
    from frago.ontology.contracts import ActionContractError

    plan = resolve_and_validate_session_routing(
        target_harness=target_harness,
        requested_profile=requested_profile,
        explicit_model=explicit_model,
        requires_vision=requires_vision,
        default_role=WORKER_ROLE,
        store=store,
        ranking_snapshot=ranking_snapshot,
    )

    try:
        _validate_clone_routing_via_contract(
            caller_session_id=caller_session_id or "sync:local",
            employee_id=employee_id,
            caller_role_type=caller_role_type,
            caller_clone_depth=caller_clone_depth,
            target_harness=plan["harness"],
            target_profile_id=plan["profile_id"],
            target_model=plan["model"],
            harness_subscription_state=plan["subscription_state"],
            profile_channel_compatible=plan["channel_compatible"],
        )
    except ActionContractError as exc:
        raise CloneRoutingError(str(exc), error_code="ONTOLOGY_CONTRACT_VIOLATION") from exc

    return {
        "harness": plan["harness"],
        "profile_id": plan["profile_id"],
        "profile_obj": plan["profile_obj"],
        "model": plan["model"],
        "subscription_state": plan["subscription_state"],
    }


def prune_terminal_sessions_from_posts(
    session_ids: str | Sequence[str],
    *,
    employee_id: str | None = None,
    base_dir: Path | None = None,
    preserve_ontology_attribution: bool = True,
) -> int:
    """将已进入终态（completed / error / cancelled）的会话从员工岗位 `active_session_ids` 即时摘除。

    严格遵守唯一真源契约与领域层单向零侵入隔离（严禁反向依赖 `frago.server`）：
    1. 摘除前先确保 `SessionOntologyStore` 已保留 `employee_id` 历史归属，绝不因清理活跃句柄导致历史会话脱钩；
    2. 给定 `employee_id` 时优先 O(1) 命中单岗位，未命中或未给定时再轻扫全部岗位文件；
    3. 落盘后 `active_session_ids` 签名自动变化，服务端 SWR 缓存无需反向导入即自然失效。
    """
    if isinstance(session_ids, str):
        to_remove = {session_ids.strip()} if session_ids.strip() else set()
    else:
        to_remove = {str(s).strip() for s in session_ids if str(s).strip()}
    if not to_remove:
        return 0

    candidates: list[EmployeePostRecord] = []
    clean_emp = str(employee_id or "").strip() or None
    if clean_emp:
        with contextlib.suppress(ValueError):
            rec = get_post(validate_post_id(clean_emp), base_dir=base_dir)
            if rec is not None and any(s in to_remove for s in rec.active_session_ids):
                candidates.append(rec)
    if not candidates:
        candidates = [
            post
            for post in list_posts(base_dir=base_dir)
            if any(s in to_remove for s in post.active_session_ids)
        ]
    if not candidates:
        return 0

    onto_svc = None
    if preserve_ontology_attribution:
        with contextlib.suppress(Exception):
            from frago.session.service import can_write_ontology_store, get_default_session_service

            svc = get_default_session_service()
            if can_write_ontology_store(svc):
                onto_svc = svc

    pruned_total = 0
    for post in candidates:
        matched = [s for s in post.active_session_ids if s in to_remove]
        if not matched:
            continue
        if onto_svc is not None:
            for sid in matched:
                with contextlib.suppress(Exception):
                    onto_rec = onto_svc.get_session(sid)
                    if onto_rec is not None and not onto_rec.employee_id:
                        onto_rec.employee_id = post.member_post_id
                        onto_svc.store.save(onto_rec)
        kept = [s for s in post.active_session_ids if s and s not in to_remove]
        if kept != post.active_session_ids:
            pruned_total += len(post.active_session_ids) - len(kept)
            post.active_session_ids = kept
            save_post(post, base_dir=base_dir)

    return pruned_total


def _on_terminal_sessions_prune_posts(pairs: list[tuple[str, str | None]]) -> None:
    """Subscriber registered on `SessionOntologyStore` to prune terminal handles without reverse imports."""
    if not pairs:
        return
    by_emp: dict[str | None, list[str]] = {}
    for sid, emp_id in pairs:
        clean_sid = str(sid or "").strip()
        if not clean_sid:
            continue
        clean_emp = str(emp_id or "").strip() or None
        by_emp.setdefault(clean_emp, []).append(clean_sid)
    for emp_id, sids in by_emp.items():
        with contextlib.suppress(Exception):
            prune_terminal_sessions_from_posts(
                sids,
                employee_id=emp_id,
                preserve_ontology_attribution=emp_id is None,
            )


with contextlib.suppress(Exception):
    from frago.session.store import register_terminal_session_hook

    register_terminal_session_hook(_on_terminal_sessions_prune_posts)


