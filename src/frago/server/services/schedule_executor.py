"""Schedule executor — 定时任务的执行与通知。

## 为什么有这个模块

在此之前，所有到期的定时任务都只有一条出路：投进 PA 队列，由常驻 agent 会话
读一句「执行 recipe xxx」再去执行。对一个纯机械的任务（拉个接口、跑个脚本）来说，
中间那个 agent 既不做判断也不该做判断，却把「任务能不能跑」绑在了「agent 会话
能不能起来」上——agent 起不来，任务就无声地不发生。

所以执行按性质分家：

- **命令**和**配方**是确定性的，frago 自己执行，不经过任何 agent。
- **自然语言任务**本来就需要理解和判断，交给 CoreAgent——frago-core 自己的 agent
  循环，一个跑完就退出的子进程，不是常驻会话。

PA 从执行链路上的必经之路，变成三种任务形态之一的执行者；同时它可以反过来调
``frago schedule add`` 来给自己或给系统安排任务。

## 通知回路

定时任务最危险的失败不是报错，是**无声**——它没跑，而你以为它跑了。所以这里的
通知不是「把结果写进日志」，而是推到人已经在看的地方（复用 frago 已有的 channel
notify recipe，飞书回推走的就是这条路）。

四条规矩写死在代码里：

1. **该说话时才说话。** 默认 ``on=change``：任务自己说有新鲜事才推送。一个每天
   两次、每次都说「没有变化」的任务，会在两周内把人训练成无视它。
2. **什么算「有变化」由任务自己定。** 调度器不可能知道某个任务的「变化」是什么，
   任务永远知道。约定：配方在结果 JSON 里给一个 ``notify`` 字段，那句话就是这次
   要说的；没有这个字段就是没什么可说的。命令则比对输出的指纹。
3. **失败一定说话，但会收敛。** 首次失败推一条，连续失败不再刷屏（第 2、5、10、
   20 次各推一条），恢复正常时推一条「恢复了」——恢复不通知，人就永远不知道该
   停止担心。
4. **没跑本身也是事件。** 超过三个周期没有成功运行就推一条。这条专门对付上面
   说的那种无声失败。
"""

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

FRAGO_HOME = Path.home() / ".frago"
CONFIG_FILE = FRAGO_HOME / "config.json"

# 通知里带的输出片段最多这么长。再长的东西属于「去看详情」，不属于一条通知。
NOTIFY_EXCERPT_LIMIT = 600

# 连续失败推送到第几次为止仍然说话。中间的沉默不是丢失，是刻意收敛。
FAILURE_ESCALATION_POINTS = (1, 2, 5, 10, 20, 50, 100)

# 超过几个周期没成功就算「没跑」。三个周期给了足够的容错，又不至于拖到第二天。
STALENESS_PERIODS = 3

VALID_NOTIFY_ON = ("change", "always", "failure", "never")
VALID_KINDS = ("recipe", "command", "prompt", "employee")
DEFAULT_EMPLOYEE_TITLE_TEMPLATE = "[{date} {weekday}] {employee} · {schedule_name}"
_WEEKDAYS_ZH = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")

_SESSION_ID_PATTERNS = (
    re.compile(r"(?:\[session_id=|\(session=|session_id:\s*|Session ID:\s*)([a-zA-Z0-9_\-]+)"),
    re.compile(r"\b(core_[0-9a-f]{32})\b"),
    re.compile(r"\b([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\b"),
)


def _extract_session_id_from_text(text: str) -> str:
    """从命令的标准输出或错误流中正则提取会话编号。"""
    if not text:
        return ""
    for pat in _SESSION_ID_PATTERNS:
        match = pat.search(text)
        if match:
            return match.group(1).strip()
    return ""


@dataclass
class RunOutcome:
    """一次执行的结果。三种任务形态统一成这一个形状，通知逻辑才不用分叉。"""

    ok: bool
    kind: str
    exit_code: int | None = None
    stdout: str = ""
    stderr: str = ""
    duration_ms: int = 0
    error: str = ""
    # 任务自己写的那句话（配方结果里的 notify 字段）。有它就说明有新鲜事。
    notify_text: str | None = None
    # 用来判断「跟上次比有没有变」的指纹
    digest: str = ""
    payload: dict[str, Any] = field(default_factory=dict)
    # CoreAgent / 数字员工这一趟的会话编号。执行记录存下它，人从那条记录就能点进这一场，
    # 看它中途执行了哪些命令、哪些被拦下。
    session_id: str = ""
    # 本轮运行实际渲染出的动态会话标题（与左栏会话清单及执行历史同步展示）。
    session_title: str = ""


# --- 执行 ------------------------------------------------------------------


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:16]


def execute_recipe(
    recipe: str, params: dict[str, Any] | None, timeout: int,
) -> RunOutcome:
    """直接跑配方。不经过 PA，不起 agent 会话。"""
    started = time.monotonic()
    try:
        from frago.recipes.runner import RecipeRunner

        runner = RecipeRunner()
        result = runner.run(recipe, params=params or {}, timeout=timeout)
    except Exception as e:  # noqa: BLE001 — 执行器不能因为一个任务炸掉整个调度循环
        logger.exception("[schedule] recipe %s raised", recipe)
        return RunOutcome(
            ok=False, kind="recipe", error=str(e),
            duration_ms=int((time.monotonic() - started) * 1000),
        )

    duration = int((time.monotonic() - started) * 1000)
    payload = _coerce_payload(result)
    if isinstance(payload, dict):
        stdout = json.dumps(payload, ensure_ascii=False, sort_keys=True) if payload else ""
    elif payload is not None:
        stdout = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    else:
        stdout = ""

    # 配方失败有两种表达：抛异常（上面接住了）和返回 success=false（外层信封或内层 data 都认）。
    ok = True
    error = ""
    if isinstance(result, dict) and result.get("success") is False:
        ok = False
        outer_err = result.get("error")
        inner_err = payload.get("error") if isinstance(payload, dict) else None
        error = str(outer_err or inner_err or "配方返回 success=false")
    elif isinstance(payload, dict) and payload.get("success") is False:
        ok = False
        error = str(payload.get("error") or "配方返回 success=false")

    recipe_session_id = ""
    if isinstance(payload, dict):
        recipe_session_id = str(payload.get("session_id") or "").strip()
    if not recipe_session_id and isinstance(result, dict):
        recipe_session_id = str(result.get("session_id") or "").strip()

    return RunOutcome(
        ok=ok,
        kind="recipe",
        exit_code=0 if ok else 1,
        stdout=stdout,
        error=error,
        duration_ms=duration,
        notify_text=_extract_notify_field(payload),
        digest=_digest(_stable_for_digest(payload, stdout)),
        payload=payload if isinstance(payload, dict) else {},
        session_id=recipe_session_id,
    )


def execute_command(command: str, timeout: int, cwd: str | None = None) -> RunOutcome:
    """直接跑一条 shell 命令。

    走 login shell 是必需的：调度器由服务端守护进程拉起，它的 PATH 跟人在终端里
    看到的往往不是一回事。不走 login shell 的话，一条在终端里跑得好好的命令，
    到了定时任务里就是 command not found，而且只有翻日志才看得见。
    """
    started = time.monotonic()
    shell = shutil.which("bash") or shutil.which("sh") or "/bin/sh"

    # 为捕获命令可能拉起的会话编号（如 frago employee invoke / frago agent），准备专用回传文件
    # 并统一注入定时无人值守来源上下文，避免跨员工或脚本边界后丢失。
    session_file: Path | None = None
    env = dict(os.environ)
    env["FRAGO_SESSION_ORIGIN"] = "schedule"
    env["FRAGO_UNATTENDED"] = "1"
    try:
        fd, tmp_path = tempfile.mkstemp(prefix="frago_schedule_sid_", suffix=".txt")
        os.close(fd)
        session_file = Path(tmp_path)
        env["FRAGO_SCHEDULE_SESSION_FILE"] = str(session_file)
    except Exception:
        session_file = None

    try:
        proc = subprocess.run(
            [shell, "-lc", command],
            capture_output=True, text=True, timeout=timeout,
            cwd=cwd or str(Path.home()),
            env=env,
        )
    except subprocess.TimeoutExpired:
        if session_file and session_file.exists():
            session_file.unlink(missing_ok=True)
        return RunOutcome(
            ok=False, kind="command", error=f"命令超时（{timeout}s 未结束）",
            duration_ms=int((time.monotonic() - started) * 1000),
        )
    except Exception as e:  # noqa: BLE001
        if session_file and session_file.exists():
            session_file.unlink(missing_ok=True)
        return RunOutcome(
            ok=False, kind="command", error=str(e),
            duration_ms=int((time.monotonic() - started) * 1000),
        )

    duration = int((time.monotonic() - started) * 1000)
    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()
    ok = proc.returncode == 0

    session_id = ""
    if session_file and session_file.exists():
        try:
            content = session_file.read_text(encoding="utf-8").strip()
            if content:
                session_id = content
        except Exception:
            pass
        session_file.unlink(missing_ok=True)

    if not session_id:
        session_id = _extract_session_id_from_text(stdout) or _extract_session_id_from_text(stderr)

    return RunOutcome(
        ok=ok,
        kind="command",
        exit_code=proc.returncode,
        stdout=stdout,
        stderr=stderr,
        duration_ms=duration,
        error="" if ok else (stderr or stdout or f"退出码 {proc.returncode}")[:NOTIFY_EXCERPT_LIMIT],
        # 命令没法像配方那样自报「有没有新鲜事」，所以拿输出的指纹当变化判据
        digest=_digest(stdout),
        session_id=session_id,
    )


