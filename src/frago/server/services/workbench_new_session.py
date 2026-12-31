"""页面新建一场会话 —— 两条路，因为编号的来路本来就是两种。

## 现象先说

从前页面上的「新建会话」只会起 claude，人在本机装了 codex、装了 opencode，一个都挑不
到。补的就是这一条。补的时候撞上一件不能绕的事：**三家的会话编号来路不同。**

- claude 接受 ``--session-id``：页面先 mint 一个 uuid，会话编号在点"创建"那一刻就有，
  界面直接跳进那一场，跟从前一模一样。
- codex 与 opencode 的编号由它们自己分配。frago 只能在会话起来之后去认领（见各 driver
  的 ``_claim_once``）。也就是说点完"创建"到"知道这一场叫什么"之间有一段空窗——codex
  的记录文件在 TUI 起来那一刻就建好，几秒；opencode 要等首轮提交落库，久一些。

那段空窗必须如实呈现，不能假装编号已经有了。所以这里给出的是一个**把手**
（``handle``）：页面拿着把手来问"认到编号没有"，认到了再跳进去。

## CoreAgent 是第三条路：编号当场就有，但起法完全不同

上面两条路说的都是"起一个 tmux、把交互式程序挂在里面"。CoreAgent 不是那样的东西——它是
frago 自己的内核，交一件事、跑完就退，没有可挂的 TUI，也就没有 send-keys 这回事。所以
它的第一句话不交给 tmux，直接交给内核进程（见
:mod:`~frago.server.services.coreagent_runner`）。

编号这一头反而最省事：CoreAgent 的编号一律由发起方现发（``core_`` 前缀是会话页认出这一
家的唯一判据），点完创建当场就知道这一场叫什么，没有等编号的空窗。

它与 claude 那条路还差一件事：**不登记 webui 会话**。那张登记表是为了让扫描那一侧认出
"这场是人从网页开的"——claude 用编号起会话时不带 slug，只能靠它对照。CoreAgent 的记录
落在自己的根目录下，压根不走 claude 那套判人工的路。

## 把手不是会话编号，形状上就不许像

把手一律带 ``webui-`` 前缀。三家的编号要么是 UUID 形状（claude/codex）、要么是 ``ses_``
开头（opencode），前缀一加就绝不会被 ``detect_family`` 当成某一家的会话去翻档案——翻出
空的，看起来像"会话没记录"，而真相是它压根不是个会话编号。

## 认到编号之后，池里那一场要认两个名字

新建时 tmux 那场是以把手为键起的，而认领到的原生编号才是页面之后用的名字。同一个 TUI
两个名字，池里 MUST 只有一份：不然页面认到编号后紧接着再发一句话，池里查不到，于是又起
一个 tmux 去 ``codex resume <同一个编号>``，撞上 codex 0.149 的单写者锁——第二次 resume
在 TUI bootstrap 阶段直接失败退出（20260902 实测），这一轮报废。这由
``WarmSessionPool.alias`` 登记。

认到真编号时，池与 driver 会一并把 tmux 窗口从 ``frago-agent-webui-<uuid>`` 改名为
``frago-agent-<真编号>``（见 ``TmuxAgentSession.rename_tmux`` 与 ``WarmSessionPool.alias``）。
同进程内靠别名复用，跨服务重启则按改名后的窗口直接无损接管——因此一旦认到真编号，首轮
结束时 MUST 像 claude 一样留在池里保活，绝不能强杀（否则后台子代理、定时任务或断流后
的自动续写会被腰斩）。只有首轮跑完仍未认到真编号（多半是启动即失败）时，才把无主的把
手窗口从池里驱逐掉。

分层：服务层。可以 import ``agent_driver/`` 与 ``session/``，NEVER import ``cli/``。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from frago.agent_driver.tmux_session import TmuxSendError, TmuxStartupError
from frago.ontology import (
    SESSION_LAUNCH_STAGE_LABELS_ZH,
    SESSION_LAUNCH_STAGES,
    SessionLaunchStage,
    classify_launch_failure_reason,
    is_human_action_startup_failure,
    render_startup_failure_notice,
)
from frago.server.services import workbench_agents

logger = logging.getLogger(__name__)

#: WebSocket 广播事件名：新建会话准备期阶段进展变化或活体闸门激活。
WS_SESSION_LAUNCH_STAGE = "session_launch_stage"
#: WebSocket 广播事件名：新建会话把手认领到真编号或启动失败。
WS_SESSION_LAUNCH_RESOLVED = "session_launch_resolved"

#: 把手的前缀。见模块头："形状上就不许像会话编号"。
HANDLE_PREFIX = "webui-"

#: 一条把手记录在内存里留多久（秒）。页面认到编号就不再问它，留着只为让"起失败了"
#: 这件事在人回头看的时候还答得上来。
_RETENTION_S = 30 * 60

#: 首轮不设墙钟上限（0.0 = 交由 TmuxAgentSession.send 一直等到本轮真正答完 / 撞上
#: needs_input 门 / 会话消失）。长任务首轮常超过十分钟，若按固定秒数提前截断，池会
#: 在任务仍在跑时把会话标成 idle，更不能在收尾时把活会话当场杀掉。
_FIRST_TURN_TIMEOUT_S = 0.0

#: 认领型内核在「首句投喂完毕（claiming）」之后认领出真实 session_id 的独立有界超时（秒）。
#: 与 ``_FIRST_TURN_TIMEOUT_S = 0.0`` 以及启动期 ``open()`` 30s 就绪等待严格解耦：
#: 仅从进入 ``claiming`` 起算，不再把冷启动与高负载就绪等待塞进同一个 40s 桶里误杀活会话。
DEFAULT_CLAIM_TIMEOUT_S = 40.0
_CLAIM_POLL_INTERVAL_S = 0.25
#: 进入 claiming 后主动调用认领（claim_and_bind）的节流间隔（秒）。
_ACTIVE_CLAIM_INTERVAL_S = 1.0
#: 活体闸门（窗格正在生成或盘上已有本把手转录）拦截强杀后的最大延展等待上限（秒）。
DEFAULT_LIVENESS_EXTEND_S = 120.0
#: launching / submitting 阶段防驱动永久吊死的极端兜底上限（秒，远高于 open() 的 30s）。
DEFAULT_LAUNCH_HARD_TIMEOUT_S = 120.0
#: 纯冷启动且确认 transcript 零落地（0 副作用重投风险）时的最大自动重建重试次数。
_COLD_START_MAX_RETRIES = 1
_RAW_STACK_OR_CLASS_RE = re.compile(
    r"(?i)(?:traceback\s*\(most\s+recent\s+call\s+last\)|"
    r"\b(?:RuntimeError|ValueError|TimeoutError|OSError|CalledProcessError|TmuxStartupError|TmuxSendError)\b|"
    r"pane\s+tail:|never\s+reached\s+ready\s+signal)"
)
_HAS_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def _claim_timeout_s() -> float:
    """读取认领型新会话的独立有界认领超时（秒，默认 40s，可通过环境变量覆盖）。"""
    raw = os.environ.get("FRAGO_NEW_SESSION_CLAIM_TIMEOUT_S", "").strip()
    if raw:
        try:
            val = float(raw)
            if math.isfinite(val) and val > 0:
                return val
        except ValueError:
            pass
    return DEFAULT_CLAIM_TIMEOUT_S


def _liveness_extend_timeout_s() -> float:
    """读取活体闸门拦截强杀后的最大延展认领等待上限（秒，默认 120s）。"""
    raw = os.environ.get("FRAGO_NEW_SESSION_LIVENESS_EXTEND_S", "").strip()
    if raw:
        try:
            val = float(raw)
            if math.isfinite(val) and val >= 0:
                return val
        except ValueError:
            pass
    return DEFAULT_LIVENESS_EXTEND_S


def _launch_hard_timeout_s(claim_timeout_s: float) -> float:
    """读取 launching/submitting 阶段的防吊死极端兜底上限（秒）。"""
    raw = os.environ.get("FRAGO_NEW_SESSION_LAUNCH_HARD_TIMEOUT_S", "").strip()
    if raw:
        try:
            val = float(raw)
            if math.isfinite(val) and val > 0:
                return val
        except ValueError:
            pass
    return max(DEFAULT_LAUNCH_HARD_TIMEOUT_S, claim_timeout_s * 3.0)


def _allow_disk_active_claim(agent_type: str) -> bool:
    """判断是否允许访问磁盘执行主动认领或转录探活（生产恒真；单测未隔离主目录时防误扫本机）。"""
    if not os.environ.get("PYTEST_CURRENT_TEST"):
        return True
    try:
        if agent_type == "agy":
            from frago.session import agy_store

            if os.environ.get("FRAGO_AGY_APP_DIR"):
                return True
            if agy_store.BINDINGS_PATH != agy_store._DEFAULT_BINDINGS_PATH:
                return True
            if getattr(agy_store.claim_and_bind, "__module__", "") != "frago.session.agy_store":
                return True
            if getattr(agy_store.find_transcript_by_handle, "__module__", "") != "frago.session.agy_store":
                return True
            if getattr(agy_store.brain_root, "__module__", "") != "frago.session.agy_store":
                return True
            return False
        if agent_type == "opencode":
            from frago.session import opencode_store

            return (
                getattr(opencode_store.claim_and_bind, "__module__", "")
                != "frago.session.opencode_store"
            )
        if agent_type == "codex":
            from frago.session import codex_store

            return (
                getattr(codex_store.claim_session, "__module__", "")
                != "frago.session.codex_store"
            )
    except Exception:  # noqa: BLE001
        return False
    return False


def _format_claim_timeout_error(display_name: str, timeout_s: float) -> str:
    secs = max(1, int(round(timeout_s)))
    return f"{display_name} 启动超时（超过 {secs} 秒仍未建立会话），请重试。"


def _humanize_launch_error(display_name: str, exc: BaseException) -> str:
    """把底层启动/投喂异常统一经本体唯一真源清洗为清晰中文说明，禁裸露堆栈与异常类名。"""
    if isinstance(exc, TmuxSendError):
        kind = getattr(exc, "error_kind", "other")
        if kind == "view_drifted":
            return f"{display_name} 启动后误入分栏视图，首句未能送达，请重试。"
        if kind == "submit_unconfirmed":
            return f"{display_name} 启动后首句未能送达对话框，请重试。"
        if kind == "busy":
            return f"{display_name} 终端当前正忙，暂时无法接收新会话，请稍后重试。"
        if kind in {
            "session_record_missing",
            "startup_auth_or_trust_blocked",
            "startup_process_exited",
        }:
            reason_code = classify_launch_failure_reason(exc)
            return render_startup_failure_notice(
                reason_code,
                surface="webui_workbench",
                kernel_display_name=display_name,
            )
        reason = (getattr(exc, "reason", "") or "").strip()
        if reason and _HAS_CJK_RE.search(reason) and not _RAW_STACK_OR_CLASS_RE.search(reason):
            return f"{display_name} 没起来：{reason.splitlines()[0][:160]}"
        return f"{display_name} 首句发送失败，请重试。"

    if isinstance(exc, TmuxStartupError):
        reason_code = classify_launch_failure_reason(exc)
        return render_startup_failure_notice(
            reason_code,
            surface="webui_workbench",
            kernel_display_name=display_name,
        )

    if type(exc).__name__ in {"AgentUnavailable", "ProfileLaunchError", "CoreAgentUnavailable"}:
        reason_code = classify_launch_failure_reason(exc)
        return render_startup_failure_notice(
            reason_code,
            surface="webui_workbench",
            kernel_display_name=display_name,
        )

    raw = str(exc or "").strip()
    first_line = next((ln.strip() for ln in raw.splitlines() if ln.strip()), "")
    if first_line and not _RAW_STACK_OR_CLASS_RE.search(first_line) and _HAS_CJK_RE.search(first_line):
        if len(first_line) > 180:
            first_line = first_line[:179] + "…"
        return f"{display_name} 没起来：{first_line}"
    return f"{display_name} 启动失败，请检查终端环境或稍后重试。"


def _has_zero_transcript_side_effect(launch: PendingLaunch) -> bool:
    """确认本次认领型冷启动尚未认领出真实会话且未写入任何转录记录（0 副作用重投风险）。"""
    if launch.session_id is not None:
        return False
    claimed = _resolve_claimed(launch.agent_type, launch.handle)
    if claimed is None:
        if launch.agent_type == "agy" and _allow_disk_active_claim("agy"):
            with contextlib.suppress(Exception):
                from frago.session import agy_store

                since_ms = int((launch.created_at - 2.0) * 1000)
                if agy_store.find_transcript_by_handle(
                    launch.handle, since_ms=since_ms, directory=launch.cwd
                ):
                    return False
        return True
    try:
        if launch.agent_type == "agy":
            from frago.session import agy_store

            t_path = agy_store.display_transcript_path(claimed)
            return not t_path.is_file() or t_path.stat().st_size <= 0
    except Exception:  # noqa: BLE001
        return False
    return False


def _reset_cold_start_retry_state(launch: PendingLaunch) -> None:
    """在纯冷启动 0 副作用重建重试前，收走异常窗口并重置启动锚点。"""
    _retire(launch)
    if launch.agent_type == "agy":
        with contextlib.suppress(Exception):
            from frago.agent_driver.drivers import agy as agy_driver
            from frago.session import agy_store

            agy_driver._LAUNCH_ANCHORS.pop(launch.handle, None)
            existing = agy_store.get_binding(launch.handle)
            if existing:
                t_path = agy_store.display_transcript_path(existing)
                if not t_path.is_file() or t_path.stat().st_size <= 0:
                    agy_store.drop_binding(launch.handle)


@dataclass
class PendingLaunch:
    """一次"新建会话"从点下去到认到编号之间的全部状态（对齐唯一本体 SessionLaunchStage）。"""

    handle: str
    agent_type: str
    display_name: str
    cwd: str
    #: 这一场会话的编号。``id_origin == "caller"`` 时点下去就有；否则等认领。
    session_id: str | None = None
    #: 起会话这条路上出的错（起不来 / 挑不了）。有值时页面停下来报它，NEVER 继续等。
    error: str | None = None
    #: 首轮跑完了没有。用来判"认领的机会窗口已经关了"——跑完还没认到就是真认不到了。
    finished: bool = False
    #: 这一场属于哪个员工岗位。认领型内核在首轮跑起来后才拿到真编号，靠这一栏在认到那一刻补写回员工编制。
    employee_id: str = ""
    #: 这一场指定的模型档案 ID（空串表示沿用默认配置）。
    profile_id: str = ""
    #: 结构化受控失败原因码（取自本体 SESSION_LAUNCH_FAILURE_CODES，未失败为 None）。
    error_code: str | None = None
    #: 准备期阶段质量态（取自本体 SessionLaunchStage：launching / submitting / claiming / ready / failed）。
    stage: str = SessionLaunchStage.LAUNCHING.value
    #: 当前阶段起始墙钟时间戳（UTC 毫秒整数）。
    stage_started_at: int = field(default_factory=lambda: int(time.time() * 1000))
    #: 认领预算秒数（认领型内核默认 40.0；调用方编号型为 0.0）。
    claim_budget_s: float = field(default_factory=_claim_timeout_s)
    #: 强杀前活体闸门当前是否处于激活保活态。
    liveness_guard_active: bool = False
    #: 认领型内核是否在认领窗口内超时收口（内部协调标志，避免并发收尾重复覆写与误认领）。
    claim_timed_out: bool = False
    #: 认领超时或其他终止分支是否已广播过终态事件。
    resolved_broadcasted: bool = False
    #: 内部协同：runner 是否支持 on_stage 阶段回调（旧测试替身不支持时回退起算以保向后兼容）。
    stage_callbacks_enabled: bool = False
    #: 内部协同：首句尾段摘要（供 opencode 等非载体型认领做线索匹配）。
    prompt_tail: str = ""
    created_at: float = field(default_factory=time.time)
    created_mono: float = field(default_factory=time.monotonic)
    stage_started_mono: float = field(default_factory=time.monotonic)
    claim_started_mono: float | None = None
    resolved_mono: float | None = None

    def __post_init__(self) -> None:
        if self.error:
            self.stage = SessionLaunchStage.FAILED.value
            if not self.error_code:
                self.error_code = classify_launch_failure_reason(
                    message=self.error, claim_timed_out=self.claim_timed_out
                )
            if self.resolved_mono is None:
                self.resolved_mono = self.stage_started_mono
        elif self.session_id is not None and self.stage == SessionLaunchStage.LAUNCHING.value:
            self.stage = SessionLaunchStage.READY.value
            if self.resolved_mono is None:
                self.resolved_mono = self.stage_started_mono
        if self.stage not in SESSION_LAUNCH_STAGES:
            self.stage = SessionLaunchStage.LAUNCHING.value

    def to_projection(self, *, now_mono: float | None = None) -> dict[str, Any]:
        """导出严格符合本体 ``SessionLaunchStage.projection_fields`` 的只读阶段投影字典。"""
        with _lock:
            now = time.monotonic() if now_mono is None else float(now_mono)
            stage_val = self.stage
            if self.error:
                stage_val = SessionLaunchStage.FAILED.value
            elif self.session_id is not None and stage_val not in (
                SessionLaunchStage.READY.value,
                SessionLaunchStage.FAILED.value,
            ):
                stage_val = SessionLaunchStage.READY.value

            end_mono = self.resolved_mono if self.resolved_mono is not None else now
            elapsed_ms = max(0, int(round((end_mono - self.created_mono) * 1000)))
            stage_elapsed_ms = max(0, int(round((end_mono - self.stage_started_mono) * 1000)))
            if self.claim_started_mono is not None:
                claim_elapsed_ms: int | None = max(
                    0, int(round((end_mono - self.claim_started_mono) * 1000))
                )
            else:
                claim_elapsed_ms = None

            err_code = self.error_code
            if self.error and not err_code:
                err_code = classify_launch_failure_reason(
                    message=self.error, claim_timed_out=self.claim_timed_out
                )

            return {
                "handle": self.handle,
                "agent": self.agent_type,
                "display_name": self.display_name,
                "cwd": self.cwd,
                "session_id": self.session_id,
                "stage": stage_val,
                "stage_label": SESSION_LAUNCH_STAGE_LABELS_ZH.get(
                    stage_val, SESSION_LAUNCH_STAGE_LABELS_ZH[SessionLaunchStage.LAUNCHING.value]
                ),
                "stage_started_at": self.stage_started_at,
                "elapsed_ms": elapsed_ms,
                "stage_elapsed_ms": stage_elapsed_ms,
                "claim_budget_s": self.claim_budget_s,
                "claim_elapsed_ms": claim_elapsed_ms,
                "liveness_guard_active": bool(self.liveness_guard_active),
                "error": self.error,
                "error_code": err_code,
                "finished": bool(self.finished),
                "employee_id": self.employee_id,
            }


_launches: dict[str, PendingLaunch] = {}
_lock = threading.Lock()


def _prune_locked() -> None:
    cutoff = time.time() - _RETENTION_S
    for handle in [h for h, launch in _launches.items() if launch.created_at < cutoff]:
        del _launches[handle]


def _set_launch_stage(
    launch: PendingLaunch,
    new_stage: str,
    *,
    broadcast: bool = True,
    reset_claim_timer: bool = False,
    liveness_guard_active: bool | None = None,
) -> bool:
    """锁内推进准备期阶段状态；进入 claiming 时起算 40s 认领预算并按需广播阶段事件。"""
    if new_stage not in SESSION_LAUNCH_STAGES:
        return False
    changed = False
    now_mono = time.monotonic()
    now_ms = int(time.time() * 1000)
    with _lock:
        if launch.session_id is not None and new_stage not in (
            SessionLaunchStage.READY.value,
            SessionLaunchStage.FAILED.value,
        ):
            return False
        if launch.error is not None and new_stage != SessionLaunchStage.FAILED.value:
            return False
        if launch.stage != new_stage:
            launch.stage = new_stage
            launch.stage_started_at = now_ms
            launch.stage_started_mono = now_mono
            changed = True
        if reset_claim_timer:
            launch.claim_started_mono = None
            if launch.liveness_guard_active:
                launch.liveness_guard_active = False
                changed = True
        if new_stage == SessionLaunchStage.CLAIMING.value and launch.claim_started_mono is None:
            launch.claim_started_mono = now_mono
            changed = True
        if liveness_guard_active is not None and launch.liveness_guard_active != liveness_guard_active:
            launch.liveness_guard_active = liveness_guard_active
            changed = True
        if new_stage in (SessionLaunchStage.READY.value, SessionLaunchStage.FAILED.value):
            launch.liveness_guard_active = False
            if launch.resolved_mono is None:
                launch.resolved_mono = now_mono
    if changed and broadcast and new_stage not in (
        SessionLaunchStage.READY.value,
        SessionLaunchStage.FAILED.value,
    ):
        _broadcast_launch_stage(launch)
    return changed


def _active_claim(launch: PendingLaunch) -> str | None:
    """主动触发一次认领落盘（而非干等 hook 被动写 agy-sessions.json）。"""
    existing = _resolve_claimed(launch.agent_type, launch.handle)
    if existing:
        return existing
    if not _allow_disk_active_claim(launch.agent_type):
        return None
    since_ms = int((launch.created_at - 2.0) * 1000)
    try:
        if launch.agent_type == "agy":
            from frago.session import agy_store

            # agy 长提示词经 spool 写入载体文件后正文不含原始 prompt_tail，仅传 handle + cwd + since_ms
            # 即可凭精确载体把手或摘要库因果匹配认领，避免与 spool 文本产生假矛盾。
            return agy_store.claim_and_bind(
                launch.handle,
                launch.cwd,
                since_ms,
                prompt_tail=None,
            )
        if launch.agent_type == "opencode":
            from frago.session import opencode_store

            return opencode_store.claim_and_bind(
                launch.handle,
                launch.cwd,
                since_ms,
                launch.prompt_tail,
            )
        if launch.agent_type == "codex":
            from frago.session import codex_store

            claimed = codex_store.claim_session(launch.cwd, since_ms)
            if claimed:
                codex_store.put_binding(launch.handle, claimed, launch.cwd)
                return claimed
    except Exception:  # noqa: BLE001 — 主动认领失败只代表本拍未认到，不阻断主流程
        logger.debug(
            "主动认领 %s 会话失败（handle=%s）",
            launch.agent_type,
            launch.handle,
            exc_info=True,
        )
    return None


def _probe_launch_liveness(launch: PendingLaunch) -> tuple[bool, str]:
    """强杀前活体闸门（Liveness Guard）：探测该把手对应的会话是否实际已存活并开始工作。

    任一实证成立即拦截 ``_retire()`` 强杀：
    1. 窗格活体：通过 ``runner.peek(handle)`` 获取在途会话，确认进程存活且 ``driver.is_busy(pane)`` 为真；
    2. 转录活体（agy）：通过纯只读 ``agy_store.find_transcript_by_handle`` 确认盘上已落盘含本把手的非空转录。
    """
    # 1. 窗格活体：正交委托 AgentDriver.is_busy 契约（四家驱动均已统一注册）
    try:
        from frago.server.services.ui_session_runner import get_runner

        runner = get_runner()
        peek_fn = getattr(runner, "peek", None)
        session = peek_fn(launch.handle) if callable(peek_fn) else None
        if session is not None:
            is_alive_fn = getattr(session, "is_alive", None)
            alive = bool(is_alive_fn()) if callable(is_alive_fn) else True
            has_live_fn = getattr(session, "has_live_agent", None)
            agent_live = bool(has_live_fn()) if callable(has_live_fn) else True
            if alive and agent_live:
                capture_fn = getattr(session, "capture_pane", None)
                pane = capture_fn() if callable(capture_fn) else ""
                driver = getattr(session, "driver", None)
                is_busy_fn = getattr(driver, "is_busy", None)
                if pane and callable(is_busy_fn) and bool(is_busy_fn(pane)):
                    return True, "pane_busy"
    except Exception:  # noqa: BLE001
        logger.debug("活体闸门窗格探测异常（handle=%s）", launch.handle, exc_info=True)

    # 2. 转录活体（agy 纯只读把手探活，零独占锁、零摘要全表扫描）
    if launch.agent_type == "agy" and _allow_disk_active_claim("agy"):
        try:
            from frago.session import agy_store

            since_ms = int((launch.created_at - 2.0) * 1000)
            cid = agy_store.find_transcript_by_handle(
                launch.handle,
                since_ms=since_ms,
                directory=launch.cwd,
            )
            if cid:
                return True, f"transcript_present:{cid}"
        except Exception:  # noqa: BLE001
            logger.debug("活体闸门转录探测异常（handle=%s）", launch.handle, exc_info=True)

    return False, ""


def _resolve_claimed(agent_type: str, handle: str) -> str | None:
    """这家 agent 认领到编号没有。查不动一律当"还没认到"，NEVER 因此报错。

    认领映射是 driver 在会话跑起来的过程中写的，键就是我们给的那个把手。
    """
    try:
        if agent_type == "codex":
            from frago.session import codex_store

            return codex_store.get_binding(handle)
        if agent_type == "opencode":
            from frago.session import opencode_store

            return opencode_store.get_binding(handle)
        if agent_type == "agy":
            from frago.session import agy_store

            return agy_store.get_binding(handle)
    except Exception:  # noqa: BLE001 — 读不到只是这一拍还没认到
        logger.debug("查 %s 的认领映射时出错（handle=%s）", agent_type, handle, exc_info=True)
    return None


def start(agent_type: str, cwd: str, prompt: str, *, profile: str = "") -> PendingLaunch:
    """起一场新会话并投进第一句话，立刻返回（首轮在后台跑）。

    **不等首轮跑完。** 一轮少则十几秒、多则几分钟，让创建对话框挂在那儿等，人会以为
    卡死了。页面拿着返回的编号（或把手）自己去看记录流，那条路本来就会把"还在等 agent
    开口"显示出来。

    挑不了的那一家在这里就拦下（:class:`AgentUnavailable`）：拦不住的话人要等上一分钟
    才看得出这一场根本起不来。
    """
    return start_with_id(agent_type, cwd, prompt, session_id=None, profile=profile)


def start_with_id(
    agent_type: str,
    cwd: str,
    prompt: str,
    *,
    session_id: str | None,
    profile: str = "",
    employee_id: str = "",
) -> PendingLaunch:
    """同 :func:`start`，但编号由调用方给（只对编号由页面定的那一家有意义）。

    给「第一句话里要写自己的编号」的场合用：配方创建的导演任务书里写着需求文件落在
    以会话编号命名的目录下，而第一句话是起会话那一刻投进去的，编号必须在那之前就定。
    编号由 agent 自己分配的那两家（codex / opencode）给了也用不上，照旧走认领。
    """
    from frago.server.services.profile_launch import resolve_kernel_profile_launch

    agent = workbench_agents.require_selectable(agent_type)
    launch_spec = resolve_kernel_profile_launch(agent.agent_type, profile)
    directory = str(Path(cwd).expanduser()) if cwd.strip() else str(Path.home())
    clean_emp_id = (employee_id or "").strip()
    employee_env: dict[str, str] = {}
    if clean_emp_id:
        from frago.employee.service import employee_role_env_vars

        employee_env = employee_role_env_vars(clean_emp_id)

    if agent.family == workbench_agents.COREAGENT_FAMILY:
        # 判的是家族而不是名字：「这一场的记录属于哪一家」本来就是整个工作台的轴，而
        # CoreAgent 与另外三家的差别正在这条轴上——它没有可挂的 TUI。
        return _start_coreagent(
            agent,
            directory,
            prompt,
            session_id=session_id,
            profile_id=launch_spec.kernel_profile_id,
            employee_id=clean_emp_id,
            extra_env=employee_env or None,
        )

    if agent.id_origin == "caller":
        # 编号页面这边定：claude 拿 ``--session-id`` 用它新建，记录自己落到该去的地方，
        # 下一次扫描它就是一行普通会话。
        launch_id = session_id or str(uuid.uuid4())
        session_id = launch_id
        native = True
    else:
        # 编号得等认领。把手带前缀，形状上就不会被当成某一家的会话编号。
        launch_id = f"{HANDLE_PREFIX}{uuid.uuid4()}"
        session_id = None
        native = False

    launch = PendingLaunch(
        handle=launch_id,
        agent_type=agent.agent_type,
        display_name=agent.display_name,
        cwd=directory,
        session_id=session_id,
        employee_id=clean_emp_id,
        profile_id=launch_spec.profile_id,
        stage=SessionLaunchStage.READY.value if native else SessionLaunchStage.LAUNCHING.value,
        claim_budget_s=0.0 if native else _claim_timeout_s(),
        prompt_tail=(prompt or "").strip()[-120:],
    )
    with _lock:
        _prune_locked()
        _launches[launch_id] = launch

    if native:
        # 编号是页面自己 mint 的，claude 不会给它派 slug，扫描那一侧因此认不出"这场是
        # 人从网页开的"。与 ``session_send`` 里那一处是同一件事，登记一次。
        try:
            from frago.session import claude_sessions as claude_svc

            claude_svc.register_webui_session(launch_id)
        except Exception:  # noqa: BLE001 — 登记失败不该把一场会话拦下
            logger.warning("登记 webui 会话 %s 失败", launch_id, exc_info=True)

    merged_profile_env = dict(launch_spec.env or {})
    if employee_env:
        merged_profile_env.update(employee_env)

    thread = threading.Thread(
        target=_run_first_turn,
        args=(launch, prompt, native),
        kwargs={"profile_env": merged_profile_env or None, "model": launch_spec.model},
        name=f"webui-new-session-{launch_id[:12]}",
        daemon=True,
    )
    thread.start()
    return launch


def _coreagent_session_id(given: str | None) -> str:
    """这一场 CoreAgent 会话的编号。``core_`` 前缀是会话页认出这一家的唯一判据。

    调用方给的编号照它那串十六进制拼：页面把第一句话的附件落在以调用方那个编号命名的
    目录下，两边共用同一串十六进制，事后翻 ``~/.frago/webui_uploads/`` 一眼就对得上是哪
    一场。给的不是 UUID 形状（或压根没给）时现发一个。
    """
    from frago.server.services import coreagent_runner

    if given:
        if given.startswith("core_"):
            return given
        try:
            return f"core_{uuid.UUID(given).hex}"
        except (ValueError, AttributeError, TypeError):
            pass
    return coreagent_runner.new_session_id()


def _start_coreagent(
    agent: workbench_agents.WorkbenchAgent,
    cwd: str,
    prompt: str,
    *,
    session_id: str | None,
    profile_id: str | None = None,
    employee_id: str = "",
    extra_env: dict[str, str] | None = None,
) -> PendingLaunch:
    """起一场 CoreAgent 会话并把第一句话交给内核。见模块头："CoreAgent 是第三条路"。

    **不给它起名字。** 内核认 ``--title``，定时任务那几处都用它——那些会话的开口第一句
    是一整段说明书，二十场摆在左栏长得一模一样。人自己开的这一场恰恰相反：开口第一句就
    是他交代的那件事，左栏拿它当标题正合适，与另外三家一致。

    **也不归组。** 「本机管理」那一组装的是 frago 自己要起的活（定时任务、待办拟稿）。
    人自己开的会话归进去，等于把他这一场埋进一堆机器活里。
    """
    launch = PendingLaunch(
        handle=_coreagent_session_id(session_id),
        agent_type=agent.agent_type,
        display_name=agent.display_name,
        cwd=cwd,
        employee_id=employee_id,
        profile_id=profile_id or "",
        stage=SessionLaunchStage.READY.value,
        claim_budget_s=0.0,
    )
    launch.session_id = launch.handle
    launch.resolved_mono = launch.stage_started_mono
    with _lock:
        _prune_locked()
        _launches[launch.handle] = launch

    thread = threading.Thread(
        target=_run_coreagent_first_turn,
        args=(launch, prompt),
        kwargs={"profile_id": profile_id, "extra_env": extra_env},
        name=f"webui-new-coreagent-{launch.handle[:16]}",
        daemon=True,
    )
    thread.start()
    return launch


def _run_coreagent_first_turn(
    launch: PendingLaunch,
    prompt: str,
    *,
    profile_id: str | None = None,
    extra_env: dict[str, str] | None = None,
) -> None:
    """后台跑 CoreAgent 的首轮。

    走 ``send`` 而不是 ``send_queued``：起不来的那几种（内核不在、连接调不动）在写下任何
    一行记录之前就失败了，页面上除了这里记下的这句话没有别的线索。等到了就记进 ``error``，
    等不到（一轮真在跑）时记录流那条路自己看得见。
    """
    from frago.server.services import coreagent_runner
    from frago.server.services.ui_session_runner import _accepts_kw

    try:
        kwargs: dict[str, object] = {"cwd": launch.cwd}
        if _accepts_kw(coreagent_runner.send, "surface"):
            kwargs["surface"] = "webui"
        if profile_id and _accepts_kw(coreagent_runner.send, "profile_id"):
            kwargs["profile_id"] = profile_id
        if extra_env and _accepts_kw(coreagent_runner.send, "extra_env"):
            kwargs["extra_env"] = extra_env
        coreagent_runner.send(launch.handle, prompt, **kwargs)
    except Exception as e:  # noqa: BLE001 — 起不来照实记下，页面据此停下来报
        now_mono = time.monotonic()
        with _lock:
            launch.error = f"{launch.display_name} 没起来：{e}"
            launch.error_code = classify_launch_failure_reason(e, message=launch.error)
            launch.stage = SessionLaunchStage.FAILED.value
            launch.stage_started_at = int(time.time() * 1000)
            launch.stage_started_mono = now_mono
            launch.resolved_mono = now_mono
        logger.warning("新建 CoreAgent 会话失败（session=%s）", launch.handle, exc_info=True)
    finally:
        launch.finished = True
        if launch.error:
            _broadcast_launch_resolved(launch)


def _run_first_turn(
    launch: PendingLaunch,
    prompt: str,
    native: bool,
    *,
    profile_env: dict[str, str] | None = None,
    model: str | None = None,
) -> None:
    """后台跑首轮：起 tmux、投第一句话，中途把认领到的编号接上。

    认领在**首轮进行当中**就会发生，所以这里一边跑一边有一条并行的看守线程去问
    （``_watch_claim``）——等首轮结束再问，页面就要干等一整轮才知道自己开的是哪一场。
    """
    from frago.server.services.ui_session_runner import _accepts_kw, get_runner

    runner = get_runner()
    supports_stage_callbacks = (not native) and _accepts_kw(runner.send, "on_stage")
    with _lock:
        launch.stage_callbacks_enabled = supports_stage_callbacks
        if not native and not supports_stage_callbacks and launch.claim_started_mono is None:
            # 兼容未声明 on_stage 的旧测试替身：无法切分启动期与认领期时退化从创建时刻起算
            launch.claim_started_mono = launch.created_mono

    watcher: threading.Thread | None = None
    if not native:
        watcher = threading.Thread(
            target=_watch_claim,
            args=(launch,),
            name=f"webui-claim-{launch.handle[:12]}",
            daemon=True,
        )
        watcher.start()

    try:
        send_kwargs: dict[str, object] = {
            "agent_type": launch.agent_type,
            "cwd": launch.cwd,
            "timeout_s": _FIRST_TURN_TIMEOUT_S,
            "native_session_id": native,
        }
        if profile_env and _accepts_kw(runner.send, "profile_env"):
            send_kwargs["profile_env"] = profile_env
        if model and _accepts_kw(runner.send, "model"):
            send_kwargs["model"] = model
        if supports_stage_callbacks:
            send_kwargs["on_stage"] = lambda stage_name: _set_launch_stage(
                launch, stage_name, broadcast=True
            )

        max_attempts = (1 + _COLD_START_MAX_RETRIES) if not native else 1
        for attempt in range(max_attempts):
            try:
                runner.send(launch.handle, prompt, **send_kwargs)
                break
            except (TmuxSendError, TmuxStartupError) as exc:
                retryable_kind = (
                    isinstance(exc, TmuxStartupError)
                    and not is_human_action_startup_failure(
                        classify_launch_failure_reason(exc)
                    )
                ) or (
                    isinstance(exc, TmuxSendError)
                    and getattr(exc, "error_kind", "other")
                    in ("view_drifted", "submit_unconfirmed")
                )
                can_retry = (
                    not native
                    and retryable_kind
                    and attempt + 1 < max_attempts
                    and not launch.claim_timed_out
                    and _has_zero_transcript_side_effect(launch)
                )
                if not can_retry:
                    raise
                logger.warning(
                    "新建会话冷启动首句投喂异常且确认零转录副作用，关闭异常窗格并执行第 %d 次干净重建重试"
                    "（handle=%s, agent=%s, err=%s）",
                    attempt + 1,
                    launch.handle,
                    launch.agent_type,
                    exc,
                )
                _reset_cold_start_retry_state(launch)
                _set_launch_stage(
                    launch,
                    SessionLaunchStage.LAUNCHING.value,
                    broadcast=True,
                    reset_claim_timer=True,
                )
    except Exception as e:  # noqa: BLE001 — 起不来照实记下，页面据此停下来报
        if not launch.claim_timed_out:
            human_err = _humanize_launch_error(launch.display_name, e)
            err_code = classify_launch_failure_reason(e, message=human_err)
            now_mono = time.monotonic()
            with _lock:
                if not launch.claim_timed_out:
                    launch.error = human_err
                    launch.error_code = err_code
                    launch.stage = SessionLaunchStage.FAILED.value
                    launch.stage_started_at = int(time.time() * 1000)
                    launch.stage_started_mono = now_mono
                    launch.resolved_mono = now_mono
                    launch.liveness_guard_active = False
        logger.warning("新建会话失败（handle=%s）", launch.handle, exc_info=True)
        claimed_sid = launch.session_id
        if not claimed_sid and not native and not launch.claim_timed_out:
            with contextlib.suppress(Exception):
                if _adopt_claimed(launch, allow_active_claim=True):
                    claimed_sid = launch.session_id
        if claimed_sid and claimed_sid != launch.handle:
            with contextlib.suppress(Exception):
                from frago.session.service import get_default_session_service
                from frago.session.store import DEFAULT_SESSION_STORE_PATH

                onto_svc = get_default_session_service()
                if (
                    onto_svc.store.store_path != DEFAULT_SESSION_STORE_PATH
                    or not os.environ.get("PYTEST_CURRENT_TEST")
                ):
                    onto_svc.reconcile_session_lifecycle(
                        claimed_sid,
                        agent_kernel_id=launch.agent_type,
                        origin="web",
                        is_alive=False,
                        observed_error=str(e),
                    )
    finally:
        should_broadcast = False
        should_retire = False
        already_timed_out = False
        with _lock:
            launch.finished = True
            already_timed_out = launch.claim_timed_out
        if not native:
            if already_timed_out:
                should_retire = True
                with _lock:
                    if not launch.resolved_broadcasted:
                        launch.resolved_broadcasted = True
                        should_broadcast = True
            elif not _adopt_claimed(launch, allow_active_claim=True):
                # 整轮结束仍未认到真编号（多半是启动即失败），才清掉无主的把手窗口。
                # 已认到真编号的会话窗口已改名为 frago-agent-<真编号> 且登记了别名，
                # 留在池里保活，避免强杀正在跑后台任务或自动续写的会话。
                should_retire = True
                with _lock:
                    if launch.stage != SessionLaunchStage.FAILED.value:
                        now_mono = time.monotonic()
                        launch.stage = SessionLaunchStage.FAILED.value
                        launch.stage_started_at = int(time.time() * 1000)
                        launch.stage_started_mono = now_mono
                        launch.resolved_mono = now_mono
                        launch.liveness_guard_active = False
                        if not launch.error_code:
                            launch.error_code = classify_launch_failure_reason(
                                message=launch.error
                            )
                    if not launch.resolved_broadcasted:
                        launch.resolved_broadcasted = True
                        should_broadcast = True
        elif launch.error:
            with _lock:
                if not launch.resolved_broadcasted:
                    launch.resolved_broadcasted = True
                    should_broadcast = True
        if should_retire:
            _retire(launch)
        if should_broadcast:
            _broadcast_launch_resolved(launch)


def _watch_claim(launch: PendingLaunch) -> None:
    """首轮跑着的时候盯着认领映射，认到就登记别名并记进 launch；超认领窗口则主动认领+活体闸门拦截，确属无活体孤儿才回收。

    与启动期 ``open()``（30s）及长任务整轮无上限（``_FIRST_TURN_TIMEOUT_S = 0.0``）严格解耦：
    - 40s 认领预算仅在首句投喂完毕进入 ``claiming`` 阶段后起算；
    - ``claiming`` 期间按节流间隔主动触发 ``claim_and_bind``，不再干等 hook 被动写盘；
    - 到达 40s 临界点先执行主动认领复核，再执行活体闸门（窗格忙碌 / 盘上已有本把手转录）探测；
      只要任一活体证据成立，即标记 ``liveness_guard_active=True`` 并严禁强杀，继续延展保活认领；
    - 仅当确认既未认领、又无任何活体证据（或延展保活期也耗尽仍无认领），才以 ``claim_timeout`` 收口并回收孤儿 tmux。
    """
    timeout_s = launch.claim_budget_s if launch.claim_budget_s > 0 else _claim_timeout_s()
    hard_launch_timeout_s = _launch_hard_timeout_s(timeout_s)
    liveness_extend_s = _liveness_extend_timeout_s()
    last_active_claim_mono = 0.0
    liveness_deadline_mono: float | None = None

    while not launch.finished and launch.session_id is None:
        if _adopt_claimed(launch):
            return

        now_mono = time.monotonic()
        with _lock:
            claim_started = launch.claim_started_mono
            created_mono = launch.created_mono

        if claim_started is not None:
            # 进入 claiming 后定期主动认领，缩短等待
            if now_mono - last_active_claim_mono >= _ACTIVE_CLAIM_INTERVAL_S:
                last_active_claim_mono = now_mono
                if _adopt_claimed(launch, allow_active_claim=True):
                    return

            remaining = (claim_started + timeout_s) - now_mono
            if remaining <= 0:
                # 临界点 1：立即再执行一次主动按把手认领
                last_active_claim_mono = now_mono
                if _adopt_claimed(launch, allow_active_claim=True):
                    return
                # 临界点 2：强杀前活体闸门探测
                is_live, live_reason = _probe_launch_liveness(launch)
                if is_live and liveness_extend_s > 0:
                    if liveness_deadline_mono is None:
                        liveness_deadline_mono = now_mono + liveness_extend_s
                        logger.warning(
                            "webui 新建会话到达 %.1fs 认领临界点但命中活体闸门（reason=%s），"
                            "拦截强杀并延展保活认领最多 %.1fs（handle=%s, agent=%s）",
                            timeout_s,
                            live_reason,
                            liveness_extend_s,
                            launch.handle,
                            launch.agent_type,
                        )
                    _set_launch_stage(
                        launch,
                        SessionLaunchStage.CLAIMING.value,
                        broadcast=True,
                        liveness_guard_active=True,
                    )
                    if live_reason.startswith("transcript_present:"):
                        # 盘上转录已存在，再立刻补一次主动认领争取当拍转 ready
                        if _adopt_claimed(launch, allow_active_claim=True):
                            return
                    if now_mono < liveness_deadline_mono:
                        time.sleep(min(_CLAIM_POLL_INTERVAL_S, max(0.01, liveness_deadline_mono - now_mono)))
                        continue
                break

            time.sleep(min(_CLAIM_POLL_INTERVAL_S, max(0.01, remaining)))
            continue

        # 尚在 launching / submitting 阶段：40s 认领预算尚未开始计时，仅受防吊死硬上限保护
        hard_remaining = (created_mono + hard_launch_timeout_s) - now_mono
        if hard_remaining <= 0:
            if _adopt_claimed(launch, allow_active_claim=True):
                return
            is_live, live_reason = _probe_launch_liveness(launch)
            if is_live and liveness_extend_s > 0:
                if liveness_deadline_mono is None:
                    liveness_deadline_mono = now_mono + liveness_extend_s
                    logger.warning(
                        "webui 新建会话启动等待到达兜底上限 %.1fs 但命中活体闸门（reason=%s），"
                        "拦截强杀并继续保活认领（handle=%s, agent=%s）",
                        hard_launch_timeout_s,
                        live_reason,
                        launch.handle,
                        launch.agent_type,
                    )
                _set_launch_stage(
                    launch,
                    SessionLaunchStage.CLAIMING.value,
                    broadcast=True,
                    liveness_guard_active=True,
                )
                if now_mono < liveness_deadline_mono:
                    time.sleep(min(_CLAIM_POLL_INTERVAL_S, max(0.01, liveness_deadline_mono - now_mono)))
                    continue
            break

        time.sleep(min(_CLAIM_POLL_INTERVAL_S, max(0.01, hard_remaining)))

    if launch.session_id is not None or launch.finished:
        return
    # 边界最后复核一次（含主动认领），防止刚好在 deadline 瞬间落盘被误杀
    if _adopt_claimed(launch, allow_active_claim=True):
        return

    timed_out_here = False
    now_mono = time.monotonic()
    now_ms = int(time.time() * 1000)
    with _lock:
        if launch.session_id is None and not launch.finished:
            launch.claim_timed_out = True
            launch.error = _format_claim_timeout_error(launch.display_name, timeout_s)
            launch.error_code = classify_launch_failure_reason(claim_timed_out=True)
            launch.stage = SessionLaunchStage.FAILED.value
            launch.stage_started_at = now_ms
            launch.stage_started_mono = now_mono
            launch.resolved_mono = now_mono
            launch.liveness_guard_active = False
            launch.finished = True
            launch.resolved_broadcasted = True
            timed_out_here = True
    if not timed_out_here:
        return
    logger.warning(
        "webui 新建会话认领超时（handle=%s, agent=%s, timeout_s=%.1f），立即回收孤儿 tmux 并通知前端",
        launch.handle,
        launch.agent_type,
        timeout_s,
    )
    _retire(launch)
    _broadcast_launch_resolved(launch)


def _record_employee_session(employee_id: str, session_id: str | None) -> None:
    """把这场已定下真编号的会话归入对应员工编制的活跃会话清单。"""
    emp_id = (employee_id or "").strip()
    sid = (session_id or "").strip()
    if not emp_id or not sid:
        return
    try:
        from frago.employee import get_post, save_post

        record = get_post(emp_id)
        if record is not None and sid not in record.active_session_ids:
            record.active_session_ids.append(sid)
            save_post(record)
    except Exception:  # noqa: BLE001 — 登记员工会话归属失败不阻断会话本身
        logger.debug("登记员工 %s 的活跃会话 %s 失败", emp_id, sid, exc_info=True)


def bind_employee(handle: str, employee_id: str) -> None:
    """把一次新建会话（含待认领把手）绑定到对应员工编号；认到真编号后自动写回员工编制。"""
    emp_id = (employee_id or "").strip()
    if not handle or not emp_id:
        return
    claimed_sid: str | None = None
    with _lock:
        launch = _launches.get(handle)
        if launch is not None:
            launch.employee_id = emp_id
            claimed_sid = launch.session_id
    if claimed_sid:
        _record_employee_session(emp_id, claimed_sid)


_adopt_lock = threading.Lock()


def _adopt_claimed(launch: PendingLaunch, *, allow_active_claim: bool = False) -> bool:
    """认到编号就记下来，并让池里那一场也认这个名字。认到返回 True。"""
    if launch.session_id is not None:
        return True
    if launch.claim_timed_out:
        return False
    with _adopt_lock:
        if launch.session_id is not None:
            return True
        if launch.claim_timed_out:
            return False
        claimed = _resolve_claimed(launch.agent_type, launch.handle)
        if claimed is None and allow_active_claim:
            claimed = _active_claim(launch)
        if claimed is None:
            return False
        try:
            from frago.server.services.ui_session_runner import get_runner

            runner = get_runner()
            runner.alias(claimed, launch.handle)
            # 若先于驱动 _claim_once 认领成功，顺手把 tmux 窗口改名为真编号以保障跨重启无损接管
            peek_fn = getattr(runner, "peek", None)
            if callable(peek_fn):
                session_obj = peek_fn(launch.handle)
                rename_fn = getattr(session_obj, "rename_tmux", None)
                if callable(rename_fn):
                    with contextlib.suppress(Exception):
                        rename_fn(claimed)
        except Exception:  # noqa: BLE001 — 别名登记失败只影响下一句话要不要冷启动
            logger.debug("登记别名 %s → %s 失败", claimed, launch.handle, exc_info=True)
        now_mono = time.monotonic()
        now_ms = int(time.time() * 1000)
        with _lock:
            if launch.claim_timed_out:
                return False
            launch.session_id = claimed
            launch.stage = SessionLaunchStage.READY.value
            launch.stage_started_at = now_ms
            launch.stage_started_mono = now_mono
            launch.resolved_mono = now_mono
            launch.liveness_guard_active = False
    if launch.employee_id:
        _record_employee_session(launch.employee_id, claimed)
        if launch.employee_id == "desktop-operator":
            try:
                from frago.server.services import stage_orchestrator

                stage_orchestrator.ensure_speech_summarizer(claimed, cwd=launch.cwd)
            except Exception:  # noqa: BLE001
                logger.debug("为 desktop-operator 认领会话 %s 挂载语音提炼器失败", claimed, exc_info=True)
    logger.info(
        "webui 新建会话认到编号：handle=%s agent=%s session=%s",
        launch.handle,
        launch.agent_type,
        claimed,
    )
    _broadcast_launch_resolved(launch)
    return True


def _broadcast_launch_event(event_type: str, launch: PendingLaunch) -> None:
    """通过现有 WebSocket 通道推送新建会话阶段进展或终态事件（与 HTTP 投影同构）。"""
    try:
        from frago.server.services.workbench_stream_bridge import WorkbenchStreamBridge
        from frago.server.websocket import create_message, manager

        bridge = WorkbenchStreamBridge.get_instance()
        loop = bridge._loop
        if loop is None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return
        payload = {
            **launch.to_projection(),
            "agent_type": launch.agent_type,
        }
        msg = create_message(event_type, payload)
        asyncio.run_coroutine_threadsafe(manager.broadcast(msg), loop)
    except Exception:  # noqa: BLE001 — 广播失败不阻断新建会话主流程，前端仍有轮询兜底
        logger.debug("广播新建会话事件 %s 失败（handle=%s）", event_type, launch.handle, exc_info=True)


def _broadcast_launch_stage(launch: PendingLaunch) -> None:
    """广播准备期阶段进展（launching / submitting / claiming 或活体闸门激活）。"""
    _broadcast_launch_event(WS_SESSION_LAUNCH_STAGE, launch)


def _broadcast_launch_resolved(launch: PendingLaunch) -> None:
    """通过现有 WebSocket 通道推送新建会话认领成功/失败事件，减少前端轮询空等。"""
    launch.resolved_broadcasted = True
    _broadcast_launch_event(WS_SESSION_LAUNCH_RESOLVED, launch)


def _retire(launch: PendingLaunch) -> None:
    """首轮结束仍未认到真编号时，把无主的把手窗口从池里收走。"""
    try:
        from frago.server.services.ui_session_runner import get_runner

        get_runner().evict(launch.handle)
    except Exception:  # noqa: BLE001 — 收不掉最坏是多留一个 tmux，不该反过来炸
        logger.debug("收走 %s 的常驻会话失败", launch.handle, exc_info=True)


def status(handle: str) -> PendingLaunch | None:
    """这次新建现在到哪一步了。没有这个把手时返回 None。

    还没认到编号时顺手再问一次认领映射：看守线程可能已经退了（首轮结束），而映射是
    盘上的事实，问一次不花什么。
    """
    with _lock:
        launch = _launches.get(handle)
    if launch is None:
        return None
    if launch.session_id is None:
        _adopt_claimed(launch)
    return launch
