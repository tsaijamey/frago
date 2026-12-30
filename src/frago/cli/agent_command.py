#!/usr/bin/env python3
"""
Frago Agent Command - Execute AI tasks in a resident tmux cli-agent session.

tmux 是唯一后端（spec 20260607 Phase 5）：每次调用开一个常驻 TUI 会话、投一轮、
按停机态退出。凭据经 ``new-session -e`` 注入会话环境。

Authentication strategy:
Based on ~/.frago/config.json configuration written by `frago init`:
1. auth_method == "official" → Use Claude CLI directly
2. auth_method == "custom" → Claude CLI uses env from ~/.claude/settings.json
3. ccr_enabled == True or --use-ccr → Use CCR proxy
"""

import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import uuid
from pathlib import Path
from typing import Any

import click

from frago.compat import prepare_command_for_windows

from .agent_friendly import AgentFriendlyCommand, AgentFriendlyGroup

# =============================================================================
# Configuration Loading
# =============================================================================

def get_frago_config_path() -> Path:
    """Get frago configuration file path"""
    return Path.home() / ".frago" / "config.json"


def load_frago_config() -> dict | None:
    """
    Load frago configuration

    Returns:
        Configuration dict, or None if not found or corrupted
    """
    config_path = get_frago_config_path()
    if not config_path.exists():
        return None

    try:
        with open(config_path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return None


# =============================================================================
# Utility Functions
# =============================================================================

def find_agent_cli(agent_type: str = "claude") -> str | None:
    """
    Find a cli-agent executable path (parameterized; delegates to compat).

    Returns:
        agent executable path, or None if not found
    """
    from frago.compat import find_agent_cli as _compat_find_agent_cli

    return _compat_find_agent_cli(agent_type)


def find_claude_cli() -> str | None:
    """Thin backward-compatible wrapper over find_agent_cli("claude")."""
    return find_agent_cli("claude")


def _find_profile(profile_name: str):
    """按名字或 id 找一条 profile；找不到打可读错误并非零退出。

    ``--use-profile`` 两者都收（名精确、id 也精确），这里只做这一件事——翻译到各家
    由 driver 负责，翻译到内核由 :func:`_resolve_profile_id` 负责。
    """
    from frago.init.profile_manager import load_profiles

    store = load_profiles()
    profile = next(
        (p for p in store.profiles if p.name == profile_name or p.id == profile_name),
        None,
    )
    if not profile:
        available = ", ".join(p.name for p in store.profiles) or "(none)"
        click.echo(
            f"Error: profile {profile_name!r} not found. Available: {available}",
            err=True,
        )
        sys.exit(1)
    return profile


def _resolve_profile_id(profile_name: str) -> str:
    """把一个 profile 名（或 id）翻成内核要的连接 id。

    内核按 **id** 取连接（``frago-core --as-profile <id>``），与 ``--use-profile``
    收的名字不是一回事：配方里写的是 ``火山-GLM5.3`` 这样的现名，内核只认 ``profiles.json``
    里的 ``id``。名字到 id 的翻译只有这一处。
    """
    return _find_profile(profile_name).id


def _resolve_profile_env(profile_name: str, agent_type: str) -> dict[str, str]:
    """把一个 profile 名（或 id）交给目标 agent 的 driver 翻成会话环境变量。

    翻译规则住在 driver 里（claude 产出 ``ANTHROPIC_*``，opencode 产出
    ``OPENCODE_CONFIG_CONTENT``），这里只负责按名字找到 profile 并派活。

    driver 没有实现 ``profile_env`` 时返回空字典——本轮照跑，NEVER 因此报错，**但会
    在 stderr 上说明这一句话没生效**。人明确要求跑在某个模型上、结果跑在另一个模型上，
    这件事必须当场看得见——静默吞掉会让他拿着一份不知道出自哪个模型的结果。profile
    缺这一家要的协议通道时（codex 只认 Responses），driver 抛 ValueError，这里停下。
    """
    profile = _find_profile(profile_name)
    return _profile_env_via_driver(profile, agent_type, label=f"--use-profile {profile_name!r}")


def _profile_env_via_driver(profile, agent_type: str, *, label: str) -> dict[str, str]:
    """把一条已找到的 profile 交给目标 agent 的 driver 翻成会话环境变量。

    ``label`` 是这句话在人眼里的出处（``--use-profile X`` 还是设置里绑给 worker 的那
    条连接）——翻译不生效时要指名道姓地说是哪一句没生效，否则人只知道结果不对、
    不知道该去改哪里。
    """
    from frago.agent_driver.driver import load_driver

    try:
        driver = load_driver(agent_type)
    except KeyError:
        # 这个 agent_type 没有 driver（内核就是这一类：它不挂 tmux，注册表里没有它）。
        # 与"driver 没实现 profile_env"同一条下坡路——说清这一句没生效，别抛 KeyError
        # 顶穿成一个契约外的 traceback。
        driver = None
    if driver is None or driver.profile_env is None:
        click.echo(
            f"[!] {agent_type} 不支持 frago profile：{label} 这一轮不生效，"
            f"会话跑在 {agent_type} 自己配置的模型上。",
            err=True,
        )
        return {}
    try:
        return driver.profile_env(profile)
    except ValueError as e:
        # 这条 profile 没有这一家要的协议通道（codex 要 Responses）。人点名要跑在它上面，
        # 退回 agent 自己的模型等于换了个模型答题，所以当场停下说清缺什么。
        click.echo(f"Error: {label} 用不到 {agent_type} 上：{e}", err=True)
        sys.exit(1)


def _worker_bound_connection(agent_type: str | None = None):
    """设置里绑给 worker 角色的那条连接，没绑（或绑的是官方订阅）时返回 None.

    绑定只在这里被读一次，且只作用于本次要开的这一场会话——它 NEVER 写进任何 agent
    的常驻配置，所以人自己敲 claude 起的会话不受影响。这正是 worker 与主 agent 的
    区别：主 agent 那条是写进配置的，worker 这条是每次开会话时现读的。
    """
    from frago.init.profile_manager import (
        KIND_OFFICIAL,
        WORKER_ROLE,
        resolve_worker_profile,
        role_connection,
    )

    connection = resolve_worker_profile(agent_type) if agent_type else role_connection(WORKER_ROLE)
    return None if connection.kind == KIND_OFFICIAL else connection


def _resolve_worker_agent_core(
    explicit_agent_type: str | None,
    worker_connection,
    *,
    use_profile: str | None = None,
    has_inline_creds: bool = False,
) -> tuple[str, object | None, str | None]:
    """决定本次 worker 会话实际使用的内核与绑定连接，返回 ``(agent_type, worker_connection, core_note)``。

    解析优先级（W1 > W2 > W3，次序出自本体层
    :func:`frago.ontology.projectors.project_role_kernel_decision`，本函数不另写一套）：

    1. **W1 显式点名**：``--agent-type``，或从 ``--session-id`` / ``--resume``
       已有会话识别出的内核。仅本轮有效，绝不改写全局配置。
    2. **W2 Worker 自己的默认**：设置页「默认 Worker」单设的那一家。
    3. **W2'（历史来源）**：worker 绑定连接自带内核名（``worker_connection.agent_type``，
       厂商 CLI 型连接的内核就是它本身）。只在 W2 没单设时顶上。
    4. **W3 跟随默认主 Agent**：以上都没有时落到设置页的「默认主 Agent」。

    **默认内核在本机跑不起来时，当场报错中断，绝不静默换核。** 从前这里是
    「统一降级回自带内核并在 stderr 亮明换核说明」——那条路让用户以为自己在用
    ``agy`` 跑批，实际跑在完全不同的模型与工具链上，且只在 stderr 留一句话。
    按产品口径，非交互式的后台派活 MUST 明确失败（退出码 3），把「哪一家没了、
    怎么修」说清楚；换不换是人的决定，不是这条命令替他做的。

    显式点名的那一路不做可用性拦截：那是人的选择，这一层只把可用性原样带出去。

    ``core_note`` 仍然返回，但**只在显式点名时可能非空**——默认那一路要么原样使用，
    要么抛 :class:`~frago.init.agent_core.AgentKernelUnavailable`，没有第三种结局。
    """
    from frago.init.agent_core import enforce_role_kernel, role_kernel_decision

    worker_slot = None
    try:
        from frago.init.config_manager import get_worker_agent_kernel

        worker_slot = get_worker_agent_kernel()
    except Exception:  # noqa: BLE001 — 读不动只是没有单设，落到跟随主 Agent
        worker_slot = None

    if worker_slot is None and worker_connection is not None:
        bound_core = str(getattr(worker_connection, "agent_type", "") or "").strip().lower()
        if bound_core:
            worker_slot = bound_core

    decision = role_kernel_decision(
        "worker", explicit_kernel=explicit_agent_type, worker_agent_kernel=worker_slot
    )
    resolved_core = enforce_role_kernel(decision)

    if explicit_agent_type:
        return explicit_agent_type, worker_connection, None

    if not use_profile and not has_inline_creds and resolved_core:
        # 按**实际要跑的那一家**重新取绑定连接：连接对象只属于它自己那一家，
        # 把别家的连接留在这里，等于把账号/端点配到了另一个工具链上。
        specific_conn = _worker_bound_connection(resolved_core)
        if specific_conn is not None:
            worker_connection = specific_conn
    return resolved_core, worker_connection, None


# 停机态 → 退出码契约（spec 20260607 Phase 7）。调用方 Agent 靠它判断下一步，
# NEVER 改动既有映射：ok 已答完；timeout 会话仍活可 `frago agent send` 续；
# needs_input 撞上认证墙/权限门/澄清门，须真人介入；error 是 driver/tmux 层失败。
_EXIT_CODES: dict[str, int] = {"ok": 0, "timeout": 1, "needs_input": 2, "error": 3}


def _emit_and_exit(
    *,
    status: str,
    text: str,
    session_id: str,
    tmux_name: str | None,
    duration_ms: int,
    human_note: str | None,
    json_out: bool,
    report_file: str | None = None,
    total_chars: int | None = None,
    truncated: bool = False,
    error_code: str | None = None,
) -> None:
    """发射一次停机结果并按契约退出。

    ``--json`` 时 stdout 只有那一个 JSON 对象，人类文案（含答案之外的一切提示）
    一律走 stderr，调用方直接 ``json.loads(stdout)`` 即可，无需解析人类文案。

    ``tmux_name`` 为 None 表示这一轮不在 tmux 里（内核后端没有 tmux 会话），payload 里
    照实写 ``null``——NEVER 编一个会话名出来。
    """
    exit_code = _EXIT_CODES[status]
    if json_out:
        effective_total = total_chars if total_chars is not None else len(text)
        payload: dict[str, Any] = {
            "status": status,
            "exit_code": exit_code,
            "session_id": session_id,
            "tmux_name": tmux_name,
            "text": text,
            "duration_ms": duration_ms,
            "total_chars": effective_total,
            "truncated": bool(truncated),
            "report_file": report_file,
        }
        if error_code is not None:
            payload["error_code"] = error_code
        click.echo(json.dumps(payload, ensure_ascii=False))
    elif text:
        click.echo(text)
    if human_note:
        click.echo(human_note, err=True)
    sys.exit(exit_code)


def _resolve_existing_worker_target(raw_sid: str) -> tuple[str, str | None, bool]:
    """若传入的 `raw_sid`（来自 `--resume` 或 `--session-id`）对应磁盘上已存在的会话，
    返回 `(真实续接编号, 所属agent_type, 是否为原生编号)`；若磁盘上尚无该会话记录，
    原样返回 `(raw_sid, None, False)`。
    """
    sid = (raw_sid or "").strip()
    if not sid:
        return raw_sid, None, False
    with contextlib.suppress(Exception):
        from frago.employee.store import frago_home
        from frago.session import (
            agy_store,
            codex_store,
            coreagent_store,
            opencode_store,
        )
        from frago.session import transcript_completion as tc

        if coreagent_store.find_session_file(sid) is not None:
            return sid, "coreagent", True
        if tc.locate_transcript(sid) is not None:
            return sid, "claude", True
        if codex_store.session_meta(sid) is not None:
            return sid, "codex", True
        bound_codex = codex_store.get_binding(sid)
        if bound_codex and codex_store.session_meta(bound_codex) is not None:
            return bound_codex, "codex", True
        if sid.startswith("ses_") and opencode_store.session_directory(sid) is not None:
            return sid, "opencode", True
        bound_oc = opencode_store.get_binding(sid)
        if bound_oc and opencode_store.session_directory(bound_oc) is not None:
            return bound_oc, "opencode", True
        if agy_store.has_conversation(sid):
            return sid, "agy", True
        bound_agy = agy_store.get_binding(sid)
        if bound_agy and agy_store.has_conversation(bound_agy):
            return bound_agy, "agy", True

        sessions_root = frago_home() / "sessions"
        if sessions_root.is_dir():
            for core in ("claude", "codex", "opencode", "agy", "coreagent"):
                if (sessions_root / core / sid).is_dir():
                    return sid, core, True
    return raw_sid, None, False


def _worker_child_id(sid: str, *, agent_type: str, native_session_id: bool) -> str | None:
    """这场 worker 在**清单上那一行的编号**；认不出来返回 None。

    编号怎么认只写在 :func:`frago.agent_driver.driver.listed_session_id` 那一处，这里不再
    抄一份。

    agy 不在这条路上记：它的编号由 agy driver 认领时当场记（那时绑定表还在、conversation
    id 才拿得到，见 :func:`frago.session.session_origin.record_attributed_dispatch`）。
    这里跑在会话已经收场之后，绑定表那时已经清了，查也查不到；再记一遍是同一条账写两次。
    """
    if agent_type == "agy":
        return None
    from frago.agent_driver.driver import listed_session_id

    return listed_session_id(agent_type, sid, native_session_id=native_session_id)


def _record_worker_launch(
    *,
    sid: str,
    agent_type: str,
    cwd: str,
    prompt_text: str,
    native_session_id: bool,
) -> None:
    """把这次派活记进账本，供左栏把 worker 折到派活的那一场下面。

    记的是**子会话在清单上那一行的编号**（见 :func:`_worker_child_id`），不是 frago 自己
    那个把手。这里认不出编号的那几家不记——它们由各自的 driver 在认领到编号的那一刻记。
    """
    with contextlib.suppress(Exception):
        child = _worker_child_id(sid, agent_type=agent_type, native_session_id=native_session_id)
        if child is None:
            return
        from frago.session.session_origin import record_dispatch

        record_dispatch(child, agent_type=agent_type, cwd=cwd, prompt_head=prompt_text)


def _start_cli_turn(
    sid: str,
    *,
    agent_kernel_id: str,
    origin: str,
) -> int | None:
    """Start or resume a turn in SessionOntologyService when writable (respecting test guard)."""
    clean_sid = str(sid or "").strip()
    if not clean_sid:
        return None
    with contextlib.suppress(Exception):
        from frago.session.service import get_default_session_service
        from frago.session.store import DEFAULT_SESSION_STORE_PATH

        onto_svc = get_default_session_service()
        if (
            onto_svc.store.store_path != DEFAULT_SESSION_STORE_PATH
            or not os.environ.get("PYTEST_CURRENT_TEST")
        ):
            existing = onto_svc.get_session(clean_sid)
            eff_origin = existing.origin if existing is not None else origin
            eff_kernel = existing.agent_kernel if existing is not None else agent_kernel_id
            updated = onto_svc.start_turn(
                clean_sid,
                agent_kernel_id=eff_kernel,
                origin=eff_origin,
            )
            return int(updated.turn_seq)
    return None


def _closeout_cli_turn(
    sid: str,
    *,
    turn_seq: int | None,
    status: str,
    error_text: str = "",
    agent_kernel_id: str = "claude",
    origin: str = "terminal",
) -> None:
    """Close out a CLI driver turn in SessionOntologyService before exiting."""
    clean_sid = str(sid or "").strip()
    if not clean_sid:
        return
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
                agent_kernel_id=agent_kernel_id,
                origin=origin,
                initial_state="running",
            )
            norm = str(status or "ok").strip().lower()
            target_state: str
            waiting_reason: str | None = None
            summary: str | None = None
            if norm == "needs_input":
                target_state = "awaiting_input"
                waiting_reason = "needs_input"
            elif norm in ("error", "timeout"):
                target_state = "error"
                summary = (
                    (error_text or f"CLI turn ended with status '{norm}'").strip()[:500]
                )
            else:
                target_state = "completed"

            eff_seq = int(turn_seq) if turn_seq is not None and turn_seq > 0 else (
                int(getattr(onto_svc.get_session(clean_sid), "turn_seq", 1) or 1)
            )
            onto_svc.complete_turn_if_current(
                clean_sid,
                turn_seq=eff_seq,
                target_state=target_state,
                waiting_reason=waiting_reason,
                summary=summary,
            )