def previous_block(sections: list[str]) -> str:
    """把「上一趟留下的东西」套成一个壳，摆在这次的任务原文前面。

    两种情形共用这一层壳：没跑完留下的续跑包（:mod:`schedule_resume`），和统一决策
    收件箱（:mod:`frago.decision_inbox`）下发的拍板回执。两处各套一层的话，两段「上一趟」会各自带着一个
    结尾，读起来像两次收尾。
    """
    head = (
        "【上一趟留了东西给你】下面这几段是上一条任务留下的。先看完再动手："
        "人已经答过的照着办，断在半路的地方接着做，别把已经做过的事重做一遍。"
    )
    body = "\n\n".join(sections)
    return f"{head}\n\n{body}\n\n—— 以上是上一趟 —— 下面是这一次的任务：\n"


def _terminate_schedule_session(
    onto_svc: Any,
    session_id: str,
    *,
    ok: bool,
    summary: str | None = None,
) -> None:
    """将已登记的定时任务本体会话收口到终态（completed / error），并刷新员工在办快照。"""
    if onto_svc is None:
        return
    try:
        onto_svc.terminate_agent_session(
            session_id=session_id,
            terminal_status="completed" if ok else "error",
            summary=summary,
        )
    except Exception:  # noqa: BLE001 — 本体状态收口失败不应覆盖执行结果
        logger.debug(
            "定时任务会话 %s 本体状态收口失败", session_id, exc_info=True
        )
    with contextlib.suppress(Exception):
        from frago.server.services.employee_usage import invalidate_employee_usage_cache

        invalidate_employee_usage_cache()


_LAST_RUN_ERROR_BUDGET = 290


def _count_jsonl_steps_and_tools(path: Path) -> tuple[int, int]:
    """只读统计 CoreAgent / Claude 风格 JSONL 转录中的模型步数与工具调用次数。"""
    steps = 0
    tool_calls = 0
    try:
        raw_lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return 0, 0
    for line in raw_lines:
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            obj = json.loads(stripped)
        except (ValueError, TypeError):
            continue
        if not isinstance(obj, dict):
            continue
        rec_type = obj.get("type")
        if rec_type == "assistant":
            if obj.get("isApiErrorMessage"):
                continue
            steps += 1
            msg = obj.get("message")
            content = msg.get("content") if isinstance(msg, dict) else None
            if isinstance(content, list):
                tool_calls += sum(
                    1
                    for blk in content
                    if isinstance(blk, dict) and blk.get("type") == "tool_use"
                )
        elif rec_type == "tool":
            tool_calls += 1
            if steps == 0:
                steps = 1
        elif rec_type == "thinking":
            steps += 1
    return steps, tool_calls


def _count_agy_steps_and_tools(session_id: str) -> tuple[int, int]:
    """只读统计 agy 原生转录（优先未截断 ``transcript_full.jsonl``）中的模型步数与工具调用次数。"""
    try:
        from frago.session import agy_store

        path = agy_store.display_transcript_path(session_id)
        if not path.is_file():
            return 0, 0
        records = agy_store.read_records(path)
    except Exception:  # noqa: BLE001
        return 0, 0
    steps = 0
    tool_calls = 0
    for rec in records:
        if rec.get("type") == agy_store.RECORD_PLANNER:
            calls = rec.get("tool_calls")
            if isinstance(calls, list) and calls:
                steps += 1
                tool_calls += len(calls)
            elif (
                (isinstance(rec.get("content"), str) and rec["content"].strip())
                or (isinstance(rec.get("thinking"), str) and rec["thinking"].strip())
            ):
                steps += 1
    return steps, tool_calls


def _inspect_session_activity(
    session_id: str,
    *,
    agent_kernel: str = "",
    payload: dict[str, Any] | None = None,
    cwd: str | None = None,
) -> tuple[int, int]:
    """只读推断本轮会话是否已实质起步：返回 ``(steps, tool_calls)``（#126）。"""
    steps = 0
    tool_calls = 0
    if isinstance(payload, dict):
        for key in ("steps", "step_count", "rounds", "num_turns"):
            val = payload.get(key)
            if isinstance(val, int) and not isinstance(val, bool) and val > steps:
                steps = val
        for key in ("tool_calls", "tool_call_count"):
            val = payload.get(key)
            if isinstance(val, int) and not isinstance(val, bool) and val > tool_calls:
                tool_calls = val
            elif isinstance(val, list) and len(val) > tool_calls:
                tool_calls = len(val)

    sid = (session_id or "").strip()
    if not sid:
        return steps, tool_calls

    if sid.startswith("core_") or agent_kernel == "coreagent":
        core_path = FRAGO_HOME / "coreagent" / "sessions" / f"{sid}.jsonl"
        if core_path.is_file():
            s2, t2 = _count_jsonl_steps_and_tools(core_path)
            steps = max(steps, s2)
            tool_calls = max(tool_calls, t2)
    if agent_kernel == "agy" or (not agent_kernel and not sid.startswith("core_")):
        s2, t2 = _count_agy_steps_and_tools(sid)
        steps = max(steps, s2)
        tool_calls = max(tool_calls, t2)
    if agent_kernel == "claude":
        with contextlib.suppress(Exception):
            from frago.session import transcript_completion as tc_mod

            cpath = tc_mod.locate_transcript(sid, cwd=cwd)
            if cpath is not None and cpath.is_file():
                s2, t2 = _count_jsonl_steps_and_tools(cpath)
                steps = max(steps, s2)
                tool_calls = max(tool_calls, t2)

    if steps == 0 and tool_calls == 0:
        with contextlib.suppress(Exception):
            from frago.session import async_dispatch

            children = async_dispatch.list_dispatch_jobs(
                caller_session_id=sid, active_only=False
            )
            if children:
                steps = 1
                tool_calls = len(children)

    return steps, tool_calls


def _classify_failure_stage(steps: int, tool_calls: int) -> tuple[str, str]:
    """区分「完全没起步（0 步/0 工具）」与「有过程无总结（已执行多步或调用工具但无终答）」。"""
    if steps <= 0 and tool_calls <= 0:
        return "not_started", "完全没起步(0步/0工具)"
    return "midway_no_summary", f"有过程无总结({steps}步/{tool_calls}工具)"


def _format_schedule_failure_error(
    *,
    prefix: str,
    status: str,
    exit_code: int | None,
    detail: str,
    session_id: str,
    stage_label: str | None = None,
    include_status_meta: bool = True,
    max_len: int = _LAST_RUN_ERROR_BUDGET,
) -> str:
    """拼装排程失败/空答摘要（#126），控制在 290 字内确保 ``last_run.error[:300]`` 完整保留：
    1. 状态与退出码（及阶段区分：完全没起步 vs 有过程无总结；needs_input 路径可按业务契约省略技术字段）；
    2. 经 ``redact_secrets`` 脱敏并按预算截断的报错原话；
    3. ``[session=<session_id>]`` 会话跳转依据（置于保留区，即使极端超长前缀也优先截断前缀绝不丢失尾部）。
    """
    from frago.session.ask import redact_secrets

    meta_parts: list[str] = []
    if include_status_meta:
        code_text = str(exit_code) if exit_code is not None else "?"
        meta_parts.extend([f"status={status}", f"exit_code={code_text}"])
    if stage_label:
        meta_parts.append(stage_label)
    head = f"{prefix}（{', '.join(meta_parts)}）" if meta_parts else prefix
    sid = (session_id or "").strip()
    tail = f" [session={sid}]" if sid else ""

    clean_detail = ""
    if detail and detail.strip():
        clean_detail = " ".join(redact_secrets(detail).split())

    budget = max_len - len(head) - len(tail) - 1
    if clean_detail and budget >= 12:
        if len(clean_detail) > budget:
            clean_detail = clean_detail[: budget - 1] + "…"
        return f"{head}：{clean_detail}{tail}"
    if len(head) + len(tail) > max_len:
        if tail and len(tail) < max_len:
            head_budget = max_len - len(tail)
            clipped_head = (
                head[: head_budget - 1] + "…" if head_budget >= 2 else head[:head_budget]
            )
            return f"{clipped_head}{tail}"
        return f"{head}{tail}"[:max_len]
    return f"{head}{tail}"


