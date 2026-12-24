"""frago agent start/send/peek/ls/stop —— ad-hoc 常驻 tmux 会话的薄 CLI veneer。

这些动词作为 ``frago agent`` 的子命令注册（见 agent_command.py），动词名不含
``drive`` 前缀；本模块只承载实现，归属由 agent_command 决定。

这是对 agent_driver（SessionLauncher / TmuxAgentSession / WarmSessionPool /
load_driver）的薄封装，NEVER 新造 tmux 驱动机制。

跨进程定位：WarmSessionPool 是进程内的，CLI 每次是独立进程。tmux 会话本身跨进程
存活（``frago-agent-<name>``），再配一个轻量 sidecar（``~/.frago/drive/<name>.json``
存 agent_type / tmux_name / pid / cwd）就能让 send/peek/ls/stop 跨进程定位会话。
alive 直接问 tmux has-session。

负反馈是灵魂：用错给"怎么用对"的指引而非空输出或裸异常。
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import click

if TYPE_CHECKING:
    from frago.agent_driver.driver import AgentDriver
    from frago.agent_driver.tmux_session import TmuxAgentSession, TmuxRunner


def _default_tmux_runner() -> TmuxRunner:
    from frago.agent_driver.tmux_session import _default_runner

    return _default_runner

#: 收内核 worker 时，SIGTERM 之后等它自己收场的时间（见 :func:`_stop_kernel_worker`）。
_STOP_TERM_GRACE_S = 5.0

# ── 注入点：测试以 fake runner / tmp drive dir 替换真实 tmux 调用 ──────────────


def make_runner() -> TmuxRunner | None:
    """返回驱动 tmux 用的 runner。生产返回 None（走真实 tmux）；测试 monkeypatch。"""
    return None


def _drive_dir() -> Path:
    """sidecar 注册表目录。可经 ``FRAGO_DRIVE_DIR`` 覆盖（测试用）。"""
    override = os.environ.get("FRAGO_DRIVE_DIR")
    base = Path(override) if override else Path.home() / ".frago" / "drive"
    base.mkdir(parents=True, exist_ok=True)
    return base


# ── sidecar 注册表 ─────────────────────────────────────────────────────────


def _probe_proc_identity(pid: int) -> tuple[float | None, str | None]:
    """Best-effort snapshot of ``(create_time_epoch, cmdline)`` for PID reuse checks."""
    if pid <= 0:
        return None, None
    create_time: float | None = None
    cmdline: str | None = None
    with contextlib.suppress(Exception):
        import psutil

        if psutil.pid_exists(pid):
            proc = psutil.Process(pid)
            if proc.status() != psutil.STATUS_ZOMBIE:
                create_time = float(proc.create_time())
                parts = proc.cmdline()
                joined = " ".join(parts).strip() if parts else ""
                if joined:
                    cmdline = joined
    if cmdline is None:
        with contextlib.suppress(Exception):
            res = subprocess.run(
                ["ps", "-o", "command=", "-p", str(pid)],
                capture_output=True,
                text=True,
                timeout=1.5,
                check=False,
            )
            if res.returncode == 0 and res.stdout.strip():
                cmdline = res.stdout.strip()
    return create_time, cmdline


@dataclass
class DriveEntry:
    name: str
    agent_type: str
    #: 这一场挂在哪个 tmux 会话里。**None = 不是 tmux 会话**——内核（CoreAgent）是"交一件
    #: 事、跑完就退"的进程，没有可挂的 TUI，它的"会话"就是 :attr:`pid` 那个进程。判活的
    #: 两条路见 :func:`_is_alive`。
    tmux_name: str | None
    pid: int
    cwd: str
    proc_create_time: float | None = None
    proc_cmdline: str | None = None
    registered_at: float | None = None

    def to_json(self) -> dict:
        payload: dict[str, object] = {
            "name": self.name,
            "agent_type": self.agent_type,
            "tmux_name": self.tmux_name,
            "pid": self.pid,
            "cwd": self.cwd,
        }
        if self.proc_create_time is not None:
            payload["proc_create_time"] = self.proc_create_time
        if self.proc_cmdline is not None:
            payload["proc_cmdline"] = self.proc_cmdline
        if self.registered_at is not None:
            payload["registered_at"] = self.registered_at
        return payload


def _sidecar_path(name: str) -> Path:
    return _drive_dir() / f"{name}.json"


def _write_entry(entry: DriveEntry) -> None:
    _sidecar_path(entry.name).write_text(
        json.dumps(entry.to_json(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _read_entry(name: str) -> DriveEntry | None:
    path = _sidecar_path(name)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        raw_ctime = data.get("proc_create_time")
        raw_reg = data.get("registered_at")
        raw_cmd = data.get("proc_cmdline")
        return DriveEntry(
            name=data["name"],
            agent_type=data["agent_type"],
            tmux_name=data.get("tmux_name"),
            pid=int(data["pid"]),
            cwd=data["cwd"],
            proc_create_time=float(raw_ctime) if isinstance(raw_ctime, int | float) else None,
            proc_cmdline=str(raw_cmd) if isinstance(raw_cmd, str) and raw_cmd.strip() else None,
            registered_at=float(raw_reg) if isinstance(raw_reg, int | float) else None,
        )
    except (OSError, json.JSONDecodeError, KeyError, ValueError):
        return None


def register_transient_worker(
    *,
    name: str,
    agent_type: str,
    tmux_name: str | None,
    cwd: str,
    pid: int | None = None,
) -> None:
    """把一次性 worker 也登记进 sidecar 名册，让 ``ls`` 看得见、``stop`` 收得走。

    一次性那条路（``frago agent --prompt-file``）起完会话投一轮、跑完即关，本来不需要
    名册；但外壳进程被外部杀掉（SIGKILL / harness 前台超时）时，它起的会话会留下来继续
    跑，而名册里没登记就既列不出、也停不掉——tmux 那种只能去 ``tmux ls`` 里翻会话名。

    ``tmux_name=None`` 是内核 worker（见 :class:`DriveEntry`）：它没有 tmux 会话，能收的
    就是进程号，所以调用方 MUST 把 ``pid`` 传成**内核那个进程**的号（不是外壳自己的）。
    留空则退回落外壳进程号——tmux 那条路一直这么记，因为 tmux 会话本就活得比外壳久。

    记账失败不影响会话本身，故吞掉异常。
    """
    with contextlib.suppress(Exception):
        target_pid = os.getpid() if pid is None else pid
        proc_create_time, proc_cmdline = _probe_proc_identity(target_pid)
        _write_entry(
            DriveEntry(
                name=name,
                agent_type=agent_type,
                tmux_name=tmux_name,
                pid=target_pid,
                cwd=cwd,
                proc_create_time=proc_create_time,
                proc_cmdline=proc_cmdline,
                registered_at=time.time(),
            )
        )


def deregister_transient_worker(name: str) -> None:
    """一轮跑完（会话已关）时抹掉临时登记的那条，别在 ``ls`` 里留下死条目。"""
    with contextlib.suppress(Exception):
        _sidecar_path(name).unlink(missing_ok=True)


def _all_entries() -> list[DriveEntry]:
    out: list[DriveEntry] = []
    for path in sorted(_drive_dir().glob("*.json")):
        entry = _read_entry(path.stem)
        if entry is not None:
            out.append(entry)
    return out


# ── tmux 辅助 ──────────────────────────────────────────────────────────────


def _pid_alive(pid: int) -> bool:
    """这个进程号还活着吗。

    ``os.kill(pid, 0)`` 不发信号，只做存在性与权限检查：进程在就返回，不在抛
    ``ProcessLookupError``。进程号被复用时可能误判为活——概率极低，且这个号是我们自己
    刚记下的，够用。
    """
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # 存在但不属于我们（不该发生），当作还活着
    return True


def _is_alive(entry: DriveEntry, runner: TmuxRunner | None) -> bool:
    """这场还活着吗。**tmux 型问 tmux，内核型问进程号。**

    判据必须分两种形状：内核 worker 没有 tmux 会话名可问（``tmux has-session -t None``
    会当成一个叫 "None" 的会话，答"不在"，于是一场正在跑的内核 worker 被报成 dead）。
    """
    run = runner or _default_tmux_runner()
    if entry.tmux_name is None:
        return _pid_alive(entry.pid)
    try:
        from frago.agent_driver.tmux_cmd import build_tmux_argv

        run(build_tmux_argv("has-session", "-t", entry.tmux_name))
        return True
    except Exception:
        return False


def _known_agent_types() -> list[str]:
    import frago.agent_driver.drivers  # noqa: F401  触发各 driver 自注册
    from frago.agent_driver.driver import _REGISTRY

    return sorted(_REGISTRY)


def _bind_session(
    entry: DriveEntry, driver: AgentDriver, runner: TmuxRunner | None
) -> TmuxAgentSession:
    """绑定到一个已存活的 tmux 会话，复用 TmuxAgentSession 原语（不再 open）。

    **窗口名照侧车里记的那个用，不按会话名重推。** 认领到真编号之后窗口会被改名
    （见 ``TmuxAgentSession.rename_tmux``），名字与 ``entry.name`` 就此分家；照会话名
    重推会绑到一个不存在的窗口上——第 2 轮起每一轮都崩在 ``capture-pane``（2026-10-14
    实机撞到）。
    """
    from frago.agent_driver.tmux_session import TmuxAgentSession

    return TmuxAgentSession(
        session_id=entry.name,
        driver=driver,
        cwd=entry.cwd,
        runner=runner,
        tmux_name=entry.tmux_name,
    )


def _refresh_tmux_name(entry: DriveEntry, session: TmuxAgentSession) -> None:
    """把会话对象当前的 tmux 名刷回侧车。名没变就一个字节不动。

    **一轮跑下来驱动可能把窗口改名。** 页面新建 codex / opencode / agy 会话时，真编号
    要等会话起来之后才认领得到，认到就把这个窗口改认真编号（见
    ``TmuxAgentSession.rename_tmux``）。而侧车是**下一个进程**找这个窗口的唯一依据：名
    一分家，此后每一条 ``send`` 都会答"这一场已经不在了"。

    启动那一趟不受影响——它写侧车时读的就是改过名之后的 ``session.tmux_name``。出问题的
    是**起完会话之后才改名**的那一类：agy 的会话编号要等第一轮提交之后才进摘要库，认领
    因此发生在第一次 ``send`` 里（2026-10-14 实机撞到：五轮全答对，回文本全空；认领成功、
    改了名之后，后续每一轮又被判成会话已死）。
    """
    if session.tmux_name == entry.tmux_name:
        return
    entry.tmux_name = session.tmux_name
    _write_entry(entry)


def _echo_active_sessions() -> None:
    """负反馈：打印当前活会话清单，等价于 ``drive ls`` 的核心输出。"""
    runner = make_runner()
    entries = _all_entries()
    if not entries:
        click.echo("  (no active drive sessions)", err=True)
        return
    click.echo("  Active drive sessions:", err=True)
    for entry in entries:
        alive = "alive" if _is_alive(entry, runner) else "dead"
        click.echo(
            f"    {entry.name}\t{entry.agent_type}\tpid={entry.pid}\t{alive}",
            err=True,
        )


def _resolve_or_die(name: str) -> DriveEntry:
    """取 sidecar；不存在则报错 + 打印活会话清单后退出。"""
    entry = _read_entry(name)
    if entry is None:
        click.echo(f"Error: no drive session named {name!r}.", err=True)
        _echo_active_sessions()
        sys.exit(1)
    return entry


def _refuse_no_tmux(verb: str, entry: DriveEntry) -> None:
    """内核 worker 没有 tmux 会话：``send`` / ``peek`` 对它无从下手，说清而不是抛 KeyError。

    内核 worker 是"交一件事、跑完就退"的进程（见 :mod:`frago.agent_driver.kernel_backend`）
    ——没有输入框可 send-keys、没有屏可 capture，会话本身也续不上（跑完那一轮它就没了）。
    照原样再起一轮才是"接着说"的写法。收走它走 :func:`drive_stop`（那里按进程号收）。
    """
    click.echo(
        f"Error: {entry.name!r} 是内核 worker（CoreAgent），没有 tmux 会话——`{verb}` 对它"
        f"无从下手。它会跑完那一轮自己退出；要收走它用 `frago agent stop {entry.name}`。",
        err=True,
    )
    sys.exit(1)


def _stop_kernel_worker(entry: DriveEntry) -> None:
    """收掉一个内核 worker：它没有 tmux 会话可 kill，能收的就是那个进程号。

    先 SIGTERM 后 SIGKILL，与内核后端收自己那一步同一条理由（SIGKILL 之下内核来不及把
    它拉起的命令连进程组一起收掉，那些命令会被 init 收养、接着跑）。
    """
    if not _pid_alive(entry.pid):
        return
    with contextlib.suppress(Exception):
        os.kill(entry.pid, signal.SIGTERM)
    deadline = time.monotonic() + _STOP_TERM_GRACE_S
    while time.monotonic() < deadline:
        if not _pid_alive(entry.pid):
            return
        time.sleep(0.2)
    with contextlib.suppress(Exception):
        os.kill(entry.pid, signal.SIGKILL)


# ── 子命令（挂到 frago agent 下，见 agent_command.AGENT_SUBCOMMANDS）─────────


@click.command("start")
@click.argument("agent_type", required=False, default=None)
@click.option(
    "--harness",
    "harness_opt",
    default=None,
    help="Target AgentKernel (alias for positional agent_type; omit to follow Settings default).",
)
@click.option(
    "--name", default=None, help="Session name (default: agent_type, auto-suffixed if taken)."
)
@click.option(
    "--use-profile",
    "--profile",
    "use_profile",
    default=None,
    help="Saved profile (name or id) or 'official' whose endpoint/model this session runs on.",
)
@click.option(
    "--model",
    "model_opt",
    default=None,
    help="Explicit model override for this resident session.",
)
@click.option(
    "--vision",
    "requires_vision",
    is_flag=True,
    help="Session requires image/vision input; blocks pure-text models.",
)
def drive_start(
    agent_type: str | None,
    harness_opt: str | None,
    name: str | None,
    use_profile: str | None,
    model_opt: str | None,
    requires_vision: bool,
) -> None:
    """Start a resident session and wait until the driver's ready_signal fires."""
    from frago.employee.service import (
        CloneRecursionForbiddenError,
        CloneRoutingError,
        ExecutionRoleDispatchForbiddenError,
        WorkerRecursionForbiddenError,
        check_execution_role_worker_dispatch_guard,
        resolve_and_validate_session_routing,
    )
    from frago.init.agent_core import (
        AgentKernelUnavailable,
        enforce_role_kernel,
        role_kernel_decision,
    )
    from frago.init.profile_manager import OFFICIAL_ID, WORKER_ROLE
    from frago.ontology.runtime import ROLE_MAIN, is_kernel_disabled

    try:
        check_execution_role_worker_dispatch_guard(action="frago agent start")
    except (
        WorkerRecursionForbiddenError,
        CloneRecursionForbiddenError,
        ExecutionRoleDispatchForbiddenError,
    ) as exc:
        click.echo(exc.message, err=True)
        sys.exit(3)

    explicit_kernel = (harness_opt or agent_type or "").strip() or None
    if explicit_kernel and is_kernel_disabled(explicit_kernel):
        click.echo(
            f"Error: {explicit_kernel} 当前已临时禁用，请改用其他活跃底座（agy / codex / opencode / coreagent）。",
            err=True,
        )
        sys.exit(2)

    if not explicit_kernel:
        try:
            decision = role_kernel_decision(ROLE_MAIN)
            agent_type = enforce_role_kernel(decision)
        except AgentKernelUnavailable as exc:
            click.echo(f"Error: {exc}", err=True)
            sys.exit(3)
    else:
        agent_type = explicit_kernel

    # agent_type 无 driver → 列出已注册 agent_type（负反馈）。
    from frago.agent_driver import WarmSessionPool, load_driver

    try:
        driver = load_driver(agent_type)
    except KeyError:
        click.echo(f"Error: no driver registered for agent_type {agent_type!r}.", err=True)
        click.echo(f"  Known agent types: {', '.join(_known_agent_types()) or '<none>'}", err=True)
        sys.exit(1)

    # 公共会话级路由防呆（支持 official / 按名匹配 / 通道校验 / --vision 防呆 / WORKER_ROLE 绑定）
    try:
        routing = resolve_and_validate_session_routing(
            target_harness=agent_type,
            requested_profile=use_profile,
            explicit_model=model_opt,
            requires_vision=requires_vision,
            default_role=WORKER_ROLE,
        )
    except CloneRoutingError as exc:
        click.echo(exc.message, err=True)
        sys.exit(2)

    session_env: dict[str, str] = {}
    resolved_prof_obj = routing.get("profile_obj")
    if routing.get("profile_id") == OFFICIAL_ID:
        from frago.init.subscription_probe import CLEAN_ENV_STRIP_KEYS

        for k in CLEAN_ENV_STRIP_KEYS:
            session_env.pop(k, None)
    elif resolved_prof_obj is not None and driver.profile_env is not None:
        session_env.update(driver.profile_env(resolved_prof_obj))

    effective_model = routing.get("model")
    if effective_model:
        session_env["ANTHROPIC_MODEL"] = str(effective_model)

    # 子会话必须自知是 worker：CLAUDE.md 角色判定靠这个变量阻断 worker 再拉 worker 的
    # 递归。最后落键，profile 翻译结果 NEVER 覆盖它。
    session_env["FRAGO_AGENT_ROLE"] = "worker"

    resolved = name or agent_type
    if _read_entry(resolved) is not None:
        # 自增后缀避免覆盖已有会话。
        idx = 2
        while _read_entry(f"{resolved}-{idx}") is not None:
            idx += 1
        resolved = f"{resolved}-{idx}"

    cwd = os.getcwd()
    runner = make_runner()
    pool = WarmSessionPool(runner=runner)
    from frago.agent_driver.tmux_session import TmuxUnavailableError

    try:
        session = pool.acquire(
            agent_type,
            resolved,
            cwd,
            env=session_env,
            model=str(effective_model) if effective_model else None,
        )
    except TmuxUnavailableError as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(1)
    except FileNotFoundError:
        click.echo(
            "Error: tmux not found. Please install tmux first (e.g. brew install tmux).", err=True
        )
        sys.exit(1)

    start_pid = os.getpid()
    proc_create_time, proc_cmdline = _probe_proc_identity(start_pid)
    _write_entry(
        DriveEntry(
            name=resolved,
            agent_type=agent_type,
            tmux_name=session.tmux_name,
            pid=start_pid,
            cwd=cwd,
            proc_create_time=proc_create_time,
            proc_cmdline=proc_cmdline,
            registered_at=time.time(),
        )
    )
    # 记一笔这场常驻会话是谁派出去的，左栏据此把它折到派活的那一场下面。与一次性那条路
    # 共用同一本账（见 frago.session.session_origin）；记账失败不影响会话已经起好这件事。
    from frago.cli.agent_command import _record_worker_launch

    _record_worker_launch(
        sid=resolved,
        agent_type=agent_type,
        cwd=cwd,
        prompt_text="",
        native_session_id=False,
    )

    # 进程退出后 tmux 会话保活（不 shutdown pool）。
    click.echo(resolved)