def _run_tmux_driver(
    prompt_text: str,
    *,
    agent_type: str,
    session_id: str | None,
    cwd: str,
    timeout: int,
    quiet: bool,
    dry_run: bool,
    no_persist: bool = False,
    env: dict[str, str] | None = None,
    model: str | None = None,
    native_session_id: bool = False,
    json_out: bool = False,
    source: str = "terminal",
    tmux_target: str | None = None,
) -> None:
    """Drive a resident tmux TUI session via SessionLauncher (one turn).

    tmux 是唯一后端（spec 20260607 Phase 5，旧 headless 后端已整体退场）。无 warm pool：
    开新会话、投一轮、关闭。停机时按 ``_EXIT_CODES`` 退出。

    ``timeout<=0`` = 这一轮不设墙钟上限（缺省）。长任务不该被一个拍脑袋的秒数腰斩：
    到点判死时 worker 往往还在干活，主控却拿到一个 timeout 就散了，那一轮的产出既
    没交付也没人回收。停机仍由 agent 自己说了算——答完 / 需要真人 / 会话死掉。
    """
    from frago.agent_driver import SessionLauncher
    from frago.agent_driver.tmux_session import TmuxSendError, TmuxStartupError, tmux_name_for

    sid = session_id or str(uuid.uuid4())
    tmux_name = tmux_target or tmux_name_for(sid)
    onto_sid = _worker_child_id(sid, agent_type=agent_type, native_session_id=native_session_id) or sid
    default_origin = "worker" if source == "worker" else "terminal"
    if not dry_run and default_origin == "terminal":
        with contextlib.suppress(Exception):
            from frago.session.session_origin import parent_from_env

            if parent_from_env():
                default_origin = "worker"
    turn_seq: int | None = None
    if not dry_run:
        turn_seq = _start_cli_turn(
            onto_sid,
            agent_kernel_id=agent_type,
            origin=default_origin,
        )
    if not quiet:
        where = f" in {tmux_target}" if tmux_target else ""
        click.echo(f"[OK] tmux driver: agent={agent_type} session={sid}{where}", err=json_out)
    if dry_run:
        # 诊断用途，没真跑过任何一轮 → NEVER 伪造一份停机摘要，只报到 stderr 后正常退出。
        click.echo("[Dry Run] Skip actual execution", err=json_out)
        return

    run_env = dict(env) if env else {}
    run_env.setdefault("FRAGO_CONV_KEY", os.environ.get("FRAGO_CONV_KEY") or sid)
    from frago.channel_outbound_guard import propagate_locked_tenant_env

    propagate_locked_tenant_env(run_env, os.environ)

    from frago.session.report_offload import current_next_seq, extract_task_interval_report

    baseline_seq: int | None = 0 if session_id is None else current_next_seq(onto_sid)

    # 自有新会话（非借住别人的 tmux）才登记名册：一次性 worker 也该被 `frago agent ls`
    # 看见、按名字停掉。外壳进程被外部杀掉时 finally 不执行，名册里那条会留下——那正是
    # 我们要的：跑飞的孤儿仍可按名字收走（见 frago book agent-worker-driving）。
    own_session = tmux_target is None
    if own_session:
        from .drive_command import register_transient_worker

        register_transient_worker(
            name=sid, agent_type=agent_type, tmux_name=tmux_name, cwd=cwd
        )

    launcher = SessionLauncher()
    prev_sigterm = None
    sigterm_installed = False
    if (
        own_session
        and hasattr(signal, "SIGTERM")
        and threading.current_thread() is threading.main_thread()
    ):
        sig_state = {"closing": False}

        def _handle_sigterm(signum: int, _frame: Any) -> None:
            if sig_state["closing"]:
                return
            sig_state["closing"] = True
            raise SystemExit(128 + int(signum))

        with contextlib.suppress(ValueError, OSError):
            prev_sigterm = signal.getsignal(signal.SIGTERM)
            signal.signal(signal.SIGTERM, _handle_sigterm)
            sigterm_installed = True
    try:
        result = launcher.run(
            prompt_text,
            agent_type=agent_type,
            session_id=sid,
            cwd=cwd,
            env=run_env,
            model=model,
            native_session_id=native_session_id,
            timeout_s=float(timeout) if timeout > 0 else None,
            tmux_target=tmux_target,
            persist_turn=not no_persist,
            source=source,
        )
    except KeyError:
        note = f"Error: no driver registered for agent-type {agent_type!r}"
        _closeout_cli_turn(
            onto_sid,
            turn_seq=turn_seq,
            status="error",
            error_text=note,
            agent_kernel_id=agent_type,
            origin=default_origin,
        )
        _emit_and_exit(
            status="error", text="", session_id=sid, tmux_name=tmux_name,
            duration_ms=0, json_out=json_out,
            human_note=note,
        )
        return
    except FileNotFoundError:
        note = "Error: tmux not found. Please install tmux first."
        _closeout_cli_turn(
            onto_sid,
            turn_seq=turn_seq,
            status="error",
            error_text=note,
            agent_kernel_id=agent_type,
            origin=default_origin,
        )
        _emit_and_exit(
            status="error", text="", session_id=sid, tmux_name=tmux_name,
            duration_ms=0, json_out=json_out,
            human_note=note,
        )
        return
    except (TmuxStartupError, TmuxSendError) as exc:
        if isinstance(exc, TmuxSendError) and getattr(exc, "error_kind", None) not in {
            "startup_auth_or_trust_blocked",
            "session_record_missing",
            "startup_process_exited",
        }:
            from frago.ontology import classify_launch_failure_reason

            err_code = classify_launch_failure_reason(exc)
            note = f"Error: agent driver failed: {exc}"
            _closeout_cli_turn(
                onto_sid,
                turn_seq=turn_seq,
                status="error",
                error_text=note,
                agent_kernel_id=agent_type,
                origin=default_origin,
            )
            _emit_and_exit(
                status="error",
                text="",
                session_id=sid,
                tmux_name=tmux_name,
                duration_ms=0,
                json_out=json_out,
                human_note=note,
                error_code=err_code,
            )
            return
        # 放行裁决 D4（方案 3A）：经本体统一诊断，命中 Tier D 人工阻断（登录/信任/首启引导/配额/写锁/模态）
        # 返回 needs_input（退出码 2）与结构化 error_code；真实进程闪退/缺二进制/普通超时维持 error（退出码 3）。
        from frago.agent_driver.startup_readiness import diagnose_harness_startup_block
        from frago.ontology import (
            classify_launch_failure_reason,
            is_human_action_startup_failure,
            render_startup_failure_notice,
        )

        delivery_surface = "headless_worker" if default_origin == "worker" else "native_terminal"
        reason_code = classify_launch_failure_reason(exc)
        notice = render_startup_failure_notice(reason_code, surface=delivery_surface)
        needs_human = is_human_action_startup_failure(reason_code)
        with contextlib.suppress(Exception):
            diag = diagnose_harness_startup_block(
                agent_kernel_id=agent_type,
                delivery_surface=delivery_surface,
                pane_tail=str(getattr(exc, "tail", "") or ""),
                explicit_reason_code=getattr(exc, "reason_code", None),
                exc=exc,
            )
            reason_code = str(diag.get("reason_code") or reason_code)
            notice = str(diag.get("notice") or notice)
            needs_human = bool(diag.get("needs_human_action", needs_human))

        cli_status = "needs_input" if needs_human else "error"
        note = f"[!] ({reason_code}) {notice}"
        _closeout_cli_turn(
            onto_sid,
            turn_seq=turn_seq,
            status=cli_status,
            error_text=notice,
            agent_kernel_id=agent_type,
            origin=default_origin,
        )
        _emit_and_exit(
            status=cli_status,
            text=notice,
            session_id=sid,
            tmux_name=tmux_name,
            duration_ms=0,
            json_out=json_out,
            human_note=note,
            error_code=reason_code,
        )
        return
    except Exception as exc:
        # driver/tmux 层的任何其它失败同属 error=3。机器契约要求「必定落在四态之一」，
        # 故此处兜底，NEVER 让 traceback 顶穿成一个契约外的退出码。
        from frago.ontology import classify_launch_failure_reason

        err_code = classify_launch_failure_reason(exc)
        note = f"Error: agent driver failed: {exc}"
        _closeout_cli_turn(
            onto_sid,
            turn_seq=turn_seq,
            status="error",
            error_text=note,
            agent_kernel_id=agent_type,
            origin=default_origin,
        )
        _emit_and_exit(
            status="error", text="", session_id=sid, tmux_name=tmux_name,
            duration_ms=0, json_out=json_out,
            human_note=note,
            error_code=err_code,
        )
        return
    finally:
        if sigterm_installed and prev_sigterm is not None:
            with contextlib.suppress(ValueError, OSError):
                signal.signal(signal.SIGTERM, prev_sigterm)
        # launcher.run 无论正常返回还是抛错，会话都已在它的 finally 里关掉；此刻把名册里
        # 临时登记的那条抹掉，别让 `ls` 留下死条目。Shell 被 SIGKILL 时这一步不会执行，
        # 名册条目得以保留——孤儿因此仍可被 `stop` 收走。
        if own_session:
            from .drive_command import deregister_transient_worker

            deregister_transient_worker(sid)

    # 这一场确实起来了（哪怕这一轮超时或要人介入，会话本身是在的），记一笔它是谁
    # 派出去的。放在 run 之后：起都没起来的会话记进账本，只会让清单上多一行点不开的卡片。
    _record_worker_launch(
        sid=sid,
        agent_type=agent_type,
        cwd=cwd,
        prompt_text=prompt_text,
        native_session_id=native_session_id,
    )

    # 转录持久化已统一收口至 SessionLauncher.run(persist_turn=not no_persist, source=source)，
    # 此处直接读取唯一规范会话编号（canonical session id）对齐本体账本。
    resolved_sid = onto_sid
    with contextlib.suppress(Exception):
        from frago.agent_driver.driver import resolve_canonical_session_id

        canonical = (
            getattr(result, "canonical_session_id", None)
            or resolve_canonical_session_id(
                agent_type, sid, native_session_id=native_session_id
            )
        )
        if canonical:
            resolved_sid = canonical

    if resolved_sid != onto_sid:
        _closeout_cli_turn(
            onto_sid,
            turn_seq=turn_seq,
            status="ok",
            agent_kernel_id=agent_type,
            origin=default_origin,
        )
        resolved_seq = _start_cli_turn(
            resolved_sid,
            agent_kernel_id=agent_type,
            origin=default_origin,
        )
        _closeout_cli_turn(
            resolved_sid,
            turn_seq=resolved_seq,
            status=result.status,
            error_text=result.text,
            agent_kernel_id=agent_type,
            origin=default_origin,
        )
    else:
        _closeout_cli_turn(
            onto_sid,
            turn_seq=turn_seq,
            status=result.status,
            error_text=result.text,
            agent_kernel_id=agent_type,
            origin=default_origin,
        )

    report = extract_task_interval_report(
        resolved_sid,
        baseline_seq=baseline_seq,
        fallback_text=result.text,
        offload=True,
    )
    emitted_text = report.summary_text if report.truncated else report.full_text
    if not json_out and report.truncated and report.report_file:
        emitted_text = (
            f"{report.summary_text}\n\n"
            f"……（正文过长，总计 {report.total_chars} 字；完整交付报告：`{report.report_file}`，"
            f"分页无损读取：`frago session read {resolved_sid}`）"
        )

    notes = {
        "needs_input": "[!] Agent needs input (auth wall / permission / clarification)",
        "timeout": f"[!] Turn timed out after {timeout}s",
        "error": "[!] Agent driver reported an error",
    }
    result_reason = getattr(result, "reason_code", None)
    if result.status == "needs_input" and result_reason:
        from frago.ontology import render_startup_failure_notice

        delivery_surface = "headless_worker" if default_origin == "worker" else "native_terminal"
        notice = render_startup_failure_notice(result_reason, surface=delivery_surface)
        human_note = f"[!] ({result_reason}) {notice}"
    else:
        human_note = notes.get(result.status)
    _emit_and_exit(
        status=result.status,
        text=emitted_text,
        session_id=sid,
        tmux_name=tmux_name,
        duration_ms=result.duration_ms,
        human_note=human_note,
        json_out=json_out,
        report_file=report.report_file,
        total_chars=report.total_chars,
        truncated=report.truncated,
        error_code=result_reason,
    )