def execute_prompt(
    prompt: str,
    timeout: int,
    instructions: str | None = None,
    allowed_tools: list[str] | None = None,
    disallowed_tools: list[str] | None = None,
    cwd: str | None = None,
    title: str | None = None,
    *,
    resume: str | None = None,
    pending: str | None = None,
    schedule_id: str | None = None,
    schedule_name: str | None = None,
    employee_id: str | None = None,
) -> RunOutcome:
    """把一句自然语言任务交给 CoreAgent（frago-core 自己的 agent 循环）去办。

    以前这一类投给 PA，PA 起不来任务就无声地不发生。CoreAgent 是一个跑完就退出的
    子进程，连接由设置页里「CoreAgent」那一行决定，跟命令、配方一样由调度器自己
    拉起、自己收结果。

    ``--output-format json`` 让它结束时只交一行结论，成败、答案、失败类别都在里面，
    这边不用读它的过程。

    **过程另有去处。** 这边这一路只收结论，但 CoreAgent 自己会把每一步写成一份会话记录
    （落在 ``~/.frago/coreagent/sessions/``，形状与 Claude Code 的会话记录一样）。会话编号
    在这里现发、用 ``--session-id`` 交给它，回头连同答复一起记进执行记录——人从那条记录
    点进去，就能看见它中途执行了哪些命令、哪些被拦下。不这么做的话，任务跑完只剩成败与
    耗时，事后要核对它到底做了什么，只能去比对数据前后的变化。

    ``cwd`` 是它干活的目录：命令从这里执行，项目说明（CLAUDE.md 等）也从这里往上找。
    没给就是家目录。两张工具名单原样转交，写法是 Claude Code 的权限规则。

    ``title`` 是这一场在会话页上的名字，给的是这条定时任务自己的名字。不给名字的话，
    左栏摆的是开口第一句——同一条任务每天跑一次，二十行长得一模一样，人分不出哪行是
    哪天的哪条。这一场同时归到「本机管理」那一组：它不是人开的会话，不该堆在未分组区。

    ``resume`` 是上一趟留下的续跑包（见 :mod:`frago.server.services.schedule_resume`），
    ``pending`` 是统一决策收件箱（见 :mod:`frago.decision_inbox`）的人类批示或超期策略提示：
    有一个就摆在任务原文前面，让它接着上次断的地方做、或者照着人的答复办。
    """
    started = time.monotonic()
    if resume or pending:
        prompt = previous_block([s for s in (pending, resume) if s]) + prompt
    from frago.server.services import coreagent_runner

    session_id = coreagent_runner.start_local_ops(title or "定时任务")
    workdir = cwd or str(Path.home())
    onto_svc: Any = None
    try:
        from frago.init.hook_binary import get_binary_name, get_hook_deploy_dir

        binary = get_hook_deploy_dir() / get_binary_name()
        if not binary.exists():
            return RunOutcome(ok=False, kind="prompt", error="frago-core 还没装好（~/.frago/bin 下找不到）")

        clean_emp = str(employee_id or "").strip().lstrip("@") or None
        sched_extra: dict[str, Any] = {"schedule_kind": "prompt"}
        if schedule_id and str(schedule_id).strip():
            sched_extra["schedule_id"] = str(schedule_id).strip()
        if schedule_name and str(schedule_name).strip():
            sched_extra["schedule_name"] = str(schedule_name).strip()
        try:
            from frago.session.service import get_default_session_service

            onto_svc = get_default_session_service()
            onto_svc.launch_agent_session(
                session_id=session_id,
                agent_kernel_id="coreagent",
                origin="schedule",
                initial_prompt=prompt,
                is_worker=False,
                cwd=workdir,
                employee_id=clean_emp,
                extra=sched_extra,
            )
            if clean_emp:
                with contextlib.suppress(Exception):
                    from frago.server.services.employee_usage import invalidate_employee_usage_cache

                    invalidate_employee_usage_cache(clean_emp)
        except Exception:  # noqa: BLE001 — 本体记账失败不应阻断定时任务调度执行
            onto_svc = None
            logger.debug(
                "为定时任务会话 %s 登记 SessionOntology(origin=schedule) 失败",
                session_id,
                exc_info=True,
            )

        cmd = [
            str(binary), "--mode", "agent", "--output-format", "json",
            "--timeout", str(timeout), "--prompt", prompt,
            "--session-id", session_id,
            "--title", title or "定时任务",
        ]
        cmd += ["--cwd", workdir]
        if instructions:
            cmd += ["--instructions", instructions]
        for rule in allowed_tools or []:
            cmd += ["--allowed-tools", rule]
        for rule in disallowed_tools or []:
            cmd += ["--disallowed-tools", rule]

        from frago.server.services.subprocess_utils import get_utf8_env

        proc_env = get_utf8_env()
        proc_env["FRAGO_SESSION_ORIGIN"] = "schedule"
        proc_env["FRAGO_UNATTENDED"] = "1"
        proc_env["FRAGO_SESSION_ID"] = session_id
        proc_env["FRAGO_STOP_CHECK"] = "off"
        proc_env["FRAGO_REVIEW"] = "off"
        if schedule_id and str(schedule_id).strip():
            proc_env["FRAGO_SCHEDULE_ID"] = str(schedule_id).strip()
        if schedule_name and str(schedule_name).strip():
            proc_env["FRAGO_SCHEDULE_NAME"] = str(schedule_name).strip()
        if clean_emp:
            # 轻量巡检归属统筹岗位：仅标注巡检归属环境变量，不注入 FRAGO_EMPLOYEE_ID 以避免自调或角色守卫误拦。
            proc_env["FRAGO_SCHEDULE_OWNER_EMPLOYEE_ID"] = clean_emp

        # CoreAgent 自己按 --timeout 收场并交出那一行结论；这里多等一分钟只是兜底，
        # 防的是它连收场都做不到。
        proc = subprocess.run(
            cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout + 60, cwd=workdir, env=proc_env,
        )
    except subprocess.TimeoutExpired:
        steps, tool_calls = _inspect_session_activity(
            session_id, agent_kernel="coreagent", cwd=workdir
        )
        stage_code, stage_label = _classify_failure_stage(steps, tool_calls)
        err_msg = _format_schedule_failure_error(
            prefix="CoreAgent 执行超时",
            status="timeout",
            exit_code=124,
            detail=f"CoreAgent 超时（{timeout}s 未结束）",
            session_id=session_id,
            stage_label=stage_label,
        )
        _terminate_schedule_session(onto_svc, session_id, ok=False, summary=err_msg)
        return RunOutcome(
            ok=False,
            kind="prompt",
            exit_code=124,
            error=err_msg,
            duration_ms=int((time.monotonic() - started) * 1000),
            payload={
                "error_code": "SCHEDULE_TIMEOUT",
                "failure_stage": stage_code,
                "steps": steps,
                "tool_calls": tool_calls,
                "session_id": session_id,
            },
            session_id=session_id,
        )
    except Exception as e:  # noqa: BLE001
        steps, tool_calls = _inspect_session_activity(
            session_id, agent_kernel="coreagent", cwd=workdir
        )
        stage_code, stage_label = _classify_failure_stage(steps, tool_calls)
        err_msg = _format_schedule_failure_error(
            prefix="CoreAgent 执行异常",
            status="exception",
            exit_code=1,
            detail=str(e),
            session_id=session_id,
            stage_label=stage_label,
        )
        _terminate_schedule_session(onto_svc, session_id, ok=False, summary=err_msg)
        return RunOutcome(
            ok=False,
            kind="prompt",
            exit_code=1,
            error=err_msg,
            duration_ms=int((time.monotonic() - started) * 1000),
            payload={
                "error_code": "PROMPT_EXECUTION_ERROR",
                "failure_stage": stage_code,
                "steps": steps,
                "tool_calls": tool_calls,
                "session_id": session_id,
            },
            session_id=session_id,
        )

    duration = int((time.monotonic() - started) * 1000)
    final = _last_final_line(proc.stdout or "")
    if final is None:
        detail_lines = (proc.stderr or "").strip().splitlines()
        raw_detail = detail_lines[-1] if detail_lines else f"CoreAgent 没交结论，退出码 {proc.returncode}"
        steps, tool_calls = _inspect_session_activity(
            session_id, agent_kernel="coreagent", cwd=workdir
        )
        stage_code, stage_label = _classify_failure_stage(steps, tool_calls)
        err_msg = _format_schedule_failure_error(
            prefix="CoreAgent 未返回结论",
            status="no_final_output",
            exit_code=proc.returncode,
            detail=raw_detail,
            session_id=session_id,
            stage_label=stage_label,
        )
        _terminate_schedule_session(onto_svc, session_id, ok=False, summary=err_msg)
        return RunOutcome(
            ok=False,
            kind="prompt",
            exit_code=proc.returncode,
            stderr=proc.stderr or "",
            error=err_msg,
            duration_ms=duration,
            payload={
                "error_code": "NO_FINAL_OUTPUT",
                "failure_stage": stage_code,
                "steps": steps,
                "tool_calls": tool_calls,
                "session_id": session_id,
            },
            session_id=session_id,
        )

    text = str(final.get("text") or "").strip()
    ok = bool(final.get("ok")) and proc.returncode == 0
    # 答案为空不算办完。新版 CoreAgent 自己会把空答案判成 empty_answer；这一道兜住
    # 还没换新的那一版——旧版把「一个字没说」报成 ok，09-22~09-24 连着三天零提交都记了成功。
    if ok and not text:
        ok = False
        final = {
            **final,
            "error_kind": final.get("error_kind") or "empty_output",
            "error": "CoreAgent 报了成功，但答案是空的——当作没办完",
        }
    err_msg = ""
    if not ok:
        steps, tool_calls = _inspect_session_activity(
            session_id, agent_kernel="coreagent", payload=final, cwd=workdir
        )
        stage_code, stage_label = _classify_failure_stage(steps, tool_calls)
        fail_status = str(final.get("error_kind") or "error")
        raw_detail = str(final.get("error") or final.get("error_kind") or "CoreAgent 没办完")
        err_msg = _format_schedule_failure_error(
            prefix="CoreAgent 执行失败",
            status=fail_status,
            exit_code=proc.returncode,
            detail=raw_detail,
            session_id=session_id,
            stage_label=stage_label,
        )
        final = {
            **final,
            "failure_stage": stage_code,
            "steps": steps,
            "tool_calls": tool_calls,
            "session_id": session_id,
        }
    _terminate_schedule_session(
        onto_svc,
        session_id,
        ok=ok,
        summary=(text[:240] if ok else err_msg),
    )
    return RunOutcome(
        ok=ok,
        kind="prompt",
        exit_code=proc.returncode,
        stdout=text,
        stderr=proc.stderr or "",
        duration_ms=duration,
        error=err_msg,
        digest=_digest(text),
        payload=final,
        session_id=session_id,
    )