# 通用回退（driver 无 clear_input 时）：Escape 清残留后重查 ready 的轮询次数。
_CLEAR_RESIDUAL_POLLS = 10


def _try_clear_residual_input(session, driver, pane: str) -> tuple[str, bool]:
    """输入框残留文本的自愈。返回 (最新 pane, 是否确认已清空可继续 send)。

    ready 检查失败分两种：① 会话真在启动（pane 无空闲对话态，如仍带忙碌标记 /
    还在 shell 阶段加载）→ 原样返回，维持"still starting up"报错；② 会话已空闲
    但输入框滞留上一次未提交的文本（Enter 被粘贴检测吞掉的死锁态，_READY_BOX
    要求空输入框故永不再匹配）→ 清空残留，send 得以继续而非不可恢复地拒发。
    区分依据 done_signal：空闲滞留态提示符在且无忙碌标记，done_signal 为真；
    TUI 启动加载中带忙碌标记，done_signal 为假。

    清空动作优先走 driver.clear_input（claude：C-u + 探针重绘确认——其 TUI 懒
    重绘，清空后 pane 仍显示旧文本，"读屏等空输入框"永远等不到，必须由 driver
    以结构手段确认缓冲区状态，20260717 live 排查结论）。driver 未提供时回退
    通用行为：Escape + 轮询 ready_signal。shell 回显阶段（``❯ claude …``）
    done_signal 也为真，但 claude 的探针确认要求输入框的 nbsp 渲染特征，shell
    下确认不了、healed=False，原报错不受影响。
    """
    if not driver.done_signal.matches(pane):
        return pane, False
    if driver.clear_input is not None:
        healed = driver.clear_input(session)
        return session.capture_pane(), healed
    session.send_keys("Escape")
    for _ in range(_CLEAR_RESIDUAL_POLLS):
        pane = session.capture_pane()
        if driver.ready_signal.matches(pane):
            return pane, True
        session._sleep(session._poll_interval_s)
    return pane, False