def _run_kernel(
    prompt_text: str,
    *,
    agent_type: str,
    session_id: str | None,
    cwd: str,
    timeout: int,
    quiet: bool,
    dry_run: bool,
    json_out: bool,
    profile_id: str | None,
    model: str | None,
    wire: str | None = None,
    endpoint: str | None = None,
    api_key: str | None = None,
    env: dict[str, str] | None,
) -> None:
    """把一轮交给 frago 自己的内核跑（不挂 tmux）。

    与 :func:`_run_tmux_driver` 共用同一份停机契约（``_EXIT_CODES`` 四态），区别只在后端：
    内核是"交一件事、跑完就退"的进程（见 :mod:`frago.agent_driver.kernel_backend`），
    没有 pane 可读、也没有可续的常驻会话，所以：

    - **不落 ``write_turn``。** 内核自己把这一轮写进 ``~/.frago/coreagent/sessions/``，
      会话清单与记录流读的就是那份（见 ``session.record_reader``）。会话子系统里也没有
      CoreAgent 这家的 adapter（``session.monitor._adapters`` 只有三家），再写一遍会落成
      一份对不上任何记录的影子。
    - **记账的编号原样用。** 内核这一场编号就是 frago 现发的（``core_`` 前缀），落盘的就是
      它，不需要像三家 CLI 那样再派生一次（见 :func:`_worker_child_id`）。不记的话，主会话
      派出去的内核 worker 在左栏一个都挂不上——它们全散在主干上。
    """
    from frago.agent_driver import kernel_backend

    sid = session_id or kernel_backend.new_session_id()
    default_origin = "terminal"
    if not dry_run:
        with contextlib.suppress(Exception):
            from frago.session.session_origin import parent_from_env

            if parent_from_env():
                default_origin = "worker"
    turn_seq: int | None = None
    if not dry_run:
        turn_seq = _start_cli_turn(
            sid,
            agent_kernel_id=agent_type,
            origin=default_origin,
        )
    if not quiet:
        click.echo(f"[OK] kernel driver: session={sid}", err=json_out)
    if dry_run:
        # 与 tmux 那条同一条规矩：没真跑过一轮就 NEVER 伪造一份停机摘要。
        click.echo("[Dry Run] Skip actual execution", err=json_out)
        return

    # 名册：内核 worker 没有 tmux 会话，登记的是**内核那个进程号**——`frago agent ls`
    # 据此判活、`stop` 据此收走（见 drive_command._is_alive）。外壳进程被外部杀掉时
    # finally 不执行，名册那条会留下——那正是我们要的：跑飞的孤儿仍可按名字收走。
    from .drive_command import deregister_transient_worker, register_transient_worker

    registered = False

    def _on_spawn(pid: int, tmux_name: str | None = None) -> None:
        nonlocal registered
        register_transient_worker(
            name=sid, agent_type=agent_type, tmux_name=tmux_name, cwd=cwd, pid=pid
        )
        registered = True
        # **记账在这一刻，不在跑完之后。** 内核 worker 可能跑上几分钟到几十分钟，账要等
        # 这一轮结束才写的话，它在左栏整段时间里都是一张散在主干上的卡片——人看到的正是
        # "父子关系不对"。这一刻这一场确实起来了：进程在，记录文件由内核自己写，左栏马上
        # 就会摆出它那一行。进程都没起来（Popen 抛错）时这个回调不会被叫，也就不会留下
        # 一张点不开的卡片——原先放在 run 之后想守的就是这一条，挪到这里同样守得住。
        _record_worker_launch(
            sid=sid,
            agent_type=agent_type,
            cwd=cwd,
            prompt_text=prompt_text,
            native_session_id=False,
        )

    run_env = dict(env) if env else {}
    run_env.setdefault("FRAGO_SESSION_ID", sid)
    run_env.setdefault("FRAGO_CONV_KEY", os.environ.get("FRAGO_CONV_KEY") or sid)
    from frago.channel_outbound_guard import propagate_locked_tenant_env

    propagate_locked_tenant_env(run_env, os.environ)

    from frago.session.report_offload import current_next_seq, extract_task_interval_report

    baseline_seq: int | None = 0 if session_id is None else current_next_seq(sid)

    try:
        turn = kernel_backend.run_turn(
            prompt_text,
            session_id=sid,
            cwd=cwd,
            profile_id=profile_id,
            model=model,
            wire=wire,
            endpoint=endpoint,
            api_key=api_key,
            timeout_s=float(timeout) if timeout > 0 else None,
            env=run_env,
            on_spawn=_on_spawn,
        )
    except Exception as exc:
        _closeout_cli_turn(
            sid,
            turn_seq=turn_seq,
            status="error",
            error_text=str(exc),
            agent_kernel_id=agent_type,
            origin=default_origin,
        )
        raise
    finally:
        # run_turn 无论正常返回还是抛错，内核进程都已收场；此刻把名册里临时登记的那条
        # 抹掉，别让 `ls` 留下死条目。
        if registered:
            deregister_transient_worker(sid)

    _closeout_cli_turn(
        sid,
        turn_seq=turn_seq,
        status=turn.status,
        error_text=turn.text,
        agent_kernel_id=agent_type,
        origin=default_origin,
    )

    # 记账不在这里——已经挪到 `_on_spawn`，进程起来的那一刻就写（见那里的注释）。放在这
    # 里的话，账要等整轮跑完才落，worker 在跑的这几分钟里在左栏是一张散在主干上的卡片。

    report = extract_task_interval_report(
        sid,
        baseline_seq=baseline_seq,
        fallback_text=turn.text,
        offload=True,
    )
    emitted_text = report.summary_text if report.truncated else report.full_text
    if not json_out and report.truncated and report.report_file:
        emitted_text = (
            f"{report.summary_text}\n\n"
            f"……（正文过长，总计 {report.total_chars} 字；完整交付报告：`{report.report_file}`，"
            f"分页无损读取：`frago session read {sid}`）"
        )

    notes = {
        "needs_input": f"[!] CoreAgent 要人介入（认证墙 / 连接没配好）：{turn.text[:300]}",
        "timeout": f"[!] Turn timed out after {timeout}s",
        "error": f"[!] CoreAgent 那一轮没跑成：{turn.text[:300]}",
    }
    _emit_and_exit(
        status=turn.status,
        text=emitted_text,
        session_id=sid,
        tmux_name=getattr(turn, "tmux_name", None),
        duration_ms=turn.duration_ms,
        human_note=notes.get(turn.status),
        json_out=json_out,
        report_file=report.report_file,
        total_chars=report.total_chars,
        truncated=report.truncated,
        error_code=getattr(turn, "reason_code", None),
    )