def _last_final_line(stdout: str) -> dict[str, Any] | None:
    """CoreAgent 结束时交的那一行结论（新老两种形状都认，见 coreagent_output）。"""
    from frago.server.services.coreagent_output import final_from

    return final_from(stdout)


def _unwrap_inner_payload(inner: Any) -> Any:
    """解包配方数据体：dict / list 直接返回，JSON 字符串尝试反序列化，纯文本包进 raw。"""
    if isinstance(inner, (dict, list)):
        return inner
    if isinstance(inner, str):
        try:
            return json.loads(inner)
        except json.JSONDecodeError:
            return {"raw": inner}
    return {"raw": inner}


def _coerce_payload(result: Any) -> Any:
    """解包 RecipeRunner.run 的返回信封。

    ``RecipeRunner.run`` 的契约形状为 ``{"success": True, "data": <配方 JSON>, ...}``，
    历史上曾误读 ``output`` 键；这里严格优先 ``data``，同时保留对历史 ``output`` 键的兼容。
    若信封显式带 ``data: None`` 且无非空 ``output``，返回空字典以免 ``execution_id`` /
    ``execution_time`` 等运行元信息混入配方载荷与变更指纹。
    """
    if isinstance(result, dict):
        if "data" in result and result["data"] is not None:
            return _unwrap_inner_payload(result["data"])
        if "output" in result and result["output"] is not None:
            return _unwrap_inner_payload(result["output"])
        if "data" in result and result["data"] is None:
            return {}
        return result
    if isinstance(result, str):
        try:
            return json.loads(result)
        except json.JSONDecodeError:
            return {"raw": result}
    return {"raw": str(result)}


def _extract_notify_field(payload: Any) -> str | None:
    """任务自己写的那句话。这是「什么算有新鲜事」的唯一权威。"""
    if not isinstance(payload, dict):
        return None
    for key in ("notify", "summary", "notify_text"):
        v = payload.get(key)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return None


# 每次都会变的字段不能进指纹，否则「有没有变化」永远是「有」。
_VOLATILE_KEYS = frozenset({
    "generated_at", "created_at", "at", "at_local", "timestamp", "elapsed_sec",
    "duration_ms", "last_run_at", "last_run_local", "rate_remaining", "api_cost",
    "pages_fetched", "stopped_reason", "url", "data_dir",
})


def _stable_for_digest(payload: Any, fallback: str) -> str:
    """算指纹前先把「每次都不一样」的字段摘掉。"""
    if not isinstance(payload, dict):
        return fallback
    stable = {k: v for k, v in payload.items() if k not in _VOLATILE_KEYS}
    return json.dumps(stable, ensure_ascii=False, sort_keys=True, default=str)


# --- 该不该通知 -------------------------------------------------------------


@dataclass
class NotifyDecision:
    should: bool
    text: str = ""
    reason: str = ""


def decide_notification(
    schedule: dict[str, Any], outcome: RunOutcome, prev: dict[str, Any],
) -> NotifyDecision:
    """决定这一轮要不要说话、说什么。

    prev 是这条 schedule 上一轮留下的状态（上次指纹、连续失败次数）。
    """
    notify_cfg = schedule.get("notify") or {}
    on = notify_cfg.get("on", "change")
    name = schedule.get("name") or schedule.get("id", "")

    if on == "never":
        return NotifyDecision(False, reason="notify.on=never")

    # --- 失败：永远说话，但收敛 ---
    if not outcome.ok:
        fails = int(prev.get("consecutive_failures", 0)) + 1
        if fails in FAILURE_ESCALATION_POINTS:
            detail = (outcome.error or outcome.stderr or "（没有错误信息）")[:NOTIFY_EXCERPT_LIMIT]
            times = "" if fails == 1 else f"（已连续失败 {fails} 次）"
            return NotifyDecision(
                True,
                f"❌ 定时任务「{name}」失败{times}\n{detail}",
                reason=f"failure #{fails}",
            )
        return NotifyDecision(False, reason=f"failure #{fails} 收敛中")

    # --- 从失败恢复：一定说话，否则人不知道什么时候可以停止担心 ---
    if int(prev.get("consecutive_failures", 0)) > 0 and on != "failure":
        prior = prev["consecutive_failures"]
        # Recipes opt in through notify_text; their raw output is not a recovery notice.
        notify_text = (outcome.notify_text or "").strip()
        stdout_text = (outcome.stdout or "").strip() if outcome.kind != "recipe" else ""
        body = notify_text or stdout_text
        tail = _notification_excerpt(body or "本轮已正常完成")
        return NotifyDecision(
            True,
            f"✅ 定时任务「{name}」恢复正常（此前连续失败 {prior} 次）\n{tail}",
            reason="recovered",
        )

    if on == "failure":
        return NotifyDecision(False, reason="notify.on=failure 且本轮成功")

    if on == "always":
        return NotifyDecision(
            True, _success_text(name, outcome, always=True), reason="notify.on=always",
        )

    # --- on=change：任务自己说了算 ---
    if outcome.kind == "recipe":
        if outcome.notify_text:
            return NotifyDecision(True, f"「{name}」{outcome.notify_text}", reason="recipe 报了 notify")
        return NotifyDecision(False, reason="recipe 没报 notify，视为无新鲜事")

    # 命令：输出指纹变了才说话。首轮没有基线，不说话，只记指纹。
    prev_digest = prev.get("last_digest")
    if not prev_digest:
        return NotifyDecision(False, reason="首轮，只记基线不通知")
    if outcome.digest != prev_digest:
        return NotifyDecision(
            True, _success_text(name, outcome, always=False), reason="输出与上次不同",
        )
    return NotifyDecision(False, reason="输出与上次相同")


def _success_text(name: str, outcome: RunOutcome, *, always: bool) -> str:
    head = f"「{name}」" + ("本轮完成" if always else "输出有变化")
    body = (outcome.notify_text or "").strip() or (outcome.stdout or "").strip() or "（无输出）"
    return f"{head}\n{_notification_excerpt(body)}"


def _notification_excerpt(body: str) -> str:
    if len(body) > NOTIFY_EXCERPT_LIMIT:
        return body[:NOTIFY_EXCERPT_LIMIT] + "…（已截断，完整结果见任务产出）"
    return body


def human_span(delta: timedelta) -> str:
    """将时间跨度格式化为简洁中文时长。"""
    secs = max(0, int(delta.total_seconds()))
    if secs >= 3600:
        hours = secs / 3600
        return f"{hours:.0f} 小时"
    minutes = max(1, round(secs / 60)) if secs > 0 else 0
    return f"{minutes} 分钟"


def staleness_text(
    schedule: dict[str, Any],
    overdue: timedelta,
    *,
    now: datetime | None = None,
) -> str:
    name = schedule.get("name") or schedule.get("id", "")
    over_span = human_span(overdue)
    last_ok = schedule.get("last_success_at")
    gap_part = ""
    if now is not None:
        ref = _parse_staleness_ref(schedule)
        if ref is not None:
            now_naive = now.replace(tzinfo=None)
            gap = max(timedelta(0), now_naive - ref)
            gap_label = "距上次成功" if last_ok else "距创建"
            gap_part = f"（{gap_label} {human_span(gap)}）"
    return (
        f"⚠️ 定时任务「{name}」已超过容忍线 {over_span} 没有成功运行{gap_part}。\n"
        f"最后一次成功：{last_ok or '从来没有成功过'}。\n"
        f"这条提醒本身说明调度器还活着——不跑的是这个任务，去看 "
        f"frago schedule history {schedule.get('id')}。"
    )


# --- 投递 ------------------------------------------------------------------


def _resolve_channel_names() -> list[str]:
    try:
        raw = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return []
    channels = (raw.get("task_ingestion") or {}).get("channels") or []
    return [c.get("name") for c in channels if c.get("name")]


def deliver(
    schedule: dict[str, Any], text: str, pa_enqueue: Any = None,
) -> dict[str, Any]:
    """把一条通知推出去。

    三种落点，按「人在哪儿看」选：

    - 已配置的 channel（飞书、语音……）：复用 channel 的 notify recipe，
      也就是 PA 回话走的那条出站路。这是默认且推荐的。
    - ``desktop``：本机系统通知。没有配 channel 时的兜底。
    - ``pa``：投给常驻 agent，让它读到这件事并可以接着做点什么。
      注意这跟旧架构的区别——这里 agent 是通知的**消费者**，不是执行的必经之路。
    """
    cfg = schedule.get("notify") or {}
    target = cfg.get("to") or "desktop"
    context = cfg.get("context") or {}

    if target == "pa":
        if not pa_enqueue:
            return {"status": "error", "error": "PA 队列不可用"}
        return {"status": "queued", "target": "pa", "message": text}

    if target == "desktop":
        return _deliver_desktop(schedule, text)

    if target in _resolve_channel_names():
        try:
            from frago.server.services.task_lifecycle import TaskLifecycle

            r = TaskLifecycle().deliver(
                channel=target,
                reply_params={"text": text},
                reply_context=context,
            )
            if not isinstance(r, dict):
                return {
                    "status": "error",
                    "target": target,
                    "error": f"invalid channel delivery response ({type(r).__name__})",
                }
            result = {"status": r.get("status", "ok"), "target": target}
            if result["status"] != "ok":
                from frago.session.ask import redact_secrets

                for key in ("error", "reason"):
                    detail = r.get(key)
                    if isinstance(detail, str) and detail.strip():
                        result[key] = redact_secrets(detail)
            return result
        except Exception as e:  # noqa: BLE001
            logger.exception("[schedule] deliver via channel %s failed", target)
            from frago.session.ask import redact_secrets

            return {"status": "error", "target": target, "error": redact_secrets(str(e))}

    return {
        "status": "error",
        "target": target,
        "error": f"通知落点 '{target}' 不是已配置的 channel，也不是 desktop / pa。"
                 f" 现有 channel：{_resolve_channel_names() or '（一个都没配）'}",
    }


