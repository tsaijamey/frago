"""frago employee — CLI system-call entrypoint for the Employee ontology.

  frago employee list/show/hire/bind/discover/invoke/govern/context/data/sync-ledger/ledger/rm/schema

Thin CLI wrapper over ``frago.employee`` (`store.py` + `ledger.py` + `service.py`), bound to
`CliCommandActionContract` (`frago.employee.invoke`, `frago.employee.govern`,
`frago.employee.discover`) and guarded by `invoke_domain_employee` and
`govern_employee_domain_assets` kinetic contracts.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import sys
from typing import Any

import click

from frago.employee import (
    EMPLOYEE_POST_SCHEMA,
    ROLE_TYPE_EXECUTION,
    ROLE_TYPE_MANAGEMENT,
    VALID_AGENT_KERNELS,
    VALID_EMPLOYEE_ROLE_TYPES,
    EmployeeOntologyService,
    delete_post,
    get_post,
    ledger_summary,
    list_posts,
    load_ledger,
    resolve_session_employee_id,
)
from frago.ontology import ContractViolationError
from frago.ontology.runtime import (
    REPORTING_AUDIENCE_STATES,
    derive_reporting_audience_state,
    normalize_reporting_profile,
)

from .agent_friendly import AgentFriendlyCommand, AgentFriendlyGroup

_KERNEL_CHOICE = click.Choice(list(VALID_AGENT_KERNELS))
_ROLE_TYPE_CHOICE = click.Choice(list(VALID_EMPLOYEE_ROLE_TYPES), case_sensitive=False)
_AUDIENCE_CHOICE = click.Choice(list(REPORTING_AUDIENCE_STATES), case_sensitive=False)


def _parse_reporting_profile_option(raw: str | None) -> dict[str, Any] | None:
    if raw is None:
        return None
    text = raw.strip()
    if not text:
        raise click.ClickException("--reporting-profile must be a valid JSON object.")
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise click.ClickException(f"Invalid --reporting-profile JSON: {exc}") from None
    if not isinstance(parsed, dict):
        raise click.ClickException("--reporting-profile must be a JSON object.")
    try:
        return normalize_reporting_profile(parsed)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from None
_ASSET_KIND_CHOICE = click.Choice(
    ["knowledge_domain", "recipe", "data_slot", "schedule"]
)
_GOVERN_OP_CHOICE = click.Choice(
    [
        "refresh_data",
        "curate_knowledge",
        "update_recipe",
        "self_alarm",
        "irreversible_delete",
    ]
)


def _print_posts_list(*, as_json: bool = False) -> None:
    posts = list_posts()
    if as_json:
        click.echo(
            json.dumps([p.to_dict() for p in posts], ensure_ascii=False, indent=2)
        )
        return
    if not posts:
        click.echo("No employee posts registered (~/.frago/employees/).")
        return
    for post in posts:
        domains = ", ".join(post.knowledge_domains) or "-"
        recipes = ", ".join(post.recipes) or "-"
        click.echo(
            f"{post.member_post_id}  [{post.agent_kernel}]  {post.title}  "
            f"(domains: {domains}; recipes: {recipes})"
        )


@click.group(name="employee", cls=AgentFriendlyGroup, invoke_without_command=True)
@click.option("--json", "as_json", is_flag=True, help="Output as JSON")
@click.pass_context
def employee_group(ctx: click.Context, as_json: bool) -> None:
    """Manage domain employee posts (+R) and role bindings (~R) under ~/.frago/employees/."""
    if ctx.invoked_subcommand is not None:
        return
    _print_posts_list(as_json=as_json)


@employee_group.command(name="list", cls=AgentFriendlyCommand)
@click.option("--json", "as_json", is_flag=True, help="Output as JSON")
def employee_list(as_json: bool) -> None:
    """List all registered domain employee posts."""
    _print_posts_list(as_json=as_json)


@employee_group.command(name="schema", cls=AgentFriendlyCommand)
def employee_schema() -> None:
    """Print the self-describing schema for EmployeePostResource (+R) and DomainEmployeeRole (~R)."""
    click.echo(json.dumps(EMPLOYEE_POST_SCHEMA, ensure_ascii=False, indent=2))


@employee_group.command(name="show", cls=AgentFriendlyCommand)
@click.argument("member_post_id")
@click.option("--json", "as_json", is_flag=True, help="Output as JSON")
def employee_show(member_post_id: str, as_json: bool) -> None:
    """Show full details and ontology graph bindings of an employee post."""
    try:
        record = get_post(member_post_id)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from None
    if record is None:
        raise click.ClickException(f"Employee post '{member_post_id}' not found.")
    if as_json:
        click.echo(json.dumps(record.to_dict(), ensure_ascii=False, indent=2))
        return
    click.echo(f"Post (+R):   post:{record.member_post_id} ({record.title})")
    click.echo(
        f"Role (~R):   DomainEmployeeRole:kernel:{record.agent_kernel}@post:{record.member_post_id}"
    )
    if record.description:
        click.echo(f"Description: {record.description}")
    if record.reporting_profile:
        rp_arch = record.reporting_profile.get("archetype", "-")
        rp_aud = record.reporting_profile.get("audience") or "owner"
        click.echo(f"Reporting:   {rp_arch} (audience={rp_aud})")
    if record.work_scope:
        click.echo(f"WorkScope:   {record.work_scope}")
    if record.cwd:
        click.echo(f"Cwd:         {record.cwd}")
    click.echo(f"Domains:     {', '.join(record.knowledge_domains) or '-'}")
    click.echo(f"Recipes:     {', '.join(record.recipes) or '-'}")
    click.echo(f"DataSlots:   {', '.join(record.data_slots) or '-'}")
    click.echo(f"Skills:      {', '.join(record.skills) or '-'}")
    click.echo(f"Commands:    {', '.join(record.allowed_commands) or '-'}")
    click.echo(f"Schedules:   {', '.join(record.schedule_ids) or '-'}")
    click.echo(f"Sessions:    {', '.join(record.active_session_ids) or '-'}")


@employee_group.command(name="hire", cls=AgentFriendlyCommand)
@click.argument("member_post_id")
@click.option("--title", required=True, help="Display title of the employee post")
@click.option(
    "--kernel",
    "agent_kernel",
    type=_KERNEL_CHOICE,
    default="claude",
    show_default=True,
    help="AgentKernel playing DomainEmployeeRole on this post",
)
@click.option(
    "--kernel-mode",
    "kernel_mode",
    type=click.Choice(["follow_main", "pinned"]),
    default="follow_main",
    show_default=True,
    help="follow_main = ride the default main Agent from settings; "
         "pinned = keep --kernel fixed regardless of that default",
)
@click.option(
    "--role-type",
    "role_type",
    type=_ROLE_TYPE_CHOICE,
    default=None,
    help="Rigid functional role type: management or execution (leave unset for legacy/migration)",
)
@click.option("--description", default="", help="Post charter and responsibilities")
@click.option(
    "--scope",
    "work_scope",
    default=None,
    help="Generalized working scope & methodology (how to handle unenumerated tasks too)",
)
@click.option(
    "--cwd",
    default=None,
    help="Default working directory when a new conversation is started for this post",
)
@click.option(
    "--domain",
    "knowledge_domains",
    multiple=True,
    help="KnowledgeDomain governed by this post (repeatable)",
)
@click.option(
    "--recipe",
    "recipes",
    multiple=True,
    help="RecipeModule governed by this post (repeatable)",
)
@click.option(
    "--slot",
    "data_slots",
    multiple=True,
    help="DataSlot path governed by this post (repeatable)",
)
@click.option(
    "--schedule",
    "schedule_ids",
    multiple=True,
    help="ScheduleRuleSpec ID governing this role (repeatable)",
)
@click.option(
    "--command",
    "allowed_commands",
    multiple=True,
    help="CliCommandActionContract command_path granted to this post (repeatable)",
)
@click.option(
    "--skill",
    "skills",
    multiple=True,
    help="Default Skill name automatically mounted when starting a session (repeatable)",
)
@click.option(
    "--reporting-profile",
    "reporting_profile_json",
    default=None,
    help="Optional JSON object referencing a ReportingArchetypePolicy archetype with lightweight overrides",
)
@click.option(
    "--clear-reporting-profile",
    "clear_reporting_profile",
    is_flag=True,
    help="Explicitly clear reporting_profile back to None",
)
@click.option(
    "--no-schedule",
    "skip_schedule",
    is_flag=True,
    help="Skip auto-registering the daily ledger sync schedule",
)
@click.option("--json", "as_json", is_flag=True, help="Output as JSON")
def employee_hire(
    member_post_id: str,
    title: str,
    agent_kernel: str,
    kernel_mode: str,
    role_type: str | None,
    description: str,
    work_scope: str | None,
    cwd: str | None,
    knowledge_domains: tuple[str, ...],
    recipes: tuple[str, ...],
    data_slots: tuple[str, ...],
    schedule_ids: tuple[str, ...],
    allowed_commands: tuple[str, ...],
    skills: tuple[str, ...],
    reporting_profile_json: str | None,
    clear_reporting_profile: bool,
    skip_schedule: bool,
    as_json: bool,
) -> None:
    """Create or update an employee post (+R) and bind its AgentKernel role (~R)."""
    svc = EmployeeOntologyService()
    parsed_reporting_profile = _parse_reporting_profile_option(reporting_profile_json)
    try:
        record, proj = svc.hire(
            member_post_id,
            title=title,
            agent_kernel=agent_kernel,
            kernel_mode=kernel_mode,
            role_type=role_type.lower() if role_type else None,
            description=description,
            work_scope=work_scope,
            cwd=cwd,
            knowledge_domains=knowledge_domains,
            recipes=recipes,
            data_slots=data_slots,
            schedule_ids=schedule_ids,
            allowed_commands=allowed_commands if allowed_commands else None,
            skills=skills if skills else None,
            reporting_profile=parsed_reporting_profile,
            clear_reporting_profile=clear_reporting_profile,
        )
    except (ValueError, ContractViolationError) as exc:
        raise click.ClickException(str(exc)) from None

    if not skip_schedule and (
        not os.environ.get("PYTEST_CURRENT_TEST")
        or os.environ.get("FRAGO_EMPLOYEE_AUTO_SCHEDULE") == "1"
    ):
        try:
            add_schedule, list_schedules = _scheduler_hooks()
            svc.ensure_ledger_schedule(
                record.member_post_id,
                add_schedule=add_schedule,
                list_schedules=list_schedules,
            )
            record = get_post(record.member_post_id) or record
        except Exception:  # noqa: BLE001 - 排程接不上不阻断建岗
            pass

    if as_json:
        payload = record.to_dict()
        payload["post_ontological_id"] = proj.post.ontological_id()
        payload["role_ontological_id"] = proj.employee_role.ontological_id()
        click.echo(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    click.echo(
        f"Hired {proj.post.ontological_id()} -> {proj.employee_role.ontological_id()}"
    )


@employee_group.command(name="bind", cls=AgentFriendlyCommand)
@click.argument("member_post_id")
@click.option(
    "--kernel",
    "agent_kernel",
    type=_KERNEL_CHOICE,
    default=None,
    help="Switch the AgentKernel (~R) playing DomainEmployeeRole on this post",
)
@click.option(
    "--role-type",
    "role_type",
    type=_ROLE_TYPE_CHOICE,
    default=None,
    help="Update the rigid functional role type (+R): management or execution",
)
@click.option(
    "--scope",
    "work_scope",
    default=None,
    help="Replace the generalized working scope & methodology",
)
@click.option(
    "--cwd",
    default=None,
    help="Replace the default working directory for new conversations",
)
@click.option(
    "--domain",
    "knowledge_domains",
    multiple=True,
    help="Additional KnowledgeDomain to bind (repeatable)",
)
@click.option(
    "--recipe",
    "recipes",
    multiple=True,
    help="Additional RecipeModule to bind (repeatable)",
)
@click.option(
    "--slot",
    "data_slots",
    multiple=True,
    help="Additional DataSlot path to bind (repeatable)",
)
@click.option(
    "--schedule",
    "schedule_ids",
    multiple=True,
    help="Additional ScheduleRuleSpec ID to bind (repeatable)",
)
@click.option(
    "--command",
    "allowed_commands",
    multiple=True,
    help="Additional CliCommandActionContract command_path to bind (repeatable)",
)
@click.option(
    "--skill",
    "skills",
    multiple=True,
    help="Additional default Skill name to bind (repeatable)",
)
@click.option(
    "--reporting-profile",
    "reporting_profile_json",
    default=None,
    help="Optional JSON object referencing a ReportingArchetypePolicy archetype with lightweight overrides",
)
@click.option(
    "--clear-reporting-profile",
    "clear_reporting_profile",
    is_flag=True,
    help="Explicitly clear reporting_profile back to None",
)
@click.option("--json", "as_json", is_flag=True, help="Output as JSON")
def employee_bind(
    member_post_id: str,
    agent_kernel: str | None,
    role_type: str | None,
    work_scope: str | None,
    cwd: str | None,
    knowledge_domains: tuple[str, ...],
    recipes: tuple[str, ...],
    data_slots: tuple[str, ...],
    schedule_ids: tuple[str, ...],
    allowed_commands: tuple[str, ...],
    skills: tuple[str, ...],
    reporting_profile_json: str | None,
    clear_reporting_profile: bool,
    as_json: bool,
) -> None:
    """Bind territory assets or reassign the AgentKernel (~R) without changing post identity (+R)."""
    svc = EmployeeOntologyService()
    normalized_role_type = role_type.lower() if role_type else None
    parsed_reporting_profile = _parse_reporting_profile_option(reporting_profile_json)
    try:
        record, proj = svc.bind_territory(
            member_post_id,
            agent_kernel=agent_kernel,
            role_type=normalized_role_type,
            work_scope=work_scope,
            cwd=cwd,
            knowledge_domains=knowledge_domains,
            recipes=recipes,
            data_slots=data_slots,
            schedule_ids=schedule_ids,
            allowed_commands=allowed_commands,
            skills=skills,
            reporting_profile=parsed_reporting_profile,
            clear_reporting_profile=clear_reporting_profile,
        )
    except (KeyError, ValueError, ContractViolationError) as exc:
        raise click.ClickException(str(exc)) from None

    if as_json:
        payload = record.to_dict()
        payload["post_ontological_id"] = proj.post.ontological_id()
        payload["role_ontological_id"] = proj.employee_role.ontological_id()
        click.echo(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    click.echo(
        f"Updated {proj.post.ontological_id()} -> {proj.employee_role.ontological_id()}"
    )
    if normalized_role_type == ROLE_TYPE_EXECUTION:
        click.echo(
            f"已生效职能准则：岗位「{record.title}（{record.member_post_id}）」已持久化为「执行职能（execution）」——"
            "本会话余下轮次及后续新会话均直接在当前会话亲自完成本岗位查询、分析、修改与验证任务，"
            "禁止派发 Worker（`frago agent` 已即刻生效技术拦截），非本岗问题仍可正常使用 `frago employee ask/invoke` 协查。"
        )
    elif normalized_role_type == ROLE_TYPE_MANAGEMENT:
        click.echo(
            f"已生效职能准则：岗位「{record.title}（{record.member_post_id}）」已持久化为「管理职能（management）」——"
            "遵守三条红线：原样透传不改写专业细节、尊重专业分工不绕开同侪、只验货打回不下手改成品。"
        )


@employee_group.command(name="discover", cls=AgentFriendlyCommand)
@click.option("--domain", default=None, help="Filter by governed KnowledgeDomain")
@click.option("--recipe", default=None, help="Filter by governed RecipeModule")
@click.option("--slot", "data_slot", default=None, help="Filter by governed DataSlot")
@click.option(
    "--schedule", "schedule_id", default=None, help="Filter by ScheduleRuleSpec ID"
)
@click.option("--json", "as_json", is_flag=True, help="Output as JSON")
def employee_discover(
    domain: str | None,
    recipe: str | None,
    data_slot: str | None,
    schedule_id: str | None,
    as_json: bool,
) -> None:
    """Query the ontology graph via SPARQL to find which employee governs an asset."""
    svc = EmployeeOntologyService()
    matched = svc.discover(
        domain=domain,
        recipe=recipe,
        data_slot=data_slot,
        schedule_id=schedule_id,
    )
    if as_json:
        click.echo(
            json.dumps([m.to_dict() for m in matched], ensure_ascii=False, indent=2)
        )
        return
    if not matched:
        click.echo("No matching employee posts found.")
        return
    for post in matched:
        click.echo(f"{post.member_post_id}  [{post.agent_kernel}]  {post.title}")


SPAWN_INCOMPLETE_NOTICE = (
    "【未完成信号】子会话刚刚启动并在后台运行中，当前尚未产出最终结果，严禁将此启动回执当作任务已完成"
)


def _launch_employee_session(
    record: Any,
    query_or_task: str,
    *,
    profile_id: str | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    """为 CLI `frago employee invoke` 拉起真实会话，完整挂载员工语境、默认技能与三角色舞台编排。"""
    import time
    import uuid
    from pathlib import Path

    from frago.server.services import workbench_new_session
    from frago.skills.skill_prompt import embed_skills, load_skills

    svc = EmployeeOntologyService()
    session_cwd = record.cwd.strip() if getattr(record, "cwd", "") else ""
    if not session_cwd:
        fallback = Path.home() / ".frago"
        fallback.mkdir(parents=True, exist_ok=True)
        session_cwd = str(fallback)
    session_cwd = str(Path(session_cwd).expanduser())
    cwd_path = Path(session_cwd)
    frago_root = (Path.home() / ".frago").resolve()
    resolved_cwd = cwd_path.resolve()
    if resolved_cwd == frago_root or frago_root in resolved_cwd.parents:
        cwd_path.mkdir(parents=True, exist_ok=True)

    effective_skills = list(getattr(record, "skills", None) or [])
    clean_profile = (profile_id or "").strip()
    clean_model = (model or "").strip()

    if not os.environ.get("PYTEST_CURRENT_TEST"):
        import urllib.error
        import urllib.request

        server_port = os.environ.get("FRAGO_SERVER_PORT", "8093")
        api_base = f"http://127.0.0.1:{server_port}/api/workbench/sessions"
        req_body: dict[str, Any] = {
            "agent": record.agent_kernel,
            "cwd": session_cwd,
            "text": query_or_task.strip(),
            "employee": record.member_post_id,
            "skills": effective_skills,
        }
        if clean_profile:
            req_body["profile"] = clean_profile
        if clean_model:
            req_body["model"] = clean_model
        payload = json.dumps(req_body).encode("utf-8")
        req = urllib.request.Request(
            api_base,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            sid = data.get("session_id")
            handle = data.get("handle")
            err = data.get("error")
            if sid is None and handle and not err:
                for _ in range(16):
                    time.sleep(0.5)
                    try:
                        with urllib.request.urlopen(
                            f"{api_base}/pending/{handle}", timeout=5
                        ) as p_resp:
                            p_data = json.loads(p_resp.read().decode("utf-8"))
                        if p_data.get("session_id") or p_data.get("error"):
                            sid = p_data.get("session_id")
                            err = p_data.get("error")
                            break
                    except Exception:  # noqa: BLE001
                        break
            return {
                "session_id": sid,
                "handle": handle,
                "cwd": data.get("cwd") or session_cwd,
                "agent": data.get("agent") or record.agent_kernel,
                "stage_orchestrated": False,
                "completion_state": "error" if err else "running_in_background",
                "is_completed": False,
                "notice": SPAWN_INCOMPLETE_NOTICE if not err else "",
                "error": err,
            }
        except urllib.error.HTTPError as http_exc:
            detail = http_exc.read().decode("utf-8", errors="replace")
            return {
                "session_id": None,
                "handle": None,
                "cwd": session_cwd,
                "agent": record.agent_kernel,
                "stage_orchestrated": False,
                "completion_state": "error",
                "is_completed": False,
                "notice": "",
                "error": f"HTTP {http_exc.code}: {detail}",
            }
        except Exception:  # noqa: BLE001 — 本地服务未启动时降级走进程内直起
            pass

    launch_id = str(uuid.uuid4())
    context_block = svc.build_business_context_block(record.member_post_id)
    prompt = f"{context_block}\n\n{query_or_task.strip()}"

    if effective_skills:
        loaded = load_skills(effective_skills)
        prompt = embed_skills(prompt, loaded, user_text=query_or_task)

    start_kwargs: dict[str, Any] = {"session_id": launch_id}
    if clean_profile:
        start_kwargs["profile"] = clean_profile
    launch = workbench_new_session.start_with_id(
        record.agent_kernel,
        session_cwd,
        prompt,
        **start_kwargs,
    )
    workbench_new_session.bind_employee(launch.handle, record.member_post_id)

    if launch.session_id is None and not launch.error and not os.environ.get("PYTEST_CURRENT_TEST"):
        for _ in range(16):
            st = workbench_new_session.status(launch.handle)
            if st is not None and (st.session_id or st.error or st.finished):
                launch = st
                break
            time.sleep(0.5)

    return {
        "session_id": launch.session_id,
        "handle": launch.handle,
        "cwd": launch.cwd,
        "agent": launch.agent_type,
        "stage_orchestrated": False,
        "completion_state": "error" if launch.error else "running_in_background",
        "is_completed": False,
        "notice": SPAWN_INCOMPLETE_NOTICE if not launch.error else "",
        "error": launch.error,
    }


_UNATTENDED_INHERIT_ENV_KEYS: tuple[str, ...] = (
    "FRAGO_SESSION_ORIGIN",
    "FRAGO_UNATTENDED",
    "FRAGO_STOP_CHECK",
    "FRAGO_REVIEW",
)


def _inherit_unattended_env(env: dict[str, str]) -> dict[str, str]:
    """若父环境带有定时排程/无人值守上下文，原样透传给员工与派生子进程。"""
    for key in _UNATTENDED_INHERIT_ENV_KEYS:
        val = os.environ.get(key)
        if val is not None and val.strip():
            env.setdefault(key, val.strip())
    return env


def _register_schedule_origin_if_needed(session_id: str, agent_kernel: str) -> None:
    """在定时排程来源下为员工会话补齐 SessionOntologyService(origin='schedule') 登记。"""
    if os.environ.get("FRAGO_SESSION_ORIGIN", "").strip().lower() != "schedule":
        return
    clean_sid = str(session_id or "").strip()
    if not clean_sid:
        return
    import contextlib

    with contextlib.suppress(Exception):
        from frago.session.service import get_default_session_service
        from frago.session.store import DEFAULT_SESSION_STORE_PATH

        onto_svc = get_default_session_service()
        if (
            onto_svc.store.store_path != DEFAULT_SESSION_STORE_PATH
            or not os.environ.get("PYTEST_CURRENT_TEST")
        ):
            onto_svc.ensure_managed_session(
                clean_sid,
                agent_kernel_id=agent_kernel,
                origin="schedule",
            )


def _run_agent_turn_for_employee(
    agent_kernel: str,
    prompt: str,
    *,
    cwd: str,
    timeout_s: float = 0.0,
    session_id: str | None = None,
    employee_id: str | None = None,
    model: str | None = None,
    profile_id: str | None = None,
    clone_depth: int = 0,
) -> tuple[str, str, str]:
    """驱动目标员工内核执行单轮同步问答，返回 `(real_session_id, turn_status, answer_text)`。

    会话级路由隔离红线：
    - 传入 ``profile_id`` 时仅作用于本次会话环境（``driver.profile_env`` 或 ``frago-core --as-profile``），
      **绝不调用** ``profile_apply`` 改写 ``profiles.json`` 或任何 CLI 常驻配置文件；
    - ``profile_id == "official"`` 时严禁注入任何第三方 ``BASE_URL`` 或 ``API_KEY``。
    """
    import uuid

    from frago.agent_driver.driver import (
        load_driver,
        resolve_canonical_session_id,
        runs_on_kernel,
    )
    from frago.init.profile_manager import (
        MAIN_ROLE,
        OFFICIAL_ID,
        WORKER_ROLE,
        get_profile,
        resolve_harness_effective_model,
        resolve_worker_profile,
    )

    effective_timeout = float(timeout_s) if timeout_s > 0 else None
    emp_id = (employee_id or os.environ.get("FRAGO_EMPLOYEE_ID") or "").strip()
    is_clone = int(clone_depth or 0) >= 1
    emp_role_type = None
    if emp_id:
        from frago.employee.service import resolve_employee_role_type

        emp_role_type = resolve_employee_role_type(emp_id)

    clean_profile_id = (profile_id or "").strip() or None
    role_for_defaults = WORKER_ROLE if is_clone else MAIN_ROLE

    if runs_on_kernel(agent_kernel):
        from frago.agent_driver import kernel_backend

        sid = session_id or kernel_backend.new_session_id()
        env = {
            "FRAGO_AGENT_ROLE": "employee_clone" if is_clone else "employee",
            "FRAGO_SESSION_ID": sid,
        }
        if is_clone:
            env["FRAGO_CLONE_DEPTH"] = str(max(1, int(clone_depth)))
            env["FRAGO_ASYNC_DISPATCH_CHILD"] = "1"
        if emp_id:
            env["FRAGO_EMPLOYEE_ID"] = emp_id
            if emp_role_type or is_clone:
                env["FRAGO_EMPLOYEE_ROLE_TYPE"] = emp_role_type or "execution"
        _inherit_unattended_env(env)
        _register_schedule_origin_if_needed(sid, agent_kernel)
        kernel_profile_id = (
            clean_profile_id
            if (clean_profile_id and clean_profile_id != OFFICIAL_ID)
            else None
        )
        if kernel_profile_id is None and is_clone:
            worker_conn = resolve_worker_profile(agent_kernel)
            if worker_conn is not None and worker_conn.id != OFFICIAL_ID:
                kernel_profile_id = worker_conn.id
        turn = kernel_backend.run_turn(
            prompt,
            session_id=sid,
            cwd=cwd,
            profile_id=kernel_profile_id,
            model=(model or "").strip() or None,
            timeout_s=effective_timeout,
            env=env,
        )
        return sid, str(turn.status or "ok"), str(turn.text or "").strip()

    from frago.agent_driver import SessionLauncher

    sid = session_id or str(uuid.uuid4())
    native_flag = bool(session_id and agent_kernel == "claude")
    env = {"FRAGO_AGENT_ROLE": "employee_clone" if is_clone else "employee"}
    if is_clone:
        env["FRAGO_CLONE_DEPTH"] = str(max(1, int(clone_depth)))
        env["FRAGO_ASYNC_DISPATCH_CHILD"] = "1"
    if emp_id:
        env["FRAGO_EMPLOYEE_ID"] = emp_id
        if emp_role_type or is_clone:
            env["FRAGO_EMPLOYEE_ROLE_TYPE"] = emp_role_type or "execution"
    _inherit_unattended_env(env)

    # Session-scoped profile injection (NEVER mutates global CLI config files)
    profile_default_model: str | None = None
    if clean_profile_id == OFFICIAL_ID:
        # Explicitly clear third-party API overrides so official login is clean
        from frago.init.subscription_probe import CLEAN_ENV_STRIP_KEYS

        for k in CLEAN_ENV_STRIP_KEYS:
            env.pop(k, None)
    else:
        chosen_profile = None
        if clean_profile_id:
            chosen_profile = get_profile(clean_profile_id)
            if chosen_profile is None:
                from frago.init.profile_manager import load_profiles as _load_profs

                for _p in _load_profs().profiles:
                    if _p.name.strip().lower() == clean_profile_id.lower():
                        chosen_profile = _p
                        break
        elif is_clone:
            worker_conn = resolve_worker_profile(agent_kernel)
            if worker_conn is not None and worker_conn.id != OFFICIAL_ID:
                chosen_profile = worker_conn
        if chosen_profile is not None:
            try:
                driver = load_driver(agent_kernel)
            except Exception:
                driver = None
            if driver is not None and driver.profile_env is not None:
                env.update(driver.profile_env(chosen_profile))
            profile_default_model = (chosen_profile.default_model or "").strip() or None

    pre_canonical_sid = resolve_canonical_session_id(
        agent_kernel, sid, native_session_id=native_flag
    )
    # 与 coreagent 分支对齐：在启动子进程前即预登记 schedule 出身，防止网关 429 或外部超时强杀
    # 时来不及落盘，导致后端只能凭 UUIDv5 形状判为无父 worker。
    _register_schedule_origin_if_needed(pre_canonical_sid, agent_kernel)
    persist_source = (
        "employee-clone"
        if is_clone
        else (
            "schedule-employee"
            if env.get("FRAGO_SESSION_ORIGIN", "").strip().lower() == "schedule"
            else "employee-invoke"
        )
    )
    clean_explicit_model = (model or "").strip() or None
    if clean_explicit_model is not None:
        effective_model = clean_explicit_model
    elif profile_default_model is not None:
        effective_model = profile_default_model
    else:
        effective_model = resolve_harness_effective_model(
            agent_kernel, role=role_for_defaults, explicit_model=None
        )
    res = SessionLauncher().run(
        prompt,
        agent_type=agent_kernel,
        session_id=sid,
        native_session_id=native_flag,
        cwd=cwd,
        env=env,
        model=effective_model,
        timeout_s=effective_timeout,
        persist_turn=True,
        source=persist_source,
    )

    real_sid = (
        getattr(res, "canonical_session_id", None)
        or pre_canonical_sid
    )
    if real_sid and real_sid != pre_canonical_sid:
        _register_schedule_origin_if_needed(real_sid, agent_kernel)
    return real_sid, str(res.status or "ok"), str(res.text or "").strip()


def _build_employee_peer_prompt(
    record: Any,
    query_or_task: str,
    *,
    caller_context_id: str = "cli:owner",
    reporting_audience: str | None = None,
) -> tuple[str, str]:
    """装配目标员工的工作目录与完整 `<frago-employee>` 语境提示词。"""
    from pathlib import Path

    from frago.skills.skill_prompt import embed_skills, load_skills

    svc = EmployeeOntologyService()
    session_cwd = record.cwd.strip() if getattr(record, "cwd", "") else ""
    if not session_cwd:
        fallback = Path.home() / ".frago"
        fallback.mkdir(parents=True, exist_ok=True)
        session_cwd = str(fallback)
    session_cwd = str(Path(session_cwd).expanduser())
    cwd_path = Path(session_cwd)
    frago_root = (Path.home() / ".frago").resolve()
    resolved_cwd = cwd_path.resolve()
    if resolved_cwd == frago_root or frago_root in resolved_cwd.parents:
        cwd_path.mkdir(parents=True, exist_ok=True)

    eff_audience = derive_reporting_audience_state(
        reporting_profile=getattr(record, "reporting_profile", None),
        explicit_audience=reporting_audience,
        caller_context_id=caller_context_id,
    )
    context_block = svc.build_business_context_block(
        record.member_post_id,
        reporting_audience=eff_audience,
    )
    prompt = (
        f"{context_block}\n\n"
        f"【跨域同侪协查请求（调用方: {caller_context_id}）】\n"
        f"{query_or_task.strip()}\n\n"
        "请基于你管辖的业务数据底账、知识域、配方工具链与近期会话脉络，"
        "直接给出清晰、可核验的业务结论（若需调配你名下的配方或普通 worker，可先行执行后再汇总交付）。"
    )
    effective_skills = list(getattr(record, "skills", None) or [])
    if effective_skills:
        loaded = load_skills(effective_skills)
        prompt = embed_skills(prompt, loaded, user_text=query_or_task)
    return session_cwd, prompt


def _maybe_record_schedule_session(session_id: str | None) -> None:
    """若在定时任务环境中运行，将本轮主会话编号记入回传文件供调度器捕获。"""
    if not session_id:
        return
    sched_file = os.environ.get("FRAGO_SCHEDULE_SESSION_FILE")
    if sched_file:
        import contextlib
        from pathlib import Path

        with contextlib.suppress(Exception):
            Path(sched_file).write_text(str(session_id).strip(), encoding="utf-8")


def _execute_employee_sync_turn(
    record: Any,
    query_or_task: str,
    *,
    caller_context_id: str = "cli:owner",
    timeout_s: float = 0.0,
    profile_id: str | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    """装配目标员工完整 `<frago-employee>` 语境块并同步执行一轮推理，返回真实业务结论。"""
    import inspect

    session_cwd, prompt = _build_employee_peer_prompt(
        record,
        query_or_task,
        caller_context_id=caller_context_id,
    )
    turn_kwargs: dict[str, Any] = {
        "cwd": session_cwd,
        "timeout_s": timeout_s,
    }
    sig = inspect.signature(_run_agent_turn_for_employee)
    if "employee_id" in sig.parameters:
        turn_kwargs["employee_id"] = getattr(record, "member_post_id", None)
    if "profile_id" in sig.parameters and profile_id:
        turn_kwargs["profile_id"] = profile_id
    if "model" in sig.parameters and model:
        turn_kwargs["model"] = model
    from frago.session.wait_heartbeat import wait_stderr_heartbeat

    with wait_stderr_heartbeat(
        label="employee-wait",
        session_id=getattr(record, "member_post_id", None),
    ):
        real_sid, turn_status, answer_text = _run_agent_turn_for_employee(
            record.agent_kernel,
            prompt,
            **turn_kwargs,
        )
    if real_sid:
        with contextlib.suppress(Exception):
            from frago.session.async_dispatch import _can_write_relation_ledger
            from frago.session.session_origin import parent_from_env, record_relation

            caller_sid: str | None = None
            raw_ctx = str(caller_context_id or "").strip()
            if raw_ctx.startswith("session:"):
                caller_sid = raw_ctx[len("session:") :].strip() or None
            if not caller_sid:
                caller_sid = parent_from_env()
            if caller_sid and caller_sid != real_sid and _can_write_relation_ledger():
                record_relation(
                    kind="dispatch",
                    child_session_id=real_sid,
                    parent_session_id=caller_sid,
                    agent_type=record.agent_kernel,
                    cwd=session_cwd,
                    prompt_head=query_or_task,
                )
    norm_status = str(turn_status or "error").strip().lower()
    clean_ans = str(answer_text or "").strip()
    if norm_status == "ok":
        mapped_status = "ok"
        err = None
        notice: str | None = None
    elif norm_status == "needs_input":
        mapped_status = "needs_input"
        err = None
        notice = "【等待人工输入】子会话命中人工阻塞提示，需确认或介入处理后继续。"
    else:
        mapped_status = "error"
        err = (
            f"Employee turn ended with status '{norm_status}': {clean_ans}"
            if clean_ans
            else f"Employee turn ended with status '{norm_status}'"
        )
        notice = err
    payload: dict[str, Any] = {
        "status": mapped_status,
        "session_id": real_sid,
        "cwd": session_cwd,
        "agent": record.agent_kernel,
        "turn_status": norm_status,
        "completion_state": "completed" if mapped_status == "ok" else norm_status,
        "is_completed": mapped_status == "ok",
        "text": answer_text,
        "answer_summary": (
            clean_ans
            or err
            or f"DomainEmployeeRole(post:{record.member_post_id}) executed '{query_or_task}'"
        ),
        "error": err,
    }
    if notice is not None:
        payload["notice"] = notice
    return payload


def _dispatch_employee_async_turn(
    record: Any,
    query_or_task: str,
    *,
    mode: str,
    caller_session_id: str,
    caller_context_id: str = "cli:owner",
    timeout_s: float = 0.0,  # noqa: ARG001
    profile_id: str | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    """非阻塞异步派发目标员工回合，立即返回 `[dispatched]` 回执并在后台完成后回投至发起方会话流。"""
    import contextlib
    import uuid

    from frago.agent_driver.driver import listed_session_id, runs_on_kernel
    from frago.session.async_dispatch import (
        dispatch_employee_turn_async,
        format_dispatched_receipt,
        resolve_dispatch_model_metadata,
    )
    from frago.session.session_origin import record_relation

    session_cwd, prompt = _build_employee_peer_prompt(
        record,
        query_or_task,
        caller_context_id=caller_context_id,
    )
    if runs_on_kernel(record.agent_kernel):
        from frago.agent_driver import kernel_backend

        raw_sid = kernel_backend.new_session_id()
    else:
        raw_sid = str(uuid.uuid4())

    target_sid = (
        listed_session_id(record.agent_kernel, raw_sid, native_session_id=False)
        or raw_sid
    )
    with contextlib.suppress(Exception):
        record_relation(
            kind="dispatch",
            child_session_id=target_sid,
            parent_session_id=caller_session_id,
            agent_type=record.agent_kernel,
            cwd=session_cwd,
            prompt_head=query_or_task,
        )

    from frago.init.profile_manager import MAIN_ROLE, OFFICIAL_ID, get_profile, resolve_harness_effective_model

    clean_pid = (profile_id or "").strip() or None
    clean_model = (model or "").strip() or None
    prof_obj = None
    if clean_model is not None:
        resolved_model = clean_model
        if clean_pid and clean_pid != OFFICIAL_ID:
            prof_obj = get_profile(clean_pid)
    elif clean_pid and clean_pid != OFFICIAL_ID:
        # 显式指定了外部 API Profile 但未传 --model：优先保留目标 Profile 的 default_model，
        # 绝不用 MAIN_ROLE 模型覆盖目标 Profile。
        prof_obj = get_profile(clean_pid)
        resolved_model = (prof_obj.default_model or "").strip() or None if prof_obj is not None else None
    else:
        resolved_model = resolve_harness_effective_model(
            record.agent_kernel, role=MAIN_ROLE
        )
    dispatch_meta = resolve_dispatch_model_metadata(
        record.agent_kernel,
        role=MAIN_ROLE,
        explicit_model=clean_model,
        requested_profile_id=clean_pid,
        profile_obj=prof_obj,
        resolved_model=resolved_model,
    )
    caller_emp_id = (os.environ.get("FRAGO_EMPLOYEE_ID") or "").strip()
    caller_emp_profile = None
    if caller_emp_id:
        with contextlib.suppress(Exception):
            caller_rec = get_post(caller_emp_id)
            if caller_rec is not None:
                caller_emp_profile = caller_rec.reporting_profile
    caller_audience = derive_reporting_audience_state(
        reporting_profile=caller_emp_profile,
    )
    job = dispatch_employee_turn_async(
        mode=mode,
        caller_session_id=caller_session_id,
        caller_cwd=os.getcwd(),
        employee_id=record.member_post_id,
        target_session_id=target_sid,
        agent=record.agent_kernel,
        cwd=session_cwd,
        prompt=prompt,
        task_summary=query_or_task,
        resume=None,
        model=dispatch_meta["model"],
        profile_id=dispatch_meta["profile_id"],
        profile_name=dispatch_meta["profile_name"],
        model_source=dispatch_meta["model_source"] or "unknown",
        prompt_source="inline",
        prompt_file=None,
        user_prompt=query_or_task,
        expects_callback=True,
        caller_audience=caller_audience,
    )
    receipt_text = format_dispatched_receipt(job, output_format="text")
    return {
        "status": "dispatched",
        "job_id": job.job_id,
        "session_id": target_sid,
        "caller_session_id": caller_session_id,
        "cwd": session_cwd,
        "agent": record.agent_kernel,
        "turn_status": "running_in_background",
        "completion_state": "running_in_background",
        "is_completed": False,
        "text": receipt_text,
        "answer_summary": receipt_text,
        "error": None,
    }


def _employee_record_with_resolved_kernel(record: Any, explicit_agent_type: str | None) -> Any:
    """把这次调用实际要跑的内核解析出来，挂回一份岗位记录上交给下游。

    员工入口的次序（P1 > P2 > P3）出自本体层那一份投影，这里不另写一套：

    - ``P1`` 本次显式 ``--agent-type``（只这一轮有效，绝不改写岗位配置）；
    - ``P2`` 岗位显式专配固定（``kernel_mode == 'pinned'``）；
    - ``P3`` 设置页的「默认主 Agent」。

    历史员工文件没有 ``kernel_mode``，读出来就是跟随档——所以用户在设置里换一次
    默认主 Agent，未专配的员工立刻跟着换，不被当年随手填的值顶掉。

    命中失效默认时**报错中断**（员工调用是非交互式的）：换一家等于让人以为在用
    ``agy`` 派活、实际跑在别家，且只在某一行日志里留个痕迹。
    """
    from frago.init.agent_core import (
        AgentKernelUnavailable,
        enforce_role_kernel,
        role_kernel_decision,
    )
    from frago.ontology.runtime import is_kernel_disabled

    if explicit_agent_type and is_kernel_disabled(explicit_agent_type):
        click.echo(
            f"Error: {explicit_agent_type} 当前已临时禁用，请改用其他活跃底座（agy / codex / opencode / coreagent）。",
            err=True,
        )
        sys.exit(2)

    try:
        resolved = enforce_role_kernel(
            role_kernel_decision(
                "main",
                explicit_kernel=explicit_agent_type,
                employee_kernel=str(getattr(record, "agent_kernel", "") or ""),
                employee_kernel_mode=str(getattr(record, "kernel_mode", "") or ""),
            )
        )
    except AgentKernelUnavailable as exc:
        raise click.ClickException(str(exc)) from exc

    if resolved == getattr(record, "agent_kernel", None):
        return record
    return dataclasses.replace(record, agent_kernel=resolved)


def _resolve_peer_routing(
    rec: Any,
    *,
    profile_opt: str | None,
    model_opt: str | None,
    requires_vision: bool,
) -> tuple[str | None, str | None]:
    """公共会话级路由防呆（供 `employee invoke` 与 `employee ask` 共用）。"""
    if not profile_opt and not requires_vision:
        return profile_opt, model_opt
    from frago.employee.service import CloneRoutingError, resolve_and_validate_session_routing
    from frago.init.profile_manager import MAIN_ROLE

    try:
        plan = resolve_and_validate_session_routing(
            target_harness=rec.agent_kernel,
            requested_profile=profile_opt,
            explicit_model=model_opt,
            requires_vision=requires_vision,
            default_role=MAIN_ROLE,
        )
    except CloneRoutingError as exc:
        raise click.ClickException(exc.message) from None
    return plan["profile_id"], plan["model"]


@employee_group.command(name="invoke", cls=AgentFriendlyCommand)
@click.argument("member_post_id")
@click.argument("query_or_task")
@click.option(
    "--asset",
    "requested_asset_id",
    default=None,
    help="Target asset within the employee's territory (e.g. domain:architecture)",
)
@click.option(
    "--caller",
    "caller_context_id",
    default="cli:owner",
    show_default=True,
    help="Caller context identifier",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Validate invocation contract only without spawning a live agent session",
)
@click.option(
    "--spawn",
    "force_spawn",
    is_flag=True,
    help="Force real workbench session launch even under test environment",
)
@click.option(
    "--wait",
    "wait_for_answer",
    is_flag=True,
    help="Synchronously wait for the target employee's real conclusion text",
)
@click.option(
    "--async",
    "force_async",
    is_flag=True,
    help="Non-blocking async dispatch with automatic callback into caller session stream",
)
@click.option(
    "--callback-session",
    "callback_session_id",
    default=None,
    help="Explicit caller session ID to receive the async completion callback",
)
@click.option(
    "--timeout",
    "timeout_s",
    type=float,
    default=0.0,
    help="Timeout in seconds when waiting synchronously (0 = no wall-clock limit)",
)
@click.option(
    "--agent-type",
    "agent_type",
    default=None,
    help="Run this one invocation on a specific AgentKernel (codex/opencode/agy/coreagent). "
         "Affects only this call; never rewrites the post's own kernel setting.",
)
@click.option("--harness", "harness", default=None, help="Alias for --agent-type")
@click.option("--profile", "profile_opt", default=None, help="Session-scoped profile override ('official' or profile ID/name)")
@click.option("--model", "model_opt", default=None, help="Explicit model override for this invocation only")
@click.option("--vision", "requires_vision", is_flag=True, help="Task requires image/vision input; blocks pure-text models")
@click.option("--json", "as_json", is_flag=True, help="Output as JSON")
def employee_invoke(
    member_post_id: str,
    query_or_task: str,
    requested_asset_id: str | None,
    caller_context_id: str,
    dry_run: bool,
    force_spawn: bool,
    wait_for_answer: bool,
    force_async: bool,
    callback_session_id: str | None,
    timeout_s: float,
    agent_type: str | None,
    harness: str | None,
    profile_opt: str | None,
    model_opt: str | None,
    requires_vision: bool,
    as_json: bool,
) -> None:
    """Invoke a domain employee guarded by the `invoke_domain_employee` kinetic contract."""
    from frago.employee.service import (
        CloneRecursionForbiddenError,
        WorkerRecursionForbiddenError,
        check_clone_recursion_guard,
    )
    from frago.session.async_dispatch import (
        resolve_caller_session_id,
        should_dispatch_employee_async,
    )

    try:
        check_clone_recursion_guard(callback_session_id, action="frago employee invoke")
    except (WorkerRecursionForbiddenError, CloneRecursionForbiddenError) as exc:
        if as_json:
            click.echo(json.dumps(exc.to_json_payload(), ensure_ascii=False))
        else:
            click.echo(exc.message, err=True)
        sys.exit(3)

    merged_kernel = _merge_harness_and_agent_type(agent_type, harness)
    from frago.ontology.runtime import is_kernel_disabled

    if merged_kernel and is_kernel_disabled(merged_kernel):
        click.echo(
            f"Error: {merged_kernel} 当前已临时禁用，请改用其他活跃底座（agy / codex / opencode / coreagent）。",
            err=True,
        )
        sys.exit(2)

    svc = EmployeeOntologyService()
    in_pytest = bool(os.environ.get("PYTEST_CURRENT_TEST"))
    caller_sid = resolve_caller_session_id(callback_session_id)
    launcher = None
    if not dry_run:
        if should_dispatch_employee_async(
            caller_sid,
            wait_for_answer=wait_for_answer,
            force_async=force_async,
            dry_run=dry_run,
            force_spawn=force_spawn,
            explicit_caller_sid=callback_session_id,
        ):
            assert caller_sid is not None
            effective_caller_ctx = (
                caller_context_id
                if caller_context_id != "cli:owner"
                else f"session:{caller_sid}"
            )

            def _async_launcher(rec: Any, q: str) -> dict[str, Any]:
                resolved_rec = _employee_record_with_resolved_kernel(rec, merged_kernel)
                eff_prof, eff_model = _resolve_peer_routing(
                    resolved_rec,
                    profile_opt=profile_opt,
                    model_opt=model_opt,
                    requires_vision=requires_vision,
                )
                return _dispatch_employee_async_turn(
                    resolved_rec,
                    q,
                    mode="invoke",
                    caller_session_id=caller_sid,
                    caller_context_id=effective_caller_ctx,
                    timeout_s=timeout_s,
                    profile_id=eff_prof,
                    model=eff_model,
                )

            launcher = _async_launcher
        elif wait_for_answer or (not in_pytest and not force_spawn):

            def _sync_launcher(rec: Any, q: str) -> dict[str, Any]:
                resolved_rec = _employee_record_with_resolved_kernel(rec, merged_kernel)
                eff_prof, eff_model = _resolve_peer_routing(
                    resolved_rec,
                    profile_opt=profile_opt,
                    model_opt=model_opt,
                    requires_vision=requires_vision,
                )
                return _execute_employee_sync_turn(
                    resolved_rec,
                    q,
                    caller_context_id=caller_context_id,
                    timeout_s=timeout_s,
                    profile_id=eff_prof,
                    model=eff_model,
                )

            launcher = _sync_launcher
        elif force_spawn:

            def _spawn_launcher(rec: Any, q: str) -> dict[str, Any]:
                resolved_rec = _employee_record_with_resolved_kernel(rec, merged_kernel)
                eff_prof, eff_model = _resolve_peer_routing(
                    resolved_rec,
                    profile_opt=profile_opt,
                    model_opt=model_opt,
                    requires_vision=requires_vision,
                )
                return _launch_employee_session(
                    resolved_rec,
                    q,
                    profile_id=eff_prof,
                    model=eff_model,
                )

            launcher = _spawn_launcher
    try:
        receipt = svc.invoke(
            member_post_id,
            query_or_task,
            caller_context_id=caller_context_id,
            requested_asset_id=requested_asset_id,
            session_launcher=launcher,
        )
    except (ValueError, KeyError, ContractViolationError) as exc:
        raise click.ClickException(str(exc)) from None
    except Exception as exc:  # noqa: BLE001 - 启动代理会话失败时翻转成命令行错误
        raise click.ClickException(str(exc)) from None

    if receipt.get("error"):
        raise click.ClickException(str(receipt["error"]))

    sid_display = receipt.get("session_id") or receipt.get("handle")
    _maybe_record_schedule_session(sid_display)

    if as_json:
        click.echo(json.dumps(receipt, ensure_ascii=False, indent=2))
        return
    if receipt.get("status") == "dispatched":
        click.echo(receipt["text"])
        return
    sid_display = receipt.get("session_id") or receipt.get("handle")
    click.echo(
        f"[{receipt['status']}] {receipt['role_id']} (session={sid_display}): {receipt['answer_summary']}"
    )
    if receipt.get("is_completed") is False and receipt.get("notice"):
        click.echo(str(receipt["notice"]))


@employee_group.command(name="ask", cls=AgentFriendlyCommand)
@click.argument("member_post_id")
@click.argument("question")
@click.option(
    "--asset",
    "requested_asset_id",
    default=None,
    help="Target asset within the employee's territory (e.g. domain:architecture)",
)
@click.option(
    "--caller",
    "caller_context_id",
    default="employee:peer",
    show_default=True,
    help="Caller employee or session identifier",
)
@click.option(
    "--wait",
    "wait_for_answer",
    is_flag=True,
    help="Synchronously wait for the target employee's real conclusion text",
)
@click.option(
    "--async",
    "force_async",
    is_flag=True,
    help="Non-blocking async dispatch with automatic callback into caller session stream",
)
@click.option(
    "--callback-session",
    "callback_session_id",
    default=None,
    help="Explicit caller session ID to receive the async completion callback",
)
@click.option(
    "--timeout",
    "timeout_s",
    type=float,
    default=0.0,
    help="Timeout in seconds (0 = no wall-clock limit)",
)
@click.option(
    "--agent-type",
    "agent_type",
    default=None,
    help="Run this one question on a specific AgentKernel. Affects only this call; "
         "never rewrites the post's own kernel setting.",
)
@click.option("--harness", "harness", default=None, help="Alias for --agent-type")
@click.option("--profile", "profile_opt", default=None, help="Session-scoped profile override ('official' or profile ID/name)")
@click.option("--model", "model_opt", default=None, help="Explicit model override for this question only")
@click.option("--vision", "requires_vision", is_flag=True, help="Question requires image/vision input; blocks pure-text models")
@click.option("--json", "as_json", is_flag=True, help="Output as JSON")
def employee_ask(
    member_post_id: str,
    question: str,
    requested_asset_id: str | None,
    caller_context_id: str,
    wait_for_answer: bool,
    force_async: bool,
    callback_session_id: str | None,
    timeout_s: float,
    agent_type: str | None,
    harness: str | None,
    profile_opt: str | None,
    model_opt: str | None,
    requires_vision: bool,
    as_json: bool,
) -> None:
    """向同侪领域员工发起协查提问（在会话内默认非阻塞派发并自动回投结果至当前会话流，加 `--wait` 转为同步等待）。"""
    from frago.employee.service import (
        CloneRecursionForbiddenError,
        WorkerRecursionForbiddenError,
        check_clone_recursion_guard,
    )
    from frago.session.async_dispatch import (
        resolve_caller_session_id,
        should_dispatch_employee_async,
    )

    try:
        check_clone_recursion_guard(callback_session_id, action="frago employee ask")
    except (WorkerRecursionForbiddenError, CloneRecursionForbiddenError) as exc:
        if as_json:
            click.echo(json.dumps(exc.to_json_payload(), ensure_ascii=False))
        else:
            click.echo(exc.message, err=True)
        sys.exit(3)

    merged_kernel = _merge_harness_and_agent_type(agent_type, harness)
    from frago.ontology.runtime import is_kernel_disabled

    if merged_kernel and is_kernel_disabled(merged_kernel):
        click.echo(
            f"Error: {merged_kernel} 当前已临时禁用，请改用其他活跃底座（agy / codex / opencode / coreagent）。",
            err=True,
        )
        sys.exit(2)

    svc = EmployeeOntologyService()
    caller_sid = resolve_caller_session_id(callback_session_id)
    if should_dispatch_employee_async(
        caller_sid,
        wait_for_answer=wait_for_answer,
        force_async=force_async,
        dry_run=False,
        force_spawn=False,
        explicit_caller_sid=callback_session_id,
    ):
        assert caller_sid is not None
        effective_caller_ctx = (
            caller_context_id
            if caller_context_id != "employee:peer"
            else f"session:{caller_sid}"
        )

        def _ask_async_launcher(rec: Any, q: str) -> dict[str, Any]:
            resolved_rec = _employee_record_with_resolved_kernel(rec, merged_kernel)
            eff_prof, eff_model = _resolve_peer_routing(
                resolved_rec,
                profile_opt=profile_opt,
                model_opt=model_opt,
                requires_vision=requires_vision,
            )
            return _dispatch_employee_async_turn(
                resolved_rec,
                q,
                mode="ask",
                caller_session_id=caller_sid,
                caller_context_id=effective_caller_ctx,
                timeout_s=timeout_s,
                profile_id=eff_prof,
                model=eff_model,
            )

        launcher = _ask_async_launcher
    else:

        def _ask_sync_launcher(rec: Any, q: str) -> dict[str, Any]:
            resolved_rec = _employee_record_with_resolved_kernel(rec, merged_kernel)
            eff_prof, eff_model = _resolve_peer_routing(
                resolved_rec,
                profile_opt=profile_opt,
                model_opt=model_opt,
                requires_vision=requires_vision,
            )
            return _execute_employee_sync_turn(
                resolved_rec,
                q,
                caller_context_id=caller_context_id,
                timeout_s=timeout_s,
                profile_id=eff_prof,
                model=eff_model,
            )

        launcher = _ask_sync_launcher
    try:
        receipt = svc.invoke(
            member_post_id,
            question,
            caller_context_id=caller_context_id,
            requested_asset_id=requested_asset_id,
            session_launcher=launcher,
        )
    except (ValueError, KeyError, ContractViolationError) as exc:
        raise click.ClickException(str(exc)) from None
    except Exception as exc:  # noqa: BLE001
        raise click.ClickException(str(exc)) from None

    if receipt.get("error"):
        raise click.ClickException(str(receipt["error"]))

    sid_display = receipt.get("session_id") or receipt.get("handle")
    _maybe_record_schedule_session(sid_display)

    if as_json:
        click.echo(json.dumps(receipt, ensure_ascii=False, indent=2))
        return
    if receipt.get("status") == "dispatched":
        click.echo(receipt["text"])
        return
    sid_display = receipt.get("session_id") or receipt.get("handle")
    click.echo(f"[{receipt['status']}] {member_post_id} (session={sid_display})")
    click.echo("-" * 72)
    click.echo(receipt.get("text") or receipt["answer_summary"])


def _resolve_clone_cwd(record: Any, explicit_cwd: str | None) -> str:
    """解析同岗分身工作目录：显式 `--cwd` > 当前父会话目录 > 岗位默认 `cwd` > `~/.frago`。"""
    from pathlib import Path

    raw_cwd = (explicit_cwd or "").strip()
    if raw_cwd:
        target = Path(raw_cwd).expanduser()
        if not target.exists():
            raise click.ClickException(f"指定的 --cwd 目录不存在：{target}")
        return str(target.resolve())
    try:
        cur = os.getcwd()
        if cur:
            return cur
    except OSError:
        pass
    rec_cwd = (getattr(record, "cwd", "") or "").strip()
    if rec_cwd:
        return str(Path(rec_cwd).expanduser())
    fallback = Path.home() / ".frago"
    fallback.mkdir(parents=True, exist_ok=True)
    return str(fallback)


def _merge_harness_and_agent_type(
    agent_type: str | None,
    harness: str | None,
) -> str | None:
    a = (agent_type or "").strip().lower() or None
    h = (harness or "").strip().lower() or None
    if a and h and a != h:
        click.echo(
            f"Error: 不能同时传入冲突的 --agent-type ({a}) 与 --harness ({h})。",
            err=True,
        )
        sys.exit(1)
    return h or a


def _build_employee_clone_prompt(
    record: Any,
    task_text: str,
    *,
    parent_session_id: str | None,
    label: str | None = None,
    harness: str | None = None,
    profile: str | None = None,
    model: str | None = None,
) -> str:
    """装配执行岗 1 层同岗分身的精简 `<frago-employee-clone>` 提示词（绝不触发主账本 auto_sync）。"""
    svc = EmployeeOntologyService()
    context_block = svc.build_clone_context_block(
        record.member_post_id,
        parent_session_id=parent_session_id or "",
        label=label,
        record=record,
        harness=harness,
        profile=profile,
        model=model,
    )
    label_header = f"（标签：{label.strip()}）" if label and label.strip() else ""
    return (
        f"{context_block}\n\n"
        f"【同岗分身子任务卡{label_header}】\n"
        f"{task_text.strip()}\n\n"
        "请直接完成本张子任务卡并输出清晰、可核验的交付结论。"
    )


def _verify_clone_resume_target(
    clone_session_id: str,
    *,
    expected_employee_id: str,
    caller_session_id: str | None,
) -> tuple[bool, str]:
    """校验 `--resume` 目标确实是本岗（且属于本父会话）已派出的同岗分身。"""
    from frago.session.session_origin import find_relation
    from frago.session.store import get_default_session_store

    clean_sid = clone_session_id.strip()
    rec = get_default_session_store().get(clean_sid)
    rel = find_relation(clean_sid)

    is_clone = False
    rec_emp: str | None = None
    rec_parent: str | None = None
    if rec is not None:
        if rec.relation_kind == "clone" or int(getattr(rec, "clone_depth", 0) or 0) >= 1:
            is_clone = True
        rec_emp = rec.employee_id
        rec_parent = rec.parent_session_id
    if rel is not None:
        if rel.get("kind") == "clone" or int(rel.get("clone_depth") or 0) >= 1:
            is_clone = True
        rec_emp = rec_emp or (str(rel.get("employee_id") or "").strip() or None)
        rec_parent = rec_parent or (str(rel.get("parent") or "").strip() or None)

    if not is_clone:
        return (
            False,
            f"【已拒绝：目标会话 `{clean_sid}` 不是同岗分身】`frago employee clone --resume` 仅允许续跑已派出的同岗分身会话。",
        )
    if rec_emp and rec_emp != expected_employee_id:
        return (
            False,
            f"【已拒绝：跨岗续跑拦截】目标分身 `{clean_sid}` 归属岗位 `{rec_emp}`，与当前岗位 `{expected_employee_id}` 不一致。",
        )
    if caller_session_id and rec_parent and rec_parent != caller_session_id:
        return (
            False,
            f"【已拒绝：非本父会话分身】目标分身 `{clean_sid}` 归属父会话 `{rec_parent}`，仅允许原父会话对其续跑。",
        )
    return True, ""


def _execute_employee_clone_sync_turn(
    record: Any,
    prompt: str,
    *,
    task_summary: str,
    cwd: str,
    parent_session_id: str | None,
    resume_session_id: str | None = None,
    label: str | None = None,
    timeout_s: float = 0.0,
    profile_id: str | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    """同步执行 1 层同岗分身回合（`--wait`），落盘 clone 关系且绝不写入员工主账本。"""
    import inspect

    from frago.session.async_dispatch import _can_write_relation_ledger
    from frago.session.session_origin import record_relation

    turn_kwargs: dict[str, Any] = {
        "cwd": cwd,
        "timeout_s": timeout_s,
        "session_id": resume_session_id,
    }
    sig = inspect.signature(_run_agent_turn_for_employee)
    if "employee_id" in sig.parameters:
        turn_kwargs["employee_id"] = record.member_post_id
    if "clone_depth" in sig.parameters:
        turn_kwargs["clone_depth"] = 1
    if "profile_id" in sig.parameters and profile_id:
        turn_kwargs["profile_id"] = profile_id
    if "model" in sig.parameters and model:
        turn_kwargs["model"] = model

    from frago.session.wait_heartbeat import wait_stderr_heartbeat

    with wait_stderr_heartbeat(
        label="employee-clone-wait",
        session_id=resume_session_id or record.member_post_id,
    ):
        real_sid, turn_status, answer_text = _run_agent_turn_for_employee(
            record.agent_kernel,
            prompt,
            **turn_kwargs,
        )
    if real_sid and _can_write_relation_ledger():
        with contextlib.suppress(Exception):
            record_relation(
                kind="clone",
                child_session_id=real_sid,
                parent_session_id=parent_session_id,
                agent_type=record.agent_kernel,
                cwd=cwd,
                prompt_head=(label or task_summary)[:120],
                employee_id=record.member_post_id,
                clone_depth=1,
                label=label,
            )

    norm_status = str(turn_status or "error").strip().lower()
    clean_ans = str(answer_text or "").strip()
    mapped_status = "ok" if norm_status == "ok" else ("needs_input" if norm_status == "needs_input" else "error")
    err = None if mapped_status == "ok" else (
        None if mapped_status == "needs_input" else (clean_ans or f"Clone turn ended with status '{norm_status}'")
    )
    return {
        "status": mapped_status,
        "mode": "employee_clone_resume" if resume_session_id else "employee_clone",
        "employee_id": record.member_post_id,
        "clone_session_id": real_sid,
        "session_id": real_sid,
        "parent_session_id": parent_session_id,
        "depth": 1,
        "label": label,
        "cwd": cwd,
        "agent": record.agent_kernel,
        "turn_status": norm_status,
        "text": answer_text,
        "error": err,
    }


@employee_group.command(name="clone", cls=AgentFriendlyCommand)
@click.argument("prompt", required=False, default=None)
@click.option(
    "--prompt-file",
    "prompt_file",
    type=click.Path(exists=True, dir_okay=False, readable=True),
    default=None,
    help="Read sub-task brief from file (recommended for multi-line task briefs)",
)
@click.option(
    "--label",
    "label",
    default=None,
    help="Short label for this clone (e.g. 'APEXP-5143', displayed in workbench session tree)",
)
@click.option(
    "--cwd",
    "explicit_cwd",
    default=None,
    help="Working directory / isolated git worktree for this clone (defaults to caller cwd)",
)
@click.option(
    "--resume",
    "resume_session_id",
    default=None,
    help="Resume an existing depth=1 clone session previously dispatched by this parent session",
)
@click.option(
    "--wait",
    "wait_for_answer",
    is_flag=True,
    help="Synchronously wait for the clone to finish and output its result",
)
@click.option(
    "--async",
    "force_async",
    is_flag=True,
    help="Force non-blocking async dispatch with automatic callback into caller session",
)
@click.option(
    "--callback-session",
    "callback_session_id",
    default=None,
    help="Explicit caller session ID to receive the async completion callback",
)
@click.option(
    "--timeout",
    "timeout_s",
    type=float,
    default=0.0,
    help="Timeout in seconds (0 = no wall-clock limit)",
)
@click.option(
    "--agent-type",
    "agent_type",
    default=None,
    help="Override AgentKernel for this clone only (never modifies the post config)",
)
@click.option(
    "--harness",
    "harness",
    default=None,
    help="Alias for --agent-type (claude/codex/opencode/agy/coreagent)",
)
@click.option(
    "--profile",
    "profile_opt",
    default=None,
    help="Session-scoped connection override: 'official' or saved profile ID/name (never mutates global config)",
)
@click.option(
    "--model",
    "model_opt",
    default=None,
    help="Explicit model override for this clone only (highest precedence)",
)
@click.option(
    "--vision",
    "requires_vision",
    is_flag=True,
    help="Require multimodal vision capability (blocks pure-text models fail-fast)",
)
@click.option("--json", "as_json", is_flag=True, help="Output as JSON")
def employee_clone(
    prompt: str | None,
    prompt_file: str | None,
    label: str | None,
    explicit_cwd: str | None,
    resume_session_id: str | None,
    wait_for_answer: bool,
    force_async: bool,
    callback_session_id: str | None,
    timeout_s: float,
    agent_type: str | None,
    harness: str | None,
    profile_opt: str | None,
    model_opt: str | None,
    requires_vision: bool,
    as_json: bool,
) -> None:
    """执行职能岗位启动 1 层同岗并发分身（自动继承本岗语境与红线，depth=1 封顶禁递归）。"""
    import uuid
    from pathlib import Path

    from frago.agent_driver.driver import listed_session_id, runs_on_kernel
    from frago.employee.service import (
        CloneCallerNotExecutionError,
        CloneRecursionForbiddenError,
        CloneRoutingError,
        ManagementRoleCloneForbiddenError,
        WorkerRecursionForbiddenError,
        check_employee_clone_dispatch_guard,
        resolve_and_validate_clone_routing,
    )
    from frago.session.async_dispatch import (
        dispatch_employee_clone_async,
        format_dispatched_receipt,
        resolve_caller_session_id,
    )

    if prompt_file and prompt:
        click.echo("Error: 不能同时传入位置参数 prompt 与 --prompt-file。", err=True)
        sys.exit(1)
    if prompt_file:
        task_text = Path(prompt_file).read_text(encoding="utf-8").strip()
    elif prompt:
        task_text = prompt.strip()
    else:
        click.echo("Error: 请提供任务内容（位置参数或 --prompt-file）。", err=True)
        sys.exit(1)
    if not task_text:
        click.echo("Error: 任务内容不能为空。", err=True)
        sys.exit(1)

    merged_kernel = _merge_harness_and_agent_type(agent_type, harness)

    # 四道防套娃硬闸（硬闸 0：Worker 禁递归；硬闸 1：depth=1 禁递归；硬闸 2：管理岗禁起分身；非执行岗禁起分身）——全部退出码 3
    try:
        record = check_employee_clone_dispatch_guard(callback_session_id)
    except (
        WorkerRecursionForbiddenError,
        CloneRecursionForbiddenError,
        ManagementRoleCloneForbiddenError,
        CloneCallerNotExecutionError,
    ) as exc:
        if as_json:
            click.echo(json.dumps(exc.to_json_payload(), ensure_ascii=False))
        else:
            click.echo(exc.message, err=True)
        sys.exit(3)

    caller_sid = resolve_caller_session_id(callback_session_id)
    resolved_record = _employee_record_with_resolved_kernel(record, merged_kernel)
    clone_cwd = _resolve_clone_cwd(resolved_record, explicit_cwd)
    clean_resume = (resume_session_id or "").strip() or None

    # Gate 3 前置路由守卫（订阅实证 / 协议通道 / 读图能力 / WORKER_ROLE 默认 / 显式模型最高优先）
    try:
        routing = resolve_and_validate_clone_routing(
            caller_session_id=caller_sid or "sync:local",
            employee_id=resolved_record.member_post_id,
            caller_role_type=str(resolved_record.role_type or "execution"),
            caller_clone_depth=0,
            target_harness=resolved_record.agent_kernel,
            requested_profile=profile_opt,
            explicit_model=model_opt,
            requires_vision=requires_vision,
        )
    except CloneRoutingError as exc:
        if as_json:
            click.echo(json.dumps(exc.to_json_payload(), ensure_ascii=False))
        else:
            click.echo(exc.message, err=True)
        sys.exit(3)

    resolved_profile_id = routing["profile_id"]
    resolved_model = routing["model"]

    if clean_resume:
        ok_resume, reason = _verify_clone_resume_target(
            clean_resume,
            expected_employee_id=resolved_record.member_post_id,
            caller_session_id=caller_sid,
        )
        if not ok_resume:
            if as_json:
                click.echo(
                    json.dumps(
                        {
                            "status": "error",
                            "error_code": "CLONE_RESUME_FORBIDDEN",
                            "message": reason,
                        },
                        ensure_ascii=False,
                    )
                )
            else:
                click.echo(reason, err=True)
            sys.exit(3)
        full_prompt = task_text
    else:
        full_prompt = _build_employee_clone_prompt(
            resolved_record,
            task_text,
            parent_session_id=caller_sid,
            label=label,
            harness=resolved_record.agent_kernel,
            profile=resolved_profile_id,
            model=resolved_model,
        )

    use_async = (not wait_for_answer) and (force_async or bool(caller_sid))
    if use_async:
        if not caller_sid:
            click.echo(
                "Error: 异步派发同岗分身需要可识别的父会话 ID（请传入 --callback-session 或使用 --wait）。",
                err=True,
            )
            sys.exit(1)
        if clean_resume:
            target_sid = clean_resume
        elif runs_on_kernel(resolved_record.agent_kernel):
            from frago.agent_driver import kernel_backend

            target_sid = kernel_backend.new_session_id()
        else:
            raw_sid = str(uuid.uuid4())
            target_sid = (
                listed_session_id(resolved_record.agent_kernel, raw_sid, native_session_id=False)
                or raw_sid
            )
        mode = "clone_resume" if clean_resume else "clone"
        from frago.session.async_dispatch import (
            TargetSessionBusyError,
            resolve_dispatch_model_metadata,
        )

        clone_meta = resolve_dispatch_model_metadata(
            resolved_record.agent_kernel,
            role="worker",
            explicit_model=model_opt,
            requested_profile_id=resolved_profile_id,
            resolved_model=resolved_model,
        )
        resolved_clone_prompt_file: str | None = None
        if prompt_file:
            with contextlib.suppress(OSError):
                resolved_clone_prompt_file = str(Path(prompt_file).expanduser().resolve())
        try:
            job = dispatch_employee_clone_async(
                mode=mode,
                caller_session_id=caller_sid,
                caller_cwd=os.getcwd(),
                employee_id=resolved_record.member_post_id,
                target_session_id=target_sid,
                agent=resolved_record.agent_kernel,
                cwd=clone_cwd,
                prompt=full_prompt,
                task_summary=label or task_text[:200],
                label=label,
                resume=clean_resume,
                model=clone_meta["model"],
                profile_id=clone_meta["profile_id"],
                profile_name=clone_meta["profile_name"],
                model_source=clone_meta["model_source"] or "unknown",
                prompt_source="file" if resolved_clone_prompt_file else "inline",
                prompt_file=resolved_clone_prompt_file,
                user_prompt=task_text,
                expects_callback=True,
                timeout=int(timeout_s) if timeout_s > 0 else None,
                caller_audience=derive_reporting_audience_state(
                    reporting_profile=getattr(resolved_record, "reporting_profile", None),
                ),
            )
        except TargetSessionBusyError as exc:
            click.echo(f"Error: {exc}", err=True)
            sys.exit(1)
        output_fmt = "json" if as_json else "text"
        click.echo(format_dispatched_receipt(job, output_format=output_fmt))
        return

    receipt = _execute_employee_clone_sync_turn(
        resolved_record,
        full_prompt,
        task_summary=label or task_text[:200],
        cwd=clone_cwd,
        parent_session_id=caller_sid,
        resume_session_id=clean_resume,
        label=label,
        timeout_s=timeout_s,
        profile_id=resolved_profile_id,
        model=resolved_model,
    )
    if receipt.get("error"):
        if as_json:
            click.echo(json.dumps(receipt, ensure_ascii=False, indent=2))
            sys.exit(1)
        raise click.ClickException(str(receipt["error"]))
    if as_json:
        click.echo(json.dumps(receipt, ensure_ascii=False, indent=2))
        return
    click.echo(
        f"[{receipt['status']}] {resolved_record.member_post_id} clone "
        f"(session={receipt['clone_session_id']}, depth=1)"
    )
    click.echo("-" * 72)
    click.echo(receipt.get("text") or "")


@employee_group.command(name="govern", cls=AgentFriendlyCommand)
@click.argument("member_post_id")
@click.option(
    "--kind",
    "asset_kind",
    type=_ASSET_KIND_CHOICE,
    required=True,
    help="Kind of asset being governed",
)
@click.option(
    "--target",
    "target_asset_id",
    required=True,
    help="Identifier of the target asset",
)
@click.option(
    "--op",
    "governance_op",
    type=_GOVERN_OP_CHOICE,
    required=True,
    help="Governance operation to perform",
)
@click.option(
    "--receipt",
    "human_decision_receipt_text",
    default=None,
    help="HumanDecisionReceipt text (【answer】...) required for out-of-territory or irreversible ops",
)
@click.option("--json", "as_json", is_flag=True, help="Output as JSON")
def employee_govern(
    member_post_id: str,
    asset_kind: str,
    target_asset_id: str,
    governance_op: str,
    human_decision_receipt_text: str | None,
    as_json: bool,
) -> None:
    """Govern a territory asset guarded by the `govern_employee_domain_assets` kinetic contract."""
    svc = EmployeeOntologyService()
    try:
        receipt = svc.govern(
            member_post_id,
            asset_kind=asset_kind,
            target_asset_id=target_asset_id,
            governance_op=governance_op,
            human_decision_receipt_text=human_decision_receipt_text,
        )
    except (ValueError, KeyError, ContractViolationError) as exc:
        raise click.ClickException(str(exc)) from None

    if as_json:
        click.echo(json.dumps(receipt, ensure_ascii=False, indent=2))
        return
    click.echo(
        f"[{receipt['status']}] {receipt['member_post_id']} -> {receipt['governance_op']} on {receipt['target_asset_id']} ({receipt['process_id']})"
    )


@employee_group.command(name="context", cls=AgentFriendlyCommand)
@click.argument("member_post_id")
@click.option(
    "--audience",
    "reporting_audience",
    type=_AUDIENCE_CHOICE,
    default=None,
    help="Read-only preview for a specific ReportingAudienceState (human_direct|human_brief|external_client|internal_collab)",
)
@click.option("--json", "as_json", is_flag=True, help="Output as JSON")
def employee_context(
    member_post_id: str,
    reporting_audience: str | None,
    as_json: bool,
) -> None:
    """Print the business context block this post injects into a new conversation's first message."""
    svc = EmployeeOntologyService()
    eff_arg = reporting_audience.lower() if reporting_audience else None
    try:
        block = svc.build_business_context_block(
            member_post_id,
            reporting_audience=eff_arg,
        )
    except (KeyError, ValueError) as exc:
        raise click.ClickException(str(exc)) from None
    if as_json:
        click.echo(
            json.dumps(
                {
                    "member_post_id": member_post_id,
                    "reporting_audience": eff_arg,
                    "business_context_block": block,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    click.echo(block)


@employee_group.command(name="data", cls=AgentFriendlyCommand)
@click.argument("member_post_id")
@click.option(
    "--add",
    "add_folder",
    default=None,
    help="Create/register one archive folder under the post's first DataSlot",
)
@click.option(
    "--slot",
    "slot_path",
    default=None,
    help="DataSlot to add into (defaults to the post's first slot)",
)
@click.option("--summary", default="", help="One-line summary written into the folder's notebook.md")
@click.option("--json", "as_json", is_flag=True, help="Output as JSON")
def employee_data(
    member_post_id: str,
    add_folder: str | None,
    slot_path: str | None,
    summary: str,
    as_json: bool,
) -> None:
    """Inspect, or add into, the ~/.frago/data directories this post manages."""
    svc = EmployeeOntologyService()
    try:
        if add_folder:
            payload: dict[str, Any] = svc.register_data_entry(
                member_post_id,
                add_folder,
                summary=summary,
                slot_path=slot_path,
            )
        else:
            payload = svc.inspect_managed_data(member_post_id)
    except (KeyError, ValueError, ContractViolationError) as exc:
        raise click.ClickException(str(exc)) from None

    if as_json:
        click.echo(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    if add_folder:
        click.echo(f"Registered {payload['folder_name']} -> {payload['entry_path']}")
        return
    slots = payload["data_slots"]
    if not slots:
        click.echo(f"No DataSlot bound to '{member_post_id}'.")
        return
    for slot in slots:
        if not slot["exists"]:
            click.echo(f"{slot['slot_path']}  (missing)")
            continue
        click.echo(f"{slot['slot_path']}  ({slot['total_count']} entries)")
        for entry in slot["entries"]:
            summary_text = entry["summary"] or "-"
            click.echo(
                f"  {entry['name']}  — {summary_text} ({entry['file_count']} files)"
            )


@employee_group.command(name="rm", cls=AgentFriendlyCommand)
@click.argument("member_post_id")
def employee_rm(member_post_id: str) -> None:
    """Remove an employee post definition, its companion ledger, and its ledger sync schedule."""
    try:
        existing = get_post(member_post_id)
        schedule_ids = list(existing.schedule_ids) if existing else []
        removed = delete_post(member_post_id)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from None
    if not removed:
        raise click.ClickException(f"Employee post '{member_post_id}' not found.")

    if (
        not os.environ.get("PYTEST_CURRENT_TEST")
        or os.environ.get("FRAGO_EMPLOYEE_AUTO_SCHEDULE") == "1"
    ):
        try:
            remove_schedule, list_schedules = _scheduler_remove_hooks()
            EmployeeOntologyService().remove_ledger_schedule(
                member_post_id,
                schedule_ids=schedule_ids,
                remove_schedule=remove_schedule,
                list_schedules=list_schedules,
            )
        except Exception:  # noqa: BLE001 - 排程清理异常不阻断岗位删除
            pass

    click.echo(f"Removed employee post '{member_post_id}'.")


def _scheduler_hooks() -> tuple[Any, Any]:
    """调度器的两个口：列现有任务、加一条新任务。

    ``frago.employee`` 是领域层，不许 import 服务端（有用例拿 AST 查着这一条）。所以
    「写进 schedules.json」这件事由 CLI 这一层把调度器接进去，而不是让巡检模块自己去
    读写那份文件——那份文件有它自己的字段约定与每一轮的重读逻辑，两边各写一份迟早对不上账。
    """
    from frago.server.services.scheduler_service import SchedulerService

    service = SchedulerService.get_instance()
    return service.add_schedule, service.list_schedules


def _scheduler_remove_hooks() -> tuple[Any, Any]:
    """调度器的删与列两个口：删员工时顺手把它的每日账本巡检排程也清掉。"""
    from frago.server.services.scheduler_service import SchedulerService

    service = SchedulerService.get_instance()
    return service.remove_schedule, service.list_schedules


@employee_group.command(name="sync-ledger", cls=AgentFriendlyCommand)
@click.argument("member_post_id")
@click.option(
    "--full",
    "full_rescan",
    is_flag=True,
    help="丢掉游标重扫一遍（改过岗位职责、想重新认领时用）",
)
@click.option(
    "--no-schedule",
    "skip_schedule",
    is_flag=True,
    help="只记账，不顺手注册每日巡检排程",
)
@click.option("--json", "as_json", is_flag=True, help="Output as JSON")
def employee_sync_ledger(
    member_post_id: str,
    full_rescan: bool,
    skip_schedule: bool,
    as_json: bool,
) -> None:
    """对员工执行一次主动资源巡检：在 ~/.frago 下认领相关资源并增量入账。

    巡检扫四处：``data/``（数据目录）、``recipes/``（配方）、``books/``（知识域）、
    ``sessions/``（会话）。已记过且指纹未变的资源直接跳过，所以第二次跑通常是「新增 0」。
    """
    svc = EmployeeOntologyService()
    try:
        result = svc.sync_ledger(member_post_id, full_rescan=full_rescan)
    except (KeyError, ValueError) as exc:
        raise click.ClickException(str(exc)) from None

    if not skip_schedule:
        try:
            add_schedule, list_schedules = _scheduler_hooks()
            result["schedule"] = svc.ensure_ledger_schedule(
                member_post_id,
                add_schedule=add_schedule,
                list_schedules=list_schedules,
            )
        except Exception as exc:  # noqa: BLE001 - 排程接不上不该让记账白跑
            result["schedule"] = {"created": False, "reason": f"排程未接入：{exc}"}

    if as_json:
        click.echo(json.dumps(result, ensure_ascii=False, indent=2))
        return

    counts = result["counts"]
    click.echo(f"账本：{result['ledger_path']}")
    click.echo(
        f"本轮新增：数据目录 {result['new_data_entries']}、配方 {result['new_recipes']}、"
        f"知识域 {result['new_domains']}、会话 {result['new_sessions']}"
    )
    click.echo(
        f"词条：词汇 +{counts.get('glossary_added', 0)}/更新 {counts.get('glossary_updated', 0)}；"
        f"意图 +{counts.get('intent_added', 0)}/更新 {counts.get('intent_updated', 0)}；"
        f"事项 +{counts.get('topics_added', 0)}/更新 {counts.get('topics_updated', 0)}"
    )
    totals = result["totals"]
    click.echo(
        f"账本现有：词汇 {totals['glossary']}、意图 {totals['intent_playbooks']}、"
        f"活跃事项 {totals['active_topics']}；认领槽位 {totals['claimed_slots']}、"
        f"配方 {totals['claimed_recipes']}、知识域 {totals['claimed_domains']}、"
        f"会话 {totals['matched_sessions']}"
    )
    click.echo(f"游标：会话同步至 {result['cursor']['sessions_through'] or '（未记录）'}")
    schedule = result.get("schedule") or {}
    if schedule.get("schedule_id"):
        verb = "已注册" if schedule.get("created") else "已存在"
        click.echo(f"每日巡检排程{verb}：{schedule['schedule_id']}（cron {schedule.get('cron')}）")
    elif schedule.get("reason"):
        click.echo(f"每日巡检排程未注册：{schedule['reason']}")


@employee_group.command(name="ledger", cls=AgentFriendlyCommand)
@click.argument("member_post_id")
@click.option(
    "--full",
    "full_body",
    is_flag=True,
    help="连条目正文一起打印（默认只给摘要与游标）",
)
@click.option("--json", "as_json", is_flag=True, help="Output as JSON")
def employee_ledger(member_post_id: str, full_body: bool, as_json: bool) -> None:
    """查看员工的账本内容与游标状态。"""
    try:
        record = get_post(member_post_id)
        ledger = load_ledger(member_post_id)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from None
    if record is None:
        raise click.ClickException(f"Employee post '{member_post_id}' does not exist.")
    if ledger is None:
        raise click.ClickException(
            f"员工 '{member_post_id}' 还没有账本；先跑 `frago employee sync-ledger {member_post_id}`。"
        )

    if as_json:
        payload = ledger.to_dict() if full_body else ledger_summary(ledger)
        click.echo(json.dumps(payload, ensure_ascii=False, indent=2))
        return

    summary = ledger_summary(ledger)
    click.echo(f"员工：{ledger.member_post_id}（账本更新于 {ledger.updated_at}）")
    click.echo(f"职责锚点：{ledger.work_scope_anchor[:80] or '（未记录）'}")
    cursor = summary["cursor"]
    click.echo(
        f"游标：会话同步至 {cursor['sessions_through'] or '（未记录）'}；"
        f"已处理会话 {cursor['processed_session_count']}、数据目录 "
        f"{cursor['processed_data_entry_count']}、配方 {cursor['recipe_digest_count']}、"
        f"知识域 {cursor['domain_digest_count']}"
    )
    claimed = summary["claimed_resources"]
    click.echo(f"认领槽位：{', '.join(claimed['data_slots']) or '-'}")
    click.echo(
        f"认领配方 {claimed['recipe_count']}、知识域 {claimed['knowledge_domain_count']}、"
        f"相关会话 {claimed['matched_session_count']}"
    )
    if full_body:
        for label, entries in (
            ("词汇与隐含语义", ledger.glossary),
            ("意图与默认动作", ledger.intent_playbooks),
            ("活跃事项", ledger.active_topics),
        ):
            click.echo("")
            click.echo(f"【{label}】")
            for entry in entries:
                click.echo(f"  {json.dumps(entry, ensure_ascii=False)}")


def _read_hook_stdin_json() -> dict[str, Any]:
    """容错读取 Hook stdin JSON 载荷（非 JSON、空 stdin 或 TTY 均静默返回空字典）。"""
    try:
        if sys.stdin is None or sys.stdin.isatty():
            return {}
        raw = sys.stdin.read()
    except Exception:  # noqa: BLE001
        return {}
    if not raw or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _extract_prompt_from_payload(payload: dict[str, Any]) -> str:
    for key in ("prompt", "user_prompt", "userPrompt", "text"):
        val = payload.get(key)
        if isinstance(val, str) and val:
            return val
    return ""


def _extract_session_id_from_payload(payload: dict[str, Any]) -> str:
    for key in ("session_id", "sessionId", "conversationId"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _format_role_type_migration_guidance(member_post_id: str, title: str) -> str:
    """放行单 PM-RELEASE-20261202-EMPLOYEE-ROLE-TYPE-1 锁定的缺字段一次性迁移指引。"""
    display = f"{title}（{member_post_id}）" if title and title != member_post_id else member_post_id
    return (
        "【岗位初始化提醒：缺少职能类型】\n"
        f"当前岗位「{display}」尚未配置「职能类型（role_type）」。在继续处理用户当前请求前，请先完成一次性确认：\n"
        "1. 简要向用户说明两类职能的区别：\n"
        "   - 执行职能（execution）：本岗位在当前会话亲自完成本岗位查询、分析、修改与验证任务，系统将技术拦截派发后台 Worker（`frago agent`），保留必要的同侪协查（`frago employee ask/invoke`）；\n"
        "   - 管理职能（management）：本岗位负责对齐目标、原样透传人类原话给专业执行岗与验货打回，允许按需派发通用 Worker，严禁亲自下手改专业成品。\n"
        "2. 立即调用以下命令弹出二选一交互卡片，随后结束本轮等待用户点选（严禁裸写纯文本选项）：\n"
        "   frago app ask single-choice \\\n"
        f'     -q "「{display}」尚未设置职能类型，请为该岗位指定职能：" \\\n'
        '     --why "新版员工体系区分「执行职能」与「管理职能」，设定后立即写入该岗位配置并决定是否允许派发 Worker。" \\\n'
        "     --recommended A \\\n"
        '     -o "A|执行职能|本岗位在当前会话亲自完成专业工作，系统技术拦截派发 Worker（frago agent），保留必要的同侪协查" \\\n'
        '     -o "B|管理职能|本岗位负责对齐目标、按花名册转交专业岗与验货打回，允许按需派发通用 Worker，不亲自下手改专业成品"\n'
        "3. 防呆与闭环衔接：若用户（含纯终端用户）本轮已明确回复选择了 A/执行职能 或 B/管理职能，**不要再弹卡片**，"
        f"直接执行 `frago employee bind {member_post_id} --role-type <execution|management>` 将职能类型持久化落盘；"
        "收到卡片回传（`【answer】`）后同样立即执行上述 `bind` 命令落盘，确认写入成功后顺畅继续处理用户原本的业务请求，勿让用户重复诉求。"
    )


@employee_group.command(name="check-role-type", cls=AgentFriendlyCommand)
@click.option(
    "--for-hook",
    is_flag=True,
    help="UserPromptSubmit hook mode: silent exit 0 when skipped or role_type is already configured",
)
@click.option(
    "--employee-id",
    default=None,
    help="Explicit employee post id (defaults to FRAGO_EMPLOYEE_ID / hook payload / session lookup)",
)
@click.option(
    "--session-id",
    default=None,
    help="Explicit caller session id for dual-track lookup",
)
@click.option(
    "--prompt",
    "prompt_override",
    default=None,
    help="Explicit current user prompt text (defaults to hook stdin JSON or FRAGO_HOOK_PROMPT)",
)
def employee_check_role_type(
    for_hook: bool,
    employee_id: str | None,
    session_id: str | None,
    prompt_override: str | None,
) -> None:
    """极轻实时读盘探测当前员工会话是否缺少 `role_type`，缺失时输出迁移指引，否则静默返回空串。"""
    # 跳过条件 9：pytest 测试环境下默认静默，防止污染无关测试（显式放行开关可打开）
    if (
        for_hook
        and os.environ.get("PYTEST_CURRENT_TEST")
        and os.environ.get("FRAGO_TEST_ALLOW_ROLE_TYPE_HOOK", "").strip() != "1"
    ):
        return

    allow_interactive_ask = os.environ.get("FRAGO_ALLOW_INTERACTIVE_ASK", "").strip() == "1"

    # 跳过条件 3：定时任务（除非显式 FRAGO_ALLOW_INTERACTIVE_ASK=1）
    if os.environ.get("FRAGO_SESSION_ORIGIN", "").strip() == "schedule" and not allow_interactive_ask:
        return
    # 跳过条件 4：无人值守模式（除非显式 FRAGO_ALLOW_INTERACTIVE_ASK=1）
    if os.environ.get("FRAGO_UNATTENDED", "").strip() == "1" and not allow_interactive_ask:
        return
    # 跳过条件 5：后台 Worker
    if os.environ.get("FRAGO_AGENT_ROLE", "").strip() == "worker":
        return
    # 跳过条件 6：异步同侪协查子会话
    if os.environ.get("FRAGO_ASYNC_DISPATCH_CHILD", "").strip() == "1":
        return

    stdin_payload = _read_hook_stdin_json()
    effective_prompt = (
        prompt_override
        if prompt_override is not None
        else (_extract_prompt_from_payload(stdin_payload) or os.environ.get("FRAGO_HOOK_PROMPT", ""))
    )

    # 跳过条件 7：同步同侪协查请求
    if "【跨域同侪协查请求" in effective_prompt:
        return
    # 跳过条件 8：交互卡点选回传轮次（防重弹卡）
    if effective_prompt.lstrip().startswith("【answer】"):
        return

    # 跳过条件 1：双轨解析员工身份（极轻快路径优先 FRAGO_EMPLOYEE_ID，仅按需读单文件）
    emp_id = (
        (employee_id or "").strip()
        or str(stdin_payload.get("employee_id") or "").strip()
        or os.environ.get("FRAGO_EMPLOYEE_ID", "").strip()
    )
    if not emp_id:
        sid = (
            (session_id or "").strip()
            or _extract_session_id_from_payload(stdin_payload)
            or os.environ.get("FRAGO_SESSION_ID", "").strip()
        )
        if not sid:
            with contextlib.suppress(Exception):
                from frago.session.async_dispatch import resolve_caller_session_id

                sid = resolve_caller_session_id() or ""
        if sid:
            with contextlib.suppress(Exception):
                emp_id = resolve_session_employee_id(sid) or ""
    if not emp_id:
        return

    # 跳过条件 2：仅按需读单个员工 JSON；不存在或已配置 role_type 则立即静默返回
    try:
        record = get_post(emp_id)
    except Exception:  # noqa: BLE001
        return
    if record is None or record.role_type in VALID_EMPLOYEE_ROLE_TYPES:
        return

    click.echo(_format_role_type_migration_guidance(record.member_post_id, record.title))