def _run_worker_turn_sync(
    prompt_text: str,
    *,
    agent_type: str,
    session_id: str | None,
    native_session_id: bool,
    cwd: str,
    timeout: int,
    model: str | None = None,
    profile_id: str | None = None,
    env_list: list[str] | None = None,
    caller_session_id: str | None = None,
) -> tuple[str, str, str]:
    """供后台异步派发 watcher 调用的同步单轮 Worker 执行器，返回 `(real_session_id, status, text)`。"""
    from frago.employee.service import check_execution_role_worker_dispatch_guard

    # Top-3 Root Cause 3 identity fix: inside a detached async-dispatch watcher child,
    # sanitize_child_env() sets FRAGO_SESSION_ID to the TARGET session (not the caller).
    # Calling parameterless check_execution_role_worker_dispatch_guard() would misidentify
    # the target as the caller! Only guard against explicit caller_session_id (or when
    # invoked outside FRAGO_ASYNC_DISPATCH_CHILD).
    is_dispatch_child = os.environ.get("FRAGO_ASYNC_DISPATCH_CHILD") == "1"
    if caller_session_id:
        check_execution_role_worker_dispatch_guard(caller_session_id)
    elif not is_dispatch_child:
        check_execution_role_worker_dispatch_guard()

    from frago.agent_driver.driver import resolve_canonical_session_id, runs_on_kernel

    run_env: dict[str, str] = {}
    for item in env_list or []:
        if "=" in item:
            k, v = item.split("=", 1)
            run_env[k] = v
    run_env.setdefault("FRAGO_AGENT_ROLE", "worker")
    for inherit_key in (
        "FRAGO_SESSION_ORIGIN",
        "FRAGO_UNATTENDED",
        "FRAGO_STOP_CHECK",
        "FRAGO_REVIEW",
    ):
        inherit_val = os.environ.get(inherit_key)
        if inherit_val is not None and inherit_val.strip():
            run_env.setdefault(inherit_key, inherit_val.strip())
    effective_timeout = float(timeout) if timeout and timeout > 0 else None

    if runs_on_kernel(agent_type):
        from frago.agent_driver import kernel_backend

        from .drive_command import deregister_transient_worker, register_transient_worker

        sid = session_id or kernel_backend.new_session_id()
        run_env["FRAGO_SESSION_ID"] = sid
        registered = False

        def _on_spawn_worker(pid: int, tmux_name: str | None = None) -> None:
            nonlocal registered
            register_transient_worker(
                name=sid, agent_type=agent_type, tmux_name=tmux_name, cwd=cwd, pid=pid
            )
            registered = True

        kernel_pid = (
            None
            if (profile_id or "").strip().lower() in ("", "official")
            else profile_id
        )
        try:
            turn = kernel_backend.run_turn(
                prompt_text,
                session_id=sid,
                cwd=cwd,
                profile_id=kernel_pid,
                model=model,
                timeout_s=effective_timeout,
                env=run_env,
                on_spawn=_on_spawn_worker,
            )
        finally:
            if registered:
                deregister_transient_worker(sid)
        return sid, str(turn.status or "ok"), str(turn.text or "").strip()

    from frago.agent_driver import SessionLauncher
    from frago.agent_driver.tmux_session import TmuxSendError, TmuxStartupError, tmux_name_for

    from .drive_command import deregister_transient_worker, register_transient_worker

    sid = session_id or str(uuid.uuid4())
    native_flag = bool(native_session_id or (session_id and agent_type == "claude"))
    tmux_name = tmux_name_for(sid)
    register_transient_worker(
        name=sid, agent_type=agent_type, tmux_name=tmux_name, cwd=cwd
    )
    persist_source = (
        run_env.get("FRAGO_SESSION_ORIGIN", "").strip().lower() or "terminal"
    )
    try:
        res = SessionLauncher().run(
            prompt_text,
            agent_type=agent_type,
            session_id=sid,
            native_session_id=native_flag,
            cwd=cwd,
            env=run_env,
            model=model,
            timeout_s=effective_timeout,
            persist_turn=True,
            source=persist_source,
        )
    except (TmuxStartupError, TmuxSendError) as exc:
        if isinstance(exc, TmuxSendError) and getattr(exc, "error_kind", None) not in {
            "startup_auth_or_trust_blocked",
            "session_record_missing",
            "startup_process_exited",
        }:
            raise
        from frago.agent_driver.startup_readiness import diagnose_harness_startup_block
        from frago.ontology import (
            classify_launch_failure_reason,
            is_human_action_startup_failure,
            render_startup_failure_notice,
        )

        reason_code = classify_launch_failure_reason(exc)
        notice = render_startup_failure_notice(reason_code, surface="headless_worker")
        needs_human = is_human_action_startup_failure(reason_code)
        with contextlib.suppress(Exception):
            diag = diagnose_harness_startup_block(
                agent_kernel_id=agent_type,
                delivery_surface="headless_worker",
                pane_tail=str(getattr(exc, "tail", "") or ""),
                explicit_reason_code=getattr(exc, "reason_code", None),
                exc=exc,
            )
            reason_code = str(diag.get("reason_code") or reason_code)
            notice = str(diag.get("notice") or notice)
            needs_human = bool(diag.get("needs_human_action", needs_human))
        worker_status = "needs_input" if needs_human else "error"
        return sid, worker_status, f"({reason_code}) {notice}"
    finally:
        deregister_transient_worker(sid)

    real_sid = (
        getattr(res, "canonical_session_id", None)
        or resolve_canonical_session_id(
            agent_type, sid, native_session_id=native_flag
        )
    )
    res_status = str(res.status or "ok")
    res_reason = getattr(res, "reason_code", None)
    res_text = str(res.text or "").strip()
    if res_status == "needs_input" and res_reason:
        from frago.ontology import (
            is_human_action_startup_failure,
            render_startup_failure_notice,
        )

        if is_human_action_startup_failure(res_reason):
            notice = render_startup_failure_notice(res_reason, surface="headless_worker")
            return real_sid, "needs_input", f"({res_reason}) {notice}"
    return real_sid, res_status, res_text