def _deliver_desktop(schedule: dict[str, Any], text: str) -> dict[str, Any]:
    """本机系统通知。macOS 走 osascript，Linux 走 notify-send。"""
    title = f"frago · {schedule.get('name') or '定时任务'}"
    body = text.replace("\n", " ")[:240]
    try:
        if shutil.which("osascript"):
            subprocess.run(
                ["osascript", "-e",
                 f'display notification {json.dumps(body)} with title {json.dumps(title)}'],
                capture_output=True, timeout=15,
            )
            return {"status": "ok", "target": "desktop"}
        if shutil.which("notify-send"):
            subprocess.run(["notify-send", title, body], capture_output=True, timeout=15)
            return {"status": "ok", "target": "desktop"}
    except Exception as e:  # noqa: BLE001
        return {"status": "error", "target": "desktop", "error": str(e)}
    return {"status": "error", "target": "desktop", "error": "本机没有可用的系统通知命令"}


def _coerce_dt(value: datetime | str | None) -> datetime:
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    if isinstance(value, str) and value.strip():
        try:
            return datetime.fromisoformat(value.strip()).replace(tzinfo=None)
        except ValueError:
            pass
    return datetime.now()


def _resolve_employee_label(employee_id: str, employee_title: str | None = None) -> str:
    if employee_title and employee_title.strip():
        return employee_title.strip()
    clean_id = employee_id.strip()
    if not clean_id:
        return ""
    try:
        from frago.employee.store import get_post

        rec = get_post(clean_id)
        if rec is not None and getattr(rec, "title", ""):
            return str(rec.title).strip()
    except Exception:  # noqa: BLE001
        pass
    return f"@{clean_id}"


def render_session_title(
    schedule: dict[str, Any],
    *,
    triggered_at: datetime | str | None = None,
    seq: int | None = None,
    employee_title: str | None = None,
) -> str:
    """按模板渲染本次定时触发对应的会话标题。

    支持变量：{date}（MM-DD）、{weekday}（周几）、{employee}（员工岗位名）、
    {schedule_name}（定时任务名）、{seq}（累计序号，如配合 #{seq} 使用）。
    """
    dt = _coerce_dt(triggered_at)
    emp_id = str(schedule.get("employee_id") or "").strip()
    kind = str(
        schedule.get("kind")
        or (
            "employee"
            if emp_id
            else "recipe"
            if (schedule.get("recipe") or schedule.get("recipe_name"))
            else "command"
            if schedule.get("command")
            else "prompt"
        )
    )
    name = str(schedule.get("name") or schedule.get("id") or "").strip()
    tpl = str(schedule.get("session_title_template") or "").strip()
    if not tpl:
        if kind == "employee":
            tpl = DEFAULT_EMPLOYEE_TITLE_TEMPLATE
        else:
            return f"定时任务：{name}" if name else "定时任务"

    if seq is None:
        seq_val = max(
            int(schedule.get("run_count") or 0),
            len(schedule.get("history") or []) + 1,
        )
    else:
        seq_val = max(1, int(seq))

    emp_label = _resolve_employee_label(emp_id, employee_title) if emp_id else (name or kind)
    tokens = {
        "{date}": dt.strftime("%m-%d"),
        "{weekday}": _WEEKDAYS_ZH[dt.weekday()],
        "{employee}": emp_label,
        "{schedule_name}": name or str(schedule.get("id") or ""),
        "{seq}": str(seq_val),
    }
    rendered = tpl
    for k, v in tokens.items():
        rendered = rendered.replace(k, v)
    return " ".join(rendered.split())[:120]


def _resolve_employee_workdir(record: Any, override_cwd: str | None) -> str:
    raw = str(override_cwd or getattr(record, "cwd", "") or "").strip()
    if not raw:
        fallback = Path.home() / ".frago"
        fallback.mkdir(parents=True, exist_ok=True)
        return str(fallback)
    expanded = str(Path(raw).expanduser())
    cwd_path = Path(expanded)
    frago_root = (Path.home() / ".frago").resolve()
    with contextlib.suppress(OSError):
        resolved = cwd_path.resolve()
        if resolved == frago_root or frago_root in resolved.parents:
            cwd_path.mkdir(parents=True, exist_ok=True)
    return expanded


def _build_employee_schedule_prompt(
    record: Any,
    task_prompt: str,
    *,
    schedule_id: str = "",
    pending: str | None = None,
) -> str:
    from frago.employee.service import EmployeeOntologyService
    from frago.skills.skill_prompt import embed_skills, load_skills

    svc = EmployeeOntologyService()
    context_block = svc.build_business_context_block(
        record.member_post_id,
        reporting_audience="human_brief",
    )
    body = (task_prompt or "").strip() or "请按你的岗位职责执行例行巡检并汇报关键结果。"
    task_section = f"{previous_block([pending])}{body}" if pending else body
    prompt = (
        f"{context_block}\n\n"
        f"【定时任务无人值守触发（来源: schedule:{schedule_id or 'native'}）】\n"
        f"{task_section}\n\n"
        "执行要求：\n"
        "1. 基于你管辖的业务数据底账、知识域、配方工具链与近期会话脉络完成本次任务。\n"
        "2. 当前处于无人值守定时触发模式（FRAGO_UNATTENDED=1），若遇必须人类授权的高危动作或缺失依据，"
        "不得阻塞等待，请明确记录待拍板事项后汇总交付。\n"
        "3. 若需调配你名下的配方或普通 worker，可先行执行并等待其完结后再汇总最终结论。"
    )
    effective_skills = list(getattr(record, "skills", None) or [])
    if effective_skills:
        with contextlib.suppress(Exception):
            loaded = load_skills(effective_skills)
            prompt = embed_skills(prompt, loaded, user_text=body)
    return prompt


def _safe_session_service() -> Any | None:
    """返回安全的 SessionOntologyService：单测未替换默认路径时不污染本机真实台账。"""
    try:
        from frago.session.service import get_default_session_service
        from frago.session.store import DEFAULT_SESSION_STORE_PATH

        onto_svc = get_default_session_service()
        if os.environ.get("PYTEST_CURRENT_TEST") and onto_svc.store.store_path == DEFAULT_SESSION_STORE_PATH:
            return None
        return onto_svc
    except Exception:  # noqa: BLE001
        return None


def _set_session_title_safe(session_id: str, title: str, agent_kernel: str) -> None:
    if not session_id or not title:
        return
    if os.environ.get("PYTEST_CURRENT_TEST") and os.environ.get("FRAGO_SCHEDULE_WRITE_TITLES") != "1":
        return
    with contextlib.suppress(Exception):
        from frago.agent_driver.driver import runs_on_kernel
        from frago.server.services import workbench_titles

        family = "coreagent" if runs_on_kernel(agent_kernel) else agent_kernel
        workbench_titles.set_title(session_id, title, family=family)


def _wait_for_employee_children(
    session_id: str,
    *,
    deadline: float,
    poll_interval_s: float = 0.1,
    callback_settle_grace_s: float = 30.0,
) -> tuple[bool, str | None]:
    """多跳等待屏障：若员工在首轮里异步派发了子 worker，等到所有未结子派发收口。

    当全部子 worker 已实际完工退出（无 pending/running），但回执因父会话终态等原因
    在 ``callback_settle_grace_s`` 内仍无法投递时，不再死等到 7200s 超时，直接按子任务
    实际产物收口（有成功产出即判 settled=True 并返回产物）。

    Returns:
        ``(settled, cascaded_text)``。若到达 ``deadline`` 时仍有未结子派发或队列忙碌，
        返回 ``(False, None)``，交由超时强杀收尾链路处理。
    """
    from frago.session import async_dispatch

    bound_sid = async_dispatch._resolve_bound_session_id(session_id)[0]
    target_sid = bound_sid or session_id

    has_pending = async_dispatch.has_pending_async_work(target_sid)
    all_jobs = async_dispatch.list_dispatch_jobs(caller_session_id=target_sid, active_only=False)
    if not has_pending and not all_jobs:
        return True, None

    from frago.server.services import workbench_queue

    def _is_unsettled() -> bool:
        if async_dispatch.has_pending_async_work(target_sid):
            return True
        queued = False
        with contextlib.suppress(Exception):
            queued = len(workbench_queue.list_queue(target_sid)) > 0
        busy = False
        with contextlib.suppress(Exception):
            busy = workbench_queue.is_session_busy(target_sid)
        return queued or busy

    def _all_children_finished_execution(jobs: list[Any]) -> bool:
        if not jobs:
            return False
        return all(getattr(j, "status", None) not in ("pending", "running") for j in jobs)

    idle_streak = 0
    all_done_since: float | None = None
    last_retry_at: float = 0.0
    settled_by_child_outputs: str | None = None

    while time.monotonic() < deadline:
        if not _is_unsettled():
            idle_streak += 1
            if idle_streak >= 2:
                break
            all_done_since = None
        else:
            idle_streak = 0
            cur_jobs = async_dispatch.list_dispatch_jobs(caller_session_id=target_sid, active_only=False)
            if _all_children_finished_execution(cur_jobs):
                now_m = time.monotonic()
                if all_done_since is None:
                    all_done_since = now_m
                # 周期性主动推动一次回执投递，避免单次失败后永久滞留
                if now_m - last_retry_at >= max(1.0, poll_interval_s * 5):
                    last_retry_at = now_m
                    with contextlib.suppress(Exception):
                        from frago.server.services import callback_inbox_dispatcher

                        callback_inbox_dispatcher.try_deliver_callback_inbox(target_sid)
                if now_m - all_done_since >= max(0.0, float(callback_settle_grace_s)):
                    # 所有子 worker 已实际执行完毕，但回执在宽限期内仍无法投回父会话；
                    # 若已有明确成功产物则以子产物收口，避免死等到 7200s 误判失败。
                    outputs = [
                        j.output.strip()
                        for j in cur_jobs
                        if getattr(j, "status", None) == "completed"
                        and getattr(j, "output", None)
                        and j.output.strip()
                    ]
                    if outputs:
                        logger.warning(
                            "[schedule_executor] %s 子任务均已完工但回执未能在 %.1fs 内送达，直接按子任务产物收口",
                            target_sid,
                            callback_settle_grace_s,
                        )
                        settled_by_child_outputs = "\n\n".join(outputs)
                        break
            else:
                all_done_since = None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(poll_interval_s, remaining))

    if settled_by_child_outputs is not None:
        return True, settled_by_child_outputs

    if _is_unsettled():
        return False, None

    latest_text = async_dispatch._extract_latest_assistant_output(target_sid)
    if latest_text:
        return True, latest_text

    child_jobs = async_dispatch.list_dispatch_jobs(caller_session_id=target_sid, active_only=False)
    child_outputs = [j.output.strip() for j in child_jobs if j.output and j.output.strip()]
    if child_outputs:
        return True, "\n\n".join(child_outputs)
    return True, None