@click.command("send")
@click.argument("name")
@click.argument("prompt", required=False, default=None)
@click.option(
    "--prompt-file",
    type=click.File("r", encoding="utf-8"),
    default=None,
    help="Read prompt from file (use '-' for stdin).",
)
@click.option(
    "--timeout",
    type=float,
    default=0.0,
    help="Wall-clock cap for this turn, in seconds. Default 0 = no cap: wait until the "
         "turn finishes (or the agent needs a human, or the session dies).",
)
@click.option(
    "--wait",
    "wait_for_answer",
    is_flag=True,
    help="Synchronously wait for the turn to complete before returning.",
)
@click.option(
    "--async",
    "force_async",
    is_flag=True,
    help="Non-blocking async dispatch with automatic callback into caller session stream.",
)
@click.option(
    "--callback-session",
    "callback_session_id",
    type=str,
    default=None,
    help="Explicit caller session ID to receive the async completion callback.",
)
def drive_send(
    name: str,
    prompt: str | None,
    prompt_file,
    timeout: float,
    wait_for_answer: bool = False,
    force_async: bool = False,
    callback_session_id: str | None = None,
) -> None:
    """Feed one turn to a live session and print the extracted answer (kept alive).

    缺省不设时间上限：一轮该跑多久由任务决定。墙钟到点就判死的老行为会把还在干活的
    会话报成 timeout，人以为它停了、实际还在跑。要上限就显式 ``--timeout N``。
    """
    if prompt_file is not None:
        prompt_text = prompt_file.read().strip()
    elif prompt is not None:
        prompt_text = prompt
    else:
        click.echo("Error: Please provide prompt (argument or --prompt-file).", err=True)
        sys.exit(1)

    from frago.employee.service import (
        CloneRecursionForbiddenError,
        ExecutionRoleDispatchForbiddenError,
        WorkerRecursionForbiddenError,
        check_execution_role_worker_dispatch_guard,
    )

    try:
        check_execution_role_worker_dispatch_guard(
            callback_session_id,
            action="frago agent send",
        )
    except (
        WorkerRecursionForbiddenError,
        CloneRecursionForbiddenError,
        ExecutionRoleDispatchForbiddenError,
    ) as exc:
        click.echo(exc.message, err=True)
        sys.exit(3)

    entry = _resolve_or_die(name)
    runner = make_runner()

    if entry.tmux_name is None or entry.agent_type == "coreagent":
        _refuse_no_tmux("send", entry)

    if not _is_alive(entry, runner):
        click.echo(f"Error: drive session {name!r} is no longer alive.", err=True)
        _echo_active_sessions()
        sys.exit(1)

    from frago.session.async_dispatch import (
        dispatch_drive_send_async,
        format_dispatched_receipt,
        resolve_caller_session_id,
        resolve_dispatch_model_metadata,
        should_dispatch_worker_async,
    )

    caller_sid = resolve_caller_session_id(callback_session_id)
    target_sid = getattr(entry, "session_id", None) or entry.name
    if should_dispatch_worker_async(
        caller_sid,
        wait_for_answer=wait_for_answer,
        force_async=force_async,
        dry_run=False,
        explicit_caller_sid=callback_session_id,
        target_session_id=target_sid,
    ):
        assert caller_sid is not None
        drive_meta = resolve_dispatch_model_metadata(
            entry.agent_type,
            role="main",
            requested_profile_id=getattr(entry, "profile_id", None),
            resolved_model=getattr(entry, "model", None),
        )
        raw_pf_name = getattr(prompt_file, "name", None) if prompt_file is not None else None
        resolved_prompt_file: str | None = None
        if isinstance(raw_pf_name, str) and raw_pf_name and raw_pf_name not in ("-", "<stdin>"):
            with contextlib.suppress(OSError):
                resolved_prompt_file = str(Path(raw_pf_name).expanduser().resolve())
        job = dispatch_drive_send_async(
            caller_session_id=caller_sid,
            caller_cwd=os.getcwd(),
            target_session_id=target_sid,
            target_name=entry.name,
            agent=entry.agent_type,
            cwd=entry.cwd,
            prompt=prompt_text,
            model=drive_meta["model"],
            profile_id=drive_meta["profile_id"],
            profile_name=drive_meta["profile_name"],
            model_source=drive_meta["model_source"] or "unknown",
            prompt_source="file" if resolved_prompt_file else "inline",
            prompt_file=resolved_prompt_file,
            user_prompt=prompt_text,
            expects_callback=True,
            timeout=timeout if timeout > 0 else 600.0,
        )
        click.echo(format_dispatched_receipt(job, output_format="text"))
        return

    from frago.agent_driver import load_driver

    driver = load_driver(entry.agent_type)
    session = _bind_session(entry, driver, runner)

    # 会话尚未 ready 就 send → 先试自愈；自愈确认清空（healed）即可继续——claude
    # 懒重绘下清空后 pane 仍显示旧文本，ready 复查读屏必然失败，采信 healed 而非读屏。
    from frago.agent_driver.pane_lock import pane_write_lock

    with pane_write_lock(tmux_name=session.tmux_name):
        pane = session.capture_pane()
        healed = False
        if not driver.ready_signal.matches(pane):
            pane, healed = _try_clear_residual_input(session, driver, pane)
    if not (healed or driver.ready_signal.matches(pane)):
        click.echo(
            f"[!] Session {name!r} is still starting up — not ready for input yet.", err=True
        )
        click.echo("--- current pane ---", err=True)
        click.echo(pane, err=True)
        sys.exit(1)

    turn_seq: int | None = None
    onto_svc = None
    with contextlib.suppress(Exception):
        from frago.session.service import get_default_session_service
        from frago.session.store import DEFAULT_SESSION_STORE_PATH

        cand = get_default_session_service()
        if (
            cand.store.store_path != DEFAULT_SESSION_STORE_PATH
            or not os.environ.get("PYTEST_CURRENT_TEST")
        ):
            onto_svc = cand
            existing = onto_svc.get_session(target_sid)
            updated = onto_svc.start_turn(
                target_sid,
                agent_kernel_id=existing.agent_kernel if existing is not None else entry.agent_type,
                origin=existing.origin if existing is not None else "terminal",
            )
            turn_seq = int(updated.turn_seq)

    try:
        result = session.send(prompt_text, timeout_s=timeout if timeout > 0 else None)
    except Exception as exc:
        if onto_svc is not None and turn_seq is not None:
            with contextlib.suppress(Exception):
                onto_svc.complete_turn_if_current(
                    target_sid,
                    turn_seq=turn_seq,
                    target_state="error",
                    summary=str(exc)[:500],
                )
        raise

    # 这一轮里驱动可能刚把窗口改了名（认领到真编号）。侧车要跟上，否则下一轮找不到它。
    _refresh_tmux_name(entry, session)

    if onto_svc is not None and turn_seq is not None:
        with contextlib.suppress(Exception):
            if result.status == "timeout":
                onto_svc.complete_turn_if_current(
                    target_sid,
                    turn_seq=turn_seq,
                    target_state="error",
                    summary=f"Turn timed out after {timeout}s",
                )
            elif result.status == "error":
                onto_svc.complete_turn_if_current(
                    target_sid,
                    turn_seq=turn_seq,
                    target_state="error",
                    summary=(str(result.text or "") or "drive send error")[:500],
                )
            elif result.status == "needs_input":
                onto_svc.complete_turn_if_current(
                    target_sid,
                    turn_seq=turn_seq,
                    target_state="awaiting_input",
                    waiting_reason="needs_input",
                )
            else:
                from frago.session.service import (
                    is_background_session,
                    session_has_unanswered_interactive_card,
                )

                cur_rec = onto_svc.get_session(target_sid)
                is_bg = is_background_session(cur_rec) or (
                    os.environ.get("FRAGO_AGENT_ROLE", "").strip().lower() == "worker"
                )
                if is_bg and not session_has_unanswered_interactive_card(target_sid):
                    onto_svc.complete_turn_if_current(
                        target_sid,
                        turn_seq=turn_seq,
                        target_state="completed",
                    )
                else:
                    onto_svc.complete_turn_if_current(
                        target_sid,
                        turn_seq=turn_seq,
                        target_state="awaiting_input",
                        waiting_reason="end_turn",
                    )

    # 等不到 done_signal 超时 → 报 timeout + 末屏 + 提示接管（负反馈）。
    if result.status == "timeout":
        click.echo(result.text)
        click.echo(f"[!] Turn timed out after {timeout}s.", err=True)
        click.echo("--- current pane ---", err=True)
        click.echo(session.capture_pane(), err=True)
        click.echo(
            f"  Tip: inspect with `frago agent peek {name}` "
            f"or attach via `tmux attach -t {entry.tmux_name}`.",
            err=True,
        )
        sys.exit(1)

    click.echo(result.text)