def check_ccr_auth() -> tuple[bool, dict | None]:
    """
    Check CCR (Claude Code Router) configuration

    CCR works by setting ANTHROPIC_BASE_URL to point to local proxy

    Returns:
        (is_available, config_info)
    """
    # Check if ccr command exists
    ccr_path = shutil.which("ccr")
    if not ccr_path:
        return False, None

    # Check configuration file
    config_path = Path.home() / ".claude-code-router" / "config.json"
    if not config_path.exists():
        return False, {"error": "CCR config file not found"}

    try:
        with open(config_path) as f:
            config = json.load(f)

        # Check if Provider is configured
        providers = config.get("Providers", [])
        if not providers:
            return False, {"error": "No providers configured in CCR"}

        # Check CCR service status
        try:
            result = subprocess.run(
                prepare_command_for_windows(["ccr", "status"]),
                capture_output=True,
                text=True,
                encoding='utf-8',
                timeout=5
            )
            is_running = "Running" in result.stdout and "Not Running" not in result.stdout
        except (subprocess.TimeoutExpired, FileNotFoundError):
            is_running = False

        return True, {
            "type": "ccr",
            "config_path": str(config_path),
            "providers": [p.get("name") for p in providers],
            "default_route": config.get("Router", {}).get("default", "unknown"),
            "is_running": is_running,
            "host": config.get("HOST", "127.0.0.1"),
            "port": config.get("PORT", 3456),
        }
    except (OSError, json.JSONDecodeError) as e:
        return False, {"error": f"Failed to read CCR config: {e}"}


def should_use_ccr(config: dict | None, force_ccr: bool = False) -> tuple[bool, dict | None]:
    """
    Determine whether to use CCR

    Args:
        config: frago configuration
        force_ccr: Whether to force using CCR (--use-ccr flag)

    Returns:
        (use CCR, CCR config info)
    """
    # Force using CCR
    if force_ccr:
        ok, info = check_ccr_auth()
        return ok, info

    # Determine based on configuration
    if config and config.get("ccr_enabled"):
        ok, info = check_ccr_auth()
        return ok, info

    return False, None



# =============================================================================
# CLI Commands
# =============================================================================

# 动词名 → frago agent 的常驻会话子命令（实现在 drive_command）及身份自查子命令。
_AGENT_SUBCOMMANDS = frozenset({"start", "send", "peek", "ls", "stop", "attach", "self", "whoami", "list-types"})
# 常见子命令误写拦截名单（#124 + PM-RELEASE-20261224-AGENT-STATUS-RECURSION-1）：
# 在无 --prompt-file / --resume 时覆盖单词、带开关、两词与实体 ID 形态，防止误派空转 Worker。
_AGENT_TYPO_SUBCOMMANDS = frozenset({
    "status", "list", "ls", "ps", "help", "stop", "kill",
    "logs", "cancel", "info", "show", "version",
})
# Frago 会话 / 派发 / 定时任务 / 认领把手等实体 ID 形态（C2 规则 4）
_AGENT_ENTITY_ID_RE = re.compile(
    r"^(?:"
    r"core_[A-Za-z0-9_-]+"
    r"|disp-[A-Za-z0-9_-]+"
    r"|sch_[A-Za-z0-9_-]+"
    r"|ses_[A-Za-z0-9_-]+"
    r"|webui-[A-Za-z0-9_-]+"
    r"|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
    r"|[0-9a-fA-F]{8,}"
    r")$"
)
# 隐藏的默认命令名：承载原 `frago agent <prompt> [options]` 全部逻辑。
_DEFAULT_RUN_CMD = "__run__"


class AgentGroup(AgentFriendlyGroup):
    """``frago agent`` 命令组，向后兼容裸调用。

    历史上 ``frago agent`` 是单个 command，到处以
    ``frago agent "<prompt>" [--options]`` 或 ``frago agent --source web
    --prompt-file ...``（PA 路径，选项在前、无位置 prompt）的形式被调用。改成 group
    后，只有当第一个 token 明确是 start/send/peek/ls/stop（或 --help）时才走子命令分发；
    其余一切（选项开头、裸 prompt、空参）原样转交隐藏的默认命令，保证旧用法零破坏。
    """

    def _run_option_sets(self) -> tuple[frozenset[str], frozenset[str]]:
        """按 `_DEFAULT_RUN_CMD` 真实 Click 选项表区分无值开关与带值选项，避免前置选项绕过。"""
        run_cmd = self.commands.get(_DEFAULT_RUN_CMD)
        flag_opts: set[str] = {"--help", "-h"}
        value_opts: set[str] = set()
        if run_cmd is not None:
            for param in run_cmd.params:
                if isinstance(param, click.Option):
                    bucket = flag_opts if param.is_flag else value_opts
                    bucket.update(param.opts)
                    bucket.update(param.secondary_opts)
        return frozenset(flag_opts), frozenset(value_opts)

    def _extract_positionals_for_typo_guard(
        self, args: list[str]
    ) -> tuple[bool, list[tuple[int, str]]]:
        """剥离 `agent_run` 已知选项（含前置与交错选项），返回 `(has_explicit_input, positionals)`。"""
        flag_opts, value_opts = self._run_option_sets()
        has_explicit_input = False
        positionals: list[tuple[int, str]] = []
        i = 0
        after_double_dash = False
        while i < len(args):
            tok = args[i]
            if after_double_dash:
                positionals.append((i, tok))
                i += 1
                continue
            if tok == "--":
                after_double_dash = True
                i += 1
                continue
            if (
                tok == "--prompt-file"
                or tok.startswith("--prompt-file=")
                or tok == "--resume"
                or tok.startswith("--resume=")
            ):
                has_explicit_input = True
            if tok in value_opts:
                i += 2
                continue
            if tok.startswith("-"):
                opt_head = tok.split("=", 1)[0]
                if opt_head in value_opts or tok in flag_opts:
                    i += 1
                    continue
                # 未知选项（例如误敲的 `--limit`、`--all`）不作为位置词吞掉，保留给紧邻开关规则判断
                i += 1
                continue
            positionals.append((i, tok))
            i += 1
        return has_explicit_input, positionals

    def parse_args(self, ctx, args):
        if args and (args[0] in _AGENT_SUBCOMMANDS or args[0] in ("--help", "-h")):
            return super().parse_args(ctx, args)
        # PM-RELEASE-20261204-AGENT-CLI-TYPO-GUARD-1（#124）+
        # PM-RELEASE-20261224-AGENT-STATUS-RECURSION-1（C2）：
        # 先按 `agent_run` 已知选项表剥离前置/交错选项再提取位置参数，覆盖：
        # 1) 单位置词（`frago agent status` / `frago agent --json status`）；
        # 2) 首位置词紧跟 `-` 开关（`frago agent list --limit 10` / `frago agent "list --limit 10 --all"`）；
        # 3) 两词 `<typo> <target>`（`frago agent status core_xxx` / `frago agent "status core_xxx"`）；
        # 4) 3 词及以上但第 2 词呈 Frago 实体 ID 形态（`core_*`/`ses_*`/`webui-*`/`disp-*`/`sch_*`/UUID/8+ hex）。
        has_explicit_input, positionals = self._extract_positionals_for_typo_guard(args)
        if not has_explicit_input and positionals:
            first_idx, first_pos = positionals[0]
            tokens = [word for _, pos in positionals for word in pos.split()]
            if tokens and tokens[0].lower() in (_AGENT_TYPO_SUBCOMMANDS | _AGENT_SUBCOMMANDS):
                first_pos_is_single_word = len(first_pos.split()) == 1
                next_arg_is_flag = (
                    first_pos_is_single_word
                    and first_idx + 1 < len(args)
                    and args[first_idx + 1].startswith("-")
                )
                second_token_is_flag = len(tokens) >= 2 and tokens[1].startswith("-")
                second_token_is_entity_id = len(tokens) >= 2 and bool(
                    _AGENT_ENTITY_ID_RE.match(tokens[1])
                )
                if (
                    len(tokens) == 1
                    or next_arg_is_flag
                    or second_token_is_flag
                    or len(tokens) == 2
                    or second_token_is_entity_id
                ):
                    bad = tokens[0]
                    raise click.UsageError(
                        f"未知子命令 '{bad}'（已拦截，未派出后台 Worker）。\n"
                        f"合法子命令：{', '.join(sorted(_AGENT_SUBCOMMANDS))}；\n"
                        "只读查状态/查看会话请用：`frago session list`、`frago session show <id>`、"
                        "`frago agent ls`、`frago agent peek <name>`。\n"
                        "若您确实要将该内容作为任务提示词执行，请使用 `--prompt-file` 传入或写明完整任务句子。",
                        ctx=ctx,
                    )
        # 旧的裸 prompt / 选项在前 / 空参 → 默认命令，参数原样透传。
        return super().parse_args(ctx, [_DEFAULT_RUN_CMD, *args])


@click.group("agent", cls=AgentGroup, invoke_without_command=True)
def agent() -> None:
    """
    Intelligent Agent: Execute tasks via a cli-agent session.

    \b
    Bare-prompt usage (unchanged, backward compatible):
      frago agent Help me find Python jobs on Upwork
      frago agent "fix the login bug" --model sonnet
      frago agent --source web --prompt-file task.txt
      frago agent "summarize this" --json      # machine-readable shutdown summary

    \b
    Resident tmux-session & self-inspection subcommands:
      frago agent self [--signature | --name | --json]
      frago agent start <agent_type> [--name NAME]
      frago agent send <name> "<prompt>"
      frago agent peek <name>
      frago agent ls
      frago agent stop <name>
    """