@dataclass(frozen=True)
class _EmployeeExecutionHandle:
    """显式解耦「对外唯一本体会话编号」与「底层终端会话句柄名」。

    - ``canonical_session_id``：面向会话本体账本（``session-ontology-store.json``）、
      调度历史与会话清单的唯一规范会话编号（如 claude 经 ``uuid5`` 换算后的真实编号）。
    - ``tmux_session_name``：底层 tmux 会话句柄名（如 ``frago-agent-{raw_sid}``），仅用于
      超时强杀与终端进程回收；内置内核无独立 tmux 句柄名覆盖时为 ``None``。
    """

    canonical_session_id: str
    tmux_session_name: str | None = None


def _cleanup_employee_timeout(
    session_id: str,
    agent_kernel: str,
    timeout: int,
    onto_svc: Any,
    *,
    summary: str,
    tmux_session_name: str | None = None,
) -> None:
    """超时强杀连带收尾：清理员工会话进程、并作废/强杀所有未结子派发，防止假绿灯与僵尸子会话。"""
    from frago.agent_driver.driver import runs_on_kernel
    from frago.agent_driver.tmux_session import tmux_name_for
    from frago.session import async_dispatch

    with contextlib.suppress(Exception):
        if runs_on_kernel(agent_kernel):
            from frago.server.services import coreagent_runner

            coreagent_runner.stop(session_id, by="schedule_timeout")
    target_tmux = (tmux_session_name or "").strip() or tmux_name_for(session_id)
    with contextlib.suppress(Exception):
        from frago.server.services import tmux_sessions_service

        tmux_sessions_service.close_sessions([target_tmux])

    caller_ids = [session_id]
    with contextlib.suppress(Exception):
        bound_sid = async_dispatch._resolve_bound_session_id(session_id)[0]
        if bound_sid and bound_sid not in caller_ids:
            caller_ids.append(bound_sid)

    seen_job_ids: set[str] = set()
    for caller_sid in caller_ids:
        with contextlib.suppress(Exception):
            active_jobs = async_dispatch.list_dispatch_jobs(caller_session_id=caller_sid, active_only=True)
            for job in active_jobs:
                if job.job_id in seen_job_ids:
                    continue
                seen_job_ids.add(job.job_id)
                # Issue #145: 必须先持锁写入 superseded 终态并原子落盘，再强杀子会话，
                # 避免后台 watcher 在作废标记落盘前被强杀事件抢跑并覆写状态。
                with contextlib.suppress(Exception):
                    async_dispatch._mark_job_superseded(
                        job,
                        superseded_by=f"schedule_timeout:{timeout}s",
                        close_stale_agy=False,
                    )
                target_sid = str(getattr(job, "target_session_id", "") or "").strip()
                if target_sid:
                    with contextlib.suppress(Exception):
                        from frago.server.services import coreagent_runner

                        coreagent_runner.stop(target_sid, by="schedule_timeout")
                    with contextlib.suppress(Exception):
                        from frago.server.services import tmux_sessions_service

                        tmux_sessions_service.close_sessions([f"frago-agent-{target_sid}"])
                    _terminate_schedule_session(onto_svc, target_sid, ok=False, summary=summary)

    _terminate_schedule_session(onto_svc, session_id, ok=False, summary=summary)