@click.command("peek")
@click.argument("name")
def drive_peek(name: str) -> None:
    """Capture and print the session's current pane."""
    entry = _resolve_or_die(name)
    if entry.tmux_name is None:
        _refuse_no_tmux("peek", entry)
    runner = make_runner()
    if entry.agent_type == "coreagent":
        from frago.agent_driver.tmux_cmd import build_tmux_argv

        run = runner or _default_tmux_runner()
        click.echo(run(build_tmux_argv("capture-pane", "-p", "-t", entry.tmux_name)))
        return
    from frago.agent_driver import load_driver

    driver = load_driver(entry.agent_type)
    session = _bind_session(entry, driver, runner)
    click.echo(session.capture_pane())


@click.command("ls")
def drive_ls() -> None:
    """List active drive sessions (name / agent_type / pid / alive)."""
    runner = make_runner()
    entries = _all_entries()
    if not entries:
        click.echo("(no active drive sessions)")
        return
    click.echo("NAME\tAGENT_TYPE\tPID\tALIVE")
    for entry in entries:
        alive = "alive" if _is_alive(entry, runner) else "dead"
        click.echo(f"{entry.name}\t{entry.agent_type}\t{entry.pid}\t{alive}")


@click.command("stop")
@click.argument("name")
def drive_stop(name: str) -> None:
    """Kill a session and remove its sidecar entry."""
    entry = _resolve_or_die(name)
    if entry.tmux_name is None or entry.agent_type == "coreagent":
        # 内核 worker：先按进程号送 SIGTERM 让它收掉子进程组，再清理它的 tmux 会话。
        _stop_kernel_worker(entry)
        if entry.tmux_name is not None:
            from frago.agent_driver.tmux_cmd import build_tmux_argv

            run = make_runner() or _default_tmux_runner()
            with contextlib.suppress(Exception):
                run(build_tmux_argv("kill-session", "-t", entry.tmux_name))
        _sidecar_path(name).unlink(missing_ok=True)
        click.echo(f"Stopped {name!r}.")
        return
    from frago.agent_driver import load_driver

    runner = make_runner()
    driver = load_driver(entry.agent_type)
    session = _bind_session(entry, driver, runner)
    with contextlib.suppress(Exception):
        session.close()
    _sidecar_path(name).unlink(missing_ok=True)
    click.echo(f"Stopped {name!r}.")


# 暴露给 agent_command：挂到 `frago agent` 下的 5 个子命令（动词名见各 command）。
DRIVE_SUBCOMMANDS = [drive_start, drive_send, drive_peek, drive_ls, drive_stop]