@agent.command(_DEFAULT_RUN_CMD, cls=AgentFriendlyCommand, hidden=True)
@click.argument("prompt", nargs=-1, required=False)
@click.option(
    "--prompt-file",
    type=click.File('r', encoding='utf-8'),
    default=None,
    help="Read prompt from file (use '-' for stdin)"
)
@click.option(
    "--model",
    type=str,
    default=None,
    help="Specify model (sonnet, opus, haiku or full model name)"
)
@click.option(
    "--timeout",
    type=int,
    default=0,
    help="Wall-clock cap for this turn, in seconds. Default 0 = no cap: wait until "
         "the turn actually finishes (or the agent needs a human, or the session dies). "
         "Pass a positive number only if you want the turn cut off at that mark."
)
@click.option(
    "--use-ccr",
    is_flag=True,
    help="Force using CCR (Claude Code Router)"
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Only show command that would be executed, don't actually run"
)
@click.option(
    "--quiet", "-q",
    is_flag=True,
    help="Quiet mode, don't show real-time monitoring status"
)
@click.option(
    "--no-monitor",
    is_flag=True,
    help="Disable session monitoring (don't record session data)"
)
@click.option(
    "--json", "json_out",
    is_flag=True,
    help="Emit a machine-readable shutdown summary on stdout (status / exit_code / "
         "session_id / tmux_name / text / duration_ms). Human notes go to stderr."
)
@click.option(
    "--yes", "-y",
    is_flag=True,
    hidden=True,
    help="DEPRECATED no-op, accepted and ignored. It only ever answered the "
         "permission gate of the retired headless backend."
)
@click.option(
    "--source",
    type=click.Choice(["terminal", "web"], case_sensitive=False),
    default="terminal",
    help="Session source (terminal or web) for tracking origin"
)
@click.option(
    "--session-id",
    type=str,
    default=None,
    help="Use specified UUID as Claude Code session ID (for Executor traceability)"
)
@click.option(
    "--resume",
    "resume_session_id",
    type=str,
    default=None,
    help="Resume an existing Claude Code session by UUID (uses claude --resume internally)."
)
@click.option(
    "--endpoint",
    type=str,
    default=None,
    help="Override endpoint URL (ANTHROPIC_BASE_URL), takes precedence over profile/CCR"
)
@click.option(
    "--api-key",
    type=str,
    default=None,
    help="Override API key (ANTHROPIC_AUTH_TOKEN), takes precedence over profile/CCR"
)
@click.option(
    "--use-profile",
    "--profile",
    "use_profile",
    type=str,
    default=None,
    help="Run with 'official' subscription or a saved API profile (by profile name or id). "
         "Injected into the session env; --endpoint/--api-key still override it."
)
@click.option(
    "--wire",
    "--protocol",
    "wire",
    type=click.Choice(["anthropic", "openai"], case_sensitive=False),
    default=None,
    help="Select the API wire protocol for CoreAgent (anthropic -> /v1/messages, "
         "openai -> /v1/chat/completions)."
)
@click.option(
    "--agent-type",
    "--harness",
    "agent_type",
    type=str,
    default=None,
    help="Run this one turn on a specific AgentKernel (agy / codex / opencode / coreagent). "
         "Omit to use the configured default."
)
@click.option(
    "--vision",
    "requires_vision",
    is_flag=True,
    help="Task requires image/vision input; blocks pure-text models before launch."
)
@click.option(
    "--tmux-target",
    type=str,
    default=None,
    help="Run the agent inside this EXISTING tmux session instead of a fresh one "
         "(e.g. frago-stage, the virtual desktop's terminal, so a person can watch it "
         "work). The session must be showing an idle shell. When the turn ends the "
         "agent is asked to quit; the session itself is never killed."
)
@click.option(
    "--wait",
    "wait_for_answer",
    is_flag=True,
    help="Synchronously wait for the worker turn to finish before returning."
)
@click.option(
    "--async",
    "force_async",
    is_flag=True,
    help="Non-blocking async dispatch: return [dispatched] immediately and deliver the "
         "final worker output back into the caller session stream."
)
@click.option(
    "--callback-session",
    "callback_session_id",
    type=str,
    default=None,
    help="Explicit caller session ID to receive the async completion callback."
)
def agent_run(
    prompt: tuple,
    prompt_file,
    model: str | None,
    timeout: int,
    use_ccr: bool,
    dry_run: bool,
    quiet: bool,
    no_monitor: bool,
    json_out: bool,
    yes: bool,  # noqa: ARG001 — deprecated no-op, accepted so legacy callers don't break
    source: str,
    session_id: str | None,
    resume_session_id: str | None,
    endpoint: str | None,
    api_key: str | None,
    use_profile: str | None,
    wire: str | None,
    agent_type: str | None,
    requires_vision: bool = False,
    tmux_target: str | None = None,
    wait_for_answer: bool = False,
    force_async: bool = False,
    callback_session_id: str | None = None,
):
    """
    Intelligent Agent: Execute one task turn in a resident tmux cli-agent session.

    \b
    Examples:
      frago agent Help me find Python jobs on Upwork
      frago agent "fix the login bug" --model sonnet
      frago agent "summarize this" --json
      frago agent "quick check" --timeout 300   # opt into a wall-clock cap

    \b
    A turn has no time cap by default — it runs until the agent is done, needs a
    human, or its session dies. `--timeout N` opts into cutting it off at N seconds.

    \b
    Exit codes (also reported as "status" under --json):
      0 ok           answered; the answer is on stdout
      1 timeout      only with an explicit --timeout: the cap fired; session still
                     alive, continue with `frago agent send`
      2 needs_input  auth wall / permission gate / clarification — needs a human
      3 error        driver or tmux layer failed

    \b
    Available models (--model):
      sonnet, opus, haiku or full model name

    \b
    Note: this command always launches the cli-agent with --dangerously-skip-permissions
    (hardcoded in each driver's launch_command); there is no CLI switch to restore the
    permission gate.
    """
    # Determine prompt source: --prompt-file has priority, otherwise use command line arguments
    if prompt_file:
        prompt_text = prompt_file.read().strip()
    elif prompt:
        prompt_text = " ".join(prompt)
    else:
        click.echo("Error: Please provide prompt (command line argument or --prompt-file)", err=True)
        sys.exit(1)

    if not prompt_text:
        click.echo("Error: prompt cannot be empty", err=True)
        sys.exit(1)

    # 执行职能与角色递归技术性否决（PM-RELEASE-20261202-EMPLOYEE-ROLE-TYPE-1 +
    # PM-RELEASE-20261224-AGENT-STATUS-RECURSION-1）：
    # 置于 --resume 解析之前，全量覆盖新开、--resume、--wait/--async、--prompt-file 与 CoreAgent/tmux 模式。
    from frago.employee.service import (
        CloneRecursionForbiddenError,
        ExecutionRoleDispatchForbiddenError,
        WorkerRecursionForbiddenError,
        check_execution_role_worker_dispatch_guard,
    )

    try:
        check_execution_role_worker_dispatch_guard(callback_session_id, action="frago agent")
    except (
        WorkerRecursionForbiddenError,
        CloneRecursionForbiddenError,
        ExecutionRoleDispatchForbiddenError,
    ) as exc:
        if json_out:
            click.echo(json.dumps(exc.to_json_payload(), ensure_ascii=False))
        else:
            click.echo(exc.message, err=True)
        sys.exit(_EXIT_CODES["error"])

    # --session-id / --resume 互斥：一个是让 driver 派生的 frago 侧标识，一个是原样
    # 续接的 agent 真实会话 id，同时给出无法判定该走哪条。
    if session_id and resume_session_id:
        click.echo("Error: --session-id and --resume are mutually exclusive", err=True)
        raise click.Abort()

    # 显式指定代码层临时禁用的底座（如 claude）立即 Fail-Fast 退出码 2
    from frago.ontology.runtime import is_kernel_disabled

    if agent_type and is_kernel_disabled(agent_type):
        click.echo(
            f"Error: {agent_type} 当前已临时禁用，请改用其他活跃底座（agy / codex / opencode / coreagent）。",
            err=True,
        )
        sys.exit(2)

    target_sid = resume_session_id or session_id
    detected_agent_type: str | None = None
    existing_native = False
    if target_sid:
        target_sid, detected_agent_type, existing_native = _resolve_existing_worker_target(
            target_sid
        )
        # Top-3 Root Cause 3 pre-submit hard block: NEVER allow generic worker/resume
        # to hijack an employee-owned session (block BEFORE creating disp-* or watcher).
        from frago.session.async_dispatch import (
            EmployeeSessionWorkerResumeForbiddenError,
            validate_worker_resume_target_boundary,
        )

        try:
            validate_worker_resume_target_boundary(
                target_sid,
                caller_session_id=callback_session_id,
                mode="resume" if resume_session_id else "session_id",
            )
        except EmployeeSessionWorkerResumeForbiddenError as exc:
            if json_out:
                click.echo(json.dumps(exc.to_json_payload(), ensure_ascii=False))
            else:
                click.echo(exc.message, err=True)
            sys.exit(_EXIT_CODES["error"])

        if not agent_type and detected_agent_type:
            agent_type = detected_agent_type
        if agent_type and is_kernel_disabled(agent_type):
            click.echo(
                f"Error: {agent_type} 当前已临时禁用，历史会话仅支持只读查阅，无法续聊。",
                err=True,
            )
            sys.exit(2)

    # 显式 --use-profile 是"这一轮跑哪条连接"，没给就看设置里绑给 worker 的那一条。
    # 若调用方显式传了内联密钥（--api-key 或 FRAGO_KERNEL_API_KEY），则直接按内联连接跑，
    # 不读全局 profiles.json（供配方沙箱 each-their-own 多租户私有密钥零落盘直连）。
    has_inline_creds = bool(
        (api_key and api_key.strip())
        or os.environ.get("FRAGO_KERNEL_API_KEY", "").strip()
    )
    worker_connection = (
        None if (use_profile or has_inline_creds) else _worker_bound_connection(agent_type)
    )

    # --agent-type 是"这一次破例用谁"；其次是设置里的「默认 Worker」；再其次是 worker
    # 那条连接自带的内核（厂商 CLI 型连接的内核就是它本身）；最后跟随「默认主 Agent」。
    #
    # 默认那一家本机跑不起来时**当场失败**（退出码 3），不静默换核：后台派活没有人
    # 当场看见警示条，悄悄换一家等于让人以为在用 X 跑批、实际跑在完全不同的工具链上。
    from frago.init.agent_core import AgentKernelUnavailable

    try:
        agent_type, worker_connection, core_note = _resolve_worker_agent_core(
            agent_type,
            worker_connection,
            use_profile=use_profile,
            has_inline_creds=has_inline_creds,
        )
    except AgentKernelUnavailable as exc:
        click.echo(f"Error: {exc}", err=True)
        click.echo(
            "换一家内核是人的决定：去设置页的「默认 Worker」改选一家本机可用的，"
            "或本次用 --agent-type 显式指定。",
            err=True,
        )
        sys.exit(_EXIT_CODES["error"])
    if core_note:
        click.echo(f"[!] {core_note}", err=True)

    from frago.agent_driver.driver import runs_on_kernel

    on_kernel = runs_on_kernel(agent_type)
    if (
        on_kernel
        and existing_native
        and target_sid
        and not use_profile
        and not has_inline_creds
    ):
        with contextlib.suppress(Exception):
            from frago.init.profile_manager import get_profile
            from frago.session import coreagent_store

            persisted_pid = coreagent_store.read_session_profile_id(target_sid)
            if persisted_pid:
                persisted_conn = get_profile(persisted_pid)
                if persisted_conn is not None and persisted_conn.api_key:
                    worker_connection = persisted_conn

    # 会话 env 的优先级：CCR < profile < CLI(--endpoint/--api-key/--model)。
    # 全部经 new-session -e 注入 tmux 会话。
    tmux_env: dict[str, str] = {}
    use_ccr_mode, ccr_info = should_use_ccr(load_frago_config(), use_ccr)
    if use_ccr_mode:
        if not ccr_info:
            click.echo("Error: Invalid CCR configuration", err=True)
            sys.exit(1)
        host = ccr_info.get("host", "127.0.0.1")
        port = ccr_info.get("port", 3456)
        tmux_env.update({
            "ANTHROPIC_AUTH_TOKEN": "test",
            "ANTHROPIC_BASE_URL": f"http://{host}:{port}",
            "NO_PROXY": "127.0.0.1",
            "DISABLE_TELEMETRY": "true",
        })
        if not ccr_info.get("is_running"):
            if not quiet:
                click.echo("Starting CCR service...", err=json_out)
            subprocess.run(prepare_command_for_windows(["ccr", "start"]), capture_output=True)
        if not quiet:
            click.echo(f"[OK] Using CCR: http://{host}:{port}", err=json_out)

    # 公共会话级路由防呆（支持 --profile official / 按名匹配 / 通道校验 / --vision 纯文本防呆）
    routing_plan: dict[str, object] | None = None
    if (use_profile or requires_vision) and not has_inline_creds:
        from frago.employee.service import CloneRoutingError, resolve_and_validate_session_routing
        from frago.init.profile_manager import WORKER_ROLE

        try:
            routing_plan = resolve_and_validate_session_routing(
                target_harness=agent_type,
                requested_profile=use_profile,
                explicit_model=model,
                requires_vision=requires_vision,
                default_role=WORKER_ROLE,
            )
        except CloneRoutingError as exc:
            if json_out:
                click.echo(json.dumps(exc.to_json_payload(), ensure_ascii=False))
            else:
                click.echo(exc.message, err=True)
            sys.exit(2)

    # profile → "这一轮跑哪条连接"，两条后端各收各的形状：
    #   外部 CLI（tmux 后端）→ driver 翻译出来的会话环境变量，
    #   内核（kernel 后端）→ ``--as-profile <id>``，它读 profiles.json、不认 ANTHROPIC_*。
    from frago.init.profile_manager import OFFICIAL_ID

    is_official_profile = bool(use_profile and use_profile.strip().lower() == OFFICIAL_ID)
    resolved_prof_obj = routing_plan.get("profile_obj") if routing_plan else None
    kernel_profile_id: str | None = None
    if on_kernel:
        if resolved_prof_obj is not None:
            kernel_profile_id = getattr(resolved_prof_obj, "id", None)
        elif use_profile and not is_official_profile:
            kernel_profile_id = _resolve_profile_id(use_profile)
        elif worker_connection is not None and worker_connection.api_key:
            kernel_profile_id = worker_connection.id
        profile_env: dict[str, str] = {}
    elif is_official_profile:
        from frago.init.subscription_probe import CLEAN_ENV_STRIP_KEYS

        profile_env = {}
        for k in CLEAN_ENV_STRIP_KEYS:
            tmux_env.pop(k, None)
    elif resolved_prof_obj is not None:
        profile_env = _profile_env_via_driver(
            resolved_prof_obj, agent_type, label=f"--profile {use_profile!r}"
        )
    elif use_profile:
        profile_env = _resolve_profile_env(use_profile, agent_type)
    elif worker_connection is not None and worker_connection.api_key:
        profile_env = _profile_env_via_driver(
            worker_connection, agent_type, label=f"worker 绑定的连接 {worker_connection.name!r}"
        )
    else:
        profile_env = {}
    tmux_env.update(profile_env)

    if on_kernel and use_ccr_mode:
        click.echo(
            "[!] 内核不走 CCR：--use-ccr 这一轮不生效，跑在内核自己挑的那条连接上。",
            err=True,
        )

    if model:
        launch_model: str | None = model
    elif use_profile and not is_official_profile:
        launch_model = None
    elif routing_plan and routing_plan.get("model"):
        launch_model = str(routing_plan["model"])
    elif worker_connection is not None:
        launch_model = worker_connection.default_model
    else:
        from frago.init.profile_manager import WORKER_ROLE, resolve_harness_effective_model

        launch_model = resolve_harness_effective_model(agent_type, role=WORKER_ROLE)

    if worker_connection is not None and not quiet:
        where = f"{worker_connection.name} on {agent_type}"
        if launch_model:
            where += f" ({launch_model})"
        click.echo(f"[OK] worker connection: {where}", err=json_out)
    elif not use_profile and launch_model and not quiet:
        click.echo(f"[OK] worker connection: official on {agent_type} ({launch_model})", err=json_out)

    # CLI 覆盖（最高优先级）。--model 走 ANTHROPIC_MODEL——profile 本就用该变量表达
    # 模型覆盖，同源同义；内核后端（CoreAgent）同时同步 FRAGO_KERNEL_*，支持无 profiles.json 直连。
    if endpoint:
        tmux_env["ANTHROPIC_BASE_URL"] = endpoint
        if on_kernel:
            tmux_env["FRAGO_KERNEL_ENDPOINT"] = endpoint.strip()
    if api_key:
        tmux_env["ANTHROPIC_API_KEY"] = api_key
        # 授权头会盖掉密钥头（claude 认 AUTH_TOKEN 优先），置空它才能让显式 key 生效。
        # 置空而不是删键：tmux ``-e`` 只覆盖给到的键，删掉就等于放行会话环境里继承来的
        # 旧值——tmux 会话继承服务端那份全局环境，里面可能烤着上一条 profile 的凭据。
        # CCR 模式塞的那把 "test" 也在这里一并被盖掉。
        tmux_env["ANTHROPIC_AUTH_TOKEN"] = ""
        if on_kernel:
            tmux_env["FRAGO_KERNEL_API_KEY"] = api_key.strip()
    if model:
        tmux_env["ANTHROPIC_MODEL"] = model
        if on_kernel and has_inline_creds:
            tmux_env["FRAGO_KERNEL_MODEL"] = model.strip()
    if wire and on_kernel:
        tmux_env["FRAGO_KERNEL_WIRE"] = wire.strip().lower()
    # 子会话必须自知是 worker，阻断 worker 再拉 worker 的角色递归（见 CLAUDE.md 任务执行模式）。
    tmux_env["FRAGO_AGENT_ROLE"] = "worker"
    for inherit_key in (
        "FRAGO_SESSION_ORIGIN",
        "FRAGO_UNATTENDED",
        "FRAGO_STOP_CHECK",
        "FRAGO_REVIEW",
    ):
        inherit_val = os.environ.get(inherit_key)
        if inherit_val is not None and inherit_val.strip():
            tmux_env.setdefault(inherit_key, inherit_val.strip())

    from frago.session.async_dispatch import (
        TargetSessionBusyError,
        dispatch_worker_turn_async,
        format_dispatched_receipt,
        resolve_caller_session_id,
        resolve_dispatch_model_metadata,
        should_dispatch_worker_async,
    )

    caller_sid = resolve_caller_session_id(callback_session_id)
    if not tmux_target and should_dispatch_worker_async(
        caller_sid,
        wait_for_answer=wait_for_answer,
        force_async=force_async,
        dry_run=dry_run,
        explicit_caller_sid=callback_session_id,
        target_session_id=target_sid,
    ):
        assert caller_sid is not None
        if target_sid:
            dispatch_sid = target_sid
        elif on_kernel:
            from frago.agent_driver import kernel_backend

            dispatch_sid = kernel_backend.new_session_id()
        else:
            from frago.agent_driver.driver import listed_session_id

            raw_sid = str(uuid.uuid4())
            dispatch_sid = (
                listed_session_id(agent_type, raw_sid, native_session_id=False)
                or raw_sid
            )

        effective_profile_obj = resolved_prof_obj or worker_connection
        effective_profile_id: str | None = kernel_profile_id
        if effective_profile_id is None:
            if is_official_profile:
                effective_profile_id = "official"
            elif effective_profile_obj is not None:
                effective_profile_id = getattr(effective_profile_obj, "id", None)
            elif use_profile:
                effective_profile_id = _resolve_profile_id(use_profile) or use_profile
        dispatch_meta = resolve_dispatch_model_metadata(
            agent_type,
            role="worker",
            explicit_model=model,
            requested_profile_id=effective_profile_id,
            profile_obj=effective_profile_obj,
            resolved_model=launch_model,
        )
        raw_pf_name = getattr(prompt_file, "name", None) if prompt_file is not None else None
        resolved_prompt_file: str | None = None
        if isinstance(raw_pf_name, str) and raw_pf_name and raw_pf_name not in ("-", "<stdin>"):
            with contextlib.suppress(OSError):
                resolved_prompt_file = str(Path(raw_pf_name).expanduser().resolve())

        env_pairs = [f"{k}={v}" for k, v in tmux_env.items()]
        try:
            job = dispatch_worker_turn_async(
                mode="resume" if (resume_session_id or existing_native) else "new",
                caller_session_id=caller_sid,
                caller_cwd=os.getcwd(),
                target_session_id=dispatch_sid,
                agent=agent_type,
                cwd=os.getcwd(),
                prompt=prompt_text,
                task_summary=prompt_text,
                resume=dispatch_sid if (resume_session_id or existing_native) else None,
                model=dispatch_meta["model"],
                profile_id=dispatch_meta["profile_id"],
                profile_name=dispatch_meta["profile_name"],
                model_source=dispatch_meta["model_source"] or "unknown",
                prompt_source="file" if resolved_prompt_file else "inline",
                prompt_file=resolved_prompt_file,
                user_prompt=prompt_text,
                expects_callback=True,
                timeout=timeout if timeout > 0 else None,
                env_list=env_pairs,
            )
        except TargetSessionBusyError as exc:
            click.echo(f"Error: {exc}", err=True)
            sys.exit(1)

        with contextlib.suppress(Exception):
            from frago.session.session_origin import record_relation

            record_relation(
                kind="dispatch",
                child_session_id=dispatch_sid,
                parent_session_id=caller_sid,
                agent_type=agent_type,
                cwd=os.getcwd(),
                prompt_head=prompt_text,
            )

        click.echo(
            format_dispatched_receipt(
                job,
                output_format="json" if json_out else "text",
            )
        )
        return

    # 后端分派：内核（不挂 tmux）与三家 CLI（挂 tmux）各走各的执行路径，共用同一份
    # 停机契约（_EXIT_CODES）。判据只有 runs_on_kernel 一处。
    from frago.session.wait_heartbeat import wait_stderr_heartbeat

    heartbeat_cm = (
        wait_stderr_heartbeat(label="agent-wait", session_id=target_sid)
        if (wait_for_answer and not dry_run)
        else contextlib.nullcontext()
    )
    if on_kernel:
        if tmux_target:
            # 内核没有 TUI 可借住：--tmux-target 是"在别人的 tmux 会话里看着它干活"，
            # 内核根本没这个外观。说清而不是静默略过。
            click.echo(
                f"[!] 内核不借住 tmux 会话：--tmux-target {tmux_target} 这一轮不生效。",
                err=True,
            )
        if no_monitor:
            click.echo("[!] --no-monitor 对内核无意义：它自己写记录，这条忽略。", err=True)
        with heartbeat_cm:
            _run_kernel(
                prompt_text,
                agent_type=agent_type,
                session_id=target_sid,
                cwd=os.getcwd(),
                timeout=timeout,
                quiet=quiet,
                dry_run=dry_run,
                json_out=json_out,
                profile_id=kernel_profile_id,
                model=model,
                wire=wire,
                endpoint=endpoint,
                api_key=api_key,
                env=tmux_env or None,
            )
        return

    # --resume <uuid> 的语义 = 用真实 id 续接既有会话，即 driver 侧的
    # session_id=<uuid> + native_session_id=True（claude driver 据此走
    # `--resume <id>` 原样带真实 id，不做 uuid5 派生）。若传入的 --session-id
    # 本身已经是盘上既有会话的真实 id（existing_native=True），同样按原生 id 续接。
    with heartbeat_cm:
        _run_tmux_driver(
            prompt_text,
            agent_type=agent_type,
            session_id=target_sid,
            native_session_id=bool(resume_session_id) or existing_native,
            cwd=os.getcwd(),
            timeout=timeout,
            quiet=quiet,
            dry_run=dry_run,
            no_persist=no_monitor,
            env=tmux_env or None,
            model=launch_model,
            json_out=json_out,
            source=source,
            tmux_target=tmux_target,
        )