def execute_employee(
    schedule: dict[str, Any],
    *,
    timeout: int = 7200,
    triggered_at: datetime | str | None = None,
    seq: int | None = None,
    pending: str | None = None,
) -> RunOutcome:
    """以原生绑定方式调度一位数字员工完成本轮任务。

    - 解析 `EmployeePostResource`（`employee_id`），缺失时返回结构化失败提示（不崩溃）；
    - 自动带入员工 `cwd`、`<frago-employee>` 业务语境与 `skills`；
    - 注入 `FRAGO_SESSION_ORIGIN=schedule`、`FRAGO_UNATTENDED=1`、`FRAGO_STOP_CHECK=off`、`FRAGO_REVIEW=off`
      及 `FRAGO_AGENT_ROLE=employee`、`FRAGO_EMPLOYEE_ID`；
    - 渲染动态会话标题并写入会话标题台账；
    - 经过多跳等待屏障，确保首轮异步派发的所有子 worker 全部收口；
    - 任一阶段超时均强杀员工与未结子派发，返回 `SCHEDULE_TIMEOUT` 失败结果。
    """
    started = time.monotonic()
    employee_id = str(schedule.get("employee_id") or "").strip()
    if not employee_id:
        fallback_title = render_session_title(schedule, triggered_at=triggered_at, seq=seq)
        return RunOutcome(
            ok=False,
            kind="employee",
            exit_code=1,
            error="定时任务未配置绑定的数字员工 ID（employee_id 为空）",
            duration_ms=int((time.monotonic() - started) * 1000),
            payload={"error_code": "EMPLOYEE_NOT_FOUND", "employee_id": ""},
            session_title=fallback_title,
        )

    from frago.employee.store import get_post

    record = get_post(employee_id)
    if record is None:
        fallback_title = render_session_title(
            schedule,
            triggered_at=triggered_at,
            seq=seq,
            employee_title=f"@{employee_id}",
        )
        return RunOutcome(
            ok=False,
            kind="employee",
            exit_code=1,
            error=f"绑定的数字员工 @{employee_id} 不存在或已被删除，请在任务详情中重新指派员工",
            duration_ms=int((time.monotonic() - started) * 1000),
            payload={"error_code": "EMPLOYEE_NOT_FOUND", "employee_id": employee_id},
            session_title=fallback_title,
        )

    session_title = render_session_title(
        schedule,
        triggered_at=triggered_at,
        seq=seq,
        employee_title=record.title or f"@{record.member_post_id}",
    )
    # 员工入口的 P2 > P3：岗位显式专配固定（pinned）用它的内核，跟随档
    # （follow_main，含历史无 kernel_mode 的文件）落到全局默认主 Agent。
    # 定时任务是**非交互式**入口：默认那一家跑不起来时报错中断，绝不静默换核——
    # 没有人当场看见警示条，悄悄换一家等于让用户以为在用 X 跑批、实际跑在别家。
    from frago.init.agent_core import (
        AgentKernelUnavailable,
        enforce_role_kernel,
        role_kernel_decision,
    )

    try:
        agent_kernel = enforce_role_kernel(
            role_kernel_decision(
                "main",
                employee_kernel=str(getattr(record, "agent_kernel", "") or ""),
                employee_kernel_mode=str(getattr(record, "kernel_mode", "") or ""),
            )
        )
    except AgentKernelUnavailable as exc:
        return RunOutcome(
            ok=False,
            kind="employee",
            exit_code=3,
            error=(
                f"{exc}；定时员工任务已中断。请在设置页更换「默认主 Agent」，"
                "或把该岗位改为岗位专配固定并选一家本机可用的内核"
            ),
            duration_ms=int((time.monotonic() - started) * 1000),
            payload={"error_code": "AGENT_KERNEL_UNAVAILABLE", "agent_kernel": exc.kernel},
            session_title=session_title,
        )

    workdir = _resolve_employee_workdir(record, schedule.get("cwd"))
    schedule_id = str(schedule.get("id") or "").strip()
    schedule_name = str(schedule.get("name") or "").strip()
    prompt = _build_employee_schedule_prompt(
        record,
        str(schedule.get("prompt") or ""),
        schedule_id=schedule_id,
        pending=pending,
    )

    effective_timeout = max(1, int(timeout or 7200))
    deadline = started + float(effective_timeout)
    onto_svc = _safe_session_service()

    from frago.agent_driver import SessionLauncher
    from frago.agent_driver.driver import resolve_canonical_session_id, runs_on_kernel
    from frago.agent_driver.tmux_session import tmux_name_for

    exec_handle: _EmployeeExecutionHandle | None = None
    real_sid = ""
    turn_status = "error"
    answer_text = ""
    turn_raw_delta = ""

    base_env = {
        "FRAGO_SESSION_ORIGIN": "schedule",
        "FRAGO_UNATTENDED": "1",
        "FRAGO_STOP_CHECK": "off",
        "FRAGO_REVIEW": "off",
        "FRAGO_AGENT_ROLE": "employee",
        "FRAGO_EMPLOYEE_ID": record.member_post_id,
    }
    if record.role_type:
        base_env["FRAGO_EMPLOYEE_ROLE_TYPE"] = record.role_type
    if schedule_id:
        base_env["FRAGO_SCHEDULE_ID"] = schedule_id
    if schedule_name:
        base_env["FRAGO_SCHEDULE_NAME"] = schedule_name

    try:
        if runs_on_kernel(agent_kernel):
            from frago.agent_driver import kernel_backend

            real_sid = kernel_backend.new_session_id()
            exec_handle = _EmployeeExecutionHandle(
                canonical_session_id=real_sid,
                tmux_session_name=None,
            )
            base_env["FRAGO_SESSION_ID"] = real_sid
            if onto_svc is not None:
                with contextlib.suppress(Exception):
                    onto_svc.launch_agent_session(
                        session_id=real_sid,
                        agent_kernel_id=agent_kernel,
                        origin="schedule",
                        initial_prompt=prompt[:240],
                        is_worker=False,
                        cwd=workdir,
                        employee_id=record.member_post_id,
                        extra={
                            "schedule_id": schedule_id or None,
                            "schedule_name": schedule_name or None,
                            "schedule_kind": "employee",
                        },
                    )
            with contextlib.suppress(Exception):
                from frago.server.services.employee_usage import invalidate_employee_usage_cache

                invalidate_employee_usage_cache(record.member_post_id)
            _set_session_title_safe(real_sid, session_title, agent_kernel)
            rem = max(0.1, deadline - time.monotonic())
            turn = kernel_backend.run_turn(
                prompt,
                session_id=real_sid,
                cwd=workdir,
                timeout_s=rem,
                env=base_env,
            )
            turn_status = str(turn.status or "ok")
            answer_text = str(turn.text or "").strip()
            turn_raw_delta = str(getattr(turn, "raw_delta", "") or "").strip()
        else:
            raw_sid = str(uuid.uuid4())
            # 启动前即显式分离「底层 tmux 句柄名」与「对外唯一规范会话编号」，确保异常/超时
            # 清理都能精准命中真实终端句柄（frago-agent-{raw_sid}），绝不与换算后编号混用。
            canonical_sid = resolve_canonical_session_id(
                agent_kernel, raw_sid, native_session_id=False
            )
            exec_handle = _EmployeeExecutionHandle(
                canonical_session_id=canonical_sid,
                tmux_session_name=tmux_name_for(raw_sid),
            )
            real_sid = exec_handle.canonical_session_id
            rem = max(0.1, deadline - time.monotonic())
            res = SessionLauncher().run(
                prompt,
                agent_type=agent_kernel,
                session_id=raw_sid,
                native_session_id=False,
                cwd=workdir,
                env=base_env,
                timeout_s=rem,
                persist_turn=True,
                source="schedule-employee",
            )
            resolved_canonical = (
                getattr(res, "canonical_session_id", None)
                or resolve_canonical_session_id(
                    agent_kernel, raw_sid, native_session_id=False
                )
            )
            resolved_tmux = getattr(res, "tmux_name", None) or exec_handle.tmux_session_name
            exec_handle = _EmployeeExecutionHandle(
                canonical_session_id=resolved_canonical,
                tmux_session_name=resolved_tmux,
            )
            real_sid = exec_handle.canonical_session_id
            if onto_svc is not None:
                with contextlib.suppress(Exception):
                    onto_svc.launch_agent_session(
                        session_id=real_sid,
                        agent_kernel_id=agent_kernel,
                        origin="schedule",
                        initial_prompt=prompt[:240],
                        is_worker=False,
                        cwd=workdir,
                        employee_id=record.member_post_id,
                        extra={
                            "schedule_id": schedule_id or None,
                            "schedule_name": schedule_name or None,
                            "schedule_kind": "employee",
                        },
                    )
            with contextlib.suppress(Exception):
                from frago.server.services.employee_usage import invalidate_employee_usage_cache

                invalidate_employee_usage_cache(record.member_post_id)
            _set_session_title_safe(real_sid, session_title, agent_kernel)
            turn_status = str(res.status or "ok")
            answer_text = str(res.text or "").strip()
            turn_raw_delta = str(getattr(res, "raw_delta", "") or "").strip()
    except Exception as exc:  # noqa: BLE001
        steps, tool_calls = _inspect_session_activity(
            real_sid, agent_kernel=agent_kernel, cwd=workdir
        )
        stage_code, stage_label = _classify_failure_stage(steps, tool_calls)
        err_msg = _format_schedule_failure_error(
            prefix=f"数字员工 @{employee_id} 执行异常",
            status="exception",
            exit_code=1,
            detail=str(exc),
            session_id=real_sid,
            stage_label=stage_label,
        )
        if real_sid:
            _cleanup_employee_timeout(
                real_sid,
                agent_kernel,
                effective_timeout,
                onto_svc,
                summary=err_msg,
                tmux_session_name=exec_handle.tmux_session_name if exec_handle else None,
            )
        return RunOutcome(
            ok=False,
            kind="employee",
            exit_code=1,
            error=err_msg,
            duration_ms=int((time.monotonic() - started) * 1000),
            payload={
                "error_code": "EMPLOYEE_EXECUTION_ERROR",
                "employee_id": employee_id,
                "failure_stage": stage_code,
                "steps": steps,
                "tool_calls": tool_calls,
                "session_id": real_sid,
            },
            session_id=real_sid,
            session_title=session_title,
        )

    if turn_status == "timeout":
        steps, tool_calls = _inspect_session_activity(
            real_sid, agent_kernel=agent_kernel, cwd=workdir
        )
        stage_code, stage_label = _classify_failure_stage(steps, tool_calls)
        err_msg = _format_schedule_failure_error(
            prefix=f"员工定时任务 @{employee_id} 超时",
            status="timeout",
            exit_code=1,
            detail=f"{effective_timeout}s 未完成",
            session_id=real_sid,
            stage_label=stage_label,
        )
        _cleanup_employee_timeout(
            real_sid,
            agent_kernel,
            effective_timeout,
            onto_svc,
            summary=err_msg,
            tmux_session_name=exec_handle.tmux_session_name if exec_handle else None,
        )
        return RunOutcome(
            ok=False,
            kind="employee",
            exit_code=1,
            error=err_msg,
            duration_ms=int((time.monotonic() - started) * 1000),
            payload={
                "error_code": "SCHEDULE_TIMEOUT",
                "employee_id": employee_id,
                "session_id": real_sid,
                "failure_stage": stage_code,
                "steps": steps,
                "tool_calls": tool_calls,
            },
            session_id=real_sid,
            session_title=session_title,
        )

    if turn_status == "needs_input":
        from frago.agent_driver.tmux_session import kernel_error_excerpt
        from frago.session.ask import redact_secrets

        raw_reason = answer_text
        if not raw_reason and turn_raw_delta:
            raw_reason = kernel_error_excerpt(turn_raw_delta)
            if not raw_reason:
                tail_lines = [ln.strip() for ln in turn_raw_delta.splitlines() if ln.strip()]
                raw_reason = " | ".join(tail_lines[-2:])[:200]
        clean_reason = redact_secrets(raw_reason).strip() if raw_reason else ""
        steps, tool_calls = _inspect_session_activity(
            real_sid, agent_kernel=agent_kernel, cwd=workdir
        )
        stage_code, stage_label = _classify_failure_stage(steps, tool_calls)
        err_msg = _format_schedule_failure_error(
            prefix=f"数字员工 @{employee_id} 等待人工介入",
            status="needs_input",
            exit_code=2,
            detail=clean_reason,
            session_id=real_sid,
            stage_label=f"可能触发登录失效、鉴权失败或交互确认，{stage_label}",
            include_status_meta=False,
        )
        _terminate_schedule_session(onto_svc, real_sid, ok=False, summary=err_msg)
        return RunOutcome(
            ok=False,
            kind="employee",
            exit_code=2,
            error=err_msg,
            duration_ms=int((time.monotonic() - started) * 1000),
            payload={
                "error_code": "EMPLOYEE_NEEDS_INPUT",
                "employee_id": employee_id,
                "status": "needs_input",
                "session_id": real_sid,
                "reason": clean_reason,
                "failure_stage": stage_code,
                "steps": steps,
                "tool_calls": tool_calls,
            },
            session_id=real_sid,
            session_title=session_title,
        )

    if turn_status in ("error", "failed"):
        from frago.agent_driver.tmux_session import kernel_error_excerpt

        raw_detail = answer_text
        if not raw_detail and turn_raw_delta:
            raw_detail = kernel_error_excerpt(turn_raw_delta)
        steps, tool_calls = _inspect_session_activity(
            real_sid, agent_kernel=agent_kernel, cwd=workdir
        )
        stage_code, stage_label = _classify_failure_stage(steps, tool_calls)
        err_msg = _format_schedule_failure_error(
            prefix=f"数字员工 @{employee_id} 执行失败",
            status=turn_status,
            exit_code=1,
            detail=raw_detail or f"返回异常状态 {turn_status}",
            session_id=real_sid,
            stage_label=stage_label,
        )
        _terminate_schedule_session(onto_svc, real_sid, ok=False, summary=err_msg)
        return RunOutcome(
            ok=False,
            kind="employee",
            exit_code=1,
            error=err_msg,
            duration_ms=int((time.monotonic() - started) * 1000),
            payload={
                "error_code": "EMPLOYEE_TURN_FAILED",
                "employee_id": employee_id,
                "status": turn_status,
                "session_id": real_sid,
                "failure_stage": stage_code,
                "steps": steps,
                "tool_calls": tool_calls,
            },
            session_id=real_sid,
            session_title=session_title,
        )

    # 多跳等待屏障：若员工在首轮里异步派发了子 worker，必须等到所有未结子派发收口
    settled, cascaded_text = _wait_for_employee_children(real_sid, deadline=deadline)
    if not settled:
        detail_suffix = ""
        with contextlib.suppress(Exception):
            from frago.session import async_dispatch

            stuck = async_dispatch.list_dispatch_jobs(caller_session_id=real_sid, active_only=False)
            if stuck:
                summary_bits = [
                    f"{j.job_id}(status={j.status},delivery={getattr(j, 'delivery_state', None) or '?'})"
                    for j in stuck[:3]
                ]
                detail_suffix = "：" + ", ".join(summary_bits)
        steps, tool_calls = _inspect_session_activity(
            real_sid, agent_kernel=agent_kernel, cwd=workdir
        )
        stage_code, stage_label = _classify_failure_stage(steps, tool_calls)
        err_msg = _format_schedule_failure_error(
            prefix=f"员工定时任务 @{employee_id} 超时",
            status="timeout",
            exit_code=1,
            detail=f"{effective_timeout}s 内未完成子派发收口{detail_suffix}",
            session_id=real_sid,
            stage_label=stage_label,
        )
        _cleanup_employee_timeout(
            real_sid,
            agent_kernel,
            effective_timeout,
            onto_svc,
            summary=err_msg,
            tmux_session_name=exec_handle.tmux_session_name if exec_handle else None,
        )
        return RunOutcome(
            ok=False,
            kind="employee",
            exit_code=1,
            error=err_msg,
            duration_ms=int((time.monotonic() - started) * 1000),
            payload={
                "error_code": "SCHEDULE_TIMEOUT",
                "employee_id": employee_id,
                "session_id": real_sid,
                "failure_stage": stage_code,
                "steps": steps,
                "tool_calls": tool_calls,
            },
            session_id=real_sid,
            session_title=session_title,
        )

    final_text = (cascaded_text or answer_text).strip()
    if not final_text:
        from frago.agent_driver.tmux_session import kernel_error_excerpt

        raw_detail = kernel_error_excerpt(turn_raw_delta) if turn_raw_delta else ""
        steps, tool_calls = _inspect_session_activity(
            real_sid, agent_kernel=agent_kernel, cwd=workdir
        )
        stage_code, stage_label = _classify_failure_stage(steps, tool_calls)
        err_msg = _format_schedule_failure_error(
            prefix=f"数字员工 @{employee_id} 本轮未返回有效答复",
            status="empty_output",
            exit_code=1,
            detail=raw_detail or "无最终文本产出",
            session_id=real_sid,
            stage_label=stage_label,
        )
        _terminate_schedule_session(onto_svc, real_sid, ok=False, summary=err_msg)
        return RunOutcome(
            ok=False,
            kind="employee",
            exit_code=1,
            error=err_msg,
            duration_ms=int((time.monotonic() - started) * 1000),
            payload={
                "error_code": "EMPTY_OUTPUT",
                "employee_id": employee_id,
                "session_id": real_sid,
                "failure_stage": stage_code,
                "steps": steps,
                "tool_calls": tool_calls,
            },
            session_id=real_sid,
            session_title=session_title,
        )

    _terminate_schedule_session(onto_svc, real_sid, ok=True, summary=final_text[:240])
    return RunOutcome(
        ok=True,
        kind="employee",
        exit_code=0,
        stdout=final_text,
        duration_ms=int((time.monotonic() - started) * 1000),
        digest=_digest(final_text),
        payload={"employee_id": employee_id, "agent_kernel": agent_kernel},
        session_id=real_sid,
        session_title=session_title,
    )