# =============================================================================
# Auxiliary Command: Check Authentication Status
# =============================================================================

@click.command("agent-status", cls=AgentFriendlyCommand)
def agent_status():
    """
    Check Claude CLI authentication status

    Display current available authentication methods and configuration information.
    """
    click.echo("Claude CLI Authentication Status Check")
    click.echo("=" * 50)

    # Check claude CLI
    claude_path = find_claude_cli()
    if claude_path:
        click.echo(f"[OK] Claude CLI: {claude_path}")
        # Get version
        try:
            result = subprocess.run(
                prepare_command_for_windows(["claude", "--version"]),
                capture_output=True,
                text=True,
                encoding='utf-8',
                timeout=5
            )
            if result.returncode == 0:
                click.echo(f"  Version: {result.stdout.strip()}")
        except Exception:
            pass
    else:
        click.echo("[X] Claude CLI: Not installed")
        return

    click.echo()

    # Load frago configuration
    click.echo("Frago Configuration:")
    frago_config = load_frago_config()
    if frago_config:
        auth_method = frago_config.get("auth_method", "official")
        ccr_enabled = frago_config.get("ccr_enabled", False)
        init_completed = frago_config.get("init_completed", False)

        click.echo(f"  Config file: {get_frago_config_path()}")
        click.echo(f"  Authentication: {'Claude CLI native' if auth_method == 'official' else 'Custom API endpoint'}")
        click.echo(f"  CCR enabled: {'Yes' if ccr_enabled else 'No'}")
        click.echo(f"  Initialization status: {'Completed' if init_completed else 'Not completed'}")
    else:
        click.echo("  [!] Config file not found")
        click.echo("  Tip: Run 'frago init' to initialize configuration")

    click.echo()

    # Check CCR status (if enabled)
    if frago_config and frago_config.get("ccr_enabled"):
        click.echo("CCR Status:")
        ok, info = check_ccr_auth()
        if ok:
            click.echo("  [OK] CCR available")
            click.echo(f"    Providers: {', '.join(info.get('providers', []))}")
            click.echo(f"    Running status: {'Running' if info.get('is_running') else 'Not running'}")
        else:
            click.echo("  [X] CCR not available")
            if info and info.get("error"):
                click.echo(f"    Reason: {info['error']}")


# =============================================================================
# frago agent attach —— 交付即核心（spec 20260627 Phase 8）
# =============================================================================
@agent.command("attach")
@click.option("--files", default=None, help='JSON array of file paths, e.g. \'["report.md","a.png"]\'.')
@click.option("--dirs", default=None, help='JSON array of directory paths, e.g. \'["out/"]\'.')
@click.option(
    "--conv-key", "conv_key", default=None,
    help="Override the conv to attach to; defaults to $FRAGO_CONV_KEY.",
)
def agent_attach(files: str | None, dirs: str | None, conv_key: str | None) -> None:
    """Register produced file artifacts onto the current conv's outbox.

    \b
    交付层在转发 agent 文本前会 drain 该 conv 的 outbox，把登记的文件作为真附件
    随回复一起送达。conv_key 默认从 ``FRAGO_CONV_KEY`` env 自解析（tmux 起会话时
    注入），命令侧 NEVER 让 agent 瞎填——``--conv-key`` 只给非 agent 调用方覆盖。

    \b
      frago agent attach --files '["report.md"]'
      frago agent attach --files '["chart.png"]' --dirs '["build/"]'
    """
    def _parse(label: str, raw: str | None) -> list[str]:
        if not raw:
            return []
        try:
            val = json.loads(raw)
        except json.JSONDecodeError as e:
            click.echo(f"Error: --{label} must be a JSON array: {e}", err=True)
            sys.exit(1)
        if not isinstance(val, list):
            click.echo(f"Error: --{label} must be a JSON array of strings.", err=True)
            sys.exit(1)
        normalized: list[str] = []
        for item in val:
            if isinstance(item, str):
                normalized.append(item)
            elif isinstance(item, dict) and isinstance(
                item.get("path") or item.get("file"), str
            ):
                normalized.append(str(item.get("path") or item.get("file")))
            else:
                click.echo(
                    f"Error: --{label} must be a JSON array of strings.", err=True
                )
                sys.exit(1)
        return normalized

    key = (
        conv_key
        or os.environ.get("FRAGO_CONV_KEY")
        or os.environ.get("FRAGO_SESSION_ID")
    )
    if not key and os.environ.get("FRAGO_AGENT_ROLE") == "worker":
        with contextlib.suppress(Exception):
            from frago.session.self_id import resolve_self

            found = resolve_self()
            if found and found.session_id:
                key = found.session_id

    if not key:
        if os.environ.get("FRAGO_AGENT_ROLE") == "worker":
            file_list = _parse("files", files)
            dir_list = _parse("dirs", dirs)
            count = len(file_list) + len(dir_list)
            click.echo(
                f"[!] No active conv_key in worker context; {count} artifact(s) "
                "remain on local disk (skipping outbox attach)."
            )
            return
        click.echo(
            "Error: no conv_key — set $FRAGO_CONV_KEY (auto-injected in agent "
            "sessions) or pass --conv-key.",
            err=True,
        )
        sys.exit(1)

    file_list = _parse("files", files)
    dir_list = _parse("dirs", dirs)
    if not file_list and not dir_list:
        click.echo("Error: nothing to attach — pass --files and/or --dirs.", err=True)
        sys.exit(1)

    from frago.recipes.attachment_security import AttachmentSecurityError
    from frago.server.services import pa_outbox

    try:
        records = pa_outbox.append(key, files=file_list, dirs=dir_list)
    except AttachmentSecurityError as err:
        click.echo(f"Error: {err}", err=True)
        sys.exit(1)
    click.echo(f"Attached {len(records)} artifact(s) to conv {key!r}.")
    for rec in records:
        click.echo(f"  {rec['kind']}\t{rec['path']}")


# =============================================================================
# frago agent self —— 自查当前所处的 CLI Agent 身份与提交签名
# =============================================================================
def _run_agent_self(*, signature: bool, display_name: bool, json_output: bool) -> None:
    from frago.session.self_id import resolve_self_agent

    found = resolve_self_agent()
    if found is None:
        from .agent_friendly import BusinessError

        raise BusinessError(
            "cannot resolve current CLI agent — no CLI agent process ancestor "
            "or session environment variable found",
            'export FRAGO_CLI_AGENT="claude"  # declare explicitly (claude/codex/opencode/agy/coreagent)',
            "frago agent self --json",
        )

    if json_output:
        click.echo(json.dumps(found.to_dict(), ensure_ascii=False, indent=2))
        return
    if signature:
        click.echo(found.generated_with)
        return
    if display_name:
        click.echo(found.display_name)
        return
    click.echo(found.agent_type)


@agent.command("self", cls=AgentFriendlyCommand)
@click.option(
    "--signature",
    is_flag=True,
    help="Print the commit 'Generated with [...]' signature line for this CLI agent",
)
@click.option(
    "--name",
    "display_name",
    is_flag=True,
    help="Print the human-readable display name of this CLI agent (e.g. Claude Code, Codex CLI)",
)
@click.option("--json", "json_output", is_flag=True, help="Output full identity and signature in JSON format")
def agent_self(signature: bool, display_name: bool, json_output: bool) -> None:
    """Identify which CLI agent is executing the current command.

    \b
    Examples:
      frago agent self              # e.g. claude / codex / opencode / agy / coreagent
      frago agent self --name       # e.g. Claude Code / Codex CLI / opencode / Antigravity CLI
      frago agent self --signature  # e.g. 🤖 Generated with [Claude Code](https://claude.com/claude-code)
      frago agent self --json       # full JSON (agent_type, display_name, url, generated_with, source, session_id)
    """
    _run_agent_self(signature=signature, display_name=display_name, json_output=json_output)


@agent.command("list-types", cls=AgentFriendlyCommand)
@click.option("--json", "json_output", is_flag=True, help="Output available agent kernel types in JSON format")
def agent_list_types(json_output: bool) -> None:
    """List agent kernel types available on this machine."""
    from dataclasses import asdict

    from frago.server.services import workbench_agents

    agents = workbench_agents.list_agents()
    default = workbench_agents.default_agent(agents)
    if json_output:
        click.echo(
            json.dumps(
                {
                    "agents": [asdict(item) for item in agents],
                    "default": default,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return

    for item in agents:
        marker = "*" if item.agent_type == default else " "
        status = "selectable" if item.selectable else f"unavailable ({item.reason or 'unknown'})"
        click.echo(f"{marker} {item.agent_type:10s} {item.display_name} [{status}]")


@agent.command("whoami", cls=AgentFriendlyCommand, hidden=True)
@click.option("--signature", is_flag=True)
@click.option("--name", "display_name", is_flag=True)
@click.option("--json", "json_output", is_flag=True)
def agent_whoami(signature: bool, display_name: bool, json_output: bool) -> None:
    """Hidden alias for `frago agent self`."""
    _run_agent_self(signature=signature, display_name=display_name, json_output=json_output)


# =============================================================================
# Resident-session subcommands: frago agent start/send/peek/ls/stop
# =============================================================================
# 实现在 drive_command（薄封装 agent_driver）；这里只负责把它们挂到 agent 组下。
from .drive_command import DRIVE_SUBCOMMANDS  # noqa: E402

for _subcmd in DRIVE_SUBCOMMANDS:
    agent.add_command(_subcmd)