async def run_scheduled(schedule: dict[str, Any]) -> RunOutcome:
    """按 kind 执行。阻塞动作丢进线程，别把调度循环卡住。"""
    kind = schedule.get("kind") or (
        "employee"
        if schedule.get("employee_id")
        else "recipe"
        if schedule.get("recipe")
        else "prompt"
    )
    timeout = int(schedule.get("timeout") or 7200)
    triggered_at = schedule.get("_triggered_at")
    seq = schedule.get("_seq")

    if kind == "command":
        return await asyncio.to_thread(
            execute_command, schedule.get("command") or "", timeout, schedule.get("cwd"),
        )
    if kind == "recipe":
        return await asyncio.to_thread(
            execute_recipe, schedule.get("recipe") or "", schedule.get("params") or {}, timeout,
        )
    if kind == "employee":
        from frago.decision_inbox import get_decision_inbox_service

        sid = str(schedule.get("id") or "")
        pending_note = get_decision_inbox_service().note_for_schedule(sid)
        outcome = await asyncio.to_thread(
            execute_employee,
            schedule,
            timeout=timeout,
            triggered_at=triggered_at,
            seq=seq,
            pending=pending_note,
        )
        try:
            from frago.server.websocket import broadcast_decision_inbox_update

            await broadcast_decision_inbox_update(action="schedule_run_finished")
        except Exception:  # noqa: BLE001 — WS 广播失败不影响定时任务结果返回
            pass
        return outcome
    if kind == "prompt":
        from frago.decision_inbox import get_decision_inbox_service
        from frago.server.services import schedule_resume as sr

        sid = str(schedule.get("id") or "")
        title = render_session_title(schedule, triggered_at=triggered_at, seq=seq)
        # 上一趟没跑完就留下了一份续跑包：这一次摆到任务原文前面，别从零重来。
        # 统一决策收件箱中已获人类拍板或超期策略收口的回执同样摆到前面，按回执执行不再重问。
        resume_text = sr.load(sid)
        pending_note = get_decision_inbox_service().note_for_schedule(sid)
        prompt_kwargs: dict[str, Any] = {
            "resume": sr.section(resume_text) if resume_text else None,
            "pending": pending_note,
            "schedule_id": sid,
            "schedule_name": schedule.get("name"),
        }
        bound_emp = schedule.get("employee_id")
        if bound_emp:
            prompt_kwargs["employee_id"] = bound_emp
        outcome = await asyncio.to_thread(
            execute_prompt, schedule.get("prompt") or "", timeout,
            schedule.get("instructions"),
            schedule.get("allowed_tools") or [], schedule.get("disallowed_tools") or [],
            schedule.get("cwd"),
            title,
            **prompt_kwargs,
        )
        outcome.session_title = title
        sr.record(schedule, outcome)
        try:
            from frago.server.websocket import broadcast_decision_inbox_update

            await broadcast_decision_inbox_update(action="schedule_run_finished")
        except Exception:  # noqa: BLE001 — WS 广播失败不影响定时任务结果返回
            pass
        return outcome
    raise ValueError(f"run_scheduled 不认识 kind={kind}")


STALENESS_CRON_GRACE_S = 180
STALENESS_CRON_GRACE_MAX_S = 3600


def _parse_staleness_ref(schedule: dict[str, Any]) -> datetime | None:
    last_ok = schedule.get("last_success_at")
    if last_ok:
        try:
            return datetime.fromisoformat(str(last_ok)).replace(tzinfo=None)
        except ValueError:
            pass
    try:
        return datetime.fromisoformat(str(schedule["created_at"])).replace(tzinfo=None)
    except (KeyError, ValueError):
        return None


def cron_late_grace_s(schedule: dict[str, Any]) -> int:
    """cron 排程在计划触发点之后的容忍宽限（按 timeout 放宽，夹在 180–3600 秒）。"""
    raw_timeout = schedule.get("timeout")
    try:
        timeout_s = int(raw_timeout) if raw_timeout is not None else STALENESS_CRON_GRACE_S
    except (TypeError, ValueError):
        timeout_s = STALENESS_CRON_GRACE_S
    return max(STALENESS_CRON_GRACE_S, min(STALENESS_CRON_GRACE_MAX_S, timeout_s))


def next_planned_at(cron_expr: str, ref: datetime) -> datetime | None:
    """计算 ref 之后的下一个 cron 计划触发时刻（naive 时间对齐）。"""
    try:
        from croniter import croniter

        return croniter(cron_expr, ref.replace(tzinfo=None)).get_next(datetime).replace(tzinfo=None)
    except Exception:  # noqa: BLE001 — 坏 cron 表达式退回间隔口径，绝不抛错
        return None


def is_stale(schedule: dict[str, Any], now: datetime, period_seconds: int | None) -> timedelta | None:
    """这条任务是不是已经该跑而没跑。返回逾期了多久，没逾期返回 None。

    - cron 型：按「上次成功之后的下一个计划触发点 + 容忍宽限」判断，计划窗口外静止不报假警；
      cron 表达式无效时平滑退回固定间隔口径。
    - 固定间隔型：维持 ``last_success + STALENESS_PERIODS * period_seconds`` 口径不变。
    """
    ref = _parse_staleness_ref(schedule)
    if ref is None:
        return None
    now_naive = now.replace(tzinfo=None)

    cron_expr = str(schedule.get("cron") or "").strip()
    if cron_expr:
        planned = next_planned_at(cron_expr, ref)
        if planned is not None:
            if now_naive < planned:
                return None
            grace = timedelta(seconds=cron_late_grace_s(schedule))
            overdue = now_naive - (planned + grace)
            return overdue if overdue.total_seconds() > 0 else None

    if not period_seconds or period_seconds <= 0:
        return None
    overdue = now_naive - ref - timedelta(seconds=period_seconds * STALENESS_PERIODS)
    return overdue if overdue.total_seconds() > 0 else None
